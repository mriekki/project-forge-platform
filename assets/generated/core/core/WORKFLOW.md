# Project Forge Workflow

Personal/home development for one owner is the default. Apply Constitution principles #1, #2 and #6: choose the smallest conventional solution, and add no OS, process or lock ceremony for disposable or localhost DX without a concrete risk.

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
| `/design` | Resolve material product and architecture choices |
| `/plan-work-item <ID>` | Write `.project-forge/spec-<slug>.md`; stop for approval |
| `/implement-work-item [<ID>]` | Implement only the approved ticket spec |
| `/unblock [<ID>]` | Resolve Luna's recorded blocker in a fresh Sol chat |
| `/review-work-item [<ID>]` | Review exact diff (`ELEVATED` or requested) |
| `/learn` | Explain or practice on request |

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

Luna executes; Terra reviews in a fresh context; Sol handles architecture. Keep prompts and always-loaded context bounded. Aim for **97% cache reuse**; start a fresh session for a different role and **never switch models mid-session**. Spec approval bounds execution; it does not authorize scope expansion or delivery.

**F5 (`dev-loopback`)** is the fast local development path. **`:18443`** is the shared HTTPS gateway for real OAuth checks; the paths are not interchangeable. Tests use isolated data.

Ordinary feature work must not load deployment/recovery manuals. See [`docs/project-forge/`](docs/project-forge/) for specific deployment or recovery enablement, and [`learning/`](learning/) for optional learning material.

Use Preview / Debug (F5) for the declared dev-loopback workflow. Where the dedicated enrolled local HTTPS profile is configured, Console Deploy Local and Stop Local use the deterministic [`deploy`](skills/deploy/SKILL.md) commands with one confirmation. Shared gateway and remote deployment retain separate prerequisites and authority.
