"""Native deterministic Publish Cockpit command group; never starts an AI."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

from . import compose_update as host
from . import publish_cockpit as publish
from .evidence_records import github_get
from .profiles import config_root, load_profile
from .ssh import verify_access, ssh_args
from .errors import DeploymentKitError

ACTIONS = ("status", "publish-preview", "publish-apply", "receipt", "reconcile", "failed-run", "clear-failed",
           "environment-status", "deploy-preview", "deploy-apply")
WRITES = {"publish-apply", "deploy-apply", "reconcile", "clear-failed"}
MAX_OUTPUT = 4 * 1024 * 1024
STAGES = {"observe", "verify-preview", "dispatch", "pull-image", "replace-app", "verify-runtime"}


def require(condition, message):
    publish.require(condition, message)


def binding(root, declaration, environment):
    row = publish.environment(declaration, environment)
    repo = declaration["ownerRepo"]
    owner, name = repo.split("/")
    path = config_root() / "publish-cockpit" / owner / name / (environment + ".json")
    value = publish.safe_record(path, private=True)
    scope = {"ownerRepo": repo, "appSlug": declaration["appSlug"], "environment": row["name"],
             "target": row["target"], "adapter": row["adapter"]}
    host.validate_binding(value, scope)
    return scope, value


def target_transport(scope):
    if scope["adapter"] == "compose-local-v1":
        return [sys.executable, "-I", "-B", str(Path(host.__file__).resolve())], {"transport": "local"}
    require(scope["adapter"] == "compose-ssh-v1", "Unsupported native target")
    profile = load_profile(scope["target"])
    trust = Path(profile["knownHostsFile"])
    require(trust.is_file() and trust.resolve() == trust and trust.stat().st_size <= 65536,
            "Strict SSH host trust unavailable")
    trust_hash = hashlib.sha256(trust.read_bytes()).hexdigest()
    result = verify_access(profile)
    require(result.get("targetName") == scope["target"] and result.get("status") == "verified"
            and trust_hash == hashlib.sha256(trust.read_bytes()).hexdigest(),
            "Strict SSH target changed during verification")
    # The remote program is the installed fixed managed adapter, not a project
    # shell snippet. All target/config values travel as JSON on stdin.
    source = Path(host.__file__).read_text(encoding="utf-8")
    require(len(source.encode()) <= 65536, "Managed adapter exceeds safe native size")
    command = "python3 -I -B -c " + shlex.quote(source)
    identity = {"transport": "strict-ssh", "target": scope["target"],
                "profileDigest": publish.sha(profile), "hostTrustDigest": trust_hash,
                "addressDigest": publish.sha(result["address"])}
    return ssh_args(profile, result["address"], command=command), identity


def host_call(scope, target_binding, action, release=None, expected=None,
              *, transport=target_transport, progress=lambda *_: None, required_identity=None):
    argv, identity = transport(scope)
    require(required_identity is None or identity == required_identity, "Native target transport changed")
    request = {"action": action, "scope": scope, "binding": target_binding, "release": release, "expected": expected}
    payload = json.dumps(request, sort_keys=True).encode()
    require(len(payload) <= 65536, "Host request exceeds bound")
    with tempfile.TemporaryFile() as err:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                 cwd=None, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        terminal = None
        invalid = False
        total = 0
        try:
            child.stdin.write(payload)
            child.stdin.close()
            # Continue draining an already-running operation if presentation
            # fails. A lost/invalid response never means it is safe to retry.
            while True:
                line = child.stdout.readline(65537)
                if not line:
                    break
                total += len(line)
                if len(line) > 65536 or total > MAX_OUTPUT or invalid:
                    invalid = True
                    continue
                try:
                    event = host.decode(line)
                    require(terminal is None and event.get("schemaVersion") == 1, "Host stream framing mismatch")
                    if event.get("event") == "stage":
                        require(event.get("stage") in STAGES and event.get("state") in {"started", "completed"},
                                "Host progress event invalid")
                        progress(event["stage"], event["state"])
                    elif event.get("event") == "result" and isinstance(event.get("report"), dict):
                        terminal = event["report"]
                    else:
                        raise publish.Refused("Unknown host event")
                except (ValueError, TypeError, KeyError):
                    invalid = True
            code = child.wait()
        finally:
            child.stdout.close()
            if not child.stdin.closed:
                child.stdin.close()
        require(not invalid and terminal is not None and code in {0, 2}
                and (code == 2) == (terminal.get("status") == "FAILED"),
                "Native result uncertain; reconcile target before another write")
    return terminal, identity


def verify_release(root, run, declaration, *, get=github_get):
    receipt = publish.select_receipt(root, run, get=get)
    candidate, blob = publish.release_contract(declaration["ownerRepo"], receipt["sourceCommit"], get)
    require(candidate["appSlug"] == declaration["appSlug"] and candidate["publisher"] == declaration["publisher"],
            "Historical receipt does not match supported publisher contract")
    release = {"image": receipt["registryImage"], "imageId": receipt["recordedLocalImageId"],
               "schemaFingerprint": candidate["schemaFingerprint"], "receiptDigest": publish.sha(receipt)}
    return receipt, release, blob


ROLLBACK_RUNS_SEARCHED = 10
MANUAL_ROLLBACK = "Rollback is manual only: no verified receipt for the running image"


def rollback_receipt_run(root, declaration, image, *, get=github_get):
    """Newest publisher run whose verified receipt can restore the running image, if any."""
    repo = publish.repo_identity(declaration, get)
    workflow_id = publish.workflow_identity(repo, publish.WORKFLOW, get)
    query = urlencode({"event": "workflow_dispatch", "status": "success", "per_page": ROLLBACK_RUNS_SEARCHED})
    rows = get(f"repos/{repo['full_name']}/actions/workflows/{workflow_id}/runs?{query}").get("workflow_runs")
    for row in (rows if isinstance(rows, list) else [])[:ROLLBACK_RUNS_SEARCHED]:
        try:
            if verify_release(root, row["id"], declaration, get=get)[1]["image"] == image:
                return row["id"]
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError, DeploymentKitError):
            continue
    return None


def deploy_preview(root, env, run, *, get=github_get, call=host_call, find_rollback=True):
    declaration = publish.workspace(root)
    scope, target = binding(root, declaration, env)
    receipt, release, blob = verify_release(root, run, declaration, get=get)
    result, identity = call(scope, target, "preview", release)
    if result.get("status") == "FAILED":
        return result, None
    require(result.get("status") in {"PREVIEW", "NOOP"} and result.get("kind") == "deploy"
            and result.get("writes") is False and result.get("proposedImage") == release["image"]
            and result.get("receiptDigest") == release["receiptDigest"]
            and isinstance(result.get("scope"), dict) and all(result["scope"].get(k) == v for k, v in scope.items())
            and host.match(host.SHA, result.get("previewDigest")), "Native target preview mismatch")
    label = "DEPLOY PRODUCTION " if env == "production" else "DEPLOY " + env.upper() + " "
    preview = {**result, "repository": declaration["ownerRepo"], "publicationRunId": run,
               "publicationAttempt": receipt["publicationAttempt"],
               "sourceCommit": receipt["sourceCommit"], "projectCiRunId": receipt["projectCiRunId"],
               "environment": env, "target": scope["target"],
               "confirmation": label + release["image"], "hostPreviewDigest": result["previewDigest"],
               "releaseContractBlob": blob, "transportDigest": publish.sha(identity)}
    preview["previewDigest"] = publish.sha(preview)
    # Advisory only: a missing receipt means rollback is manual, never a refusal.
    current = result["scope"].get("currentImage")
    if find_rollback and preview.get("canApply") is True and result.get("recovery") is False:
        preview["rollbackRun"] = rollback_receipt_run(root, declaration, current, get=get)
        if preview["rollbackRun"] is None:
            preview["rollbackNotice"] = MANUAL_ROLLBACK
    return preview, (scope, target, release, identity)


def deploy_apply(root, env, run, expected, confirmation, *, get=github_get, call=host_call,
                 progress=lambda *_: None):
    progress("verify-preview", "started")
    # A terminal passes a prompt so the reviewed facts are shown before the typed phrase.
    prompt = callable(confirmation)
    preview, context = deploy_preview(root, env, run, get=get, call=call, find_rollback=prompt)
    require(context is not None and preview.get("canApply") is True and preview["previewDigest"] == expected,
            "Deployment preview changed; refresh before confirming")
    require(preview["confirmation"] == (confirmation(preview) if prompt else confirmation),
            "Exact environment confirmation missing")
    progress("verify-preview", "completed")
    scope, target, release, identity = context
    result, _ = call(scope, target, "apply", release, preview["hostPreviewDigest"],
                     progress=progress, required_identity=identity)
    if result.get("status") == "FAILED":
        return result
    require(result.get("status") == "READY" and result.get("proposedImage") == preview["proposedImage"]
            and result.get("receiptDigest") == release["receiptDigest"]
            and result.get("previewDigest") == preview["hostPreviewDigest"]
            and isinstance(result.get("observed"), dict)
            and result["observed"].get("currentImage") == release["image"]
            and result["observed"].get("currentImageId") in host.image_identities(release),
            "Deployment outcome cannot be independently reconciled; inspect native target")
    return {**result, "publicationRunId": run, "environment": env, "repository": preview["repository"]}


def confirmation(args, notice=None):
    if args.action not in WRITES:
        return None
    if args.confirmation_stdin:
        # Internal native VS Code input box. No argv/log/environment phrase.
        text = sys.stdin.readline(512)
        require(text.endswith("\n") and len(text) < 512, "Exact human confirmation required")
        return text[:-1].rstrip("\r")
    require(sys.stdin.isatty(), "Explicit owner confirmation in native VS Code or interactive terminal required")
    return getpass.getpass((notice + "\n" if notice else "")
                           + "Type the exact confirmation shown in the reviewed preview: ")


def execute(args, *, progress=lambda *_: None):
    root = args.root.expanduser().resolve()
    declaration = publish.workspace(root)
    action = args.action
    if action == "status":
        marker = publish.pending_intent(root)
        pending = None
        if (isinstance(marker, dict) and marker.get("repository") == declaration["ownerRepo"]
                and isinstance(marker.get("sourceCommit"), str) and publish.COMMIT.fullmatch(marker["sourceCommit"])
                and publish.positive_id(marker.get("ciRunId"))):
            pending = {key: marker[key] for key in ("repository", "sourceCommit", "ciRunId")}
        return {"schemaVersion": 1, "kind": "status", "status": "OBSERVED", "repository": declaration["ownerRepo"],
                "environments": declaration["environments"], "pendingIntent": marker is not None,
                "pending": pending, "writes": False}
    if action == "publish-preview":
        return publish.publication_preview(root)
    if action == "publish-apply":
        return publish.publish_apply(root, args.expected_preview, confirmation(args), progress=progress)
    if action == "receipt":
        receipt = publish.select_receipt(root, args.run_id)
        result = {"schemaVersion": 1, "kind": "receipt", "status": "OBSERVED", "receipt": receipt, "writes": False,
                  "canReconcile": False}
        marker = publish.pending_intent(root)
        if marker and marker.get("repository") == receipt["projectRepository"] and marker.get("sourceCommit") == receipt["sourceCommit"] and marker.get("ciRunId") == receipt["projectCiRunId"]:
            result["canReconcile"] = True
            result["confirmation"] = "RECONCILE PUBLICATION " + str(args.run_id)
            result["previewDigest"] = publish.sha({"marker": marker, "receipt": receipt})
        return result
    if action == "reconcile":
        receipt = publish.select_receipt(root, args.run_id)
        marker = publish.pending_intent(root)
        require(marker is not None and args.expected_preview == publish.sha({"marker": marker, "receipt": receipt})
                and confirmation(args) == "RECONCILE PUBLICATION " + str(args.run_id), "Exact pending intent reconciliation required")
        publish.clear_verified_intent(root, receipt, expected_marker=marker)
        return {"schemaVersion": 1, "kind": "receipt", "status": "OBSERVED", "receipt": receipt, "writes": True}
    if action == "failed-run":
        return publish.failed_run_preview(root, args.run_id)[0]
    if action == "clear-failed":
        return publish.clear_failed_intent(root, args.run_id, args.expected_preview, confirmation(args))
    if action == "environment-status":
        scope, target = binding(root, declaration, args.environment)
        return host_call(scope, target, "observe")[0]
    if action == "deploy-preview":
        return deploy_preview(root, args.environment, args.run_id)[0]
    if action == "deploy-apply":
        # VS Code has already shown its dialog and sends the phrase on STDIN.
        phrase = confirmation(args) if args.confirmation_stdin else (
            lambda preview: confirmation(args, preview.get("rollbackNotice")))
        return deploy_apply(root, args.environment, args.run_id, args.expected_preview, phrase, progress=progress)
    raise publish.Refused("Unknown publication operation")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--environment", choices=("local", "staging", "production"))
    parser.add_argument("--expected-preview")
    parser.add_argument("--confirmation-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    def stage(name, state):
        if args.stream:
            try:
                print(json.dumps({"schemaVersion": 1, "event": "stage", "stage": name, "state": state}), flush=True)
            except BrokenPipeError:
                pass
    try:
        needs_run = args.action in {"receipt", "reconcile", "failed-run", "clear-failed",
                                    "deploy-preview", "deploy-apply"}
        require((needs_run and type(args.run_id) is int and 0 < args.run_id < 2**63)
                or (not needs_run and args.run_id is None), "Exact publication run ID required")
        require((args.action in {"environment-status", "deploy-preview", "deploy-apply"}) ==
                (args.environment is not None), "Exact environment required")
        require((args.action in WRITES) == bool(args.expected_preview and publish.DIGEST.fullmatch(args.expected_preview)),
                "Exact preview digest required for a write")
        require(not args.confirmation_stdin or args.action in WRITES, "No confirmation for read-only actions")
        result = execute(args, progress=stage)
    except (publish.Refused, host.HostRefused) as exc:
        result = {"schemaVersion": 1, "status": "FAILED", "failedStep": "observe",
                  "canApply": False, "nextAction": str(exc)}
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, DeploymentKitError):
        result = {"schemaVersion": 1, "status": "FAILED", "failedStep": "observe", "canApply": False,
                  "nextAction": "Evidence or native result unavailable; reconcile before retrying"}
    if args.stream:
        print(json.dumps({"schemaVersion": 1, "event": "result", "report": result}, sort_keys=True), flush=True)
    else:
        print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
    return 2 if result["status"] == "FAILED" else 0
