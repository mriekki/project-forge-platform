"""Exact local Docker custody for ordinary workstation SQLite volumes."""

import json
import os
from pathlib import PurePosixPath
import re
import shutil
import subprocess
import sys
import uuid

from .errors import DeploymentKitError
from .local_scope import marker_path, read_private, reservation_path, scope_key, write_private
from .sqlite_adapter import _database_file, _owner_repo, _slug


PREFIX = "com.mriekki.project-forge"
ROLE = PREFIX + ".sqlite-role"
GENERATION = PREFIX + ".sqlite-generation"
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def identity(owner, app, environment, database, run_as, *, production=False):
    environment = _slug(environment, "environment")
    if production or environment == "production":
        raise DeploymentKitError("Named-volume SQLite is not supported for Production.")
    if not isinstance(run_as, str) or not re.fullmatch(r"[1-9][0-9]{0,9}:[1-9][0-9]{0,9}", run_as):
        raise DeploymentKitError("Named-volume SQLite requires an explicit non-root numeric UID:GID.")
    if any(int(part) >= 2**32 - 1 for part in run_as.split(":")):
        raise DeploymentKitError("Named-volume SQLite UID:GID is out of range.")
    return {"ownerRepo": _owner_repo(owner), "appSlug": _slug(app, "appSlug"),
            "environment": environment,
            "databaseFile": _database_file(database), "runAs": run_as}


def labels(scope):
    return {f"{PREFIX}.owner-repo": scope["ownerRepo"], f"{PREFIX}.app-slug": scope["appSlug"],
            f"{PREFIX}.environment": scope["environment"]}


def volume_name(scope):
    return "pf-local-sqlite-" + scope_key(scope["appSlug"], scope["environment"])


def require_local_connection():
    if sys.platform != "linux" or any(key in os.environ for key in (
            "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS", "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH", "DOCKER_API_VERSION")):
        raise DeploymentKitError("Named-volume SQLite requires the Linux default Unix Docker connection without overrides.")


class Engine:
    def __init__(self):
        require_local_connection()
        self.docker = shutil.which("docker")
        if not self.docker:
            raise DeploymentKitError("Docker CLI is unavailable.")
        if self._invoke(["context", "show"]).stdout.strip() != "default":
            raise DeploymentKitError("Select the default local Unix Docker context.")
        self.id = self._engine_id()

    def _invoke(self, args, *, check=True, timeout=60):
        command = args[2] if args[0] == "--host" else args[0]
        try:
            result = subprocess.run(
                [self.docker, *args], stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DeploymentKitError(f"Docker {command} could not be completed; inspect exact custody.") from error
        if check and result.returncode:
            raise DeploymentKitError(f"Docker {command} failed (exit {result.returncode}); inspect exact custody.")
        return result

    def _engine_id(self):
        engine = self._invoke(["--host", "unix:///var/run/docker.sock", "info", "--format", "{{.ID}}"]).stdout.strip()
        if not engine:
            raise DeploymentKitError("Local Docker daemon identity is unavailable.")
        return engine

    def run(self, args, *, check=True, timeout=60):
        self.recheck()
        return self.query(args, check=check, timeout=timeout)

    def recheck(self):
        require_local_connection()
        if self._engine_id() != self.id:
            raise DeploymentKitError("Local Docker daemon changed; reconcile explicitly.")

    def query(self, args, *, check=True, timeout=60):
        require_local_connection()
        return self._invoke(["--host", "unix:///var/run/docker.sock", *args], check=check, timeout=timeout)

    def inspect(self, kind, name, *, missing=False):
        result = self.query([kind, "inspect", name], check=False)
        if result.returncode:
            message = result.stderr.lower().strip()
            if missing and (message in (
                    f"error: no such {kind}: {name.lower()}",
                    f"error response from daemon: no such {kind}: {name.lower()}",
                    f"error response from daemon: get {name.lower()}: no such volume")):
                return None
            raise DeploymentKitError(f"Exact Docker {kind} inspection failed.")
        try:
            value = json.loads(result.stdout)
            if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
                return value[0]
        except ValueError as error:
            raise DeploymentKitError(f"Invalid Docker {kind} inspection.") from error
        raise DeploymentKitError(f"Ambiguous Docker {kind} inspection.")

    def image(self, image):
        if not isinstance(image, str) or not IMAGE_ID.fullmatch(image):
            raise DeploymentKitError("Select a cached exact immutable Docker image ID.")
        actual = self.inspect("image", image)
        if actual.get("Id") != image or set(actual.get("Config", {}).get("Volumes") or {}) - {"/data", "/backup"}:
            raise DeploymentKitError("Image identity or declared volumes do not match the SQLite contract.")
        return image

    def containers(self):
        ids = self.query(["container", "ls", "-aq", "--no-trunc"]).stdout.split()
        if any(not CONTAINER_ID.fullmatch(cid) for cid in ids) or len(ids) != len(set(ids)):
            raise DeploymentKitError("Invalid Docker container inventory.")
        if not ids:
            return {}
        try:
            entries = json.loads(self.query(["container", "inspect", *ids]).stdout)
            inventory = {info["Id"]: info for info in entries}
        except (ValueError, KeyError, TypeError) as error:
            raise DeploymentKitError("Invalid Docker container inspection inventory.") from error
        if set(inventory) != set(ids) or len(entries) != len(ids):
            raise DeploymentKitError("Docker container inventory changed during inspection.")
        return inventory


def running(info):
    state = info.get("State", {})
    if (state.get("Running") is False and state.get("Status") in ("created", "exited")
            and state.get("Restarting") is False and state.get("Dead") is False):
        return False
    if state.get("Running") is True and state.get("Status") == "running":
        return True
    raise DeploymentKitError("Container state is ambiguous; reconcile explicitly.")


def volume_record(engine, name, expected_labels):
    info = engine.inspect("volume", name)
    if (info.get("Name") != name or info.get("Labels") != expected_labels
            or info.get("Driver") != "local" or info.get("Scope") != "local"
            or info.get("Options") not in (None, {})
            or not isinstance(info.get("CreatedAt"), str) or not info["CreatedAt"]
            or not isinstance(info.get("Mountpoint"), str) or not info["Mountpoint"].startswith("/")):
        raise DeploymentKitError("Volume generation, ownership or local-driver metadata is invalid.")
    return {key: info[key] for key in ("Name", "Labels", "Driver", "Scope", "CreatedAt", "Mountpoint")}


def verify_volume(engine, volume):
    if (not isinstance(volume, dict) or set(volume) != {
            "Name", "Labels", "Driver", "Scope", "CreatedAt", "Mountpoint"}
            or not isinstance(volume.get("Name"), str) or not isinstance(volume.get("Labels"), dict)):
        raise DeploymentKitError("Recorded volume identity is malformed.")
    if volume_record(engine, volume["Name"], volume["Labels"]) != volume:
        raise DeploymentKitError("Recorded volume identity changed; reconcile explicitly.")


def overlaps(a, b):
    a, b = PurePosixPath(a), PurePosixPath(b)
    return a == b or a in b.parents or b in a.parents


def attachments(engine, volumes, allowed, *, scope=None, active=(), prospective=()):
    engine.recheck()
    for volume in volumes:
        verify_volume(engine, volume)
    expected_names = {volume["Name"] for volume in volumes}
    seen = set()
    containers = engine.containers()
    for cid, info in containers.items():
        mounts = info.get("Mounts")
        if (info.get("Id") != cid or not isinstance(mounts, list)
                or any(not isinstance(mount, dict) for mount in mounts)):
            raise DeploymentKitError("Ambiguous Docker mount inventory.")
        attached = {mount.get("Name") for mount in mounts if mount.get("Type") == "volume"}
        binds = [mount.get("Source") for mount in mounts if mount.get("Type") == "bind"]
        if any(not isinstance(source, str) or not source.startswith("/") for source in binds):
            raise DeploymentKitError("Ambiguous Docker bind source.")
        mountpoints = [volume["Mountpoint"] for volume in volumes] + list(prospective)
        if any(overlaps(source, path) for source in binds for path in mountpoints):
            raise DeploymentKitError("Docker bind overlaps protected SQLite volume storage.")
        attrs = info.get("Config", {}).get("Labels") or {}
        ordinary_scope = (scope is not None
                          and attrs.get(PREFIX + ".placement") == "workstation"
                          and all(attrs.get(key) == value for key, value in labels(scope).items()
                                  if not key.endswith(".owner-repo")))
        if attached & expected_names or ordinary_scope or cid in allowed:
            if cid not in allowed or (running(info) and cid not in active):
                raise DeploymentKitError("Unexpected SQLite attachment, scope occupant or active writer.")
            seen.add(cid)
    if seen != set(allowed):
        raise DeploymentKitError("A recorded SQLite container is missing.")
    return containers


def mount_arg(volume, target, readonly):
    return ["--mount", f"type=volume,source={volume['Name']},target={target},volume-nocopy"
            + (",readonly" if readonly else "")]


def verify_mounts(info, mounts):
    host = info.get("HostConfig", {})
    if host.get("Binds") not in (None, []):
        raise DeploymentKitError("Legacy or ambiguous Docker mount configuration.")
    expected = {(volume["Name"], target): (volume, readonly) for volume, target, readonly in mounts}
    configured, effective = host.get("Mounts"), info.get("Mounts")
    if not isinstance(configured, list) or not isinstance(effective, list):
        raise DeploymentKitError("Missing configured or effective Docker mounts.")
    for entries, actual in ((configured, False), (effective, True)):
        seen = set()
        for mount in entries:
            target = mount.get("Destination" if actual else "Target")
            key = (mount.get("Name" if actual and mount.get("Type") == "volume" else "Source"), target)
            if key in seen:
                raise DeploymentKitError("Duplicate Docker mount.")
            seen.add(key)
            if mount.get("Type") == "volume" and key in expected:
                volume, readonly = expected[key]
                if actual:
                    valid = (mount.get("RW") is (not readonly) and mount.get("Driver") == "local"
                             and mount.get("Source") == volume["Mountpoint"])
                else:
                    valid = (mount.get("ReadOnly", False) is readonly
                             and mount.get("VolumeOptions") == {"NoCopy": True}
                             and not (set(mount) - {"Type", "Source", "Target", "ReadOnly", "VolumeOptions"}))
            else:
                valid = False
            if not valid:
                raise DeploymentKitError("Configured or effective SQLite mount differs from the exact plan.")
        if seen != set(expected):
            raise DeploymentKitError("Configured or effective SQLite mount is missing.")


class Custody:
    def __init__(self, engine, scope):
        self.engine, self.scope = engine, scope
        app, environment = scope["appSlug"], scope["environment"]
        self.path = reservation_path(app, environment)
        self.marker = marker_path(app, environment)
        self.pin = {"path": str(self.path), "engine": engine.id, "scope": scope}
        pin = read_private(self.marker)
        if pin == {"mode": "legacy"}:
            raise DeploymentKitError("Existing legacy workstation scope cannot be adopted as a named volume.")
        self.state = read_private(self.path)
        if pin is None and self.state is None:
            return
        if pin != self.pin or self.state is None or any(
                self.state.get(key) != value for key, value in {**self.pin, "schemaVersion": 1}.items()):
            raise DeploymentKitError("Existing SQLite custody belongs to another root, owner or daemon, or is incomplete.")

    def require_ready(self):
        if self.state is None or self.state.get("pending") is not None or not self.state.get("volume"):
            raise DeploymentKitError("SQLite volume is not prepared or has a pending operation; reconcile explicitly.")
        state = self.state
        volume = state["volume"]
        if ("pending" not in state or "accepted" not in state or not isinstance(state.get("backups"), dict)
                or not IMAGE_ID.fullmatch(str(state.get("helperImage"))) or not isinstance(volume, dict)):
            raise DeploymentKitError("SQLite custody metadata is incomplete.")
        self.verify_role(volume, volume_name(self.scope), "data")
        accepted = state["accepted"]
        if accepted is not None and (
                not isinstance(accepted, dict)
                or not CONTAINER_ID.fullmatch(str(accepted.get("id")))
                or not IMAGE_ID.fullmatch(str(accepted.get("image")))
                or not CONTAINER_ID.fullmatch(str(accepted.get("specSha256")))
                or any(accepted.get(key) != self.scope[key] for key in ("ownerRepo", "appSlug", "environment", "runAs"))
                or accepted.get("persistence") != {"mode": "named-volume", "dataContainerPath": "/data",
                                                   "databaseFile": self.scope["databaseFile"]}):
            raise DeploymentKitError("Recorded SQLite runtime identity is malformed or belongs to another scope.")
        return self.state

    def verify_role(self, volume, name, role):
        attrs = volume.get("Labels") if isinstance(volume, dict) else None
        if (not isinstance(attrs, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(attrs.get(GENERATION)))
                or attrs != {**labels(self.scope), ROLE: role, GENERATION: attrs[GENERATION]}
                or volume.get("Name") != name):
            raise DeploymentKitError("Recorded SQLite volume is outside the expected scope or role.")
        verify_volume(self.engine, volume)

    def require_fresh(self):
        if self.state is not None:
            raise DeploymentKitError("First-install/restore requires a fresh scope without custody history.")
        default = self.marker.parent.parent / "local-apps" / self.scope["appSlug"] / self.scope["environment"]
        for root in {self.path.parent, default}:
            if os.path.lexists(root) and (root.resolve() != root or not root.is_dir() or any(root.iterdir())):
                raise DeploymentKitError("Existing workstation metadata or directory storage cannot be adopted.")
        name = volume_name(self.scope)
        if self.engine.inspect("volume", name, missing=True) is not None:
            raise DeploymentKitError("Existing Docker volume without its exact reservation cannot be adopted.")
        attachments(self.engine, [], (), scope=self.scope, prospective=[self.prospective_mountpoint(name)])

    def prospective_mountpoint(self, name):
        root = self.engine.query(["info", "--format", "{{.DockerRootDir}}"]).stdout.strip()
        path = PurePosixPath(root)
        if not path.is_absolute() or ".." in path.parts or path == PurePosixPath("/"):
            raise DeploymentKitError("Local Docker storage root is unavailable.")
        return str(path / "volumes" / name / "_data")

    def write(self, **changes):
        if read_private(self.marker) != self.pin or read_private(self.path) != self.state:
            raise DeploymentKitError("Workstation custody changed during the operation; reconcile explicitly.")
        updated = {**(self.state or {}), **self.pin, "schemaVersion": 1, **changes}
        write_private(self.path, updated)
        self.state = updated

    def reserve(self, action, helper, pending):
        self.require_fresh()
        write_private(self.marker, self.pin)
        self.write(helperImage=helper, accepted=None, backups={}, pending={"action": action, **pending})

    def create_volume(self, name, role, *, allowed=()):
        generation = uuid.uuid4().hex
        expected = {**labels(self.scope), ROLE: role, GENERATION: generation}
        if self.engine.inspect("volume", name, missing=True) is not None:
            raise DeploymentKitError("Refusing to overwrite an existing volume.")
        mountpoint = self.prospective_mountpoint(name)
        source = self.state.get("volume")
        attachments(self.engine, [source] if source else [], allowed, scope=self.scope, prospective=[mountpoint])
        self.pending(volumeName=name, volumeLabels=expected)
        args = ["volume", "create", "--driver", "local"]
        for key, value in expected.items():
            args.extend(["--label", f"{key}={value}"])
        if self.engine.run([*args, name]).stdout.strip() != name:
            raise DeploymentKitError("New SQLite volume name could not be verified.")
        volume = volume_record(self.engine, name, expected)
        if volume["Mountpoint"] != mountpoint:
            raise DeploymentKitError("Actual volume mountpoint differs from the checked Docker storage root.")
        return volume

    def pending(self, **changes):
        self.write(pending={**self.state["pending"], **changes})
