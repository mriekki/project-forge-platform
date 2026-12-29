"""Preparation and read-only status for the dedicated enrolled HTTPS rollout."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from . import local_https_auth as auth, local_https_schema_migration as migration
from .errors import DeploymentKitError


_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Schema:
    version: int
    fingerprint: str

    def evidence(self) -> dict[str, int | str]:
        return {"schemaVersion": self.version, "currentSchema": self.fingerprint}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate schema metadata field")
        result[key] = value
    return result


def _schema(value: dict[str, Any]) -> Schema:
    version, fingerprint = value.get("schemaVersion"), value.get("currentSchema")
    if (type(version) is not int or not 1 <= version <= 2_147_483_647
            or not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint)):
        raise DeploymentKitError("Invalid app schema version or fingerprint.")
    return Schema(version, fingerprint)


_REQUIRED_MIGRATION_HANDLERS = {
    "local-backup", "local-schema-preflight", "local-schema-migrate", "local-schema-verify",
}


def _read_schema(output: str, *, target: bool) -> tuple[Schema, dict[str, str], set[str]]:
    try:
        value = json.loads(output, object_pairs_hook=_unique_pairs)
    except ValueError:
        raise DeploymentKitError("Invalid app schema metadata JSON.") from None
    required = {"schemaVersion", "currentSchema"}
    allowed = set(required)
    if target:
        required.add("supportedSourceSchemas")
        allowed |= {"supportedSourceSchemas", "migrationHandlers"}
    if not isinstance(value, dict) or not required <= set(value) <= allowed:
        raise DeploymentKitError("Unexpected app schema metadata fields.")
    schema = _schema(value)
    sources = value.get("supportedSourceSchemas", {})
    if not isinstance(sources, dict) or any(
        not re.fullmatch(r"[1-9][0-9]{0,9}", version) or int(version) >= schema.version
        or not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint)
        or fingerprint == schema.fingerprint
        for version, fingerprint in sources.items()
    ):
        raise DeploymentKitError("Invalid supported predecessor schema metadata.")
    handlers = value.get("migrationHandlers", [])
    if (not isinstance(handlers, list)
            or any(not isinstance(item, str) or item not in _REQUIRED_MIGRATION_HANDLERS for item in handlers)
            or len(set(handlers)) != len(handlers)):
        raise DeploymentKitError("Invalid declared app schema migration handlers.")
    return schema, sources, set(handlers)


def _operation(source: Schema, target: Schema, supported: dict[str, str]) -> str:
    if source == target:
        return "preserve-schema"
    if source.version < target.version and supported.get(str(source.version)) == source.fingerprint:
        return "migrate-schema"
    raise DeploymentKitError("The exact observed app schema is not an admitted forward source.")


def _migrated_stopped_record(state: dict[str, Any]) -> dict[str, Any] | None:
    if state.get("lifecycle") != auth._CUSTODY_STOPPED:
        return None
    replacement = state.get("imageReplacement")
    if isinstance(replacement, dict) and replacement.get("phase") not in {None, "verified-stopped"}:
        raise DeploymentKitError("Image replacement journal is incomplete; reconcile explicitly.")
    record = state.get("schemaMigration")
    if not isinstance(record, dict):
        return None
    recorded_cid = state.get("resourceIds", {}).get("appContainer")
    matches_current = (
        record.get("successorImage") == state.get("appImage")
        and record.get("successorContainerId", record.get("oldContainerId")) == recorded_cid
    )
    if record.get("phase") != "verified-stopped":
        raise DeploymentKitError("Schema migration journal is incomplete; reconcile explicitly.")
    if not matches_current:
        return None
    backup = record.get("backup")
    target_schema = record.get("targetSchema")
    protected_digest = record.get("protectedSha256")
    backup_digest = record.get("backupSha256")
    if (not isinstance(backup, dict) or not isinstance(backup.get("name"), str)
            or not isinstance(target_schema, str) or not _FINGERPRINT.fullmatch(target_schema)
            or not isinstance(protected_digest, str) or not _FINGERPRINT.fullmatch(protected_digest)
            or not isinstance(backup_digest, str) or not _FINGERPRINT.fullmatch(backup_digest)):
        raise DeploymentKitError("Verified stopped schema migration evidence is incomplete.")
    return record


def _verify_migrated_backup_contents(
    docker: str, spec: dict[str, Any], state: dict[str, Any], migrated: dict[str, Any],
) -> None:
    observed = migration.inspection_result(auth._observe_rollout_schema(
        docker, spec, state, state["persistence"]["preparationImageId"],
        live=True, backup=migrated["backup"],
    ))
    if observed != (migrated["protectedSha256"], migrated["backupSha256"]):
        raise DeploymentKitError("The verified migration backup or protected inventory changed.")


def _load(identity: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any], bool]:
    state = auth._load_state(identity)
    lifecycle = state.get("lifecycle") if state is not None else None
    if lifecycle not in ("active", auth._CUSTODY_STOPPED):
        raise DeploymentKitError("Exact active or stopped dedicated enrollment is required.")
    docker, spec, state = auth._load_custody(identity, lifecycle)
    return docker, spec, state, lifecycle == "active"


def status(identity: dict[str, Any]) -> dict[str, Any]:
    """Return inspect-only evidence; never acquire evidence by launching a helper."""
    with auth._lifecycle_observation_lock(identity, existing_only=True) as acquired:
        if not acquired:
            raise DeploymentKitError("Dedicated enrollment locks are missing or busy.")
        observed_state = auth._load_state(identity)
        if (not isinstance(observed_state, dict)
                or observed_state.get("schemaVersion") != auth._ENROLLMENT_STATE_VERSION
                or observed_state.get("enrollmentPhase") != "serve"):
            raise DeploymentKitError("Exact dedicated serving enrollment is required.")
        lifecycle = observed_state.get("lifecycle")
        persistence = observed_state.get("persistence")
        if (lifecycle not in ("active", auth._CUSTODY_STOPPED)
                or not isinstance(persistence, dict) or persistence.get("job") is not None):
            return {
                "identity": identity, "publicOrigin": auth.LOCAL_HTTPS_AUTH_ORIGIN,
                "lifecycle": lifecycle,
                "appContainerId": (observed_state.get("resourceIds") or {}).get("appContainer"),
                "appImage": observed_state.get("appImage"),
                "inventorySnapshot": None, "processWindow": None,
                "unbuiltImage": None, "liveSchema": None, "targetSchema": None, "backupRequired": None,
                "caddyAuthorityVerified": None,
                "lastVerifiedSchema": None, "blockers": ["reconcile-held-lifecycle"],
                "mutated": False,
            }
        try:
            docker, spec, state, running = _load(identity)
            migrated = _migrated_stopped_record(state)
            cid, inventory, window = auth._verify_enrolled_custody(
                docker, spec, state, running=running,
                backup=migrated["backup"] if migrated is not None else None,
                inspect_only=True,
            )
        except DeploymentKitError:
            return {
                "identity": identity, "publicOrigin": auth.LOCAL_HTTPS_AUTH_ORIGIN,
                "lifecycle": lifecycle,
                "appContainerId": (observed_state.get("resourceIds") or {}).get("appContainer"),
                "appImage": observed_state.get("appImage"),
                "inventorySnapshot": None, "processWindow": None,
                "unbuiltImage": None, "liveSchema": None, "targetSchema": None, "backupRequired": None,
                "caddyAuthorityVerified": None,
                "lastVerifiedSchema": None, "blockers": ["custody-drift"],
                "mutated": False,
            }
        migration = state.get("schemaMigration")
        previous = None
        if (isinstance(migration, dict) and migration.get("phase") == "verified-stopped"
                and migration.get("successorImage") == state["appImage"]
                and migration.get("successorContainerId", migration.get("oldContainerId")) == cid):
            previous = {
                "schemaFingerprint": migration["targetSchema"],
                "appImage": state["appImage"], "appContainerId": cid,
                "verificationPhase": "verified-stopped",
            }
        return {
            "identity": identity, "publicOrigin": auth.LOCAL_HTTPS_AUTH_ORIGIN,
            "lifecycle": state["lifecycle"], "appContainerId": cid, "appImage": state["appImage"],
            "inventorySnapshot": inventory, "processWindow": window,
            "unbuiltImage": None, "liveSchema": None, "targetSchema": None, "backupRequired": None,
            "caddyAuthorityVerified": None,
            "lastVerifiedSchema": previous, "blockers": [],
            "mutated": False,
        }


def prepare_stop(identity: dict[str, Any]) -> dict[str, Any]:
    with auth._lifecycle_observation_lock(identity, existing_only=True) as acquired:
        if not acquired:
            raise DeploymentKitError("Dedicated enrollment locks are missing or busy.")
        return _stop_subject(auth.plan_local_https_auth_custody(identity))


def _stop_subject(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "operation": "stop-custody", "identity": plan["identity"],
        "publicOrigin": auth.LOCAL_HTTPS_AUTH_ORIGIN, "lifecycle": "active",
        "appContainerId": plan["appContainerId"],
        "priorImage": plan["image"], "expectedState": plan["planSha256"],
    }


def apply_stop(identity: dict[str, Any], expected_state: str) -> dict[str, Any]:
    if not _FINGERPRINT.fullmatch(expected_state):
        raise DeploymentKitError("An exact confirmed stop subject is required.")
    with auth._lifecycle_observation_lock(identity, existing_only=True) as acquired:
        if not acquired:
            raise DeploymentKitError("Dedicated enrollment locks are missing or busy.")
        plan, spec, state, docker = auth._custody_plan(identity)
        if plan["planSha256"] != expected_state:
            raise DeploymentKitError("The confirmed stop subject changed; prepare and confirm again.")
        result = auth._stop_enrolled_under_lock(docker, spec, state, plan)
        return {**result, "completedSteps": ["stop_custody"], "failedStep": None}


def prepare(identity: dict[str, Any], image: str, commit: str) -> dict[str, Any]:
    """Bind immutable image and observed custody; never stop or write enrolled data."""
    if not _IMAGE.fullmatch(image) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise DeploymentKitError("An exact successor image and source commit are required.")
    with auth._lifecycle_observation_lock(identity, existing_only=True) as acquired:
        if not acquired:
            raise DeploymentKitError("Dedicated enrollment locks are missing or busy.")
        return _prepare_under_lock(identity, image, commit)


def _prepare_under_lock(identity: dict[str, Any], image: str, commit: str) -> dict[str, Any]:
    docker, spec, state, running = _load(identity)
    migrated = _migrated_stopped_record(state)
    stopped_backup = migrated["backup"] if migrated is not None else None
    before = auth._verify_enrolled_custody(docker, spec, state, running=running, backup=stopped_backup)
    prior = _runtime_spec(docker, spec, state, before[0])
    auth._verify_rollout_caddy_config(docker, state)
    target, supported, target_handlers = _read_schema(
        auth._observe_rollout_schema(docker, spec, state, image, live=False), target=True,
    )
    source, _, _ = _read_schema(auth._observe_rollout_schema(
        docker, spec, state, state["appImage"], live=True,
    ), target=False)
    if migrated is not None:
        if source.fingerprint != migrated["targetSchema"]:
            raise DeploymentKitError("Observed stopped schema differs from the verified migration target.")
        _verify_migrated_backup_contents(docker, spec, state, migrated)
    operation = _operation(source, target, supported)
    if operation == "migrate-schema":
        if target_handlers != _REQUIRED_MIGRATION_HANDLERS:
            raise DeploymentKitError("The successor image does not declare all required schema migration handlers.")
        _, _, prior_handlers = _read_schema(
            auth._observe_rollout_schema(docker, spec, state, state["appImage"], live=False), target=True,
        )
        if "local-backup" not in prior_handlers:
            raise DeploymentKitError("The enrolled image does not declare the required backup handler.")
        if auth._resolve_preparation_image(docker) != state["persistence"]["preparationImageId"]:
            raise DeploymentKitError("The exact enrolled backup preparation image is unavailable.")
        migration.successor_spec({
            "contractVersion": 2, "operation": migration.OPERATION,
            "image": state["appImage"], "successorImage": image,
            "enrollmentContractSha256": state["persistence"]["contractSha256"],
            "sourceSchema": source.fingerprint, "targetSchema": target.fingerprint,
            "runtimeSpec": prior, "backupVolume": f"pf-local-auth-{auth._identity(spec)}-backup-preflight",
        }, state)
    elif state["appImage"] != image:
        auth._observe_rollout_schema(docker, spec, state, image, live=True, compatibility=True)
    if before != auth._verify_enrolled_custody(docker, spec, state, running=running, backup=stopped_backup):
        raise DeploymentKitError("Enrolled custody changed during rollout preparation.")
    auth._verify_rollout_caddy_config(docker, state)
    cid, inventory, window = before
    effects = []
    if not (running and state["appImage"] == image and operation == "preserve-schema"):
        effects.append("retain-enrolled-predecessor")
        if running:
            effects.append("stop-enrolled-app")
        if operation == "migrate-schema":
            effects.extend(["create-and-verify-backup", "migrate-schema"])
        if state["appImage"] != image:
            effects.extend(["remove-exact-stopped-container", "create-exact-successor"])
        effects.append("start-enrolled-app")
    effects.extend(["verify-exact-https-health", "retain-healthy-enrolled-image"])
    plan = {
        "identity": identity, "publicOrigin": auth.LOCAL_HTTPS_AUTH_ORIGIN,
        "sourceCommit": commit, "lifecycle": state["lifecycle"],
        "priorImage": state["appImage"], "successorImage": image, "appContainerId": cid,
        "inventorySnapshot": inventory, "processWindow": window,
        "stateSnapshot": auth._state_snapshot_hash(state),
        "sourceSchema": source.evidence(), "targetSchema": target.evidence(),
        "operation": operation, "backupRequired": operation == "migrate-schema", "effects": effects,
    }
    return {**plan, "expectedState": auth._state_snapshot_hash(plan)}


def _runtime_environment(entries: Any) -> dict[str, str]:
    if not isinstance(entries, list):
        raise DeploymentKitError("The exact enrolled runtime environment evidence is malformed or unsafe.")
    result: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, str) or "=" not in entry:
            raise DeploymentKitError("The exact enrolled runtime environment evidence is malformed or unsafe.")
        name, value = entry.split("=", 1)
        try:
            auth._parse_environment([(name, value)])
        except DeploymentKitError:
            raise DeploymentKitError(
                "The exact enrolled runtime environment evidence is malformed or unsafe."
            ) from None
        if name in result or auth._is_inline_secret_environment_key(name):
            raise DeploymentKitError("The exact enrolled runtime environment evidence is malformed or unsafe.")
        result[name] = value
    return result


def _runtime_spec(
    docker: str, identity: dict[str, Any], state: dict[str, Any], app_container_id: str,
) -> dict[str, Any]:
    persistence = state.get("persistence")
    contract = persistence.get("maintenanceContract") if isinstance(persistence, dict) else None
    image_environment_entries = (
        contract.get("imageEnvironment", []) if isinstance(contract, dict) else None
    )
    if (
        not isinstance(contract, dict)
        or not isinstance(image_environment_entries, list)
        or not isinstance(state.get("environmentVariableNames"), list)
        or any(not isinstance(name, str) for name in state["environmentVariableNames"])
        or len(set(state["environmentVariableNames"])) != len(state["environmentVariableNames"])
    ):
        raise DeploymentKitError("The exact enrolled runtime settings or mounted material changed.")
    app = auth._enrollment_app(docker, identity, state)
    if app.get("Id") != app_container_id:
        raise DeploymentKitError("The custody-verified enrolled app changed before runtime reconstruction.")
    observed_environment = _runtime_environment(app.get("Config", {}).get("Env"))
    image_environment = _runtime_environment(image_environment_entries)
    recorded_names = set(state["environmentVariableNames"])
    client_id_key = "ProjectForge__Authentication__Google__ClientId"
    secret_file_key = "ProjectForge__Authentication__Google__ClientSecretFile"
    derived_environment = auth._enrollment_environment(state)
    if client_id_key not in recorded_names or secret_file_key not in recorded_names:
        raise DeploymentKitError("The exact enrolled runtime settings or mounted material changed.")
    controlled_names = (
        auth._FORBIDDEN_ENVIRONMENT_KEYS
        | set(derived_environment)
        | {"ASPNETCORE_URLS", secret_file_key}
    )
    environment_variables = {
        name: observed_environment[name]
        for name in recorded_names - controlled_names
        if name in observed_environment
    }
    if len(environment_variables) != len(recorded_names - controlled_names):
        raise DeploymentKitError("The exact enrolled runtime environment evidence is incomplete.")
    environment_variables[client_id_key] = contract.get("clientId")
    secret_file_path = state.get("secretFileContainerPath")
    if not isinstance(secret_file_path, str):
        raise DeploymentKitError("The exact enrolled runtime settings or mounted material changed.")
    environment_variables[secret_file_key] = secret_file_path
    spec = auth.normalize_local_https_auth_spec(
        owner_repo=state["ownerRepo"], environment=state["environment"], app_slug=state["appSlug"],
        image=state["appImage"], runtime_port=state["runtimePort"], health_path=state["healthPath"],
        run_as=auth._AUTH_UID_GID, environment_variables=environment_variables,
        read_only_mounts=state["readOnlyMounts"], require_persistence_initialization=True,
        enrollment_phase="serve", existing_subnets=state["appNetworkSubnets"],
    )
    spec.update(
        workspaceIdentity=state["workspaceIdentity"], dockerContext=state["dockerContext"],
        dockerEngineId=state["dockerEngineId"], enrollmentEntryPoint=contract["entrypoint"],
        enrollmentArgs=contract["serveArgs"],
    )
    spec["environmentVariables"].update(derived_environment)
    auth._bind_persistence_database_path(spec, state)
    auth._bind_networks(spec, state["appNetworkSubnets"])
    effective_environment = {**image_environment, **spec["environmentVariables"]}
    if effective_environment != observed_environment:
        raise DeploymentKitError("The exact enrolled runtime environment changed.")
    if spec["specSha256"] != state["specSha256"] or auth.snapshot_material(spec) != state["materialSnapshot"]:
        raise DeploymentKitError("The exact enrolled runtime settings or mounted material changed.")
    return spec


def _prepare_backup(docker: str, spec: dict, state: dict, name: str) -> dict:
    image = auth._resolve_preparation_image(docker)
    if image != state["persistence"]["preparationImageId"]:
        raise DeploymentKitError("The exact enrolled backup preparation image is unavailable.")
    if auth._maintenance_inspect(docker, "volume", name) is not None:
        raise DeploymentKitError("The proposed operation-specific backup volume already exists.")
    labels = {
        **auth._owner_labels(spec, "auth-backup"),
        f"{auth._AUTH_LABEL_PREFIX}.workspace": spec["workspaceIdentity"],
    }
    if auth._maintenance_run(docker, ["volume", "create", *auth._docker_labels(labels), name]).stdout.strip() != name:
        raise DeploymentKitError("Could not verify creation of the operation-specific backup volume.")
    backup = auth._custody_backup_volume(docker, spec, name)
    auth._assert_volume_attachments(docker, name, set())
    auth._maintenance_run(docker, [
        "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "FOWNER",
        "--security-opt", "no-new-privileges", "--log-driver", "none",
        "--mount", f"type=volume,source={name},target=/auth-backup,volume-nocopy",
        "--entrypoint", "/bin/sh", image, "-ec",
        'test -z "$(ls -A /auth-backup)" && chown 1654:1654 /auth-backup && chmod 0700 /auth-backup',
    ])
    auth._assert_volume_attachments(docker, name, set())
    if backup != auth._custody_backup_volume(docker, spec, name):
        raise DeploymentKitError("The operation-specific backup volume changed during preparation.")
    return backup


def apply(identity: dict[str, Any], image: str, commit: str, expected_state: str) -> dict[str, Any]:
    if (not _IMAGE.fullmatch(image) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit)
            or not _FINGERPRINT.fullmatch(expected_state)):
        raise DeploymentKitError("An exact confirmed image, source commit, and expected state are required.")
    completed: list[str] = []
    step = "revalidate"
    try:
        with auth._lifecycle_observation_lock(identity, existing_only=True) as acquired:
            if not acquired:
                raise DeploymentKitError("Dedicated enrollment locks are missing or busy.")
            plan = _prepare_under_lock(identity, image, commit)
            if plan["expectedState"] != expected_state:
                raise DeploymentKitError("The confirmed rollout subject changed; prepare and confirm again.")
            docker, spec, state, running = _load(identity)
            if auth._state_snapshot_hash(state) != plan["stateSnapshot"]:
                raise DeploymentKitError("The confirmed enrollment state changed.")
            prior = _runtime_spec(docker, spec, state, plan["appContainerId"])
            completed.append(step)
            step = "verify_health"
            if running and state["appImage"] == image and not plan["backupRequired"]:
                auth._verify_rollout_health(docker, spec, state, image)
                step = "retain_image"
                before = auth._retained_enrolled_image(docker, spec)
                pin = auth._pin_enrolled_image(docker, spec, image, prior=_retention_predecessor(state))
                return {"state": "ready", "mutated": before != image,
                        "activeImageTag": pin, "completedSteps": [*completed, "verify_health", step],
                        "failedStep": None}

            step = "retain_predecessor"
            predecessor = _retention_predecessor(state)
            pin = auth._retained_enrolled_image(docker, spec)
            if predecessor is not None and pin == predecessor:
                if state["appImage"] != image:
                    raise DeploymentKitError("Finish verifying the current rollout before replacing its image again.")
            else:
                predecessor = state["appImage"]
                auth._pin_enrolled_image(docker, spec, predecessor)
            step = "stop_custody"
            migrated = _migrated_stopped_record(state)
            stopped_backup = migrated["backup"] if migrated is not None else None
            if running:
                if auth._verify_enrolled_custody(docker, spec, state, running=True) != (
                    plan["appContainerId"], plan["inventorySnapshot"], plan["processWindow"],
                ):
                    raise DeploymentKitError("The confirmed running custody changed before stop.")
                auth._stop_enrolled_under_lock(docker, spec, state, plan)
                stopped_backup = None
            cid, stopped_inventory, stopped_window = auth._verify_enrolled_custody(
                docker, spec, state, running=False, backup=stopped_backup,
            )
            completed.append(step)

            step = "verify_stopped_schema"
            stopped_schema, _, _ = _read_schema(auth._observe_rollout_schema(
                docker, spec, state, state["appImage"], live=True,
            ), target=False)
            if (stopped_schema.evidence() != plan["sourceSchema"]
                    or (migrated is not None and stopped_schema.fingerprint != migrated["targetSchema"])):
                raise DeploymentKitError("The confirmed schema changed before stopped maintenance.")
            if migrated is not None:
                _verify_migrated_backup_contents(docker, spec, state, migrated)
            completed.append(step)
            if plan["backupRequired"]:
                step = "migrate_schema"
                name = f"pf-local-auth-{auth._identity(spec)}-backup-{expected_state[:32]}"
                capability = {
                    "contractVersion": 2, "operation": migration.OPERATION,
                    "image": state["appImage"], "successorImage": image,
                    "enrollmentContractSha256": state["persistence"]["contractSha256"],
                    "sourceSchema": stopped_schema.fingerprint, "targetSchema": plan["targetSchema"]["currentSchema"],
                    "runtimeSpec": prior, "backupVolume": name,
                }
                migration.successor_spec(capability, state)
                backup = _prepare_backup(docker, spec, state, name)
                migration.apply_under_lock(docker, spec, state, {
                    "capability": capability, "backup": backup, "appContainerId": cid,
                    "planSha256": expected_state,
                })
                completed.append(step)
            elif state["appImage"] != image:
                step = "replace_image"
                protected_before, _ = migration.inspection_result(auth._observe_rollout_schema(
                    docker, spec, state, state["persistence"]["preparationImageId"],
                    live=True, inspect_protected=True,
                ), empty=True)
                auth._observe_rollout_schema(docker, spec, state, image, live=True, compatibility=True)
                protected_after, _ = migration.inspection_result(auth._observe_rollout_schema(
                    docker, spec, state, state["persistence"]["preparationImageId"],
                    live=True, inspect_protected=True,
                ), empty=True)
                rechecked_schema, _, _ = _read_schema(auth._observe_rollout_schema(
                    docker, spec, state, state["appImage"], live=True,
                ), target=False)
                if (protected_after != protected_before or rechecked_schema != stopped_schema
                        or auth._verify_enrolled_custody(docker, spec, state, running=False)
                        != (cid, stopped_inventory, stopped_window)):
                    raise DeploymentKitError("Stopped custody or schema changed during successor compatibility check.")
                successor = {**prior, "image": image}
                successor["specSha256"] = auth._state_snapshot_hash({
                    key: value for key, value in successor.items() if key != "specSha256"
                })
                record = {"phase": "replacement-intent", "expectedState": expected_state}
                state["imageReplacement"] = record
                auth._custody_state_write(spec, state, "enrolled-maintenance-intent")
                auth._replace_stopped_enrollment_app(docker, spec, state, successor, record)
                _, inventory, window = auth._verify_enrolled_custody(docker, spec, state, running=False)
                record["phase"] = "verified-stopped"
                state["custodyStoppedWindow"] = window
                auth._custody_state_write(spec, state, auth._CUSTODY_STOPPED, fingerprint=inventory)
                completed.append(step)

            step = "start_serving"
            cid, _, _ = auth._verify_enrolled_custody(docker, spec, state, running=False)
            runtime = _runtime_spec(docker, spec, state, cid)
            result = auth._resume_stopped_enrollment_under_lock(docker, runtime, state, cid, rollout=True)
            completed.append(step)
            step = "verify_health"
            auth._verify_rollout_health(docker, runtime, state, image, wait_seconds=30)
            completed.append(step)
            step = "retain_image"
            pin = auth._pin_enrolled_image(docker, spec, image, prior=predecessor)
            return {**result, "state": "ready", "healthStatus": 200,
                    "activeImageTag": pin, "completedSteps": [*completed, step], "failedStep": None}
    except DeploymentKitError as error:
        return {"state": "blocked", "completedSteps": completed, "failedStep": step, "error": str(error)}


def _retention_predecessor(state: dict[str, Any]) -> str | None:
    for key, field in (("imageReplacement", "priorImage"), ("schemaMigration", "oldImage")):
        record = state.get(key)
        if (isinstance(record, dict) and record.get("successorImage") == state["appImage"]
                and record.get("successorContainerId") == state["resourceIds"].get("appContainer")):
            prior = record.get(field)
            if isinstance(prior, str) and _IMAGE.fullmatch(prior) and prior != state["appImage"]:
                return prior
    return None
