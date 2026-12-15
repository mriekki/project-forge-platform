"""Materialize the canonical test-owned browser package without installing Node or browsers."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ASSETS = Path(__file__).with_name("browser_testing_assets")
PACKAGE = "tests/browser"
STACKS = ("react", "blazor")
FILES = (
    ".gitignore", "README.md", "package.json", "package-lock.json",
    "playwright.config.mjs", "fixtures.mjs",
    "specs/starter.browser.spec.mjs", "specs/starter.accessibility.spec.mjs",
)


def markers() -> list[str]:
    return [f"{PACKAGE}/{name}" for name in (*FILES, "stack.json")]


def materialize(root: Path, stack: str) -> None:
    if stack not in STACKS:
        raise ValueError("Unsupported browser-test recipe")
    root = root.resolve()
    package = root / PACKAGE
    for path in (root / "tests", package):
        if path.is_symlink():
            raise ValueError("Linked browser scaffold path refused")
    if package.exists():
        raise ValueError("Existing browser test package refused; review manually")
    required = (root / "web/app/package.json" if stack == "react"
                else root / "src/App.Web/App.Web.csproj")
    if not required.is_file() or required.is_symlink():
        raise ValueError("Materialize the applicable application scaffold first")
    # Read all canonical assets before any target writes; never replace owner work.
    contents = {name: (ASSETS / name).read_bytes() for name in FILES}
    package.mkdir(parents=True, exist_ok=False)
    for name, data in contents.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    with (package / "stack.json").open("x", encoding="utf-8") as stream:
        json.dump({"stack": stack}, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stack", choices=STACKS)
    args = parser.parse_args()
    materialize(Path(__file__).resolve().parents[2], args.stack)
