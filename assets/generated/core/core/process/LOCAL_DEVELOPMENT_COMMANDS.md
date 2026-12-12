# Local Development Command Contract

## Principle

Project Forge Core is generic; each executable Project should become deterministic.

For a recipe that generates a runnable foundation, generation must supply the Project-owned developer commands with that foundation; do not defer their creation to the first product work item. Bootstrap owns recipe-specific generation, while Core stays stack-neutral. For intentionally deferred or previously generated application scaffolds, the first foundational Engineering Enabler or equivalent establishes the same contract when executable topology becomes available.

This contract does not require literal `build.ps1` or `run.ps1` files and does not introduce a `PROJECT_COMMANDS.json` registry. A repository-owned command may be a wrapper script, package/task script, Compose command, build-tool target, Make target, or another deterministic command already owned by the Project.

## Establishment

At generation time for a runnable recipe, or when the first foundational Engineering Enabler makes a deferred application executable, establish the normal local developer contract as applicable:

```text
Build ........ authoritative Project-owned build command
Run .......... authoritative Project-owned developer runtime command
Persistence .. runtime-associated developer persistence, when applicable
Stop ......... how the normal developer runtime is stopped
Restart ...... how the same runtime resumes with existing persistence
Status ....... non-mutating runtime and persistence evidence
Debug ........ supported developer-controlled debugging entry point
Test ......... isolated repository-owned test command
Recovery ..... explicit refusal and safe operator recovery path
Readiness .... what proves the selected runtime is actually ready
Transport .... required local HTTP/HTTPS/authentication properties when applicable
```

If application scaffolding or runtime is intentionally deferred, do not create placeholder commands merely to satisfy this contract. Ecosystem-native inference may remain a temporary fallback until executable topology exists.

## Default runtime and persistence

For Feature Brief and Engineering Enabler implementation/validation, use the established Project-owned local developer runtime and its associated persistence by default unless the developer explicitly selects a supported alternative.

When the Project defines a local container and associated database as its developer topology, that container/database pair is the default. Do not silently substitute a native process or separate checkout database merely because an ecosystem-native command is easier to invoke.

A deliberately stopped, previously initialized runtime is an ordinary start case when the Project's own start command verifies the same owned persistence and transport prerequisites. Missing resources, stale/incompatible state or missing/pending schema prerequisites require `/setup local` or the repository-owned repair workflow. Do not bypass the problem by selecting another runtime/database.

An explicit developer selection may authorize a supported alternative within the relevant operation's existing boundaries. Once selected, inspect and operate only against that runtime and its persistence.

Automated tests remain separate: preserve isolated/disposable test databases or runtimes required by the repository's test contract. Never redirect tests into mutable developer data merely to reuse the developer run contract.

## Disposable validation resource reconciliation

Normal Stop preserves the prepared developer runtime and its owned persistence for Restart. Do not reinterpret ordinary Stop as retirement or change the Project's normal lifecycle.

For an agent-created disposable validation runtime, retain enough exact ownership information in the existing work/validation evidence at creation: checkout and Compose/project identity (when applicable), exact resource identifiers, intended lifetime, persistence/evidence to preserve and the existing supported cleanup command. No new registry is needed.

At completion or safe failure/abort, reconcile that exact disposable scope before removing an authorized disposable checkout or directory. Prefer the existing repository-owned cleanup operation or a verified exact scoped native Compose/Docker operation. When already authorized and safe, retire only verified obsolete disposable containers and their owned unattached networks where appropriate; confirm the resources are no longer in use and that removing them cannot remove or orphan needed persistence/evidence or recreate retired host paths. Never use a global prune, a broad name match, or an implicit volume/data deletion. Preserve developer/runtime data, enrollment/backup/control evidence, credentials, trust, primary runtime and other sessions. Do not automatically remove persistent resources. If ownership, active use, evidence disposition or authority is uncertain, retain the resources and report their exact scope, reason and next action. Follow the existing `/deliver` worktree reconciliation and separate recovery/destructive authorization rules; this is not new cleanup permission.

## Build command lifecycle

`/build` prefers the established Project-owned build command. Once that command exists, it is authoritative for the normal build target; a failing or stale wrapper is a Project contract problem, not permission to silently bypass it with framework-native fallback.

Where practical, CI should invoke the same underlying repository-owned build entry point so local and CI build semantics do not drift.

A work item that materially changes build topology should assess and update the build contract in the same accepted change. Examples include:

- changing build systems or package managers;
- splitting/combining application components;
- changing generated artifacts or build outputs;
- moving from native build orchestration to containerized build orchestration;
- changing required build-time configuration or dependency preparation.

## Run command lifecycle

`/run` prefers the established Project-owned runtime and associated persistence. A work item that materially changes local runtime topology should assess and update the run contract in the same accepted change. Examples include:

- native/container topology changes;
- frontend/backend composition changes;
- persistence engine/path/volume changes;
- launch-profile or port changes;
- HTTP/HTTPS or authentication transport changes;
- required initialization/migration/readiness behavior;
- stop/cleanup mechanics.

The run command must not hide setup or destructive repair. `/run` may perform read-only prerequisite checks and start the already prepared runtime, including its documented non-destructive stop/start lifecycle. Normal installation, forward initialization/migration, initial container convergence, or repair remain owned by `/setup` or repository-specific setup tooling.

## AI-first execution without extra orchestration

AI skills are the normal convenience interface, not the runtime implementation. The same Project-owned commands and editor tasks must be executable directly without AI or optional output-compression tools. Prefer a single documented operation over reconstructing its Compose, compiler or package-manager steps. Do not invent a parallel registry, wrapper hierarchy or second runtime.

Use the command's compact, sanitized result first. Read detailed diagnostics only when failure or uncertainty requires them. Reuse observed evidence for the same checkout, runtime, relevant inputs and operation while it remains current; changed inputs or contradictory results invalidate the affected evidence. Never suppress required validation or claim an unobserved check passed. Keep actionable command/exit status, exact affected readiness dimensions and the next supported recovery action. Do not require human approval for routine mechanics already within the selected operation's authorization.

When performing setup or acceptance, keep the Builder in the normal workspace and let the agent execute the routine commands, troubleshoot and report results. Do not present a multi-file or manual command-by-command handoff if agent execution is available. Human-only interaction is limited to actual consent, private input outside the observed agent terminal, meaningful trust/authorization, unavailable editor UI actions and acceptance. Never weaken existing approvals, runtime isolation or persistence fences. A generated debugger configuration is not debugger acceptance: observe the supported debugger against the owned runtime, including a real breakpoint, step and detach. Do not start an alternate app/database, expose a debug listener or expand privileges merely to make debugging work. Never collect secret-bearing debugger data.

For recovery, the agent verifies the repository-owned backup and exact stopped resource inventory and presents one specific reviewed destructive decision before removal; no automatic purge, broad deletion or retry of initialization as repair. Preserve unaffected workloads and prior evidence. For measured acceptance, collect actual elapsed and hands-on time, prompts, retries, errors and observable AI usage; distinguish administrative reconstruction from ordinary development. Report unavailable measurements as unavailable. Human usability acceptance is separate from machine checks.

## Readiness semantics

Process startup is not application readiness.

Keep these dimensions distinct:

```text
Process startup
Artifact/version identity
Persistence/schema readiness
Transport readiness
Functional checks actually performed
```

A successful `/version` call, open database connection, or connection-only health endpoint does not prove schema compatibility, authentication usability, OAuth readiness, or another user workflow unless that condition is independently verified.

When safe non-mutating verification is unavailable, report the gap instead of inventing confidence.

## Command resolution fallback

Core remains stack-neutral. `/build` and `/run` may still infer an unambiguous ecosystem-native command when no Project-owned command exists yet. That is a fallback for early/incomplete Projects, not the preferred mature state.

Once a Project-owned command exists, do not silently fall through to a different native command because the authoritative command fails. Fix or explicitly change the Project contract through the relevant accepted work item.

## Work-item maintenance rule

For Feature Brief and Engineering Enabler work that materially changes executable application topology, the implementation/review should assess these impacts before delivery:

```text
BUILD CONTRACT IMPACT
RUN CONTRACT IMPACT
SETUP CONTRACT IMPACT
CI CONTRACT IMPACT
```

Update affected Project-owned commands and documentation in the same work item rather than leaving them for rediscovery in a later session.

This is an engineering-interface maintenance rule, not a requirement that every work item touch build/run files.

## Developer Console — routine actions without AI

When the installed, active Project Forge extension supports the Developer Console, open **Project Forge** in the VS Code Activity Bar, or choose **Project Forge: Open Developer Console** from the Command Palette (`Ctrl+Shift+P`, macOS `Cmd+Shift+P`). Use **Project Forge: Build**, **Run**, **Stop**, **Restart**, **Debug**, **Test**, **Status**, **Setup**, **Pull Latest**, **Git Status**, **PR / CI Status**, or **Open Backlog** as applicable. Only declared workspace-owned tasks/debug configurations are available; use conventional `Project: build`, `Foundation: build`, `build` (and corresponding run/stop/restart/test/status/setup) labels or native build/test task groups. A `Foundation: debug preparation` or `Project: debug preparation` task can prepare an existing debugger when no launch pre-task is declared. Do not invent commands for deferred scaffolds. Use actual task labels, explicit target choice and existing safety checks. Pull Latest is current-branch fast-forward only, with confirmation; the existing skill supports broader explicit branch selection.

Use normal setup/update and reload if requested. If the console is absent or an action is unavailable, use the existing safe VS Code task, terminal command or skill. For routine human next actions, AI guidance should name the exact available console command; do not hand routine execution back to the Developer when already authorized within an implementation workflow. Use AI for ambiguity, diagnosis, design and review. Do not imply an unreleased capability is installed. No usage tracking is needed to use direct operations.

## Application testing — native task interface

The Testing group in Developer Console exposes only the following declared folder-owned process/shell tasks. Labels may be bare or prefixed with `Project:`, `Foundation:` or `Project Forge:`; Source labels are Source-only. Core resolves the exact task label, not a command guessed from package contents, and uses the existing trusted-workspace task execution and actual exit status. Each action runs its declared task; the aggregate must be an actual aggregate, never a selection of one unit suite. Preserve the existing Test command and custom task names. Missing actions are not claims of support; use the Project's documented native commands until its owner binds the task.

| Developer Console action | Exact task label (without prefix) | Responsibility |
| --- | --- | --- |
| Run All Tests | `test all` | All normal automated tests and existing mandatory validation, not optional heavyweight scans |
| Run Unit Tests | `test unit` | Backend unit and frontend unit/component suites as applicable |
| Run Integration Tests | `test integration` | Applicable isolated API/integration suites |
| Run Browser Tests | `test browser` | Applicable real browser suite |
| Generate Coverage Report | `test coverage` | Applicable standard coverage collectors/reports |
| Run Accessibility Tests | `test accessibility` | Applicable informational accessibility scan |

Bootstrap owns fresh recipe-specific task declaration and scaffolding; the existing-Project update owns non-destructive integration, preserving custom tasks and frameworks. Do not add duplicate task labels or a parallel registry, and do not create a task for an unavailable capability. Use standard project-relative native commands, explicit working directories, and repository-owned aggregation when multiple suites must run. An aggregate returns nonzero if any required constituent fails and does not silently omit existing mandatory checks. Existing custom frameworks stay authoritative. Do not auto-install browsers or run optional tests as part of Run All Tests.

For the ordinary Bootstrap SDK foundations, the actual native interfaces are `dotnet test Project.sln`, `dotnet test tests/App.UnitTests/App.UnitTests.csproj`, `dotnet test tests/App.IntegrationTests/App.IntegrationTests.csproj`, and `dotnet test Project.sln --collect:"XPlat Code Coverage"`; React uses `npm run test` and `npm run test:coverage` in `web/app` (or the actual frontend root), preserving a separately declared `test:node` when present. Use the generated tests/BackendTesting.md and frontend test guide for the exact paths. Browser/accessibility use the separate `tests/browser` package: `npm ci`, explicit `npm run browser:install` when needed, `npm run test:browser`, `npm run test:accessibility`, and `npm run test:report`. These are interfaces of applicable generated scaffolds, not unconditional defaults for every Project. Do not substitute ordinary SDK testing for protected runtime/provider evidence.

Use native Test Explorer and optional C# Dev Kit, Vitest and Playwright extensions for individual run/debug; do not require AI or another runner. Standard Coverlet Cobertura XML under TestResults, Vitest HTML/JSON coverage, and Playwright HTML plus axe JSON findings remain local ignored artifacts. Coverlet process coverage does not measure an external child host. Use existing normal CI for fast unit/component/lightweight integration tests; browser/accessibility and coverage are on demand within the existing Project validation policy (local-only stays local-only). Automated accessibility findings are not compliance certification; preserve manual keyboard/screen-reader checks and real-device Production acceptance. Do not invent a mandatory threshold or mark an unexecuted check PASS.
