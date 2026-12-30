---
name: plan-work-item
description: "Create a bounded, reviewable implementation plan."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Plan work item

Resolve authority, read the full Issue (`gh issue view <N>`) or authoritative `brief.md`, and run `forge_cli.py preflight <ID>` (Source: `tools/dev/forge.py preflight --issue N`). In browser ChatGPT, verify the same authority and repository state through the owning workflow. Stay on `main`; never switch branches.

Before drafting, check only the current repository evidence and accepted decisions needed to tell what still needs doing. Reuse recorded `/analyze-work-item` results without re-asking resolved questions unless evidence changed; still verify callers, tests and coverage. If obsolete, cite the evidence and recommend a disposition; do not draft or close. If partly satisfied, distinguish delivered from remaining requirements. Challenge gaps, contradictions, stale assumptions, and needless complexity. Recommend simpler alternatives when evidence supports them. Ask focused questions only for material decisions; straightforward work proceeds without extra questions.

Record only agreed requirements changes in the authoritative Issue or `brief.md`, preserving unrelated content. If a material decision remains open or the authorized host cannot record a required change, report the blocker and stop before drafting.

Before locking a material design, inspect relevant real callers or consumer examples, interface/schema invariants, and contract tests; verify design-changing external/runtime assumptions with the smallest authorized probe.

Define scope, non-goals, risks, paths, checks, rollback, and acceptance. Calibrate `Risk:` by consequence: `STANDARD` by default (including tested additive, reversible SQLite migrations), `LIGHT` for small doc/copy/CSS/test tweaks, `ELEVATED` for auth/passkeys/sessions/crypto, credentials/trust roots, destructive or irreversible migrations, remote Production deployment/teardown, npm publication/admission, or review/constitution governance.

Cover the full Work Item: map each acceptance criterion to `COVERED` in `## Ticket Coverage`. Before drafting partial scope, get explicit consent via `ask_user` or the host's decision prompt; prefix the heading `[PARTIAL SLICE 1/N]` and list omissions. Slice consent is not spec approval.

Keep specs at most 60 lines (Source: 120; CLI retains its 120-line compatibility guard). Present in chat (`--state draft` if saved first); stop for **Approve Spec** of that scope. Save approved private Issue specs automatically with `forge_cli.py spec save <ID> --state approved` (Source: `tools/dev/forge.py spec save --issue N --state approved`; ChatGPT: authorized Issue-body update). Native save syncs `.project-forge/spec-<slug>.md` and requests non-blocking `Todo`. No manual edits or pointers. For `local-docs`, write that spec offline (`forge_cli.py plan-status <ID>` when applicable).

Include exactly one `Permanent Docs Impact:` line: `none (<concise reason>)` or comma-separated exact repo-relative `README.md` / `docs/...` paths; list each among spec targets. Keep ticket scope notes separate. Honor `docImpactHints`: declare `docs/architecture/DATA.md` for schema/SQLite/migrations; consult `docs/project-forge/LOCAL_APPLICATION_DEPLOYMENT.md` if `LOCAL_ROLLOUT.json` is flagged. Never read `.project-forge/archive/**` or unrelated `spec-*.md`.

Use owning-component and workflow evidence, not path guesses. For multiple P0 workflows or a high-coupling/P0 module, name them under `[HIGH BLAST-RADIUS / MULTI-KIT CI]`; this does not authorize slicing. Do not crawl `docs/project-forge/*.md` for routine product work; consult only directly relevant deployment/recovery guidance for enablers. No implementation, baseline mutation, release, or Production authority.
