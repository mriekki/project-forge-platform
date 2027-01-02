"""Opt-in publication previews; GitHub remains the publication authority.

This module never builds or pushes images. Only the explicitly confirmed owner
transition may dispatch the project's existing workflow. No deployment follows.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlencode

from .application_publication_status import publication_status, run_identity, positive_id
from .evidence_records import github_get, read_blob, read_record, repository_name, SLUG, COMMIT
from .private_image_publication import check_private_package
from .errors import DeploymentKitError

CONTRACT = "PUBLISH_COCKPIT.json"
WORKFLOW = "publish-image.yml"
CI = "ci.yml"
DIGEST = re.compile(r"[a-f0-9]{64}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
PHRASE = re.compile(r"PUBLISH PRIVATE [A-Z0-9][A-Z0-9 -]{0,79} IMAGE")
MAX_RECORD = 65536
INTENT_KEYS = ("schemaVersion", "repository", "sourceCommit", "ciRunId", "workflowId", "previewDigest")


class Refused(ValueError):
    """Safe diagnostic only; do not echo provider or configuration data."""


def require(condition, message):
    if not condition:
        raise Refused(message)


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def exact_keys(value, keys):
    return isinstance(value, dict) and set(value) == set(keys)


def safe_record(path: Path, *, private=False):
    try:
        before = path.lstat()
        require(path.resolve(strict=True) == path and stat.S_ISREG(before.st_mode)
                and before.st_nlink == 1 and 0 < before.st_size <= MAX_RECORD,
                "Unsafe or oversized contract/evidence file")
        if private:
            require(before.st_uid == os.getuid() and before.st_mode & 0o077 == 0,
                    "Private binding/evidence must be owned and mode 0600")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            require(os.path.samestat(before, opened), "Contract changed during read")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(MAX_RECORD + 1)
            require(len(data) == opened.st_size <= MAX_RECORD
                    and os.fstat(fd).st_mtime_ns == opened.st_mtime_ns
                    and os.path.samestat(path.lstat(), opened),
                    "Contract changed during read")
        finally:
            os.close(fd)
        return read_record(data)
    except (OSError, ValueError) as exc:
        if isinstance(exc, Refused):
            raise
        raise Refused("Contract or evidence unavailable") from None


def validate_contract(value, repository):
    repository_name(repository)
    require(exact_keys(value, ("schemaVersion", "ownerRepo", "appSlug", "publisher",
                               "schemaFingerprint", "environments"))
            and type(value["schemaVersion"]) is int and value["schemaVersion"] == 1
            and value["ownerRepo"] == repository and isinstance(value["appSlug"], str)
            and SLUG.fullmatch(value["appSlug"])
            and isinstance(value["schemaFingerprint"], str) and DIGEST.fullmatch(value["schemaFingerprint"]),
            "Unsupported explicit Publish Cockpit contract")
    publisher = value["publisher"]
    require(exact_keys(publisher, ("kind", "workflow", "ciWorkflow", "platform", "confirmation"))
            and publisher["kind"] == "private-ghcr-v1" and publisher["workflow"] == WORKFLOW
            and publisher["ciWorkflow"] == CI and publisher["platform"] == "linux/amd64"
            and isinstance(publisher["confirmation"], str) and PHRASE.fullmatch(publisher["confirmation"]),
            "Unsupported project publisher contract")
    environments = value["environments"]
    require(isinstance(environments, list) and len(environments) <= 3,
            "Explicit bounded environment bindings required")
    seen = set()
    for row in environments:
        require(exact_keys(row, ("name", "role", "target", "adapter"))
                and row["name"] in {"local", "staging", "production"} and row["role"] == row["name"]
                and isinstance(row["target"], str) and SLUG.fullmatch(row["target"])
                and row["adapter"] in {"compose-local-v1", "compose-ssh-v1"}
                and row["name"] not in seen, "Invalid, duplicate or ambiguous environment binding")
        seen.add(row["name"])
    return value


def git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, timeout=20,
                            check=True, stdin=subprocess.DEVNULL,
                            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    require(len(result.stdout) <= 65536, "Git evidence exceeds bound")
    return result.stdout.decode("utf-8").strip()


def origin(root):
    raw = git(root, "config", "--get-all", "remote.origin.url")
    actual = git(root, "remote", "get-url", "origin")
    def parse(s):
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                             r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", s)
        require(match is not None, "Exact GitHub origin required")
        return repository_name(match.group(1))
    require(parse(raw) == parse(actual), "Git origin rewrite or ambiguity")
    return parse(raw)


def workspace(root: Path):
    require(root.is_absolute() and root.resolve() == root and
            Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root,
            "Select exact Project root")
    # Do not recognize Source even if a declaration is accidentally copied there.
    require(not os.path.lexists(root / "config/platform-development.json"),
            "Source does not use a consumer publisher")
    repository = origin(root)
    baseline = safe_record(root / "PROJECT_FORGE_BASELINE.json")
    require(baseline.get("schemaVersion") == 2 and baseline.get("package") == "@mriekki/project-forge",
            "Package-managed Project required")
    project = safe_record(root / "PROJECT_BOOTSTRAP.json")
    identity = project.get("project")
    require(project.get("schemaVersion") == 2 and project.get("state") == "generated"
            and isinstance(identity, dict) and identity.get("repository") == repository,
            "Unsupported generated Project identity")
    declaration = validate_contract(safe_record(root / CONTRACT), repository)
    require(declaration["appSlug"] == identity.get("slug"), "Project slug differs from publication contract")
    return declaration


def environment(contract, name):
    matches = [row for row in contract["environments"] if row["name"] == name]
    require(len(matches) == 1, "Environment is not explicitly opted in")
    return matches[0]


def release_contract(repository, commit, get):
    require(isinstance(commit, str) and COMMIT.fullmatch(commit), "Exact source commit required")
    data, blob = read_blob(repository, commit, CONTRACT, get)
    return validate_contract(read_record(data), repository), blob


def repo_identity(contract, get):
    repository = contract["ownerRepo"]
    repo = get(f"repos/{repository}")
    owner = repo.get("owner")
    require(repo.get("full_name") == repository and repo.get("private") is True
            and repo.get("visibility") == "private" and positive_id(repo.get("id"))
            and isinstance(owner, dict) and owner.get("login") == repository.split("/")[0]
            and isinstance(repo.get("default_branch"), str) and REF.fullmatch(repo["default_branch"]),
            "Private project and exact default branch required")
    return repo


def private_package_identity(repo, declaration, get):
    owner = repo["owner"]
    actor = get("user")
    require(owner.get("type") == "User" and positive_id(owner.get("id"))
            and actor.get("type") == "User" and actor.get("login") == owner["login"]
            and actor.get("id") == owner["id"], "Owner-authenticated GitHub CLI required")
    package = get(f"user/packages/container/{declaration['appSlug']}")
    try:
        package_id = check_private_package({"ownerRepo": repo["full_name"],
                                            "packageName": declaration["appSlug"]}, package)
    except DeploymentKitError:
        raise Refused("Private package visibility or identity not verified") from None
    linked = package.get("repository")
    require(isinstance(linked, dict) and linked.get("id") == repo["id"]
            and linked.get("full_name") == repo["full_name"]
            and package["owner"].get("id") == owner["id"], "Private package repository/owner binding differs")
    return actor["login"], package_id


def workflow_identity(repo, filename, get):
    record = get(f"repos/{repo['full_name']}/actions/workflows/{filename}")
    require(record.get("path") == ".github/workflows/" + filename and record.get("state") == "active"
            and positive_id(record.get("id")), "Expected workflow unavailable")
    return record["id"]


def matching_runs(repo, workflow_id, filename, head, event, get):
    query = urlencode({"head_sha": head, "event": event, "per_page": 100})
    listing = get(f"repos/{repo['full_name']}/actions/workflows/{workflow_id}/runs?{query}")
    rows = listing.get("workflow_runs")
    require(isinstance(rows, list) and type(listing.get("total_count")) is int
            and listing["total_count"] == len(rows) <= 100, "Incomplete workflow observation")
    projected = []
    seen = set()
    for row in rows:
        require(isinstance(row, dict) and positive_id(row.get("id")) and positive_id(row.get("run_attempt"))
                and row["id"] not in seen and row.get("workflow_id") == workflow_id
                and row.get("path") == ".github/workflows/" + filename and row.get("event") == event
                and row.get("head_sha") == head and row.get("head_branch") == repo["default_branch"]
                and isinstance(row.get("repository"), dict) and row["repository"].get("id") == repo["id"]
                and isinstance(row.get("head_repository"), dict) and row["head_repository"].get("id") == repo["id"],
                "Workflow observation subject mismatch")
        seen.add(row["id"])
        status = row.get("status")
        conclusion = row.get("conclusion")
        projected.append({"runId": row["id"], "attempt": row["run_attempt"],
                          "status": status if status in {"queued", "in_progress", "completed", "waiting",
                                                         "requested", "pending"} else "unknown",
                          "conclusion": conclusion if conclusion in {"success", "failure", "cancelled",
                              "timed_out", "skipped", "neutral", "action_required"} else None,
                          "url": f"https://github.com/{repo['full_name']}/actions/runs/{row['id']}"})
    return sorted(projected, key=lambda row: row["runId"], reverse=True)


def intent_path(root):
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    require(common.is_absolute() and common.resolve() == common and common.is_dir(),
            "Verified Git metadata unavailable")
    return common / "project-forge-publish-intent.json"


def pending_intent(root):
    path = intent_path(root)
    return safe_record(path, private=True) if os.path.lexists(path) else None


@contextlib.contextmanager
def intent_mutex(root):
    require(os.name == "posix", "Publication writes require native Linux/WSL coordination")
    import fcntl
    path = intent_path(root).with_name("project-forge-publish-intent.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink == 1
                and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
                and os.path.samestat(info, path.lstat()), "Unsafe publication coordination")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("Another publication intent transition is active") from None
        yield
    finally:
        os.close(fd)


def sync_parent(path):
    if os.name == "posix":
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def write_intent(root, report):
    with intent_mutex(root):
        path = intent_path(root)
        record = {k: report[k] for k in ("repository", "sourceCommit", "ciRunId", "workflowId", "previewDigest")}
        record["schemaVersion"] = 1
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as file:
                file.write(json.dumps(record, sort_keys=True).encode())
                file.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        sync_parent(path)
        return record


def remove_intent(root, expected_marker):
    """Remove only the exact marker the caller reviewed or created."""
    path = intent_path(root)
    require(pending_intent(root) == expected_marker, "Pending publication changed")
    path.unlink()
    sync_parent(path)


def clear_verified_intent(root, receipt, *, expected_marker):
    """Only an explicitly reviewed terminal receipt clears an intent."""
    with intent_mutex(root):
        marker = pending_intent(root)
        require(marker is not None and marker == expected_marker
                and exact_keys(marker, INTENT_KEYS) and marker["schemaVersion"] == 1
                and marker["repository"] == receipt.get("projectRepository")
                and marker["sourceCommit"] == receipt.get("sourceCommit")
                and marker["ciRunId"] == receipt.get("projectCiRunId"),
                "Pending dispatch outcome does not match selected receipt")
        remove_intent(root, marker)


def failed_run_preview(root, run_id, *, get=github_get):
    """Read-only proof that the pending dispatch finished unsuccessfully."""
    contract = workspace(root)
    repo = repo_identity(contract, get)
    private_package_identity(repo, contract, get)
    marker = pending_intent(root)
    require(marker is not None and exact_keys(marker, INTENT_KEYS) and marker["schemaVersion"] == 1
            and marker["repository"] == repo["full_name"], "No matching pending publication")
    runs = matching_runs(repo, marker["workflowId"], WORKFLOW, marker["sourceCommit"], "workflow_dispatch", get)
    selected = [row for row in runs if row["runId"] == run_id]
    require(len(selected) == 1 and selected[0]["conclusion"] in {"failure", "cancelled", "timed_out"}
            and all(row["status"] == "completed" and row["conclusion"] != "success" for row in runs),
            "Publication is not proven failed. A running or successful run keeps it pending.")
    return {"schemaVersion": 1, "kind": "failed-run", "status": "OBSERVED", "repository": repo["full_name"],
            "sourceCommit": marker["sourceCommit"], "runId": run_id, "conclusion": selected[0]["conclusion"],
            "url": selected[0]["url"], "confirmation": f"CLEAR FAILED PUBLICATION {run_id}",
            "previewDigest": sha({"marker": marker, "runs": runs}), "writes": False}, marker


def clear_failed_intent(root, run_id, expected, confirmation, *, get=github_get):
    view, marker = failed_run_preview(root, run_id, get=get)
    require(expected == view["previewDigest"] and confirmation == view["confirmation"],
            "Failed publication evidence changed or confirmation missing")
    with intent_mutex(root):
        remove_intent(root, marker)
    return {**view, "writes": True}


def publication_preview(root, *, get=github_get, contract=None):
    declaration = contract if contract is not None else workspace(root)
    repo = repo_identity(declaration, get)
    repository, branch = repo["full_name"], repo["default_branch"]
    head = get(f"repos/{repository}/branches/{branch}").get("commit", {}).get("sha")
    require(isinstance(head, str) and COMMIT.fullmatch(head), "Live default branch unavailable")
    released, blob = release_contract(repository, head, get)
    require(released == declaration, "Opt-in differs from the live default-branch contract")
    workflow_id = workflow_identity(repo, WORKFLOW, get)
    ci_id = workflow_identity(repo, CI, get)
    ci_rows = matching_runs(repo, ci_id, CI, head, "push", get)
    good = [row for row in ci_rows if row["status"] == "completed" and row["conclusion"] == "success"]
    require(ci_rows and good and ci_rows[0] == good[0], "Latest exact default-branch CI is not successful")
    ci = get(f"repos/{repository}/actions/runs/{good[0]['runId']}")
    require(run_identity(ci, repository, good[0]["runId"], path=".github/workflows/" + CI,
                         event="push", commit=head, branch=branch) == repo["id"]
            and ci.get("run_attempt") == good[0]["attempt"], "CI attempt changed")
    actor, package_id = private_package_identity(repo, declaration, get)
    rows = matching_runs(repo, workflow_id, WORKFLOW, head, "workflow_dispatch", get)
    marker = pending_intent(root)
    # The first supported path uses already-provisioned private packages only.
    result = {"schemaVersion": 1, "status": "PREVIEW", "kind": "publish", "repository": repository,
              "repositoryId": repo["id"], "sourceCommit": head, "defaultBranch": branch,
              "ciRunId": good[0]["runId"], "ciAttempt": good[0]["attempt"], "workflowId": workflow_id,
              "packageId": package_id, "destination": f"ghcr.io/{actor.lower()}/{declaration['appSlug']}",
              "platform": declaration["publisher"]["platform"], "actor": actor,
              "confirmation": declaration["publisher"]["confirmation"], "contractBlob": blob,
              "workflows": rows, "pendingIntent": marker is not None,
              "canApply": marker is None and not rows, "writes": False}
    result["previewDigest"] = sha(result)
    return result


def native_dispatch(report, *, input_runner=subprocess.run):
    # Existing authenticated gh context; no credentials in command/output.
    payload = json.dumps({"ref": report["defaultBranch"], "inputs": {
        "source_sha": report["sourceCommit"], "ci_run_id": str(report["ciRunId"]),
        "confirmation": report["confirmation"]}})
    response = input_runner(["gh", "api", "--hostname", "github.com", "--method", "POST",
                            f"repos/{report['repository']}/actions/workflows/{WORKFLOW}/dispatches",
                            "--input", "-"], input=payload.encode(), capture_output=True, timeout=45, check=False)
    require(response.returncode == 0, "Dispatch outcome uncertain; inspect exact GitHub runs before retry")


def publish_apply(root, expected, confirmation, *, get=github_get, dispatch=native_dispatch,
                  progress=lambda *_: None):
    progress("verify-preview", "started")
    report = publication_preview(root, get=get)
    require(report["canApply"] and expected == report["previewDigest"]
            and confirmation == report["confirmation"], "Publication preview changed or confirmation missing")
    progress("verify-preview", "completed")
    # Reserve only after explicit confirmation. Any unknown response stays
    # blocked. No automatic clearing or second dispatch.
    marker = write_intent(root, report)
    try:
        refreshed = publication_preview(root, get=get)
        # The only authorized difference from the reviewed preview is this
        # process's own reserved intent. The live workflow must still be absent.
        refreshed["pendingIntent"] = False
        refreshed["canApply"] = not refreshed["workflows"]
        refreshed.pop("previewDigest")
        require(sha(refreshed) == expected, "Publication subject changed before dispatch")
    except (ValueError, OSError, subprocess.SubprocessError, TypeError, KeyError):
        # Nothing was sent, so this call's own reservation is not an unknown outcome.
        with intent_mutex(root):
            remove_intent(root, marker)
        return {"schemaVersion": 1, "status": "FAILED", "kind": "publish", "failedStep": "verify-preview",
                "canApply": False, "pendingIntent": False,
                "nextAction": "No dispatch attempted. Refresh and preview again."}
    progress("dispatch", "started")
    try:
        dispatch(report)
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"schemaVersion": 1, "status": "FAILED", "kind": "publish", "failedStep": "dispatch",
                "canApply": False, "pendingIntent": True,
                "nextAction": "Dispatch outcome uncertain; inspect exact GitHub runs before retry"}
    progress("dispatch", "completed")
    return {**report, "status": "DISPATCHED", "writes": True, "canApply": False,
            "pendingIntent": True, "nextAction": "Refresh exact GitHub workflow; verify its receipt"}


def select_receipt(root, run_id, *, get=github_get, reader=publication_status, download=None):
    contract = workspace(root)
    repo = repo_identity(contract, get)
    kw = {"get": get}
    if download is not None:
        kw["download"] = download
    _, package_id = private_package_identity(repo, contract, get)
    receipt = reader(contract["ownerRepo"], run_id, **kw)
    require(receipt.get("projectRepository") == contract["ownerRepo"]
            and receipt.get("projectRepositoryId") == repo["id"]
            and receipt.get("appSlug") == contract["appSlug"]
            and type(run_id) is int and run_id > 0
            and receipt.get("publicationRunId") == run_id
            and type(receipt.get("projectCiRunId")) is int and receipt["projectCiRunId"] > 0
            and receipt.get("publisherRecord") == "matched"
            and receipt.get("platform") == contract["publisher"]["platform"],
            "Selected receipt differs from the opted-in project")
    _, refreshed_package = private_package_identity(repo_identity(contract, get), contract, get)
    require(refreshed_package == package_id, "Private package identity changed during receipt verification")
    return {**receipt, "currentPackageId": package_id}
