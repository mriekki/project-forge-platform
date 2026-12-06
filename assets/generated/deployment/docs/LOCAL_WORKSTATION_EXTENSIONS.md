# Optional workstation loopback endpoints and runtime material

The local Deployment Kit supports **opt-in** additional IPv4 loopback TCP mappings and
external read-only runtime-material directories. This is workstation-container
functionality, not a remote/Production ingress feature.

## Deploy interface

The existing primary `--host-port` / `--runtime-port` mapping and HTTP diagnostic
health check are unchanged. An application may add at most eight additional
mappings with repeated `--additional-port HOST_PORT:RUNTIME_PORT`. Every host port
and every container port must be unique, and every host address is fixed to
`127.0.0.1`. The option never accepts a public address or UDP.

Use repeated `--read-only-mount SOURCE::TARGET` for external directories.
For example, for app slug `example` in environment `demo`:

```text
SOURCE: <config_root>/local-materials/example/demo/tls
TARGET: /run/project-forge/material/tls
```

`config_root` is the existing Deployment Kit workstation configuration root.
The Project's setup owns creating and granting the source directory; the Kit
will not create it. Its files must remain outside repositories, build contexts,
application persistence and backup sets. The Kit refuses symlinks anywhere in
the source path or recursively inside the source. It rejects unsafe target
paths, duplicate/overlapping mount sources or targets, and overlapping managed
persistence targets. Directories must contain only ordinary files/directories.

Material is mounted read-only and validated using an isolated disposable
container with the application's numeric `--run-as` identity. The optional
mount feature currently requires an immutable runtime image with `/bin/sh` for
the non-mutating permission probe. If that is unavailable, deployment fails
before replacing an existing container; there is no weaker host-only fallback.
The probe uses `--network none` and `--read-only`, never executes the
application or modifies material, and does not read certificate contents into
Deployment Kit state.

## Review, compatibility and readiness

Absent optional settings do not add spec fields and preserve existing SHA-256
specification hashes and version-one state. Extended configurations use
version-two persisted state. Inventory reads both formats and never rewrites
them. Extended plans contain non-secret source metadata snapshots; detectable
changes between plan and apply require fresh review. Metadata cannot guarantee
detection of all in-place content changes or prevent all filesystem races.

Actual Docker TCP publishing and mounts must match the saved configuration;
unexpected public bindings, missing bindings, changed mount sources, or
unexpected mounts are configuration drift. Preflight checks precede container
replacement. Docker bind races and other late failures are explicit; the Kit
does **not** automatically roll back. Managed SQLite and external material
are never deleted as a result of those failures.

`httpHealthy` remains the existing **HTTP diagnostic** check on the primary
port. It does not prove TLS readiness, certificate identity, authenticated
gateway authority, or application login functionality. Projects opting into
TLS must verify their own authenticated transport and functional readiness.

The additional endpoints are loopback-only. They do not provide phone/device
LAN connectivity or authorize changes to Production ingress. The Kit does not
generate certificates, install trust roots, rotate keys, manage gateway
processes, or migrate application data.

## Opt-in local Auth HTTPS ingress (WSL2)

The Deployment Kit has one narrow exception to the boundary above: an
opt-in local HTTPS runtime for one Auth Kit application on WSL2 Ubuntu using
the Docker Desktop `default` context. It reserves `127.0.0.1:443` and the
exact public origin `https://localhost`; it does not change the Auth Kit's
exact-origin or exact physical Caddy-peer checks. Native Linux/macOS trust
automation, multiple simultaneous Auth apps on this origin, alternate ports,
shared Caddy, LAN access and Production ingress are unsupported.

Use the materialized Deployment CLI and the exact Project-owned immutable
application image:

```sh
python tools/project-forge-deployment/project-forge-deploy.py local https status \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug>

python tools/project-forge-deployment/project-forge-deploy.py local https plan \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug> \
  --image sha256:<64-hex-image-id> \
  --env ProjectForge__Authentication__Google__ClientId=<project-client-id> \
  --env ProjectForge__Authentication__Google__ClientSecretFile=/run/secrets/pf-google-client-secret \
  --read-only-mount <protected-host-file>::/run/secrets/pf-google-client-secret
```

`plan` is read-only. `apply` accepts the same application arguments, displays
the current plan, and requires the separate `[LOCAL HTTPS AUTH DEPLOY]`
confirmation. The runtime starts Caddy on a dedicated ingress bridge before
joining its private app bridge, adds the Auth app to that private bridge and
an app-only egress bridge, publishes only loopback 443, and never publishes
the app port. Docker identities, exact memberships, inspected Caddy peer,
mounted config/CA volumes and the exported public CA identity are verified
before reporting readiness. The app runs as UID/GID `1654:1654`; `/api/auth/me`
must respond over TLS with the exported CA. No OS trust change is part of
plan or apply.

The Google secret stays in a Project-owned protected file outside the
repository and is mounted as exactly `/run/secrets/pf-google-client-secret`
with read-only Docker file bind. Do not pass secret bytes through `--env`,
shell history, logs, chat or GitHub. The Project owner remains responsible
for its Google client and exact `https://localhost/signin-pf-google` callback;
the Kit never creates or edits provider configuration.

On WSL2, an owner-only file is not readable by the non-root container. After
creating the secret privately under
`~/.project-forge/local-materials/<slug>/<environment>/` (or the same path
under `PROJECT_FORGE_HOME`), grant the app UID read access without making the
file world-readable:

```sh
chmod 600 <protected-host-file>
setfacl -m g::---,u:1654:r--,m::r-- <protected-host-file>
```

Keep the parent directories private. The runtime checks access before applying
the plan; if `setfacl` is unavailable, install the workstation's ACL tooling
before retrying rather than broadening file permissions. Some Docker Desktop
bind-mount configurations do not propagate named-user ACLs into containers.
If the preflight still fails, use a Project-owner-approved private file
ownership or group-access arrangement that the container can actually read;
do not make the secret world-readable.

Explicit SQLite initialization is opt-in and separate from HTTPS deployment:

```sh
python tools/project-forge-deployment/project-forge-deploy.py local https init-plan \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug> \
  --image sha256:<64-hex-image-id> \
  --maintenance-contract <reviewed-project-owned-contract.json>

python tools/project-forge-deployment/project-forge-deploy.py local https init-apply \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug> \
  --image sha256:<64-hex-image-id> \
  --maintenance-contract <reviewed-project-owned-contract.json> \
  --plan-sha256 <reviewed-init-plan-sha256>

python tools/project-forge-deployment/project-forge-deploy.py local https init-check \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug> \
  --image sha256:<64-hex-image-id> \
  --maintenance-contract <reviewed-project-owned-contract.json>
```

`init-plan` is read-only. `init-check` uses a temporary read-only volume mount
and records its operation in the local lifecycle state; it does not modify
the database or key files. `init-apply` requires the separate
`[LOCAL HTTPS AUTH INITIALIZE]` confirmation and binds the exact image ID,
named volume identity, Docker engine and reviewed maintenance contract digest.
Supply the `planSha256` from the reviewed `init-plan`; a changed plan requires
fresh review and confirmation. Initialization requires Docker's default
connection without `DOCKER_HOST`, `DOCKER_CONTEXT`, `DOCKER_CONFIG`,
`DOCKER_TLS_VERIFY`, `DOCKER_CERT_PATH` or `DOCKER_API_VERSION` overrides.
It never runs in ordinary HTTPS plan/apply/resume or `/run`. It refuses repeat
initialization, existing unverified data, changed volumes/images, concurrent
runtime writers and interrupted or stale plans. After a provably completed
initialization, `init-reconcile` with the same image and contract can inspect
and remove an exact interrupted maintenance container, then repeat only the
read-only compatibility check under separate recovery confirmation. If
the volume was created but the response was lost before any maintenance
operation began, reconciliation may report `fresh-owned`. Review a new
`init-plan` and confirm its digest before initialization; the fresh-volume
preparation still refuses a nonempty volume. If initialization completion or
container cleanup cannot be proved, preserve the volume for
Project-owned repair; do not retry initialization. The Project-owned contract
contains `contractVersion: 1`, a fixed `entrypoint`, `firstInstallArgs` and
`compatibilityArgs` arrays, a `databaseFile` basename, `keysPath: "/data/keys"`,
and `imageEnvironment`: the reviewed, exact non-secret `NAME=value` entries
already baked into the image. Do not include secrets, shell commands, or
provider/admin inputs. The compatibility command must genuinely read SQLite
including any uncheckpointed WAL without creating or changing sidecars.
The existing pinned Caddy image must already be available locally for
fresh-volume preparation and key metadata inspection; the Kit does not
pull it during initialization. Maintenance
containers use no network, non-root UID/GID 1654:1654, a read-only rootfs and
the exact `/data` named volume. Existing data, sidecars, Data Protection keys
and recovery markers are preserved and must not be reset or copied by the Kit.
Opted-in Projects add `--require-persistence-initialization` to normal HTTPS
`plan` and `apply`, and supply the reviewed deployment plan's `planSha256` as
`--plan-sha256` to `apply`. Ordinary runtime startup refuses until the exact
verified initialization handoff is present. Resume also requires continuity of
previously observed Data Protection key metadata; if continuity cannot be
proved, preserve the volume and seek Project-owned recovery.
The opt-in lifecycle uses a newer persistence-state schema. Rolling back the
package does not authorize an older runtime to read or rewrite that state;
preserve the volume and use a separately reviewed recovery procedure if the
older tool refuses it.

### Protected capture and enrollment

An opt-in `contractVersion: 2` adds `clientId`, `captureArgs`, `confirmArgs`,
and `serveArgs` to the explicit initialization contract. `databaseFile`
must be `project.sqlite`. The same exact image and fixed executable provide
all five distinct commands. The Kit supplies the checkout-scoped store ID,
non-secret OIDC client binding, exact localhost origin, `/data/keys`, and
`/auth-control/keyring.proof`. Data and control use separately owned named
volumes, distinct from legacy storage. Do not put secrets in image
environment values or the maintenance contract.

1. Review and apply `local https init-plan` / `init-apply` with the v2
   contract. This prepares capture, not normal serving.
2. Review and apply `local https plan` / `apply --enrollment-phase capture`
   using the existing exact Caddy configuration and secret-file mount. A
   strict HTTPS 200 from `/health` means capture is live, not enrolled.
   The Project's trusted operator interaction returns the opaque capture ID.
3. Review `local https enroll-plan --capture-id <id>`, then run
   `enroll-apply --capture-id <id> --plan-sha256 <digest>` in the local
   terminal. The Kit verifies and stops the exact capture container before
   running `confirmArgs` with the ID appended in a networkless job. The
   Project command handles the Auth approval. `compatibilityArgs` must call
   Auth's secret-free enrolled setup verifier with both volumes read-only.
4. Review and apply `local https plan` / `apply --enrollment-phase serve`.
   This rechecks compatibility and replaces only the stopped app, preserving
   Caddy, its CA, and both volumes. The control mount is read-only in normal
   serving.

An interrupted enrollment does not count as ready even if the database
committed. `local https recover` previews exact stop-only recovery; apply
with its `--plan-sha256` and confirmation. It never promotes readiness,
replays enrollment, or deletes state. Preserve ambiguous resources for
operator review. This does not qualify restore, migration, or older-image
rollback onto the protected store.

### Stop, maintain, and resume enrolled serving

Use `local https stop-plan` with the same owner, environment, and app slug,
then `stop-apply` with `--plan-sha256 <reviewed-digest>` and the
`[LOCAL HTTPS AUTH STOP]` confirmation. This stops only the exact serving
app. Caddy keeps listening, but the app is offline. The same app container,
image, CA, networks, and data and control volumes remain in place. A manual
Docker stop does not grant stopped custody.

While `local https status` reports `enrolled-stopped`, use
`local https maintenance-plan --capability <reviewed-project-capability.json>`,
then `maintenance-apply` with the same capability file,
`--plan-sha256 <reviewed-digest>`, and `[LOCAL HTTPS AUTH MAINTENANCE]`.
Use the same identity flags on both commands. The JSON declares one operation:

```json
{
  "contractVersion": 1,
  "enrollmentContractSha256": "<enrollment contract digest shown by stop-plan>",
  "image": "sha256:<exact enrolled image ID>",
  "entrypoint": "/usr/bin/dotnet",
  "operation": "household-bootstrap",
  "args": ["/app/ProjectForgeAuth.Api.dll", "local-household-bootstrap"]
}
```

The executable and argument prefix must match the enrolled serving command;
only the final command selector changes. Review the Project implementation
of the selected command in that exact image. The Kit does not install commands
or substitute images. Household bootstrap requires a terminal for the
Project's separate operator approval and must acquire the Auth maintenance
lease and validate the enrolled policy before writing. Do not put identities,
secrets, or provider credentials in the capability file.

For a policy-aware backup, select `policy-backup` with the final argument
`local-backup` and add `"backupVolume": "<exact volume name>"`. The Project
must acquire the Auth maintenance lease, use its enrolled application policy,
and verify the copied data with the policy-aware backup API (`rotate: false`).
Pre-provision a distinct local Docker named volume with no driver options and
root owned by UID/GID `1654:1654` with mode `0700`. The Kit mounts it only for
backup at `/auth-backup`, sets `ProjectForge__Authentication__LocalBackupRoot`
to that path, and never creates or deletes it. Under the
`com.mriekki.project-forge.local-https-auth` label prefix, supply exactly
`.owner-repo`, `.app-slug`, `.environment`, `.placement=workstation`,
`.component=auth-backup`, and `.workspace`. The workspace value is the SHA-256
of the UTF-8 absolute Git checkout root path with no trailing newline. No
other container may have the backup volume attached. Keep the backup private;
this operation does not qualify restore.

Resume through the existing `local https plan` and digest-bound `apply`
with the exact original `--enrollment-phase serve` specification. The Kit
checks continuity, reruns compatibility, and starts the same app without
repairing Caddy or changing mounts. These operations share one lock and
journal. An interrupted operation blocks maintenance and resume. Use
`local https recover` only for exact stop-only containment, then reconcile
with the Project owner. Recovery does not assume that an interrupted write
failed, retry it, remove data, or promote readiness. Do not bypass the
journal with older tools or Docker commands. The lock does not protect
against out-of-band actions by Docker administrators.

Trust operations are deliberately separate:

```sh
python tools/project-forge-deployment/project-forge-deploy.py local https trust-status \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug>
python tools/project-forge-deployment/project-forge-deploy.py local https trust-install \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug>
```

Trust install requires the exact recorded public root and the distinct
`[LOCAL HTTPS AUTH TRUST WRITE]` confirmation. It writes only the exact
thumbprint to Windows CurrentUser Root. Removal likewise requires the
`[LOCAL HTTPS AUTH TRUST REMOVE]` confirmation and the exact recorded
thumbprint; it never removes other roots. Runtime removal is a third
confirmation-gated action. It removes only the owned Caddy containers,
networks, and Caddy CA/config volumes, preserving the app data volume. Remove
the Windows trust root separately before runtime removal.

Trust status takes the lifecycle locks before inspecting Windows; it may create
lock files but does not change certificates or lifecycle state. If another
operation holds a lock, it reports `in-progress` rather than a stale result.
For trust write commands with `--json`, the preview and confirmation prompt go
to stderr and the result is one JSON document on stdout.

If trust status reports `installing`, `removing`, or `ownership-unknown`, do not retry an
import or use runtime `recover`: the earlier Windows import may still be
running, and a present root does not prove Project ownership. Status reports
the exact thumbprint, SHA-256, Windows user SID, store presence and ownership
separately. Confirm independently that the displayed Windows account is the
one that initiated the earlier trust operation; do not bind another account.

For an interrupted operation, use the displayed exact values:

```sh
python tools/project-forge-deployment/project-forge-deploy.py local https trust-reconcile \
  --owner-repo <owner/repository> --environment <environment> --app-slug <slug> \
  --action absent --thumbprint <reported-thumbprint> --windows-sid <confirmed-windows-sid>
```

Reconciliation requires `[LOCAL HTTPS AUTH TRUST RECONCILE]`. It clears an
absent entry only when a completed import result was durably recorded and the
exact Windows process has ended. If the operation predates process tracking,
its completion was not recorded, or its liveness is uncertain, use the same
command with `--action checkpoint`, then **restart
Windows** (not only WSL). After restarting, verify the same Windows account
and exact trust status, then run `--action absent` if the entry is still
absent. A new `trust-install` remains a separate
`[LOCAL HTTPS AUTH TRUST WRITE]` decision. Neither action initializes or
removes the application database, runtime or keys.

If the exact entry is present after an interrupted import, its ownership is
unknown. `--action keep-unowned` preserves it without claiming ownership;
`--action remove-uncertain` requires the distinct
`[LOCAL HTTPS AUTH UNCERTAIN TRUST REMOVE]` confirmation and removes only the
verified exact entry. Legacy `project` ownership without a recorded Windows
user is not enough to remove a root: independently establish the original
account and use `--action bind-project` before a separate `trust-remove`.
An interrupted removal follows the same checkpoint and restart rules. Once the
prior process is proven finished, use `--action absent` if the root is absent.
If it remains present and was previously project-owned, `--action
restore-project` preserves that ownership without changing Windows trust; a
later removal still needs its separate confirmation.
If user, CA identity or prior operation liveness cannot be established,
preserve the state and root and stop for manual investigation.

Port conflicts, unsupported hosts, missing/changed material, stale CA
identity, or Docker drift are blockers. Do not select HTTP, a different port,
another Docker context, or another trust store as a fallback. Resolve the
reported condition and obtain a fresh plan.

After an interrupted apply, use the confirmation-gated `local https recover`
command before planning again. Recovery removes only verified partial
resources, preserves an exact recorded app-data volume if one exists, and
requires the recorded CA root to be absent from Windows trust before removing
its Caddy volume. Ambiguous identities or a changed Docker engine block recovery.

## Verification

Unit coverage: `PYTHONPATH=src python -m unittest tests.test_local_extensions
tests.test_local_spec tests.test_local_runtime tests.test_local_cli -v`.
Canonical CI uses Python 3.11, compileall, and full unittest discovery.
On an explicitly selected WSL2 workstation with Docker Desktop and .NET 10,
the real Deployment Kit HTTPS lifecycle test can be run with:

```sh
PF_LOCAL_HTTPS_AUTH_DOCKER_CI=1 PYTHONPATH=src \
  python -m unittest discover -s tests -p 'test_disposable_local_https_auth.py' -v
```

It builds a disposable fake Auth endpoint with a fake secret file, exercises
failure/recovery, plan/apply/status, resume and removal, verifies that trust remains uninstalled,
then removes only its UUID-scoped test resources. It does not configure or
contact an OAuth provider. The separate Authentication candidate integration
test exercises the actual Auth Kit middleware behind Docker/Caddy.
Integration acceptance additionally requires disposable Docker fixture proof
of actual bound addresses, read-only denial, non-root readability, source
drift and failed-preflight retention, as well as consumer-owned authenticated
TLS tests. Do not use developer SQLite or real credentials for these tests.
