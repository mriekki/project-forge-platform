"""CLI for loopback-only workstation application deployment."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from typing import Any

from .errors import DeploymentKitError
from .local_runtime import (
    PRODUCTION_APP_DEPLOY_WRITE_PHRASE,
    apply_local_deploy,
    local_deploy_write_phrase,
    local_inventory,
    plan_local_deploy,
)
from .local_spec import normalize_workstation_spec
from .local_sqlite import ensure_local_sqlite, local_sqlite_status
from .local_volume import identity as volume_identity
from .local_volume_runtime import stop as stop_volume_runtime
from .local_volume_sqlite import operation as volume_operation


LOCAL_SQLITE_ENSURE_WRITE_PHRASE = "[LOCAL SQLITE ENSURE]"
WORKSTATION_GATEWAY_WRITE_PHRASE = "[WORKSTATION GATEWAY WRITE]"


def _print(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
    elif isinstance(value, dict):
        for key, item in value.items():
            print(f"{key}: {json.dumps(item, sort_keys=True) if isinstance(item, (dict, list)) else item}")
    else:
        print(value)


def _parse_env(items: list[str]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for item in items:
        if "=" not in item:
            raise DeploymentKitError("--env entries must use NAME=value form.")
        key, value = item.split("=", 1)
        result.append((key, value))
    return result


def _parse_mapping(value: str) -> dict[str, int]:
    try:
        left, right = value.split(":")
        return {"hostPort": int(left), "runtimePort": int(right)}
    except (ValueError, TypeError) as error:
        raise DeploymentKitError("--additional-port requires HOST_PORT:RUNTIME_PORT.") from error


def _parse_mount(value: str) -> dict[str, str]:
    try:
        left, right = value.split("::", 1)
        if not left or not right:
            raise ValueError("empty path")
        return {"source": left, "target": right}
    except ValueError as error:
        raise DeploymentKitError("--read-only-mount requires SOURCE::TARGET.") from error


def _confirm(args: argparse.Namespace, phrase: str, action: str, *, json_output: bool = False) -> None:
    if getattr(args, "yes", False):
        return
    prompt = f"Type {phrase} to {action}: "
    if json_output:
        print(prompt, end="", file=sys.stderr, flush=True)
        entered = input().strip()
    else:
        entered = input(prompt).strip()
    if entered != phrase:
        raise DeploymentKitError(f"{action.capitalize()} was not authorized.")


def _print_trust_preview(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True), file=sys.stderr)
    else:
        _print(value, as_json=False)


def _add_sqlite_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--owner-repo", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--app-slug", required=True)
    parser.add_argument("--database-file", required=True)
    parser.add_argument("--json", action="store_true")


def _add_https_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--owner-repo", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--app-slug", required=True)


def _add_gateway_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--owner-repo", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--app-slug", required=True)


def _add_https_spec(parser: argparse.ArgumentParser) -> None:
    _add_https_identity(parser)
    parser.add_argument("--image", required=True)
    parser.add_argument("--runtime-port", type=int, default=8080)
    parser.add_argument("--health-path", default="/api/auth/me")
    parser.add_argument("--run-as", default="1654:1654")
    parser.add_argument("--enrollment-phase", choices=("capture", "serve"))
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--read-only-mount", action="append", default=[], metavar="SOURCE::TARGET")
    parser.add_argument(
        "--require-persistence-initialization",
        action="store_true",
        help="Require verified explicit SQLite initialization before HTTPS runtime startup",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project-forge-deploy local")
    sub = parser.add_subparsers(dest="command", required=True)

    inventory = sub.add_parser(
        "inventory",
        help="Read Project Forge-owned workstation application runtime evidence without writes",
    )
    inventory.add_argument("--json", action="store_true")

    sqlite_status = sub.add_parser(
        "sqlite-status",
        help="Inspect one Project Forge-owned workstation SQLite database without writes",
    )
    _add_sqlite_identity(sqlite_status)

    sqlite_ensure = sub.add_parser(
        "sqlite-ensure",
        help="Create a missing Project Forge-owned workstation SQLite database non-destructively",
    )
    _add_sqlite_identity(sqlite_ensure)
    sqlite_ensure.add_argument("--yes", action="store_true")

    sqlite_volume = sub.add_parser("sqlite-volume", help="Manage explicitly prepared workstation SQLite volumes")
    volume_actions = sqlite_volume.add_subparsers(dest="volume_action", required=True)
    for action in ("status", "first-install", "backup", "migrate", "rollback-check", "restore-isolated", "stop"):
        command = volume_actions.add_parser(action)
        _add_sqlite_identity(command)
        command.add_argument("--run-as", required=True)
        command.add_argument("--production", action="store_true")
        if action not in ("status", "stop"):
            command.add_argument("--image", required=True)
            command.add_argument("--maintenance-env", action="append", default=[], metavar="NAME=VALUE",
                                 help="Non-secret image maintenance input; repeat as needed")
        if action != "status":
            command.add_argument("--yes", action="store_true")
        if action in ("first-install", "restore-isolated"):
            command.add_argument("--helper-image", required=True)
        if action == "migrate":
            command.add_argument("--backup-image", required=True)
        if action == "restore-isolated":
            command.add_argument("--source-app-slug", required=True)
            command.add_argument("--source-environment", required=True)
            command.add_argument("--backup-id", required=True)

    deploy = sub.add_parser(
        "deploy",
        help="Deploy one immutable application container bound only to loopback",
    )
    deploy.add_argument("--owner-repo", required=True)
    deploy.add_argument("--environment", required=True)
    deploy.add_argument(
        "--production",
        action="store_true",
        help="Classify this named environment as Production even when its name is not literally 'production'",
    )
    deploy.add_argument("--app-slug", required=True)
    deploy.add_argument("--container-name", required=True)
    deploy.add_argument("--image", required=True)
    deploy.add_argument("--runtime-port", type=int, required=True)
    deploy.add_argument("--host-port", type=int, required=True)
    deploy.add_argument("--health-path", required=True)
    deploy.add_argument("--run-as", required=True)
    deploy.add_argument("--persistence-mode", choices=("none", "directory", "named-volume"), required=True)
    deploy.add_argument("--data-container-path")
    deploy.add_argument("--database-file")
    deploy.add_argument("--maintenance-env", action="append", default=[], metavar="NAME=VALUE",
                        help="Non-secret named-volume image maintenance input; repeat as needed")
    deploy.add_argument("--env", action="append", default=[])
    deploy.add_argument("--additional-port", action="append", default=[], metavar="HOST_PORT:RUNTIME_PORT")
    deploy.add_argument("--read-only-mount", action="append", default=[], metavar="SOURCE::TARGET")
    deploy.add_argument("--json", action="store_true")
    deploy.add_argument("--yes", action="store_true")

    https = sub.add_parser(
        "https",
        help="Opt-in WSL2 localhost HTTPS ingress for one Auth Kit workstation application",
    )
    https_actions = https.add_subparsers(dest="https_command", required=True)
    for action in ("enroll-plan", "enroll-apply"):
        enrollment = https_actions.add_parser(action, help="Plan or confirm one captured Auth administrator")
        _add_https_identity(enrollment)
        enrollment.add_argument("--capture-id", required=True)
        if action == "enroll-apply":
            enrollment.add_argument("--plan-sha256", required=True)
        enrollment.add_argument("--json", action="store_true")
    for action in ("stop-plan", "stop-apply", "maintenance-plan", "maintenance-apply"):
        custody = https_actions.add_parser(action, help="Plan or apply exact enrolled local Auth custody")
        _add_https_identity(custody)
        if action.startswith("maintenance-"):
            custody.add_argument("--capability", required=True)
        if action.endswith("-apply"):
            custody.add_argument("--plan-sha256", required=True)
        custody.add_argument("--json", action="store_true")
    https_status = https_actions.add_parser("status", help="Inspect local Auth HTTPS resources and trust state")
    _add_https_identity(https_status)
    https_status.add_argument("--json", action="store_true")
    for action in ("rollout-status", "rollout-prepare", "rollout-apply", "rollout-stop-prepare", "rollout-stop-apply"):
        rollout = https_actions.add_parser(action, help="Observe dedicated enrolled HTTPS rollout evidence")
        _add_https_identity(rollout)
        if action in {"rollout-prepare", "rollout-apply"}:
            rollout.add_argument("--image", required=True, help="Exact locally built successor image ID")
            rollout.add_argument("--source-commit", required=True, help="Exact source commit of the build")
        if action.endswith("-apply"):
            rollout.add_argument("--expected-state", required=True, help="Exact subject confirmed by the operator")
        rollout.add_argument("--json", action="store_true")
    https_plan = https_actions.add_parser("plan", help="Create a read-only local Auth HTTPS deployment plan")
    _add_https_spec(https_plan)
    https_plan.add_argument("--json", action="store_true")
    https_apply = https_actions.add_parser("apply", help="Apply a reviewed local Auth HTTPS plan")
    _add_https_spec(https_apply)
    https_apply.add_argument("--plan-sha256", help="Reviewed deployment plan digest for explicit persistence")
    https_apply.add_argument("--json", action="store_true")
    https_init_plan = https_actions.add_parser(
        "init-plan",
        help="Create a read-only plan for explicit local Auth SQLite initialization",
    )
    _add_https_identity(https_init_plan)
    https_init_plan.add_argument("--image", required=True)
    https_init_plan.add_argument("--maintenance-contract", required=True)
    https_init_plan.add_argument("--json", action="store_true")
    https_init_apply = https_actions.add_parser(
        "init-apply",
        help="Initialize only the exact owned local Auth SQLite volume",
    )
    _add_https_identity(https_init_apply)
    https_init_apply.add_argument("--image", required=True)
    https_init_apply.add_argument("--maintenance-contract", required=True)
    https_init_apply.add_argument("--plan-sha256", required=True)
    https_init_apply.add_argument("--json", action="store_true")
    https_init_check = https_actions.add_parser(
        "init-check",
        help="Run a read-only compatibility check for initialized local Auth SQLite",
    )
    _add_https_identity(https_init_check)
    https_init_check.add_argument("--image", required=True)
    https_init_check.add_argument("--maintenance-contract", required=True)
    https_init_check.add_argument("--json", action="store_true")
    https_init_reconcile = https_actions.add_parser(
        "init-reconcile",
        help="Reconcile a provably completed local Auth SQLite initialization without retrying it",
    )
    _add_https_identity(https_init_reconcile)
    https_init_reconcile.add_argument("--image", required=True)
    https_init_reconcile.add_argument("--maintenance-contract", required=True)
    https_init_reconcile.add_argument("--json", action="store_true")
    https_init_recover_plan = https_actions.add_parser(
        "init-recover-plan",
        help="Create a read-only plan to recover exact empty protected enrollment volumes",
    )
    _add_https_identity(https_init_recover_plan)
    https_init_recover_plan.add_argument("--image", required=True)
    https_init_recover_plan.add_argument("--maintenance-contract", required=True)
    https_init_recover_plan.add_argument("--json", action="store_true")
    https_init_recover_apply = https_actions.add_parser(
        "init-recover-apply",
        help="Verify and re-arm exact empty protected enrollment volumes",
    )
    _add_https_identity(https_init_recover_apply)
    https_init_recover_apply.add_argument("--image", required=True)
    https_init_recover_apply.add_argument("--maintenance-contract", required=True)
    https_init_recover_apply.add_argument("--plan-sha256", required=True)
    https_init_recover_apply.add_argument("--json", action="store_true")
    trust_status = https_actions.add_parser("trust-status", help="Inspect the exact Windows CurrentUser CA root")
    _add_https_identity(trust_status)
    trust_status.add_argument("--json", action="store_true")
    trust_install = https_actions.add_parser("trust-install", help="Install the app-scoped CA root after authorization")
    _add_https_identity(trust_install)
    trust_install.add_argument("--json", action="store_true")
    trust_remove = https_actions.add_parser("trust-remove", help="Remove only the exact recorded CA thumbprint")
    _add_https_identity(trust_remove)
    trust_remove.add_argument("--thumbprint", required=True)
    trust_remove.add_argument("--json", action="store_true")
    trust_reconcile = https_actions.add_parser(
        "trust-reconcile", help="Reconcile an interrupted or legacy Windows trust operation"
    )
    _add_https_identity(trust_reconcile)
    trust_reconcile.add_argument(
        "--action", required=True,
        choices=("checkpoint", "absent", "keep-unowned", "remove-uncertain", "bind-project",
                 "bind-completed", "restore-project"),
    )
    trust_reconcile.add_argument("--thumbprint", required=True)
    trust_reconcile.add_argument("--windows-sid", required=True)
    trust_reconcile.add_argument("--json", action="store_true")
    https_remove = https_actions.add_parser("remove", help="Stop the app and remove its exact HTTPS resources")
    _add_https_identity(https_remove)
    https_remove.add_argument("--json", action="store_true")
    https_reset = https_actions.add_parser("reset", help="Delete only the exact disposable enrolled runtime and its data")
    _add_https_identity(https_reset)
    https_reset.add_argument("--json", action="store_true")
    https_recover = https_actions.add_parser("recover", help="Clean an exact partial or blocked HTTPS lifecycle")
    _add_https_identity(https_recover)
    https_recover.add_argument("--plan-sha256", help="Reviewed exact stop-only enrollment recovery digest")
    https_recover.add_argument("--json", action="store_true")

    gateway = sub.add_parser(
        "gateway",
        help="Manage the shared loopback-only multi-application workstation gateway",
    )
    gateway_actions = gateway.add_subparsers(dest="gateway_command", required=True)
    gateway_status = gateway_actions.add_parser("status", help="Verify gateway, route and live Caddy state")
    gateway_status.add_argument("--json", action="store_true")
    gateway_plan = gateway_actions.add_parser("plan", help="Create a read-only application route plan")
    _add_gateway_identity(gateway_plan)
    gateway_plan.add_argument("--authority", required=True)
    gateway_plan.add_argument("--app-port", type=int, default=8080)
    gateway_plan.add_argument("--json", action="store_true")
    gateway_apply = gateway_actions.add_parser("apply", help="Apply an exact reviewed application route plan")
    _add_gateway_identity(gateway_apply)
    gateway_apply.add_argument("--authority", required=True)
    gateway_apply.add_argument("--app-port", type=int, default=8080)
    gateway_apply.add_argument("--plan-sha256", required=True)
    gateway_apply.add_argument("--yes", action="store_true")
    gateway_apply.add_argument("--json", action="store_true")
    gateway_reconcile_plan = gateway_actions.add_parser(
        "reconcile-plan", help="Create a read-only plan for exact gateway reconciliation"
    )
    gateway_reconcile_plan.add_argument("--json", action="store_true")
    gateway_reconcile = gateway_actions.add_parser(
        "reconcile", help="Reconcile the exact reviewed gateway state"
    )
    gateway_reconcile.add_argument("--plan-sha256", required=True)
    gateway_reconcile.add_argument("--yes", action="store_true")
    gateway_reconcile.add_argument("--json", action="store_true")
    gateway_remove_plan = gateway_actions.add_parser(
        "remove-plan", help="Create a read-only plan to remove one application route"
    )
    _add_gateway_identity(gateway_remove_plan)
    gateway_remove_plan.add_argument("--json", action="store_true")
    gateway_remove = gateway_actions.add_parser("remove", help="Remove one exact reviewed application route")
    _add_gateway_identity(gateway_remove)
    gateway_remove.add_argument("--plan-sha256", required=True)
    gateway_remove.add_argument("--yes", action="store_true")
    gateway_remove.add_argument("--json", action="store_true")
    return parser


def _gateway_plan_view(plan: dict[str, Any]) -> dict[str, Any]:
    from . import shared_gateway_core

    return {
        **plan,
        "planSha256": hashlib.sha256(shared_gateway_core.canonical_json(plan)).hexdigest(),
    }


def _local_gateway_main(args: argparse.Namespace) -> int:
    from . import workstation_gateway

    root = workstation_gateway.gateway_root()
    if args.gateway_command == "status":
        _print(workstation_gateway.observe_gateway_status(root), as_json=args.json)
        return 0

    if args.gateway_command in {"plan", "apply"}:
        route_plan = workstation_gateway.plan_route(
            owner_repo=args.owner_repo,
            app_slug=args.app_slug,
            environment=args.environment,
            authority=args.authority,
            app_port=args.app_port,
            root=root,
        )
        plan = _gateway_plan_view({
            "route": route_plan["route"],
            "gateway": route_plan["gateway"],
            "alreadyRegistered": route_plan["alreadyRegistered"],
            "applicationNetwork": workstation_gateway.application_network_attachment(route_plan["route"]),
        })
        _print(plan, as_json=args.json)
        if args.gateway_command == "plan":
            return 0
        if args.plan_sha256 != plan["planSha256"]:
            raise DeploymentKitError("The reviewed workstation gateway route plan changed.")
        _confirm(
            args,
            WORKSTATION_GATEWAY_WRITE_PHRASE,
            f"apply {args.app_slug} ({args.environment}) on the workstation gateway",
            json_output=args.json,
        )
        callbacks = workstation_gateway.docker_callbacks(root, route_plan["gateway"])
        result = workstation_gateway.apply_route(
            root,
            route_plan["route"],
            route_plan["gateway"]["ingress"],
            validate=callbacks[0],
            reconcile_compose=callbacks[1],
            reload_config=callbacks[2],
        )
        _print(
            {**result, "applicationNetwork": plan["applicationNetwork"]},
            as_json=args.json,
        )
        return 0

    if args.gateway_command in {"reconcile-plan", "reconcile"}:
        reconcile_plan, callback_state = workstation_gateway.gateway_reconcile_plan(root)
        if reconcile_plan["gateway"] is None and reconcile_plan["pendingRecovery"] is None:
            _print({"state": "uninitialized", "mutated": False}, as_json=args.json)
            return 0
        plan = _gateway_plan_view(reconcile_plan)
        _print(plan, as_json=args.json)
        if args.gateway_command == "reconcile-plan":
            return 0
        if args.plan_sha256 != plan["planSha256"]:
            raise DeploymentKitError("The reviewed workstation gateway reconcile plan changed.")
        _confirm(
            args,
            WORKSTATION_GATEWAY_WRITE_PHRASE,
            "reconcile workstation gateway resources and Caddy configuration",
            json_output=args.json,
        )
        if callback_state is None:
            raise DeploymentKitError("Pending gateway recovery has no canonical callback state.")
        callbacks = workstation_gateway.docker_callbacks(root, callback_state)
        _print(
            workstation_gateway.reconcile_gateway(
                root,
                validate=callbacks[0],
                reconcile_compose=callbacks[1],
                reload_config=callbacks[2],
                expected_plan=reconcile_plan,
            ),
            as_json=args.json,
        )
        return 0

    identity = workstation_gateway.gateway_core.application_identity(
        args.owner_repo, args.app_slug, args.environment
    )
    state = workstation_gateway.load_gateway_state(root)
    route = state["routes"].get(identity["slotKey"]) if state is not None else None
    plan = _gateway_plan_view({
        "slotKey": identity["slotKey"],
        "route": route,
        "gateway": state,
    })
    _print(plan, as_json=args.json)
    if args.gateway_command == "remove-plan":
        return 0
    if route is None or state is None:
        _print({"state": "absent", "slotKey": identity["slotKey"]}, as_json=args.json)
        return 0
    if args.plan_sha256 != plan["planSha256"]:
        raise DeploymentKitError("The reviewed workstation gateway removal plan changed.")
    _confirm(
        args,
        WORKSTATION_GATEWAY_WRITE_PHRASE,
        f"remove {args.app_slug} ({args.environment}) from the workstation gateway",
        json_output=args.json,
    )
    callbacks = workstation_gateway.docker_callbacks(root, state)
    _print(
        workstation_gateway.remove_route(
            root,
            identity["slotKey"],
            validate=callbacks[0],
            reconcile_compose=callbacks[1],
            reload_config=callbacks[2],
        ),
        as_json=args.json,
    )
    return 0


def _local_https_main(args: argparse.Namespace) -> int:
    from . import local_https_auth

    identity = {
        "owner_repo": args.owner_repo,
        "app_slug": args.app_slug,
        "environment": args.environment,
    }
    if args.https_command == "status":
        _print(local_https_auth.local_https_auth_status_for_identity(**identity), as_json=args.json)
        return 0
    owner = {"ownerRepo": args.owner_repo, "appSlug": args.app_slug, "environment": args.environment}
    if args.https_command.startswith("rollout-"):
        from . import local_rollout

        if args.https_command == "rollout-apply":
            evidence = local_rollout.apply(owner, args.image, args.source_commit, args.expected_state)
            _print(evidence, as_json=args.json)
            return 1 if evidence["failedStep"] is not None else 0
        if args.https_command == "rollout-status":
            evidence = local_rollout.status(owner)
        elif args.https_command == "rollout-stop-prepare":
            evidence = local_rollout.prepare_stop(owner)
        elif args.https_command == "rollout-stop-apply":
            evidence = local_rollout.apply_stop(owner, args.expected_state)
        else:
            evidence = local_rollout.prepare(owner, args.image, args.source_commit)
        _print(evidence, as_json=args.json)
        return 0
    if args.https_command in {"stop-plan", "stop-apply", "maintenance-plan", "maintenance-apply"}:
        capability_path = getattr(args, "capability", None)
        plan = local_https_auth.plan_local_https_auth_custody(owner, capability_path=capability_path)
        if args.https_command.endswith("-plan"):
            _print(plan, as_json=args.json)
            return 0
        if args.plan_sha256 != plan["planSha256"]:
            raise DeploymentKitError("The reviewed enrolled custody plan changed.")
        _print_trust_preview(plan, as_json=args.json)
        phrase = (local_https_auth.LOCAL_HTTPS_AUTH_MAINTENANCE_PHRASE if capability_path is not None
                  else local_https_auth.LOCAL_HTTPS_AUTH_STOP_PHRASE)
        _confirm(args, phrase, f"apply exact enrolled Auth custody for {args.app_slug}", json_output=args.json)
        _print(local_https_auth.apply_local_https_auth_custody(plan, capability_path=capability_path),
               as_json=args.json)
        return 0
    if args.https_command in {"enroll-plan", "enroll-apply"}:
        plan = local_https_auth.plan_local_https_auth_enrollment(owner, args.capture_id)
        _print(plan, as_json=args.json)
        if args.https_command == "enroll-plan":
            return 0
        if args.plan_sha256 != plan["planSha256"]:
            raise DeploymentKitError("The reviewed enrollment plan changed.")
        _confirm(args, local_https_auth.LOCAL_HTTPS_AUTH_ENROLL_WRITE_PHRASE,
                 f"stop capture and confirm the exact selected Auth administrator for {args.app_slug}")
        _print(local_https_auth.apply_local_https_auth_enrollment(plan), as_json=args.json)
        return 0
    if args.https_command in {
        "init-plan", "init-apply", "init-check", "init-reconcile",
        "init-recover-plan", "init-recover-apply",
    }:
        maintenance = local_https_auth.normalize_local_https_auth_maintenance_spec(
            owner_repo=args.owner_repo,
            environment=args.environment,
            app_slug=args.app_slug,
            image=args.image,
            maintenance_contract=args.maintenance_contract,
        )
        if args.https_command == "init-reconcile":
            _confirm(
                args,
                local_https_auth.LOCAL_HTTPS_AUTH_RECOVER_PHRASE,
                f"reconcile local HTTPS Auth persistence for {args.app_slug} ({args.environment})",
            )
            _print(local_https_auth.reconcile_local_https_auth_initialization(maintenance), as_json=args.json)
            return 0
        if args.https_command in {"init-recover-plan", "init-recover-apply"}:
            plan = local_https_auth.plan_local_https_auth_initialization_recovery(maintenance)
            _print(plan, as_json=args.json)
            if args.https_command == "init-recover-plan":
                return 0
            if args.plan_sha256 != plan["planSha256"]:
                raise DeploymentKitError(
                    "The approved recovery plan changed; review a fresh init-recover-plan before applying."
                )
            _confirm(
                args,
                local_https_auth.LOCAL_HTTPS_AUTH_RECOVER_PHRASE,
                f"recover only empty protected local HTTPS Auth persistence for {args.app_slug} ({args.environment})",
            )
            _print(local_https_auth.apply_local_https_auth_initialization_recovery(plan), as_json=args.json)
            return 0
        plan = local_https_auth.plan_local_https_auth_initialization(maintenance)
        _print(plan, as_json=args.json)
        if args.https_command == "init-plan":
            return 0
        if args.https_command == "init-check":
            _print(
                local_https_auth.check_local_https_auth_initialization(plan),
                as_json=args.json,
            )
            return 0
        if args.plan_sha256 != plan["planSha256"]:
            raise DeploymentKitError(
                "The approved initialization plan changed; review a fresh init-plan before applying."
            )
        _confirm(
            args,
            local_https_auth.LOCAL_HTTPS_AUTH_INITIALIZE_WRITE_PHRASE,
            f"initialize local HTTPS Auth persistence for {args.app_slug} ({args.environment})",
        )
        _print(
            local_https_auth.apply_local_https_auth_initialization(plan),
            as_json=args.json,
        )
        return 0
    if args.https_command == "trust-status":
        _print(local_https_auth.local_https_auth_trust_status({
            "ownerRepo": args.owner_repo,
            "appSlug": args.app_slug,
            "environment": args.environment,
        }), as_json=args.json)
        return 0
    if args.https_command == "trust-install":
        trust = local_https_auth.local_https_auth_trust_status({
            "ownerRepo": args.owner_repo,
            "appSlug": args.app_slug,
            "environment": args.environment,
        })
        _print_trust_preview(trust, as_json=args.json)
        if trust["state"] != "not-installed" or trust.get("certificateState") != "valid":
            raise DeploymentKitError(
                "The local HTTPS Auth trust root is not in an installable state; inspect the exact thumbprint first."
            )
        _confirm(
            args,
            local_https_auth.LOCAL_HTTPS_AUTH_TRUST_WRITE_PHRASE,
            f"install the local HTTPS Auth CA root for {args.app_slug} ({args.environment})",
            json_output=args.json,
        )
        _print(
            local_https_auth.install_local_https_auth_trust({
                "ownerRepo": args.owner_repo,
                "appSlug": args.app_slug,
                "environment": args.environment,
            }),
            as_json=args.json,
        )
        return 0
    if args.https_command == "trust-remove":
        trust = local_https_auth.local_https_auth_trust_status({
            "ownerRepo": args.owner_repo,
            "appSlug": args.app_slug,
            "environment": args.environment,
        })
        _print_trust_preview(trust, as_json=args.json)
        _confirm(
            args,
            local_https_auth.LOCAL_HTTPS_AUTH_TRUST_REMOVE_PHRASE,
            f"remove the exact local HTTPS Auth CA thumbprint for {args.app_slug} ({args.environment})",
            json_output=args.json,
        )
        _print(
            local_https_auth.remove_local_https_auth_trust(
                {
                    "ownerRepo": args.owner_repo,
                    "appSlug": args.app_slug,
                    "environment": args.environment,
                },
                args.thumbprint,
            ),
            as_json=args.json,
        )
        return 0
    if args.https_command == "trust-reconcile":
        identity = {
            "ownerRepo": args.owner_repo,
            "appSlug": args.app_slug,
            "environment": args.environment,
        }
        _print_trust_preview(local_https_auth.local_https_auth_trust_status(identity), as_json=args.json)
        phrase = (
            local_https_auth.LOCAL_HTTPS_AUTH_TRUST_UNCERTAIN_REMOVE_PHRASE
            if args.action == "remove-uncertain"
            else local_https_auth.LOCAL_HTTPS_AUTH_TRUST_RECONCILE_PHRASE
        )
        _confirm(args, phrase, f"reconcile local HTTPS Auth trust using {args.action}", json_output=args.json)
        _print(local_https_auth.reconcile_local_https_auth_trust(
            identity, action=args.action, thumbprint=args.thumbprint, windows_sid=args.windows_sid,
        ), as_json=args.json)
        return 0
    if args.https_command == "reset":
        _confirm(args, local_https_auth.LOCAL_HTTPS_AUTH_RESET_PHRASE,
                 f"reset {args.owner_repo}/{args.app_slug} ({args.environment})", json_output=args.json)
        _confirm(args, local_https_auth.LOCAL_HTTPS_AUTH_RESET_DATA_PHRASE,
                 "permanently delete the enrolled data volumes", json_output=args.json)
        _print(local_https_auth.reset_local_https_auth(owner), as_json=args.json)
        return 0
    if args.https_command == "remove":
        status = local_https_auth.local_https_auth_status_for_identity(**identity)
        _print(status, as_json=args.json)
        if status["state"] != "ready":
            raise DeploymentKitError("Only a ready, drift-free local HTTPS Auth runtime can be removed.")
        if status.get("trust", {}).get("state") != "not-installed":
            raise DeploymentKitError(
                "Remove the exact CurrentUser CA thumbprint in a separate authorized operation before runtime teardown."
            )
        _confirm(
            args,
            local_https_auth.LOCAL_HTTPS_AUTH_REMOVE_PHRASE,
            f"remove the local HTTPS Auth runtime for {args.app_slug} ({args.environment})",
        )
        _print(
            local_https_auth.remove_local_https_auth({
                "ownerRepo": args.owner_repo,
                "appSlug": args.app_slug,
                "environment": args.environment,
            }),
            as_json=args.json,
        )
        return 0
    if args.https_command == "recover":
        stop_plan = local_https_auth.plan_local_https_auth_enrollment_stop(owner)
        if stop_plan is None and args.plan_sha256 is not None:
            raise DeploymentKitError("The reviewed stop-only digest requires an exact protected enrollment plan.")
        if stop_plan is not None:
            _print(stop_plan, as_json=args.json)
            if args.plan_sha256 is None:
                return 0
            if args.plan_sha256 != stop_plan["planSha256"]:
                raise DeploymentKitError("The reviewed stop-only recovery plan changed.")
            _confirm(args, local_https_auth.LOCAL_HTTPS_AUTH_RECOVER_PHRASE,
                     f"stop only the exact interrupted protected Auth containers for {args.app_slug}")
            _print(local_https_auth.apply_local_https_auth_enrollment_stop(stop_plan), as_json=args.json)
            return 0
        _confirm(
            args,
            local_https_auth.LOCAL_HTTPS_AUTH_RECOVER_PHRASE,
            f"recover the partial local HTTPS Auth runtime for {args.app_slug} ({args.environment})",
        )
        _print(
            local_https_auth.recover_local_https_auth({
                "ownerRepo": args.owner_repo,
                "appSlug": args.app_slug,
                "environment": args.environment,
            }),
            as_json=args.json,
        )
        return 0

    spec = local_https_auth.normalize_local_https_auth_spec(
        owner_repo=args.owner_repo,
        environment=args.environment,
        app_slug=args.app_slug,
        image=args.image,
        runtime_port=args.runtime_port,
        health_path=args.health_path,
        run_as=args.run_as,
        environment_variables=_parse_env(args.env),
        read_only_mounts=[_parse_mount(value) for value in args.read_only_mount],
        require_persistence_initialization=args.require_persistence_initialization,
        enrollment_phase=args.enrollment_phase,
    )
    plan = local_https_auth.plan_local_https_auth(spec)
    plan_view = {key: value for key, value in plan.items() if key not in {"spec", "inventorySnapshot", "materialSnapshot"}}
    _print(plan_view, as_json=args.json)
    if args.https_command == "plan":
        return 0
    if spec.get("requirePersistenceInitialization") and args.plan_sha256 != plan.get("planSha256"):
        raise DeploymentKitError(
            "The reviewed deployment plan digest is missing or changed; review a fresh HTTPS plan."
        )
    _confirm(
        args,
        local_https_auth.LOCAL_HTTPS_AUTH_DEPLOY_WRITE_PHRASE,
        f"deploy the local HTTPS Auth runtime for {args.app_slug} ({args.environment})",
    )
    _print(local_https_auth.apply_local_https_auth(plan), as_json=args.json)
    return 0


def _volume_main(args: argparse.Namespace) -> int:
    scope = volume_identity(args.owner_repo, args.app_slug, args.environment, args.database_file,
                            args.run_as, production=args.production)
    action = args.volume_action
    if action == "stop":
        plan = stop_volume_runtime(scope)
        if plan["running"]:
            _print_trust_preview(plan, as_json=args.json)
            _confirm(args, "[LOCAL SQLITE STOP]", "stop the exact workstation runtime", json_output=args.json)
        _print(stop_volume_runtime(scope, approved=plan), as_json=args.json)
        return 0
    source = None
    if action == "restore-isolated":
        source = volume_identity(args.owner_repo, args.source_app_slug, args.source_environment,
                                 args.database_file, args.run_as)
    options = dict(image=getattr(args, "image", None), helper=getattr(args, "helper_image", None),
                   backup_image=getattr(args, "backup_image", None), source=source,
                   backup_id=getattr(args, "backup_id", None),
                   env=_parse_env(getattr(args, "maintenance_env", [])))
    plan = volume_operation(action, scope, **options)
    public = {key: value for key, value in plan.items() if not key.startswith("_")}
    if action == "status":
        _print(public, as_json=args.json)
        return 0
    _print_trust_preview(public, as_json=args.json)
    _confirm(args, "[LOCAL SQLITE WRITE]", f"{action} in {args.app_slug} ({args.environment})",
             json_output=args.json)
    _print(volume_operation(action, scope, **options, approved=plan), as_json=args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "https":
            return _local_https_main(args)

        if args.command == "gateway":
            return _local_gateway_main(args)

        if args.command == "sqlite-volume":
            return _volume_main(args)

        if args.command == "inventory":
            _print(local_inventory(), as_json=args.json)
            return 0

        if args.command == "sqlite-status":
            _print(
                local_sqlite_status(
                    owner_repo=args.owner_repo,
                    environment=args.environment,
                    app_slug=args.app_slug,
                    database_file=args.database_file,
                ),
                as_json=args.json,
            )
            return 0

        if args.command == "sqlite-ensure":
            status = local_sqlite_status(
                owner_repo=args.owner_repo,
                environment=args.environment,
                app_slug=args.app_slug,
                database_file=args.database_file,
            )
            if status["state"] == "ready":
                _print(status, as_json=args.json)
                return 0
            if status["state"] == "unmanaged-existing":
                raise DeploymentKitError(
                    "Refusing automatic adoption of an existing unmanaged local SQLite database."
                )
            _print(status, as_json=False)
            _confirm(
                args,
                LOCAL_SQLITE_ENSURE_WRITE_PHRASE,
                f"create local SQLite storage for {args.app_slug} ({args.environment})",
            )
            _print(
                ensure_local_sqlite(
                    owner_repo=args.owner_repo,
                    environment=args.environment,
                    app_slug=args.app_slug,
                    database_file=args.database_file,
                ),
                as_json=args.json,
            )
            return 0

        spec = normalize_workstation_spec(
            owner_repo=args.owner_repo,
            environment=args.environment,
            app_slug=args.app_slug,
            container_name=args.container_name,
            image=args.image,
            runtime_port=args.runtime_port,
            host_port=args.host_port,
            health_path=args.health_path,
            run_as=args.run_as,
            persistence_mode=args.persistence_mode,
            data_container_path=args.data_container_path,
            environment_variables=_parse_env(args.env),
            additional_port_bindings=[_parse_mapping(value) for value in args.additional_port],
            read_only_mounts=[_parse_mount(value) for value in args.read_only_mount],
            database_file=args.database_file,
            maintenance_environment=_parse_env(args.maintenance_env),
            production=args.production,
        )
        plan = plan_local_deploy(spec)
        production_classified = args.production or plan["environment"] == "production"
        plan_view = {key: value for key, value in plan.items() if key != "spec"}
        plan_view["productionClassified"] = production_classified
        volume_json = args.json and args.persistence_mode == "named-volume"
        _print_trust_preview(plan_view, as_json=volume_json)
        phrase = PRODUCTION_APP_DEPLOY_WRITE_PHRASE if production_classified else local_deploy_write_phrase(plan)
        if plan["changeType"] != "unchanged":
            _confirm(
                args,
                phrase,
                f"{'resume' if plan['changeType'] == 'resume' else 'deploy'} "
                f"{plan['appSlug']} ({plan['environment']}) on this workstation",
                json_output=volume_json,
            )
        _print(apply_local_deploy(plan), as_json=args.json)
        return 0
    except DeploymentKitError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
