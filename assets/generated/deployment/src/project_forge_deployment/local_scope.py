"""Cooperating workstation writers share a lock regardless of config root."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from .errors import DeploymentKitError
from .profiles import config_root


def scope_key(app: str, environment: str) -> str:
    if any(not isinstance(value, str) or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value)
           for value in (app, environment)):
        raise DeploymentKitError("Invalid workstation scope.")
    return hashlib.sha256(f"{app}/{environment}".encode()).hexdigest()


@contextmanager
def writer_lock(app: str, environment: str):
    key = scope_key(app, environment)
    if sys.platform != "linux":
        yield
        return
    import fcntl
    try:
        fd = os.open(f"/run/lock/project-forge-local-{key}.lock",
                     os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        try:
            facts = os.fstat(fd)
            if not stat.S_ISREG(facts.st_mode) or facts.st_nlink != 1 or facts.st_mode & 0o022:
                raise DeploymentKitError("Unsafe workstation lifecycle lock.")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
    except OSError as error:
        raise DeploymentKitError("Cannot acquire workstation scope lock; another writer or an unsafe lock exists.") from error
    try:
        yield
    finally:
        os.close(fd)


def private_directory(path: Path, *, create: bool = False) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise DeploymentKitError("Workstation custody directory is redirected.")
    try:
        if create:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        facts = path.lstat()
    except FileNotFoundError:
        if not create:
            return
        raise
    if (not stat.S_ISDIR(facts.st_mode) or facts.st_uid != os.getuid()
            or facts.st_mode & 0o022):
        raise DeploymentKitError("Workstation custody directory has unsafe ownership or permissions.")


def reservation_path(app: str, environment: str) -> Path:
    root = config_root()
    raw = Path(os.environ["PROJECT_FORGE_HOME"]).expanduser() if os.environ.get(
        "PROJECT_FORGE_HOME") else Path.home().resolve() / ".project-forge"
    if raw != root:
        raise DeploymentKitError("Workstation volume custody cannot use a redirected configuration root.")
    for path in (root, root / "local-apps", root / "local-apps" / app,
                 root / "local-apps" / app / environment):
        private_directory(path)
    return root / "local-apps" / app / environment / "sqlite-volume.json"


def marker_path(app: str, environment: str) -> Path:
    return Path.home().resolve() / ".project-forge" / "volume-scopes" / f"{scope_key(app, environment)}.json"


def read_private(path: Path) -> dict | None:
    private_directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, encoding="utf-8") as source:
            facts = os.fstat(source.fileno())
            if (not stat.S_ISREG(facts.st_mode) or facts.st_uid != os.getuid()
                    or facts.st_nlink != 1 or facts.st_mode & 0o077):
                raise DeploymentKitError("Unsafe workstation custody metadata; reconcile explicitly.")
            value = json.load(source)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise DeploymentKitError("Cannot read workstation custody metadata; reconcile explicitly.") from error
    if not isinstance(value, dict):
        raise DeploymentKitError("Invalid workstation custody metadata; reconcile explicitly.")
    return value


def write_private(path: Path, value: dict) -> None:
    private_directory(path.parent, create=True)
    read_private(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as target:
            temporary = Path(target.name)
            json.dump(value, target, sort_keys=True)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        raise DeploymentKitError("Cannot persist workstation custody metadata; reconcile explicitly.") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refuse_volume_reservation(app: str, environment: str) -> None:
    if sys.platform != "linux":
        return
    marker = read_private(marker_path(app, environment))
    if ((marker is not None and marker != {"mode": "legacy"})
            or os.path.lexists(config_root() / "local-apps" / app / environment / "sqlite-volume.json")):
        raise DeploymentKitError("Scope is reserved for named-volume SQLite; use its explicit lifecycle.")


def record_legacy_scope(app: str, environment: str) -> None:
    if sys.platform != "linux":
        return
    refuse_volume_reservation(app, environment)
    path = marker_path(app, environment)
    if read_private(path) is None:
        write_private(path, {"mode": "legacy"})
