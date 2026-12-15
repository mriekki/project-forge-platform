# Browser and accessibility tests

This test-owned package is independent of the application runtime. Ordinary
setup, unit tests, builds and PR CI do not install browsers. Use Linux/WSL,
Node 22.12+ (the React recipe already pins Node), and the existing application
SDK. From the Project root after scaffold:

- React: npm ci --prefix web/app
- Blazor: dotnet restore Project.sln --locked-mode

Then from tests/browser:

    npm ci
    npm run browser:install
    npm run test:browser
    npm run test:accessibility
    npm run test:report

For a fresh Linux CI runner, use npx playwright install --with-deps chromium
instead of browser:install. Install OS dependencies only when needed. The
Playwright VS Code extension (ms-playwright.playwright) is optional; select
this package's playwright.config.mjs for individual run/debug. No AI needed.

The actual React build is served from a temporary loopback-only listener.
Blazor starts its ordinary SDK host from a disposable publish directory,
without appsettings or inherited application settings. Household/Feedback
React smoke covers the frontend, not real OAuth or a running protected backend.
The fixture owns its server, uses an OS-selected port and fresh contexts;
it never attaches to an existing Project, uses persistent databases, or
invokes protected local-serve. Default starter browser requests are limited
to the fixture origin; the fixture is not a security sandbox for arbitrary
application code. When evolving the app, explicitly supply isolated test
data/configuration and keep all provider calls synthetic. Never point these
tests at development/Production data or credentials.

The offline test disables actual Chromium networking, proves a failed
uncached request and usable in-memory UI, then restores networking and
proves a new successful request. It does not implement a service worker,
cached reload, offline persistence or sync. For an intentionally adopted PWA
offline feature, extend tests with a fresh context allowing service workers,
wait for controller readiness, use authorized synthetic data, verify offline
reload/cached reads, pending writes, reconnect replay and conflict handling
as applicable. Preserve existing Node/IndexedDB/API tests. Real physical
iPhone/iPad acceptance remains separate Production acceptance.

Accessibility runs separately. Open the Playwright HTML report and the
attached axe-results.json for rules, selectors, impact and remediation.
Violations are informational; failed execution/empty discovery is a test
failure. Automated scans are not compliance certification; also test keyboard
navigation and relevant screen-reader flows manually. Reports are ignored.

For CI-and-local Projects, explicitly dispatch CI and select browser,
accessibility, both, or coverage (coverage does not install Chromium). Routine PRs do not run/install Chromium. Local-only
Projects retain their existing policy. No new mandatory quality gate.
