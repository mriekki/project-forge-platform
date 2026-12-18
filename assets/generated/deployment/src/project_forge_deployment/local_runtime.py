"""Loopback-only immutable application deployment on the developer workstation."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import socket
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from .app_runtime import PRODUCTION_APP_DEPLOY_WRITE_PHRASE, normalize_app_spec
from .errors import DeploymentKitError
from .local_extensions import bindings, normalize_bindings, normalize_mounts, snapshot_material
from .profiles import config_root
from .local_sqlite import _load_metadata as _load_sqlite_metadata
from .local_scope import record_legacy_scope, refuse_volume_reservation, writer_lock

LOCAL_RUNTIME_SCHEMA_VERSION = 1
LOCAL_APP_DEPLOY_WRITE_PHRASE = "[LOCAL APP DEPLOY]"
LOOPBACK_ADDRESS = "127.0.0.1"

_LABEL_PREFIX = "com.mriekki.project-forge"
_LABEL_OWNER = f"{_LABEL_PREFIX}.owner-repo"
_LABEL_APP = f"{_LABEL_PREFIX}.app-slug"
_LABEL_ENV = f"{_LABEL_PREFIX}.environment"
_LABEL_SPEC = f"{_LABEL_PREFIX}.spec-sha256"
_LABEL_PLACEMENT = f"{_LABEL_PREFIX}.placement"


def _docker() -> str:
    executable = shutil.which("docker")
    if not executable:
        raise DeploymentKitError(
            "Docker is unavailable. Workstation-container deployment requires a working Docker CLI/engine."
        )
    completed = subprocess.run(
        [executable, "info", "--format", "{{.ServerVersion}}"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError("Docker engine is not ready" + (f": {detail}" if detail else "."))
    return executable


def _run(docker: str, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [docker, *args],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip() or f"exit {completed.returncode}"
        raise DeploymentKitError(f"Local Docker command failed: {detail}")
    return completed


def _host_port(value: int) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise DeploymentKitError("hostPort must be an integer from 1 through 65535.")
    return value


def _state_root(app_slug: str, environment: str) -> Path:
    return config_root() / "local-apps" / app_slug / environment


def _state_file(app_slug: str, environment: str) -> Path:
    return _state_root(app_slug, environment) / "deployment.json"


def _evidence_file(app_slug: str, environment: str) -> Path:
    return _state_root(app_slug, environment) / "deployment-evidence.jsonl"


def _data_dir(app_slug: str, environment: str) -> Path:
    return _state_root(app_slug, environment) / "data"


def _checked_data_path(app_slug: str, environment: str) -> Path:
    """Do not follow a redirected component below the trusted config root."""
    root = config_root()
    for component in (app_slug, environment):
        if not isinstance(component, str) or not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", component):
            raise DeploymentKitError("Invalid managed local runtime path identity.")
    path = root
    # Missing components are permitted for first creation. Existing ones
    # must be real directories, including the data leaf and metadata parent.
    try:
        for component in (None, "local-apps", app_slug, environment, "data"):
            if component is not None:
                path = path / component
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise DeploymentKitError("Managed local runtime path is redirected or not a directory; reconcile explicitly.")
    except OSError as error:
        raise DeploymentKitError("Cannot inspect managed local runtime path; reconcile explicitly.") from error
    return path


def _check_metadata_file(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise DeploymentKitError("Cannot inspect local runtime metadata.") from error
    if not stat.S_ISREG(info.st_mode):
        raise DeploymentKitError("Local deployment state or metadata is not a regular file; reconcile explicitly.")


def _safe_state_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    _check_metadata_file(path)
    _check_metadata_file(temporary)
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _append_evidence(app_slug: str, environment: str, value: dict[str, Any]) -> None:
    _checked_data_path(app_slug, environment)
    path = _evidence_file(app_slug, environment)
    _check_metadata_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as target:
        target.write(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")


def _load_state(app_slug: str, environment: str) -> dict[str, Any] | None:
    _checked_data_path(app_slug, environment)
    path = _state_file(app_slug, environment)
    _check_metadata_file(path)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError(f"Cannot read local deployment state {path}: {error}") from error
    if not isinstance(value, dict) or value.get("schemaVersion") not in (1, 2):
        raise DeploymentKitError(f"Unsupported local deployment state: {path}")
    return value


def normalize_local_spec(
    *,
    owner_repo: str,
    environment: str,
    app_slug: str,
    container_name: str,
    image: str,
    runtime_port: int,
    host_port: int,
    health_path: str,
    run_as: str,
    persistence_mode: str,
    data_container_path: str | None,
    environment_variables: dict[str, str] | Iterable[tuple[str, str]],
    additional_port_bindings: list[dict[str, int]] | None = None,
    read_only_mounts: list[dict[str, str]] | None = None,
    database_file: str | None = None,
    maintenance_environment: Iterable[tuple[str, str]] = (),
    production: bool = False,
) -> dict[str, Any]:
    if persistence_mode == "named-volume":
        from .local_spec import normalize_workstation_spec
        return normalize_workstation_spec(
            owner_repo=owner_repo, environment=environment, app_slug=app_slug, container_name=container_name,
            image=image, runtime_port=runtime_port, host_port=host_port, health_path=health_path,
            run_as=run_as, persistence_mode=persistence_mode, data_container_path=data_container_path,
            environment_variables=environment_variables, additional_port_bindings=additional_port_bindings,
            read_only_mounts=read_only_mounts, database_file=database_file,
            maintenance_environment=maintenance_environment, production=production,
        )
    base = normalize_app_spec(
        owner_repo=owner_repo,
        environment=environment,
        app_slug=app_slug,
        container_name=container_name,
        image=image,
        runtime_port=runtime_port,
        health_path=health_path,
        run_as=run_as,
        persistence_mode=persistence_mode,
        data_container_path=data_container_path,
        environment_variables=environment_variables,
    )
    base.pop("specSha256", None)
    base.update(
        {
            "schemaVersion": LOCAL_RUNTIME_SCHEMA_VERSION,
            "placement": "workstation",
            "isolation": "container",
            "exposure": "loopback",
            "hostAddress": LOOPBACK_ADDRESS,
            "hostPort": _host_port(host_port),
        }
    )
    extra_bindings = normalize_bindings(base["hostPort"], base["runtimePort"], additional_port_bindings or [])
    extra_mounts = normalize_mounts(base["appSlug"], base["environment"], read_only_mounts or [], base["persistence"]["dataContainerPath"])
    if extra_bindings:
        base["additionalPortBindings"] = extra_bindings
    if extra_mounts:
        base["readOnlyMounts"] = extra_mounts
    base["specSha256"] = hashlib.sha256(
        json.dumps(base, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return base


def _inspect_owned_container(docker: str, container_name: str) -> dict[str, Any] | None:
    inspected = _run(
        docker,
        [
            "container", "inspect",
            "--format",
            # HostConfig.Mounts is omitted by Docker for legacy -v binds.
            # Decode the containing object instead of requiring optional
            # keys in the CLI template (which fails on missing map entries).
            "{{json .Config.Labels}}\t{{json .NetworkSettings.Ports}}\t{{.State.Running}}\t{{json .Mounts}}\t{{json .HostConfig}}\t{{.Id}}\t{{.Image}}\t{{json .Config.Image}}\t{{json .Config.User}}",
            container_name,
        ],
        check=False,
    )
    if inspected.returncode != 0:
        detail = (inspected.stderr or "").lower()
        if "no such" in detail or "not found" in detail:
            return None
        raise DeploymentKitError(
            f"Unable to inspect local container {container_name}: Docker inspect returned exit {inspected.returncode}."
        )
    parts = inspected.stdout.strip().split("\t")
    if len(parts) != 9 or parts[2] not in {"true", "false"}:
        raise DeploymentKitError("Local Docker inspect returned malformed container evidence.")
    try:
        labels = json.loads(parts[0]) if parts[0] else {}
        ports = json.loads(parts[1]) if parts[1] else {}
        mounts = json.loads(parts[3]) if parts[3] else []
        host_config = json.loads(parts[4])
        image_reference = json.loads(parts[7])
        run_as = json.loads(parts[8])
        if not isinstance(host_config, dict):
            raise DeploymentKitError("Local Docker inspect returned malformed HostConfig evidence.")
        # Retain only the required evidence. Missing/null Mounts is not
        # evidence of an explicit safe bind; the resume guard still refuses.
        host_bindings = host_config.get("PortBindings")
        configured_binds = host_config.get("Binds")
        configured_mounts = host_config.get("Mounts")
    except json.JSONDecodeError as error:
        raise DeploymentKitError("Local Docker inspect returned malformed JSON evidence.") from error
    # Docker returns null for some empty maps/lists. Other malformed evidence
    # must not be converted into an apparently matching empty configuration.
    if (not isinstance(labels, (dict, type(None)))
            or not isinstance(ports, (dict, type(None)))
            or not isinstance(mounts, (list, type(None)))
            or not isinstance(host_bindings, (dict, type(None)))
            or not re.fullmatch(r"[0-9a-f]{64}", parts[5])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", parts[6])
            or not isinstance(image_reference, str) or not isinstance(run_as, str)
            or not isinstance(configured_binds, (list, type(None)))
            or not isinstance(configured_mounts, (list, type(None)))):
        raise DeploymentKitError("Local Docker inspect returned malformed identity or configuration evidence.")
    return {
        "labels": labels or {},
        "ports": ports or {},
        "mounts": mounts or [],
        "hostBindings": host_bindings or {},
        "running": parts[2] == "true",
        "containerId": parts[5],
        "imageId": parts[6],
        "imageReference": image_reference,
        "actualRunAs": run_as,
        "configuredBinds": configured_binds,
        "configuredMounts": configured_mounts,
    }


def _assert_owned_or_absent(
    docker: str,
    *,
    container_name: str,
    owner_repo: str,
    app_slug: str,
    environment: str,
) -> dict[str, Any] | None:
    existing = _inspect_owned_container(docker, container_name)
    if existing is None:
        return None
    labels = existing["labels"]
    identity = (labels.get(_LABEL_OWNER), labels.get(_LABEL_APP), labels.get(_LABEL_ENV))
    expected = (owner_repo, app_slug, environment)
    if identity != expected:
        raise DeploymentKitError(
            f"Container name '{container_name}' already exists but is not owned by "
            f"{owner_repo} / {app_slug} / {environment}; refusing replacement."
        )
    return existing


def _container_observation(name: str, info: dict[str, Any]) -> dict[str, Any]:
    labels = info["labels"]
    return {
        "containerName": name,
        **{key: info[key] for key in ("containerId", "imageId", "imageReference", "actualRunAs", "running",
                                      "configuredBinds", "configuredMounts")},
        "ownerRepo": labels.get(_LABEL_OWNER),
        "appSlug": labels.get(_LABEL_APP),
        "environment": labels.get(_LABEL_ENV),
        "specSha256": labels.get(_LABEL_SPEC),
        "actualPorts": info["ports"],
        "actualMounts": info["mounts"],
        "actualHostBindings": info["hostBindings"],
    }


def _managed_containers(docker: str) -> list[dict[str, Any]]:
    listed = _run(
        docker,
        ["ps", "-a", "--filter", f"label={_LABEL_PLACEMENT}=workstation", "--format", "{{.Names}}"],
    )
    result: list[dict[str, Any]] = []
    for name in sorted(line.strip() for line in listed.stdout.splitlines() if line.strip()):
        info = _inspect_owned_container(docker, name)
        if info is None:
            continue
        labels = info["labels"]
        if not all(labels.get(key) for key in (_LABEL_OWNER, _LABEL_APP, _LABEL_ENV, _LABEL_SPEC)):
            continue
        result.append(_container_observation(name, info))
    return result


def _http_healthy(spec: dict[str, Any], *, timeout: float = 2.0) -> bool:
    url = f"http://{LOOPBACK_ADDRESS}:{spec['hostPort']}{spec['healthPath']}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 400
    except (OSError, urllib.error.URLError):
        return False



def _actual_bindings(raw: dict[str, Any]) -> list[dict[str, int | str]]:
    result: list[dict[str, int | str]] = []
    if not isinstance(raw, dict):
        raise DeploymentKitError("Invalid Docker port-binding evidence.")
    for container, hosts in raw.items():
        if hosts is None:
            continue  # Exposed internally, not published on the host.
        if not isinstance(hosts, list) or not container.endswith("/tcp"):
            raise DeploymentKitError("Unexpected Docker port protocol or malformed binding evidence.")
        try:
            runtime = int(container.removesuffix("/tcp"))
            for host in hosts:
                result.append({"hostAddress": host["HostIp"], "hostPort": int(host["HostPort"]), "runtimePort": runtime})
        except (KeyError, ValueError, TypeError) as error:
            raise DeploymentKitError("Invalid Docker port-binding evidence.") from error
    return sorted(result, key=lambda item: (item["hostPort"], item["runtimePort"]))


def _expected_bindings(state: dict[str, Any]) -> list[dict[str, int | str]]:
    return sorted(({"hostAddress": LOOPBACK_ADDRESS, **item} for item in bindings(state)),
                  key=lambda item: (item["hostPort"], item["runtimePort"]))


def _actual_mounts(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise DeploymentKitError("Invalid Docker mount evidence.")
    try:
        return sorted(({"source": item["Source"], "target": item["Destination"],
                        "readOnly": not item["RW"], "type": item["Type"]} for item in raw),
                      key=lambda item: (item["target"], item["source"]))
    except (KeyError, TypeError) as error:
        raise DeploymentKitError("Invalid Docker mount evidence.") from error


def _expected_mounts(state: dict[str, Any]) -> list[dict[str, Any]]:
    expected = [{"source": item["source"], "target": item["target"], "readOnly": True, "type": "bind"}
                for item in state.get("readOnlyMounts", [])]
    if state["persistence"]["mode"] == "directory":
        expected.append({"source": str(_data_dir(state["appSlug"], state["environment"])),
                         "target": state["persistence"]["dataContainerPath"], "readOnly": False, "type": "bind"})
    return sorted(expected, key=lambda item: (item["target"], item["source"]))


def _config_drift(container: dict[str, Any], state: dict[str, Any] | None) -> bool:
    if not state or container["specSha256"] != state.get("specSha256"):
        return True
    try:
        actual = _actual_bindings(container["actualPorts"])
        host_config = _actual_bindings(container["actualHostBindings"])
        expected = _expected_bindings(state)
        live_bindings_match = actual == expected or (container["running"] is False and not actual)
        return (not live_bindings_match
                or host_config != expected
                or _actual_mounts(container["actualMounts"]) != _expected_mounts(state))
    except (DeploymentKitError, KeyError, TypeError, ValueError):
        return True


def _runtime_drift(container: dict[str, Any], state: dict[str, Any] | None) -> bool:
    """Verify the recorded runtime as well as its port and mount configuration."""
    if not state or any(container.get(key) != state.get(key) for key in (
            "ownerRepo", "appSlug", "environment", "containerName", "specSha256")):
        return True
    try:
        if (container["imageReference"] != state["image"]
                or container["actualRunAs"] != state["runAs"]):
            return True
        if state["persistence"]["mode"] == "directory":
            path = _checked_data_path(state["appSlug"], state["environment"])
            if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
                return True
        return _config_drift(container, state)
    except (DeploymentKitError, KeyError, TypeError, ValueError, OSError):
        return True


def _assert_bindable(
    ports: list[int], owned_ports: set[int], *, reuse_ports: set[int] | frozenset[int] = frozenset(),
) -> None:
    for port in ports:
        if port in owned_ports:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                # Linux can reuse a previously reusable TCP address during
                # TIME_WAIT, but an active listener still prevents the bind.
                # Never use SO_REUSEPORT or Windows address-sharing semantics.
                if port in reuse_ports and sys.platform == "linux":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind((LOOPBACK_ADDRESS, port))
        except OSError as error:
            raise DeploymentKitError(f"Loopback host port {port} is occupied or unavailable.") from error


def _preflight_material(docker: str, spec: dict[str, Any]) -> None:
    if not spec.get("readOnlyMounts"):
        return
    for mount in spec["readOnlyMounts"]:
        source = Path(mount["source"])
        checks: list[str] = []
        for path in [source, *sorted(source.rglob("*"))]:
            suffix = path.relative_to(source).as_posix()
            inside = mount["target"] if suffix == "." else mount["target"] + "/" + suffix
            checks.extend(["d:" + inside if path.is_dir() else "f:" + inside])
        args = ["run", "--rm", "--network", "none", "--read-only", "--pull", "never",
                "--user", spec["runAs"], "--mount",
                f"type=bind,source={mount['source']},target={mount['target']},readonly",
                "--entrypoint", "/bin/sh", spec["image"], "-c",
                'for item do path=${item#??}; case "$item" in d:*) [ -d "$path" ] && [ -r "$path" ] && [ -x "$path" ] ;; f:*) [ -f "$path" ] && [ -r "$path" ] ;; esac || exit 1; done',
                "--", *checks]
        result = _run(docker, args, check=False)
        if result.returncode != 0:
            raise DeploymentKitError(
                "Material preflight failed: configured container UID/GID cannot read approved material "
                "or the immutable image lacks /bin/sh. Existing runtime was not replaced."
            )


def local_inventory() -> dict[str, Any]:
    docker = _docker()
    applications: list[dict[str, Any]] = []
    for container in _managed_containers(docker):
        mounts = container.get("configuredMounts") or []
        if any(isinstance(mount, dict) and mount.get("Type") == "volume"
               for mount in mounts):
            from .local_volume_runtime import inventory_item
            applications.append(inventory_item(container))
            continue
        state = _load_state(container["appSlug"], container["environment"])
        item = dict(container)
        item.update(
            {
                "placement": "workstation",
                "isolation": "container",
                "exposure": "loopback",
                "hostAddress": LOOPBACK_ADDRESS,
                "hostPort": state.get("hostPort") if state else None,
                "image": state.get("image") if state else None,
                "runtimePort": state.get("runtimePort") if state else None,
                "healthPath": state.get("healthPath") if state else None,
                "httpHealthy": bool(state and container["running"] and _http_healthy(state)),
                "additionalPortBindings": state.get("additionalPortBindings", []) if state else [],
                "readOnlyMounts": state.get("readOnlyMounts", []) if state else [],
                "configurationDrift": _runtime_drift(container, state),
            }
        )
        applications.append(item)
    return {
        "schemaVersion": LOCAL_RUNTIME_SCHEMA_VERSION,
        "placement": "workstation",
        "isolation": "container",
        "exposure": "loopback",
        "applications": applications,
        "mutated": False,
    }


def _inventory_snapshot(inventory: dict[str, Any]) -> str:
    value = {
        "applications": [
            {
                key: item.get(key)
                for key in (
                    "containerName",
                    "containerId",
                    "imageId",
                    "imageReference",
                    "actualRunAs",
                    "configuredBinds",
                    "configuredMounts",
                    "actualHostBindings",
                    "actualPorts",
                    "actualMounts",
                    "ownerRepo",
                    "appSlug",
                    "environment",
                    "specSha256",
                    "running",
                    "hostPort",
                    "additionalPortBindings",
                    "readOnlyMounts",
                    "configurationDrift",
                )
            }
            for item in inventory["applications"]
        ]
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _assert_port_available(
    inventory: dict[str, Any], *, host_port: int, app_slug: str, environment: str
) -> None:
    for item in inventory["applications"]:
        owned = {item.get("hostPort")} | {mapping["hostPort"] for mapping in item.get("additionalPortBindings", [])}
        if host_port in owned and (item["appSlug"], item["environment"]) != (app_slug, environment):
            raise DeploymentKitError(
                f"Loopback host port {host_port} is already owned by "
                f"{item['appSlug']} / {item['environment']}."
            )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _storage_path(spec: dict[str, Any], state: dict[str, Any] | None) -> Path | None:
    """Read-only host-path check; known missing storage is refused."""
    path = _checked_data_path(spec["appSlug"], spec["environment"])
    if state is not None:
        for key in ("ownerRepo", "appSlug", "environment", "containerName"):
            if state.get(key) != spec[key]:
                raise DeploymentKitError("Recorded local deployment belongs to a different runtime identity.")
        if state.get("persistence") != spec["persistence"]:
            raise DeploymentKitError("Changing recorded local persistence requires explicit reconciliation.")
    _check_metadata_file(path.parent / "sqlite-local.json")
    metadata = _load_sqlite_metadata(spec["appSlug"], spec["environment"])
    if metadata is not None and any(metadata.get(key) != spec[key] for key in (
            "ownerRepo", "appSlug", "environment")):
        raise DeploymentKitError("Prepared local SQLite storage belongs to a different runtime identity.")
    if spec["persistence"]["mode"] != "directory":
        return None
    try:
        if path.exists() and (
                not path.is_dir() or not os.access(path, os.R_OK | os.X_OK)):
            raise DeploymentKitError("Local persistence directory is unusable; reconcile storage explicitly.")
        if (state is not None or metadata is not None) and not path.is_dir():
            raise DeploymentKitError("Recorded local persistence directory is missing; restore or reconcile storage explicitly.")
    except OSError as error:
        raise DeploymentKitError("Cannot inspect local persistence directory; reconcile storage explicitly.") from error
    return path


def _storage_binding(spec: dict[str, Any], state: dict[str, Any] | None) -> dict[str, Any] | None:
    path = _storage_path(spec, state)
    if path is None:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        if state is not None:
            raise DeploymentKitError("Recorded local persistence directory is missing; reconcile explicitly.")
        identity = None
    except OSError as error:
        raise DeploymentKitError("Cannot inspect local persistence identity.") from error
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise DeploymentKitError("Local persistence directory changed; reconcile explicitly.")
        identity = [info.st_dev, info.st_ino]
    return {"source": str(path), "identity": identity}


def _assert_storage_binding(
    spec: dict[str, Any], state: dict[str, Any] | None, expected: dict[str, Any] | None,
) -> None:
    if _storage_binding(spec, state) != expected:
        raise DeploymentKitError("Checked local persistence binding changed; review a fresh plan.")


def _require_explicit_persistent_bind(
    container: dict[str, Any], spec: dict[str, Any], storage: dict[str, Any] | None,
) -> None:
    """Inspect configured bind form, not only Docker's normalized Mounts."""
    if storage is None:
        return
    binds = container.get("configuredBinds", False)
    mounts = container.get("configuredMounts")
    message = ("Cannot verify new persistent runtime bind configuration: legacy -v or unverified explicit bind. "
               "Reconcile explicitly; no automatic replacement.")
    if binds not in (None, []) or not isinstance(mounts, list):
        raise DeploymentKitError(message)
    expected = {(item["source"], item["target"]): True for item in spec.get("readOnlyMounts", [])}
    expected[(storage["source"], spec["persistence"]["dataContainerPath"])] = False
    observed = {}
    for mount in mounts:
        if not isinstance(mount, dict):
            raise DeploymentKitError(message)
        options = mount.get("BindOptions")
        if options is None:
            options = {}
        if (set(mount) - {"Type", "Source", "Target", "ReadOnly", "Consistency", "BindOptions"}
                or mount.get("Type") != "bind"
                or not isinstance(mount.get("Source"), str)
                or not isinstance(mount.get("Target"), str)
                or type(mount.get("ReadOnly", False)) is not bool
                or mount.get("Consistency", "") not in ("", "default")
                or not isinstance(options, dict)
                or set(options) - {"Propagation", "NonRecursive", "CreateMountpoint",
                                   "ReadOnlyNonRecursive", "ReadOnlyForceRecursive"}
                or options.get("Propagation", "") not in ("", "rprivate")
                or any(options.get(key, False) is not False for key in (
                    "NonRecursive", "CreateMountpoint", "ReadOnlyNonRecursive", "ReadOnlyForceRecursive"))):
            raise DeploymentKitError(message)
        key = (mount["Source"], mount["Target"])
        if key in observed:
            raise DeploymentKitError(message)
        observed[key] = mount.get("ReadOnly", False)
    if observed != expected or len(observed) != len(spec.get("readOnlyMounts", [])) + 1:
        raise DeploymentKitError(message)


def _image_id(docker: str, image: str) -> str:
    result = _run(docker, ["image", "inspect", "--format", "{{.Id}}", image])
    identity = result.stdout.strip()
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", identity)
            or (image.startswith("sha256:") and image != identity)):
        raise DeploymentKitError("Local immutable image identity could not be verified.")
    return identity


def _verify_existing_image(docker: str, existing: dict[str, Any], spec: dict[str, Any]) -> None:
    if existing["imageId"] != _image_id(docker, spec["image"]):
        raise DeploymentKitError("Actual container image does not match the requested immutable image.")


def _observe_local_plan(
    spec: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, str]:
    refuse_volume_reservation(spec["appSlug"], spec["environment"])
    if spec.get("specSha256") != _digest({key: value for key, value in spec.items() if key != "specSha256"}):
        raise DeploymentKitError("Local deployment specification changed; review a fresh plan.")
    # Refuse path redirection before reading any selected runtime metadata.
    _checked_data_path(spec["appSlug"], spec["environment"])
    docker = _docker()
    observed = _assert_owned_or_absent(
        docker, container_name=spec["containerName"], owner_repo=spec["ownerRepo"],
        app_slug=spec["appSlug"], environment=spec["environment"],
    )
    inventory = local_inventory()
    matches = [item for item in inventory["applications"]
               if (item["appSlug"], item["environment"]) == (spec["appSlug"], spec["environment"])]
    if len(matches) > 1 or bool(matches) != (observed is not None):
        raise DeploymentKitError("Local runtime identity is ambiguous or changed during observation; reconcile explicitly.")
    existing = matches[0] if matches else None
    if existing is not None and observed is not None:
        observed_row = _container_observation(spec["containerName"], observed)
        if (observed["labels"].get(_LABEL_PLACEMENT) != "workstation"
                or any(existing.get(key) != value for key, value in observed_row.items())):
            raise DeploymentKitError("Local runtime identity is ambiguous or changed during observation; reconcile explicitly.")
    state = _load_state(spec["appSlug"], spec["environment"])
    storage = _storage_binding(spec, state)
    if existing and (not state or existing.get("configurationDrift", True)
                     or _runtime_drift(existing, state)):
        raise DeploymentKitError("Existing managed Docker runtime has configuration drift; do not replace it automatically.")
    for mapping in bindings(spec):
        _assert_port_available(inventory, host_port=mapping["hostPort"],
                               app_slug=spec["appSlug"], environment=spec["environment"])
    action = "update" if existing else "create"
    if existing and existing["specSha256"] == spec["specSha256"]:
        if _runtime_drift(existing, spec) or state.get("healthPath") != spec["healthPath"]:
            raise DeploymentKitError("Recorded runtime differs from the exact requested spec; reconcile explicitly.")
        _verify_existing_image(docker, existing, spec)
        if existing["running"] and not existing["httpHealthy"]:
            raise DeploymentKitError("Exact local runtime is running but unhealthy; inspect it before retrying.")
        action = "unchanged" if existing["running"] else "resume"
        if action == "resume" and storage is not None:
            # No directory-backed backend is qualified for the approved-path
            # guarantee at start. Do not replace the container as a fallback.
            raise DeploymentKitError(
                "Automatic resume of directory-backed local runtimes is unavailable: "
                "Docker storage-path admission is not qualified. Reconcile storage explicitly; "
                "no automatic start or replacement."
            )
    plan = {
        "action": "deploy",
        "placement": "workstation",
        "isolation": "container",
        "exposure": "loopback",
        "publicExposure": False,
        "hostAddress": LOOPBACK_ADDRESS,
        "hostPort": spec["hostPort"],
        "environment": spec["environment"],
        "appSlug": spec["appSlug"],
        "ownerRepo": spec["ownerRepo"],
        "containerName": spec["containerName"],
        "image": spec["image"],
        "runtimePort": spec["runtimePort"],
        "healthPath": spec["healthPath"],
        "persistenceMode": spec["persistence"]["mode"],
        "storageBinding": storage,
        "changeType": action,
        "previousImage": existing.get("image") if existing else None,
        "previousContainerId": existing["containerId"] if existing else None,
        "stateSnapshot": _digest(state),
        "inventorySnapshot": _inventory_snapshot(inventory),
        **({"materialSnapshot": snapshot_material(spec)} if spec.get("readOnlyMounts") else {}),
        **({"additionalPortBindings": spec["additionalPortBindings"]} if spec.get("additionalPortBindings") else {}),
        **({"readOnlyMounts": spec["readOnlyMounts"]} if spec.get("readOnlyMounts") else {}),
        "spec": spec,
    }
    return plan, inventory, existing, state, docker


def plan_local_deploy(spec: dict[str, Any]) -> dict[str, Any]:
    if spec["persistence"]["mode"] == "named-volume":
        from .local_volume_runtime import plan
        return plan(spec)
    return _observe_local_plan(spec)[0]


def local_deploy_write_phrase(plan: dict[str, Any]) -> str:
    return PRODUCTION_APP_DEPLOY_WRITE_PHRASE if plan["environment"] == "production" else LOCAL_APP_DEPLOY_WRITE_PHRASE


def _container_args(spec: dict[str, Any], *, persistence_source: str | None = None) -> list[str]:
    args = [
        "run",
        "-d",
        "--name",
        spec["containerName"],
        "--restart",
        "unless-stopped",
        "--user",
        spec["runAs"],
        "-p",
        f"{LOOPBACK_ADDRESS}:{spec['hostPort']}:{spec['runtimePort']}",
        "--label",
        f"{_LABEL_OWNER}={spec['ownerRepo']}",
        "--label",
        f"{_LABEL_APP}={spec['appSlug']}",
        "--label",
        f"{_LABEL_ENV}={spec['environment']}",
        "--label",
        f"{_LABEL_SPEC}={spec['specSha256']}",
        "--label",
        f"{_LABEL_PLACEMENT}=workstation",
    ]
    for mapping in spec.get("additionalPortBindings", []):
        args.extend(["-p", f"{LOOPBACK_ADDRESS}:{mapping['hostPort']}:{mapping['runtimePort']}"])
    for mount in spec.get("readOnlyMounts", []):
        args.extend(["--mount", f"type=bind,source={mount['source']},target={mount['target']},readonly"])
    if spec["persistence"]["mode"] == "directory":
        data_dir = _checked_data_path(spec["appSlug"], spec["environment"])
        if persistence_source is not None and str(data_dir) != persistence_source:
            raise DeploymentKitError("Checked local persistence source changed before mount rendering.")
        source = persistence_source if persistence_source is not None else str(data_dir)
        # Render only. Apply checks storage and explicitly prepares first
        # creation. An explicit bind does not guarantee atomic source admission
        # on every backend (in particular, translated Desktop mounts).
        fields = io.StringIO()
        csv.writer(fields, lineterminator="\n").writerow(
            ["type=bind", f"source={source}", f"target={spec['persistence']['dataContainerPath']}"])
        args.extend(["--mount", fields.getvalue().removesuffix("\n")])
    for key, value in spec["environmentVariables"].items():
        args.extend(["-e", f"{key}={value}"])
    args.append(spec["image"])
    return args


def _wait_for_health(spec: dict[str, Any], *, timeout_seconds: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _http_healthy(spec):
            return
        time.sleep(1.0)
    raise DeploymentKitError(
        f"Local application failed loopback health check at "
        f"http://{LOOPBACK_ADDRESS}:{spec['hostPort']}{spec['healthPath']}."
    )


def _persist_state(spec: dict[str, Any]) -> None:
    value = {
        "schemaVersion": 2 if spec.get("additionalPortBindings") or spec.get("readOnlyMounts") else LOCAL_RUNTIME_SCHEMA_VERSION,
        **({"additionalPortBindings": spec["additionalPortBindings"]} if spec.get("additionalPortBindings") else {}),
        **({"readOnlyMounts": spec["readOnlyMounts"]} if spec.get("readOnlyMounts") else {}),
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "containerName": spec["containerName"],
        "image": spec["image"],
        "specSha256": spec["specSha256"],
        "runtimePort": spec["runtimePort"],
        "hostPort": spec["hostPort"],
        "hostAddress": LOOPBACK_ADDRESS,
        "healthPath": spec["healthPath"],
        "runAs": spec["runAs"],
        "persistence": spec["persistence"],
        "placement": "workstation",
        "isolation": "container",
        "exposure": "loopback",
        "environmentVariableNames": sorted(spec["environmentVariables"]),
    }
    _checked_data_path(spec["appSlug"], spec["environment"])
    _safe_state_write(_state_file(spec["appSlug"], spec["environment"]), value)


def _verified_result(
    docker: str, spec: dict[str, Any], *, image_id: str, storage: dict[str, Any] | None,
    container_id: str | None = None,
) -> dict[str, Any]:
    actual = _assert_owned_or_absent(
        docker, container_name=spec["containerName"], owner_repo=spec["ownerRepo"],
        app_slug=spec["appSlug"], environment=spec["environment"],
    )
    if actual is None or not actual["running"]:
        raise DeploymentKitError("Local deployment is not running after health verification.")
    labels = actual["labels"]
    observed = _container_observation(spec["containerName"], actual)
    if (actual["imageId"] != image_id
            or labels.get(_LABEL_PLACEMENT) != "workstation"
            or (container_id is not None and actual["containerId"] != container_id)
            or _runtime_drift(observed, spec)):
        raise DeploymentKitError("Local Docker identity or configuration does not match the approved spec.")
    _require_explicit_persistent_bind(observed, spec, storage)
    return actual


def _resume_failure(docker: str, spec: dict[str, Any], existing: dict[str, Any]) -> str:
    """Stop only the same attributable container; never remove or recreate it."""
    identity = existing["containerId"]
    expected = {_LABEL_OWNER: spec["ownerRepo"], _LABEL_APP: spec["appSlug"],
                _LABEL_ENV: spec["environment"], _LABEL_SPEC: spec["specSha256"],
                _LABEL_PLACEMENT: "workstation"}
    try:
        actual = _inspect_owned_container(docker, identity)
        if actual is None:
            return "original container absent; inspect before retrying"
        if (actual["containerId"] != identity or actual["imageId"] != existing["imageId"]
                or any(actual["labels"].get(key) != value for key, value in expected.items())):
            return "ownership changed; stop not attempted; inspect before retrying"
        if actual["running"]:
            _run(docker, ["stop", identity])
        after = _inspect_owned_container(docker, identity)
        if after and after["containerId"] == identity and not after["running"]:
            return "exact container stopped; data and accepted state not verified by stop"
        return "stop not verified; inspect before retrying"
    except (Exception, KeyboardInterrupt):
        return "stop or observation failed; inspect before retrying"


def _final_inventory(spec: dict[str, Any], identity: str, *, action: str) -> dict[str, Any]:
    final = local_inventory()
    matches = [item for item in final["applications"]
               if (item["appSlug"], item["environment"]) == (spec["appSlug"], spec["environment"])]
    if (len(matches) != 1 or matches[0]["containerId"] != identity
            or matches[0]["ownerRepo"] != spec["ownerRepo"]
            or matches[0]["specSha256"] != spec["specSha256"]
            or not matches[0]["httpHealthy"] or matches[0].get("configurationDrift", True)):
        raise DeploymentKitError("Local runtime readiness evidence does not match the approved identity.")
    final.update(mutated=True, changeType=action)
    return final


def apply_local_deploy(plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(plan, dict) or not isinstance(plan.get("spec"), dict):
        raise DeploymentKitError("Malformed local application deployment plan.")
    spec = plan["spec"]
    if spec["persistence"]["mode"] == "named-volume":
        from .local_volume_runtime import apply
        return apply(plan)
    if plan.get("changeType") == "unchanged":
        return _apply_legacy_deploy(plan, spec)
    with writer_lock(spec["appSlug"], spec["environment"]):
        return _apply_legacy_deploy(plan, spec)


def _apply_legacy_deploy(plan: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    fresh, current, existing, state, docker = _observe_local_plan(spec)
    if fresh != plan:
        raise DeploymentKitError("Local application state or inventory changed after plan review; create a fresh plan.")
    action = fresh["changeType"]
    storage = fresh["storageBinding"]
    if action == "unchanged":
        # The new observation was healthy and exactly matches the approved
        # read-only plan. Never fall through to a write if it changes.
        return {**current, "mutated": False, "changeType": action}
    previous_ports = {item["hostPort"] for item in bindings(existing)} if existing else set()
    owned_ports = previous_ports if existing and existing["running"] else set()
    ports = [item["hostPort"] for item in bindings(spec)]
    # A stopped exact-owned runtime has no live publication to skip. Reuse
    # TCP address semantics only on its previously configured requested ports.
    reuse_ports = previous_ports.intersection(ports) if existing and not existing["running"] else set()
    _assert_bindable(ports, owned_ports, reuse_ports=reuse_ports)
    if action == "resume":
        assert existing is not None
        _preflight_material(docker, spec)
        rechecked, _, _, _, _ = _observe_local_plan(spec)
        if rechecked != plan:
            raise DeploymentKitError("Local runtime changed before resume; review a fresh plan.")
        _assert_bindable(ports, set(), reuse_ports=reuse_ports)
        _assert_storage_binding(spec, state, storage)
        record_legacy_scope(spec["appSlug"], spec["environment"])
        stage = "start"
        try:
            started = _run(docker, ["start", existing["containerId"]], check=False)
            if started.returncode != 0:
                raise DeploymentKitError(f"Docker start returned exit {started.returncode}.")
            stage = "health verification"
            _wait_for_health(spec)
            stage = "identity and state verification"
            _verified_result(docker, spec, image_id=existing["imageId"], storage=storage,
                             container_id=existing["containerId"])
            recorded = _load_state(spec["appSlug"], spec["environment"])
            if _digest(recorded) != plan["stateSnapshot"]:
                raise DeploymentKitError("Accepted deployment state changed during resume.")
            _assert_storage_binding(spec, recorded, storage)
            result = _final_inventory(spec, existing["containerId"], action=action)
            _assert_storage_binding(spec, recorded, storage)
            return result
        except (Exception, KeyboardInterrupt) as error:
            outcome = _resume_failure(docker, spec, existing)
            # Start failures report the exit code, not arbitrary Docker stderr.
            # Preserve the existing controlled health/verification diagnostics.
            detail = str(error) if isinstance(error, DeploymentKitError) else type(error).__name__
            raise DeploymentKitError(
                f"Local resume failed during {stage}: {detail} Closure: {outcome}.") from error

    # Preserve the established create/changed-spec deployment behavior.
    # All detectable preflight and storage checks precede replacement.
    evidence_base = {
        "schemaVersion": LOCAL_RUNTIME_SCHEMA_VERSION,
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "containerName": spec["containerName"],
        "image": spec["image"],
        "specSha256": spec["specSha256"],
        "placement": "workstation",
        "exposure": "loopback",
    }
    try:
        if spec.get("imageSource") != "local-image-id":
            _run(docker, ["pull", spec["image"]])
        image_id = _image_id(docker, spec["image"])
        _preflight_material(docker, spec)
        rechecked, _, _, _, _ = _observe_local_plan(spec)
        if rechecked != plan:
            raise DeploymentKitError("Local application state or material changed before replacement.")
        _assert_bindable(ports, owned_ports, reuse_ports=reuse_ports)
        _assert_storage_binding(spec, state, storage)
        record_legacy_scope(spec["appSlug"], spec["environment"])
        if storage is not None and storage["identity"] is None:
            # Only authorized first creation can establish a missing directory.
            data_dir = Path(storage["source"])
            try:
                data_dir.mkdir(parents=True, exist_ok=False)
            except OSError as error:
                raise DeploymentKitError("Unable to prepare fresh local persistence.") from error
            created = _storage_binding(spec, state)
            if (created is None or created["source"] != storage["source"]
                    or created["identity"] is None):
                raise DeploymentKitError("Fresh local persistence binding could not be verified.")
            storage = created
        args = _container_args(spec, persistence_source=storage["source"] if storage else None)
        _assert_storage_binding(spec, state, storage)
        if existing is not None:
            _run(docker, ["rm", "-f", existing["containerId"]])
        _assert_storage_binding(spec, state, storage)
        _run(docker, args)
        _wait_for_health(spec)
    except DeploymentKitError:
        _append_evidence(spec["appSlug"], spec["environment"], {**evidence_base, "outcome": "failed"})
        raise
    try:
        _assert_storage_binding(spec, state, storage)
        actual = _verified_result(docker, spec, image_id=image_id, storage=storage)
        _assert_storage_binding(spec, state, storage)
        _persist_state(spec)
        final = _final_inventory(spec, actual["containerId"], action=action)
        _assert_storage_binding(spec, _load_state(spec["appSlug"], spec["environment"]), storage)
    except DeploymentKitError:
        _append_evidence(spec["appSlug"], spec["environment"],
                         {**evidence_base, "outcome": "failed", "reason": "post-deploy-verification"})
        raise
    _append_evidence(spec["appSlug"], spec["environment"], {**evidence_base, "outcome": "ready"})
    return final


__all__ = [
    "LOCAL_APP_DEPLOY_WRITE_PHRASE",
    "LOOPBACK_ADDRESS",
    "apply_local_deploy",
    "local_deploy_write_phrase",
    "local_inventory",
    "normalize_local_spec",
    "plan_local_deploy",
]
