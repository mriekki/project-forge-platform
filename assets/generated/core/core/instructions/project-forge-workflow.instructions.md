---
applyTo: "**"
---
# Project Forge Workflow

<!-- project-forge:workflow-rules:start -->
Constitution #1/#2/#6: one-owner home default; smallest conventional solution; no OS/process/lock ceremony for disposable/localhost DX without concrete risk.

Use configured work-item authority and repository-owned commands. Run `forge_cli.py preflight [<ID>]` and `branch <ID>` before bounded work.
Ordinary features do not read `docs/project-forge/*.md`. Tests use isolated data; preserve `CORE_BASELINE.json` and `PROJECT_FORGE_BASELINE.json`.
Use `/design` or `$design`, `/plan-work-item` or `$plan-work-item`, `/implement-work-item` or `$implement-work-item`, `/unblock` or `$unblock`, `/review-work-item` or `$review-work-item`, and `/learn` or `$learn`.
Plans use `.project-forge/spec-<slug>.md` (60 lines max), `## Ticket Coverage` and `Permanent Docs Impact:`. Cover the full ticket or obtain explicit partial-slice consent. Stop for **Approve Spec**; implementation requires genuine approval. Do not automatically create a background chat.
**LIGHT / STANDARD:** focused or structured self-review; scoped preparation and green CI. **ELEVATED:** explicit plan approval, a fresh-context `/review-work-item`, and meaningful pre-PR acceptance.
Use `forge_cli.py ship` for scoped local validation and commit, then `deliver --status` and one explicitly approved transition at a time.
Every merge requires explicit approval of the exact PR head and current base. Merge never authorizes release, publication, Production deployment, or destructive work.
`/retro` is optional and Default Off. Suggest only after explicit Developer opt-in; before analysis offer **Run retro / Defer until delivery completes / Skip**. Consent to analyze is not approval to write.
Keep context narrow; use RTK if present and recover raw evidence when needed. For `src/`, `web/`, or `tests/`, follow applicable existing `.github/instructions/{backend,frontend,tests}.instructions.md`.
<!-- project-forge:workflow-rules:end -->

**Mode 1 — Direct:** Luna executes bounded work. **Mode 2 — Split:** use `+ New Chat` when required. Where permitted, combine exact-PR acceptance and merge.

Use `vscode_askQuestions` for bounded decisions when available.

Copilot follows `AGENTS.md`. Source planning and the CLI compatibility guard allow 120 lines.
