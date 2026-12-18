# Project Forge

**Build real software. Learn the engineering behind it.**

Project Forge is an AI-guided software development and learning platform for building your own projects from idea through definition, implementation, testing, deployment, and structured learning.

The Builder brings the idea and makes the material decisions. Project Forge supplies a repeatable engineering path, deterministic project generation, AI-assisted implementation and review, environment setup and deployment guidance, and optional learning and coaching.

## What it feels like

Start with the one Project-creation prompt:

```text
New Project
```

Project Forge presents the currently supported ways to begin, explains each option, and then guides the Builder through the path they select. A greenfield path looks like:

```text
idea
→ project discovery
→ V1 scope and non-goals
→ technology and testing choices
→ project definition
→ private GitHub project creation
→ deterministic workspace generation
→ local setup
→ small work items
→ implementation + tests
→ meaningful review
→ delivery / pull request / CI
→ optional deployment
→ optional code walkthrough, learning review, and coaching
```

## What Project Forge is for

Project Forge supports personal software projects, learning projects, technology explorations, automation, APIs, web/mobile/desktop applications, embedded projects, AI/LLM projects, testing projects, and other supported software shapes.

Projects can grow beyond an initial experiment. They can have persistent data, CI, multiple workstations, named environments such as Demo, Staging, and Production, deployment, and ongoing work items.

## Human control stays meaningful

Project Forge automates routine mechanics but keeps important decisions with the Builder:

- material requirements and scope;
- substantive implementation plans when warranted;
- meaningful code and diff acceptance;
- pull-request merge and finalization;
- release publication;
- Production deployment or destructive Production actions.

Learning is optional and never blocks delivery.

## Your projects are yours

Each Builder owns their own project repositories and development credentials.

Project Forge authorization does not grant access to another developer's private projects. Builders do not need access to Project Forge's private platform implementation repositories.

Private platform components provide the engineering workflow, project-generation, deployment, and orchestration capabilities behind the public Project Forge experience. Builders interact with Project Forge through the public onboarding flow, their own generated project repositories, the public ChatGPT contract, and the published `@mriekki/project-forge` package.

## New Builder onboarding

Read the product overview and onboarding journey in [`WELCOME.md`](WELCOME.md).

An invited Builder normally does only this:

```text
open personal invitation
→ install/approve Project Forge Builder
→ accept invitation
→ automatic readiness verification
→ configure one ChatGPT coding Project
→ New Project
→ choose a supported start mode
```

**Project Forge Builder** is the GitHub App used for Project Forge authorization and project orchestration.

One-time ChatGPT setup is documented in [`chatgpt/SETUP.md`](chatgpt/SETUP.md).

## Working in a generated project

A generated project is self-contained for normal development. The normal workstation flow is:

```text
clone repository
→ open generated VS Code workspace
→ /setup
→ /progress or /next-step
→ /start-work <ID>
```

Project Forge supports independent workspace instances on multiple developer computers. Git/GitHub is the shared source boundary; local databases, credentials, SSH keys/trust, Docker state, and readiness stay workstation-local.

On Windows, Project Forge defaults compatible development to **WSL2 with Ubuntu**: keep repositories in the WSL Linux filesystem (normally `~/projects`), run shells/toolchains from WSL, keep desktop UI applications on Windows, and use Docker Desktop with its WSL2 backend/integration rather than installing a second Docker Engine inside the distro. Native Windows remains valid for Projects with a real Windows-specific requirement. Existing Windows checkouts can be migrated non-destructively with [`tools/windows/project-forge-wsl2.ps1`](tools/windows/project-forge-wsl2.ps1); see [`docs/WINDOWS_WSL2.md`](docs/WINDOWS_WSL2.md).

## Codex and Copilot in VS Code

Project Forge uses **one canonical Core skill source** for both AI coding assistants. GitHub Copilot discovers installed skills under `.github/skills/`, invoked with `/brainstorm`, `/start-work`, or `/deliver`. Native OpenAI Codex discovers the corresponding `.agents/skills/` copies, invoked via `/skills` or `$brainstorm`, `$start-work`, and `$deliver`. Both read the repository's `AGENTS.md` and preserve the same authoritative work-item system and meaningful human approvals. Codex remains optional; the exact package/profile must include the Codex files before use, and file checks do not prove the extension actually ran.

ChatGPT is particularly suited to brainstorming and cross-repository Issue coordination; Codex and Copilot are alternative code execution surfaces where their real tool access permits. GitHub Issues, plans, PRs and CI are the durable handoff. A native Codex `$reviewer` skill fallback can read the existing Reviewer policy without implying a native subagent. Follow `docs/project-forge/CODEX_EXECUTION_SURFACE.md` when present. Plus/Codex limits depend on account, model, task complexity and current usage policy; no unlimited usage is implied.

## Public ChatGPT contract

Project Forge's public ChatGPT bootstrap entrypoint is [`chatgpt/START_HERE.md`](chatgpt/START_HERE.md).

The stable descriptor at `chatgpt/current.json` resolves an immutable Project Forge contract snapshot for each conversation/session. New contract versions are published as new snapshot directories so an already-resolved session keeps a stable contract.

## Public engineering distribution

`@mriekki/project-forge` is the public distribution for Project Forge engineering assets used by generated projects.

Project Forge assembles that package from approved private platform components using exact pinned source revisions and deterministic distribution descriptors. Published packages are self-contained; Builders do not need access to the private implementation repositories to install or update managed assets.

Generated Projects receive an exact approved package during deterministic generation. Existing generated Projects should normally adopt a newer supported package through:

```text
/project-forge-update
```

That Project workflow resolves the supported exact package version and preserves the managed-baseline, drift, review, and delivery guardrails. Do not use a floating `@latest` package update as the normal Builder path: npm publication can intentionally occur before the stable public contract is advanced to the new version.

Package-managed updates follow the **Exact Managed Set** invariant: after a successful update, every path still managed by the selected package/profile has the package-defined content, and every previously managed path that the new package retires has either been removed or explicitly transferred out of Project Forge ownership. Unmanaged consumer files are not directory-mirrored or pruned. See [`docs/system/PROJECT_FORGE_EXACT_MANAGED_SET.md`](docs/system/PROJECT_FORGE_EXACT_MANAGED_SET.md).

The package CLI remains available for exact-version troubleshooting and maintainer verification. Use the exact version recorded by the Project or selected by the Project Forge workflow rather than a floating tag.

GitHub Issues Feedback is an optional, default-off component. On a Project that
already has a clean package baseline, an explicitly approved package can opt
in additively with `project-forge enable feedback --root <project>`. The command
previews the managed changes, retains an existing household Authentication
selection, refuses local drift, and requires `--apply` or interactive
confirmation. New Projects remain on the standard profile unless Feedback is
selected during approved generation. Runtime activation still requires the
Project's authenticated account/session grants, exact repository binding, and
protected GitHub App secrets; the component does not provision these or enable
Feedback merely by being installed.

### Optional components and activation boundaries

The public package can distribute **Authentication**, **GitHub Issues Feedback**, and **Release Notes** as independent, explicitly selected, default-off components. Components are assembled from their canonical Kit sources, with exact component revisions recorded in the verified distribution evidence; publishing the umbrella package does not automatically enable a feature, configure its providers, modify existing Projects or deploy Production. Check the exact accepted package's `assets/components.json`, the owning Kit's support marker and Bootstrap's current catalog before presenting a capability as supported for a new Project.

| Component | What package installation provides | What remains Project-owned |
| --- | --- | --- |
| Authentication | Reusable account/session/Google OIDC and optional passkey source | Provider trust, admission, credentials, account data, recovery and security/Production acceptance; passkey support may still be a **candidate** |
| GitHub Issues Feedback | Text-only .NET adapter and integration contract | App authorization, exact GitHub repository/App binding, protected secrets, provider acceptance and explicit runtime enablement |
| Release Notes | Manifest schema, .NET verifier/selection and React UI | Approved release content, trusted deployed-image attestation, account-scoped storage, UI integration, rollback proof and explicit activation |

For an already clean, compatible package-managed Project, the accepted exact CLI supports an **additive, preview-first** Release Notes opt-in:

```text
project-forge enable release-notes --root <project>
```

Use the `--apply` flag or its interactive confirmation only after inspecting the plan and satisfying the managed-baseline checks. This installs inert source/assets; it does not announce a release or make FMP Production changes. As with Feedback, a generated Project should only advertise this capability during discovery when its Bootstrap catalog and reference-consumer proof explicitly qualify it. More detail: [Release Notes Kit](https://github.com/mriekki/project-forge-release-notes-kit), [Authentication Kit](https://github.com/mriekki/project-forge-auth-kit) and [Feedback Kit](https://github.com/mriekki/project-forge-feedback-kit).

Existing Projects can independently select the managed GitHub Issues work-item
profile with `project-forge enable work-items github-issues --root <project>`.
This explicit transition updates only the Core-owned workspace configuration,
preserves the Project's existing component profile, and is refused when managed
files have drifted. New and existing Projects retain their previous
work-item-source default unless this transition is selected.

## Maintainer system reference

For cross-repository architecture, ownership, lifecycle, provenance, deployment, support-evidence, and governance questions, start with:

- [`docs/system/PROJECT_FORGE_SYSTEM_REQUIREMENTS.md`](docs/system/PROJECT_FORGE_SYSTEM_REQUIREMENTS.md) — normative cross-repository invariants;
- [`docs/system/PROJECT_FORGE_SYSTEM_DESIGN.md`](docs/system/PROJECT_FORGE_SYSTEM_DESIGN.md) — explanatory system map and pointers to detailed owning-repository contracts.

The system reference deliberately does not duplicate current component SHAs, package/catalog versions, support status, or implementation-level CLI/schema detail. Resolve mutable facts from the owning repositories and machine-readable Platform/Bootstrap/consumer provenance.

## Maintainer release process

Project Forge maintainers use a gated release workflow that resolves accepted component revisions, verifies the assembled package, creates the package pull request, verifies CI, and stops at the explicit publication gate.

Publication uses npm Trusted Publishing (OIDC), reconstructs the exact package from pinned sources, verifies registry identity and integrity, and smoke-tests the public package from a neutral directory.

See [`docs/RELEASE_PROCESS.md`](docs/RELEASE_PROCESS.md) for the technical release contract.

### Existing Project application testing

Generated native frontend Node test tasks run the Project's `web/app` build script before testing. Update repairs an exact previous generated task when it can bind the build safely. If the build script is missing or its task binding conflicts, update reports the test binding as pending and leaves existing tasks for manual review rather than replacing custom definitions.

When supported by the exact target package, normal `update` previews compatible Project-owned application testing changes alongside the whole-profile plan. No separate updater or AI is needed. Existing tests, frameworks, custom config and mandatory validation are preserved; unresolved compatibility or missing application assertions are reported. The approved update may prepare locked native dependencies in scratch without running consumer scripts, add compatible test assets and native editor/CI bindings, and verify the reviewed write set. It never starts an app, installs browsers or accesses persistent data or providers. Custom or protected topology remains a review boundary. Actual normal tests and optional coverage/browser/accessibility are run through the Project's native commands; a package check is not test acceptance. Recover interrupted writes using the existing reviewed update branch/version control, never regeneration.
