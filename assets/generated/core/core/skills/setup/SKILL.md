---
name: setup
description: "Compatibility entry for deterministic project and environment setup."
argument-hint: "[setup target]"
user-invocable: true
disable-model-invocation: true
---
# Setup

Run `forge_cli.py setup` for status or explicitly selected setup actions.
Use the Project's existing setup scripts for application-specific prerequisites.
For a generated Project with GitHub Issues selected, run `forge_cli.py sync-issues --initialize --dry-run --json`.
Present the missing approved initial work-item IDs, repository, and any missing V1 label.
Only after explicit confirmation, run `forge_cli.py sync-issues --initialize --apply --expected-plan <preview-planSha256> --json`.
Never use ordinary sync or overwrite to initialize; preserve existing open and closed Issues.
Verify the result and open the verified GitHub Issue list using the Developer Console Backlog action or GitHub directly. If incomplete, preview again before retrying.
If the installed package does not support initialization, report action needed; do not claim the backlog is ready.
Inspect before changing files; preserve unrelated configuration and managed baselines.
Use the Project's app-owned Compose runbook for persistent Local setup; F5 is disposable. Keep OAuth credentials in the Project's approved secret store.
Never put credentials, passphrases, or private keys in chat.
Setup readiness is not deployment or Production authorization.

Optional Archify `--help`: `tools/project-forge-setup/archify.py` (Source: `packages/core/tools/setup_maintenance/archify.py`).
