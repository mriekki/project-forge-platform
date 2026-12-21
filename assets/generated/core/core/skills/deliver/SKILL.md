---
name: deliver
description: "Compatibility entry for scoped delivery with an explicit merge gate."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---
# Deliver

Use `forge_cli.py ship` for the accepted scope, project-owned checks, and exact base/head.
Review the complete diff and report observed CI.
Do not stage unrelated work or alter managed baselines.
Stop before merge for explicit acceptance of the exact PR head.
Merge never authorizes release, publication, Production, or destructive work.
Record required checks and unverified behavior accurately.
