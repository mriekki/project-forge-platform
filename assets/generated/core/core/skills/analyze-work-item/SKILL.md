---
name: analyze-work-item
description: "Refine an uncertain work item and recommend its next step."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Analyze work item

Skip clear or trivial work. Read the full Issue (`gh issue view <N>`) or authoritative `brief.md` and relevant evidence (`forge_cli.py preflight <ID>`). Stay on `main`. Write no technical spec or code, create no branch and close nothing.

## Assess

Check relevance, delivered and remaining scope, maturity and contradictions. Resolve what evidence can; ask only outcome-changing questions. Challenge complexity; route material design to `/design`. Never slice silently. Recommend a disposition for satisfied or obsolete work.

## Offer to save

Show the analysis and exact requirements edits first. For new output, name the work item and destinations; use `ask_user` or the host's selectable prompt: **Update requirements**, **Save analysis note**, **Save both**, or **Keep in chat** (default). Omit inapplicable choices. Without the tool, wait for an explicit choice. Dismissal or silence saves nothing.

Save only selected outputs. Requirements go in the Issue body or authoritative `brief.md`; preserve unrelated content and any `## Implementation Spec`. For substantive work, save the shown summary as a separate dated advisory naming the analyzed base (Issue comment or local brief). No transcripts or unchanged rewrites; reconcile stale notes. Stop before planning if a required write or approval is missing or accepted scope is invalidated.

## Chat summary

- ID and link; readiness: ready, needs requirements or design, obsolete or satisfied, or blocked
- Refined scope and acceptance
- Complexity (Low, Medium, High, unknown) and provisional risk (LIGHT, STANDARD, ELEVATED, unknown), with reasons
- Model/effort for next step, implementation and review; flag uncertainty
- Host, next action, copyable command, and same or fresh session
- Open decisions and prerequisites

Planning confirms risk and review authority; never downgrade from this note. Give no implementation plan. Report each save outcome separately, including failures.

On request, triage several items read-only; record each only with its own agreement.

## Models

Choose at session start; never switch mid-session. Check host support.

| Work | Model, effort |
|---|---|
| This analysis | Sol Medium; High if ambiguous; Sonnet 5.6 Medium if continuing into implementation |
| Simple triage or docs | Luna Low or Medium |
| Mechanical implementation | Luna Medium |
| Planning | Sol Medium; High if complex |
| Implementation or root cause | Sonnet 5.6 or Sol; Medium, High if complex |
| Independent review | Terra Medium; High if complex |

Carbon only for justified exceptions. Recommend a fresh session if needed.
