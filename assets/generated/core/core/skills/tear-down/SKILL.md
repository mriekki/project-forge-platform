---
name: tear-down
description: "Inventory and remove only explicitly authorized project-owned resources."
argument-hint: "[local|<environment>|all]"
user-invocable: true
disable-model-invocation: true
---
# Tear Down

Accept only `[local|<environment>|all]`; define `all` from exact Project configuration, never machine-wide. Use read-only `project-forge-deploy target inventory <target> --json`, verify ownership, and show the exact deletion set.

Require `[PROJECT TEAR DOWN]` for the scoped operation. If the set includes Production data, require separate `[PRODUCTION DATA DELETE]` approval; public ingress removal also requires `[PUBLIC INGRESS ROUTE REMOVE]`. Physical colocation never merges ownership. Do not fall back to another host or remove shared infrastructure, credentials, or persistent data outside the approved set.
