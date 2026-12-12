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
            self._assert_current()
            yield self
            self._assert_current()
        finally:
            self._locked = False
            self._shared = False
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
                "schemaVersion": 2,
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
            "schemaVersion": 2,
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
            "schemaVersion": 2,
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

    def begin(self, action: str) -> dict[str, object]:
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
        # The intent and current committed state share one atomic durable record.
        # No host effect may start until this write and its parent fsync return.
        state["pending"] = pending
        self._write_state(state)
        return pending

    @staticmethod
    def _validate_effects(effects: object) -> None:
        # Only bounded, non-secret identities of host-created effects. This
        # is part of the single outstanding intent, not a recovery history.
        _require(isinstance(effects, dict) and len(effects) <= 24,
                 "Remote Auth effect identity record is malformed.")
        for key, value in effects.items():
            _require(isinstance(key, str) and isinstance(value, str) and (
                (re.fullmatch(r"(?:app|caddy|job(?:Chown|Init|Arm|Enroll|Rotate))(?:ContainerId|ConfigSha256)", key)
                 is not None and HEX_RE.fullmatch(value) is not None)
                or (key in ("networkId", "proxyConfigSha256") and HEX_RE.fullmatch(value) is not None)
                or (re.fullmatch(r"job(?:Chown|Init|Arm|Enroll|Rotate)Closed", key) is not None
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
        prior = pending.get("effects", {})
        self._validate_effects(effects)
        _require(not set(prior).intersection(effects),
                 "Remote Auth effect identity cannot be overwritten.")
        merged = {**prior, **effects}
        self._validate_effects(merged)
        for prefix in ("app", "caddy", "jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate"):
            _require((prefix + "ContainerId" in merged) == (prefix + "ConfigSha256" in merged)
                     and (prefix + "Closed" not in merged or prefix + "ContainerId" in merged),
                     "Remote Auth effect identity or closure is incomplete.")
        pending["effects"] = merged
        self._write_state(state)

    def complete(
        self, operation_id: str, *, identity: dict[str, str], evidence: dict[str, str],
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
        effects = pending.get("effects", {})
        for prefix in ("jobChown", "jobInit", "jobArm", "jobEnroll", "jobRotate"):
            _require(prefix + "ContainerId" not in effects or effects.get(prefix + "Closed") == "yes",
                     "Protected one-shot closure has not been verified.")
        _require(identity == self._expected_identity(), "Remote Auth target, daemon or spec identity drifted.")
        roots = self._validate_evidence(evidence)
        if pending["action"] == "prepare":
            _require(state["resourceIdentity"] is None, "Remote Auth resources were already bound.")
            state["resourceIdentity"] = roots
        else:
            _require(state["resourceIdentity"] == roots, "Remote Auth protected root identity drifted.")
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
            set(record) - {"effects", "evidence"} ==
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

    def inspect(self) -> dict[str, object]:
        self._assert_current()
        self._verify_reservation()
        state = self._read_state()
        _require(
            set(state) == {"schemaVersion", "scope", "scopeSha256", "release", "storeId",
                           "phase", "sequence", "pending", "resourceIdentity", "lastResult"}
            and state["schemaVersion"] == 2
            and state["scope"] == self.scope and state["scopeSha256"] == _scope_hash(self.scope)
            and state["release"] == self.release and state["storeId"] == self.store_id
            and type(state["sequence"]) is int and state["sequence"] >= 0
            and isinstance(state["phase"], str)
            and state["phase"] in {"reserved", *PHASE_TRANSITIONS.values()},
            "Remote Auth owner state is malformed or belongs to another scope or release.",
        )
        hold_reasons: list[str] = []
        for name in os.listdir(self._directory_fd):
            if name in {"lifecycle.lock", "state.json"}:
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
            _require("evidence" in last and last["toPhase"] == state["phase"]
                     and self._validate_evidence(last["evidence"]) == state["resourceIdentity"],
                     "Remote Auth committed result is inconsistent.")
        pending = state["pending"]
        if pending is not None:
            self._validate_transition(pending, sequence=sequence + 1)
            _require("evidence" not in pending and pending["fromPhase"] == state["phase"],
                     "Remote Auth pending phase is inconsistent.")
            hold_reasons.insert(0, "pending-operation")
        return {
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
