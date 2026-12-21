---
name: start-work
description: "Compatibility entry for planning and executing a work item."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---
# Start Work

1. Run `forge_cli.py preflight [<ID>]`.
2. Resolve the project's configured work-item authority.
3. Use `/plan` to define bounded scope and checks.
4. Wait for any required plan approval.
5. Use `/exec` only within the accepted plan.
6. For ordinary feature work, never read `docs/project-forge/*.md`.
7. Load a specific deployment or recovery document only for that enabler.

This compatibility entry does not authorize writes, merge, release, or Production.
