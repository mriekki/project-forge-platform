"""Root-private, write-ahead phase journal for one protected remote Auth scope."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlsplit
import uuid

from .errors import DeploymentKitError

PROTECTED_ROOT = Path("/var/lib/project-forge-protected")
REMOTE_AUTH_ROOT = PROTECTED_ROOT / "remote-auth"
OWNER_ROOT = REMOTE_AUTH_ROOT / "owners"
RESERVATION_ROOT = REMOTE_AUTH_ROOT / "reservations"
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ROLLOUT_IMAGE_RE = re.compile(
    r"ghcr\.io/[a-z0-9][a-z0-9._-]*/(?:[a-z0-9][a-z0-9._-]*/)*[a-z0-9][a-z0-9._-]*"
    r"@sha256:[0-9a-f]{64}"
)
PHASE_TRANSITIONS = {
    ("reserved", "prepare"): "prepared",
    ("prepared", "capture-start"): "capturing",
    ("capturing", "arm"): "capturing",
    ("capturing", "capture-stop"): "captured-stopped",
    ("captured-stopped", "enroll"): "enrolled-stopped",
    ("enrolled-stopped", "serve"): "serving",
    ("serving", "stop"): "stopped",
    ("serving", "reconcile-stop"): "stopped",
    ("stopped", "resume"): "serving",
    ("stopped", "rotate"): "stopped",
    ("serving", "rollout"): "serving",
    ("stopped", "rollout"): "serving",
    ("stopped", "backup"): "stopped",
    ("enrolled-stopped", "backup"): "enrolled-stopped",
    ("stopped", "recovery-source-review"): "stopped",
    ("enrolled-stopped", "recovery-source-review"): "enrolled-stopped",
    ("stopped", "isolated-recovery-proof"): "stopped",
    ("enrolled-stopped", "isolated-recovery-proof"): "enrolled-stopped",
    ("stopped", "connector-maintenance"): "stopped",
    ("enrolled-stopped", "connector-maintenance"): "enrolled-stopped",
    ("serving", "public-activate"): "serving",
    ("serving", "public-reactivate"): "serving",
    ("serving", "public-remove"): "serving",
    ("stopped", "public-remove"): "stopped",
}
MAX_RECORD_BYTES = 16_384


class RemoteAuthStateRefusal(DeploymentKitError):
    """Protected remote Auth state is unknown, changed or unsafe."""


def _canonical(value: object) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("ascii")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RemoteAuthStateRefusal(message)


def _safe_owner(value: object) -> str:
    _require(isinstance(value, str) and REPO_RE.fullmatch(value) is not None,
             "Remote Auth owner must be an exact owner/repository identity.")
    return value


def _safe_slug(value: object, field: str) -> str:
    _require(isinstance(value, str) and SLUG_RE.fullmatch(value) is not None,
             f"Remote Auth {field} is invalid.")
    return value


def _safe_sha(value: object, field: str) -> str:
    _require(isinstance(value, str) and HEX_RE.fullmatch(value) is not None,
             f"Remote Auth {field} must be a lowercase SHA-256.")
    return value


def _rollout_steps(intent: dict) -> tuple[str, ...]:
    return (
        "closed",
        *(("backup-verified",) if intent["backupRequired"] else ()),
        *(("rehearsal-verified",) if intent["version"] == 2 else ()),
        *(("migration-intent",) if intent["sourceSchemaSha256"] != intent["targetSchemaSha256"] else ()),
        "schema-verified", "private-health",
        *(("window-verified",) if intent["windowSha256"] is not None else ()),
    )


def rollout_release(record: dict) -> dict:
    """The successor a rollout will commit: the recovery replacement, else the original."""
    return (record.get("rolloutRecovery") or record["rolloutIntent"])["successor"]


ROLLOUT_RECOVERY_IDENTITY = (
    "imageReference", "successor", "capabilitySha256", "recordPolicySha256", "recoveryReviewSha256",
    "windowSha256", "successorWindowSha256", "custodySha256",
)
# The journal is size bounded; keep the most recently replaced image identities.
ROLLOUT_REPLACED_LIMIT = 8


def _validate_rollout_recovery(recovery: object, intent: dict, *, production: bool) -> None:
    _require(isinstance(recovery, dict) and set(recovery) - {"verificationSha256"} ==
             {*ROLLOUT_RECOVERY_IDENTITY, "attempt", "replaced"}
             and type(recovery["attempt"]) is int and recovery["attempt"] > 0
             and isinstance(recovery["replaced"], list)
             and len(recovery["replaced"]) <= ROLLOUT_REPLACED_LIMIT,
             "Exact rollout recovery record required.")
    successor = recovery["successor"]
    _require(isinstance(successor, dict) and set(successor) == {"specSha256", "imageConfigIdSha256"}
             and isinstance(recovery["imageReference"], str)
             and ROLLOUT_IMAGE_RE.fullmatch(recovery["imageReference"]) is not None,
             "Rollout recovery requires an immutable GHCR successor.")
    for field, sha in successor.items():
        _safe_sha(sha, field)
        _require(sha != intent["predecessor"][field], "Rollout recovery cannot select the predecessor.")
    for sha in recovery["replaced"]:
        _safe_sha(sha, "replaced rollout successor")
    _safe_sha(recovery["capabilitySha256"], "recovery capability")
    _safe_sha(recovery["custodySha256"], "recovery custody")
    for key in ("recordPolicySha256", "recoveryReviewSha256", "windowSha256",
                "successorWindowSha256", "verificationSha256"):
        if recovery.get(key) is not None:
            _safe_sha(recovery[key], key)
    _require(production == (recovery["recoveryReviewSha256"] is not None)
             and (recovery["windowSha256"] is None) == (recovery["successorWindowSha256"] is None)
             == (intent["windowSha256"] is None),
             "Rollout recovery lacks required review or window evidence.")


def validate_rollout_record_policy(policy: object) -> None:
    _require(isinstance(policy, dict) and set(policy) == {"version", "changes"}
             and type(policy["version"]) is int and policy["version"] == 1
             and isinstance(policy["changes"], list) and 0 < len(policy["changes"]) <= 32,
             "Exact bounded v1 rollout record policy required.")

    def identifier(value):
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value) is not None

    def typed_value(value, *, key=False):
        if not isinstance(value, dict) or set(value) != {"type", "value"}:
            return False
        kind, data = value["type"], value["value"]
        if kind == "integer":
            return type(data) is int and -(1 << 63) <= data < (1 << 63)
        if kind == "text":
            if not isinstance(data, str):
                return False
            try:
                return len(data.encode("utf-8")) <= 1024
            except UnicodeEncodeError:
                return False
        if not key and kind == "null":
            return data is None
        if not key and kind == "blob":
            return (isinstance(data, str) and len(data) <= 2048 and len(data) % 2 == 0
                    and re.fullmatch(r"[0-9a-f]*", data) is not None)
        return False

    seen = set()
    for change in policy["changes"]:
        _require(isinstance(change, dict) and set(change) == {"table", "key", "column", "before", "after"}
                 and identifier(change["table"]) and identifier(change["column"])
                 and re.fullmatch(r"app_[a-z][a-z0-9_]{0,62}", change["table"]) is not None
                 and not change["table"].startswith("app_project_auth_")
                 and isinstance(change["key"], dict) and set(change["key"]) == {"column", "value"}
                 and identifier(change["key"]["column"]) and typed_value(change["key"]["value"], key=True)
                 and change["column"].lower() != change["key"]["column"].lower()
                 and typed_value(change["before"]) and typed_value(change["after"])
                 and change["before"] != change["after"],
                 "Invalid or protected rollout record change.")
        identity = (change["table"].lower(), change["key"]["column"].lower(),
                    _canonical(change["key"]["value"]), change["column"].lower())
        _require(identity not in seen, "Duplicate rollout record change.")
        seen.add(identity)


def validate_rollout_schema(capability: object) -> None:
    _require(isinstance(capability, dict) and set(capability) == {"version", "target", "migration"}
             and type(capability["version"]) is int and capability["version"] in (1, 2),
             "Unsupported protected schema capability.")

    def valid_schema(schema):
        return (isinstance(schema, dict) and set(schema) == {"version", "sha256"}
                and type(schema["version"]) is int and 0 <= schema["version"] <= 2147483647
                and isinstance(schema["sha256"], str) and HEX_RE.fullmatch(schema["sha256"]) is not None)

    target, migration = capability["target"], capability["migration"]
    _require(valid_schema(target), "Invalid successor schema fingerprint.")
    # The Auth runtime pins user_version, so app schema changes may move only the fingerprint.
    _require((capability["version"] == 1 and migration is None) or (
        isinstance(migration, dict) and set(migration) == (
            {"source", "entrypoint"} if capability["version"] == 1
            else {"source", "entrypoint", "recordPolicy"})
        and migration["entrypoint"] == "/project-forge/offline-migrate-v1"
        and valid_schema(migration["source"]) and migration["source"]["version"] <= target["version"]
        and migration["source"]["sha256"] != target["sha256"]),
        "Invalid offline migration capability; only an exact non-downgrade transition is admitted.")
    if capability["version"] == 2:
        validate_rollout_record_policy(migration["recordPolicy"])


def rollout_schema_capability(image: dict, reference: str, config_id: str) -> dict:
    _require(ROLLOUT_IMAGE_RE.fullmatch(reference) and image.get("Id") == "sha256:" + config_id
             and reference in (image.get("RepoDigests") or []),
             "Rollout requires the exact successor GHCR digest and image config.")
    labels = image.get("Config", {}).get("Labels") or {}
    raw = labels.get("org.project-forge.remote-auth.schema")
    _require(isinstance(raw, str) and 0 < len(raw) <= 4096,
             "Successor image has no supported protected schema capability.")
    try:
        capability = json.loads(raw, object_pairs_hook=_unique_pairs)
    except ValueError as error:
        raise RemoteAuthStateRefusal("Malformed protected schema capability.") from error
    validate_rollout_schema(capability)
    return capability


def _validate_rollout_intent(intent: object, *, production: bool) -> None:
    _require(isinstance(intent, dict) and set(intent) == {
        "version", "sequence", "predecessor", "successor", "imageReference", "capabilitySha256",
        "sourceSchemaSha256", "targetSchemaSha256", "backupRequired", "publicRecordSha256",
        "restorePublic", "publicReactivationSha256", "recoveryReviewSha256", "windowSha256",
        "successorWindowSha256", "windowPathSha256",
    } and type(intent["version"]) is int and intent["version"] in (1, 2)
        and type(intent["sequence"]) is int and intent["sequence"] > 0
        and type(intent["backupRequired"]) is bool and type(intent["restorePublic"]) is bool,
        "Exact v1 remote Auth rollout intent required.")
    for release in (intent["predecessor"], intent["successor"]):
        _require(isinstance(release, dict) and set(release) == {"specSha256", "imageConfigIdSha256"},
                 "Exact remote Auth rollout release identity required.")
        for field, sha in release.items():
            _safe_sha(sha, field)
    _require(all(intent["predecessor"][key] != intent["successor"][key] for key in intent["predecessor"])
             and isinstance(intent["imageReference"], str) and ROLLOUT_IMAGE_RE.fullmatch(intent["imageReference"]),
             "Remote Auth rollout requires a distinct immutable GHCR successor.")
    for key in ("capabilitySha256", "sourceSchemaSha256", "targetSchemaSha256"):
        _safe_sha(intent[key], key)
    for key in ("publicRecordSha256", "publicReactivationSha256", "recoveryReviewSha256",
                "windowSha256", "successorWindowSha256", "windowPathSha256"):
        if intent[key] is not None:
            _safe_sha(intent[key], key)
    _require((intent["version"] != 2 or (intent["backupRequired"]
                                         and intent["sourceSchemaSha256"] != intent["targetSchemaSha256"]))
             and (intent["backupRequired"] or intent["sourceSchemaSha256"] == intent["targetSchemaSha256"])
             and (not intent["restorePublic"] or intent["publicRecordSha256"] is not None)
             and intent["restorePublic"] == (intent["publicReactivationSha256"] is not None)
             and production == (intent["recoveryReviewSha256"] is not None)
             and (intent["windowSha256"] is None) == (intent["successorWindowSha256"] is None)
             == (intent["windowPathSha256"] is None),
             "Remote Auth rollout intent lacks required backup, route, review, or window evidence.")


def _production_target(value: object) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value),
             "Invalid Production target profile.")
    return value


def validate_production_binding(binding: object) -> dict[str, str]:
    _require(isinstance(binding, dict) and set(binding) ==
             {"role", "targetProfile", "topologySha256"} and binding["role"] == "production",
             "Exact Production binding required.")
    return {"role": "production", "targetProfile": _production_target(binding["targetProfile"]),
            "topologySha256": _safe_sha(binding["topologySha256"], "topology projection")}


PRODUCTION_AUTHORIZATION = "[PRODUCTION APP DEPLOY]"
PRODUCTION_READ_ACTIONS = frozenset(("inspect", "observe", "public-plan",
                                    "public-reconcile", "public-reconcile-link", "forward-close",
                                    "public-abort-preview", "connector-maintenance-plan",
                                    "connector-reconcile-plan", "rollout-prepare", "rollout-recover-prepare"))
PRODUCTION_ROUTE_ACTIONS = frozenset(("public-activate", "public-reactivate", "public-remove"))


def validate_production_authority(action: str, authorization: str, route_authorization: str = "",
                                  original_action: str | None = None) -> None:
    _require(authorization == ("" if action in PRODUCTION_READ_ACTIONS else PRODUCTION_AUTHORIZATION),
             "Exact reviewed Production application authorization required.")
    route_action = original_action if action in ("public-rollback", "public-abort-apply", "rollout") else action
    if action == "public-rollback":
        _require(route_action in PRODUCTION_ROUTE_ACTIONS, "Exact original route action required.")
    if action == "public-abort-apply":
        _require(route_action == "public-reactivate", "Public abort requires the exact reactivation action.")
    if action == "rollout":
        _require(route_action in (None, "public-reactivate"), "Rollout may only reactivate an existing public binding.")
    expected = ("[PUBLIC INGRESS ROUTE REMOVE]" if route_action == "public-remove"
                else "[PUBLIC INGRESS ROUTE WRITE]" if route_action in PRODUCTION_ROUTE_ACTIONS else "")
    _require(route_authorization == expected, "Exact additional Production route authorization required.")


RECOVERY_PROFILE = "protected-remote-oidc-single-store-passkeys-off-v1"


def production_recovery_review_subject(candidate: dict, preparation: dict) -> dict:
    """Exact image, policy and Production plan projection, not a readiness flag.

    Connector-only identity changes do not change applicable recovery evidence;
    the ordinary lifecycle still validates the *current full* spec and CID.
    This is a local operator review subject, not a signed attestation.
    """
    from .remote_auth_public import connector_maintenance_projection, digest
    validate_production_binding(candidate.get("productionBinding"))
    _require(candidate.get("environment") != "disposable" and
             isinstance(preparation, dict) and digest(preparation) == candidate.get("specSha256"),
             "Exact current Production specification required.")
    runtime = preparation.get("runtime")
    _require(isinstance(runtime, dict) and not any(runtime.get(field) for field in
             ("syntheticProviderName", "syntheticProviderId", "syntheticNetworkName", "syntheticNetworkId")),
             "Production recovery review cannot select disposable provider inputs.")
    image = preparation.get("imageReference")
    _require(isinstance(image, str) and re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image),
             "Production recovery review requires an immutable registry image.")
    return {
        "profile": RECOVERY_PROFILE,
        "candidateSha256": digest({k: v for k, v in candidate.items() if k != "specSha256"}),
        "preparationSha256": (connector_maintenance_projection(preparation)
            if preparation.get("publicIngress") is not None else digest(preparation)),
        "imageReference": image,
        "imageConfigIdSha256": _safe_sha(candidate.get("imageConfigIdSha256"), "image config"),
        "policyInventorySha256": _safe_sha(candidate.get("policyInventorySha256"), "policy inventory"),
    }


def validate_production_recovery_review(review: object, candidate: dict, preparation: dict) -> str:
    """Bind accepted exact recovery evidence and owner decision to the plan.

    No network verification or assertion of cryptographic signer identity:
    the existing trusted owner/SSH boundary and independently accepted
    evidence supply authority. This validator alone never starts traffic.
    """
    from .remote_auth_public import digest
    _require(isinstance(review, dict) and set(review) == {
        "schemaVersion", "subject", "componentCommit", "componentArtifactSha256",
        "proof", "ownerAcceptance", "reviewSha256"} and type(review["schemaVersion"]) is int
        and review["schemaVersion"] == 1,
        "Exact structured Production recovery review required.")
    _require(review["subject"] == production_recovery_review_subject(candidate, preparation),
             "Production recovery review differs from the exact image, policy or plan.")
    _require(isinstance(review["componentCommit"], str) and
             re.fullmatch(r"[0-9a-f]{40}", review["componentCommit"]),
             "Exact accepted component commit required.")
    _safe_sha(review["componentArtifactSha256"], "accepted component artifact")
    proof = review["proof"]
    _require(isinstance(proof, dict) and set(proof) == {
        "operationId", "sourceScopeSha256", "destinationScopeSha256",
        "backupInventorySha256", "completionSha256", "closedRuntimeSha256",
        "evidenceSha256", "evidenceReference"}, "Exact isolated recovery proof required.")
    _require(isinstance(proof["operationId"], str) and re.fullmatch(r"[0-9a-f]{32}", proof["operationId"])
             and proof["operationId"] != "0"*32, "Exact isolated recovery operation required.")
    for field in ("sourceScopeSha256", "destinationScopeSha256", "backupInventorySha256",
                  "completionSha256", "closedRuntimeSha256", "evidenceSha256"):
        _safe_sha(proof[field], field)
    _require(proof["sourceScopeSha256"] != proof["destinationScopeSha256"],
             "Recovery proof must be from an independent isolated destination.")
    # References are bounded canonical durable GitHub evidence references,
    # not free-form approval booleans or an arbitrary external service.
    pattern = r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues/[1-9][0-9]*#issuecomment-[1-9][0-9]*|pull/[1-9][0-9]*#issuecomment-[1-9][0-9]*|actions/runs/[1-9][0-9]*)"
    _require(isinstance(proof["evidenceReference"], str) and len(proof["evidenceReference"]) <= 512
             and re.fullmatch(pattern, proof["evidenceReference"]),
             "Durable exact recovery evidence reference required.")
    acceptance = review["ownerAcceptance"]
    _require(isinstance(acceptance, dict) and set(acceptance) == {"reference", "contextSha256"}
             and isinstance(acceptance["reference"], str) and len(acceptance["reference"]) <= 512
             and re.fullmatch(pattern, acceptance["reference"])
             and "#issuecomment-" in acceptance["reference"]
             and acceptance["reference"] != proof["evidenceReference"],
             "Separate durable owner acceptance reference required.")
    subject = {k: v for k, v in review.items() if k not in ("ownerAcceptance", "reviewSha256")}
    _require(_safe_sha(acceptance["contextSha256"], "owner review context") == digest(subject),
             "Owner acceptance is not bound to the exact recovery subject.")
    result = digest({**subject, "ownerAcceptance": acceptance})
    _require(_safe_sha(review["reviewSha256"], "review digest") == result,
             "Production recovery review digest differs.")
    return result


PRODUCTION_RECOVERY_ACTIONS = frozenset(("serve", "resume", "public-activate", "public-reactivate"))


def production_recovery_admission(operation: str, production: bool, evidence: dict,
                                  candidate: dict) -> str | None:
    """Validate the exact owner-reviewed prerequisite, never a generic readiness flag.

    Observation without a review remains possible for closure and diagnostics.
    Only ordinary Production serving/opening effects require a positive review.
    This does not authorize any recovery, provider action or Production write.
    """
    supplied = "productionRecoveryReview" in evidence
    if not production or operation not in PRODUCTION_RECOVERY_ACTIONS | {"observe"}:
        _require(not supplied, "Production recovery review is not applicable to this action.")
        return None
    if not supplied:
        _require(operation not in PRODUCTION_RECOVERY_ACTIONS,
                 "Exact accepted Production recovery review required before serving or opening.")
        return None
    return validate_production_recovery_review(evidence["productionRecoveryReview"],
                                              candidate, evidence["preparation"])


# Single pending recovery proof, not a general restore history. Each
# verified stage advances once under the existing source owner fence.
# A lost write/effect leaves HOLD; only an explicitly reviewed exact
# disposition of the same operation may proceed.
RECOVERY_PROOF_STEPS = (
    "freshRoots", "externalHeld", "epochAdvanced", "heldDestination",
    "ownerReviewed", "completedMirror", "isolatedServing", "closedProof",
)
RECOVERY_JOB_STAGES = {
    "begin": 1, "advance": 2, "reconstruct": 3, "inspect": 3,
    "authorize": 4, "complete": 5, "app": 6, "proxy": 6,
}
RECOVERY_STAGE_JOBS = {
    "externalHeld": ("begin",), "epochAdvanced": ("advance",),
    "heldDestination": ("reconstruct", "inspect"),
    "ownerReviewed": ("authorize",), "completedMirror": ("complete",),
    "isolatedServing": ("app", "proxy"),
}


def validate_isolated_recovery_jobs(jobs: object, steps: list) -> None:
    _require(isinstance(jobs, dict) and set(jobs) <= set(RECOVERY_JOB_STAGES),
             "Malformed isolated recovery job inventory.")
    for role, job in jobs.items():
        _require(isinstance(job, dict) and set(job) == {"containerId", "configSha256", "closed"}
                 and type(job["closed"]) is bool and RECOVERY_JOB_STAGES[role] <= len(steps),
                 "Malformed retained isolated recovery effect.")
        _safe_sha(job["containerId"], "retained recovery CID")
        _safe_sha(job["configSha256"], "retained recovery configuration")
    _require(len({job["containerId"] for job in jobs.values()}) == len(jobs),
             "Isolated recovery job identities are aliased.")
    for step in steps:
        for role in RECOVERY_STAGE_JOBS.get(step["name"], ()):
            _require(role in jobs and (jobs[role]["closed"] or role in ("app", "proxy")),
                     "Verified recovery step has no exact retained/closed job.")
    if len(steps) == len(RECOVERY_PROOF_STEPS):
        _require(all(job["closed"] for job in jobs.values()), "Isolated runtime closure is incomplete.")


def validate_isolated_recovery_runtime(runtime: object) -> None:
    _require(isinstance(runtime, dict) and set(runtime) == {
        "networkId", "proxyConfigSha256", "syntheticProvider"}, "Exact isolated runtime binding required.")
    _safe_sha(runtime["networkId"], "isolated network")
    _safe_sha(runtime["proxyConfigSha256"], "isolated proxy config")
    provider = runtime["syntheticProvider"]
    _require(provider is None or (isinstance(provider, dict) and set(provider) == {
        "syntheticProviderName", "syntheticProviderId", "syntheticNetworkName", "syntheticNetworkId"}),
        "Malformed isolated proof provider binding.")
    if provider is not None:
        for key in ("syntheticProviderId", "syntheticNetworkId"):
            _safe_sha(provider[key], key)
        for key in ("syntheticProviderName", "syntheticNetworkName"):
            _require(isinstance(provider[key], str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,127}",provider[key]),
                     "Malformed isolated proof provider name.")


def validate_isolated_recovery_intent(intent: object, *, scope: dict, release: dict) -> None:
    _require(isinstance(intent, dict) and set(intent) == {
        "schemaVersion", "sourceScopeSha256", "sourceCustodySha256", "backupId",
        "backupInventorySha256", "schemaSha256", "sourceMaterialSha256", "destinationStoreId",
        "destinationEnvironment", "destinationOrigin", "authorityUid", "authorityGid",
        "policyBinding", "policyVersion", "imageConfigIdSha256", "sourceSpecSha256"}
        and type(intent["schemaVersion"]) is int and intent["schemaVersion"] == 1,
        "Exact isolated recovery proof intent required.")
    for field in ("backupId", "destinationStoreId"):
        _require(isinstance(intent[field], str) and re.fullmatch(r"[0-9a-f]{32}", intent[field])
                 and intent[field] != "0"*32, "Exact recovery backup and fresh destination IDs required.")
    for field in ("sourceScopeSha256", "sourceCustodySha256", "backupInventorySha256", "schemaSha256",
                  "sourceMaterialSha256", "imageConfigIdSha256", "sourceSpecSha256"):
        _safe_sha(intent[field], field)
    _require(intent["imageConfigIdSha256"] == release["imageConfigIdSha256"]
             and intent["sourceSpecSha256"] == release["specSha256"]
             and intent["destinationStoreId"] != scope["storeId"]
             and _safe_slug(intent["destinationEnvironment"], "isolated environment") != scope["environment"]
             and _canonical_origin(intent["destinationOrigin"]) != scope["publicOrigin"],
             "Isolated proof must preserve the source image and use a distinct store/environment/origin.")
    _require(type(intent["authorityUid"]) is int and type(intent["authorityGid"]) is int
             and 0 < intent["authorityUid"] <= 2147483647 and 0 < intent["authorityGid"] <= 2147483647
             and str(intent["authorityUid"]) != release["runtimeUid"]
             and str(intent["authorityGid"]) != release["runtimeGid"],
             "Independent nonroot recovery authority identity required.")
    _require(isinstance(intent["policyBinding"], str) and
             re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", intent["policyBinding"])
             and intent["policyBinding"] != "00000000-0000-0000-0000-000000000000"
             and type(intent["policyVersion"]) is int and intent["policyVersion"] >= 1,
             "Exact reviewed application policy required.")


def validate_isolated_recovery_steps(steps: object) -> None:
    _require(isinstance(steps, list) and len(steps) <= len(RECOVERY_PROOF_STEPS),
             "Malformed isolated recovery progress.")
    for index, step in enumerate(steps):
        _require(isinstance(step, dict) and set(step) == {"name", "sha256"}
                 and step["name"] == RECOVERY_PROOF_STEPS[index],
                 "Isolated recovery progress must be exact and ordered.")
        _safe_sha(step["sha256"], "recovery observation")


def _scope_hash(scope: dict[str, str]) -> str:
    return hashlib.sha256(_canonical(scope)).hexdigest()


def _canonical_origin(value: object) -> str:
    _require(isinstance(value, str), "Remote Auth public origin must be text.")
    try:
        origin = urlsplit(value)
        hostname = origin.hostname
        canonical_origin = f"https://{hostname}"
        if origin.port is not None and origin.port != 443:
            canonical_origin += f":{origin.port}"
        try:
            ipaddress.ip_address(hostname or "")
            dns_name = False
        except ValueError:
            dns_name = True
        _require(
            origin.scheme == "https"
            and hostname is not None
            and dns_name
            and origin.username is None
            and origin.password is None
            and origin.path == ""
            and origin.query == ""
            and origin.fragment == ""
            and hostname.lower() == hostname
            and hostname != "localhost"
            and not hostname.endswith(".")
            and not hostname.endswith(".localhost")
            and re.fullmatch(
                r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*",
                hostname,
            ) is not None
            and value == canonical_origin,
            "Remote Auth public origin must be one canonical HTTPS authority.",
        )
    except ValueError as exc:
        raise RemoteAuthStateRefusal("Remote Auth public origin is malformed.") from exc
    return canonical_origin


class RemoteAuthOwnerState:
    """Non-authorizing journal; callers hold app before owner, and platform before both to reserve."""

    def __init__(
        self,
        *,
        owner_repo: str,
        app_slug: str,
        environment: str,
        target_host_id_sha256: str,
        daemon_id_sha256: str,
        spec_sha256: str,
        store_id: str,
        policy_inventory_sha256: str,
        data_root_plan_sha256: str,
        control_root_plan_sha256: str,
        public_origin: str,
        image_config_id_sha256: str,
        runtime_uid: int,
        runtime_gid: int,
        production_binding: dict[str, str] | None = None,
        protected_root: str | Path = PROTECTED_ROOT,
        owner_uid: int = 0,
        owner_gid: int = 0,
    ) -> None:
        self.owner_repo = _safe_owner(owner_repo)
        self.app_slug = _safe_slug(app_slug, "app slug")
        self.environment = _safe_slug(environment, "environment")
        self.target_host_id_sha256 = _safe_sha(target_host_id_sha256, "target host identity")
        self.daemon_id_sha256 = _safe_sha(daemon_id_sha256, "Docker daemon identity")
        self.spec_sha256 = _safe_sha(spec_sha256, "specification identity")
        _require(
            isinstance(store_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", store_id) is not None
            and store_id != "0" * 32,
            "Remote Auth store ID must be a non-empty lowercase UUID.",
        )
        self.store_id = store_id
        self.policy_inventory_sha256 = _safe_sha(
            policy_inventory_sha256, "policy inventory identity"
        )
        self.data_root_plan_sha256 = _safe_sha(
            data_root_plan_sha256, "data root plan identity"
        )
        self.control_root_plan_sha256 = _safe_sha(
            control_root_plan_sha256, "control root plan identity"
        )
        _require(
            self.data_root_plan_sha256 != self.control_root_plan_sha256,
            "Remote Auth data and control root plans must be distinct.",
        )
        self.public_origin = _canonical_origin(public_origin)
        self.image_config_id_sha256 = _safe_sha(
            image_config_id_sha256, "Auth image config ID"
        )
        _require(
            type(runtime_uid) is int and runtime_uid > 0
            and type(runtime_gid) is int and runtime_gid > 0,
            "Remote Auth runtime identity must be a non-root numeric UID/GID.",
        )
        self.runtime_uid = runtime_uid
        self.runtime_gid = runtime_gid
        _require(type(owner_uid) is int and owner_uid >= 0, "Owner UID is invalid.")
        _require(type(owner_gid) is int and owner_gid >= 0, "Owner GID is invalid.")
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        self.protected_root = Path(protected_root)
        self.remote_auth_root = self.protected_root / "remote-auth"
        self.owner_root = self.remote_auth_root / "owners"
        self.reservation_root = self.remote_auth_root / "reservations"
        self.scope = {
            "schemaVersion": "1",
            "ownerRepo": self.owner_repo,
            "appSlug": self.app_slug,
            "environment": self.environment,
            "targetHostIdSha256": self.target_host_id_sha256,
            "daemonIdSha256": self.daemon_id_sha256,
            "storeId": self.store_id,
            "policyInventorySha256": self.policy_inventory_sha256,
            "dataRootPlanSha256": self.data_root_plan_sha256,
            "controlRootPlanSha256": self.control_root_plan_sha256,
            "publicOrigin": self.public_origin,
        }
        # Version 4 is a fresh Production-only owner. The topology projection
        # is validated by the protected transport; durable scope binds it here.
        self.production = production_binding is not None
        if self.production:
            _require(self.environment != "disposable", "Disposable is not a Production environment.")
            self.scope.update(schemaVersion="2", **validate_production_binding(production_binding))
        self.release = {
            "specSha256": self.spec_sha256,
            "imageConfigIdSha256": self.image_config_id_sha256,
            "runtimeUid": str(self.runtime_uid),
            "runtimeGid": str(self.runtime_gid),
        }
        # The ownership slot survives release changes, and remains discoverable
        # to generic guards even if the reservation marker is missing.
        slot = f"{self.app_slug}--{self.environment}"
        self.root = self.owner_root / slot
        self.reservation = self.reservation_root / slot
        self._directory_fd = -1
        self._lock_fd = -1
        self._locked = False
        self._shared = False
        self._root_identity: tuple[int, int] | None = None

    def _stat_directory(self, path: Path, *, exact_mode: int | None = None) -> os.stat_result:
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError as exc:
            raise RemoteAuthStateRefusal("Remote Auth owner directory is unavailable.") from exc
        _require(stat.S_ISDIR(info.st_mode) and not path.is_symlink(),
                 "Remote Auth owner path must be a real directory.")
        _require(info.st_uid == self.owner_uid and info.st_gid == self.owner_gid,
                 "Remote Auth owner directory has foreign ownership.")
        _require(info.st_nlink >= 2, "Remote Auth owner directory identity is invalid.")
        mode = stat.S_IMODE(info.st_mode)
        _require(mode == exact_mode if exact_mode is not None else (mode & 0o077) == 0,
                 "Remote Auth owner directory permissions are unsafe.")
        _require(os.path.realpath(path) == os.path.abspath(path),
                 "Remote Auth owner directory has a linked ancestor.")
        return info

    def _ensure_directory(self, path: Path, *, create: bool, exact_mode: int = 0o700) -> None:
        if create:
            try:
                path.mkdir(mode=exact_mode)
                parent_fd = os.open(
                    path.parent,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                )
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise RemoteAuthStateRefusal("Could not create private Remote Auth owner directory.") from exc
        self._stat_directory(path, exact_mode=exact_mode)

    def _assert_protected_parent(self, *, create: bool) -> None:
        self._stat_directory(self.protected_root, exact_mode=0o700)
        self._ensure_directory(self.remote_auth_root, create=create)
        self._ensure_directory(self.owner_root, create=create)
        self._ensure_directory(self.reservation_root, create=create)

    def require_fresh_reservation(self) -> None:
        """Read-only conflict check under the caller's platform and app locks.

        Refuse before creating a legacy owner slot. The exclusive reservation
        create in reserve() remains the final check, not a substitute for this
        preflight. Missing directories are normal on a fresh protected host.
        """
        self._stat_directory(self.protected_root, exact_mode=0o700)
        for directory in (self.remote_auth_root, self.reservation_root, self.owner_root):
            try:
                directory.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise RemoteAuthStateRefusal("Remote Auth reservation custody is uninspectable.") from exc
            self._stat_directory(directory, exact_mode=0o700)
        for path in (self.reservation, self.root):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise RemoteAuthStateRefusal("Remote Auth reservation scope is uninspectable.") from exc
            raise RemoteAuthStateRefusal(
                "Remote Auth app/environment is already reserved; never reclaim the scope automatically.")

    def _open_existing_lock(self, *, create: bool) -> None:
        self._assert_protected_parent(create=create)
        created_root = False
        if create:
            try:
                self.root.mkdir(mode=0o700)
                created_root = True
                parent_fd = os.open(self.owner_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise RemoteAuthStateRefusal("Could not create private Remote Auth scope.") from exc
        root_info = self._stat_directory(self.root, exact_mode=0o700)
        self._root_identity = (root_info.st_dev, root_info.st_ino)
        try:
            self._directory_fd = os.open(
                self.root,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
            if created_root:
                lock_fd = os.open(
                    "lifecycle.lock",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=self._directory_fd,
                )
                try:
                    info = os.fstat(lock_fd)
                    _require(
                        stat.S_ISREG(info.st_mode)
                        and info.st_uid == self.owner_uid
                        and info.st_gid == self.owner_gid
                        and info.st_nlink == 1
                        and stat.S_IMODE(info.st_mode) == 0o600,
                        "New Remote Auth owner lock inode is unsafe.",
                    )
                    os.fsync(lock_fd)
                    os.fsync(self._directory_fd)
                finally:
                    os.close(lock_fd)
            self._lock_fd = os.open(
                "lifecycle.lock",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=self._directory_fd,
            )
        except OSError as exc:
            if self._lock_fd >= 0:
                os.close(self._lock_fd)
                self._lock_fd = -1
            if self._directory_fd >= 0:
                os.close(self._directory_fd)
                self._directory_fd = -1
            raise RemoteAuthStateRefusal("Stable Remote Auth owner lock is missing or unsafe.") from exc
        except BaseException:
            if self._lock_fd >= 0:
                os.close(self._lock_fd)
                self._lock_fd = -1
            if self._directory_fd >= 0:
                os.close(self._directory_fd)
                self._directory_fd = -1
            raise
        lock_info = os.fstat(self._lock_fd)
        _require(
            stat.S_ISREG(lock_info.st_mode)
            and lock_info.st_uid == self.owner_uid
            and lock_info.st_gid == self.owner_gid
            and lock_info.st_nlink == 1
            and stat.S_IMODE(lock_info.st_mode) == 0o600,
            "Stable Remote Auth owner lock inode is unsafe.",
        )

    @contextmanager
    def locked(self, *, create: bool = False, shared: bool = False):
        if self._locked:
            raise RemoteAuthStateRefusal("Remote Auth owner lock cannot be re-entered.")
        if sys.platform != "linux":
            raise RemoteAuthStateRefusal("Remote Auth host custody requires Linux.")
        if (os.getuid() != self.owner_uid or os.geteuid() != self.owner_uid
                or os.getgid() != self.owner_gid or os.getegid() != self.owner_gid):
            raise RemoteAuthStateRefusal("Remote Auth owner process identity changed.")
        if self.owner_uid == 0 and (
            os.getuid() != 0 or os.geteuid() != 0 or os.getgid() != 0
            or os.getegid() != 0 or set(os.getgroups()) - {0}
        ):
            raise RemoteAuthStateRefusal("Root owner mode requires a standalone root process.")
        self._open_existing_lock(create=create)
        try:
            operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            try:
                fcntl.flock(self._lock_fd, operation | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RemoteAuthStateRefusal("Another Remote Auth lifecycle writer holds the owner lock.") from exc
            self._locked = True
            self._shared = shared
            self._source_review_operation = None
            self._assert_current()
            yield self
            self._assert_current()
        finally:
            self._locked = False
            self._shared = False
            self._source_review_operation = None
            if self._lock_fd >= 0:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(self._lock_fd)
                    self._lock_fd = -1
            if self._directory_fd >= 0:
                os.close(self._directory_fd)
                self._directory_fd = -1

    def _assert_current(self) -> None:
        _require(self._locked and self._directory_fd >= 0 and self._lock_fd >= 0,
                 "Remote Auth owner lock is not held.")
        root_info = os.fstat(self._directory_fd)
        named_root = self._stat_directory(self.root, exact_mode=0o700)
        _require(
            self._root_identity == (root_info.st_dev, root_info.st_ino)
            == (named_root.st_dev, named_root.st_ino),
            "Remote Auth owner directory identity changed.",
        )
        try:
            named_lock = os.stat("lifecycle.lock", dir_fd=self._directory_fd, follow_symlinks=False)
        except OSError as exc:
            raise RemoteAuthStateRefusal("Stable Remote Auth owner lock path disappeared.") from exc
        lock_info = os.fstat(self._lock_fd)
        _require(
            stat.S_ISREG(named_lock.st_mode)
            and named_lock.st_nlink == 1
            and named_lock.st_uid == self.owner_uid
            and named_lock.st_gid == self.owner_gid
            and stat.S_IMODE(named_lock.st_mode) == 0o600
            and (named_lock.st_dev, named_lock.st_ino) == (lock_info.st_dev, lock_info.st_ino),
            "Stable Remote Auth owner lock path was substituted.",
        )

    def _read_json(self, name: str) -> dict[str, object]:
        self._assert_current()
        fd = -1
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=self._directory_fd,
            )
            info = os.fstat(fd)
            named = os.stat(name, dir_fd=self._directory_fd, follow_symlinks=False)
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == self.owner_uid
                and info.st_gid == self.owner_gid
                and stat.S_IMODE(info.st_mode) == 0o600
                and (info.st_dev, info.st_ino) == (named.st_dev, named.st_ino)
                and 0 < info.st_size <= MAX_RECORD_BYTES,
                "Remote Auth journal record is unsafe or oversized.",
            )
            raw = os.read(fd, MAX_RECORD_BYTES + 1)
            _require(len(raw) == info.st_size, "Remote Auth journal record read was incomplete.")
            value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_pairs)
            _require(isinstance(value, dict) and _canonical(value) == raw,
                     "Remote Auth journal record is not canonical.")
            return value
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise RemoteAuthStateRefusal("Remote Auth journal record is corrupt or unavailable.") from exc
        finally:
            if fd >= 0:
                os.close(fd)

    def _write_state(self, value: dict[str, object]) -> None:
        self._assert_current()
        _require(not self._shared, "Remote Auth state writes require exclusive custody.")
        try:
            current = os.stat("state.json", dir_fd=self._directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        except OSError as exc:
            raise RemoteAuthStateRefusal("Remote Auth state path is unavailable.") from exc
        if current is not None:
            _require(
                stat.S_ISREG(current.st_mode)
                and current.st_uid == self.owner_uid
                and current.st_gid == self.owner_gid
                and current.st_nlink == 1
                and stat.S_IMODE(current.st_mode) == 0o600,
                "Existing Remote Auth state inode is unsafe.",
            )
        name = f".state-{uuid.uuid4().hex}.tmp"
        data = _canonical(value)
        _require(0 < len(data) <= MAX_RECORD_BYTES, "Remote Auth state exceeded its size limit.")
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self._directory_fd,
            )
            try:
                info = os.fstat(fd)
                _require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == self.owner_uid
                    and info.st_gid == self.owner_gid
                    and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o600,
                    "Temporary Remote Auth state inode is unsafe.",
                )
                offset = 0
                while offset < len(data):
                    written = os.write(fd, data[offset:])
                    _require(written > 0, "Remote Auth state write was incomplete.")
                    offset += written
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(
                name,
                "state.json",
                src_dir_fd=self._directory_fd,
                dst_dir_fd=self._directory_fd,
            )
            os.fsync(self._directory_fd)
        except OSError as exc:
            raise RemoteAuthStateRefusal("Remote Auth state update failed; state is held.") from exc
        self._assert_current()

    def _read_state(self) -> dict[str, object]:
        return self._read_json("state.json")

    def _verify_reservation(self) -> None:
        self._assert_current()
        self._assert_protected_parent(create=False)
        reservation_info = self._stat_directory(self.reservation_root, exact_mode=0o700)
        directory_fd = os.open(
            self.reservation_root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        marker_fd = -1
        try:
            opened_info = os.fstat(directory_fd)
            _require((opened_info.st_dev, opened_info.st_ino)
                     == (reservation_info.st_dev, reservation_info.st_ino),
                     "Remote Auth reservation index changed while opening.")
            marker_fd = os.open(
                self.reservation.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=directory_fd,
            )
            marker_info = os.fstat(marker_fd)
            named_info = os.stat(
                self.reservation.name, dir_fd=directory_fd, follow_symlinks=False
            )
            _require(
                stat.S_ISREG(marker_info.st_mode)
                and marker_info.st_uid == self.owner_uid
                and marker_info.st_gid == self.owner_gid
                and marker_info.st_nlink == 1
                and stat.S_IMODE(marker_info.st_mode) == 0o600
                and (marker_info.st_dev, marker_info.st_ino)
                == (named_info.st_dev, named_info.st_ino)
                and 0 < marker_info.st_size <= MAX_RECORD_BYTES,
                "Remote Auth reservation marker inode is unsafe.",
            )
            raw = os.read(marker_fd, MAX_RECORD_BYTES + 1)
            _require(len(raw) == marker_info.st_size, "Remote Auth reservation read was incomplete.")
            marker = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_pairs)
            expected = {
                "schemaVersion": 3 if self.production else 2,
                "scopeSha256": _scope_hash(self.scope),
                "ownerRepo": self.owner_repo,
                "appSlug": self.app_slug,
                "environment": self.environment,
                "storeId": self.store_id,
            }
            _require(marker == expected and _canonical(marker) == raw,
                     "Remote Auth reservation marker belongs to another immutable scope.")
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise RemoteAuthStateRefusal("Remote Auth reservation marker is corrupt or unavailable.") from exc
        finally:
            if marker_fd >= 0:
                os.close(marker_fd)
            os.close(directory_fd)
        self._assert_current()

    def reserve(self) -> dict[str, object]:
        self._assert_current()
        _require(not self._shared, "Remote Auth reservation requires exclusive custody.")
        self._assert_protected_parent(create=False)
        _require(
            os.listdir(self._directory_fd) == ["lifecycle.lock"],
            "Existing Remote Auth owner state cannot be reinitialized.",
        )
        reservation_info = self._stat_directory(self.reservation_root, exact_mode=0o700)
        reservation_dir_fd = -1
        reservation_fd = -1
        marker_identity: tuple[int, int] | None = None
        try:
            reservation_dir_fd = os.open(
                self.reservation_root,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
            opened_info = os.fstat(reservation_dir_fd)
            _require((opened_info.st_dev, opened_info.st_ino)
                     == (reservation_info.st_dev, reservation_info.st_ino),
                     "Remote Auth reservation index changed while opening.")
            reservation_fd = os.open(
                self.reservation.name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=reservation_dir_fd,
            )
        except FileExistsError as exc:
            if reservation_dir_fd >= 0:
                os.close(reservation_dir_fd)
                reservation_dir_fd = -1
            raise RemoteAuthStateRefusal(
                "Remote Auth app/environment is already reserved; never reclaim the scope automatically."
            ) from exc
        except OSError as exc:
            if reservation_dir_fd >= 0:
                os.close(reservation_dir_fd)
                reservation_dir_fd = -1
            raise RemoteAuthStateRefusal("Could not durably reserve the Remote Auth app/environment.") from exc

        marker = {
            "schemaVersion": 3 if self.production else 2,
            "scopeSha256": _scope_hash(self.scope),
            "ownerRepo": self.owner_repo,
            "appSlug": self.app_slug,
            "environment": self.environment,
            "storeId": self.store_id,
        }
        try:
            marker_info = os.fstat(reservation_fd)
            _require(
                stat.S_ISREG(marker_info.st_mode)
                and marker_info.st_uid == self.owner_uid
                and marker_info.st_gid == self.owner_gid
                and marker_info.st_nlink == 1
                and stat.S_IMODE(marker_info.st_mode) == 0o600,
                "Remote Auth reservation marker inode is unsafe.",
            )
            marker_identity = (marker_info.st_dev, marker_info.st_ino)
            raw = _canonical(marker)
            offset = 0
            while offset < len(raw):
                written = os.write(reservation_fd, raw[offset:])
                _require(written > 0, "Remote Auth reservation write was incomplete.")
                offset += written
            os.fsync(reservation_fd)
            os.fsync(reservation_dir_fd)
        except OSError as exc:
            raise RemoteAuthStateRefusal("Remote Auth reservation write failed; generic effects remain blocked.") from exc
        finally:
            if reservation_fd >= 0:
                os.close(reservation_fd)
            if reservation_dir_fd >= 0:
                os.close(reservation_dir_fd)
        self._assert_protected_parent(create=False)
        named_reservation_dir = self._stat_directory(self.reservation_root, exact_mode=0o700)
        _require((named_reservation_dir.st_dev, named_reservation_dir.st_ino)
                 == (reservation_info.st_dev, reservation_info.st_ino),
                 "Remote Auth reservation index changed during marker write.")
        check_dir_fd = os.open(
            self.reservation_root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            check_dir_info = os.fstat(check_dir_fd)
            _require((check_dir_info.st_dev, check_dir_info.st_ino)
                     == (reservation_info.st_dev, reservation_info.st_ino),
                     "Remote Auth reservation index changed during verification.")
            marker_info = os.stat(
                self.reservation.name, dir_fd=check_dir_fd, follow_symlinks=False
            )
        finally:
            os.close(check_dir_fd)
        _require(
            marker_identity == (marker_info.st_dev, marker_info.st_ino)
            and stat.S_ISREG(marker_info.st_mode)
            and marker_info.st_uid == self.owner_uid
            and marker_info.st_gid == self.owner_gid
            and marker_info.st_nlink == 1
            and stat.S_IMODE(marker_info.st_mode) == 0o600,
            "Remote Auth reservation marker path was substituted.",
        )

        state = {
            "schemaVersion": 4 if self.production else 2,
            "scope": self.scope,
            "scopeSha256": _scope_hash(self.scope),
            "release": self.release,
            "storeId": self.store_id,
            "phase": "reserved",
            "sequence": 0,
            "pending": None,
            "resourceIdentity": None,
            "lastResult": None,
        }
        if self.production:
            state["publicIngress"] = None
        self._write_state(state)
        return state

    def _expected_identity(self) -> dict[str, str]:
        return {
            key: value for key, value in {**self.scope, **self.release}.items()
            if key not in {"schemaVersion", "ownerRepo", "appSlug", "environment"}
        }

    def _validate_evidence(self, evidence: dict[str, str]) -> dict[str, str]:
        _require(
            isinstance(evidence, dict) and 0 < len(evidence) <= 32
            and all(
                isinstance(key, str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", key) is not None
                and not re.search(r"secret|token|password|credential|privatekey", key, re.IGNORECASE)
                and isinstance(value, str) and len(value) <= 1024
                for key, value in evidence.items()
            ), "Remote Auth completion evidence contains an invalid field.",
        )
        roots = {
            field: _safe_sha(evidence.get(field), field)
            for field in ("dataRootObservationSha256", "controlRootObservationSha256")
        }
        _require(len(set(roots.values())) == 2, "Remote Auth protected root observations must be distinct.")
        return roots

    def begin(self, action: str, *, public_plan: dict | None = None,
              public_intent: dict | None = None,
              connector_intent: dict | None = None,
              recovery_intent: dict | None = None,
              rollout_intent: dict | None = None) -> dict[str, object]:
        self._assert_current()
        _require(not self._shared, "Remote Auth transition requires exclusive custody.")
        observed = self.inspect()
        _require(observed["phase"] != "HOLD", "Unresolved Remote Auth journal state holds this scope.")
        state = self._read_state()
        next_phase = PHASE_TRANSITIONS.get((state["phase"], action))
        _require(next_phase is not None, "Remote Auth phase transition is unsupported.")
        pending = {
            "operationId": uuid.uuid4().hex,
            "sequence": state["sequence"] + 1,
            "action": action,
            "fromPhase": state["phase"],
            "toPhase": next_phase,
        }
        if action == "rollout":
            from .remote_auth_public import digest
            _validate_rollout_intent(rollout_intent, production=self.production)
            public = state.get("publicIngress")
            _require(rollout_intent["predecessor"] == {
                         key: state["release"][key] for key in ("specSha256", "imageConfigIdSha256")}
                     and rollout_intent["sequence"] == state["sequence"]
                     and rollout_intent["publicRecordSha256"] == (digest(public) if public is not None else None)
                     and rollout_intent["restorePublic"] is (public is not None and public["exposure"] == "open"),
                     "Remote Auth rollout intent no longer matches committed custody.")
            pending.update(rolloutIntent=rollout_intent, rolloutSteps=[])
        else:
            _require(rollout_intent is None, "Unexpected remote Auth rollout intent.")
        # The intent and current committed state share one atomic durable record.
        # No host effect may start until this write and its parent fsync return.
        if public_plan is not None:
            from .remote_auth_public import ProtectedPublicPlan, new_public_record
            _require(action == "prepare" and state["schemaVersion"] in (2, 4)
                     and state.get("publicIngress") is None,
                     "Public opt-in requires fresh preparation.")
            plan = ProtectedPublicPlan.from_payload(public_plan)
            plan.verify_candidate(self.scope)
            if not self.production:
                state["schemaVersion"] = 3
            state["publicIngress"] = new_public_record(plan)
        if action.startswith("public-"):
            from .remote_auth_public import validate_public_intent
            _require(state.get("publicIngress") is not None, "Protected public ingress was not prepared.")
            validate_public_intent(public_intent, action, record=state["publicIngress"])
            pending["publicIntent"] = public_intent
            pending["publicSteps"] = []
        else:
            _require(public_intent is None, "Private transition cannot accept a public intent.")
        if action == "connector-maintenance":
            from .remote_auth_public import validate_connector_maintenance_intent
            from .remote_auth_public_scope import owner_records
            _require(self.production and state.get("publicIngress") is not None,
                     "Connector maintenance requires a protected Production owner.")
            validate_connector_maintenance_intent(connector_intent, record=state["publicIngress"],
                                                  spec_sha256=state["release"]["specSha256"])
            owners = owner_records(state["publicIngress"]["plan"]["scope"],
                                   owner_root=self.owner_root, uid=self.owner_uid, gid=self.owner_gid)
            _require(len(owners) == 1 and owners[0]["ownerSlot"] == self.root.name
                     and owners[0]["pending"] is None and not owners[0]["interrupted"],
                     "Connector maintenance requires exactly one closed protected owner.")
            pending["connectorIntent"] = connector_intent
        else:
            _require(connector_intent is None, "Unexpected connector maintenance intent.")
        if action == "recovery-source-review":
            prior = state["lastResult"]["evidence"]
            _require(not self.production and state.get("publicIngress") is None
                     and isinstance(prior.get("backupId"), str)
                     and re.fullmatch(r"[0-9a-f]{32}", prior["backupId"]) is not None
                     and isinstance(prior.get("backupInventorySha256"), str)
                     and HEX_RE.fullmatch(prior["backupInventorySha256"]) is not None,
                     "Exact stopped private source backup required for recovery review.")
        if action == "isolated-recovery-proof":
            validate_isolated_recovery_intent(recovery_intent, scope=self.scope, release=self.release)
            prior = state["lastResult"]["evidence"]
            _require(prior.get("backupId") == recovery_intent["backupId"]
                     and prior.get("backupInventorySha256") == recovery_intent["backupInventorySha256"]
                     and prior.get("scopeIdentitySha256") == recovery_intent["sourceScopeSha256"]
                     and (state.get("publicIngress") is None or
                          state["publicIngress"]["exposure"] in ("unconfigured", "configured-closed")),
                     "Exact committed closed source and reviewed backup required.")
            pending["recoveryIntent"] = recovery_intent
            pending["recoverySteps"] = []
            pending["recoveryJobs"] = {}
        else:
            _require(recovery_intent is None, "Unexpected isolated recovery intent.")
        state["pending"] = pending
        self._write_state(state)
        if action == "recovery-source-review":
            self._source_review_operation = pending["operationId"]
        return pending

    def record_rollout_step(self, operation_id: str, name: str, sha256: str) -> None:
        self._assert_current()
        _require(not self._shared, "Remote Auth rollout requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "rollout",
                 "Rollout observation does not match the outstanding intent.")
        intent, steps = pending["rolloutIntent"], pending["rolloutSteps"]
        order = _rollout_steps(intent)
        _require(len(steps) < len(order) and order[len(steps)] == name, "Rollout step is not next.")
        _require("rolloutRecovery" not in pending or "verificationSha256" in pending["rolloutRecovery"],
                 "Recovery proof is required before successor admission.")
        if name == "rehearsal-verified":
            effects = pending.get("effects", {})
            _require({"jobRehearsalContainerId", "jobRehearsalConfigSha256", "jobRehearsalClosed"} <= set(effects)
                     and effects["jobRehearsalClosed"] == "yes",
                     "Rehearsal observation requires a closed, attributed job.")
        self._validate_rollout_observation(intent, name, sha256, pending.get("rolloutRecovery"))
        state = self._read_state()
        state["pending"]["rolloutSteps"].append({"name": name, "sha256": sha256})
        self._write_state(state)

    @staticmethod
    def _validate_rollout_observation(intent: dict, name: str, sha256: str, recovery: dict | None = None) -> None:
        _safe_sha(sha256, "rollout observation")
        bound = {"migration-intent": "capabilitySha256", "schema-verified": "targetSchemaSha256",
                 "window-verified": "successorWindowSha256"}
        source = recovery if recovery is not None and name == "window-verified" else intent
        _require(name not in bound or sha256 == source[bound[name]],
                 "Rollout observation differs from the reviewed intent.")

    def begin_rollout_recovery(self, operation_id: str, identity: dict) -> None:
        """Bind a freshly authorized successor to the held committed migration."""
        self._assert_current()
        _require(not self._shared, "Remote Auth rollout requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "rollout",
                 "Rollout recovery does not match the outstanding intent.")
        steps = [step["name"] for step in pending["rolloutSteps"]]
        _require("migration-intent" in steps and "private-health" not in steps,
                 "Only a launched migration before private admission can select a recovery successor.")
        intent = pending["rolloutIntent"]
        prior = pending.get("rolloutRecovery")
        previous = (prior or intent)["successor"]["imageConfigIdSha256"]
        replaced = list(prior["replaced"]) if prior else []
        if previous != identity.get("successor", {}).get("imageConfigIdSha256"):
            replaced = [*replaced, previous][-ROLLOUT_REPLACED_LIMIT:]
        recovery = {**identity, "attempt": prior["attempt"] + 1 if prior else 1, "replaced": replaced}
        _require("verificationSha256" not in recovery, "Recovery proof is recorded separately.")
        _validate_rollout_recovery(recovery, intent, production=self.production)
        state = self._read_state()
        state["pending"]["rolloutRecovery"] = recovery
        # The stopped replacement app, and an unproven replay of a legacy migration,
        # were already removed by the lock holder. Migration identity is retained.
        dropped = ("app", "jobRehearsal") if intent["version"] == 1 else ("app",)
        if "effects" in state["pending"]:
            state["pending"]["effects"] = {
                key: value for key, value in state["pending"]["effects"].items()
                if key not in {prefix + suffix for prefix in dropped
                               for suffix in ("ContainerId", "ConfigSha256", "Closed")}}
        self._write_state(state)

    def record_rollout_recovery_verified(self, operation_id: str, sha256: str) -> None:
        self._assert_current()
        _require(not self._shared, "Remote Auth rollout requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "rollout"
                 and "rolloutRecovery" in pending
                 and "verificationSha256" not in pending["rolloutRecovery"],
                 "Rollout recovery proof does not match the outstanding recovery.")
        _safe_sha(sha256, "recovery verification")
        steps = {step["name"]: step["sha256"] for step in pending["rolloutSteps"]}
        if pending["rolloutIntent"]["version"] == 2:
            _require(steps.get("rehearsal-verified") == sha256,
                     "Recovered store differs from its recorded rehearsal.")
        else:
            _require(pending.get("effects", {}).get("jobRehearsalClosed") == "yes",
                     "Legacy recovery requires a closed, attributed replay of the original migration.")
        state = self._read_state()
        state["pending"]["rolloutRecovery"]["verificationSha256"] = sha256
        self._write_state(state)

    def commit_rollout(self, operation_id: str, *, evidence: dict[str, str],
                       public_update: dict | None = None, rolled_back: bool = False) -> dict[str, object]:
        from .remote_auth_public import validate_public_record

        self._assert_current()
        _require(not self._shared, "Remote Auth rollout requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "rollout",
                 "Rollout commit does not match the outstanding intent.")
        intent = pending["rolloutIntent"]
        names = [step["name"] for step in pending["rolloutSteps"]]
        if rolled_back:
            _require("closed" in names and "private-health" not in names,
                     "Predecessor restore is only admitted after proven closure and before successor admission.")
        else:
            _require(len(names) == len(_rollout_steps(intent)), "Required rollout observations are incomplete.")
        recovery = pending.get("rolloutRecovery")
        _require(recovery is None or (not rolled_back and "verificationSha256" in recovery),
                 "A recovered rollout can only commit its verified successor.")
        state = self._read_state()
        review = (state["lastResult"]["evidence"].get("productionRecoveryReviewSha256") if rolled_back
                  else (recovery or intent)["recoveryReviewSha256"])
        _require(self._validate_evidence(evidence) == state["resourceIdentity"]
                 and evidence.get("productionRecoveryReviewSha256") == review,
                 "Rollout evidence changed protected roots or recovery review.")
        previous = state.get("publicIngress")
        expected = previous
        if previous is not None and previous["exposure"] == "open":
            expected = {**previous, "exposure": "configured-closed",
                        "openConfigSha256": None, "socketIdentity": None}
        _require(public_update == expected, "Rollout must preserve the exact public binding with traffic closed.")
        if expected is not None:
            validate_public_record(expected, self.scope)
            state["publicIngress"] = expected
        effects = pending.get("effects", {})
        if not rolled_back:
            if intent["sourceSchemaSha256"] != intent["targetSchemaSha256"]:
                _require({"jobMigrateContainerId", "jobMigrateConfigSha256", "jobMigrateClosed"} <= set(effects),
                         "Rollout has no exact retained migration job.")
            if intent["version"] == 2 or recovery is not None:
                _require({"jobRehearsalContainerId", "jobRehearsalConfigSha256", "jobRehearsalClosed"} <= set(effects),
                         "Rollout has no exact closed rehearsal job.")
            for effect in effects:
                if effect.startswith("job") and effect.endswith("ContainerId"):
                    _require(effects.get(effect.removesuffix("ContainerId") + "Closed") == "yes",
                             "Rollout job closure has not been verified.")
        release = intent["predecessor"] if rolled_back else rollout_release(pending)
        result = {**pending, "evidence": evidence, **({"rolloutRolledBack": True} if rolled_back else {})}
        state.update(release={**state["release"], **release},
                     phase=pending["fromPhase" if rolled_back else "toPhase"],
                     sequence=pending["sequence"], lastResult=result, pending=None)
        self._write_state(state)
        self.spec_sha256 = release["specSha256"]
        self.image_config_id_sha256 = release["imageConfigIdSha256"]
        self.release = state["release"]
        return state

    def record_isolated_recovery_runtime(self, operation_id: str, runtime: dict) -> None:
        self._assert_current()
        _require(not self._shared, "Isolated runtime attribution requires exclusive owner custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "isolated-recovery-proof"
                 and len(pending["recoverySteps"]) == 6 and "recoveryRuntime" not in pending,
                 "Exact completed destination required before isolated runtime creation.")
        validate_isolated_recovery_runtime(runtime)
        _require(runtime["syntheticProvider"] is None or self.environment == "disposable",
                 "Synthetic recovery provider is disposable-only.")
        state = self._read_state()
        state["pending"]["recoveryRuntime"] = runtime
        self._write_state(state)

    def record_isolated_recovery_job(self, operation_id: str, role: str, container_id: str,
                                      config_sha256: str) -> None:
        self._assert_current()
        _require(not self._shared, "Isolated recovery job attribution requires exclusive owner custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "isolated-recovery-proof",
                 "Exact outstanding isolated recovery operation required.")
        _require(role in RECOVERY_JOB_STAGES and RECOVERY_JOB_STAGES[role] == len(pending["recoverySteps"])
                 and role not in pending["recoveryJobs"]
                 and (role not in ("app","proxy") or "recoveryRuntime" in pending),
                 "Recovery job is not in the exact next stage.")
        state = self._read_state()
        jobs = state["pending"]["recoveryJobs"]
        jobs[role] = {"containerId": container_id, "configSha256": config_sha256, "closed": False}
        validate_isolated_recovery_jobs(jobs, state["pending"]["recoverySteps"])
        self._write_state(state)

    def record_isolated_recovery_job_closed(self, operation_id: str, role: str,
                                             container_id: str, config_sha256: str) -> None:
        self._assert_current()
        _require(not self._shared, "Isolated recovery job closure requires exclusive owner custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "isolated-recovery-proof"
                 and pending["recoveryJobs"].get(role) == {
                     "containerId": container_id, "configSha256": config_sha256, "closed": False},
                 "Recovery closure does not identify the exact retained effect.")
        state = self._read_state()
        state["pending"]["recoveryJobs"][role]["closed"] = True
        self._write_state(state)

    def record_isolated_recovery_step(self, operation_id: str, name: str, observation_sha256: str) -> None:
        self._assert_current()
        _require(not self._shared, "Recovery observation requires exclusive owner custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "isolated-recovery-proof",
                 "Exact outstanding isolated recovery proof required.")
        state = self._read_state()
        steps = state["pending"]["recoverySteps"]
        if name == "isolatedServing":
            _require("recoveryRuntime" in state["pending"] and
                     all(role in state["pending"]["recoveryJobs"] and not state["pending"]["recoveryJobs"][role]["closed"]
                         for role in ("app","proxy")), "Isolated serving must bind exact live proof resources.")
        steps.append({"name": name, "sha256": observation_sha256})
        validate_isolated_recovery_steps(steps)
        validate_isolated_recovery_jobs(state["pending"]["recoveryJobs"], steps)
        self._write_state(state)

    def commit_isolated_recovery_proof(self, operation_id: str, *, source_material_sha256: str,
                                       closed_proof_sha256: str) -> dict:
        self._assert_current()
        _require(not self._shared, "Recovery completion requires exclusive owner custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "isolated-recovery-proof",
                 "Exact outstanding isolated recovery proof required.")
        steps = pending["recoverySteps"]
        _require(len(steps) == len(RECOVERY_PROOF_STEPS)
                 and steps[-1]["sha256"] == _safe_sha(closed_proof_sha256, "closed proof")
                 and pending["recoveryIntent"]["sourceMaterialSha256"] ==
                     _safe_sha(source_material_sha256, "unchanged source material"),
                 "Isolated proof closure or original source preservation has not been established.")
        state = self._read_state()
        # Preserve the original source runtime evidence byte-for-byte. The
        # result is a closed isolated proof, never permission to resume or
        # replace source data, and is not a recovered-store admission.
        state["lastResult"] = {**pending, "evidence": state["lastResult"]["evidence"]}
        state["sequence"] = pending["sequence"]
        state["pending"] = None
        self._write_state(state)
        return state

    def begin_connector_maintenance(self, spec: dict, facts: dict) -> dict:
        from .remote_auth_public import connector_maintenance_intent
        self._assert_current()
        observed = self.inspect()
        _require(self.production and observed.get("publicIngress") is not None
                 and observed["phase"] in ("stopped", "enrolled-stopped"),
                 "Exact closed Production owner required for connector maintenance.")
        intent = connector_maintenance_intent(spec, observed["publicIngress"], facts)
        return self.begin("connector-maintenance", connector_intent=intent)

    def record_connector_successor(self, operation_id: str, successor_spec: dict, facts: dict) -> dict:
        from .remote_auth_public import connector_maintenance_result
        self._assert_current()
        _require(not self._shared, "Connector successor requires exclusive custody.")
        observed = self.inspect()
        pending = observed.get("pending")
        _require(observed["holdReasons"] == ["pending-operation"] and isinstance(pending, dict)
                 and pending["operationId"] == operation_id
                 and pending["action"] == "connector-maintenance"
                 and "connectorResult" not in pending,
                 "Connector successor does not match outstanding intent.")
        result = connector_maintenance_result(pending["connectorIntent"], successor_spec, facts)
        state = self._read_state()
        state["pending"]["connectorResult"] = result
        self._write_state(state)
        return result

    def commit_connector_maintenance(self, operation_id: str, successor_spec: dict, facts: dict) -> dict:
        from .remote_auth_public import connector_maintenance_result, validate_public_record
        self._assert_current()
        _require(not self._shared, "Connector commit requires exclusive custody.")
        observed = self.inspect()
        pending = observed.get("pending")
        _require(observed["holdReasons"] == ["pending-operation"] and isinstance(pending, dict)
                 and pending["operationId"] == operation_id
                 and pending["action"] == "connector-maintenance" and "connectorResult" in pending,
                 "Exact durably attributed connector successor required.")
        result = connector_maintenance_result(pending["connectorIntent"], successor_spec, facts)
        _require(result == pending["connectorResult"], "Connector successor changed before commit.")
        state = self._read_state()
        updated = {**state["publicIngress"], "plan": result["newPlan"]}
        validate_public_record(updated, self.scope)
        # Keep exact private runtime and enrollment evidence. Only the
        # public plan's connector identity and full spec hash advance.
        state["release"] = {**state["release"], "specSha256": result["newSpecSha256"]}
        state["publicIngress"] = updated
        state["lastResult"] = {**pending, "evidence": state["lastResult"]["evidence"]}
        state["sequence"] = pending["sequence"]
        state["pending"] = None
        self._write_state(state)
        self.spec_sha256 = result["newSpecSha256"]
        self.release = state["release"]
        return state

    def reconstruct_connector_successor(self, operation_id: str, old_spec: dict,
                                        facts: dict) -> tuple[dict, dict]:
        """Read-only reconstruction from the exact last committed delta.

        The caller holds ordered host/owner locks and must independently prove
        current connector/closed runtime/provider custody. No retry, adoption,
        journal mutation, or general old-plan compatibility is granted.
        """
        from .remote_auth_public import digest, connector_maintenance_result
        self._assert_current()
        self._verify_reservation()
        _require(self.production and digest(old_spec) == self.spec_sha256,
                 "Exact original Production specification required for reconstruction.")
        raw = self._read_state()
        last = raw.get("lastResult")
        _require(raw.get("pending") is None and isinstance(last, dict)
                 and last.get("action") == "connector-maintenance"
                 and last.get("operationId") == operation_id
                 and raw.get("phase") in ("stopped", "enrolled-stopped"),
                 "Exact last committed closed connector operation required.")
        intent = last.get("connectorIntent")
        result = last.get("connectorResult")
        _require(isinstance(intent, dict) and isinstance(result, dict)
                 and intent.get("oldSpecSha256") == self.spec_sha256
                 and intent.get("oldPlan") == old_spec.get("publicIngress")
                 and intent.get("facts") == facts,
                 "Original connector intent does not match reconstruction review.")
        successor = {**old_spec, "publicIngress": result["newPlan"]}
        _require(connector_maintenance_result(intent, successor, facts) == result,
                 "Committed successor differs from exact reviewed delta.")
        new_release = {**self.release, "specSha256": result["newSpecSha256"]}
        _require(raw.get("release") == new_release,
                 "Committed connector release has unrelated changes.")
        old_release, old_sha = self.release, self.spec_sha256
        try:
            # In-memory expected identity only. Full standard inspect still
            # verifies scope/reservation/transition/marker/evidence and HOLD.
            self.release = new_release
            self.spec_sha256 = result["newSpecSha256"]
            observed = self.inspect()
            _require(not observed["holdReasons"] and observed["lastResult"] == last,
                     "Committed connector reconstruction is held or uncertain.")
            return successor, observed
        finally:
            self.release, self.spec_sha256 = old_release, old_sha

    @staticmethod
    def _validate_effects(effects: object) -> None:
        # Only bounded, non-secret identities of host-created effects. This
        # is part of the single outstanding intent, not a recovery history.
        _require(isinstance(effects, dict) and len(effects) <= 24,
                 "Remote Auth effect identity record is malformed.")
        for key, value in effects.items():
            _require(isinstance(key, str) and isinstance(value, str) and (
                (re.fullmatch(r"(?:app|rollbackApp|caddy|job(?:Chown|Init|Arm|Enroll|Rotate|Backup|SourceReview|Rehearsal|Migrate))(?:ContainerId|ConfigSha256)", key)
                 is not None and HEX_RE.fullmatch(value) is not None)
                or (key in ("networkId", "proxyConfigSha256", "publicScopeRootSha256",
                               "publicSocketRootSha256", "rolloutBackupInventorySha256") and HEX_RE.fullmatch(value) is not None)
                or (key == "rolloutBackupId" and re.fullmatch(r"[0-9a-f]{32}", value) is not None)
                or (re.fullmatch(r"job(?:Chown|Init|Arm|Enroll|Rotate|Backup|SourceReview|Rehearsal|Migrate)Closed", key) is not None
                    and value == "yes")),
                "Remote Auth effect identity record is malformed.")

    def record_effects(self, operation_id: str, effects: dict[str, str]) -> None:
        self._assert_current()
        _require(not self._shared, "Remote Auth effect recording requires exclusive custody.")
        observed = self.inspect()
        _require(observed["holdReasons"] == ["pending-operation"] and
                 observed["pending"]["operationId"] == operation_id,
                 "Remote Auth effect does not match the outstanding intent.")
        state = self._read_state()
        pending = state["pending"]
        _require(pending["action"] not in ("connector-maintenance", "isolated-recovery-proof"),
                 "Special custody transition requires its exact typed record.")
        self._validate_effects(effects)
        _require(pending["action"] == "rollout" or not any(key.startswith(("rolloutBackup", "rollbackApp", "jobRehearsal"))
                                                           for key in effects),
                 "Backup or restore attribution requires an exact rollout intent.")
        _require(not any(key.startswith("jobRehearsal") for key in effects) or (
            pending["action"] == "rollout" and (
                (pending["rolloutIntent"]["version"] == 2 and
                 [step["name"] for step in pending["rolloutSteps"]] == ["closed", "backup-verified"])
                or (pending["rolloutIntent"]["version"] == 1 and "rolloutRecovery" in pending
                    and "verificationSha256" not in pending["rolloutRecovery"]))),
            "Rehearsal effects require a verified backup and exact rollout intent.")
        _require(not any(key.startswith("jobMigrate") for key in effects) or (
            pending["action"] == "rollout" and any(
                step["name"] == "migration-intent" for step in pending["rolloutSteps"])),
            "Rollout migration effects require the durable migration intent.")
        prior = pending.get("effects", {})
        if pending["action"] == "recovery-source-review":
            _require(self._source_review_operation == operation_id,
                     "Source review attribution requires the original lock holder.")
        _require(all(key.startswith("jobSourceReview") == (pending["action"] == "recovery-source-review")
                     for key in effects), "Source-review effects require exact review intent.")
        _require(not set(prior).intersection(effects),
                 "Remote Auth effect identity cannot be overwritten.")
        merged = {**prior, **effects}
        self._validate_effects(merged)
        for prefix in ("app", "rollbackApp", "caddy", "jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate",
                       "jobBackup", "jobSourceReview", "jobRehearsal", "jobMigrate"):
            _require((prefix + "ContainerId" in merged) == (prefix + "ConfigSha256" in merged)
                     and (prefix + "Closed" not in merged or prefix + "ContainerId" in merged),
                     "Remote Auth effect identity or closure is incomplete.")
        pending["effects"] = merged
        self._write_state(state)

    def finish_source_review(self, operation_id: str) -> None:
        # This is only the successful, same-holder finalization of an
        # observation, not a general cancellation/recovery API. The driver
        # has verified exact clean job exit, removal and unchanged source
        # custody under the same locks. No lifecycle receipt is replaced.
        self._assert_current()
        _require(not self._shared and self._source_review_operation == operation_id,
                 "Source review completion requires its original exclusive lock holder.")
        observed = self.inspect()
        pending = observed.get("pending")
        _require(observed["holdReasons"] == ["pending-operation"]
                 and isinstance(pending, dict) and pending["action"] == "recovery-source-review"
                 and pending["operationId"] == operation_id
                 and set(pending.get("effects", {})) == {
                     "jobSourceReviewContainerId", "jobSourceReviewConfigSha256", "jobSourceReviewClosed"}
                 and pending["effects"]["jobSourceReviewClosed"] == "yes",
                 "Exact clean attributed source review closure required.")
        state = self._read_state()
        state["pending"] = None
        self._write_state(state)
        self._source_review_operation = None

    def record_public_step(self, operation_id: str, name: str, observation_sha256: str) -> None:
        from .remote_auth_public import validate_public_steps
        self._assert_current()
        _require(not self._shared, "Public step recording requires exclusive custody.")
        observed = self.inspect()
        _require(observed["holdReasons"] == ["pending-operation"] and
                 observed["pending"]["operationId"] == operation_id and
                 "publicIntent" in observed["pending"],
                 "Public step does not match the outstanding intent.")
        state = self._read_state()
        pending = state["pending"]
        _require("publicRollback" not in pending, "Interrupted rollback cannot resume the original operation.")
        _require(not (pending["action"] == "public-activate" and name in
                      ("reloadIntent", "reloadVerified")) or "publicBinding" in pending,
                 "Exact provider binding must be durable before public reload.")
        steps = pending["publicSteps"] + [{"name": name, "sha256": observation_sha256}]
        validate_public_steps(steps, pending["action"], pending["publicIntent"])
        pending["publicSteps"] = steps
        self._write_state(state)

    def record_public_binding(self, operation_id: str, binding: dict) -> None:
        from .remote_auth_public import validate_provider_binding, PUBLIC_STEPS
        self._assert_current()
        _require(not self._shared, "Public binding recording requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and pending["action"] == "public-activate"
                 and "publicBinding" not in pending and "publicRollback" not in pending and
                 [step["name"] for step in pending["publicSteps"]] ==
                 list(PUBLIC_STEPS["public-activate"][:4]),
                 "Exact completed provider steps required before durable binding.")
        validate_provider_binding(binding)
        state = self._read_state()
        state["pending"]["publicBinding"] = dict(binding)
        self._write_state(state)


    def begin_public_rollback(self, operation_id: str, delta: dict) -> None:
        from .remote_auth_public import validate_public_rollback
        self._assert_current()
        _require(not self._shared, "Protected rollback requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and "publicIntent" in pending and
                 "publicRollback" not in pending, "Exact pending operation permits at most one rollback.")
        rollback = {"delta": delta, "steps": []}
        validate_public_rollback(pending, rollback)
        state = self._read_state()
        state["pending"]["publicRollback"] = rollback
        self._write_state(state)

    def record_public_rollback_step(self, operation_id: str, name: str, sha256: str) -> None:
        from .remote_auth_public import validate_public_rollback
        self._assert_current()
        _require(not self._shared, "Protected rollback requires exclusive custody.")
        observed = self.inspect()
        pending = observed["pending"]
        _require(observed["holdReasons"] == ["pending-operation"] and
                 pending["operationId"] == operation_id and "publicRollback" in pending,
                 "Rollback step differs from the exact pending operation.")
        rollback = pending["publicRollback"]
        updated = {**rollback, "steps": rollback["steps"] + [{"name": name, "sha256": sha256}]}
        validate_public_rollback(pending, updated)
        state = self._read_state()
        state["pending"]["publicRollback"] = updated
        self._write_state(state)

    def record_public_abort_checkpoint(self, operation_id: str, proof: dict) -> dict[str, str]:
        from .remote_auth_public import digest
        from .remote_auth_public_scope import link_value
        self._assert_current()
        _require(not self._shared, "Protected abort checkpoint requires exclusive custody.")
        observed = self.inspect()
        pending = observed.get("pending")
        _require(observed["holdReasons"] == ["pending-operation"] and isinstance(pending, dict)
                 and pending.get("operationId") == operation_id
                 and pending.get("action") == "public-reactivate"
                 and "publicRollback" not in pending and isinstance(proof, dict)
                 and observed["publicIngress"]["exposure"] == "configured-closed",
                 "Exact interrupted public reactivation required for abort checkpoint.")
        checkpoint = {
            "operationId": operation_id,
            "intentSha256": digest(pending["publicIntent"]),
            "proofSha256": digest(proof),
            "scopeLinkSha256": digest(link_value(
                observed["publicIngress"]["plan"]["scope"], self.root.name, pending, observed["publicIngress"])),
        }
        _require(proof.get("operationId") == operation_id
                 and proof.get("intentSha256") == checkpoint["intentSha256"]
                 and proof.get("scopeLinkSha256") == checkpoint["scopeLinkSha256"]
                 and proof.get("configSha256") == pending["publicIntent"]["previousConfigSha256"]
                 and proof.get("dnsRecordSha256") == pending["publicIntent"]["previousDnsSha256"]
                 and proof.get("provider") == {
                     key: observed["publicIngress"]["binding"][key]
                     for key in ("accountId", "zoneId", "tunnelId")}
                 and proof.get("freezeScope") == observed["publicIngress"]["plan"]["scope"]
                 and proof.get("localExposure") == "closed"
                 and (proof.get("scopeLinkState") == "exact"
                      or (proof.get("scopeLinkState") == "missing-after-checkpoint"
                          and "publicAbort" in pending))
                 and proof.get("ownerStateSha256") == digest(observed),
                 "Public abort proof differs from the exact held owner and provider intent.")
        state = self._read_state()
        _require(state.get("pending") == pending and state.get("publicIngress") == observed["publicIngress"],
                 "Public abort owner changed before checkpoint.")
        state["pending"]["publicAbort"] = checkpoint
        self._write_state(state)
        return checkpoint

    def complete_public_abort(self, operation_id: str, checkpoint: dict) -> None:
        self._assert_current()
        _require(not self._shared, "Protected abort completion requires exclusive custody.")
        observed = self.inspect()
        pending = observed.get("pending")
        _require(observed["holdReasons"] == ["pending-operation"] and isinstance(pending, dict)
                 and pending.get("operationId") == operation_id
                 and pending.get("action") == "public-reactivate"
                 and pending.get("publicAbort") == checkpoint
                 and observed["publicIngress"]["exposure"] == "configured-closed",
                 "Exact durably checkpointed public abort required.")
        state = self._read_state()
        _require(state.get("pending") == pending,
                 "Public abort owner changed before finalization.")
        state["pending"] = None
        self._write_state(state)

    def complete(
        self, operation_id: str, *, identity: dict[str, str], evidence: dict[str, str],
        public_update: dict | None = None,
    ) -> dict[str, object]:
        self._assert_current()
        _require(not self._shared, "Remote Auth transition requires exclusive custody.")
        observed = self.inspect()
        _require(
            observed["holdReasons"] == ["pending-operation"]
            and isinstance(observed.get("pending"), dict)
            and observed["pending"].get("operationId") == operation_id,
            "Remote Auth completion does not match an outstanding intent.",
        )
        state = self._read_state()
        pending = state["pending"]
        _require("publicRollback" not in pending, "Rollback retains HOLD; original operation cannot complete.")
        _require(pending["action"] not in ("connector-maintenance", "isolated-recovery-proof", "recovery-source-review", "rollout"),
                 "Special custody transition requires its exact atomic commit.")
        effects = pending.get("effects", {})
        for prefix in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate", "jobBackup", "jobSourceReview"):
            _require(prefix + "ContainerId" not in effects or effects.get(prefix + "Closed") == "yes",
                     "Protected one-shot closure has not been verified.")
        _require(identity == self._expected_identity(), "Remote Auth target, daemon or spec identity drifted.")
        roots = self._validate_evidence(evidence)
        if pending["action"] == "prepare":
            _require(state["resourceIdentity"] is None, "Remote Auth resources were already bound.")
            state["resourceIdentity"] = roots
        else:
            _require(state["resourceIdentity"] == roots, "Remote Auth protected root identity drifted.")
        if state.get("publicIngress") is not None:
            from .remote_auth_public import validate_public_completion
            previous = state["publicIngress"]
            updated = previous if public_update is None else public_update
            validate_public_completion(previous, updated, pending, self.scope)
            if pending["action"].startswith("public-"):
                _require(evidence == state["lastResult"]["evidence"],
                         "Public-only operation cannot replace private runtime evidence.")
            state["publicIngress"] = updated
        else:
            _require(public_update is None, "Private-only state cannot adopt public ingress.")
        # One atomic replacement commits the result, advances the phase, and
        # clears the intent. Historical receipts are not an admission input.
        state["lastResult"] = {**pending, "evidence": evidence}
        state["phase"] = pending["toPhase"]
        state["sequence"] = pending["sequence"]
        state["pending"] = None
        self._write_state(state)
        return state

    def _validate_transition(self, record: object, *, sequence: int) -> None:
        _require(isinstance(record, dict), "Remote Auth transition is missing.")
        _require(
            set(record) - {"effects", "evidence", "publicIntent", "publicSteps", "publicBinding", "publicRollback",
                           "publicAbort",
                           "connectorIntent", "connectorResult", "recoveryIntent", "recoverySteps", "recoveryJobs",
                           "recoveryRuntime", "rolloutIntent", "rolloutSteps", "rolloutRolledBack",
                           "rolloutRecovery"} ==
                {"operationId", "sequence", "action", "fromPhase", "toPhase"}
            and isinstance(record.get("operationId"), str)
            and re.fullmatch(r"[0-9a-f]{32}", record["operationId"]) is not None
            and type(record.get("sequence")) is int and record["sequence"] == sequence
            and all(isinstance(record.get(key), str) for key in ("action", "fromPhase", "toPhase"))
            and PHASE_TRANSITIONS.get((record["fromPhase"], record["action"])) == record["toPhase"],
            "Remote Auth transition is malformed.",
        )
        if "effects" in record:
            self._validate_effects(record["effects"])
            _require(all(key.startswith("jobSourceReview") == (record["action"] == "recovery-source-review")
                         for key in record["effects"]), "Unexpected source-review effects.")
            _require(record["action"] == "rollout" or not any(
                key.startswith(("jobMigrate", "jobRehearsal", "rolloutBackup", "rollbackApp")) for key in record["effects"]),
                "Unexpected rollout effects.")
        if record["action"] == "rollout":
            intent, steps = record.get("rolloutIntent"), record.get("rolloutSteps")
            _validate_rollout_intent(intent, production=self.production)
            order = _rollout_steps(intent)
            recovery = record.get("rolloutRecovery")
            _require(not any(key.startswith("jobRehearsal") for key in record.get("effects", {}))
                     or ((intent["version"] == 2 or recovery is not None)
                         and isinstance(steps, list) and len(steps) >= 2),
                     "Rehearsal effects lack the exact backed-up rollout intent.")
            rolled_back = "rolloutRolledBack" in record
            _require(intent["sequence"] + 1 == sequence and isinstance(steps, list) and
                     len(steps) <= len(order) and
                     ("evidence" not in record or rolled_back or len(steps) == len(order)),
                     "Rollout journal step count or sequence is invalid.")
            for name, observation in zip(order, steps):
                _require(isinstance(observation, dict) and set(observation) == {"name", "sha256"}
                         and observation["name"] == name, "Rollout journal ordering changed.")
                self._validate_rollout_observation(intent, name, observation["sha256"], recovery)
            if "rolloutRecovery" in record:
                _validate_rollout_recovery(recovery, intent, production=self.production)
                proven = {observation["name"]: observation["sha256"] for observation in steps}
                _require("migration-intent" in proven and not rolled_back
                         and ("evidence" not in record or "verificationSha256" in recovery)
                         and (intent["version"] != 2 or "verificationSha256" not in recovery
                              or recovery["verificationSha256"] == proven.get("rehearsal-verified")),
                         "Invalid rollout recovery journal.")
            if rolled_back:
                names = [observation["name"] for observation in steps]
                _require(record["rolloutRolledBack"] is True and "evidence" in record
                         and "closed" in names and "private-health" not in names,
                         "Invalid committed predecessor restore.")
        else:
            _require(not any(key in record for key in ("rolloutIntent", "rolloutSteps", "rolloutRolledBack",
                                                       "rolloutRecovery")),
                     "Unexpected rollout journal fields.")
        if record["action"] == "recovery-source-review":
            _require(not self.production and "evidence" not in record,
                     "Source review is only an outstanding private observation.")
        if record["action"] == "connector-maintenance":
            from .remote_auth_public import (validate_connector_maintenance_intent,
                                             validate_connector_maintenance_result)
            _require(self.production and "effects" not in record,
                     "Invalid protected connector maintenance transition.")
            validate_connector_maintenance_intent(record.get("connectorIntent"))
            if "connectorResult" in record:
                validate_connector_maintenance_result(record["connectorIntent"], record["connectorResult"])
            else:
                _require("evidence" not in record, "Committed connector result is missing.")
        else:
            _require("connectorIntent" not in record and "connectorResult" not in record,
                     "Unexpected connector maintenance record.")
        if record["action"] == "isolated-recovery-proof":
            validate_isolated_recovery_intent(record.get("recoveryIntent"), scope=self.scope, release=self.release)
            validate_isolated_recovery_steps(record.get("recoverySteps"))
            validate_isolated_recovery_jobs(record.get("recoveryJobs"), record["recoverySteps"])
            if "recoveryRuntime" in record:
                validate_isolated_recovery_runtime(record["recoveryRuntime"])
                _require(len(record["recoverySteps"]) >= 6 and
                         (record["recoveryRuntime"]["syntheticProvider"] is None or self.environment == "disposable"),
                         "Unexpected isolated runtime placement.")
            else:
                _require(len(record["recoverySteps"]) <= 6 and not any(
                    role in record["recoveryJobs"] for role in ("app","proxy")),
                    "Isolated serving has no exact runtime binding.")
            _require("effects" not in record and ("evidence" not in record or
                      len(record["recoverySteps"]) == len(RECOVERY_PROOF_STEPS)),
                     "Incomplete isolated proof cannot be a committed result.")
        else:
            _require(not any(key in record for key in ("recoveryIntent", "recoverySteps", "recoveryJobs", "recoveryRuntime")),
                     "Unexpected isolated recovery proof record.")
        if record["action"].startswith("public-"):
            from .remote_auth_public import validate_public_intent, validate_public_steps, validate_provider_binding
            validate_public_intent(record.get("publicIntent"), record["action"])
            validate_public_steps(record.get("publicSteps"), record["action"], record["publicIntent"])
            if "publicBinding" in record:
                _require(record["action"] == "public-activate" and len(record["publicSteps"]) >= 4,
                         "Unexpected durable public provider binding.")
                validate_provider_binding(record["publicBinding"])
            elif record["action"] == "public-activate":
                _require(len(record["publicSteps"]) <= 4,
                         "Public reload has no durable provider binding.")
            if "publicRollback" in record:
                from .remote_auth_public import validate_public_rollback
                _require("evidence" not in record, "Committed operation cannot contain pending rollback.")
                validate_public_rollback(record, record["publicRollback"])
            if "publicAbort" in record:
                from .remote_auth_public import digest
                abort = record["publicAbort"]
                _require(record["action"] == "public-reactivate"
                         and "evidence" not in record
                         and "publicRollback" not in record
                         and isinstance(abort, dict)
                         and set(abort) == {"operationId", "intentSha256", "proofSha256", "scopeLinkSha256"}
                         and abort.get("operationId") == record["operationId"]
                         and abort.get("intentSha256") == digest(record["publicIntent"]),
                         "Protected public abort checkpoint is malformed or mismatched.")
                for key in ("intentSha256", "proofSha256", "scopeLinkSha256"):
                    _safe_sha(abort.get(key), "protected public abort " + key)
        else:
            _require("publicIntent" not in record and "publicSteps" not in record and
                     "publicBinding" not in record and "publicRollback" not in record and
                     "publicAbort" not in record,
                     "Private transition contains unexpected public effect evidence.")

    def inspect(self) -> dict[str, object]:
        self._assert_current()
        self._verify_reservation()
        state = self._read_state()
        _require(
            set(state) == ({"schemaVersion", "scope", "scopeSha256", "release", "storeId",
                            "phase", "sequence", "pending", "resourceIdentity", "lastResult"}
                           | ({"publicIngress"} if state.get("schemaVersion") in (3, 4) else set()))
            and state["schemaVersion"] in ((4,) if self.production else (2, 3))
            and (state["schemaVersion"] != 3 or isinstance(state["publicIngress"], dict))
            and (state["schemaVersion"] != 4 or state["publicIngress"] is None
                 or isinstance(state["publicIngress"], dict))
            and state["scope"] == self.scope and state["scopeSha256"] == _scope_hash(self.scope)
            and state["release"] == self.release and state["storeId"] == self.store_id
            and type(state["sequence"]) is int and state["sequence"] >= 0
            and isinstance(state["phase"], str)
            and state["phase"] in {"reserved", *PHASE_TRANSITIONS.values()},
            "Remote Auth owner state is malformed or belongs to another scope or release.",
        )
        hold_reasons: list[str] = []
        pending = state["pending"]
        for name in os.listdir(self._directory_fd):
            if name in {"lifecycle.lock", "state.json"}:
                continue
            if (isinstance(pending, dict) and pending.get("action") == "rollout"
                    and isinstance(pending.get("operationId"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", pending["operationId"])
                    and name == "rehearsal-" + pending["operationId"]
                    and isinstance(pending.get("rolloutIntent"), dict)
                    and (pending["rolloutIntent"].get("version") == 2 or "rolloutRecovery" in pending)
                    and isinstance(pending.get("rolloutSteps"), list)
                    and len(pending["rolloutSteps"]) >= 2
                    and [step.get("name") if isinstance(step, dict) else None
                         for step in pending["rolloutSteps"][:2]] == ["closed", "backup-verified"]):
                try:
                    info = os.stat(name, dir_fd=self._directory_fd, follow_symlinks=False)
                except OSError as exc:
                    raise RemoteAuthStateRefusal("Disposable rollout copy is unavailable.") from exc
                _require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
                         and (info.st_uid, info.st_gid) == (self.owner_uid, self.owner_gid),
                         "Disposable rollout copy has unsafe ownership or permissions.")
                continue
            _require(re.fullmatch(r"\.state-[0-9a-f]{32}\.tmp", name) is not None,
                     "Unexpected entry in Remote Auth owner state.")
            if "interrupted-state-write" not in hold_reasons:
                hold_reasons.append("interrupted-state-write")
        sequence = state["sequence"]
        last = state["lastResult"]
        if sequence == 0:
            _require(state["phase"] == "reserved" and last is None and state["resourceIdentity"] is None,
                     "Unprepared Remote Auth state is inconsistent.")
        else:
            self._validate_transition(last, sequence=sequence)
            restored = "rolloutRolledBack" in last
            _require("evidence" in last and last["fromPhase" if restored else "toPhase"] == state["phase"]
                     and self._validate_evidence(last["evidence"]) == state["resourceIdentity"],
                     "Remote Auth committed result is inconsistent.")
            if last["action"] == "rollout":
                committed = last["rolloutIntent"]["predecessor"] if restored else rollout_release(last)
                _require(all(state["release"][key] == value for key, value in committed.items()),
                         "Committed rollout release changed.")
        if pending is not None:
            self._validate_transition(pending, sequence=sequence + 1)
            _require("evidence" not in pending and pending["fromPhase"] == state["phase"],
                     "Remote Auth pending phase is inconsistent.")
            if pending["action"] == "isolated-recovery-proof":
                prior = last["evidence"]
                intent = pending["recoveryIntent"]
                _require(prior.get("backupId") == intent["backupId"] and
                         prior.get("backupInventorySha256") == intent["backupInventorySha256"] and
                         prior.get("scopeIdentitySha256") == intent["sourceScopeSha256"],
                         "Outstanding recovery proof differs from committed source backup.")
            if pending["action"] == "rollout":
                from .remote_auth_public import digest
                intent = pending["rolloutIntent"]
                public_record = state.get("publicIngress")
                _require(all(state["release"][key] == value for key, value in intent["predecessor"].items())
                         and intent["publicRecordSha256"] ==
                             (digest(public_record) if public_record is not None else None)
                         and intent["restorePublic"] is (
                             public_record is not None and public_record.get("exposure") == "open"),
                         "Outstanding rollout differs from committed release or public custody.")
            hold_reasons.insert(0, "pending-operation")
        public = {}
        if state.get("publicIngress") is not None:
            from .remote_auth_public import validate_public_record, validate_public_intent
            binding = state["publicIngress"]
            preparing = state["phase"] == "reserved" and pending is not None and pending["action"] == "prepare"
            validate_public_record(binding, self.scope, preparing=preparing)
            _require(state["phase"] == "serving" or binding["exposure"] != "open",
                     "Public exposure outside committed serving phase.")
            if pending is not None and pending["action"].startswith("public-"):
                validate_public_intent(pending["publicIntent"], pending["action"], record=binding)
            if pending is not None and pending["action"] == "connector-maintenance":
                from .remote_auth_public import validate_connector_maintenance_intent
                validate_connector_maintenance_intent(pending["connectorIntent"], record=binding,
                                                      spec_sha256=state["release"]["specSha256"])
            if last is not None and last["action"] == "connector-maintenance":
                from .remote_auth_public import digest
                result = last["connectorResult"]
                intent = last["connectorIntent"]
                _require(binding["plan"] == result["newPlan"] and
                         state["release"]["specSha256"] == result["newSpecSha256"] and
                         digest({**binding, "plan": intent["oldPlan"]}) == intent["closedRecordSha256"],
                         "Committed connector maintenance identity changed.")
            public["publicIngress"] = binding
        else:
            _require(not any(record is not None and (record["action"].startswith("public-")
                             or record["action"] == "connector-maintenance")
                             for record in (pending, last)),
                     "Private-only state contains a public transition.")
        return {
            **public,
            "phase": "HOLD" if hold_reasons else state["phase"],
            "committedPhase": state["phase"],
            "pending": pending,
            "holdReasons": hold_reasons,
            "sequence": sequence,
            "scopeSha256": state["scopeSha256"],
            **self._expected_identity(),
            "resourceIdentity": state["resourceIdentity"],
            "lastResult": last,
            "authorizedToCreate": False,
            "authorizedToDestroy": False,
            "authorizedToResume": False,
            "authorizedToRestore": False,
            "authorizedToReleaseRoute": False,
        }
