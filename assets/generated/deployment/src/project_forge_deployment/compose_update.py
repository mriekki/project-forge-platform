"""Fixed conventional Compose update adapter (local or strict SSH).

The host program is stdlib-only, consumes a closed JSON request on stdin,
and never runs project-provided commands. It makes no provider or DB changes.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone, timedelta
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time

MAX_RESPONSE = 4 * 1024 * 1024
MAX_BACKUP = 2 * 1024**3
SHA = re.compile(r"[a-f0-9]{64}")
ID = re.compile(r"sha256:[a-f0-9]{64}")
SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
IMAGE = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*@sha256:[a-f0-9]{64}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
ENV = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")


class HostRefused(ValueError):
    """Only controlled diagnostics may cross the native transport."""


def require(condition, message):
    if not condition:
        raise HostRefused(message)


def keys(value, names):
    return isinstance(value, dict) and set(value) == set(names.split())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def decode(data):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            require(key not in out, "Duplicate record key")
            out[key] = value
        return out
    require(isinstance(data, bytes) and len(data) <= MAX_RESPONSE, "Record exceeds bound")
    def invalid(_):
        raise HostRefused("Invalid JSON constant")
    return json.loads(data.decode(), object_pairs_hook=unique, parse_constant=invalid)


def canonical(path, *, directory=False):
    candidate = Path(path)
    require(candidate.is_absolute() and candidate.resolve(strict=True) == candidate
            and (candidate.is_dir() if directory else candidate.is_file()), "Noncanonical or missing target path")
    return candidate


def child(root, name):
    require(isinstance(name, str) and len(name) <= 256 and not name.startswith("/")
            and not any(part in {"", ".", ".."} for part in name.split("/")),
            "Invalid target-local relative path")
    path = canonical(root / name)
    require(path.is_relative_to(root), "Target-local file escapes directory")
    return path


def bytes_file(path, *, private=False, maximum=MAX_RESPONSE):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= maximum
            and path.resolve(strict=True) == path, "Unsafe target-local file")
    if private:
        require(before.st_uid == os.getuid() and before.st_mode & 0o077 == 0,
                "Target evidence or environment file is not private")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(fd)
        require(os.path.samestat(before, opened), "Target-local file changed")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(maximum + 1)
        after = os.fstat(fd)
        require(len(data) == opened.st_size and len(data) <= maximum
                and after.st_mtime_ns == opened.st_mtime_ns and os.path.samestat(path.lstat(), after),
                "Target-local file changed")
        return data
    finally:
        os.close(fd)


def hash_backup(path):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
            and 0 < before.st_size <= MAX_BACKUP and path.resolve(strict=True) == path,
            "Unsupported backup artifact")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(fd)
        require(os.path.samestat(before, opened), "Backup artifact changed")
        h = hashlib.sha256()
        count = 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while chunk := handle.read(1024 * 1024):
                count += len(chunk)
                require(count <= MAX_BACKUP, "Backup exceeds supported size")
                h.update(chunk)
        after = os.fstat(fd)
        require(count == opened.st_size and after.st_mtime_ns == opened.st_mtime_ns
                and os.path.samestat(path.lstat(), after), "Backup artifact changed")
        return h.hexdigest()
    finally:
        os.close(fd)


def validate_binding(binding, scope):
    require(keys(binding, "schemaVersion ownerRepo appSlug environment target adapter composeDirectory "
                          "composeProject composeFiles envFile imageVariable appService evidenceFile "
                          "backupDirectory backupMaxAgeHours daemonId health routeFiles maintenanceServices")
            and type(binding["schemaVersion"]) is int and binding["schemaVersion"] == 1
            and all(binding[key] == scope[key] for key in ("ownerRepo", "appSlug", "environment", "target", "adapter"))
            and match(SLUG, binding["composeProject"]) and match(SLUG, binding["appService"])
            and match(ENV, binding["imageVariable"]) and isinstance(binding["daemonId"], str)
            and 0 < len(binding["daemonId"]) <= 128
            and isinstance(binding["composeFiles"], list) and 1 <= len(binding["composeFiles"]) <= 8
            and isinstance(binding["routeFiles"], list) and 1 <= len(binding["routeFiles"]) <= 16
            and all(isinstance(n, str) for n in binding["composeFiles"] + binding["routeFiles"])
            and len(set(binding["composeFiles"])) == len(binding["composeFiles"])
            and len(set(binding["routeFiles"])) == len(binding["routeFiles"])
            and isinstance(binding["maintenanceServices"], list) and len(binding["maintenanceServices"]) <= 8
            and all(match(SLUG, name) and name != binding["appService"] for name in binding["maintenanceServices"])
            and len(set(binding["maintenanceServices"])) == len(binding["maintenanceServices"])
            and type(binding["backupMaxAgeHours"]) is int and 1 <= binding["backupMaxAgeHours"] <= 48,
            "Unsupported or mismatched Compose binding")
    health = binding["health"]
    require(keys(health, "port host path") and type(health["port"]) is int and 1 <= health["port"] <= 65535
            and match(HOST, health["host"]) and health["path"] == "/health", "Explicit loopback health binding required")
    require(all(isinstance(binding[key], str) and len(binding[key]) <= 1024 for key in
                ("composeDirectory", "envFile", "evidenceFile", "backupDirectory")), "Invalid target path binding")
    return binding


def run_docker(argv, root, environment, timeout=30):
    # Output is private and bounded before parsing; never echo Compose/inspect
    # output or stderr (may contain credentials).
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            p = subprocess.run(["docker", *argv], cwd=root, env=environment, stdin=subprocess.DEVNULL,
                               stdout=out, stderr=err, timeout=timeout, check=False)
            require(p.returncode == 0, "Docker/Compose operation failed; inspect native target")
            require(out.tell() <= MAX_RESPONSE, "Docker response exceeds bound")
            out.seek(0)
            return out.read(MAX_RESPONSE + 1)
    except (OSError, subprocess.SubprocessError):
        raise HostRefused("Docker/Compose observation or operation unavailable") from None


def safe_env(variable, override=None):
    # Do not let a workstation's COMPOSE_* or DOCKER_HOST redirect the operation.
    result = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "DOCKER_")) and k != variable}
    if override is not None:
        result[variable] = override
    return result


def health(binding):
    config = binding["health"]
    try:
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", config["port"], timeout=5)) as request:
            request.request("GET", "/health", headers={"Host": config["host"], "Connection": "close"})
            response = request.getresponse()
            response.read(65537)
            return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


def single_json(data):
    value = decode(data)
    require(isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict),
            "Exact Docker object required")
    return value[0]


def container_id(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "Invalid container identity")
    return value


def image_setting(data, variable):
    # Only a unique simple literal image assignment is supported; preserve
    # every unrelated byte, including line endings and comments.
    pattern = re.compile(rb"(?m)^" + variable.encode() + rb"=(ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+@sha256:[a-f0-9]{64})(\r?)$")
    rows = list(pattern.finditer(data))
    assignments = re.findall(rb"(?m)^\s*(?:export\s+)?" + variable.encode() + rb"\s*=", data)
    require(len(rows) == len(assignments) == 1, "Unique literal digest image setting required")
    return rows[0]


def image_identities(release):
    # Classic stores report the config digest as the image ID, containerd stores the manifest
    # digest. The reviewed receipt pins both.
    return {release["imageId"], "sha256:" + release["image"].rsplit("@sha256:", 1)[1]}


def effective_config(config):
    require(isinstance(config, dict) and isinstance(config.get("services"), dict),
            "Resolved Compose configuration unavailable")
    return config


class ComposeHost:
    def __init__(self, binding, scope, *, docker=run_docker, check_health=health):
        require(os.name == "posix", "Conventional adapter requires native Linux/WSL or Ubuntu SSH")
        self.binding = validate_binding(binding, scope)
        self.scope = scope
        self.root = canonical(binding["composeDirectory"], directory=True)
        rootstat = self.root.stat()
        require(rootstat.st_uid == os.getuid() and not rootstat.st_mode & 0o022,
                "Compose directory must be owned and not group/world writable")
        self.env_path = child(self.root, binding["envFile"])
        self.compose_files = [child(self.root, name) for name in binding["composeFiles"]]
        self.route_files = [child(self.root, name) for name in binding["routeFiles"]]
        require(self.env_path not in self.compose_files + self.route_files, "Image setting cannot overlap config files")
        self.variable, self.service = binding["imageVariable"], binding["appService"]
        self.command = ["compose", "--project-directory", str(self.root), "--env-file", str(self.env_path),
                        "--project-name", binding["composeProject"]]
        for path in self.compose_files:
            self.command += ["--file", str(path)]
        self.docker = docker
        self.check_health = check_health

    def call(self, args, *, override=None, timeout=30):
        return self.docker(args, self.root, safe_env(self.variable, override), timeout)

    def compose(self, args, *, override=None, timeout=30):
        return self.call(self.command + args, override=override, timeout=timeout)

    def daemon(self):
        context = single_json(self.call(["context", "inspect"]))
        endpoint = context.get("Endpoints", {}).get("docker", {}).get("Host")
        require(isinstance(endpoint, str) and endpoint.startswith("unix:///"),
                "Only the bound target-local Docker daemon is supported")
        value = self.call(["info", "--format", "{{.ID}}"]).decode().strip()
        require(value == self.binding["daemonId"], "Docker daemon identity differs from binding")
        return value

    def config(self, override=None):
        return effective_config(decode(self.compose(["config", "--format", "json"], override=override)))

    def app_config(self, config):
        app = config["services"].get(self.service)
        require(isinstance(app, dict) and match(IMAGE, app.get("image"))
                and not any(k in app for k in ("build", "post_start", "pre_stop", "develop", "volumes_from"))
                and app.get("privileged") is not True,
                "Unsupported app service; requires an immutable conventional Compose image")
        # No anonymous volumes or explicit Docker socket mounts; do not
        # provision storage or accept arbitrary host lifecycle changes.
        for volume in app.get("volumes", []):
            require(isinstance(volume, dict) and volume.get("type") in {"bind", "volume"}
                    and isinstance(volume.get("source"), str) and volume["source"]
                    and isinstance(volume.get("target"), str) and volume["target"].startswith("/")
                    and "docker.sock" not in volume["source"], "Unsupported app mount")
        return app

    def ids(self):
        data = self.compose(["ps", "--all", "--quiet"]).decode().splitlines()
        require(0 < len(data) <= 100 and len(set(data)) == len(data), "Incomplete Compose container inventory")
        results = {}
        for cid in data:
            row = single_json(self.call(["container", "inspect", container_id(cid)]))
            labels = row.get("Config", {}).get("Labels") or {}
            name = labels.get("com.docker.compose.service")
            require(labels.get("com.docker.compose.project") == self.binding["composeProject"] and match(SLUG, name)
                    and name not in results and row.get("Id") == cid,
                    "Ambiguous or different Compose project container")
            results[name] = row
        require(self.service in results, "Exact running app must already exist")
        require(not any(name in results for name in self.binding["maintenanceServices"]),
                "Declared inactive maintenance service has a container; reconcile first")
        return results

    def image_metadata(self, image):
        row = single_json(self.call(["image", "inspect", image]))
        require(match(ID, row.get("Id")) and row.get("Os") == "linux" and row.get("Architecture") == "amd64"
                and image in (row.get("RepoDigests") or []), "Exact local image digest/platform not observed")
        return row["Id"]

    def mount_identity(self, row, app, config):
        observed = row.get("Mounts")
        require(isinstance(observed, list) and len(observed) <= 64, "Container mount identity unavailable")
        projection = []
        desired = list(app.get("volumes", []))
        # Compose file-backed secrets appear as read-only bind mounts. Verify
        # exact source/target inode and permissions without reading secret bytes.
        for secret in app.get("secrets", []):
            require(isinstance(secret, dict) and isinstance(secret.get("source"), str),
                    "Unsupported app secret declaration")
            record = config.get("secrets", {}).get(secret["source"], {})
            source = record.get("file")
            target = secret.get("target", secret["source"])
            require(isinstance(source, str) and isinstance(target, str) and target
                    and (target.startswith("/") or "/" not in target), "Only explicit file-backed secrets supported")
            if not target.startswith("/"):
                target = "/run/secrets/" + target
            desired.append({"type": "bind", "source": source, "target": target, "read_only": True})
        require(len(desired) == len(observed), "Unexpected app mounts")
        for expected in desired:
            matches = [value for value in observed if value.get("Destination") == expected["target"]]
            require(len(matches) == 1, "Expected persistent app mount absent or ambiguous")
            value = matches[0]
            kind = expected["type"]
            require(value.get("Type") == kind and value.get("RW") == (not expected.get("read_only", False)),
                    "App mount type or protection differs")
            if kind == "bind":
                source = Path(expected["source"])
                require(source.is_absolute() and source.exists() and source.resolve() == source
                        and value.get("Source") == str(source), "Bind mount identity differs")
                st = source.stat()
                identity = [str(source), st.st_dev, st.st_ino]
            else:
                volume = config.get("volumes", {}).get(expected["source"], {})
                actual = volume.get("name")
                require(isinstance(actual, str) and actual == value.get("Name"), "Named volume identity differs")
                detail = single_json(self.call(["volume", "inspect", actual]))
                require(detail.get("Name") == actual and isinstance(detail.get("Mountpoint"), str)
                        and detail.get("Driver") == "local", "Named volume unavailable")
                identity = [actual, detail["Mountpoint"], detail.get("CreatedAt")]
            projection.append([expected["target"], kind, identity, value["RW"]])
        return digest(sorted(projection))

    def observe(self, *, require_healthy=True, require_aligned=True):
        daemon = self.daemon()
        env_bytes = bytes_file(self.env_path, private=True)
        setting = image_setting(env_bytes, self.variable)
        current = setting.group(1).decode()
        config = self.config()
        app = self.app_config(config)
        require(app["image"] == current, "Effective configured image differs from image setting")
        containers = self.ids()
        row = containers[self.service]
        actual = row.get("Image")
        running = row.get("State", {}).get("Running") is True
        actual_reference = row.get("Config", {}).get("Image")
        desired = current
        require(match(IMAGE, actual_reference) and actual == self.image_metadata(actual_reference),
                "Exact app container image identity unavailable")
        aligned = running and actual_reference == desired
        require(aligned or not require_aligned, "Configured and running app image are not aligned")
        current = actual_reference
        mounts = self.mount_identity(row, app, config)
        config_hash = digest(config)
        files_hash = digest([(str(p.relative_to(self.root)), hashlib.sha256(bytes_file(p)).hexdigest())
                             for p in self.compose_files + self.route_files])
        siblings = digest(sorted((name, item["Id"], item.get("Image"),
                                  item.get("State", {}).get("Running")) for name, item in containers.items()
                                 if name != self.service))
        health_ok = self.check_health(self.binding)
        require(health_ok is True or not require_healthy, "Loopback health not verified")
        scope = {**self.scope, "daemonId": daemon, "composeProject": self.binding["composeProject"],
                 "appService": self.service, "currentImage": current, "currentImageId": actual,
                 "desiredImage": desired, "aligned": aligned, "containerRunning": running,
                 "containerId": row["Id"], "mountIdentity": mounts, "configHash": config_hash,
                 "filesHash": files_hash, "siblingIdentity": siblings,
                 "environmentHash": hashlib.sha256(env_bytes).hexdigest(), "healthy": health_ok,
                 "bindingDigest": digest(self.binding)}
        return scope, config, env_bytes

    def evidence(self, observed, schema, known_good):
        evidence = decode(bytes_file(child(self.root, self.binding["evidenceFile"]), private=True))
        required = "schemaVersion ownerRepo appSlug environment target currentImage runtimeDigest observedAt schemaFingerprint backup rollbackImage"
        require(keys(evidence, required) and evidence["schemaVersion"] == 1
                and all(evidence[k] == observed[k] for k in ("ownerRepo", "appSlug", "environment", "target", "currentImage"))
                and evidence["runtimeDigest"] == digest(observed)
                and evidence["schemaFingerprint"] == schema and match(SHA, schema)
                and evidence["rollbackImage"] == known_good,
                "Target compatibility, runtime or rollback evidence differs" if known_good == observed["currentImage"]
                else "Only the known-good image named by fresh evidence can recover this unhealthy or half-applied app")
        now = datetime.now(timezone.utc)
        def age(value, limit):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            require(stamp.tzinfo is not None and timedelta(0) <= now - stamp <= limit,
                    "Target schema/backup evidence stale or future")
        age(evidence["observedAt"], timedelta(minutes=30))
        backup = evidence["backup"]
        require(keys(backup, "file sha256 createdAt sourceImage schemaFingerprint mountIdentity")
                and match(SHA, backup["sha256"]) and backup["sourceImage"] == known_good
                and backup["schemaFingerprint"] == schema and backup["mountIdentity"] == observed["mountIdentity"],
                "Backup evidence differs from exact running app")
        age(backup["createdAt"], timedelta(hours=self.binding["backupMaxAgeHours"]))
        backup_root = canonical(self.binding["backupDirectory"], directory=True)
        actual_backup = child(backup_root, backup["file"])
        require(hash_backup(actual_backup) == backup["sha256"], "Backup artifact checksum differs")
        return {"schemaFingerprint": schema, "observedAt": evidence["observedAt"],
                "backupCreatedAt": backup["createdAt"], "backupSha256": backup["sha256"],
                "rollbackImage": evidence["rollbackImage"], "evidenceDigest": digest(evidence)}

    def preview(self, release):
        require(keys(release, "image imageId schemaFingerprint receiptDigest") and match(IMAGE, release["image"])
                and match(ID, release["imageId"]) and match(SHA, release["schemaFingerprint"])
                and match(SHA, release["receiptDigest"]), "Verified exact release required")
        obs, config, env_bytes = self.observe(require_healthy=False, require_aligned=False)
        # An unhealthy or half-applied update may only recover to the image that
        # fresh evidence and its backup name as known good.
        recovery = not (obs["healthy"] and obs["aligned"])
        require(release["image"].split("@")[0] == obs["currentImage"].split("@")[0],
                "Proposed image belongs to a different registry package")
        proof = self.evidence(obs, release["schemaFingerprint"], release["image"] if recovery else obs["currentImage"])
        proposed = self.config(release["image"])
        app = self.app_config(proposed)
        require(app["image"] == release["image"], "Proposed effective image differs")
        original = json.loads(json.dumps(config))
        original["services"][self.service]["image"] = release["image"]
        # One image variable is also used by FMP's inactive backup/restore
        # profiles. Explicitly bound maintenance services may share that same
        # literal image setting; they are never started or replaced here.
        for name in self.binding["maintenanceServices"]:
            service = original["services"].get(name)
            if service is None and name not in proposed["services"]:
                continue
            require(isinstance(service, dict) and service.get("profiles") == ["maintenance"]
                    and service.get("image") == obs["desiredImage"],
                    "Maintenance profile is not the scoped inactive image consumer")
            service["image"] = release["image"]
            variables = service.get("environment", {})
            if self.variable in variables:
                require(variables[self.variable] == obs["desiredImage"], "Maintenance image binding differs")
                variables[self.variable] = release["image"]
        require(proposed == original, "Proposed configuration changes beyond the approved image setting")
        change = recovery or release["image"] != obs["currentImage"]
        result = {"schemaVersion": 1, "status": "PREVIEW" if change else "NOOP",
                  "kind": "deploy", "scope": obs, "proposedImage": release["image"],
                  "proposedImageId": release["imageId"], "proposedConfigHash": digest(proposed),
                  "receiptDigest": release["receiptDigest"], "evidence": proof, "recovery": recovery,
                  "writes": False, "canApply": change}
        result["previewDigest"] = digest(result)
        return result, env_bytes

    @contextlib.contextmanager
    def mutex(self):
        import fcntl
        # Permission to mutate only after explicit native confirmation.
        path = self.root / ".project-forge-compose-update.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_nlink == 1 and info.st_size == 0 and info.st_mode & 0o077 == 0
                    and os.path.samestat(info, path.lstat()), "Unsafe target coordination")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise HostRefused("Another target update is active") from None
            yield
        finally:
            os.close(fd)

    def write_image(self, previous, proposed):
        require(bytes_file(self.env_path, private=True) == previous, "Image setting changed after confirmation")
        match_value = image_setting(previous, self.variable)
        updated = previous[:match_value.start(1)] + proposed.encode() + previous[match_value.end(1):]
        fd, temp = tempfile.mkstemp(prefix=".pf-compose-image-", dir=self.env_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(updated)
                handle.flush()
                os.fsync(fd)
            require(bytes_file(self.env_path, private=True) == previous, "Image setting changed before replace")
            os.replace(temp, self.env_path)
            dfd = os.open(self.env_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            os.close(fd)
            if os.path.exists(temp):
                os.unlink(temp)

    def apply(self, release, expected, progress=lambda *_: None):
        # Native caller must have independently verified the exact owner/UI
        # confirmation; rebind the entire host preview under the target lock.
        step = "verify-preview"
        desired_changed = False
        pull_attempted = False
        prior = None
        with self.mutex():
            try:
                progress(step, "started")
                prior, env_bytes = self.preview(release)
                require(prior["canApply"] and prior["previewDigest"] == expected,
                        "Deploy preview changed; refresh before confirming")
                progress(step, "completed")
                step = "pull-image"
                progress(step, "started")
                pull_attempted = True
                self.compose(["pull", self.service], override=release["image"], timeout=600)
                require(self.image_metadata(release["image"]) in image_identities(release),
                        "Pulled digest/image ID differs from receipt")
                after_pull, _ = self.preview(release)
                require(after_pull == prior, "Target changed during pull; running app and desired config untouched")
                progress(step, "completed")
                step = "replace-app"
                progress(step, "started")
                # Mark uncertainty before the atomic operation; a late I/O
                # failure is not proof that desired configuration stayed put.
                desired_changed = True
                self.write_image(env_bytes, release["image"])
                before_replace, _, _ = self.observe(require_healthy=not prior["recovery"], require_aligned=False)
                require(before_replace["configHash"] == prior["proposedConfigHash"]
                        and before_replace["desiredImage"] == release["image"]
                        and all(before_replace[k] == prior["scope"][k] for k in (
                            "daemonId", "currentImage", "currentImageId", "containerId", "mountIdentity",
                            "filesHash", "siblingIdentity", "containerRunning", "bindingDigest")),
                        "Effective configuration or observed runtime changed before replacement")
                self.compose(["up", "-d", "--no-deps", "--no-build", "--pull", "never", self.service], timeout=300)
                progress(step, "completed")
                step = "verify-runtime"
                progress(step, "started")
                deadline = time.monotonic() + 90
                while True:
                    try:
                        observed, _, _ = self.observe()
                        break
                    except HostRefused:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(3)
                require(observed["currentImage"] == release["image"]
                        and observed["currentImageId"] in image_identities(release)
                        and observed["configHash"] == prior["proposedConfigHash"]
                        and all(observed[k] == prior["scope"][k] for k in
                                ("mountIdentity", "filesHash", "siblingIdentity", "daemonId")),
                        "Running digest, mounts, route, or sibling continuity not verified")
                progress(step, "completed")
                return {**prior, "status": "READY", "canApply": False, "writes": True, "observed": observed,
                        "humanAcceptance": "pending", "backupAfterUpdate": "not-observed",
                        "nextAction": "Verify sign-in, sync, backups and route; separately confirm any rollback"}
            except (ValueError, OSError, subprocess.SubprocessError):
                return {"schemaVersion": 1, "status": "FAILED", "kind": "deploy", "failedStep": step,
                        "desiredChangePossible": desired_changed, "imagePullAttempted": pull_attempted,
                        "writes": pull_attempted or desired_changed,
                        "priorImage": prior["scope"]["currentImage"] if prior else None,
                        "proposedImage": release["image"], "canApply": False,
                        "nextAction": ("Reconcile target and desired/running image; never automatically retry or roll back"
                                       if not desired_changed else
                                       "To recover, refresh evidence and separately preview the previous verified image")}


def host_request(request, progress=lambda *_: None):
    require(keys(request, "action binding scope release expected") and request["action"] in {"observe", "preview", "apply"},
            "Unsupported fixed host request")
    scope = request["scope"]
    require(keys(scope, "ownerRepo appSlug environment target adapter") and match(REPO, scope["ownerRepo"])
            and match(SLUG, scope["appSlug"]) and match(SLUG, scope["target"])
            and scope["environment"] in {"local", "staging", "production"}
            and scope["adapter"] in {"compose-local-v1", "compose-ssh-v1"}, "Invalid exact host scope")
    host = ComposeHost(request["binding"], scope)
    if request["action"] == "observe":
        observed, _, _ = host.observe(require_healthy=False, require_aligned=False)
        return {"schemaVersion": 1, "status": "OBSERVED", "scope": observed,
                "runtimeDigest": digest(observed), "writes": False}
    if request["action"] == "preview":
        return host.preview(request["release"])[0]
    require(match(SHA, request["expected"]), "Exact confirmed target preview required")
    return host.apply(request["release"], request["expected"], progress)


def main():
    def emit(stage, state):
        try:
            print(json.dumps({"schemaVersion": 1, "event": "stage", "stage": stage, "state": state}), flush=True)
        except BrokenPipeError:
            pass
    try:
        request = decode(sys.stdin.buffer.read(MAX_RESPONSE + 1))
        result = host_request(request, emit)
    except (HostRefused, ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        # HostRefused messages are fixed strings in this module; other errors may carry target data.
        result = {"schemaVersion": 1, "status": "FAILED", "kind": "deploy", "failedStep": "observe",
                  "canApply": False, "nextAction": str(exc) if isinstance(exc, HostRefused)
                  else "Verify exact target binding, evidence, and native dependencies"}
    print(json.dumps({"schemaVersion": 1, "event": "result", "report": result}), flush=True)
    return 2 if result["status"] == "FAILED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
