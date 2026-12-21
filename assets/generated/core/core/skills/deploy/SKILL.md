---
name: deploy
description: "Deploy only to an exact authorized project environment."
argument-hint: "<environment>"
user-invocable: true
disable-model-invocation: true
---
# Deploy

Resolve the exact configured environment and Production classification. The workflow must never silently default to Production and must never fall back to another environment/host/provider.

Require `/deployment-readiness <environment>` and current artifact, data, route, and rollback evidence. Stop if scope or evidence is ambiguous. A Production write requires its separate explicit `[PRODUCTION WRITE]` authorization.

Use project-owned deployment tooling. Report live checks actually observed; say `DEPLOYMENT VALIDATED` only after all required post-deploy checks pass. Deployment does not authorize teardown or other environments.
