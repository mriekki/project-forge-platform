"""Opt-in local Copilot usage reporting; no AI calls or network transport."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from billing import parse_personal_ai_usage_csv
from native import read_native_files, repository_identity
from reporting import MAX_BYTES, SOURCE, UsageError, _day, _label, decode_snapshot, encode_snapshot, household_report
from store import UsageStore, _private


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_directory() -> Path:
    return Path.home() / ".project-forge" / "copilot-usage"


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
    with UsageStore(directory, create=args.command in {"configure", "household-import", "billing-import"}) as store:
        if args.command == "configure":
            return configure(store, args)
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
            if not cfg["enabled"]:
                raise UsageError("Refresh disabled; configure explicitly to resume")
            events, coverage, excluded = read_native_files(
                [Path(path) for path in cfg["paths"]], cfg["projects"]
            )
            counts = store.record(events, projects=set(cfg["projects"].values()), excluded_groups=excluded)
            store.retain(datetime.now(timezone.utc).date())
            with store.db:
                store._put_metadata("last_refresh", now())
                store._put_metadata("coverage", json.dumps(coverage))
            return {"observations": counts, "coverage": coverage, "native_collection": "not-inspected"}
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=str(default_directory()))
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure", help="Explicit opt-in for the selected local export files")
    setup.add_argument("--developer", required=True)
    setup.add_argument("--project", action="append", required=True, help="alias=owner/repository")
    setup.add_argument("--trace", action="append", required=True)
    probe = commands.add_parser("probe", help="Check selected native files without storing any observations")
    probe.add_argument("--project", action="append", required=True, help="alias=owner/repository")
    probe.add_argument("--trace", action="append", required=True)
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
    except UsageError as error:
        print(f"Usage reporting: {error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError):
        # OS/SQLite error messages can expose private paths or values.
        print("Usage reporting: local input or storage unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
