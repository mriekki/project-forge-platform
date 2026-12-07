"""Deterministic Copilot usage summaries and participant-controlled exchange.

Inputs are normalized, allowlisted daily observations, not raw provider spans.
No network, collection configuration, account data or raw identity is needed.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Iterable

SCHEMA_VERSION = 1
SOURCE = "forge-copilot-usage"
METRICS = frozenset({
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "model_requests", "model_duration_ms", "nano_aiu",
})
ROW_FIELDS = frozenset({"day", "project", "model", "metric", "total", "known", "missing"})
SNAPSHOT_FIELDS = frozenset({
    "schema_version", "source", "developer", "start", "end", "as_of", "projects", "rows",
})
MAX_ROWS = 100_000
MAX_BYTES = 16 * 1024 * 1024
MAX_NUMBER = (1 << 63) - 1
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class UsageError(ValueError):
    """An invalid or conflicting usage summary; never include raw values."""


def _fields(value: object, expected: frozenset[str]) -> dict:
    if not isinstance(value, dict) or set(value) != expected:
        raise UsageError("Unexpected or missing summary fields")
    return value


def _label(value: object) -> str:
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise UsageError("Invalid reporting alias or model label")
    return value


def _day(value: object) -> date:
    if not isinstance(value, str):
        raise UsageError("Invalid UTC reporting day")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise UsageError("Invalid UTC reporting day") from None
    if parsed.isoformat() != value:
        raise UsageError("Expected YYYY-MM-DD reporting day")
    return parsed


def _as_of(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value
    ):
        raise UsageError("Expected UTC snapshot timestamp")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise UsageError("Invalid UTC snapshot timestamp") from None
    return value


def _number(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_NUMBER:
        raise UsageError("Expected bounded nonnegative integer metric")
    return value


def validate_row(value: object) -> dict:
    row = _fields(value, ROW_FIELDS)
    _day(row["day"])
    _label(row["project"])
    if row["model"] is not None:
        _label(row["model"])
    metric = row["metric"]
    if not isinstance(metric, str) or metric not in METRICS:
        raise UsageError("Unsupported metric")
    # Provider AI units are measured at the root invocation only.
    # Never assign them to individual models or treat them as currency.
    if metric == "nano_aiu" and row["model"] is not None:
        raise UsageError("AI units must not be attributed to a model")
    known, missing = _number(row["known"]), _number(row["missing"])
    if not known and not missing:
        raise UsageError("Metric row must describe at least one observation")
    if known:
        _number(row["total"])
    elif row["total"] is not None:
        raise UsageError("Unobserved metric must remain unknown")
    return dict(row)


def _row_key(row: dict) -> tuple:
    return row["day"], row["project"], row["model"], row["metric"]


def _sort_key(key: tuple) -> tuple:
    return tuple("" if value is None else value for value in key)


def combine_rows(rows: Iterable[dict]) -> list[dict]:
    """Combine disjoint normalized observations; callers deduplicate events first."""
    combined: dict[tuple, dict] = {}
    for value in rows:
        row = validate_row(value)
        key = _row_key(row)
        if key not in combined:
            combined[key] = row
            continue
        current = combined[key]
        current["known"] = _number(current["known"] + row["known"])
        current["missing"] = _number(current["missing"] + row["missing"])
        if current["known"]:
            current["total"] = _number((current["total"] or 0) + (row["total"] or 0))
    return [combined[key] for key in sorted(combined, key=_sort_key)]


def validate_snapshot(value: object) -> dict:
    """Validate and copy only the sanitized household exchange schema.

    Periods are UTC half-open [start, end). An absent row or participant is
    never a zero measurement. Known/missing counts describe observed coverage,
    not completeness of capture.
    """
    snapshot = _fields(value, SNAPSHOT_FIELDS)
    if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != SCHEMA_VERSION:
        raise UsageError("Unsupported usage snapshot version")
    if snapshot["source"] != SOURCE:
        raise UsageError("Unsupported usage snapshot source")
    developer = _label(snapshot["developer"])
    start, end = _day(snapshot["start"]), _day(snapshot["end"])
    if start >= end:
        raise UsageError("Invalid reporting period")
    as_of = _as_of(snapshot["as_of"])
    projects = snapshot["projects"]
    if not isinstance(projects, list) or not 1 <= len(projects) <= 1_000:
        raise UsageError("Expected selected Project aliases")
    selected = [_label(project) for project in projects]
    if len(set(selected)) != len(selected):
        raise UsageError("Duplicate Project alias")
    values = snapshot["rows"]
    if not isinstance(values, list) or len(values) > MAX_ROWS:
        raise UsageError("Invalid or oversized summary rows")
    rows = {}
    for value in values:
        row = validate_row(value)
        if row["project"] not in selected or not start <= _day(row["day"]) < end:
            raise UsageError("Observation outside selected Project or period")
        key = _row_key(row)
        if key in rows:
            raise UsageError("Duplicate daily summary row")
        rows[key] = row
    return {
        "schema_version": SCHEMA_VERSION,
        "source": SOURCE,
        "developer": developer,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "as_of": as_of,
        "projects": sorted(selected),
        "rows": [rows[key] for key in sorted(rows, key=_sort_key)],
    }


def encode_snapshot(value: object) -> bytes:
    """Return the exact preview/export payload, without raw event or account data."""
    payload = (json.dumps(validate_snapshot(value), sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(payload) > MAX_BYTES:
        raise UsageError("Oversized usage snapshot")
    return payload


def decode_snapshot(payload: bytes) -> dict:
    if not isinstance(payload, bytes) or len(payload) > MAX_BYTES:
        raise UsageError("Invalid or oversized usage snapshot")

    def unique_fields(pairs: list[tuple]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise UsageError("Duplicate JSON field")
            result[key] = value
        return result

    try:
        value = json.loads(payload, object_pairs_hook=unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        raise UsageError("Invalid usage snapshot JSON") from None
    return validate_snapshot(value)


def snapshot_key(snapshot: dict) -> tuple:
    return snapshot["developer"], snapshot["start"], snapshot["end"], tuple(snapshot["projects"])


def _overlaps(a: dict, b: dict) -> bool:
    return (
        a["developer"] == b["developer"]
        and a["start"] < b["end"] and b["start"] < a["end"]
        and bool(set(a["projects"]) & set(b["projects"]))
    )


def import_snapshot(existing: Iterable[dict], value: object, *, replace: bool = False) -> list[dict]:
    """Exact replay is idempotent. Replace only the same selected period/Projects.

    Overlaps otherwise require explicit withdrawal of the old snapshot. This
    prevents counting the same participant's Project/day twice.
    """
    incoming = validate_snapshot(value)
    snapshots = [validate_snapshot(item) for item in existing]
    for i, item in enumerate(snapshots):
        if any(_overlaps(item, other) for other in snapshots[:i]):
            raise UsageError("Existing household snapshots overlap")
    key = snapshot_key(incoming)
    for i, item in enumerate(snapshots):
        if snapshot_key(item) == key:
            if item == incoming:
                return sorted(snapshots, key=snapshot_key)
            if not replace:
                raise UsageError("Conflicting snapshot; explicit replacement required")
            snapshots[i] = incoming
            return sorted(snapshots, key=snapshot_key)
        if _overlaps(item, incoming):
            raise UsageError("Overlapping snapshot; withdraw conflicting selection first")
    return sorted([*snapshots, incoming], key=snapshot_key)


def household_report(
    snapshots: Iterable[dict], expected_developers: Iterable[str] = (),
    *, start: str | None = None, end: str | None = None,
) -> dict:
    """Aggregate explicitly imported snapshots, with period-specific coverage."""
    if (start is None) != (end is None) or (start is not None and _day(start) >= _day(end)):
        raise UsageError("Invalid household reporting period")
    accepted: list[dict] = []
    for item in snapshots:
        accepted = import_snapshot(accepted, item)
    expected = set(_label(alias) for alias in expected_developers)
    relevant = [
        item for item in accepted
        if start is None or (item["start"] < end and start < item["end"])
    ]
    present = {item["developer"] for item in relevant}
    def rows(items: Iterable[dict]) -> list[dict]:
        return combine_rows(
            row for item in items for row in item["rows"]
            if start is None or start <= row["day"] < end
        )
    return {
        "coverage": "observed-only",
        "start": start, "end": end,
        "participants": sorted(present),
        "missing_participants": sorted(expected - present),
        "snapshots": [
            {field: item[field] for field in ("developer", "start", "end", "as_of", "projects")}
            for item in relevant
        ],
        "rows": rows(relevant),
        "by_developer": [
            {"developer": developer, "rows": rows(item for item in relevant if item["developer"] == developer)}
            for developer in sorted(present)
        ],
    }
