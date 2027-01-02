# Project Forge Workflow

Constitution #1/#2/#6: one-owner home, smallest conventional solution; no OS/process/lock ceremony without concrete disposable/localhost DX risk.

```mermaid
flowchart LR
  ANALYZE[/analyze-work-item] --> DESIGN[/design if needed]
  ANALYZE --> PLAN
  ANALYZE -->|bounded direct| SHIP
  DESIGN --> PLAN[/plan-work-item]
  PLAN -->|approved| IMPLEMENT[/implement-work-item]
  IMPLEMENT --> SHIP[Scoped ship + local receipt]
  SHIP -->|LIGHT / STANDARD: self-review + CI| DELIVER[deliver status/apply]
  SHIP -->|ELEVATED or requested| REVIEW[/review-work-item]
  REVIEW -->|READY| DELIVER
  DELIVER -->|one approved transition| PR[PR / merge / cleanup]
  SHIP --> LEARN[/learn, optional]
```

New work defaults to `/analyze-work-item`; follow its depth/skip/reassessment rules. Direct work remains eligible.

| Skill | Purpose |
|---|---|
| `/design` | Resolve product/architecture choices |
| `/analyze-work-item <ID>` | Assess new work and route proportionately |
| [`/plan-work-item <ID>`](skills/plan-work-item/SKILL.md) | Record agreed requirements; plan full ticket; stop for approval |
| `/implement-work-item [<ID>]` | Implement only the approved ticket spec |
| `/unblock [<ID>]` | Resolve a recorded blocker; finish approved work |
| `/review-work-item [<ID>]` | Review exact diff (`ELEVATED` or requested) |
| `/learn` | Explain or practice on request |

Read the full authoritative Issue/brief and necessary callers/contracts/tests; before implementation or review read the matching approved spec. New consumer specs: 60 lines max; Source: 120 lines; existing approved consumer specs retain the 120-line CLI compatibility guard. Include `## Ticket Coverage` and `Permanent Docs Impact:`; full ticket unless explicit partial-slice consent.

## Deterministic CLI

Use `forge_cli.py`.

| Command | Use |
|---|---|
| `setup [--check\|--apply]` | Inspect/apply setup explicitly |
| `preflight [<ID>] [--spec PATH]` | Check authority, state, and selected spec |
| `spec show\|save <ID>` | Issue-body spec |
| `branch <ID>` | Select/create `work/<slug>` from verified `main` |
| `ship --title ... --base-sha ... --allow-path ...` | Validate/commit scoped changes locally; receipt |
| `deliver --status [--json]` | Read-only delivery state |
| `deliver --apply --expected-state ... --expected-head ... --expected-base ...` | Apply one explicitly approved, freshly guarded transition |
| `sync-issues [--dry-run\|--apply] [--overwrite]` | Create/hydrate GitHub Issues from requirements/bootstrap manifests |
| `update-package [--version X.Y.Z] [--apply]` | Preview or apply an exact package update |
| `migrate-consumer [--preview\|--apply]` | Preview/apply supported consumer migration |

## Golden rules

Luna: mechanical; Sonnet 5.6/Sol: nontrivial; Sol plans; Terra reviews fresh. Choose at start; **never switch models mid-session**. Planner may implement approved plan. Bound context; **97% cache reuse** target. Spec approval bounds execution, not expanded scope/delivery.

Use **F5 (`dev-loopback`)** for declared local Preview/Debug with disposable data. Persistent Local and Production are separate app-owned Compose environments when supported by the Project. Follow the Project runbook or opted-in Console **Publish** action and the separate authority in [`deploy`](skills/deploy/SKILL.md).

Ordinary features skip [`docs/project-forge/`](docs/project-forge/) deployment/recovery manuals. [`learning/`](learning/) optional.
