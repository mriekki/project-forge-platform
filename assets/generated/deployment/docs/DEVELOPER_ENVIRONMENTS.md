# Developer Environments

Generated Projects use the application's ordinary local development workflow.
Open the Project in VS Code and press **F5** to start its documented debug
profile. The application owns that profile and its local dependencies; the
Deployment Kit does not insert a Forge-managed runtime.

## Application-owned Compose

The application owns its Compose files, services, proxy, local data, and
configuration. Use the application's documented commands to start, inspect,
and stop those services. Compose remains the application's deployment
contract on a target as well; the Kit does not take ownership of application
containers or data.

## Exact private image Publish

Private image publication is a separate, explicit workflow. From a clean
checkout of the Project's default branch:

```text
project-forge-deploy publish publish-preview --root .
project-forge-deploy publish publish-apply --root . --expected-preview <preview-digest>
```

Review the preview's exact repository, default-branch commit, successful
Project CI run, private package identity, platform, and confirmation phrase.
Apply only that unchanged preview and type the exact phrase it displays. The
command dispatches the Project's publication workflow; it does not deploy the
result. Use its immutable publication receipt for a later deployment preview.

## Independent SSH access

Target Access describes a user-scoped SSH profile and strict host-key
verification. For example:

```text
project-forge-deploy workstation doctor
project-forge-deploy target doctor <target>
project-forge-deploy target verify <target>
```

`target agent-session` can prepare the local key agent for one normal Kit
command. SSH readiness is not deployment approval; the wrapped command keeps
its own checks and write gates. See [Target Access](TARGET_ACCESS.md),
[Workstation Onboarding](WORKSTATION_ONBOARDING.md), and
[SSH Agent Sessions](SSH_AGENT_SESSIONS.md).

## Compose deployment and Production gate

Inspect the exact publication and environment state, then preview the selected
immutable release:

```text
project-forge-deploy publish status --root .
project-forge-deploy publish environment-status --root . --environment staging --json
project-forge-deploy publish deploy-preview --root . --environment staging --run-id <publication-run>
```

Apply only after reviewing a fresh preview and supplying its exact confirmation
for the immutable image. Production requires the separate
`DEPLOY PRODUCTION <immutable-image>` confirmation shown by the Production
preview. A changed receipt, target, or preview requires a new review; SSH
verification, local F5, and private image publication do not authorize a
Production deployment.
