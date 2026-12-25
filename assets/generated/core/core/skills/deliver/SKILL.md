---
name: deliver
description: "Scoped delivery with separate PR and merge gates."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---
# Deliver

`forge_cli.py ship` validates allowed paths and exact base/head, then commits locally with a receipt; it never pushes.

Prefer the 0-token **Delivery Cockpit** (`Deliver` in VS Code) for PR creation, live CI watch, base sync, and guarded merge/cleanup. From the CLI, run `deliver --status [--work-item ID] --json`, then guard state/head/base (`--expected-pr-content` on merge) and disambiguate with `--work-item` or `--pr`.

ELEVATED PR preparation requires an independent `READY` review at exact `HEAD` and Builder acceptance. Merge requires exact-PR approval and passing required checks (`--approve-merge`, optionally with `--confirm-cleanup`). Never combine PR creation and merge.

New PRs: for one verified open Issue, choose close-on-merge or keep-open (`--close-issue N` or `--keep-issue-open N`; otherwise omit). Preserve existing PRs (`PR_NEEDS_PUSH` fast-forwards updates without `--force`).

Preserve unrelated work and baselines. Merge grants no release, publication, Production, or destructive authority.
