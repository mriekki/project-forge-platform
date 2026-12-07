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
