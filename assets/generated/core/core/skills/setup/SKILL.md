---
name: setup
description: "Compatibility entry for deterministic project and environment setup."
argument-hint: "[setup target]"
user-invocable: true
disable-model-invocation: true
---
# Setup

Run `forge_cli.py setup` for status or explicitly selected setup actions.
Use the Project's existing setup scripts for application-specific prerequisites.
Inspect before changing files; preserve unrelated configuration and managed baselines.
For local https and OAuth setup, keep `/run/secrets/pf-google-client-secret` local.
Never put credentials, passphrases, or private keys in chat.
Setup readiness is not deployment or Production authorization.
