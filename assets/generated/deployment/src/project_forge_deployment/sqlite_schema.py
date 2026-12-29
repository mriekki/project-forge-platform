"""Canonical rollout schema identity and private offline observation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from typing import TypedDict

from .errors import DeploymentKitError


class SchemaFingerprint(TypedDict):
    version: int
    sha256: str


class _SchemaRefusal(RuntimeError):
    pass


def rollout_schema_fingerprint(connection: sqlite3.Connection) -> SchemaFingerprint:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
        "WHERE substr(name, 1, 7) <> 'sqlite_' ORDER BY type, name LIMIT 4097"
    )
    inventory = hashlib.sha256(b"[")
    count = size = 0
    for row in rows:
        encoded = json.dumps(row, separators=(",", ":"), ensure_ascii=True,
                             allow_nan=False).encode("ascii")
        size += len(encoded)
        if count >= 4096 or size > 1048576:
            raise _SchemaRefusal("SQLite schema is outside supported bounds.")
        if count:
            inventory.update(b",")
        inventory.update(encoded)
        count += 1
    if not 0 <= version <= 2147483647 or not count:
        raise _SchemaRefusal("SQLite schema or version is invalid.")
    inventory.update(b"]\n")
    return {"version": version, "sha256": inventory.hexdigest()}


_MAX_BACKUP_BYTES = 1 << 30
_INSPECTION_SECONDS = 10
_UNSAFE = "SQLite backup copy must be a private, regular, single-link file in a caller-controlled directory."
_SIDECARS = "SQLite backup copy must not have WAL, journal, or SHM sidecars."
_CHANGED = "SQLite backup copy changed during inspection."
_INVALID = "SQLite backup copy is unreadable, invalid, incomplete, or outside supported bounds."


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _check_directory(path: Path, uid: int) -> os.stat_result:
    for ancestor in reversed(path.parents):
        info = ancestor.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid)
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise DeploymentKitError(_UNSAFE)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise DeploymentKitError(_UNSAFE)
    return info


def _check_sidecars(directory_fd: int, name: str) -> None:
    for suffix in ("-wal", "-journal", "-shm"):
        try:
            os.stat(name + suffix, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise DeploymentKitError(_SIDECARS)


def _check_header(header: bytes, size: int) -> None:
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    pages = int.from_bytes(header[28:32], "big")
    # A complete copy must agree with SQLite's valid in-header page count.
    if (len(header) != 100 or not header.startswith(b"SQLite format 3\0")
            or not 512 <= page_size <= 65536 or page_size & (page_size - 1)
            or not pages or pages * page_size != size or header[24:28] != header[92:96]):
        raise DeploymentKitError(_INVALID)


def _inspect_database(path: Path) -> SchemaFingerprint:
    deadline = time.monotonic() + _INSPECTION_SECONDS
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        if connection.execute("PRAGMA main.integrity_check(1)").fetchall() != [("ok",)]:
            raise DeploymentKitError(_INVALID)
        result = rollout_schema_fingerprint(connection)
        if time.monotonic() >= deadline:
            raise DeploymentKitError(_INVALID)
        return result


def fingerprint_backup_copy(backup_copy: str) -> SchemaFingerprint:
    if os.name != "posix":
        raise DeploymentKitError("SQLite backup copy inspection requires POSIX file permissions.")
    uid = os.geteuid()
    try:
        path = Path(backup_copy).absolute()
        if not backup_copy or path.anchor != "/" or ".." in path.parts:
            raise DeploymentKitError(_UNSAFE)
        directory = _check_directory(path.parent, uid)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _identity(os.fstat(directory_fd)) != _identity(directory):
                raise DeploymentKitError(_CHANGED)
            _check_sidecars(directory_fd, path.name)
            info = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != uid or info.st_mode & 0o077):
                raise DeploymentKitError(_UNSAFE)
            if not 100 <= info.st_size <= _MAX_BACKUP_BYTES:
                raise DeploymentKitError(_INVALID)
            file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            try:
                if _identity(os.fstat(file_fd)) != _identity(info):
                    raise DeploymentKitError(_CHANGED)
                _check_header(os.read(file_fd, 100), info.st_size)
                result = _inspect_database(path)
                _check_sidecars(directory_fd, path.name)
                if (_identity(os.fstat(file_fd)) != _identity(info)
                        or _identity(os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)) != _identity(info)
                        or _identity(_check_directory(path.parent, uid)) != _identity(directory)):
                    raise DeploymentKitError(_CHANGED)
                return result
            finally:
                os.close(file_fd)
        finally:
            os.close(directory_fd)
    except (OSError, ValueError, _SchemaRefusal, sqlite3.Error) as error:
        raise DeploymentKitError(_INVALID) from error
