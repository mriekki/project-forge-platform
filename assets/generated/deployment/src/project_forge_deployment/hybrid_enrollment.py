"""Owner-operated hybrid Auth reference: deterministic bindings and observations.

No provider writes, container start/stop, firewall installation or admission
authority. The operator owns Compose, Auth commands and separately approved
host effects. This file is also embedded in the existing platform script.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

ROOT = Path("/var/lib/project-forge-protected/remote-auth/hybrid")
PROXY_NAME = "project-forge-caddy"
BASE_NETWORK = "caddy-net"
SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESOURCE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,127}")
HEX = re.compile(r"[0-9a-f]{64}")
PRIVATE = tuple(ipaddress.IPv4Network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
FIELDS = {
    "schemaVersion", "ownerRepo", "appSlug", "environment", "scope",
    "publicHostname", "storeId", "networkName", "networkId", "bridgeName",
    "subnet", "dynamicRange", "proxyIp", "appIp", "applicationName",
    "imageReference", "imageId", "runtimeUid", "runtimeGid",
    "hostIdSha256", "daemonIdSha256", "appComposeSha256", "appEnvSha256",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                       allow_nan=False) + "\n").encode("ascii")


def unique(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate hybrid binding key.")
        value[key] = item
    return value


def slot(binding):
    return binding["appSlug"] + "--" + binding["environment"]


def normalize_binding(value):
    require(type(value) is dict and set(value) == FIELDS and
            type(value["schemaVersion"]) is int and value["schemaVersion"] == 1,
            "Exact hybrid binding schema required.")
    require(isinstance(value["ownerRepo"], str) and
            re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value["ownerRepo"]),
            "Invalid hybrid repository.")
    for key in ("appSlug", "environment", "scope"):
        require(isinstance(value[key], str) and SLUG.fullmatch(value[key]),
                "Invalid hybrid scope.")
    host = value["publicHostname"]
    require(isinstance(host, str) and 0 < len(host) <= 253 and "." in host
            and not host.endswith(".local") and all(SLUG.fullmatch(x) for x in host.split(".")),
            "Invalid hybrid hostname.")
    for key in ("networkId", "hostIdSha256", "daemonIdSha256", "appComposeSha256", "appEnvSha256"):
        require(isinstance(value[key], str) and HEX.fullmatch(value[key]), "Invalid hybrid identity.")
    require(isinstance(value["storeId"], str) and re.fullmatch(r"[0-9a-f]{32}", value["storeId"])
            and value["storeId"] != "0" * 32, "Invalid hybrid store identity.")
    for key in ("applicationName", "networkName"):
        require(isinstance(value[key], str) and RESOURCE.fullmatch(value[key])
                and value[key] not in (BASE_NETWORK, PROXY_NAME), "Invalid hybrid resource name.")
    require(value["applicationName"] != value["networkName"], "Aliased hybrid resources.")
    require(isinstance(value["bridgeName"], str) and re.fullmatch(r"pfh[0-9a-f]{12}", value["bridgeName"]),
            "Exact scoped Linux bridge name required.")
    require(isinstance(value["imageId"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value["imageId"])
            and isinstance(value["imageReference"], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64}", value["imageReference"]),
            "Exact immutable hybrid application image required.")
    for key in ("runtimeUid", "runtimeGid"):
        require(type(value[key]) is int and value[key] > 0, "Non-root application identity required.")
    try:
        subnet = ipaddress.IPv4Network(value["subnet"])
        dynamic = ipaddress.IPv4Network(value["dynamicRange"])
        proxy, app = (ipaddress.IPv4Address(value[k]) for k in ("proxyIp", "appIp"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Invalid hybrid IPv4 placement.") from exc
    require(any(subnet.subnet_of(private) for private in PRIVATE) and dynamic.subnet_of(subnet)
            and proxy in subnet and app in subnet and proxy != app
            and proxy not in dynamic and app not in dynamic
            and all(ip not in (subnet.network_address, subnet.broadcast_address, subnet.network_address + 1)
                    for ip in (proxy, app))
            and all(str(parsed) == value[key] for key, parsed in
                    (("subnet", subnet), ("dynamicRange", dynamic), ("proxyIp", proxy), ("appIp", app))),
            "Static private endpoints must be outside the dynamic allocation and gateway.")
    return dict(value)


def claim_bytes(binding):
    # Claims precede network/volume creation. Their identity must not depend
    # on a Docker-assigned network ID or yet-to-be-rendered Compose file.
    keys = ("ownerRepo", "appSlug", "environment", "scope", "publicHostname", "storeId")
    require(type(binding) is dict and all(key in binding for key in keys),
            "Exact hybrid claim identity required.")
    b = {key: binding[key] for key in keys}
    require(isinstance(b["ownerRepo"], str) and
            re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", b["ownerRepo"])
            and all(isinstance(b[k], str) and SLUG.fullmatch(b[k])
                    for k in ("appSlug", "environment", "scope"))
            and isinstance(b["storeId"], str) and re.fullmatch(r"[0-9a-f]{32}", b["storeId"])
            and b["storeId"] != "0" * 32, "Invalid hybrid claim identity.")
    host = b["publicHostname"]
    require(isinstance(host, str) and 0 < len(host) <= 253 and "." in host
            and not host.endswith(".local") and all(SLUG.fullmatch(x) for x in host.split(".")),
            "Invalid hybrid hostname.")
    reservation = canonical({"schemaVersion": 1, "kind": "hybrid-auth", "ownerRepo": b["ownerRepo"],
                             "appSlug": b["appSlug"], "environment": b["environment"], "storeId": b["storeId"]})
    route = ("SCHEMA_VERSION=2\nKIND=hybrid-auth\nOWNER_REPO={ownerRepo}\nAPP_SLUG={appSlug}\n"
             "ENVIRONMENT={environment}\nROUTE_ID=" + slot(b) + "\nPUBLIC_HOSTNAME={publicHostname}\n")
    return reservation, route.format(**b).encode("ascii")


def check_fresh_claim(identity, root, platform_root):
    """Read-only host preflight under the existing platform/scope/app locks.

    The owner separately verifies provider rule/DNS absence and fresh Docker
    resources. This never creates a reservation or grants host authority.
    """
    from .remote_auth_public_scope import guard_scope
    reservation, route = claim_bytes(identity)
    root, platform_root = Path(root), Path(platform_root)
    private_directory(root.parent.parent)
    private_directory(root.parent)
    private_directory(root.parent / "reservations")
    route_root = platform_root / "ingress/cloudflare" / identity["scope"] / "routes"
    private_directory(route_root)
    guard_scope(identity["scope"], route_root, owner_root=root.parent / "owners",
                hostname=identity["publicHostname"])
    name = slot(identity)
    generic = Path("/srv/project-forge-apps") / identity["appSlug"] / identity["environment"]
    for path in (generic, platform_root / "routes" / (name + ".route"),
                 root.parent / "reservations" / name, root.parent / "owners" / name,
                 route_root / (name + ".route"),
                 platform_root / "proxy/data/authenticated" / identity["scope"] / "routes" / (name + ".caddy"),
                 root / (name + ".json"),
                 root / (name + ".compose.yaml"), root / (name + ".env")):
        require(os.path.realpath(path) == str(path), "Linked hybrid claim path.")
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError("Hybrid application or route already has custody.")
    for path in route_root.glob("*.route"):
        values = dict(line.split("=", 1) for line in private_bytes(path).decode("ascii").splitlines())
        require(values.get("PUBLIC_HOSTNAME") != identity["publicHostname"] and
                values.get("ROUTE_ID") != name, "Public hostname or app already claimed.")
    return {"reservation": reservation.decode("ascii"), "route": route.decode("ascii"),
            "hostPreflightOnly": True, "providerVerified": False, "authorized": False}


def private_directory(path, *, missing=False, uid=0, gid=0):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return False
        raise
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_gid == gid
            and stat.S_IMODE(info.st_mode) == 0o700 and os.path.realpath(path) == str(path),
            "Hybrid binding directory is unsafe.")
    return True


def private_bytes(path, *, uid=0, gid=0, limit=262144):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        named = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_gid == gid
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and 0 < info.st_size <= limit and os.path.realpath(path) == str(path)
                and (info.st_dev, info.st_ino) == (named.st_dev, named.st_ino),
                "Hybrid binding file custody is unsafe.")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(limit + 1)
        require(len(raw) == info.st_size, "Hybrid binding file changed while reading.")
        return raw
    finally:
        os.close(fd)


def load_bindings(root, platform_root, *, uid=0, gid=0):
    root, platform_root = Path(root), Path(platform_root)
    for parent in (root.parent.parent, root.parent, root):
        if not private_directory(parent, missing=True, uid=uid, gid=gid):
            return []
    bindings = []
    for file in sorted(root.glob("*.json")):
        raw = private_bytes(file, uid=uid, gid=gid)
        b = normalize_binding(json.loads(raw, object_pairs_hook=unique))
        name = slot(b)
        require(file.name == name + ".json" and raw == canonical(b), "Hybrid binding identity differs.")
        reservation, route = claim_bytes(b)
        reservation_root = root.parent / "reservations"
        route_root = platform_root / "ingress/cloudflare" / b["scope"] / "routes"
        for directory in (reservation_root, route_root):
            private_directory(directory, uid=uid, gid=gid)
        require(private_bytes(reservation_root / name, uid=uid, gid=gid) == reservation and
                private_bytes(route_root / (name + ".route"), uid=uid, gid=gid) == route,
                "Hybrid binding is missing an exact app or hostname claim.")
        for suffix, key in ((".compose.yaml", "appComposeSha256"), (".env", "appEnvSha256")):
            require(hashlib.sha256(private_bytes(root / (name + suffix), uid=uid, gid=gid)).hexdigest()
                    == b[key], "Reviewed hybrid application configuration changed.")
        bindings.append(b)
    for key in ("networkName", "networkId", "bridgeName", "applicationName", "publicHostname", "storeId"):
        require(len({b[key] for b in bindings}) == len(bindings), "Conflicting hybrid bindings.")
    subnets = [ipaddress.IPv4Network(b["subnet"]) for b in bindings]
    require(not any(a.overlaps(b) for i, a in enumerate(subnets) for b in subnets[i + 1:]),
            "Hybrid private networks overlap.")
    return bindings


def render_proxy_compose(base, bindings):
    if not bindings:
        return base
    bindings = sorted((normalize_binding(b) for b in bindings), key=lambda b: b["networkName"])
    original = "    networks:\n      - " + BASE_NETWORK + "\n"
    require(base.count(original) == 1 and base.endswith("\n  " + BASE_NETWORK + ":\n    external: true\n"),
            "Unexpected shared proxy Compose template.")
    service_networks = "    networks:\n      " + BASE_NETWORK + ": {}\n"
    definitions = ""
    for b in bindings:
        network = b["networkName"]
        service_networks += "      " + network + ":\n        ipv4_address: " + b["proxyIp"] + "\n"
        definitions += "  " + network + ":\n    external: true\n    name: " + network + "\n"
    return base.replace(original, service_networks) + definitions


def render_public_route(binding, phase):
    """Render only a handler imported by the authenticated Unix listener.

    Never import this file into the LAN listener. The socket's existing
    connector custody and live visitor-header contract are prerequisites.
    """
    b = normalize_binding(binding)
    require(phase in ("CLOSED", "CAPTURE", "SERVE"), "Explicit hybrid public phase required.")
    host = b["publicHostname"]
    matcher = "@pf_hybrid_" + hashlib.sha256(slot(b).encode("ascii")).hexdigest()[:20]
    tick = chr(96)
    text = (matcher + " expression " + tick + "{http.request.hostport} == " +
            json.dumps(host) + tick + "\nhandle " + matcher + " {\n    route {\n"
            '        header Cache-Control "no-store"\n')
    if phase == "CLOSED":
        return text + "        respond 404\n    }\n}\n"

    # Reuse the pinned protected-origin positive IP grammar. Caddy 2.8.4
    # joins duplicate request header values with a comma; exact equality
    # and this anchored grammar therefore reject duplicates and lists.
    from .remote_auth_public import IP_PATTERN
    client = "{http.request.header.CF-Connecting-IP}"
    # Unicode escape literals avoid Caddy's brace-placeholder expansion.
    visitor = json.dumps('{"scheme":"https"}').replace("{", r"\u007b").replace("}", r"\u007d")
    secure = ('{http.request.header.X-Forwarded-Proto} == "https" && '
              '{http.request.header.CF-Visitor} == ' + visitor + " && " +
              client + ".matches(" + json.dumps(IP_PATTERN) + ") && " +
              client + ' != "0.0.0.0" && !' + client + '.matches("^[:0]+$")')
    if phase == "CAPTURE":
        # Auth Kit leaves ASP.NET Core 10.0.14 ResponseMode at FormPost.
        # Check raw request URI (not merely decoded path) for capture;
        # these form, health and callback requests need no query string.
        secure += (' && (({http.request.method} == "GET" && '
                   '{http.request.uri} in ["/health", "/local-admin"]) || '
                   '({http.request.method} == "POST" && '
                   '{http.request.uri} in ["/api/auth/local-admin", "/signin-pf-google"]))')
    else:
        text += ('        @enrollment path /local-admin /local-admin/* '
                 '/api/auth/local-admin /api/auth/local-admin/* /oidc /oidc/*\n'
                 '        respond @enrollment 404\n')
    text += "        @admitted expression " + tick + secure + tick + "\n"
    text += ("        handle @admitted {\n"
             "            request_header -X-Forwarded-*\n"
             "            request_header -X-Real-IP\n"
             "            reverse_proxy " + b["appIp"] + ":8080 {\n"
             "                header_up Host " + host + "\n"
             "                header_up X-Forwarded-Host " + host + "\n"
             "                header_up X-Forwarded-Proto https\n"
             "                header_up X-Forwarded-For " + client + "\n"
             "                header_up X-Real-IP " + client + "\n"
             "                header_up -Forwarded\n"
             "                header_up -True-Client-IP\n"
             "                header_up -CF-Visitor\n"
             "                header_up -CF-Connecting-IP\n"
             "            }\n"
             "        }\n"
             "        respond 404\n"
             "    }\n"
             "}\n")
    return text


def closed_route(binding):
    return render_public_route(binding, "CLOSED")


def docker(*args, input_text=None):
    result = subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", *args],
                            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"},
                            input=input_text, capture_output=True, text=True, timeout=30, check=False)
    require(result.returncode == 0, "Hybrid Docker observation failed.")
    return result.stdout.strip()


def inspect(kind, name):
    observed = json.loads(docker(kind, "inspect", name))
    require(type(observed) is list and len(observed) == 1 and type(observed[0]) is dict,
            "Hybrid Docker identity is uninspectable.")
    return observed[0]


def app_observation(b):
    ids = docker("container", "ls", "--all", "--quiet", "--no-trunc",
                 "--filter", "name=^/" + b["applicationName"] + "$").splitlines()
    if not ids:
        return None
    require(len(ids) == 1 and HEX.fullmatch(ids[0]), "Ambiguous hybrid application identity.")
    app = inspect("container", ids[0])
    config, host = app["Config"], app["HostConfig"]
    require(app["Id"] == ids[0] and app["Name"] == "/" + b["applicationName"]
            and app["Image"] == b["imageId"] and config["Image"] == b["imageReference"]
            and config["User"] == f'{b["runtimeUid"]}:{b["runtimeGid"]}'
            and (config.get("Labels") or {}).get("com.project-forge.remote-auth.store") == b["storeId"]
            and not host["Privileged"] and not host.get("CapAdd") and "ALL" in (host.get("CapDrop") or [])
            and "no-new-privileges" in (host.get("SecurityOpt") or [])
            and host["RestartPolicy"]["Name"] == "no" and not host.get("PortBindings")
            and not host.get("PublishAllPorts")
            and set(app["NetworkSettings"]["Networks"]) == {b["networkName"]},
            "Hybrid application placement or custody changed.")
    return app


def observe_attachments(bindings, proxy, *, inspect_network=inspect, observe_app=app_observation):
    networks = proxy["NetworkSettings"]["Networks"]
    require(set(networks) == {BASE_NETWORK} | {b["networkName"] for b in bindings},
            "Shared Caddy has an unknown or missing owned attachment.")
    if not bindings:
        return {}
    require(proxy["Name"] == "/" + PROXY_NAME and proxy["State"]["Running"],
            "Expected shared Caddy is unavailable.")
    observed = {}
    for b in bindings:
        name = b["networkName"]
        net = inspect_network("network", b["networkId"])
        require(net["Id"] == b["networkId"] and net["Name"] == name
                and net["Driver"] == "bridge" and net["Scope"] == "local"
                and net["EnableIPv6"] is False and net["Internal"] is False
                and net["Options"].get("com.docker.network.bridge.name") == b["bridgeName"]
                and (net.get("Labels") or {}).get("com.project-forge.remote-auth.store") == b["storeId"]
                and len(net["IPAM"]["Config"]) == 1
                and net["IPAM"]["Config"][0].get("Subnet") == b["subnet"]
                and net["IPAM"]["Config"][0].get("IPRange") == b["dynamicRange"]
                and net["IPAM"]["Config"][0].get("Gateway") == str(ipaddress.IPv4Network(b["subnet"]).network_address + 1),
                "Hybrid network identity or allocation differs.")
        members = net["Containers"] or {}
        app = observe_app(b)
        expected = {proxy["Id"]: (PROXY_NAME, b["proxyIp"])}
        if app is not None and app["State"]["Running"]:
            expected[app["Id"]] = (b["applicationName"], b["appIp"])
        require(set(members) == set(expected), "Unexpected hybrid bridge endpoint.")
        for cid, (member, address) in expected.items():
            require(members[cid]["Name"] == member and
                    members[cid]["IPv4Address"].split("/")[0] == address and
                    not members[cid].get("IPv6Address"), "Hybrid bridge endpoint drifted.")
        require(networks[name]["NetworkID"] == net["Id"] and networks[name]["IPAddress"] == b["proxyIp"],
                "Shared Caddy's exact hybrid peer differs.")
        observed[name] = {"networkId": net["Id"], "peerIp": b["proxyIp"]}
    return observed


def check_host(bindings):
    if not bindings:
        return
    host = hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()
    daemon = hashlib.sha256(docker("info", "--format", "{{.ID}}").encode()).hexdigest()
    require(all(b["hostIdSha256"] == host and b["daemonIdSha256"] == daemon for b in bindings),
            "Hybrid host or daemon identity changed.")


def listener_routes(config, binding):
    """Read the exact socket's route list, allowing only a sole site wrapper."""
    socket = "unix//data/authenticated/" + binding["scope"] + "/origin.sock|0222"
    servers = config["apps"]["http"]["servers"].values()
    matches = [server for server in servers if socket in server.get("listen", [])]
    require(len(matches) == 1 and matches[0]["listen"] == [socket],
            "Exact authenticated Caddy listener is missing or ambiguous.")
    routes = matches[0]["routes"]
    while len(routes) == 1:
        route = routes[0]
        handlers = route.get("handle", [])
        if (set(route) <= {"handle", "terminal"} and len(handlers) == 1
                and set(handlers[0]) == {"handler", "routes"}
                and handlers[0]["handler"] == "subroute"):
            routes = handlers[0]["routes"]
        else:
            break
    return routes


def exact_matcher_host(route):
    """Recognize only the two exact-host matcher forms owned by this listener.

    Do not try to evaluate arbitrary CEL, wildcard, negative, path-only or
    compound matchers. Unknown shapes cannot prove a sibling is disjoint.
    Caddy's host matcher is case-insensitive, unlike the hostport expression.
    """
    match = route.get("match")
    if not isinstance(match, list) or len(match) != 1 or not isinstance(match[0], dict):
        return None
    matcher = match[0]
    if set(matcher) == {"host"}:
        hosts = matcher["host"]
        if not isinstance(hosts, list) or len(hosts) != 1 or not isinstance(hosts[0], str):
            return None
        host = hosts[0].lower()
    elif set(matcher) == {"expression"}:
        expression = matcher["expression"]
        if isinstance(expression, dict):
            if not set(expression) <= {"expr", "name"}:
                return None
            expression = expression.get("expr")
        if not isinstance(expression, str):
            return None
        parsed = re.fullmatch(r'\{http\.request\.hostport\} == "([a-z0-9.-]+)"', expression)
        if not parsed:
            return None
        host = parsed.group(1)
    else:
        return None
    if len(host) > 253 or "." not in host or not all(SLUG.fullmatch(x) for x in host.split(".")):
        return None
    return host


def verify_closed_handler(live, reference, binding):
    # Adapt the exact standalone CLOSED handler with the same pinned Caddy.
    # Only adapter-assigned group names may differ. The remaining listener
    # must consist of disjoint exact-host siblings and the final 404 fallback.
    # This excludes shadowing before the desired handler, including orphaned
    # generic handlers with the same hostname but a different slot/matcher.
    host = binding["publicHostname"]
    expected = listener_routes(reference, binding)
    require(len(expected) == 2 and exact_matcher_host(expected[0]) == host
            and not expected[1].get("match"), "Standalone CLOSED handler is ambiguous.")
    wanted, fallback = expected
    observed = listener_routes(live, binding)
    require(bool(observed) and observed[-1] == fallback,
            "Authenticated listener fallback or route ordering changed.")
    def without_group(route):
        return {key: value for key, value in route.items() if key != "group"}
    seen = False
    for route in observed[:-1]:
        sibling = exact_matcher_host(route)
        require(sibling is not None, "Unrecognized authenticated route matcher; closure is not proven.")
        if sibling == host:
            require(not seen and without_group(route) == without_group(wanted),
                    "Competing, missing or changed CLOSED hostname handler.")
            seen = True
    require(seen, "Exact CLOSED handler is missing or changed in live Caddy.")


def check_closed_routes(bindings, platform_root):
    for b in bindings:
        route = Path(platform_root) / "proxy/data/authenticated" / b["scope"] / "routes" / (slot(b) + ".caddy")
        require(not route.is_symlink() and route.read_bytes() == closed_route(b).encode("utf-8"),
                "Hybrid hostname is not configured closed.")
    expected = json.loads(docker("exec", PROXY_NAME, "caddy", "adapt", "--config", "/etc/caddy/Caddyfile"))
    live = json.loads(docker("exec", PROXY_NAME, "wget", "-qO-", "http://127.0.0.1:2019/config/"))
    require(expected == live, "Shared Caddy live configuration differs from disk.")
    for b in bindings:
        # No host files, reload or provider calls: adapt the reviewed renderer
        # over stdin in the running pinned Caddy container for an exact reference.
        source = ("{\n    auto_https off\n}\nhttp://:19078 {\n"
                  "    bind unix//data/authenticated/" + b["scope"] + "/origin.sock|0222\n"
                  + closed_route(b) + '    respond "Not Found" 404\n}\n')
        reference = json.loads(docker("exec", "-i", PROXY_NAME, "caddy", "adapt",
                                      "--config", "/dev/stdin", "--adapter", "caddyfile",
                                      input_text=source))
        verify_closed_handler(live, reference, b)


def check_maintenance(bindings, platform_root):
    if not bindings:
        ids = docker("container", "ls", "--all", "--quiet", "--no-trunc",
                     "--filter", "name=^/" + PROXY_NAME + "$").splitlines()
        if ids:
            require(len(ids) == 1 and HEX.fullmatch(ids[0]), "Ambiguous shared proxy identity.")
            observe_attachments([], inspect("container", ids[0]))
        return
    check_host(bindings)
    for b in bindings:
        app = app_observation(b)
        require(app is None or not app["State"]["Running"], "Stop hybrid app before shared maintenance.")
    check_closed_routes(bindings, platform_root)
    observe_attachments(bindings, inspect("container", PROXY_NAME))
    compose = json.loads(docker("compose", "-f", str(Path(platform_root) / "proxy/compose.yaml"),
                                "config", "--format", "json"))
    networks = compose["services"]["caddy"]["networks"]
    require(set(networks) == {BASE_NETWORK} | {b["networkName"] for b in bindings}
            and all(networks[b["networkName"]]["ipv4_address"] == b["proxyIp"] and
                    compose["networks"][b["networkName"]]["external"] is True and
                    compose["networks"][b["networkName"]]["name"] == b["networkName"] for b in bindings),
            "Actual shared Compose file does not preserve owned attachments.")


def main():
    # Internal existing platform-script operations; all are observations or
    # rendering to stdout. The caller owns authorization and the platform lock.
    action, root, platform = sys.argv[1:4]
    if action == "render-claims":
        reservation, route = claim_bytes(json.load(sys.stdin, object_pairs_hook=unique))
        print(json.dumps({"reservation": reservation.decode("ascii"), "route": route.decode("ascii")}))
        return
    if action == "check-claim":
        print(json.dumps(check_fresh_claim(json.load(sys.stdin, object_pairs_hook=unique), root, platform)))
        return
    bindings = load_bindings(root, platform)
    if action == "render-proxy":
        check_host(bindings)
        print(render_proxy_compose(sys.stdin.read(), bindings), end="")
    elif action == "maintenance":
        check_maintenance(bindings, platform)
    elif action == "install":
        require(not bindings, "Fresh platform install cannot adopt existing hybrid bindings.")
    elif action == "peer":
        check_host(bindings)
        cid = sys.argv[4]
        require(HEX.fullmatch(cid), "Invalid exact shared proxy identity.")
        proxy = inspect("container", cid)
        require(proxy["Id"] == cid and proxy["Name"] == "/" + PROXY_NAME,
                "Shared proxy identity changed.")
        # The old exact single-network check still applies with no owned bindings.
        print(json.dumps(observe_attachments(bindings, proxy), separators=(",", ":")))
    elif action == "render-route":
        name, phase = sys.argv[4:6]
        matches = [b for b in bindings if slot(b) == name]
        require(len(matches) == 1, "Exact hybrid route binding required.")
        check_host(bindings)
        print(render_public_route(matches[0], phase), end="")
    elif action in ("check-route-closed", "check-closed"):
        # Route-only initial proof never supplies stopped-capture grant evidence.
        name = sys.argv[4]
        matches = [b for b in bindings if slot(b) == name]
        require(len(matches) == 1, "Exact hybrid route binding required.")
        b = matches[0]
        check_host(bindings)
        if action == "check-route-closed":
            check_closed_routes([b], platform)
            print(json.dumps({"hostRouteClosed": True, "publicEdgeVerified": False,
                              "grantAuthorized": False}))
            return
        app = app_observation(b)
        require(app is not None and not app["State"]["Running"] and app["State"]["Status"] == "exited"
                and app["Config"]["Cmd"] == ["remote-capture"], "Exact stopped capture app required.")
        check_closed_routes([b], platform)
        observe_attachments(bindings, inspect("container", PROXY_NAME))
        print(json.dumps({"hostClosed": True, "appStopped": True, "appId": app["Id"],
                          "publicEdgeVerified": False, "grantAuthorized": False}))
    else:
        raise RuntimeError("Unknown hybrid reference operation.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError, AttributeError, subprocess.SubprocessError):
        # Do not expose private configuration, Docker inspect output or inputs.
        print("Hybrid reference check refused; inspect exact owned configuration.", file=sys.stderr)
        sys.exit(78)
