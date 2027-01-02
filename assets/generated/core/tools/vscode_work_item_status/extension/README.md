# Project Forge VS Code extension

The managed extension provides a native Developer Console, streaming Delivery Cockpit, read-only work-item status, safe review-artifact previews, optional user-clicked Copilot CLI handoffs and local usage reporting. It never invokes AI automatically without an explicit button click.

## Work items

Use **Open Backlog** in the Developer Console to open the verified GitHub Issue list for Source and GitHub Issues-first Projects. Other Projects use their configured tracker directly. Explorer folder decorations remain read-only: only unambiguous local work-item folders with independently observed branch, PR or closure evidence receive badges. GitHub reads use the existing authenticated CLI and verified origin; conflicting or unavailable evidence cannot create a badge. Workspaces without eligible local folders do not poll GitHub for decorations.

## Developer Console

Open **Project Forge** in the Activity Bar. **Development** is the first group by default. Specs and blockers do not add rows to the Console. In the Command Palette, **Project Forge: Workflow Cheat Sheet** opens the workspace `WORKFLOW.md`, **Open Spec** opens the selected spec read-only, and **Copy /implement-work-item Command** copies the command for the selected spec (legacy `spec.md` omits the ID). Use **Open Review Artifact** to open a blocker manually.

**Run Implementation…** (for ticket-scoped specs) and **Run Unblock…** launch Copilot CLI when installed; **Copy /unblock Command** copies the selected blocker's command. Implementation, unblock and fix launches first ask which model to use, with the role default listed first; cancelling launches nothing. In trusted workspaces, creating or changing a spec or blocker opens its rendered Markdown preview; startup scans, unchanged writes and archived files do not open previews. Set `projectForge.console.autoOpenSpecs` to `false` to disable automatic previews without hiding manual actions.

When local delivery receipts match, a **Delivery** group appears at the bottom of the Console, collapsed by default. It contains **Ready to Deliver** or **Needs Review** shortcuts (automatically flipping `ELEVATED` items to **Ready to Deliver** once `.project-forge/review-<slug>.md` records `READY` at the exact `HEAD` or across a verified same-branch/base docs/test-only follow-up commit). When `Needs Review` is active, **Run Independent Review (Terra)** streams a read-only Copilot CLI review inside the Delivery Cockpit and **Copy "/review-work-item \<subject\>"** copies the prompt. **Deliver** opens the 4-stage **Delivery Cockpit** Webview (`0` AI tokens for normal delivery) with multi-ticket selection, inline Issue closure choice, live CI polling, 1-click rebase/merge/cleanup, and pre-extracted CI failure digests. PR creation and merge remain two separate human clicks.

After successful finalization, Cockpit shows the completed delivery and notes any other outstanding status. Refresh or select another delivery to inspect its evidence and required action; missing evidence is never treated as complete.

**Update Project Forge** opens a consumer-only Update Cockpit. Review the verified package, installed version, profile, exact preview digest, component changes and searchable file operations. Apply only after explicit confirmation; the native workflow re-verifies the reviewed preview before writing. Live stages show observed completion, not estimated timing. Closing the panel does not cancel an update; refresh the pinned target after interruption. READY means a verified commit and receipt, not a merged or deployed update. Open Delivery Cockpit explicitly for that receipt; PR and merge remain separate actions. **Finalize Update Branch & Receipt (0 Tokens)** opens the pinned recovery preview. Older helpers allow read-only status and show legacy CLI guidance rather than weaker Cockpit apply. Reload the selected VS Code host only after the update ends and Delivery has been opened, when readiness requests it.

Actions use workspace-owned tasks and declared debugger configurations. The Testing group and specialized test actions appear only when matching tasks exist. **Preview / Debug (F5)** uses the workspace debugger. Persistent environments use the application's Compose runbook; opted-in projects use **Publish** for private image publication and exact-digest updates to enrolled targets. Existing Project tasks remain available from **Tasks: Run Task**. **Deliver** first reads `deliver --status --json`; each write transition is named and confirmed separately, then revalidated by the CLI. PR creation and merge cannot happen in one click. Backlog opens verified GitHub Issues for Source, GitHub Issues and hybrid Projects; local-document Projects use their configured tracker directly.

**Learning & Coaching** is hidden by default. Use **Project Forge: Learning & Coaching** in the Command Palette, or enable the group in **Configure Console Groups**. Saved visibility choices are preserved. The picker opens existing learning documentation, copies `/learn` or `/visualize` when the skill is installed, and never sends an AI prompt. Visualize Changes and Architecture Diagnosis are not available yet.

On a trusted native VS Code WSL workspace with the declared Archify launcher, **Visualization Setup** checks the pinned cache and confirms before install or update. A present cache is not proof of readiness. **Open Generated Artifacts** lists only verified completed outputs for the selected workspace and current Git revision. It opens the selected HTML in a dedicated offline WSLg Chromium window using existing Bubblewrap and Chromium (including supported Playwright Chromium). It does not open the default browser, invoke AI, or regenerate the diagram. Older output paths without completion evidence are left alone. No automatic setup, scanning, or ordinary-work readiness check depends on visualization.

**Setup** offers two independent local usage choices in a trusted, single,
exact Forge Git workspace on native VS Code Remote-WSL, after you confirm it is
personal and not work-managed. Both are preselected when you confirm first-time
usage Setup; if you used either before or are unsure, unknown choices start
unchecked. Review the exact workspace and deselect either option or cancel
before applying. Saved choices and already-enabled features are preserved.
Opening, checking readiness, installing, and upgrading do not enroll anything.

**Usage** is visible by default. **Usage & Cost Flags** reads aggregate metadata from the local Copilot session store only when clicked; it makes no network or AI calls and does not inspect prompts, messages, code, or session summaries. **Toggle Copilot Usage Status Bar** is a separate read-only, local
per-workspace preference that does not require Issue attribution. In a trusted single-root Forge workspace, enable it
from Usage or the Command Palette. The item shows today's observed tokens and
approximate dollar-equivalent Copilot usage; hover for time range, model,
input/output/cache, coverage and latest observed session details, or click to
open Usage & Cost Flags. Automatic reads occur only while focused, no more
than once per minute per window. Toggle again to pause and hide; unavailable,
partial and stale observations are labelled, not silently replaced with zero.
Totals use the extension host's local calendar day and are not billed charges
or a measure of ChatGPT/Codex or unobserved Copilot activity.

Configure Console Groups to change visibility. Environment Check shows read-only Luna/Terra routing status. Setup asks in a separate modal before applying global routing changes; declining leaves global settings unchanged.

**Platform Release** appears only in trusted canonical Source with verified origin identity. It delegates to the Source-owned Release Cockpit Webview for streaming release status and explicitly confirmed owner transitions; consumer workspaces never expose or load Source release tooling, and the Console never invokes AI.

**Active GitHub workflows** shows the current verified workflow runs, queued/running/terminal state, observed elapsed time, observed action-step completion and job counts in Deliver, Platform Release and Publish. A single job shows its current action step and observed elapsed time; parallel jobs have individual progress and expandable action-step lists with status and duration when observed. Steps reaching terminal state include failed, skipped and cancelled steps and do not establish CI success. Step totals can grow; missing or incomplete observations are unavailable or indeterminate, with bounded job/step details and a link to the exact run for the rest of the details and logs. The existing Delivery, release and publication gates remain authoritative. Observation is local, read-only, bounded and paused when the panel is hidden; it uses the existing job-list polling, not extra log or per-job requests. Closing or cancelling local observation does not cancel GitHub Actions.

## Review artifacts and installation

Ticket review artifacts use `.project-forge/spec-<slug>.md`; the legacy `.project-forge/spec.md` remains supported. The helper also opens any exact workspace-contained regular file safely read-only. Markdown preview is preferred; other artifacts use editor preview. Opening a document is never approval.

Install through `tools/project-forge-vscode/work-item-status/install.py`. File placement does not prove host activation; reload VS Code when requested and open the Developer Console to verify activation on the intended host.

### Usage & Cost Cockpit

The optional **Model Routing Advisor** in Models and Workflow evaluates the current
workspace role policy using the same read-only Core `routing-advice` helper
as Analyze Work Item. Select activity, work type, complexity, provisional risk
and intended host; choose **Get policy advice** (no AI, network or launch).
The suggestion is a policy preference, not verified model/effort availability
or a decision to change a running session. Alternatives are policy choices,
not measured rankings. Existing selected report coverage/freshness is shown
separately; adaptive evidence is insufficient and never selects a model.
Advice and explicit local clipboard copy require the trusted workspace, work
without enabled telemetry, and retain nothing across webview sessions. No
change to the AI Analyst model, provider settings or delivery/review gates.
Older helpers without the command show unavailable advice, preserving the
existing report and manual routing workflow.


Usage & Cost Flags (including the status-bar entry) opens the native Cockpit
in a verified, trusted, single Remote-WSL Forge Git workspace. Use the Work Items
view and Issue drilldowns for retained observed Issue cost and coverage. The
local Forge usage command retains Issue attribution reports and explicit opt-in
and opt-out (`--attribution enable` / `--attribution disable`); installed hooks
do not prove execution. **Project Forge: Usage & Cost Text Report** and the Cockpit
text-report button retain the existing diagnostic output.

The Cockpit requires the version 1 local reporting helper from Source #569.
The extension is shared by all windows, so a project whose helper predates it
gets the text report instead; other unsupported helpers show unavailable, never
synthetic values.
Open or explicit refresh reconciles the invoking workspace only. Ordinary
filters are read-only; portfolio access requires a separate explicit selection
and includes only already-enrolled projects. No new enrollment, network,
background polling, AI calls, billing data or retention change. The current
180-day version-1 retention can clip longer requested windows. Version 2 supports 24 calendar months after separately approved native activation, with an explicit historical floor; no expired history is recovered. Cost and token counters
are observed estimates; missing data remain unknown and comparisons require
supportable coverage. Sort/search apply to the returned backend page.

ECharts 6.1.0 and Tabulator 6.7.1 are pinned local assets with their licenses
and ECharts notices in `cockpit/vendor/`; the asset manifest records byte
sizes and SHA-256. Both consumer distributions and the optional installer
include the entire Cockpit inventory. File availability does not establish
actual VS Code host activation. Native validation and normal managed-package
qualification precede release.

### Detailed engineering analytics

The Work Items view shows the selected interval and, on Issue selection, retained
cumulative cost-so-far. Models show call share, known cost share, cost per
known-cost call and separate known/missing input, output and cache counters.
Sessions are local pseudonyms (no full IDs); select a session, then Models or
Workflow to drill down. Workflow phases indicate observed attribution only.
Data Quality reports coverage, enrollment, retention clipping, freshness and
unavailable counters. Search/sort are scoped to the returned page.

GitHub metadata is optional: for a displayed single-repository Issue page the
native host confirms at most 20 exact Issue identities currently shown (search
and sort included) before a read-only
GraphQL query using existing gh authorization. The host rechecks scope and
enrollment before and after retrieval. Titles/status and closure evidence are
memory-only. Verified merged-close requires a completed Issue closed by a
same-repository merged PR targeting the default branch, with matching latest
closure evidence. Manual/unknown closes are not delivery evidence. A cost per
included outcome is computed only for a bounded unfiltered, fully refreshed
historical period with sufficient local evidence; it is not lifetime, billed,
deployed or total engineering cost. No automatic provider calls, writes or AI.
Open Issue links are explicit and validated against the current displayed page.

### Learn & Explain and optional AI Analyst
Local question-mark explanations are free, deterministic and never invoke a
model. The AI Analyst supports an entire selected tab or individual marked
metrics. Choose an available provider, model and supported reasoning effort
once per workspace. The saved selection contains no usage data, prompt or
answer. Explain, Analyze and Ask start the chosen request without a second
confirmation; changing providers is explicit and no automatic fallback or
retry occurs. The SDK is preferred; VS Code Copilot and clipboard are explicit
fallbacks. Quota or cost may apply. Each metric has a separate **Preview AI
context** button; its sparkle still runs directly. The table sparkle is
available for work-item and workflow tables only. The scope shows active
filters without exposing Issue, session or repository identifiers. Select any available action under
**Analysis to preview** to inspect its exact sanitized outgoing context without
invoking the provider. An explicit same-scope follow-up can include the last
bounded advisory exchange. **Cancel** stops only the running request and keeps
the last completed exchange; starting a fresh analysis, closing the panel or
changing the model, provider or reasoning effort clears the conversation.
Nothing from it is saved to workspace state.
Report changes, hiding or closing invalidate pending answers. Advice and
drilldowns are non-executing, and do not change model routing or budgets.

**Optional SDK v2 setup:** the pinned dependency
is `@microsoft/copilot-sdk@2.0.16`. It is not in the ordinary offline installer
or extension dependency tree. The verified artifact is for Linux x64 glibc
in Remote WSL with Node ^20.19.0 or >=22.12.0. To opt in, run these commands
from WSL with npm available, setting `storage` to this extension's global
storage directory (the default VS Code Stable path is shown):

```sh
storage="$HOME/.vscode-server/data/User/globalStorage/project-forge.project-forge-work-item-status"
sdk="$storage/analyst-sdk/2.0.16"
mkdir -p "$sdk"
npm install --prefix "$sdk" --registry=https://registry.npmjs.org --ignore-scripts --no-audit --no-fund --save-exact @microsoft/copilot-sdk@2.0.16
npm audit signatures --prefix "$sdk" --registry=https://registry.npmjs.org
```

Choose **Find available models** to check the installation and signed-in
identity before selecting a model. Forge compares the installed SDK, native
runtime and dependencies to the pinned complete byte tree before loading
any package code. It does not download or fall back if verification fails.
Reuse the SDK-managed signed-in identity; do not create or export tokens.
Requests use empty mode, deny unexpected tools or permissions, and use
virtual in-memory session storage, separate disposable cache/state/data/temp
paths and disabled SDK logging. No user setting can waive the integrity check.

Request-local economics use observed, deduplicated SDK usage events.
Unavailable counters are not zero. Cache counts overlap input; do not add
them to total tokens. Credits are derived from reported nano-AIU when complete;
USD equivalent remains unavailable until billing semantics are verified on
the native provider. VS Code fallback shows duration but does not invent
usage or actual model counters. Persistent SDK analyst attribution is deferred:
SDK session/API usage identities may enable deduplication against native
usage ingestion, but the existing usage store does not yet prove a shared
identity or aggregation contract. Do not add records or a schema until a
separate bounded design establishes duplicate handling and retention.

### Intelligent Recovery

Delivery and Source Platform Release retain their native engines, receipts and
explicit CLI/manual recovery. Their shared Recovery panel shows deterministic
triage without starting the optional SDK. **Diagnose with AI** is offered only
for an eligible unknown blocker when opted in. It rechecks the exact live
blocker before inference and before accepting advice. Cancel stops local
diagnosis, not GitHub Actions. Reopening refreshes status and does not replay
the request. Diagnosis cannot authorize a merge, publication or deployment.
Publish, Update, and the independent Usage Analyst do not use this setting.

On a supported Remote WSL host, configure
`projectForge.recovery.enabled` (default off), `projectForge.recovery.model`
(exact model ID) and `projectForge.recovery.effort` (prefer `low` where listed).
These are separate machine preferences. A null effort uses the selected
model's default. The SDK checks the model and effort against current
capabilities on the explicit click; it does not substitute a model or provider.
An authorized diagnosis needs the host's exact current subject, permitted
actions and single-use attempt claim. It returns classified advice and never
runs the suggested action. Stage, actor, status, evidence references and safe
next action are local events, not streamed answer text.

Recovery uses the same optional registry-signature-verified
`@microsoft/copilot-sdk@2.0.16` (MIT package metadata) and Linux x64 glibc
artifact as the Analyst, following the setup above. No install, credential
export, or sign-in step is performed by Recovery. A short-lived worker owns
the whole SDK lifetime, including integrity verification, authentication,
model discovery and shutdown. The SDK uses spawned stdio, an empty working
directory, in-memory session storage and the existing signed-in identity.
Process isolation contains worker crashes; it is **not** an OS security
sandbox. The outbound DTO contains only fixed stage/failure values, typed
expected/observed facts, and registered action identifiers. Subject IDs, paths,
logs, source and arbitrary text are not outbound fields.

| Capability or failure | Behavior |
| --- | --- |
| Disabled, unready, healthy, deterministic, stale, unauthorized, or replayed attempt | No diagnosis dispatch |
| Artifact missing, incompatible, or tampered; auth or selected model unavailable | Unavailable; no install, retry or substitution |
| Cancel, disable, timeout or worker crash | Discard any advice; keep the slot through cleanup, retire the worker group if it fails to exit |
| Quota, denied or unexpected tool/permission request, model switch | Stop; do not show advice or fall back |
| Invalid output, duplicate evidence reference, or unknown, repeated or no-longer-permitted action | Reject advice |
| Usage unavailable or incomplete | A model is reported only when every usage event identifies one; an observed unselected model still stops the attempt. Unknown token totals are never shown as zero |

Limits are one concurrent attempt and one dispatch per explicit claim,
60 seconds through shutdown with up to five seconds for failed cleanup,
8 KiB for the full prompt, 4 KiB for output, and eight evidence/history/action
entries per list. Observed input plus output at 8,192 tokens stops the attempt
(cache counts overlap). These are local thresholds, not a billing cap. The
adapter does not retry turns; SDK/provider transport behavior and per-token
pricing are not guarantees. The cost objective is fewer calls and less context.
Offline fakes exercise failures and privacy controls; accepted #631 signed-in
native evidence covers the shared pin and session controls, not a live Recovery
diagnosis or live verification of any simulated failure.

To disable, turn off `projectForge.recovery.enabled`.
No workflow state or receipts are changed. To roll
back the extension, remove the candidate with the managed installer and
reinstall the accepted predecessor into the **same selected extensions
directory**, then reload. The installer deliberately refuses a downgrade
over a newer managed version. Verify the accepted predecessor files, including
the Stage 1 Recovery module and the Analyst; neither rollback nor ordinary
install needs the SDK.

### Trends & budgets and selected-snapshot exports (Stage 7)
The Trends & budgets view uses the same selected calendar range, project/model/
phase controls and observed trend buckets. An advisory target is for the whole
unfiltered selected scope and the exact period (rolling days/months or custom
dates), not an enforced provider/account budget. Explicit Save or Clear is the
only target write. A maximum of 100 positive targets (integer cents) are stored
under hashed scope/period keys in the local extension host's global state;
no usage history, raw names, new database or settings-sync registration.
Filtered subsets cannot compare or write a whole-scope target. Unknown, missing,
partial and retained/enrollment-limited usage is not zero; the observed
estimate/target ratio is not a forecast or actual bill.

Exports explicitly preview CSV, JSON or static standalone HTML for the selected
validated report totals, coverage, timezone-bearing dates, trends and returned
detail page (not local search/all pages). Repository/Issue labels are anonymous
by default; the owner can explicitly include visible selected labels, and
session labels are always export-local. No metadata, raw IDs, source, DB or
AI conversations. CSV strings are formula-protected, HTML is escaped and
script-free with restrictive CSP. Preview is limited to 1 MB. The native
extension host revalidates evidence, opens a local file picker and requests
explicit confirmation; it creates a new local file without overwrite using a
private temporary file and atomic link. Unsupported URI/filesystem, existing
file or changed selection refuses saving. No cloud/network destinations opened
by this feature, no automatic publication and no AI call. An explicitly saved
file belongs to the owner; take care when sharing reports with included labels.
Native WSL file picker, filesystem, themes, keyboard/focus, and install/upgrade
compatibility still require observed host acceptance.

Opt-in synthetic qualification (never a real usage database): from Source, use
`PF_COCKPIT_VOLUME_EVENTS=1000000 python3 -B -m unittest discover -s packages/core/tools/package/tests -p test_work_item_status.py -k CockpitVolumeQualificationTests`.
A smaller 100000-event fixture is available for a quick smoke, not a substitute
for the representative 1M test. The fixture builds an isolated temporary HOME,
v2 database, active/disabled and same-repo workspaces, then compares selected
30-day and 24-month outputs to independent SQL totals. The unchanged query budget
is enforced: a refused wide report is a qualification failure, not a pass.
Choose an export destination that is truly local and not synced/shared if
you intend the file to stay private; the extension does not control OS sync.

**Publish Cockpit** appears only for explicitly opted-in trusted generated projects. Review and confirm the existing project-owned publisher independently of deploying an already verified digest. The view reuses shared workflow/activity observation; exact target, typed confirmation, compatibility and scoped backup evidence belong to the installed native Deployment Kit. Only conventional same-schema Compose app replacement is supported; preserve distinct legacy deployment commands. See the managed Deployment documentation for the private target-binding and evidence format. No AI calls or automatic deployment.
