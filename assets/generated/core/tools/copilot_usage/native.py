"""Read only selected Copilot Agent Host JSONL files; normalize known span fields.

The runtime file envelope is version-sensitive. Unsupported shapes are reported,
not silently interpreted as zero usage. The file must be dedicated to the
consented VS Code Agent Host; the shared Copilot runtime is not client proof.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from reporting import UsageError, _label, _number
from store import KINDS, _private

MAX_LINE = 4 * 1024 * 1024
MAX_SPANS = 250_000
MAX_COMPARISON_BYTES = 1024 * 1024 * 1024
MAX_COMPARISON_RECORDS = 500_000
# Diagnostics scan only already-approved sources, using the same physical
# ceilings as the explicit comparison. Keep the normalized span cap separate.
MAX_DIAGNOSTIC_BYTES = MAX_COMPARISON_BYTES
MAX_DIAGNOSTIC_RECORDS = MAX_COMPARISON_RECORDS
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


def _metric(attrs: dict, *keys: str, unavailable: list[str]) -> int | None:
    values = []
    uncertain = False
    for key in keys:
        if key not in attrs or attrs[key] is None:
            continue
        value = attrs[key]
        # JSON numbers from JavaScript exporters can have a decimal/exponent
        # representation. Never round a count or reinterpret a billing value.
        if type(value) is float and math.isfinite(value) and value >= 0:
            if value.is_integer() and value <= (1 << 53) - 1:
                value = int(value)
            else:
                uncertain = True
                unavailable.append(key)
                continue
        try:
            values.append(_number(value))
        except UsageError:
            raise UsageError("Invalid native metric: " + key) from None
    if len(set(values)) > 1:
        raise UsageError("Conflicting metric aliases")
    return values[0] if values and not uncertain else None


def _id(value: object, length: int) -> str:
    if not isinstance(value, str) or len(value) != length or not ID.fullmatch(value) or not int(value, 16):
        raise UsageError("Unsupported native span identifier")
    return value.lower()


def _safe_label(value: object) -> str | None:
    try:
        return _label(value)
    except UsageError:
        return None


def _span_attributes(record: dict) -> tuple[dict, dict, list[dict]]:
    attrs = _attrs(record.get("attributes"))
    resource = _attrs(record.get("resource", {}))
    # Some exporters wrap resource attributes in an attributes object.
    if "attributes" in resource:
        resource = _attrs(resource["attributes"])
    events = record.get("events", [])
    if not isinstance(events, list):
        raise UsageError("Unsupported native event representation")
    event_attrs = []
    for event in events:
        if not isinstance(event, dict):
            raise UsageError("Unsupported native event")
        event_attrs.append(_attrs(event.get("attributes", {})))
    return attrs, resource, event_attrs


INTERACTION_FIELDS = {
    "attributes", "endTime", "events", "name", "spanId", "startTime", "status", "traceId",
}
INTERACTION_PREFIXES = ("vscode.agent_host.", "vscode.chat.user_interaction.")
INTERACTION_SERVICE_KEYS = {"service.namespace", "service.name"}
USAGE_FIELDS = {
    "gen_ai.operation.name", "github.copilot.git.repository",
    "github.copilot.nano_aiu", "github.copilot.cost", "github.copilot.turn_count",
    "github.copilot.current_tokens", "github.copilot.token_limit",
    *(key for names in TOKEN_KEYS.values() for key in names),
}


def _is_nonusage_interaction(record: dict) -> bool:
    # VS Code 1.149.0 and 1.150.0 write untagged interaction/timing spans to
    # this file. Agent Host timing spans may carry a conversation ID, but no
    # usage attributes. Treat that one field as structural metadata only; do
    # not retain or derive usage from it. Recognize the observed envelope only.
    if set(record) != INTERACTION_FIELDS:
        return False
    attrs, resource, events = _span_attributes(record)
    maps = [attrs, resource, *events]
    keys = {key for mapping in maps for key in mapping}
    gen_ai_keys = {key for key in keys if key.startswith("gen_ai.")}
    if any(key in USAGE_FIELDS for key in keys) or gen_ai_keys - {"gen_ai.conversation.id"}:
        return False
    service_keys = keys & INTERACTION_SERVICE_KEYS
    if service_keys and (
        any(INTERACTION_SERVICE_KEYS.intersection(mapping) for mapping in (resource, *events))
        or any(not isinstance(attrs.get(key), str) or not attrs[key].strip()
               or len(attrs[key]) > 512 for key in service_keys)
    ):
        return False
    if service_keys and "gen_ai.conversation.id" not in gen_ai_keys:
        # Observed service-decorated timing spans without a conversation ID.
        # Only the two service fields and recognized interaction attributes
        # may occur in this envelope; the interaction must be in the span.
        if not any(key.startswith(INTERACTION_PREFIXES) for key in attrs):
            return False
        if any(key not in INTERACTION_SERVICE_KEYS and not key.startswith(INTERACTION_PREFIXES)
               for key in keys):
            return False
    if "gen_ai.conversation.id" in gen_ai_keys:
        # The compatibility exception is confined to the observed Agent Host
        # attribute envelope. Do not let a timing prefix bless unrelated
        # attributes or a conversation ID embedded in an event.
        conversation_id = attrs.get("gen_ai.conversation.id")
        if not isinstance(conversation_id, str) or not conversation_id:
            return False
        if any("gen_ai.conversation.id" in mapping for mapping in (resource, *events)):
            return False
        if not any(key.startswith("vscode.agent_host.") for key in attrs):
            return False
        if any(key != "gen_ai.conversation.id" and key not in INTERACTION_SERVICE_KEYS
               and not key.startswith(INTERACTION_PREFIXES) for key in keys):
            return False
    if keys and not any(key.startswith(INTERACTION_PREFIXES) for key in keys):
        return False
    if not all(isinstance(record[key], str) and 0 < len(record[key]) <= 512
               for key in ("traceId", "spanId", "name")):
        return False
    if not isinstance(record["status"], dict):
        return False
    start, end = record["startTime"], record["endTime"]
    # This observed envelope uses epoch milliseconds, not SDK hrtime pairs.
    return all(type(value) in (int, float) and 10**11 <= value < 10**14
               for value in (start, end)) and start <= end


def _interaction_parent(record: dict) -> tuple[str, str, datetime, datetime] | None:
    # Called only after recognizing the non-usage envelope. Keep identity
    # and timestamps in memory for linkage, never as observations.
    attrs, resource, events = _span_attributes(record)
    if not any(key.startswith(INTERACTION_PREFIXES)
               for mapping in (attrs, resource, *events) for key in mapping):
        return None
    try:
        trace = _id(record["traceId"], 32)
        span_id = _id(record["spanId"], 16)
    except UsageError:
        # Other interaction identifiers cannot match an SDK span parent.
        return None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (trace, span_id, epoch + timedelta(milliseconds=record["startTime"]),
            epoch + timedelta(milliseconds=record["endTime"]))


def _span(record: dict) -> dict:
    attrs, resource, event_attrs = _span_attributes(record)
    usage_related = any(key in USAGE_FIELDS or key.startswith("gen_ai.")
                        for mapping in (attrs, resource, *event_attrs) for key in mapping)
    operation = attrs.get("gen_ai.operation.name")
    if not isinstance(operation, str):
        operation = None
    parent = record.get("parentSpanId")
    def checked_id(value: object, length: int, field: str) -> str:
        try:
            return _id(value, length)
        except UsageError:
            raise UsageError("Unsupported native span identifier: " + field) from None

    def checked_time(field: str) -> datetime:
        try:
            return _time(record.get(field))
        except UsageError:
            raise UsageError("Unsupported native span timestamp: " + field) from None

    trace = checked_id(record.get("traceId"), 32, "traceId")
    span_id = checked_id(record.get("spanId"), 16, "spanId")
    parent = None if parent in (None, "", "0000000000000000") else checked_id(parent, 16, "parentSpanId")
    start, end = checked_time("startTime"), checked_time("endTime")
    if end < start:
        raise UsageError("Native span ends before it starts")
    repos = []
    for source in (attrs, resource):
        if "github.copilot.git.repository" in source:
            repos.append(repository_identity(source["github.copilot.git.repository"]))
    session = attrs.get("gen_ai.conversation.id")
    session_key = _hash("session", session) if isinstance(session, str) and 0 < len(session) <= 256 else None
    metrics = {}
    unavailable = []
    if operation in {"chat", "invoke_agent"}:
        metrics = {key: _metric(attrs, *names, unavailable=unavailable) for key, names in TOKEN_KEYS.items()}
        if operation == "chat":
            metrics["model_requests"] = 1
            metrics["model_duration_ms"] = _number((end - start) // timedelta(milliseconds=1))
        else:
            metrics["model_requests"] = _metric(attrs, "github.copilot.turn_count", unavailable=unavailable)
    aiu = _metric(attrs, "github.copilot.nano_aiu", unavailable=unavailable) if operation == "invoke_agent" else None
    return {
        "trace": trace, "span": span_id, "parent": parent, "operation": operation,
        "day": start.date().isoformat(), "start": start, "end": end, "repos": repos,
        "session_key": session_key,
        "model": _safe_label(attrs.get("gen_ai.response.model")) or _safe_label(attrs.get("gen_ai.request.model")),
        "metrics": metrics,
        "aiu": aiu, "unavailable_metrics": sorted(unavailable),
        "usage_related": usage_related,
    }


# Only fixed public tool/managed skill labels can leave the diagnostic parser.
DIAGNOSTIC_TOOLS = {"readFile", "runCommand", "listDirectory", "findFiles", "grepSearch",
                    "read_file", "run_in_terminal", "list_dir", "grep_search", "skill"}
DIAGNOSTIC_SKILLS = {"start-work", "deliver", "reviewer", "project-forge-update",
                     "platform-work", "platform-validation", "retro", "setup"}
DIAGNOSTIC_FORBIDDEN = {"github.copilot.tool.parameters.command",
                        "github.copilot.tool.parameters.file_path",
                        "github.copilot.tool.parameters.mcp_server_name"}


def _diagnostic_tool(record: dict, span: dict) -> dict | None:
    attrs, resource, events = _span_attributes(record)
    if any(DIAGNOSTIC_FORBIDDEN.intersection(mapping) for mapping in (attrs, resource, *events)):
        raise UsageError("Sensitive tool content found; inspect native privacy settings")
    if span["operation"] != "execute_tool":
        return None
    name = attrs.get("gen_ai.tool.name")
    kind = attrs.get("gen_ai.tool.type")
    skill = attrs.get("github.copilot.tool.parameters.skill_name")
    # Never output MCP names/hashes, arbitrary custom tool names or errors.
    if kind == "extension":
        label = "MCP (name withheld)"
    elif kind == "function" and isinstance(name, str) and name in DIAGNOSTIC_TOOLS:
        label = name
        if name == "skill" and isinstance(skill, str) and skill in DIAGNOSTIC_SKILLS:
            label = "skill:" + skill
    else:
        label = "unknown tool"
    error = attrs.get("error.type")
    return {"tool": label, "failure": True if isinstance(error, str) and bool(error.strip()) else None}


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise UsageError("Duplicate native JSON field")
        result[key] = value
    return result


def _comparison_time(raw, parsed):
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    ns = ((parsed - epoch) // timedelta(microseconds=1)) * 1000
    if isinstance(raw, list):
        return ns + raw[1] % 1000
    fractions = re.findall(r"[.,](\d+)", raw)
    if len(fractions) > 1 or (fractions and len(fractions[0]) > 9):
        raise UsageError("Unsupported native comparison timestamp precision")
    if fractions and len(fractions[0]) > 6:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.,]\d{7,9}(?:Z|[+-]\d{2}:\d{2})", raw):
            raise UsageError("Unsupported native comparison timestamp precision")
        return ns + int(fractions[0].ljust(9, "0")[6:])
    return ns


def _comparison_interaction_interval(line):
    # Use the original number text: a float cannot preserve nanoseconds at epoch scale.
    try:
        exact = json.loads(line, parse_float=Decimal)
        values = [Decimal(exact[key]) for key in ("startTime", "endTime")]
    except (ValueError, OverflowError, RecursionError, ArithmeticError):
        raise UsageError("Unsupported native interaction timestamp precision") from None
    if any(not 10**11 <= value < 10**14 or value.as_tuple().exponent < -6 for value in values) or values[0] > values[1]:
        raise UsageError("Unsupported native interaction timestamp precision")
    return tuple(int(value * 1_000_000) for value in values)


def _read_spans(streams, *, diagnostics=None, comparison=False):
    traces: dict[str, dict] = {}
    interactions: dict[tuple[str, str], tuple[datetime, datetime]] = {}
    comparison_interactions = {}
    coverage = {"spans": 0, "replayed_spans": 0, "nonspan_records": 0, "partial_lines": 0,
                "unsupported_records": 0, "incomplete_traces": 0, "excluded_traces": 0,
                "accepted_traces": 0, "interaction_records": 0,
                "partial_parent_traces": 0, "unavailable_metric_values": 0,
                "nonusage_traces": 0, "nonusage_spans": 0,
                "partial_linkage_traces": 0, "unlinked_chat_spans": 0,
                "contradictory_linkage_traces": 0, "observed_chat_spans": 0,
                "admitted_chat_spans": 0, "excluded_chat_spans": 0}
    diagnostic_meta = {}
    consumed = records = 0
    if diagnostics is not None:
        diagnostics.update(chats=[], tools=[], agents=[], ambiguous_tool_metadata=0)
    for stream in streams:
        with stream:
            while line := stream.readline(MAX_LINE + 1):
                if diagnostics is not None or comparison:
                    consumed += len(line)
                    records += 1
                    if comparison:
                        if consumed > MAX_COMPARISON_BYTES or records > MAX_COMPARISON_RECORDS:
                            raise UsageError("Comparison export exceeds 1 GiB or 500000 records")
                    elif consumed > MAX_DIAGNOSTIC_BYTES or records > MAX_DIAGNOSTIC_RECORDS:
                        raise UsageError("Diagnostic export exceeds 1 GiB or 500000 records; use ordinary report")
                if len(line) > MAX_LINE:
                    raise UsageError("Oversized native record")
                if not line.endswith(b"\n"):
                    coverage["partial_lines"] += 1
                    break
                try:
                    record = json.loads(line, object_pairs_hook=_unique_fields if comparison else None)
                except (ValueError, UnicodeError, RecursionError):
                    raise UsageError("Malformed native JSONL record") from None
                if not isinstance(record, dict):
                    raise UsageError("Unsupported native record")
                if "type" not in record and _is_nonusage_interaction(record):
                    coverage["interaction_records"] += 1
                    parent = _interaction_parent(record)
                    if comparison:
                        try:
                            key = (_id(record["traceId"], 32), _id(record["spanId"], 16))
                        except UsageError:
                            key = None
                        if key is not None:
                            interval_ns = _comparison_interaction_interval(line)
                            identity = (parent is not None, interval_ns)
                            if key[1] in traces.get(key[0], {}) or comparison_interactions.get(key, identity) != identity:
                                raise UsageError("Conflicting native interaction identity")
                            comparison_interactions[key] = identity
                            if len(comparison_interactions) + coverage["spans"] > MAX_SPANS:
                                raise UsageError("Too many spans for one comparison")
                    if parent is not None:
                        trace, span_id, start, end = parent
                        key = (trace, span_id)
                        interval = (start, end)
                        if span_id in traces.get(trace, {}) or (
                            key in interactions and interactions[key] != interval
                        ):
                            raise UsageError("Conflicting native interaction identity")
                        interactions[key] = interval
                        if coverage["spans"] + len(interactions) > MAX_SPANS:
                            raise UsageError("Too many spans for one refresh; select a smaller retained export set")
                    continue
                if not isinstance(record.get("type"), str):
                    raise UsageError("Unsupported native record type")
                if record["type"] in {"metric", "log", "metadata"}:
                    coverage["nonspan_records"] += 1
                    continue
                if record.get("type") != "span":
                    coverage["unsupported_records"] += 1
                    continue
                span = _span(record)
                if comparison:
                    if span["operation"] is not None and len(span["operation"]) > 512:
                        raise UsageError("Unsupported native comparison operation length")
                    attrs, resource, events = _span_attributes(record)
                    outer = record.get("resource", {})
                    if "attributes" in outer and any(
                        key == "github.copilot.git.repository" or key in DIAGNOSTIC_FORBIDDEN for key in outer
                    ):
                        raise UsageError("Mixed native resource attributes")
                    if any(DIAGNOSTIC_FORBIDDEN.intersection(mapping) for mapping in (attrs, resource, *events)):
                        raise UsageError("Sensitive tool content found; inspect native privacy settings")
                    if any("github.copilot.git.repository" in event for event in events):
                        span["repos"].append(None)
                    span["start_ns"] = _comparison_time(record["startTime"], span["start"])
                    span["end_ns"] = _comparison_time(record["endTime"], span["end"])
                    if span["start_ns"] > span["end_ns"]:
                        raise UsageError("Native span ends before it starts")
                if diagnostics is not None:
                    if span["operation"] is not None and len(span["operation"]) > 512:
                        raise UsageError("Unsupported native diagnostic operation length")
                    key = (span["trace"], span["span"])
                    meta = _diagnostic_tool(record, span)
                    if key in diagnostic_meta and diagnostic_meta[key] != meta:
                        diagnostics["ambiguous_tool_metadata"] += 1
                        diagnostic_meta[key] = None
                    elif key not in diagnostic_meta:
                        diagnostic_meta[key] = meta
                if (span["trace"], span["span"]) in (comparison_interactions if comparison else interactions):
                    raise UsageError("Conflicting native interaction identity")
                group = traces.setdefault(span["trace"], {})
                previous = group.get(span["span"])
                if previous is not None:
                    if previous != span:
                        raise UsageError("Conflicting native span replay")
                    coverage["replayed_spans"] += 1
                    continue
                group[span["span"]] = span
                coverage["spans"] += 1
                coverage["unavailable_metric_values"] += len(span["unavailable_metrics"])
                if comparison:
                    if coverage["spans"] + len(comparison_interactions) > MAX_SPANS:
                        raise UsageError("Too many spans for one comparison")
                elif coverage["spans"] + len(interactions) > MAX_SPANS:
                    raise UsageError("Too many spans for one refresh; select a smaller retained export set")
    if coverage["unsupported_records"]:
        raise UsageError("Unsupported native file envelope; no observations imported")
    if coverage["spans"] == 0 and (coverage["nonspan_records"] or coverage["interaction_records"]):
        raise UsageError("No supported usage span records in selected export")
    if comparison:
        interactions = {key: interval for key, (causal, interval) in comparison_interactions.items() if causal}
    return traces, interactions, coverage, diagnostic_meta


def _native_streams(paths):
    for path in paths:
        path = Path(path).expanduser().resolve()
        if any((parent / ".git").exists() for parent in path.parents):
            raise UsageError("Native export must be outside Git repositories")
        _private(path, directory=False)
        with path.open("rb") as stream:
            yield stream


def read_native_files(paths: list[Path], allowlist: dict[str, str], *,
                      diagnostics: dict | None = None) -> tuple[list[dict], dict, set[str]]:
    """Normalize usage linked to one allowlisted repository for existing reports."""
    projects = {}
    for repo, alias in allowlist.items():
        canonical = repository_identity(repo)
        if canonical is None or canonical in projects:
            raise UsageError("Invalid or duplicate selected repository identity")
        projects[canonical] = _label(alias)
    if not projects or len(set(projects.values())) != len(projects):
        raise UsageError("Select distinct Project aliases")
    streams = _native_streams(paths)
    try:
        traces, interactions, coverage, diagnostic_meta = _read_spans(streams, diagnostics=diagnostics)
    finally:
        streams.close()
    output = []
    excluded = set()
    for trace, spans in traces.items():
        group_key = _hash("trace", trace)
        coverage["observed_chat_spans"] += sum(
            span["operation"] == "chat" for span in spans.values()
        )
        if not any(span["usage_related"] for span in spans.values()):
            coverage["nonusage_traces"] += 1
            coverage["nonusage_spans"] += len(spans)
            continue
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
        invocations = [span for span in spans.values() if span["operation"] == "invoke_agent"]
        roots = [span for span in invocations if span["parent"] is None]
        if not repos:
            coverage["incomplete_traces"] += 1
            continue
        project = projects[next(iter(repos))]

        diagnostic_parents = {}
        def diagnostic_invocation(root, span):
            # Memoized nearest agent in a proven time-contained chain.
            current = span
            trail = []
            while current["span"] not in diagnostic_parents:
                if current["span"] == root["span"]:
                    diagnostic_parents[current["span"]] = current["span"]
                    break
                parent = spans.get(current["parent"])
                if parent is None or not parent["start"] <= current["start"] <= current["end"] <= parent["end"]:
                    diagnostic_parents[current["span"]] = None
                    break
                trail.append(current)
                current = parent
            nearest = diagnostic_parents[current["span"]]
            for child in reversed(trail):
                if nearest is not None and child["operation"] == "invoke_agent":
                    nearest = child["span"]
                diagnostic_parents[child["span"]] = nearest
            return _hash("span", trace, nearest, "invoke") if nearest is not None else None

        def event(root: dict, span: dict, kind: str, metrics: dict, *, group_day: str | None = None) -> dict:
            result = {
                "event_key": _hash("span", trace, span["span"], kind),
                "group_key": group_key, "group_day": group_day or root["day"], "day": span["day"],
                "project": project, "model": span["model"] if kind == "chat" else None,
                "session_key": root["session_key"], "skill": None, "kind": kind,
                "metrics": {key: metrics.get(key) for key in KINDS[kind]},
            }
            if diagnostics is not None and kind == "chat":
                diagnostics["chats"].append({**result, "start": span["start"].isoformat(timespec="microseconds"),
                    "end": span["end"].isoformat(timespec="microseconds"), "invocation": diagnostic_invocation(root, span)})
            return result

        def project_activity(root, span):
            if diagnostics is None:
                return
            common = {"project": project, "session_key": root["session_key"],
                      "invocation": diagnostic_invocation(root, span),
                      "start": span["start"].isoformat(timespec="microseconds"), "end": span["end"].isoformat(timespec="microseconds"),
                      "duration_ms": (span["end"] - span["start"]) // timedelta(milliseconds=1)}
            if span["operation"] == "invoke_agent":
                diagnostics["agents"].append(common)
            elif span["operation"] == "execute_tool":
                meta = diagnostic_meta.get((trace, span["span"]))
                if meta is not None:
                    diagnostics["tools"].append({**common, **meta})

        def contradictory_linkage():
            # A definite contradiction in the observed sibling topology can
            # invalidate only this retained trace group. Mere missing evidence
            # or deselection must not erase prior observations.
            coverage["incomplete_traces"] += 1
            coverage["contradictory_linkage_traces"] += 1
            excluded.add(group_key)

        if roots and any((trace, agent["parent"]) in interactions for agent in invocations):
            # A real parentless invocation and an interaction-parented agent
            # cannot form the supported sibling-only topology or a complete
            # single-root tree. Do not retain a previously admitted group.
            contradictory_linkage()
            continue

        if not roots and invocations:
            # VS Code can start multiple sibling agents from the same
            # short-lived UI interaction. That interaction supplies causal
            # linkage, not the duration of an agent invocation. Require the
            # actual recognized parent and explicit scope on every invocation;
            # an absent parent or arbitrary tagged wrapper is not enough.
            parents = {root["parent"] for root in invocations}
            # Validate all present tagged edges, including excluded children.
            # The short untagged interaction is causal evidence, not a span
            # duration envelope. Missing edges remain unknown, not inferred.
            invalid = any(
                span["parent"] in spans and not (
                    spans[span["parent"]]["start"] <= span["start"]
                    <= span["end"] <= spans[span["parent"]]["end"]
                )
                for span in spans.values()
            )
            # Walk observed parent pointers once per node, without recursion
            # or following absent parents. No ancestry-based admission.
            finished = set()
            for span_id in spans:
                trail = set()
                current = span_id
                while current in spans and current not in finished:
                    if current in trail:
                        invalid = True
                        break
                    trail.add(current)
                    current = spans[current]["parent"]
                finished.update(trail)
                if invalid:
                    break
            if invalid:
                contradictory_linkage()
                continue
            if len(parents) != 1:
                # Different parent IDs without a recognized interaction may
                # be an incomplete nested invocation tree after file rotation.
                # Absence alone cannot revoke previously admitted history.
                if any((trace, parent) in interactions for parent in parents):
                    contradictory_linkage()
                else:
                    coverage["incomplete_traces"] += 1
                continue
            parent_id = next(iter(parents))
            interval = interactions.get((trace, parent_id))
            if interval is not None and any(root["start"] < interval[0] for root in invocations):
                contradictory_linkage()
                continue
            if interval is None or any(set(root["repos"]) != repos for root in invocations):
                coverage["incomplete_traces"] += 1
                continue
            by_id = {root["span"]: root for root in invocations}
            leaves = []
            partial = False
            for span in spans.values():
                if span["span"] in by_id:
                    continue
                parent = by_id.get(span["parent"])
                if parent is None:
                    partial = True
                    if span["operation"] == "chat":
                        coverage["unlinked_chat_spans"] += 1
                    continue
                if span["operation"] == "chat":
                    leaves.append((parent, span))
            if not leaves:
                coverage["incomplete_traces"] += 1
                continue
            if partial:
                coverage["partial_linkage_traces"] += 1
            # One stable trace-level group preserves mixed-scope invalidation
            # and replay identities even when later siblings arrive. Anchor
            # retention to the interaction day, not a changing earliest agent.
            day = interval[0].date().isoformat()
            output.extend(event(parent, leaf, "chat", leaf["metrics"], group_day=day)
                          for parent, leaf in leaves)
            if diagnostics is not None:
                for root in invocations:
                    project_activity(root, root)
                for span in spans.values():
                    parent = by_id.get(span["parent"])
                    if parent is not None and span["operation"] == "execute_tool":
                        project_activity(parent, span)
            coverage["partial_parent_traces"] += 1
            coverage["accepted_traces"] += 1
            continue

        if len(roots) != 1:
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
        output.append(event(root, root, "aggregate", root["metrics"]))
        output.append(event(root, root, "root_aiu", {"nano_aiu": root["aiu"]}))
        output.extend(event(root, span, "chat", span["metrics"])
                      for span in spans.values() if span["operation"] == "chat")
        if diagnostics is not None:
            for span in spans.values():
                # Require containment on every edge for diagnostic activity.
                if span["operation"] in {"execute_tool", "invoke_agent"} and diagnostic_invocation(root, span) is not None:
                    project_activity(root, span)
        coverage["accepted_traces"] += 1
    coverage["admitted_chat_spans"] = sum(event["kind"] == "chat" for event in output)
    coverage["excluded_chat_spans"] = coverage["observed_chat_spans"] - coverage["admitted_chat_spans"]
    return output, coverage, excluded


def compare_chat_usage(streams, selected: str) -> dict:
    traces, interactions, coverage, _ = _read_spans(streams, comparison=True)
    metrics = ("model_requests", "model_duration_ms", *TOKEN_KEYS)
    buckets = {key: {"requests": 0, "metrics": {
        metric: {"total": None, "known": 0, "missing": 0} for metric in metrics}}
        for key in ("selected_project", "other", "unattributed")}
    for trace, spans in traces.items():
        repos = {repo for span in spans.values() for repo in span["repos"]}
        scope = next(iter(repos)) if len(repos) == 1 else None
        proved = {}

        def scoped(span):
            trail = {}
            invocation = False
            current = span
            while current["span"] not in proved and current["span"] not in trail:
                explicit_scope = current["operation"] == "invoke_agent" and scope in current["repos"]
                trail[current["span"]] = explicit_scope
                parent_id = current["parent"]
                if parent_id is None:
                    valid = True
                    break
                parent = spans.get(parent_id)
                if parent is None:
                    interaction = interactions.get((trace, parent_id))
                    valid = interaction is not None and explicit_scope and interaction[0] <= current["start_ns"]
                    break
                if current["start_ns"] < parent["start_ns"]:
                    valid = False
                    break
                current = parent
            else:
                valid, invocation = proved.get(current["span"], (False, False))
            for key in reversed(trail):
                invocation |= trail[key]
                proved[key] = valid, invocation
            return proved[span["span"]] == (True, True)

        for span in spans.values():
            if span["operation"] != "chat":
                continue
            key = "unattributed"
            if scope is not None and scoped(span):
                key = "selected_project" if scope == selected else "other"
            bucket = buckets[key]
            bucket["requests"] += 1
            for name, row in bucket["metrics"].items():
                value = span["metrics"][name]
                if value is None:
                    row["missing"] += 1
                else:
                    row["known"] += 1
                    row["total"] = value if row["total"] is None else row["total"] + value
    return {"buckets": buckets, "stored": False, "coverage": {key: coverage[key] for key in (
        "spans", "replayed_spans", "nonspan_records", "interaction_records", "partial_lines",
        "unavailable_metric_values")}}
