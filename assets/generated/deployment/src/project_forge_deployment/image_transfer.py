"""Transfer an exact local Docker image to a verified remote target without remote registry credentials."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from typing import Any

from .errors import DeploymentKitError
from .profiles import load_profile
from .registry_access import normalize_registry_image
from .ssh import ssh_args, verify_access


_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CLASSIC_STORE_DRIVERS = frozenset({"overlay2", "fuse-overlayfs", "btrfs", "zfs", "vfs"})


def _docker() -> str:
    path = shutil.which("docker")
    if path is None:
        raise DeploymentKitError("Docker CLI is unavailable on the workstation.")
    return path


def _image_id(value: str) -> str:
    if not isinstance(value, str) or _IMAGE_ID_RE.fullmatch(value) is None:
        raise DeploymentKitError("Docker image ID must be sha256:<64 lowercase hex>.")
    return value


def inspect_local_registry_image(image: str) -> dict[str, Any]:
    """Check digest association and return the exact workstation image observation."""
    exact = normalize_registry_image(image)
    result = subprocess.run(
        [_docker(), "image", "inspect", "--format", "{{json .}}", exact],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise DeploymentKitError(
            f"Exact image is not present in the workstation Docker engine: {exact}. "
            "Pull/build it locally before transfer."
        )
    try:
        inspected = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DeploymentKitError("Workstation Docker image inspection returned malformed JSON.") from error
    if not isinstance(inspected, dict):
        raise DeploymentKitError("Workstation Docker image inspection did not return an image object.")
    _image_id(inspected.get("Id"))
    if not isinstance(inspected.get("RepoDigests"), list) or exact not in inspected["RepoDigests"]:
        raise DeploymentKitError("Exact immutable registry digest is not associated with the workstation image.")
    return inspected


def verify_local_image(image: str) -> dict[str, str]:
    """Verify the declared immutable registry digest and resolve its local config/image ID."""
    exact = normalize_registry_image(image)
    inspected = inspect_local_registry_image(exact)
    return {
        "image": exact,
        "registryDigest": exact,
        "localImageId": inspected["Id"],
    }


def _remote_inspect(profile: dict[str, Any], address: str, reference: str) -> dict[str, Any] | None:
    command = (
        "sudo -n docker image inspect --format "
        + shlex.quote("{{json .}}")
        + " "
        + shlex.quote(reference)
    )
    result = subprocess.run(
        ssh_args(profile, address, command=command),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return None
    try:
        inspected = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DeploymentKitError("Remote Docker image inspection returned malformed JSON.") from error
    if not isinstance(inspected, dict):
        raise DeploymentKitError("Remote Docker image inspection did not return an image object.")
    return inspected


def _association_tag(image: str) -> str:
    repository, digest = image.rsplit("@", 1)
    algorithm, value = digest.split(":", 1)
    return f"{repository}:pf-transfer-{algorithm}-{value}"


def _remote_exact_image(profile: dict[str, Any], address: str, image: str, image_id: str) -> bool:
    inspected = _remote_inspect(profile, address, image)
    return bool(
        inspected is not None
        and inspected.get("Id") == image_id
        and isinstance(inspected.get("RepoDigests"), list)
        and image in inspected["RepoDigests"]
    )


def _ensure_remote_association(
    profile: dict[str, Any], address: str, image: str, image_id: str
) -> None:
    tag = _association_tag(image)
    existing = _remote_inspect(profile, address, tag)
    if existing is not None and existing.get("Id") != image_id:
        raise DeploymentKitError("Tool-owned digest-scoped Docker tag conflicts with another target image.")
    command = (
        "sudo -n docker image tag "
        + shlex.quote(image_id)
        + " "
        + shlex.quote(tag)
    )
    result = subprocess.run(
        ssh_args(profile, address, command=command),
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise DeploymentKitError(f"Remote Docker image association failed: {detail}")
    if not _remote_exact_image(profile, address, image, image_id):
        raise DeploymentKitError(
            "Remote Docker image association did not preserve the exact registry digest and image ID."
        )


def _remote_has_image(profile: dict[str, Any], address: str, image_id: str) -> bool:
    exact_id = _image_id(image_id)
    command = "sudo -n docker image inspect " + shlex.quote(exact_id) + " >/dev/null 2>&1"
    result = subprocess.run(
        ssh_args(profile, address, command=command),
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _remote_records_registry_digest(profile: dict[str, Any], address: str) -> bool:
    command = "sudo -n docker info --format " + shlex.quote("[{{json .Driver}},{{json .DriverStatus}}]")
    result = subprocess.run(
        ssh_args(profile, address, command=command),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        driver, status = json.loads(result.stdout) if result.returncode == 0 else None
    except (json.JSONDecodeError, TypeError, ValueError):
        driver = status = None
    driver_types = [
        entry[1] for entry in (status if isinstance(status, list) else [])
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == "driver-type"
    ]
    if any(isinstance(value, str) and value.startswith("io.containerd.snapshotter.") for value in driver_types):
        return True
    # Both stores must be positively recognized; anything ambiguous could skip the digest check.
    if not driver_types and isinstance(driver, str) and driver in _CLASSIC_STORE_DRIVERS:
        return False
    raise DeploymentKitError("Cannot determine the target Docker image store.")


def remote_image_present(name: str, image_id: str) -> bool:
    """Read-only check for one exact Docker config/image ID on a verified target."""

    exact_id = _image_id(image_id)
    profile = load_profile(name)
    access = verify_access(profile)
    return _remote_has_image(profile, access["address"], exact_id)


def transfer_image(name: str, image: str) -> dict[str, Any]:
    local = verify_local_image(image)
    exact = local["registryDigest"]
    image_id = local["localImageId"]
    profile = load_profile(name)
    access = verify_access(profile)
    address = access["address"]

    # Classic image stores drop RepoDigests on load, so only the image ID is verifiable there.
    records_digest = _remote_records_registry_digest(profile, address)
    if (
        _remote_exact_image(profile, address, exact, image_id)
        if records_digest
        else _remote_has_image(profile, address, image_id)
    ):
        return {
            "targetName": name,
            "image": exact,
            "registryDigest": exact,
            "localImageId": image_id,
            "remoteImageId": image_id,
            "runtimeImage": image_id,
            "status": "already-present",
            "mutated": False,
        }

    save = subprocess.Popen(
        [_docker(), "save", exact],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert save.stdout is not None
    load = subprocess.Popen(
        ssh_args(profile, address, command="sudo -n docker load >/dev/null"),
        stdin=save.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    save.stdout.close()
    load_stdout, load_stderr = load.communicate()
    save_stderr = save.stderr.read() if save.stderr is not None else b""
    save_code = save.wait()

    if save_code != 0:
        detail = save_stderr.decode("utf-8", errors="replace").strip() or f"exit {save_code}"
        raise DeploymentKitError(f"Docker image export failed: {detail}")
    if load.returncode != 0:
        detail = (
            load_stderr.decode("utf-8", errors="replace").strip()
            or load_stdout.decode("utf-8", errors="replace").strip()
            or f"exit {load.returncode}"
        )
        raise DeploymentKitError(f"Remote Docker image load failed: {detail}")

    if not _remote_has_image(profile, address, image_id):
        raise DeploymentKitError(
            "Remote docker load completed but the exact Docker config/image ID is not inspectable on the target."
        )
    if records_digest:
        loaded = _remote_inspect(profile, address, exact)
        if loaded is not None and loaded.get("Id") != image_id:
            raise DeploymentKitError("Remote registry digest resolves to a different image ID.")
        if not (
            loaded is not None
            and isinstance(loaded.get("RepoDigests"), list)
            and exact in loaded["RepoDigests"]
        ):
            _ensure_remote_association(profile, address, exact, image_id)
    return {
        "targetName": name,
        "image": exact,
        "registryDigest": exact,
        "localImageId": image_id,
        "remoteImageId": image_id,
        "runtimeImage": image_id,
        "status": "transferred",
        "mutated": True,
    }
