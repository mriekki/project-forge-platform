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

## Consent-led Usage Setup

Open **Project Forge: Usage Setup** in the trusted Project. Choose Enable
Usage Reporting (local only), Later or Skip. The explicit personal consent
covers local discovery, private path preparation and the initial reporter
registration/weekly refresh; never use it for employer or shared-device
activity. No configuration is written on activation, install, update,
Later or Skip. Existing local reporting configuration and aliases are reused.

Automatic discovery is intentionally restricted to the observed stable
Remote-WSL VS Code 1.149.0 and 1.150.0 host/settings shapes. The workspace
extension must identify its actual Linux WSL distro and local filesystem.
Editor inspection is not proof of effective runtime settings; verify the
actual Remote Machine scope, no network exporter or conflicting inherited
environment/managed policy, and that content and named identity capture are
disabled. If any of these cannot be verified, do not enable collection.

If no destination is configured, the consented Setup prepares an owner-private
raw file below the host-specific ~/.project-forge/copilot-agent-host directory,
separate from the reporting database. Existing data is not truncated or
replaced. The Copy native settings action copies only the proposed keys and
destination; it never writes editor settings. Merge the keys into the
actual Preferences: Open Remote Settings (JSON), not Workspace settings;
preserve unrelated settings. If the installed host does not expose an
identity capture setting, verify the supported effective identity controls
separately. Save work, fully restart the relevant VS Code host if needed,
and reopen Usage Setup after ordinary activity. No automatic restart,
background polling or additional AI invocation is required.

When the configured private source is found, Setup checks that it is on the
same host, outside Git, a regular owner-private unlinked file in a private
directory; it rejects symlinks, unsafe ancestors and shared destinations.
Missing or empty files wait; nonempty files receive a non-storing probe before
initial configuration. Probe success is format evidence only; zero/partial
observations and cached/stale reports are not complete capture or billing.
Advanced manual import remains available on supported POSIX hosts; on unknown
hosts, unsupported versions or conflicting configuration, follow native
guidance rather than overriding settings or scanning unrelated files.

Disable Usage Reporting stops and checks the reporter state for all configured
Projects. It does not disable the native exporter. Follow the native
disable/removal/restart procedure above and verify actual cessation; retain
the private raw source and history.

## Routine use

    python3 -B tools/project-forge-copilot-usage/usage.py status
    python3 -B tools/project-forge-copilot-usage/usage.py refresh
    python3 -B tools/project-forge-copilot-usage/usage.py report --period week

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
Normal setup/update does not prompt again after either choice; use **Usage
Setup** explicitly when ready. A registered/disabled Project remains governed
by its actual configuration. Project status reads the existing database in
read-only mode; a busy/recovery state is reported as unavailable, not repaired.


## Personal Usage Insights and Watch

Open **Usage Insights** in the existing Usage group. Explicitly confirm saved
personal local sources, choose Project or My Usage (approved Projects only),
a UTC period and optionally an observed session. The separate retained period
report uses existing canonical aggregation and may be stale. Source timelines
show at most the latest 100 admitted chat requests, with omitted count, exact
UTC intervals and unknown/ambiguous coverage. A selected session is
source-backed, not complete session history. Aggregate fallback and AIU are
not added to chat totals. Cache and reasoning are subsets; tool durations and
counts are not tokens, credits or dollars. Retention remains 90-day detail
and 12-month daily totals; six-month detail and persistent request metadata
are deferred.

Diagnostics use the same parser and existing lock without persisting
additional metadata. Tool and skill categories depend on supported non-content
fields and validated scope/time linkage. Only fixed safe built-in and managed
skill labels are displayed; MCP names/hashes, arbitrary names, tool inputs,
results and raw identities are not emitted. Explicit failures are not inferred
retries. Unknown/missing metadata is not zero. Input growth and tool activity
can be measured or temporally associated, never allocated causal token cost.
Use native Agent Debug Logs Summary and Cache Explorer for instruction/tool
definitions and context; these may contain sensitive content, so inspect
locally only. No automatic log export or AI analysis.

**Start Usage Watch** explicitly selects one observed Project session and a
soft observed input+output limit (0 = no limit). No retrospective crossing
alert; newly completed observations with verified diagnostic linkage may
cause one advisory crossing and newly evidenced comparable-context suggestions
(five-minute cooldown). Historical tool failure findings remain in manual
Insights, not proactive popups. Uncertain linkage or overlapping order
suppresses warnings, not canonical observations. No interruption or settings
change. Reporter enablement and approved configuration identity are rechecked
before consuming each diagnostic result, including after session selection. One editor-window timer checks approximately every 30
seconds; unchanged sources skip parsing. It recomputes the observed set
without store writes or additional collection. It stops on unsafe/changed
configuration or source identity, truncation, unavailable session or failed
check; a changing source is stale until successfully rechecked. Late or
changed earlier observations rebase the subtotal without inferring a crossing.
Click the indicator or **Stop Usage Watch**; closing the editor or losing the
trusted Project also stops monitoring. A bounded already-running read may
finish but its result is discarded. No auto-start after restart, OS daemon,
network or AI calls. Stop before manual Insights. Diagnostic cap: 1 GiB
combined and 500,000 physical records (including replays and nonspan records),
4 MiB per line, 250,000 normalized spans and retained interaction identities,
100 recent timeline rows and 50 session choices. Over-limit input is refused, not truncated.
Ordinary reporting limits unchanged. Native metadata/capture and polling
behavior require installed-host acceptance. If a dimension is unavailable,
use native diagnostics rather than enabling additional content capture.
