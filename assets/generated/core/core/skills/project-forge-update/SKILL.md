---
name: project-forge-update
description: Guided whole-profile update for package-managed Project Forge consumers using the exact published @mriekki/project-forge artifact while preserving Core, Deployment, umbrella, and generated-consumer provenance integrity.
argument-hint: "[optional exact package version]"
user-invocable: true
disable-model-invocation: true
---

# Project Forge Update

`/project-forge-update` is the normal update workflow for consumers that contain `PROJECT_FORGE_BASELINE.json` and were installed/generated from the public Project Forge package.

The governing rule is:

```text
package-managed consumer
→ update the whole Project Forge profile through the published package
→ keep PROJECT_FORGE_BASELINE.json + component baselines coherent
→ when the consumer is Bootstrap-generated, keep approved generation metadata and generated package-verification surfaces coherent too
```

Do not replace this with direct Core-only or Deployment-Kit-only synchronization when `PROJECT_FORGE_BASELINE.json` is present.

Invocation starts read-only. One explicit update choice may authorize safe branch setup plus the exact package apply, generated-consumer companion metadata updates when applicable, and verification. `/deliver`, merge, release publication, and production deployment remain separate.

## 1. Establish package-managed provenance

From the consumer root read:

- `PROJECT_FORGE_BASELINE.json`;
- `CORE_BASELINE.json` when present;
- `DEPLOYMENT_BASELINE.json` when present;
- `PROJECT_BOOTSTRAP.json` when present;
- current Git status, branch, remotes, and default branch when observable.

Require `PROJECT_FORGE_BASELINE.json` to identify:

- package name;
- installed package version;
- profile;
- recorded Core component commit/version/distribution;
- recorded Deployment component commit/distribution when that component is present.

If `PROJECT_FORGE_BASELINE.json` is absent, report `NOT A PACKAGE-MANAGED PROJECT FORGE CONSUMER` and stop. A Core-only consumer may use `/core-sync`; another component-only consumer must use that component's canonical component update path.

Do not synthesize or repair missing umbrella provenance by hand.

### Bootstrap-generated consumers

If `PROJECT_BOOTSTRAP.json` exists, treat it as approved generated-consumer provenance, not unrelated product data.

Before planning an update, require `generation["project-forge"].package`, `generation["project-forge"].version`, and `generation["project-forge"].profile` to agree exactly with the installed `PROJECT_FORGE_BASELINE.json`. Require `generation["project-forge"].integrity` to be a non-empty exact registry integrity value for that installed package/version. Verify that integrity read-only from the registry when registry access is available.

If those values disagree before the update, report `GENERATED PROJECT FORGE METADATA DRIFT` and stop. Do not use `/project-forge-update` to silently reconcile an already-incoherent generated consumer.

Also inspect generated package-verification surfaces such as `.github/workflows/ci.yml` when present. If they duplicate the approved package version/integrity literally, record that current shape as companion generated metadata that must remain coherent with `PROJECT_BOOTSTRAP.json` during the update. Do not rewrite locally customized or unrecognized generated surfaces by guesswork.

## 2. Verify the installed package baseline first

Before planning an update, verify that the current managed state still matches the exact installed package version recorded in `PROJECT_FORGE_BASELINE.json`.

For the standard package this is equivalent to:

```text
npx --yes @mriekki/project-forge@<installed-version> check
```

Use the package identity recorded by the baseline rather than silently substituting another package.

If the exact installed package cannot be obtained, or `check` reports stale/drifted Core, Deployment, or umbrella metadata, stop. Do not use an update as a way to overwrite unexplained managed drift.

Also inspect Git state. Preserve unrelated consumer work; never auto-stash, reset, clean, rebase, force-update, or discard it.

## 3. Resolve one exact target package

Resolve the supported stable package from the public Project Forge bootstrap
descriptor, not the registry's publication channel:

```text
https://raw.githubusercontent.com/mriekki/project-forge-platform/main/chatgpt/current.json
```

Pin the public Platform default-branch commit used to retrieve the descriptor
and its matching release receipt. Require the supported descriptor schema,
channel `stable`, the exact `generation.package` matching the installed package,
and an exact `generation.packageVersion`. Resolve and verify the immutable
contract documents referenced by that descriptor as required by the Project
Forge bootstrap contract. If these authorities cannot be verified, report
`STABLE PACKAGE EVIDENCE UNAVAILABLE` and stop before target preview or apply.

If the human supplied an exact version, it must equal this verified stable
version for the normal Builder update. An explicitly requested different
version is not implicitly supported merely because it exists in npm; report
`REQUESTED PACKAGE IS NOT CURRENT STABLE` and stop. Candidate qualification
or separately authorized historical-version recovery belongs to a separate
reviewed maintainer/recovery workflow, not this ordinary update. Do not
silently replace a supplied version with another.

Publication and stable support are distinct: npm's `latest` may advance before
the stable descriptor. Do not select the target from npm latest, even if that
version is newer than the installed package.

At the pinned public Platform commit, obtain
`release/receipts/<target-version>.json` and validate it with the existing
public Platform receipt validator (`scripts/release-receipt.mjs --version <target-version> --json`)
from a trusted checkout of that exact commit. No private Platform implementation
repository or additional credentials are needed. A missing, unsupported or
conflicting receipt blocks the ordinary update. The validated receipt records
historical publication evidence; its signed-provenance flag is not itself an
independent cryptographic signature verification.

Query the exact registry version without executing the target package:

```text
npm view @mriekki/project-forge@<target-version> version --json
npm view @mriekki/project-forge@<target-version> dist.integrity --json
npm view @mriekki/project-forge@<target-version> dist.shasum --json
```

Require the exact version, nonempty integrity and registry shasum matching the
validated receipt. Capture the full exact `dist.integrity` for the reviewed
generated-consumer companion metadata. If registry or receipt evidence
conflicts or is unavailable, stop. Do not represent structural receipt
validation or registry hash agreement as independent signed-provenance
verification. Preserve the same pinned package identity, version, integrity
and receipt throughout preview, apply and final check; recheck the stable
selection and exact registry identity before apply and stop on material change.

Do not use a moving `@latest` reference for the modifying apply after preview.
Use the same exact package version for preview, apply, and final check.

If the resolved version equals the installed version and the exact-version check passes, report `PROJECT FORGE ALREADY CURRENT` without creating a branch or commit. Verify the actual trusted primary checkout, coherent companion metadata, default branch/tracking and visible cleanliness before offering local follow-up; preserve other active sessions. If the installed shared helper exists, run `python -B tools/project-forge-setup/readiness.py status` and use **Present optional usage choice** below before the final summary. Do not require a separate setup invocation to present an eligible choice in an ordinary already-current update. An explicitly read-only request reports status only. Do not reapply the package, reinstall the Console, infer local readiness from its version, or substitute setup apply without its own authority. If local preparation is unavailable or unsafe, report the exact outstanding action and safe resume point.

If the resolved target is semantically older than the installed package, report `PROJECT FORGE DOWNGRADE REQUESTED` and stop. Normal `/project-forge-update` does not authorize a downgrade or rollback; that requires a separate explicit recovery/rollback decision with repository-specific evidence.

## 4. Preview the whole-profile update

Run the target package's update command without `--apply` and inspect the complete plan. For the standard package:

```text
npx --yes @mriekki/project-forge@<target-version> update
```

Do not approve the package's interactive apply prompt during preview. When needed, invoke preview in the environment's non-interactive/read-only form so the printed plan is observed without applying it.

The preview must cover every component in the installed profile together. A managed conflict/drift in any component blocks the whole update.

Stop on unsafe states such as:

- `LOCAL_DRIFT`;
- `CONFLICT`;
- `LOCAL_MISSING`;
- `UNTRACKED_CONFLICT`;
- path collisions/conflicts;
- Core `RETIRED_DRIFT` when the retired file no longer matches its recorded managed hash.

A package-managed retired path that is unchanged from its recorded baseline may be classified as `REMOVE` and deleted safely; an already-missing retired path may be classified as `RETIRED_MISSING`. These states do not require a separate ownership decision because the baseline proves there is no consumer edit to preserve.

A modified retired Core path is different: never auto-add `--accept-retired core:<path>` merely to make the update pass. Explain that the file differs from its recorded Core-managed hash and require a separate explicit ownership-transfer decision before re-previewing it. When that exact transfer is accepted, the package updater preserves the file as consumer-owned content and drops it from the new Core baseline.

For a Bootstrap-generated consumer, also preview the companion generated-consumer changes:

- `PROJECT_BOOTSTRAP.json` keeps the same package/profile but changes `generation["project-forge"].version` and `generation["project-forge"].integrity` to the exact reviewed target;
- generated package-verification surfaces should consume `PROJECT_BOOTSTRAP.json` dynamically when the accepted Bootstrap contract supports that form;
- a recognized older Bootstrap-generated verification block may be migrated only when its embedded old package/version/integrity exactly match the currently approved manifest metadata;
- an unrecognized or locally modified generated verification surface is a stop condition, not permission to reconstruct Bootstrap output by hand.

### Application Testing Foundation V1

When the exact target package supports the application-testing companion, use the existing `update` preview's APPLICATION TESTING rows and exact planned paths. The companion is read-only during preview. It detects actual compatible frameworks and generated starter inputs, preserves custom tests/configuration, and uses canonical Bootstrap testing assets and the existing native task/report interfaces. It never runs a consumer test, runtime or browser, and never changes data, provider settings or protected references.

Include compatible ADD/INTEGRATE paths in the same existing update choice. Preserve CONFLICT/PENDING capabilities; explicitly show the unresolved decision or required application assertions. Do not infer missing frameworks from manifest alone. No placeholder passing tests or automatic normal CI for empty suites. The approved apply prepares native public-registry lock changes in a bounded temporary directory, without consumer lifecycle scripts, then verifies the planned paths before the existing package apply. A failed preparation refuses before managed writes. An interrupted integration after managed apply leaves the existing update branch for exact diff reconciliation; no regeneration, reset or blind repeat. Never modify a custom framework to make an automatic adoption succeed.

For actual compatible testing additions, review the resulting consumer-owned test paths, dependency locks, native VS Code tasks, CI and unchanged existing tests along with the normal package diff. Use the Project's established isolated native test commands and normal CI when applicable; report tests actually run and meaningful pending application assertions separately. Coverage and accessibility remain on demand, browser installation explicit. Do not treat added files, task labels or package check as actual editor/test acceptance. Existing post-delivery readiness still refreshes the Console; no separate migration or workstation approval is needed for the reviewed repository changes. Package-only and separately adopted repositories retain their authoritative framework and update paths; do not regenerate them.

### Optional Auth Kit passkey capability and upgrade checks

For an Auth-enabled consumer, compare both installed and target **exact**
package authentication profiles before applying changes:

- A packaged `docs/PASSKEY_SUPPORT.json` marker in `candidate` state, or
  source files without that marker, does **not** mean passkeys can be enabled.
  Qualified support additionally requires the verified exact managed-source
  set, original per-Project Google recovery, RP ID/UV policy and approved
  release receipt. A normal Google-only Project remains Google-only.
- Preserve any existing `generation.householdAuth.passkeys` intent and
  consumer-owned Auth configuration **without changing the account authority,
  `applicationOrigin`, RP ID, Google issuer/subject links or credentials**.
  The update changes the pinned package and managed baselines only; it is not
  a passkey enrollment, Provider setup, auth DB migration, feature enablement,
  or Production deployment.
- Compare `AUTHENTICATION_BASELINE.json` and the umbrella baseline as
  applicable. All additional/retired managed WebAuthn files must follow the
  same exact-managed-set/drift and retirement rules as the other components;
  never silently replace Project-owned React UI or persistence.
- Where a new package introduces a versioned Auth DB schema, plan an
  **independently approved** backup, disposable restore, old Google login and
  rollback compatibility test before changing runtime config. Do not
  downgrade the database or delete credential material to simplify an update.
- After applying, verify `project-forge check`, profile/manifest integrity,
  Google recovery, and that `Passkeys:Enabled` is still off unless a
  separately approved Project deployment intentionally selected activation.
  An iPhone Safari/installed-PWA run is separate from CI and must be marked
  `NOT VERIFIED` until actually observed.

This is a conditional part of `/project-forge-update`, not a separate
passkey update command or authorization to publish a Kit/package.

### Preview applicable workstation follow-up

After the exact target package/companion preview, inspect the actual target
profile's mapped capability evidence already obtained during that preview.
For the initial Console action, identify the exact target extension manifest
version and same extension ID; for usage reporting, identify whether the
target profile contains the reporter. Do not download or execute another
package just to speculate about readiness. If the current installed helper
exists, use its read-only preview, supplying only verified facts:

```text
python -B tools/project-forge-setup/readiness.py preview --target-version <target-version> --target-console-version <verified-extension-version> --target-usage present
```

Omit unknown optional arguments; use `--target-usage absent` only when
absence is established. This is local desired-state preview, not package
verification or a new gate. If the helper is not yet installed, summarize
the known actions from the existing installer status and exact target
evidence; unknown target behavior remains unverified. Classify the actions
as AUTOMATIC (applicable same-ID managed Console refresh), OPTIONAL
(personal usage setup/reuse/Later/Skip) or MANUAL (actual host reload,
provider consent, trust, schema/backup/recovery, activation or deployment
only when the reviewed change impact calls for it). Preview never installs
an extension or changes telemetry, credentials, data or runtimes.
Record the known routine automatic follow-up in the existing exact update
choice; no implied approval for unknown or protected actions.

## 5. Present one bounded update choice

When the exact target package plan and any generated-consumer companion plan are safe, show the reviewed evidence:

```text
PROJECT FORGE UPDATE READY

Installed: <package>@<installed-version>
Target: <package>@<target-version>
Target integrity: <exact dist.integrity>
Stable authority: <pinned public Platform commit and validated receipt>
Profile: <profile>
Core: <old> → <new>
Deployment: <old> → <new> / unchanged
Generated consumer metadata: <not present / coherent update planned>
Managed drift/conflicts: NONE
Post-delivery readiness: <known eligible automatic Console refresh / optional choices / manual actions / unavailable>
```

Then use the host-native **single-select structured choice UI** when available; in VS Code use the native question surface such as `vscode_askQuestions`. Offer:

- `Apply the exact Project Forge package update` `[GIT + FILE WRITE]` — `RECOMMENDED`
- `Keep inspecting only` `[READ ONLY]`
- `Stop` `[NO ACTION]`

Use a numbered text menu only when structured choice UI is unavailable.

Choosing `Apply the exact Project Forge package update` authorizes only:

- creation/switch to one repository-appropriate short-lived update branch when needed;
- exact target package apply;
- removal of unchanged retired package-managed files that the reviewed preview classified as `REMOVE`;
- when `PROJECT_BOOTSTRAP.json` is present, update of its exact `generation["project-forge"].version` and `generation["project-forge"].integrity` to the reviewed target while preserving package/profile;
- migration of a recognized Bootstrap-generated package-verification block from duplicated current literals to the accepted manifest-driven form, only when the existing block still exactly matches the current approved metadata;
- the exact compatible application-testing ADD/INTEGRATE paths disclosed by the target preview, including native lock preparation, with conflicts and pending application assertions preserved;
- package/baseline/generated-consumer verification;
- inspection of the resulting meaningful diff;
- the exact previewed routine local Console follow-up, **only after normal accepted adoption/delivery** and exact accepted package verification in the actual trusted primary checkout, when that action was included in the reviewed choice. Optional reporting remains a separate explicit Developer choice.

It does not authorize `/deliver`, merge, npm/Core/Deployment/Bootstrap release publication, arbitrary regeneration, or deployment.

## 6. Apply only the exact previewed package

Prefer the existing primary Project workspace and an ordinary short-lived branch, not a new temporary worktree. Before creating or switching a branch, verify the actual working directory, repository/root, current branch, base/HEAD, dirty state, worktree inventory and known active sessions. If the primary workspace is dirty, occupied or otherwise unsafe, preserve it; reuse a suitable authorized existing workspace or isolate only when needed. If selection changes the checkout or its evidence, revalidate the installed baseline, exact target and preview there before apply. Do not silently switch, stash or discard another session's work.

If the consumer is on its default branch, create/switch to a short-lived branch such as:

```text
chore/update-project-forge-<target-version>
```

Branch setup is routine inside the selected bounded update action when safe and unambiguous. An already-current update creates no branch or worktree. After accepted delivery, follow `/deliver`'s existing exact delivered-branch and temporary-worktree reconciliation rules; no separate blanket cleanup or automatic session deletion.

Apply using the same exact package version that was previewed, for example:

```text
npx --yes @mriekki/project-forge@<target-version> update --apply
```

If explicit Core retired-path ownership transfer was separately approved, pass only the exact reviewed modified paths using the package's `--accept-retired core:<path>` contract. Never widen that set implicitly. Unchanged retired managed paths do not need this flag; the package updater removes them according to the reviewed `REMOVE` plan.

For a Bootstrap-generated consumer, complete the reviewed companion metadata changes in the same bounded update before declaring success. Preserve every unrelated `PROJECT_BOOTSTRAP.json` field. Never change package identity or profile as an incidental version update.

Do not run direct `tools/package/sync.py`, Deployment Kit sync, or a remote `[sync-core]` request as part of a package-managed update.

## 7. Verify all baselines, generated metadata, and the diff

After apply, run the exact target package check:

```text
npx --yes @mriekki/project-forge@<target-version> check
```

Then inspect:

```text
git status --short --branch
git diff --stat
git diff -- PROJECT_FORGE_BASELINE.json CORE_BASELINE.json DEPLOYMENT_BASELINE.json PROJECT_BOOTSTRAP.json .github/workflows/ci.yml
```

Confirm:

- `PROJECT_FORGE_BASELINE.json` records the exact target package/version/profile;
- component baseline commits/distributions match the umbrella baseline;
- package check passes for the whole profile;
- unchanged retired managed files shown as `REMOVE` in the preview are actually absent after apply, while any explicitly transferred modified retired Core file remains present and is no longer Core-managed;
- when `PROJECT_BOOTSTRAP.json` exists, its package/version/profile agree with `PROJECT_FORGE_BASELINE.json` and its integrity equals the exact reviewed target registry integrity;
- when the repository contains `tools/project-forge-package/check-managed-baselines.py`, that generated baseline checker passes after all companion metadata changes;
- generated package-verification surfaces no longer contradict the approved manifest metadata;
- consumer-owned content was not overwritten;
- only intended package-managed changes, reviewed generated-consumer companion changes, reviewed compatible application-testing paths, reviewed removals, and reviewed ownership transfers occurred.

If generated CI still embeds a different package version/integrity after the update, report `GENERATED PROJECT FORGE VERIFICATION DRIFT` and stop before delivery.

Inspect available release/change-impact evidence for the exact installed and target versions/profile. Use the affected Project's normal focused build/test/smoke checks where useful; reuse applicable CI and prior evidence. No exhaustive feature checklist or standalone disposable Project is required merely for ordinary consumer usage. Distinguish verified baseline adoption and checks actually run from unexercised behavior; do not defer or waive required security, compatibility, recovery, provider or other material acceptance. If an actual regression appears, preserve the affected versions/profile, reproduction, observed evidence and prior delivery reference; use the existing Issue and `/upstream-fix` routing without assuming private platform access. Obtain applicable authorization for Issue writes and keep sensitive evidence private.


### Reconcile upstream behavioral evidence before consumer review

Use the validated target receipt and installed/target baselines to identify the exact changed component revisions and affected behaviors. Before requesting duplicate platform tests or reporting a shared defect, reconcile existing applicable upstream executable evidence against those revisions, managed bytes, profile and relevant behavior. Distinguish actual executed checks from source inspection, skipped/unobserved checks and assumptions. A package receipt or baseline match alone is not behavioral proof.

Use accessible existing release/change-impact records and accepted test evidence; do not assume private repository access. When required upstream evidence cannot be inspected, request a privacy-safe evidence summary from the platform maintainer through the existing authorized intake/handoff. Bind the summary to the exact public package/component revision, tested behavior, observed outcome and limitations; retain detailed private evidence at its owning authority. Treat an unverified summary as reported evidence, not an independently observed test result. Do not expose private Source topology, private issue/run identifiers, credentials or consumer data in public artifacts, or require Builders to acquire private repository access.

Carry the applicable evidence and any remaining gaps into the existing update review surface. Distinguish evidence unavailable, confirmed missing coverage, observed reproducible regression and local execution/environment failure; do not infer an upstream defect or a missing test merely because evidence is unavailable. Reuse verified applicable upstream proof instead of repeating it; focus additional checks on genuinely missing material coverage and consumer-specific integration. If required evidence remains unavailable, keep the affected acceptance unresolved. Preserve required security, compatibility, recovery, provider and consumer acceptance; isolated or synthetic upstream proof does not establish live provider, application recovery or Production readiness. No new approval, tracker or standalone validation cycle is introduced.

Present the meaningful diff for human review. Continue normal delivery in the capable current session when authorized; use `/deliver` and the current repository's acceptance/merge policy. After successful delivery and applicable default-branch CI, return to this update workflow in the same capable session for the readiness continuation below before the final update summary or consumer-dependency resume. If interrupted, report package delivery and outstanding local readiness separately; resume from verified evidence without another package apply.

### Resume a consumer dependency after accepted adoption

When the update was selected to resolve an upstream dependency, preserve the original work-item reference, approved scope and independent work. Verify the exact published target contains the required capability/fix before recommending the preview; do not assume the latest version resolves it. After normal update acceptance/delivery, rerun the original reproduction, managed baseline and affected consumer integration tests. A failed check, conflict or unavailable evidence leaves the dependency unresolved. Record the verified result in the existing work-item authority when authorized; recommend original `/start-work` only after successful verification and applicable post-delivery local follow-up below, without restarting discovery or reapproving unchanged decisions. Do not silently widen the update or bypass normal gates.

### Complete approved workstation readiness after delivery

After normal consumer acceptance/delivery and applicable default-branch CI,
reconcile the actual trusted primary working checkout with the exact delivered
commit and accepted package/profile/integrity. Preserve dirty work and other
active sessions; do not switch a checkout or create another worktree merely
for readiness. Reuse the existing exact-version whole-profile check and
companion metadata verification in that checkout. Recheck actual Git root,
HEAD, default branch/tracking state and visible cleanliness. Do not run
local follow-up from the update review branch, an isolated temporary
worktree, an unaccepted candidate, or a stale/ambiguous checkout.

When the same-ID automatic Console action was included in the accepted
update choice and the installed readiness helper is present, run:

```text
python -B tools/project-forge-setup/readiness.py apply --accepted-version <accepted-version> --accepted-profile <accepted-profile> --accepted-head <exact-delivered-commit> --accepted-integrity <exact-reviewed-registry-integrity>
```

Omit the integrity argument for a non-generated consumer when it is not
applicable. Use actual observed values, not placeholders or version/file
presence alone. This helper consumes the existing accepted-delivery context;
it does not establish human acceptance or independently verify the published
receipt. It checks the selected local checkout and recorded managed helper
bytes and reuses the supported installer. It does not modify the Project,
apply packages, change Git state, or create another update branch. Do not
substitute `apply --setup` to bypass an unavailable post-delivery context.
If Console refresh is still needed but was not included in the original
approval (including a first transition from an older skill), report that
outstanding Console action and recommend normal `/setup` in the accepted
primary checkout, or the documented existing installer when the older
package lacks the helper. This does not defer the independent optional usage
choice below.

Always obtain the current optional readiness state in the verified delivered
primary checkout, independent of Console refresh. Reuse the applicable
accepted apply result when available; otherwise run the installed
`python -B tools/project-forge-setup/readiness.py status`. This includes a
current Console, a refresh not included in the update approval, or an
interrupted automatic follow-up. Preserve any observed failure or outstanding
Console action; a later read-only status is not proof that apply succeeded.
Do not require a successful Console refresh to inspect optional readiness.
If the helper is absent, unavailable, or its checkout/package identity is
unverified, report the outstanding readiness and the existing safe setup
action; do not guess eligibility.

Report package adoption separately from local readiness. Reuse a matching
installed extension; never downgrade a newer shared editor version. Reload
the applicable VS Code host once only if requested by the installer, and
verify discovery/activation using the existing **Project Forge: Work Item
Diagnostics** or the matching active Console host observation. File presence
alone is not activation. An interrupted/failed follow-up leaves an accurately
reported accepted package and outstanding readiness, not an automatic rollback.
If the helper refuses or the host is unobservable, give the precise existing
setup/status or host action; do not repeat installation just to obtain a PASS.

### Present optional usage choice

Use this same rule after accepted delivery and on the ordinary already-current
path. From the verified applicable helper result, when
`actions.usage.offer == true` and the state is `not-configured` or
`not-registered`, present one optional Developer choice before the final
summary. Use the host-native single-select question surface when available
(e.g. `vscode_askQuestions` in VS Code); otherwise use a numbered text menu:

- **Enable/Reuse — Usage Setup**: continue with the existing supported
  `Project Forge: Usage Setup` flow (or the installed reporter README's
  documented opt-in/probe/configure or register flow where that host command
  is unavailable). Keep its explicit consent and compatibility checks.
- **Later**: record the explicit choice through the existing
  `defer-project --repository owner/repo` operation for the verified canonical
  Project identity, when supported.
- **Skip**: record the explicit choice through the existing
  `skip-project --repository owner/repo` operation for that identity.

An explicitly read-only request reports the eligible choice as outstanding
without invoking setup or persisting a decision. Dismissal or no response
does not imply a choice or consent. Do not offer again for registered or
disabled status; preserve declined/disabled/deferred choices. Do not infer
eligibility from unknown or unavailable status; never implicitly enable collection,
register another Project, create a usage database, refresh or share data. The existing usage setup command owns explicit consent and
non-storing probe; retain its privacy and native-exporter boundaries. If an
existing host operation cannot be executed, state the exact remaining action
and keep it outstanding rather than inventing a result. Report the actual
choice/outcome (or outstanding state) in the final readiness summary.
Optional failure is not a package adoption blocker. Protected provider,
trust, migration, recovery, activation and deployment actions
retain their separate existing gates. New availability is not activation.

If an upstream dependency motivated the update, complete its applicable
verification and this relevant readiness before resuming the original work
item; do not mark unobserved behavior PASS. No new approval or release gate
is introduced.

## 8. Boundaries

`/project-forge-update` never:

- updates only Core or only Deployment when `PROJECT_FORGE_BASELINE.json` manages them together;
- selects an ordinary update target from npm latest or an unsupported candidate;
- uses a different package version for apply than the reviewed preview;
- performs a downgrade/rollback as an ordinary update;
- overwrites unexplained managed drift;
- auto-accepts Core retired-path ownership transfer for a modified retired file;
- silently repairs a pre-existing mismatch between `PROJECT_BOOTSTRAP.json` and `PROJECT_FORGE_BASELINE.json`;
- changes a generated consumer's package identity/profile or regenerates the repository as an incidental version update;
- guesses at locally modified/unrecognized Bootstrap-generated verification logic;
- publishes npm/Core/Deployment/Bootstrap releases or tags;
- merges the consumer PR;
- deploys an environment.

If reusable shared content is wrong rather than merely outdated, route the defect through `/upstream-fix` first. Package-managed adoption of the accepted fix happens only after an accepted Project Forge package release contains that upstream commit.
