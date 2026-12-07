"""Project-owned schema migration under existing enrolled local Auth custody.

This internal contract is intentionally not a CLI entry point. Application
schema digests are opaque to Deployment; Auth's enrolled policy binding,
version, and runtime configuration remain unchanged.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .errors import DeploymentKitError


OPERATION = "schema-migration"
COMMANDS = {
    "schema-preflight": "local-schema-preflight",
    "schema-migrate": "local-schema-migrate",
    "schema-verify": "local-schema-verify",
}
COMPATIBILITY = "schema-compatibility"
_FIELDS = {
    "contractVersion", "operation", "image", "successorImage",
    "enrollmentContractSha256", "sourceSchema", "targetSchema",
    "backupVolume", "runtimeSpec",
}
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VOLUME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}")


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def successor_spec(
    capability: dict[str, Any], state: dict[str, Any],
) -> dict[str, Any]:
    """Derive the successor configuration, never accept arbitrary new settings.

    The caller must additionally verify current material, Docker image/config,
    stopped custody, backup volume, attachments and the reviewed plan digest
    under the existing lifecycle lock before any mutation.
    """
    persistence = state.get("persistence")
    if not isinstance(persistence, dict):
        raise DeploymentKitError("Exact enrolled persistence is required.")
    contract = persistence.get("maintenanceContract")
    if not isinstance(contract, dict):
        raise DeploymentKitError("Exact enrolled maintenance contract is required.")
    prior = capability.get("runtimeSpec")
    source, target = capability.get("sourceSchema"), capability.get("targetSchema")
    old_image, new_image = capability.get("image"), capability.get("successorImage")
    backup = capability.get("backupVolume")
    if (
        set(capability) != _FIELDS or type(capability.get("contractVersion")) is not int
        or capability["contractVersion"] != 2 or capability.get("operation") != OPERATION
        or not isinstance(old_image, str) or not _IMAGE.fullmatch(old_image)
        or old_image != persistence.get("imageId") or old_image != state.get("appImage")
        or not isinstance(new_image, str) or not _IMAGE.fullmatch(new_image)
        or not isinstance(source, str) or not _DIGEST.fullmatch(source)
        or not isinstance(target, str) or not _DIGEST.fullmatch(target) or source == target
        or not isinstance(backup, str) or not _VOLUME.fullmatch(backup)
        or type(contract.get("contractVersion")) is not int or contract["contractVersion"] != 2
        or capability.get("enrollmentContractSha256") != persistence.get("contractSha256")
        or persistence.get("contractSha256") != digest(contract)
        or not isinstance(prior, dict)
        or prior.get("specSha256") != state.get("specSha256")
        or digest({k: v for k, v in prior.items() if k != "specSha256"}) != state.get("specSha256")
        or prior.get("image") != old_image
        or prior.get("enrollmentProfile") is not True or prior.get("enrollmentPhase") != "serve"
        or prior.get("enrollmentEntryPoint") != contract.get("entrypoint")
        or prior.get("enrollmentArgs") != contract.get("serveArgs")
        or prior.get("runAs") != "1654:1654"
        or any(prior.get(key) != state.get(key) for key in (
            "ownerRepo", "appSlug", "environment", "workspaceIdentity", "dockerEngineId",
            "runtimePort", "healthPath", "caddyPeerIp", "readOnlyMounts",
        ))
        or prior.get("networkSubnets") != state.get("appNetworkSubnets")
    ):
        raise DeploymentKitError("Expected exact reviewed enrolled schema migration capability.")
    for command in COMMANDS:
        command_args(contract, capability, command)
    backup_args = [*contract["serveArgs"][:-1], "local-backup"]
    if any(backup_args[:len(contract[key])] == contract[key] for key in (
        "firstInstallArgs", "compatibilityArgs", "captureArgs", "confirmArgs", "serveArgs",
    )):
        raise DeploymentKitError("Policy backup cannot alias an enrolled runtime command.")
    result = {**prior, "image": new_image}
    result["specSha256"] = digest({k: v for k, v in result.items() if k != "specSha256"})
    return result


def command_args(
    contract: dict[str, Any], capability: dict[str, Any], command: str,
) -> list[str]:
    """Return fixed Project-owned command suffix and two bounded schema IDs."""
    source, target = capability.get("sourceSchema"), capability.get("targetSchema")
    if (
        command not in {*COMMANDS, COMPATIBILITY}
        or not isinstance(source, str) or not _DIGEST.fullmatch(source)
        or not isinstance(target, str) or not _DIGEST.fullmatch(target) or source == target
    ):
        raise DeploymentKitError("Unsupported enrolled schema maintenance command.")
    existing = []
    for key in ("firstInstallArgs", "compatibilityArgs", "captureArgs", "confirmArgs", "serveArgs"):
        args = contract.get(key)
        if not isinstance(args, list) or not args or any(not isinstance(item, str) for item in args):
            raise DeploymentKitError("Malformed enrolled maintenance commands.")
        existing.append(args)
    if command == COMPATIBILITY:
        return list(contract["compatibilityArgs"])
    result = [*contract["serveArgs"][:-1], COMMANDS[command], source, target]
    if any(result[:len(args)] == args for args in existing):
        raise DeploymentKitError("Schema maintenance cannot alias an enrolled runtime command.")
    return result


def command_access(command: str) -> dict[str, bool]:
    """Only the migration writer receives writable data; control/backup stay read-only."""
    if command not in {*COMMANDS, COMPATIBILITY}:
        raise DeploymentKitError("Unsupported enrolled schema maintenance command.")
    return {"/data": command == "schema-migrate", "/auth-control": False, "/auth-backup": False}


# The inspection runs only on the already pinned volume-preparation image.
# No Project-controlled shell/argv/environment. The fixed script emits only
# digests, never database rows, keys, control files or provider material.
INSPECTIONS = {"schema-inspect-empty": "empty", "schema-inspect-complete": "complete"}
_INSPECT = r"""
set -eu
umask 077
mode="$1"
store="$2"
record_file() {
    test -f "$1" && test ! -L "$1" && test "$(stat -c %h "$1")" = 1 || exit 3
    stat -c '%i:%s:%a:%u:%g:%h' "$1"
    sha256sum "$1"
}
record_dir() {
    test -d "$1" && test ! -L "$1" || exit 3
    stat -c '%i:%a:%u:%g' "$1"
    for entry in "$1"/* "$1"/.[!.]* "$1"/..?*; do
        if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
        name="${entry##*/}"
        case "$name" in *[!A-Za-z0-9._-]*) exit 3;; esac
        record_file "$entry"
    done
}
{
    record_file /data/runtime.lock
    record_dir /data/keys
    record_dir /auth-control
} > /tmp/protected-inventory
protected="$(sha256sum /tmp/protected-inventory)"
printf 'PROTECTED=%s\n' "${protected%% *}"
test -d /auth-backup && test ! -L /auth-backup || exit 3
count=0
backup=
for entry in /auth-backup/* /auth-backup/.[!.]* /auth-backup/..?*; do
    if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
    count=$((count + 1))
    backup="$entry"
done
if [ "$mode" = empty ]; then
    test "$count" = 0
    printf 'BACKUP=empty\n'
    exit 0
fi
test "$mode" = complete && test "$count" = 1 || exit 3
test -d "$backup" && test ! -L "$backup" || exit 3
name="${backup##*/}"
test "${#name}" = 32
case "$name" in *[!0-9a-f]*) exit 3;; esac
for entry in complete runtime.lock administrator.lock keyring.proof project.sqlite; do
    test -f "$backup/$entry" && test ! -L "$backup/$entry" || exit 3
done
test "$(wc -c < "$backup/complete" | tr -d ' ')" = 32
test "$(cat "$backup/complete")" = "$store"
cmp -s "$backup/runtime.lock" /data/runtime.lock
cmp -s "$backup/administrator.lock" /auth-control/administrator.lock
cmp -s "$backup/keyring.proof" /auth-control/keyring.proof
{
    stat -c '%i:%a:%u:%g' "$backup"
    for entry in "$backup"/* "$backup"/.[!.]* "$backup"/..?*; do
        if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
        case "${entry##*/}" in
            keys) record_dir "$entry";;
            project.sqlite|complete|keyring.proof|runtime.lock|administrator.lock) record_file "$entry";;
            *) exit 3;;
        esac
    done
    test -d "$backup/keys" && test -f "$backup/project.sqlite" || exit 3
    # Every live key must match its exact backup and vice versa.
    for entry in /data/keys/* /data/keys/.[!.]* /data/keys/..?*; do
        if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
        cmp -s "$entry" "$backup/keys/${entry##*/}"
    done
    for entry in "$backup"/keys/* "$backup"/keys/.[!.]* "$backup"/keys/..?*; do
        if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
        cmp -s "$entry" "/data/keys/${entry##*/}"
    done
} > /tmp/backup-inventory
backup_digest="$(sha256sum /tmp/backup-inventory)"
printf 'BACKUP=%s\n' "${backup_digest%% *}"
"""


def inspection_args(command: str, generation: str) -> list[str]:
    if command not in INSPECTIONS or not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise DeploymentKitError("Invalid exact schema inspection scope.")
    return ["-ec", _INSPECT, "pf-schema-inspect", INSPECTIONS[command], generation]


def inspection_result(output: str, *, empty: bool = False) -> tuple[str, str]:
    match = re.fullmatch(r"PROTECTED=([0-9a-f]{64})\nBACKUP=(empty|[0-9a-f]{64})\n?", output)
    if match is None or (match[2] == "empty") is not empty:
        raise DeploymentKitError("Exact protected and backup inventory evidence is unavailable.")
    return match[1], match[2]


def validate_image(docker: str, capability: dict[str, Any], state: dict[str, Any]) -> None:
    from . import local_https_auth as auth

    contract = state["persistence"]["maintenanceContract"]
    for image_id in {capability["image"], capability["successorImage"]}:
        image = auth._maintenance_inspect(docker, "image", image_id)
        config = image.get("Config", {}) if image else {}
        environment = config.get("Env")
        if (
            not image or image.get("Id") != image_id or not isinstance(environment, list)
            or any(not isinstance(value, str) for value in environment)
            or sorted(environment) != sorted(contract.get("imageEnvironment", []))
        ):
            raise DeploymentKitError("Exact migration image or its reviewed environment is unavailable.")


def apply_under_lock(
    docker: str, spec: dict[str, Any], state: dict[str, Any], plan: dict[str, Any],
) -> dict[str, Any]:
    """Run the approved operation after full plan revalidation under custody.

    All mutations follow the existing durable maintenance intent. No failure
    path clears that intent, retries, restores, resumes, or removes data.
    """
    from . import local_https_auth as auth

    capability, backup = plan["capability"], plan["backup"]
    successor = successor_spec(capability, state)
    if auth.snapshot_material(capability["runtimeSpec"]) != state["materialSnapshot"]:
        raise DeploymentKitError("The reviewed runtime material changed.")
    validate_image(docker, capability, state)
    cid = plan["appContainerId"]
    allowed = {cid: auth._enrollment_access("serve")}
    record = {
        "planSha256": plan["planSha256"], "oldImage": capability["image"],
        "successorImage": capability["successorImage"], "oldContainerId": cid,
        "sourceSchema": capability["sourceSchema"], "targetSchema": capability["targetSchema"],
        "enrollmentContractSha256": capability["enrollmentContractSha256"],
        "successorSpecSha256": successor["specSha256"], "backup": backup,
        "phase": "preparing-backup",
    }
    state["schemaMigration"] = record
    auth._custody_state_write(spec, state, "enrolled-maintenance-intent")

    def job(command: str) -> str:
        return auth._run_enrollment_job(
            docker, spec, state, command, allowed=allowed, capability=capability, backup=backup,
        )

    initial = inspection_result(job("schema-inspect-empty"), empty=True)
    # The predecessor's existing policy-aware backup owns SQLite capture and
    # old-policy compatibility. The independent pinned inspector checks freshness
    # and exact artifact/key/control continuity; successor preflight checks the
    # live old schema and logical backup equivalence, not just file existence.
    contract = state["persistence"]["maintenanceContract"]
    auth._run_enrollment_job(
        docker, spec, state, "policy-backup", allowed=allowed, backup=backup,
        capability={"args": [*contract["serveArgs"][:-1], "local-backup"]},
    )
    verified = inspection_result(job("schema-inspect-complete"))
    if verified[0] != initial[0]:
        raise DeploymentKitError("Auth key or control inventory changed during backup.")
    job("schema-preflight")
    if inspection_result(job("schema-inspect-complete")) != verified:
        raise DeploymentKitError("Protected or backup inventory changed during preflight.")
    record.update(phase="migration-intent", protectedSha256=verified[0], backupSha256=verified[1])
    auth._safe_state_write(spec, state)
    job("schema-migrate")
    job("schema-verify")
    # Prove the successor's ordinary resume verifier on the migrated store
    # before relinquishing the previous stopped container.
    job(COMPATIBILITY)
    if inspection_result(job("schema-inspect-complete")) != verified:
        raise DeploymentKitError("Protected or backup inventory changed during migration.")
    auth._verify_enrolled_custody(docker, spec, state, running=False, backup=backup)
    record["phase"] = "migration-verified"
    auth._safe_state_write(spec, state)

    if capability["successorImage"] != capability["image"]:
        # Verify the exact prior runtime again before replacing only its
        # stopped container; retain both images and all persistent volumes.
        auth._verify_enrolled_custody(docker, spec, state, running=False, backup=backup)
        record["phase"] = "container-replacement-intent"
        auth._safe_state_write(spec, state)
        auth._maintenance_run(docker, ["rm", cid])
        if auth._maintenance_inspect(docker, "container", cid) is not None:
            raise DeploymentKitError("Exact prior stopped container removal could not be verified.")
        state["resourceIds"].pop("appContainer")
        state["appImage"] = successor["image"]
        state["specSha256"] = successor["specSha256"]
        state["persistence"]["imageId"] = successor["image"]
        state["enrollmentRuntimeScope"] = auth._enrollment_runtime_scope(successor)
        state.pop("custodyFingerprint", None)
        state.pop("custodyStoppedWindow", None)
        state["custodyCreated"] = True
        record["phase"] = "successor-create-intent"
        auth._safe_state_write(spec, state)
        app = auth._create_enrollment_app(docker, successor, state)
        cid = app["Id"]
        if app["State"].get("Status") != "created" or app["State"].get("Running") is not False:
            raise DeploymentKitError("The successor was not admitted without execution.")
        state["custodyStoppedWindow"] = [app["State"].get("StartedAt"), app["State"].get("FinishedAt")]
        record["successorContainerId"] = cid
        auth._safe_state_write(spec, state)
    # Creating the successor does not execute application code. Recheck
    # protected contents and the exact stopped inventory before releasing hold.
    allowed = {cid: auth._enrollment_access("serve")}
    if inspection_result(job("schema-inspect-complete")) != verified:
        raise DeploymentKitError("Protected or backup inventory changed during stopped admission.")
    _, fingerprint, window = auth._verify_enrolled_custody(
        docker, spec, state, running=False, backup=backup,
    )
    record["phase"] = "verified-stopped"
    state["custodyStoppedWindow"] = window
    auth._custody_state_write(spec, state, auth._CUSTODY_STOPPED, fingerprint=fingerprint)
    return {"state": auth._CUSTODY_STOPPED, "mutated": True, "appContainerId": cid,
            "image": state["appImage"], "schemaMigrationVerified": True}
