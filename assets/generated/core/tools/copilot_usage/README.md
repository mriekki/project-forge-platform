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
Additional GenAI fields, unrelated attributes and event-level conversation
IDs are not admitted by this exception. Interaction records are retained only as
in-memory structural parent evidence when their identifiers match;
interaction/metric records and wholly non-usage tagged traces are coverage,
not token observations. Unknown shapes still fail explicitly. Use only a
dedicated VS Code file; the shared runtime format alone does not prove its
client. Synthetic compatibility is not proof of the actual retained export;
verify with the non-storing probe before configuring reporting.

Reports are observed usage, not a complete billing statement. Ambiguous
repository scope and unlinked usage are excluded with coverage counts.
Sibling invocations linked to the same recognized non-usage interaction
can contribute observed requests when each invocation has the same approved
repository and every tagged child is directly linked and time-contained
by its invocation. The short-lived interaction must precede the invocations;
it is causal linkage, not their lifecycle duration. Missing parents,
unlinked spans and ambiguous scope do not qualify. Such traces are counted
in partial_parent_traces; whole-invocation aggregates and nano-AIU are
unavailable, never assumed or added from the child spans. Wholly non-usage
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
