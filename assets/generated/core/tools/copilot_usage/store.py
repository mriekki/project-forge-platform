"""Private, on-demand persistence for normalized Copilot usage observations.

One local SQLite database; no provider access, scheduler, exporter or raw traces.
Only the native adapter supplies event/group/session keys derived from permitted
span or conversation identifiers. The pseudonymous user identifier is not a key.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

from reporting import (
    METRICS, UsageError, _day, _label, _number, combine_rows,
    decode_snapshot, encode_snapshot, import_snapshot, snapshot_key,
)

KEY = re.compile(r"[0-9a-f]{64}")
EVENT_FIELDS = {
    "event_key", "group_key", "group_day", "day", "project", "model",
    "session_key", "skill", "kind", "metrics",
}
TOKEN_METRICS = METRICS - {"model_requests", "model_duration_ms", "nano_aiu"}
KINDS = {
    "chat": TOKEN_METRICS | {"model_requests", "model_duration_ms"},
    "aggregate": TOKEN_METRICS | {"model_requests"},
    "root_aiu": {"nano_aiu"},
}


def _key(value: object, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise UsageError("Invalid normalized observation key")
    return value


def validate_event(value: object, projects: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != EVENT_FIELDS:
        raise UsageError("Unexpected normalized observation fields")
    event = dict(value)
    _key(event["event_key"])
    _key(event["group_key"])
    _key(event["session_key"], optional=True)
    if _day(event["day"]) < _day(event["group_day"]):
        raise UsageError("Observation predates invocation")
    if _label(event["project"]) not in projects:
        raise UsageError("Observation outside selected Projects")
    for field in ("model", "skill"):
        if event[field] is not None:
            _label(event[field])
    kind = event["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise UsageError("Unsupported observation layer")
    if kind != "chat" and (event["model"] is not None or event["skill"] is not None):
        raise UsageError("Aggregate usage has no model or skill attribution")
    metrics = event["metrics"]
    if not isinstance(metrics, dict) or set(metrics) != KINDS[kind]:
        raise UsageError("Unexpected observation metrics")
    for metric in metrics.values():
        if metric is not None:
            _number(metric)
    if kind == "chat" and metrics["model_requests"] != 1:
        raise UsageError("A chat observation must represent one model request")
    event["metrics"] = dict(metrics)
    return event


def _rows(events: Iterable[dict]) -> list[dict]:
    values = list(events)
    groups: dict[str, list[dict]] = {}
    for event in values:
        groups.setdefault(event["group_key"], []).append(event)
    selected = []
    for group in groups.values():
        chats = [event for event in group if event["kind"] == "chat"]
        aggregates = [event for event in group if event["kind"] == "aggregate"]
        if len(aggregates) > 1:
            raise UsageError("Conflicting invocation aggregates")
        expected = aggregates[0]["metrics"]["model_requests"] if aggregates else None
        # If the root reports more requests than the available leaves, keep the
        # whole-root fallback, not both. A later complete replay can replace it.
        prefer_leaf = bool(chats) and (expected is None or expected == len(chats))
        selected.extend(chats if prefer_leaf or not aggregates else aggregates)
        selected.extend(event for event in group if event["kind"] == "root_aiu")
    return combine_rows(
        {
            "day": event["day"], "project": event["project"], "model": event["model"],
            "metric": name, "total": value, "known": int(value is not None),
            "missing": int(value is None),
        }
        for event in selected
        for name, value in event["metrics"].items()
    )


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _private(path: Path, *, directory: bool) -> None:
    info = path.stat()
    if (directory and not stat.S_ISDIR(info.st_mode)) or (
        not directory and not stat.S_ISREG(info.st_mode)
    ):
        raise UsageError("Invalid private usage storage location")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise UsageError("Usage storage must be private to the current user")


class UsageStore:
    def __init__(self, directory: Path, *, create: bool = False, read_only: bool = False):
        if create and read_only:
            raise UsageError("Read-only status cannot create reporting storage")
        root = Path(directory).expanduser().resolve()
        if any((parent / ".git").exists() for parent in (root, *root.parents)):
            raise UsageError("Usage storage must be outside Git repositories")
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not root.is_dir():
            raise UsageError("Usage reporting is not configured")
        _private(root, directory=True)
        path = root / "usage.sqlite3"
        if path.is_symlink():
            raise UsageError("Usage database must not be a symbolic link")
        if create and not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        if not path.is_file():
            raise UsageError("Usage reporting is not configured")
        _private(path, directory=False)
        # Status must not create or recover a database. The reporter uses
        # rollback-journal mode; refuse unexpected sidecars during discovery.
        if read_only and any(Path(str(path) + suffix).exists()
                             for suffix in ("-journal", "-wal", "-shm")):
            raise UsageError("Usage storage is busy or needs recovery; retry status")
        self.db = (sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                   if read_only else sqlite3.connect(path))
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and create:
                self.db.executescript(
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE events (
                        event_key TEXT PRIMARY KEY, group_key TEXT NOT NULL,
                        group_day TEXT NOT NULL, day TEXT NOT NULL,
                        project TEXT NOT NULL, payload TEXT NOT NULL
                    );
                    CREATE INDEX events_group ON events(group_key);
                    CREATE INDEX events_day ON events(day);
                    CREATE TABLE daily (day TEXT PRIMARY KEY, payload TEXT NOT NULL);
                    CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE household (key TEXT PRIMARY KEY, payload BLOB NOT NULL);
                    PRAGMA user_version = 1;
                    COMMIT;
                    """
                )
            elif version != 1:
                raise UsageError("Unsupported usage database version")
        except Exception:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> UsageStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _metadata(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _put_metadata(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def record(
        self, events: Iterable[dict], *, projects: set[str],
        excluded_groups: Iterable[str] = (),
    ) -> dict:
        """Import immutable normalized observations idempotently and atomically.

        A later mixed-scope finding can remove only its earlier derived
        observations. Unrelated keys are never saved. Original files are untouched.
        """
        projects = {_label(project) for project in projects}
        excluded = {_key(key) for key in excluded_groups}
        counts = {"added": 0, "replayed": 0, "outside_retention": 0, "excluded": 0}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            cutoff = self._metadata("detail_cutoff")
            for key in excluded:
                counts["excluded"] += self.db.execute(
                    "DELETE FROM events WHERE group_key=?", (key,)
                ).rowcount
            for value in events:
                event = validate_event(value, projects)
                if event["group_key"] in excluded:
                    counts["excluded"] += 1
                    continue
                if cutoff and event["group_day"] < cutoff:
                    counts["outside_retention"] += 1
                    continue
                payload = _canonical(event)
                previous = self.db.execute(
                    "SELECT payload FROM events WHERE event_key=?", (event["event_key"],)
                ).fetchone()
                if previous:
                    if previous[0] != payload:
                        raise UsageError("Conflicting observation replay")
                    counts["replayed"] += 1
                    continue
                group = self.db.execute(
                    "SELECT DISTINCT project,group_day FROM events WHERE group_key=?",
                    (event["group_key"],),
                ).fetchall()
                if group and group != [(event["project"], event["group_day"])]:
                    raise UsageError("Conflicting invocation scope")
                self.db.execute(
                    "INSERT INTO events VALUES (?,?,?,?,?,?)",
                    (event["event_key"], event["group_key"], event["group_day"],
                     event["day"], event["project"], payload),
                )
                counts["added"] += 1
        return counts

    def _events(self) -> list[dict]:
        return [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM events")]

    def report(self, start: str, end: str, *, projects: set[str], detail: bool = False) -> dict:
        if _day(start) >= _day(end):
            raise UsageError("Invalid reporting period")
        projects = {_label(project) for project in projects}
        events = self._events()
        rows = _rows(events)
        for (payload,) in self.db.execute(
            "SELECT payload FROM daily WHERE day>=? AND day<?", (start, end)
        ):
            rows.extend(json.loads(payload))
        selected = [
            event for event in events
            if start <= event["day"] < end and event["project"] in projects
        ]
        # Detailed session keys never enter the household exchange format.
        sessions = {event["session_key"] for event in selected if event["session_key"] is not None}
        cutoff = self._metadata("detail_cutoff")
        result = {
            "coverage": "observed-only",
            "start": start, "end": end,
            "rows": combine_rows(
                row for row in rows if start <= row["day"] < end and row["project"] in projects
            ),
            "observed_detailed_sessions": len(sessions),
            "session_coverage": "partial-retention" if cutoff and start < cutoff else "observed-only",
            "unknown_session_observations": sum(event["session_key"] is None for event in selected),
            "detail_cutoff": cutoff,
        }
        if detail:
            # Only locally derived conversation keys, never raw identifiers.
            # Keep all invocation events for layer selection before filtering by day.
            by_session: dict[tuple, list[dict]] = {}
            for event in events:
                if event["project"] in projects:
                    by_session.setdefault((event["project"], event["session_key"]), []).append(event)
            result["sessions"] = [
                {"project": project, "session_key": key, "rows": rows}
                for (project, key), values in sorted(by_session.items(), key=lambda item: (item[0][0], item[0][1] or ""))
                if (rows := [row for row in _rows(values) if start <= row["day"] < end])
            ]
        return result

    def retain(self, today: date) -> None:
        """Compact invocations older than 90 days; retain daily totals for 12 months.

        The cutoff is monotonic. A late/replayed invocation anchored before it
        is not reintroduced, even if an individual child has a newer timestamp.
        """
        cutoff = (today - timedelta(days=89)).isoformat()
        year, month = today.year - 1, today.month
        try:
            oldest = date(year, month, today.day).isoformat()
        except ValueError:
            oldest = date(year, month, 28).isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self._metadata("detail_cutoff")
            if previous and cutoff < previous:
                raise UsageError("Retention clock moved backwards")
            archived = [event for event in self._events() if event["group_day"] < cutoff]
            by_day: dict[str, list[dict]] = {}
            for row in _rows(archived):
                by_day.setdefault(row["day"], []).append(row)
            for day, values in by_day.items():
                stored = self.db.execute("SELECT payload FROM daily WHERE day=?", (day,)).fetchone()
                payload = _canonical(combine_rows([*(json.loads(stored[0]) if stored else []), *values]))
                self.db.execute(
                    "INSERT INTO daily VALUES (?,?) ON CONFLICT(day) DO UPDATE SET payload=excluded.payload",
                    (day, payload),
                )
            self.db.execute("DELETE FROM events WHERE group_day<?", (cutoff,))
            self.db.execute("DELETE FROM daily WHERE day<?", (oldest,))
            self._put_metadata("detail_cutoff", cutoff)

    def snapshots(self) -> list[dict]:
        return [decode_snapshot(row[0]) for row in self.db.execute("SELECT payload FROM household")]

    def accept_snapshot(self, payload: bytes, *, replace: bool = False) -> None:
        incoming = decode_snapshot(payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            values = import_snapshot(self.snapshots(), incoming, replace=replace)
            self.db.executemany(
                "INSERT INTO household VALUES (?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                [(_canonical(snapshot_key(item)), encode_snapshot(item)) for item in values],
            )

    def withdraw_snapshot(self, value: dict) -> bool:
        # Withdrawal is exact and explicitly requested by the caller.
        incoming = decode_snapshot(encode_snapshot(value))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            key = _canonical(snapshot_key(incoming))
            current = self.db.execute(
                "SELECT payload FROM household WHERE key=?", (key,)
            ).fetchone()
            if current is None:
                return False
            if decode_snapshot(current[0]) != incoming:
                raise UsageError("Household snapshot changed; select the current snapshot for withdrawal")
            return bool(self.db.execute(
                "DELETE FROM household WHERE key=?", (key,)
            ).rowcount)
