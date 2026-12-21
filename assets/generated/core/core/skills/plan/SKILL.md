---
name: plan
description: "Create a bounded, reviewable implementation plan."
user-invocable: true
disable-model-invocation: true
---

# Plan

Resolve the exact work item, authority, accepted base, scope, non-goals, risks, and relevant project-owned commands. Identify affected files, focused checks, rollback considerations, and acceptance.

For split execution, write `.project-forge/spec.md` in at most 60 lines and stop for explicit **Approve Spec**. Approval applies only to that scope.

For ordinary product feature work, never crawl or load `docs/project-forge/*.md`; consult a specific deployment or recovery document only for that enabler work. Do not implement, mutate managed baselines, or imply release or Production authority.
