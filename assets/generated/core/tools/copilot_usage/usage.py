"""Opt-in local Copilot usage reporting; no AI calls or network transport."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from billing import parse_personal_ai_usage_csv
from native import (MAX_COMPARISON_BYTES, MAX_DIAGNOSTIC_BYTES, compare_chat_usage,
                    read_native_files, repository_identity)
from reporting import MAX_BYTES, SOURCE, UsageError, _day, _label, decode_snapshot, encode_snapshot, household_report, diagnostic_insights
from session_store import (
    SessionStoreError, analyze_session_store, format_usage_report, load_registry,
)
from store import UsageStore, _private


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_directory() -> Path:
    return Path.home() / ".project-forge" / "copilot-usage"


@contextmanager
def source_directory(args: argparse.Namespace):
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise UsageError("Automatic private export preparation requires a supported POSIX host")
    if args.prepare:
        key = args.host_key
        if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise UsageError("Expected a verified local editor-host key")
        home = Path.home()
        target = home / ".project-forge" / "copilot-agent-host" / key / "usage.jsonl"
        create_from = len(home.parts)
    else:
        if args.host_key:
            raise UsageError("Host key applies only to private export preparation")
        target = Path(args.trace)
        create_from = None
    if not target.is_absolute() or ".." in target.parts or len(target.parts) < 3 or target.anchor != "/":
        raise UsageError("Select an absolute local export path")
    uid = os.getuid()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def no_git(fd):
        try:
            os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise UsageError("Native export must be outside Git repositories")

    def checked_directory(fd, *, private=False):
        info = os.fstat(fd)
        # System-owned sticky ancestors (e.g. /tmp) are permitted; the
        # immediate source directory must always be owner-private.
        safe_sticky = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in {0, uid} or (info.st_mode & 0o022 and not safe_sticky):
            raise UsageError("Unsafe native export directory ancestry")
        if private and (info.st_uid != uid or info.st_mode & 0o077):
            raise UsageError("Native export directory must be private to the current user")
        no_git(fd)

    fd = os.open("/", flags)
    try:
        checked_directory(fd)
        for index, part in enumerate(target.parts[1:-1], 1):
            if args.prepare and index >= create_from:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            checked_directory(fd, private=index == len(target.parts) - 2)
        if args.prepare:
            try:
                raw = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                              os.O_NOFOLLOW, 0o600, dir_fd=fd)
            except FileExistsError:
                pass
            else:
                os.close(raw)
        yield fd, target
    finally:
        os.close(fd)


def private_source_stat(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_nlink != 1 or not info.st_mode & stat.S_IRUSR):
        raise UsageError("Native export must be an owner-private regular file without links")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def setup_source(args: argparse.Namespace) -> dict:
    """Inspect one consented POSIX path; only explicit --prepare can write."""
    with source_directory(args) as (fd, target):
        try:
            info = os.stat(target.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return {"state": "waiting-for-file", "path": str(target), "identity": None}
        private_source_stat(info)
        identity = hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()
        return {"state": "present" if info.st_size else "empty", "path": str(target),
                "identity": identity}


def compare_native(args: argparse.Namespace) -> dict:
    if not args.consent_nonselected:
        raise UsageError("Explicit consent is required for nonselected records in the selected files")
    selected = repository_identity(args.repository)
    if selected is None:
        raise UsageError("Select a valid Project repository identity")
    if not 1 <= len(args.trace) <= 32:
        raise UsageError("Select between 1 and 32 dedicated retained files")
    required_flags = ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_NOATIME")
    if (sys.platform != "linux" or not all(hasattr(os, flag) for flag in required_flags)
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks):
        raise UsageError("Private native comparison requires a supported Linux filesystem")
    mounts = {}
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            left, sep, right = line.partition(" - ")
            if sep:
                mounts[left.split()[0]] = right.split()[0]

    def verify_mount(fd):
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("mnt_id:") and mounts.get(line.split()[1]) in {"ext4", "xfs", "btrfs", "tmpfs"}:
                    return
        raise UsageError("Cannot verify private native filesystem semantics")

    sources = [argparse.Namespace(trace=path, prepare=False, host_key=None) for path in args.trace]
    with ExitStack() as stack:
        opened = []
        identities = set()
        for source in sources:
            directory, target = stack.enter_context(source_directory(source))
            verify_mount(directory)
            before = private_source_stat(os.stat(target.name, dir_fd=directory, follow_symlinks=False))
            fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME, dir_fd=directory)
            stack.callback(os.close, fd)
            verify_mount(fd)
            if private_source_stat(os.fstat(fd)) != before or before[:2] in identities:
                raise UsageError("Selected native files changed or are not distinct")
            identities.add(before[:2])
            stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
            opened.append((source, fd, before, stream))
        if sum(entry[2][2] for entry in opened) > MAX_COMPARISON_BYTES:
            raise UsageError("Comparison export exceeds 1 GiB")
        result = compare_chat_usage((entry[3] for entry in opened), selected)
        for source, fd, before, _ in opened:
            with source_directory(source) as (directory, target):
                verify_mount(directory)
                current = os.stat(target.name, dir_fd=directory, follow_symlinks=False)
                if private_source_stat(current) != before or private_source_stat(os.fstat(fd)) != before:
                    raise UsageError("Selected native files changed during comparison")
        return result


def period(args: argparse.Namespace) -> tuple[str, str]:
    today = datetime.now(timezone.utc).date()
    if args.start or args.end:
        if not args.start or not args.end or _day(args.start) >= _day(args.end):
            raise UsageError("Specify a valid UTC start and exclusive end")
        return args.start, args.end
    if args.period == "day":
        start = today
    elif args.period == "week":
        start = today - timedelta(days=today.weekday())
    else:
        start = today.replace(day=1)
    return start.isoformat(), (today + timedelta(days=1)).isoformat()


def selected_bytes(path: str) -> bytes:
    source = Path(path).expanduser().resolve()
    if any((parent / ".git").exists() for parent in source.parents):
        raise UsageError("Selected input must be outside repositories")
    _private(source, directory=False)
    with source.open("rb") as stream:
        payload = stream.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise UsageError("Selected report exceeds the supported size")
    return payload


def config(store: UsageStore) -> dict:
    raw = store._metadata("configuration")
    if not raw:
        raise UsageError("Configure local usage reporting first")
    return json.loads(raw)


def save(store: UsageStore, key: str, value: object) -> None:
    with store.db:
        store._put_metadata(key, json.dumps(value, sort_keys=True))


def selected_projects(cfg: dict, args: argparse.Namespace) -> set[str]:
    available = set(cfg["projects"].values())
    selected = set(getattr(args, "project", None) or available)
    if not selected or not selected.issubset(available):
        raise UsageError("Select configured Project aliases")
    return selected


def project_selections(selections: list[str]) -> dict[str, str]:
    projects = {}
    for selection in selections:
        alias, separator, repository = selection.partition("=")
        canonical = repository_identity(repository)
        if not separator or canonical is None or canonical in projects:
            raise UsageError("Expected distinct alias=owner/repository selections")
        projects[canonical] = _label(alias)
    if len(set(projects.values())) != len(projects):
        raise UsageError("Select distinct Project aliases")
    return projects


def configure(store: UsageStore, args: argparse.Namespace) -> dict:
    projects = project_selections(args.project)
    paths = [str(Path(path).expanduser().resolve()) for path in args.trace]
    for path in paths:
        target = Path(path)
        if any((parent / ".git").exists() for parent in target.parents):
            raise UsageError("Trace file must be outside repositories")
        _private(target, directory=False)
    # Existing observations retain their approved aliases; never silently
    # reinterpret a prior repository or alias as a different Project.
    developer = _label(args.developer)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        existing = store._metadata("configuration")
        history = {}
        if existing:
            previous = json.loads(existing)
            history = previous.get("identity_history", previous["projects"])
            if previous["developer"] != developer or any(
                (old in projects and projects[old] != alias)
                or (alias in projects.values() and projects.get(old) != alias)
                for old, alias in history.items()
            ):
                raise UsageError("Existing developer or Project identity cannot be reassigned")
        store._put_metadata("configuration", json.dumps({
            "developer": developer, "projects": projects,
            "identity_history": {**history, **projects},
            "paths": paths, "enabled": True,
        }, sort_keys=True))
    return {"reporting_enabled": True, "native_collection": "not-controlled-by-reporter",
            "projects": sorted(projects.values())}


def private_directory(directory: Path, *, create: bool = False) -> Path:
    root = directory.expanduser().resolve()
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise UsageError("Usage storage must be outside Git repositories")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(root, directory=True)
    return root


@contextmanager
def local_operation(directory: Path, *, create: bool = False):
    """One writer/refresh across worktrees and editor processes; no daemon.

    The OS releases the lock on process exit. Keep the private lock file in
    place (unlinking a held lock would allow another process to bypass it).
    """
    root = private_directory(directory, create=create)
    lock = root / "operations.lock"
    if lock.is_symlink():
        raise UsageError("Invalid local usage lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        _private(lock, directory=False)
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UsageError("Another local usage operation is active; retry when it finishes") from None
        yield
    finally:
        os.close(fd)


def repository_arg(value: str) -> str:
    repo = repository_identity(value)
    if repo is None:
        raise UsageError("Expected an exact GitHub repository identity")
    return repo


def decision_key(repo: str, *, later: bool = False) -> str:
    # Retain the existing skip hash; older stores remain readable.
    prefix = "usage-later:" if later else "usage-choice:"
    return hashlib.sha256((prefix + repo).encode()).hexdigest()


def decisions(directory: Path) -> set[str]:
    marker = directory / "onboarding.json"
    if marker.is_symlink():
        raise UsageError("Invalid local usage choice file")
    if not marker.exists():
        return set()
    _private(marker, directory=False)
    with marker.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise UsageError("Local usage choice file too large")
    try:
        values = json.loads(data)
    except ValueError:
        raise UsageError("Invalid local usage choice file") from None
    if not isinstance(values, list) or not all(
        isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
        for v in values
    ):
        raise UsageError("Invalid local usage choice file")
    return set(values)


def remember_choice(directory: Path, repo: str, *, later: bool = False) -> None:
    root = private_directory(directory)
    values = decisions(root) - {decision_key(repo), decision_key(repo, later=True)}
    values.add(decision_key(repo, later=later))
    fd, tmp = tempfile.mkstemp(prefix=".onboarding-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(sorted(values), stream)
        os.replace(tmp, root / "onboarding.json")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def configuration_identity(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def reuse_selection(cfg: dict, repo: str) -> dict:
    """Transient setup-only selection; caller holds the existing operation lock."""
    paths = cfg["paths"]
    if not isinstance(paths, list) or not paths or len(set(paths)) != len(paths):
        raise UsageError("Saved export selection is ambiguous; inspect native guidance")
    sources = []
    for path in paths:
        if not isinstance(path, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
            raise UsageError("Saved export selection is unsupported; inspect native guidance")
        source = setup_source(argparse.Namespace(prepare=False, host_key=None, trace=path))
        if source["state"] == "waiting-for-file" or source["path"] != path:
            raise UsageError("Saved private export unavailable; inspect native guidance")
        sources.append({"path": path, "identity": source["identity"]})
    fingerprint = configuration_identity(cfg)
    identity = hashlib.sha256(json.dumps(
        [repo, fingerprint, sources], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"configuration_identity": fingerprint, "sources": sources, "setup_identity": identity}


def require_reuse_selection(cfg: dict, repo: str, expected: str) -> dict:
    selection = reuse_selection(cfg, repo)
    if selection["setup_identity"] != expected:
        raise UsageError("Saved usage configuration or private export changed; review and repeat explicit local CLI setup")
    return selection


def project_status(directory: Path, repo: str, cfg: dict | None) -> dict:
    alias = cfg["projects"].get(repo) if cfg else None
    enabled = bool(cfg and cfg["enabled"])
    choices = decisions(directory)
    skipped = decision_key(repo) in choices
    deferred = decision_key(repo, later=True) in choices
    if alias and enabled:
        state = "registered"
    elif alias and not enabled:
        state = "disabled"
    elif skipped:
        state = "declined"
    elif cfg and not enabled:
        state = "disabled"
    elif deferred:
        state = "deferred"
    elif cfg:
        state = "not-registered"
    else:
        state = "not-configured"
    return {"project_state": state, "project_alias": alias, "host_configured": bool(cfg),
            "reporting_enabled": enabled, "native_collection": "not-inspected",
            "configuration_identity": configuration_identity(cfg) if cfg else None}


def refresh_store(store: UsageStore, cfg: dict, *, setup_check=None) -> dict:
    if not cfg["enabled"]:
        raise UsageError("Refresh disabled; configure explicitly to resume")
    events, coverage, excluded = read_native_files(
        [Path(path) for path in cfg["paths"]], cfg["projects"]
    )
    if setup_check is not None:
        setup_check()
    counts = store.record(events, projects=set(cfg["projects"].values()), excluded_groups=excluded)
    store.retain(datetime.now(timezone.utc).date())
    with store.db:
        store._put_metadata("last_refresh", now())
        store._put_metadata("coverage", json.dumps(coverage))
    return {"observations": counts, "coverage": coverage, "native_collection": "not-inspected"}


def register_project(store: UsageStore, cfg: dict, args: argparse.Namespace) -> dict:
    repo = repository_arg(args.repository)
    alias = _label(args.alias)
    if not cfg["enabled"] and not args.resume:
        raise UsageError("Reporting disabled; explicit resume required")
    projects = dict(cfg["projects"])
    if repo in projects and projects[repo] != alias:
        raise UsageError("Existing Project alias cannot be reassigned")
    projects[repo] = alias
    if len(set(projects.values())) != len(projects):
        raise UsageError("Project aliases must be distinct")
    expected = getattr(args, "setup_identity", None)
    selection = require_reuse_selection(cfg, repo, expected) if expected is not None else None
    events, coverage, _ = read_native_files([Path(p) for p in cfg["paths"]], projects)
    if selection is not None:
        require_reuse_selection(config(store), repo, expected)
    # Use the original configuration API and identity-history checks.
    configure(store, argparse.Namespace(developer=cfg["developer"],
              project=[a + "=" + r for r, a in projects.items()], trace=cfg["paths"]))
    result = {"project_state": "registered", "project_alias": alias,
              "reporting_enabled": True, "native_collection": "not-inspected",
              "coverage": coverage, "project_observations": sum(e["project"] == alias for e in events)}
    if selection is not None:
        # Bind the optional immediate weekly report to the just-registered
        # configuration and the SAME reviewed file identities, not a fresh
        # selection that could silently bless a changed file after registration.
        current = config(store)
        fingerprint = configuration_identity(current)
        result["setup_identity"] = hashlib.sha256(json.dumps(
            [repo, fingerprint, selection["sources"]], sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
    return result


def report_project(store: UsageStore, cfg: dict, args: argparse.Namespace) -> dict:
    repo = repository_arg(args.repository)
    status = project_status(Path(args.directory).expanduser().resolve(), repo, cfg)
    if status["project_state"] != "registered":
        return {**status, "refresh_state": "not-run"}
    refresh_state = "success"
    diagnostic = None
    expected = getattr(args, "setup_identity", None)
    def setup_check():
        require_reuse_selection(config(store), repo, expected)

    # This is only the optional setup-triggered report. Ordinary CLI/runtime
    # refresh behavior is unchanged. Check before reading and before recording.
    if expected is not None:
        setup_check()
    try:
        refresh_store(store, cfg, setup_check=setup_check if expected is not None else None)
    except UsageError as error:
        refresh_state, diagnostic = "failed", str(error)
    except (OSError, sqlite3.Error, ValueError):
        refresh_state, diagnostic = "failed", "Local input or storage unavailable"
    start, end = period(args)
    report = store.report(start, end, projects={status["project_alias"]})
    report.update(last_refresh=store._metadata("last_refresh"),
                  capture_coverage=json.loads(store._metadata("coverage") or "null"))
    return {**status, "refresh_state": refresh_state, "stale": refresh_state != "success",
            "diagnostic": diagnostic, "report": report}


def usage_insights(store: UsageStore, cfg: dict, args: argparse.Namespace) -> dict:
    """Explicit non-storing diagnostics with the existing local operation lock."""
    repo = repository_arg(args.repository)
    status = project_status(Path(args.directory).expanduser().resolve(), repo, cfg)
    if status["project_state"] != "registered":
        raise UsageError("Usage disabled or unregistered; configure and register this Project with the local usage CLI")
    selection = require_reuse_selection(cfg, repo, args.setup_identity)
    paths = [Path(s["path"]) for s in selection["sources"]]
    def source_state():
        # Only stat the already checked saved paths. Do not persist identities.
        states = [(p.stat().st_size, p.stat().st_mtime_ns) for p in paths]
        if sum(x[0] for x in states) > MAX_DIAGNOSTIC_BYTES:
            raise UsageError("Diagnostic export exceeds 1 GiB; use ordinary report")
        return states
    before = source_state()
    fingerprint = hashlib.sha256(json.dumps([selection["setup_identity"], before]).encode()).hexdigest()
    if args.session is not None and (len(args.session) != 64 or any(c not in "0123456789abcdef" for c in args.session)):
        raise UsageError("Select an observed local session")
    if args.command == "watch-scan" and not args.session:
        raise UsageError("Watch requires an explicitly selected observed session")
    if args.through is not None:
        try:
            stamp = datetime.fromisoformat(args.through)
            if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0) or stamp.isoformat(timespec="microseconds") != args.through:
                raise ValueError
        except ValueError:
            raise UsageError("Expected observed UTC completion boundary") from None
    if args.command == "watch-scan" and args.previous == fingerprint:
        require_reuse_selection(config(store), repo, args.setup_identity)
        if source_state() != before:
            raise UsageError("Native source changed during check; reopen Usage Watch")
        return {"state":"unchanged","fingerprint":fingerprint,"stored":False,"checked_at":now()}
    projection = {}
    _, coverage, _ = read_native_files(paths, cfg["projects"], diagnostics=projection)
    require_reuse_selection(config(store), repo, args.setup_identity)
    after = source_state()
    # A concurrent append is normal, but cannot certify a complete stable
    # snapshot; caller retries explicitly without advancing the watermark.
    if after != before:
        return {"state":"changing","stored":False,"checked_at":now()}
    start, end = period(args)
    projects = set(cfg["projects"].values()) if args.mine and args.command == "insights" else {status["project_alias"]}
    if args.session_project is not None:
        if args.command != "insights" or args.session is None or args.session_project not in projects:
            raise UsageError("Select an approved Project session")
        projects = {args.session_project}
    elif args.session is not None and len(projects) != 1:
        raise UsageError("Select the exact Project for this observed session")
    report = diagnostic_insights(projection, projects, start, end, session=args.session, through=args.through)
    result = {"state":"observed","stored":False,"fingerprint":fingerprint,"checked_at":now(),
              "start":start,"end":end,"coverage":coverage,"source_sizes":[x[0] for x in before],
              "diagnostics":report}
    if args.command == "insights" and args.session is None:
        retained = store.report(start, end, projects=projects)
        result["retained"] = {**retained, "rows":retained["rows"][-200:],
                              "rows_omitted":max(0,len(retained["rows"])-200),
                              "last_refresh":store._metadata("last_refresh")}
    return result


def snapshot(store: UsageStore, cfg: dict, args: argparse.Namespace) -> bytes:
    start, end = period(args)
    projects = selected_projects(cfg, args)
    report = store.report(start, end, projects=projects)
    as_of = store._metadata("last_refresh")
    if not as_of:
        raise UsageError("Refresh before previewing or exporting observed usage")
    return encode_snapshot({"schema_version": 1, "source": SOURCE,
                            "developer": cfg["developer"], "start": start, "end": end,
                            "as_of": as_of, "projects": sorted(projects), "rows": report["rows"]})


def export_file(path: str, payload: bytes) -> None:
    destination = Path(path).expanduser().absolute()
    parent = destination.parent.resolve()
    if any((item / ".git").exists() for item in (parent, *parent.parents)):
        raise UsageError("Export outside repositories to avoid accidental Git sharing")
    _private(parent, directory=True)
    with os.fdopen(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(payload)


def run(args: argparse.Namespace) -> dict:
    if args.command == "compare-native":
        return compare_native(args)
    directory = Path(args.directory).expanduser().resolve()
    if args.command == "setup-source":
        return setup_source(args)
    if args.command in {"skip-project", "defer-project"}:
        repo = repository_arg(args.repository)
        later = args.command == "defer-project"
        with local_operation(directory, create=True):
            remember_choice(directory, repo, later=later)
        return {"project_state": "deferred" if later else "declined",
                "native_collection": "not-inspected"}
    if args.command in {"project-status", "report-project"} and not (directory / "usage.sqlite3").exists():
        repo = repository_arg(args.repository)
        if directory.exists():
            private_directory(directory)
        return {**project_status(directory, repo, None), "refresh_state": "not-run"}
    if args.command in {"configure", "register-project", "refresh", "disable", "report-project", "setup-reuse", "insights", "watch-scan"}:
        with local_operation(directory, create=args.command == "configure"):
            return _run(args)
    return _run(args)


def _run(args: argparse.Namespace) -> dict:
    if args.command == "probe":
        events, coverage, _ = read_native_files(
            [Path(path) for path in args.trace], project_selections(args.project)
        )
        return {"coverage": coverage, "normalized_observations": len(events),
                "stored": False, "native_collection": "not-inspected"}
    directory = Path(args.directory).expanduser()
    if args.command == "status" and not (directory / "usage.sqlite3").exists():
        return {"reporting_enabled": False, "native_collection": "not-inspected",
                "coverage": "not-configured"}
    with UsageStore(directory, create=args.command in {"configure", "household-import", "billing-import"},
                    read_only=args.command in {"status", "project-status", "setup-reuse", "insights", "watch-scan"}) as store:
        if args.command == "configure":
            if args.initial_only and store._metadata("configuration"):
                raise UsageError("Local reporting already configured; use register-project")
            return configure(store, args)
        if args.command in {"project-status", "report-project"} and not store._metadata("configuration"):
            return {**project_status(directory, repository_arg(args.repository), None),
                    "refresh_state": "not-run"}
        if args.command == "status" and not store._metadata("configuration"):
            return {"reporting_enabled": False, "native_collection": "not-inspected",
                    "coverage": "not-configured"}
        if args.command == "household-import":
            store.accept_snapshot(selected_bytes(args.file), replace=args.replace)
            return {"imported": True}
        if args.command == "household-withdraw":
            return {"withdrawn": store.withdraw_snapshot(decode_snapshot(selected_bytes(args.file)))}
        if args.command == "household":
            start, end = period(args)
            return household_report(store.snapshots(), args.expected, start=start, end=end)
        if args.command == "billing":
            return {"scope": "personal-account-only-not-Project-billing",
                    "reports": json.loads(store._metadata("billing") or "[]")}
        if args.command == "billing-import":
            value = parse_personal_ai_usage_csv(selected_bytes(args.file), start=args.start, end=args.end)
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                existing = json.loads(store._metadata("billing") or "[]")
                matching = [row for row in existing if row["start"] == value["start"] and row["end"] == value["end"]]
                if matching and matching[0] != value and not args.replace:
                    raise UsageError("Conflicting billing snapshot; explicit replacement required")
                remaining = [row for row in existing if row not in matching]
                if any(row["start"] < value["end"] and value["start"] < row["end"] for row in remaining):
                    raise UsageError("Overlapping account reporting period")
                store._put_metadata("billing", json.dumps(sorted([*remaining, value], key=lambda row: row["start"])))
            return {"imported": True, "scope": value["scope"], "excluded_rows": value["excluded_rows"]}
        cfg = config(store)
        if args.command == "setup-reuse":
            return reuse_selection(cfg, repository_arg(args.repository))
        if args.command in {"insights", "watch-scan"}:
            return usage_insights(store, cfg, args)
        if args.command == "project-status":
            return project_status(directory.resolve(), repository_arg(args.repository), cfg)
        if args.command == "register-project":
            return register_project(store, cfg, args)
        if args.command == "report-project":
            return report_project(store, cfg, args)
        if args.command == "status":
            return {"reporting_enabled": cfg["enabled"], "native_collection": "not-inspected",
                    "projects": sorted(cfg["projects"].values()),
                    "last_refresh": store._metadata("last_refresh"),
                    "coverage": json.loads(store._metadata("coverage") or "null")}
        if args.command == "disable":
            cfg["enabled"] = False
            save(store, "configuration", cfg)
            return {"reporting_enabled": False, "native_collection": "disable separately in VS Code"}
        if args.command == "refresh":
            return refresh_store(store, cfg)
        if args.command == "report":
            start, end = period(args)
            projects = selected_projects(cfg, args)
            if args.detail and args.format != "json":
                raise UsageError("Detailed session breakdown requires JSON format")
            result = store.report(start, end, projects=projects, detail=args.detail)
            result.update(developer=cfg["developer"], last_refresh=store._metadata("last_refresh"),
                          capture_coverage=json.loads(store._metadata("coverage") or "null"))
            return result
        if args.command == "preview":
            return decode_snapshot(snapshot(store, cfg, args))
        if args.command == "export":
            payload = snapshot(store, cfg, args)
            export_file(args.output, payload)
            return {"exported": True, "summary": decode_snapshot(payload)}
    raise UsageError("Unsupported reporting command")


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    class PrivateParser(argparse.ArgumentParser):
        def error(self, message):
            self.exit(2, "Usage reporting: invalid comparison arguments; see compare-native --help\n")

    argv = sys.argv[1:] if argv is None else argv
    parser_type = PrivateParser if "compare-native" in argv else argparse.ArgumentParser
    parser = parser_type(description=__doc__)
    parser.add_argument("--directory", default=str(default_directory()))
    commands = parser.add_subparsers(dest="command", required=True)
    session_report = commands.add_parser(
        "session-report", help="Read aggregate metadata from the local Copilot session store",
    )
    session_report.add_argument("--days", type=int, default=30)
    session_report.add_argument("--all-workspaces", action="store_true")
    session_report.add_argument("--db", type=Path)
    session_report.add_argument("--json", action="store_true")
    setup = commands.add_parser("configure", help="Explicit opt-in for the selected local export files")
    setup.add_argument("--developer", required=True)
    setup.add_argument("--project", action="append", required=True, help="alias=owner/repository")
    setup.add_argument("--trace", action="append", required=True)
    setup.add_argument("--initial-only", action="store_true", help="Refuse to replace existing host configuration")
    for name in ("project-status", "skip-project", "defer-project", "register-project", "report-project", "setup-reuse"):
        project = commands.add_parser(name)
        project.add_argument("--repository", required=True)
        if name in {"register-project", "report-project"}:
            project.add_argument("--setup-identity", help="Bind an explicitly reviewed local setup selection")
        if name == "register-project":
            project.add_argument("--alias", required=True)
            project.add_argument("--resume", action="store_true")
        if name == "report-project":
            project.add_argument("--period", choices=("day", "week", "month"), default="week")
            project.add_argument("--start")
            project.add_argument("--end")
    for name in ("insights", "watch-scan"):
        diagnostic = commands.add_parser(name, help="Explicit private non-storing source diagnostics")
        diagnostic.add_argument("--repository", required=True)
        diagnostic.add_argument("--setup-identity", required=True)
        diagnostic.add_argument("--period", choices=("day", "week", "month"), default="week")
        diagnostic.add_argument("--start")
        diagnostic.add_argument("--end")
        diagnostic.add_argument("--mine", action="store_true")
        diagnostic.add_argument("--session")
        diagnostic.add_argument("--session-project")
        diagnostic.add_argument("--through")
        diagnostic.add_argument("--previous")
    source = commands.add_parser("setup-source", help="Inspect a selected private export or explicitly prepare a host-local path")
    mode = source.add_mutually_exclusive_group(required=True)
    mode.add_argument("--trace")
    mode.add_argument("--prepare", action="store_true")
    source.add_argument("--host-key")
    probe = commands.add_parser("probe", help="Check selected native files without storing any observations")
    probe.add_argument("--project", action="append", required=True, help="alias=owner/repository")
    probe.add_argument("--trace", action="append", required=True)
    comparison = commands.add_parser("compare-native", help="Local-only aggregate comparison from private retained files")
    comparison.add_argument("--repository", required=True, help="Selected Project owner/repository")
    comparison.add_argument("--trace", action="append", required=True, help="Absolute path to a dedicated private retained file")
    comparison.add_argument("--consent-nonselected", action="store_true",
                            help="Consent to process nonselected records in exactly the named files")
    for name in ("status", "disable", "refresh", "billing"):
        commands.add_parser(name)
    for name in ("report", "preview", "export"):
        command = commands.add_parser(name)
        command.add_argument("--period", choices=("day", "week", "month"), default="week")
        command.add_argument("--start")
        command.add_argument("--end")
        command.add_argument("--project", action="append")
        if name == "export":
            command.add_argument("--output", required=True)
        if name == "report":
            command.add_argument("--detail", action="store_true", help="Local-only session breakdown in JSON")
            command.add_argument("--format", choices=("json", "table", "csv"), default="table")
    for name in ("household-import", "household-withdraw", "billing-import"):
        command = commands.add_parser(name)
        command.add_argument("file")
        if name != "household-withdraw":
            command.add_argument("--replace", action="store_true")
        if name == "billing-import":
            command.add_argument("--start", required=True)
            command.add_argument("--end", required=True)
    household = commands.add_parser("household")
    household.add_argument("--expected", action="append", default=[])
    household.add_argument("--period", choices=("day", "week", "month"), default="week")
    household.add_argument("--start")
    household.add_argument("--end")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        if args.command == "session-report":
            root = Path.cwd()
            report = analyze_session_store(
                root, load_registry(root), db_path=args.db, days=args.days,
                all_workspaces=args.all_workspaces,
            )
            print(json.dumps(report, indent=2, sort_keys=True) if args.json
                  else format_usage_report(report))
            return 0
        result = run(args)
        if args.command == "report" and args.format == "csv":
            writer = csv.DictWriter(sys.stdout, fieldnames=["day", "project", "model", "metric", "total", "known", "missing"])
            writer.writeheader()
            writer.writerows(result["rows"])
        elif args.command == "report" and args.format == "table":
            print(f"Copilot usage: {result['start']} to {result['end']} (UTC, end exclusive)")
            print("Observed only; unknown is not zero. Cache and reasoning are not additive.")
            print("Last successful refresh:", result["last_refresh"] or "none")
            print("Detailed sessions:", result["observed_detailed_sessions"], result["session_coverage"])
            print("Capture coverage:", json.dumps(result["capture_coverage"], sort_keys=True))
            if not result["rows"]:
                print("No observed rows in the selected period.")
            for row in result["rows"]:
                print(row["day"], row["project"], row["model"] or "unknown-model",
                      row["metric"], row["total"] if row["total"] is not None else "unknown",
                      f"(known {row['known']}; missing {row['missing']})")
        else:
            print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except SessionStoreError as error:
        print(f"Session store usage: {error}", file=sys.stderr)
        return 1
    except UsageError as error:
        print(f"Usage reporting: {error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError):
        # OS/SQLite error messages can expose private paths or values.
        print("Usage reporting: local input or storage unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
