---
applyTo: "**"
---
# Project Forge Workflow

Constitution #1/#2/#6: one-owner home default; smallest conventional solution; no OS/process/lock ceremony for disposable/localhost DX without concrete risk.

Use the Project's configured work-item authority and repository-owned commands. Keep ordinary product feature work focused: **do not read `docs/project-forge/*.md`**. Load a specific deployment or recovery document only for deployment/recovery enabler work.

Choose the workflow proportional to risk:

- **LIGHT / STANDARD:** perform focused or structured self-review, scoped preparation, and green CI. Where policy permits, combine exact-PR acceptance and merge in one explicit decision.
- **ELEVATED:** obtain explicit plan approval, a fresh-context `/review-work-item`, and meaningful pre-PR acceptance. Review the exact current head before any merge.

Every merge requires explicit approval of the exact PR head and current base. Merge never authorizes release, publication, Production deployment, or destructive work.

**Mode 1 — Direct:** Luna resolves a small, clear task and executes the bounded change.
**Mode 2 — Split chats, not scope:** `/plan-work-item <ID>` writes `.project-forge/spec-<slug>.md` (120 lines max) with `## Ticket Coverage`. Stop for **Approve Spec**. `/implement-work-item [<ID>]` requires genuine approval and reads the Work Item and spec; do not auto-create a chat. Wait for `+ New Chat` when required, or execute in the approved current chat. Use `ship` for scoped local validation/commit, then `deliver --status` and one explicitly approved transition at a time.

Use Project-owned build, run, and test commands. Automated tests must use the repository's isolated/disposable test database, never mutable developer data. Use structured choice UI (`vscode_askQuestions` when available) for bounded human decisions.

Treat `CORE_BASELINE.json` and `PROJECT_FORGE_BASELINE.json` as ownership evidence; do not edit managed files or baselines to make drift disappear.

`/retro` is optional and Default Off. Suggest only after explicit Developer opt-in; before analysis offer **Run retro / Defer until delivery completes / Skip**. Consent to analyze is not approval to write.
