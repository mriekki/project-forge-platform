"""Finite same-holder channel for one protected public route operation.

Used over the existing verified SSH transport. No remote provider credentials,
reconnect continuation, generic RPC, or independent locked-effect commands.
The remote caller owns the actual platform/scope/app/owner locks throughout.
"""
from __future__ import annotations

import json
import os
import re
import select
import time

from .errors import DeploymentKitError

MAX_PROGRAM = 1024 * 1024
MAX_FRAME = 8192
MAX_ROUND_TRIPS = 96
SESSION_SECONDS = 300
IDLE_SECONDS = 45
_ID = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")

# Receive the exact reviewed runner without a shell argument length dependency
# or consuming the later request stream. One SSH invocation, one Python process.
BOOTSTRAP = (
    "import os\n"
    "def take(n):\n"
    " b=bytearray()\n"
    " while len(b)<n:\n"
    "  x=os.read(0,n-len(b))\n"
    "  if not x: raise RuntimeError('Incomplete protected runner')\n"
    "  b.extend(x)\n"
    " return bytes(b)\n"
    "h=take(9)\n"
    "if h[-1:]!=b'\\n' or any(c not in b'0123456789abcdef' for c in h[:8]): "
    "raise RuntimeError('Invalid protected runner frame')\n"
    "n=int(h[:8],16)\n"
    "if not 0<n<=1048576: raise RuntimeError('Invalid protected runner size')\n"
    "exec(compile(take(n),'<protected-public-runner>','exec'),globals())\n"
)

# A check is a fresh same-holder observation, never a distributed lease.
# Step completion is bound separately to the durable owner intent.
COMMANDS = {
    "check": {"step", "effect"},
    "record": {"step", "sha256"},
    "bind": {"binding", "record"},
    "open": {"binding"},
    "connector-replace": {"binding"},
    "finish": {"binding"},
    "abort-apply": {"proof", "acknowledgement"},
    "rollback-begin": {"delta"},
    "rollback-check": {"step", "effect"},
    "rollback-record": {"step", "sha256"},
}


def require(condition, message):
    if not condition:
        raise DeploymentKitError(message)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate protected session field.")
        result[key] = value
    return result


def encode(value):
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
    except (ValueError, TypeError, UnicodeError) as exc:
        raise DeploymentKitError("Malformed protected session frame.") from exc
    require(0 < len(data) <= MAX_FRAME, "Protected session frame exceeds its bound.")
    return data


def decode(raw):
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)
        require(isinstance(value, dict) and encode(value) == raw,
                "Protected session frame is not canonical.")
        return value
    except (ValueError, UnicodeError) as exc:
        raise DeploymentKitError("Malformed protected session frame.") from exc


def validate_command(command, args):
    require(command in COMMANDS and isinstance(args, dict)
            and set(args) == COMMANDS[command], "Unsupported protected session command.")
    if command == "check":
        require(args["step"] in ("ruleAttempt", "ruleVerified", "dnsAttempt", "dnsVerified",
                                 "providerVerified", "reloadIntent", "reloadVerified", "finish")
                and args["effect"] in ("read", "rule-write", "dns-write"),
                "Unsupported protected provider check.")
    elif command == "record":
        require(args["step"] in ("ruleAttempt", "ruleVerified", "dnsAttempt", "dnsVerified",
                                 "providerVerified") and isinstance(args["sha256"], str)
                and _SHA.fullmatch(args["sha256"]),
                "Malformed protected provider step.")
    elif command == "rollback-begin":
        require(isinstance(args["delta"], dict), "Exact rollback delta required.")
    elif command == "abort-apply":
        require(isinstance(args["proof"], dict)
                and isinstance(args["acknowledgement"], str)
                and _SHA.fullmatch(args["acknowledgement"].rsplit("context=", 1)[-1])
                and args["acknowledgement"].startswith("[PROTECTED PUBLIC ABORT PREVIEW] context="),
                "Exact public abort proof and preview acknowledgement required.")
    elif command in ("rollback-check", "rollback-record"):
        require(args["step"] in ("dnsRollbackAttempt", "dnsRollbackVerified",
                                 "ruleRollbackAttempt", "ruleRollbackVerified", "finish"),
                "Unsupported rollback step.")
        if command == "rollback-check":
            require(args["effect"] in ("read", "rule-write", "dns-write"), "Unsupported rollback effect.")
        else:
            require(args["step"] != "finish" and isinstance(args["sha256"], str)
                    and _SHA.fullmatch(args["sha256"]), "Malformed rollback observation.")
    elif command == "bind":
        require(isinstance(args["binding"], dict) and isinstance(args["record"], dict),
                "Exact observed provider binding and record required.")
    else:
        require(args["binding"] is None or isinstance(args["binding"], dict),
                "Malformed protected provider binding.")


class Channel:
    """Bounded canonical frames on the existing SSH pipes; no reconnect."""

    def __init__(self, read_fd, write_fd, *, seconds=SESSION_SECONDS):
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.deadline = time.monotonic() + seconds
        self.buffer = bytearray()

    def _remaining(self, idle):
        remaining = min(self.deadline, idle) - time.monotonic()
        require(remaining > 0, "Protected session timed out; inspect exact pending custody.")
        return remaining

    def write(self, data):
        idle = time.monotonic() + IDLE_SECONDS
        try:
            while data:
                _, writable, _ = select.select([], [self.write_fd], [], self._remaining(idle))
                require(bool(writable), "Protected session write timed out.")
                # PIPE_BUF chunks avoid blocking on a partially full pipe.
                sent = os.write(self.write_fd, data[:4096])
                require(sent > 0, "Protected session write was incomplete.")
                data = data[sent:]
        except OSError as exc:
            raise DeploymentKitError("Protected session holder connection was lost.") from exc

    def send(self, message):
        self.write(encode(message))

    def receive(self):
        idle = time.monotonic() + IDLE_SECONDS
        try:
            while b"\n" not in self.buffer:
                require(len(self.buffer) < MAX_FRAME, "Protected session frame exceeds its bound.")
                ready, _, _ = select.select([self.read_fd], [], [], self._remaining(idle))
                require(bool(ready), "Protected session response timed out.")
                chunk = os.read(self.read_fd, min(4096, MAX_FRAME - len(self.buffer)))
                require(bool(chunk), "Protected session holder connection was lost.")
                self.buffer.extend(chunk)
            index = self.buffer.index(10) + 1
            raw = bytes(self.buffer[:index])
            del self.buffer[:index]
            return decode(raw)
        except OSError as exc:
            raise DeploymentKitError("Protected session holder connection was lost.") from exc


def send_program(channel, program):
    raw = program.encode("utf-8")
    require(0 < len(raw) <= MAX_PROGRAM, "Protected runner exceeds its bound.")
    channel.write(f"{len(raw):08x}\n".encode("ascii") + raw)


class Server:
    """One remote process, already holding all locks and durable intent."""

    def __init__(self, channel, operation_id, verify_holder):
        require(isinstance(operation_id, str) and _ID.fullmatch(operation_id),
                "Exact protected operation ID required.")
        self.channel = channel
        self.operation_id = operation_id
        self.session_id = os.urandom(16).hex()
        self.sequence = 0
        self.verify_holder = verify_holder
        self.pending_reply = False

    def hello(self):
        self.verify_holder()
        self.channel.send({"sessionId": self.session_id, "operationId": self.operation_id,
                           "sequence": 0, "ready": True})

    def next(self):
        require(not self.pending_reply and self.sequence < MAX_ROUND_TRIPS,
                "Protected session exceeded its operation bound.")
        message = self.channel.receive()
        require(set(message) == {"sessionId", "operationId", "sequence", "command", "args"}
                and message["sessionId"] == self.session_id
                and message["operationId"] == self.operation_id
                and type(message["sequence"]) is int and message["sequence"] == self.sequence + 1,
                "Protected session request identity or order changed.")
        validate_command(message["command"], message["args"])
        self.verify_holder()
        self.sequence += 1
        self.pending_reply = True
        return message["command"], message["args"]

    def acknowledge(self, result, *, completed=False):
        require(self.pending_reply and isinstance(result, dict),
                "Unexpected protected session acknowledgement.")
        if not completed:
            self.verify_holder()
        self.channel.send({"sessionId": self.session_id, "operationId": self.operation_id,
                           "sequence": self.sequence, "result": result, "completed": completed})
        self.pending_reply = False


class Client:
    """One outstanding request and exact reply, checked before every effect."""

    def __init__(self, channel, verify_transport):
        self.channel = channel
        self.verify_transport = verify_transport
        self.sequence = 0
        self.closed = False
        self.failed = False
        verify_transport()
        hello = channel.receive()
        require(set(hello) == {"sessionId", "operationId", "sequence", "ready"}
                and hello["ready"] is True and type(hello["sequence"]) is int
                and hello["sequence"] == 0 and all(isinstance(hello[key], str) and
                    _ID.fullmatch(hello[key]) for key in ("sessionId", "operationId")),
                "Malformed protected session readiness.")
        self.session_id = hello["sessionId"]
        self.operation_id = hello["operationId"]
        verify_transport()

    def exchange(self, command, **args):
        require(not self.closed and not self.failed and self.sequence < MAX_ROUND_TRIPS,
                "Protected session is closed, failed or exhausted; never reconnect to continue.")
        validate_command(command, args)
        try:
            self.verify_transport()
            self.sequence += 1
            self.channel.send({"sessionId": self.session_id, "operationId": self.operation_id,
                               "sequence": self.sequence, "command": command, "args": args})
            response = self.channel.receive()
            require(set(response) == {"sessionId", "operationId", "sequence", "result", "completed"}
                    and response["sessionId"] == self.session_id
                    and response["operationId"] == self.operation_id
                    and type(response["sequence"]) is int and response["sequence"] == self.sequence
                    and isinstance(response["result"], dict)
                    and response["completed"] is (command in ("finish", "abort-apply")),
                    "Protected session acknowledgement identity or order changed.")
            self.verify_transport()
            self.closed = response["completed"]
            return response["result"]
        except BaseException:
            self.failed = True
            raise


class ProviderStepHandler:
    """Holder-side provider-only dispatch; caller owns ordered locks.

    Construct once, after the owner intent and scope link are durable. The
    closure callback must reobserve the exact host, provider marker, owner
    link and closed runtime before every request. No open/finish effects
    are dispatched here. An interrupted session cannot be reconstructed.
    """

    def __init__(self, store, operation_id, provider, verify_closed):
        from .remote_auth_public import PUBLIC_ACTIONS, PUBLIC_STEPS
        self.store = store
        self.operation_id = operation_id
        self.provider = dict(provider)
        self.verify_closed = verify_closed
        observed = self._observe()
        pending = observed["pending"]
        self.action = pending["action"]
        require(self.action in PUBLIC_ACTIONS, "Exact public provider operation required.")
        self.intent = dict(pending["publicIntent"])
        self.sequence = PUBLIC_STEPS[self.action]
        initial = ["closedVerified"] if self.action == "public-remove" else []
        require([item["name"] for item in pending["publicSteps"]] == initial
                and "publicBinding" not in pending and "publicRollback" not in pending,
                "Protected provider session cannot resume previous effects.")
        self.reads = set()
        self.writes = set()
        self.failed = False

    def _observe(self):
        self.verify_closed()
        observed = self.store.inspect()
        require(observed["holdReasons"] == ["pending-operation"]
                and observed["pending"]["operationId"] == self.operation_id,
                "Exact protected provider holder intent changed.")
        return observed

    def dispatch(self, command, args):
        from .remote_auth_public import (
            ProtectedPublicPlan, digest, validate_provider_binding,
        )
        require(not self.failed, "Failed protected provider handler cannot continue.")
        try:
            validate_command(command, args)
            observed = self._observe()
            pending = observed["pending"]
            require(pending["action"] == self.action and pending["publicIntent"] == self.intent,
                    "Exact protected provider plan changed.")
            done = [item["name"] for item in pending["publicSteps"]]
            next_step = self.sequence[len(done)] if len(done) < len(self.sequence) else None
            plan_sha = self.intent["planSha256"]
            if command == "check":
                step, effect = args["step"], args["effect"]
                require(step in ("ruleAttempt", "ruleVerified", "dnsAttempt", "dnsVerified",
                                 "providerVerified"), "Unsupported provider-stage check.")
                previous_attempt = (done[-1] if done and done[-1] in
                                    ("ruleAttempt", "dnsAttempt") else None)
                require(step == next_step or step == previous_attempt,
                        "Protected provider check is out of order.")
                if effect == "read":
                    if step in ("ruleVerified", "dnsVerified"):
                        attempt = step.replace("Verified", "Attempt")
                        require(attempt in self.writes,
                                "Provider verification requires the exact attempted write.")
                    self.reads.add(step)
                else:
                    require(step == previous_attempt and step not in self.writes
                            and step in self.reads and
                            effect == {"ruleAttempt": "rule-write", "dnsAttempt": "dns-write"}[step],
                            "Repeated or out-of-order provider write permission refused.")
                    self.writes.add(step)
                return {"checked": True, "planSha256": plan_sha}
            if command == "record":
                step = args["step"]
                require(step == next_step and step in self.reads,
                        "Protected provider observation is out of order or unobserved.")
                if step in ("ruleVerified", "dnsVerified"):
                    require(step.replace("Verified", "Attempt") in self.writes,
                            "Provider observation has no exact attempted write.")
                self.store.record_public_step(self.operation_id, step, args["sha256"])
                # Require fresh reads after the durable attempt before write permission.
                self.reads.discard(step)
                self._observe()
                return {"recorded": True, "planSha256": plan_sha}
            if command == "bind":
                require(self.action == "public-activate" and next_step == "reloadIntent"
                        and "publicBinding" not in pending,
                        "Protected provider binding is premature or repeated.")
                route = ProtectedPublicPlan.from_payload(observed["publicIngress"]["plan"])
                binding, record = args["binding"], args["record"]
                validate_provider_binding(binding)
                require({key: binding[key] for key in ("accountId", "zoneId", "tunnelId")}
                        == self.provider, "Provider binding differs from exact host marker.")
                expected_rule = {"hostname": route.authority, "service": route.service,
                                 "originRequest": {"httpHostHeader": route.authority}}
                require(binding["ruleSha256"] == digest(expected_rule)
                        and binding["dnsRecordId"] == record.get("id")
                        and binding["dnsRecordSha256"] == digest(record),
                        "Provider binding differs from the exact observed record.")
                fields = ("name", "type", "content", "proxied", "comment", "ttl")
                require(all(key in record for key in fields)
                        and digest({key: record[key] for key in fields})
                            == self.intent["desiredDnsSha256"],
                        "Observed DNS differs from reviewed create intent.")
                self.store.record_public_binding(self.operation_id, binding)
                self._observe()
                return {"bound": True, "planSha256": plan_sha}
            raise DeploymentKitError("Provider handler cannot open or finish the public lifecycle.")
        except BaseException:
            self.failed = True
            raise


class ProviderRollbackHandler:
    """One fresh closed-runtime holder; no replay or original completion."""
    def __init__(self, store, operation_id, verify_closed):
        self.store = store
        self.operation_id = operation_id
        self.verify_closed = verify_closed
        self.delta = None
        self.reads = set()
        self.writes = set()
        self.failed = False
        require("publicRollback" not in self._pending(),
                "An interrupted rollback cannot be resumed or repeated.")

    def _pending(self):
        self.verify_closed()
        observed = self.store.inspect()
        require(observed["phase"] == "HOLD" and observed["holdReasons"] == ["pending-operation"]
                and observed["pending"]["operationId"] == self.operation_id,
                "Rollback holder lost exact pending custody.")
        return observed["pending"]

    def dispatch(self, command, args):
        from .remote_auth_public import validate_rollback_delta, rollback_sequence
        require(not self.failed, "Failed rollback holder cannot continue.")
        try:
            validate_command(command, args)
            pending = self._pending()
            if command == "rollback-begin":
                require(self.delta is None and "publicRollback" not in pending,
                        "Rollback may be started once only.")
                validate_rollback_delta(pending, args["delta"])
                self.store.begin_public_rollback(self.operation_id, args["delta"])
                self.delta = args["delta"]
                return {"begun": True}
            require(self.delta is not None and pending["publicRollback"]["delta"] == self.delta,
                    "Exact durable rollback required.")
            sequence = rollback_sequence(self.delta)
            done = [item["name"] for item in pending["publicRollback"]["steps"]]
            next_step = sequence[len(done)] if len(done) < len(sequence) else "finish"
            previous = done[-1] if done and done[-1].endswith("Attempt") else None
            if command == "rollback-check":
                step, effect = args["step"], args["effect"]
                require(step in (next_step, previous), "Rollback check is out of order.")
                if effect == "read":
                    require(not step.endswith("Verified") or step.replace("Verified", "Attempt") in self.writes,
                            "Rollback verification requires the attempted effect.")
                    self.reads.add(step)
                else:
                    require(step == previous and step in self.reads and step not in self.writes
                            and effect == {"dnsRollbackAttempt": "dns-write",
                                           "ruleRollbackAttempt": "rule-write"}[step],
                            "Repeated or unobserved rollback effect refused.")
                    self.writes.add(step)
                return {"checked": True}
            if command == "rollback-record":
                step = args["step"]
                require(step == next_step and step in self.reads and step != "finish",
                        "Rollback record is out of order or unobserved.")
                self.store.record_public_rollback_step(self.operation_id, step, args["sha256"])
                self.reads.discard(step)
                return {"recorded": True}
            require(command == "finish" and args == {"binding": None}
                    and next_step == "finish" and "finish" in self.reads,
                    "Rollback requires complete verified steps and final observation.")
            return {"hold": True, "rollbackVerified": True}
        except BaseException:
            self.failed = True
            raise
