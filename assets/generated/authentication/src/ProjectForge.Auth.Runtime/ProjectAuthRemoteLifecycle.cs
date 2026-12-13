using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>Non-secret evidence of a verified maintenance backup and one additive key.</summary>
public sealed record ProjectAuthRemoteKeyMaintenanceResult(
    string BackupId, string ScopeIdentitySha256, DateTimeOffset EarliestExpiry, int KeyCount);

/// <summary>Verified stopped backup inventory; no rotation or recovery admission.</summary>
public sealed record ProjectAuthRemoteBackupResult(
    string BackupId, string ScopeIdentitySha256, DateTimeOffset EarliestExpiry,
    int KeyCount, string InventorySha256);

public sealed class ProjectAuthRemoteLifecycle : IDisposable
{
    private readonly IConfiguration _configuration;
    private readonly ProjectAuthRemoteScope _scope;
    private readonly ProjectAuthLocalLifecycle _lifecycle;
    private readonly KeyValuePair<string, string?>[] _authConfiguration;
    private ProjectAuthApplicationPolicy? _registeredPolicy;
    private IConfiguration? _registeredConfiguration;
    private bool _registered;
    private bool _captureRegistration;
    private volatile int _admittedMode;
    private volatile bool _disposed;

    // Configuration values stay in process memory; never include them in diagnostics.
    private static KeyValuePair<string, string?>[] Snapshot(IConfiguration configuration) =>
        configuration.GetSection("ProjectForge:Authentication").AsEnumerable()
            .OrderBy(pair => pair.Key, StringComparer.Ordinal).ToArray();

    internal void RequireConfiguration(IConfiguration configuration)
    {
        if (_disposed || !Snapshot(configuration).SequenceEqual(_authConfiguration) ||
            !Snapshot(_configuration).SequenceEqual(_authConfiguration) ||
            (_registeredConfiguration is not null &&
             !Snapshot(_registeredConfiguration).SequenceEqual(_authConfiguration)) ||
            ProjectAuthRemoteScope.FromConfiguration(configuration) != _scope)
            throw new InvalidOperationException("Remote Auth configuration differs from acquired custody.");
    }

    private ProjectAuthRemoteLifecycle(
        IConfiguration configuration, ProjectAuthRemoteScope scope,
        ProjectAuthLocalLifecycle lifecycle)
    {
        _configuration = configuration;
        _scope = scope;
        _lifecycle = lifecycle;
        _authConfiguration = Snapshot(configuration);
    }

    public static void InitializeFreshForEnrollment(IConfiguration configuration)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        var scope = ProjectAuthRemoteScope.FromConfiguration(configuration);
        ProjectAuthLocalLifecycle.InitializeFreshForRemoteEnrollment(configuration, scope);
    }

    public static ProjectAuthRemoteLifecycle AcquireExisting(IConfiguration configuration)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        var scope = ProjectAuthRemoteScope.FromConfiguration(configuration);
        var lifecycle = ProjectAuthLocalLifecycle.AcquireRemoteExisting(configuration, scope);
        return new ProjectAuthRemoteLifecycle(configuration, scope, lifecycle);
    }

    /// <summary>Explicit recovered serving only, never a legacy or hold-only fallback.</summary>
    public static ProjectAuthRemoteLifecycle AcquireRecovered(IConfiguration configuration,
        ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        ArgumentNullException.ThrowIfNull(policy);
        var scope = ProjectAuthRemoteScope.FromConfiguration(configuration);
        var admission = ProjectAuthIsolatedRecoveryCommand.AcquireServingAdmission(configuration, policy);
        try
        {
            var lifecycle = ProjectAuthLocalLifecycle.AcquireRecoveredExisting(configuration, scope, admission);
            return new ProjectAuthRemoteLifecycle(configuration, scope, lifecycle);
        }
        catch { admission.Dispose(); throw; }
    }

    public void AdmitCapture()
    {
        RequireConfiguration(_configuration);
        if (_registered && !_captureRegistration)
            throw new InvalidOperationException("Remote Auth registration is not capture-only.");
        _lifecycle.AdmitCapture();
        _admittedMode = 1;
    }

    public void AdmitServing(ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        RequireConfiguration(_configuration);
        if (_registered && (_captureRegistration || !ReferenceEquals(policy, _registeredPolicy)))
            throw new InvalidOperationException("Remote Auth serving policy differs from registration.");
        _lifecycle.AdmitServing(policy);
        _admittedMode = 2;
    }

    public ProjectAuthRemoteKeyMaintenanceResult BackupAndRotateKeys(
        IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup)
    {
        RequireConfiguration(configuration);
        if (RecoveredAdmission is not null || _registered || _admittedMode != 0)
            throw new InvalidOperationException("Remote key maintenance requires an unregistered stopped lease.");
        return _lifecycle.BackupAndRotateRemoteKeys(configuration, policy, inspectBackup);
    }

    public ProjectAuthRemoteBackupResult Backup(
        IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup)
    {
        RequireConfiguration(configuration);
        if (RecoveredAdmission is not null || _registered || _admittedMode != 0)
            throw new InvalidOperationException("Remote backup requires an unregistered stopped lease.");
        return _lifecycle.BackupRemote(configuration, policy, inspectBackup);
    }

    /// <summary>Re-observe an exact externally reviewed backup under stopped custody.
    /// This read-only check is not restore or serving authority.</summary>
    public void VerifyReviewedBackup(IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        string backupId, string expectedInventorySha256,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup)
    {
        RequireConfiguration(configuration);
        if (RecoveredAdmission is not null || _registered || _admittedMode != 0)
            throw new InvalidOperationException("Reviewed backup verification requires an unregistered stopped lease.");
        _lifecycle.VerifyReviewedRemoteBackup(configuration, policy, backupId, expectedInventorySha256, inspectBackup);
    }

    /// <summary>
    /// Shared exact remote one-shot application entrypoint. Host authorization,
    /// stopped/serving custody and private transport remain driver responsibilities.
    /// Selection and challenge responses belong only on the private operator channel.
    /// </summary>
    public static bool RunOperatorCommand(string mode, IConfiguration configuration,
        ProjectAuthApplicationPolicy policy, ProjectAuthApplicationSchemaProvisioner provision,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup) =>
        RunOperatorCommand(mode, configuration, policy, provision, inspectBackup, null);

    public static bool RunOperatorCommand(string mode, IConfiguration configuration,
        ProjectAuthApplicationPolicy policy, ProjectAuthApplicationSchemaProvisioner provision,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup,
        Action<Microsoft.Data.Sqlite.SqliteConnection>? inspectRecovered)
    {
        if (mode == "remote-recovery-source-review")
        {
            ProjectAuthIsolatedRecoveryCommand.ReviewSource(configuration, policy, inspectBackup);
            return true;
        }
        if (ProjectAuthIsolatedRecoveryCommand.IsMode(mode))
        {
            ProjectAuthIsolatedRecoveryCommand.Run(mode, configuration, policy, inspectBackup,
                inspectRecovered ?? throw new InvalidOperationException("Explicit recovered application inventory verifier required."));
            return true;
        }
        switch (mode)
        {
            case "remote-init":
                InitializeFreshForEnrollment(configuration);
                return true;
            case "remote-admin-arm":
                Console.WriteLine(new ProjectAuthRemoteAdministrator(configuration).Arm(DateTimeOffset.UtcNow));
                return true;
            case "remote-evidence":
            case "remote-maintenance-evidence":
                var evidence = new ProjectAuthRemoteAdministrator(configuration)
                    .ObserveEvidence(maintenance: mode == "remote-maintenance-evidence");
                Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(new
                {
                    evidence.IdentitySha256, accounts = evidence.Accounts,
                    phase = evidence.Phase, storeId = evidence.StoreId,
                    earliestExpiry = evidence.EarliestExpiry, keyCount = evidence.KeyCount,
                }));
                return true;
            case "remote-select":
            case "remote-enroll":
            case "remote-rotate":
            case "remote-backup":
                using (var maintenance = AcquireExisting(configuration))
                {
                    var administrator = new ProjectAuthRemoteAdministrator(configuration);
                    if (mode == "remote-select")
                    {
                        var selection = administrator.ReadStoppedCapture(maintenance, DateTimeOffset.UtcNow)
                            ?? throw new InvalidOperationException("No current stopped remote capture.");
                        Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(selection));
                    }
                    else if (mode == "remote-enroll")
                    {
                        // The caller must supply the previously selected identity;
                        // no implicit approval of the current capture.
                        var buffer = new char[8193];
                        var count = 0;
                        while (count < buffer.Length)
                        {
                            var read = Console.In.Read(buffer, count, buffer.Length - count);
                            if (read == 0) break;
                            count += read;
                        }
                        if (count is 0 or > 8192)
                            throw new InvalidOperationException("Exact bounded remote capture selection required.");
                        var selected = System.Text.Json.JsonSerializer.Deserialize<ProjectAuthRemoteCaptureSelection>(
                            new string(buffer, 0, count))
                            ?? throw new InvalidOperationException("Exact remote capture selection required.");
                        if (!administrator.ConfirmSelectedAndEnroll(maintenance, policy, selected,
                            provision, () => DateTimeOffset.UtcNow))
                            throw new InvalidOperationException("Remote administrator selection was not enrolled.");
                    }
                    else if (mode == "remote-backup")
                    {
                        var result = maintenance.Backup(configuration, policy, inspectBackup);
                        Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(result));
                    }
                    else
                    {
                        var result = maintenance.BackupAndRotateKeys(configuration, policy, inspectBackup);
                        Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(result));
                    }
                }
                return true;
            default:
                return false;
        }
    }

    public void Dispose()
    {
        _disposed = true;
        _admittedMode = 0;
        _lifecycle.Dispose();
    }

    internal ProjectAuthLocalLifecycle Lease => _lifecycle;
    internal ProjectAuthRecoveredAdmission? RecoveredAdmission => _lifecycle.RecoveredAdmission;

    internal void Register(IConfiguration configuration, bool capture,
        ProjectAuthApplicationPolicy? policy)
    {
        RequireConfiguration(configuration);
        if (_registered || capture == (policy is not null) || (capture && RecoveredAdmission is not null))
            throw new InvalidOperationException("Exact single remote Auth mode registration required.");
        _lifecycle.RequireStoppedSetup(ProjectAuthLocalLifecycle.SetupScope.FromRemote(configuration, _scope));
        if (!_lifecycle.ProtectedSetup)
            throw new InvalidOperationException("Protected remote Auth custody required.");
        if (capture)
            _lifecycle.ValidateCaptureRegistration(configuration);
        else
        {
            if (RecoveredAdmission is not null) RecoveredAdmission.RequirePolicy(policy!);
            ProjectAuthLocalAdministrator.CreateRemote(configuration, _scope).VerifyCompletedSetup(policy);
        }
        _captureRegistration = capture;
        _registeredPolicy = policy;
        _registeredConfiguration = configuration;
        _registered = true;
    }

    internal bool IsAdmitted(IConfiguration configuration, bool capture)
    {
        if (_disposed || !_registered || _captureRegistration != capture ||
            _admittedMode != (capture ? 1 : 2))
            return false;
        try
        {
            RequireConfiguration(configuration);
            _lifecycle.VerifyRecoveredServing();
            return _lifecycle.HasLiveServingLease;
        }
        catch (Exception ex) when (ex is InvalidOperationException or IOException or UnauthorizedAccessException
            or Microsoft.Data.Sqlite.SqliteException)
        {
            // Configuration or the live lease changed; never admit traffic.
            return false;
        }
    }

    internal void ValidateCompletedSetup(ProjectAuthApplicationPolicy policy) =>
        ProjectAuthLocalAdministrator.CreateRemote(_configuration, _scope)
            .VerifyCompletedSetup(policy);
}
