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
import shlex
import socket
import ssl
import stat
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from . import tunnel
from .box_platform_assets import CADDY_IMAGE, PLATFORM_ROOT, NETWORK_NAME, CLOUDFLARED_IMAGE
from .remote_auth_public import ProtectedPublicPlan, PUBLIC_ACTIONS, validate_public_intent
from . import remote_auth_public_session as public_session
from .remote_auth_public_scope import cleanup_acknowledgement

LINK_ACTIONS = ("public-reconcile-link", "public-cleanup-link")
CONNECTOR_RECOVERY_ACTIONS = ("connector-reconcile-plan", "connector-cleanup-link")
CONNECTOR_ACTIONS = ("connector-maintenance-plan", "connector-maintenance", "connector-recover-stop",
                     *CONNECTOR_RECOVERY_ACTIONS)
ISOLATED_RECOVERY_ACTIONS = ("recovery-plan", "recovery-prepare", "recovery-complete", "recovery-start",
                             "recovery-close", "recovery-observe", "recovery-stop-only")
ISOLATED_RECOVERY_WRITE = "[ISOLATED AUTH RECOVERY WRITE]"
ROLLOUT_RECOVERY_ACTIONS = ("rollout-recover-prepare", "rollout-recover")
PRODUCTION_CLOSURE_ACTIONS = frozenset(("capture-stop", "stop", "reconcile-stop", "recover-stop", "connector-recover-stop"))
from .errors import DeploymentKitError
from .remote_auth_state import (
    PROTECTED_ROOT,
    SLUG_RE,
    _canonical_origin,
    _safe_owner,
    _safe_sha,
    validate_production_binding,
    validate_production_authority,
    production_recovery_admission,
    PRODUCTION_RECOVERY_ACTIONS,
    validate_isolated_recovery_intent,
    PRODUCTION_AUTHORIZATION,
)
from .profiles import load_profile
from .project_topology import _read_topology, _environment
from .ssh import resolve_addresses
from .tunnel import bounded, peer_address, trusted_profile, tunnel_ssh_args

_SOURCE = Path(__file__).with_name("remote_auth_state.py")
_PUBLIC_SOURCE = Path(__file__).with_name("remote_auth_public.py")
_SCOPE_SOURCE = Path(__file__).with_name("remote_auth_public_scope.py")
_SESSION_SOURCE = Path(__file__).with_name("remote_auth_public_session.py")
_SQLITE_SCHEMA_SOURCE = Path(__file__).with_name("sqlite_schema.py")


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
    production_target: str | None = None
    topology_sha256: str | None = None

    @property
    def production_binding(self) -> dict[str, str] | None:
        if self.production_target is None and self.topology_sha256 is None:
            return None
        return validate_production_binding({"role": "production", "targetProfile": self.production_target,
                                            "topologySha256": self.topology_sha256})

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
        if self.production_binding is not None and self.environment == "disposable":
            raise DeploymentKitError("Disposable is not a Production environment.")

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "RemoteAuthCandidate":
        fields = ("ownerRepo", "appSlug", "environment", "targetHostIdSha256",
                  "daemonIdSha256", "specSha256", "storeId", "policyInventorySha256",
                  "dataRootPlanSha256", "controlRootPlanSha256", "publicOrigin",
                  "imageConfigIdSha256", "runtimeUid", "runtimeGid")
        if not isinstance(value, dict) or set(value) not in (set(fields), set(fields) | {"productionBinding"}):
            raise DeploymentKitError("Exact typed remote Auth candidate required.")
        binding = validate_production_binding(value["productionBinding"]) if "productionBinding" in value else None
        return cls(*(value[field] for field in fields),
                   production_target=binding["targetProfile"] if binding else None,
                   topology_sha256=binding["topologySha256"] if binding else None)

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
            **({"productionBinding": self.production_binding} if self.production_binding else {}),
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
    public_ingress: ProtectedPublicPlan | None = None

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
        if self.public_ingress is not None and (self.runtime is None or
                not isinstance(self.public_ingress, ProtectedPublicPlan)):
            raise DeploymentKitError("Public ingress requires a fresh exact private runtime plan.")

    def as_payload(self) -> dict[str, Any]:
        result = {
            "imageReference": self.image_reference,
            "dataVolume": self.data_volume,
            "controlVolume": self.control_volume,
            "clientId": self.client_id,
        }
        if self.runtime is not None:
            result["runtime"] = self.runtime.as_payload()
        if self.public_ingress is not None:
            result["publicIngress"] = self.public_ingress.as_payload()
        return result

    @classmethod
    def from_payload(cls, spec: dict[str, Any]) -> "RemoteAuthPreparation":
        required = {"imageReference", "dataVolume", "controlVolume", "clientId"}
        if not isinstance(spec, dict) or set(spec) not in (required, required | {"runtime"},
                                                          required | {"runtime", "publicIngress"}):
            raise DeploymentKitError("Malformed exact remote Auth specification.")
        runtime = RemoteAuthPrivateRuntime.from_payload(spec["runtime"]) if "runtime" in spec else None
        public = ProtectedPublicPlan.from_payload(spec["publicIngress"]) if "publicIngress" in spec else None
        return cls(spec["imageReference"], spec["dataVolume"], spec["controlVolume"],
                   spec["clientId"], runtime, public)

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.as_payload(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()

    def validate_candidate(self, candidate: RemoteAuthCandidate) -> None:
        if self.public_ingress is not None:
            self.public_ingress.verify_candidate(candidate.as_payload())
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


def production_topology_binding(target_name: str, candidate: RemoteAuthCandidate,
                                root: Path = Path(".")) -> dict[str, str]:
    """Review only the selected security-relevant Project declarations."""
    _, _, topology = _read_topology(root)
    _, entry = _environment(topology, candidate.environment)
    projection = {key: entry.get(key) for key in
                  ("name", "role", "placement", "adapter", "bindingState", "targetProfile", "targetOs")}
    if (projection != {"name": candidate.environment, "role": "production",
                       "placement": "remote-target", "adapter": "remote-ssh",
                       "bindingState": "configured", "targetProfile": target_name, "targetOs": "ubuntu"}
            or load_profile(target_name).get("targetOs") != "ubuntu"
            or candidate.environment == "disposable"):
        raise DeploymentKitError("Exact configured Production topology and Ubuntu target required.")
    path = root / "DEPLOYMENT_APPLICATION.json"
    if path.is_symlink() or not path.is_file():
        raise DeploymentKitError("Exact Project application declaration required.")
    try:
        app = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise DeploymentKitError("Invalid Project application declaration.") from error
    if (not isinstance(app, dict) or app.get("schemaVersion") != 1
            or app.get("ownerRepo") != candidate.owner_repo or app.get("appSlug") != candidate.app_slug
            or app.get("environment") != candidate.environment):
        raise DeploymentKitError("Project application declaration differs from reviewed Production owner.")
    projection.update(ownerRepo=candidate.owner_repo, appSlug=candidate.app_slug)
    return validate_production_binding({"role": "production", "targetProfile": target_name,
                                         "topologySha256": tunnel.digest(projection)})


def isolated_recovery_authorization(intent: dict) -> str:
    from .remote_auth_public import digest
    return ISOLATED_RECOVERY_WRITE + " context=" + digest(intent)


def isolated_completion_authorization(operation_id: str, intent: dict, completion_sha256: str) -> str:
    from .remote_auth_public import digest
    return ISOLATED_RECOVERY_WRITE + " context=" + digest({
        "operationId": operation_id, "intent": intent, "completionSha256": completion_sha256})


def isolated_runtime_authorization(operation_id: str, action: str, review_sha256: str, provider=None) -> str:
    from .remote_auth_public import digest
    return ISOLATED_RECOVERY_WRITE + " context=" + digest({
        "operationId":operation_id,"action":action,"reviewSha256":review_sha256,"syntheticProvider":provider})


def render_remote_state_program(
    operation: str,
    candidate: RemoteAuthCandidate,
    *,
    operation_id: str | None = None,
    evidence: dict[str, Any] | None = None,
    non_production: bool = False,
    production: bool = False,
    authorization: str = "",
    route_authorization: str = "",
) -> str:
    operations = {"reserve", "prepare", "inspect", "observe", "capture-start", "arm", "capture-stop",
                  "select", "enroll", "serve", "stop", "reconcile-stop", "resume", "rotate", "backup", "recover-stop",
                  "boot-reconcile", "rollout-prepare", "rollout", *ROLLOUT_RECOVERY_ACTIONS,
                  "public-reconcile", "public-rollback", "public-abort-preview", "public-abort-apply",
                  *ISOLATED_RECOVERY_ACTIONS,
                  *CONNECTOR_ACTIONS, *LINK_ACTIONS, *PUBLIC_ACTIONS}
    exact_pending = operation in ("recover-stop", "public-reconcile", "public-rollback",
                                  "public-abort-preview", "public-abort-apply",
                                  "connector-recover-stop", "recovery-complete", "recovery-observe",
                                  "recovery-stop-only", "recovery-start", "recovery-close",
                                  *ROLLOUT_RECOVERY_ACTIONS, *CONNECTOR_RECOVERY_ACTIONS, *LINK_ACTIONS)
    if (operation not in operations or
            (exact_pending and (not isinstance(operation_id, str) or
                re.fullmatch(r"[0-9a-f]{32}", operation_id) is None)) or
            (not exact_pending and operation_id is not None)):
        raise DeploymentKitError("Unsupported Remote Auth owner-state operation.")
    if production and operation != "boot-reconcile":
        if non_production or candidate.production_binding is None:
            raise DeploymentKitError("Exact exclusive Production classification required.")
        validate_production_authority(operation, authorization, route_authorization,
                                      ("public-reactivate" if operation == "rollout" and
                                       "publicIntent" in (evidence or {}) else (evidence or {}).get("publicAction")))
    elif operation == "boot-reconcile":
        if (authorization or route_authorization or (production and (
                non_production or candidate.production_binding is None)) or
                (not production and (candidate.production_binding is not None or
                                     (candidate.environment != "disposable" and not non_production)))):
            raise DeploymentKitError("Boot recovery requires exact exclusive environment classification.")
    elif candidate.production_binding is not None or route_authorization or authorization:
        raise DeploymentKitError("Production custody requires explicit Production mode.")
    elif operation != "inspect" and (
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
        if operation in ROLLOUT_RECOVERY_ACTIONS or operation in ("rollout-prepare", "rollout"):
            from .remote_auth_state import ROLLOUT_IMAGE_RE, validate_production_recovery_review, validate_rollout_schema
            recovering = operation in ROLLOUT_RECOVERY_ACTIONS
            fields.update(("successor", "recordPolicy", "backupWindow") if recovering else
                          ("successor", "backup", "backupWindow"))
            successor = evidence.get("successor")
            window = evidence.get("backupWindow")
            if (not isinstance(successor, dict) or set(successor) != {
                    "imageReference", "imageConfigIdSha256", "productionRecoveryReview", "schemaCapability",
                    "migrationMountsSupported"}
                    or not isinstance(successor["imageReference"], str)
                    or ROLLOUT_IMAGE_RE.fullmatch(successor["imageReference"]) is None
                    or type(successor["migrationMountsSupported"]) is not bool
                    or (not recovering and type(evidence.get("backup")) is not bool)
                    or (window is not None and (not isinstance(window, str) or not Path(window).is_absolute()
                                                or len(window) > 512 or ".." in Path(window).parts))):
                raise DeploymentKitError("Exact typed rollout inputs and immutable successor required.")
            _safe_sha(successor["imageConfigIdSha256"], "successor rollout image")
            validate_rollout_schema(successor["schemaCapability"])
            successor_preparation = RemoteAuthPreparation.from_payload({
                **preparation.as_payload(), "imageReference": successor["imageReference"]})
            successor_candidate = RemoteAuthCandidate.from_payload({
                **candidate.as_payload(), "imageConfigIdSha256": successor["imageConfigIdSha256"],
                "specSha256": successor_preparation.digest()})
            successor_preparation.validate_candidate(successor_candidate)
            if production:
                validate_production_recovery_review(successor["productionRecoveryReview"],
                                                    successor_candidate.as_payload(), successor_preparation.as_payload())
            elif successor["productionRecoveryReview"] is not None:
                raise DeploymentKitError("Non-Production rollout cannot carry a Production recovery review.")
            if recovering and evidence.get("recordPolicy") is not None:
                from .remote_auth_state import validate_rollout_record_policy
                validate_rollout_record_policy(evidence["recordPolicy"])
            if not recovering and ("publicIntent" in evidence or "provider" in evidence):
                fields.update(("publicIntent", "provider"))
            if operation in ("rollout", "rollout-recover"):
                fields.update(("expectedState", "writeAuthorization"))
                _safe_sha(evidence.get("expectedState"), "reviewed rollout")
                if evidence.get("writeAuthorization") != ("[PRODUCTION WRITE]" if production else "[APP DEPLOY WRITE]"):
                    raise DeploymentKitError("Exact reviewed rollout write authorization required.")
                if not production and "publicIntent" in evidence:
                    fields.add("publicWriteAuthorization")
                    if evidence.get("publicWriteAuthorization") != "[PUBLIC INGRESS ROUTE WRITE]":
                        raise DeploymentKitError("Exact existing-route write authorization required.")
        if operation == "public-reactivate" and "rolloutOperationId" in evidence:
            fields.add("rolloutOperationId")
            rollout_id = evidence["rolloutOperationId"]
            if not isinstance(rollout_id, str) or not re.fullmatch(r"[0-9a-f]{32}", rollout_id):
                raise DeploymentKitError("Exact completed rollout operation ID required.")
        if operation == "boot-reconcile":
            fields.update(("bootAuthorization", "bootAuthorizationPath"))
            authorization_record = evidence.get("bootAuthorization")
            expected_path = (f"{PROTECTED_ROOT}/remote-auth/boot/"
                             f"{candidate.app_slug}--{candidate.environment}.json")
            if (type(authorization_record) is not dict
                    or set(authorization_record) != {
                        "schemaVersion", "candidate", "preparation", "production",
                        "productionRecoveryReview", "authorizedBootId", "lastAttemptBootId",
                        "implementationSha256"}
                    or authorization_record.get("schemaVersion") != 1
                    or authorization_record.get("candidate") != candidate.as_payload()
                    or authorization_record.get("preparation") != preparation.as_payload()
                    or authorization_record.get("production") is not production
                    or evidence.get("bootAuthorizationPath") != expected_path
                    or re.fullmatch(r"[0-9a-f]{64}",
                                    str(authorization_record.get("implementationSha256", ""))) is None
                    or any(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                                        str(authorization_record.get(key, ""))) is None
                           for key in ("authorizedBootId", "lastAttemptBootId"))
                    or (production and type(authorization_record.get("productionRecoveryReview")) is not dict)
                    or (not production and
                        authorization_record.get("productionRecoveryReview") is not None)):
                raise DeploymentKitError("Exact per-scope boot authorization record required.")
            if production:
                from .remote_auth_state import validate_production_recovery_review
                validate_production_recovery_review(
                    authorization_record["productionRecoveryReview"],
                    candidate.as_payload(), preparation.as_payload())
            if evidence.get("productionRecoveryReview") != authorization_record["productionRecoveryReview"]:
                raise DeploymentKitError("Boot authorization differs from its accepted Production recovery review.")
            if "publicIntent" in evidence or "provider" in evidence:
                fields.update(("publicIntent", "provider"))
        if operation == "prepare" and preparation.runtime is not None:
            fields.add("inputs")
        if operation in ISOLATED_RECOVERY_ACTIONS:
            # This is a bounded non-Production proof operation, never a
            # Production restore/failover or a generic application deploy.
            if production or preparation.public_ingress is not None:
                raise DeploymentKitError("Isolated recovery proof requires a private non-Production source.")
            if operation == "recovery-plan":
                fields.add("recoverySelection")
                selection = evidence.get("recoverySelection")
                if not isinstance(selection, dict) or set(selection) != {
                        "destinationStoreId", "destinationEnvironment", "destinationOrigin",
                        "authorityUid", "authorityGid", "policyBinding", "policyVersion"}:
                    raise DeploymentKitError("Exact fresh isolated recovery selection required.")
                # Validate the selection independently before contacting the
                # host; the source observations themselves come from the host.
                sample = {**selection, "schemaVersion": 1, "backupId": "1"*32,
                    "sourceScopeSha256": "1"*64, "sourceCustodySha256": "1"*64,
                    "backupInventorySha256": "1"*64, "schemaSha256": "1"*64,
                    "sourceMaterialSha256": "1"*64,
                    "imageConfigIdSha256": candidate.image_config_id_sha256,
                    "sourceSpecSha256": candidate.spec_sha256}
                validate_isolated_recovery_intent(sample,
                    scope={"storeId":candidate.store_id,"environment":candidate.environment,
                           "publicOrigin":candidate.public_origin},
                    release={"specSha256":candidate.spec_sha256,
                             "imageConfigIdSha256":candidate.image_config_id_sha256,
                             "runtimeUid":str(candidate.runtime_uid),"runtimeGid":str(candidate.runtime_gid)})
            elif operation in ("recovery-prepare","recovery-complete"):
                fields.update(("recoveryIntent","restoreAuthorization"))
                if operation == "recovery-complete":
                    fields.add("completionSha256")
                    _safe_sha(evidence.get("completionSha256"), "reviewed completion")
                intent = evidence.get("recoveryIntent")
                validate_isolated_recovery_intent(intent,
                    scope={"storeId":candidate.store_id,"environment":candidate.environment,
                           "publicOrigin":candidate.public_origin},
                    release={"specSha256":candidate.spec_sha256,
                             "imageConfigIdSha256":candidate.image_config_id_sha256,
                             "runtimeUid":str(candidate.runtime_uid),"runtimeGid":str(candidate.runtime_gid)})
                expected = (isolated_recovery_authorization(intent) if operation == "recovery-prepare" else
                    isolated_completion_authorization(operation_id,intent,evidence["completionSha256"]))
                if evidence.get("restoreAuthorization") != expected:
                    raise DeploymentKitError("Exact reviewed isolated recovery authorization required.")
            elif operation in ("recovery-start","recovery-close"):
                fields.update(("reviewSha256","restoreAuthorization"))
                _safe_sha(evidence.get("reviewSha256"),"reviewed isolated runtime evidence")
                provider = None
                if operation == "recovery-start":
                    fields.add("syntheticProvider")
                    provider = evidence.get("syntheticProvider")
                    from .remote_auth_state import validate_isolated_recovery_runtime
                    validate_isolated_recovery_runtime({"networkId":"1"*64,"proxyConfigSha256":"1"*64,
                                                        "syntheticProvider":provider})
                    if provider is not None and candidate.environment!="disposable":
                        raise DeploymentKitError("Synthetic isolated provider is disposable-only.")
                if evidence.get("restoreAuthorization") != isolated_runtime_authorization(
                        operation_id,operation,evidence["reviewSha256"],provider):
                    raise DeploymentKitError("Exact isolated runtime review authorization required.")
            elif operation == "recovery-stop-only":
                fields.add("restoreAuthorization")
                if evidence.get("restoreAuthorization") != ISOLATED_RECOVERY_WRITE + " stop=" + operation_id:
                    raise DeploymentKitError("Exact isolated recovery stop-only authorization required.")
        if operation in PUBLIC_ACTIONS or operation in ("public-reconcile", "public-rollback"):
            fields.update(("publicIntent", "provider"))
        if operation in ("public-reconcile", "public-rollback"):
            fields.add("publicAction")
        if operation in ("public-abort-preview", "public-abort-apply"):
            fields.update(("provider", "publicAction", "freezeAcknowledgement"))
            if operation == "public-abort-apply":
                fields.update(("publicAbortAcknowledgement", "publicAbortAuthorization"))
        if operation in LINK_ACTIONS:
            fields.update(("provider", "cleanupAcknowledgement"))
        if operation == "connector-recover-stop":
            fields.add("hostAuthorization")
            if (not production or preparation.public_ingress is None or
                    evidence.get("hostAuthorization") != "[HOST PUBLIC INGRESS WRITE]"):
                raise DeploymentKitError("Exact Production and host ingress stop-only authority required.")
        if operation in ("connector-maintenance-plan", "connector-maintenance", *CONNECTOR_RECOVERY_ACTIONS):
            fields.update(("provider", "providerStateSha256"))
            if operation != "connector-maintenance-plan":
                fields.update(("connectorFacts", "freezeAcknowledgement"))
            if operation == "connector-maintenance":
                fields.add("hostAuthorization")
            if operation in CONNECTOR_RECOVERY_ACTIONS:
                fields.add("cleanupAcknowledgement")
                ack = evidence.get("cleanupAcknowledgement")
                if (not isinstance(ack, str) or
                    (not re.fullmatch(r"\[PROTECTED SCOPE MARKER CLEANUP\] context=[0-9a-f]{64}", ack)
                     if operation == "connector-cleanup-link" else ack != "")):
                    raise DeploymentKitError("Exact connector marker cleanup acknowledgement required.")
            if not production or preparation.public_ingress is None:
                raise DeploymentKitError("Connector maintenance requires exact Production public custody.")
            _safe_sha(evidence.get("providerStateSha256"), "reviewed provider snapshot")
            if operation != "connector-maintenance-plan":
                from .remote_auth_public import _validate_connector_facts, connector_freeze_acknowledgement
                _validate_connector_facts(evidence.get("connectorFacts"))
                if ((operation == "connector-maintenance" and
                     evidence.get("hostAuthorization") != "[HOST PUBLIC INGRESS WRITE]") or
                    evidence["connectorFacts"]["providerStateSha256"] != evidence["providerStateSha256"] or
                    evidence.get("freezeAcknowledgement") != connector_freeze_acknowledgement(
                        candidate.as_payload(), preparation.as_payload(), evidence.get("provider"),
                        evidence["connectorFacts"])):
                    raise DeploymentKitError("Exact host ingress authorization and reviewed scope freeze required.")
        if "productionRecoveryReview" in evidence:
            fields.add("productionRecoveryReview")
        if operation != "boot-reconcile":
            production_recovery_admission(operation, production, evidence, candidate.as_payload())
        if set(evidence) != fields:
            raise DeploymentKitError("Exact typed remote Auth operation inputs required.")
        if (operation in PUBLIC_ACTIONS or operation in ("public-reconcile", "public-rollback",
                "public-abort-preview", "public-abort-apply", *LINK_ACTIONS)
                or (operation in ("boot-reconcile", "rollout", "rollout-prepare") and "publicIntent" in evidence)):
            if preparation.public_ingress is None:
                raise DeploymentKitError("Protected public session requires fresh opt-in preparation.")
            if operation in LINK_ACTIONS:
                ack = evidence["cleanupAcknowledgement"]
                if not isinstance(ack, str) or (
                    not re.fullmatch(r"\[PROTECTED SCOPE MARKER CLEANUP\] context=[0-9a-f]{64}", ack)
                    if operation == "public-cleanup-link" else ack != ""
                ):
                    raise DeploymentKitError("Exact explicit marker-only cleanup acknowledgement required.")
            else:
                if operation in ("public-abort-preview", "public-abort-apply"):
                    if (evidence["publicAction"] != "public-reactivate"
                            or evidence["freezeAcknowledgement"] != (
                                "[CLOUDFLARE EXTERNAL CHANGE FREEZE] ACTIVE scope="
                                + preparation.public_ingress.scope)):
                        raise DeploymentKitError("Exact reactivation scope and active provider freeze required.")
                    if operation == "public-abort-apply" and (
                            not re.fullmatch(r"\[PROTECTED PUBLIC ABORT PREVIEW\] context=[0-9a-f]{64}",
                                                evidence["publicAbortAcknowledgement"])
                            or not re.fullmatch(r"\[PROTECTED PUBLIC REACTIVATION ABORT\] context=[0-9a-f]{64}",
                                                evidence["publicAbortAuthorization"])):
                        raise DeploymentKitError("Exact separate public abort acknowledgement and authority required.")
                else:
                    validate_public_intent(evidence["publicIntent"],
                                           evidence["publicAction"] if operation in ("public-reconcile", "public-rollback")
                                           else ("public-reactivate" if operation in ("boot-reconcile", "rollout", "rollout-prepare")
                                                 else operation))
                    if evidence["publicIntent"]["routeIdentitySha256"] != preparation.public_ingress.route_identity_sha256:
                        raise DeploymentKitError("Protected public intent differs from the exact route.")
            provider = evidence["provider"]
            if (not isinstance(provider, dict) or set(provider) != {"accountId", "zoneId", "tunnelId"}
                    or any(not isinstance(provider[key], str) or not re.fullmatch(r"[0-9a-f]{32}", provider[key])
                           for key in ("accountId", "zoneId"))
                    or not isinstance(provider["tunnelId"], str) or not re.fullmatch(
                        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", provider["tunnelId"])):
                raise DeploymentKitError("Malformed exact provider identity.")
        if operation in ("connector-maintenance-plan", "connector-maintenance", *CONNECTOR_RECOVERY_ACTIONS):
            provider = evidence["provider"]
            if (not isinstance(provider, dict) or set(provider) != {"accountId", "zoneId", "tunnelId"}
                    or any(not isinstance(provider[key], str) or not re.fullmatch(r"[0-9a-f]{32}", provider[key])
                           for key in ("accountId", "zoneId"))
                    or not isinstance(provider["tunnelId"], str) or not re.fullmatch(
                        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", provider["tunnelId"])):
                raise DeploymentKitError("Malformed exact connector provider identity.")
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
        "production": production, "authorization": authorization,
        "routeAuthorization": route_authorization,
        "candidate": candidate.as_payload(),
        "operationId": operation_id,
        "evidence": evidence,
        "protectedRoot": str(PROTECTED_ROOT),
        "lockRoot": "/run/lock",
        "ownerUid": 0,
        "ownerGid": 0,
    }
    state_source = _SOURCE.read_text(encoding="utf-8")
    public_source = _PUBLIC_SOURCE.read_text(encoding="utf-8")
    scope_source = _SCOPE_SOURCE.read_text(encoding="utf-8")
    session_source = _SESSION_SOURCE.read_text(encoding="utf-8")
    schema_source = _SQLITE_SCHEMA_SOURCE.read_text(encoding="utf-8")
    bootstrap = f'''import base64
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
import types
import uuid
from contextlib import contextmanager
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
assets_module = types.ModuleType("project_forge_deployment.box_platform_assets")
assets_module.PLATFORM_ROOT = {PLATFORM_ROOT!r}
assets_module.CADDY_IMAGE = {CADDY_IMAGE!r}
assets_module.NETWORK_NAME = {NETWORK_NAME!r}
assets_module.CLOUDFLARED_IMAGE = {CLOUDFLARED_IMAGE!r}
sys.modules[assets_module.__name__] = assets_module
scope_module = types.ModuleType("project_forge_deployment.remote_auth_public_scope")
scope_module.__package__ = "project_forge_deployment"
sys.modules[scope_module.__name__] = scope_module
exec(compile({scope_source!r}, "<remote-auth-public-scope>", "exec"), scope_module.__dict__)
public_module = types.ModuleType("project_forge_deployment.remote_auth_public")
public_module.__package__ = "project_forge_deployment"
sys.modules[public_module.__name__] = public_module
exec(compile({public_source!r}, "<remote-auth-public>", "exec"), public_module.__dict__)
session_module = types.ModuleType("project_forge_deployment.remote_auth_public_session")
session_module.__package__ = "project_forge_deployment"
sys.modules[session_module.__name__] = session_module
exec(compile({session_source!r}, "<remote-auth-public-session>", "exec"), session_module.__dict__)
schema_module = types.ModuleType("project_forge_deployment.sqlite_schema")
schema_module.__package__ = "project_forge_deployment"
sys.modules[schema_module.__name__] = schema_module
exec(compile({schema_source!r}, "<sqlite-schema>", "exec"), schema_module.__dict__)
'''
    bootstrap += _REMOTE_RUNNER
    return bootstrap


_REMOTE_RUNNER = r'''
def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def rollout_schema_capability(image, reference, config_id):
    return state_module.rollout_schema_capability(image, reference, config_id)

def rollout_schema_operation(source, capability):
    if source == capability["target"]:
        return "preserve-schema"
    migration = capability["migration"]
    require(migration is not None and source == migration["source"],
            "The observed schema is not an admitted source for the successor image.")
    return "migrate-schema"

@contextmanager
def stopped_rollout_database(path, owner, *, timeout=10):
    def identity(file, maximum):
        info = file.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_uid, info.st_gid) == owner and not info.st_mode & 0o022
                and info.st_size <= maximum,
                "Stopped SQLite file or sidecar has unsafe identity.")
        return info

    require(str(path.resolve(strict=True)) == str(path), "Stopped SQLite path is linked.")
    info = identity(path, (1 << 63) - 1)

    def verify_checkpoint():
        for suffix in ("-wal", "-journal"):
            try:
                identity(path.with_name(path.name + suffix), 0)
            except FileNotFoundError:
                pass

    verify_checkpoint()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + timeout
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        yield connection
    finally:
        connection.close()
    verify_checkpoint()
    current = identity(path, (1 << 63) - 1)
    require((info.st_dev, info.st_ino, info.st_ctime_ns) ==
            (current.st_dev, current.st_ino, current.st_ctime_ns),
            "Stopped SQLite changed during schema verification.")

def observe_stopped_rollout_schema(path, owner):
    with stopped_rollout_database(path, owner) as connection:
        return schema_module.rollout_schema_fingerprint(connection)

def observe_serving_rollout_schema(path, owner):
    # Planning only: the stopped database must reproduce this before any change.
    info = path.lstat()
    require(str(path.resolve(strict=True)) == str(path) and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1 and (info.st_uid, info.st_gid) == owner,
            "Serving SQLite file has unsafe identity.")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + 10
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        connection.execute("BEGIN")
        return schema_module.rollout_schema_fingerprint(connection)
    finally:
        connection.close()

def rollout_record_inventory(path, owner, projection=None, *, policy=None, phase=None):
    def identifier(name):
        require(isinstance(name, str) and 0 < len(name) <= 256 and "\0" not in name,
                "SQLite inventory has an unsupported identifier.")
        return '"' + name.replace('"', '""') + '"'

    def value(typed):
        return bytes.fromhex(typed["value"]) if typed["type"] == "blob" else typed["value"]

    def same_typed(actual, expected):
        return ((expected["type"] == "null" and actual is None)
                or (expected["type"] == "integer" and type(actual) is int and actual == value(expected))
                or (expected["type"] == "text" and type(actual) is str and actual == value(expected))
                or (expected["type"] == "blob" and type(actual) is bytes and actual == value(expected)))

    require((policy is None and phase is None) or (policy is not None and phase in ("before", "after")),
            "Exact rollout record policy phase required.")
    if policy is not None:
        state_module.validate_rollout_record_policy(policy)
    with stopped_rollout_database(path, owner, timeout=45) as connection:
        tables = {}
        table_info = {}
        for schema, name, kind, *_ in connection.execute("PRAGMA main.table_list"):
            if schema == "main" and not name.startswith("sqlite_") and kind != "view":
                require(kind == "table" and len(tables) < 128,
                        "SQLite inventory requires bounded ordinary application tables.")
                table_info[name] = list(connection.execute(
                    "SELECT name, pk, hidden FROM pragma_table_xinfo(?, 'main') ORDER BY cid", (name,)))
                tables[name] = [row[0] for row in table_info[name]]
        if projection is None:
            projection = tables
        require(bool(projection), "SQLite inventory has no application tables.")
        changes = {}
        if policy is not None:
            for change in policy["changes"]:
                name, column, key = change["table"], change["column"], change["key"]
                require(name in projection and name in tables and column in projection[name]
                        and key["column"] in projection[name]
                        and [item[0] for item in table_info[name] if item[1]] == [key["column"]]
                        and all(item[2] == 0 for item in table_info[name]
                                if item[0] in (column, key["column"])),
                        "Rollout record policy requires an existing ordinary column and single primary key.")
                key_name = identifier(key["column"])
                rows = connection.execute(
                    f'SELECT {identifier(column)} FROM main.{identifier(name)} '
                    f'WHERE typeof({key_name}) = ? AND {key_name} = ? COLLATE BINARY LIMIT 2',
                    (key["value"]["type"], value(key["value"]))).fetchall()
                require(len(rows) == 1 and same_typed(rows[0][0], change[phase]),
                        "Rollout record policy does not match the exact observed cell.")
                changes.setdefault((name, column), []).append(change)
        fingerprints = {}
        for name, columns in projection.items():
            require(name in tables and 0 < len(columns) <= 128 and set(columns) <= set(tables[name]),
                    "Successor no longer exposes every predecessor record column.")
            fields = list(map(identifier, columns))
            order = ", ".join(item for field in fields
                              for item in (f"typeof({field})", f"{field} COLLATE BINARY"))
            digest = hashlib.sha256()
            params = []
            normalized = []
            for column, field in zip(columns, fields):
                expression = field
                field_params = []
                if phase == "after":
                    for change in changes.get((name, column), []):
                        key = change["key"]
                        key_name = identifier(key["column"])
                        expression = (f'CASE WHEN typeof({key_name}) = ? AND '
                                      f'{key_name} = ? COLLATE BINARY THEN ? ELSE {expression} END')
                        field_params[0:0] = [key["value"]["type"], value(key["value"]), value(change["before"])]
                normalized.append(f"{expression} AS {field}")
                params.extend(field_params)
            statement = (
                f'WITH projected AS (SELECT {", ".join(normalized)} FROM main.{identifier(name)}) '
                f'SELECT {", ".join(fields)} FROM projected ORDER BY {order}'
                if phase == "after" else
                f'SELECT {", ".join(fields)} FROM main.{identifier(name)} ORDER BY {order}'
            )
            for row in connection.execute(statement, params):
                # Preserve SQLite storage classes, nulls and embedded NULs.
                digest.update(state_module._canonical([
                    {"blob": value.hex()} if isinstance(value, bytes)
                    else {"real": value.hex()} if isinstance(value, float)
                    else value for value in row
                ]))
            fingerprints[name] = digest.hexdigest()
    return projection, fingerprints


def rollout_verify_result(snapshot, result, owner, source, target, policy=None):
    require(observe_stopped_rollout_schema(snapshot, owner) == source
            and observe_stopped_rollout_schema(result, owner) == target,
            "Rollout rehearsal or working store has an unexpected schema.")
    with stopped_rollout_database(result, owner, timeout=45) as connection:
        require(connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                "Rollout result failed SQLite integrity verification.")
    if policy is None:
        projection, before = rollout_record_inventory(snapshot, owner)
        _, after = rollout_record_inventory(result, owner, projection)
    else:
        projection, before = rollout_record_inventory(snapshot, owner, policy=policy, phase="before")
        _, after = rollout_record_inventory(result, owner, projection, policy=policy, phase="after")
    require(before == after, "Rollout result changed records outside the exact reviewed policy.")
    _, full_result = rollout_record_inventory(result, owner)
    return public_module.digest({"schema": target, "records": full_result})


def observe_rollout_window(directory_fd, name, scope, owner):
    directory = os.fstat(directory_fd)
    require(stat.S_ISDIR(directory.st_mode) and (directory.st_uid, directory.st_gid) == owner
            and not directory.st_mode & 0o022,
            "Backup-window plan directory is not controlled by the host authority.")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name) is not None,
            "Invalid backup-window plan filename.")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                           dir_fd=directory_fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_uid, info.st_gid) == owner and not info.st_mode & 0o7022
                and 0 < info.st_size <= 65536,
                "Backup-window plan must be a bounded single-link file owned by the host authority.")
        content = stream.read(65537)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        require((current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns, current.st_size) ==
                (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, len(content))
                and len(content) == info.st_size,
                "Backup-window plan changed while reading.")
    value = json.loads(content, object_pairs_hook=state_module._unique_pairs)
    fields = {"schemaVersion", "scope", "release", "productionRecoveryReviewSha256", "schedule"}
    require(isinstance(value, dict) and set(value) == fields and type(value["schemaVersion"]) is int
            and value["schemaVersion"] == 1 and value["scope"] == scope
            and isinstance(value["schedule"], dict) and isinstance(value["release"], dict)
            and set(value["release"]) == {"imageConfigIdSha256", "specSha256"},
            "Unsupported backup-window plan or incorrect host/store scope.")
    for digest in value["release"].values():
        state_module._safe_sha(digest, "backup-window release")
    if value["productionRecoveryReviewSha256"] is not None:
        state_module._safe_sha(value["productionRecoveryReviewSha256"], "backup-window recovery review")
    return value, info, hashlib.sha256(content).hexdigest()

def refresh_rollout_window(directory_fd, name, scope, owner, expected, release, review):
    # The caller holds the lifecycle lock. All host plan writers must use it.
    current, info, observed = observe_rollout_window(directory_fd, name, scope, owner)
    require(observed == expected, "Backup-window plan differs from the reviewed digest.")
    for key in ("imageConfigIdSha256", "specSha256"):
        state_module._safe_sha(release.get(key), "successor backup-window release")
    require(set(release) == set(current["release"]), "Unexpected successor backup-window release fields.")
    if review is not None:
        state_module._safe_sha(review, "successor backup-window recovery review")
    updated = {**current, "release": release, "productionRecoveryReviewSha256": review}
    content = state_module._canonical(updated)
    require(len(content) <= 65536, "Successor backup-window plan exceeds its size limit.")
    temporary = ".rollout-window-" + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            new_info = os.fstat(stream.fileno())
            if (new_info.st_uid, new_info.st_gid) != owner:
                os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _, seen, digest = observe_rollout_window(directory_fd, name, scope, owner)
        require(digest == expected and (seen.st_dev, seen.st_ino, seen.st_ctime_ns) ==
                (info.st_dev, info.st_ino, info.st_ctime_ns),
                "Backup-window plan changed before replacement.")
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    readback, final, digest = observe_rollout_window(directory_fd, name, scope, owner)
    require(readback == updated and digest == hashlib.sha256(content).hexdigest()
            and stat.S_IMODE(final.st_mode) == stat.S_IMODE(info.st_mode),
            "Backup-window plan replacement did not verify.")
    return digest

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

def assert_no_volume_writers(volumes, *, allowed=(), readonly_recovery_secret=None):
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
                # Only the exact durably attributed isolated app may reuse
                # the source OIDC client volume read-only. No data/control/
                # backup alias, extra attachment or runtime writer is allowed.
                if (readonly_recovery_secret == (cid,name,path) and
                        mount.get("Name")==name and source==path and
                        mount["Type"]=="volume" and mount["Destination"]=="/run/secrets"
                        and mount["RW"] is False):
                    continue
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
    require(request["nonProduction"] is True or request["production"] is True,
            "An explicit protected environment is required.")
    require(set(spec) in ({"imageReference", "dataVolume", "controlVolume", "clientId"},
                          {"imageReference", "dataVolume", "controlVolume", "clientId", "runtime"},
                          {"imageReference", "dataVolume", "controlVolume", "clientId", "runtime", "publicIngress"}) and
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
    if public_plan is not None:
        verify_public_host(store, proxy_id=None, fresh=True)
    pending = begin_runtime(store, "prepare")
    public_update = None
    if public_plan is not None:
        verify_public_link(store)
        directory = public_module.create_socket_root(public_plan)
        store.record_effects(pending["operationId"], {
            "publicScopeRootSha256": public_module.digest(directory["scopeRoot"]),
            "publicSocketRootSha256": public_module.digest(directory["socketRoot"])})
        public_update = {**store.inspect()["publicIngress"], "directoryIdentity": directory}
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
    if public_plan is not None:
        verify_public_host(store, proxy_id=None)
        require(public_module.observe_socket_custody(public_plan, require_socket=False) ==
                public_update["directoryIdentity"], "Prepared origin custody changed.")
    return finish_runtime(store, pending, public_update=public_update, evidence={
        **auxiliary, "dataRootObservationSha256": roots["data"],
        "controlRootObservationSha256": roots["control"],
        "dataVolume": names["data"], "controlVolume": names["control"],
        "scopeIdentitySha256": expected_scope, "preparedAccounts": "0",
        "earliestExpiry": result["earliestExpiry"], "keyCount": str(result["keyCount"]),
        "proofSha256": digest_file(Path(paths[names["control"]]) / "keyring.proof",
                                   uid=uid, gid=gid, limit=8192),
    })

def runtime_plan(candidate, spec):
    require((request["nonProduction"] is True or request["production"] is True) and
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

def protected_inputs(store, candidate, spec, state, *, verify_connector=True):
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
    public = state.get("publicIngress")
    require((public is None) == (public_plan is None), "Immutable public opt-in plan differs from owner state.")
    if public is not None:
        require(public["plan"] == public_plan.as_payload(), "Protected public scope identity changed.")
        if verify_connector and operation not in ("stop", "reconcile-stop") and not (
                request["production"] and operation == "capture-stop"):
            verify_public_host(store, proxy_id=prior.get("caddyContainerId"))
        verify_public_directory(public)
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

def close_completed_jobs(store, pending, candidate, *, proven_commit=False):
    # Called only after the operation-specific result has been verified.
    effects = store.inspect()["pending"].get("effects", {})
    for prefix in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate", "jobBackup", "jobSourceReview",
                   "jobRehearsal", "jobMigrate"):
        if prefix + "ContainerId" not in effects:
            continue
        cid = effects[prefix + "ContainerId"]
        closed = prefix + "Closed" in effects
        if closed and (pending["action"] != "rollout" or
                cid not in docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()):
            continue
        info = verified_effect_container(candidate, cid, effects[prefix + "ConfigSha256"])
        # A migration may commit and then exit uncleanly. Only a rollout that
        # independently proved the committed records may retire that stopped job.
        proven = proven_commit and prefix == "jobMigrate"
        require(not info["State"]["Running"] and info["State"]["Status"] == "exited" and (proven or (
                info["State"]["ExitCode"] == 0 and not info["State"]["OOMKilled"] and
                not info["State"]["Error"])), "Protected one-shot job closure is uncertain.")
        # Retain identity and proven clean exit even if remove acknowledgement
        # or the final journal receipt is lost. Never remove a running job.
        if not closed:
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
    if mode in ("remote-admin-arm", "remote-enroll", "remote-rotate", "remote-backup"):
        require(store is not None and pending is not None, "Protected job requires durable intent.")
        prefix = {"remote-admin-arm": "jobArm", "remote-enroll": "jobEnroll",
                  "remote-rotate": "jobRotate", "remote-backup": "jobBackup"}[mode]
        return retained_job(store, pending, candidate, prefix, args,
                            input_text=None if selection is None else json.dumps(selection))
    require(mode in ("remote-select", "remote-evidence", "remote-maintenance-evidence"),
            "Unsupported protected application observation.")
    return docker_observe("run", "--rm", *args, timeout=60)

def rollout_offline_mounts(data_root, volume):
    # SQLite needs the volume root for its sidecars. Every other entry (keys,
    # fences) is a read-only mount point, so it cannot be changed or removed.
    mounts = ["--mount", f'type=volume,source={volume},target=/data,volume-nocopy']
    database = {"project.sqlite", "project.sqlite-wal", "project.sqlite-shm", "project.sqlite-journal"}
    entries = sorted(set(os.listdir(data_root)) - database)
    require(len(entries) <= 64, "Protected data root has too many entries to isolate the migration.")
    for entry in entries:
        path = Path(data_root) / entry
        mode = path.lstat().st_mode
        require((stat.S_ISREG(mode) or stat.S_ISDIR(mode)) and not set(entry) & set(',"\r\n'),
                "Protected data entry cannot be isolated from the migration.")
        mounts += ["--mount", f'type=bind,source={path},target=/data/{entry},readonly']
    return mounts


def rollout_offline_job(store, successor, pending, capability, names, paths, *, predecessor_app, material):
    intent = pending["rolloutIntent"]
    operation_id = pending["operationId"]
    current = store.inspect()["pending"]
    require(current["operationId"] == operation_id and current["rolloutIntent"] == intent
            and [step["name"] for step in current["rolloutSteps"]] ==
                (["closed", "backup-verified", "rehearsal-verified"] if intent["version"] == 2
                 else ["closed", "backup-verified"])
            and not any(key.startswith("jobMigrate") for key in current.get("effects", {})),
            "Exact verified backup and a fresh migration intent are required; reconcile an interrupted job.")
    image_id = "sha256:" + successor["imageConfigIdSha256"]
    image = inspect_one("image", intent["imageReference"])
    observed = rollout_schema_capability(image, intent["imageReference"], successor["imageConfigIdSha256"])
    require(observed == capability and public_module.digest(capability) == intent["capabilitySha256"]
            and capability["migration"] is not None
            and not (set(image["Config"].get("Volumes") or {}) - {"/data"}),
            "Offline migration image or mount declaration differs from the reviewed capability.")
    require(not inspect_one("container", predecessor_app)["State"]["Running"],
            "The predecessor app must be stopped before protected migration.")
    assert_no_volume_writers(paths, allowed=(predecessor_app,))
    source = capability["migration"]["source"]
    target = capability["target"]
    owner = (successor["runtimeUid"], successor["runtimeGid"])
    database = Path(paths[names["data"]]) / "project.sqlite"
    require(observe_stopped_rollout_schema(database, owner) == source
            and public_module.digest(source) == intent["sourceSchemaSha256"]
            and public_module.digest(target) == intent["targetSchemaSha256"],
            "The stopped store does not have the exact reviewed predecessor schema.")
    require(rollout_material(paths, names, successor)[1] == material,
            "Stopped source records, keys or control material changed before live migration.")
    mounts = rollout_offline_mounts(paths[names["data"]], names["data"])
    store.record_rollout_step(operation_id, "migration-intent", intent["capabilitySha256"])
    try:
        retained_job(store, pending, successor, "jobMigrate", [
            "--pull", "never", "--network", "none", "--no-healthcheck",
            "--user", f'{owner[0]}:{owner[1]}', "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev",
            *mounts,
            "--entrypoint", capability["migration"]["entrypoint"],
            image_id, source["sha256"], target["sha256"],
        ], timeout=60)
    except subprocess.TimeoutExpired:
        effects = store.inspect()["pending"].get("effects", {})
        cid = effects.get("jobMigrateContainerId")
        if cid is not None and verified_effect_container(
                successor, cid, effects["jobMigrateConfigSha256"])["State"]["Running"]:
            docker_observe("stop", "--time", "5", cid, timeout=15)
        raise RuntimeError("Offline migration timed out; reconcile the retained migration and stopped schema.") from None
    require(observe_stopped_rollout_schema(database, owner) == target,
            "Offline migration did not commit the reviewed successor schema.")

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
    content = text.encode("utf-8")
    return public_module.closed_startup_config(content) if public_plan is not None else content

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
    if public_plan is not None:
        verify_public_link(store)
        common += ["--mount", f"type=bind,source={public_plan.socket_root},target={public_module.PROXY_SOCKET_ROOT}"]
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
    if public_plan is not None:
        verify_public_host(store, proxy_id=cid)
        verify_started_proxy_closed(store, candidate, plan, tls, cid, network_id,
            proxy_address(plan, cid, network_id),
            store.inspect()["pending"]["effects"]["caddyConfigSha256"],
            store.inspect()["pending"]["effects"]["proxyConfigSha256"])
    return cid

def start_application(store, pending, candidate, spec, plan, names, roots, network_id, address, mode, *,
                      prefix="app"):
    cid = docker_observe("create", "--pull", "never", "--name", plan["applicationName"],
                         "--network", network_id, "--network-alias", plan["applicationName"],
                         "--restart", "no", "--user", f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}',
                         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         *label_args(runtime_labels(candidate, "application")),
                         *runtime_mounts(names, secret=True), *env_args(app_environment(candidate, spec, roots, address)),
                         "sha256:" + candidate["imageConfigIdSha256"], mode)
    remember_container(store, pending, candidate, "application", prefix, cid)
    docker_observe("start", cid)
    verified_effect_container(candidate, cid, store.inspect()["pending"]["effects"][prefix + "ConfigSha256"])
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
                 mode, app_running=None, proxy_running=None, readonly_recovery_secret=None):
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
    if public_plan is not None:
        image = inspect_one("image", plan["proxyImage"])
        require(proxy["Config"].get("Entrypoint") == image["Config"].get("Entrypoint") and
                proxy["Config"].get("Cmd") == image["Config"].get("Cmd") and
                "--resume" not in (proxy["Config"].get("Cmd") or []),
                "Protected proxy startup command changed.")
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
    writable = {m["Destination"]: m["Source"] for m in proxy["Mounts"]
                if m["Type"] == "bind" and m["RW"]}
    expected_writable = ({public_module.PROXY_SOCKET_ROOT: str(public_plan.socket_root)}
                         if public_plan is not None else {})
    require(proxy_binds == {"/etc/caddy/tls": str(tls),
                            "/etc/caddy/Caddyfile": str(tls / "Caddyfile")} and
            writable == expected_writable and
            all(m["Type"] == "tmpfs" or m["Type"] == "bind" for m in proxy["Mounts"]) and
            len([m for m in proxy["Mounts"] if m["Type"] == "bind"]) == 2 + len(expected_writable),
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
    assert_no_volume_writers(paths, allowed=(app_id,), readonly_recovery_secret=readonly_recovery_secret)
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

def complete_runtime(store, candidate, pending, roots, paths, evidence, names, *, public_update=None,
                     rolled_back=False):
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
    for key, effect in (("appConfigSha256", "rollbackAppConfigSha256" if rolled_back else "appConfigSha256"),
                        ("caddyConfigSha256", "caddyConfigSha256")):
        if effect in effects:
            evidence[key] = effects[effect]
    return finish_runtime(store, pending, public_update=public_update, rolled_back=rolled_back, evidence={
        **evidence, "dataRootObservationSha256": roots["data"],
        "controlRootObservationSha256": roots["control"],
        "oidcRootSha256": roots["secret"], "backupRootSha256": roots["backup"],
        "clientMaterialSha256": material, "proofSha256": proof,
    })


def unrecorded_rollout_rehearsal(store, candidate, pending):
    if (pending["action"] != "rollout"
            or (pending["rolloutIntent"]["version"] != 2 and "rolloutRecovery" not in pending)
            or "jobRehearsalContainerId" in pending.get("effects", {})):
        return None
    intent = pending["rolloutIntent"]
    name = "pf-auth-" + candidate["storeId"] + "-" + pending["operationId"] + "-jobrehearsal"
    ids = docker_observe("container", "ls", "--all", "--quiet", "--no-trunc",
                         "--filter", "name=^/" + name + "$").splitlines()
    if not ids:
        return None
    require(len(ids) == 1 and re.fullmatch(r"[0-9a-f]{64}", ids[0]),
            "Unrecorded rehearsal identity is ambiguous.")
    info = inspect_one("container", ids[0])
    image = inspect_one("image", intent["imageReference"])
    capability = rollout_schema_capability(image, intent["imageReference"],
                                            intent["successor"]["imageConfigIdSha256"])
    require(public_module.digest(capability) == intent["capabilitySha256"] and capability["migration"] is not None,
            "Unrecorded rehearsal image differs from the reviewed migration.")
    directory = store.root / ("rehearsal-" + pending["operationId"]) / "work"
    mounts = info.get("Mounts") or []
    host = info["HostConfig"]
    state = info["State"]
    require(info["Id"] == ids[0] and info["Name"] == "/" + name
            and info["Image"] == "sha256:" + intent["successor"]["imageConfigIdSha256"]
            and state["Status"] == "created" and not state["Running"]
            and state["StartedAt"] == "0001-01-01T00:00:00Z"
            and not host["AutoRemove"] and host["RestartPolicy"]["Name"] == "no"
            and not host["Privileged"] and host["NetworkMode"] == "none"
            and info["Config"]["User"] == f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}'
            and info["Config"]["Entrypoint"] == [capability["migration"]["entrypoint"]]
            and info["Config"]["Cmd"] == [capability["migration"]["source"]["sha256"],
                                           capability["target"]["sha256"]]
            and len(mounts) == 1 and mounts[0]["Type"] == "bind"
            and mounts[0]["Source"] == str(directory) and mounts[0]["Destination"] == "/data"
            and mounts[0]["RW"] is True,
            "Unrecorded rehearsal is not the exact never-started disposable job.")
    require_labels(info, runtime_labels(candidate, "jobRehearsal"))
    return info


def unrecorded_rollout_app(candidate, spec, pending, network_id):
    # A crash between create and record leaves a successor that has never run.
    if pending["action"] != "rollout" or "appContainerId" in pending.get("effects", {}):
        return None
    plan = runtime_plan(candidate, spec)
    name = plan["applicationName"]
    ids = docker_observe("container", "ls", "--all", "--quiet", "--no-trunc",
                         "--filter", "name=^/" + name + "$").splitlines()
    if len(ids) != 1:
        return None
    info = inspect_one("container", ids[0])
    state, host, config = info["State"], info["HostConfig"], info["Config"]
    mounts = {(mount["Type"], mount.get("Name"), mount["Destination"], mount["RW"]) for mount in info["Mounts"]}
    # The predecessor shares this name, but never the successor image.
    if not (info["Name"] == "/" + name
            and info["Image"] == "sha256:" + state_module.rollout_release(pending)["imageConfigIdSha256"]
            and state["Status"] == "created" and not state["Running"]
            and state["StartedAt"] == "0001-01-01T00:00:00Z"
            and not host["AutoRemove"] and host["RestartPolicy"]["Name"] == "no" and not host["Privileged"]
            and config["User"] == f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}'
            and config["Cmd"] == ["remote-serve"]
            and config["Entrypoint"] == inspect_one("image", info["Image"])["Config"].get("Entrypoint")
            and host["NetworkMode"] == network_id and host["CapDrop"] == ["ALL"] and not host["CapAdd"]
            and host["SecurityOpt"] == ["no-new-privileges"] and not host["PortBindings"]
            and mounts == {("volume", spec["dataVolume"], "/data", True),
                           ("volume", spec["controlVolume"], "/control", True),
                           ("volume", plan["secretVolume"], "/run/secrets", False)}):
        return None
    require_labels(info, runtime_labels(candidate, "application"))
    return info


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
            ("rollbackApp", "application", plan["applicationName"]),
            *((job, job, "pf-auth-" + candidate["storeId"] + "-" + pending["operationId"] + "-" + job.lower())
              for job in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate", "jobBackup",
                          "jobSourceReview", "jobRehearsal", "jobMigrate")),
        ):
            key = prefix + "ContainerId"
            if key not in source:
                continue
            cid = source[key]
            fingerprint = source.get(prefix + "ConfigSha256")
            require(re.fullmatch(r"[0-9a-f]{64}", cid) is not None and
                    isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None,
                    "Recorded recovery identity is incomplete.")
            image = plan["proxyImageId"] if role == "proxy" else candidate["imageConfigIdSha256"]
            if pending["action"] == "rollout" and source is effects and prefix in ("app", "jobRehearsal", "jobMigrate"):
                release = (state_module.rollout_release(pending) if prefix == "app"
                           else pending["rolloutIntent"]["successor"])
                image = release["imageConfigIdSha256"]
            records[cid] = (role, name, fingerprint, image)
    # Any created container not durably recorded before start is uncertain.
    # No lookup by name or label alone can grant stop authority.
    actual = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    owned = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc",
                    "--filter", "label=com.project-forge.remote-auth.store=" + candidate["storeId"]).splitlines())
    if owned - set(records):
        unrecorded = unrecorded_rollout_rehearsal(store, candidate, pending)
        if unrecorded is not None:
            cid = unrecorded["Id"]
            records[cid] = ("jobRehearsal", unrecorded["Name"].removeprefix("/"),
                            effect_fingerprint(unrecorded), pending["rolloutIntent"]["successor"]["imageConfigIdSha256"])
        orphan = unrecorded_rollout_app(candidate, spec, pending, effects.get("networkId", prior.get("networkId")))
        if orphan is not None:
            records[orphan["Id"]] = ("application", plan["applicationName"], effect_fingerprint(orphan),
                                     orphan["Image"].removeprefix("sha256:"))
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
    for cid, (role, name, fingerprint, image) in records.items():
        if cid not in actual:
            result.append({"containerId": cid, "role": role, "state": "absent", "running": False})
            continue
        info = verified_effect_container(candidate, cid, fingerprint)
        require(info["Name"] == "/" + name and info["Image"] == "sha256:" + image,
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
    record = state.get("publicIngress")
    require((record is None) == (public_plan is None),
            "Immutable public opt-in differs from pending recovery custody.")
    if record is not None:
        verify_held_locks()
        require(record["plan"] == public_plan.as_payload(), "Exact recovery public plan changed.")
        if record["directoryIdentity"] is not None:
            observed = public_module.observe_socket_custody(
                public_plan, require_socket=os.path.lexists(public_plan.socket_path))
            require({key: observed[key] for key in ("scopeRoot", "socketRoot")} ==
                    record["directoryIdentity"], "Protected recovery directory identity changed.")
            if "socket" in observed:
                if record["exposure"] == "open":
                    require(observed["socket"] == record["socketIdentity"],
                            "Committed recovery socket identity changed.")
                else:
                    require(pending["action"] in ("public-activate", "public-reactivate") and
                            any(step["name"] == "reloadIntent" for step in pending["publicSteps"]),
                            "Unrecorded public listener prevents exact recovery.")
            # Pending activation may have created a socket after reload intent
            # but before receipt. Never unlink that uncommitted socket.
        else:
            require(pending["action"] == "prepare" and
                    not any(item["role"] == "proxy" for item in result),
                    "Unbound public directory cannot authorize proxy recovery.")
    return {"phase": "HOLD", "admitted": False, "pendingOperationId": pending["operationId"],
            "pendingAction": pending["action"], "containers": sorted(result, key=lambda entry: entry["containerId"])}

def stop_held_runtime(store, candidate, spec, state, *, operation_id=None):
    observed = held_runtime(store, candidate, spec, state)
    require((request["operationId"] if operation_id is None else operation_id) == observed["pendingOperationId"],
            "Stop-only recovery authorization does not name the exact pending operation.")
    # Close proxy first, then exact app and one-shot writers; never remove
    # containers, clear HOLD, promote phase, retry an effect or alter data.
    def stop_exact(item):
        if item["running"]:
            # Re-observe under the same host/owner locks before every stop.
            fresh = held_runtime(store, candidate, spec, state)
            require(item in fresh["containers"], "Protected recovery process state changed.")
            docker_observe("stop", "--time", "10", item["containerId"])

    for item in observed["containers"]:
        if item["role"] == "proxy":
            stop_exact(item)
    if public_plan is not None:
        # Prove closure before stopping any backend or retained writer.
        closed = held_runtime(store, candidate, spec, state)
        require(not any(item["running"] for item in closed["containers"] if item["role"] == "proxy"),
                "Exact protected proxy is still running.")
        verify_unix_closed()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            require(probe.connect_ex(("127.0.0.1", spec["runtime"]["loopbackPort"])) != 0,
                    "Private proxy listener has not closed.")
    for item in observed["containers"]:
        if item["role"] != "proxy":
            stop_exact(item)
    result = held_runtime(store, candidate, spec, state)
    require(not any(item["running"] for item in result["containers"]),
            "Exact protected stop-only isolation was not observed.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        require(probe.connect_ex(("127.0.0.1", spec["runtime"]["loopbackPort"])) != 0,
                "Private proxy listener has not closed.")
    if public_plan is not None:
        # Never remove an unrecorded socket or clear the owner/scope intent.
        verify_unix_closed()
        result["publicExposure"] = "closed"
    require(store.inspect() == state, "Protected journal changed during stop-only recovery.")
    return result

def private_transition(store, candidate, operation, spec, selection=None):
    state = store.inspect()
    if request["production"] and operation in ("serve", "resume"):
        require(recovery_review_sha is not None, "Exact accepted Production recovery review required.")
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
        if request["production"] and phase == "serving":
            admitted = (admitted and recovery_review_sha is not None and
                        prior.get("productionRecoveryReviewSha256") == recovery_review_sha)
        if admitted:
            private_health(candidate, plan, tls)
        public_status = {}
        if public_plan is not None:
            try:
                exposure = observe_public_exposure(state["publicIngress"], prior["caddyContainerId"], proxy_running)
            except (RuntimeError, DeploymentKitError, OSError, ValueError, KeyError):
                exposure = "unknown"
            public_status["publicExposure"] = exposure
            if exposure == "unknown":
                admitted = False
        return {**public_status, "phase": phase, "appRunning": app_running, "proxyRunning": proxy_running,
                "admitted": admitted, "keys": keys, "binding": {
                    "appContainerId": prior["appContainerId"],
                    "caddyContainerId": prior["caddyContainerId"],
                    "networkId": prior["networkId"], "specSha256": candidate["specSha256"],
                    "remotePort": plan["loopbackPort"], "phase": phase}}
    expected_phase = {"capture-start": "prepared", "arm": "capturing",
                      "capture-stop": "capturing", "select": "captured-stopped",
                      "enroll": "captured-stopped", "serve": "enrolled-stopped",
                      "stop": "serving", "reconcile-stop": "serving",
                      "resume": "stopped", "rotate": "stopped",
                      "backup": state["phase"] if state["phase"] in ("enrolled-stopped", "stopped") else "stopped"}[operation]
    require(state["phase"] == expected_phase, "Private Auth operation is not admitted in this phase.")
    if operation == "capture-start":
        assert_no_volume_writers(paths)
        require(not set(docker_observe("container", "ls", "--all", "--format", "{{.Names}}").splitlines())
                    & {plan["applicationName"], plan["proxyName"]} and
                plan["networkName"] not in docker_observe("network", "ls", "--format", "{{.Name}}").splitlines(),
                "Fresh private runtime resources already exist.")
        synthetic_provider(plan)
        prepared_evidence = auth_observation(candidate, spec, roots, names, "prepared", 0)
        pending = begin_runtime(store, operation)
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
    for key in ("authPhase", "accounts", "scopeIdentitySha256", "earliestExpiry", "backupId", "backupInventorySha256", "keyCount",
                "appConfigSha256", "caddyConfigSha256", "productionRecoveryReviewSha256"):
        if key in prior:
            evidence[key] = prior[key]
    if request["production"] and operation in ("serve", "resume"):
        evidence["productionRecoveryReviewSha256"] = recovery_review_sha
    app_id, caddy_id = evidence["appContainerId"], evidence["caddyContainerId"]
    mode = "remote-capture" if expected_phase in ("capturing", "captured-stopped", "enrolled-stopped") else "remote-serve"
    app_running = operation in ("arm", "capture-stop", "stop")
    proxy_running = app_running
    if operation == "reconcile-stop":
        app_running, proxy_running = False, None
    elif public_plan is not None and operation == "stop":
        proxy_running = None
    _, actual_proxy_running = observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                                          mode=mode, app_running=app_running, proxy_running=proxy_running)
    if public_plan is not None and operation not in ("stop", "reconcile-stop"):
        verify_public_closed(caddy_id, running=actual_proxy_running)
    if operation in ("select", "enroll"):
        selected = json.loads(app_job(candidate, spec, roots, names, "remote-select"))
        if operation == "select":
            return {"selection": selected}
        require(selected == selection, "Selected administrator does not match the live stopped capture.")
    pending = begin_runtime(store, operation)
    response = None
    public_update = None
    if operation == "arm":
        challenge = app_job(candidate, spec, roots, names, "remote-admin-arm", store=store, pending=pending)
        require(re.fullmatch(r"[0-9a-f]{64}", challenge), "Private administrator challenge is malformed.")
        response = {"challenge": challenge}
    elif operation in ("capture-stop", "stop", "reconcile-stop"):
        if public_plan is not None:
            verify_public_link(store)
            verified_effect_container(candidate, caddy_id, evidence["caddyConfigSha256"])
        if actual_proxy_running:
            docker_observe("stop", caddy_id)
        if public_plan is not None:
            public_update = close_public_after_stop(store, caddy_id)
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
        if public_plan is not None:
            verify_started_proxy_closed(store, candidate, plan, tls, caddy_id,
                evidence["networkId"], evidence["trustedProxyAddress"],
                evidence["caddyConfigSha256"], evidence["proxyConfigSha256"])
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
        if public_plan is not None:
            verify_started_proxy_closed(store, candidate, plan, tls, caddy_id,
                evidence["networkId"], evidence["trustedProxyAddress"],
                evidence["caddyConfigSha256"], evidence["proxyConfigSha256"])
        require(proxy_address(plan, caddy_id, evidence["networkId"]) == evidence["trustedProxyAddress"],
                "Private proxy peer changed; no automatic rebind.")
        docker_observe("start", app_id)
        private_health(candidate, plan, tls)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode=mode, app_running=True, proxy_running=True)
    elif operation in ("rotate", "backup"):
        result = json.loads(app_job(candidate, spec, roots, names, "remote-rotate" if operation == "rotate" else "remote-backup", backup=True,
                                    store=store, pending=pending))
        require(re.fullmatch(r"[0-9a-f]{32}", str(result.get("BackupId"))) and
                type(result.get("KeyCount")) is int and (2 if operation == "rotate" else 1) <= result["KeyCount"] <= 128,
                "Remote key maintenance did not return bounded verified backup evidence.")
        observation = auth_observation(candidate, spec, roots, names, "enrolled", maintenance=operation == "backup")
        require(result.get("ScopeIdentitySha256") == observation["IdentitySha256"] and
                result.get("EarliestExpiry") == observation.get("earliestExpiry") and
                result["KeyCount"] == observation["keyCount"],
                "Remote key maintenance result differs from independent observation.")
        complete = Path(paths[names["backup"]]) / result["BackupId"] / "complete"
        require(private_file(complete, uid=candidate["runtimeUid"], gid=candidate["runtimeGid"],
                             limit=256).decode() == observation["IdentitySha256"] + ":" + candidate["storeId"],
                "Verified independent maintenance backup completion is missing.")
        if operation == "backup":
            inventory = result.get("InventorySha256")
            require(isinstance(inventory, str) and re.fullmatch(r"[0-9a-f]{64}", inventory) and
                    digest_file(complete.parent / "inventory.json", uid=candidate["runtimeUid"],
                                gid=candidate["runtimeGid"], limit=65536) == inventory,
                    "Independent stopped backup inventory differs from Auth evidence.")
            evidence["backupInventorySha256"] = inventory
        else:
            evidence.pop("backupInventorySha256", None)
        evidence.update({"backupId": result["BackupId"], "keyCount": str(result["KeyCount"]),
                         "earliestExpiry": result["EarliestExpiry"]})
    # Always retain exact observed identities, including after arm or
    # maintenance. Private responses are never included in the journal.
    if operation in ("arm", "enroll", "rotate", "backup"):
        close_completed_jobs(store, pending, candidate)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, evidence,
                     mode=mode, app_running=operation == "arm", proxy_running=operation == "arm")
    if public_plan is not None:
        result = complete_runtime(store, candidate, pending, roots, paths, evidence, names,
                                  public_update=public_update)
    else:
        result = complete_runtime(store, candidate, pending, roots, paths, evidence, names)
    return result if response is None else {"state": result, **response}


def connector_file_observation(path, *, mode=None, uid=None, limit=1048576):
    # Only digests/metadata leave this function; token bytes are never printed.
    require(os.path.realpath(path) == str(path), "Connector material path is linked.")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        identity = public_module.inode_identity(info)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (mode is None or stat.S_IMODE(info.st_mode) == mode)
                and (uid is None or (info.st_uid == uid and info.st_gid == uid))
                and 0 < info.st_size <= limit and public_module.inode_identity(path.lstat()) == identity,
                "Connector material identity is unsafe.")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
        require(len(data) == info.st_size and
                public_module.inode_identity(os.fstat(fd)) == identity and
                public_module.inode_identity(path.lstat()) == identity,
                "Connector material changed during observation.")
        return {"inode": identity, "sha256": hashlib.sha256(data).hexdigest()}
    finally:
        os.close(fd)


def connector_siblings(selected, route_root):
    entries = {}
    def tree(root, label):
        require(root.is_dir() and os.path.realpath(root) == str(root),
                "Sibling root is unavailable or linked.")
        for directory, dirs, files in os.walk(root, followlinks=False):
            for name in sorted(dirs + files):
                path = Path(directory) / name
                if path == route_root / scope_module.MARKER:
                    continue
                info = path.lstat()
                require(len(entries) < 512 and not stat.S_ISLNK(info.st_mode),
                        "Unexpected or oversized connector sibling inventory.")
                item = {"inode": public_module.inode_identity(info)}
                if stat.S_ISREG(info.st_mode):
                    item = connector_file_observation(path, limit=262144)
                else:
                    require(stat.S_ISDIR(info.st_mode) or stat.S_ISSOCK(info.st_mode),
                            "Unexpected sibling origin entry.")
                entries[label + "/" + str(path.relative_to(root))] = item
    tree(route_root, "routes")
    tree(selected.scope_root, "origin")
    shared_config = Path(assets_module.PLATFORM_ROOT) / "proxy/conf.d" / (
        "90-project-forge-auth-" + selected.scope + ".caddy")
    network = inspect_one("network", assets_module.NETWORK_NAME)
    members = {cid: {"config": effect_fingerprint(inspect_one("container", cid)), "endpoint": endpoint}
               for cid, endpoint in network["Containers"].items() if cid != selected.connector_id}
    return public_module.digest({"entries": entries, "networkId": network["Id"], "members": members,
        "sharedConfig": connector_file_observation(shared_config, uid=0)})



def source_file_inventory(selected, candidate, *, file_limit=2**31, expected_hashes=None):
    inventory = {}
    def walk(path, key, depth):
        require(depth <= 2 and len(inventory) < 400 and os.path.realpath(path) == str(path),
                "Source recovery inventory exceeds bounded single-store profile.")
        before = path.lstat()
        require(before.st_uid == candidate["runtimeUid"] and before.st_gid == candidate["runtimeGid"],
                "Source recovery material has foreign ownership.")
        identity = [before.st_dev, before.st_ino, before.st_uid, before.st_gid,
                    stat.S_IMODE(before.st_mode)]
        if stat.S_ISDIR(before.st_mode):
            require(stat.S_IMODE(before.st_mode) == 0o700, "Source recovery directory is not private.")
            inventory[key] = {"identity": identity}
            children = sorted(path.iterdir(), key=lambda item: item.name)
            require(len(children) <= 140, "Source recovery directory exceeds bounded profile.")
            for child in children:
                walk(child, key + "/" + child.name, depth + 1)
            require(sorted(path.iterdir(), key=lambda item: item.name) == children,
                    "Source recovery directory changed during observation.")
        else:
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                    and stat.S_IMODE(before.st_mode) == 0o600 and 0 < before.st_size <= file_limit,
                    "Source recovery file is unsafe or outside selected bounds.")
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as stream:
                opened = os.fstat(stream.fileno())
                require((opened.st_dev, opened.st_ino) == (before.st_dev, before.st_ino),
                        "Source recovery file changed before reading.")
                hashed = hashlib.file_digest(stream, "sha256").hexdigest()
                after = os.fstat(stream.fileno())
            require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) ==
                    (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns),
                    "Source recovery file changed during observation.")
            inventory[key] = {"identity": identity, "sha256": hashed, "size": before.st_size}
        named = path.lstat()
        require((named.st_dev, named.st_ino, named.st_mode, named.st_uid, named.st_gid,
                 named.st_mtime_ns, named.st_ctime_ns) ==
                (before.st_dev, before.st_ino, before.st_mode, before.st_uid, before.st_gid,
                 before.st_mtime_ns, before.st_ctime_ns), "Source recovery material changed.")
    for kind, path in selected.items():
        walk(path, kind, 0)
    if expected_hashes is not None:
        require({key: entry["sha256"] for key, entry in inventory.items() if "sha256" in entry}
                == expected_hashes, "Canonical rollout backup files differ from the verified inventory.")
    return public_module.digest(inventory)


def isolated_source_material(paths, names, backup_id, candidate):
    # Hash complete single-store source/control and the exact selected backup.
    selected = {kind: Path(paths[names[kind]]) for kind in ("data", "control")}
    selected["backup"] = Path(paths[names["backup"]]) / backup_id
    require(set(os.listdir(selected["data"])) == {"keys", "project.sqlite", "runtime.lock"}
            and set(os.listdir(selected["control"])) == {
                "administrator.lock", "enrollment-setup.json", "keyring.proof"},
            "Source has unsupported or incomplete single-store material.")
    return source_file_inventory(selected, candidate)


def rollout_verification_digest(snapshot, result, candidate, intent, backup, material, source, target, policy=None):
    require(public_module.digest(source) == intent["sourceSchemaSha256"]
            and public_module.digest(target) == intent["targetSchemaSha256"],
            "Rollout verification schemas differ from the reviewed intent.")
    owner = (candidate["runtimeUid"], candidate["runtimeGid"])
    backup_material = source_file_inventory({"backup": snapshot}, candidate, file_limit=(1 << 63) - 1)
    verified = rollout_verify_result(snapshot, result, owner, source, target, policy)
    require(source_file_inventory({"backup": snapshot}, candidate, file_limit=(1 << 63) - 1) == backup_material,
            "Rollout backup changed during verification.")
    return public_module.digest({"intent": intent, "backup": backup, "backupMaterial": backup_material,
                                 "closedMaterial": material, "policy": policy, "result": verified})


def rollout_custody(paths, names, candidate):
    data, control = (Path(paths[names[key]]) for key in ("data", "control"))
    return source_file_inventory(
        {"keys": data / "keys", "runtime": data / "runtime.lock", "control": control}, candidate)


def rollout_material(paths, names, candidate, projection=None, *, policy=None, phase=None):
    custody = rollout_custody(paths, names, candidate)
    owner = (candidate["runtimeUid"], candidate["runtimeGid"])
    columns, records = rollout_record_inventory(
        Path(paths[names["data"]]) / "project.sqlite", owner, projection, policy=policy, phase=phase)
    return columns, public_module.digest({"custody": custody, "records": records})


@contextmanager
def rollout_window_directory(path):
    if path is None:
        yield None, None
        return
    selected = Path(path)
    require(selected.is_absolute() and str(selected) == path and len(path) <= 512
            and len(selected.parts) >= 3 and ".." not in selected.parts,
            "Exact absolute backup-window plan path required.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in selected.parts[1:-1]:
            previous = fd
            child = os.open(part, flags, dir_fd=previous)
            fd = child
            os.close(previous)
            info = os.fstat(fd)
            require(info.st_uid == 0 and not info.st_mode & 0o022,
                    "Backup-window path traverses a directory writable outside the host authority.")
        yield fd, selected.name
    finally:
        os.close(fd)


def rollout_window_subject(fd, name, scope, predecessor, predecessor_review, successor, successor_review):
    if fd is None:
        return None, None
    value, _, digest = observe_rollout_window(fd, name, scope, (0, 0))
    require(value["release"] == predecessor and
            value["productionRecoveryReviewSha256"] == predecessor_review,
            "Backup-window plan is not bound to the exact predecessor release and review.")
    updated = {**value, "release": successor, "productionRecoveryReviewSha256": successor_review}
    return digest, hashlib.sha256(state_module._canonical(updated)).hexdigest()


def rollout_prepare_host(store, candidate, spec, evidence, fd, name, *, verify_successor):
    observed = store.inspect()
    pending = observed.get("pending")
    resuming = observed["holdReasons"] == ["pending-operation"] and pending["action"] == "rollout"
    require(resuming or observed["phase"] in ("serving", "stopped"),
            "Rollout requires committed serving or stopped custody; reconcile HOLD first.")
    require(not resuming or "rolloutRecovery" not in pending,
            "A recovery successor was authorized for this held rollout; continue with rollout-recover-prepare.")
    public = observed.get("publicIngress")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, observed)
    if public is not None:
        verify_held_locks()
        if resuming:
            link = scope_module.link_value(public_plan.scope, store.root.name, pending, public)
            scope_module.verify_link(public_plan.scope, public_route_root(), link, owner_root=store.owner_root)
        else:
            scope_module.guard_scope(public_plan.scope, public_route_root(), owner_root=store.owner_root)
    running = observed["committedPhase"] == "serving"
    if resuming:
        held = held_runtime(store, candidate, spec, observed)
        require(not any(item["running"] for item in held["containers"]),
                "Stop-only reconciliation must prove all rollout writers are closed before retry.")
    else:
        observe_pair(candidate, spec, plan, names, paths, roots, tls, prior, mode="remote-serve",
                     app_running=running, proxy_running=running)
        if public is not None:
            require(observe_public_exposure(public, prior["caddyContainerId"], running) == public["exposure"],
                    "Public exposure differs from committed custody.")
    restore_public = public is not None and public["exposure"] == "open"
    require(restore_public == ("publicIntent" in evidence),
            "Rollout needs an exact existing-binding provider plan if and only if public exposure is open.")
    reactivation = None
    if restore_public:
        closed = {**public, "exposure": "configured-closed", "openConfigSha256": None, "socketIdentity": None}
        public_module.validate_public_intent(evidence["publicIntent"], "public-reactivate", record=closed)
        require(all(public["binding"][key] == value for key, value in evidence["provider"].items()),
                "Reviewed provider differs from the existing binding.")
        reactivation = public_module.digest({"intent": evidence["publicIntent"], "provider": evidence["provider"]})
    release = {key: candidate[key] for key in ("specSha256", "imageConfigIdSha256")}
    successor = evidence["successor"]
    successor_spec = {**spec, "imageReference": successor["imageReference"]}
    successor_release = {"specSha256": public_module.digest(successor_spec),
                         "imageConfigIdSha256": successor["imageConfigIdSha256"]}
    successor_candidate = {**candidate, **successor_release}
    review = None
    if request["production"]:
        review = state_module.validate_production_recovery_review(
            successor["productionRecoveryReview"], successor_candidate, successor_spec)
    capability = successor["schemaCapability"]
    state_module.validate_rollout_schema(capability)
    if verify_successor:
        image = inspect_one("image", successor["imageReference"])
        require(rollout_schema_capability(image, successor["imageReference"],
                                         successor["imageConfigIdSha256"]) == capability
                and successor["migrationMountsSupported"] is
                    (not (set(image["Config"].get("Volumes") or {}) - {"/data"})),
                "Target successor image capability differs from the reviewed workstation image.")
        runtime_plan(successor_candidate, successor_spec)
    if resuming:
        source = capability["target"]
        source_sha = pending["rolloutIntent"]["sourceSchemaSha256"]
        if public_module.digest(source) != source_sha and capability["migration"] is not None:
            source = capability["migration"]["source"]
        require(public_module.digest(source) == source_sha,
                "The reviewed source schema cannot be reconstructed from the successor capability.")
    else:
        observe_schema = observe_serving_rollout_schema if running else observe_stopped_rollout_schema
        source = observe_schema(
            Path(paths[names["data"]]) / "project.sqlite", (candidate["runtimeUid"], candidate["runtimeGid"]))
    operation_kind = rollout_schema_operation(source, capability)
    if operation_kind == "migrate-schema":
        require(evidence["backup"] is True and successor["migrationMountsSupported"] is True,
                "Offline migration requires a verified backup and a supported image mount declaration.")
    scope = {"storeId": candidate["storeId"], "targetHostIdSha256": candidate["targetHostIdSha256"]}
    window_path_sha = None if fd is None else public_module.digest(evidence["backupWindow"])
    if resuming and fd is not None:
        old_window = pending["rolloutIntent"]["windowSha256"]
        new_window = pending["rolloutIntent"]["successorWindowSha256"]
        _, _, seen_window = observe_rollout_window(fd, name, scope, (0, 0))
        require(seen_window in (old_window, new_window),
                "The backup window is neither the reviewed predecessor nor the verified successor plan.")
    else:
        old_window, new_window = rollout_window_subject(
            fd, name, scope, release, prior.get("productionRecoveryReviewSha256"), successor_release, review)
    intent = {
        "version": (pending["rolloutIntent"]["version"] if resuming
                    else 2 if operation_kind == "migrate-schema" else 1),
        "sequence": observed["sequence"], "predecessor": release,
        "successor": successor_release, "imageReference": successor["imageReference"],
        "capabilitySha256": public_module.digest(capability),
        "sourceSchemaSha256": public_module.digest(source),
        "targetSchemaSha256": public_module.digest(capability["target"]),
        "backupRequired": evidence["backup"], "publicRecordSha256": public_module.digest(public) if public else None,
        "restorePublic": restore_public, "publicReactivationSha256": reactivation,
        "recoveryReviewSha256": review, "windowSha256": old_window, "successorWindowSha256": new_window,
        "windowPathSha256": window_path_sha,
    }
    state_module._validate_rollout_intent(intent, production=request["production"])
    require(not resuming or pending["rolloutIntent"] == intent, "Only the original exact held rollout may resume.")
    subject = {"scopeSha256": observed["scopeSha256"], "currentPhase": observed["committedPhase"], "rolloutIntent": intent,
               "backupWindow": evidence["backupWindow"], "operation": operation_kind,
               "sourceSchema": source, "targetSchema": capability["target"]}
    if operation_kind == "migrate-schema" and capability["version"] == 2:
        subject["recordPolicy"] = capability["migration"]["recordPolicy"]
    return subject, (successor_candidate, successor_spec, capability, observed, plan, names, paths, roots, tls, prior)


def rollout_verify_backup(store, pending, candidate, spec, roots, names, observed_auth):
    result = json.loads(app_job(candidate, spec, roots, names, "remote-backup", backup=True,
                                store=store, pending=pending))
    backup_id = result.get("BackupId")
    inventory = result.get("InventorySha256")
    require(isinstance(backup_id, str) and re.fullmatch(r"[0-9a-f]{32}", backup_id)
            and isinstance(inventory, str) and re.fullmatch(r"[0-9a-f]{64}", inventory)
            and result.get("ScopeIdentitySha256") == observed_auth["IdentitySha256"]
            and result.get("EarliestExpiry") == observed_auth["earliestExpiry"]
            and result.get("KeyCount") == observed_auth["keyCount"],
            "Canonical pre-rollout backup does not match enrolled Auth observation.")
    close_completed_jobs(store, pending, candidate)
    return {"backupId": backup_id, "backupInventorySha256": inventory}


def rollout_backup_path(candidate, paths, names, reference, scope_identity):
    backup = Path(paths[names["backup"]]) / reference["backupId"]
    owner = {"uid": candidate["runtimeUid"], "gid": candidate["runtimeGid"]}
    marker = (scope_identity + ":" + candidate["storeId"]).encode()
    inventory = private_file(backup / "inventory.json", limit=65536, **owner)
    require(private_file(backup / "complete", limit=256, **owner) == marker
            and hashlib.sha256(inventory).hexdigest() == reference["backupInventorySha256"],
            "Independent canonical backup completion or inventory is missing.")
    record = json.loads(inventory)
    files = record.get("files") if isinstance(record, dict) else None
    required = {"project.sqlite", "keyring.proof", "runtime.lock", "administrator.lock", "enrollment-setup.json"}
    require(isinstance(files, dict) and required <= set(files)
            and any(key.startswith("keys/") for key in files)
            and all((key in required or re.fullmatch(r"keys/[^/]+", key))
                    and isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                    for key, value in files.items())
            and record.get("schemaVersion") == 1 and record.get("backupId") == reference["backupId"]
            and record.get("sourceScopeSha256") == scope_identity and record.get("storeId") == candidate["storeId"],
            "Canonical rollout backup inventory has the wrong scope or file set.")
    hashes = {f"backup/{key}": value for key, value in files.items()}
    hashes["backup/inventory.json"] = reference["backupInventorySha256"]
    hashes["backup/complete"] = hashlib.sha256(marker).hexdigest()
    source_file_inventory({"backup": backup}, candidate, file_limit=(1 << 63) - 1, expected_hashes=hashes)
    return backup / "project.sqlite"


def rollout_dispose_rehearsal(store, candidate, pending):
    operation_id = pending["operationId"]
    require(re.fullmatch(r"[0-9a-f]{32}", operation_id), "Exact rollout operation required for copy cleanup.")
    directory = store.root / ("rehearsal-" + operation_id)
    current = store.inspect()["pending"]
    effects = current.get("effects", {})
    cid = effects.get("jobRehearsalContainerId")
    if cid is None:
        unrecorded = unrecorded_rollout_rehearsal(store, candidate, current)
        if unrecorded is not None:
            docker_observe("container", "rm", unrecorded["Id"])
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and os.path.realpath(directory) == str(directory)
            and (info.st_uid, info.st_gid) == (store.owner_uid, store.owner_gid)
            and stat.S_IMODE(info.st_mode) == 0o700
            and shutil.rmtree.avoids_symlink_attacks,
            "Disposable rollout copy cannot be safely removed.")
    present = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    if cid in present:
        job = verified_effect_container(candidate, cid, effects["jobRehearsalConfigSha256"])
        require(not job["State"]["Running"], "Running rehearsal cannot release its disposable copy.")
        docker_observe("container", "rm", cid)
    shutil.rmtree(directory)
    os.fsync(store._directory_fd)


def rollout_rehearsal(store, candidate, successor, pending, capability, snapshot, backup, material, source, target,
                      *, policy=None):
    operation_id = pending["operationId"]
    current = store.inspect()["pending"]
    completed = [step["name"] for step in current["rolloutSteps"]]
    # A legacy (v1) held migration is replayed only while its recovery proof is open.
    replay = current["rolloutIntent"]["version"] == 1
    require(current["operationId"] == operation_id and completed[:2] == ["closed", "backup-verified"]
            and (("migration-intent" in completed and "rolloutRecovery" in current
                  and "verificationSha256" not in current["rolloutRecovery"]) if replay else len(completed) == 2),
            "Rehearsal requires the exact stopped rollout and verified backup.")
    intent, effects = current["rolloutIntent"], current.get("effects", {})
    owner = (candidate["runtimeUid"], candidate["runtimeGid"])
    directory = store.root / ("rehearsal-" + operation_id)
    work = directory / "work"
    copy = work / "project.sqlite"
    if policy is None:
        policy = capability["migration"].get("recordPolicy")
    if "jobRehearsalContainerId" not in effects:
        rollout_dispose_rehearsal(store, candidate, pending)
        original_backup = source_file_inventory({"backup": snapshot}, candidate, file_limit=(1 << 63) - 1)
        if policy is not None:
            rollout_record_inventory(snapshot, owner, policy=policy, phase="before")
        os.mkdir(directory, 0o700)
        os.fsync(store._directory_fd)
        os.mkdir(work, 0o700)
        os.chown(work, *owner)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        source_fd = os.open(snapshot, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            dest_fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.fchown(dest_fd, *owner)
                with os.fdopen(os.dup(source_fd), "rb") as source_stream, \
                        os.fdopen(os.dup(dest_fd), "wb") as target_stream:
                    shutil.copyfileobj(source_stream, target_stream, length=1024 * 1024)
                    target_stream.flush()
                os.fsync(dest_fd)
            finally:
                os.close(dest_fd)
        finally:
            os.close(source_fd)
        directory_fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        require(source_file_inventory({"backup": snapshot}, candidate, file_limit=(1 << 63) - 1) == original_backup
                and observe_stopped_rollout_schema(copy, owner) == source
                and rollout_record_inventory(copy, owner) == rollout_record_inventory(snapshot, owner),
                "Disposable copy differs from the verified backup.")
        image_id = "sha256:" + successor["imageConfigIdSha256"]
        image = inspect_one("image", intent["imageReference"])
        require(rollout_schema_capability(image, intent["imageReference"], successor["imageConfigIdSha256"])
                == capability and public_module.digest(capability) == intent["capabilitySha256"]
                and not (set(image["Config"].get("Volumes") or {}) - {"/data"}),
                "Rehearsal image differs from the reviewed immutable capability.")
        retained_job(store, pending, successor, "jobRehearsal", [
            "--pull", "never", "--network", "none", "--no-healthcheck",
            "--user", f'{owner[0]}:{owner[1]}', "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev",
            "--pids-limit", "128", "--memory", "1g",
            "--mount", f'type=bind,source={work},target=/data',
            "--entrypoint", capability["migration"]["entrypoint"],
            image_id, source["sha256"], target["sha256"],
        ], timeout=60)
        current = store.inspect()["pending"]
        effects = current["effects"]
    cid = effects["jobRehearsalContainerId"]
    present = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    if cid in present:
        job = verified_effect_container(successor, cid, effects["jobRehearsalConfigSha256"])
        require(not job["State"]["Running"] and job["State"]["Status"] == "exited"
                and job["State"]["ExitCode"] == 0 and not job["State"]["OOMKilled"]
                and not job["State"]["Error"], "Rehearsal migration did not complete cleanly.")
    else:
        require(effects.get("jobRehearsalClosed") == "yes", "Rehearsal job identity is missing.")
    if effects.get("jobRehearsalClosed") != "yes":
        store.record_effects(operation_id, {"jobRehearsalClosed": "yes"})
    verified = rollout_verification_digest(snapshot, copy, candidate, intent, backup, material, source, target, policy)
    if not replay:
        store.record_rollout_step(operation_id, "rehearsal-verified", verified)
        rollout_dispose_rehearsal(store, candidate, pending)
    return verified


def restore_rollout_predecessor(store, candidate, spec, subject, context, columns, material, fd, name):
    # Restart the predecessor only on exact evidence that schema, records, keys,
    # control material and backup window are untouched. Otherwise stay in HOLD.
    plan, names, paths, roots, tls, prior = context[4:]
    pending = store.inspect()["pending"]
    steps = {step["name"] for step in pending["rolloutSteps"]}
    effects = pending.get("effects", {})
    if "closed" not in steps or "private-health" in steps:
        return False
    if fd is not None:
        scope = {"storeId": candidate["storeId"], "targetHostIdSha256": candidate["targetHostIdSha256"]}
        if observe_rollout_window(fd, name, scope, (0, 0))[2] != pending["rolloutIntent"]["windowSha256"]:
            return False
    database = Path(paths[names["data"]]) / "project.sqlite"
    owner = (candidate["runtimeUid"], candidate["runtimeGid"])
    if (observe_stopped_rollout_schema(database, owner) != subject["sourceSchema"]
            or rollout_material(paths, names, candidate, columns)[1] != material):
        return False
    present = set(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    for prefix in ("app", "jobBackup", "jobRehearsal", "jobMigrate"):
        cid = effects.get(prefix + "ContainerId")
        if cid in present:
            require(not verified_effect_container(candidate, cid, effects[prefix + "ConfigSha256"])["State"]["Running"],
                    "Failed rollout containers must be stopped before predecessor restore.")
            docker_observe("container", "rm", cid)
    app_id, caddy_id = prior["appContainerId"], prior["caddyContainerId"]
    retained = app_id in present
    if retained:
        require(not verified_effect_container(candidate, app_id, prior["appConfigSha256"])["State"]["Running"],
                "Predecessor must be stopped before restore.")
    assert_no_volume_writers(paths, allowed=(app_id,) if retained else ())
    public = store.inspect().get("publicIngress")
    if public is not None and public["exposure"] == "open":
        public = {**public, "exposure": "configured-closed", "openConfigSha256": None, "socketIdentity": None}
    docker_observe("start", caddy_id)
    if public is not None:
        verify_started_proxy_closed(store, candidate, plan, tls, caddy_id, prior["networkId"],
            prior["trustedProxyAddress"], prior["caddyConfigSha256"], prior["proxyConfigSha256"])
    require(proxy_address(plan, caddy_id, prior["networkId"]) == prior["trustedProxyAddress"],
            "Private proxy peer changed; rollout remains held.")
    if retained:
        docker_observe("start", app_id)
    else:
        app_id = start_application(store, pending, candidate, spec, plan, names, roots, prior["networkId"],
                                   prior["trustedProxyAddress"], "remote-serve", prefix="rollbackApp")
    result = {**prior, "appContainerId": app_id}
    private_health(candidate, plan, tls)
    observe_pair(candidate, spec, plan, names, paths, roots, tls, result,
                 mode="remote-serve", app_running=True, proxy_running=True)
    if pending["fromPhase"] == "stopped":
        docker_observe("stop", caddy_id)
        docker_observe("stop", app_id)
        observe_pair(candidate, spec, plan, names, paths, roots, tls, result,
                     mode="remote-serve", app_running=False, proxy_running=False)
    complete_runtime(store, candidate, pending, roots, paths, result, names, public_update=public,
                     rolled_back=True)
    return True


def protected_rollout_host(store, candidate, spec, evidence, *, apply=False):
    global active_scope_link
    with rollout_window_directory(evidence["backupWindow"]) as (fd, name):
        subject, context = rollout_prepare_host(store, candidate, spec, evidence, fd, name, verify_successor=apply)
        expected = public_module.digest(subject)
        if not apply:
            return {**subject, "expectedState": expected}
        require(expected == evidence["expectedState"], "Reviewed rollout subject changed; prepare again.")
        intent = subject["rolloutIntent"]
        (successor, successor_spec, capability, observed, plan, names, paths, roots, tls, prior) = context
        app_id, caddy_id = prior["appContainerId"], prior["caddyContainerId"]
        public = observed.get("publicIngress")
        owner = (candidate["runtimeUid"], candidate["runtimeGid"])
        database = Path(paths[names["data"]]) / "project.sqlite"
        result = {key: value for key, value in prior.items()
                  if key not in ("backupId", "backupInventorySha256", "productionRecoveryReviewSha256")}
        steps = {}
        effects = {}
        columns = material = None
        resuming = observed["phase"] == "HOLD"
        if resuming:
            pending = observed["pending"]
            steps = {step["name"]: step["sha256"] for step in pending["rolloutSteps"]}
            effects = pending.get("effects", {})
            require("rollbackAppContainerId" not in effects,
                    "An interrupted predecessor restore requires separate recovery.")
        else:
            for prefix, cid in (("app", app_id), ("caddy", caddy_id)):
                verified_effect_container(candidate, cid, prior[prefix + "ConfigSha256"])
            pending = begin_runtime(store, "rollout", rollout_intent=intent)
        op_id = pending["operationId"]
        record_policy = (capability["migration"].get("recordPolicy")
                         if subject["operation"] == "migrate-schema" else None)
        try:
            if resuming:
                if public is not None:
                    active_scope_link = scope_module.link_value(public_plan.scope, store.root.name, pending, public)
                    public = close_public_after_stop(store, caddy_id)
                orphan = unrecorded_rollout_app(candidate, spec, pending, prior["networkId"])
                if orphan is not None:
                    docker_observe("container", "rm", orphan["Id"])
                require("closed" in steps, "Initial stopped custody was not proven; use separate recovery.")
                material = steps["closed"]
                # A privately admitted successor may have written its own startup records.
                admitted_before = "private-health" in steps
                if intent["backupRequired"]:
                    backup, snapshot = held_rollout_backup(candidate, paths, names, effects, steps, prior,
                                                           subject["sourceSchema"])
                    columns, source_records = rollout_record_inventory(snapshot, owner)
                    if not admitted_before and not (intent["version"] == 2 and "migration-intent" in steps):
                        require(rollout_record_inventory(database, owner, columns)[1] == source_records,
                                "Retained backup records differ from the held working store.")
                    result.update(backup)
                else:
                    columns, _ = rollout_material(paths, names, candidate)
                if subject["operation"] == "migrate-schema":
                    if intent["version"] == 2:
                        if "rehearsal-verified" not in steps:
                            steps["rehearsal-verified"] = rollout_rehearsal(
                                store, candidate, successor, pending, capability, snapshot, backup,
                                material, subject["sourceSchema"], subject["targetSchema"])
                        else:
                            rollout_dispose_rehearsal(store, successor, pending)
                    if "migration-intent" in steps:
                        require("jobMigrateContainerId" in effects
                                and observe_stopped_rollout_schema(database, owner) == subject["targetSchema"],
                                "An interrupted migration did not prove the exact committed schema; never rerun it.")
                    else:
                        rollout_offline_job(store, successor, pending, capability, names, paths,
                                            predecessor_app=app_id, material=material)
            else:
                admitted_before = False
                if observed["phase"] == "serving":
                    docker_observe("stop", caddy_id)
                if public is not None:
                    public = close_public_after_stop(store, caddy_id)
                if observed["phase"] == "serving":
                    docker_observe("stop", app_id)
                observe_pair(candidate, spec, plan, names, paths, roots, tls, prior, mode="remote-serve",
                             app_running=False, proxy_running=False)
                require(observe_stopped_rollout_schema(database, owner) == subject["sourceSchema"],
                        "Stopped source schema differs from the reviewed plan; rollout remains held.")
                source = auth_observation(candidate, spec, roots, names, "enrolled", maintenance=True)
                require(source["IdentitySha256"] == prior["scopeIdentitySha256"],
                        "Source enrollment differs from the committed Auth evidence.")
                columns, material = rollout_material(paths, names, candidate)
                store.record_rollout_step(op_id, "closed", material)
                if intent["backupRequired"]:
                    backup = rollout_verify_backup(store, pending, candidate, spec, roots, names, source)
                    snapshot = rollout_backup_path(candidate, paths, names, backup, source["IdentitySha256"])
                    require(observe_stopped_rollout_schema(snapshot, owner) == subject["sourceSchema"]
                            and rollout_record_inventory(snapshot, owner, columns)[1] ==
                                rollout_record_inventory(database, owner, columns)[1],
                            "Canonical pre-rollout backup does not contain the exact stopped schema and records.")
                    store.record_effects(op_id, {"rolloutBackupId": backup["backupId"],
                                                 "rolloutBackupInventorySha256": backup["backupInventorySha256"]})
                    store.record_rollout_step(op_id, "backup-verified", public_module.digest(backup))
                    result.update(backup)
                if subject["operation"] == "migrate-schema":
                    if intent["version"] == 2:
                        steps["rehearsal-verified"] = rollout_rehearsal(
                            store, candidate, successor, pending, capability, snapshot, backup,
                            material, subject["sourceSchema"], subject["targetSchema"])
                    rollout_offline_job(store, successor, pending, capability, names, paths,
                                        predecessor_app=app_id, material=material)
            require(observe_stopped_rollout_schema(database, owner) == subject["targetSchema"]
                    and (admitted_before or rollout_material(
                        paths, names, successor, columns, policy=record_policy,
                        phase="after" if record_policy is not None else None)[1] == material),
                    "Rollout changed protected SQLite records, keys, or control material.")
            if intent["version"] == 2 and not admitted_before:
                require(rollout_verification_digest(snapshot, database, candidate, intent, backup, material,
                        subject["sourceSchema"], subject["targetSchema"], record_policy)
                        == steps["rehearsal-verified"],
                        "Live migration differs from its independently verified rehearsal.")
            return admit_rollout_successor(
                store, pending, candidate, successor, successor_spec, plan, names, paths, roots, tls, prior,
                fd, name, result, public, release=intent["successor"], review=intent["recoveryReviewSha256"],
                window_before=intent["windowSha256"], window_after=intent["successorWindowSha256"])
        except (RuntimeError, DeploymentKitError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
            held = store.inspect()
            if held["pending"] is None or held["pending"]["operationId"] != op_id:
                raise
            stop_held_runtime(store, candidate, spec, held, operation_id=op_id)
            try:
                if intent["version"] == 2:
                    rollout_dispose_rehearsal(store, successor, pending)
                restored = columns is not None and restore_rollout_predecessor(
                    store, candidate, spec, subject, context, columns, material, fd, name)
            except (RuntimeError, DeploymentKitError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
                held = store.inspect()
                if held["pending"] is not None:
                    stop_held_runtime(store, candidate, spec, held, operation_id=op_id)
                raise
            if restored:
                raise RuntimeError("Rollout failed before successor admission; the proven-compatible "
                                   "predecessor was restored with public traffic closed.")
            raise


def admit_rollout_successor(store, pending, candidate, successor, successor_spec, plan, names, paths, roots,
                            tls, prior, fd, name, result, public, *, release, review, window_before,
                            window_after, proven_commit=False):
    # The caller holds the lifecycle lock and has proven the stopped store.
    op_id = pending["operationId"]
    current = store.inspect()["pending"]
    steps = {step["name"] for step in current["rolloutSteps"]}
    effects = current.get("effects", {})
    app_id, caddy_id = prior["appContainerId"], prior["caddyContainerId"]
    close_completed_jobs(store, pending, successor, proven_commit=proven_commit)
    admitted = auth_observation(successor, successor_spec, roots, names, "enrolled")
    require(admitted["IdentitySha256"] == prior["scopeIdentitySha256"],
            "Successor Auth observation changed the enrolled store identity.")
    if "schema-verified" not in steps:
        store.record_rollout_step(op_id, "schema-verified", current["rolloutIntent"]["targetSchemaSha256"])
    result.update(authPhase=admitted["phase"], accounts=str(admitted["accounts"]),
                  keyCount=str(admitted["keyCount"]), earliestExpiry=admitted["earliestExpiry"])
    if review is not None:
        result["productionRecoveryReviewSha256"] = review
    replacement = effects.get("appContainerId")
    if app_id in docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines():
        require(not verified_effect_container(candidate, app_id, prior["appConfigSha256"])["State"]["Running"],
                "Predecessor must remain stopped during replacement.")
        docker_observe("container", "rm", app_id)
    assert_no_volume_writers(paths, allowed=() if replacement is None else (replacement,))
    docker_observe("start", caddy_id)
    if public is not None:
        verify_started_proxy_closed(store, successor, plan, tls, caddy_id,
            prior["networkId"], prior["trustedProxyAddress"], prior["caddyConfigSha256"],
            prior["proxyConfigSha256"])
    require(proxy_address(plan, caddy_id, prior["networkId"]) == prior["trustedProxyAddress"],
            "Private proxy peer changed; rollout remains held.")
    if replacement is not None:
        require(not verified_effect_container(successor, replacement, effects["appConfigSha256"])["State"]["Running"],
                "The retained successor must be stopped before reconciliation.")
        docker_observe("start", replacement)
        result["appContainerId"] = replacement
    else:
        result["appContainerId"] = start_application(
            store, pending, successor, successor_spec, plan, names, roots,
            prior["networkId"], prior["trustedProxyAddress"], "remote-serve")
    private_health(successor, plan, tls)
    observe_pair(successor, successor_spec, plan, names, paths, roots, tls, result,
                 mode="remote-serve", app_running=True, proxy_running=True)
    if "private-health" not in steps:
        store.record_rollout_step(op_id, "private-health", public_module.digest(result["appContainerId"]))
    if fd is not None:
        scope = {"storeId": candidate["storeId"], "targetHostIdSha256": candidate["targetHostIdSha256"]}
        _, _, window = observe_rollout_window(fd, name, scope, (0, 0))
        if window != window_after:
            require("window-verified" not in steps, "Verified successor backup-window plan drifted.")
            window = refresh_rollout_window(fd, name, scope, (0, 0), window_before, release, review)
        if "window-verified" not in steps:
            store.record_rollout_step(op_id, "window-verified", window)
    return complete_runtime(store, successor, pending, roots, paths, result, names, public_update=public)


def held_rollout_backup(candidate, paths, names, effects, steps, prior, source):
    require("backup-verified" in steps and "rolloutBackupId" in effects
            and "rolloutBackupInventorySha256" in effects,
            "A canonical backup could not be reconstructed from the held rollout.")
    backup = {"backupId": effects["rolloutBackupId"],
              "backupInventorySha256": effects["rolloutBackupInventorySha256"]}
    require(public_module.digest(backup) == steps["backup-verified"],
            "Retained backup identity differs from the rollout journal.")
    snapshot = rollout_backup_path(candidate, paths, names, backup, prior["scopeIdentitySha256"])
    require(observe_stopped_rollout_schema(snapshot, (candidate["runtimeUid"], candidate["runtimeGid"])) == source,
            "Retained backup does not have the reviewed source schema.")
    return backup, snapshot


def rollout_recovery_subject(store, candidate, spec, evidence, fd, name, *, verify_successor):
    # Read-only. Everything a recovery apply relies on is re-proven here.
    observed = store.inspect()
    pending = observed.get("pending")
    require(observed["holdReasons"] == ["pending-operation"] and pending["action"] == "rollout"
            and pending["operationId"] == request["operationId"],
            "Recovery requires the exact held rollout operation.")
    intent, effects = pending["rolloutIntent"], pending.get("effects", {})
    steps = {step["name"]: step["sha256"] for step in pending["rolloutSteps"]}
    recovery = pending.get("rolloutRecovery")
    admitted = "private-health" in steps
    require("migration-intent" in steps and "jobMigrateContainerId" in effects,
            "Only a held rollout with a launched live migration needs recovery; resume it with rollout.")
    require(not admitted or recovery is not None,
            "This successor was already privately admitted; resume it with rollout.")
    public = observed.get("publicIngress")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, observed)
    if public is not None:
        verify_held_locks()
        link = scope_module.link_value(public_plan.scope, store.root.name, pending, public)
        scope_module.verify_link(public_plan.scope, public_route_root(), link, owner_root=store.owner_root)
    held = held_runtime(store, candidate, spec, observed)
    require(not any(item["running"] for item in held["containers"]),
            "Stop-only reconciliation must prove all rollout writers are closed before recovery.")
    require(effects["jobMigrateContainerId"] in
            docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()
            or effects.get("jobMigrateClosed") == "yes",
            "The original migration job identity is missing.")

    original = rollout_schema_capability(inspect_one("image", intent["imageReference"]), intent["imageReference"],
                                         intent["successor"]["imageConfigIdSha256"])
    require(public_module.digest(original) == intent["capabilitySha256"] and original["migration"] is not None,
            "The original migration image differs from the reviewed capability.")
    source, target = original["migration"]["source"], original["target"]
    require(public_module.digest(source) == intent["sourceSchemaSha256"]
            and public_module.digest(target) == intent["targetSchemaSha256"],
            "The original migration schemas differ from the held rollout.")
    backup, snapshot = held_rollout_backup(candidate, paths, names, effects, steps, prior, source)

    declared = evidence["recordPolicy"]
    if intent["version"] == 1 and original["version"] == 1:
        if declared is not None:
            state_module.validate_rollout_record_policy(declared)
        policy = declared
    else:
        require(declared is None, "The migration image already fixes its record policy; do not supply another.")
        policy = original["migration"].get("recordPolicy")

    successor = evidence["successor"]
    capability = successor["schemaCapability"]
    state_module.validate_rollout_schema(capability)
    require(capability["target"] == target, "A recovery successor must preserve the committed schema exactly.")
    release = {key: candidate[key] for key in ("specSha256", "imageConfigIdSha256")}
    successor_spec = {**spec, "imageReference": successor["imageReference"]}
    successor_release = {"specSha256": public_module.digest(successor_spec),
                         "imageConfigIdSha256": successor["imageConfigIdSha256"]}
    successor_candidate = {**candidate, **successor_release}
    require(all(release[key] != successor_release[key] for key in release),
            "A recovery successor must differ from the predecessor.")
    review = None
    if request["production"]:
        review = state_module.validate_production_recovery_review(
            successor["productionRecoveryReview"], successor_candidate, successor_spec)
    if verify_successor:
        image = inspect_one("image", successor["imageReference"])
        require(rollout_schema_capability(image, successor["imageReference"],
                                          successor["imageConfigIdSha256"]) == capability,
                "Recovery successor image capability differs from the reviewed workstation image.")
        runtime_plan(successor_candidate, successor_spec)

    owner = (candidate["runtimeUid"], candidate["runtimeGid"])
    database = Path(paths[names["data"]]) / "project.sqlite"
    committed_schema = observe_stopped_rollout_schema(database, owner)
    require(committed_schema == target,
            "The working store is not at the committed target schema; recovery cannot proceed.")
    columns, _ = rollout_record_inventory(snapshot, owner)
    if admitted:
        verification = recovery["verificationSha256"]
    else:
        require(rollout_material(paths, names, candidate, columns, policy=policy,
                                 phase="after" if policy is not None else None)[1] == steps["closed"],
                "Live records, keys or control material differ from the pre-migration state beyond the "
                "reviewed record policy.")
        verification = rollout_verification_digest(snapshot, database, candidate, intent, backup, steps["closed"],
                                                   source, target, policy)
        require(intent["version"] != 2 or verification == steps.get("rehearsal-verified"),
                "Live migration differs from its independently verified rehearsal.")

    scope = {"storeId": candidate["storeId"], "targetHostIdSha256": candidate["targetHostIdSha256"]}
    window_path = None if fd is None else public_module.digest(evidence["backupWindow"])
    require(window_path == intent["windowPathSha256"], "Recovery must use the rollout's original backup-window plan.")
    if admitted:
        window_before, window_after = recovery["windowSha256"], recovery["successorWindowSha256"]
        require(fd is None or observe_rollout_window(fd, name, scope, (0, 0))[2] in (window_before, window_after),
                "The backup window drifted from the admitted recovery.")
    else:
        window_before, window_after = rollout_window_subject(
            fd, name, scope, release, prior.get("productionRecoveryReviewSha256"), successor_release, review)
    identity = {
        "imageReference": successor["imageReference"], "successor": successor_release,
        "capabilitySha256": public_module.digest(capability),
        "recordPolicySha256": None if policy is None else public_module.digest(policy),
        "recoveryReviewSha256": review, "windowSha256": window_before, "successorWindowSha256": window_after,
        "custodySha256": rollout_custody(paths, names, candidate),
    }
    # A successor may write records after admission, but never keys, fences or control files.
    require(not admitted or identity["custodySha256"] == recovery["custodySha256"],
            "Keys, fences or control files changed after private admission.")
    proven = recovery is not None and "verificationSha256" in recovery
    reuse = proven and all(recovery[key] == value for key, value in identity.items())
    require(reuse or not admitted, "Only the privately admitted recovery successor may continue.")
    require(not reuse or recovery["verificationSha256"] == verification,
            "The committed store differs from the recorded recovery proof.")
    subject = {
        "operation": "recover-committed-migration", "scopeSha256": observed["scopeSha256"],
        "heldOperationId": pending["operationId"], "rolloutIntent": intent,
        "completedSteps": [step["name"] for step in pending["rolloutSteps"]], "backup": backup,
        "backupWindow": evidence["backupWindow"], "sourceSchema": source, "targetSchema": target,
        "recordPolicy": policy, "recovery": identity, "priorRecovery": recovery,
        "liveMaterialSha256": rollout_material(paths, names, candidate)[1],
        "originalMigrationReplayRequired": intent["version"] == 1 and not reuse,
    }
    context = (successor_candidate, successor_spec, original, observed, plan, names, paths, roots, tls, prior,
               snapshot, backup, verification, reuse)
    return subject, context


def rollout_recovery_host(store, candidate, spec, evidence, *, apply=False):
    global active_scope_link
    with rollout_window_directory(evidence["backupWindow"]) as (fd, name):
        subject, context = rollout_recovery_subject(store, candidate, spec, evidence, fd, name,
                                                    verify_successor=apply)
        expected = public_module.digest(subject)
        if not apply:
            return {**subject, "expectedState": expected}
        require(expected == evidence["expectedState"], "Reviewed recovery subject changed; prepare again.")
        (successor, successor_spec, original, observed, plan, names, paths, roots, tls, prior,
         snapshot, backup, verification, reuse) = context
        intent, identity = subject["rolloutIntent"], subject["recovery"]
        pending = observed["pending"]
        op_id = pending["operationId"]
        effects = pending.get("effects", {})
        material = next(step["sha256"] for step in pending["rolloutSteps"] if step["name"] == "closed")
        original_successor = {**candidate, **intent["successor"]}
        result = {key: value for key, value in prior.items()
                  if key not in ("backupId", "backupInventorySha256", "productionRecoveryReviewSha256")}
        result.update(backup)
        public = observed.get("publicIngress")
        try:
            if public is not None:
                active_scope_link = scope_module.link_value(public_plan.scope, store.root.name, pending, public)
                public = close_public_after_stop(store, prior["caddyContainerId"])
            rollout_dispose_rehearsal(store, original_successor, pending)
            orphan = unrecorded_rollout_app(candidate, spec, pending, prior["networkId"])
            if orphan is not None:
                docker_observe("container", "rm", orphan["Id"])
            if not reuse:
                replaced_app = effects.get("appContainerId")
                if replaced_app in docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines():
                    require(not verified_effect_container(candidate, replaced_app,
                                                          effects["appConfigSha256"])["State"]["Running"],
                            "The replaced successor must be stopped before recovery.")
                    docker_observe("container", "rm", replaced_app)
                store.begin_rollout_recovery(op_id, identity)
                if intent["version"] == 1:
                    require(rollout_rehearsal(store, candidate, original_successor, pending, original, snapshot,
                                              backup, material, subject["sourceSchema"], subject["targetSchema"],
                                              policy=subject["recordPolicy"]) == verification,
                            "The committed live store differs from the isolated replay of the original migration.")
                store.record_rollout_recovery_verified(op_id, verification)
                rollout_dispose_rehearsal(store, original_successor, pending)
            return admit_rollout_successor(
                store, pending, candidate, successor, successor_spec, plan, names, paths, roots, tls, prior,
                fd, name, result, public, release=identity["successor"],
                review=identity["recoveryReviewSha256"], window_before=identity["windowSha256"],
                window_after=identity["successorWindowSha256"], proven_commit=True)
        except (RuntimeError, DeploymentKitError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
            # A committed migration never restores the predecessor or the backup.
            held = store.inspect()
            if held["pending"] is None or held["pending"]["operationId"] != op_id:
                raise
            stop_held_runtime(store, candidate, spec, held, operation_id=op_id)
            rollout_dispose_rehearsal(store, original_successor, pending)
            raise


def isolated_source_snapshot(store, candidate, spec, *, pending=None):
    verify_host_identity(candidate)
    state = store.inspect()
    phase = state["committedPhase"]
    require(not request["production"] and public_plan is None
            and phase in ("stopped", "enrolled-stopped")
            and state["holdReasons"] == ([] if pending is None else ["pending-operation"])
            and (state["pending"] is None if pending is None else
                 state["pending"]["action"] == pending["action"]
                 and pending["action"] in ("isolated-recovery-proof", "recovery-source-review")
                 and state["pending"]["operationId"] == pending["operationId"]),
            "Exact stopped private non-Production source recovery custody required.")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state)
    require(prior.get("authPhase") == "enrolled" and int(prior.get("accounts","0")) >= 1
            and re.fullmatch(r"[0-9a-f]{32}", prior.get("backupId",""))
            and re.fullmatch(r"[0-9a-f]{64}", prior.get("backupInventorySha256","")),
            "Complete reviewed stopped backup required before isolated recovery.")
    for prefix in ("app", "caddy"):
        verified_effect_container(candidate, prior[prefix+"ContainerId"], prior[prefix+"ConfigSha256"])
    reader = None
    if pending is not None and pending["action"] == "isolated-recovery-proof":
        job = state["pending"]["recoveryJobs"].get("app")
        if job is not None and not job["closed"] and job["containerId"] in docker_observe(
                "container","ls","--all","--quiet","--no-trunc").splitlines():
            info = verified_effect_container(candidate,job["containerId"],job["configSha256"])
            require_labels(info,{**runtime_labels(candidate,"isolated-app"),
                "com.project-forge.remote-auth.recovery":pending["operationId"]})
            reader=(job["containerId"],names["secret"],paths[names["secret"]])
    observe_pair(candidate, spec, plan, names, paths, roots, tls, prior,
        mode="remote-capture" if phase == "enrolled-stopped" else "remote-serve",
        app_running=False, proxy_running=False, readonly_recovery_secret=reader)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        require(probe.connect_ex(("127.0.0.1", plan["loopbackPort"])) != 0,
                "Source private proxy has not closed.")
    material = isolated_source_material(paths,names,prior["backupId"],candidate)
    custody = public_module.digest({
        "phase":phase,"scopeSha256":state["scopeSha256"],"sequence":state["sequence"],
        "specSha256":candidate["specSha256"],"resourceIdentity":state["resourceIdentity"],
        "lastResult":state["lastResult"],"roots":roots})
    if pending is not None and pending["action"] == "isolated-recovery-proof":
        intent = pending["recoveryIntent"]
        require(intent["sourceCustodySha256"] == custody and intent["sourceMaterialSha256"] == material,
                "Original stopped source or backup changed during isolated recovery.")
    return {"plan":plan,"names":names,"paths":paths,"roots":roots,"tls":tls,"prior":prior,
            "material":material,"custody":custody}


def isolated_job_output(output):
    require(isinstance(output,str) and 0 < len(output) <= 16384,
            "Isolated recovery response is outside supported bounds.")
    value = json.loads(output.splitlines()[-1])
    require(isinstance(value,dict) and value.get("authorizedToServe") is False,
            "Isolated recovery response cannot grant serving.")
    return value


def isolated_source_review(store, candidate, spec, snapshot):
    names, roots, prior = (snapshot[key] for key in ("names","roots","prior"))
    env = prepare_environment(candidate,spec,roots)
    env["ProjectForge__Authentication__Remote__MaintenanceBackupRoot"] = "/backup"
    data = {"backupId":prior["backupId"],"backupInventorySha256":prior["backupInventorySha256"]}
    mounts = runtime_mounts(names) + ["--mount", f"type=volume,source={names['backup']},target=/backup,readonly,volume-nocopy"]
    # Even a read-only *logical* review holds a writable SQLite/runtime
    # lease. Establish durable intent before create; attribute the exact CID
    # and fingerprint before start. A lost create cannot become a writer.
    pending = store.begin("recovery-source-review")
    output = retained_job(store, pending, candidate, "jobSourceReview",
        ["-i","--pull","never","--network","none",
         "--user",f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}',
         "--cap-drop","ALL","--security-opt","no-new-privileges","--read-only","--tmpfs","/tmp:rw,nosuid,nodev",
         *env_args(env),*mounts,"sha256:"+candidate["imageConfigIdSha256"],"remote-recovery-source-review"],
        input_text=json.dumps(data),timeout=60)
    reviewed = isolated_job_output(output)
    require(set(reviewed) == {"backupId","backupInventorySha256","schemaSha256","sourceScopeSha256","authorizedToServe"}
            and all(reviewed[k] == v for k,v in data.items())
            and reviewed["sourceScopeSha256"] == prior["scopeIdentitySha256"]
            and re.fullmatch(r"[0-9a-f]{64}",reviewed["schemaSha256"]),
            "Exact Auth-owned source backup review differs from stopped custody.")
    close_completed_jobs(store, pending, candidate)
    # The exact job was observed exited and removed. Re-observe original
    # pair, storage attachments, roots, backup and all source bytes while
    # still held; never clear this pending intent from a recovery request.
    require(isolated_source_snapshot(store, candidate, spec, pending=pending) == snapshot,
            "Source changed during retained recovery review; preserve HOLD.")
    store.finish_source_review(pending["operationId"])
    return reviewed


def isolated_recovery_plan(store, candidate, spec, selection):
    before = isolated_source_snapshot(store,candidate,spec)
    reviewed = isolated_source_review(store,candidate,spec,before)
    after = isolated_source_snapshot(store,candidate,spec)
    require(before == after, "Source changed during read-only recovery review.")
    destination = urlsplit(selection["destinationOrigin"])
    require(destination.hostname == urlsplit(candidate["publicOrigin"]).hostname
            and destination.port is not None and 1024 <= destination.port <= 65535
            and destination.port != before["plan"]["loopbackPort"],
            "Isolated proof requires distinct loopback port and existing reviewed TLS hostname.")
    intent = {**selection, **{k:v for k,v in reviewed.items() if k != "authorizedToServe"},
        "schemaVersion":1,"sourceCustodySha256":before["custody"],"sourceMaterialSha256":before["material"],
        "imageConfigIdSha256":candidate["imageConfigIdSha256"],"sourceSpecSha256":candidate["specSha256"]}
    state_module.validate_isolated_recovery_intent(intent,scope=store.scope,release=store.release)
    return intent


def isolated_placement(store, candidate, pending, *, create=False):
    # Independent owner/epoch directories are never inside source or
    # copied data/control roots. No existing destination is ever adopted.
    base = store.remote_auth_root / "isolated-recovery"
    owner = base / candidate["storeId"]
    root = owner / pending["operationId"]
    intent = pending["recoveryIntent"]
    if create:
        for path in (base,owner):
            store._ensure_directory(path,create=True)
        root.mkdir(mode=0o700)
        sync_directory(owner)
        for kind, uid, gid, mode in (
                ("data",candidate["runtimeUid"],candidate["runtimeGid"],0o700),
                ("control",candidate["runtimeUid"],candidate["runtimeGid"],0o700),
                ("owner",intent["authorityUid"],intent["authorityGid"],0o755),
                ("epoch",intent["authorityUid"],intent["authorityGid"],0o755),
                ("proxy",store.owner_uid,store.owner_gid,0o700)):
            path = root / kind
            path.mkdir(mode=0o700)
            os.chown(path,uid,gid)
            os.chmod(path,mode)
            sync_directory(path)
        lock = root / "owner/auth-recovery.lock"
        fd = os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        try:
            os.fchown(fd,intent["authorityUid"],intent["authorityGid"])
            os.fchmod(fd,0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        sync_directory(lock.parent)
        sync_directory(root)
    for path in (base,owner,root):
        store._stat_directory(path,exact_mode=0o700)
    require(set(os.listdir(root)) == {"data","control","owner","epoch","proxy"},
            "Isolated recovery root inventory differs.")
    facts = {}
    for kind, uid, gid, mode in (
            ("data",candidate["runtimeUid"],candidate["runtimeGid"],0o700),
            ("control",candidate["runtimeUid"],candidate["runtimeGid"],0o700),
            ("owner",intent["authorityUid"],intent["authorityGid"],0o755),
            ("epoch",intent["authorityUid"],intent["authorityGid"],0o755),
            ("proxy",store.owner_uid,store.owner_gid,0o700)):
        path = root / kind
        info = path.lstat()
        require(os.path.realpath(path)==str(path) and stat.S_ISDIR(info.st_mode)
                and (info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode))==(uid,gid,mode),
                "Isolated recovery root ownership or identity changed.")
        facts[kind] = [info.st_dev,info.st_ino,uid,gid,mode]
    lock = root / "owner/auth-recovery.lock"
    info = lock.lstat()
    require(os.path.realpath(lock)==str(lock) and stat.S_ISREG(info.st_mode) and info.st_nlink==1
            and (info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode)) ==
                (intent["authorityUid"],intent["authorityGid"],0o644) and info.st_size==0,
            "Independent recovery authority lock changed.")
    root_info = root.lstat()
    facts["root"]=[root_info.st_dev,root_info.st_ino,root_info.st_uid,root_info.st_gid,stat.S_IMODE(root_info.st_mode)]
    facts["lock"]=[info.st_dev,info.st_ino,info.st_uid,info.st_gid,0o644]
    require(len({tuple(item[:2]) for item in facts.values()})==len(facts),
            "Isolated recovery placement contains aliases.")
    placement = public_module.digest(facts)
    steps = store.inspect()["pending"]["recoverySteps"]
    if create:
        require(not steps and all(not list((root/k).iterdir()) for k in ("data","control","epoch","proxy"))
                and set(os.listdir(root/"owner"))=={"auth-recovery.lock"},
                "Fresh isolated recovery placement is not empty.")
        store.record_isolated_recovery_step(pending["operationId"],"freshRoots",placement)
    else:
        require(steps and steps[0]=={"name":"freshRoots","sha256":placement},
                "Exact recorded isolated recovery placement changed.")
    return root,facts


def isolated_context(store,candidate,spec,pending,snapshot):
    root,facts = isolated_placement(store,candidate,pending)
    for path in snapshot["paths"].values():
        source = os.stat(path)
        require(all((source.st_dev,source.st_ino)!=tuple(fact[:2]) for fact in facts.values())
                and not (str(root).startswith(path.rstrip("/")+"/") or path.startswith(str(root)+"/")),
                "Isolated placement overlaps source/backup storage.")
    intent = pending["recoveryIntent"]
    prefix = "ProjectForge__Authentication__"
    source = prepare_environment(candidate,spec,snapshot["roots"])
    source_fields = ("ScopeVersion","OwnerRepo","AppSlug","Environment","StoreId","PolicyInventorySha256",
        "TargetHostIdSha256","DaemonIdSha256","DataRootIdentitySha256","ControlRootIdentitySha256",
        "DataRoot","ControlRoot","PublicOrigin")
    source_scope = {key:source[prefix+"Remote__"+key] for key in source_fields}
    destination = {**candidate,"storeId":intent["destinationStoreId"],
        "environment":intent["destinationEnvironment"],"publicOrigin":intent["destinationOrigin"]}
    dest_roots = {kind:public_module.digest(facts[kind]) for kind in ("data","control")}
    env = prepare_environment(destination,spec,dest_roots)
    payload = {"schemaVersion":1,"operationId":pending["operationId"],"source":source_scope,
        "sourceClientId":spec["clientId"],"backupId":intent["backupId"],
        "backupInventorySha256":intent["backupInventorySha256"],"schemaSha256":intent["schemaSha256"],
        "imageSha256":candidate["imageConfigIdSha256"],"stoppedCustodySha256":intent["sourceCustodySha256"],
        "policyBinding":intent["policyBinding"],"policyVersion":intent["policyVersion"],
        "ownerUid":intent["authorityUid"],"lockInode":facts["lock"][1],
        "lockDeviceMajor":os.major(facts["lock"][0]),"lockDeviceMinor":os.minor(facts["lock"][0])}
    # Canonical mount list, no caller-controlled Docker args. The backup
    # volume belongs to the source but is strictly read-only here.
    owner_mounts = [(kind,str(root/kind),"/recovery-"+kind,True) for kind in ("owner","epoch")]
    offline_mounts = [(kind,str(root/kind),"/"+kind,True) for kind in ("data","control")]
    offline_mounts += [("backup",snapshot["paths"][snapshot["names"]["backup"]],"/backup",False)]
    offline_mounts += [(kind,path,target,False) for kind,path,target,_ in owner_mounts]
    return root,facts,env,payload,owner_mounts,offline_mounts


def isolated_retained_job(store,candidate,spec,pending,snapshot,role,mode,env,payload,mounts,*,owner=False):
    # Hold already durable. Record actual CID and fingerprint before
    # start, preserve ambiguous effects; never auto-remove or re-run.
    intent=pending["recoveryIntent"]
    root,facts=isolated_placement(store,candidate,pending)
    require(isolated_source_snapshot(store,candidate,spec,pending=pending)==snapshot,
            "Original stopped source changed before isolated recovery effect.")
    require(store.inspect()["pending"]["recoveryJobs"].get(role) is None,
            "A retained recovery job already exists; no replay.")
    ids=docker_observe("container","ls","--all","--quiet","--no-trunc",
        "--filter","label=com.project-forge.remote-auth.recovery="+pending["operationId"]).splitlines()
    require(not ids, "Another retained isolated recovery container exists.")
    uid,gid=(intent["authorityUid"],intent["authorityGid"]) if owner else (candidate["runtimeUid"],candidate["runtimeGid"])
    flags=[]
    for kind,path,target,rw in mounts:
        value=(f"type=volume,source={snapshot['names']['backup']},target={target},volume-nocopy"
               if kind=="backup" else f"type=bind,source={path},target={target}")
        flags+=["--mount",value+("" if rw else ",readonly")]
    labels={**runtime_labels(candidate,"isolated-"+role),
            "com.project-forge.remote-auth.recovery":pending["operationId"]}
    name="pf-recovery-"+pending["operationId"]+"-"+role
    cid=docker_observe("create","--name",name,"--pull","never","--restart","no","-i","--network","none",
        "--user",f"{uid}:{gid}","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
        "--tmpfs","/tmp:rw,nosuid,nodev",*label_args(labels),*env_args(env),*flags,
        "sha256:"+candidate["imageConfigIdSha256"],mode)
    require(re.fullmatch(r"[0-9a-f]{64}",cid), "Exact recovery job identity unavailable.")
    info=inspect_one("container",cid)
    require_labels(info,labels)
    require(info["Id"]==cid and info["Name"]=="/"+name and info["Image"]=="sha256:"+candidate["imageConfigIdSha256"]
            and info["Config"]["User"]==f"{uid}:{gid}" and info["Config"]["Cmd"]==[mode]
            and not info["State"]["Running"] and info["HostConfig"]["NetworkMode"]=="none"
            and info["HostConfig"]["ReadonlyRootfs"] and not info["HostConfig"]["AutoRemove"]
            and not info["HostConfig"]["Privileged"] and not info["HostConfig"]["PortBindings"]
            and info["HostConfig"]["RestartPolicy"]["Name"]=="no"
            and capability_names(info["HostConfig"].get("CapDrop"))=={"ALL"} and not info["HostConfig"].get("CapAdd"),
            "Exact isolated one-shot runtime configuration changed.")
    actual={m["Destination"]:(m["Source"],m["RW"],m["Type"]) for m in info["Mounts"] if m["Type"]!="tmpfs"}
    expected={target:(path,rw,"volume" if kind=="backup" else "bind") for kind,path,target,rw in mounts}
    require(actual==expected and len(actual)==len(mounts),"Isolated recovery job mounts differ.")
    fingerprint=effect_fingerprint(info)
    store.record_isolated_recovery_job(pending["operationId"],role,cid,fingerprint)
    output=docker_observe("start","--attach","--interactive",cid,input_text=json.dumps(payload),timeout=60)
    info=verified_effect_container(candidate,cid,fingerprint)
    require(not info["State"]["Running"] and info["State"]["Status"]=="exited" and info["State"]["ExitCode"]==0
            and not info["State"]["OOMKilled"] and not info["State"]["Error"],
            "Isolated recovery job did not complete cleanly.")
    result=isolated_job_output(output)
    require(result.get("operationId")==pending["operationId"],"Recovery job returned another operation.")
    docker_observe("container","rm",cid)
    require(cid not in docker_observe("container","ls","--all","--quiet","--no-trunc").splitlines(),
            "Exact recovery job closure not observed.")
    store.record_isolated_recovery_job_closed(pending["operationId"],role,cid,fingerprint)
    isolated_placement(store,candidate,pending)
    isolated_source_snapshot(store,candidate,spec,pending=pending)
    return result


def isolated_recovery_prepare(store,candidate,spec,evidence):
    intent=evidence["recoveryIntent"]
    require(evidence["restoreAuthorization"]=="[ISOLATED AUTH RECOVERY WRITE] context="+public_module.digest(intent),
            "Exact reviewed isolated recovery authorization required.")
    selection={key:intent[key] for key in ("destinationStoreId","destinationEnvironment","destinationOrigin",
        "authorityUid","authorityGid","policyBinding","policyVersion")}
    require(isolated_recovery_plan(store,candidate,spec,selection)==intent,
            "Reviewed isolated recovery plan differs from current source custody.")
    pending=store.begin("isolated-recovery-proof",recovery_intent=intent)
    isolated_placement(store,candidate,pending,create=True)
    snapshot=isolated_source_snapshot(store,candidate,spec,pending=pending)
    _,_,env,payload,owners,offline=isolated_context(store,candidate,spec,pending,snapshot)
    def run(role,mode,mounts,owner=False):
        return isolated_retained_job(store,candidate,spec,pending,snapshot,role,mode,env,payload,mounts,owner=owner)
    for step,role,mode in (("externalHeld","begin","remote-recovery-begin"),
                           ("epochAdvanced","advance","remote-recovery-advance")):
        result=run(role,mode,owners,True)
        require(result=={"operationId":pending["operationId"],"phase":"HELD","authorizedToServe":False},
                "External recovery authority did not report exact HOLD.")
        store.record_isolated_recovery_step(pending["operationId"],step,public_module.digest(result))
    result=run("reconstruct","remote-recover-held",offline)
    require(result=={"operationId":pending["operationId"],"phase":"HELD","authorizedToServe":False},
            "Exact held destination reconstruction failed.")
    reviewed=run("inspect","remote-recovery-inspect",offline)
    require(set(reviewed)=={"operationId","completionSha256","phase","authorizedToServe"}
            and reviewed["phase"]=="HELD" and re.fullmatch(r"[0-9a-f]{64}",reviewed["completionSha256"]),
            "Exact held destination observation required.")
    store.record_isolated_recovery_step(pending["operationId"],"heldDestination",reviewed["completionSha256"])
    return {**reviewed,"sourcePhase":"HOLD","authorizedToResumeSource":False}


def exact_isolated_pending(store, *, steps=None):
    state=store.inspect()
    pending=state["pending"]
    require(state["holdReasons"]==["pending-operation"] and isinstance(pending,dict)
            and pending["action"]=="isolated-recovery-proof" and pending["operationId"]==request["operationId"]
            and (steps is None or [item["name"] for item in pending["recoverySteps"]]==list(steps)),
            "Exact outstanding isolated recovery stage required; no automatic replay.")
    return state,pending


def isolated_recovery_complete(store,candidate,spec,evidence):
    _,pending=exact_isolated_pending(store,steps=state_module.RECOVERY_PROOF_STEPS[:4])
    intent=pending["recoveryIntent"]
    completion=pending["recoverySteps"][-1]["sha256"]
    require(intent==evidence["recoveryIntent"] and completion==evidence["completionSha256"]
            and evidence["restoreAuthorization"]=="[ISOLATED AUTH RECOVERY WRITE] context="+public_module.digest({
                "operationId":pending["operationId"],"intent":intent,"completionSha256":completion}),
            "Exact explicit owner review of held destination required.")
    snapshot=isolated_source_snapshot(store,candidate,spec,pending=pending)
    _,_,env,payload,owners,offline=isolated_context(store,candidate,spec,pending,snapshot)
    payload["completionSha256"]=completion
    authorized=isolated_retained_job(store,candidate,spec,pending,snapshot,"authorize",
        "remote-recovery-authorize-completion",env,payload,owners,owner=True)
    require(authorized=={"operationId":pending["operationId"],"phase":"HELD","authorizedToServe":False},
            "Exact external completion review was not observed.")
    store.record_isolated_recovery_step(pending["operationId"],"ownerReviewed",completion)
    result=isolated_retained_job(store,candidate,spec,pending,snapshot,"complete",
        "remote-recovery-complete",env,payload,offline)
    require(result=={"operationId":pending["operationId"],"completionSha256":completion,
                     "phase":"COMPLETE","authorizedToServe":False},
            "Exact reviewed destination completion mirror was not observed.")
    store.record_isolated_recovery_step(pending["operationId"],"completedMirror",completion)
    return {**result,"sourcePhase":"HOLD","authorizedToResumeSource":False}



def isolated_private_plan(candidate,spec,pending,provider):
    intent=pending["recoveryIntent"]
    token="pf-recovery-"+pending["operationId"]
    plan={**spec["runtime"],"applicationName":token+"-app","proxyName":token+"-proxy",
        "networkName":token+"-net","loopbackPort":urlsplit(intent["destinationOrigin"]).port,
        **{key:None for key in ("syntheticProviderName","syntheticProviderId","syntheticNetworkName","syntheticNetworkId")}}
    require(plan["loopbackPort"] is not None and 1024<=plan["loopbackPort"]<=65535 and
            plan["loopbackPort"]!=spec["runtime"]["loopbackPort"],
            "Exact distinct isolated loopback port required.")
    if provider is not None:
        require(candidate["environment"]=="disposable" and spec["runtime"]["syntheticProviderId"] is not None
                and provider["syntheticProviderId"]!=spec["runtime"]["syntheticProviderId"]
                and provider["syntheticNetworkId"]!=spec["runtime"]["syntheticNetworkId"],
                "Exact separate disposable synthetic provider required.")
        plan.update(provider)
    else:
        require(spec["runtime"]["syntheticProviderId"] is None,"Separate isolated fixture provider required.")
    return plan


def isolated_serving_material(store,candidate,spec,pending,snapshot):
    root,_,env,payload,_,offline=isolated_context(store,candidate,spec,pending,snapshot)
    completion=pending["recoverySteps"][3]["sha256"]
    require(pending["recoverySteps"][5]["sha256"]==completion,"Completed recovery mirror differs from review.")
    payload["completionSha256"]=completion
    env["ProjectForge__Authentication__Remote__RecoverySelection"]=json.dumps(payload,sort_keys=True,separators=(",",":"))
    env["ProjectForge__Authentication__Google__ClientSecretFile"]="/run/secrets/pf-google-client-secret"
    env["ASPNETCORE_URLS"]="http://0.0.0.0:8080"
    mounts=[(kind,path,target,rw) for kind,path,target,rw in offline if kind!="backup"]
    mounts.append(("secret",snapshot["paths"][snapshot["names"]["secret"]],"/run/secrets",False))
    return root,env,payload,mounts


def isolated_runtime_observation(store,candidate,spec,pending,snapshot,*,running=None):
    record=store.inspect()["pending"]
    runtime=record["recoveryRuntime"]
    plan=isolated_private_plan(candidate,spec,pending,runtime["syntheticProvider"])
    root,env,payload,mounts=isolated_serving_material(store,candidate,spec,pending,snapshot)
    destination={**candidate,"publicOrigin":pending["recoveryIntent"]["destinationOrigin"]}
    network_id=runtime["networkId"]
    require(private_file(root/"proxy/Caddyfile")==private_caddy_config(destination,plan)
            and digest_file(root/"proxy/Caddyfile")==runtime["proxyConfigSha256"],
            "Exact recovered private proxy configuration changed.")
    require(digest_file(Path(snapshot["paths"][snapshot["names"]["secret"]])/"pf-google-client-secret",
        uid=candidate["runtimeUid"],gid=candidate["runtimeGid"],limit=16384)==snapshot["roots"]["material"],
        "Isolated OIDC material differs from reviewed source client.")
    jobs=record["recoveryJobs"]
    info={}
    for role in ("app","proxy"):
        job=jobs[role]
        require(not job["closed"],"Isolated runtime already closed.")
        current=verified_effect_container(candidate,job["containerId"],job["configSha256"])
        require_labels(current,{**runtime_labels(candidate,"isolated-"+role),
            "com.project-forge.remote-auth.recovery":pending["operationId"]})
        require(current["Name"]=="/"+plan["applicationName" if role=="app" else "proxyName"],
                "Exact isolated runtime name changed.")
        container_state(current,running=running)
        info[role]=current
    app,proxy=info["app"],info["proxy"]
    verify_private_proxy(proxy,plan,jobs["proxy"]["containerId"])
    require(app["Image"]=="sha256:"+candidate["imageConfigIdSha256"] and
            app["Config"]["Cmd"]==["remote-recovered-serve"] and
            app["Config"]["User"]==f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}' and
            not app["HostConfig"]["PortBindings"] and not app["HostConfig"].get("CapAdd")
            and app["HostConfig"]["ReadonlyRootfs"],
            "Isolated recovered application configuration changed.")
    actual={m["Destination"]:(m["Source"],m["RW"],m["Type"]) for m in app["Mounts"] if m["Type"]!="tmpfs"}
    require(actual=={target:(path,rw,"volume" if kind=="secret" else "bind") for kind,path,target,rw in mounts}
            and len(actual)==len(mounts)
            and all(m["Type"]!="volume" or (m["Name"]==snapshot["names"]["secret"] and not m["RW"])
                    for m in app["Mounts"]),
            "Recovered runtime mounts differ or include copied source storage.")
    proxy_binds={m["Destination"]:(m["Source"],m["RW"]) for m in proxy["Mounts"] if m["Type"]=="bind"}
    require(proxy_binds=={"/etc/caddy/tls":(str(snapshot["tls"]),False),
                         "/etc/caddy/Caddyfile":(str(root/"proxy/Caddyfile"),False)}
            and all(m["Type"] in ("bind","tmpfs") for m in proxy["Mounts"]),
            "Recovered proxy mount inventory changed.")
    expected_proxy_networks={plan["networkName"]}
    if plan["syntheticProviderId"]: expected_proxy_networks.add(plan["syntheticNetworkName"])
    require(set(app["NetworkSettings"]["Networks"])=={plan["networkName"]} and
            set(proxy["NetworkSettings"]["Networks"])==expected_proxy_networks,
            "Recovered network custody changed.")
    endpoint=proxy["NetworkSettings"]["Networks"][plan["networkName"]]
    require(endpoint["NetworkID"]==network_id and
            app["NetworkSettings"]["Networks"][plan["networkName"]]["NetworkID"]==network_id,
            "Recovered private network identity changed.")
    actual_env=dict(item.split("=",1) for item in app["Config"]["Env"])
    peer=actual_env.get("ProjectForge__Authentication__TrustedProxyIp")
    require(peer is not None and (not proxy["State"]["Running"] or peer==endpoint["IPAddress"]),
            "Recovered proxy peer changed.")
    env["ProjectForge__Authentication__TrustedProxyIp"]=peer
    if plan["syntheticProviderId"]:
        env["PF_TEST_OIDC_METADATA_ADDRESS"]="http://caddy:8080/oidc/.well-known/openid-configuration"
    require(all(actual_env.get(k)==v for k,v in env.items()) and all(k in env for k in actual_env
        if k.startswith(("ProjectForge__Authentication__","PF_TEST_"))),
        "Exact recovered runtime environment changed.")
    members=[item["Id"] for item in info.values() if item["State"]["Running"]]
    observe_network(candidate,plan,network_id,active=True,expected=members)
    synthetic_provider(plan,proxy["Id"] if proxy["State"]["Running"] else None)
    assert_no_volume_writers({kind:str(root/kind) for kind in ("data","control","owner","epoch","proxy")},
                             allowed=(app["Id"],proxy["Id"]))
    isolated_source_snapshot(store,candidate,spec,pending=pending)
    return {"appContainerId":app["Id"],"proxyContainerId":proxy["Id"],"networkId":network_id,
        "appRunning":app["State"]["Running"],"proxyRunning":proxy["State"]["Running"],
        "completionSha256":payload["completionSha256"],"proxyConfigSha256":runtime["proxyConfigSha256"]}


def isolated_recovery_start(store,candidate,spec,evidence):
    _,pending=exact_isolated_pending(store,steps=state_module.RECOVERY_PROOF_STEPS[:6])
    op=pending["operationId"]
    completion=pending["recoverySteps"][5]["sha256"]
    provider=evidence["syntheticProvider"]
    require(evidence["reviewSha256"]==completion and
            evidence["restoreAuthorization"]=="[ISOLATED AUTH RECOVERY WRITE] context="+public_module.digest({
                "operationId":op,"action":"recovery-start","reviewSha256":completion,"syntheticProvider":provider})
            and "recoveryRuntime" not in pending,
            "Exact reviewed isolated serving operation required; no replay.")
    snapshot=isolated_source_snapshot(store,candidate,spec,pending=pending)
    root,env,payload,mounts=isolated_serving_material(store,candidate,spec,pending,snapshot)
    plan=isolated_private_plan(candidate,spec,pending,provider)
    destination={**candidate,"publicOrigin":pending["recoveryIntent"]["destinationOrigin"]}
    synthetic_provider(plan)
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1",plan["loopbackPort"]))
    require(plan["networkName"] not in docker_observe("network","ls","--format","{{.Name}}").splitlines()
            and not {plan["applicationName"],plan["proxyName"]}.intersection(
                docker_observe("container","ls","--all","--format","{{.Names}}").splitlines()),
            "Fresh isolated runtime resources already exist.")
    require(not list((root/"proxy").iterdir()),"Fresh isolated proxy configuration already exists.")
    # Reuse the exact existing OIDC secret volume read-only rather than
    # create another retained credential copy. Source Auth data, control
    # and backup are never mounted into the serving destination.
    version=docker_observe("version","--format","{{.Server.Version}}")
    require(re.match(r"^[0-9]+\.",version) and int(version.split(".")[0])>=28,
            "Isolated private loopback requires Docker 28 or newer.")
    network=docker_observe("network","create","--driver","bridge","--ipv6=false",
        "--opt","com.docker.network.bridge.gateway_mode_ipv4=nat",
        *label_args(runtime_labels(candidate,"network")),plan["networkName"])
    observe_network(candidate,plan,network,active=True)
    config=private_caddy_config(destination,plan)
    write_private_fresh(root/"proxy/Caddyfile",config)
    store.record_isolated_recovery_runtime(op,{"networkId":network,
        "proxyConfigSha256":hashlib.sha256(config).hexdigest(),"syntheticProvider":provider})
    def remember(role,cid):
        info=inspect_one("container",cid)
        require(re.fullmatch(r"[0-9a-f]{64}",cid) and info["Id"]==cid and not info["State"]["Running"]
                and not info["HostConfig"]["AutoRemove"] and info["HostConfig"]["RestartPolicy"]["Name"]=="no",
                "Exact retained isolated runtime creation required.")
        require_labels(info,{**runtime_labels(candidate,"isolated-"+role),
            "com.project-forge.remote-auth.recovery":op})
        store.record_isolated_recovery_job(op,role,cid,effect_fingerprint(info))
    def labels(role):
        return label_args({**runtime_labels(candidate,"isolated-"+role),
                           "com.project-forge.remote-auth.recovery":op})
    proxy_mounts=["--mount",f"type=bind,source={snapshot['tls']},target=/etc/caddy/tls,readonly",
                  "--mount",f"type=bind,source={root/'proxy/Caddyfile'},target=/etc/caddy/Caddyfile,readonly"]
    common=["--pull","never","--user","0:0","--cap-drop","ALL","--cap-add","DAC_OVERRIDE",
            "--cap-add","NET_BIND_SERVICE","--security-opt","no-new-privileges",*proxy_mounts]
    image="sha256:"+plan["proxyImageId"]
    docker_observe("run","--rm","--network","none",*common,"--entrypoint","caddy",
        image,"validate","--config","/etc/caddy/Caddyfile","--adapter","caddyfile")
    proxy=docker_observe("create","--name",plan["proxyName"],"--network",network,"--network-alias","caddy",
        "--restart","no","--publish",f'127.0.0.1:{plan["loopbackPort"]}:443',*common,*labels("proxy"),
        "--tmpfs","/data","--tmpfs","/config","--env","XDG_DATA_HOME=/data","--env","XDG_CONFIG_HOME=/config",image)
    verify_private_proxy(inspect_one("container",proxy),plan,proxy)
    remember("proxy",proxy)
    docker_observe("start",proxy)
    if provider is not None: docker_observe("network","connect",plan["syntheticNetworkId"],proxy)
    address=proxy_address(plan,proxy,network)
    env["ProjectForge__Authentication__TrustedProxyIp"]=address
    if provider is not None: env["PF_TEST_OIDC_METADATA_ADDRESS"]="http://caddy:8080/oidc/.well-known/openid-configuration"
    flags=[]
    for kind,path,target,rw in mounts:
        value=(f"type=volume,source={snapshot['names']['secret']},target={target},volume-nocopy"
               if kind=="secret" else f"type=bind,source={path},target={target}")
        flags+=["--mount",value+("" if rw else ",readonly")]
    app=docker_observe("create","--name",plan["applicationName"],"--pull","never","--network",network,
        "--network-alias",plan["applicationName"],"--restart","no",
        "--user",f'{candidate["runtimeUid"]}:{candidate["runtimeGid"]}',"--read-only","--tmpfs","/tmp:rw,nosuid,nodev",
        "--cap-drop","ALL","--security-opt","no-new-privileges",*labels("app"),*flags,*env_args(env),
        "sha256:"+candidate["imageConfigIdSha256"],"remote-recovered-serve")
    remember("app",app)
    # Both exact CIDs are durable before backend serving. Auth owns the
    # completed mirror/epoch and lifetime admission; health is observation.
    docker_observe("start",app)
    private_health(destination,plan,snapshot["tls"])
    observed=isolated_runtime_observation(store,candidate,spec,pending,snapshot,running=True)
    observation_sha=public_module.digest(observed)
    store.record_isolated_recovery_step(op,"isolatedServing",observation_sha)
    return {**observed,"operationId":op,"phase":"isolated-private-serving","sourcePhase":"HOLD",
            "reviewSha256":observation_sha,"origin":destination["publicOrigin"],"loopbackPort":plan["loopbackPort"],
            "authorizedToResumeSource":False}


def isolated_recovery_close(store,candidate,spec,evidence):
    _,pending=exact_isolated_pending(store,steps=state_module.RECOVERY_PROOF_STEPS[:7])
    op=pending["operationId"]
    review=pending["recoverySteps"][-1]["sha256"]
    require(evidence["reviewSha256"]==review and
            evidence["restoreAuthorization"]=="[ISOLATED AUTH RECOVERY WRITE] context="+public_module.digest({
                "operationId":op,"action":"recovery-close","reviewSha256":review,"syntheticProvider":None}),
            "Exact reviewed isolated closure required.")
    snapshot=isolated_source_snapshot(store,candidate,spec,pending=pending)
    root,env,payload,_=isolated_serving_material(store,candidate,spec,pending,snapshot)
    plan=isolated_private_plan(candidate,spec,pending,pending["recoveryRuntime"]["syntheticProvider"])
    observed=isolated_runtime_observation(store,candidate,spec,pending,snapshot)
    jobs=pending["recoveryJobs"]
    for role in ("proxy","app"):
        job=jobs[role]
        current=verified_effect_container(candidate,job["containerId"],job["configSha256"])
        if current["State"]["Running"]: docker_observe("stop","--time","10",job["containerId"])
        require(not verified_effect_container(candidate,job["containerId"],job["configSha256"])["State"]["Running"],
                "Exact isolated runtime closure not observed.")
        if role=="proxy":
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                require(probe.connect_ex(("127.0.0.1",plan["loopbackPort"]))!=0,
                        "Isolated private proxy listener remains open.")
    closed=isolated_runtime_observation(store,candidate,spec,pending,snapshot,running=False)
    for role in ("proxy","app"):
        job=jobs[role]
        cid=job["containerId"]
        require(not verified_effect_container(candidate,cid,job["configSha256"])["State"]["Running"],
                "Cannot retire a running isolated proof container.")
        docker_observe("container","rm",cid)
        require(cid not in docker_observe("container","ls","--all","--quiet","--no-trunc").splitlines(),
                "Exact isolated proof container retirement not observed.")
        store.record_isolated_recovery_job_closed(op,role,cid,job["configSha256"])
    network=pending["recoveryRuntime"]["networkId"]
    observe_network(candidate,plan,network,active=True)
    docker_observe("network","rm",network)
    require(network not in docker_observe("network","ls","--quiet","--no-trunc").splitlines(),
            "Exact isolated proof network closure not observed.")
    assert_no_volume_writers({kind:str(root/kind) for kind in ("data","control","owner","epoch","proxy")})
    isolated_placement(store,candidate,pending)
    after=isolated_source_snapshot(store,candidate,spec,pending=pending)
    require(after==snapshot,"Source or selected backup changed during isolated closure.")
    # The recovered roots and authority are retained. The host records
    # closure, not an invented successful sign-in or Production approval.
    closed_sha=public_module.digest({"operationId":op,"closed":closed,
        "servingReviewSha256":review,"sourceMaterialSha256":after["material"],"placementSha256":pending["recoverySteps"][0]["sha256"]})
    store.record_isolated_recovery_step(op,"closedProof",closed_sha)
    result=store.commit_isolated_recovery_proof(op,source_material_sha256=after["material"],closed_proof_sha256=closed_sha)
    prefix="ProjectForge__Authentication__Remote__"
    destination_scope=hashlib.sha256("\n".join([
        env[prefix+"ScopeVersion"],env[prefix+"OwnerRepo"],env[prefix+"AppSlug"],env[prefix+"Environment"],
        env[prefix+"StoreId"],env[prefix+"PolicyInventorySha256"],env[prefix+"TargetHostIdSha256"],
        env[prefix+"DaemonIdSha256"],env[prefix+"DataRootIdentitySha256"],env[prefix+"ControlRootIdentitySha256"],
        "/data","/control",env[prefix+"PublicOrigin"],str(plan["loopbackPort"])]).encode()).hexdigest()
    return {"operationId":op,"sourceScopeSha256":pending["recoveryIntent"]["sourceScopeSha256"],
        "destinationScopeSha256":destination_scope,"backupInventorySha256":payload["backupInventorySha256"],
        "completionSha256":payload["completionSha256"],"closedRuntimeSha256":closed_sha,
        "sourceMaterialSha256":after["material"],"phase":result["phase"],"authorizedToResumeSource":False}

def isolated_recovery_observe(store,candidate,spec,*,stop_only=False):
    state,pending=exact_isolated_pending(store)
    verify_host_identity(candidate)
    # On uncertainty do not re-run Auth or infer completion. Re-observe
    # actual exact recorded jobs; no name-based adoption of a lost create.
    recorded=pending["recoveryJobs"]
    actual=set(docker_observe("container","ls","--all","--quiet","--no-trunc").splitlines())
    owned=set(docker_observe("container","ls","--all","--quiet","--no-trunc",
        "--filter","label=com.project-forge.remote-auth.recovery="+pending["operationId"]).splitlines())
    require(owned==actual.intersection({item["containerId"] for item in recorded.values()}),
            "Unrecorded or differently labelled recovery container prevents exact stop.")
    result=[]
    for role,job in recorded.items():
        cid=job["containerId"]
        if cid not in actual:
            result.append({"role":role,"containerId":cid,"present":False,"running":False})
            continue
        info=verified_effect_container(candidate,cid,job["configSha256"])
        require_labels(info, {**runtime_labels(candidate,"isolated-"+role),
            "com.project-forge.remote-auth.recovery":pending["operationId"]})
        require(info["Name"]=="/pf-recovery-"+pending["operationId"]+"-"+role and
                not job["closed"],"Closed or renamed retained recovery effect changed.")
        result.append({"role":role,"containerId":cid,"present":True,"running":info["State"]["Running"]})
    if stop_only:
        require(request["evidence"]["restoreAuthorization"]==
                "[ISOLATED AUTH RECOVERY WRITE] stop="+pending["operationId"],
                "Exact recovery stop-only authorization required.")
        # Proxy first, then exact retained writer or app. Never rm,
        # overwrite evidence, complete proof or clear source HOLD.
        for item in sorted(result,key=lambda entry:entry["role"]!="proxy"):
            if item["running"]:
                require(store.inspect()==state,"Recovery journal changed before exact stop.")
                info=verified_effect_container(candidate,item["containerId"],
                    recorded[item["role"]]["configSha256"])
                require(info["State"]["Running"],"Exact recovery process changed before stop.")
                docker_observe("stop","--time","10",item["containerId"])
        result=isolated_recovery_observe(store,candidate,spec)["containers"]
        require(not any(item["running"] for item in result),"Exact isolated runtime is not closed.")
    require(store.inspect()==state,"Recovery observation changed the source journal.")
    return {"phase":"HOLD","operationId":pending["operationId"],"steps":pending["recoverySteps"],
            "containers":result,"authorizedToServe":False,"authorizedToResumeSource":False}

def connector_snapshot(store, candidate, spec, provider, provider_sha, selected, *, running=True):
    verify_held_locks()
    verify_host_identity(candidate)
    state = store.inspect()
    phase = state["committedPhase"]
    record = state.get("publicIngress")
    require(request["production"] and phase in ("stopped", "enrolled-stopped")
            and record is not None and record["exposure"] in ("unconfigured", "configured-closed")
            and state["holdReasons"] in ([], ["pending-operation"])
            and (state["pending"] is None or state["pending"]["action"] == "connector-maintenance"),
            "Exact closed enrolled Production owner required.")
    require(not scope_module.hybrid_route_claims(public_route_root()),
            "Public-only Auth custody blocks connector maintenance.")
    owners = scope_module.owner_records(selected.scope, owner_root=store.owner_root)
    require(len(owners) == 1 and owners[0]["ownerSlot"] == store.root.name and not owners[0]["interrupted"],
            "Connector maintenance requires exactly one protected owner.")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state, verify_connector=False)
    cid = prior["caddyContainerId"]
    require(prior.get("authPhase") == "enrolled", "Enrolled custody required for connector maintenance.")
    for prefix in ("app", "caddy"):
        verified_effect_container(candidate, prior[prefix + "ContainerId"], prior[prefix + "ConfigSha256"])
    observe_pair(candidate, spec, plan, names, paths, roots, tls, prior,
        mode="remote-capture" if phase == "enrolled-stopped" else "remote-serve",
        app_running=False, proxy_running=False)
    verify_public_directory(record)
    verify_public_closed(cid, running=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        require(probe.connect_ex(("127.0.0.1", plan["loopbackPort"])) != 0,
                "Private proxy listener has not closed.")
    marker = verify_public_host(store, proxy_id=cid, selected_plan=selected, connector_running=running)
    require({key: marker[field] for key, field in
            (("accountId", "ACCOUNT_ID"), ("zoneId", "ZONE_ID"), ("tunnelId", "TUNNEL_ID"))} == provider
            and (record["binding"] is None or all(record["binding"][key] == value for key, value in provider.items())),
            "Connector provider scope differs from committed custody.")
    require(marker.get("SCHEMA_VERSION") == "1" and marker.get("INGRESS_VERSION") == "1"
            and marker.get("DISTRIBUTION") == "cloudflare-remote-managed-tunnel",
            "Connector marker is not canonical.")
    route_root = public_route_root()
    compose_path = route_root.parent / "compose.yaml"
    compose = connector_file_observation(compose_path, mode=0o600, uid=0)
    marker_file = connector_file_observation(route_root.parent / "ingress.env", mode=0o600, uid=0)
    token = connector_file_observation(route_root.parent / "tunnel-token", mode=0o444, uid=0, limit=65536)
    connector = inspect_one("container", selected.connector_id)
    raw = private_file(compose_path, limit=8192)
    public_module.verify_connector_compose_identity(selected, raw, connector)
    require(hashlib.sha256(raw).hexdigest() == compose["sha256"], "Compose changed during observation.")
    require(docker_observe("container", "ls", "--all", "--quiet", "--no-trunc",
        "--filter", "label=com.docker.compose.project=" + selected.scope).splitlines() == [selected.connector_id],
        "Connector Compose project has additional containers.")
    return {"connectorShapeSha256": public_module.connector_maintenance_shape(connector, effect_fingerprint),
        "composeSha256": public_module.digest(compose), "markerSha256": public_module.digest(marker_file),
        "tokenInodeSha256": public_module.digest(token["inode"]), "tokenContentSha256": token["sha256"],
        "providerStateSha256": provider_sha, "siblingInventorySha256": connector_siblings(selected, route_root),
        "scopeRootSha256": public_module.digest(record["directoryIdentity"]),
        "closedRuntimeSha256": public_module.digest({"phase": phase, "scope": state["scopeSha256"],
                                                    "evidence": prior, "roots": roots})}


def protected_connector_maintenance(store, candidate, spec, evidence):
    # Same finite holder as public route operations, but provider GET only.
    # No token crosses SSH. No generic install, Caddy reload or token write.
    global active_scope_link
    selected = public_plan
    provider, provider_sha = evidence["provider"], evidence["providerStateSha256"]
    facts = connector_snapshot(store, candidate, spec, provider, provider_sha, selected)
    if operation == "connector-maintenance-plan":
        return facts
    require(evidence["hostAuthorization"] == "[HOST PUBLIC INGRESS WRITE]" and
            evidence["connectorFacts"] == facts and
            evidence["freezeAcknowledgement"] == public_module.connector_freeze_acknowledgement(
                candidate, spec, provider, facts),
            "Exact reviewed connector observations and host ingress authorization required.")
    pending = store.begin_connector_maintenance(spec, facts)
    op_id = pending["operationId"]
    active_scope_link = scope_module.create_link(selected.scope, public_route_root(), store.root.name,
        pending, store.inspect()["publicIngress"], owner_root=store.owner_root)
    successor = None
    successor_spec = None

    def verify_holder():
        verify_public_link(store)
        require(connector_snapshot(store, candidate, spec, provider, provider_sha,
                    successor or selected) == facts, "Connector custody changed; preserve HOLD.")

    server = session_module.Server(session_module.Channel(0, 1), op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if command == "check":
            require(args == {"step": "finish", "effect": "read"}, "Connector holder permits provider reads only.")
            server.acknowledge({"facts": facts, "replaced": successor is not None})
            continue
        require(args == {"binding": {"providerStateSha256": provider_sha}},
                "Exact independently reobserved provider snapshot required.")
        if command == "connector-replace":
            require(successor is None, "Connector replacement cannot be repeated.")
            verify_holder()
            docker_observe("stop", "--time", "10", selected.connector_id)
            require(connector_snapshot(store, candidate, spec, provider, provider_sha,
                                       selected, running=False) == facts,
                    "Stopped connector differs from reviewed custody.")
            new = public_module.create_stopped_same_pin_connector(selected,
                docker=docker_observe, inspect_container=lambda cid: inspect_one("container", cid),
                inspect_image=lambda pin: inspect_one("image", pin),
                read_compose=lambda: private_file(public_route_root().parent / "compose.yaml", limit=8192),
                verify_intent=lambda: verify_public_link(store), fingerprint=effect_fingerprint)
            successor = public_module.ProtectedPublicPlan.from_payload({**selected.as_payload(),
                "connectorId": new["Id"], "connectorConfigSha256": effect_fingerprint(new)})
            successor_spec = {**spec, "publicIngress": successor.as_payload()}
            observed = connector_snapshot(store, candidate, spec, provider, provider_sha, successor, running=False)
            require(observed == facts, "Successor differs from reviewed same-pin custody.")
            # Commit attribution before start. Lost creation is never adopted.
            store.record_connector_successor(op_id, successor_spec, observed)
            verify_public_link(store)
            docker_observe("start", successor.connector_id)
            verify_holder()
            server.acknowledge({"successor": successor.as_payload(), "started": True})
            continue
        require(command == "finish" and successor is not None,
                "Exact attributed replacement and final provider verification required.")
        verify_holder()
        result = store.commit_connector_maintenance(op_id, successor_spec, facts)
        scope_module.finish_link(selected.scope, public_route_root(), active_scope_link, owner_root=store.owner_root)
        server.acknowledge({"operationId": op_id, "successor": successor.as_payload(),
            "specSha256": result["release"]["specSha256"], "phase": result["phase"]}, completed=True)
        return


def protected_connector_stop_only(store, candidate, spec, evidence):
    # No provider credential, automatic replay, new-name discovery or removal.
    # The app/proxy must already be stopped. Closure is limited to the exact
    # old connector or a successor previously attributed in the durable intent.
    global active_scope_link
    require(request["production"] and evidence["hostAuthorization"] == "[HOST PUBLIC INGRESS WRITE]",
            "Exact dual Production and host ingress stop-only authority required.")
    state = store.inspect()
    pending = state.get("pending")
    record = state.get("publicIngress")
    require(state["holdReasons"] == ["pending-operation"] and isinstance(pending, dict)
            and pending["action"] == "connector-maintenance"
            and pending["operationId"] == request["operationId"]
            and record is not None and state["committedPhase"] in ("stopped", "enrolled-stopped")
            and record["exposure"] in ("unconfigured", "configured-closed"),
            "Exact outstanding closed connector operation required.")
    require(not scope_module.hybrid_route_claims(public_route_root()),
            "Public-only Auth custody blocks shared connector stop.")
    active_scope_link = scope_module.link_value(public_plan.scope, store.root.name, pending, record)
    verify_public_link(store)
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state, verify_connector=False)
    for prefix in ("app", "caddy"):
        verified_effect_container(candidate, prior[prefix + "ContainerId"], prior[prefix + "ConfigSha256"])
    observe_pair(candidate, spec, plan, names, paths, roots, tls, prior,
        mode="remote-capture" if state["committedPhase"] == "enrolled-stopped" else "remote-serve",
        app_running=False, proxy_running=False)
    verify_public_closed(prior["caddyContainerId"], running=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        require(probe.connect_ex(("127.0.0.1", plan["loopbackPort"])) != 0,
                "Exact private proxy has not closed.")
    intent = pending["connectorIntent"]
    result = pending.get("connectorResult")
    selected = public_module.ProtectedPublicPlan.from_payload(result["newPlan"] if result else intent["oldPlan"])
    def observe_exact():
        verify_public_link(store)
        require(store.inspect() == state, "Connector stop-only journal changed.")
        # Exact CID only; a lost create with no attributable new ID remains HOLD.
        container = inspect_one("container", selected.connector_id)
        require(container["Id"] == selected.connector_id
                and container["Name"] == "/project-forge-cloudflared-" + selected.scope
                and container["Config"]["Image"] == public_module.CONNECTOR_IMAGE
                and container["Image"] == "sha256:" + selected.connector_image_id
                and effect_fingerprint(container) == selected.connector_config_sha256,
                "Exact attributable connector identity could not be verified.")
        return container["State"]["Running"]
    if observe_exact():
        docker_observe("stop", "--time", "10", selected.connector_id)
    require(observe_exact() is False, "Exact connector stop was not observed.")
    return {"phase": "HOLD", "operationId": pending["operationId"], "connectorStopped": True,
            "connectorId": selected.connector_id, "publicExposure": "closed",
            "providerObserved": False, "journalUnchanged": True}


def protected_connector_reconstruct(store, original_candidate, original_spec, evidence):
    # The old plan is usable ONLY for this exact last committed operation.
    # Reconstruct in memory, then re-observe the new CID under all locks.
    global public_plan
    provider, provider_sha = evidence["provider"], evidence["providerStateSha256"]
    facts = evidence["connectorFacts"]
    op_id = request["operationId"]
    require(evidence["freezeAcknowledgement"] == public_module.connector_freeze_acknowledgement(
        original_candidate, original_spec, provider, facts),
        "Exact original reviewed connector freeze required.")
    successor_spec, state = store.reconstruct_connector_successor(op_id, original_spec, facts)
    result = state["lastResult"]["connectorResult"]
    successor_candidate = {**original_candidate, "specSha256": result["newSpecSha256"]}
    store.spec_sha256 = result["newSpecSha256"]
    store.release = {**store.release, "specSha256": store.spec_sha256}
    public_plan = public_module.ProtectedPublicPlan.from_payload(successor_spec["publicIngress"])
    expected = scope_module.link_value(public_plan.scope, store.root.name,
                                       state["lastResult"], state["publicIngress"])

    def observe():
        require(store.inspect() == state and
                connector_snapshot(store, successor_candidate, successor_spec,
                                   provider, provider_sha, public_plan) == facts,
                "Committed connector or protected custody changed.")
        link = scope_module.scope_link(public_route_root())
        if link is not None:
            require(link == expected, "Unexpected connector scope exclusion marker.")
            scope_module.verify_completed_link(public_plan.scope, public_route_root(), expected,
                                              owner_root=store.owner_root)
        else:
            scope_module.guard_scope(public_plan.scope, public_route_root(), owner_root=store.owner_root)
        return {"operationId": op_id, "successor": public_plan.as_payload(),
                "specSha256": store.spec_sha256, "scopeLink": link,
                "ownerStateSha256": public_module.digest(state), "facts": facts}

    initial = observe()
    def verify_holder():
        require(observe() == initial, "Committed connector recovery observations changed.")
    server = session_module.Server(session_module.Channel(0, 1), op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if command == "check":
            require(args == {"step": "finish", "effect": "read"}, "Reconstruction permits provider reads only.")
            server.acknowledge(initial)
            continue
        require(command == "finish" and args == {"binding": {"providerStateSha256": provider_sha}},
                "Exact independently reobserved provider state required.")
        verify_holder()
        if operation == "connector-cleanup-link":
            require(initial["scopeLink"] == expected and
                    evidence["cleanupAcknowledgement"] == scope_module.cleanup_acknowledgement(initial),
                    "Exact reviewed committed marker-only cleanup required.")
            scope_module.finish_link(public_plan.scope, public_route_root(), expected,
                                     owner_root=store.owner_root)
            require(store.inspect() == state, "Owner changed during connector marker cleanup.")
            server.acknowledge({**initial, "scopeLink": None}, completed=True)
        else:
            server.acknowledge(initial, completed=True)
        return


def protected_public_transition(store, candidate, operation, spec, intent, provider):
    """One holder owns ordered locks, journal and socket effects to completion."""
    state = store.inspect()
    require(state["phase"] in (("serving", "stopped") if operation == "public-remove" else ("serving",)),
            "Public operation requires committed enrolled serving or exact closed removal.")
    record = state.get("publicIngress")
    require(record is not None and public_plan is not None,
            "Exact prepared protected public custody required.")
    public_module.validate_public_intent(intent, operation, record=record)
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state)
    cid = prior["caddyContainerId"]
    running = state["phase"] == "serving"
    def observe_identity():
        verify_held_locks()
        verify_host_identity(candidate)
        marker = verify_public_host(store, proxy_id=cid)
        require({key: marker[field] for key, field in
                (("accountId", "ACCOUNT_ID"), ("zoneId", "ZONE_ID"), ("tunnelId", "TUNNEL_ID"))}
                == provider, "Protected provider identity changed on host.")
        if record["binding"] is not None:
            require(all(record["binding"][key] == value for key, value in provider.items()),
                    "Committed provider binding differs from host.")
        for prefix in ("app", "caddy"):
            verified_effect_container(candidate, prior[prefix + "ContainerId"], prior[prefix + "ConfigSha256"])
        observe_pair(candidate, spec, plan, names, paths, roots, tls, prior, mode="remote-serve",
                     app_running=running, proxy_running=running)
        require({kind: volume_fact(name, candidate)[0] for kind, name in names.items()}
                == {kind: roots[kind] for kind in names},
                "Protected root identity changed during provider operation.")
        require(digest_file(Path(paths[names["control"]]) / "keyring.proof",
                            uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=8192)
                == roots["proof"] and
                digest_file(Path(paths[names["secret"]]) / "pf-google-client-secret",
                            uid=candidate["runtimeUid"], gid=candidate["runtimeGid"], limit=16384)
                == roots["material"], "Protected key proof or client material changed.")

    def closed():
        observe_identity()
        verify_public_directory(record)
        verify_public_closed(cid, running=running)
        if running and operation != "public-remove":
            require(not key_status(prior)["maintenanceRequired"], "Protected key maintenance required.")
        if active_scope_link is not None:
            verify_public_link(store)

    def enrolled():
        require(running and prior.get("authPhase") == "enrolled" and
                not key_status(prior)["maintenanceRequired"],
                "Current enrolled serving and valid key inventory required.")
        private_health(candidate, plan, tls)

    closed()
    if operation != "public-remove":
        enrolled()
    pending = begin_runtime(store, operation, public_intent=intent)
    op_id = pending["operationId"]
    if operation == "public-remove":
        store.record_public_step(op_id, "closedVerified", public_module.digest({
            "proxy": cid, "running": running, "directoryIdentity": record["directoryIdentity"]}))
    handler = session_module.ProviderStepHandler(store, op_id, provider, closed)
    opened = None
    expected_config = None

    def verify_open():
        observe_identity()
        verify_public_link(store)
        facts = public_module.observe_socket_custody(public_plan, require_socket=True)
        require({key: facts[key] for key in ("scopeRoot", "socketRoot")} == record["directoryIdentity"]
                and facts["socket"] == opened["socketIdentity"], "Public socket identity changed.")
        public_module.verify_config_delta(private_adapted_config(cid), expected_config, live_public_config(cid))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(3)
            probe.connect(str(public_plan.socket_path))
            probe.sendall(("GET /health HTTP/1.1\r\nHost: " + public_plan.authority +
                           "\r\nCF-Connecting-IP: 192.0.2.1\r\nConnection: close\r\n\r\n").encode("ascii"))
            response = http.client.HTTPResponse(probe)
            response.begin()
            require(response.status == 200 and b"healthy" in response.read(4096),
                    "Exact public Unix application admission was not observed.")
        enrolled()

    def verify_holder():
        if opened is None:
            closed()
        else:
            verify_open()
        current = store.inspect()
        require(current["holdReasons"] == ["pending-operation"] and
                current["pending"]["operationId"] == op_id and
                current["pending"]["publicIntent"] == intent, "Protected holder intent changed.")

    channel = session_module.Channel(0, 1)
    server = session_module.Server(channel, op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if command in ("check", "record", "bind"):
            require(opened is None, "Provider effects are forbidden after local opening.")
            server.acknowledge(handler.dispatch(command, args))
            continue
        current = store.inspect()["pending"]
        steps = [item["name"] for item in current["publicSteps"]]
        expected_steps = list(public_module.PUBLIC_STEPS[operation])
        if command == "open":
            require(operation != "public-remove" and opened is None and steps == expected_steps[:-2],
                    "Protected local opening requires completed provider verification.")
            binding = current.get("publicBinding") if operation == "public-activate" else record["binding"]
            public_module.validate_provider_binding(binding)
            require(args["binding"] == binding, "Local opening differs from the exact provider binding.")
            closed()
            enrolled()
            config = public_module.public_serving_config(private_caddy_config(candidate, plan),
                                                         public_plan, plan["applicationName"])
            config_args = ("--config", "/dev/stdin", "--adapter", "caddyfile")
            config_text = config.decode("utf-8")
            docker_observe("exec", "-i", cid, "caddy", "validate", *config_args, input_text=config_text)
            expected_config = json.loads(docker_observe(
                "exec", "-i", cid, "caddy", "adapt", *config_args, input_text=config_text))
            public_module.verify_config_delta(private_adapted_config(cid), expected_config, expected_config)
            config_hash = public_module.digest(expected_config)
            store.record_public_step(op_id, "reloadIntent", config_hash)
            closed()
            docker_observe("exec", "-i", cid, "caddy", "reload", *config_args,
                           "--address", public_module.ADMIN_ADDRESS, input_text=config_text)
            facts = public_module.observe_socket_custody(public_plan, require_socket=True)
            opened = {**record, "binding": binding, "exposure": "open",
                      "openConfigSha256": config_hash, "socketIdentity": facts["socket"]}
            verify_open()
            store.record_public_step(op_id, "reloadVerified", config_hash)
            server.acknowledge({"opened": True, "planSha256": intent["planSha256"]})
            continue
        require(command == "finish" and steps == expected_steps,
                "Protected completion requires all verified steps.")
        if operation == "public-remove":
            require(opened is None and args["binding"] is None, "Removal must remain closed.")
            closed()
            update = {**record, "binding": None, "exposure": "unconfigured"}
        else:
            require(opened is not None and args["binding"] == opened["binding"],
                    "Protected completion differs from observed open binding.")
            verify_open()
            update = opened
        result = finish_runtime(store, pending, evidence=prior, public_update=update)
        server.acknowledge(result, completed=True)
        return


def protected_public_reconcile(store, candidate, spec, intent, provider, action, *, rollback=False):
    """Fresh closed holder; never resumes or clears the interrupted intent."""
    state = store.inspect()
    pending = state.get("pending")
    op_id = request["operationId"]
    require(state["phase"] == "HOLD" and state["holdReasons"] == ["pending-operation"]
            and isinstance(pending, dict) and pending["operationId"] == op_id
            and pending["action"] == action and pending.get("publicIntent") == intent,
            "Exact interrupted public operation and reviewed plan required.")
    record = state["publicIngress"]
    public_module.validate_public_intent(intent, action, record=record)
    expected_link = scope_module.link_value(public_plan.scope, store.root.name, pending, record)

    def observe():
        verify_held_locks()
        current = store.inspect()
        comparable = current
        if rollback:
            comparable = {**current, "pending": {key: value for key, value in current["pending"].items()
                                                  if key != "publicRollback"}}
        require(comparable == state, "Interrupted public owner journal changed.")
        runtime = held_runtime(store, candidate, spec, current)
        proxies = [item for item in runtime["containers"] if item["role"] == "proxy"
                   and item["state"] != "absent"]
        require(len(proxies) == 1, "Exact retained proxy required for read-only reconciliation.")
        proxy = proxies[0]
        marker = verify_public_host(store, proxy_id=proxy["containerId"])
        require({key: marker[field] for key, field in
                 (("accountId", "ACCOUNT_ID"), ("zoneId", "ZONE_ID"), ("tunnelId", "TUNNEL_ID"))}
                == provider, "Interrupted public provider identity changed.")
        verify_unix_closed()
        if proxy["running"]:
            verify_public_closed(proxy["containerId"], running=True)
        else:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                require(probe.connect_ex(("127.0.0.1", spec["runtime"]["loopbackPort"])) != 0,
                        "Private proxy listener has not closed.")
        link = scope_module.scope_link(public_route_root())
        if link is not None:
            require(link == expected_link, "Interrupted scope link differs from exact pending operation.")
            scope_module.verify_link(public_plan.scope, public_route_root(), expected_link,
                                     owner_root=store.owner_root)
        return {"pending": pending, "scopeLink": "missing" if link is None else "exact",
                "localExposure": "closed", "planSha256": intent["planSha256"]}

    initial = observe()
    if rollback:
        require(initial["scopeLink"] == "exact" and "publicRollback" not in pending,
                "Rollback requires exact scope link and no prior rollback.")
    def verify_holder():
        require(observe() == initial, "Interrupted public reconciliation observation changed.")
    handler = session_module.ProviderRollbackHandler(store, op_id, verify_holder) if rollback else None
    server = session_module.Server(session_module.Channel(0, 1), op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if handler is not None and command != "check":
            result = handler.dispatch(command, args)
            server.acknowledge(result, completed=command == "finish")
            if command == "finish":
                return
        elif command == "check":
            require((handler is None or handler.delta is None) and args == {"step": "finish", "effect": "read"},
                    "Read-only reconciliation cannot authorize provider effects.")
            server.acknowledge(initial)
        else:
            require(command == "finish" and args == {"binding": None},
                    "Read-only reconciliation cannot change the interrupted operation.")
            server.acknowledge(initial, completed=True)
            return


def protected_public_abort(store, candidate, spec, evidence):
    """Preview or explicitly abort one exact closed interrupted reactivation."""
    state = store.inspect()
    pending = state.get("pending")
    op_id = request["operationId"]
    intent = pending.get("publicIntent") if isinstance(pending, dict) else None
    record = state.get("publicIngress")
    provider = evidence["provider"]
    require(operation in ("public-abort-preview", "public-abort-apply")
            and state["phase"] == "HOLD" and state["holdReasons"] == ["pending-operation"]
            and isinstance(pending, dict) and pending["operationId"] == op_id
            and pending["action"] == "public-reactivate"
            and "publicRollback" not in pending
            and isinstance(record, dict) and public_plan is not None
            and record.get("exposure") == "configured-closed"
            and isinstance(record.get("binding"), dict)
            and evidence["publicAction"] == "public-reactivate",
            "Exact interrupted public reactivation required.")
    public_module.validate_public_intent(intent, "public-reactivate", record=record)
    plan = runtime_plan(candidate, spec)
    prior = state["lastResult"]["evidence"]
    expected_link = scope_module.link_value(public_plan.scope, store.root.name, pending, record)
    checkpoint = pending.get("publicAbort")
    expected_state = [state]
    expected_observation = [None]

    def observe():
        verify_held_locks()
        current = store.inspect()
        require(current == expected_state[0], "Interrupted public owner journal changed.")
        current_pending = current.get("pending")
        require(isinstance(current_pending, dict) and current_pending["operationId"] == op_id
                and current_pending["action"] == "public-reactivate"
                and current_pending["publicIntent"] == intent,
                "Exact interrupted public operation changed.")
        runtime = held_runtime(store, candidate, spec, current)
        pair = [item for item in runtime["containers"] if item["role"] in ("proxy", "application")
                and item["state"] != "absent"]
        require(len(pair) == 2 and {item["role"] for item in pair} == {"proxy", "application"}
                and all(item["state"] == ("running" if item["running"] else "exited") for item in pair)
                and pair[0]["running"] == pair[1]["running"],
                "Exact running or stopped runtime pair required for public abort.")
        proxy = next(item for item in pair if item["role"] == "proxy")
        marker = verify_public_host(store, proxy_id=proxy["containerId"])
        require({key: marker[field] for key, field in
                 (("accountId", "ACCOUNT_ID"), ("zoneId", "ZONE_ID"), ("tunnelId", "TUNNEL_ID"))}
                == provider and all(record["binding"].get(key) == value
                                    for key, value in provider.items()),
                "Interrupted public provider identity changed.")
        require(exact_caddy_file(candidate, plan, tls_inputs(store, plan)) == prior["proxyConfigSha256"],
                "Committed private proxy configuration changed.")
        verify_unix_closed()
        if proxy["running"]:
            verify_public_closed(proxy["containerId"], running=True)
        else:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                require(probe.connect_ex(("127.0.0.1", spec["runtime"]["loopbackPort"])) != 0,
                        "Private proxy listener has not closed.")
        verify_public_directory(record)
        link = scope_module.scope_link(public_route_root())
        require(link == expected_link or (link is None and checkpoint is not None),
                "Exact pending protected scope marker or checkpointed removal required.")
        if checkpoint is not None:
            require(checkpoint["scopeLinkSha256"] == public_module.digest(expected_link),
                    "Abort checkpoint differs from the exact scope exclusion.")
        scope_module.verify_pending_owner(public_plan.scope, expected_link, owner_root=store.owner_root)
        link_state = "exact" if link is not None else "missing-after-checkpoint"
        return {
            "operationId": op_id,
            "planSha256": intent["planSha256"],
            "intentSha256": public_module.digest(intent),
            "pending": current_pending,
            "record": record,
            "scopeLinkSha256": public_module.digest(expected_link),
            "scopeLinkState": link_state,
            "localExposure": "closed",
            "ownerStateSha256": public_module.digest(current),
            "custodySha256": public_module.digest({
                "runtime": runtime, "record": record, "provider": provider,
                "proxyRunning": proxy["running"], "scopeLink": link_state}),
        }

    initial = observe()
    expected_observation[0] = initial

    def verify_holder():
        require(observe() == expected_observation[0],
                "Public abort custody changed; obtain a fresh preview.")

    def check_abort_proof(proof):
        require(isinstance(proof, dict) and set(proof) == {
            "operationId", "planSha256", "intentSha256", "routeIdentitySha256", "provider",
            "configSha256", "dnsSha256", "dnsRecordSha256", "freezeScope",
            "freezeAcknowledgementSha256", "ownerStateSha256", "scopeLinkSha256",
            "scopeLinkState", "localExposure", "custodySha256"},
            "Exact provider and local abort proof required.")
        require(proof["operationId"] == op_id
                and proof["planSha256"] == intent["planSha256"]
                and proof["intentSha256"] == public_module.digest(intent)
                and proof["routeIdentitySha256"] == public_plan.route_identity_sha256
                and proof["provider"] == provider
                and proof["configSha256"] == intent["previousConfigSha256"]
                and proof["dnsRecordSha256"] == intent["previousDnsSha256"]
                and proof["freezeScope"] == public_plan.scope
                and proof["freezeAcknowledgementSha256"] ==
                    public_module.digest(evidence["freezeAcknowledgement"])
                and proof["ownerStateSha256"] == initial["ownerStateSha256"]
                and proof["scopeLinkSha256"] == initial["scopeLinkSha256"]
                and proof["scopeLinkState"] == initial["scopeLinkState"]
                and proof["localExposure"] == "closed"
                and proof["custodySha256"] == initial["custodySha256"],
                "Public abort proof differs from the exact intent, freeze or custody.")
        for key in ("dnsSha256", "dnsRecordSha256"):
            require(isinstance(proof[key], str) and re.fullmatch(r"[0-9a-f]{64}", proof[key]),
                    "Malformed fresh public provider digest.")

    server = session_module.Server(session_module.Channel(0, 1), op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if command == "check":
            require(args == {"step": "finish", "effect": "read"},
                    "Public abort holder permits only exact read-only provider checks.")
            server.acknowledge(initial)
            continue
        if operation == "public-abort-preview":
            require(command == "finish" and set(args) == {"binding"}
                    and isinstance(args["binding"], dict) and set(args["binding"]) == {"proof"},
                    "Read-only public abort preview requires exact provider proof.")
            proof = args["binding"]["proof"]
            check_abort_proof(proof)
            verify_holder()
            ack = "[PROTECTED PUBLIC ABORT PREVIEW] context=" + public_module.digest(proof)
            authorization = "[PROTECTED PUBLIC REACTIVATION ABORT] context=" + public_module.digest(proof)
            server.acknowledge({"operationId": op_id, "proof": proof,
                                "acknowledgement": ack, "recoveryAuthorization": authorization,
                                "writeAuthorized": False}, completed=True)
            return
        require(command == "abort-apply" and set(args) == {"proof", "acknowledgement"},
                "Public abort apply requires exact preview acknowledgement.")
        proof = args["proof"]
        check_abort_proof(proof)
        expected_ack = "[PROTECTED PUBLIC ABORT PREVIEW] context=" + public_module.digest(proof)
        expected_authorization = "[PROTECTED PUBLIC REACTIVATION ABORT] context=" + public_module.digest(proof)
        require(args["acknowledgement"] == expected_ack
                and evidence["publicAbortAcknowledgement"] == expected_ack
                and evidence["publicAbortAuthorization"] == expected_authorization,
                "Separate exact public abort acknowledgement and recovery authorization required.")
        verify_holder()
        checkpoint = store.record_public_abort_checkpoint(op_id, proof)
        state = store.inspect()
        expected_state[0] = state
        expected_observation[0] = observe()
        verify_holder()
        scope_module.remove_pending_link(public_plan.scope, public_route_root(), expected_link, checkpoint,
                                         owner_root=store.owner_root)
        require(scope_module.scope_link(public_route_root()) is None,
                "Exact protected scope marker removal was not durable.")
        scope_state = observe()
        expected_observation[0] = scope_state
        store.complete_public_abort(op_id, checkpoint)
        completed = store.inspect()
        require(completed["phase"] == state["committedPhase"]
                and completed["pending"] is None and not completed["holdReasons"]
                and completed["sequence"] == state["sequence"]
                and completed["publicIngress"] == record
                and completed["lastResult"] == state["lastResult"]
                and scope_module.scope_link(public_route_root()) is None,
                "Protected abort did not restore the exact prior closed custody.")
        server.acknowledge({"operationId": op_id, "aborted": True,
                            "phase": completed["phase"], "publicExposure": record["exposure"],
                            "providerWrites": False}, completed=True)
        return


def protected_completed_link(store, candidate, spec, provider, cleanup_ack):
    """Finite committed-state observation; only the exact marker may be removed."""
    state = store.inspect()
    op_id = request["operationId"]
    committed = state.get("lastResult")
    require(state["phase"] != "HOLD" and state["pending"] is None and
            isinstance(committed, dict) and committed["operationId"] == op_id,
            "Exact committed operation required; owner HOLD cannot be cleared.")
    record = state["publicIngress"]
    expected = scope_module.link_value(public_plan.scope, store.root.name, committed, record)

    def observe():
        verify_held_locks()
        verify_host_identity(candidate)
        require(store.inspect() == state, "Committed protected owner state changed.")
        scope_module.verify_completed_link(public_plan.scope, public_route_root(), expected,
                                           owner_root=store.owner_root)
        plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state)
        cid = prior.get("caddyContainerId")
        marker = verify_public_host(store, proxy_id=cid)
        require({key: marker[field] for key, field in
                 (("accountId", "ACCOUNT_ID"), ("zoneId", "ZONE_ID"), ("tunnelId", "TUNNEL_ID"))}
                == provider, "Committed public provider identity changed.")
        if state["phase"] == "prepared":
            require(cid is None and record["exposure"] == "unconfigured",
                    "Prepared owner has unexpected proxy custody.")
            assert_no_volume_writers(paths)
            require(not set(docker_observe("container", "ls", "--all", "--format", "{{.Names}}").splitlines())
                        & {plan["applicationName"], plan["proxyName"]},
                    "Prepared owner has unexpected runtime containers.")
            verify_public_closed(None, running=False)
        else:
            phase = state["phase"]
            require(phase in ("capturing", "captured-stopped", "enrolled-stopped", "serving", "stopped"),
                    "Unsupported committed runtime phase.")
            running = phase in ("capturing", "serving")
            mode = "remote-capture" if phase in ("capturing", "captured-stopped", "enrolled-stopped") else "remote-serve"
            observe_pair(candidate, spec, plan, names, paths, roots, tls, prior,
                         mode=mode, app_running=running, proxy_running=running)
            require(observe_public_exposure(record, cid, running) == record["exposure"],
                    "Observed public exposure differs from committed state.")
            if record["exposure"] != "open":
                verify_public_closed(cid, running=running)
            if running:
                private_health(candidate, plan, tls)
        return {"link": expected, "committed": committed, "record": record,
                "phase": state["phase"], "provider": provider,
                "ownerStateSha256": public_module.digest(state)}

    initial = observe()
    def verify_holder():
        require(observe() == initial, "Committed marker reconciliation observation changed.")
    server = session_module.Server(session_module.Channel(0, 1), op_id, verify_holder)
    server.hello()
    while True:
        command, args = server.next()
        if command == "check":
            require(args == {"step": "finish", "effect": "read"},
                    "Committed marker reconciliation cannot authorize provider effects.")
            server.acknowledge(initial)
            continue
        require(command == "finish", "Only marker reconciliation completion is supported.")
        if cleanup_ack:
            proof = args["binding"]
            require(isinstance(proof, dict) and set(proof) == {"local", "providerProof"}
                    and proof["local"] == initial and isinstance(proof["providerProof"], dict)
                    and set(proof["providerProof"]) == {"configSha256", "dnsSha256"}
                    and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                            for value in proof["providerProof"].values())
                    and scope_module.cleanup_acknowledgement(proof) == cleanup_ack,
                    "Exact reviewed committed marker proof required.")
            verify_holder()
            scope_module.finish_link(public_plan.scope, public_route_root(), expected,
                                     owner_root=store.owner_root)
            require(store.inspect() == state, "Owner state changed during marker cleanup.")
            server.acknowledge({"markerRemoved": True}, completed=True)
        else:
            require(args == {"binding": None}, "Read-only reconciliation cannot remove a marker.")
            server.acknowledge(initial, completed=True)
        return


def public_route_root():
    return Path(assets_module.PLATFORM_ROOT) / "ingress/cloudflare" / public_plan.scope / "routes"


def verify_public_host(store, *, proxy_id=None, fresh=False, selected_plan=None, connector_running=True):
    selected = public_plan if selected_plan is None else selected_plan
    selected.verify_candidate(candidate)
    route_root = public_route_root()
    fd = scope_module.secure_dir(route_root)
    os.close(fd)
    fd = scope_module.secure_dir(route_root.parent)
    os.close(fd)
    marker = {}
    for line in private_file(route_root.parent / "ingress.env", limit=8192).decode("ascii").splitlines():
        key, sep, value = line.partition("=")
        require(bool(sep) and key not in marker and value, "Malformed authenticated scope marker.")
        marker[key] = value
    require(marker.get("AUTHENTICATED_ORIGIN") == "true" and
            marker.get("CLOUDFLARED_IMAGE") == public_module.CONNECTOR_IMAGE,
            "An existing exact authenticated Cloudflare scope is required.")
    require(re.fullmatch(r"[0-9a-f]{32}", marker.get("ACCOUNT_ID", "")) and
            re.fullmatch(r"[0-9a-f]{32}", marker.get("ZONE_ID", "")) and
            re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", marker.get("TUNNEL_ID", "")),
            "Authenticated scope provider identity is malformed.")
    require(selected.authority.endswith("." + marker.get("ZONE_NAME", "")) and
            selected.authority.count(".") == marker["ZONE_NAME"].count(".") + 1,
            "Protected public hostname must be in the exact selected zone.")
    connector = inspect_one("container", selected.connector_id)
    require(connector["Id"] == selected.connector_id and
            effect_fingerprint(connector) == selected.connector_config_sha256 and
            connector["Config"]["Image"] == public_module.CONNECTOR_IMAGE,
            "Exact reviewed connector configuration changed.")
    image = inspect_one("image", public_module.CONNECTOR_IMAGE)
    require(image["Id"] == "sha256:" + selected.connector_image_id and
            image["Config"]["User"] in ("65532", "65532:65532") and
            connector["Config"]["User"] == image["Config"]["User"] and
            any(item.rsplit("@", 1)[-1] == public_module.CONNECTOR_IMAGE.rsplit("@", 1)[-1]
                for item in image.get("RepoDigests", [])), "Pinned connector image changed.")
    if connector_running:
        public_module.verify_connector_runtime(selected, connector, image,
            inspect_one("network", assets_module.NETWORK_NAME)["Id"])
    else:
        public_module.verify_connector_runtime_shape(selected, connector, image)
        require(connector["State"]["Running"] is False, "Exact stopped or created connector required.")
    shared = inspect_one("container", "project-forge-caddy")
    require(shared["Name"] == "/project-forge-caddy" and shared["State"]["Running"] and
            shared["Config"]["Image"] == assets_module.CADDY_IMAGE,
            "Existing trusted shared Caddy is not ready.")
    ids = docker_observe("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()
    containers = [inspect_one("container", cid) for cid in ids]
    public_module.verify_mount_inventory(selected, containers, proxy_id=proxy_id,
                                         shared_caddy_id=shared["Id"], connector_running=connector_running)
    for path in route_root.glob("*.route"):
        facts = {}
        for line in private_file(path, limit=8192).decode("ascii").splitlines():
            key, sep, value = line.partition("=")
            require(bool(sep) and key not in facts and value, "Malformed existing public route metadata.")
            facts[key] = value
        require(facts.get("PUBLIC_HOSTNAME") != selected.authority and
                (facts.get("APP_SLUG"), facts.get("ENVIRONMENT")) !=
                (candidate["appSlug"], candidate["environment"]),
                "Existing generic public route conflicts with protected custody.")
    for owner in scope_module.owner_records(selected.scope, owner_root=store.owner_root):
        if owner["ownerSlot"] != store.root.name:
            require(owner["record"]["plan"]["publicOrigin"] != selected.public_origin,
                    "Another protected owner reserves this public hostname.")
    if fresh:
        require(not os.path.lexists(selected.socket_root),
                "Protected origin directory already exists; never adopt it.")
    return marker


def verify_public_directory(record):
    exists = os.path.lexists(public_plan.socket_path)
    observation = public_module.observe_socket_custody(public_plan, require_socket=exists)
    roots = {key: observation[key] for key in ("scopeRoot", "socketRoot")}
    require(roots == record["directoryIdentity"], "Protected origin directory identity changed.")
    if exists:
        require(record["exposure"] == "open" and observation["socket"] == record["socketIdentity"],
                "Unexpected or changed public socket identity.")
    return observation


def verify_unix_closed():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        try:
            probe.connect(str(public_plan.socket_path))
        except (FileNotFoundError, ConnectionRefusedError):
            return
        raise RuntimeError("Protected public Unix listener is still reachable.")


def private_adapted_config(cid):
    return json.loads(docker_observe("exec", cid, "caddy", "adapt", "--config",
                                     "/etc/caddy/Caddyfile", "--adapter", "caddyfile"))


def live_public_config(cid):
    return json.loads(docker_observe("exec", cid, "wget", "-qO-",
                                     "http://127.0.0.1:2019/config/"))


def verify_public_closed(cid, *, running):
    verify_unix_closed()
    require(not os.path.lexists(public_plan.socket_path), "Stale public socket requires exact stopped custody.")
    if running:
        require(live_public_config(cid) == private_adapted_config(cid),
                "Live proxy is not using the immutable private-closed configuration.")


def verify_started_proxy_closed(store, candidate, plan, tls, cid, network_id,
                                address, fingerprint, config_sha):
    # Only immediately after the caller's single, durably attributed start.
    # Never retry a mutation, change the recorded peer, or relax steady-state
    # observation. The pending intent remains unresolved on any failure.
    deadline = time.monotonic() + 6

    def remaining():
        left = deadline - time.monotonic()
        require(left > 0, "Protected proxy startup readiness deadline expired.")
        return left

    def observe_closed_identity():
        remaining()
        verify_public_link(store)
        verify_public_directory(store.inspect()["publicIngress"])
        verify_unix_closed()
        require(not os.path.lexists(public_plan.socket_path),
                "Stale public socket requires exact stopped custody.")
        info = verified_effect_container(candidate, cid, fingerprint)
        verify_private_proxy(info, plan, cid)
        container_state(info, running=True)
        require(set(info["NetworkSettings"]["Networks"]) == (
            {plan["networkName"], plan["syntheticNetworkName"]}
            if plan["syntheticProviderId"] else {plan["networkName"]}),
            "Dedicated Auth network membership changed.")
        endpoint = info["NetworkSettings"]["Networks"][plan["networkName"]]
        require(endpoint["NetworkID"] == network_id and endpoint["IPAddress"] == address,
                "Private proxy peer changed; no automatic rebind.")
        observe_network(candidate, plan, network_id, active=True, expected=[cid])
        synthetic_provider(plan, cid)
        require(exact_caddy_file(candidate, plan, tls) == config_sha,
                "Private proxy configuration identity changed.")
        remaining()

    observe_closed_identity()
    # Adapt the immutable private configuration, using the same exact Caddy
    # command as the one-shot verifier. Do not retry adaptation failures.
    try:
        expected = json.loads(docker_observe("exec", cid, "caddy", "adapt", "--config",
            "/etc/caddy/Caddyfile", "--adapter", "caddyfile", timeout=min(3, remaining())))
    except (ValueError, subprocess.TimeoutExpired):
        raise RuntimeError("Protected proxy startup configuration observation failed.") from None
    require(isinstance(expected, dict), "Malformed private proxy startup configuration.")

    while True:
        observe_closed_identity()
        try:
            completed = subprocess.run(
                ["docker", "--host", "unix:///var/run/docker.sock", "exec", cid,
                 "wget", "-O-", "http://127.0.0.1:2019/config/"],
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
                capture_output=True, text=True, timeout=min(3, remaining()), check=False)
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            raise RuntimeError("Protected proxy startup admin observation failed.") from None
        if completed.returncode == 0:
            try:
                live = json.loads(completed.stdout)
            except ValueError:
                raise RuntimeError("Malformed protected proxy startup admin configuration.") from None
            require(isinstance(live, dict) and live == expected,
                    "Live proxy is not using the immutable private-closed configuration.")
            observe_closed_identity()
            return
        # BusyBox wget inside the exact pinned image reports this refusal.
        # Match the whole diagnostic, never a generic Docker error substring.
        # Neither raw stderr nor configuration bytes leave this function.
        refused = (completed.returncode == 1 and not completed.stdout.strip() and
                   re.fullmatch(r"(?:Connecting to 127\.0\.0\.1:2019 \(127\.0\.0\.1:2019\)\n)?"
                                r"wget: can't connect to remote host"
                                r"(?: \(127\.0\.0\.1(?::2019)?\))?: Connection refused",
                                completed.stderr.strip()) is not None)
        require(refused, "Protected proxy startup admin observation failed.")
        time.sleep(min(0.1, remaining()))


def observe_public_exposure(record, cid, running):
    observation = verify_public_directory(record)
    if not running:
        verify_unix_closed()
        return "configured-closed" if record["binding"] is not None else "unconfigured"
    live = live_public_config(cid)
    if live == private_adapted_config(cid):
        verify_unix_closed()
        return "configured-closed" if record["binding"] is not None else "unconfigured"
    require(record["exposure"] == "open" and "socket" in observation and
            public_module.digest(live) == record["openConfigSha256"],
            "Public runtime observation differs from committed exposure.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        probe.connect(str(public_plan.socket_path))
    return "open"


def close_public_after_stop(store, cid):
    verify_public_link(store)
    require(not inspect_one("container", cid)["State"]["Running"], "Exact proxy has not stopped.")
    record = store.inspect()["publicIngress"]
    observed = verify_public_directory(record)
    verify_unix_closed()
    if "socket" in observed:
        directory = os.open(public_plan.socket_root,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            require(public_module.inode_identity(os.fstat(directory)) ==
                    record["directoryIdentity"]["socketRoot"] and
                    public_module.inode_identity(os.stat(public_module.SOCKET_NAME, dir_fd=directory,
                                                         follow_symlinks=False)) == record["socketIdentity"],
                    "Stopped socket identity changed before exact cleanup.")
            os.unlink(public_module.SOCKET_NAME, dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
    verify_public_closed(cid, running=False)
    require(public_module.observe_socket_custody(public_plan, require_socket=False) ==
            record["directoryIdentity"], "Origin directory changed during closure.")
    return {**record, "exposure": "configured-closed" if record["binding"] is not None else "unconfigured",
            "openConfigSha256": None, "socketIdentity": None}


def verify_held_locks():
    for name, root_fd, fd, identity in locks:
        validate_lock_dir(lock_root)
        named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        current = os.fstat(fd)
        require((named.st_dev, named.st_ino) == identity == (current.st_dev, current.st_ino),
                "Host transition lock identity changed while held.")


def begin_runtime(store, action, *, public_intent=None, rollout_intent=None):
    global active_scope_link
    if public_plan is not None:
        verify_held_locks()
        scope_module.guard_scope(public_plan.scope, public_route_root(), owner_root=store.owner_root)
    pending = store.begin(action, public_plan=public_plan.as_payload()
                          if public_plan is not None and action == "prepare" else None,
                          public_intent=public_intent, rollout_intent=rollout_intent)
    if public_plan is not None:
        active_scope_link = scope_module.create_link(public_plan.scope, public_route_root(), store.root.name,
            pending, store.inspect()["publicIngress"], owner_root=store.owner_root)
        verify_public_link(store)
    return pending


def verify_public_link(store):
    if public_plan is not None:
        verify_held_locks()
        verify_host_identity(candidate)
        require(active_scope_link is not None, "Exact protected public scope link required.")
        scope_module.verify_link(public_plan.scope, public_route_root(), active_scope_link,
                                 owner_root=store.owner_root)


def finish_runtime(store, pending, *, evidence, public_update=None, rolled_back=False):
    if public_plan is not None:
        verify_public_link(store)
    if pending["action"] == "rollout":
        result = store.commit_rollout(pending["operationId"], evidence=evidence, public_update=public_update,
                                      rolled_back=rolled_back)
    else:
        result = store.complete(pending["operationId"], identity=store._expected_identity(),
                                evidence=evidence, public_update=public_update)
    if public_plan is not None:
        verify_held_locks()
        scope_module.finish_link(public_plan.scope, public_route_root(), active_scope_link,
                                 owner_root=store.owner_root)
    return result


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

def boot_reconcile(store, candidate, spec, recovery_review_sha):
    evidence = request["evidence"]
    auth_path = Path(evidence["bootAuthorizationPath"])
    boot_root = Path(protected_root) / "remote-auth" / "boot"
    require(auth_path.parent == boot_root and
            auth_path.name == candidate["appSlug"] + "--" + candidate["environment"] + ".json",
            "Boot authorization path differs from the exact scope.")
    verify_protected_root(protected_root)
    directory = os.stat(boot_root, follow_symlinks=False)
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == 0 and
            directory.st_gid == 0 and stat.S_IMODE(directory.st_mode) == 0o700 and
            os.path.realpath(boot_root) == os.path.abspath(boot_root),
            "Protected Remote Auth boot directory is unsafe.")
    try:
        info = os.stat(auth_path, follow_symlinks=False)
        fd = os.open(auth_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            require((info.st_dev, info.st_ino, info.st_nlink) ==
                    (opened.st_dev, opened.st_ino, opened.st_nlink) and
                    stat.S_ISREG(opened.st_mode) and opened.st_uid == 0 and
                    opened.st_gid == 0 and opened.st_nlink == 1 and
                    stat.S_IMODE(opened.st_mode) == 0o600 and
                    0 < opened.st_size <= 131072,
                    "Remote Auth boot authorization inode is unsafe.")
            raw = stream.read(131073)
        current_authorization = json.loads(raw.decode("ascii"))
    except (OSError, UnicodeError, ValueError):
        raise RuntimeError("Remote Auth boot authorization is unavailable or malformed.") from None
    require(raw == state_module._canonical(current_authorization) and
            current_authorization == evidence["bootAuthorization"],
            "Remote Auth boot authorization changed before reconciliation.")
    require(current_authorization["candidate"] == candidate and
            current_authorization["preparation"] == spec and
            current_authorization["production"] is request["production"],
            "Remote Auth boot authorization differs from the exact candidate.")
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        boot_started = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    except (OSError, AttributeError):
        raise RuntimeError("Trusted host boot identity is unavailable.") from None
    require(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id) is not None
            and boot_id != current_authorization["authorizedBootId"]
            and boot_id != current_authorization["lastAttemptBootId"],
            "Remote Auth boot reconciliation is not eligible on this boot.")
    state = store.inspect()
    require(state["phase"] == "serving" and state["pending"] is None
            and not state["holdReasons"],
            "Only committed serving scopes without HOLD can auto-resume.")
    original_public = state.get("publicIngress")
    want_public = (isinstance(evidence.get("publicIntent"), dict)
                   and isinstance(evidence.get("provider"), dict))
    if want_public:
        require(isinstance(original_public, dict)
                and original_public.get("exposure") == "open"
                and isinstance(original_public.get("binding"), dict),
                "Committed public exposure changed before boot reconciliation.")
    if request["production"]:
        require(recovery_review_sha is not None and
                state["lastResult"]["evidence"].get("productionRecoveryReviewSha256") == recovery_review_sha,
                "Committed Production recovery review differs from boot authorization.")
    plan, names, paths, roots, tls, prior = protected_inputs(store, candidate, spec, state)
    app_id, proxy_id = prior["appContainerId"], prior["caddyContainerId"]
    observe_pair(candidate, spec, plan, names, paths, roots, tls, prior,
                 mode="remote-serve", app_running=False, proxy_running=False)
    for cid in (app_id, proxy_id):
        item = inspect_one("container", cid)
        container = item.get("State", {})
        try:
            finished = datetime.fromisoformat(container["FinishedAt"].replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("Remote Auth container exit time is unavailable.") from None
        require(container.get("Status") == "exited" and finished < boot_started,
                "Remote Auth containers did not both exit before this host boot.")
    attempted = {**current_authorization, "lastAttemptBootId": boot_id}
    temporary = boot_root / ("." + auth_path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        out_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(out_fd, "wb") as stream:
            stream.write(state_module._canonical(attempted))
            stream.flush()
            os.fsync(stream.fileno())
        current = os.stat(auth_path, follow_symlinks=False)
        require((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino),
                "Remote Auth boot authorization changed before recording this attempt.")
        os.replace(temporary, auth_path)
        directory_fd = os.open(boot_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise RuntimeError("Remote Auth boot attempt could not be recorded safely.") from exc
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    private_transition(store, candidate, "reconcile-stop", spec)
    private_transition(store, candidate, "resume", spec)
    if want_public:
        protected_public_transition(store, candidate, "public-reactivate", spec,
                                    evidence["publicIntent"], evidence["provider"])
    recovered = store.inspect()
    public = recovered.get("publicIngress")
    return {
        "operation": "boot-reconcile",
        "phase": recovered["phase"],
        "publicExposure": public["exposure"] if isinstance(public, dict) else "not-configured",
    }

candidate = request["candidate"]
require(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", candidate["appSlug"]) is not None
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", candidate["environment"]) is not None,
        "Remote Auth application scope is malformed.")
lock_root = request["lockRoot"]
protected_root = request["protectedRoot"]
operation = request["operation"]
public_payload = ((request.get("evidence") or {}).get("preparation") or {}).get("publicIngress")
public_plan = public_module.ProtectedPublicPlan.from_payload(public_payload) if public_payload is not None else None
active_scope_link = None
if public_plan is not None:
    public_plan.verify_candidate(candidate)
production_binding = candidate.get("productionBinding")
if request["production"] is True:
    require(request["nonProduction"] is False and candidate["environment"] != "disposable",
            "Exact exclusive Production classification required.")
    state_module.validate_production_binding(production_binding)
    if operation == "boot-reconcile":
        require(request["authorization"] == "" and request["routeAuthorization"] == "",
                "Boot recovery cannot use interactive Production or route authority.")
    else:
        inputs = request.get("evidence") or {}
        state_module.validate_production_authority(
            operation, request["authorization"], request["routeAuthorization"],
            "public-reactivate" if operation == "rollout" and "publicIntent" in inputs else inputs.get("publicAction"))
else:
    require(production_binding is None and request["authorization"] == "" and request["routeAuthorization"] == "",
            "Production custody requires explicit Production mode.")
    require(operation == "inspect" or
            (request["nonProduction"] is True and
             re.search(r"(?:^|-)(?:prod|production)(?:-|$)", candidate["environment"]) is None),
            "An explicit trusted non-Production environment is required.")
locks = []
try:
    if operation == "reserve" or public_plan is not None:
        locks.append(("project-forge-platform.lock", *acquire_lock(
            lock_root, "project-forge-platform.lock")))
    if public_plan is not None:
        scope_lock = "project-forge-cloudflare-" + public_plan.scope + ".lock"
        locks.append((scope_lock, *acquire_lock(lock_root, scope_lock)))
    app_lock_name = f'project-forge-app-{candidate["appSlug"]}--{candidate["environment"]}.lock'
    locks.append((app_lock_name, *acquire_lock(lock_root, app_lock_name)))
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
        production_binding=production_binding,
        protected_root=protected_root,
        owner_uid=owner_uid,
        owner_gid=owner_gid,
    )
    if operation == "reserve":
        # The platform/app locks are held. Reject an existing exclusion
        # before locked(create=True) can leave an incomplete owner directory.
        store.require_fresh_reservation()
    with store.locked(create=operation == "reserve", shared=operation == "inspect"):
        if operation == "boot-reconcile" and request["production"]:
            recovery_review_sha = state_module.validate_production_recovery_review(
                request["evidence"]["productionRecoveryReview"], candidate,
                request["evidence"]["preparation"])
        else:
            recovery_review_sha = state_module.production_recovery_admission(
                operation, request["production"], request.get("evidence") or {}, candidate)
        if public_plan is not None and operation not in ("observe", "select", "recover-stop", "public-reconcile", "public-rollback", "public-abort-preview", "public-abort-apply", "public-reconcile-link", "public-cleanup-link", "connector-reconcile-plan", "connector-cleanup-link", "connector-recover-stop", "rollout-prepare", "rollout", "rollout-recover-prepare", "rollout-recover"):
            scope_module.guard_scope(public_plan.scope, public_route_root(), owner_root=store.owner_root)
        if operation == "reserve":
            result = store.reserve()
        elif operation == "prepare":
            result = prepare_fresh(store, candidate, request["evidence"]["preparation"],
                                   request["evidence"].get("inputs"))
        elif operation == "inspect":
            result = store.inspect()
        elif operation in ("rollout-prepare", "rollout"):
            result = protected_rollout_host(store, candidate, request["evidence"]["preparation"],
                                            request["evidence"], apply=operation == "rollout")
        elif operation in ("rollout-recover-prepare", "rollout-recover"):
            result = rollout_recovery_host(store, candidate, request["evidence"]["preparation"],
                                           request["evidence"], apply=operation == "rollout-recover")
        elif operation == "boot-reconcile":
            result = boot_reconcile(store, candidate, request["evidence"]["preparation"],
                                    recovery_review_sha)
        elif operation == "recovery-plan":
            result = isolated_recovery_plan(store,candidate,request["evidence"]["preparation"],
                                           request["evidence"]["recoverySelection"])
        elif operation == "recovery-prepare":
            result = isolated_recovery_prepare(store,candidate,request["evidence"]["preparation"],request["evidence"])
        elif operation == "recovery-complete":
            result = isolated_recovery_complete(store,candidate,request["evidence"]["preparation"],request["evidence"])
        elif operation == "recovery-start":
            result = isolated_recovery_start(store,candidate,request["evidence"]["preparation"],request["evidence"])
        elif operation == "recovery-close":
            result = isolated_recovery_close(store,candidate,request["evidence"]["preparation"],request["evidence"])
        elif operation in ("recovery-observe","recovery-stop-only"):
            result = isolated_recovery_observe(store,candidate,request["evidence"]["preparation"],
                                               stop_only=operation=="recovery-stop-only")
        elif operation == "connector-recover-stop":
            result = protected_connector_stop_only(store, candidate, request["evidence"]["preparation"],
                                                   request["evidence"])
        elif operation in ("connector-reconcile-plan", "connector-cleanup-link"):
            result = protected_connector_reconstruct(store, candidate, request["evidence"]["preparation"],
                                                      request["evidence"])
        elif operation in ("connector-maintenance-plan", "connector-maintenance"):
            result = protected_connector_maintenance(store, candidate, request["evidence"]["preparation"],
                                                     request["evidence"])
        elif operation in ("public-reconcile-link", "public-cleanup-link"):
            result = protected_completed_link(store, candidate, request["evidence"]["preparation"],
                request["evidence"]["provider"], request["evidence"]["cleanupAcknowledgement"])
        elif operation in ("public-reconcile", "public-rollback"):
            result = protected_public_reconcile(store, candidate, request["evidence"]["preparation"],
                request["evidence"]["publicIntent"], request["evidence"]["provider"],
                request["evidence"]["publicAction"], rollback=operation == "public-rollback")
        elif operation in ("public-abort-preview", "public-abort-apply"):
            result = protected_public_abort(store, candidate, request["evidence"]["preparation"],
                                            request["evidence"])
        elif operation in public_module.PUBLIC_ACTIONS:
            public_inputs = request["evidence"]
            if "rolloutOperationId" in public_inputs:
                current = store.inspect()
                last = current["lastResult"]
                require(current["phase"] == "serving" and last["action"] == "rollout"
                        and "rolloutRolledBack" not in last
                        and last["operationId"] == public_inputs["rolloutOperationId"]
                        and last["rolloutIntent"]["publicReactivationSha256"] == public_module.digest({
                            "intent": public_inputs["publicIntent"], "provider": public_inputs["provider"]}),
                        "Public reactivation differs from the exact just-committed rollout.")
            if request["production"] and operation != "public-remove":
                current = store.inspect()
                require(recovery_review_sha is not None and current["phase"] == "serving" and
                        current["lastResult"]["evidence"].get("productionRecoveryReviewSha256") == recovery_review_sha,
                        "Production public opening requires the exact committed private serving recovery review.")
            result = protected_public_transition(store, candidate, operation,
                request["evidence"]["preparation"], request["evidence"]["publicIntent"],
                request["evidence"]["provider"])
        else:
            result = private_transition(store, candidate, operation, request["evidence"]["preparation"],
                                        request["evidence"].get("selection"))
        verify_host_identity(candidate)
        is_public_boot = (
            operation == "boot-reconcile"
            and isinstance((request.get("evidence") or {}).get("publicIntent"), dict)
        )
        if (operation not in public_module.PUBLIC_ACTIONS
                and operation not in ("public-reconcile", "public-rollback", "public-abort-preview",
                    "public-abort-apply", "public-reconcile-link", "public-cleanup-link",
                    "connector-maintenance", "connector-reconcile-plan", "connector-cleanup-link")
                and not is_public_boot):
            print(json.dumps(result, sort_keys=True, separators=(",", ":")))
finally:
    for name, root_fd, fd, identity in reversed(locks):
        release_lock(lock_root, name, root_fd, fd, identity)
'''


class RemoteAuthHostDriver:
    """Closed typed private Auth host transitions over the verified SSH transport."""

    def __init__(self, target_name: str, candidate: RemoteAuthCandidate, *,
                 non_production: bool = False, production: bool = False,
                 production_recovery_review: dict[str, Any] | None = None) -> None:
        self.target_name = target_name
        self.candidate = candidate
        self.non_production = non_production is True
        self.production = production is True
        if self.production:
            if self.non_production or candidate.production_binding is None or candidate.production_target != target_name:
                raise DeploymentKitError("Exact exclusive Production target and binding required.")
        elif candidate.production_binding is not None:
            raise DeploymentKitError("Production custody requires explicit Production mode.")
        if production_recovery_review is not None and not self.production:
            raise DeploymentKitError("Production recovery review requires explicit Production mode.")
        self.production_recovery_review = production_recovery_review

    def _recovery_evidence(self, operation, evidence):
        # A driver may retain a review while inspecting or closing; never
        # send that input to an unrelated host operation.
        if self.production_recovery_review is None or operation not in PRODUCTION_RECOVERY_ACTIONS | {"observe"}:
            return evidence
        return {**evidence, "productionRecoveryReview": self.production_recovery_review}

    def _require_app_authority(self, authorization: str) -> None:
        expected = PRODUCTION_AUTHORIZATION if self.production else "[APP DEPLOY WRITE]"
        if authorization != expected:
            raise DeploymentKitError("Exact reviewed application lifecycle authorization is required.")

    def _production_render_args(self, authorization="", route_authorization=""):
        return ({"production": True, "authorization": authorization, "route_authorization": route_authorization}
                if self.production else {})

    def _require_private_scope(self) -> None:
        if self.production:
            if production_topology_binding(self.target_name, self.candidate, Path.cwd()) != self.candidate.production_binding:
                raise DeploymentKitError("Reviewed Production topology changed; refuse admission.")
            return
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
        self._require_app_authority(authorization)
        return self._run("reserve", **({"authorization": authorization} if self.production else {}))

    def prepare(self, preparation: RemoteAuthPreparation, *, authorization: str,
                inputs: RemoteAuthPrivateInputs | None = None) -> dict[str, Any]:
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        evidence = {"preparation": preparation.as_payload()}
        if preparation.runtime is not None:
            if inputs is None:
                raise DeploymentKitError("Exact reviewed private runtime inputs required for preparation.")
            evidence["inputs"] = inputs.payload(preparation.runtime)
        elif inputs is not None:
            raise DeploymentKitError("Preparation-only specification cannot accept private runtime inputs.")
        return self._run("prepare", evidence=evidence,
                         **({"authorization": authorization} if self.production else {}))

    def transition(self, preparation: RemoteAuthPreparation, action: str, *,
                   authorization: str, selection: dict[str, Any] | None = None,
                   operation_id: str | None = None) -> dict[str, Any]:
        self._require_app_authority(authorization)
        if action not in {"capture-start", "arm", "capture-stop", "select", "enroll", "serve",
                          "stop", "reconcile-stop", "resume", "rotate", "backup", "recover-stop"}:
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
            if action == "arm":
                if (receipt is not None and receipt["state"] != "stopped"
                        and (receipt["state"] != "ready"
                             or not tunnel.control(directory, receipt, "check"))):
                    raise DeploymentKitError(
                        "Exact private Auth forward is uncertain; inspect it before arming."
                    )
            elif receipt is not None and receipt["state"] != "stopped":
                raise DeploymentKitError(
                    "Close the exact private Auth forward before this lifecycle operation."
                )
            return self._run(action, evidence=evidence, operation_id=operation_id,
                             **({"authorization": authorization} if self.production else {}))

    def _rollout_successor(self, preparation: RemoteAuthPreparation, publication: dict[str, Any],
                           successor_review: dict[str, Any] | None) -> dict[str, Any]:
        from .image_transfer import inspect_local_registry_image
        from .release_reconciliation import verify_registry_manifest
        from .remote_auth_state import rollout_schema_capability

        preparation.validate_candidate(self.candidate)
        if (publication.get("projectRepository") != self.candidate.owner_repo
                or publication.get("appSlug") != self.candidate.app_slug
                or publication.get("publisherRecord") != "matched"):
            raise DeploymentKitError("Publication does not match the protected Project and app.")
        image = publication["registryImage"]
        inspected = inspect_local_registry_image(image)
        config = verify_registry_manifest(image, publication["recordedLocalImageId"])
        # Classic stores report the config digest as the image ID, containerd stores the manifest
        # digest. Pin the one this engine reports; later stages compare only that exact ID.
        image_id = inspected["Id"]
        if image_id not in (config, image.rsplit("@", 1)[1]):
            raise DeploymentKitError("Workstation image ID matches neither the verified config nor manifest.")
        capability = rollout_schema_capability(inspected, image, image_id.removeprefix("sha256:"))
        return {"imageReference": image, "imageConfigIdSha256": image_id.removeprefix("sha256:"),
                "productionRecoveryReview": successor_review, "schemaCapability": capability,
                "migrationMountsSupported": not (set(inspected["Config"].get("Volumes") or {}) - {"/data"})}

    def rollout_prepare(self, preparation: RemoteAuthPreparation, publication: dict[str, Any], *,
                        successor_review: dict[str, Any] | None, backup: bool, backup_window: str | None,
                        api_token: str = "", preplan_freeze: str = "") -> tuple[dict, dict, dict | None]:
        from .cloudflare_ingress import (
            cloudflare_api, cloudflare_ingress_status, protected_provider_intent,
            protected_provider_freeze_acknowledgement, review_protected_provider_plan,
        )

        inputs = {"preparation": preparation.as_payload(),
                  "successor": self._rollout_successor(preparation, publication, successor_review),
                  "backup": backup, "backupWindow": backup_window}
        reviewed = None
        current = self.inspect()
        route = preparation.public_ingress
        public = current.get("publicIngress")
        if isinstance(public, dict) and public["exposure"] == "open":
            if route is None or public["plan"] != route.as_payload() or not api_token:
                raise DeploymentKitError("Exact existing public route and provider access are required.")
            host = cloudflare_ingress_status(self.target_name, route.scope)
            provider = public["binding"]
            if any(host.get(key) != provider[key] for key in ("accountId", "zoneId", "tunnelId")):
                raise DeploymentKitError("Public provider differs from committed rollout custody.")
            config = cloudflare_api.get_tunnel_configuration(api_token, provider["accountId"], provider["tunnelId"])
            dns = cloudflare_api.list_dns_records(api_token, provider["zoneId"], name=route.authority)
            reviewed = review_protected_provider_plan(route, host, "public-reactivate", provider,
                                                     config, dns, preplan_freeze=preplan_freeze)
            inputs.update(publicIntent=protected_provider_intent(
                reviewed, route, host, "public-reactivate", provider, config, dns,
                freeze_ack=protected_provider_freeze_acknowledgement(reviewed)), provider=reviewed["provider"])
        host_plan = self._run("rollout-prepare", evidence=inputs)
        if host_plan.get("rolloutIntent", {}).get("sequence") != current["sequence"]:
            raise DeploymentKitError("Protected owner changed while preparing the rollout.")
        return host_plan, inputs, reviewed

    def rollout_apply(self, preparation: RemoteAuthPreparation, host_plan: dict[str, Any],
                      inputs: dict[str, Any], reviewed_public: dict[str, Any] | None, *,
                      write_authorization: str, authorization: str, route_authorization: str = "",
                      api_token: str = "", on_commit: Callable[[dict[str, str]], None] | None = None) -> dict[str, Any]:
        from .cloudflare_ingress import protected_provider_freeze_acknowledgement
        from .image_transfer import transfer_image

        self._require_app_authority(authorization)
        restore_public = host_plan["rolloutIntent"]["restorePublic"]
        if (write_authorization != ("[PRODUCTION WRITE]" if self.production else "[APP DEPLOY WRITE]")
                or route_authorization != ("[PUBLIC INGRESS ROUTE WRITE]" if restore_public else "")
                or restore_public != (reviewed_public is not None)):
            raise DeploymentKitError("The exact reviewed rollout and route authorities are required.")
        successor = inputs["successor"]
        intent = host_plan["rolloutIntent"]
        expected_id = "sha256:" + successor["imageConfigIdSha256"]
        successor_candidate = RemoteAuthCandidate.from_payload({**self.candidate.as_payload(), **intent["successor"]})
        driver = RemoteAuthHostDriver(self.target_name, successor_candidate, non_production=self.non_production,
            production=self.production, production_recovery_review=successor["productionRecoveryReview"])
        args = {**inputs, "expectedState": host_plan["expectedState"], "writeAuthorization": write_authorization}
        if restore_public and not self.production:
            args["publicWriteAuthorization"] = route_authorization
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close the exact private Auth forward before rollout.")
            reviewed_now = self._run("rollout-prepare", evidence=inputs)
            if reviewed_now != host_plan:
                raise DeploymentKitError("The exact reviewed host plan changed before image transfer.")
            transferred = transfer_image(self.target_name, successor["imageReference"])
            if (transferred.get("registryDigest") != successor["imageReference"]
                    or transferred.get("remoteImageId") != expected_id):
                raise DeploymentKitError("Transferred image differs from the reviewed release.")
            try:
                result = self._run("rollout", evidence=args,
                                   authorization=authorization if self.production else "",
                                   route_authorization=route_authorization if self.production else "")
            except DeploymentKitError as error:
                # An SSH acknowledgement can disappear after the atomic release commit.
                # The successor has to prove this exact transition, not just that it is serving.
                try:
                    result = driver.inspect()
                except DeploymentKitError:
                    try:
                        last = self.inspect().get("lastResult") or {}
                    except DeploymentKitError:
                        raise error from None
                    if last.get("rolloutRolledBack") is True and last.get("rolloutIntent") == intent:
                        raise DeploymentKitError(
                            "Rollout failed before successor admission. The predecessor was restored with "
                            "public traffic closed; correct the successor and prepare a new rollout.") from None
                    raise error from None
            last = result.get("lastResult") or {}
            if (result.get("phase") != "serving" or last.get("action") != "rollout" or "rolloutRolledBack" in last
                    or last.get("rolloutIntent") != intent or last.get("sequence") != intent["sequence"] + 1):
                raise DeploymentKitError("The host did not return the exact committed rollout.")
            if on_commit is not None:
                try:
                    on_commit(intent["successor"])
                except (DeploymentKitError, OSError, ValueError) as error:
                    raise DeploymentKitError(
                        f"Exact successor committed on the host; operator plan update failed for "
                        f"rollout {last['operationId']}. Public reactivation was not attempted. Set the plan's "
                        f"preparation.imageReference to {successor['imageReference']} and its candidate release "
                        f"to {json.dumps(intent['successor'], sort_keys=True)}.") from error
        response = {"phase": "serving", "release": intent["successor"],
                    "operationId": last["operationId"],
                    "publicExposure": (result.get("publicIngress") or {}).get("exposure", "not-configured")}
        if reviewed_public is not None:
            successor_spec = RemoteAuthPreparation.from_payload({
                **preparation.as_payload(), "imageReference": successor["imageReference"]})
            try:
                route_result = driver.public_transition(successor_spec, reviewed_public, api_token=api_token,
                    authorization=authorization if self.production else route_authorization,
                    route_authorization=route_authorization if self.production else "",
                    freeze_ack=protected_provider_freeze_acknowledgement(reviewed_public),
                    rollout_operation_id=response["operationId"])
            except DeploymentKitError as error:
                raise DeploymentKitError(
                    "The successor committed privately but public reactivation failed. Inspect it, then use "
                    "remote-auth public-reconcile or a newly reviewed public-reactivate: " + str(error)) from error
            if (route_result.get("publicIngress") or {}).get("exposure") != "open":
                raise DeploymentKitError("The successor committed privately but public reactivation was not verified.")
            response["publicExposure"] = "open"
        return response

    def rollout_recover_prepare(self, preparation: RemoteAuthPreparation, publication: dict[str, Any], *,
                                operation_id: str, successor_review: dict[str, Any] | None,
                                backup_window: str | None, record_policy: dict[str, Any] | None = None,
                                ) -> tuple[dict, dict]:
        inputs = {"preparation": preparation.as_payload(),
                  "successor": self._rollout_successor(preparation, publication, successor_review),
                  "recordPolicy": record_policy, "backupWindow": backup_window}
        return self._run("rollout-recover-prepare", evidence=inputs, operation_id=operation_id), inputs

    def rollout_recover_apply(self, host_plan: dict[str, Any], inputs: dict[str, Any], *,
                              write_authorization: str, authorization: str,
                              on_commit: Callable[[dict[str, str]], None] | None = None) -> dict[str, Any]:
        from .image_transfer import transfer_image

        self._require_app_authority(authorization)
        if write_authorization != ("[PRODUCTION WRITE]" if self.production else "[APP DEPLOY WRITE]"):
            raise DeploymentKitError("The exact reviewed rollout write authority is required.")
        successor = inputs["successor"]
        operation_id = host_plan["heldOperationId"]
        release = host_plan["recovery"]["successor"]
        successor_candidate = RemoteAuthCandidate.from_payload({**self.candidate.as_payload(), **release})
        driver = RemoteAuthHostDriver(self.target_name, successor_candidate, non_production=self.non_production,
            production=self.production, production_recovery_review=successor["productionRecoveryReview"])

        def committed(state: dict) -> bool:
            last = state.get("lastResult") or {}
            return (state.get("phase") == "serving" and last.get("action") == "rollout"
                    and last.get("operationId") == operation_id
                    and (last.get("rolloutRecovery") or {}).get("successor") == release)

        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close the exact private Auth forward before recovery.")
            if self._run("rollout-recover-prepare", evidence=inputs, operation_id=operation_id) != host_plan:
                raise DeploymentKitError("The exact reviewed recovery plan changed before image transfer.")
            transferred = transfer_image(self.target_name, successor["imageReference"])
            if (transferred.get("registryDigest") != successor["imageReference"]
                    or transferred.get("remoteImageId") != "sha256:" + successor["imageConfigIdSha256"]):
                raise DeploymentKitError("Transferred image differs from the reviewed release.")
            try:
                result = self._run("rollout-recover", operation_id=operation_id,
                                   evidence={**inputs, "expectedState": host_plan["expectedState"],
                                             "writeAuthorization": write_authorization},
                                   authorization=authorization if self.production else "")
            except DeploymentKitError as error:
                try:
                    result = driver.inspect()
                except DeploymentKitError:
                    raise error from None
                if not committed(result):
                    raise error from None
            if not committed(result):
                raise DeploymentKitError("The host did not return the exact recovered rollout.")
            if on_commit is not None:
                try:
                    on_commit(release)
                except (DeploymentKitError, OSError, ValueError) as error:
                    raise DeploymentKitError(
                        f"Recovery successor committed on the host; operator plan update failed for rollout "
                        f"{operation_id}. Set the plan's preparation.imageReference to "
                        f"{successor['imageReference']} and its candidate release to "
                        f"{json.dumps(release, sort_keys=True)}.") from error
        return {"phase": "serving", "release": release, "operationId": operation_id,
                "publicExposure": (result.get("publicIngress") or {}).get("exposure", "not-configured")}

    def isolated_recovery_plan(self, preparation, selection):
        preparation.validate_candidate(self.candidate)
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close exact source private forward before isolated recovery review.")
            return self._run("recovery-plan",evidence={"preparation":preparation.as_payload(),
                                                      "recoverySelection":selection})

    def isolated_recovery_prepare(self, preparation, reviewed, *, authorization, restore_authorization):
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if self.production or restore_authorization!=isolated_recovery_authorization(reviewed):
            raise DeploymentKitError("Exact private non-Production isolated recovery authorization required.")
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close exact source private forward before isolated recovery.")
            return self._run("recovery-prepare",evidence={"preparation":preparation.as_payload(),
                "recoveryIntent":reviewed,"restoreAuthorization":restore_authorization})

    def isolated_recovery_complete(self, preparation, reviewed, *, operation_id, completion_sha256,
                                   authorization, restore_authorization):
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if self.production or restore_authorization!=isolated_completion_authorization(operation_id,reviewed,completion_sha256):
            raise DeploymentKitError("Exact reviewed completion authorization required.")
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close exact source private forward before isolated recovery completion.")
            return self._run("recovery-complete",operation_id=operation_id,evidence={
                "preparation":preparation.as_payload(),"recoveryIntent":reviewed,
                "completionSha256":completion_sha256,"restoreAuthorization":restore_authorization})

    def isolated_recovery_runtime(self, preparation, action, *, operation_id, review_sha256,
                                  authorization, restore_authorization, synthetic_provider=None):
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if (self.production or action not in ("recovery-start","recovery-close") or
                (action=="recovery-close" and synthetic_provider is not None) or
                restore_authorization!=isolated_runtime_authorization(operation_id,action,review_sha256,synthetic_provider)):
            raise DeploymentKitError("Exact reviewed isolated runtime authorization required.")
        evidence={"preparation":preparation.as_payload(),"reviewSha256":review_sha256,
                  "restoreAuthorization":restore_authorization}
        if action=="recovery-start": evidence["syntheticProvider"]=synthetic_provider
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close exact source private forward before isolated runtime operation.")
            return self._run(action,operation_id=operation_id,evidence=evidence)

    def isolated_recovery_observe(self, preparation, *, operation_id):
        preparation.validate_candidate(self.candidate)
        return self._run("recovery-observe",operation_id=operation_id,
                         evidence={"preparation":preparation.as_payload()})

    def isolated_recovery_stop_only(self, preparation, *, operation_id, authorization, restore_authorization):
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if self.production or restore_authorization!=ISOLATED_RECOVERY_WRITE+" stop="+operation_id:
            raise DeploymentKitError("Exact isolated recovery stop-only authorization required.")
        return self._run("recovery-stop-only",operation_id=operation_id,evidence={
            "preparation":preparation.as_payload(),"restoreAuthorization":restore_authorization})

    def _connector_provider_snapshot(self, preparation, api_token):
        from .cloudflare_ingress import (cloudflare_ingress_status, cloudflare_api,
            protected_public_route_delta, protected_public_dns)
        from .remote_auth_public import digest
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        if not self.production or route is None or not isinstance(api_token, str) or not api_token.strip():
            raise DeploymentKitError("Exact Production public custody and local provider credential required.")
        state = self.inspect()
        record = state.get("publicIngress")
        if (state.get("phase") not in ("stopped", "enrolled-stopped") or not isinstance(record, dict)
                or record["plan"] != route.as_payload()
                or record["exposure"] not in ("unconfigured", "configured-closed")):
            raise DeploymentKitError("Exact committed closed Production owner required.")
        host = cloudflare_ingress_status(self.target_name, route.scope)
        if host.get("scope") != route.scope or host.get("state") != "ready" or host.get("authenticatedOrigin") is not True:
            raise DeploymentKitError("Exact managed authenticated connector required.")
        provider = {key: host[key] for key in ("accountId", "zoneId", "tunnelId")}
        config = cloudflare_api.get_tunnel_configuration(api_token, provider["accountId"], provider["tunnelId"])
        records = cloudflare_api.list_dns_records(api_token, provider["zoneId"], name=route.authority)
        # Validate exact binding or exact absence. Never apply the returned delta.
        protected_public_route_delta(config, route,
            "public-activate" if record["binding"] is None else "public-reactivate", record["binding"])
        dns = protected_public_dns(records, route, host, binding=record["binding"])
        return provider, digest({"config": config, "dns": dns})

    def connector_maintenance_plan(self, preparation, *, api_token, preplan_freeze):
        from .cloudflare_ingress import _required_preplan_change_freeze_acknowledgement
        from .remote_auth_public import connector_freeze_acknowledgement
        route = preparation.public_ingress
        if not self.production or route is None or preplan_freeze != _required_preplan_change_freeze_acknowledgement(route.scope):
            raise DeploymentKitError("Exact scope freeze required before connector planning.")
        provider, provider_sha = self._connector_provider_snapshot(preparation, api_token)
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close the exact private Auth forward before connector maintenance.")
            facts = self._run("connector-maintenance-plan", evidence={"preparation": preparation.as_payload(),
                "provider": provider, "providerStateSha256": provider_sha})
        if self._connector_provider_snapshot(preparation, api_token) != (provider, provider_sha):
            raise DeploymentKitError("Provider observations changed during connector planning.")
        return {"schemaVersion": 1, "provider": provider, "facts": facts,
                "freezeAcknowledgement": connector_freeze_acknowledgement(
                    self.candidate.as_payload(), preparation.as_payload(), provider, facts)}

    def connector_maintenance(self, preparation, reviewed, *, api_token, authorization,
                              host_authorization, freeze_ack, successor_plan: Path):
        # Internal typed workflow pending full interruption qualification and
        # operator CLI exposure; never an implicit generic connector upgrade.
        from .remote_auth_public import digest, _validate_connector_facts, connector_freeze_acknowledgement
        self._require_private_scope()
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if (not self.production or preparation.public_ingress is None or
                host_authorization != "[HOST PUBLIC INGRESS WRITE]" or
                not isinstance(reviewed, dict) or set(reviewed) !=
                {"schemaVersion", "provider", "facts", "freezeAcknowledgement"} or reviewed["schemaVersion"] != 1
                or os.path.lexists(successor_plan)):
            raise DeploymentKitError("Exact reviewed connector maintenance and unused private successor plan required.")
        facts, provider = reviewed["facts"], reviewed["provider"]
        _validate_connector_facts(facts)
        if (freeze_ack != reviewed["freezeAcknowledgement"] or freeze_ack != connector_freeze_acknowledgement(
                self.candidate.as_payload(), preparation.as_payload(), provider, facts)):
            raise DeploymentKitError("Exact reviewed connector maintenance freeze required.")
        provider_sha = facts["providerStateSha256"]
        if self._connector_provider_snapshot(preparation, api_token) != (provider, provider_sha):
            raise DeploymentKitError("Reviewed provider state changed before connector maintenance.")
        program = render_remote_state_program("connector-maintenance", self.candidate, evidence={
            "preparation": preparation.as_payload(), "provider": provider, "providerStateSha256": provider_sha,
            "connectorFacts": facts, "hostAuthorization": host_authorization,
            "freezeAcknowledgement": freeze_ack}, **self._production_render_args(authorization))

        def observe_provider_under_holder(client, replaced):
            from .cloudflare_ingress import cloudflare_api
            expected = {"facts": facts, "replaced": replaced}
            if client.exchange("check", step="finish", effect="read") != expected:
                raise DeploymentKitError("Connector holder observations changed.")
            config = cloudflare_api.get_tunnel_configuration(api_token, provider["accountId"], provider["tunnelId"])
            if client.exchange("check", step="finish", effect="read") != expected:
                raise DeploymentKitError("Connector holder observations changed after provider read.")
            records = cloudflare_api.list_dns_records(api_token, provider["zoneId"], name=preparation.public_ingress.authority)
            if len(records) > 1 or digest({"config": config, "dns": records[0] if records else None}) != provider_sha:
                raise DeploymentKitError("Provider state differs from exact reviewed connector snapshot.")
            if client.exchange("check", step="finish", effect="read") != expected:
                raise DeploymentKitError("Connector holder observations changed after DNS read.")

        def execute(client):
            observe_provider_under_holder(client, False)
            result = client.exchange("connector-replace", binding={"providerStateSha256": provider_sha})
            if result.get("started") is not True:
                raise DeploymentKitError("Exact connector replacement was not acknowledged.")
            observe_provider_under_holder(client, True)
            committed = client.exchange("finish", binding={"providerStateSha256": provider_sha})
            if (committed.get("successor") != result.get("successor")
                    or committed.get("operationId") != client.operation_id):
                raise DeploymentKitError("Connector commit acknowledgement differs; inspect custody.")
            return committed

        result = self._public_session(program, execute)
        updated = {**preparation.as_payload(), "publicIngress": result["successor"]}
        new_spec = RemoteAuthPreparation.from_payload(updated)
        new_candidate = RemoteAuthCandidate.from_payload({**self.candidate.as_payload(),
                                                          "specSha256": result["specSha256"]})
        new_spec.validate_candidate(new_candidate)
        _write_private_provider_plan(successor_plan, {"target": self.target_name,
            "candidate": new_candidate.as_payload(), "preparation": updated})
        return {"operationId": result["operationId"], "phase": result["phase"],
                "successorPlan": str(successor_plan), "publicExposure": "closed"}

    def connector_recover_stop(self, preparation, *, operation_id, authorization, host_authorization):
        # Closure uses original durable Production scope; never reclassify
        # through a changed current topology. _run still verifies transport,
        # exact role, owner/reservation, spec and host/daemon on the host.
        self._require_app_authority(authorization)
        preparation.validate_candidate(self.candidate)
        if not self.production or preparation.public_ingress is None or host_authorization != "[HOST PUBLIC INGRESS WRITE]":
            raise DeploymentKitError("Exact Production and host ingress stop-only authority required.")
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(
                directory, "Close the exact private Auth forward before connector stop-only recovery."
            )
            return self._run("connector-recover-stop", operation_id=operation_id,
                evidence={"preparation": preparation.as_payload(), "hostAuthorization": host_authorization},
                authorization=authorization)

    def connector_reconcile_plan(self, preparation, reviewed, *, operation_id, api_token,
                                 freeze_ack, successor_plan: Path | None = None,
                                 cleanup_ack="", authorization=""):
        """Reconstruct only an exact committed successor; no repeat effects."""
        from .remote_auth_public import digest, _validate_connector_facts, connector_freeze_acknowledgement
        from .cloudflare_ingress import cloudflare_api
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        action = "connector-cleanup-link" if cleanup_ack else "connector-reconcile-plan"
        validate_production_authority(action, authorization)
        if (not self.production or preparation.public_ingress is None
                or not isinstance(api_token, str) or not api_token.strip()
                or not isinstance(reviewed, dict) or set(reviewed) !=
                    {"schemaVersion", "provider", "facts", "freezeAcknowledgement"}
                or reviewed["schemaVersion"] != 1
                or (successor_plan is not None and os.path.lexists(successor_plan))
                or (cleanup_ack and successor_plan is not None)):
            raise DeploymentKitError("Exact original connector review and unused private successor path required.")
        provider, facts = reviewed["provider"], reviewed["facts"]
        _validate_connector_facts(facts)
        if (freeze_ack != reviewed["freezeAcknowledgement"] or freeze_ack != connector_freeze_acknowledgement(
                self.candidate.as_payload(), preparation.as_payload(), provider, facts)):
            raise DeploymentKitError("Exact original reviewed scope freeze required.")
        provider_sha = facts["providerStateSha256"]
        program = render_remote_state_program(action, self.candidate, operation_id=operation_id,
            evidence={"preparation": preparation.as_payload(), "provider": provider,
                      "providerStateSha256": provider_sha, "connectorFacts": facts,
                      "freezeAcknowledgement": freeze_ack, "cleanupAcknowledgement": cleanup_ack},
            **self._production_render_args(authorization))
        def execute(client):
            if client.operation_id != operation_id:
                raise DeploymentKitError("Connector reconstruction operation changed.")
            initial = client.exchange("check", step="finish", effect="read")
            if initial.get("operationId") != operation_id or initial.get("facts") != facts:
                raise DeploymentKitError("Exact committed connector observations required.")
            config = cloudflare_api.get_tunnel_configuration(api_token, provider["accountId"], provider["tunnelId"])
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Committed connector observation changed.")
            records = cloudflare_api.list_dns_records(api_token, provider["zoneId"], name=preparation.public_ingress.authority)
            if len(records) > 1 or digest({"config": config, "dns": records[0] if records else None}) != provider_sha:
                raise DeploymentKitError("Exact reviewed provider snapshot changed.")
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Committed connector observation changed.")
            if cleanup_ack and (initial.get("scopeLink") is None or cleanup_ack != cleanup_acknowledgement(initial)):
                raise DeploymentKitError("Exact reviewed connector marker cleanup required.")
            result = client.exchange("finish", binding={"providerStateSha256": provider_sha})
            if result != ({**initial, "scopeLink": None} if cleanup_ack else initial):
                raise DeploymentKitError("Connector reconstruction receipt changed.")
            return result
        result = self._public_session(program, execute)
        updated = {**preparation.as_payload(), "publicIngress": result["successor"]}
        new_spec = RemoteAuthPreparation.from_payload(updated)
        new_candidate = RemoteAuthCandidate.from_payload({**self.candidate.as_payload(),
                                                          "specSha256": result["specSha256"]})
        new_spec.validate_candidate(new_candidate)
        if successor_plan is not None:
            _write_private_provider_plan(successor_plan, {"target": self.target_name,
                "candidate": new_candidate.as_payload(), "preparation": updated})
        return {"operationId": operation_id, "successorPlan": str(successor_plan) if successor_plan else None,
                "publicExposure": "closed", "scopeLink": "present" if result["scopeLink"] else "absent",
                "cleanupAcknowledgement": cleanup_acknowledgement(result) if result["scopeLink"] else None}

    def public_plan(self, preparation: RemoteAuthPreparation, action: str, *,
                    api_token: str, preplan_freeze: str) -> dict[str, Any]:
        """Collect a private review subject; no provider or host mutation."""
        from .cloudflare_ingress import (
            cloudflare_ingress_status, review_protected_provider_plan, cloudflare_api,
            _required_preplan_change_freeze_acknowledgement,
        )
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        if (route is None or action not in PUBLIC_ACTIONS or
                preplan_freeze != _required_preplan_change_freeze_acknowledgement(route.scope) or
                not isinstance(api_token, str) or not api_token.strip()):
            raise DeploymentKitError("Exact public opt-in and active scope freeze required before planning.")
        state = self.inspect()
        record = state.get("publicIngress")
        expected = "unconfigured" if action == "public-activate" else "configured-closed"
        if (state.get("phase") not in (("serving", "stopped") if action == "public-remove" else ("serving",))
                or not isinstance(record, dict) or record["plan"] != route.as_payload()
                or record["exposure"] != expected):
            raise DeploymentKitError("Exact committed closed public state required for planning.")
        observation = self.observe(preparation)
        if (observation.get("phase") != state["phase"] or observation.get("publicExposure") != expected
                or (action != "public-remove" and observation.get("admitted") is not True)):
            raise DeploymentKitError("Exact current closed runtime admission required for planning.")
        host = cloudflare_ingress_status(self.target_name, route.scope)
        # Check the ready scope and exact committed provider IDs before GET.
        if (host.get("scope") != route.scope or host.get("state") != "ready"
                or host.get("authenticatedOrigin") is not True
                or (record["binding"] is not None and any(
                    host.get(key) != record["binding"][key] for key in ("accountId", "zoneId", "tunnelId")))):
            raise DeploymentKitError("Exact authenticated provider scope required for planning.")
        config = cloudflare_api.get_tunnel_configuration(api_token, host["accountId"], host["tunnelId"])
        records = cloudflare_api.list_dns_records(api_token, host["zoneId"], name=route.authority)
        reviewed = review_protected_provider_plan(route, host, action, record["binding"], config,
                                                 records, preplan_freeze=preplan_freeze)
        if (self.observe(preparation) != observation or self.inspect() != state or
                cloudflare_ingress_status(self.target_name, route.scope) != host):
            raise DeploymentKitError("Public planning observations changed; replan.")
        return reviewed

    def public_transition(self, preparation: RemoteAuthPreparation, reviewed: dict[str, Any],
                          *, api_token: str, authorization: str, freeze_ack: str,
                          route_authorization: str = "", rollout_operation_id: str | None = None) -> dict[str, Any]:
        """Internal typed protected operation; no provider token crosses SSH."""
        from .cloudflare_ingress import (
            cloudflare_ingress_status, protected_provider_intent, execute_protected_provider_steps,
            PUBLIC_INGRESS_ROUTE_WRITE_PHRASE, PUBLIC_INGRESS_ROUTE_REMOVE_PHRASE,
        )
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        action = reviewed.get("action")
        if route is None or action not in PUBLIC_ACTIONS:
            raise DeploymentKitError("Exact reviewed protected public route required.")
        if self.production:
            validate_production_authority(action, authorization, route_authorization)
            provider_authorization = route_authorization
        else:
            if route_authorization or authorization != (
                    PUBLIC_INGRESS_ROUTE_REMOVE_PHRASE if action == "public-remove"
                    else PUBLIC_INGRESS_ROUTE_WRITE_PHRASE):
                raise DeploymentKitError("Exact reviewed protected public route authorization required.")
            provider_authorization = authorization
        if not isinstance(api_token, str) or not api_token.strip():
            raise DeploymentKitError("Cloudflare API token is required.")
        host = cloudflare_ingress_status(self.target_name, route.scope)
        dns = reviewed["previousDns"]
        intent = protected_provider_intent(reviewed, route, host, action, reviewed["priorBinding"],
            reviewed["previousConfig"], [] if dns is None else [dns], freeze_ack=freeze_ack)
        inputs = {
            "preparation": preparation.as_payload(), "publicIntent": intent,
            "provider": reviewed["provider"]}
        if rollout_operation_id is not None:
            if action != "public-reactivate":
                raise DeploymentKitError("Only reactivation can continue a committed rollout.")
            inputs["rolloutOperationId"] = rollout_operation_id
        program = render_remote_state_program(action, self.candidate, evidence=self._recovery_evidence(action, inputs),
            non_production=self.non_production,
            **self._production_render_args(authorization, route_authorization))
        def execute(client):
            binding = execute_protected_provider_steps(
                reviewed, route, host, client, api_token=api_token,
                authorization=provider_authorization, freeze_ack=freeze_ack)
            if action != "public-remove":
                if client.exchange("open", binding=binding) != {
                        "opened": True, "planSha256": intent["planSha256"]}:
                    raise DeploymentKitError("Protected local opening was not acknowledged.")
            return client.exchange("finish", binding=binding)
        return self._public_session(program, execute)

    def public_reconcile(self, preparation: RemoteAuthPreparation, reviewed: dict[str, Any],
                         *, operation_id: str, api_token: str, freeze_ack: str,
                         rollback_ack: str = "", authorization: str = "",
                         route_authorization: str = "") -> dict[str, Any]:
        """Observe an interrupted operation or execute an explicitly reviewed reverse delta."""
        from .cloudflare_ingress import (
            cloudflare_ingress_status, protected_provider_intent,
            classify_protected_provider_recovery, cloudflare_api, protected_rollback_delta,
            protected_rollback_acknowledgement, execute_protected_provider_rollback,
        )
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        action = reviewed.get("action")
        if (route is None or action not in PUBLIC_ACTIONS or
                not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                or not isinstance(api_token, str) or not api_token.strip()):
            raise DeploymentKitError("Exact interrupted public operation and private provider inputs required.")
        if self.production:
            validate_production_authority("public-rollback" if rollback_ack else "public-reconcile",
                                          authorization, route_authorization, action)
            provider_authorization = route_authorization
        else:
            if route_authorization or bool(rollback_ack) != bool(authorization):
                raise DeploymentKitError("Rollback requires both exact route authorization and reviewed delta acknowledgement.")
            provider_authorization = authorization
        host = cloudflare_ingress_status(self.target_name, route.scope)
        dns = reviewed["previousDns"]
        intent = protected_provider_intent(reviewed, route, host, action, reviewed["priorBinding"],
            reviewed["previousConfig"], [] if dns is None else [dns], freeze_ack=freeze_ack)
        program = render_remote_state_program("public-rollback" if rollback_ack else "public-reconcile",
            self.candidate, operation_id=operation_id,
            evidence={"preparation": preparation.as_payload(), "publicIntent": intent,
                      "provider": reviewed["provider"], "publicAction": action},
            non_production=self.non_production,
            **self._production_render_args(authorization, route_authorization))

        def execute(client):
            if client.operation_id != operation_id:
                raise DeploymentKitError("Read-only holder differs from the exact pending operation.")
            initial = client.exchange("check", step="finish", effect="read")
            if (initial.get("planSha256") != intent["planSha256"] or
                    initial.get("localExposure") != "closed" or
                    initial.get("scopeLink") not in ("exact", "missing")):
                raise DeploymentKitError("Exact closed-runtime reconciliation observation required.")
            config = cloudflare_api.get_tunnel_configuration(
                api_token, host["accountId"], host["tunnelId"])
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Interrupted holder observation changed.")
            records = cloudflare_api.list_dns_records(api_token, host["zoneId"], name=route.authority)
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Interrupted holder observation changed.")
            classification = classify_protected_provider_recovery(
                reviewed, route, host, initial["pending"], config, records,
                operation_id=operation_id, freeze_ack=freeze_ack)
            if rollback_ack:
                return execute_protected_provider_rollback(reviewed, route, host, client, initial, config, records,
                    api_token=api_token, authorization=provider_authorization, freeze_ack=freeze_ack, rollback_ack=rollback_ack)
            if client.exchange("finish", binding=None) != initial:
                raise DeploymentKitError("Interrupted holder completion observation changed.")
            delta = protected_rollback_delta(classification, initial["pending"]) if initial["scopeLink"] == "exact" else None
            return {**classification, "localExposure": "closed", "scopeLink": initial["scopeLink"],
                    "rollbackDelta": delta, "rollbackAcknowledgement": protected_rollback_acknowledgement(delta) if delta else None}
        return self._public_session(program, execute)

    def public_abort_preview(self, preparation: RemoteAuthPreparation, *, operation_id: str,
                             api_token: str, freeze_ack: str) -> dict[str, Any]:
        return self._public_abort(preparation, operation_id=operation_id, api_token=api_token,
                                  freeze_ack=freeze_ack, apply=False)

    def public_abort_apply(self, preparation: RemoteAuthPreparation, *, operation_id: str,
                           api_token: str, freeze_ack: str, acknowledgement: str,
                           recovery_authorization: str, authorization: str = "",
                           route_authorization: str = "") -> dict[str, Any]:
        return self._public_abort(preparation, operation_id=operation_id, api_token=api_token,
            freeze_ack=freeze_ack, apply=True, acknowledgement=acknowledgement,
            recovery_authorization=recovery_authorization, authorization=authorization,
            route_authorization=route_authorization)

    def _public_abort(self, preparation: RemoteAuthPreparation, *, operation_id: str, api_token: str,
                      freeze_ack: str, apply: bool, acknowledgement: str = "",
                      recovery_authorization: str = "", authorization: str = "",
                      route_authorization: str = "") -> dict[str, Any]:
        from .cloudflare_ingress import (
            cloudflare_ingress_status, cloudflare_api, protected_public_abort_snapshot,
            protected_public_abort_acknowledgement, protected_public_abort_authorization,
            _required_preplan_change_freeze_acknowledgement,
        )
        self._require_private_scope()
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        operation = "public-abort-apply" if apply else "public-abort-preview"
        if (route is None or not isinstance(operation_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                or not isinstance(api_token, str) or not api_token.strip()
                or freeze_ack != _required_preplan_change_freeze_acknowledgement(route.scope)):
            raise DeploymentKitError("Exact interrupted public scope and continuing freeze required.")
        if apply:
            if self.production:
                validate_production_authority(operation, authorization, route_authorization,
                                              "public-reactivate")
            elif authorization or route_authorization:
                raise DeploymentKitError("Unexpected Production authority for non-Production public abort.")
            if (not isinstance(acknowledgement, str) or not acknowledgement
                    or not isinstance(recovery_authorization, str) or not recovery_authorization):
                raise DeploymentKitError("Separate exact public abort acknowledgement and recovery authorization required.")
        elif acknowledgement or recovery_authorization or authorization or route_authorization:
            raise DeploymentKitError("Read-only public abort preview cannot accept apply authority.")
        host = cloudflare_ingress_status(self.target_name, route.scope)
        if (host.get("scope") != route.scope or host.get("state") != "ready"
                or host.get("authenticatedOrigin") is not True):
            raise DeploymentKitError("Exact ready authenticated provider scope required for public abort.")
        provider = {key: host[key] for key in ("accountId", "zoneId", "tunnelId")}
        evidence = {"preparation": preparation.as_payload(), "provider": provider,
                    "publicAction": "public-reactivate", "freezeAcknowledgement": freeze_ack}
        if apply:
            evidence.update(publicAbortAcknowledgement=acknowledgement,
                            publicAbortAuthorization=recovery_authorization)
        program = render_remote_state_program(operation, self.candidate, operation_id=operation_id,
            evidence=evidence, non_production=self.non_production,
            **self._production_render_args(authorization, route_authorization))

        def execute(client):
            if client.operation_id != operation_id:
                raise DeploymentKitError("Public abort holder differs from the exact pending operation.")
            initial = client.exchange("check", step="finish", effect="read")
            config = cloudflare_api.get_tunnel_configuration(
                api_token, provider["accountId"], provider["tunnelId"])
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Public abort holder observation changed after tunnel read.")
            records = cloudflare_api.list_dns_records(api_token, provider["zoneId"], name=route.authority)
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Public abort holder observation changed after DNS read.")
            proof = protected_public_abort_snapshot(route, host, initial["pending"]["publicIntent"],
                initial["record"], config, records, operation_id=operation_id, freeze_ack=freeze_ack)
            proof.update({key: initial[key] for key in (
                "ownerStateSha256", "scopeLinkSha256", "scopeLinkState", "localExposure", "custodySha256")})
            ack = protected_public_abort_acknowledgement(proof)
            recovery = protected_public_abort_authorization(proof)
            if apply:
                if acknowledgement != ack or recovery_authorization != recovery:
                    raise DeploymentKitError("Fresh public abort proof differs from separately acknowledged preview.")
                return client.exchange("abort-apply", proof=proof, acknowledgement=ack)
            result = client.exchange("finish", binding={"proof": proof})
            if (result.get("operationId") != operation_id or result.get("proof") != proof
                    or result.get("acknowledgement") != ack
                    or result.get("recoveryAuthorization") != recovery
                    or result.get("writeAuthorized") is not False):
                raise DeploymentKitError("Public abort preview acknowledgement changed.")
            return result
        return self._public_session(program, execute)

    def public_reconcile_link(self, preparation, reviewed, *, operation_id, api_token,
                              freeze_ack, cleanup_ack="", authorization=""):
        from .cloudflare_ingress import (
            cloudflare_ingress_status, cloudflare_api, verify_committed_protected_provider,
            _required_preplan_change_freeze_acknowledgement, protected_provider_freeze_acknowledgement,
        )
        self._require_private_scope()
        if self.production:
            validate_production_authority("public-cleanup-link" if cleanup_ack else "public-reconcile-link",
                                          authorization)
        elif authorization:
            raise DeploymentKitError("Unexpected marker-only cleanup authorization.")
        preparation.validate_candidate(self.candidate)
        route = preparation.public_ingress
        if (route is None or not isinstance(api_token, str) or not api_token.strip()
                or freeze_ack != (_required_preplan_change_freeze_acknowledgement(route.scope)
                    if reviewed is None else protected_provider_freeze_acknowledgement(reviewed))):
            raise DeploymentKitError("Exact committed route and continuing freeze required.")
        host = cloudflare_ingress_status(self.target_name, route.scope)
        if host.get("scope") != route.scope or host.get("state") != "ready" or host.get("authenticatedOrigin") is not True:
            raise DeploymentKitError("Exact authenticated provider scope required.")
        provider = {key: host[key] for key in ("accountId", "zoneId", "tunnelId")}
        program = render_remote_state_program(
            "public-cleanup-link" if cleanup_ack else "public-reconcile-link",
            self.candidate, operation_id=operation_id,
            evidence={"preparation": preparation.as_payload(), "provider": provider,
                      "cleanupAcknowledgement": cleanup_ack}, non_production=self.non_production,
            **self._production_render_args(authorization))

        def execute(client):
            if client.operation_id != operation_id:
                raise DeploymentKitError("Holder differs from exact committed operation.")
            initial = client.exchange("check", step="finish", effect="read")
            config = cloudflare_api.get_tunnel_configuration(api_token, host["accountId"], host["tunnelId"])
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Committed holder observation changed.")
            records = cloudflare_api.list_dns_records(api_token, host["zoneId"], name=route.authority)
            if client.exchange("check", step="finish", effect="read") != initial:
                raise DeploymentKitError("Committed holder observation changed.")
            provider_proof = verify_committed_protected_provider(
                reviewed, route, host, initial["committed"], initial["record"], config, records,
                freeze_ack=freeze_ack)
            proof = {"local": initial, "providerProof": provider_proof}
            ack = cleanup_acknowledgement(proof)
            if cleanup_ack:
                if cleanup_ack != ack:
                    raise DeploymentKitError("Committed marker proof changed; reconcile again.")
                result = client.exchange("finish", binding=proof)
                if result != {"markerRemoved": True}:
                    raise DeploymentKitError("Exact marker removal not acknowledged.")
                return result
            if client.exchange("finish", binding=None) != initial:
                raise DeploymentKitError("Committed marker reconciliation changed.")
            return {"operationId": operation_id, "marker": initial["link"],
                    "ownerStateSha256": initial["ownerStateSha256"],
                    "providerProof": provider_proof, "cleanupAcknowledgement": ack,
                    "writeAuthorized": False}
        return self._public_session(program, execute)

    def _public_session(self, program, execute):
        profile, fingerprint, peer = self._verified_transport()
        command = tunnel_ssh_args(profile, peer,
            command="sudo -n python3 -c " + shlex.quote(public_session.BOOTSTRAP))
        with tunnel.session_lock(self._forward_scope()) as directory:
            self._require_forward_closed(directory, "Close the exact private Auth forward before public transition.")
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as child:
                def verify_transport():
                    if self.production:
                        self._require_private_scope()
                    current, current_fingerprint = trusted_profile(self.target_name)
                    if current != profile or current_fingerprint != fingerprint or child.poll() not in (None, 0):
                        raise DeploymentKitError("Protected holder transport changed; inspect exact pending custody.")
                channel = public_session.Channel(child.stdout.fileno(), child.stdin.fileno())
                try:
                    verify_transport()
                    public_session.send_program(channel, program)
                    client = public_session.Client(channel, verify_transport)
                    result = execute(client)
                    child.stdin.close()
                    if child.wait(timeout=10) != 0:
                        raise DeploymentKitError("Protected holder exit uncertain; inspect exact custody.")
                    verify_transport()
                    return result
                finally:
                    if not child.stdin.closed:
                        child.stdin.close()
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()

    def inspect(self) -> dict[str, Any]:
        return self._run("inspect")

    def observe(self, preparation: RemoteAuthPreparation) -> dict[str, Any]:
        return self._run("observe", evidence={"preparation": preparation.as_payload()})

    def _forward_scope(self) -> dict[str, Any]:
        return {**tunnel.scope_for(self.target_name, self.candidate.owner_repo, self.candidate.app_slug,
                                  self.candidate.environment, urlsplit(self.candidate.public_origin).port or 443),
                "kind": "remote-auth", "storeId": self.candidate.store_id,
                **({"productionBinding": self.candidate.production_binding} if self.production else {})}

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

    def _require_forward_closed(self, directory: Path, message: str) -> None:
        receipt = self._read_forward(directory)
        if receipt is not None and receipt["state"] != "stopped":
            raise DeploymentKitError(message)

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

    def open_forward(self, preparation: RemoteAuthPreparation, ca_file: Path, *,
                     authorization: str = "", local_port: int | None = None) -> dict[str, Any]:
        if self.production:
            validate_production_authority("forward-open", authorization)
        elif authorization:
            raise DeploymentKitError("Unexpected private forward authorization.")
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
        bind_port = scope["localPort"] if local_port is None else tunnel.scope_for(
            self.target_name, self.candidate.owner_repo, self.candidate.app_slug,
            self.candidate.environment, local_port
        )["localPort"]
        with tunnel.session_lock(scope) as directory:
            existing = self._read_forward(directory)
            if existing is not None and existing["state"] != "stopped":
                raise DeploymentKitError("Existing or uncertain private Auth forward; close it first.")
            if not tunnel.port_available(bind_port):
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
            receipt = {"schema": 1, "scope": scope, "bindPort": bind_port, "token": secrets.token_hex(6),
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
                    "-L", f'127.0.0.1:{bind_port}:127.0.0.1:{binding["remotePort"]}', args[-2],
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
                        observed_health = self._forward_health(bind_port, ca)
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
                if not ready and not tunnel.close_owned(directory, receipt, verify_local_port=False):
                    raise DeploymentKitError("Private forward closure unverified; preserve receipt and inspect.")
            return {"state": "ready-at-observation", "url": self.candidate.public_origin}

    def close_forward(self) -> dict[str, Any]:
        scope = self._forward_scope()
        with tunnel.session_lock(scope) as directory:
            receipt = self._read_forward(directory)
            if receipt is not None and not tunnel.close_owned(directory, receipt, verify_local_port=False):
                raise DeploymentKitError("Private forward closure unverified; preserve receipt and inspect.")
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
        authorization: str = "",
        route_authorization: str = "",
    ) -> dict[str, Any]:
        # Validate and render all typed inputs before contacting a target.
        if operation in PUBLIC_ACTIONS or operation in ("public-reconcile", "public-rollback", "connector-maintenance", *CONNECTOR_RECOVERY_ACTIONS, *LINK_ACTIONS):
            raise DeploymentKitError("Protected public operations require the finite holder session.")
        # Exact pending stop-only closure relies on original durable custody,
        # never an updated topology/provider/connector claim.
        if operation != "inspect" and not (self.production and operation in PRODUCTION_CLOSURE_ACTIONS):
            self._require_private_scope()
        program = render_remote_state_program(operation, self.candidate,
                                              operation_id=operation_id, evidence=self._recovery_evidence(operation, evidence),
                                              non_production=self.non_production,
                                              **self._production_render_args(authorization, route_authorization))
        if transport is None:
            profile, fingerprint, peer = self._verified_transport()
        else:
            profile, fingerprint, peer = transport
            current, current_fingerprint = trusted_profile(self.target_name)
            if current != profile or current_fingerprint != fingerprint or peer not in resolve_addresses(profile):
                raise DeploymentKitError("Previously verified private Auth transport changed.")
        if self.production and operation != "inspect" and operation not in PRODUCTION_CLOSURE_ACTIONS:
            self._require_private_scope()
        command = tunnel_ssh_args(profile, peer, command="sudo -n python3 -")
        try:
            completed = subprocess.run(
                command,
                input=program.encode("utf-8"),
                capture_output=True,
                check=False,
                timeout=300 if operation in ("rollout", "rollout-recover") else 120,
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
                      if operation in {"prepare", "enroll", "arm", "select", "rollout", *ISOLATED_RECOVERY_ACTIONS}
                      else stderr.strip() or f"SSH exit {completed.returncode}")
            if operation in ROLLOUT_RECOVERY_ACTIONS and stderr.strip():
                # Recovery input holds no secrets; surface only the refusal, never the traceback.
                detail = stderr.strip().splitlines()[-1]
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


def _write_private_provider_plan(path: Path, value: dict[str, Any]) -> None:
    # Never overwrite a prior reviewed plan or print sibling provider snapshots.
    data = (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if not 0 < len(data) <= 262144:
        raise DeploymentKitError("Protected provider plan exceeds its private input bound.")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise DeploymentKitError("Cannot create exact new private provider plan; choose an unused path.") from error


def _advance_rollout_operator_plan(path: Path, previous: bytes, updated: dict[str, Any]) -> None:
    path = path.absolute()
    info = path.lstat()
    parent = path.parent.stat()
    if (path.resolve() != path or parent.st_uid != os.getuid() or parent.st_mode & 0o022
            or _read_reviewed_input(path, private=True, limit=16384) != previous):
        raise DeploymentKitError("The host committed; the private operator plan changed and was not overwritten.")
    temporary = path.with_name(".remote-rollout-" + secrets.token_hex(16))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write((json.dumps(updated, sort_keys=True, indent=2) + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        if _read_reviewed_input(path, private=True, limit=16384) != previous:
            raise DeploymentKitError("The host committed; the private operator plan changed before replacement.")
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if _read_private_json(path) != updated:
            raise DeploymentKitError("The host committed; private successor plan readback did not verify.")
    finally:
        temporary.unlink(missing_ok=True)


def _rollout_main(argv: list[str]) -> int:
    from .application_publication_status import publication_status
    from .cloudflare_ingress import CLOUDFLARE_API_TOKEN_ENV
    from .remote_auth_public import digest

    parser = argparse.ArgumentParser(prog="project-forge-deploy remote-auth")
    parser.add_argument("action", choices=("rollout-status", "rollout-prepare", "rollout",
                                           *ROLLOUT_RECOVERY_ACTIONS))
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--owner-repo", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--production", action="store_true")
    parser.add_argument("--publication-run-id", type=int)
    parser.add_argument("--source-commit")
    parser.add_argument("--successor-review", type=Path)
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--backup-window")
    window.add_argument("--no-backup-window", action="store_true")
    parser.add_argument("--without-backup", action="store_true")
    parser.add_argument("--freeze", default="")
    parser.add_argument("--operation-id", help="Exact held rollout operation ID to recover")
    parser.add_argument("--record-policy", type=Path,
                        help="Private reviewed record declaration, only for a legacy held migration")
    parser.add_argument("--expected-state")
    parser.add_argument("--write-authorize", default="")
    parser.add_argument("--authorize", default="")
    parser.add_argument("--route-authorize", default="")
    args = parser.parse_args(argv)
    try:
        original = _read_reviewed_input(args.plan, private=True, limit=16384)
        plan = json.loads(original, object_pairs_hook=tunnel._unique)
        if not isinstance(plan, dict) or set(plan) != {"target", "candidate", "preparation"}:
            raise DeploymentKitError("Exact target/candidate/preparation plan required.")
        candidate = RemoteAuthCandidate.from_payload(plan["candidate"])
        if (candidate.owner_repo != args.owner_repo or candidate.environment != args.environment
                or not isinstance(plan["target"], str)):
            raise DeploymentKitError("Remote rollout plan belongs to another Project or environment.")
        spec = RemoteAuthPreparation.from_payload(plan["preparation"])
        spec.validate_candidate(candidate)
        driver = RemoteAuthHostDriver(plan["target"], candidate,
                                      production=args.production, non_production=not args.production)
        applying = args.action in ("rollout", "rollout-recover")
        recovering = args.action in ROLLOUT_RECOVERY_ACTIONS
        if applying != bool(args.expected_state) or (not applying and any(
                (args.write_authorize, args.authorize, args.route_authorize))):
            raise DeploymentKitError("Only apply accepts exact reviewed state and mutation authority.")
        if recovering != bool(args.operation_id) or (args.record_policy is not None and not recovering) or (
                recovering and (args.without_backup or args.freeze or args.route_authorize)):
            raise DeploymentKitError("Supply the held operation and record policy only to recover a held rollout; "
                                     "recovery keeps public traffic closed.")
        if args.action == "rollout-status":
            if any((args.publication_run_id, args.source_commit, args.successor_review,
                    args.backup_window, args.no_backup_window, args.without_backup, args.freeze)):
                raise DeploymentKitError("Status does not accept successor or rollout settings.")
            status = driver.inspect()
            result = {"phase": status["phase"], "holdReasons": status["holdReasons"],
                      "release": {key: status[key] for key in ("imageConfigIdSha256", "specSha256")},
                      "publicExposure": (status.get("publicIngress") or {}).get("exposure", "not-configured")}
            pending = status.get("pending")
            if pending and pending.get("action") == "rollout":
                result.update(operationId=pending["operationId"],
                              completedSteps=[step["name"] for step in pending["rolloutSteps"]])
        else:
            if (not isinstance(args.publication_run_id, int) or args.publication_run_id <= 0
                    or not isinstance(args.source_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", args.source_commit)
                    or args.production != (args.successor_review is not None)
                    or bool(args.backup_window) == args.no_backup_window):
                raise DeploymentKitError("Exact publication run, source commit and Production-only successor review required.")
            receipt = publication_status(args.owner_repo, args.publication_run_id)
            if receipt["sourceCommit"] != args.source_commit:
                raise DeploymentKitError("Publication receipt does not identify the exact checked-out Project commit.")
            successor_review = _read_private_json(args.successor_review) if args.successor_review else None
            token = os.environ.get(CLOUDFLARE_API_TOKEN_ENV, "")
            if recovering:
                host_plan, inputs = driver.rollout_recover_prepare(
                    spec, receipt, operation_id=args.operation_id, successor_review=successor_review,
                    backup_window=args.backup_window, record_policy=(
                        None if args.record_policy is None else _read_private_json(args.record_policy, maximum=65536)))
            else:
                host_plan, inputs, reviewed = driver.rollout_prepare(
                    spec, receipt, successor_review=successor_review, backup=not args.without_backup,
                    backup_window=args.backup_window, api_token=token, preplan_freeze=args.freeze)
            expected = digest({"hostPlan": host_plan, "publication": receipt})
            if applying:
                if args.expected_state != expected:
                    raise DeploymentKitError("Publication or exact remote rollout plan changed since confirmation.")
                if _read_reviewed_input(args.plan, private=True, limit=16384) != original:
                    raise DeploymentKitError("The private operator plan changed since preparation.")
                def advance_plan(release: dict[str, str]) -> None:
                    _advance_rollout_operator_plan(args.plan, original, {
                        **plan, "candidate": {**plan["candidate"], **release},
                        "preparation": {**plan["preparation"], "imageReference": receipt["registryImage"]},
                    })

                if recovering:
                    result = driver.rollout_recover_apply(
                        host_plan, inputs, write_authorization=args.write_authorize,
                        authorization=args.authorize, on_commit=advance_plan)
                else:
                    result = driver.rollout_apply(spec, host_plan, inputs, reviewed, write_authorization=args.write_authorize,
                                                 authorization=args.authorize, route_authorization=args.route_authorize,
                                                 api_token=token, on_commit=advance_plan)
            else:
                result = {**host_plan, "expectedState": expected, "publicationRunId": args.publication_run_id,
                          "sourceCommit": args.source_commit, "production": args.production}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (DeploymentKitError, OSError, ValueError) as error:
        print(f"Protected remote rollout refused: {error}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("rollout-status", "rollout-prepare", "rollout", *ROLLOUT_RECOVERY_ACTIONS):
        return _rollout_main(argv)
    parser = argparse.ArgumentParser(prog="project-forge-deploy remote-auth",
        description="Protected remote Auth lifecycle with explicit Production classification and authority.")
    parser.add_argument("action", choices=("reserve", "prepare", "inspect", "observe", "capture-start",
        "arm", "capture-stop", "select", "enroll", "serve", "stop", "reconcile-stop", "resume", "rotate", "backup",
        "recover-stop", "forward-open", "forward-close", "public-plan", "public-reconcile", "public-rollback",
        "public-abort-preview", "public-abort-apply", *LINK_ACTIONS,
        *sorted(PUBLIC_ACTIONS), *CONNECTOR_ACTIONS, *ISOLATED_RECOVERY_ACTIONS))
    parser.add_argument("--recovery-selection-file", type=Path, help="Private fresh isolated destination selection")
    parser.add_argument("--recovery-plan", type=Path, help="New private reviewed isolated recovery plan, or exact existing review")
    parser.add_argument("--review-sha256", help="Exact held-completion or isolated-runtime observation digest")
    parser.add_argument("--restore-authorize", default="", help="Exact separate context-bound isolated recovery authorization")
    parser.add_argument("--plan", required=True, type=Path, help="Exact private reviewed JSON plan (mode 0600)")
    parser.add_argument("--authorize", default="", help="Exact application or public-route write authorization")
    parser.add_argument("--route-authorize", default="", help="Additional exact Production public route authorization")
    parser.add_argument("--production-recovery-review", type=Path,
                        help="Exact private owner-accepted Production recovery review for serving, public opening/planning or observation")
    parser.add_argument("--provider-plan", type=Path, help="Private provider review file; new file for planning")
    parser.add_argument("--host-authorize", default="", help="Exact host public ingress authorization for connector maintenance")
    parser.add_argument("--successor-plan", type=Path, help="New exclusive private successor Auth plan after connector maintenance or exact reconstruction")
    parser.add_argument("--public-action", choices=sorted(PUBLIC_ACTIONS), help="Action to plan, read-only")
    parser.add_argument("--rollback-ack", default="", help="Exact reconciliation-derived rollback acknowledgement")
    parser.add_argument("--abort-ack", default="", help="Exact public abort preview acknowledgement")
    parser.add_argument("--abort-authorize", default="", help="Separate exact public reactivation abort authorization")
    parser.add_argument("--cleanup-ack", default="", help="Exact reconciliation-derived marker-only cleanup acknowledgement")
    parser.add_argument("--freeze", default="", help="Exact active or reviewed context-bound scope freeze")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--non-production", action="store_true",
                      help="Explicit trusted non-Production selection; configured Project topology required")
    mode.add_argument("--production", action="store_true",
                      help="Explicit exact reviewed Production classification")
    parser.add_argument("--selection-file", type=Path, help="Private explicitly selected capture JSON for enrollment")
    parser.add_argument("--operation-id", help="Exact observed pending operation ID for recovery")
    parser.add_argument("--ca-file", type=Path, help="Reviewed public TLS CA for preparation or forwarding")
    parser.add_argument("--local-port", type=int, help="Optional workstation loopback port for forward-open")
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
        opening_plan = args.action == "public-plan" and args.public_action in ("public-activate", "public-reactivate")
        review_action = args.action in PRODUCTION_RECOVERY_ACTIONS | {"observe", "forward-open"} or opening_plan
        if args.production_recovery_review is not None and (not args.production or not review_action):
            raise DeploymentKitError("Production recovery review is not applicable to this action.")
        if args.production and (args.action in PRODUCTION_RECOVERY_ACTIONS or opening_plan) and args.production_recovery_review is None:
            raise DeploymentKitError("Exact accepted Production recovery review file required.")
        review_kwargs = ({"production_recovery_review": _read_private_json(args.production_recovery_review)}
                         if args.production_recovery_review is not None else {})
        driver = RemoteAuthHostDriver(plan["target"], candidate,
                                      non_production=args.non_production, production=args.production, **review_kwargs)
        if not args.production and args.route_authorize:
            raise DeploymentKitError("Additional route authorization is Production-only.")
        if args.production and args.action != "public-rollback":
            validate_production_authority(args.action, args.authorize, args.route_authorize,
                "public-reactivate" if args.action == "public-abort-apply" else None)
        private_files = (args.certificate_file, args.key_file, args.client_secret_file)
        preparing_runtime = args.action == "prepare" and spec.runtime is not None
        public_abort_action = args.action in ("public-abort-preview", "public-abort-apply")
        public_action = args.action in PUBLIC_ACTIONS or args.action in (
            "public-plan", "public-reconcile", "public-rollback", *LINK_ACTIONS,
            "public-abort-preview", "public-abort-apply")
        link_action = args.action in LINK_ACTIONS
        connector_action = args.action in CONNECTOR_ACTIONS
        recovery_action = args.action in ISOLATED_RECOVERY_ACTIONS
        if recovery_action:
            read_only = args.action in ("recovery-plan","recovery-observe")
            if (args.production or spec.public_ingress is not None or
                    (args.recovery_selection_file is not None)!=(args.action=="recovery-plan") or
                    (args.recovery_plan is not None)!=(args.action in ("recovery-plan","recovery-prepare","recovery-complete")) or
                    (args.review_sha256 is not None)!=(args.action in ("recovery-complete","recovery-start","recovery-close")) or
                    bool(args.restore_authorize)==read_only or
                    args.authorize!=("" if read_only else "[APP DEPLOY WRITE]")):
                raise DeploymentKitError("Exact private non-Production isolated recovery selection, review and separate authority required.")
        elif any((args.recovery_selection_file,args.recovery_plan,args.review_sha256,args.restore_authorize)):
            raise DeploymentKitError("Isolated recovery inputs are not valid for another action.")
        if connector_action:
            stop_only = args.action == "connector-recover-stop"
            if (not args.production or spec.public_ingress is None
                    or (args.provider_plan is not None) == stop_only or bool(args.freeze) == stop_only
                    or args.public_action is not None or args.route_authorize or args.rollback_ack
                    or bool(args.cleanup_ack) != (args.action == "connector-cleanup-link")
                    or (args.host_authorize != "[HOST PUBLIC INGRESS WRITE]"
                        if args.action in ("connector-maintenance", "connector-recover-stop")
                        else bool(args.host_authorize))
                    or (args.action == "connector-maintenance" and args.successor_plan is None)
                    or (args.action in ("connector-maintenance-plan", "connector-cleanup-link", "connector-recover-stop")
                        and args.successor_plan is not None)):
                raise DeploymentKitError("Supply exact Production connector review, freeze and operation-specific authority/files.")
        elif args.host_authorize or args.successor_plan is not None:
            raise DeploymentKitError("Connector-only authorization or successor plan supplied for another action.")
        if not connector_action and ((not link_action and (args.provider_plan is not None) !=
                                      (public_action and not public_abort_action))
                or (args.public_action is not None) != (args.action == "public-plan")
                or bool(args.freeze) != public_action
                or bool(args.rollback_ack) != (args.action == "public-rollback")
                or bool(args.abort_ack) != (args.action == "public-abort-apply")
                or bool(args.abort_authorize) != (args.action == "public-abort-apply")
                or bool(args.cleanup_ack) != (args.action == "public-cleanup-link")
                or (args.action in ("public-plan", "public-reconcile", *LINK_ACTIONS) and args.authorize
                    and not (args.production and args.action == "public-cleanup-link"))
                or (args.action == "public-abort-preview" and args.authorize)
                or (args.action == "public-abort-apply" and args.authorize and not args.production)):
            raise DeploymentKitError("Supply only the exact private provider inputs for the selected action.")
        if ((args.operation_id is not None) != (args.action in ("recover-stop", "public-reconcile", "public-rollback",
                "public-abort-preview", "public-abort-apply",
                "connector-recover-stop", "recovery-complete","recovery-start","recovery-close","recovery-observe",
                "recovery-stop-only", *LINK_ACTIONS, *CONNECTOR_RECOVERY_ACTIONS))
                or (args.selection_file is not None) != (args.action == "enroll")
                or (args.ca_file is not None) != (args.action == "forward-open" or preparing_runtime)
                or (args.local_port is not None and args.action != "forward-open")
                or (not all(private_files) if preparing_runtime else any(private_files))):
            raise DeploymentKitError("Supply only the exact files required for the selected remote Auth action.")
        if recovery_action:
            if args.action=="recovery-plan":
                if os.path.lexists(args.recovery_plan):
                    raise DeploymentKitError("Isolated recovery planning requires a new private review file.")
                selection=_read_private_json(args.recovery_selection_file)
                reviewed=driver.isolated_recovery_plan(spec,selection)
                _write_private_provider_plan(args.recovery_plan,reviewed)
                result={"recoveryPlan":str(args.recovery_plan),"restoreAuthorization":isolated_recovery_authorization(reviewed),
                        "writeAuthorized":False}
            elif args.action=="recovery-prepare":
                reviewed=_read_private_json(args.recovery_plan)
                result=driver.isolated_recovery_prepare(spec,reviewed,authorization=args.authorize,
                    restore_authorization=args.restore_authorize)
                result["completionAuthorization"]=isolated_completion_authorization(result["operationId"],reviewed,result["completionSha256"])
            elif args.action=="recovery-complete":
                reviewed=_read_private_json(args.recovery_plan)
                result=driver.isolated_recovery_complete(spec,reviewed,operation_id=args.operation_id,
                    completion_sha256=args.review_sha256,authorization=args.authorize,restore_authorization=args.restore_authorize)
                result["startAuthorization"]=isolated_runtime_authorization(args.operation_id,"recovery-start",result["completionSha256"])
            elif args.action in ("recovery-start","recovery-close"):
                result=driver.isolated_recovery_runtime(spec,args.action,operation_id=args.operation_id,
                    review_sha256=args.review_sha256,authorization=args.authorize,restore_authorization=args.restore_authorize)
                if args.action=="recovery-start":
                    result["closeAuthorization"]=isolated_runtime_authorization(args.operation_id,"recovery-close",result["reviewSha256"])
            elif args.action=="recovery-observe":
                result=driver.isolated_recovery_observe(spec,operation_id=args.operation_id)
            else:
                result=driver.isolated_recovery_stop_only(spec,operation_id=args.operation_id,
                    authorization=args.authorize,restore_authorization=args.restore_authorize)
        elif args.action == "connector-recover-stop":
            result = driver.connector_recover_stop(spec, operation_id=args.operation_id,
                authorization=args.authorize, host_authorization=args.host_authorize)
        elif connector_action:
            from .cloudflare_ingress import CLOUDFLARE_API_TOKEN_ENV
            token = os.environ.get(CLOUDFLARE_API_TOKEN_ENV, "")
            if not token.strip():
                raise DeploymentKitError("Set the existing Cloudflare API token environment variable locally.")
            if args.action == "connector-maintenance-plan":
                if os.path.lexists(args.provider_plan):
                    raise DeploymentKitError("Connector planning requires a new private review file.")
                reviewed = driver.connector_maintenance_plan(spec, api_token=token, preplan_freeze=args.freeze)
                _write_private_provider_plan(args.provider_plan, reviewed)
                result = {"action": "connector-maintenance", "providerPlan": str(args.provider_plan),
                    "freezeAcknowledgement": reviewed["freezeAcknowledgement"], "writeAuthorized": False}
            else:
                reviewed = _read_private_json(args.provider_plan, maximum=262144)
                if args.action == "connector-maintenance":
                    result = driver.connector_maintenance(spec, reviewed, api_token=token,
                        authorization=args.authorize, host_authorization=args.host_authorize,
                        freeze_ack=args.freeze, successor_plan=args.successor_plan)
                else:
                    result = driver.connector_reconcile_plan(spec, reviewed, operation_id=args.operation_id,
                        api_token=token, freeze_ack=args.freeze, successor_plan=args.successor_plan,
                        cleanup_ack=args.cleanup_ack, authorization=args.authorize)
        elif public_action:
            from .cloudflare_ingress import (
                CLOUDFLARE_API_TOKEN_ENV, protected_provider_freeze_acknowledgement,
            )
            token = os.environ.get(CLOUDFLARE_API_TOKEN_ENV, "")
            if not token.strip():
                raise DeploymentKitError("Set the existing Cloudflare API token environment variable locally.")
            if args.action == "public-abort-preview":
                result = driver.public_abort_preview(spec, operation_id=args.operation_id,
                    api_token=token, freeze_ack=args.freeze)
            elif args.action == "public-abort-apply":
                result = driver.public_abort_apply(spec, operation_id=args.operation_id,
                    api_token=token, freeze_ack=args.freeze, acknowledgement=args.abort_ack,
                    recovery_authorization=args.abort_authorize, authorization=args.authorize,
                    **({"route_authorization": args.route_authorize} if args.production else {}))
            elif args.action == "public-plan":
                if os.path.lexists(args.provider_plan):
                    raise DeploymentKitError("Protected provider planning requires a new private file.")
                reviewed = driver.public_plan(spec, args.public_action, api_token=token,
                                              preplan_freeze=args.freeze)
                _write_private_provider_plan(args.provider_plan, reviewed)
                result = {"action": args.public_action, "providerPlan": str(args.provider_plan),
                          "freezeAcknowledgement": protected_provider_freeze_acknowledgement(reviewed),
                          "writeAuthorized": False}
            elif link_action:
                reviewed = _read_private_json(args.provider_plan, maximum=262144) if args.provider_plan else None
                result = driver.public_reconcile_link(spec, reviewed, operation_id=args.operation_id,
                    api_token=token, freeze_ack=args.freeze, cleanup_ack=args.cleanup_ack,
                    **({"authorization": args.authorize} if args.production else {}))
            else:
                reviewed = _read_private_json(args.provider_plan, maximum=262144)
                if args.action in ("public-reconcile", "public-rollback"):
                    result = driver.public_reconcile(spec, reviewed, operation_id=args.operation_id,
                        api_token=token, freeze_ack=args.freeze, rollback_ack=args.rollback_ack,
                        authorization=args.authorize,
                        **({"route_authorization": args.route_authorize} if args.production else {}))
                else:
                    if reviewed.get("action") != args.action:
                        raise DeploymentKitError("Selected public action differs from private reviewed plan.")
                    result = driver.public_transition(spec, reviewed, api_token=token,
                                                     authorization=args.authorize, freeze_ack=args.freeze,
                                                     **({"route_authorization": args.route_authorize} if args.production else {}))
        elif args.action == "reserve":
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
            result = driver.open_forward(spec, args.ca_file,
                                         local_port=args.local_port,
                                         **({"authorization": args.authorize} if args.production else {}))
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
