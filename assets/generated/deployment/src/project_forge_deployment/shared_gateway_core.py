"""Shared deterministic contracts for Project Forge managed Caddy gateways."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from typing import Any, Callable, Iterable

from .box_platform_assets import CADDY_CONTAINER, CADDY_IMAGE, NETWORK_NAME
from .errors import DeploymentKitError

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
RESOURCE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,127}")
WORKSTATION_GATEWAY_CONTAINER = "project-forge-workstation-gateway"
_PRIVATE_V4 = tuple(
    ipaddress.IPv4Network(value)
    for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_DEFAULT_POOLS = (
    ipaddress.IPv4Network("172.30.0.0/16"),
    ipaddress.IPv4Network("10.252.0.0/16"),
    ipaddress.IPv4Network("192.168.240.0/20"),
)


def canonical_json(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("ascii")


def canonical_repository(value: Any) -> str:
    if not isinstance(value, str) or not REPOSITORY.fullmatch(value):
        raise DeploymentKitError("ownerRepo must be a GitHub owner/repository identity.")
    return value.lower()


def _slug(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SLUG.fullmatch(value):
        raise DeploymentKitError(f"{label} must be a canonical lowercase slug.")
    return value


def application_identity(
    owner_repo: Any,
    app_slug: Any,
    environment: Any,
    instance: Any = "primary",
) -> dict[str, str]:
    owner = canonical_repository(owner_repo)
    app = _slug(app_slug, "appSlug")
    env = _slug(environment, "environment")
    slot_instance = _slug(instance, "instance")
    material = f"{owner}|{app}|{env}|{slot_instance}".encode("utf-8")
    suffix = hashlib.sha256(material).hexdigest()[:8]
    return {
        "ownerRepo": owner,
        "appSlug": app,
        "environment": env,
        "instance": slot_instance,
        "slotKey": f"{app}--{env}--{suffix}",
    }


def legacy_slot(binding: dict[str, Any]) -> str:
    """Preserve the historical hybrid route filename contract."""
    return f"{binding['appSlug']}--{binding['environment']}"


def backend_network_names(slot_key: str) -> tuple[str, str]:
    if not isinstance(slot_key, str) or not re.fullmatch(r"[a-z0-9-]{1,140}", slot_key):
        raise DeploymentKitError("Managed gateway slot key is invalid.")
    suffix = hashlib.sha256(slot_key.encode("ascii")).hexdigest()
    # Keep "pfwg-rt-*" lexicographically after "pfwg-ingress*" so Docker
    # libnetwork preserves the ingress bridge as the published-port target across restarts.
    return "pfwg-rt-" + suffix[:10], "pfw" + suffix[:12]


def validate_authority(value: Any, *, default_port: int = 18443) -> str:
    if not isinstance(value, str) or not value or len(value) > 260:
        raise DeploymentKitError("Route authority must be a host with an optional port.")
    if any(character in value for character in "/\\@?# \t\r\n"):
        raise DeploymentKitError("Route authority cannot contain URL or whitespace syntax.")
    if value.startswith("[") or value.count(":") > 1:
        raise DeploymentKitError("IPv6 authorities are not supported for managed workstation routes.")
    host, separator, raw_port = value.partition(":")
    host = host.lower()
    if (
        not host
        or host.endswith(".")
        or len(host) > 253
        or any(not SLUG.fullmatch(label) for label in host.split("."))
    ):
        raise DeploymentKitError("Route authority hostname is invalid.")
    port = default_port
    if separator:
        if not raw_port.isascii() or not raw_port.isdecimal():
            raise DeploymentKitError("Route authority port must be a decimal TCP port.")
        port = int(raw_port)
    if not 1 <= port <= 65535:
        raise DeploymentKitError("Route authority port is outside the TCP port range.")
    return f"{host}:{port}"


def authority_hostname(authority: str) -> str:
    return validate_authority(authority).rsplit(":", 1)[0]


def validate_peer_ip(raw: Any) -> str:
    if not isinstance(raw, str):
        raise DeploymentKitError("Managed proxy address is not an IPv4 string.")
    try:
        address = ipaddress.IPv4Address(raw)
    except ipaddress.AddressValueError as error:
        raise DeploymentKitError("Managed proxy address is invalid.") from error
    if (
        not address.is_private
        or address.is_unspecified
        or address.is_loopback
        or address.is_multicast
        or address.is_link_local
    ):
        raise DeploymentKitError("Managed proxy address is not a suitable private-network peer.")
    return str(address)


def peer_identity(
    *,
    container_name: str,
    container_id: str,
    image: str,
    network_name: str,
    network_id: str,
    peer_ip: str,
) -> dict[str, str]:
    if not all(isinstance(item, str) and item for item in (
        container_name, container_id, image, network_name, network_id,
    )):
        raise DeploymentKitError("Managed proxy identity is incomplete.")
    if not re.fullmatch(r"[0-9a-f]{64}", container_id) or not re.fullmatch(
        r"[0-9a-f]{64}", network_id
    ):
        raise DeploymentKitError("Managed proxy identity must use full Docker identifiers.")
    return {
        "containerName": container_name,
        "containerId": container_id,
        "containerImage": image,
        "networkName": network_name,
        "networkId": network_id,
        "peerIp": validate_peer_ip(peer_ip),
    }


def route_subnet_geometry(value: Any) -> dict[str, str]:
    try:
        network = ipaddress.IPv4Network(value, strict=True)
    except (TypeError, ValueError) as error:
        raise DeploymentKitError("Managed backend bridge must use an exact IPv4 /29.") from error
    if network.prefixlen != 29 or not any(network.subnet_of(pool) for pool in _PRIVATE_V4):
        raise DeploymentKitError("Managed backend bridge must be a private IPv4 /29.")
    return {
        "subnet": str(network),
        "gateway": str(network.network_address + 1),
        "proxyIp": str(network.network_address + 2),
        "appIp": str(network.network_address + 3),
        "ipRange": f"{network.network_address + 4}/31",
    }


def validate_gateway_route(route: Any) -> dict[str, Any]:
    required = {
        "ownerRepo", "appSlug", "environment", "instance", "slotKey", "authority",
        "subnet", "gatewayIp", "proxyIp", "appIp", "ipRange", "networkName",
        "bridgeName", "appPort",
    }
    if not isinstance(route, dict) or not required <= set(route):
        raise DeploymentKitError("Managed gateway route is incomplete.")
    if set(route) != required:
        raise DeploymentKitError("Managed gateway route contains unrecognized fields.")
    identity = application_identity(
        route["ownerRepo"], route["appSlug"], route["environment"], route["instance"]
    )
    if route["slotKey"] != identity["slotKey"]:
        raise DeploymentKitError("Managed route slotKey does not match repository-bound identity.")
    authority = validate_authority(route["authority"])
    if authority.rsplit(":", 1)[1] != "18443":
        raise DeploymentKitError("Managed workstation route authority must use port 18443.")
    network_name, bridge_name = backend_network_names(identity["slotKey"])
    if route["networkName"] != network_name or route["bridgeName"] != bridge_name:
        raise DeploymentKitError("Managed route network names are not identity-derived.")
    geometry = route_subnet_geometry(route["subnet"])
    if any(route.get(key) != geometry[field] for key, field in (
        ("gatewayIp", "gateway"), ("proxyIp", "proxyIp"), ("appIp", "appIp"),
        ("ipRange", "ipRange"),
    )):
        raise DeploymentKitError("Managed route bridge geometry is not canonical.")
    if (
        not isinstance(route["networkName"], str)
        or not RESOURCE.fullmatch(route["networkName"])
        or not isinstance(route["bridgeName"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,14}", route["bridgeName"])
        or type(route["appPort"]) is not int
        or not 1 <= route["appPort"] <= 65535
    ):
        raise DeploymentKitError("Managed route network or application port is invalid.")
    return {
        **route,
        **identity,
        "authority": authority,
        "subnet": geometry["subnet"],
        "gatewayIp": geometry["gateway"],
        "proxyIp": geometry["proxyIp"],
        "appIp": geometry["appIp"],
        "ipRange": geometry["ipRange"],
    }


def validate_unique_routes(routes: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [validate_gateway_route(route) for route in routes]
    slots: set[str] = set()
    authorities: set[str] = set()
    subnets: list[ipaddress.IPv4Network] = []
    network_names: set[str] = set()
    for route in normalized:
        slot = route["slotKey"]
        authority = route["authority"]
        network = ipaddress.IPv4Network(route["subnet"])
        if slot in slots:
            raise DeploymentKitError("A gateway slotKey is already owned.")
        if authority in authorities:
            raise DeploymentKitError("A gateway host:port authority is already owned.")
        if route["networkName"] in network_names:
            raise DeploymentKitError("A gateway backend network name is already owned.")
        if any(network.overlaps(existing) for existing in subnets):
            raise DeploymentKitError("Gateway backend subnets overlap.")
        slots.add(slot)
        authorities.add(authority)
        network_names.add(route["networkName"])
        subnets.append(network)
    return sorted(normalized, key=lambda route: route["slotKey"])


def _networks_from_json(value: Any) -> list[ipaddress.IPv4Network]:
    found: list[ipaddress.IPv4Network] = []

    def visit(item: Any, key: str = "") -> None:
        if isinstance(item, dict):
            for name, child in item.items():
                lowered = str(name).lower()
                if lowered in {"subnet", "destinationprefix", "cidr", "prefix"}:
                    try:
                        found.append(ipaddress.IPv4Network(child, strict=False))
                    except (TypeError, ValueError):
                        pass
                elif lowered in {"dst", "destination", "route"}:
                    _networks_from_route(child, found)
                visit(child, lowered)
        elif isinstance(item, list):
            for child in item:
                visit(child, key)

    visit(value)
    return found


def _networks_from_route(value: Any, found: list[ipaddress.IPv4Network]) -> None:
    if not isinstance(value, str) or value in {"default", "0.0.0.0/0"}:
        return
    try:
        found.append(ipaddress.IPv4Network(value, strict=False))
    except ValueError:
        return


def parse_ipv4_route_table(value: Any) -> list[ipaddress.IPv4Network]:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("IPv4 route table JSON is malformed.") from error
    if isinstance(value, (dict, list)):
        return _networks_from_json(value)
    if not isinstance(value, str):
        raise DeploymentKitError("IPv4 route table observation is malformed.")
    found: list[ipaddress.IPv4Network] = []
    for line in value.splitlines():
        fields = line.split()
        if not fields:
            continue
        for field in fields[:2]:
            _networks_from_route(field, found)
    return found


def parse_ipv4_address_table(value: Any) -> list[ipaddress.IPv4Network]:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("IPv4 address table JSON is malformed.") from error
    if isinstance(value, (dict, list)):
        found = _networks_from_json(value)

        def visit(item: Any) -> None:
            if isinstance(item, dict):
                address_info = item.get("addr_info")
                if isinstance(address_info, list):
                    for address in address_info:
                        if not isinstance(address, dict):
                            continue
                        local = address.get("local")
                        prefix = address.get("prefixlen")
                        try:
                            interface = ipaddress.ip_interface(f"{local}/{prefix}")
                        except (TypeError, ValueError):
                            continue
                        if isinstance(interface.ip, ipaddress.IPv4Address):
                            found.append(interface.network)
                for child in item.values():
                    visit(child)
            elif isinstance(item, list):
                for child in item:
                    visit(child)

        visit(value)
        return found
    if not isinstance(value, str):
        raise DeploymentKitError("IPv4 address table observation is malformed.")
    found: list[ipaddress.IPv4Network] = []
    for line in value.splitlines():
        for token in line.split():
            if "/" not in token:
                continue
            try:
                network = ipaddress.ip_interface(token)
            except ValueError:
                continue
            if isinstance(network.ip, ipaddress.IPv4Address):
                found.append(network.network)
    return found


def parse_docker_network_subnets(value: Any) -> list[ipaddress.IPv4Network]:
    try:
        networks = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError as error:
        raise DeploymentKitError("Docker network IPAM observation is malformed.") from error
    if isinstance(networks, dict):
        networks = [networks]
    if not isinstance(networks, list):
        raise DeploymentKitError("Docker network IPAM observation is malformed.")
    found: list[ipaddress.IPv4Network] = []
    for network in networks:
        ipam = network.get("IPAM", {}) if isinstance(network, dict) else {}
        configs = ipam.get("Config", []) if isinstance(ipam, dict) else []
        if configs is None:
            configs = []
        if not isinstance(configs, list):
            raise DeploymentKitError("Docker network IPAM configuration is malformed.")
        for config in configs:
            if not isinstance(config, dict) or not config.get("Subnet"):
                continue
            try:
                parsed = ipaddress.ip_network(config["Subnet"], strict=False)
            except (TypeError, ValueError) as error:
                raise DeploymentKitError("Docker network subnet is malformed.") from error
            if isinstance(parsed, ipaddress.IPv4Network):
                found.append(parsed)
    return found


def parse_route_registry_subnets(paths: Iterable[Any]) -> list[ipaddress.IPv4Network]:
    found: list[ipaddress.IPv4Network] = []
    for path in paths:
        try:
            import os
            import stat

            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            info = os.fstat(descriptor)
            named = os.stat(path, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or info.st_size > 1024 * 1024
            ):
                os.close(descriptor)
                raise DeploymentKitError("A route registry entry is not a safe regular file.")
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                value = json.load(stream)
        except DeploymentKitError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise DeploymentKitError("A route registry entry cannot be safely inspected.") from error
        found.extend(_networks_from_json(value))
    return found


def select_subnet(
    identity: str,
    occupied: Iterable[Any],
    *,
    pools: Iterable[Any] = _DEFAULT_POOLS,
) -> ipaddress.IPv4Network:
    occupied_networks: list[ipaddress.IPv4Network] = []
    for item in occupied:
        try:
            parsed = ipaddress.ip_network(item, strict=False) if isinstance(item, str) else item
        except ValueError as error:
            raise DeploymentKitError("An observed IPv4 route or subnet is malformed.") from error
        if isinstance(parsed, ipaddress.IPv4Network):
            occupied_networks.append(parsed)
    start = int.from_bytes(hashlib.sha256(identity.encode("utf-8")).digest()[:8], "big")
    for pool_value in pools:
        try:
            pool = ipaddress.IPv4Network(pool_value, strict=True)
        except (TypeError, ValueError) as error:
            raise DeploymentKitError("Subnet allocation pool is invalid.") from error
        if pool.prefixlen > 29 or not any(pool.subnet_of(private) for private in _PRIVATE_V4):
            raise DeploymentKitError("Subnet allocation pool must be private and contain /29s.")
        candidates = list(pool.subnets(new_prefix=29))
        if not candidates:
            continue
        offset = start % len(candidates)
        for index in range(len(candidates)):
            candidate = candidates[(offset + index) % len(candidates)]
            if not any(candidate.overlaps(item) for item in occupied_networks):
                return candidate
    raise DeploymentKitError("No non-overlapping private /29 is available.")


def render_proxy_compose(base: str, bindings: Iterable[dict[str, Any]]) -> str:
    """Render the unchanged hybrid Compose extension contract."""
    if not bindings:
        return base
    ordered = sorted(bindings, key=lambda item: item["networkName"])
    original = "    networks:\n      - " + NETWORK_NAME + "\n"
    if base.count(original) != 1 or not base.endswith("\n  " + NETWORK_NAME + ":\n    external: true\n"):
        raise DeploymentKitError("Unexpected shared proxy Compose template.")
    service_networks = "    networks:\n      " + NETWORK_NAME + ": {}\n"
    definitions = ""
    for binding in ordered:
        network = binding["networkName"]
        if not isinstance(network, str) or not RESOURCE.fullmatch(network):
            raise DeploymentKitError("Managed proxy network name is invalid.")
        try:
            address = ipaddress.IPv4Address(binding["proxyIp"])
            subnet = ipaddress.IPv4Network(binding["subnet"])
        except (KeyError, TypeError, ValueError) as error:
            raise DeploymentKitError("Managed proxy attachment is invalid.") from error
        if address not in subnet or address in (subnet.network_address, subnet.broadcast_address):
            raise DeploymentKitError("Managed proxy address is outside its subnet.")
        service_networks += f"      {network}:\n        ipv4_address: {address}\n"
        definitions += f"  {network}:\n    external: true\n    name: {network}\n"
    return base.replace(original, service_networks) + definitions


def render_gateway_compose(
    routes: Iterable[dict[str, Any]],
    *,
    ingress_network: str,
    ingress_subnet: str,
    root: str,
) -> str:
    checked = validate_unique_routes(routes)
    ingress = route_subnet_geometry(ingress_subnet)
    if not RESOURCE.fullmatch(ingress_network):
        raise DeploymentKitError("Gateway ingress network name is invalid.")
    if not isinstance(root, str) or not root.startswith("/") or "\n" in root:
        raise DeploymentKitError("Gateway state root must be an absolute path.")
    networks = (
        f"  {ingress_network}:\n"
        "    external: true\n"
        f"    name: {ingress_network}\n"
    )
    service_networks = (
        f"      {ingress_network}:\n"
        f"        ipv4_address: {ingress['proxyIp']}\n"
        "        gw_priority: 100\n"
    )
    for route in checked:
        name = route["networkName"]
        networks += f"  {name}:\n    external: true\n    name: {name}\n"
        service_networks += (
            f"      {name}:\n"
            f"        ipv4_address: {route['proxyIp']}\n"
        )
    return (
        "services:\n"
        "  gateway:\n"
        f"    image: {CADDY_IMAGE}\n"
        f"    container_name: {WORKSTATION_GATEWAY_CONTAINER}\n"
        "    labels:\n"
        "      com.project-forge.workstation-gateway: owned\n"
        "    restart: unless-stopped\n"
        "    ports:\n"
        '      - "127.0.0.1:18443:8443"\n'
        "    volumes:\n"
        f"      - {json.dumps(root.replace('$', '$$') + '/Caddyfile:/etc/caddy/Caddyfile:ro')}\n"
        "      - project-forge-workstation-gateway-data:/data\n"
        "      - project-forge-workstation-gateway-config:/config\n"
        "    networks:\n"
        + service_networks
        + "    security_opt:\n"
        '      - no-new-privileges:true\n'
        "    cap_drop:\n"
        "      - ALL\n"
        "    logging:\n"
        "      driver: json-file\n"
        "      options:\n"
        '        max-size: "10m"\n'
        '        max-file: "3"\n'
        "networks:\n"
        + networks
        + "volumes:\n"
        "  project-forge-workstation-gateway-data:\n"
        "    name: project-forge-workstation-gateway-data\n"
        "    external: true\n"
        "  project-forge-workstation-gateway-config:\n"
        "    name: project-forge-workstation-gateway-config\n"
        "    external: true\n"
    )


def render_workstation_caddyfile(
    routes: Iterable[dict[str, Any]],
    *,
    bind_address: str | None = None,
) -> str:
    checked = validate_unique_routes(routes)
    if bind_address is not None:
        bind_address = validate_peer_ip(bind_address)
    lines = [
        "{",
        "    admin 127.0.0.1:2019",
        "    auto_https disable_redirects",
        "    skip_install_trust",
        "}",
        "",
    ]
    for route in checked:
        host = authority_hostname(route["authority"])
        matcher = "pf_slot_" + route["slotKey"].replace("-", "_")
        authority = json.dumps(route["authority"])
        lines.extend((
            f"https://{host}:8443 {{",
            *([f"    bind {bind_address}"] if bind_address else []),
            "    tls internal",
            f"    @{matcher} expression `{{http.request.hostport}} == {authority}`",
            f"    handle @{matcher} {{",
            "        request_header -X-Forwarded-*",
            "        request_header -X-Real-IP",
            "        request_header -Forwarded",
            "        request_header -True-Client-IP",
            "        request_header -CF-Connecting-IP",
            "        request_header -CF-Visitor",
            f"        reverse_proxy {route['appIp']}:{route['appPort']} {{",
            f"            header_up Host {route['authority']}",
            f"            header_up X-Forwarded-Host {route['authority']}",
            "            header_up X-Forwarded-Proto https",
            "            header_up X-Forwarded-For {http.request.remote.host}",
            "            header_up X-Real-IP {http.request.remote.host}",
            "            header_up -Forwarded",
            "            header_up -True-Client-IP",
            "            header_up -CF-Connecting-IP",
            "            header_up -CF-Visitor",
            "        }",
            "    }",
            "    respond 404",
            "}",
            "",
        ))
    lines.extend((
        "https://:8443 {",
        *([f"    bind {bind_address}"] if bind_address else []),
        "    tls internal",
        "    respond 404",
        "}",
        "",
    ))
    return "\n".join(lines)


def _forbid_on_demand(value: Any) -> None:
    if isinstance(value, dict):
        if any("on_demand" in str(key).lower() for key in value):
            raise DeploymentKitError("On-demand TLS is forbidden for managed workstation routes.")
        for child in value.values():
            _forbid_on_demand(child)
    elif isinstance(value, list):
        for child in value:
            _forbid_on_demand(child)


def _require_internal_tls_and_no_wildcards(value: Any) -> bool:
    has_internal_issuer = False

    def visit(item: Any) -> None:
        nonlocal has_internal_issuer
        if isinstance(item, dict):
            if item.get("module") == "internal":
                has_internal_issuer = True
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str) and item.startswith("*."):
            raise DeploymentKitError("Wildcard TLS identities are forbidden.")

    visit(value)
    if not has_internal_issuer:
        raise DeploymentKitError("Caddy must use its explicit internal TLS issuer.")
    return has_internal_issuer


def verify_caddy_json_parity(
    adapted: Any,
    live: Any,
    routes: Iterable[dict[str, Any]] = (),
    *,
    expected_authorities: Iterable[str] | None = None,
    expected_listener: str | None = None,
) -> dict[str, Any]:
    checked = validate_unique_routes(routes) if expected_authorities is None else []
    if isinstance(adapted, str):
        try:
            adapted = json.loads(adapted)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("Adapted Caddy configuration is invalid JSON.") from error
    if isinstance(live, str):
        try:
            live = json.loads(live)
        except json.JSONDecodeError as error:
            raise DeploymentKitError("Live Caddy configuration is invalid JSON.") from error
    if not isinstance(adapted, dict) or not isinstance(live, dict):
        raise DeploymentKitError("Caddy configuration must be a JSON object.")
    _forbid_on_demand(adapted)
    _forbid_on_demand(live)
    _require_internal_tls_and_no_wildcards(adapted)
    _require_internal_tls_and_no_wildcards(live)
    if canonical_json(adapted) != canonical_json(live):
        raise DeploymentKitError("Adapted and live Caddy configuration differ.")
    authorities = (
        [route["authority"] for route in checked]
        if expected_authorities is None
        else [validate_authority(authority) for authority in expected_authorities]
    )
    expected = {authority_hostname(authority) for authority in authorities}
    if len(expected) != len(authorities):
        raise DeploymentKitError("Caddy route inventory contains duplicate hostnames.")
    observed: set[str] = set()
    server_listeners: set[str] = set()
    expressions: set[str] = set()
    catchall_found = False

    def inspect(value: Any) -> None:
        nonlocal catchall_found
        if isinstance(value, dict):
            if isinstance(value.get("listen"), list):
                server_listeners.update(item for item in value["listen"] if isinstance(item, str))
            expression = value.get("expression")
            if isinstance(expression, dict) and isinstance(expression.get("expr"), str):
                expressions.add(expression["expr"])
            elif isinstance(expression, str):
                expressions.add(expression)
            matcher = value.get("match")
            if isinstance(matcher, list):
                for condition in matcher:
                    if not isinstance(condition, dict):
                        continue
                    hosts = condition.get("host")
                    if isinstance(hosts, list):
                        for host in hosts:
                            if not isinstance(host, str) or "*" in host:
                                raise DeploymentKitError("Caddy route contains a wildcard or invalid host.")
                            canonical = host.lower()
                            if canonical in observed:
                                raise DeploymentKitError("Caddy contains duplicate managed host routes.")
                            observed.add(canonical)
            for child in value.values():
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    def is_default_deny_handlers(handlers: Any) -> bool:
        if not isinstance(handlers, list) or len(handlers) != 1:
            return False
        handler = handlers[0]
        if not isinstance(handler, dict):
            return False
        if handler.get("handler") == "static_response":
            return handler.get("status_code") == 404
        if handler.get("handler") != "subroute":
            return False
        nested_routes = handler.get("routes")
        return (
            isinstance(nested_routes, list)
            and bool(nested_routes)
            and all(
                isinstance(route, dict)
                and not route.get("match")
                and is_default_deny_handlers(route.get("handle"))
                for route in nested_routes
            )
        )

    inspect(live)
    servers = live.get("apps", {}).get("http", {}).get("servers", {})
    if isinstance(servers, dict):
        for server in servers.values():
            routes_for_server = server.get("routes", []) if isinstance(server, dict) else []
            if not routes_for_server or not isinstance(routes_for_server, list):
                continue
            terminal = routes_for_server[-1]
            handlers = terminal.get("handle", []) if isinstance(terminal, dict) else []
            if (
                not terminal.get("match")
                and terminal.get("terminal") is True
                and is_default_deny_handlers(handlers)
            ):
                catchall_found = True
    if observed != expected:
        raise DeploymentKitError("Live Caddy host matchers differ from the owned route inventory.")
    for authority in authorities:
        expected_expression = f'{{http.request.hostport}} == {json.dumps(authority)}'
        if expected_expression not in expressions:
            raise DeploymentKitError("Live Caddy route does not enforce exact host:port authority.")
    if expected_listener is None:
        if not any(listener == ":8443" or listener.endswith(":8443") for listener in server_listeners):
            raise DeploymentKitError("Live Caddy server is not bound to the gateway TLS listener.")
    else:
        listener = validate_peer_ip(expected_listener) + ":8443"
        if server_listeners != {listener}:
            raise DeploymentKitError("Live Caddy listener is not confined to the gateway ingress bridge.")
    if not catchall_found:
        raise DeploymentKitError("Live Caddy configuration lacks the default-deny 404 handler.")
    return {
        "adaptedMatchesLive": True,
        "allowedHostnames": sorted(observed),
        "onDemandTls": False,
        "defaultDeny": True,
    }


def render_hybrid_public_route(
    binding: dict[str, Any],
    phase: str,
    *,
    normalize: Callable[[dict[str, Any]], dict[str, Any]],
) -> str:
    """Render the existing hybrid route without changing its wire contract."""
    b = normalize(binding)
    if phase not in ("CLOSED", "CAPTURE", "SERVE"):
        raise DeploymentKitError("Explicit hybrid public phase required.")
    host = b["publicHostname"]
    matcher = "@pf_hybrid_" + hashlib.sha256(
        legacy_slot(b).encode("ascii")
    ).hexdigest()[:20]
    tick = chr(96)
    text = (
        matcher + " expression " + tick + "{http.request.hostport} == "
        + json.dumps(host) + tick + "\nhandle " + matcher + " {\n    route {\n"
        '        header Cache-Control "no-store"\n'
    )
    if phase == "CLOSED":
        return text + "        respond 404\n    }\n}\n"

    from .remote_auth_public import IP_PATTERN

    client = "{http.request.header.CF-Connecting-IP}"
    visitor = json.dumps('{"scheme":"https"}').replace("{", r"\u007b").replace("}", r"\u007d")
    secure = (
        '{http.request.header.X-Forwarded-Proto} == "https" && '
        '{http.request.header.CF-Visitor} == ' + visitor + " && "
        + client + ".matches(" + json.dumps(IP_PATTERN) + ") && "
        + client + ' != "0.0.0.0" && !' + client + '.matches("^[:0]+$")'
    )
    if phase == "CAPTURE":
        secure += (
            ' && (({http.request.method} == "GET" && '
            '{http.request.uri} in ["/health", "/local-admin"]) || '
            '({http.request.method} == "POST" && '
            '{http.request.uri} in ["/api/auth/local-admin", "/signin-pf-google"]))'
        )
    else:
        text += (
            "        @enrollment path /local-admin /local-admin/* "
            "/api/auth/local-admin /api/auth/local-admin/* /oidc /oidc/*\n"
            "        respond @enrollment 404\n"
        )
    text += "        @admitted expression " + tick + secure + tick + "\n"
    text += (
        "        handle @admitted {\n"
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
        "}\n"
    )
    return text
