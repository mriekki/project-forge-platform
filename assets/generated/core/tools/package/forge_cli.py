#!/usr/bin/env python3
"""Consumer workflow CLI. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_RELATIVE = ".github/ai-model-tiers.json"
SECRET_PATTERNS = (
    ("GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}")),
    ("GitHub fine-grained token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Google OAuth secret", re.compile(r"GOCSPX-[A-Za-z0-9_-]{15,}")),
    ("OpenAI-style API key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
)
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
WORK_ITEM_RE = re.compile(r"(?:FB|EN)-[A-Za-z0-9][A-Za-z0-9-]*\Z", re.I)


def fail(message: str) -> None:
    raise ValueError(message)


def run(argv: list[str], root: Path, *, timeout: float = 30,
        check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    if env:
        run_env.update(env)
    try:
        result = subprocess.run(
            argv, cwd=root, env=run_env, text=True, capture_output=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Unable to run {argv[0]}: {exc}") from exc
    if check and result.returncode:
        detail = (result.stdout + result.stderr).strip()
        raise ValueError(f"{' '.join(argv)} exited {result.returncode}: {detail[-1500:]}")
    return result


def git(root: Path, *args: str, check: bool = True) -> str:
    return run(["git", "--no-optional-locks", *args], root, check=check).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registry_path(root: Path) -> Path:
    distributed = root / REGISTRY_RELATIVE
    if distributed.is_symlink():
        fail("Model-routing registry symlink refused")
    if distributed.is_file() and not distributed.is_symlink():
        return distributed
    source = SOURCE_ROOT / "core/config/ai-model-tiers.json"
    if source.is_file() and not source.is_symlink():
        return source
    fail("Model-routing registry is unavailable")


def load_registry(root: Path) -> dict:
    try:
        value = json.loads(registry_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Model-routing registry is invalid") from exc
    if not isinstance(value, dict) or value.get("schemaVersion") != 1:
        fail("Unsupported model-routing registry")
    return value


def model_for(registry: dict, tier: str) -> str:
    value = registry["tiers"][tier]
    return value["model"] if isinstance(value, dict) else value


def jsonc_tokens(text: str) -> list[dict]:
    tokens = []
    index = 0
    decoder = json.JSONDecoder()
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index + 2)
            index = len(text) if newline < 0 else newline + 1
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            if close < 0:
                fail("Malformed JSONC block comment")
            index = close + 2
            continue
        if char == '"':
            try:
                value, end = decoder.raw_decode(text, index)
            except json.JSONDecodeError as exc:
                raise ValueError("Malformed JSONC string") from exc
            if not isinstance(value, str):
                fail("Malformed JSONC string")
            tokens.append({"type": "string", "value": value, "start": index, "end": end})
            index = end
            continue
        if char in "{}[]:,":
            tokens.append({"type": char, "value": char, "start": index, "end": index + 1})
            index += 1
            continue
        end = index
        while end < len(text) and not text[end].isspace() and text[end] not in "{}[]:,":
            if text.startswith("//", end) or text.startswith("/*", end):
                break
            end += 1
        if end == index:
            fail("Malformed JSONC token")
        try:
            value = json.loads(text[index:end])
        except json.JSONDecodeError as exc:
            raise ValueError("Malformed JSONC value") from exc
        tokens.append({"type": "literal", "value": value, "start": index, "end": end})
        index = end
    return tokens


def parse_jsonc(text: str) -> dict:
    tokens = jsonc_tokens(text)
    position = 0

    def take(kind: str | None = None) -> dict:
        nonlocal position
        if position >= len(tokens):
            fail("Malformed JSONC: unexpected end")
        token = tokens[position]
        if kind is not None and token["type"] != kind:
            fail("Malformed JSONC: expected " + kind)
        position += 1
        return token

    def parse_value() -> dict:
        token = take()
        if token["type"] == "{":
            value = {}
            children = {}
            last_child = None
            last_comma_end = None
            if position < len(tokens) and tokens[position]["type"] == "}":
                close = take("}")
                return {"kind": "object", "value": value, "children": children,
                        "start": token["start"], "end": close["end"],
                        "close": close["start"], "last_child": None, "last_comma_end": None}
            while True:
                key = take("string")["value"]
                if key in value:
                    fail("Malformed JSONC: duplicate property " + key)
                take(":")
                child = parse_value()
                value[key] = child["value"]
                children[key] = child
                last_child = child
                last_comma_end = None
                if position >= len(tokens):
                    fail("Malformed JSONC object")
                if tokens[position]["type"] == ",":
                    last_comma_end = take(",")["end"]
                    if position >= len(tokens):
                        fail("Malformed JSONC object")
                    if tokens[position]["type"] == "}":
                        close = take("}")
                        break
                    continue
                close = take("}")
                break
            return {"kind": "object", "value": value, "children": children,
                    "start": token["start"], "end": close["end"], "close": close["start"],
                    "last_child": last_child, "last_comma_end": last_comma_end}
        if token["type"] == "[":
            value = []
            items = []
            last_comma_end = None
            if position < len(tokens) and tokens[position]["type"] == "]":
                close = take("]")
                return {"kind": "array", "value": value, "items": items,
                        "start": token["start"], "end": close["end"],
                        "close": close["start"], "last_comma_end": None}
            while True:
                child = parse_value()
                value.append(child["value"])
                items.append(child)
                last_comma_end = None
                if position >= len(tokens):
                    fail("Malformed JSONC array")
                if tokens[position]["type"] == ",":
                    last_comma_end = take(",")["end"]
                    if position >= len(tokens):
                        fail("Malformed JSONC array")
                    if tokens[position]["type"] == "]":
                        close = take("]")
                        break
                    continue
                close = take("]")
                break
            return {"kind": "array", "value": value, "items": items,
                    "start": token["start"], "end": close["end"], "close": close["start"],
                    "last_comma_end": last_comma_end}
        if token["type"] not in {"literal", "string"}:
            fail("Malformed JSONC value")
        return {"kind": "scalar", "value": token["value"],
                "start": token["start"], "end": token["end"]}

    root = parse_value()
    if position != len(tokens) or root["kind"] != "object":
        fail("Settings JSONC root must be one object")
    return root


def jsonc_indent(text: str, node: dict) -> tuple[str, str, str]:
    newline = "\r\n" if "\r\n" in text else "\n"
    start = text.rfind("\n", 0, node["close"]) + 1
    closing = text[start:node["close"]]
    close_indent = closing if not closing.strip() else ""
    return newline, close_indent, close_indent + "  " if close_indent else "  "


def insert_property(text: str, node: dict, key: str, value: object) -> str:
    if node["kind"] != "object" or key in node["children"]:
        fail("Invalid JSONC object insertion")
    newline, close_indent, child_indent = jsonc_indent(text, node)
    field = json.dumps(key, ensure_ascii=False) + ": " + json.dumps(value, ensure_ascii=False)
    if node["last_child"] is None:
        insertion = newline + child_indent + field + newline + close_indent
        return text[:node["close"]] + insertion + text[node["close"]:]
    if node["last_comma_end"] is not None:
        offset, insertion = node["last_comma_end"], newline + child_indent + field + ","
    else:
        offset = node["last_child"]["end"]
        insertion = "," + newline + child_indent + field + ","
    return text[:offset] + insertion + text[offset:]


def insert_array_item(text: str, node: dict, value: object) -> str:
    if node["kind"] != "array":
        fail("Invalid JSONC array insertion")
    newline, close_indent, child_indent = jsonc_indent(text, node)
    encoded = json.dumps(value, ensure_ascii=False)
    if not node["items"]:
        insertion = newline + child_indent + encoded + newline + close_indent
        return text[:node["close"]] + insertion + text[node["close"]:]
    if node["last_comma_end"] is not None:
        offset, insertion = node["last_comma_end"], newline + child_indent + encoded + ","
    else:
        offset = node["items"][-1]["end"]
        insertion = "," + newline + child_indent + encoded + ","
    return text[:offset] + insertion + text[offset:]


def set_jsonc_path(text: str, path: list[str | int], value: object) -> str:
    if not path:
        fail("Empty JSONC path")

    def locate(source: str, components: list[str | int]) -> dict:
        node = parse_jsonc(source)
        for component in components:
            if isinstance(component, int):
                if node["kind"] != "array" or component >= len(node["items"]):
                    fail("Invalid JSONC array path")
                node = node["items"][component]
            else:
                if node["kind"] != "object" or component not in node["children"]:
                    fail("Invalid JSONC property path")
                node = node["children"][component]
        return node

    for depth, component in enumerate(path[:-1]):
        parent = locate(text, path[:depth])
        if isinstance(component, int):
            if parent["kind"] != "array" or component >= len(parent["items"]):
                fail("Invalid JSONC array path")
            continue
        if parent["kind"] != "object":
            fail("Invalid JSONC property parent")
        if component not in parent["children"]:
            text = insert_property(text, parent, component, {})
    parent = locate(text, path[:-1])
    last = path[-1]
    if isinstance(last, int):
        if parent["kind"] != "array" or last >= len(parent["items"]):
            fail("Invalid JSONC array target")
        target = parent["items"][last]
    else:
        if parent["kind"] != "object":
            fail("Invalid JSONC property target")
        target = parent["children"].get(last)
        if target is None:
            return insert_property(text, parent, last, value)
    if target["value"] == value:
        return text
    encoded = json.dumps(value, ensure_ascii=False)
    return text[:target["start"]] + encoded + text[target["end"]:]


def update_agent_settings(text: str, registry: dict) -> str:
    routing = registry["subagentRouting"]
    policy = routing["modelPolicy"]
    routes = {name: model_for(registry, tier) for name, tier in routing.items()
              if name != "modelPolicy"}
    root_node = parse_jsonc(text)
    if "subagents" not in root_node["children"]:
        text = insert_property(text, root_node, "subagents", {})
    node = parse_jsonc(text)["children"]["subagents"]
    if node["kind"] != "object":
        fail("subagents must be an object")
    if "agents" not in node["children"]:
        text = insert_property(text, node, "agents", {})
    agents = parse_jsonc(text)["children"]["subagents"]["children"]["agents"]
    if agents["kind"] == "object":
        for name, model in routes.items():
            current = agents["children"].get(name)
            if current is None:
                text = insert_property(
                    text, agents, name, {"model": model, "modelPolicy": policy}
                )
            elif current["kind"] == "scalar" and isinstance(current["value"], str):
                text = set_jsonc_path(
                    text, ["subagents", "agents", name],
                    {"model": model, "modelPolicy": policy},
                )
            elif current["kind"] == "object":
                text = set_jsonc_path(text, ["subagents", "agents", name, "model"], model)
                text = set_jsonc_path(text, ["subagents", "agents", name, "modelPolicy"], policy)
            else:
                fail("Unsupported subagent entry: " + name)
            agents = parse_jsonc(text)["children"]["subagents"]["children"]["agents"]
        return text
    if agents["kind"] != "array":
        fail("subagents.agents must be an object or array")
    found = set()
    for index, item in enumerate(agents["items"]):
        if item["kind"] != "object":
            continue
        name = item["value"].get("name", item["value"].get("agent"))
        if name in routes:
            found.add(name)
            text = set_jsonc_path(text, ["subagents", "agents", index, "model"], routes[name])
            text = set_jsonc_path(text, ["subagents", "agents", index, "modelPolicy"], policy)
    agents = parse_jsonc(text)["children"]["subagents"]["children"]["agents"]
    for name, model in routes.items():
        if name not in found:
            text = insert_array_item(
                text, agents, {"name": name, "model": model, "modelPolicy": policy}
            )
            agents = parse_jsonc(text)["children"]["subagents"]["children"]["agents"]
    return text


def update_vscode_settings(text: str, registry: dict) -> str:
    for setting, tier in registry.get("vscodeModelKeys", {}).items():
        text = set_jsonc_path(text, [setting], model_for(registry, tier))
    return text


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return "microsoft" in platform.release().lower()


def windows_home() -> Path:
    profile = run(["cmd.exe", "/c", "echo", "%USERPROFILE%"], Path.cwd(), timeout=10).stdout.strip()
    if not profile or "%USERPROFILE%" in profile.upper():
        fail("Windows profile could not be resolved")
    translated = run(["wslpath", "-u", profile], Path.cwd(), timeout=10).stdout.strip()
    if not translated.startswith("/"):
        fail("Windows profile did not resolve to a WSL path")
    return Path(translated)


def refuse_symlinks(path: Path) -> None:
    absolute = path.absolute()
    for item in reversed((absolute, *absolute.parents)):
        try:
            mode = item.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            fail("Symlink target or parent refused: " + str(item))


def read_settings(path: Path) -> tuple[str | None, str | None, int | None]:
    refuse_symlinks(path)
    if not path.exists():
        return None, None, None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        fail("Settings target must be a regular file: " + str(path))
    data = path.read_bytes()
    text = data.decode("utf-8")
    parse_jsonc(text)
    return text, sha256(data), info.st_mode


def atomic_settings_write(path: Path, text: str, digest: str | None,
                          old_mode: int | None, *, private: bool,
                          create_parent: bool) -> None:
    refuse_symlinks(path)
    if not path.parent.exists():
        if not create_parent:
            fail("Settings parent directory is missing: " + str(path.parent))
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    refuse_symlinks(path)
    current = sha256(path.read_bytes()) if path.exists() else None
    if current != digest:
        fail("SETTINGS_CHANGED_DURING_SETUP: " + str(path))
    descriptor, temporary = tempfile.mkstemp(prefix=".forge-settings-", dir=path.parent)
    try:
        mode = 0o600 if private or old_mode is None else old_mode & 0o777
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if not hasattr(os, "fchmod"):
            os.chmod(temporary, mode)
        refuse_symlinks(path)
        current = sha256(path.read_bytes()) if path.exists() else None
        if current != digest:
            fail("SETTINGS_CHANGED_DURING_SETUP: " + str(path))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def setup_targets(*, home: Path | None = None, wsl: bool | None = None,
                  win_home: Path | None = None) -> list[dict]:
    home = home or Path.home()
    use_wsl = is_wsl() if wsl is None else wsl
    targets = [{
        "name": "posix-copilot", "path": home / ".copilot/settings.json",
        "kind": "agents", "private": True, "createParent": True,
    }]
    if use_wsl:
        win_home = win_home or windows_home()
        targets.extend((
            {"name": "windows-copilot", "path": win_home / ".copilot/settings.json",
             "kind": "agents", "private": True, "createParent": True,
             "windowsProfile": win_home},
            {"name": "windows-vscode",
             "path": win_home / "AppData/Roaming/Code/User/settings.json",
             "kind": "vscode", "private": False, "createParent": False,
             "windowsProfile": win_home},
        ))
    return targets


def setup_models(root: Path, *, apply: bool = False, home: Path | None = None,
                 wsl: bool | None = None, win_home: Path | None = None) -> dict:
    registry = load_registry(root)
    targets = setup_targets(home=home, wsl=wsl, win_home=win_home)
    prepared = []
    for target in targets:
        path = target["path"]
        text, digest, old_mode = read_settings(path)
        original = text
        if text is None:
            text = "{}\n"
        text = update_agent_settings(text, registry) if target["kind"] == "agents" else update_vscode_settings(text, registry)
        prepared.append((target, original, text, digest, old_mode))
    if apply:
        for target, original, updated, digest, _ in prepared:
            path = target["path"]
            refuse_symlinks(path)
            current = sha256(path.read_bytes()) if path.exists() else None
            if current != digest:
                fail("SETTINGS_CHANGED_DURING_SETUP: " + str(path))
            profile = target.get("windowsProfile")
            if profile is not None and not profile.is_dir():
                fail("Windows profile is missing: " + str(profile))
            if original != updated and not target["createParent"] and not path.parent.is_dir():
                fail("Settings parent directory is missing: " + str(path.parent))
            if path.parent.exists() and not path.parent.is_dir():
                fail("Settings parent path is not a directory: " + str(path.parent))
    reports = []
    for target, original, updated, digest, old_mode in prepared:
        changed = original != updated
        status_name = "configured" if not changed and original is not None else "missing" if original is None else "needs-update"
        if apply and changed:
            atomic_settings_write(
                target["path"], updated, digest, old_mode,
                private=target["private"], create_parent=target["createParent"],
            )
            status_name = "updated"
        reports.append({
            "name": target["name"], "path": str(target["path"]),
            "status": status_name, "changed": changed,
        })
    return {"status": "PASS", "mode": "apply" if apply else "check", "targets": reports}


def run_optional_status(root: Path, relative: str, args: list[str]) -> dict:
    script = root / relative
    if script.is_symlink():
        fail("Workspace status helper symlink refused: " + relative)
    if not script.is_file():
        return {"status": "not-present", "path": relative}
    result = run([sys.executable, "-B", str(script), *args], root, timeout=90, check=False)
    return {
        "status": "PASS" if result.returncode == 0 else "FAILED",
        "exitCode": result.returncode, "path": relative,
        "outputTail": (result.stdout + result.stderr).strip()[-1500:],
    }


def setup(root: Path, *, apply: bool = False) -> dict:
    readiness = run_optional_status(
        root, "tools/project-forge-setup/readiness.py",
        ["--root", str(root), "status"],
    )
    maintenance = run_optional_status(
        root, "tools/project-forge-setup/maintenance.py",
        ["status", "--root", str(root)],
    )
    models = setup_models(root, apply=apply)
    status = "FAILED" if "FAILED" in {readiness["status"], maintenance["status"]} else "PASS"
    return {"status": status, "workspace": {"readiness": readiness, "maintenance": maintenance},
            "modelRouting": models}


def session_warning(root: Path) -> dict:
    database = Path.home() / ".copilot/session-store.db"
    if not database.is_file():
        return {"status": "unavailable"}
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            connection.execute("PRAGMA query_only=ON")
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "assistant_usage_events" not in tables or "sessions" not in tables:
                return {"status": "unavailable"}
            values = connection.execute(
                "SELECT MAX(e.input_tokens), COUNT(*) FROM assistant_usage_events e "
                "JOIN sessions s ON s.id=e.session_id WHERE s.cwd=?",
                (str(root.resolve()),),
            ).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return {"status": "unavailable"}
    maximum, turns = int(values[0] or 0), int(values[1] or 0)
    warning = maximum > 90000 or turns > 25
    return {
        "status": "warn" if warning else "ok",
        "scope": "workspace-aggregate",
        "maxInputTokensPerCall": maximum,
        "observedTurns": turns,
        "thresholds": {"maxInputTokensPerCall": 90000, "maxHeavyModelTurns": 25},
    }


def git_state(root: Path) -> dict:
    top = Path(git(root, "rev-parse", "--show-toplevel")).resolve()
    if top != root.resolve():
        fail("Select the exact repository root")
    head = git(root, "rev-parse", "HEAD")
    branch = git(root, "branch", "--show-current")
    porcelain = git(root, "status", "--porcelain=v1", "--untracked-files=all")
    return {"head": head, "branch": branch, "hasChanges": bool(porcelain),
            "porcelain": porcelain}


def origin_repository(root: Path) -> str | None:
    result = run(["git", "remote", "get-url", "origin"], root, check=False, timeout=10)
    if result.returncode:
        return None
    raw = result.stdout.strip()
    match = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?", raw, re.I)
    if match:
        return match.group(1)
    match = re.fullmatch(r"git@github\.com:([\w.-]+/[\w.-]+?)(?:\.git)?", raw, re.I)
    return match.group(1) if match else None


def workspace_source(root: Path) -> str:
    path = root / ".github/project-forge-workspace.json"
    if path.is_symlink():
        fail("Workspace source configuration symlink refused")
    if not path.is_file():
        return "local-docs"
    data = json.loads(path.read_text(encoding="utf-8"))
    value = next((data.get(key) for key in ("workspaceSource", "workItemSource", "source")
                  if data.get(key) is not None), "local-docs")
    if isinstance(value, dict):
        value = value.get("mode", "local-docs")
    if value not in {"local-docs", "github-issues", "hybrid"}:
        fail("Unknown workspace source mode")
    return value


def normalize_work_item(value: str) -> tuple[str | None, int | None]:
    if value.startswith("#"):
        number = value[1:]
        if not number.isdigit() or int(number) < 1:
            fail("Issue selector must be a positive number")
        return None, int(number)
    if value.isdigit():
        if int(value) < 1:
            fail("Issue selector must be a positive number")
        return None, int(value)
    if not WORK_ITEM_RE.fullmatch(value):
        fail("Work item selector must be FB-*, EN-*, or an Issue number")
    return value.upper(), None


def local_work_items(root: Path, identifier: str) -> list[dict]:
    base = root / "docs/work-items"
    if not base.is_dir():
        return []
    found = []
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or directory.is_symlink():
            continue
        if not re.match(rf"^{re.escape(identifier)}(?:-|$)", directory.name, re.I):
            continue
        for name in ("brief.md", "README.md"):
            path = directory / name
            if path.is_file() and not path.is_symlink():
                found.append({"id": identifier, "path": path.relative_to(root).as_posix()})
    return found


def verified_spec_link(body: str, repo: str, identifier: str, root: Path) -> bool:
    for raw_url in re.findall(r"https?://github\.com/[^\s)>]+", body or ""):
        url = urllib.parse.urlparse(raw_url.rstrip(".,;"))
        parts = url.path.strip("/").split("/")
        if len(parts) < 5 or "/".join(parts[:2]).lower() != repo.lower():
            continue
        if parts[2] != "blob":
            continue
        relative = "/".join(parts[4:])
        if relative.startswith("docs/work-items/"):
            candidate = root / relative
            parts = relative.split("/")
            if (len(parts) == 4
                    and re.match(rf"^{re.escape(identifier)}(?:-|$)", parts[2], re.I)
                    and candidate.is_file()
                    and candidate.name in {"brief.md", "README.md"}):
                return True
    return False


def matching_issues(root: Path, identifier: str | None,
                    issue_number: int | None, *, open_only: bool = False) -> list[dict]:
    repo = origin_repository(root)
    if not repo or shutil.which("gh") is None:
        return []
    state = "open" if open_only else "all"
    result = run(
        ["gh", "issue", "list", "--repo", repo, "--state", state,
         "--json", "number,title,body,state,url", "--limit", "1000"],
        root, timeout=30, check=False,
    )
    if result.returncode:
        return []
    try:
        issues = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    matches = []
    for issue in issues if isinstance(issues, list) else []:
        if issue_number is not None and issue.get("number") == issue_number:
            matches.append(issue)
            continue
        if identifier is None:
            continue
        body = issue.get("body") or ""
        marker = bool(re.search(
            r"<!--\s*project-forge-work-item:\s*" + re.escape(identifier) + r"\s*-->",
            body, re.I,
        ))
        title_prefix = bool(re.match(r"^\[" + re.escape(identifier) + r"\](?:\s|$)",
                                     issue.get("title") or "", re.I))
        link = verified_spec_link(body, repo, identifier, root)
        if marker or title_prefix or link:
            matches.append(issue)
    return matches


def declared_commands(root: Path) -> list[dict]:
    commands = []
    for script in ("scripts/local.py", "scripts/project.py"):
        if (root / script).is_file():
            for action in ("build", "test"):
                commands.append({"source": script, "kind": action,
                                 "argv": [sys.executable, script, action]})
    task_path = root / ".vscode/tasks.json"
    if task_path.is_file() and not task_path.is_symlink():
        try:
            data = parse_jsonc(task_path.read_text(encoding="utf-8"))["value"]
        except (OSError, ValueError):
            data = {}
        for task in data.get("tasks", []) if isinstance(data, dict) else []:
            if not isinstance(task, dict):
                continue
            group = task.get("group")
            group_name = group.get("kind") if isinstance(group, dict) else group
            label = str(task.get("label", ""))
            kind = "test" if group_name == "test" or "test" in label.lower() else (
                "build" if group_name == "build" or "build" in label.lower() else None
            )
            if kind:
                commands.append({"source": ".vscode/tasks.json", "kind": kind,
                                 "label": label, "command": task.get("command"),
                                 "args": task.get("args", [])})
    return commands


def baseline_checks(root: Path) -> list[dict]:
    checks = []
    for relative in (
        "tools/project-forge-package/check-managed-baselines.py",
        "tools/project-forge-core/check-core-baseline.py",
    ):
        path = root / relative
        if path.is_symlink():
            fail("Managed-baseline helper symlink refused: " + relative)
        if path.is_file() and not path.is_symlink():
            result = run(
                [sys.executable, "-B", str(path), "--root", str(root)],
                root, timeout=90, check=False,
            )
            checks.append({"path": relative, "exitCode": result.returncode,
                           "outputTail": (result.stdout + result.stderr).strip()[-1500:]})
    return checks


def spec_status(root: Path, relative: str) -> dict:
    path = root / relative
    if not path.exists():
        return {"exists": False, "path": relative, "lineCount": 0,
                "maxLines": 80, "withinLimit": False}
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        fail("Spec must be a regular repository file")
    content = path.read_text(encoding="utf-8")
    count = len(content.splitlines())
    return {"exists": True, "path": relative, "lineCount": count,
            "maxLines": 80, "withinLimit": count <= 80,
            "sha256": sha256(content.encode("utf-8"))}


def resolve_work_item(root: Path, selector: str | None, source: str) -> dict:
    if selector is None:
        return {"selector": None, "local": [], "issues": []}
    identifier, number = normalize_work_item(selector)
    local = local_work_items(root, identifier) if identifier and source in {"local-docs", "hybrid"} else []
    issues = matching_issues(root, identifier, number) if source in {"github-issues", "hybrid"} else []
    if number is not None and source == "local-docs":
        issues = []
    return {
        "selector": selector, "workItemId": identifier, "issueNumber": number,
        "local": local,
        "issues": [{"number": item.get("number"), "title": item.get("title"),
                    "state": item.get("state"), "url": item.get("url")} for item in issues],
    }


def preflight(root: Path, selector: str | None = None,
              spec_path: str = ".project-forge/spec.md") -> dict:
    root = root.resolve()
    source = workspace_source(root)
    state = git_state(root)
    spec = spec_status(root, spec_path)
    checks = baseline_checks(root)
    git_origin = origin_repository(root)
    return {
        "repo": git_origin,
        "branch": state["branch"],
        "head": state["head"],
        "hasChanges": state["hasChanges"],
        "spec": spec,
        "workspaceSource": source,
        "workItem": resolve_work_item(root, selector, source),
        "baselineChecks": checks,
        "declaredCommands": declared_commands(root),
        "sessionWarning": session_warning(root),
    }


def safe_relative(path: str) -> str:
    value = Path(path)
    if (not path or value.as_posix() == "." or value.is_absolute()
            or re.match(r"^[A-Za-z]:", path) or ".." in value.parts
            or "\\" in path or "\0" in path):
        fail("Unsafe repository path: " + path)
    return value.as_posix()


def nul_paths(raw: str) -> list[str]:
    return [item for item in raw.split("\0") if item]


def changed_paths(root: Path) -> dict[str, list[str]]:
    staged = nul_paths(git(root, "diff", "--cached", "--name-only", "-z", "--"))
    unstaged = nul_paths(git(root, "diff", "--name-only", "-z", "--"))
    untracked = nul_paths(git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    return {
        "staged": sorted({safe_relative(item) for item in staged}),
        "unstaged": sorted({safe_relative(item) for item in unstaged}),
        "untracked": sorted({safe_relative(item) for item in untracked}),
    }


def commits_in_range(root: Path, base: str, head: str) -> list[str]:
    merges = nul_paths(git(root, "rev-list", "--merges", base + ".." + head))
    if merges:
        fail("Merge commits are not permitted in the delivery range")
    return [line for line in git(root, "rev-list", base + ".." + head).splitlines() if line]


def committed_paths(root: Path, base: str, head: str) -> tuple[list[str], list[str]]:
    commits = commits_in_range(root, base, head)
    paths = set()
    for commit in commits:
        rows = nul_paths(git(
            root, "diff-tree", "--no-commit-id", "--root", "-r", "--no-renames",
            "--name-only", "-z", commit,
        ))
        paths.update(safe_relative(path) for path in rows)
    aggregate = nul_paths(git(root, "diff", "--name-only", "-z", base, head))
    paths.update(safe_relative(path) for path in aggregate)
    return commits, sorted(paths)


def baseline_managed_paths(root: Path) -> set[str]:
    managed = set()
    baseline = root / "CORE_BASELINE.json"
    if baseline.is_file() and not baseline.is_symlink():
        try:
            data = json.loads(baseline.read_text(encoding="utf-8"))
            managed = {
                safe_relative(row["path"])
                for row in data.get("managedPaths", [])
                if isinstance(row, dict) and isinstance(row.get("path"), str)
            }
        except (OSError, ValueError, KeyError, TypeError):
            fail("Core baseline is malformed; refusing feature delivery")
    return managed


def validate_baselines(root: Path) -> list[dict]:
    results = baseline_checks(root)
    failures = [item for item in results if item["exitCode"] != 0]
    if failures:
        fail("Managed-baseline validation failed: " + "; ".join(item["path"] for item in failures))
    return results


def ensure_allowed_scope(root: Path, base: str, allowed: list[str]) -> dict:
    if not SHA_RE.fullmatch(base):
        fail("Exact 40-character base SHA required")
    if git(root, "rev-parse", "--verify", base + "^{commit}") != base:
        fail("Base commit identity differs")
    head = git(root, "rev-parse", "HEAD")
    if run(["git", "merge-base", "--is-ancestor", base, head], root, check=False).returncode:
        fail("Base commit is not an ancestor of HEAD")
    commits, historic = committed_paths(root, base, head)
    working = changed_paths(root)
    changed = set(historic)
    changed.update(working["staged"])
    changed.update(working["unstaged"])
    changed.update(working["untracked"])
    if not changed:
        fail("No delivery changes found")
    allowed_set = set(allowed)
    outside = changed - allowed_set
    if outside:
        fail("Paths outside the approved allow-list: " + ", ".join(sorted(outside)))
    protected = {"CORE_BASELINE.json", "PROJECT_FORGE_BASELINE.json"} | baseline_managed_paths(root)
    forbidden = changed & protected
    if forbidden:
        fail("Feature delivery cannot modify baselines or managed files: " + ", ".join(sorted(forbidden)))
    return {"head": head, "commits": commits, "changedPaths": sorted(changed),
            "working": working}


def scan_blob(path: str, blob: bytes) -> None:
    if b"\0" in blob:
        fail("Binary candidate refused: " + path)
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Non-UTF-8 candidate refused: " + path) from exc
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            fail("Potential " + label + " found in candidate: " + path)


def scan_candidate_blobs(root: Path, base: str, head: str,
                         allowed: list[str]) -> dict:
    commits = commits_in_range(root, base, head)
    committed_count = 0
    for commit in commits:
        paths = nul_paths(git(
            root, "diff-tree", "--no-commit-id", "--root", "-r", "--no-renames",
            "--diff-filter=ACMR", "--name-only", "-z", commit,
        ))
        for path in paths:
            path = safe_relative(path)
            scan_blob(path, subprocess_bytes(root, "show", commit + ":" + path))
            committed_count += 1
    staged = nul_paths(git(
        root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", "--",
    ))
    for path in staged:
        path = safe_relative(path)
        scan_blob(path, subprocess_bytes(root, "show", ":" + path))
    for path in allowed:
        target = root / path
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            fail("Candidate must be a regular file: " + path)
        scan_blob(path, target.read_bytes())
    return {"commitsScanned": len(commits), "committedBlobs": committed_count,
            "stagedBlobs": len(staged), "workingTreePaths": len(allowed)}


def subprocess_bytes(root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=root,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True, check=False, timeout=30,
    )
    if result.returncode:
        fail("Unable to read candidate Git blob")
    return result.stdout


def staged_index_digests(root: Path, allowed: list[str]) -> dict[str, str | None]:
    result = {}
    for path in allowed:
        blob = subprocess.run(
            ["git", "--no-optional-locks", "show", ":" + path], cwd=root,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            capture_output=True, check=False, timeout=20,
        )
        result[path] = sha256(blob.stdout) if blob.returncode == 0 else None
    return result


def committed_tree_digests(root: Path, head: str, allowed: list[str]) -> dict[str, str | None]:
    result = {}
    for path in allowed:
        blob = subprocess.run(
            ["git", "--no-optional-locks", "show", head + ":" + path], cwd=root,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            capture_output=True, check=False, timeout=20,
        )
        result[path] = sha256(blob.stdout) if blob.returncode == 0 else None
    return result


def working_tree_digests(root: Path, allowed: list[str]) -> dict[str, str | None]:
    result = {}
    for path in allowed:
        target = root / path
        if not target.exists() and not target.is_symlink():
            result[path] = None
            continue
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode):
            fail("Candidate must be a regular file or absent: " + path)
        result[path] = sha256(target.read_bytes())
    return result


def declared_test_invocations(root: Path) -> list[tuple[list[str], Path]]:
    for script in ("scripts/local.py", "scripts/project.py"):
        if (root / script).is_file():
            return [([sys.executable, "-B", script, "test"], root)]
    task_path = root / ".vscode/tasks.json"
    if not task_path.is_file() or task_path.is_symlink():
        return []
    try:
        tasks = parse_jsonc(task_path.read_text(encoding="utf-8"))["value"].get("tasks", [])
    except (OSError, ValueError, AttributeError):
        return []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        group = task.get("group")
        kind = group.get("kind") if isinstance(group, dict) else group
        if kind != "test" and "test" not in str(task.get("label", "")).lower():
            continue
        command = task.get("command")
        if not isinstance(command, str) or task.get("dependsOn"):
            continue
        argv = shlex.split(command)
        values = task.get("args", [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            continue
        argv.extend(values)
        options = task.get("options")
        cwd = root / str(options.get("cwd", ".") if isinstance(options, dict) else ".")
        if argv:
            return [(argv, cwd)]
    return []


def run_declared_tests(root: Path) -> list[dict]:
    commands = declared_test_invocations(root)
    if not commands:
        fail("No declared Project test command is available")
    reports = []
    for argv, cwd in commands:
        result = run(argv, cwd, timeout=900, check=False,
                     env={"PYTHONDONTWRITEBYTECODE": "1"})
        reports.append({"argv": argv, "exitCode": result.returncode,
                        "outputTail": (result.stdout + result.stderr).strip()[-2500:]})
        if result.returncode:
            fail("Project test command failed: " + " ".join(argv))
    return reports


def session_warning(root: Path) -> dict:
    database = Path.home() / ".copilot/session-store.db"
    if not database.is_file():
        return {"status": "unavailable"}
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            connection.execute("PRAGMA query_only=ON")
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if not {"assistant_usage_events", "sessions"}.issubset(tables):
                return {"status": "unavailable"}
            registry = load_registry(root)
            heavy = {
                model_for(registry, "review").lower(),
                registry["tiers"]["architect"]["model"].lower(),
                *(model.lower() for model in registry["tiers"]["architect"].get("candidates", [])),
            }
            placeholders = ",".join("?" for _ in heavy)
            row = connection.execute(
                "SELECT MAX(e.input_tokens), "
                f"SUM(CASE WHEN lower(e.model) IN ({placeholders}) THEN 1 ELSE 0 END) "
                "FROM assistant_usage_events e JOIN sessions s ON s.id=e.session_id "
                "WHERE s.cwd=?",
                (*sorted(heavy), str(root.resolve())),
            ).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return {"status": "unavailable"}
    maximum, turns = int(row[0] or 0), int(row[1] or 0)
    thresholds = {"maxInputTokensPerCall": 90000, "maxHeavyModelTurns": 25}
    return {
        "status": "warn" if maximum > 90000 or turns > 25 else "ok",
        "scope": "workspace-aggregate",
        "maxInputTokensPerCall": maximum,
        "heavyModelTurns": turns,
        "thresholds": thresholds,
    }


def open_issue_matches(root: Path, selector: str | None) -> list[dict]:
    if selector is None:
        return []
    identifier, number = normalize_work_item(selector)
    return matching_issues(root, identifier, number, open_only=True)


CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+"
    r"(?:(?:[\w.-]+/[\w.-]+)?#\d+|https?://github\.com/[\w.-]+/[\w.-]+/issues/\d+)",
    re.I,
)


def verify_remote_base(root: Path, base: str) -> str:
    ref = git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if not ref.startswith("refs/remotes/origin/"):
        fail("Remote default branch is unavailable")
    default_branch = ref.rsplit("/", 1)[-1]
    result = run(
        ["git", "ls-remote", "--exit-code", "origin", "refs/heads/" + default_branch],
        root, timeout=30, check=False,
    )
    if result.returncode:
        fail("Live origin default branch is unavailable")
    remote_head = result.stdout.split()[0] if result.stdout.split() else ""
    if remote_head != base:
        fail("LIVE_BASE_MOVED: tracked origin default branch differs from base")
    return default_branch


def github_repository(root: Path) -> str:
    repo = origin_repository(root)
    if not repo:
        fail("Canonical GitHub origin is unavailable")
    return repo


def create_or_reuse_pr(root: Path, selector: str | None, title: str,
                       branch: str, head: str, base_branch: str,
                       close_issue: bool, issues: list[dict] | None = None) -> dict:
    if shutil.which("gh") is None:
        fail("GitHub CLI is unavailable")
    repo = github_repository(root)
    issues = issues if issues is not None else (
        open_issue_matches(root, selector) if selector or close_issue else []
    )
    close_number = None
    diagnostic = None
    if len(issues) == 1:
        close_number = int(issues[0]["number"])
    else:
        diagnostic = "No unique open Issue matched; automatic closing reference omitted"
    if len(issues) > 1 and CLOSING_RE.search(title):
        fail("Ambiguous Issue match forbids an unintended closing reference")
    listing = run(
        ["gh", "pr", "list", "--repo", repo, "--head", branch,
         "--state", "open", "--json", "number,url,title,body,baseRefName,isCrossRepository",
         "--limit", "2"],
        root, timeout=30, check=False,
    )
    if listing.returncode:
        fail("Unable to inspect pull requests for the delivery branch")
    prs = json.loads(listing.stdout)
    if len(prs) > 1:
        fail("More than one open pull request matches the delivery branch")
    if prs:
        current = prs[0]
        if current.get("baseRefName") != base_branch or current.get("isCrossRepository"):
            fail("Existing pull request has an unexpected base or origin")
        body = current.get("body") or ""
        if len(issues) > 1 and CLOSING_RE.search(body):
            fail("Ambiguous Issue match forbids an unintended closing reference")
        return {"number": current.get("number"), "url": current.get("url"),
                "closeIssue": close_number, "diagnostic": diagnostic}
    if close_number is not None:
        body = f"Closes #{close_number}\n\nValidated at `{head}`. Review and merge remain subject to project policy."
    else:
        body = f"Validated at `{head}`. Review and merge remain subject to project policy."
    created = run(
        ["gh", "pr", "create", "--repo", repo, "--title", title, "--body", body,
         "--base", base_branch, "--head", branch],
        root, timeout=60, check=False,
    )
    if created.returncode:
        fail("Pull request creation failed")
    match = re.search(r"/pull/(\d+)", created.stdout.strip())
    return {"number": int(match.group(1)) if match else None,
            "url": created.stdout.strip(), "closeIssue": close_number,
            "diagnostic": diagnostic}


def observe_ci(root: Path, pr_number: int | None, head: str) -> dict:
    observer = root / "tools/project-forge-core/ci-observe.py"
    if observer.is_symlink():
        fail("CI observer symlink refused")
    if not observer.is_file() or pr_number is None:
        return {"status": "unavailable"}
    result = run(
        [sys.executable, "-B", str(observer), "--repo", github_repository(root),
         "--pr", str(pr_number), "--head", head, "--compact", "--wait-seconds", "0"],
        root, timeout=40, check=False,
    )
    return {"status": "observed" if result.returncode == 0 else "pending-or-failed",
            "exitCode": result.returncode,
            "outputTail": (result.stdout + result.stderr).strip()[-1500:]}


def ship(root: Path, *, selector: str | None, title: str, base: str,
         allow_paths: list[str], risk: str = "standard",
         reviewed_head: str | None = None, prepare_pr: bool = False,
         close_issue: bool = False, dry_run: bool = False) -> dict:
    if not title.strip() or risk not in {"light", "standard", "elevated"}:
        fail("A title and supported risk level are required")
    if not SHA_RE.fullmatch(base):
        fail("Exact 40-character base SHA required")
    if reviewed_head is not None and not SHA_RE.fullmatch(reviewed_head):
        fail("Reviewed HEAD must be a 40-character SHA")
    if not allow_paths or len(allow_paths) != len(set(allow_paths)):
        fail("Provide unique --allow-path values")
    allowed = [safe_relative(path) for path in allow_paths]
    if any(any(char in path for char in "*?[]") for path in allowed):
        fail("Wildcards are not valid allow-list paths")
    for path in allowed:
        if path in {"CORE_BASELINE.json", "PROJECT_FORGE_BASELINE.json"}:
            fail("Baseline files are not allowed in ordinary feature delivery")
    initial = ensure_allowed_scope(root, base, allowed)
    baseline_result = validate_baselines(root)
    candidate_paths = sorted(set(initial["changedPaths"]) | set(allowed))
    before_head = initial["head"]
    before_index = staged_index_digests(root, allowed)
    before_tree = committed_tree_digests(root, before_head, allowed)
    before_working = working_tree_digests(root, allowed)
    before_visible = changed_paths(root)
    secret_scan = scan_candidate_blobs(root, base, before_head, allowed)
    if close_issue and selector is None:
        fail("--close-issue requires an Issue selector")
    tests = run_declared_tests(root)
    if (git(root, "rev-parse", "HEAD") != before_head
            or staged_index_digests(root, allowed) != before_index
            or committed_tree_digests(root, before_head, allowed) != before_tree
            or working_tree_digests(root, allowed) != before_working
            or changed_paths(root) != before_visible):
        fail("CANDIDATE_CHANGED_DURING_VALIDATION")
    if dry_run:
        return {"status": "DRY_RUN", "head": before_head,
                "scope": candidate_paths, "baselineChecks": baseline_result,
                "secretScan": secret_scan, "tests": tests,
                "sessionWarning": session_warning(root),
                "gitWrites": False, "githubWrites": False}
    branch = git(root, "branch", "--show-current")
    if not branch.startswith("work/") or branch == "work/":
        fail("Delivery commits require a work/* branch")
    head = before_head
    changed = changed_paths(root)
    staged_changes = set(changed["staged"]) | set(changed["unstaged"]) | set(changed["untracked"])
    if staged_changes:
        git(root, "add", "--", *sorted(staged_changes))
        if staged_index_digests(root, allowed) != working_tree_digests(root, allowed):
            fail("Index changed during candidate staging")
        git(root, "commit", "-m", title.strip(), "-m",
            "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>")
        head = git(root, "rev-parse", "HEAD")
        if (committed_tree_digests(root, head, allowed) != working_tree_digests(root, allowed)
                or git(root, "status", "--porcelain=v1", "--untracked-files=all")):
            fail("Candidate changed during commit or commit hooks")
    elif head == base:
        fail("No staged, unstaged, untracked, or committed delivery change exists")
    commits, delivered_paths = committed_paths(root, base, head)
    if not commits:
        fail("No new delivery commit exists")
    if set(delivered_paths) - set(allowed):
        fail("Committed path escaped the allow-list")
    if risk == "elevated" and (
        not prepare_pr or reviewed_head != head
    ):
        return {
            "status": "STOPPED_PRE_PR_ELEVATED_GATE", "head": head,
            "scope": delivered_paths, "commits": commits,
            "note": "The reviewed SHA is a stale-head guard only, never approval.",
            "sessionWarning": session_warning(root),
        }
    if not prepare_pr:
        return {"status": "STOPPED_PRE_PR", "head": head,
                "scope": delivered_paths, "commits": commits,
                "sessionWarning": session_warning(root)}
    default_branch = verify_remote_base(root, base)
    matches = open_issue_matches(root, selector) if selector or close_issue else []
    if CLOSING_RE.search(title) and len(matches) != 1:
        fail("Title carries a closing reference without one unique open Issue")
    git(root, "push", "-u", "origin", branch)
    pull_request = create_or_reuse_pr(
        root, selector, title.strip(), branch, head, default_branch, close_issue, matches,
    )
    observation = observe_ci(root, pull_request.get("number"), head)
    return {"status": "PREPARED", "head": head, "scope": delivered_paths,
            "commits": commits, "pullRequest": pull_request,
            "ciObservation": observation, "sessionWarning": session_warning(root)}


def external_temp_dir(root: Path):
    resolved_root = root.resolve()
    candidates = [
        os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP"),
        tempfile.gettempdir(), str(resolved_root.parent),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        try:
            if not path.is_dir() or path.is_symlink():
                continue
            absolute = path.resolve()
        except OSError:
            continue
        if absolute != resolved_root and not absolute.is_relative_to(resolved_root):
            return tempfile.TemporaryDirectory(prefix="forge-package-", dir=absolute)
    fail("No external temporary holder is available")


def npm_integrity(path: Path) -> str:
    digest = hashlib.sha512(path.read_bytes()).digest()
    import base64
    return "sha512-" + base64.b64encode(digest).decode("ascii")


def package_version_from_tarball(path: Path) -> str:
    import tarfile
    try:
        with tarfile.open(path, "r:gz") as archive:
            member = archive.getmember("package/package.json")
            stream = archive.extractfile(member)
            if stream is None:
                fail("Package archive does not contain package metadata")
            data = json.loads(stream.read().decode("utf-8"))
    except (OSError, KeyError, tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Package tarball metadata is invalid") from exc
    value = data.get("version")
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        fail("Package archive has an unsupported version")
    return value


def tracked_path_set(root: Path) -> set[str]:
    raw = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return set(nul_paths(raw))


def write_bootstrap_integrity(root: Path, version: str, integrity: str) -> None:
    path = root / "PROJECT_BOOTSTRAP.json"
    if not path.exists():
        return
    if path.is_symlink() or not path.is_file():
        fail("PROJECT_BOOTSTRAP.json must be a regular file")
    value = json.loads(path.read_text(encoding="utf-8"))
    generation = value.setdefault("generation", {})
    if not isinstance(generation, dict):
        fail("PROJECT_BOOTSTRAP.json generation field must be an object")
    project = generation.setdefault("project-forge", {})
    if not isinstance(project, dict):
        fail("PROJECT_BOOTSTRAP.json Project Forge record must be an object")
    project["version"] = version
    project["integrity"] = integrity
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def rollback_package_apply(root: Path, before: set[str]) -> None:
    restored = run(["git", "checkout", "--", "."], root, timeout=60, check=False)
    if restored.returncode:
        fail("Package apply failed and tracked-file restoration was not confirmed")
    after = tracked_path_set(root)
    for relative in sorted(after - before, reverse=True):
        target = root / relative
        if target.is_symlink() or target.is_file():
            target.unlink()
    tracked = set(nul_paths(git(root, "ls-files", "--cached", "-z")))
    for relative in tracked:
        target = root / relative
        if not target.exists() and not target.is_symlink():
            fail("Package rollback did not restore tracked path: " + relative)
        expected = subprocess_bytes(root, "show", "HEAD:" + relative)
        actual = os.readlink(target).encode("utf-8") if target.is_symlink() else target.read_bytes()
        if actual != expected:
            fail("Package rollback byte check failed: " + relative)
    if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
        fail("Package rollback left repository changes")


def update_package(root: Path, *, version: str | None = None,
                   tarball: Path | None = None,
                   expected_integrity: str | None = None,
                   apply: bool = False) -> dict:
    if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
        fail("Package update requires an unmodified Git worktree")
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        fail("npm and Node.js are required")
    if version is not None and not VERSION_RE.fullmatch(version):
        fail("Version must have X.Y.Z form")
    if expected_integrity is not None and not expected_integrity.startswith("sha512-"):
        fail("Expected integrity must have sha512-... form")
    with external_temp_dir(root) as holder_name:
        holder = Path(holder_name)
        expected = None
        selected_tarball: Path
        if tarball is not None:
            supplied = tarball.expanduser()
            if supplied.is_symlink() or not supplied.is_file():
                fail("Tarball must be a regular file")
            selected_tarball = supplied.resolve()
            archive_version = package_version_from_tarball(selected_tarball)
            if version is not None and archive_version != version:
                fail("Tarball version differs from --version")
            version = archive_version
            if expected_integrity is not None:
                expected = expected_integrity
            else:
                registry = run(
                    [npm, "view", f"@mriekki/project-forge@{version}", "dist.integrity", "--json"],
                    root, timeout=60, check=False,
                )
                if registry.returncode:
                    fail("Registry package integrity is unavailable; pass --expected-integrity for offline candidates")
                expected = json.loads(registry.stdout)
                if not isinstance(expected, str) or not expected.startswith("sha512-"):
                    fail("Registry did not return SHA-512 integrity")
        else:
            if version is None:
                viewed = run([npm, "view", "@mriekki/project-forge", "version", "--json"],
                             root, timeout=60)
                version = json.loads(viewed.stdout)
            if not VERSION_RE.fullmatch(version):
                fail("Registry returned an unsupported package version")
            packed = run(
                [npm, "pack", f"@mriekki/project-forge@{version}", "--ignore-scripts",
                 "--json", "--pack-destination", str(holder)],
                root, timeout=180, check=False,
            )
            if packed.returncode:
                fail("Unable to fetch exact package tarball")
            values = json.loads(packed.stdout)
            if not isinstance(values, list) or not values or not values[0].get("filename"):
                fail("npm pack response is invalid")
            selected_tarball = holder / values[0]["filename"]
            if expected_integrity is not None:
                expected = expected_integrity
            else:
                registry = run(
                    [npm, "view", f"@mriekki/project-forge@{version}", "dist.integrity", "--json"],
                    root, timeout=60, check=False,
                )
                if registry.returncode:
                    fail("Registry package integrity is unavailable")
                expected = json.loads(registry.stdout)
                if not isinstance(expected, str) or not expected.startswith("sha512-"):
                    fail("Registry did not return SHA-512 integrity")
        observed = npm_integrity(selected_tarball)
        if observed != expected:
            fail("Package archive SHA-512 integrity mismatch")
        install = run(
            [npm, "install", "--prefix", str(holder), "--offline", "--ignore-scripts",
             "--no-audit", "--no-fund", str(selected_tarball)],
            root, timeout=300, check=False,
        )
        if install.returncode:
            fail("Verified package could not be installed offline")
        cli = holder / "node_modules/@mriekki/project-forge/bin/project-forge.mjs"
        if not cli.is_file() or cli.is_symlink():
            fail("Verified archive is missing the package CLI")
        command = [node, str(cli), "update", "--root", str(root)]
        if not apply:
            operation = run(command, root, timeout=900, check=False)
            if operation.returncode:
                fail("Package update command failed: " + (operation.stdout + operation.stderr)[-2000:])
            return {"status": "PREVIEW", "version": version, "integrity": observed,
                    "outputTail": (operation.stdout + operation.stderr).strip()[-2000:],
                    "writes": False}
        before = tracked_path_set(root)
        command.append("--apply")
        try:
            operation = run(command, root, timeout=900, check=False)
            if operation.returncode:
                fail("Package update command failed: " + (operation.stdout + operation.stderr)[-2000:])
            write_bootstrap_integrity(root, version, observed)
            check_path = root / "tools/project-forge-package/check-managed-baselines.py"
            if check_path.is_file():
                check_result = run(
                    [sys.executable, "-B", str(check_path), "--root", str(root)],
                    root, timeout=90, check=False,
                )
                if check_result.returncode:
                    fail("Managed-baseline verification failed after update")
            checked = run([node, str(cli), "check", "--root", str(root)],
                          root, timeout=600, check=False)
            if checked.returncode:
                fail("Package check failed after update")
        except BaseException:
            rollback_package_apply(root, before)
            raise
        return {"status": "APPLIED", "version": version, "integrity": observed,
                "outputTail": (operation.stdout + operation.stderr).strip()[-2000:],
                "writes": True}


WORKFLOW_V2 = """# Project Instructions

## Workflow v2
Use `python3 tools/project-forge-core/forge_cli.py preflight` before bounded work.
Keep ordinary feature work focused on its work-item brief or README and named code.
Use `.project-forge/spec.md` only when explicitly required; keep it within 80 lines.
Do not inspect `docs/project-forge/*.md` for ordinary feature work.
Run the Project's declared test command and preserve unrelated files and local choices.
Use `forge_cli.py ship` for scoped delivery; review and merge remain separate gates.
F5 `dev-loopback` is the fast local path; `:18443` is the shared HTTPS path.

## Project stack and commands
"""


def preserved_project_lines(text: str) -> list[str]:
    lines = text.splitlines()
    kept = []
    section = False
    fenced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            section = bool(re.search(r"stack|build|test|command|runtime", stripped, re.I))
            if section:
                kept.append(line)
            continue
        if stripped.startswith("```"):
            if section:
                kept.append(line)
            fenced = not fenced
            continue
        if section or fenced or re.search(
            r"(?:scripts/|npm (?:run|test)|dotnet (?:build|test|run)|"
            r"python(?:3)?\s+|pytest|cargo (?:test|build)|go test|mvn test)",
            line, re.I,
        ):
            kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


def migrate_agents(path: Path) -> str:
    if path.is_symlink():
        fail("AGENTS.md symlink refused")
    previous = path.read_text(encoding="utf-8") if path.is_file() else ""
    preserved = preserved_project_lines(previous)
    result = WORKFLOW_V2 + ("\n".join(preserved) + "\n" if preserved else "_Declare the local stack and test command here._\n")
    if word_count(result) > 300:
        fail("Aligned AGENTS.md would exceed 300 words while retaining project commands")
    return result


def json_document(path: Path, fallback: dict) -> tuple[dict, str | None]:
    if not path.exists():
        return fallback, None
    if path.is_symlink() or not path.is_file():
        fail("Migration input must be a regular file: " + str(path))
    text = path.read_text(encoding="utf-8")
    value = parse_jsonc(text)["value"]
    if not isinstance(value, dict):
        fail("JSONC file root must be an object: " + str(path))
    return value, text


def launch_configuration(*, build_task: bool) -> dict:
    value = {
        "name": "F5 dev-loopback",
        "type": "coreclr",
        "request": "launch",
        "program": "${workspaceFolder}/bin/Debug/net10.0/Project.dll",
        "cwd": "${workspaceFolder}",
        "launchSettingsProfile": "dev-loopback",
    }
    if build_task:
        value["preLaunchTask"] = "Project Forge: Build"
    return value


def migrate_plan(root: Path) -> dict[str, tuple[str | None, str]]:
    changes: dict[str, tuple[str | None, str]] = {}
    ignore_path = root / ".gitignore"
    if ignore_path.is_symlink():
        fail(".gitignore symlink refused")
    old_ignore = ignore_path.read_text(encoding="utf-8") if ignore_path.is_file() else ""
    ignore_lines = {line.strip() for line in old_ignore.splitlines()}
    if not any(line in ignore_lines for line in (
        "/.project-forge/", "/.project-forge", ".project-forge/", "**/.project-forge/",
    )):
        ignore_text = old_ignore
        if ignore_text and not ignore_text.endswith("\n"):
            ignore_text += "\n"
        ignore_text += "/.project-forge/spec*.md\n"
        changes[".gitignore"] = (old_ignore if ignore_path.exists() else None, ignore_text)
    agents_path = root / "AGENTS.md"
    old_agents = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else None
    new_agents = migrate_agents(agents_path)
    if old_agents != new_agents:
        changes["AGENTS.md"] = (old_agents, new_agents)
    scripts = [script for script in ("scripts/local.py", "scripts/project.py")
               if (root / script).is_file()]
    launch_path = root / ".vscode/launch.json"
    launch, launch_text = json_document(launch_path, {"version": "0.2.0", "configurations": []})
    configurations = launch.get("configurations")
    if configurations == [] or configurations is None and launch_text is None:
        launch["configurations"] = [launch_configuration(build_task=bool(scripts))]
        new_text = json.dumps(launch, indent=2, ensure_ascii=False) + "\n"
        if launch_text != new_text:
            changes[".vscode/launch.json"] = (launch_text, new_text)
    tasks_path = root / ".vscode/tasks.json"
    if scripts:
        tasks, tasks_text = json_document(
            tasks_path, {"version": "2.0.0", "tasks": [], "inputs": []},
        )
        existing = tasks.get("tasks", [])
        if not isinstance(existing, list):
            fail(".vscode/tasks.json tasks must be an array")
        labels = {item.get("label") for item in existing if isinstance(item, dict)}
        script = scripts[0]
        for action_name in ("build", "test"):
            label = f"Project Forge: {action_name.title()}"
            if label in labels:
                continue
            existing.append({
                "label": label, "type": "process", "command": sys.executable,
                "args": [script, action_name], "problemMatcher": [],
                "group": action_name,
            })
            labels.add(label)
        tasks["tasks"] = existing
        new_tasks = json.dumps(tasks, indent=2, ensure_ascii=False) + "\n"
        if tasks_text != new_tasks:
            changes[".vscode/tasks.json"] = (tasks_text, new_tasks)
    return changes


def migrate_consumer(root: Path, *, apply: bool = False) -> dict:
    root = root.resolve()
    changes = migrate_plan(root)
    reports = []
    for relative, (before, after) in sorted(changes.items()):
        diff = "".join(difflib.unified_diff(
            (before or "").splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=relative, tofile=relative,
        ))
        reports.append({"path": relative, "diff": diff})
    if apply:
        for relative, (_, after) in changes.items():
            path = root / relative
            refuse_symlinks(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(after, encoding="utf-8")
    return {"status": "APPLIED" if apply else "PREVIEW",
            "changes": reports, "writes": bool(apply and changes)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    setup_parser = commands.add_parser("setup")
    setup_mode = setup_parser.add_mutually_exclusive_group()
    setup_mode.add_argument("--check", action="store_true")
    setup_mode.add_argument("--apply", action="store_true")
    setup_parser.add_argument("--json", action="store_true")
    setup_parser.add_argument("--root", type=Path, default=Path.cwd())

    preflight_parser = commands.add_parser("preflight")
    preflight_parser.add_argument("id", nargs="?")
    preflight_parser.add_argument("--spec", default=".project-forge/spec.md")
    preflight_parser.add_argument("--json", action="store_true")
    preflight_parser.add_argument("--root", type=Path, default=Path.cwd())

    ship_parser = commands.add_parser("ship")
    ship_parser.add_argument("--id")
    ship_parser.add_argument("--title", required=True)
    ship_parser.add_argument("--base-sha", required=True)
    ship_parser.add_argument("--allow-path", action="append", required=True)
    ship_parser.add_argument("--risk", choices=("light", "standard", "elevated"), default="standard")
    ship_parser.add_argument("--reviewed-head-sha")
    ship_parser.add_argument("--prepare-pr", action="store_true")
    ship_parser.add_argument("--close-issue", action="store_true")
    ship_parser.add_argument("--dry-run", action="store_true")
    ship_parser.add_argument("--root", type=Path, default=Path.cwd())

    update_parser = commands.add_parser("update-package")
    update_parser.add_argument("--version")
    update_parser.add_argument("--tarball", type=Path)
    update_parser.add_argument("--expected-integrity")
    update_parser.add_argument("--apply", action="store_true")
    update_parser.add_argument("--root", type=Path, default=Path.cwd())

    migrate_parser = commands.add_parser("migrate-consumer")
    migrate_mode = migrate_parser.add_mutually_exclusive_group()
    migrate_mode.add_argument("--preview", action="store_true")
    migrate_mode.add_argument("--apply", action="store_true")
    migrate_parser.add_argument("--root", type=Path, default=Path.cwd())
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if sys.version_info < (3, 11):
            fail("Python 3.11 or newer is required")
        root = args.root.expanduser().resolve()
        if not root.is_dir():
            fail("Selected root directory does not exist")
        if args.command == "setup":
            result = setup(root, apply=args.apply)
            if args.json:
                print(json.dumps(result, sort_keys=True))
            else:
                entries = result["modelRouting"]["targets"]
                print("setup " + result["modelRouting"]["mode"] + ": "
                      + ", ".join(item["name"] + "=" + item["status"] for item in entries))
            return 2 if result["status"] == "FAILED" else 0
        if args.command == "preflight":
            result = preflight(root, args.id, args.spec)
            print(json.dumps(result, indent=2, sort_keys=True) if args.json else
                  json.dumps(result, separators=(",", ":"), sort_keys=True))
            if (result["spec"]["exists"] and not result["spec"]["withinLimit"]
                    or any(item["exitCode"] != 0 for item in result["baselineChecks"])):
                return 2
            return 0
        if args.command == "ship":
            result = ship(
                root, selector=args.id, title=args.title, base=args.base_sha,
                allow_paths=args.allow_path, risk=args.risk,
                reviewed_head=args.reviewed_head_sha, prepare_pr=args.prepare_pr,
                close_issue=args.close_issue, dry_run=args.dry_run,
            )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "update-package":
            result = update_package(
                root, version=args.version, tarball=args.tarball,
                expected_integrity=args.expected_integrity, apply=args.apply,
            )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        result = migrate_consumer(root, apply=args.apply)
        if args.apply:
            print(json.dumps({key: value for key, value in result.items() if key != "changes"},
                             indent=2, sort_keys=True))
        else:
            for item in result["changes"]:
                print(item["diff"], end="")
            if not result["changes"]:
                print("No migration changes required.")
        return 0
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error,
            subprocess.SubprocessError) as exc:
        parser.exit(2, f"forge_cli refused: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
