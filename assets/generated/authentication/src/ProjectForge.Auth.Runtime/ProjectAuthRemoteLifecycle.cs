using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>Non-secret evidence of a verified maintenance backup and one additive key.</summary>
public sealed record ProjectAuthRemoteKeyMaintenanceResult(
    string BackupId, string ScopeIdentitySha256, DateTimeOffset EarliestExpiry, int KeyCount);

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
        if (_registered || _admittedMode != 0)
            throw new InvalidOperationException("Remote key maintenance requires an unregistered stopped lease.");
        return _lifecycle.BackupAndRotateRemoteKeys(configuration, policy, inspectBackup);
    }

    /// <summary>
    /// Shared exact remote one-shot application entrypoint. Host authorization,
    /// stopped/serving custody and private transport remain driver responsibilities.
    /// Selection and challenge responses belong only on the private operator channel.
    /// </summary>
    public static bool RunOperatorCommand(string mode, IConfiguration configuration,
        ProjectAuthApplicationPolicy policy, ProjectAuthApplicationSchemaProvisioner provision,
        Action<Microsoft.Data.Sqlite.SqliteConnection> inspectBackup)
    {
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

    internal void Register(IConfiguration configuration, bool capture,
        ProjectAuthApplicationPolicy? policy)
    {
        RequireConfiguration(configuration);
        if (_registered || capture == (policy is not null))
            throw new InvalidOperationException("Exact single remote Auth mode registration required.");
        _lifecycle.RequireStoppedSetup(ProjectAuthLocalLifecycle.SetupScope.FromRemote(configuration, _scope));
        if (!_lifecycle.ProtectedSetup)
            throw new InvalidOperationException("Protected remote Auth custody required.");
        if (capture)
            _lifecycle.ValidateCaptureRegistration(configuration);
        else
            ProjectAuthLocalAdministrator.CreateRemote(configuration, _scope).VerifyCompletedSetup(policy);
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
            return _lifecycle.HasLiveServingLease;
        }
        catch (InvalidOperationException)
        {
            // Configuration or the live lease changed; never admit traffic.
            return false;
        }
    }

    internal void ValidateCompletedSetup(ProjectAuthApplicationPolicy policy) =>
        ProjectAuthLocalAdministrator.CreateRemote(_configuration, _scope)
            .VerifyCompletedSetup(policy);
}
