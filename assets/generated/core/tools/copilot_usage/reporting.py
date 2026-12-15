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


def diagnostic_insights(projection: dict, projects: set[str], start: str, end: str,
                        *, session: str | None = None, through: str | None = None) -> dict:
    """Bounded local projection; not canonical selected-layer totals or billing."""
    import hashlib
    chats = [x for x in projection["chats"] if x["project"] in projects
             and (session is None or x["session_key"] == session)
             and (session is not None or start <= x["day"] < end)]
    chats.sort(key=lambda x: (x["start"], x["end"], x["event_key"]))
    tools = [x for x in projection["tools"] if x["project"] in projects
             and (session is None or x["session_key"] == session)
             and (session is not None or start <= x["start"][:10] < end)]
    agents = [x for x in projection["agents"] if x["project"] in projects
              and (session is None or x["session_key"] == session)
              and (session is not None or start <= x["start"][:10] < end)]
    sessions = {}
    for x in chats:
        if x["session_key"] is not None:
            sessions[(x["project"], x["session_key"])] = {
                "project": x["project"], "session_key": x["session_key"],
                "day": x["day"], "model": x["model"], "latest": x["end"]}
    ordered_sessions = sorted(sessions.values(), key=lambda x: x["latest"], reverse=True)
    def metric(key):
        known = [x["metrics"][key] for x in chats if x["metrics"][key] is not None]
        return {"total": sum(known) if known else None, "known": len(known), "missing": len(chats)-len(known)}
    totals = {key: metric(key) for key in sorted(K for K in METRICS if K != "nano_aiu")}
    subtotal = sum(totals[key]["total"] or 0 for key in ("input_tokens", "output_tokens"))
    known = sum(totals[key]["known"] for key in ("input_tokens", "output_tokens"))
    # Digest exactly the observed request set (including metrics and timing).
    # Old observations may not silently disappear or change during Watch.
    def digest(rows):
        return hashlib.sha256(json.dumps(sorted(rows, key=lambda x:x["event_key"]),
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    latest = max((x["end"] for x in chats), default=None)
    prefix = digest([x for x in chats if x["end"] <= through]) if through is not None else None
    findings = []
    # Consecutive comparable requests only, with no overlapping intervals in
    # the same session. Use a sweep rather than pairwise scans.
    by_session = {}
    for x in chats:
        if x["session_key"] is not None:
            by_session.setdefault((x["project"], x["session_key"]), []).append(x)
    growth = []
    ambiguous = 0
    for values in by_session.values():
        last = None
        max_end = None
        for x in values:
            overlap = max_end is not None and x["start"] < max_end
            if overlap:
                ambiguous += 1
            if last and not overlap and x["invocation"] is not None and last["invocation"] == x["invocation"] and last["end"] <= x["start"] and last["start"] < x["start"] and last["model"] is not None and last["model"] == x["model"]:
                a, b = last["metrics"]["input_tokens"], x["metrics"]["input_tokens"]
                if a is not None and b is not None:
                    growth.append((b-a, a, b, x["start"], x["end"]))
            max_end = max(max_end or x["end"], x["end"])
            last = None if overlap else x
    high = max(growth, default=None)
    if high and high[0] >= 10000 and high[2] >= 1.5 * max(1, high[1]):
        findings.append({"kind":"input-growth","evidence":"measured","before":high[1],"after":high[2],
                         "comparable_pairs":len(growth),
                         # The strongest measured pair must itself have a newly
                         # completed second request, not a late historical pair.
                         "new_completed_evidence":through is not None and high[3] >= through and high[4] > through,
                         "action":"Inspect accumulated context in Cache Explorer; consider a fresh session at a safe task boundary."})
    if len(chats) >= 5:
        findings.append({"kind":"model-rounds","evidence":"measured","observed_requests":len(chats),
                         "action":"Review observed request rounds; use direct Console/CLI for routine operations without omitting required validation."})
    duration = totals["model_duration_ms"]
    if duration["known"]:
        findings.append({"kind":"model-duration","evidence":"measured","duration_ms":duration["total"],
                         "known_requests":duration["known"],
                         "action":"Inspect slow model requests and compare equivalent successful outcomes; summed durations are not elapsed session time or cost."})
    buckets = {}
    for x in tools:
        item = buckets.setdefault(x["tool"], {"tool":x["tool"], "count":0, "failures":0,
                                             "unknown_outcome":0, "duration_ms":0})
        item["count"] += 1
        item["failures"] += int(x["failure"] is True)
        item["unknown_outcome"] += int(x["failure"] is None)
        item["duration_ms"] += x["duration_ms"]
    activity = sorted(buckets.values(), key=lambda x:(-x["count"],x["tool"]))
    if any(x["failures"] >= 2 for x in activity):
        findings.append({"kind":"tool-failures","evidence":"measured",
                         "explicit_failures":sum(x["failures"] for x in activity),
                         "action":"Inspect explicit failures in the native Summary; diagnose routine commands directly in the terminal."})
    if any(x["count"] >= 3 and x["tool"] not in {"unknown tool","MCP (name withheld)"} for x in activity):
        findings.append({"kind":"tool-frequency","evidence":"measured",
                         "action":"Review frequent tool activity and reuse valid prior results where possible; same names do not establish redundant retrieval or causal token cost."})
    inp, cache = totals["input_tokens"], totals["cache_read_tokens"]
    if chats and inp["known"] == cache["known"] == len(chats) and inp["total"] and all(
        x["metrics"]["cache_read_tokens"] <= x["metrics"]["input_tokens"] for x in chats):
        findings.append({"kind":"cache-reuse","evidence":"measured","read":cache["total"],"input":inp["total"],
                         "action":"Inspect cache reuse in native Cache Explorer; cache counters are subsets, not additional tokens."})
    # Only positive tool observations and time-contained, same-invocation
    # nonoverlapping chat pairs establish an association. No causal allocation.
    associations = 0
    by_invocation = {}
    for x in tools:
        if x["session_key"] is not None and x["invocation"] is not None:
            by_invocation.setdefault((x["project"],x["session_key"],x["invocation"]), []).append(x)
    # Bound diagnostic work even with a pathological long invocation.
    from bisect import bisect_left
    indexes = {}
    for key, values in by_invocation.items():
        values.sort(key=lambda x:x["start"])
        # Suffix minimum end gives existence of a fully contained tool.
        minimum = None
        suffix = []
        for x in reversed(values):
            minimum = min(minimum or x["end"],x["end"])
            suffix.append(minimum)
        indexes[key] = ([x["start"] for x in values],list(reversed(suffix)))
    for values in by_session.values():
        previous = None
        max_end = None
        for x in values:
            overlap = max_end is not None and x["start"] < max_end
            if previous and not overlap and previous["end"] <= x["start"] and previous["start"] < x["start"] and x["invocation"] is not None and previous["invocation"] == x["invocation"] and previous["model"] is not None and previous["model"] == x["model"]:
                a,b = previous["metrics"]["input_tokens"],x["metrics"]["input_tokens"]
                index = indexes.get((x["project"],x["session_key"],x["invocation"]))
                if index and a is not None and b is not None and b>a:
                    pos = bisect_left(index[0],previous["end"])
                    if pos < len(index[1]) and index[1][pos] <= x["start"]:
                        associations += 1
            max_end = max(max_end or x["end"], x["end"])
            previous = None if overlap else x
    if associations:
        findings.append({"kind":"tool-context-association","evidence":"correlated","pairs":associations,
                         "action":"Inspect the intervening tool results locally; following-request input growth is not per-tool token cost."})
    findings.append({"kind":"unavailable-attribution","evidence":"unknown",
                     "action":"Use native Agent Debug Logs Summary and Cache Explorer for tool definitions, MCP, skills and instructions; prefer direct Console/CLI for routine operations. No exact causal token allocation or charges."})
    return {"observed_chat_count":len(chats),"unknown_session_chats":sum(x["session_key"] is None for x in chats),
            "metrics":totals,"observed_token_subtotal":subtotal if known else None,
            "timeline":[{k:x[k] for k in ("project","start","end","model","metrics")} for x in chats[-100:]],
            "timeline_omitted":max(0,len(chats)-100),"ambiguous_order":ambiguous,
            "uncertain_diagnostic_linkage":sum(x["invocation"] is None for x in chats),
            "sessions":ordered_sessions[:50],"sessions_omitted":max(0,len(ordered_sessions)-50),
            "tools":activity,"observed_agents":len(agents),"tool_coverage":"observed-only" if tools else "unavailable",
            "ambiguous_tool_metadata":projection["ambiguous_tool_metadata"],
            "findings":findings,"latest_completion":latest,"observation_identity":digest(chats),
            "prior_identity":prefix,"billing":"unknown"}
