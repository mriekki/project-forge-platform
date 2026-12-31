---
name: manage-backlog
description: "Review backlog health or capture one idea with explicit confirmation."
argument-hint: "[idea]"
user-invocable: true
disable-model-invocation: true
---
# Manage backlog

Run `python3 -B tools/project-forge-core/forge_cli.py backlog --json` first.
Summarize observation gaps, merged-PR reconciliation and stale or duplicate
evidence, then present the top five ready items with short rationale.

For a single idea, search open and closed Issues before proposing one concise
new Issue; avoid duplicates. Preview the exact draft, updates or closures
and their destinations. Distinguish COMPLETED, NOT_PLANNED and duplicates.
For proposed writes, use `ask_user` or the host's selectable prompt: **Apply shown changes**
or **Keep in chat** (default). If no prompt is available, wait for explicit
Builder confirmation. Dismissal or silence writes nothing. Apply only the
confirmed changes and report outcomes. Never close merely because a PR merged
or create requirements documentation for backlog capture.
