---
name: implement-work-item
description: "Implement only the accepted plan in the current project."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---

# Implement work item

Read full Issue (`gh issue view <N>`) or authoritative `brief.md` and approved spec. Native `forge_cli.py preflight <ID>` materializes Issue `## Implementation Spec` to `.project-forge/spec-<slug>.md`, failing closed on conflicting edits; Browser ChatGPT reads Issue directly. Local-docs/legacy use the local spec. Stop if unavailable, ambiguous, or requirements omitted without approved `[PARTIAL SLICE]` heading (e.g. `[PARTIAL SLICE 1/2]`). Verify genuine human approval; file/status is not approval.

Read matching `.project-forge/review-<slug>.md` (`forge_cli.py review-record <ID> --status`) if present; carry unresolved findings forward. Prior verdict does not cover new HEAD.

Planning alone creates no branch. After approval before edits, choose owning policy's route; discover/reuse compatible refs, stop on ambiguity/divergence/unrelated work. Native `forge_cli.py branch <ID>` selects/creates `work/<slug>` and requests non-blocking `In progress` (Source: `tools/dev/forge.py branch --issue N`). Where installed policy authorizes private GitHub-first delivery use its work branch; where explicitly authorized for native-required drafts use private Issue-specific `handoff/<slug>` only, never a delivery candidate. No force, overwrites or direct main writes.

Where authorized, preserve meaningful approved checkpoints at natural stops/blockers and before native handoff. Record exact repo/ref/commit, base/spec, parent/dependencies, checks/gaps and next action on authorized private Issue. Before writes verify private owner/repo, authority/credentials, live base/ref, exact parent/scope/modes/tree/privacy and guarded ref; ZIP/patch only if blocked or disallowed, with recovery evidence. Native resume requires preflight/branch, verified ref/delta and predecessor/base/spec reconciliation; apply only scoped delta, never merge drafts directly. Native ship/review/CI/acceptance remain separate.

Never call `create_session` automatically; if policy requires split, human opens `+ New Chat`; otherwise continue. Stay within approved paths, behavior and verification. Read necessary callers/contracts/tests; `ship --allow-path` bounds writes/staging, not reads. Use project-owned commands, isolated data; preserve managed baselines/unrelated work. Prefer smallest complete solution, existing facilities and focused defect reproduction; no speculative abstraction, dependencies or mock-only proof.

If the same check, CI run, finding or rebase conflict fails after two targeted fixes, stop; sooner without evidence, missing capability, invalidated plan or owner/provider decision. Preserve progress. Natively write ignored `.project-forge/blocker-<slug>.md` (30 lines): Work Item & Branch, exact Failing Command, Observed Error (10 sanitized lines), Attempted Fixes/outcomes, Remaining Spec Work. If not ignored report instead. Without checkout record matching blocker on authorized private Issue. Exclude secrets/consumer data; report actual location.

Next step: Open + New Chat -> Sol (gpt-6.2-sol) and paste: /unblock <ID>

Run focused checks, inspect full diff, report exact outcomes. For frontend (`*.tsx`, `*.jsx`, `*.css`) with preflight `declaredCommands` reporting `browser` or `loopback`, run bounded headless Playwright or `dev-loopback` before ship. Use `forge_cli.py ship` for scoped evidence. Request revised plan before material scope/design changes. No implicit PR, merge, release or Production authority. After `ship` succeeds, end with its exact `nextSteps` bullets verbatim. Do not restate review/qualification prose. Never invoke, pipe or automate `accept-risk` or `--phase accept-risk`; only Owner uses Delivery Cockpit **Accept Risk (Owner Override)** or interactive `accept-risk`.
