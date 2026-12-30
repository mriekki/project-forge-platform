#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import zipfile


PIN = Path(__file__).with_name("archify-pin.json")
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
ARTIFACT_ID = re.compile(r"[0-9a-f]{32}")
MAX_HTML = 32 * 1024 * 1024
MAX_ARTIFACT_ENTRIES = 256
REQUIRED = {"package.json", "bin/archify.mjs", "LICENSE", "LICENSE-MIT", "NOTICE", "THIRD_PARTY_NOTICES.md"}
# Citation collections in the pinned upstream repository-evidence contract.
COLLECTIONS = {
    "architecture": ("components", "connections"), "workflow": ("nodes", "edges"),
    "sequence": ("participants", "messages"), "dataflow": ("nodes", "flows"),
    "lifecycle": ("states", "transitions"), "erd": ("entities", "relationships"),
    "class": ("types", "relationships"), "tree": ("nodes", None),
    "timeline": ("events", None), "waterfall": ("spans", None),
}
GIT_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1",
           "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0"}


def load_pin() -> dict:
    pin = json.loads(PIN.read_text(encoding="utf-8"))
    version = pin["version"]
    if (not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or not SHA.fullmatch(pin["tagCommit"])
            or not re.fullmatch(r"[0-9a-f]{64}", pin["sha256"])
            or pin["url"] != f"https://github.com/tt-a1i/archify/releases/download/v{version}/archify.zip"
            or any(type(pin[k]) is not int or pin[k] <= 0 for k in ("size", "expandedSize", "minNodeMajor"))):
        raise ValueError("invalid Archify release pin")
    return pin


def wsl() -> bool:
    return sys.platform == "linux" and "microsoft" in os.uname().release.lower()


def cache_path() -> Path:
    home = Path.home().resolve(strict=True)
    cache = home / ".cache" / "project-forge" / "archify"
    for directory in (home / ".cache", cache.parent, cache):
        if os.path.lexists(directory):
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022):
                raise ValueError(f"unsafe or conflicting cache directory: {directory}")
    return cache


def regular(path: Path) -> bool:
    return stat.S_ISREG(path.lstat().st_mode) if os.path.lexists(path) else False


def inspect(pin: dict) -> tuple[str, Path | None]:
    if not wsl():
        return "unsupported-host", None
    target = cache_path() / pin["version"]
    if not os.path.lexists(target):
        return "absent", target
    if not stat.S_ISDIR(target.lstat().st_mode) or not regular(target / "archify.zip"):
        return "conflict", target
    return "present-unverified", target


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if (parsed.scheme != "https" or parsed.netloc != "release-assets.githubusercontent.com"
                or parsed.fragment):
            raise ValueError("unexpected Archify release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(pin: dict) -> bytes:
    opener = urllib.request.build_opener(ReleaseRedirect(), urllib.request.ProxyHandler({}))
    try:
        with opener.open(pin["url"], timeout=30) as stream:
            return stream.read(pin["size"] + 1)
    except urllib.error.URLError as error:
        raise ValueError(f"official Archify download failed ({type(error.reason).__name__})") from error


def runtime_files(pin: dict, contents: bytes) -> dict[str, tuple[bytes, int]]:
    if len(contents) != pin["size"] or hashlib.sha256(contents).hexdigest() != pin["sha256"]:
        raise ValueError("Archify ZIP size or SHA-256 does not match the release pin")
    files = {}
    with zipfile.ZipFile(io.BytesIO(contents)) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) != pin["expandedSize"]:
            raise ValueError("Archify ZIP expanded size differs from the release pin")
        for entry in entries:
            parts = entry.orig_filename.split("/")
            mode = entry.external_attr >> 16
            if (len(parts) < 2 or parts[0] != "archify"
                    or any(p in ("", ".", "..") for p in parts)
                    or "\\" in entry.orig_filename or "\x00" in entry.orig_filename
                    or not stat.S_ISREG(mode)):
                raise ValueError("unsafe entry in Archify ZIP")
            relative = "/".join(parts[1:])
            if relative in files:
                raise ValueError("duplicate entry in Archify ZIP")
            files[relative] = (archive.read(entry), 0o700 if mode & stat.S_IXUSR else 0o600)
    if not REQUIRED <= files.keys() or any(not files[name][0] for name in REQUIRED):
        raise ValueError("Archify ZIP is missing runtime files or required notices")
    package = json.loads(files["package.json"][0])
    if package.get("name") != "archify" or package.get("version") != pin["version"]:
        raise ValueError("Archify ZIP package identity or version is wrong")
    return files


def verified_runtime(pin: dict, target: Path) -> Path:
    archive = target / "archify.zip"
    runtime = target / "archify"
    if set(p.name for p in target.iterdir()) != {"archify.zip", "archify"} or not regular(archive):
        raise ValueError("cache contents conflict with the managed Archify layout")
    with archive.open("rb") as stream:
        files = runtime_files(pin, stream.read(pin["size"] + 1))
    directories = {parent.as_posix() for name in files for parent in Path(name).parents}

    def verify(directory: Path) -> None:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError("non-directory in managed Archify cache")
        directories.remove(directory.relative_to(runtime).as_posix())
        for path in directory.iterdir():
            relative = path.relative_to(runtime).as_posix()
            if relative in directories:
                verify(path)
            elif relative in files and regular(path):
                expected, mode = files.pop(relative)
                if path.stat().st_mode & 0o777 != mode or path.stat().st_size != len(expected):
                    raise ValueError(f"managed Archify file changed: {relative}")
                if path.read_bytes() != expected:
                    raise ValueError(f"managed Archify file changed: {relative}")
            else:
                raise ValueError(f"unmanaged path in Archify cache: {relative}")

    verify(runtime)
    if files or directories:
        raise ValueError("managed Archify cache is incomplete")
    return runtime


def install(pin: dict, target: Path) -> None:
    contents = download(pin)
    files = runtime_files(pin, contents)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache_path() != target.parent:
        raise ValueError("Archify cache path changed")
    with tempfile.TemporaryDirectory(prefix=".install-", dir=target.parent) as scratch:
        stage = Path(scratch) / "runtime"
        stage.mkdir(mode=0o700)
        archive = stage / "archify.zip"
        archive.write_bytes(contents)
        archive.chmod(0o600)
        for name, (data, mode) in files.items():
            path = stage / "archify" / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_bytes(data)
            path.chmod(mode)
        # A normal rename could replace a user-owned empty directory.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(-100, os.fsencode(stage), -100, os.fsencode(target), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), target)


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(["/usr/bin/git", "--no-replace-objects", "-C", str(repo), *args],
                            input=data if data is not None else b"", capture_output=True,
                            env=GIT_ENV, timeout=30)
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed for the selected evidence (exit {result.returncode})")
    return result.stdout


def repository_origin(source: Path) -> str:
    if Path(os.fsdecode(git(source, "rev-parse", "--show-toplevel").rstrip(b"\n"))) != source:
        raise ValueError("select the exact Git repository root")
    origin = git(source, "remote", "get-url", "origin").decode().strip()
    if not re.fullmatch(r"(?:https://|git@)[A-Za-z0-9.-]+[/:][A-Za-z0-9_./-]+", origin):
        raise ValueError("source origin must be a credential-free HTTPS or Git SSH address")
    return origin


def evidence_view(source: Path, destination: Path, revision: str, paths: list[str]) -> str:
    origin = repository_origin(source)
    if not SHA.fullmatch(revision) or git(source, "cat-file", "-t", revision) != b"commit\n":
        raise ValueError("select an exact, locally available commit")
    destination.mkdir()
    git(destination, "init", "-q", "--template=")
    git(destination, "remote", "add", "origin", origin)
    # Preserve identity using only the exact commit, ancestor trees for cited paths, and selected blobs.
    copied = set()

    def copy_object(kind: str, oid: str) -> None:
        if oid not in copied:
            if kind == "blob" and int(git(source, "cat-file", "-s", oid)) > 16 * 1024 * 1024:
                raise ValueError("selected source file exceeds Archify's verification limit")
            actual = git(destination, "hash-object", "-w", "-t", kind, "--stdin",
                         data=git(source, "cat-file", kind, oid)).decode().strip()
            if actual != oid:
                raise ValueError("selected Git object changed identity")
            copied.add(oid)

    copy_object("commit", revision)
    root_tree = git(source, "rev-parse", revision + "^{tree}").decode().strip()
    for path in sorted(set(paths)):
        parts = path.split("/")
        if any(part in ("", ".", "..", ".git") for part in parts) or "\\" in path:
            raise ValueError("evidence paths must name repo-relative tracked files")
        tree = root_tree
        for index, part in enumerate(parts):
            copy_object("tree", tree)
            entry = git(source, "--literal-pathspecs", "ls-tree", "-z", tree, "--", part)
            meta, sep, name = entry.partition(b"\t")
            if not sep or name != os.fsencode(part) + b"\0":
                raise ValueError(f"evidence file not tracked at the selected commit: {path}")
            mode, kind, oid = meta.decode().split()
            if index == len(parts) - 1 and kind == "blob" and mode in ("100644", "100755"):
                copy_object("blob", oid)
            elif index < len(parts) - 1 and kind == "tree":
                tree = oid
            else:
                raise ValueError(f"evidence must be a tracked regular file: {path}")
    return origin


def sandbox_prefix() -> list[str]:
    bwrap = Path("/usr/bin/bwrap")
    if not bwrap.is_file():
        raise ValueError("existing Bubblewrap is required for isolated Archify")
    command = [str(bwrap), "--die-with-parent", "--unshare-all", "--unshare-net", "--clearenv",
               "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--dir", "/tmp/home"]
    for system in ("/bin", "/sbin", "/lib", "/lib64", "/etc/alternatives", "/etc/fonts", "/etc/ld.so.cache"):
        if Path(system).exists():
            command += ["--ro-bind", system, system]
    return command


def isolated_run(runtime: Path, args: list[str], *, output: Path, browser: Path | None = None,
                 evidence: Path | None = None, candidate: Path | None = None) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        raise ValueError("existing compatible Node is required for isolated Archify")
    node = Path(node).resolve(strict=True)
    command = [*sandbox_prefix(), "--ro-bind", str(node), "/forge/node",
               "--ro-bind", str(runtime), "/archify", "--bind", str(output), "/out", "--chdir", "/out"]
    environment = {**GIT_ENV, "HOME": "/tmp/home", "ARCHIFY_UPDATE_CHECK_DISABLED": "1"}
    if browser is not None:
        if browser.parent.name == "chrome-linux64" and browser.name == "chrome":
            command += ["--ro-bind", str(browser.parent), "/chromium"]
            environment["ARCHIFY_CHROME"] = "/chromium/chrome"
        elif browser.is_relative_to("/usr") and browser.name in ("chrome", "chromium", "chromium-browser"):
            environment["ARCHIFY_CHROME"] = str(browser)
        else:
            raise ValueError("select an existing system Chromium or Playwright chrome-linux64/chrome")
        if not browser.is_file() or not os.access(browser, os.X_OK):
            raise ValueError("selected Chromium is not executable")
    if evidence is not None and candidate is not None:
        command += ["--ro-bind", str(evidence), "/evidence", "--ro-bind", str(candidate), "/input.json"]
    for key, value in environment.items():
        command += ["--setenv", key, value]
    version = subprocess.run([*command, "/forge/node", "--version"], capture_output=True,
                             text=True, timeout=15)
    match = re.fullmatch(r"v(\d+)\.\d+\.\d+\s*", version.stdout)
    if version.returncode or not match:
        raise ValueError(f"isolated Node probe failed: {version.stderr.strip()[-800:]}")
    if int(match[1]) < load_pin()["minNodeMajor"]:
        raise ValueError("installed Node version is incompatible with the Archify pin")
    return subprocess.run([*command, "/forge/node", "/archify/bin/archify.mjs", *args],
                          capture_output=True, text=True, timeout=180)


def artifact_store() -> Path:
    return Path("/tmp") / f"project-forge-archify-{os.getuid()}"


def private_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe or conflicting private Archify output directory")
    return path


def artifact_area(source: Path, origin: str, revision: str, *, create: bool = False) -> Path:
    if not SHA.fullmatch(revision):
        raise ValueError("invalid Archify artifact revision")
    scope = hashlib.sha256(os.fsencode(source) + b"\0" + origin.encode()).hexdigest()
    parent = private_directory(artifact_store(), create=create)
    workspace = private_directory(parent / scope, create=create)
    return private_directory(workspace / revision, create=create)


def checked_file(path: Path, limit: int, *, private: bool = True) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or private and info.st_mode & 0o077 or not 0 < info.st_size <= limit):
            raise ValueError("unsafe or oversized Archify artifact file")
        data = stream.read(limit + 1)
        if not 0 < len(data) == info.st_size <= limit:
            raise ValueError("Archify artifact file changed while being read")
        return data


def artifact(area: Path, source: Path, origin: str, revision: str, identifier: str) -> tuple[dict, bytes]:
    if not ARTIFACT_ID.fullmatch(identifier):
        raise ValueError("invalid Archify artifact ID")
    directory = private_directory(area / identifier)
    data = checked_file(directory / "diagram.html", MAX_HTML)
    row = json.loads(checked_file(directory / "completion.json", 8192))
    expected = {"id": identifier, "workspace": str(source), "repository": origin,
                "revision": revision, "sha256": hashlib.sha256(data).hexdigest()}
    if (not isinstance(row, dict) or set(row) != {*expected, "type", "title"}
            or any(row[key] != value for key, value in expected.items())
            or not isinstance(row["type"], str) or row["type"] not in COLLECTIONS
            or not isinstance(row["title"], str) or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,120}", row["title"])):
        raise ValueError("Archify artifact completion or content identity does not match")
    return {key: row[key] for key in ("id", "type", "title", "revision", "sha256")}, data


def workspace_revision(repo: Path) -> tuple[Path, str, str]:
    source = repo.resolve(strict=True)
    origin = repository_origin(source)
    revision = git(source, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if not SHA.fullmatch(revision):
        raise ValueError("no exact workspace revision available")
    return source, origin, revision


def list_artifacts(repo: Path) -> dict:
    source, origin, revision = workspace_revision(repo)
    artifacts = []
    rejected = 0
    try:
        area = artifact_area(source, origin, revision)
    except FileNotFoundError:
        return {"status": "listed", "revision": revision, "artifacts": artifacts, "rejected": rejected}
    with os.scandir(area) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ARTIFACT_ENTRIES:
                raise ValueError("too many Archify results for the selected revision")
            if not ARTIFACT_ID.fullmatch(entry.name):
                continue
            try:
                row, _data = artifact(area, source, origin, revision, entry.name)
            except (OSError, ValueError, TypeError):
                rejected += 1
            else:
                artifacts.append(row)
    return {"status": "listed", "revision": revision, "artifacts": sorted(artifacts, key=lambda row: row["id"]),
            "rejected": rejected}


def viewer_command() -> list[str]:
    runtime = Path("/run/user") / str(os.getuid())
    display = os.environ.get("WAYLAND_DISPLAY", "")
    if os.environ.get("XDG_RUNTIME_DIR") != str(runtime) or not re.fullmatch(r"wayland-\d+", display):
        raise ValueError("interactive viewing requires the native WSLg Wayland session")
    private_directory(runtime)
    socket = (runtime / display).stat()
    if not stat.S_ISSOCK(socket.st_mode) or socket.st_uid != os.getuid():
        raise ValueError("the WSLg Wayland socket is unavailable")
    chromium = Path("/usr/lib/chromium/chromium")
    browser_mount = []
    if not chromium.is_file() or not os.access(chromium, os.X_OK):
        cache = Path.home().resolve(strict=True) / ".cache" / "ms-playwright"
        candidates = []
        if cache.is_dir() and cache.resolve() == cache and cache.stat().st_uid == os.getuid():
            for entry in cache.iterdir():
                match = re.fullmatch(r"chromium-(\d+)", entry.name)
                browser = entry / "chrome-linux64/chrome"
                if (match and regular(browser) and browser.resolve() == browser
                        and browser.stat().st_uid == os.getuid() and os.access(browser, os.X_OK)):
                    candidates.append((int(match[1]), browser))
        if not candidates:
            raise ValueError("interactive viewing requires existing Chromium or Playwright Chromium on WSL")
        browser = max(candidates)[1]
        browser_mount = ["--ro-bind", str(browser.parent), "/chromium"]
        chromium = Path("/chromium/chrome")
    return [*sandbox_prefix(), "--new-session", "--tmpfs", "/dev/shm", "--dir", "/tmp/wayland",
            "--ro-bind", str(runtime / display), "/tmp/wayland/wayland-0",
            *browser_mount, "--ro-bind-data", "0", "/view/diagram.html",
            "--setenv", "HOME", "/tmp/home", "--setenv", "XDG_RUNTIME_DIR", "/tmp/wayland",
            "--setenv", "WAYLAND_DISPLAY", "wayland-0", "--setenv", "LANG", "C.UTF-8",
            "--", str(chromium), "--ozone-platform=wayland", "--disable-gpu",
            "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
            "--user-data-dir=/tmp/profile", "--app=file:///view/diagram.html"]


def open_artifact(repo: Path, identifier: str, expected_revision: str, expected_digest: str) -> dict:
    source, origin, revision = workspace_revision(repo)
    if revision != expected_revision or not DIGEST.fullmatch(expected_digest):
        raise ValueError("Archify artifact selection is stale; reopen the picker")
    area = artifact_area(source, origin, revision)
    row, data = artifact(area, source, origin, revision, identifier)
    if row["sha256"] != expected_digest:
        raise ValueError("Archify artifact changed since selection; reopen the picker")
    # Bind the checked bytes, not a path Chromium could reopen after a replacement.
    result = subprocess.run(viewer_command(), input=data, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError(f"offline Archify viewer failed (exit {result.returncode}): "
                         f"{result.stderr.decode(errors='replace').strip()[-1000:]}")
    return {"status": "closed", **row}


def citations_in(candidate: dict, diagram_type: str, allowed_paths: list[str]) -> list[dict]:
    nodes, edges = COLLECTIONS[diagram_type]
    citations = []
    for collection, field in ((nodes, "sources"), (edges, "citations")):
        if collection is None:
            continue
        for element in candidate.get(collection, []):
            for citation in element.get(field, []):
                path = citation.get("path")
                line = citation.get("line")
                end_line = citation.get("end_line", line)
                if type(line) is not int or line < 1 or type(end_line) is not int or end_line < line:
                    raise ValueError("every diagram citation must specify a positive file line or range")
                if path not in allowed_paths:
                    raise ValueError(f"diagram citation outside the authorized source paths: {path}")
                citations.append({"path": path, "line": line, "endLine": end_line})
    if not citations:
        raise ValueError("diagram requires at least one authorized file and line citation")
    return citations


def render(runtime: Path, args: argparse.Namespace) -> dict:
    if not regular(args.candidate):
        raise ValueError("candidate must be a regular JSON file")
    with args.candidate.open("rb") as stream:
        candidate_data = stream.read(4 * 1024 * 1024 + 1)
    if len(candidate_data) > 4 * 1024 * 1024:
        raise ValueError("candidate JSON exceeds 4 MiB")
    candidate = json.loads(candidate_data)
    meta = candidate.get("meta", {})
    repo = meta.get("repository", {})
    if repo.get("link_mode") != "local-only" or "base_revision" in repo:
        raise ValueError("use exact single-commit repository evidence with link_mode: local-only")
    if candidate.get("diagram_type") != args.type:
        raise ValueError("candidate diagram_type differs from the selected mode")
    revision = repo.get("revision", "")
    citations = citations_in(candidate, args.type, args.source_path)
    cited_paths = sorted({citation["path"] for citation in citations})
    with tempfile.TemporaryDirectory(prefix="forge-archify-input-", dir="/tmp") as scratch:
        area = Path(scratch)
        evidence = area / "evidence"
        source = args.repo_root.resolve(strict=True)
        origin = evidence_view(source, evidence, revision, cited_paths)
        if origin != repo.get("url"):
            raise ValueError("candidate repository URL must match the selected credential-free origin")
        input_file = area / "input.json"
        input_file.write_bytes(candidate_data)
        area = artifact_area(source, origin, revision, create=True)
        result_dir = Path(tempfile.mkdtemp(prefix=".render-", dir=area))
        keep = False
        try:
            result = isolated_run(runtime, ["finalize", args.type, "/input.json", "/out/diagram.html",
                                            "--repo-root", "/evidence", "--quality", args.quality, "--json"],
                                  output=result_dir, browser=args.browser.resolve(strict=True),
                                  evidence=evidence, candidate=input_file)
            html = result_dir / "diagram.html"
            if result.returncode or not regular(html) or html.stat().st_size == 0:
                raise ValueError(f"Archify finalize failed (exit {result.returncode}): "
                                 f"{(result.stdout + result.stderr).strip()[-1600:]}")
            summary = json.loads((result_dir / "diagram.finalize-summary.json").read_text(encoding="utf-8"))
            if summary.get("status") != "pass" or any(
                    summary.get("gates", {}).get(gate) != "pass"
                    for gate in ("validate", "deliver", "check", "browser-check")):
                raise ValueError("Archify did not verify all finalization gates")
            references = summary.get("repositoryReferences", {})
            if (references.get("status") != "verified" or references.get("revision") != revision
                    or references.get("count") != len(citations)
                    or summary.get("specification", {}).get("sha256") != hashlib.sha256(candidate_data).hexdigest()):
                raise ValueError("Archify did not verify the exact candidate and all its repository citations")
            data = checked_file(html, MAX_HTML, private=False)
            html.chmod(0o600)
            identifier = secrets.token_hex(16)
            title = re.sub(r"[\x00-\x1f\x7f]+", " ", meta["title"]).strip()[:120] or args.type
            completion = result_dir / "completion.json"
            with completion.open("x", encoding="utf-8") as stream:
                json.dump({"id": identifier, "workspace": str(source), "repository": origin,
                           "revision": revision, "sha256": hashlib.sha256(data).hexdigest(),
                           "type": args.type, "title": title}, stream)
            completion.chmod(0o600)
            final = result_dir.rename(area / identifier)
            keep = True
            return {"status": "ready", "html": str(final / html.name), "repository": origin,
                    "revision": revision, "sourcePaths": cited_paths, "citations": citations}
        finally:
            if not keep:
                shutil.rmtree(result_dir)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Optional, pinned Archify for native WSL",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Setup: status is read-only and does not run Archify. doctor explicitly verifies
the pin and checks it with existing Node and Bubblewrap; Chromium is checked
when rendering. Present the exact pin, cache path and action before asking
for separate confirmation. install/update --confirm can download only the
official pin; uninstall --confirm removes only that intact cached version.
Do not install prerequisites or resolve conflicts automatically.

Visualization: choose from {", ".join(COLLECTIONS)}.
Never start an AI request or invoke this implicitly. State scope, evidence
coverage, prerequisites, inference and unobserved runtime. List documented
modes separately from those tested; do not claim diagnosis or export support.

For requested HTML, first check status/doctor. Read the relevant upstream
schema and examples from the verified runtime. Author upstream candidate JSON
with meta.repository (credential-free origin, exact revision, link_mode
local-only) and tracked path/line citations. Use render --help for syntax.
Before rendering private inputs, get separate approval for the exact repo,
revision and each --source-path. Keep candidates and outputs local and
disposable; never bypass isolation or upstream checks. Report the resulting
HTML path, exact revision and citations, or the failure and a text/Mermaid
fallback. Use list-artifacts and open-artifact for verified, current-revision
outputs in the offline WSLg viewer. Save, export or publish only with
separate explicit authorization.""",
    )
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("status")
    subs.add_parser("doctor")
    for action in ("install", "update", "uninstall"):
        subs.add_parser(action).add_argument("--confirm", action="store_true")
    for action in ("install", "update"):
        subs.choices[action].add_argument("--expect-pin")
    listing = subs.add_parser("list-artifacts")
    listing.add_argument("--repo-root", type=Path, required=True)
    opening = subs.add_parser("open-artifact")
    opening.add_argument("--repo-root", type=Path, required=True)
    opening.add_argument("--id", required=True)
    opening.add_argument("--revision", required=True)
    opening.add_argument("--sha256", required=True)
    diagram = subs.add_parser("render")
    diagram.add_argument("type", choices=COLLECTIONS)
    diagram.add_argument("candidate", type=Path)
    diagram.add_argument("--repo-root", type=Path, required=True)
    diagram.add_argument("--source-path", action="append", required=True)
    diagram.add_argument("--browser", type=Path, required=True)
    diagram.add_argument("--quality", choices=("standard", "showcase"), default="standard")
    diagram.add_argument("--confirm-inputs", action="store_true")
    args = parser.parse_args()
    try:
        if args.action in ("list-artifacts", "open-artifact"):
            if not wsl():
                raise ValueError("Archify artifacts are supported only in native WSL")
            row = (list_artifacts(args.repo_root) if args.action == "list-artifacts"
                   else open_artifact(args.repo_root, args.id, args.revision, args.sha256))
            print(json.dumps(row))
            return 0
        pin = load_pin()
        state, target = inspect(pin)
        row = {"status": state, "version": pin["version"], "pinSha256": pin["sha256"],
               "path": str(target) if target else None}
        if args.action == "status":
            print(json.dumps(row))
            return 0
        if target is None:
            raise ValueError("Archify integration is supported only in native WSL")
        if state == "conflict":
            raise ValueError(f"refusing unmanaged Archify cache entry: {target}")
        if args.action in ("install", "update", "uninstall") and not args.confirm:
            print(json.dumps({**row, "status": "declined", "detail": "No changes; --confirm is required"}))
            return 0
        if args.action in ("install", "update") and args.expect_pin is not None:
            if args.expect_pin != pin["sha256"] or state != ("absent" if args.action == "install" else "present-unverified"):
                raise ValueError("Archify pin or cache state changed; request setup again")
        if args.action in ("install", "update") and state == "absent":
            install(pin, target)
            print(json.dumps({**row, "status": "installed"}))
            return 0
        if args.action == "uninstall" and state == "absent":
            print(json.dumps(row))
            return 0
        if state == "absent":
            raise ValueError("optional Archify is absent; use explicit setup or text/Mermaid")
        runtime = verified_runtime(pin, target)
        if args.action == "uninstall":
            with tempfile.TemporaryDirectory(prefix=".uninstall-", dir=target.parent) as scratch:
                removed = Path(scratch) / "runtime"
                target.rename(removed)
            row["status"] = "uninstalled"
        elif args.action == "doctor":
            with tempfile.TemporaryDirectory(prefix="forge-archify-doctor-", dir="/tmp") as scratch:
                result = isolated_run(runtime, ["doctor"], output=Path(scratch))
            if result.returncode:
                raise ValueError(f"Archify doctor failed: {(result.stdout + result.stderr).strip()[-1600:]}")
            row.update(status="ready", browser="checked-on-render", detail=result.stdout.strip())
        elif args.action == "render":
            if not args.confirm_inputs:
                raise ValueError("render requires explicit authorization for these repo inputs and --confirm-inputs")
            row.update(render(runtime, args))
        else:
            row["status"] = "current"
        print(json.dumps(row))
        return 0
    except (AttributeError, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired,
            TypeError, ValueError, zipfile.BadZipFile) as error:
        print(json.dumps({"status": "failed", "error": str(error)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
