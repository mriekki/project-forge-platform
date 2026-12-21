# Project Forge Workflow

```mermaid
flowchart LR
  IDEA[Question or work item] --> DESIGN[/design]
  DESIGN --> PLAN[/plan]
  PLAN -->|approved| EXEC[/exec]
  EXEC --> REVIEW[/review]
  REVIEW --> SHIP[Scoped ship + green CI]
  SHIP --> LEARN[/learn, optional]
```

| Skill | Purpose |
|---|---|
| `/design` | Resolve material product and architecture choices |
| `/plan` | Define scope, checks, risks, and acceptance |
| `/exec` | Implement only the approved plan |
| `/review` | Review the exact diff and evidence |
| `/learn` | Explain or practice on request |

## Deterministic CLI

Run the project's `forge_cli.py` from its documented location.

| Command | Use |
|---|---|
| `setup [--check\|--apply]` | Inspect or explicitly apply setup |
| `preflight [<ID>]` | Check authority, state, and declared commands |
| `ship --title ... --base-sha ... --allow-path ...` | Verify and prepare scoped delivery |
| `update-package [--version X.Y.Z] [--apply]` | Preview or apply an exact package update |
| `migrate-consumer [--preview\|--apply]` | Preview or apply supported consumer migration |

## Golden rules

Luna executes; Terra reviews in a fresh context; Sol handles architecture. Keep prompts and always-loaded context bounded. Aim for **97% cache reuse**; start a fresh session for a different role and **never switch models mid-session**. Plan approval bounds execution; it does not authorize scope expansion.

**F5 (`dev-loopback`)** is the fast local development path. **`:18443`** is the shared HTTPS gateway for real OAuth checks; the paths are not interchangeable. Tests use isolated data.

Ordinary feature work must not load deployment/recovery manuals. See [`docs/project-forge/`](docs/project-forge/) for specific deployment or recovery enablement, and [`learning/`](learning/) for optional learning material.
