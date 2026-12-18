"""Ordinary named-volume deploy, exact stop, and same-container resume."""

import uuid

from . import local_runtime as runtime
from .errors import DeploymentKitError
from .local_extensions import bindings
from .local_scope import writer_lock
from .local_scope import read_private, reservation_path
from .local_volume import (
    CONTAINER_ID, GENERATION, PREFIX, ROLE, Custody, Engine, attachments,
    identity, labels, mount_arg, running, verify_mounts,
)
from .local_volume_sqlite import CheckRefused, check, integrity


def _scope(spec):
    if spec.get("readOnlyMounts"):
        raise DeploymentKitError("Named-volume SQLite does not support additional material bind mounts.")
    return identity(spec["ownerRepo"], spec["appSlug"], spec["environment"],
                    spec["persistence"]["databaseFile"], spec["runAs"])


def _attributable(info, accepted, volume):
    attrs = info.get("Config", {}).get("Labels") or {}
    expected = {**labels(accepted), ROLE: "runtime", GENERATION: volume["Labels"][GENERATION],
                PREFIX + ".placement": "workstation", PREFIX + ".spec-sha256": accepted["specSha256"]}
    return (info.get("Id") == accepted["id"] and info.get("Image") == accepted["image"]
            and all(attrs.get(key) == value for key, value in expected.items()))


def _verify(info, accepted, volume, *, name=None):
    host, config = info.get("HostConfig", {}), info.get("Config", {})
    if (not _attributable(info, accepted, volume)
            or info.get("Name") != "/" + (name or accepted["containerName"])
            or config.get("Image") != accepted["image"] or config.get("User") != accepted["runAs"]
            or host.get("RestartPolicy", {}).get("Name") != "no"
            or host.get("Privileged") is not False
            or runtime._actual_bindings(host.get("PortBindings")) != runtime._expected_bindings(accepted)
            or (running(info) and runtime._actual_bindings(info.get("NetworkSettings", {}).get("Ports"))
                != runtime._expected_bindings(accepted))):
        raise DeploymentKitError("Exact workstation volume runtime configuration drifted.")
    verify_mounts(info, [(volume, "/data", False)])


def observe(custody, *, requested_ports=()):
    state = custody.require_ready()
    accepted = state["accepted"]
    allowed = [accepted["id"]] if accepted else []
    containers = attachments(custody.engine, [state["volume"]], allowed,
                             scope=custody.scope, active=allowed)
    if requested_ports:
        for cid, other in containers.items():
            if cid in allowed or (other.get("Config", {}).get("Labels") or {}).get(
                    PREFIX + ".placement") != "workstation":
                continue
            configured = other.get("HostConfig", {}).get("PortBindings") or {}
            if set(requested_ports).intersection(
                    item["hostPort"] for item in runtime._actual_bindings(configured)):
                raise DeploymentKitError("A requested loopback port belongs to another workstation runtime.")
    if not accepted:
        return None
    info = containers[accepted["id"]]
    _verify(info, accepted, state["volume"])
    return info


def inventory_item(container):
    row = {**container, "placement": "workstation", "isolation": "container",
           "exposure": "loopback", "hostAddress": runtime.LOOPBACK_ADDRESS,
           "configurationDrift": True, "httpHealthy": False}
    try:
        saved = read_private(reservation_path(container["appSlug"], container["environment"]))
        if saved is None or not isinstance(saved.get("scope"), dict):
            raise DeploymentKitError("Named-volume reservation is not available in this configuration root.")
        scope = saved["scope"]
        if scope != identity(container["ownerRepo"], container["appSlug"], container["environment"],
                             scope.get("databaseFile"), container["actualRunAs"]):
            raise DeploymentKitError("Named-volume inventory belongs to another scope.")
        custody = Custody(Engine(), scope)
        accepted = custody.state.get("accepted")
        if accepted:
            row.update({key: accepted[key] for key in ("image", "hostPort", "runtimePort", "healthPath")})
            row.update(additionalPortBindings=accepted.get("additionalPortBindings", []),
                       readOnlyMounts=accepted.get("readOnlyMounts", []))
        info = observe(custody)
        if not info or info["Id"] != container["containerId"]:
            raise DeploymentKitError("Named-volume inventory changed during inspection.")
        row.update(configurationDrift=False, httpHealthy=running(info) and runtime._http_healthy(accepted))
    except DeploymentKitError as error:
        row["configurationIssue"] = str(error)
    return row


def _observe_deploy(spec, engine):
    if spec.get("specSha256") != runtime._digest(
            {key: value for key, value in spec.items() if key != "specSha256"}):
        raise DeploymentKitError("Named-volume specification changed; review a fresh plan.")
    scope = _scope(spec)
    custody = Custody(engine, scope)
    previous = observe(custody, requested_ports=[item["hostPort"] for item in bindings(spec)])
    state = custody.state
    accepted = state["accepted"]
    engine.image(spec["image"])
    declared = engine.inspect("image", spec["image"])["Config"].get("Volumes") or {}
    if set(declared) - {"/data"}:
        raise DeploymentKitError("Runtime image declares an unapproved automatic mount.")
    by_name = engine.inspect("container", spec["containerName"], missing=True)
    if by_name and (not accepted or by_name.get("Id") != accepted["id"]):
        raise DeploymentKitError("Requested container name collides with existing ordinary or protected custody.")
    if accepted and accepted["containerName"] != spec["containerName"]:
        raise DeploymentKitError("Changing the accepted canonical container name is not supported.")
    change = "create"
    if previous:
        change = "update"
        if accepted["specSha256"] == spec["specSha256"]:
            if running(previous):
                if not runtime._http_healthy(spec):
                    raise DeploymentKitError("Exact workstation SQLite runtime is unhealthy.")
                change = "unchanged"
            else:
                change = "resume"
    return custody, previous, {
        "action": "deploy", "placement": "workstation", "exposure": "loopback",
        **{key: spec[key] for key in ("ownerRepo", "appSlug", "environment", "image",
                                    "containerName", "hostAddress", "hostPort", "healthPath")},
        "changeType": change, "persistenceMode": "named-volume",
        "previousContainerId": accepted["id"] if accepted else None,
        "imageId": spec["image"], "volume": state["volume"],
        "stateSnapshot": runtime._digest(state),
        "previousRunning": running(previous) if previous else False,
        "spec": spec,
    }


def plan(spec):
    return _observe_deploy(spec, Engine())[2]


def _result(custody, accepted, action):
    return {"placement": "workstation", "changeType": action, "mutated": action != "unchanged",
            "containerId": accepted["id"], "imageId": accepted["image"],
            "volume": custody.state["volume"], "httpHealthy": True}


def apply(approved):
    spec = approved["spec"]
    scope = _scope(spec)
    engine = Engine()
    if approved["changeType"] == "unchanged":
        custody, _, fresh = _observe_deploy(spec, engine)
        if fresh != approved:
            raise DeploymentKitError("Named-volume runtime changed after review.")
        return _result(custody, custody.state["accepted"], "unchanged")
    with writer_lock(scope["appSlug"], scope["environment"]):
        custody, old, fresh = _observe_deploy(spec, engine)
        if fresh != approved:
            raise DeploymentKitError("Named-volume runtime changed after review.")
        return _apply(custody, old, fresh, spec)


def _apply(custody, old, fresh, spec):
    engine, state = custody.engine, custody.state
    volume, prior = state["volume"], state["accepted"]
    action = fresh["changeType"]
    previous_id = prior["id"] if prior else None
    allowed = [previous_id] if prior else []
    previous_ports = {item["hostPort"] for item in bindings(prior)} if prior else set()
    requested = [item["hostPort"] for item in bindings(spec)]
    reuse = previous_ports.intersection(requested)
    runtime._assert_bindable(requested, previous_ports if fresh["previousRunning"] else set(),
                             reuse_ports=reuse)
    retained_name = None
    head_accepted = False
    candidate = prior if action == "resume" else None
    custody.write(pending={"action": action, "prior": prior, "candidateImage": spec["image"],
                           "candidateName": spec["containerName"], "candidateSpec": spec["specSha256"]})
    try:
        if old and running(old):
            engine.run(["stop", previous_id])
        containers = attachments(engine, [volume], allowed, scope=custody.scope)
        if prior:
            _verify(containers[previous_id], prior, volume)
        runtime._assert_bindable(requested, set(), reuse_ports=reuse)
        # A fresh check under this lock also covers maintenance since the last run.
        integrity(custody, volume, allowed=allowed)
        check(custody, spec["image"], volume, spec["maintenanceEnvironment"], allowed=allowed)
        if action != "resume":
            if prior:
                retained_name = f"pf-local-sqlite-previous-{uuid.uuid4().hex}"
                custody.pending(retainedName=retained_name)
                containers = attachments(engine, [volume], allowed, scope=custody.scope)
                _verify(containers[previous_id], prior, volume)
                engine.run(["rename", previous_id, retained_name])
            containers = attachments(engine, [volume], allowed, scope=custody.scope)
            if prior:
                _verify(containers[previous_id], prior, volume, name=retained_name)
            args = runtime._container_args(spec)
            args[0:2] = ["create", "--pull", "never"]
            args[args.index("--restart") + 1] = "no"
            args[-1:-1] = [
                "--label", f"{ROLE}=runtime", "--label", f"{GENERATION}={volume['Labels'][GENERATION]}",
                *mount_arg(volume, "/data", False),
            ]
            cid = engine.run(args).stdout.strip()
            if not CONTAINER_ID.fullmatch(cid):
                raise DeploymentKitError("Created runtime full ID is unavailable.")
            candidate = {key: value for key, value in spec.items()
                         if key not in ("environmentVariables", "maintenanceEnvironment")}
            candidate.update(id=cid, maintenanceVariableNames=sorted(spec["maintenanceEnvironment"]))
            custody.pending(candidate=candidate)
            allowed.append(cid)
        cid = candidate["id"]
        containers = attachments(engine, [volume], allowed, scope=custody.scope)
        _verify(containers[cid], candidate, volume)
        if prior and retained_name:
            _verify(containers[previous_id], prior, volume, name=retained_name)
        runtime._assert_bindable(requested, set(), reuse_ports=reuse)
        engine.run(["start", cid])
        runtime._wait_for_health(spec)
        containers = attachments(engine, [volume], allowed, scope=custody.scope, active=[cid])
        _verify(containers[cid], candidate, volume)
        if not running(containers[cid]) or not runtime._http_healthy(spec):
            raise DeploymentKitError("Exact candidate failed final health verification before acceptance.")
        if retained_name:
            _verify(containers[previous_id], prior, volume, name=retained_name)
        custody.write(accepted=candidate, pending={**custody.state["pending"], "phase": "accepted-cleanup"})
        head_accepted = True
        if retained_name:
            containers = attachments(engine, [volume], allowed, scope=custody.scope, active=[cid])
            _verify(containers[cid], candidate, volume)
            if not running(containers[cid]):
                raise DeploymentKitError("Accepted candidate stopped before predecessor cleanup.")
            _verify(containers[previous_id], prior, volume, name=retained_name)
            engine.run(["rm", previous_id])
        containers = attachments(engine, [volume], [cid], scope=custody.scope, active=[cid])
        _verify(containers[cid], candidate, volume)
        if not running(containers[cid]):
            raise DeploymentKitError("Accepted candidate stopped during custody cleanup.")
        custody.write(pending=None)
        return _result(custody, candidate, action)
    except CheckRefused:
        # A clean, read-only refusal happened before rename/create/start.
        custody.write(pending=None)
        raise
    except (DeploymentKitError, KeyboardInterrupt) as error:
        detail = (f"Candidate passed health and was recorded as accepted, but final custody cleanup "
                  f"was not verified: {error}" if head_accepted else str(error))
        if candidate:
            try:
                info = engine.inspect("container", candidate["id"])
                if _attributable(info, candidate, volume) and running(info):
                    engine.run(["stop", candidate["id"]])
                    info = engine.inspect("container", candidate["id"])
                stopped = _attributable(info, candidate, volume) and not running(info)
            except DeploymentKitError as closure:
                raise DeploymentKitError(f"{detail} Candidate closure unverified; pending custody retained.") from closure
            if stopped:
                raise DeploymentKitError(f"{detail} Exact candidate is stopped; pending custody retained.") from error
            raise DeploymentKitError(f"{detail} Candidate ownership or closure unverified; pending custody retained.") from error
        raise DeploymentKitError(f"{detail} Pending custody retained; reconcile exact recorded resources.") from error


def stop(scope, *, approved=None):
    def observe_stop(engine):
        custody = Custody(engine, scope)
        info = observe(custody)
        if info is None:
            raise DeploymentKitError("No exact accepted workstation SQLite runtime exists.")
        return custody, {"action": "stop", "scope": scope, "containerId": info["Id"],
                         "running": running(info), "stateSnapshot": runtime._digest(custody.state)}

    engine = Engine()
    if approved is None:
        return observe_stop(engine)[1]
    with writer_lock(scope["appSlug"], scope["environment"]):
        custody, plan = observe_stop(engine)
        if plan != approved:
            raise DeploymentKitError("Exact workstation SQLite runtime changed after stop review.")
        cid = plan["containerId"]
        if not plan["running"]:
            return {**plan, "mutated": False}
        custody.write(pending={"action": "stop", "containerId": cid})
        engine.run(["stop", cid])
        info = attachments(engine, [custody.state["volume"]], [cid], scope=scope)[cid]
        _verify(info, custody.state["accepted"], custody.state["volume"])
        custody.write(pending=None)
        return {**plan, "running": False, "mutated": True}
