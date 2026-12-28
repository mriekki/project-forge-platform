---
name: review-work-item
description: "Review an exact implementation diff and observed evidence."
user-invocable: true
disable-model-invocation: true
---

# Review work item

**Check #1 — Work-Item Completeness.** Read the full GitHub Issue (`gh issue view <N>`) or authoritative `brief.md`, and compare its criteria with the approved spec and exact diff. Flag dropped or broken criteria unless explicitly excluded by human-approved `[PARTIAL SLICE]` scope. Missing Work Item evidence is not alignment.

For private GitHub Issues, verify the Issue's approved `## Implementation Spec` section (`forge_cli.py spec show <ID> --sync --require-approved` or `preflight <ID>` materializes `.project-forge/spec-<slug>.md` if missing and fails closed on conflicts; Browser ChatGPT reads the Issue directly). Local-docs and legacy local approvals retain their local rules.

Read `forge_cli.py review-record <ID> --status` first. If `ignored` is false, ask the Builder to add `/.project-forge/review-*.md` to the local exclude file shown by `git rev-parse --git-path info/exclude`, then recheck. `pass: 0` permits one full review. If `pass >= 1`, verify prior fixes and evidence gaps; only security/credential leaks, data loss, or broken Issue criteria can be new blockers. New minor findings are `OBSERVATION`s. Escalate unresolved material findings rather than starting another full pass.

Apply the Constitution's material-risk rule. Reserve **BLOCKING** for concrete defects, security or credential leaks, or ownership/contract breaks; do not block on hypothetical local races or theoretical edge cases. State missing evidence without claiming it passed.

Review exact base/HEAD, relevant tests and observed CI. Do not edit implementation or Git. For a ticket implementation, persist the structured submission using `forge_cli.py review-record <ID> --record` (JSON on stdin; Source uses `tools/dev/forge.py review-record --issue <ID>`). Submit `head`, `issueAligned` (true/false/null if unverified), `findings` (`id`, `severity`, `category`: `security`, `data-loss`, `issue-ac` or `other`, `path`, `evidence`, `remedy`), and `resolved` (IDs of verified fixed blockers or closed evidence gaps). Exclude credentials and sensitive evidence. Report the persisted **READY**, **CHANGES REQUIRED**, or **INSUFFICIENT EVIDENCE** verdict; review grants no approval. Delivery carries `READY` forward only across a verified same-branch/base ancestor delta of ordinary non-governance docs or dedicated test files; any runtime, config, skill, or governance diff requires review on exact `HEAD`.

If a blocker was wrong when filed, reverify the same HEAD at the current ticket branch tip and add `retract: {"id":"finding-id","reason":"why the original finding was incorrect"}` to the JSON submission. Omit that ID from `findings` and `resolved`. The recorder keeps an audit observation and saves the original finding and reason under `project-forge/review-retractions` in the Git common directory, outside the replaceable review record. Never retract a blocker to mark a fix verified or clear an unresolved risk. Never invoke, spoof, or automate `accept-risk` or `--phase accept-risk`; residual-risk overrides belong exclusively to the human Owner in Delivery Cockpit or an interactive terminal.
