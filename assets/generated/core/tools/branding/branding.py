#!/usr/bin/env python3
"""Optional local PWA icon preparation. Never modifies existing app files."""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
from pathlib import Path

COMPONENT_BASELINES = {
    "core": "CORE_BASELINE.json",
    "deployment": "DEPLOYMENT_BASELINE.json",
    "authentication": "AUTHENTICATION_BASELINE.json",
    "feedback": "FEEDBACK_BASELINE.json",
    "release-notes": "RELEASE_NOTES_BASELINE.json",
}
ADOPTION_BASELINE = ".github/project-forge-adoption-baseline.json"
FRAGMENT = "manifest-icons.json"
MAX_BYTES = 32 * 1024 * 1024
SIZES = (192, 512)
ICO_SIZES = (16, 32, 48)


class BrandingError(ValueError):
    pass


def relative(value: str) -> str:
    # Portable, explicit project-relative paths; no aliasing or traversal.
    if not isinstance(value, str) or not value or any(
        not part or part in (".", "..") or part.endswith((" ", ".")) or
        re.search(r'[\\:*?"<>|\x00-\x1f]', part)
        for part in value.split("/")
    ):
        raise BrandingError("Use a safe project-relative path.")
    return value


def checked_path(root: Path, value: str) -> Path:
    path = root
    for part in relative(value).split("/"):
        path = path / part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise BrandingError("Symbolic links and junctions are not supported.")
    return path


def read_json(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise BrandingError("Missing or oversized JSON file.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise BrandingError("Expected a JSON object.")
    return data


def managed_paths(root: Path) -> set[str]:
    paths = set(COMPONENT_BASELINES.values()) | {
        "PROJECT_FORGE_BASELINE.json", ADOPTION_BASELINE, ".git",
        "tools/project-forge-branding",
    }
    umbrella = checked_path(root, "PROJECT_FORGE_BASELINE.json")
    required = set()
    if umbrella.exists():
        data = read_json(umbrella)
        components = data.get("components")
        if not isinstance(components, dict) or not components or not set(components) <= COMPONENT_BASELINES.keys():
            raise BrandingError("Unsupported Project Forge baseline; reconcile ownership first.")
        required = {COMPONENT_BASELINES[key] for key in components}
    for name in (*COMPONENT_BASELINES.values(), ADOPTION_BASELINE):
        ledger = checked_path(root, name)
        if not ledger.exists() and name not in required:
            continue
        entries = read_json(ledger).get("managedPaths")
        if not isinstance(entries, list) or not entries:
            raise BrandingError("Invalid managed-path baseline; reconcile ownership first.")
        for entry in entries:
            if not isinstance(entry, dict):
                raise BrandingError("Invalid managed-path baseline entry.")
            paths.add(relative(entry.get("path")))
    return paths


def output_path(root: Path, value: str) -> Path:
    output = checked_path(root, value)
    key = relative(value).casefold()
    for item in managed_paths(root):
        other = item.casefold()
        if key == other or key.startswith(other + "/") or other.startswith(key + "/"):
            raise BrandingError("Output overlaps a Forge-managed or reserved path.")
    return output


def color(value: str) -> tuple[int, int, int]:
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise BrandingError("Background must be an explicit #RRGGBB color.")
    return tuple(bytes.fromhex(value[1:]))


def icon_entries(prefix: str) -> list[dict]:
    # Require an explicit local URL directory, preserving the application's base.
    if prefix == "/":
        pass
    elif not re.fullmatch(r"/?(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)+", prefix) or any(
        part in (".", "..") for part in prefix.split("/")
    ):
        raise BrandingError("URL prefix must be a local directory ending in /, e.g. /app/branding/.")
    return [
        {"src": f"{prefix}{name}", "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
        for purpose in ("any", "maskable")
        for size in SIZES
        for name in (f"icon-{size}.png" if purpose == "any" else f"maskable-{size}.png",)
    ]


def pillow():
    try:
        from PIL import Image, ImageChops
    except ImportError as exc:
        raise BrandingError("Optional Pillow is missing. See the adjacent README for explicit setup.") from exc
    return Image, ImageChops


def master_image(path: Path):
    Image, _ = pillow()
    # The master may live outside the Project, but must be explicitly selected.
    path = path.absolute()
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (path, *path.parents)):
        raise BrandingError("Choose a master without symbolic-link traversal.")
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise BrandingError("Master PNG is missing or exceeds 32 MiB.")
    with Image.open(path, formats=["PNG"]) as src:
        if src.width != src.height or not 512 <= src.width <= 4096 or getattr(src, "n_frames", 1) != 1:
            raise BrandingError("Use a single-frame square PNG, 512–4096 pixels.")
        # Copy only pixels; never propagate source metadata or private paths.
        pixels = src.convert("RGBA")
        return Image.frombytes("RGBA", pixels.size, pixels.tobytes())


def safe_box(size: int) -> tuple[int, int]:
    # The entire central 55% square fits inside the radius-40% maskable safe circle.
    side = size * 55 // 100
    return (size - side) // 2, side


def encode(image, format: str, **options) -> bytes:
    stream = io.BytesIO()
    image.save(stream, format=format, **options)
    return stream.getvalue()


def generate(root: Path, master: Path, output: str, background: str, prefix: str) -> None:
    dest = output_path(root, output)
    if dest.exists() or not dest.parent.is_dir():
        raise BrandingError("Choose a new output directory with an existing parent; no overwrite.")
    entries = icon_entries(prefix)
    rgb = color(background)
    Image, _ = pillow()
    art = master_image(master)
    files = {}
    for size in SIZES:
        files[f"icon-{size}.png"] = encode(art.resize((size, size), Image.Resampling.LANCZOS), "PNG")
        offset, side = safe_box(size)
        canvas = Image.new("RGBA", (size, size), (*rgb, 255))
        canvas.alpha_composite(art.resize((side, side), Image.Resampling.LANCZOS), (offset, offset))
        files[f"maskable-{size}.png"] = encode(canvas.convert("RGB"), "PNG")
    apple = Image.new("RGBA", (180, 180), (*rgb, 255))
    apple.alpha_composite(art.resize((180, 180), Image.Resampling.LANCZOS))
    files["apple-touch-icon.png"] = encode(apple.convert("RGB"), "PNG")
    files["favicon.ico"] = encode(art.resize((48, 48), Image.Resampling.LANCZOS), "ICO",
                                 sizes=[(n, n) for n in ICO_SIZES])
    files[FRAGMENT] = (json.dumps({"icons": entries}, indent=2) + "\n").encode("utf-8")
    # Exclusive creation. No deletion/replacement on failure; inspect any partial output.
    dest.mkdir()
    for name, content in files.items():
        with (dest / name).open("xb") as handle:
            handle.write(content)
    validate(root, output, background, prefix)


def validate(root: Path, output: str, background: str, prefix: str, manifest: str | None = None) -> None:
    dest = output_path(root, output)
    if not dest.is_dir():
        raise BrandingError("Output directory is missing.")
    rgb = color(background)
    entries = icon_entries(prefix)
    Image, ImageChops = pillow()
    for name, size, opaque, masked in [
        *((f"icon-{n}.png", n, False, False) for n in SIZES),
        *((f"maskable-{n}.png", n, True, True) for n in SIZES),
        ("apple-touch-icon.png", 180, True, False),
    ]:
        path = checked_path(root, f"{output}/{name}")
        if not path.is_file() or path.stat().st_size > MAX_BYTES:
            raise BrandingError(f"Missing or oversized {name}.")
        with Image.open(path, formats=["PNG"]) as img:
            if img.size != (size, size) or getattr(img, "n_frames", 1) != 1:
                raise BrandingError(f"Incorrect dimensions or frame count: {name}.")
            rgba = img.convert("RGBA")
            if opaque and rgba.getchannel("A").getextrema() != (255, 255):
                raise BrandingError(f"Expected opaque {name}.")
            if masked:
                offset, side = safe_box(size)
                diff = ImageChops.difference(rgba.convert("RGB"), Image.new("RGB", img.size, rgb))
                bounds = diff.getbbox()
                if bounds and (bounds[0] < offset or bounds[1] < offset or
                               bounds[2] > offset + side or bounds[3] > offset + side):
                    raise BrandingError(f"Artwork outside conservative maskable safe area: {name}.")
    ico = checked_path(root, f"{output}/favicon.ico")
    if not ico.is_file() or ico.stat().st_size > MAX_BYTES:
        raise BrandingError("Missing or oversized favicon.")
    with Image.open(ico, formats=["ICO"]) as img:
        if img.ico.sizes() != {(n, n) for n in ICO_SIZES}:
            raise BrandingError("Incorrect favicon sizes.")
        for size in img.ico.sizes():
            img.ico.getimage(size).load()
    if read_json(checked_path(root, f"{output}/{FRAGMENT}")) != {"icons": entries}:
        raise BrandingError("Manifest fragment does not match requested icon references.")
    if manifest is not None:
        actual = read_json(checked_path(root, manifest)).get("icons")
        if not isinstance(actual, list) or any(actual.count(entry) != 1 for entry in entries):
            raise BrandingError("Existing manifest must include each generated icon entry exactly once.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "validate"):
        p = sub.add_parser(command)
        p.add_argument("--root", type=Path, required=True)
        p.add_argument("--output", required=True, help="Project-relative directory")
        p.add_argument("--background", required=True, help="Explicit #RRGGBB")
        p.add_argument("--url-prefix", required=True, help="Local icon URL directory including trailing /")
        if command == "generate":
            p.add_argument("--master", type=Path, required=True)
        else:
            p.add_argument("--manifest", help="Optional project-relative existing manifest to check")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve(strict=True)
        if not root.is_dir():
            raise BrandingError("Root must be a directory.")
        if args.command == "generate":
            generate(root, args.master, args.output, args.background, args.url_prefix)
        else:
            validate(root, args.output, args.background, args.url_prefix, args.manifest)
    except (ValueError, OSError, TypeError, RuntimeError) as exc:
        print(f"Branding not completed: {exc}", file=sys.stderr)
        return 1
    print("Branding assets validated. Project integration and publication are separate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
