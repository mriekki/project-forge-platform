"""Loopback-only, multi-application workstation Caddy gateway.

The module exposes read-only route planning and explicit reconciliation
primitives. It does not install workstation trust or manage application data.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time
from typing import Any, Callable, Iterable

from .box_platform_assets import CADDY_IMAGE
from .errors import DeploymentKitError
from . import shared_gateway_core as gateway_core

SCHEMA_VERSION = 1
JOURNAL_SCHEMA_VERSION = 2
GATEWAY_CONTAINER = "project-forge-workstation-gateway"
INGRESS_NETWORK = "pfwg-ingress"
INGRESS_BRIDGE = "pfwgi" + hashlib.sha256(INGRESS_NETWORK.encode()).hexdigest()[:10]
DATA_VOLUME = "project-forge-workstation-gateway-data"
CONFIG_VOLUME = "project-forge-workstation-gateway-config"
STATE_FILE = "gateway.json"
CONFIG_FILE = "Caddyfile"
COMPOSE_FILE = "compose.yaml"
JOURNAL_FILE = "mutation.json"
MAX_STATE_BYTES = 8 * 1024 * 1024
MUTATION_BOUNDARIES = (
    "journaled",
    "state_staged",
    "mid_promotion",
    "promoted",
    "attached",
    "reloaded",
)


class InterruptedGatewayMutation(BaseException):
    """Test-only process interruption that deliberately bypasses rollback."""


def gateway_root(home: str | os.PathLike[str] | None = None) -> Path:
    base = Path(home).expanduser() if home is not None else Path.home()
    return base / ".project-forge" / "workstation-gateway"


def _identity_network_names(slot_key: str) -> tuple[str, str]:
    return gateway_core.backend_network_names(slot_key)


def _route_path(slot_key: str) -> str:
    if not re.fullmatch(r"[a-z0-9-]{1,140}", slot_key):
        raise DeploymentKitError("Managed gateway slot key is invalid.")
    return f"routes/{slot_key}.json"


def _private_directory(path: Path, *, create: bool) -> None:
    if create:
        try:
            path.mkdir(mode=0o700, exist_ok=True)
        except FileExistsError:
            pass
    info = path.lstat()
    if (
        not path.is_dir()
        or path.is_symlink()
        or info.st_uid != os.getuid()
        or info.st_gid != os.getgid()
        or stat.S_IMODE(info.st_mode) != 0o700
        or os.path.realpath(path) != str(path)
    ):
        raise DeploymentKitError("Workstation gateway state directory is not private and owned.")


def _prepare_root(root: Path, *, create: bool) -> None:
    root = Path(root).expanduser().absolute()
    parent = root.parent
    if create:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_directory(parent, create=False)
    _private_directory(root, create=create)
    for name in ("locks", "routes", "staging"):
        _private_directory(root / name, create=create)


def _read_private(path: Path, *, allow_missing: bool = False) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    try:
        info = os.fstat(descriptor)
        named = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_gid != os.getgid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > MAX_STATE_BYTES
            or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
            or os.path.realpath(path) != str(path)
        ):
            raise DeploymentKitError("Workstation gateway state file custody is unsafe.")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            value = stream.read(MAX_STATE_BYTES + 1)
        if len(value) != info.st_size:
            raise DeploymentKitError("Workstation gateway state changed while being read.")
        return value
    finally:
        os.close(descriptor)


def _atomic_write(path: Path, value: bytes) -> None:
    if not isinstance(value, bytes) or len(value) > MAX_STATE_BYTES:
        raise DeploymentKitError("Workstation gateway state exceeds its bounded format.")
    _private_directory(path.parent, create=True)
    if path.exists() or path.is_symlink():
        existing = path.lstat()
        if not path.is_file() or path.is_symlink() or existing.st_nlink != 1:
            raise DeploymentKitError("Refusing to replace unowned workstation gateway state.")
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.stage")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _remove_owned(path: Path) -> None:
    try:
        value = path.lstat()
    except FileNotFoundError:
        return
    if not path.is_file() or path.is_symlink() or value.st_nlink != 1:
        raise DeploymentKitError("Refusing to remove unowned workstation gateway state.")
    path.unlink()


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DeploymentKitError("Duplicate workstation gateway state key.")
        result[key] = value
    return result


def _empty_state(ingress_subnet: str) -> dict[str, Any]:
    geometry = gateway_core.route_subnet_geometry(ingress_subnet)
    geometry.pop("appIp")
    return {
        "schemaVersion": SCHEMA_VERSION,
        "caddyImage": CADDY_IMAGE,
        "containerName": GATEWAY_CONTAINER,
        "ingress": {
            "networkName": INGRESS_NETWORK,
            "bridgeName": INGRESS_BRIDGE,
            **geometry,
            "peerIp": geometry["proxyIp"],
            "ipv6Enabled": False,
        },
        "dataVolume": DATA_VOLUME,
        "configVolume": CONFIG_VOLUME,
        "routes": {},
    }


def _validate_state(value: Any) -> dict[str, Any]:
    expected = {
        "schemaVersion", "caddyImage", "containerName", "ingress",
        "dataVolume", "configVolume", "routes",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise DeploymentKitError("Workstation gateway state schema is unsupported.")
    if (
        type(value["schemaVersion"]) is not int
        or value["schemaVersion"] != SCHEMA_VERSION
        or value["caddyImage"] != CADDY_IMAGE
        or value["containerName"] != GATEWAY_CONTAINER
        or value["dataVolume"] != DATA_VOLUME
        or value["configVolume"] != CONFIG_VOLUME
    ):
        raise DeploymentKitError("Workstation gateway identity or pinned image differs.")
    ingress = value["ingress"]
    if not isinstance(ingress, dict) or set(ingress) != {
        "networkName", "bridgeName", "subnet", "gateway", "proxyIp",
        "ipRange", "peerIp", "ipv6Enabled",
    }:
        raise DeploymentKitError("Workstation gateway ingress network state is malformed.")
    geometry = gateway_core.route_subnet_geometry(ingress["subnet"])
    if (
        ingress["networkName"] != INGRESS_NETWORK
        or ingress["bridgeName"] != INGRESS_BRIDGE
        or any(ingress.get(key) != geometry[field] for key, field in (
            ("gateway", "gateway"), ("proxyIp", "proxyIp"), ("peerIp", "proxyIp"),
            ("ipRange", "ipRange"),
        ))
        or ingress["ipv6Enabled"] is not False
    ):
        raise DeploymentKitError("Workstation gateway ingress geometry is not canonical.")
    routes = value["routes"]
    if not isinstance(routes, dict):
        raise DeploymentKitError("Workstation gateway route inventory is malformed.")
    checked = gateway_core.validate_unique_routes(routes.values())
    if {route["slotKey"]: route for route in checked} != routes:
        raise DeploymentKitError("Workstation gateway route inventory keys are inconsistent.")
    if any(ipaddress.IPv4Network(route["subnet"]).overlaps(
        ipaddress.IPv4Network(ingress["subnet"])
    ) for route in checked):
        raise DeploymentKitError("Gateway ingress and application networks overlap.")
    return {**value, "routes": {route["slotKey"]: route for route in checked}}


def load_gateway_state(root: str | os.PathLike[str]) -> dict[str, Any] | None:
    root_path = Path(root).expanduser().absolute()
    if not root_path.exists():
        return None
    _prepare_root(root_path, create=False)
    raw = _read_private(root_path / STATE_FILE, allow_missing=True)
    if raw is None:
        if list((root_path / "routes").glob("*.json")):
            raise DeploymentKitError("Unclaimed workstation gateway route state exists.")
        return None
    try:
        state = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError("Workstation gateway state is not valid JSON.") from error
    if raw != gateway_core.canonical_json(state):
        raise DeploymentKitError("Workstation gateway state is not canonical.")
    state = _validate_state(state)
    expected_route_files = {Path(_route_path(key)).name for key in state["routes"]}
    observed_route_files = {path.name for path in (root_path / "routes").glob("*.json")}
    if observed_route_files != expected_route_files:
        raise DeploymentKitError("Workstation gateway contains an unclaimed route registry file.")
    for key, route in state["routes"].items():
        path = root_path / _route_path(key)
        route_bytes = _read_private(path)
        if route_bytes != gateway_core.canonical_json(route):
            raise DeploymentKitError("Workstation route registry does not match gateway state.")
    return state


def _system_call(argv: list[str], *, timeout: int = 30) -> str:
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode != 0:
        raise DeploymentKitError("Required workstation network observation failed.")
    return result.stdout


def _is_wsl() -> bool:
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="ascii").lower()
    except OSError:
        release = ""
    return "microsoft" in release or bool(os.environ.get("WSL_INTEROP"))


def observe_occupied_subnets(
    root: str | os.PathLike[str],
    *,
    command: Callable[[list[str]], str] = _system_call,
    wsl: bool | None = None,
) -> list[ipaddress.IPv4Network]:
    root_path = Path(root).expanduser().absolute()
    occupied: list[ipaddress.IPv4Network] = []
    occupied.extend(gateway_core.parse_ipv4_route_table(command([
        "ip", "-j", "-4", "route", "show", "table", "all",
    ])))
    occupied.extend(gateway_core.parse_ipv4_address_table(command([
        "ip", "-j", "-4", "addr", "show",
    ])))
    network_ids = command(["docker", "network", "ls", "--quiet", "--no-trunc"]).split()
    if network_ids:
        docker_json = command(["docker", "network", "inspect", *network_ids])
        occupied.extend(gateway_core.parse_docker_network_subnets(docker_json))
    if _is_wsl() if wsl is None else wsl:
        route_json = command([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-NetRoute -AddressFamily IPv4 | Select-Object -ExpandProperty DestinationPrefix | ConvertTo-Json -Compress",
        ])
        try:
            windows_routes = json.loads(route_json)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("Windows IPv4 route observation is malformed.") from error
        if isinstance(windows_routes, str):
            windows_routes = [windows_routes]
        if not isinstance(windows_routes, list):
            raise DeploymentKitError("Windows IPv4 route observation is malformed.")
        for route in windows_routes:
            if route in {"default", "0.0.0.0/0"}:
                continue
            try:
                occupied.append(ipaddress.IPv4Network(route, strict=False))
            except (TypeError, ValueError) as error:
                raise DeploymentKitError("Windows IPv4 route is malformed.") from error
    route_dir = root_path / "routes"
    if route_dir.exists():
        _private_directory(route_dir, create=False)
        occupied.extend(gateway_core.parse_route_registry_subnets(
            sorted(route_dir.glob("*.json"))
        ))
    state = load_gateway_state(root_path)
    if state:
        occupied.append(ipaddress.IPv4Network(state["ingress"]["subnet"]))
        occupied.extend(ipaddress.IPv4Network(route["subnet"]) for route in state["routes"].values())
    return occupied


def plan_route(
    *,
    owner_repo: str,
    app_slug: str,
    environment: str,
    authority: str,
    app_port: int,
    root: str | os.PathLike[str],
    occupied_subnets: Iterable[Any] | None = None,
    instance: str = "primary",
) -> dict[str, Any]:
    """Build a route plan from canonical identity and observed network geometry."""
    root_path = Path(root).expanduser().absolute()
    state = load_gateway_state(root_path)
    occupied = list(occupied_subnets) if occupied_subnets is not None else observe_occupied_subnets(root_path)
    identity = gateway_core.application_identity(owner_repo, app_slug, environment, instance)
    canonical_authority = gateway_core.validate_authority(authority)
    if type(app_port) is not int or not 1 <= app_port <= 65535:
        raise DeploymentKitError("Application TCP port is invalid.")
    if state:
        if identity["slotKey"] in state["routes"]:
            existing = state["routes"][identity["slotKey"]]
            if existing["authority"] != canonical_authority or existing["appPort"] != app_port:
                raise DeploymentKitError("The exact gateway slot already has a different route.")
            return {"route": existing, "gateway": state, "alreadyRegistered": True}
        occupied.append(state["ingress"]["subnet"])
        occupied.extend(route["subnet"] for route in state["routes"].values())
        for route in state["routes"].values():
            if route["authority"] == canonical_authority:
                raise DeploymentKitError("A gateway host:port authority is already owned.")
        ingress = state["ingress"]
    else:
        ingress_subnet = gateway_core.select_subnet(
            "workstation-gateway-ingress", occupied
        )
        occupied.append(ingress_subnet)
        geometry = gateway_core.route_subnet_geometry(str(ingress_subnet))
        geometry.pop("appIp")
        ingress = {
            "networkName": INGRESS_NETWORK,
            "bridgeName": INGRESS_BRIDGE,
            **geometry,
            "peerIp": geometry["proxyIp"],
            "ipv6Enabled": False,
        }
    subnet = gateway_core.select_subnet(identity["slotKey"], occupied)
    geometry = gateway_core.route_subnet_geometry(str(subnet))
    geometry["gatewayIp"] = geometry.pop("gateway")
    network_name, bridge_name = _identity_network_names(identity["slotKey"])
    route = gateway_core.validate_gateway_route({
        **identity,
        "authority": canonical_authority,
        **geometry,
        "networkName": network_name,
        "bridgeName": bridge_name,
        "appPort": app_port,
    })
    candidate_state = {
        "schemaVersion": SCHEMA_VERSION,
        "caddyImage": CADDY_IMAGE,
        "containerName": GATEWAY_CONTAINER,
        "ingress": ingress,
        "dataVolume": DATA_VOLUME,
        "configVolume": CONFIG_VOLUME,
        "routes": {route["slotKey"]: route},
    }
    if state:
        candidate_state["routes"] = {**state["routes"], route["slotKey"]: route}
    return {
        "route": route,
        "gateway": _validate_state(candidate_state),
        "alreadyRegistered": False,
    }


def _managed_files(state: dict[str, Any], root: Path) -> dict[str, bytes]:
    checked = _validate_state(state)
    routes = list(checked["routes"].values())
    files = {
        STATE_FILE: gateway_core.canonical_json(checked),
        CONFIG_FILE: gateway_core.render_workstation_caddyfile(
            routes, bind_address=checked["ingress"]["peerIp"]
        ).encode("utf-8"),
        COMPOSE_FILE: gateway_core.render_gateway_compose(
            routes,
            ingress_network=checked["ingress"]["networkName"],
            ingress_subnet=checked["ingress"]["subnet"],
            root=str(root),
        ).encode("utf-8"),
    }
    for key, route in checked["routes"].items():
        files[_route_path(key)] = gateway_core.canonical_json(route)
    return files


def _snapshot(root: Path, paths: Iterable[str]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for relative in sorted(set(paths)):
        if relative not in {STATE_FILE, CONFIG_FILE, COMPOSE_FILE} and not re.fullmatch(
            r"routes/[a-z0-9-]{1,140}\.json", relative
        ):
            raise DeploymentKitError("Gateway transaction references an unowned path.")
        current = _read_private(root / relative, allow_missing=True)
        result[relative] = base64.b64encode(current).decode("ascii") if current is not None else None
    return result


def _decode_snapshot(value: Any) -> dict[str, bytes | None]:
    if not isinstance(value, dict):
        raise DeploymentKitError("Gateway transaction snapshot is malformed.")
    decoded: dict[str, bytes | None] = {}
    for path, raw in value.items():
        if path not in {STATE_FILE, CONFIG_FILE, COMPOSE_FILE} and not re.fullmatch(
            r"routes/[a-z0-9-]{1,140}\.json", path
        ):
            raise DeploymentKitError("Gateway transaction contains an unowned path.")
        if raw is None:
            decoded[path] = None
        elif isinstance(raw, str):
            try:
                decoded[path] = base64.b64decode(raw, validate=True)
            except (ValueError, base64.binascii.Error) as error:
                raise DeploymentKitError("Gateway transaction snapshot is invalid.") from error
        else:
            raise DeploymentKitError("Gateway transaction snapshot is malformed.")
    return decoded


def _write_snapshot(root: Path, snapshot: dict[str, bytes | None]) -> None:
    for relative, content in sorted(snapshot.items()):
        destination = root / relative
        _private_directory(destination.parent, create=True)
        if content is None:
            _remove_owned(destination)
        else:
            _atomic_write(destination, content)


def _cleanup_staged(root: Path, journal: dict[str, Any]) -> None:
    paths = set(journal.get("oldFiles", {})) | set(journal.get("newFiles", {}))
    for relative in paths:
        final = root / relative
        if relative not in {STATE_FILE, CONFIG_FILE, COMPOSE_FILE} and not re.fullmatch(
            r"routes/[a-z0-9-]{1,140}\.json", relative
        ):
            continue
        for temporary in final.parent.glob(f".{final.name}.*.stage"):
            _remove_owned(temporary)
    for temporary in (root / "staging").glob("*.stage"):
        _remove_owned(temporary)
    for overlay in (root / "staging").glob("compose-*.yaml"):
        if re.fullmatch(r"compose-[0-9a-f]{32}\.yaml", overlay.name):
            _remove_owned(overlay)
    _remove_owned(root / "staging" / "Caddyfile.validate")


def _set_journal_phase(root: Path, journal: dict[str, Any], phase: str) -> None:
    journal["phase"] = phase
    _atomic_write(root / JOURNAL_FILE, gateway_core.canonical_json(journal))


@contextmanager
def _file_lock(path: Path):
    descriptor = os.open(
        path,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or path.is_symlink()
            or info.st_uid != os.getuid()
            or info.st_gid != os.getgid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise DeploymentKitError("Workstation gateway lock custody is unsafe.")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@contextmanager
def _ordered_locks(root: Path, slot_key: str | None = None):
    _prepare_root(root, create=True)
    # All mutations acquire the global lock first; slot locks are never
    # acquired from any other order.
    with _file_lock(root / "locks" / "gateway.lock"):
        if slot_key is None:
            yield
        else:
            if not re.fullmatch(r"[a-z0-9-]{1,140}", slot_key):
                raise DeploymentKitError("Workstation gateway slot lock key is invalid.")
            with _file_lock(root / "locks" / f"{slot_key}.lock"):
                yield


def _invoke_failpoint(fail_at: str | None, phase: str) -> None:
    if fail_at == phase:
        raise InterruptedGatewayMutation(f"Interrupted at {phase}")


def _load_journal(root: Path) -> dict[str, Any] | None:
    raw = _read_private(root / JOURNAL_FILE, allow_missing=True)
    if raw is None:
        return None
    try:
        journal = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError("Workstation gateway mutation journal is malformed.") from error
    if (
        not isinstance(journal, dict)
        or set(journal) != {"schemaVersion", "phase", "operationId", "oldFiles", "newFiles"}
        or journal["schemaVersion"] != JOURNAL_SCHEMA_VERSION
        or journal["phase"] not in {
            "prepared", "config_staged", "state_staged", "promoted", "attached", "reloaded",
        }
        or not isinstance(journal["operationId"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", journal["operationId"])
    ):
        raise DeploymentKitError("Workstation gateway mutation journal schema is unsupported.")
    _decode_snapshot(journal["oldFiles"])
    _decode_snapshot(journal["newFiles"])
    return journal


def _recover_pending_unlocked(
    root: Path,
    *,
    validate: Callable[[bytes], None],
    reconcile_compose: Callable[[bytes | None], None],
    reload_config: Callable[[bytes], None],
) -> dict[str, Any] | None:
    journal = _load_journal(root)
    if journal is None:
        return None
    old_files = _decode_snapshot(journal["oldFiles"])
    new_files = _decode_snapshot(journal["newFiles"])
    if journal["phase"] == "reloaded":
        chosen = new_files
        intended = True
    else:
        chosen = old_files
        intended = False
    _write_snapshot(root, chosen)
    config = chosen.get(CONFIG_FILE)
    compose = chosen.get(COMPOSE_FILE)
    if config is not None:
        validate(config)
    if compose is not None:
        reconcile_compose(compose)
    elif not intended:
        reconcile_compose(None)
    if config is not None:
        reload_config(config)
    _cleanup_staged(root, journal)
    _remove_owned(root / JOURNAL_FILE)
    return {
        "recovered": True,
        "selected": "intended" if intended else "previous",
        "routes": sorted(
            _validate_state(json.loads(chosen[STATE_FILE]))["routes"]
        ) if chosen.get(STATE_FILE) else [],
    }


def _snapshot_gateway_state(snapshot: dict[str, bytes | None]) -> dict[str, Any] | None:
    state_bytes = snapshot.get(STATE_FILE)
    if state_bytes is None:
        return None
    try:
        state = json.loads(state_bytes, object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError("Workstation gateway recovery state is malformed.") from error
    if state_bytes != gateway_core.canonical_json(state):
        raise DeploymentKitError("Workstation gateway recovery state is not canonical.")
    return _validate_state(state)


def _verify_journal_consistent_disk(
    root: Path,
    old_files: dict[str, bytes | None],
    new_files: dict[str, bytes | None],
) -> None:
    tracked = set(old_files) | set(new_files) | {STATE_FILE, CONFIG_FILE, COMPOSE_FILE}
    route_dir = root / "routes"
    if route_dir.exists():
        _private_directory(route_dir, create=False)
        for entry in route_dir.iterdir():
            if entry.name.startswith(".") and entry.name.endswith(".stage"):
                continue
            tracked.add(f"routes/{entry.name}")
    for relative in sorted(tracked):
        observed = _read_private(root / relative, allow_missing=True)
        allowed = [
            old_files[relative] if relative in old_files else None,
            new_files[relative] if relative in new_files else None,
        ]
        if observed not in allowed:
            raise DeploymentKitError(
                "Workstation gateway files do not match the active recovery journal."
            )


def gateway_reconcile_plan(
    root: str | os.PathLike[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    root_path = Path(root).expanduser().absolute()
    if not root_path.exists():
        return {"gateway": None, "pendingRecovery": None}, None
    _prepare_root(root_path, create=False)
    journal = _load_journal(root_path)
    if journal is None:
        state = load_gateway_state(root_path)
        return {"gateway": state, "pendingRecovery": None}, state

    intended = journal["phase"] == "reloaded"
    old_files = _decode_snapshot(journal["oldFiles"])
    candidate_files = _decode_snapshot(journal["newFiles"])
    _verify_journal_consistent_disk(root_path, old_files, candidate_files)
    selected_files = candidate_files if intended else old_files
    selected_state = _snapshot_gateway_state(selected_files)
    candidate_state = _snapshot_gateway_state(candidate_files)
    try:
        state = load_gateway_state(root_path)
    except DeploymentKitError:
        state = None
    routes = sorted(
        (
            {"slotKey": route["slotKey"], "authority": route["authority"]}
            for route in (selected_state or {}).get("routes", {}).values()
        ),
        key=lambda route: route["slotKey"],
    )
    pending = {
        "phase": journal["phase"],
        "operationId": journal["operationId"],
        "selected": "intended" if intended else "previous",
        "routes": routes,
        "selectedStateSha256": (
            hashlib.sha256(selected_files[STATE_FILE]).hexdigest()
            if selected_files.get(STATE_FILE) is not None else None
        ),
        "journalSha256": hashlib.sha256(gateway_core.canonical_json(journal)).hexdigest(),
    }
    return (
        {"gateway": state, "pendingRecovery": pending},
        state if state is not None else (
            selected_state if selected_state is not None else candidate_state
        ),
    )


def reconcile_gateway(
    root: str | os.PathLike[str],
    *,
    validate: Callable[[bytes], None],
    reconcile_compose: Callable[[bytes | None], None],
    reload_config: Callable[[bytes], None],
    expected_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root_path = Path(root).expanduser().absolute()
    with _ordered_locks(root_path):
        if expected_plan is not None and gateway_reconcile_plan(root_path)[0] != expected_plan:
            raise DeploymentKitError(
                "The workstation gateway changed since its reviewed reconcile plan."
            )
        result = _recover_pending_unlocked(
            root_path,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
        )
        state = load_gateway_state(root_path)
        if state is None:
            return {"state": "uninitialized", "recovered": bool(result)}
        intended_files = _managed_files(state, root_path)
        # A complete, already-committed state is a no-op; drift in rendered
        # files is corrected through the same snapshot journal below.
        current = _snapshot(root_path, intended_files)
        expected = {
            name: base64.b64encode(content).decode("ascii")
            for name, content in intended_files.items()
        }
        if current == expected:
            config = intended_files[CONFIG_FILE]
            validate(config)
            reconcile_compose(intended_files[COMPOSE_FILE])
            reload_config(config)
            return {"state": "ready", "recovered": bool(result), "routeCount": len(state["routes"])}
        _commit_files_unlocked(
            root_path,
            intended_files,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
        )
        return {"state": "ready", "recovered": bool(result), "routeCount": len(state["routes"])}


def _commit_files_unlocked(
    root: Path,
    new_files: dict[str, bytes],
    *,
    validate: Callable[[bytes], None],
    reconcile_compose: Callable[[bytes | None], None],
    reload_config: Callable[[bytes], None],
    fail_at: str | None = None,
) -> None:
    previous_state = load_gateway_state(root)
    old_paths = set(new_files)
    if previous_state:
        old_paths.update(_managed_files(previous_state, root))
    old_files = _snapshot(root, old_paths)
    new_snapshot = {
        name: base64.b64encode(value).decode("ascii") for name, value in new_files.items()
    }
    for name in old_paths - set(new_files):
        new_snapshot[name] = None
    journal = {
        "schemaVersion": JOURNAL_SCHEMA_VERSION,
        "phase": "prepared",
        "operationId": secrets.token_hex(16),
        "oldFiles": old_files,
        "newFiles": new_snapshot,
    }
    _atomic_write(root / JOURNAL_FILE, gateway_core.canonical_json(journal))
    _invoke_failpoint(fail_at, "journaled")
    staged: list[tuple[Path, Path]] = []
    try:
        for relative, content in sorted(new_files.items()):
            final = root / relative
            _private_directory(final.parent, create=True)
            temporary = final.with_name(f".{final.name}.{secrets.token_hex(8)}.stage")
            _atomic_write(temporary, content)
            staged.append((temporary, final))
        _set_journal_phase(root, journal, "config_staged")
    except Exception:
        _recover_pending_unlocked(
            root,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
        )
        raise
    state_content = new_files.get(STATE_FILE)
    if state_content is None:
        raise DeploymentKitError("A gateway mutation must retain canonical gateway state.")
    try:
        _validate_state(json.loads(state_content))
        config_content = new_files[CONFIG_FILE]
        compose_content = new_files[COMPOSE_FILE]
        validate(config_content)
        _set_journal_phase(root, journal, "state_staged")
        _invoke_failpoint(fail_at, "state_staged")
        # Promote rendered config/state only after validation. The journal
        # keeps a complete sibling-preserving rollback snapshot.
        for temporary, final in staged:
            os.replace(temporary, final)
            directory_fd = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            if final.name == STATE_FILE:
                _invoke_failpoint(fail_at, "mid_promotion")
        for relative in sorted(set(old_paths) - set(new_files)):
            _remove_owned(root / relative)
        _set_journal_phase(root, journal, "promoted")
        _invoke_failpoint(fail_at, "promoted")
        reconcile_compose(compose_content)
        _set_journal_phase(root, journal, "attached")
        _invoke_failpoint(fail_at, "attached")
        reload_config(config_content)
        _set_journal_phase(root, journal, "reloaded")
        _invoke_failpoint(fail_at, "reloaded")
        _cleanup_staged(root, journal)
        _remove_owned(root / JOURNAL_FILE)
    except Exception:
        # Ordinary failures restore all files and live Caddy configuration.
        # BaseException interruptions leave the durable journal for reconcile.
        try:
            old_decoded = _decode_snapshot(old_files)
            _write_snapshot(root, old_decoded)
            old_config = old_decoded.get(CONFIG_FILE)
            old_compose = old_decoded.get(COMPOSE_FILE)
            if old_config is not None:
                validate(old_config)
            reconcile_compose(old_compose)
            if old_config is not None:
                reload_config(old_config)
            _cleanup_staged(root, journal)
            _remove_owned(root / JOURNAL_FILE)
        except Exception as rollback_error:
            raise DeploymentKitError(
                "Gateway update failed and snapshot rollback needs reconciliation."
            ) from rollback_error
        raise
    finally:
        for temporary, _ in staged:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def apply_route(
    root: str | os.PathLike[str],
    route: dict[str, Any],
    ingress: dict[str, Any],
    *,
    validate: Callable[[bytes], None],
    reconcile_compose: Callable[[bytes | None], None],
    reload_config: Callable[[bytes], None],
    fail_at: str | None = None,
) -> dict[str, Any]:
    root_path = Path(root).expanduser().absolute()
    checked = gateway_core.validate_gateway_route(route)
    with _ordered_locks(root_path, checked["slotKey"]):
        _recover_pending_unlocked(
            root_path,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
        )
        current = load_gateway_state(root_path)
        if current is None:
            candidate = _empty_state(ingress["subnet"])
        else:
            candidate = current
            if candidate["ingress"] != ingress:
                raise DeploymentKitError("Gateway ingress custody differs from the reviewed plan.")
        existing = candidate["routes"].get(checked["slotKey"])
        if existing == checked:
            return {"state": "unchanged", "slotKey": checked["slotKey"]}
        if existing is not None:
            raise DeploymentKitError(
                "A gateway route change requires explicit route migration; existing custody is unchanged."
            )
        if _read_private(root_path / _route_path(checked["slotKey"]), allow_missing=True) is not None:
            raise DeploymentKitError("An unclaimed route file already exists for this gateway slot.")
        routes = list(candidate["routes"].values())
        routes.append(checked)
        routes = gateway_core.validate_unique_routes(routes)
        if ipaddress.IPv4Network(checked["subnet"]).overlaps(
            ipaddress.IPv4Network(candidate["ingress"]["subnet"])
        ):
            raise DeploymentKitError("Gateway backend subnet overlaps the ingress bridge.")
        candidate["routes"] = {item["slotKey"]: item for item in routes}
        files = _managed_files(candidate, root_path)
        _commit_files_unlocked(
            root_path,
            files,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
            fail_at=fail_at,
        )
        return {"state": "registered", "slotKey": checked["slotKey"]}


def remove_route(
    root: str | os.PathLike[str],
    slot_key: str,
    *,
    validate: Callable[[bytes], None],
    reconcile_compose: Callable[[bytes | None], None],
    reload_config: Callable[[bytes], None],
    fail_at: str | None = None,
) -> dict[str, Any]:
    root_path = Path(root).expanduser().absolute()
    with _ordered_locks(root_path, slot_key):
        _recover_pending_unlocked(
            root_path,
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
        )
        state = load_gateway_state(root_path)
        if state is None or slot_key not in state["routes"]:
            return {"state": "absent", "slotKey": slot_key}
        candidate = {**state, "routes": dict(state["routes"])}
        candidate["routes"].pop(slot_key)
        _commit_files_unlocked(
            root_path,
            _managed_files(candidate, root_path),
            validate=validate,
            reconcile_compose=reconcile_compose,
            reload_config=reload_config,
            fail_at=fail_at,
        )
        return {"state": "removed", "slotKey": slot_key}


def application_network_attachment(route: dict[str, Any]) -> dict[str, Any]:
    checked = gateway_core.validate_gateway_route(route)
    return {
        "networkName": checked["networkName"],
        "subnet": checked["subnet"],
        "gatewayIp": checked["gatewayIp"],
        "ipRange": checked["ipRange"],
        "applicationIp": checked["appIp"],
        "ipv6Enabled": False,
        "publishedPorts": [],
    }


def verify_application_isolation(route: dict[str, Any], container: dict[str, Any]) -> dict[str, Any]:
    checked = gateway_core.validate_gateway_route(route)
    try:
        host = container["HostConfig"]
        config = container["Config"]
        networks = container["NetworkSettings"]["Networks"]
        ports = host.get("PortBindings") or {}
    except (KeyError, TypeError) as error:
        raise DeploymentKitError("Application runtime observation is incomplete.") from error
    if (
        not isinstance(networks, dict)
        or set(networks) != {checked["networkName"]}
        or networks[checked["networkName"]].get("IPAddress") != checked["appIp"]
        or networks[checked["networkName"]].get("GlobalIPv6Address")
        or ports
        or host.get("PublishAllPorts")
        or config.get("ExposedPorts") and set(config["ExposedPorts"]) - {f"{checked['appPort']}/tcp"}
    ):
        raise DeploymentKitError("Application is not isolated on its exact private gateway bridge.")
    return {
        "isolated": True,
        "networkName": checked["networkName"],
        "applicationIp": checked["appIp"],
        "publishedPorts": [],
    }


def verify_gateway_peer(
    state: dict[str, Any],
    gateway_inspect: dict[str, Any],
    network_inspects: dict[str, dict[str, Any]],
    *,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    checked = _validate_state(state)
    try:
        networks = gateway_inspect["NetworkSettings"]["Networks"]
        container_id = gateway_inspect["Id"]
        gateway_config = gateway_inspect["Config"]
        gateway_host = gateway_inspect["HostConfig"]
    except (KeyError, TypeError) as error:
        raise DeploymentKitError("Gateway peer observation is incomplete.") from error
    expected_ports = {"8443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18443"}]}
    if (
        gateway_inspect.get("Name") != "/" + GATEWAY_CONTAINER
        or gateway_config.get("Image") != CADDY_IMAGE
        or (gateway_config.get("Labels") or {}).get(
            "com.project-forge.workstation-gateway"
        ) != "owned"
        or gateway_inspect.get("State", {}).get("Running") is not True
        or gateway_host.get("PortBindings") != expected_ports
        or gateway_host.get("PublishAllPorts")
        or gateway_host.get("RestartPolicy", {}).get("Name") != "unless-stopped"
    ):
        raise DeploymentKitError("Gateway image, restart state, or loopback binding differs.")
    mounts = gateway_inspect.get("Mounts", [])
    mounted_volumes = {
        mount.get("Destination"): mount.get("Name")
        for mount in mounts if isinstance(mount, dict) and mount.get("Type") == "volume"
    }
    caddyfile_mounts = [
        mount for mount in mounts
        if isinstance(mount, dict)
        and mount.get("Type") == "bind"
        and mount.get("Destination") == "/etc/caddy/Caddyfile"
        and mount.get("RW") is False
    ]
    if (
        mounted_volumes != {"/data": checked["dataVolume"], "/config": checked["configVolume"]}
        or len(mounts) != 3
        or len(caddyfile_mounts) != 1
        or root is not None
        and caddyfile_mounts[0].get("Source")
        != str(Path(root).expanduser().absolute() / CONFIG_FILE)
    ):
        raise DeploymentKitError("Gateway CA or configuration volume custody differs.")
    expected_names = {checked["ingress"]["networkName"]} | {
        route["networkName"] for route in checked["routes"].values()
    }
    if set(networks) != expected_names or not isinstance(container_id, str):
        raise DeploymentKitError("Gateway has an unexpected or missing network attachment.")
    peers: dict[str, str] = {}
    for name in sorted(expected_names):
        network = network_inspects.get(name)
        if not isinstance(network, dict):
            raise DeploymentKitError("Expected gateway bridge could not be observed.")
        if name == checked["ingress"]["networkName"]:
            spec = checked["ingress"]
        else:
            route = next(item for item in checked["routes"].values() if item["networkName"] == name)
            spec = route
        configs = network.get("IPAM", {}).get("Config", [])
        expected_slot = (
            "gateway-ingress"
            if name == checked["ingress"]["networkName"]
            else route["slotKey"]
        )
        if (
            network.get("Name") != name
            or network.get("Driver") != "bridge"
            or network.get("Scope") != "local"
            or network.get("Internal") is not False
            or network.get("EnableIPv6") is not False
            or network.get("Options", {}).get("com.docker.network.bridge.name") != spec["bridgeName"]
            or (network.get("Labels") or {}).get("com.project-forge.workstation-gateway") != "owned"
            or (network.get("Labels") or {}).get("com.project-forge.slot-key") != expected_slot
            or len(configs) != 1
            or configs[0].get("Subnet") != spec["subnet"]
            or configs[0].get("Gateway") != spec.get("gatewayIp", spec.get("gateway"))
            or configs[0].get("IPRange") != spec["ipRange"]
        ):
            raise DeploymentKitError("Gateway bridge IPAM identity differs from owned state.")
        members = network.get("Containers") or {}
        entry = networks[name]
        if (
            entry.get("NetworkID") != network.get("Id")
            or entry.get("IPAddress") != spec.get("peerIp", spec.get("proxyIp"))
        ):
            raise DeploymentKitError("Gateway peer IP or network identity drifted.")
        gateway_member = members.get(container_id)
        if (
            not isinstance(gateway_member, dict)
            or gateway_member.get("Name") != GATEWAY_CONTAINER
            or gateway_member.get("IPv4Address", "").split("/", 1)[0] != entry["IPAddress"]
            or gateway_member.get("IPv6Address")
        ):
            raise DeploymentKitError("Gateway bridge endpoint differs from the static Caddy peer.")
        if name == checked["ingress"]["networkName"]:
            if set(members) != {container_id}:
                raise DeploymentKitError("Ingress bridge contains an unknown endpoint.")
        else:
            app_ids = set(members) - {container_id}
            if len(app_ids) != 1:
                raise DeploymentKitError("Backend bridge must contain only its app and gateway.")
            app_entry = members[next(iter(app_ids))]
            if (
                app_entry.get("Name") in {None, GATEWAY_CONTAINER}
                or app_entry.get("IPv4Address", "").split("/", 1)[0] != route["appIp"]
                or app_entry.get("IPv6Address")
            ):
                raise DeploymentKitError("Backend bridge application endpoint is not the static app peer.")
        peers[name] = entry["IPAddress"]
    return {
        "containerName": GATEWAY_CONTAINER,
        "containerId": container_id,
        "containerImage": CADDY_IMAGE,
        "networkName": checked["ingress"]["networkName"],
        "networkId": networks[checked["ingress"]["networkName"]]["NetworkID"],
        "peerIp": checked["ingress"]["peerIp"],
        "attachments": peers,
        "dataVolume": checked["dataVolume"],
        "configVolume": checked["configVolume"],
    }


def windows_trust_observation(thumbprint: str) -> dict[str, Any]:
    """Read the existing exact Windows root observation; never mutate trust."""
    from .local_https_auth import _windows_trust_observation

    return _windows_trust_observation(thumbprint)


def _docker(argv: list[str], *, timeout: int = 60) -> str:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DeploymentKitError("Workstation gateway Docker operation failed.") from error
    if result.returncode != 0:
        raise DeploymentKitError("Workstation gateway Docker operation failed.")
    return result.stdout.strip()


def _journal_routes(root: Path) -> dict[str, dict[str, Any]]:
    journal = _load_journal(root)
    if journal is None:
        return {}
    try:
        routes: dict[str, dict[str, Any]] = {}
        for field in ("oldFiles", "newFiles"):
            snapshot = _decode_snapshot(journal[field])
            state_bytes = snapshot.get(STATE_FILE)
            if state_bytes is None:
                continue
            state = _validate_state(json.loads(state_bytes, object_pairs_hook=_unique_pairs))
            routes.update(state["routes"])
        return routes
    except (KeyError, TypeError) as error:
        raise DeploymentKitError("Workstation gateway mutation journal is malformed.") from error


def docker_callbacks(
    root: str | os.PathLike[str],
    state: dict[str, Any],
) -> tuple[Callable[[bytes], None], Callable[[bytes], None], Callable[[bytes], None]]:
    """Return explicit Docker-backed validation, Compose, and reload callbacks."""
    root_path = Path(root).expanduser().absolute()
    checked = _validate_state(state)

    def expected_authorities(config: bytes) -> list[str]:
        try:
            text = config.decode("utf-8")
        except UnicodeDecodeError as error:
            raise DeploymentKitError("Candidate Caddy configuration is not UTF-8.") from error
        matches = re.findall(
            r'\{http\.request\.hostport\}\s*==\s*("(?:\\.|[^"])*")',
            text,
        )
        try:
            authorities = [json.loads(value) for value in matches]
        except json.JSONDecodeError as error:
            raise DeploymentKitError("Candidate Caddy authority matcher is malformed.") from error
        return [gateway_core.validate_authority(value) for value in authorities]

    def operation_state(journal: dict[str, Any]) -> dict[str, Any]:
        snapshot = _decode_snapshot(journal["newFiles"])
        state_bytes = snapshot.get(STATE_FILE)
        if state_bytes is None:
            raise DeploymentKitError("Gateway mutation candidate has no canonical state.")
        return _validate_state(json.loads(state_bytes, object_pairs_hook=_unique_pairs))

    def operation_network_specs(state: dict[str, Any]) -> dict[str, dict[str, str]]:
        ingress = state["ingress"]
        specs = {
            ingress["networkName"]: {
                "bridgeName": ingress["bridgeName"],
                "subnet": ingress["subnet"],
                "gatewayIp": ingress["gateway"],
                "ipRange": ingress["ipRange"],
                "slotKey": "gateway-ingress",
            }
        }
        specs.update({
            route["networkName"]: {
                "bridgeName": route["bridgeName"],
                "subnet": route["subnet"],
                "gatewayIp": route["gatewayIp"],
                "ipRange": route["ipRange"],
                "slotKey": route["slotKey"],
            }
            for route in state["routes"].values()
        })
        return specs

    def cleanup_operation_resources(journal: dict[str, Any]) -> None:
        operation_id = journal["operationId"]
        specs = operation_network_specs(operation_state(journal))
        container_ids = _docker([
            "docker", "ps", "--quiet", "--all", "--no-trunc",
            "--filter", f"label=com.project-forge.gateway-operation={operation_id}",
        ]).splitlines()
        if len(container_ids) > 1:
            raise DeploymentKitError(
                "Ambiguous transaction-owned gateway containers; preserving them for reconciliation."
            )
        for container_id in container_ids:
            try:
                inspected = json.loads(_docker(["docker", "inspect", container_id]))
                if not isinstance(inspected, list) or len(inspected) != 1:
                    raise ValueError("unexpected container inspection")
                container = inspected[0]
            except (json.JSONDecodeError, TypeError, ValueError) as error:
                raise DeploymentKitError(
                    "Transaction-owned gateway container inspection is malformed; preserving it."
                ) from error
            labels = container.get("Config", {}).get("Labels") or {}
            if (
                container.get("Name") != "/" + GATEWAY_CONTAINER
                or container.get("Config", {}).get("Image") != CADDY_IMAGE
                or labels.get("com.project-forge.workstation-gateway") != "owned"
                or labels.get("com.project-forge.gateway-operation") != operation_id
            ):
                raise DeploymentKitError(
                    "Mismatched transaction-labeled container; preserving it for reconciliation."
                )
            _docker(["docker", "rm", "--force", container_id])

        network_ids = _docker([
            "docker", "network", "ls", "--quiet",
            "--filter", f"label=com.project-forge.gateway-operation={operation_id}",
        ]).splitlines()
        preserved: list[str] = []
        for network_id in network_ids:
            try:
                inspected = json.loads(_docker(["docker", "network", "inspect", network_id]))
                if not isinstance(inspected, list) or len(inspected) != 1:
                    raise ValueError("unexpected network inspection")
                network = inspected[0]
                name = network["Name"]
                spec = specs[name]
                labels = network.get("Labels") or {}
                configs = network.get("IPAM", {}).get("Config", [])
            except (DeploymentKitError, KeyError, json.JSONDecodeError, TypeError, ValueError):
                preserved.append(network_id)
                continue
            if (
                network.get("Driver") != "bridge"
                or network.get("EnableIPv6") is not False
                or network.get("Options", {}).get("com.docker.network.bridge.name")
                != spec["bridgeName"]
                or labels.get("com.project-forge.workstation-gateway") != "owned"
                or labels.get("com.project-forge.gateway-operation") != operation_id
                or labels.get("com.project-forge.slot-key") != spec["slotKey"]
                or len(configs) != 1
                or configs[0].get("Subnet") != spec["subnet"]
                or configs[0].get("Gateway") != spec["gatewayIp"]
                or configs[0].get("IPRange") != spec["ipRange"]
            ):
                preserved.append(network_id)
                continue
            if network.get("Containers"):
                preserved.append(network_id)
                continue
            _docker(["docker", "network", "rm", network_id])
        if preserved:
            raise DeploymentKitError(
                "Mismatched transaction-labeled networks were preserved for reconciliation: "
                + ", ".join(sorted(preserved))
            )

    def compose_up(compose_path: Path, operation_id: str | None) -> None:
        command = ["docker", "compose", "--file", str(compose_path)]
        if operation_id is None:
            _docker([*command, "up", "-d"])
            return
        overlay = root_path / "staging" / f"compose-{operation_id}.yaml"
        _atomic_write(
            overlay,
            (
                "services:\n"
                "  gateway:\n"
                "    labels:\n"
                f"      com.project-forge.gateway-operation: {operation_id}\n"
            ).encode("ascii"),
        )
        try:
            _docker([
                *command, "--file", str(overlay), "up", "-d",
            ])
        finally:
            _remove_owned(overlay)

    def validate(config: bytes) -> None:
        candidate = root_path / "staging" / "Caddyfile.validate"
        try:
            _atomic_write(candidate, config)
            _docker([
                "docker", "run", "--rm",
                "--volume", f"{candidate}:/etc/caddy/Caddyfile:ro",
                "--volume", f"{DATA_VOLUME}:/data",
                "--volume", f"{CONFIG_VOLUME}:/config",
                CADDY_IMAGE, "caddy", "validate", "--config", "/etc/caddy/Caddyfile",
            ])
            adapted = _docker([
                "docker", "run", "--rm",
                "--volume", f"{candidate}:/etc/caddy/Caddyfile:ro",
                "--volume", f"{DATA_VOLUME}:/data",
                "--volume", f"{CONFIG_VOLUME}:/config",
                CADDY_IMAGE, "caddy", "adapt", "--config", "/etc/caddy/Caddyfile",
                "--adapter", "caddyfile", "--pretty",
            ])
            gateway_core.verify_caddy_json_parity(
                adapted,
                adapted,
                expected_authorities=expected_authorities(config),
                expected_listener=checked["ingress"]["peerIp"],
            )
        finally:
            _remove_owned(candidate)

    def reconcile_compose(compose: bytes | None) -> None:
        journal = _load_journal(root_path)
        if compose is None:
            if journal is not None:
                cleanup_operation_resources(journal)
            return
        current_state = load_gateway_state(root_path)
        if current_state is None:
            raise DeploymentKitError("Cannot reconcile gateway networks without owned gateway state.")
        current = _validate_state(current_state)
        expected_compose = _managed_files(current, root_path)[COMPOSE_FILE]
        if compose != expected_compose:
            raise DeploymentKitError("Gateway Compose configuration differs from canonical state.")
        operation_id = None
        if journal is not None:
            new_snapshot = _decode_snapshot(journal["newFiles"])
            if compose == new_snapshot.get(COMPOSE_FILE):
                operation_id = journal["operationId"]
            else:
                cleanup_operation_resources(journal)
        networks = [{
            "networkName": current["ingress"]["networkName"],
            "bridgeName": current["ingress"]["bridgeName"],
            "subnet": current["ingress"]["subnet"],
            "gatewayIp": current["ingress"]["gateway"],
            "ipRange": current["ingress"]["ipRange"],
            "slotKey": "gateway-ingress",
        }]
        networks.extend({
            "networkName": route["networkName"],
            "bridgeName": route["bridgeName"],
            "subnet": route["subnet"],
            "gatewayIp": route["gatewayIp"],
            "ipRange": route["ipRange"],
            "slotKey": route["slotKey"],
        } for route in current["routes"].values())
        existing_names = set(
            _docker(["docker", "network", "ls", "--format", "{{.Name}}"]).splitlines()
        )
        for spec in networks:
            name = spec["networkName"]
            if name in existing_names:
                raw = _docker(["docker", "network", "inspect", name])
            else:
                _docker([
                    "docker", "network", "create", "--driver", "bridge",
                    "--subnet", spec["subnet"],
                    "--gateway", spec["gatewayIp"],
                    "--ip-range", spec["ipRange"],
                    "--ipv6=false",
                    "--opt", f"com.docker.network.bridge.name={spec['bridgeName']}",
                    "--label", "com.project-forge.workstation-gateway=owned",
                    "--label", f"com.project-forge.slot-key={spec['slotKey']}",
                    *(["--label", f"com.project-forge.gateway-operation={operation_id}"]
                      if operation_id is not None else []),
                    name,
                ])
                raw = _docker(["docker", "network", "inspect", name])
            try:
                inspected = json.loads(raw)
                item = inspected[0]
            except (json.JSONDecodeError, IndexError, TypeError) as error:
                raise DeploymentKitError("Managed gateway network inspection is malformed.") from error
            labels = item.get("Labels") or {}
            config = item.get("IPAM", {}).get("Config", [])
            if (
                item.get("Name") != name
                or item.get("Driver") != "bridge"
                or item.get("EnableIPv6") is not False
                or item.get("Options", {}).get("com.docker.network.bridge.name") != spec["bridgeName"]
                or labels.get("com.project-forge.workstation-gateway") != "owned"
                or labels.get("com.project-forge.slot-key") != spec["slotKey"]
                or len(config) != 1
                or config[0].get("Subnet") != spec["subnet"]
                or config[0].get("Gateway") != spec["gatewayIp"]
                or config[0].get("IPRange") != spec["ipRange"]
            ):
                raise DeploymentKitError("Existing bridge name is not the exact owned gateway network.")
        compose_up(root_path / COMPOSE_FILE, operation_id)
        retained = set(current["routes"])
        for slot_key, route in _journal_routes(root_path).items():
            if slot_key in retained or route["networkName"] not in existing_names:
                continue
            try:
                observed = json.loads(_docker([
                    "docker", "network", "inspect", route["networkName"],
                ]))[0]
            except (json.JSONDecodeError, IndexError, TypeError) as error:
                raise DeploymentKitError("Stale gateway backend network inspection is malformed.") from error
            route_labels = observed.get("Labels") or {}
            route_ipam = observed.get("IPAM", {}).get("Config", [])
            if (
                observed.get("Name") != route["networkName"]
                or observed.get("Driver") != "bridge"
                or observed.get("EnableIPv6") is not False
                or observed.get("Options", {}).get("com.docker.network.bridge.name") != route["bridgeName"]
                or route_labels.get("com.project-forge.workstation-gateway") != "owned"
                or route_labels.get("com.project-forge.slot-key") != slot_key
                or len(route_ipam) != 1
                or route_ipam[0].get("Subnet") != route["subnet"]
                or route_ipam[0].get("Gateway") != route["gatewayIp"]
                or route_ipam[0].get("IPRange") != route["ipRange"]
            ):
                raise DeploymentKitError("Stale gateway backend network identity differs; preserving it.")
            if observed.get("Containers"):
                raise DeploymentKitError(
                    "A removed gateway backend network still has application endpoints; preserving it."
                )
            _docker(["docker", "network", "rm", route["networkName"]])

    def reload(config: bytes) -> None:
        _docker([
            "docker", "exec", GATEWAY_CONTAINER,
            "caddy", "reload", "--config", "/etc/caddy/Caddyfile",
        ])
        adapted = _docker([
            "docker", "exec", GATEWAY_CONTAINER,
            "caddy", "adapt", "--config", "/etc/caddy/Caddyfile",
            "--adapter", "caddyfile", "--pretty",
        ])
        live = _docker([
            "docker", "exec", GATEWAY_CONTAINER,
            "wget", "-qO-", "http://127.0.0.1:2019/config/",
        ])
        gateway_core.verify_caddy_json_parity(
            adapted,
            live,
            expected_authorities=expected_authorities(config),
            expected_listener=checked["ingress"]["peerIp"],
        )

    return validate, reconcile_compose, reload


def observe_gateway_status(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Verify the read-only Docker peer and adapted/live Caddy configuration."""
    root_path = Path(root).expanduser().absolute()
    state = load_gateway_state(root_path)
    if state is None:
        return {"state": "uninitialized", "routeCount": 0, "mutated": False}
    checked = _validate_state(state)

    def inspect_json(argv: list[str], label: str) -> dict[str, Any]:
        try:
            values = json.loads(_docker(argv))
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
                raise ValueError("unexpected inspect result")
            return values[0]
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            raise DeploymentKitError(f"{label} inspection is malformed.") from error

    gateway = inspect_json(["docker", "inspect", GATEWAY_CONTAINER], "Gateway")
    network_names = [checked["ingress"]["networkName"]] + [
        route["networkName"] for route in checked["routes"].values()
    ]
    networks = {
        name: inspect_json(["docker", "network", "inspect", name], "Gateway network")
        for name in network_names
    }
    peer = verify_gateway_peer(checked, gateway, networks, root=root_path)
    applications: dict[str, dict[str, Any]] = {}
    for slot_key, route in checked["routes"].items():
        members = networks[route["networkName"]].get("Containers") or {}
        app_ids = set(members) - {peer["containerId"]}
        if len(app_ids) != 1:
            raise DeploymentKitError(
                "Backend bridge must contain only its app and gateway."
            )
        app_id = next(iter(app_ids))
        application = inspect_json(["docker", "inspect", app_id], "Application")
        if application.get("State", {}).get("Running") is not True:
            raise DeploymentKitError("Gateway application is not running.")
        applications[slot_key] = verify_application_isolation(route, application)
    adapted = _docker([
        "docker", "exec", GATEWAY_CONTAINER, "caddy", "adapt",
        "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile", "--pretty",
    ])
    live = _docker([
        "docker", "exec", GATEWAY_CONTAINER, "wget", "-qO-",
        "http://127.0.0.1:2019/config/",
    ])
    caddy = gateway_core.verify_caddy_json_parity(
        adapted,
        live,
        checked["routes"].values(),
        expected_listener=checked["ingress"]["peerIp"],
    )
    return {
        "state": "ready",
        "routeCount": len(checked["routes"]),
        "gateway": peer,
        "applications": applications,
        "caddy": caddy,
        "mutated": False,
    }


def wait_until_gateway_stable(
    root: str | os.PathLike[str],
    *,
    timeout_seconds: float = 30,
    observe: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = observe()
        if last.get("state") == "ready":
            return last
        time.sleep(0.25)
    raise DeploymentKitError(
        "Workstation gateway did not become ready; preserve route and CA custody for reconciliation."
    )
