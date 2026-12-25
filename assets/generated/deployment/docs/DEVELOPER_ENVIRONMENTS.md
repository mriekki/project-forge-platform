# Developer Environments — Workflow v2

`/setup` prepares this workstation or one exact named environment. It uses project-owned setup scripts and reports verified readiness; it does not silently provision Production or replace project configuration.

## Local development

Use the Project's declared commands and isolated test resources. The `F5` `dev-loopback` path is for fast local Preview / Debug without Docker. Where a Project is enrolled on dedicated protected local HTTPS at `https://localhost`, `Deploy Local` and `Stop Local` use `LOCAL_ROLLOUT.json` and the Deployment Kit rollout commands with one confirmation. The shared HTTPS gateway on `:18443` exercises the shared route when configured; these paths are distinct from remote deployment readiness.

## Readiness and work-item flow

Use `/progress` to summarize observed state and identify the next action. Use `/deployment-readiness <environment>` only for a deployment/recovery enabler or a selected deployment outcome. It resolves the exact environment and placement before reporting readiness; unknown facts remain unknown.

`LOCAL WORKSPACE READY` means local development prerequisites passed, not that remote deployment or Production is authorized. `ENVIRONMENT READY TO DEPLOY` is a separate pre-deploy state. After deployment, report `POST-DEPLOY VALIDATION PENDING` until live checks actually pass.

## Credentials and artifacts

GitHub/GHCR credentials stay local and are used only by the operation that needs them. Never paste secrets into chat or tracked files. A workstation may acquire an artifact and transfer it through the **workstation-mediated artifact path** without exposing registry credentials to a remote host.

Managed placements without a supported adapter remain `CATALOG GAP / PLANNED`; deferred environments remain `DEPLOYMENT INTENTIONALLY DEFERRED`. Remote inspection is `[REMOTE READ ONLY]` unless an exact authorized write is separately approved.

## Migration for existing developers

Existing workstations keep their project-owned commands, data, and accepted environment bindings. Inspect current state before changing it; preserve custom setup and isolate tests. Review the exact proposed changes before applying any migration. No setup, merge, or readiness result grants Production deployment authority.
