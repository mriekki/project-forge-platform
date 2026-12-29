"""Opt-in, trusted non-Production SSH forwarding; no remote writes or daemon."""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from .app_runtime import (
    _container_name, _health_path, _owner_repo, _runtime_port, _slug, build_remote_script,
)
from .errors import DeploymentKitError
from .keys import agent_status
from .profiles import config_root, load_profile, validate_target_name
from .project_topology import TOPOLOGY_FILE, _environment, _read_topology
from .security import check_ssh_material_security, validate_target_trust_file
from .ssh import required_tool, resolve_addresses, ssh_args

WARNING = (
    "Trusted non-Production only. Stop before any runtime replacement/removal. "
    "Container IP reuse can misdirect a still-open listener; no continuous identity check. "
    "Other local processes can connect; application authorization still applies."
)
TIMEOUT = 20
HEX = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[0-9a-f]{12}")
USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
RELEASE = re.compile(r"sha256-[0-9a-f]{64}-[0-9a-f]{16}")
SCOPE_FIELDS = ("target", "owner", "app", "environment", "localPort")


def fail(message: str) -> None:
    raise DeploymentKitError(message)


def scope_for(target: str, owner: str, app: str, environment: str, port: int) -> dict:
    if not sys.platform.startswith("linux"):
        fail("Private tunnels initially support Linux/WSL2 OpenSSH only.")
    return dict(target=validate_target_name(target), owner=_owner_repo(owner),
                app=_slug(app, "appSlug"), environment=_slug(environment, "environment"),
                localPort=_runtime_port(port))


def classify(scope: dict, non_production: bool, root: Path = Path(".")) -> None:
    if not non_production or re.search(r"(?:^|-)(?:prod|production)(?:-|$)", scope["environment"]):
        fail("An explicit trusted non-Production environment is required.")
    topology = root / TOPOLOGY_FILE
    if topology.exists() or topology.is_symlink():
        _, _, data = _read_topology(root)
        _, env = _environment(data, scope["environment"])
        if (env.get("role") != "non-production" or env.get("placement") != "remote-target"
                or env.get("adapter") != "remote-ssh" or env.get("bindingState") != "configured"
                or env.get("targetProfile") != scope["target"]):
            fail("Selected environment is Production, unresolved, or differs from its topology binding.")
    # Older Projects have no topology. Explicit classification is an operator
    # assertion, not a claim that the host can independently classify them.


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def peer_address(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
        if getattr(address, "scope_id", None) or address.is_unspecified or address.is_multicast:
            raise ValueError
        return str(address)
    except (ValueError, TypeError):
        fail("Invalid selected SSH address.")


def binding_address(value: str) -> str:
    try:
        interface = ipaddress.IPv4Interface(value)
        addr = interface.ip
        if (not re.fullmatch(r"[0-9.]+/[0-9]{1,2}", value) or addr.is_loopback
                or addr.is_multicast or addr.is_unspecified or addr.is_link_local
                or addr.is_reserved or addr in (interface.network.network_address,
                                                interface.network.broadcast_address)):
            raise ValueError
        return str(interface)
    except (ValueError, TypeError):
        fail("Invalid managed bridge IPv4 endpoint.")


def bounded(args: list[str], *, payload: bytes | None = None, capture: bool = False):
    try:
        return subprocess.run(args, input=payload, stdin=subprocess.DEVNULL if payload is None else None,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        fail("Bounded OpenSSH operation unavailable or timed out.")


def trusted_profile(target: str) -> tuple[dict, str]:
    profile = load_profile(target)
    identity, trust = Path(profile["identityFile"]), Path(profile["knownHostsFile"])
    check_ssh_material_security(identity, trust)
    validate_target_trust_file(profile)
    try:
        agent = agent_status(profile, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        fail("Dedicated SSH agent inspection unavailable.")
    if not agent.get("loaded"):
        fail("Dedicated SSH key is not loaded; use the existing target agent-session explicitly.")
    fingerprint = digest([profile, hashlib.sha256(trust.read_bytes()).hexdigest(),
                          agent["identityFingerprint"]])
    return profile, fingerprint


def parse_endpoint(output: bytes, scope: dict) -> dict:
    try:
        lines = output.decode("utf-8", errors="strict").splitlines()
        if len(lines) != 1:
            raise ValueError
        fields = lines[0].split("\t")
        if len(fields) != 13 or fields[0] != "TUNNEL" or fields[1:4] != [
            scope["owner"], scope["app"], scope["environment"]
        ]:
            raise ValueError
        _, _, _, _, container, cid, network, endpoint, address, spec, release, port, path = fields
        if not re.fullmatch(r"[1-9][0-9]{0,4}", port):
            raise ValueError
        health = base64.b64decode(path, validate=True).decode("utf-8")
        return checked_binding(dict(container=container, containerId=cid, networkId=network,
                                    endpointId=endpoint, address=address, spec=spec, release=release,
                                    port=int(port), health=health))
    except (ValueError, UnicodeError, TypeError):
        fail("Malformed or wrong-owner managed tunnel endpoint.")


def checked_binding(binding: dict) -> dict:
    fields = {"container", "containerId", "networkId", "endpointId", "address", "spec", "release", "port", "health"}
    if not isinstance(binding, dict) or set(binding) != fields:
        fail("Invalid tunnel endpoint record.")
    if any(not isinstance(binding[k], str) or not HEX.fullmatch(binding[k])
           for k in ("containerId", "networkId", "endpointId", "spec")):
        fail("Invalid managed container/network identity.")
    if not isinstance(binding["release"], str) or not RELEASE.fullmatch(binding["release"]) or not binding["release"].endswith("-" + binding["spec"][:16]):
        fail("Invalid managed release identity.")
    _container_name(binding["container"])
    _runtime_port(binding["port"])
    _health_path(binding["health"])
    if binding["health"].startswith("//") or binding_address(binding["address"]) != binding["address"]:
        fail("Invalid managed health path or endpoint.")
    return binding


def tunnel_ssh_args(profile: dict, peer: str, *, command: str = "true", forwarding: bool = False) -> list[str]:
    return ssh_args(profile, peer, command=command, forwarding=forwarding)


def observe(scope: dict, *, expected_peer: str | None = None) -> tuple[dict, dict]:
    profile, fingerprint = trusted_profile(scope["target"])
    addresses = [peer_address(a) for a in resolve_addresses(profile)]
    if expected_peer is not None:
        if expected_peer not in addresses:
            fail("Previously verified target address changed.")
        addresses = [expected_peer]
    for peer in addresses:
        if bounded(tunnel_ssh_args(profile, peer)).returncode == 0:
            break
    else:
        fail("Strict public-key target verification failed.")
    # Arguments have already passed the existing restrictive scope validators.
    command = "sudo -n bash -s -- tunnel-endpoint " + " ".join(
        scope[k] for k in ("owner", "app", "environment"))
    result = bounded(tunnel_ssh_args(profile, peer, command=command),
                     payload=build_remote_script().encode("utf-8"), capture=True)
    if result.returncode:
        fail("Read-only exact managed application endpoint observation refused.")
    binding = parse_endpoint(result.stdout, scope)
    # Detect changed trust/profile while the observation ran.
    current, current_fingerprint = trusted_profile(scope["target"])
    if fingerprint != current_fingerprint or current != profile:
        fail("Target trust or selected profile changed during observation.")
    return profile, dict(peer=peer, user=profile["user"], sshPort=profile["port"],
                         trust=fingerprint, binding=binding)


def _private(path: Path, kind: str):
    info = path.lstat()
    expected = {"directory": stat.S_ISDIR, "file": stat.S_ISREG, "socket": stat.S_ISSOCK}[kind]
    if (not expected(info.st_mode) or info.st_uid != os.getuid()
            or (kind != "socket" and info.st_mode & 0o077)):
        fail("Unsafe local tunnel directory, receipt, lock or socket.")
    return info


def _root() -> Path:
    raw = Path(os.environ.get("PROJECT_FORGE_HOME", str(Path.home() / ".project-forge"))).expanduser()
    if not raw.is_absolute() or raw != config_root():
        fail("Tunnel config root must be an absolute non-symlink path.")
    for parent in reversed((raw, *raw.parents)):
        if parent.is_symlink() or (parent / ".git").exists():
            fail("Tunnel storage must be outside repositories and symlink paths.")
        if parent.exists():
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                fail("Unsafe tunnel storage directory chain.")
        else:
            parent.mkdir(mode=0o700)
    directory = raw / "tunnels"
    directory.mkdir(mode=0o700, exist_ok=True)
    _private(directory, "directory")
    return directory


def session_dir(scope: dict) -> Path:
    root = _root()
    directory = root / digest(scope)[:16]
    # OpenSSH appends a temporary suffix during control socket creation.
    if len(os.fsencode(directory / ("s" + "0" * 12))) > 80:
        fail("Private control socket path too long; use a short trusted Project Forge home.")
    directory.mkdir(mode=0o700, exist_ok=True)
    _private(directory, "directory")
    return directory


@contextmanager
def session_lock(scope: dict):
    import fcntl
    directory = session_dir(scope)
    lock = directory / "lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        _private(lock, "file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Another operation for this exact tunnel is active.")
        yield directory
    finally:
        os.close(fd)


def socket_path(directory: Path, receipt: dict) -> Path:
    token = receipt.get("token")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        fail("Invalid private tunnel session identity.")
    return directory / ("s" + token)


def receipt_local_port(receipt: dict) -> int:
    return _runtime_port(receipt.get("bindPort", receipt["scope"]["localPort"]))


def read_receipt(directory: Path, scope: dict, *, binding_validator=checked_binding) -> dict | None:
    path = directory / "receipt.json"
    if not path.exists() and not path.is_symlink():
        if any(p.name != "lock" for p in directory.iterdir()):
            fail("Unowned tunnel artifacts; no control command or cleanup attempted.")
        return None
    _private(path, "file")
    if path.stat().st_size > 16384:
        fail("Invalid tunnel receipt.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        required = {"schema", "scope", "token", "state", "observation"}
        if (not isinstance(value, dict) or not required.issubset(value)
                or set(value) - required - {"bindPort"}
                or value["schema"] != 1 or value["scope"] != scope
                or value["state"] not in ("starting", "ready", "stopped")):
            raise ValueError
        if "bindPort" in value:
            if scope.get("kind") != "remote-auth":
                raise ValueError
            _runtime_port(value["bindPort"])
        sock = socket_path(directory, value)
        obs = value["observation"]
        if (set(obs) != {"peer", "user", "sshPort", "trust", "binding"}
                or peer_address(obs["peer"]) != obs["peer"] or not USER.fullmatch(obs["user"])
                or not HEX.fullmatch(obs["trust"])):
            raise ValueError
        _runtime_port(obs["sshPort"])
        binding_validator(obs["binding"])
        # A stopped receipt cannot license an unexpected socket; ambiguous
        # temporary master sockets likewise remain untouched.
        if any(p.name not in ("lock", "receipt.json", sock.name) for p in directory.iterdir()):
            fail("Unexpected tunnel artifacts; preserve them for local diagnosis.")
        if sock.exists() or sock.is_symlink():
            _private(sock, "socket")
            if value["state"] == "stopped":
                fail("Unexpected socket for stopped tunnel.")
        return value
    except (ValueError, TypeError, KeyError, UnicodeError):
        fail("Invalid or mismatched private tunnel receipt.")


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate receipt key")
        data[key] = value
    return data


def save_receipt(directory: Path, receipt: dict) -> None:
    fd, name = tempfile.mkstemp(prefix=".receipt-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, directory / "receipt.json")
        # Retain the intent across interruption before launching OpenSSH.
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def master_args(profile: dict, receipt: dict, sock: Path) -> list[str]:
    obs, scope = receipt["observation"], receipt["scope"]
    binding = checked_binding(obs["binding"])
    address = str(ipaddress.IPv4Interface(binding["address"]).ip)
    port = receipt_local_port(receipt)
    args = tunnel_ssh_args(profile, obs["peer"], forwarding=True)
    # Use the strict argv except its normal remote command; no caller-supplied
    # OpenSSH flags, config, arbitrary forwarding or host port publication.
    return args[:-2] + [
        "-M", "-S", str(sock), "-o", "ControlPersist=no",
        "-o", "GatewayPorts=no", "-o", "ExitOnForwardFailure=yes",
        "-o", "StreamLocalBindUnlink=no",
        "-N", "-T", "-f", "-L", f"127.0.0.1:{port}:{address}:{binding['port']}",
        args[-2],
    ]


def control(directory: Path, receipt: dict, operation: str) -> bool:
    if operation not in ("check", "exit"):
        fail("Unsupported local control operation.")
    sock = socket_path(directory, receipt)
    if not sock.exists() and not sock.is_symlink():
        return False
    _private(sock, "socket")
    obs = receipt["observation"]
    # -O never creates a master. Use only the saved private socket/peer;
    # do not require current profile, agent or successful network access.
    return bounded([required_tool("ssh"), "-F", "none", "-S", str(sock),
                    "-O", operation, "-p", str(obs["sshPort"]),
                    f"{obs['user']}@{obs['peer']}"]).returncode == 0


def http_healthy(receipt: dict) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", receipt_local_port(receipt), timeout=5)
    try:
        connection.request("GET", receipt["observation"]["binding"]["health"],
                           headers={"Connection": "close"})
        response = connection.getresponse()
        # No body, proxy, redirect, credentials or cookie forwarding.
        return 200 <= response.status < 300
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def close_owned(directory: Path, receipt: dict, *, verify_local_port: bool = True) -> bool:
    sock = socket_path(directory, receipt)
    if receipt["state"] == "stopped":
        return not sock.exists() and not sock.is_symlink()
    if not control(directory, receipt, "check") or not control(directory, receipt, "exit"):
        return False
    deadline = time.monotonic() + 5
    while (sock.exists() or sock.is_symlink()
           or verify_local_port and not port_available(receipt_local_port(receipt))):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    receipt["state"] = "stopped"
    save_receipt(directory, receipt)
    return True


def view(scope: dict, state: str, observation: dict | None = None) -> dict:
    result = {"state": state, "scope": scope, "warning": WARNING,
              "localUrl": f"http://127.0.0.1:{scope['localPort']}"}
    if observation:
        binding = observation["binding"]
        result.update(container=binding["container"], containerId=binding["containerId"],
                      release=binding["release"])
    return result


def preview(scope: dict) -> dict:
    _, observation = observe(scope)
    return view(scope, "preview-only", observation)


def open_tunnel(scope: dict, *, validation_only: bool = False) -> dict:
    with session_lock(scope) as directory:
        existing = read_receipt(directory, scope)
        if existing is not None and existing["state"] != "stopped":
            fail("Existing or uncertain session; inspect status and stop before reopening.")
        profile, observation = observe(scope)
        # Advisory local collision check, never kill an existing listener.
        if not port_available(scope["localPort"]):
            fail("Requested local port is occupied or unavailable.")
        receipt = {"schema": 1, "scope": scope, "token": secrets.token_hex(6),
                   "state": "starting", "observation": observation}
        sock = socket_path(directory, receipt)
        if sock.exists() or sock.is_symlink():
            fail("Unexpected local control socket collision.")
        save_receipt(directory, receipt)
        ready = False
        try:
            if bounded(master_args(profile, receipt, sock)).returncode:
                # A completed failed OpenSSH launch with no socket is not a
                # timeout/interruption. Preserve ambiguity for any other case.
                if not sock.exists() and not sock.is_symlink() and not any(
                    p.name not in ("lock", "receipt.json") for p in directory.iterdir()
                ):
                    receipt["state"] = "stopped"
                    save_receipt(directory, receipt)
                fail("OpenSSH failed to establish the exclusive local forward.")
            if not control(directory, receipt, "check") or not http_healthy(receipt):
                fail("Forwarding listener or actual application health unavailable.")
            _, fresh = observe(scope, expected_peer=observation["peer"])
            if fresh != observation:
                fail("Managed runtime or target changed while opening tunnel.")
            receipt["state"] = "ready"
            save_receipt(directory, receipt)
            ready = True
        finally:
            if not ready or validation_only:
                if not close_owned(directory, receipt):
                    fail("Tunnel closure not proven; private intent retained. Do not use the listener; inspect status/stop.")
        return view(scope, "validated-and-stopped" if validation_only else "ready-at-observation", observation)


def status(scope: dict) -> dict:
    with session_lock(scope) as directory:
        receipt = read_receipt(directory, scope)
        if receipt is None or receipt["state"] == "stopped":
            return view(scope, "stopped")
        obs = receipt["observation"]
        try:
            if not control(directory, receipt, "check"):
                return view(scope, "uncertain-do-not-use", obs)
        except (DeploymentKitError, OSError):
            return view(scope, "uncertain-do-not-use", obs)
        if receipt["state"] != "ready":
            return view(scope, "uncertain-stop-before-use", obs)
        try:
            classify(scope, True)
            _, current = observe(scope, expected_peer=obs["peer"])
            if current != obs:
                return view(scope, "stale-stop-before-use", obs)
            if not http_healthy(receipt):
                return view(scope, "unhealthy-stop-before-use", obs)
            _, after = observe(scope, expected_peer=obs["peer"])
            if after != obs:
                return view(scope, "stale-stop-before-use", obs)
        except (DeploymentKitError, OSError):
            return view(scope, "unverified-stop-before-use", obs)
        return view(scope, "ready-at-observation", obs)


def stop(scope: dict) -> dict:
    with session_lock(scope) as directory:
        receipt = read_receipt(directory, scope)
        if receipt is None:
            return view(scope, "stopped")
        if not close_owned(directory, receipt):
            fail("Closure unverified; retained private receipt. No blind socket deletion or process kill.")
        return view(scope, "stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="project-forge-deploy tunnel", description=WARNING)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "open", "status", "stop"):
        p = sub.add_parser(action)
        p.add_argument("target")
        p.add_argument("--owner-repo", required=True)
        p.add_argument("--app-slug", required=True)
        p.add_argument("--environment", required=True)
        p.add_argument("--local-port", type=int, required=True)
        if action in ("preview", "open"):
            p.add_argument("--non-production", action="store_true", required=True,
                           help="Explicitly classify the selected runtime as trusted non-Production")
        if action == "open":
            p.add_argument("--validate-only", action="store_true",
                           help="Probe through the forward and close it before returning")
        p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        scope = scope_for(args.target, args.owner_repo, args.app_slug, args.environment, args.local_port)
        if args.action in ("preview", "open"):
            classify(scope, args.non_production)
        if args.action == "open":
            print(WARNING, file=sys.stderr, flush=True)
            result = open_tunnel(scope, validation_only=args.validate_only)
        else:
            result = {"preview": preview, "status": status, "stop": stop}[args.action](scope)
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            for k, v in result.items():
                print(f"{k}: {v}")
        return 0 if result["state"] in ("preview-only", "ready-at-observation", "validated-and-stopped", "stopped") else 2
    except (DeploymentKitError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
