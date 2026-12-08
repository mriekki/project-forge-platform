# Optional PWA offline foundation — reference only

For a React/TypeScript + .NET/SQLite Project, use these small examples as a starting point for an approved offline feature. They are inert managed reference files, not installed application code, a new Kit, an authentication provider or a synchronization service. Neither generation nor package update activates them.

## Adopt deliberately

1. Decide which data and operations may be offline, who may read/edit, retention and sign-out behavior, and how conflicts are shown. Start with cached reads; queue edits only when the application supports them. Keep destructive or sensitive operations online unless explicitly designed otherwise.
2. Copy the selected .example files to new app-owned paths (remove the suffix); do not edit the managed reference or overwrite existing code. Integrate with the existing API, database transaction, authorization and app lifecycle. Use your normal build and tests. No default dependencies are added.
3. Use an application-specific IndexedDB database name and a trusted current account + tenant/household scope. Initialize snapshots only from authorized server responses. A new target needs an explicitly authorized revision-zero base; the reference never assumes that an unknown ID may be created.
4. On launch/resume/reconnect, call sync with a sender that sends only the operation envelope to the existing authorized API, with normal session/CSRF protections. Serialize calls per client; bounded retries/backoff and network lifecycle remain app-owned. Treat storage/transport errors visibly, not as successful writes. Keep stable IDs and exact serialized payload on retry. Cross-tab retries are safe only with server transaction/dedup guarantees.
5. Show status and unresolved changes. Capture the revision together with the snapshot displayed when opening an edit or conflict review. Keep the draft and its reviewed revision in app-owned UI state; background refresh must not relabel an existing draft with a newer revision. Pass that captured revision to enqueue or conflict replacement. Both compare it with the scoped cached snapshot inside the same write transaction and reject drift without changing the queue. On `ReviewedRevisionChanged`, retain the draft and original conflict (if any), show the current snapshot, and require a new explicit review before retrying. Never automatically retry using the newest revision. A conflict retains the queue and authoritative snapshot. Explicit discard is a separate deliberate choice; later queued operations with stale bases may conflict again. No generic merge trusts a client-supplied base state.
6. Server obtains current account and scope from authenticated context, never from client input. Before reading target or duplicate outcome, check current target-level access and the specific operation permission; do not return private state on denial. Use a write transaction for authorization, dedup lookup, revision validation, domain validation, mutation and recording outcome. SQLite example requires unique scope/account/operation keys and serialized writes; retain dedup records for the entire supported retry window. Domain-specific permissions, schema, resource limits, conflict rules and data validation remain app-owned. Map outcomes to the TypeScript reply names (camel case), with revision and stateJson for applied/duplicate/conflict. Use deterministic server serialization for a revision, reject reused IDs with different payloads, and never reuse revisions for the same target.
7. Scope switch: invalidate the old UI immediately, cancel/invalidate pending requests and close the old client before exposing a new scope. Guard app render/results against stale scope (including an away-and-back transition; use a new client). The client checks scope around async boundaries; an already-issued request may still reach the server, which must enforce current access. Explicitly decide whether to preserve or purge outstanding edits on sign-out; do not purge them silently. The purge method is scoped and must be called before invalidating the old scope. Before explicit purge, quiesce data fetching, enqueue and replay in all clients/tabs; the reference refuses same-client replay/maintenance overlap and re-reads the queue head between sends, but cannot retract already-sent requests or coordinate other tabs for you. Wait for in-flight server outcomes or reconcile them; do not promise that local erasure undoes a server mutation. IndexedDB is shared-origin storage, not an authorization or encryption boundary; protect against XSS, avoid credentials/secrets, minimize offline data, and do not treat cached data as a backup. Offline revocation cannot be guaranteed while disconnected; only cache data permitted by that risk policy. Storage can be unavailable or evicted; surface the limitation.
8. An optional service worker can cache a versioned public app shell and static resources. Do not cache authenticated API responses or private images in a shared Cache API cache. Use normal HTTPS and browser compatibility guidance; do not rely on background sync while closed.

### Revision-bound integration example

```ts
// Capture together when opening the edit form, not when Save is clicked.
const displayed = await client.readSnapshot(targetId);
if (!displayed) throw new Error('Refresh before editing');
const reviewedRevision = displayed.revision;
// Render displayed.stateJson; retain the app-owned draft until enqueue succeeds.
await client.enqueue(targetId, reviewedRevision, draftJson);

// In the conflict UI, capture the revision of the server snapshot actually shown.
await client.resolveConflict(conflictId, {
  kind: 'replace', reviewedRevision: conflictReviewedRevision, proposedStateJson: reviewedReplacementJson,
});
// Only after explicit user choice to abandon that conflicted edit:
await client.resolveConflict(conflictId, { kind: 'discard' });
```

These are alternative user actions, not a sequence to run automatically. Handle revision-drift refusal by retaining the draft and prompting for re-review; a server update after successful enqueue is handled by normal server conflict detection.

The reference is tested with synthetic IndexedDB and SQLite fixtures in Core CI; this does not establish native browser/device acceptance, production authentication, domain correctness or guaranteed offline retention. Validate your chosen data policy and real integration through normal Project development. Existing Projects may adopt after normal package update; new Projects use the same deliberate app-owned integration. Dedicated Bootstrap selection and automatic scaffolding are deferred.
