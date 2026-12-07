---
applyTo: "**"
---

# Project Forge Local Development Contract

Keep Core stack-neutral and Projects operationally deterministic. Follow `docs/process/LOCAL_DEVELOPMENT_COMMANDS.md` when it exists, or `docs/project-forge/LOCAL_DEVELOPMENT_COMMANDS.md` in adopted layouts.

A runnable generated recipe establishes the repository-owned developer commands at generation time. For a deliberately deferred scaffold, when an Engineering Enabler or equivalent foundational work item first establishes executable application topology, establish the same contract. Do not require a particular wrapper language or invent placeholder commands before executable topology exists. AI skills invoke these commands; direct execution and editor tasks must work without AI or optional acceleration tools.

For Feature Brief and Engineering Enabler implementation/validation, default application execution and persistence operations to the established Project-owned local developer runtime and its associated persistence unless the developer explicitly selects a supported alternative. When the Project defines a local container/database pair as that topology, do not silently substitute a native process or separate checkout database.

If the established default runtime/persistence is absent, stale, or blocked by initialization/schema prerequisites, route through `/setup local` or the repository-owned repair workflow. A deliberately stopped, initialized runtime with verified owned persistence and transport prerequisites is a normal start case through the documented Project command. Do not bypass it by selecting another runtime/database. Preserve `/run`'s no-implicit-setup/no-automatic-migration boundary.

When a work item materially changes executable topology, assess and maintain the affected Project-owned engineering interfaces in the same accepted change:

```text
BUILD CONTRACT IMPACT
RUN CONTRACT IMPACT
SETUP CONTRACT IMPACT
CI CONTRACT IMPACT
```

Examples include build-system changes, native/container changes, component composition, persistence ownership/location, launch profiles/ports, transport/authentication requirements, readiness checks, and stop/cleanup mechanics.

Prefer the same underlying repository-owned build entry point in CI where practical. Preserve repository-required isolated/disposable test runtimes and databases; never redirect automated tests into mutable developer data merely to reuse the normal developer runtime.

For agent-created disposable validation, distinguish normal Stop/Restart from retirement. Record exact owned resources and intended lifetime; follow the local development contract's Disposable validation resource reconciliation at completion or safe failure before authorized directory removal. Preserve persistence, trust, evidence, primary runtime and other sessions; no global prune, implicit data deletion or new destructive authority. Retain and report uncertain resources.

A failing or stale established build/run command is a Project contract problem. Do not silently bypass it with ecosystem-native inference. Framework-native discovery remains a fallback only while no Project-owned command contract exists yet or when the developer explicitly selects a supported alternative.

When the Developer's next human action is a routine deterministic command and the installed Developer Console supports it, briefly name the exact **Project Forge:** command/sidebar action from the local development contract. If unavailable, use the existing safe task/script/skill. Keep authorized agent execution in the current workflow; do not create extra human handoffs, approval prompts, or routine cost lectures.
