---
name: start-work
description: Assess requirement readiness and implementation risk, prepare and review the implementation plan when warranted, then begin bounded implementation only after the required human authorization.
argument-hint: "<work-item ID, external key, or concise change>"
user-invocable: true
disable-model-invocation: true
---

# Start Work

Native Codex invocation is `$start-work` through `.agents/skills/start-work/SKILL.md`; GitHub Copilot uses `/start-work`. Both use this same Core contract. If native plan surfaces or `vscode_askQuestions` are unavailable, show the proportionate plan and any required human approval gate in conversation; **never** treat Codex invocation itself as plan or implementation approval. See `docs/project-forge/CODEX_EXECUTION_SURFACE.md`.

## 0. Invocation and implementation boundary

`/start-work` is the orchestration entry point for preparing a work item to be implemented. Its invocation authorizes read-only context resolution, requirement-readiness assessment, risk classification, and implementation planning.

Invoking `/start-work` does **not** by itself authorize substantive implementation, code writes, or implementation branch setup. For **STANDARD**, a clear bounded human implementation request can authorize work once material choices are resolved, where repository policy permits; otherwise obtain approval before affected writes. **ELEVATED** requires explicit final plan/code-write approval.

For **LIGHT** work, there is no mandatory formal plan. The human-selected implementation action may authorize bounded implementation directly when the scope is tiny, obvious, and low-risk.

Never blur these states:

```text
/start-work invoked
≠ plan approved
≠ implementation authorized
```

## 1. Resolve the requested work

Use the primary development workspace by default. Verify the actual working directory, repository, branch, base commit, HEAD, and working-tree state before implementation. Create another worktree or clone only for necessary isolation, parallel work, or validation; reuse a suitable existing workspace when safe.

Read `.github/project-forge-workspace.json` when present.

Resolve only the context needed:
- authoritative work-item source,
- parent/grouping context when actually available,
- optional Product/Feature/Enabler briefs according to configured authority,
- local detailed requirements when permitted/present,
- relevant decisions/ADRs/architecture/standards,
- current code/tests and branch/diff when relevant.

Do not require local briefs when the repository uses Jira/Issues. Do not invent external content.

When the host can open repository review surfaces, foreground the PRIMARY authoritative requirement/work-item artifact when human review is needed. Treat additional briefs/ADRs/design documents as CONTEXT or TRACEABILITY unless they are themselves the approval subject.

### GitHub Issues with existing local Markdown

When `workItemSource` is `github-issues`, fetch the **exact canonical Issue** in the code-owning repository, including relevant comments, dependencies, PRs and actual state. If the Developer supplies a stable local `FB-...`, `EN-...` or another work-item ID, resolve its unique GitHub Issue from verified explicit mapping/links before work. A legacy ID is not an Issue number. Missing or conflicting mapping requires reconciliation; do not select a similarly named Issue speculatively.

If that Issue links an existing `docs/work-items/<ID>-.../` folder, load only its matching Product/Feature/Enabler brief, previously approved `requirements.md`, implementation plan and ADR context. GitHub Issue is **PRIMARY for engineering tracking**; repository Markdown is the approved **SUPPLEMENTAL specification**. Preserve previous human approval without automatic reapproval, reset, deletion, copied Issue body or reinterpretation of `Status: APPROVED` as delivered. If Issue acceptance contradicts an approved detailed requirement, require reviewed reconciliation through `/refine-requirements` before implementation.

A LIGHT bug does not need local `docs/work-items/` files if its Issue and code/tests suffice. STANDARD/ELEVATED work may reuse an existing exact work-item-specific plan path when durable planning is useful; otherwise use the current host's plan surface or the established Project docs convention. Include the real Issue URL and exact plan path in the implementation-approval review surface, without skipping normal Reviewer/human gates.

## 2. Check requirement readiness before planning

Assess:
- outcome clarity,
- acceptance criteria/validation expectations,
- material domain/engineering rules,
- dependencies/cross-work-item context,
- unresolved human decisions,
- requirement authority/status.

Ask:

```text
Does detailed precision matter?
Does the authoritative source contain enough detail?
If local requirements exist, are they DRAFT or APPROVED?
Are material decisions unresolved?
```

If detailed precision is warranted but incomplete, recommend `/refine-requirements` or `/grill-me` rather than silently inventing behavior. `/grill-me` may remain read-only or, when the human selects its session-level reconciliation option, write resolved decisions into permitted authorities.

If local requirements are DRAFT and carry material behavior, human approval is the gate before substantive planning/implementation. Before that approval, follow `HUMAN_GATES.md`: identify and foreground the PRIMARY requirements review surface when the host supports it.

If requirements are already sufficient/approved under the configured model, do not force another refinement cycle.

### CI/policy evidence is not a start-work gate

When requirements say CI/checks must pass before a later merge, release, or deployment action, use repository-configured workflows/checks plus observable repository policy/mergeability as the planning evidence available now.

Do not interpret words such as `required CI` or `required checks` as a mandate to discover GitHub branch-protection/ruleset admin settings before implementation can begin. Those settings may provide additional evidence later when they are observable, but inability to read them is not by itself a blocker.

Do not ask the human to open GitHub Settings and transcribe required-check names merely to proceed with `/start-work`. Stop and ask only when actual evidence conflicts or missing policy information creates a concrete unresolved decision that materially affects implementation or the later consequential action.

### Conditional platform dependency assessment

At readiness/plan assessment, and again only when material new evidence arises during implementation, check relevant installed package/component baselines, managed ownership, supported capabilities, actual release evidence and existing work. Stay silent for ordinary consumer-only work: no new mandatory artifact, question or command.

- Consumer-only or already installed supported capability: continue the normal workflow or reuse the capability.
- A compatible published fix already exists: recommend the exact-version `/project-forge-update` preview; do not create a duplicate upstream request.
- Shared defect: use `/upstream-fix`; missing or materially changed reusable capability: use `/brainstorm` with the same upstream authority and safe intake rules.
- Combined work: identify the consumer and upstream scopes separately; preserve independently useful consumer work and mark only actually dependent work blocked.
- Unknown ownership, support or release: report the missing evidence; do not guess a canonical repository or version.

When material, identify the exact dependency, owner evidence, affected work, independent work, risk and one recommended action. Follow the role-aware routing, public-intake and resume rules in `/upstream-fix`. Recommend ChatGPT for substantial cross-repository maintainer work when its actual access supports it; a safe separate canonical VS Code workspace is equally valid. Ordinary Builders use public request intake, never assumed private access. Assessment alone authorizes no issue submission, upstream write, update, implementation or new approval scope.

## 3. Classify risk

Classify consequences, detectability, reversibility, uncertainty and cost of recovery, not file count, package mapping or number of components. Follow current repository policy and escalate unresolved material risk; a stricter policy takes precedence.

### LIGHT

Routine bounded, low-risk changes. No formal plan; explicit bounded authorization, focused checks and self-review.

### STANDARD

Ordinary features, tooling, skills, UX, compatible refactoring or moderate complexity. Use a brief substantive plan with material choices resolved, explicit bounded implementation authorization, suitable checks and structured self-review by default. Independently review only when the human requests it or a specific material unresolved risk/complexity justifies another perspective; escalate serious risk to ELEVATED.

For eligible LIGHT/STANDARD work, HUMAN_GATES.md permits explicitly authorized scoped PR preparation after satisfactory review/checks, then one human meaningful-diff acceptance + merge decision after exact-head green CI. Otherwise obtain meaningful pre-PR acceptance. No merge authority is implied.

### ELEVATED

Material security/authentication/authorization, credentials/trust, release/admission integrity, breaking architecture/contracts, serious concurrency/data-loss/recovery risk, governance changes, destructive or Production consequences, or hard-to-reverse material decisions. Test/doc-only changes to those controls retain their actual risk. Use approved requirements/ADR as needed, proportionate plan, independent plan challenge for unresolved consequential decisions (or stricter policy), explicit final plan/code approval, stronger targeted verification and genuine independent implementation/security review, then meaningful pre-PR acceptance and normal delivery. Record why a duplicate challenge is unnecessary when an accepted exact bounded design resolves the decisions.

Explain the risk and actual review type. Self-review inspects the actual diff against requirements, ownership, regression/edge cases, relevant tests, residual risk and skipped checks; never label it independent. Compare accepted criteria with implementation and observed evidence; identify material residual acceptance gaps, distinguish blocking defects or mandatory missing proof from eligible deferrable gaps, and route unresolved material gaps to the material residual acceptance decision in `/deliver` before applicable acceptance/merge. Reuse an applicable explicit disposition. Discovering a gap alone does not require independent review; reassess actual risk and apply existing gates to material scope changes. Reuse applicable CI and prior evidence. Use the capable current session; request another reviewer or native evidence only when genuinely necessary.

## 4. Optional learning checkpoint

For STANDARD/ELEVATED work, once requirements are ready, coaching may be offered but is never required. When the human needs to choose, render a **single-select structured choice** through the host UI when available; in VS Code use the native question surface such as `vscode_askQuestions`.

Relevant choices are:
- `Continue without coaching` — `RECOMMENDED` default;
- `/coach` for a short pre-build concept review;
- `/grill-me` for challenge rather than teaching;
- `Stop`.

Use a numbered text list only when structured choice UI is unavailable. For LIGHT work, do not interrupt with coaching unless requested.

## 5. Planning rules and plan gate

For STANDARD/ELEVATED work:
- use the current host's planning capability;
- plan approach, affected areas, key decisions, risks, non-scope, and verification;
- when behavior materially changes, surface likely documentation impact using the existing documentation instructions and optional change-to-docs review in `/docs check`; include affected owned guidance in scope where appropriate, without a separate plan or gate;
- do not auto-launch implementation subagents while planning;
- do not create mandatory `spec.md` or `tasks.md`;
- save a durable plan only when it is useful across sessions or for genuinely complex/risky work;
- require explicit bounded implementation authorization; for STANDARD, a separate plan approval is needed only for unresolved material decisions or stricter policy; ELEVATED requires explicit final plan approval.

For ELEVATED work, apply the independent plan challenge rule above and in HUMAN_GATES.md. Reconcile material Reviewer findings into the final proposed plan first. The human reviews that final plan, not an earlier plan plus unresolved reviewer objections.

### Present the review surface before asking for approval

Only when a separate plan gate is required, follow the human-review-surface contract from `HUMAN_GATES.md` and `INTERACTIVE_SESSION_GUIDE.md`.

PRIMARY review subject is the final proposed implementation plan. Prefer:
1. the host's native plan surface when it can be foregrounded;
2. a durable plan document when one exists and is useful;
3. otherwise the full substantive plan in the conversation.

If a durable plan is a repository artifact, resolve its exact work-item-specific path from the current work-item authority/gate state before opening it. Do not select a global plan, another work item's artifact, or a focus-derived file.

In VS Code, when the Project Forge companion review command/tool is available, request presentation of that exact artifact. Record the actual presentation outcome when the host reports one, including rendered Markdown vs editor fallback vs unavailable/failed. If the host exposes a stronger native plan/review surface, use that instead.

If automatic opening is unavailable or fails, keep the gate usable: include the exact plan link/path inside the question and provide a deterministic manual fallback. For Markdown in VS Code on Windows, tell the human to open the exact linked file and press `Ctrl+Shift+V`.

Before rendering the gate, state explicitly:

```text
Implementation has NOT started.
```

Then present a gate equivalent to:

```text
IMPLEMENTATION PLAN REVIEW REQUIRED

Work item: <ID / key / concise change>
Risk: <STANDARD | ELEVATED>
Approval subject: final proposed implementation plan
Primary artifact: <exact clickable work-item plan link/path | native plan surface>
Presentation: <rendered Markdown opened | editor fallback opened | automatic opening unavailable/failed | native plan foregrounded>

Plan covers:
- approach
- affected areas
- key technical decisions
- risks / mitigations
- verification strategy
- explicit non-scope

Open material decisions: <NONE | list>

Implementation has NOT started.

1. Approve plan and begin implementation [PLAN APPROVAL + CODE WRITE]
2. Request changes to the plan [PLAN ONLY]
3. Review assumptions / risks [READ ONLY]
4. Stop [NO ACTION]
```

The exact PRIMARY artifact link/path must be present in the approval question itself; do not rely on a link in earlier commentary. The artifact named in the gate must be the same artifact requested/opened for presentation.

When the host exposes structured choice UI, render the actions as a single-select control rather than a numbered menu while preserving the consequence labels and the same work-item/artifact context in the question. Do not preselect or infer `Approve plan and begin implementation` merely because the plan exists, was opened, or the human invoked `/start-work`.

Only option 1 (or equivalent explicit free-text authorization) authorizes substantive implementation at this gate. Options 2-4 do not. Preview, navigation, cancellation, or a question asking where the plan is never counts as approval.

### Material plan changes after approval

Routine implementation details may evolve inside the approved approach. Reopen the implementation-plan gate when new evidence requires a material change to any of:
- architecture or major component boundaries,
- approved scope/non-scope,
- schema/data handling or migration behavior,
- authentication/security/authorization model,
- externally visible behavior or contract,
- major dependencies/integration strategy,
- verification strategy when the change materially weakens or alters the approved proof.

Before continuing, show:

```text
APPROVED PLAN CHANGED

Material change: ...
Reason: ...
Revised PRIMARY artifact: <exact revised plan link/path | native plan surface>
Presentation: <actual presentation evidence>
```

Foreground the revised PRIMARY plan review surface when supported, then require renewed plan approval using the revised exact link/path inside the question. Do not silently continue implementation under stale authorization or reuse stale presentation evidence.

## 6. Working branch setup

Once implementation is authorized to begin, establish the repository-appropriate short-lived work branch as routine setup before substantive edits.

Explicit bounded implementation authorization is the boundary, with final plan approval where required. Do not create/switch the implementation branch merely because `/start-work` was invoked or a plan was produced.

Do not ask a separate branch-creation permission when all of the following are true:
- implementation is already authorized under the applicable gate;
- the current branch is the default/integration branch and repository policy expects short-lived work branches;
- the work-item boundary is clear;
- the target branch name is unambiguous under repository convention or the Project Forge fallback below;
- creating/switching branches does not require history rewriting or discarding work.

Branch naming order:
1. repository/team convention when defined,
2. an already-existing branch clearly tied to the work item,
3. Project Forge fallback: `<lowercase-work-item-id>-<concise-slug>` for ID-backed work, or `work/<concise-slug>` for a concise ad hoc change.

Examples of the fallback shape are conceptual only; never invent a consumer-specific work-item ID in Core documentation or behavior.

If scoped uncommitted changes already exist on the default branch and clearly belong to this work item, preserve them while creating/switching to the short-lived branch when Git can do so safely. Verify that the worktree diff is unchanged after the branch switch.

Stop and ask only when branch policy/naming is materially ambiguous, the intended branch already exists with divergent work, unrelated changes are present, or the operation would require stash/reset/rebase/force/history rewriting.

Branch setup is part of the authorized implementation action, after any required plan approval.

## 7. Deployment enabler

When a work item owns release/deployment engineering or environment enablement, classify it ELEVATED when the change materially affects deployment/recovery/security behavior.

Environment readiness may begin early with the normal state-driven interface:

```text
/deployment-readiness <environment>
```

It begins with existing local/repository configuration, shows simple known machine facts for confirmation, and continues only as far as current engineering/evidence safely allows. It does not authorize application deployment.

After implementation review/local acceptance (or explicit eligible LIGHT/STANDARD PR preparation authorization under HUMAN_GATES.md), use `/deliver`. After `/deliver` reports the merge, default-branch CI, and applicable repository-policy evidence satisfied, return to the same state-driven readiness command for the selected environment:

```text
/deployment-readiness <environment>
```

The workflow re-discovers state and continues from the furthest safe point; do not require the human to switch from a discovery mode to an enable mode.

Production remains a role with stronger policy and deployment authorization; it does not use a separate readiness workflow.

## 8. Guided ending

Return:
- CURRENT STATE,
- risk level and why,
- requirement readiness,
- current review subject when a human gate is pending,
- branch state / expected short-lived branch only after implementation is authorized or about to begin,
- RECOMMENDED NEXT STEP,
- a small set of relevant action choices.

Render mutually exclusive next actions through the host's **single-select structured choice UI** when available, following `INTERACTIVE_SESSION_GUIDE.md`. In VS Code, use the native question surface such as `vscode_askQuestions`. Make the recommended action visible when evidence supports one, include `Other / specify` or free-text only when the action set may be incomplete, and use a numbered text menu only as the no-structured-UI fallback.

If the workflow has reached a required plan gate, stop there until the human selects an explicit plan action. Do not include an alternate implementation action that bypasses the plan gate.

Do not skip an unresolved requirement/plan gate merely because implementation is technically possible. Once implementation is explicitly approved, do not insert a separate ceremonial branch-creation gate when the branch setup is safe and deterministic.
