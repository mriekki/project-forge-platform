---
name: project-forge-update
description: "Compatibility entry for verified package updates and consumer migration."
user-invocable: true
disable-model-invocation: true
---
# Project Forge Update

For a package-managed consumer, run:

```sh
python3 -B tools/project-forge-core/forge_cli.py update-workflow --status --json
```

Review the exact version, integrity and path operations. With explicit consent,
apply the same version and integrity:

```sh
python3 -B tools/project-forge-core/forge_cli.py update-workflow --apply --version <version> --expected-integrity <integrity> --json
```

The workflow verifies and commits the update on its dedicated branch, then
hands its receipt to Delivery Cockpit. Standalone schema-2 npm installations
also verify every recorded component and managed file. PR creation and merge remain separate
authorizations. On interruption, inspect `failedStep` and retry the same pinned
version and integrity. Preserve unrelated work and stop on unexplained drift.
For Source, use its adapter; never install a consumer package over Source.
