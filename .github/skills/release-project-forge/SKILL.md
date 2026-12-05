---
name: release-project-forge
description: Prepare and verify a conventional owner-authorized native Project Forge npm release.
user-invocable: true
disable-model-invocation: true
---

# Release Project Forge

The public Platform repository owns the npm distribution mirror, OIDC publisher, and durable publication receipts. Source owns canonical component behavior and native package assembly. Follow the current [release process](../../../docs/RELEASE_PROCESS.md); this skill does not authorize merge, stable alignment, consumer updates, or Production activity. The separate [ordinary mechanical release integration exception](../../../docs/RELEASE_PROCESS.md#ordinary-mechanical-release-integration) may cover the exact generated mirror, verifier receipt and already-qualified descriptor-only PRs only under the adopted matching canonical policy and actual recorded owner outcome. Do not infer authority from this skill or green CI.

## Determine release need

Default invocation is `/release-project-forge` without a version argument. Resolve the exact published Platform source and validated receipt for npm latest; use historical Actions runs only as a legacy fallback when no receipt exists. Compare accepted mapped component inputs and all shipped Platform payload against that exact published predecessor. Unchanged component revisions alone do not prove that no package release is needed. Choose the next unused advancing SemVer from the accepted compatibility impact; do not reserve a speculative version or select a stale component revision. A release is unnecessary only when both the mapped inputs and shipped Platform payload match the predecessor.

## Prepare an accepted candidate

1. Establish exact current Source and Platform refs, npm latest, and its validated receipt. Compare the candidate against the published package using the existing native assembler and mapped-input planner.
2. Stop if changed mapped inputs lack reviewed component revision identities, CI, or required compatibility evidence. Do not reuse stale revisions or rehearse against a disposable Project.
3. Use a reviewed Platform PR to update the verified distribution mirror and add the privacy-safe `release/native-selections/<version>.json`. Bind the exact version, predecessor receipt digest, and candidate archive SHA-256. Do not add private Source commit/run, issue, or repository identifiers.
4. Require the exact PR head, green post-merge Platform CI, package tests, confidentiality and compatibility checks, and byte-exact archive verification before publication is ready. Do not add per-release AI review or reviewer attestations.

## One owner-authorized publication

After ordinary development acceptance, the repository owner personally dispatches `.github/workflows/npm-publish.yml` on public Platform `main`, supplying the exact selected package `version` and exact current public Platform `source_commit`. This standard `workflow_dispatch` is the single publication authorization.

The workflow must fail closed unless the actor is the repository owner, the event is `workflow_dispatch`, the ref is `main`, and the input commit equals both the workflow run SHA and current public `main`. Before granting OIDC to the isolated publication job, preflight verifies the exact successful Platform CI run, selection and package version, candidate archive digest, predecessor receipt, unused target version, and unchanged npm latest predecessor.

Do not use an issue-based publication request, a private release grant, an additional authorization record, a protected-configuration change, a second administrator, or a long-lived npm token.

Use the default `mode=publish` for the one authorized publication. If publishing succeeded but verification or receipt creation failed, never publish again: dispatch `mode=verify` from current public `main` with the exact same version, the original publication's source commit, original successful publisher run ID, and signed Sigstore transparency-log URL. Recovery checks the original commit's immutable selection, mirror and CI, requires the exact package to remain npm latest, and verifies the original run, registry bytes and signed provenance. It creates the receipt from that original commit and has no publishing step or OIDC permission in its verifier job.

## Verify and record

Verify that registry package bytes, shasum and integrity match the selected candidate; verify signed npm provenance and a neutral `npx` smoke check. Create a strict v3 receipt containing only public publication facts and public component revisions. Keep v1/v2 receipt bytes unchanged and readable. Integrate the generated receipt through the ordinary receipt-only PR; this records the verified publication and is not another authorization. Use the bounded mechanical exception only with exact verifier artifact and recorded owner scope; otherwise use the normal PR gate.

If publication may have succeeded but verification is incomplete, inspect the exact registry package and original run, then use the bounded verification-only dispatch above. Keep stable package pointers, Control Plane policy, consumers, and Production workloads unchanged unless separately authorized.

After verification, report package publication separately from stable alignment. If the public stable package pointer needs to advance, follow the existing contract-alignment and qualification gates in the release process; do not imply that publication or receipt integration authorizes that change. Existing consumers update separately through `/project-forge-update`.
