using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// Same-image, offline-only isolated recovery command boundary. The host
/// still owns exact image, source stop, physical mount identities, reviewed
/// operation authorization and ordered locks. None of these modes authorizes
/// runtime traffic or clears a recovery HOLD.
/// </summary>
internal static class ProjectAuthIsolatedRecoveryCommand
{
    private const string Prefix = "ProjectForge:Authentication:";
    private const string Remote = Prefix + "Remote:";
    private const string Owner = "/recovery-owner", Epoch = "/recovery-epoch", Backup = "/backup";
    internal const string ServingSelectionKey = Remote + "RecoverySelection";
    private static readonly string[] Excluded = ["/data", "/control", Backup, "/source-data", "/source-control"];
    private static readonly string[] ScopeFields = ["ScopeVersion", "OwnerRepo", "AppSlug", "Environment",
        "StoreId", "PolicyInventorySha256", "TargetHostIdSha256", "DaemonIdSha256",
        "DataRootIdentitySha256", "ControlRootIdentitySha256", "DataRoot", "ControlRoot", "PublicOrigin"];

    internal static bool IsMode(string mode) => mode is "remote-recovery-begin" or
        "remote-recovery-advance" or "remote-recovery-review-advance" or "remote-recovery-reconcile-advance"
        or "remote-recover-held" or "remote-recovery-inspect"
        or "remote-recovery-authorize-completion" or "remote-recovery-complete";

    internal sealed record Input(ProjectAuthIsolatedRecoveryAuthority.Selection Selection,
        string SourceClientId, uint OwnerUid, ulong LockInode, uint LockMajor, uint LockMinor,
        ProjectAuthIsolatedRecoveryAuthority.InterruptedAdvanceReview? InterruptedReview,
        string? CompletionSha256);

    private static void ExactFields(JsonElement obj, IEnumerable<string> keys)
    {
        if (obj.ValueKind != JsonValueKind.Object ||
            !obj.EnumerateObject().Select(p => p.Name).OrderBy(n => n, StringComparer.Ordinal)
            .SequenceEqual(keys.OrderBy(n => n, StringComparer.Ordinal)))
            throw new InvalidOperationException("Exact isolated recovery input fields required.");
    }

    internal static Input Parse(string mode, string json, IConfiguration configuration,
        ProjectAuthApplicationPolicy policy)
    {
        if ((!IsMode(mode) && mode != "remote-recovered-serve") || json.Length is < 1 or > 8192 ||
            configuration[Prefix + "DbPath"] != "/data/project.sqlite" ||
            configuration[Prefix + "DataProtectionKeysPath"] != "/data/keys" ||
            configuration[Remote + "ProofFile"] != "/control/keyring.proof" ||
            configuration.GetValue<bool>(Prefix + "Passkeys:Enabled") ||
            configuration.GetSection(Prefix + "Recovery").GetChildren().Any())
            throw new InvalidOperationException("Exact isolated recovery command configuration required.");
        ProjectAuthStore.ValidateApplicationPolicy(policy);
        if (policy.RecoveryInvalidate is null)
            throw new InvalidOperationException("Exact isolated recovery application invalidation policy required.");
        using var document = JsonDocument.Parse(json, new JsonDocumentOptions { MaxDepth = 8 });
        var root = document.RootElement;
        string[] fields = ["schemaVersion", "operationId", "source", "sourceClientId", "backupId",
            "backupInventorySha256", "schemaSha256", "imageSha256", "stoppedCustodySha256",
            "policyBinding", "policyVersion", "ownerUid", "lockInode", "lockDeviceMajor", "lockDeviceMinor"];
        bool reconcile = mode == "remote-recovery-reconcile-advance";
        bool completion = mode is "remote-recovery-authorize-completion" or "remote-recovery-complete" or "remote-recovered-serve";
        ExactFields(root, reconcile ? fields.Append("interruptedReview") :
            completion ? fields.Append("completionSha256") : fields);
        string Read(JsonElement obj, string name) => obj.GetProperty(name).GetString()
            ?? throw new InvalidOperationException("Exact isolated recovery input value required.");
        if (root.GetProperty("schemaVersion").GetInt32() != 1 ||
            root.GetProperty("policyBinding").GetGuid() != policy.BindingId ||
            root.GetProperty("policyVersion").GetInt32() != policy.Version)
            throw new InvalidOperationException("Recovery input differs from exact enrolled policy.");
        var sourceFields = root.GetProperty("source");
        ExactFields(sourceFields, ScopeFields);
        var sourceConfig = new ConfigurationBuilder().AddInMemoryCollection(
            ScopeFields.ToDictionary(key => Remote + key, key => (string?)Read(sourceFields, key))).Build();
        var source = ProjectAuthRemoteScope.FromConfiguration(sourceConfig);
        var destination = ProjectAuthRemoteScope.FromConfiguration(configuration);
        if (configuration[Prefix + "PublicOrigin"] != destination.PublicOrigin)
            throw new InvalidOperationException("Exact destination origin required.");
        var client = Read(root, "sourceClientId");
        if (string.IsNullOrWhiteSpace(client) || client.Length > 256 ||
            client.Any(c => !(char.IsAsciiLetterOrDigit(c) || c is '.' or '_' or '-')))
            throw new InvalidOperationException("Exact source OIDC client identity required.");
        var binding = new ProjectAuthStore.IsolatedRecoveryBinding(Read(root, "operationId"),
            Read(root, "backupInventorySha256"), Read(root, "schemaSha256"), source, destination, 0, 1);
        var selection = new ProjectAuthIsolatedRecoveryAuthority.Selection(binding, Read(root, "backupId"),
            Read(root, "imageSha256"), Read(root, "stoppedCustodySha256"), policy.BindingId, policy.Version);
        var ownerUid = root.GetProperty("ownerUid").GetUInt32();
        var inode = root.GetProperty("lockInode").GetUInt64();
        if (ownerUid == 0 || inode == 0)
            throw new InvalidOperationException("Exact independent owner and lock required.");
        ProjectAuthIsolatedRecoveryAuthority.InterruptedAdvanceReview? review = null;
        if (reconcile)
        {
            var item = root.GetProperty("interruptedReview");
            ExactFields(item, ["operationId", "observedEpoch", "reviewSha256"]);
            review = new(Read(item, "operationId"), item.GetProperty("observedEpoch").GetInt64(),
                Read(item, "reviewSha256"));
        }
        return new(selection, client, ownerUid, inode, root.GetProperty("lockDeviceMajor").GetUInt32(),
            root.GetProperty("lockDeviceMinor").GetUInt32(), review,
            completion ? Read(root, "completionSha256") : null);
    }

    // Kernel mount flags, not a caller-supplied readonly receipt. Reject
    // missing, duplicate, nested or unexpected source mounts. Host-side
    // verification additionally binds the named volumes and immutable image.
    internal static void VerifyMountTable(string mountInfo, bool owner, bool sourceReview = false, bool serving = false)
    {
        if ((owner && sourceReview) || (serving && (owner || sourceReview))) throw new InvalidOperationException("Incompatible recovery mount profile.");
        var expected = new Dictionary<string, string>(StringComparer.Ordinal);
        if (!sourceReview)
        {
            expected.Add(Owner, owner ? "rw" : "ro");
            expected.Add(Epoch, owner ? "rw" : "ro");
        }
        if (!owner)
        {
            expected.Add("/data", "rw");
            expected.Add("/control", "rw");
            if (!serving) expected.Add(Backup, "ro");
        }
        var guarded = Excluded.Concat([Owner, Epoch]).ToArray();
        var found = new HashSet<string>(StringComparer.Ordinal);
        foreach (var line in mountInfo.Split('\n', StringSplitOptions.RemoveEmptyEntries))
        {
            var fields = line.Split(' ', StringSplitOptions.RemoveEmptyEntries);
            if (fields.Length < 10 || !fields.Contains("-"))
                throw new InvalidOperationException("Kernel recovery mount inventory malformed.");
            var path = fields[4];
            if (!guarded.Any(root => path == root || path.StartsWith(root + "/", StringComparison.Ordinal)))
                continue;
            if (!expected.TryGetValue(path, out var access) || !found.Add(path))
                throw new InvalidOperationException("Unexpected or nested recovery mount.");
            var options = fields[5].Split(',');
            if (!options.Contains(access) || options.Contains(access == "ro" ? "rw" : "ro"))
                throw new InvalidOperationException("Recovery mount access differs from required custody.");
        }
        if (found.Count != expected.Count)
            throw new InvalidOperationException("Required isolated recovery mount absent.");
    }

    internal static void VerifyMounts(bool owner, bool sourceReview = false, bool serving = false)
    {
        if (!OperatingSystem.IsLinux())
            throw new PlatformNotSupportedException("Protected isolated recovery requires Linux.");
        VerifyMountTable(File.ReadAllText("/proc/self/mountinfo"), owner, sourceReview, serving);
        var roots = sourceReview ? new[] { "/data", "/control", Backup } :
            owner ? new[] { Owner, Epoch } : serving ? new[] { Owner, Epoch, "/data", "/control" } :
            new[] { Owner, Epoch, "/data", "/control", Backup };
        var identities = roots.Select(path =>
        {
            if (!Directory.Exists(path) || new DirectoryInfo(path).LinkTarget is not null)
                throw new InvalidOperationException("Recovery root is missing or linked.");
            var id = ProjectAuthRecoveryAdmission.ReadIdentity(-100, path, 0x100);
            if ((id.Mode & 0xf000) != 0x4000)
                throw new InvalidOperationException("Recovery root must be a real directory.");
            return (id.DeviceMajor, id.DeviceMinor, id.Number);
        }).ToArray();
        if (identities.Distinct().Count() != identities.Length)
            throw new InvalidOperationException("Recovery mount roots are aliased.");
    }

    internal static ProjectAuthRecoveredAdmission AcquireServingAdmission(IConfiguration configuration,
        ProjectAuthApplicationPolicy policy)
    {
        var json = configuration[ServingSelectionKey]
            ?? throw new InvalidOperationException("Explicit exact recovered runtime selection required.");
        var input = Parse("remote-recovered-serve", json, configuration, policy);
        VerifyMounts(owner: false, serving: true);
        var authority = new ProjectAuthIsolatedRecoveryAuthority(Owner, Epoch, input.OwnerUid,
            input.LockInode, input.LockMajor, input.LockMinor, Excluded, observeOnly: true);
        authority.RequireDisjointRoots("/data", "/control");
        return new ProjectAuthRecoveredAdmission(configuration, policy, input.Selection,
            input.CompletionSha256!, authority.AcquireServingFence(input.Selection, input.CompletionSha256!));
    }

    private static string ReadInput()
    {
        var buffer = new char[8193];
        var count = 0;
        while (count < buffer.Length)
        {
            var read = Console.In.Read(buffer, count, buffer.Length - count);
            if (read == 0) break;
            count += read;
        }
        if (count is 0 or > 8192)
            throw new InvalidOperationException("Exact bounded isolated recovery input required.");
        return new string(buffer, 0, count);
    }

    // Verify the source artifact with the existing stopped source lease, and
    // return the actual schema digest computed by the canonical Auth runtime.
    // Backup and source remain unchanged. This is not recovery authority.
    internal static void ReviewSource(IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        Action<SqliteConnection> inspectBackup)
    {
        if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("Linux required.");
        if (policy.RecoveryInvalidate is null || configuration[Prefix + "DbPath"] != "/data/project.sqlite" ||
            configuration[Prefix + "DataProtectionKeysPath"] != "/data/keys" ||
            configuration[Remote + "ProofFile"] != "/control/keyring.proof" ||
            configuration[Remote + "MaintenanceBackupRoot"] != Backup)
            throw new InvalidOperationException("Exact stopped source backup configuration required.");
        VerifyMounts(owner: false, sourceReview: true);
        using var document = JsonDocument.Parse(ReadInput());
        var input = document.RootElement;
        ExactFields(input, ["backupId", "backupInventorySha256"]);
        var backupId = input.GetProperty("backupId").GetString()!;
        var digest = input.GetProperty("backupInventorySha256").GetString()!;
        string? schema = null;
        using var source = ProjectAuthRemoteLifecycle.AcquireExisting(configuration);
        source.VerifyReviewedBackup(configuration, policy, backupId, digest, db =>
        {
            inspectBackup(db);
            using var tx = db.BeginTransaction(deferred: true);
            schema = ProjectAuthStore.IsolatedRecoverySchemaSha256(db, tx);
            tx.Commit();
        });
        VerifyMounts(owner: false, sourceReview: true);
        Console.WriteLine(JsonSerializer.Serialize(new {
            backupId, backupInventorySha256 = digest,
            schemaSha256 = schema ?? throw new InvalidOperationException("Reviewed source schema unavailable."),
            sourceScopeSha256 = ProjectAuthRemoteScope.FromConfiguration(configuration).IdentitySha256,
            authorizedToServe = false
        }));
    }

    internal static void Run(string mode, IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        Action<SqliteConnection> inspectBackup, Action<SqliteConnection> inspectRecovered)
    {
        if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("Linux required.");
        var input = Parse(mode, ReadInput(), configuration, policy);
        bool owner = mode is not ("remote-recover-held" or "remote-recovery-inspect" or "remote-recovery-complete");
        VerifyMounts(owner);
        var authority = new ProjectAuthIsolatedRecoveryAuthority(Owner, Epoch, input.OwnerUid,
            input.LockInode, input.LockMajor, input.LockMinor, Excluded, observeOnly: !owner);
        var selection = input.Selection;
        switch (mode)
        {
            case "remote-recovery-begin":
                authority.BeginHeld(selection);
                break;
            case "remote-recovery-advance":
                authority.AdvanceEpoch(selection);
                break;
            case "remote-recovery-review-advance":
                var reviewed = authority.InspectInterruptedAdvance(selection);
                VerifyMounts(owner);
                Console.WriteLine(JsonSerializer.Serialize(new {
                    operationId = reviewed.OperationId, observedEpoch = reviewed.ObservedEpoch,
                    reviewSha256 = reviewed.ReviewSha256
                }));
                return;
            case "remote-recovery-reconcile-advance":
                authority.ReconcileInterruptedAdvance(selection, input.InterruptedReview!);
                break;
            case "remote-recover-held":
                ProjectAuthLocalLifecycle.ReconstructHeldIsolatedCopy(configuration, Backup, input.SourceClientId,
                    policy, authority, selection, inspectBackup, DateTimeOffset.UtcNow);
                break;
            case "remote-recovery-authorize-completion":
                authority.AuthorizeReviewedCompletion(selection, input.CompletionSha256!);
                break;
            case "remote-recovery-complete":
                var committed = ProjectAuthLocalLifecycle.InspectHeldIsolatedCopy(configuration, policy,
                    authority, selection, inspectRecovered, input.CompletionSha256);
                VerifyMounts(owner);
                Console.WriteLine(JsonSerializer.Serialize(new {
                    operationId = selection.Binding.OperationId, completionSha256 = committed,
                    phase = "COMPLETE", authorizedToServe = false
                }));
                return;
            case "remote-recovery-inspect":
                var completion = ProjectAuthLocalLifecycle.InspectHeldIsolatedCopy(configuration, policy,
                    authority, selection, inspectRecovered);
                VerifyMounts(owner);
                Console.WriteLine(JsonSerializer.Serialize(new {
                    operationId = selection.Binding.OperationId, completionSha256 = completion,
                    phase = "HELD", authorizedToServe = false
                }));
                return;
            default:
                throw new InvalidOperationException("Unreviewed isolated recovery command.");
        }
        VerifyMounts(owner);
        Console.WriteLine(JsonSerializer.Serialize(new {
            operationId = selection.Binding.OperationId, phase = "HELD", authorizedToServe = false
        }));
    }
}
