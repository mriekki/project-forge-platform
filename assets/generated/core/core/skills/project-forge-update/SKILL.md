---
name: project-forge-update
description: "Compatibility entry for verified package updates and consumer migration."
user-invocable: true
disable-model-invocation: true
---
# Project Forge Update

Use `forge_cli.py update-package` for package-managed consumers.
Use `forge_cli.py migrate-consumer` for the supported consumer migration.
Preview first; apply only the exact reviewed change with explicit consent.
Verify the resulting state using declared project checks.
Keep unrelated work intact.
Preserve product files, custom configuration, and managed-baseline integrity.
Stop on unexplained drift or failed verification; never reset unrelated work.
