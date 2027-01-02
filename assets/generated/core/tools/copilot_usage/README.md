# Optional Copilot usage reporting

Project Forge can report observed VS Code Copilot usage without invoking an AI model.
No telemetry is enabled by generation, setup, extension installation or update.
Native format compatibility, effective exporter disablement, and actual billing
import require verification on the installed host before relying on the reports.
The documented adapter and synthetic tests alone do not establish native acceptance.
The reporter is a local Python 3.11+ tool, using SQLite and explicit file imports.
The native exporter is controlled by VS Code, not by this reporter.

## Personal opt-in

Use only an explicitly selected, personal VS Code Agent Host local-file export.
Do not collect employer or shared-device activity. The native runtime may export
metadata from other personal Projects and a provider pseudonymous identifier.
Keep the raw file private outside Git repositories. Keep prompt, response,
tool content and optional named identity capture off, and do not configure a
network exporter. The reporter never stores the pseudonymous user identifier,
uses it as a key, or includes it in reports. The reporter's own status does not
establish the live exporter state.

For the installed VS Code version, use its supported local-file export settings.
The current Agent Host settings are chat.agentHost.otel.enabled,
chat.agentHost.otel.exporterType (file), chat.agentHost.otel.outfile,
chat.agentHost.otel.captureContent (false), and
chat.agentHost.otel.captureIdentity (false). Settings and host restart behavior
are version- and platform-dependent; verify the actual effective configuration.
For the observed VS Code 1.149.0 and 1.150.0 Remote-WSL Agent Host, the effective settings
were in the Remote-WSL **Machine** settings scope, not workspace settings.
A window reload alone did not change the running exporter destination.
After correcting that scope, saving work and fully quitting all VS Code
windows, reopening the Remote-WSL workspace produced the dedicated private
export. Verify the actual host and file; do not assume this procedure applies
to every release or platform. Preserve active work before restarting a host.
To stop the native exporter, disable telemetry AND remove its configured file
destination and any inherited enabling exporter configuration, then restart the
relevant host. Verify the process is disabled and the private file stops growing.
Do not delete the source file. Refer to the official VS Code Agent Host and
GitHub Copilot OpenTelemetry documentation for the installed version.

Before configuring the reporter, optionally verify that a selected private file
is compatible using probe with the same --project and --trace arguments as
configure. Probe returns only sanitized coverage counts; it does not create a
reporting store, retain observations, or prove the exporter is currently active.
### One-shot private comparison

On Linux with a verified native filesystem (ext4, XFS, Btrfs or tmpfs), use
only dedicated, already-retained private VS Code
Agent Host files that you are authorized to process in full:

```sh
python3 -B tools/project-forge-copilot-usage/usage.py compare-native \
  --repository OWNER/REPOSITORY --trace /absolute/private/retained.jsonl \
  --consent-nonselected
```

Repeat `--trace` for distinct files (up to 32, with combined limits of 1 GiB
and 500,000 physical records, including replays and nonspan records). A single
record may be at most 4 MiB; at most 250,000 unique normalized span and
interaction identities are retained in memory. Over-limit input is refused,
not truncated. Choose a smaller private retained file set if necessary;
independent runs cannot be added safely when files or identities overlap.
Insights/Watch use the same byte and physical record ceilings, with their
existing diagnostic admission and output bounds.
The flag explicitly consents to processing
nonselected records in exactly those files for this invocation only. Use the
command in your private local terminal; do not share the output. It prints only
aggregate Selected Project, Other, and Unattributed chat counts, counters and
coverage. It does not read/write the store or enable collection, and rejects
files that change during the read. It recognizes the same supported native format as the ordinary reporter.

Requests without proven repository attribution are still counted as
Unattributed. An end overrun alone does not invalidate causal attribution.
Identical observations are deduplicated; conflicting identities are refused.
Each run recomputes over the selected files, so late evidence can change the
result and rotation can reduce coverage. Chat counters exclude invocation
aggregates; cache and reasoning are shown separately, never added to input
and output. Missing is not zero. The comparison does not establish charges,
credit savings, or complete capture.

Configure the reporter separately, after verifying the native collection boundary.
Use a developer-selected alias and exact GitHub repository identity for each
approved Project (the same alias applies across its worktrees). Select only
explicit local files belonging to the consented Agent Host:

    python3 -B tools/project-forge-copilot-usage/usage.py configure --developer my-alias --project demo=owner/demo --trace "$HOME/private/copilot.jsonl"

Source uses packages/core/tools/copilot_usage/usage.py instead. Further selected
files and Projects may be added with repeated --trace and --project options.
On POSIX, use owner-private files and directory permissions. For Windows, keep
the input and database under a user-private directory with appropriate ACLs.
The default local store is ~/.project-forge/copilot-usage, outside Projects.
Do not commit it or share its contents. Configure does not change IDE settings.
Disable stops reporter refresh, not the native exporter; follow the native
disable procedure separately.

## Optional Local Reporter Setup

The Console no longer exposes Usage Setup. Its **Usage & Cost Flags** action is
separate: it reads aggregate metadata from the local Copilot session store only
when clicked and requires no reporter configuration.

The separate opt-in **Toggle Copilot Usage Status Bar** action uses the same
read-only native metadata store. It is disabled by default, bound to one
trusted exact workspace and refreshes at most once per minute while focused.
It does not require the optional reporter. The summary is available explicitly
as `python3 -B tools/dev/forge.py usage --summary --json` (Source) or
`python3 -B tools/project-forge-core/forge_cli.py usage --summary --json`
(consumer). Summary scope is today's extension-host local calendar day; broad
or alternate-period selection is unsupported. Missing counters remain unknown;
input + output is the observed token subtotal, with cache subsets shown
separately. The latest uniquely observed session is not necessarily active.

The dollar-equivalent estimate uses recorded nano-AIU divided by 100 billion.
[GitHub's credit conversion](https://docs.github.com/en/copilot/concepts/billing-and-usage/individuals/billing)
is one AI credit per cent; an owner check on December 29, 2026 matched the
conversion against token pricing in 381 comparable native records across three
models (119 records were excluded). This is an observed subtotal, not an
invoice, account allowance, or a guarantee of complete coverage. Missing cost
counters are unavailable; partial totals are marked. No price fetch, raw
session identifiers, prompt content, collection, or new persistent telemetry
is involved. Over-limit, ambiguous, or unavailable reads fail closed.

The selected-file reporter remains optional and is configured explicitly with
the local usage CLI shown above. Before enabling it, personally opt in and
verify the effective native host settings, including the actual Remote Machine
scope, absence of network exporters or conflicting inherited policy, and that
content and named identity capture are disabled. Editor inspection alone does
not prove effective runtime settings. If any of these cannot be verified, do
not enable collection or scan unrelated files.

The explicit `setup-source --prepare` command may prepare an owner-private raw
file below the host-specific `~/.project-forge/copilot-agent-host` directory,
separate from the reporting database. It does not replace existing data or
write editor settings. The selected-file reporter rejects sources outside the
same host, inside Git, symlinked files, unsafe ancestors and shared
destinations. Missing or empty files wait; nonempty files receive a
non-storing probe before initial configuration. Probe success is format
evidence only; zero/partial observations and cached/stale reports are not
complete capture or billing.

Disable Usage Reporting stops and checks the reporter state for all configured
Projects. It does not disable the native exporter. Follow the native
disable/removal/restart procedure above and verify actual cessation; retain
the private raw source and history.

## Routine use

    python3 -B tools/project-forge-copilot-usage/usage.py status
    python3 -B tools/project-forge-copilot-usage/usage.py refresh
    python3 -B tools/project-forge-copilot-usage/usage.py report --period week
    python3 -B tools/project-forge-copilot-usage/usage.py session-report [--days N] [--all-workspaces] [--db PATH]

The session-store report reads only aggregate metadata from
`~/.copilot/session-store.db` using a read-only SQLite connection. In WSL, it
can use an unambiguous Windows profile database under `/mnt/c/Users` when the
Linux-local database is absent. On native Windows, keep the selected database
inside the current user profile; Windows ACLs control access there.

Cost flags and PR metrics describe observed local workflow behavior:

- WRONG_TIER_EXEC counts distinct architect-tier primary turns as a heuristic,
  not confirmed tool-execution turns. Tool-execution attribution is unavailable
  until the native session/turn join is verified; no tool table or content is read.
  Avoidable AIU is unknown without a defensible fast-tier rate.
- CACHE_BUST compares consecutive primary calls within a session, ignoring
  subagents and model-name casing. CONTEXT_BLOAT uses absence of a linked PR,
  not evidence of PR completion.
- SUBAGENT_DRIFT uses measured nano-AIU only; unknown costs are counted
  separately, and request multipliers are not substituted as measured AIU.
- PR efficiency reports linked PRs and the subset with fully attributable
  observed AIU in each window. A PR with any session linked to multiple PRs or
  missing cost evidence is excluded from the cost average; coverage and
  ambiguous session counts remain visible. Cache uses unique linked sessions.

Report supports day, week, month, or custom --start and --end (UTC dates, end
exclusive), --project alias and --format table, json or csv. Use --format json
--detail for a private local session breakdown, never for household exchange. Refresh reads the
explicit files, deduplicates normalized observations and retains 90 days of
detailed invocation records and 12 months of derived daily totals. Raw provider
files are not deleted. Report and refresh are deterministic and offline.
No manual token entry is needed. The adapter supports the flat tagged SDK
span format, including the mixed JSONL envelope observed on VS Code 1.149.0
and 1.150.0 Remote-WSL: tagged spans and metric records plus recognized
untagged epoch-millisecond interaction/timing records without usage or
repository attribution. An Agent Host timing record may carry
`gen_ai.conversation.id`; the adapter treats that field only as structural
metadata and never persists it. This exception requires a nonempty string
conversation ID in the span attributes, an Agent Host attribute in the same
map and only the existing interaction attribute namespaces otherwise.
The exact service.namespace and service.name keys may also appear in that
span attribute map as nonblank strings of at most 512 characters. They are
structural only: their values never enter observations or attribution.
Additional GenAI fields, unrelated attributes, event/resource service keys
and event-level conversation IDs are not admitted by this exception. Interaction records are retained only as
in-memory structural parent evidence when their identifiers match;
interaction/metric records and wholly non-usage tagged traces are coverage,
not token observations. Unknown shapes still fail explicitly. Use only a
dedicated VS Code file; the shared runtime format alone does not prove its
client. Synthetic compatibility is not proof of the actual retained export;
verify with the non-storing probe before configuring reporting.

Reports are observed usage, not a complete billing statement. Ambiguous
repository scope and unlinked usage are excluded with coverage counts.
Sibling invocations linked to the same recognized non-usage interaction
can contribute observed requests when every invocation explicitly declares
the same approved repository and shares the actual recognized interaction
parent. Only direct, time-contained chat children qualify. Missing or
non-direct children are not admitted; a verified direct chat may still
qualify when other children are unlinked. The short-lived interaction must
precede the invocations; it is causal linkage, not their lifecycle duration.
Mixed/invalid repository scope, contradictory observed parent topology or
time containment reject the affected trace; absent evidence is not inferred.
Such accepted interaction-parented traces are counted in partial_parent_traces;
partial_linkage_traces identifies those with other unlinked/non-direct tagged
children. Whole-invocation aggregates and nano-AIU are unavailable, never
assumed or added from the child spans. The observed_chat_spans field counts unique chat spans in the selected export; admitted_chat_spans
counts normalized chat observations; excluded_chat_spans is their difference
across all rejection paths. unlinked_chat_spans counts the missing/non-direct
chat children in otherwise eligible sibling topology (including traces with
no eligible chats); contradictory_linkage_traces counts definite sibling
topology contradictions. These are request coverage counts, not percentages
of tokens, total provider requests or billing. A zero admitted count is not
zero usage. Existing retained detail is deduplicated by stable trace/span
keys; definite observed contradictions can remove the affected detailed
group only. Missing/rotated files and deselection do not erase history.
Previously compacted daily totals cannot be reconciled by trace group, and
missing historical source may prevent detection of a contradiction. Reports
remain observed-only and must not be treated as complete or reconciled. Wholly non-usage
tagged traces are reported separately (nonusage_traces/nonusage_spans). A complete parentless invocation retains existing
aggregate fallback rather than summing both layers. Unsupported fractional
or unsafe floating-point counts stay unknown (unavailable_metric_values);
nothing is rounded or converted to billing cost. Invalid fields and
conflicting aliases fail with sanitized diagnostics.
Input and output may already include cache or reasoning subsets. Nano-AIU are
provider-reported units, not currency or inferred billed credits. Skill
attribution is unknown unless supported by verified linkage; no invented
per-skill billing. An absent observation is not zero. Aggregate-only history
cannot recover detailed session counts.

## Personal account billing

Download the native personal GitHub AI usage CSV yourself. Keep it private and
separate from Project exports. Explicitly import its selected UTC reporting
period with billing-import FILE --start YYYY-MM-DD --end YYYY-MM-DD. Use billing
to view the normalized account report. Use --replace only for the same period.
The account can include non-VS-Code usage; it is never Project-level billing
or part of household exchange. Unsupported provider schemas need verification
rather than guessed credits or cost.

## Household sharing

After a successful refresh, use preview with the chosen period and --project to inspect the exact sanitized
summary before sharing. Use export with the same selection and --output pointing
to a new file in a private directory. Share the selected file only with the
intended administrator, if you choose. No automatic upload or participation. The administrator may import without
configuring or enabling their own telemetry.
The administrator can use household-import FILE, household --expected alias,
and household-withdraw FILE. Exact replay is idempotent; conflicting snapshots
require explicit replacement, overlapping selections require withdrawal first.
No raw events, session identifiers, private repository identities, personal
account billing, or individual rankings are included. Missing participants and
incomplete coverage are not zero usage. No central service is needed.

## Console and ordinary onboarding

The Project-scoped commands use an exact canonical GitHub repository identity,
not a worktree name or guessed alias:

    python3 -B tools/project-forge-copilot-usage/usage.py project-status --repository owner/demo
    python3 -B tools/project-forge-copilot-usage/usage.py report-project --repository owner/demo --period week

The latter refreshes before reporting only when reporting is enabled and the
Project is explicitly registered. Coverage is for the selected local export
set, not evidence of complete Project billing. A failed refresh labels the
cached report stale. A shared private OS lock refuses overlapping local
refresh/configuration operations; retry after the active operation finishes.
No background process is installed.

After explicit personal consent, reuse an enabled existing configuration
with `register-project --repository owner/demo --alias demo`. It checks the
selected export format and retains existing repository/alias choices; use
`--resume` only when explicitly resuming disabled reporting. A successful
probe may have no observations yet; this is not native capture verification.
Initial configuration can use `configure --initial-only` to prevent replacing
an existing host configuration. `skip-project --repository owner/demo` stores
only the local onboarding decision (no reporting database or exporter change).
A registered active Project remains registered if onboarding is skipped;
use explicit `disable` to stop reporter refresh, and disable the native
exporter separately as described above. All choices are optional.

`defer-project --repository owner/demo` remembers **Later** using the same
private onboarding decision file, distinct from Skip. Neither creates a usage
database, enables collection, registers a Project or refreshes observations.
Normal setup/update does not prompt again after either choice; use the local
usage CLI's `configure` or `register-project` command when ready. A
registered/disabled Project remains governed by its actual configuration.
Project status reads the existing database in read-only mode; a busy/recovery
state is reported as unavailable, not repaired.


## Manual CLI Diagnostics

The current Console no longer exposes Usage Insights or Watch actions. The
local usage CLI still provides explicit, non-storing `insights` and one-shot
`watch-scan` diagnostics for selected private sources; these are not
background monitoring, editor timers or popup alerts. Use each command's
`--help` for its required repository, saved setup identity, period and session
arguments. `watch-scan` requires an explicitly selected observed session.

Diagnostics use the existing parser and local operation lock without
persisting additional metadata. Tool and skill categories depend on supported
non-content fields and validated scope/time linkage. Only fixed safe built-in
and managed skill labels are displayed; MCP names/hashes, arbitrary names,
tool inputs, results and raw identities are not emitted. Explicit failures
are not inferred retries. Unknown/missing metadata is not zero. Input growth
and tool activity can be measured or temporally associated, never allocated
causal token cost. Use native Agent Debug Logs Summary and Cache Explorer for
instruction/tool definitions and context; these may contain sensitive content,
so inspect locally only. No automatic log export or AI analysis.

Diagnostics are bounded to 1 GiB combined and 500,000 physical records
(including replays and nonspan records), 4 MiB per line, 250,000 normalized
spans and retained interaction identities, and 100 recent timeline rows.
Over-limit input is refused, not truncated. Ordinary reporting limits are
unchanged. Native metadata/capture behavior requires installed-host
acceptance. If a dimension is unavailable, use native diagnostics rather than
enabling additional content capture.

## Optional cross-session Issue cost attribution (Stage 3, Slice A)

This is separate from both the read-only status bar and the legacy Agent Host
export reporter. It stays off until explicitly enabled. Developer Console
Setup offers independent choices for attribution and the status bar in a
verified, trusted, personal Remote-WSL workspace. First-time users see both
preselected; legacy users without a saved choice can leave them unchecked.
Setup preserves saved opt-outs and never disables an already-enabled feature.
You can also explicitly opt in using Source's
`python3 -B tools/dev/forge.py usage --attribution enable` or a consumer's
`python3 -B tools/project-forge-core/forge_cli.py usage --attribution enable`.
Use the same CLI prefix for:

- `usage --attribution status`: inspect readiness without creating data.
- `usage --attribution-report --issue 487`: observed cumulative Issue cost.
- `usage --attribution-report`: current repository, including opted-in worktrees.
- `usage --attribution-report --workstation`: explicit aggregate of enrolled workspaces.
- `usage --attribution disable`: record the exact workspace opt-out first, then remove only the owned hook. Use explicit `enable` to reverse this choice.

Add `--json` for structured output. The local ignored hook configuration uses
the SessionStart and UserPromptSubmit form proven on the selected WSL host.
Confirm the actual installed hook execution before relying on the report.
Neither generation nor updates activate attribution. Do not enroll employer or
unrelated workspaces or change editor trust settings.

Use a new session with an explicit first prompt such as `/plan-work-item 487`,
`/implement-work-item 487`, `/review-work-item 487`, or `work on issue 487`.
The recognized commands also include analyze-work-item, unblock and deliver
with explicit numeric Issue selectors, and a matching owner/repository#number.
An explicit conflicting Issue or malformed work-item selector leaves the session
unattributed. Free-form prose is not interpreted as Issue identity: use a fresh
chat when changing Issues. If the native creation time and prior-usage check
cannot corroborate a witnessed new session, attribution stays unknown. A
matching known binding may resume; phase switches are mixed when turn linkage
is not proven. Hook absence, dropped events, unsupported providers and opaque
free-form switches limit coverage. No raw prompt, response or session ID is
stored, injected or logged.

The private local store is
`~/.project-forge/usage-attribution/attribution.sqlite3` (one per effective
WSL user/host). Do not share or place it inside Git. It does not write to the
native Copilot database. Usage rows are deduplicated by locally keyed identities,
only for exact opted-in roots; native repository conflicts are withheld.
Reconciliation advances in bounded pages and cyclically rechecks older pages
within the active enrollment window. Repeat on-demand reports when pending.
There is no background collector and no backfill before opt-in. Version-1 retention is
180 days (24 calendar months after explicit version-2 activation), capped at 1,000,000 usage-event records; expired evidence is pruned
during successful reconciliation. Large histories can take several seconds to
report. If capacity or a reconciliation budget is reached, unexpired evidence
is preserved and the report is incomplete. If the retained summary itself
times out, it is unavailable, not zero. Do not assume the retained native
data covers all provider calls.

Reports use observed nano-AIU / 100 billion as a USD-equivalent and input +
output as observed tokens, not actual charges or total engineering cost.
Unknown cost/counters are not zero; cache is not extra tokens. Session detail
uses local pseudonyms and model/phase/Issue breakdowns are bounded; totals
include the complete selected retained observation set. A repository report
combines currently enrolled roots of that repository. Workstation reports
combine already persisted data from enrolled roots; only the invoking root is
refreshed, and other roots may be stale. Disabled workspaces retain private
history within retention but are excluded while disabled. No GitHub, network,
or AI calls are used. Actual GitHub Issue open/closed status is not inferred.

## Usage & Cost Cockpit reporting contract (Stage 2)

The existing Source or consumer `usage` command accepts a bounded versioned
JSON argument with `--cockpit-report` and requires `--json`. For example, append
these switches to the appropriate local CLI prefix documented above:

```bash
usage --cockpit-report '{"version":1,"period":"30d","group":"model","trendByModel":true}' --json
usage --cockpit-report '{"version":1,"scope":"portfolio","group":"repository"}' --json
usage --cockpit-report '{"version":1,"action":"refresh","period":"7d"}' --json
```

The first two are read-only and do not open the native provider database.
The explicit refresh invokes existing bounded reconciliation for the invoking
workspace only. Other enrolled roots can remain stale; no workspace is
automatically enrolled or refreshed. Scope defaults to the invoking trusted,
opted-in repository (including enrolled worktrees), and portfolio must be
explicit. An optional canonical lowercase `repository` in portfolio selects
one already-enrolled project; an Issue filter always requires one repository.

Request version 1 accepts `period` (today, 7d, 30d, 90d, 180d, 12m, 24m,
custom), `start` and `end` (inclusive ISO calendar dates for custom, within
24 calendar months), optional `model`, `phase` (null selects unknown phase),
`issue` (positive integer), and `session` (existing pseudonymous report alias).
`group` is repository, issue, model, phase or session; `page` defaults to 1 and
`pageSize` to 50 (maximum 100). `trendByModel` is an optional boolean.
Unknown or duplicate fields, invalid types, out-of-scope selectors and mixed
legacy switches are refused. No user-defined SQL, paths or raw session IDs.

Response schemaVersion 1 includes current and prior UTC window boundaries
(and local offsets), totals, per-field known/missing counters, scope coverage,
workspace freshness/enrollment, page rows and hasMore, daily/weekly/monthly
observed trend buckets, optional model series (up to 12 ranked known models,
explicit unknown model and clearly marked remaining-models series), and an
Issue's separate retained cumulative totals (ignoring date/model/phase/session
filters). The current partial day's comparison ends at the equivalent prior
local time; retention/enrollment limitations and missing cost evidence qualify
comparability. A prior comparison also requires every enrolled root to have been
refreshed through the selected window (within the last hour for a window ending
now), and is withheld when the equivalent prior local time is skipped or repeated
by a daylight-saving change. No observations are not proof of zero usage. Distinct session
counts cannot be summed across overlapping groups or buckets. Trend buckets
with no observed events are omitted. Requested 12/24-month windows disclose
clipping to the actual 180-day retention; this slice does not change storage.
An unavailable or timed-out report never returns partial numeric results as
if complete. All results are bounded by the current event capacity and the
existing 15-second query budget; narrower periods can be used for large
histories. No external/network or AI calls.

Stage 4 analytics reuse the existing version-1 report groups (issue, repository,
model, phase, session) and per-counter coverage. Session pages and session
filters fail closed on ambiguous display aliases anywhere in the authorized
retained scope, including outside the selected page/period. The existing
session-key index is used for bounded prefix checks; no schema or retention
change. Full keys never leave SQLite.

### Stage 5: explicitly activated longer retention

Version 1 remains the default (180 days); the upgraded version 2 uses 24
host-local calendar months including the current partial day. Both retain
the existing 1,000,000-event and association caps and bounded operations.
The upgrade does not backfill expired history: the prior eligibility cutoff
is an enduring transition floor until the new calendar cutoff passes it.
Legacy Issue and cockpit reports expose the versioned policy and earliest
eligible history; missing history is not zero spend.

Native acceptance only: use `usage --attribution retention-status --json` from
an enrolled workspace to inspect aggregate counts, date extent, recent peak
daily observations, allocated bytes and free disk, without modifying the
database. Assess actual capacity and verify that every local client and hook
supports v2. Stop older VS Code windows, hooks and CLI processes (including
in-flight operations). Only after explicit owner approval, invoke
`usage --attribution retention-upgrade --json` from the native workspace.
The transaction makes an exclusive owner-private
`attribution.sqlite3.pre-retention-v2` recovery copy, verifies it, and fences
old readers with SQLite user_version 2. The recovery copy is sensitive local
data: never commit, sync or upload it. A busy store, existing backup, invalid
schema or failed verification refuses activation. If activation fails after
backup verification, preserve the copy and obtain native recovery guidance;
never overwrite it. No automatic downgrade or restore; preserve new
observations if recovery is needed. No activation through Setup, refresh,
upgrade/install or reports.
