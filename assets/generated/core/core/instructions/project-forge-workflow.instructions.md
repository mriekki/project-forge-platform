---
applyTo: "**"
---
# Project Forge Workflow

<!-- project-forge:workflow-rules:start -->
Constitution #1/#2/#6: one-owner home default; smallest conventional solution; no OS/process/lock ceremony for disposable/localhost DX without concrete risk.

Read full authoritative Issue/brief and necessary callers/contracts/tests; implementation/review: read matching approved spec. Run `forge_cli.py preflight [<ID>]` after analysis; `branch <ID>` after approval.
Ordinary features skip `docs/project-forge/*.md`; isolate test data; preserve `CORE_BASELINE.json` and `PROJECT_FORGE_BASELINE.json`.
New work: load `/analyze-work-item` or `$analyze-work-item` first (lightweight when clear); skip only for typo-level edits, unchanged already-analyzed work, or approved-spec resume; state why. New behavior or files are not trivial. Before resuming a spec, diff its scoped paths from its base. Reassess material changes.
Use `/design` or `$design`, `/plan-work-item` or `$plan-work-item`, `/implement-work-item` or `$implement-work-item`, `/unblock` or `$unblock`, `/review-work-item` or `$review-work-item`, `/learn` or `$learn`.
New consumer specs: 60 lines max; Source: 120 lines; existing approved consumer specs retain the 120-line CLI compatibility guard. Preserve Issue-resident authority; local-docs uses `.project-forge/spec-<slug>.md`. Include `## Ticket Coverage`, `Permanent Docs Impact:`; full ticket unless explicit partial-slice consent. Stop for **Approve Spec**; genuine approval required; stay within scope. No automatic background chat.
**LIGHT / STANDARD:** focused or structured self-review, scoped preparation, green CI. **ELEVATED:** explicit plan approval, fresh-context `/review-work-item`, meaningful pre-PR acceptance.
`forge_cli.py ship` validates/commits locally; `deliver --status`, then one explicitly approved transition at a time.
Every merge requires explicit approval of the exact PR head and current base. Merge never authorizes release, publication, Production deployment, or destructive work.
`/retro`: optional, Default Off; after explicit Developer opt-in, before analysis offer **Run retro / Defer until delivery completes / Skip**. Consent to analyze is not approval to write.
Narrow context; RTK if present; recover raw evidence. For `src/`, `web/`, `tests/`, follow applicable `.github/instructions/{backend,frontend,tests}.instructions.md`.
<!-- project-forge:workflow-rules:end -->

**Mode 1 — Direct:** Luna executes mechanical work; nontrivial work uses Sonnet 5.6 or Sol. **Mode 2 — Split:** use `+ New Chat` when required. Where permitted, combine exact-PR acceptance and merge.

Use `vscode_askQuestions` for bounded decisions when available.

Copilot follows `AGENTS.md`.
