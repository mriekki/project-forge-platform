"""Bounded scope exclusion for the existing protected owner journal.

The owner state is authoritative. The single scope link is exclusion only,
not another transaction journal or permission to perform a provider effect.
This module is also embedded in the existing host Cloudflare script.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

OWNER_ROOT = Path("/var/lib/project-forge-protected/remote-auth/owners")
MARKER = ".protected-public-pending.json"
TEMP = re.compile(r"\.protected-public-[0-9a-f]{32}\.tmp")
HEX = re.compile(r"[0-9a-f]{64}")
OP = re.compile(r"[0-9a-f]{32}")
SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
MAX_BYTES = 16384


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def digest(value):
    return hashlib.sha256(canonical(value).rstrip(b"\n")).hexdigest()


def unique(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Protected scope record has duplicate keys.")
        value[key] = item
    return value


def secure_dir(path, *, uid=0, gid=0, missing=False):
    path = Path(path)
    require(path.is_absolute() and os.path.realpath(path) == str(path),
            "Protected scope storage has a linked ancestor.")
    if missing and not os.path.lexists(path):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        named = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_gid == gid
                and stat.S_IMODE(info.st_mode) == 0o700 and
                (named.st_dev, named.st_ino) == (info.st_dev, info.st_ino),
                "Protected scope storage ownership or identity changed.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_record(directory, name, *, uid=0, gid=0):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_gid == gid
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and 0 < info.st_size <= MAX_BYTES,
                "Protected scope record has unsafe ownership or size.")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        require(len(raw) == info.st_size and
                (named.st_dev, named.st_ino) == (info.st_dev, info.st_ino),
                "Protected scope record changed while reading.")
        value = json.loads(raw.decode("ascii"), object_pairs_hook=unique)
        require(isinstance(value, dict) and canonical(value) == raw,
                "Protected scope record is malformed.")
        return value
    finally:
        os.close(fd)


def owner_records(scope, *, owner_root=OWNER_ROOT, uid=0, gid=0):
    """Read root-private atomic records under platform/scope custody.

    Private-only version 2 records do not own a public scope. Unknown or
    malformed records are never treated as permission to mutate a scope.
    """
    require(isinstance(scope, str) and SLUG.fullmatch(scope), "Invalid protected scope.")
    owner_root = Path(owner_root)
    for parent in (owner_root.parent.parent, owner_root.parent, owner_root):
        fd = secure_dir(parent, uid=uid, gid=gid, missing=True)
        if fd is None:
            return []
        os.close(fd)
    root_fd = secure_dir(owner_root, uid=uid, gid=gid)
    results = []
    try:
        for name in sorted(os.listdir(root_fd)):
            owner_fd = secure_dir(owner_root / name, uid=uid, gid=gid)
            try:
                state = read_record(owner_fd, "state.json", uid=uid, gid=gid)
                common = {"schemaVersion", "scope", "scopeSha256", "release", "storeId",
                          "phase", "sequence", "pending", "resourceIdentity", "lastResult"}
                require(state.get("schemaVersion") in (2, 3, 4) and set(state) ==
                        common | ({"publicIngress"} if state.get("schemaVersion") in (3, 4) else set()),
                        "Unknown protected owner record schema.")
                identity = state["scope"]
                require(isinstance(identity, dict) and
                        name == identity.get("appSlug", "") + "--" + identity.get("environment", "") and
                        state["scopeSha256"] == hashlib.sha256(canonical(identity)).hexdigest(),
                        "Protected owner slot identity differs.")
                if state["schemaVersion"] == 4:
                    require(identity.get("schemaVersion") == "2" and
                            identity.get("role") == "production" and
                            isinstance(identity.get("targetProfile"), str) and
                            re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", identity["targetProfile"]) and
                            isinstance(identity.get("topologySha256"), str) and
                            HEX.fullmatch(identity["topologySha256"]),
                            "Unknown Production owner binding.")
                else:
                    require(identity.get("schemaVersion") == "1" and
                            not any(key in identity for key in
                                    ("role", "targetProfile", "topologySha256")),
                            "Legacy owner cannot hold Production authority.")
                if state["schemaVersion"] == 2 or (
                        state["schemaVersion"] == 4 and state["publicIngress"] is None):
                    continue
                public = state["publicIngress"]
                plan = public.get("plan")
                require(isinstance(plan, dict) and isinstance(plan.get("scope"), str)
                        and SLUG.fullmatch(plan["scope"]) and
                        all(plan.get(key) == identity.get(key) for key in
                            ("ownerRepo", "appSlug", "environment", "publicOrigin")) and
                        public.get("routeIdentitySha256") == digest({
                            key: plan[key] for key in
                            ("ownerRepo", "appSlug", "environment", "scope", "publicOrigin")}),
                        "Protected public scope identity is malformed.")
                if plan["scope"] != scope:
                    continue
                names = set(os.listdir(owner_fd))
                interrupted = names - {"state.json", "lifecycle.lock"}
                pending = state["pending"]
                require(pending is None or (isinstance(pending, dict) and
                        isinstance(pending.get("operationId"), str) and OP.fullmatch(pending["operationId"])),
                        "Protected scope pending identity is malformed.")
                results.append({"ownerSlot": name, "record": public, "pending": pending,
                                "lastResult": state["lastResult"],
                                "interrupted": bool(interrupted)})
            finally:
                os.close(owner_fd)
    finally:
        os.close(root_fd)
    return results


def link_value(scope, owner_slot, pending, record):
    require(isinstance(pending, dict) and isinstance(pending.get("operationId"), str)
            and OP.fullmatch(pending["operationId"]), "Exact protected pending operation required.")
    fields = ("operationId", "sequence", "action", "fromPhase", "toPhase")
    immutable = {key: pending[key] for key in fields}
    if "publicIntent" in pending:
        immutable["publicIntent"] = pending["publicIntent"]
    if pending["action"] == "isolated-recovery-proof":
        require(isinstance(pending.get("recoveryIntent"), dict),
                "Exact isolated recovery source exclusion required.")
        immutable["recoveryIntent"] = pending["recoveryIntent"]
    plan = record["plan"]
    if pending["action"] == "connector-maintenance":
        maintenance = pending.get("connectorIntent")
        require(isinstance(maintenance, dict) and isinstance(maintenance.get("oldPlan"), dict),
                "Exact connector maintenance scope intent required.")
        immutable["connectorIntent"] = maintenance
        old_plan = maintenance["oldPlan"]
        if "evidence" in pending:
            result = pending.get("connectorResult")
            require(isinstance(result, dict) and plan == result.get("newPlan"),
                    "Completed connector scope identity does not match successor.")
        else:
            require(plan == old_plan, "Pending connector scope identity changed.")
        require(digest({**record, "plan": old_plan}) == maintenance.get("closedRecordSha256"),
                "Connector maintenance changed nonconnector owner state.")
        plan = old_plan
    intent = digest({"intent": immutable, "routeIdentitySha256": record["routeIdentitySha256"],
                     "plan": plan})
    return {"schemaVersion": 1, "scope": scope, "ownerSlot": owner_slot,
            "operationId": pending["operationId"], "intentSha256": intent,
            "routeIdentitySha256": record["routeIdentitySha256"]}


def scope_link(route_root, *, uid=0, gid=0):
    fd = secure_dir(route_root, uid=uid, gid=gid, missing=True)
    if fd is None:
        return None
    try:
        names = os.listdir(fd)
        require(not any(TEMP.fullmatch(name) for name in names),
                "Interrupted protected scope-link write; explicit reconciliation required.")
        return read_record(fd, MARKER, uid=uid, gid=gid) if MARKER in names else None
    finally:
        os.close(fd)


def hybrid_route_claims(route_root, *, uid=0, gid=0):
    """Read public-only exclusions without inventing legacy owner slots.

    The existing route index is the hostname exclusion. It is not a
    serving-state journal; a closed or partially prepared claim still owns
    its hostname. Never interpret an unknown schema as an absent claim.
    """
    fd = secure_dir(route_root, uid=uid, gid=gid, missing=True)
    if fd is None:
        return []
    try:
        claims = []
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".route"):
                continue
            entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                info = os.fstat(entry)
                named = os.stat(name, dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == uid
                        and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o600
                        and info.st_nlink == 1 and 0 < info.st_size <= 8192
                        and (info.st_dev, info.st_ino) == (named.st_dev, named.st_ino),
                        "Public route claim custody is unsafe.")
                with os.fdopen(os.dup(entry), "rb") as stream:
                    raw = stream.read(8193)
                require(len(raw) == info.st_size, "Public route claim changed while reading.")
                values = {}
                for line in raw.decode("ascii").splitlines():
                    key, sep, value = line.partition("=")
                    require(bool(sep) and key not in values and value,
                            "Malformed public route claim.")
                    values[key] = value
                schema = values.get("SCHEMA_VERSION")
                if schema == "1":
                    continue
                require(schema == "2" and set(values) == {
                    "SCHEMA_VERSION", "KIND", "OWNER_REPO", "APP_SLUG",
                    "ENVIRONMENT", "ROUTE_ID", "PUBLIC_HOSTNAME"
                } and values["KIND"] == "hybrid-auth",
                        "Unknown public-only route claim schema.")
                app, env, host = (values[key] for key in
                                  ("APP_SLUG", "ENVIRONMENT", "PUBLIC_HOSTNAME"))
                require(SLUG.fullmatch(app) and SLUG.fullmatch(env)
                        and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", values["OWNER_REPO"])
                        and values["ROUTE_ID"] == app + "--" + env
                        and name == values["ROUTE_ID"] + ".route"
                        and 0 < len(host) <= 253 and "." in host and not host.endswith(".local")
                        and all(SLUG.fullmatch(label) for label in host.split(".")),
                        "Invalid public-only route claim identity.")
                claims.append(values)
            finally:
                os.close(entry)
        require(len({x["PUBLIC_HOSTNAME"] for x in claims}) == len(claims),
                "Duplicate public-only hostname claims.")
        return claims
    finally:
        os.close(fd)


def guard_scope(scope, route_root, *, owner_root=OWNER_ROOT, uid=0, gid=0,
                connector_change=False, hostname=None):
    """Generic writer guard. Never accepts an operation token as bypass."""
    owners = owner_records(scope, owner_root=owner_root, uid=uid, gid=gid)
    claims = hybrid_route_claims(route_root, uid=uid, gid=gid)
    require(not connector_change or not claims,
            "Public-only Auth custody exists; connector replacement or migration is blocked.")
    require(hostname is None or all(item["PUBLIC_HOSTNAME"] != hostname for item in claims),
            "Public hostname is reserved by hybrid Auth custody.")
    # Preserve the existing generic route contract when no protected custody
    # or exclusion marker has ever been created. Orphan markers still hold.
    root = Path(route_root)
    if not owners:
        if not os.path.lexists(root):
            return
        require(root.is_dir() and not root.is_symlink(), "Unsafe Cloudflare route root.")
        names = os.listdir(root)
        if MARKER not in names and not any(TEMP.fullmatch(name) for name in names):
            return
    require(scope_link(root, uid=uid, gid=gid) is None,
            "Unresolved protected public scope exclusion; inspect before any write.")
    for owner in owners:
        require(owner["pending"] is None and not owner["interrupted"],
                "Unresolved protected public owner intent; scope writes are blocked.")
        require(not connector_change,
                "Protected public custody exists; connector replacement or migration is blocked.")
        if hostname is not None:
            origin = owner["record"]["plan"]["publicOrigin"]
            require(origin != "https://" + hostname,
                    "Public hostname is reserved by protected Auth custody.")


def create_link(scope, route_root, owner_slot, pending, record, *,
                owner_root=OWNER_ROOT, uid=0, gid=0):
    """Called with ordered locks and the exact owner intent already durable."""
    expected = link_value(scope, owner_slot, pending, record)
    require(scope_link(route_root, uid=uid, gid=gid) is None,
            "Existing protected scope link cannot be replaced.")
    owners = owner_records(scope, owner_root=owner_root, uid=uid, gid=gid)
    if pending["action"] == "connector-maintenance":
        require(len(owners) == 1, "Connector maintenance requires exactly one protected owner.")
    matches = [owner for owner in owners if owner["pending"] is not None or owner["interrupted"]]
    require(len(matches) == 1 and not matches[0]["interrupted"]
            and matches[0]["ownerSlot"] == owner_slot
            and link_value(scope, owner_slot, matches[0]["pending"], matches[0]["record"]) == expected,
            "Scope exclusion does not match the sole durable protected intent.")
    fd = secure_dir(route_root, uid=uid, gid=gid)
    temp = ".protected-public-" + uuid.uuid4().hex + ".tmp"
    try:
        raw = canonical(expected)
        temp_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=fd)
        with os.fdopen(temp_fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # No overwrite, even if an unexpected existing marker appears.
        os.link(temp, MARKER, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(temp, dir_fd=fd)
        os.fsync(fd)
        require(read_record(fd, MARKER, uid=uid, gid=gid) == expected,
                "Protected scope link changed during creation.")
        return expected
    finally:
        os.close(fd)


def verify_pending_owner(scope, expected, *, owner_root=OWNER_ROOT, uid=0, gid=0):
    owners = owner_records(scope, owner_root=owner_root, uid=uid, gid=gid)
    pending = [owner for owner in owners if owner["pending"] is not None or owner["interrupted"]]
    require(len(pending) == 1 and not pending[0]["interrupted"] and
            link_value(scope, pending[0]["ownerSlot"], pending[0]["pending"], pending[0]["record"]) == expected,
            "Protected scope intent identity changed.")
    if pending[0]["pending"]["action"] == "connector-maintenance":
        require(len(owners) == 1, "Connector maintenance requires exactly one protected owner.")
    return pending[0]["pending"]


def verify_link(scope, route_root, expected, *, owner_root=OWNER_ROOT, uid=0, gid=0):
    require(scope_link(route_root, uid=uid, gid=gid) == expected,
            "Protected scope exclusion identity changed.")
    verify_pending_owner(scope, expected, owner_root=owner_root, uid=uid, gid=gid)


def remove_pending_link(scope, route_root, expected, checkpoint, *,
                        owner_root=OWNER_ROOT, uid=0, gid=0):
    """Remove only the exact pending reactivation marker after durable abort intent."""
    pending = verify_pending_owner(scope, expected, owner_root=owner_root, uid=uid, gid=gid)
    require(pending["action"] == "public-reactivate"
            and isinstance(checkpoint, dict)
            and pending.get("publicAbort") == checkpoint
            and checkpoint.get("operationId") == pending["operationId"]
            and checkpoint.get("intentSha256") == digest(pending["publicIntent"])
            and checkpoint.get("scopeLinkSha256") == digest(expected),
            "Abort checkpoint differs from the exact scope exclusion.")
    current = scope_link(route_root, uid=uid, gid=gid)
    require(current in (None, expected), "Unexpected protected scope marker; retain HOLD.")
    fd = secure_dir(route_root, uid=uid, gid=gid)
    try:
        if current is not None:
            require(read_record(fd, MARKER, uid=uid, gid=gid) == expected,
                    "Protected scope marker changed before abort removal.")
            os.unlink(MARKER, dir_fd=fd)
        # Re-entry may observe an unlink that was interrupted before directory fsync.
        os.fsync(fd)
    finally:
        os.close(fd)
    require(scope_link(route_root, uid=uid, gid=gid) is None,
            "Protected scope marker remains after exact abort removal.")


def verify_completed_link(scope, route_root, expected, *, owner_root=OWNER_ROOT, uid=0, gid=0):
    """Read-only exact committed-link proof; never clears pending/HOLD."""
    require(scope_link(route_root, uid=uid, gid=gid) == expected,
            "Protected scope link is not the exact completed intent.")
    owners = owner_records(scope, owner_root=owner_root, uid=uid, gid=gid)
    require(all(owner["pending"] is None and not owner["interrupted"] for owner in owners),
            "Cannot clear scope exclusion while an owner intent is unresolved.")
    completed = [owner for owner in owners if owner["ownerSlot"] == expected["ownerSlot"]
                 and owner["lastResult"] is not None]
    require(len(completed) == 1 and link_value(scope, completed[0]["ownerSlot"],
            completed[0]["lastResult"], completed[0]["record"]) == expected,
            "Protected scope link does not match exact committed owner evidence.")
    if completed[0]["lastResult"]["action"] == "connector-maintenance":
        require(len(owners) == 1, "Connector maintenance requires exactly one protected owner.")
    return completed[0]


def cleanup_acknowledgement(proof):
    return "[PROTECTED SCOPE MARKER CLEANUP] context=" + digest(proof)


def finish_link(scope, route_root, expected, *, owner_root=OWNER_ROOT, uid=0, gid=0):
    """Only after exact owner commit; never clears pending/HOLD."""
    verify_completed_link(scope, route_root, expected, owner_root=owner_root, uid=uid, gid=gid)
    fd = secure_dir(route_root, uid=uid, gid=gid)
    try:
        require(read_record(fd, MARKER, uid=uid, gid=gid) == expected,
                "Protected scope link changed before removal.")
        os.unlink(MARKER, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)
