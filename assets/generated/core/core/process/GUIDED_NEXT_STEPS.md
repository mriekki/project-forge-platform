# Guided Next Steps

Substantial Project Forge interactions should not end with a vague `Next:` sentence.

Use evidence-backed guidance:

```text
CURRENT STATE
<what is actually known>

RECOMMENDED NEXT STEP
<one action and why>

CHOICES
<only the relevant bounded actions, rendered through host structured choice UI when available>

RECOMMENDED PATH
<only when multiple future steps are useful>
```

For the current choice, follow `INTERACTIVE_SESSION_GUIDE.md`:

- use the host's structured choice UI when available; in VS Code use the native question surface such as `vscode_askQuestions`;
- action menus are normally **single-select** because the developer is choosing one next action;
- use multi-select only when the workflow explicitly permits several simultaneous selections;
- make the recommended choice visible when evidence supports one;
- include `Other / specify` or free-text when the action space may be incomplete;
- keep genuinely open-ended questions open-ended.

A textual numbered menu is only the documented fallback when no structured choice UI is available. Fallback shape:

```text
OPTIONS — TEXT FALLBACK ONLY
1. ... [READ ONLY]
2. ... [MODIFIES DOCS]
3. ... [MODIFIES FILES]
4. ... [GIT + GITHUB WRITE]
5. Stop [NO ACTION]
```

Show only relevant choices.

Standard action labels include:

```text
[READ ONLY]
[MODIFIES DOCS]
[MODIFIES FILES]
[REQUIREMENTS GATE]
[HUMAN ACCEPTANCE]
[GIT WRITE]
[GITHUB WRITE]
[GIT + GITHUB WRITE]
[REMOTE READ ONLY]
[REMOTE WRITE]
[PRODUCTION WRITE]
[NO ACTION]
```

A selected choice authorizes only the bounded action described, except where a skill explicitly defines a continuous session or compound mechanical action.

A manually invoked compound action skill may itself be the bounded authorization for its routine mechanics. `/deliver`, for example, may proceed through safe short-lived-branch setup/recovery, staging, commit, push, PR creation/update, and CI inspection without inserting separate options for each mechanical step. It still stops at its explicit merge/finalize gate and whenever evidence becomes ambiguous or unsafe.

Conversation may continue automatically; consequential decisions remain explicitly gated.

## Start Work coaching choice

For STANDARD/ELEVATED work, optionally offer coaching once requirements are ready. Use a single-select structured choice (such as `vscode_askQuestions` in VS Code) or a numbered list only if it is unavailable:

- `Continue without coaching` — `RECOMMENDED` default
- `/coach` for a short pre-build concept review
- `/grill-me` for challenge rather than teaching
- `Stop`

## Deliver optional learning handoff

After merge, satisfactory post-merge/default-branch evidence, and update to the delivered default-branch checkout, `/deliver` may prepare current disposable learning artifacts automatically when all prerequisites are already safe and unambiguous.

- System Lab: when system-design relevance is present and `tools/project-forge-system-lab/system-workbench.py` exists, run the exporter against the current repository if useful. Use a stable per-repository temp/cache directory so an older `workbench.json` can be compared before replacement. Pass accepted paths via `--changed-file` when practical. Do not write generated output into tracked paths by default.
- Database Lab: when database relevance is present, `tools/project-forge-db-lab/sqlite-workbench.py` exists and the safe local development/test SQLite path is already known from Project evidence, it may generate the current workbench. Do not guess a path, create a database, apply migrations, mutate data, inspect Production or change code to prepare it.
- Both are read-only and best-effort. Report failure/unavailability briefly without changing `DELIVERY COMPLETE`. Generation does not prove learning. Do not open a browser/UI automatically unless normal repository/local conventions make that expected and non-disruptive.

Keep learning visible while the change is fresh. Prefer this order:

```text
OPTIONAL LEARNING — recommended while this change is fresh

★ /db-lab changes <work-item>
  This work changed database structure or behavior.
  Explore affected relationships, queries, indexes, constraints, and ORM behavior.

★ /system-lab changes <work-item>
  This work changed system structure or runtime behavior.
  Explore affected components, flows, dependencies, tradeoffs, and failure modes.

○ /code-walkthrough <work-item>
  Walk through the implementation and changed-file flow.

○ /learning-review <work-item>
  Test your understanding.

Learning is optional and does not affect delivery state.
```

Only use `★` for a lab supported by the accepted change evidence. Otherwise, keep plain `/db-lab` or `/system-lab` visible as available options when useful.

Do not tell the human to "rebuild", "refresh", or maintain a generated diagram. Invoking a lab means inspect current evidence and generate/show the current view. Do not turn reminders into approval prompts; the human may choose a lab, continue to deployment, start another work item or do nothing.
