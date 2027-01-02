# Project Authentication Reference

**Status:** reusable reference implementation, not a blanket Production
qualification. Each Project owns its accounts, Auth database, Data Protection
keys, Google OAuth client, email sender and access policy. Household Registry
membership never grants application access.

## Application-owned configuration

Use the Project's protected configuration mechanism. Never commit secrets,
database files, key material, identities or invitation tokens.

- `ProjectForge:Authentication:DbPath` — private, per-Project SQLite file.
- `ProjectForge:Authentication:DataProtectionKeysPath` — persistent private
  key directory for OIDC state and cookies.
- `ProjectForge:Authentication:Google:ClientId` and
  `ProjectForge:Authentication:Google:ClientSecret` (or
  `:ClientSecretFile`, never both) — Project-owned Google OIDC client.
- `ProjectForge:Authentication:PublicOrigin` — exact public HTTPS origin.
- `ProjectForge:Authentication:TrustedProxyIp` — exact reviewed proxy peer.
- Optional `ProjectForge:Authentication:Resend:ApiKey` (or `:ApiKeyFile`,
  never both) and `:From` — configured together for Project-owned invitation
  delivery.

The callback is
`https://<approved-public-origin>/signin-pf-google`. The application accepts
forwarded authority only from its exact trusted physical peer and enforces
the configured HTTPS origin before authentication or endpoint handling.
Follow the current Deployment Kit guidance for Project-owned ingress; the
Authentication Kit does not manage a gateway, host, container lifecycle or
local/remote deployment.

Configuration containing retired `Local*`, `Remote*`, `Recovery*`, or
`Recovered*` segments beneath `ProjectForge:Authentication:` is rejected
before Auth initialization. Existing protected, legacy or foreign store
markers are refused rather than converted, initialized or restored.

## First administrator

Provision the intended per-Project database and use an explicitly reviewed
Google issuer/subject and verified email to bootstrap its first administrator.
The sample's `admin-init` action is offline and creates no public enrollment
route. Repeated bootstrap is refused. Never infer application administrator
status from Registry or household membership.

## Invitations and application-owned membership

A verified administrator session can create a one-time invitation for a
Google email address. Sign-in validates the exact Google issuer, immutable
subject and verified email. Email-only account linking is not allowed.
Sessions are opaque server-side tokens; invitation tokens are not stored in
the Registry or placed in URLs. A Project-owned Resend sender is optional.

An application that needs atomic membership admission may pass a
`ProjectInvitationParticipant` to `AddProjectForgeProjectAuth` or use the
matching `RedeemInvitation` overload. The synchronous trusted callback writes
only application-owned tables on the supplied SQLite connection and
transaction. It must not commit, roll back, dispose or retain borrowed
handles, open another database, perform external effects or run asynchronous
work. Provision application schema explicitly before use.

The application must enforce its own current membership on protected routes;
a Project Auth session alone is not household or application membership.

## Regular application-policy enrollment

Use a stable, trusted per-Project binding GUID and positive policy version.
Provision an Auth v1 database, bootstrap the intended administrator and enroll
the application schema while the store is offline and before serving or
creating invitations and sessions:

```csharp
ProjectAuthStore.EnrollApplicationPolicy(
    databasePath, policy, expectedIssuer, expectedAdministratorSubject,
    provisionApplicationSchema);
```

The schema provisioner creates only application-owned tables on the supplied
transaction. Auth commits the application schema and matching policy marker
atomically; failure rolls back the enrollment.

For regular enrolled stores, use
`AddProjectForgeProjectAuthWithApplicationPolicy` or open an existing store
with `ProjectAuthStore.OpenExistingApplicationPolicy(path, policy)`. The
legacy `OpenWithApplicationPolicy(path, policy)` entrypoint remains for
regular stores. Its optional local identity argument is retired and any
non-null value is refused.

Projects that own their Data Protection ring and explicitly provisioned
passkeys use `AddProjectForgeAppOwnedAuth` with the exact enrolled policy and
a stable application name. It verifies the existing ring and passkey schema;
it does not create, chmod, rotate or reinitialize application key files at
startup. The runtime checks the enrolled binding during protected mutations.
An unknown, partial or mismatched policy marker is a refusal, not an upgrade
path.

## Offline restore invalidation

Restore only a separately staged, verified copy while it is private and
offline. The application must verify the backup and exact Project instance;
the Auth method does not prove offline custody or admit a copy to serving.

Call `ProjectAuthStore.InvalidateRestoredRegularStore` with the exact regular
policy and a trusted `ProjectRecoveryInvalidationParticipant`. Auth performs
a read-only preflight before opening the copy for mutation, then in one
transaction revokes active sessions and terminates unused invitations. When
the complete supported passkey schema exists, it also clears credentials,
ceremonies, user handles and recent Google step-up evidence. Google identity
bindings remain so users can sign in and register again.

The application participant reconciles its own invitation/action state and
records the app's new restore generation on the borrowed transaction. It may
perform only synchronous application-owned DML; it must not alter Auth
records or schema or control the transaction. Any refusal or failure rolls
back both owners' changes. Resume only the exact staged copy whose commit
the application has verified; otherwise discard it and restage the verified
backup. A separate restore receives a new restore ID.

`ProjectAuthStore.Backup` backs up the Auth SQLite database without
overwriting an existing destination. The application separately preserves
its Data Protection key ring and any application-owned state according to
its own backup policy. Neither backup nor restore implies Production
readiness.

## Passkeys

Passkeys are opt-in and are not enabled by default. Initialize them explicitly
offline on an enrolled regular store with `InitializeRegularPasskeys`, then
use `AddProjectForgeAppOwnedAuth` with the matching application policy,
application-owned key ring and exact relying-party host. Google sign-in
remains available. See [passkey support status](PASSKEY_SUPPORT.json) for the
current qualification state.

On regular restore, the supported passkey schema is cleared transactionally
with other restored credentials. Partial, unknown or protected passkey/store
state is refused.

## Disposable F5 / dev-loopback

The sample's explicit `dev-loopback` command and named VS Code launch profile
support synthetic UI and breakpoint work:

```sh
ASPNETCORE_ENVIRONMENT=Development dotnet run \
  --project kits/authentication/samples/ProjectForgeAuth.Api -- dev-loopback
```

This mode uses a private disposable database, synthetic personas and an
ephemeral loopback HTTPS listener. It does not exercise Google, public
ingress or Production behavior. Its exact ephemeral identity marker is
accepted only by the internal dev-loopback implementation; regular store
construction, initialization, backup and restore reject it. It is not a
generated-Project deployment or recovery workflow.
