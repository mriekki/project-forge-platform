---
name: deploy
description: "Deploy only to an exact authorized project environment."
argument-hint: "<environment>"
user-invocable: true
disable-model-invocation: true
---
# Deploy

Resolve the exact configured environment and Production classification. Must never silently default to Production and never fall back to another environment/host/provider.

For app-owned Compose, read `deploy/home/compose.yaml` and the Project's operating runbook. Use the Console **Publish** action when opted in. Otherwise use the Project's documented `docker compose` commands. No managed gateway or direct-container fallback.

Require successful CI for the exact default-branch commit and an `immutable-private-release` (`release-image.json`) receipt binding it to the private image digest. Preview the exact environment, digest, mounts and retained rollback image. Pull the new digest before replacing `app`; preserve data and key mounts. Publication and deployment need separate exact-subject confirmation.

For remote targets, require `/deployment-readiness <environment>`, artifact/data/route/rollback evidence, and explicit `[PRODUCTION WRITE]` for Production. Stop on ambiguity.

Verify `/health`, `/version`, and the running container's `.Image` against the pulled digest. Report observed checks; say `DEPLOYMENT VALIDATED` only after applicable post-deploy checks pass. No teardown authority.
