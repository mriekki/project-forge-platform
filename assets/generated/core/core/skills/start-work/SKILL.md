---
name: start-work
description: "Compatibility entry for planning and executing a work item."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---
# Start Work

1. Resolve work-item authority.
2. Apply `/analyze-work-item <ID>` read-only; state any narrow skip reason.
3. If proceeding: Run `forge_cli.py preflight [<ID>]` after analysis.
4. Use `/plan-work-item <ID>` to define bounded scope and checks; create `work/<slug>` with the CLI `branch` command. Wait for any required plan approval. Never branch before approval.
5. Use `/implement-work-item [<ID>]` only within the accepted ticket spec.
6. Skip `docs/project-forge/*.md` for ordinary features; load deployment/recovery docs only for that enabler.

This compatibility entry does not authorize writes, merge, release, or Production.
