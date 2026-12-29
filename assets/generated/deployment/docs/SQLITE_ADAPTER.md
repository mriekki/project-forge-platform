# SQLite Persistence Adapter V1

The SQLite adapter prepares and maintains a file-backed SQLite database for a Kit-managed application runtime without moving database semantics into the generic app engine.

It owns reservation metadata, import, verified **database** backup, migration, rollback-compatibility checks, and SQLite evidence. It does **not** modify routes, publish releases, deploy application containers, perform general Project tear-down, or claim whole-application recovery readiness from database integrity alone.

## Commands

Read-only inventory:

```text
project-forge-deploy sqlite inventory <target> --json
```

Supported operations include:

- `sqlite import` — import an existing database through the application's SQLite online-backup contract;
- `sqlite recover-import` — recover the narrow interrupted-import footprint before reservation metadata was committed;
- `sqlite backup` — create a verified database backup;
- `sqlite migrate` — run first-install or existing-database migration;
- `sqlite rollback-check` — verify a candidate image against the current database.

The adapter accepts explicit non-secret `--maintenance-env NAME=value` inputs required by the application image. Values are passed to the maintenance container and are not persisted in Kit evidence.

`sqlite backup` and existing-database `sqlite migrate` may also accept `--recovery-manifest <path>`, a strict non-secret declaration of recovery dependencies and an optional authentication recovery policy. See `RECOVERY_READINESS.md`. First-install migration rejects this option. The declaration records recovery scope; it does not archive dependency contents and does not make an application recovery-ready.

For a Production-class environment with a custom name, add `--production` to mutating SQLite commands. The literal environment name `production` remains Production-class automatically.

## Offline schema fingerprint

Check the installed Deployment Kit launcher before using this capability:

```text
project-forge-deploy sqlite schema-fingerprint --help
project-forge-deploy sqlite schema-fingerprint --backup-copy <path>
```

Use only an already verified, complete, standalone backup copy on local
POSIX storage. Keep it offline and quiescent throughout inspection. Use a
caller-owned private directory (for example mode `0700`) and a caller-owned
regular file (for example mode `0600`) with one link. Use a symlink-free path
with no `..` segments and no WAL, journal, or SHM companion, even an empty one.
Do not point this command at a live store.

Success writes one JSON object with exactly `version` (SQLite `user_version`)
and `sha256` (the canonical rollout schema SHA-256). The command opens SQLite
immutable and read-only; it does not contact a target, recover a journal, or
write the database or sidecars. Refusal exits nonzero with empty stdout and a
fixed diagnostic. Refusals include unsafe paths or permissions, sidecars,
observed changes, incomplete or invalid databases, and inspection bounds:
1 GiB per copy, a 10-second SQLite inspection budget, and a nonempty schema
with at most 4,096 entries and 1 MiB of encoded row bytes.

The result identifies only the starting schema. It says nothing about the
target schema, row preservation, backup authenticity, or restore readiness.
Keep application schema versions separate from SQLite `user_version`. Release
availability is tracked in Source #205; adoption in existing Projects is
tracked in Source #201.

## Standalone migration and rollback-check preview and image source

For `sqlite migrate` (including `--first-install`) and `sqlite rollback-check`,
append `--plan` to the complete normal operation arguments. It emits a single
JSON preview, without prompting, opening SQLite, acquiring a write lock, creating
directories, pulling/loading images, or applying changes. `--plan --yes` is
invalid. A later normal invocation replans and retains the existing exact
operation and Production authorization. The JSON is not an approval receipt.

The default `--image-source remote-registry` retains the target registry pull.
The preview does not prove registry access or a successful pull. Use
`--image-source workstation` to reuse the existing workstation-mediated
image transfer: the requested immutable digest must resolve on the workstation
to an exact Docker image ID; the target is inspected read-only for that ID.
"not-verified-present" does not prove absence. After authorization, the
existing transfer helper reuses or loads the reviewed image over verified SSH;
matching image IDs are rechecked before maintenance. No target registry
credentials or fallback pull are needed on this path. The maintenance
containers run by the exact inspected image ID with `--pull never`.

The existing app lock protects the reviewed footprint and runtime checks.
Standalone previews and applies also inspect Docker container mount sources
(read-only, using the target's standard Ubuntu Python 3). A surviving or
unrecorded container whose mount overlaps this app's data/backup paths,
including an ancestor or descendant, blocks maintenance. Only the exact
verified recorded runtime is allowed for existing reservations. Unavailable
or ambiguous Docker observations fail closed; no unknown container is
automatically stopped or removed.

First-install does not create data/backup directories until image selection
succeeds. An unreserved footprint with only the expected empty directories,
matching ownership, no overlapping container and no pending maintenance
indication can be retried after a fresh plan. Before the first standalone
maintenance container is launched, the Kit durably creates the owner-only
`.sqlite-maintenance-in-progress` directory in the app/environment root.
It removes only its own empty indication after confirmed successful operation,
evidence recording and storage-user reinspection. An interruption or failed
operation retains the indication even if no container or database is yet
visible. A pending indication, database, journal/WAL/SHM, unexpected entry or
ambiguous ownership in unreserved storage is a diagnostic hold. Preserve the
indication and existing data; inspect the exact operation and Docker storage
users before attempting further maintenance or deployment. There is no
automatic reset, clearing of an earlier indication, or general recovery
command. This protects the new standalone path under the existing cooperating
operator/lock assumptions; it is not a fence against arbitrary host/Docker
administrators or a change to the legacy composed-operation contract.
Database-only backup is not whole-application recovery.

These standalone options do not alter the separate inherited-lock,
public-label preparation, import, backup or recover-import contracts.
Package publication and application deployment remain separately authorized.

## Optional built-image conformance before publication

For Projects that select SQLite and remote deployment, include a Project-owned
pre-publication check against the exact image ID returned by the approved
local build. The optional Kit helper can be invoked in a disposable Linux CI
worker from the generated Project root:

```sh
PYTHONPATH=tools/project-forge-deployment \
  python3 -m project_forge_deployment.sqlite_image_conformance \
  --image-id "$BUILT_IMAGE_ID" --run-as "$REVIEWED_UID_GID" \
  --database-file app.db --database-env DATABASE_PATH
```

The filename and optional environment variable name must match the Project's
own maintenance contract. The helper sets that variable only to
`/data/<database-file>`; omit it for images whose entrypoint already uses the
correct path. No real database or arbitrary host directory is an input.

The worker must be non-root, have an existing local Docker Unix socket, and
have the same numeric UID:GID as the reviewed maintenance contract. Use a
dedicated disposable worker where that requirement is satisfied; do not change
a real deployment UID to make this test pass. The helper uses a fresh client
config, no registry pulls, no network, no published ports, an exact image ID,
a new temporary bind mount at `/data`, dropped capabilities, a read-only root
filesystem and a small temporary `/tmp`. Images needing additional mounts or
different maintenance environments are outside this initial fixture's scope.
Only use trusted reviewed images; this is not a sandbox for untrusted images.

Checks require a valid checkpointed SQLite file after first-install, successful
compatibility check without changing the database or its sidecars, refusal of
repeated first-install without changes, damaged-database refusal without
changes, and refusal of unsupported arguments. The commands must exit within
the bounded timeout; timeouts and container execution errors are failures,
not successful negative tests. Only the uniquely labeled disposable container
is removed. If creation output or initial inspection is unavailable, the helper
attempts one bounded recovery using the unique label, full container ID and
exact generated name, then removes only that verified ID. A conflicting or
unavailable identity, or failed removal, produces an explicit cleanup-unverified
error with the generated disposable label for manual inspection. It does not
turn a failed test into a pass. Inspect the isolated worker before retrying;
do not prune shared Docker resources. The JSON result describes the tested local image
and disposable checks, not a registry receipt or recovery/deployment approval.

Place this check before any tag/push in the Project's existing reviewed
publisher and reuse the same built image ID. Keep application-specific schema
and data assertions, old/new-version compatibility, backup/restore tests,
and exact registry digest verification in Project-owned release checks.
Do not use this fixture against an existing data directory or remote target.
This opt-in helper does not automatically change any generated Project CI or
publish a package; adoption and publisher integration require normal review.

## Reservation and ownership

Before the first app deploy, import or first-install migration creates:

```text
/srv/project-forge-apps/<app-slug>/<environment>/persistence.env
```

The marker records the SQLite adapter, repository owner, app/environment, numeric runAs, database filename, and reservation fingerprint. Data and backup directories are created with the declared UID/GID. Standard `app deploy` validates any SQLite reservation before planning and refuses repository, runAs, or persistence-mode mismatches.

SQLite operations use the same per-app lock as application deployment:

```text
/run/lock/project-forge-app-<app-slug>--<environment>.lock
```

### Scoped lock handoff for multi-step migration transactions

For a consumer with a stronger, already-approved transaction that must compare
its **complete quiesced backup** to current storage, migrate, check image
compatibility and durably persist an application-specific receipt without a
writer race, the Kit exposes the Python API
`sqlite_adapter.render_locked_sqlite_operation_stage(plan, inherited_lock_fd=9,
authorization=<exact reviewed phrase>)`. It accepts only existing-database
`migrate` and `rollback-check` plans, checks target readiness, rechecks the
reviewed inventory and verifies access, and returns a vetted Bash stage and
verified target address. It performs no remote mutation when rendering.

This stage must run **inside one already privileged remote Bash process** that
owns a non-blocking `flock -n 9` on the exact app/environment lock. The Kit
verifies the inherited descriptor's device/inode and Linux kernel lock record,
then reuses it instead of recursively opening/locking the same file. The caller
keeps FD 9 open across pre-migration backup equality, all stages, post-migration
compatibility and receipt persistence; normal Kit app/SQLite operations fail
fast while the lock is held. A new SSH connection or nested `sudo` will not
inherit this FD and is **not** a supported way to invoke the rendered stage.

The API does not execute arbitrary consumer shell code as root and does not
issue an authorization by itself. It assumes the caller's independently
approved privileged orchestration controls the other stages; Project-specific
full-backup equality, storage mutation fences, receipt schema and durable
receipt writing remain consumer-owned. Before adopting this interface, test
backup mismatch, changes at each stage boundary, interrupted receipt writes,
lock contention and failure release with the actual consumer transaction.
Do not use ordinary `sqlite migrate` from a second SSH session inside an
already-held lock: that would still fail closed by design.

### Image-bound SQLite maintenance (opt-in)

Consumers that must validate an exact selected image's release and schema labels
**before** runtime stop or SQLite mutation can use two Kit-rendered stages.

1. While the same privileged remote shell holds the exact app/environment flock,
   render and run **render_locked_sqlite_image_preparation_stage** with the
   reviewed plan, inherited_lock_fd=9, exact authorization phrase and an explicit
   list of public_label_keys. The Kit verifies the inherited descriptor and
   reservation, selects the protected deployment-account Docker credentials,
   **pulls** the exact immutable registry digest on the remote target, and
   returns bounded digest, remote Docker config/image ID and explicitly
   selected public label evidence. This is a **remote Docker-cache write**,
   not a read-only host operation. It does not stop the runtime or change SQLite.
2. Parse the output using **parse_locked_sqlite_image_evidence** with the
   reviewed image digest and the same public_label_keys. The consumer compares
   each value against its accepted release/schema expectations **before any
   runtime stop or storage mutation**. Incomplete or malformed output is not proof.
3. Retaining the **same** privileged remote shell and FD, render and run
   **render_locked_sqlite_operation_stage** with
   prepared_image_id=evidence["remoteImageId"]. The Kit rechecks the exact
   digest-to-ID mapping and executes backup, migration and compatibility
   checks by that **exact Docker image ID**, not a later pull or mutable cache
   resolution. Missing, changed, or uninspectable IDs fail closed before
   the SQLite operation's storage changes.

Only existing-database migrate and rollback-check plans are eligible.
Both renderers recheck plan/inventory/authorization; rendering performs no
target write. The stages must run in the same privileged remote shell owning
the original inherited app lock. A new SSH or sudo session cannot inherit it.
Only explicitly selected known-public metadata labels may be requested; the
stage does not output full image metadata, Docker config, credential values,
or maintenance environment. Do not store secrets in image labels.

The existing stage API without prepared_image_id continues to pull and execute
by immutable digest for compatibility. The Kit cannot approve consumer label
policy, application recovery, full-backup equality, migration order, or
receipt persistence. Production migration/deployment remains separately gated.
A remote cache write during preparation is possible even when the consumer
rejects the labels and does not proceed to migration.

## Import and recovery

Import is not a raw file copy. The exact immutable application image performs its online-backup operation against the source database and writes the destination into the Kit-owned data directory, then runs its rollback-compatibility/integrity check before the reservation marker is committed.

`recover-import` exists only for the narrow failed-import footprint where the Kit-owned app root/data/backups/destination database exist but reservation/deployment state and SQLite evidence were never committed. Recovery fails closed on unexpected files, ownership/mode mismatch, missing source, or changed fingerprints. It never silently overwrites the destination database.

`recover-import` is interrupted-import recovery, not a general application restore workflow. The Deployment Kit does not currently expose a general restore operation.

## Backup and migration

Backups live under:

```text
/srv/project-forge-apps/<app-slug>/<environment>/backups/
```

A successful backup establishes `verifiedBackupScope: database`. It does not prove that filesystem key rings, external protectors, certificates, or other consumer-declared dependencies are recoverable.

Existing-database migration creates a verified pre-migration database backup, stops the exact managed runtime when required, runs migration through the selected immutable image, verifies the resulting database, and leaves runtime restart to a later reviewed `app deploy` operation.

First-install migration requires no prior database/runtime state, runs the application's first-install migration contract, verifies the resulting database, and then commits reservation metadata.

## Ordinary workstation named volumes

These are separate from the SSH-target commands. Start with the explicit
[workstation setup](LOCAL_APPLICATION_DEPLOYMENT.md#opt-in-to-named-volume-sqlite-on-a-fresh-workstation-scope).
Use `local sqlite-volume` with the same owner, app, environment, database file
and UID:GID. `backup`, `migrate` and `rollback-check` require the known exact
runtime to be stopped. They use the selected cached exact `--image` and any
required non-secret `--maintenance-env` entries. The app must support running
its compatibility and backup source against read-only `/data`, including any
SQLite journal state. There is no writable fallback.

- `backup` uses the image's `--backup --backup-path /backup/<filename>` contract.
  It creates a separate owned volume and verifies the actual SQLite artifact
  and image compatibility before issuing a receipt. Retain the receipt ID and
  volume; they are same-daemon, database-only evidence.
- `migrate --image TARGET_ID --backup-image SOURCE_OR_CAPABLE_ID` creates and
  verifies a fresh pre-migration backup under the same lock, then runs the
  target's `--migrate` and checks integrity and target compatibility. A failed
  backup never reaches migration; failed or interrupted mutation leaves stopped
  diagnostic custody. Neither operation restarts an app.
- `rollback-check --image PRIOR_ID` checks compatibility only. Deploy the prior
  image explicitly through normal named-volume deploy for a real rollback;
  that deploy independently verifies the current DB and loopback health.
- `restore-isolated` selects a **new disposable scope**, with the same owner,
  UID:GID and filename, `--source-app-slug`, `--source-environment`, `--backup-id`,
  the backup receipt's exact `--image` and a trusted cached `--helper-image`.
  Restore re-verifies the backup, uses that volume read-only as `/data` and
  copies through the app contract to the fresh volume. The original source
  volume is never mounted. Run a separately reviewed loopback deploy and check
  the expected rows and app health to qualify the restored database. Pending
  source custody blocks use of its receipts until explicit reconciliation.

The existing directory-backed `local sqlite-status` and `local sqlite-ensure`
do not apply to a named-volume reservation. Status readout and backup receipts
never establish application recovery readiness.

## Rollback compatibility

`rollback-check` runs the exact candidate rollback image against the current Kit-owned database using the application's compatibility command. Passing that check does not itself roll back the runtime or establish application recovery readiness.

## Evidence and authorization

Each SQLite operation records bounded evidence under the app/environment root without maintenance environment values. Backup and existing-database migration evidence may include a privacy-safe recovery summary: database backup coverage, recovery manifest fingerprint, dependency identifiers/types, selected authentication policy, unresolved required dependencies, and an explicit `applicationRecoveryReady: false` until a future restore workflow verifies the full contract. Other SQLite operations record the same explicit non-readiness with no declared recovery scope.

Non-Production operations use their specific SQLite write phrases. Production-class operations use the corresponding Production SQLite phrase whether classification comes from the literal environment name `production` or an explicit `--production` flag for a custom environment name. The reviewed plan reports the resolved Production classification. These phrases authorize only the reviewed SQLite operation.

Disposable persistent-data deletion is intentionally outside the SQLite adapter. The higher-level Project tear-down workflow deletes owned SQLite data/backups only when the selected Staging or Production environment is explicitly being torn down. Production data additionally requires `[PRODUCTION DATA DELETE]`.

## Safety boundary

The adapter supports the current generated-Project persistence contract. It does not infer ownership from unknown application layouts. Reusable adapter bugs found in a consumer must be fixed in the canonical Deployment Kit and then synchronized back through exact Deployment Kit provenance.
