"""Read-only, metadata-only reporting for the local Copilot session store."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class SessionStoreError(ValueError):
    """A safe, user-facing local session-store error."""


MAX_QUERY_SECONDS = 0.85
DEFAULT_TRIPWIRE = {"maxInputTokensPerCall": 90000, "maxHeavyModelTurns": 25}


def _owned_regular_file(path: Path) -> bool:
    try:
        absolute = Path(os.path.abspath(path.expanduser()))
        if any(part.is_symlink() for part in (absolute, *absolute.parents)):
            return False
        info = absolute.stat(follow_symlinks=False)
        parent = absolute.parent.stat(follow_symlinks=False)
        getuid = getattr(os, "getuid", None)
        if getuid is None:
            profile = Path.home().resolve(strict=True)
            owned = absolute.resolve(strict=True).is_relative_to(profile)
        else:
            uid = getuid()
            owned = info.st_uid == uid and parent.st_uid == uid
        return (
            stat.S_ISREG(info.st_mode)
            and owned
            and stat.S_ISDIR(parent.st_mode)
        )
    except (OSError, ValueError):
        return False


def _resolve_database(db_path: str | os.PathLike[str] | None) -> Path:
    if db_path is not None:
        selected = Path(db_path).expanduser()
        if not _owned_regular_file(selected):
            raise SessionStoreError("Session store is unavailable or not owned by the current user")
        return Path(os.path.abspath(selected))

    local = Path.home() / ".copilot" / "session-store.db"
    if local.exists() or local.is_symlink():
        if not _owned_regular_file(local):
            raise SessionStoreError("Session store is unavailable or not owned by the current user")
        return Path(os.path.abspath(local))

    windows_users = Path("/mnt/c/Users")
    candidates = []
    try:
        for profile in windows_users.iterdir():
            candidate = profile / ".copilot" / "session-store.db"
            if _owned_regular_file(candidate):
                candidates.append(Path(os.path.abspath(candidate)))
    except OSError:
        pass
    if len(candidates) != 1:
        raise SessionStoreError("Session store is unavailable or the WSL user profile is ambiguous")
    return candidates[0]


def _connect(db_path: str | os.PathLike[str] | None) -> sqlite3.Connection:
    database = _resolve_database(db_path)
    try:
        connection = sqlite3.connect(
            database.as_uri() + "?mode=ro", uri=True, timeout=0.05,
        )
        connection.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + MAX_QUERY_SECONDS
        connection.set_progress_handler(
            lambda: int(time.monotonic() > deadline), 1000,
        )
        return connection
    except (OSError, sqlite3.Error) as exc:
        raise SessionStoreError("Session store could not be opened read-only") from exc


def load_registry(root: str | os.PathLike[str]) -> dict[str, Any]:
    project = Path(root).resolve()
    source_registry = Path(__file__).resolve().parents[4] / "config" / "ai-model-tiers.json"
    for candidate in (
        project / ".github" / "ai-model-tiers.json",
        project / "config" / "ai-model-tiers.json",
        source_registry,
    ):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            registry = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(registry, dict) and registry.get("schemaVersion") == 1:
            return registry
    raise SessionStoreError("Model-tier registry is unavailable or invalid")


def _registry_models(registry: dict[str, Any]) -> tuple[str, str, set[str], set[str]]:
    try:
        tiers = registry["tiers"]
        fast = tiers["fast_exec"]
        review = tiers["review"]
        architect = tiers["architect"]
        fast_model = fast["model"] if isinstance(fast, dict) else fast
        review_model = review["model"] if isinstance(review, dict) else review
        architect_model = architect["model"]
        architects = {architect_model, *architect.get("candidates", [])}
        if not all(isinstance(item, str) and item for item in
                   (fast_model, review_model, *architects)):
            raise TypeError
    except (KeyError, TypeError, AttributeError) as exc:
        raise SessionStoreError("Model-tier registry is invalid") from exc
    return (
        fast_model.lower(),
        review_model.lower(),
        {item.lower() for item in architects},
        {fast_model.lower(), review_model.lower(), *(item.lower() for item in architects)},
    )


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= 0 else None


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _heavy_models(registry: dict[str, Any]) -> set[str]:
    _, review, architects, _ = _registry_models(registry)
    return {review, *architects}


def session_warning(
    root: str | os.PathLike[str],
    registry: dict[str, Any] | None,
    db_path: str | os.PathLike[str] | None = None,
    latest_session_only: bool = False,
) -> dict[str, Any]:
    try:
        registry = registry or load_registry(root)
        heavy = _heavy_models(registry)
        tripwire = registry.get("sessionTripwire", DEFAULT_TRIPWIRE)
        max_input_limit = _int(tripwire.get("maxInputTokensPerCall")) if isinstance(tripwire, dict) else None
        heavy_limit = _int(tripwire.get("maxHeavyModelTurns")) if isinstance(tripwire, dict) else None
        thresholds = {
            "maxInputTokensPerCall": max_input_limit or DEFAULT_TRIPWIRE["maxInputTokensPerCall"],
            "maxHeavyModelTurns": heavy_limit or DEFAULT_TRIPWIRE["maxHeavyModelTurns"],
        }
        workspace = str(Path(root).resolve())
        placeholders = ",".join("?" for _ in heavy)
        if latest_session_only:
            query = (
                "SELECT e.session_id, MAX(e.input_tokens), "
                f"SUM(CASE WHEN lower(e.model) IN ({placeholders}) THEN 1 ELSE 0 END), "
                "MAX(e.id) FROM assistant_usage_events e "
                "JOIN sessions s ON s.id=e.session_id WHERE s.cwd=? "
                "GROUP BY e.session_id ORDER BY MAX(e.id) DESC LIMIT 1"
            )
            params = (*sorted(heavy), workspace)
        else:
            query = (
                "SELECT MAX(e.input_tokens), "
                f"SUM(CASE WHEN lower(e.model) IN ({placeholders}) THEN 1 ELSE 0 END) "
                "FROM assistant_usage_events e "
                "JOIN sessions s ON s.id=e.session_id WHERE s.cwd=?"
            )
            params = (*sorted(heavy), workspace)
        with closing(_connect(db_path)) as connection:
            try:
                row = connection.execute(query, params).fetchone()
                scope = "latest-workspace-session" if latest_session_only else "workspace-aggregate"
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                missing_sessions = "no such table: sessions" in message
                missing_id = "no such column: e.id" in message or "no such column: id" in message
                if not latest_session_only or not (missing_sessions or missing_id):
                    raise
                if missing_sessions:
                    fallback_from = "assistant_usage_events e"
                    fallback_where = ""
                    fallback_params: tuple[Any, ...] = ()
                    scope = "latest-observed-session"
                else:
                    fallback_from = "assistant_usage_events e JOIN sessions s ON s.id=e.session_id"
                    fallback_where = " WHERE s.cwd=?"
                    fallback_params = (workspace,)
                    scope = "latest-workspace-session"
                fallback = (
                    "SELECT e.session_id, MAX(e.input_tokens), "
                    f"SUM(CASE WHEN lower(e.model) IN ({placeholders}) THEN 1 ELSE 0 END), "
                    "MAX(e.created_at) FROM " + fallback_from + fallback_where
                    + " GROUP BY e.session_id ORDER BY MAX(e.created_at) DESC LIMIT 1"
                )
                try:
                    row = connection.execute(fallback, (*sorted(heavy), *fallback_params)).fetchone()
                except sqlite3.OperationalError as fallback_error:
                    if "no such column" not in str(fallback_error).lower():
                        raise
                    fallback = (
                        "SELECT e.session_id, MAX(e.input_tokens), "
                        f"SUM(CASE WHEN lower(e.model) IN ({placeholders}) THEN 1 ELSE 0 END) "
                        "FROM " + fallback_from + fallback_where
                        + " GROUP BY e.session_id ORDER BY MAX(e.rowid) DESC LIMIT 1"
                    )
                    row = connection.execute(fallback, (*sorted(heavy), *fallback_params)).fetchone()
            if latest_session_only:
                max_input, turns = (row[1], row[2]) if row else (0, 0)
            else:
                max_input, turns = row if row else (0, 0)
        maximum, heavy_turns = _int(max_input) or 0, _int(turns) or 0
        warning = (
            maximum > thresholds["maxInputTokensPerCall"]
            or heavy_turns > thresholds["maxHeavyModelTurns"]
        )
        return {
            "status": "warn" if warning else "ok",
            "scope": scope,
            "maxInputTokensPerCall": maximum,
            "heavyModelTurns": heavy_turns,
            "thresholds": thresholds,
        }
    except (OSError, sqlite3.Error, SessionStoreError, KeyError, TypeError):
        return {"status": "unavailable"}


def _period_metrics(
    rows: list[dict[str, Any]], start: datetime, end: datetime,
    model_tiers: dict[str, str],
) -> dict[str, Any]:
    totals: dict[str, dict[str, Any]] = {
        tier: {"calls": 0, "aiu_nano": 0, "aiu_calls": 0}
        for tier in ("fast_exec", "review", "architect", "other")
    }
    input_tokens = cache_tokens = 0
    complete_cache_data = True
    session_aiu: dict[str, int] = {}
    session_aiu_calls: dict[str, int] = {}
    session_calls: dict[str, int] = {}
    session_cache: dict[str, list[int]] = {}
    session_cache_complete: dict[str, bool] = {}
    for row in rows:
        stamp = row["timestamp"]
        if stamp is None or not start <= stamp <= end:
            continue
        tier = model_tiers.get(row["model"].lower(), "other")
        bucket = totals[tier]
        bucket["calls"] += 1
        session_id = row["session_id"]
        session_calls[session_id] = session_calls.get(session_id, 0) + 1
        session_cache.setdefault(session_id, [0, 0])
        session_cache_complete.setdefault(session_id, True)
        if row["input_tokens"] is None or row["cache_read_tokens"] is None:
            complete_cache_data = False
            session_cache_complete[session_id] = False
        else:
            input_tokens += row["input_tokens"]
            cache_tokens += row["cache_read_tokens"]
            session_cache[session_id][0] += row["input_tokens"]
            session_cache[session_id][1] += row["cache_read_tokens"]
        if row["total_nano_aiu"] is not None:
            bucket["aiu_nano"] += row["total_nano_aiu"]
            bucket["aiu_calls"] += 1
            session_aiu[session_id] = session_aiu.get(session_id, 0) + row["total_nano_aiu"]
            session_aiu_calls[session_id] = session_aiu_calls.get(session_id, 0) + 1
    models = {
        tier: {
            "calls": value["calls"],
            "aiu": (
                round(value["aiu_nano"] / 1_000_000_000, 6)
                if value["calls"] and value["aiu_calls"] == value["calls"] else None
            ),
        }
        for tier, value in totals.items()
    }
    return {
        "calls": sum(value["calls"] for value in totals.values()),
        "aiu": (
            round(sum(value["aiu_nano"] for value in totals.values()) / 1_000_000_000, 6)
            if sum(value["aiu_calls"] for value in totals.values())
            == sum(value["calls"] for value in totals.values()) and sum(value["calls"] for value in totals.values())
            else None
        ),
        "models": models,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_tokens,
        "cache_hit_percent": (
            round(cache_tokens * 100 / input_tokens, 2)
            if complete_cache_data and input_tokens else None
        ),
        "session_aiu_nano": session_aiu,
        "session_aiu_calls": session_aiu_calls,
        "session_calls": session_calls,
        "session_cache": session_cache,
        "session_cache_complete": session_cache_complete,
    }


def analyze_session_store(
    root: str | os.PathLike[str],
    registry: dict[str, Any],
    db_path: str | os.PathLike[str] | None = None,
    days: int = 30,
    all_workspaces: bool = False,
) -> dict[str, Any]:
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        raise SessionStoreError("Days must be a whole number from 1 through 365")
    fast_model, review_model, architect_models, _ = _registry_models(registry)
    model_tiers = {fast_model: "fast_exec", review_model: "review"}
    model_tiers.update({model: "architect" for model in architect_models})
    project = Path(root).resolve()
    now = datetime.now(timezone.utc)
    event_cutoff = now - timedelta(days=max(days, 30))
    flag_cutoff = now - timedelta(days=days)
    try:
        with closing(_connect(db_path)) as connection:
            session_query = "SELECT id, cwd, repository, created_at FROM sessions"
            session_params: tuple[Any, ...] = ()
            if not all_workspaces:
                session_query += " WHERE cwd=?"
                session_params = (str(project),)
            sessions = {
                str(row[0]): {"cwd": row[1], "repository": row[2], "created_at": row[3]}
                for row in connection.execute(session_query, session_params)
            }
            if not sessions:
                event_rows: list[tuple[Any, ...]] = []
            else:
                event_query = (
                    "SELECT e.id, e.session_id, e.turn_index, e.agent_id, e.parent_tool_call_id, "
                    "e.model, e.input_tokens, e.output_tokens, e.cache_read_tokens, "
                    "e.cache_write_tokens, e.total_nano_aiu, e.created_at "
                    "FROM assistant_usage_events e JOIN sessions s ON s.id=e.session_id "
                    "WHERE julianday(e.created_at)>=julianday(?) "
                )
                params: list[Any] = [event_cutoff.isoformat()]
                if not all_workspaces:
                    event_query += "AND s.cwd=? "
                    params.append(str(project))
                event_query += "ORDER BY e.session_id, e.created_at, e.id"
                event_rows = list(connection.execute(event_query, params))
            active_sessions = {str(row[1]) for row in event_rows}
            checkpoint_query = (
                "SELECT c.session_id, c.checkpoint_number FROM checkpoints c "
                "JOIN sessions s ON s.id=c.session_id"
            )
            ref_query = (
                "SELECT r.session_id, r.ref_type, r.ref_value FROM session_refs r "
                "JOIN sessions s ON s.id=r.session_id WHERE r.ref_type='pr'"
            )
            checkpoint_scope = "" if all_workspaces else " WHERE s.cwd=?"
            ref_scope = "" if all_workspaces else " AND s.cwd=?"
            scope_params: tuple[Any, ...] = () if all_workspaces else (str(project),)
            checkpoints = [
                (str(session_id), checkpoint_number)
                for session_id, checkpoint_number in connection.execute(
                    checkpoint_query + checkpoint_scope, scope_params
                )
                if str(session_id) in active_sessions
            ]
            refs: dict[str, set[tuple[str, str]]] = {}
            for session_id, _, value in connection.execute(ref_query + ref_scope, scope_params):
                key = str(session_id)
                if key in active_sessions and isinstance(value, (str, int)):
                    repository = sessions[key]["repository"]
                    if not isinstance(repository, str) or not repository.strip():
                        repository = sessions[key]["cwd"]
                    if not isinstance(repository, str) or not repository.strip():
                        repository = f"session:{key}"
                    refs.setdefault(key, set()).add((repository.strip().casefold(), str(value)))
    except (OSError, sqlite3.Error) as exc:
        raise SessionStoreError("Session store is unavailable or its metadata schema is unsupported") from exc

    rows: list[dict[str, Any]] = []
    for item in event_rows:
        stamp = _timestamp(item[11])
        rows.append({
            "id": item[0],
            "session_id": str(item[1]),
            "turn_index": _int(item[2]),
            "agent_id": item[3],
            "parent_tool_call_id": item[4],
            "model": item[5] if isinstance(item[5], str) else "",
            "input_tokens": _int(item[6]),
            "output_tokens": _int(item[7]),
            "cache_read_tokens": _int(item[8]),
            "cache_write_tokens": _int(item[9]),
            "total_nano_aiu": _int(item[10]),
            "timestamp": stamp,
        })

    recent_rows = [row for row in rows if row["timestamp"] and row["timestamp"] >= flag_cutoff]
    recent_sessions = {row["session_id"] for row in recent_rows}
    primary_turns: dict[str, set[int]] = {}
    actual_aiu: dict[str, int] = {}
    actual_aiu_complete: dict[str, bool] = {}
    cache_busts: list[float] = []
    previous_by_session: dict[str, dict[str, Any]] = {}
    subagent_aiu_nano: list[int] = []
    subagent_aiu_unknown_calls = 0
    max_input: dict[str, int] = {}
    for row in recent_rows:
        session_id = row["session_id"]
        model = row["model"].lower()
        primary = row["agent_id"] is None and row["parent_tool_call_id"] is None
        if model in architect_models and primary:
            if row["turn_index"] is not None:
                primary_turns.setdefault(session_id, set()).add(row["turn_index"])
            if row["total_nano_aiu"] is not None:
                actual_aiu[session_id] = actual_aiu.get(session_id, 0) + row["total_nano_aiu"]
                actual_aiu_complete.setdefault(session_id, True)
            else:
                actual_aiu_complete[session_id] = False
        if row["input_tokens"] is not None:
            max_input[session_id] = max(max_input.get(session_id, 0), row["input_tokens"])
        if not primary:
            if row["total_nano_aiu"] is None:
                subagent_aiu_unknown_calls += 1
            else:
                subagent_aiu_nano.append(row["total_nano_aiu"])
            continue
        previous = previous_by_session.get(session_id)
        if (
            previous and previous["model"] and model and previous["model"].lower() != model
            and row["input_tokens"] is not None and row["input_tokens"] > 30000
            and row["cache_read_tokens"] is not None
        ):
            ratio = row["cache_read_tokens"] / row["input_tokens"]
            if ratio < 0.30:
                cache_busts.append(ratio * 100)
        previous_by_session[session_id] = row

    context_sessions = set()
    checkpoints_by_session: dict[str, int] = {}
    for session_id, _ in checkpoints:
        checkpoints_by_session[session_id] = checkpoints_by_session.get(session_id, 0) + 1
    for session_id in recent_sessions:
        if (
            session_id not in refs
            and (max_input.get(session_id, 0) > 80000 or checkpoints_by_session.get(session_id, 0) >= 2)
        ):
            context_sessions.add(session_id)

    flags = []
    wrong_tier_sessions = [
        (session_id, count) for session_id, turns in primary_turns.items()
        if (count := len(turns)) > 12
    ]
    if wrong_tier_sessions:
        turn_count = sum(count for _, count in wrong_tier_sessions)
        actual_known = all(actual_aiu_complete.get(session_id, False) for session_id, _ in wrong_tier_sessions)
        spent = sum(actual_aiu.get(session_id, 0) for session_id, _ in wrong_tier_sessions)
        flags.append({
            "code": "WRONG_TIER_EXEC",
            "sessions": len(wrong_tier_sessions),
            "primary_turns": turn_count,
            "tool_execution_turns": None,
            "actual_architect_aiu": round(spent / 1_000_000_000, 6) if actual_known else None,
            "avoided_aiu": None,
            "message": (
                f"{turn_count} architect-tier primary turns across {len(wrong_tier_sessions)} session(s) (heuristic); "
                + (
                    f"{spent / 1_000_000_000:.6f} actual AIU"
                    if actual_known else "actual AIU unavailable/incomplete"
                )
                + "; avoided AIU unavailable without a fast_exec rate"
            ),
        })
    if cache_busts:
        flags.append({
            "code": "CACHE_BUST",
            "calls": len(cache_busts),
            "lowest_cache_hit_percent": round(min(cache_busts), 2),
            "message": f"{len(cache_busts)} primary model switch(es) had under 30% cache hits on input above 30k",
        })
    if context_sessions:
        flags.append({
            "code": "CONTEXT_BLOAT",
            "sessions": len(context_sessions),
            "message": f"{len(context_sessions)} session(s) exceeded the context/compaction threshold without a linked PR",
        })
    drifting = [value for value in subagent_aiu_nano if value > 1_000_000_000]
    if drifting:
        flags.append({
            "code": "SUBAGENT_DRIFT",
            "calls": len(drifting),
            "max_aiu_per_call": round(max(drifting) / 1_000_000_000, 6),
            "message": f"{len(drifting)} subagent call(s) exceeded 1.0 AIU; review `forge setup --apply`",
        })

    periods: dict[str, dict[str, Any]] = {}
    for period_days in (7, 30):
        start = now - timedelta(days=period_days)
        metrics = _period_metrics(rows, start, now, model_tiers)
        session_costs = metrics.pop("session_aiu_nano")
        session_aiu_calls = metrics.pop("session_aiu_calls")
        session_calls = metrics.pop("session_calls")
        session_cache = metrics.pop("session_cache")
        session_cache_complete = metrics.pop("session_cache_complete")
        pr_sessions: dict[tuple[str, str], set[str]] = {}
        linked_sessions: set[str] = set()
        ambiguous_sessions: set[str] = set()
        for session_id, pr_refs in refs.items():
            if session_id not in session_calls:
                continue
            linked_sessions.add(session_id)
            if len(pr_refs) > 1:
                ambiguous_sessions.add(session_id)
            for repository, pr in pr_refs:
                pr_sessions.setdefault((repository, pr), set()).add(session_id)
        pr_cache_input = sum(session_cache[item][0] for item in linked_sessions)
        pr_cache_read = sum(session_cache[item][1] for item in linked_sessions)
        # A PR with any ambiguous or incompletely measured session has no full
        # attributable cost. Exclude that PR rather than double-count or undercount.
        pr_aiu_values = [
            sum(session_costs[item] for item in sessions_for_pr)
            for sessions_for_pr in pr_sessions.values()
            if not sessions_for_pr.intersection(ambiguous_sessions)
            and all(session_aiu_calls.get(item, 0) == session_calls[item] for item in sessions_for_pr)
        ]
        periods[f"{period_days}d"] = {
            **metrics,
            "pr_count": len(pr_sessions),
            "attributed_pr_count": len(pr_aiu_values),
            "unattributed_pr_count": len(pr_sessions) - len(pr_aiu_values),
            "ambiguous_session_count": len(ambiguous_sessions),
            "aiu_per_pr": (
                round(sum(pr_aiu_values) / len(pr_aiu_values) / 1_000_000_000, 6)
                if pr_aiu_values else None
            ),
            "pr_cache_hit_percent": (
                round(pr_cache_read * 100 / pr_cache_input, 2)
                if pr_cache_input and all(session_cache_complete.get(item, False) for item in linked_sessions)
                else None
            ),
        }

    return {
        "status": "ok",
        "scope": "all-workspaces" if all_workspaces else "workspace",
        "days": days,
        "flags": flags,
        "tool_execution_turns": None,
        "subagent_aiu_unknown_calls": subagent_aiu_unknown_calls,
        "periods": periods,
    }



# Lightweight status-bar projection. Provider data remains in the native store.
# The one-cent/Credit and nano-AIU scale were checked on 381 comparable native
# Source records on 2026-12-29; this is a dollar-equivalent, not an invoice.
MAX_SUMMARY_ROWS = 10_000
MAX_SUMMARY_MODELS = 6
SUMMARY_FIELDS = ("input", "output", "cache_read", "cache_write", "nano_aiu")


def _summary_model(value: Any) -> str:
    # Only public model identifier shapes, not arbitrary store text or role names.
    import re
    if isinstance(value, str) and len(value) <= 48:
        label = value.lower()
        if re.fullmatch(
            r"(?:gpt-[0-9]+(?:\.[0-9]+)?-(?:sol|luna|terra|astra|nano|codex)|"
            r"claude-(?:sonnet|opus|haiku|fable)-[0-9]+(?:\.[0-9]+)?|"
            r"gemini-[0-9]+(?:\.[0-9]+)?-(?:carbon|pro|flash))", label,
        ):
            return label
    return "unknown"


def _summary_count(value: Any) -> int | None:
    # SQLite may contain invalid affinities; never coerce strings/floats to counts.
    return value if type(value) is int and value >= 0 else None


def _summary_bucket() -> dict:
    return {"calls": 0, **{field: {"sum": 0, "known": 0} for field in SUMMARY_FIELDS}}


def _summary_add(bucket: dict, values: tuple) -> None:
    bucket["calls"] += 1
    inp, out, read, write, nano = map(_summary_count, values)
    # Cache counters are subsets of input, not extra tokens. Refuse inconsistent
    # counters rather than presenting a made-up hit ratio.
    if inp is None or read is not None and read > inp:
        read = None
    if inp is None or write is not None and write > inp:
        write = None
    if read is not None and write is not None and read + write > inp:
        read = write = None
    for field, value in zip(SUMMARY_FIELDS, (inp, out, read, write, nano)):
        if value is not None:
            bucket[field]["sum"] += value
            bucket[field]["known"] += 1


def _summary_merge(left: dict, right: dict) -> None:
    left["calls"] += right["calls"]
    for field in SUMMARY_FIELDS:
        for key in ("sum", "known"):
            left[field][key] += right[field][key]


def _summary_finish(bucket: dict) -> dict:
    calls = bucket["calls"]
    fields = {
        key: {"value": item["sum"] if item["known"] else None,
              "known": item["known"], "missing": calls - item["known"]}
        for key, item in bucket.items() if key != "calls"
    }
    inp, out, read, nano = (fields[key] for key in ("input", "output", "cache_read", "nano_aiu"))
    return {
        "calls": calls, **fields,
        "tokens": (inp["value"] or 0) + (out["value"] or 0)
        if inp["known"] or out["known"] else None,
        "tokensComplete": bool(calls and inp["known"] == out["known"] == calls),
        "usdEquivalent": round(nano["value"] / 100_000_000_000, 11)
        if nano["value"] is not None else None,
        "cacheHitPercent": round(read["value"] * 100 / inp["value"], 2)
        if calls and read["known"] == inp["known"] == calls and inp["value"] else None,
    }


def _today_interval(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise SessionStoreError("Expected an aware observation time")
    local = now.astimezone()
    # Interpret midnight in the host's local timezone at midnight, not using
    # today's current fixed offset (which is wrong on DST transition days).
    midnight = datetime.combine(local.date(), datetime.min.time()).astimezone()
    return midnight, local


def today_summary(
    root: str | os.PathLike[str],
    db_path: str | os.PathLike[str] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Bounded exact-workspace, metadata-only aggregate for the editor status bar."""
    start, end = _today_interval(now)
    cutoff, through = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    try:
        with closing(_connect(db_path)) as connection:
            records = connection.execute(
                "SELECT e.id, e.session_id, e.model, e.input_tokens, e.output_tokens, "
                "e.cache_read_tokens, e.cache_write_tokens, e.total_nano_aiu, e.created_at "
                "FROM assistant_usage_events e JOIN sessions s ON s.id=e.session_id "
                "WHERE s.cwd=? AND julianday(e.created_at)>=julianday(?) "
                "AND julianday(e.created_at)<=julianday(?) LIMIT ?",
                (str(Path(root).resolve()), cutoff.isoformat(), through.isoformat(), MAX_SUMMARY_ROWS + 1),
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise SessionStoreError("Session store unavailable or metadata schema unsupported") from exc
    if len(records) > MAX_SUMMARY_ROWS:
        raise SessionStoreError("Today summary exceeds its bounded observation limit")

    total = _summary_bucket()
    models: dict[str, dict] = {}
    latest_time = None
    latest_ids: set = set()
    observed = []
    seen = set()

    for event_id, session_id, model, inp, out, read, write, nano, created in records:
        stamp = _timestamp(created)
        if stamp is None or not cutoff <= stamp < through:
            continue
        if type(event_id) is not int or event_id in seen:
            raise SessionStoreError("Ambiguous usage event identity")
        seen.add(event_id)
        values = (inp, out, read, write, nano)
        _summary_add(total, values)
        label = _summary_model(model)
        _summary_add(models.setdefault(label, _summary_bucket()), values)
        # Session identifiers are transient only, never emitted.
        identity = session_id if type(session_id) in (str, int) and session_id != "" else None
        observed.append((identity, values))
        if latest_time is None or stamp > latest_time:
            latest_time, latest_ids = stamp, {identity}
        elif stamp == latest_time:
            latest_ids.add(identity)

    latest = None
    if len(latest_ids) == 1 and None not in latest_ids:
        selected = next(iter(latest_ids))
        bucket = _summary_bucket()
        for identity, values in observed:
            if identity == selected:
                _summary_add(bucket, values)
        latest = _summary_finish(bucket)

    ranked = sorted(models.items(), key=lambda pair: (-pair[1]["nano_aiu"]["sum"], pair[0]))
    model_rows = [{"model": label, **_summary_finish(bucket)}
                  for label, bucket in ranked[:MAX_SUMMARY_MODELS]]
    if len(ranked) > MAX_SUMMARY_MODELS:
        other = _summary_bucket()
        for _, bucket in ranked[MAX_SUMMARY_MODELS:]:
            _summary_merge(other, bucket)
        model_rows.append({"model": "other models", **_summary_finish(other)})

    return {
        "schemaVersion": 1,
        "status": "ok" if total["calls"] else "no-observations",
        "scope": "exact-workspace",
        "period": "today",
        "start": start.isoformat(),
        "through": end.isoformat(),
        "timezone": end.tzname() or "local",
        "totals": _summary_finish(total),
        "models": model_rows,
        "latestSessionToday": latest,
    }


def _percent(value: Any) -> str:
    return "unknown" if value is None else f"{value:.2f}%"


def format_usage_report(report: dict[str, Any]) -> str:
    lines = [
        "Copilot Usage & Cost Flags · " + str(report.get("scope", "workspace")),
        "Active flags:",
    ]
    flags = report.get("flags", [])
    if not flags:
        lines.append("  None")
    else:
        for flag in flags:
            if isinstance(flag, dict) and isinstance(flag.get("message"), str):
                lines.append("  " + flag["code"] + ": " + flag["message"])
    lines.append("Tool-execution turns: unavailable (native session/turn join not verified)")
    if unknown := report.get("subagent_aiu_unknown_calls", 0):
        lines.append(f"Subagent AIU unavailable: {unknown} call(s)")
    periods = report.get("periods", {})
    for key in ("7d", "30d"):
        period = periods.get(key, {})
        models = period.get("models", {})
        breakdown = ", ".join(
            f"{tier} {value.get('calls', 0)} calls/{value.get('aiu') if value.get('aiu') is not None else 'unknown'} AIU"
            for tier, value in models.items()
        )
        lines.append(f"{key} model tiers: {breakdown or 'no observed calls'}")
        lines.append(f"{key} cache hit: {_percent(period.get('cache_hit_percent'))}")
    lines.append("PR efficiency (observed costs):")
    for key in ("7d", "30d"):
        period = periods.get(key, {})
        aiu = period.get("aiu_per_pr")
        lines.append(
            f"  {key}: {period.get('pr_count', 0)} linked PRs, "
            f"{period.get('attributed_pr_count', 0)} cost-attributed, "
            f"{aiu if aiu is not None else 'unknown'} AIU/attributed PR, "
            f"{period.get('unattributed_pr_count', 0)} unattributed PRs, "
            f"{period.get('ambiguous_session_count', 0)} multi-PR sessions; "
            f"{_percent(period.get('pr_cache_hit_percent'))} linked-session cache"
        )
    return "\n".join(lines[:24])


# Issue attribution is deliberately separate from the legacy Agent Host store.
# All hook/native identities are transient until keyed by the local store.
ATTRIBUTION_RETENTION_DAYS = 180
ATTRIBUTION_RETENTION_MONTHS = 24
_RETENTION_FLOOR = "retention_v2_floor"
ATTRIBUTION_MAX_EVENTS = 1_000_000
ATTRIBUTION_PAGE = 8_000
ATTRIBUTION_REPLAY_PAGE = 2_000
ATTRIBUTION_HOOK_LIMIT = 256 * 1024
ATTRIBUTION_DETAIL_LIMIT = 50
ATTRIBUTION_BUSY_SECONDS = 0.15
ATTRIBUTION_REPORT_SECONDS = 15.0
_ATTRIBUTION_HOOK = ".github/hooks/project-forge-usage.local.json"
_ATTRIBUTION_SOURCE = "packages/core/tools/copilot_usage/session_store.py"
_ATTRIBUTION_CONSUMER = "tools/project-forge-copilot-usage/session_store.py"
_ATTRIBUTION_PHASES = {
    "analyze-work-item": "analyze",
    "plan-work-item": "plan",
    "implement-work-item": "implement",
    "review-work-item": "review",
    "unblock": "unblock",
    "deliver": "deliver",
}
_ATTRIBUTION_REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_ATTRIBUTION_COMMAND = re.compile(
    r"(?:/(" + "|".join(_ATTRIBUTION_PHASES) + r")|work on issue)(?:[ \t]+|$)", re.I
)
_ATTRIBUTION_SELECTOR = re.compile(
    r"(?:(?P<repository>" + _ATTRIBUTION_REPO + r")#|#?)(?P<issue>[1-9][0-9]{0,9})"
)


class AttributionError(SessionStoreError):
    """Sanitized error; never include raw paths, payloads or provider identities."""


class AttributionCapacityError(AttributionError):
    """Unexpired observations could not fit without eviction."""


def _attribution_stamp(value: datetime | None = None) -> str:
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def _attribution_require(condition: bool, message: str) -> None:
    if not condition:
        raise AttributionError(message)


def _retention_state(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    _attribution_require(version in (1, 2), "Attribution schema unsupported")
    if version == 1:
        return version, None
    row = db.execute("SELECT value FROM meta WHERE key=?", (_RETENTION_FLOOR,)).fetchone()
    value = row[0] if row else None
    try:
        parsed = datetime.fromisoformat(value)
        valid = parsed.tzinfo is not None and _attribution_stamp(parsed) == value
    except (TypeError, ValueError, OverflowError):
        valid = False
    _attribution_require(valid, "Attribution retention transition unavailable")
    return version, value


def _retention_policy(db, now):
    version, floor = _retention_state(db)
    if version == 1:
        cutoff = _attribution_stamp(now - timedelta(days=ATTRIBUTION_RETENTION_DAYS))
        return {"schemaVersion": 1, "retentionDays": ATTRIBUTION_RETENTION_DAYS}, cutoff, cutoff
    day = _cockpit_months(now.astimezone().date() + timedelta(days=1), ATTRIBUTION_RETENTION_MONTHS)
    cutoff = _attribution_stamp(datetime.combine(day, datetime.min.time()).astimezone())
    effective = max(cutoff, floor)
    return {"schemaVersion": 2, "retentionPolicy": {
        "unit": "calendar-months", "months": ATTRIBUTION_RETENTION_MONTHS,
        "cutoff": cutoff, "historyStart": effective, "transitionFloor": floor,
    }}, cutoff, effective


def _attribution_repo(value: Any, *, allow_slug: bool = False) -> str | None:
    if not isinstance(value, str) or len(value) > 512:
        return None
    value = value.strip()
    if allow_slug and re.fullmatch(_ATTRIBUTION_REPO, value):
        return value.casefold() if not any(part in (".", "..") for part in value.split("/")) else None
    match = re.fullmatch(
        r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
        r"(" + _ATTRIBUTION_REPO + r")(?:/)?", value, re.I
    )
    if not match:
        return None
    repo = match.group(1)
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    return (repo.casefold() if re.fullmatch(_ATTRIBUTION_REPO, repo)
            and not any(part in (".", "..") for part in repo.split("/")) else None)


def _attribution_git(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> str | int:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True,
            text=True, timeout=0.8, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise AttributionError("Local Git identity unavailable") from exc
    _attribution_require(result.returncode in allowed, "Local Git identity check failed")
    return result.returncode if len(allowed) > 1 else result.stdout.strip()


def _attribution_no_symlinks(path: Path) -> None:
    _attribution_require(path.is_absolute(), "Expected a local absolute path")
    _attribution_require(not any(item.is_symlink() for item in (path, *path.parents)),
                         "Symlinked attribution path refused")


def _attribution_workspace(root: Path) -> tuple[Path, str, str]:
    _attribution_require(os.name == "posix" and hasattr(os, "getuid"),
                         "Attribution is not validated for this host")
    root = Path(root).absolute()
    _attribution_no_symlinks(root)
    _attribution_require(root.is_dir() and str(root) == _attribution_git(
        root, "rev-parse", "--show-toplevel"), "Select an exact Forge Git workspace root")
    repo = _attribution_repo(_attribution_git(root, "remote", "get-url", "origin"))
    _attribution_require(repo is not None, "A canonical GitHub origin is required")
    candidates = [relative for relative in (_ATTRIBUTION_SOURCE, _ATTRIBUTION_CONSUMER)
                  if (root / relative).is_file()]
    _attribution_require(len(candidates) == 1, "Expected one mapped Forge usage reader")
    relative = candidates[0]
    module = root / relative
    _attribution_no_symlinks(module)
    _attribution_git(root, "ls-files", "--error-unmatch", "--", relative)
    return root, repo, relative


def _attribution_private_dir(path: Path, *, create: bool, private: bool) -> bool:
    _attribution_no_symlinks(path)
    if not path.exists():
        if not create:
            return False
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    info = path.stat(follow_symlinks=False)
    _attribution_require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                         and not (info.st_mode & (0o077 if private else 0o022)),
                         "Attribution directory is not owner-private or safe")
    return True


def _attribution_local_filesystem(path: Path) -> None:
    # Refuse cross-runtime Windows drives and network-mounted stores. Use the
    # actual Linux mount table rather than guessing from a path prefix.
    _attribution_require(not re.match(r"^/mnt/[A-Za-z](?:/|$)", str(path)),
                         "Attribution requires a local POSIX user filesystem")
    try:
        mount_table = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        candidates = []
        for line in mount_table.splitlines():
            left, sep, right = line.partition(" - ")
            if not sep:
                continue
            fields = left.split()
            mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            if path.is_relative_to(Path(mount)):
                candidates.append((len(Path(mount).parts), right.split()[0]))
        filesystem = max(candidates)[1] if candidates else None
        _attribution_require(filesystem in {"ext2", "ext3", "ext4", "xfs", "btrfs",
                                            "zfs", "tmpfs", "overlay"},
                             "Attribution filesystem is unsupported or not local")
    except (OSError, IndexError, UnicodeError, ValueError) as exc:
        if isinstance(exc, AttributionError):
            raise
        raise AttributionError("Attribution filesystem could not be verified") from None


def _attribution_private_file(path: Path) -> None:
    _attribution_no_symlinks(path)
    info = path.stat(follow_symlinks=False)
    _attribution_require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                         and not (info.st_mode & 0o077) and info.st_nlink == 1,
                         "Attribution file is not owner-private")


_ATTRIBUTION_DDL = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value BLOB NOT NULL)",
    """CREATE TABLE workspaces (
       workspace_key TEXT PRIMARY KEY, repo TEXT NOT NULL, active INTEGER NOT NULL,
       epoch INTEGER NOT NULL, since TEXT NOT NULL, hook_digest TEXT NOT NULL,
       high_water INTEGER NOT NULL DEFAULT -1, replay_after INTEGER NOT NULL DEFAULT -1,
       source_key TEXT, last_refresh TEXT, pending INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE associations (
       session_key TEXT PRIMARY KEY, workspace_key TEXT NOT NULL REFERENCES workspaces,
       issue INTEGER, phase TEXT, state TEXT NOT NULL, start_at TEXT NOT NULL,
       marker TEXT, last_hook TEXT NOT NULL, epoch INTEGER NOT NULL,
       prompt_seen INTEGER NOT NULL DEFAULT 0, resumed INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE events (
       event_key TEXT PRIMARY KEY, workspace_key TEXT NOT NULL REFERENCES workspaces,
       session_key TEXT NOT NULL, created_at TEXT NOT NULL, model TEXT NOT NULL,
       input INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, nano_aiu INTEGER,
       epoch INTEGER NOT NULL, eligible INTEGER NOT NULL, conflict INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX events_workspace_time ON events(workspace_key, created_at)",
    "CREATE INDEX events_session ON events(session_key)",
    "CREATE INDEX events_time ON events(created_at)",
    "CREATE INDEX associations_workspace ON associations(workspace_key)",
)


@contextmanager
def _attribution_transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


@contextmanager
def _attribution_store(home: Path, *, create: bool = False, write: bool = False):
    """Fixed, local, owner-private database. Reads never initialize storage."""
    _attribution_require(os.name == "posix" and hasattr(os, "getuid"),
                         "Attribution is not validated for this host")
    home = Path(home).absolute()
    if not _attribution_private_dir(home, create=False, private=False):
        raise AttributionError("Local home directory unavailable")
    parent = home / ".project-forge"
    directory = parent / "usage-attribution"
    _attribution_require(not any((item / ".git").exists() or (item / ".git").is_symlink()
                                 for item in (directory, parent, home, *home.parents)),
                         "Attribution database must be outside Git repositories")
    if create:
        _attribution_local_filesystem(directory)
    if not _attribution_private_dir(parent, create=create, private=False) or not (
        _attribution_private_dir(directory, create=create, private=True)
    ):
        yield None
        return
    _attribution_local_filesystem(directory)
    path = directory / "attribution.sqlite3"
    _attribution_no_symlinks(path)
    if not path.exists():
        if not create:
            yield None
            return
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    _attribution_private_file(path)
    # The default rollback journal avoids WAL/shm creation in status reads.
    journal = path.with_name(path.name + "-journal")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        _attribution_no_symlinks(sidecar)
        if sidecar.exists():
            _attribution_private_file(sidecar)
    _attribution_require(not path.with_name(path.name + "-wal").exists()
                         and not path.with_name(path.name + "-shm").exists(),
                         "Unexpected attribution journal mode")
    if not (write or create):
        _attribution_require(not journal.exists(), "Attribution store is busy or needs recovery")
    mode = "rw" if write or create else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                                 timeout=ATTRIBUTION_BUSY_SECONDS)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if create:
            with _attribution_transaction(db):
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    _attribution_require(not db.execute(
                        "SELECT 1 FROM sqlite_master LIMIT 1").fetchone(),
                        "Unexpected unversioned attribution database")
                    for statement in _ATTRIBUTION_DDL:
                        db.execute(statement)
                    db.execute("INSERT INTO meta VALUES ('key', ?)", (secrets.token_bytes(32),))
                    db.execute("PRAGMA user_version=1")
        _retention_state(db)
        if mode == "ro":
            db.execute("PRAGMA query_only=ON")
        yield db


def _attribution_key(db: sqlite3.Connection) -> bytes:
    row = db.execute("SELECT value FROM meta WHERE key='key'").fetchone()
    _attribution_require(row is not None and isinstance(row[0], bytes) and len(row[0]) == 32,
                         "Attribution identity unavailable")
    return row[0]


def _attribution_digest(key: bytes, *parts: str) -> str:
    return hmac.new(key, json.dumps(parts, separators=(",", ":")).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _attribution_workspace_row(db: sqlite3.Connection, root: Path, repo: str):
    workspace_key = _attribution_digest(_attribution_key(db), "workspace", str(root))
    row = db.execute("SELECT * FROM workspaces WHERE workspace_key=?", (workspace_key,)).fetchone()
    if row is not None:
        _attribution_require(row["repo"] == repo, "Enrolled workspace origin changed")
    return workspace_key, row


def _attribution_hook_bytes(relative: str) -> bytes:
    hooks = {
        event: [{"type": "command", "bash": f"python3 -B {relative} --attribution-hook {kind}",
                 "cwd": ".", "timeoutSec": 5}]
        for event, kind in (("SessionStart", "start"), ("UserPromptSubmit", "prompt"))
    }
    return (json.dumps({"version": 1, "hooks": hooks}, indent=2) + "\n").encode("utf-8")


def _attribution_hook_state(root: Path, expected: bytes) -> str:
    path = root / _ATTRIBUTION_HOOK
    try:
        _attribution_no_symlinks(path)
        if _attribution_git(root, "ls-files", "--", _ATTRIBUTION_HOOK):
            return "conflict"
        if not path.exists():
            return "missing"
        _attribution_private_file(path)
        if path.stat().st_size != len(expected) or path.read_bytes() != expected:
            return "conflict"
        ignored = _attribution_git(root, "check-ignore", "-q", "--", _ATTRIBUTION_HOOK,
                                   allowed=(0, 1))
        return "ready" if ignored == 0 else "conflict"
    except (OSError, AttributionError):
        return "conflict"


def _attribution_ignore(root: Path) -> None:
    if _attribution_git(root, "check-ignore", "-q", "--", _ATTRIBUTION_HOOK, allowed=(0, 1)) == 0:
        return
    common = Path(str(_attribution_git(root, "rev-parse", "--git-common-dir")))
    if not common.is_absolute():
        common = root / common
    common = common.absolute()
    _attribution_no_symlinks(common)
    exclude = common / "info" / "exclude"
    _attribution_no_symlinks(exclude)
    _attribution_require(common.is_dir() and common.stat().st_uid == os.getuid()
                         and exclude.parent.is_dir()
                         and exclude.parent.stat().st_uid == os.getuid(),
                         "Local Git exclude path is not safe")
    existing = exclude.exists()
    if existing:
        info = exclude.stat(follow_symlinks=False)
        _attribution_require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                             and not info.st_mode & 0o022 and info.st_nlink == 1
                             and info.st_size <= 1024 * 1024, "Unsafe local Git exclude file")
        original = exclude.read_bytes()
        mode = stat.S_IMODE(info.st_mode)
    else:
        original, mode = b"", 0o600
    entry = ("/" + _ATTRIBUTION_HOOK).encode()
    updated = original + (b"\n" if original and not original.endswith(b"\n") else b"") + entry + b"\n"
    # Append only an exact local exclude entry; preserve all unrelated bytes.
    _attribution_require(entry not in original.splitlines(), "Local hook path cannot be safely ignored")
    fd, name = tempfile.mkstemp(prefix=".pf-usage-exclude-", dir=exclude.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(updated)
        _attribution_require(exclude.exists() == existing and (
            not existing or exclude.read_bytes() == original), "Local Git exclude changed concurrently")
        if existing:
            os.replace(name, exclude)
        else:
            os.link(name, exclude)
    finally:
        Path(name).unlink(missing_ok=True)
    _attribution_require(_attribution_git(root, "check-ignore", "-q", "--", _ATTRIBUTION_HOOK,
                                         allowed=(0, 1)) == 0,
                         "Local hook path is not ignored; no hook installed")


def _attribution_install_hook(root: Path, expected: bytes, *, previously_owned: bool) -> bool:
    path = root / _ATTRIBUTION_HOOK
    state = _attribution_hook_state(root, expected)
    _attribution_require(state != "conflict" and (state != "ready" or previously_owned),
                         "Existing attribution hook conflicts; no replacement made")
    if state == "ready":
        return False
    _attribution_ignore(root)
    _attribution_no_symlinks(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _attribution_no_symlinks(path)
    fd, name = tempfile.mkstemp(prefix=".pf-usage-hook-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(expected)
        os.link(name, path)  # creates only if absent; no partial hook configuration
    finally:
        Path(name).unlink(missing_ok=True)
    return True


def _attribution_remove_hook(root: Path, expected: bytes) -> str:
    state = _attribution_hook_state(root, expected)
    if state == "ready":
        (root / _ATTRIBUTION_HOOK).unlink()
        return "removed"
    return "missing" if state == "missing" else "conflict"


def attribution_setup(root: Path, action: str, *, home: Path | None = None,
                      now: datetime | None = None, setup_repository: str | None = None) -> dict[str, Any]:
    root, repo, relative = _attribution_workspace(root)
    _attribution_require(action in ("enable", "disable", "status", "setup-status"),
                         "Unknown attribution action")
    if action == "setup-status" or setup_repository is not None:
        raw = _attribution_git(root, "config", "--get-all", "remote.origin.url")
        _attribution_require(_attribution_repo(raw) == repo, "Ambiguous workspace origin")
    if setup_repository is not None:
        _attribution_require(action == "enable" and setup_repository == repo,
                             "Workspace repository changed; request Setup again")
    home = home if home is not None else Path.home()
    expected = _attribution_hook_bytes(relative)
    digest = hashlib.sha256(expected).hexdigest()
    write = action in ("enable", "disable")

    def status(current):
        if current is None or not current["active"]:
            return {"status": "disabled", "repository": repo,
                    "hook": "disabled" if current is not None else "not-installed",
                    "preference": "disabled" if current is not None else "unset"}
        state = _attribution_hook_state(root, expected)
        return {"status": "enabled" if state == "ready" else "hook-" + state,
                "repository": repo, "hook": state, "preference": "enabled",
                "lastRefresh": current["last_refresh"]}

    installed = False
    try:
        with _attribution_store(home, create=write, write=write) as db:
            if db is None:
                return status(None)
            if not write:
                _, current = _attribution_workspace_row(db, root, repo)
                return status(current)
            if action == "disable":
                with _attribution_transaction(db):
                    workspace_key, current = _attribution_workspace_row(db, root, repo)
                    if current is None:
                        # A first-ever explicit disable must also win over an open Setup picker.
                        db.execute("""INSERT INTO workspaces
                            (workspace_key,repo,active,epoch,since,hook_digest) VALUES (?,?,0,0,?,'')""",
                            (workspace_key, repo, _attribution_stamp(now)))
                        return {"status": "disabled", "repository": repo, "hook": "not-owned"}
                    db.execute("UPDATE workspaces SET active=0 WHERE workspace_key=?", (workspace_key,))
                    # Serialize removal with re-enrollment, but commit the disable
                    # even if the filesystem refuses to remove the hook.
                    try:
                        state = (_attribution_remove_hook(root, expected)
                                 if current["hook_digest"] == digest else "conflict")
                    except OSError:
                        state = "removal-failed"
                if state == "removal-failed":
                    raise AttributionError("Attribution disabled; could not remove the owned local hook")
                return {"status": "disabled", "repository": repo, "hook": state}
            with _attribution_transaction(db):
                workspace_key, current = _attribution_workspace_row(db, root, repo)
                if setup_repository is not None and current is not None:
                    return status(current)
                installed = _attribution_install_hook(
                    root, expected, previously_owned=current is not None
                    and current["hook_digest"] == digest)
                if current is None:
                    db.execute("""INSERT INTO workspaces
                        (workspace_key,repo,active,epoch,since,hook_digest) VALUES (?,?,1,1,?,?)""",
                        (workspace_key, repo, _attribution_stamp(now), digest))
                elif not current["active"] or installed:
                    # Reinstalling a missing hook cannot retroactively establish
                    # observation for the period that it was absent.
                    db.execute("""UPDATE workspaces SET active=1,epoch=epoch+1,since=?,
                        hook_digest=?,high_water=-1,replay_after=-1,source_key=NULL,
                        last_refresh=NULL,pending=1 WHERE workspace_key=?""",
                        (_attribution_stamp(now), digest, workspace_key))
                else:
                    _attribution_require(current["hook_digest"] == digest,
                                         "Attribution hook ownership changed")
            return {"status": "enabled", "repository": repo, "hook": "ready",
                    "nativeAcceptance": "required"}
    except (OSError, sqlite3.Error, AttributionError) as exc:
        if action == "setup-status":
            # Workspace admission passed; an unavailable attribution store does
            # not prevent separate read-only status-bar consent.
            return {"status": "unavailable", "repository": repo, "preference": "unknown"}
        if installed:
            try:
                _attribution_remove_hook(root, expected)
            except (OSError, AttributionError):
                pass
        if isinstance(exc, AttributionError):
            raise
        raise AttributionError("Attribution setup unavailable or busy") from None


def _attribution_prompt(value: Any, repo: str) -> tuple[str, int | None, str | None]:
    # Only explicit full-input commands qualify. Free-form prose is not mined.
    if not isinstance(value, str):
        return "invalid", None, None
    stripped = value.strip()
    # VS Code can replace a literal slash command with its expanded skill
    # context. Admit only the known invocation header and terminal arguments;
    # never search the expanded instructions for an Issue or retain them.
    prefix = 'The user explicitly invoked the "/'
    if stripped.startswith(prefix):
        expanded = stripped.replace("\r\n", "\n")
        header, separator, body = expanded.partition("\n")
        skill, quote, suffix = header[len(prefix):].partition('"')
        if skill not in _ATTRIBUTION_PHASES:
            return "ordinary", None, None
        if (not separator or not quote
                or suffix not in (" skill.", " skill. Follow its instructions now.")
                or "\r" in expanded
                or len(expanded) > ATTRIBUTION_HOOK_LIMIT):
            return "invalid", None, None
        # The host separates the invocation header from the context by a newline
        # (optionally a blank line). Context framing and arguments are line-bound.
        lines = body.removeprefix("\n").split("\n")
        if (len(lines) < 3 or lines[0] != f'<skill-context name="{skill}">'
                or lines[-1] != "</skill-context>"
                or not lines[-2].startswith("ARGUMENTS: ")
                or any(line.strip().startswith("<skill-context")
                       or line.strip() == "</skill-context>"
                       or line.lstrip().startswith("ARGUMENTS:") for line in lines[1:-2])):
            return "invalid", None, None
        # Reuse the literal-command selector, repository and range checks.
        stripped = f"/{skill} {lines[-2][len('ARGUMENTS: '):]}"
    command = _ATTRIBUTION_COMMAND.match(stripped)
    if not command:
        if any(stripped.lower().startswith(prefix) for prefix in
               ("work on issue", *("/" + name for name in _ATTRIBUTION_PHASES))):
            return "invalid", None, None
        return "ordinary", None, None
    if len(stripped) > 256 or "\n" in stripped or "\r" in stripped:
        return "invalid", None, None
    selector = _ATTRIBUTION_SELECTOR.fullmatch(stripped[command.end():])
    if not selector or (selector["repository"] and selector["repository"].casefold() != repo):
        return "invalid", None, None
    issue = int(selector["issue"])
    if not 1 <= issue <= 2_147_483_647:
        return "invalid", None, None
    return "explicit", issue, _ATTRIBUTION_PHASES.get((command[1] or "").lower(), "work")


def _attribution_session_id(value: Any) -> str | None:
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and 0 < len(value) <= 256 and not any(
        ord(ch) < 32 for ch in value
    ):
        return value
    return None


def _attribution_alias(payload: dict, *keys: str) -> Any:
    values = [payload[key] for key in keys if key in payload]
    if not values or any(value != values[0] for value in values[1:]):
        return None
    return values[0]


def attribution_hook(root: Path, kind: str, payload: Any, *, home: Path | None = None,
                     now: datetime | None = None) -> None:
    """Accept only the verified hook shape. No provider data or prompt is persisted."""
    if kind not in ("start", "prompt") or not isinstance(payload, dict):
        return
    root, repo, relative = _attribution_workspace(root)
    if payload.get("cwd") != str(root):
        return
    session_id = _attribution_session_id(_attribution_alias(payload, "sessionId", "session_id"))
    if session_id is None:
        return
    home = home if home is not None else Path.home()
    stamp = _attribution_stamp(now)
    with _attribution_store(home, write=True) as db:
        if db is None:
            return
        workspace_key, current = _attribution_workspace_row(db, root, repo)
        if current is None or not current["active"] or stamp < current["since"]:
            return
        if _attribution_hook_state(root, _attribution_hook_bytes(relative)) != "ready":
            return
        key = _attribution_digest(_attribution_key(db), "session", session_id)
        with _attribution_transaction(db):
            _, live = _attribution_workspace_row(db, root, repo)
            if live is None or not live["active"] or live["epoch"] != current["epoch"]:
                return
            association = db.execute("SELECT * FROM associations WHERE session_key=?", (key,)).fetchone()
            if association is not None and association["workspace_key"] != workspace_key:
                db.execute("UPDATE associations SET state='conflict' WHERE session_key=?", (key,))
                return
            if kind == "start":
                if association is None:
                    # Resume is not fresh. If no explicit source is supplied, the
                    # native read must corroborate creation and no pre-start usage.
                    resume = str(payload.get("source", "")).lower() in {"resume", "resumed", "continue"}
                    if db.execute("SELECT COUNT(*) FROM associations").fetchone()[0] >= ATTRIBUTION_MAX_EVENTS:
                        return
                    db.execute("""INSERT INTO associations
                        (session_key,workspace_key,state,start_at,last_hook,epoch,resumed)
                        VALUES (?,?,?,?,?,?,?)""",
                        (key, workspace_key, "unknown" if resume else "pending", stamp, stamp,
                         live["epoch"], int(resume)))
                elif association["state"] == "bound":
                    # A witnessed resume after re-enrollment still needs a prompt.
                    db.execute("""UPDATE associations SET last_hook=?,resumed=1
                        WHERE session_key=?""", (stamp, key))
                return
            if association is None or stamp < association["last_hook"]:
                return
            kind_label, issue, phase = _attribution_prompt(
                _attribution_alias(payload, "prompt", "userPrompt", "user_prompt"), repo)
            state = association["state"]
            if state in ("conflict", "unknown"):
                return
            if state == "pending":
                if association["epoch"] != live["epoch"] or association["prompt_seen"]:
                    return
                db.execute("""UPDATE associations SET issue=?,phase=?,state=?,marker=?,
                    last_hook=?,prompt_seen=1 WHERE session_key=?""",
                    (issue, phase, "candidate" if kind_label == "explicit" else "unknown",
                     stamp, stamp, key))
            elif kind_label == "invalid" or (kind_label == "explicit" and issue != association["issue"]):
                db.execute("UPDATE associations SET state='conflict',last_hook=? WHERE session_key=?",
                           (stamp, key))
            elif state == "candidate" or state == "bound":
                # Changing phases does not establish event/turn boundaries.
                next_phase = (phase if kind_label == "explicit" and phase == association["phase"]
                              else "mixed" if kind_label == "explicit" else association["phase"])
                if association["epoch"] != live["epoch"]:
                    if state != "bound" or not association["resumed"] or association["last_hook"] < live["since"]:
                        return
                    db.execute("""UPDATE associations SET epoch=?,marker=?,phase=?,last_hook=?,
                        resumed=0 WHERE session_key=?""", (live["epoch"], stamp, next_phase, stamp, key))
                else:
                    db.execute("UPDATE associations SET phase=?,last_hook=? WHERE session_key=?",
                               (next_phase, stamp, key))


def _attribution_native_identity_schema(connection: sqlite3.Connection) -> None:
    # Require a stable unique ID for both sides of the provider join. A
    # provider schema without these invariants must not enter a persisted sum.
    for table in ("sessions", "assistant_usage_events"):
        columns = connection.execute("SELECT name,type,pk FROM pragma_table_info(?)", (table,)).fetchall()
        primary = [row[0] for row in columns if row[2]]
        unique_id = primary == ["id"]
        if not unique_id:
            indexes = connection.execute(
                "SELECT name FROM pragma_index_list(?) WHERE [unique]=1 AND partial=0", (table,)
            ).fetchall()
            unique_id = any(connection.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                                              (index[0],)).fetchall() == [("id",)] for index in indexes)
        _attribution_require(unique_id, "Native provider identity schema is unsupported")
        if table == "assistant_usage_events":
            _attribution_require(any(row[0] == "id" and row[1].upper() == "INTEGER" for row in columns),
                                 "Native provider event identity type is unsupported")


def _attribution_native_rows(connection: sqlite3.Connection, root: Path, lower: str,
                             after: int, limit: int, *, through_id: int | None = None):
    params: list[Any] = [str(root), lower, after]
    sql = """SELECT e.id,s.id,s.repository,s.created_at,e.model,e.input_tokens,e.output_tokens,
        e.cache_read_tokens,e.cache_write_tokens,e.total_nano_aiu,e.created_at
        FROM assistant_usage_events e JOIN sessions s ON s.id=e.session_id
        WHERE s.cwd=? AND julianday(e.created_at)>=julianday(?) AND e.id>?"""
    if through_id is not None:
        sql += " AND e.id<=?"
        params.append(through_id)
    sql += " ORDER BY e.id LIMIT ?"
    params.append(limit + 1)
    return connection.execute(sql, params).fetchall()


def _attribution_metrics(values: tuple) -> tuple[int | None, ...]:
    # Preserve summary counter semantics and bound integer sums for the event cap.
    maximum = (2**63 - 1) // ATTRIBUTION_MAX_EVENTS
    inp, out, read, write, nano = (
        n if (n := _summary_count(value)) is not None and n <= maximum else None
        for value in values
    )
    if inp is None or read is not None and read > inp:
        read = None
    if inp is None or write is not None and write > inp:
        write = None
    if read is not None and write is not None and read + write > inp:
        read = write = None
    return inp, out, read, write, nano


def _attribution_limit_time() -> float:
    return time.monotonic() + 3.0


def _attribution_reconcile(root: Path, repo: str, home: Path, now: datetime) -> dict:
    stamp = _attribution_stamp(now)
    with _attribution_store(home, write=True) as store:
        if store is None:
            return {"status": "disabled"}
        workspace_key, current = _attribution_workspace_row(store, root, repo)
        if current is None or not current["active"]:
            return {"status": "disabled"}
        state = _retention_state(store)
        _, cutoff, history_start = _retention_policy(store, now)
        lower = max(history_start, current["since"])
        key = _attribution_key(store)
        # Attribution does not use the existing cross-Windows-profile fallback.
        native = home / ".copilot" / "session-store.db"
        if not _owned_regular_file(native):
            return {"status": "native-unavailable"}
        native_stat = native.stat(follow_symlinks=False)
        source_key = _attribution_digest(key, "native-file", str(native_stat.st_dev), str(native_stat.st_ino))
        high_water = current["high_water"] if current["source_key"] == source_key else -1
        replay_after = current["replay_after"] if current["source_key"] == source_key else -1
        try:
            with closing(_connect(native)) as connection:
                _attribution_native_identity_schema(connection)
                newer = _attribution_native_rows(connection, root, lower, high_water, ATTRIBUTION_PAGE)
                older = (_attribution_native_rows(connection, root, lower, replay_after,
                           ATTRIBUTION_REPLAY_PAGE, through_id=high_water) if high_water >= 0 else [])
                # Replays are cyclic, not an irreversible watermark. Never assume
                # an old provider ID proves identity after recreation or rotation.
                selected = newer[:ATTRIBUTION_PAGE] + older[:ATTRIBUTION_REPLAY_PAGE]
                records = []
                proof = {}
                invalid = 0
                for row in selected:
                    event_id, raw_session, observed_repo, created = row[:4]
                    session_id = _attribution_session_id(raw_session)
                    event_time = _timestamp(row[10])
                    if type(event_id) is not int or event_id < 0 or session_id is None or event_time is None:
                        invalid += 1
                        continue
                    event_at = _attribution_stamp(event_time)
                    if not lower <= event_at <= stamp:
                        invalid += 1
                        continue
                    session_key = _attribution_digest(key, "session", session_id)
                    event_key = _attribution_digest(key, "event", session_id, str(event_id))
                    repo_matches = observed_repo is None or observed_repo == "" or (
                        _attribution_repo(observed_repo, allow_slug=True) == repo)
                    assoc = store.execute("SELECT * FROM associations WHERE session_key=?",
                                          (session_key,)).fetchone()
                    if not repo_matches or (assoc is not None and assoc["workspace_key"] != workspace_key):
                        proof[session_key] = ("conflict", None)
                    elif assoc is not None and assoc["state"] == "candidate" and session_key not in proof:
                        native_created = _timestamp(created)
                        # Exact native session ID/CWD are causal linkage. Time
                        # only excludes pre-marker/pre-consent usage; not a join.
                        fresh = native_created is not None and _attribution_stamp(native_created) >= current["since"]
                        if fresh:
                            earlier = connection.execute("""SELECT 1 FROM assistant_usage_events e
                                JOIN sessions s ON s.id=e.session_id WHERE s.cwd=? AND s.id=?
                                AND (julianday(e.created_at) IS NULL OR julianday(e.created_at)<julianday(?))
                                LIMIT 1""", (str(root), raw_session, assoc["start_at"])).fetchone()
                            fresh = earlier is None
                        proof[session_key] = ("bound" if fresh else "unknown", assoc["marker"])
                    records.append((event_key, session_key, event_at, _summary_model(row[4]),
                                    *_attribution_metrics(tuple(row[5:10])), repo_matches))
        except (OSError, sqlite3.Error, SessionStoreError):
            return {"status": "native-unavailable"}
        # Avoid long-running writes while processing provider data. Cursor
        # compare makes concurrent reconciliations retry without lost progress.
        with _attribution_transaction(store):
            if _retention_state(store) != state:
                return {"status": "retry"}
            _, live = _attribution_workspace_row(store, root, repo)
            if live is None or not live["active"] or any(
                live[field] != current[field] for field in
                ("epoch", "since", "source_key", "high_water", "replay_after", "last_refresh")
            ):
                return {"status": "retry"}
            for session_key, (state, marker) in proof.items():
                if state == "conflict":
                    store.execute("UPDATE associations SET state='conflict' WHERE session_key=?", (session_key,))
                else:
                    store.execute("""UPDATE associations SET state=? WHERE session_key=?
                        AND state='candidate' AND marker=? AND workspace_key=? AND epoch=?""",
                        (state, session_key, marker, workspace_key, current["epoch"]))
            store.execute("DELETE FROM events WHERE created_at<?", (cutoff,))
            store.execute("""DELETE FROM associations WHERE last_hook<? AND NOT EXISTS
                (SELECT 1 FROM events WHERE events.session_key=associations.session_key)""", (cutoff,))
            size = store.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            deadline = _attribution_limit_time()
            admitted = duplicates = conflicts = 0
            # An incomplete transaction rolls back, including cursor and proof
            # changes; no silent truncation or eviction of unexpired evidence.
            for event_key, session_key, event_at, model, inp, out, read, write, nano, repo_matches in records:
                if time.monotonic() > deadline:
                    raise AttributionError("Attribution reconciliation exceeded its bounded write budget; retry")
                assoc = store.execute("SELECT * FROM associations WHERE session_key=?", (session_key,)).fetchone()
                eligible = bool(repo_matches and assoc and assoc["workspace_key"] == workspace_key
                    and assoc["state"] == "bound" and assoc["epoch"] == current["epoch"]
                    and assoc["marker"] is not None and event_at > assoc["marker"])
                metrics = (event_at, model, inp, out, read, write, nano)
                existing = store.execute("SELECT * FROM events WHERE event_key=?", (event_key,)).fetchone()
                if existing is not None:
                    previous = tuple(existing[field] for field in
                        ("created_at", "model", "input", "output", "cache_read", "cache_write", "nano_aiu"))
                    if previous != metrics or existing["workspace_key"] != workspace_key or not repo_matches:
                        store.execute("UPDATE events SET conflict=1,eligible=0 WHERE event_key=?", (event_key,))
                        conflicts += 1
                    elif eligible and existing["epoch"] == current["epoch"] and not existing["conflict"]:
                        store.execute("UPDATE events SET eligible=1 WHERE event_key=?", (event_key,))
                    duplicates += 1
                    continue
                if size >= ATTRIBUTION_MAX_EVENTS:
                    raise AttributionCapacityError("Attribution capacity reached; unexpired evidence preserved")
                store.execute("""INSERT INTO events
                    (event_key,workspace_key,session_key,created_at,model,input,output,cache_read,
                     cache_write,nano_aiu,epoch,eligible,conflict) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (event_key, workspace_key, session_key, *metrics, current["epoch"], int(eligible),
                     int(not repo_matches)))
                admitted += 1
                size += 1
            pending = len(newer) > ATTRIBUTION_PAGE
            replay_pending = len(older) > ATTRIBUTION_REPLAY_PAGE
            next_high = max((row[0] for row in newer[:ATTRIBUTION_PAGE] if type(row[0]) is int),
                            default=high_water)
            next_replay = max((row[0] for row in older[:ATTRIBUTION_REPLAY_PAGE] if type(row[0]) is int),
                              default=-1) if replay_pending else -1
            store.execute("""UPDATE workspaces SET high_water=?,replay_after=?,source_key=?,
                last_refresh=?,pending=? WHERE workspace_key=?""",
                (next_high, next_replay, source_key, stamp, int(pending or invalid > 0), workspace_key))
            return {"status": "partial" if pending or invalid else "ok", "admitted": admitted,
                    "duplicates": duplicates, "conflicts": conflicts, "invalid": invalid,
                    "replayPending": replay_pending}


_ATTRIBUTION_AGG = (
    "COUNT(*),COUNT(DISTINCT session_key),MIN(created_at),MAX(created_at),"
    + ",".join(f"SUM({field}),COUNT({field})" for field in SUMMARY_FIELDS)
)


def _attribution_aggregate(row) -> dict:
    bucket = _summary_bucket()
    bucket["calls"] = row[0]
    for index, field in enumerate(SUMMARY_FIELDS):
        bucket[field] = {"sum": row[4 + index * 2] or 0, "known": row[5 + index * 2]}
    return {**_summary_finish(bucket), "sessions": row[1],
            "firstObserved": row[2], "lastObserved": row[3]}


def _attribution_observed(repo: str | None, cutoff: str, *, scan_all: bool = False):
    attributed = """e.eligible=1 AND e.conflict=0 AND a.state='bound'
        AND a.workspace_key=e.workspace_key"""
    # Large all-repository windows can be cheaper as one sequential event scan
    # rather than random lookups through the time index. Never affect the legacy
    # report or narrow/repository-scoped indexed queries.
    event_join = ("events e NOT INDEXED CROSS JOIN workspaces w" if scan_all
                  else "events e JOIN workspaces w")
    cte = f"""WITH observed AS (
        SELECT w.repo,e.session_key,e.created_at,e.model,
        CASE WHEN {attributed} THEN a.issue END AS issue,
        CASE WHEN {attributed} THEN a.phase END AS phase,
        CASE WHEN e.conflict=1 OR a.state='conflict' THEN 1 ELSE 0 END AS conflicted,
        {','.join(f'CASE WHEN e.conflict=0 THEN e.{field} END AS {field}' for field in SUMMARY_FIELDS)}
        FROM {event_join} ON w.workspace_key=e.workspace_key
        LEFT JOIN associations a ON a.session_key=e.session_key
        WHERE w.active=1 AND e.created_at>=? {' ' if repo is None else 'AND w.repo=?'}
    ) """
    params: tuple = (cutoff,) if repo is None else (cutoff, repo)
    return cte, params


def _attribution_report_store(db: sqlite3.Connection, repo: str, issue: int | None,
                              workstation: bool, cutoff: str) -> dict[str, Any]:
    cte, params = _attribution_observed(None if workstation else repo, cutoff)
    where = " WHERE issue=?" if issue is not None else ""
    selected_params = params + ((issue,) if issue is not None else ())
    deadline = time.monotonic() + ATTRIBUTION_REPORT_SECONDS
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
    try:
        total = _attribution_aggregate(db.execute(
            cte + "SELECT " + _ATTRIBUTION_AGG + " FROM observed" + where, selected_params).fetchone())
        subtotals = db.execute(cte + "SELECT CASE WHEN issue IS NULL THEN 0 ELSE 1 END AS linked,"
            + _ATTRIBUTION_AGG + ",SUM(conflicted) FROM observed GROUP BY linked", params).fetchall()
        grouped = {row[0]: _attribution_aggregate(row[1:-1]) for row in subtotals}
        attributed_calls = grouped[1]["calls"] if 1 in grouped else 0
        unattributed_calls = grouped[0]["calls"] if 0 in grouped else 0
        result = {"totals": total, "coverage": {"observedCalls": attributed_calls + unattributed_calls,
            "attributedCalls": attributed_calls, "unattributedCalls": unattributed_calls,
            "conflictingCalls": sum(row[-1] for row in subtotals),
            "scope": "workstation" if workstation else "repository",
            "completeProviderCoverage": False,
            "attributedSubtotal": grouped.get(1), "unattributedSubtotal": grouped.get(0)}}
        for name, fields in (("models", ("model",)), ("phases", ("phase",)),
                ("sessions", ("session_key",)), ("issues", ("repo", "issue"))):
            if name == "issues" and issue is not None:
                result[name] = [{"repo": repo, "issue": issue, **total}] if total["calls"] else []
                result[name + "Truncated"] = False
                continue
            group = ",".join(fields)
            sort = "COALESCE(SUM(nano_aiu),0) DESC," + group
            rows = db.execute(cte + f"SELECT {group},{_ATTRIBUTION_AGG} FROM observed{where}"
                f" GROUP BY {group} ORDER BY {sort} LIMIT ?", selected_params + (ATTRIBUTION_DETAIL_LIMIT + 1,)).fetchall()
            result[name] = []
            for row in rows[:ATTRIBUTION_DETAIL_LIMIT]:
                labels = dict(zip(fields, row[:len(fields)]))
                if "session_key" in labels:
                    labels["session"] = "session-" + labels.pop("session_key")[:16]
                result[name].append({**labels, **_attribution_aggregate(row[len(fields):])})
            result[name + "Truncated"] = len(rows) > ATTRIBUTION_DETAIL_LIMIT
        freshness = db.execute("""SELECT repo,COUNT(*),COUNT(last_refresh),
            MIN(last_refresh),SUM(pending) FROM workspaces WHERE active=1"""
            + ("" if workstation else " AND repo=?") + " GROUP BY repo ORDER BY repo",
            () if workstation else (repo,)).fetchall()
        result["workspaceCoverage"] = [
            {"repository": row[0], "enrolledWorkspaces": row[1], "refreshedWorkspaces": row[2],
             "oldestRefresh": row[3], "pendingWorkspaces": row[4]} for row in freshness]
    finally:
        db.set_progress_handler(None, 0)
    return result


def attribution_report(root: Path, *, issue: int | None = None, workstation: bool = False,
                       home: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    root, repo, relative = _attribution_workspace(root)
    _attribution_require(issue is None or type(issue) is int and 1 <= issue <= 2_147_483_647,
                         "Issue must be a positive bounded integer")
    _attribution_require(not workstation or issue is None, "Conflicting attribution report scopes")
    home = home if home is not None else Path.home()
    now = now or datetime.now(timezone.utc)
    _attribution_require(now.tzinfo is not None, "Expected an aware observation time")
    try:
        # Disabled/unknown workspaces must not create or refresh data.
        with _attribution_store(home) as db:
            if db is None:
                return {"status": "disabled", "repository": repo}
            _, current = _attribution_workspace_row(db, root, repo)
            if current is None or not current["active"]:
                return {"status": "disabled", "repository": repo}
        ready = _attribution_hook_state(root, _attribution_hook_bytes(relative))
        if ready == "ready":
            try:
                refresh = _attribution_reconcile(root, repo, home, now)
            except AttributionCapacityError:
                refresh = {"status": "capacity", "historyPreserved": True}
            except (OSError, sqlite3.Error, AttributionError):
                refresh = {"status": "unavailable-or-busy", "historyPreserved": True}
        else:
            refresh = {"status": "hook-" + ready}
        with _attribution_store(home) as db:
            if db is None:
                return {"status": "disabled", "repository": repo}
            # Coherent snapshot for authorization, totals and breakdowns, not
            # different views while another window changes enrollment/associations.
            db.execute("BEGIN")
            _, current = _attribution_workspace_row(db, root, repo)
            if current is None or not current["active"]:
                return {"status": "disabled", "repository": repo}
            policy, _, history_start = _retention_policy(db, now)
            result = _attribution_report_store(db, repo, issue, workstation, history_start)
            stale = any(row["refreshedWorkspaces"] != row["enrolledWorkspaces"] or row["pendingWorkspaces"]
                        for row in result["workspaceCoverage"])
            return {**policy, "status": "ok" if refresh["status"] == "ok" and not stale else "partial",
                    "scope": "workstation" if workstation else "issue" if issue else "repository",
                    "repository": None if workstation else repo, "issue": issue,
                    "costSemantics": "observed Copilot only; not billed charges or complete usage",
                    "eventCapacity": ATTRIBUTION_MAX_EVENTS,
                    "refresh": refresh, "refreshScope": "invoking workspace only; other roots may be stale",
                    **result}
    except (sqlite3.Error, OSError, AttributionError):
        return {"status": "unavailable", "repository": repo, "coverage": "unknown"}


# Versioned, read-mostly reporting interface for the cockpit. No schema changes.
_COCKPIT_PERIODS = {"today": 1, "7d": 7, "30d": 30, "90d": 90, "180d": 180,
                    "12m": 12, "24m": 24, "custom": None}
_COCKPIT_GROUPS = {"repository": ("repo",), "issue": ("repo", "issue"),
                   "model": ("model",), "phase": ("phase",), "session": ("session_key",)}
_COCKPIT_PHASES = {*_ATTRIBUTION_PHASES.values(), "work", "mixed", "unknown"}
_COCKPIT_MAX_REQUEST = 8192
_COCKPIT_MAX_PAGE = 100
_COCKPIT_SERIES_MODELS = 12
_COCKPIT_REFRESH_TOLERANCE = timedelta(hours=1)


def _cockpit_request(raw: str) -> dict:
    _attribution_require(isinstance(raw, str) and len(raw.encode("utf-8")) <= _COCKPIT_MAX_REQUEST,
                         "Invalid cockpit request size")

    def unique(pairs):
        obj = dict(pairs)
        _attribution_require(len(obj) == len(pairs), "Duplicate cockpit request field")
        return obj

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise AttributionError("Invalid cockpit request JSON") from None
    return _cockpit_validate(value)


def _cockpit_validate(value: Any) -> dict:
    allowed = {"version", "action", "scope", "repository", "period", "start", "end",
               "model", "phase", "issue", "session", "group", "page", "pageSize", "trendByModel"}
    _attribution_require(type(value) is dict and set(value) <= allowed
                         and type(value.get("version")) is int and value["version"] == 1,
                         "Unsupported cockpit request")
    r = {"action": "query", "scope": "repository", "period": "30d",
         "group": "issue", "page": 1, "pageSize": 50, "trendByModel": False, **value}
    def choice(key, choices):
        _attribution_require(isinstance(r[key], str) and r[key] in choices,
                             "Invalid cockpit " + key)
    choice("action", ("query", "refresh"))
    choice("scope", ("repository", "portfolio"))
    choice("period", _COCKPIT_PERIODS)
    choice("group", _COCKPIT_GROUPS)
    _attribution_require(type(r["page"]) is int and 1 <= r["page"] <= ATTRIBUTION_MAX_EVENTS
                         and type(r["pageSize"]) is int and 1 <= r["pageSize"] <= _COCKPIT_MAX_PAGE
                         and (r["page"] - 1) * r["pageSize"] < ATTRIBUTION_MAX_EVENTS
                         and type(r["trendByModel"]) is bool, "Invalid cockpit page or series")
    if "repository" in r:
        _attribution_require(r["scope"] == "portfolio"
                             and isinstance(r["repository"], str)
                             and _attribution_repo(r["repository"], allow_slug=True) == r["repository"],
                             "Invalid cockpit repository selection")
    if "issue" in r:
        _attribution_require(type(r["issue"]) is int and 1 <= r["issue"] <= 2_147_483_647
                             and (r["scope"] == "repository" or "repository" in r),
                             "Select one repository for an Issue")
    if "model" in r:
        _attribution_require(isinstance(r["model"], str)
                             and _summary_model(r["model"]) == r["model"], "Invalid cockpit model")
    if "phase" in r:
        _attribution_require(r["phase"] is None or (
            isinstance(r["phase"], str) and r["phase"] in _COCKPIT_PHASES), "Invalid cockpit phase")
    if "session" in r:
        _attribution_require(isinstance(r["session"], str)
                             and re.fullmatch(r"session-[0-9a-f]{16}", r["session"]) is not None,
                             "Invalid cockpit session")
    _attribution_require(("start" in r and "end" in r) if r["period"] == "custom"
                         else ("start" not in r and "end" not in r), "Custom dates require start and end")
    return r


def _cockpit_date(value):
    _attribution_require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                         is not None, "Invalid cockpit calendar date")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise AttributionError("Invalid cockpit calendar date") from None


def _cockpit_months(day, months):
    from calendar import monthrange
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return day.replace(year=year, month=month + 1,
                       day=min(day.day, monthrange(year, month + 1)[1]))


def _cockpit_windows(r: dict, now: datetime, policy=None):
    _attribution_require(now.tzinfo is not None, "Expected aware cockpit observation time")
    local = now.astimezone()
    today = local.date()
    period = r["period"]
    tomorrow = today + timedelta(days=1)
    if period == "custom":
        start, last = _cockpit_date(r["start"]), _cockpit_date(r["end"])
        _attribution_require(today >= last >= start >= _cockpit_months(tomorrow, 24),
                             "Invalid or excessive cockpit date range")
    else:
        last = today
        start = (_cockpit_months(tomorrow, _COCKPIT_PERIODS[period]) if period.endswith("m")
                 else tomorrow - timedelta(days=_COCKPIT_PERIODS[period]))
    # Resolve each boundary in the host's timezone at that date (including DST).
    midnight = lambda day: datetime.combine(day, datetime.min.time()).astimezone()
    end = local if last == today else midnight(last + timedelta(days=1))
    days = (last - start).days + 1
    previous_end = (datetime.combine(start - timedelta(days=1), local.time()).astimezone()
                    if last == today else midnight(start))
    windows = ((midnight(start), end), (midnight(start - timedelta(days=days)), previous_end))
    history_start = policy[2] if policy else _attribution_stamp(now - timedelta(days=ATTRIBUTION_RETENTION_DAYS))
    def describe(pair):
        lo, hi = pair
        a, b = _attribution_stamp(lo), _attribution_stamp(hi)
        effective = max(a, history_start)
        return {"start": a, "endExclusive": b, "effectiveStart": min(effective, b),
                "retentionLimited": effective > a, "startLocal": lo.isoformat(),
                "endLocalExclusive": hi.isoformat()}
    return describe(windows[0]), describe(windows[1]), ("day" if days <= 90 else "week" if days <= 180 else "month")


def _cockpit_cte(repo, r, window, *, cumulative=False):
    # Same authoritative observed/linked/conflict projection as the legacy report.
    duration = datetime.fromisoformat(window["endExclusive"]) - datetime.fromisoformat(window["effectiveStart"])
    cte, params = _attribution_observed(repo, window["effectiveStart"],
                                        scan_all=repo is None and duration.days >= 90)
    conditions = ["created_at<?"]
    values = [window["endExclusive"]]
    if "issue" in r:
        conditions.append("issue=?")
        values.append(r["issue"])
    if not cumulative:
        for field in ("model", "phase"):
            if field in r:
                conditions.append(field + " IS ?")
                values.append(r[field])
        if "session" in r:
            conditions.append("substr(session_key,1,16)=?")
            values.append(r["session"][8:])
    return cte.rstrip() + ", selected AS (SELECT * FROM observed WHERE " + " AND ".join(conditions) + ") ", params + tuple(values)


def _cockpit_unique_alias(db, repo, prefix, history_start):
    """Check all authorized retained events, not just selected period/page/Issue."""
    # The existing events_session index bounds each lookup to a 16-hex prefix.
    # Full keys stay in SQLite; no new identifiers, schema or persistent cache.
    matches = db.execute("""SELECT DISTINCT e.session_key
        FROM events e INDEXED BY events_session JOIN workspaces w ON w.workspace_key=e.workspace_key
        WHERE e.session_key>=? AND e.session_key<? AND w.active=1 AND e.created_at>=?
        """ + ("" if repo is None else " AND w.repo=?") + " LIMIT 2",
        (prefix, prefix + "g", history_start)
        + (() if repo is None else (repo,))).fetchall()
    _attribution_require(len(matches) <= 1, "Ambiguous cockpit session")


def _cockpit_query_store(db, repo, r, now, policy=None):
    policy = policy or _retention_policy(db, now)
    window, prior, grain = _cockpit_windows(r, now, policy)
    cte, params = _cockpit_cte(repo, r, window)
    prev, prev_params = _cockpit_cte(repo, r, prior)
    deadline = time.monotonic() + ATTRIBUTION_REPORT_SECONDS
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
    try:
        def aggregate(prefix, bindings):
            return _attribution_aggregate(db.execute(
                prefix + "SELECT " + _ATTRIBUTION_AGG + " FROM selected", bindings).fetchone())

        if "session" in r:
            _cockpit_unique_alias(db, repo, r["session"][8:], policy[2])
        previous = aggregate(prev, prev_params)
        dimensions = _COCKPIT_GROUPS[r["group"]]
        fields = ",".join(dimensions)
        second_key = dimensions[1] if len(dimensions) > 1 else "NULL"
        offset = (r["page"] - 1) * r["pageSize"]
        bucket = {"day": "date(created_at,'localtime')",
                  "week": "date(created_at,'localtime','weekday 0','-6 days')",
                  "month": "strftime('%Y-%m-01',created_at,'localtime')"}[grain]
        # One statement shares the selected projection across several aggregates;
        # avoid repeated indexed joins for every chart/table on large histories.
        # This is SQLite's statement-local CTE, not a persisted table or cache.
        shared = cte + f""", detail_page AS (
            SELECT 2,{dimensions[0]},{second_key},{_ATTRIBUTION_AGG},NULL FROM selected
            GROUP BY {fields} ORDER BY SUM(nano_aiu) IS NULL,SUM(nano_aiu) DESC,{fields}
            LIMIT ? OFFSET ?) """
        bindings = params + (r["pageSize"] + 1, offset)
        if r["trendByModel"]:
            shared += """, top_models AS (
                SELECT model FROM selected WHERE model<>'unknown' GROUP BY model
                ORDER BY SUM(nano_aiu) IS NULL,SUM(nano_aiu) DESC,model LIMIT ?) """
            bindings += (_COCKPIT_SERIES_MODELS,)
        query = shared + f"""
            SELECT 0,NULL,NULL,{_ATTRIBUTION_AGG},NULL FROM selected
            UNION ALL SELECT 1,issue IS NOT NULL,NULL,{_ATTRIBUTION_AGG},SUM(conflicted)
                FROM selected GROUP BY 2
            UNION ALL SELECT * FROM detail_page
            UNION ALL SELECT 3,{bucket},NULL,{_ATTRIBUTION_AGG},NULL
                FROM selected GROUP BY 2 """
        if r["trendByModel"]:
            query += f""" UNION ALL SELECT 4,{bucket},
                CASE WHEN model='unknown' OR model IN (SELECT model FROM top_models)
                     THEN model ELSE '#remaining' END,{_ATTRIBUTION_AGG},NULL
                FROM selected GROUP BY 2,3 """
        totals = None
        grouped, details, trends, model_trends = {}, [], [], []
        conflicts = 0
        for row in db.execute(query, bindings):
            kind, key, second = row[:3]
            value = _attribution_aggregate(row[3:-1])
            if kind == 0:
                totals = value
            elif kind == 1:
                grouped[key] = value
                conflicts += row[-1]
            elif kind == 2:
                labels = dict(zip(dimensions, (key, second)))
                if "session_key" in labels:
                    labels["session"] = "session-" + labels.pop("session_key")[:16]
                details.append({**labels, **value})
            elif kind == 3:
                trends.append({"bucket": key, **value})
            elif kind == 4:
                model_trends.append({"bucket": key, "model": None if second == "#remaining" else second,
                                     "remainingModels": second == "#remaining", **value})
        _attribution_require(totals is not None, "Cockpit total unavailable")
        linked, unlinked = grouped.get(1), grouped.get(0)
        coverage = {"observedCalls": totals["calls"], "attributedCalls": linked["calls"] if linked else 0,
                    "unattributedCalls": unlinked["calls"] if unlinked else 0,
                    "conflictingCalls": conflicts, "completeProviderCoverage": False,
                    "attributedSubtotal": linked, "unattributedSubtotal": unlinked}
        # The detail CTE chooses the precise page before the compound statement.
        # Explicitly sort its output without relying on compound SELECT ordering.
        label_fields = tuple("session" if f == "session_key" else f for f in dimensions)
        def page_order(row):
            cost = row["nano_aiu"]["value"]
            return (cost is None, -(cost or 0),
                    tuple((row[f] is not None, row[f] if row[f] is not None else "") for f in label_fields))
        details.sort(key=page_order)
        if r["group"] == "session":
            for detail in details:
                _cockpit_unique_alias(db, repo, detail["session"][8:], policy[2])
        trends.sort(key=lambda row: row["bucket"])
        model_trends.sort(key=lambda row: (row["bucket"], row["model"] or ""))
        remaining_models = any(row["remainingModels"] for row in model_trends)
        freshness = db.execute("""SELECT repo,COUNT(*),COUNT(last_refresh),MIN(last_refresh),
                                 SUM(pending),MIN(since),MAX(since) FROM workspaces WHERE active=1"""
                               + ("" if repo is None else " AND repo=?") + " GROUP BY repo ORDER BY repo",
                               () if repo is None else (repo,)).fetchall()
        workspace_coverage = [{"repository": row[0], "enrolledWorkspaces": row[1],
                               "refreshedWorkspaces": row[2], "oldestRefresh": row[3],
                               "pendingWorkspaces": row[4], "earliestCurrentEnrollment": row[5],
                               "latestCurrentEnrollment": row[6]} for row in freshness]
        cumulative = None
        if "issue" in r:
            retained = {"effectiveStart": policy[2],
                        "endExclusive": _attribution_stamp(now)}
            all_issue, all_params = _cockpit_cte(repo, r, retained, cumulative=True)
            cumulative = aggregate(all_issue, all_params)
        # Explicitly qualify prior period; absence of rows is not proof of zero spend.
        partial = any(w["pendingWorkspaces"] or w["refreshedWorkspaces"] != w["enrolledWorkspaces"]
                      for w in workspace_coverage)
        for selected_window in (window, prior):
            selected_window["currentEnrollmentLimited"] = any(
                w["latestCurrentEnrollment"] > selected_window["start"] for w in workspace_coverage)
        # Compare only when every root was refreshed through the window (recently,
        # for a window ending now) and the prior local cutoff names one instant.
        open_window = window["endExclusive"] == _attribution_stamp(now)
        tolerance = _COCKPIT_REFRESH_TOLERANCE if open_window else timedelta()
        covered = _attribution_stamp(datetime.fromisoformat(window["endExclusive"]) - tolerance)
        fresh = all(w["oldestRefresh"] and w["oldestRefresh"] >= covered for w in workspace_coverage)
        exact_cutoff = True
        if open_window:
            day = datetime.fromisoformat(window["startLocal"]).date() - timedelta(days=1)
            cutoff = datetime.combine(day, now.astimezone().time())
            exact_cutoff = cutoff.replace(fold=0).astimezone() == cutoff.replace(fold=1).astimezone()
        return {"window": window, "priorWindow": prior, "totals": totals,
                "priorTotals": previous, "coverage": coverage, "workspaceCoverage": workspace_coverage,
                "group": r["group"], "rows": details[:r["pageSize"]], "page": r["page"], "pageSize": r["pageSize"],
                "hasMore": len(details) > r["pageSize"], "bucketGrain": grain, "trends": trends,
                "modelTrends": model_trends, "remainingModelSeries": remaining_models,
                "cumulativeIssueTotals": cumulative, "partial": bool(partial or window["retentionLimited"] or window["currentEnrollmentLimited"]),
                "priorComparable": bool(not partial and fresh and exact_cutoff
                                        and not window["retentionLimited"]
                                        and not prior["retentionLimited"] and not window["currentEnrollmentLimited"]
                                        and not prior["currentEnrollmentLimited"]
                                        and totals["calls"] and previous["calls"]
                                        and totals["nano_aiu"]["known"] == totals["calls"]
                                        and previous["nano_aiu"]["known"] == previous["calls"])}
    finally:
        db.set_progress_handler(None, 0)


def cockpit_report(root: Path, request: dict, *, home: Path | None = None,
                   now: datetime | None = None) -> dict:
    r = _cockpit_validate(request)
    root, current_repo, relative = _attribution_workspace(root)
    home = home if home is not None else Path.home()
    now = now or datetime.now(timezone.utc)
    _cockpit_windows(r, now)  # reject invalid dates before any refresh
    repo = current_repo if r["scope"] == "repository" else r.get("repository")
    envelope = {"schemaVersion": 1, "scope": r["scope"], "repository": repo,
                "costSemantics": "observed Copilot only; not billed charges or complete usage",
                "retentionDays": ATTRIBUTION_RETENTION_DAYS, "eventCapacity": ATTRIBUTION_MAX_EVENTS}
    def admit(db):
        if db is None:
            return False
        _, current = _attribution_workspace_row(db, root, current_repo)
        return bool(current is not None and current["active"])
    try:
        refresh = {"status": "not-requested"}
        if r["action"] == "refresh":
            with _attribution_store(home) as db:
                if not admit(db):
                    return {**envelope, "status": "disabled"}
                if repo is not None and not db.execute(
                    "SELECT 1 FROM workspaces WHERE active=1 AND repo=? LIMIT 1", (repo,)).fetchone():
                    return {"schemaVersion": 1, "status": "unavailable"}
            ready = _attribution_hook_state(root, _attribution_hook_bytes(relative))
            if ready == "ready":
                try:
                    refresh = _attribution_reconcile(root, current_repo, home, now)
                except AttributionCapacityError:
                    refresh = {"status": "capacity", "historyPreserved": True}
                except (OSError, sqlite3.Error, AttributionError):
                    refresh = {"status": "unavailable-or-busy", "historyPreserved": True}
            else:
                refresh = {"status": "hook-" + ready}
        with _attribution_store(home) as db:
            if db is None:
                return {**envelope, "status": "disabled"}
            db.execute("BEGIN")
            if not admit(db):
                return {**envelope, "status": "disabled"}
            if repo is not None and not db.execute(
                "SELECT 1 FROM workspaces WHERE active=1 AND repo=? LIMIT 1", (repo,)).fetchone():
                return {"schemaVersion": 1, "status": "unavailable"}
            policy = _retention_policy(db, now)
            result = _cockpit_query_store(db, repo, r, now, policy)
            envelope.pop("retentionDays", None)
            envelope.update(policy[0])
            partial = result.pop("partial") or refresh["status"] not in ("ok", "not-requested")
            if partial:
                result["priorComparable"] = False
            return {**envelope, "status": "partial" if partial else "ok",
                    "refresh": refresh, "refreshScope": "invoking workspace only; other roots may be stale",
                    **result}
    except (sqlite3.Error, OSError, AttributionError):
        return {"schemaVersion": 1, "status": "unavailable", "coverage": "unknown"}


def _retention_volume(db, now, home):
    policy, _, _ = _retention_policy(db, now)
    deadline = time.monotonic() + ATTRIBUTION_REPORT_SECONDS
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
    try:
        count, oldest, newest = db.execute(
            "SELECT COUNT(*),MIN(created_at),MAX(created_at) FROM events").fetchone()
        active, enrolled, repositories = db.execute(
            "SELECT COALESCE(SUM(active),0),COUNT(*),COUNT(DISTINCT repo) FROM workspaces").fetchone()
        associations = db.execute("SELECT COUNT(*) FROM associations").fetchone()[0]
        since = _attribution_stamp(now - timedelta(days=30))
        daily = db.execute("""SELECT COALESCE(MAX(n),0) FROM (
            SELECT COUNT(*) n FROM events WHERE created_at>=? GROUP BY date(created_at,'localtime'))""",
            (since,)).fetchone()[0]
        weekly = db.execute("""SELECT COALESCE(MAX(n),0) FROM (
            SELECT COUNT(*) n FROM events WHERE created_at>=? GROUP BY date(created_at,'localtime','weekday 0','-6 days'))""",
            (since,)).fetchone()[0]
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        free_pages = db.execute("PRAGMA freelist_count").fetchone()[0]
        disk = os.statvfs(home / ".project-forge" / "usage-attribution")
        return {**policy, "status": "ok", "eventCapacity": ATTRIBUTION_MAX_EVENTS,
                "events": count, "associations": associations, "enrolledWorkspaces": enrolled,
                "activeWorkspaces": active, "repositories": repositories,
                "oldestMonth": oldest[:7] if oldest else None, "newestMonth": newest[:7] if newest else None,
                "recentPeakDailyEvents": daily, "recentPeakWeeklyEvents": weekly, "allocatedBytes": pages * page_size,
                "freePageBytes": free_pages * page_size, "availableBytes": disk.f_bavail * disk.f_frsize}
    finally:
        db.set_progress_handler(None, 0)


def _retention_backup(home, db, volume):
    path = home / ".project-forge" / "usage-attribution" / "attribution.sqlite3"
    backup = path.with_name(path.name + ".pre-retention-v2")
    _attribution_no_symlinks(backup)
    _attribution_require(volume["availableBytes"] >= 2 * volume["allocatedBytes"] + 16 * 1024 * 1024,
                         "Insufficient local storage for retention recovery")
    for suffix in ("", "-journal", "-wal", "-shm"):
        sibling = backup.with_name(backup.name + suffix)
        _attribution_no_symlinks(sibling)
        _attribution_require(not sibling.exists(), "Retention recovery copy already exists")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    verified = False
    try:
        _attribution_private_file(backup)
        deadline = time.monotonic() + ATTRIBUTION_REPORT_SECONDS
        def progress(*_):
            if time.monotonic() > deadline:
                raise AttributionError("Retention recovery copy exceeded its bounded budget")
        # The writer holds a RESERVED lock; a separate read-only connection
        # copies the committed v1 snapshot before any migration write.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=ATTRIBUTION_BUSY_SECONDS)) as source, closing(
            sqlite3.connect(backup.as_uri() + "?mode=rw", uri=True,
                            timeout=ATTRIBUTION_BUSY_SECONDS)) as target:
            source.execute("PRAGMA query_only=ON")
            source.backup(target, pages=128, progress=progress, sleep=0.01)
            target.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
            _attribution_require(target.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                                 and _retention_state(target) == (1, None)
                                 and _attribution_key(target) == _attribution_key(db),
                                 "Retention recovery copy verification failed")
            for table in ("workspaces", "associations", "events"):
                _attribution_require(target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] ==
                                     db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                                     "Retention recovery copy verification failed")
        with backup.open("rb") as recovery:
            os.fsync(recovery.fileno())
        directory = os.open(backup.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        verified = True
    finally:
        if not verified:
            # Remove only the new incomplete copy we own, never an existing backup.
            backup.unlink(missing_ok=True)


def attribution_retention(root, action, *, home=None, now=None):
    """Native owner-only activation; no implicit migration from readers or hooks."""
    root, repo, _ = _attribution_workspace(root)
    home = Path(home if home is not None else Path.home()).absolute()
    now = now or datetime.now(timezone.utc)
    _attribution_require(now.tzinfo is not None and action in ("retention-status", "retention-upgrade"),
                         "Invalid retention request")
    upgrade = action == "retention-upgrade"
    try:
        with _attribution_store(home, write=upgrade) as db:
            if db is None:
                return {"status": "disabled"}
            if not upgrade:
                db.execute("BEGIN")
                _, current = _attribution_workspace_row(db, root, repo)
                if current is None or not current["active"]:
                    return {"status": "disabled"}
                return _retention_volume(db, now, home)
            with _attribution_transaction(db):
                _, current = _attribution_workspace_row(db, root, repo)
                if current is None or not current["active"]:
                    return {"status": "disabled"}
                volume = _retention_volume(db, now, home)
                if volume["schemaVersion"] == 2:
                    return volume
                _attribution_require(volume["events"] <= ATTRIBUTION_MAX_EVENTS
                                     and volume["associations"] <= ATTRIBUTION_MAX_EVENTS,
                                     "Retention capacity exceeded; history preserved")
                actual = {row[0] for row in db.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")}
                _attribution_require(actual == set(_ATTRIBUTION_DDL)
                                     and db.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1,
                                     "Unexpected version-1 attribution schema")
                _attribution_key(db)
                _retention_backup(home, db, volume)
                floor = _attribution_stamp(now - timedelta(days=ATTRIBUTION_RETENTION_DAYS))
                db.execute("INSERT INTO meta VALUES (?,?)", (_RETENTION_FLOOR, floor))
                db.execute("PRAGMA user_version=2")
                policy, _, _ = _retention_policy(db, now)
                volume.pop("retentionDays", None)
                return {**volume, **policy, "status": "ok", "recoveryCopy": "verified"}
    except AttributionError as error:
        return {"status": "unavailable", "historyPreserved": True, "reason": str(error)}
    except (OSError, sqlite3.Error):
        return {"status": "unavailable", "historyPreserved": True}


def attribution_cli(root: Path, args: Any) -> int | None:
    """Shared routing; None preserves the existing legacy usage path."""
    cockpit = getattr(args, "cockpit_report", None)
    if cockpit is not None:
        _attribution_require(args.json and not (args.summary or args.all_workspaces or
                             args.db is not None or args.days is not None or args.issue is not None
                             or args.workstation or args.attribution or args.attribution_report),
                             "Cockpit report requires --json and no legacy usage switches")
        print(json.dumps(cockpit_report(root, _cockpit_request(cockpit)), sort_keys=True))
        return 0
    action = getattr(args, "attribution", None)
    setup_status = getattr(args, "attribution_setup_status", False)
    setup_repository = getattr(args, "attribution_setup_enable", None)
    if setup_status:
        action = "setup-status"
    elif setup_repository is not None:
        action = "enable"
    report = getattr(args, "attribution_report", False)
    issue = getattr(args, "issue", None)
    workstation = getattr(args, "workstation", False)
    if not action and not report:
        _attribution_require(issue is None and not workstation, "Attribution report option required")
        return None
    _attribution_require(not (action and report) and not (
        args.summary or args.all_workspaces or args.db is not None or args.days is not None
    ), "Attribution does not accept legacy usage switches")
    _attribution_require(not action or (issue is None and not workstation),
                         "Report scope requires --attribution-report")
    if action in ("retention-status", "retention-upgrade"):
        result = attribution_retention(root, action)
    elif action:
        result = attribution_setup(root, action, setup_repository=setup_repository)
    else:
        result = attribution_report(root, issue=issue, workstation=workstation)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print("Copilot Issue attribution: " + result["status"])
        if "totals" in result:
            total = result["totals"]
            cost = "unknown" if total["usdEquivalent"] is None else f"~${total['usdEquivalent']:.4f}"
            print(f"Observed cost {cost}; tokens {total['tokens']}; sessions {total['sessions']}")
            print(f"Refresh: {result['refresh']['status']}; observed Copilot only, not billed charges")
            coverage = result["coverage"]
            print(f"Scope coverage: {coverage['attributedCalls']} attributed; "
                  f"{coverage['unattributedCalls']} unattributed observed calls")
            for name in ("models", "phases", "sessions", "issues"):
                print(name.capitalize() + ":")
                for row in result[name]:
                    if name == "issues":
                        label = row["repo"] + "#" + str(row["issue"] if row["issue"] is not None else "unattributed")
                    else:
                        label = row.get({"models": "model", "phases": "phase", "sessions": "session"}[name]) or "unknown"
                    print(f"  {label} — {row['tokens']} tokens; {row['calls']} calls; "
                          f"USD {row['usdEquivalent'] if row['usdEquivalent'] is not None else 'unknown'}")
                if result[name + "Truncated"]:
                    print("  Additional breakdown rows omitted; totals include them.")
        elif "hook" in result:
            print("Hook: " + result["hook"])
        elif "events" in result:
            print(json.dumps(result, sort_keys=True))
        if result.get("schemaVersion") == 2:
            print("24-calendar-month retention; earliest eligible history: " +
                  result["retentionPolicy"]["historyStart"])
    return 2 if not setup_status and (result["status"] in (
        "unavailable", "hook-conflict", "hook-missing")
        or action == "retention-upgrade" and result["status"] != "ok") else 0


def _attribution_unique_json(pairs: list[tuple]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise AttributionError("Ambiguous hook payload")
        value[key] = item
    return value


def _attribution_hook_main(argv: list[str]) -> None:
    try:
        if len(argv) == 2 and argv[0] == "--attribution-hook":
            raw = sys.stdin.buffer.read(ATTRIBUTION_HOOK_LIMIT + 1)
            if len(raw) <= ATTRIBUTION_HOOK_LIMIT:
                attribution_hook(Path.cwd(), argv[1], json.loads(raw, object_pairs_hook=_attribution_unique_json))
    except Exception:
        # The hook must never surface private payloads or block development.
        pass
    print("{}")


if __name__ == "__main__":
    _attribution_hook_main(sys.argv[1:])
