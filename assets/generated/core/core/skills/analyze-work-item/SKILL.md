---
name: analyze-work-item
description: "Refine an uncertain work item and recommend its next step."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Analyze work item

For substantive or uncertain work; clear or trivial items may skip it. Read the full Issue (`gh issue view <N>`) or authoritative `brief.md` and only relevant current evidence (`forge_cli.py preflight <ID>`). Stay on `main`. Write no technical spec or code, create no branch and close nothing.

## Assess

Check relevance, what is already delivered or partly satisfied, scope maturity and contradictions. Answer repository-resolvable questions from evidence; ask only unresolved choices that change the outcome. Challenge needless complexity. Route material architecture or product decisions to `/design`. Never slice scope silently. Recommend a disposition for satisfied or obsolete work.

## Record

Propose changes to outcome, requirements, scope, acceptance criteria, constraints and evidence. Write them to the Issue or brief only after the user approves, preserving other content and any `## Implementation Spec`. Store no transcripts and make no unchanged rewrites. If a required write or approval is missing, or accepted scope is invalidated, stop before planning.

## Always finish in chat

- ID and link; readiness: ready, needs requirements or design, obsolete or satisfied, or blocked
- Refined scope and acceptance, saved or unsaved
- Engineering complexity (Low, Medium, High, unknown) with reason
- Provisional consequence risk (LIGHT, STANDARD, ELEVATED, unknown) with reason
- Model and effort for the next step, implementation and review; note uncertain or unsupported settings
- Host, shortest next action, copyable command, and same or fresh session
- Open decisions and prerequisites

The risk is advisory: planning confirms risk and review authority; never downgrade from this note. Give no implementation plan.

For substantive items, when authorized, save the same summary as a dated advisory note naming the analyzed base: an Issue comment, or for local work a note in the declared brief. Keep it separate from requirements and spec, and say whether it was saved. Reconcile stale notes; never repeat an unchanged one.

On request, triage several items read-only; record each only with its own agreement.

## Models

Choose at session start; never switch mid-session. Check host support and say when effort is unknown.

| Work | Model, effort |
|---|---|
| This analysis | Sol Medium; High if ambiguous; Sonnet 5.6 Medium if continuing into implementation |
| Simple triage or docs | Luna Low or Medium |
| Mechanical implementation | Luna Medium |
| Planning | Sol Medium; High if complex |
| Implementation or root cause | Sonnet 5.6 or Sol; Medium, High if complex |
| Independent review | Terra Medium; High if complex |

Carbon only for a justified exceptional question. Recommend a fresh session if this one is inadequate.
