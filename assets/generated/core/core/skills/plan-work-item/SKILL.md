---
name: plan-work-item
description: "Create a bounded, reviewable implementation plan."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Plan work item

Resolve authority and read the full Work Item (`gh issue view <N>` or the authoritative `brief.md`). Run `forge_cli.py preflight <ID>`; Source uses `tools/dev/forge.py preflight --issue N`. Planning stays on `main` and never switches branches. Define scope, non-goals, risks, affected paths, checks, rollback, and acceptance.

Calibrate `Risk:` by consequence, not path or size: default to `STANDARD` (`LIGHT` for small doc/copy/CSS/test tweaks) for product features, UI/Webviews, API endpoints, CLI/DX helpers, bugfixes, and additive, reversible SQLite migrations covered by automated tests. Use `ELEVATED` only for concrete high-consequence boundaries: auth/passkey/session/crypto enforcement, secrets/credentials/trust roots, destructive or irreversible data migrations, remote Production deployment/teardown mechanics, npm publication/admission guards, or core review/constitution governance.

Before locking a material design, inspect only its relevant real callers or consumer examples, affected interface/schema invariants, and contract tests; if an external/runtime assumption could change the design, verify it with the smallest authorized probe. Keep routine LIGHT work direct.

Default to 100% of the Work Item. In `## Ticket Coverage`, map each Issue acceptance criterion to a `COVERED` bullet. Never silently defer or slice. If proposing partial scope, stop and use `ask_user` (or the host's explicit human decision prompt) before writing the spec. Only with consent, prefix the spec heading with `[PARTIAL SLICE 1/N]` and name every omitted criterion. Partial-scope consent does not replace spec approval.

Write `.project-forge/spec-<slug>.md` (at most 60 lines), then mark a uniquely resolved open GitHub Issue `Todo` with `forge_cli.py plan-status <ID>`; Source uses its separate 120-line planning limit and `tools/dev/forge.py plan-status --issue N`. The CLI retains its 120-line compatibility guard for existing approved specs. This status update is non-blocking when native statuses or permission are unavailable. Stop for explicit **Approve Spec**; approval applies only to that scope.

Include exactly one `Permanent Docs Impact:` line: `none (<concise reason>)` or comma-separated, exact repo-relative `README.md` / `docs/...` paths. List every declared repo path among the spec's targets; keep any ticket/brief scope note separate. Honor `preflight` `docImpactHints`: declare `docs/architecture/DATA.md` for schema/SQLite/migration work, and consult `docs/project-forge/LOCAL_APPLICATION_DEPLOYMENT.md` when `LOCAL_ROLLOUT.json` is flagged. Never read `.project-forge/archive/**` or unrelated `spec-*.md` files.

## Blast radius and multi-kit CI

Assess the proposed paths using known owning-component and workflow evidence in the consumer Project; do not infer Source CI from path names. If they trigger more than one P0 component workflow or touch a module marked high-coupling/P0, include `[HIGH BLAST-RADIUS / MULTI-KIT CI]` and name the affected workflows/modules. This is informational, not authority to split or drop scope.

For ordinary product feature work, never crawl or load `docs/project-forge/*.md`; consult a specific deployment or recovery document only for that enabler work. Do not implement, mutate managed baselines, or imply release or Production authority.
