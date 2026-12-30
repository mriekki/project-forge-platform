# Project Forge Workflow

One-owner home default: Constitution #1/#2/#6 — smallest conventional solution, no OS/process/lock ceremony for disposable/localhost DX without concrete risk.

```mermaid
flowchart LR
  IDEA[Question or work item] --> DESIGN[/design]
  DESIGN --> PLAN[/plan-work-item]
  PLAN -->|approved| IMPLEMENT[/implement-work-item]
  IMPLEMENT --> SHIP[Scoped ship + local receipt]
  SHIP -->|LIGHT / STANDARD: self-review + CI| DELIVER[deliver status/apply]
  SHIP -->|ELEVATED or requested| REVIEW[/review-work-item]
  REVIEW -->|READY| DELIVER
  DELIVER -->|one approved transition| PR[PR / merge / cleanup]
  SHIP --> LEARN[/learn, optional]
```

| Skill | Purpose |
|---|---|
| `/design` | Resolve product/architecture choices |
| `/analyze-work-item <ID>` | Refine an uncertain ticket |
| [`/plan-work-item <ID>`](skills/plan-work-item/SKILL.md) | Check relevance; record agreed refinements before planning the full ticket; stop for spec approval |
| `/implement-work-item [<ID>]` | Implement only the approved ticket spec |
| `/unblock [<ID>]` | Resolve a recorded blocker; finish approved work |
| `/review-work-item [<ID>]` | Review exact diff (`ELEVATED` or requested) |
| `/learn` | Explain or practice on request |

Read the full authoritative Issue/brief and necessary callers/contracts/tests; before implementation or review read the matching approved spec. New consumer specs: 60 lines max; Source: 120 lines; existing approved consumer specs retain the 120-line CLI compatibility guard. Include `## Ticket Coverage` and `Permanent Docs Impact:`; full ticket unless explicit partial-slice consent.

## Deterministic CLI

Run the project's `forge_cli.py`.

| Command | Use |
|---|---|
| `setup [--check\|--apply]` | Inspect or explicitly apply setup |
| `preflight [<ID>] [--spec PATH]` | Check authority, state, and selected spec |
| `spec show\|save <ID>` | Issue-body spec |
| `branch <ID>` | Safely select or create `work/<slug>` from verified `main` |
| `ship --title ... --base-sha ... --allow-path ...` | Validate and commit scoped changes locally; write receipt |
| `deliver --status [--json]` | Read-only delivery state |
| `deliver --apply --expected-state ... --expected-head ... --expected-base ...` | Apply one explicitly approved, freshly guarded transition |
| `sync-issues [--dry-run\|--apply] [--overwrite]` | Deterministically create or hydrate GitHub Issues from requirements/bootstrap manifests |
| `update-package [--version X.Y.Z] [--apply]` | Preview or apply an exact package update |
| `migrate-consumer [--preview\|--apply]` | Preview or apply supported consumer migration |

## Golden rules

Luna: mechanical work; Sonnet 5.6 or Sol: nontrivial; Sol plans; Terra reviews fresh. Choose at session start; **never switch models mid-session**. A planner may implement its approved plan. Bound context; aim for **97% cache reuse**. Spec approval bounds execution, not expanded scope or delivery.

Use **F5 (`dev-loopback`)** for declared local Preview/Debug; **`:18443`** is shared HTTPS for real OAuth, not interchangeable. Isolate test data. With enrolled local HTTPS, Console Deploy Local/Stop Local use deterministic [`deploy`](skills/deploy/SKILL.md) commands with one confirmation. Gateway and remote deployment need separate authority.

Ordinary features skip deployment/recovery manuals in [`docs/project-forge/`](docs/project-forge/). [`learning/`](learning/) is optional.
