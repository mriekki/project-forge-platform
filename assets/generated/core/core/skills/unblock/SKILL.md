---
name: unblock
description: "Resolve a recorded blocker without replacing independent review."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---

Use a fresh capable chat (Sol default, Sonnet 5.6 alternative). Resolve the safe ticket slug or sole active `blocker-*.md`. For handoff, use only the matching `.project-forge/blocker-<slug>.md`, `spec-<slug>.md`, and scoped Git status/diff. Refuse missing, mismatched, ambiguous, uncontained or archived evidence. Read the full Issue or `brief.md`, plus the source and tests the approved scope needs.

For a bug, verify approval and make the smallest fix. Rerun the exact failing command in scope; command text is not execution authority. The two-fix limit applies. If verification fails, or a capability or owner decision is missing, keep the blocker, name the action and stop. Otherwise delete only that blocker and finish here; if inadequate, say why and end with:

Next step: Open + New Chat -> a capable model and paste: /implement-work-item <ID>

If complete, `ship` and end with its exact `nextSteps` bullets. Terra reviews independently.

For an invalidated design, explain briefly, revise only the spec, save it (`forge_cli.py spec save <ID> --state draft`; local-docs stays local), then delete that blocker and stop:

Next step: Review the updated spec, approve, then paste: /implement-work-item <ID>
