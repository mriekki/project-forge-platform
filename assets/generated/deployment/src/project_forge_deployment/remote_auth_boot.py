"""Root-owned opt-in authorization for host-local Remote Auth boot recovery."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid
from typing import Any

from .errors import DeploymentKitError
from .remote_auth_driver import (
    PRODUCTION_AUTHORIZATION,
    RemoteAuthCandidate,
    RemoteAuthPreparation,
    _read_private_json,
    render_remote_state_program,
)
from .remote_auth_state import (
    PROTECTED_ROOT,
    RemoteAuthOwnerState,
    validate_production_recovery_review,
)

BOOT_ROOT = PROTECTED_ROOT / "remote-auth" / "boot"
_AUTH_FIELDS = {
    "schemaVersion", "candidate", "preparation", "production",
    "productionRecoveryReview", "authorizedBootId", "lastAttemptBootId",
    "implementationSha256",
}
def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DeploymentKitError(message)


def _canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _boot_id() -> str:
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError as exc:
        raise DeploymentKitError("Trusted Linux boot identity is unavailable.") from exc
    _require(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) is not None,
             "Trusted Linux boot identity is malformed.")
    return value


def _implementation_sha256() -> str:
    package = Path(__file__).parent
    _require(os.path.realpath(package) == os.path.abspath(package),
             "Trusted Remote Auth implementation path is linked.")
    digest = hashlib.sha256()
    sources = sorted(package.rglob("*.py"))
    _require(bool(sources), "Trusted Remote Auth implementation is empty.")
    for path in sources:
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and os.path.realpath(path) == os.path.abspath(path),
                 "Trusted Remote Auth implementation contains a linked or non-file module.")
        name = path.relative_to(package).as_posix()
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise DeploymentKitError("Trusted Remote Auth boot implementation is unavailable.") from exc
        digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _slot(candidate: RemoteAuthCandidate) -> str:
    return f"{candidate.app_slug}--{candidate.environment}"


def _authorization_path(candidate: RemoteAuthCandidate) -> Path:
    return BOOT_ROOT / (_slot(candidate) + ".json")


def _secure_directory(path: Path, *, create: bool) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise DeploymentKitError("Protected Remote Auth boot directory could not be created.") from exc
    try:
        info = path.lstat()
    except OSError as exc:
        raise DeploymentKitError("Protected Remote Auth boot directory is unavailable.") from exc
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
             and stat.S_IMODE(info.st_mode) == 0o700 and os.path.realpath(path) == os.path.abspath(path),
             "Protected Remote Auth boot directory is unsafe.")


def _read_authorization(path: Path, *, require_current_implementation: bool = True) -> dict[str, Any]:
    try:
        info = path.lstat()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            _require((info.st_dev, info.st_ino, info.st_nlink) ==
                     (opened.st_dev, opened.st_ino, opened.st_nlink)
                     and stat.S_ISREG(opened.st_mode) and opened.st_uid == 0 and opened.st_gid == 0
                     and opened.st_nlink == 1 and stat.S_IMODE(opened.st_mode) == 0o600
                     and 0 < opened.st_size <= 131072,
                     "Remote Auth boot authorization file is unsafe.")
            raw = stream.read(131073)
        value = json.loads(raw.decode("ascii"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeploymentKitError("Remote Auth boot authorization file is unavailable or malformed.") from exc
    _require(type(value) is dict and set(value) == _AUTH_FIELDS
             and type(value.get("schemaVersion")) is int and value["schemaVersion"] == 1
             and type(value.get("production")) is bool
             and type(value.get("productionRecoveryReview")) in (dict, type(None))
             and isinstance(value.get("authorizedBootId"), str)
             and isinstance(value.get("lastAttemptBootId"), str)
             and isinstance(value.get("implementationSha256"), str)
             and re.fullmatch(r"[0-9a-f]{64}", value["implementationSha256"]) is not None
             and raw == _canonical(value),
             "Remote Auth boot authorization has an unsupported shape.")
    if require_current_implementation:
        _require(value["implementationSha256"] == _implementation_sha256(),
                 "Remote Auth boot authorization is bound to another Deployment implementation.")
    return value


def _write_authorization(path: Path, value: dict[str, Any]) -> None:
    data = _canonical(value)
    if not 0 < len(data) <= 131072:
        raise DeploymentKitError("Remote Auth boot authorization exceeds its size limit.")
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temporary, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
        os.unlink(temporary)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except FileExistsError as exc:
        raise DeploymentKitError("A boot authorization already exists; revoke it explicitly before replacement.") from exc
    except OSError as exc:
        raise DeploymentKitError("Remote Auth boot authorization could not be durably written.") from exc
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _candidate_state(candidate: RemoteAuthCandidate) -> RemoteAuthOwnerState:
    return RemoteAuthOwnerState(
        owner_repo=candidate.owner_repo, app_slug=candidate.app_slug, environment=candidate.environment,
        target_host_id_sha256=candidate.target_host_id_sha256, daemon_id_sha256=candidate.daemon_id_sha256,
        spec_sha256=candidate.spec_sha256, store_id=candidate.store_id,
        policy_inventory_sha256=candidate.policy_inventory_sha256,
        data_root_plan_sha256=candidate.data_root_plan_sha256,
        control_root_plan_sha256=candidate.control_root_plan_sha256,
        public_origin=candidate.public_origin, image_config_id_sha256=candidate.image_config_id_sha256,
        runtime_uid=candidate.runtime_uid, runtime_gid=candidate.runtime_gid,
        production_binding=candidate.production_binding,
    )


def _load_plan(path: Path) -> tuple[dict[str, Any], RemoteAuthCandidate, RemoteAuthPreparation]:
    try:
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
                 "Remote Auth plan must be a private, owned regular file.")
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeploymentKitError("Remote Auth plan is unavailable or malformed.") from exc
    _require(type(value) is dict and set(value) == {"target", "candidate", "preparation"}
             and isinstance(value["target"], str), "Exact Remote Auth plan required.")
    candidate = RemoteAuthCandidate.from_payload(value["candidate"])
    preparation = RemoteAuthPreparation.from_payload(value["preparation"])
    preparation.validate_candidate(candidate)
    return value, candidate, preparation


def _verify_host(candidate: RemoteAuthCandidate) -> None:
    try:
        machine_id = Path("/etc/machine-id").read_bytes()
        completed = subprocess.run(
            ["docker", "--host", "unix:///var/run/docker.sock", "info", "--format", "{{.ID}}"],
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeploymentKitError("Remote Auth boot target identity could not be verified.") from exc
    _require(hashlib.sha256(machine_id).hexdigest() == candidate.target_host_id_sha256
             and completed.returncode == 0 and
             hashlib.sha256(completed.stdout.strip().encode("utf-8")).hexdigest() == candidate.daemon_id_sha256,
             "Remote Auth boot target or Docker daemon identity changed.")


def _run_host_program(program: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [sys.executable, "-"], input=program.encode("utf-8"),
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
            capture_output=True, timeout=180, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeploymentKitError("Remote Auth host-local runner failed; inspect protected custody.") from exc
    if result.returncode:
        raise DeploymentKitError("Remote Auth host-local operation failed; inspect protected custody.")
    try:
        value = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise DeploymentKitError("Remote Auth host-local response is malformed.") from exc
    _require(type(value) is dict, "Remote Auth host-local response must be an object.")
    return value


def _read_provider_credential() -> str | None:
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    root = Path(directory)
    try:
        root_info = root.lstat()
        credential = root / "cloudflare-api-token"
        info = credential.lstat()
        fd = os.open(credential, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            _require(stat.S_ISDIR(root_info.st_mode) and root_info.st_uid == 0 and root_info.st_gid == 0
                     and (stat.S_IMODE(root_info.st_mode) & 0o077) == 0
                     and os.path.realpath(root) == os.path.abspath(root)
                     and stat.S_ISREG(info.st_mode) and info.st_uid == 0
                     and info.st_gid == 0 and info.st_nlink == 1
                     and (stat.S_IMODE(info.st_mode) & 0o077) == 0
                     and opened.st_ino == info.st_ino and opened.st_dev == info.st_dev
                     and opened.st_nlink == 1 and opened.st_uid == 0 and opened.st_gid == 0
                     and (stat.S_IMODE(opened.st_mode) & 0o077) == 0
                     and opened.st_size <= 4096,
                     "Systemd Cloudflare credential has unsafe identity.")
            value = stream.read(4097).decode("utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise DeploymentKitError("Systemd Cloudflare credential is unavailable or malformed.") from exc
    return value or None


def _provider_snapshot(
    candidate: RemoteAuthCandidate,
    preparation: RemoteAuthPreparation,
    state: dict[str, Any],
    api_token: str,
) -> tuple[dict[str, str], dict[str, str]]:
    from . import cloudflare_ingress
    from .remote_auth_public import digest

    route = preparation.public_ingress
    record = state.get("publicIngress")
    _require(route is not None and isinstance(record, dict)
             and record.get("plan") == route.as_payload()
             and record.get("exposure") == "open"
             and isinstance(record.get("binding"), dict),
             "Exact previously-open public binding is required for boot restoration.")
    binding = record["binding"]
    provider = {key: binding[key] for key in ("accountId", "zoneId", "tunnelId")}
    config = cloudflare_ingress.cloudflare_api.get_tunnel_configuration(
        api_token, provider["accountId"], provider["tunnelId"])
    records = cloudflare_ingress.cloudflare_api.list_dns_records(
        api_token, provider["zoneId"], name=route.authority)
    # These pure checks refuse drift; no Cloudflare write method is called.
    cloudflare_ingress.protected_public_route_delta(config, route, "public-reactivate", binding)
    observed_dns = cloudflare_ingress.protected_public_dns(
        records, route, provider, binding=binding)
    _require(observed_dns is not None, "Exact committed DNS binding is unavailable.")
    config_sha = digest(config)
    dns_sha = digest(observed_dns)
    intent = {
        "planSha256": digest({
            "candidate": candidate.as_payload(),
            "preparation": preparation.as_payload(),
            "binding": binding,
            "configSha256": config_sha,
            "dnsSha256": dns_sha,
        }),
        "routeIdentitySha256": route.route_identity_sha256,
        "priorBindingSha256": digest(binding),
        "previousConfigSha256": config_sha,
        "desiredConfigSha256": config_sha,
        "previousDnsSha256": dns_sha,
        "desiredDnsSha256": dns_sha,
    }
    return provider, intent


def _run_host_public_session(
    program: str,
    *,
    api_token: str,
    preparation: RemoteAuthPreparation,
    provider: dict[str, str],
    intent: dict[str, str],
    binding: dict[str, Any],
) -> dict[str, Any]:
    from . import cloudflare_ingress, remote_auth_public, remote_auth_public_session

    try:
        child = subprocess.Popen(
            [sys.executable, "-c", remote_auth_public_session.BOOTSTRAP],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
        )
    except OSError as exc:
        raise DeploymentKitError("Could not start the trusted host-local provider holder.") from exc
    assert child.stdin is not None and child.stdout is not None
    channel = remote_auth_public_session.Channel(child.stdout.fileno(), child.stdin.fileno())

    def verify_transport() -> None:
        if child.poll() not in (None, 0):
            raise DeploymentKitError("Host-local provider holder exited before completion.")

    try:
        remote_auth_public_session.send_program(channel, program)
        client = remote_auth_public_session.Client(channel, verify_transport)
        expected_plan_sha = intent["planSha256"]
        check = client.exchange("check", step="providerVerified", effect="read")
        if check != {"checked": True, "planSha256": expected_plan_sha}:
            raise DeploymentKitError("Boot holder differs from the exact GET-only provider proof.")
        route = preparation.public_ingress
        assert route is not None
        config = cloudflare_ingress.cloudflare_api.get_tunnel_configuration(
            api_token, provider["accountId"], provider["tunnelId"])
        records = cloudflare_ingress.cloudflare_api.list_dns_records(
            api_token, provider["zoneId"], name=route.authority)
        dns = cloudflare_ingress.protected_public_dns(records, route, provider, binding=binding)
        cloudflare_ingress.protected_public_route_delta(config, route, "public-reactivate", binding)
        if (remote_auth_public.digest(config) != intent["previousConfigSha256"]
                or remote_auth_public.digest(dns) != intent["previousDnsSha256"]):
            raise DeploymentKitError("Cloudflare GET-only boot proof changed; public origin remains closed.")
        recorded = client.exchange(
            "record", step="providerVerified",
            sha256=remote_auth_public.digest({
                "config": intent["previousConfigSha256"],
                "dns": intent["previousDnsSha256"],
            }),
        )
        if recorded != {"recorded": True, "planSha256": expected_plan_sha}:
            raise DeploymentKitError("Boot holder did not durably record provider verification.")
        opened = client.exchange("open", binding=binding)
        if opened != {"opened": True, "planSha256": expected_plan_sha}:
            raise DeploymentKitError("Boot holder did not acknowledge the exact origin opening.")
        result = client.exchange("finish", binding=binding)
        child.stdin.close()
        if child.wait(timeout=15) != 0:
            raise DeploymentKitError("Host-local boot holder exit is uncertain; inspect protected custody.")
        return result
    except BaseException:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        raise
    finally:
        for stream in (child.stdin, child.stdout):
            try:
                stream.close()
            except OSError:
                pass


@contextmanager
def _host_app_lock(candidate: RemoteAuthCandidate):
    root = Path("/run/lock")
    try:
        info = root.stat(follow_symlinks=False)
    except OSError as exc:
        raise DeploymentKitError("Host transition lock directory is unavailable.") from exc
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
             and os.path.realpath(root) == os.path.abspath(root),
             "Host transition lock directory is unsafe.")
    name = f"project-forge-app-{candidate.app_slug}--{candidate.environment}.lock"
    root_fd = fd = -1
    locked = False
    try:
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            old_mask = os.umask(0o077)
            try:
                fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=root_fd)
            finally:
                os.umask(old_mask)
            opened = os.fstat(fd)
            named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            _require(stat.S_ISREG(opened.st_mode) and opened.st_uid == 0 and opened.st_gid == 0
                     and opened.st_nlink == 1 and (stat.S_IMODE(opened.st_mode) & 0o022) == 0
                     and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino),
                     "Host transition lock inode is unsafe.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DeploymentKitError("Another host lifecycle operation holds the transition lock.") from exc
            locked = True
            named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            _require((opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino),
                     "Host transition lock path changed during acquisition.")
        except OSError as exc:
            raise DeploymentKitError("Host transition lock could not be acquired.") from exc
        yield fd
    finally:
        path_matches = True
        if locked:
            try:
                opened = os.fstat(fd)
                named = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                path_matches = (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
            except OSError:
                path_matches = False
            fcntl.flock(fd, fcntl.LOCK_UN)
        if fd >= 0:
            os.close(fd)
        if root_fd >= 0:
            os.close(root_fd)
        _require(path_matches, "Host transition lock path changed while held.")


def _authorize(args: argparse.Namespace) -> None:
    if args.production == args.non_production:
        raise DeploymentKitError("Select exactly one of Production or non-Production.")
    _, candidate, preparation = _load_plan(args.plan)
    if args.production:
        if args.authorize != PRODUCTION_AUTHORIZATION or args.production_recovery_review is None:
            raise DeploymentKitError("Exact Production authorization and accepted recovery review are required.")
        review = _read_private_json(args.production_recovery_review)
        review_sha = validate_production_recovery_review(
            review, candidate.as_payload(), preparation.as_payload())
    else:
        if candidate.environment != "disposable" and args.authorize != "[APP DEPLOY WRITE]":
            raise DeploymentKitError("Exact non-Production application authorization is required.")
        if candidate.production_binding is not None or args.production_recovery_review is not None:
            raise DeploymentKitError("Production review data cannot be used for non-Production authorization.")
        review = None
        review_sha = None
    _verify_host(candidate)
    evidence: dict[str, Any] = {"preparation": preparation.as_payload()}
    if review is not None:
        evidence["productionRecoveryReview"] = review
    observed = _run_host_program(render_remote_state_program(
        "observe", candidate, evidence=evidence, production=args.production,
        non_production=args.non_production))
    _require(observed.get("phase") == "serving" and observed.get("admitted") is True
             and observed.get("appRunning") is True and observed.get("proxyRunning") is True,
             "Only an exactly admitted committed serving scope can receive boot authorization.")
    if preparation.public_ingress is not None:
        _require(observed.get("publicExposure") in ("open", "configured-closed", "unconfigured"),
                 "Public exposure must be positively observed before boot authorization.")
    store = _candidate_state(candidate)
    with _host_app_lock(candidate):
        with store.locked(shared=True):
            state = store.inspect()
            _require(state["phase"] == "serving" and state["pending"] is None
                     and not state["holdReasons"],
                     "Boot authorization requires committed serving state without HOLD.")
            if args.production:
                _require(state["lastResult"]["evidence"].get("productionRecoveryReviewSha256") == review_sha,
                         "Committed serving state differs from the accepted Production recovery review.")
        _secure_directory(BOOT_ROOT, create=True)
        path = _authorization_path(candidate)
        _require(args.production or args.non_production, "Explicit environment classification required.")
        current_boot = _boot_id()
        value = {
            "schemaVersion": 1,
            "candidate": candidate.as_payload(),
            "preparation": preparation.as_payload(),
            "production": args.production,
            "productionRecoveryReview": review,
            "authorizedBootId": current_boot,
            "lastAttemptBootId": current_boot,
            "implementationSha256": _implementation_sha256(),
        }
        _write_authorization(path, value)
    print(f"Boot authorization recorded for {candidate.app_slug}--{candidate.environment}; unit remains disabled.")


def _revoke(args: argparse.Namespace) -> None:
    path = args.authorization
    value = _read_authorization(path, require_current_implementation=False)
    candidate = RemoteAuthCandidate.from_payload(value["candidate"])
    expected = PRODUCTION_AUTHORIZATION if value["production"] else "[APP DEPLOY WRITE]"
    if args.authorize != expected:
        raise DeploymentKitError("Exact application authorization is required to revoke boot recovery.")
    _require(path == _authorization_path(candidate), "Only the exact per-scope boot authorization can be revoked.")
    _secure_directory(path.parent, create=False)
    with _host_app_lock(candidate):
        current = _read_authorization(path, require_current_implementation=False)
        _require(current == value, "Boot authorization changed before revocation.")
        try:
            path.unlink()
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            raise DeploymentKitError("Remote Auth boot authorization could not be revoked.") from exc
    print(f"Boot authorization revoked for {candidate.app_slug}--{candidate.environment}.")


def _reconcile(args: argparse.Namespace) -> None:
    path = args.authorization
    _secure_directory(path.parent, create=False)
    value = _read_authorization(path)
    candidate = RemoteAuthCandidate.from_payload(value["candidate"])
    preparation = RemoteAuthPreparation.from_payload(value["preparation"])
    preparation.validate_candidate(candidate)
    _require(path == _authorization_path(candidate), "Boot authorization does not match this scope.")
    _verify_host(candidate)
    current_boot = _boot_id()
    if value["authorizedBootId"] == current_boot or value["lastAttemptBootId"] == current_boot:
        print("Remote Auth boot reconciliation is not eligible on this boot.")
        return
    evidence = {
        "preparation": preparation.as_payload(),
        "bootAuthorization": value,
        "bootAuthorizationPath": str(path),
    }
    if value["productionRecoveryReview"] is not None:
        evidence["productionRecoveryReview"] = value["productionRecoveryReview"]
    store = _candidate_state(candidate)
    with store.locked(shared=True):
        state = store.inspect()
    provider = None
    intent = None
    binding = None
    credential_error = False
    try:
        api_token = _read_provider_credential()
    except DeploymentKitError:
        api_token = None
        credential_error = True
        print("GET-only systemd credential was unavailable or unsafe; public exposure will remain closed.")
    if (api_token and state["phase"] == "serving" and state["pending"] is None
            and not state["holdReasons"] and isinstance(state.get("publicIngress"), dict)
            and state["publicIngress"].get("exposure") == "open"):
        try:
            provider, intent = _provider_snapshot(candidate, preparation, state, api_token)
            binding = state["publicIngress"]["binding"]
            evidence.update(publicIntent=intent, provider=provider)
        except DeploymentKitError:
            print("GET-only provider proof was unavailable or drifted; public exposure will remain closed.")
    elif (not credential_error and isinstance(state.get("publicIngress"), dict)
          and state["publicIngress"].get("exposure") == "open"):
        print("No separately staged GET-only credential; public exposure will remain closed.")
    program = render_remote_state_program(
        "boot-reconcile", candidate, evidence=evidence, production=value["production"],
        non_production=(not value["production"] and candidate.environment != "disposable"))
    if intent is not None and provider is not None and binding is not None and api_token is not None:
        _run_host_public_session(
            program, api_token=api_token, preparation=preparation,
            provider=provider, intent=intent, binding=binding)
    else:
        _run_host_program(program)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="project-forge-remote-auth-boot")
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize")
    authorize.add_argument("--plan", type=Path, required=True)
    authorize.add_argument("--production", action="store_true")
    authorize.add_argument("--non-production", action="store_true")
    authorize.add_argument("--production-recovery-review", type=Path)
    authorize.add_argument("--authorize", default="")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("--authorization", type=Path, required=True)
    revoke.add_argument("--authorize", default="")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--authorization", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if os.name != "posix" or not sys.platform.startswith("linux") or os.geteuid() != 0:
            raise DeploymentKitError("Remote Auth boot operations must run locally as root on Linux.")
        if args.command == "authorize":
            _authorize(args)
        elif args.command == "revoke":
            _revoke(args)
        else:
            _reconcile(args)
        return 0
    except DeploymentKitError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
