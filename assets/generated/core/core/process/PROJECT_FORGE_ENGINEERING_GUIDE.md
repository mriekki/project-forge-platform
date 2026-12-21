# Project Forge Engineering Guide

Project Forge keeps the common path direct: use AI for judgment and explanation, and deterministic project-owned tools for repeatable operations.

```mermaid
flowchart LR
  IDEA[Idea or work item] --> DESIGN[/design]
  DESIGN --> PLAN[/plan]
  PLAN --> EXEC[/exec]
  EXEC --> REVIEW[/review]
  REVIEW --> SHIP[Scoped ship + CI]
  SHIP --> LEARN[/learn, optional]
```

## Work items and authority

Read `.github/project-forge-workspace.json` when present. Follow its source:

| Source | Authority |
|---|---|
| `local-docs` | Accepted repository work-item documents |
| `github-issues` | Exact canonical Issue; linked local docs may supply approved detail |
| `hybrid` | Configured Issue tracking with repository-owned specification context |

Use the smallest adequate context. Resolve consequential requirements and design choices before writing an implementation plan. Do not invent a second backlog or duplicate the authoritative work item.

## Plan, execute, review

Use `/design` to settle material product or architecture choices. `/plan` defines bounded files, tests, risk, and acceptance in `.project-forge/spec.md` (at most 60 lines); wait for explicit approval. `/exec` implements only that scope. Ordinary feature work must not load deployment/recovery manuals. A new task or consequential scope change requires a revised accepted plan.

Use project-owned commands and isolated test resources. The review and merge gates scale with risk: LIGHT/STANDARD may combine exact-PR acceptance and merge after scoped preparation, self-review and green CI; ELEVATED requires explicit plan approval, fresh-context review and pre-PR acceptance. Merge approval is exact-head only. It never grants release or Production authority.

## Delivery and learning

`forge_cli.py ship` verifies scoped changes and the declared project checks. Report what actually ran and what remains unverified. `/learn` is optional and non-blocking. Use the root [`WORKFLOW.md`](../WORKFLOW.md) for a quick command and session reference.
