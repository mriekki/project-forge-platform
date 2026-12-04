# Native successor one-use publication and recovery

Default-off pending independent review. The owner first creates a dedicated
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
