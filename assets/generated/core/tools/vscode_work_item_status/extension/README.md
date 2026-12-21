# Project Forge VS Code extension 0.8.0

The managed extension provides a native Developer Console, read-only work-item status, safe review-artifact previews and local usage reporting. It does not invoke AI automatically.

## Work items

Open **Project Forge Work Items** in Explorer. `local-docs` reads local folders, `github-issues` reads same-repository Issues and PRs, and `hybrid` combines both while retaining local-only folders. A matching Issue can use a work-item marker, a verified specification link, or an unambiguous `[FB-###]` / `[EN-###]` title prefix. Conflicts stay unlinked rather than creating a badge. Expand an item to open its Issue, verified specification, `brief.md` / `README.md`, PR, or copy `/plan <ID>`. The plan action only copies text and reminds you to run it in an Architect session (Sol, Carbon or ChatGPT).

Badges show only observed branch, PR, or closure evidence; they do not prove acceptance, CI or deployment. Refresh and diagnostics are available from the view title. GitHub reads use the existing authenticated CLI and verified repository origin. Unavailable or conflicting evidence is reported rather than guessed. No work-item files or Issues are edited.

## Developer Console

Open **Project Forge** in the Activity Bar. **Workflow Cheat Sheet** opens the workspace `WORKFLOW.md`. A **Spec Ready (.project-forge/spec.md)** banner appears when the contained spec exists; its actions open that exact read-only artifact or copy `/exec` for a new Luna chat. File changes refresh the banner.

Actions use workspace-owned tasks and declared debugger configurations. The Testing group and specialized test actions appear only when matching tasks exist. **Debug (F5 Fast Loopback)** uses the workspace debugger; **Run (:18443 HTTPS)** and **Stop (:18443 HTTPS)** use declared tasks. **Ship PR** runs read-only `preflight --json`; it does not push or create a PR. Backlog supports local, GitHub Issues and hybrid sources.

**Learning & Coaching** is visible by default and offers `/learn` when installed. **Usage** is opt-in and hidden by default. Configure Console Groups to change visibility. Environment Check shows read-only Luna/Terra routing status. Setup asks in a separate modal before applying global routing changes; declining leaves global settings unchanged.

## Review artifacts and installation

The primary review artifact is `.project-forge/spec.md`; the helper also opens any exact workspace-contained regular file safely read-only. Markdown preview is preferred; other artifacts use editor preview. Opening a document is never approval.

Install through `tools/project-forge-vscode/work-item-status/install.py`. File placement does not prove host activation; reload VS Code when requested and use Work Item Diagnostics to verify the active host.
