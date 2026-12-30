# Project Forge VS Code extension

The managed extension provides a native Developer Console, streaming Delivery Cockpit, read-only work-item status, safe review-artifact previews, optional user-clicked Copilot CLI handoffs and local usage reporting. It never invokes AI automatically without an explicit button click.

## Work items

Open **Project Forge Work Items** in Explorer. `local-docs` reads local folders, `github-issues` reads same-repository Issues and PRs, and `hybrid` combines both while retaining local-only folders. A matching Issue can use a work-item marker, a verified specification link, or an unambiguous `[FB-###]` / `[EN-###]` title prefix. Conflicts stay unlinked rather than creating a badge. Native GitHub Issue statuses group items as **In review**, **In progress**, **Todo**, **Backlog**, **Done**, and **Not planned / Duplicate**; when native status reads are unavailable, the view reports the limitation and uses its existing verified Issue, branch, PR, and closure evidence. Expand an item to open its Issue, verified specification, `brief.md` / `README.md`, PR, or copy `/plan-work-item <ID>`. A matching active `.project-forge/spec-<slug>.md` marks a Backlog Issue **Todo (Spec Ready)** and adds **Open Spec** and **Copy "/implement-work-item <ID>"** actions. These actions are local/read-only; they do not imply approval or invoke AI.

Badges show only observed branch, PR, or closure evidence; they do not prove acceptance, CI or deployment. Refresh and diagnostics are available from the view title. GitHub reads use the existing authenticated CLI and verified repository origin. Unavailable or conflicting evidence is reported rather than guessed. The Work Items view never edits Issues or work-item files.

## Developer Console

Open **Project Forge** in the Activity Bar. **Workflow Cheat Sheet** opens the workspace `WORKFLOW.md`. A **Spec Ready** node appears for every safe root-level `.project-forge/spec*.md` file; its actions open that exact read-only artifact, launch **Run Implementation…** in Copilot CLI when installed (for ticket-scoped `spec-<id>.md`), or copy `/implement-work-item <id>` (legacy `spec.md` omits the ID). Implementation, unblock and fix launches first ask which model to use, with the role default listed first; cancelling launches nothing. The **Open Spec** and **Copy /implement-work-item Command** palette actions offer an exact-file picker. File changes refresh the nodes.

A root-level `.project-forge/blocker-<id>.md` appears as an expanded **Blocker** node with **Open Blocker**, **Run Unblock…** when Copilot CLI is installed, and **Copy "/unblock \<id\>" (+ New Chat -> Sol)**. Deleting the file clears the node. In trusted workspaces, creating or changing a spec or blocker opens its rendered Markdown preview; startup scans, unchanged writes and archived files do not open previews. Set `projectForge.console.autoOpenSpecs` to `false` to disable automatic previews without hiding manual actions.

Matching local delivery receipts add an expanded **Ready to Deliver** or **Needs Review** shortcut (automatically flipping `ELEVATED` items to **Ready to Deliver** once `.project-forge/review-<slug>.md` records `READY` at the exact `HEAD` or across a verified same-branch/base docs/test-only follow-up commit). When `Needs Review` is active, **Run Independent Review (Terra)** streams a read-only Copilot CLI review inside the Delivery Cockpit and **Copy "/review-work-item \<subject\>"** copies the prompt. **Deliver** opens the 4-stage **Delivery Cockpit** Webview (`0` AI tokens for normal delivery) with multi-ticket selection, inline Issue closure choice, live CI polling, 1-click rebase/merge/cleanup, and pre-extracted CI failure digests. PR creation and merge remain two separate human clicks.

After successful finalization, Cockpit shows the completed delivery and notes any other outstanding status. Refresh or select another delivery to inspect its evidence and required action; missing evidence is never treated as complete.

**Update Project Forge** verifies the published target and previews path operations in Output. Confirm the exact version and integrity to create a verified update branch and open its delivery receipt; PR creation and merge still require separate actions. Cockpit refresh identifies an unverified legacy update candidate without applying it; **Finalize Update Branch & Receipt (0 Tokens)** obtains a verified preview before confirmation. If the managed Console changes, reload the selected VS Code host when prompted. Older installed tooling cannot launch this workflow until it is updated.

Actions use workspace-owned tasks and declared debugger configurations. The Testing group and specialized test actions appear only when matching tasks exist. **Preview / Debug (F5)** uses the workspace debugger. **Deploy Local** prepares one build from the clean commit and read-only evidence, then prompts once before changing the enrolled app at `https://localhost`. **Stop Local** confirms exact current custody without building. Both require the installed rollout-capable Deployment Kit and a tracked `LOCAL_ROLLOUT.json`; this does not configure the shared `:18443` gateway or remote targets. Existing Project tasks remain available from **Tasks: Run Task**. **Deliver** first reads `deliver --status --json`; each write transition is named and confirmed separately, then revalidated by the CLI. PR creation and merge cannot happen in one click. Backlog supports local, GitHub Issues and hybrid sources.

**Learning & Coaching** is hidden by default. Use **Project Forge: Learning & Coaching** in the Command Palette, or enable the group in **Configure Console Groups**. Saved visibility choices are preserved. The picker opens existing learning documentation, copies `/learn` or `/visualize` when the skill is installed, and never sends an AI prompt. Visualize Changes and Architecture Diagnosis are not available yet.

On a trusted native VS Code WSL workspace with the declared Archify launcher, **Visualization Setup** checks the pinned cache and confirms before install or update. A present cache is not proof of readiness. **Open Generated Artifacts** lists only verified completed outputs for the selected workspace and current Git revision. It opens the selected HTML in a dedicated offline WSLg Chromium window using existing Bubblewrap and Chromium (including supported Playwright Chromium). It does not open the default browser, invoke AI, or regenerate the diagram. Older output paths without completion evidence are left alone. No automatic setup, scanning, or ordinary-work readiness check depends on visualization.

**Usage** is visible by default. **Usage & Cost Flags** reads aggregate metadata from the local Copilot session store only when clicked; it makes no network or AI calls and does not inspect prompts, messages, code, or session summaries. **Toggle Copilot Usage Status Bar** is a separate default-off, local
per-workspace preference. In a trusted single-root Forge workspace, enable it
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

## Review artifacts and installation

Ticket review artifacts use `.project-forge/spec-<slug>.md`; the legacy `.project-forge/spec.md` remains supported. The helper also opens any exact workspace-contained regular file safely read-only. Markdown preview is preferred; other artifacts use editor preview. Opening a document is never approval.

Install through `tools/project-forge-vscode/work-item-status/install.py`. File placement does not prove host activation; reload VS Code when requested and use Work Item Diagnostics to verify the active host.
