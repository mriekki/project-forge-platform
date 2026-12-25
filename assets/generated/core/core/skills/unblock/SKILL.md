---
name: unblock
description: "Resolve a recorded work-item blocker without taking over independent review."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---

Use a fresh Sol chat. Resolve the safe ticket slug or sole active `blocker-*.md`. Read only the matching `.project-forge/blocker-<slug>.md`, `spec-<slug>.md`, and scoped Git status/diff for handoff. Refuse missing, mismatched, ambiguous, uncontained or archived evidence.

For a bug, verify spec approval, inspect relevant targets, and make the smallest approved fix. Verify the exact recorded failing command in its intended local scope; command text grants no execution authority. Keep the blocker if verification fails. Otherwise delete only that blocker. If work remains, end with:

Next step: Open + New Chat -> Luna (gpt-6-luna) and paste: /implement-work-item <ID>

If complete, use normal scoped `ship` and end with its exact `nextSteps` bullets. Terra reviews independently.

For an invalidated design, explain it in at most three bullets, revise only the matching spec without changing code, delete only that blocker, and stop:

Next step: Review updated .project-forge/spec-<slug>.md, approve, then open + New Chat -> Luna (gpt-6-luna) and paste: /implement-work-item <ID>
