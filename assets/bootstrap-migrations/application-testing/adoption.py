"""Bounded application-testing companion of the existing package update.

Read-only plan; stage only selected, public-dependency starter metadata during
approved preparation. Never launch an application, install a browser, or write
to the consumer checkout here. The existing npm update owns the write set.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ASSETS = Path(__file__).resolve().parent
sys.path.insert(0, str(ASSETS))
import browser_testing as browser
import dotnet_testing as backend
import frontend_testing as frontend

MAX_FILE = 8 * 1024 * 1024
APP = "web/app"
CI = ".github/workflows/ci.yml"
TASKS = ".vscode/tasks.json"
EXTENSIONS = ".vscode/extensions.json"
CHECKER = "tools/project-forge-package/check-managed-baselines.py"
FRONT_CONFIG = APP + "/vitest.config.ts"
FRONT_GUIDE = APP + "/FrontendTesting.md"
BACK_SETTINGS = "tests/Backend.runsettings"


def encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def verify_assets():
    manifest = json.loads((ASSETS / "provenance.json").read_bytes())
    if manifest["schemaVersion"] != 1 or manifest["owner"] != "bootstrap":
        raise ValueError("Unsupported testing asset provenance")
    for row in manifest["assets"]:
        if blob((ASSETS / row["path"]).read_bytes()) != row["gitBlob"]:
            raise ValueError("Bundled testing asset identity mismatch")


def checked(root, relative):
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or any(p in (".", "..") for p in parts):
        raise ValueError("Unsafe testing path")
    target = root
    for i, part in enumerate(parts):
        target = target / part
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or (i < len(parts) - 1 and not stat.S_ISDIR(mode)):
            raise ValueError("Redirected testing path: " + relative)
    return target


class Plan:
    def __init__(self, root):
        self.root = root
        self.reads = {}
        self.writes = {}
        self.jobs = []
        self.rows = []

    def read(self, relative):
        file = checked(self.root, relative)
        try:
            st = file.lstat()
        except FileNotFoundError:
            self.reads[relative] = None
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
            raise ValueError("Unsupported testing file: " + relative)
        value = file.read_bytes()
        self.reads[relative] = digest(value)
        return value

    def obj(self, relative, default=None):
        value = self.read(relative)
        if value is None:
            return default
        value = json.loads(value)
        if not isinstance(value, dict):
            raise ValueError("Expected testing JSON object: " + relative)
        return value

    def present(self, relative):
        return self.read(relative) is not None

    def exists(self, relative):
        path = checked(self.root, relative)
        return path.exists()

    def result(self, capability, state, detail):
        self.rows.append(dict(capability=capability, state=state, detail=detail))

    def put(self, relative, content):
        current = self.read(relative)
        if current != content:
            self.writes[relative] = content

    def reserve(self, job, outputs):
        job["outputs"] = sorted(set(outputs))
        for name in job["outputs"]:
            self.read(name)
        self.jobs.append(job)

    def public(self):
        paths = set(self.writes)
        for job in self.jobs:
            paths.update(job["outputs"])
        rows = [dict(path=p, before=self.reads[p]) for p in sorted(paths)]
        identity = dict(reads=self.reads, rows=self.rows, paths=rows, jobs=self.jobs,
                        deterministic={k: digest(v) for k, v in self.writes.items()})
        return dict(rows=self.rows, paths=rows, fingerprint=digest(encoded(identity)))


def source_tests(p, relative, *, vitest=False):
    """Bound discovery to conventional source/test directories; never follow links."""
    path = checked(p.root, relative)
    if not path.is_dir():
        return False
    count = 0
    for current, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {"node_modules", "bin", "obj", ".git", "dist", "coverage", "TestResults"}
                         and not (Path(current) / d).is_symlink())
        for name in files:
            count += 1
            if count > 10000:
                raise ValueError("Testing discovery exceeded its bound")
            if re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name):
                rel = (Path(current) / name).relative_to(p.root).as_posix()
                value = p.read(rel)
                if not vitest or re.search(rb'(?:from\s+|import\s*)[\'"]vitest[\'"]', value or b""):
                    return True
    return False


def public_npm_inputs(p, value):
    # Do not pass private registry settings, workspace links or URL/git/file
    # dependencies to a new lock-resolution operation.
    if p.exists(".npmrc") or p.exists(APP + "/.npmrc") or any(value.get(k) for k in ("workspaces", "overrides", "resolutions")):
        return False
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        entries = value.get(section, {})
        if not isinstance(entries, dict) or any(not isinstance(v, str) or not re.fullmatch(r"[0-9vVxX*~^<>=| .+a-zA-Z-]+", v)
                                               for v in entries.values()):
            return False
    lock = p.obj(APP + "/package-lock.json")
    if not lock or lock.get("lockfileVersion") not in (2, 3) or not isinstance(lock.get("packages"), dict):
        return False
    for item in lock["packages"].values():
        if not isinstance(item, dict) or item.get("link"):
            return False
        resolved = item.get("resolved")
        if resolved and (not isinstance(resolved, str) or not resolved.startswith("https://registry.npmjs.org/")):
            return False
    return True


def native_task(name, command, args, after=()):
    task = dict(label="Project: " + name, type="shell" if command == "npm" else "process",
                command=command, args=args, options={"cwd": "${workspaceFolder}"}, problemMatcher=[])
    if after:
        task.update(dependsOn=list(after), dependsOrder="sequence")
    return task


def front_plan(p, recipe, ordinary):
    package = p.obj(APP + "/package.json")
    if package is None:
        return None
    scripts = package.get("scripts", {})
    deps = {**package.get("dependencies", {}), **package.get("devDependencies", {})}
    if not isinstance(scripts, dict) or any(not isinstance(v, str) for v in scripts.values()):
        raise ValueError("Unsupported frontend scripts")
    react = {"react", "react-dom", "vite", "@vitejs/plugin-react"} <= deps.keys()
    actual = source_tests(p, APP + "/src")
    other_tests = source_tests(p, APP + "/tests")
    existing_config = any(p.exists(APP + "/" + name) for name in
                          ("vitest.config.ts", "vitest.config.js", "vitest.config.mts", "vitest.config.mjs",
                           "vitest.config.cts", "vitest.config.cjs", "jest.config.ts", "jest.config.js",
                           "jest.config.mjs", "jest.config.cjs", "jest.config.json"))
    native = scripts.get("test:node")
    normal = scripts.get("test")
    canonical_tooling = (all(deps.get(k) == v for k, v in frontend.DEPS.items()) and
                         p.read(FRONT_CONFIG) == frontend.FILES["vitest.config.ts"].encode() and
                         p.present(FRONT_GUIDE))
    if canonical_tooling and not actual:
        p.result("frontend", "PRESERVED", "Canonical testing infrastructure present; application assertions remain pending")
        return dict(unit=None, node=bool(native), coverage=False, canonical=False, starter=False, build="build" in scripts)
    if canonical_tooling and actual and source_tests(p, APP + "/src", vitest=True) and not (set(frontend.SCRIPTS) & scripts.keys()):
        package["scripts"] = {**scripts, **frontend.SCRIPTS}
        p.put(APP + "/package.json", encoded(package))
        scripts = package["scripts"]
        normal = scripts["test"]
        p.result("frontend commands", "ADD", "Canonical native test commands for existing application assertions")
    has_vitest = "vitest" in deps and normal == "vitest run" and actual
    has_node = isinstance(normal, str) and re.fullmatch(r"node --test(?: [A-Za-z0-9_./* -]+)?", normal) is not None
    if has_vitest:
        coverage = ("@vitest/coverage-v8" in deps and scripts.get("test:coverage") == "vitest run --coverage")
        canonical = p.read(FRONT_CONFIG) == frontend.FILES["vitest.config.ts"].encode() and p.present(FRONT_GUIDE)
        p.result("frontend", "PRESERVED", "Existing Vitest tests and configuration retained")
        if not coverage:
            p.result("frontend coverage", "PENDING", "Preserve current coverage configuration; use compatible provider/version")
        return dict(unit="test", node=bool(native), coverage=coverage, canonical=canonical,
                    starter=p.read(APP + "/src/App.test.tsx") == frontend.FILES["src/App.test.tsx"].encode()
                    and b"count is {count}" in (p.read(APP + "/src/App.tsx") or b""),
                    build="build" in scripts)
    if has_node or native:
        p.result("frontend native Node", "PRESERVED", "Existing Node tests retained")
    if not react:
        p.result("frontend", "PRESERVED" if normal or native else "NOT_APPLICABLE",
                 "Non-React/Vite framework or custom frontend retained")
        return dict(unit="test" if has_node else None, node=bool(native), coverage=False,
                    canonical=False, starter=False, build="build" in scripts)
    if any(name in deps for name in ("vitest", "jest", "@jest/core", "mocha", "ava", "@playwright/test", "cypress")) or existing_config or actual or (normal and not has_node) or (other_tests and not (has_node or native)):
        p.result("frontend", "CONFLICT", "Existing tests, framework or custom test configuration preserved; review missing capabilities")
        return dict(unit="test" if has_node else None, node=bool(native), coverage=False,
                    canonical=False, starter=False, build="build" in scripts)
    if not ordinary or recipe not in ("react-vite", "dotnet-react-sqlite"):
        p.result("frontend", "PENDING", "Unrecognized or protected generation; review application-specific test setup")
        return dict(unit="test" if has_node else None, node=bool(native), coverage=False,
                    canonical=False, starter=False, build="build" in scripts)
    app = p.read(APP + "/src/App.tsx")
    vite = p.read(APP + "/vite.config.ts")
    if not app or not vite or not public_npm_inputs(p, package):
        p.result("frontend", "CONFLICT", "Missing or custom package/Vite/registry inputs; preserved")
        return dict(unit="test" if has_node else None, node=bool(native), coverage=False,
                    canonical=False, starter=False, build="build" in scripts)
    # Do not introduce a second framework over an existing alternative script.
    # A separate canonical test:node script is explicitly supported by Bootstrap.
    if set(frontend.SCRIPTS) & scripts.keys() - ({"test"} if has_node else set()):
        p.result("frontend", "PENDING", "Preserve existing test scripts; choose conflicting component tooling explicitly")
        return dict(unit="test" if has_node else None, node=bool(native), coverage=False,
                    canonical=False, starter=False, build="build" in scripts)
    if any(p.exists(name) for name in frontend.markers()):
        p.result("frontend", "CONFLICT", "Existing starter test path preserved")
        return dict(unit=None, node=bool(native), coverage=False, canonical=False, starter=False, build="build" in scripts)
    # Generation-time counter anchors do not establish that an existing
    # application has no additional effects. Introduce the compatible
    # framework, never inject or rewrite application assertions/source.
    inputs = [APP + "/package.json", APP + "/package-lock.json"]
    outputs = [APP + "/package.json", APP + "/package-lock.json", FRONT_CONFIG, FRONT_GUIDE]
    p.reserve(dict(kind="frontend", inputs=inputs), outputs)
    p.result("frontend", "ADD", "Canonical Vitest/RTL and V8 coverage; application-specific assertions remain pending")
    p.result("frontend tests", "PENDING", "No sample/empty passing suite; add meaningful application tests before normal CI")
    return dict(unit="test" if has_node else None, node=bool(native), coverage=False, canonical=False,
                starter=False, build="build" in scripts)


def safe_csproj(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return False
    if root.tag != "Project" or root.attrib != {"Sdk": "Microsoft.NET.Sdk.Web"}:
        return False
    allowed = {"Project", "PropertyGroup", "ItemGroup", "TargetFramework", "Nullable", "ImplicitUsings",
               "PackageReference", "InvariantGlobalization", "TreatWarningsAsErrors",
               "RestorePackagesWithLockFile", "RestoreLockedMode"}
    for element in root.iter():
        if element.tag not in allowed:
            return False
        if element.tag == "PackageReference":
            if set(element.attrib) != {"Include", "Version"} or not re.fullmatch(r"[A-Za-z0-9_.-]+", element.attrib["Include"]) or not re.fullmatch(r"[\[\](),0-9. -]+", element.attrib["Version"]):
                return False
        elif element is not root:
            if element.attrib:
                return False
            if element.tag in {"Nullable", "ImplicitUsings"} and element.text not in ("enable", "disable"):
                return False
            if element.tag in {"InvariantGlobalization", "TreatWarningsAsErrors", "RestorePackagesWithLockFile", "RestoreLockedMode"} and element.text not in ("true", "false"):
                return False
    return root.findtext("./PropertyGroup/TargetFramework") == "net10.0" and all(
        x.text == "net10.0" for x in root.iter("TargetFramework"))


def backend_plan(p, recipe, ordinary, household):
    app = "ProjectForgeAuth.Api" if household else {"dotnet-react-sqlite": "App.Api", "dotnet-blazor-sqlite": "App.Web"}.get(recipe)
    if not app:
        # Recognize the conventional native test projects without imposing a new recipe.
        app = next((name for name in backend.APP_NAMES if p.exists(backend.app_project(name))), None)
    unit = "tests/App.UnitTests/App.UnitTests.csproj"
    integration = "tests/App.IntegrationTests/App.IntegrationTests.csproj"
    unit_data, integration_data = p.read(unit), p.read(integration)
    if unit_data or integration_data:
        def real_test(data, rel):
            if not data:
                return False
            try:
                xml = ET.fromstring(data)
            except ET.ParseError:
                return False
            return (b"Microsoft.NET.Test.Sdk" in data or xml.findtext(".//IsTestProject") == "true") and any(
                p.present(rel + "/" + name) for name in ("StarterTests.cs", "UnitTests.cs", "IntegrationTests.cs"))
        # Existing canonical paths and source files are owned by the Project.
        # A test project can use any framework; never replace its configuration.
        has_unit = real_test(unit_data, "tests/App.UnitTests")
        has_integration = real_test(integration_data, "tests/App.IntegrationTests")
        settings = p.present(BACK_SETTINGS)
        complete = bool(has_unit and has_integration and settings and p.present("Project.sln") and
                        p.present("tests/App.UnitTests/packages.lock.json") and p.present("tests/App.IntegrationTests/packages.lock.json"))
        coverage = bool(complete and b"coverlet.collector" in unit_data and b"coverlet.collector" in integration_data)
        p.result("backend", "PRESERVED", "Existing .NET test project(s) retained")
        if not complete:
            p.result("backend integration", "PENDING", "Existing noncanonical or partial test setup preserved; review commands and isolation")
        return dict(app=app, unit=has_unit, integration=has_integration, settings=settings,
                    canonical=complete, coverage=coverage, starter=False)
    if not app or not p.exists(backend.app_project(app)):
        return None
    data = p.read(backend.app_project(app))
    if not ordinary or app == backend.HOUSEHOLD_APP or not safe_csproj(data):
        p.result("backend", "PENDING", "Custom/protected .NET topology; preserve source and review test project integration")
        return None
    # Existing solutions remain unchanged. Only test-owned metadata and
    # locks are staged; unknown build/restore inputs still require review.
    if any(
        p.exists(prefix + name) for prefix in ("", "src/", "src/" + app + "/", "tests/")
        for name in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props", "NuGet.Config", "nuget.config")):
        p.result("backend", "CONFLICT", "Custom build/restore configuration preserved")
        return None
    if p.exists("tests"):
        tests = checked(p.root, "tests")
        if not tests.is_dir() or any(x.is_symlink() or x.suffix == ".csproj" for x in tests.rglob("*") if "node_modules" not in x.parts):
            p.result("backend", "CONFLICT", "Existing test projects preserved")
            return None
    markers = backend.markers(app)
    if any(p.exists(name) for name in markers if name not in {f"src/{app}/packages.lock.json", "Project.sln"}):
        p.result("backend", "CONFLICT", "Existing backend scaffold path preserved")
        return None
    program_path = f"src/{app}/Program.cs"
    program = p.read(program_path)
    if not program:
        return None
    inputs = [backend.app_project(app)]
    # An existing host may have acquired persistence/provider effects. Only
    # test project metadata/locks are added; no app source, runtime or suite
    # activation. Restore the test project references directly.
    outputs = [x for x in markers if not x.endswith("StarterTests.cs") and not x.endswith("TestAccess.cs") and x != "Project.sln"]
    sdk = p.obj("global.json")
    if sdk is not None:
        pin = sdk.get("sdk", {})
        if set(sdk) != {"sdk"} or not isinstance(pin, dict) or set(pin) - {"version", "rollForward", "allowPrerelease"} or not re.fullmatch(r"10\.0\.[0-9]+", str(pin.get("version", ""))) or pin.get("rollForward", "patch") not in {"patch", "latestPatch", "feature", "latestFeature", "minor", "latestMinor", "disable"}:
            p.result("backend", "CONFLICT", "Custom SDK selection retained")
            return None
        inputs.append("global.json")
    lock = f"src/{app}/packages.lock.json"
    old_lock = p.read(lock)
    if old_lock is not None:
        outputs.remove(lock)  # preserve existing app lock and compare staged identity
        inputs.append(lock)
    p.reserve(dict(kind="backend", app=app, inputs=inputs, existingLock=old_lock is not None), outputs)
    p.result("backend", "ADD", "Canonical xUnit/API test projects and locked dependencies; application-specific assertions remain pending")
    p.result("backend tests", "PENDING", "Test projects only; author isolated application assertions and integrate the normal solution/CI when ready")
    return dict(app=app, unit=False, integration=False, settings=True, canonical=False, coverage=False, starter=False)


def browser_plan(p, recipe, ordinary, front, back):
    package = p.obj("tests/browser/package.json")
    if package is not None:
        scripts = package.get("scripts", {})
        deps = package.get("devDependencies", {})
        has_browser = scripts.get("test:browser") == "playwright test --project=chromium" and "@playwright/test" in deps
        has_access = scripts.get("test:accessibility") == "playwright test --project=accessibility" and "axe-core" in deps
        p.result("browser", "PRESERVED", "Existing browser test package retained")
        if not has_browser or not has_access:
            p.result("browser/accessibility", "PENDING", "Preserve custom test setup; review native command binding")
        canonical = bool(has_browser and has_access and p.present("tests/browser/package-lock.json") and
                         all(p.read("tests/browser/" + name) == (ASSETS / "browser_testing_assets" / name).read_bytes()
                             for name in ("fixtures.mjs", "playwright.config.mjs")) and
                         p.present("tests/browser/specs/starter.browser.spec.mjs") and
                         p.present("tests/browser/specs/starter.accessibility.spec.mjs"))
        if not canonical:
            p.result("browser isolation", "PENDING", "Custom browser configuration preserved; verify isolated host before adding bindings")
        return dict(browser=has_browser and canonical, access=has_access and canonical, canonical=canonical)
    if p.exists("tests/browser") or any(p.exists(APP + "/" + x) for x in ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs", "cypress.config.ts", "cypress.config.js")):
        p.result("browser", "CONFLICT", "Existing browser configuration or partial package preserved")
        return None
    # Existing applications require their own explicit isolated host/fixture.
    # Reuse the pinned package/config only, not a starter test that would
    # launch an unreviewed application or assume its UI.
    applicable = (ordinary and ((recipe in ("react-vite", "dotnet-react-sqlite") and front is not None)
                               or (recipe == "dotnet-blazor-sqlite" and back is not None)))
    if not applicable:
        if recipe in ("react-vite", "dotnet-react-sqlite", "dotnet-blazor-sqlite"):
            p.result("browser", "PENDING", "Application-specific isolated host and meaningful browser assertions required")
        return None
    # An existing workflow may deliberately defer a missing browser package.
    # Do not activate that conditional command before isolated specs exist.
    workflow_dir = checked(p.root, ".github/workflows")
    if workflow_dir.is_dir():
        for candidate in sorted(workflow_dir.iterdir()):
            if candidate.suffix in {".yml", ".yaml"}:
                data = p.read(candidate.relative_to(p.root).as_posix())
                if data and (b"tests/browser" in data or b"test:browser" in data or b"test:accessibility" in data):
                    p.result("browser", "CONFLICT", "Existing browser workflow preserved; review isolation and missing package together")
                    return None
    for name in (".gitignore", "package-lock.json", "playwright.config.mjs"):
        source = "gitignore.template" if name == ".gitignore" else name
        p.put("tests/browser/" + name, (ASSETS / "browser_testing_assets" / source).read_bytes())
    package = json.loads((ASSETS / "browser_testing_assets/package.json").read_bytes())
    package["scripts"] = {k: v for k, v in package["scripts"].items() if k not in {"test:browser", "test:accessibility"}}
    p.put("tests/browser/package.json", encoded(package))
    p.put("tests/browser/README.md", b"# Browser testing\n\nCanonical pinned Chromium and axe-core infrastructure only. Add an application-owned isolated loopback fixture and meaningful browser/accessibility specs before binding or running the suites. Do not connect to developer or Production data or providers. Browser installation remains explicit: npm ci, then npm run browser:install in this folder. No browser or accessibility acceptance has been performed.\n")
    p.result("browser/accessibility", "ADD", "Canonical pinned test-owned browser package; isolated host and meaningful specs pending")
    return None


def has_other_tests(p):
    root_package = p.obj("package.json", {})
    if root_package.get("scripts", {}).get("test") or any(p.exists(name) for name in ("pytest.ini", "tox.ini", "conftest.py", "tests/test.py")):
        return True
    folder = checked(p.root, "tests")
    if folder.is_dir():
        for child in folder.iterdir():
            if child.name in {"App.UnitTests", "App.IntegrationTests", "browser", "BackendTesting.md", "Backend.runsettings"}:
                continue
            if child.name not in {".gitignore", "README.md"}:
                return True
    return False


def task_plan(p, front, back, web, ordinary):
    tasks = p.obj(TASKS, {"version": "2.0.0", "tasks": []})
    rows = tasks.get("tasks")
    if not isinstance(rows, list) or any(not isinstance(x, dict) or not isinstance(x.get("label"), str) for x in rows):
        raise ValueError("Unsupported VS Code task configuration")
    def short(label):
        return re.sub(r"^(project|foundation|project forge|source):\s*", "", label.strip().lower())
    existing = {}
    for index, task in enumerate(rows):
        existing.setdefault(short(task["label"]), []).append(index)
    changes = []
    repaired = 0
    def add(name, command, args, after=(), *, repair_native=False):
        nonlocal repaired
        proposed = native_task(name, command, args, after)
        matches = existing.get(name, [])
        if repair_native and any(x is None for x in after):
            p.result("task " + name, "PENDING", "No safe frontend build binding; existing tasks retained for review")
            return None
        if matches:
            if len(matches) == 1:
                index = matches[0]
                if rows[index] == proposed:
                    return proposed["label"]
                if repair_native and rows[index] == native_task(name, command, args):
                    rows[index] = proposed
                    repaired += 1
                    return proposed["label"]
            p.result("task " + name, "PRESERVED", "Existing task retained; no implicit dependency on custom task")
            return None
        if any(x is None for x in after):
            p.result("task " + name, "PENDING", "Required task has custom binding")
            return None
        changes.append(proposed)
        return proposed["label"]
    normal = []
    front_unit = None
    if front:
        scripts = p.obj(APP + "/package.json").get("scripts", {})
        node_unit = front["unit"] and scripts.get(front["unit"]) != "vitest run"
        needs_build = node_unit or front["node"]
        build = None
        if scripts.get("build", "").strip() and (front["canonical"] or needs_build):
            build = add("test frontend build", "npm", ["run", "build", "--prefix", APP])
        if front["unit"]:
            front_unit = add("test frontend" if back and back["unit"] else "test unit", "npm",
                             (["test"] if front["unit"] == "test" else ["run", front["unit"]]) + ["--prefix", APP],
                             (build,) if node_unit else (), repair_native=bool(node_unit))
            normal.append(front_unit)
        if front["node"]:
            normal.append(add("test native node", "npm", ["run", "test:node", "--if-present", "--prefix", APP],
                              (build,), repair_native=True))
        if front["canonical"] and front["build"] and not needs_build:
            normal.append(build)
    if back:
        settings = ["--settings", BACK_SETTINGS] if back["settings"] else []
        if back["unit"]:
            label = add("test unit", "dotnet", ["test", "tests/App.UnitTests/App.UnitTests.csproj", *settings, "--no-restore"],
                        (front_unit,) if front and front["unit"] else ())
            if front_unit in normal:
                normal.remove(front_unit)
            normal.append(label)
        if back["integration"]:
            normal.append(add("test integration", "dotnet", ["test", "tests/App.IntegrationTests/App.IntegrationTests.csproj", *settings, "--no-restore"]))
    # Only claim an aggregate for the canonical normal suite. An existing
    # legacy Test or custom aggregate is preserved; do not guess its scope.
    extra = has_other_tests(p) or any(t.get("group") == "test" or (isinstance(t.get("group"), dict) and t["group"].get("kind") == "test") for t in rows)
    if ordinary and normal and not extra and not existing.get("test") and p.present(CHECKER) and (
        (not front or front["canonical"]) and (not back or back["canonical"])):
        add("test all", "python", [CHECKER], tuple(normal))
    elif normal and not existing.get("test all"):
        p.result("test all", "PENDING", "Preserve existing aggregate/mandatory validation; review full suite scope")
    if front and front["coverage"]:
        fc = add("test frontend coverage" if back and back["coverage"] else "test coverage",
                 "npm", ["run", "test:coverage", "--prefix", APP])
    else:
        fc = None
    if back and back["coverage"]:
        add("test coverage", "dotnet", ["test", "Project.sln", "--settings", BACK_SETTINGS,
            "--no-restore", "--collect", "XPlat Code Coverage"], (fc,) if front and front["coverage"] else ())
    if web:
        if web["browser"]:
            add("test browser", "npm", ["run", "test:browser", "--prefix", "tests/browser"])
        if web["access"]:
            add("test accessibility", "npm", ["run", "test:accessibility", "--prefix", "tests/browser"])
    if changes or repaired:
        tasks["tasks"] = rows + changes
        p.put(TASKS, encoded(tasks))
        p.result("VS Code tasks", "ADD",
                 f"{len(changes)} new bindings; {repaired} exact legacy bindings repaired; customized tasks preserved")
    elif normal or web:
        p.result("VS Code tasks", "PRESERVED", "No safe missing native binding")
    recommendations = []
    if front and front["unit"] == "test" and front["coverage"]:
        recommendations.append("Vitest.explorer")
    if back and (back["unit"] or back["integration"]):
        recommendations.append("ms-dotnettools.csdevkit")
    if web and web["browser"]:
        recommendations.append("ms-playwright.playwright")
    if recommendations:
        data = p.obj(EXTENSIONS, {"recommendations": []})
        old = data.get("recommendations", [])
        if not isinstance(old, list) or any(not isinstance(x, str) for x in old):
            raise ValueError("Unsupported extension recommendations")
        added = [x for x in recommendations if x.lower() not in {y.lower() for y in old}]
        if added:
            data["recommendations"] = old + added
            p.put(EXTENSIONS, encoded(data))


def coverage_ci(front, back):
    commands, paths = [], []
    if back and back["coverage"]:
        commands.append('dotnet test Project.sln --no-build --settings tests/Backend.runsettings --collect "XPlat Code Coverage"')
        paths.append("tests/**/TestResults/**/coverage.cobertura.xml")
    if front and front["coverage"]:
        commands.append("npm run test:coverage --prefix web/app")
        paths.append("web/app/coverage/")
    if not commands:
        return ""
    return ("      - name: Selected coverage validation\n"
            "        if: github.event_name == 'workflow_dispatch' && inputs.browser_validation == 'coverage'\n"
            "        shell: bash\n        run: |\n          set -euo pipefail\n" +
            "".join("          " + x + "\n" for x in commands) +
            "      - name: Retain selected coverage reports\n"
            "        if: always() && github.event_name == 'workflow_dispatch' && inputs.browser_validation == 'coverage'\n"
            "        uses: actions/upload-artifact@v4\n        with:\n          name: coverage-reports\n          path: |\n" +
            "".join("            " + x + "\n" for x in paths) +
            "          retention-days: 7\n          if-no-files-found: error\n")


def ci_plan(p, front, back, web, ordinary):
    raw = p.read(CI)
    if raw is None:
        return
    env = p.obj("DEV_ENVIRONMENT.json", {})
    mode = env.get("developerModes", {}).get("applicationValidation")
    if mode == "local-only":
        p.result("CI", "PRESERVED", "Local-only application validation policy retained")
        return
    if not ordinary or mode != "ci-and-local":
        p.result("CI", "PENDING", "Custom or unrecognized CI retained")
        return
    text = raw.decode()
    marker = "      - name: Build/test active scaffold\n        shell: bash\n        run: |\n"
    trigger = "    branches: [main]\n"
    if not text.startswith("name: CI\n\non:\n  pull_request:\n  push:\n") or text.count(marker) != 1 or "Verify exact Project Forge package baseline" not in text:
        p.result("CI", "CONFLICT", "Unrecognized generated workflow preserved")
        return
    fragments = json.loads((ASSETS / "ci-fragments.json").read_bytes())
    n = fragments["normal"]
    # Only replace exact canonical predecessor lines; do not reconstruct
    # customized commands or alter unrelated CI steps and mandatory checks.
    pairs = []
    if front and front["canonical"]:
        pairs.append((n["frontendBefore"], n["frontendAfter"]))
    if back and back["canonical"] and back["app"]:
        solution = (p.read("Project.sln") or b"").decode("utf-8-sig")
        references = re.findall(r'^Project\("[^"]+"\) = "[^"]+", "([^"]+\.csproj)"', solution, re.M | re.I)
        expected = {backend.app_project(back["app"]), "tests/App.UnitTests/App.UnitTests.csproj", "tests/App.IntegrationTests/App.IntegrationTests.csproj"}
        if {x.replace("\\", "/") for x in references} != expected:
            p.result("CI", "CONFLICT", "Existing solution project set differs; preserve mandatory validation")
            return
        if back["app"] == backend.HOUSEHOLD_APP:
            pairs.append((n["householdBefore"], n["householdAfter"]))
        else:
            pairs.append((n["backendBefore"], n["backendAfter"].replace("{app}", backend.app_project(back["app"]))))
    for before, after in pairs:
        old, new = "          " + before + "\n", "          " + after + "\n"
        if text.count(new) == 1:
            continue
        if text.count(old) != 1 or old not in text.split(marker, 1)[1].split("\n      - ", 1)[0]:
            p.result("CI", "CONFLICT", "Existing build/test command differs; preserve entire workflow")
            return
        text = text.replace(old, new)
    # Optional quality tooling must not suppress an already recognized normal
    # build/test integration when neither optional capability is available.
    coverage = coverage_ci(front, back)
    if (front and front["canonical"] or back and back["canonical"]) and (coverage or (web and web["canonical"])):
        dispatch, browser_ci = fragments["dispatch"], fragments["browser"]
        if not web or not web["canonical"]:
            dispatch = dispatch.replace("Optional browser/accessibility or coverage validation", "Optional coverage validation").replace("default: browser", "default: coverage").replace("[browser, accessibility, both, coverage]", "[coverage]")
            browser_ci = ""
        previous_dispatch = dispatch.replace(" or coverage", "").replace(", coverage]", "]")
        previous_browser = browser_ci.replace(" && inputs.browser_validation != 'coverage'", "")
        if dispatch in text and (not browser_ci or browser_ci in text):
            if coverage and browser_ci and "      - name: Selected coverage validation\n" not in text and text.endswith(browser_ci):
                text += coverage
        elif browser_ci and text.count(previous_dispatch) == 1 and text.endswith(previous_browser):
            text = text.replace(previous_dispatch, dispatch)[:-len(previous_browser)] + browser_ci + coverage
        elif "workflow_dispatch:" not in text and text.count(trigger) == 1:
            suffix = text.split(marker)[1]
            # A generated build step must be the last step, with no custom
            # jobs/steps after it, before appending native optional validation.
            if suffix and all(line.startswith("          ") for line in suffix.splitlines()):
                text = text.replace(trigger, trigger + dispatch, 1) + browser_ci + coverage
            else:
                p.result("CI", "PENDING", "Custom workflow tail retained; optional dispatch not added")
        else:
            p.result("CI", "PENDING", "Custom optional dispatch retained")
    if text.encode() != raw:
        p.put(CI, text.encode())
        p.result("CI", "ADD", "Recognized generated test commands/optional dispatch; existing mandatory checks retained")
    else:
        p.result("CI", "PRESERVED", "No safe missing generated CI command")


def plan(root):
    p = Plan(root)
    manifest = p.obj("PROJECT_BOOTSTRAP.json", {})
    generation = manifest.get("generation", {})
    recipe = manifest.get("stack", {}).get("recipe")
    scaffold = p.obj("SCAFFOLD_PLAN.json", {})
    recognized = bool(recipe in ("react-vite", "dotnet-react-sqlite", "dotnet-blazor-sqlite")
                      and generation.get("applicationScaffold", {}).get("strategy", "recipe") == "recipe")
    ordinary = bool(recognized and "runtimeAcceptance" not in scaffold and not p.exists("scripts/local.py"))
    household = bool(generation.get("householdAuth"))
    # No changes to an intentionally deferred or protected reference scaffold.
    if manifest and not ordinary:
        p.result("generation", "PENDING", "Deferred/custom/protected generation: preserve runtime and CI; only compatible test-owned tooling and existing native commands considered")
    def capability(name, operation):
        previous, jobs, rows = dict(p.writes), len(p.jobs), len(p.rows)
        try:
            return operation()
        except (ValueError, TypeError, OSError, KeyError, AttributeError):
            p.writes = previous
            p.jobs = p.jobs[:jobs]
            p.rows = p.rows[:rows]
            p.result(name, "CONFLICT", "Custom, incomplete or redirected configuration preserved")
            return None
    # Test-owned tooling without fixtures or activation is also safe for an
    # applicable protected generated frontend. Its runtime/CI stays untouched.
    front = capability("frontend", lambda: front_plan(p, recipe, recognized))
    back = capability("backend", lambda: backend_plan(p, recipe, ordinary, household))
    web = capability("browser", lambda: browser_plan(p, recipe, recognized, front, back))
    if front or back or web:
        try:
            # Plan task/config changes as a coherent slice; a JSONC/custom
            # file cannot be silently rewritten.
            before, rows = dict(p.writes), len(p.rows)
            task_plan(p, front, back, web, ordinary)
        except (ValueError, TypeError, OSError):
            p.writes = before
            p.rows = p.rows[:rows]
            p.result("VS Code", "CONFLICT", "Custom or redirected task/extension configuration preserved")
        try:
            ci_plan(p, front, back, web, ordinary)
        except (ValueError, TypeError, OSError):
            p.result("CI", "CONFLICT", "Custom or redirected workflow preserved")
    if p.jobs or any(name.startswith("tests/browser/") for name in p.writes):
        raw = p.read(".gitignore") or b""
        additions = [pattern for pattern in (b"**/TestResults/", b"/web/app/coverage/") if pattern not in raw.splitlines()]
        if additions:
            p.put(".gitignore", raw + (b"\n" if raw and not raw.endswith(b"\n") else b"") + b"\n# Application testing reports\n" + b"\n".join(additions) + b"\n")
    if not p.rows:
        p.result("application testing", "NOT_APPLICABLE", "No recognized materialized native testing capability")
    return p


def clean_env(temp):
    # Only existing tool discovery; never inherit application/provider/registry
    # secrets or project environment. Dependency resolution is scratch-only.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "DOTNET_ROOT") if k in os.environ}
    env.update(HOME=str(temp), USERPROFILE=str(temp), DOTNET_CLI_HOME=str(temp), CI="true",
               DOTNET_NOLOGO="1", DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false",
               DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER="1",
               MSBUILDDISABLENODEREUSE="1", npm_config_cache=str(temp / ".npm-cache"))
    return env


def run_native(cwd, args, env):
    # Never run a consumer script or a runtime. Captured tool output is not
    # emitted, because it could include machine paths or configuration.
    executable = shutil.which(args[0])
    if not executable:
        raise ValueError("Required native dependency tool unavailable: " + args[0])
    if os.name == "nt" and Path(executable).suffix.lower() in (".cmd", ".bat"):
        raise ValueError("Use normal Linux/WSL native dependency preparation")
    result = subprocess.run([executable, *args[1:]], cwd=cwd, env=env, check=False,
                            capture_output=True, text=True, timeout=180)
    if result.returncode:
        # Fixed phase and native diagnostic codes only, never raw stderr.
        codes = sorted(set(re.findall(r"\b(?:ERESOLVE|EBADENGINE|E404|ETARGET|ECONNRESET|ETIMEDOUT|NU[0-9]{4}|MSB[0-9]{4}|NETSDK[0-9]{4})\b", result.stdout + result.stderr)))
        phase = "NPM_LOCK" if args[0] == "npm" else "DOTNET_" + args[1].upper()
        raise ValueError("NATIVE_" + phase + ("_" + "_".join(codes[:5]) if codes else "_FAILED"))


def prepare_job(p, job):
    with tempfile.TemporaryDirectory(prefix="pf-testing-") as temp:
        scratch = Path(temp)
        stage = scratch / "project"
        stage.mkdir()
        for rel in job["inputs"]:
            data = p.read(rel)
            if data is None:
                raise ValueError("Testing input disappeared")
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        env = clean_env(scratch)
        if job["kind"] == "frontend":
            config = scratch / "npmrc"
            config.write_text("")
            global_config = scratch / "global-npmrc"
            global_config.write_text("")
            def lock_only(root):
                run_native(root, ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit",
                    "--no-fund", "--save-dev", "--save-exact", "--registry=https://registry.npmjs.org/",
                    "--userconfig", str(config), "--globalconfig", str(global_config),
                    *[f"{name}@{version}" for name, version in frontend.DEPS.items()]], env)
            app = stage / APP
            # No default script may activate existing --if-present CI before assertions exist.
            (stage / FRONT_CONFIG).write_text(frontend.FILES["vitest.config.ts"], encoding="utf-8")
            (stage / FRONT_GUIDE).write_text(frontend.GUIDE +
                "\nExisting application: infrastructure only. Add meaningful application tests before declaring test scripts or enabling normal CI; use npm exec vitest run after authoring tests. No starter assertions or empty-suite PASS.\n", encoding="utf-8")
            lock_only(app)
            package = json.loads((stage / APP / "package.json").read_bytes())
            lock = json.loads((stage / APP / "package-lock.json").read_bytes())
            if any(package.get("devDependencies", {}).get(k) != v or lock.get("packages", {}).get("node_modules/" + k, {}).get("version") != v
                   for k, v in frontend.DEPS.items()):
                raise ValueError("Exact canonical frontend dependency locks not observed")
            old_package = json.loads(p.read(APP + "/package.json"))
            old_lock = json.loads(p.read(APP + "/package-lock.json"))
            for section in ("dependencies", "devDependencies", "scripts"):
                if any(package.get(section, {}).get(k) != v for k, v in old_package.get(section, {}).items()):
                    raise ValueError("Existing package dependency or script changed")
            for name, old in old_lock.get("packages", {}).items():
                if name and any(lock.get("packages", {}).get(name, {}).get(k) != old.get(k) for k in ("version", "resolved", "integrity")):
                    raise ValueError("Existing locked dependency identity changed")
        else:
            app = job["app"]
            nuget = scratch / "NuGet.Config"
            nuget.write_text('<?xml version="1.0" encoding="utf-8"?><configuration><packageSources><clear/><add key="nuget.org" value="https://api.nuget.org/v3/index.json"/></packageSources></configuration>')
            def dotnet(root, *args):
                extra = ["--disable-build-servers", "--configfile", str(nuget)] if args[0] == "restore" else []
                run_native(root, ["dotnet", *args, *extra], env)
            for name, integration in (("App.UnitTests", False), ("App.IntegrationTests", True)):
                target = stage / "tests" / name / (name + ".csproj")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(backend._project(app, integration), encoding="utf-8")
            (stage / BACK_SETTINGS).write_text("<RunSettings><RunConfiguration><TreatNoTestsAsError>true</TreatNoTestsAsError></RunConfiguration></RunSettings>\n")
            (stage / "tests/BackendTesting.md").write_text("# Backend testing\n\nCanonical xUnit and API test infrastructure; application assertions are pending. Add isolated meaningful tests before integrating the normal solution/CI. Use dotnet test on the test projects with tests/Backend.runsettings and optional XPlat Code Coverage. Never test against developer or Production data. Commit the NuGet locks.\n")
            # Restore the exact test projects directly. No temporary solution
            # is needed, and existing consumer solutions stay untouched.
            for name in backend.TEST_NAMES:
                dotnet(stage, "restore", f"tests/{name}/{name}.csproj", "--use-lock-file")
            if job["existingLock"]:
                rel = f"src/{app}/packages.lock.json"
                if json.loads((stage / rel).read_bytes()) != json.loads(p.read(rel)):
                    raise ValueError("Existing application dependency lock differs; preserve it")
        return {name: (stage / name).read_bytes() for name in job["outputs"]}


def main():
    verify_assets()
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("plan", "prepare"):
        raise ValueError("Testing companion requires plan or prepare")
    root = Path(sys.argv[2]).absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Unsafe Project root")
    p = plan(root)
    public = p.public()
    if sys.argv[1] == "plan":
        print(json.dumps(public))
        return
    if len(sys.argv) != 4 or sys.argv[3] != public["fingerprint"]:
        raise ValueError("Testing plan changed; preview again")
    writes = dict(p.writes)
    for job in p.jobs:
        writes.update(prepare_job(p, job))
    if plan(root).public() != public:
        raise ValueError("Testing inputs changed during preparation; preview again")
    print(json.dumps(dict(fingerprint=public["fingerprint"], writes=[
        dict(path=name, before=p.reads[name], content=base64.b64encode(value).decode("ascii"))
        for name, value in sorted(writes.items())])))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, ET.ParseError) as error:
        # Fixed diagnostic vocabulary; no arbitrary process output or paths.
        known = {"Existing locked dependency identity changed": "EXISTING_NPM_LOCK_CHANGED",
                 "Existing package dependency or script changed": "EXISTING_NPM_INPUT_CHANGED",
                 "Exact canonical frontend dependency locks not observed": "NPM_PIN_MISMATCH",
                 "Existing application dependency lock differs; preserve it": "EXISTING_NUGET_LOCK_CHANGED",
                 "Testing inputs changed during preparation; preview again": "INPUT_CHANGED",
                 "Testing plan changed; preview again": "PLAN_CHANGED"}
        code = known.get(str(error), "INPUT_OR_PREPARATION_UNAVAILABLE")
        if re.fullmatch(r"NATIVE_(?:NPM_LOCK|DOTNET_(?:NEW|SLN|RESTORE))(?:_(?:FAILED|ERESOLVE|EBADENGINE|E404|ETARGET|ECONNRESET|ETIMEDOUT|NU[0-9]{4}|MSB[0-9]{4}|NETSDK[0-9]{4})){1,5}", str(error)):
            code = str(error)
        print("APPLICATION_TESTING_REFUSED " + code, file=sys.stderr)
        raise SystemExit(2)
