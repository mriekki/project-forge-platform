#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "extension"
MANIFEST = SOURCE / "package.json"

COCKPIT_VENDOR = (
    "echarts.min.js", "tabulator.min.js", "tabulator.min.css",
    "LICENSE-echarts.txt", "NOTICE-echarts.txt", "LICENSE-tabulator.txt",
)
EXPECTED_FILES = (
    "package.json", "extension.js", "console.js", "operational_cockpit.cjs", "update_cockpit.cjs",
    "publish_cockpit.cjs", "console.svg", "README.md",
    "cockpit/host.cjs", "cockpit/analyst-sdk.cjs", "cockpit/recovery-sdk.cjs", "cockpit/contract.cjs", "cockpit/index.html",
    "cockpit/cockpit.js", "cockpit/cockpit.css", "cockpit/asset-manifest.json",
    "cockpit/analytics.js", "cockpit/metadata.cjs",
    *(f"cockpit/vendor/{name}" for name in COCKPIT_VENDOR),
)


def regular_file(root: Path, name: str) -> bool:
    target = root / name
    try:
        return (not root.is_symlink() and target.is_file()
                and target.resolve() == root.resolve() / name
                and not target.is_symlink())
    except OSError:
        return False


def complete_files(root: Path) -> bool:
    try:
        if not all(regular_file(root, name) for name in EXPECTED_FILES):
            return False
        manifest = json.loads((root / "cockpit/asset-manifest.json").read_text(encoding="utf-8"))
        files = manifest["files"]
        if set(files) != set(COCKPIT_VENDOR):
            return False
        for name in COCKPIT_VENDOR:
            data = (root / "cockpit/vendor" / name).read_bytes()
            if files[name] != {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False



def load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def extension_identity() -> tuple[str, str]:
    manifest = load_manifest()
    publisher = str(manifest["publisher"]).strip()
    name = str(manifest["name"]).strip()
    version = str(manifest["version"]).strip()
    if not publisher or not name or not version:
        raise RuntimeError("Project Forge VS Code extension manifest is incomplete")
    return f"{publisher}.{name}", version


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8")
    except OSError:
        return False
    return "microsoft" in release.lower()


def resolve_extensions_root(explicit: Path | None = None) -> tuple[Path, str]:
    if explicit is not None:
        return explicit.expanduser(), "command-line"

    override = os.environ.get("VSCODE_EXTENSIONS")
    if override:
        return Path(override).expanduser(), "VSCODE_EXTENSIONS"

    if not is_wsl():
        return Path.home() / ".vscode" / "extensions", "native-default"

    agent_folder = os.environ.get("VSCODE_AGENT_FOLDER")
    if agent_folder:
        return Path(agent_folder).expanduser() / "extensions", "VSCODE_AGENT_FOLDER"

    home = Path.home()
    candidates = [
        (home / ".vscode-server" / "extensions", "wsl-stable"),
        (home / ".vscode-server-insiders" / "extensions", "wsl-insiders"),
    ]
    existing = [(path, source) for path, source in candidates if path.parent.is_dir()]
    if len(existing) == 1:
        return existing[0]
    if len(existing) > 1:
        roots = ", ".join(str(path) for path, _ in existing)
        raise RuntimeError(
            "Multiple VS Code Server roots are present in WSL "
            f"({roots}). Set --extensions-dir or VSCODE_EXTENSIONS to select the active host explicitly."
        )

    return candidates[0][0], "wsl-stable-default"


def default_extensions_root() -> Path:
    return resolve_extensions_root()[0]


def extension_target(root: Path) -> Path:
    extension_id, version = extension_identity()
    return root / f"{extension_id}-{version}"


def status(root: Path) -> dict[str, Any]:
    extension_id, version = extension_identity()
    target = extension_target(root)
    # Shared editor hosts may also serve Projects with other package versions.
    # Never replace a newer managed version merely because this checkout is older.
    def numeric_version(value: str) -> tuple[int, ...]:
        parts = value.split(".")
        return tuple(map(int, parts)) if len(parts) == 3 and all(p.isdigit() for p in parts) else ()

    wanted = numeric_version(version)
    newer = []
    older = []
    if root.is_dir():
        for candidate in root.iterdir():
            if not candidate.is_dir() or not candidate.name.startswith(extension_id + "-"):
                continue
            installed = candidate.name[len(extension_id) + 1:]
            if numeric_version(installed) > wanted:
                newer.append((numeric_version(installed), candidate, installed))
            elif numeric_version(installed) and numeric_version(installed) < wanted:
                older.append((numeric_version(installed), installed))
    if newer:
        _, target, version = max(newer, key=lambda row: row[0])
        try:
            data = json.loads((target / "package.json").read_text(encoding="utf-8"))
            commands = data.get("contributes", {}).get("commands", [])
            files_present = (
                not target.is_symlink()
                and (data.get("publisher"), data.get("name"), data.get("version"))
                == ("project-forge", "project-forge-work-item-status", version)
                and any(isinstance(c, dict) and c.get("command") == "projectForge.console.build" for c in commands)
                and complete_files(target)
            )
        except (OSError, ValueError, TypeError, AttributeError):
            files_present = False
    else:
        files_present = complete_files(SOURCE) and complete_files(target) and all(
            (target / name).read_bytes() == (SOURCE / name).read_bytes()
            for name in EXPECTED_FILES
        )
    return {
        "extensionId": extension_id,
        "version": version,
        "status": "files-present" if files_present else "action-needed" if newer else "not-installed",
        "newerInstalled": bool(newer),
        "olderInstalledVersion": max(older)[1] if older else None,
        "path": str(target),
        "reloadRequired": False,
        "activationStatus": "unverified" if files_present else "not-applicable",
        "activationVerified": False,
        "verificationRequired": files_present,
    }


def install(root: Path) -> dict[str, Any]:
    extension_id, version = extension_identity()
    root.mkdir(parents=True, exist_ok=True)
    target = extension_target(root)


    existing = status(root)
    if existing["status"] == "files-present":
        return existing
    if existing.get("newerInstalled"):
        raise RuntimeError("Newer managed extension present but incomplete or unverified; preserve it and reconcile through normal setup/update.")

    if not complete_files(SOURCE):
        raise RuntimeError("Incomplete Project Forge VS Code extension source; preserve installed extension")

    with tempfile.TemporaryDirectory(prefix="project-forge-vscode-", dir=str(root)) as tmp:
        staged = Path(tmp) / target.name
        for name in EXPECTED_FILES:
            destination = staged / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / name, destination)
        if not complete_files(staged):
            raise RuntimeError("Incomplete staged Project Forge VS Code extension")
        if target.exists():
            shutil.rmtree(target)
        staged.rename(target)

    prefix = f"{extension_id}-"
    for candidate in root.iterdir():
        if candidate == target or not candidate.is_dir() or not candidate.name.startswith(prefix):
            continue
        shutil.rmtree(candidate)

    result = status(root)
    result["reloadRequired"] = True
    return result


def uninstall(root: Path) -> dict[str, Any]:
    extension_id, version = extension_identity()
    prefix = f"{extension_id}-"
    removed: list[str] = []
    if root.exists():
        for candidate in root.iterdir():
            if candidate.is_dir() and candidate.name.startswith(prefix):
                shutil.rmtree(candidate)
                removed.append(str(candidate))
    return {
        "extensionId": extension_id,
        "version": version,
        "status": "not-installed",
        "removed": removed,
        "reloadRequired": bool(removed),
        "activationStatus": "not-applicable",
        "activationVerified": False,
        "verificationRequired": False,
    }


def emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, sort_keys=True))
        return
    print(f"Project Forge: {result['status'].upper()}")
    print(f"Extension: {result['extensionId']}@{result['version']}")
    if result.get("path"):
        print(f"Path: {result['path']}")
    if result.get("extensionsRootSource"):
        print(f"Extensions root: {result['extensionsRootSource']}")
    if result.get("removed"):
        print(f"Removed: {len(result['removed'])}")
    if result.get("verificationRequired"):
        print("Extension files are present; VS Code host discovery/activation is not verified by this installer.")
    if result.get("reloadRequired"):
        print("Reload VS Code to activate the changed extension installation.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install or inspect the optional Project Forge VS Code work-item status decorator."
    )
    parser.add_argument("action", choices=["status", "install", "uninstall"])
    parser.add_argument("--extensions-dir", type=Path, help="Override the VS Code extensions directory.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        root, root_source = resolve_extensions_root(args.extensions_dir)
        root = root.resolve()
        if args.action == "install":
            result = install(root)
        elif args.action == "uninstall":
            result = uninstall(root)
        else:
            result = status(root)
        result["extensionsRootSource"] = root_source
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True))
        else:
            print(f"Project Forge Work Item Status: ERROR — {exc}", file=sys.stderr)
        return 1

    emit(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
