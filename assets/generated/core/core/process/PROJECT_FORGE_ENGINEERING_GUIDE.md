# Project Forge Engineering Guide

Project Forge keeps the common path direct: use AI for judgment and explanation, and deterministic project-owned tools for repeatable operations.

```mermaid
flowchart LR
  IDEA[Idea or work item] --> DESIGN[/design]
  DESIGN --> PLAN[/plan-work-item]
  PLAN --> IMPLEMENT[/implement-work-item]
  IMPLEMENT --> SHIP[Scoped ship + CI]
  SHIP -->|LIGHT / STANDARD| DELIVER[deliver]
  SHIP -->|ELEVATED or requested| REVIEW[/review-work-item]
  REVIEW -->|READY| DELIVER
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

Use `/design` to settle material product or architecture choices. `/plan-work-item <ID>` maps all Work Item criteria in `## Ticket Coverage` and defines files, tests and risk in `.project-forge/spec-<slug>.md` (at most 60 lines); wait for explicit approval. Source has a separate 120-line planning limit; the CLI's 120-line compatibility guard does not invalidate existing approved specs. `/implement-work-item [<ID>]` reads the Work Item and spec and implements only that approved scope. A new task or consequential scope change requires a revised accepted plan.

Every spec includes exactly one `Permanent Docs Impact:` line: `none (<concise reason>)` or comma-separated exact repo-relative `README.md` / `docs/...` paths. Include declared paths among the targets, and keep ticket/brief scope notes separate. Never read `.project-forge/archive/**` or unrelated `spec-*.md` files.

Use project-owned commands and isolated test resources. The review and merge gates scale with risk: LIGHT/STANDARD may combine exact-PR acceptance and merge after scoped preparation, self-review and green CI; ELEVATED requires explicit plan approval, fresh-context review and pre-PR acceptance. Merge approval is exact-head only. It never grants release or Production authority.

## Delivery and learning

`forge_cli.py ship` verifies scoped changes and the declared project checks. Report what actually ran and what remains unverified. `/learn` is optional and non-blocking. Use the root [`WORKFLOW.md`](../WORKFLOW.md) for a quick command and session reference.
