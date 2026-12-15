# Project Forge

This managed VS Code extension provides a native Developer Console and a read-only **Project Forge Work Items** view, decorates uniquely mapped local work-item folders, and provides read-only helpers for human-review surfaces. It supports the configured `local-docs` and `github-issues` models, including Issue-only Projects.

## Installation and activation

Project Forge installs this extension into the VS Code extension-host directory selected by `tools/project-forge-vscode/work-item-status/install.py`.

For Remote - WSL, the installer preserves explicit `--extensions-dir` and `VSCODE_EXTENSIONS` overrides, prefers the active VS Code Server root exposed by `VSCODE_AGENT_FOLDER`, and otherwise distinguishes stable from Insiders server roots without silently choosing between ambiguous existing hosts.

Installer status describes file placement only. `FILES PRESENT` does not prove that the active VS Code host has discovered or activated the extension. After an install/update reports `reloadRequired: true`, reload the actual VS Code window and verify a Project Forge command from that window when activation evidence is required.

## Work-item status

Open **Project Forge Work Items** in the Explorer. Each workspace has its own read-only groups and diagnostics. Click an Issue or expand an item to open its verified linked specification or PR. No local folder is required for Issue-backed work.

- `●` — active development evidence (current unambiguous work-item branch or open linked PR).
- `✓` — Issue closed as completed in Issue mode; merged default-branch PR in local-docs mode. Neither is independent proof of acceptance, CI or deployment.
- no badge — no execution status is asserted. Open does not imply ready; other/unknown closures are distinct; reopening clears completion.

The extension reads local Git and explicit same-repository GitHub CLI evidence from the verified github.com origin, using the existing authenticated CLI. It does not rename or edit work-item folders/documents, mutate Issues or maintain a second status database. Unsupported remotes, unavailable CLI/auth/network, incomplete responses and mapping conflicts are reported rather than guessed. A refresh can take time for larger repositories; responses exceeding the bounded time/output budget are treated as unavailable.

Use **Project Forge: Refresh Work Item Status** to refresh immediately, or **Project Forge: Work Item Diagnostics** to verify active host execution, source and evidence availability. The extension refreshes on focus, workspace/evidence changes and periodically. The installer still reports file placement only.

## Human review artifact helper

Project Forge workflows may use **Project Forge: Open Review Artifact** immediately before a human approval gate.

The command accepts an exact workspace-relative repository artifact path when invoked programmatically. When run manually from the Command Palette without a path, it asks for the workspace-relative path.

On VS Code hosts that support the Language Model Tool API, the extension also contributes the read-only `projectForge_openReviewArtifact` tool so an agent can request the same exact presentation operation without arbitrary command execution. Older supported VS Code hosts keep the command/manual fallback.

Behavior:

- Markdown files request rendered Markdown Preview first;
- when Markdown Preview is unavailable, the helper reports that fact and falls back to normal editor preview;
- other repository artifacts open in the normal VS Code editor preview;
- targets outside the currently open workspace are rejected;
- missing or ambiguous multi-root targets are reported rather than guessed from active editor focus;
- the presentation result distinguishes the resolved URI, requested mode, actual opened mode, cancellation, and failure;
- opening/previewing an artifact is read-only presentation and never records approval.

Project Forge should foreground only the exact PRIMARY review subject automatically. Supporting CONTEXT and TRACEABILITY documents remain available without stealing focus unless the human chooses to open them. The approval question itself must still identify and link the same artifact; a successful open is presentation evidence only.

## Developer Console (VS Code, no AI required)

Open **Project Forge** in the Activity Bar, or choose **Project Forge: Open Developer Console** from the Command Palette to focus the view. You can also use the **Project Forge:** command palette entries (Build, Run, Stop, Restart, Debug, Test, Status, Setup, Pull Latest, Git Status, PR / CI Status, Open Backlog). Actions use declared folder-owned tasks and debugger configurations; unsupported actions remain unavailable. Choose the exact Project folder and task when more than one is offered. The existing Work Items Explorer and review commands remain separate.

Use normal Project setup/update to install the managed extension, then reload VS Code once if requested. No Copilot subscription is required. Installation files do not establish editor activation: use Project Forge: Work Item Diagnostics and actual command execution. Direct task actions do not invoke a model; failures may be investigated using optional AI assistance. Pull Latest requires an explicit current-branch fast-forward confirmation and never switches branches or discards local work. Existing skills and terminal/task entry points remain supported.

### Testing (no AI required)

The Testing group appears only when an applicable declared test task exists in an open Project. Run All Tests, Run Unit Tests, Run Integration Tests, Run Browser Tests, Generate Coverage Report and Run Accessibility Tests execute the exact repository-owned task in the selected trusted folder. Unsupported actions are omitted; the corresponding palette command refuses when no matching task exists. Run All Tests requires an explicit aggregate task, not an arbitrary individual test. The legacy Test command remains separate. See the Local Development Command Contract for the exact task labels and native commands. Browser installation is explicit; coverage and accessibility findings are informational. A successful task exit is evidence only for that task, not for unrun optional, native-host or Production acceptance.

### Compact Console

Development is expanded initially; Workspace and Project Forge are collapsed.
Learning & Coaching is optional and initially hidden. Use **Project Forge:
Configure Console Groups** or **Restore Console Defaults** to change
Developer-local visibility without editing Project files. All commands remain
available from the Command Palette.

The Project Forge group shows the installed package/profile from the existing
baseline (not a fresh stable release or baseline-integrity verification).
Environment Check uses Source Doctor or declared Project tool maintenance
inventory and local Core recorded-hash checks. It reports editor/host and
GitHub access observations, distinguishes version presence from runtime
readiness, and routes unresolved runtime/dependency evidence to existing Status
or `/setup status`. A unique declared local Status task is reused as the
Project's runtime-status operation and its actual terminal output remains
the runtime evidence. It does not install tools, build, start or probe Production.

Open Documentation and Learning & Coaching pick existing workspace-contained
documents; opening Markdown uses the existing review-artifact helper. AI skill
choices copy an explicit command for voluntary use; nothing invokes an AI model
or writes learning progress automatically.

Usage is also initially hidden. Usage Report selects the exact Project from its
local GitHub origin and refreshes the explicitly enabled registered local
reporter before showing the selected UTC period. A failed refresh is visibly
stale; no observations does not mean zero. Usage Setup can discover the
selected personal private export on the observed supported stable
Remote-WSL hosts, reuse configuration, defer, skip or disable the reporter.
After explicit personal consent, Usage Setup can prepare a private host-local
destination and copy suggested native settings when no exporter is configured.
The Developer applies these in the actual Remote Machine scope; the extension
never writes editor settings. Existing configured paths are checked and
probed without storing observations before initial registration. Missing
or empty files wait for ordinary usage. Advanced import remains explicit;
unsupported/conflicting hosts use native guidance. Normal Setup offers
onboarding only for an unregistered Project without a remembered Later or Skip
choice. Inspect effective settings/overrides and confirm native activity and
disablement separately; no AI call or automatic collection is performed.

Usage Insights provides a private source-backed request timeline, observed
token/cache/duration and conditional tool diagnostics with measured,
correlated and unknown attribution. Retained canonical period totals remain
separate. Start Usage Watch explicitly selects an observed Project session and
advisory input+output limit. The status bar shows observed totals, not complete
usage or billing; click it or Stop Usage Watch to stop. Advisory warnings
require valid diagnostic linkage and new completed evidence; tool failure
findings remain manual Insights. Results are refused after observed external
disablement or configuration change. Watch is editor-window
only, non-storing, bounded and disabled by default; no AI call, collection
change, account action or automatic session switch. Native exporter
completeness and supported metadata require actual host verification.

Update Project Forge is a read-only stable identity check: pin the public
descriptor commit, verify its immutable documents, compare the exact receipt
identity and predecessor digest with registry metadata, and show installed
profile, stable observation and local work status. It never runs the target
package or applies changes. The existing /project-forge-update workflow
performs canonical receipt validation, complete installed baseline/target
preview, generated metadata reconciliation and explicit approved apply.
Source workspaces use their normal Git/release workflow, not consumer updates.

### Post-update readiness

The shared installed helper at `tools/project-forge-setup/readiness.py` reports
the applicable local Console, optional Usage and protected follow-up dimensions.
Environment Check and Update Project Forge use its read-only status; the
explicit normal Setup operation can run its bounded same-ID Console refresh.
The canonical update skill handles exact package preview/acceptance/delivery
and the approved post-delivery follow-up in the actual primary checkout.
No package update or editor reload runs automatically in the Console.
The installer reports files, while a matching active extension in the
selected VS Code host can establish observed activation. An older installed
package without this helper keeps its existing setup behavior. Usage
onboarding may be deferred with Later, skipped, or explicitly opened again.
