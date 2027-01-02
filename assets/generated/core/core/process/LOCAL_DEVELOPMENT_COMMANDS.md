# Local Development Commands

## Project-owned operations

Each executable Project owns its build, run, stop, restart, status, debug, setup, and test commands. Prefer those commands over reconstructed framework commands. Tests use disposable or isolated databases and must never target mutable developer data. A failed project-owned command is a contract problem, not permission to silently use another database or runtime.

## VS Code runtime paths

Use **F5 (`dev-loopback`)** for fast local development with disposable data. It is local-only and is not evidence of real OAuth. Where the Project supports app-owned Compose, follow its runbook for persistent Local HTTPS; it is separate from F5 and Production. Do not expose local debug listeners.

## Work-item sources

Follow `.github/project-forge-workspace.json`:

- `local-docs` uses the accepted repository documents.
- `github-issues` uses the exact canonical Issue; linked local briefs may carry approved detail.
- `hybrid` combines Issue tracking with configured local specification context.

Do not create a parallel tracker or infer completion from a branch, commit, or merged PR.

## Review and merge

Use risk-appropriate review and the declared project checks. LIGHT/STANDARD may combine exact-PR acceptance and merge after scoped preparation, self-review, and green CI when policy permits. ELEVATED requires explicit plan approval, fresh-context `/review-work-item`, and pre-PR acceptance. Every merge is a separate explicit decision against the exact head and current base. Merge does not authorize release or Production.

## Local terminal prompts

Private passphrases, passwords, tokens, and keys stay in the developer-controlled local terminal or provider prompt; never paste them into chat or logs. When an authorized operation needs a passphrase, provide the exact non-secret command and leave secret entry to the Developer. Report only sanitized completion evidence.
