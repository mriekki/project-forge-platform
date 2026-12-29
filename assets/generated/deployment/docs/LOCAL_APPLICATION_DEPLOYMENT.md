# Workstation Application Deployment

The Deployment Kit includes a one-machine application deployment adapter for developers who do not have a second deployment computer.

This adapter owns a local immutable Docker container and binds its HTTP port only to loopback.

## Commands

Read-only inventory:

```text
project-forge-deploy local inventory --json
```

Inspect one Project Forge-owned local SQLite database:

```text
project-forge-deploy local sqlite-status \
  --owner-repo owner/repository \
  --environment development \
  --app-slug demo-app \
  --database-file app.db \
  --json
```

Create a missing Project Forge-owned local SQLite database non-destructively:

```text
project-forge-deploy local sqlite-ensure \
  --owner-repo owner/repository \
  --environment development \
  --app-slug demo-app \
  --database-file app.db
```

Direct CLI use requires `[LOCAL SQLITE ENSURE]` before creating the missing database. A higher-level bounded workflow such as `/setup local` may invoke the exact reviewed command non-interactively after the human has explicitly selected local-environment convergence.

The local SQLite helper creates only missing workstation-owned storage and verifies SQLite integrity. Application schema creation/migrations remain project-owned and must be run through the repository's normal initialization/migration contract. Existing unmanaged or invalid databases are stop conditions; the helper never adopts, resets, replaces, or deletes them automatically.

`sqlite-ensure` **does create the physical SQLite file**. Projects whose application initializer uses file non-existence to mean `--first-install` must account for that ordering: either run the application's first-install operation before `sqlite-ensure`, or, after `sqlite-ensure`, run the project's normal idempotent migration command (for example plain `--migrate`) rather than a mode that requires the database file to be absent. The Deployment Kit does not infer or bypass application-specific first-install semantics.

Deploy:

```text
project-forge-deploy local deploy \
  --owner-repo owner/repository \
  --environment demo \
  --app-slug demo-app \
  --container-name demo-app-demo \
  --image ghcr.io/owner/demo-app@sha256:<digest> \
  --runtime-port 8080 \
  --host-port 18080 \
  --health-path /health \
  --run-as 1654:1654 \
  --persistence-mode none
```

For workstation-only execution, `--image` may also be an immutable local Docker image ID:

```text
sha256:<64-lowercase-hex>
```

This allows a developer to build, test, and run the application entirely on one workstation without publishing the development image to a registry. A local image ID is workstation evidence only; it is not a remotely promotable release artifact and is not accepted by the remote deployment contract. Local-image-ID deployment verifies the image already exists in the workstation Docker engine; it does not attempt a registry pull for `sha256:<id>`.

Registry-backed images must continue to use an exact `@sha256:` digest.

## Safety boundary

The adapter always publishes:

```text
127.0.0.1:<host-port>:<runtime-port>
```

It provides no flag for `0.0.0.0`, LAN exposure, tunnels, or public Internet exposure.

A developer who wants a shareable/public demo needs a separately supported remote/managed adapter. When none is configured, Bootstrap should record that deployment placement as `deferred` rather than weakening this local boundary.

## Ownership

Managed containers carry Project Forge ownership labels for repository, application slug, environment, spec fingerprint, and workstation placement.

A requested container name that already belongs to something else is a stop condition.

Local state lives under the user-scoped Project Forge directory:

```text
~/.project-forge/local-apps/<app-slug>/<environment>/
  deployment.json
  deployment-evidence.jsonl
  sqlite-local.json             # when local SQLite is Kit-managed
  data/                         # directory persistence / local SQLite
```

`deployment.json` stores environment-variable **names**, never values.

The local SQLite metadata records only ownership and database filename. Database contents stay in the local `data/` directory and are never committed by the Deployment Kit.

## Readiness

After container start, the adapter waits for the declared health endpoint on loopback. State advances only after the endpoint is healthy.

Stopped containers may have no live published-port entries in Docker inventory.
That absence is not configuration drift when the container is explicitly stopped
and its configured bindings, mounts/access modes, and spec identity still match.
Running containers must have all expected live bindings; conflicting live
bindings are drift in either state. A non-drifted stopped container is not
application readiness.

The adapter proves:

- Docker can run the exact immutable image on this workstation;
- the selected local environment owns its container/port;
- its loopback HTTP health endpoint is ready;
- when used, the Kit-owned local SQLite file exists and passes SQLite `quick_check`.

It does not prove:

- application-specific SQLite schema/migrations unless the project verifies them separately;
- LAN/public reachability;
- remote-host behavior;
- host-level Staging/Production separation;
- cloud-provider behavior.

## Authorization

Non-Production workstation deployment requires:

```text
[LOCAL APP DEPLOY]
```

An environment named exactly `production` retains the stronger existing phrase:

```text
[PRODUCTION APP DEPLOY]
```

Running Production on a workstation is not recommended as evidence of production-grade isolation, but the name never weakens Production authorization.


## Optional private GHCR publication record contract

Projects that deliberately use an existing private GHCR container package can
reuse the pure Python `project_forge_deployment.private_image_publication`
module from their reviewed Deployment Kit. This is an optional record
comparison library, not a publishing command, credential provider, release
approval or deployment gate.

The Project still owns its Dockerfile, build and exact built image ID,
manual release workflow, authentication, authorization, test policy and
durable evidence. Ordinary CI must not publish. Before any push:

1. Establish an independently approved exact source commit, explicit package
   name, supported single Linux platform, CI workflow path and release version
   with `scope(repository, package_name, commit, platform, ci_workflow,
   release_version)`.
2. Acquire GitHub repository, default-branch and CI run records through the
   existing authenticated Project workflow. Normalize local checkout and
   manual dispatch observations as documented by the contract tests:
   checkout commit and clean boolean; dispatch event, repository, ref, sha,
   requestedCommit, positive numeric runId, attempt and buildNumber; image
   builtImageId, inspectedImageId, platform and OCI labels. Do not supply
   arbitrary caller claims as independently authenticated evidence.
3. Use `check_prepublication(expected, repository=..., branch=..., checkout=...,
   ci=..., dispatch=..., package=..., image=...)`. The package must already
   exist as a verified private container package owned by the repository
   owner; 404/absence is not proof that a first publication will be private.
   Initial package provisioning remains a separately reviewed workflow.
4. Run the Project's actual built-image tests (including applicable SQLite
   maintenance checks). Preserve the exact image ID. Reacquire and recheck
   source, CI, workflow, package and image records immediately before any
   separately authorized push; compare the returned prepublication records.
   Use the unique run/attempt tag; this contract does not enforce tag
   immutability or serialize concurrent publishers.
5. Track push-attempt state before calling the Project's own push command.
   After a push attempt, reacquire package identity/visibility, resolve
   the exact tag to a single digest, and fetch exact unmodified registry
   manifest bytes by that immutable digest using existing authenticated
   registry access. Do not reserialize JSON or substitute local RepoDigests
   for the exact registry response.
6. Use `check_published_records(expected, prepublication=..., refreshed=...,
   package=..., pushed_tag=..., tag_digest=..., manifest_digest=...,
   manifest_bytes=...)`. It checks digest equality over the raw bytes and
   the single-image manifest's config digest against the exact built ID.
   Multi-platform indexes are intentionally refused in this first contract.
   Save the nonsecret comparison alongside independently authenticated
   evidence, not instead of it.

If acquisition or comparison fails, `failure_disposition(push_attempted=...)`
distinguishes no push attempted by the caller from a tag possibly pushed.
Never automatically delete, retry, change visibility or claim rollback.
The helper cannot observe registry effects or authenticate GitHub responses,
verify signed build provenance, establish application recovery readiness, or
eliminate races between observations. Its returned records are explicitly
caller-supplied, comparison-only and nonauthorizing. Actual Project integration
and negative tests using authenticated acquisition remain required before
relying on the contract in a publication workflow.


## Disposable second-release and rollback qualification

Source issue #201 extends the existing workstation deployment and SQLite
maintenance tests, rather than adding a second deployment engine. The
Deployment Candidate workflow builds three reviewed synthetic fixture
variants (`prior`, `successor`, `migration`) and supplies their distinct
exact Docker image IDs to `test_second_release_docker_integration.py`.
The explicit opt-in is for a dedicated disposable Linux CI worker only.

The code-only successor uses the same database schema as its predecessor.
The test first installs and deploys the prior image through the existing
local plan/apply APIs, checks actual loopback HTTP readiness, writes a
synthetic row, stops the exact container, and creates an independently
checked SQLite backup. It verifies the successor's read-only compatibility
command against the quiescent database, deploys the distinct image while
preserving application identity, port and data mount, and checks both
retained and newly written rows through HTTP. It then stops that image,
checks predecessor compatibility, and explicitly plans/applies the exact
prior image; the rollback fixture checks actual container/image identity,
HTTP readiness, persistence, data bytes and the three local deployment
evidence entries. This is deliberate local redeployment, not an automatic
rollback supervisor or a remote rollback claim.

A separate test exercises the incompatible schema variant using only
disposable database directories and the existing isolated maintenance
harness: the newer image refuses the old schema before migration; the
migration retains the synthetic row; the prior image refuses the migrated
database without changing it; the verified pre-migration backup remains
unchanged and the old image accepts a freshly restored disposable copy.
No automatic restoration or incompatible runtime deployment is attempted.

These tests do not authenticate a registry, publish any images, execute
remote deployment/SQLite adapter orchestration, verify real Project
authentication or routing, or establish whole-application recovery
readiness. Those remain independent Project-specific gates. The code-only
fixture's backup/restore evidence is database-only; real migration still
requires the existing reviewed backup/compatibility and recovery policies.
No live Task Tracker, FMP or shared infrastructure is touched.


### Dedicated enrollment image retention and reset

Deploy Local builds the exact commit under a scoped `pf-rollout/` staging
tag and continues to use the immutable image ID in the plan and journal.
Protected `init-apply` pins the first image as
`pf-enrolled/<appSlug>:<environment>`. Rollout backfills a missing predecessor
pin when the image still exists, and moves the pin only after the successor
passes the enrolled HTTPS health check. A conflicting pin stops the operation.
Ordinary `docker image prune` leaves tagged images alone; this does not promise
protection against explicit image removal or `docker image prune --all`.
Separate preparation may leave a staging tag: remove it only after confirming
the exact image is no longer needed by a pending rollout.

To start over with a **disposable dedicated schema-v3 workstation enrollment**,
back up anything you want to keep. Use `local https trust-status` for the exact
enrollment; if installed, use `local https trust-remove --thumbprint <exact>`
as a separate authorized operation. Then run `local https reset` with the same
`--owner-repo`, `--app-slug`, and `--environment`. Enter
`[LOCAL HTTPS AUTH RESET]` and then `[DELETE LOCAL ENROLLMENT DATA]`.
Reset permanently deletes the enrolled volumes, removes the verified local
runtime and its state, and returns `not-configured`. It does not remove
Windows trust or independent backups. It can proceed when the enrollment's
image was pruned, but refuses foreign attachments or ambiguous ownership.
If cleanup is interrupted, rerun the same exact authorized reset; do not
delete the remaining state manually. Legacy `local https remove` is unchanged.

If the Windows import wrapper times out, finish or dismiss the original consent
dialog before starting another operation. After late consent, use
`local https trust-reconcile --action bind-completed --thumbprint <exact>
--windows-sid <exact>` with the same enrollment identity. Binding requires the
completed worker's receipt and a matching `CurrentUser\Root` observation; it
does not install or remove a root. Older attempts without a receipt still
require the existing reconciliation procedure.

For native prune acceptance, use an isolated disposable Docker Desktop
environment and a disposable enrolled Project. Apply two compatible rollouts.
After each, confirm that the active tag resolves to the enrolled image ID, run
`docker image prune -f` **only inside that isolated engine**, and verify
`forge_cli.py deploy local --status --json` returns `blockers: []`.
Never prune a shared or real consumer engine as a test.

### Explicit schema migration for enrolled local HTTPS Auth

An enrolled serving application can use the existing `local https stop-plan`,
`stop-apply`, `maintenance-plan` and `maintenance-apply` commands. Ordinary
`/run` and deployment apply never migrate a database. This opt-in maintenance
operation is not remote deployment, restore or whole-application backup.

1. Build the exact successor image locally. Retain the predecessor image.
   Stop the enrolled runtime using its reviewed stop plan. Obtain its exact
   stopped `local https plan --json` (using the original image, provider,
   material mounts and runtime settings); retain the nested `spec` privately.
2. Prepare a fresh, distinct, empty, Project-owned local backup volume with
   the existing policy-backup ownership and permissions. Create a private
   capability JSON with exactly these fields:
   - `contractVersion`: 2; `operation`: "schema-migration".
   - `image` and `successorImage`: exact local sha256 image IDs (equal
     for a same-image migration).
   - `enrollmentContractSha256`: exact recorded enrollment contract digest.
   - `sourceSchema`, `targetSchema`: distinct lowercase 64-hex
     Project-owned schema fingerprints; not the Auth database user_version.
   - `backupVolume`: exact pre-provisioned owned backup volume name.
   - `runtimeSpec`: the entire prior plan's unchanged nested spec.
   The successor inherits the original fixed entrypoint, command prefix,
   image environment, provider, UID, network and mounts. The Auth enrolled
   policy binding/version remains unchanged; only the Project's own schema
   and application code evolve. There is no arbitrary command option.
3. Use `maintenance-plan --capability <private-json> --json` with the
   existing exact Project/environment/app identity, review its digest, then
   `maintenance-apply --capability <private-json> --plan-sha256 <digest>`
   and give the normal explicit maintenance consent. Do not include inline
   credentials in the capability or commit the private runtime plan.
4. The prior image's existing fixed `local-backup` handler must create
   and verify the old-policy backup. The successor image must implement
   the following three fixed commands (each following the enrolled serving
   prefix and receiving the exact source/target schema digests as two
   positional arguments):
   - `local-schema-preflight`: read-only live source and backup verification,
     including exact previous Auth policy, schema and logical record
     equivalence, SQLite integrity, known migration eligibility, and
     absence of partial state. Refuse unknown or already-migrated input.
   - `local-schema-migrate`: only writable data mount; acquire the existing
     Auth maintenance lease, revalidate the old schema, apply the bounded
     Project-owned SQLite transaction, preserve Auth policy binding,
     user_version, runtime fence, keys and control files. Verify the target
     and exit; no server or network. Backup and control are read-only.
   - `local-schema-verify`: read-only target inventory, application data
     invariants and Auth compatibility; retain the prior backup unchanged.
   All commands must fail nonzero on unknown, partial or incompatible state.
   The successor's normal enrolled compatibility command must also succeed.
   The Kit verifies the pinned helper's exact fresh backup artifact and
   key/control inventory digests, the stopped runtime and per-job mounts.
   It never interprets the application's tables.
5. On success the runtime remains stopped (a successor container is
   created, not started). Use the normal explicit deployment plan/apply
   with the successor image and unchanged settings to resume. Never retry
   a fenced operation, change the journal or remove volumes to recover.
   Use existing exact stop-only recovery when identifiable; reconcile any
   uncertain image/container transition explicitly. A verified backup is
   not authorization to restore and does not include application photos.

Use disposable predecessor/successor built-image tests before applying to
a real Project. Runtime, provider, browser, Production and restore acceptance
are separate. A change to the protected Auth policy or runtime settings is
not covered by this bounded migration capability.

The dedicated enrolled HTTPS rollout uses two fixed application commands
after the enrolled serving command prefix. `local-schema-info` runs in the
exact successor (and predecessor when migrating) image without storage mounts
and emits a JSON object with `schemaVersion`, `currentSchema`,
`supportedSourceSchemas` (older app versions mapped to their exact schema
fingerprints), and optional `migrationHandlers` (`local-backup`,
`local-schema-preflight`, `local-schema-migrate`, `local-schema-verify`
required for forward schema migrations). `local-schema-observe`
runs in the enrolled image with only read-only data and control mounts and
emits the live `schemaVersion` and `currentSchema` from a SQLite read-only
snapshot. Both jobs have no network. Versions describe the application
schema, not Auth's `user_version`; unknown schemas or unavailable read-only
snapshots must fail explicitly.

`local https rollout-status` only inspects the dedicated enrollment and
reports live/target schema and live Caddy authority verification as unknown. `local https rollout-prepare`
requires an exact local successor image ID and source commit; it runs the
fixed helpers and reports the observed custody, schema decision, and
confirmation subject without stopping the runtime or writing enrolled data.
After the operator confirms the displayed subject, `local https
rollout-apply` takes the same image and commit plus `--expected-state`.
It refuses drift before stopping, replaces only the stopped app container
for an equal schema, and uses the existing maintenance contract with a
verified backup for a forward schema change. It checks `/health` for HTTP
200 through the exact enrolled Caddy route. If a durable intent is
ambiguous, leave it in place for explicit reconciliation. None of these
commands changes ingress or applies to a remote Project.

For the Core CLI and Console, commit a Project-owned `LOCAL_ROLLOUT.json`
with this shape (use the actual enrolled app slug and environment):

```json
{
  "appSlug": "example-app",
  "environment": "development",
  "build": {"context": ".", "dockerfile": "Dockerfile"}
}
```

Paths are relative to the Project root; the Dockerfile must be inside the
context. If the context must be generated, `build.prepareScript` identifies
a tracked Python script that prepares it inside the disposable commit
snapshot before the single Docker build. It must not build or deploy an image
itself or depend on ignored output in the active checkout. The builder
captures Docker's image ID directly, never by resolving a mutable tag.

### Adopting in an existing enrolled Project

1. **Update installed tools:** Run `/project-forge-update` in the Project and
   run Console **Setup** (reloading the editor if prompted) so the updated
   Core CLI, Deployment Kit, Auth Kit, and VS Code Console extension are active.
2. **Declare rollout and schema callbacks in one Project PR:**
   - Commit `LOCAL_ROLLOUT.json` (and a tracked `build.prepareScript` if the
     Docker build context is assembled from compiled web/API outputs, without
     calling `docker build` inside the prepare script).
   - Pass `ProjectAuthApplicationSchemaContract` and a read-only
     `ProjectAuthApplicationSchemaInspector` to
     `ProjectAuthLocalDevLoopback.Activate(...)` so **Preview / Debug (F5)**
     automatically resets `.project-forge/dev-data/dev.sqlite` on forward
     schema bumps.
   - Add `local-schema-info` and `local-schema-observe` to the enrolled CLI
     entrypoint, ensure `/health` returns HTTP 200 when healthy, and retire
     bespoke manual SHA-copy-paste orchestration scripts once cut over.
3. **One-time cutover of an older running container:** If the currently
   enrolled container on `https://localhost` was built before
   `local-schema-observe` existed, replace that container once using the
   existing low-level `stop-plan`/`stop-apply` and `plan`/`apply` commands (or
   the Project's existing container-update task) so the enrolled runtime runs
   the rollout-capable binary—preserving enrollment, OAuth material, CA trust,
   and SQLite volumes. Every subsequent code-only or forward-schema update
   then runs in one **Deploy Local** confirmation.

## Opt in to named-volume SQLite on a fresh workstation scope

Use `local sqlite-volume` with `--owner-repo OWNER/REPO --app-slug APP
--environment ENV --database-file app.sqlite --run-as 1654:1654` (the same
identity on each operation). This is for ordinary local Docker on Linux,
including WSL2 with Docker Desktop, using the default Unix connection without
Docker environment overrides. It is not supported for Production, remote,
protected/Auth storage or existing directory/Compose data. Do not switch an
existing scope's storage mode. Current Kit writes record legacy scope use
independently of `PROJECT_FORGE_HOME`, and first-install checks the default
and selected roots. The Kit cannot discover historical custom configuration
roots that were never recorded: choose a known unused app/environment, not
an existing scope whose original root is unavailable.

1. Build the application and resolve its full `sha256:…` image ID. Explicitly
   run `local sqlite-volume first-install` with the identity above, `--image`
   for that exact app and `--helper-image` for a trusted, cached, exact
   Python 3.11+ Linux image ID. The helper is used networkless for empty-root
   preparation and SQLite integrity checks. Pass any required non-secret
   `--maintenance-env NAME=VALUE` configuration explicitly.
2. Use normal `local deploy` with `--persistence-mode named-volume
   --database-file app.sqlite`, the same UID:GID, exact app image ID,
   loopback port and health path. The data target is `/data`; no volume name
   is accepted from the command line. Supply app `--env` and maintenance
   `--maintenance-env` separately. This mode does not accept additional
   `--read-only-mount` binds; existing directory/none mount behavior is
   unchanged. Deploy never initializes or migrates data.
3. Use `local sqlite-volume stop` with the same identity. This preserves the
   exact container and volume. Re-run the exact deploy to resume it; a healthy
   exact match is read-only. Named-volume containers have no automatic restart
   policy. For a different image, review the deploy as an explicit replacement,
   and perform any required migration separately first.

`local sqlite-volume status` reports the reservation, accepted IDs and any
pending intent without starting a container. Pending work refuses ordinary
deploy, resume and maintenance. Preserve the metadata, volumes and receipts.
Use Docker inspection on the recorded daemon for only the recorded full IDs
or recorded pending name and labels. Do not clear the pending flag, replace a
volume by name, or retry a mutation to infer what happened. If exact identity,
schema or a verified stopped state cannot be established, leave it stopped and
escalate for explicit reconciliation. There is no automatic in-place recovery.

The scope lock coordinates Deployment Kit writers; it cannot fence an
administrator running Docker commands directly. Do not use direct Docker
start, Compose, alternate configuration roots, or additional attachments on
these volumes. See [SQLite maintenance](SQLITE_ADAPTER.md) for the backup,
migration and restore sequence.
