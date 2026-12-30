"""Read-only, metadata-only reporting for the local Copilot session store."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import closing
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
