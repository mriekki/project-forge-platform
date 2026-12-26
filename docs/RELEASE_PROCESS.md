# npm Release Process

`@mriekki/project-forge` is the public npm distribution assembled from exact accepted revisions of private canonical Project Forge component sources.

The native release path uses the Source-owned assembler, a verified public distribution mirror, existing Platform CI, and npm trusted publishing through GitHub OIDC. After ordinary development acceptance, the repository owner authorizes publication once by dispatching the existing workflow with the exact version and Platform commit. Public package metadata records logical component IDs and opaque exact revisions; private source repository locations are not part of public release evidence.

## Native release transition (4.36.0 onward)

The native path is the current path for new releases. Use the reviewed native-source selection and reproducibly verified public mirror. The historical cloud/local preparation procedures below do not authorize or prepare a new native-source release. Preserve existing publication identity and receipt history. Publishing does not update consumers or authorize Production deployment.

## Historical operator workflow

Use the repository-local skill:

```text
/release-project-forge
```

When the Developer explicitly authorizes the full release end-to-end, the preferred cloud flow is:

```text
accepted component revisions + Platform package drift
→ choose package version automatically
→ CLOUD deterministic preparation
→ release branch
→ release PR + PR CI
→ merge exact reviewed release PR head
→ post-merge main CI
→ owner-authored exact publication request
→ GitHub OIDC direct publish
→ registry + neutral npx + provenance verification
→ durable release receipt
→ stable public ChatGPT alignment PR + CI
→ merge exact reviewed alignment head
→ post-merge CI + Public ChatGPT Contract Alignment
→ COMPLETE
```

That one authorization covers the bounded release mechanics only while the reviewed scope and evidence remain unchanged. A material change in release class/version, component revision, package diff, source relationship, or expected alignment scope stops the automation for renewed review.

Granular authorization remains available. A bare `/release-project-forge` invocation authorizes preparation, but publication requires either explicit publication approval or an explicit end-to-end release authorization.

Publishing the package does not update consumers. Existing package-managed Projects adopt it separately through `/project-forge-update`.

## Durable published-source resolution

For a current published package version, Project Forge resolves historical publication evidence from the checked-in privacy-safe receipt at:

```text
release/receipts/<exact-semver>.json
```

Validate it with:

```text
node scripts/release-receipt.mjs --version <exact-semver> --json
```

A valid receipt supplies the exact published Platform source and historical release evidence without requiring its GitHub Actions runs to remain retained. Historical workflow/run IDs may be recorded for traceability, but they are references only. For a legacy package version that predates durable receipts, successful historical `npm-publish.yml` runs remain the fallback method for resolving the exact published Platform source.

If a receipt exists but is invalid or conflicts with registry/source facts, fail closed. Do not silently ignore it and reconstruct a different history from Actions.

## Historical preparation modes

The following cloud/local procedures describe the retired pre-native preparation route. They are retained for historical context only and must not be used to prepare a new native-source release.

Release preparation supports both cloud and local execution. They are alternative ways to supply the same deterministic scripts with exact accepted component sources; neither weakens source or publication verification.

### Cloud preparation

Cloud preparation is preferred when a GitHub-connected agent can read the Platform and canonical component repositories. It does not require or modify Developer working copies.

The cloud agent resolves and verifies before creating the preparation request:

- exact current Platform `main` SHA;
- exact accepted Core `main` revision and acceptance evidence;
- exact accepted Deployment `main` revision and acceptance evidence;
- exact next package version selected from the complete consumer-visible change set.

A changed component revision requires successful live post-merge CI for that exact current `main` revision. An unchanged component revision that exactly matches the current published package may reuse its validated durable receipt as historical acceptance evidence if the older Actions run has expired, provided canonical `main` still equals that exact revision. A receipt never authorizes a different or newer component revision.

The cloud agent's GitHub connection is the live CI authority for changed private components. The durable receipt is historical evidence only for an unchanged revision already proven by the current published package. `.github/workflows/prepare-package-release.yml` then independently materializes the exact private `main` sources using protected repository mappings and the least-privilege read-only source credential, requires each checkout to match the requested SHA and current `origin/main`, and runs `scripts/prepare-package-update.mjs`, exact asset assembly/verification, package tests, `git diff --check`, and release-diff scope validation before pushing `release/project-forge-<version>`.

The source checkout credential does not need private Actions API access. Do not broaden it merely to repeat CI lookups already completed by the cloud agent or to compensate for expired historical Actions runs covered by a valid receipt.

The workflow may be started by `workflow_dispatch` with the exact version/source/revision tuple. A cloud agent without workflow-dispatch capability may instead create an owner-authored issue titled:

```text
[project-forge-release] <version>
```

whose body contains only:

```json
{
  "version": "<version>",
  "sourceCommit": "<exact-platform-main-sha>",
  "coreRevision": "<exact-core-main-sha>",
  "deploymentRevision": "<exact-deployment-main-sha>"
}
```

The issue-triggered workflow ignores requests not authored by the repository owner. Request bodies must never contain private repository names, credentials, or secrets. The cloud agent creates the request only after exact component `main` revisions and their required acceptance evidence are verified.

The preparation workflow deliberately pushes the release branch but does not create the pull request with `GITHUB_TOKEN`. The cloud agent creates the normal PR afterward using its GitHub identity so ordinary `pull_request` CI remains authoritative.

### Local preparation

Local preparation remains fully supported for a Developer working from canonical source checkouts. The Platform checkout must be clean and refreshed from `main`; Core and Deployment checkouts must be clean exact accepted `origin/main` revisions with acceptance evidence under the same changed-versus-unchanged rule above.

The local path creates `release/project-forge-<version>` and runs:

```text
scripts/prepare-package-update.mjs
→ exact asset assembly/verification
→ npm test
→ git diff --check
→ meaningful diff review
→ commit/push
→ normal release PR
```

Dirty or stale local component checkouts block only local preparation. If authoritative GitHub sources are available, the release skill may switch to cloud preparation rather than requiring the Developer to disturb unrelated local work.

## Release invariants

Before npm publication:

- Project Forge Platform publication source is an exact clean current `main` commit;
- exact post-merge Platform `main` CI for that source is successful;
- `assets/components.json` uses schema v2 and pins exact opaque component revisions;
- accepted component revisions equal authoritative canonical `main`;
- changed component revisions have live green post-merge CI;
- unchanged component revisions have either live green CI or valid historical acceptance evidence in the current published package receipt;
- local canonical component checkouts are clean exact accepted `origin/main` states when local preparation is used;
- cloud preparation materializes exact accepted canonical `main` sources after the cloud agent has verified the required acceptance evidence;
- packaged distribution descriptors exactly match the pinned source descriptors;
- all package tests pass;
- generated assets verify against the assembly ledger;
- two independent `npm pack` runs produce the same SHA-256;
- a clean temporary install can run `project-forge version`, `project-forge install`, and `project-forge check` successfully;
- the npm version does not already exist;
- the exact Platform source commit and package version are revalidated by the publication workflow.

`scripts/prepare-release.mjs` enforces release-candidate checks and writes ignored release artifacts under `dist/release/` and ignored generated package assets under `assets/generated/`.

After successful publication verification, a durable receipt is required before the new package becomes the stable public ChatGPT package pointer.

## Durable release receipts

Release receipts are append-only historical publication evidence stored under `release/receipts/`. Each receipt is named for one exact published semantic version and records only privacy-safe facts:

- exact package name/version and Platform publication source;
- logical Core/Deployment revisions and public compatibility/version metadata where applicable;
- release-candidate SHA-256 and npm registry shasum;
- publication timestamp and GitHub OIDC publisher identity;
- registry identity verification, neutral-directory `npx` smoke verification, and signed-provenance transparency-log reference;
- the successful component-main and Platform-main CI evidence used by that release.

Receipts do **not** replace mutable current-state authorities. Current package/component selection remains owned by `package.json`, `assets/components.json`, and `chatgpt/current.json`. Receipts must not contain private source-repository names, credentials, secrets, consumer data, environment bindings, or deployment state.

New native publications use receipt schema v3. It records public Platform CI and package/publication facts, public component revision IDs, and the predecessor receipt digest; it omits private Source commit, qualification-event, Source workflow/run, and issue identifiers. Existing v1/v2 receipts remain readable and unchanged. Historical run IDs already present in those receipts are traceability references only. Existing valid receipts are not silently rewritten; a conflict is a release-evidence defect that must be resolved explicitly.

## Privacy-safe component provenance

`assets/components.json` schema v2 contains only:

- logical component IDs such as `core` and `deployment`;
- exact opaque `revision` values;
- public compatibility/version and distribution metadata;
- packaged descriptor/source-root paths.

It must not publish private source repository identities. New consumer baselines use schema v2 with the same logical-ID + opaque-revision model. Package runtime remains backward-compatible with schema v1 baselines so an existing Project can upgrade in place; the next successful apply rewrites its package provenance as schema v2 without changing clean managed files solely for the migration.

## Historical package-update preparation

The following preparation details describe the retired pre-native package update path. They do not apply to a new native-source release.

Both preparation modes ultimately run `scripts/prepare-package-update.mjs` against exact canonical source checkouts. The script refuses Platform `main`, requires clean exact component `origin/main` checkouts, validates canonical descriptors, and updates only:

- `package.json` version;
- `package-lock.json` version metadata;
- `assets/components.json` package version and exact component revisions/versions;
- packaged component distribution descriptors copied from those exact source checkouts.

Asset assembly then rebuilds `assets/generated/` from exact pinned Git blobs. Private source repository names are not encoded in package metadata or required as public command arguments.

## Package version policy

For `1.0.0` and later, use conventional semantic versioning:

- patch — backward-compatible corrections;
- minor — backward-compatible consumer-visible features;
- major — breaking consumer contracts.

Release need is the union of accepted component changes and Platform-owned npm payload drift. Unchanged component revisions are not evidence that no release is needed when shipped Platform files changed.

The exact published Platform baseline should be taken from the validated receipt for npm latest when one exists. Historical Actions runs are only the legacy fallback for versions without receipts.

## Historical protected source-repository mappings

The retired cloud preparation and publication workflows resolved private source locations from protected Actions secrets on Project Forge Platform:

```text
CORE_SOURCE_REPOSITORY
DEPLOYMENT_SOURCE_REPOSITORY
```

These settings are not used by the current native dispatch publication path. Do not change them as part of a routine native release. If a legacy workflow still needs them, preserve their existing least-privilege configuration and never expose their values in logs or public evidence.

## Trusted Publishing

Normal releases use npm Trusted Publishing (OIDC) from:

```text
GitHub owner: mriekki
Repository: project-forge-platform
Workflow: npm-publish.yml
Allowed action: npm publish
```

Routine releases do not require local npm login. Inspect or change npm trust only during initial setup, migration, repository/workflow identity changes, or a reported trust error.

For one-time trust administration, use npmjs.com or, when needed:

```powershell
npm login --auth-type=web --registry=https://registry.npmjs.org/
npm trust list @mriekki/project-forge --json
```

If npm returns `EOTP`, complete the browser authorization locally. Never paste or store its one-time URL or OTP in chat, repository files, or CI.

## Ordinary mechanical release integration

For the single-owner platform, routine releases of already accepted engineering should require one human publication decision, not approvals of mechanically verified artifacts. The owner's explicit invocation of the current canonical release workflow, under the adopted matching owner policy, scopes the ordinary integrations to publish-and-align by default (npm-only is an explicit opt-out). This exception takes effect only after the matching reviewed canonical release policy and deterministic integration guard are active. Public skill discovery, status inquiries, green CI or a generated evidence record do not authorize merges or publication. Record the actual owner scope and exact evidence in the existing release record; keep nonpublic evidence private.

Only the following unchanged mechanical PR subjects are eligible:

- the exact generated public distribution payload from accepted component inputs, version-only lockfile update and new immutable native selection matching the verified candidate and predecessor;
- one new strict v3 receipt identical to the artifact of the successful existing verifier, bound to its original successful publisher run and exact registry identity;
- separately scoped publish-and-align: either one combined post-publish finalize PR adding that exact strict v3 receipt together with changing only generation.packageVersion in chatgpt/current.json, or one descriptor-only PR changing only generation.packageVersion after receipt integration, once exact live optional-profile qualification and required CI pass.

Use the canonical deterministic integration guard to compare the complete exact byte delta, owner, PR base/head and applicable checks. The guard is evidence, not authority. With the recorded bounded owner scope, the local owner-confirmed release runner or agent can merge those verified PRs via normal head-guarded GitHub PR integration without fresh human acceptance or new independent review. Recheck current base/head immediately before merge; verify the actual merged parent/tree and applicable post-main checks. A single active release and no concurrent main writer are assumed; a head guard is not an atomic base lease. No direct push, force, admin bypass, auto-merge, new credential or new publisher. Existing enforced rules win. If anything differs, stop the affected transition for ordinary review/authorization; never blindly retry or roll back.

Any new authored implementation, dependency/lock mechanism, trust/credential/publisher/workflow change, extra path, protected policy, qualification write, profile/Bootstrap/contract change, unrelated or consumer PR retains its existing gates. Do not infer new Control Plane qualification tuples from the package version. If qualification is missing, verified package-only completion remains valid and stable alignment awaits its existing qualification gate. This exception does not authorize unconfirmed publication or Production. Through the single upfront owner release confirmation (or manual CLI dispatch), the owner personally dispatches the exact publisher once; successful verification, receipt and already-qualified stable integration are covered routine mechanics when in scope.

## Exact publication authorization

Complete ordinary development acceptance first: merge the reviewed mirror change and verify successful post-merge Platform CI, package tests, confidentiality, compatibility, and exact candidate integrity. The repository owner then personally dispatches the existing workflow with the exact selected package version and exact current Platform `main` commit. This is the single publication authorization; do not create an issue-based publication request, per-release reviewer attestation, or protected-configuration change.

The dispatch is:

```powershell
gh workflow run npm-publish.yml --ref main `
  -f version=<version> `
  -f source_commit=<exact-main-sha>
```

## Publication workflow behavior

`.github/workflows/npm-publish.yml`:

1. accepts only the owner-authorized `workflow_dispatch` on public Platform `main`;
2. in `mode=publish`, binds the selected commit to both the workflow run SHA and current `main`; in `mode=verify`, runs from current `main` while independently checking out the original publication commit;
3. validates the exact package version, privacy-safe native selection, candidate archive digest, predecessor receipt, and successful exact post-merge Platform CI;
4. confirms the target version is unused and npm latest still matches the selected predecessor;
5. independently repacks and verifies the public distribution mirror before granting OIDC to the isolated publication job;
6. publishes the exact candidate with existing npm OIDC trusted publishing;
7. verifies registry package bytes, version, integrity and shasum, signed npm provenance, and a neutral-directory `npx` smoke check; and
8. generates a strict v3 receipt artifact for ordinary receipt-only PR integration.

If a pre-publication step fails, npm is not published. If publication succeeds but post-publish verification fails, report the published state accurately and never republish the same version.

After successful verification, capture the receipt facts before aligning the stable public package pointer. The receipt is the durable repository-owned evidence; the workflow run/request evidence remains useful operational detail while retained, but future release decisions must not depend on Actions retention.

If publication succeeds but verification or receipt creation fails, do not retry publication. From current public `main`, the owner may dispatch the same workflow with `mode=verify`, the exact same version, the original publication source commit, original successful publisher run ID, and signed Sigstore transparency-log URL. Recovery checks the original commit's immutable selection, mirror and CI; requires the exact package to remain npm latest; validates the registry archive and signed provenance against the original `workflow_dispatch` run; and produces the v3 receipt from that original commit without OIDC permission in the verifier job.

## Public ChatGPT contract alignment

After registry verification, compare live `chatgpt/current.json` with the exact published package. Never point stable to an unpublished version.

For every newly published package, require and validate `release/receipts/<version>.json`. Integrate the exact verified receipt first, including for npm-only completion. For the ordinary mechanical alignment exception, use a separate packageVersion-only descriptor PR after existing qualification and receipt validation; the immutable contract, Bootstrap/Adoption revision and profile advertisements remain unchanged. Other alignment or immutable snapshot changes require their existing reviewed procedure.

The stable alignment guard requires a valid receipt for the package version selected by `chatgpt/current.json`. A receipt that already exists and validates is not rewritten merely because historical Actions records later expire.

Under the active ordinary mechanical release exception, when stable alignment is explicitly in the authorized outcome and the exact descriptor-only guard, receipt, qualifications and CI pass, merge its unchanged verified head and verify both post-merge CI and `Public ChatGPT Contract Alignment` without another prompt. Otherwise retain the applicable granular alignment merge/finalize gate.

## Actions retention boundary

GitHub Actions remains the live execution and CI system. Durable receipts intentionally remove the release process's dependency on indefinite retention of historical successful runs. This makes shorter Actions retention operationally safe for historical release evidence, while changed component revisions and new Platform changes still require current live CI before acceptance.

Repository retention settings are administrative configuration and are not changed by this release process or by adding a receipt. They should be changed separately only after the receipt guardrails are merged and verified.

## What release does not imply

Preparing or publishing `@mriekki/project-forge` does not regenerate existing Projects, update consumers, deploy an application, publish component GitHub releases/tags, or perform Production changes. Those remain separately authorized actions.
