---
name: analyze-work-item
description: "Assess new work proportionately and recommend its next step."
argument-hint: "<work-item ID>"
user-invocable: true
disable-model-invocation: true
---

# Analyze work item

Default entry for new work-item requests (natural language or explicit planning). Load on demand: no auto-invocation, extra session or CLI required. Skip only genuinely trivial direct work, unchanged previously analyzed scope/evidence, or approved-spec resume; state why. Trivial means typo-level; new behavior or files need at least lightweight analysis. Before resuming an approved spec, diff its scoped paths from the spec base and report what changed. Reassess material changes in scope, base or evidence.

Read full Issue or authoritative `brief.md`; verify base and changes read-only. Defer materializing preflight. Stay on `main`. Write no technical spec or code, create no branch and close nothing.

## Assess

Lightweight for clear bounded work: brief summary, no artificial questions or routine advisory; direct work remains eligible. Standard normally; deeper for ambiguity/consequence. Check relevance, delivered/remaining scope, maturity and contradictions. Use evidence; ask only outcome-changing questions. Material design: `/design`. Never slice silently. Recommend disposition for satisfied or obsolete work.

## Offer to save

Offer saving only for actual requirements edits or a substantive advisory worth recording. Otherwise summarize and route without a save prompt.

Preview exact edits or note, ID and destinations. Use `ask_user` or host prompt: **Update requirements**, **Save analysis note**, **Save both**, or **Keep in chat** (default). Omit inapplicable choices; without tool await explicit choice. Dismissal or silence saves nothing.

Save only selected outputs. Issue body/authoritative `brief.md`: preserve unrelated content and any `## Implementation Spec`. Substantive advisory: dated summary with base (Issue comment or local brief). No transcripts/unchanged rewrites; reconcile stale notes. Stop before planning if a required write or approval is missing or scope is invalidated.

## Chat summary

- ID/link; readiness: ready, needs requirements/design, obsolete/satisfied, blocked
- Scope/acceptance; complexity (Low/Medium/High/unknown), provisional risk (LIGHT/STANDARD/ELEVATED/unknown), reasons
- Model/effort (next/implementation/review); uncertainty
- Host, next action/copyable command, same/fresh session; decisions/prerequisites

Planning confirms risk/review authority; never downgrade. No implementation plan. Report saves/failures separately.

Batch triage on request; save with per-item consent.

## Models

Choose at session start; never switch mid-session. Check host support.

With existing evidence, optionally run `routing-advice --request JSON --json` (read-only). JSON: version 1, phase, workKind (deterministic/mechanical/substantive/unknown), complexity (low/medium/high/unknown), risk (LIGHT/STANDARD/ELEVATED/unknown), host (native/github-first/unknown). Advice: unknown availability is not eligibility. No new questions, AI calls, automatic launch, or route changes. No CLI: use guidance below.

- Analysis: Sol Medium, High if ambiguous; Sonnet 5.6 Medium if continuing implementation.
- Simple triage/docs: Luna Low or Medium; mechanical implementation: Luna Medium.
- Planning: Sol Medium, High if complex.
- Implementation/root cause: Sonnet 5.6 or Sol Medium, High if complex.
- Independent review: Terra Medium, High if complex.

Carbon only for justified exceptions. Fresh session only if needed.
