"""Read only selected Copilot Agent Host JSONL files; normalize known span fields.

The runtime file envelope is version-sensitive. Unsupported shapes are reported,
not silently interpreted as zero usage. The file must be dedicated to the
consented VS Code Agent Host; the shared Copilot runtime is not client proof.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from reporting import UsageError, _label, _number
from store import KINDS, _private

MAX_LINE = 4 * 1024 * 1024
MAX_SPANS = 250_000
ID = re.compile(r"[0-9a-fA-F]{16,32}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TOKEN_KEYS = {
    "input_tokens": ("gen_ai.usage.input_tokens",),
    "output_tokens": ("gen_ai.usage.output_tokens",),
    "cache_read_tokens": ("gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_read_input_tokens"),
    "cache_write_tokens": ("gen_ai.usage.cache_write.input_tokens", "gen_ai.usage.cache_creation_input_tokens"),
    "reasoning_tokens": ("gen_ai.usage.reasoning.output_tokens",),
}
FORBIDDEN = {
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
    "gen_ai.tool.definitions", "gen_ai.tool.call.arguments", "gen_ai.tool.call.result",
    "enduser.id", "enduser.name", "user.name", "user.email", "host.name",
    "github.copilot.user.login", "github.copilot.user.name",
    "github.copilot.message", "github.copilot.prompt", "github.copilot.response",
}


def repository_identity(value: object) -> str | None:
    """Compare only canonical GitHub owner/repo identities, not paths or names."""
    if not isinstance(value, str) or len(value) > 512:
        return None
    if value.startswith("git@github.com:"):
        value = value[len("git@github.com:"):]
    elif "://" in value:
        try:
            url = urlsplit(value)
            if url.scheme not in {"https", "ssh"} or url.netloc not in {"github.com", "git@github.com"} or url.query or url.fragment:
                return None
            value = url.path.strip("/")
        except ValueError:
            return None
    value = value.removesuffix(".git")
    if not REPO.fullmatch(value) or any(part in {".", ".."} for part in value.split("/")):
        return None
    return value.lower()


def _hash(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _attrs(value: object) -> dict:
    if not isinstance(value, dict):
        raise UsageError("Unsupported native attribute representation")
    if FORBIDDEN.intersection(value):
        raise UsageError("Content or named identity attribute found; stop collection and inspect settings")
    # The pseudonymous identifier is intentionally never selected or hashed.
    return value


def _time(value: object) -> datetime:
    try:
        if isinstance(value, str):
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif isinstance(value, list) and len(value) == 2 and all(type(v) is int for v in value) and 0 <= value[1] < 1_000_000_000:
            result = datetime.fromtimestamp(value[0], timezone.utc).replace(microsecond=value[1] // 1000)
        else:
            raise ValueError
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise UsageError("Unsupported native span timestamp") from None


def _metric(attrs: dict, *keys: str) -> int | None:
    values = [_number(attrs[key]) for key in keys if key in attrs and attrs[key] is not None]
    if len(set(values)) > 1:
        raise UsageError("Conflicting metric aliases")
    return values[0] if values else None


def _id(value: object, length: int) -> str:
    if not isinstance(value, str) or len(value) != length or not ID.fullmatch(value) or not int(value, 16):
        raise UsageError("Unsupported native span identifier")
    return value.lower()


def _safe_label(value: object) -> str | None:
    try:
        return _label(value)
    except UsageError:
        return None


def _span(record: dict) -> dict:
    attrs = _attrs(record.get("attributes"))
    resource = _attrs(record.get("resource", {}))
    # Some exporters wrap resource attributes in an attributes object.
    if "attributes" in resource:
        resource = _attrs(resource["attributes"])
    events = record.get("events", [])
    if not isinstance(events, list):
        raise UsageError("Unsupported native event representation")
    for event in events:
        if not isinstance(event, dict):
            raise UsageError("Unsupported native event")
        _attrs(event.get("attributes", {}))
    operation = attrs.get("gen_ai.operation.name")
    if not isinstance(operation, str):
        operation = None
    parent = record.get("parentSpanId")
    trace = _id(record.get("traceId"), 32)
    span_id = _id(record.get("spanId"), 16)
    parent = None if parent in (None, "", "0000000000000000") else _id(parent, 16)
    start, end = _time(record.get("startTime")), _time(record.get("endTime"))
    if end < start:
        raise UsageError("Native span ends before it starts")
    repos = []
    for source in (attrs, resource):
        if "github.copilot.git.repository" in source:
            repos.append(repository_identity(source["github.copilot.git.repository"]))
    session = attrs.get("gen_ai.conversation.id")
    session_key = _hash("session", session) if isinstance(session, str) and 0 < len(session) <= 256 else None
    metrics = {}
    if operation in {"chat", "invoke_agent"}:
        metrics = {key: _metric(attrs, *names) for key, names in TOKEN_KEYS.items()}
        if operation == "chat":
            metrics["model_requests"] = 1
            metrics["model_duration_ms"] = _number((end - start) // timedelta(milliseconds=1))
        else:
            metrics["model_requests"] = _metric(attrs, "github.copilot.turn_count")
    return {
        "trace": trace, "span": span_id, "parent": parent, "operation": operation,
        "day": start.date().isoformat(), "start": start, "end": end, "repos": repos,
        "session_key": session_key,
        "model": _safe_label(attrs.get("gen_ai.response.model")) or _safe_label(attrs.get("gen_ai.request.model")),
        "metrics": metrics,
        "aiu": _metric(attrs, "github.copilot.nano_aiu") if operation == "invoke_agent" else None,
    }


def read_native_files(paths: list[Path], allowlist: dict[str, str]) -> tuple[list[dict], dict, set[str]]:
    """Parse selected files once per refresh, deduplicating identical spans.

    Only a linked, completed invocation with a single allowlisted repository
    identity is admitted. Incomplete invocations wait for a later refresh.
    Raw spans are not written to the normalized store.
    """
    projects = {}
    for repo, alias in allowlist.items():
        canonical = repository_identity(repo)
        if canonical is None or canonical in projects:
            raise UsageError("Invalid or duplicate selected repository identity")
        projects[canonical] = _label(alias)
    if not projects or len(set(projects.values())) != len(projects):
        raise UsageError("Select distinct Project aliases")
    traces: dict[str, dict] = {}
    coverage = {"spans": 0, "replayed_spans": 0, "nonspan_records": 0, "partial_lines": 0,
                "unsupported_records": 0, "incomplete_traces": 0, "excluded_traces": 0,
                "accepted_traces": 0}
    for path in paths:
        path = Path(path).expanduser().resolve()
        if any((parent / ".git").exists() for parent in path.parents):
            raise UsageError("Native export must be outside Git repositories")
        _private(path, directory=False)
        with path.open("rb") as stream:
            while line := stream.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    raise UsageError("Oversized native record")
                if not line.endswith(b"\n"):
                    coverage["partial_lines"] += 1
                    break
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    raise UsageError("Malformed native JSONL record") from None
                if not isinstance(record, dict):
                    raise UsageError("Unsupported native record")
                if not isinstance(record.get("type"), str):
                    raise UsageError("Unsupported native record type")
                if record["type"] in {"metric", "log", "metadata"}:
                    coverage["nonspan_records"] += 1
                    continue
                if record.get("type") != "span":
                    coverage["unsupported_records"] += 1
                    continue
                span = _span(record)
                group = traces.setdefault(span["trace"], {})
                previous = group.get(span["span"])
                if previous is not None:
                    if previous != span:
                        raise UsageError("Conflicting native span replay")
                    coverage["replayed_spans"] += 1
                    continue
                group[span["span"]] = span
                coverage["spans"] += 1
                if coverage["spans"] > MAX_SPANS:
                    raise UsageError("Too many spans for one refresh; select a smaller retained export set")
    if coverage["unsupported_records"]:
        raise UsageError("Unsupported native file envelope; no observations imported")
    if coverage["spans"] == 0 and coverage["nonspan_records"]:
        raise UsageError("No supported span records in selected export")
    output = []
    excluded = set()
    for trace, spans in traces.items():
        group_key = _hash("trace", trace)
        repos = {repo for span in spans.values() for repo in span["repos"]}
        if repos and (len(repos) != 1 or None in repos):
            coverage["excluded_traces"] += 1
            excluded.add(group_key)
            continue
        if repos and not repos.issubset(projects):
            # A developer may remove a Project from the active allowlist.
            # Skip new observations; do not revoke previously admitted history
            # merely because the current selection changed.
            coverage["excluded_traces"] += 1
            continue
        roots = [span for span in spans.values() if span["operation"] == "invoke_agent" and span["parent"] is None]
        if len(roots) != 1 or not repos:
            coverage["incomplete_traces"] += 1
            continue
        root = roots[0]
        # Require actual ancestry, not a shared conversation ID; subagents
        # and overlapping sessions cannot be mistaken for independent roots.
        def linked(span: dict) -> bool:
            seen = set()
            while span["span"] != root["span"]:
                if span["span"] in seen or span["parent"] not in spans:
                    return False
                seen.add(span["span"])
                span = spans[span["parent"]]
            return True
        if not all(linked(span) and root["start"] <= span["start"] <= span["end"] <= root["end"] for span in spans.values()):
            coverage["incomplete_traces"] += 1
            continue
        project = projects[next(iter(repos))]
        def event(span: dict, kind: str, metrics: dict) -> dict:
            return {
                "event_key": _hash("span", trace, span["span"], kind),
                "group_key": group_key, "group_day": root["day"], "day": span["day"],
                "project": project, "model": span["model"] if kind == "chat" else None,
                "session_key": root["session_key"], "skill": None, "kind": kind,
                "metrics": {key: metrics.get(key) for key in KINDS[kind]},
            }
        output.append(event(root, "aggregate", root["metrics"]))
        output.append(event(root, "root_aiu", {"nano_aiu": root["aiu"]}))
        output.extend(event(span, "chat", span["metrics"]) for span in spans.values() if span["operation"] == "chat")
        coverage["accepted_traces"] += 1
    return output, coverage, excluded
