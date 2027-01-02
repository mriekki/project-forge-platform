#!/usr/bin/env python3
"""Desired-state local follow-up for accepted Project Forge packages.

Not an updater, acceptance authority, or setup engine. The calling workflow
must establish the existing trust, exact package verification and delivery
gates; an explicit command is not proof those gates were satisfied.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

PACKAGE = "@mriekki/project-forge"
EXT_ID = "project-forge.project-forge-work-item-status"
SELF = "tools/project-forge-setup/readiness.py"
INSTALLER = "tools/project-forge-vscode/work-item-status/install.py"
EXT = "tools/project-forge-vscode/work-item-status/extension/"
EXT_FILES = ("package.json", "extension.js", "console.js", "operational_cockpit.cjs", "update_cockpit.cjs",
             "publish_cockpit.cjs", "console.svg", "README.md",
             *("cockpit/" + name for name in (
                 "host.cjs", "analyst-sdk.cjs", "recovery-sdk.cjs", "contract.cjs", "index.html", "cockpit.js", "cockpit.css",
                 "asset-manifest.json", "analytics.js", "metadata.cjs",
                 "vendor/echarts.min.js", "vendor/tabulator.min.js",
                 "vendor/tabulator.min.css", "vendor/LICENSE-echarts.txt",
                 "vendor/NOTICE-echarts.txt", "vendor/LICENSE-tabulator.txt")))
USAGE = "tools/project-forge-copilot-usage/"
USAGE_FILES = ("usage.py", "native.py", "reporting.py", "store.py", "billing.py", "session_store.py")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SHA = re.compile(r"[0-9a-f]{40}")
HASH = re.compile(r"[0-9a-f]{64}")
INTEGRITY = re.compile(r"sha512-[A-Za-z0-9+/]+={0,2}")
PROFILE = re.compile(r"[a-z0-9-]{1,100}")
REPOSITORY = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", re.I)


class Refused(RuntimeError):
    pass


def safe_file(root: Path, relative: str) -> Path:
    p = root / relative
    if not p.is_file() or p.resolve() != p or not p.is_relative_to(root):
        raise Refused("Managed readiness file is missing or redirected")
    return p


def exists(root: Path, relative: str) -> bool:
    p = root / relative
    return p.exists() or p.is_symlink()


def obj(root: Path, relative: str) -> dict:
    try:
        data = json.loads(safe_file(root, relative).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused("Local readiness metadata unavailable or malformed") from None
    if not isinstance(data, dict):
        raise Refused("Local readiness metadata unavailable or malformed")
    return data


def run(root: Path, argv: list[str], *, timeout: int = 30) -> str:
    # Git status must not refresh/write the index during status/preview.
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(argv, cwd=root, env=env, text=True,
                                capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("Existing local helper unavailable or interrupted") from None
    if result.returncode:
        raise Refused("Existing local helper refused or failed; inspect its supported diagnostic")
    return result.stdout.strip()


def git(root: Path, *args: str) -> str:
    return run(root, ["git", "--no-optional-locks", *args])


def python(root: Path, relative: str, *args: str, timeout: int = 30) -> dict:
    command = [sys.executable, "-B", str(safe_file(root, relative)), *args]
    try:
        value = json.loads(run(root, command, timeout=timeout))
    except ValueError:
        raise Refused("Unsupported local helper response") from None
    if not isinstance(value, dict):
        raise Refused("Unsupported local helper response")
    return value


def checkout(root: Path) -> dict:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise Refused("Select the exact Project repository root")
    try:
        origin = git(root, "remote", "get-url", "--all", "origin")
    except Refused:
        origin = ""
    match = REPOSITORY.fullmatch(origin)
    head = git(root, "rev-parse", "HEAD")
    if not SHA.fullmatch(head):
        raise Refused("Exact checkout commit unavailable")
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    # Linked worktrees have a .git file. Never auto-switch or use a
    # temporary review worktree for post-update preparation.
    primary = ((root / ".git").is_dir() and not (root / ".git").is_symlink()
               and Path(git(root, "rev-parse", "--absolute-git-dir")).resolve() == root / ".git")
    dirty = bool(git(root, "status", "--porcelain=v1", "--untracked-files=all"))
    return dict(repo=match[1].lower() if match else None, head=head, branch=branch, primary=primary, dirty=dirty)


def baseline(root: Path) -> dict | None:
    if not exists(root, "PROJECT_FORGE_BASELINE.json"):
        return None
    value = obj(root, "PROJECT_FORGE_BASELINE.json")
    if (value.get("schemaVersion") not in (1, 2) or value.get("package") != PACKAGE
            or not VERSION.fullmatch(str(value.get("version", "")))
            or not PROFILE.fullmatch(str(value.get("profile", "")))):
        raise Refused("Unrecognized package-managed Project baseline; use /project-forge-update")
    if exists(root, "PROJECT_BOOTSTRAP.json"):
        data = obj(root, "PROJECT_BOOTSTRAP.json")
        generation = data.get("generation", {})
        selected = generation.get("project-forge", {}) if isinstance(generation, dict) else {}
        if (not isinstance(selected, dict)
                or any(selected.get(k) != value[k] for k in ("package", "version", "profile"))
                or not INTEGRITY.fullmatch(str(selected.get("integrity", "")))):
            raise Refused("Generated Project Forge metadata drift; use existing update workflow")
    return value


def managed(root: Path, files: tuple[str, ...], package: dict | None) -> None:
    """Narrow recorded-byte check, not whole-profile receipt verification."""
    data = obj(root, "CORE_BASELINE.json")
    if data.get("schemaVersion") not in (1, 2):
        raise Refused("Unsupported local Core baseline")
    if package is not None:
        core = package.get("components", {}).get("core") if isinstance(package.get("components"), dict) else None
        if not isinstance(core, dict) or any(
            not core.get(k) or core.get(k) != data.get(k) for k in ("revision", "version", "distribution")
        ):
            raise Refused("Core and umbrella baseline disagree; use existing package check")
    rows = data.get("managedPaths")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise Refused("Invalid managed Core paths")
    index = {}
    for row in rows:
        rel, digest = row.get("path"), row.get("sha256")
        if not isinstance(rel, str) or rel in index or not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise Refused("Invalid or duplicate managed Core path")
        index[rel] = digest
    for relative in files:
        path = safe_file(root, relative)
        if index.get(relative) != hashlib.sha256(path.read_bytes()).hexdigest():
            raise Refused("Readiness helper or managed extension bytes differ from recorded Core baseline")


def action(kind: str, state: str, detail: str, **fields: Any) -> dict:
    return dict(kind=kind, state=state, detail=detail, **fields)


def extension_status(root: Path, package: dict | None, extensions_dir: str | None) -> dict:
    if not exists(root, INSTALLER):
        return action("AUTOMATIC", "not-applicable", "No managed Console installer in this checkout")
    try:
        managed(root, (SELF, INSTALLER, *(EXT + name for name in EXT_FILES)), package)
        manifest = obj(root, EXT + "package.json")
        expected = manifest.get("version")
        if (manifest.get("publisher", "") + "." + manifest.get("name", "") != EXT_ID
                or not isinstance(expected, str) or not VERSION.fullmatch(expected)):
            raise Refused("Unsupported managed Console manifest")
        args = ["--extensions-dir", extensions_dir] if extensions_dir else []
        result = python(root, INSTALLER, "status", "--json", *args)
        if (result.get("extensionId") != EXT_ID or result.get("status") not in
                ("files-present", "action-needed", "not-installed")
                or not VERSION.fullmatch(str(result.get("version", "")))):
            raise Refused("Unsupported managed installer status")
        selected_path = Path(result.get("path", ""))
        if not selected_path.is_absolute() or selected_path.name != EXT_ID + "-" + result["version"]:
            raise Refused("Unsupported managed installer path")
        state = ("already-complete" if result["status"] == "files-present"
                 else "action-needed" if result.get("newerInstalled") else "pending")
        detail = ("Managed files present; actual editor discovery/activation unverified"
                  if state == "already-complete" else
                  "Preserve newer incomplete extension; inspect existing installer/host"
                  if state == "action-needed" else "Same-ID managed extension refresh is applicable")
        return action("AUTOMATIC", state, detail, wantedVersion=expected,
                      installedVersion=result["version"] if result["status"] == "files-present" or result.get("newerInstalled") else result.get("olderInstalledVersion"),
                      installedPath=str(selected_path),
                      hostSelection=result.get("extensionsRootSource", "unknown"),
                      newerInstalled=bool(result.get("newerInstalled")), reloadRequired=False,
                      activation="unverified" if state == "already-complete" else "not-applicable")
    except (Refused, OSError, TypeError, ValueError):
        return action("AUTOMATIC", "unverified", "Managed Console or editor host selection unavailable; inspect existing installer status")


def usage_status(root: Path, package: dict | None, identity: dict | None) -> dict:
    if not exists(root, USAGE + "usage.py"):
        return action("OPTIONAL", "not-applicable", "No installed usage reporter")
    if identity is None or not identity.get("repo"):
        return action("OPTIONAL", "unverified", "Exact Project identity unavailable; select it in the local Forge usage CLI")
    try:
        managed(root, (SELF, *(USAGE + name for name in USAGE_FILES)), package)
        result = python(root, USAGE + "usage.py", "project-status", "--repository", identity["repo"])
        state = result.get("project_state")
        if state not in ("registered", "disabled", "declined", "deferred", "not-configured", "not-registered"):
            raise Refused("Unsupported usage state")
        offer = state in ("not-configured", "not-registered")
        return action("OPTIONAL", state, "Configure, defer or skip with the local Forge usage CLI" if offer else
                      "Preserve local choice/configuration; manage reporting with the local Forge usage CLI",
                      offer=offer, nativeCollection="not-inspected")
    except (Refused, OSError, TypeError, ValueError):
        return action("OPTIONAL", "unverified", "Optional reporting status unavailable; no changes attempted", offer=False)


def parse_jsonc(text: str) -> dict:
    output = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index + 2)
            index = len(text) if newline < 0 else newline
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            if close < 0:
                raise ValueError("Invalid JSONC")
            index = close + 2
            continue
        if char == ",":
            following = index + 1
            while following < len(text) and text[following].isspace():
                following += 1
            if following < len(text) and text[following] in "}]":
                index += 1
                continue
        output.append(char)
        index += 1
    value = json.loads("".join(output))
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def routing_model(registry: dict, tier: str) -> str:
    value = registry["tiers"][tier]
    return value["model"] if isinstance(value, dict) else value


def routing_targets() -> list[tuple[str, Path, str]]:
    home = Path.home()
    return [("posix-copilot", home / ".copilot/settings.json", "agents")]


def routing_file_status(path: Path, kind: str, registry: dict) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return "missing"
        data = parse_jsonc(path.read_text(encoding="utf-8"))
        if kind == "agents":
            agents = data.get("subagents", {}).get("agents", {})
            desired = {
                name: (routing_model(registry, tier), registry["subagentRouting"]["modelPolicy"])
                for name, tier in registry["subagentRouting"].items()
                if name != "modelPolicy"
            }
            if isinstance(agents, list):
                actual = {
                    item.get("name", item.get("agent")): item
                    for item in agents if isinstance(item, dict)
                }
            elif isinstance(agents, dict):
                actual = agents
            else:
                return "needs-update"
            for name, (model, policy) in desired.items():
                entry = actual.get(name)
                if isinstance(entry, str):
                    entry = {"model": entry}
                if not isinstance(entry, dict) or entry.get("model") != model or entry.get("modelPolicy") != policy:
                    return "needs-update"
            return "configured"
        for setting, tier in registry.get("vscodeModelKeys", {}).items():
            if data.get(setting) != routing_model(registry, tier):
                return "needs-update"
        return "configured"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "unavailable"


def subagent_routing_status(root: Path) -> dict:
    registry_path = root / ".github/ai-model-tiers.json"
    if not registry_path.is_file() or registry_path.is_symlink():
        return {"status": "unavailable", "targets": []}
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        if not isinstance(registry, dict) or registry.get("schemaVersion") != 1:
            raise ValueError("Unsupported model registry")
        targets = [
            {"name": name, "status": routing_file_status(path, kind, registry)}
            for name, path, kind in routing_targets()
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable", "targets": []}
    states = {item["status"] for item in targets}
    status = "configured" if states == {"configured"} else (
        "unavailable" if not states or "unavailable" in states else "needs-update"
    )
    return {"status": status, "targets": targets}


def report(root: Path, extensions_dir: str | None = None) -> dict:
    subagent_routing = subagent_routing_status(root)
    try:
        package = baseline(root)
    except Refused as error:
        return {"packageAdoption": "unverified", "actions": {
            "console": action("AUTOMATIC", "unverified", str(error)),
            "usage": action("OPTIONAL", "unverified", "No optional discovery attempted")},
            "subagentRouting": subagent_routing}
    try:
        identity = checkout(root)
    except Refused:
        identity = None
    actions = {"console": extension_status(root, package, extensions_dir),
               "usage": usage_status(root, package, identity)}
    # Capability presence is not a migration/activation request. Only identify
    # relevant existing paths; the parent workflow owns actual impact evidence.
    if exists(root, "AUTHENTICATION_BASELINE.json"):
        actions["auth"] = action("MANUAL", "not-assessed", "For applicable provider/schema/activation impacts, retain existing Auth update and deployment-readiness gates")
    if exists(root, "DEPLOYMENT_TOPOLOGY.json"):
        actions["environments"] = action("MANUAL", "not-assessed", "For applicable target/trust/runtime impacts, use existing /setup status or /deployment-readiness")
    return {"packageAdoption": "not-assessed", "packageVersion": package["version"] if package else None,
            "profile": package["profile"] if package else None,
            "checkout": ({k: identity[k] for k in ("head", "branch", "primary", "dirty")} if identity else None),
            "actions": actions, "subagentRouting": subagent_routing}


def preview(root: Path, extensions_dir: str | None, target_version: str,
            target_console: str | None, target_usage: str) -> dict:
    result = report(root, extensions_dir)
    result["targetVersion"] = target_version
    result["targetActions"] = {
        "console": action("AUTOMATIC", "conditional" if target_console else "unverified",
                          "Refresh only after accepted delivery if applicable; preview is not authority",
                          targetExtensionVersion=target_console),
        "usage": action("OPTIONAL", "conditional" if target_usage == "present" else
                        "not-applicable" if target_usage == "absent" else "unverified",
                        "Reuse existing explicit personal reporting choices; no implicit enrollment"),
        "protected": action("MANUAL", "not-assessed", "Use actual reviewed target impact and existing protected gates"),
    }
    return result


def accepted_checkout(root: Path, args: argparse.Namespace) -> tuple[dict, dict | None]:
    identity = checkout(root)
    package = baseline(root)
    if not identity["primary"] or identity["branch"] == "HEAD":
        raise Refused("Use the trusted primary checkout; no temporary/detached review checkout")
    if args.setup:
        # Explicit normal setup retains its existing local authority. Unrelated
        # consumer edits are preserved; managed bytes still must match.
        return identity, package
    if (not identity["repo"] or package is None or package["version"] != args.accepted_version
            or package["profile"] != args.accepted_profile
            or identity["head"] != args.accepted_head or identity["dirty"]):
        raise Refused("Exact accepted package/delivered checkout unavailable or dirty; preserve work and resume through setup")
    default = git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if (not default.startswith("refs/remotes/origin/") or
            default != "refs/remotes/origin/" + identity["branch"] or
            git(root, "rev-parse", default) != identity["head"]):
        raise Refused("Delivered default-branch tracking evidence unavailable or changed")
    if exists(root, "PROJECT_BOOTSTRAP.json"):
        data = obj(root, "PROJECT_BOOTSTRAP.json")["generation"]["project-forge"]
        if data["integrity"] != args.accepted_integrity:
            raise Refused("Exact accepted companion integrity differs")
    return identity, package


def apply(root: Path, args: argparse.Namespace) -> tuple[dict, int]:
    result = report(root, args.extensions_dir)
    result["packageAdoption"] = "not-assessed"
    try:
        identity, package = accepted_checkout(root, args)
        before = result["actions"]["console"]
        if before["state"] in ("not-applicable", "already-complete"):
            return result, 0
        if before["state"] != "pending":
            return result, 2
        # Re-observe immediately before the single bounded effect. The
        # orchestration caller must already have checked other active sessions.
        if accepted_checkout(root, args) != (identity, package):
            raise Refused("Selected checkout changed; no automatic preparation")
        managed(root, (SELF, INSTALLER, *(EXT + name for name in EXT_FILES)), package)
        current = extension_status(root, package, args.extensions_dir)
        if current != before:
            raise Refused("Editor host or managed extension state changed; retry readiness")
        selected_root = Path(before["installedPath"]).parent
        if not args.setup and not selected_root.parent.is_dir():
            raise Refused("Selected editor host is not established; use ordinary setup in that host")
        # Use the exact selected host, rather than re-discovering a different
        # root during installation. The installer retains no-downgrade logic.
        installed = python(root, INSTALLER, "install", "--json", "--extensions-dir",
                           str(selected_root), timeout=90)
        after = extension_status(root, package, args.extensions_dir)
        if (after["state"] != "already-complete" or installed.get("extensionId") != EXT_ID
                or Path(after["installedPath"]).parent != selected_root
                or installed.get("path") != after["installedPath"]):
            raise Refused("Managed installation completion not observed")
        if installed.get("reloadRequired") is True:
            after.update(state="completed", reloadRequired=True,
                         detail="Managed files refreshed; reload the selected VS Code host once, then verify activation")
        result["actions"]["console"] = after
        return result, 0
    except (Refused, OSError, TypeError, ValueError) as error:
        result["actions"]["console"] = action("AUTOMATIC", "action-needed",
            str(error) if isinstance(error, Refused) else "Local readiness interrupted or unavailable; inspect installer status")
        # Package adoption was not performed or rolled back by this helper.
        return result, 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--extensions-dir", help="Existing installer host-root selection override")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    p = sub.add_parser("preview")
    p.add_argument("--target-version", required=True)
    p.add_argument("--target-console-version", help="Only from verified exact target package evidence")
    p.add_argument("--target-usage", choices=("present", "absent", "unknown"), default="unknown")
    p = sub.add_parser("apply")
    p.add_argument("--setup", action="store_true", help="Explicit ordinary setup authority; not update acceptance")
    p.add_argument("--accepted-version")
    p.add_argument("--accepted-profile")
    p.add_argument("--accepted-head")
    p.add_argument("--accepted-integrity", help="Exact reviewed generated companion registry integrity, if applicable")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "preview":
        if not VERSION.fullmatch(args.target_version) or (args.target_console_version is not None and
                not VERSION.fullmatch(args.target_console_version)):
            parser.error("Expected exact numeric target versions")
        result, code = preview(root, args.extensions_dir, args.target_version, args.target_console_version, args.target_usage), 0
    elif args.command == "apply":
        values = (args.accepted_version, args.accepted_profile, args.accepted_head, args.accepted_integrity)
        if args.setup and any(v is not None for v in values):
            parser.error("Select ordinary setup or exact accepted-update context, not both")
        if not args.setup and (not VERSION.fullmatch(args.accepted_version or "") or
                not PROFILE.fullmatch(args.accepted_profile or "") or not SHA.fullmatch(args.accepted_head or "") or
                (args.accepted_integrity is not None and not INTEGRITY.fullmatch(args.accepted_integrity))):
            parser.error("Apply requires exact accepted update version, profile and delivered HEAD, or explicit --setup")
        result, code = apply(root, args)
    else:
        result, code = report(root, args.extensions_dir), 0
    print(json.dumps(result, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
