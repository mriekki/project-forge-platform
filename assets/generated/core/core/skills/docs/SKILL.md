---
name: docs
description: "Open or inspect the repository's current Project Forge project documentation site, ownership/authority map, and DB/System evidence freshness without creating a new workflow gate."
argument-hint: "[open|check|build]"
user-invocable: true
disable-model-invocation: true
---

# Project Docs

`/docs` is the front door to repository documentation. It is read-only with respect to project prose unless the human explicitly asks to edit documentation.

## Purpose

Use `/docs` to:

- open the local project documentation site;
- inspect documentation ownership/authority;
- find the correct product, architecture, engineering, operations, learning, or ADR document;
- see whether disposable System/DB evidence views are current, stale, unknown, or absent;
- keep `/db-lab` and `/system-lab` easy to discover.

Markdown remains canonical. The site is a generated local projection.

## Default behavior

When invoked without a mode:

1. Read `docs/project-forge-docs.json` when present.
2. Verify the documentation viewer exists at `tools/project-forge-docs/docs-site.py`.
3. If it exists, use the repository-local Python/runtime convention to run:

```text
python tools/project-forge-docs/docs-site.py serve --root .
```

The viewer binds to loopback only and writes disposable output under `.project-forge/`.

If the tool is unavailable, do not invent installation support. Fall back to a concise documentation map from repository Markdown and mention that the local viewer is unavailable in the current accepted baseline.

## Modes

### `/docs open`

Equivalent to the default behavior.

### `/docs check`

Do not open a browser. Inspect:

- `docs/project-forge-docs.json` validity when present;
- missing listed documents;
- ownership/authority declarations;
- current Git commit;
- System Lab cache freshness when evidence exists;
- DB Lab cache availability/freshness only when evidence supports a conclusion.

Do not treat a missing optional Project Forge-managed document as project corruption when Bootstrap generation and reusable-package application are still distinct phases.

### Optional change-to-docs review

When the Developer asks to review documentation against a change (for example, `/docs check` for a PR or recent changes), extend the existing read-only check with a bounded consistency review. The default check above remains unchanged. No new command or report is required.

1. Resolve the actual diff, accepted decision or explicit commit/date window from repository evidence. Report the reviewed scope and any unavailable evidence; do not imply a full audit from a sample.
2. Identify material changes to behavior, commands, public contracts, ownership, compatibility, architecture, configuration, testing, operations or recovery. Inspect the affected documentation and relevant neighboring entry points (README, setup/help, architecture, operational guidance, or existing skill instructions as applicable). Skip unrelated documents and unchanged historical evidence.
3. Verify claims against the owning source, accepted decision, tests or actual release/installation evidence. Check changed local links in their intended distribution layout; distinguish merged, released, installed and observed behavior. Treat unverified claims as unknown, not as supported.
4. For a discrepancy, give the document/path, concrete evidence, canonical owner and disposition: update in the already authorized scope, propose a bounded follow-up on the existing owning work item, or retain historical/generated content unchanged. Correct material owned prose in the same PR only when authorized; a read-only check does not authorize edits. Do not edit managed consumer copies, generated mirrors or immutable snapshots as source.
5. Return only material findings and the next useful action (or no material discrepancy observed). For an owner-requested retrospective, use the chosen window and report coverage; do not schedule a recurring scan, create duplicate issues or require a separate approval or delivery gate.

Examples: a changed setup command may require an update to its README and onboarding entry point, not an entire documentation rebuild. A merged but unpublished optional reference should be described as unreleased; it must not be advertised as automatic generation or installed behavior. A historical release record is retained, not rewritten to match the latest version.

### `/docs build`

Generate the disposable site without serving it:

```text
python tools/project-forge-docs/docs-site.py build --root . --out .project-forge/docs-site
```

This is a local derived artifact and should not normally be committed.

## Current-by-default evidence

System Lab can reconstruct architecture from repository evidence. The docs viewer may best-effort prepare the current System Lab projection when it starts and the tool is present.

Database Lab is stricter: do not guess a database path. Show an existing DB projection or hand off to `/db-lab`; automatic generation is allowed only when a safe local development/test database path is already explicit.

Never create a database, apply migrations, mutate application data, or inspect Production merely to populate documentation.

## Ownership

Respect `docs/project-forge-docs.json`:

- `project` — project-owned prose and ADRs;
- `project-forge` — reusable managed reference/process material;
- `generated-evidence` — disposable projections.

Do not silently rewrite `project` documents during `/docs` just because code changed. Surface likely documentation impact instead.

## ADR behavior

If current evidence reveals a consequential architecture choice that lacks a durable decision record, `/docs` may recommend creating an ADR from `docs/templates/ADR_TEMPLATE.md`.

Recommendation is not approval. Do not invent or accept the decision for the human.

## Output when not opening the site

Prefer a compact result such as:

```text
PROJECT DOCS

Entry: PROJECT_BRIEF.md
Product authority: docs/product/PRODUCT_BRIEF.md
Work-item authority: docs/work-items/...
Current commit: abc1234

System evidence: CURRENT / STALE / NOT GENERATED
Database evidence: CURRENT / STALE / AVAILABLE-FRESHNESS-UNKNOWN / NOT GENERATED

Useful:
- /system-lab
- /db-lab
- /code-walkthrough
- /learning-review
```

Documentation status is not a delivery gate unless an approved work item explicitly requires documentation as acceptance evidence.
