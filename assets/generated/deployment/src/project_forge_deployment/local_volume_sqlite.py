"""Workstation-only execution of the application's SQLite maintenance contract."""

from contextlib import ExitStack
import hashlib
import json
import re
import uuid

from .errors import DeploymentKitError
from .local_scope import scope_key, writer_lock
from .local_volume import (
    CONTAINER_ID, GENERATION, PREFIX, ROLE, Custody, Engine, attachments,
    labels, mount_arg, running, verify_mounts, volume_name,
)
from .sqlite_adapter import _normalize_env


_PREPARE = """\
import os, sys
path, owner = sys.argv[1:]
if os.listdir(path):
    raise SystemExit(1)
os.chmod(path, 0o700)
os.chown(path, *map(int, owner.split(':')))
"""

_INTEGRITY = """\
import hashlib, json, os, sqlite3, stat, sys
from pathlib import Path
kind, filename = sys.argv[1:]
p = Path('/data') / filename
for s in ('', '-wal', '-shm', '-journal'):
    f = p.with_name(p.name + s)
    if os.path.lexists(f) and not stat.S_ISREG(f.lstat().st_mode):
        raise SystemExit(1)
if not p.is_file() or (kind == 'artifact' and set(os.listdir('/data')) != {filename}):
    raise SystemExit(1)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise SystemExit(1)
with p.open('rb') as f:
    print(json.dumps({'sha256': hashlib.file_digest(f, 'sha256').hexdigest(),
                      'bytes': p.stat().st_size, 'integrity': 'ok'}))
"""


class CheckRefused(DeploymentKitError):
    """A verified, cleaned-up read-only compatibility command refused the database."""


def maintenance_env(values):
    entries = list(values.items() if isinstance(values, dict) else values)
    return _normalize_env(entries) if entries else {}


def _job(custody, image, mounts, arguments, env, *, allowed=(), helper=None):
    engine, scope = custody.engine, custody.scope
    engine.image(image)
    declared = engine.inspect("image", image)["Config"].get("Volumes") or {}
    if set(declared) - {target for _, target, _ in mounts}:
        raise DeploymentKitError("Maintenance image declares an unapproved automatic mount.")
    volumes = [volume for volume, _, _ in mounts]
    attachments(engine, volumes, allowed, scope=scope)
    token = uuid.uuid4().hex
    name = f"pf-local-sqlite-job-{token}"
    expected_labels = {**labels(scope), ROLE: "maintenance", GENERATION: token}
    user = "0:0" if helper == "prepare" else scope["runAs"]
    custody.pending(job={"name": name, "labels": expected_labels, "image": image})
    args = ["create", "--pull", "never", "--name", name, "--network", "none",
            "--restart", "no", "--user", user, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--no-healthcheck",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m"]
    if helper == "prepare":
        args += ["--cap-add", "CHOWN"]
    for key, value in expected_labels.items():
        args += ["--label", f"{key}={value}"]
    for volume, target, readonly in mounts:
        args += mount_arg(volume, target, readonly)
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    if helper:
        args += ["--entrypoint", "python3"]
    cid = engine.run([*args, image, *arguments]).stdout.strip()
    if not CONTAINER_ID.fullmatch(cid):
        raise DeploymentKitError("Maintenance job full ID is unavailable; pending custody retained.")
    custody.pending(job={**custody.state["pending"]["job"], "id": cid})

    def owned(info):
        return (info.get("Id") == cid and info.get("Name") == "/" + name
                and info.get("Image") == image
                and all((info.get("Config", {}).get("Labels") or {}).get(key) == value
                        for key, value in expected_labels.items()))

    try:
        found = attachments(engine, volumes, [*allowed, cid], scope=scope)[cid]
        host, config = found.get("HostConfig", {}), found.get("Config", {})
        if (not owned(found) or found["State"].get("Status") != "created"
                or config.get("User") != user or host.get("NetworkMode") != "none"
                or host.get("RestartPolicy", {}).get("Name") != "no"
                or host.get("Privileged") is not False or host.get("ReadonlyRootfs") is not True
                or host.get("PortBindings") not in ({}, None)
                or host.get("CapDrop") != ["ALL"] or (host.get("CapAdd") or []) != (
                    ["CAP_CHOWN"] if helper == "prepare" else [])
                or host.get("SecurityOpt") not in (["no-new-privileges"], ["no-new-privileges:true"])):
            raise DeploymentKitError("Exact maintenance container does not match the execution boundary.")
        verify_mounts(found, mounts)
        result = engine.run(["start", "--attach", cid], check=False, timeout=90)
        finished = engine.inspect("container", cid)
        end = finished.get("State", {})
        if (not owned(finished) or end.get("Status") != "exited" or end.get("OOMKilled") is not False
                or end.get("Error") != "" or type(end.get("ExitCode")) is not int
                or not 0 <= end["ExitCode"] < 125 or result.returncode != end["ExitCode"]):
            raise DeploymentKitError("Maintenance exit was not verified; pending custody retained.")
    finally:
        # Never clean up using the name alone, including after an ambiguous create.
        found = engine.inspect("container", cid)
        if not owned(found):
            raise DeploymentKitError("Maintenance job ownership changed; cleanup not attempted.")
        if running(found):
            engine.run(["stop", cid])
            found = engine.inspect("container", cid)
        if not owned(found) or running(found):
            raise DeploymentKitError("Maintenance job stop could not be verified; cleanup not attempted.")
        engine.run(["rm", cid])
        if engine.inspect("container", cid, missing=True) is not None:
            raise DeploymentKitError("Maintenance job cleanup could not be verified.")
        attachments(engine, volumes, allowed, scope=scope)
        custody.pending(job=None)
    if result.returncode:
        if arguments == ["--check-rollback-compatibility"]:
            raise CheckRefused("Selected image refused SQLite compatibility; no startup was attempted.")
        raise DeploymentKitError("SQLite maintenance failed; pending custody retained.")
    return result.stdout


def _prepare(custody, volume, *, allowed=()):
    _job(custody, custody.state["helperImage"], [(volume, "/data", False)],
         ["-I", "-B", "-c", _PREPARE, "/data", custody.scope["runAs"]], {},
         allowed=allowed, helper="prepare")


def integrity(custody, volume, *, allowed=(), artifact=False):
    output = _job(custody, custody.state["helperImage"], [(volume, "/data", True)],
                  ["-I", "-B", "-c", _INTEGRITY, "artifact" if artifact else "database",
                   custody.scope["databaseFile"]], {}, allowed=allowed, helper="integrity")
    try:
        evidence = json.loads(output)
    except ValueError as error:
        raise DeploymentKitError("SQLite integrity evidence is invalid.") from error
    if (not isinstance(evidence, dict) or set(evidence) != {"sha256", "bytes", "integrity"}
            or evidence["integrity"] != "ok" or type(evidence["bytes"]) is not int
            or evidence["bytes"] <= 0 or not CONTAINER_ID.fullmatch(str(evidence["sha256"]))):
        raise DeploymentKitError("SQLite integrity evidence is incomplete.")
    return evidence


def check(custody, image, volume, env, *, allowed=()):
    _job(custody, image, [(volume, "/data", True)],
         ["--check-rollback-compatibility"], env, allowed=allowed)


def _copy(custody, image, source, target, env, *, allowed=()):
    _job(custody, image, [(source, "/data", True), (target, "/backup", False)],
         ["--backup", "--backup-path", "/backup/" + custody.scope["databaseFile"]], env, allowed=allowed)


def _backup(custody, image, env, allowed):
    source = custody.state["volume"]
    integrity(custody, source, allowed=allowed)
    backup_id = uuid.uuid4().hex
    backup = custody.create_volume(f"{source['Name']}-backup-{backup_id}", "backup", allowed=allowed)
    _prepare(custody, backup, allowed=allowed)
    _copy(custody, image, source, backup, env, allowed=allowed)
    artifact = integrity(custody, backup, allowed=allowed, artifact=True)
    check(custody, image, backup, env, allowed=allowed)
    receipt = {"id": backup_id, "scope": custody.scope, "engine": custody.engine.id,
               "source": source, "sourceImage": custody.state["accepted"]["image"],
               "backupImage": image, "volume": backup, "artifact": artifact}
    custody.write(backups={**custody.state["backups"], backup_id: receipt})
    return receipt


def _snapshot(custody):
    from .local_volume_runtime import observe
    info = observe(custody)
    return {"state": custody.state, "running": running(info) if info else False}


def _observe_operation(engine, action, scope, image, helper, backup_image, source, backup_id):
    custody = Custody(engine, scope)
    origin = None
    receipt = None
    if action == "status" and (custody.state is None or custody.state.get("pending") is not None):
        snapshot = {"state": custody.state, "running": None}
    elif action in ("first-install", "restore-isolated"):
        custody.require_fresh()
        engine.image(helper)
        snapshot = None
    else:
        snapshot = _snapshot(custody)
        if action != "status" and (not custody.state["accepted"] or snapshot["running"]):
            raise DeploymentKitError("SQLite maintenance requires the known exact stopped runtime.")
    if action != "status":
        engine.image(image)
    if action == "migrate":
        engine.image(backup_image)
    if action == "restore-isolated":
        if (not source or scope_key(source["appSlug"], source["environment"])
                == scope_key(scope["appSlug"], scope["environment"])):
            raise DeploymentKitError("Restore requires a distinct fresh scope.")
        origin = Custody(engine, source)
        state = origin.require_ready()
        receipt = state["backups"].get(backup_id)
        if (not isinstance(backup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", backup_id)
                or not isinstance(receipt, dict) or receipt.get("id") != backup_id
                or receipt.get("scope") != source or receipt.get("engine") != engine.id
                or receipt.get("source") != state["volume"] or image != receipt.get("backupImage")):
            raise DeploymentKitError("Restore requires an exact verified backup and its exact copy image.")
        origin.verify_role(receipt.get("volume"), f"{volume_name(source)}-backup-{backup_id}", "backup")
        attachments(engine, [receipt["volume"]], ())
    return custody, origin, {"action": action, "scope": scope, "engine": engine.id,
                             "image": image, "helperImage": helper, "backupImage": backup_image,
                             "observed": snapshot, "source": source, "backup": receipt}


def operation(action, scope, *, image=None, helper=None, backup_image=None, source=None,
              backup_id=None, env=(), approved=None):
    if action not in {"status", "first-install", "backup", "migrate", "rollback-check", "restore-isolated"}:
        raise DeploymentKitError("Unsupported workstation SQLite operation.")
    if action == "status" and approved is not None:
        raise DeploymentKitError("Workstation SQLite status is read-only.")
    engine = Engine()
    env = maintenance_env(env)
    env_digest = hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()
    if approved is None:
        plan = _observe_operation(engine, action, scope, image, helper, backup_image, source, backup_id)[2]
        return {**plan, "maintenanceVariableNames": sorted(env), "_maintenanceDigest": env_digest}
    scopes = [scope] + ([source] if source else [])
    with ExitStack() as locks:
        for selected in sorted(scopes, key=lambda x: scope_key(x["appSlug"], x["environment"])):
            locks.enter_context(writer_lock(selected["appSlug"], selected["environment"]))
        custody, _, actual = _observe_operation(
            engine, action, scope, image, helper, backup_image, source, backup_id)
        if {**actual, "maintenanceVariableNames": sorted(env), "_maintenanceDigest": env_digest} != approved:
            raise DeploymentKitError("SQLite custody changed after review; obtain a fresh plan.")
        receipt = None
        if action in ("first-install", "restore-isolated"):
            custody.reserve(action, helper, {"image": image})
            volume = custody.create_volume(volume_name(scope), "data")
            custody.write(volume=volume)
            _prepare(custody, volume)
            if action == "first-install":
                _job(custody, image, [(volume, "/data", False)], ["--migrate", "--first-install"], env)
            else:
                receipt = actual["backup"]
                backup = receipt["volume"]
                if integrity(custody, backup, artifact=True) != receipt["artifact"]:
                    raise DeploymentKitError("Backup bytes or integrity differ from accepted evidence.")
                _copy(custody, image, backup, volume, env)
                if integrity(custody, backup, artifact=True) != receipt["artifact"]:
                    raise DeploymentKitError("Backup changed during isolated restore.")
            integrity(custody, volume)
            check(custody, image, volume, env)
        else:
            volume = custody.state["volume"]
            allowed = [custody.state["accepted"]["id"]]
            custody.write(pending={"action": action, "image": image, "containerId": allowed[0]})
            if action == "backup":
                receipt = _backup(custody, image, env, allowed)
            elif action == "migrate":
                receipt = _backup(custody, backup_image, env, allowed)
                custody.pending(preMigrationBackup=receipt["id"])
                _job(custody, image, [(volume, "/data", False)], ["--migrate"], env, allowed=allowed)
                integrity(custody, volume, allowed=allowed)
                check(custody, image, volume, env, allowed=allowed)
            elif action == "rollback-check":
                try:
                    check(custody, image, volume, env, allowed=allowed)
                except CheckRefused:
                    custody.write(pending=None)
                    raise
            else:
                raise DeploymentKitError("Unsupported workstation SQLite mutation.")
        custody.write(pending=None)
        return {"action": action, "scope": scope, "volume": volume, "image": image,
                "backup": receipt, "applicationRecoveryReady": False, "mutated": True}
