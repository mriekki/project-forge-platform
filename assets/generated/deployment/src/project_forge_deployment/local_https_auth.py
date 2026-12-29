"""Opt-in WSL2 loopback HTTPS ingress for one local Auth Kit application."""

# High-coupling local HTTPS Auth boundary; isolate edits.
# Budget for P0 Deployment CI.
# Keep changes minimal; avoid speculative local-only ceremony.

from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import ipaddress
from itertools import permutations, product
import json
from math import factorial
import os
import re
import selectors
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .box_platform_assets import CADDY_IMAGE
from .errors import DeploymentKitError
from . import local_https_schema_migration as schema_migration
from .local_extensions import snapshot_material
from .local_runtime import _preflight_material
from .local_spec import normalize_workstation_spec

LOCAL_HTTPS_AUTH_SCHEMA_VERSION = 1
_MAX_LEGACY_CUSTODY_MOUNT_ORDERINGS = 65536
LOCAL_HTTPS_AUTH_PERSISTENCE_SCHEMA_VERSION = 2
_ENROLLMENT_STATE_VERSION = 3
LOCAL_HTTPS_AUTH_ENROLL_WRITE_PHRASE = "[LOCAL HTTPS AUTH ENROLL]"
LOCAL_HTTPS_AUTH_STOP_PHRASE = "[LOCAL HTTPS AUTH STOP]"
LOCAL_HTTPS_AUTH_MAINTENANCE_PHRASE = "[LOCAL HTTPS AUTH MAINTENANCE]"
LOCAL_HTTPS_AUTH_DEPLOY_WRITE_PHRASE = "[LOCAL HTTPS AUTH DEPLOY]"
LOCAL_HTTPS_AUTH_TRUST_WRITE_PHRASE = "[LOCAL HTTPS AUTH TRUST WRITE]"
LOCAL_HTTPS_AUTH_TRUST_REMOVE_PHRASE = "[LOCAL HTTPS AUTH TRUST REMOVE]"
LOCAL_HTTPS_AUTH_TRUST_RECONCILE_PHRASE = "[LOCAL HTTPS AUTH TRUST RECONCILE]"
LOCAL_HTTPS_AUTH_TRUST_UNCERTAIN_REMOVE_PHRASE = "[LOCAL HTTPS AUTH UNCERTAIN TRUST REMOVE]"
LOCAL_HTTPS_AUTH_REMOVE_PHRASE = "[LOCAL HTTPS AUTH REMOVE]"
LOCAL_HTTPS_AUTH_RESET_PHRASE = "[LOCAL HTTPS AUTH RESET]"
LOCAL_HTTPS_AUTH_RESET_DATA_PHRASE = "[DELETE LOCAL ENROLLMENT DATA]"
LOCAL_HTTPS_AUTH_RECOVER_PHRASE = "[LOCAL HTTPS AUTH RECOVER]"
LOCAL_HTTPS_AUTH_INITIALIZE_WRITE_PHRASE = "[LOCAL HTTPS AUTH INITIALIZE]"
LOCAL_HTTPS_AUTH_PORT = 443
LOCAL_HTTPS_AUTH_ORIGIN = "https://localhost"
LOCAL_HTTPS_AUTH_SECRET_FILE = "/run/secrets/pf-google-client-secret"
_AUTH_LABEL_PREFIX = "com.mriekki.project-forge.local-https-auth"
_AUTH_UID_GID = "1654:1654"
_AUTH_HEALTH_PATH = "/api/auth/me"
_AUTH_DB_PATH = "/data/project.sqlite"
_AUTH_KEYS_PATH = "/data/keys"
_AUTH_SECRET_ROOT = "/run/secrets/"
_FORBIDDEN_ENVIRONMENT_KEYS = {
    "ProjectForge__Authentication__DbPath",
    "ProjectForge__Authentication__DataProtectionKeysPath",
    "ProjectForge__Authentication__PublicOrigin",
    "ProjectForge__Authentication__TrustedProxyIp",
}
_INLINE_SECRET_ENVIRONMENT_SUFFIXES = {
    "accesstoken",
    "apikey",
    "clientsecret",
    "credential",
    "credentials",
    "password",
    "privatekey",
    "refreshtoken",
    "secret",
    "token",
}


class _LifecycleLockContention(DeploymentKitError):
    pass


def _docker(*, maintenance: bool = False) -> str:
    executable = shutil.which("docker")
    if not executable:
        raise DeploymentKitError("Local HTTPS Auth requires an available Docker CLI and engine.")
    if maintenance:
        context = _maintenance_run(executable, ["context", "show"], check=False)
        if context.returncode != 0 or context.stdout.strip() != "default":
            raise DeploymentKitError("Local HTTPS Auth requires the reviewed Docker Desktop 'default' context.")
        completed = _maintenance_run(executable, ["info", "--format", "{{.OperatingSystem}}"], check=False)
        if completed.returncode != 0 or "docker desktop" not in completed.stdout.lower():
            raise DeploymentKitError("Local HTTPS Auth requires the reviewed Docker Desktop engine.")
        return executable
    context = subprocess.run(
        [executable, "context", "show"],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if context.returncode != 0 or context.stdout.strip() != "default":
        raise DeploymentKitError("Local HTTPS Auth requires the reviewed Docker Desktop 'default' context.")
    completed = subprocess.run(
        [executable, "info", "--format", "{{.OperatingSystem}}"],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0 or "docker desktop" not in completed.stdout.lower():
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError(
            "Local HTTPS Auth requires the reviewed Docker Desktop engine"
            + (f": {detail}" if detail else ".")
        )
    return executable


def _workspace_identity() -> str:
    completed = subprocess.run(
        ["git", "-C", str(Path.cwd()), "rev-parse", "--show-toplevel", "HEAD"],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode == 0:
        lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        if len(lines) >= 1:
            return hashlib.sha256(lines[0].encode("utf-8")).hexdigest()
    return hashlib.sha256(str(Path.cwd().resolve()).encode("utf-8")).hexdigest()


def _docker_engine_identity(docker: str, *, maintenance: bool = False) -> str:
    runner = _maintenance_run if maintenance else _run
    completed = runner(docker, ["info", "--format", "{{.ID}}"])
    engine_id = completed.stdout.strip()
    if not engine_id:
        raise DeploymentKitError("Docker did not report the engine identity.")
    return engine_id


def _run(docker: str, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [docker, *args],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip() or f"exit {completed.returncode}"
        raise DeploymentKitError(f"Local HTTPS Auth Docker command failed: {detail}")
    return completed


def _inspect(
    docker: str, resource_type: str, name: str, *, maintenance: bool = False
) -> dict[str, Any] | None:
    if maintenance:
        return _maintenance_inspect(docker, resource_type, name)
    completed = _run(docker, [resource_type, "inspect", name], check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).lower()
        if "no such" in detail or "not found" in detail:
            return None
        raise DeploymentKitError(
            f"Unable to inspect local {resource_type} resource {name}: "
            f"{(completed.stderr or completed.stdout).strip()}"
        )
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise DeploymentKitError(f"Docker returned malformed {resource_type} inspection evidence.") from error
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise DeploymentKitError(f"Docker returned unexpected {resource_type} inspection evidence.")
    return value[0]


def _identity(spec: dict[str, Any]) -> str:
    value = (
        f"{spec['ownerRepo']}|{spec['appSlug']}|{spec['environment']}|"
        f"{spec.get('workspaceIdentity', _workspace_identity())}"
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _resource_names(spec: dict[str, Any]) -> dict[str, str]:
    suffix = _identity(spec)
    names = {
        "appContainer": f"pf-local-auth-{suffix}-app",
        "caddyContainer": f"pf-local-auth-{suffix}-caddy",
        "appNetwork": f"pf-local-auth-{suffix}-app",
        "egressNetwork": f"pf-local-auth-{suffix}-egress",
        "ingressNetwork": f"pf-local-auth-{suffix}-ingress",
        "appDataVolume": f"pf-local-auth-{suffix}-data",
        "caddyDataVolume": f"pf-local-auth-{suffix}-caddy-data",
        "caddyConfigVolume": f"pf-local-auth-{suffix}-caddy-config",
    }
    if spec.get("enrollmentProfile"):
        names["appDataVolume"] = f"pf-local-auth-{suffix}-enrollment-data"
        names["controlVolume"] = f"pf-local-auth-{suffix}-enrollment-control"
    return names


def _state_root(spec: dict[str, Any]) -> Path:
    override = os.environ.get("PROJECT_FORGE_HOME")
    root = Path(override).expanduser() if override else Path.home() / ".project-forge"
    if not root.is_absolute():
        raise DeploymentKitError("PROJECT_FORGE_HOME must be an absolute path.")
    return root / "local-https-auth" / _identity(spec)


def _state_file(spec: dict[str, Any]) -> Path:
    return _state_root(spec) / "deployment.json"


def _root_certificate_file(spec: dict[str, Any]) -> Path:
    return _state_root(spec) / "caddy-root.crt"


def _caddyfile(spec: dict[str, Any]) -> Path:
    return _state_root(spec) / "Caddyfile"


def _retired_reset_root(spec: dict[str, Any]) -> Path:
    root = _state_root(spec)
    return root.with_name(f"{root.name}.reset-retired")


def _open_state_root(spec: dict[str, Any], *, create: bool, retired: bool = False) -> int | None:
    path = Path(os.path.abspath(_retired_reset_root(spec) if retired else _state_root(spec)))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            if create:
                try:
                    os.mkdir(component, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
            try:
                child = os.open(component, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    os.close(descriptor)
                    return None
                raise
            os.close(descriptor)
            descriptor = child
        return descriptor
    except OSError as error:
        os.close(descriptor)
        raise DeploymentKitError("Local HTTPS Auth state directory is unavailable or contains a symlink.") from error


def _load_state(spec: dict[str, Any]) -> dict[str, Any] | None:
    path = _state_file(spec)
    root = _open_state_root(spec, create=False)
    if root is None:
        return None
    try:
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise DeploymentKitError("Local HTTPS Auth state is not a regular file.")
            value = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError(f"Cannot read local HTTPS Auth state {path}: {error}") from error
    finally:
        os.close(root)
    if (
        not isinstance(value, dict)
        or value.get("schemaVersion") not in {
            LOCAL_HTTPS_AUTH_SCHEMA_VERSION,
            LOCAL_HTTPS_AUTH_PERSISTENCE_SCHEMA_VERSION,
            _ENROLLMENT_STATE_VERSION,
        }
        or value.get("ownerRepo") != spec["ownerRepo"]
        or value.get("appSlug") != spec["appSlug"]
        or value.get("environment") != spec["environment"]
    ):
        raise DeploymentKitError(f"Unsupported or mismatched local HTTPS Auth state: {path}")
    return value


def _safe_state_write(spec: dict[str, Any], state: dict[str, Any]) -> None:
    root = _open_state_root(spec, create=True)
    assert root is not None
    name = _state_file(spec).name
    temporary = f"{name}.{uuid.uuid4().hex}.tmp"
    created = False
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600, dir_fd=root)
        created = True
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, name, src_dir_fd=root, dst_dir_fd=root)
        os.fsync(root)
    finally:
        try:
            if created:
                os.unlink(temporary, dir_fd=root)
        except FileNotFoundError:
            pass
        finally:
            os.close(root)


@contextmanager
def _lifecycle_lock(spec: dict[str, Any], timeout_seconds: float = 10.0):
    root = _open_state_root(spec, create=True)
    assert root is not None
    host_descriptor = None
    descriptor = None
    host_path = Path("/run/lock/project-forge-local-https-auth.lock")
    try:
        os.fchmod(root, 0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        host_descriptor = os.open(host_path, flags, 0o600)
        os.fchmod(host_descriptor, 0o600)
        descriptor = os.open("lifecycle.lock", flags, 0o600, dir_fd=root)
        os.fchmod(descriptor, 0o600)
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(host_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _LifecycleLockContention(
                        "Another local HTTPS Auth lifecycle operation holds the workspace lock."
                    )
                time.sleep(0.05)
        yield
    finally:
        try:
            if descriptor is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if host_descriptor is not None:
                try:
                    fcntl.flock(host_descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(host_descriptor)
            os.close(root)


@contextmanager
def _lifecycle_observation_lock(
    spec: dict[str, Any], *, existing_only: bool = False, allow_retired_reset: bool = False,
):
    root = _open_state_root(spec, create=False)
    if root is None and not allow_retired_reset:
        yield False
        return
    descriptors: list[int] = []
    try:
        try:
            locks = [("/run/lock/project-forge-local-https-auth.lock", None)]
            if root is not None:
                locks.append(("lifecycle.lock", root))
            for path, directory in locks:
                access = os.O_RDONLY if existing_only else os.O_RDWR | os.O_CREAT
                descriptor = os.open(path, access | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
                descriptors.append(descriptor)
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise DeploymentKitError("Local HTTPS Auth lifecycle lock is not a regular file.")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (FileNotFoundError, BlockingIOError):
            yield False
            return
        except OSError as error:
            raise DeploymentKitError("Cannot inspect the local HTTPS Auth lifecycle lock.") from error
        yield True
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        if root is not None:
            os.close(root)


def _owner_labels(spec: dict[str, Any], component: str) -> dict[str, str]:
    return {
        f"{_AUTH_LABEL_PREFIX}.owner-repo": spec["ownerRepo"],
        f"{_AUTH_LABEL_PREFIX}.app-slug": spec["appSlug"],
        f"{_AUTH_LABEL_PREFIX}.environment": spec["environment"],
        f"{_AUTH_LABEL_PREFIX}.component": component,
        f"{_AUTH_LABEL_PREFIX}.placement": "workstation",
    }


def _labels_match(actual: object, expected: dict[str, str]) -> bool:
    return isinstance(actual, dict) and all(actual.get(key) == value for key, value in expected.items())


def _persistence_volume_identity(
    spec: dict[str, Any], volume: dict[str, Any], generation: str, *, control: bool = False
) -> dict[str, str]:
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise DeploymentKitError("The initialized volume generation is unavailable.")
    labels = {
        **_owner_labels(spec, "auth-control" if control else "app-data"),
        f"{_AUTH_LABEL_PREFIX}.workspace": spec["workspaceIdentity"],
        f"{_AUTH_LABEL_PREFIX}.generation": generation,
    }
    name = _resource_names(spec)["controlVolume" if control else "appDataVolume"]
    created = volume.get("CreatedAt")
    mountpoint = volume.get("Mountpoint")
    if (
        volume.get("Name") != name
        or volume.get("Driver") != "local"
        or volume.get("Scope") != "local"
        or volume.get("Options") not in (None, {})
        or volume.get("Labels") != labels
        or not isinstance(created, str)
        or not created
        or not isinstance(mountpoint, str)
        or not mountpoint.startswith("/")
    ):
        raise DeploymentKitError("The initialized app-data volume identity is unsupported or changed.")
    return {
        "name": name,
        "createdAt": created,
        "driver": "local",
        "scope": "local",
        "mountpoint": mountpoint,
        "generation": generation,
    }


def _parse_environment(items: dict[str, str] | Iterable[tuple[str, str]]) -> dict[str, str]:
    pairs = items.items() if isinstance(items, dict) else items
    result: dict[str, str] = {}
    for key, value in pairs:
        if not isinstance(key, str) or not key or "=" in key or "\x00" in key:
            raise DeploymentKitError(f"Invalid environment variable name: {key!r}")
        if key in result:
            raise DeploymentKitError(f"Duplicate environment variable: {key}")
        if not isinstance(value, str) or any(character in value for character in ("\x00", "\n", "\r")):
            raise DeploymentKitError(f"Environment variable {key} contains unsupported control characters.")
        result[key] = value
    return result


def _is_inline_secret_environment_key(key: str) -> bool:
    if key == "ProjectForge__Authentication__Google__ClientSecretFile":
        return False
    compact = key.casefold().replace("_", "").replace("-", "")
    suffix = key.rsplit("__", 1)[-1].casefold()
    if suffix in {"clientsecretfile", "googleclientsecretfile"}:
        return False
    if suffix in _INLINE_SECRET_ENVIRONMENT_SUFFIXES:
        return True
    return any(token in compact for token in (
        "accesstoken",
        "apikey",
        "clientsecret",
        "credential",
        "signingkey",
        "encryptionkey",
        "password",
        "privatekey",
        "refreshtoken",
        "secret",
        "token",
    ))


def normalize_local_https_auth_spec(
    *,
    owner_repo: str,
    environment: str,
    app_slug: str,
    image: str,
    runtime_port: int,
    health_path: str,
    run_as: str,
    environment_variables: dict[str, str] | Iterable[tuple[str, str]],
    read_only_mounts: list[dict[str, str]] | None = None,
    require_persistence_initialization: bool = False,
    enrollment_phase: str | None = None,
    existing_subnets: dict[str, str] | None = None,
) -> dict[str, Any]:
    if run_as != _AUTH_UID_GID:
        raise DeploymentKitError("Local Auth Kit containers must run as the reviewed non-root UID/GID 1654:1654.")
    if enrollment_phase not in (None, "capture", "serve"):
        raise DeploymentKitError("Invalid protected enrollment runtime phase.")
    if enrollment_phase == "capture":
        health_path = "/health"
    elif health_path != _AUTH_HEALTH_PATH:
        raise DeploymentKitError(f"Local Auth readiness must probe the authenticated route {_AUTH_HEALTH_PATH}.")
    supplied = _parse_environment(environment_variables)
    forbidden = _FORBIDDEN_ENVIRONMENT_KEYS.intersection(supplied)
    if forbidden:
        raise DeploymentKitError(
            "Local HTTPS Auth owns these runtime bindings: " + ", ".join(sorted(forbidden)) + "."
        )
    for key in supplied:
        if _is_inline_secret_environment_key(key):
            raise DeploymentKitError(
                f"{key} must not be passed inline; use a Project-owned protected read-only material file."
            )
    client_id = supplied.get("ProjectForge__Authentication__Google__ClientId")
    secret_file = supplied.get("ProjectForge__Authentication__Google__ClientSecretFile")
    if not client_id or not secret_file:
        raise DeploymentKitError(
            "Google ClientId and a protected Google ClientSecretFile path are required for local Auth."
        )
    if secret_file != LOCAL_HTTPS_AUTH_SECRET_FILE or ".." in Path(secret_file).parts:
        raise DeploymentKitError(
            "Google ClientSecretFile must be the exact protected mount /run/secrets/pf-google-client-secret."
        )
    mounts = read_only_mounts or []
    exact_secret_mounts = [
        mount
        for mount in mounts
        if isinstance(mount, dict)
        and mount.get("target") == secret_file
    ]
    if len(exact_secret_mounts) != 1:
        raise DeploymentKitError(
            "Google ClientSecretFile requires one exact read-only file mount at the container path."
        )
    secret_source = Path(exact_secret_mounts[0]["source"])
    if not secret_source.is_file() or secret_source.is_symlink():
        raise DeploymentKitError("Google ClientSecretFile must resolve to a protected regular file.")
    try:
        secret_stat = secret_source.stat()
    except OSError as error:
        raise DeploymentKitError("Cannot inspect the protected Google ClientSecretFile.") from error
    if not stat.S_ISREG(secret_stat.st_mode):
        raise DeploymentKitError("Google ClientSecretFile must be a regular file.")
    if (stat.S_IMODE(secret_stat.st_mode) not in {0o600, 0o640}):
        raise DeploymentKitError("Google ClientSecretFile is broader than owner-only or owner/group 0640 access.")
    if secret_stat.st_uid != os.geteuid() and secret_stat.st_gid != 1654:
        raise DeploymentKitError("Google ClientSecretFile must be owned by the current developer or group 1654.")
    if secret_source.name not in secret_file:
        raise DeploymentKitError("Google ClientSecretFile name must match its exact container mount path.")

    if existing_subnets is not None:
        try:
            candidate_subnets = {
                name: ipaddress.ip_network(existing_subnets[name], strict=True)
                for name in ("ingress", "app", "egress")
            }
        except (KeyError, TypeError, ValueError) as error:
            raise DeploymentKitError("Enrolled local Auth network subnets are invalid.") from error
    else:
        identity = f"{owner_repo}|{app_slug}|{environment}"
        candidate_subnets = _candidate_subnets(identity)
    peer_ip = str(candidate_subnets["app"].network_address + 2)
    supplied.update(
        {
            "ASPNETCORE_URLS": f"http://0.0.0.0:{runtime_port}",
            "ProjectForge__Authentication__DbPath": _AUTH_DB_PATH,
            "ProjectForge__Authentication__DataProtectionKeysPath": _AUTH_KEYS_PATH,
            "ProjectForge__Authentication__PublicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
            "ProjectForge__Authentication__TrustedProxyIp": peer_ip,
        }
    )
    normalized = normalize_workstation_spec(
        owner_repo=owner_repo,
        environment=environment,
        app_slug=app_slug,
        container_name=_resource_names(
            {"ownerRepo": owner_repo, "appSlug": app_slug, "environment": environment}
        )["appContainer"],
        image=image,
        runtime_port=runtime_port,
        host_port=LOCAL_HTTPS_AUTH_PORT,
        health_path=health_path,
        run_as=run_as,
        persistence_mode="directory",
        data_container_path="/data",
        environment_variables=supplied,
        read_only_mounts=read_only_mounts or [],
        allow_file_mounts=True,
    )
    if not any(secret_file == mount["target"] for mount in normalized.get("readOnlyMounts", [])):
        raise DeploymentKitError(
            "Google ClientSecretFile must be inside one of the declared read-only material mounts."
        )
    normalized.pop("hostAddress")
    normalized.pop("hostPort")
    normalized["exposure"] = "localhost-https"
    if enrollment_phase is not None:
        normalized["enrollmentProfile"] = True
        normalized["enrollmentPhase"] = enrollment_phase
    if require_persistence_initialization or enrollment_phase is not None:
        normalized["requirePersistenceInitialization"] = True
    normalized["publicOrigin"] = LOCAL_HTTPS_AUTH_ORIGIN
    normalized["caddyImage"] = CADDY_IMAGE
    normalized["networkSubnets"] = {name: str(value) for name, value in candidate_subnets.items()}
    normalized["caddyPeerIp"] = peer_ip
    normalized["workspaceIdentity"] = _workspace_identity()
    normalized["dockerContext"] = "default"
    normalized["specSha256"] = hashlib.sha256(
        json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return normalized


_MAINTENANCE_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_MAINTENANCE_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_MAINTENANCE_LABEL = "com.mriekki.project-forge.local-https-auth-initialize"
_MAINTENANCE_OUTPUT_LIMIT = 1024 * 1024
_DOCKER_CONNECTION_OVERRIDES = (
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
    "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_API_VERSION",
)


def _require_default_docker_connection() -> None:
    if any(key in os.environ for key in _DOCKER_CONNECTION_OVERRIDES):
        raise DeploymentKitError(
            "Local Auth maintenance cannot use Docker connection overrides; "
            "clear them and create a fresh plan for Docker Desktop's default context."
        )


def _safe_contract_file(path_value: str) -> dict[str, Any]:
    path = Path(path_value).expanduser()
    if not path.is_file() or path.is_symlink():
        raise DeploymentKitError("The maintenance contract must be a regular non-symlink file.")
    try:
        stat_value = path.stat()
        if stat_value.st_size > 64 * 1024:
            raise DeploymentKitError("The maintenance contract is too large.")
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise DeploymentKitError("Cannot read the reviewed maintenance contract.") from error
    return contract if isinstance(contract, dict) else {}


def normalize_local_https_auth_maintenance_spec(
    *,
    owner_repo: str,
    environment: str,
    app_slug: str,
    image: str,
    maintenance_contract: str,
) -> dict[str, Any]:
    if not isinstance(image, str) or not _MAINTENANCE_IMAGE_ID.fullmatch(image):
        raise DeploymentKitError("Explicit local Auth initialization requires an exact sha256 image ID.")
    contract = _safe_contract_file(maintenance_contract)
    version = contract.get("contractVersion")
    if type(version) is not int or version not in (1, 2):
        raise DeploymentKitError("Unsupported local Auth maintenance contract version.")
    entrypoint = contract.get("entrypoint")
    if (
        not isinstance(entrypoint, str)
        or not entrypoint.startswith("/")
        or Path(entrypoint).name.casefold() in {"sh", "bash", "pwsh", "powershell"}
    ):
        raise DeploymentKitError("The maintenance entrypoint must be an absolute fixed executable.")

    def fixed_arguments(key: str) -> list[str]:
        values = contract.get(key)
        if not isinstance(values, list) or not 1 <= len(values) <= 32:
            raise DeploymentKitError(f"The maintenance contract {key} must contain 1 to 32 fixed arguments.")
        for value in values:
            if (
                not isinstance(value, str)
                or not value
                or len(value) > 256
                or any(character in value for character in ("\x00", "\n", "\r"))
            ):
                raise DeploymentKitError(f"The maintenance contract contains an invalid {key} argument.")
        return list(values)

    first_install_args = fixed_arguments("firstInstallArgs")
    compatibility_args = fixed_arguments("compatibilityArgs")
    image_environment = contract.get("imageEnvironment", [])
    if not isinstance(image_environment, list) or len(image_environment) > 32:
        raise DeploymentKitError("The maintenance contract imageEnvironment must be a bounded list.")
    environment_names: set[str] = set()
    for item in image_environment:
        if not isinstance(item, str) or "=" not in item or len(item) > 512:
            raise DeploymentKitError("The maintenance contract contains an invalid image environment entry.")
        name, value = item.split("=", 1)
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
            or name in environment_names
            or _is_inline_secret_environment_key(name)
            or any(token in name.casefold() for token in ("google", "oauth", "clientid", "feedback", "admin"))
            or any(character in value for character in ("\x00", "\n", "\r"))
        ):
            raise DeploymentKitError("The maintenance contract contains a forbidden image environment entry.")
        environment_names.add(name)
    database_file = contract.get("databaseFile")
    keys_path = contract.get("keysPath")
    if (
        not isinstance(database_file, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", database_file)
    ):
        raise DeploymentKitError("The maintenance contract has an unsupported database filename.")
    if keys_path != _AUTH_KEYS_PATH:
        raise DeploymentKitError("The maintenance contract must use the reviewed /data/keys path.")
    fields = {
        "contractVersion", "entrypoint", "firstInstallArgs",
        "compatibilityArgs", "databaseFile", "keysPath", "imageEnvironment",
    }
    if version == 2:
        fields |= {"captureArgs", "confirmArgs", "serveArgs", "clientId"}
        for key in ("captureArgs", "confirmArgs", "serveArgs"):
            fixed_arguments(key)
        client_id = contract.get("clientId")
        if database_file != "project.sqlite" or not isinstance(client_id, str) or not re.fullmatch(
            r"[A-Za-z0-9._-]{1,1024}", client_id
        ):
            raise DeploymentKitError("Protected enrollment requires its exact DB path and non-secret OIDC client ID.")
        if len({tuple(contract[key]) for key in (
            "firstInstallArgs", "compatibilityArgs", "captureArgs", "confirmArgs", "serveArgs"
        )}) != 5:
            raise DeploymentKitError("Protected enrollment requires distinct fixed commands for each phase.")
    if set(contract) - fields:
        raise DeploymentKitError("The maintenance contract contains unsupported fields.")
    contract_sha256 = hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    result = {
        "ownerRepo": owner_repo,
        "appSlug": app_slug,
        "environment": environment,
        "workspaceIdentity": _workspace_identity(),
        "dockerContext": "default",
        "dockerEngineId": None,
        "image": image,
        "maintenanceContract": contract,
        "maintenanceContractSha256": contract_sha256,
    }
    if version == 2:
        result["enrollmentProfile"] = True
    return result


def _maintenance_plan_digest(plan: dict[str, Any]) -> str:
    projection = {
        key: value
        for key, value in plan.items()
        if key not in {"planSha256"}
    }
    return hashlib.sha256(
        json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _resolve_preparation_image(docker: str) -> str:
    image = _inspect(docker, "image", CADDY_IMAGE, maintenance=True)
    if not isinstance(image, dict):
        raise DeploymentKitError("The pinned local volume-preparation image is unavailable; obtain it separately.")
    image_id = image.get("Id")
    digest = CADDY_IMAGE.split("@", 1)[1]
    if (
        not isinstance(image_id, str)
        or not _MAINTENANCE_IMAGE_ID.fullmatch(image_id)
        or f"caddy@{digest}" not in (image.get("RepoDigests") or [])
    ):
        raise DeploymentKitError("The local volume-preparation image does not match the pinned image.")
    return image_id


def _validate_enrollment_image_environment(image: dict[str, Any], spec: dict[str, Any]) -> None:
    config = image.get("Config")
    image_env = config.get("Env") if isinstance(config, dict) else None
    if (
        image.get("Id") != spec["image"]
        or not isinstance(image_env, list)
        or any(not isinstance(item, str) for item in image_env)
        or sorted(image_env) != sorted(spec["maintenanceContract"].get("imageEnvironment", []))
    ):
        raise DeploymentKitError("Enrollment image environment differs from the reviewed non-secret contract.")


def plan_local_https_auth_initialization(spec: dict[str, Any]) -> dict[str, Any]:
    _require_supported_host()
    _require_default_docker_connection()
    docker = _docker(maintenance=True)
    engine_id = _docker_engine_identity(docker, maintenance=True)
    if spec["dockerEngineId"] is not None and engine_id != spec["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after initialization planning; create a fresh plan.")
    spec["dockerEngineId"] = engine_id
    image = _inspect(docker, "image", spec["image"], maintenance=True)
    if not isinstance(image, dict) or image.get("Id") != spec["image"]:
        raise DeploymentKitError("The exact reviewed application image ID is unavailable.")
    if spec.get("enrollmentProfile"):
        _validate_enrollment_image_environment(image, spec)
    names = _resource_names(spec)
    snapshot = _resource_snapshot(docker, spec, maintenance=True)
    volume = snapshot["volumes"]["appDataVolume"]
    control_volume = None
    if spec.get("enrollmentProfile"):
        control_volume = _inspect(docker, "volume", names["controlVolume"], maintenance=True)
        snapshot["volumes"]["controlVolume"] = control_volume
    if snapshot["containers"]["appContainer"] is not None or snapshot["containers"]["caddyContainer"] is not None:
        raise DeploymentKitError("An existing local HTTPS Auth container is attached; stop or reconcile it before initialization.")
    state = _load_state(spec)
    if spec.get("enrollmentProfile"):
        if state is None and volume is None and control_volume is None:
            mode = "fresh"
        else:
            persistence = state.get("persistence") if isinstance(state, dict) else None
            if (
                not isinstance(state, dict)
                or not isinstance(persistence, dict)
                or state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION
                or state.get("lifecycle") != "persistence-only"
                or persistence.get("lifecycle") != "fresh-owned"
                or state.get("workspaceIdentity") != spec["workspaceIdentity"]
                or state.get("dockerEngineId") != engine_id
                or persistence.get("imageId") != spec["image"]
                or persistence.get("contractSha256") != spec["maintenanceContractSha256"]
                or persistence.get("maintenanceContract") != spec["maintenanceContract"]
                or not isinstance(volume, dict)
                or not isinstance(control_volume, dict)
            ):
                raise DeploymentKitError("Protected enrollment requires fresh or exactly recovered empty volumes.")
            generation = persistence.get("volumeGeneration")
            if (
                state.get("operationId") != generation
                or state.get("operationIntent") != "initialize-local-https-auth"
                or persistence.get("operationId") != state.get("operationId")
                or state.get("resourceIds", {}).get("appDataVolume") != _volume_id(volume)
                or persistence.get("volumeId") != _volume_id(volume)
                or _persistence_volume_identity(spec, volume, generation) != persistence.get("volumeIdentity")
                or _persistence_volume_identity(spec, control_volume, generation, control=True)
                != persistence.get("volumes", {}).get("/auth-control")
            ):
                raise DeploymentKitError("Recovered protected enrollment volume identity changed.")
            _assert_volume_unattached(docker, names["appDataVolume"])
            _assert_volume_unattached(docker, names["controlVolume"])
            mode = "fresh-owned"
    elif state and state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
        raise DeploymentKitError("Use the protected enrollment profile for this local Auth state.")
    else:
        recorded_volume_id = state.get("resourceIds", {}).get("appDataVolume") if state else None
        persistence = state.get("persistence") if state else None
        if volume is None:
            if state:
                raise DeploymentKitError(
                    "Existing local HTTPS Auth state requires explicit reconciliation before initialization."
                )
            mode = "fresh"
        else:
            observed_volume_id = _volume_id(volume)
            if not isinstance(persistence, dict) or persistence.get("lifecycle") not in {"verified-current", "fresh-owned"}:
                raise DeploymentKitError(
                    "The app-data volume exists without verified initialization; existing data is blocked."
                )
            if recorded_volume_id != observed_volume_id:
                raise DeploymentKitError("The app-data volume identity changed; create a fresh plan.")
            generation = persistence.get("volumeGeneration")
            if (
                state.get("workspaceIdentity") != spec["workspaceIdentity"]
                or state.get("dockerEngineId") != engine_id
                or _persistence_volume_identity(spec, volume, generation) != persistence.get("volumeIdentity")
            ):
                raise DeploymentKitError("The initialized volume ownership or engine identity changed.")
            if persistence.get("imageId") != spec["image"]:
                raise DeploymentKitError("The initialized volume was approved for a different image; create a fresh plan.")
            if (
                persistence.get("contractSha256") != spec["maintenanceContractSha256"]
                or persistence.get("maintenanceContract") != spec["maintenanceContract"]
            ):
                raise DeploymentKitError("The initialized volume was approved for a different maintenance contract.")
            _assert_volume_unattached(docker, names["appDataVolume"])
            mode = "fresh-owned" if persistence["lifecycle"] == "fresh-owned" else "already-verified"
    plan = {
        "schemaVersion": 1,
        "action": "initialize-local-https-auth",
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "workspaceIdentity": spec["workspaceIdentity"],
        "dockerEngineId": spec["dockerEngineId"],
        "appDataVolume": names["appDataVolume"],
        "appImage": spec["image"],
        "maintenanceContractSha256": spec["maintenanceContractSha256"],
        "maintenanceContract": spec["maintenanceContract"],
        "mode": mode,
        "preparationImageId": _resolve_preparation_image(docker) if mode in {"fresh", "fresh-owned"} else None,
        "inventorySnapshot": _snapshot_hash(snapshot),
        "stateSnapshot": hashlib.sha256(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "spec": spec,
    }
    if spec.get("enrollmentProfile"):
        plan["controlVolume"] = names["controlVolume"]
    plan["planSha256"] = _maintenance_plan_digest(plan)
    return plan


def _protected_initialization_recovery_evidence(
    docker: str, spec: dict[str, Any], engine_id: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    state = _load_state(spec)
    persistence = state.get("persistence") if isinstance(state, dict) else None
    names = _resource_names(spec)
    if (
        not spec.get("enrollmentProfile")
        or not isinstance(state, dict)
        or not isinstance(persistence, dict)
        or state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION
        or state.get("lifecycle") != "persistence-blocked"
        or persistence.get("lifecycle") != "blocked"
        or state.get("operationIntent") != "initialize-local-https-auth"
        or state.get("operationId") != persistence.get("volumeGeneration")
        or persistence.get("operationId") != state.get("operationId")
        or state.get("workspaceIdentity") != spec["workspaceIdentity"]
        or state.get("dockerContext") != "default"
        or state.get("dockerEngineId") != engine_id
        or state.get("appDataVolumeName") != names["appDataVolume"]
        or persistence.get("imageId") != spec["image"]
        or persistence.get("job") is not None
        or persistence.get("operation") is not None
    ):
        raise DeploymentKitError("No exact interrupted protected initialization is eligible for recovery.")
    previous_contract = persistence.get("maintenanceContract")
    if (
        not isinstance(previous_contract, dict)
        or persistence.get("contractSha256") != _state_snapshot_hash(previous_contract)
        or persistence.get("preparationImageId") != _resolve_preparation_image(docker)
    ):
        raise DeploymentKitError("The recorded initialization contract or preparation image is uncertain.")
    journal = state.get("journal")
    if not isinstance(journal, list) or not any(
        isinstance(entry, dict)
        and entry.get("operationId") == state["operationId"]
        and entry.get("stage") == "app-data-volume-created"
        for entry in journal
    ) or any(
        isinstance(entry, dict)
        and entry.get("operationId") == state["operationId"]
        and entry.get("stage") in {"capture-prepared", "initialization-completed", "initialization-verified"}
        for entry in journal
    ):
        raise DeploymentKitError("The initialization journal does not prove an eligible pre-install state.")
    volumes = _enrollment_volumes(docker, spec, state)
    app_volume = _maintenance_inspect(docker, "volume", names["appDataVolume"])
    control_volume = _maintenance_inspect(docker, "volume", names["controlVolume"])
    if not isinstance(app_volume, dict) or not isinstance(control_volume, dict):
        raise DeploymentKitError("A protected initialization volume is missing; preserve the remaining state.")
    app_id, control_id = _volume_id(app_volume), _volume_id(control_volume)
    if (
        app_id != state.get("resourceIds", {}).get("appDataVolume")
        or app_id != persistence.get("volumeId")
        or volumes["/data"] != persistence.get("volumeIdentity")
        or volumes["/auth-control"] != persistence.get("volumes", {}).get("/auth-control")
        or (
            state.get("resourceIds", {}).get("controlVolume") is not None
            and state["resourceIds"]["controlVolume"] != control_id
        )
    ):
        raise DeploymentKitError("The protected initialization volume identities changed; preserve the data.")
    _assert_volume_unattached(docker, names["appDataVolume"])
    _assert_volume_unattached(docker, names["controlVolume"])
    return state, app_volume, control_volume, persistence["contractSha256"]


def plan_local_https_auth_initialization_recovery(spec: dict[str, Any]) -> dict[str, Any]:
    if not spec.get("enrollmentProfile"):
        raise DeploymentKitError("Initialization recovery is limited to protected enrollment.")
    _require_supported_host()
    _require_default_docker_connection()
    docker = _docker(maintenance=True)
    engine_id = _docker_engine_identity(docker, maintenance=True)
    if spec["dockerEngineId"] is not None and engine_id != spec["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after recovery planning; create a fresh plan.")
    spec["dockerEngineId"] = engine_id
    image = _maintenance_inspect(docker, "image", spec["image"])
    if not isinstance(image, dict) or image.get("Id") != spec["image"]:
        raise DeploymentKitError("The exact reviewed application image ID is unavailable.")
    _validate_enrollment_image_environment(image, spec)
    state, app_volume, control_volume, previous_contract_sha256 = (
        _protected_initialization_recovery_evidence(docker, spec, engine_id)
    )
    inventory = _snapshot_hash({
        "volumes": {
            "appDataVolume": app_volume,
            "controlVolume": control_volume,
        }
    })
    plan = {
        "schemaVersion": 1,
        "action": "recover-protected-local-https-auth-initialization",
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "workspaceIdentity": spec["workspaceIdentity"],
        "dockerEngineId": engine_id,
        "appImage": spec["image"],
        "appDataVolume": _resource_names(spec)["appDataVolume"],
        "controlVolume": _resource_names(spec)["controlVolume"],
        "previousContractSha256": previous_contract_sha256,
        "maintenanceContractSha256": spec["maintenanceContractSha256"],
        "preparationImageId": state["persistence"]["preparationImageId"],
        "mode": "inspect-empty-before-retry",
        "inventorySnapshot": inventory,
        "stateSnapshot": _state_snapshot_hash(state),
        "spec": spec,
    }
    plan["planSha256"] = _maintenance_plan_digest(plan)
    return plan


def _revalidate_initialization_recovery_plan(plan: dict[str, Any]) -> None:
    if not isinstance(plan, dict) or plan.get("action") != "recover-protected-local-https-auth-initialization":
        raise DeploymentKitError("A valid protected local HTTPS Auth initialization recovery plan is required.")
    supplied_digest = plan.get("planSha256")
    if supplied_digest != _maintenance_plan_digest(plan):
        raise DeploymentKitError("The recovery plan digest changed; create a fresh plan.")


def apply_local_https_auth_initialization_recovery(plan: dict[str, Any]) -> dict[str, Any]:
    _revalidate_initialization_recovery_plan(plan)
    spec = plan["spec"]
    with _lifecycle_lock(spec, timeout_seconds=30.0):
        current_plan = plan_local_https_auth_initialization_recovery(spec)
        if current_plan["planSha256"] != plan["planSha256"]:
            raise DeploymentKitError("The approved recovery plan changed; create a fresh plan.")
        docker = _docker(maintenance=True)
        if _docker_engine_identity(docker, maintenance=True) != plan["dockerEngineId"]:
            raise DeploymentKitError("The Docker engine changed after recovery planning; create a fresh plan.")
        state = _load_state(spec)
        if not isinstance(state, dict) or not isinstance(state.get("persistence"), dict):
            raise DeploymentKitError("The protected initialization state is unavailable; preserve both volumes.")
        operation_id = state.get("operationId")
        try:
            preparation_image = _resolve_preparation_image(docker)
            if preparation_image != plan["preparationImageId"]:
                raise DeploymentKitError("The pinned volume-inspection image changed; create a fresh plan.")
            inspection = _run_enrollment_job(docker, spec, state, "inspect-empty")
            if inspection == "inspection-error":
                raise DeploymentKitError("Protected initialization inspection failed; preserve both volumes.")
            if inspection != "empty\n":
                raise DeploymentKitError("Protected initialization volumes are not empty; preserve both volumes.")
            current, app_volume, control_volume, _ = _protected_initialization_recovery_evidence(
                docker, spec, plan["dockerEngineId"]
            )
            if current.get("operationId") != operation_id:
                raise DeploymentKitError("The protected initialization changed during recovery; preserve both volumes.")
            app_identity = _persistence_volume_identity(
                spec, app_volume, state["persistence"]["volumeGeneration"]
            )
            control_identity = _persistence_volume_identity(
                spec, control_volume, state["persistence"]["volumeGeneration"], control=True
            )
            state["lifecycle"] = "persistence-only"
            persistence = state["persistence"]
            persistence["lifecycle"] = "fresh-owned"
            persistence["contractSha256"] = spec["maintenanceContractSha256"]
            persistence["maintenanceContract"] = spec["maintenanceContract"]
            persistence["imageId"] = spec["image"]
            persistence["preparationImageId"] = preparation_image
            persistence["volumeId"] = _volume_id(app_volume)
            persistence["volumeIdentity"] = app_identity
            persistence["volumes"] = {"/data": app_identity, "/auth-control": control_identity}
            state["resourceIds"]["appDataVolume"] = _volume_id(app_volume)
            state["resourceIds"]["controlVolume"] = _volume_id(control_volume)
            persistence["recovery"] = {
                "planSha256": plan["planSha256"],
                "previousContractSha256": plan["previousContractSha256"],
                "maintenanceContractSha256": spec["maintenanceContractSha256"],
                "inspectedAt": datetime.now(timezone.utc).isoformat(),
            }
            _journal(state, "initialization-recovery-fresh-owned")
            _safe_state_write(spec, state)
        except (DeploymentKitError, OSError, subprocess.SubprocessError) as error:
            current = _load_state(spec)
            if (
                not isinstance(current, dict)
                or current.get("operationId") != operation_id
                or not isinstance(current.get("persistence"), dict)
            ):
                raise DeploymentKitError(
                    "Initialization recovery state is unavailable or changed; preserve both volumes."
                ) from None
            current["lifecycle"] = "persistence-blocked"
            current["persistence"]["lifecycle"] = "blocked"
            current["persistence"]["blockError"] = "Sanitized initialization recovery failure."
            _safe_state_write(spec, current)
            raise error
    return {
        "state": "fresh-owned",
        "mutated": True,
        "dataMutated": False,
        "planSha256": plan["planSha256"],
        "appDataVolume": plan["appDataVolume"],
        "controlVolume": plan["controlVolume"],
    }


def _maintenance_run(
    docker: str,
    args: list[str],
    *,
    timeout_seconds: int = 60,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    _require_default_docker_connection()
    environment = dict(os.environ)
    for key in _DOCKER_CONNECTION_OVERRIDES:
        environment.pop(key, None)
    try:
        process = subprocess.Popen(
            [docker, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
    except OSError:
        raise DeploymentKitError("Local Auth maintenance Docker command failed to start.") from None
    deadline = time.monotonic() + timeout_seconds
    output = {"stdout": bytearray(), "stderr": bytearray()}
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None and process.stderr is not None
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DeploymentKitError("Local Auth maintenance Docker command timed out.")
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    if len(output["stdout"]) + len(output["stderr"]) + len(chunk) > _MAINTENANCE_OUTPUT_LIMIT:
                        raise DeploymentKitError("Local Auth maintenance Docker output limit exceeded.")
                    output[key.data].extend(chunk)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeploymentKitError("Local Auth maintenance Docker command timed out.")
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise DeploymentKitError("Local Auth maintenance Docker command timed out.") from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
    completed = subprocess.CompletedProcess(
        [docker, *args], returncode,
        output["stdout"].decode("utf-8", errors="replace"),
        output["stderr"].decode("utf-8", errors="replace"),
    )
    if check and completed.returncode != 0:
        raise DeploymentKitError("Local Auth maintenance Docker command failed.")
    return completed


def _maintenance_inspect(docker: str, kind: str, identity: str) -> dict[str, Any] | None:
    completed = _maintenance_run(docker, [kind, "inspect", identity], check=False)
    if completed.returncode != 0:
        error = completed.stderr.strip().casefold()
        name = identity.casefold()
        absent = {
            "container": {f"error response from daemon: no such container: {name}"},
            "network": {f"error response from daemon: network {name} not found"},
            "volume": {
                f"error response from daemon: get {name}: no such volume",
                f"error response from daemon: no such volume: {name}",
            },
            "image": {
                f"error response from daemon: no such image: {name}",
                f"error response from daemon: no such image: {name}:latest",
            },
        }
        if error in absent.get(kind, set()):
            return None
        raise DeploymentKitError("Local Auth maintenance inspection failed; state is uncertain.")
    try:
        records = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError):
        raise DeploymentKitError("Docker returned malformed maintenance inspection evidence.")
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        raise DeploymentKitError("Docker returned unexpected maintenance inspection evidence.")
    return records[0]


def _create_persistence_volume(
    docker: str, spec: dict[str, Any], name: str, generation: str, *, control: bool = False
) -> dict[str, Any]:
    labels = {
        **_owner_labels(spec, "auth-control" if control else "app-data"),
        f"{_AUTH_LABEL_PREFIX}.workspace": spec["workspaceIdentity"],
        f"{_AUTH_LABEL_PREFIX}.generation": generation,
    }
    _maintenance_run(docker, ["volume", "create", *_docker_labels(labels), name])
    volume = _maintenance_inspect(docker, "volume", name)
    if volume is None:
        raise DeploymentKitError("The created app-data volume could not be inspected.")
    _persistence_volume_identity(spec, volume, generation, control=control)
    return volume


def _enrollment_volumes(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> dict[str, dict[str, str]]:
    if (
        state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION
        or state.get("workspaceIdentity") != spec["workspaceIdentity"]
        or state.get("dockerEngineId") != _docker_engine_identity(docker, maintenance=True)
    ):
        raise DeploymentKitError("Protected enrollment state belongs to another workspace or Docker engine.")
    persistence = state["persistence"]
    result = {}
    for target, key in (("/data", "appDataVolume"), ("/auth-control", "controlVolume")):
        volume = _maintenance_inspect(docker, "volume", _resource_names(spec)[key])
        if volume is None:
            raise DeploymentKitError("A protected enrollment volume is missing; preserve the remaining state.")
        identity = _persistence_volume_identity(
            spec, volume, persistence["volumeGeneration"], control=key == "controlVolume"
        )
        if identity != persistence["volumes"].get(target):
            raise DeploymentKitError("Protected enrollment volume identity changed.")
        result[target] = identity
    return result


def _enrollment_environment(state: dict[str, Any]) -> dict[str, str]:
    persistence = state["persistence"]
    prefix = "ProjectForge__Authentication__"
    return {
        prefix + "DbPath": _AUTH_DB_PATH,
        prefix + "DataProtectionKeysPath": _AUTH_KEYS_PATH,
        prefix + "LocalKeyRingProofFile": "/auth-control/keyring.proof",
        prefix + "LocalStoreId": persistence["volumeGeneration"],
        prefix + "PublicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        prefix + "Google__ClientId": persistence["maintenanceContract"]["clientId"],
    }


def _enrollment_mount_args(volumes: dict[str, dict[str, str]], access: dict[str, bool]) -> list[str]:
    return [
        value for target, volume in volumes.items() for value in (
            "--mount",
            f"type=volume,source={volume['name']},target={target},volume-nocopy"
            + ("" if access[target] else ",readonly"),
        )
    ]


def _assert_volume_attachments(docker: str, name: str, allowed: set[str]) -> None:
    result = _maintenance_run(
        docker, ["ps", "--all", "--quiet", "--no-trunc", "--filter", f"volume={name}"]
    )
    if set(result.stdout.splitlines()) != allowed:
        raise DeploymentKitError(
            "The app-data volume has unexpected attached containers; explicitly reconcile before maintenance."
        )


def _assert_volume_unattached(docker: str, name: str) -> None:
    _assert_volume_attachments(docker, name, set())


def _run_enrollment_job(
    docker: str, spec: dict[str, Any], state: dict[str, Any], command: str,
    *, capture_id: str | None = None, allowed: dict[str, dict[str, bool]] | None = None,
    capability: dict[str, Any] | None = None, backup: dict[str, str] | None = None,
) -> str | None:
    permitted = allowed or {}
    volumes = _enrollment_volumes(docker, spec, state)
    if backup is not None:
        volumes["/auth-backup"] = backup
    _assert_enrollment_attachments(docker, volumes, permitted)
    contract = state["persistence"]["maintenanceContract"]
    interactive = command in {"confirmArgs", "household-bootstrap"}
    preparing = command == "prepare"
    empty_inspection = command == "inspect-empty"
    inspecting = command in schema_migration.INSPECTIONS
    migrating = command in {*schema_migration.COMMANDS, schema_migration.COMPATIBILITY}
    schema_job = inspecting or migrating
    read_only = command in {"compatibilityArgs", "inspect-empty"}
    access = dict.fromkeys(volumes, not read_only)
    if schema_job:
        if (
            capability is None or capability.get("operation") != schema_migration.OPERATION
            or state.get("lifecycle") != "enrolled-maintenance-intent" or backup is None
        ):
            raise DeploymentKitError("Exact stopped schema migration intent and backup are required.")
        access = (dict.fromkeys(volumes, False) if inspecting else schema_migration.command_access(command))
    nonce = uuid.uuid4().hex
    name = f"pf-local-auth-enroll-{nonce}"
    image = (state["persistence"]["preparationImageId"] if preparing or empty_inspection or inspecting
             else capability["successorImage"] if migrating else state["persistence"]["imageId"])
    if (inspecting or empty_inspection) and _resolve_preparation_image(docker) != image:
        raise DeploymentKitError("The pinned maintenance inspection image changed.")
    entrypoint = "/bin/sh" if preparing or empty_inspection or inspecting else contract["entrypoint"]
    environment = {} if preparing or empty_inspection or inspecting else _enrollment_environment(state)
    if backup is not None and not inspecting:
        environment["ProjectForge__Authentication__LocalBackupRoot"] = "/auth-backup"
    image_info = _maintenance_inspect(docker, "image", image)
    image_env = image_info.get("Config", {}).get("Env") if image_info is not None else None
    if (not isinstance(image_env, list) or any(not isinstance(item, str) for item in image_env)
            or image_info.get("Id") != image):
        raise DeploymentKitError("Exact enrollment job image environment is unavailable.")
    if not preparing and not empty_inspection and not inspecting and (
        sorted(image_env) != sorted(contract.get("imageEnvironment", []))
        or any(key in environment for key, _, _ in (item.partition("=") for item in image_env))
    ):
        raise DeploymentKitError("Enrollment image environment differs from the reviewed non-secret contract.")
    args = [
        "-ec",
        'for path in /data /auth-control; do '
        'contents=$(ls -A "$path") || exit 2; test -z "$contents" || exit 1; done; '
        'for path in /data /auth-control; do chown 1654:1654 "$path"; chmod 0700 "$path"; done',
    ] if preparing else [
        "-ec",
        'test -d /data && test -r /data && test -x /data || exit 2; '
        'test -d /auth-control && test -r /auth-control && test -x /auth-control || exit 2; '
        'data_contents=$(ls -A /data) || exit 2; '
        'control_contents=$(ls -A /auth-control) || exit 2; '
        'if test -z "$data_contents" && test -z "$control_contents"; '
        'then printf "empty\\n"; else printf "nonempty\\n"; fi',
    ] if empty_inspection else (
        schema_migration.inspection_args(command, state["persistence"]["volumeGeneration"]) if inspecting
        else schema_migration.command_args(contract, capability, command) if migrating
        else list(capability["args"] if capability is not None else contract[command])
    )
    if command == "confirmArgs":
        if capture_id is None or not re.fullmatch(r"[0-9a-f]{32}", capture_id):
            raise DeploymentKitError("Exact selected enrollment capture is required.")
        args.append(capture_id)
    operation = state["persistence"].get("job")
    if operation is not None:
        raise DeploymentKitError("Previous enrollment job requires explicit inspection.")
    expected_env = [*image_env, *(f"{key}={value}" for key, value in environment.items())]
    operation = {"nonce": nonce, "name": name, "image": image, "entrypoint": entrypoint,
                 "args": args, "writable": access["/data"], "command": command, "phase": "create-intent"}
    operation["environmentSha256"] = _state_snapshot_hash(sorted(expected_env))
    if schema_job:
        operation["access"] = access
    if backup is not None:
        operation["backup"] = backup
    state["persistence"]["job"] = operation
    _safe_state_write(spec, state)
    create = [
        "create", "--pull", "never", "--name", name, "--label", f"{_MAINTENANCE_LABEL}={nonce}",
        "--network", "none", "--restart", "no", "--read-only", "--no-healthcheck", "--log-driver", "none",
        "--user", "0:0" if preparing else _AUTH_UID_GID, "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        *(["--cap-add", "CHOWN", "--cap-add", "FOWNER", "--cap-add", "DAC_OVERRIDE"] if preparing else []),
        *(["--interactive", "--tty"] if interactive else []),
        *_enrollment_mount_args(volumes, access),
        *(flag for key, value in environment.items() for flag in ("--env", f"{key}={value}")),
        "--entrypoint", entrypoint, image, *args,
    ]
    cid = _maintenance_run(docker, create).stdout.strip()
    if not _MAINTENANCE_CONTAINER_ID.fullmatch(cid):
        raise DeploymentKitError("Enrollment job identity could not be recorded; preserve state.")
    operation["containerId"] = cid
    operation["phase"] = "created"
    _safe_state_write(spec, state)
    info = _verify_enrollment_job(docker, cid, operation)
    if info.get("State", {}).get("Status") != "created":
        raise DeploymentKitError("Enrollment job was started outside the approved lifecycle.")
    attached = {**permitted, cid: access}
    def verify_attachments(expected: dict[str, dict[str, bool]]) -> None:
        if state.get("lifecycle") in _CUSTODY_INTENTS:
            _verify_enrolled_custody(docker, spec, state, running=False, attachments=expected, backup=backup)
        else:
            _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state), expected)

    verify_attachments(attached)
    if permitted:
        original = _enrollment_app(docker, spec, state)
        if set(permitted) != {original["Id"]} or original["State"]["Running"]:
            raise DeploymentKitError("The exact protected runtime must remain stopped during enrollment maintenance.")
    operation["phase"] = "start-intent"
    _safe_state_write(spec, state)
    if interactive:
        # Terminal output and consent go only to the operator, never to the journal or Docker logs.
        try:
            result = subprocess.run(
                [docker, "start", "--attach", "--interactive", cid], timeout=300, check=False
            )
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
            raise DeploymentKitError("Protected Auth terminal interrupted; use exact stop-only recovery.") from None
    else:
        result = _maintenance_run(docker, ["start", "--attach", cid], timeout_seconds=60, check=False)
    observed = _verify_enrollment_job(docker, cid, operation).get("State", {})
    inspection_failed = (
        empty_inspection and result.returncode == 2
        and observed.get("Status") == "exited" and observed.get("Running") is False
        and observed.get("ExitCode") == 2 and observed.get("OOMKilled") is False
        and observed.get("Error") == ""
    )
    normal_exit = (
        result.returncode == 0 and observed.get("Status") == "exited"
        and observed.get("Running") is False and observed.get("ExitCode") == 0
        and observed.get("OOMKilled") is False and observed.get("Error") == ""
    )
    if not normal_exit and not inspection_failed:
        raise DeploymentKitError("Enrollment job did not complete cleanly; preserve its state.")
    verify_attachments(attached)
    operation["phase"] = "exit-verified"
    _safe_state_write(spec, state)
    _maintenance_run(docker, ["rm", cid])
    if _maintenance_inspect(docker, "container", cid) is not None:
        raise DeploymentKitError("Exited enrollment job removal could not be verified.")
    verify_attachments(permitted)
    del state["persistence"]["job"]
    _safe_state_write(spec, state)
    if inspection_failed:
        return "inspection-error"
    return result.stdout if inspecting or empty_inspection else None


def _verify_enrollment_job(docker: str, cid: str, operation: dict[str, Any]) -> dict[str, Any]:
    info = _maintenance_inspect(docker, "container", cid)
    if not _owned_maintenance_container(info, cid, operation["name"], operation["nonce"]):
        raise DeploymentKitError("Enrollment job identity is missing or changed.")
    config, host = info.get("Config", {}), info.get("HostConfig", {})
    preparing = operation["command"] == "prepare"
    interactive = operation["command"] in {"confirmArgs", "household-bootstrap"}
    command = operation["command"]
    destinations = set() if command == "local-schema-info" else {"/data", "/auth-control"}
    if operation.get("backup") is not None:
        destinations.add("/auth-backup")
    if (
        info.get("Image") != operation["image"] or config.get("Image") != operation["image"]
        or config.get("Entrypoint") != [operation["entrypoint"]] or config.get("Cmd") != operation["args"]
        or config.get("User") != ("0:0" if preparing else _AUTH_UID_GID)
        or config.get("OpenStdin") is not interactive or config.get("Tty") is not interactive
        or host.get("NetworkMode") != "none" or host.get("RestartPolicy", {}).get("Name") != "no"
        or host.get("ReadonlyRootfs") is not True or host.get("Privileged") is not False
        or host.get("LogConfig", {}).get("Type") != "none"
        or not isinstance(config.get("Env"), list)
        or any(not isinstance(value, str) for value in config["Env"])
        or _state_snapshot_hash(sorted(config["Env"])) != operation["environmentSha256"]
        or {cap.removeprefix("CAP_") for cap in host.get("CapDrop") or ()} != {"ALL"}
        or {cap.removeprefix("CAP_") for cap in host.get("CapAdd") or ()}
        != ({"CHOWN", "FOWNER", "DAC_OVERRIDE"} if preparing else set())
        or host.get("PortBindings") not in (None, {})
        or {m.get("Destination") for m in info.get("Mounts", [])} not in (
            destinations, destinations | {"/tmp"}
        )
    ):
        raise DeploymentKitError("Enrollment job does not match the reviewed container contract.")
    observation = command in {"local-schema-info", "local-schema-observe", "rollout-compatibility"}
    if observation or command in {
        *schema_migration.COMMANDS, schema_migration.COMPATIBILITY, *schema_migration.INSPECTIONS
    }:
        expected_access = (dict.fromkeys(destinations, False) if observation or command in schema_migration.INSPECTIONS
                           else schema_migration.command_access(command))
        mounts = info.get("Mounts", [])
        if (
            (not observation and command != "schema-inspect-protected" and operation.get("backup") is None)
            or operation.get("access") != expected_access
            or set(expected_access) != destinations
            or host.get("PublishAllPorts") is not False
            or host.get("SecurityOpt") != ["no-new-privileges"]
            or host.get("Tmpfs") != {"/tmp": "rw,nosuid,nodev,size=64m"}
            or host.get("Binds") not in (None, [])
            or (config.get("Healthcheck") or {}).get("Test") != ["NONE"]
            or any(mount.get("RW") is not expected_access[mount["Destination"]]
                   for mount in mounts if mount.get("Destination") in expected_access)
            or len(mounts) != len({mount.get("Destination") for mount in mounts})
        ):
            raise DeploymentKitError("Schema maintenance container differs from the exact read/write boundary.")
    return info


def _observe_rollout_schema(
    docker: str, spec: dict[str, Any], state: dict[str, Any], image: str, *, live: bool,
    compatibility: bool = False, backup: dict[str, str] | None = None,
    inspect_protected: bool = False,
) -> str:
    inspecting = backup is not None or inspect_protected
    command = (
        "schema-inspect-complete" if backup is not None
        else "schema-inspect-protected" if inspect_protected
        else "rollout-compatibility" if compatibility
        else "local-schema-observe" if live else "local-schema-info"
    )
    contract = state["persistence"]["maintenanceContract"]
    if inspecting:
        if not live or compatibility or (backup is not None and inspect_protected) or state["lifecycle"] != _CUSTODY_STOPPED:
            raise DeploymentKitError("Stopped inventory inspection requires exact stopped custody.")
        image = state["persistence"]["preparationImageId"]
        if _resolve_preparation_image(docker) != image:
            raise DeploymentKitError("The pinned maintenance inspection image changed.")
        image_info = _maintenance_inspect(docker, "image", image)
        image_env = image_info.get("Config", {}).get("Env") if image_info is not None else None
        if (not isinstance(image_env, list) or any(not isinstance(item, str) for item in image_env)
                or image_info.get("Id") != image):
            raise DeploymentKitError("Exact maintenance inspection image environment is unavailable.")
        entrypoint = "/bin/sh"
        args = schema_migration.inspection_args(command, state["persistence"]["volumeGeneration"])
    else:
        if compatibility and (not live or state["lifecycle"] not in {"active", _CUSTODY_STOPPED}):
            raise DeploymentKitError("Successor compatibility requires exact enrolled custody.")
        if live and not compatibility and image != state["appImage"]:
            raise DeploymentKitError("Schema observation requires the enrolled image.")
        schema_migration.validate_image(docker, {"image": state["appImage"], "successorImage": image}, state)
        entrypoint = contract["entrypoint"]
        args = contract["compatibilityArgs"] if compatibility else [*contract["serveArgs"][:-1], command]
        if not compatibility and any(args[:len(contract[key])] == contract[key] for key in (
            "firstInstallArgs", "compatibilityArgs", "captureArgs", "confirmArgs", "serveArgs",
        )):
            raise DeploymentKitError("Schema observation cannot alias an enrolled runtime command.")
        image_env = contract.get("imageEnvironment", [])
    running = state["lifecycle"] == "active"
    before = _verify_enrolled_custody(docker, spec, state, running=running, backup=backup)
    volumes = _enrollment_volumes(docker, spec, state) if live else {}
    if backup is not None:
        volumes["/auth-backup"] = backup
    access = dict.fromkeys(volumes, False)
    environment = {} if inspecting or not live else _enrollment_environment(state)
    if any(key in environment for key, _, _ in (item.partition("=") for item in image_env)):
        raise DeploymentKitError("Schema observation environment overlaps the enrolled image environment.")
    nonce = uuid.uuid4().hex
    name = f"pf-local-auth-observe-{nonce}"
    operation = {
        "nonce": nonce, "name": name, "image": image, "entrypoint": entrypoint,
        "args": args, "command": command, "access": access,
        "environmentSha256": _state_snapshot_hash(sorted([
            *image_env, *(f"{key}={value}" for key, value in environment.items()),
        ])),
    }
    if backup is not None:
        operation["backup"] = backup["name"]
    cid = _maintenance_run(docker, [
        "create", "--pull", "never", "--name", name, "--label", f"{_MAINTENANCE_LABEL}={nonce}",
        "--network", "none", "--restart", "no", "--read-only", "--no-healthcheck", "--log-driver", "none",
        "--user", _AUTH_UID_GID, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m", *_enrollment_mount_args(volumes, access),
        *(flag for key, value in environment.items() for flag in ("--env", f"{key}={value}")),
        "--entrypoint", entrypoint, image, *args,
    ]).stdout.strip()
    if not _MAINTENANCE_CONTAINER_ID.fullmatch(cid):
        raise DeploymentKitError("Temporary schema observation container identity is unavailable.")
    if _verify_enrollment_job(docker, cid, operation).get("State", {}).get("Status") != "created":
        raise DeploymentKitError("Temporary schema observation container was started unexpectedly.")
    try:
        if live:
            attachments = {before[0]: _enrollment_access("serve"), cid: access}
            if before != _verify_enrolled_custody(
                docker, spec, state, running=running, attachments=attachments, backup=backup,
            ):
                raise DeploymentKitError("Custody changed before schema observation.")
        result = _maintenance_run(docker, ["start", "--attach", cid], check=False)
        observed = _verify_enrollment_job(docker, cid, operation)["State"]
        if (result.returncode != 0 or observed.get("Status") != "exited"
                or observed.get("Running") is not False or observed.get("ExitCode") != 0
                or observed.get("OOMKilled") is not False or observed.get("Error") != ""):
            raise DeploymentKitError("The fixed read-only schema observer did not complete successfully.")
    finally:
        _verify_enrollment_job(docker, cid, operation)
        _maintenance_run(docker, ["rm", "--force", cid])
        if _maintenance_inspect(docker, "container", cid) is not None:
            raise DeploymentKitError("Temporary schema observation container removal could not be verified.")
    if before != _verify_enrolled_custody(docker, spec, state, running=running, backup=backup):
        raise DeploymentKitError("Custody changed during schema observation.")
    return result.stdout


def _assert_enrollment_attachments(
    docker: str,
    volumes: dict[str, dict[str, str]],
    allowed: dict[str, dict[str, bool]],
    caddy_volumes: dict[str, tuple[str, str]] | None = None,
    *,
    retiring_networks: dict[str, set[str]] | None = None,
) -> None:
    """Verify protected mount targets across the whole local engine."""
    if not (retiring_networks is not None and volumes.keys() <= {"/data", "/auth-control"}) and set(volumes) not in (
        {"/data", "/auth-control"}, {"/data", "/auth-control", "/auth-backup"},
    ):
        raise DeploymentKitError("Exact enrollment data and control volumes are required.")

    def canonical(value: object) -> bool:
        return (
            isinstance(value, str)
            and value.startswith("/")
            and not value.startswith("//")
            and value != "/"
            and os.path.normpath(value) == value
        )

    def overlaps(left: str, right: str) -> bool:
        return left == right or left.startswith(right + "/") or right.startswith(left + "/")

    caddy_volumes = caddy_volumes or {}
    roots = [volume.get("mountpoint") for volume in volumes.values()] + [
        root for _, root in caddy_volumes.values()
    ]
    names = [volume.get("name") for volume in volumes.values()] + list(caddy_volumes)
    if (
        any(not name for name in names) or len(set(names)) != len(names)
        or any(not canonical(root) for root in roots)
        or any(overlaps(root, other) for index, root in enumerate(roots) for other in roots[:index])
    ):
        raise DeploymentKitError("Enrollment volume roots are ambiguous or overlap.")
    listing = _maintenance_run(docker, ["ps", "--all", "--quiet", "--no-trunc"])
    ids = listing.stdout.splitlines()
    if (
        len(set(ids)) != len(ids)
        or any(not _MAINTENANCE_CONTAINER_ID.fullmatch(cid) for cid in ids)
        or not allowed.keys() <= set(ids)
    ):
        raise DeploymentKitError("Complete enrollment attachment inventory could not be verified.")
    def inspect_containers(batch: list[str]) -> list[dict[str, Any] | None]:
        if len(batch) <= 4:
            return [_maintenance_inspect(docker, "container", cid) for cid in batch]
        completed = _maintenance_run(docker, ["container", "inspect", "--", *batch], check=False)
        if completed.returncode != 0:
            return [_maintenance_inspect(docker, "container", cid) for cid in batch]
        try:
            records = json.loads(completed.stdout)
        except (json.JSONDecodeError, TypeError):
            raise DeploymentKitError("Docker returned malformed maintenance inspection evidence.")
        if (
            not isinstance(records, list) or len(records) != len(batch)
            or any(not isinstance(item, dict) for item in records)
        ):
            raise DeploymentKitError("Docker returned unexpected maintenance inspection evidence.")
        return records

    by_name = {volume["name"]: target for target, volume in volumes.items()}
    records: list[dict[str, Any] | None] = []
    for index in range(0, len(ids), 32):
        records.extend(inspect_containers(ids[index:index + 32]))
    for cid, info in zip(ids, records, strict=True):
        mounts = info.get("Mounts") if info is not None else None
        if not isinstance(mounts, list) or info.get("Id") != cid:
            raise DeploymentKitError("Enrollment attachment inspection is incomplete or changed.")
        if retiring_networks is not None:
            networks = (info.get("NetworkSettings") or {}).get("Networks")
            if (not isinstance(networks, dict)
                    or any(cid not in retiring_networks[name] for name in networks.keys() & retiring_networks.keys())
                    or (any(cid in members for members in retiring_networks.values())
                        and not networks.keys() <= retiring_networks.keys())):
                raise DeploymentKitError("Foreign container or network attachments prevent enrollment reset.")
        observed = {}
        expected = allowed.get(cid, {})
        for mount in mounts:
            if not isinstance(mount, dict) or not canonical(mount.get("Destination")):
                raise DeploymentKitError("Enrollment mount inspection is malformed.")
            kind, source, destination = mount.get("Type"), mount.get("Source"), mount["Destination"]
            if kind not in ("bind", "volume", "tmpfs", "image"):
                raise DeploymentKitError("Enrollment mount type could not be verified.")
            if kind in {"bind", "volume"} and not canonical(source):
                raise DeploymentKitError("Enrollment mount source could not be verified.")
            name = mount.get("Name") if kind == "volume" else None
            target = by_name.get(name) if isinstance(name, str) else None
            if isinstance(name, str) and name in caddy_volumes:
                if caddy_volumes[name] != (cid, source):
                    raise DeploymentKitError("Unexpected Caddy storage attachment.")
            elif target is not None:
                if (
                    target not in expected or target in observed or destination != target
                    or source != volumes[target]["mountpoint"] or mount.get("RW") is not expected[target]
                ):
                    raise DeploymentKitError("Unexpected protected enrollment volume attachment.")
                host = info.get("HostConfig")
                declared = host.get("Mounts") if isinstance(host, dict) else None
                matching = [
                    spec for spec in declared
                    if isinstance(spec, dict) and spec.get("Target") == target
                ] if isinstance(declared, list) else []
                options = matching[0].get("VolumeOptions") if len(matching) == 1 else None
                if (
                    len(matching) != 1 or not isinstance(options, dict)
                    or options.get("NoCopy") is not True
                    or options.get("Subpath") not in (None, "")
                ):
                    raise DeploymentKitError("Protected enrollment mount must use the exact whole volume without copying.")
                observed[target] = mount["RW"]
            elif (
                kind in {"bind", "volume"}
                and any(overlaps(source, root) for root in roots)
            ):
                raise DeploymentKitError("Unexpected mount alias to protected enrollment storage.")
            elif expected and any(overlaps(destination, target) for target in volumes):
                raise DeploymentKitError("Unexpected mount shadows a protected enrollment path.")
        if observed != expected:
            raise DeploymentKitError("Expected protected enrollment attachments are missing.")


def _validate_maintenance_container(
    info: dict[str, Any] | None,
    *,
    cid: str,
    name: str,
    nonce: str,
    image: str,
    entrypoint: str,
    arguments: list[str],
    environment: list[str],
    volume_name: str,
    read_only: bool,
    user: str = _AUTH_UID_GID,
    cap_add: list[str] | None = None,
) -> None:
    config = info.get("Config") if isinstance(info, dict) else None
    host = info.get("HostConfig") if isinstance(info, dict) else None
    mounts = info.get("Mounts") if isinstance(info, dict) else None
    if not isinstance(config, dict) or not isinstance(host, dict) or not isinstance(mounts, list):
        raise DeploymentKitError("The maintenance container execution boundary mismatch.")
    volumes = config.get("Volumes") or {}
    env = config.get("Env") or []
    healthcheck = config.get("Healthcheck")
    restart = host.get("RestartPolicy")
    added_capabilities = host.get("CapAdd") or []
    if (
        info.get("Id") != cid
        or info.get("Name") != f"/{name}"
        or info.get("Image") != image
        or info.get("Path") != entrypoint
        or info.get("Args") != arguments
        or config.get("Entrypoint") != [entrypoint]
        or config.get("Cmd") != arguments
        or not isinstance(config.get("Labels"), dict)
        or config["Labels"].get(_MAINTENANCE_LABEL) != nonce
        or config.get("User") != user
        or not isinstance(env, list)
        or any(not isinstance(item, str) for item in env)
        or sorted(env) != sorted(environment)
        or not isinstance(healthcheck, dict)
        or healthcheck.get("Test") != ["NONE"]
        or not isinstance(volumes, dict)
        or set(volumes) - {"/data"}
        or host.get("NetworkMode") != "none"
        or host.get("Privileged") is not False
        or host.get("ReadonlyRootfs") is not True
        or not isinstance(restart, dict)
        or restart.get("Name") != "no"
        or host.get("PortBindings") not in (None, {})
        or host.get("PublishAllPorts") is not False
        or host.get("CapDrop") != ["ALL"]
        or not isinstance(added_capabilities, list)
        or any(not isinstance(item, str) for item in added_capabilities)
        or sorted(added_capabilities) != sorted(f"CAP_{capability}" for capability in (cap_add or []))
        or host.get("SecurityOpt") != ["no-new-privileges"]
        or host.get("Tmpfs") != {"/tmp": "rw,nosuid,nodev,size=64m"}
        or host.get("Binds") not in (None, [])
        or len(mounts) != 1
        or not isinstance(mounts[0], dict)
        or mounts[0].get("Type") != "volume"
        or mounts[0].get("Name") != volume_name
        or mounts[0].get("Destination") != "/data"
        or mounts[0].get("RW") is not (not read_only)
    ):
        raise DeploymentKitError("The maintenance container execution boundary mismatch.")


def _prepare_fresh_maintenance_volume(
    plan: dict[str, Any],
) -> None:
    docker = _docker(maintenance=True)
    if _docker_engine_identity(docker, maintenance=True) != plan["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after initialization planning; create a fresh plan.")
    image_id = _resolve_preparation_image(docker)
    if image_id != plan.get("preparationImageId"):
        raise DeploymentKitError("The pinned volume-preparation image changed; create a fresh plan.")
    image = _inspect(docker, "image", image_id, maintenance=True)
    config = image.get("Config") if isinstance(image, dict) else None
    environment = config.get("Env") if isinstance(config, dict) else None
    if not isinstance(environment, list) or any(not isinstance(item, str) for item in environment):
        raise DeploymentKitError("The pinned volume-preparation image environment is unavailable.")
    _execute_maintenance_container(
        plan,
        image=image_id,
        entrypoint="/bin/sh",
        arguments=[
            "-c",
            'test -z "$(ls -A /data)" && mkdir /data/keys && '
            "chown 1654:1654 /data /data/keys && chmod 700 /data /data/keys",
        ],
        environment=environment,
        read_only=False,
        user="0:0",
        cap_add=["CHOWN", "FOWNER", "DAC_OVERRIDE"],
        purpose="prepare",
    )


def _owned_maintenance_container(
    info: dict[str, Any] | None, cid: str, name: str, nonce: str
) -> bool:
    config = info.get("Config") if isinstance(info, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    return (
        isinstance(info, dict)
        and info.get("Id") == cid
        and info.get("Name") == f"/{name}"
        and isinstance(labels, dict)
        and labels.get(_MAINTENANCE_LABEL) == nonce
    )


def _execute_maintenance_container(
    plan: dict[str, Any],
    *,
    image: str,
    entrypoint: str,
    arguments: list[str],
    environment: list[str],
    read_only: bool,
    user: str,
    cap_add: list[str],
    purpose: str,
    allowed_attachments: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    spec = plan["spec"]
    docker = _docker(maintenance=True)
    state = _load_state(spec)
    if not isinstance(state, dict) or not isinstance(state.get("persistence"), dict):
        raise DeploymentKitError("Maintenance requires the exact recorded persistence state.")
    nonce = uuid.uuid4().hex
    name = f"pf-local-auth-init-{nonce}"
    operation = {"purpose": purpose, "nonce": nonce, "name": name, "phase": "create-intent"}
    state["persistence"]["operation"] = operation
    _safe_state_write(spec, state)
    _assert_volume_attachments(docker, plan["appDataVolume"], set(allowed_attachments))
    create_args = [
        "create", "--pull", "never", "--name", name,
        "--label", f"{_MAINTENANCE_LABEL}={nonce}",
        "--network", "none", "--restart", "no", "--user", user,
        "--cap-drop", "ALL",
        *[value for capability in cap_add for value in ("--cap-add", capability)],
        "--security-opt", "no-new-privileges", "--read-only", "--no-healthcheck",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--mount",
        f"type=volume,source={plan['appDataVolume']},target=/data,volume-nocopy"
        + (",readonly" if read_only else ""),
        "--entrypoint", entrypoint, image, *arguments,
    ]
    cid: str | None = None
    owned = False
    unrecorded_initialization = False
    try:
        try:
            created = _maintenance_run(docker, create_args).stdout.strip()
            if not _MAINTENANCE_CONTAINER_ID.fullmatch(created):
                raise DeploymentKitError("The maintenance container identity is unavailable.")
            cid = created
            info = _maintenance_inspect(docker, "container", cid)
            if not _owned_maintenance_container(info, cid, name, nonce):
                raise DeploymentKitError("The maintenance container identity is ambiguous.")
            owned = True
            operation["containerId"] = cid
            operation["phase"] = "created"
            _safe_state_write(spec, state)
            _validate_maintenance_container(
                info, cid=cid, name=name, nonce=nonce, image=image,
                entrypoint=entrypoint, arguments=arguments, environment=environment,
                volume_name=plan["appDataVolume"], read_only=read_only,
                user=user, cap_add=cap_add,
            )
            volume = _inspect(docker, "volume", plan["appDataVolume"], maintenance=True)
            persistence = state["persistence"]
            if (
                _docker_engine_identity(docker, maintenance=True) != plan["dockerEngineId"]
                or not isinstance(volume, dict)
                or _persistence_volume_identity(spec, volume, persistence.get("volumeGeneration"))
                != persistence.get("volumeIdentity")
            ):
                raise DeploymentKitError("The app-data volume or Docker engine changed before maintenance.")
            _assert_volume_attachments(docker, plan["appDataVolume"], {cid, *allowed_attachments})
            operation["phase"] = "start-intent"
            _safe_state_write(spec, state)
            started = _maintenance_run(docker, ["start", "--attach", cid], timeout_seconds=60, check=False)
            final = _maintenance_inspect(docker, "container", cid)
            state_info = final.get("State", {}) if isinstance(final, dict) else {}
            exit_code = state_info.get("ExitCode")
            if (
                not _owned_maintenance_container(final, cid, name, nonce)
                or state_info.get("Status") != "exited"
                or state_info.get("OOMKilled") is not False
                or state_info.get("Error") != ""
                or type(exit_code) is not int
                or not 0 <= exit_code < 125
                or started.returncode not in (0, exit_code)
            ):
                raise DeploymentKitError("Maintenance did not exit normally within the approved timeout.")
            if exit_code != 0:
                raise DeploymentKitError("The Project-owned maintenance command refused initialization.")
            if purpose == "initialize":
                unrecorded_initialization = True
                _journal(state, "initialization-completed")
                _safe_state_write(spec, state)
                unrecorded_initialization = False
        finally:
            if unrecorded_initialization:
                raise DeploymentKitError(
                    "Initialization succeeded but its completion could not be recorded; "
                    "preserve the maintenance container and reconcile."
                ) from None
            if cid is None or not owned:
                listed = _maintenance_run(
                    docker, ["ps", "--all", "--quiet", "--no-trunc", "--filter",
                             f"label={_MAINTENANCE_LABEL}={nonce}"]
                ).stdout.splitlines()
                if (
                    len(listed) != 1
                    or not _MAINTENANCE_CONTAINER_ID.fullmatch(listed[0])
                    or (cid is not None and cid != listed[0])
                ):
                    raise DeploymentKitError(
                        f"Maintenance container cleanup unverified; inspect operation nonce {nonce}. "
                        "Do not remove the app-data volume."
                    ) from None
                recovered = listed[0]
                info = _maintenance_inspect(docker, "container", recovered)
                _validate_maintenance_container(
                    info, cid=recovered, name=name, nonce=nonce, image=image,
                    entrypoint=entrypoint, arguments=arguments, environment=environment,
                    volume_name=plan["appDataVolume"], read_only=read_only,
                    user=user, cap_add=cap_add,
                )
                cid = recovered
                owned = True
                operation["containerId"] = cid
                operation["phase"] = "recovered"
                _safe_state_write(spec, state)
            current = _maintenance_inspect(docker, "container", cid)
            if not _owned_maintenance_container(current, cid, name, nonce):
                raise DeploymentKitError("Maintenance container cleanup identity is ambiguous.")
            current_state = current.get("State") if isinstance(current, dict) else None
            if not isinstance(current_state, dict) or type(current_state.get("Running")) is not bool:
                raise DeploymentKitError("Maintenance container stop status is unknown.")
            if current_state["Running"]:
                _maintenance_run(docker, ["stop", "--time", "2", cid], timeout_seconds=15)
                current = _maintenance_inspect(docker, "container", cid)
                if (
                    not _owned_maintenance_container(current, cid, name, nonce)
                    or current.get("State", {}).get("Running") is not False
                ):
                    raise DeploymentKitError("Maintenance container stop could not be verified.")
            _maintenance_run(docker, ["rm", cid], timeout_seconds=30)
            if _maintenance_inspect(docker, "container", cid) is not None:
                raise DeploymentKitError("Maintenance container removal could not be verified.")
            operation["phase"] = "removed"
            _safe_state_write(spec, state)
    except (DeploymentKitError, OSError, subprocess.SubprocessError):
        state["persistence"]["lifecycle"] = "blocked"
        if state.get("lifecycle") == "persistence-only":
            state["lifecycle"] = "persistence-blocked"
        _safe_state_write(spec, state)
        raise
    result = {"containerId": cid, "operationNonce": nonce}
    if purpose == "key-inspection":
        result["output"] = started.stdout
    return result


def _run_maintenance_container(
    plan: dict[str, Any],
    *,
    read_only: bool,
    arguments: list[str],
    expected_persistence_state: str = "verified-current",
    allowed_attachments: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    spec = plan["spec"]
    _require_supported_host()
    docker = _docker(maintenance=True)
    if _docker_engine_identity(docker, maintenance=True) != plan["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after initialization planning; create a fresh plan.")
    image = _inspect(docker, "image", spec["image"], maintenance=True)
    if not isinstance(image, dict) or image.get("Id") != spec["image"]:
        raise DeploymentKitError("The exact initialization image changed; create a fresh plan.")

    volume = _inspect(docker, "volume", plan["appDataVolume"], maintenance=True)
    if volume is None:
        raise DeploymentKitError("The exact owned app-data volume is missing.")
    state = _load_state(spec)
    recorded_volume_id = state.get("resourceIds", {}).get("appDataVolume") if state else None
    if recorded_volume_id and _volume_id(volume) != recorded_volume_id:
        raise DeploymentKitError("The exact owned app-data volume identity changed.")
    persistence = state.get("persistence") if state else None
    if (
        not isinstance(persistence, dict)
        or state.get("workspaceIdentity") != spec["workspaceIdentity"]
        or state.get("dockerEngineId") != plan["dockerEngineId"]
        or _persistence_volume_identity(spec, volume, persistence.get("volumeGeneration"))
        != persistence.get("volumeIdentity")
    ):
        raise DeploymentKitError("The initialized volume ownership or engine identity changed.")
    if read_only and (
        persistence.get("lifecycle") != expected_persistence_state
        or persistence.get("volumeId") != _volume_id(volume)
        or persistence.get("imageId") != spec["image"]
    ):
        raise DeploymentKitError("Read-only compatibility requires exact verified-current persistence evidence.")
    _assert_volume_attachments(docker, plan["appDataVolume"], set(allowed_attachments))

    contract = spec["maintenanceContract"]
    return _execute_maintenance_container(
        plan, image=spec["image"], entrypoint=contract["entrypoint"], arguments=arguments,
        environment=contract.get("imageEnvironment", []), read_only=read_only,
        user=_AUTH_UID_GID, cap_add=[], purpose="compatibility" if read_only else "initialize",
        allowed_attachments=allowed_attachments,
    )


def _revalidate_initialization_plan(plan: dict[str, Any]) -> None:
    if not isinstance(plan, dict) or plan.get("action") != "initialize-local-https-auth":
        raise DeploymentKitError("A valid local HTTPS Auth initialization plan is required.")
    supplied_digest = plan.get("planSha256")
    projection = dict(plan)
    projection.pop("planSha256", None)
    if supplied_digest != hashlib.sha256(
        json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest():
        raise DeploymentKitError("The initialization plan digest changed; create a fresh plan.")


def check_local_https_auth_initialization(plan: dict[str, Any]) -> dict[str, Any]:
    _revalidate_initialization_plan(plan)
    spec = plan["spec"]
    with _lifecycle_lock(spec):
        plan_digest = plan["planSha256"]
        if plan["mode"] != "already-verified":
            raise DeploymentKitError("No verified existing initialization is available for read-only compatibility.")
        if plan_local_https_auth_initialization(spec)["planSha256"] != plan_digest:
            raise DeploymentKitError("The compatibility plan changed under the lifecycle lock; create a fresh plan.")
        result = _run_maintenance_container(
            plan,
            read_only=True,
            arguments=spec["maintenanceContract"]["compatibilityArgs"],
        )
        return {
            "state": "compatible",
            "mutated": True,
            "dataMutated": False,
            "planSha256": plan_digest,
            "containerId": result["containerId"],
            "appImage": spec["image"],
            "appDataVolume": plan["appDataVolume"],
        }


def _reconcile_initialization_operation(
    docker: str, spec: dict[str, Any], state: dict[str, Any], volume_name: str
) -> None:
    persistence = state["persistence"]
    operation = persistence.get("operation")
    if operation is None:
        return
    if not isinstance(operation, dict):
        raise DeploymentKitError("The recorded maintenance operation is invalid; preserve the volume.")
    nonce = operation.get("nonce")
    name = operation.get("name")
    phase = operation.get("phase")
    purpose = operation.get("purpose")
    recorded_id = operation.get("containerId")
    if (
        not isinstance(nonce, str)
        or not re.fullmatch(r"[0-9a-f]{32}", nonce)
        or name != f"pf-local-auth-init-{nonce}"
        or phase not in {"create-intent", "created", "start-intent", "recovered", "removed"}
        or purpose not in {"prepare", "initialize", "compatibility"}
        or (phase in {"created", "start-intent", "recovered"} and recorded_id is None)
        or (recorded_id is not None and (
            not isinstance(recorded_id, str) or not _MAINTENANCE_CONTAINER_ID.fullmatch(recorded_id)
        ))
    ):
        raise DeploymentKitError("The recorded maintenance operation is invalid; preserve the volume.")
    listed = _maintenance_run(
        docker, ["ps", "--all", "--quiet", "--no-trunc", "--filter",
                 f"label={_MAINTENANCE_LABEL}={nonce}"]
    ).stdout.splitlines()
    if not listed:
        if recorded_id is not None and _maintenance_inspect(docker, "container", recorded_id) is not None:
            raise DeploymentKitError("The recorded maintenance container identity is ambiguous.")
        _assert_volume_unattached(docker, volume_name)
        operation["phase"] = "removed"
        _safe_state_write(spec, state)
        return
    if (
        len(listed) != 1
        or not _MAINTENANCE_CONTAINER_ID.fullmatch(listed[0])
        or (recorded_id is not None and listed[0] != recorded_id)
        or phase == "removed"
    ):
        raise DeploymentKitError("The recorded maintenance container identity is ambiguous.")
    cid = listed[0]
    contract = spec["maintenanceContract"]
    if purpose == "prepare":
        image_id = persistence.get("preparationImageId")
        if image_id != _resolve_preparation_image(docker):
            raise DeploymentKitError("The reviewed preparation image changed.")
        image = _inspect(docker, "image", image_id, maintenance=True)
        config = image.get("Config") if isinstance(image, dict) else None
        environment = config.get("Env") if isinstance(config, dict) else None
        if not isinstance(environment, list) or any(not isinstance(item, str) for item in environment):
            raise DeploymentKitError("The preparation image environment is unavailable.")
        entrypoint = "/bin/sh"
        arguments = [
            "-c", 'test -z "$(ls -A /data)" && mkdir /data/keys && '
            "chown 1654:1654 /data /data/keys && chmod 700 /data /data/keys",
        ]
        user, caps, read_only = "0:0", ["CHOWN", "FOWNER", "DAC_OVERRIDE"], False
    else:
        image_id = spec["image"]
        entrypoint = contract["entrypoint"]
        arguments = contract["firstInstallArgs" if purpose == "initialize" else "compatibilityArgs"]
        environment = contract.get("imageEnvironment", [])
        user, caps, read_only = _AUTH_UID_GID, [], purpose == "compatibility"
    info = _maintenance_inspect(docker, "container", cid)
    _validate_maintenance_container(
        info, cid=cid, name=name, nonce=nonce, image=image_id,
        entrypoint=entrypoint, arguments=arguments, environment=environment,
        volume_name=volume_name, read_only=read_only, user=user, cap_add=caps,
    )
    _assert_volume_attachments(docker, volume_name, {cid})
    container_state = info.get("State") if isinstance(info, dict) else None
    if not isinstance(container_state, dict) or type(container_state.get("Running")) is not bool:
        raise DeploymentKitError("The maintenance container stop status is unknown.")
    if (
        purpose == "initialize"
        and phase == "start-intent"
        and container_state.get("Status") == "exited"
        and container_state.get("ExitCode") == 0
        and container_state.get("OOMKilled") is False
        and container_state.get("Error") == ""
    ):
        _journal(state, "initialization-completed")
        _safe_state_write(spec, state)
    if container_state["Running"]:
        _maintenance_run(docker, ["stop", "--time", "2", cid], timeout_seconds=15)
        info = _maintenance_inspect(docker, "container", cid)
        if not _owned_maintenance_container(info, cid, name, nonce) or info.get("State", {}).get("Running") is not False:
            raise DeploymentKitError("The maintenance container stop could not be verified.")
    _maintenance_run(docker, ["rm", cid], timeout_seconds=30)
    if _maintenance_inspect(docker, "container", cid) is not None:
        raise DeploymentKitError("The maintenance container removal could not be verified.")
    operation["containerId"] = cid
    operation["phase"] = "removed"
    _safe_state_write(spec, state)
    _assert_volume_unattached(docker, volume_name)


def reconcile_local_https_auth_initialization(spec: dict[str, Any]) -> dict[str, Any]:
    if spec.get("enrollmentProfile"):
        raise DeploymentKitError("Protected enrollment never uses initialization reconciliation.")
    _require_supported_host()
    _require_default_docker_connection()
    with _lifecycle_lock(spec, timeout_seconds=30.0):
        state = _load_state(spec)
        if state and state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
            raise DeploymentKitError("Protected enrollment cannot be promoted by initialization reconciliation.")
        persistence = state.get("persistence") if isinstance(state, dict) else None
        if (
            not isinstance(state, dict)
            or state.get("lifecycle") not in {"persistence-only", "persistence-blocked"}
            or not isinstance(persistence, dict)
            or persistence.get("lifecycle") == "verified-current"
        ):
            raise DeploymentKitError("No interrupted initialization is available for reconciliation.")
        if (
            state.get("workspaceIdentity") != spec["workspaceIdentity"]
            or state.get("dockerContext") != "default"
            or persistence.get("imageId") != spec["image"]
            or persistence.get("contractSha256") != spec["maintenanceContractSha256"]
            or persistence.get("maintenanceContract") != spec["maintenanceContract"]
        ):
            raise DeploymentKitError("The reviewed initialization identity changed; preserve the data volume.")
        docker = _docker(maintenance=True)
        engine_id = _docker_engine_identity(docker, maintenance=True)
        if state.get("dockerEngineId") != engine_id:
            raise DeploymentKitError("The recorded Docker engine changed; preserve the data volume.")
        image = _inspect(docker, "image", spec["image"], maintenance=True)
        if not isinstance(image, dict) or image.get("Id") != spec["image"]:
            raise DeploymentKitError("The exact reviewed application image is unavailable.")
        name = _resource_names(spec)["appDataVolume"]
        volume = _inspect(docker, "volume", name, maintenance=True)
        if (
            isinstance(volume, dict)
            and state.get("operationIntent") == "initialize-local-https-auth"
            and state.get("operationId") == persistence.get("volumeGeneration")
            and persistence.get("operationId") is None
            and persistence.get("operation") is None
            and state.get("resourceIds") == {}
            and persistence.get("volumeIdentity") is None
        ):
            identity = _persistence_volume_identity(spec, volume, persistence["volumeGeneration"])
            _assert_volume_unattached(docker, name)
            volume_id = _volume_id(volume)
            state["resourceIds"]["appDataVolume"] = volume_id
            persistence["volumeId"] = volume_id
            persistence["volumeIdentity"] = identity
            persistence["lifecycle"] = "fresh-owned"
            state["lifecycle"] = "persistence-only"
            _journal(state, "app-data-volume-reconciled")
            _safe_state_write(spec, state)
            return {"state": "fresh-owned", "mutated": True, "dataMutated": False, "appDataVolume": name}
        if (
            not isinstance(volume, dict)
            or _volume_id(volume) != state.get("resourceIds", {}).get("appDataVolume")
            or _persistence_volume_identity(spec, volume, persistence.get("volumeGeneration"))
            != persistence.get("volumeIdentity")
        ):
            raise DeploymentKitError("The recorded initialization volume is missing or changed; preserve the data.")
        _reconcile_initialization_operation(docker, spec, state, name)
        journal = state.get("journal")
        completed = isinstance(journal, list) and any(
            isinstance(entry, dict)
            and entry.get("operationId") == state.get("operationId")
            and entry.get("stage") == "initialization-completed"
            for entry in journal
        )
        if not completed or persistence.get("runtimeStartIntent"):
            raise DeploymentKitError(
                "Successful first initialization cannot be proved; preserve the volume for Project-owned repair."
            )
        _assert_volume_unattached(docker, name)
        persistence["lifecycle"] = "checking"
        state["lifecycle"] = "persistence-blocked"
        _safe_state_write(spec, state)
        spec["dockerEngineId"] = engine_id
        _run_maintenance_container(
            {"spec": spec, "dockerEngineId": engine_id, "appDataVolume": name},
            read_only=True,
            arguments=spec["maintenanceContract"]["compatibilityArgs"],
            expected_persistence_state="checking",
        )
        current = _load_state(spec)
        current_persistence = current.get("persistence") if isinstance(current, dict) else None
        if (
            not isinstance(current, dict)
            or not isinstance(current_persistence, dict)
            or current.get("operationId") != state["operationId"]
        ):
            raise DeploymentKitError("Initialization state changed during reconciliation; preserve the volume.")
        current_persistence["lifecycle"] = "verified-current"
        current_persistence["verifiedAt"] = datetime.now(timezone.utc).isoformat()
        current_persistence.pop("blockError", None)
        current["lifecycle"] = "persistence-only"
        _journal(current, "initialization-reconciled")
        _safe_state_write(spec, current)
        return {"state": "verified-current", "mutated": True, "dataMutated": False, "appDataVolume": name}


def apply_local_https_auth_initialization(plan: dict[str, Any]) -> dict[str, Any]:
    _revalidate_initialization_plan(plan)
    spec = plan["spec"]
    if plan["mode"] not in {"fresh", "fresh-owned"}:
        raise DeploymentKitError(
            "Repeat initialization is refused; use init-check for an already-verified volume."
        )
    with _lifecycle_lock(spec, timeout_seconds=30.0):
        current_plan = plan_local_https_auth_initialization(spec)
        if current_plan["planSha256"] != plan["planSha256"]:
            raise DeploymentKitError(
                "The approved initialization plan changed under the lifecycle lock; create a fresh plan."
            )
        docker = _docker(maintenance=True)
        if _docker_engine_identity(docker, maintenance=True) != plan["dockerEngineId"]:
            raise DeploymentKitError("The Docker engine changed after initialization planning; create a fresh plan.")
        current_snapshot = _resource_snapshot(docker, spec, maintenance=True)
        if spec.get("enrollmentProfile"):
            current_snapshot["volumes"]["controlVolume"] = _inspect(
                docker, "volume", _resource_names(spec)["controlVolume"], maintenance=True
            )
        if _snapshot_hash(current_snapshot) != plan["inventorySnapshot"]:
            raise DeploymentKitError("Local HTTPS Auth initialization inventory changed after planning; create a fresh plan.")
        if spec.get("enrollmentProfile") and _retained_enrolled_image(docker, spec) not in {None, spec["image"]}:
            raise DeploymentKitError("The enrolled image retention tag points to an unexpected image.")
        names = _resource_names(spec)
        existing = _inspect(docker, "volume", names["appDataVolume"], maintenance=True)
        existing_control = (
            _inspect(docker, "volume", names["controlVolume"], maintenance=True)
            if spec.get("enrollmentProfile") else None
        )
        if plan["mode"] == "fresh" and existing is not None:
            raise DeploymentKitError("The app-data volume appeared after planning; reconcile rather than replacing it.")
        state = _load_state(spec) if plan["mode"] == "fresh-owned" else {
            "schemaVersion": _ENROLLMENT_STATE_VERSION if spec.get("enrollmentProfile")
            else LOCAL_HTTPS_AUTH_PERSISTENCE_SCHEMA_VERSION,
            "lifecycle": "persistence-only",
            "operationIntent": "initialize-local-https-auth",
            "operationId": uuid.uuid4().hex,
            "journal": [],
            "ownerRepo": spec["ownerRepo"],
            "appSlug": spec["appSlug"],
            "environment": spec["environment"],
            "workspaceIdentity": spec["workspaceIdentity"],
            "dockerContext": spec["dockerContext"],
            "dockerEngineId": spec["dockerEngineId"],
            "appDataVolumeName": names["appDataVolume"],
            "resourceIds": {},
            "persistence": {
                "schemaVersion": 1,
                "lifecycle": "initialization-intent",
                "contractSha256": spec["maintenanceContractSha256"],
                "maintenanceContract": spec["maintenanceContract"],
                "imageId": spec["image"],
                "preparationImageId": plan["preparationImageId"],
                "operationId": None,
                "volumeGeneration": None,
            },
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        if not isinstance(state, dict) or not isinstance(state.get("persistence"), dict):
            raise DeploymentKitError("The reconciled initialization state is unavailable.")
        state["persistence"]["volumeGeneration"] = state["operationId"]
        _safe_state_write(spec, state)
        try:
            if plan["mode"] == "fresh":
                volume = _create_persistence_volume(docker, spec, names["appDataVolume"], state["operationId"])
            else:
                volume = existing
                if (
                    not isinstance(volume, dict)
                    or state["persistence"].get("lifecycle") != "fresh-owned"
                    or _persistence_volume_identity(spec, volume, state["operationId"])
                    != state["persistence"].get("volumeIdentity")
                ):
                    raise DeploymentKitError("The reconciled app-data volume changed; preserve the data.")
            volume_id = _volume_id(volume)
            state["resourceIds"]["appDataVolume"] = volume_id
            state["persistence"]["volumeId"] = volume_id
            state["persistence"]["volumeIdentity"] = _persistence_volume_identity(
                spec, volume, state["persistence"]["volumeGeneration"]
            )
            state["persistence"]["lifecycle"] = "initializing"
            state["persistence"]["operationId"] = state["operationId"]
            _journal(state, "app-data-volume-created")
            _safe_state_write(spec, state)
            if spec.get("enrollmentProfile"):
                if plan["mode"] == "fresh":
                    control = _create_persistence_volume(
                        docker, spec, names["controlVolume"], state["operationId"], control=True
                    )
                else:
                    control = existing_control
                    if (
                        not isinstance(control, dict)
                        or state["persistence"].get("lifecycle") != "initializing"
                        or _persistence_volume_identity(
                            spec, control, state["operationId"], control=True
                        ) != state["persistence"].get("volumes", {}).get("/auth-control")
                    ):
                        raise DeploymentKitError("The recovered control volume changed; preserve both volumes.")
                state["resourceIds"]["controlVolume"] = _volume_id(control)
                state["persistence"]["volumes"] = {
                    "/data": state["persistence"]["volumeIdentity"],
                    "/auth-control": _persistence_volume_identity(
                        spec, control, state["operationId"], control=True
                    ),
                }
                _safe_state_write(spec, state)
                _run_enrollment_job(docker, spec, state, "prepare")
                _run_enrollment_job(docker, spec, state, "firstInstallArgs")
                _pin_enrolled_image(docker, spec, spec["image"])
                state["persistence"]["lifecycle"] = "capture-prepared"
                _journal(state, "capture-prepared")
                _safe_state_write(spec, state)
                return {"state": "capture-prepared", "mutated": True, "planSha256": plan["planSha256"]}
            _prepare_fresh_maintenance_volume(plan)
            result = _run_maintenance_container(
                plan,
                read_only=False,
                arguments=spec["maintenanceContract"]["firstInstallArgs"],
            )
            state["persistence"]["lifecycle"] = "checking"
            state["persistence"]["containerId"] = result["containerId"]
            _journal(state, "initialization-completed")
            _safe_state_write(spec, state)
            compatibility = _run_maintenance_container(
                plan,
                read_only=True,
                arguments=spec["maintenanceContract"]["compatibilityArgs"],
                expected_persistence_state="checking",
            )
            state["persistence"]["lifecycle"] = "verified-current"
            state["persistence"]["verifiedAt"] = datetime.now(timezone.utc).isoformat()
            _journal(state, "initialization-verified")
            _safe_state_write(spec, state)
            return {
                "state": "initialized",
                "mutated": True,
                "planSha256": plan["planSha256"],
                "appImage": spec["image"],
                "appDataVolume": names["appDataVolume"],
                "volumeId": volume_id,
                "maintenanceContainerId": result["containerId"],
                "compatibilityContainerId": compatibility["containerId"],
            }
        except (DeploymentKitError, OSError, subprocess.SubprocessError) as error:
            current = _load_state(spec)
            if (
                not isinstance(current, dict)
                or current.get("operationId") != state["operationId"]
                or not isinstance(current.get("persistence"), dict)
            ):
                raise DeploymentKitError(
                    "Initialization state is unavailable or changed; preserve the app-data volume."
                ) from None
            current["lifecycle"] = "persistence-blocked"
            current["persistence"]["lifecycle"] = "blocked"
            current["persistence"]["blockError"] = "Sanitized initialization failure."
            _safe_state_write(spec, current)
            raise error


def _candidate_subnets(identity: str) -> dict[str, ipaddress.IPv4Network]:
    seed = int(hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8], 16)
    pools = (ipaddress.ip_network("10.240.0.0/12"), ipaddress.ip_network("172.16.0.0/12"))
    for pool in pools:
        count = 1 << (28 - pool.prefixlen)
        first = seed % count
        for offset in range(count):
            index = (first + offset) % count
            start = int(pool.network_address) + (index * 3 * 16)
            candidates = {
                "ingress": ipaddress.ip_network((start, 28)),
                "app": ipaddress.ip_network((start + 16, 28)),
                "egress": ipaddress.ip_network((start + 32, 28)),
            }
            if all(candidate.subnet_of(pool) for candidate in candidates.values()):
                return candidates
    raise DeploymentKitError("Unable to allocate deterministic local HTTPS Auth Docker networks.")


def _available_subnets(docker: str, identity: str) -> dict[str, str]:
    seed = int(hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8], 16)
    occupied = [*_existing_networks(docker), *_route_networks()]
    for pool in (ipaddress.ip_network("10.240.0.0/12"), ipaddress.ip_network("172.16.0.0/12")):
        if any(route.supernet_of(pool) for route in occupied):
            continue
        count = 1 << (28 - pool.prefixlen)
        first = seed % count
        for offset in range(count):
            index = (first + offset) % count
            start = int(pool.network_address) + (index * 3 * 16)
            candidates = {
                "ingress": ipaddress.ip_network((start, 28)),
                "app": ipaddress.ip_network((start + 16, 28)),
                "egress": ipaddress.ip_network((start + 32, 28)),
            }
            if not all(candidate.subnet_of(pool) for candidate in candidates.values()):
                continue
            if not any(candidate.overlaps(route) for candidate in candidates.values() for route in occupied):
                return {name: str(network) for name, network in candidates.items()}
    raise DeploymentKitError(
        "No non-overlapping private Docker subnets are available for local HTTPS Auth."
    )


def _bind_networks(spec: dict[str, Any], subnets: dict[str, str]) -> None:
    peer_ip = str(ipaddress.ip_network(subnets["app"]).network_address + 2)
    spec["networkSubnets"] = subnets
    spec["caddyPeerIp"] = peer_ip
    spec["environmentVariables"]["ProjectForge__Authentication__TrustedProxyIp"] = peer_ip
    unsigned = {key: value for key, value in spec.items() if key != "specSha256"}
    spec["specSha256"] = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _network_names(spec: dict[str, Any]) -> dict[str, str]:
    names = _resource_names(spec)
    return {
        "ingress": names["ingressNetwork"],
        "app": names["appNetwork"],
        "egress": names["egressNetwork"],
    }


def _route_networks() -> list[ipaddress.IPv4Network]:
    executable = shutil.which("ip")
    if not executable:
        raise DeploymentKitError("Cannot verify Docker subnet conflicts: the iproute2 'ip' command is unavailable.")
    completed = subprocess.run(
        [executable, "-j", "route", "show"],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError("Cannot inspect workstation network routes" + (f": {detail}" if detail else "."))
    try:
        routes = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise DeploymentKitError("Workstation returned malformed IP route evidence.") from error
    result: list[ipaddress.IPv4Network] = []
    for route in routes:
        destination = route.get("dst") if isinstance(route, dict) else None
        if not destination or destination == "default":
            continue
        try:
            network = ipaddress.ip_network(destination, strict=False)
        except ValueError:
            continue
        if isinstance(network, ipaddress.IPv4Network):
            result.append(network)
    return result


def _existing_networks(docker: str) -> list[ipaddress.IPv4Network]:
    listed = _run(docker, ["network", "ls", "--format", "{{.Name}}"])
    names = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    networks: list[tuple[str, dict[str, Any] | None]] = []
    for index in range(0, len(names), 64):
        chunk = names[index:index + 64]
        if len(chunk) <= 4:
            networks.extend((name, _inspect(docker, "network", name)) for name in chunk)
            continue
        completed = _run(docker, ["network", "inspect", "--", *chunk], check=False)
        if completed.returncode != 0:
            networks.extend((name, _inspect(docker, "network", name)) for name in chunk)
            continue
        try:
            records = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("Docker returned malformed network inspection evidence.") from error
        if (
            not isinstance(records, list) or len(records) != len(chunk)
            or any(not isinstance(item, dict) for item in records)
        ):
            raise DeploymentKitError("Docker returned unexpected network inspection evidence.")
        networks.extend(zip(chunk, records, strict=True))
    result: list[ipaddress.IPv4Network] = []
    for name, network in networks:
        if network is None:
            continue
        ipam = network.get("IPAM", {}).get("Config", [])
        if ipam is None:
            continue
        if not isinstance(ipam, list):
            raise DeploymentKitError(f"Docker returned malformed IPAM evidence for network {name}.")
        for config in ipam:
            if not isinstance(config, dict) or not config.get("Subnet"):
                continue
            try:
                subnet = ipaddress.ip_network(config["Subnet"], strict=False)
            except ValueError as error:
                raise DeploymentKitError(f"Docker returned invalid subnet evidence for network {name}.") from error
            if isinstance(subnet, ipaddress.IPv4Network):
                result.append(subnet)
    return result


def _assert_subnets_available(
    docker: str, spec: dict[str, Any], subnets: dict[str, str]
) -> None:
    candidates = [ipaddress.ip_network(value) for value in subnets.values()]
    existing = [*_existing_networks(docker), *_route_networks()]
    if any(candidate.overlaps(item) for candidate in candidates for item in existing):
        raise DeploymentKitError(
            "The reviewed local HTTPS Auth Docker subnets overlap an existing Docker network or workstation route; "
            "no alternate origin or network was selected."
        )


def _resource_snapshot(
    docker: str, spec: dict[str, Any], *, maintenance: bool = False
) -> dict[str, Any]:
    names = _resource_names(spec)
    def inspect(kind: str, name: str) -> dict[str, Any] | None:
        if maintenance:
            return _inspect(docker, kind, name, maintenance=True)
        return _inspect(docker, kind, name)
    return {
        "containers": {
            key: inspect("container", names[key])
            for key in ("appContainer", "caddyContainer")
        },
        "networks": {
            key: inspect("network", names[key])
            for key in ("appNetwork", "egressNetwork", "ingressNetwork")
        },
        "volumes": {
            key: inspect("volume", names[key])
            for key in ("appDataVolume", "caddyDataVolume", "caddyConfigVolume")
        },
    }


def _snapshot_hash(snapshot: dict[str, Any]) -> str:
    normalized = {
        kind: {
            name: (
                None
                if resource is None
                else {
                    "Id": resource.get("Id"),
                    "Name": resource.get("Name"),
                    "CreatedAt": resource.get("CreatedAt"),
                    "Labels": resource.get("Config", {}).get("Labels")
                    if kind == "containers"
                    else resource.get("Labels"),
                }
            )
            for name, resource in sorted(resources.items())
        }
        for kind, resources in sorted(snapshot.items())
    }
    return hashlib.sha256(
        json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _state_snapshot_hash(state: dict[str, Any] | None) -> str:
    return hashlib.sha256(
        json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _runtime_plan_digest(plan: dict[str, Any]) -> str:
    projection = {key: value for key, value in plan.items() if key not in {"spec", "planSha256"}}
    return hashlib.sha256(
        json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _port_443_available() -> None:
    executable = shutil.which("ss")
    if not executable:
        raise DeploymentKitError("Local HTTPS Auth requires 'ss' to inspect loopback port availability.")
    listeners = subprocess.run(
        [executable, "-H", "-ltn", f"sport = :{LOCAL_HTTPS_AUTH_PORT}"],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if listeners.returncode != 0:
        detail = (listeners.stderr or listeners.stdout).strip()
        raise DeploymentKitError(
            "Unable to inspect local loopback port 443"
            + (f": {detail}" if detail else f" (exit {listeners.returncode}).")
        )
    if listeners.stdout.strip():
        raise DeploymentKitError(
            "A WSL listener already owns port 443; local HTTPS Auth requires the exact localhost:443 origin."
        )
    windows = _powershell(
        "if (Get-NetTCPConnection -State Listen -LocalPort 443 -ErrorAction SilentlyContinue) "
        "{ 'IN_USE' } else { 'FREE' }"
    )
    if windows != "FREE":
        raise DeploymentKitError(
            "Windows already has a listener on port 443; local HTTPS Auth requires the exact localhost:443 origin."
        )


def _require_supported_host() -> None:
    try:
        kernel = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
        os_release = Path("/etc/os-release").read_text(encoding="utf-8").lower()
    except OSError as error:
        raise DeploymentKitError("Local HTTPS Auth currently supports WSL2 Ubuntu only.") from error
    if "microsoft" not in kernel or "wsl2" not in kernel or 'id=ubuntu' not in os_release:
        raise DeploymentKitError("Local HTTPS Auth currently supports WSL2 Ubuntu only.")


def _resource_conflicts(
    snapshot: dict[str, Any], *, allow_data_volume: bool, spec: dict[str, Any], allow_partial: bool = False
) -> None:
    if not allow_partial:
        for kind in ("containers", "networks"):
            existing = [(name, item) for name, item in snapshot[kind].items() if item is not None]
            if existing:
                names = ", ".join(name for name, _ in existing)
                raise DeploymentKitError(
                    f"Local HTTPS Auth resources already exist without a clean active state ({names}); "
                    "inspect local HTTPS Auth status and do not replace them automatically."
                )
    for key, purpose in (
        ("caddyDataVolume", "CA data"),
        ("caddyConfigVolume", "Caddy configuration"),
    ):
        volume = snapshot["volumes"][key]
        if volume is None:
            continue
        if not allow_partial:
            raise DeploymentKitError(
                f"The app-scoped Caddy {purpose} volume already exists without an active state; "
                "inspect local HTTPS Auth status and do not replace it automatically."
            )
    data_volume = snapshot["volumes"]["appDataVolume"]
    if data_volume is not None:
        labels = data_volume.get("Labels")
        if not allow_data_volume or not _labels_match(labels, _owner_labels(spec, "app-data")):
            raise DeploymentKitError(
                "The local HTTPS Auth data volume exists but is not an explicitly retained, owned volume."
            )
        state = _load_state(spec)
        if state and _volume_id(data_volume) != state.get("resourceIds", {}).get("appDataVolume"):
            raise DeploymentKitError(
                "The retained local HTTPS Auth data volume identity changed; refusing to reuse or replace it."
            )
    elif allow_data_volume:
        raise DeploymentKitError(
            "The retained local HTTPS Auth data volume is missing; refusing to create an empty replacement."
        )


def plan_local_https_auth(spec: dict[str, Any]) -> dict[str, Any]:
    _require_supported_host()
    if spec.get("requirePersistenceInitialization"):
        _require_default_docker_connection()
    docker = _docker()
    if spec.get("dockerContext") != "default":
        raise DeploymentKitError("The local HTTPS Auth plan is bound to an unsupported Docker context.")
    if spec.get("dockerEngineId") and _docker_engine_identity(docker) != spec["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after planning; create a fresh plan.")
    spec["workspaceIdentity"] = _workspace_identity()
    spec["dockerContext"] = "default"
    spec["dockerEngineId"] = _docker_engine_identity(docker)
    state = _load_state(spec)
    replacing_capture = False
    if spec.get("enrollmentProfile"):
        if not state or state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION:
            raise DeploymentKitError("Protected Auth requires its exact enrollment journal.")
        expected = _enrollment_environment(state)
        for key, value in expected.items():
            if spec["environmentVariables"].get(key, value) != value:
                raise DeploymentKitError("Protected Auth runtime settings differ from the enrollment journal.")
        spec["environmentVariables"].update(expected)
        contract = state["persistence"]["maintenanceContract"]
        spec["enrollmentEntryPoint"] = contract["entrypoint"]
        spec["enrollmentArgs"] = _enrollment_runtime_args(contract, spec["enrollmentPhase"])
        replacing_capture = state.get("lifecycle") == "enrollment-complete"
    elif state and state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
        raise DeploymentKitError("Protected enrollment does not permit legacy runtime admission.")
    if spec.get("requirePersistenceInitialization") and isinstance(state, dict):
        _bind_persistence_database_path(spec, state)
    allow_resume = False
    custody_fingerprint = None
    if state and state.get("lifecycle") in {"partial", "blocked"}:
        raise DeploymentKitError(
            "A partial or blocked lifecycle exists; run `local https recover` under its lifecycle lock before planning."
        )
    if state and state.get("lifecycle") == "active":
        _bind_networks(spec, state["appNetworkSubnets"])
        if state.get("specSha256") != spec["specSha256"]:
            raise DeploymentKitError("The active local HTTPS Auth specification changed; refusing resume.")
        status = local_https_auth_status(spec)
        if status["state"] in {"ready", "capture-ready"} and state.get("specSha256") == spec["specSha256"]:
            raise DeploymentKitError("The exact local HTTPS Auth runtime is already ready.")
        allowed_resume_drift = {"caddy-container-not-running", "app-container-not-running"}
        if not set(status.get("drift", [])).issubset(allowed_resume_drift):
            raise DeploymentKitError(
                "An active local HTTPS Auth runtime has drift or a changed specification; "
                "review status and use the exact scoped recovery action."
            )
        allow_resume = True
    if state and state.get("lifecycle") == _CUSTODY_STOPPED:
        if not spec.get("enrollmentProfile") or spec.get("enrollmentPhase") != "serve":
            raise DeploymentKitError("Stopped custody can resume only the exact enrolled serving profile.")
        _bind_networks(spec, state["appNetworkSubnets"])
        if spec["specSha256"] != state["specSha256"]:
            raise DeploymentKitError("The stopped enrolled runtime specification changed.")
        _, custody_fingerprint, _ = _verify_enrolled_custody(docker, spec, state, running=False)
        allow_resume = True
    if state and state.get("lifecycle") not in {"removed", "partial-clean", "persistence-only"} and not (
        allow_resume or replacing_capture
    ):
        raise DeploymentKitError(
            "A partial local HTTPS Auth setup exists; inspect status and reconcile it before creating a new plan."
        )
    if allow_resume or replacing_capture:
        subnets = state["appNetworkSubnets"]
        _bind_networks(spec, subnets)
        if replacing_capture and _enrollment_runtime_scope(spec) != state.get("enrollmentRuntimeScope"):
            raise DeploymentKitError("Normal serving must retain the reviewed capture runtime settings.")
    else:
        identity = f"{spec['ownerRepo']}|{spec['appSlug']}|{spec['environment']}"
        subnets = _available_subnets(docker, identity)
        _bind_networks(spec, subnets)
        _port_443_available()
        _assert_subnets_available(docker, spec, subnets)
    snapshot = _resource_snapshot(docker, spec)
    _validate_verified_persistence_handoff(spec, state, snapshot)
    if spec.get("enrollmentProfile"):
        volumes = _enrollment_volumes(docker, spec, state)
        current = snapshot["containers"]["appContainer"]
        attached = {} if current is None else {
            state["resourceIds"]["appContainer"]: _enrollment_access(state["enrollmentPhase"])
        }
        _assert_enrollment_attachments(docker, volumes, attached)
    _resource_conflicts(
        snapshot,
        allow_data_volume=bool(
            state and (
                state.get("lifecycle") == "removed"
                or state.get("lifecycle") == "persistence-only"
                or state.get("resourceIds", {}).get("appDataVolume")
            )
        ),
        spec=spec,
        allow_partial=bool(
            allow_resume or replacing_capture
            or (state and state.get("lifecycle") in {"partial", "blocked"})
        ),
    )
    material_snapshot = snapshot_material(spec)
    plan = {
        "schemaVersion": LOCAL_HTTPS_AUTH_SCHEMA_VERSION,
        "action": "deploy-local-https-auth",
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "appContainerName": _resource_names(spec)["appContainer"],
        "caddyContainerName": _resource_names(spec)["caddyContainer"],
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        "hostAddress": "127.0.0.1",
        "hostPort": LOCAL_HTTPS_AUTH_PORT,
        "caddyImage": CADDY_IMAGE,
        "appImage": spec["image"],
        "appNetworkSubnets": subnets,
        "caddyPeerIp": spec["caddyPeerIp"],
        "appRuntimePort": spec["runtimePort"],
        "healthPath": spec["healthPath"],
        "environmentVariableNames": sorted(spec["environmentVariables"]),
        "specSha256": spec["specSha256"],
        "inventorySnapshot": _snapshot_hash(snapshot),
        "materialSnapshot": material_snapshot,
        "spec": spec,
    }
    if spec.get("requirePersistenceInitialization"):
        plan["stateSnapshot"] = _state_snapshot_hash(state)
        if custody_fingerprint is not None:
            plan["custodyFingerprint"] = custody_fingerprint
        plan["planSha256"] = _runtime_plan_digest(plan)
    return plan


def _enrollment_access(phase: str) -> dict[str, bool]:
    return {"/data": True, "/auth-control": phase == "capture"}


def _enrollment_runtime_args(contract: dict[str, Any], phase: str) -> list[str]:
    return contract["captureArgs" if phase == "capture" else "serveArgs"]


def _enrollment_runtime_scope(spec: dict[str, Any]) -> str:
    return _state_snapshot_hash({
        key: value for key, value in spec.items()
        if key not in {"specSha256", "enrollmentPhase", "enrollmentArgs", "healthPath"}
    })


def _create_enrollment_app(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    names = _resource_names(spec)
    volumes = _enrollment_volumes(docker, spec, state)
    _assert_enrollment_attachments(docker, volumes, {})
    access = _enrollment_access(spec["enrollmentPhase"])
    _journal(state, "app-container-create-intent")
    _safe_state_write(spec, state)
    cid = _maintenance_run(docker, [
        "create", "--pull", "never", "--name", names["appContainer"], "--restart", "no",
        "--user", _AUTH_UID_GID, "--network", names["egressNetwork"],
        *_enrollment_mount_args(volumes, access),
        *(arg for mount in spec.get("readOnlyMounts", []) for arg in (
            "--mount", f"type=bind,source={mount['source']},target={mount['target']},readonly",
        )),
        *_docker_labels({
            **_owner_labels(spec, "auth-app"),
            f"{_AUTH_LABEL_PREFIX}.spec-sha256": spec["specSha256"],
            f"{_AUTH_LABEL_PREFIX}.operation-id": state["operationId"],
        }),
        *_auth_environment(spec),
        "--entrypoint", spec["enrollmentEntryPoint"], spec["image"], *spec["enrollmentArgs"],
    ]).stdout.strip()
    if not _MAINTENANCE_CONTAINER_ID.fullmatch(cid):
        raise DeploymentKitError("Protected Auth runtime identity could not be recorded.")
    state["resourceIds"]["appContainer"] = cid
    _safe_state_write(spec, state)
    app = _enrollment_app(docker, spec, state)
    state["dockerReadOnlyMountSources"] = _validate_initialized_runtime_container(spec, cid, app)
    _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state), {cid: access})
    _maintenance_run(docker, ["network", "connect", state["resourceIds"]["appNetwork"], cid])
    _verify_caddy_peer(docker, spec, state)
    return _enrollment_app(docker, spec, state)


def _start_enrollment_app(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    app = _create_enrollment_app(docker, spec, state)
    cid = app["Id"]
    _journal(state, "app-container-start-intent")
    _safe_state_write(spec, state)
    _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state),
                                   {cid: _enrollment_access(spec["enrollmentPhase"])})
    _maintenance_run(docker, ["start", cid])
    return _enrollment_app(docker, spec, state)


def _replace_stopped_enrollment_app(
    docker: str, spec: dict[str, Any], state: dict[str, Any], successor: dict[str, Any],
    record: dict[str, Any], *, backup: dict[str, str] | None = None,
) -> str:
    cid, _, _ = _verify_enrolled_custody(docker, spec, state, running=False, backup=backup)
    record.update({
        "phase": "container-replacement-intent", "priorContainerId": cid,
        "priorImage": state["appImage"], "successorImage": successor["image"],
    })
    _safe_state_write(spec, state)
    _maintenance_run(docker, ["rm", cid])
    if _maintenance_inspect(docker, "container", cid) is not None:
        raise DeploymentKitError("Exact prior stopped container removal could not be verified.")
    state["resourceIds"].pop("appContainer")
    state["appImage"] = successor["image"]
    state["specSha256"] = successor["specSha256"]
    state["persistence"]["imageId"] = successor["image"]
    state["enrollmentRuntimeScope"] = _enrollment_runtime_scope(successor)
    state.pop("custodyFingerprint", None)
    state.pop("custodyStoppedWindow", None)
    state["custodyCreated"] = True
    record["phase"] = "successor-create-intent"
    _safe_state_write(spec, state)
    app = _create_enrollment_app(docker, successor, state)
    if app["State"].get("Status") != "created" or app["State"].get("Running") is not False:
        raise DeploymentKitError("The successor was not admitted without execution.")
    cid = app["Id"]
    state["custodyStoppedWindow"] = [app["State"].get("StartedAt"), app["State"].get("FinishedAt")]
    record["successorContainerId"] = cid
    _safe_state_write(spec, state)
    return cid



def _enrollment_app(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    cid = state.get("resourceIds", {}).get("appContainer")
    app = _maintenance_inspect(docker, "container", cid) if isinstance(cid, str) else None
    contract = state["persistence"]["maintenanceContract"]
    args = _enrollment_runtime_args(contract, state["enrollmentPhase"])
    if (
        not app or not _MAINTENANCE_CONTAINER_ID.fullmatch(cid) or app.get("Id") != cid
        or app.get("Name") != "/" + _resource_names(spec)["appContainer"]
        or app.get("Image") != state["persistence"]["imageId"]
        or app.get("Config", {}).get("Entrypoint") != [contract["entrypoint"]]
        or app.get("Config", {}).get("Cmd") != args
        or app.get("Config", {}).get("User") != _AUTH_UID_GID
        or not set(f"{key}={value}" for key, value in _enrollment_environment(state).items()).issubset(
            app.get("Config", {}).get("Env") or ()
        )
        or not _labels_match(app.get("Config", {}).get("Labels"), {
            **_owner_labels(spec, "auth-app"), f"{_AUTH_LABEL_PREFIX}.spec-sha256": state["specSha256"]
        })
        or app.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no"
        or type(app.get("State", {}).get("Running")) is not bool
    ):
        raise DeploymentKitError("Exact protected Auth runtime could not be verified.")
    return app


def _enrollment_state(docker: str, spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = {**spec, "enrollmentProfile": True, "workspaceIdentity": _workspace_identity()}
    state = _load_state(spec)
    if not state or state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION:
        raise DeploymentKitError("Exact protected enrollment journal is required.")
    _enrollment_volumes(docker, spec, state)
    return spec, state


_CUSTODY_STOPPED = "enrolled-stopped"
_CUSTODY_INTENTS = {"enrolled-stop-intent", "enrolled-maintenance-intent", "enrolled-resume-intent"}
_CUSTODY_OPERATIONS = {"household-bootstrap": "local-household-bootstrap", "policy-backup": "local-backup"}


def _custody_runtime_spec(spec: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    return {
        **spec, "enrollmentPhase": "serve", "image": state["appImage"],
        "runtimePort": state["runtimePort"], "healthPath": state["healthPath"],
        "caddyPeerIp": state["caddyPeerIp"],
    }


def _custody_backup_volume(docker: str, spec: dict[str, Any], name: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}", name):
        raise DeploymentKitError("Supply an exact pre-provisioned local backup volume name.")
    volume = _maintenance_inspect(docker, "volume", name)
    if (
        not volume or volume.get("Name") != name or volume.get("Driver") != "local"
        or volume.get("Scope") != "local" or volume.get("Options") not in (None, {})
        or not isinstance(volume.get("CreatedAt"), str) or not volume["CreatedAt"]
        or volume.get("Labels") != {
            **_owner_labels(spec, "auth-backup"),
            f"{_AUTH_LABEL_PREFIX}.workspace": spec["workspaceIdentity"],
        }
    ):
        raise DeploymentKitError("Backup output must be a distinct, owned, pre-provisioned local volume.")
    mountpoint = volume.get("Mountpoint")
    if not isinstance(mountpoint, str):
        raise DeploymentKitError("The backup output volume mountpoint could not be verified.")
    return {"name": name, "mountpoint": mountpoint, "identity": _state_snapshot_hash(volume)}


def _verify_enrolled_custody(
    docker: str, spec: dict[str, Any], state: dict[str, Any], *,
    running: bool, attachments: dict[str, dict[str, bool]] | None = None,
    backup: dict[str, str] | None = None, containment: bool = False, inspect_only: bool = False,
) -> tuple[str, str, list[str]]:
    if state.get("enrollmentPhase") != "serve":
        raise DeploymentKitError("Stopped custody requires the enrolled serving profile.")
    app = _enrollment_app(docker, spec, state)
    observed = app["State"]
    expected_status = ("running" if running else "created" if state.get("custodyCreated") is True else "exited")
    expected_statuses = {expected_status}
    if containment and not running and state.get("custodyCreated") is True:
        # Stop-only containment may have stopped an interrupted explicit
        # successor resume. It never grants readiness or a second attempt.
        expected_statuses.add("exited")
    if (
        observed["Running"] is not running or observed.get("Status") not in expected_statuses
        or (not running and not containment and (
            observed.get("ExitCode") != 0 or observed.get("OOMKilled") is not False or observed.get("Error") != ""
        ))
    ):
        raise DeploymentKitError("The exact enrolled app is not in the required running or cleanly stopped state.")
    process_window = [observed.get("StartedAt"), observed.get("FinishedAt")]
    if not all(isinstance(value, str) and value for value in process_window):
        raise DeploymentKitError("Exact enrolled app process timestamps are unavailable.")
    recorded_window = state.get("custodyStoppedWindow")
    if not running and not containment and (
        (recorded_window is not None and recorded_window != process_window)
        or (recorded_window is None and state.get("lifecycle") != "enrolled-stop-intent")
    ):
        raise DeploymentKitError("The enrolled app ran outside its recorded stopped custody.")
    volumes = _enrollment_volumes(docker, spec, state)
    if backup is not None:
        if backup != _custody_backup_volume(docker, spec, backup["name"]):
            raise DeploymentKitError("The reviewed backup output volume changed.")
        volumes["/auth-backup"] = backup
    allowed = {app["Id"]: _enrollment_access("serve")}
    # Inspect the serving configuration without treating the journal's hold as drift.
    live = {**state, "lifecycle": "active", "persistence": {
        **state["persistence"], "lifecycle": "enrolled-ready", "job": None,
    }}
    runtime = _custody_runtime_spec(spec, state)
    snapshot = _resource_snapshot(docker, runtime, maintenance=True)
    caddy = snapshot["containers"]["caddyContainer"]
    caddy_volumes = {}
    for key in ("caddyDataVolume", "caddyConfigVolume"):
        volume = snapshot["volumes"][key]
        name = _resource_names(runtime)[key]
        if (
            not caddy or not volume or volume.get("Name") != name or volume.get("Driver") != "local"
            or volume.get("Scope") != "local" or volume.get("Options") not in (None, {})
            or not isinstance(volume.get("Mountpoint"), str) or not isinstance(caddy.get("Id"), str)
        ):
            raise DeploymentKitError("Exact local Caddy storage identity is required.")
        caddy_volumes[name] = (caddy["Id"], volume["Mountpoint"])
    drift, _ = _inspect_status(
        runtime, live, enrollment_attachments=(volumes, attachments or allowed, caddy_volumes),
        probe_caddy_content=not containment and not inspect_only,
    )
    required_drift = set() if running else {"app-container-not-running"}
    allowed_drift = required_drift | ({"caddy-container-not-running"} if containment else set())
    if not required_drift <= set(drift) <= allowed_drift:
        raise DeploymentKitError(f"Enrolled runtime custody drift: {', '.join(drift) or 'unexpected app state'}.")
    if not containment and not inspect_only:
        ca = _maintenance_run(docker, ["exec", caddy["Id"], "cat", "/data/caddy/pki/authorities/local/root.crt"])
        if _certificate_identity(ca.stdout) != (state["caThumbprint"], state["caSha256"]):
            raise DeploymentKitError("The exact Caddy container's public CA root changed.")
    image = _maintenance_inspect(docker, "image", app["Image"])
    if not image or image.get("Id") != app["Image"]:
        raise DeploymentKitError("The exact enrolled application image is unavailable.")
    legacy_mounts = {}
    for name, item in snapshot["containers"].items():
        mounts = item.get("Mounts")
        if not isinstance(mounts, list) or any(not isinstance(mount, dict) for mount in mounts):
            raise DeploymentKitError("Exact enrolled container mount inventory is unavailable.")
        legacy_mounts[name] = list(mounts)
        item["Mounts"] = sorted(
            mounts,
            key=lambda mount: (
                str(mount.get("Destination") or ""),
                str(mount.get("Source") or ""),
            ),
        )
    inventory = {
        "runtime": _snapshot_hash(snapshot),
        "containers": {key: {
            field: item[field] for field in ("Image", "Config", "HostConfig", "Mounts")
        } for key, item in snapshot["containers"].items()},
        "storage": {key: value for key, value in volumes.items() if key != "/auth-backup"},
        "caddyStorage": caddy_volumes,
        "ca": state["caSha256"],
    }
    fingerprint = _state_snapshot_hash(inventory)
    recorded = state.get("custodyFingerprint", fingerprint)
    if recorded != fingerprint:
        alternate = None
        # Docker can report an explicitly disabled OOM-kill setting as null
        # after a migration-created successor first starts. Reconstruct only
        # the recorded value, never normalize the observed inventory.
        successor = inventory["containers"]["appContainer"]
        host_config = successor["HostConfig"]
        if (
            state.get("lifecycle") == "enrolled-resume-intent"
            and state.get("custodyCreated") is True
            and (running or (containment and observed.get("Status") == "exited"))
            and snapshot["containers"]["appContainer"]["Id"] == app["Id"]
            and "OomKillDisable" in host_config
            and host_config["OomKillDisable"] is None
        ):
            alternate = {
                **inventory, "containers": {
                    **inventory["containers"], "appContainer": {
                        **successor, "HostConfig": {**host_config, "OomKillDisable": False},
                    },
                },
            }
            fingerprint = _state_snapshot_hash(alternate)
        if recorded != fingerprint:
            mount_keys = tuple(legacy_mounts)
            legacy_match = False
            for candidate in (inventory, alternate):
                if candidate is None:
                    continue
                legacy_inventory = {
                    **candidate,
                    "containers": {
                        key: {**container, "Mounts": legacy_mounts[key]}
                        for key, container in candidate["containers"].items()
                    },
                }
                if recorded == _state_snapshot_hash(legacy_inventory):
                    fingerprint = _state_snapshot_hash(candidate)
                    legacy_match = True
                    break
            if not legacy_match:
                legacy_order_count = 1
                for key in mount_keys:
                    legacy_order_count *= factorial(len(legacy_mounts[key]))
                    if legacy_order_count > _MAX_LEGACY_CUSTODY_MOUNT_ORDERINGS:
                        raise DeploymentKitError(
                            "The recorded stopped custody mount order is too ambiguous to verify safely."
                        )
                mount_orderings = tuple(
                    tuple(permutations(legacy_mounts[key])) for key in mount_keys
                )
                for candidate in (inventory, alternate):
                    if candidate is None:
                        continue
                    for mount_order in product(*mount_orderings):
                        selected_mounts = dict(zip(mount_keys, mount_order))
                        legacy_inventory = {
                            **candidate,
                            "containers": {
                                key: {**container, "Mounts": list(selected_mounts[key])}
                                for key, container in candidate["containers"].items()
                            },
                        }
                        if recorded == _state_snapshot_hash(legacy_inventory):
                            fingerprint = _state_snapshot_hash(candidate)
                            legacy_match = True
                            break
                    if legacy_match:
                        break
            if recorded != fingerprint and not legacy_match:
                raise DeploymentKitError("The recorded stopped custody inventory changed.")
    return app["Id"], fingerprint, process_window


def _custody_state_write(
    spec: dict[str, Any], state: dict[str, Any], lifecycle: str, *, fingerprint: str | None = None,
) -> None:
    state["lifecycle"] = lifecycle
    state["persistence"]["lifecycle"] = "enrolled-ready" if lifecycle == "active" else lifecycle
    if fingerprint is not None:
        state["custodyFingerprint"] = fingerprint
    if lifecycle == "active":
        state.pop("custodyFingerprint", None)
        state.pop("custodyStoppedWindow", None)
        state.pop("custodyCreated", None)
    _journal(state, lifecycle)
    _safe_state_write(spec, state)


def _load_custody(
    identity: dict[str, Any], lifecycle: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    _require_supported_host()
    _require_default_docker_connection()
    docker = _docker(maintenance=True)
    spec, state = _enrollment_state(docker, identity)
    expected = "enrolled-ready" if lifecycle == "active" else lifecycle
    if (
        state.get("lifecycle") != lifecycle or state.get("enrollmentPhase") != "serve"
        or state["persistence"].get("lifecycle") != expected or state["persistence"].get("job") is not None
        or (lifecycle == _CUSTODY_STOPPED and not (state.get("custodyFingerprint") and state.get("custodyStoppedWindow")))
    ):
        raise DeploymentKitError(f"Exact {lifecycle} enrolled custody is required; reconcile pending work explicitly.")
    return docker, spec, state


def _custody_plan(
    identity: dict[str, Any], *, capability_path: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    maintenance = capability_path is not None
    docker, spec, state = _load_custody(identity, _CUSTODY_STOPPED if maintenance else "active")
    capability, backup = None, None
    if maintenance:
        assert capability_path is not None
        capability = _safe_contract_file(capability_path)
        operation, args = capability.get("operation"), capability.get("args")
        backup_name = capability.get("backupVolume")
        persistence = state["persistence"]
        contract = persistence["maintenanceContract"]
        if operation == schema_migration.OPERATION:
            schema_migration.successor_spec(capability, state)
            if snapshot_material(capability["runtimeSpec"]) != state.get("materialSnapshot"):
                raise DeploymentKitError("The reviewed runtime material changed before schema migration.")
            schema_migration.validate_image(docker, capability, state)
        else:
            fields = {"contractVersion", "enrollmentContractSha256", "image", "operation", "args", "entrypoint"}
            if operation == "policy-backup":
                fields.add("backupVolume")
            if (
                set(capability) != fields or type(capability.get("contractVersion")) is not int
                or capability["contractVersion"] != 1
                or capability.get("enrollmentContractSha256") != persistence.get("contractSha256")
                or persistence.get("contractSha256") != _state_snapshot_hash(contract)
                or capability.get("image") != persistence["imageId"]
                or capability.get("entrypoint") != contract["entrypoint"]
                or not isinstance(operation, str) or operation not in _CUSTODY_OPERATIONS
                or args != [*contract["serveArgs"][:-1], _CUSTODY_OPERATIONS[operation]]
                or any(args[:len(contract[key])] == contract[key] for key in (
                    "firstInstallArgs", "compatibilityArgs", "captureArgs", "confirmArgs", "serveArgs"
                ))
                or (operation == "policy-backup" and not isinstance(backup_name, str))
            ):
                raise DeploymentKitError("Expected an exact reviewed enrolled capability for the recorded image and contract.")
        if backup_name is not None:
            backup = _custody_backup_volume(docker, spec, backup_name)
    cid, fingerprint, process_window = _verify_enrolled_custody(
        docker, spec, state, running=not maintenance, backup=backup,
    )
    plan = {
        "action": "maintain-enrolled-auth" if maintenance else "stop-enrolled-auth", "identity": identity,
        "appContainerId": cid, "image": state["appImage"], "inventorySnapshot": fingerprint,
        "stateSnapshot": _state_snapshot_hash(state), "mutated": False,
        "enrollmentContractSha256": state["persistence"]["contractSha256"],
        "processWindow": process_window,
    }
    if capability is not None:
        plan.update({"capability": capability, "backup": backup})
    plan["planSha256"] = _runtime_plan_digest(plan)
    return plan, spec, state, docker


def plan_local_https_auth_custody(
    identity: dict[str, Any], *, capability_path: str | None = None,
) -> dict[str, Any]:
    return _custody_plan(identity, capability_path=capability_path)[0]


def apply_local_https_auth_custody(
    plan: dict[str, Any], *, capability_path: str | None = None,
) -> dict[str, Any]:
    with _lifecycle_lock(plan["identity"]):
        current, spec, state, docker = _custody_plan(plan["identity"], capability_path=capability_path)
        if plan != current:
            raise DeploymentKitError("The reviewed enrolled custody plan changed.")
        if capability_path is not None and plan["capability"]["operation"] == schema_migration.OPERATION:
            return schema_migration.apply_under_lock(docker, spec, state, plan)
        if capability_path is None:
            return _stop_enrolled_under_lock(docker, spec, state, plan)
        cid = plan["appContainerId"]
        if plan["capability"]["operation"] == "household-bootstrap" and (
            not sys.stdin.isatty() or not sys.stdout.isatty()
        ):
            raise DeploymentKitError("Household bootstrap requires an interactive operator terminal.")
        _custody_state_write(spec, state, "enrolled-maintenance-intent")
        _run_enrollment_job(
            docker, spec, state, plan["capability"]["operation"], allowed={cid: _enrollment_access("serve")},
            capability=plan["capability"], backup=plan["backup"],
        )
        return _finish_enrolled_stop(docker, spec, state, plan)


def _stop_enrolled_under_lock(docker: str, spec: dict, state: dict, plan: dict) -> dict:
    _custody_state_write(spec, state, "enrolled-stop-intent", fingerprint=plan["inventorySnapshot"])
    _maintenance_run(docker, ["stop", plan["appContainerId"]], timeout_seconds=30)
    return _finish_enrolled_stop(docker, spec, state, plan)


def _finish_enrolled_stop(docker: str, spec: dict, state: dict, plan: dict) -> dict:
    cid, _, stopped_window = _verify_enrolled_custody(docker, spec, state, running=False, backup=plan.get("backup"))
    if cid != plan["appContainerId"] or stopped_window[0] != plan["processWindow"][0]:
        raise DeploymentKitError("The app process changed during the reviewed custody action.")
    state["custodyStoppedWindow"] = stopped_window
    _custody_state_write(spec, state, _CUSTODY_STOPPED)
    return {"state": _CUSTODY_STOPPED, "mutated": True, "appContainerId": cid}


def plan_local_https_auth_enrollment(identity: dict[str, Any], capture_id: str) -> dict[str, Any]:
    _require_supported_host()
    _require_default_docker_connection()
    if not re.fullmatch(r"[0-9a-f]{32}", capture_id) or capture_id == "0" * 32:
        raise DeploymentKitError("Supply the exact opaque capture ID from the Project operator interaction.")
    docker = _docker(maintenance=True)
    spec, state = _enrollment_state(docker, identity)
    if (
        state.get("lifecycle") != "active" or state.get("enrollmentPhase") != "capture"
        or state["persistence"].get("lifecycle") != "capture-ready"
        or state["persistence"].get("job") is not None
    ):
        raise DeploymentKitError("An admitted capture runtime is required; never retry unfinished enrollment.")
    app = _enrollment_app(docker, spec, state)
    if not app["State"]["Running"]:
        raise DeploymentKitError("The exact capture runtime is not running.")
    capture_spec = {**spec, "enrollmentPhase": "capture", "image": state["appImage"], "runtimePort": state["runtimePort"],
                    "healthPath": "/health", "caddyPeerIp": state["caddyPeerIp"]}
    drift, _ = _inspect_status(capture_spec, state)
    if drift or _https_status(capture_spec) != 200:
        raise DeploymentKitError("Exact capture Caddy route or runtime has drifted.")
    _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state),
                                   {app["Id"]: _enrollment_access("capture")})
    plan = {"action": "enroll-local-https-auth", "identity": identity, "captureId": capture_id,
            "captureContainerId": app["Id"], "image": app["Image"],
            "stateSnapshot": _state_snapshot_hash(state), "mutated": False}
    plan["planSha256"] = _runtime_plan_digest(plan)
    return plan


def apply_local_https_auth_enrollment(plan: dict[str, Any]) -> dict[str, Any]:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise DeploymentKitError("Protected enrollment requires an interactive operator terminal.")
    identity = plan["identity"]
    with _lifecycle_lock(identity):
        if plan != plan_local_https_auth_enrollment(identity, plan["captureId"]):
            raise DeploymentKitError("The protected enrollment plan changed under the lifecycle lock.")
        docker = _docker(maintenance=True)
        spec, state = _enrollment_state(docker, identity)
        state["lifecycle"] = "enrolling"
        state["persistence"]["lifecycle"] = "enrolling"
        _journal(state, "capture-stop-intent")
        _safe_state_write(spec, state)
        cid = plan["captureContainerId"]
        _maintenance_run(docker, ["stop", cid], timeout_seconds=30)
        app = _enrollment_app(docker, spec, state)
        if (app["Id"] != cid or app["State"].get("Status") != "exited" or app["State"]["Running"]
                or app["State"].get("ExitCode") != 0 or app["State"].get("OOMKilled") is not False):
            raise DeploymentKitError("Exact capture runtime did not stop cleanly; preserve enrollment state.")
        _journal(state, "capture-stop-verified")
        _safe_state_write(spec, state)
        allowed = {cid: _enrollment_access("capture")}
        _run_enrollment_job(docker, spec, state, "confirmArgs", capture_id=plan["captureId"], allowed=allowed)
        _run_enrollment_job(docker, spec, state, "compatibilityArgs", allowed=allowed)
        if _enrollment_app(docker, spec, state)["State"]["Running"]:
            raise DeploymentKitError("The capture runtime restarted before enrollment completion.")
        state["persistence"]["lifecycle"] = "enrolled-ready"
        state["lifecycle"] = "enrollment-complete"
        _journal(state, "enrollment-verified")
        _safe_state_write(spec, state)
        return {"state": "enrolled-ready", "mutated": True, "captureContainerId": cid}


def plan_local_https_auth_enrollment_stop(identity: dict[str, Any]) -> dict[str, Any] | None:
    original = _load_state(identity)
    if not original or original.get("schemaVersion") != _ENROLLMENT_STATE_VERSION:
        return None
    _require_supported_host()
    _require_default_docker_connection()
    pending = original.get("persistence", {}).get("job")
    resume_verifier = (
        original.get("lifecycle") == "active" and original.get("enrollmentPhase") == "serve"
        and isinstance(pending, dict) and pending.get("command") == "compatibilityArgs"
    )
    if not resume_verifier and original.get("lifecycle") not in {
        "enrolling", "serving-transition", "provisioning", "blocked", "persistence-blocked"
    } | _CUSTODY_INTENTS:
        raise DeploymentKitError("Stop-only recovery is for a recorded interrupted enrollment transition.")
    docker = _docker(maintenance=True)
    spec, state = _enrollment_state(docker, identity)
    allowed = {}
    targets = []
    running_app = False
    if state["resourceIds"].get("appContainer") is not None:
        app = _enrollment_app(docker, spec, state)
        allowed[app["Id"]] = _enrollment_access(state["enrollmentPhase"])
        if app["State"]["Running"]:
            running_app = True
            targets.append(app["Id"])
    job = state["persistence"].get("job")
    if job is not None:
        cid = job.get("containerId")
        if cid is None:
            candidate = _maintenance_inspect(docker, "container", job["name"])
            cid = candidate.get("Id") if candidate is not None else None
        if not isinstance(cid, str) or not _MAINTENANCE_CONTAINER_ID.fullmatch(cid):
            raise DeploymentKitError("Enrollment job identity is uncertain; no container will be stopped.")
        info = _verify_enrollment_job(docker, cid, job)
        running = info.get("State", {}).get("Running")
        if type(running) is not bool:
            raise DeploymentKitError("Enrollment job running state is uncertain.")
        if job.get("command") in {*schema_migration.COMMANDS, schema_migration.COMPATIBILITY, *schema_migration.INSPECTIONS}:
            allowed[cid] = job["access"]
        else:
            allowed[cid] = {"/data": job["writable"], "/auth-control": job["writable"]}
            if job.get("backup") is not None:
                allowed[cid]["/auth-backup"] = True
        if running:
            targets.insert(0, cid)
    if state["lifecycle"] in _CUSTODY_INTENTS:
        _verify_enrolled_custody(docker, spec, state, running=running_app, attachments=allowed,
                                backup=job.get("backup") if job else None, containment=True)
    else:
        _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state), allowed)
    plan = {"action": "stop-interrupted-enrolled-custody" if state["lifecycle"] in _CUSTODY_INTENTS
            else "stop-interrupted-enrollment", "identity": identity,
            "containerIds": targets, "stateSnapshot": _state_snapshot_hash(state), "mutated": False}
    plan["planSha256"] = _runtime_plan_digest(plan)
    return plan


def apply_local_https_auth_enrollment_stop(plan: dict[str, Any]) -> dict[str, Any]:
    with _lifecycle_lock(plan["identity"]):
        if plan != plan_local_https_auth_enrollment_stop(plan["identity"]):
            raise DeploymentKitError("The exact enrollment stop plan changed.")
        docker = _docker(maintenance=True)
        for cid in plan["containerIds"]:
            _maintenance_run(docker, ["stop", cid], timeout_seconds=30)
        observed = plan_local_https_auth_enrollment_stop(plan["identity"])
        if observed is None or observed["containerIds"]:
            raise DeploymentKitError("Exact enrollment stop could not be verified.")
        return {"state": "blocked", "mutated": bool(plan["containerIds"]),
                "stoppedContainerIds": plan["containerIds"]}


def _base_state(plan: dict[str, Any]) -> dict[str, Any]:
    spec = plan["spec"]
    names = _resource_names(spec)
    return {
        "schemaVersion": LOCAL_HTTPS_AUTH_SCHEMA_VERSION,
        "lifecycle": "provisioning",
        "operationId": uuid.uuid4().hex,
        "operationIntent": "deploy-local-https-auth",
        "journal": [],
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "specSha256": spec["specSha256"],
        "appImage": spec["image"],
        "caddyImage": CADDY_IMAGE,
        "appContainerName": names["appContainer"],
        "caddyContainerName": names["caddyContainer"],
        "appNetworkName": names["appNetwork"],
        "egressNetworkName": names["egressNetwork"],
        "ingressNetworkName": names["ingressNetwork"],
        "appDataVolumeName": names["appDataVolume"],
        "caddyDataVolumeName": names["caddyDataVolume"],
        "caddyConfigVolumeName": names["caddyConfigVolume"],
        "appNetworkSubnets": spec["networkSubnets"],
        "caddyPeerIp": spec["caddyPeerIp"],
        "workspaceIdentity": spec.get("workspaceIdentity"),
        "dockerContext": spec.get("dockerContext"),
        "dockerEngineId": spec.get("dockerEngineId"),
        "requirePersistenceInitialization": spec.get("requirePersistenceInitialization", False),
        "materialSnapshot": plan.get("materialSnapshot"),
        "trustOwnership": "uninstalled",
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        "hostAddress": "127.0.0.1",
        "hostPort": LOCAL_HTTPS_AUTH_PORT,
        "runtimePort": spec["runtimePort"],
        "healthPath": spec["healthPath"],
        "environmentVariableNames": sorted(spec["environmentVariables"]),
        "secretFileContainerPath": spec["environmentVariables"][
            "ProjectForge__Authentication__Google__ClientSecretFile"
        ],
        "readOnlyMounts": spec.get("readOnlyMounts", []),
        "dockerReadOnlyMountSources": {},
        "rootCertificatePath": str(_root_certificate_file(spec)),
        "caThumbprint": None,
        "caSha256": None,
        "resourceIds": {},
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }


def _journal(state: dict[str, Any], stage: str) -> None:
    state.setdefault("journal", []).append(
        {
            "operationId": state.get("operationId"),
            "stage": stage,
            "recordedAt": datetime.now(timezone.utc).isoformat(),
        }
    )


def _expected_caddyfile_content(spec: dict[str, Any]) -> str:
    app_name = _resource_names(spec)["appContainer"]
    return (
        "localhost {\n"
        "  tls internal\n"
        f"  reverse_proxy {app_name}:{spec['runtimePort']} {{\n"
        "    header_up Host localhost\n"
        "    header_up X-Forwarded-Host localhost\n"
        "    header_up X-Forwarded-Proto https\n"
        "    header_up X-Forwarded-For {remote_host}\n"
        "    header_up X-Real-IP {remote_host}\n"
        "  }\n"
        "}\n"
    )


def _write_caddyfile(spec: dict[str, Any]) -> str:
    path = _caddyfile(spec)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = _expected_caddyfile_content(spec)
    if path.exists():
        if path.read_text(encoding="utf-8") != content:
            raise DeploymentKitError("The app-scoped Caddyfile differs from the reviewed local HTTPS Auth plan.")
    else:
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
    return content


def _write_caddyfile_to_volume(docker: str, volume: str, content: str) -> None:
    executable = [docker, "run", "--rm", "-i", "--network", "none",
                  "--mount", f"type=volume,source={volume},target=/etc/caddy",
                  "--entrypoint", "/bin/sh", CADDY_IMAGE,
                  "-c", "cat > /etc/caddy/Caddyfile"]
    completed = subprocess.run(
        executable,
        input=content,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError(
            "Unable to initialize the app-scoped Caddy config volume"
            + (f": {detail}" if detail else ".")
        )


def _docker_labels(labels: dict[str, str]) -> list[str]:
    args: list[str] = []
    for key, value in sorted(labels.items()):
        args.extend(["--label", f"{key}={value}"])
    return args


def _network_labels(spec: dict[str, Any], component: str) -> dict[str, str]:
    return {**_owner_labels(spec, f"network-{component}")}


def _create_network(
    docker: str,
    spec: dict[str, Any],
    *,
    component: str,
    name: str,
    subnet: str,
    internal: bool,
) -> dict[str, Any]:
    gateway = str(ipaddress.ip_network(subnet).network_address + 1)
    args = ["network", "create", "--driver", "bridge", "--subnet", subnet, "--gateway", gateway]
    if internal:
        args.append("--internal")
    args.extend(_docker_labels(_network_labels(spec, component)))
    args.append(name)
    _run(docker, args)
    network = _inspect(docker, "network", name)
    if network is None:
        raise DeploymentKitError(f"Docker did not create the expected local HTTPS Auth network {name}.")
    configs = network.get("IPAM", {}).get("Config", [])
    if (
        len(configs) != 1
        or configs[0].get("Subnet") != subnet
        or configs[0].get("Gateway") != gateway
        or bool(network.get("Internal")) != internal
        or not _labels_match(network.get("Labels"), _network_labels(spec, component))
    ):
        raise DeploymentKitError(f"Docker created local HTTPS Auth network {name} with unexpected IPAM or ownership.")
    return network


def _create_volume(docker: str, spec: dict[str, Any], name: str, component: str) -> dict[str, Any]:
    labels = _owner_labels(spec, component)
    _run(docker, ["volume", "create", *_docker_labels(labels), name])
    volume = _inspect(docker, "volume", name)
    if volume is None or not _labels_match(volume.get("Labels"), labels):
        raise DeploymentKitError(f"Docker did not create the owned local HTTPS Auth volume {name}.")
    return volume


def _volume_id(volume: dict[str, Any]) -> str:
    return str(volume.get("CreatedAt") or volume.get("Mountpoint") or volume.get("Name"))


def _validate_verified_persistence_handoff(
    spec: dict[str, Any],
    state: dict[str, Any] | None,
    snapshot: dict[str, Any],
) -> None:
    if not isinstance(state, dict):
        if spec.get("requirePersistenceInitialization"):
            raise DeploymentKitError(
                "Explicit local HTTPS Auth persistence initialization is required before runtime startup."
            )
        return
    lifecycle = state.get("lifecycle")
    persistence = state.get("persistence")
    if state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
        allowed = {"capture": {"capture-prepared", "capture-ready"}, "serve": {"enrolled-ready"}}
        if lifecycle == _CUSTODY_STOPPED:
            allowed = {"serve": {_CUSTODY_STOPPED}}
        if (
            not spec.get("enrollmentProfile") or not isinstance(persistence, dict)
            or persistence.get("lifecycle") not in allowed.get(spec.get("enrollmentPhase"), set())
            or persistence.get("imageId") != spec["image"] or persistence.get("job") is not None
            or state.get("lifecycle") not in {"persistence-only", "active", "enrollment-complete", _CUSTODY_STOPPED}
        ):
            raise DeploymentKitError("Protected Auth phase has not been verified for this runtime.")
        return
    if isinstance(persistence, dict) and not spec.get("requirePersistenceInitialization"):
        raise DeploymentKitError(
            "This volume requires explicit persistence initialization; retain the opt-in for runtime startup."
        )
    if not spec.get("requirePersistenceInitialization") and not isinstance(persistence, dict):
        return
    if (
        lifecycle == "persistence-blocked"
        or not isinstance(persistence, dict)
        or persistence.get("lifecycle") != "verified-current"
        or persistence.get("imageId") != spec["image"]
    ):
        raise DeploymentKitError(
            "Local HTTPS Auth persistence is not verified-current; explicit initialization or reconciliation is required."
        )
    database_file = _persistence_database_file(persistence)
    environment = spec.get("environmentVariables")
    if isinstance(environment, dict) and environment.get(
        "ProjectForge__Authentication__DbPath"
    ) != f"/data/{database_file}":
        raise DeploymentKitError("The initialized persistence database path differs from the runtime plan.")
    volume = snapshot["volumes"]["appDataVolume"]
    recorded_volume_id = state.get("resourceIds", {}).get("appDataVolume")
    if (
        volume is None
        or not recorded_volume_id
        or _volume_id(volume) != recorded_volume_id
        or persistence.get("volumeId") != recorded_volume_id
    ):
        raise DeploymentKitError(
            "The initialized app-data volume identity changed or is missing; runtime startup is blocked."
        )
    if (
        state.get("workspaceIdentity") != spec["workspaceIdentity"]
        or state.get("dockerEngineId") != spec.get("dockerEngineId")
        or _persistence_volume_identity(spec, volume, persistence.get("volumeGeneration"))
        != persistence.get("volumeIdentity")
    ):
        raise DeploymentKitError("The initialized volume ownership or engine identity changed.")


def _persistence_database_file(persistence: dict[str, Any]) -> str:
    contract = persistence.get("maintenanceContract")
    if (
        not isinstance(contract, dict)
        or hashlib.sha256(
            json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest() != persistence.get("contractSha256")
    ):
        raise DeploymentKitError("The reviewed persistence maintenance contract is missing or changed.")
    database_file = contract.get("databaseFile")
    if not isinstance(database_file, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", database_file
    ):
        raise DeploymentKitError("The reviewed persistence database filename is invalid.")
    return database_file


def _bind_persistence_database_path(spec: dict[str, Any], state: dict[str, Any]) -> None:
    persistence = state.get("persistence")
    if not isinstance(persistence, dict):
        raise DeploymentKitError("The reviewed persistence maintenance contract is missing.")
    database_file = _persistence_database_file(persistence)
    spec["environmentVariables"]["ProjectForge__Authentication__DbPath"] = f"/data/{database_file}"


def _mount_signature(mount: dict[str, Any]) -> tuple[object, ...]:
    mount_type = mount.get("Type")
    return (
        mount_type,
        mount.get("Name") if mount_type == "volume" else None,
        mount.get("Source") if mount_type == "bind" else None,
        mount.get("Destination"),
        mount.get("RW"),
    )


def _docker_read_only_mount_sources(
    app: dict[str, Any], spec: dict[str, Any]
) -> dict[str, str]:
    expected = {mount["target"] for mount in spec.get("readOnlyMounts", [])}
    observed: dict[str, str] = {}
    mounts = app.get("Mounts", [])
    if not isinstance(mounts, list):
        raise DeploymentKitError("Docker returned malformed Auth material mount evidence.")
    for mount in mounts:
        if not isinstance(mount, dict):
            raise DeploymentKitError("Docker returned malformed Auth material mount evidence.")
        target = mount.get("Destination")
        if target not in expected:
            continue
        source = mount.get("Source")
        if (
            mount.get("Type") != "bind"
            or mount.get("RW") is not False
            or not isinstance(source, str)
            or not source
        ):
            raise DeploymentKitError(
                f"Docker did not create the expected read-only material mount at {target}."
            )
        if target in observed:
            raise DeploymentKitError(f"Docker returned duplicate Auth material mounts at {target}.")
        observed[target] = source
    if set(observed) != expected:
        raise DeploymentKitError("Docker omitted one or more reviewed read-only Auth material mounts.")
    return observed


def _container(docker: str, name: str) -> dict[str, Any]:
    value = _inspect(docker, "container", name)
    if value is None:
        raise DeploymentKitError(f"Docker did not create the expected local HTTPS Auth container {name}.")
    return value


def _verify_caddy_peer(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> None:
    names = _resource_names(spec)
    caddy = _container(docker, names["caddyContainer"])
    networks = caddy.get("NetworkSettings", {}).get("Networks", {})
    app_network = networks.get(names["appNetwork"])
    if (
        not isinstance(app_network, dict)
        or app_network.get("IPAddress") != spec["caddyPeerIp"]
        or app_network.get("NetworkID") != state["resourceIds"].get("appNetwork")
    ):
        raise DeploymentKitError("Caddy's exact app-network peer identity changed before app start.")


def _auth_environment(spec: dict[str, Any]) -> list[str]:
    result: list[str] = []
    for key, value in sorted(spec["environmentVariables"].items()):
        result.extend(["--env", f"{key}={value}"])
    return result


def _initialize_data_volume(docker: str, spec: dict[str, Any], volume_name: str) -> None:
    uid, gid = spec["runAs"].split(":", 1) if ":" in spec["runAs"] else (spec["runAs"], spec["runAs"])
    command = (
        f"mkdir -p {_AUTH_KEYS_PATH} && "
        f"chown -R {uid}:{gid} /data && chmod 700 /data && "
        f"chown {uid}:{gid} {_AUTH_KEYS_PATH} && chmod 700 {_AUTH_KEYS_PATH}"
    )
    _run(
        docker,
        [
            "run", "--rm", "--network", "none", "--user", "0:0",
            "--mount", f"type=volume,source={volume_name},target=/data",
            "--entrypoint", "/bin/sh", spec["image"], "-c", command,
        ],
    )


def _export_ca_root(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> tuple[str, str]:
    destination = _root_certificate_file(spec)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="pf-local-auth-root-", dir=destination.parent) as temp:
        temporary = Path(temp) / "root.crt"
        _run(
            docker,
            [
                "cp",
                f"{state['caddyContainerName']}:/data/caddy/pki/authorities/local/root.crt",
                str(temporary),
            ],
        )
        try:
            certificate = temporary.read_text(encoding="ascii")
            if certificate.count("-----BEGIN CERTIFICATE-----") != 1 or "PRIVATE KEY" in certificate:
                raise DeploymentKitError("Caddy did not export exactly one public CA root certificate.")
            der = ssl.PEM_cert_to_DER_cert(certificate)
        except (OSError, UnicodeError, ValueError) as error:
            raise DeploymentKitError("Caddy's public CA root certificate is missing or malformed.") from error
        sha256 = hashlib.sha256(der).hexdigest()
        thumbprint = hashlib.sha1(der).hexdigest().upper()
        if destination.exists():
            old_der = ssl.PEM_cert_to_DER_cert(destination.read_text(encoding="ascii"))
            if hashlib.sha256(old_der).hexdigest() != sha256:
                raise DeploymentKitError(
                    "The Caddy CA root changed; trust is stale and requires exact-thumbprint reconciliation."
                )
        else:
            temporary.replace(destination)
            os.chmod(destination, 0o644)
        state["caThumbprint"] = thumbprint
        state["caSha256"] = sha256
        return thumbprint, sha256


def _https_status(spec: dict[str, Any], *, timeout: float = 3.0, path: str | None = None) -> int | None:
    root = _root_certificate_file(spec)
    try:
        context = ssl.create_default_context(cafile=str(root))
        connection = http.client.HTTPSConnection("localhost", LOCAL_HTTPS_AUTH_PORT, timeout=timeout, context=context)
        try:
            connection.request("GET", path if path is not None else spec["healthPath"])
            response = connection.getresponse()
            response.read(4096)
            return response.status
        finally:
            connection.close()
    except (OSError, ssl.SSLError, http.client.HTTPException):
        return None


def _wait_for_https(spec: dict[str, Any], *, timeout_seconds: float = 120.0) -> int:
    deadline = time.monotonic() + timeout_seconds
    last_status: int | None = None
    while time.monotonic() < deadline:
        last_status = _https_status(spec)
        if last_status in ({200} if spec.get("enrollmentPhase") == "capture" else {200, 401}):
            return last_status
        time.sleep(1)
    raise DeploymentKitError(
        f"Local HTTPS Auth did not become ready through {LOCAL_HTTPS_AUTH_ORIGIN}{spec['healthPath']}; "
        f"last HTTP status was {last_status!r}."
    )


def _verify_rollout_health(
    docker: str, spec: dict, state: dict, image: str, *, wait_seconds: float = 0,
) -> None:
    if state.get("appImage") != image:
        raise DeploymentKitError("The exact rollout image is not active.")
    before = _verify_enrolled_custody(docker, spec, state, running=True)
    _verify_rollout_caddy_config(docker, state)
    deadline = time.monotonic() + wait_seconds
    while _https_status(spec, path="/health") != 200:
        if time.monotonic() >= deadline:
            raise DeploymentKitError("The enrolled HTTPS /health endpoint did not return HTTP 200.")
        time.sleep(1)
    after = _verify_enrolled_custody(docker, spec, state, running=True)
    _verify_rollout_caddy_config(docker, state)
    if before != after:
        raise DeploymentKitError("Enrolled custody changed during the HTTPS health probe.")


def _enrolled_image_tag(spec: dict[str, Any]) -> str:
    slug, environment = spec["appSlug"], spec["environment"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", environment):
        raise DeploymentKitError("Enrollment identity is not valid for a local image retention tag.")
    return f"pf-enrolled/{slug}:{environment}"


def _retained_enrolled_image(docker: str, spec: dict[str, Any]) -> str | None:
    observed = _maintenance_inspect(docker, "image", _enrolled_image_tag(spec))
    if observed is None:
        return None
    image = observed.get("Id")
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise DeploymentKitError("The enrolled image retention tag has no immutable image ID.")
    return image


def _assert_retention_tag_scope(docker: str, spec: dict[str, Any]) -> None:
    names = _resource_names(spec)
    expected = {names["appContainer"], names["caddyContainer"]}
    listing = _maintenance_run(docker, [
        "ps", "--all", "--format", "{{.Names}}",
        "--filter", f"label={_AUTH_LABEL_PREFIX}.app-slug={spec['appSlug']}",
        "--filter", f"label={_AUTH_LABEL_PREFIX}.environment={spec['environment']}",
        "--filter", f"label={_AUTH_LABEL_PREFIX}.placement=workstation",
    ])
    if any(re.fullmatch(r"pf-local-auth-[0-9a-f]{12}-(?:app|caddy)", name)
           and name not in expected for name in listing.stdout.splitlines()):
        raise DeploymentKitError("The enrolled image tag scope overlaps another workstation enrollment.")


def _pin_enrolled_image(
    docker: str, spec: dict[str, Any], image: str, *, prior: str | None = None,
) -> str:
    tag = _enrolled_image_tag(spec)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise DeploymentKitError("Local image retention requires an immutable image ID.")
    existing = _retained_enrolled_image(docker, spec)
    if existing == image:
        return tag
    if existing is not None and existing != prior:
        raise DeploymentKitError("The enrolled image retention tag points to an unexpected image.")
    _assert_retention_tag_scope(docker, spec)
    _maintenance_run(docker, ["image", "tag", image, tag])
    if _retained_enrolled_image(docker, spec) != image:
        raise DeploymentKitError("The exact enrolled image retention tag could not be verified.")
    return tag


def _verify_rollout_caddy_config(docker: str, state: dict) -> None:
    caddy = state["resourceIds"]["caddyContainer"]
    adapted = _maintenance_run(docker, [
        "exec", caddy, "caddy", "adapt", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
    ])
    live = _maintenance_run(docker, ["exec", caddy, "wget", "-qO-", "http://127.0.0.1:2019/config/"])
    try:
        expected, observed = json.loads(adapted.stdout), json.loads(live.stdout)
    except json.JSONDecodeError:
        raise DeploymentKitError("Invalid live or adapted dedicated Caddy configuration.") from None
    if not isinstance(expected, dict) or expected != observed:
        raise DeploymentKitError("Live dedicated Caddy configuration differs from the enrolled upstream.")


def _resume_stopped_enrollment_under_lock(
    docker: str, spec: dict, state: dict, cid: str, *, rollout: bool = False,
) -> dict:
    _custody_state_write(spec, state, "enrolled-resume-intent")
    _run_enrollment_job(docker, spec, state, "compatibilityArgs", allowed={cid: _enrollment_access("serve")})
    _verify_enrolled_custody(docker, spec, state, running=False)
    _maintenance_run(docker, ["start", cid])
    health_status = None if rollout else _wait_for_https(spec)
    _verify_enrolled_custody(docker, spec, state, running=True)
    if rollout:
        state.pop("healthStatus", None)
        state.pop("readyAt", None)
    else:
        state["healthStatus"] = health_status
        state["readyAt"] = datetime.now(timezone.utc).isoformat()
    _custody_state_write(spec, state, "active")
    return {
        "state": "active" if rollout else "ready", "mutated": True, "appContainerId": cid,
        "caddyContainerId": state["resourceIds"]["caddyContainer"], "healthStatus": health_status,
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN, "caddyPeerIp": spec["caddyPeerIp"],
        "caddyImage": CADDY_IMAGE, "trustStoreChanged": False,
    }


def _resume_active_runtime(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    names = _resource_names(spec)
    for key, name_key, component in (
        ("caddyContainer", "caddyContainerName", "caddy"),
        ("appContainer", "appContainerName", "auth-app"),
    ):
        name = state.get(name_key)
        container = _inspect(docker, "container", name) if name else None
        if (
            container is None
            or container.get("Id") != state.get("resourceIds", {}).get(key)
            or not _labels_match(container.get("Config", {}).get("Labels"), _owner_labels(spec, component))
        ):
            raise DeploymentKitError("Refusing resume of an ambiguous or replaced local HTTPS Auth container.")
    caddy_id = state["resourceIds"]["caddyContainer"]
    app_id = state["resourceIds"]["appContainer"]
    caddy = _container(docker, caddy_id)
    if not caddy.get("State", {}).get("Running"):
        _run(docker, ["start", caddy_id])
        caddy = _container(docker, caddy_id)
    caddy_networks = caddy.get("NetworkSettings", {}).get("Networks", {})
    if names["appNetwork"] not in caddy_networks:
        app_network_id = state["resourceIds"].get("appNetwork")
        if not app_network_id:
            raise DeploymentKitError("Refusing resume without the recorded local HTTPS Auth network identity.")
        _run(
            docker,
            ["network", "connect", "--ip", spec["caddyPeerIp"], app_network_id, caddy_id],
        )
    _verify_caddy_peer(docker, spec, state)
    drift, _ = _inspect_status(spec, state)
    if not set(drift).issubset({"app-container-not-running"}):
        raise DeploymentKitError("Local HTTPS Auth identity changed during resume; refusing to start the app.")
    app = _container(docker, app_id)
    if not app.get("State", {}).get("Running"):
        if spec.get("enrollmentProfile"):
            _enrollment_app(docker, spec, state)
            _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state),
                                           {app_id: _enrollment_access(spec["enrollmentPhase"])})
        _run(docker, ["start", app_id])
    health_status = _wait_for_https(spec)
    drift, _ = _inspect_status(spec, state)
    if drift:
        raise DeploymentKitError("Local HTTPS Auth identity changed during resume; inspect status before retrying.")
    if spec.get("requirePersistenceInitialization") and not spec.get("enrollmentProfile"):
        state["persistence"]["keyEntries"] = _read_key_entries(spec, state, frozenset({app_id}))
    state["lifecycle"] = "active"
    state["healthStatus"] = health_status
    state["readyAt"] = datetime.now(timezone.utc).isoformat()
    _journal(state, "resumed")
    _safe_state_write(spec, state)
    return {
        "state": "capture-ready" if spec.get("enrollmentPhase") == "capture" else "ready",
        "mutated": True,
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        "caddyPeerIp": spec["caddyPeerIp"],
        "caddyImage": CADDY_IMAGE,
        "appContainerId": state["resourceIds"].get("appContainer"),
        "caddyContainerId": state["resourceIds"].get("caddyContainer"),
        "healthStatus": health_status,
        "trustStoreChanged": False,
    }


def _check_runtime_persistence_compatibility(
    spec: dict[str, Any], state: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    persistence = state["persistence"]
    contract = persistence.get("maintenanceContract")
    if not isinstance(contract, dict) or hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest() != persistence.get("contractSha256"):
        raise DeploymentKitError("The reviewed persistence maintenance contract is missing or changed.")
    app = snapshot["containers"]["appContainer"]
    allowed_attachments: frozenset[str] = frozenset()
    if app is not None:
        cid = state.get("resourceIds", {}).get("appContainer")
        mounts = app.get("Mounts")
        app_state = app.get("State")
        config = app.get("Config")
        host = app.get("HostConfig")
        data_mounts = [
            item for item in mounts
            if isinstance(item, dict) and item.get("Destination") == "/data"
        ] if isinstance(mounts, list) else []
        if (
            not isinstance(cid, str)
            or not _MAINTENANCE_CONTAINER_ID.fullmatch(cid)
            or app.get("Id") != cid
            or app.get("Image") != spec["image"]
            or not isinstance(config, dict)
            or not _labels_match(config.get("Labels"), _owner_labels(spec, "auth-app"))
            or not isinstance(host, dict)
            or not isinstance(host.get("RestartPolicy"), dict)
            or host["RestartPolicy"].get("Name") != "no"
            or not isinstance(app_state, dict)
            or app_state.get("Running") is not False
            or len(data_mounts) != 1
            or data_mounts[0].get("Type") != "volume"
            or data_mounts[0].get("Name") != _resource_names(spec)["appDataVolume"]
            or data_mounts[0].get("RW") is not True
        ):
            raise DeploymentKitError("The existing app container is not the exact stopped persistence writer.")
        allowed_attachments = frozenset({cid})
    maintenance_spec = {
        "ownerRepo": spec["ownerRepo"],
        "appSlug": spec["appSlug"],
        "environment": spec["environment"],
        "workspaceIdentity": spec["workspaceIdentity"],
        "dockerContext": spec["dockerContext"],
        "dockerEngineId": spec["dockerEngineId"],
        "image": spec["image"],
        "maintenanceContract": contract,
        "maintenanceContractSha256": persistence["contractSha256"],
    }
    _run_maintenance_container(
        {
            "spec": maintenance_spec,
            "dockerEngineId": spec["dockerEngineId"],
            "appDataVolume": _resource_names(spec)["appDataVolume"],
        },
        read_only=True,
        arguments=contract["compatibilityArgs"],
        allowed_attachments=allowed_attachments,
    )
    if persistence.get("runtimeStartIntent"):
        observed = _read_key_entries(spec, state, allowed_attachments)
        try:
            _assert_key_continuity(persistence, observed)
        except DeploymentKitError:
            current = _load_state(spec)
            if not isinstance(current, dict) or not isinstance(current.get("persistence"), dict):
                raise DeploymentKitError("Persistence state changed while verifying key continuity.") from None
            current["persistence"]["lifecycle"] = "blocked"
            _safe_state_write(spec, current)
            raise


_DATA_PROTECTION_KEY_NAME = re.compile(
    r"key-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.xml",
    re.IGNORECASE,
)


def _assert_key_continuity(persistence: dict[str, Any], observed: dict[str, str]) -> None:
    previous = persistence.get("keyEntries")
    if (
        not isinstance(previous, dict)
        or any(not isinstance(key, str) or not isinstance(value, str) for key, value in previous.items())
        or not any(_DATA_PROTECTION_KEY_NAME.fullmatch(item) for item in previous)
        or any(observed.get(key) != value for key, value in previous.items())
    ):
        raise DeploymentKitError(
            "Data Protection key continuity is unproved; preserve the volume and reconcile before runtime startup."
        )


def _read_key_entries(
    spec: dict[str, Any], state: dict[str, Any], allowed_attachments: frozenset[str]
) -> dict[str, str]:
    docker = _docker()
    image_id = _resolve_preparation_image(docker)
    if image_id != state["persistence"].get("preparationImageId"):
        raise DeploymentKitError("The reviewed persistence inspection image changed.")
    image = _inspect(docker, "image", image_id)
    config = image.get("Config") if isinstance(image, dict) else None
    environment = config.get("Env") if isinstance(config, dict) else None
    if not isinstance(environment, list) or any(not isinstance(item, str) for item in environment):
        raise DeploymentKitError("The persistence inspection image environment is unavailable.")
    command = (
        '[ -d /data/keys ] && [ ! -L /data/keys ] || exit 3; '
        'for path in /data/keys/* /data/keys/.[!.]* /data/keys/..?*; do '
        '[ -e "$path" ] || [ -L "$path" ] || continue; '
        '[ -f "$path" ] && [ ! -L "$path" ] || exit 3; '
        'printf "%s\\t" "${path##*/}"; stat -c "%i:%s:%Y:%Z" "$path" || exit 3; done'
    )
    maintenance_spec = {
        "ownerRepo": spec["ownerRepo"], "appSlug": spec["appSlug"],
        "environment": spec["environment"], "workspaceIdentity": spec["workspaceIdentity"],
    }
    plan = {
        "spec": maintenance_spec, "dockerEngineId": spec["dockerEngineId"],
        "appDataVolume": _resource_names(spec)["appDataVolume"],
    }
    observations: list[dict[str, str]] = []
    for _ in range(2):
        result = _execute_maintenance_container(
            plan, image=image_id, entrypoint="/bin/sh", arguments=["-c", command],
            environment=environment, read_only=True, user=_AUTH_UID_GID, cap_add=[],
            purpose="key-inspection", allowed_attachments=allowed_attachments,
        )
        lines = result["output"].splitlines()
        if len(lines) > 1024:
            raise DeploymentKitError("Data Protection key directory metadata is unsupported.")
        entries: dict[str, str] = {}
        for line in lines:
            parts = line.split("\t")
            if (
                len(parts) != 2
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", parts[0])
                or not re.fullmatch(r"[0-9]+:[0-9]+:[0-9]+:[0-9]+", parts[1])
                or parts[0] in entries
            ):
                raise DeploymentKitError("Data Protection key directory metadata is unsupported.")
            entries[parts[0]] = parts[1]
        observations.append(entries)
    if observations[0] != observations[1]:
        raise DeploymentKitError("Data Protection key directory changed during inspection.")
    return observations[0]


def _validate_initialized_runtime_container(
    spec: dict[str, Any], cid: str, app: dict[str, Any]
) -> dict[str, str]:
    names = _resource_names(spec)
    config = app.get("Config")
    host = app.get("HostConfig")
    state = app.get("State")
    mounts = app.get("Mounts")
    if not all(isinstance(value, dict) for value in (config, host, state)) or not isinstance(mounts, list):
        raise DeploymentKitError("The initialized runtime container inspection is malformed.")
    if any(not isinstance(item, dict) for item in mounts):
        raise DeploymentKitError("The initialized runtime container mount inspection is malformed.")
    material_sources = _docker_read_only_mount_sources(app, spec)
    expected_mounts = {
        ("volume", names["appDataVolume"], None, "/data", True),
        *(
            ("bind", None, material_sources[mount["target"]], mount["target"], False)
            for mount in spec.get("readOnlyMounts", [])
        ),
    }
    if spec.get("enrollmentProfile"):
        expected_mounts.add(("volume", names["controlVolume"], None, "/auth-control",
                             spec["enrollmentPhase"] == "capture"))
        if config.get("Entrypoint") != [spec["enrollmentEntryPoint"]] or config.get("Cmd") != spec["enrollmentArgs"]:
            raise DeploymentKitError("The protected Auth runtime command changed.")
    configured_mounts = host.get("Mounts")
    data_config = [
        mount for mount in configured_mounts
        if isinstance(mount, dict) and mount.get("Target") == "/data"
    ] if isinstance(configured_mounts, list) else []
    env = config.get("Env")
    environment: dict[str, str] = {}
    if not isinstance(env, list):
        raise DeploymentKitError("The initialized runtime environment inspection is malformed.")
    for item in env:
        if not isinstance(item, str) or "=" not in item:
            raise DeploymentKitError("The initialized runtime environment inspection is malformed.")
        name, value = item.split("=", 1)
        if name in environment or _is_inline_secret_environment_key(name):
            raise DeploymentKitError("The initialized runtime environment is unsafe or ambiguous.")
        environment[name] = value
    labels = {
        **_owner_labels(spec, "auth-app"),
        f"{_AUTH_LABEL_PREFIX}.spec-sha256": spec["specSha256"],
    }
    if (
        not _MAINTENANCE_CONTAINER_ID.fullmatch(cid)
        or app.get("Id") != cid
        or app.get("Name") != "/" + names["appContainer"]
        or app.get("Image") != spec["image"]
        or config.get("Image") != spec["image"]
        or config.get("User") != _AUTH_UID_GID
        or not _labels_match(config.get("Labels"), labels)
        or any(environment.get(key) != value for key, value in spec["environmentVariables"].items())
        or state.get("Status") != "created"
        or state.get("Running") is not False
        or host.get("NetworkMode") != names["egressNetwork"]
        or not isinstance(host.get("RestartPolicy"), dict)
        or host["RestartPolicy"].get("Name") != "no"
        or host.get("PortBindings") not in (None, {})
        or host.get("PublishAllPorts") is not False
        or {_mount_signature(item) for item in mounts} != expected_mounts
        or len(mounts) != len(expected_mounts)
        or len(data_config) != 1
        or data_config[0].get("Type") != "volume"
        or data_config[0].get("Source") != names["appDataVolume"]
        or not isinstance(data_config[0].get("VolumeOptions"), dict)
        or data_config[0].get("VolumeOptions", {}).get("NoCopy") is not True
    ):
        raise DeploymentKitError("The initialized runtime container differs from the reviewed image or mounts.")
    return material_sources


def _apply_local_https_auth_unlocked(plan: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schemaVersion", "action", "ownerRepo", "appSlug", "environment",
        "appContainerName", "caddyContainerName", "publicOrigin", "hostAddress",
        "hostPort", "caddyImage", "appImage", "appNetworkSubnets", "caddyPeerIp",
        "appRuntimePort", "healthPath", "environmentVariableNames", "specSha256",
        "inventorySnapshot", "materialSnapshot", "spec",
    }
    if not isinstance(plan, dict) or not isinstance(plan.get("spec"), dict):
        raise DeploymentKitError("Malformed local HTTPS Auth deployment plan.")
    spec = plan["spec"]
    if spec.get("requirePersistenceInitialization"):
        required.update({"stateSnapshot", "planSha256"})
        if "custodyFingerprint" in plan:
            required.add("custodyFingerprint")
    if set(plan) != required or plan.get("action") != "deploy-local-https-auth":
        raise DeploymentKitError("Malformed local HTTPS Auth deployment plan.")
    if spec.get("requirePersistenceInitialization"):
        unsigned_spec = {key: value for key, value in spec.items() if key != "specSha256"}
        spec_hash = hashlib.sha256(
            json.dumps(unsigned_spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if spec_hash != spec.get("specSha256") or plan["planSha256"] != _runtime_plan_digest(plan):
            raise DeploymentKitError("The reviewed HTTPS deployment plan changed; create a fresh plan.")
    if (
        plan["ownerRepo"] != spec.get("ownerRepo")
        or plan["appSlug"] != spec.get("appSlug")
        or plan["environment"] != spec.get("environment")
        or plan["specSha256"] != spec.get("specSha256")
        or plan["appImage"] != spec.get("image")
        or plan["caddyPeerIp"] != spec.get("caddyPeerIp")
        or plan["caddyImage"] != CADDY_IMAGE
        or plan["publicOrigin"] != LOCAL_HTTPS_AUTH_ORIGIN
        or plan["hostAddress"] != "127.0.0.1"
        or plan["hostPort"] != LOCAL_HTTPS_AUTH_PORT
        or plan["appNetworkSubnets"] != spec.get("networkSubnets")
        or plan["appRuntimePort"] != spec.get("runtimePort")
        or plan["healthPath"] != spec.get("healthPath")
        or plan["environmentVariableNames"] != sorted(spec.get("environmentVariables", {}))
    ):
        raise DeploymentKitError("Local HTTPS Auth plan identity differs from its normalized specification.")
    _require_supported_host()
    if spec.get("requirePersistenceInitialization"):
        _require_default_docker_connection()
    docker = _docker()
    if spec.get("dockerContext") != "default":
        raise DeploymentKitError("The local HTTPS Auth plan is bound to an unsupported Docker context.")
    if spec.get("dockerEngineId") and _docker_engine_identity(docker) != spec["dockerEngineId"]:
        raise DeploymentKitError("The Docker engine changed after planning; create a fresh plan.")
    state = _load_state(spec)
    if (
        spec.get("requirePersistenceInitialization")
        and _state_snapshot_hash(state) != plan["stateSnapshot"]
    ):
        raise DeploymentKitError("The persistence state changed after planning; create a fresh HTTPS plan.")
    if isinstance(state, dict) and state.get("lifecycle") in {"partial", "blocked"}:
        raise DeploymentKitError(
            "Explicit local HTTPS Auth recovery is required; apply must not clean partial resources implicitly."
        )
    snapshot = _resource_snapshot(docker, spec)
    _validate_verified_persistence_handoff(spec, state, snapshot)
    if _snapshot_hash(snapshot) != plan["inventorySnapshot"]:
        raise DeploymentKitError("Local HTTPS Auth inventory changed after planning; create a fresh plan.")
    if isinstance(state, dict) and state.get("lifecycle") == _CUSTODY_STOPPED:
        if plan["materialSnapshot"] != snapshot_material(spec) or spec["specSha256"] != state["specSha256"]:
            raise DeploymentKitError("The exact stopped runtime configuration or material changed.")
        cid, fingerprint, _ = _verify_enrolled_custody(docker, spec, state, running=False)
        if plan.get("custodyFingerprint") != fingerprint:
            raise DeploymentKitError("The reviewed stopped custody inventory changed.")
        return _resume_stopped_enrollment_under_lock(docker, spec, state, cid)
    if spec.get("requirePersistenceInitialization"):
        if not isinstance(state, dict):
            raise DeploymentKitError("Explicit persistence initialization evidence is missing.")
        if spec.get("enrollmentProfile"):
            if state.get("lifecycle") == "enrollment-complete":
                return _replace_capture_runtime(docker, spec, state, plan)
            if snapshot["containers"]["appContainer"] is not None:
                cid = _enrollment_app(docker, spec, state)["Id"]
                attached = {cid: _enrollment_access(spec["enrollmentPhase"])}
                _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state), attached)
                if spec["enrollmentPhase"] == "serve":
                    _run_enrollment_job(docker, spec, state, "compatibilityArgs", allowed=attached)
            else:
                _assert_enrollment_attachments(docker, _enrollment_volumes(docker, spec, state), {})
        else:
            _check_runtime_persistence_compatibility(spec, state, snapshot)
        state = _load_state(spec)
        snapshot = _resource_snapshot(docker, spec)
        _validate_verified_persistence_handoff(spec, state, snapshot)
        if _snapshot_hash(snapshot) != plan["inventorySnapshot"]:
            raise DeploymentKitError("Local HTTPS Auth inventory changed during compatibility verification.")
    state = _load_state(spec)
    if isinstance(state, dict) and state.get("lifecycle") == "active":
        if state.get("specSha256") != spec["specSha256"]:
            raise DeploymentKitError("The active local HTTPS Auth specification changed; refusing resume.")
        drift, _ = _inspect_status(spec, state)
        allowed_resume_drift = {"caddy-container-not-running", "app-container-not-running"}
        if drift and set(drift).issubset(allowed_resume_drift):
            if plan["materialSnapshot"] != snapshot_material(spec):
                raise DeploymentKitError("Local Auth protected material changed after planning; create a fresh plan.")
            return _resume_active_runtime(docker, spec, state)
    previous_lifecycle = state.get("lifecycle") if isinstance(state, dict) else None
    _resource_conflicts(
        snapshot,
        allow_data_volume=bool(
            state and (
                previous_lifecycle == "removed"
                or previous_lifecycle == "persistence-only"
                or (
                    previous_lifecycle == "partial-clean"
                    and state.get("resourceIds", {}).get("appDataVolume")
                )
            )
        ),
        spec=spec,
        allow_partial=bool(previous_lifecycle in {"partial", "blocked"}),
    )
    _port_443_available()
    _assert_subnets_available(docker, spec, plan["appNetworkSubnets"])
    if plan["materialSnapshot"] != snapshot_material(spec):
        raise DeploymentKitError("Local Auth read-only material changed after planning; create a fresh plan.")
    _preflight_material(docker, spec)

    previous_state = _load_state(spec)
    if previous_state and previous_state.get("lifecycle") == "removed":
        trust = _local_https_auth_trust_status_unlocked(spec)
        if trust["state"] != "not-installed":
            raise DeploymentKitError(
                "The previous exact CurrentUser CA thumbprint must be removed before recreating local HTTPS Auth."
            )
        old_root = _root_certificate_file(spec)
        if old_root.exists():
            old_thumbprint, old_sha256 = _certificate_thumbprint(old_root)
            if (
                old_thumbprint != previous_state.get("caThumbprint")
                or old_sha256 != previous_state.get("caSha256")
            ):
                raise DeploymentKitError(
                    "The retained public CA file differs from its recorded identity; refusing to replace it."
                )
            old_root.unlink()
    state = _base_state(plan)
    if previous_state and isinstance(previous_state.get("persistence"), dict):
        state["schemaVersion"] = previous_state["schemaVersion"]
        state["persistence"] = previous_state["persistence"]
    if spec.get("enrollmentProfile"):
        state["enrollmentPhase"] = spec["enrollmentPhase"]
        state["enrollmentRuntimeScope"] = _enrollment_runtime_scope(spec)
    _journal(state, "provisioning-start")
    _safe_state_write(spec, state)
    caddyfile_content = _write_caddyfile(spec)
    names = _resource_names(spec)
    subnets = plan["appNetworkSubnets"]
    ingress = _create_network(
        docker, spec, component="ingress", name=names["ingressNetwork"],
        subnet=subnets["ingress"], internal=False,
    )
    state["resourceIds"]["ingressNetwork"] = ingress["Id"]
    _journal(state, "ingress-network-created")
    _safe_state_write(spec, state)
    private = _create_network(
        docker, spec, component="app", name=names["appNetwork"],
        subnet=subnets["app"], internal=True,
    )
    state["resourceIds"]["appNetwork"] = private["Id"]
    _journal(state, "app-network-created")
    _safe_state_write(spec, state)
    egress = _create_network(
        docker, spec, component="egress", name=names["egressNetwork"],
        subnet=subnets["egress"], internal=False,
    )
    state["resourceIds"]["egressNetwork"] = egress["Id"]
    _journal(state, "egress-network-created")
    _safe_state_write(spec, state)
    app_data_snapshot = snapshot["volumes"]["appDataVolume"]
    if app_data_snapshot is None:
        app_data = _create_volume(docker, spec, names["appDataVolume"], "app-data")
    else:
        app_data = app_data_snapshot
        if (
            previous_state
            and previous_state.get("resourceIds", {}).get("appDataVolume") != _volume_id(app_data)
        ):
            raise DeploymentKitError(
                "The retained local HTTPS Auth data volume identity changed; refusing runtime reuse."
            )
    state["resourceIds"]["appDataVolume"] = _volume_id(app_data)
    _journal(state, "app-data-volume-created")
    _safe_state_write(spec, state)
    ca_volume = _create_volume(docker, spec, names["caddyDataVolume"], "caddy-data")
    state["resourceIds"]["caddyDataVolume"] = _volume_id(ca_volume)
    _journal(state, "caddy-data-volume-created")
    _safe_state_write(spec, state)
    config_volume = _create_volume(docker, spec, names["caddyConfigVolume"], "caddy-config")
    state["resourceIds"]["caddyConfigVolume"] = _volume_id(config_volume)
    _journal(state, "caddy-config-volume-created")
    _safe_state_write(spec, state)
    _write_caddyfile_to_volume(docker, names["caddyConfigVolume"], caddyfile_content)
    if snapshot["volumes"]["appDataVolume"] is None:
        _initialize_data_volume(docker, spec, names["appDataVolume"])

    caddy_args = [
        "run", "-d", "--name", names["caddyContainer"], "--restart", "no",
        "--network", names["ingressNetwork"],
        "-p", f"127.0.0.1:{LOCAL_HTTPS_AUTH_PORT}:443",
        "--mount", f"type=volume,source={names['caddyDataVolume']},target=/data",
        "--mount", f"type=volume,source={names['caddyConfigVolume']},target=/etc/caddy,readonly",
        *_docker_labels({**_owner_labels(spec, "caddy"), f"{_AUTH_LABEL_PREFIX}.spec-sha256": spec["specSha256"]}),
        CADDY_IMAGE,
    ]
    _run(docker, caddy_args)
    caddy = _container(docker, names["caddyContainer"])
    state["resourceIds"]["caddyContainer"] = caddy["Id"]
    _journal(state, "caddy-container-started")
    _safe_state_write(spec, state)
    _run(
        docker,
        [
            "network", "connect", "--ip", spec["caddyPeerIp"],
            names["appNetwork"], names["caddyContainer"],
        ],
    )
    _verify_caddy_peer(docker, spec, state)

    app_args = [
        "--name", names["appContainer"], "--restart", "no",
        "--user", spec["runAs"], "--network", names["egressNetwork"],
        "--mount", f"type=volume,source={names['appDataVolume']},target=/data"
        + (",volume-nocopy" if spec.get("requirePersistenceInitialization") else ""),
        *[
            value
            for mount in spec.get("readOnlyMounts", [])
            for value in (
                "--mount",
                f"type=bind,source={mount['source']},target={mount['target']},readonly",
            )
        ],
        *_docker_labels({
            **_owner_labels(spec, "auth-app"),
            f"{_AUTH_LABEL_PREFIX}.spec-sha256": spec["specSha256"],
            **(
                {f"{_AUTH_LABEL_PREFIX}.operation-id": state["operationId"]}
                if spec.get("requirePersistenceInitialization") else {}
            ),
        }),
        *_auth_environment(spec),
        spec["image"],
    ]
    if spec.get("enrollmentProfile"):
        app = _start_enrollment_app(docker, spec, state)
    elif spec.get("requirePersistenceInitialization"):
        _journal(state, "app-container-create-intent")
        _safe_state_write(spec, state)
        cid = _maintenance_run(docker, ["create", "--pull", "never", *app_args]).stdout.strip()
        if not _MAINTENANCE_CONTAINER_ID.fullmatch(cid):
            raise DeploymentKitError("The created Auth runtime container identity is unavailable.")
        app = _maintenance_inspect(docker, "container", cid)
        if (
            not isinstance(app, dict)
            or app.get("Id") != cid
            or app.get("Name") != "/" + names["appContainer"]
            or not isinstance(app.get("Config"), dict)
            or not _labels_match(
                app.get("Config", {}).get("Labels"),
                {**_owner_labels(spec, "auth-app"), f"{_AUTH_LABEL_PREFIX}.operation-id": state["operationId"]},
            )
        ):
            raise DeploymentKitError("The created Auth runtime container identity is ambiguous.")
        state["resourceIds"]["appContainer"] = cid
        _journal(state, "app-container-created")
        _safe_state_write(spec, state)
        state["dockerReadOnlyMountSources"] = _validate_initialized_runtime_container(spec, cid, app)
        _safe_state_write(spec, state)
        _maintenance_run(docker, ["network", "connect", names["appNetwork"], cid])
        _verify_caddy_peer(docker, spec, state)
        state["persistence"]["runtimeStartIntent"] = True
        _journal(state, "app-container-start-intent")
        _safe_state_write(spec, state)
        _maintenance_run(docker, ["start", cid])
    else:
        _run(docker, ["run", "-d", *app_args])
        app = _container(docker, names["appContainer"])
        state["resourceIds"]["appContainer"] = app["Id"]
        state["dockerReadOnlyMountSources"] = _docker_read_only_mount_sources(app, spec)
    _journal(state, "app-container-started")
    _safe_state_write(spec, state)
    if not spec.get("requirePersistenceInitialization"):
        _run(docker, ["network", "connect", names["appNetwork"], names["appContainer"]])
    _verify_caddy_peer(docker, spec, state)

    thumbprint, _ = _export_ca_root(docker, spec, state)
    state["resourceIds"]["caddyNetworkPeer"] = spec["caddyPeerIp"]
    _journal(state, "ca-root-exported")
    _safe_state_write(spec, state)
    health_status = _wait_for_https(spec)
    state["lifecycle"] = "active"
    drift, _ = _inspect_status(spec, state)
    if drift:
        state["lifecycle"] = "provisioning"
        state["drift"] = drift
        _safe_state_write(spec, state)
        raise DeploymentKitError(
            "Local HTTPS Auth failed full post-start identity verification; runtime remains recoverable."
        )
    if spec.get("enrollmentProfile"):
        state["persistence"]["lifecycle"] = "capture-ready"
    elif spec.get("requirePersistenceInitialization"):
        state["persistence"]["keyEntries"] = _read_key_entries(
            spec, state, frozenset({state["resourceIds"]["appContainer"]})
        )
    state["lifecycle"] = "active"
    state["healthStatus"] = health_status
    state["readyAt"] = datetime.now(timezone.utc).isoformat()
    _journal(state, "ready")
    _safe_state_write(spec, state)
    return {
        "state": "capture-ready" if spec.get("enrollmentPhase") == "capture" else "ready",
        "mutated": True,
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        "caddyPeerIp": spec["caddyPeerIp"],
        "caddyImage": CADDY_IMAGE,
        "appContainerId": app["Id"],
        "caddyContainerId": caddy["Id"],
        "caThumbprint": thumbprint,
        "healthStatus": health_status,
        "trustStoreChanged": False,
    }


def _replace_capture_runtime(
    docker: str, spec: dict[str, Any], state: dict[str, Any], plan: dict[str, Any]
) -> dict[str, Any]:
    if (spec["enrollmentPhase"] != "serve" or state["enrollmentPhase"] != "capture"
            or _enrollment_runtime_scope(spec) != state.get("enrollmentRuntimeScope")
            or plan["materialSnapshot"] != snapshot_material(spec)):
        raise DeploymentKitError("Normal serving plan differs from the reviewed capture runtime.")
    capture_spec = {**spec, "enrollmentPhase": "capture", "healthPath": "/health",
                    "specSha256": state["specSha256"]}
    drift, _ = _inspect_status(capture_spec, {**state, "lifecycle": "active"}, stopped_capture=True)
    if set(drift) != {"app-container-not-running"}:
        raise DeploymentKitError("Capture runtime or Caddy identity changed before serving transition.")
    _verify_caddy_peer(docker, spec, state)
    old = _enrollment_app(docker, spec, state)
    if old["State"]["Running"] or old["State"].get("Status") != "exited":
        raise DeploymentKitError("Exact capture runtime is not stopped.")
    state["lifecycle"] = "serving-transition"
    _journal(state, "serving-transition-intent")
    _safe_state_write(spec, state)
    allowed = {old["Id"]: _enrollment_access("capture")}
    _run_enrollment_job(docker, spec, state, "compatibilityArgs", allowed=allowed)
    if _enrollment_app(docker, spec, state)["State"]["Running"]:
        raise DeploymentKitError("Exact capture runtime restarted.")
    _maintenance_run(docker, ["rm", old["Id"]])
    if _maintenance_inspect(docker, "container", old["Id"]) is not None:
        raise DeploymentKitError("Exact stopped capture runtime was not removed.")
    state.update(enrollmentPhase="serve", specSha256=spec["specSha256"], healthPath=spec["healthPath"])
    state["resourceIds"].pop("appContainer")
    _safe_state_write(spec, state)
    app = _start_enrollment_app(docker, spec, state)
    health_status = _wait_for_https(spec)
    drift, _ = _inspect_status(spec, {**state, "lifecycle": "active"})
    if drift:
        raise DeploymentKitError("Protected normal serving identity changed; preserve state.")
    state["lifecycle"] = "active"
    state["healthStatus"] = health_status
    _journal(state, "enrolled-serving")
    _safe_state_write(spec, state)
    return {"state": "ready", "mutated": True, "appContainerId": app["Id"], "healthStatus": health_status}


def _cleanup_partial_apply(docker: str, spec: dict[str, Any], state: dict[str, Any]) -> None:
    resource_ids = state.get("resourceIds", {})
    for key, name_key, component in (
        ("appContainer", "appContainerName", "auth-app"),
        ("caddyContainer", "caddyContainerName", "caddy"),
    ):
        name = state.get(name_key)
        if not name:
            continue
        container = _inspect(docker, "container", name)
        if container is None:
            continue
        if (
            container.get("Id") != resource_ids.get(key)
            or not _labels_match(container.get("Config", {}).get("Labels"), _owner_labels(spec, component))
        ):
            raise DeploymentKitError(
                f"Refusing partial cleanup of an ambiguous local HTTPS Auth {component} container."
            )
        _run(docker, ["rm", "-f", name])

    for key, name_key, component in (
        ("egressNetwork", "egressNetworkName", "network-egress"),
        ("appNetwork", "appNetworkName", "network-app"),
        ("ingressNetwork", "ingressNetworkName", "network-ingress"),
    ):
        name = state.get(name_key)
        if not name:
            continue
        network = _inspect(docker, "network", name)
        if network is None:
            continue
        if (
            network.get("Id") != resource_ids.get(key)
            or not _labels_match(network.get("Labels"), _network_labels(spec, component.removeprefix("network-")))
            or network.get("Containers")
        ):
            raise DeploymentKitError(
                f"Refusing partial cleanup of an ambiguous local HTTPS Auth network {name}."
            )
        _run(docker, ["network", "rm", name])

    for key, name_key, component in (
        ("caddyDataVolume", "caddyDataVolumeName", "caddy-data"),
        ("caddyConfigVolume", "caddyConfigVolumeName", "caddy-config"),
    ):
        name = state.get(name_key)
        if not name:
            continue
        volume = _inspect(docker, "volume", name)
        if volume is None:
            continue
        if (
            _volume_id(volume) != resource_ids.get(key)
            or not _labels_match(volume.get("Labels"), _owner_labels(spec, component))
        ):
            raise DeploymentKitError(
                f"Refusing partial cleanup of an ambiguous local HTTPS Auth {component} volume."
            )
        _run(docker, ["volume", "rm", name])


def apply_local_https_auth(plan: dict[str, Any]) -> dict[str, Any]:
    spec = plan.get("spec") if isinstance(plan, dict) else None
    if not isinstance(spec, dict):
        return _apply_local_https_auth_unlocked(plan)
    try:
        with _lifecycle_lock(spec):
            try:
                return _apply_local_https_auth_unlocked(plan)
            except (DeploymentKitError, OSError, subprocess.SubprocessError) as error:
                state = _load_state(spec)
                if isinstance(state, dict) and state.get("lifecycle") in {"provisioning", "partial"}:
                    state["lifecycle"] = "blocked"
                    state["cleanup"] = "required"
                    state["cleanupError"] = str(error)
                    _safe_state_write(spec, state)
                raise error
    except _LifecycleLockContention:
        raise


def _certificate_identity(text: str) -> tuple[str | None, str | None]:
    try:
        if text.count("-----BEGIN CERTIFICATE-----") != 1 or "PRIVATE KEY" in text:
            return None, None
        der = ssl.PEM_cert_to_DER_cert(text)
    except (UnicodeError, ValueError):
        return None, None
    return hashlib.sha1(der).hexdigest().upper(), hashlib.sha256(der).hexdigest()


def _certificate_thumbprint(path: Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        return _certificate_identity(path.read_text(encoding="ascii"))
    except (OSError, UnicodeError):
        return None, None


def _powershell_stderr_has_error(stderr: str) -> bool:
    text = stderr.strip()
    if not text:
        return False
    if not text.startswith("#< CLIXML"):
        return True
    try:
        root = ET.fromstring(text.removeprefix("#< CLIXML").strip())
    except ET.ParseError:
        return True
    namespace = "{http://schemas.microsoft.com/powershell/2004/04}"
    return root.tag != namespace + "Objs" or not len(root) or any(
        item.tag != namespace + "Obj" or item.get("S") != "progress" for item in root
    )


def _powershell(script: str) -> str:
    _require_supported_host()
    executable = shutil.which("powershell.exe")
    if not executable:
        raise DeploymentKitError("Windows PowerShell is unavailable from this WSL2 Ubuntu session.")
    guarded = (
        "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
        "try { & { " + script + " } } "
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    encoded = base64.b64encode(guarded.encode("utf-16le")).decode("ascii")
    try:
        completed = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DeploymentKitError("Windows CurrentUser certificate operation could not run.") from error
    if completed.returncode != 0 or _powershell_stderr_has_error(completed.stderr):
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError("Windows CurrentUser certificate operation failed" + (f": {detail}" if detail else "."))
    return completed.stdout.strip()


def _windows_path(path: Path) -> str:
    executable = shutil.which("wslpath")
    if not executable:
        raise DeploymentKitError("wslpath is required to address the public CA root from Windows PowerShell.")
    completed = subprocess.run(
        [executable, "-w", str(path)],
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        detail = (completed.stderr or completed.stdout).strip()
        raise DeploymentKitError("Cannot resolve the public CA root's Windows path" + (f": {detail}" if detail else "."))
    return completed.stdout.strip().replace("'", "''")


def _windows_trust_observation(thumbprint: str) -> dict[str, Any]:
    if not isinstance(thumbprint, str) or not re.fullmatch(r"[A-F0-9]{40}", thumbprint):
        raise DeploymentKitError("The recorded local HTTPS Auth CA thumbprint is invalid.")
    path = f"Cert:\\CurrentUser\\Root\\{thumbprint}"
    output = _powershell(
        "$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent(); "
        "$profile = [Environment]::GetFolderPath('UserProfile'); "
        "$boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop)."
        "LastBootUpTime.ToUniversalTime().Ticks; "
        "$null = Get-Item -LiteralPath 'Cert:\\CurrentUser\\Root' -ErrorAction Stop; "
        "$item = $null; "
        f"try {{ $item = Get-Item -LiteralPath '{path}' -ErrorAction Stop }} "
        "catch [System.Management.Automation.ItemNotFoundException] { }; "
        "$der = if ($null -eq $item) { $null } else { [Convert]::ToBase64String($item.RawData) }; "
        "@{ sid = $identity.User.Value; profile = $profile; boot = $boot; der = $der } | "
        "ConvertTo-Json -Compress"
    )
    try:
        value = json.loads(output)
        sid = value["sid"]
        profile = value["profile"]
        boot = value["boot"]
        encoded = value["der"]
        if (
            not isinstance(sid, str) or not re.fullmatch(r"S-1-(?:[0-9]+-)*[0-9]+", sid)
            or not isinstance(profile, str) or not profile
            or not isinstance(boot, int) or isinstance(boot, bool) or boot <= 0
            or (encoded is not None and not isinstance(encoded, str))
        ):
            raise ValueError("invalid Windows identity or certificate evidence")
        der = base64.b64decode(encoded, validate=True) if encoded is not None else None
        if der == b"":
            raise ValueError("empty Windows certificate")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise DeploymentKitError("Windows returned invalid CurrentUser Root inspection evidence.") from error
    return {
        "sid": sid,
        "profile": profile,
        "profileSha256": hashlib.sha256(profile.casefold().encode("utf-8")).hexdigest(),
        "boot": boot,
        "thumbprint": hashlib.sha1(der).hexdigest().upper() if der is not None else None,
        "sha256": hashlib.sha256(der).hexdigest() if der is not None else None,
    }


def local_https_auth_trust_status(spec: dict[str, Any]) -> dict[str, Any]:
    if not _load_state(spec):
        return {"state": "not-configured", "mutated": False}
    with _lifecycle_observation_lock(spec) as acquired:
        if not acquired:
            return {
                "state": "in-progress",
                "mutated": False,
                "nextAction": "Wait for the lifecycle operation or reconcile the missing lifecycle lock.",
            }
        return _local_https_auth_trust_status_unlocked(spec)


def _local_https_auth_trust_status_unlocked(spec: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(spec)
    if not state:
        return {"state": "not-configured", "mutated": False}
    expected = state.get("caThumbprint")
    observed, sha256 = _certificate_thumbprint(_root_certificate_file(spec))
    if not expected:
        return {
            "state": "stale",
            "certificateState": "missing",
            "expectedThumbprint": None,
            "observedThumbprint": observed,
            "mutated": False,
            "nextAction": "Inspect the exact app-scoped CA volume and state before any trust operation.",
        }
    found = _windows_trust_observation(expected)
    certificate_valid = observed == expected and bool(sha256) and sha256 == state.get("caSha256")
    if found["thumbprint"] is None:
        store_state = "not-installed"
    elif found["thumbprint"] == expected and found["sha256"] == state.get("caSha256"):
        store_state = "trusted" if certificate_valid else "stale-trusted"
    else:
        raise DeploymentKitError("The exact Windows CurrentUser root does not match the recorded certificate identity.")
    ownership = state.get("trustOwnership")
    saved_sid = state.get("trustUserSid")
    saved_profile = state.get("trustProfileSha256")
    if ownership not in {"uninstalled", "installing", "removing", "project", "external"}:
        status = "ownership-unknown"
    elif saved_sid is None and saved_profile is not None:
        status = "ownership-unknown"
    elif saved_sid is not None and (
        saved_sid != found["sid"] or saved_profile != found["profileSha256"]
    ):
        status = "user-mismatch"
    elif ownership in {"installing", "removing"}:
        status = ownership
    elif ownership == "project" and (not saved_sid or not saved_profile):
        status = "ownership-unknown"
    else:
        status = store_state
    latest = _load_state(spec)
    if latest != state:
        status = "in-progress"
    return {
        "state": status,
        "storeState": store_state,
        "trustOwnership": ownership,
        "certificateState": "valid" if certificate_valid else "stale",
        "thumbprint": expected,
        "sha256": state.get("caSha256"),
        "observedThumbprint": observed,
        "certificatePath": str(_root_certificate_file(spec)),
        "store": "Windows CurrentUser Root",
        "windowsUserSid": found["sid"],
        "nextAction": (
            "Inspect the exact certificate, Windows user and interrupted trust operation before reconciliation."
            if status in {"installing", "removing", "ownership-unknown", "user-mismatch", "in-progress"}
            else None
        ),
        "mutated": False,
    }


def _run_windows_trust_import(
    spec: dict[str, Any], state: dict[str, Any], path: str, expected: str,
    observation: dict[str, Any],
) -> str:
    expected_sha256 = state["caSha256"]
    expected_profile = observation["profile"].replace("'", "''")
    attempt = uuid.uuid4().hex
    receipt_path = _windows_path(_state_root(spec)) + f"\\trust-import-{attempt}.receipt"
    script = (
        "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
        "try { "
        "$i = [System.Security.Principal.WindowsIdentity]::GetCurrent(); "
        "$p = [System.Diagnostics.Process]::GetCurrentProcess(); "
        "$creation = (Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p.Id) "
        "-ErrorAction Stop).CreationDate.ToUniversalTime().Ticks; "
        "$boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop)."
        "LastBootUpTime.ToUniversalTime().Ticks; "
        "[Console]::Out.WriteLine((@{ sid=$i.User.Value; pid=$p.Id; "
        "start=$creation; boot=$boot } | ConvertTo-Json -Compress)); "
        "[Console]::Out.Flush(); "
        "if ([Console]::In.ReadLine() -ne 'START') { exit 2 }; "
        f"if ($i.User.Value -ne '{observation['sid']}') {{ throw 'Windows user changed' }}; "
        f"if ([Environment]::GetFolderPath('UserProfile') -ne '{expected_profile}') "
        "{ throw 'Windows profile changed' }; "
        f"$candidate = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2('{path}'); "
        "$sha = [BitConverter]::ToString([System.Security.Cryptography.SHA256]::Create()."
        "ComputeHash($candidate.RawData)).Replace('-', '').ToLowerInvariant(); "
        f"if ($candidate.Thumbprint -ne '{expected}' -or $sha -ne '{expected_sha256}') "
        "{ throw 'Certificate identity changed before import' }; "
        "$temp = [IO.Path]::Combine([IO.Path]::GetTempPath(), "
        "('project-forge-ca-' + [Guid]::NewGuid().ToString('N') + '.cer')); "
        "$file = [IO.File]::Open($temp, [IO.FileMode]::CreateNew, "
        "[IO.FileAccess]::Write, [IO.FileShare]::None); "
        "try { "
        "try { $file.Write($candidate.RawData, 0, $candidate.RawData.Length); $file.Flush($true) } "
        "finally { $file.Dispose() }; "
        "$file = [IO.File]::Open($temp, [IO.FileMode]::Open, "
        "[IO.FileAccess]::Read, [IO.FileShare]::Read); "
        "try { "
        "$stagedSha = [BitConverter]::ToString([System.Security.Cryptography.SHA256]::Create()."
        "ComputeHash($file)).Replace('-', '').ToLowerInvariant(); "
        f"if ($stagedSha -ne '{expected_sha256}') {{ throw 'Staged certificate identity changed' }}; "
        f"if (Test-Path -LiteralPath 'Cert:\\CurrentUser\\Root\\{expected}') "
        "{ throw 'Exact root is already present before import' }; "
        "$imported = Import-Certificate -FilePath $temp "
        "-CertStoreLocation 'Cert:\\CurrentUser\\Root' -ErrorAction Stop "
        "} finally { $file.Dispose() } "
        "} finally { Remove-Item -LiteralPath $temp -ErrorAction Stop }; "
        f"if ($null -eq $imported -or $imported.Thumbprint -ne '{expected}') "
        "{ throw 'Windows import returned an unexpected certificate' }; "
        f"$receipt = '{attempt}:' + $p.Id + ':' + $creation + ':' + $boot "
        f"+ ':{expected}:{expected_sha256}:' + $i.User.Value + ':{observation['profileSha256']}'; "
        f"$file = [IO.File]::Open('{receipt_path}', [IO.FileMode]::CreateNew, "
        "[IO.FileAccess]::Write, [IO.FileShare]::None); "
        "try { $data = [Text.Encoding]::ASCII.GetBytes($receipt); "
        "$file.Write($data, 0, $data.Length); $file.Flush($true) } finally { $file.Dispose() }; "
        "[Console]::Out.WriteLine('PF_IMPORTED:' + $imported.Thumbprint); "
        "[Console]::Out.Flush() "
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); "
        "[Console]::Out.WriteLine('PF_FAILED'); [Console]::Out.Flush(); exit 1 }"
    )
    return _run_windows_trust_process(
        spec, state, observation, script, "PF_IMPORTED:", "import", attempt=attempt,
    )


def _run_windows_trust_process(
    spec: dict[str, Any], state: dict[str, Any], observation: dict[str, Any],
    script: str, success_prefix: str, operation: str, *, attempt: str | None = None,
) -> str:
    executable = shutil.which("powershell.exe")
    if not executable:
        raise DeploymentKitError("Windows PowerShell is unavailable from this WSL2 Ubuntu session.")
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    try:
        process = subprocess.Popen(
            [executable, "-NoProfile", "-EncodedCommand", encoded],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as error:
        raise DeploymentKitError(f"Windows trust {operation} could not start; reconciliation is required.") from error
    assert process.stdin is not None and process.stdout is not None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            if not selector.select(timeout=30):
                raise DeploymentKitError(f"Windows trust {operation} did not establish its process identity; reconciliation is required.")
        line = process.stdout.readline()
        try:
            identity = json.loads(line)
            pid = identity["pid"]
            start = identity["start"]
            if (
                identity["sid"] != observation["sid"] or identity["boot"] != observation["boot"]
                or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
                or not isinstance(start, int) or isinstance(start, bool) or start <= 0
            ):
                raise ValueError("unexpected Windows process identity")
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise DeploymentKitError(f"Windows trust {operation} process identity is unavailable; reconciliation is required.") from error
        state["trustOperation"] = {
            "phase": "started", "boot": observation["boot"], "pid": pid, "start": start,
        }
        if attempt is not None:
            state["trustOperation"]["importAttempt"] = attempt
        _safe_state_write(spec, state)
        process.stdin.write("START\n")
        process.stdin.flush()
        process.stdin.close()
        process.stdin = None
        try:
            stdout, stderr = process.communicate(timeout=180)
        except subprocess.TimeoutExpired as error:
            raise DeploymentKitError(
                f"Windows trust {operation} timed out; its process and consent dialog must be reconciled before retry."
            ) from error
        lines = stdout.splitlines()
        completed = (
            process.returncode == 0 and sum(line.startswith(success_prefix) for line in lines) == 1
        ) or (process.returncode == 1 and lines.count("PF_FAILED") == 1)
        if completed:
            state["trustOperation"]["phase"] = "finished"
            _safe_state_write(spec, state)
        if process.returncode != 0 or _powershell_stderr_has_error(stderr):
            detail = stderr.strip()
            raise DeploymentKitError(
                f"Windows trust {operation} failed or was cancelled; reconciliation is required"
                + (f": {detail}" if detail else ".")
            )
        results = [line.removeprefix(success_prefix).strip().replace(" ", "").upper()
                   for line in lines if line.startswith(success_prefix)]
        if len(results) != 1 or not results[0]:
            raise DeploymentKitError(f"Windows trust {operation} returned no unambiguous result; reconciliation is required.")
        return results[0]
    except (OSError, subprocess.SubprocessError) as error:
        raise DeploymentKitError(
            f"Windows trust {operation} communication failed; its process must be reconciled before retry."
        ) from error
    finally:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError as error:
                raise DeploymentKitError(
                    f"Windows trust {operation} communication failed; its process must be reconciled before retry."
                ) from error


def _install_local_https_auth_trust_unlocked(spec: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(spec)
    if not state or state.get("lifecycle") != "active":
        raise DeploymentKitError("A ready local HTTPS Auth runtime is required before installing its CA root.")
    trust = _local_https_auth_trust_status_unlocked(spec)
    if trust["state"] == "trusted":
        raise DeploymentKitError("The exact local HTTPS Auth CA root is already installed.")
    if trust["state"] != "not-installed" or trust.get("certificateState") != "valid":
        raise DeploymentKitError("The local HTTPS Auth CA root is stale; reconcile its exact recorded thumbprint first.")
    path = _windows_path(_root_certificate_file(spec))
    expected = state["caThumbprint"]
    observation = _windows_trust_observation(expected)
    if observation["thumbprint"] is not None or (
        state.get("trustUserSid") is not None and (
            state["trustUserSid"] != observation["sid"]
            or state.get("trustProfileSha256") != observation["profileSha256"]
        )
    ):
        raise DeploymentKitError("The Windows user or exact CurrentUser root changed before trust installation.")
    state["trustOwnership"] = "installing"
    state["trustUserSid"] = observation["sid"]
    state["trustProfileSha256"] = observation["profileSha256"]
    state.pop("trustRecovery", None)
    state["trustOperation"] = {"phase": "starting", "boot": observation["boot"]}
    _safe_state_write(spec, state)
    imported = _run_windows_trust_import(spec, state, path, expected, observation)
    if imported != expected:
        raise DeploymentKitError(
            "Windows returned a different imported certificate thumbprint; preserve the store and reconcile."
        )
    result = _windows_trust_observation(expected)
    if (
        result["sid"] != observation["sid"]
        or result["profileSha256"] != observation["profileSha256"]
        or result["thumbprint"] != expected
        or result["sha256"] != state.get("caSha256")
    ):
        raise DeploymentKitError("The exact local HTTPS Auth root was imported but did not verify in CurrentUser Root.")
    state["trustOwnership"] = "project"
    state.pop("trustOperation", None)
    _safe_state_write(spec, state)
    return {**_local_https_auth_trust_status_unlocked(spec), "mutated": True}


def _remove_windows_trust_exact(
    spec: dict[str, Any], state: dict[str, Any], exact: str, expected_sha256: str, sid: str, profile: str,
) -> dict[str, Any]:
    if (
        not isinstance(sid, str) or not re.fullmatch(r"S-1-(?:[0-9]+-)*[0-9]+", sid)
        or not isinstance(profile, str) or not re.fullmatch(r"[a-f0-9]{64}", profile)
        or not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
    ):
        raise DeploymentKitError("The trust owner or recorded certificate identity requires reconciliation.")
    observed = _windows_trust_observation(exact)
    if observed["sid"] != sid or observed["profileSha256"] != profile:
        raise DeploymentKitError("The Windows CurrentUser profile differs from the recorded trust owner.")
    if observed["thumbprint"] is not None and (
        observed["thumbprint"] != exact or observed["sha256"] != expected_sha256
    ):
        raise DeploymentKitError("The CurrentUser root does not match the recorded certificate identity.")
    if observed["thumbprint"] is None:
        return {"state": "not-installed", "thumbprint": exact, "store": "Windows CurrentUser Root", "mutated": False}
    state["trustRemovalPreviousOwnership"] = "project" if state.get("trustOwnership") == "project" else "external"
    state["trustOwnership"] = "removing"
    state["trustUserSid"] = sid
    state["trustProfileSha256"] = profile
    state.pop("trustRecovery", None)
    state["trustOperation"] = {"phase": "starting", "boot": observed["boot"]}
    _safe_state_write(spec, state)
    path = f"Cert:\\CurrentUser\\Root\\{exact}"
    expected_profile = observed["profile"].replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
        "try { "
        "$i = [System.Security.Principal.WindowsIdentity]::GetCurrent(); "
        "$p = [System.Diagnostics.Process]::GetCurrentProcess(); "
        "$creation = (Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p.Id) "
        "-ErrorAction Stop).CreationDate.ToUniversalTime().Ticks; "
        "$boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop)."
        "LastBootUpTime.ToUniversalTime().Ticks; "
        "[Console]::Out.WriteLine((@{ sid=$i.User.Value; pid=$p.Id; "
        "start=$creation; boot=$boot } | ConvertTo-Json -Compress)); "
        "[Console]::Out.Flush(); "
        "if ([Console]::In.ReadLine() -ne 'START') { exit 2 }; "
        f"if ([System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value -ne '{sid}') "
        "{ throw 'Windows user changed' }; "
        f"if ([Environment]::GetFolderPath('UserProfile') -ne '{expected_profile}') "
        "{ throw 'Windows profile changed' }; "
        "$item = $null; "
        f"try {{ $item = Get-Item -LiteralPath '{path}' -ErrorAction Stop }} "
        "catch [System.Management.Automation.ItemNotFoundException] { }; "
        "if ($null -eq $item) { $result = 'ABSENT' } else { "
        "$sha = [BitConverter]::ToString([System.Security.Cryptography.SHA256]::Create()."
        "ComputeHash($item.RawData)).Replace('-', '').ToLowerInvariant(); "
        f"if ($sha -ne '{expected_sha256}') {{ throw 'Certificate identity changed' }}; "
        "Remove-Item -LiteralPath $item.PSPath -ErrorAction Stop; $result = 'REMOVED' }; "
        "[Console]::Out.WriteLine('PF_REMOVAL:' + $result); [Console]::Out.Flush() "
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); "
        "[Console]::Out.WriteLine('PF_FAILED'); [Console]::Out.Flush(); exit 1 }"
    )
    result = _run_windows_trust_process(spec, state, observed, script, "PF_REMOVAL:", "removal")
    if result not in {"ABSENT", "REMOVED"}:
        raise DeploymentKitError("Windows returned an unexpected result while removing the exact CA root.")
    verified = _windows_trust_observation(exact)
    if verified["sid"] != sid or verified["profileSha256"] != profile or verified["thumbprint"] is not None:
        raise DeploymentKitError("The exact local HTTPS Auth CA thumbprint remains in Windows CurrentUser Root.")
    return {
        "state": "not-installed",
        "thumbprint": exact,
        "store": "Windows CurrentUser Root",
        "mutated": result == "REMOVED",
    }


def _remove_local_https_auth_trust_unlocked(spec: dict[str, Any], thumbprint: str) -> dict[str, Any]:
    state = _load_state(spec)
    if not state or not isinstance(thumbprint, str) or thumbprint.replace(":", "").replace(" ", "").upper() != state.get("caThumbprint"):
        raise DeploymentKitError("Trust removal requires the exact recorded local HTTPS Auth CA thumbprint.")
    if state.get("trustOwnership") != "project":
        raise DeploymentKitError("Refusing to remove an unowned or uncertain CurrentUser CA root.")
    exact, sha256 = state.get("caThumbprint"), state.get("caSha256")
    sid, profile = state.get("trustUserSid"), state.get("trustProfileSha256")
    if not isinstance(exact, str) or not isinstance(sha256, str) or not isinstance(sid, str) or not isinstance(profile, str):
        raise DeploymentKitError("The trust owner or recorded certificate identity requires reconciliation.")
    return _remove_windows_trust_exact(
        spec, state, exact, sha256, sid, profile,
    )


def _windows_process_is_running(pid: int, start: int) -> bool:
    if (
        not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
        or not isinstance(start, int) or isinstance(start, bool) or start <= 0
    ):
        raise DeploymentKitError("The recorded Windows trust process identity is invalid.")
    output = _powershell(
        f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction Stop; "
        "if ($null -eq $p) { 'ABSENT' } else { $p.CreationDate.ToUniversalTime().Ticks }"
    )
    if output == "ABSENT":
        return False
    if not output.isascii() or not output.isdigit():
        raise DeploymentKitError("Windows trust process liveness could not be established.")
    return int(output) == start


def _verify_completed_trust_import(
    spec: dict[str, Any], state: dict[str, Any], observation: dict[str, Any],
) -> None:
    operation = state.get("trustOperation")
    attempt = operation.get("importAttempt") if isinstance(operation, dict) else None
    if (
        state.get("trustOwnership") != "installing"
        or not isinstance(operation, dict) or operation.get("phase") not in {"started", "finished"}
        or not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)
        or operation.get("boot") != observation["boot"]
        or state.get("trustUserSid") != observation["sid"]
        or state.get("trustProfileSha256") != observation["profileSha256"]
        or observation["thumbprint"] != state["caThumbprint"]
        or observation["sha256"] != state["caSha256"]
    ):
        raise DeploymentKitError("No exact completed Windows CA import is eligible for binding.")
    if _windows_process_is_running(operation.get("pid"), operation.get("start")):
        raise DeploymentKitError("The recorded Windows CA import is still running.")
    expected = ":".join(map(str, (
        attempt, operation["pid"], operation["start"], operation["boot"],
        state["caThumbprint"], state["caSha256"], observation["sid"], observation["profileSha256"],
    ))).encode("ascii")
    root = _open_state_root(spec, create=False)
    if root is None:
        raise DeploymentKitError("The Windows CA import receipt directory is missing.")
    try:
        try:
            fd = os.open(f"trust-import-{attempt}.receipt",
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    raise DeploymentKitError("The Windows CA import receipt is not an owned regular file.")
                if handle.read(len(expected) + 1) != expected:
                    raise DeploymentKitError("The Windows CA import receipt does not match the recorded operation.")
        except OSError as error:
            raise DeploymentKitError("The exact Windows CA import receipt could not be read.") from error
    finally:
        os.close(root)


def reconcile_local_https_auth_trust(
    spec: dict[str, Any], *, action: str, thumbprint: str, windows_sid: str,
) -> dict[str, Any]:
    with _lifecycle_lock(spec):
        state = _load_state(spec)
        if not isinstance(state, dict) or state.get("lifecycle") != "active":
            raise DeploymentKitError("An active state-backed local HTTPS Auth runtime is required.")
        expected = state.get("caThumbprint")
        if not isinstance(thumbprint, str) or thumbprint.replace(":", "").replace(" ", "").upper() != expected:
            raise DeploymentKitError("Trust reconciliation requires the exact recorded CA thumbprint.")
        observed, sha256 = _certificate_thumbprint(_root_certificate_file(spec))
        if observed != expected or not sha256 or sha256 != state.get("caSha256"):
            raise DeploymentKitError("The recorded public CA identity is missing or changed; reconciliation is blocked.")
        observation = _windows_trust_observation(expected)
        if windows_sid != observation["sid"]:
            raise DeploymentKitError("The confirmed Windows user SID differs from the current user.")
        if observation["thumbprint"] is not None and (
            observation["thumbprint"] != expected or observation["sha256"] != sha256
        ):
            raise DeploymentKitError("The CurrentUser root differs from the recorded certificate identity.")
        sid = state.get("trustUserSid")
        profile = state.get("trustProfileSha256")
        if sid is not None and (
            sid != observation["sid"] or profile != observation["profileSha256"]
        ):
            raise DeploymentKitError("The current Windows profile differs from the recorded trust user.")
        ownership = state.get("trustOwnership")
        if action == "bind-project":
            if ownership != "project" or sid is not None or profile is not None or observation["thumbprint"] is None:
                raise DeploymentKitError("Only a matching legacy project-owned root can be bound.")
            state["trustUserSid"] = observation["sid"]
            state["trustProfileSha256"] = observation["profileSha256"]
            _safe_state_write(spec, state)
            return {"state": "project-bound", "mutated": True, "thumbprint": expected}
        if ownership == "external" and action == "remove-uncertain":
            if not sid or not profile or observation["thumbprint"] is None:
                raise DeploymentKitError("The exact unowned root and Windows user must be verified before removal.")
            result = _remove_windows_trust_exact(
                spec, state, expected, sha256, observation["sid"], observation["profileSha256"],
            )
            state["trustOwnership"] = "uninstalled"
            state.pop("trustOperation", None)
            state.pop("trustRemovalPreviousOwnership", None)
            _safe_state_write(spec, state)
            return {"state": "uninstalled", "mutated": True, "storeMutated": result["mutated"], "thumbprint": expected}
        if ownership not in {"installing", "removing"}:
            raise DeploymentKitError("Only an interrupted trust operation can be reconciled.")
        if action == "checkpoint":
            state["trustRecovery"] = {
                "sid": observation["sid"], "profileSha256": observation["profileSha256"],
                "boot": observation["boot"],
            }
            _safe_state_write(spec, state)
            return {"state": "restart-required", "mutated": True, "thumbprint": expected}
        operation = state.get("trustOperation")
        boot = operation.get("boot") if isinstance(operation, dict) else None
        pid = operation.get("pid") if isinstance(operation, dict) else None
        start = operation.get("start") if isinstance(operation, dict) else None
        if action == "bind-completed":
            _verify_completed_trust_import(spec, state, observation)
        completed = action == "bind-completed" or (
            isinstance(boot, int) and not isinstance(boot, bool)
            and boot > 0 and observation["boot"] > boot
        )
        if (
            not completed and isinstance(operation, dict) and operation.get("phase") == "finished"
            and boot == observation["boot"] and pid is not None and start is not None
        ):
            completed = not _windows_process_is_running(pid, start)
        if not completed:
            checkpoint = state.get("trustRecovery")
            completed = (
                isinstance(checkpoint, dict)
                and checkpoint.get("sid") == observation["sid"]
                and checkpoint.get("profileSha256") == observation["profileSha256"]
                and isinstance(checkpoint.get("boot"), int)
                and not isinstance(checkpoint["boot"], bool)
                and checkpoint["boot"] > 0
                and observation["boot"] > checkpoint["boot"]
            )
        if not completed:
            raise DeploymentKitError(
                "The prior Windows import may still be running; checkpoint reconciliation and restart Windows before retry."
            )
        if action == "bind-completed":
            new_ownership = "project"
            mutated_store = False
        elif action == "absent":
            if observation["thumbprint"] is not None:
                raise DeploymentKitError("The exact root is present with uncertain ownership; do not retry installation.")
            new_ownership = "uninstalled"
            mutated_store = False
        elif action == "keep-unowned":
            if observation["thumbprint"] is None:
                raise DeploymentKitError("The exact root is absent; use absent reconciliation.")
            new_ownership = "external"
            mutated_store = False
        elif action == "restore-project":
            if (
                ownership != "removing" or state.get("trustRemovalPreviousOwnership") != "project"
                or observation["thumbprint"] is None
            ):
                raise DeploymentKitError("Only a still-present previously project-owned root can be restored.")
            new_ownership = "project"
            mutated_store = False
        elif action == "remove-uncertain":
            if observation["thumbprint"] is None:
                raise DeploymentKitError("The exact root is absent; use absent reconciliation.")
            result = _remove_windows_trust_exact(
                spec, state, expected, sha256, observation["sid"], observation["profileSha256"],
            )
            new_ownership = "uninstalled"
            mutated_store = result["mutated"]
        else:
            raise DeploymentKitError("Unsupported trust reconciliation action.")
        state["trustOwnership"] = new_ownership
        state["trustUserSid"] = observation["sid"]
        state["trustProfileSha256"] = observation["profileSha256"]
        state.pop("trustOperation", None)
        state.pop("trustRecovery", None)
        state.pop("trustRemovalPreviousOwnership", None)
        _safe_state_write(spec, state)
        return {"state": new_ownership, "mutated": True, "storeMutated": mutated_store, "thumbprint": expected}


def install_local_https_auth_trust(spec: dict[str, Any]) -> dict[str, Any]:
    with _lifecycle_lock(spec):
        return _install_local_https_auth_trust_unlocked(spec)


def remove_local_https_auth_trust(spec: dict[str, Any], thumbprint: str) -> dict[str, Any]:
    with _lifecycle_lock(spec):
        result = _remove_local_https_auth_trust_unlocked(spec, thumbprint)
        state = _load_state(spec)
        if isinstance(state, dict):
            state["trustOwnership"] = "uninstalled"
            state.pop("trustOperation", None)
            state.pop("trustRemovalPreviousOwnership", None)
            _safe_state_write(spec, state)
        return result


def _inspect_status(
    spec: dict[str, Any], state: dict[str, Any], *, stopped_capture: bool = False,
    enrollment_attachments: tuple[
        dict[str, dict[str, str]], dict[str, dict[str, bool]], dict[str, tuple[str, str]]
    ] | None = None,
    probe_caddy_content: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    spec["readOnlyMounts"] = state.get("readOnlyMounts", [])
    try:
        current_material = snapshot_material(spec)
    except DeploymentKitError:
        current_material = None
        drift = ["protected-material-missing-or-unsafe"]
    else:
        drift = []
        if state.get("materialSnapshot") and current_material != state.get("materialSnapshot"):
            drift.append("protected-material-rotated-or-replaced")
    docker = _docker()
    if state.get("dockerEngineId") and _docker_engine_identity(docker) != state["dockerEngineId"]:
        drift.append("docker-engine-or-context-changed")
    names = _resource_names(spec)
    resources = _resource_snapshot(docker, spec)
    if isinstance(state.get("persistence"), dict) and not stopped_capture:
        try:
            _validate_verified_persistence_handoff(spec, state, resources)
        except DeploymentKitError:
            drift.append("persistence-identity-or-state-drift")
    if spec.get("enrollmentProfile"):
        try:
            volumes = _enrollment_volumes(docker, spec, state)
            app = _enrollment_app(docker, spec, state)
            _assert_enrollment_attachments(docker, *(enrollment_attachments or (
                volumes, {app["Id"]: _enrollment_access(state["enrollmentPhase"])},
            )))
        except DeploymentKitError:
            drift.append("protected-enrollment-custody-drift")
    # Preserve protected-material findings from the preflight above.
    observed: dict[str, Any] = {}
    if state.get("lifecycle") == "removed":
        for kind in ("containers", "networks"):
            for name, value in resources[kind].items():
                if value is not None:
                    drift.append(f"unexpected-{kind}-{name}")
        if resources["volumes"]["caddyDataVolume"] is not None:
            drift.append("caddy-ca-volume-still-exists")
        if resources["volumes"]["caddyConfigVolume"] is not None:
            drift.append("caddy-config-volume-still-exists")
        data_volume = resources["volumes"]["appDataVolume"]
        if data_volume is None or not _labels_match(data_volume.get("Labels"), _owner_labels(spec, "app-data")):
            drift.append("preserved-app-data-volume-missing-or-unowned")
        elif _volume_id(data_volume) != state.get("resourceIds", {}).get("appDataVolume"):
            drift.append("preserved-app-data-volume-identity-changed")
        return drift, {"resources": "removed", "dataPreserved": not drift}
    if state.get("lifecycle") != "active":
        return [], {"resources": "incomplete", "lifecycle": state.get("lifecycle")}

    caddy = resources["containers"]["caddyContainer"]
    app = resources["containers"]["appContainer"]
    if caddy is None or app is None:
        drift.append("container-missing")
    else:
        caddy_id = caddy.get("Id")
        app_id = app.get("Id")
        observed.update({"caddyContainerId": caddy_id, "appContainerId": app_id})
        caddy_config = caddy.get("Config", {})
        app_config = app.get("Config", {})
        if caddy_id != state.get("resourceIds", {}).get("caddyContainer"):
            drift.append("caddy-container-identity-changed")
        if app_id != state.get("resourceIds", {}).get("appContainer"):
            drift.append("app-container-identity-changed")
        if caddy_config.get("Image") != CADDY_IMAGE or not _labels_match(caddy_config.get("Labels"), _owner_labels(spec, "caddy")):
            drift.append("caddy-image-or-ownership-drift")
        if app_config.get("Image") != spec["image"] or not _labels_match(app_config.get("Labels"), _owner_labels(spec, "auth-app")):
            drift.append("app-image-or-ownership-drift")
        caddy_restart = caddy.get("HostConfig", {}).get("RestartPolicy", {}).get("Name")
        app_restart = app.get("HostConfig", {}).get("RestartPolicy", {}).get("Name")
        if caddy_restart != "no":
            drift.append("caddy-automatic-restart-policy-drift")
        if app_restart != "no":
            drift.append("app-automatic-restart-policy-drift")
        if not caddy.get("State", {}).get("Running"):
            drift.append("caddy-container-not-running")
        if not app.get("State", {}).get("Running"):
            drift.append("app-container-not-running")
        if app_config.get("User") != _AUTH_UID_GID:
            drift.append("app-user-identity-drift")
        environment = app_config.get("Env", [])
        environment_values: dict[str, str] = {}
        if not isinstance(environment, list):
            drift.append("app-environment-evidence-malformed")
        else:
            for entry in environment:
                if isinstance(entry, str) and "=" in entry:
                    key, value = entry.split("=", 1)
                    environment_values[key] = value
            persistence = state.get("persistence")
            contract = persistence.get("maintenanceContract") if isinstance(persistence, dict) else None
            database_file = contract.get("databaseFile") if isinstance(contract, dict) else None
            database_path = f"/data/{database_file}" if isinstance(database_file, str) else _AUTH_DB_PATH
            expected_environment = {
                "ASPNETCORE_URLS": f"http://0.0.0.0:{state['runtimePort']}",
                "ProjectForge__Authentication__DbPath": database_path,
                "ProjectForge__Authentication__DataProtectionKeysPath": _AUTH_KEYS_PATH,
                "ProjectForge__Authentication__PublicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
                "ProjectForge__Authentication__TrustedProxyIp": state["caddyPeerIp"],
                "ProjectForge__Authentication__Google__ClientSecretFile": state["secretFileContainerPath"],
            }
            if any(environment_values.get(key) != value for key, value in expected_environment.items()):
                drift.append("app-auth-environment-drift")
            if not set(state["environmentVariableNames"]).issubset(environment_values):
                drift.append("app-environment-variable-missing")
            if any(_is_inline_secret_environment_key(key) for key in environment_values):
                drift.append("app-inline-secret-environment-present")
        expected_caddy_ports = {"443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "443"}]}
        if caddy.get("HostConfig", {}).get("PortBindings") != expected_caddy_ports:
            drift.append("caddy-loopback-port-binding-drift")
        app_bindings = app.get("HostConfig", {}).get("PortBindings") or {}
        if not isinstance(app_bindings, dict) or any(app_bindings.values()):
            drift.append("app-host-port-published")
        if caddy.get("HostConfig", {}).get("NetworkMode") != names["ingressNetwork"]:
            drift.append("caddy-primary-network-drift")
        if app.get("HostConfig", {}).get("NetworkMode") != names["egressNetwork"]:
            drift.append("app-primary-egress-network-drift")
        caddy_networks = caddy.get("NetworkSettings", {}).get("Networks", {})
        app_networks = app.get("NetworkSettings", {}).get("Networks", {})
        if set(caddy_networks) != {names["ingressNetwork"], names["appNetwork"]}:
            drift.append("caddy-network-membership-drift")
        if set(app_networks) != {names["egressNetwork"], names["appNetwork"]}:
            drift.append("app-network-membership-drift")
        if caddy.get("State", {}).get("Running") and caddy_networks.get(names["appNetwork"], {}).get("IPAddress") != state.get("caddyPeerIp"):
            drift.append("caddy-physical-peer-drift")
        if caddy_networks.get(names["appNetwork"], {}).get("NetworkID") != state.get("resourceIds", {}).get("appNetwork"):
            drift.append("caddy-app-network-identity-drift")
        caddy_mounts = {
            _mount_signature(item)
            for item in caddy.get("Mounts", [])
        }
        app_mounts = {
            _mount_signature(item)
            for item in app.get("Mounts", [])
        }
        expected_caddy_mounts = {
            ("volume", names["caddyDataVolume"], None, "/data", True),
            ("volume", names["caddyConfigVolume"], None, "/etc/caddy", False),
        }
        if caddy_mounts != expected_caddy_mounts:
            drift.append("caddy-volume-or-config-mount-drift")
        if probe_caddy_content and caddy.get("State", {}).get("Running"):
            runner = _maintenance_run if enrollment_attachments is not None else _run
            target = caddy_id if enrollment_attachments is not None else names["caddyContainer"]
            config = runner(docker, ["exec", target, "cat", "/etc/caddy/Caddyfile"], check=False)
            if config.returncode != 0 or config.stdout != _expected_caddyfile_content(spec):
                drift.append("caddy-config-content-drift")
        expected_app_mounts = {
            ("volume", names["appDataVolume"], None, "/data", True),
        }
        if spec.get("enrollmentProfile"):
            expected_app_mounts.add(("volume", names["controlVolume"], None, "/auth-control",
                                     state.get("enrollmentPhase") == "capture"))
        source_records = state.get("dockerReadOnlyMountSources", {})
        expected_targets = {item["target"] for item in state.get("readOnlyMounts", [])}
        if (
            not isinstance(source_records, dict)
            or set(source_records) != expected_targets
            or any(not isinstance(source, str) or not source for source in source_records.values())
        ):
            drift.append("app-material-mount-source-identity-drift")
            source_records = {}
        expected_app_mounts.update(
            ("bind", None, source_records[item["target"]], item["target"], False)
            for item in state.get("readOnlyMounts", [])
            if item["target"] in source_records
        )
        if app_mounts != expected_app_mounts:
            drift.append("app-volume-or-read-only-material-mount-drift")

    caddy_member = state.get("resourceIds", {}).get("caddyContainer") if (
        caddy and caddy.get("State", {}).get("Running")
    ) else None
    app_member = state.get("resourceIds", {}).get("appContainer") if (
        app and app.get("State", {}).get("Running")
    ) else None
    expected_members = {
        "ingressNetwork": {caddy_member},
        "appNetwork": {caddy_member, app_member},
        "egressNetwork": {app_member},
    }
    for key, members in expected_members.items():
        network = resources["networks"][key]
        if network is None:
            drift.append(f"network-missing-{key}")
            continue
        observed_id = network.get("Id")
        observed[key] = {"id": observed_id, "members": sorted(
            item.get("Name", "") for item in network.get("Containers", {}).values()
        )}
        if observed_id != state.get("resourceIds", {}).get(key):
            drift.append(f"network-identity-changed-{key}")
        expected_component = {
            "ingressNetwork": "network-ingress",
            "appNetwork": "network-app",
            "egressNetwork": "network-egress",
        }[key]
        if not _labels_match(network.get("Labels"), _owner_labels(spec, expected_component)):
            drift.append(f"network-ownership-drift-{key}")
        actual_ids = set(network.get("Containers", {}))
        if actual_ids != {value for value in members if value}:
            drift.append(f"network-membership-drift-{key}")
        config = network.get("IPAM", {}).get("Config", [])
        expected_subnet = state.get("appNetworkSubnets", {}).get(
            {"ingressNetwork": "ingress", "appNetwork": "app", "egressNetwork": "egress"}[key]
        )
        if not config or config[0].get("Subnet") != expected_subnet:
            drift.append(f"network-subnet-drift-{key}")
        if bool(network.get("Internal")) != (key == "appNetwork"):
            drift.append(f"network-internal-flag-drift-{key}")

    for key, component in (
        ("appDataVolume", "app-data"),
        ("caddyDataVolume", "caddy-data"),
        ("caddyConfigVolume", "caddy-config"),
    ):
        volume = resources["volumes"][key]
        if volume is None:
            drift.append(f"volume-missing-{key}")
            continue
        if not _labels_match(volume.get("Labels"), _owner_labels(spec, component)):
            drift.append(f"volume-ownership-drift-{key}")
        if _volume_id(volume) != state.get("resourceIds", {}).get(key):
            drift.append(f"volume-identity-drift-{key}")

    if probe_caddy_content:
        thumbprint, sha256 = _certificate_thumbprint(_root_certificate_file(spec))
        observed["caThumbprint"] = thumbprint
        if not thumbprint or thumbprint != state.get("caThumbprint") or sha256 != state.get("caSha256"):
            drift.append("caddy-ca-root-missing-or-replaced")
    return drift, observed


def local_https_auth_status(spec: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(spec)
    if not state:
        return {"state": "not-configured", "mutated": False, "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN}
    if state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
        spec = {**spec, "enrollmentProfile": True, "enrollmentPhase": state.get("enrollmentPhase")}
        if state.get("lifecycle") in _CUSTODY_INTENTS:
            return {"state": "blocked", "lifecycle": state["lifecycle"], "mutated": False}
        if state.get("lifecycle") == _CUSTODY_STOPPED:
            try:
                docker, spec, state = _load_custody(spec, _CUSTODY_STOPPED)
                _verify_enrolled_custody(docker, spec, state, running=False)
            except DeploymentKitError as error:
                return {"state": "drift", "lifecycle": _CUSTODY_STOPPED, "mutated": False, "drift": [str(error)]}
            return {"state": _CUSTODY_STOPPED, "mutated": False}
        if state.get("lifecycle") != "active":
            return {"state": state["persistence"]["lifecycle"], "lifecycle": state["lifecycle"],
                    "mutated": False}
    drift, observed = _inspect_status(spec, state)
    if state.get("lifecycle") == "removed":
        return {
            "state": "removed" if not drift else "drift",
            "mutated": False,
            "dataPreserved": not drift,
            "appDataVolume": state["appDataVolumeName"],
            "drift": drift,
        }
    if state.get("lifecycle") != "active":
        return {
            "state": "incomplete",
            "mutated": False,
            "lifecycle": state.get("lifecycle"),
            "resourceIds": state.get("resourceIds", {}),
            "drift": drift,
        }
    health_status = _https_status(spec) if not drift else None
    ready = "ready" if health_status in {200, 401} else "not-ready"
    if spec.get("enrollmentPhase") == "capture":
        ready = "capture-ready" if health_status == 200 else "not-ready"
    return {
        "state": "drift" if drift else ready,
        "mutated": False,
        "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN,
        "caddyPeerIp": state["caddyPeerIp"],
        "hostAddress": "127.0.0.1",
        "hostPort": LOCAL_HTTPS_AUTH_PORT,
        "caddyImage": CADDY_IMAGE,
        "caddyContainerId": observed.get("caddyContainerId"),
        "appContainerId": observed.get("appContainerId"),
        "networkIds": {
            key: observed.get(key, {}).get("id")
            for key in ("ingressNetwork", "appNetwork", "egressNetwork")
        },
        "networkMembers": {
            key: observed.get(key, {}).get("members")
            for key in ("ingressNetwork", "appNetwork", "egressNetwork")
        },
        "caThumbprint": observed.get("caThumbprint"),
        "healthStatus": health_status,
        "trust": local_https_auth_trust_status(spec),
        "drift": drift,
    }


def local_https_auth_status_for_identity(
    *, owner_repo: str, app_slug: str, environment: str
) -> dict[str, Any]:
    identity = {"ownerRepo": owner_repo, "appSlug": app_slug, "environment": environment}
    state = _load_state(identity)
    if not state:
        return {"state": "not-configured", "mutated": False, "publicOrigin": LOCAL_HTTPS_AUTH_ORIGIN}
    if state.get("lifecycle") in {"persistence-only", "persistence-blocked"}:
        persistence = state.get("persistence")
        return {
            "state": "incomplete",
            "mutated": False,
            "lifecycle": state["lifecycle"],
            "persistenceState": persistence.get("lifecycle") if isinstance(persistence, dict) else "unknown",
            "appDataVolume": state.get("appDataVolumeName"),
        }
    spec = {
        **identity,
        "image": state["appImage"],
        "runtimePort": state["runtimePort"],
        "healthPath": state["healthPath"],
        "specSha256": state["specSha256"],
        "networkSubnets": state["appNetworkSubnets"],
        "caddyPeerIp": state["caddyPeerIp"],
        "readOnlyMounts": state.get("readOnlyMounts", []),
        "workspaceIdentity": state.get("workspaceIdentity"),
        "dockerEngineId": state.get("dockerEngineId"),
        "requirePersistenceInitialization": state.get("requirePersistenceInitialization", False),
    }
    return local_https_auth_status(spec)


def _remove_exact_container(docker: str, spec: dict[str, Any], state: dict[str, Any], key: str) -> None:
    name_key = "appContainerName" if key == "appContainer" else "caddyContainerName"
    container = _inspect(docker, "container", state[name_key])
    if container is None:
        return
    if (
        container.get("Id") != state.get("resourceIds", {}).get(key)
        or not _labels_match(container.get("Config", {}).get("Labels"), _owner_labels(spec, "auth-app" if key == "appContainer" else "caddy"))
    ):
        raise DeploymentKitError(f"Refusing to remove unverified local HTTPS Auth container {state[name_key]}.")
    _run(docker, ["rm", "-f", state[name_key]])


def _reset_resources(
    docker: str, spec: dict[str, Any], state: dict[str, Any],
) -> list[tuple[str, str, dict[str, Any]]]:
    definitions = (
        ("container", "appContainer", "auth-app"), ("container", "caddyContainer", "caddy"),
        ("network", "egressNetwork", "network-egress"), ("network", "appNetwork", "network-app"),
        ("network", "ingressNetwork", "network-ingress"),
        ("volume", "caddyDataVolume", "caddy-data"), ("volume", "caddyConfigVolume", "caddy-config"),
        ("volume", "appDataVolume", "app-data"), ("volume", "controlVolume", "auth-control"),
    )
    names = _resource_names(spec)
    resources = []
    journal = state["resourceIds"]
    persistence = state["persistence"]
    volume_targets = {"appDataVolume": "/data", "controlVolume": "/auth-control"}
    volume_identities = persistence["volumes"]
    for kind, key, component in definitions:
        name = names[key]
        observed = _maintenance_inspect(docker, kind, name)
        recorded = journal.get(key)
        recorded_volume = volume_identities.get(volume_targets.get(key))
        if observed is None:
            if (recorded is not None or recorded_volume is not None) and state["lifecycle"] != "reset-intent":
                raise DeploymentKitError(f"Recorded reset resource is missing: {key}.")
            continue
        labels = (observed.get("Config") or {}).get("Labels") if kind == "container" else observed.get("Labels")
        identifier = _volume_id(observed) if kind == "volume" else observed.get("Id")
        if ((recorded is None and recorded_volume is None) or (recorded is not None and identifier != recorded)
                or not _labels_match(labels, _owner_labels(spec, component))):
            raise DeploymentKitError(f"Refusing to reset an unverified enrollment resource: {key}.")
        resources.append((kind, key, observed))

    members = {
        key: {journal[k] for k in keys if k in journal}
        for key, keys in (
            ("egressNetwork", ("appContainer",)),
            ("appNetwork", ("appContainer", "caddyContainer")),
            ("ingressNetwork", ("caddyContainer",)),
        )
    }
    protected = {}
    caddy_volumes = {}
    allowed = {}
    present = {key: item for _, key, item in resources}
    if "appContainer" in present:
        allowed[present["appContainer"]["Id"]] = _enrollment_access(state["enrollmentPhase"])
    for kind, key, item in resources:
        if kind == "network":
            attached = item.get("Containers")
            if attached is not None and (not isinstance(attached, dict) or not attached.keys() <= members[key]):
                raise DeploymentKitError(f"Foreign attachments prevent resetting {key}.")
        if key in {"appDataVolume", "controlVolume"}:
            control = key == "controlVolume"
            target = "/auth-control" if control else "/data"
            identity = _persistence_volume_identity(spec, item, persistence["volumeGeneration"], control=control)
            if identity != volume_identities.get(target):
                raise DeploymentKitError("The recorded enrollment volume identity changed.")
            protected[target] = identity
        elif kind == "volume":
            if (item.get("Driver") != "local" or item.get("Scope") != "local"
                    or item.get("Options") not in (None, {}) or item.get("Name") != names[key]):
                raise DeploymentKitError("The recorded Caddy volume identity changed.")
            caddy = present.get("caddyContainer", {})
            caddy_volumes[names[key]] = (caddy.get("Id", ""), item.get("Mountpoint"))
    _assert_enrollment_attachments(
        docker, protected, allowed, caddy_volumes,
        retiring_networks={names[key]: value for key, value in members.items()},
    )
    return resources


def _reset_state_files(root: int) -> list[str]:
    known = {"deployment.json", "lifecycle.lock", "caddy-root.crt", "Caddyfile"}
    names = os.listdir(root)
    for name in names:
        info = os.stat(name, dir_fd=root, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or (name not in known and not re.fullmatch(
                    r"(?:deployment\.json\.[0-9a-f]{32}\.tmp|trust-import-[0-9a-f]{32}\.receipt)", name))):
            raise DeploymentKitError("Unexpected file in enrollment state directory; reset is blocked.")
    return names


def _finish_retired_reset(spec: dict[str, Any], root: int) -> None:
    try:
        if os.fstat(root).st_uid != os.getuid():
            raise DeploymentKitError("The retired enrollment state directory is not owned by this user.")
        for name in _reset_state_files(root):
            os.unlink(name, dir_fd=root)
        _retired_reset_root(spec).rmdir()
    except OSError as error:
        raise DeploymentKitError("Could not finish retiring the verified enrollment state directory.") from error
    finally:
        os.close(root)


def reset_local_https_auth(identity: dict[str, Any]) -> dict[str, Any]:
    if identity["environment"].casefold() in {"prod", "production"}:
        raise DeploymentKitError("Enrollment reset is for non-Production workstation scopes only.")
    spec = {**identity, "enrollmentProfile": True, "workspaceIdentity": _workspace_identity()}
    result = {"state": "not-configured", "mutated": True, "dataPreserved": False, "caTrustChanged": False}
    with _lifecycle_observation_lock(spec, existing_only=True, allow_retired_reset=True) as acquired:
        if not acquired:
            raise DeploymentKitError("Exact workstation enrollment locks are unavailable.")
        state = _load_state(spec)
        retired = _open_state_root(spec, create=False, retired=True)
        if retired is not None:
            if state is not None:
                os.close(retired)
                raise DeploymentKitError("Both active and retired enrollment state exist; refusing reset.")
            _finish_retired_reset(spec, retired)
            return result
        if not state or state.get("schemaVersion") != _ENROLLMENT_STATE_VERSION:
            raise DeploymentKitError("An exact schema-v3 workstation enrollment is required for reset.")
        docker = _docker(maintenance=True)
        if (state.get("workspaceIdentity") != spec["workspaceIdentity"] or state.get("dockerContext") != "default"
                or state.get("dockerEngineId") != _docker_engine_identity(docker, maintenance=True)):
            raise DeploymentKitError("The enrolled workstation or Docker engine changed.")
        if _local_https_auth_trust_status_unlocked(spec)["state"] != "not-installed":
            raise DeploymentKitError("Remove exact Windows CA trust before resetting the enrollment.")
        resources = _reset_resources(docker, spec, state)
        tag = _enrolled_image_tag(spec)
        pinned = _maintenance_inspect(docker, "image", tag)
        allowed_images = {state.get("appImage")}
        for record, field in (("imageReplacement", "priorImage"), ("schemaMigration", "oldImage")):
            transition = state.get(record)
            if isinstance(transition, dict) and transition.get("successorImage") == state.get("appImage"):
                allowed_images.add(transition.get(field))
        if pinned is not None and (not pinned.get("Id") or pinned["Id"] not in allowed_images):
            raise DeploymentKitError("The enrolled image tag points to an unverified image.")
        if pinned is not None:
            _assert_retention_tag_scope(docker, spec)
        root = _open_state_root(spec, create=False)
        if root is None:
            raise DeploymentKitError("Enrollment state directory disappeared before reset.")
        try:
            _reset_state_files(root)
            state["lifecycle"] = "reset-intent"
            _safe_state_write(spec, state)
            names = _resource_names(spec)
            for kind, key, observed in resources:
                if kind == "container":
                    _maintenance_run(docker, ["rm", "-f", observed["Id"]])
                elif kind == "network":
                    _maintenance_run(docker, ["network", "rm", observed["Id"]])
                else:
                    current = _maintenance_inspect(docker, kind, names[key])
                    if current is None or _volume_id(current) != _volume_id(observed):
                        raise DeploymentKitError(f"Reset resource changed before removal: {key}.")
                    _maintenance_run(docker, ["volume", "rm", names[key]])
            if pinned is not None:
                if _maintenance_inspect(docker, "image", tag) != pinned:
                    raise DeploymentKitError("The enrolled image tag changed during reset.")
                _maintenance_run(docker, ["image", "rm", tag])
            # Publish a cleanup-only directory before unlinking the journal. A retry
            # from that directory must not repeat any Docker or Windows operation.
            _reset_state_files(root)
            _state_root(spec).rename(_retired_reset_root(spec))
        except OSError as error:
            raise DeploymentKitError("Could not retire the verified enrollment state directory.") from error
        finally:
            os.close(root)
        retired = _open_state_root(spec, create=False, retired=True)
        if retired is None:
            raise DeploymentKitError("The retired enrollment state directory could not be verified.")
        _finish_retired_reset(spec, retired)
        return result


def _remove_local_https_auth_unlocked(spec: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(spec)
    if state and state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
        raise DeploymentKitError("Protected enrollment resources are not eligible for legacy teardown.")
    if not state or state.get("lifecycle") != "active":
        raise DeploymentKitError("Only an active, state-backed local HTTPS Auth runtime can be removed.")
    trust = _local_https_auth_trust_status_unlocked(spec)
    if trust["state"] != "not-installed":
        raise DeploymentKitError(
            "Remove the exact CurrentUser CA thumbprint in a separate authorized operation before runtime teardown."
        )
    drift, _ = _inspect_status(spec, state)
    if drift:
        raise DeploymentKitError(
            "Local HTTPS Auth has resource drift; refusing teardown until exact ownership and membership are reconciled."
        )
    docker = _docker()
    _remove_exact_container(docker, spec, state, "appContainer")
    _remove_exact_container(docker, spec, state, "caddyContainer")
    network_names = (
        ("egressNetworkName", "network-egress", "egressNetwork"),
        ("appNetworkName", "network-app", "appNetwork"),
        ("ingressNetworkName", "network-ingress", "ingressNetwork"),
    )
    for key, component, resource_key in network_names:
        name = state[key]
        network = _inspect(docker, "network", name)
        if network is None:
            continue
        if not _labels_match(network.get("Labels"), _network_labels(spec, component.removeprefix("network-"))):
            raise DeploymentKitError(f"Refusing to remove unverified local HTTPS Auth network {name}.")
        if network.get("Id") != state.get("resourceIds", {}).get(resource_key):
            raise DeploymentKitError(f"Refusing to remove replaced local HTTPS Auth network {name}.")
        _run(docker, ["network", "rm", name])
    for key, component in (
        ("caddyDataVolumeName", "caddy-data"),
        ("caddyConfigVolumeName", "caddy-config"),
    ):
        volume = _inspect(docker, "volume", state[key])
        resource_key = "caddyDataVolume" if component == "caddy-data" else "caddyConfigVolume"
        if volume is None:
            continue
        if (
            not _labels_match(volume.get("Labels"), _owner_labels(spec, component))
            or _volume_id(volume) != state.get("resourceIds", {}).get(resource_key)
        ):
            raise DeploymentKitError(f"Refusing to remove an unverified local HTTPS Auth {component} volume.")
        _run(docker, ["volume", "rm", state[key]])
    state["lifecycle"] = "removed"
    state["removedAt"] = datetime.now(timezone.utc).isoformat()
    _safe_state_write(spec, state)
    return {
        "state": "removed",
        "mutated": True,
        "dataPreserved": True,
        "appDataVolume": state["appDataVolumeName"],
        "caTrustChanged": False,
    }


def recover_local_https_auth(spec: dict[str, Any]) -> dict[str, Any]:
    with _lifecycle_lock(spec):
        state = _load_state(spec)
        if state and state.get("schemaVersion") == _ENROLLMENT_STATE_VERSION:
            raise DeploymentKitError("Protected enrollment requires a reviewed stop-only recovery plan.")
        if not isinstance(state, dict) or state.get("lifecycle") not in {"provisioning", "partial", "blocked"}:
            raise DeploymentKitError("Only provisioning, partial or blocked local HTTPS Auth lifecycles can be recovered.")
        reconstructed = {
            **spec,
            "image": state.get("appImage"),
            "runtimePort": state.get("runtimePort"),
            "healthPath": state.get("healthPath"),
            "specSha256": state.get("specSha256"),
            "networkSubnets": state.get("appNetworkSubnets"),
            "caddyPeerIp": state.get("caddyPeerIp"),
            "readOnlyMounts": state.get("readOnlyMounts", []),
            "workspaceIdentity": state.get("workspaceIdentity"),
            "dockerEngineId": state.get("dockerEngineId"),
            "requirePersistenceInitialization": state.get("requirePersistenceInitialization", False),
        }
        docker = _docker()
        if (
            state.get("dockerContext") != "default"
            or not state.get("dockerEngineId")
            or _docker_engine_identity(docker) != state["dockerEngineId"]
            or state.get("workspaceIdentity") != _workspace_identity()
        ):
            raise DeploymentKitError("The recorded local HTTPS Auth Docker engine or workspace changed; refusing recovery.")
        app_data_name = state.get("appDataVolumeName")
        app_data = _inspect(docker, "volume", app_data_name) if app_data_name else None
        recorded_id = state.get("resourceIds", {}).get("appDataVolume")
        if app_data is not None:
            if not _labels_match(app_data.get("Labels"), _owner_labels(reconstructed, "app-data")):
                raise DeploymentKitError("The retained app-data volume has ambiguous ownership and is blocked.")
            if not recorded_id or _volume_id(app_data) != recorded_id:
                raise DeploymentKitError("The retained app-data volume identity changed; explicit reconciliation is required.")
        elif recorded_id:
            raise DeploymentKitError("The retained app-data volume is missing; explicit reconciliation is required.")
        root = _root_certificate_file(reconstructed)
        if state.get("caThumbprint"):
            trust = _local_https_auth_trust_status_unlocked(reconstructed)
            if trust["state"] != "not-installed":
                raise DeploymentKitError("Remove the exact CurrentUser CA thumbprint before recovering local HTTPS Auth.")
            if root.exists() and _certificate_thumbprint(root) != (state["caThumbprint"], state.get("caSha256")):
                raise DeploymentKitError("The retained public CA file differs from its recorded identity.")
        elif root.exists():
            raise DeploymentKitError("The public CA root has no recorded identity; explicit reconciliation is required.")
        _cleanup_partial_apply(docker, reconstructed, state)
        if root.exists():
            root.unlink()
        state["lifecycle"] = "partial-clean"
        state["cleanup"] = "completed"
        _safe_state_write(reconstructed, state)
        return {"state": "partial-clean", "mutated": True, "dataPreserved": app_data is not None}


def remove_local_https_auth(spec: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(spec)
    reconstructed = dict(spec)
    if isinstance(state, dict):
        reconstructed.update(
            {
                "ownerRepo": state.get("ownerRepo", spec.get("ownerRepo")),
                "appSlug": state.get("appSlug", spec.get("appSlug")),
                "environment": state.get("environment", spec.get("environment")),
                "image": state.get("appImage"),
                "runtimePort": state.get("runtimePort"),
                "healthPath": state.get("healthPath"),
                "specSha256": state.get("specSha256"),
                "networkSubnets": state.get("appNetworkSubnets"),
                "caddyPeerIp": state.get("caddyPeerIp"),
                "readOnlyMounts": state.get("readOnlyMounts", []),
                "workspaceIdentity": state.get("workspaceIdentity"),
                "dockerEngineId": state.get("dockerEngineId"),
                "requirePersistenceInitialization": state.get("requirePersistenceInitialization", False),
            }
        )
    with _lifecycle_lock(reconstructed):
        return _remove_local_https_auth_unlocked(reconstructed)


__all__ = [
    "LOCAL_HTTPS_AUTH_DEPLOY_WRITE_PHRASE",
    "LOCAL_HTTPS_AUTH_ORIGIN",
    "LOCAL_HTTPS_AUTH_PORT",
    "LOCAL_HTTPS_AUTH_REMOVE_PHRASE",
    "LOCAL_HTTPS_AUTH_RECOVER_PHRASE",
    "LOCAL_HTTPS_AUTH_TRUST_REMOVE_PHRASE",
    "LOCAL_HTTPS_AUTH_TRUST_WRITE_PHRASE",
    "apply_local_https_auth",
    "install_local_https_auth_trust",
    "local_https_auth_status",
    "local_https_auth_status_for_identity",
    "local_https_auth_trust_status",
    "normalize_local_https_auth_spec",
    "plan_local_https_auth",
    "recover_local_https_auth",
    "remove_local_https_auth",
    "remove_local_https_auth_trust",
]
