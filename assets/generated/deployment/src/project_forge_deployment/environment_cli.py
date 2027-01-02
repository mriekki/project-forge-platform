"""CLI for portable SSH target profiles and independent access onboarding."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .errors import DeploymentKitError
from .home_lab import HOME_LAB_BOOTSTRAP_PHRASE, apply_home_lab_bootstrap, plan_home_lab_bootstrap
from .portable_profile import apply_import, export_bundle, load_bundle, plan_import, write_bundle
from .profile_migration import PERSONAL_PROFILE_MIGRATION_PHRASE, migrate_current_workstation
from .profile_repository import (
    PERSONAL_PROFILE_WRITE_PHRASE,
    ensure_profile_repository,
    publish_profile,
    repository_status,
    sync_profile,
)


LOCAL_PROFILE_IMPORT_PHRASE = "[LOCAL PROFILE IMPORT]"


def _print(value: Any, *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                print(f"{key}: {json.dumps(item, sort_keys=True)}")
            else:
                print(f"{key}: {item}")
        return
    print(value)


def _confirm(args: argparse.Namespace, phrase: str, action: str) -> None:
    if getattr(args, "yes", False):
        return
    entered = input(f"Type {phrase} to {action}: ").strip()
    if entered != phrase:
        raise DeploymentKitError(f"{action.capitalize()} was not authorized.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project-forge-deploy environment")
    groups = parser.add_subparsers(dest="group", required=True)

    profile = groups.add_parser("profile", help="Personal/portable non-secret target profile operations")
    profile_sub = profile.add_subparsers(dest="command", required=True)

    status = profile_sub.add_parser("status", help="Inspect the authenticated developer's private project-forge-profile repository")
    status.add_argument("--json", action="store_true")

    ensure = profile_sub.add_parser(
        "ensure",
        help="Create/initialize the authenticated developer's private project-forge-profile repository when missing",
    )
    ensure.add_argument("--json", action="store_true")
    ensure.add_argument("--yes", action="store_true")

    migrate = profile_sub.add_parser(
        "migrate",
        help="One-time adoption of this workstation's existing target definitions into the personal profile model",
    )
    migrate.add_argument("--json", action="store_true")
    migrate.add_argument("--yes", action="store_true")

    sync = profile_sub.add_parser(
        "sync",
        help="Fetch/validate the personal profile, update last-known-good cache, and optionally import missing definitions",
    )
    sync.add_argument("--apply", action="store_true", help="Create only missing non-conflicting local target profiles")
    sync.add_argument("--json", action="store_true")

    publish = profile_sub.add_parser(
        "publish",
        help="Merge new non-conflicting local target definitions into the private personal profile",
    )
    publish.add_argument("--json", action="store_true")
    publish.add_argument("--yes", action="store_true")

    export = profile_sub.add_parser("export", help="Export sanitized target definitions to a portable bundle")
    export.add_argument("--target", action="append", default=[])
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--json", action="store_true")

    preview = profile_sub.add_parser("preview-import", help="Preview a portable bundle without writing local profiles")
    preview.add_argument("bundle", type=Path)
    preview.add_argument("--json", action="store_true")

    apply = profile_sub.add_parser("import", help="Import only non-conflicting portable target definitions")
    apply.add_argument("bundle", type=Path)
    apply.add_argument("--json", action="store_true")
    apply.add_argument("--yes", action="store_true")

    home_lab = groups.add_parser(
        "home-lab",
        help="Password-assisted one-time SSH bootstrap followed by strict per-workstation key access",
    )
    home_lab_sub = home_lab.add_subparsers(dest="command", required=True)
    for command in ("plan", "bootstrap"):
        sub = home_lab_sub.add_parser(command)
        sub.add_argument("name")
        sub.add_argument("--host-name", required=True)
        sub.add_argument("--user", required=True)
        sub.add_argument("--port", type=int, default=22)
        sub.add_argument("--ssh-alias")
        sub.add_argument("--address", help="Optional exact temporary IP; stable host identity remains --host-name/alias")
        sub.add_argument(
            "--protect-key-with-passphrase",
            action="store_true",
            help="Let ssh-keygen prompt locally for a key passphrase; default Home Lab key is unencrypted",
        )
        sub.add_argument("--json", action="store_true")
        if command == "bootstrap":
            sub.add_argument("--yes", action="store_true")

    return parser


def _home_lab_plan(args: argparse.Namespace) -> dict[str, Any]:
    return plan_home_lab_bootstrap(
        args.name,
        host_name=args.host_name,
        user=args.user,
        port=args.port,
        ssh_alias=args.ssh_alias,
        address=args.address,
        protect_key_with_passphrase=args.protect_key_with_passphrase,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.group == "profile" and args.command == "status":
            _print(repository_status(), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "ensure":
            _print(repository_status(), as_json=False)
            _confirm(args, PERSONAL_PROFILE_WRITE_PHRASE, "create/initialize the private personal Project Forge profile when needed")
            _print(ensure_profile_repository(), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "migrate":
            _confirm(args, PERSONAL_PROFILE_MIGRATION_PHRASE, "migrate this workstation to the personal Project Forge profile model")
            _print(migrate_current_workstation(), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "sync":
            _print(sync_profile(apply=args.apply), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "publish":
            _confirm(args, PERSONAL_PROFILE_WRITE_PHRASE, "publish non-secret target definitions to the private personal Project Forge profile")
            _print(publish_profile(), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "export":
            bundle = export_bundle(args.target or None)
            path = write_bundle(bundle, args.output)
            _print({"path": str(path), "targets": [item["targetName"] for item in bundle["targets"]]}, as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "preview-import":
            _print(plan_import(load_bundle(args.bundle)), as_json=args.json)
            return 0
        if args.group == "profile" and args.command == "import":
            plan = plan_import(load_bundle(args.bundle))
            _print(plan, as_json=False)
            if plan["hasConflicts"]:
                raise DeploymentKitError("Import conflicts must be resolved explicitly; no local profiles were changed.")
            _confirm(args, LOCAL_PROFILE_IMPORT_PHRASE, "import these portable target definitions")
            _print(apply_import(plan), as_json=args.json)
            return 0
        if args.group == "home-lab":
            plan = _home_lab_plan(args)
            _print(plan, as_json=args.json if args.command == "plan" else False)
            if args.command == "plan":
                return 0
            _confirm(args, HOME_LAB_BOOTSTRAP_PHRASE, f"bootstrap Home Lab access for target {args.name}")
            _print(
                apply_home_lab_bootstrap(
                    plan,
                    protect_key_with_passphrase=args.protect_key_with_passphrase,
                ),
                as_json=args.json,
            )
            return 0
        raise DeploymentKitError("Unsupported environment command.")
    except DeploymentKitError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


__all__ = ["build_parser", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
