# Project Forge VS Code extension

The managed extension provides a native Developer Console, streaming Delivery Cockpit, read-only work-item status, safe review-artifact previews, optional user-clicked Copilot CLI handoffs and local usage reporting. It never invokes AI automatically without an explicit button click.

## Work items

Use **Open Backlog** in the Developer Console to open the verified GitHub Issue list for Source and GitHub Issues-first Projects. Other Projects use their configured tracker directly. Explorer folder decorations remain read-only: only unambiguous local work-item folders with independently observed branch, PR or closure evidence receive badges. GitHub reads use the existing authenticated CLI and verified origin; conflicting or unavailable evidence cannot create a badge. Workspaces without eligible local folders do not poll GitHub for decorations.

## Developer Console

Open **Project Forge** in the Activity Bar. The **Project Forge: Workflow Cheat Sheet** Command Palette action opens the workspace `WORKFLOW.md`. A **Spec Ready** node appears for every safe root-level `.project-forge/spec*.md` file; its actions open that exact read-only artifact, launch **Run Implementation…** in Copilot CLI when installed (for ticket-scoped `spec-<id>.md`), or copy `/implement-work-item <id>` (legacy `spec.md` omits the ID). Implementation, unblock and fix launches first ask which model to use, with the role default listed first; cancelling launches nothing. The **Open Spec** and **Copy /implement-work-item Command** palette actions offer an exact-file picker. File changes refresh the nodes.

A root-level `.project-forge/blocker-<id>.md` appears as an expanded **Blocker** node with **Open Blocker**, **Run Unblock…** when Copilot CLI is installed, and **Copy "/unblock \<id\>" (+ New Chat -> Sol)**. Deleting the file clears the node. In trusted workspaces, creating or changing a spec or blocker opens its rendered Markdown preview; startup scans, unchanged writes and archived files do not open previews. Set `projectForge.console.autoOpenSpecs` to `false` to disable automatic previews without hiding manual actions.

Matching local delivery receipts add an expanded **Ready to Deliver** or **Needs Review** shortcut (automatically flipping `ELEVATED` items to **Ready to Deliver** once `.project-forge/review-<slug>.md` records `READY` at the exact `HEAD` or across a verified same-branch/base docs/test-only follow-up commit). When `Needs Review` is active, **Run Independent Review (Terra)** streams a read-only Copilot CLI review inside the Delivery Cockpit and **Copy "/review-work-item \<subject\>"** copies the prompt. **Deliver** opens the 4-stage **Delivery Cockpit** Webview (`0` AI tokens for normal delivery) with multi-ticket selection, inline Issue closure choice, live CI polling, 1-click rebase/merge/cleanup, and pre-extracted CI failure digests. PR creation and merge remain two separate human clicks.

After successful finalization, Cockpit shows the completed delivery and notes any other outstanding status. Refresh or select another delivery to inspect its evidence and required action; missing evidence is never treated as complete.

**Update Project Forge** verifies the published target and previews path operations in Output. Confirm the exact version and integrity to create a verified update branch and open its delivery receipt; PR creation and merge still require separate actions. Cockpit refresh identifies an unverified legacy update candidate without applying it; **Finalize Update Branch & Receipt (0 Tokens)** obtains a verified preview before confirmation. If the managed Console changes, reload the selected VS Code host when prompted. Older installed tooling cannot launch this workflow until it is updated.

Actions use workspace-owned tasks and declared debugger configurations. The Testing group and specialized test actions appear only when matching tasks exist. **Preview / Debug (F5)** uses the workspace debugger. **Deploy Local** prepares one build from the clean commit and read-only evidence, then prompts once before changing the enrolled app at `https://localhost`. **Stop Local** confirms exact current custody without building. Both require the installed rollout-capable Deployment Kit and a tracked `LOCAL_ROLLOUT.json`; this does not configure the shared `:18443` gateway or remote targets. Existing Project tasks remain available from **Tasks: Run Task**. **Deliver** first reads `deliver --status --json`; each write transition is named and confirmed separately, then revalidated by the CLI. PR creation and merge cannot happen in one click. Backlog opens verified GitHub Issues for Source, GitHub Issues and hybrid Projects; local-document Projects use their configured tracker directly.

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

**Issue Usage & Cost** is an on-demand, trusted-workspace action. Select a retained Issue or enter any exact Issue number in the selected GitHub repository; a verified current delivery receipt may offer a cost-so-far shortcut (not proof of the active chat). The native picker and Output detail show retained observed Copilot token/cost, sessions, model and phase breakdowns, partial/unknown coverage and workspace freshness. It uses the existing local attribution CLI, never enrolls a workspace automatically, does not fetch GitHub Issue titles or statuses, and does not change the status bar or Usage & Cost Flags. Open or closed Issues are looked up the same way; old or unobserved cost is unknown. Setup installs local hooks and keeps bounded, pseudonymous usage metadata in private workstation SQLite when you opt in. Installed hooks do not prove execution: verify with a fresh Copilot session before relying on the report. Use the local Forge usage command with `--attribution disable` to opt out (or `--attribution enable` to explicitly opt back in).

**Publish Issue Cost Summary** is optional after viewing a report with attributed observations. Unlike local reporting, it contacts GitHub only when selected. It supports only the authenticated personal owner of the selected private GitHub repository on the Remote-WSL host. Review the exact Issue, create/update action and comment before confirming. The comment contains aggregate observed cost, counts, dates and coverage caveats, not model or session details. It always warns that newer observations may be missing, even when local reconciliation reports success. Everyone with access to the Issue can see it. Forge creates or updates only its uniquely marked owner-authored comment; it never posts automatically or edits the Issue description. Publish from one workstation; if a write could not be verified, inspect the Issue before trying again. To remove a published summary, delete the comment on GitHub.

Configure Console Groups to change visibility. Environment Check shows read-only Luna/Terra routing status. Setup asks in a separate modal before applying global routing changes; declining leaves global settings unchanged.

**Platform Release** appears only in trusted canonical Source with verified origin identity. It delegates to the Source-owned Release Cockpit Webview for streaming release status and explicitly confirmed owner transitions; consumer workspaces never expose or load Source release tooling, and the Console never invokes AI.

## Review artifacts and installation

Ticket review artifacts use `.project-forge/spec-<slug>.md`; the legacy `.project-forge/spec.md` remains supported. The helper also opens any exact workspace-contained regular file safely read-only. Markdown preview is preferred; other artifacts use editor preview. Opening a document is never approval.

Install through `tools/project-forge-vscode/work-item-status/install.py`. File placement does not prove host activation; reload VS Code when requested and open the Developer Console to verify activation on the intended host.
