# Retired native successor one-use publication protocol

**Historical reference only.** This protocol is retired for new npm publications. Follow the conventional owner-authorized workflow in [the current release process](./RELEASE_PROCESS.md). Preserve this document and its related historical selections, runs, and receipts for audit and interpretation; do not create new authorization issues or selections under this protocol. The existing verification-only recovery behavior remains available where the current workflow explicitly supports it.

The retired protocol required that the owner first create a dedicated
non-triggering authorization issue for one reviewed version, exact source
commit, manifest/candidate digest and admission run/attempt. Its immutable
issue ID and issue number are included in the reviewed release selection.
Exactly one selection commit per version is allowed; the actual publication
issue binds its SHA-256 and exact current public main. No new owner issue is
permitted to reuse an authorization. The separate claim job, without OIDC,
rereads the open authorization and complete comment inventory, writes a
durable consumption record, closes the issue and independently rereads the
marker before preflight. Workflow-wide concurrency serializes claims.
Any ambiguity consumes or holds the selection; never rerun publication,
reopen or replace an authorization, rotate selection for the same version,
or issue a second publication request to resolve a failure. Publisher
permits first-attempt execution only and rechecks exact registry absence
and previous latest. Previous native/legacy jobs retain verification-only
paths without OIDC grants. Existing trusted workflow identity is retained.

Keep source and public main frozen from admission through publication and
receipt verification. If the npm command may have succeeded, verify the
registry artifact, signed provenance and historical job/run against the
exact immutable selection. Use verification-only when the original completed
publish step/marker and exact publishing commit can be verified. If registry
state is uncertain, original step or marker is absent, or main advanced,
**HOLD**. No automated republish or replacement authorization. Require
separate independently reviewed operator reconciliation of actual registry
bytes and signed attestation/run and a reviewed verification-only recovery.
Do not fabricate receipt or alignment facts.

## Historical owner-start contract (retired)

An authenticated owner may supply the exact native package grant upfront under
the reviewed Source operator contract. The private grant must pin the version,
source and tree, public base, verified predecessor, manifest and archive
digests, scope, and expiry. It is not the public authorization issue and must
not be copied there. Only after independent admission matches every granted
input may the operator create the existing exact public authorization issue on
the owner's behalf. A bare invocation, generic previous approval, unavailable
grant, changed candidate, or admission alone is not authority.

An unchanged grant covering the release-generated mirror and selection permits
exact merge/finalize after independent review of the actual diff, exact head
and base, and required green checks. It does not cover unrelated edits, a trust
write, or changed scope. Review the matching runnable selection/policy pair
and exact mirror together. Required CI retains historical 4.36.7 parity and,
for fresh versions, repacks the mirror against the immutable version's selected
archive SHA-256 and exact predecessor receipt. Post-merge CI and all existing
publisher checks still apply.

Once registry bytes, signed provenance and smoke verification pass, an
unchanged package grant may likewise finalize an independently reviewed,
receipt-only PR after required green checks. Its only change may be the
verified new durable receipt. This does not advance stable. Report the package
as verified and stable as pending; monitor drift is expected, not suppressed.
Workstation, advertised profile, and Control Plane evidence and the applicable
stable merge and protected policy gates remain required for alignment. None
of these steps creates a Project or deploys to Production.

## Runnable reference trust binding

The runnable-reference route uses the v2 request/review protocol with a
strict v3 binding payload. The binding requires a typed
`github-issue-comment-owner-attestation` record, distinct from `reviewId`,
which remains the historical pull-request review ID. The typed record binds
the source issue/comment identity, author, exact UTF-8 body SHA-256, READY
disposition, reviewed head/tree, and the historical review state/head. It does
not claim the issue comment is itself a pull-request review or authenticate
the reviewer-agent identity.

The validators enforce schema, equality and digest binding only; they do not
fetch GitHub comments or authenticate those resources. Before changing the
protected review policy, an independent reviewer must retrieve the exact
comment through authenticated GitHub API and verify repository/issue/comment
IDs, author, unchanged body bytes (UTF-8 SHA-256, with no added newline), the
final head/tree relationship, and the historical pull-request review. If the
comment is edited, deleted or superseded before activation, hold. Preserve an
activated evidence snapshot immutably; later invalidation requires a new
reviewed binding and separate protected-policy approval. No runtime fallback
or automatic migration from older binding payloads is allowed. Existing
non-runnable and immutable historical verification paths remain distinct.
