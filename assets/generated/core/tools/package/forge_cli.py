#!/usr/bin/env python3
"""Consumer workflow CLI. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import base64
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import fnmatch
import hashlib
import importlib.util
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
import time
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath
from typing import NoReturn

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
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
PACKAGE_SUBJECT_RE = re.compile(r"pf-update-[0-9]+(?:\.[0-9]+){2}(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?\Z")
LOCAL_SUBJECT_RE = re.compile(r"local-[0-9a-f]{16}\Z")
WORK_ITEM_PATTERN = r"(?:FB|EN)-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
WORK_ITEM_RE = re.compile(WORK_ITEM_PATTERN + r"\Z", re.I)
RULESET_RULE_TYPES = {
    "branch_name_pattern", "code_quality", "commit_author_email_pattern",
    "commit_message_pattern", "committer_email_pattern", "copilot_code_review",
    "creation", "deletion", "file_path_restriction", "max_file_path_length",
    "max_file_size", "merge_queue", "non_fast_forward", "pull_request",
    "required_code_scanning", "required_deployments", "required_linear_history",
    "required_signatures", "required_status_checks", "update", "workflows",
}
pr_fallback_checks: Callable[[Path, str, int, dict[str, dict]], set[str]] | None = None


def fail(message: str) -> None:
    raise ValueError(message)


class DocImpactError(ValueError):
    def __init__(self, code: str, message: str, **details) -> None:
        super().__init__(message)
        self.payload = {"code": code, "message": message, **details}


class ActiveBlockerError(ValueError):
    def __init__(self, blockers: dict[str, str]) -> None:
        paths = ", ".join(f".project-forge/{name}" for name in blockers.values())
        message = ("Resolve the active blocker before shipping: " if len(blockers) == 1 else
                   "Multiple blockers match this work item; resolve the ambiguity before shipping: ")
        super().__init__(message + paths)
        self.payload = {
            "code": "ACTIVE_BLOCKER_PRESENT",
            "message": str(self),
            "nextSteps": [
                f"Open + New Chat -> Sol (gpt-6.2-sol) and paste: /unblock {slug}"
                for slug in blockers
            ],
        }


class MissingSpecEvidenceError(ValueError):
    pass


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


def valid_sha512_integrity(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("sha512-"):
        return False
    try:
        digest = base64.b64decode(value[7:], validate=True)
    except ValueError:
        return False
    return len(digest) == 64 and base64.b64encode(digest).decode("ascii") == value[7:]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registry_path(root: Path) -> Path:
    for rel in (REGISTRY_RELATIVE, "config/ai-model-tiers.json"):
        candidate = root / rel
        if candidate.is_symlink():
            fail("Model-routing registry symlink refused")
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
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
    tiers = registry.get("tiers")
    value = tiers.get(tier) if isinstance(tiers, dict) else None
    if isinstance(value, dict):
        value = value.get("model")
    if not isinstance(value, str) or not value:
        fail(f"Model-routing registry has no usable {tier} tier")
    return value


def launch_model_choices(registry: dict, role: str) -> list[str]:
    """Models the owner may pick for a role, role default first."""
    if role not in COPILOT_SELECTABLE_ROLES:
        return []
    default = model_for(registry, COPILOT_ROLE_TIERS[role][0])
    model_for(registry, "implement")
    implement = registry["tiers"]["implement"]
    candidates = implement.get("candidates") if isinstance(implement, dict) else None
    if not (isinstance(candidates, list) and candidates
            and all(isinstance(item, str) and item for item in candidates)):
        fail("Model-routing registry has no implement tier choices")
    return [default, *(item for item in candidates if item != default)]



# Advisory policy only. This command deliberately has no provider, telemetry,
# launch, git or network adapter and never asserts installed availability.
ROUTING_FIELDS = {
    "phase": ("analyze", "plan", "implement", "review", "unblock", "deliver", "work", "unknown"),
    "workKind": ("deterministic", "mechanical", "substantive", "unknown"),
    "complexity": ("low", "medium", "high", "unknown"),
    "risk": ("LIGHT", "STANDARD", "ELEVATED", "unknown"),
    "host": ("native", "github-first", "unknown"),
}
ROUTING_MODEL = re.compile(
    r"(?:gpt-[0-9]+(?:\.[0-9]+)?-(?:sol|luna|terra|astra|nano|codex)"
    r"|claude-(?:sonnet|opus|haiku|fable)-[0-9]+(?:\.[0-9]+)?"
    r"|gemini-[0-9]+(?:\.[0-9]+)?-(?:carbon|pro|flash))\Z"
)


def routing_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail("Duplicate routing JSON field")
        result[key] = value
    return result


def routing_request(raw: str) -> dict:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1024:
        fail("Invalid routing request")
    try:
        value = json.loads(raw, object_pairs_hook=routing_object)
    except (ValueError, RecursionError):
        fail("Invalid routing request")
    if (not isinstance(value, dict) or set(value) != {"version", *ROUTING_FIELDS}
            or type(value["version"]) is not int or value["version"] != 1
            or any(not isinstance(value[k], str) or value[k] not in choices
                   for k, choices in ROUTING_FIELDS.items())):
        fail("Unsupported routing request")
    return value


def routing_advice(root: Path, raw: str) -> dict:
    req = routing_request(raw)
    # Read only the same registry the launchers use. Fail closed on invalid or
    # excessive data, without reflecting arbitrary local registry content.
    try:
        path = registry_path(root)
        if not path.resolve().is_relative_to(root.resolve()):
            fail("Routing registry is outside selected workspace")
        with path.open("rb") as stream:
            payload = stream.read(65537)
        if len(payload) > 65536:
            fail("Routing registry exceeds limit")
        registry = json.loads(payload, object_pairs_hook=routing_object)
        if (not isinstance(registry, dict) or type(registry.get("schemaVersion")) is not int
                or registry["schemaVersion"] != 1):
            fail("Unsupported routing registry")
        fast, impl, review, arch = (model_for(registry, tier) for tier in
                                     ("fast_exec", "implement", "review", "architect"))
        implementation = launch_model_choices(registry, "implement")
        recovery = launch_model_choices(registry, "unblock")
        architect = registry["tiers"]["architect"]
        architect_choices = architect.get("candidates") if isinstance(architect, dict) else [arch]
        if not isinstance(architect_choices, list) or arch not in architect_choices:
            fail("Invalid architect candidates")
        ids = [fast, impl, review, arch, *implementation, *recovery, *architect_choices]
        if len(ids) > 32 or any(not isinstance(x, str) or len(x) > 80
                                or not ROUTING_MODEL.fullmatch(x) for x in ids):
            fail("Invalid routing registry model")
        if any(len(values) != len(set(values)) or len(values) > 12
               for values in (implementation, recovery, architect_choices)):
            fail("Ambiguous routing registry choices")
        exceptional = set(architect_choices) - {arch}
        if exceptional.intersection((fast, impl, review)):
            fail("Conflicting ordinary and exceptional preferences")
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        fail("Routing policy unavailable")

    phase, kind, complexity, risk, host = (req[k] for k in
        ("phase", "workKind", "complexity", "risk", "host"))
    requires_review = True if phase == "review" or risk == "ELEVATED" else None if risk == "unknown" else False
    native_required = None if risk == "unknown" else risk == "ELEVATED"
    effort = {"low": "medium", "medium": "medium", "high": "high"}.get(complexity)
    reasons = []
    model, choices = None, []
    status = "no-recommendation"
    if native_required and host == "github-first":
        reasons.append("native-required")
    elif phase == "review":
        model, choices = review, []
        reasons.append("independent-review")
    elif kind == "deterministic" and phase != "unknown":
        # This advice concerns a deterministic action only; required review
        # and all work-item gates remain separately applicable.
        status = "deterministic"
        reasons.append("deterministic-first")
    elif phase in ("analyze", "plan"):
        if phase == "analyze" and kind == "mechanical" and complexity == "low" and risk in ("LIGHT", "STANDARD"):
            model = fast
            reasons.append("simple-triage")
        else:
            model = arch
            reasons.append("analysis-planning")
    elif phase in ("implement", "work"):
        if kind == "mechanical" and complexity in ("low", "medium") and risk in ("LIGHT", "STANDARD") and fast in implementation:
            model = fast
            reasons.append("mechanical")
        else:
            model = impl
            reasons.append("implementation")
        # Fast execution is not offered as a routine alternative on difficult
        # or consequential work. Candidate membership is launcher policy.
        choices = [x for x in implementation if x != model and x not in exceptional and
                   (x != fast or (kind == "mechanical" and complexity in ("low", "medium") and risk in ("LIGHT", "STANDARD")))]
    elif phase == "unblock":
        model = arch
        choices = [x for x in recovery if x not in (model, fast) and x not in exceptional]
        reasons.append("bounded-recovery")
    else:
        reasons.append("insufficient-context")
    # An exceptional architect candidate is not an ordinary launch choice.
    # Do not infer model tiers from identifier names or propose Carbon rescue.
    if model is not None:
        status = "policy-preference"
    if status != "policy-preference":
        effort = None
    if requires_review and "independent-review" not in reasons:
        reasons.append("independent-review")
    if native_required and "native-required" not in reasons:
        reasons.append("native-required")
    if risk == "unknown" or host == "unknown":
        reasons.append("route-unverified")
    reasons.append("session-continuity")
    return {
        "version": 1, "request": req, "status": status,
        "model": model, "suggestedEffort": effort, "alternatives": choices,
        "modelAvailability": "unknown" if model is not None else "not-applicable",
        "effortAvailability": "unknown" if model is not None else "not-applicable",
        "policyDigest": sha256(json.dumps(registry["tiers"], sort_keys=True,
                                          separators=(",", ":")).encode("utf-8")),
        "reasonCodes": reasons, "independentReviewRequiredByRoleOrRisk": requires_review,
        "nativeRequiredByRisk": native_required, "adaptiveEvidence": "insufficient",
    }


def add_routing_advice_parser(commands, *, source=False):
    parser = commands.add_parser("routing-advice", help="Read-only policy guidance; no model launch")
    parser.add_argument("--request", required=True, metavar="JSON")
    parser.add_argument("--json", action="store_true", required=True)
    if not source:
        parser.add_argument("--root", type=Path, default=Path.cwd())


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


_NON_IDENTITY_SECTION_HEADING_RE = re.compile(
    r"^#+\s*(?:Dependencies|Out\s+of\s+Scope|Non-scope|Related(?:\s+Work)?|See\s+Also)\b",
    re.I,
)
_NON_IDENTITY_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:depends\s+on|dependency|dependencies|blocked\s+by|blocks|"
    r"related\s+to|see\s+also|prerequisite(?:s)?|after|requires)\b",
    re.I,
)


def _extract_identity_link_body(body: str) -> str:
    kept: list[str] = []
    skip_section = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            skip_section = bool(_NON_IDENTITY_SECTION_HEADING_RE.match(stripped))
            continue
        if skip_section or _NON_IDENTITY_LINE_RE.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept)


def verified_spec_link(body: str, repo: str, identifier: str, root: Path) -> bool:
    resolved_root = root.resolve()
    for raw_url in re.findall(r"https?://github\.com/[^\s)>]+", body or ""):
        url = urllib.parse.urlparse(raw_url.rstrip(".,;"))
        parts = url.path.strip("/").split("/")
        if (url.netloc.lower() != "github.com" or url.query or url.fragment
                or len(parts) < 5 or "/".join(parts[:2]).lower() != repo.lower()):
            continue
        if parts[2] != "blob":
            continue
        relative = "/".join(parts[4:])
        if relative.startswith("docs/work-items/"):
            rel_parts = relative.split("/")
            if (len(rel_parts) != 4
                    or not re.match(rf"^{re.escape(identifier)}(?:-|$)", rel_parts[2], re.I)
                    or rel_parts[3] not in {"brief.md", "README.md"}):
                continue
            try:
                safe_rel = safe_relative(relative)
                candidate = resolved_root / safe_rel
                refuse_symlink_components(resolved_root, candidate)
            except ValueError:
                continue
            if candidate.is_file() and candidate.resolve().is_relative_to(resolved_root):
                return True
    return False


def has_explicit_issue_association(
    root: Path, repo: str, issue: dict, identifier: str,
) -> bool:
    if not WORK_ITEM_RE.fullmatch(identifier):
        return False
    target = identifier.upper()
    body = issue.get("body")
    title = issue.get("title")
    if (body is not None and not isinstance(body, str)) or (
        title is not None and not isinstance(title, str)
    ):
        return False
    body_text = body or ""
    title_text = title or ""
    raw_markers = [
        match.group(1).strip()
        for match in re.finditer(
            r"<!--\s*project-forge-work-item:\s*(.*?)\s*-->", body_text, re.I,
        )
    ]
    if any(not WORK_ITEM_RE.fullmatch(token) for token in raw_markers):
        return False
    marker_ids = {token.upper() for token in raw_markers}
    if len(marker_ids) > 1 or (marker_ids and marker_ids != {target}):
        return False
    prefix = re.match(rf"^\s*\[({WORK_ITEM_PATTERN})\](?:\s|$)", title_text, re.I)
    if prefix and prefix.group(1).upper() != target:
        return False
    identity_body = _extract_identity_link_body(body_text)
    has_verified_link = False
    for raw_url in re.findall(r"https?://github\.com/[^\s)>]+", identity_body, re.I):
        parsed = urllib.parse.urlparse(raw_url.rstrip(".,;"))
        parts = parsed.path.strip("/").split("/")
        if (parsed.netloc.lower() != "github.com" or len(parts) < 5
                or "/".join(parts[:2]).lower() != repo.lower()
                or parts[2] != "blob"):
            continue
        relative = "/".join(parts[4:])
        spec_match = re.fullmatch(
            r"\.project-forge/spec-([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\.md",
            relative,
            re.I,
        )
        if spec_match:
            if spec_match.group(1).lower() not in {target.lower(), str(issue.get("number"))}:
                return False
            continue
        rel_parts = relative.split("/")
        if (len(rel_parts) == 4 and rel_parts[0] == "docs"
                and rel_parts[1] == "work-items"
                and rel_parts[3] in {"brief.md", "README.md"}):
            if not re.match(rf"^{re.escape(target)}(?:-|$)", rel_parts[2], re.I):
                return False
            if verified_spec_link(raw_url, repo, target, root):
                has_verified_link = True
    return bool(marker_ids == {target} or has_verified_link)


def matching_issues(root: Path, identifier: str | None,
                    issue_number: int | None, *, open_only: bool = False,
                    strict: bool = False) -> list[dict]:
    repo = origin_repository(root)
    if not repo or not GITHUB_REPO_RE.fullmatch(repo) or shutil.which("gh") is None:
        if strict:
            fail("GitHub Issue lookup is unavailable")
        return []
    if identifier is None and issue_number is None:
        return []
    owner, name = repo.split("/", 1)
    if identifier is None:
        if type(issue_number) is not int or issue_number < 1:
            if strict:
                fail("GitHub Issue lookup is incomplete or invalid")
            return []
        query = (
            "query IssueByNumber($owner: String!, $name: String!, $number: Int!) { "
            "repository(owner: $owner, name: $name) { "
            "issue(number: $number) { number title body state url } } }"
        )
        result = run(
            ["gh", "api", "graphql", "--hostname", "github.com",
             "-f", "query=" + query, "-F", "owner=" + owner,
             "-F", "name=" + name, "-F", "number=" + str(issue_number)],
            root, timeout=30, check=False,
        )
        payload = None
        if (result.stdout or "").strip():
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError as exc:
                if strict and not result.returncode:
                    raise ValueError("GitHub Issue lookup returned invalid data") from exc
                payload = None
        if isinstance(payload, dict):
            data = payload.get("data")
            repository = data.get("repository") if isinstance(data, dict) else None
            errors = payload.get("errors")
            if (isinstance(repository, dict) and repository.get("issue") is None
                    and isinstance(errors, list) and errors
                    and all(
                        isinstance(err, dict)
                        and err.get("type") == "NOT_FOUND"
                        and err.get("path") == ["repository", "issue"]
                        for err in errors
                    )):
                return []
            if not result.returncode and not errors and isinstance(repository, dict):
                issue = repository.get("issue")
                if issue is None:
                    return []
                if (not isinstance(issue, dict)
                        or issue.get("number") != issue_number
                        or issue.get("state") not in {"OPEN", "CLOSED", "open", "closed"}
                        or not isinstance(issue.get("url"), str)):
                    if strict:
                        fail("GitHub Issue lookup is incomplete or invalid")
                    return []
                if open_only and issue.get("state") not in {"OPEN", "open"}:
                    return []
                return [issue]
        if strict:
            fail("GitHub Issue lookup failed")
        return []

    states_literal = "[OPEN]" if open_only else "[OPEN, CLOSED]"
    issues: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(10000):
        cursor_var = ", $cursor: String!" if cursor is not None else ""
        after_arg = ", after: $cursor" if cursor is not None else ""
        query = (
            "query IssuesPage($owner: String!, $name: String!" + cursor_var + ") { "
            "repository(owner: $owner, name: $name) { "
            "issues(first: 100, states: " + states_literal + after_arg + ") { "
            "nodes { number title body state url } "
            "pageInfo { hasNextPage endCursor } } } }"
        )
        argv = [
            "gh", "api", "graphql", "--hostname", "github.com",
            "-f", "query=" + query, "-F", "owner=" + owner, "-F", "name=" + name,
        ]
        if cursor is not None:
            argv.extend(["-F", "cursor=" + cursor])
        result = run(argv, root, timeout=30, check=False)
        if result.returncode:
            if strict:
                fail("GitHub Issue lookup failed")
            return []
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError("GitHub Issue lookup returned invalid data") from exc
            return []
        if not isinstance(payload, dict) or payload.get("errors"):
            if strict:
                fail("GitHub Issue lookup failed")
            return []
        data = payload.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        connection = repository.get("issues") if isinstance(repository, dict) else None
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        page_info = connection.get("pageInfo") if isinstance(connection, dict) else None
        if (not isinstance(nodes, list) or not isinstance(page_info, dict)
                or type(page_info.get("hasNextPage")) is not bool
                or any(
                    not isinstance(item, dict)
                    or type(item.get("number")) is not int
                    or item["number"] < 1
                    for item in nodes
                )):
            if strict:
                fail("GitHub Issue lookup is incomplete or invalid")
            return []
        issues.extend(nodes)
        if not page_info["hasNextPage"]:
            break
        next_cursor = page_info.get("endCursor")
        if (not isinstance(next_cursor, str) or not next_cursor
                or next_cursor in seen_cursors):
            if strict:
                fail("GitHub Issue lookup pagination did not advance")
            return []
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        if strict:
            fail("GitHub Issue lookup pagination exceeded its safety limit")
        return []

    matches = []
    for issue in issues:
        if issue_number is not None and issue.get("number") == issue_number:
            matches.append(issue)
            continue
        body = issue.get("body") or ""
        marker = bool(re.search(
            r"<!--\s*project-forge-work-item:\s*" + re.escape(identifier) + r"\s*-->",
            body, re.I,
        ))
        title_prefix = bool(re.match(r"^\[" + re.escape(identifier) + r"\](?:\s|$)",
                                     issue.get("title") or "", re.I))
        link = verified_spec_link(_extract_identity_link_body(body), repo, identifier, root)
        if marker or title_prefix or link:
            matches.append(issue)
    return matches


def declared_commands(root: Path) -> list[dict]:
    commands = []
    for script in ("scripts/local.py", "scripts/project.py"):
        script_path = root / script
        if script_path.is_symlink():
            fail("Declared command script symlink refused: " + script)
        if script_path.is_file():
            for action in ("build", "test"):
                commands.append({"source": script, "kind": action,
                                 "argv": [sys.executable, script, action]})
            try:
                script_text = script_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                script_text = ""
            if re.search(r"""['"]dev-loopback['"]""", script_text):
                commands.append({"source": script, "kind": "loopback",
                                 "argv": [sys.executable, script, "dev-loopback"]})
    for pkg_rel in ("tests/browser/package.json", "web/app/package.json",
                    "web/package.json", "package.json"):
        pkg_path = root / pkg_rel
        if pkg_path.is_symlink():
            fail("Declared package manifest symlink refused: " + pkg_rel)
        if not pkg_path.is_file():
            continue
        try:
            pkg_data = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        scripts_map = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
        if not isinstance(scripts_map, dict):
            continue
        parent = Path(pkg_rel).parent.as_posix()
        prefix_args = ["--prefix", parent] if parent != "." else []
        for script_name in ("test:browser", "test:e2e", "e2e"):
            if isinstance(scripts_map.get(script_name), str) and scripts_map[script_name].strip():
                commands.append({
                    "source": pkg_rel, "kind": "browser",
                    "argv": ["npm", "run", script_name, *prefix_args],
                })
    task_path = root / ".vscode/tasks.json"
    if task_path.is_symlink():
        fail("Declared tasks configuration symlink refused: .vscode/tasks.json")
    if task_path.is_file():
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
            lowered = label.lower()
            raw_args = task.get("args", [])
            args_text = " ".join(str(item) for item in raw_args) if isinstance(raw_args, list) else ""
            combined = f"{lowered} {args_text.lower()}"
            if "dev-loopback" in combined and group_name != "build" and "build" not in lowered and task.get("command"):
                kind = "loopback"
            elif any(token in combined for token in ("playwright", "test:browser", "test:e2e")):
                kind = "browser"
            elif group_name == "test" or "test" in lowered:
                kind = "test"
            elif group_name == "build" or "build" in lowered:
                kind = "build"
            else:
                kind = None
            if kind:
                commands.append({"source": ".vscode/tasks.json", "kind": kind,
                                 "label": label, "command": task.get("command"),
                                 "args": raw_args if isinstance(raw_args, list) else []})
    return commands


def baseline_checks(root: Path) -> list[dict]:
    checks = []
    managed_relative = "tools/project-forge-package/check-managed-baselines.py"
    core_relative = "tools/project-forge-core/check-core-baseline.py"
    managed_helper = root / managed_relative
    baseline = root / "CORE_BASELINE.json"
    skip_legacy_core = False
    if managed_helper.is_file() and not managed_helper.is_symlink() and baseline.is_file() and not baseline.is_symlink():
        try:
            data = json.loads(baseline.read_text(encoding="utf-8"))
            schema_version = data.get("schemaVersion") if isinstance(data, dict) else None
            skip_legacy_core = (
                isinstance(schema_version, int) and not isinstance(schema_version, bool)
                and schema_version >= 2
            )
        except (OSError, ValueError):
            pass
    relatives = [managed_relative]
    if not skip_legacy_core:
        relatives.append(core_relative)
    for relative in relatives:
        root = root.resolve()
        relative = safe_relative(relative)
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


def is_spec_filename(name: str) -> bool:
    return re.fullmatch(
        r"spec(?:\.md|[-_][a-z0-9][a-z0-9_-]*\.md|\.?[0-9]+\.md)",
        name,
        re.IGNORECASE | re.ASCII,
    ) is not None


def active_spec_paths(root: Path) -> list[str]:
    directory = root / ".project-forge"
    if directory.is_symlink():
        fail("Spec directory symlink refused")
    if not directory.is_dir():
        return []
    paths = []
    for path in directory.iterdir():
        if not is_spec_filename(path.name):
            continue
        if path.is_symlink() or not path.is_file():
            fail("Spec must be a regular file: " + path.name)
        relative = safe_relative(path.relative_to(root).as_posix())
        if not path.resolve().is_relative_to(root.resolve()):
            fail("Spec must be contained in the selected workspace")
        paths.append(relative)
    return sorted(paths)


def refuse_symlink_components(root: Path, path: Path) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        fail("Path must be inside the selected workspace")
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            fail("Workspace path symlink refused")


def spec_slug(value: str) -> str:
    identifier, number = normalize_work_item(value)
    return str(number) if number is not None else identifier.lower()


def delivery_slug(value: str) -> str:
    lowered = value.lower()
    if LOCAL_SUBJECT_RE.fullmatch(lowered) or PACKAGE_SUBJECT_RE.fullmatch(lowered):
        return lowered
    return spec_slug(value)


def spec_path_for_slug(active: list[str], slug: str) -> str | None:
    expected = f".project-forge/spec-{slug}.md".casefold()
    matches = [path for path in active if path.casefold() == expected]
    if len(matches) > 1:
        fail(f"Multiple active specs match work-item selector {slug}")
    return matches[0] if matches else None


def verified_issue_spec_claims(issue: dict, repo: str | None) -> tuple[str | None, str | None] | None:
    body = issue.get("body") or ""
    claimed = {
        value.upper()
        for value in re.findall(
            rf"<!--\s*project-forge-work-item:\s*({WORK_ITEM_PATTERN})\s*-->",
            body, re.I,
        )
    }
    prefix = re.match(rf"^\s*\[({WORK_ITEM_PATTERN})\](?:\s|$)",
                      issue.get("title") or "", re.I)
    if prefix:
        claimed.add(prefix.group(1).upper())
    linked_slugs = set()
    if repo:
        for raw_url in re.findall(r"https?://github\.com/[^\s)>]+", body, re.I):
            parsed = urllib.parse.urlparse(raw_url.rstrip(".,;"))
            parts = parsed.path.strip("/").split("/")
            if (parsed.netloc.lower() != "github.com" or len(parts) < 5
                    or "/".join(parts[:2]).lower() != repo.lower()
                    or parts[2] != "blob"):
                continue
            relative = "/".join(parts[4:])
            match = re.fullmatch(
                r"\.project-forge/spec-([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\.md",
                relative,
                re.I,
            )
            if match:
                linked_slugs.add(match.group(1).lower())
    if len(claimed) > 1 or len(linked_slugs) > 1:
        return None
    named = next(iter(claimed)).lower() if claimed else None
    linked = next(iter(linked_slugs), None)
    if named and linked and linked not in {named, str(issue.get("number"))}:
        return None
    return named, linked


def verified_spec_aliases(issue: dict, repo: str | None,
                          active: set[str]) -> set[str]:
    claims = verified_issue_spec_claims(issue, repo)
    if claims is None:
        return set()
    named, linked = claims
    slug = linked or named
    return ({slug} if slug and f".project-forge/spec-{slug}.md"
            in {path.casefold() for path in active} else set())


def select_spec(root: Path, selector: str | None = None,
                explicit_path: str | None = None) -> tuple[str | None, list[str]]:
    root = root.resolve()
    active = active_spec_paths(root)
    active_set = set(active)
    selected = None
    if explicit_path is not None:
        relative = safe_relative(explicit_path)
        if relative.startswith(".project-forge/archive/"):
            fail("Archived specs cannot be selected")
        path = root / relative
        refuse_symlink_components(root, path)
        if not path.is_file() or not path.resolve().is_relative_to(root):
            fail("Spec must be a contained regular file")
        return relative, active
    if selector is not None:
        requested = spec_slug(selector)
        direct = spec_path_for_slug(active, requested)
        if direct is not None:
            return direct, active
        identifier, issue_number = normalize_work_item(selector)
        issues = matching_issues(root, identifier, issue_number)
        if len(issues) == 1:
            aliases = verified_spec_aliases(issues[0], origin_repository(root), active_set)
            if len(aliases) == 1:
                selected = spec_path_for_slug(active, next(iter(aliases)))
    if selected is None and len(active) == 1 and (
        selector is None or Path(active[0]).name.casefold() == "spec.md"
    ):
        selected = active[0]
    return selected, active


def require_no_active_blocker(root: Path, selector: str | None) -> None:
    directory = root / ".project-forge"
    refuse_symlink_components(root, directory)
    if not directory.is_dir():
        return
    blockers = {}
    for path in sorted(directory.iterdir()):
        match = re.fullmatch(r"blocker-([a-z0-9]+(?:-[a-z0-9]+)*)\.md", path.name.casefold())
        if match:
            blockers[match[1]] = path.name
    if not blockers:
        return
    if selector is not None:
        slugs = {spec_slug(selector)}
    else:
        branch = git(root, "branch", "--show-current")
        legacy = work_item_from_branch(branch)
        slugs = {legacy} if legacy else set()
        if branch.startswith("work/") and WORK_ITEM_RE.fullmatch(branch[5:]):
            slugs.add(spec_slug(branch[5:]))
    matches = {slug: name for slug, name in blockers.items() if slug in slugs}
    if matches:
        raise ActiveBlockerError(matches)
    for slug in sorted(slugs):
        if not (re.fullmatch(r"[1-9][0-9]*", slug) or WORK_ITEM_RE.fullmatch(slug)):
            continue
        identifier, number = normalize_work_item(slug)
        issues = matching_issues(root, identifier, number)
        if issues:
            repo = origin_repository(root)
            for issue in issues:
                claims = verified_issue_spec_claims(issue, repo)
                issue_number = issue.get("number")
                if claims is not None and type(issue_number) is int and issue_number > 0:
                    named, linked = claims
                    for alias in (str(issue_number), named, linked):
                        if alias in blockers:
                            matches[alias] = blockers[alias]
    if matches:
        raise ActiveBlockerError(matches)


def refuse_local_handoff_paths(paths) -> None:
    if any(re.fullmatch(r"\.project-forge/blocker[^/]*\.md", path, re.I) for path in paths):
        fail("Blocker artifacts cannot be included in delivery")
    if any(re.fullmatch(r"\.project-forge/review-[^/]+\.md", path, re.I) for path in paths):
        fail("Review artifacts cannot be included in delivery")


MAX_SPEC_LINES = 120


def spec_status(root: Path, relative: str | None,
                max_lines: int = MAX_SPEC_LINES) -> dict:
    if relative is None:
        return {"exists": False, "path": None, "lineCount": 0,
                "maxLines": max_lines, "withinLimit": False, "sha256": None}
    root = root.resolve()
    relative = safe_relative(relative)
    path = root / relative
    refuse_symlink_components(root, path)
    if not path.exists():
        return {"exists": False, "path": relative, "lineCount": 0,
                "maxLines": max_lines, "withinLimit": False, "sha256": None}
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        fail("Spec must be a regular repository file")
    content = path.read_bytes()
    text = content.decode("utf-8")
    count = len(text.splitlines())
    return {"exists": True, "path": relative, "lineCount": count,
            "maxLines": max_lines, "withinLimit": count <= max_lines,
            "sha256": sha256(content)}


def verify_spec_selection(root: Path, selector: str | None,
                          selected_spec: str | None, active_specs: list[str],
                          spec_sha256: str | None,
                          max_lines: int = MAX_SPEC_LINES) -> None:
    current_spec, current_active = select_spec(root, selector)
    if current_spec != selected_spec or current_active != active_specs:
        fail("Spec selection changed during validation")
    if selected_spec is None:
        return
    metadata = spec_status(root, selected_spec, max_lines)
    if not metadata["withinLimit"] or metadata["sha256"] != spec_sha256:
        fail("Selected spec changed during validation")


def parse_permanent_docs_impact(spec_text: str,
                                candidate_docs: list[str]) -> list[str] | None:
    declarations = [
        line for line in spec_text.splitlines()
        if re.match(r"^\s*Permanent Docs Impact\b", line, re.I)
    ]

    def invalid() -> NoReturn:
        raise DocImpactError(
            "DOC_IMPACT_UNVERIFIED",
            "Bound spec must include exactly one valid Permanent Docs Impact line.",
            paths=[],
            candidateDocs=candidate_docs,
        )

    if len(declarations) != 1:
        invalid()
    match = re.fullmatch(
        r"\s*Permanent Docs Impact:\s*(.*?)\s*", declarations[0],
    )
    if match is None:
        invalid()
    value = match.group(1)
    none_match = re.fullmatch(r"none\s*\(\s*([^()]*)\s*\)", value)
    if none_match is not None and none_match.group(1).strip():
        return None

    paths = [item.strip() for item in value.split(",")]
    if not paths or any(not item for item in paths) or len(paths) != len(set(paths)):
        invalid()
    for path in paths:
        if (path != "README.md" and not path.startswith("docs/")
                or any(char in path for char in "*?[]")):
            invalid()
        try:
            if safe_relative(path) != path:
                invalid()
        except ValueError:
            invalid()
    return paths


def is_high_signal_contract_path(path: str) -> bool:
    name = Path(path).name.casefold()
    parts = {part.casefold() for part in Path(path).parts}
    return bool(
        "schema" in name and name.endswith(".cs")
        or name.endswith(".sql")
        or ("dbcontext" in name or "store" in name) and name.endswith(".cs")
        or parts.intersection({"migration", "migrations"})
        or name.startswith("dockerfile")
        or re.fullmatch(r"(?:docker-)?compose.*\.ya?ml", name)
        or name in {"deployment_topology.json", "household_auth_setup.json"}
        or path.casefold() == "config/npm-assembly.json"
        or re.fullmatch(
            r"packages/[^/]+/distributions/[^/]+\.json", path, re.I,
        )
    )


def is_permanent_contract_doc(path: str) -> bool:
    return path == "README.md" or any(
        path.startswith(f"docs/{section}/")
        for section in ("product", "architecture", "operations", "adrs", "development")
    )


def is_changed_permanent_contract_doc(
    root: Path, base_sha: str, path: str, candidate_digest: str | None,
) -> bool:
    if not is_permanent_contract_doc(path) or candidate_digest is None:
        return False

    content = (root / path).read_bytes()
    if sha256(content) != candidate_digest:
        return False

    entries = subprocess_bytes(
        root, "ls-tree", "-z", "--full-tree", base_sha, "--", f":(literal){path}",
    ).split(b"\0")
    entries = [entry for entry in entries if entry]
    if not entries:
        return True
    if len(entries) != 1:
        fail("Unable to inspect base permanent documentation")
    metadata, separator, _ = entries[0].partition(b"\t")
    fields = metadata.split()
    if not separator or len(fields) != 3 or fields[1] != b"blob":
        fail("Unable to inspect base permanent documentation")
    candidate_oid = subprocess_bytes(
        root, "hash-object", f"--path={path}", "--stdin", input_bytes=content,
    )
    return candidate_oid.strip() != fields[2]


def final_candidate_paths(root: Path, base_sha: str,
                          allow_paths: list[str]) -> list[str]:
    modified = set(nul_paths(git(
        root, "diff", "--no-renames", "--name-only", "-z", base_sha, "--",
    )))
    untracked = set(nul_paths(git(
        root, "ls-files", "--others", "--exclude-standard", "-z",
    )))
    return sorted(modified | (untracked & set(allow_paths)))


def validate_permanent_docs_impact(
    root: Path, *, base_sha: str, selector: str | None, selected_spec: str | None,
    active_specs: list[str], spec_sha256: str | None,
    allow_paths: list[str],
    candidate_digests: dict[str, str | None] | None = None,
    doc_impact: str | None = None, source: bool = False,
    max_lines: int = MAX_SPEC_LINES,
) -> None:
    if candidate_digests is None:
        candidate_digests = working_tree_digests(root, allow_paths)
    candidate_docs = (
        ["README.md", "docs/adrs/0002-native-npm-source-authority.md"]
        if source else
        ["docs/product/PRODUCT_BRIEF.md", "docs/architecture/DATA.md"]
    )
    declared_paths = None
    if selected_spec is not None:
        verify_spec_selection(
            root, selector, selected_spec, active_specs, spec_sha256, max_lines,
        )
        try:
            content = (root / safe_relative(selected_spec)).read_bytes()
            spec_text = content.decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise DocImpactError(
                "DOC_IMPACT_UNVERIFIED",
                "Bound spec could not be read for Permanent Docs Impact validation.",
                paths=[],
                candidateDocs=candidate_docs,
            ) from exc
        if (spec_sha256 is None or sha256(content) != spec_sha256
                or len(spec_text.splitlines()) > max_lines):
            raise DocImpactError(
                "DOC_IMPACT_UNVERIFIED",
                "Bound spec failed its digest or line-limit check for Permanent Docs Impact.",
                paths=[],
                candidateDocs=candidate_docs,
            )
        declared_paths = parse_permanent_docs_impact(spec_text, candidate_docs)
        if declared_paths is not None:
            missing = sorted(set(declared_paths) - set(allow_paths))
            if missing:
                raise DocImpactError(
                    "DOC_IMPACT_MISSING_FROM_SCOPE",
                    "Add every declared Permanent Docs Impact path to --allow-path.",
                    paths=missing,
                    candidateDocs=candidate_docs,
                )
    elif doc_impact not in (None, "none"):
        raise DocImpactError(
            "DOC_IMPACT_UNVERIFIED",
            "For specless delivery, --doc-impact only accepts none.",
            paths=[],
            candidateDocs=candidate_docs,
        )

    changed_paths = final_candidate_paths(root, base_sha, allow_paths)
    changed_contracts = sorted(
        path for path in set(changed_paths) if is_high_signal_contract_path(path)
    )
    if not changed_contracts:
        return
    if any(
        is_changed_permanent_contract_doc(
            root, base_sha, path, candidate_digests.get(path),
        )
        for path in set(allow_paths).intersection(changed_paths)
    ):
        return
    if selected_spec is not None and declared_paths is None:
        return
    if selected_spec is None and doc_impact == "none":
        return
    raise DocImpactError(
        "DOC_IMPACT_UNVERIFIED",
        "High-signal contract changes need a changed permanent doc or an explicit none acknowledgment.",
        paths=changed_contracts,
        candidateDocs=candidate_docs,
    )


def require_untracked_spec(root: Path, selected_spec: str | None,
                           allow_paths: list[str] | tuple[str, ...] = ()) -> None:
    if selected_spec is None:
        return
    if selected_spec in allow_paths:
        fail("Receipt-bound specs cannot be included in the commit allow-list")
    indexed = run(
        ["git", "ls-files", "--error-unmatch", "--", selected_spec],
        root, check=False,
    )
    if indexed.returncode == 0:
        fail("Receipt-bound specs must remain untracked")
    if indexed.returncode != 1:
        fail("Unable to verify selected spec tracking state")


def work_item_from_branch(branch: str) -> str | None:
    if not branch.startswith("work/"):
        return None
    suffix = branch[5:]
    match = re.fullmatch(
        r"(?:issue-)?([1-9][0-9]*)(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?",
        suffix, re.I,
    )
    if match:
        return match.group(1).lower()
    match = re.fullmatch(
        r"((?:FB|EN)-\d+)(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?",
        suffix, re.I,
    )
    if match:
        return match.group(1).lower()
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", suffix, re.I):
        return suffix.lower()
    return None


def receipt_directory(root: Path) -> Path:
    common = Path(git(root, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = root / common
    common = common.resolve()
    if not common.is_dir():
        fail("Git metadata directory is unavailable")
    return common / "project-forge" / "receipts"


REVIEW_RECORD_LIMIT = 64 * 1024
REVIEW_CATEGORIES = {"security", "data-loss", "issue-ac", "other"}
REVIEW_SEVERITIES = {"BLOCKING", "NON-BLOCKING", "OBSERVATION", "EVIDENCE GAP"}


def review_findings(value: object) -> dict[str, dict]:
    if not isinstance(value, list):
        fail("Review findings must be an array")
    findings = {}
    for item in value:
        if (not isinstance(item, dict)
                or set(item) != {"id", "severity", "category", "path", "evidence", "remedy"}
                or not all(isinstance(field, str) and field.strip() for field in item.values())
                or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", item["id"])
                or item["id"] in findings
                or item["severity"] not in REVIEW_SEVERITIES
                or item["category"] not in REVIEW_CATEGORIES):
            fail("Invalid or duplicate review finding")
        findings[item["id"]] = item
    return findings


def review_verdict(issue_aligned: bool | None, findings) -> str:
    if issue_aligned is False or any(item["severity"] == "BLOCKING" for item in findings):
        return "CHANGES REQUIRED"
    if issue_aligned is None or any(item["severity"] == "EVIDENCE GAP" for item in findings):
        return "INSUFFICIENT EVIDENCE"
    return "READY"


REVIEW_RETRACTION_ID = re.compile(r"retraction-[a-f0-9]{64}")
REVIEW_OVERRIDE_ID = re.compile(r"override-[a-f0-9]{64}")
DEFAULT_ACCEPT_RISK_REASON = "Owner accepted residual risk; remaining items deferred to backlog"
ACCEPT_RISK_HANDSHAKE_SCHEMA = "project-forge-vscode-accept-risk-v1"


def persist_review_retraction(root: Path, slug: str, audit: dict) -> None:
    project_metadata = receipt_directory(root).parent
    directory = project_metadata / "review-retractions" / slug
    path = directory / (audit["id"] + ".json")
    refuse_symlink_components(project_metadata.parent, path)
    data = json.loads(audit["evidence"])
    data["reason"] = audit["remedy"]
    text = json.dumps(data, indent=2) + "\n"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".retraction-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        refuse_symlink_components(project_metadata.parent, path)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def persist_review_override(root: Path, slug: str, audit_id: str, payload: dict) -> None:
    project_metadata = receipt_directory(root).parent
    directory = project_metadata / "review-overrides" / slug
    path = directory / (audit_id + ".json")
    refuse_symlink_components(project_metadata.parent, path)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".override-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        refuse_symlink_components(project_metadata.parent, path)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def review_record(root: Path, selector: str, submission: dict | None = None) -> dict:
    slug = spec_slug(selector)
    relative = f".project-forge/review-{slug}.md"
    path = root / relative
    prefix = f"# Review: {slug}\n\n```json\n"
    suffix = "\n```\n"
    refuse_symlink_components(root, path)

    def read_record() -> str | None:
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > REVIEW_RECORD_LIMIT:
            fail("Review record must be a small regular file")
        return path.read_text(encoding="utf-8")

    original = read_record()
    ignored = run(["git", "check-ignore", "-q", "--", relative], root, check=False)
    if ignored.returncode not in {0, 1}:
        fail("Cannot verify the review record's Git ignore status")
    if ignored.returncode == 1 and (original is not None or submission is not None):
        fail("Review record must be ignored and untracked. Add /.project-forge/review-*.md "
             "to the local exclude file shown by git rev-parse --git-path info/exclude.")
    previous = {"pass": 0}
    if original is not None:
        if not original.startswith(prefix) or not original.endswith(suffix):
            fail("Invalid review record Markdown")
        previous = json.loads(original[len(prefix):-len(suffix)])
        has_branch = "branch" in previous if isinstance(previous, dict) else False
        has_base = "base" in previous if isinstance(previous, dict) else False
        owner_head = previous.get("ownerAcceptedHead") if isinstance(previous, dict) else None
        if (not isinstance(previous, dict)
                or set(previous) - {"branch", "base", "ownerAcceptedHead"} != {"pass", "head", "verdict", "issueAligned", "findings"}
                or has_branch != has_base
                or (owner_head is not None and (not isinstance(owner_head, str) or owner_head != previous.get("head")))
                or (has_branch and (
                    not isinstance(previous["branch"], str)
                    or not previous["branch"].startswith("work/")
                    or "\n" in previous["branch"] or "\r" in previous["branch"]
                    or not isinstance(previous["base"], str)
                    or not SHA_RE.fullmatch(previous["base"])
                ))
                or type(previous["pass"]) is not int or previous["pass"] < 1
                or not isinstance(previous["head"], str) or not SHA_RE.fullmatch(previous["head"])
                or (previous["issueAligned"] is not None and type(previous["issueAligned"]) is not bool)
                or previous["verdict"] != review_verdict(
                    previous["issueAligned"], review_findings(previous["findings"]).values()
                )):
            fail("Invalid review record metadata")
    if submission is None:
        return {"path": relative, "ignored": ignored.returncode == 0, **previous}

    def allowed_review_heads() -> set[str]:
        heads = {git(root, "rev-parse", "HEAD")}
        branch_tip = local_branch_sha(root, f"work/{slug}")
        if branch_tip:
            heads.add(branch_tip)
        stored = load_receipt(root, slug)
        if stored is not None:
            stored_tip = local_branch_sha(root, stored["branch"])
            if stored_tip and stored_tip == stored["head"]:
                heads.add(stored_tip)
        return heads

    def ticket_tip() -> str | None:
        receipt = load_receipt(root, slug)
        branch = receipt["branch"] if receipt is not None else f"work/{slug}"
        return local_branch_sha(root, branch)

    if (not isinstance(submission, dict)
            or set(submission) - {"retract"} != {"head", "issueAligned", "findings", "resolved"}
            or (submission["issueAligned"] is not None and type(submission["issueAligned"]) is not bool)
            or not isinstance(submission["head"], str) or not SHA_RE.fullmatch(submission["head"])
            or submission["head"] not in allowed_review_heads()):
        fail("Review submission must describe the exact current HEAD or matching ticket branch tip")
    findings = review_findings(submission["findings"])
    if any(REVIEW_RETRACTION_ID.fullmatch(key) or REVIEW_OVERRIDE_ID.fullmatch(key) for key in findings):
        fail("Review retraction and override audit IDs are reserved")
    previous_findings = previous.get("findings", [])
    retained = {
        item["id"]: item for item in previous_findings
        if item["severity"] == "OBSERVATION"
        and (REVIEW_RETRACTION_ID.fullmatch(item["id"]) or REVIEW_OVERRIDE_ID.fullmatch(item["id"]))
    }
    unresolved = {item["id"]: item for item in previous_findings
                  if item["severity"] in {"BLOCKING", "EVIDENCE GAP"}}
    resolved = submission["resolved"]
    if (not isinstance(resolved, list)
            or any(not isinstance(key, str) or key not in unresolved or key in findings
                   for key in resolved)
            or len(resolved) != len(set(resolved))):
        fail("Resolved findings must identify distinct prior blockers or evidence gaps")
    if (submission["head"] == previous.get("head")
            and any(unresolved[key]["severity"] == "BLOCKING" for key in resolved)):
        fail("Resolution of prior blockers requires a new reviewed HEAD")
    retracting = "retract" in submission
    audit = None
    if retracting:
        correction = submission["retract"]
        if (not isinstance(correction, dict) or set(correction) != {"id", "reason"}
                or not isinstance(correction["id"], str)
                or not isinstance(correction["reason"], str) or not correction["reason"].strip()):
            fail("Review retraction requires a finding ID and a nonblank reason")
        if submission["head"] != previous.get("head"):
            fail("Review retraction requires the same recorded HEAD")
        if submission["head"] != ticket_tip():
            fail("Review retraction requires the current ticket branch tip")
        key = correction["id"]
        if (key not in unresolved or unresolved[key]["severity"] != "BLOCKING"
                or key in resolved or key in findings):
            fail("Review retraction must name one prior blocker not otherwise submitted")
        original_finding = unresolved.pop(key)
        evidence = json.dumps(
            {"head": submission["head"], "originalFinding": original_finding},
            sort_keys=True,
        )
        reason = correction["reason"].strip()
        audit_id = "retraction-" + sha256((evidence + "\n" + reason).encode("utf-8"))
        retained.update({item["id"]: item for item in previous_findings if item["id"] != key})
        audit = {
            "id": audit_id, "severity": "OBSERVATION", "category": original_finding["category"],
            "path": original_finding["path"], "evidence": evidence, "remedy": reason,
        }
        retained[audit_id] = audit
    for key in resolved:
        del unresolved[key]
        retained.pop(key, None)
    if previous["pass"]:
        for key, item in findings.items():
            if (key not in unresolved and item["category"] == "other"
                    and item["severity"] in {"BLOCKING", "NON-BLOCKING"}):
                findings[key] = {**item, "severity": "OBSERVATION"}
        findings.update(unresolved)
    findings.update(retained)
    issue_aligned = submission["issueAligned"]
    prov_branch: str | None = None
    prov_base: str | None = None
    stored_for_prov = load_receipt(root, slug)
    if stored_for_prov is not None:
        cand_branch = stored_for_prov.get("branch")
        cand_base = stored_for_prov.get("base")
        if (isinstance(cand_branch, str) and cand_branch.startswith("work/")
                and "\n" not in cand_branch and "\r" not in cand_branch
                and isinstance(cand_base, str) and SHA_RE.fullmatch(cand_base)
                and run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                         cand_base, submission["head"]], root, check=False).returncode == 0):
            prov_branch, prov_base = cand_branch, cand_base
    elif ("branch" in previous and "base" in previous
          and run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                   previous["base"], submission["head"]], root, check=False).returncode == 0):
        prov_branch, prov_base = previous["branch"], previous["base"]
    else:
        current_branch = git(root, "branch", "--show-current")
        if current_branch.startswith("work/") and "\n" not in current_branch and "\r" not in current_branch:
            main_sha = local_branch_sha(root, "main")
            if (main_sha and SHA_RE.fullmatch(main_sha)
                    and run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                             main_sha, submission["head"]], root, check=False).returncode == 0):
                prov_branch, prov_base = current_branch, main_sha
    record = {
        "pass": previous["pass"] + 1, "head": submission["head"],
        "verdict": review_verdict(issue_aligned, findings.values()),
        "issueAligned": issue_aligned, "findings": list(findings.values()),
    }
    if prov_branch is not None and prov_base is not None:
        record["branch"] = prov_branch
        record["base"] = prov_base
    text = prefix + json.dumps(record, indent=2) + suffix
    if len(text.encode("utf-8")) > REVIEW_RECORD_LIMIT:
        fail("Review record is too large")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".review-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        refuse_symlink_components(root, path)
        if (read_record() != original or record["head"] not in allowed_review_heads()
                or retracting and record["head"] != ticket_tip()):
            fail("Review record or HEAD moved; reload status before recording")
        if audit is not None:
            persist_review_retraction(root, slug, audit)
            if read_record() != original or record["head"] != ticket_tip():
                fail("Review record or ticket HEAD moved; reload status before recording")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {"path": relative, "ignored": True, **record}


def add_review_record_parser(commands, *, source: bool = False) -> None:
    parser = commands.add_parser("review-record")
    if source:
        parser.add_argument("--issue", type=int, required=True)
    else:
        parser.add_argument("id")
        parser.add_argument("--root", type=Path, default=Path.cwd())
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true")
    mode.add_argument("--record", action="store_true", help="read a JSON submission from stdin")


def run_review_record(root: Path, selector: str, *, record: bool) -> dict:
    submission = None
    if record:
        raw = sys.stdin.buffer.read(REVIEW_RECORD_LIMIT + 1)
        if len(raw) > REVIEW_RECORD_LIMIT:
            fail("Review submission is too large")
        submission = json.loads(raw)
        if not isinstance(submission, dict):
            fail("Review submission must be a JSON object")
    return review_record(root, selector, submission)


def accept_review_risk(
    root: Path, selector: str, *, expected_head: str,
    confirmation: str, reason: str = "", via: str = "tty",
) -> dict:
    if confirmation != "ACCEPT RISK":
        fail("Exact case-sensitive 'ACCEPT RISK' confirmation is required")
    if via not in {"tty", "vscode-cockpit"}:
        fail("Unsupported risk-acceptance channel")
    slug = spec_slug(selector)
    receipt = load_receipt(root, slug)
    if receipt is None:
        fail(f"No active local delivery receipt for work item {slug}")
    if receipt.get("risk") != "elevated":
        fail(f"Work item {slug} is {receipt.get('risk')}; accept-risk applies only to ELEVATED deliveries")
    head = str(receipt["head"])
    if not SHA_RE.fullmatch(expected_head) or expected_head != head:
        fail("Expected HEAD does not match the active delivery receipt; refresh status")
    if local_branch_sha(root, receipt["branch"]) != head:
        fail(f"Branch {receipt['branch']} moved from receipt HEAD; re-run ship before accepting risk")
    relative = f".project-forge/review-{slug}.md"
    path = root / relative
    prefix = f"# Review: {slug}\n\n```json\n"
    suffix = "\n```\n"
    refuse_symlink_components(root, path)
    ignored = run(["git", "check-ignore", "-q", "--", relative], root, check=False)
    if ignored.returncode != 0:
        fail("Review record must be ignored and untracked before recording Owner risk acceptance")
    original = path.read_text(encoding="utf-8") if path.exists() else None
    previous = review_record(root, slug) if original is not None else {"pass": 0, "findings": []}
    clean_reason = sanitize_failure_text(reason, max_lines=1, max_chars=240).strip() or DEFAULT_ACCEPT_RISK_REASON
    overridden: list[dict] = []
    updated_findings: list[dict] = []
    for item in previous.get("findings", []):
        if item["severity"] in {"BLOCKING", "EVIDENCE GAP"}:
            overridden.append({**item, "reviewedHead": previous.get("head")})
            ev = json.dumps(
                {"head": head, "reviewedHead": previous.get("head"), "originalFinding": item, "via": via},
                sort_keys=True,
            )
            obs_id = "override-" + sha256((ev + "\n" + clean_reason).encode("utf-8"))
            updated_findings.append({
                "id": obs_id,
                "severity": "OBSERVATION",
                "category": item["category"],
                "path": item["path"],
                "evidence": ev,
                "remedy": clean_reason,
            })
        elif item["severity"] in {"OBSERVATION", "NON-BLOCKING"}:
            updated_findings.append(item)
    if not overridden:
        ev = json.dumps(
            {"head": head, "priorPass": previous.get("pass", 0), "via": via},
            sort_keys=True,
        )
        obs_id = "override-" + sha256((ev + "\n" + clean_reason).encode("utf-8"))
        if not any(f["id"] == obs_id for f in updated_findings):
            updated_findings.append({
                "id": obs_id,
                "severity": "OBSERVATION",
                "category": "other",
                "path": receipt.get("spec", {}).get("path") if isinstance(receipt.get("spec"), dict) else relative,
                "evidence": ev,
                "remedy": clean_reason,
            })
    audit_payload = {
        "schemaVersion": 1,
        "workItem": slug,
        "branch": receipt["branch"],
        "base": receipt["base"],
        "head": head,
        "via": via,
        "reason": clean_reason,
        "priorPass": previous.get("pass", 0),
        "overriddenFindings": overridden,
        "recordedAt": datetime.now(timezone.utc).isoformat(),
    }
    audit_id = "override-" + sha256(json.dumps(audit_payload, sort_keys=True).encode("utf-8"))
    record = {
        "pass": int(previous.get("pass", 0)) + 1,
        "head": head,
        "branch": receipt["branch"],
        "base": receipt["base"],
        "ownerAcceptedHead": head,
        "verdict": "READY",
        "issueAligned": True,
        "findings": updated_findings,
    }
    text = prefix + json.dumps(record, indent=2) + suffix
    if len(text.encode("utf-8")) > REVIEW_RECORD_LIMIT:
        fail("Review record is too large")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".review-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        refuse_symlink_components(root, path)
        current_raw = path.read_text(encoding="utf-8") if path.exists() else None
        if current_raw != original or local_branch_sha(root, receipt["branch"]) != head:
            fail("Review record or branch HEAD moved; reload status before accepting risk")
        persist_review_override(root, slug, audit_id, audit_payload)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {"path": relative, "ignored": True, "auditId": audit_id, **record}


def _open_controlling_tty():
    if not sys.stdin.isatty():
        fail("Interactive terminal required; AI sessions cannot invoke accept-risk")
    if os.name == "posix":
        try:
            tty_stream = open("/dev/tty", "r+", encoding="utf-8")
        except OSError as exc:
            raise ValueError("Interactive terminal required; AI sessions cannot invoke accept-risk") from exc
        if not os.isatty(tty_stream.fileno()):
            tty_stream.close()
            fail("Interactive terminal required; AI sessions cannot invoke accept-risk")
        return tty_stream, True
    if not sys.stderr.isatty():
        fail("Interactive terminal required; AI sessions cannot invoke accept-risk")
    return None, False


def run_interactive_accept_risk(root: Path, selector: str) -> dict:
    tty_stream, owns_tty = _open_controlling_tty()
    try:
        slug = spec_slug(selector)
        receipt = load_receipt(root, slug)
        if receipt is None:
            fail(f"No active local delivery receipt for work item {slug}")
        if receipt.get("risk") != "elevated":
            fail(f"Work item {slug} is {receipt.get('risk')}; accept-risk applies only to ELEVATED deliveries")
        head = str(receipt["head"])
        relative = f".project-forge/review-{slug}.md"
        rec = review_record(root, slug) if (root / relative).exists() else {"pass": 0, "findings": []}
        rec_head = rec.get("head")
        blockers = [
            f"{item['id']}@{str(rec_head)[:12]}" if rec_head and rec_head != head else item["id"]
            for item in rec.get("findings", [])
            if item["severity"] in {"BLOCKING", "EVIDENCE GAP"}
        ]
        summary = (
            f"Work item: {slug} ({receipt['branch']})\n"
            f"Exact HEAD: {head}\n"
            f"Review pass: {rec.get('pass', 0)} | Unresolved blockers: {', '.join(blockers) if blockers else 'none (unreviewed ELEVATED HEAD)'}\n"
        )
        prompt_confirm = f"Type ACCEPT RISK to override review blockers at {head[:12]}: "
        prompt_reason = f"Optional reason [{DEFAULT_ACCEPT_RISK_REASON}]: "
        if tty_stream is not None:
            tty_stream.write(summary)
            tty_stream.write(prompt_confirm)
            tty_stream.flush()
            typed = tty_stream.readline()
            if not typed:
                fail("Owner risk acceptance cancelled")
            if typed.rstrip("\r\n") != "ACCEPT RISK":
                fail("Owner risk acceptance cancelled: exact case-sensitive 'ACCEPT RISK' required")
            tty_stream.write(prompt_reason)
            tty_stream.flush()
            note = tty_stream.readline().rstrip("\r\n")
        else:
            print(summary, end="", file=sys.stderr, flush=True)
            typed = input(prompt_confirm)
            if typed != "ACCEPT RISK":
                fail("Owner risk acceptance cancelled: exact case-sensitive 'ACCEPT RISK' required")
            note = input(prompt_reason)
        return accept_review_risk(
            root, slug, expected_head=head, confirmation="ACCEPT RISK",
            reason=note, via="tty",
        )
    finally:
        if owns_tty and tty_stream is not None:
            tty_stream.close()


def _consume_accept_risk_handshake(
    handshake_path: Path, *, expected_subject: str, expected_head: str,
) -> tuple[str, str]:
    if handshake_path.is_symlink() or not handshake_path.is_file():
        fail("Valid one-time UI confirmation handshake file is required")
    temp_root = Path(tempfile.gettempdir()).resolve()
    resolved = handshake_path.resolve()
    if not resolved.is_relative_to(temp_root):
        fail("Handshake file must reside in the system temporary directory")
    if os.name == "posix":
        mode = stat.S_IMODE(resolved.lstat().st_mode)
        if mode & 0o077:
            resolved.unlink(missing_ok=True)
            fail("Handshake file permissions must be owner-only (0600)")
    try:
        raw = resolved.read_bytes()
    finally:
        resolved.unlink(missing_ok=True)
    if len(raw) > 4096:
        fail("Handshake payload is too large")
    payload = json.loads(raw.decode("utf-8"))
    if (not isinstance(payload, dict)
            or payload.get("schema") != ACCEPT_RISK_HANDSHAKE_SCHEMA
            or payload.get("subject") != expected_subject
            or payload.get("head") != expected_head
            or payload.get("confirmation") != "ACCEPT RISK"
            or not isinstance(payload.get("reason", ""), str)):
        fail("Invalid or stale UI risk-acceptance handshake")
    return "ACCEPT RISK", payload.get("reason", "")


def receipt_path(root: Path, slug: str) -> Path:
    if not (re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
            or PACKAGE_SUBJECT_RE.fullmatch(slug)):
        fail("Unsafe work-item receipt key")
    directory = receipt_directory(root)
    if directory.parent.is_symlink() or directory.is_symlink():
        fail("Work-item receipt directory symlink refused")
    return directory / (slug + ".json")


def load_receipt(root: Path, slug: str) -> dict | None:
    path = receipt_path(root, slug)
    if path.is_symlink():
        fail("Work-item receipt must be a regular file")
    if not path.exists():
        return None
    if not path.is_file():
        fail("Work-item receipt must be a regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Work-item receipt is invalid") from exc
    if (not isinstance(value, dict) or value.get("schemaVersion") != 1
            or value.get("subject") != slug
            or not isinstance(value.get("repo"), str)
            or not isinstance(value.get("branch"), str)
            or not SHA_RE.fullmatch(str(value.get("base", "")))
            or not SHA_RE.fullmatch(str(value.get("head", "")))
            or value.get("risk") not in {"light", "standard", "elevated"}
            or not isinstance(value.get("scope"), list)
            or any(not isinstance(item, str) for item in value["scope"])):
        fail("Work-item receipt schema is invalid")
    if value.get("kind") == "package-update" or PACKAGE_SUBJECT_RE.fullmatch(slug):
        if (value.get("kind") != "package-update"
                or not PACKAGE_SUBJECT_RE.fullmatch(slug)
                or value["branch"] != "work/project-forge-update-" + slug.removeprefix("pf-update-")
                or value["risk"] != "standard" or value.get("spec") is not None
                or not valid_sha512_integrity(value.get("integrity"))):
            fail("Package-update receipt binding is invalid")
    spec = value.get("spec")
    if spec is not None and (
        not isinstance(spec, dict) or not isinstance(spec.get("path"), str)
        or not re.fullmatch(r"\.project-forge/spec[^/]*\.md", spec["path"], re.I)
        or not re.fullmatch(r"[0-9a-f]{64}", str(spec.get("sha256", "")))
    ):
        fail("Work-item receipt spec reference is invalid")
    approved_content = value.get("approvedPrContentSha256")
    if approved_content is not None and not re.fullmatch(
        r"[0-9a-f]{64}", str(approved_content),
    ):
        fail("Work-item receipt approved PR content digest is invalid")
    return value


def write_receipt(root: Path, selector: str | None, branch: str,
                  base: str, head: str, scope: list[str], risk: str,
                  *, max_spec_lines: int = MAX_SPEC_LINES,
                  validated_spec: tuple[str | None, str | None] | None = None,
                  kind: str | None = None, package_integrity: str | None = None) -> dict:
    slug = delivery_slug(selector) if selector is not None else work_item_from_branch(branch)
    if slug is None and branch.startswith("work/") and branch != "work/":
        slug = "local-" + sha256(branch.encode("utf-8"))[:16]
    if slug is None:
        fail("A work-item ID is required to record delivery state")
    spec_data = None
    if validated_spec is None:
        selected, _ = select_spec(root, selector)
        if selected is not None:
            metadata = spec_status(root, selected, max_spec_lines)
            if not metadata["withinLimit"]:
                fail(f"Spec {selected} exceeds {max_spec_lines} lines")
            spec_data = {"path": selected, "sha256": metadata["sha256"]}
    else:
        selected, spec_sha256 = validated_spec
        if selected is not None:
            if not isinstance(spec_sha256, str) or not re.fullmatch(
                r"[0-9a-f]{64}", spec_sha256,
            ):
                fail("Validated spec reference is invalid")
            spec_data = {"path": selected, "sha256": spec_sha256}
        elif spec_sha256 is not None:
            fail("Validated spec reference is invalid")
    repo = origin_repository(root) or "local"
    prior = load_receipt(root, slug)
    same_branch_prior = prior if (prior and prior.get("branch") == branch) else None
    if same_branch_prior and same_branch_prior.get("kind") == "package-update":
        if kind not in {None, "package-update"}:
            fail("Package-update receipt kind cannot be changed")
        kind = "package-update"
        prior_integrity = same_branch_prior["integrity"]
        if package_integrity is not None and package_integrity != prior_integrity:
            fail("Package-update receipt integrity cannot be changed")
        package_integrity = prior_integrity
    if kind is not None and kind != "package-update":
        fail("Unsupported delivery receipt kind")
    if kind == "package-update" or PACKAGE_SUBJECT_RE.fullmatch(slug):
        if (kind != "package-update" or not PACKAGE_SUBJECT_RE.fullmatch(slug)
                or branch != "work/project-forge-update-" + slug.removeprefix("pf-update-")
                or risk != "standard" or spec_data is not None
                or not valid_sha512_integrity(package_integrity)):
            fail("Package-update receipt binding is invalid")
    value = {
        "schemaVersion": 1, "repo": repo, "subject": slug, "branch": branch,
        "base": base, "head": head, "scope": sorted(set(scope)),
        "risk": risk, "spec": spec_data,
    }
    if kind is not None:
        value["kind"] = kind
        value["integrity"] = package_integrity
    if same_branch_prior:
        for counter_key in ("ciReruns", "aiFixRuns"):
            count_val = same_branch_prior.get(counter_key)
            if type(count_val) is int and count_val > 0:
                value[counter_key] = count_val
    path = receipt_path(root, slug)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        fail("Work-item receipt must be a regular file")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        fail("Work-item receipt directory symlink refused")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".receipt-",
            suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError as exc:
        raise ValueError("Unable to persist local delivery receipt") from exc
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return value


def bind_approved_pr_content(root: Path, receipt: dict, digest: str) -> dict:
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        fail("Approved pull-request content digest is invalid")
    slug = receipt["subject"]
    path = receipt_path(root, slug)
    stored = load_receipt(root, slug)
    if stored is None or any(
        stored.get(key) != receipt.get(key)
        for key in ("repo", "subject", "branch", "base", "head")
    ):
        fail("Local delivery receipt changed before approved PR content could be persisted")
    if path.is_symlink() or not path.is_file():
        fail("Work-item receipt must be a regular file")
    updated = dict(stored)
    updated["approvedPrContentSha256"] = digest
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".receipt-",
            suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(updated, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError as exc:
        raise ValueError("Unable to persist approved PR content in the local receipt") from exc
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return updated


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
ACTION_RUN_URL_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/([1-9]\d*)(?:/|\Z)",
)
WORKER_DENY_TOOLS = (
    "shell(git push)", "shell(gh pr)", "shell(gh workflow)", "shell(npm publish)",
)
REVIEW_DENY_TOOLS = ("write", *WORKER_DENY_TOOLS)
REVIEW_PROMPT_FLAGS = ("--allow-all-tools", "--allow-all-paths")
DIAGNOSE_RELEASE_DENY_TOOLS = (*REVIEW_DENY_TOOLS, "read", "shell", "url", "memory")
DIAGNOSE_RELEASE_FLAGS = (
    "--no-custom-instructions",
    "--disallow-temp-dir",
    "--no-ask-user",
    "--no-color",
    "-s",
)
ALLOWED_DIAGNOSIS_COCKPIT_STATES = frozenset({
    "BLOCKED", "NEEDS_SYNC", "READY_TO_START", "RESUME_PREPARE",
    "READY_TO_PUBLISH", "READY_TO_VERIFY", "RESUME_POST_PUBLISH",
    "READY_FOR_CONTROL_PLANE", "RESUME_CONTROL_PLANE",
    "READY_TO_MERGE_CONTROL_PLANE", "RESUME_ALIGNMENT",
    "HOTFIX_IN_PROGRESS", "AWAITING_SCOPE_REAUTHORIZATION",
    "COMPLETED", "NO_RELEASE", "UNKNOWN",
})
ALLOWED_DIAGNOSIS_STATES = frozenset({
    "BLOCKED", "WORKING", "WAITING", "HUMAN_ACTION", "COMPLETED", "NO_RELEASE", "UNKNOWN",
})
ALLOWED_DIAGNOSIS_STAGES = frozenset({
    "SYNC_WORKSPACES", "SELECT_NEXT_RELEASE", "QUALIFY_CANDIDATE",
    "RESUME_PREPARED_CANDIDATE", "RECONCILE_PREPARED_CANDIDATE", "RECOVER_PREPARED_CANDIDATE",
    "PREPARE_MIRROR", "OPEN_MIRROR_PR", "RECORD_MIRROR_HANDOFF", "RESUME_MIRROR_PR",
    "INTEGRATE_MIRROR", "WAIT_MIRROR_CI", "RECONCILE_MIRROR_CI",
    "AWAIT_OIDC_PUBLISH", "OWNER_PUBLICATION", "WAIT_PUBLICATION",
    "RECOVER_PUBLICATION", "RECOVER_VERIFIER_ARTIFACT",
    "PREPARE_RECEIPT", "OPEN_RECEIPT_PR", "RESUME_RECEIPT_PR", "INTEGRATE_RECEIPT",
    "WAIT_MAIN_CI", "RECONCILE_MAIN_CI",
    "PREPARE_PROTECTED_QUALIFICATION", "QUALIFY_OPTIONAL_PROFILES",
    "PREPARE_STABLE", "OPEN_STABLE_PR", "RESUME_STABLE_PR", "ALIGN_STABLE_DESCRIPTOR",
    "WAIT_ALIGNMENT", "RECONCILE_ALIGNMENT",
    "RECONCILE_PR", "RECOVER_PREDECESSOR", "RECONCILE_MAPPED_IMPACT",
    "RELEASE_COMPLETE", "NO_RELEASE", "OTHER_STAGE",
})
ALLOWED_DIAGNOSIS_GATES = frozenset({
    "NONE", "OWNER_RELEASE_ISSUE", "OWNER_OIDC_DISPATCH", "OWNER_VERIFY_RECOVERY",
    "CONTROL_PLANE_PROTECTED_CHANGE", "FOREGROUND_OWNER_CONFIRMATION",
})
ALLOWED_DIAGNOSIS_SCOPES = frozenset({
    "publish-and-align", "publish-only", "npm-only", "UNKNOWN",
})
ALLOWED_DIAGNOSIS_CHECK_KEYS = ("ci", "prCI", "controlPlaneCI", "alignmentCI")
ALLOWED_DIAGNOSIS_CHECK_STATES = frozenset({
    "SUCCESS", "WAITING", "NOT_OBSERVED", "FAILED", "NOT_VERIFIED",
})
ALLOWED_DIAGNOSIS_TARGETS = frozenset({
    "platform_pr_ci", "platform_main_ci", "alignment_ci", "control_plane_pr_ci",
    "publication_recovery", "candidate_qualification", "profile_qualification",
    "workspace_sync", "guard_or_policy", "source_drift", "other",
})
ALLOWED_DIAGNOSIS_ERROR_CLASSES = frozenset({
    "ci_job_failed",
    "ci_cancelled_or_timed_out",
    "ci_checks_unverified",
    "network_or_rate_limit_transient",
    "registry_visibility_lag",
    "missing_verifier_receipt",
    "stale_or_diverged_ref",
    "pr_base_or_draft_mismatch",
    "prepared_candidate_mismatch",
    "predecessor_record_missing",
    "policy_or_guard_refusal",
    "test_or_contract_assertion_failure",
    "build_or_packaging_failure",
    "unclassified_blocker",
})
COPILOT_ROLE_TIERS = {
    "implement": ("implement", "interactive"),
    "fix-ci": ("implement", "interactive"),
    "fix-review": ("implement", "interactive"),
    "fix-rebase": ("implement", "interactive"),
    "review": ("review", "prompt"),
    "unblock": ("architect", "interactive"),
    "diagnose-release": ("review", "prompt"),
}
COPILOT_SELECTABLE_ROLES = frozenset({"implement", "fix-ci", "fix-review", "fix-rebase", "unblock"})
COPILOT_ROLE_PHASES = {
    "implement": "implement",
    "fix-ci": "ci-fix",
    "fix-review": "review-fix",
    "fix-rebase": "rebase-fix",
    "review": "review",
    "unblock": "unblock",
    "diagnose-release": "review",
}
STREAM_SCHEMA_VERSION = 1


def telemetry_db_path(telemetry_dir: Path | None = None) -> Path:
    explicit_db = os.environ.get("PROJECT_FORGE_TELEMETRY_DB")
    if explicit_db:
        return Path(explicit_db).expanduser()
    if telemetry_dir is not None:
        return telemetry_dir / "telemetry.db"
    override_dir = os.environ.get("PROJECT_FORGE_TELEMETRY_DIR")
    if override_dir:
        return Path(override_dir).expanduser() / "telemetry.db"
    return Path.home() / ".project-forge/telemetry.db"


def _load_shared_telemetry_store(root: Path | None = None):
    candidates = [SOURCE_ROOT / "tools/copilot_usage/telemetry_store.py"]
    if root is not None:
        candidates.insert(0, root / "tools/project-forge-copilot-usage/telemetry_store.py")
        candidates.insert(1, root / "packages/core/tools/copilot_usage/telemetry_store.py")
    for candidate in candidates:
        try:
            if candidate.is_file() and not candidate.is_symlink():
                spec = importlib.util.spec_from_file_location("project_forge_telemetry_store", candidate)
                if spec and spec.loader:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    return module
        except Exception:
            continue
    return None


def _open_telemetry_db(db_path: Path) -> tuple[sqlite3.Connection, str, str] | None:
    try:
        parent = db_path.parent
        if parent.exists() and parent.is_symlink():
            return None
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        if db_path.exists() and db_path.is_symlink():
            return None
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(db_path, flags, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS telemetry_config ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS deliveries ("
            "delivery_uuid TEXT PRIMARY KEY, actor_id TEXT, machine_id TEXT, "
            "repo TEXT, subject TEXT, branch TEXT, pr_number INTEGER, "
            "head TEXT, merge_sha TEXT, risk TEXT, ci_reruns INTEGER, "
            "ai_fix_runs INTEGER, completed_at TEXT, sync_seq INTEGER)"
        )
        delivery_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(deliveries)").fetchall()
        }
        if "head" not in delivery_cols:
            conn.execute("ALTER TABLE deliveries ADD COLUMN head TEXT")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS agent_launches ("
            "launch_uuid TEXT PRIMARY KEY, session_id TEXT, actor_id TEXT, "
            "machine_id TEXT, repo TEXT, subject TEXT, phase TEXT, "
            "tier TEXT, model TEXT, created_at TEXT, sync_seq INTEGER)"
        )
        row = conn.execute(
            "SELECT value FROM telemetry_config WHERE key = 'machine_id'"
        ).fetchone()
        machine_id = row[0] if row else str(uuid.uuid4())
        if not row:
            conn.execute(
                "INSERT OR IGNORE INTO telemetry_config (key, value) VALUES ('machine_id', ?)",
                (machine_id,),
            )
        actor_row = conn.execute(
            "SELECT value FROM telemetry_config WHERE key = 'actor_id'"
        ).fetchone()
        actor_id = actor_row[0] if actor_row else (os.environ.get("USER") or os.environ.get("USERNAME") or "local")
        if not actor_row:
            conn.execute(
                "INSERT OR IGNORE INTO telemetry_config (key, value) VALUES ('actor_id', ?)",
                (actor_id,),
            )
        conn.commit()
        return conn, machine_id, actor_id
    except (OSError, sqlite3.Error):
        return None


def bump_receipt_counter(root: Path, slug: str, field: str) -> None:
    if field not in {"ciReruns", "aiFixRuns"}:
        return
    try:
        path = receipt_path(root, slug)
        stored = load_receipt(root, slug)
        if stored is None or path.is_symlink():
            return
        updated = dict(stored)
        updated[field] = int(stored.get(field) or 0) + 1
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".receipt-",
            suffix=".tmp", delete=False,
        ) as stream:
            tmp = Path(stream.name)
            stream.write(json.dumps(updated, sort_keys=True, separators=(",", ":")) + "\n")
        try:
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    except (OSError, ValueError):
        return


def record_delivery_telemetry(
    stored: dict, *, root: Path | None = None,
    pr_number: int | None = None, merge_sha: str | None = None,
    telemetry_dir: Path | None = None,
) -> bool:
    completed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    receipt_head = stored.get("head")
    db_path = telemetry_db_path(telemetry_dir)
    shared_store = _load_shared_telemetry_store(root)
    if shared_store is not None and hasattr(shared_store, "record_delivery_completion"):
        kwargs = {
            "repo": stored.get("repo"),
            "subject": stored.get("subject"),
            "branch": stored.get("branch"),
            "pr_number": pr_number,
            "head": receipt_head,
            "merge_sha": merge_sha,
            "risk": stored.get("risk"),
            "ci_reruns": int(stored.get("ciReruns") or 0),
            "ai_fix_runs": int(stored.get("aiFixRuns") or 0),
            "completed_at": completed_at,
            "db_path": db_path,
        }
        try:
            shared_store.record_delivery_completion(**kwargs)
            return True
        except TypeError:
            try:
                kwargs.pop("head", None)
                shared_store.record_delivery_completion(**kwargs)
                opened_fix = _open_telemetry_db(db_path)
                if opened_fix is not None:
                    conn_fix, _, _ = opened_fix
                    try:
                        conn_fix.execute(
                            "UPDATE deliveries SET head = ? WHERE repo IS ? AND subject IS ? AND completed_at = ?",
                            (receipt_head, stored.get("repo"), stored.get("subject"), completed_at),
                        )
                        conn_fix.commit()
                    finally:
                        conn_fix.close()
                return True
            except Exception:
                pass
        except Exception:
            pass
    opened = _open_telemetry_db(db_path)
    if opened is None:
        return False
    conn, machine_id, actor_id = opened
    try:
        conn.execute(
            "INSERT OR REPLACE INTO deliveries ("
            "delivery_uuid, actor_id, machine_id, repo, subject, branch, "
            "pr_number, head, merge_sha, risk, ci_reruns, ai_fix_runs, "
            "completed_at, sync_seq"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                str(uuid.uuid4()),
                actor_id,
                machine_id,
                stored.get("repo"),
                stored.get("subject"),
                stored.get("branch"),
                pr_number,
                receipt_head,
                merge_sha,
                stored.get("risk"),
                int(stored.get("ciReruns") or 0),
                int(stored.get("aiFixRuns") or 0),
                completed_at,
            ),
        )
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def record_agent_launch_telemetry(
    *, root: Path | None = None, session_id: str, repo: str | None,
    subject: str | None, phase: str, tier: str, model: str,
    telemetry_dir: Path | None = None,
) -> bool:
    created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db_path = telemetry_db_path(telemetry_dir)
    shared_store = _load_shared_telemetry_store(root)
    if shared_store is not None and hasattr(shared_store, "record_agent_launch"):
        try:
            shared_store.record_agent_launch(
                session_id=session_id,
                repo=repo,
                subject=subject,
                phase=phase,
                tier=tier,
                model=model,
                created_at=created_at,
                db_path=db_path,
            )
            return True
        except Exception:
            pass
    opened = _open_telemetry_db(db_path)
    if opened is None:
        return False
    conn, machine_id, actor_id = opened
    try:
        conn.execute(
            "INSERT OR REPLACE INTO agent_launches ("
            "launch_uuid, session_id, actor_id, machine_id, repo, subject, "
            "phase, tier, model, created_at, sync_seq"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                str(uuid.uuid4()),
                session_id,
                actor_id,
                machine_id,
                repo,
                subject,
                phase,
                tier,
                model,
                created_at,
            ),
        )
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def retire_receipt(
    root: Path, slug: str, expected_head: str | None = None, *,
    pr_number: int | None = None, merge_sha: str | None = None,
    telemetry_dir: Path | None = None,
) -> bool:
    path = receipt_path(root, slug)
    if not path.exists():
        return False
    stored = load_receipt(root, slug)
    if stored is None:
        return False
    if expected_head is not None and stored.get("head") != expected_head:
        return False
    record_delivery_telemetry(
        stored, root=root, pr_number=pr_number, merge_sha=merge_sha,
        telemetry_dir=telemetry_dir,
    )
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


_CARRY_FORWARD_REJECT_PREFIXES = (
    ".github/",
    ".agents/",
    ".codex/",
    ".vscode/",
    ".project-forge/",
    "contracts/",
    "evidence/",
    "experiments/",
    "config/",
    "packages/npm/",
    "packages/core/core/",
    "packages/core/docs/",
    "packages/core/distributions/",
    "packages/deployment/src/",
    "packages/deployment/distributions/",
    "packages/bootstrap/",
    "packages/adoption/",
    "kits/authentication/src/",
    "kits/authentication/distributions/",
    "kits/feedback/adapters/dotnet/projectforge.feedback.github/",
    "kits/feedback/distributions/",
    "kits/release-notes/src/",
    "kits/release-notes/distributions/",
    "tools/dev/",
    "tools/npm/",
    "tools/release/",
    "tools/shared/",
    "tools/monorepo/",
    "tools/feedback/",
    "docs/development/",
    "docs/chatgpt/",
    "docs/adrs/",
    "docs/project-forge/",
    "docs/process/",
    "docs/p0_",
    "docs/adr_",
)
_CARRY_FORWARD_REJECT_NAMES = frozenset({
    "agents.md",
    "claude.md",
    "workflow.md",
    "rtk.md",
    "constitution.md",
    "review.md",
    "skill.md",
    "human_gates.md",
    "human_in_loop_gates.md",
    "platform_release_runbook.md",
    "source_workflow_adapter.md",
    "release_process.md",
    "sync_contract.md",
    "core_baseline.json",
    "project_forge_baseline.json",
    "compatibility.json",
    "project_bootstrap.json",
    "local_rollout.json",
})
_CARRY_FORWARD_REJECT_SEGMENTS = frozenset({
    ".github",
    ".agents",
    ".codex",
    ".vscode",
    ".project-forge",
    "distributions",
})
_CARRY_FORWARD_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_CARRY_FORWARD_TEST_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".cs",
})
_CARRY_FORWARD_TEST_FILE_RE = re.compile(
    r"^(?:test_[\w.-]+\.py|[\w.-]+_test\.py|"
    r"[\w.-]+\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)|"
    r"[\w.-]+tests\.cs)$",
    re.I,
)


def is_carry_forward_doc_or_test_path(path: str) -> bool:
    try:
        if safe_relative(path) != path:
            return False
    except ValueError:
        return False
    lower = path.casefold()
    if any(lower.startswith(prefix) for prefix in _CARRY_FORWARD_REJECT_PREFIXES):
        return False
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    lower_parts = [segment.casefold() for segment in parts]
    if lower.startswith("packages/core/tools/") and "tests" not in lower_parts[:-1]:
        return False
    if any(segment in _CARRY_FORWARD_REJECT_SEGMENTS for segment in lower_parts[:-1]):
        return False
    name_lower = lower_parts[-1]
    if (name_lower in _CARRY_FORWARD_REJECT_NAMES
            or name_lower.endswith((".instructions.md", ".agent.md", ".prompt.md"))):
        return False
    if name_lower.endswith(".md"):
        return True
    ext = PurePosixPath(name_lower).suffix
    if ext not in _CARRY_FORWARD_TEST_EXTS or ".config." in name_lower:
        return False
    in_test_dir = any(
        segment in _CARRY_FORWARD_TEST_DIRS
        or segment.endswith((".tests", ".contracttests", ".integrationtests"))
        for segment in lower_parts[:-1]
    )
    return bool(in_test_dir or _CARRY_FORWARD_TEST_FILE_RE.fullmatch(name_lower))


def is_carry_forward_ready(root: Path, rec: dict, receipt: dict) -> bool:
    try:
        if rec.get("verdict") != "READY" or rec.get("ownerAcceptedHead") or not (root / ".git").exists():
            return False
        review_head = rec.get("head")
        receipt_head = receipt.get("head")
        rec_branch = rec.get("branch")
        rec_base = rec.get("base")
        if (not isinstance(review_head, str) or not SHA_RE.fullmatch(review_head)
                or not isinstance(receipt_head, str) or not SHA_RE.fullmatch(receipt_head)
                or review_head == receipt_head
                or not isinstance(rec_branch, str) or not rec_branch.startswith("work/")
                or rec_branch != receipt.get("branch")
                or not isinstance(rec_base, str) or not SHA_RE.fullmatch(rec_base)
                or rec_base != receipt.get("base")):
            return False
        if local_branch_sha(root, rec_branch) != receipt_head:
            return False
        if run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                rec_base, review_head], root, check=False).returncode != 0:
            return False
        if run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                review_head, receipt_head], root, check=False).returncode != 0:
            return False
        merges = run(
            ["git", "--no-optional-locks", "rev-list", "--merges",
             f"{review_head}..{receipt_head}"],
            root, check=False,
        )
        if merges.returncode != 0 or merges.stdout.strip():
            return False
        commits_res = run(
            ["git", "--no-optional-locks", "rev-list", f"{review_head}..{receipt_head}"],
            root, check=False,
        )
        commits = [sha for sha in commits_res.stdout.splitlines() if sha]
        if commits_res.returncode != 0 or not commits:
            return False
        raw_diff = subprocess_bytes(
            root, "diff", "--no-renames", "--name-only", "-z", review_head, receipt_head, "--",
        )
        delta_paths = {
            part.decode("utf-8", errors="strict")
            for part in raw_diff.split(b"\0") if part
        }
        for sha in commits:
            if not SHA_RE.fullmatch(sha):
                return False
            raw_commit = subprocess_bytes(
                root, "diff-tree", "--no-commit-id", "--root", "-r",
                "--no-renames", "--name-only", "-z", sha, "--",
            )
            delta_paths.update(
                part.decode("utf-8", errors="strict")
                for part in raw_commit.split(b"\0") if part
            )
        return bool(delta_paths) and all(
            is_carry_forward_doc_or_test_path(path) for path in delta_paths
        )
    except (ValueError, OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return False


def receipt_review_state(root: Path, receipt: dict) -> dict:
    slug = str(receipt.get("subject") or "")
    required = receipt.get("risk") == "elevated"
    relative = f".project-forge/review-{slug}.md" if slug else ".project-forge/review.md"
    rec: dict = {"pass": 0}
    if slug and (root / relative).exists():
        rec = review_record(root, slug)
    verdict = rec.get("verdict")
    head = rec.get("head")
    head_match = bool(head and head == receipt.get("head"))
    carried_forward = bool(
        not head_match and verdict == "READY"
        and is_carry_forward_ready(root, rec, receipt)
    )
    ready = (not required) or (verdict == "READY" and (head_match or carried_forward))
    state = {
        "required": required,
        "pass": rec.get("pass", 0),
        "verdict": verdict,
        "head": head,
        "currentHeadMatch": head_match,
        "carriedForward": carried_forward,
        "ready": ready,
        "path": relative,
    }
    if head_match and isinstance(rec.get("ownerAcceptedHead"), str):
        state["ownerAcceptedHead"] = rec["ownerAcceptedHead"]
        state["summary"] = f"READY (owner override at {head[:12]})"
    elif carried_forward and isinstance(head, str):
        state["carriedFromHead"] = head
        state["summary"] = (
            f"READY (carried forward from {head[:12]} across docs/test-only delta)"
        )
    return state


def sanitize_failure_text(text: str, *, max_lines: int = 80,
                          max_chars: int = 8000) -> str:
    cleaned = ANSI_RE.sub("", text or "").replace("\r\n", "\n").replace("\r", "\n")
    for _, pattern in SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    raw_lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
    if len(raw_lines) > max_lines:
        raw_lines = raw_lines[-max_lines:]
    joined = "\n".join(raw_lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def failures_directory(root: Path) -> Path:
    common = Path(git(root, "rev-parse", "--git-common-dir"))
    resolved = common if common.is_absolute() else (root / common).resolve()
    if resolved.is_symlink():
        fail("Git common directory symlink refused")
    return resolved / "project-forge/failures"


def extract_actions_run_id(url: object) -> str | None:
    if not isinstance(url, str):
        return None
    match = ACTION_RUN_URL_RE.match(url.strip())
    return match.group(1) if match else None


def capture_failure_digest(
    root: Path, *, kind: str, slug: str, headline: str,
    log_text: str = "", checks: list[dict] | None = None,
    receipt: dict | None = None, target_dir: Path | None = None,
    repo: str | None = None, fetch_gh_logs: bool = True,
) -> dict:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", kind):
        fail("Invalid failure digest kind")
    safe_slug = re.sub(r"[^a-z0-9.-]+", "-", slug.lower()).strip("-")
    if not safe_slug:
        fail("Invalid failure digest identifier")
    directory = target_dir if target_dir is not None else failures_directory(root)
    if directory.exists() and directory.is_symlink():
        fail("Failure digest directory symlink refused")
    directory.mkdir(parents=True, exist_ok=True)
    failed_checks = [
        item for item in (checks or [])
        if item.get("bucket") in {"fail", "cancel", "skipping"}
    ]
    run_ids: list[str] = []
    for item in failed_checks:
        run_id = extract_actions_run_id(item.get("url"))
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
    effective_repo = repo or (receipt.get("repo") if receipt else None)
    collected = log_text
    if (fetch_gh_logs and not collected.strip() and run_ids
            and effective_repo and effective_repo != "local"
            and shutil.which("gh") is not None):
        snippets = []
        for run_id in run_ids[:2]:
            res = run(
                ["gh", "run", "view", run_id, "--repo", effective_repo, "--log-failed"],
                root, timeout=30, check=False,
            )
            chunk = (res.stdout or res.stderr or "").strip()
            if chunk:
                snippets.append(f"--- Run {run_id} ---\n{chunk}")
        collected = "\n".join(snippets)
    excerpt = sanitize_failure_text(collected, max_lines=80, max_chars=8000)
    lines = [f"# Failure Digest ({kind}): {slug}", "", f"Headline: {headline}"]
    if receipt:
        lines.append(f"Branch: {receipt.get('branch')} @ {receipt.get('head')}")
        lines.append(f"Base: {receipt.get('base')}")
        if receipt.get("spec"):
            lines.append(f"Spec: {receipt['spec'].get('path')}")
        if receipt.get("scope"):
            lines.append("Scope: " + ", ".join(receipt["scope"]))
    if failed_checks:
        lines.append("Failed Checks:")
        for item in failed_checks:
            url_suffix = f" ({item['url']})" if item.get("url") else ""
            lines.append(f"- {item.get('name')}: {item.get('state') or item.get('bucket')}{url_suffix}")
    if excerpt:
        lines.extend(["", "## Log Excerpt", "```text", excerpt, "```"])
    content = "\n".join(lines) + "\n"
    dest = directory / f"{kind}-{safe_slug}.md"
    if dest.is_symlink():
        fail("Failure digest file symlink refused")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".failure-",
        suffix=".tmp", delete=False,
    ) as handle:
        tmp = Path(handle.name)
        handle.write(content)
    try:
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return {
        "kind": kind,
        "path": str(dest),
        "excerpt": excerpt,
        "failedRunIds": run_ids,
    }


def read_failure_digest(root: Path, kind: str, slug: str) -> dict | None:
    try:
        path = failures_directory(root) / f"{kind}-{slug.lower()}.md"
        if not path.is_file() or path.is_symlink():
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        return None
    excerpt = ""
    marker = "## Log Excerpt\n```text\n"
    if marker in text:
        body = text.split(marker, 1)[1]
        excerpt = body.rsplit("\n```", 1)[0]
    else:
        excerpt = sanitize_failure_text(text, max_lines=40, max_chars=4000)
    run_ids = list(dict.fromkeys(
        re.findall(r"/actions/runs/([1-9]\d*)", text),
    ))
    return {"kind": kind, "path": str(path), "excerpt": excerpt, "failedRunIds": run_ids}


def clear_failure_digest(root: Path, kind: str, slug: str) -> None:
    try:
        path = failures_directory(root) / f"{kind}-{slug.lower()}.md"
    except ValueError:
        return
    if path.exists() and not path.is_symlink():
        path.unlink(missing_ok=True)


def clear_completed_ticket_artifacts(root: Path, slug: str) -> None:
    project_metadata = receipt_path(root, slug).parent.parent
    untracked = []
    for kind in ("review", "blocker"):
        relative = f".project-forge/{kind}-{slug}.md"
        path = root / relative
        refuse_symlink_components(root, path)
        if not path.exists():
            continue
        if not path.is_file():
            fail(f"Completed ticket artifact must be a regular file: {relative}")
        tracked = run(["git", "ls-files", "--error-unmatch", "--", relative], root, check=False)
        if tracked.returncode == 1:
            untracked.append(path)
        elif tracked.returncode != 0:
            fail(f"Unable to verify whether {relative} is tracked: git exit {tracked.returncode}")

    retractions = project_metadata / "review-retractions" / slug
    failures = project_metadata / "failures"
    for directory in (retractions.parent, retractions, failures):
        refuse_symlink_components(project_metadata.parent, directory)
        if directory.exists() and not directory.is_dir():
            fail(f"Completed ticket artifact directory is not a directory: {directory.name}")
    retraction_files = list(retractions.iterdir()) if retractions.is_dir() else []
    for path in retraction_files:
        refuse_symlink_components(project_metadata.parent, path)
        if path.suffix != ".json" or not REVIEW_RETRACTION_ID.fullmatch(path.stem) or not path.is_file():
            fail(f"Unexpected review retraction entry for work item {slug}")
    for kind in ("ci", "rebase"):
        path = failures / f"{kind}-{slug}.md"
        refuse_symlink_components(project_metadata.parent, path)
        if path.exists() and not path.is_file():
            fail(f"Completed ticket failure digest must be a regular file: {path.name}")

    # Note: project_metadata / "review-overrides" / slug is intentionally retained
    # across delivery finalization as a durable local Owner override audit trail.
    for path in untracked + retraction_files:
        path.unlink(missing_ok=True)
    if retractions.is_dir():
        retractions.rmdir()
    for kind in ("ci", "rebase"):
        clear_failure_digest(root, kind, slug)


def retire_completed_delivery(
    root: Path, receipt: dict, *, pr_number: int | None, merge_sha: str | None,
) -> None:
    slug = receipt["subject"]
    stored = load_receipt(root, slug)
    if stored is None or any(
        stored.get(key) != receipt.get(key) for key in ("repo", "branch", "head", "base", "spec")
    ):
        fail(f"Delivery receipt changed before finalizing work item {slug}; refresh status")
    clear_completed_ticket_artifacts(root, slug)
    if not retire_receipt(root, slug, expected_head=receipt["head"],
                          pr_number=pr_number, merge_sha=merge_sha):
        fail(f"Unable to retire the completed receipt for work item {slug}; refresh status")


def resolve_copilot_binary() -> str | None:
    candidates = []
    which_hit = shutil.which("copilot")
    if which_hit:
        candidates.append(Path(which_hit))
    candidates.append(Path.home() / ".local/bin/copilot")
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            if resolved.is_file() and os.access(resolved, os.X_OK):
                return str(resolved)
        except OSError:
            continue
    return None


def preview_failure_digest_readonly(
    root: Path, *, slug: str, checks: list[dict] | None = None,
    repo: str | None = None,
) -> dict | None:
    try:
        existing = read_failure_digest(root, "ci", slug)
        if existing is not None:
            return existing
        failed_checks = [
            item for item in (checks or [])
            if item.get("bucket") in {"fail", "cancel", "skipping"}
        ]
        run_ids: list[str] = []
        for item in failed_checks:
            run_id = extract_actions_run_id(item.get("url"))
            if run_id and run_id not in run_ids:
                run_ids.append(run_id)
        snippets = []
        if run_ids and repo and repo != "local" and shutil.which("gh") is not None:
            for run_id in run_ids[:2]:
                res = run(
                    ["gh", "run", "view", run_id, "--repo", repo, "--log-failed"],
                    root, timeout=20, check=False,
                )
                chunk = (res.stdout or res.stderr or "").strip()
                if chunk:
                    snippets.append(f"--- Run {run_id} ---\n{chunk}")
        excerpt = sanitize_failure_text("\n".join(snippets), max_lines=80, max_chars=8000)
        if not excerpt and not run_ids:
            return None
        return {"kind": "ci", "path": None, "excerpt": excerpt, "failedRunIds": run_ids}
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def sanitize_release_diagnosis_context(context: object = None) -> dict:
    if context is None:
        context = {}
    if not isinstance(context, dict):
        fail("Release diagnosis context must be a JSON object")
    cockpit_state = context.get("cockpitState")
    if not isinstance(cockpit_state, str) or cockpit_state not in ALLOWED_DIAGNOSIS_COCKPIT_STATES:
        cockpit_state = "BLOCKED" if context == {} else "UNKNOWN"
    state = context.get("state")
    if not isinstance(state, str) or state not in ALLOWED_DIAGNOSIS_STATES:
        state = "BLOCKED" if context == {} else "UNKNOWN"
    raw_stage = context.get("stage") if "stage" in context else context.get("nextStage")
    stage = raw_stage if isinstance(raw_stage, str) and raw_stage in ALLOWED_DIAGNOSIS_STAGES else "OTHER_STAGE"
    raw_gate = context.get("humanGate") or "NONE"
    gate = raw_gate if isinstance(raw_gate, str) and raw_gate in ALLOWED_DIAGNOSIS_GATES else "NONE"
    raw_scope = context.get("scope")
    scope = raw_scope if isinstance(raw_scope, str) and raw_scope in ALLOWED_DIAGNOSIS_SCOPES else "UNKNOWN"
    raw_checks = context.get("checks")
    checks: dict[str, str] = {}
    if isinstance(raw_checks, dict):
        for key in ALLOWED_DIAGNOSIS_CHECK_KEYS:
            val = raw_checks.get(key)
            if isinstance(val, str) and val in ALLOWED_DIAGNOSIS_CHECK_STATES:
                checks[key] = val
    raw_digest = context.get("digest") if isinstance(context.get("digest"), dict) else {}
    target_kind = raw_digest.get("targetKind")
    if not isinstance(target_kind, str) or target_kind not in ALLOWED_DIAGNOSIS_TARGETS:
        target_kind = "other"
    raw_classes = raw_digest.get("errorClasses")
    classes: list[str] = []
    if isinstance(raw_classes, (list, tuple)):
        for item in raw_classes:
            if (isinstance(item, str) and item in ALLOWED_DIAGNOSIS_ERROR_CLASSES
                    and item not in classes and len(classes) < 4):
                classes.append(item)
    if not classes:
        classes = ["unclassified_blocker"]
    return {
        "cockpitState": cockpit_state,
        "state": state,
        "stage": stage,
        "humanGate": gate,
        "scope": scope,
        "checks": checks,
        "digest": {
            "present": bool(raw_digest.get("present") is True),
            "targetKind": target_kind,
            "errorClasses": classes,
            "rerunEligible": bool(raw_digest.get("rerunEligible") is True),
            "verifyRecoveryEligible": bool(raw_digest.get("verifyRecoveryEligible") is True),
            "hasFailedRun": bool(raw_digest.get("hasFailedRun") is True),
        },
    }


def copilot_command_args(
    root: Path, role: str, selector: str | None = None, *,
    source: bool = False, digest_path: str | None = None,
    diagnosis_context: dict | None = None,
    record_launch: bool = False, telemetry_dir: Path | None = None,
    requested_model: str | None = None,
) -> dict:
    if role not in COPILOT_ROLE_TIERS:
        fail(f"Unsupported Copilot CLI role: {role}")
    tier, mode = COPILOT_ROLE_TIERS[role]
    registry = load_registry(root)
    choices = launch_model_choices(registry, role)
    if requested_model is None:
        model = model_for(registry, tier)
    elif requested_model in choices:
        model = requested_model
    elif choices:
        fail(f"Unsupported model for {role}; choose one of: {', '.join(choices)}")
    else:
        fail(f"The {role} role does not accept a model selection")
    slug = spec_slug(selector) if selector is not None else None
    if record_launch and role == "fix-ci" and slug and not digest_path and (root / ".git").exists():
        try:
            stored = load_receipt(root, slug)
            existing = read_failure_digest(root, "ci", slug)
            if existing is None and stored is not None:
                prs = list_branch_prs(root, stored["repo"], stored["branch"]) if stored.get("repo") != "local" else []
                open_pr = next((p for p in prs if p.get("state") == "OPEN"), None)
                checks = required_checks(root, stored["repo"], int(open_pr["number"]))[1] if open_pr else []
                captured = capture_failure_digest(
                    root, kind="ci", slug=slug,
                    headline=f"CI failure on {stored['branch']} @ {stored['head'][:12]}",
                    checks=checks, receipt=stored, repo=stored.get("repo"),
                )
                digest_path = captured["path"]
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    ship_hint = (
        f"python3 -B tools/dev/forge.py ship --issue {slug} ..."
        if source and slug else
        f"python3 -B tools/project-forge-core/forge_cli.py ship --id {slug} ..."
        if slug else "ship"
    )
    stop_rule = (
        "Stop after 2 failed targeted fixes, or sooner on no new evidence, a missing capability, "
        "an invalidated plan or a required owner/provider decision. Then write the ignored "
        f".project-forge/blocker-{slug}.md (at most 30 lines: work item and branch, exact failing "
        "command, observed error in at most 10 sanitized lines, attempted fixes with outcomes, "
        "remaining spec work; no secrets or real consumer data), report the next step "
        f"/unblock {slug} and stop. If that path is not ignored, report that instead of writing."
    )
    if role == "implement":
        if not slug:
            fail("implement role requires a work-item selector")
        spec_rel = f".project-forge/spec-{slug}.md"
        fallback = f"/implement-work-item {slug}"
        prompt = (
            f"/implement-work-item {slug} — {spec_rel} is approved; "
            f"implement within scope, run focused checks, and run {ship_hint}"
        )
    elif role == "review":
        if not slug:
            fail("review role requires a work-item selector")
        spec_rel = f".project-forge/spec-{slug}.md"
        fallback = (
            f"/review-work-item {slug} — Builder-invoked pre-PR local review: {spec_rel} is Builder-approved "
            "and PR/GitHub CI runs follow READY in Delivery Cockpit; apply the Constitution home-project "
            "material-risk rule (no hypothetical/synthetic-mock blockers)."
        )
        prompt = (
            f"{fallback} Compare the full Work Item, approved spec, and current diff, verify native/test "
            "evidence on disk, and record the structured JSON verdict via review-record --record."
        )
    elif role == "unblock":
        if not slug:
            fail("unblock role requires a work-item selector")
        fallback = f"/unblock {slug}"
        prompt = f"/unblock {slug} — inspect .project-forge/blocker-{slug}.md and resolve the blocker."
    elif role == "fix-ci":
        if not slug:
            fail("fix-ci role requires a work-item selector")
        target_digest = digest_path or str(failures_directory(root) / f"ci-{slug}.md")
        fallback = f"Read {target_digest} and .project-forge/spec-{slug}.md, fix the failing CI check locally, validate, and run ship. {stop_rule}"
        prompt = (
            f"Read the pre-extracted CI failure digest at {target_digest} and .project-forge/spec-{slug}.md "
            "(do not dump full raw Actions logs unless that excerpt is insufficient). "
            f"Apply the minimal fix on branch work/{slug}, run the failing local test, and run {ship_hint}. "
            f"{stop_rule}"
        )
    elif role == "fix-review":
        if not slug:
            fail("fix-review role requires a work-item selector")
        fallback = f"Read .project-forge/review-{slug}.md and .project-forge/spec-{slug}.md, address the blocking findings, validate, and run ship. {stop_rule}"
        prompt = (
            f"Read .project-forge/review-{slug}.md and .project-forge/spec-{slug}.md, "
            f"resolve all BLOCKING / EVIDENCE GAP findings on work/{slug}, run focused validation, and run {ship_hint}. "
            f"{stop_rule}"
        )
    elif role == "fix-rebase":
        if not slug:
            fail("fix-rebase role requires a work-item selector")
        target_digest = digest_path or str(failures_directory(root) / f"rebase-{slug}.md")
        fallback = f"Read {target_digest} and sync branch work/{slug} cleanly with origin/main, validate, and run ship. {stop_rule}"
        prompt = (
            f"Read {target_digest} and .project-forge/spec-{slug}.md, sync branch work/{slug} "
            f"with origin/main, resolve conflicts or regressions, run focused checks, and run {ship_hint}. "
            f"{stop_rule}"
        )
    else:
        projected = sanitize_release_diagnosis_context(diagnosis_context)
        projected_json = json.dumps(projected, separators=(",", ":"), sort_keys=True)
        prompt = (
            "Advisory read-only release blocker classification. "
            "Using ONLY this sanitized status and failure-digest summary "
            "(do not read files, run commands, or call tools): "
            f"{projected_json} "
            "Classify concisely in at most 5 short plain-text bullets: "
            "(1) likely root-cause category (transient CI vs verify-only recovery vs code/contract/policy blocker), "
            "(2) recommended safe recovery action (Re-run Failed CI Jobs, Run Safe Verify Recovery, or Start Release Hotfix), and "
            "(3) local evidence to inspect before acting."
        )
        fallback = prompt
    session_id = str(uuid.uuid4())
    phase_tag = COPILOT_ROLE_PHASES[role]
    session_name = (
        "forge:diagnose-release"
        if role == "diagnose-release"
        else f"forge:{phase_tag}:{slug or 'workspace'}"
    )
    denies = (
        DIAGNOSE_RELEASE_DENY_TOOLS if role == "diagnose-release"
        else REVIEW_DENY_TOOLS if mode == "prompt"
        else WORKER_DENY_TOOLS
    )
    extra_flags = (
        DIAGNOSE_RELEASE_FLAGS if role == "diagnose-release"
        else REVIEW_PROMPT_FLAGS if role == "review"
        else ()
    )
    flag = "-p" if mode == "prompt" else "-i"
    args = [
        "--session-id", session_id,
        "-n", session_name,
        "--model", model,
        "--disable-builtin-mcps",
        *extra_flags,
        *(f"--deny-tool={rule}" for rule in denies),
        flag, prompt,
    ]
    executable = resolve_copilot_binary()
    if record_launch and executable is not None:
        if slug and role in {"fix-ci", "fix-review", "fix-rebase", "unblock"} and (root / ".git").exists():
            bump_receipt_counter(root, slug, "aiFixRuns")
        repo_name = None
        try:
            if (root / ".git").exists():
                repo_name = origin_repository(root) or "local"
        except ValueError:
            pass
        record_agent_launch_telemetry(
            root=root,
            session_id=session_id,
            repo=repo_name,
            subject=slug,
            phase=phase_tag,
            tier=tier,
            model=model,
            telemetry_dir=telemetry_dir,
        )
    return {
        "available": executable is not None,
        "executable": executable,
        "args": args,
        "sessionId": session_id,
        "sessionName": session_name,
        "phase": phase_tag,
        "mode": mode,
        "role": role,
        "tier": tier,
        "model": model,
        "choices": choices,
        "slug": slug,
        "fallbackCommand": fallback,
        "prompt": prompt,
    }


def emit_stream_event(event: str, **fields) -> None:
    payload = {"schemaVersion": STREAM_SCHEMA_VERSION, "event": event, **fields}
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


def run_review_stream(
    root: Path, selector: str, *, source: bool = False, emit=None,
) -> dict:
    slug = spec_slug(selector)
    receipt = load_receipt(root, slug)
    target_branch = receipt["branch"] if receipt else f"work/{slug}"
    branches = worktree_branches(root)
    target_wt = Path(branches[target_branch]) if target_branch in branches else root
    orig_branch = None
    switched = False
    if target_wt == root:
        current = git(root, "branch", "--show-current")
        if current != target_branch and local_branch_sha(root, target_branch) is not None:
            if git_operations_active(root) or not tracked_worktree_clean(root):
                fail(f"Clean current checkout before switching to {target_branch} for review")
            orig_branch = current
            git(root, "switch", target_branch)
            switched = True
    try:
        spec_cmd = copilot_command_args(
            target_wt, "review", slug, source=source, record_launch=True,
        )
        if not spec_cmd["available"] or not spec_cmd["executable"]:
            fail(f"GitHub Copilot CLI is unavailable; copy '{spec_cmd['fallbackCommand']}' instead")
        if emit:
            emit("progress", phase="review")
            emit("substep", message=f"Running independent review ({spec_cmd['model']}) on {target_branch}…")
        proc = subprocess.Popen(
            [spec_cmd["executable"], *spec_cmd["args"]],
            cwd=target_wt, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        assert proc.stdout is not None
        tail: list[str] = []
        for raw_line in proc.stdout:
            clean_line = sanitize_failure_text(raw_line, max_lines=1, max_chars=400)
            if clean_line:
                tail.append(clean_line)
                tail = tail[-20:]
                if emit:
                    emit("substep", message=clean_line)
        code = proc.wait(timeout=900)
        recorded = review_record(target_wt, slug)
        if code != 0 and recorded.get("pass", 0) == 0:
            detail = "\n".join(tail[-5:]) or f"exit code {code}"
            fail(f"Copilot CLI review did not record a verdict ({detail})")
        return recorded
    finally:
        if switched and orig_branch:
            run(["git", "switch", orig_branch], root, check=False)


def ship_next_steps(receipt: dict) -> list[str]:
    subject = receipt.get("subject")
    branch = receipt.get("branch")
    risk = receipt.get("risk")
    if (not isinstance(subject, str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", subject)
            or not isinstance(branch, str) or not branch.startswith("work/")
            or "\n" in branch or "\r" in branch
            or risk not in {"light", "standard", "elevated"}):
        fail("Delivery receipt cannot produce safe next steps")
    steps = []
    if risk == "elevated":
        steps.append(f"Open + New Chat -> Terra (gpt-6.1-terra) and paste: /review-work-item {subject}")
    if receipt.get("repo") == "local":
        steps.append(f"Inspect the latest commit with git show HEAD and keep {branch} local; Deliver requires a GitHub origin.")
    else:
        prefix = (
            "Once review is READY and the Builder accepts pre-PR preparation, click"
            if risk == "elevated" else "Click"
        )
        steps.append(f'{prefix} "Deliver" in the Project Forge sidebar (0 tokens) to push {branch} and open the PR.')
    return steps


def tracked_worktree_clean(root: Path) -> bool:
    for args in (("diff", "--quiet"), ("diff", "--cached", "--quiet")):
        result = run(["git", "--no-optional-locks", *args], root, check=False)
        if result.returncode not in {0, 1}:
            fail("Unable to inspect tracked worktree state")
        if result.returncode == 1:
            return False
    return True


def git_operations_active(root: Path) -> bool:
    markers = (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
        "rebase-apply", "rebase-merge", "sequencer",
    )
    for marker in markers:
        path = Path(git(root, "rev-parse", "--git-path", marker))
        if not path.is_absolute():
            path = root / path
        if path.exists():
            return True
    return False


def worktree_branches(root: Path) -> dict[str, str]:
    output = git(root, "worktree", "list", "--porcelain")
    branches = {}
    active_path = None
    for line in output.splitlines() + [""]:
        if line.startswith("worktree "):
            active_path = line[9:]
        elif line.startswith("branch refs/heads/") and active_path:
            branches[line[len("branch refs/heads/"):]] = active_path
        elif not line:
            active_path = None
    branches.pop("", None)
    return branches


def verified_origin(root: Path) -> str:
    repo = origin_repository(root)
    if not repo:
        fail("Canonical GitHub origin is unavailable")
    urls = run(["git", "remote", "get-url", "--push", "--all", "origin"],
               root, check=False)
    if urls.returncode:
        fail("Origin push destination is unavailable")
    destinations = [line.strip() for line in urls.stdout.splitlines() if line.strip()]
    parsed = []
    for url in destinations:
        match = re.fullmatch(
            r"(?:https://github\.com/|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
            url, re.I,
        ) or re.fullmatch(r"git@github\.com:([\w.-]+/[\w.-]+?)(?:\.git)?", url, re.I)
        parsed.append(match.group(1).lower() if match else None)
    if len(parsed) != 1 or parsed[0] != repo.lower():
        fail("Origin push destination does not match the canonical repository")
    return repo


def branch_work_item(root: Path, selector: str) -> dict:
    root = root.resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        fail("Select the exact repository root")
    slug = spec_slug(selector)
    target = "work/" + slug
    repo = verified_origin(root)
    if git_operations_active(root):
        fail("A Git operation is in progress")
    if not tracked_worktree_clean(root):
        fail("Tracked worktree changes must be committed or resolved before branching")
    branches = worktree_branches(root)
    current = git(root, "branch", "--show-current")
    if current == target:
        return _branch_result_with_status(
            {"status": "UNCHANGED", "repo": repo, "branch": target,
             "head": git(root, "rev-parse", "HEAD")},
            root, repo, selector,
        )
    if current.startswith("work/"):
        fail("Refusing to switch away from another work-item branch")
    if current != "main":
        fail("Branch requires a verified main or the matching work-item branch")
    if target in branches and branches[target] != str(root):
        fail("Target work-item branch is checked out in another worktree")
    before = git(root, "rev-parse", "HEAD")
    fetch = run(["git", "fetch", "--no-tags", "origin", "main"], root, timeout=60, check=False)
    if fetch.returncode:
        fail("Unable to fetch origin main")
    remote_main = git(root, "rev-parse", "--verify", "origin/main^{commit}")
    if remote_main != before:
        if run(["git", "merge-base", "--is-ancestor", before, remote_main],
               root, check=False).returncode == 0:
            result = run(["git", "merge", "--ff-only", "origin/main"],
                         root, check=False)
            if result.returncode:
                fail("Unable to fast-forward main")
        elif run(["git", "merge-base", "--is-ancestor", remote_main, before],
                 root, check=False).returncode == 0:
            fail("Local main is ahead of origin/main; refusing to branch")
        else:
            fail("Local main has diverged from origin/main; refusing to branch")
    if local_branch_sha(root, target) is not None:
        result = run(["git", "switch", target], root, check=False)
    else:
        remote_ref = run(
            ["git", "ls-remote", "--exit-code", "origin", "refs/heads/" + target],
            root, check=False,
        )
        if remote_ref.returncode == 0 and remote_ref.stdout.strip():
            fetch_branch = run(
                ["git", "fetch", "--no-tags", "origin",
                 f"refs/heads/{target}:refs/remotes/origin/{target}"],
                root, timeout=60, check=False,
            )
            if fetch_branch.returncode:
                fail("Unable to inspect the existing remote work-item branch")
            result = run(
                ["git", "switch", "--track", "-c", target, "origin/" + target],
                root, check=False,
            )
        elif remote_ref.returncode not in {0, 2}:
            fail("Unable to inspect the remote work-item branch")
        else:
            result = run(["git", "switch", "-c", target], root, check=False)
    if result.returncode:
        fail("Unable to select the work-item branch")
    if git_operations_active(root) or not tracked_worktree_clean(root):
        fail("Tracked worktree state changed while creating the work-item branch")
    return _branch_result_with_status(
        {"status": "READY", "repo": repo, "branch": target,
         "base": git(root, "rev-parse", "origin/main"),
         "head": git(root, "rev-parse", "HEAD")},
        root, repo, selector,
    )


def sync_issue_spec_from_body(root: Path, repo: str | None, issue: dict, *,
                              allow_materialize: bool = True) -> dict | None:
    body = issue.get("body")
    if not isinstance(body, str):
        return None
    claims = verified_issue_spec_claims(issue, repo) if repo else (None, None)
    if claims is None:
        fail("Issue has conflicting work-item identities")
    named, linked = claims
    number = issue.get("number")
    if type(number) is not int or number <= 0:
        return None
    slug = linked or named or str(number)
    _, parsed = parse_issue_spec_body(body, max_lines=MAX_SPEC_LINES)
    if parsed is None:
        return {"exists": False, "issue": number, "slug": slug}
    metadata, raw = parsed["metadata"], parsed["raw"]
    if metadata["state"] == "approved":
        if run(["git", "merge-base", "--is-ancestor", metadata["base"], "HEAD"],
               root, check=False).returncode != 0:
            fail(
                f"Issue #{number} approved Implementation Spec base {metadata['base']} "
                "is not an ancestor of current HEAD; reconcile before continuing"
            )
    path = root / ".project-forge" / f"spec-{slug}.md"
    refuse_symlink_components(root, path)
    local = portable_local_bytes(path)
    relative = path.relative_to(root).as_posix()
    if local == raw:
        local_status = "matching"
    elif local is not None:
        if metadata["state"] == "approved":
            fail(f"Local spec {relative} conflicts with Issue #{number} Implementation Spec; reconcile or re-save explicitly")
        local_status = "local-differs-from-draft"
    elif allow_materialize and metadata["state"] == "approved":
        ignored = run(["git", "check-ignore", "--quiet", "--", relative], root, check=False).returncode == 0
        if ignored:
            require_untracked_spec(root, relative)
            path.parent.mkdir(exist_ok=True)
            refuse_symlink_components(root, path)
            try:
                with path.open("xb") as stream:
                    stream.write(raw)
            except FileExistsError as exc:
                raise ValueError(f"Local spec appeared while materializing Issue #{number}; recheck it") from exc
            local_status = "materialized"
        else:
            local_status = "missing-unignored"
    else:
        local_status = "missing"
    return {
        "exists": True,
        "issue": number,
        "slug": slug,
        "state": metadata["state"],
        "base": metadata["base"],
        "risk": metadata["risk"],
        "sha256": metadata["sha256"],
        "localStatus": local_status,
        "path": relative,
    }


def resolve_work_item_with_raw_issues(
    root: Path, selector: str | None, source: str,
) -> tuple[dict, list[dict]]:
    if selector is None:
        return {"selector": None, "local": [], "issues": []}, []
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
    }, issues


def resolve_work_item(root: Path, selector: str | None, source: str) -> dict:
    summary, _ = resolve_work_item_with_raw_issues(root, selector, source)
    return summary


def doc_impact_hints(root: Path) -> list[dict]:
    root = root.resolve()
    hints = []
    data_doc = root / "docs/architecture/DATA.md"
    refuse_symlink_components(root, data_doc)
    has_data_doc = data_doc.is_file()
    if has_data_doc:
        hints.append({
            "path": "docs/architecture/DATA.md",
            "kind": "permanent-doc",
            "when": "SQLite, schema, migration, DbContext, or store contract changes",
            "guidance": (
                "Declare docs/architecture/DATA.md in Permanent Docs Impact: and "
                "include it in ship --allow-path when persistence contracts change."
            ),
        })
    return hints


def preflight(root: Path, selector: str | None = None,
              spec_path: str | None = None) -> dict:
    root = root.resolve()
    source = workspace_source(root)
    state = git_state(root)
    git_origin = origin_repository(root)
    work_item, raw_issues = resolve_work_item_with_raw_issues(root, selector, source)
    issue_spec = None
    if spec_path is None and len(raw_issues) == 1:
        issue_spec = sync_issue_spec_from_body(root, git_origin, raw_issues[0])
    selected_spec, active_specs = select_spec(root, selector, spec_path)
    spec = spec_status(root, selected_spec)
    checks = baseline_checks(root)
    result = {
        "repo": git_origin,
        "branch": state["branch"],
        "head": state["head"],
        "hasChanges": state["hasChanges"],
        "spec": spec,
        "activeSpecs": active_specs,
        "workspaceSource": source,
        "workItem": work_item,
        "baselineChecks": checks,
        "declaredCommands": declared_commands(root),
        "docImpactHints": doc_impact_hints(root),
        "sessionWarning": session_warning(root),
    }
    if issue_spec is not None:
        result["issueSpec"] = issue_spec
    return result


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


def scoped_changed_paths(root: Path, allowed: list[str]) -> dict[str, list[str]]:
    changed = changed_paths(root)
    allowed_untracked = set(changed["untracked"]) & set(allowed)
    return {
        "staged": changed["staged"],
        "unstaged": changed["unstaged"],
        "untracked": sorted(allowed_untracked),
    }


def is_valid_main_sync_merge(root: Path, merge_commit: str, base: str) -> bool:
    parts = git(root, "rev-list", "--parents", "-n", "1", merge_commit, check=False).split()
    if len(parts) != 3 or parts[0] != merge_commit:
        return False
    return is_ancestor_commit(root, parts[2], base)


def commits_in_range(
    root: Path, base: str, head: str, *, allow_main_sync_merge: bool = True,
) -> list[str]:
    merges = [line for line in git(root, "rev-list", "--merges", base + ".." + head).splitlines() if line]
    if merges:
        if not allow_main_sync_merge or any(
            not is_valid_main_sync_merge(root, merge_commit, base)
            for merge_commit in merges
        ):
            fail("Merge commits are not permitted in the delivery range")
        return [line for line in git(root, "rev-list", "--no-merges", base + ".." + head).splitlines() if line]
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


def validate_standalone_package_baselines(root: Path) -> list[dict]:
    root = root.resolve()
    filenames = {
        "core": "CORE_BASELINE.json", "deployment": "DEPLOYMENT_BASELINE.json",
        "authentication": "AUTHENTICATION_BASELINE.json", "feedback": "FEEDBACK_BASELINE.json",
        "release-notes": "RELEASE_NOTES_BASELINE.json",
    }

    def read_baseline(relative: str) -> dict:
        path = root / relative
        refuse_symlink_components(root, path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Managed baseline is unavailable or invalid: " + relative) from exc
        if not isinstance(data, dict):
            fail("Managed baseline is invalid: " + relative)
        return data

    project = read_baseline("PROJECT_FORGE_BASELINE.json")
    components = project.get("components")
    if (project.get("schemaVersion") != 2 or project.get("package") != "@mriekki/project-forge"
            or not VERSION_RE.fullmatch(str(project.get("version", "")))
            or not re.fullmatch(r"[a-z0-9-]{1,100}", str(project.get("profile", "")))
            or not isinstance(components, dict) or "core" not in components
            or set(components) - set(filenames)):
        fail("Standalone Project Forge baseline identity is invalid")
    seen: set[str] = set()
    for component, recorded in components.items():
        baseline = read_baseline(filenames[component])
        if (not isinstance(recorded, dict) or baseline.get("schemaVersion") != 2
                or baseline.get("component") != component
                or not SHA_RE.fullmatch(str(recorded.get("revision", "")))
                or not isinstance(recorded.get("distribution"), str) or not recorded["distribution"]
                or any(baseline.get(key) != recorded.get(key)
                       for key in ("revision", "distribution", "version"))
                or (component == "core" and not isinstance(recorded.get("version"), str))):
            fail("Standalone component baseline identity differs: " + component)
        rows = baseline.get("managedPaths")
        if not isinstance(rows, list) or not rows:
            fail("Standalone component has no managed paths: " + component)
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                fail("Standalone component managed path is invalid: " + component)
            relative = safe_relative(row["path"])
            digest = row.get("sha256")
            if relative in seen or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                fail("Standalone component managed path or digest is invalid: " + relative)
            seen.add(relative)
            path = root / relative
            refuse_symlink_components(root, path)
            if not path.is_file() or sha256_file(path) != digest:
                fail("Standalone managed file is missing or differs: " + relative)
    return [{"path": "PROJECT_FORGE_BASELINE.json", "exitCode": 0,
             "outputTail": f"PASS standalone managed baselines ({len(seen)} files)"}]


def validate_baselines(root: Path, *, allow_standalone: bool = False) -> list[dict]:
    managed = root / "tools/project-forge-package/check-managed-baselines.py"
    bootstrap = root / "PROJECT_BOOTSTRAP.json"
    if (allow_standalone and not managed.exists() and not managed.is_symlink()
            and not bootstrap.exists() and not bootstrap.is_symlink()):
        return validate_standalone_package_baselines(root)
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
    working = scoped_changed_paths(root, allowed)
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
                         allowed: list[str], *,
                         allow_main_sync_merge: bool = True) -> dict:
    commits = commits_in_range(
        root, base, head, allow_main_sync_merge=allow_main_sync_merge,
    )
    diff_paths = [
        safe_relative(p)
        for p in nul_paths(git(root, "diff", "--name-only", "--no-renames", "-z", base, head))
    ]
    outside = set(diff_paths) - set(allowed)
    if outside:
        fail("Paths outside the approved allow-list: " + ", ".join(sorted(outside)))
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
        *allowed,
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


def subprocess_bytes(root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=root,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        input=input_bytes, capture_output=True, check=False, timeout=30,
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


def _session_store_module(root: Path):
    source = SOURCE_ROOT / "tools/copilot_usage/session_store.py"
    consumer = root / "tools/project-forge-copilot-usage/session_store.py"
    path = source if source.is_file() and not source.is_symlink() else consumer
    if path.is_symlink() or not path.is_file():
        fail("Session-store reader is unavailable")
    if path == consumer and not path.resolve().is_relative_to(root.resolve()):
        fail("Session-store reader is outside the selected workspace")
    spec = importlib.util.spec_from_file_location("project_forge_session_store", path)
    if spec is None or spec.loader is None:
        fail("Session-store reader is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def session_warning(root: Path) -> dict:
    try:
        return _session_store_module(root).session_warning(
            root, load_registry(root), latest_session_only=False,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable"}


def open_issue_matches(root: Path, selector: str | None, *, strict: bool = False) -> list[dict]:
    if selector is None:
        return []
    identifier, number = normalize_work_item(selector)
    return matching_issues(root, identifier, number, open_only=True, strict=strict)


CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)(?:\s*:\s*|\s+)"
    r"(?:(?P<reference_repo>[\w.-]+/[\w.-]+)?#(?P<reference_number>\d+)"
    r"|https?://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_number>\d+))\b",
    re.I,
)


CLOSING_CONTINUATION_RE = re.compile(
    r"\s*(?:,|&|\band\b)\s*"
    r"(?:(?P<reference_repo>[\w.-]+/[\w.-]+)?#(?P<reference_number>\d+)"
    r"|https?://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_number>\d+))\b",
    re.I,
)


ISSUE_REFERENCE_RE = re.compile(
    r"(?:(?P<qualified_repo>[\w.-]+/[\w.-]+)#(?P<qualified_number>\d+)"
    r"|https?://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_number>\d+)"
    r"|(?<![\w/])#(?P<number>\d+))",
    re.I,
)


def _closing_match_target(match: re.Match[str]) -> tuple[str | None, int]:
    repository = match.group("reference_repo") or match.group("url_repo")
    number = match.group("reference_number") or match.group("url_number")
    return repository, int(number)


def closing_keyword_clauses(
    text: str,
) -> list[tuple[str, list[tuple[str | None, int]]]]:
    clauses = []
    position = 0
    while (match := CLOSING_RE.search(text, position)) is not None:
        targets = [_closing_match_target(match)]
        end = match.end()
        while (continuation := CLOSING_CONTINUATION_RE.match(text, end)) is not None:
            targets.append(_closing_match_target(continuation))
            end = continuation.end()
        clauses.append((text[match.start():end], targets))
        position = end
    return clauses


def closing_issue_references(text: str) -> list[tuple[str | None, int]]:
    return [
        target
        for _, targets in closing_keyword_clauses(text)
        for target in targets
    ]


def issue_references(text: str) -> list[tuple[str | None, int]]:
    references = []
    for match in ISSUE_REFERENCE_RE.finditer(text):
        repository = match.group("qualified_repo") or match.group("url_repo")
        number = (
            match.group("qualified_number")
            or match.group("url_number")
            or match.group("number")
        )
        references.append((repository, int(number)))
    return references


def verify_remote_base(root: Path, base: str) -> str:
    ref = git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if not ref.startswith("refs/remotes/origin/"):
        fail("Remote default branch is unavailable")
    default_branch = ref.removeprefix("refs/remotes/origin/")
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
    matched_number = None
    diagnostic = None
    if len(issues) == 1:
        matched_number = int(issues[0]["number"])
    else:
        diagnostic = "No unique open Issue matched; automatic closing reference omitted"
    close_number = matched_number if close_issue else None
    validate_closing_text(title, repo, close_number)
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
        existing_text = f"{current.get('title') or ''}\n{current.get('body') or ''}"
        validate_closing_text(existing_text, repo, close_number)
        return {"number": current.get("number"), "url": current.get("url"),
                "closeIssue": close_number, "diagnostic": diagnostic}
    if close_number is not None:
        body = f"Closes #{close_number}\n\nValidated at `{head}`. Review and merge remain subject to project policy."
    elif matched_number is not None:
        body = f"Refs #{matched_number}\n\nValidated at `{head}`. Review and merge remain subject to project policy."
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


DELIVERY_STATES = (
    "IDLE", "AWAITING_REVIEW", "NEEDS_REBASE", "NEEDS_PR", "PR_NEEDS_PUSH",
    "PR_CHECKS_PENDING", "PR_CHECKS_FAILED", "PR_READY_TO_MERGE",
    "POST_MERGE_CLEANUP", "MISSING_EVIDENCE", "COMPLETE",
)
ORCHESTRATE_PHASES = (
    "prepare-pr", "push-pr", "watch-ci", "rerun-ci",
    "merge-and-cleanup", "merge-only", "cleanup", "cleanup-merged", "rebase",
    "accept-risk",
)
PR_VIEW_FIELDS = (
    "number,url,state,isCrossRepository,baseRefName,baseRefOid,headRefName,"
    "headRefOid,mergedAt,mergeCommit,title,body,closingIssuesReferences"
)
GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+\Z")


def delivery_payload(state: str, receipt: dict | None = None,
                     pr: dict | None = None, *, checks: list[dict] | None = None,
                     completed: list[str] | None = None, failed: str | None = None,
                     error: str | None = None, next_action: str = "") -> dict:
    subject = None
    if receipt is not None:
        subject = {
            "repo": receipt["repo"], "workItem": receipt["subject"],
            "branch": receipt["branch"], "base": receipt["base"],
            "head": receipt["head"],
            "pr": ({"number": pr.get("number"), "url": pr.get("url")}
                   if pr else None),
        }
    return {
        "state": state, "subject": subject,
        "completedSteps": completed or [], "failedStep": failed,
        "error": error, "recoverable": state != "COMPLETE",
        "nextAction": next_action, "requiredChecks": checks or [],
    }


def missing_spec_evidence_payload(receipt: dict, pr: dict | None) -> dict:
    return delivery_payload(
        "MISSING_EVIDENCE", receipt, pr,
        next_action=(
            "The receipt-bound spec archive is missing; historical evidence is unavailable. "
            "Do not treat this delivery as complete."
        ),
    )


class GitHubObservationFailed(ValueError):
    """Failed GitHub read carrying a bounded class, never the raw CLI output."""

    def __init__(self, message: str, returncode: int, detail: str):
        super().__init__(message)
        self.classification = github_failure_class(returncode, detail)


def github_failure_class(returncode: int, detail: str) -> str:
    # Rate limits arrive as 403, so recognize them before denial.
    if re.search(r"rate limit|HTTP (?:429|50[0234])\b|error connecting to|connection (?:reset|refused)"
                 r"|TLS handshake timeout|i/o timeout", detail, re.I):
        return "transient-observation"
    # gh exits 4 when authentication is required.
    if returncode == 4 or re.search(r"HTTP 40[13]\b|Resource not accessible by|Bad credentials", detail, re.I):
        return "policy-denied"
    return "observation-unavailable"


def gh_json(root: Path, repo: str, args: list[str], *,
            accepted_codes: tuple[int, ...] = (0,)) -> object:
    if shutil.which("gh") is None:
        fail("GitHub CLI is unavailable")
    try:
        command = ["gh", *args]
        if not args or args[0] != "api":
            command.extend(["--repo", repo])
        result = run(command, root,
                     timeout=45, check=False)
    except ValueError as exc:
        raise ValueError("GitHub observation failed") from exc
    if result.returncode not in accepted_codes:
        raise GitHubObservationFailed("GitHub observation failed", result.returncode, result.stderr or "")
    if (not result.stdout.strip()
            and args[:2] == ["pr", "checks"]
            and result.returncode == 1
            and re.search(r"no (?:required )?checks reported", result.stderr or "", re.I)):
        return []
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub returned invalid observation data") from exc


def gh_api_response(root: Path, endpoint: str) -> tuple[int, object | None]:
    if shutil.which("gh") is None:
        fail("GitHub CLI is unavailable")
    try:
        result = run(
            ["gh", "api", endpoint, "--include"], root,
            timeout=45, check=False,
        )
    except ValueError as exc:
        raise ValueError("GitHub policy observation failed") from exc
    status_lines = list(re.finditer(
        r"(?m)^HTTP/\S+\s+(\d{3})[^\r\n]*\r?\n", result.stdout,
    ))
    if not status_lines:
        if result.returncode:
            raise GitHubObservationFailed(
                "GitHub policy observation failed", result.returncode, result.stderr or "")
        fail("GitHub policy response status is unavailable")
    status_line = status_lines[-1]
    status = int(status_line.group(1))
    if status == 404:
        return status, None
    remainder = result.stdout[status_line.end():]
    separator = re.search(r"\r?\n\r?\n", remainder)
    body_text = remainder[separator.end():] if separator is not None else ""
    if status == 403 and separator is not None:
        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError:
            payload = None
        if (isinstance(payload, dict)
                and "Upgrade to GitHub Pro or make this repository public to enable this feature"
                in str(payload.get("message") or "")):
            return 404, None
    if result.returncode or status != 200:
        raise GitHubObservationFailed(
            "GitHub policy observation failed", result.returncode,
            f"HTTP {status} {body_text}\n{result.stderr or ''}")
    if separator is None:
        fail("GitHub policy response body is unavailable")
    try:
        return status, json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub policy response is invalid") from exc


ISSUE_SPEC_START = "project-forge-spec:start"
ISSUE_SPEC_END = "project-forge-spec:end"
ISSUE_SPEC_HEADING = "## Implementation Spec"
PORTABLE_POINTER = "project-forge-portable-spec"
PORTABLE_LIMIT = 60_000
ISSUE_BODY_LIMIT = 65_000
ISSUE_SPEC_HELP = """Manage the Implementation Spec section on the canonical private GitHub Issue.
Requirements stay at the top of the Issue body; the delimited ## Implementation Spec
section lives at the bottom with zero manual GitHub edits or comment pointers.

1. Draft or show the bounded spec in chat. After explicit human approval in chat,
   run `spec save` with `--state approved` (use `--state draft` only for an
   unapproved draft). The CLI validates secret/privacy rules, line limits, Risk,
   Permanent Docs Impact and Ticket Coverage, updates only the Issue's
   `## Implementation Spec` section, verifies readback, and syncs the gitignored
   local `.project-forge/spec-<slug>.md` cache.
2. Run `spec show` (or `preflight`) to read the Issue's `## Implementation Spec`.
   With `--sync` (and automatically during `preflight` when `state` is `approved`),
   missing `.project-forge/spec-<slug>.md` is materialized locally while conflicting
   local edits fail closed. `local-docs` projects stay offline."""

ISSUE_SPEC_BLOCK_RE = re.compile(
    r"(?:\A|(?P<before>[\s\S]*?)\n\n---\n\n)"
    r"<!-- project-forge-spec:start (?P<meta>[^\n]+?) -->\n"
    r"## Implementation Spec\n\n"
    r"(?P<content>[\s\S]+?)\n"
    r"<!-- project-forge-spec:end -->\n*\Z"
)


def portable_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def portable_record(text: str, label: str) -> dict:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed {label}") from exc
    if not isinstance(value, dict) or portable_json(value) != text:
        fail(f"Noncanonical or ambiguous {label}")
    return value


def portable_markdown(raw: bytes, max_lines: int) -> tuple[bytes, str]:
    if len(raw) > PORTABLE_LIMIT:
        fail("Implementation spec exceeds the payload limit")
    scan_blob("implementation spec", raw)
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
    if not text.strip():
        fail("Implementation spec must not be empty")
    if len(text.splitlines()) > max_lines:
        fail(f"Implementation spec exceeds the {max_lines}-line planning limit")
    parse_permanent_docs_impact(text, [])
    risks = re.findall(r"(?im)^Risk:[ \t]*(LIGHT|STANDARD|ELEVATED)[ \t]*$", text)
    if len(risks) != 1 or len(re.findall(r"(?im)^Risk:", text)) != 1:
        fail("Implementation spec must declare exactly one valid Risk line")
    if "## Ticket Coverage" not in text.splitlines():
        fail("Implementation spec must include Ticket Coverage")
    return text.encode("utf-8"), risks[0].upper()


def strip_legacy_portable_pointer(body: str) -> str:
    separator = f"\n\n<!-- {PORTABLE_POINTER}:v1 "
    markers = re.findall(rf"<!--\s*{PORTABLE_POINTER}\b", body, re.I)
    if not markers:
        return body
    before, found, tail = body.partition(separator)
    if not found or len(markers) != 1 or not tail.rstrip("\n").endswith(" -->") or "\n" in tail.rstrip("\n"):
        fail("Malformed legacy portable spec pointer; repair the Issue body")
    return before


def parse_issue_spec_body(
    body: str, *, max_lines: int = MAX_SPEC_LINES, allow_strip_legacy: bool = False,
) -> tuple[str, dict | None]:
    has_legacy = bool(re.search(rf"<!--\s*{PORTABLE_POINTER}\b", body, re.I))
    if has_legacy and not allow_strip_legacy:
        fail("Legacy v1 portable spec pointer detected; migrate the Issue spec with 'spec save'")
    cleaned = strip_legacy_portable_pointer(body) if has_legacy else body
    start_markers = re.findall(r"(?m)^<!--\s*project-forge-spec:start\b", cleaned, re.I)
    end_markers = re.findall(r"(?m)^<!--\s*project-forge-spec:end\b", cleaned, re.I)
    any_markers = re.findall(r"(?m)^<!--\s*project-forge-spec:", cleaned, re.I)
    if not any_markers:
        return cleaned, None
    if len(start_markers) != 1 or len(end_markers) != 1 or len(any_markers) != 2:
        fail("Malformed or duplicate Implementation Spec markers in Issue body")
    match = ISSUE_SPEC_BLOCK_RE.fullmatch(cleaned)
    if match is None:
        fail("Malformed Implementation Spec section in Issue body")
    metadata = portable_record(match.group("meta"), "Issue spec metadata")
    content = match.group("content")
    if content.endswith("\n"):
        fail("Noncanonical trailing blank lines in Implementation Spec section")
    raw_candidate = (content + "\n").encode("utf-8")
    raw, risk = portable_markdown(raw_candidate, max_lines)
    base, state = metadata.get("base"), metadata.get("state")
    if (set(metadata) != {"base", "risk", "sha256", "state"}
            or state not in {"draft", "approved"}
            or not isinstance(base, str) or not SHA_RE.fullmatch(base)
            or raw != raw_candidate
            or metadata["sha256"] != sha256(raw)
            or metadata["risk"] != risk):
        fail("Issue Implementation Spec metadata or digest does not match content")
    return match.group("before") or "", {
        "metadata": metadata,
        "raw": raw,
        "specText": raw.decode("utf-8"),
    }


def render_issue_spec_body(requirements_body: str, metadata: dict, raw: bytes) -> str:
    section = (
        f"<!-- {ISSUE_SPEC_START} {portable_json(metadata)} -->\n"
        f"{ISSUE_SPEC_HEADING}\n\n"
        f"{raw.decode('utf-8')}"
        f"<!-- {ISSUE_SPEC_END} -->"
    )
    trimmed = requirements_body.rstrip("\n")
    return f"{trimmed}\n\n---\n\n{section}" if trimmed.strip() else section


def portable_github(root: Path, repo: str, suffix: str = "",
                    *, extra_args: list[str] | None = None) -> dict:
    cmd = ["api", "--hostname", "github.com", *(extra_args or []), f"repos/{repo}{suffix}"]
    result = gh_json(root, repo, cmd)
    if not isinstance(result, dict):
        fail("Issue spec GitHub evidence is malformed or unavailable")
    return result


def resolve_spec_issue_number(root: Path, selector: str | int, repo: str,
                              source_repo: str | None) -> int:
    if type(selector) is int:
        if not 0 < selector < 2**31:
            fail("Issue number must be positive")
        return selector
    raw_sel = str(selector).strip()
    if re.fullmatch(r"[1-9][0-9]*", raw_sel):
        number = int(raw_sel)
        if not 0 < number < 2**31:
            fail("Issue number must be positive")
        return number
    if source_repo is not None:
        fail("Source spec commands require a numeric --issue")
    identifier, issue_num = normalize_work_item(raw_sel)
    issues = matching_issues(root, identifier, issue_num, strict=True)
    if len(issues) != 1 or type(issues[0].get("number")) is not int:
        fail(f"Could not uniquely resolve open GitHub Issue for {raw_sel!r}")
    return issues[0]["number"]


def portable_issue(root: Path, selector: str | int,
                   source_repo: str | None) -> tuple[dict, str, str]:
    if source_repo is None and workspace_source(root) == "local-docs":
        fail("GitHub Issue specs require a GitHub-tracked work item; use the local-docs workflow")
    repo = github_repository(root)
    if not GITHUB_REPO_RE.fullmatch(repo) or (
        source_repo is not None and repo.casefold() != source_repo.casefold()
    ):
        fail("Issue spec requires the canonical GitHub origin")
    repository = portable_github(root, repo)
    permissions, canonical = repository.get("permissions"), repository.get("full_name")
    default_branch = repository.get("default_branch")
    if (not isinstance(canonical, str) or canonical.casefold() != repo.casefold()
            or repository.get("visibility") != "private" or repository.get("private") is not True
            or not isinstance(default_branch, str) or not default_branch
            or not isinstance(permissions, dict) or permissions.get("pull") is not True):
        fail("Issue spec requires authorized access to the canonical private repository")
    number = resolve_spec_issue_number(root, selector, canonical, source_repo)
    issue = portable_github(root, canonical, f"/issues/{number}")
    body = issue.get("body")
    if (issue.get("number") != number or issue.get("state") != "open"
            or issue.get("html_url") != f"https://github.com/{canonical}/issues/{number}"
            or "pull_request" in issue or (body is not None and not isinstance(body, str))):
        fail("Issue identity or open state could not be verified")
    claims = verified_issue_spec_claims(issue, canonical)
    if claims is None:
        fail("Issue has conflicting work-item identities")
    named, linked = claims
    if named and not has_explicit_issue_association(root, canonical, issue, named):
        fail("Issue lacks an explicit verified work-item association")
    slug = linked or named or str(number)
    if slug != str(number) and not WORK_ITEM_RE.fullmatch(slug):
        fail("Issue has an invalid work-item slug")
    return {"repo": canonical, "issue": number, "slug": slug}, body or "", default_branch


def portable_spec_path(root: Path, identity: dict) -> Path:
    path = root / ".project-forge" / f"spec-{identity['slug']}.md"
    refuse_symlink_components(root, path)
    aliases = {path.name.casefold(), f"spec-{identity['issue']}.md".casefold()}
    if path.parent.is_dir() and any(
        entry.name.casefold() in aliases and entry.name != path.name
        for entry in path.parent.iterdir()
    ):
        fail("Conflicting local ticket spec aliases; reconcile them before continuing")
    relative = path.relative_to(root).as_posix()
    require_untracked_spec(root, relative)
    if run(["git", "check-ignore", "--quiet", "--", relative], root, check=False).returncode != 0:
        fail(f"Local spec cache path must be Git-ignored: {relative}")
    return path


def portable_local_bytes(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        fail("Spec path must be a regular file, not a symlink or special file")
    with path.open("rb") as stream:
        return stream.read(PORTABLE_LIMIT + 1)


def verify_portable_base(root: Path, base: str, default_branch: str) -> None:
    if git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False) != (
        f"refs/remotes/origin/{default_branch}"
    ):
        fail("Refresh the tracked origin default branch before verifying the spec base")
    verify_remote_base(root, base)


def resolve_default_spec_base(root: Path, explicit_base: str | None, default_branch: str) -> str:
    if explicit_base is not None:
        if not SHA_RE.fullmatch(explicit_base):
            fail("Spec requires a 40-character base SHA")
        verify_portable_base(root, explicit_base, default_branch)
        return explicit_base
    origin_ref = f"refs/remotes/origin/{default_branch}"
    resolved = git(root, "rev-parse", "--verify", f"{origin_ref}^{{commit}}", check=False)
    if not SHA_RE.fullmatch(resolved):
        fail(f"Unable to resolve {origin_ref}; pass --base <40-char-sha> or fetch origin")
    verify_portable_base(root, resolved, default_branch)
    return resolved


def write_local_spec_cache(root: Path, path: Path, raw: bytes, *,
                           allowed_existing: set[bytes] | None = None) -> str:
    local = portable_local_bytes(path)
    if local == raw:
        return "matching"
    if local is not None and (allowed_existing is None or local not in allowed_existing):
        fail(f"Local spec {path.relative_to(root).as_posix()} conflicts with Issue spec; reconcile or pass --file explicitly")
    path.parent.mkdir(exist_ok=True)
    refuse_symlink_components(root, path)
    if local is None:
        try:
            with path.open("xb") as stream:
                stream.write(raw)
        except FileExistsError as exc:
            raise ValueError("Local spec appeared concurrently; recheck it") from exc
        return "materialized"
    temp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with temp_path.open("xb") as stream:
            stream.write(raw)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return "updated"


def run_issue_spec(root: Path, args: argparse.Namespace, *,
                   source_repo: str | None = None,
                   stdin_bytes: bytes | None = None) -> dict:
    selector = args.issue if source_repo is not None else args.id
    identity, issue_body, default_branch = portable_issue(root, selector, source_repo)
    mode = args.spec_action
    path = portable_spec_path(root, identity)
    relative = path.relative_to(root).as_posix()

    if mode == "show":
        requirements_body, parsed = parse_issue_spec_body(issue_body, max_lines=MAX_SPEC_LINES)
        if parsed is None:
            if getattr(args, "require_approved", False) or getattr(args, "sync", False):
                fail(f"Issue #{identity['issue']} does not contain an Implementation Spec section")
            local = portable_local_bytes(path)
            return {
                **identity,
                "exists": False,
                "state": None,
                "base": None,
                "risk": None,
                "sha256": None,
                "specText": None,
                "localStatus": "present-local-only" if local is not None else "missing",
                "path": relative,
            }
        metadata, raw = parsed["metadata"], parsed["raw"]
        if getattr(args, "require_approved", False):
            if metadata["state"] != "approved":
                fail(f"Issue #{identity['issue']} Implementation Spec is {metadata['state']!r}, not 'approved'")
            verify_portable_base(root, metadata["base"], default_branch)
            if run(["git", "merge-base", "--is-ancestor", metadata["base"], "HEAD"],
                   root, check=False).returncode != 0:
                fail("Approved Issue spec base is not an ancestor of current HEAD; reconcile before continuing")
        local = portable_local_bytes(path)
        if getattr(args, "sync", False):
            if getattr(args, "require_approved", False) or metadata["state"] == "approved":
                local_status = write_local_spec_cache(root, path, raw)
            elif local is None:
                local_status = "missing"
            elif local == raw:
                local_status = "matching"
            else:
                fail(f"Local spec {relative} conflicts with Issue #{identity['issue']} draft spec")
        else:
            if local is None:
                local_status = "missing"
            elif local == raw:
                local_status = "matching"
            else:
                fail(f"Local spec {relative} conflicts with Issue #{identity['issue']} Implementation Spec")
        return {
            **identity,
            "exists": True,
            "state": metadata["state"],
            "base": metadata["base"],
            "risk": metadata["risk"],
            "sha256": metadata["sha256"],
            "specText": parsed["specText"],
            "requirementsSha256": sha256(requirements_body.encode("utf-8")),
            "localStatus": local_status,
            "path": relative,
            "approvalGate": "conversational-and-pr-merge",
        }

    # mode == "save"
    max_lines = MAX_SPEC_LINES if source_repo else 60
    base = resolve_default_spec_base(root, getattr(args, "base", None), default_branch)
    allowed_existing: set[bytes] = set()
    if getattr(args, "stdin", False):
        source_bytes = sys.stdin.buffer.read(PORTABLE_LIMIT + 1) if stdin_bytes is None else stdin_bytes
    elif getattr(args, "file", None):
        explicit_rel = safe_relative(args.file)
        explicit_path = root / explicit_rel
        refuse_symlink_components(root, explicit_path)
        source_bytes = portable_local_bytes(explicit_path)
        if source_bytes is None:
            fail(f"Spec input file does not exist: {explicit_rel}")
        if explicit_path.resolve() == path.resolve():
            allowed_existing.add(source_bytes)
    else:
        source_bytes = portable_local_bytes(path)
        if source_bytes is None:
            fail(f"Provide --file/--stdin or write {relative} before running spec save")
        allowed_existing.add(source_bytes)

    raw, risk = portable_markdown(source_bytes, max_lines)
    requirements_body, existing = parse_issue_spec_body(
        issue_body, max_lines=MAX_SPEC_LINES, allow_strip_legacy=True,
    )
    if existing is not None:
        allowed_existing.add(existing["raw"])
    metadata = {
        "base": base,
        "risk": risk,
        "sha256": sha256(raw),
        "state": args.state,
    }
    rendered_body = render_issue_spec_body(requirements_body, metadata, raw)
    encoded_body = rendered_body.encode("utf-8")
    if len(encoded_body) > ISSUE_BODY_LIMIT:
        fail("Combined Issue description and Implementation Spec exceed GitHub's body limit")
    scan_blob("Issue body with Implementation Spec", encoded_body)

    updated = False
    if rendered_body != issue_body:
        patched = portable_github(
            root, identity["repo"], f"/issues/{identity['issue']}",
            extra_args=["--method", "PATCH", "-f", f"body={rendered_body}"],
        )
        if patched.get("body") != rendered_body:
            fail("Issue body readback after saving Implementation Spec did not match expected bytes")
        updated = True
        verify_requirements, verify_parsed = parse_issue_spec_body(
            patched["body"], max_lines=MAX_SPEC_LINES,
        )
        if (verify_requirements != requirements_body
                or verify_parsed is None
                or verify_parsed["raw"] != raw
                or verify_parsed["metadata"] != metadata):
            fail("Saved Implementation Spec verification failed after readback")

    local_status = write_local_spec_cache(
        root, path, raw, allowed_existing=allowed_existing,
    )
    status_sync = _sync_open_issue_status(
        root, identity["repo"], str(identity["issue"]), "Todo",
    )
    return {
        **identity,
        "updated": updated,
        "state": metadata["state"],
        "base": base,
        "risk": risk,
        "sha256": metadata["sha256"],
        "localStatus": local_status,
        "path": relative,
        "issueUrl": f"https://github.com/{identity['repo']}/issues/{identity['issue']}",
        "statusSync": status_sync,
        "approvalGate": "conversational-and-pr-merge",
    }


def add_issue_spec_parser(commands, *, source: bool = False) -> None:
    parser = commands.add_parser(
        "spec", help="Show or save the Issue-body Implementation Spec",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=ISSUE_SPEC_HELP,
    )
    modes = parser.add_subparsers(dest="spec_action", required=True)
    for mode in ("show", "save"):
        action = modes.add_parser(mode)
        if source:
            action.add_argument("--issue", type=int, required=True)
        else:
            action.add_argument("id")
            action.add_argument("--root", type=Path, default=Path.cwd())
        if mode == "show":
            action.add_argument("--sync", action="store_true")
            action.add_argument("--require-approved", action="store_true")
        else:
            action.add_argument("--state", choices=("draft", "approved"), required=True)
            action.add_argument("--base")
            source_group = action.add_mutually_exclusive_group()
            source_group.add_argument("--file")
            source_group.add_argument("--stdin", action="store_true")


def branch_protection(root: Path, repo: str) -> dict | None:
    status, result = gh_api_response(
        root, f"repos/{repo}/branches/main/protection",
    )
    if status == 404:
        return None
    if status != 200 or not isinstance(result, dict):
        fail("Legacy branch-protection policy is unknown")
    return result


def applicable_rulesets(root: Path, repo: str) -> list[dict]:
    try:
        summaries = gh_json(
            root, repo, ["api", f"repos/{repo}/rulesets?per_page=100"],
        )
    except ValueError:
        status, _ = gh_api_response(root, f"repos/{repo}/rulesets?per_page=100")
        if status == 404:
            return []
        raise
    if not isinstance(summaries, list) or len(summaries) >= 100:
        fail("Repository ruleset policy could not be determined")
    selected = []
    for summary in summaries:
        if not isinstance(summary, dict):
            fail("Repository ruleset policy could not be determined")
        enforcement = summary.get("enforcement")
        ruleset_id = summary.get("id")
        target = summary.get("target")
        if (enforcement not in {"active", "evaluate", "disabled"}
                or type(ruleset_id) is not int or ruleset_id < 1
                or target not in {"branch", "tag"}):
            fail("Repository ruleset policy could not be determined")
        if enforcement == "disabled" or target != "branch":
            continue
        if not ruleset_applies(summary, "main"):
            continue
        detail = gh_json(
            root, repo, ["api", f"repos/{repo}/rulesets/{ruleset_id}"],
        )
        if (not isinstance(detail, dict) or detail.get("id") != ruleset_id
                or detail.get("target") != "branch"
                or detail.get("enforcement") not in {"active", "evaluate", "disabled"}):
            fail("Repository ruleset policy could not be determined")
        if detail.get("enforcement") != "disabled" and ruleset_applies(detail, "main"):
            selected.append(detail)
    return selected


def required_check_contexts(root: Path, repo: str) -> set[str]:
    contexts = set()
    protection = branch_protection(root, repo)
    if protection is not None:
        status_checks = protection.get("required_status_checks")
        if status_checks is not None:
            if not isinstance(status_checks, dict):
                fail("Legacy required-check policy is unknown")
            for key in ("contexts", "checks"):
                entries = status_checks.get(key, [])
                if not isinstance(entries, list):
                    fail("Legacy required-check policy is unknown")
                for entry in entries:
                    name = entry.get("context") if isinstance(entry, dict) else entry
                    if not isinstance(name, str) or not name:
                        fail("Legacy required-check policy is unknown")
                    contexts.add(name)
    for ruleset in applicable_rulesets(root, repo):
        rules = ruleset.get("rules")
        if not isinstance(rules, list):
            fail("Repository required-check policy is unknown")
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get("type"), str):
                fail("Repository required-check policy is unknown")
            if rule["type"] not in RULESET_RULE_TYPES or rule["type"] == "workflows":
                fail("Repository required-check policy cannot be mapped to check contexts")
            if rule["type"] != "required_status_checks":
                continue
            parameters = rule.get("parameters")
            required = parameters.get("required_status_checks") if isinstance(parameters, dict) else None
            if not isinstance(required, list):
                fail("Repository required-check policy is unknown")
            for entry in required:
                context = entry.get("context") if isinstance(entry, dict) else None
                if not isinstance(context, str) or not context:
                    fail("Repository required-check policy is unknown")
                contexts.add(context)
    return contexts


def live_branch_sha(root: Path, branch: str) -> str | None:
    result = run(
        ["git", "ls-remote", "--exit-code", "origin", "refs/heads/" + branch],
        root, timeout=30, check=False,
    )
    if result.returncode == 2:
        return None
    if result.returncode:
        fail("Unable to observe the live origin branch")
    rows = result.stdout.splitlines()
    if len(rows) != 1 or len(rows[0].split()) != 2:
        fail("Live origin branch identity is ambiguous")
    sha, ref = rows[0].split()
    if ref != "refs/heads/" + branch or not SHA_RE.fullmatch(sha):
        fail("Live origin branch identity is invalid")
    return sha


def local_branch_sha(root: Path, branch: str) -> str | None:
    result = run(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"],
        root, check=False,
    )
    if result.returncode:
        return None
    value = result.stdout.strip()
    if not SHA_RE.fullmatch(value):
        fail("Local branch identity is invalid")
    return value


def list_branch_prs(root: Path, repo: str, branch: str) -> list[dict]:
    result = gh_json(root, repo, [
        "pr", "list", "--head", branch, "--state", "all",
        "--json", PR_VIEW_FIELDS, "--limit", "3",
    ])
    if not isinstance(result, list) or len(result) >= 3:
        fail("Pull request candidates are incomplete or ambiguous")
    return result


def get_pr(root: Path, repo: str, number: int) -> dict:
    result = gh_json(root, repo, [
        "pr", "view", str(number), "--json", PR_VIEW_FIELDS,
    ])
    if not isinstance(result, dict) or result.get("number") != number:
        fail("Pull request identity is invalid")
    return result


def read_receipts(root: Path) -> list[dict]:
    directory = receipt_directory(root)
    if directory.is_symlink():
        fail("Work-item receipt directory symlink refused")
    if not directory.exists():
        return []
    if not directory.is_dir():
        fail("Work-item receipt location is not a directory")
    receipts = []
    for path in sorted(directory.iterdir()):
        if path.suffix != ".json":
            continue
        if path.is_symlink() or not path.is_file():
            fail("Work-item receipt must be a regular file")
        slug = path.stem
        value = load_receipt(root, slug)
        if value is not None:
            receipts.append(value)
    return receipts


def list_repo_prs_by_branch(root: Path, repo: str) -> dict[str, list[dict]]:
    result = gh_json(root, repo, [
        "pr", "list", "--state", "all", "--json", PR_VIEW_FIELDS, "--limit", "100",
    ])
    if not isinstance(result, list):
        fail("Pull request listing is invalid")
    grouped: dict[str, list[dict]] = {}
    for item in result:
        if isinstance(item, dict) and isinstance(item.get("headRefName"), str):
            grouped.setdefault(item["headRefName"], []).append(item)
    return grouped


def classify_receipt_candidate(
    root: Path, repo: str, receipt: dict, prs: list[dict],
    local_main: str | None, live_main: str | None,
) -> tuple[str, dict | None]:
    pr = prs[0] if len(prs) == 1 else None
    local_head = local_branch_sha(root, receipt["branch"])
    if receipt.get("spec") is not None:
        try:
            spec_state = archive_spec_state(root, receipt)
        except MissingSpecEvidenceError:
            spec_state = "MISSING"
        except ValueError:
            spec_state = "CHANGED"
    else:
        spec_state = "DONE"
    if pr is not None and pr.get("state") == "MERGED" and pr.get("headRefOid") == receipt["head"]:
        merge_obj = pr.get("mergeCommit")
        merge_oid = merge_obj.get("oid") if isinstance(merge_obj, dict) else None
        main_has_merge = bool(
            merge_oid and SHA_RE.fullmatch(merge_oid) and local_main
            and run(["git", "--no-optional-locks", "merge-base", "--is-ancestor",
                     merge_oid, local_main], root, check=False).returncode == 0
        )
        if spec_state == "MISSING":
            return "MISSING_EVIDENCE", pr
        if spec_state == "CHANGED":
            return "CHANGED_SPEC", pr
        if (local_head is None and spec_state == "DONE"
                and live_main and local_main == live_main and main_has_merge):
            return "COMPLETE", pr
        return "POST_MERGE_CLEANUP", pr
    if spec_state == "MISSING":
        return "MISSING_EVIDENCE", pr
    if pr is not None and pr.get("state") == "OPEN":
        return "ACTIVE_OPEN_PR", pr
    if local_head is not None and pr is None:
        return "ACTIVE_LOCAL", None
    return "OTHER", pr


def discover_receipt_inventory(root: Path, repo: str) -> dict:
    root_str = str(root.resolve())
    receipts = [item for item in read_receipts(root) if item["repo"].lower() == repo.lower()]
    if not receipts:
        return {
            "active": [], "housekeeping": [], "complete": [],
            "missing": [], "changedSpec": [], "otherWorktrees": [],
        }
    branches = worktree_branches(root)
    prs_by_branch = (
        list_repo_prs_by_branch(root, repo)
        if len(receipts) > 1 else
        {receipts[0]["branch"]: list_branch_prs(root, repo, receipts[0]["branch"])}
    )
    local_main = local_branch_sha(root, "main")
    live_main = live_branch_sha(root, "main")
    buckets: dict[str, list[tuple[dict, dict | None]]] = {
        "active": [], "housekeeping": [], "complete": [], "missing": [],
        "changedSpec": [], "otherWorktrees": [],
    }
    for receipt in receipts:
        branch_wt = branches.get(receipt["branch"])
        prs = prs_by_branch.get(receipt["branch"])
        if prs is None:
            prs = list_branch_prs(root, repo, receipt["branch"])
        if branch_wt is not None and branch_wt != root_str:
            buckets["otherWorktrees"].append((receipt, prs[0] if len(prs) == 1 else None))
            continue
        kind, pr = classify_receipt_candidate(root, repo, receipt, prs, local_main, live_main)
        if kind == "COMPLETE":
            buckets["complete"].append((receipt, pr))
        elif kind == "POST_MERGE_CLEANUP":
            buckets["housekeeping"].append((receipt, pr))
        elif kind == "MISSING_EVIDENCE":
            buckets["missing"].append((receipt, pr))
        elif kind == "CHANGED_SPEC":
            buckets["changedSpec"].append((receipt, pr))
        else:
            buckets["active"].append((receipt, pr))
    return buckets


def resolve_delivery_receipt(
    root: Path, repo: str, pr_number: int | None = None, *,
    work_item: str | None = None, allow_idle: bool = False,
) -> tuple[dict | None, dict | None]:
    def matching_receipt(branch: str) -> dict | None:
        slug = work_item_from_branch(branch)
        if slug is not None:
            receipt = load_receipt(root, slug)
            if (receipt is not None and receipt["branch"] == branch
                    and receipt["repo"].lower() == repo.lower()):
                return receipt
        matches = [
            item for item in read_receipts(root)
            if item["branch"] == branch and item["repo"].lower() == repo.lower()
        ]
        if len(matches) > 1:
            fail("Multiple local delivery receipts match this branch")
        return matches[0] if matches else None

    if work_item is not None:
        slug = delivery_slug(work_item)
        receipt = load_receipt(root, slug)
        if receipt is None or receipt["repo"].lower() != repo.lower():
            fail(f"No matching local delivery receipt for work item {slug}")
        if pr_number is not None:
            if pr_number < 1:
                fail("Pull request number must be positive")
            pr = get_pr(root, repo, pr_number)
            if pr.get("headRefName") != receipt["branch"]:
                fail("Selected pull request does not match the selected work item")
            return receipt, pr
        return receipt, None

    current = git(root, "branch", "--show-current")
    if pr_number is not None:
        if pr_number < 1:
            fail("Pull request number must be positive")
        pr = get_pr(root, repo, pr_number)
        branch = pr.get("headRefName")
        if not isinstance(branch, str) or not branch.startswith("work/"):
            fail("Pull request does not target a Project Forge work branch")
        receipt = matching_receipt(branch)
        if receipt is None:
            fail("No matching local delivery receipt; run ship on the approved branch")
        return receipt, pr
    if current.startswith("work/"):
        receipt = matching_receipt(current)
        if receipt is not None:
            return receipt, None
        if not allow_idle:
            fail("No matching local delivery receipt; run ship on this branch")
    receipts = [item for item in read_receipts(root) if item["repo"].lower() == repo.lower()]
    if not receipts:
        if allow_idle:
            return None, None
        fail("No local delivery receipt; run ship on the approved work branch")
    if len(receipts) == 1 and not allow_idle:
        return receipts[0], None
    inventory = discover_receipt_inventory(root, repo)
    if inventory["active"]:
        if len(inventory["active"]) == 1 or allow_idle:
            # Prefer open PRs over unpushed branches when auto-selecting on main.
            ordered = sorted(
                inventory["active"],
                key=lambda pair: (0 if pair[1] is not None else 1, pair[0]["subject"]),
            )
            return ordered[0]
        open_prs = [pair for pair in inventory["active"] if pair[1] is not None]
        if len(open_prs) > 1:
            fail("Multiple delivery pull requests exist; pass --work-item SLUG or --pr N")
        fail("Multiple active delivery receipts exist; pass --work-item SLUG")
    if inventory["missing"]:
        return inventory["missing"][0]
    if inventory["changedSpec"]:
        return inventory["changedSpec"][0]
    if inventory["housekeeping"]:
        return inventory["housekeeping"][0]
    if inventory["complete"]:
        if allow_idle:
            return None, None
        return inventory["complete"][-1]
    if allow_idle and inventory["otherWorktrees"]:
        return None, None
    fail("No local delivery receipt; run ship on the approved work branch")


def is_ancestor_commit(root: Path, ancestor: str, descendant: str) -> bool:
    if not SHA_RE.fullmatch(ancestor) or not SHA_RE.fullmatch(descendant):
        return False
    return run(
        ["git", "--no-optional-locks", "merge-base", "--is-ancestor", ancestor, descendant],
        root, check=False,
    ).returncode == 0


def validate_pr_subject(
    receipt: dict, pr: dict, *, require_open: bool,
    allow_ancestor_head: bool = False, root: Path | None = None,
    ignore_base_drift: bool = False,
) -> None:
    head_oid = pr.get("headRefOid")
    head_matches = head_oid == receipt["head"] or (
        allow_ancestor_head and root is not None
        and pr.get("state") == "OPEN"
        and isinstance(head_oid, str)
        and is_ancestor_commit(root, head_oid, receipt["head"])
    )
    if (pr.get("isCrossRepository") is not False
            or pr.get("baseRefName") != "main"
            or pr.get("headRefName") != receipt["branch"]
            or not head_matches):
        fail("Pull request repository, branch, or head differs from the receipt")
    if require_open and pr.get("state") != "OPEN":
        fail("Pull request is not open")
    if (not ignore_base_drift and pr.get("state") == "OPEN"
            and pr.get("baseRefOid") != receipt["base"]):
        fail("Pull request base differs from the approved receipt")


def required_checks(root: Path, repo: str, number: int) -> tuple[str, list[dict]]:
    expected = required_check_contexts(root, repo)
    check_args = ["pr", "checks", str(number)]
    if expected:
        check_args.append("--required")
    check_args.extend(["--json", "name,bucket,state,link"])
    result = gh_json(root, repo, check_args, accepted_codes=(0, 1, 8))
    if not isinstance(result, list):
        fail("No required CI checks were observed")
    observed = {}
    for item in result:
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                or not item["name"] or item.get("bucket") not in
                {"pass", "fail", "pending", "skipping", "cancel"}):
            fail("Required CI check evidence is unknown")
        if item["name"] in observed:
            fail("Required CI check evidence is ambiguous")
        observed[item["name"]] = item
    if expected and (set(observed) - expected):
        fail("Observed required checks differ from configured branch policy")
    target_names = expected or set(observed)
    if not expected and pr_fallback_checks is not None:
        target_names = pr_fallback_checks(root, repo, number, observed)
    checks = []
    for name in sorted(target_names):
        item = observed.get(name)
        checks.append({
            "name": name,
            "bucket": item["bucket"] if item else "pending",
            "state": item.get("state") if item else "NOT_STARTED",
            "url": item.get("link") if item else None,
        })
    if not checks:
        return "PENDING", []
    buckets = [item["bucket"] for item in checks]
    if all(bucket == "pass" for bucket in buckets):
        return "PASS", checks
    if any(bucket in {"fail", "cancel", "skipping"} for bucket in buckets):
        return "FAILED", checks
    return "PENDING", checks


def ruleset_applies(ruleset: dict, branch: str) -> bool:
    conditions = ruleset.get("conditions")
    if conditions is None:
        return True
    if not isinstance(conditions, dict):
        fail("Repository ruleset conditions are unknown")
    refs = conditions.get("ref_name")
    if refs is None:
        return True
    if not isinstance(refs, dict):
        fail("Repository ref rules are unknown")
    ref = "refs/heads/" + branch

    def matches(patterns: object) -> bool:
        if not isinstance(patterns, list) or any(not isinstance(p, str) for p in patterns):
            fail("Repository ref rules are unknown")
        return any(
            pattern == "~ALL" or (pattern == "~DEFAULT_BRANCH" and branch == "main")
            or fnmatch.fnmatchcase(ref, pattern)
            for pattern in patterns
        )

    includes = refs.get("include", [])
    excludes = refs.get("exclude", [])
    return (not includes or matches(includes)) and not matches(excludes)


def direct_squash_allowed(root: Path, repo: str) -> None:
    branch_protection(root, repo)
    repository = gh_json(root, repo, ["api", "repos/" + repo])
    if not isinstance(repository, dict) or repository.get("allow_squash_merge") is not True:
        fail("Direct squash merge is not verified as permitted")
    for ruleset in applicable_rulesets(root, repo):
        rules = ruleset.get("rules")
        if not isinstance(rules, list):
            fail("Merge-queue policy could not be determined")
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("type") not in RULESET_RULE_TYPES:
                fail("Merge-queue policy could not be determined")
            if rule["type"] == "merge_queue":
                fail("A required merge queue prevents direct squash merge")


def compare_is_ancestor(root: Path, repo: str, commit: str,
                        branch: str) -> bool:
    result = gh_json(root, repo, [
        "api", f"repos/{repo}/compare/{commit}...{branch}",
    ])
    if not isinstance(result, dict):
        fail("GitHub ancestry evidence is invalid")
    status = result.get("status")
    ahead = result.get("ahead_by")
    behind = result.get("behind_by")
    if status not in {"ahead", "identical", "behind", "diverged"}:
        fail("GitHub ancestry evidence is unknown")
    return isinstance(ahead, int) and isinstance(behind, int) and ahead >= 0 and behind == 0


def verified_merged_pr(root: Path, repo: str, receipt: dict,
                       pr: dict) -> str:
    if (pr.get("state") != "MERGED" or not pr.get("mergedAt")
            or pr.get("headRefOid") != receipt["head"]
            or pr.get("baseRefName") != "main"
            or pr.get("isCrossRepository") is not False):
        fail("Pull request is not verified merged for the receipt head")
    merge = pr.get("mergeCommit")
    merge_sha = merge.get("oid") if isinstance(merge, dict) else None
    if not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
        fail("Squash commit identity is unavailable")
    commit = gh_json(root, repo, ["api", f"repos/{repo}/commits/{merge_sha}"])
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if (not isinstance(parents, list) or len(parents) != 1
            or not isinstance(parents[0], dict)
            or parents[0].get("sha") != receipt["base"]):
        fail("Squash commit parent differs from the approved base")
    if not compare_is_ancestor(root, repo, merge_sha, "main"):
        fail("Verified squash commit is not on live main")
    return merge_sha


def archive_spec_state(root: Path, receipt: dict) -> str:
    spec = receipt.get("spec")
    if spec is None:
        return "DONE"
    relative = safe_relative(spec["path"])
    spec_path = Path(relative)
    if (spec_path.parent != Path(".project-forge")
            or not is_spec_filename(spec_path.name)):
        fail("Receipt spec path is unsafe")
    source = root / relative
    archive_relative = ".project-forge/archive/" + Path(relative).name
    destination = root / archive_relative
    refuse_symlink_components(root.resolve(), source)
    refuse_symlink_components(root.resolve(), destination)
    source_exists = source.exists() or source.is_symlink()
    destination_exists = destination.exists() or destination.is_symlink()
    if destination.is_symlink() or (destination_exists and not destination.is_file()):
        fail("Spec archive destination is not a regular file")
    if source.is_symlink() or (source_exists and not source.is_file()):
        fail("Receipt-bound spec is not a regular file")
    if destination_exists and sha256_file(destination) != spec["sha256"]:
        fail("Spec archive destination collision")
    if not source_exists:
        if destination_exists:
            return "DONE"
        raise MissingSpecEvidenceError(
            "Receipt-bound spec archive is missing; historical evidence is unavailable",
        )
    if sha256_file(source) != spec["sha256"]:
        fail("Receipt-bound spec changed after ship")
    indexed = run(
        ["git", "ls-files", "--error-unmatch", "--", relative],
        root, check=False,
    )
    if indexed.returncode == 0:
        fail("Only untracked receipt-bound specs can be archived")
    if indexed.returncode != 1:
        fail("Unable to verify spec tracking state")
    ignored = run(
        ["git", "check-ignore", "--no-index", "-q", "--", archive_relative],
        root, check=False,
    )
    if ignored.returncode != 0:
        fail("Spec archive destination is not ignored")
    return "PENDING"


def archive_spec_change_time(path: Path) -> int:
    return path.lstat().st_ctime_ns


def archive_spec_candidates(root: Path) -> list[tuple[Path, os.stat_result]]:
    directory = root / ".project-forge/archive"
    refuse_symlink_components(root.resolve(), directory)
    if not directory.exists():
        return []
    if not directory.is_dir():
        fail("Spec archive directory is not a directory")
    candidates = []
    for path in directory.iterdir():
        if not is_spec_filename(path.name):
            continue
        if path.is_symlink():
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        relative = safe_relative(path.relative_to(root).as_posix())
        tracked = run(
            ["git", "ls-files", "--error-unmatch", "--", relative],
            root, check=False,
        )
        if tracked.returncode == 0:
            continue
        if tracked.returncode != 1:
            fail("Unable to verify spec archive tracking state")
        ignored = run(
            ["git", "check-ignore", "--no-index", "-q", "--", relative],
            root, check=False,
        )
        if ignored.returncode == 0:
            candidates.append((path, info))
        elif ignored.returncode != 1:
            fail("Unable to verify spec archive ignore state")
    return candidates


def prune_spec_archive(root: Path, current_relative: str) -> None:
    current_relative = safe_relative(current_relative)
    current = root / current_relative
    directory = root / ".project-forge/archive"
    if current.parent != directory:
        fail("Current spec archive must be a direct archive entry")
    candidates = archive_spec_candidates(root)
    candidate_paths = {path for path, _ in candidates}
    if current not in candidate_paths:
        fail("Current spec archive must be an ignored, untracked regular spec file")
    protected: set[Path] = set()
    try:
        for stored in read_receipts(root):
            spec_obj = stored.get("spec")
            if isinstance(spec_obj, dict) and isinstance(spec_obj.get("path"), str):
                protected.add(directory / Path(safe_relative(spec_obj["path"])).name)
    except ValueError:
        protected = set()
    ordered = sorted(
        candidates,
        key=lambda item: (
            -archive_spec_change_time(item[0]),
            item[0].name.casefold(),
            item[0].name,
        ),
    )
    retained = {current}
    for path, _ in ordered:
        if path != current and len(retained) < 5:
            retained.add(path)
    retained.update(protected & candidate_paths)
    for path, original_info in candidates:
        if path in retained:
            continue
        try:
            current_info = path.lstat()
        except FileNotFoundError:
            fail("Spec archive changed during retention")
        if (not stat.S_ISREG(current_info.st_mode)
                or (current_info.st_dev, current_info.st_ino, current_info.st_ctime_ns)
                != (original_info.st_dev, original_info.st_ino, original_info.st_ctime_ns)
                or path not in {candidate for candidate, _ in archive_spec_candidates(root)}):
            fail("Spec archive changed during retention")
        try:
            path.unlink()
        except OSError as exc:
            raise ValueError("Unable to prune an old spec archive entry") from exc


def unverified_update_candidate(root: Path) -> str | None:
    branch = git(root, "branch", "--show-current")
    if branch != "main" and not branch.startswith("work/project-forge-update-"):
        return None
    base = local_branch_sha(root, "main")
    if base is None:
        return None
    try:
        original = json.loads(subprocess_bytes(root, "show", base + ":PROJECT_FORGE_BASELINE.json"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(original, dict):
        return None
    before = original.get("version")
    if not isinstance(before, str) or not VERSION_RE.fullmatch(before):
        return None
    candidates = set()
    for relative in ("PROJECT_FORGE_BASELINE.json", "PROJECT_BOOTSTRAP.json"):
        path = root / relative
        refuse_symlink_components(root, path)
        if not path.is_file():
            continue
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if relative == "PROJECT_BOOTSTRAP.json" and isinstance(current, dict):
            generation = current.get("generation")
            current = generation.get("project-forge") if isinstance(generation, dict) else None
        if not isinstance(current, dict):
            continue
        after = current.get("version")
        if (isinstance(after, str) and VERSION_RE.fullmatch(after)
                and tuple(map(int, after.split("."))) > tuple(map(int, before.split(".")))
                and current.get("package") == "@mriekki/project-forge"
                and current.get("profile") == original.get("profile")
                and branch in {"main", "work/project-forge-update-" + after}):
            candidates.add(after)
    return next(iter(candidates)) if len(candidates) == 1 else None


def observe_delivery(
    root: Path, pr_number: int | None = None, *,
    work_item: str | None = None, allow_idle: bool = False,
) -> dict:
    root = root.resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        fail("Select the exact repository root")
    repo = verified_origin(root)
    if git_operations_active(root):
        fail("A Git operation is in progress")
    if work_item is not None or allow_idle:
        receipt, pr = resolve_delivery_receipt(
            root, repo, pr_number, work_item=work_item, allow_idle=allow_idle,
        )
    else:
        receipt, pr = resolve_delivery_receipt(root, repo, pr_number)
    if receipt is None:
        version = unverified_update_candidate(root)
        if version is not None:
            result = delivery_payload(
                "BLOCKED", error="Unverified package-update candidate requires a verified preview.",
                next_action="Preview and verify the candidate before applying the update.",
            )
            result["updateCandidate"] = {"version": version}
            return result
        if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
            fail("Uncommitted tracked or untracked changes prevent a clean delivery status; inspect and preserve them before continuing")
        return delivery_payload(
            "IDLE", next_action="Up to date — no pending deliveries on main.",
        )
    if receipt["repo"].lower() != repo.lower():
        fail("Delivery receipt belongs to a different repository")
    current = git(root, "branch", "--show-current")
    if current in {"main", receipt["branch"]} and not tracked_worktree_clean(root):
        fail("Tracked worktree changes prevent delivery")
    branches = worktree_branches(root)
    branch_path = branches.get(receipt["branch"])
    if branch_path and branch_path != str(root):
        fail("Receipt branch is checked out in another worktree")
    local_head = local_branch_sha(root, receipt["branch"])
    if current == receipt["branch"]:
        local_head = git(root, "rev-parse", "HEAD")
    if local_head is not None and local_head != receipt["head"]:
        fail("Local work-item branch differs from the receipt head")
    if receipt.get("spec") is not None:
        try:
            archive_spec_state(root, receipt)
        except MissingSpecEvidenceError:
            return missing_spec_evidence_payload(receipt, pr)
    if pr is None:
        prs = list_branch_prs(root, repo, receipt["branch"])
        if len(prs) > 1:
            fail("Multiple pull requests match the delivery branch; pass --pr")
        pr = prs[0] if prs else None
    if pr is None:
        if local_head is None:
            fail("Work-item branch is missing before pull-request creation")
        if live_branch_sha(root, "main") != receipt["base"]:
            return delivery_payload(
                "NEEDS_REBASE", receipt,
                next_action="Sync/rebase branch onto origin/main and re-validate before opening the pull request.",
            )
        published = live_branch_sha(root, receipt["branch"])
        if published is not None and published != receipt["head"]:
            fail("Published work-item branch differs from the receipt head")
        return delivery_payload(
            "NEEDS_PR", receipt, next_action="Authorize delivery to push and create the pull request.",
        )
    if pr.get("state") == "OPEN":
        validate_pr_subject(
            receipt, pr, require_open=True,
            allow_ancestor_head=True, root=root, ignore_base_drift=True,
        )
        initial_digest = pr_content_sha256(pr)
        if initial_digest is None:
            fail("Pull request closure evidence is unavailable")
        if live_branch_sha(root, "main") != receipt["base"]:
            payload = delivery_payload(
                "NEEDS_REBASE", receipt, pr,
                next_action="Merge origin/main into this PR branch and re-validate before merging.",
            )
            payload["prClosure"] = pr_closure_evidence(pr, repo)
            return payload
        if pr.get("baseRefOid") != receipt["base"]:
            fail("Pull request base differs from the approved receipt")
        if pr.get("headRefOid") != receipt["head"]:
            if local_head != receipt["head"]:
                fail("Local work-item branch differs from the receipt head")
            payload = delivery_payload(
                "PR_NEEDS_PUSH", receipt, pr,
                next_action="Push the updated local ship commit to the open pull request.",
            )
            payload["prClosure"] = pr_closure_evidence(pr, repo)
            return payload
        check_state, checks = required_checks(root, repo, int(pr["number"]))
        latest_pr = get_pr(root, repo, int(pr["number"]))
        validate_pr_subject(receipt, latest_pr, require_open=True)
        latest_digest = pr_content_sha256(latest_pr)
        if latest_digest is None:
            fail("Pull request closure evidence is unavailable")
        if (latest_pr.get("headRefOid") != pr.get("headRefOid")
                or latest_pr.get("baseRefOid") != pr.get("baseRefOid")
                or latest_digest != initial_digest):
            fail("Pull request changed while required checks were observed")
        if check_state == "PENDING":
            payload = delivery_payload(
                "PR_CHECKS_PENDING", receipt, latest_pr, checks=checks,
                next_action="Wait for required checks; no delivery writes are allowed.",
            )
            payload["prClosure"] = pr_closure_evidence(latest_pr, repo)
            return payload
        if check_state == "FAILED":
            payload = delivery_payload(
                "PR_CHECKS_FAILED", receipt, latest_pr, checks=checks,
                next_action="Inspect the exact-head checks and update through ship.",
            )
            payload["prClosure"] = pr_closure_evidence(latest_pr, repo)
            return payload
        direct_squash_allowed(root, repo)
        payload = delivery_payload(
            "PR_READY_TO_MERGE", receipt, latest_pr, checks=checks,
            next_action="After explicit exact-PR approval, authorize a direct squash merge.",
        )
        payload["prClosure"] = pr_closure_evidence(latest_pr, repo)
        return payload
    validate_pr_subject(receipt, pr, require_open=False)
    if pr.get("state") == "CLOSED":
        fail("Pull request was closed without merging")
    if pr.get("state") != "MERGED":
        fail("Pull request state is unknown")
    verified_merged_pr(root, repo, receipt, pr)
    try:
        archive_state = archive_spec_state(root, receipt)
    except MissingSpecEvidenceError:
        return missing_spec_evidence_payload(receipt, pr)
    live_main = live_branch_sha(root, "main")
    local_main = local_branch_sha(root, "main")
    cleanup_needed = (
        local_head is not None or archive_state == "PENDING"
        or live_main is None or local_main != live_main
    )
    if cleanup_needed:
        return delivery_payload(
            "POST_MERGE_CLEANUP", receipt, pr,
            next_action="Confirm local main sync, exact branch cleanup, and spec archival.",
        )
    return delivery_payload("COMPLETE", receipt, pr,
                            next_action="Delivery cleanup is complete.")


def delivery_status(
    root: Path, pr_number: int | None = None, *,
    work_item: str | None = None, allow_idle: bool = False,
) -> dict:
    try:
        if work_item is not None or allow_idle:
            result = observe_delivery(
                root, pr_number, work_item=work_item, allow_idle=allow_idle,
            )
        else:
            result = observe_delivery(root, pr_number)
        subject = result.get("subject")
        receipt = None
        if subject and (root / ".git").exists():
            try:
                receipt = load_receipt(root, subject["workItem"])
            except ValueError:
                receipt = None
        if receipt is not None:
            review = receipt_review_state(root, receipt)
            result["review"] = review
            if (review["required"] and not review["ready"]
                    and result["state"] in {"NEEDS_PR", "PR_NEEDS_PUSH"}):
                result["state"] = "AWAITING_REVIEW"
                result["nextAction"] = (
                    "Record an independent READY review on the exact HEAD before "
                    "preparing or updating the pull request."
                )
        if subject and result["state"] in {"NEEDS_PR", "AWAITING_REVIEW"}:
            result["issue"] = delivery_issue(root, subject["repo"], subject["workItem"])
        if subject and subject.get("pr") and result["state"] in {
            "PR_NEEDS_PUSH", "PR_CHECKS_PENDING", "PR_CHECKS_FAILED", "PR_READY_TO_MERGE",
        }:
            if "prClosure" not in result:
                pr = get_pr(root, subject["repo"], subject["pr"]["number"])
                validate_pr_subject(
                    receipt or subject, pr, require_open=True,
                    allow_ancestor_head=True, root=root,
                )
                result["prClosure"] = pr_closure_evidence(pr, subject["repo"])
            if result["prClosure"].get("status") == "unavailable":
                fail("Pull request closure evidence is unavailable")
        if subject and result["state"] == "PR_CHECKS_FAILED" and (root / ".git").exists():
            existing_digest = read_failure_digest(root, "ci", subject["workItem"])
            if existing_digest is not None:
                result["failureDigest"] = existing_digest
        return result
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        payload = delivery_payload(
            "BLOCKED", error=str(exc),
            next_action="Resolve the reported evidence gap, then request a fresh status.",
        )
        payload["observationFailure"] = observation_failure_class(exc)
        return payload


def delivery_issue(root: Path, repo: str, selector: str) -> dict:
    if (LOCAL_SUBJECT_RE.fullmatch(selector.lower())
            or PACKAGE_SUBJECT_RE.fullmatch(selector.lower())):
        return {"status": "not-applicable", "number": None}
    try:
        if github_repository(root).casefold() != repo.casefold():
            fail("Issue repository does not match the delivery repository")
        identifier, _ = normalize_work_item(selector)
        issues = open_issue_matches(root, selector, strict=True)
        if len(issues) != 1:
            return {"status": "ambiguous" if issues else "missing", "number": None}
        issue = issues[0]
        if identifier is not None and not has_explicit_issue_association(
            root, repo, issue, identifier,
        ):
            return {
                "status": "missing",
                "number": None,
                "diagnostic": "Issue lacks an explicit verified work-item association",
            }
        number = issue.get("number")
        url = urllib.parse.urlparse(issue.get("url") or "")
        if (type(number) is not int or number < 1
                or issue.get("state") not in {"OPEN", "open"}
                or url.scheme != "https" or url.netloc.lower() != "github.com"
                or url.path.casefold() != f"/{repo}/issues/{number}".casefold()
                or url.query or url.fragment):
            fail("Issue identity or open state could not be verified")
        return {"status": "verified", "number": number}
    except (ValueError, OSError, TypeError, subprocess.SubprocessError) as exc:
        return {"status": "unavailable", "number": None, "diagnostic": str(exc)}


ISSUE_STATUS_TARGETS = {
    "Todo": ("planned", {"Backlog", "Draft"}),
    "In progress": ("started", {"Backlog", "Draft", "Todo"}),
    "In review": ("started", {"Backlog", "Draft", "Todo", "In progress"}),
    "Done": ("completed", {"Backlog", "Draft", "Todo", "In progress", "In review"}),
}
ISSUE_STATUS_CATEGORIES = {
    "Backlog": "backlog",
    "Draft": "backlog",
    "Todo": "planned",
    "In progress": "started",
    "In review": "started",
}


def _status_diagnostic(value: str) -> str:
    for label, pattern in SECRET_PATTERNS:
        value = pattern.sub(f"[redacted {label}]", value)
    return value.strip()[-500:]


def set_github_issue_status(
    root: Path, repo: str, issue_number: int, target: str,
) -> dict:
    result = {
        "target": target,
        "issueNumber": issue_number,
    }
    if (not GITHUB_REPO_RE.fullmatch(repo) or type(issue_number) is not int
            or issue_number < 1 or target not in ISSUE_STATUS_TARGETS):
        return {**result, "status": "failed", "diagnostic": "Invalid issue status target"}
    owner, name = repo.split("/", 1)

    def unsupported_status_api(detail: str) -> bool:
        field = r"(?:planningStatuses|viewerCanSetStatus|setIssueStatus)"
        reason = r"(?:doesn't exist|does not exist|cannot query field|not found|unknown|unsupported)"
        return bool(re.search(field + r".*" + reason + r"|" + reason + r".*" + field,
                              detail, re.I))

    def read_snapshot() -> tuple[dict | None, list[dict] | None, str | None]:
        statuses: list[dict] = []
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(100):
            cursor_clause = ", after: $cursor" if cursor is not None else ""
            variable_clause = ", $cursor: String!" if cursor is not None else ""
            query = (
                "query IssueStatus($owner: String!, $name: String!, $number: Int!"
                + variable_clause + ") { repository(owner: $owner, name: $name) { "
                "issue(number: $number) { id number state stateReason viewerCanSetStatus "
                "status { id name category { key } } } "
                "planningStatuses(first: 100" + cursor_clause + ") { "
                "nodes { id name category { key } } "
                "pageInfo { hasNextPage endCursor } } } }"
            )
            argv = [
                "gh", "api", "graphql", "--hostname", "github.com",
                "-f", "query=" + query, "-F", "owner=" + owner,
                "-F", "name=" + name, "-F", "number=" + str(issue_number),
            ]
            if cursor is not None:
                argv.extend(["-F", "cursor=" + cursor])
            response = run(argv, root, timeout=30, check=False)
            if response.returncode:
                detail = _status_diagnostic(
                    (response.stdout + "\n" + response.stderr).strip()
                )
                if unsupported_status_api(detail):
                    return None, None, "Native issue statuses are unavailable"
                return None, None, "GitHub status lookup failed" + (
                    ": " + detail if detail else ""
                )
            try:
                payload = json.loads(response.stdout)
            except json.JSONDecodeError:
                return None, None, "GitHub status lookup returned invalid JSON"
            if not isinstance(payload, dict):
                return None, None, "GitHub status lookup returned an invalid response"
            errors = payload.get("errors")
            if errors:
                detail = _status_diagnostic("; ".join(
                    str(item.get("message", "GraphQL error"))
                    for item in errors if isinstance(item, dict)
                ))
                if unsupported_status_api(detail):
                    return None, None, "Native issue statuses are unavailable"
                return None, None, "GitHub status lookup failed" + (
                    ": " + detail if detail else ""
                )
            data = payload.get("data")
            repository = data.get("repository") if isinstance(data, dict) else None
            issue = repository.get("issue") if isinstance(repository, dict) else None
            connection = repository.get("planningStatuses") if isinstance(repository, dict) else None
            nodes = connection.get("nodes") if isinstance(connection, dict) else None
            page_info = connection.get("pageInfo") if isinstance(connection, dict) else None
            if (not isinstance(repository, dict) or not isinstance(issue, dict)
                    or issue.get("number") != issue_number
                    or not isinstance(nodes, list) or not isinstance(page_info, dict)
                    or type(page_info.get("hasNextPage")) is not bool):
                return None, None, "GitHub status lookup returned incomplete issue or status data"
            if any(
                not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not isinstance(item.get("name"), str)
                or not isinstance(item.get("category"), dict)
                or not isinstance(item["category"].get("key"), str)
                for item in nodes
            ):
                return None, None, "GitHub status lookup returned malformed status entries"
            statuses.extend(nodes)
            if not page_info["hasNextPage"]:
                return issue, statuses, None
            next_cursor = page_info.get("endCursor")
            if (not isinstance(next_cursor, str) or not next_cursor
                    or next_cursor in seen_cursors):
                return None, None, "GitHub status pagination did not advance"
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return None, None, "GitHub status pagination exceeded its safety limit"

    def status_name(value: object) -> str | None:
        return value.get("name") if isinstance(value, dict) and isinstance(value.get("name"), str) else None

    def status_category(value: object) -> str | None:
        category = value.get("category") if isinstance(value, dict) else None
        return category.get("key") if isinstance(category, dict) and isinstance(category.get("key"), str) else None

    try:
        issue, statuses, diagnostic = read_snapshot()
        if diagnostic:
            return {
                **result,
                "status": "skipped" if diagnostic == "Native issue statuses are unavailable" else "failed",
                "diagnostic": diagnostic,
            }
        assert issue is not None and statuses is not None
        target_category, eligible_current = ISSUE_STATUS_TARGETS[target]
        target_matches = [
            item for item in statuses
            if item["name"].casefold() == target.casefold()
            and item["category"]["key"].casefold() == target_category
        ]
        if len(target_matches) != 1:
            return {
                **result,
                "status": "skipped" if not target_matches else "failed",
                "diagnostic": "Target status is unavailable" if not target_matches else
                    "Target status is ambiguous",
            }
        current = issue.get("status")
        current_name = status_name(current)
        current_state = issue.get("state")
        state_reason = issue.get("stateReason")
        if target == "Done":
            if current_state in {"CLOSED", "closed"}:
                if (state_reason in {"COMPLETED", "completed"}
                        and current_name is not None
                        and current_name.casefold() == "done"
                        and status_category(current) == target_category):
                    return {**result, "status": "unchanged", "diagnostic": "Issue is already completed"}
                if state_reason not in {"COMPLETED", "completed"}:
                    return {**result, "status": "skipped", "diagnostic": "Closed issue is not completed"}
            if current_state not in {"OPEN", "open"}:
                if current_state not in {"CLOSED", "closed"}:
                    return {**result, "status": "skipped", "diagnostic": "Issue state is unavailable"}
        else:
            if current_state not in {"OPEN", "open"}:
                return {**result, "status": "skipped", "diagnostic": "Issue is closed"}
        if (current_name is not None and current_name.casefold() == target.casefold()
                and status_category(current) == target_category):
            return {**result, "status": "unchanged"}
        if (issue.get("viewerCanSetStatus") is not True):
            return {**result, "status": "skipped", "diagnostic": "Issue status permission is unavailable"}
        if (current_name not in eligible_current
                or status_category(current) != ISSUE_STATUS_CATEGORIES.get(current_name)):
            return {**result, "status": "skipped", "diagnostic": "Issue status is not eligible for this transition"}
        mutation = (
            "mutation SetIssueStatus($issueId: ID!, $statusId: ID!) { "
            "setIssueStatus(input: {issueId: $issueId, statusId: $statusId}) { "
            "issue { id number state stateReason status { id name category { key } } } } }"
        )
        mutation_result = run([
            "gh", "api", "graphql", "--hostname", "github.com",
            "-f", "query=" + mutation,
            "-F", "issueId=" + issue["id"],
            "-F", "statusId=" + target_matches[0]["id"],
        ], root, timeout=30, check=False)
        if mutation_result.returncode:
            detail = _status_diagnostic(
                (mutation_result.stdout + "\n" + mutation_result.stderr).strip()
            )
            if unsupported_status_api(detail):
                return {
                    **result,
                    "status": "skipped",
                    "diagnostic": "Native issue status mutation is unavailable",
                }
            return {**result, "status": "failed", "diagnostic":
                    "GitHub status mutation failed" + (": " + detail if detail else "")}
        try:
            payload = json.loads(mutation_result.stdout)
        except json.JSONDecodeError:
            return {**result, "status": "failed", "diagnostic":
                    "GitHub status mutation returned invalid JSON"}
        errors = payload.get("errors") if isinstance(payload, dict) else None
        mutation_issue = (
            payload.get("data", {}).get("setIssueStatus", {}).get("issue")
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
            and isinstance(payload["data"].get("setIssueStatus"), dict) else None
        )
        if errors or not isinstance(mutation_issue, dict):
            detail = _status_diagnostic("; ".join(
                str(item.get("message", "GraphQL error"))
                for item in errors if isinstance(item, dict)
            )) if errors else "Missing issue"
            if unsupported_status_api(detail):
                return {
                    **result,
                    "status": "skipped",
                    "diagnostic": "Native issue status mutation is unavailable",
                }
            return {**result, "status": "failed", "diagnostic":
                    "GitHub status mutation was not confirmed" + (": " + detail if detail else "")}
        verified_issue, _, diagnostic = read_snapshot()
        if diagnostic or not isinstance(verified_issue, dict):
            return {**result, "status": "failed", "diagnostic":
                    "GitHub status readback failed" + (": " + diagnostic if diagnostic else "")}
        verified_name = status_name(verified_issue.get("status"))
        verified_category = status_category(verified_issue.get("status"))
        if (verified_name is None or verified_name.casefold() != target.casefold()
                or verified_category != target_category
                or (target == "Done" and (
                    verified_issue.get("state") not in {"CLOSED", "closed"}
                    or verified_issue.get("stateReason") not in {"COMPLETED", "completed"}
                ))
                or (target != "Done" and verified_issue.get("state") not in {"OPEN", "open"})):
            return {**result, "status": "failed", "diagnostic":
                    "GitHub status readback did not match the requested transition"}
        return {**result, "status": "updated"}
    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        return {
            **result,
            "status": "failed",
            "diagnostic": "GitHub status synchronization failed: " + _status_diagnostic(str(exc)),
        }


def _sync_open_issue_status(root: Path, repo: str, selector: str, target: str) -> dict:
    issue = delivery_issue(root, repo, selector)
    if issue["status"] != "verified":
        return {
            "status": "skipped",
            "target": target,
            "issueNumber": issue.get("number"),
            "diagnostic": issue.get("diagnostic") or
                "Unique open same-repository Issue is " + issue["status"],
        }
    return set_github_issue_status(root, repo, issue["number"], target)


def _branch_result_with_status(result: dict, root: Path, repo: str, selector: str) -> dict:
    result["statusSync"] = _sync_open_issue_status(root, repo, selector, "In progress")
    return result


def plan_status(root: Path, selector: str) -> dict:
    repo = verified_origin(root)
    return {
        "status": "READY",
        "repo": repo,
        "statusSync": _sync_open_issue_status(root, repo, selector, "Todo"),
    }


def pr_linked_closing_issues(pr: dict) -> list[dict] | None:
    raw = pr.get("closingIssuesReferences")
    if not isinstance(raw, list) or len(raw) >= 100:
        return None
    linked = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        number = item.get("number")
        if type(number) is not int or number < 1:
            return None
        repo_name = None
        repo_obj = item.get("repository")
        if isinstance(repo_obj, dict):
            owner = repo_obj.get("owner")
            login = owner.get("login") if isinstance(owner, dict) else None
            name = repo_obj.get("name")
            if isinstance(login, str) and isinstance(name, str):
                candidate = f"{login}/{name}"
                if GITHUB_REPO_RE.fullmatch(candidate):
                    repo_name = candidate
        url_value = item.get("url")
        if isinstance(url_value, str) and url_value:
            parsed = urllib.parse.urlparse(url_value)
            parts = [part for part in parsed.path.split("/") if part]
            if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com"
                    or parsed.query or parsed.fragment
                    or len(parts) != 4 or parts[2] != "issues"
                    or parts[3] != str(number)):
                return None
            url_repo = f"{parts[0]}/{parts[1]}"
            if not GITHUB_REPO_RE.fullmatch(url_repo):
                return None
            if repo_name is not None and repo_name.casefold() != url_repo.casefold():
                return None
            repo_name = repo_name or url_repo
        if repo_name is None:
            return None
        linked.append({
            "number": number,
            "repo": repo_name,
            "url": f"https://github.com/{repo_name}/issues/{number}",
        })
    linked.sort(key=lambda entry: (entry["repo"].casefold(), entry["number"]))
    return linked


def pr_linked_issue_references(pr: dict, repo: str) -> list[dict] | None:
    linked = pr_linked_closing_issues(pr)
    if linked is None:
        return None
    body = pr.get("body")
    if body is not None and not isinstance(body, str):
        return None
    first_line = (body or "").splitlines()[0] if body else ""
    reference = re.fullmatch(r"\s*Refs\s+#([1-9]\d*)\s*", first_line, re.I)
    if reference:
        linked.append({
            "number": int(reference.group(1)),
            "repo": repo,
            "url": f"https://github.com/{repo}/issues/{reference.group(1)}",
        })
    unique = {
        (item["repo"].casefold(), item["number"]): item
        for item in linked
    }
    return sorted(
        unique.values(),
        key=lambda item: (item["repo"].casefold(), item["number"]),
    )


def pr_content_sha256(pr: dict) -> str | None:
    title, body = pr.get("title"), pr.get("body")
    linked = pr_linked_closing_issues(pr)
    if (not isinstance(title, str)
            or not isinstance(body, (str, type(None)))
            or linked is None):
        return None
    encoded = json.dumps(
        {"body": body or "", "closingIssues": linked, "title": title},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def pr_closure_evidence(pr: dict, repo: str | None = None) -> dict:
    digest = pr_content_sha256(pr)
    linked = pr_linked_closing_issues(pr)
    if digest is None or linked is None:
        return {
            "status": "unavailable", "references": [],
            "closingIssues": [], "contentSha256": None,
        }
    clauses = closing_keyword_clauses(f"{pr.get('title')}\n{pr.get('body') or ''}")
    references = [clause for clause, _ in clauses]
    covered = {
        ((target_repo or repo or "").casefold(), number)
        for _, targets in clauses
        for target_repo, number in targets
        if target_repo is not None or repo is not None
    }
    for item in linked:
        key = (item["repo"].casefold(), item["number"])
        if key not in covered:
            label = (
                f"linked #{item['number']}"
                if repo and item["repo"].casefold() == repo.casefold()
                else f"linked {item['repo']}#{item['number']}"
            )
            references.append(label)
    return {
        "status": "closing-keywords" if (references or linked) else "no-closing-keyword",
        "references": references,
        "closingIssues": linked,
        "contentSha256": digest,
    }


def _sync_verified_pr_issue_status(root: Path, receipt: dict, pr: dict) -> dict:
    target_issue = delivery_issue(root, receipt["repo"], receipt["subject"])
    if target_issue["status"] == "not-applicable":
        return {"status": "not-applicable", "target": "In review", "issueNumber": None}
    if target_issue["status"] != "verified":
        return {
            "status": "skipped",
            "target": "In review",
            "issueNumber": target_issue.get("number"),
            "diagnostic": target_issue.get("diagnostic") or (
                "Unique open same-repository Issue is " + target_issue["status"]
            ),
        }
    linked = pr_linked_issue_references(pr, receipt["repo"])
    if linked is None:
        return {
            "status": "skipped",
            "target": "In review",
            "issueNumber": target_issue["number"],
            "diagnostic": "Pull-request Issue linkage is unavailable",
        }
    if (
        len(linked) != 1
        or linked[0]["repo"].casefold() != receipt["repo"].casefold()
        or linked[0]["number"] != target_issue["number"]
    ):
        return {
            "status": "skipped",
            "target": "In review",
            "issueNumber": target_issue["number"],
            "diagnostic": "Pull request does not uniquely link the matching Issue",
        }
    return set_github_issue_status(
        root, receipt["repo"], target_issue["number"], "In review",
    )


def _sync_merged_issue_status(root: Path, receipt: dict, pr: dict) -> dict:
    if (LOCAL_SUBJECT_RE.fullmatch(receipt["subject"])
            or PACKAGE_SUBJECT_RE.fullmatch(receipt["subject"])):
        return {"status": "not-applicable", "target": "Done", "issueNumber": None}
    approved_content = receipt.get("approvedPrContentSha256")
    if (not isinstance(approved_content, str)
            or pr_content_sha256(pr) != approved_content):
        return {
            "status": "skipped",
            "target": "Done",
            "issueNumber": None,
            "diagnostic": "Merged pull-request content does not match its persisted approved content",
        }
    linked = pr_linked_closing_issues(pr)
    if linked is None or len(linked) != 1:
        return {
            "status": "skipped",
            "target": "Done",
            "issueNumber": None,
            "diagnostic": "A unique verified same-repository closing Issue is unavailable",
        }
    closing_issue = linked[0]
    if closing_issue["repo"].casefold() != receipt["repo"].casefold():
        return {
            "status": "skipped",
            "target": "Done",
            "issueNumber": closing_issue["number"],
            "diagnostic": "The closing Issue belongs to a different repository",
        }
    try:
        identifier, issue_number = normalize_work_item(receipt["subject"])
        matches = matching_issues(
            root, identifier, issue_number, open_only=False, strict=True,
        )
    except (ValueError, OSError, TypeError, subprocess.SubprocessError) as exc:
        return {
            "status": "failed",
            "target": "Done",
            "issueNumber": closing_issue["number"],
            "diagnostic": "Unable to verify the merged Issue: " + _status_diagnostic(str(exc)),
        }
    matched_issue = matches[0] if len(matches) == 1 else None
    matched_url = urllib.parse.urlparse(
        (matched_issue.get("url") or "") if isinstance(matched_issue, dict) else ""
    )
    if (
        matched_issue is None
        or matched_issue.get("number") != closing_issue["number"]
        or matched_url.scheme != "https"
        or matched_url.netloc.lower() != "github.com"
        or matched_url.path.casefold() != f"/{receipt['repo']}/issues/{closing_issue['number']}".casefold()
        or matched_url.query
        or matched_url.fragment
        or (
            identifier is not None
            and not has_explicit_issue_association(
                root, receipt["repo"], matched_issue, identifier,
            )
        )
    ):
        return {
            "status": "skipped",
            "target": "Done",
            "issueNumber": closing_issue["number"],
            "diagnostic": "Closing Issue is not the unique Issue bound to this delivery",
        }
    return set_github_issue_status(
        root, receipt["repo"], closing_issue["number"], "Done",
    )


def verify_receipt_spec_binding(root: Path, receipt: dict) -> None:
    spec = receipt.get("spec")
    subject = receipt.get("subject")
    if spec is None or not isinstance(subject, str) or not subject:
        return
    relative = safe_relative(spec["path"])
    spec_name = Path(relative).name
    match = re.fullmatch(r"spec-([a-z0-9]+(?:-[a-z0-9]+)*)\.md", spec_name, re.I)
    if not match:
        return
    spec_ticket = match.group(1).casefold()
    expected = subject.casefold()
    if spec_ticket == expected:
        return
    try:
        identifier, issue_number = normalize_work_item(subject)
        issues = matching_issues(root, identifier, issue_number)
        if len(issues) == 1:
            aliases = verified_spec_aliases(
                issues[0], origin_repository(root), {relative},
            )
            if spec_ticket in {item.casefold() for item in aliases}:
                return
    except ValueError:
        pass
    fail(f"Receipt spec {spec_name} does not belong to work item {subject}")


def archive_spec(root: Path, receipt: dict) -> None:
    verify_receipt_spec_binding(root, receipt)
    state = archive_spec_state(root, receipt)
    spec = receipt.get("spec")
    if spec is None:
        return
    relative = safe_relative(spec["path"])
    source = root / relative
    archive_relative = ".project-forge/archive/" + Path(relative).name
    destination = root / archive_relative
    refuse_symlink_components(root.resolve(), source)
    refuse_symlink_components(root.resolve(), destination)
    if state != "DONE":
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, destination)
        except FileExistsError:
            if (destination.is_symlink() or not destination.is_file()
                    or sha256_file(destination) != spec["sha256"]):
                fail("Spec archive destination collision")
        except OSError as exc:
            raise ValueError("Unable to archive the receipt-bound spec") from exc
    prune_spec_archive(root, archive_relative)
    if source.exists():
        if (source.is_symlink() or not source.is_file()
                or sha256_file(source) != spec["sha256"]
                or destination.is_symlink() or not destination.is_file()
                or sha256_file(destination) != spec["sha256"]):
            fail("Receipt-bound spec changed during archival")
        try:
            source.unlink()
        except OSError as exc:
            raise ValueError("Unable to remove the archived active spec") from exc


def sync_main(root: Path, receipt: dict, merge_sha: str) -> None:
    if git_operations_active(root):
        fail("Tracked worktree or Git operation blocks safe main synchronization")
    current = git(root, "branch", "--show-current")
    branches = worktree_branches(root)
    main_wt = branches.get("main")
    if current in {"main", receipt["branch"]} and not tracked_worktree_clean(root):
        fail("Tracked worktree or Git operation blocks safe main synchronization")
    remote_sha = live_branch_sha(root, "main")
    if remote_sha is None or not compare_is_ancestor(root, receipt["repo"], merge_sha, "main"):
        fail("Merged squash commit is not verified on live main")
    fetch = run(["git", "fetch", "origin", "main", "--prune"],
                root, timeout=90, check=False)
    if fetch.returncode:
        fail("Unable to fetch origin main for cleanup")
    remote_ref = local_branch_sha(root, "main")
    tracked_remote = git(root, "rev-parse", "--verify", "origin/main^{commit}")
    if remote_ref is None:
        fail("Local main branch is unavailable")
    if remote_ref != tracked_remote:
        if run(["git", "merge-base", "--is-ancestor", remote_ref, tracked_remote],
               root, check=False).returncode:
            fail("Local main is ahead of or diverged from origin/main")
    if main_wt is not None and main_wt != str(root):
        wt_path = Path(main_wt)
        if git_operations_active(wt_path) or not tracked_worktree_clean(wt_path):
            fail(f"Main worktree at {main_wt} has uncommitted changes or an active Git operation")
        merged = run(["git", "merge", "--ff-only", "origin/main"],
                     wt_path, check=False)
        if merged.returncode:
            fail("Unable to fast-forward main in its linked worktree")
        if (local_branch_sha(root, "main") != tracked_remote
                or run(["git", "merge-base", "--is-ancestor", merge_sha, "refs/heads/main"],
                       root, check=False).returncode):
            fail("Main synchronization did not verify the merged squash commit")
        return
    if current not in {"main", receipt["branch"]}:
        if main_wt is not None:
            fail("Main is checked out in another worktree")
        if remote_ref != tracked_remote:
            cas = run(
                ["git", "update-ref", "refs/heads/main", tracked_remote, remote_ref],
                root, check=False,
            )
            if cas.returncode:
                fail("Unable to fast-forward local main ref")
        if (local_branch_sha(root, "main") != tracked_remote
                or run(["git", "merge-base", "--is-ancestor", merge_sha, "refs/heads/main"],
                       root, check=False).returncode):
            fail("Main synchronization did not verify the merged squash commit")
        return
    if current != "main":
        switched = run(["git", "switch", "main"], root, check=False)
        if switched.returncode:
            fail("Unable to switch safely to main")
    merged = run(["git", "merge", "--ff-only", "origin/main"],
                 root, check=False)
    if merged.returncode:
        fail("Unable to fast-forward main")
    if (git(root, "branch", "--show-current") != "main"
            or git(root, "rev-parse", "HEAD") != tracked_remote
            or run(["git", "merge-base", "--is-ancestor", merge_sha, "HEAD"],
                   root, check=False).returncode):
        fail("Main synchronization did not verify the merged squash commit")


def delete_local_branch(root: Path, receipt: dict) -> None:
    branch = receipt["branch"]
    current = git(root, "branch", "--show-current")
    if current == branch:
        fail("Work-item branch is still checked out")
    if branch in worktree_branches(root):
        fail("Work-item branch is checked out in another worktree")
    head = local_branch_sha(root, branch)
    if head is None:
        return
    if head != receipt["head"]:
        fail("Local work-item branch changed after delivery")
    result = run(
        ["git", "update-ref", "-d", "refs/heads/" + branch, receipt["head"]],
        root, check=False,
    )
    if result.returncode and local_branch_sha(root, branch) is not None:
        fail("Compare-and-delete of the local work-item branch failed")


def issue_reference(root: Path, receipt: dict,
                    close_issue: int | None,
                    keep_issue_open: int | None = None) -> str | None:
    if close_issue is None and keep_issue_open is None:
        return None
    if close_issue is not None and keep_issue_open is not None:
        fail("Choose either close-on-merge or keep-open")
    selected_issue = close_issue if close_issue is not None else keep_issue_open
    if type(selected_issue) is not int or selected_issue < 1:
        fail("Issue number must be a positive integer")
    issue = delivery_issue(root, receipt["repo"], receipt["subject"])
    if issue["status"] != "verified" or issue["number"] != selected_issue:
        if close_issue is None:
            fail("--keep-issue-open must identify the unique matching open Issue")
        fail("--close-issue must identify the unique matching open Issue")
    return f"Closes #{close_issue}" if close_issue is not None else f"Refs #{keep_issue_open}"


def validate_closing_title(title: str, repo: str, close_issue: int | None) -> None:
    if not CLOSING_RE.search(title):
        return
    if close_issue is None:
        fail("Closing keywords require a unique explicit --close-issue")
    if any(number != close_issue
           or (target_repo is not None and target_repo.casefold() != repo.casefold())
           for target_repo, number in issue_references(title)):
        fail("Every Issue reference in closing text must target the explicitly authorized Issue")


def validate_closing_text(text: str, repo: str, close_issue: int | None) -> None:
    targets = closing_issue_references(text)
    if not targets:
        return
    if close_issue is None:
        fail("Closing keywords require a unique explicit --close-issue")
    if any(number != close_issue
           or (target_repo is not None and target_repo.casefold() != repo.casefold())
           for target_repo, number in targets):
        fail("Every Issue reference in closing text must target the explicitly authorized Issue")


def verify_existing_pr_closure(
    pr: dict, repo: str, *, close_issue: int | None, keep_issue_open: int | None,
) -> None:
    digest = pr_content_sha256(pr)
    linked = pr_linked_closing_issues(pr)
    if digest is None or linked is None:
        fail("Existing pull request closure behavior is unavailable; re-observe before retrying")
    combined = f"{pr.get('title')}\n{pr.get('body') or ''}"
    targets = list(closing_issue_references(combined))
    targets.extend((item["repo"], item["number"]) for item in linked)
    if close_issue is not None:
        if not targets or any(
            number != close_issue
            or (target_repo is not None and target_repo.casefold() != repo.casefold())
            for target_repo, number in targets
        ):
            fail("Existing pull request closure behavior conflicts with --close-issue")
        return
    if targets:
        fail("Existing pull request contains closing keywords or linked closing Issues; re-observe before retrying")


def create_delivery_pr(root: Path, receipt: dict, title: str | None,
                       close_issue: int | None,
                       keep_issue_open: int | None = None) -> dict:
    if title is not None and not isinstance(title, str):
        fail("Pull-request title must be a string")
    repo = receipt["repo"]
    reference = issue_reference(root, receipt, close_issue, keep_issue_open)
    if title is None:
        title = git(root, "log", "-1", "--format=%s", receipt["head"]).strip()
    else:
        title = title.strip()
    if not title:
        fail("A pull-request title is required")
    validate_closing_title(title, repo, close_issue)
    history = git(root, "log", "--format=%B", f"{receipt['base']}..{receipt['head']}")
    validate_closing_text(history, repo, close_issue)
    body = (reference + "\n\n" if reference else "") + (
        f"Validated by `ship` at `{receipt['head']}`. "
        "Review and merge remain subject to project policy."
    )
    validate_closing_text(body, repo, close_issue)
    created = run(
        ["gh", "pr", "create", "--repo", repo, "--title", title,
         "--body", body, "--base", "main", "--head", receipt["branch"]],
        root, timeout=60, check=False,
    )
    number_match = re.search(r"/pull/(\d+)", created.stdout or "")
    if created.returncode and not number_match:
        fail("Pull-request creation failed; re-observe before retrying")
    if not number_match:
        fail("Pull-request creation returned no verifiable URL")
    pr = get_pr(root, repo, int(number_match.group(1)))
    validate_pr_subject(receipt, pr, require_open=True)
    if "closingIssuesReferences" in pr:
        verify_existing_pr_closure(
            pr, repo, close_issue=close_issue, keep_issue_open=keep_issue_open,
        )
    return pr


def _run_cleanup_steps(
    root: Path, receipt: dict, pr: dict | None, pr_number: int | None,
    completed: list[str], *, work_item: str | None = None,
) -> dict:
    def status_now(num: int | None) -> dict:
        if work_item is not None:
            return delivery_status(root, num, work_item=work_item)
        return delivery_status(root, num)

    step = "verify_merged_pr"
    status_sync = None
    try:
        if pr is None:
            if pr_number is None:
                fail("Explicit merged pull request is required for cleanup")
            pr = get_pr(root, receipt["repo"], pr_number)
        else:
            pr = get_pr(root, receipt["repo"], int(pr["number"]))
        merge_sha = verified_merged_pr(root, receipt["repo"], receipt, pr)
        status_sync = _sync_merged_issue_status(root, receipt, pr)
        step = "sync_main"
        sync_main(root, receipt, merge_sha)
        completed.append("sync_main")
        step = "delete_local_branch"
        delete_local_branch(root, receipt)
        completed.append("delete_local_branch")
        step = "archive_spec"
        archive_spec(root, receipt)
        completed.append("archive_spec")
        result = status_now(int(pr["number"]))
        result["statusSync"] = status_sync
        result["completedSteps"] = list(completed)
        result["nextAction"] = "Delivery cleanup is complete." if result["state"] == "COMPLETE" else (
            "Request fresh status to inspect remaining cleanup."
        )
        if result["state"] == "COMPLETE":
            status_sync = _sync_merged_issue_status(root, receipt, pr)
            result["statusSync"] = status_sync
            if (root / ".git").exists():
                step = "retire_completed_delivery"
                retire_completed_delivery(
                    root, receipt,
                    pr_number=int(pr["number"]),
                    merge_sha=merge_sha,
                )
        else:
            result["error"] = "One or more cleanup effects remain unverified"
        return result
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        observed = status_now(pr_number)
        observed["completedSteps"] = list(completed)
        if status_sync is not None:
            observed["statusSync"] = status_sync
        observed["failedStep"] = step
        observed["error"] = str(exc)
        observed["recoverable"] = True
        observed["nextAction"] = (
            "Inspect the artifact error, then refresh status before retrying cleanup-merged."
            if step == "retire_completed_delivery"
            else "Request fresh status before retrying the cleanup transition."
        )
        return observed


def apply_delivery(root: Path, *, expected_state: str,
                   expected_head: str, expected_base: str,
                   expected_pr_content: str | None = None,
                   pr_number: int | None = None,
                   work_item: str | None = None,
                   title: str | None = None,
                   close_issue: int | None = None,
                   keep_issue_open: int | None = None,
                   authorize_pr: bool = False, approve_merge: bool = False,
                   confirm_cleanup: bool = False) -> dict:
    def status_now(num: int | None) -> dict:
        if work_item is not None:
            return delivery_status(root, num, work_item=work_item)
        return delivery_status(root, num)

    fresh = status_now(pr_number)
    if fresh["state"] in {"BLOCKED", "MISSING_EVIDENCE", "IDLE"}:
        return fresh
    subject = fresh.get("subject") or {}
    if (fresh["state"] != expected_state or subject.get("head") != expected_head
            or subject.get("base") != expected_base):
        fresh["error"] = "Expected delivery state, head, or base is stale"
        fresh["recoverable"] = True
        fresh["nextAction"] = "Request fresh status and confirm the exact current subject."
        return fresh
    if pr_number is not None and subject.get("pr", {}).get("number") != pr_number:
        fresh["error"] = "Selected pull request differs from the observed subject"
        return fresh
    observed_content = (fresh.get("prClosure") or {}).get("contentSha256")
    if expected_pr_content is not None and observed_content != expected_pr_content:
        fresh["error"] = "Expected pull-request title or body is stale"
        fresh["recoverable"] = True
        fresh["nextAction"] = "Request fresh status and confirm the exact current pull-request content."
        return fresh
    if work_item is not None:
        receipt, pr = resolve_delivery_receipt(
            Path(root).resolve(), subject["repo"], pr_number, work_item=work_item,
        )
    else:
        receipt, pr = resolve_delivery_receipt(
            Path(root).resolve(), subject["repo"], pr_number,
        )
    assert receipt is not None
    completed: list[str] = []
    if expected_state == "AWAITING_REVIEW":
        fresh["error"] = "Independent READY review on the exact HEAD is required before PR preparation"
        fresh["nextAction"] = "Run or record an independent READY review, then retry."
        return fresh
    if expected_state in {"NEEDS_PR", "PR_NEEDS_PUSH"}:
        if not authorize_pr:
            fresh["error"] = "Explicit PR-preparation authorization is required"
            fresh["nextAction"] = "Confirm independent READY and Builder pre-PR acceptance, then retry."
            return fresh
        if (root / ".git").exists():
            review = receipt_review_state(root, receipt)
            if review["required"] and not review["ready"]:
                fresh["error"] = "Independent READY review on the exact HEAD is required before PR preparation"
                fresh["nextAction"] = "Run independent review (Terra) for this exact HEAD before pushing."
                return fresh
        step = "verify_issue"
        try:
            if expected_state == "NEEDS_PR" and (close_issue is not None or keep_issue_open is not None):
                issue_reference(root, receipt, close_issue, keep_issue_open)
            step = "push_branch"
            current = git(root, "branch", "--show-current")
            if git_operations_active(root) or (
                current in {"main", receipt["branch"]} and not tracked_worktree_clean(root)
            ):
                fail("Tracked worktree or Git operation blocks PR preparation")
            if local_branch_sha(root, receipt["branch"]) != receipt["head"]:
                fail("Local work-item branch differs from the receipt head")
            if live_branch_sha(root, "main") != receipt["base"]:
                fail("Live main moved before PR preparation")
            published = live_branch_sha(root, receipt["branch"])
            refspec = f"refs/heads/{receipt['branch']}:refs/heads/{receipt['branch']}"
            if expected_state == "PR_NEEDS_PUSH":
                if pr is None:
                    prs = list_branch_prs(root, receipt["repo"], receipt["branch"])
                    if len(prs) != 1:
                        fail("Expected one open pull request for PR update")
                    pr = prs[0]
                validate_pr_subject(
                    receipt, pr, require_open=True, allow_ancestor_head=True, root=root,
                )
                if published != receipt["head"]:
                    pushed = run(
                        ["git", "push", "-u", "origin", refspec],
                        root, timeout=120, check=False,
                    )
                    published = live_branch_sha(root, receipt["branch"])
                    if published != receipt["head"]:
                        if pushed.returncode:
                            fail("Branch push failed; re-observe before retrying")
                        fail("Pushed branch differs from the approved receipt head")
                completed.append("push_branch")
                if (root / ".git").exists():
                    clear_failure_digest(root, "ci", receipt["subject"])
                observed = status_now(int(pr["number"]))
                observed["statusSync"] = _sync_verified_pr_issue_status(
                    root, receipt, pr,
                )
                observed["completedSteps"] = completed
                observed["failedStep"] = "observe_pr" if observed["state"] == "BLOCKED" else None
                observed["nextAction"] = "PR updated; inspect its exact-head required checks."
                return observed
            if published is None:
                pushed = run(
                    ["git", "push", "-u", "origin", refspec],
                    root, timeout=120, check=False,
                )
                published = live_branch_sha(root, receipt["branch"])
                if published != receipt["head"]:
                    if pushed.returncode:
                        fail("Branch push failed; re-observe before retrying")
                    fail("Pushed branch differs from the approved receipt head")
            elif published != receipt["head"]:
                fail("Published branch differs from the approved receipt head")
            completed.append("push_branch")
            step = "create_pr"
            if live_branch_sha(root, "main") != receipt["base"]:
                fail("Live main moved before pull-request creation")
            prs = list_branch_prs(root, receipt["repo"], receipt["branch"])
            if prs:
                if len(prs) != 1:
                    fail("Multiple pull requests match this work-item branch")
                validate_pr_subject(receipt, prs[0], require_open=True)
                verify_existing_pr_closure(
                    prs[0], receipt["repo"],
                    close_issue=close_issue, keep_issue_open=keep_issue_open,
                )
                pr = prs[0]
            else:
                pr = create_delivery_pr(
                    root, receipt, title=title,
                    close_issue=close_issue, keep_issue_open=keep_issue_open,
                )
            completed.append("create_pr")
            observed = status_now(int(pr["number"]))
            observed["statusSync"] = _sync_verified_pr_issue_status(
                root, receipt, pr,
            )
            observed["completedSteps"] = completed
            observed["failedStep"] = "observe_pr" if observed["state"] == "BLOCKED" else None
            observed["nextAction"] = "PR created; stop and inspect its exact-head required checks."
            return observed
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            observed = status_now(pr_number)
            observed["completedSteps"] = completed
            observed["failedStep"] = step
            observed["error"] = str(exc)
            observed["recoverable"] = True
            observed["nextAction"] = "Request fresh status before retrying this transition."
            return observed
    if expected_state in {"PR_CHECKS_PENDING", "PR_CHECKS_FAILED", "NEEDS_REBASE"}:
        return fresh
    if expected_state == "PR_READY_TO_MERGE":
        if (not approve_merge or pr_number is None
                or not expected_pr_content
                or not SHA256_RE.fullmatch(expected_pr_content)):
            fresh["error"] = (
                "Explicit approval for this exact PR and its observed content digest is required"
            )
            fresh["nextAction"] = (
                "Confirm the exact PR, head, base, and --expected-pr-content before retrying."
            )
            return fresh
        if observed_content is None:
            fresh["error"] = "Pull-request closure and content evidence is unavailable"
            fresh["recoverable"] = True
            fresh["nextAction"] = "Resolve the PR evidence gap and request fresh status."
            return fresh
        try:
            direct_squash_allowed(root, receipt["repo"])
            before_merge = get_pr(root, receipt["repo"], pr_number)
            validate_pr_subject(receipt, before_merge, require_open=True)
            before_content = pr_content_sha256(before_merge)
            if before_content is None or before_content != expected_pr_content:
                fail("Pull request title, body, or linked closing Issues differ from the approved content")
            if live_branch_sha(root, "main") != receipt["base"]:
                fail("Live main moved before merge")
            state, checks = required_checks(root, receipt["repo"], pr_number)
            latest = get_pr(root, receipt["repo"], pr_number)
            validate_pr_subject(receipt, latest, require_open=True)
            after_content = pr_content_sha256(latest)
            if (after_content is None
                    or latest.get("headRefOid") != receipt["head"]
                    or latest.get("baseRefOid") != receipt["base"]
                    or after_content != expected_pr_content):
                fail("Pull request changed while required checks were observed")
            if state != "PASS":
                fail("Required exact-head checks are no longer passing")
            bind_approved_pr_content(root, receipt, expected_pr_content)
            receipt["approvedPrContentSha256"] = expected_pr_content
            merged = run(
                ["gh", "pr", "merge", str(pr_number), "--repo", receipt["repo"],
                 "--squash", "--match-head-commit", receipt["head"]],
                root, timeout=120, check=False,
            )
            observed = status_now(pr_number)
            if observed["state"] != "POST_MERGE_CLEANUP":
                if merged.returncode:
                    fail("Merge did not complete; inspect fresh PR status")
                fail("Merge result is not verified for the approved head and base")
            completed.append("merge_pr")
            if confirm_cleanup:
                return _run_cleanup_steps(
                    root, receipt, None, pr_number, completed, work_item=work_item,
                )
            merged_pr = get_pr(root, receipt["repo"], pr_number)
            verified_merged_pr(root, receipt["repo"], receipt, merged_pr)
            observed["statusSync"] = _sync_merged_issue_status(
                root, receipt, merged_pr,
            )
            observed["completedSteps"] = completed
            observed["nextAction"] = "Confirm post-merge local cleanup as a separate transition."
            return observed
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            observed = status_now(pr_number)
            observed["failedStep"] = "merge_pr"
            observed["error"] = str(exc)
            observed["recoverable"] = True
            observed["nextAction"] = "Request fresh status; never retry against stale PR evidence."
            return observed
    if expected_state == "POST_MERGE_CLEANUP":
        if not confirm_cleanup:
            fresh["error"] = "Explicit confirmation for local cleanup is required"
            fresh["nextAction"] = "Confirm main sync, local branch deletion, and spec archive."
            return fresh
        return _run_cleanup_steps(
            root, receipt, pr, pr_number, completed, work_item=work_item,
        )
    if expected_state == "COMPLETE":
        return fresh
    fresh["error"] = "Unsupported delivery state"
    return fresh


def rebase_delivery_branch(
    root: Path, receipt: dict, *,
    has_open_pr: bool = False, source_validator=None, emit=None,
) -> dict:
    root = root.resolve()
    if git_operations_active(root) or not tracked_worktree_clean(root):
        fail("Clean tracked worktree changes before syncing with origin/main")
    package_update = receipt.get("kind") == "package-update"
    if package_update:
        if load_receipt(root, receipt["subject"]) != receipt:
            fail("Package-update receipt changed before sync")
        allowed = [safe_relative(path) for path in receipt["scope"]]
        if len(allowed) != len(set(allowed)):
            fail("Package-update receipt scope contains duplicate paths")
        _, before_paths = committed_paths(root, receipt["base"], receipt["head"])
        if set(before_paths) != set(allowed):
            fail("Package-update receipt scope differs from the committed update")
    branches = worktree_branches(root)
    if branches.get(receipt["branch"]) not in {None, str(root)}:
        fail(f"Branch {receipt['branch']} is checked out in another worktree")
    orig_branch_head = receipt["head"]
    if local_branch_sha(root, receipt["branch"]) != orig_branch_head:
        fail("Local work-item branch differs from the receipt head")
    orig_branch = git(root, "branch", "--show-current")
    if emit:
        emit("substep", message="Fetching latest origin/main…")
    fetched = run(["git", "fetch", "origin", "main", "--prune"], root, timeout=90, check=False)
    if fetched.returncode:
        fail("Unable to fetch origin/main")
    new_base = git(root, "rev-parse", "--verify", "origin/main^{commit}")
    switched = False
    try:
        if orig_branch != receipt["branch"]:
            sw = run(["git", "switch", receipt["branch"]], root, check=False)
            if sw.returncode:
                fail(f"Unable to switch to {receipt['branch']}")
            switched = True
        if has_open_pr:
            if emit:
                emit("substep", message=f"Merging origin/main into {receipt['branch']} (preserving fast-forward PR push)…")
            sync_res = run(["git", "merge", "--no-edit", "origin/main"], root, timeout=120, check=False)
            if sync_res.returncode:
                detail = (sync_res.stdout + "\n" + sync_res.stderr).strip()
                run(["git", "merge", "--abort"], root, check=False)
                run(["git", "reset", "--hard", orig_branch_head], root, check=False)
                capture_failure_digest(
                    root, kind="rebase", slug=receipt["subject"],
                    headline=f"Merge conflict syncing {receipt['branch']} with origin/main",
                    log_text=detail, receipt=receipt, fetch_gh_logs=False,
                )
                fail(f"Conflict merging origin/main into {receipt['branch']}; checkout restored cleanly")
        else:
            if emit:
                emit("substep", message=f"Rebasing {receipt['branch']} onto origin/main ({new_base[:12]})…")
            sync_res = run(["git", "rebase", "origin/main"], root, timeout=120, check=False)
            if sync_res.returncode:
                detail = (sync_res.stdout + "\n" + sync_res.stderr).strip()
                run(["git", "rebase", "--abort"], root, check=False)
                run(["git", "reset", "--hard", orig_branch_head], root, check=False)
                capture_failure_digest(
                    root, kind="rebase", slug=receipt["subject"],
                    headline=f"Rebase conflict syncing {receipt['branch']} onto origin/main",
                    log_text=detail, receipt=receipt, fetch_gh_logs=False,
                )
                fail(f"Conflict rebasing {receipt['branch']} onto origin/main; checkout restored cleanly")
        new_head = git(root, "rev-parse", "--verify", "HEAD")
        if emit:
            emit("substep", message=f"Re-running ship validations on {new_head[:12]}…")
        try:
            if source_validator is not None:
                updated = source_validator(root, receipt, new_base, new_head, emit=emit)
            else:
                spec_info = receipt.get("spec")
                selected_spec = spec_info["path"] if isinstance(spec_info, dict) else None
                spec_sha = spec_info["sha256"] if isinstance(spec_info, dict) else None
                active_specs = active_spec_paths(root)
                if selected_spec is not None:
                    meta = spec_status(root, selected_spec)
                    if not meta["withinLimit"] or meta["sha256"] != spec_sha:
                        fail("Bound spec changed or exceeded line limit before rebase validation")
                allowed = list(receipt["scope"])
                if package_update:
                    _, synced_paths = committed_paths(root, new_base, new_head)
                    if set(synced_paths) != set(allowed):
                        fail("Package-update scope changed during sync")
                else:
                    validate_permanent_docs_impact(
                        root, base_sha=new_base, selector=receipt["subject"],
                        selected_spec=selected_spec, active_specs=active_specs,
                        spec_sha256=spec_sha, allow_paths=allowed,
                        doc_impact="none" if selected_spec is None else None,
                    )
                if package_update:
                    validate_baselines(root, allow_standalone=True)
                else:
                    validate_baselines(root)
                scan_candidate_blobs(
                    root, new_base, new_head, allowed,
                    allow_main_sync_merge=has_open_pr,
                )
                run_declared_tests(root)
                if selected_spec is not None:
                    meta = spec_status(root, selected_spec)
                    if not meta["withinLimit"] or meta["sha256"] != spec_sha:
                        fail("Bound spec changed during rebase validation")
                updated = write_receipt(
                    root, receipt["subject"], receipt["branch"], new_base, new_head,
                    allowed, receipt["risk"], validated_spec=(selected_spec, spec_sha),
                )
        except Exception as exc:
            run(["git", "reset", "--hard", orig_branch_head], root, check=False)
            capture_failure_digest(
                root, kind="rebase", slug=receipt["subject"],
                headline=f"Post-sync validation failed for {receipt['branch']} on {new_base[:12]}",
                log_text=str(exc), receipt=receipt, fetch_gh_logs=False,
            )
            raise
        if has_open_pr:
            # Update open PR's recorded base in receipt matches origin/main; push-pr will push new_head.
            pass
        clear_failure_digest(root, "rebase", receipt["subject"])
        return updated
    finally:
        if switched and orig_branch:
            run(["git", "switch", orig_branch], root, check=False)


def _rerun_attempt_observed(
    root: Path, repo: str, check_state: str, checks: list[dict],
    snapshot: dict, observed_checks: set[str] | None = None,
) -> bool:
    if not checks:
        return False
    exact = snapshot.get("exactTarget")
    if exact:
        rid = exact["runId"]
        info = gh_json(root, repo, ["api", f"repos/{repo}/actions/runs/{rid}"])
        if (not isinstance(info, dict) or str(info.get("id")) != rid
                or info.get("path") != exact["workflow"]
                or (info.get("head_repository") or {}).get("full_name") != repo
                or info.get("head_sha") != exact["head"] or info.get("head_branch") != exact["branch"]
                or info.get("run_attempt") != exact["attempt"] + 1 or info.get("status") != "completed"
                or (check_state == "PASS" and info.get("conclusion") != "success")):
            return False
        by_name = {item.get("name"): item for item in checks}
        return all(name in by_name and extract_actions_run_id(by_name[name].get("url")) == rid
                   and by_name[name].get("bucket") not in {"pending", "skipping"}
                   for name in snapshot["priorChecks"])
    seen = observed_checks if observed_checks is not None else set()
    prior_attempts = snapshot.get("priorAttempts") or {}
    run_status_cache: dict[str, tuple[int | None, str]] = {}

    def _completed_new_attempt(rid: str | None) -> bool:
        if not rid or rid not in prior_attempts:
            return False
        old_att = prior_attempts.get(rid)
        if type(old_att) is not int:
            return False
        if rid not in run_status_cache:
            try:
                info = gh_json(root, repo, ["run", "view", str(rid), "--json", "attempt,status"])
            except ValueError:
                run_status_cache[rid] = (None, "")
            else:
                if isinstance(info, dict):
                    att = info.get("attempt") if type(info.get("attempt")) is int else None
                    st = str(info.get("status") or "").lower()
                    run_status_cache[rid] = (att, st)
                else:
                    run_status_cache[rid] = (None, "")
        new_att, status_str = run_status_cache[rid]
        return type(new_att) is int and new_att > old_att and status_str == "completed"

    prior_checks = snapshot.get("priorChecks")
    if isinstance(prior_checks, dict) and prior_checks:
        by_name = {
            str(item["name"]): item for item in checks if item.get("name")
        }
        for name, pinfo in prior_checks.items():
            if name in seen:
                continue
            cur = by_name.get(name)
            if cur is None:
                continue
            bucket = cur.get("bucket")
            cur_url = str(cur["url"]) if cur.get("url") else None
            prior_url = pinfo.get("url") if isinstance(pinfo, dict) else None
            rid = extract_actions_run_id(cur_url) or (
                pinfo.get("runId") if isinstance(pinfo, dict) else None
            )
            if bucket in {"pending", "pass"} and cur.get("state") != "NOT_STARTED":
                seen.add(name)
            elif prior_url and cur_url and cur_url != prior_url:
                seen.add(name)
            elif _completed_new_attempt(rid):
                seen.add(name)
        return set(prior_checks.keys()) <= seen

    for item in checks:
        if (item.get("bucket") in {"pending", "pass"}
                and item.get("state") != "NOT_STARTED"
                and item.get("name")):
            seen.add(str(item["name"]))
    if check_state == "PASS" or (
        check_state == "PENDING"
        and any(item.get("state") != "NOT_STARTED" for item in checks)
    ):
        return True
    failing_now = [
        item for item in checks
        if item.get("bucket") in {"fail", "cancel", "skipping"}
    ]
    if not failing_now:
        return False
    old_urls = set(snapshot.get("priorFailedUrls") or ())
    for item in failing_now:
        name = str(item.get("name") or "")
        cur_url = str(item["url"]) if item.get("url") else None
        rid = extract_actions_run_id(cur_url)
        if name and name in seen:
            continue
        if old_urls and cur_url and cur_url not in old_urls:
            continue
        if _completed_new_attempt(rid):
            continue
        if not cur_url and prior_attempts and all(
            _completed_new_attempt(str(r)) for r in prior_attempts
        ):
            continue
        return False
    return True


def cockpit_pr_workflow_context(repo: str, work_item: str, head: str, pr: int, checks: list[dict]) -> dict:
    """Display-only correlation for an already validated PR subject."""
    ids = set()
    for item in checks:
        url = item.get("url")
        if isinstance(url, str) and url.startswith(f"https://github.com/{repo}/actions/runs/"):
            run_id = extract_actions_run_id(url)
            if run_id:
                ids.add(int(run_id))
    return {"schemaVersion": 1, "workItem": work_item, "contexts": [{
        "repo": repo, "head": head, "pr": pr, "event": "pull_request",
        "phase": "Required PR CI", "runIds": sorted(ids), "discover": True,
    }]}


def watch_pr_checks_loop(
    root: Path, receipt: dict, pr_number: int, *,
    work_item: str | None = None, emit=None,
    poll_interval: float = 8.0, timeout_seconds: float = 2700.0,
    rerun_snapshot: dict | None = None,
) -> dict:
    repo = receipt["repo"]
    initial_pr = get_pr(root, repo, pr_number)
    validate_pr_subject(receipt, initial_pr, require_open=True)
    initial_digest = pr_content_sha256(initial_pr)
    if initial_digest is None:
        fail("Pull request closure evidence is unavailable")
    deadline = time.monotonic() + timeout_seconds
    observed_rerun_checks: set[str] = set()
    saw_new_attempt = rerun_snapshot is None
    while True:
        check_state, checks = required_checks(root, repo, pr_number)
        latest_pr = get_pr(root, repo, pr_number)
        validate_pr_subject(receipt, latest_pr, require_open=True)
        latest_digest = pr_content_sha256(latest_pr)
        if (latest_digest != initial_digest
                or latest_pr.get("headRefOid") != initial_pr.get("headRefOid")
                or latest_pr.get("baseRefOid") != initial_pr.get("baseRefOid")):
            fail("Pull request head, base, or content changed while watching CI")
        if not saw_new_attempt:
            if _rerun_attempt_observed(
                root, repo, check_state, checks, rerun_snapshot,
                observed_checks=observed_rerun_checks,
            ):
                saw_new_attempt = True
            else:
                if time.monotonic() + poll_interval > deadline:
                    fail(f"Timed out waiting for re-triggered CI run on PR #{pr_number} to start")
                if emit:
                    emit("heartbeat", message=f"Waiting for re-triggered PR #{pr_number} checks to start new attempt…")
                time.sleep(poll_interval)
                continue
        if emit:
            emit("workflow_context", **cockpit_pr_workflow_context(
                repo, receipt["subject"], receipt["head"], pr_number, checks,
            ))
            for item in checks:
                emit(
                    "ci_poll",
                    target=item["name"],
                    state=item["bucket"].upper(),
                    pr=pr_number,
                    url=item.get("url"),
                )
            if not checks:
                emit("heartbeat", message=f"Waiting for PR #{pr_number} required checks to register…")
        if check_state == "FAILED" and (root / ".git").exists():
            try:
                capture_failure_digest(
                    root, kind="ci", slug=receipt["subject"],
                    headline=f"PR #{pr_number} required checks failed at {receipt['head'][:12]}",
                    checks=checks, receipt=receipt, repo=repo,
                )
            except (ValueError, OSError, subprocess.SubprocessError):
                pass
        if check_state in {"PASS", "FAILED"}:
            return delivery_status(root, pr_number, work_item=work_item or receipt["subject"])
        if time.monotonic() + poll_interval > deadline:
            return delivery_status(root, pr_number, work_item=work_item or receipt["subject"])
        time.sleep(poll_interval)


class RecoveryObservationUnavailable(ValueError):
    def __init__(self, classification: str):
        super().__init__("Exact CI observation unavailable; refresh before continuing")
        self.classification = classification


def observation_failure_class(exc: BaseException) -> str:
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, GitHubObservationFailed):
            return cause.classification
        if isinstance(cause, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)):
            return "transient-observation"
        seen.add(id(cause))
        cause = cause.__cause__
    return "observation-unavailable"


def ci_rerun_marker(root: Path, repo: str, target: dict) -> Path:
    # A GitHub run ID is repository-scoped, regardless of the cockpit or release stage.
    key = sha256(json.dumps([repo, str(target["runId"]), target["attempt"]]).encode("utf-8"))
    directory = receipt_directory(root).parent
    marker = directory / "ci-rerun-attempts" / key
    refuse_symlink_components(directory.parent, marker)
    return marker


def ci_rerun_requested(root: Path, repo: str, target: dict) -> bool:
    try:
        ci_rerun_marker(root, repo, target).lstat()
    except FileNotFoundError:
        return False
    return True


def claim_ci_rerun(root: Path, repo: str, target: dict) -> None:
    marker = ci_rerun_marker(root, repo, target)
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        marker.mkdir(mode=0o700)
    except FileExistsError:
        fail("CI rerun already requested for this attempt; reconcile the exact run before dispatching again")


def delivery_rerun_target(root: Path, subject: dict, checks: list[dict]) -> dict | None:
    repo = subject["repo"]
    pr = (subject.get("pr") or {}).get("number")
    if type(pr) is not int or not pr or not checks:
        return None
    failing_items = [
        item for item in checks
        if item.get("bucket") in {"fail", "cancel"}
    ]
    urls = [item.get("url") for item in failing_items]
    ids = {extract_actions_run_id(url) for url in urls
           if isinstance(url, str) and url.startswith(f"https://github.com/{repo}/actions/runs/")}
    if len(ids) != 1 or any(not isinstance(url, str)
                            or not url.startswith(f"https://github.com/{repo}/actions/runs/")
                            for url in urls):
        return None
    rid = next(iter(ids))
    if rid is None:
        return None
    info = gh_json(root, repo, ["api", f"repos/{repo}/actions/runs/{rid}"])
    if not isinstance(info, dict):
        raise RecoveryObservationUnavailable("observation-unavailable")
    workflow = info.get("path")
    attempt = info.get("run_attempt")
    prs = info.get("pull_requests")
    if (str(info.get("id")) != rid or info.get("event") != "pull_request"
            or info.get("status") != "completed"
            or info.get("conclusion") not in {"failure", "cancelled", "timed_out"}
            or (info.get("head_repository") or {}).get("full_name") != repo
            or info.get("head_sha") != subject["head"] or info.get("head_branch") != subject["branch"]
            or not isinstance(workflow, str) or not re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", workflow)
            or workflow == ".github/workflows/npm-publish.yml"
            or type(attempt) is not int or attempt < 1
            or not isinstance(prs, list) or not any(
                row.get("number") == pr and (row.get("head") or {}).get("sha") == subject["head"]
                and (row.get("base") or {}).get("sha") == subject["base"]
                for row in prs if isinstance(row, dict))):
        raise RecoveryObservationUnavailable("stale-observation")
    job_ids = set()
    for url in urls:
        match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/actions/runs/{rid}/job/([1-9]\d*)(?:\?pr={pr})?", url)
        if not match:
            raise RecoveryObservationUnavailable("observation-unavailable")
        job_ids.add(int(match[1]))
    jobs = gh_json(root, repo, ["api", f"repos/{repo}/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100"])
    rows = jobs.get("jobs") if isinstance(jobs, dict) else None
    if not isinstance(rows, list) or jobs.get("total_count") != len(rows) or len(rows) > 100:
        raise RecoveryObservationUnavailable("observation-unavailable")
    if not job_ids <= {row.get("id") for row in rows if isinstance(row, dict)
                       and row.get("head_sha") == subject["head"] and row.get("status") == "completed"
                       and row.get("conclusion") in {"failure", "cancelled", "timed_out"}}:
        raise RecoveryObservationUnavailable("stale-observation")
    return {"runId": rid, "attempt": attempt, "workflow": workflow}


def delivery_failed_ci_identity(root: Path, subject: dict, checks: list[dict]) -> list[dict]:
    repo = subject["repo"]
    groups: dict[str, list[dict]] = {}
    for item in checks:
        if item["bucket"] not in {"fail", "cancel"}:
            continue
        url = item.get("url")
        run_id = extract_actions_run_id(url)
        if not run_id or not url.startswith(f"https://github.com/{repo}/actions/runs/"):
            return []
        groups.setdefault(run_id, []).append(item)
    observed = []
    for _, group in sorted(groups.items()):
        target = delivery_rerun_target(root, subject, group)
        if target is None:
            return []
        observed.append({
            **target,
            "checks": sorted((row["name"], row["bucket"], row.get("state") or "", row["url"]) for row in group),
        })
    return observed


def rerun_failed_ci_jobs(root: Path, subject: dict, expected_target: dict, emit=None) -> dict:
    repo = subject["repo"]
    pr_number = subject["pr"]["number"]
    state, checks = required_checks(root, repo, pr_number)
    if state != "FAILED" or delivery_rerun_target(root, subject, checks) != expected_target:
        fail("Failed CI identity or attempt changed; refresh before continuing")
    pr = get_pr(root, repo, pr_number)
    if (pr.get("state") != "OPEN" or pr.get("headRefOid") != subject["head"]
            or pr.get("baseRefOid") != subject["base"] or live_branch_sha(root, "main") != subject["base"]):
        fail("PR head or base changed; refresh before continuing")
    rid = expected_target["runId"]
    prior_checks = {
        str(item["name"]): {
            "url": item["url"], "runId": rid,
        }
        for item in checks if item.get("bucket") in {"fail", "cancel"}
    }
    claim_ci_rerun(root, repo, expected_target)
    if emit:
        emit("substep", message=f"Re-running failed jobs in GitHub Actions run #{rid}…")
    try:
        res = run(["gh", "run", "rerun", rid, "--repo", repo, "--failed"], root, timeout=45, check=False)
        acknowledged = res.returncode == 0
    except ValueError:
        acknowledged = False
    slug = subject["workItem"]
    if acknowledged:
        bump_receipt_counter(root, slug, "ciReruns")
        clear_failure_digest(root, "ci", slug)
    elif emit:
        emit("substep", message="CI rerun response was not acknowledged; observing the exact run without dispatching again.")
    return {
        "runIds": [rid],
        "priorFailedUrls": sorted({item["url"] for item in prior_checks.values()}),
        "priorAttempts": {rid: expected_target["attempt"]},
        "priorChecks": prior_checks,
        "exactTarget": {**expected_target, "head": subject["head"], "branch": subject["branch"]},
    }


def _work_item_label(slug: str) -> str:
    if slug.isdigit():
        return f"#{slug}"
    if re.fullmatch(r"(?:fb|en)-[a-z0-9]+(?:-[a-z0-9]+)*", slug, re.I):
        return slug.upper()
    return slug


def _cockpit_with_status_sync(report: dict, status_sync: dict | list | None) -> dict:
    if status_sync is None:
        return report
    if isinstance(status_sync, dict):
        report["statusSync"] = status_sync
        entries = [status_sync]
    elif isinstance(status_sync, list):
        report["statusSyncs"] = status_sync
        entries = status_sync
    else:
        return report
    details = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        diagnostic = entry.get("diagnostic")
        if not isinstance(diagnostic, str) or not diagnostic:
            continue
        item = entry.get("workItem")
        if not item and type(entry.get("issueNumber")) is int and entry["issueNumber"] > 0:
            item = str(entry["issueNumber"])
        context = f" for {_work_item_label(str(item))}" if item else ""
        details.append(f"Issue status sync{context}: {diagnostic}")
    if details:
        report["detail"] = "\n".join(
            part for part in [str(report.get("detail") or ""), *details] if part
        )
    return report


def completed_cockpit_delivery_report(
    before: dict, after: dict, applied: dict, *, slug: str, pr_number: int,
    phase: str,
) -> dict:
    report = dict(before)
    headline = (
        f"Delivered {_work_item_label(slug)} — PR #{pr_number} merged & local checkout cleaned up"
        if phase == "merge-and-cleanup" else
        f"Cleanup complete for {_work_item_label(slug)} (PR #{pr_number})"
    )
    detail = "Local main fast-forwarded, work branch deleted, spec archived, and receipt retired."
    if after.get("cockpitState") != "IDLE":
        pending = [after.get("headline"), after.get("detail"), after.get("error")]
        pending = list(dict.fromkeys(value for value in pending if isinstance(value, str) and value))
        if pending:
            detail += "\nOther status: " + " ".join(pending)
    report.update({
        "cockpitState": "COMPLETE",
        "state": "COMPLETE",
        "deliverySubject": applied.get("subject"),
        "headline": headline,
        "detail": detail,
        "error": after.get("error"),
        "risk": None,
        "scope": [],
        "mappedNpmImpact": None,
        "specPath": None,
        "review": None,
        "issue": None,
        "failureDigest": None,
        "activeDeliveries": [
            {**item, "selected": False} for item in after.get("activeDeliveries", [])
        ],
        "housekeepingCount": after.get("housekeepingCount", 0),
        "action": None,
        "secondaryAction": None,
    })
    identity_basis = {
        "cockpitState": report["cockpitState"],
        "repo": report.get("repo"),
        "deliverySubject": report["deliverySubject"],
        "prContentSha256": (report.get("prClosure") or {}).get("contentSha256"),
        "reviewHead": (report.get("review") or {}).get("head"),
        "reviewVerdict": (report.get("review") or {}).get("verdict"),
        "updateCandidate": report.get("updateCandidate"),
    }
    report["subject"] = sha256(json.dumps(identity_basis, sort_keys=True).encode("utf-8"))
    return report


def recovery_projection(classification: str, *, safe_action: str | None = None,
                        request: dict | None = None) -> dict:
    if classification == "policy-denied":
        safe_action = None  # A denial is never retried; it needs the Builder.
    return {
        "classification": classification,
        "level": "advisor" if request else ("deterministic" if safe_action else "observe"),
        "actor": "engine" if safe_action else "builder",
        "safeAction": safe_action,
        "request": request,
    }


def build_cockpit_delivery_report(
    root: Path, *, work_item: str | None = None, pr_number: int | None = None,
    source: bool = False, emit=None, strict_work_item: bool = False,
) -> dict:
    root = root.resolve()
    if emit:
        emit("progress", phase="workspace")
    repo = verified_origin(root)
    if work_item is not None and not strict_work_item:
        try:
            if load_receipt(root, delivery_slug(work_item)) is None:
                work_item = None
        except ValueError:
            pass
    try:
        inventory = discover_receipt_inventory(root, repo)
    except GitHubObservationFailed as exc:
        inventory = {key: [] for key in ("active", "missing", "changedSpec", "housekeeping")}
        report = delivery_payload(
            "BLOCKED", error=str(exc),
            next_action="Resolve the reported evidence gap, then request a fresh status.",
        )
        report["observationFailure"] = exc.classification
    else:
        report = delivery_status(
            root, pr_number, work_item=work_item, allow_idle=True,
        )
    state = report["state"]
    subject = report.get("subject")
    selected_slug = subject["workItem"] if subject else None
    receipt = load_receipt(root, selected_slug) if selected_slug else None
    review = report.get("review") or (receipt_review_state(root, receipt) if receipt else None)
    issue = report.get("issue")
    pr_closure = report.get("prClosure")
    checks = report.get("requiredChecks") or []
    housekeeping_count = len(inventory["housekeeping"])

    active_deliveries = []
    for bucket_name, items in (
        ("active", inventory["active"]),
        ("missing", inventory["missing"]),
        ("changedSpec", inventory["changedSpec"]),
        ("housekeeping", inventory["housekeeping"]),
    ):
        for item_receipt, item_pr in items:
            slug = item_receipt["subject"]
            active_deliveries.append({
                "workItem": slug,
                "label": _work_item_label(slug),
                "branch": item_receipt["branch"],
                "risk": item_receipt["risk"],
                "prNumber": item_pr.get("number") if item_pr else None,
                "bucket": bucket_name,
                "selected": slug == selected_slug,
            })

    copilot_bin = resolve_copilot_binary()
    models = {}
    try:
        reg = load_registry(root)
        models = {
            "fast_exec": model_for(reg, "fast_exec"),
            "implement": model_for(reg, "implement"),
            "review": model_for(reg, "review"),
            "architect": model_for(reg, "architect"),
        }
    except ValueError:
        models = {"fast_exec": "gpt-6-luna", "implement": "claude-sonnet-5.6",
                  "review": "gpt-6.1-terra", "architect": "gpt-6.2-sol"}
    copilot_info = {"available": copilot_bin is not None, "models": models}

    failure_digest = report.get("failureDigest")
    if failure_digest is None and selected_slug and state == "PR_CHECKS_FAILED":
        failure_digest = preview_failure_digest_readonly(
            root, slug=selected_slug, checks=checks, repo=repo,
        )
    if failure_digest is None and selected_slug and state == "NEEDS_REBASE":
        failure_digest = read_failure_digest(root, "rebase", selected_slug)

    urls: dict[str, str] = {}
    if issue and issue.get("status") == "verified" and subject:
        urls["issue"] = f"https://github.com/{subject['repo']}/issues/{issue['number']}"
    elif selected_slug and selected_slug.isdigit() and subject:
        urls["issue"] = f"https://github.com/{subject['repo']}/issues/{selected_slug}"
    if subject and subject.get("pr") and subject["pr"].get("url"):
        urls["pullRequest"] = subject["pr"]["url"]
    for item in checks:
        if item.get("url") and item.get("bucket") in {"fail", "cancel", "pending"}:
            urls["ciRun"] = item["url"]
            break
    if "ciRun" not in urls:
        for item in checks:
            if item.get("url"):
                urls["ciRun"] = item["url"]
                break

    label = _work_item_label(selected_slug) if selected_slug else "main"
    pr_num = subject["pr"]["number"] if subject and subject.get("pr") else None
    action = None
    secondary_action = None
    headline = f"Delivery: {state}"
    detail = report.get("error") or report.get("nextAction") or ""

    rerun_target = None
    rerun_observation = None
    failed_ci_identity = []
    if state == "IDLE":
        headline = "Up to date — no pending deliveries"
        detail = f"Repository {repo} is clean with no active unmerged delivery receipts."
    elif state == "AWAITING_REVIEW":
        if review and review.get("verdict") == "CHANGES REQUIRED" and review.get("currentHeadMatch"):
            headline = f"Review requested changes for {label}"
            detail = f"Address blocking findings in {review['path']} and re-run ship, or accept residual risk as Owner."
            action = (
                {"id": "copilot-fix-review", "label": "⚡ Address Review Findings…"}
                if copilot_info["available"] else
                {"id": "copy-fix-review", "label": "Copy Review-Fix Prompt"}
            )
            secondary_action = {"id": "accept-risk", "label": "Accept Risk (Owner Override)"}
        else:
            headline = f"Awaiting independent review for {label} (ELEVATED)"
            detail = (
                f"Record a READY review at {subject['head'][:12]} before opening or updating the PR."
                if subject else detail
            )
            if copilot_info["available"]:
                action = {"id": "run-review", "label": f"Run Independent Review ({models['review']})"}
            else:
                action = {"id": "copy-review", "label": f'Copy "/review-work-item {selected_slug}"'}
            if subject:
                secondary_action = {"id": "accept-risk", "label": "Accept Risk (Owner Override)"}
    elif state == "NEEDS_REBASE":
        headline = f"origin/main advanced — Sync {subject['branch']} before {'merging' if pr_num else 'opening PR'}"
        detail = (
            "Merges origin/main into the PR branch, re-runs ship checks, and prepares fast-forward push."
            if pr_num else
            "Rebases onto latest origin/main and re-runs ship validations before PR creation."
        )
        action = {"id": "rebase", "label": "Sync with origin/main & Re-Validate (0 Tokens)"}
        if failure_digest or copilot_info["available"]:
            secondary_action = (
                {"id": "copilot-fix-rebase", "label": "⚡ Rebase & Re-Validate…"}
                if copilot_info["available"] else
                {"id": "copy-fix-rebase", "label": "Copy Rebase Prompt"}
            )
    elif state == "NEEDS_PR":
        headline = f"Ready to open PR for {label} ({subject['branch']})"
        detail = "Pushes the validated branch, creates the pull request, and watches required CI live."
        action = {"id": "prepare-pr", "label": "Create PR & Watch CI"}
    elif state == "PR_NEEDS_PUSH":
        headline = f"Local commit ready — Update PR #{pr_num} & Watch CI"
        detail = f"Fast-forward pushes {subject['head'][:12]} to PR #{pr_num} and watches required CI live."
        action = {"id": "push-pr", "label": f"Push Update to PR #{pr_num} & Watch CI"}
    elif state == "PR_CHECKS_PENDING":
        headline = f"PR #{pr_num} — Required CI checks running"
        detail = "Stream live required-check updates until PR is ready to merge."
        action = {"id": "watch-ci", "label": f"Watch PR #{pr_num} CI Live"}
    elif state == "PR_CHECKS_FAILED":
        headline = f"PR #{pr_num} — Required CI checks failed"
        detail = "Re-run failed Actions jobs (0 tokens) or launch Copilot CLI with the pre-extracted failure digest."
        action = (
            {"id": "copilot-fix-ci", "label": "⚡ Fix Failed CI in Copilot CLI…"}
            if copilot_info["available"] else
            {"id": "copy-fix-ci", "label": "Copy CI-Fix Prompt"}
        )
        try:
            rerun_target = delivery_rerun_target(root, subject, checks) if subject else None
            if rerun_target and ci_rerun_requested(root, repo, rerun_target):
                rerun_observation, rerun_target = "rerun-unresolved", None
                detail = "A rerun was already requested for this exact attempt. Reconcile the run before continuing."
            elif (not rerun_target and subject and receipt and str(subject["workItem"]).isdigit()
                  and not any(item["bucket"] == "pending" for item in checks)):
                failed_ci_identity = delivery_failed_ci_identity(root, subject, checks)
                if any(ci_rerun_requested(root, repo, item) for item in failed_ci_identity):
                    rerun_observation = "rerun-unresolved"
                    detail = "A rerun was already requested for a failed attempt. Reconcile the run before continuing."
        except RecoveryObservationUnavailable as exc:
            rerun_observation = exc.classification
        except ValueError as exc:
            rerun_observation = observation_failure_class(exc)
        if rerun_target:
            secondary_action = {"id": "rerun-ci", "label": "↻ Re-run Failed CI Jobs (0 Tokens)"}
    elif state == "PR_READY_TO_MERGE":
        headline = f"PR #{pr_num} passed required checks — Ready to merge"
        detail = "Squash-merges the verified PR, fast-forwards local main, deletes the work branch, and archives the spec."
        action = {"id": "merge-and-cleanup", "label": f"Merge PR #{pr_num} & Finalize Delivery"}
        secondary_action = {"id": "merge-only", "label": f"Merge PR #{pr_num} Only"}
    elif state == "POST_MERGE_CLEANUP":
        if housekeeping_count > 1:
            headline = f"{housekeeping_count} merged deliveries have local cleanup pending"
            detail = "Sync local main, prune merged work branches, archive specs, and retire completed receipts."
            action = {"id": "cleanup-merged", "label": f"Clean Up All {housekeeping_count} Merged Deliveries"}
            secondary_action = {"id": "cleanup", "label": f"Clean Up {label} Only"}
        else:
            headline = f"PR #{pr_num} merged — Finalize local checkout cleanup"
            detail = "Fast-forward local main, delete local work branch, archive spec, and retire receipt."
            action = {"id": "cleanup", "label": "Sync Main, Delete Branch & Archive Spec"}
    elif state == "COMPLETE":
        headline = f"Delivery complete for {label}"
        detail = "Pull request merged, local main synced, branch cleaned up, and spec archived."
    elif state == "MISSING_EVIDENCE":
        headline = f"Missing spec evidence for {label}"
    elif state == "BLOCKED" and isinstance(report.get("updateCandidate"), dict):
        headline = "Unverified Project Forge update candidate"
        detail = "Preview and verify the exact update before finalizing; unrelated changes are preserved."
        action = {"id": "finalize-update", "label": "Finalize Update Branch & Receipt (0 Tokens)"}

    identity_basis = {
        "cockpitState": state,
        "repo": repo,
        "deliverySubject": subject,
        "prContentSha256": (pr_closure or {}).get("contentSha256"),
        "reviewHead": (review or {}).get("head"),
        "reviewVerdict": (review or {}).get("verdict"),
        "updateCandidate": report.get("updateCandidate"),
        "rerunTarget": rerun_target,
        "rerunObservation": rerun_observation,
        "failedCI": failed_ci_identity,
    }
    subject_digest = sha256(json.dumps(identity_basis, sort_keys=True).encode("utf-8"))
    recovery = None
    if state == "PR_CHECKS_FAILED":
        if rerun_target:
            recovery = recovery_projection("eligible-ci-failure", safe_action="rerun-ci")
        elif rerun_observation or any(item.get("bucket") == "pending" for item in checks):
            recovery = recovery_projection(rerun_observation or "observation-unavailable", safe_action="refresh")
        elif (subject and str(subject["workItem"]).isdigit() and receipt and failed_ci_identity
              and any(item.get("bucket") == "fail" for item in checks)):
            recovery = recovery_projection("unknown", request={
                "version": 1, "repository": repo, "workItem": int(subject["workItem"]), "releaseVersion": None,
                "head": subject["head"], "runId": None, "attempt": None, "stage": "delivery",
                "risk": receipt["risk"].lower(), "failureClass": "unknown",
                "evidence": [
                    {"id": "check-status", "expected": "passed", "observed": "failed"},
                    {"id": "check-error", "expected": "none", "observed": "unclassified-check-failure"},
                ],
                "attemptedIds": [], "permittedIds": ["inspect-checks", "request-builder-review", "stop"],
            })
        else:
            recovery = recovery_projection("ci-not-verified", safe_action="inspect-checks")
    elif state in {"COMPLETE", "IDLE", "POST_MERGE_CLEANUP"}:
        recovery = recovery_projection("already-complete", safe_action=action["id"] if action else None)
    elif state == "NEEDS_REBASE":
        recovery = recovery_projection("stale-observation", safe_action="rebase")
    elif state in {"AWAITING_REVIEW", "PR_READY_TO_MERGE"}:
        recovery = recovery_projection("human-action")
    elif state == "MISSING_EVIDENCE":
        recovery = recovery_projection("missing-evidence")
    elif state == "BLOCKED":
        classification = report.get("observationFailure") or "blocked-unverified"
        recovery = recovery_projection(classification, safe_action="refresh" if report.get("observationFailure") else None)
    return {
        "cockpitState": state,
        "state": state,
        "subject": subject_digest,
        "repo": repo,
        "deliverySubject": subject,
        "workflowContext": cockpit_pr_workflow_context(
            subject["repo"], subject["workItem"], subject["head"], pr_num, checks,
        ) if subject and pr_num and state in {
            "PR_CHECKS_PENDING", "PR_CHECKS_FAILED", "PR_READY_TO_MERGE",
        } else None,
        "headline": headline,
        "detail": detail,
        "error": report.get("error"),
        "updateCandidate": report.get("updateCandidate"),
        "risk": receipt.get("risk") if receipt else None,
        "scope": receipt.get("scope", []) if receipt else [],
        "mappedNpmImpact": receipt.get("mappedNpmImpact") if receipt else None,
        "specPath": receipt["spec"]["path"] if receipt and receipt.get("spec") else None,
        "review": review,
        "issue": issue,
        "prClosure": pr_closure,
        "requiredChecks": checks,
        "activeDeliveries": active_deliveries,
        "housekeepingCount": housekeeping_count,
        "failureDigest": failure_digest,
        "copilot": copilot_info,
        "action": action,
        "secondaryAction": secondary_action,
        "rerunTarget": rerun_target,
        "triage": recovery,
        "urls": urls,
    }


def orchestrate_delivery(
    root: Path, *, phase: str, expected_subject: str,
    work_item: str | None = None, pr_number: int | None = None,
    close_issue: int | None = None, keep_issue_open: int | None = None,
    title: str | None = None, handshake_file: Path | None = None,
    source: bool = False, source_validator=None, emit=None,
    poll_interval: float = 8.0, timeout_seconds: float = 2700.0,
) -> dict:
    if phase not in ORCHESTRATE_PHASES:
        fail(f"Unsupported delivery orchestration phase: {phase}")
    if not SHA256_RE.fullmatch(expected_subject or ""):
        fail("Orchestrate requires a 64-character --expected-subject digest")
    before = build_cockpit_delivery_report(
        root, work_item=work_item, pr_number=pr_number, source=source,
        emit=emit, strict_work_item=True,
    )
    if before["cockpitState"] == "BLOCKED":
        fail(before.get("error") or before["detail"] or "Delivery is blocked")
    if before["subject"] != expected_subject:
        fail("Observed delivery state changed; click Refresh Status before continuing")

    if phase == "cleanup-merged":
        if emit:
            emit("progress", phase="cleanup")
        repo = before["repo"]
        inventory = discover_receipt_inventory(root, repo)
        status_syncs = []
        for comp_receipt, comp_pr in inventory["complete"]:
            merge_obj = comp_pr.get("mergeCommit") if comp_pr else None
            comp_merge_sha = merge_obj.get("oid") if isinstance(merge_obj, dict) else None
            retire_completed_delivery(
                root, comp_receipt,
                pr_number=comp_pr.get("number") if comp_pr else None,
                merge_sha=comp_merge_sha,
            )
        for hk_receipt, hk_pr in inventory["housekeeping"]:
            if hk_pr is None or not hk_pr.get("number"):
                continue
            if emit:
                emit("substep", message=f"Cleaning up merged delivery {_work_item_label(hk_receipt['subject'])} (PR #{hk_pr['number']})…")
            applied = apply_delivery(
                root, expected_state="POST_MERGE_CLEANUP",
                expected_head=hk_receipt["head"], expected_base=hk_receipt["base"],
                pr_number=int(hk_pr["number"]), work_item=hk_receipt["subject"],
                confirm_cleanup=True,
            )
            if applied.get("error") or applied["state"] != "COMPLETE":
                fail(applied.get("error") or f"Cleanup stopped on {hk_receipt['subject']}")
            if isinstance(applied.get("statusSync"), dict):
                status_syncs.append({
                    "workItem": hk_receipt["subject"],
                    **applied["statusSync"],
                })
        report = build_cockpit_delivery_report(root, source=source, emit=emit)
        return _cockpit_with_status_sync(report, status_syncs)

    subject = before.get("deliverySubject")
    if not subject:
        fail("No active delivery subject selected")
    slug = subject["workItem"]
    receipt = load_receipt(root, slug)
    if receipt is None:
        fail(f"Receipt for {slug} is no longer present")
    cur_pr_num = subject["pr"]["number"] if subject.get("pr") else pr_number

    if phase == "accept-risk":
        if before["cockpitState"] != "AWAITING_REVIEW":
            fail("Risk acceptance applies only while awaiting review")
        if handshake_file is None:
            fail("UI confirmation handshake file is required for accept-risk orchestration")
        confirmation, reason = _consume_accept_risk_handshake(
            Path(handshake_file), expected_subject=expected_subject, expected_head=receipt["head"],
        )
        if emit:
            emit("progress", phase="accept_risk")
            emit("substep", message=f"Recording Owner risk acceptance at {receipt['head'][:12]}…")
        accept_review_risk(
            root, slug, expected_head=receipt["head"],
            confirmation=confirmation, reason=reason, via="vscode-cockpit",
        )
        return build_cockpit_delivery_report(
            root, work_item=slug, pr_number=cur_pr_num, source=source, emit=emit,
        )

    if phase == "rebase":
        if before["cockpitState"] != "NEEDS_REBASE":
            fail("Branch does not require origin/main sync")
        if emit:
            emit("progress", phase="rebase")
        rebase_delivery_branch(
            root, receipt, has_open_pr=bool(cur_pr_num),
            source_validator=source_validator, emit=emit,
        )
        return build_cockpit_delivery_report(
            root, work_item=slug, pr_number=cur_pr_num, source=source, emit=emit,
        )

    if phase == "prepare-pr":
        if before["cockpitState"] != "NEEDS_PR":
            fail(f"Cannot prepare PR from state {before['cockpitState']}")
        if emit:
            emit("progress", phase="prepare_pr")
            emit("substep", message=f"Pushing {receipt['branch']} and creating pull request…")
        applied = apply_delivery(
            root, expected_state="NEEDS_PR",
            expected_head=receipt["head"], expected_base=receipt["base"],
            work_item=slug, title=title,
            close_issue=close_issue, keep_issue_open=keep_issue_open,
            authorize_pr=True,
        )
        if applied.get("error") or applied["state"] == "BLOCKED":
            fail(applied.get("error") or "PR preparation failed")
        new_pr_num = ((applied.get("subject") or {}).get("pr") or {}).get("number")
        if new_pr_num and applied["state"] == "PR_CHECKS_PENDING":
            if emit:
                emit("progress", phase="watch_ci")
                emit("substep", message=f"PR #{new_pr_num} opened — watching required CI checks live…")
            watch_pr_checks_loop(
                root, receipt, int(new_pr_num), work_item=slug, emit=emit,
                poll_interval=poll_interval, timeout_seconds=timeout_seconds,
            )
        report = build_cockpit_delivery_report(
            root, work_item=slug, pr_number=new_pr_num, source=source, emit=emit,
        )
        return _cockpit_with_status_sync(report, applied.get("statusSync"))

    if phase == "push-pr":
        if before["cockpitState"] != "PR_NEEDS_PUSH" or not cur_pr_num:
            fail("No fast-forward PR update is pending")
        if emit:
            emit("progress", phase="push_pr")
            emit("substep", message=f"Pushing {receipt['head'][:12]} to PR #{cur_pr_num}…")
        applied = apply_delivery(
            root, expected_state="PR_NEEDS_PUSH",
            expected_head=receipt["head"], expected_base=receipt["base"],
            pr_number=int(cur_pr_num), work_item=slug, authorize_pr=True,
        )
        if applied.get("error") or applied["state"] == "BLOCKED":
            fail(applied.get("error") or "PR push failed")
        if applied["state"] == "PR_CHECKS_PENDING":
            if emit:
                emit("progress", phase="watch_ci")
                emit("substep", message=f"PR #{cur_pr_num} updated — watching required CI checks live…")
            watch_pr_checks_loop(
                root, receipt, int(cur_pr_num), work_item=slug, emit=emit,
                poll_interval=poll_interval, timeout_seconds=timeout_seconds,
            )
        report = build_cockpit_delivery_report(
            root, work_item=slug, pr_number=int(cur_pr_num), source=source, emit=emit,
        )
        return _cockpit_with_status_sync(report, applied.get("statusSync"))

    if phase == "watch-ci":
        if not cur_pr_num:
            fail("No open pull request to watch")
        if emit:
            emit("progress", phase="watch_ci")
            emit("substep", message=f"Watching required CI checks on PR #{cur_pr_num}…")
        watch_pr_checks_loop(
            root, receipt, int(cur_pr_num), work_item=slug, emit=emit,
            poll_interval=poll_interval, timeout_seconds=timeout_seconds,
        )
        return build_cockpit_delivery_report(
            root, work_item=slug, pr_number=int(cur_pr_num), source=source, emit=emit,
        )

    if phase == "rerun-ci":
        if before["cockpitState"] != "PR_CHECKS_FAILED" or not cur_pr_num or not before.get("rerunTarget"):
            fail("PR checks are not in a failed state")
        if emit:
            emit("progress", phase="rerun_ci")
        rerun_snapshot = rerun_failed_ci_jobs(
            root, subject, before["rerunTarget"], emit=emit,
        )
        if emit:
            emit("progress", phase="watch_ci")
            emit("substep", message=f"Watching re-triggered CI checks on PR #{cur_pr_num}…")
        watch_pr_checks_loop(
            root, receipt, int(cur_pr_num), work_item=slug, emit=emit,
            poll_interval=poll_interval, timeout_seconds=timeout_seconds,
            rerun_snapshot=rerun_snapshot,
        )
        return build_cockpit_delivery_report(
            root, work_item=slug, pr_number=int(cur_pr_num), source=source, emit=emit,
        )

    if phase in {"merge-and-cleanup", "merge-only"}:
        if before["cockpitState"] != "PR_READY_TO_MERGE" or not cur_pr_num:
            fail("Pull request is not ready to merge")
        content_sha = (before.get("prClosure") or {}).get("contentSha256")
        if not content_sha:
            fail("Pull request content digest is unavailable")
        if emit:
            emit("progress", phase="merge")
            emit("substep", message=f"Squash-merging PR #{cur_pr_num} with exact head/base/content guards…")
        applied = apply_delivery(
            root, expected_state="PR_READY_TO_MERGE",
            expected_head=receipt["head"], expected_base=receipt["base"],
            expected_pr_content=content_sha, pr_number=int(cur_pr_num),
            work_item=slug, approve_merge=True,
            confirm_cleanup=(phase == "merge-and-cleanup"),
        )
        if applied.get("error"):
            fail(applied["error"])
        if phase == "merge-and-cleanup" and applied["state"] == "COMPLETE":
            after = build_cockpit_delivery_report(root, source=source, emit=emit)
            done_view = completed_cockpit_delivery_report(
                before, after, applied, slug=slug, pr_number=int(cur_pr_num), phase=phase,
            )
            return _cockpit_with_status_sync(done_view, applied.get("statusSync"))
        report = build_cockpit_delivery_report(
            root, work_item=slug, pr_number=int(cur_pr_num), source=source, emit=emit,
        )
        return _cockpit_with_status_sync(report, applied.get("statusSync"))

    if phase == "cleanup":
        if before["cockpitState"] != "POST_MERGE_CLEANUP" or not cur_pr_num:
            fail("Pull request does not have pending post-merge cleanup")
        if emit:
            emit("progress", phase="cleanup")
            emit("substep", message=f"Syncing main, deleting {receipt['branch']}, and archiving spec…")
        applied = apply_delivery(
            root, expected_state="POST_MERGE_CLEANUP",
            expected_head=receipt["head"], expected_base=receipt["base"],
            pr_number=int(cur_pr_num), work_item=slug, confirm_cleanup=True,
        )
        if applied.get("error"):
            fail(applied["error"])
        after = build_cockpit_delivery_report(root, source=source, emit=emit)
        done_view = (
            completed_cockpit_delivery_report(
                before, after, applied, slug=slug, pr_number=int(cur_pr_num), phase=phase,
            )
            if applied["state"] == "COMPLETE" else after
        )
        return _cockpit_with_status_sync(done_view, applied.get("statusSync"))

    fail(f"Unhandled orchestration phase: {phase}")


def run_cockpit_delivery_stream(
    root: Path, *, cockpit_status: bool = False, orchestrate: bool = False,
    phase: str | None = None, expected_subject: str | None = None,
    work_item: str | None = None, pr_number: int | None = None,
    close_issue: int | None = None, keep_issue_open: int | None = None,
    title: str | None = None, handshake_file: Path | None = None,
    source: bool = False, source_validator=None,
) -> int:
    try:
        if cockpit_status:
            report = build_cockpit_delivery_report(
                root, work_item=work_item, pr_number=pr_number,
                source=source, emit=emit_stream_event,
            )
        elif orchestrate:
            if not phase or not expected_subject:
                fail("--orchestrate requires --phase and --expected-subject")
            report = orchestrate_delivery(
                root, phase=phase, expected_subject=expected_subject,
                work_item=work_item, pr_number=pr_number,
                close_issue=close_issue, keep_issue_open=keep_issue_open,
                title=title, handshake_file=handshake_file,
                source=source, source_validator=source_validator,
                emit=emit_stream_event,
            )
        else:
            fail("Choose --cockpit-status or --orchestrate")
        emit_stream_event("result", report=report)
        return 2 if report["cockpitState"] == "BLOCKED" else 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        emit_stream_event("error", diagnostic=str(exc))
        return 2


def deliver(root: Path, *, status: bool = False, apply: bool = False,
            expected_state: str | None = None, expected_head: str | None = None,
            expected_base: str | None = None,
            expected_pr_content: str | None = None,
            pr_number: int | None = None,
            work_item: str | None = None,
            title: str | None = None, close_issue: int | None = None,
            keep_issue_open: int | None = None,
            authorize_pr: bool = False, approve_merge: bool = False,
            confirm_cleanup: bool = False) -> dict:
    if status == apply:
        fail("Choose exactly one of --status or --apply")
    if status:
        if work_item is not None:
            return delivery_status(root, pr_number, work_item=work_item)
        return delivery_status(root, pr_number)
    if (expected_state not in DELIVERY_STATES or not expected_head
            or not SHA_RE.fullmatch(expected_head)
            or not expected_base or not SHA_RE.fullmatch(expected_base)):
        fail("Apply requires an observed state, exact head, and exact base")
    if expected_pr_content is not None and (
        not isinstance(expected_pr_content, str)
        or not SHA256_RE.fullmatch(expected_pr_content)
    ):
        fail("Expected PR content digest must be a 64-character lowercase SHA-256")
    extra_kw = {"work_item": work_item} if work_item is not None else {}
    return apply_delivery(
        root, expected_state=expected_state, expected_head=expected_head,
        expected_base=expected_base, expected_pr_content=expected_pr_content,
        pr_number=pr_number, title=title,
        close_issue=close_issue, keep_issue_open=keep_issue_open,
        authorize_pr=authorize_pr,
        approve_merge=approve_merge, confirm_cleanup=confirm_cleanup,
        **extra_kw,
    )


def confirm_delivery_issue(root: Path, args: argparse.Namespace) -> bool:
    if (not getattr(args, "apply", False) or args.expected_state != "NEEDS_PR"
            or not args.authorize_pr_preparation
            or not args.expected_head or not SHA_RE.fullmatch(args.expected_head)
            or not args.expected_base or not SHA_RE.fullmatch(args.expected_base)
            or args.close_issue is not None or args.keep_issue_open is not None
            or args.json or not sys.stdin.isatty()):
        return True
    work_item = getattr(args, "work_item", None)
    report = (
        delivery_status(root, args.pr, work_item=work_item)
        if work_item is not None else delivery_status(root, args.pr)
    )
    subject = report.get("subject") or {}
    if (report["state"] != "NEEDS_PR" or subject.get("head") != args.expected_head
            or subject.get("base") != args.expected_base):
        fail("Delivery state changed; request fresh status before confirmation")
    issue = report.get("issue") or {}
    if issue.get("status") != "verified":
        print("Issue is not uniquely verified; no closing reference will be generated.",
              file=sys.stderr)
        return True
    number = issue["number"]
    print(f"Prepare PR for {subject['repo']} #{number}:\n"
          f"1. Create PR and close #{number} on merge\n"
          f"2. Create PR and keep #{number} open\n"
          "Any other input cancels PR preparation.", file=sys.stderr)
    try:
        choice = input("Choice [1/2]: ").strip()
    except EOFError:
        return False
    if choice == "1":
        args.close_issue = number
    elif choice == "2":
        args.keep_issue_open = number
    return choice in {"1", "2"}


def ship(root: Path, *, selector: str | None, title: str, base: str,
         allow_paths: list[str], risk: str = "standard",
         reviewed_head: str | None = None, prepare_pr: bool = False,
         close_issue: bool = False, dry_run: bool = False,
         doc_impact: str | None = None) -> dict:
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
    refuse_local_handoff_paths(allowed)
    for path in allowed:
        if path in {"CORE_BASELINE.json", "PROJECT_FORGE_BASELINE.json"}:
            fail("Baseline files are not allowed in ordinary feature delivery")
    require_no_active_blocker(root, selector)
    selected_spec, active_specs = select_spec(root, selector)
    initial = ensure_allowed_scope(root, base, allowed)
    branch = git(root, "branch", "--show-current")
    if not branch.startswith("work/") or branch == "work/":
        fail("Consumer ship requires a safe work-item branch")
    spec_snapshot = None
    if selected_spec is not None:
        spec_metadata = spec_status(root, selected_spec)
        if not spec_metadata["withinLimit"]:
            fail(f"Spec {selected_spec} exceeds {spec_metadata['maxLines']} lines")
        spec_snapshot = spec_metadata["sha256"]
        require_untracked_spec(root, selected_spec, allowed)
    before_working = working_tree_digests(root, allowed)
    validate_permanent_docs_impact(
        root, base_sha=base, selector=selector, selected_spec=selected_spec,
        active_specs=active_specs, spec_sha256=spec_snapshot,
        allow_paths=allowed, candidate_digests=before_working,
        doc_impact=doc_impact,
    )
    baseline_result = validate_baselines(root)
    candidate_paths = sorted(set(initial["changedPaths"]) | set(allowed))
    before_head = initial["head"]
    before_index = staged_index_digests(root, allowed)
    before_tree = committed_tree_digests(root, before_head, allowed)
    before_visible = scoped_changed_paths(root, allowed)
    secret_scan = scan_candidate_blobs(root, base, before_head, allowed)
    if close_issue and selector is None:
        fail("--close-issue requires an Issue selector")
    tests = run_declared_tests(root)
    require_no_active_blocker(root, selector)
    if (git(root, "rev-parse", "HEAD") != before_head
            or staged_index_digests(root, allowed) != before_index
            or committed_tree_digests(root, before_head, allowed) != before_tree
            or working_tree_digests(root, allowed) != before_working
            or scoped_changed_paths(root, allowed) != before_visible):
        fail("CANDIDATE_CHANGED_DURING_VALIDATION")
    verify_spec_selection(
        root, selector, selected_spec, active_specs, spec_snapshot,
    )
    if dry_run:
        return {"status": "DRY_RUN", "head": before_head,
                "scope": candidate_paths, "baselineChecks": baseline_result,
                "secretScan": secret_scan, "tests": tests,
                "sessionWarning": session_warning(root),
                "gitWrites": False, "githubWrites": False}
    head = before_head
    changed = changed_paths(root)
    staged_changes = set(changed["staged"]) | set(changed["unstaged"])
    staged_changes.update(set(changed["untracked"]) & set(allowed))
    if staged_changes:
        verify_spec_selection(
            root, selector, selected_spec, active_specs, spec_snapshot,
        )
        refuse_local_handoff_paths(staged_changes)
        paths_to_add = [
            p for p in sorted(staged_changes)
            if (root / p).exists() or p in changed["unstaged"]
        ]
        if paths_to_add:
            git(root, "add", "--", *paths_to_add)
        if staged_index_digests(root, allowed) != before_working:
            fail("Index changed during candidate staging")
        verify_spec_selection(
            root, selector, selected_spec, active_specs, spec_snapshot,
        )
        refuse_local_handoff_paths(changed_paths(root)["staged"])
        require_no_active_blocker(root, selector)
        git(root, "commit", "-m", title.strip(), "-m",
            "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>")
        head = git(root, "rev-parse", "HEAD")
        post_commit = scoped_changed_paths(root, allowed)
        if (committed_tree_digests(root, head, allowed) != before_working
                or post_commit["staged"] or post_commit["unstaged"]
                or post_commit["untracked"]):
            fail("Candidate changed during commit or commit hooks")
    elif head == base:
        fail("No staged, unstaged, untracked, or committed delivery change exists")
    verify_spec_selection(
        root, selector, selected_spec, active_specs, spec_snapshot,
    )
    commits, delivered_paths = committed_paths(root, base, head)
    if not commits:
        fail("No new delivery commit exists")
    if set(delivered_paths) - set(allowed):
        fail("Committed path escaped the allow-list")
    receipt = write_receipt(
        root, selector, branch, base, head, delivered_paths, risk,
        validated_spec=(selected_spec, spec_snapshot),
    )
    return {"status": "LOCAL_COMMIT_READY", "head": head, "branch": branch,
            "scope": delivered_paths, "commits": commits, "receipt": receipt,
            "sessionWarning": session_warning(root),
            "nextSteps": ship_next_steps(receipt)}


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
    return "sha512-" + base64.b64encode(digest).decode("ascii")


def verified_package_target(root: Path, installed: dict, version: str | None = None) -> dict:
    package = "@mriekki/project-forge"
    if (installed.get("schemaVersion") not in (1, 2)
            or installed.get("package") != package
            or not VERSION_RE.fullmatch(str(installed.get("version", "")))
            or not re.fullmatch(r"[a-z0-9-]{1,100}", str(installed.get("profile", "")))
            or not isinstance(installed.get("components"), dict)
            or "core" not in installed["components"]):
        fail("Package-managed Project baseline is unavailable or invalid")
    if version is not None and not VERSION_RE.fullmatch(version):
        fail("Version must have X.Y.Z form")
    public_repo = "mriekki/project-forge-platform"
    prefix = "repos/" + public_repo

    def public_json(endpoint: str) -> dict:
        value = gh_json(root, public_repo, [
            "api", "--hostname", "github.com", "--method", "GET", endpoint,
        ])
        if not isinstance(value, dict):
            fail("Pinned public package evidence is invalid")
        return value

    branch = public_json(prefix + "/branches/main")
    commit = (branch.get("commit") or {}).get("sha")
    if not isinstance(commit, str) or not SHA_RE.fullmatch(commit):
        fail("Public stable descriptor commit is unavailable")

    def public_bytes(relative: str) -> bytes:
        result = public_json(prefix + "/contents/" + relative + "?ref=" + commit)
        if result.get("type") != "file" or result.get("encoding") != "base64":
            fail("Pinned public package evidence is unavailable")
        try:
            return base64.b64decode("".join(result["content"].split()), validate=True)
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("Pinned public package evidence is malformed") from exc

    def parse(data: bytes) -> dict:
        try:
            value = json.loads(data)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("Pinned public package evidence is malformed") from exc
        if not isinstance(value, dict):
            fail("Pinned public package evidence is malformed")
        return value

    descriptor = parse(public_bytes("chatgpt/current.json"))
    generation = descriptor.get("generation")
    if not isinstance(generation, dict):
        fail("Stable descriptor generation is invalid")
    stable = generation.get("packageVersion")
    profiles = generation.get("optionalProfiles", [])
    if (descriptor.get("schemaVersion") != 1 or descriptor.get("channel") != "stable"
            or generation.get("package") != package
            or not isinstance(stable, str) or not VERSION_RE.fullmatch(stable)
            or not isinstance(profiles, list)
            or installed["profile"] not in [generation.get("profile"), *profiles]):
        fail("Stable package/profile evidence does not match the installed Project")
    snapshot = descriptor.get("snapshotPath")
    documents = descriptor.get("documents")
    required = {
        "ADMIN.md", "EXISTING_PROJECT.md", "NEW_PROJECT.md", "ONBOARDING.md",
        "PROJECT_INSTRUCTIONS.md", "PROJECT_RULES.md", "USER_PROFILE.schema.json",
    }
    if (not isinstance(snapshot, str) or not re.fullmatch(r"chatgpt/contracts/v[0-9]+", snapshot)
            or not isinstance(documents, list) or len(documents) != len(required)
            or any(not isinstance(doc, dict) for doc in documents)
            or {doc.get("path") for doc in documents} != {snapshot + "/" + name for name in required}):
        fail("Immutable contract descriptor is invalid")
    for doc in documents:
        digest = doc.get("sha256")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            fail("Immutable contract descriptor digest is invalid")
        if sha256(public_bytes(doc["path"])) != digest:
            fail("Immutable contract digest mismatch")
    target = version or stable
    if tuple(map(int, target.split("."))) < tuple(map(int, installed["version"].split("."))):
        fail("Package downgrade is not supported")
    receipt = parse(public_bytes("release/receipts/" + target + ".json"))
    artifact = receipt.get("artifact")
    publication = receipt.get("publication")
    source = receipt.get("source")
    components = receipt.get("components")
    identity = receipt.get("package")
    if (receipt.get("schemaVersion") not in (2, 3) or not isinstance(identity, dict)
            or identity.get("name") != package or identity.get("version") != target
            or not SHA_RE.fullmatch(str(receipt.get("platformSource", "")))
            or not isinstance(publication, dict) or publication.get("registryIdentity") != "verified"
            or publication.get("neutralNpxSmoke") != "verified"
            or publication.get("publisher") != "github-oidc"
            or not isinstance(publication.get("provenance"), dict)
            or publication["provenance"].get("signed") is not True
            or not isinstance(artifact, dict)
            or not SHA256_RE.fullmatch(str(artifact.get("releaseCandidateSha256", "")))
            or not valid_sha512_integrity(artifact.get("registryIntegrity"))
            or not SHA_RE.fullmatch(str(artifact.get("registryShasum", "")))
            or not isinstance(components, dict)
            or any(not isinstance(components.get(key), dict)
                   or not SHA_RE.fullmatch(str(components[key].get("revision", "")))
                   for key in installed["components"])
            or not isinstance(source, dict)
            or not VERSION_RE.fullmatch(str(source.get("previousVersion", "")))
            or not SHA256_RE.fullmatch(str(source.get("previousReceiptSha256", "")))):
        fail("Published package receipt identity evidence is incomplete")
    if sha256(public_bytes("release/receipts/" + source["previousVersion"] + ".json")) != source["previousReceiptSha256"]:
        fail("Published package receipt predecessor digest mismatch")
    npm = shutil.which("npm")
    if not npm:
        fail("npm is required to verify the exact package identity")
    with external_temp_dir(root) as cache:
        result = run(
            [npm, "view", package + "@" + target, "version", "dist.integrity",
             "dist.shasum", "--json"], root, timeout=60, check=False,
            env={"npm_config_cache": cache},
        )
        if result.returncode:
            fail("Exact package registry identity is unavailable")
        try:
            registry = json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError("Exact package registry identity is invalid") from exc
    if (not isinstance(registry, dict) or registry.get("version") != target
            or registry.get("dist.integrity") != artifact["registryIntegrity"]
            or registry.get("dist.shasum") != artifact["registryShasum"]):
        fail("Exact package registry identity differs from the published receipt")
    return {"version": target, "integrity": artifact["registryIntegrity"],
            "publicCommit": commit, "stableVersion": stable,
            "components": {key: components[key]["revision"] for key in installed["components"]}}


def update_file_state(root: Path, relative: str) -> dict | None:
    path = root / safe_relative(relative)
    refuse_symlink_components(root, path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        fail("Update candidate must be a regular file: " + relative)
    return {
        "sha256": sha256_file(path),
        "mode": "100755" if info.st_mode & 0o111 else "100644",
    }


def committed_update_state(root: Path, commit: str, relative: str) -> dict | None:
    raw = subprocess_bytes(root, "--literal-pathspecs", "ls-tree", "-z", commit, "--", relative)
    if not raw:
        return None
    rows = raw.split(b"\0")
    if len(rows) != 2 or rows[1]:
        fail("Update candidate Git path is ambiguous")
    try:
        metadata, name = rows[0].split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        name_text = name.decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Update candidate Git path is malformed") from exc
    if name_text != relative or kind != "blob" or mode not in {"100644", "100755"}:
        fail("Update candidate must be a regular tracked file: " + relative)
    return {"sha256": sha256(subprocess_bytes(root, "cat-file", "blob", oid)), "mode": mode}


def index_update_state(root: Path, relative: str) -> dict | None:
    raw = subprocess_bytes(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", relative)
    if not raw:
        return None
    rows = raw.split(b"\0")
    if len(rows) != 2 or rows[1]:
        fail("Update index path is ambiguous or unmerged")
    try:
        metadata, name = rows[0].split(b"\t", 1)
        mode, oid, stage = metadata.decode("ascii").split(" ")
        name_text = name.decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Update index path is malformed") from exc
    if name_text != relative or stage != "0" or mode not in {"100644", "100755"}:
        fail("Update index contains an unsupported file: " + relative)
    return {"sha256": sha256(subprocess_bytes(root, "cat-file", "blob", oid)), "mode": mode}


def update_managed_paths(root: Path) -> set[str]:
    result: set[str] = set()
    for relative in (
        "CORE_BASELINE.json", "DEPLOYMENT_BASELINE.json", "AUTHENTICATION_BASELINE.json",
        "FEEDBACK_BASELINE.json", "RELEASE_NOTES_BASELINE.json",
    ):
        path = root / relative
        refuse_symlink_components(root, path)
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rows = data["managedPaths"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError("Update managed baseline is invalid: " + relative) from exc
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("path"), str) for row in rows
        ):
            fail("Update managed baseline paths are invalid: " + relative)
        result.update(safe_relative(row["path"]) for row in rows)
    return result


@contextmanager
def reconstruct_package_update(root: Path, base: str, target: dict):
    if not SHA_RE.fullmatch(base):
        fail("Exact update base commit is required")
    if not VERSION_RE.fullmatch(str(target.get("version", ""))):
        fail("Verified update version is invalid")
    if not valid_sha512_integrity(target.get("integrity")):
        fail("Verified update integrity is invalid")
    npm = shutil.which("npm")
    if not npm:
        fail("npm is required to reconstruct the update")
    with external_temp_dir(root) as holder_name:
        holder = Path(holder_name)
        candidate = holder / "candidate"
        cache = holder / "npm-cache"
        cloned = run(
            ["git", "-c", "core.autocrlf=false", "clone", "--quiet", "--no-hardlinks",
             "--no-checkout", "--", str(root), str(candidate)],
            root, timeout=300, check=False,
        )
        if cloned.returncode:
            fail("Unable to reconstruct the update in an isolated checkout")
        switched = run(["git", "switch", "--detach", base], candidate, timeout=120, check=False)
        if switched.returncode or git(candidate, "rev-parse", "HEAD") != base:
            fail("Isolated update checkout does not match the verified base")
        original_managed = update_managed_paths(candidate)
        packed = run(
            [npm, "pack", "@mriekki/project-forge@" + target["version"], "--ignore-scripts",
             "--json", "--pack-destination", str(holder)],
            root, timeout=180, check=False, env={"npm_config_cache": str(cache)},
        )
        if packed.returncode:
            fail("Unable to fetch the exact update package")
        try:
            values = json.loads(packed.stdout)
            filename = values[0]["filename"]
        except (ValueError, TypeError, IndexError, KeyError) as exc:
            raise ValueError("Exact package download response is invalid") from exc
        if (not isinstance(filename, str) or Path(filename).name != filename
                or filename in {"", ".", ".."}):
            fail("Exact package download filename is unsafe")
        tarball = holder / filename
        if tarball.is_symlink() or not tarball.is_file():
            fail("Exact package archive is unavailable")
        if npm_integrity(tarball) != target["integrity"]:
            fail("Package archive SHA-512 integrity mismatch")
        if package_version_from_tarball(tarball) != target["version"]:
            fail("Package archive version differs from the verified target")
        applied = run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "update-package",
             "--root", str(candidate), "--tarball", str(tarball), "--version",
             target["version"], "--expected-integrity", target["integrity"], "--apply"],
            root, timeout=1200, check=False, env={"npm_config_cache": str(cache)},
        )
        if applied.returncode:
            fail("Isolated package update failed; inspect the verified package and baseline")
        after_package = changed_paths(candidate)
        package_paths = set(after_package["staged"] + after_package["unstaged"] + after_package["untracked"])
        package_paths.update(
            path for path in original_managed | update_managed_paths(candidate)
            if committed_update_state(candidate, base, path) != update_file_state(candidate, path)
        )
        package_states = {path: update_file_state(candidate, path) for path in package_paths}
        package_root = holder / "package-state"
        for path, state in package_states.items():
            if state is not None:
                destination = package_root / safe_relative(path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(candidate / path, destination)
                destination.chmod(0o755 if state["mode"] == "100755" else 0o644)
        migration = migrate_consumer(candidate, apply=True)
        if migration.get("archivedLegacySpec") is not None:
            fail("Legacy spec archival cannot be included in an update reconstruction")
        after_migration = changed_paths(candidate)
        paths = sorted(package_paths | set(
            after_migration["staged"] + after_migration["unstaged"] + after_migration["untracked"]
        ) | {safe_relative(item["path"]) for item in migration.get("changes", [])})
        base_states = {path: committed_update_state(candidate, base, path) for path in paths}
        final_states = {path: update_file_state(candidate, path) for path in paths}
        yield {
            "root": candidate, "packageRoot": package_root, "paths": paths, "base": base_states,
            "package": {path: package_states.get(path, base_states[path]) for path in paths},
            "final": final_states,
            "scope": [path for path in paths if base_states[path] != final_states[path]],
        }


def refuse_source_package_update(root: Path) -> None:
    source_registry = root / "config/platform-development.json"
    if source_registry.is_symlink():
        fail("Source workspace registry symlink refused")
    if source_registry.is_file():
        try:
            registry = json.loads(source_registry.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Workspace registry is invalid") from exc
        if isinstance(registry, dict) and registry.get("kind") == "project-forge-internal-development-registry":
            fail("Source is not a consumer package-update workspace")


def update_component_attribution(root: Path, base: str, candidate_root: Path,
                                 paths: list[str]) -> dict[str, str]:
    """Only attribute paths named by verified component baseline inventories."""
    groups: dict[str, set[str]] = {}
    for name in ("core", "deployment", "authentication", "feedback", "release-notes"):
        baseline = name.upper().replace("-", "_") + "_BASELINE.json"
        inventories = []
        try:
            if committed_update_state(root, base, baseline) is not None:
                inventories.append(json.loads(subprocess_bytes(root, "show", base + ":" + baseline)))
            file = candidate_root / baseline
            refuse_symlink_components(candidate_root, file)
            if file.is_file():
                inventories.append(json.loads(file.read_text(encoding="utf-8")))
            for data in inventories:
                rows = data.get("managedPaths")
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("path"), str):
                        relative = safe_relative(row["path"])
                        groups.setdefault(relative, set()).add(name)
            if inventories:
                groups.setdefault(baseline, set()).add(name)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            # Metadata grouping is advisory; no guessed attribution.
            for names in groups.values():
                names.discard(name)
    return {path: next(iter(groups[path])) if len(groups.get(path, set())) == 1 else "unclassified"
            for path in paths}


@contextmanager
def observe_package_update(root: Path, version: str | None = None,
                           expected_integrity: str | None = None):
    root = root.resolve()
    state = git_state(root)
    refuse_source_package_update(root)
    repo = verified_origin(root)
    if git_operations_active(root):
        fail("A Git operation is in progress")
    base = local_branch_sha(root, "main")
    if (base is None or live_branch_sha(root, "main") != base
            or git(root, "rev-parse", "--verify", "refs/remotes/origin/main", check=False) != base):
        fail("Local main and its origin tracking reference must match live origin/main")
    try:
        installed = json.loads(subprocess_bytes(root, "show", base + ":PROJECT_FORGE_BASELINE.json"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Committed Project Forge baseline is unavailable or invalid") from exc
    if not isinstance(installed, dict):
        fail("Committed Project Forge baseline is invalid")
    target = verified_package_target(root, installed, version)
    if expected_integrity is not None and expected_integrity != target["integrity"]:
        fail("Expected integrity differs from the verified published package")
    branch = "work/project-forge-update-" + target["version"]
    subject = "pf-update-" + target["version"]
    if state["branch"] not in {"main", branch}:
        fail("Select main or the matching Project Forge update branch")
    branches = worktree_branches(root)
    if branch in branches and branches[branch] != str(root):
        fail("The matching update branch is checked out in another worktree")
    head = state["head"]
    committed = head != base
    if committed:
        if state["branch"] != branch:
            fail("Update checkout differs from the verified main base")
        parents = git(root, "rev-list", "--parents", "-n", "1", head).split()
        title = git(root, "log", "-1", "--format=%s", head)
        if parents != [head, base] or title != "Upgrade Project Forge to " + target["version"]:
            fail("Update branch contains unexpected commits")
    receipt = load_receipt(root, subject)
    if receipt is not None and (
        receipt.get("kind") != "package-update" or receipt["repo"].lower() != repo.lower()
        or receipt["branch"] != branch or receipt["base"] != base
        or receipt["head"] != local_branch_sha(root, branch)
        or receipt["integrity"] != target["integrity"]
    ):
        fail("Existing update receipt does not match the observed checkout")
    with reconstruct_package_update(root, base, target) as candidate:
        candidate_root = candidate["root"]
        umbrella_path = candidate_root / "PROJECT_FORGE_BASELINE.json"
        refuse_symlink_components(candidate_root, umbrella_path)
        try:
            umbrella = json.loads(umbrella_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Reconstructed Project Forge baseline is unavailable or invalid") from exc
        if (not isinstance(umbrella, dict)
                or umbrella.get("package") != installed.get("package")
                or umbrella.get("version") != target["version"]
                or umbrella.get("profile") != installed.get("profile")
                or not isinstance(umbrella.get("components"), dict)
                or set(umbrella["components"]) != set(installed["components"])
                or any(not isinstance(umbrella["components"].get(key), dict)
                       or umbrella["components"][key].get("revision") != revision
                       for key, revision in target["components"].items())):
            fail("Reconstructed package profile or component identity differs from the published receipt")
        if committed_update_state(root, base, "PROJECT_BOOTSTRAP.json") is not None:
            bootstrap_path = candidate_root / "PROJECT_BOOTSTRAP.json"
            refuse_symlink_components(candidate_root, bootstrap_path)
            try:
                bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
                selected = bootstrap["generation"]["project-forge"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError("Reconstructed bootstrap package identity is invalid") from exc
            if (not isinstance(selected, dict) or selected.get("package") != installed["package"]
                    or selected.get("version") != target["version"]
                    or selected.get("profile") != installed["profile"]
                    or selected.get("integrity") != target["integrity"]):
                fail("Reconstructed bootstrap package identity differs from the verified target")
        if not validate_baselines(candidate_root, allow_standalone=True):
            fail("Managed-baseline verification is unavailable in the reconstructed candidate")
        paths = candidate["paths"]
        allowed = set(paths)
        changed = changed_paths(root)
        unexpected = set(changed["staged"] + changed["unstaged"] + changed["untracked"]) - allowed
        if unexpected:
            fail("Unrelated worktree or index changes prevent the update: " + ", ".join(sorted(unexpected)))
        if committed:
            _, delivered = committed_paths(root, base, head)
            if set(delivered) != set(candidate["scope"]):
                fail("Update commit scope differs from the verified candidate")
            for path in paths:
                if committed_update_state(root, head, path) != candidate["final"][path]:
                    fail("Update commit differs from the verified candidate: " + path)
            if any(changed.values()):
                fail("Committed update checkout contains additional changes")
        else:
            for path in paths:
                permitted = (candidate["base"][path], candidate["package"][path], candidate["final"][path])
                if update_file_state(root, path) not in permitted or index_update_state(root, path) not in permitted:
                    fail("Update path differs from the verified candidate: " + path)
        if receipt is not None:
            receipt_head = receipt["head"]
            parents = git(root, "rev-list", "--parents", "-n", "1", receipt_head).split()
            title = git(root, "log", "-1", "--format=%s", receipt_head)
            _, delivered = committed_paths(root, base, receipt_head)
            if (any(changed.values()) or parents != [receipt_head, base]
                    or title != "Upgrade Project Forge to " + target["version"]
                    or set(receipt["scope"]) != set(candidate["scope"])
                    or set(delivered) != set(candidate["scope"])
                    or any(committed_update_state(root, receipt_head, path) != candidate["final"][path]
                           for path in paths)):
                fail("Existing update receipt differs from the verified candidate")
        operations = []
        for path in paths:
            before, after = candidate["base"][path], candidate["final"][path]
            if before == after:
                continue
            operation = "add" if before is None else "delete" if after is None else "modify"
            operations.append({"path": path, "operation": operation})
        baseline_names = {
            "PROJECT_FORGE_BASELINE.json", "PROJECT_BOOTSTRAP.json", "CORE_BASELINE.json",
            "DEPLOYMENT_BASELINE.json", "AUTHENTICATION_BASELINE.json",
            "FEEDBACK_BASELINE.json", "RELEASE_NOTES_BASELINE.json",
        }
        baseline_deltas = [
            {"path": path, "before": candidate["base"][path], "after": candidate["final"][path]}
            for path in paths if path in baseline_names and candidate["base"][path] != candidate["final"][path]
        ]
        counts = {operation: sum(row["operation"] == operation for row in operations)
                  for operation in ("add", "modify", "delete")}
        workspace_id = sha256(os.fsencode(str(root)))
        # Include exact worktree/index evidence for a reviewed resume, not just the version.
        observed = {path: {"worktree": update_file_state(root, path),
                           "index": index_update_state(root, path)} for path in paths}
        for path, values in observed.items():
            if committed:
                if any(value != candidate["final"][path] for value in values.values()):
                    fail("Update checkout changed during preview")
            else:
                permitted = (candidate["base"][path], candidate["package"][path], candidate["final"][path])
                if any(value not in permitted for value in values.values()):
                    fail("Update checkout changed during preview")
        if (git(root, "branch", "--show-current") != state["branch"]
                or git(root, "rev-parse", "HEAD") != state["head"]
                or local_branch_sha(root, "main") != base):
            fail("Verified update checkout changed during preview")
        update_branch_head = local_branch_sha(root, branch)
        candidate["observedReview"] = observed
        digest_basis = {
            "schemaVersion": 1, "workspaceId": workspace_id, "repo": repo.lower(),
            "base": base, "checkoutBranch": state["branch"], "checkoutHead": state["head"],
            "version": target["version"], "integrity": target["integrity"],
            "publicCommit": target["publicCommit"], "stableVersion": target.get("stableVersion"),
            "profile": installed["profile"], "installedVersion": installed["version"],
            "components": target["components"], "branch": branch, "updateBranchHead": update_branch_head,
            "scope": sorted(candidate["scope"]), "candidateBase": candidate["base"],
            "candidatePackage": candidate["package"], "candidateFinal": candidate["final"],
            "observed": observed,
        }
        payload = {
            "previewSchemaVersion": 1,
            "previewDigest": sha256(json.dumps(digest_basis, sort_keys=True, separators=(",", ":")).encode("utf-8")),
            "workspaceId": workspace_id, "installedVersion": installed["version"],
            "profile": installed["profile"], "checkoutBranch": state["branch"],
            "checkoutHead": state["head"], "updateBranchHead": update_branch_head, "operationCounts": counts,
            "componentRevisions": [{"component": name,
                                   "before": installed["components"][name].get("revision"),
                                   "after": revision} for name, revision in sorted(target["components"].items())],
            "operationComponents": update_component_attribution(root, base, candidate_root,
                                                                  [row["path"] for row in operations]),
            "status": "READY" if receipt is not None else (
                "PREVIEW" if operations or any(changed.values()) else "NOOP"
            ),
            "version": target["version"], "integrity": target["integrity"],
            "publicCommit": target["publicCommit"], "stableVersion": target.get("stableVersion"),
            "repo": repo, "base": base,
            "branch": branch, "subject": subject, "head": receipt["head"] if receipt else head,
            "resumable": bool(committed or any(changed.values())),
            "operations": operations, "baselineDeltas": baseline_deltas, "writes": False,
            "verifiedReceipt": ({key: receipt[key] for key in
                                 ("kind", "subject", "repo", "branch", "base", "head", "integrity")}
                                if receipt is not None else None),
        }
        yield payload, candidate


def materialize_update_file(root: Path, relative: str, before: dict | None,
                            after: dict | None, source: Path) -> None:
    relative = safe_relative(relative)
    if update_file_state(root, relative) != before:
        fail("Update path changed before application: " + relative)
    if before == after:
        return
    destination = root / relative
    if after is None:
        destination.unlink()
        return
    if update_file_state(source, relative) != after:
        fail("Reconstructed update file changed: " + relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    refuse_symlink_components(root, destination)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".forge-update-", delete=False) as stream:
            temporary = Path(stream.name)
            with (source / relative).open("rb") as incoming:
                shutil.copyfileobj(incoming, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o755 if after["mode"] == "100755" else 0o644)
        if sha256_file(temporary) != after["sha256"]:
            fail("Reconstructed update file changed while copying: " + relative)
        if update_file_state(root, relative) != before:
            fail("Update path changed during application: " + relative)
        os.replace(temporary, destination)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def check_update_checkout(root: Path, branch: str, head: str, candidate: dict,
                          index: dict[str, dict | None]) -> None:
    if git_operations_active(root) or git(root, "branch", "--show-current") != branch:
        fail("Update checkout changed during application")
    if git(root, "rev-parse", "HEAD") != head:
        fail("Update HEAD changed during application")
    changes = changed_paths(root)
    unexpected = set(changes["staged"] + changes["unstaged"] + changes["untracked"]) - set(candidate["paths"])
    if unexpected:
        fail("Unrelated changes appeared during update: " + ", ".join(sorted(unexpected)))
    for path in candidate["paths"]:
        if index_update_state(root, path) != index[path]:
            fail("Update index changed during application: " + path)
        if update_file_state(root, path) not in (
            candidate["base"][path], candidate["package"][path], candidate["final"][path],
        ):
            fail("Update path changed during application: " + path)


UPDATE_STAGES = ("observe", "prepare_branch", "apply_package", "migrate_consumer",
                 "apply_readiness", "verify_update", "commit_and_receipt")


@contextmanager
def package_update_mutex(root: Path, *, apply: bool):
    """Serialize native updates using only an OS-held lock; no durable operation state."""
    root = root.resolve()
    # Check eligibility before creating even an empty Git metadata file.
    git_state(root)
    refuse_source_package_update(root)
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if not common.is_absolute() or not common.is_dir() or common.is_symlink():
        fail("Cannot coordinate update in verified Git metadata")
    lock = common / "project-forge-update.lock"
    if lock.is_symlink():
        fail("Update coordination path is unsafe")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = None
    try:
        try:
            fd = os.open(lock, flags | (os.O_CREAT if apply else 0), 0o600)
        except FileNotFoundError:
            if apply:
                raise
            # Status on a never-updated workspace must create nothing.
            yield
            return
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0
                or not os.path.samestat(info, lock.lstat())):
            fail("Update coordination path is unsafe")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            elif os.name == "posix":
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                fail("Update coordination is unsupported on this host")
        except OSError as exc:
            raise ValueError("Another package update may be active; refresh after it finishes") from exc
        yield
    finally:
        if fd is not None:
            # Closing the descriptor releases the lock, including process exit.
            # Never delete the inode: another process may already have opened it.
            os.close(fd)


def update_workflow(root: Path, *, apply: bool = False, version: str | None = None,
                    expected_integrity: str | None = None, expected_preview: str | None = None,
                    progress=None) -> dict:
    try:
        with package_update_mutex(root, apply=apply):
            return _update_workflow_locked(root, apply=apply, version=version,
                                           expected_integrity=expected_integrity,
                                           expected_preview=expected_preview, progress=progress)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return {"status": "FAILED", "error": str(exc), "failedStep": "observe",
                "completedSteps": [], "recoverable": True,
                "nextAction": "Refresh status after resolving the workspace or active update."}


def _update_workflow_locked(root: Path, *, apply: bool, version: str | None,
                            expected_integrity: str | None, expected_preview: str | None,
                            progress=None) -> dict:
    completed: list[str] = []
    step = "observe"
    preview: dict = {}

    def emit(stage, state):
        if progress is not None:
            progress(stage, state)

    def complete(stage):
        completed.append(stage)
        emit(stage, "completed")

    try:
        emit(step, "started")
        with observe_package_update(root, version, expected_integrity) as (preview, candidate):
            if expected_preview is not None and (not SHA256_RE.fullmatch(expected_preview)
                    or expected_preview != preview.get("previewDigest")):
                fail("Verified update preview changed; refresh and confirm again")
            emit(step, "completed")
            if not apply or preview["status"] in {"NOOP", "READY"}:
                return {**preview, "completedSteps": completed, "failedStep": None}
            root = root.resolve()
            base, branch, head = preview["base"], preview["branch"], preview["head"]
            original_branch = git(root, "branch", "--show-current")
            if (original_branch != preview["checkoutBranch"] or git(root, "rev-parse", "HEAD") != preview["checkoutHead"]
                    or local_branch_sha(root, "main") != base or live_branch_sha(root, "main") != base
                    or local_branch_sha(root, branch) != preview["updateBranchHead"]):
                fail("Verified update checkout changed; refresh and confirm again")
            index = {path: index_update_state(root, path) for path in candidate["paths"]}
            if expected_preview is not None and any(
                {"worktree": update_file_state(root, path), "index": index[path]} != candidate["observedReview"][path]
                for path in candidate["paths"]
            ):
                fail("Verified update file state changed; refresh and confirm again")
            step = "prepare_branch"
            emit(step, "started")
            if original_branch != branch:
                branch_head = local_branch_sha(root, branch)
                if branch_head not in {None, base}:
                    if any(changed_paths(root).values()):
                        fail("The existing update branch cannot accept dirty main changes")
                    parents = git(root, "rev-list", "--parents", "-n", "1", branch_head).split()
                    title = git(root, "log", "-1", "--format=%s", branch_head)
                    _, committed_scope = committed_paths(root, base, branch_head)
                    if (parents != [branch_head, base]
                            or title != "Upgrade Project Forge to " + preview["version"]
                            or set(committed_scope) != set(candidate["scope"])
                            or any(committed_update_state(root, branch_head, path) != candidate["final"][path]
                                   for path in candidate["paths"])):
                        fail("Existing update branch contains unexpected commits")
                check_update_checkout(root, original_branch, head, candidate, index)
                args = ["switch", branch] if branch_head is not None else ["switch", "-c", branch]
                result = run(["git", *args], root, timeout=60, check=False)
                if result.returncode:
                    fail("Unable to create or switch to the verified update branch")
                head = branch_head or base
                index = {path: index_update_state(root, path) for path in candidate["paths"]}
            check_update_checkout(root, branch, head, candidate, index)
            complete(step)
            if head == base:
                step = "apply_package"
                emit(step, "started")
                for path in candidate["paths"]:
                    check_update_checkout(root, branch, head, candidate, index)
                    current = update_file_state(root, path)
                    if current in (candidate["package"][path], candidate["final"][path]):
                        continue
                    if current != candidate["base"][path]:
                        fail("Package update cannot resume from this path state: " + path)
                    materialize_update_file(
                        root, path, current, candidate["package"][path], candidate["packageRoot"],
                    )
                complete(step)
                step = "migrate_consumer"
                emit(step, "started")
                for path in candidate["paths"]:
                    check_update_checkout(root, branch, head, candidate, index)
                    current = update_file_state(root, path)
                    if current == candidate["final"][path]:
                        continue
                    if current != candidate["package"][path]:
                        fail("Migration cannot resume from this path state: " + path)
                    materialize_update_file(root, path, current, candidate["final"][path], candidate["root"])
                complete(step)
            else:
                complete("apply_package")
                complete("migrate_consumer")
            check_update_checkout(root, branch, head, candidate, index)
            if any(update_file_state(root, path) != candidate["final"][path] for path in candidate["paths"]):
                fail("Update tree differs from the verified candidate")
            step = "apply_readiness"
            emit(step, "started")
            checks = validate_baselines(root, allow_standalone=True)
            if not checks:
                fail("Managed-baseline verification is unavailable")
            scan_candidate_blobs(root, base, head, candidate["scope"])
            readiness = root / "tools/project-forge-setup/readiness.py"
            refuse_symlink_components(root, readiness)
            if not readiness.is_file():
                fail("Managed readiness helper is unavailable")
            result = run([sys.executable, "-B", str(readiness), "--root", str(root), "apply", "--setup"],
                         root, timeout=120, check=False)
            try:
                readiness_report = json.loads(result.stdout)
                console = readiness_report["actions"]["console"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError("Managed readiness response is invalid") from exc
            if (result.returncode or not isinstance(console, dict)
                    or console.get("state") not in {"not-applicable", "already-complete", "completed"}):
                fail("Managed readiness needs action; inspect setup readiness before retrying")
            if preview["resumable"] and console.get("state") == "already-complete":
                console = {**console, "reloadSuggested": True}
            complete(step)
            step = "verify_update"
            emit(step, "started")
            check_update_checkout(root, branch, head, candidate, index)
            validate_baselines(root, allow_standalone=True)
            scan_candidate_blobs(root, base, head, candidate["scope"])
            run_declared_tests(root)
            check_update_checkout(root, branch, head, candidate, index)
            if (local_branch_sha(root, "main") != base or live_branch_sha(root, "main") != base
                    or any(update_file_state(root, path) != candidate["final"][path] for path in candidate["paths"])):
                fail("Update candidate or main changed during verification")
            complete(step)
            step = "commit_and_receipt"
            emit(step, "started")
            if head == base:
                if not candidate["scope"]:
                    if candidate["paths"]:
                        git(root, "--literal-pathspecs", "add", "-A", "--", *candidate["paths"])
                    if any(changed_paths(root).values()):
                        fail("Update cleanup left uncommitted changes")
                    return {**preview, "status": "NOOP", "writes": True,
                            "completedSteps": completed, "failedStep": None,
                            "readiness": console}
                git(root, "--literal-pathspecs", "add", "-A", "--", *candidate["paths"])
                for path in candidate["paths"]:
                    if index_update_state(root, path) != candidate["final"][path]:
                        fail("Update index differs from the verified candidate: " + path)
                changes = changed_paths(root)
                if changes["unstaged"] or changes["untracked"] or set(changes["staged"]) != set(candidate["scope"]):
                    fail("Update staging differs from the verified candidate")
                git(root, "commit", "-m", "Upgrade Project Forge to " + preview["version"])
                head = git(root, "rev-parse", "HEAD")
            parents = git(root, "rev-list", "--parents", "-n", "1", head).split()
            _, paths = committed_paths(root, base, head)
            if (parents != [head, base] or set(paths) != set(candidate["scope"])
                    or any(committed_update_state(root, head, path) != candidate["final"][path]
                           for path in candidate["paths"])
                    or any(changed_paths(root).values())):
                fail("Update commit differs from the verified candidate")
            receipt = write_receipt(
                root, preview["subject"], branch, base, head, candidate["scope"], "standard",
                validated_spec=(None, None), kind="package-update",
                package_integrity=preview["integrity"],
            )
            complete(step)
            return {**preview, "status": "READY", "head": head, "writes": True,
                    "receipt": receipt, "readiness": console,
                    "verifiedReceipt": {key: receipt[key] for key in
                                        ("kind", "subject", "repo", "branch", "base", "head", "integrity")},
                    "completedSteps": completed, "failedStep": None}
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return {**preview, "status": "FAILED", "error": str(exc),
                "completedSteps": completed, "failedStep": step, "recoverable": True,
                "nextAction": "Inspect the error, then retry with the same version and integrity."}
    except KeyboardInterrupt:
        return {**preview, "status": "FAILED", "error": "Update interrupted",
                "completedSteps": completed, "failedStep": step, "recoverable": True,
                "nextAction": "Retry with the same version and integrity."}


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


def incoming_workflow_rules(package_root: Path) -> str | None:
    def package_file(relative: str) -> Path:
        relative = safe_relative(relative)
        path = package_root / relative
        refuse_symlink_components(package_root, path)
        if not path.is_file():
            fail("Verified package is missing workflow asset: " + relative)
        return path

    components = json.loads(package_file("assets/components.json").read_text(encoding="utf-8"))
    core = components["components"]["core"]
    descriptor = json.loads(package_file(core["descriptor"]).read_text(encoding="utf-8"))
    matches = [
        item["source"] for item in descriptor["mappings"]
        if item.get("destination") == ".github/instructions/project-forge-workflow.instructions.md"
    ]
    if len(matches) != 1:
        fail("Verified package must map exactly one workflow instruction")
    source = package_file(safe_relative(core["sourceRoot"]) + "/" + safe_relative(matches[0]))
    text = source.read_text(encoding="utf-8")
    start = "<!-- project-forge:workflow-rules:start -->"
    end = "<!-- project-forge:workflow-rules:end -->"
    policy_format = descriptor.get("workflowPolicyFormat")
    if policy_format is None and start not in text and end not in text:
        return None
    if type(policy_format) is not int or policy_format != 1:
        fail("Verified package contains unsupported workflow policy format")
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
        fail("Verified package contains invalid workflow policy markers")
    rules = text[text.index(start):text.index(end) + len(end)]
    required = ("Constitution #1/#2/#6", "## Ticket Coverage", "Permanent Docs Impact:",
                "60 lines", "LIGHT", "STANDARD", "ELEVATED", "preflight", "branch",
                "ship", "deliver", "/review-work-item", "$review-work-item", "Default Off")
    if any(token not in rules for token in required):
        fail("Verified package contains invalid workflow policy content")
    return rules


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
        rules = incoming_workflow_rules(cli.parent.parent)
        legacy_workflow = rules is None
        workflow_rules = LEGACY_WORKFLOW_RULES if legacy_workflow else rules
        command = [node, str(cli), "update", "--root", str(root)]
        if not apply:
            operation = run(command, root, timeout=900, check=False)
            if operation.returncode:
                fail("Package update command failed: " + (operation.stdout + operation.stderr)[-2000:])
            planned_instructions = sorted(
                unmanaged_instruction_updates(
                    root, create_agents_if_missing=False, workflow_rules=workflow_rules,
                    legacy_workflow=legacy_workflow,
                )
            )
            planned_archive = archive_legacy_root_spec(root, apply=False)
            return {
                "status": "PREVIEW", "version": version, "integrity": observed,
                "outputTail": (operation.stdout + operation.stderr).strip()[-2000:],
                "unmanagedUpdates": planned_instructions,
                "workflowProjection": "verified" if rules is not None else "legacy-predecessor",
                "archivedLegacySpec": planned_archive,
                "writes": False,
            }
        instruction_updates = unmanaged_instruction_updates(
            root, create_agents_if_missing=False, workflow_rules=workflow_rules,
            legacy_workflow=legacy_workflow,
        )
        archive_legacy_root_spec(root, apply=False)
        before = tracked_path_set(root)
        command.append("--apply")
        try:
            operation = run(command, root, timeout=900, check=False)
            if operation.returncode:
                fail("Package update command failed: " + (operation.stdout + operation.stderr)[-2000:])
            write_bootstrap_integrity(root, version, observed)
            for relative, (_, updated_text) in sorted(instruction_updates.items()):
                target_path = root / relative
                refuse_symlinks(target_path)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(updated_text.encode("utf-8"))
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
        archived_spec = archive_legacy_root_spec(root, apply=True)
        return {
            "status": "APPLIED", "version": version, "integrity": observed,
            "outputTail": (operation.stdout + operation.stderr).strip()[-2000:],
            "unmanagedUpdates": sorted(instruction_updates),
            "workflowProjection": "verified" if rules is not None else "legacy-predecessor",
            "archivedLegacySpec": archived_spec,
            "writes": True,
        }


LEGACY_WORKFLOW_RULES = """<!-- project-forge:workflow-rules:start -->
Before any work, read and follow the same rules as Copilot in `.github/instructions/project-forge-workflow.instructions.md`.
For `src/`, `web/`, or `tests/`, follow applicable `.github/instructions/{backend,frontend,tests}.instructions.md`.
<!-- project-forge:workflow-rules:end -->"""

LEGACY_COPILOT_INSTRUCTIONS = """# Copilot Instructions

Follow `AGENTS.md` and the installed package's workflow rules in `.github/instructions/project-forge-workflow.instructions.md`.
"""

WORKFLOW_V2 = """# Project Instructions

## Workflow v2
<!-- project-forge:workflow-rules:start -->
Constitution #1/#2/#6: one-owner home default; smallest conventional solution; no OS/process/lock ceremony for disposable/localhost DX without concrete risk.

Read full authoritative Issue/brief and necessary callers/contracts/tests; implementation/review: read matching approved spec. Run `forge_cli.py preflight [<ID>]` after analysis; `branch <ID>` after approval.
Ordinary features skip `docs/project-forge/*.md`; isolate test data; preserve `CORE_BASELINE.json` and `PROJECT_FORGE_BASELINE.json`.
New work: load `/analyze-work-item` or `$analyze-work-item` first (lightweight when clear); skip only for typo-level edits, unchanged already-analyzed work, or approved-spec resume; state why. New behavior or files are not trivial. Before resuming a spec, diff its scoped paths from its base. Reassess material changes.
Use `/design` or `$design`, `/plan-work-item` or `$plan-work-item`, `/implement-work-item` or `$implement-work-item`, `/unblock` or `$unblock`, `/review-work-item` or `$review-work-item`, `/learn` or `$learn`.
New consumer specs: 60 lines max; Source: 120 lines; existing approved consumer specs retain the 120-line CLI compatibility guard. Preserve Issue-resident authority; local-docs uses `.project-forge/spec-<slug>.md`. Include `## Ticket Coverage`, `Permanent Docs Impact:`; full ticket unless explicit partial-slice consent. Stop for **Approve Spec**; genuine approval required; stay within scope. No automatic background chat.
**LIGHT / STANDARD:** focused or structured self-review, scoped preparation, green CI. **ELEVATED:** explicit plan approval, fresh-context `/review-work-item`, meaningful pre-PR acceptance.
`forge_cli.py ship` validates/commits locally; `deliver --status`, then one explicitly approved transition at a time.
Every merge requires explicit approval of the exact PR head and current base. Merge never authorizes release, publication, Production deployment, or destructive work.
`/retro`: optional, Default Off; after explicit Developer opt-in, before analysis offer **Run retro / Defer until delivery completes / Skip**. Consent to analyze is not approval to write.
Narrow context; RTK if present; recover raw evidence. For `src/`, `web/`, `tests/`, follow applicable `.github/instructions/{backend,frontend,tests}.instructions.md`.
<!-- project-forge:workflow-rules:end -->

## Project stack and commands
"""

COPILOT_INSTRUCTIONS_V2 = """# Copilot Instructions

Follow `AGENTS.md` and `WORKFLOW.md`.

- Read the full authoritative Issue/brief and necessary callers/contracts/tests; before implementation or review read the matching approved spec. Skip `docs/project-forge/*.md` during ordinary feature work.
- Run `python3 tools/project-forge-core/forge_cli.py preflight [<ID>]` after analysis; `branch <ID>` after approval.
- Default to the owning repository's `/analyze-work-item` for new work (lightweight when clear). Skip only genuinely trivial work, unchanged previously analyzed work or approved-spec resume; state why. Reassess material changes. Use Workflow v2 skills (`/design`, `/plan-work-item`, `/implement-work-item`, `/unblock`, `/review-work-item`, `/learn`).
- New consumer specs: 60 lines max; Source: 120 lines; existing approved consumer specs retain the 120-line CLI compatibility guard. Preserve Issue-resident authority; local-docs uses `.project-forge/spec-<slug>.md`. Include `## Ticket Coverage` and `Permanent Docs Impact:`; full ticket unless explicit partial-slice consent. Require genuine approval and stay within scope.
- Use `forge_cli.py ship` for scoped local commits and `forge_cli.py deliver` for separate PR and merge gates; use scoped `.github/instructions/*` files rather than global prose.
- Never silently slice scope, switch models mid-session, merge, deploy, or run destructive Git actions without the human gate.
"""

RETIRED_WORKFLOW_TOKEN_RE = re.compile(
    r"(?<![\w/-])(?:/|\$)(?:plan|exec|start-work|review)(?![-\w])"
    r"|\.project-forge/spec\.md\b"
    r"|forge_cli\.py`?\s+ship`?\s+(?:for\s+scoped\s+PR\b|opens?\s+(?:a\s+)?PRs?\b)",
    re.I,
)


def has_retired_workflow_tokens(text: str) -> bool:
    return bool(RETIRED_WORKFLOW_TOKEN_RE.search(text))


_MANAGED_INSTRUCTION_LINES = frozenset(
    line.strip()
    for block in (WORKFLOW_V2, COPILOT_INSTRUCTIONS_V2, LEGACY_WORKFLOW_RULES, LEGACY_COPILOT_INSTRUCTIONS)
    for line in block.splitlines()
    if line.strip()
)

_PROJECT_COMMAND_RE = re.compile(
    r"(?:scripts/|npm (?:run|test)|dotnet (?:build|test|run)|"
    r"python(?:3)?\s+(?!(?:-B\s+)?tools/project-forge-core/forge_cli\.py\b)|"
    r"pytest|cargo (?:test|build)|go test|mvn test|dev-loopback)",
    re.I,
)


def _rewrite_inline_retired_tokens(line: str) -> str:
    updated = re.sub(r"(?<![\w/-])(/)plan(?![-\w])", r"\1plan-work-item", line, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(\$)plan(?![-\w])", r"\1plan-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(/)exec(?![-\w])", r"\1implement-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(\$)exec(?![-\w])", r"\1implement-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(/)start-work(?![-\w])", r"\1plan-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(\$)start-work(?![-\w])", r"\1plan-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(/)review(?![-\w])", r"\1review-work-item", updated, flags=re.I)
    updated = re.sub(r"(?<![\w/-])(\$)review(?![-\w])", r"\1review-work-item", updated, flags=re.I)
    updated = re.sub(r"\.project-forge/spec\.md\b", ".project-forge/spec-<slug>.md", updated, flags=re.I)
    updated = re.sub(
        r"(forge_cli\.py`?\s+ship`?\s+)(?:for\s+scoped\s+PR\b(?:\s+delivery)?|opens?\s+(?:a\s+)?PRs?\b)",
        r"\1for scoped local commits",
        updated,
        flags=re.I,
    )
    return updated


_WORKFLOW_HEADING_RE = re.compile(
    r"^#+\s*(?:"
    r".*\b(?:Agent|Copilot|Project)\s+Instructions\b|"
    r"Workflow(?:\s+v\d+)?\b|Project\s+Forge\b|Source\s+of\s+truth\b|"
    r"Provenance\b|Agentic\s+workspace\s+setup\b"
    r")\s*$",
    re.I,
)
_COMMAND_SECTION_HEADING_RE = re.compile(
    r"stack|build|test|command|runtime|\brun\b|local|dev(?:elopment)?|verif",
    re.I,
)


_LEGACY_WORKFLOW_LIST_RE = re.compile(
    r"^\s*[-*]?\s*use\s+(?:workflow\s+v\d+\s+skills\s*\()?\s*`?/design`?\b.*\b`?/learn`?",
    re.I,
)


def _is_pure_workflow_boilerplate_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or _PROJECT_COMMAND_RE.search(line):
        return False
    return bool(
        "forge_cli.py" in line
        or stripped in _MANAGED_INSTRUCTION_LINES
        or _LEGACY_WORKFLOW_LIST_RE.search(stripped)
    )


def preserved_project_lines(text: str) -> list[str]:
    lines = text.splitlines()
    kept: list[str] = []
    section = False
    fenced = False
    fence_open = ""
    fence_in_section = False
    fence_lines: list[str] = []

    def flush_fence(close_line: str | None) -> None:
        has_fence_cmd = any(_PROJECT_COMMAND_RE.search(item) for item in fence_lines)
        only_retired = bool(fence_lines) and all(
            not item.strip() or _is_pure_workflow_boilerplate_line(item)
            for item in fence_lines
        )
        if (fence_in_section and not only_retired) or has_fence_cmd:
            kept.append(fence_open)
            for item in fence_lines:
                kept.append(
                    _rewrite_inline_retired_tokens(item)
                    if has_retired_workflow_tokens(item)
                    else item
                )
            if close_line is not None:
                kept.append(close_line)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if not fenced:
                fenced = True
                fence_open = line
                fence_in_section = section
                fence_lines = []
            else:
                flush_fence(line)
                fenced = False
                fence_open = ""
                fence_lines = []
            continue
        if fenced:
            fence_lines.append(line)
            continue
        if stripped.startswith("#"):
            if _WORKFLOW_HEADING_RE.match(stripped):
                section = False
            else:
                section = bool(_COMMAND_SECTION_HEADING_RE.search(stripped))
            if section and stripped.startswith("###"):
                kept.append(line)
            continue
        if stripped in _MANAGED_INSTRUCTION_LINES:
            continue
        has_project_cmd = bool(_PROJECT_COMMAND_RE.search(line))
        if section or has_project_cmd:
            if not has_project_cmd and _is_pure_workflow_boilerplate_line(line):
                continue
            cleaned = (
                _rewrite_inline_retired_tokens(line)
                if has_retired_workflow_tokens(line)
                else line
            )
            kept.append(cleaned)
    if fenced:
        flush_fence(None)
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


_PROJECT_COMMAND_WORD_LIMIT = 150
_PROJECT_COMMAND_PLACEHOLDER = "_Declare the local stack and test command here._"


def agents_project_commands(text: str) -> str:
    commands = []
    in_section = False
    fence = ""
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif re.match(r"^ {0,3}#{1,2}(?:[ \t]|$)", line):
            if in_section:
                break
            in_section = line.strip() == "## Project stack and commands"
            continue
        if in_section:
            commands.append(line)
    body = "\n".join(commands)
    return "" if body.strip() == _PROJECT_COMMAND_PLACEHOLDER else body


def validate_project_command_budget(relative: str, commands: str) -> None:
    count = word_count(commands)
    if count > _PROJECT_COMMAND_WORD_LIMIT:
        fail(f"{relative} project commands contain {count} words; limit is {_PROJECT_COMMAND_WORD_LIMIT}")


def migrate_agents(path: Path, *, workflow_rules: str | None = None) -> str:
    refuse_symlinks(path)
    previous = path.read_bytes().decode("utf-8") if path.is_file() else ""
    rules = workflow_rules if workflow_rules is not None else WORKFLOW_V2.split(
        "## Workflow v2\n", 1
    )[1].split("\n\n## Project stack and commands", 1)[0]
    start = "<!-- project-forge:workflow-rules:start -->"
    end = "<!-- project-forge:workflow-rules:end -->"
    newline = "\r\n" if "\r\n" in previous else "\n"
    rendered = rules.replace("\n", newline)
    if start in previous or end in previous:
        if previous.count(start) != 1 or previous.count(end) != 1 or previous.index(start) >= previous.index(end):
            fail("AGENTS.md contains invalid workflow policy markers")
        before = previous[:previous.index(start)]
        after = previous[previous.index(end) + len(end):]
        commands = agents_project_commands(before + after)
        result = before + rendered + after
    elif re.search(r"(?m)^## Workflow v2\r?$", previous) and re.search(
        r"(?m)^## Project stack and commands\r?$", previous
    ):
        workflow = re.search(r"(?m)^## Workflow v2\r?\n", previous)
        stack = re.search(r"(?m)^## Project stack and commands\r?$", previous)
        if workflow is None or stack is None or workflow.end() > stack.start():
            fail("AGENTS.md contains invalid workflow sections")
        project_section = previous[stack.start():]
        commands = agents_project_commands(project_section)
        result = previous[:workflow.end()] + rendered + newline + newline + project_section
    else:
        commands = "\n".join(preserved_project_lines(previous))
        header = "# Project Instructions\n\n## Workflow v2\n" + rules + "\n\n## Project stack and commands\n"
        result = header + (commands or _PROJECT_COMMAND_PLACEHOLDER) + "\n"
    validate_project_command_budget("AGENTS.md", commands)
    return result


def migrate_copilot_instructions(path: Path, *, legacy_workflow: bool = False) -> str:
    refuse_symlinks(path)
    previous = path.read_text(encoding="utf-8") if path.is_file() else ""
    commands = "\n".join(preserved_project_lines(previous))
    validate_project_command_budget(".github/copilot-instructions.md", commands)
    suffix = "\n## Project commands\n" + commands + "\n" if commands else ""
    return (LEGACY_COPILOT_INSTRUCTIONS if legacy_workflow else COPILOT_INSTRUCTIONS_V2) + suffix


def unmanaged_instruction_updates(
    root: Path, *, create_agents_if_missing: bool = True, workflow_rules: str | None = None,
    legacy_workflow: bool = False,
) -> dict[str, tuple[str | None, str]]:
    updates: dict[str, tuple[str | None, str]] = {}
    agents_path = root / "AGENTS.md"
    refuse_symlinks(agents_path)
    if (create_agents_if_missing or agents_path.is_file()) and (workflow_rules is not None or create_agents_if_missing):
        old_agents = agents_path.read_bytes().decode("utf-8") if agents_path.is_file() else None
        new_agents = migrate_agents(agents_path, workflow_rules=workflow_rules)
        if old_agents != new_agents:
            updates["AGENTS.md"] = (old_agents, new_agents)
    copilot_path = root / ".github/copilot-instructions.md"
    refuse_symlinks(copilot_path)
    if copilot_path.is_file():
        old_copilot = copilot_path.read_text(encoding="utf-8")
        new_copilot = migrate_copilot_instructions(copilot_path, legacy_workflow=legacy_workflow)
        if old_copilot != new_copilot:
            updates[".github/copilot-instructions.md"] = (old_copilot, new_copilot)
    return updates


def archive_legacy_root_spec(root: Path, *, apply: bool = False) -> str | None:
    root = root.resolve()
    legacy_rel = ".project-forge/spec.md"
    legacy = root / legacy_rel
    refuse_symlink_components(root, legacy)
    if not legacy.exists():
        return None
    if not legacy.is_file():
        fail("Legacy spec path must be a regular file: " + legacy_rel)
    if (root / ".git").exists():
        tracked = run(
            ["git", "--no-optional-locks", "ls-files", "--error-unmatch", "--", legacy_rel],
            root, check=False,
        )
        if tracked.returncode == 0:
            return None
    archive_dir = root / ".project-forge/archive"
    refuse_symlink_components(root, archive_dir)
    if archive_dir.exists() and not archive_dir.is_dir():
        fail("Spec archive path must be a directory: .project-forge/archive")
    payload = legacy.read_bytes()
    candidate_rel = ".project-forge/archive/spec-legacy.md"
    candidate = root / candidate_rel
    refuse_symlink_components(root, candidate)
    if candidate.exists() and candidate.read_bytes() != payload:
        candidate_rel = f".project-forge/archive/spec-legacy-{sha256(payload)[:8]}.md"
        candidate = root / candidate_rel
        refuse_symlink_components(root, candidate)
    if apply:
        archive_dir.mkdir(parents=True, exist_ok=True)
        if candidate.exists() and candidate.read_bytes() == payload:
            legacy.unlink()
        else:
            legacy.replace(candidate)
    return candidate_rel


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
        ignore_text += "/.project-forge/\n"
        changes[".gitignore"] = (old_ignore if ignore_path.exists() else None, ignore_text)
    changes.update(unmanaged_instruction_updates(root, create_agents_if_missing=True))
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


def migrate_consumer(
    root: Path, *, apply: bool = False, retire_work_items: bool = False,
) -> dict:
    root = root.resolve()
    retirement = (
        retire_consumer_work_items(root, apply=apply)
        if retire_work_items
        else None
    )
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
    archived_spec = archive_legacy_root_spec(root, apply=apply)
    if archived_spec is not None and not apply:
        reports.append({
            "path": ".project-forge/spec.md",
            "diff": f"--- .project-forge/spec.md\n+++ {archived_spec}\n@@ -1 +1 @@\n-archive stale legacy spec.md\n",
        })
    writes = bool(
        apply
        and (
            changes
            or archived_spec is not None
            or (retirement is not None and retirement["writes"])
        )
    )
    result = {
        "status": "APPLIED" if apply else "PREVIEW",
        "changes": reports,
        "archivedLegacySpec": archived_spec,
        "writes": writes,
    }
    if retirement is not None:
        result["workItemRetirement"] = retirement
    return result


MILESTONE_LABELS = {
    "v1": ("0e8a16", "Committed V1 work item"),
    "v2-planned": ("1d76db", "Planned V2/V3 roadmap work item"),
    "v2-candidate": ("fbca04", "Backlog candidate work item"),
}

_REFUSAL_PROSE_RE = re.compile(
    r"\bnot\s+approved\s+for\s+implementation\b|\bcandidate_not_approved\b",
    re.I,
)
_LEGACY_REFUSAL_SUFFIX_RE = re.compile(
    r"(?:"
    r"(?:\s*[—–-]\s*(?:PROPOSED\s+CANDIDATE\s*)?)?"
    r"\(\s*not\s+approved\s+for\s+implementation\s*\)"
    r"|\s*[—–-]\s*(?:PROPOSED\s+CANDIDATE\s*[—–-]?\s*)?not\s+approved\s+for\s+implementation\.?"
    r")\s*\Z",
    re.I,
)


def _strip_legacy_refusal_suffix(
    text: str, field: str, item_label: str, *, allow_suffix_strip: bool,
) -> str:
    cleaned = _LEGACY_REFUSAL_SUFFIX_RE.sub("", text) if allow_suffix_strip else text
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    if _REFUSAL_PROSE_RE.search(cleaned):
        fail(
            f"Work item {item_label} field {field} contains 'not approved for implementation' "
            "prose; reconcile the manifest requirement text explicitly"
        )
    return cleaned


def _string_list(value: object, field: str, item_label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        fail(f"Manifest work-item field {field} must be an array of strings")
    result = []
    for item in value:
        cleaned = item.strip()
        if not cleaned:
            continue
        if _REFUSAL_PROSE_RE.search(cleaned):
            fail(
                f"Work item {item_label} field {field} contains 'not approved for implementation' "
                "prose; reconcile the manifest requirement text explicitly"
            )
        result.append(cleaned)
    return result


def _work_item_sort_key(item_id: str) -> tuple:
    prefix_rank = 0 if item_id.upper().startswith("EN-") else 1
    parts = [int(tok) if tok.isdigit() else tok.lower()
             for tok in re.split(r"(\d+)", item_id)]
    return (prefix_rank, parts)


def _load_manifest_json(root: Path, relative: str) -> dict | None:
    path = root / relative
    refuse_symlink_components(root, path)
    if not path.exists():
        return None
    if not path.is_file():
        fail(f"{relative} must be a regular file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{relative} is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict):
        fail(f"{relative} root must be a JSON object")
    return data


def collect_manifest_work_items(root: Path, *, initial_only: bool = False) -> list[dict]:
    root = root.resolve()
    bootstrap = _load_manifest_json(root, "PROJECT_BOOTSTRAP.json")
    requirements = None if initial_only else _load_manifest_json(root, "PROJECT_REQUIREMENTS.json")
    if bootstrap is None and requirements is None:
        fail("Neither PROJECT_REQUIREMENTS.json nor PROJECT_BOOTSTRAP.json was found")

    records: dict[str, dict] = {}
    source_id_map: dict[str, str] = {}

    def resolve_target(raw: dict, default_target: str) -> str:
        raw_target = str(raw.get("target") or "").strip().upper()
        if raw_target in {"V1", "V2", "V3"}:
            return raw_target
        orig = str(raw.get("originalTarget") or "").upper()
        if "V3" in orig:
            return "V3"
        if "V1" in orig:
            return "V1"
        if "V2" in orig:
            return "V2"
        return default_target.upper()

    def register_source_mapping(src_token: str, canonical_id: str) -> None:
        prior = source_id_map.get(src_token)
        if prior is not None and prior != canonical_id:
            fail(f"Ambiguous sourceId {src_token!r} mapped to both {prior} and {canonical_id}")
        source_id_map[src_token] = canonical_id
        lowered = src_token.casefold()
        if lowered != src_token:
            prior_ci = source_id_map.get(lowered)
            if prior_ci is None:
                source_id_map[lowered] = canonical_id
            elif prior_ci != canonical_id:
                source_id_map.pop(lowered, None)

    def merge_record(raw: dict, *, default_target: str, default_disposition: str,
                     candidate: bool = False, from_bootstrap: bool = False) -> None:
        if not isinstance(raw, dict):
            fail("Work-item entry must be a JSON object")
        raw_id = raw.get("id")
        raw_source = raw.get("sourceId")
        target = resolve_target(raw, default_target)

        if raw_id is not None:
            if not isinstance(raw_id, str) or not WORK_ITEM_RE.fullmatch(raw_id.strip()):
                fail(f"Invalid work-item ID: {raw_id!r}")
            canonical = raw_id.strip().upper()
            if isinstance(raw_source, str) and raw_source.strip():
                register_source_mapping(raw_source.strip(), canonical)
        elif isinstance(raw_source, str) and raw_source.strip() and not from_bootstrap:
            src_clean = raw_source.strip()
            mapped = source_id_map.get(src_clean) or source_id_map.get(src_clean.casefold())
            if mapped is not None:
                canonical = mapped
            elif WORK_ITEM_RE.fullmatch(src_clean):
                canonical = src_clean.upper()
                register_source_mapping(src_clean, canonical)
            else:
                fail(
                    f"Work item sourceId {src_clean!r} is not a canonical (FB|EN)-* ID and has "
                    "no PROJECT_BOOTSTRAP.json mapping; reconcile through Bootstrap first"
                )
        else:
            fail(f"Invalid or missing work-item ID: {raw_id if raw_id is not None else raw_source!r}")

        disposition = str(raw.get("targetDisposition") or default_disposition).strip().lower()
        status = str(raw.get("status") or "").strip().lower()
        orig_target_raw = str(raw.get("originalTarget") or "")
        is_candidate = (
            candidate
            or status == "candidate_not_approved"
            or disposition == "directional"
            or bool(_REFUSAL_PROSE_RE.search(orig_target_raw))
        )
        title = _strip_legacy_refusal_suffix(
            str(raw.get("title") or ""), "title", canonical, allow_suffix_strip=is_candidate,
        )
        summary = _strip_legacy_refusal_suffix(
            str(raw.get("summary") or ""), "summary", canonical, allow_suffix_strip=is_candidate,
        )
        if not title or not summary:
            fail(f"Work item {canonical} requires non-empty title and summary")

        if is_candidate:
            label = "v2-candidate"
            milestone_display = f"{target} Candidate (`v2-candidate`)"
        elif target in {"V2", "V3"} or disposition == "planned":
            label = "v2-planned"
            milestone_display = f"{target} Planned (`v2-planned`)"
        else:
            label = "v1"
            milestone_display = "V1 Committed (`v1`)"

        fields = {
            "userOutcomes": _string_list(raw.get("userOutcomes"), "userOutcomes", canonical),
            "scope": _string_list(raw.get("scope"), "scope", canonical),
            "nonScope": _string_list(raw.get("nonScope"), "nonScope", canonical),
            "businessRules": _string_list(raw.get("businessRules"), "businessRules", canonical),
            "acceptanceCriteria": _string_list(raw.get("acceptanceCriteria"), "acceptanceCriteria", canonical),
            "dependencies": _string_list(raw.get("dependencies"), "dependencies", canonical),
            "openQuestions": _string_list(raw.get("openQuestions"), "openQuestions", canonical),
        }
        existing = records.get(canonical)
        if existing is None:
            records[canonical] = {
                "id": canonical,
                "title": title,
                "summary": summary,
                "label": label,
                "milestoneDisplay": milestone_display,
                **fields,
            }
        else:
            for key, values in fields.items():
                if not existing[key] and values:
                    existing[key] = values

    if bootstrap is not None:
        generation = bootstrap.get("generation") or {}
        if not isinstance(generation, dict):
            fail("PROJECT_BOOTSTRAP.json generation field must be an object")
        initial_entries = generation.get("initialWorkItems") or []
        roadmap_entries = [] if initial_only else generation.get("roadmapWorkItems") or []
        for group_name, group_entries in (
            ("initialWorkItems", initial_entries),
            ("roadmapWorkItems", roadmap_entries),
        ):
            if not isinstance(group_entries, list):
                fail(f"PROJECT_BOOTSTRAP.json generation.{group_name} must be an array")
        for entry in initial_entries:
            merge_record(entry, default_target="V1", default_disposition="committed", from_bootstrap=True)
        for entry in roadmap_entries:
            merge_record(entry, default_target="V2", default_disposition="planned", from_bootstrap=True)

    if requirements is not None:
        features = requirements.get("features") or []
        if not isinstance(features, list):
            fail("PROJECT_REQUIREMENTS.json features must be an array")
        roadmap = requirements.get("roadmap") or {}
        if not isinstance(roadmap, dict):
            fail("PROJECT_REQUIREMENTS.json roadmap must be an object")
        candidates = roadmap.get("unapprovedCandidates") or []
        if not isinstance(candidates, list):
            fail("PROJECT_REQUIREMENTS.json roadmap.unapprovedCandidates must be an array")
        for entry in features:
            merge_record(entry, default_target="V1", default_disposition="committed")
        for entry in candidates:
            merge_record(
                entry, default_target="V2", default_disposition="directional",
                candidate=True,
            )

    if not records:
        fail("No work items were found in PROJECT_REQUIREMENTS.json or PROJECT_BOOTSTRAP.json")

    ordered = [records[key] for key in sorted(records, key=_work_item_sort_key)]
    for item in ordered:
        mapped_deps = []
        for dep in item["dependencies"]:
            token = dep.strip()
            mapped = (
                source_id_map.get(token)
                or source_id_map.get(token.casefold())
                or (token.upper() if WORK_ITEM_RE.fullmatch(token) else token)
            )
            if mapped not in mapped_deps:
                mapped_deps.append(mapped)
        item["dependencies"] = mapped_deps
    return ordered


def render_synced_issue(item: dict) -> tuple[str, str]:
    def render_bullets(values: list[str], empty_text: str) -> str:
        return "\n".join(f"- {entry}" for entry in values) if values else f"- {empty_text}"

    item_id = item["id"]
    title = f"[{item_id}] {item['title']}"
    outcomes_block = ""
    if item["userOutcomes"]:
        outcomes_block = "\n\n### User Outcomes\n\n" + render_bullets(item["userOutcomes"], "None specified.")
    body = (
        f"<!-- project-forge-work-item: {item_id} -->\n\n"
        f"**Work Item:** `{item_id}` | **Milestone:** {item['milestoneDisplay']}\n\n"
        f"## Summary\n\n{item['summary']}{outcomes_block}\n\n"
        f"## Scope\n\n{render_bullets(item['scope'], 'None specified.')}\n\n"
        f"## Out of Scope\n\n{render_bullets(item['nonScope'], 'None specified.')}\n\n"
        f"## Business Rules\n\n{render_bullets(item['businessRules'], 'None specified.')}\n\n"
        f"## Acceptance Criteria\n\n{render_bullets(item['acceptanceCriteria'], 'None specified.')}\n\n"
        f"## Dependencies\n\n{render_bullets(item['dependencies'], 'None.')}\n\n"
        f"## Open Questions\n\n{render_bullets(item['openQuestions'], 'None.')}\n"
    )
    if _REFUSAL_PROSE_RE.search(title + "\n" + body):
        fail(f"Rendered Issue for {item_id} contains forbidden NOT APPROVED for implementation refusal prose")
    return title, body


def _list_open_repo_issues(root: Path, repo: str, *, strict: bool) -> tuple[list[dict], bool]:
    if shutil.which("gh") is None:
        if strict:
            fail("GitHub CLI is unavailable")
        return [], False
    result = run(
        ["gh", "issue", "list", "--repo", repo, "--state", "open",
         "--json", "number,title,body,labels,url", "--limit", "1000"],
        root, timeout=45, check=False,
    )
    if result.returncode:
        if strict:
            fail("GitHub Issue listing failed")
        return [], False
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        if strict:
            raise ValueError("GitHub Issue listing returned invalid JSON") from exc
        return [], False
    if not isinstance(payload, list) or len(payload) >= 1000 or any(not isinstance(row, dict) for row in payload):
        if strict:
            fail("GitHub Issue listing is incomplete or invalid")
        return [], False
    return payload, True


def _issue_work_item_claims(
    issue: dict, repo: str | None, root: Path, known_ids: set[str],
) -> set[str]:
    explicit_claims: set[str] = set()
    body = issue.get("body") or ""
    title = issue.get("title") or ""
    for marker_match in re.finditer(r"<!--\s*project-forge-work-item:\s*(.*?)\s*-->", body, re.I):
        token = marker_match.group(1).strip()
        if not WORK_ITEM_RE.fullmatch(token):
            fail(f"Open GitHub Issue #{issue.get('number')} has an invalid project-forge-work-item marker: {token!r}")
        explicit_claims.add(token.upper())
    prefix_match = re.match(rf"^\s*\[({WORK_ITEM_PATTERN})\](?:\s|$)", title, re.I)
    if prefix_match:
        explicit_claims.add(prefix_match.group(1).upper())
    if len(explicit_claims) > 1:
        return explicit_claims

    link_claims: set[str] = set()
    if repo:
        identity_body = _extract_identity_link_body(body)
        for known_id in known_ids:
            if verified_spec_link(identity_body, repo, known_id, root):
                link_claims.add(known_id)
        for raw_url in re.findall(r"https?://github\.com/[^\s)>]+", identity_body):
            parsed = urllib.parse.urlparse(raw_url.rstrip(".,;"))
            parts = parsed.path.strip("/").split("/")
            if (parsed.netloc.lower() != "github.com" or len(parts) < 5
                    or "/".join(parts[:2]).lower() != repo.lower()
                    or parts[2] != "blob"):
                continue
            relative = "/".join(parts[4:])
            spec_match = re.fullmatch(
                rf"\.project-forge/spec-({WORK_ITEM_PATTERN})\.md",
                relative,
                re.I,
            )
            if spec_match:
                link_claims.add(spec_match.group(1).upper())
                continue
            rel_parts = relative.split("/")
            if (len(rel_parts) == 4 and rel_parts[0] == "docs"
                    and rel_parts[1] == "work-items"
                    and rel_parts[3] in {"brief.md", "README.md"}):
                try:
                    safe_rel = safe_relative(relative)
                except ValueError:
                    continue
                candidate = root / safe_rel
                refuse_symlink_components(root, candidate)
                if candidate.is_file() and not any(
                    re.match(rf"^{re.escape(kid)}(?:-|$)", rel_parts[2], re.I)
                    for kid in known_ids
                ):
                    folder_match = re.match(r"^((?:FB|EN)-[A-Za-z0-9]+)(?:-|$)", rel_parts[2], re.I)
                    if folder_match:
                        link_claims.add(folder_match.group(1).upper())
    return explicit_claims | link_claims


_POINTER_STOPWORDS = frozenset({
    "see", "read", "refer", "to", "the", "for", "details", "full", "spec",
    "specification", "brief", "readme", "work", "item", "in", "at", "from",
    "tracked", "under", "source", "pointer", "stub", "depends", "on",
    "dependency", "dependencies",
})


def _is_pointer_only_line(text: str, allowed_ids: set[str] | None = None) -> bool:
    if not re.search(
        r"(?:docs/work-items/|brief\.md\b|README\.md\b|PROJECT_BOOTSTRAP\.json\b|PROJECT_REQUIREMENTS\.json\b)",
        text, re.I,
    ):
        return False
    without_links = re.sub(r"\[([^\]]*)\]\([^)]+\)", r"\1", text)
    without_urls = re.sub(r"https?://\S+", " ", without_links)
    without_paths = re.sub(
        r"(?:docs/work-items/[\w./-]+|brief\.md|README\.md|PROJECT_BOOTSTRAP\.json|PROJECT_REQUIREMENTS\.json)",
        " ",
        without_urls,
        flags=re.I,
    )
    if allowed_ids is not None:
        referenced_ids = {
            m.upper() for m in re.findall(rf"\b({WORK_ITEM_PATTERN})\b", without_paths, re.I)
        }
        for folder_id in re.findall(r"docs/work-items/((?:FB|EN)-[A-Za-z0-9]+)(?:-|/|$)", text, re.I):
            referenced_ids.add(folder_id.upper())
        if not referenced_ids.issubset(allowed_ids):
            return False
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9_'-]+", without_paths)]
    return all(tok in _POINTER_STOPWORDS or WORK_ITEM_RE.fullmatch(tok) for tok in tokens)


def _is_self_contained_issue_body(body: str, item: dict) -> bool:
    if _REFUSAL_PROSE_RE.search(body):
        return False
    has_summary = bool(re.search(r"(?m)^##+\s+(?:Summary|Problem|Engineering\s+goal)\b", body, re.I))
    scope_match = re.search(
        r"(?ms)^##+\s+Scope\b[^\n]*\n(.*?)(?=^##+\s+|\Z)",
        body, re.I,
    )
    ac_match = re.search(
        r"(?ms)^##+\s+(?:Acceptance(?:\s+Criteria|\s+Summary)?|Verification(?:\s+summary)?)\b[^\n]*\n(.*?)(?=^##+\s+|\Z)",
        body, re.I,
    )
    if not (has_summary and scope_match and ac_match):
        return False
    for field_key, section_match in (("scope", scope_match), ("acceptanceCriteria", ac_match)):
        section_lines = [
            line.strip() for line in section_match.group(1).splitlines()
            if line.strip() and not line.strip().startswith("<!--")
        ]
        if not section_lines:
            return False
        if item[field_key] and all(
            re.fullmatch(r"[-*]\s*none(?:\s+specified)?\.?", line, re.I)
            or _is_pointer_only_line(line)
            for line in section_lines
        ):
            return False
    return True


_STUB_HEADING_RE = re.compile(
    r"^#+\s*(?:"
    r"Summary|Problem(?:\s*/\s*Opportunity)?|Engineering\s+goal|User\s+Outcomes|"
    r"Scope|Out\s+of\s+Scope|Non-scope|Business(?:\s*(?:&|/|and)\s*Domain)?\s+Rules|"
    r"Major\s+Business\s*/\s*Domain\s+Rules|Acceptance\s+(?:Criteria|Summary)|"
    r"Verification(?:\s+summary)?|Dependencies|Learning\s+Objectives|"
    r"Open\s+Questions(?:\s*\([^)]*\))?|References|Stable\s+work-item\s+ID|"
    r"Milestone(?:\s*&\s*Status)?"
    r")\s*$",
    re.I,
)


_MANIFEST_METADATA_TOKENS = frozenset({
    "v1", "v2", "v3", "v2-planned", "v2-candidate",
    "committed", "planned", "directional", "candidate", "backlog",
    "approved", "roadmap", "draft", "review", "generated",
    "current_committed_intent", "candidate_not_approved",
    "proposed", "not", "for", "implementation",
})


def _is_manifest_metadata_line(line: str, item_id: str) -> bool:
    if not re.match(
        r"^(?:\*\*(?:Work Item|Milestone|Target|Status|Disposition)\s*:\*\*|"
        r"(?:Work Item|Milestone|Target|Status|Disposition)\s*:)",
        line, re.I,
    ):
        return False
    without_labels = re.sub(
        r"\*\*?(?:Work Item|Milestone|Target|Status|Disposition)\s*:\*\*?|"
        r"\b(?:Work Item|Milestone|Target|Status|Disposition)\s*:",
        " ",
        line,
        flags=re.I,
    )
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9_-]+", without_labels)]
    if not tokens:
        return False
    allowed = _MANIFEST_METADATA_TOKENS | {item_id.lower()}
    return all(tok in allowed for tok in tokens)


def _is_safe_unhydrated_stub(existing: dict, item: dict) -> bool:
    raw_title = (existing.get("title") or "").strip()
    stripped_title = re.sub(
        rf"^\s*(?:\[{re.escape(item['id'])}\]|{re.escape(item['id'])})\s*(?:[—–:-]\s*)?",
        "",
        raw_title,
        flags=re.I,
    ).strip()
    stripped_title = _LEGACY_REFUSAL_SUFFIX_RE.sub("", stripped_title).strip()
    if stripped_title and stripped_title.casefold() not in {
        item["title"].casefold(), item["id"].casefold(),
    }:
        return False

    known_lines = {
        item["title"].casefold(),
        item["summary"].casefold(),
        "none.",
        "none specified.",
    }
    for key in (
        "userOutcomes", "scope", "nonScope", "businessRules",
        "acceptanceCriteria", "dependencies", "openQuestions",
    ):
        for val in item[key]:
            known_lines.add(val.strip().casefold())

    allowed_pointer_ids = {item["id"].upper()} | {
        dep.strip().upper() for dep in item["dependencies"] if WORK_ITEM_RE.fullmatch(dep.strip())
    }
    body = existing.get("body") or ""
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"<!--\s*project-forge-work-item:.*?-->", line, re.I):
            continue
        if line.startswith("#"):
            heading_text = line.lstrip("#").strip()
            heading_stripped = re.sub(
                rf"^(?:\[{re.escape(item['id'])}\]|{re.escape(item['id'])})\s*(?:[—–:-]\s*)?",
                "",
                heading_text,
                flags=re.I,
            ).strip()
            if (
                _STUB_HEADING_RE.match(line)
                or heading_stripped.casefold() in {item["title"].casefold(), item["id"].casefold()}
            ):
                continue
            return False
        if _is_manifest_metadata_line(line, item["id"]):
            continue
        if _is_pointer_only_line(line, allowed_pointer_ids):
            continue
        if re.fullmatch(
            r"(?:this\s+(?:candidate|item|feature|work\s+item)\s+is\s+)?"
            r"(?:proposed\s+candidate\s*[—–-]?\s*)?not\s+approved\s+for\s+implementation\.?",
            line, re.I,
        ):
            continue
        unbulleted = re.sub(r"^[-*]\s+", "", line).strip()
        unbulleted = _LEGACY_REFUSAL_SUFFIX_RE.sub("", unbulleted).strip()
        if unbulleted.casefold() in known_lines:
            continue
        return False
    return True


def sync_issues(root: Path, *, apply: bool = False, overwrite: bool = False) -> dict:
    root = root.resolve()
    items = collect_manifest_work_items(root)
    known_ids = {item["id"] for item in items}
    repo = github_repository(root) if apply else origin_repository(root)
    open_issues, remote_observed = (
        _list_open_repo_issues(root, repo, strict=apply) if repo else ([], False)
    )
    issues_by_id: dict[str, list[dict]] = {item_id: [] for item_id in known_ids}
    for issue in open_issues:
        claims = _issue_work_item_claims(issue, repo, root, known_ids)
        if len(claims) > 1:
            fail(
                f"Open GitHub Issue #{issue.get('number')} has conflicting work-item claims "
                f"({', '.join(sorted(claims))}); resolve ambiguity first"
            )
        if len(claims) == 1:
            claimed_id = next(iter(claims))
            if claimed_id in issues_by_id:
                issues_by_id[claimed_id].append(issue)

    planned = []
    counts = {
        "create": 0, "update": 0, "label-only": 0,
        "preserved": 0, "unchanged": 0, "conflict": 0,
    }
    needed_labels: set[str] = set()

    for item in items:
        item_id = item["id"]
        label = item["label"]
        title, body = render_synced_issue(item)
        matches = issues_by_id[item_id]
        if len(matches) > 1:
            numbers = ", ".join(f"#{row.get('number')}" for row in matches)
            fail(f"Multiple open GitHub Issues match {item_id} ({numbers}); resolve ambiguity first")
        existing = matches[0] if matches else None
        existing_labels = {
            entry.get("name")
            for entry in (existing.get("labels") or [])
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        } if existing else set()
        stale_milestone_labels = sorted((set(MILESTONE_LABELS) - {label}) & existing_labels)
        has_label = label in existing_labels and not stale_milestone_labels
        if existing is None:
            action = "create"
            needed_labels.add(label)
        else:
            same_title = (existing.get("title") or "") == title
            same_body = (existing.get("body") or "").rstrip("\r\n") == body.rstrip("\r\n")
            if same_title and same_body and has_label:
                action = "unchanged"
            elif same_title and same_body and not has_label:
                action = "label-only"
                needed_labels.add(label)
            elif overwrite or _is_safe_unhydrated_stub(existing, item):
                action = "update"
                needed_labels.add(label)
            elif _is_self_contained_issue_body(existing.get("body") or "", item):
                if has_label:
                    action = "preserved"
                else:
                    action = "label-only"
                    needed_labels.add(label)
            else:
                if apply:
                    fail(
                        f"Open GitHub Issue #{existing.get('number')} for {item_id} has "
                        "diverging Issue-owned content; reconcile manually or pass --overwrite"
                    )
                action = "conflict"
        counts[action] += 1
        effective_title = (
            (existing.get("title") or title)
            if existing is not None and action in {"preserved", "label-only"}
            else title
        )
        effective_body = (
            (existing.get("body") or body)
            if existing is not None and action in {"preserved", "label-only"}
            else body
        )
        planned.append({
            "id": item_id,
            "action": action,
            "issueNumber": existing.get("number") if existing else None,
            "url": existing.get("url") if existing else None,
            "title": effective_title,
            "labels": [label],
            "removeLabels": stale_milestone_labels,
            "body": effective_body,
        })

    if apply:
        assert repo is not None
        for label in sorted(needed_labels):
            color, description = MILESTONE_LABELS[label]
            created_label = run(
                ["gh", "label", "create", label, "--repo", repo,
                 "--color", color, "--description", description, "--force"],
                root, timeout=30, check=False,
            )
            if created_label.returncode:
                fail(f"Unable to ensure milestone label {label!r} on {repo}")
        for entry in planned:
            if entry["action"] == "create":
                created = run(
                    ["gh", "issue", "create", "--repo", repo,
                     "--title", entry["title"], "--body", entry["body"],
                     "--label", entry["labels"][0]],
                    root, timeout=45, check=False,
                )
                if created.returncode:
                    fail(f"Unable to create GitHub Issue for {entry['id']}")
                url = created.stdout.strip()
                entry["url"] = url
                match = re.search(r"/issues/(\d+)", url)
                if match:
                    entry["issueNumber"] = int(match.group(1))
            elif entry["action"] == "update":
                cmd = [
                    "gh", "issue", "edit", str(entry["issueNumber"]), "--repo", repo,
                    "--title", entry["title"], "--body", entry["body"],
                    "--add-label", entry["labels"][0],
                ]
                for stale in entry["removeLabels"]:
                    cmd.extend(["--remove-label", stale])
                edited = run(cmd, root, timeout=45, check=False)
                if edited.returncode:
                    fail(f"Unable to update GitHub Issue #{entry['issueNumber']} for {entry['id']}")
            elif entry["action"] == "label-only":
                cmd = [
                    "gh", "issue", "edit", str(entry["issueNumber"]), "--repo", repo,
                    "--add-label", entry["labels"][0],
                ]
                for stale in entry["removeLabels"]:
                    cmd.extend(["--remove-label", stale])
                edited = run(cmd, root, timeout=45, check=False)
                if edited.returncode:
                    fail(f"Unable to sync milestone labels on GitHub Issue #{entry['issueNumber']} for {entry['id']}")

    return {
        "status": "APPLIED" if apply else "DRY_RUN",
        "repo": repo,
        "remoteObserved": remote_observed,
        "writes": bool(apply and (counts["create"] or counts["update"] or counts["label-only"])),
        "counts": counts,
        "items": planned,
    }


def _consumer_baseline_managed_paths(root: Path) -> set[str]:
    managed: set[str] = set()
    for name in (
        "CORE_BASELINE.json",
        "DEPLOYMENT_BASELINE.json",
        "AUTHENTICATION_BASELINE.json",
        "FEEDBACK_BASELINE.json",
    ):
        data = _load_manifest_json(root, name)
        if not isinstance(data, dict):
            continue
        entries = data.get("managedPaths")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                managed.add(entry["path"].replace("\\", "/"))
    return managed


def _list_all_repo_issues(root: Path, repo: str) -> list[dict]:
    if shutil.which("gh") is None:
        fail("GitHub CLI is unavailable")
    result = run(
        ["gh", "issue", "list", "--repo", repo, "--state", "all",
         "--json", "number,title,body,state,labels,url", "--limit", "1000"],
        root, timeout=45, check=False,
    )
    if result.returncode:
        fail("GitHub Issue listing failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub Issue listing returned invalid JSON") from exc
    if (not isinstance(payload, list) or len(payload) >= 1000
            or any(not isinstance(row, dict) for row in payload)):
        fail("GitHub Issue listing is incomplete or invalid")
    return payload


def _initial_issue_plan(root: Path) -> tuple[dict, list[dict]]:
    """Read-only, fail-closed snapshot of the generated V1 backlog and its tracker."""
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        fail("Select the exact repository root")
    refuse_symlink_components(root, root / ".github/project-forge-workspace.json")
    if workspace_source(root) != "github-issues":
        fail("Initialization requires GitHub Issues workspace authority")
    manifest = _load_manifest_json(root, "PROJECT_BOOTSTRAP.json")
    if not manifest or manifest.get("schemaVersion") != 2 or manifest.get("state") != "generated":
        fail("Initialization requires a generated schema-v2 PROJECT_BOOTSTRAP.json")
    generation = manifest.get("generation")
    project = manifest.get("project")
    if not isinstance(generation, dict) or generation.get("workItemSource") != "github-issues":
        fail("Initialization requires the generated GitHub Issues tracker selection")
    repo = github_repository(root)
    if (not isinstance(project, dict) or not isinstance(project.get("repository"), str)
            or project["repository"].casefold() != repo.casefold()):
        fail("Generated Project repository does not match the canonical GitHub origin")
    initial = generation.get("initialWorkItems")
    if not isinstance(initial, list) or not initial:
        fail("Generated initialWorkItems must be a non-empty array")
    ids = set()
    for entry in initial:
        item_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(item_id, str) or not WORK_ITEM_RE.fullmatch(item_id):
            fail("Generated initial work item has an invalid ID")
        if item_id.upper() in ids:
            fail(f"Duplicate generated initial work item {item_id}")
        ids.add(item_id.upper())
        if (entry.get("target", "V1") != "V1"
                or entry.get("targetDisposition", "committed") != "committed"):
            fail(f"Initial work item {item_id} is not committed V1")
    items = collect_manifest_work_items(root, initial_only=True)
    if {item["id"] for item in items} != ids or any(item["label"] != "v1" for item in items):
        fail("Generated initial work items are not all committed V1")
    if shutil.which("gh") is None:
        fail("GitHub CLI is unavailable")
    identity = run(["gh", "api", "--hostname", "github.com", f"repos/{repo}"], root, check=False)
    if identity.returncode:
        fail("GitHub repository identity or permissions unavailable")
    remote = json.loads(identity.stdout)
    if (not isinstance(remote, dict) or not isinstance(remote.get("full_name"), str)
            or remote["full_name"].casefold() != repo.casefold()
            or type(remote.get("id")) is not int or remote["id"] < 1
            or remote.get("private") is not True or remote.get("has_issues") is not True
            or not isinstance(remote.get("permissions"), dict)
            or remote["permissions"].get("push") is not True):
        fail("Initialization requires the verified private Issues-enabled repository and write access")
    matches = {item_id: [] for item_id in ids}
    numbers = set()
    for issue in _list_all_repo_issues(root, f"github.com/{repo}"):
        number = issue.get("number")
        labels = issue.get("labels")
        if (type(number) is not int or number < 1 or number in numbers
                or issue.get("state") not in {"OPEN", "CLOSED"}
                or not isinstance(issue.get("title"), str)
                or not isinstance(issue.get("body"), str)
                or not isinstance(labels, list)
                or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                       for label in labels)):
            fail("GitHub Issue listing contains invalid identity or content evidence")
        numbers.add(number)
        claims = _issue_work_item_claims(issue, repo, root, ids)
        if len(claims) > 1:
            fail(f"GitHub Issue #{number} has conflicting work-item claims; resolve ambiguity first")
        for claim in claims & ids:
            matches[claim].append(issue)
    planned = []
    for item in items:
        item_id = item["id"]
        if len(matches[item_id]) > 1:
            fail(f"Multiple open or closed GitHub Issues match {item_id}; resolve ambiguity first")
        existing = next(iter(matches[item_id]), None)
        title, body = render_synced_issue(item)
        if existing and existing["state"] == "OPEN" and not _is_self_contained_issue_body(existing["body"], item):
            fail(f"Existing open Issue #{existing['number']} for {item_id} needs manual reconciliation; initialization will not edit it")
        planned.append({"id": item_id, "title": title, "body": body, "existing": existing})
    missing = [entry for entry in planned if entry["existing"] is None]
    create_label = False
    if missing:
        result = run(["gh", "label", "list", "--repo", f"github.com/{repo}", "--json", "name",
                      "--limit", "1000"], root, timeout=45, check=False)
        if result.returncode:
            fail("GitHub label listing failed")
        labels = json.loads(result.stdout)
        if (not isinstance(labels, list) or len(labels) >= 1000
                or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                       for label in labels)):
            fail("GitHub label listing is incomplete or invalid")
        create_label = not any(label["name"].casefold() == "v1" for label in labels)
    fingerprint = sha256(json.dumps(
        {"repository": repo, "repositoryId": remote["id"], "items": planned, "createLabel": create_label},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8"))
    preview = {
        "status": "DRY_RUN", "repo": repo, "remoteObserved": True, "writes": False,
        "planSha256": fingerprint, "createLabel": create_label,
        "counts": {"create": len(missing), "preserved": len(planned) - len(missing)},
        "items": [
            {"id": entry["id"], "action": "create" if entry["existing"] is None else "preserved",
             "issueNumber": entry["existing"]["number"] if entry["existing"] else None,
             "state": entry["existing"]["state"] if entry["existing"] else None}
            for entry in planned
        ],
    }
    return preview, planned


def initialize_issues(root: Path, *, apply: bool = False, expected_plan: str | None = None) -> dict:
    """Create missing initial Issues only, after confirmation of a fresh preview."""
    root = root.resolve()
    if apply and (not expected_plan or not SHA256_RE.fullmatch(expected_plan)):
        fail("Initialization apply requires --expected-plan from the approved preview")
    if not apply and expected_plan is not None:
        fail("--expected-plan requires initialization apply")
    preview, planned = _initial_issue_plan(root)
    if not apply:
        return preview
    if preview["planSha256"] != expected_plan:
        fail("Initialization preview changed; preview again and confirm the new plan")
    repo = preview["repo"]
    created_numbers = {}
    try:
        if preview["createLabel"]:
            color, description = MILESTONE_LABELS["v1"]
            result = run(["gh", "label", "create", "v1", "--repo", f"github.com/{repo}",
                          "--color", color, "--description", description], root, check=False)
            if result.returncode:
                fail("Unable to create missing V1 label")
        for entry in planned:
            if entry["existing"] is not None:
                continue
            result = run(["gh", "issue", "create", "--repo", f"github.com/{repo}",
                          "--title", entry["title"], "--body", entry["body"], "--label", "v1"],
                         root, timeout=45, check=False)
            if result.returncode:
                fail(f"Unable to create initial Issue {entry['id']}")
            match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/([1-9][0-9]*)",
                                 result.stdout.strip(), re.I)
            if not match:
                fail(f"Creation receipt unavailable for {entry['id']}")
            created_numbers[entry["id"]] = int(match.group(1))
        verified, observed = _initial_issue_plan(root)
        if verified["counts"]["create"]:
            fail("Some initial Issues are still missing")
        by_id = {entry["id"]: entry["existing"] for entry in observed}
        for entry in planned:
            actual = by_id[entry["id"]]
            if entry["existing"] is not None:
                if actual != entry["existing"]:
                    fail(f"Existing Issue evidence changed for {entry['id']}")
            elif (actual["number"] != created_numbers[entry["id"]]
                  or actual["state"] != "OPEN" or actual["title"] != entry["title"]
                  or actual["body"].rstrip("\r\n") != entry["body"].rstrip("\r\n")
                  or "v1" not in {label["name"].casefold() for label in actual["labels"]}):
                fail(f"Created Issue verification failed for {entry['id']}")
    except (ValueError, OSError, TypeError, KeyError) as exc:
        raise ValueError(f"Initialization incomplete; remote writes may have succeeded. Preview again before retrying. {exc}") from exc
    return {**preview, "status": "APPLIED", "writes": bool(created_numbers or preview["createLabel"]),
            "items": verified["items"], "created": created_numbers}


def _norm_work_item_text(value: str) -> str:
    without_links = re.sub(r"\[([^\]]*)\]\([^)]+\)", r"\1", value or "")
    without_urls = re.sub(r"https?://\S+", " ", without_links)
    cleaned = re.sub(r"^\s*(?:[-*]\s+(?:\[[ xX]\]\s+)?|\d+\.\s+)", "", without_urls)
    cleaned = re.sub(r"[`*~]+|(?<!\w)_+|_+(?!\w)", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n.,;:")
    return cleaned.casefold()


_EMPTY_REQUIREMENT_NORMS = frozenset({
    "", "none", "none recorded", "none specified", "n/a", "na",
    "not recorded", "tbd", "no dependencies", "no open questions",
})

_BRIEF_METADATA_LINE_RE = re.compile(
    r"^\s*(?:\*\*)?(?:Target|Status|Delivery\s+phase|Source\s+requirements\s+evidence|"
    r"Workflow\s+profile|Review\s+level|Work\s+Item|Milestone|Disposition)(?:\*\*)?\s*:",
    re.I,
)

_BRIEF_AUTHORITY_FOOTER_RE = re.compile(
    r"^This\s+(?:roadmap\s+)?brief\s+was\s+materialized\s+from\s+the\s+human-approved\s+"
    r"`?PROJECT_BOOTSTRAP\.json`?\.",
    re.I,
)

_BRIEF_DECOMPOSITION_BOILERPLATE_RE = re.compile(
    r"^When\s+this\s+(?:roadmap\s+)?Feature\s+is\s+promoted\s+"
    r"(?:for\s+detailed\s+work|into\s+approved\s+implementation\s+scope),\s+"
    r"create\s+one\s+`?requirements\.md`?\s+beside\s+this\s+brief\s+by\s+default\.",
    re.I,
)

_ENABLER_START_BOILERPLATE_RE = re.compile(
    r"^(?:Use\s+the\s+generated\s+Project\s+Forge\s+workflow\s+only\s+after\s+this\s+work\s+item\s+"
    r"is\s+eligible\s+and\s+explicitly\s+selected:|/start-work\s+(?:FB|EN)-[A-Za-z0-9]+|"
    r"This\s+is\s+a\s+preserved\s+roadmap\s+enabler\.\s+Its\s+presence\s+does\s+not\s+authorize\s+implementation\.)$",
    re.I,
)

_LEARNING_GUIDE_HEADINGS = frozenset({
    "engineering outcomes",
    "concepts to understand",
    "before implementation",
    "things to watch during implementation",
    "suggested hands-on opportunities",
    "relevant sources",
    "after implementation",
    "learning evidence",
})

_LEARNING_GUIDE_BOILERPLATE_PATTERNS = (
    re.compile(r"^this guide connects the real engineering work to deliberate learning\b", re.I),
    re.compile(r"^learning is a core part of the project experience\b", re.I),
    re.compile(r"^understand the main engineering concepts, boundaries, and tradeoffs exercised by\b", re.I),
    re.compile(r"^explain the work item's intended outcome in your own words\b", re.I),
    re.compile(r"^trace the relevant request/data/control flow before changing code\b", re.I),
    re.compile(r"^explain why each declared dependency matters\b", re.I),
    re.compile(r"^explain what this work item can safely assume from the generated baseline\b", re.I),
    re.compile(r"^predict at least one important failure mode\b", re.I),
    re.compile(r"^notice where product/domain rules live versus transport\b", re.I),
    re.compile(r"^keep architecture boundaries visible\b", re.I),
    re.compile(r"^connect tests and diagnostics to observable behavior\b", re.I),
    re.compile(r"^when ai generates code, inspect the meaningful diff\b", re.I),
    re.compile(r"^these are learning opportunities, not delivery gates$", re.I),
    re.compile(r"^trace one end-to-end path involved in this work item\b", re.I),
    re.compile(r"^personally implement, modify, or debug one small bounded piece\b", re.I),
    re.compile(r"^predict a test or failure before running it\b", re.I),
    re.compile(r"^explain one material tradeoff or design choice in your own words\b", re.I),
    re.compile(r"^docs/product/product_brief\.md$", re.I),
    re.compile(r"^docs/work-items/[\w./-]+$", re.I),
    re.compile(r"^docs/work-items/[\w./-]+\s+when present and approved for implementation use$", re.I),
    re.compile(r"^applicable docs/architecture/, docs/adr/, and docs/design/ material$", re.I),
    re.compile(r"^current code and tests once implementation exists$", re.I),
    re.compile(r"^use the real accepted diff as the learning material$", re.I),
    re.compile(r"^(?:→\s*)?/(?:code-walkthrough|learning-review)\s+(?:fb|en)-[a-z0-9]+$", re.I),
    re.compile(r"^(?:→\s*)?targeted\s+/coach\s+only\s+where\s+deeper\s+practice\s+would\s+help$", re.I),
    re.compile(r"^do not create parallel implementation work merely to satisfy learning exercises$", re.I),
    re.compile(r"^when useful, distinguish what was$", re.I),
    re.compile(r"^personally implemented or directly used$", re.I),
    re.compile(r"^ai-generated but reviewed and understood$", re.I),
    re.compile(r"^studied or practiced separately$", re.I),
    re.compile(r"^not yet understood$", re.I),
    re.compile(r"^no learning note changes engineering acceptance status by itself$", re.I),
)


def _parse_local_work_item_doc(item_id: str, fallback_title: str, text: str) -> dict:
    title = fallback_title
    status_text = ""
    target_text = ""
    sections: dict[str, list[str]] = {
        "summary": [],
        "userOutcomes": [],
        "scope": [],
        "nonScope": [],
        "businessRules": [],
        "acceptanceCriteria": [],
        "dependencies": [],
        "openQuestions": [],
        "learningObjectives": [],
        "extra": [],
    }
    current = "preamble"
    in_fence = False

    def map_heading(heading: str) -> str:
        norm = re.sub(r"\s+", " ", heading).strip().casefold()
        if norm in {"summary", "problem", "problem / opportunity", "engineering goal"}:
            return "summary"
        if norm == "user outcomes":
            return "userOutcomes"
        if norm == "scope":
            return "scope"
        if norm in {"out of scope", "non-scope"}:
            return "nonScope"
        if norm in {
            "business rules", "major business / domain rules",
            "business & domain rules", "domain rules",
        }:
            return "businessRules"
        if norm in {
            "acceptance criteria", "acceptance summary",
            "verification", "verification summary",
        }:
            return "acceptanceCriteria"
        if norm == "dependencies":
            return "dependencies"
        if norm.startswith("open questions"):
            return "openQuestions"
        if norm == "learning objectives":
            return "learningObjectives"
        if norm == "requirement decomposition":
            return "decomposition"
        if norm == "start":
            return "start"
        return "extra"

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and stripped.startswith("# "):
            raw_h1 = stripped[2:].strip()
            cleaned_h1 = re.sub(
                rf"^(?:\[{re.escape(item_id)}\]|{re.escape(item_id)})\s*(?:[—–:-]\s*)?",
                "",
                raw_h1,
                flags=re.I,
            ).strip()
            if cleaned_h1:
                title = cleaned_h1
            continue
        if not in_fence and re.match(r"^#{2,3}\s+", stripped):
            heading_label = re.sub(r"^#{2,3}\s+", "", stripped).strip()
            current = map_heading(heading_label)
            continue
        if not stripped or stripped.startswith("<!--"):
            continue
        if _BRIEF_AUTHORITY_FOOTER_RE.match(stripped):
            continue
        if current == "preamble":
            m_status = re.match(r"^\s*(?:\*\*)?status(?:\*\*)?\s*:\s*(.+)$", stripped, re.I)
            if m_status:
                status_text = m_status.group(1).strip(" `*").lower()
                continue
            m_target = re.match(r"^\s*(?:\*\*)?target(?:\*\*)?\s*:\s*(.+)$", stripped, re.I)
            if m_target:
                target_text = m_target.group(1).strip(" `*")
                continue
            if _BRIEF_METADATA_LINE_RE.match(stripped):
                continue
            sections["summary"].append(stripped)
            continue
        if current == "decomposition":
            if _BRIEF_DECOMPOSITION_BOILERPLATE_RE.match(stripped):
                continue
            sections["extra"].append(stripped)
            continue
        if current == "start":
            if _ENABLER_START_BOILERPLATE_RE.match(stripped):
                continue
            sections["extra"].append(stripped)
            continue
        unbulleted = re.sub(r"^(?:[-*]\s+|\d+\.\s+)", "", stripped).strip()
        if _norm_work_item_text(unbulleted) in _EMPTY_REQUIREMENT_NORMS:
            continue
        sections[current].append(unbulleted)

    upper_target = target_text.upper()
    target_ver = "V3" if "V3" in upper_target else "V2" if "V2" in upper_target else "V1"
    if (
        target_ver == "V3"
        or "DIRECTIONAL" in upper_target
        or "CANDIDATE" in upper_target
        or status_text in {"candidate", "candidate_not_approved", "directional"}
    ):
        label = "v2-candidate"
        milestone_display = f"{target_ver} Candidate (`v2-candidate`)"
    elif (
        target_ver == "V2"
        or "PLANNED" in upper_target
        or "ROADMAP" in upper_target
        or status_text in {"roadmap", "planned"}
    ):
        label = "v2-planned"
        milestone_display = f"{target_ver} Planned (`v2-planned`)"
    else:
        label = "v1"
        milestone_display = "V1 Committed (`v1`)"

    local_completed = status_text in {
        "done", "completed", "closed", "not planned", "not_planned", "implemented", "merged",
    }
    summary_str = " ".join(sections["summary"]).strip()
    return {
        "id": item_id,
        "title": title,
        "summary": summary_str,
        "summaryLines": sections["summary"],
        "label": label,
        "milestoneDisplay": milestone_display,
        "localCompleted": local_completed,
        "userOutcomes": sections["userOutcomes"],
        "scope": sections["scope"],
        "nonScope": sections["nonScope"],
        "businessRules": sections["businessRules"],
        "acceptanceCriteria": sections["acceptanceCriteria"],
        "dependencies": sections["dependencies"],
        "openQuestions": sections["openQuestions"],
        "learningObjectives": sections["learningObjectives"],
        "extraLines": sections["extra"],
    }


def _unmatched_implementation_guide_lines(
    text: str, item_id: str, known_norm_blob: str, extra_known_norms: set[str],
) -> list[str]:
    unmatched: list[str] = []
    in_fence = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not stripped or stripped.startswith("<!--"):
            continue
        if not in_fence and stripped.startswith("# "):
            if "implementation & learning guide" not in stripped.casefold():
                unmatched.append(stripped)
            continue
        if not in_fence and re.match(r"^#{2,6}\s+", stripped):
            heading = re.sub(r"^#{2,6}\s+", "", stripped).strip().casefold()
            if heading not in _LEARNING_GUIDE_HEADINGS:
                unmatched.append(stripped)
            continue
        norm = _norm_work_item_text(stripped)
        if norm in _EMPTY_REQUIREMENT_NORMS:
            continue
        if any(pat.match(norm) for pat in _LEARNING_GUIDE_BOILERPLATE_PATTERNS):
            continue
        if norm in extra_known_norms or (norm and norm in known_norm_blob):
            continue
        unmatched.append(stripped)
    return unmatched


def _merge_manifest_and_local_item(manifest_item: dict | None, parsed_local: dict) -> dict:
    base = dict(manifest_item) if manifest_item is not None else {
        "id": parsed_local["id"],
        "title": parsed_local["title"],
        "summary": parsed_local["summary"] or parsed_local["title"],
        "label": parsed_local["label"],
        "milestoneDisplay": parsed_local["milestoneDisplay"],
        "userOutcomes": [],
        "scope": [],
        "nonScope": [],
        "businessRules": [],
        "acceptanceCriteria": [],
        "dependencies": [],
        "openQuestions": [],
    }
    if not base.get("summary") and parsed_local["summary"]:
        base["summary"] = parsed_local["summary"]
    for key in (
        "userOutcomes", "scope", "nonScope", "businessRules",
        "acceptanceCriteria", "dependencies", "openQuestions",
    ):
        existing_norms = {_norm_work_item_text(v) for v in base.get(key, [])}
        merged_vals = list(base.get(key, []))
        for val in parsed_local.get(key, []):
            norm = _norm_work_item_text(val)
            if norm and norm not in existing_norms:
                merged_vals.append(val)
                existing_norms.add(norm)
        base[key] = merged_vals
    base["extraLines"] = list(parsed_local.get("extraLines", []))
    return base


def _unmatched_local_brief_lines(parsed_local: dict, issue_title: str, issue_body: str) -> list[str]:
    issue_norm = _norm_work_item_text(issue_title + "\n" + issue_body)
    unmatched: list[str] = []
    for group_key in (
        "summaryLines", "userOutcomes", "scope", "nonScope",
        "businessRules", "acceptanceCriteria", "openQuestions", "extraLines",
    ):
        for line in parsed_local.get(group_key, []):
            norm = _norm_work_item_text(line)
            if norm in _EMPTY_REQUIREMENT_NORMS:
                continue
            if norm not in issue_norm:
                unmatched.append(line)
    for dep in parsed_local.get("dependencies", []):
        norm = _norm_work_item_text(dep)
        if norm in _EMPTY_REQUIREMENT_NORMS:
            continue
        dep_ids = [tok.upper() for tok in re.findall(rf"\b({WORK_ITEM_PATTERN})\b", dep, re.I)]
        if norm in issue_norm:
            continue
        if dep_ids and all(
            re.search(rf"(?<![A-Za-z0-9-]){re.escape(did)}(?![A-Za-z0-9-])", issue_body, re.I)
            for did in dep_ids
        ):
            continue
        unmatched.append(dep)
    return unmatched


def _clean_retired_issue_body(
    body: str, item_id: str, repo: str, retired_folders: set[str],
) -> tuple[str, bool]:
    spec_suffix = ""
    requirements_part = body or ""
    spec_match = ISSUE_SPEC_BLOCK_RE.fullmatch(requirements_part)
    if spec_match is not None:
        before = spec_match.group("before") or ""
        tail_start = len(before)
        spec_suffix = requirements_part[tail_start:]
        requirements_part = before

    has_marker = any(
        m.group(1).strip().upper() == item_id.upper()
        for m in re.finditer(r"<!--\s*project-forge-work-item:\s*(.*?)\s*-->", requirements_part, re.I)
    )
    retired_re = None
    if retired_folders:
        escaped_folders = "|".join(re.escape(name) for name in sorted(retired_folders))
        retired_re = re.compile(
            rf"https?://github\.com/{re.escape(repo)}/blob/[^/\s)>]+/docs/work-items/"
            rf"(?:{escaped_folders})/[^\s)>]*",
            re.I,
        )

    out_lines: list[str] = []
    in_dep_section = False
    for raw_line in requirements_part.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            in_dep_section = bool(re.match(r"^#+\s*Dependencies\b", stripped, re.I))
            out_lines.append(raw_line)
            continue
        if retired_re is not None and retired_re.search(raw_line):
            is_dep_line = in_dep_section or bool(
                re.match(r"^\s*(?:[-*]\s*)?(?:depends\s+on|dependency|dependencies)\b", stripped, re.I)
            )
            if not is_dep_line and _is_pointer_only_line(stripped, {item_id.upper()}):
                continue

            def _replace_md_link(match: re.Match[str]) -> str:
                label_txt = match.group(1).strip()
                url_txt = match.group(2)
                if not retired_re.fullmatch(url_txt.rstrip(".,;")):
                    return match.group(0)
                if WORK_ITEM_RE.fullmatch(label_txt):
                    return f"`{label_txt.upper()}`"
                return label_txt or item_id

            rewritten = re.sub(r"\[([^\]]*)\]\((https?://[^)\s]+)\)", _replace_md_link, raw_line)
            rewritten = retired_re.sub(f"`{item_id}`", rewritten)
            out_lines.append(rewritten)
        else:
            out_lines.append(raw_line)

    rebuilt = "\n".join(out_lines)
    if not has_marker:
        rebuilt = f"<!-- project-forge-work-item: {item_id} -->\n\n" + rebuilt.lstrip("\n")
    rebuilt = re.sub(r"\n{3,}", "\n\n", rebuilt).rstrip("\n")
    if spec_suffix:
        final_body = rebuilt + spec_suffix
    else:
        final_body = (rebuilt + "\n") if rebuilt else f"<!-- project-forge-work-item: {item_id} -->\n"
    return final_body, final_body != (body or "")


def retire_consumer_work_items(root: Path, *, apply: bool = False) -> dict:
    root = root.resolve()
    source = workspace_source(root)
    if source != "github-issues":
        fail(
            f"Work-item folder retirement requires workItemSource 'github-issues' "
            f"(found {source!r})"
        )
    base = root / "docs/work-items"
    refuse_symlink_components(root, base)
    if not base.exists():
        return {
            "status": "APPLIED" if apply else "PREVIEW",
            "repo": origin_repository(root),
            "workItemsPresent": False,
            "workItemsDirectoryRemoved": False,
            "writes": False,
            "counts": {"retire": 0, "preserve": 0},
            "issueCounts": {"create": 0, "hydrate": 0, "clean-links": 0, "verified": 0, "none": 0},
            "folders": [],
            "docUpdates": [],
        }
    if not base.is_dir():
        fail("docs/work-items must be a directory")

    repo = github_repository(root)
    managed_paths = _consumer_baseline_managed_paths(root)

    has_manifests = (
        (root / "PROJECT_BOOTSTRAP.json").exists()
        or (root / "PROJECT_REQUIREMENTS.json").exists()
    )
    manifest_by_id: dict[str, dict] = {}
    project_learning_norms: set[str] = set()
    if has_manifests:
        bootstrap_raw = _load_manifest_json(root, "PROJECT_BOOTSTRAP.json")
        if isinstance(bootstrap_raw, dict):
            for goal in ((bootstrap_raw.get("product") or {}).get("learningGoals") or []):
                if isinstance(goal, str) and goal.strip():
                    project_learning_norms.add(_norm_work_item_text(goal))
            for group in ("initialWorkItems", "roadmapWorkItems"):
                for raw_wi in ((bootstrap_raw.get("generation") or {}).get(group) or []):
                    if isinstance(raw_wi, dict):
                        for obj in (raw_wi.get("learningObjectives") or []):
                            if isinstance(obj, str) and obj.strip():
                                project_learning_norms.add(_norm_work_item_text(obj))
        try:
            for item in collect_manifest_work_items(root):
                manifest_by_id[item["id"]] = item
        except ValueError:
            manifest_by_id = {}

    entries = sorted(base.iterdir(), key=lambda p: p.name)
    folder_ids: dict[str, str] = {}
    for entry in entries:
        refuse_symlink_components(root, entry)
        if entry.is_dir():
            m_id = re.match(r"^((?:FB|EN)-[A-Za-z0-9]+)(?:-|$)", entry.name, re.I)
            if m_id:
                folder_ids[entry.name] = m_id.group(1).upper()

    known_ids = set(manifest_by_id) | set(folder_ids.values())
    all_issues = _list_all_repo_issues(root, repo)
    issues_by_id: dict[str, list[dict]] = {}
    conflicting_ids: set[str] = set()
    for issue in all_issues:
        claims = _issue_work_item_claims(issue, repo, root, known_ids)
        if len(claims) > 1:
            conflicting_ids.update(claims)
            continue
        if len(claims) == 1:
            cid = next(iter(claims))
            issues_by_id.setdefault(cid, []).append(issue)

    id_counts_on_disk: dict[str, int] = {}
    for fid in folder_ids.values():
        id_counts_on_disk[fid] = id_counts_on_disk.get(fid, 0) + 1

    preliminary: list[dict] = []
    for entry in entries:
        rel_entry = entry.relative_to(root).as_posix()
        if not entry.is_dir():
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": None,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "non-directory-entry",
                "files": [rel_entry],
                "unmatchedLines": [],
            })
            continue

        for sub in entry.rglob("*"):
            refuse_symlink_components(root, sub)

        child_files = sorted(
            p.relative_to(root).as_posix()
            for p in entry.rglob("*")
            if p.is_file()
        )
        child_names = [Path(rel).relative_to(rel_entry).as_posix() for rel in child_files]

        if any(rel in managed_paths for rel in child_files):
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": folder_ids.get(entry.name),
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "managed-baseline-path",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        item_id = folder_ids.get(entry.name)
        if not item_id:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": None,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "unrecognized-folder-name",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        if id_counts_on_disk.get(item_id, 0) > 1:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "duplicate-local-work-item-folders",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        supplemental = [
            rel for rel, name in zip(child_files, child_names)
            if name not in {"brief.md", "README.md", "implementation-guide.md"}
        ]
        if supplemental:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "supplemental-files",
                "files": child_files,
                "supplementalFiles": supplemental,
                "unmatchedLines": [],
            })
            continue

        primary_docs = [entry / n for n in ("brief.md", "README.md") if (entry / n).is_file()]
        if len(primary_docs) != 1:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "missing-or-ambiguous-primary-doc",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        if item_id in conflicting_ids:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "conflicting-issue-claims",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        matches = issues_by_id.get(item_id, [])
        if len(matches) > 1:
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "multiple-matching-issues",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        raw_primary = primary_docs[0].read_text(encoding="utf-8")
        slug_fallback = re.sub(rf"^{re.escape(item_id)}-?", "", entry.name, flags=re.I).replace("-", " ").strip() or item_id
        parsed_local = _parse_local_work_item_doc(item_id, slug_fallback, raw_primary)
        merged_item = _merge_manifest_and_local_item(manifest_by_id.get(item_id), parsed_local)

        if _REFUSAL_PROSE_RE.search(raw_primary):
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": matches[0].get("number") if matches else None,
                "issueState": matches[0].get("state") if matches else None,
                "url": matches[0].get("url") if matches else None,
                "reason": "refusal-prose-requires-reconciliation",
                "files": child_files,
                "unmatchedLines": [],
            })
            continue

        rendered_title, rendered_body = render_synced_issue(merged_item)
        if merged_item.get("extraLines"):
            extra_bullets = "\n".join(f"- {ln}" for ln in merged_item["extraLines"])
            rendered_body = rendered_body.rstrip("\n") + f"\n\n## Additional Notes\n\n{extra_bullets}\n"

        existing = matches[0] if matches else None
        guide_path = entry / "implementation-guide.md"
        guide_text = guide_path.read_text(encoding="utf-8") if guide_path.is_file() else None
        local_learning_norms = project_learning_norms | {
            _norm_work_item_text(v) for v in parsed_local.get("learningObjectives", [])
        }

        if existing is None:
            if parsed_local["localCompleted"]:
                preliminary.append({
                    "folder": entry.name,
                    "path": rel_entry,
                    "id": item_id,
                    "folderAction": "preserve",
                    "issueAction": "none",
                    "issueNumber": None,
                    "issueState": None,
                    "url": None,
                    "reason": "unlinked-completed-local-item",
                    "files": child_files,
                    "unmatchedLines": [],
                })
                continue
            if guide_text is not None:
                guide_unmatched = _unmatched_implementation_guide_lines(
                    guide_text, item_id,
                    _norm_work_item_text(rendered_title + "\n" + rendered_body),
                    local_learning_norms,
                )
                if guide_unmatched:
                    preliminary.append({
                        "folder": entry.name,
                        "path": rel_entry,
                        "id": item_id,
                        "folderAction": "preserve",
                        "issueAction": "none",
                        "issueNumber": None,
                        "issueState": None,
                        "url": None,
                        "reason": "unique-implementation-guide-content",
                        "files": child_files,
                        "unmatchedLines": guide_unmatched,
                    })
                    continue
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "retire",
                "issueAction": "create",
                "issueNumber": None,
                "issueState": None,
                "url": None,
                "reason": "create-missing-issue",
                "files": child_files,
                "unmatchedLines": [],
                "_title": rendered_title,
                "_body": rendered_body,
                "_label": merged_item["label"],
                "_removeLabels": [],
                "_entryPath": entry,
            })
            continue

        existing_title = str(existing.get("title") or "")
        existing_body = str(existing.get("body") or "")
        existing_labels = {
            lbl.get("name")
            for lbl in (existing.get("labels") or [])
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
        }
        stale_labels = sorted((set(MILESTONE_LABELS) - {merged_item["label"]}) & existing_labels)

        if _is_safe_unhydrated_stub(existing, merged_item) and not _is_self_contained_issue_body(existing_body, merged_item):
            if guide_text is not None:
                guide_unmatched = _unmatched_implementation_guide_lines(
                    guide_text, item_id,
                    _norm_work_item_text(rendered_title + "\n" + rendered_body),
                    local_learning_norms,
                )
                if guide_unmatched:
                    preliminary.append({
                        "folder": entry.name,
                        "path": rel_entry,
                        "id": item_id,
                        "folderAction": "preserve",
                        "issueAction": "none",
                        "issueNumber": existing.get("number"),
                        "issueState": existing.get("state"),
                        "url": existing.get("url"),
                        "reason": "unique-implementation-guide-content",
                        "files": child_files,
                        "unmatchedLines": guide_unmatched,
                    })
                    continue
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "retire",
                "issueAction": "hydrate",
                "issueNumber": existing.get("number"),
                "issueState": existing.get("state"),
                "url": existing.get("url"),
                "reason": "hydrate-pointer-stub",
                "files": child_files,
                "unmatchedLines": [],
                "_title": rendered_title,
                "_body": rendered_body,
                "_label": merged_item["label"],
                "_removeLabels": stale_labels,
                "_entryPath": entry,
            })
            continue

        unmatched_brief = _unmatched_local_brief_lines(parsed_local, existing_title, existing_body)
        if unmatched_brief or not existing_body.strip():
            preliminary.append({
                "folder": entry.name,
                "path": rel_entry,
                "id": item_id,
                "folderAction": "preserve",
                "issueAction": "none",
                "issueNumber": existing.get("number"),
                "issueState": existing.get("state"),
                "url": existing.get("url"),
                "reason": "unique-local-content",
                "files": child_files,
                "unmatchedLines": unmatched_brief or ["Issue body is empty"],
            })
            continue

        if guide_text is not None:
            guide_unmatched = _unmatched_implementation_guide_lines(
                guide_text, item_id,
                _norm_work_item_text(existing_title + "\n" + existing_body),
                local_learning_norms,
            )
            if guide_unmatched:
                preliminary.append({
                    "folder": entry.name,
                    "path": rel_entry,
                    "id": item_id,
                    "folderAction": "preserve",
                    "issueAction": "none",
                    "issueNumber": existing.get("number"),
                    "issueState": existing.get("state"),
                    "url": existing.get("url"),
                    "reason": "unique-implementation-guide-content",
                    "files": child_files,
                    "unmatchedLines": guide_unmatched,
                })
                continue

        preliminary.append({
            "folder": entry.name,
            "path": rel_entry,
            "id": item_id,
            "folderAction": "retire",
            "issueAction": "verified",
            "issueNumber": existing.get("number"),
            "issueState": existing.get("state"),
            "url": existing.get("url"),
            "reason": "issue-covers-local-content",
            "files": child_files,
            "unmatchedLines": [],
            "_existingBody": existing_body,
            "_entryPath": entry,
        })

    retired_folder_names = {
        row["folder"] for row in preliminary if row["folderAction"] == "retire"
    }
    needed_labels: set[str] = set()
    for row in preliminary:
        if row["folderAction"] != "retire":
            continue
        if row["issueAction"] in {"create", "hydrate"}:
            needed_labels.add(row["_label"])
        elif row["issueAction"] == "verified":
            cleaned_body, body_changed = _clean_retired_issue_body(
                row["_existingBody"], row["id"], repo, retired_folder_names,
            )
            if body_changed:
                row["issueAction"] = "clean-links"
                row["_body"] = cleaned_body

    counts = {"retire": 0, "preserve": 0}
    issue_counts = {"create": 0, "hydrate": 0, "clean-links": 0, "verified": 0, "none": 0}
    for row in preliminary:
        counts[row["folderAction"]] += 1
        issue_counts[row["issueAction"]] += 1

    all_retired = bool(preliminary) and counts["preserve"] == 0
    doc_changes: dict[str, tuple[str, str]] = {}
    if retired_folder_names:
        docs_manifest_rel = "docs/project-forge-docs.json"
        docs_manifest_path = root / docs_manifest_rel
        refuse_symlink_components(root, docs_manifest_path)
        if docs_manifest_path.is_file() and docs_manifest_rel not in managed_paths:
            old_docs_json = docs_manifest_path.read_text(encoding="utf-8")
            parsed_docs = json.loads(old_docs_json)
            if isinstance(parsed_docs, dict) and isinstance(parsed_docs.get("documents"), list):
                filtered_docs = [
                    doc for doc in parsed_docs["documents"]
                    if not (
                        isinstance(doc, dict)
                        and isinstance(doc.get("path"), str)
                        and any(
                            doc["path"].replace("\\", "/").startswith(f"docs/work-items/{fname}/")
                            for fname in retired_folder_names
                        )
                    )
                ]
                if len(filtered_docs) != len(parsed_docs["documents"]):
                    parsed_docs["documents"] = filtered_docs
                    new_docs_json = json.dumps(parsed_docs, indent=2) + "\n"
                    doc_changes[docs_manifest_rel] = (old_docs_json, new_docs_json)

        if all_retired:
            index_rel = "docs/index.md"
            index_path = root / index_rel
            refuse_symlink_components(root, index_path)
            if index_path.is_file() and index_rel not in managed_paths:
                old_index = index_path.read_text(encoding="utf-8")
                new_index = re.sub(
                    r"(?m)^-\s+Work items:\s+`docs/work-items/`\s*$",
                    "- Work items: GitHub Issues",
                    old_index,
                )
                if new_index != old_index:
                    doc_changes[index_rel] = (old_index, new_index)

    doc_updates = [
        {
            "path": rel,
            "diff": "".join(difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=rel, tofile=rel,
            )),
        }
        for rel, (before, after) in sorted(doc_changes.items())
    ]

    directory_removed = False
    writes = False
    if apply and retired_folder_names:
        for label in sorted(needed_labels):
            color, description = MILESTONE_LABELS[label]
            created_label = run(
                ["gh", "label", "create", label, "--repo", repo,
                 "--color", color, "--description", description, "--force"],
                root, timeout=30, check=False,
            )
            if created_label.returncode:
                fail(f"Unable to ensure milestone label {label!r} on {repo}")

        for row in preliminary:
            if row["folderAction"] != "retire":
                continue
            if row["issueAction"] == "create":
                created = run(
                    ["gh", "issue", "create", "--repo", repo,
                     "--title", row["_title"], "--body", row["_body"],
                     "--label", row["_label"]],
                    root, timeout=45, check=False,
                )
                if created.returncode:
                    fail(f"Unable to create GitHub Issue for {row['id']} before retiring {row['path']}")
                url = created.stdout.strip()
                row["url"] = url
                row["issueState"] = "OPEN"
                m_num = re.search(r"/issues/(\d+)", url)
                if m_num:
                    row["issueNumber"] = int(m_num.group(1))
            elif row["issueAction"] == "hydrate":
                cmd = [
                    "gh", "issue", "edit", str(row["issueNumber"]), "--repo", repo,
                    "--title", row["_title"], "--body", row["_body"],
                    "--add-label", row["_label"],
                ]
                for stale in row["_removeLabels"]:
                    cmd.extend(["--remove-label", stale])
                edited = run(cmd, root, timeout=45, check=False)
                if edited.returncode:
                    fail(
                        f"Unable to hydrate GitHub Issue #{row['issueNumber']} for {row['id']} "
                        f"before retiring {row['path']}"
                    )
            elif row["issueAction"] == "clean-links":
                edited = run(
                    ["gh", "issue", "edit", str(row["issueNumber"]), "--repo", repo,
                     "--body", row["_body"]],
                    root, timeout=45, check=False,
                )
                if edited.returncode:
                    fail(
                        f"Unable to clean retired work-item links on GitHub Issue #{row['issueNumber']} "
                        f"before retiring {row['path']}"
                    )

            entry_path: Path = row["_entryPath"]
            for sub in entry_path.rglob("*"):
                refuse_symlink_components(root, sub)
            shutil.rmtree(entry_path)
            writes = True

        for rel, (_, after) in doc_changes.items():
            doc_path = root / rel
            refuse_symlink_components(root, doc_path)
            doc_path.write_text(after, encoding="utf-8")
            writes = True

        if base.is_dir() and not any(base.iterdir()):
            base.rmdir()
            directory_removed = True
            writes = True

    public_folders = [
        {k: v for k, v in row.items() if not k.startswith("_")}
        for row in preliminary
    ]
    return {
        "status": "APPLIED" if apply else "PREVIEW",
        "repo": repo,
        "workItemsPresent": True,
        "workItemsDirectoryRemoved": directory_removed if apply else all_retired,
        "writes": writes,
        "counts": counts,
        "issueCounts": issue_counts,
        "folders": public_folders,
        "docUpdates": doc_updates,
    }


def format_work_item_retirement_preview(retirement: dict) -> str:
    if not retirement.get("workItemsPresent"):
        return "Work-item retirement: docs/work-items/ is already absent.\n"
    counts = retirement["counts"]
    icounts = retirement["issueCounts"]
    lines = [
        f"Work-item retirement preview ({retirement.get('repo')}): "
        f"retire={counts['retire']}, preserve={counts['preserve']} "
        f"(issues: create={icounts['create']}, hydrate={icounts['hydrate']}, "
        f"clean-links={icounts['clean-links']}, verified={icounts['verified']})"
    ]
    for row in retirement["folders"]:
        if row["folderAction"] == "retire":
            issue_ref = f"#{row['issueNumber']}" if row.get("issueNumber") else "new Issue"
            lines.append(
                f"  [RETIRE] {row['path']} -> {issue_ref} ({row['issueAction']})"
            )
        else:
            detail = ""
            if row.get("unmatchedLines"):
                sample = "; ".join(row["unmatchedLines"][:3])
                detail = f": {sample}"
            elif row.get("supplementalFiles"):
                detail = f": {', '.join(row['supplementalFiles'])}"
            lines.append(
                f"  [PRESERVE] {row['path']} ({row['reason']}){detail}"
            )
    for update in retirement.get("docUpdates") or ():
        lines.append(update["diff"].rstrip("\n"))
    return "\n".join(lines) + "\n"


def backlog_github_observation(root: Path, repo: str) -> dict:
    if not GITHUB_REPO_RE.fullmatch(repo):
        fail("Canonical GitHub repository is unavailable")
    owner, name = repo.split("/", 1)
    definitions = {
        "issues": ('issues(states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}',
                   "number title body url status { name category { key } }"),
        "merged": ('pullRequests(states: MERGED, orderBy: {field: UPDATED_AT, direction: DESC}',
                   "number title body url mergedAt headRefName"),
        "openPRs": ('pullRequests(states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}',
                    "number title body url headRefName"),
    }
    results = {key: [] for key in definitions}
    cursors: dict[str, str | None] = {key: None for key in definitions}
    seen: dict[str, set[str]] = {key: set() for key in definitions}
    observations = {"status": "observed", "complete": True, "calls": 0,
                    "planningStatuses": "observed", "diagnostics": []}
    status_field = True
    for _ in range(10):
        if not cursors:
            break
        fields = []
        for key, cursor in cursors.items():
            connection, selection = definitions[key]
            if key == "issues" and not status_field:
                selection = selection.replace(" status { name category { key } }", "")
            after = ", after: " + json.dumps(cursor) if cursor is not None else ""
            fields.append(f"{key}: {connection}, first: 100{after}) "
                          f"{{ nodes {{ {selection} }} pageInfo {{ hasNextPage endCursor }} }}")
        query = ("query Backlog($owner: String!, $name: String!) { "
                 "repository(owner: $owner, name: $name) { " + " ".join(fields) + " } }")
        response = run(["gh", "api", "graphql", "--hostname", "github.com",
                        "-f", "query=" + query, "-F", "owner=" + owner, "-F", "name=" + name],
                       root, timeout=30, check=False)
        observations["calls"] += 1
        try:
            payload = json.loads(response.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError("Backlog GitHub observation returned invalid JSON") from exc
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors and status_field and all(
            isinstance(error, dict) and re.search(
                r"(?:status.*(?:doesn't exist|does not exist|cannot query|unknown)|"
                r"(?:cannot query|unknown).*status)", str(error.get("message", "")), re.I)
            for error in errors
        ):
            status_field = False
            observations["planningStatuses"] = "unsupported"
            continue
        if response.returncode or errors:
            fail("Backlog GitHub observation failed")
        data = payload.get("data") if isinstance(payload, dict) else None
        repository = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repository, dict):
            fail("Backlog GitHub observation returned incomplete repository data")
        for key in list(cursors):
            connection = repository.get(key)
            nodes = connection.get("nodes") if isinstance(connection, dict) else None
            page = connection.get("pageInfo") if isinstance(connection, dict) else None
            if (not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes)
                    or not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool):
                fail(f"Backlog GitHub observation returned invalid {key} data")
            results[key].extend(nodes)
            if not page["hasNextPage"]:
                del cursors[key]
            else:
                cursor = page.get("endCursor")
                if not isinstance(cursor, str) or not cursor or cursor in seen[key]:
                    fail(f"Backlog GitHub {key} pagination did not advance")
                seen[key].add(cursor)
                cursors[key] = cursor
    if cursors:
        observations["complete"] = False
        observations["diagnostics"].append("GitHub pagination limit reached: " + ", ".join(sorted(cursors)))
    return {**results, "observation": observations}


def backlog_local_observation(root: Path) -> tuple[list[dict], list[str]]:
    base = root / "docs/work-items"
    if base.is_symlink():
        fail("Work-item directory symlink refused")
    if not base.is_dir():
        return [], ["Local work-item directory is unavailable"]
    items = []
    diagnostics = []
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or directory.is_symlink():
            continue
        identity = re.match(r"^((?:FB|EN)-[A-Za-z0-9]+)(?:-|$)", directory.name, re.I)
        if not identity:
            continue
        paths = [directory / name for name in ("brief.md", "README.md")
                 if (directory / name).is_file() and not (directory / name).is_symlink()]
        if len(paths) != 1:
            diagnostics.append(f"Ambiguous or missing brief: {directory.name}")
            continue
        body = paths[0].read_text(encoding="utf-8")
        title = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")),
                     identity.group(1).upper())
        status = re.search(r"(?im)^\s*(?:\*\*)?status\s*:\s*(?:\*\*)?\s*([^\n|]+)", body)
        state = status.group(1).strip(" `*").lower() if status else "unknown"
        if state in {"done", "completed", "closed", "not planned", "not_planned"}:
            continue
        target_match = re.search(r"(?im)^\s*(?:\*\*)?target\s*:\s*(?:\*\*)?\s*([^\n|]+)", body)
        target_text = target_match.group(1).strip(" `*").lower() if target_match else ""
        is_roadmap = bool(
            state in {"roadmap", "planned", "directional", "candidate", "candidate_not_approved"}
            or (target_text and re.search(r"\b(?:planned|directional|roadmap)\b", target_text)
                and "committed" not in target_text)
        )
        if state == "unknown":
            diagnostics.append(f"Local work-item status unavailable: {identity.group(1).upper()}")
        items.append({"id": identity.group(1).upper(), "title": title, "body": body,
                      "status": state, "roadmap": is_roadmap,
                      "path": paths[0].relative_to(root).as_posix()})
    return items, diagnostics


def _backlog_id_sort_key(identifier: str) -> tuple[int, int, str]:
    m_num = re.fullmatch(r"#(\d+)", identifier)
    if m_num:
        return (0, int(m_num.group(1)), identifier)
    m_pref = re.fullmatch(r"([A-Z]+)-0*(\d+)", identifier.upper())
    if m_pref:
        return (1, int(m_pref.group(2)), m_pref.group(1))
    return (2, 0, identifier.casefold())


def format_backlog_report(report: dict) -> str:
    obs = report.get("observation") or {}
    repo_label = f" ({report['repository']})" if report.get("repository") else ""
    comp = "complete" if obs.get("complete") else "incomplete"
    elapsed = f", {obs['elapsedMs']}ms" if "elapsedMs" in obs else ""
    lines = [
        f"Backlog [{report.get('source')}]{repo_label}: {report.get('openCount', 0)} open "
        f"| observation={obs.get('status')} ({comp}, {obs.get('calls', 0)} call(s){elapsed})"
    ]
    for diag in obs.get("diagnostics") or ():
        lines.append(f"  ! {diag}")
    if report.get("reconcileCandidates"):
        lines.append("Reconcile candidates (merged PR observed — confirm before closing):")
        for item in report["reconcileCandidates"]:
            lines.append(
                f"  - {item['id']} (PR #{item['pullRequest']}, {item['confidence']}/{item['evidence']}): {item['title']}"
            )
    if report.get("inFlight"):
        lines.append("In flight:")
        for item in report["inFlight"]:
            meta = []
            if item.get("planningStatus"):
                meta.append(str(item["planningStatus"]))
            if item.get("branches"):
                meta.append("branches=" + ",".join(item["branches"]))
            if item.get("pullRequests"):
                meta.append("PRs=" + ",".join(f"#{n}" for n in item["pullRequests"]))
            suffix = f" ({'; '.join(meta)})" if meta else ""
            lines.append(f"  - {item['id']}: {item['title']}{suffix}")
    if report.get("potentialDuplicates"):
        lines.append("Potential duplicates:")
        for dup in report["potentialDuplicates"]:
            lines.append(f"  - {' / '.join(dup['items'])} ({dup['evidence']})")
    lines.append("Top ready:")
    if report.get("topReady"):
        for item in report["topReady"]:
            prio = f"[{item['priority']}] " if item.get("priority") else ""
            lines.append(f"  - {item['id']} {prio}{item['title']}")
    else:
        lines.append("  (none)")
    return "\n".join(lines)


def backlog(root: Path, *, limit: int = 5, source: bool = False) -> dict:
    started = time.monotonic()
    if type(limit) is not int or not 1 <= limit <= 100:
        fail("Backlog limit must be between 1 and 100")
    mode = "github-issues" if source else workspace_source(root)
    repo = origin_repository(root)
    diagnostics: list[str] = []
    local = []
    if mode in {"local-docs", "hybrid"}:
        local, local_diagnostics = backlog_local_observation(root)
        diagnostics.extend(local_diagnostics)
    remote = {"issues": [], "merged": [], "openPRs": [],
              "observation": {"status": "not requested", "complete": True, "calls": 0,
                              "planningStatuses": "unavailable", "diagnostics": []}}
    if mode != "local-docs":
        if not repo:
            fail("Canonical GitHub origin is unavailable")
        remote = backlog_github_observation(root, repo)
        diagnostics.extend(remote["observation"]["diagnostics"])

    issues = []
    for issue in remote["issues"]:
        if (type(issue.get("number")) is not int or issue["number"] < 1
                or not isinstance(issue.get("title"), str)
                or not isinstance(issue.get("body") or "", str)):
            fail("Backlog GitHub observation returned an invalid issue")
        claims = _issue_work_item_claims(issue, repo, root, {item["id"] for item in local})
        if len(claims) > 1:
            diagnostics.append(f"Ambiguous identity: #{issue['number']}")
        issues.append({**issue, "id": f"#{issue['number']}", "claims": sorted(claims)})
    issues.sort(key=lambda item: item["number"])

    items = issues[:] if mode != "local-docs" else local[:]
    if mode == "hybrid":
        for item in local:
            claim_matches = [issue for issue in issues if item["id"] in issue["claims"]]
            explicit_matches = [
                issue for issue in claim_matches
                if has_explicit_issue_association(root, repo or "", issue, item["id"])
            ]
            if len(explicit_matches) == 1 and len(claim_matches) == 1 and len(explicit_matches[0]["claims"]) == 1:
                explicit_matches[0]["localPath"] = item["path"]
                if item.get("roadmap"):
                    explicit_matches[0]["roadmap"] = True
            elif not claim_matches:
                items.append({**item, "claims": [item["id"]]})
            else:
                diagnostics.append(f"Local identity not uniquely correlated: {item['id']}")

    claim_counts: dict[str, int] = {}
    for item in items:
        for claim in item.get("claims", []):
            claim_counts[claim] = claim_counts.get(claim, 0) + 1
    branches = git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    worktrees = worktree_branches(root)
    reconciled = []
    in_flight = []
    ready = []
    blocked = []
    duplicates = []

    def item_ids(item: dict) -> set[str]:
        return {item["id"], *(claim for claim in item.get("claims", [])
                               if claim_counts.get(claim) == 1)}

    def branch_matches(branch: str, item: dict) -> bool:
        for token in item_ids(item):
            clean = token.lstrip("#").lower()
            if re.match(rf"^work/{re.escape(clean)}(?:-|$)", branch.lower()):
                return True
        return False

    non_issue_ref_re = re.compile(
        r"\b(?:milestone|phase|step|item|pass|rule|principle|constitution|pr|pull\s+requests?|"
        r"option|slice|attempt|run|job|check|tier|gate|section|point|gap|finding|comment|thread)s?"
        r"\s+#\d+(?:\s*(?:/|,|and|or|&|-|–)\s*#?\d+)*",
        re.I,
    )
    non_ready_statuses = {
        "roadmap", "planned", "directional", "deferred", "blocked",
        "on hold", "on_hold", "waiting", "candidate", "candidate_not_approved",
    }

    def explicitly_kept_open(pr_text: str, item: dict) -> bool:
        for token in item_ids(item):
            pat = re.escape(token)
            if re.search(
                rf"\b(?:keep(?:s|ing)?|leave(?:s|ing)?)\s+(?:issue\s+)?{pat}\b[^\n]*\bopen\b"
                rf"|{pat}\b[^\n]*\bremains?\s+open\b",
                pr_text, re.I,
            ):
                return True
        return False

    for item in items:
        candidate = None
        for pr in sorted(remote["merged"], key=lambda row: row.get("number") or 0, reverse=True):
            if not pr.get("mergedAt"):
                continue
            text = _extract_identity_link_body(str(pr.get("title") or "") + "\n" + str(pr.get("body") or ""))
            if explicitly_kept_open(text, item):
                continue
            lines = [
                line for line in text.splitlines()
                if not re.search(
                    r"\b(?:related|depends|dependency|dependencies|blocked|blocks|"
                    r"prerequisite|see also)\b"
                    r"|\b(?:keep(?:s|ing)?|leave(?:s|ing)?)\s+#?\d*\s*open\b"
                    r"|\bremains?\s+open\b",
                    line, re.I,
                )
            ]
            clean_title = non_issue_ref_re.sub(" ", str(pr.get("title") or ""))
            same_repo_links = []
            closing_links = []
            cleaned_lines = []
            close_kw = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|complete[sd]?|deliver(?:s|ed)?)"
            negated_kw = r"(?:not|never|without|doesn't|didn't|won't|cannot)\s+(?:\w+\s+){0,2}"
            for line in lines:
                if re.search(r"\bout\s+of\s+scope\b", line, re.I):
                    continue
                for url in re.findall(r"https?://github\.com/[^\s)>]+", line, re.I):
                    trimmed = url.rstrip(".,;")
                    if re.match(rf"^https://github\.com/{re.escape(repo or '')}/issues/\d+(?:[?#]|\Z)",
                                trimmed, re.I):
                        same_repo_links.append(trimmed)
                        if (re.search(rf"\b{close_kw}\s+:?\s*{re.escape(trimmed)}", line, re.I)
                                and not re.search(rf"\b{negated_kw}{close_kw}\s+:?\s*{re.escape(trimmed)}", line, re.I)):
                            closing_links.append(trimmed)
                no_urls = re.sub(r"\[[^\]]*\]\(https?://[^)]+\)|https?://\S+", " ", line)
                cleaned_lines.append(non_issue_ref_re.sub(" ", no_urls))
            text = "\n".join(cleaned_lines)
            number = item.get("number")
            closing_ref = bool(
                number
                and re.search(rf"\b{close_kw}\s+:?\s*#{number}(?!\d)", text, re.I)
                and not re.search(rf"\b{negated_kw}{close_kw}\s+:?\s*#{number}(?!\d)", text, re.I)
            )
            closing_link = bool(number and any(re.match(
                rf"https://github\.com/{re.escape(repo or '')}/issues/{number}(?:[?#]|\Z)",
                url, re.I) for url in closing_links))
            title_ref = bool(number and re.search(
                rf"(?<![\w/#-])#{number}(?!\d)", clean_title))
            id_match = any(re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", text, re.I)
                           for token in item_ids(item) if not token.startswith("#"))
            branch_match = branch_matches(str(pr.get("headRefName") or ""), item)
            if closing_ref or closing_link or id_match or branch_match or title_ref:
                if closing_ref or closing_link:
                    ev_kind, conf = "closing-reference", "high"
                elif id_match:
                    ev_kind, conf = "work-item identity", "high"
                elif branch_match:
                    ev_kind, conf = "branch", "high"
                else:
                    ev_kind, conf = "title-reference", "medium"
                candidate = {"id": item["id"], "title": item["title"],
                             "pullRequest": pr.get("number"), "url": pr.get("url"),
                             "evidence": ev_kind, "confidence": conf}
                break
        if candidate:
            reconciled.append(candidate)
        active = sorted(branch for branch in branches if branch_matches(branch, item))
        open_prs = sorted(pr.get("number") for pr in remote["openPRs"]
                          if type(pr.get("number")) is int
                          and branch_matches(str(pr.get("headRefName") or ""), item))
        status_value = item.get("status")
        status_name = (status_value.get("name", "") if isinstance(status_value, dict)
                       else status_value if isinstance(status_value, str) else "")
        status_norm = status_name.casefold()
        status_active = status_norm in {"in progress", "in_progress", "in review", "in_review"}
        status_non_ready = status_norm in non_ready_statuses or (
            bool(item.get("roadmap")) and status_norm not in {"todo", "ready"}
        )
        if active or open_prs or status_active:
            in_flight.append({"id": item["id"], "title": item["title"], "branches": active,
                              "worktrees": [worktrees[branch] for branch in active if branch in worktrees],
                              "pullRequests": open_prs, "planningStatus": status_name or None})
        body = str(item.get("body") or "")
        dependencies = []
        dependency_section = False
        for line in body.splitlines():
            if re.match(r"^#+\s+", line):
                dependency_section = bool(re.match(r"^#+\s+dependencies\b", line, re.I))
                continue
            if dependency_section or re.match(r"^\s*(?:[-*]\s*)?(?:\*\*)?depends\s+on\b", line, re.I):
                value = line.strip(" -*\t")
                if value and not re.fullmatch(r"(?:none|n/?a|no dependencies)\.?", value, re.I):
                    dependencies.append(value)
        priority = re.search(r"\[P([012])\]", item["title"], re.I)
        if dependencies:
            blocked.append({"id": item["id"], "title": item["title"],
                            "dependencies": dependencies})
        local_unknown = mode in {"local-docs", "hybrid"} and "number" not in item and status_norm == "unknown"
        if (remote["observation"]["complete"] and not local_unknown and not status_non_ready
                and not candidate and not active and not open_prs and not status_active and not dependencies):
            ready.append({"id": item["id"], "title": item["title"],
                          "priority": f"P{priority.group(1)}" if priority else None,
                          "planningStatus": status_name or None,
                          "rationale": "No observed active work, merged PR, or explicit dependencies"})

    for index, first in enumerate(items):
        normalized = re.sub(r"\s+", " ", first["title"]).strip().casefold()
        for second in items[index + 1:]:
            shared = set(first.get("claims", [])) & set(second.get("claims", []))
            if shared or normalized == re.sub(r"\s+", " ", second["title"]).strip().casefold():
                duplicates.append({"items": [first["id"], second["id"]],
                                   "evidence": "exact identity" if shared else "exact title"})
    ready.sort(key=lambda item: (item["priority"] or "P3", _backlog_id_sort_key(item["id"])))
    reconciled.sort(key=lambda item: _backlog_id_sort_key(item["id"]))
    in_flight.sort(key=lambda item: _backlog_id_sort_key(item["id"]))
    blocked.sort(key=lambda item: _backlog_id_sort_key(item["id"]))
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    return {"source": mode, "repository": repo if mode != "local-docs" else None,
            "openCount": len(items), "reconcileCandidates": reconciled,
            "inFlight": in_flight, "blocked": blocked, "topReady": ready[:limit],
            "potentialDuplicates": duplicates,
            "observation": {**remote["observation"],
                            "elapsedMs": elapsed_ms,
                            "complete": remote["observation"]["complete"] and not diagnostics,
                            "diagnostics": diagnostics}}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    backlog_parser = commands.add_parser("backlog")
    backlog_parser.add_argument("--limit", type=int, default=5)
    backlog_parser.add_argument("--json", action="store_true")
    backlog_parser.add_argument("--root", type=Path, default=Path.cwd())

    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("action", choices=("status", "publish-preview", "publish-apply", "receipt",
                                                "reconcile", "failed-run", "clear-failed",
                                                "environment-status", "deploy-preview", "deploy-apply"))
    publish_parser.add_argument("--root", type=Path, default=Path.cwd())
    publish_parser.add_argument("--run-id", type=int)
    publish_parser.add_argument("--environment", choices=("local", "staging", "production"))
    publish_parser.add_argument("--expected-preview")
    publish_parser.add_argument("--confirmation-stdin", action="store_true")
    publish_parser.add_argument("--stream", action="store_true")
    publish_parser.add_argument("--json", action="store_true")

    add_routing_advice_parser(commands)
    setup_parser = commands.add_parser("setup")
    setup_mode = setup_parser.add_mutually_exclusive_group()
    setup_mode.add_argument("--check", action="store_true")
    setup_mode.add_argument("--apply", action="store_true")
    setup_parser.add_argument("--json", action="store_true")
    setup_parser.add_argument("--root", type=Path, default=Path.cwd())

    usage_parser = commands.add_parser("usage")
    usage_parser.add_argument("--days", type=int)
    attribution_mode = usage_parser.add_mutually_exclusive_group()
    attribution_mode.add_argument("--attribution", choices=("enable", "disable", "status", "retention-status", "retention-upgrade"))
    attribution_mode.add_argument("--attribution-report", action="store_true")
    attribution_mode.add_argument("--attribution-setup-status", action="store_true", help=argparse.SUPPRESS)
    attribution_mode.add_argument("--attribution-setup-enable", metavar="REPOSITORY", help=argparse.SUPPRESS)
    attribution_mode.add_argument("--cockpit-report", metavar="JSON", help="Versioned local cockpit query; requires --json")
    usage_parser.add_argument("--issue", type=int)
    usage_parser.add_argument("--workstation", action="store_true")
    usage_parser.add_argument("--all-workspaces", action="store_true")
    usage_parser.add_argument("--db", type=Path)
    usage_parser.add_argument("--json", action="store_true")
    usage_parser.add_argument("--summary", action="store_true", help="Bounded exact-workspace today summary (requires --json)")
    usage_parser.add_argument("--root", type=Path, default=Path.cwd())

    preflight_parser = commands.add_parser("preflight")
    preflight_parser.add_argument("id", nargs="?")
    preflight_parser.add_argument("--spec")
    preflight_parser.add_argument("--json", action="store_true")
    preflight_parser.add_argument("--root", type=Path, default=Path.cwd())
    add_issue_spec_parser(commands)

    branch_parser = commands.add_parser("branch")
    branch_parser.add_argument("id")
    branch_parser.add_argument("--json", action="store_true")
    branch_parser.add_argument("--root", type=Path, default=Path.cwd())

    plan_status_parser = commands.add_parser("plan-status")
    plan_status_parser.add_argument("id")
    plan_status_parser.add_argument("--json", action="store_true")
    plan_status_parser.add_argument("--root", type=Path, default=Path.cwd())

    add_review_record_parser(commands)

    accept_risk_parser = commands.add_parser("accept-risk")
    accept_risk_parser.add_argument("id")
    accept_risk_parser.add_argument("--root", type=Path, default=Path.cwd())

    copilot_parser = commands.add_parser("copilot-args")
    copilot_parser.add_argument("role", choices=tuple(COPILOT_ROLE_TIERS))
    copilot_parser.add_argument("id", nargs="?")
    copilot_parser.add_argument("--digest-path")
    copilot_parser.add_argument("--diagnosis-json")
    copilot_parser.add_argument("--model")
    copilot_parser.add_argument("--record-launch", action="store_true")
    copilot_parser.add_argument("--json", action="store_true")
    copilot_parser.add_argument("--root", type=Path, default=Path.cwd())

    run_review_parser = commands.add_parser("run-review")
    run_review_parser.add_argument("id")
    run_review_parser.add_argument("--stream", action="store_true")
    run_review_parser.add_argument("--json", action="store_true")
    run_review_parser.add_argument("--root", type=Path, default=Path.cwd())

    ship_parser = commands.add_parser("ship")
    ship_parser.add_argument("--id")
    ship_parser.add_argument("--title", required=True)
    ship_parser.add_argument("--base-sha", required=True)
    ship_parser.add_argument("--allow-path", action="append", required=True)
    ship_parser.add_argument("--doc-impact", choices=("none",))
    ship_parser.add_argument("--risk", choices=("light", "standard", "elevated"), default="standard")
    ship_parser.add_argument("--reviewed-head-sha")
    ship_parser.add_argument("--close-issue", action="store_true")
    ship_parser.add_argument("--dry-run", action="store_true")
    ship_parser.add_argument("--root", type=Path, default=Path.cwd())

    deliver_parser = commands.add_parser("deliver")
    deliver_mode = deliver_parser.add_mutually_exclusive_group(required=True)
    deliver_mode.add_argument("--status", action="store_true")
    deliver_mode.add_argument("--apply", action="store_true")
    deliver_mode.add_argument("--cockpit-status", action="store_true")
    deliver_mode.add_argument("--orchestrate", action="store_true")
    deliver_parser.add_argument("--phase", choices=ORCHESTRATE_PHASES)
    deliver_parser.add_argument("--expected-subject")
    deliver_parser.add_argument("--expected-state", choices=DELIVERY_STATES)
    deliver_parser.add_argument("--expected-head")
    deliver_parser.add_argument("--expected-base")
    deliver_parser.add_argument("--expected-pr-content")
    deliver_parser.add_argument("--pr", type=int)
    deliver_parser.add_argument("--work-item")
    deliver_parser.add_argument("--title")
    issue_choice = deliver_parser.add_mutually_exclusive_group()
    issue_choice.add_argument("--close-issue", type=int)
    issue_choice.add_argument("--keep-issue-open", type=int)
    deliver_parser.add_argument("--authorize-pr-preparation", action="store_true")
    deliver_parser.add_argument("--approve-merge", action="store_true")
    deliver_parser.add_argument("--confirm-cleanup", action="store_true")
    deliver_parser.add_argument("--handshake-file", type=Path)
    deliver_parser.add_argument("--json", action="store_true")
    deliver_parser.add_argument("--root", type=Path, default=Path.cwd())

    update_parser = commands.add_parser("update-package")
    update_parser.add_argument("--version")
    update_parser.add_argument("--tarball", type=Path)
    update_parser.add_argument("--expected-integrity")
    update_parser.add_argument("--apply", action="store_true")
    update_parser.add_argument("--root", type=Path, default=Path.cwd())

    workflow_parser = commands.add_parser("update-workflow")
    workflow_mode = workflow_parser.add_mutually_exclusive_group(required=True)
    workflow_mode.add_argument("--status", action="store_true")
    workflow_mode.add_argument("--apply", action="store_true")
    workflow_parser.add_argument("--version")
    workflow_parser.add_argument("--expected-integrity")
    workflow_parser.add_argument("--expected-preview")
    workflow_output = workflow_parser.add_mutually_exclusive_group()
    workflow_output.add_argument("--json", action="store_true")
    workflow_output.add_argument("--stream", action="store_true")
    workflow_parser.add_argument("--root", type=Path, default=Path.cwd())

    migrate_parser = commands.add_parser("migrate-consumer")
    migrate_mode = migrate_parser.add_mutually_exclusive_group()
    migrate_mode.add_argument("--preview", action="store_true")
    migrate_mode.add_argument("--apply", action="store_true")
    migrate_parser.add_argument("--retire-work-items", action="store_true")
    migrate_parser.add_argument("--json", action="store_true")
    migrate_parser.add_argument("--root", type=Path, default=Path.cwd())

    sync_issues_parser = commands.add_parser("sync-issues")
    sync_issues_mode = sync_issues_parser.add_mutually_exclusive_group()
    sync_issues_mode.add_argument("--dry-run", action="store_true")
    sync_issues_mode.add_argument("--apply", action="store_true")
    sync_issues_parser.add_argument("--overwrite", action="store_true")
    sync_issues_parser.add_argument("--initialize", action="store_true", help="Create only missing generated initial Issues")
    sync_issues_parser.add_argument("--expected-plan", help="SHA-256 of explicitly approved initialization preview")
    sync_issues_parser.add_argument("--json", action="store_true")
    sync_issues_parser.add_argument("--root", type=Path, default=Path.cwd())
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
        if args.command == "backlog":
            result = backlog(root, limit=args.limit)
            if args.json:
                print(json.dumps(result, sort_keys=True))
            else:
                print(format_backlog_report(result))
            return 0
        if args.command == "publish":
            if (root / "config/platform-development.json").exists():
                fail("Source is not a consumer publication workspace")
            if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
                fail("Select the exact Project root")
            helper = root / "tools/project-forge-deployment/project-forge-deploy.py"
            if not helper.is_file() or helper.resolve() != helper:
                fail("Installed Deployment helper unavailable; use existing Project Forge update guidance")
            command = [sys.executable, "-B", str(helper), "publish", args.action, "--root", str(root)]
            for flag, value in (("--run-id", args.run_id), ("--environment", args.environment),
                                ("--expected-preview", args.expected_preview)):
                if value is not None:
                    command.extend((flag, str(value)))
            for flag, value in (("--stream", args.stream), ("--json", args.json),
                                ("--confirmation-stdin", args.confirmation_stdin)):
                if value:
                    command.append(flag)
            # STDIN is either the native human input or internal VS Code confirmation;
            # streams are not buffered or reinterpreted by Core.
            return subprocess.run(command, cwd=root, check=False).returncode
        if args.command == "routing-advice":
            print(json.dumps(routing_advice(root, args.request), sort_keys=True))
            return 0
        if args.command == "setup":
            result = setup(root, apply=args.apply)
            if args.json:
                print(json.dumps(result, sort_keys=True))
            else:
                entries = result["modelRouting"]["targets"]
                print("setup " + result["modelRouting"]["mode"] + ": "
                      + ", ".join(item["name"] + "=" + item["status"] for item in entries))
            return 2 if result["status"] == "FAILED" else 0
        if args.command == "usage":
            module = _session_store_module(root)
            attribution_result = module.attribution_cli(root, args)
            if attribution_result is not None:
                return attribution_result
            args.days = 30 if args.days is None else args.days
            if args.summary:
                if not args.json or args.all_workspaces or args.days != 30:
                    fail("Usage summary requires --json and exact workspace scope")
                print(json.dumps(module.today_summary(root, db_path=args.db), sort_keys=True))
                return 0
            report = module.analyze_session_store(
                root, load_registry(root), db_path=args.db, days=args.days,
                all_workspaces=args.all_workspaces,
            )
            print(json.dumps(report, sort_keys=True) if args.json
                  else module.format_usage_report(report))
            return 0
        if args.command == "preflight":
            result = preflight(root, args.id, args.spec)
            print(json.dumps(result, indent=2, sort_keys=True) if args.json else
                  json.dumps(result, separators=(",", ":"), sort_keys=True))
            if (result["spec"]["exists"] and not result["spec"]["withinLimit"]
                    or any(item["exitCode"] != 0 for item in result["baselineChecks"])):
                return 2
            return 0
        if args.command == "branch":
            result = branch_work_item(root, args.id)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "spec":
            print(json.dumps(run_issue_spec(root, args), indent=2, sort_keys=True))
            return 0
        if args.command == "plan-status":
            result = plan_status(root, args.id)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "review-record":
            result = run_review_record(root, args.id, record=args.record)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "accept-risk":
            result = run_interactive_accept_risk(root, args.id)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "copilot-args":
            diag_ctx = None
            if args.diagnosis_json is not None:
                try:
                    parsed_diag = json.loads(args.diagnosis_json)
                except json.JSONDecodeError as exc:
                    raise ValueError("Invalid --diagnosis-json payload") from exc
                if not isinstance(parsed_diag, dict):
                    fail("--diagnosis-json must decode to a JSON object")
                diag_ctx = parsed_diag
            result = copilot_command_args(
                root, args.role, args.id, digest_path=args.digest_path,
                diagnosis_context=diag_ctx,
                record_launch=args.record_launch,
                requested_model=args.model,
            )
            print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
            return 0
        if args.command == "run-review":
            if args.stream:
                try:
                    run_review_stream(root, args.id, emit=emit_stream_event)
                    report = build_cockpit_delivery_report(
                        root, work_item=args.id, emit=emit_stream_event,
                    )
                    emit_stream_event("result", report=report)
                    return 2 if report["cockpitState"] == "BLOCKED" else 0
                except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                    emit_stream_event("error", diagnostic=str(exc))
                    return 2
            result = run_review_stream(root, args.id)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "ship":
            result = ship(
                root, selector=args.id, title=args.title, base=args.base_sha,
                allow_paths=args.allow_path, risk=args.risk,
                reviewed_head=args.reviewed_head_sha,
                close_issue=args.close_issue, dry_run=args.dry_run,
                doc_impact=args.doc_impact,
            )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "deliver":
            if getattr(args, "cockpit_status", False) or getattr(args, "orchestrate", False):
                return run_cockpit_delivery_stream(
                    root,
                    cockpit_status=args.cockpit_status,
                    orchestrate=args.orchestrate,
                    phase=args.phase,
                    expected_subject=args.expected_subject,
                    work_item=args.work_item,
                    pr_number=args.pr,
                    close_issue=args.close_issue,
                    keep_issue_open=args.keep_issue_open,
                    title=args.title,
                    handshake_file=getattr(args, "handshake_file", None),
                )
            try:
                if not confirm_delivery_issue(root, args):
                    print("PR preparation cancelled.", file=sys.stderr)
                    return 1
                extra_kw = {"work_item": args.work_item} if getattr(args, "work_item", None) is not None else {}
                result = deliver(
                    root, status=args.status, apply=args.apply,
                    expected_state=args.expected_state,
                    expected_head=args.expected_head,
                    expected_base=args.expected_base,
                    expected_pr_content=args.expected_pr_content,
                    pr_number=args.pr,
                    title=args.title, close_issue=args.close_issue,
                    keep_issue_open=args.keep_issue_open,
                    authorize_pr=args.authorize_pr_preparation,
                    approve_merge=args.approve_merge,
                    confirm_cleanup=args.confirm_cleanup,
                    **extra_kw,
                )
            except (ValueError, OSError, KeyError, TypeError,
                    subprocess.SubprocessError) as exc:
                result = delivery_payload(
                    "BLOCKED", error=str(exc),
                    next_action="Resolve the reported input or evidence gap, then request fresh status.",
                )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 2 if result["state"] == "BLOCKED" or result["error"] else 0
        if args.command == "update-package":
            result = update_package(
                root, version=args.version, tarball=args.tarball,
                expected_integrity=args.expected_integrity, apply=args.apply,
            )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "update-workflow":
            if (args.expected_integrity is not None or args.expected_preview is not None) and not args.apply:
                fail("Expected update identity requires --apply")
            if args.expected_preview is not None and (not args.version or not args.expected_integrity
                    or not SHA256_RE.fullmatch(args.expected_preview)):
                fail("Exact update preview requires version, integrity and preview digest")
            if args.stream and args.apply and args.expected_preview is None:
                fail("Streamed apply requires an exact confirmed preview digest")
            def stage_event(stage, state):
                # Loss of a presentation stream must not abort native writes.
                try:
                    print(json.dumps({"schemaVersion": 1, "event": "stage", "stage": stage, "state": state}),
                          flush=True)
                except BrokenPipeError:
                    pass
            options = {}
            if args.expected_preview is not None:
                options["expected_preview"] = args.expected_preview
            if args.stream:
                options["progress"] = stage_event
            result = update_workflow(
                root, apply=args.apply, version=args.version,
                expected_integrity=args.expected_integrity, **options,
            )
            if args.stream:
                print(json.dumps({"schemaVersion": 1, "event": "result", "report": result},
                                 sort_keys=True), flush=True)
            else:
                print(json.dumps(result, indent=2 if args.json else None, sort_keys=True))
            return 2 if result["status"] == "FAILED" else 0
        if args.command == "sync-issues":
            if args.overwrite and not args.apply:
                fail("--overwrite requires --apply")
            if args.initialize:
                if args.overwrite:
                    fail("--initialize never overwrites existing Issues")
                result = initialize_issues(root, apply=args.apply, expected_plan=args.expected_plan)
            else:
                if args.expected_plan is not None:
                    fail("--expected-plan requires --initialize")
                result = sync_issues(root, apply=args.apply, overwrite=args.overwrite)
            print(json.dumps(result, indent=2 if args.json else None, sort_keys=True))
            return 0
        result = migrate_consumer(
            root,
            apply=args.apply,
            retire_work_items=getattr(args, "retire_work_items", False),
        )
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2, sort_keys=True))
        elif args.apply:
            print(json.dumps({key: value for key, value in result.items() if key != "changes"},
                             indent=2, sort_keys=True))
        else:
            for item in result["changes"]:
                print(item["diff"], end="")
            if "workItemRetirement" in result:
                print(format_work_item_retirement_preview(result["workItemRetirement"]), end="")
            elif not result["changes"]:
                print("No migration changes required.")
        return 0
    except (DocImpactError, ActiveBlockerError) as exc:
        print(json.dumps(exc.payload, sort_keys=True))
        return 2
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error,
            subprocess.SubprocessError) as exc:
        parser.exit(2, f"forge_cli refused: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
