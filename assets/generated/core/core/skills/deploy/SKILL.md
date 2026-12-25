---
name: deploy
description: "Deploy only to an exact authorized project environment."
argument-hint: "<environment>"
user-invocable: true
disable-model-invocation: true
---
# Deploy

Resolve the exact configured environment and Production classification. Must never silently default to Production and never fall back to another environment/host/provider.

For dedicated enrolled workstation HTTPS (`LOCAL_ROLLOUT.json`), use Console **Deploy Local** / **Stop Local** or `forge_cli.py deploy local --apply [--stop]` (`--status` to inspect; `--no-build [--image sha256:…]` to reuse an image) with one confirmation. Shared gateway and remote targets remain separate.

For remote targets, require `/deployment-readiness <environment>`, artifact/data/route/rollback evidence, and explicit `[PRODUCTION WRITE]` for Production. Stop on ambiguity.

Use project-owned tooling. Report observed live checks; say `DEPLOYMENT VALIDATED` only after post-deploy checks pass. No teardown authority.
