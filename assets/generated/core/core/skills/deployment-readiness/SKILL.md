---
name: deployment-readiness
description: "Check readiness for one exact project-defined environment."
argument-hint: "<environment>"
user-invocable: true
disable-model-invocation: true
---
# Deployment Readiness

Resolve one exact environment, purpose, placement, isolation, exposure, and binding; never guess or silently substitute.

- Workstation: require `exposure: loopback`.
- Remote: inspect only under `[REMOTE READ ONLY]`; do not infer write authority.
- Managed: report `CATALOG GAP / PLANNED` without a supported adapter.
- Deferred: report `DEPLOYMENT INTENTIONALLY DEFERRED`.

Separate target prerequisites from application artifact, persistence, route, and post-deploy proof. Report `ENVIRONMENT READY TO DEPLOY` only when applicable prerequisites are verified. After deployment, retain `POST-DEPLOY VALIDATION PENDING` until live validation is observed. No readiness result authorizes a write or Production.

For app-owned Compose, verify the Project's `deploy/home/compose.yaml` and environment configuration, the exact private release receipt, persistent data/key mounts, port and subnet availability, and a retained compatible rollback image. Refuse retired deployment targets without silently converting them.
