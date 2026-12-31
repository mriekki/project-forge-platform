---
name: unblock
description: "Resolve a recorded blocker without replacing independent review."
argument-hint: "[work-item ID]"
user-invocable: true
disable-model-invocation: true
---

Use fresh Sol or Sonnet 5.6. Match safe slug or sole blocker: `.project-forge/blocker-<slug>.md`, `spec-<slug>.md`, scoped Git status/diff or authorized private Issue-linked draft. Refuse missing/mismatched/ambiguous/uncontained/archived evidence. Read the full Issue/brief and relevant source/tests.

Native resume: preflight/branch, verify ref/commit/parent and base/spec/predecessor; fetch/apply exact delta. Never merge draft refs. Stop on conflict/drift.

Verify approval; fix minimally and rerun exact failing command (not execution authority). The two-fix limit applies. If blocked, retain blocker and name action; otherwise delete only matching blocker. If chat inadequate, explain:

Next step: Open + New Chat -> a capable model and paste: /implement-work-item <ID>

If complete, `ship` and end with its exact `nextSteps` bullets. Terra reviews independently.

Invalidated design: preview unapproved replacement, destination, native Issue `Todo` and cleanup. Use `ask_user` or selectable equivalent: **Save revised draft** or **Keep blocker and stop** (default); otherwise require explicit consent. On consent save (`forge_cli.py spec save <ID> --state draft`; local-docs stays local), verify, then delete only that blocker. Otherwise keep it; report failures.

Next step: Approve and save the revised spec with /plan-work-item <ID>
