---
name: plan-work-item
description: "Create a bounded, reviewable implementation plan."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Plan work item

Resolve authority; read the full Issue (`gh issue view <N>`) or `brief.md`. Run `forge_cli.py preflight <ID>` (Source: `tools/dev/forge.py preflight --issue N`); browser ChatGPT verifies equivalent state through the owning workflow. Stay on `main`.

Verify remaining scope with current evidence. Reuse `/analyze-work-item` decisions unless evidence changed; verify callers, contracts, tests and coverage. For obsolete work cite evidence and recommend disposition without drafting or closing. Distinguish delivered from remaining requirements. Challenge gaps, contradictions and complexity; ask only material questions.

For decisions use `ask_user` or the host's selectable prompt; otherwise wait for an explicit choice. Dismissal or silence saves nothing. Before drafting, show any needed requirements edits and destination (Issue body or `brief.md`). Offer **Save requirements & continue** or **Keep in chat** (default). Preserve unrelated content and the existing spec. Report the blocker and stop if a needed edit is declined or fails, or a material decision remains open.

Check real callers, interface/schema invariants and contract tests before locking material designs; probe design-changing assumptions minimally and within authority.

Define scope, non-goals, paths, checks, rollback and acceptance. `Risk:` defaults to `STANDARD` (including tested reversible additive SQLite changes); `LIGHT` for small doc/copy/CSS/test tweaks; `ELEVATED` for auth, secrets/trust, destructive or irreversible migrations, remote Production, npm publication/admission, or governance.

Map each acceptance criterion to `COVERED` in `## Ticket Coverage`. Get explicit consent before drafting partial scope; prefix `[PARTIAL SLICE 1/N]` and list omissions. Slice consent is not spec approval.

Present the full spec in chat: at most 60 lines (Source: 120; CLI retains its 120-line compatibility guard). Disclose destination and side effects. Offer **Approve & save spec**, **Request changes**, or **Keep in chat** (default). Show revisions and ask again.

Only **Approve & save spec** approves and persists the shown spec. Private Issues: `forge_cli.py spec save <ID> --state approved` (Source: `tools/dev/forge.py spec save --issue N --state approved`; browser ChatGPT: authorized Issue-body update). Native save syncs `.project-forge/spec-<slug>.md` and requests non-blocking `Todo`. For `local-docs`, save there offline. No draft, separate status transition, manual edits or pointers. Report save outcome; an unsaved spec isn't ready.

After verifying the save, give the copyable next step `/implement-work-item <ID>`, a model and effort suited to the work and host, and whether to use this or a fresh chat. Do not start implementation. If kept in chat or saving failed, give the next action without suggesting implementation.

Include one `Permanent Docs Impact:` line: `none (<concise reason>)` or comma-separated repo-relative `README.md` / `docs/...` paths in spec targets. Separate ticket scope notes. Honor `docImpactHints`: `docs/architecture/DATA.md` for schema/SQLite/migrations; consult `docs/project-forge/LOCAL_APPLICATION_DEPLOYMENT.md` for flagged `LOCAL_ROLLOUT.json`. Never read `.project-forge/archive/**` or unrelated specs.

Name evidence-backed multiple P0 workflows or high-coupling/P0 modules under `[HIGH BLAST-RADIUS / MULTI-KIT CI]`; no implied slicing. Read only directly relevant deployment/recovery guidance. No implementation, baseline mutation, release or Production authority.
