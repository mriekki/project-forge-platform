---
name: work-item-status
description: "Inspect or manage the optional VS Code Explorer decoration that shows evidence-backed Project Forge work-item progress without renaming or editing work-item tickets."
argument-hint: "[status|enable|disable]"
user-invocable: true
disable-model-invocation: true
---

# Work Item Status

Purpose: show a read-only Project Forge Work Items tree and decorate uniquely linked local `docs/work-items/<ID>-...` folders without changing work-item paths, ticket content, or Project Forge workflow authority. Select the configured `workItemSource` from `.github/project-forge-workspace.json`; support `local-docs` and `github-issues`, including Issue-only Projects.

Normal `/setup` owns automatic installation/update of this Project Forge extension for applicable `github-issues` or `local-docs` workspaces. This command remains the focused read-only inspection and manual enable/disable surface.

Normal use is read-only:

```text
/work-item-status
/work-item-status status
```

The optional editor decoration uses the existing Project Forge progress vocabulary:

```text
● IN PROGRESS
✓ COMPLETE
```

No badge means Project Forge is not asserting an execution state for that folder. In Issue mode a check represents an Issue closed as completed, not independently verified acceptance; in local-docs mode it represents a merged default-branch PR. The tree makes this distinction explicit.

## 1. Authority boundary

The Explorer badge is a **view of repository evidence**, not a source of truth.

Never:
- rename a work-item folder to add status text or emoji;
- rewrite the work item's requirements/brief `Status:` field to represent execution progress;
- create a second tracked work-item status database merely for the badge;
- infer completion from an expected lifecycle step that was not observed.

Normal work-item docs, Git branches, pull requests, CI/review/default-branch evidence, and `/progress` remain authoritative.

## 2. Status evidence

The local VS Code extension is deliberately conservative.

`● IN PROGRESS` may be shown when the work-item ID is supported by:
- this checkout's current work branch; or
- an open pull request whose hidden Project Forge marker or work-item branch identifies the folder ID.

In `local-docs`, `✓` may be shown when a merged pull request to the repository default branch identifies the work-item ID; its tooltip reports merged-PR evidence, not acceptance. New Project Forge delivery PRs should carry the hidden marker:

```html
<!-- project-forge-work-item: <ID> -->
```

At runtime, `<ID>` is replaced by the exact stable work-item ID already resolved for delivery. The marker is navigation metadata only. It does not prove acceptance, CI, deployment, or any other lifecycle gate. For older Project Forge PRs, the extension may use the repository's normal ID-backed branch naming as compatibility evidence.

In `github-issues`, resolve exact same-repository Issues through verified unique stable markers or specification links. Use explicit Issue references and unambiguous branch/PR evidence for progress. An open Issue is not READY by default; a merged PR alone never completes it. An Issue closed as completed is displayed as tracker closure, not independent proof of acceptance or deployment. Reopened Issues clear completion; not-planned or unknown closures stay distinct. Waiting/blocked/planned require explicit evidence. Conflicting mappings do not decorate folders. Issue-only workspaces retain the tree without local artifacts.

When GitHub CLI evidence is unavailable, local-docs may still show current-branch `IN PROGRESS` state but must not invent merged/completed state; Issue mode reports unavailable evidence without inventing Issue state.

## 3. Inspect status

Locate the Core-managed installer when present:

```text
tools/project-forge-vscode/work-item-status/install.py
```

For `status`, run it read-only:

```text
python tools/project-forge-vscode/work-item-status/install.py status --json
```

Check the configured work-item authority as well as `docs/work-items`. For Issue-only Projects, the tree is applicable, while folder decoration is not; do not create a competing local hierarchy. Invalid configuration, unavailable GitHub evidence and ambiguous mappings are diagnostic states, not empty or completed backlogs.

If either tracking model is applicable but the package-managed installer is absent, route to `/project-forge-update`; do not clone Project Forge source repositories or download loose extension files as a workaround.

A useful result is:

```text
WORK-ITEM EXPLORER STATUS

Local work-item folders .... PRESENT / NOT PRESENT
VS Code decorator files .... FILES PRESENT / NOT INSTALLED / ERROR
Host activation ............ VERIFIED BY HUMAN / UNVERIFIED / NOT APPLICABLE
Project workflow authority . UNCHANGED
```

`FILES PRESENT` means only that the expected extension files exist in the resolved extension-host directory. It does not prove host discovery or activation. The installer must not report a generic `ready` result merely from file presence.

For Remote - WSL, resolve the extension root in this precedence order:

1. explicit `--extensions-dir`;
2. `VSCODE_EXTENSIONS`;
3. the active VS Code Server root exposed by `VSCODE_AGENT_FOLDER`;
4. an unambiguous existing stable (`~/.vscode-server`) or Insiders (`~/.vscode-server-insiders`) server root;
5. the normal stable WSL server root when no server root exists yet.

If both stable and Insiders roots exist and no active/explicit root identifies the intended host, stop with an actionable ambiguity instead of guessing. Do not generalize the WSL default to SSH, Dev Containers, custom server roots, or other remote hosts.

## 4. Enable

Outside `/setup`, `/work-item-status enable` is explicit authorization for one bounded local editor change: install/update the Project Forge-owned extension in this developer's VS Code extensions directory. Normal `/setup` and `/setup local` already authorize the same bounded install when the configured tracking model is applicable, so do not ask for a second confirmation in that flow.

Run:

```text
python tools/project-forge-vscode/work-item-status/install.py install --json
```

The installer may replace older versions of **this same Project Forge extension only**. It must not install unrelated extensions, alter Project files, change work-item docs, or change Git/GitHub state.

If installation changes the extension, tell the developer to reload VS Code once. The install result may confirm file placement and `reloadRequired: true`, but activation remains `unverified` until the actual editor host discovers the extension after reload. When activation matters, confirm command discovery in the active VS Code window rather than inferring it from file existence or from a `code --list-extensions` invocation whose host binding is unknown.

The decorator then refreshes automatically and also exposes:

```text
Project Forge: Refresh Work Item Status
Project Forge: Work Item Diagnostics
```

The **Project Forge Work Items** Explorer view shows per-workspace groups and diagnostics. Open the exact Issue, linked specification (when present and workspace-contained), or linked PR from the view. Diagnostics confirm that the actual extension host is active and report read failures without exposing raw CLI output or credentials.

through the VS Code Command Palette.

Failure to install this editor decoration does **not** make Project setup, implementation, review, delivery, or deployment unready. `/setup` reports the editor dimension separately as action-needed/error and gives the smallest repair/update action without erasing otherwise-valid application/runtime readiness.

## 5. Disable

`/work-item-status disable` is explicit authorization to remove only Project Forge's own work-item-status extension from this developer's local VS Code extensions directory.

Run:

```text
python tools/project-forge-vscode/work-item-status/install.py uninstall --json
```

Do not remove any other extension. If files were removed, tell the developer to reload VS Code once.

## 6. Guided ending

Return:
- decorator file-installation state;
- host activation state when actually verified;
- whether local `docs/work-items` folders are present;
- a reminder that badges are evidence-derived and non-authoritative;
- the smallest relevant next action.

Do not turn this editor convenience into a source of Project workflow authority.
