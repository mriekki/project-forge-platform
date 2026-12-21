---
name: progress
description: "Compatibility entry for read-only project and work-item status."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---
# Progress

Run `forge_cli.py preflight [<ID>]` for current repository and work-item evidence.
Report only observed status; use unknown when evidence is unavailable.
Separate work-item state from deployment state.
Identify the owner of the next action.
Do not mutate project, Git, GitHub, environment, or deployment state.
Suggest the next applicable skill without claiming asynchronous work.
