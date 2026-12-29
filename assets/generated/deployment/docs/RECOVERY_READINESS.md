# Recovery Readiness Contract V1

Project Forge distinguishes a verified database backup from verified application recovery. A successful SQLite backup proves only the database artifact created by the application's SQLite maintenance contract; it does not prove that every dependency required to recover authentication or the full application is available or usable.

## Recovery states

Reusable evidence must keep these concepts separate:

1. `databaseBackupVerified` — the SQLite database backup operation completed successfully.
2. `verifiedBackupScope` — currently `database` for SQLite backup evidence.
3. `recoveryScopeDeclared` — the consumer supplied a strict, non-secret recovery declaration.
4. `unresolvedRequiredDependencies` — required non-database dependencies that still need recovery-time verification.
5. `authenticationPolicyVerified` — the selected authentication recovery policy has been dynamically verified after restore.
6. `applicationRecoveryReady` — all required recovery dependencies and the selected policy have been verified for the restored application.

Current SQLite backup/import/migration commands never set `applicationRecoveryReady` to true. Deployment Kit does not yet provide a general restore engine.

## Recovery manifest

`sqlite backup` and existing-database `sqlite migrate` may receive `--recovery-manifest <path>` pointing to UTF-8 JSON with exactly this schema:

```json
{
  "schemaVersion": 1,
  "authenticationPolicy": "invalidate-authentication",
  "dependencies": [
    {
      "id": "data-protection-key-ring",
      "type": "cryptographic-key-ring",
      "required": true
    }
  ]
}
```

`authenticationPolicy` may be `preserve-authentication`, `invalidate-authentication`, or `null`. Dependency IDs/types are non-secret identifiers only. Unknown fields fail closed. Do not put paths, keys, credentials, cookies, tokens, passwords, action links, provider secrets, or secret values in the manifest.

The normalized manifest is fingerprinted deterministically and the privacy-safe declaration/readiness summary is included in SQLite evidence. Secret contents are neither archived nor printed by this contract. First-install migration, import, interrupted-import recovery, and rollback checking do not accept a recovery manifest in V1.

## Authentication recovery policies

`preserve-authentication` means a future recovery workflow must prove that required cryptographic/protector dependencies remain usable and that retaining historical authentication state is acceptable.

`invalidate-authentication` means a future recovery workflow must prove that sessions and action links from historical state cannot authenticate or mutate accounts after recovery. Merely replacing a key ring is not sufficient evidence because password hashes, security stamps, sessions, token expiry/consumption, and similar state may also exist in the restored database.

Neither policy is considered verified by a database backup alone.

## Pre-traffic invariant

A future restore operation must fail closed and keep the restored application unavailable to normal traffic until all required recovery dependencies and the selected authentication policy have been verified. Restore completion and database integrity must never be treated as equivalent to application recovery readiness.

## Requirements

- **PF-REC-001** — Database backup verification must never imply whole-application recovery readiness.
- **PF-REC-002** — Consumers may declare non-database recovery dependencies without exposing secret values.
- **PF-REC-003** — Required dependencies must be verified before application recovery readiness can pass.
- **PF-REC-004** — Authentication-bearing consumers must select an explicit post-restore authentication policy when they want application recovery readiness.
- **PF-REC-005** — Historical restore must remain unavailable to normal traffic until that policy is verified.
- **PF-REC-006** — Incomplete or failed recovery evidence fails closed.
- **PF-REC-007** — Existing SQLite-only consumers retain current database backup behavior and database-only success semantics.
- **PF-REC-008** — Read-only planning/readiness inspection performs no restore, key manipulation, revocation, rotation, or other destructive action.
- **PF-REC-009** — Dynamic recovery validation uses disposable fixtures and never logs secret material.


## Opt-in generated Auth Kit stopped-container capture adapter (pre-release)

Deployment Kit's internal `auth_recovery_capture.capture_reviewed_stopped_auth_project`
composes a separately reviewed, installed Authentication Kit helper with the
existing strict Linux Docker stopped-container guard. Before any backup
artifact write, it requires:

- exact public Auth Kit component revision and **independently reviewed**
  recovery-helper SHA-256, matching the generated Project's
  `AUTHENTICATION_BASELINE.json` and actual helper bytes;
- exactly reviewed Docker container name, owner/environment labels, immutable
  image digest, restart-disabled *exited* state and private bind-mounted data;
- explicit container Auth Kit SQLite path `<reviewed-data-mount>/auth.sqlite`
  and persistent DataProtection keys path `<reviewed-data-mount>/keys`;
- the Auth Kit helper's existing no-overwrite, quiescence-recheck, SQLite
  integrity and key-ring receipt checks.

This is an **internal, no-CLI** building block, not an operator-ready
scheduled backup or a service stop/start controller. It never stops,
starts or restarts a container, edits shared routing, reads provider
credentials, or reports application recovery readiness. Only the calling
approved Project workflow may establish and release service quiescence;
only disposable application startup and cryptographic/session policy tests
can later qualify application restoration.

This stricter Auth-specific contract does not change the existing
SQLite-only consumers or `PF-REC-001` through `PF-REC-009`.

## Explicit disposable Auth stop/capture/resume (pre-release)

The internal `auth_recovery_lifecycle.capture_with_disposable_service_pause`
function now coordinates the exact stopped-container capture adapter for
**disposable environment only**. It is *not* a Production or scheduled backup
command. The caller must independently approve the exact Docker container,
image digest, owner labels, data mount, public Auth Kit source revision, managed
helper SHA-256, and recovery declaration. An explicit
`authorize_disposable_stop=True` is required before Docker mutation.

Safety sequence:

1. Fail closed on unsupported platform, non-disposable environment, missing
   authorization, stale managed helper, invalid declaration/backup set name,
   data-path overlap, symlinks, unsafe private directories or bad auth mounts;
   do all these checks **before stopping a service**.
2. Acquire a nonblocking, OS-exclusive lock in an owner-private, separate
   directory. Recheck destination collision.
3. Inspect the exact *running*, restart-disabled, labeled Docker container,
   immutable image digest, mounted data and canonical DbPath/key-ring bindings.
4. Stop **only** its exact original container ID using a bounded Docker stop
   request; re-inspect and reject container/ownership/image drift.
5. Capture using the pinned Auth helper plus stopped-container guard, whose
   image/identity is rechecked throughout artifact capture.
6. Regardless of capture success or failure, attempt to resume only the same
   reviewed stopped Docker ID; if already running, verify it is exactly the
   expected original identity. Unknown/new/drifted containers are **never**
   started. Failure to prove resumption yields a manual-recovery-required
   outcome instead of a false backup success.
7. Report independent booleans: backup artifact integrity, resumed Docker
   runtime, application health, traffic readiness, scheduling, alert receipt
   and whole-application restore. **Resumed Docker does not establish health,
   application or session recovery.**

This limited stop/start helper cannot automatically recover from abrupt
host power loss or termination without an independently installed and
reviewed supervisor, which may invoke the journal recovery primitive below. It does not
configure retention deletion, scheduling, notification, backup off-host
replication, real providers, production ingress or a traffic health probe.
It is available for disposable qualification tests, not a general-purpose
operator command. A release-worthy scheduled workflow requires an external
restart fail-safe, verified post-start readiness, durable success/failure
receipts, and independently proven isolated full-application restore.

## Durable interrupted-disposable restart journal (pre-release)

The disposable Auth backup lifecycle now records a single owner-private,
fsync-committed `auth-backup-restart.json` inside its separate lock directory
**before** stopping Docker. The journal contains only an exact original
container ID, immutable image digest, SHA-256 of the reviewed binding, a
canonical backup-set name and contract metadata. It never contains raw
provider environment variables or secrets. A second backup is blocked while
the journal remains, even if the original worker died and released its OS
lock.

An independently invoked
`auth_recovery_lifecycle.recover_interrupted_disposable_auth` can, **with
explicit authorization**, take the same OS lock, compare the complete
independently reviewed disposable Docker identity to the journal, inspect
the current service and start **only** its original exact container ID when
stopped. An unknown/changed owner, name, image, mount, binding, or runtime
ID is never started. If the original is already running, only the valid
journal is cleared. Syncing the private directory before/after journal
creation/deletion protects against ordinary process interruption; an
uncertain journal write fails before any stop.

This is a crash recovery *primitive*, **not yet an installed supervisor**.
A process or host crash still requires a separate, reviewed host service to
invoke it. It neither automatically schedules backup capture nor establishes
application health or traffic readiness. A restarted Docker process may
still fail its HTTP health, authentication/session, provider or normal
traffic tests. The journal is owner-private evidence, not a
cryptographically authenticated receipt against a privileged host attacker.

## Opt-in live Auth DB restore — boundary preflight only (#115)

`auth_live_restore_preflight.inspect_auth_restore_boundary` is an internal,
**read-only** inspection primitive for a future supported single-host restore.
It accepts independently reviewed exact Project/environment, current managed
runtime inventory and Docker inspection, immutable-image evidence, an explicit
external epoch-store identity, and a selected private checkpointed
`auth.sqlite` backup with its expected SHA-256. It refuses non-opted-in
deployments, missing/ambiguous app records, image/owner drift, invalid epoch
mount and environment settings, directory overlap, symlinks, uncheckpointed
SQLite sidecars, changed artifacts, corrupt SQLite and hash mismatches. It
never reads or writes the external epoch database.

This preflight **does not** acquire the shared Auth Kit epoch fence,
mark `restoreInProgress`, verify a trusted restore receipt, stop a container,
mutate a live database, reconcile sessions/passkeys, or release traffic.
Its result explicitly reports `restoreReceiptTrusted=false`,
`authenticationPolicyVerified=false`, and `applicationRecoveryReady=false`.
The expected backup hash establishes observed artifact integrity **only**,
not independent provenance or authorization; existing Auth backup-set
`receipt.json` is unsigned and must not be used as such proof.

Any later live restore implementation must revalidate all evidence under the
Kit's exact app/environment operation lock, then use an **Auth Kit-owned,
accepted versioned** shared-fence/durable-hold/receipt/reconciliation API.
It must commit the durable hold before the first DB mutation, keep all
authentication and passkey routes blocked through reconciliation, and remain
held on process interruption or invalid/missing evidence. The external epoch
store must never be restored, rolled back or replaced. The approval gate for
that missing owner interface is Auth Kit recovery-contract issue #31;
the implementation work item is Deployment Kit issue #115. Resolve both
through their canonical owning repositories; private source locations are
not a public package contract.

This is not a new operator CLI, a supported live restore engine, a change to
the disposable-only PR #97 stop/capture/resume lifecycle, a multi-host
guarantee, or a Production/passkey activation qualification. Non-opted-in
deployments and ordinary SQLite backup behavior remain unchanged.

## Non-scope

Ordinary workstation named-volume SQLite has a separate
[isolated database restore path](SQLITE_ADAPTER.md#ordinary-workstation-named-volumes).
Its same-daemon backup receipt and verified copy do not establish off-host
recovery, application recovery readiness, or Auth/Production recovery. It
cannot restore over an existing volume; validate the restored app separately
in a fresh disposable loopback runtime.

This contract does not implement generic secret archival, provider-specific secret storage, key transport, key rotation, session/token mutation, or a general database/application restore workflow. Those require separate requirements, plan approval, implementation review, and release/adoption gates.


## Reviewed protected Production Auth admission (coordinated recovery scope)

An affected protected Production Auth store must have separately accepted
same-image isolated recovery evidence before ordinary serving or public opening.
Use the existing private reviewed deployment plan and a separate mode-0600
`--production-recovery-review` JSON file with `remote-auth serve`, `resume`,
`public-activate`, or `public-reactivate`. The review binds the accepted
component revision/artifact, exact immutable image/config, policy, selected
Production topology and nonconnector plan projection, distinct isolated
source/destination scope, verified backup inventory, completion and closed
runtime evidence, and separate durable owner acceptance. The review digest is
recorded in the existing owner journal when private serving is established;
public opening and its read-only planning observation must present the same
committed digest. Do not construct a review
from a health probe, a generic readiness flag or unaccepted synthetic evidence.
This is an owner-reviewed input under the established trusted operator boundary,
not a signed or remotely verified attestation.

`observe` and `forward-open` accept the same review file for ordinary
Production serving; an observation without the matching review does not report
serving admission. Closed setup/capture and exact stop/forward-close/removal
remain separate; they neither need nor accept serving authority merely to close.
All existing Production and public-route authorization phrases still apply.
`forward-open --local-port <port>` may bind an alternate workstation loopback
port without changing the reviewed HTTPS origin or its certificate pin. The
receipt keeps that actual port under the same Auth-session lock; browser
mapping must route the reviewed `hostname:port` to `127.0.0.1:<local-port>`
without rewriting the URL, Host or SNI. Use a port-aware local browser proxy;
hosts-file and hostname-only resolver rules do not remap ports. Keep browser
certificate verification enabled and apply the reviewed SPKI pin.
This does not authorize a live restore/failover, Production deployment, passkey
activation, or valuable-data acceptance. The complete application backup set,
compatible rollback and operational backup readiness remain separate obligations.

### Disposable Production public and connector lifecycle qualification

The focused `PF_PRODUCTION_PUBLIC_ONLY=1` SSH fixture exercises Production-class dual authority and recovery-review admission for public activation and GET-only reactivation, followed by closure. Its actual internal-only Docker Compose connector runs the pinned image with a credential-free static probe and a single extra read-only fixture bind. Only the executable, probe bind and corresponding expected Compose bytes are substituted in the embedded test source. The normal unmodified connector admission rejects that probe; separate canonical stopped-create and live-network tests remain required. The fixture exercises actual owner and scope locks, stop/create/attribute/start/commit, exact same-pin observation, local receipt loss and committed successor reconstruction, unchanged provider state and enrolled custody. This is not a real Cloudflare edge connection, registry-image or Production acceptance.

Connector replacement comparison retains the exact per-container fingerprint and independently verified canonical Compose and effective mount inventory. Docker Compose v2.40.3 `buildContainerMountOptions` iterates a map keyed by target before `buildContainerVolumes` appends short bind strings; equivalent order permutations may occur across recreations. Normalize only the ordering of exact short-form read-only binds whose destinations are distinct and disjoint, with no additional Mount API declarations. Refuse changed source, mode, destination, duplicate or overlapping bind and all other fingerprint differences. This does not normalize the generic container fingerprint or permit adoption of an unknown CID.

### Source-review interruption custody

Recovery planning is a logical source/backup observation, but the Auth command acquires writable SQLite/runtime/admin leases. The host now durably fences this observation with the existing owner intent and retained one-shot job mechanism: create stopped, record exact CID and fingerprint, start, verify clean exit, mark closure, remove exact stopped job, re-observe unchanged source/backup and only then clear the transient review intent. The previous committed backup and sequence remain unchanged. Loss before attribution never starts the unknown container; loss after attribution leaves HOLD and allows only existing `recover-stop` with the original exact pending operation and app authority. Stop-only does not remove the job, clear HOLD, repeat review, restore or resume. Unknown identity remains held for explicit disposition. Connector stop-only likewise uses original durable Production custody and both existing authorities despite current topology drift; normal planning/admission still requires current topology.
