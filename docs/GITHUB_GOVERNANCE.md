# Project Forge Platform GitHub Governance

This document records the intended GitHub administration policy for the public Project Forge Platform trust roots. Repository files can define and test the workflow side of these controls; repository rulesets and protected settings remain GitHub Settings configuration and must be verified from live repository evidence.

## `main` protection

Configure one active repository ruleset targeting `main` with these minimum rules:

- block branch deletion;
- block non-fast-forward updates / force pushes;
- require changes to land through a pull request;
- require the stable `CI / required` check before merge;
- preserve explicit bounded release authorization for consequential release work;
- use no bypass actor by default.

If a bypass later becomes necessary, document the exact actor and reason before enabling it. Do not grant blanket administrator or GitHub Actions bypass merely for convenience.

`Public ChatGPT Contract Alignment` is intentionally not a required pre-merge check while it remains a post-merge / post-publish workflow. If it is ever made required, first add a pull-request check that evaluates the proposed descriptor state rather than `main`.

## Workflow supply-chain and runtime coverage

External actions used by Platform workflows must be pinned to exact immutable commit SHAs. CI enforces this across `.github/workflows` so a floating action tag cannot be introduced silently.

The public package advertises Node `>=20`. Routine Platform CI exercises Node 20, 22, and 24 on Ubuntu only, with the stable aggregate `required` job remaining the branch-ruleset gate. The Linux-first policy and narrow native-host exceptions are documented in [`CI_EXECUTION_POLICY.md`](CI_EXECUTION_POLICY.md).

## Stable Platform Health

`.github/workflows/stable-platform-health.yml` runs daily and can also be dispatched manually. It is a read-mostly live canary for the stable public surface and must not publish packages, generate Projects, update consumers, or perform application deployment.

The health audit verifies:

- repository tests and local public-contract/package alignment;
- the live canonical `chatgpt/current.json` matches checked-out `main`;
- every live immutable contract document still matches its SHA-256 pin;
- the public invitation policy remains reachable and valid;
- the exact stable npm package/version selected by the descriptor remains visible;
- that exact package executes successfully from a neutral directory.

If the audit fails, the workflow opens or updates one issue titled `[project-forge-health] Stable platform audit failing`. A later successful health run closes the managed incident automatically. The issue is an alert/recovery surface only; it does not authorize package publication, contract advancement, consumer updates, Project generation, or Production changes.

## Ordinary release integration

For this single-owner platform, use conventional GitHub PR and npm controls, focused deterministic evidence and practical recovery. Add security controls only for concrete material risks worth their cost. The narrow [ordinary mechanical release integration](RELEASE_PROCESS.md#ordinary-mechanical-release-integration) exception covers exactly verified mirror, receipt-only and explicitly scoped, already-qualified packageVersion-only stable PRs after the coordinated owner policy is active. It is not blanket merge permission or a ruleset change. Retain ordinary implementation review, protected controls, exact CI and PR-only integration; no bypass or new credentials. Publication authorization is separate and unchanged.

## npm publication authorization

After normal development acceptance, the repository owner personally starts `.github/workflows/npm-publish.yml` with `workflow_dispatch` on public Platform `main`, supplying the exact selected package version and exact Platform commit. This is the single publication authorization. The workflow fails closed unless the actor is the repository owner and the input commit matches the dispatch run SHA and current `main`; preflight also verifies exact successful Platform CI, the immutable selection and predecessor receipt, candidate archive bytes, registry absence, and unchanged npm latest predecessor before the isolated OIDC job can publish.

The workflow does not use a new-publication issue, a second GitHub Environment reviewer, a per-release reviewer attestation, a private-source checkout credential, or a protected-configuration change. Issue-triggered jobs remain limited to verification-only recovery of historical publications; standard `workflow_dispatch` also offers a nonpublishing `mode=verify` recovery for a prior successful OIDC publish, bound to its original source commit, run, immutable selection, exact registry bytes, and signed provenance. The verifier has no OIDC permission and cannot republish. Publication does not authorize unrelated merges, stable alignment, consumer updates, Project generation, or Production deployment.

After publication, the workflow compares the registry tarball bytes, integrity and shasum with the selected candidate, verifies npm signatures/provenance and performs a neutral `npx` smoke check. It creates a privacy-safe v3 receipt artifact with public Platform and component facts. New receipts omit private Source commit, qualification-event, Source workflow/run, and issue identifiers. Existing v1/v2 receipts remain readable and unchanged; receipt integration is not a second publication authorization.

## Acceptance evidence for issue #80

Retain the historical hardening evidence that:

1. the `main` ruleset is active and targets `main`;
2. force pushes and branch deletion are blocked;
3. pull requests are required and `CI / required` is enforced;
4. a normal direct human push to `main` is refused while an authorized PR merge succeeds;
5. npm Trusted Publishing is limited to `mriekki/project-forge-platform/.github/workflows/npm-publish.yml`;
6. publication is bounded to an exact version/source tuple and independently verifies current `main` plus post-merge CI;
7. no npm package is published merely to prove a governance control.
