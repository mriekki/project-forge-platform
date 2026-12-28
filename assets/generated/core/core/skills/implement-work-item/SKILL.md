---
name: implement-work-item
description: "Implement only the accepted plan in the current project."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---

# Implement work item

For private GitHub Issues, read the full Issue (`gh issue view <N>`) including its approved `## Implementation Spec` section (`forge_cli.py preflight <ID>` or `spec show <ID> --sync --require-approved` automatically materializes `.project-forge/spec-<slug>.md` on native checkouts and fails closed on conflicting local edits; Browser ChatGPT reads the Issue directly without local files). Local-docs and legacy local approvals retain `.project-forge/spec-<slug>.md`.

Before editing, read both the full Work Item (`gh issue view <N>`, `forge_cli.py preflight <ID>` and linked Issue, or authoritative `brief.md`) and its approved `.project-forge/spec-<slug>.md`. Stop if either is unavailable, the spec match is ambiguous, or a core requirement was omitted without an explicitly approved `[PARTIAL SLICE]` heading (for example `[PARTIAL SLICE 1/2]`). Verify genuine human approval; a spec file or status text is not approval.

Read the ticket's `.project-forge/review-<slug>.md` when present (`forge_cli.py review-record <ID> --status`). Carry forward unresolved findings; do not guess that a previous verdict covers a new HEAD.

After approval and before coding, run `forge_cli.py branch <ID>`; Source uses `tools/dev/forge.py branch --issue N`. This selects or creates the matching `work/<slug>` branch and requests the non-blocking `In progress` Issue status transition. Never call `create_session` automatically. If policy requires a split, stop for the human to open `+ New Chat`; otherwise execute in the approved current chat. Stay within approved paths, behavior, and verification.

Read any repository file needed to ground callers, helpers, contracts or tests. `ship --allow-path` limits modified/staged files, not reads. Use project-owned commands and isolated test data. Preserve managed baselines and unrelated work.

If the same check fails after two targeted fixes, stop immediately. Preserve valid progress. Write ignored `.project-forge/blocker-<slug>.md` (at most 30 lines): Work Item & Branch, exact Failing Command, Observed Error (at most 10 sanitized lines), Attempted Fixes (2 strikes, with outcomes), and Remaining Spec Work. Exclude secrets and real consumer data. If the path is not ignored, stop and report that instead of writing it.

Blocker saved to .project-forge/blocker-<slug>.md.

Next step: Open + New Chat -> Sol (gpt-6.2-sol) and paste: /unblock <ID>

The Console copy action provides the same command.

Run focused checks, inspect the complete diff, and report exact outcomes. When changed paths include frontend UI files (`*.tsx`, `*.jsx`, `*.css`) and `preflight` `declaredCommands` reports a `browser` or `loopback` command, run a bounded headless Playwright or `dev-loopback` render check before `ship`. Use `forge_cli.py ship` for scoped delivery evidence. Stop and request a revised plan before a material scope or design change. No implicit release, Production, PR, or merge authority.
After `ship` succeeds, end with its exact `nextSteps` bullets verbatim — do not restate abstract review or qualification prose. Never invoke, pipe, or automate `accept-risk` or `--phase accept-risk`; if residual review risk is accepted by the Owner, point to Delivery Cockpit **Accept Risk (Owner Override)** or interactive `accept-risk`.
