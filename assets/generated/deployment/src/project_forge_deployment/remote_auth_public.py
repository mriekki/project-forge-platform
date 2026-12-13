"""Protected public ingress identity and Caddy contract.

No provider or Docker writes here. The protected lifecycle driver must establish
owner/host custody and a durable intent before performing any effect.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any
from urllib.parse import urlsplit

from .box_platform_assets import PLATFORM_ROOT, NETWORK_NAME, CLOUDFLARED_IMAGE as CONNECTOR_IMAGE
from .errors import DeploymentKitError
from .remote_auth_state import _canonical_origin, _safe_owner, _safe_slug, _safe_sha

PROXY_SOCKET_ROOT = "/run/pf-origin"
CONNECTOR_SOCKET_ROOT = "/run/project-forge-origin"
SOCKET_NAME = "origin.sock"
CONNECTOR_UID = 65532
CONNECTOR_GID = 65532
UNIX_LISTEN = "unix//run/pf-origin/origin.sock|0222"
ADMIN_ADDRESS = "127.0.0.1:2019"
_PRIVATE_GLOBAL = "{\n  auto_https disable_redirects\n}\n"
_CLOSED_GLOBAL = "{\n  auto_https disable_redirects\n  admin 127.0.0.1:2019\n  persist_config off\n}\n"
_RESOURCE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,127}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DeploymentKitError(message)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ProtectedPublicPlan:
    """Immutable opt-in identity. Not an admission or route-write receipt."""

    owner_repo: str
    app_slug: str
    environment: str
    scope: str
    public_origin: str
    connector_id: str
    connector_image_id: str
    connector_config_sha256: str

    def __post_init__(self) -> None:
        _safe_owner(self.owner_repo)
        for field in ("app_slug", "environment", "scope"):
            _safe_slug(getattr(self, field), field)
        _canonical_origin(self.public_origin)
        require(urlsplit(self.public_origin).port is None,
                "Protected public ingress requires the exact default-port HTTPS origin.")
        for value in (self.connector_id, self.connector_image_id, self.connector_config_sha256):
            _safe_sha(value, "protected connector identity")
        for path in (self.socket_path, self.connector_socket_path,
                     Path(PROXY_SOCKET_ROOT) / SOCKET_NAME):
            require(len(os.fsencode(path)) < 108,
                    "Protected public Unix socket exceeds the platform path limit.")

    @property
    def authority(self) -> str:
        return urlsplit(self.public_origin).netloc

    @property
    def route_identity_sha256(self) -> str:
        return digest({"ownerRepo": self.owner_repo, "appSlug": self.app_slug,
                       "environment": self.environment, "scope": self.scope,
                       "publicOrigin": self.public_origin})

    @property
    def child_name(self) -> str:
        return "p-" + self.route_identity_sha256[:24]

    @property
    def scope_root(self) -> Path:
        return Path(PLATFORM_ROOT) / "proxy/data/authenticated" / self.scope

    @property
    def socket_root(self) -> Path:
        return self.scope_root / self.child_name

    @property
    def socket_path(self) -> Path:
        return self.socket_root / SOCKET_NAME

    @property
    def connector_socket_path(self) -> Path:
        return Path(CONNECTOR_SOCKET_ROOT) / self.child_name / SOCKET_NAME

    @property
    def service(self) -> str:
        return "unix:" + str(self.connector_socket_path)

    def as_payload(self) -> dict[str, str]:
        return {"ownerRepo": self.owner_repo, "appSlug": self.app_slug,
                "environment": self.environment, "scope": self.scope,
                "publicOrigin": self.public_origin, "connectorId": self.connector_id,
                "connectorImageId": self.connector_image_id,
                "connectorConfigSha256": self.connector_config_sha256}

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> ProtectedPublicPlan:
        keys = ("ownerRepo", "appSlug", "environment", "scope", "publicOrigin",
                "connectorId", "connectorImageId", "connectorConfigSha256")
        require(isinstance(value, dict) and set(value) == set(keys),
                "Exact protected public ingress plan required.")
        return cls(*(value[key] for key in keys))

    def verify_candidate(self, candidate: dict[str, Any]) -> None:
        require(all(candidate.get(key) == self.as_payload()[key]
                    for key in ("ownerRepo", "appSlug", "environment", "publicOrigin")),
                "Protected public route differs from the immutable Auth candidate.")


# Positive, anchored RE2 grammar verified with pinned Caddy in #267.
# Reject dotted IPv6 forms, zone IDs, lists and ambiguous IPv4 notation.
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_IPV4 = _OCTET + "(?:[.]" + _OCTET + "){3}"
_HEXTET = "[0-9A-Fa-f]{1,4}"


def _ip6_parts(count: int) -> str:
    return ":".join([_HEXTET] * count)


_IPV6 = "(?:" + "|".join(
    [_ip6_parts(8)] + [_ip6_parts(left) + "::" + _ip6_parts(right)
                      for left in range(8) for right in range(8 - left)]
) + ")"
IP_PATTERN = "^(?:" + _IPV4 + "|" + _IPV6 + ")$"


def closed_startup_config(private: bytes) -> bytes:
    """Add the internal admin endpoint only for an explicit fresh opt-in.

    The caller still owns the immutable private TLS config identity.
    """
    require(isinstance(private, bytes) and private.startswith(_PRIVATE_GLOBAL.encode())
            and private.count(_PRIVATE_GLOBAL.encode()) == 1,
            "Unexpected private Caddy startup configuration.")
    return _CLOSED_GLOBAL.encode() + private[len(_PRIVATE_GLOBAL.encode()):]


def public_serving_config(closed: bytes, plan: ProtectedPublicPlan, application: str) -> bytes:
    """Render the separately validated public delta, not a startup file.

    Only a verified committed enrolled serving transition may reload it.
    """
    require(isinstance(closed, bytes) and closed.startswith(_CLOSED_GLOBAL.encode())
            and closed.count(_CLOSED_GLOBAL.encode()) == 1
            and UNIX_LISTEN.encode() not in closed,
            "Exact private-closed startup configuration required.")
    require(isinstance(application, str) and _RESOURCE.fullmatch(application) is not None,
            "Invalid protected upstream name.")
    global_options = _CLOSED_GLOBAL[:-2] + (
        "  servers " + UNIX_LISTEN + " {\n    protocols h1\n  }\n}\n")
    client = "{http.request.header.CF-Connecting-IP}"
    expression = (
        "{http.request.hostport} == " + json.dumps(plan.authority) +
        " && " + client + ".matches(" + json.dumps(IP_PATTERN) + ")" +
        " && " + client + ' != "0.0.0.0" && !' + client + '.matches("^[:0]+$")'
    )
    text = global_options.encode() + closed[len(_CLOSED_GLOBAL.encode()):]
    # Use the same app-facing Caddy peer as the private listener. The distinct
    # public handler must never serve capture or synthetic-provider endpoints.
    return text + ("""
http://:19079 {
    bind """ + UNIX_LISTEN + """
    route {
        @capture path /local-admin /local-admin/* /api/auth/local-admin /api/auth/local-admin/* /oidc /oidc/*
        respond @capture 404
        @admitted expression """ + chr(96) + expression + chr(96) + """
        handle @admitted {
            request_header -X-Forwarded-*
            request_header -X-Real-IP
            reverse_proxy """ + application + """:8080 {
                header_up Host """ + plan.authority + """
                header_up X-Forwarded-Host """ + plan.authority + """
                header_up X-Forwarded-Proto https
                header_up X-Forwarded-For """ + client + """
                header_up X-Real-IP """ + client + """
                header_up -Forwarded
                header_up -True-Client-IP
                header_up -CF-Visitor
                header_up -CF-Connecting-IP
            }
        }
        respond 403
    }
}
""").encode("utf-8")


def verify_config_delta(closed: dict, expected: dict, live: dict) -> None:
    """Verify adapted and observed configurations, not merely reload status."""
    require(expected == live, "Live public Caddy configuration differs from the reviewed adaptation.")
    try:
        old = closed["apps"]["http"]["servers"]
        new = live["apps"]["http"]["servers"]
        require(isinstance(old, dict) and isinstance(new, dict) and bool(old),
                "Missing reviewed private Caddy servers.")
        require(all("unix" not in address for server in old.values() for address in server["listen"]),
                "Private startup includes an unexpected Unix listener.")
        public = [server for server in new.values()
                  if any("unix" in address for address in server["listen"])]
        require(len(public) == 1 and len(new) == len(old) + 1,
                "Unexpected public Caddy server count.")
        require(public[0]["listen"] == [UNIX_LISTEN] and public[0]["protocols"] == ["h1"],
                "Unexpected public listener address or protocol.")
        retained = [server for server in new.values()
                    if not any("unix" in address for address in server["listen"])]
        require(sorted(digest(server) for server in retained) ==
                sorted(digest(server) for server in old.values()),
                "Private Caddy servers changed during public activation.")
        def remainder(config):
            result = json.loads(json.dumps(config))
            del result["apps"]["http"]["servers"]
            return result
        require(remainder(closed) == remainder(live),
                "Caddy configuration outside the selected server changed.")
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise DeploymentKitError("Malformed adapted Caddy configuration.") from exc


def inode_identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_uid}:{info.st_gid}:{stat.S_IMODE(info.st_mode):o}"


def _check_directory(info: os.stat_result, uid: int, gid: int, mode: int) -> None:
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_gid == gid
            and stat.S_IMODE(info.st_mode) == mode,
            "Protected origin directory ownership or permissions changed.")


def observe_socket_custody(plan: ProtectedPublicPlan, *, require_socket: bool) -> dict[str, str]:
    """Read exact directory/socket identities without following aliases.

    Caller holds the ordered host/owner locks and verifies the full Docker
    mount inventory. This function cannot grant socket use or create a route.
    """
    try:
        require(os.path.realpath(plan.scope_root) == str(plan.scope_root),
                "Protected scope has a linked ancestor.")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        scope_fd = os.open(plan.scope_root, flags)
        try:
            scope_info = os.fstat(scope_fd)
            _check_directory(scope_info, CONNECTOR_UID, CONNECTOR_GID, 0o700)
            child_fd = os.open(plan.child_name, flags, dir_fd=scope_fd)
            try:
                child_info = os.fstat(child_fd)
                _check_directory(child_info, 0, CONNECTOR_GID, 0o710)
                entries = set(os.listdir(child_fd))
                require(entries == ({SOCKET_NAME} if require_socket else set()),
                        "Unexpected protected origin directory contents.")
                result = {"scopeRoot": inode_identity(scope_info),
                          "socketRoot": inode_identity(child_info)}
                if require_socket:
                    socket_info = os.stat(SOCKET_NAME, dir_fd=child_fd, follow_symlinks=False)
                    require(stat.S_ISSOCK(socket_info.st_mode) and socket_info.st_uid == 0
                            and socket_info.st_gid == 0 and stat.S_IMODE(socket_info.st_mode) == 0o222,
                            "Protected Unix socket identity or permissions changed.")
                    result["socket"] = inode_identity(socket_info)
                named_child = os.stat(plan.child_name, dir_fd=scope_fd, follow_symlinks=False)
                named_scope = os.stat(plan.scope_root, follow_symlinks=False)
                require(inode_identity(named_child) == result["socketRoot"]
                        and inode_identity(named_scope) == result["scopeRoot"]
                        and os.path.realpath(plan.scope_root) == str(plan.scope_root),
                        "Protected origin directory identity changed while observing.")
                return result
            finally:
                os.close(child_fd)
        finally:
            os.close(scope_fd)
    except OSError as exc:
        raise DeploymentKitError("Protected origin custody is unavailable.") from exc


def _path_identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _ancestors(path: Path) -> tuple[Path, ...]:
    return (path, *path.parents)


def _overlaps(source: Path, protected: Path) -> bool:
    """Detect a path overlap or a bind/symlink alias to an overlapping inode."""
    if source in _ancestors(protected) or protected in _ancestors(source):
        return True
    source_id, protected_id = _path_identity(source), _path_identity(protected)
    return (source_id == protected_id
            or any(source_id == _path_identity(parent) for parent in protected.parents)
            or any(protected_id == _path_identity(parent) for parent in source.parents))


def verify_mount_inventory(plan: ProtectedPublicPlan, containers: list[dict],
                           *, proxy_id: str | None, shared_caddy_id: str,
                           connector_running: bool = True) -> None:
    """Refuse unrelated overlapping binds/volumes, even on stopped containers.

    Caller supplies complete fresh Docker inspect results, independently verifies
    the connector fingerprint and shared platform Caddy identity, and holds
    platform/scope/app custody. No caller-provided arbitrary allowlist.
    """
    try:
        _safe_sha(shared_caddy_id, "shared Caddy identity")
        if proxy_id is not None:
            _safe_sha(proxy_id, "protected proxy identity")
        expected_ids = {plan.connector_id, shared_caddy_id}
        if proxy_id is not None:
            expected_ids.add(proxy_id)
        require(len(expected_ids) == (2 if proxy_id is None else 3),
                "Protected connector and proxy identities are aliased.")
        require(isinstance(containers, list), "Complete Docker mount inventory required.")
        seen = set()
        scope = plan.scope_root
        child = plan.socket_root
        # Before creation the child must not be a preexisting foreign path.
        # After creation callers separately bind its exact directory identity.
        child_exists = os.path.lexists(child)
        require(not child_exists or (child.is_dir() and not child.is_symlink()
                and os.path.realpath(child) == str(child)),
                "Protected socket directory is linked or unsafe.")
        for obj in containers:
            cid = obj["Id"]
            _safe_sha(cid, "Docker container identity")
            require(cid not in seen and isinstance(obj["Mounts"], list),
                    "Docker mount inventory is duplicated or malformed.")
            seen.add(cid)
            overlaps = []
            for mount in obj["Mounts"]:
                kind = mount["Type"]
                if kind == "tmpfs":
                    continue
                require(kind in ("bind", "volume") and isinstance(mount["Source"], str)
                        and mount["Source"].startswith("/") and type(mount["RW"]) is bool,
                        "Unrecognized Docker mount source.")
                source = Path(mount["Source"])
                resolved = source.resolve(strict=True)
                # A mount of another child is disjoint; a mount of the whole
                # scope or its ancestor is overlapping. If the new child is
                # absent, compare against its existing scope ancestors only.
                if child_exists:
                    overlap = _overlaps(resolved, child)
                    socket_path = plan.socket_path
                    if os.path.lexists(socket_path):
                        overlap = overlap or _overlaps(resolved, socket_path)
                else:
                    overlap = (resolved in _ancestors(scope)
                               or any(_path_identity(resolved) == _path_identity(parent)
                                      for parent in _ancestors(scope))
                               or resolved == child or child in resolved.parents)
                if overlap:
                    overlaps.append((kind, source, resolved, mount["Destination"], mount["RW"]))
            if cid == plan.connector_id:
                require(obj.get("Name") == "/project-forge-cloudflared-" + plan.scope
                        and obj.get("Image") == "sha256:" + plan.connector_image_id
                        and obj.get("Config", {}).get("User") in ("65532", "65532:65532")
                        and obj.get("State", {}).get("Running") is connector_running
                        and overlaps == [("bind", scope, scope, CONNECTOR_SOCKET_ROOT, False)],
                        "Protected connector identity or read-only scope mount changed.")
            elif cid == shared_caddy_id:
                shared_data = Path(PLATFORM_ROOT) / "proxy/data"
                require(obj.get("Name") == "/project-forge-caddy"
                        and overlaps == [("bind", shared_data, shared_data, "/data", True)],
                        "Shared Caddy origin mount changed.")
            elif cid == proxy_id:
                require(child_exists and overlaps == [("bind", child, child, PROXY_SOCKET_ROOT, True)],
                        "Protected proxy's dedicated writable socket mount changed.")
            else:
                require(not overlaps, "Unrelated container owns overlapping protected origin storage.")
        require(expected_ids <= seen, "Expected protected connector or proxy is missing.")
    except (OSError, RuntimeError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DeploymentKitError("Protected origin mount graph could not be verified.") from exc


def verify_connector_runtime_shape(plan: ProtectedPublicPlan, connector: dict, image: dict) -> None:
    """Check managed connector shape independently of its reviewed fingerprint.

    Token custody is metadata-only: never open or log its contents.
    Running state, image/CID/fingerprint and overlapping mounts are
    checked separately by the existing host verifier.
    """
    try:
        config, host, base = connector["Config"], connector["HostConfig"], image["Config"]
        entrypoint = base.get("Entrypoint")
        command = ["tunnel", "--no-autoupdate", "run", "--token-file", "/run/secrets/tunnel-token"]
        require(isinstance(entrypoint, list) and bool(entrypoint)
                and config.get("Entrypoint") == entrypoint and config.get("Cmd") == command
                and connector.get("Path") == entrypoint[0]
                and connector.get("Args") == entrypoint[1:] + command,
                "Managed connector executable or command differs.")
        require(config.get("User") in ("65532", "65532:65532")
                and config.get("User") == base.get("User")
                and config.get("Env") == base.get("Env")
                and config.get("WorkingDir") == base.get("WorkingDir")
                and config.get("Healthcheck") == base.get("Healthcheck")
                and not any(config.get(key) for key in ("Tty", "OpenStdin", "StdinOnce")),
                "Managed connector user or execution environment differs.")
        token = Path(PLATFORM_ROOT) / "ingress/cloudflare" / plan.scope / "tunnel-token"
        info = token.lstat()
        require(os.path.realpath(token) == str(token) and stat.S_ISREG(info.st_mode)
                and info.st_uid == 0 and info.st_gid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o444 and info.st_size > 0,
                "Managed connector token-file custody differs.")
        expected = {"/run/secrets/tunnel-token": token, CONNECTOR_SOCKET_ROOT: plan.scope_root}
        mounts = connector["Mounts"]
        require(isinstance(mounts, list) and len(mounts) == len(expected),
                "Managed connector mount inventory differs.")
        for mount in mounts:
            destination = mount["Destination"]
            require(destination in expected and mount["Type"] == "bind"
                    and mount["Source"] == str(expected[destination])
                    and os.path.realpath(mount["Source"]) == mount["Source"]
                    and mount["RW"] is False and mount.get("Propagation") == "rprivate",
                    "Managed connector bind identity differs.")
            del expected[destination]
        require(not expected, "Managed connector mount is missing.")
        networks = connector["NetworkSettings"]["Networks"]
        require(host.get("NetworkMode") == NETWORK_NAME and set(networks) == {NETWORK_NAME},
                "Managed connector network configuration differs.")
        require(host.get("Privileged") is False and host.get("ReadonlyRootfs") is False
                and host.get("AutoRemove") is False and host.get("PublishAllPorts") is False
                and host.get("RestartPolicy", {}).get("Name") == "unless-stopped"
                and host.get("RestartPolicy", {}).get("MaximumRetryCount") == 0
                and host.get("Runtime") == "runc"
                and host.get("PidMode") in ("", None)
                and host.get("IpcMode") in ("private", "")
                and host.get("UTSMode") in ("", None)
                and host.get("UsernsMode") in ("", None)
                and host.get("CgroupnsMode") in ("private", "", None)
                and not any(host.get(key) for key in (
                    "CapAdd", "CapDrop", "SecurityOpt", "GroupAdd", "Devices",
                    "DeviceRequests", "DeviceCgroupRules", "VolumesFrom", "Tmpfs",
                    "PortBindings", "Sysctls", "ExtraHosts", "Links", "Dns",
                    "DnsOptions", "DnsSearch", "Init")),
                "Managed connector namespace or security posture differs.")
    except (OSError, RuntimeError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DeploymentKitError("Managed authenticated connector runtime could not be verified.") from exc


def verify_connector_network(connector: dict, network_id: str) -> None:
    """A configured network name alone is not a live attachment."""
    try:
        _safe_sha(network_id, "managed connector network identity")
        networks = connector["NetworkSettings"]["Networks"]
        require(connector["State"]["Running"] is True
                and connector["HostConfig"].get("NetworkMode") == NETWORK_NAME
                and set(networks) == {NETWORK_NAME}
                and networks[NETWORK_NAME].get("NetworkID") == network_id,
                "Managed connector live network attachment differs.")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DeploymentKitError("Managed connector live network attachment could not be verified.") from exc


def verify_connector_runtime(plan: ProtectedPublicPlan, connector: dict, image: dict,
                             network_id: str) -> None:
    verify_connector_runtime_shape(plan, connector, image)
    verify_connector_network(connector, network_id)


def create_socket_root(plan: ProtectedPublicPlan) -> dict[str, str]:
    """Create only the deterministic fresh child under existing scope custody.

    INTERNAL: call only after the existing owner intent and scope exclusion
    are durable, and connector/mount checks have passed. Never adopt or reuse
    an existing child. A partial write is retained for explicit recovery.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        require(os.path.realpath(plan.scope_root) == str(plan.scope_root),
                "Protected scope has a linked ancestor.")
        scope_fd = os.open(plan.scope_root, flags)
        try:
            scope_info = os.fstat(scope_fd)
            _check_directory(scope_info, CONNECTOR_UID, CONNECTOR_GID, 0o700)
            # Start root-private before setting the selected traversal mode.
            os.mkdir(plan.child_name, mode=0o700, dir_fd=scope_fd)
            child_fd = os.open(plan.child_name, flags, dir_fd=scope_fd)
            try:
                _check_directory(os.fstat(child_fd), 0, 0, 0o700)
                os.fchown(child_fd, 0, CONNECTOR_GID)
                os.fchmod(child_fd, 0o710)
                os.fsync(child_fd)
                os.fsync(scope_fd)
                recorded = {"scopeRoot": inode_identity(scope_info),
                            "socketRoot": inode_identity(os.fstat(child_fd))}
                require(observe_socket_custody(plan, require_socket=False) == recorded,
                        "Fresh protected origin directory identity changed.")
                return recorded
            finally:
                os.close(child_fd)
        finally:
            os.close(scope_fd)
    except OSError as exc:
        raise DeploymentKitError("Fresh protected origin directory could not be created; retain intent.") from exc


# The existing owner state owns the one public binding and one outstanding
# intent. These shapes are bounded, private, and never authorization receipts.
PUBLIC_ACTIONS = ("public-activate", "public-reactivate", "public-remove")
PUBLIC_STEPS = {
    "public-activate": ("ruleAttempt", "ruleVerified", "dnsAttempt", "dnsVerified",
                        "reloadIntent", "reloadVerified"),
    "public-reactivate": ("providerVerified", "reloadIntent", "reloadVerified"),
    "public-remove": ("closedVerified", "ruleAttempt", "ruleVerified",
                      "dnsAttempt", "dnsVerified"),
}
_ID32 = re.compile(r"[0-9a-f]{32}")
_TUNNEL_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_INODE = re.compile(r"[0-9]+:[0-9]+:[0-9]+:[0-9]+:[0-7]{3,4}")


def new_public_record(plan: ProtectedPublicPlan) -> dict:
    return {"plan": plan.as_payload(), "routeIdentitySha256": plan.route_identity_sha256,
            "directoryIdentity": None, "binding": None, "exposure": "unconfigured",
            "openConfigSha256": None, "socketIdentity": None}


def validate_provider_binding(binding: dict) -> None:
    require(isinstance(binding, dict) and set(binding) == {
        "accountId", "zoneId", "tunnelId", "ruleSha256", "dnsRecordId", "dnsRecordSha256"
    }, "Invalid protected provider binding.")
    for key in ("accountId", "zoneId", "dnsRecordId"):
        require(isinstance(binding[key], str) and _ID32.fullmatch(binding[key]) is not None,
                "Malformed protected provider identity.")
    require(isinstance(binding["tunnelId"], str) and _TUNNEL_ID.fullmatch(binding["tunnelId"]) is not None,
            "Malformed protected tunnel identity.")
    _safe_sha(binding["ruleSha256"], "protected provider rule")
    _safe_sha(binding["dnsRecordSha256"], "protected DNS record")


def validate_public_record(record: dict, candidate: dict, *, preparing: bool = False) -> None:
    require(isinstance(record, dict) and set(record) == {
        "plan", "routeIdentitySha256", "directoryIdentity", "binding", "exposure",
        "openConfigSha256", "socketIdentity"
    }, "Malformed protected public binding.")
    plan = ProtectedPublicPlan.from_payload(record["plan"])
    plan.verify_candidate(candidate)
    require(record["routeIdentitySha256"] == plan.route_identity_sha256,
            "Protected public route identity drifted.")
    roots = record["directoryIdentity"]
    if roots is None:
        require(preparing and record == new_public_record(plan),
                "Protected public directory identity is missing.")
    else:
        require(isinstance(roots, dict) and set(roots) == {"scopeRoot", "socketRoot"} and
                all(isinstance(value, str) and len(value) <= 128 and _INODE.fullmatch(value)
                    for value in roots.values()) and roots["scopeRoot"] != roots["socketRoot"],
                "Malformed protected directory identity.")
        require(roots["scopeRoot"].endswith(":65532:65532:700") and
                roots["socketRoot"].endswith(":0:65532:710"),
                "Protected directory owner or mode differs.")
    exposure = record["exposure"]
    require(exposure in ("unconfigured", "configured-closed", "open"),
            "Unsupported protected public exposure state.")
    if exposure == "unconfigured":
        require(record["binding"] is None, "Unconfigured route has a provider binding.")
    else:
        validate_provider_binding(record["binding"])
        expected_rule = {"hostname": plan.authority, "service": plan.service,
                         "originRequest": {"httpHostHeader": plan.authority}}
        require(record["binding"]["ruleSha256"] == digest(expected_rule),
                "Protected public binding has a different provider rule.")
    if exposure == "open":
        _safe_sha(record["openConfigSha256"], "observed public Caddy config")
        socket_id = record["socketIdentity"]
        require(isinstance(socket_id, str) and len(socket_id) <= 128 and
                _INODE.fullmatch(socket_id) is not None and socket_id.endswith(":0:0:222"),
                "Invalid protected public socket identity.")
    else:
        require(record["openConfigSha256"] is None and record["socketIdentity"] is None,
                "Closed exposure retains a claimed live public listener.")


def validate_public_intent(intent: dict, action: str, *, record: dict | None = None) -> None:
    require(action in PUBLIC_ACTIONS and isinstance(intent, dict) and set(intent) == {
        "planSha256", "routeIdentitySha256", "priorBindingSha256",
        "previousConfigSha256", "desiredConfigSha256", "previousDnsSha256", "desiredDnsSha256"
    }, "Exact reviewed protected provider intent required.")
    for key, value in intent.items():
        _safe_sha(value, "protected " + key)
    if record is not None:
        require(intent["routeIdentitySha256"] == record["routeIdentitySha256"]
                and intent["priorBindingSha256"] == digest(record["binding"]),
                "Protected public intent no longer matches the committed binding.")
        expected = "unconfigured" if action == "public-activate" else "configured-closed"
        require(record["exposure"] == expected,
                "Protected public operation requires exact closed exposure.")
    if action == "public-reactivate":
        require(intent["previousConfigSha256"] == intent["desiredConfigSha256"]
                and intent["previousDnsSha256"] == intent["desiredDnsSha256"],
                "Public reactivation cannot change provider state.")
    else:
        require(intent["previousConfigSha256"] != intent["desiredConfigSha256"]
                and intent["previousDnsSha256"] != intent["desiredDnsSha256"],
                "Initial activation/removal must bind exact distinct provider states.")


def validate_public_steps(steps: list, action: str, intent: dict) -> None:
    sequence = PUBLIC_STEPS.get(action, ())
    require(isinstance(steps, list) and len(steps) <= len(sequence),
            "Protected public step evidence is malformed.")
    for position, step in enumerate(steps):
        require(isinstance(step, dict) and set(step) == {"name", "sha256"}
                and step["name"] == sequence[position],
                "Protected public steps are missing or out of order.")
        _safe_sha(step["sha256"], "protected step observation")
        expected = {"ruleAttempt": intent["previousConfigSha256"],
                    "ruleVerified": intent["desiredConfigSha256"],
                    "dnsAttempt": intent["previousDnsSha256"],
                    "dnsVerified": intent["desiredDnsSha256"],
                    "providerVerified": digest({"config": intent["previousConfigSha256"],
                                                "dns": intent["previousDnsSha256"]})}.get(step["name"])
        if step["name"] == "reloadVerified":
            expected = steps[position - 1]["sha256"]
        require(expected is None or step["sha256"] == expected,
                "Protected step observation differs from the reviewed intent.")



def provider_attempts_resolved(pending: dict) -> bool:
    """Durable verified evidence for every original provider write attempt."""
    done = {step["name"] for step in pending["publicSteps"]}
    return all(attempt not in done or verified in done for attempt, verified in
               (("ruleAttempt", "ruleVerified"), ("dnsAttempt", "dnsVerified")))


def validate_rollback_delta(pending: dict, delta: dict) -> None:
    """One exact bounded reverse delta, never a new public intent or replay."""
    require(isinstance(delta, dict) and set(delta) == {
        "operationId", "planSha256", "configState", "dnsState",
        "observedConfigSha256", "observedDnsSha256", "restoreConfig", "deleteCreatedDns"
    }, "Exact observed protected rollback delta required.")
    require(delta["operationId"] == pending["operationId"] and
            delta["planSha256"] == pending["publicIntent"]["planSha256"] and
            provider_attempts_resolved(pending),
            "Rollback cannot proceed with an unresolved provider attempt.")
    for key in ("observedConfigSha256", "observedDnsSha256"):
        _safe_sha(delta[key], "protected rollback " + key)
    require(delta["configState"] in ("old", "desired") and
            delta["dnsState"] in ("old", "desired") and
            type(delta["restoreConfig"]) is bool and type(delta["deleteCreatedDns"]) is bool and
            (delta["restoreConfig"] or delta["deleteCreatedDns"]),
            "Protected rollback delta is empty, ambiguous or malformed.")
    done = {step["name"] for step in pending["publicSteps"]}
    require("ruleVerified" in done and
            delta["restoreConfig"] == (delta["configState"] == "desired"),
            "Rollback configuration differs from the exact verified rule effect.")
    if pending["action"] == "public-activate":
        require(delta["deleteCreatedDns"] == (delta["dnsState"] == "desired") and
                (not delta["deleteCreatedDns"] or
                 ("dnsVerified" in done and "publicBinding" in pending)),
                "Rollback cannot delete unattributed or preexisting DNS.")
    else:
        require(pending["action"] == "public-remove" and delta["dnsState"] == "old" and
                not delta["deleteCreatedDns"] and delta["restoreConfig"],
                "Removal rollback requires retained prior DNS and cannot recreate DNS.")


def rollback_sequence(delta: dict) -> tuple[str, ...]:
    return (("dnsRollbackAttempt", "dnsRollbackVerified") if delta["deleteCreatedDns"] else ()) + (
        ("ruleRollbackAttempt", "ruleRollbackVerified") if delta["restoreConfig"] else ())


def validate_public_rollback(pending: dict, rollback: dict) -> None:
    require(isinstance(rollback, dict) and set(rollback) == {"delta", "steps"},
            "Malformed protected rollback evidence.")
    delta = rollback["delta"]
    validate_rollback_delta(pending, delta)
    steps = rollback["steps"]
    sequence = rollback_sequence(delta)
    require(isinstance(steps, list) and len(steps) <= len(sequence),
            "Malformed protected rollback step sequence.")
    expected = {"dnsRollbackAttempt": delta["observedDnsSha256"],
                "dnsRollbackVerified": digest([]),
                "ruleRollbackAttempt": delta["observedConfigSha256"],
                "ruleRollbackVerified": pending["publicIntent"]["previousConfigSha256"]}
    for index, step in enumerate(steps):
        require(isinstance(step, dict) and set(step) == {"name", "sha256"} and
                step["name"] == sequence[index] and step["sha256"] == expected[step["name"]],
                "Protected rollback step differs from the exact reviewed delta.")


# Same-pin replacement is the only selected connector maintenance scope.
# The driver establishes host observations under ordered locks; this journal
# contract does not inspect Docker or authorize host effects.
_CONNECTOR_FACTS = frozenset((
    "connectorShapeSha256", "composeSha256", "markerSha256",
    "tokenInodeSha256", "tokenContentSha256", "providerStateSha256",
    "siblingInventorySha256", "scopeRootSha256", "closedRuntimeSha256",
))
_CONNECTOR_PLAN_FIELDS = frozenset(("connectorId", "connectorImageId", "connectorConfigSha256"))


def connector_freeze_acknowledgement(candidate: dict, spec: dict, provider: dict, facts: dict) -> str:
    return "[CLOUDFLARE EXTERNAL CHANGE FREEZE] context=" + digest({
        "candidate": candidate, "preparation": spec, "provider": provider, "facts": facts})


def connector_maintenance_projection(spec: dict) -> str:
    require(isinstance(spec, dict) and isinstance(spec.get("publicIngress"), dict),
            "Exact protected connector preparation required.")
    plan = ProtectedPublicPlan.from_payload(spec["publicIngress"])
    return digest({**spec, "publicIngress": {
        key: value for key, value in plan.as_payload().items()
        if key not in _CONNECTOR_PLAN_FIELDS}})


def canonical_authenticated_connector_compose(plan: ProtectedPublicPlan) -> bytes:
    """Strict independent validator for the existing canonical writer's output.

    Same-pin maintenance does not rewrite correct Compose, marker, token
    or Caddy files. Refuse arbitrary Compose inputs before invoking Compose.
    """
    token = Path(PLATFORM_ROOT) / "ingress/cloudflare" / plan.scope / "tunnel-token"
    return (f"""services:
  cloudflared:
    image: {CONNECTOR_IMAGE}
    container_name: project-forge-cloudflared-{plan.scope}
    restart: unless-stopped
    command: tunnel --no-autoupdate run --token-file /run/secrets/tunnel-token
    volumes:
      - {token}:/run/secrets/tunnel-token:ro
      - {plan.scope_root}:/run/project-forge-origin:ro
    networks:
      - {NETWORK_NAME}
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"

networks:
  {NETWORK_NAME}:
    external: true
""").encode("utf-8")


def verify_connector_compose_identity(plan: ProtectedPublicPlan, raw: bytes, connector: dict) -> None:
    require(raw == canonical_authenticated_connector_compose(plan),
            "Managed connector Compose is not the canonical pinned configuration.")
    directory = Path(PLATFORM_ROOT) / "ingress/cloudflare" / plan.scope
    labels = connector["Config"].get("Labels") or {}
    require(connector.get("Name") == "/project-forge-cloudflared-" + plan.scope
            and labels.get("com.docker.compose.project") == plan.scope
            and labels.get("com.docker.compose.service") == "cloudflared"
            and labels.get("com.docker.compose.project.working_dir") == str(directory)
            and labels.get("com.docker.compose.project.config_files") == str(directory / "compose.yaml")
            and labels.get("com.docker.compose.oneoff", "").lower() == "false",
            "Exact managed Compose project and service ownership required.")


def connector_maintenance_shape(connector: dict, fingerprint) -> str:
    """Compare exact managed shape, excluding verified lifecycle metadata.
    Exact CID/config fingerprint is still required for each actual container.
    Canonical Compose bytes forbid hostname overrides; this additionally checks
    the observed default hostname and the format of the replace label.
    Compose assembles short bind strings from a map keyed by mount destination;
    only order of exact, distinct, disjoint read-only binds is immaterial here.
    """
    cid = connector["Id"]
    _safe_sha(cid, "connector identity")
    config = dict(connector["Config"])
    require(config.get("Hostname") == cid[:12], "Managed connector hostname is not Docker-generated.")
    labels = dict(config.get("Labels") or {})
    receipt = labels.pop("com.docker.compose.replace", None)
    # Compose recreateContainer sets ContainerReplaceLabel to the service's
    # container_name, not the previous CID (docker/compose v2.40.3,
    # pkg/compose/convergence.go). Treat it as lifecycle metadata, never
    # attribution; the exact old/new CIDs and fingerprints remain separate.
    require(receipt is None or receipt == connector["Name"].removeprefix("/"),
            "Managed Compose replacement receipt is not the canonical container name.")
    config["Labels"] = labels
    host = dict(connector["HostConfig"])
    binds = host.get("Binds")
    mounts = connector["Mounts"]
    require(isinstance(binds, list) and all(isinstance(item, str) for item in binds)
            and isinstance(mounts, list) and len(binds) == len(mounts) > 0
            and not host.get("Mounts"), "Exact canonical connector bind declarations required.")
    destinations = []
    expected = []
    for mount in mounts:
        source, destination = mount.get("Source"), mount.get("Destination")
        require(mount.get("Type") == "bind" and mount.get("RW") is False
                and isinstance(source, str) and source.startswith("/") and ":" not in source
                and isinstance(destination, str) and destination.startswith("/") and ":" not in destination,
                "Exact read-only connector bind required.")
        target = PurePosixPath(destination)
        require(str(target) == destination and ".." not in target.parts
                and all(target != other and target not in other.parents and other not in target.parents
                        for other in destinations), "Connector bind destinations must be distinct and disjoint.")
        destinations.append(target)
        expected.append(source + ":" + destination + ":ro")
    require(sorted(binds) == sorted(expected), "Connector bind declarations differ from observed mounts.")
    # Normalize only this comparison. The ordinary exact fingerprint retains
    # the original declaration order and the exact old/new container IDs.
    host["Binds"] = sorted(binds)
    return fingerprint({**connector, "Id": "0"*64, "Config": config, "HostConfig": host})


def create_stopped_same_pin_connector(plan: ProtectedPublicPlan, *, docker, inspect_container,
                                      inspect_image, read_compose, verify_intent, fingerprint):
    """Bounded host-side create primitive, NOT a public operation.

    Caller holds ordered platform/scope/app/owner locks and durable intent.
    Old connector must already be stopped. No start or owner commit here:
    caller must durably attribute the returned CID and reverify protected
    custody before starting it. A failed/lost create is never adopted.
    """
    verify_intent()
    old = inspect_container(plan.connector_id)
    image = inspect_image(CONNECTOR_IMAGE)
    require(old["Id"] == plan.connector_id and old["Config"]["Image"] == CONNECTOR_IMAGE
            and old["Image"] == image["Id"] == "sha256:" + plan.connector_image_id
            and old["State"]["Running"] is False
            and old["State"].get("Status") in ("created", "exited")
            and fingerprint(old) == plan.connector_config_sha256,
            "Exact reviewed stopped connector required.")
    verify_connector_runtime_shape(plan, old, image)
    raw = read_compose()
    verify_connector_compose_identity(plan, raw, old)
    def project_members():
        return docker("container", "ls", "--all", "--quiet", "--no-trunc",
                      "--filter", "label=com.docker.compose.project=" + plan.scope).splitlines()
    require(project_members() == [plan.connector_id],
            "Connector Compose project has additional or unknown containers.")
    directory = Path(PLATFORM_ROOT) / "ingress/cloudflare" / plan.scope
    # Compose interpolation/includes/builds are forbidden by exact bytes.
    # Refuse unexpected dotenv input rather than load it or rewrite anything.
    require(not os.path.lexists(directory / ".env") and not os.path.lexists(Path.cwd() / ".env"),
            "Unexpected Compose environment file; inspect managed connector custody.")
    verify_intent()
    current = inspect_container(plan.connector_id)
    require(read_compose() == raw and current["Id"] == plan.connector_id
            and current["Image"] == image["Id"]
            and current["State"]["Running"] is False
            and current["State"].get("Status") in ("created", "exited")
            and fingerprint(current) == plan.connector_config_sha256
            and project_members() == [plan.connector_id],
            "Stopped connector changed before exact recreate.")
    verify_connector_runtime_shape(plan, current, image)
    verify_connector_compose_identity(plan, raw, current)
    docker("compose", "--project-directory", str(directory), "--project-name", plan.scope,
           "-f", str(directory / "compose.yaml"), "create", "--no-build", "--pull", "never",
           "--force-recreate", "cloudflared")
    # Only after successful create within the same holder. Never use this
    # name lookup to recover a missing or uncertain create response.
    verify_intent()
    new = inspect_container("project-forge-cloudflared-" + plan.scope)
    require(new["Id"] != plan.connector_id and new["State"]["Running"] is False
            and new["Config"]["Image"] == CONNECTOR_IMAGE and new["Image"] == image["Id"]
            and project_members() == [new["Id"]] and read_compose() == raw,
            "Exact new stopped connector was not observed.")
    verify_connector_compose_identity(plan, raw, new)
    verify_connector_runtime_shape(plan, new, image)
    receipt = (new["Config"].get("Labels") or {}).get("com.docker.compose.replace")
    require(receipt == "project-forge-cloudflared-" + plan.scope,
            "New connector replacement metadata differs from the canonical service name.")
    require(connector_maintenance_shape(new, fingerprint) == connector_maintenance_shape(old, fingerprint),
            "Same-pin replacement changed protected connector shape.")
    return new


def _validate_connector_facts(facts: dict) -> None:
    require(isinstance(facts, dict) and set(facts) == _CONNECTOR_FACTS,
            "Exact reviewed connector maintenance observations required.")
    for name, value in facts.items():
        _safe_sha(value, name)


def connector_maintenance_intent(spec: dict, record: dict, facts: dict) -> dict:
    _validate_connector_facts(facts)
    require(spec.get("publicIngress") == record["plan"],
            "Connector maintenance requires the exact committed plan.")
    intent = {"imagePin": CONNECTOR_IMAGE, "oldPlan": record["plan"],
              "oldSpecSha256": digest(spec),
              "nonConnectorSpecSha256": connector_maintenance_projection(spec),
              "closedRecordSha256": digest(record), "facts": facts}
    validate_connector_maintenance_intent(intent, record=record)
    return intent


def validate_connector_maintenance_intent(intent: dict, *, record: dict | None = None,
                                          spec_sha256: str | None = None) -> None:
    require(isinstance(intent, dict) and set(intent) == {
        "imagePin", "oldPlan", "oldSpecSha256", "nonConnectorSpecSha256",
        "closedRecordSha256", "facts"} and intent["imagePin"] == CONNECTOR_IMAGE,
        "Exact same-pin connector maintenance intent required.")
    ProtectedPublicPlan.from_payload(intent["oldPlan"])
    for key in ("oldSpecSha256", "nonConnectorSpecSha256", "closedRecordSha256"):
        _safe_sha(intent[key], key)
    _validate_connector_facts(intent["facts"])
    if spec_sha256 is not None:
        require(intent["oldSpecSha256"] == spec_sha256,
                "Connector maintenance old specification changed.")
    if record is not None:
        require(record["plan"] == intent["oldPlan"] and digest(record) == intent["closedRecordSha256"]
                and record["exposure"] in ("unconfigured", "configured-closed")
                and record["directoryIdentity"] is not None,
                "Connector maintenance requires the exact closed owner record.")


def connector_maintenance_result(intent: dict, successor_spec: dict, facts: dict) -> dict:
    validate_connector_maintenance_intent(intent)
    _validate_connector_facts(facts)
    require(facts == intent["facts"] and
            connector_maintenance_projection(successor_spec) == intent["nonConnectorSpecSha256"],
            "Connector replacement changed protected nonconnector observations.")
    result = {"newPlan": successor_spec["publicIngress"], "newSpecSha256": digest(successor_spec),
              "factsSha256": digest(facts)}
    validate_connector_maintenance_result(intent, result)
    return result


def validate_connector_maintenance_result(intent: dict, result: dict) -> None:
    validate_connector_maintenance_intent(intent)
    require(isinstance(result, dict) and set(result) == {
        "newPlan", "newSpecSha256", "factsSha256"},
        "Exact observed connector successor required.")
    old = ProtectedPublicPlan.from_payload(intent["oldPlan"])
    new = ProtectedPublicPlan.from_payload(result["newPlan"])
    require(all(old.as_payload()[key] == new.as_payload()[key]
                for key in old.as_payload() if key not in _CONNECTOR_PLAN_FIELDS)
            and old.connector_id != new.connector_id
            and old.connector_image_id == new.connector_image_id
            and old.connector_config_sha256 != new.connector_config_sha256,
            "Connector successor is not an exact same-image new container.")
    _safe_sha(result["newSpecSha256"], "successor specification")
    require(result["newSpecSha256"] != intent["oldSpecSha256"] and
            result["factsSha256"] == digest(intent["facts"]),
            "Connector successor evidence differs from reviewed intent.")


def stable_intent_sha256(pending: dict, record: dict) -> str:
    """Stable marker link: effect evidence must not change the intent digest."""
    from .remote_auth_public_scope import link_value
    plan = ProtectedPublicPlan.from_payload(record["plan"])
    return link_value(plan.scope, plan.app_slug + "--" + plan.environment,
                      pending, record)["intentSha256"]


def validate_public_completion(previous: dict, updated: dict, pending: dict,
                               candidate: dict) -> None:
    action = pending["action"]
    validate_public_record(updated, candidate)
    require(updated["plan"] == previous["plan"] and
            updated["routeIdentitySha256"] == previous["routeIdentitySha256"],
            "Protected public plan cannot be rebound.")
    if action == "prepare":
        require(previous["directoryIdentity"] is None and
                updated == {**previous, "directoryIdentity": updated["directoryIdentity"]},
                "Fresh preparation may bind only the exact origin directories.")
        effects = pending.get("effects", {})
        require(effects.get("publicScopeRootSha256") == digest(updated["directoryIdentity"]["scopeRoot"])
                and effects.get("publicSocketRootSha256") == digest(updated["directoryIdentity"]["socketRoot"]),
                "Prepared public directory observations were not durably recorded.")
        return
    require(updated["directoryIdentity"] == previous["directoryIdentity"],
            "Protected public directory identity changed.")
    if action in PUBLIC_ACTIONS:
        validate_public_intent(pending.get("publicIntent"), action, record=previous)
        steps = pending.get("publicSteps", [])
        validate_public_steps(steps, action, pending["publicIntent"])
        require(len(steps) == len(PUBLIC_STEPS[action]),
                "Protected public operation has incomplete verified steps.")
        if action == "public-remove":
            require(updated == {**previous, "binding": None, "exposure": "unconfigured"},
                    "Public removal must remain closed and retire only the binding.")
        else:
            require(updated["exposure"] == "open",
                    "Public activation completion requires observed open exposure.")
            if action == "public-activate":
                require(updated["binding"] == pending.get("publicBinding"),
                        "Public activation differs from the durable provider binding.")
            if action == "public-reactivate":
                require(updated["binding"] == previous["binding"],
                        "Public reactivation cannot change the provider binding.")
            require(steps[-1]["sha256"] == updated["openConfigSha256"],
                    "Public reload observation differs from committed config.")
        return
    if action in ("stop", "reconcile-stop") and previous["exposure"] == "open":
        require(updated == {**previous, "exposure": "configured-closed",
                            "openConfigSha256": None, "socketIdentity": None},
                "Protected stop must close local exposure and preserve provider binding.")
        return
    require(updated == previous, "Private lifecycle cannot mutate the public binding.")
