"""Strict SSH transport for the non-authorizing remote Auth owner journal."""

from __future__ import annotations

from dataclasses import dataclass
import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from . import tunnel
from .box_platform_assets import CADDY_IMAGE
from .errors import DeploymentKitError
from .remote_auth_state import (
    PROTECTED_ROOT,
    SLUG_RE,
    _canonical_origin,
    _safe_owner,
    _safe_sha,
)
from .ssh import resolve_addresses
from .tunnel import bounded, peer_address, trusted_profile, tunnel_ssh_args

_SOURCE = Path(__file__).with_name("remote_auth_state.py")


@dataclass(frozen=True)
class RemoteAuthCandidate:
    owner_repo: str
    app_slug: str
    environment: str
    target_host_id_sha256: str
    daemon_id_sha256: str
    spec_sha256: str
    store_id: str
    policy_inventory_sha256: str
    data_root_plan_sha256: str
    control_root_plan_sha256: str
    public_origin: str
    image_config_id_sha256: str
    runtime_uid: int
    runtime_gid: int

    def __post_init__(self) -> None:
        _safe_owner(self.owner_repo)
        if not isinstance(self.app_slug, str) or SLUG_RE.fullmatch(self.app_slug) is None:
            raise DeploymentKitError("Remote Auth app slug is invalid.")
        if not isinstance(self.environment, str) or SLUG_RE.fullmatch(self.environment) is None:
            raise DeploymentKitError("Remote Auth environment is invalid.")
        for value, label in (
            (self.target_host_id_sha256, "target host identity"),
            (self.daemon_id_sha256, "Docker daemon identity"),
            (self.spec_sha256, "specification identity"),
            (self.policy_inventory_sha256, "policy inventory identity"),
            (self.data_root_plan_sha256, "data root plan identity"),
            (self.control_root_plan_sha256, "control root plan identity"),
            (self.image_config_id_sha256, "Auth image config ID"),
        ):
            _safe_sha(value, label)
        if self.data_root_plan_sha256 == self.control_root_plan_sha256:
            raise DeploymentKitError("Remote Auth data and control root plans must be distinct.")
        if (
            not isinstance(self.store_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", self.store_id) is None
            or self.store_id == "0" * 32
        ):
            raise DeploymentKitError("Remote Auth store ID must be a lowercase UUID without separators.")
        if type(self.runtime_uid) is not int or self.runtime_uid <= 0:
            raise DeploymentKitError("Remote Auth runtime UID must be non-root.")
        if type(self.runtime_gid) is not int or self.runtime_gid <= 0:
            raise DeploymentKitError("Remote Auth runtime GID must be non-root.")
        _canonical_origin(self.public_origin)

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "RemoteAuthCandidate":
        fields = ("ownerRepo", "appSlug", "environment", "targetHostIdSha256",
                  "daemonIdSha256", "specSha256", "storeId", "policyInventorySha256",
                  "dataRootPlanSha256", "controlRootPlanSha256", "publicOrigin",
                  "imageConfigIdSha256", "runtimeUid", "runtimeGid")
        if not isinstance(value, dict) or set(value) != set(fields):
            raise DeploymentKitError("Exact typed remote Auth candidate required.")
        return cls(*(value[field] for field in fields))

    def as_payload(self) -> dict[str, Any]:
        return {
            "ownerRepo": self.owner_repo,
            "appSlug": self.app_slug,
            "environment": self.environment,
            "targetHostIdSha256": self.target_host_id_sha256,
            "daemonIdSha256": self.daemon_id_sha256,
            "specSha256": self.spec_sha256,
            "storeId": self.store_id,
            "policyInventorySha256": self.policy_inventory_sha256,
            "dataRootPlanSha256": self.data_root_plan_sha256,
            "controlRootPlanSha256": self.control_root_plan_sha256,
            "publicOrigin": self.public_origin,
            "imageConfigIdSha256": self.image_config_id_sha256,
            "runtimeUid": self.runtime_uid,
            "runtimeGid": self.runtime_gid,
        }


@dataclass(frozen=True)
class RemoteAuthPrivateRuntime:
    """Immutable private runtime plan; only fixed named Docker/TLS resources."""
    application_name: str
    proxy_name: str
    network_name: str
    secret_volume: str
    backup_volume: str
    proxy_image: str
    proxy_image_id: str
    loopback_port: int
    certificate_sha256: str
    key_sha256: str
    ca_sha256: str
    client_material_sha256: str
    # Synthetic OIDC is solely a disposable qualification input.
    synthetic_provider_name: str = ""
    synthetic_provider_id: str = ""
    synthetic_network_name: str = ""
    synthetic_network_id: str = ""

    def __post_init__(self) -> None:
        names = (self.application_name, self.proxy_name, self.network_name,
                 self.secret_volume, self.backup_volume)
        if any(not isinstance(name, str) or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}", name)
               is None for name in names) or len(set(names)) != len(names):
            raise DeploymentKitError("Private Auth runtime requires distinct exact resource names.")
        if self.proxy_image != CADDY_IMAGE:
            raise DeploymentKitError("Private Auth proxy requires an immutable registry digest.")
        for value in (self.proxy_image_id, self.certificate_sha256, self.key_sha256,
                      self.ca_sha256, self.client_material_sha256):
            _safe_sha(value, "private Auth runtime input")
        if type(self.loopback_port) is not int or not 1 <= self.loopback_port <= 65535:
            raise DeploymentKitError("Private Auth target loopback port is invalid.")
        synthetic = (self.synthetic_provider_name, self.synthetic_provider_id,
                     self.synthetic_network_name, self.synthetic_network_id)
        if any(not isinstance(v, str) for v in synthetic):
            raise DeploymentKitError("Synthetic provider identities must be text.")
        if any(synthetic):
            if (not all(synthetic)
                or any(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}", v) is None
                       for v in (self.synthetic_provider_name, self.synthetic_network_name))
                or any(re.fullmatch(r"[0-9a-f]{64}", v) is None
                       for v in (self.synthetic_provider_id, self.synthetic_network_id))
                or self.synthetic_network_name in names
                or self.synthetic_provider_name in names):
                raise DeploymentKitError("Synthetic provider requires exact disposable identities.")

    def as_payload(self) -> dict[str, Any]:
        return {
            "applicationName": self.application_name, "proxyName": self.proxy_name,
            "networkName": self.network_name, "secretVolume": self.secret_volume,
            "backupVolume": self.backup_volume, "proxyImage": self.proxy_image,
            "proxyImageId": self.proxy_image_id, "loopbackPort": self.loopback_port,
            "certificateSha256": self.certificate_sha256, "keySha256": self.key_sha256,
            "caSha256": self.ca_sha256, "clientMaterialSha256": self.client_material_sha256,
            "syntheticProviderName": self.synthetic_provider_name,
            "syntheticProviderId": self.synthetic_provider_id,
            "syntheticNetworkName": self.synthetic_network_name,
            "syntheticNetworkId": self.synthetic_network_id,
        }

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "RemoteAuthPrivateRuntime":
        fields = ("applicationName", "proxyName", "networkName", "secretVolume",
                  "backupVolume", "proxyImage", "proxyImageId", "loopbackPort",
                  "certificateSha256", "keySha256", "caSha256", "clientMaterialSha256",
                  "syntheticProviderName",
                  "syntheticProviderId", "syntheticNetworkName", "syntheticNetworkId")
        if not isinstance(value, dict) or set(value) != set(fields):
            raise DeploymentKitError("Exact private Auth runtime specification required.")
        return cls(*(value[field] for field in fields))


def _read_reviewed_input(path: Path, *, private: bool, limit: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or (private and info.st_mode & 0o077)
                    or not 0 < info.st_size <= limit):
                raise DeploymentKitError("Exact bounded owned private runtime input required.")
            data = stream.read(limit + 1)
            if len(data) != info.st_size:
                raise DeploymentKitError("Private runtime input changed while reading.")
            return data
    except OSError as error:
        raise DeploymentKitError("Reviewed private runtime input is unavailable.") from error


@dataclass(frozen=True, repr=False)
class RemoteAuthPrivateInputs:
    """In-memory only; transfer bytes through the verified SSH stdin channel."""
    certificate: bytes
    key: bytes
    ca: bytes
    client_material: bytes

    @classmethod
    def from_files(cls, certificate: Path, key: Path, ca: Path, client_material: Path):
        return cls(_read_reviewed_input(certificate, private=False, limit=1048576),
                   _read_reviewed_input(key, private=True, limit=1048576),
                   _read_reviewed_input(ca, private=False, limit=1048576),
                   _read_reviewed_input(client_material, private=True, limit=16384))

    def payload(self, runtime: RemoteAuthPrivateRuntime) -> dict[str, str]:
        result = {}
        for name, value, expected, maximum in (
            ("certificate", self.certificate, runtime.certificate_sha256, 1048576),
            ("key", self.key, runtime.key_sha256, 1048576),
            ("ca", self.ca, runtime.ca_sha256, 1048576),
            ("clientMaterial", self.client_material, runtime.client_material_sha256, 16384),
        ):
            if (not isinstance(value, bytes) or not 0 < len(value) <= maximum
                    or hashlib.sha256(value).hexdigest() != expected):
                raise DeploymentKitError("Private runtime input differs from the reviewed specification.")
            result[name] = base64.b64encode(value).decode("ascii")
        return result


@dataclass(frozen=True)
class RemoteAuthPreparation:
    """Exact fresh volume and immutable-image initialization contract."""

    image_reference: str
    data_volume: str
    control_volume: str
    client_id: str
    runtime: RemoteAuthPrivateRuntime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.image_reference, str) or re.fullmatch(
            r"(?:sha256:[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64})",
            self.image_reference,
        ) is None:
            raise DeploymentKitError("Remote Auth requires an immutable local image identity or registry digest.")
        for name in (self.data_volume, self.control_volume):
            if not isinstance(name, str) or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}", name) is None:
                raise DeploymentKitError("Remote Auth volume name is invalid.")
        if self.data_volume == self.control_volume:
            raise DeploymentKitError("Remote Auth data and control volumes must be distinct.")
        if not isinstance(self.client_id, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,256}", self.client_id) is None:
            raise DeploymentKitError("Exact remote Auth OIDC client ID is required.")

    def as_payload(self) -> dict[str, Any]:
        result = {
            "imageReference": self.image_reference,
            "dataVolume": self.data_volume,
            "controlVolume": self.control_volume,
            "clientId": self.client_id,
        }
        if self.runtime is not None:
            result["runtime"] = self.runtime.as_payload()
        return result

    @classmethod
    def from_payload(cls, spec: dict[str, Any]) -> "RemoteAuthPreparation":
        required = {"imageReference", "dataVolume", "controlVolume", "clientId"}
        if not isinstance(spec, dict) or set(spec) not in (required, required | {"runtime"}):
            raise DeploymentKitError("Malformed exact remote Auth specification.")
        runtime = RemoteAuthPrivateRuntime.from_payload(spec["runtime"]) if "runtime" in spec else None
        return cls(spec["imageReference"], spec["dataVolume"], spec["controlVolume"],
                   spec["clientId"], runtime)

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.as_payload(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()

    def validate_candidate(self, candidate: RemoteAuthCandidate) -> None:
        if self.runtime is not None:
            names = (self.data_volume, self.control_volume, self.runtime.secret_volume,
                     self.runtime.backup_volume, self.runtime.application_name,
                     self.runtime.proxy_name, self.runtime.network_name)
            if len(set(names)) != len(names):
                raise DeploymentKitError("Private Auth runtime resources are aliased.")
            if self.runtime.synthetic_provider_id and candidate.environment != "disposable":
                raise DeploymentKitError("Synthetic OIDC is restricted to disposable qualification.")
        if candidate.spec_sha256 != self.digest():
            raise DeploymentKitError("Remote Auth preparation differs from its reviewed specification.")
        if self.image_reference.startswith("sha256:") and (
            candidate.environment != "disposable" or
            self.image_reference != "sha256:" + candidate.image_config_id_sha256
        ):
            raise DeploymentKitError("A local image ID is supported only for the exact disposable candidate.")
        for name, mount, expected in (
            (self.data_volume, "/data", candidate.data_root_plan_sha256),
            (self.control_volume, "/control", candidate.control_root_plan_sha256),
        ):
            actual = hashlib.sha256(f"docker-volume:{name}:{mount}".encode("utf-8")).hexdigest()
            if actual != expected:
                raise DeploymentKitError("Remote Auth volume plan differs from the reviewed identity.")


def render_remote_state_program(
    operation: str,
    candidate: RemoteAuthCandidate,
    *,
    operation_id: str | None = None,
    evidence: dict[str, Any] | None = None,
    non_production: bool = False,
) -> str:
    operations = {"reserve", "prepare", "inspect", "observe", "capture-start", "arm", "capture-stop",
                  "select", "enroll", "serve", "stop", "reconcile-stop", "resume", "rotate", "recover-stop"}
    if (operation not in operations or
            (operation == "recover-stop" and (not isinstance(operation_id, str) or
                re.fullmatch(r"[0-9a-f]{32}", operation_id) is None)) or
            (operation != "recover-stop" and operation_id is not None)):
        raise DeploymentKitError("Unsupported Remote Auth owner-state operation.")
    if operation != "inspect" and (
        re.search(r"(?:^|-)(?:prod|production)(?:-|$)", candidate.environment)
        or (candidate.environment != "disposable" and non_production is not True)
    ):
        raise DeploymentKitError("An explicit trusted non-Production environment is required.")
    if operation in {"reserve", "inspect"}:
        if evidence is not None:
            raise DeploymentKitError("Remote Auth observation or reservation does not accept receipts.")
    else:
        if not isinstance(evidence, dict) or "preparation" not in evidence:
            raise DeploymentKitError("Exact typed remote Auth operation inputs required.")
        preparation = RemoteAuthPreparation.from_payload(evidence["preparation"])
        fields = {"preparation", "selection"} if operation == "enroll" else {"preparation"}
        if operation == "prepare" and preparation.runtime is not None:
            fields.add("inputs")
        if set(evidence) != fields:
            raise DeploymentKitError("Exact typed remote Auth operation inputs required.")
        if "inputs" in fields:
            values = evidence["inputs"]
            if not isinstance(values, dict) or set(values) != {"certificate", "key", "ca", "clientMaterial"}:
                raise DeploymentKitError("Exact private runtime input files required.")
            try:
                inputs = RemoteAuthPrivateInputs(*(base64.b64decode(values[name], validate=True)
                    for name in ("certificate", "key", "ca", "clientMaterial")))
                inputs.payload(preparation.runtime)
            except (ValueError, TypeError) as error:
                raise DeploymentKitError("Malformed private runtime input.") from error
        preparation.validate_candidate(candidate)
        if operation != "prepare" and preparation.runtime is None:
            raise DeploymentKitError("Exact private runtime specification required.")
        if candidate.environment != "disposable" and preparation.runtime is None:
            raise DeploymentKitError("A complete private runtime plan is required outside disposable qualification.")
        if operation == "enroll":
            selection = evidence["selection"]
            if (not isinstance(selection, dict) or set(selection) != {"CaptureId", "Identity"}
                or re.fullmatch(r"[0-9a-f]{32}", str(selection["CaptureId"])) is None
                or not isinstance(selection["Identity"], dict)
                or set(selection["Identity"]) != {"Issuer", "Subject", "Email", "EmailVerified"}
                or selection["Identity"]["Issuer"] != "https://accounts.google.com"
                or selection["Identity"]["EmailVerified"] is not True
                or any(not isinstance(selection["Identity"][key], str) or not selection["Identity"][key]
                       or len(selection["Identity"][key]) > limit
                       or any(ord(ch) < 32 or ord(ch) == 127 for ch in selection["Identity"][key])
                       for key, limit in (("Subject", 512), ("Email", 254)))):
                raise DeploymentKitError("Exact selected verified administrator identity required.")

    payload = {
        "operation": operation,
        "nonProduction": non_production is True or candidate.environment == "disposable",
        "candidate": candidate.as_payload(),
        "operationId": operation_id,
        "evidence": evidence,
        "protectedRoot": str(PROTECTED_ROOT),
        "lockRoot": "/run/lock",
        "ownerUid": 0,
        "ownerGid": 0,
    }
    state_source = _SOURCE.read_text(encoding="utf-8")
    bootstrap = f'''import base64
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import subprocess
import sys
import time
import types
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

request = json.loads({json.dumps(json.dumps(payload, sort_keys=True, separators=(",", ":")))})
package = types.ModuleType("project_forge_deployment")
package.__path__ = []
sys.modules["project_forge_deployment"] = package
errors = types.ModuleType("project_forge_deployment.errors")
class DeploymentKitError(Exception):
    pass
errors.DeploymentKitError = DeploymentKitError
sys.modules["project_forge_deployment.errors"] = errors
state_module = types.ModuleType("project_forge_deployment.remote_auth_state")
state_module.__package__ = "project_forge_deployment"
sys.modules["project_forge_deployment.remote_auth_state"] = state_module
exec(compile({state_source!r}, "<remote-auth-state>", "exec"), state_module.__dict__)
'''
    bootstrap += _REMOTE_RUNNER
    return bootstrap


_REMOTE_RUNNER = r'''
def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def docker_observe(*args, timeout=30, input_text=None):
    # Do not inherit a remote Docker context, endpoint or credentials.
    completed = subprocess.run(
        ["docker", "--host", "unix:///var/run/docker.sock", *args],
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
        input=input_text, capture_output=True, text=True, timeout=timeout, check=False,
    )
    require(completed.returncode == 0, "Exact local Docker operation failed; inspect protected custody.")
    return completed.stdout.strip()

def verify_host_identity(candidate):
    machine_id = Path("/etc/machine-id").read_bytes()
    require(0 < len(machine_id) <= 128 and
            hashlib.sha256(machine_id).hexdigest() == candidate["targetHostIdSha256"],
            "Remote Auth target host identity drifted.")
    daemon_id = docker_observe("info", "--format", "{{.ID}}")
    require(bool(daemon_id) and len(daemon_id) <= 256 and
            hashlib.sha256(daemon_id.encode("utf-8")).hexdigest() == candidate["daemonIdSha256"],
            "Remote Auth Docker daemon identity drifted.")

def inspect_one(kind, name):
    result = json.loads(docker_observe(kind, "inspect", name))
    require(isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict),
            "Exact Docker object observation failed.")
    return result[0]

def volume_path(name, candidate):
    volume = inspect_one("volume", name)
    mountpoint = volume.get("Mountpoint")
    labels = volume.get("Labels") or {}
    require(volume.get("Name") == name and volume.get("Driver") == "local" and
            volume.get("Scope") == "local" and not volume.get("Options") and
            labels.get("com.project-forge.remote-auth.store") == candidate["storeId"] and
            isinstance(mountpoint, str) and mountpoint.startswith("/") and
            os.path.realpath(mountpoint) == mountpoint,
            "Protected Docker volume identity or ownership changed.")
    return volume, mountpoint

def volume_fact(name, candidate):
    volume, mountpoint = volume_path(name, candidate)
    info = os.stat(mountpoint, follow_symlinks=False)
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == candidate["runtimeUid"] and
            info.st_gid == candidate["runtimeGid"] and stat.S_IMODE(info.st_mode) == 0o700,
            "Protected Docker volume root ownership or mode changed.")
    # Same observation algorithm as the accepted disposable feasibility fixture.
    root_identity = f"{info.st_dev}:{info.st_ino}:{info.st_uid}:{info.st_gid}:{stat.S_IMODE(info.st_mode):o}"
    digest = hashlib.sha256(
        (name + "\n" + volume["CreatedAt"] + "\n" + root_identity).encode("utf-8")
    ).hexdigest()
    return digest, mountpoint

def assert_no_volume_writers(volumes, *, allowed=()):
    ids = docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()
    for cid in ids:
        require(re.fullmatch(r"[0-9a-f]{64}", cid) is not None,
                "Docker attachment inventory is malformed.")
        info = inspect_one("container", cid)
        require(info.get("Id") == cid, "Docker attachment identity changed.")
        # Only an exact container already verified by the transition may be
        # excluded; all other running or stopped attachments are refused.
        if cid in allowed:
            continue
        for mount in info.get("Mounts", []):
            source = mount.get("Source")
            source_path = os.path.realpath(source) if isinstance(source, str) and source.startswith("/") else None
            for name, path in volumes.items():
                overlap = source_path is not None and (
                    source_path == path or source_path.startswith(path + "/")
                    or path.startswith(source_path.rstrip("/") + "/")
                )
                if source_path is not None and not overlap:
                    # Detect direct aliases to the root as well as path overlap.
                    try:
                        root_stat = os.stat(path)
                        source_stat = os.stat(source_path)
                        overlap = (root_stat.st_dev, root_stat.st_ino) == (source_stat.st_dev, source_stat.st_ino)
                    except FileNotFoundError:
                        pass
                require(mount.get("Name") != name and not overlap,
                        "Another running or stopped container owns overlapping protected storage.")

def prepare_environment(candidate, spec, roots):
    fields = {
        "ScopeVersion": "1",
        "OwnerRepo": candidate["ownerRepo"],
        "AppSlug": candidate["appSlug"],
        "Environment": candidate["environment"],
        "StoreId": candidate["storeId"],
        "PolicyInventorySha256": candidate["policyInventorySha256"],
        "TargetHostIdSha256": candidate["targetHostIdSha256"],
        "DaemonIdSha256": candidate["daemonIdSha256"],
        "DataRootIdentitySha256": roots["data"],
        "ControlRootIdentitySha256": roots["control"],
        "DataRoot": "/data", "ControlRoot": "/control",
        "PublicOrigin": candidate["publicOrigin"],
        "ProofFile": "/control/keyring.proof",
    }
    prefix = "ProjectForge__Authentication__"
    env = {
        prefix + "DbPath": "/data/project.sqlite",
        prefix + "DataProtectionKeysPath": "/data/keys",
        prefix + "Google__ClientId": spec["clientId"],
        prefix + "PublicOrigin": candidate["publicOrigin"],
    }
    env.update({prefix + "Remote__" + key: value for key, value in fields.items()})
    return env

def assert_fresh_generic_scope(candidate):
    base = Path("/srv/project-forge-apps")
    app = base / candidate["appSlug"]
    generic = app / candidate["environment"]
    require(not base.is_symlink() and not app.is_symlink() and not os.path.lexists(generic),
            "Existing or linked generic application scope blocks fresh protected preparation.")

def validated_input_bytes(plan, inputs):
    require(isinstance(inputs, dict) and set(inputs) == {"certificate", "key", "ca", "clientMaterial"},
            "Exact private runtime input files required.")
    result = {}
    for name, field, maximum in (
        ("certificate", "certificateSha256", 1048576), ("key", "keySha256", 1048576),
        ("ca", "caSha256", 1048576), ("clientMaterial", "clientMaterialSha256", 16384)):
        raw = base64.b64decode(inputs[name], validate=True)
        require(0 < len(raw) <= maximum and hashlib.sha256(raw).hexdigest() == plan[field],
                "Private runtime input differs from approved specification.")
        result[name] = raw
    return result

def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def write_private_fresh(path, content, *, uid=0, gid=0):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchown(stream.fileno(), uid, gid)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)

def stage_private_inputs(store, candidate, plan, inputs, paths, names):
    root = store.remote_auth_root / "private-inputs"
    store._ensure_directory(root, create=True)
    directory = root / store.store_id
    directory.mkdir(mode=0o700)
    sync_directory(root)
    store._stat_directory(directory, exact_mode=0o700)
    for filename, name in (("server.crt", "certificate"), ("server.key", "key"), ("ca.crt", "ca")):
        write_private_fresh(directory / filename, inputs[name])
    write_private_fresh(Path(paths[names["secret"]]) / "pf-google-client-secret",
                        inputs["clientMaterial"], uid=candidate["runtimeUid"], gid=candidate["runtimeGid"])
    tls_inputs(store, plan)

def prepare_fresh(store, candidate, spec, inputs=None):
    require(request["nonProduction"] is True,
            "An explicit trusted non-Production environment is required.")
    require(set(spec) in ({"imageReference", "dataVolume", "controlVolume", "clientId"},
                          {"imageReference", "dataVolume", "controlVolume", "clientId", "runtime"}) and
            hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
                == candidate["specSha256"],
            "Remote Auth preparation is not bound to the reviewed specification.")
    image = spec["imageReference"]
    require(re.fullmatch(r"(?:sha256:[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64})", image)
            is not None and re.fullmatch(r"[A-Za-z0-9._-]{1,256}", spec["clientId"]) is not None,
            "Remote Auth preparation image or OIDC client is malformed.")
    image_id = "sha256:" + candidate["imageConfigIdSha256"]
    inspected_image = inspect_one("image", image)
    require(inspected_image.get("Id") == image_id and
            (candidate["environment"] == "disposable" and image == image_id or
             image in (inspected_image.get("RepoDigests") or [])),
            "Exact approved immutable Auth image is unavailable on the target.")
    names = {"data": spec["dataVolume"], "control": spec["controlVolume"]}
    plan = None
    private_inputs = None
    if "runtime" in spec:
        plan = runtime_plan(candidate, spec)
        private_inputs = validated_input_bytes(plan, inputs)
        names.update(secret=plan["secretVolume"], backup=plan["backupVolume"])
        input_directory = store.remote_auth_root / "private-inputs" / store.store_id
        require(not os.path.lexists(input_directory), "Private runtime material already exists; never overwrite.")
    require(len(set(names.values())) == len(names), "Protected volume plans are aliased.")
    existing = set(docker_observe("volume", "ls", "--format", "{{.Name}}").splitlines())
    for kind, name in names.items():
        require(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}", name) is not None and name not in existing
                and (kind not in ("data", "control") or
                     hashlib.sha256(f"docker-volume:{name}:/{kind}".encode("utf-8")).hexdigest()
                         == candidate[kind + "RootPlanSha256"]),
                "Protected volume already exists or differs from its reviewed plan.")
    # Never adopt a preexisting generic app/persistence scope.
    assert_fresh_generic_scope(candidate)
    pending = store.begin("prepare")
    mounts = []
    for kind, name in names.items():
        require(docker_observe("volume", "create", "--label",
                    "com.project-forge.remote-auth.store=" + candidate["storeId"], name) == name,
                "Docker volume creation returned an unexpected identity.")
        mounts += ["--mount", f"type=volume,source={name},target=/{kind},volume-nocopy"]
    fresh_paths = {name: volume_path(name, candidate)[1] for name in names.values()}
    require(len(set(fresh_paths.values())) == len(names), "Protected Docker volume roots are aliased.")
    assert_no_volume_writers(fresh_paths)
    for path in fresh_paths.values():
        info = os.stat(path, follow_symlinks=False)
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
                and not os.listdir(path),
                "Fresh protected volume has unexpected ownership or contents.")
    uid = candidate["runtimeUid"]
    gid = candidate["runtimeGid"]
    # Fixed, networkless initialization job from the reviewed immutable image.
    retained_job(store, pending, candidate, "jobChown",
                 ["--pull", "never", "--network", "none", "--user", "0:0",
                  "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "FOWNER",
                  "--security-opt", "no-new-privileges", *mounts, "--entrypoint", "/bin/sh",
                  image_id, "-c", f"chown {uid}:{gid} " + " ".join("/" + kind for kind in names)
                  + " && chmod 700 " + " ".join("/" + kind for kind in names)])
    facts = {kind: volume_fact(name, candidate) for kind, name in names.items()}
    paths = {names[kind]: fact[1] for kind, fact in facts.items()}
    require(len(set(paths.values())) == len(names), "Protected Docker volume roots are aliased.")
    close_completed_jobs(store, pending, candidate)
    assert_no_volume_writers(paths)
    for path in paths.values():
        require(not os.listdir(path), "Fresh protected volume unexpectedly contains data.")
    roots = {kind: fact[0] for kind, fact in facts.items()}
    if plan is not None:
        stage_private_inputs(store, candidate, plan, private_inputs, paths, names)
    env = prepare_environment(candidate, spec, roots)
    args = ["--pull", "never", "--network", "none", "--user", f"{uid}:{gid}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    retained_job(store, pending, candidate, "jobInit",
                 [*args, *runtime_mounts(names), image_id, "remote-init"], timeout=45)
    read_mounts = runtime_mounts(names, readonly=True)
    result = json.loads(docker_observe("run", "--rm", *args, *read_mounts, image_id,
                                       "remote-evidence", timeout=30))
    origin = urlsplit(candidate["publicOrigin"])
    expected_scope = hashlib.sha256("\n".join([
        "1", candidate["ownerRepo"], candidate["appSlug"], candidate["environment"],
        candidate["storeId"], candidate["policyInventorySha256"], candidate["targetHostIdSha256"],
        candidate["daemonIdSha256"], roots["data"], roots["control"], "/data", "/control",
        candidate["publicOrigin"], str(origin.port or 443),
    ]).encode("utf-8")).hexdigest()
    require(result.get("phase") == "prepared" and result.get("accounts") == 0
            and result.get("storeId") == candidate["storeId"]
            and result.get("IdentitySha256") == expected_scope,
            "Fresh application did not prove exact prepared Auth state and zero accounts.")
    require(type(result.get("keyCount")) is int, "Verified prepared key count is unavailable.")
    key_status(result)
    close_completed_jobs(store, pending, candidate)
    assert_no_volume_writers(paths)
    require({kind: volume_fact(name, candidate)[0] for kind, name in names.items()} == roots,
            "Protected storage identity changed during initialization.")
    verify_host_identity(candidate)
    auxiliary = {}
    if plan is not None:
        require(digest_file(Path(paths[names["secret"]]) / "pf-google-client-secret",
                            uid=uid, gid=gid, limit=16384) == plan["clientMaterialSha256"],
                "Private OIDC material changed during preparation.")
        tls_inputs(store, plan)
        auxiliary = {"oidcRootSha256": roots["secret"], "backupRootSha256": roots["backup"],
                     "clientMaterialSha256": plan["clientMaterialSha256"]}
    return store.complete(pending["operationId"], identity=store._expected_identity(), evidence={
        **auxiliary, "dataRootObservationSha256": roots["data"],
        "controlRootObservationSha256": roots["control"],
        "dataVolume": names["data"], "controlVolume": names["control"],
        "scopeIdentitySha256": expected_scope, "preparedAccounts": "0",
        "earliestExpiry": result["earliestExpiry"], "keyCount": str(result["keyCount"]),
        "proofSha256": digest_file(Path(paths[names["control"]]) / "keyring.proof",
                                   uid=uid, gid=gid, limit=8192),
    })

def runtime_plan(candidate, spec):
    require(request["nonProduction"] is True and
            hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                == candidate["specSha256"],
            "Exact reviewed private runtime specification required.")
    plan = spec["runtime"]
    require(candidate["environment"] == "disposable" or
            (not any(plan[key] for key in ("syntheticProviderName", "syntheticProviderId",
                                          "syntheticNetworkName", "syntheticNetworkId"))
             and "@sha256:" in spec["imageReference"]),
            "Real private mode requires an immutable registry image and no synthetic provider.")
    names = [spec["dataVolume"], spec["controlVolume"], plan["applicationName"],
             plan["proxyName"], plan["networkName"], plan["secretVolume"], plan["backupVolume"]]
    require(len(set(names)) == len(names) and
            all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}", name) for name in names),
            "Protected private runtime resource names are invalid or aliased.")
    image = inspect_one("image", spec["imageReference"])
    require(image["Id"] == "sha256:" + candidate["imageConfigIdSha256"] and
            (candidate["environment"] == "disposable" and spec["imageReference"] == image["Id"]
             or spec["imageReference"] in (image.get("RepoDigests") or [])),
            "Reviewed immutable application image changed.")
    proxy = inspect_one("image", plan["proxyImage"])
    require(proxy["Id"] == "sha256:" + plan["proxyImageId"] and
            any(digest.rsplit("@", 1)[-1] == plan["proxyImage"].rsplit("@", 1)[-1]
                for digest in proxy.get("RepoDigests", [])),
            "Reviewed proxy image changed.")
    return plan

def private_file(path, *, uid=0, gid=0, limit=1048576):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            info.st_uid == uid and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o600 and
            0 < info.st_size <= limit and os.path.realpath(path) == str(path),
            "Private runtime input is missing, linked, oversized or not owned.")
    return path.read_bytes()

def digest_file(path, **kwargs):
    return hashlib.sha256(private_file(path, **kwargs)).hexdigest()

def tls_inputs(store, plan):
    root = store.remote_auth_root / "private-inputs"
    directory = root / store.store_id
    for path in (root, directory):
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
                and stat.S_IMODE(info.st_mode) == 0o700 and os.path.realpath(path) == str(path),
                "Private TLS input directory is unsafe.")
    for name, field in (("server.crt", "certificateSha256"),
                        ("server.key", "keySha256"), ("ca.crt", "caSha256")):
        require(digest_file(directory / name) == plan[field], "Reviewed private TLS input changed.")
    return directory

def protected_inputs(store, candidate, spec, state):
    plan = runtime_plan(candidate, spec)
    names = {"data": spec["dataVolume"], "control": spec["controlVolume"],
             "secret": plan["secretVolume"], "backup": plan["backupVolume"]}
    facts = {kind: volume_fact(name, candidate) for kind, name in names.items()}
    paths = {names[kind]: fact[1] for kind, fact in facts.items()}
    require(len(set(paths.values())) == len(paths), "Protected runtime volume roots are aliased.")
    roots = {kind: fact[0] for kind, fact in facts.items()}
    expected = state["resourceIdentity"]
    require(expected == {"dataRootObservationSha256": roots["data"],
                         "controlRootObservationSha256": roots["control"]},
            "Protected store/control root identity changed.")
    require(set(os.listdir(facts["secret"][1])) == {"pf-google-client-secret"},
            "Exact private OIDC secret file required.")
    client_material = digest_file(Path(facts["secret"][1]) / "pf-google-client-secret",
                uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=16384)
    require(client_material == plan["clientMaterialSha256"], "Reviewed OIDC client material changed.")
    proof = digest_file(Path(facts["control"][1]) / "keyring.proof",
                        uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=8192)
    tls = tls_inputs(store, plan)
    prior = (state.get("lastResult") or {}).get("evidence", {})
    for key, actual in (("oidcRootSha256", roots["secret"]), ("backupRootSha256", roots["backup"]),
                        ("clientMaterialSha256", client_material), ("proofSha256", proof)):
        require(key not in prior or prior[key] == actual, "Protected runtime material identity changed.")
    roots["material"] = client_material
    roots["proof"] = proof
    return plan, names, paths, roots, tls, prior

def runtime_mounts(names, *, readonly=False, secret=False, backup=False):
    mounts = []
    for kind in ("data", "control"):
        mounts += ["--mount", f"type=volume,source={names[kind]},target=/{kind},volume-nocopy"
                   + (",readonly" if readonly else "")]
    if secret:
        mounts += ["--mount", f"type=volume,source={names['secret']},target=/run/secrets,readonly,volume-nocopy"]
    if backup:
        mounts += ["--mount", f"type=volume,source={names['backup']},target=/backup,volume-nocopy"]
    return mounts

def app_environment(candidate, spec, roots, proxy=None):
    env = prepare_environment(candidate, spec, roots)
    if proxy is not None:
        env.update({
            "ASPNETCORE_URLS": "http://0.0.0.0:8080",
            "ProjectForge__Authentication__TrustedProxyIp": proxy,
            "ProjectForge__Authentication__Google__ClientSecretFile": "/run/secrets/pf-google-client-secret",
        })
        if spec["runtime"]["syntheticProviderId"]:
            env["PF_TEST_OIDC_METADATA_ADDRESS"] = "http://caddy:8080/oidc/.well-known/openid-configuration"
    return env

def env_args(env):
    return [item for key, value in env.items() for item in ("--env", f"{key}={value}")]

def effect_fingerprint(info):
    # Bind the reviewed execution/custody configuration, not Docker's entire
    # inspect serialization (which can change at create/start/exit).
    # Exact container ID, immutable image, ownership, command, environment,
    # security, namespace, network and storage configuration remain bound.
    fields = {key: info[key] for key in ("Id", "Name", "Image")}
    config = info["Config"]
    host = info["HostConfig"]
    fields["Config"] = {key: config.get(key) for key in (
        "User", "Entrypoint", "Cmd", "Env", "WorkingDir", "Labels",
        "Tty", "OpenStdin", "StdinOnce", "Healthcheck", "StopSignal",
        "StopTimeout", "Volumes", "ExposedPorts")}
    fields["HostConfig"] = {key: host.get(key) for key in (
        "AutoRemove", "RestartPolicy", "Privileged", "ReadonlyRootfs",
        "NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode",
        "CgroupnsMode", "Runtime", "Init", "Isolation",
        "PublishAllPorts", "PortBindings", "Binds", "Mounts", "Tmpfs",
        "VolumesFrom", "VolumeDriver", "CapAdd", "CapDrop", "SecurityOpt",
        "GroupAdd", "Devices", "DeviceRequests", "DeviceCgroupRules",
        "MaskedPaths", "ReadonlyPaths", "Sysctls", "ExtraHosts", "Links",
        "Dns", "DnsOptions", "DnsSearch")}
    # These optional empty collections can be represented as null, [] or
    # omitted. No nonempty setting is normalized away.
    for key in ("Binds", "Mounts", "VolumesFrom", "CapAdd", "CapDrop",
                "SecurityOpt", "GroupAdd", "Devices", "DeviceRequests",
                "DeviceCgroupRules", "ExtraHosts", "Links", "Dns",
                "DnsOptions", "DnsSearch"):
        if fields["HostConfig"][key] is None:
            fields["HostConfig"][key] = []
    for key in ("PortBindings", "Tmpfs", "Sysctls"):
        if fields["HostConfig"][key] is None:
            fields["HostConfig"][key] = {}
    # Bind exact effective mounts. Mode text is redundant with RW and the
    # declared HostConfig mount options. Named-volume source is independently
    # checked against the owned Docker volume at every identity observation.
    fields["Mounts"] = sorted([
        {key: mount.get(key) for key in ("Type", "Name", "Destination", "Driver", "RW", "Propagation")}
        | ({"Source": mount.get("Source")} if mount["Type"] != "volume" else {})
        for mount in info["Mounts"]], key=lambda mount: mount["Destination"])
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def verify_effect_mounts(info, candidate):
    for mount in info["Mounts"]:
        if mount["Type"] == "volume":
            _, source = volume_path(mount["Name"], candidate)
            require(mount.get("Source") == source,
                    "Recorded protected container volume source changed.")

def remember_container(store, pending, candidate, role, prefix, cid):
    require(re.fullmatch(r"[0-9a-f]{64}", cid), "Exact created container identity required.")
    info = inspect_one("container", cid)
    require(info["Id"] == cid and not info["HostConfig"]["AutoRemove"] and
            info["HostConfig"]["RestartPolicy"]["Name"] == "no" and not info["State"]["Running"],
            "New protected container must be retained, stopped and never automatically restarted.")
    require_labels(info, runtime_labels(candidate, role))
    verify_effect_mounts(info, candidate)
    store.record_effects(pending["operationId"], {prefix + "ContainerId": cid,
                         prefix + "ConfigSha256": effect_fingerprint(info)})
    return cid

def verified_effect_container(candidate, cid, fingerprint):
    info = inspect_one("container", cid)
    require(info["Id"] == cid and effect_fingerprint(info) == fingerprint and
            not info["HostConfig"]["AutoRemove"] and
            info["HostConfig"]["RestartPolicy"]["Name"] == "no",
            "Recorded protected container identity/configuration changed.")
    require_labels(info, {"com.project-forge.remote-auth.store": candidate["storeId"]})
    verify_effect_mounts(info, candidate)
    return info

def retained_job(store, pending, candidate, prefix, args, *, input_text=None, timeout=60):
    # No user-provided job name, command or receipt. Create first, durably
    # record exact identity before executing, keep ambiguous jobs for HOLD.
    role = prefix
    name = "pf-auth-" + candidate["storeId"] + "-" + pending["operationId"] + "-" + prefix.lower()
    cid = docker_observe("create", "--name", name, "--restart", "no",
                        *label_args(runtime_labels(candidate, role)), *args)
    remember_container(store, pending, candidate, role, prefix, cid)
    flags = ["--attach"] + (["--interactive"] if input_text is not None else [])
    output = docker_observe("start", *flags, cid, timeout=timeout, input_text=input_text)
    effects = store.inspect()["pending"]["effects"]
    info = verified_effect_container(candidate, cid, effects[prefix + "ConfigSha256"])
    require(not info["State"]["Running"] and info["State"]["Status"] == "exited" and
            info["State"]["ExitCode"] == 0 and not info["State"]["OOMKilled"] and
            not info["State"]["Error"], "Protected one-shot job did not complete cleanly.")
    return output

def close_completed_jobs(store, pending, candidate):
    # Called only after the operation-specific result has been verified.
    effects = store.inspect()["pending"].get("effects", {})
    for prefix in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate"):
        if prefix + "ContainerId" not in effects or prefix + "Closed" in effects:
            continue
        cid = effects[prefix + "ContainerId"]
        info = verified_effect_container(candidate, cid, effects[prefix + "ConfigSha256"])
        require(not info["State"]["Running"] and info["State"]["Status"] == "exited" and
                info["State"]["ExitCode"] == 0 and not info["State"]["OOMKilled"] and
                not info["State"]["Error"], "Protected one-shot job closure is uncertain.")
        # Retain identity and proven clean exit even if remove acknowledgement
        # or the final journal receipt is lost. Never remove a running job.
        store.record_effects(pending["operationId"], {prefix + "Closed": "yes"})
        docker_observe("container", "rm", cid)

def app_job(candidate, spec, roots, names, mode, *, readonly=False, backup=False, selection=None,
            store=None, pending=None):
    env = app_environment(candidate, spec, roots)
    if backup:
        env["ProjectForge__Authentication__Remote__MaintenanceBackupRoot"] = "/backup"
    args = ["--pull", "never", "--network", "none",
            "--user", f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}',
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    if selection is not None:
        args += ["-i"]
    args += [*env_args(env), *runtime_mounts(names, readonly=readonly, backup=backup),
             "sha256:" + candidate["imageConfigIdSha256"], mode]
    if mode in ("remote-admin-arm", "remote-enroll", "remote-rotate"):
        require(store is not None and pending is not None, "Protected job requires durable intent.")
        prefix = {"remote-admin-arm": "jobArm", "remote-enroll": "jobEnroll",
                  "remote-rotate": "jobRotate"}[mode]
        return retained_job(store, pending, candidate, prefix, args,
                            input_text=None if selection is None else json.dumps(selection))
    require(mode in ("remote-select", "remote-evidence", "remote-maintenance-evidence"),
            "Unsupported protected application observation.")
    return docker_observe("run", "--rm", *args, timeout=60)

def key_status(observation):
    count = int(observation["keyCount"])
    expiry = datetime.fromisoformat(observation["earliestExpiry"].replace("Z", "+00:00"))
    require(1 <= count <= 128 and expiry.tzinfo is not None,
            "Verified remote key inventory or expiry is malformed.")
    now = datetime.now(timezone.utc)
    return {"keyCount": count, "earliestExpiry": observation["earliestExpiry"],
            "maintenanceRequired": expiry <= now,
            "maintenanceRecommended": expiry <= now + timedelta(days=7),
            "retentionReviewRequired": count >= 127}

def auth_observation(candidate, spec, roots, names, phase, accounts=None, *, maintenance=False):
    mode = "remote-maintenance-evidence" if maintenance else "remote-evidence"
    result = json.loads(app_job(candidate, spec, roots, names, mode, readonly=True))
    origin = urlsplit(candidate["publicOrigin"])
    expected_scope = hashlib.sha256("\n".join([
        "1", candidate["ownerRepo"], candidate["appSlug"], candidate["environment"],
        candidate["storeId"], candidate["policyInventorySha256"], candidate["targetHostIdSha256"],
        candidate["daemonIdSha256"], roots["data"], roots["control"], "/data", "/control",
        candidate["publicOrigin"], str(origin.port or 443),
    ]).encode()).hexdigest()
    require(result.get("phase") == phase and type(result.get("accounts")) is int and
            (result["accounts"] == accounts if accounts is not None else result["accounts"] >= 1)
            and result.get("storeId") == candidate["storeId"]
            and result.get("IdentitySha256") == expected_scope,
            "Application Auth phase, account count or scope observation differs.")
    require(type(result.get("keyCount")) is int, "Verified remote key count is unavailable.")
    key_status(result)
    return result

def private_bridge(candidate, plan):
    network = inspect_one("network", plan["networkName"])
    require(network["Name"] == plan["networkName"] and network["Driver"] == "bridge" and
            network["Scope"] == "local" and not network["Internal"] and not network.get("EnableIPv6"),
            "Exact isolated IPv4 private bridge required.")
    require_labels(network, runtime_labels(candidate, "network"))
    options = network.get("Options") or {}
    require(options.get("com.docker.network.bridge.gateway_mode_ipv4") == "nat" and
            not options.get("com.docker.network.bridge.trusted_host_interfaces") and
            options.get("com.docker.network.bridge.enable_ip_masquerade", "true") == "true",
            "Unsupported private bridge routing configuration.")
    configs = network["IPAM"]["Config"]
    require(len(configs) == 1, "Exact private IPv4 bridge gateway required.")
    subnet = ipaddress.IPv4Network(configs[0]["Subnet"])
    gateway = ipaddress.IPv4Address(configs[0]["Gateway"])
    require(gateway in subnet and gateway not in (subnet.network_address, subnet.broadcast_address),
            "Invalid private bridge gateway.")
    return network, str(gateway), str(subnet)

def private_caddy_config(candidate, plan):
    authority = urlsplit(candidate["publicOrigin"]).netloc
    app = plan["applicationName"]
    provider = plan["syntheticProviderName"]
    _, gateway, subnet = private_bridge(candidate, plan)
    # Enforce original HTTP authority and raw connection peer BEFORE canonical
    # headers are synthesized. Only trusted host loopback forwarding enters TLS.
    # Foreign direct routing never receives an Auth response.
    text = "{\n  auto_https disable_redirects\n}\n"
    if provider:
        text += (":8080 {\n  route {\n    @foreign not remote_ip " + subnet + "\n"
                 "    respond @foreign 403\n"
                 '    @wrong expression `{http.request.hostport} != "caddy:8080"`\n'
                 "    respond @wrong 421\n"
                 "    handle /oidc/* {\n      reverse_proxy " + provider + ":8080\n    }\n"
                 "    respond 404\n  }\n}\n")
    text += (":443 {\n  tls /etc/caddy/tls/server.crt /etc/caddy/tls/server.key\n  route {\n"
             "    @foreign not remote_ip 127.0.0.1 " + gateway + "\n    respond @foreign 403\n"
             '    @wrong expression `{http.request.hostport} != "' + authority + '"`\n'
             "    respond @wrong 421\n")
    if provider:
        text += "    handle /oidc/* {\n      reverse_proxy " + provider + ":8080\n    }\n"
    text += ("    handle {\n      reverse_proxy " + app + ":8080 {\n"
             + "        header_up Host " + authority + "\n"
             + "        header_up X-Forwarded-Host " + authority + "\n"
             + "        header_up X-Forwarded-Proto https\n"
             + "        header_up X-Forwarded-For {remote_host}\n"
             + "        header_up X-Real-IP {remote_host}\n"
             + "      }\n    }\n  }\n}\n")
    return text.encode("utf-8")

def exact_caddy_file(candidate, plan, tls, *, create=False):
    path = tls / "Caddyfile"
    content = private_caddy_config(candidate, plan)
    if create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(tls, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    require(private_file(path) == content, "Exact private proxy configuration changed.")
    return hashlib.sha256(content).hexdigest()

def runtime_labels(candidate, kind):
    return {"com.project-forge.remote-auth.store": candidate["storeId"],
            "com.project-forge.remote-auth.role": kind}

def label_args(labels):
    return [item for key, value in labels.items() for item in ("--label", f"{key}={value}")]

def require_labels(info, expected):
    labels = info.get("Config", {}).get("Labels") or info.get("Labels") or {}
    require(all(labels.get(key) == value for key, value in expected.items()),
            "Remote Auth runtime ownership label changed.")

def observe_network(candidate, plan, network_id, *, active=None, expected=()):
    network, _, _ = private_bridge(candidate, plan)
    require(network["Id"] == network_id, "Dedicated private Auth network changed.")
    actual = set((network.get("Containers") or {}).keys())
    if active is not None:
        require(actual == set(expected), "Unexpected private backend network attachment.")
    return network

def synthetic_provider(plan, proxy_id=None):
    if not plan["syntheticProviderId"]:
        return
    provider = inspect_one("container", plan["syntheticProviderId"])
    network = inspect_one("network", plan["syntheticNetworkId"])
    require(provider["Id"] == plan["syntheticProviderId"] and
            provider["Name"] == "/" + plan["syntheticProviderName"] and provider["State"]["Running"] and
            network["Id"] == plan["syntheticNetworkId"] and network["Name"] == plan["syntheticNetworkName"]
            and network["Driver"] == "bridge" and network["Internal"],
            "Exact synthetic provider binding changed.")
    expected = {plan["syntheticProviderId"]}
    if proxy_id is not None:
        expected.add(proxy_id)
    require(set((network.get("Containers") or {}).keys()) == expected,
            "Synthetic provider network has unexpected attachments.")

def proxy_address(plan, proxy_id, network_id):
    info = inspect_one("container", proxy_id)
    endpoint = info["NetworkSettings"]["Networks"][plan["networkName"]]
    require(info["State"]["Running"] and endpoint["NetworkID"] == network_id,
            "Dedicated proxy endpoint is unavailable.")
    address = ipaddress.IPv4Address(endpoint["IPAddress"])
    require(not address.is_loopback and not address.is_unspecified and not address.is_multicast,
            "Invalid private proxy peer.")
    return str(address)

def start_proxy(store, pending, candidate, plan, tls, network_id):
    mounts = ["--mount", f"type=bind,source={tls},target=/etc/caddy/tls,readonly",
              "--mount", f"type=bind,source={tls / 'Caddyfile'},target=/etc/caddy/Caddyfile,readonly"]
    common = ["--pull", "never", "--user", "0:0", "--cap-drop", "ALL",
              "--cap-add", "DAC_OVERRIDE", "--cap-add", "NET_BIND_SERVICE",
              "--security-opt", "no-new-privileges", *mounts]
    image = "sha256:" + plan["proxyImageId"]
    docker_observe("run", "--rm", "--network", "none", *common, "--entrypoint", "caddy",
                   image, "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
    cid = docker_observe("create", "--name", plan["proxyName"], "--network", network_id,
                         "--network-alias", "caddy", "--restart", "no",
                         "--publish", f'127.0.0.1:{plan["loopbackPort"]}:443',
                         *common, *label_args(runtime_labels(candidate, "proxy")),
                         "--tmpfs", "/data", "--tmpfs", "/config",
                         "--env", "XDG_DATA_HOME=/data", "--env", "XDG_CONFIG_HOME=/config", image)
    remember_container(store, pending, candidate, "proxy", "caddy", cid)
    docker_observe("start", cid)
    if plan["syntheticProviderId"]:
        docker_observe("network", "connect", plan["syntheticNetworkId"], cid)
    verified_effect_container(candidate, cid, store.inspect()["pending"]["effects"]["caddyConfigSha256"])
    return cid

def start_application(store, pending, candidate, spec, plan, names, roots, network_id, address, mode):
    cid = docker_observe("create", "--pull", "never", "--name", plan["applicationName"],
                         "--network", network_id, "--network-alias", plan["applicationName"],
                         "--restart", "no", "--user", f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}',
                         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         *label_args(runtime_labels(candidate, "application")),
                         *runtime_mounts(names, secret=True), *env_args(app_environment(candidate, spec, roots, address)),
                         "sha256:" + candidate["imageConfigIdSha256"], mode)
    remember_container(store, pending, candidate, "application", "app", cid)
    docker_observe("start", cid)
    verified_effect_container(candidate, cid, store.inspect()["pending"]["effects"]["appConfigSha256"])
    return cid

def capability_names(values):
    # Docker clients may preserve the legacy spelling or normalize CAP_.
    # Compare exact capability sets, not their presentation.
    return {value.removeprefix("CAP_") for value in (values or [])}

def verify_private_proxy(proxy, plan, caddy_id):
    require(proxy["Id"] == caddy_id and proxy["Name"] == "/" + plan["proxyName"] and
            proxy["Image"] == "sha256:" + plan["proxyImageId"] and proxy["Config"]["User"] == "0:0",
            "Exact private proxy container identity changed.")
    require(proxy["HostConfig"]["PortBindings"] == {"443/tcp": [
                {"HostIp": "127.0.0.1", "HostPort": str(plan["loopbackPort"])}]} and
            not proxy["HostConfig"].get("PublishAllPorts"),
            "Exact private proxy loopback publication changed.")
    require(capability_names(proxy["HostConfig"].get("CapAdd")) ==
            {"DAC_OVERRIDE", "NET_BIND_SERVICE"},
            "Exact private proxy capability allowlist changed.")

def container_state(info, *, running=None):
    state = info["State"]
    if running is not None:
        require(state["Running"] is running, "Protected runtime phase differs from actual process state.")
    if not state["Running"]:
        require(state["Status"] == "exited" and state["ExitCode"] == 0 and
                not state["OOMKilled"] and not state["Error"],
                "Protected runtime did not exit cleanly; explicit recovery required.")
    config = info["HostConfig"]
    require(config["RestartPolicy"]["Name"] == "no" and not config["Privileged"] and
            capability_names(config.get("CapDrop")) == {"ALL"} and
            bool({"no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"}
                 & set(config.get("SecurityOpt") or [])) and
            not ({"no-new-privileges=false", "no-new-privileges:false"}
                 & set(config.get("SecurityOpt") or [])),
            "Protected runtime configuration drifted.")
    return state["Running"]

def observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence, *,
                 mode, app_running=None, proxy_running=None):
    app_id, caddy_id, network_id, address = (evidence[key] for key in
        ("appContainerId", "caddyContainerId", "networkId", "trustedProxyAddress"))
    for value in (app_id, caddy_id, network_id):
        require(re.fullmatch(r"[0-9a-f]{64}", value), "Invalid recorded runtime identity.")
    app, proxy = inspect_one("container", app_id), inspect_one("container", caddy_id)
    require(app["Id"] == app_id and app["Name"] == "/" + plan["applicationName"] and
            app["Image"] == "sha256:" + candidate["imageConfigIdSha256"] and
            app["Config"]["Cmd"] == [mode] and
            app["Config"]["User"] == f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}' and
            not app["HostConfig"]["PortBindings"] and not app["HostConfig"].get("CapAdd"),
            "Exact protected application identity or admission configuration changed.")
    verify_private_proxy(proxy, plan, caddy_id)
    require_labels(app, runtime_labels(candidate, "application"))
    require_labels(proxy, runtime_labels(candidate, "proxy"))
    running_app = container_state(app, running=app_running)
    running_proxy = container_state(proxy, running=proxy_running)
    expected = {"/data": (names["data"], True), "/control": (names["control"], True),
                "/run/secrets": (names["secret"], False)}
    actual = {m["Destination"]: (m.get("Name"), m["RW"]) for m in app["Mounts"]
              if m["Type"] == "volume"}
    require(actual == expected and len(app["Mounts"]) == len(expected) and
            all(m["Source"] == paths[m["Name"]] for m in app["Mounts"]),
            "Protected application mounts changed.")
    proxy_binds = {m["Destination"]: m["Source"] for m in proxy["Mounts"]
                   if m["Type"] == "bind" and not m["RW"]}
    require(proxy_binds == {"/etc/caddy/tls": str(tls),
                            "/etc/caddy/Caddyfile": str(tls / "Caddyfile")} and
            all(m["Type"] == "tmpfs" or (m["Type"] == "bind" and not m["RW"])
                for m in proxy["Mounts"]),
            "Private proxy mounts changed.")
    expected_env = app_environment(candidate, spec, roots, address)
    actual_env = dict(item.split("=", 1) for item in app["Config"]["Env"])
    require(all(actual_env.get(k) == v for k, v in expected_env.items()) and
            all(k in expected_env for k in actual_env if
                k.startswith(("ProjectForge__Authentication__", "PF_TEST_"))),
            "Protected application configuration changed.")
    require(set(app["NetworkSettings"]["Networks"]) == {plan["networkName"]} and
            set(proxy["NetworkSettings"]["Networks"]) == ({plan["networkName"], plan["syntheticNetworkName"]}
                if plan["syntheticProviderId"] else {plan["networkName"]}),
            "Dedicated Auth network membership changed.")
    proxy_net = proxy["NetworkSettings"]["Networks"][plan["networkName"]]
    require(proxy_net["NetworkID"] == network_id and
            (not running_proxy or proxy_net["IPAddress"] == address) and
            app["NetworkSettings"]["Networks"][plan["networkName"]]["NetworkID"] == network_id,
            "Exact protected proxy peer or backend network changed.")
    expected_members = [cid for cid, running in ((app_id, running_app), (caddy_id, running_proxy)) if running]
    observe_network(candidate, plan, network_id, active=True, expected=expected_members)
    synthetic_provider(plan, caddy_id if running_proxy else None)
    require(exact_caddy_file(candidate, plan, tls) == evidence["proxyConfigSha256"],
            "Private proxy configuration identity changed.")
    assert_no_volume_writers(paths, allowed=(app_id,))
    return running_app, running_proxy

def private_health(candidate, plan, tls):
    origin = urlsplit(candidate["publicOrigin"])
    context = ssl.create_default_context(cafile=str(tls / "ca.crt"))
    deadline = time.monotonic() + 30
    last = "not-observed"
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", plan["loopbackPort"]), timeout=3) as raw:
                with context.wrap_socket(raw, server_hostname=origin.hostname) as connection:
                    connection.sendall(("GET /health HTTP/1.1\r\nHost: " + origin.netloc +
                                        "\r\nConnection: close\r\n\r\n").encode("ascii"))
                    response = http.client.HTTPResponse(connection)
                    response.begin()
                    last = "http-" + str(response.status)
                    if response.status == 200:
                        if b"healthy" in response.read(4096):
                            return
                        last = "http-200-unexpected-health-body"
        except ssl.SSLCertVerificationError:
            last = "certificate-verification"
        except ssl.SSLError:
            last = "tls-handshake"
        except TimeoutError:
            last = "connection-timeout"
        except ConnectionRefusedError:
            last = "connection-refused"
        except http.client.HTTPException:
            last = "http-protocol"
        except OSError:
            last = "transport-error"
        time.sleep(0.2)
    # Report only bounded, fixed classifications, never raw logs, headers,
    # environment, paths, keys, certificate contents or application responses.
    details = [last]
    for role, name in (("app", plan["applicationName"]), ("proxy", plan["proxyName"])):
        try:
            info = inspect_one("container", name)
            require_labels(info, runtime_labels(candidate, "application" if role == "app" else "proxy"))
            cid = info["Id"]
            require(re.fullmatch(r"[0-9a-f]{64}", cid), "Invalid diagnostic container identity.")
            state = info["State"]
            details.append(role + "-running=" + str(state["Running"] is True))
            details.append(role + "-exit=" + str(int(state["ExitCode"])))
            completed = subprocess.run(
                ["docker", "--host", "unix:///var/run/docker.sock", "logs", "--tail", "40", cid],
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
                capture_output=True, text=True, timeout=3, check=False)
            logs = (completed.stdout + completed.stderr).lower()
            for marker, category in (
                ("remote_auth_fixture_stage=admitted", "admitted"),
                ("remote_auth_fixture_stage=pipeline", "pipeline"),
                ("remote_auth_fixture_stage=services", "services"),
                ("remote_auth_fixture_stage=lease", "lease"),
                ("remote_auth_fixture_stage=scope", "scope"),
                ("permission denied", "permission"),
                ("unauthorizedaccessexception", "access"),
                ("invalidoperationexception", "invalid-operation"),
                ("ioexception", "io-error"),
                ("connection refused", "upstream-refused"),
                ("no such host", "upstream-dns"),
                ("address already in use", "address-in-use"),
            ):
                if marker in logs:
                    details.append(role + "-" + category)
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            details.append(role + "-diagnostic-unavailable")
    raise RuntimeError("Exact private HTTPS application admission was not observed: " + ", ".join(details))

def complete_runtime(store, candidate, pending, roots, paths, evidence, names):
    require({kind: volume_fact(name, candidate)[0] for kind, name in names.items()}
            == {kind: roots[kind] for kind in names},
            "Protected root identity changed during lifecycle effect.")
    proof = digest_file(Path(paths[names["control"]]) / "keyring.proof",
                        uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=8192)
    material = digest_file(Path(paths[names["secret"]]) / "pf-google-client-secret",
                           uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=16384)
    require(material == roots["material"] and
            (proof != roots["proof"] if pending["action"] == "rotate" else proof == roots["proof"]),
            "Protected client material or key proof changed unexpectedly.")
    verify_host_identity(candidate)
    effects = store.inspect()["pending"].get("effects", {})
    for key in ("appConfigSha256", "caddyConfigSha256"):
        if key in effects:
            evidence[key] = effects[key]
    return store.complete(pending["operationId"], identity=store._expected_identity(), evidence={
        **evidence, "dataRootObservationSha256": roots["data"],
        "controlRootObservationSha256": roots["control"],
        "oidcRootSha256": roots["secret"], "backupRootSha256": roots["backup"],
        "clientMaterialSha256": material, "proofSha256": proof,
    })

def held_runtime(store, candidate, spec, state):
    # Stop-only inspection deliberately does not run Auth, read proof bytes,
    # restart anything, or attempt to decide whether the pending effect succeeded.
    require(state["phase"] == "HOLD" and state["holdReasons"] == ["pending-operation"],
            "Exact pending operation required for bounded stop-only recovery.")
    pending = state["pending"]
    plan = runtime_plan(candidate, spec)
    prior = (state.get("lastResult") or {}).get("evidence", {})
    effects = pending.get("effects", {})
    records = {}
    for source in (prior, effects):
        for prefix, role, name in (
            ("caddy", "proxy", plan["proxyName"]),
            ("app", "application", plan["applicationName"]),
            *((job, job, "pf-auth-" + candidate["storeId"] + "-" + pending["operationId"] + "-" + job.lower())
              for job in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate")),
        ):
            key = prefix + "ContainerId"
            if key not in source:
                continue
            cid = source[key]
            fingerprint = source.get(prefix + "ConfigSha256")
            require(re.fullmatch(r"[0-9a-f]{64}", cid) is not None and
                    isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None,
                    "Recorded recovery identity is incomplete.")
            records[cid] = (role, name, fingerprint)
    # Any created container not durably recorded before start is uncertain.
    # No lookup by name or label alone can grant stop authority.
    actual = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    owned = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc",
                    "--filter", "label=com.project-forge.remote-auth.store=" + candidate["storeId"]).splitlines())
    require(owned <= set(records) and owned == actual.intersection(records),
            "An unrecorded protected container or changed ownership prevents exact recovery.")
    actual_names = set(docker_observe("container", "ls", "--all", "--format", "{{.Names}}").splitlines())
    for role, name in (("application", plan["applicationName"]), ("proxy", plan["proxyName"])):
        if name in actual_names:
            require(any(cid in owned and entry[0] == role and entry[1] == name
                        for cid, entry in records.items()), "Protected runtime name has an unproven identity.")
    network_id = effects.get("networkId", prior.get("networkId"))
    network_names = set(docker_observe("network", "ls", "--format", "{{.Name}}").splitlines())
    if plan["networkName"] in network_names:
        require(isinstance(network_id, str), "Unrecorded private network prevents exact recovery.")
        observe_network(candidate, plan, network_id)
    elif network_id is not None:
        raise RuntimeError("Recorded private network is missing; explicit recovery required.")
    volumes = {"data": spec["dataVolume"], "control": spec["controlVolume"],
               "secret": plan["secretVolume"], "backup": plan["backupVolume"]}
    result = []
    for cid, (role, name, fingerprint) in records.items():
        if cid not in actual:
            result.append({"containerId": cid, "role": role, "state": "absent", "running": False})
            continue
        info = verified_effect_container(candidate, cid, fingerprint)
        require(info["Name"] == "/" + name and
                info["Image"] == "sha256:" + (plan["proxyImageId"] if role == "proxy"
                                              else candidate["imageConfigIdSha256"]),
                "Exact recovery container name or image changed.")
        require_labels(info, runtime_labels(candidate, role))
        for mount in info["Mounts"]:
            if mount["Type"] == "volume":
                require(mount["Name"] in volumes.values() and
                        volume_path(mount["Name"], candidate)[1] == mount["Source"],
                        "Protected recovery volume identity changed.")
        if state["resourceIdentity"] is not None:
            for kind in ("data", "control"):
                require(volume_fact(volumes[kind], candidate)[0] ==
                        state["resourceIdentity"][kind + "RootObservationSha256"],
                        "Protected recovery root identity changed.")
            for kind, key in (("secret", "oidcRootSha256"), ("backup", "backupRootSha256")):
                if key in prior:
                    require(volume_fact(volumes[kind], candidate)[0] == prior[key],
                            "Protected auxiliary recovery root identity changed.")
        result.append({"containerId": cid, "role": role, "state": info["State"]["Status"],
                       "running": info["State"]["Running"]})
    verify_host_identity(candidate)
    return {"phase": "HOLD", "admitted": False, "pendingOperationId": pending["operationId"],
            "pendingAction": pending["action"], "containers": sorted(result, key=lambda entry: entry["containerId"])}

def stop_held_runtime(store, candidate, spec, state):
    observed = held_runtime(store, candidate, spec, state)
    require(request["operationId"] == observed["pendingOperationId"],
            "Stop-only recovery authorization does not name the exact pending operation.")
    # Close proxy first, then exact app and one-shot writers; never remove
    # containers, clear HOLD, promote phase, retry an effect or alter data.
    for item in sorted(observed["containers"], key=lambda entry: entry["role"] != "proxy"):
        if item["running"]:
            # Re-observe under the same host/owner locks before every stop.
            fresh = held_runtime(store, candidate, spec, state)
            require(item in fresh["containers"], "Protected recovery process state changed.")
            docker_observe("stop", "--time", "10", item["containerId"])
    result = held_runtime(store, candidate, spec, state)
    require(not any(item["running"] for item in result["containers"]),
            "Exact protected stop-only isolation was not observed.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        require(probe.connect_ex(("127.0.0.1", spec["runtime"]["loopbackPort"])) != 0,
                "Private proxy listener has not closed.")
    require(store.inspect() == state, "Protected journal changed during stop-only recovery.")
    return result

def private_transition(store, candidate, operation, spec, selection=None):
    state = store.inspect()
    if operation == "observe" and state["phase"] == "HOLD":
        return held_runtime(store, candidate, spec, state)
    if operation == "recover-stop":
        return stop_held_runtime(store, candidate, spec, state)
    require(state["phase"] != "HOLD", "Unresolved protected Auth intent; explicit recovery required.")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state)
    if operation == "observe":
        phase = state["phase"]
        require(phase in ("capturing", "captured-stopped", "enrolled-stopped", "serving", "stopped"),
                "Private runtime has not been created.")
        mode = "remote-capture" if phase in ("capturing", "captured-stopped", "enrolled-stopped") else "remote-serve"
        expected_running = False if phase.endswith("stopped") else None
        app_running, proxy_running = observe_pair(
            candidate, spec, plan, names, paths, roots, tls, prior, mode=mode,
            app_running=expected_running, proxy_running=expected_running)
        key_evidence = prior
        if not app_running and not proxy_running and phase in ("captured-stopped", "enrolled-stopped", "stopped"):
            key_evidence = auth_observation(candidate, spec, roots, names,
                "captured" if phase == "captured-stopped" else "enrolled",
                0 if phase == "captured-stopped" else None, maintenance=True)
        keys = key_status(key_evidence)
        admitted = (phase in ("capturing", "serving") and app_running and proxy_running
                    and not keys["maintenanceRequired"])
        if admitted:
            private_health(candidate, plan, tls)
        return {"phase": phase, "appRunning": app_running, "proxyRunning": proxy_running,
                "admitted": admitted, "keys": keys, "binding": {
                    "appContainerId": prior["appContainerId"],
                    "caddyContainerId": prior["caddyContainerId"],
                    "networkId": prior["networkId"], "specSha256": candidate["specSha256"],
                    "remotePort": plan["loopbackPort"], "phase": phase}}
    expected_phase = {"capture-start": "prepared", "arm": "capturing",
                      "capture-stop": "capturing", "select": "captured-stopped",
                      "enroll": "captured-stopped", "serve": "enrolled-stopped",
                      "stop": "serving", "reconcile-stop": "serving",
                      "resume": "stopped", "rotate": "stopped"}[operation]
    require(state["phase"] == expected_phase, "Private Auth operation is not admitted in this phase.")
    if operation == "capture-start":
        assert_no_volume_writers(paths)
        require(not set(docker_observe("container", "ls", "--all", "--format", "{{.Names}}").splitlines())
                    & {plan["applicationName"], plan["proxyName"]} and
                plan["networkName"] not in docker_observe("network", "ls", "--format", "{{.Name}}").splitlines(),
                "Fresh private runtime resources already exist.")
        synthetic_provider(plan)
        prepared_evidence = auth_observation(candidate, spec, roots, names, "prepared", 0)
        pending = store.begin(operation)
        version = docker_observe("version", "--format", "{{.Server.Version}}")
        require(re.match(r"^[0-9]+\.", version) is not None and int(version.split(".")[0]) >= 28,
                "Private loopback publication requires Docker Engine 28 or newer.")
        network_id = docker_observe("network", "create", "--driver", "bridge", "--ipv6=false",
                                    "--opt", "com.docker.network.bridge.gateway_mode_ipv4=nat",
                                    *label_args(runtime_labels(candidate, "network")), plan["networkName"])
        observe_network(candidate, plan, network_id, active=True)
        store.record_effects(pending["operationId"], {"networkId": network_id})
        config_hash = exact_caddy_file(candidate, plan, tls, create=True)
        store.record_effects(pending["operationId"], {"proxyConfigSha256": config_hash})
        caddy_id = start_proxy(store, pending, candidate, plan, tls, network_id)
        address = proxy_address(plan, caddy_id, network_id)
        app_id = start_application(store, pending, candidate, spec, plan, names, roots, network_id, address, "remote-capture")
        evidence = {"appContainerId": app_id, "caddyContainerId": caddy_id,
                    "networkId": network_id, "trustedProxyAddress": address,
                    "proxyConfigSha256": config_hash,
                    "authPhase": prepared_evidence["phase"], "accounts": str(prepared_evidence["accounts"]),
                    "scopeIdentitySha256": prepared_evidence["IdentitySha256"],
                    "earliestExpiry": prepared_evidence["earliestExpiry"],
                    "keyCount": str(prepared_evidence["keyCount"])}
        private_health(candidate, plan, tls)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode="remote-capture", app_running=True, proxy_running=True)
        return complete_runtime(store, candidate, pending, roots, paths, evidence, names)

    # Every later operation re-observes the exact recorded pair, not a
    # client receipt, and preserves their binding across phase changes.
    evidence = {key: prior[key] for key in ("appContainerId", "caddyContainerId", "networkId",
                                           "trustedProxyAddress", "proxyConfigSha256")}
    for key in ("authPhase", "accounts", "scopeIdentitySha256", "earliestExpiry", "backupId", "keyCount",
                "appConfigSha256", "caddyConfigSha256"):
        if key in prior:
            evidence[key] = prior[key]
    app_id, caddy_id = evidence["appContainerId"], evidence["caddyContainerId"]
    mode = "remote-capture" if expected_phase in ("capturing", "captured-stopped", "enrolled-stopped") else "remote-serve"
    app_running = operation in ("arm", "capture-stop", "stop")
    proxy_running = app_running
    if operation == "reconcile-stop":
        app_running, proxy_running = False, None
    _, actual_proxy_running = observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                                          mode=mode, app_running=app_running, proxy_running=proxy_running)
    if operation in ("select", "enroll"):
        selected = json.loads(app_job(candidate, spec, roots, names, "remote-select"))
        if operation == "select":
            return {"selection": selected}
        require(selected == selection, "Selected administrator does not match the live stopped capture.")
    pending = store.begin(operation)
    response = None
    if operation == "arm":
        challenge = app_job(candidate, spec, roots, names, "remote-admin-arm", store=store, pending=pending)
        require(re.fullmatch(r"[0-9a-f]{64}", challenge), "Private administrator challenge is malformed.")
        response = {"challenge": challenge}
    elif operation in ("capture-stop", "stop", "reconcile-stop"):
        if actual_proxy_running:
            docker_observe("stop", caddy_id)
        if app_running:
            docker_observe("stop", app_id)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode=mode, app_running=False, proxy_running=False)
        observed_auth = auth_observation(candidate, spec, roots, names,
                         "captured" if operation == "capture-stop" else "enrolled",
                         0 if operation == "capture-stop" else None,
                         maintenance=operation != "capture-stop")
        evidence.update({"accounts": str(observed_auth["accounts"]), "authPhase": observed_auth["phase"],
                         "earliestExpiry": observed_auth["earliestExpiry"],
                         "keyCount": str(observed_auth["keyCount"])})
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            require(probe.connect_ex(("127.0.0.1", plan["loopbackPort"])) != 0,
                    "Private proxy listener has not closed.")
    elif operation == "enroll":
        app_job(candidate, spec, roots, names, "remote-enroll", selection=selection, store=store, pending=pending)
        observed_auth = auth_observation(candidate, spec, roots, names, "enrolled", 1)
        evidence.update({"accounts": str(observed_auth["accounts"]), "authPhase": observed_auth["phase"],
                         "earliestExpiry": observed_auth["earliestExpiry"],
                         "keyCount": str(observed_auth["keyCount"])})
    elif operation == "serve":
        observed_auth = auth_observation(candidate, spec, roots, names, "enrolled", 1)
        evidence.update({"earliestExpiry": observed_auth["earliestExpiry"],
                         "keyCount": str(observed_auth["keyCount"])})
        # Remove only the already verified stopped capture container; never
        # replace the enrolled store, network or dedicated proxy.
        docker_observe("container", "rm", app_id)
        assert_no_volume_writers(paths)
        docker_observe("start", caddy_id)
        require(proxy_address(plan, caddy_id, evidence["networkId"]) == evidence["trustedProxyAddress"],
                "Private proxy peer changed; no automatic rebind.")
        evidence["appContainerId"] = start_application(
            store, pending, candidate, spec, plan, names, roots, evidence["networkId"],
            evidence["trustedProxyAddress"], "remote-serve")
        private_health(candidate, plan, tls)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode="remote-serve", app_running=True, proxy_running=True)
    elif operation == "resume":
        observed_auth = auth_observation(candidate, spec, roots, names, "enrolled")
        evidence.update({"earliestExpiry": observed_auth["earliestExpiry"],
                         "keyCount": str(observed_auth["keyCount"])})
        docker_observe("start", caddy_id)
        require(proxy_address(plan, caddy_id, evidence["networkId"]) == evidence["trustedProxyAddress"],
                "Private proxy peer changed; no automatic rebind.")
        docker_observe("start", app_id)
        private_health(candidate, plan, tls)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode=mode, app_running=True, proxy_running=True)
    elif operation == "rotate":
        result = json.loads(app_job(candidate, spec, roots, names, "remote-rotate", backup=True,
                                    store=store, pending=pending))
        require(re.fullmatch(r"[0-9a-f]{32}", str(result.get("BackupId"))) and
                type(result.get("KeyCount")) is int and 2 <= result["KeyCount"] <= 128,
                "Remote key maintenance did not return bounded verified backup evidence.")
        observation = auth_observation(candidate, spec, roots, names, "enrolled")
        require(result.get("ScopeIdentitySha256") == observation["IdentitySha256"] and
                result.get("EarliestExpiry") == observation.get("earliestExpiry") and
                result["KeyCount"] == observation["keyCount"],
                "Remote key maintenance result differs from independent observation.")
        complete = Path(paths[names["backup"]]) / result["BackupId"] / "complete"
        require(private_file(complete, uid=candidate["runtimeUid"], gid=candidate["runtimeGid"],
                             limit=256).decode() == observation["IdentitySha256"] + ":" + candidate["storeId"],
                "Verified independent maintenance backup completion is missing.")
        evidence.update({"backupId": result["BackupId"], "keyCount": str(result["KeyCount"]),
                         "earliestExpiry": result["EarliestExpiry"]})
    # Always retain exact observed identities, including after arm or
    # maintenance. Private responses are never included in the journal.
    if operation in ("arm", "enroll", "rotate"):
        close_completed_jobs(store, pending, candidate)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode=mode, app_running=operation == "arm", proxy_running=operation == "arm")
    result = complete_runtime(store, candidate, pending, roots, paths, evidence, names)
    return result if response is None else {"state": result, **response}

def validate_lock_dir(path):
    info = os.stat(path, follow_symlinks=False)
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not Path(path).is_symlink(),
            "Host transition lock directory is unsafe.")
    require(os.path.realpath(path) == os.path.abspath(path),
            "Host transition lock directory has a linked ancestor.")

def acquire_lock(root, name, *, create=True):
    validate_lock_dir(root)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    fd = -1
    try:
        old_mask = os.umask(0o077)
        try:
            fd = os.open(name, os.O_RDWR | (os.O_CREAT if create else 0) | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=root_fd)
        finally:
            os.umask(old_mask)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
                and info.st_nlink == 1 and (stat.S_IMODE(info.st_mode) & 0o022) == 0,
                "Host transition lock inode is unsafe.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another host lifecycle operation holds the transition lock.") from exc
        named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        require((named.st_dev, named.st_ino) == (info.st_dev, info.st_ino),
                "Host transition lock path changed during acquisition.")
        return root_fd, fd, (info.st_dev, info.st_ino)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        os.close(root_fd)
        raise

def release_lock(root, name, root_fd, fd, identity):
    try:
        validate_lock_dir(root)
        named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        current = os.fstat(fd)
        require((named.st_dev, named.st_ino) == identity == (current.st_dev, current.st_ino),
                "Host transition lock path changed while held.")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        os.close(root_fd)

def verify_protected_root(path):
    parent = os.path.dirname(path)
    parent_info = os.stat(parent, follow_symlinks=False)
    require(stat.S_ISDIR(parent_info.st_mode) and parent_info.st_uid == 0
            and os.path.realpath(parent) == os.path.abspath(parent),
            "Protected host parent is unsafe.")
    info = os.stat(path, follow_symlinks=False)
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
            and stat.S_IMODE(info.st_mode) == 0o700
            and os.path.realpath(path) == os.path.abspath(path),
            "Protected host root is unavailable or unsafe.")

candidate = request["candidate"]
require(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", candidate["appSlug"]) is not None
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", candidate["environment"]) is not None,
        "Remote Auth application scope is malformed.")
lock_root = request["lockRoot"]
protected_root = request["protectedRoot"]
operation = request["operation"]
require(operation == "inspect" or
        (request["nonProduction"] is True and
         re.search(r"(?:^|-)(?:prod|production)(?:-|$)", candidate["environment"]) is None),
        "An explicit trusted non-Production environment is required.")
locks = []
try:
    if operation == "reserve":
        locks.append(("project-forge-platform.lock", *acquire_lock(
            lock_root, "project-forge-platform.lock")))
    app_lock_name = f'project-forge-app-{candidate["appSlug"]}--{candidate["environment"]}.lock'
    locks.append((app_lock_name, *acquire_lock(lock_root, app_lock_name, create=operation != "inspect")))
    verify_host_identity(candidate)
    if operation == "reserve":
        verify_protected_root(protected_root)
        assert_fresh_generic_scope(candidate)
    owner_uid = request["ownerUid"]
    owner_gid = request["ownerGid"]
    store = state_module.RemoteAuthOwnerState(
        owner_repo=candidate["ownerRepo"],
        app_slug=candidate["appSlug"],
        environment=candidate["environment"],
        target_host_id_sha256=candidate["targetHostIdSha256"],
        daemon_id_sha256=candidate["daemonIdSha256"],
        spec_sha256=candidate["specSha256"],
        store_id=candidate["storeId"],
        policy_inventory_sha256=candidate["policyInventorySha256"],
        data_root_plan_sha256=candidate["dataRootPlanSha256"],
        control_root_plan_sha256=candidate["controlRootPlanSha256"],
        public_origin=candidate["publicOrigin"],
        image_config_id_sha256=candidate["imageConfigIdSha256"],
        runtime_uid=candidate["runtimeUid"],
        runtime_gid=candidate["runtimeGid"],
        protected_root=protected_root,
        owner_uid=owner_uid,
        owner_gid=owner_gid,
    )
    with store.locked(create=operation == "reserve", shared=operation == "inspect"):
        if operation == "reserve":
            result = store.reserve()
        elif operation == "prepare":
            result = prepare_fresh(store, candidate, request["evidence"]["preparation"],
                                   request["evidence"].get("inputs"))
        elif operation == "inspect":
            result = store.inspect()
        else:
            result = private_transition(store, candidate, operation, request["evidence"]["preparation"],
                                        request["evidence"].get("selection"))
        verify_host_identity(candidate)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
finally:
    for name, root_fd, fd, identity in reversed(locks):
        release_lock(lock_root, name, root_fd, fd, identity)
'''


class RemoteAuthHostDriver:
    """Closed typed private Auth host transitions over the verified SSH transport."""

    def __init__(self, target_name: str, candidate: RemoteAuthCandidate, *,
                 non_production: bool = False) -> None:
        self.target_name = target_name
        self.candidate = candidate
        self.non_production = non_production is True

    def _require_private_scope(self) -> None:
        # Reuse the existing tunnel classification. Real private targets must
        # have a configured Project-owned topology; disposable fixtures may
        # run outside a consumer workspace. A trusted operator still owns
        # classification of the actual environment and target.
        scope = self._forward_scope()
        root = Path.cwd()
        if self.candidate.environment != "disposable":
            topology = root / tunnel.TOPOLOGY_FILE
            if topology.is_symlink() or not topology.is_file():
                raise DeploymentKitError("A configured Project deployment topology is required.")
        tunnel.classify(scope, self.non_production or self.candidate.environment == "disposable", root)

    def reserve(self, *, authorization: str) -> dict[str, Any]:
        if authorization != "[APP DEPLOY WRITE]":
            raise DeploymentKitError("Exact reviewed application reservation authorization is required.")
        return self._run("reserve")

    def prepare(self, preparation: RemoteAuthPreparation, *, authorization: str,
                inputs: RemoteAuthPrivateInputs | None = None) -> dict[str, Any]:
        if authorization != "[APP DEPLOY WRITE]":
            raise DeploymentKitError("Exact reviewed application preparation authorization is required.")
        preparation.validate_candidate(self.candidate)
        evidence = {"preparation": preparation.as_payload()}
        if preparation.runtime is not None:
            if inputs is None:
                raise DeploymentKitError("Exact reviewed private runtime inputs required for preparation.")
            evidence["inputs"] = inputs.payload(preparation.runtime)
        elif inputs is not None:
            raise DeploymentKitError("Preparation-only specification cannot accept private runtime inputs.")
        return self._run("prepare", evidence=evidence)

    def transition(self, preparation: RemoteAuthPreparation, action: str, *,
                   authorization: str, selection: dict[str, Any] | None = None,
                   operation_id: str | None = None) -> dict[str, Any]:
        if authorization != "[APP DEPLOY WRITE]":
            raise DeploymentKitError("Exact reviewed application lifecycle authorization is required.")
        if action not in {"capture-start", "arm", "capture-stop", "select", "enroll", "serve",
                          "stop", "reconcile-stop", "resume", "rotate", "recover-stop"}:
            raise DeploymentKitError("Unsupported Remote Auth lifecycle action.")
        if (operation_id is not None) != (action == "recover-stop"):
            raise DeploymentKitError("Only exact stop-only recovery requires a pending operation ID.")
        if (selection is not None) != (action == "enroll"):
            raise DeploymentKitError("Only enrollment accepts an exact selected administrator identity.")
        evidence = {"preparation": preparation.as_payload()}
        if selection is not None:
            evidence["selection"] = selection
        # Keep the existing local tunnel lock for the exact owner/store and
        # require proven closure before stopped custody or runtime replacement.
        with tunnel.session_lock(self._forward_scope()) as directory:
            receipt = self._read_forward(directory)
            if action != "arm" and (receipt is not None and receipt["state"] != "stopped" or
                                   not tunnel.port_available(self._forward_scope()["localPort"])):
                raise DeploymentKitError("Close the exact private Auth forward before this lifecycle operation.")
            return self._run(action, evidence=evidence, operation_id=operation_id)

    def inspect(self) -> dict[str, Any]:
        return self._run("inspect")

    def observe(self, preparation: RemoteAuthPreparation) -> dict[str, Any]:
        return self._run("observe", evidence={"preparation": preparation.as_payload()})

    def _forward_scope(self) -> dict[str, Any]:
        return {**tunnel.scope_for(self.target_name, self.candidate.owner_repo, self.candidate.app_slug,
                                  self.candidate.environment, urlsplit(self.candidate.public_origin).port or 443),
                "kind": "remote-auth", "storeId": self.candidate.store_id}

    @staticmethod
    def _validate_forward_binding(binding: dict[str, Any]) -> None:
        if (not isinstance(binding, dict) or set(binding) != {
                "appContainerId", "caddyContainerId", "networkId", "specSha256", "remotePort", "phase"}
                or any(not isinstance(binding[key], str) or re.fullmatch(r"[0-9a-f]{64}", binding[key]) is None
                       for key in ("appContainerId", "caddyContainerId", "networkId", "specSha256"))
                or type(binding["remotePort"]) is not int or not 1 <= binding["remotePort"] <= 65535
                or binding["phase"] not in ("capturing", "serving")):
            raise DeploymentKitError("Invalid private Auth forwarding binding.")

    def _read_forward(self, directory: Path) -> dict | None:
        return tunnel.read_receipt(directory, self._forward_scope(),
                                   binding_validator=self._validate_forward_binding)

    def _forward_health(self, port: int, ca: bytes) -> str:
        origin = urlsplit(self.candidate.public_origin)
        context = ssl.create_default_context(cadata=ca.decode("ascii"))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
                with context.wrap_socket(raw, server_hostname=origin.hostname) as connection:
                    connection.sendall(("GET /health HTTP/1.1\r\nHost: " + origin.netloc +
                                        "\r\nConnection: close\r\n\r\n").encode("ascii"))
                    response = http.client.HTTPResponse(connection)
                    response.begin()
                    if response.status != 200:
                        return "http-" + str(response.status)
                    return "healthy" if b"healthy" in response.read(4096) else "unexpected-health-body"
        except ssl.SSLCertVerificationError as error:
            return "certificate-verification-" + str(error.verify_code)
        except ssl.SSLError:
            return "tls-handshake"
        except TimeoutError:
            return "connection-timeout"
        except ConnectionRefusedError:
            return "connection-refused"
        except http.client.HTTPException:
            return "http-protocol"
        except OSError:
            return "transport-error"

    def open_forward(self, preparation: RemoteAuthPreparation, ca_file: Path) -> dict[str, Any]:
        preparation.validate_candidate(self.candidate)
        self._require_private_scope()
        if preparation.runtime is None:
            raise DeploymentKitError("Exact qualified private Auth runtime plan required.")
        try:
            ca = ca_file.read_bytes()
        except OSError as error:
            raise DeploymentKitError("Reviewed local public TLS CA is unavailable.") from error
        if not 0 < len(ca) <= 1048576 or hashlib.sha256(ca).hexdigest() != preparation.runtime.ca_sha256:
            raise DeploymentKitError("Local TLS CA differs from the exact private runtime plan.")
        scope = self._forward_scope()
        with tunnel.session_lock(scope) as directory:
            existing = self._read_forward(directory)
            if existing is not None and existing["state"] != "stopped":
                raise DeploymentKitError("Existing or uncertain private Auth forward; close it first.")
            if not tunnel.port_available(scope["localPort"]):
                raise DeploymentKitError("Exact local HTTPS port is occupied or unavailable.")
            transport = self._verified_transport()
            profile, fingerprint, peer = transport
            observed = self._run("observe", evidence={"preparation": preparation.as_payload()},
                                 transport=transport)
            if not observed.get("admitted"):
                raise DeploymentKitError("Exact live private Auth admission was not observed.")
            binding = observed["binding"]
            self._validate_forward_binding(binding)
            if binding["specSha256"] != self.candidate.spec_sha256 or binding["remotePort"] != preparation.runtime.loopback_port:
                raise DeploymentKitError("Observed private proxy differs from the approved plan.")
            receipt = {"schema": 1, "scope": scope, "token": secrets.token_hex(6),
                       "state": "starting", "observation": {
                           "peer": peer, "user": profile["user"], "sshPort": profile["port"],
                           "trust": fingerprint, "binding": binding}}
            sock = tunnel.socket_path(directory, receipt)
            if sock.exists() or sock.is_symlink():
                raise DeploymentKitError("Unexpected private Auth control socket.")
            tunnel.save_receipt(directory, receipt)
            ready = False
            try:
                args = tunnel_ssh_args(profile, peer, forwarding=True)
                args = args[:-2] + [
                    "-M", "-S", str(sock), "-o", "ControlPersist=no", "-o", "GatewayPorts=no",
                    "-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindUnlink=no",
                    "-N", "-T", "-f",
                    "-L", f'127.0.0.1:{scope["localPort"]}:127.0.0.1:{binding["remotePort"]}', args[-2],
                ]
                if bounded(args).returncode:
                    if not sock.exists() and not sock.is_symlink() and not any(
                            item.name not in ("lock", "receipt.json") for item in directory.iterdir()):
                        receipt["state"] = "stopped"
                        tunnel.save_receipt(directory, receipt)
                    raise DeploymentKitError("Exact private SSH Auth forward did not establish.")
                deadline = time.monotonic() + 8
                observed_health = "master-not-ready"
                while True:
                    if tunnel.control(directory, receipt, "check"):
                        observed_health = self._forward_health(scope["localPort"], ca)
                        if observed_health == "healthy":
                            break
                        if observed_health.startswith("certificate-verification-"):
                            raise DeploymentKitError("Exact HTTPS origin over the private forward was not observed: "
                                                     + observed_health)
                    else:
                        observed_health = "master-not-ready"
                    if time.monotonic() >= deadline:
                        raise DeploymentKitError("Exact HTTPS origin over the private forward was not observed: "
                                                 + observed_health)
                    time.sleep(0.2)
                fresh = self._run("observe", evidence={"preparation": preparation.as_payload()},
                                  transport=transport)
                if fresh != observed:
                    raise DeploymentKitError("Private runtime or target changed while opening forward.")
                receipt["state"] = "ready"
                tunnel.save_receipt(directory, receipt)
                ready = True
            finally:
                if not ready and not tunnel.close_owned(directory, receipt):
                    raise DeploymentKitError("Private forward closure unverified; preserve receipt and inspect.")
            return {"state": "ready-at-observation", "url": self.candidate.public_origin}

    def close_forward(self) -> dict[str, Any]:
        scope = self._forward_scope()
        with tunnel.session_lock(scope) as directory:
            receipt = self._read_forward(directory)
            if receipt is not None and not tunnel.close_owned(directory, receipt):
                raise DeploymentKitError("Private forward closure unverified; preserve receipt and inspect.")
            if not tunnel.port_available(scope["localPort"]):
                raise DeploymentKitError("Exact local HTTPS listener has not closed.")
            return {"state": "stopped"}

    def _verified_transport(self) -> tuple[dict, str, str]:
        profile, fingerprint = trusted_profile(self.target_name)
        # Use the validated known_hosts token, including a non-default port,
        # and the existing dedicated-agent/strict forwarding transport.
        for address in resolve_addresses(profile):
            peer = peer_address(address)
            if bounded(tunnel_ssh_args(profile, peer)).returncode == 0:
                break
        else:
            raise DeploymentKitError("Strict public-key target verification failed.")
        current, current_fingerprint = trusted_profile(self.target_name)
        if current != profile or current_fingerprint != fingerprint:
            raise DeploymentKitError("Target trust or selected profile changed before operation.")
        return profile, fingerprint, peer

    def _run(
        self,
        operation: str,
        *,
        operation_id: str | None = None,
        evidence: dict[str, Any] | None = None,
        transport: tuple[dict, str, str] | None = None,
    ) -> dict[str, Any]:
        # Validate and render all typed inputs before contacting a target.
        if operation != "inspect":
            self._require_private_scope()
        program = render_remote_state_program(operation, self.candidate,
                                              operation_id=operation_id, evidence=evidence,
                                              non_production=self.non_production)
        if transport is None:
            profile, fingerprint, peer = self._verified_transport()
        else:
            profile, fingerprint, peer = transport
            current, current_fingerprint = trusted_profile(self.target_name)
            if current != profile or current_fingerprint != fingerprint or peer not in resolve_addresses(profile):
                raise DeploymentKitError("Previously verified private Auth transport changed.")
        command = tunnel_ssh_args(profile, peer, command="sudo -n python3 -")
        try:
            completed = subprocess.run(
                command,
                input=program.encode("utf-8"),
                capture_output=True,
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise DeploymentKitError(
                f"Remote Auth {operation} timed out; inspect the exact journal before any retry."
            ) from exc
        current, current_fingerprint = trusted_profile(self.target_name)
        if current != profile or current_fingerprint != fingerprint:
            raise DeploymentKitError("Target trust or selected profile changed during operation; inspect custody.")
        stdout = completed.stdout.decode("utf-8", errors="replace")
        stderr = completed.stderr.decode("utf-8", errors="replace")
        if completed.returncode != 0:
            # Do not emit remote tracebacks from operations carrying private input.
            detail = (f"SSH exit {completed.returncode}; inspect protected journal"
                      if operation in {"prepare", "enroll", "arm", "select"}
                      else stderr.strip() or f"SSH exit {completed.returncode}")
            raise DeploymentKitError(f"Remote Auth {operation} failed: {detail}")
        try:
            result = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise DeploymentKitError("Remote Auth owner-state response is malformed.") from exc
        if not isinstance(result, dict):
            raise DeploymentKitError("Remote Auth owner-state response must be an object.")
        return result


def _read_private_json(path: Path, *, maximum: int = 16384) -> dict[str, Any]:
    try:
        value = json.loads(_read_reviewed_input(path, private=True, limit=maximum).decode("utf-8"),
                           object_pairs_hook=tunnel._unique)
    except (OSError, ValueError, UnicodeError) as error:
        raise DeploymentKitError("Remote Auth operator input is unavailable or malformed.") from error
    if not isinstance(value, dict):
        raise DeploymentKitError("Exact typed remote Auth operator object required.")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="project-forge-deploy remote-auth",
        description="Protected private remote Auth lifecycle for trusted non-Production targets.")
    parser.add_argument("action", choices=("reserve", "prepare", "inspect", "observe", "capture-start",
        "arm", "capture-stop", "select", "enroll", "serve", "stop", "reconcile-stop", "resume", "rotate",
        "recover-stop", "forward-open", "forward-close"))
    parser.add_argument("--plan", required=True, type=Path, help="Exact private reviewed JSON plan (mode 0600)")
    parser.add_argument("--authorize", default="", help="Exact [APP DEPLOY WRITE] authorization for mutations")
    parser.add_argument("--non-production", action="store_true",
                        help="Explicit trusted non-Production selection; configured Project topology required")
    parser.add_argument("--selection-file", type=Path, help="Private explicitly selected capture JSON for enrollment")
    parser.add_argument("--operation-id", help="Exact observed pending operation ID for stop-only recovery")
    parser.add_argument("--ca-file", type=Path, help="Reviewed public TLS CA for preparation or forwarding")
    parser.add_argument("--certificate-file", type=Path)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--client-secret-file", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = _read_private_json(args.plan)
        if set(plan) != {"target", "candidate", "preparation"} or not isinstance(plan["target"], str):
            raise DeploymentKitError("Exact target/candidate/preparation plan required.")
        candidate = RemoteAuthCandidate.from_payload(plan["candidate"])
        spec = RemoteAuthPreparation.from_payload(plan["preparation"])
        spec.validate_candidate(candidate)
        driver = RemoteAuthHostDriver(plan["target"], candidate,
                                      non_production=args.non_production)
        private_files = (args.certificate_file, args.key_file, args.client_secret_file)
        preparing_runtime = args.action == "prepare" and spec.runtime is not None
        if ((args.operation_id is not None) != (args.action == "recover-stop")
                or (args.selection_file is not None) != (args.action == "enroll")
                or (args.ca_file is not None) != (args.action == "forward-open" or preparing_runtime)
                or (not all(private_files) if preparing_runtime else any(private_files))):
            raise DeploymentKitError("Supply only the exact files required for the selected remote Auth action.")
        if args.action == "reserve":
            result = driver.reserve(authorization=args.authorize)
        elif args.action == "prepare":
            inputs = RemoteAuthPrivateInputs.from_files(args.certificate_file, args.key_file,
                args.ca_file, args.client_secret_file) if preparing_runtime else None
            result = driver.prepare(spec, authorization=args.authorize, inputs=inputs)
        elif args.action == "inspect":
            result = driver.inspect()
        elif args.action == "observe":
            result = driver.observe(spec)
        elif args.action == "forward-open":
            result = driver.open_forward(spec, args.ca_file)
        elif args.action == "forward-close":
            result = driver.close_forward()
        else:
            selection = _read_private_json(args.selection_file, maximum=8192) if args.selection_file else None
            result = driver.transition(spec, args.action, authorization=args.authorize, selection=selection,
                                       operation_id=args.operation_id)
        # The select output is the exact document consumed by --selection-file.
        # Keep challenge and selection outputs private; neither is CI evidence.
        if args.action == "select":
            result = result["selection"]
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    except DeploymentKitError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
