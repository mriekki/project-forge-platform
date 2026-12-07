---
name: next-step
description: Read-only orientation over setup, work-item, Git, review, PR, PR CI, merge, post-merge default-branch CI, deployment readiness, deployment handoff state, and optional documentation/learning surfaces.
argument-hint: "[optional work-item ID or external key]"
user-invocable: true
disable-model-invocation: true
---

# Next Step

Purpose: answer `Where am I, and what is the sensible next action?`

Invocation is read-only. `/progress` gives the broader milestone/status view; `/next-step` recommends one useful action from current evidence. For a deterministic human next action, name the exact available Developer Console command as described in the shared local development guidance; keep approval, ambiguity, runtime readiness and broader setup boundaries unchanged.

## 1. Resolve minimum context

Before assuming implementation has started, inspect enough workspace evidence to determine whether this checkout has completed local setup and human workspace acceptance. Useful setup evidence may include `DEV_ENVIRONMENT.json`, generated setup/doctor outputs, workstation-local developer-mode evidence, and the current session's acceptance state.

Read `.github/project-forge-workspace.json` when present and use the optional work-item key or infer from current branch/session context.

Inspect only what is needed. Never invent setup/Jira/Issue/PR/CI/review/merge/readiness/deployment state.

Local Git examples:

```text
git branch --show-current
git status --short --branch
git diff --stat
git diff --cached --stat
git log -1 --oneline
```

When GitHub CLI is available/authenticated:

```text
gh pr status
gh pr view
gh pr checks
```

When post-merge CI matters, inspect the configured default branch/workflow rather than assuming it is named `main`.

## 2. Setup comes before implementation

When the repository is generated but this workstation is not ready, recommend:

```text
/setup
```

Do not make the developer manually sequence tool installation, dependency restore, local mode convergence, doctor, or remote-target setup when `/setup` can route those concerns.

Typical pre-work states:

```text
LOCAL_SETUP_PENDING
LOCAL_SETUP_BLOCKED
WORKSPACE_ACCEPTANCE_PENDING
READY_FOR_FIRST_WORK_ITEM
```

Rules:

- local readiness is the first success target;
- intentionally unconfigured/deferred Staging or Production does not block local coding;
- a deferred application scaffold may still have a ready workspace;
- machine checks do not accept the editor/workspace experience on the human's behalf.

When deterministic setup passes but human workspace acceptance is still needed, recommend the smallest meaningful acceptance check using `docs/process/SETUP_ACCEPTANCE_CHECKLIST.md` and current editor/agent evidence. Do not rerun setup without evidence it is needed.

When the workspace is accepted, resolve the next eligible approved work item
using the **Approved sequence and live eligibility** contract in the installed
`ENGINEERING_BACKLOG.md` (greenfield `docs/process/`, adopted
`docs/project-forge/`). Use the Implementation Roadmap when present as initial
planning context, not a live status store. Check current tracker, dependencies,
active work and Builder objective; do not select by EN/FB or Issue numbering.
If no active delivery action takes precedence, recommend one eligible
`/start-work <ID>` (canonical tracker key when applicable), or explain why none
is ready. Skip completed, blocked, uncertain and unpromoted future work; explain
any material proposed resequencing without changing approved scope or priority.

If the developer wants the broader status instead of one action, offer `/progress` as a read-only choice.

## 3. Engineering/delivery states

Examples:

```text
IMPLEMENTING
LOCAL_REVIEW_PENDING
REVIEW_CHANGES_REQUIRED
REVIEW_READY
HUMAN_LOCAL_ACCEPTANCE_PENDING
DELIVERY_READY
PUSHED_NO_PR
PR_CI_PENDING
PR_CI_FAILED
PR_CI_GREEN
MERGE_READY
MERGED_DEFAULT_BRANCH_CI_PENDING
MERGED_DEFAULT_BRANCH_CI_FAILED
DELIVERY_COMPLETE
ENVIRONMENT_READINESS_PENDING
ENVIRONMENT_READY_TO_DEPLOY
DEPLOYMENT_VALIDATION_PENDING
```

Use only states supported by observed evidence.

Do not add a separate final-PR-acceptance state when the PR still exactly matches the already accepted local implementation. In that normal case, `/deliver` combines final acceptance and merge into the single `MERGE_READY` decision. If PR evidence changed materially, describe the required final PR review explicitly before returning to `MERGE_READY`.

Do not add learning- or documentation-only states. Optional coaching, labs, and project documentation do not change engineering delivery state unless the approved work item explicitly makes documentation acceptance evidence.

### When active work cannot proceed

Name the actual blocker and next responsible action. If the Builder can make
progress independently, apply the same live eligibility contract and recommend
one eligible independent work item. When delivery or acceptance is pending,
prefer the existing relevant delivery action rather than starting duplicate
work. A recommendation does not authorize tracker writes or implementation.

### Material upstream dependency

When the current work item has a recorded or newly evidenced platform dependency, use the `/upstream-fix` role-aware routing and dependency-state guidance. If blocked, identify independent consumer work and who must act; do not recommend repeated discovery or speculative patches. If a compatible exact released version contains the needed fix, recommend the existing `/project-forge-update <exact-version>` preview; after accepted update, recommend original reproduction/baseline/integration verification. Only verified success supports resuming the original `/start-work` item. Ordinary consumer-only flow remains unchanged. This command remains read-only.

## 4. Output

```text
CURRENT STATE
<evidence-backed summary>

RECOMMENDED NEXT STEP
<one action and why>

CHOICES
<only relevant bounded actions, rendered through structured choice UI when available>
```

When there is more than one relevant action, use the host's native **single-select structured choice UI** following `INTERACTIVE_SESSION_GUIDE.md`. In VS Code, use the question surface such as `vscode_askQuestions` when available. Keep consequence labels visible, mark the recommended choice where evidence supports one, and include `Other / specify` or free-text only when the action space may be incomplete. Use multi-select only for an explicitly multi-action workflow; ordinary `/next-step` choices are mutually exclusive.

A textual numbered `OPTIONS` list is only the fallback when no structured choice UI is available. Only show relevant choices. `/next-step` orients; it does not become another workflow database.

For an unprepared generated workspace, a good result is simply:

```text
CURRENT STATE
Local setup has not been completed on this computer.

RECOMMENDED NEXT STEP
/setup
```

If useful, offer `/progress` `[READ ONLY]` and `Stop` `[NO ACTION]` through the structured selector; do not print a numbered menu in normal VS Code use.

## 5. Optional documentation and learning choices

When implementation is stable enough to understand or document, `/next-step` may offer these choices without making them gates:

```text
/docs [open|check|build]
/code-walkthrough <scope>
/learning-review <scope>
/coach <topic>
/db-lab [changes <work-item>]
/system-lab [changes <work-item>]
```

If the human is being asked to select one of these bounded next actions, use the same single-select structured-choice rule. The command list above is descriptive, not a required numbered menu.

Prefer `/docs` for the coherent project briefing/document map, `/code-walkthrough` for implementation flow, `/db-lab` for concrete schema/query/index/ORM evidence, and `/system-lab` for architecture/runtime/failure/scale evidence.

Safe generated projections may be prepared automatically. Do not silently rewrite project-owned prose, accept an ADR, or make learning mandatory before `/deliver` unless the approved work item explicitly requires it.

## 6. Delivery handoff

Before recommending delivery or MERGE_READY, inspect the current accepted criteria, review, observed evidence and recorded dispositions for material residual acceptance gaps. Route newly unresolved material gaps to the existing material residual acceptance decision in `/deliver`: resolve now, eligible explicit deferral, or reconcile scope. If a mandatory gate is unsatisfied, recommend resolving that gate instead of merging. Do not ask again about an unchanged applicable disposition. This is read-only guidance, not authorization to create follow-ups, change scope, accept or merge.

When all are ready:

```text
implementation complete
applicable verification satisfactory (reuse valid CI/native evidence)
appropriate review satisfactory
human meaningful-diff approval complete OR explicitly authorized eligible LIGHT/STANDARD PR preparation
```

recommend `/deliver` rather than separate branch/commit/push/create-PR confirmations.

`/deliver` owns the compound delivery action:

```text
short-lived branch setup/recovery when needed
→ selective stage
→ verify staged diff
→ commit
→ push
→ create/update PR
→ PR CI
→ one Merge and finalize delivery decision
→ merge
→ post-merge default-branch CI
→ safe delivered-branch finalization
```

Follow HUMAN_GATES.md: after appropriate review and required pre-PR acceptance or explicitly authorized eligible LIGHT/STANDARD PR preparation, continue scoped delivery in the capable current session when already authorized. A clear human request to deliver may authorize bounded routine delivery mechanics; a bare or agent-invoked skill is not independent authority. Preserve the explicit exact PR merge/finalize decision. This skill remains read-only: recommend continuing the delivery workflow, not performing writes from `/next-step`. Delivery stops for changed evidence, ambiguity/risk, CI failure requiring code changes, or the merge/finalize decision.

If PR CI failed, recommend inspect/diagnose/targeted fix. Do not silently change code. If PR CI is green and evidence still matches the accepted implementation or the exact reviewed, authorized eligible LIGHT/STANDARD scope, return to `/deliver` for the single merge/finalize gate. Never merge from `/next-step` merely because CI is green.

After merge, return to `/deliver` while required default-branch CI/finalization is incomplete; otherwise report engineering delivery complete for the delivered scope, separately identify any remaining material work-item obligations and their disposition, and offer only optional relevant documentation/learning follow-ups. Do not infer work-item completion from merge. Where completion is material or uncertain, use the existing ENGINEERING_BACKLOG.md Completion reconciliation dispositions to identify the next action; never write Issue state from this read-only skill.

## 7. Deployment handoff

For release/deployment engineering after engineering delivery is complete, recommend the selected environment's state-driven readiness workflow:

```text
/deployment-readiness <environment>
```

Use the same command whether the environment still needs initial discovery, prerequisite setup, repair, or final pre-deploy verification. Readiness re-discovers current state and resumes automatically; do not tell the human to choose discovery/enable/resume modes.

When evidence shows a configured named environment is ready to deploy, recommend:

```text
/deploy <environment>
```

`ENVIRONMENT_READY_TO_DEPLOY` means pre-deploy prerequisites are satisfied. It does not require live application health, smoke, route resolution, or release-specific rollback evidence that can only be established by deploying the selected artifact.

After `/deploy`, use repository/tool evidence to distinguish a successfully validated deployment from `DEPLOYMENT_VALIDATION_PENDING` or a deployment failure.

For a read-only overview across configured environments recommend:

```text
/deployment-readiness status
```

Do not infer readiness of one environment from another. Production is never an implicit/default environment, and `/next-step` never authorizes a remote or production deployment merely by recommending `/deploy`.

## 8. Keep it focused

Do not auto-run Reviewer, auto-run learning activities, auto-merge, auto-deploy, pin/select a model, or maintain duplicate workflow state outside Git/GitHub and the configured work-item/readiness authority.

Generating a disposable read-only documentation or learning workbench is not the same as performing a learning activity, approving documentation prose, or proving understanding.
