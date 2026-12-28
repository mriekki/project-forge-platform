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
new Issue; avoid duplicating an existing item. Preview exact proposed closures
and updates. Distinguish COMPLETED, NOT_PLANNED and duplicates. Apply Issue
writes only after explicit Builder confirmation; never close merely because a
PR merged. Do not create requirements documentation for backlog capture.
