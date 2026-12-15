"""Add conventional tests to a fresh, recognized React/Vite SDK scaffold.

Existing Project adoption is separate. Never replace an existing test suite,
custom test configuration, or package script.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

APP = "web/app"
DEPS = {
    "vitest": "5.1.2",
    "@vitest/coverage-v8": "5.1.2",
    "@testing-library/react": "16.3.3",
    "@testing-library/dom": "10.4.2",
    "@testing-library/user-event": "14.6.14",
    "jsdom": "31.0.1",
}
SCRIPTS = {
    "test": "vitest run",
    "test:watch": "vitest",
    "test:coverage": "vitest run --coverage",
}
FILES = {
    "src/counter.ts": """// Sample logic used by App; replace with domain logic as the Project grows.
export function incrementCount(count: number): number {
  return count + 1
}
""",
    "src/counter.test.ts": """import { describe, expect, it } from 'vitest'
import { incrementCount } from './counter'

describe('incrementCount', () => {
  it.each([[0, 1], [9, 10], [-2, -1]])('increments %i to %i', (value, expected) => {
    expect(incrementCount(value)).toBe(expected)
  })
})
""",
    "src/App.test.tsx": """// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import App from './App'

afterEach(cleanup)

describe('starter counter', () => {
  it('renders the initial counter value', () => {
    render(<App />)
    expect(screen.getByRole('button', { name: /count is 0/i })).toBeTruthy()
  })

  it('increments on consecutive user clicks', async () => {
    const user = userEvent.setup()
    render(<App />)
    await user.click(screen.getByRole('button', { name: /count is 0/i }))
    await user.click(screen.getByRole('button', { name: /count is 1/i }))
    expect(screen.getByRole('button', { name: /count is 2/i })).toBeTruthy()
  })
})
""",
    "vitest.config.ts": """import { defineConfig, mergeConfig } from 'vitest/config'
import viteConfig from './vite.config'

export default mergeConfig(viteConfig, defineConfig({
  test: {
    environment: 'node',
    include: ['src/**/*.{test,spec}.{ts,tsx,js,jsx}'],
    passWithNoTests: false,
    coverage: {
      provider: 'v8',
      reporter: ['text', 'html', 'json', 'lcov'],
      include: ['src/**/*.{ts,tsx,js,jsx}'],
      exclude: ['src/**/*.{test,spec}.{ts,tsx,js,jsx}', 'src/**/*.d.ts'],
    },
  },
}))
""",
}
GUIDE = """# Frontend testing

From web/app, run:

    npm ci
    npm test
    npm run test:watch
    npm run test:coverage

Vitest runs unit tests in Node. React component tests use jsdom and React
Testing Library with user-event; they do not start a server or a browser.
Tests are ordinary source files. Use the Vitest VS Code extension
(Vitest.explorer), or the JavaScript Debug Terminal to run/debug the scripts.
Editor integration requires the developer to install the extension if desired.

Coverage is informational; open coverage/index.html or use coverage/coverage-final.json.
Generated reports are ignored by Git. Keep package-lock.json committed.
Replace the sample counter tests when the SDK sample is retired. Preserve
other test suites and their existing commands; do not migrate Node tests just
to change frameworks. A separately defined test:node script also runs in CI.
"""


def markers() -> list[str]:
    return [f"{APP}/{name}" for name in (*FILES, "FrontendTesting.md")]


def _checked(root: Path, relative: str) -> Path:
    path = root / relative
    for item in (path, *path.parents):
        if item == root:
            break
        if item.is_symlink():
            raise ValueError(f"Linked frontend path refused: {relative}")
    return path


def _npm(root: Path) -> None:
    executable = shutil.which("npm")
    if executable is None:
        raise ValueError("npm not found")
    args = ["install", "--save-dev", "--save-exact",
            *[f"{name}@{version}" for name, version in DEPS.items()]]
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            raise ValueError("PowerShell required to launch npm")
        quoted = " ".join("'" + arg.replace("'", "''") + "'" for arg in [executable, *args])
        subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command",
                        "& " + quoted + "; exit $LASTEXITCODE"], cwd=root, check=True)
    else:
        subprocess.run([executable, *args], cwd=root, check=True)


def materialize(root: Path) -> None:
    root = root.resolve()
    app = _checked(root, APP)
    package = _checked(root, f"{APP}/package.json")
    source = _checked(root, f"{APP}/src/App.tsx")
    lock = _checked(root, f"{APP}/package-lock.json")
    config = _checked(root, f"{APP}/vite.config.ts")
    for name in (*FILES, "FrontendTesting.md"):
        path = _checked(root, f"{APP}/{name}")
        if path.exists():
            raise ValueError(f"Existing frontend test asset refused: {name}")
    value = json.loads(package.read_text(encoding="utf-8"))
    scripts = value.get("scripts", {})
    dependencies = value.get("dependencies", {})
    dev = value.get("devDependencies", {})
    if (not {"react", "react-dom"} <= dependencies.keys() or
            not {"vite", "@vitejs/plugin-react"} <= dev.keys() or
            not config.is_file() or not source.is_file()):
        raise ValueError("Recognized React/Vite SDK starter required")
    if (set(SCRIPTS) & scripts.keys() or set(DEPS) & (dev.keys() | dependencies.keys()) or
            any(name.startswith(("vitest.config.", "jest.config.")) for name in
                (p.name for p in app.iterdir()))):
        raise ValueError("Existing frontend test configuration refused; review manually")
    # A fresh SDK starter contains no application tests. Existing Projects
    # and customized test suites use the separately owned adoption workflow.
    if any(p.is_file() and (".test." in p.name or ".spec." in p.name)
           for p in (app / "src").rglob("*")):
        raise ValueError("Existing source tests refused; review manually")
    original = source.read_text(encoding="utf-8")
    anchor = "setCount((count) => count + 1)"
    if original.count(anchor) != 1 or "import { useState } from 'react'" not in original:
        raise ValueError("Unrecognized starter counter; review manually")

    # Mark partial generation before modifying package/app files. The scaffold
    # runner refuses partial markers rather than retrying over owner work.
    for name, content in FILES.items():
        with (app / name).open("x", encoding="utf-8", newline="\n") as output:
            output.write(content)
    source.write_text(original.replace("import { useState } from 'react'",
        "import { useState } from 'react'\nimport { incrementCount } from './counter'")
        .replace(anchor, "setCount(incrementCount)"), encoding="utf-8")
    scripts.update(SCRIPTS)
    value["scripts"] = scripts
    package.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    _npm(app)
    installed = json.loads(package.read_text(encoding="utf-8"))
    if any(installed.get("devDependencies", {}).get(k) != v for k, v in DEPS.items()):
        raise ValueError("Exact frontend test dependency pins required")
    if not lock.is_file():
        raise ValueError("Frontend test lockfile missing")
    with (app / "FrontendTesting.md").open("x", encoding="utf-8", newline="\n") as output:
        output.write(GUIDE)


if __name__ == "__main__":
    materialize(Path(__file__).resolve().parents[2])
