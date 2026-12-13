using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// Explicit local one-shot first-administrator authorization. No general
/// enrollment endpoint and no Production registration. Only the already
/// validated Google OIDC callback may call CaptureVerifiedIdentity.
/// The local operator must confirm the exact captured issuer/subject.
/// </summary>
public sealed class ProjectAuthLocalAdministrator
{
    private const string Prefix = "ProjectForge:Authentication:";
    private const string SetupFile = "enrollment-setup.json";
    private const UnixFileMode PrivateFile = UnixFileMode.UserRead | UnixFileMode.UserWrite;
    private readonly string _id, _client, _db, _keys, _proof, _control, _lock, _state;
    private readonly IConfiguration _config;
    private readonly ProjectAuthRemoteScope? _remoteScope;
    private readonly Uri _origin;
    private readonly ProjectAuthLocalLifecycle.SetupScope _scope;
    private readonly uint _uid;

    private sealed record Pending(string StoreId, string ClientId, string Origin,
        string Phase, string ChallengeHash, string Attempt, long Expires,
        VerifiedGoogleIdentity? Identity,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? SetupSchema = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? CaptureId = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] Guid? PolicyBinding = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? PolicyVersion = null);

    public ProjectAuthLocalAdministrator(IConfiguration config)
        : this(config, null)
    {
    }

    private ProjectAuthLocalAdministrator(
        IConfiguration config, ProjectAuthRemoteScope? remoteScope)
    {
        if (!OperatingSystem.IsLinux() || (_uid = ProjectAuthRecoveryAdmission.EffectiveUid()) == 0)
            throw new InvalidOperationException("Local administrator authorization requires a nonroot Linux owner.");
        _config = config;
        _remoteScope = remoteScope;
        if (remoteScope is null && ProjectAuthRemoteScope.IsSelected(config))
            throw new InvalidOperationException("Use the explicit remote Auth administrator entrypoint.");
        _scope = remoteScope is null
            ? ProjectAuthLocalLifecycle.SetupScope.From(config)
            : ProjectAuthLocalLifecycle.SetupScope.FromRemote(config,
                ProjectAuthRemoteScope.FromConfiguration(config));
        _id = _scope.StoreId ?? "";
        _client = _scope.ClientId ?? "";
        _db = _scope.DatabasePath ?? "";
        _keys = _scope.KeysPath ?? "";
        _proof = _scope.ProofPath ?? "";
        if (!Uri.TryCreate(_scope.Origin, UriKind.Absolute, out var origin) ||
            string.IsNullOrWhiteSpace(_client) || _client.Length > 1024 ||
            !Path.IsPathFullyQualified(_db) || !Path.IsPathFullyQualified(_keys) ||
            !Path.IsPathFullyQualified(_proof) ||
            config[Prefix + "LocalKeyRingProof"] is not null ||
            config.GetValue<bool>(Prefix + "Passkeys:Enabled") ||
            config.GetSection(Prefix + "Recovery").GetChildren().Any())
            throw new InvalidOperationException("Exact local administrator authorization scope required.");
        _origin = origin;
        if (remoteScope is null)
            ProjectAuthLocalKeyRing.RequireLocalIdentity(_id, origin);
        else if (_scope.RemoteScopeSha256 != remoteScope.IdentitySha256 ||
                 _id != remoteScope.StoreId ||
                 config["ProjectForge:Authentication:PublicOrigin"] != remoteScope.PublicOrigin)
            throw new InvalidOperationException("Exact remote administrator scope required.");
        _control = Path.GetDirectoryName(_proof)!;
        if (_proof != Path.Combine(_control, "keyring.proof") ||
            _db == _proof || _control == Path.GetDirectoryName(_db))
            throw new InvalidOperationException("Independent local administrator control root required.");
        _lock = Path.Combine(_control, "administrator.lock");
        _state = Path.Combine(_control, "administrator.json");
        RequirePrivate(_control, true);
        RequirePrivate(_lock, false);
    }

    internal static ProjectAuthLocalAdministrator CreateRemote(
        IConfiguration configuration, ProjectAuthRemoteScope scope) =>
        new(configuration, scope);

    private ProjectAuthRecoveryAdmission.Inode RequirePrivate(string path, bool directory)
    {
        var stat = ProjectAuthRecoveryAdmission.ReadIdentity(-100, path, 0x100);
        if (stat.Uid != _uid || (stat.Mode & 0xf000) != (directory ? 0x4000 : 0x8000) ||
            (stat.Mode & 0x1ff) != (directory ? 0x1c0 : 0x180) ||
            (!directory && stat.Nlink != 1))
            throw new InvalidOperationException("Local administrator control material is not private.");
        return stat;
    }

    private FileStream Acquire()
    {
        for (DirectoryInfo? directory = new(_control); directory is not null; directory = directory.Parent)
            if (!directory.Exists || directory.LinkTarget is not null)
                throw new InvalidOperationException("Local administrator control path is missing or linked.");
        _ = RequirePrivate(_control, true);
        var expected = RequirePrivate(_lock, false);
        var stream = new FileStream(_lock, FileMode.Open, FileAccess.ReadWrite, FileShare.None);
        try
        {
            var fenceIdentity = _remoteScope is null
                ? _id
                : $"{_remoteScope.IdentitySha256}:{_id}";
            var fenceBytes = Encoding.UTF8.GetBytes(fenceIdentity);
            if (ProjectAuthRecoveryAdmission.ReadIdentity(
                    stream.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != expected ||
                RequirePrivate(_lock, false) != expected || stream.Length != fenceBytes.Length)
                throw new InvalidOperationException("Local administrator fence substituted.");
            var bytes = new byte[fenceBytes.Length];
            stream.ReadExactly(bytes);
            if (!CryptographicOperations.FixedTimeEquals(bytes, fenceBytes))
                throw new InvalidOperationException("Local administrator fence belongs to another store.");
            return stream;
        }
        catch { stream.Dispose(); throw; }
    }

    // Offline maintenance holds the runtime fence AND this operator fence.
    // The local terminal can otherwise authorize during serving, using
    // SQLite's atomic transaction, without stopping the browser workflow.
    internal static IDisposable AcquireMaintenanceFence(IConfiguration config) =>
        new ProjectAuthLocalAdministrator(config).Acquire();

    private ProjectAuthStore Store(bool setup = false) => _remoteScope is null
        ? ProjectAuthStore.OpenLocalStore(_db, _id, setup)
        : ProjectAuthStore.OpenRemoteStore(_db, _remoteScope);

    internal static void VerifyNormalRegistration(IConfiguration config, ProjectAuthApplicationPolicy? policy)
    {
        if (ProjectAuthRemoteScope.IsSelected(config))
            throw new InvalidOperationException("Use the explicit remote Auth administrator entrypoint.");
        var scope = ProjectAuthLocalLifecycle.SetupScope.From(config);
        ProjectAuthLocalLifecycle.RefuseSidecars(scope.DatabasePath!);
        var protectedIdentity = ProjectAuthStore.HasProtectedLocalIdentity(scope.DatabasePath!, scope.StoreId!);
        if (protectedIdentity != ProjectAuthLocalLifecycle.HasSetupFence(config))
            throw new InvalidOperationException("Protected Auth setup requires the exact runtime fence and store identity.");
        if (protectedIdentity)
        {
            new ProjectAuthLocalAdministrator(config).VerifyCompletedSetup(policy);
            return;
        }
        if (HasSetupRecord(config))
            throw new InvalidOperationException("Protected Auth setup record has no matching runtime fence.");
    }

    internal static bool HasSetupRecord(IConfiguration config)
    {
        var proof = config[Prefix + "LocalKeyRingProofFile"];
        return proof is not null && Path.IsPathFullyQualified(proof) &&
            Present(Path.Combine(Path.GetDirectoryName(proof)!, SetupFile));
    }

    internal static bool HasRemoteSetupRecord(IConfiguration config)
    {
        var proof = config["ProjectForge:Authentication:Remote:ProofFile"];
        return proof is not null && Path.IsPathFullyQualified(proof) &&
            Present(Path.Combine(Path.GetDirectoryName(proof)!, SetupFile));
    }

    private static bool Present(string path) => File.Exists(path) || Directory.Exists(path) ||
        new FileInfo(path).LinkTarget is not null;

    private string StatePath(bool setup) => setup ? Path.Combine(_control, SetupFile) : _state;

    private Pending? Read(bool setup = false)
    {
        var path = StatePath(setup);
        if (!Present(path))
        {
            if (setup) throw new InvalidOperationException("Protected Auth setup record is missing.");
            return null;
        }
        _ = RequirePrivate(path, false);
        if (new FileInfo(path).Length is < 1 or > 16384)
            throw new InvalidOperationException("Local administrator authorization state invalid.");
        var value = JsonSerializer.Deserialize<Pending>(File.ReadAllBytes(path));
        if (value is null || value.StoreId != _id || value.ClientId != _client ||
            value.Origin != _origin.AbsoluteUri || setup != (value.SetupSchema is not null))
            throw new InvalidOperationException("Local administrator authorization scope differs.");
        return value;
    }

    private void Save(Pending value, bool setup = false, bool fresh = false)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        var path = StatePath(setup);
        if (Present(path)) _ = RequirePrivate(path, false);
        var temporary = Path.Combine(_control, ".admin-" + Guid.NewGuid().ToString("N"));
        using (var stream = new FileStream(temporary, new FileStreamOptions
        {
            Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None,
            UnixCreateMode = PrivateFile
        }))
        {
            JsonSerializer.Serialize(stream, value);
            stream.Flush(flushToDisk: true);
        }
        File.Move(temporary, path, overwrite: !fresh);
        if (setup) ProjectAuthLocalLifecycle.SyncDirectory(_control);
    }

    private static string Hash(string challenge) =>
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(challenge)));

    private static bool ChallengeFormat(string value) => value.Length == 64 &&
        value.All(ch => ch is >= '0' and <= '9' or >= 'a' and <= 'f');

    private bool Live(Pending? pending, string phase, DateTimeOffset now) =>
        pending is not null && pending.Phase == phase &&
        pending.Expires > now.ToUnixTimeSeconds() &&
        pending.Expires <= now.AddMinutes(10).ToUnixTimeSeconds() &&
        !Store(pending.SetupSchema is not null).HasAnyAccounts();

    private void VerifyLocalProof()
    {
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        if (_remoteScope is null)
            ProjectAuthLocalKeyRing.VerifyExisting(_keys, _id, _origin, proof);
        else
            ProjectAuthRemoteKeyRing.VerifyExisting(_keys, _remoteScope, proof);
    }

    internal void PrepareSetup()
    {
        using var fence = Acquire();
        var schema = _remoteScope is null
            ? ProjectAuthStore.ReadEmptyLocalSetupSchema(_db, _id)
            : ProjectAuthStore.ReadEmptyRemoteSetupSchema(_db, _remoteScope);
        Save(new(_id, _client, _origin.AbsoluteUri, "prepared", "", "", 0, null, schema),
            setup: true, fresh: true);
    }

    private void RequireFreshSetup(Pending pending)
    {
        var current = _remoteScope is null
            ? ProjectAuthLocalLifecycle.SetupScope.From(_config)
            : ProjectAuthLocalLifecycle.SetupScope.FromRemote(_config,
                ProjectAuthRemoteScope.FromConfiguration(_config));
        if (_scope != current ||
            pending.Phase is not ("prepared" or "armed" or "challenged" or "captured") ||
            pending.PolicyBinding is not null || pending.PolicyVersion is not null ||
            (_remoteScope is null
                ? ProjectAuthStore.ReadEmptyLocalSetupSchema(_db, _id)
                : ProjectAuthStore.ReadEmptyRemoteSetupSchema(_db, _remoteScope)) != pending.SetupSchema)
            throw new InvalidOperationException("Protected Auth setup is not capture-eligible or its fresh schema changed.");
        VerifyLocalProof();
    }

    // Read-only observation for the host-held lifecycle driver. It does not
    // acquire or grant write custody and never exposes captured identity data.
    internal ProjectAuthRemoteEvidence ObserveRemoteEvidence(bool maintenance)
    {
        if (_remoteScope is null)
            throw new InvalidOperationException("Explicit remote Auth scope is required.");
        var data = Path.GetDirectoryName(_db)!;
        _ = RequirePrivate(data, true);
        _ = RequirePrivate(_db, false);
        _ = RequirePrivate(Path.Combine(data, "runtime.lock"), false);
        _ = RequirePrivate(_keys, true);
        _ = RequirePrivate(_proof, false);
        ProjectAuthLocalLifecycle.RefuseSidecars(_db);
        if (!ProjectAuthLocalLifecycle.HasRemoteSetupFence(_config, _remoteScope) ||
            !ProjectAuthStore.HasProtectedRemoteIdentity(_db, _remoteScope))
            throw new InvalidOperationException("Remote Auth evidence has an inconsistent runtime fence or store.");
        var pending = Read(setup: true)!;
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        var verified = ProjectAuthRemoteKeyRing.Observe(_keys, _remoteScope, proof, maintenance);
        using var connection = new Microsoft.Data.Sqlite.SqliteConnection(
            new Microsoft.Data.Sqlite.SqliteConnectionStringBuilder
            {
                DataSource = _db, Mode = Microsoft.Data.Sqlite.SqliteOpenMode.ReadOnly, Pooling = false,
            }.ToString());
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = "SELECT COUNT(*) FROM main.accounts;";
        var accounts = Convert.ToInt32(command.ExecuteScalar(),
            System.Globalization.CultureInfo.InvariantCulture);
        return new ProjectAuthRemoteEvidence(_remoteScope.IdentitySha256, accounts,
            pending.Phase, _remoteScope.StoreId, verified.EarliestExpiry, verified.KeyCount);
    }

    // The caller has already verified the exact source inventory digest and
    // original enrollment-setup.json bytes. Preserve only the historical
    // setup-schema binding, not a capture, identity challenge or credential.
    internal static string ValidateReviewedRecoverySetup(byte[] bytes, ProjectAuthRemoteScope source,
        string sourceClientId, ProjectAuthApplicationPolicy policy)
    {
        if (bytes.Length is < 1 or > 16384)
            throw new InvalidOperationException("Reviewed source setup is malformed.");
        var record = JsonSerializer.Deserialize<Pending>(bytes);
        if (record is null || record.StoreId != source.StoreId || record.ClientId != sourceClientId ||
            record.Origin != new Uri(source.PublicOrigin + "/").AbsoluteUri ||
            record.Phase != "enrolled" || record.PolicyBinding != policy.BindingId ||
            record.PolicyVersion != policy.Version || record.Identity is not null ||
            record.CaptureId is not null || record.Attempt != "" || record.ChallengeHash != "" ||
            string.IsNullOrWhiteSpace(record.SetupSchema))
            throw new InvalidOperationException("Exact completed source enrollment required for isolated recovery.");
        return record.SetupSchema;
    }

    internal void ReconstructReviewedCompletedSetup(string setupSchema, ProjectAuthApplicationPolicy policy)
    {
        if (_remoteScope is null || string.IsNullOrWhiteSpace(setupSchema) ||
            Present(StatePath(setup: false)) || Present(StatePath(setup: true)))
            throw new InvalidOperationException("Fresh destination completed-setup record required.");
        using var fence = Acquire();
        VerifyLocalProof();
        Save(new Pending(_id, _client, _origin.AbsoluteUri, "enrolled", "", "", 0, null,
            setupSchema, PolicyBinding: policy.BindingId, PolicyVersion: policy.Version),
            setup: true, fresh: true);
        VerifyCompletedSetup(policy);
    }

    internal void VerifyCaptureSetup() => RequireFreshSetup(Read(setup: true)!);

    internal void VerifyCompletedSetup(ProjectAuthApplicationPolicy? policy)
    {
        var pending = Read(setup: true)!;
        if (policy is null || pending.Phase != "enrolled" || pending.PolicyBinding != policy.BindingId ||
            pending.PolicyVersion != policy.Version)
            throw new InvalidOperationException("Protected local Auth requires completed setup and the exact enrolled policy.");
    }

    internal void VerifyRemoteEnrolledSetup(ProjectAuthApplicationPolicy policy)
    {
        if (_remoteScope is null)
            throw new InvalidOperationException("Explicit remote Auth scope is required.");
        VerifyCompletedSetup(policy);
        VerifyLocalProof();
        _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(_db, _remoteScope, policy);
    }

    /// <summary>
    /// Verify completed setup from separate read-only data and control mounts.
    /// The caller must establish stopped custody; verification never grants it.
    /// </summary>
    public static void VerifyEnrolledSetup(IConfiguration configuration, ProjectAuthApplicationPolicy policy)
    {
        ProjectAuthStore.ValidateApplicationPolicy(policy);
        var setup = new ProjectAuthLocalAdministrator(configuration);
        static void RequireRoot(string path)
        {
            for (DirectoryInfo? current = new(path); current is not null; current = current.Parent)
                if (!current.Exists || current.LinkTarget is not null)
                    throw new InvalidOperationException("Local Auth verification requires unlinked roots.");
        }
        var data = Path.GetDirectoryName(setup._db)!;
        if (setup._db != Path.Combine(data, "project.sqlite") ||
            setup._keys != Path.Combine(data, "keys") ||
            setup._control.StartsWith(data + "/", StringComparison.Ordinal) ||
            data.StartsWith(setup._control + "/", StringComparison.Ordinal))
            throw new InvalidOperationException("Local Auth verification requires separate exact data and control roots.");
        RequireRoot(data);
        RequireRoot(setup._control);
        var dataRoot = setup.RequirePrivate(data, true);
        var controlRoot = setup.RequirePrivate(setup._control, true);
        if (dataRoot == controlRoot)
            throw new InvalidOperationException("Local Auth verification requires separate data and control roots.");
        _ = setup.RequirePrivate(setup._db, false);
        _ = setup.RequirePrivate(Path.Combine(data, "runtime.lock"), false);
        _ = setup.RequirePrivate(setup._proof, false);
        ProjectAuthLocalLifecycle.RefuseSidecars(setup._db);
        if (!ProjectAuthLocalLifecycle.HasSetupFence(configuration) ||
            !ProjectAuthStore.HasProtectedLocalIdentity(setup._db, setup._id))
            throw new InvalidOperationException("Protected Auth setup identity does not match its runtime fence.");
        setup.VerifyCompletedSetup(policy);
        setup.VerifyLocalProof();
        _ = ProjectAuthStore.OpenWithApplicationPolicy(setup._db, policy, setup._id);
    }

    /// <summary>Call only from the explicitly invoked local operator command.</summary>
    public string Arm(DateTimeOffset now)
    {
        using var custody = AcquireCustody();
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        VerifyLocalProof();
        var setup = custody.ProtectedSetup;
        var previous = Read(setup);
        if (setup)
        {
            custody.RequireCaptureAdministrator(_scope);
            RequireFreshSetup(previous!);
            if (previous!.Phase != "prepared" && previous.Expires > now.ToUnixTimeSeconds())
                throw new InvalidOperationException("Protected Auth setup already has a live attempt.");
        }
        else if (Present(StatePath(setup: true)))
            throw new InvalidOperationException("Protected Auth setup record has no matching runtime fence.");
        if (Store(setup).HasAnyAccounts())
            throw new InvalidOperationException("First administrator already provisioned.");
        var challenge = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();
        Save(new Pending(_id, _client, _origin.AbsoluteUri, "armed", Hash(challenge), "",
            now.AddMinutes(10).ToUnixTimeSeconds(), null, previous?.SetupSchema), setup);
        return challenge;
    }

    /// <summary>Only a matching one-use local challenge starts an OIDC attempt.</summary>
    public string? Begin(string challenge, DateTimeOffset now)
    {
        if (!ChallengeFormat(challenge)) return null;
        using var custody = AcquireCustody();
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        var setup = custody.ProtectedSetup;
        if (setup) custody.RequireCaptureAdministrator(_scope);
        var pending = Read(setup);
        if (setup) RequireFreshSetup(pending!);
        if (!Live(pending, "armed", now) || pending!.ChallengeHash != Hash(challenge))
            return null;
        var attempt = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();
        Save(pending with { Phase = "challenged", ChallengeHash = "", Attempt = attempt }, setup);
        return attempt;
    }

    /// <summary>Trusted OIDC callback only; this operation creates no account or session.</summary>
    public bool CaptureVerifiedIdentity(string attempt, VerifiedGoogleIdentity identity, DateTimeOffset now)
    {
        if (!ChallengeFormat(attempt) || identity.Issuer != "https://accounts.google.com" ||
            !identity.EmailVerified || string.IsNullOrWhiteSpace(identity.Subject) ||
            identity.Subject.Length > 512 || string.IsNullOrWhiteSpace(identity.Email) ||
            identity.Email.Length > 254 || identity.Subject.Any(char.IsControl) ||
            identity.Email.Any(char.IsControl))
            return false;
        using var custody = AcquireCustody();
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        var setup = custody.ProtectedSetup;
        if (setup) custody.RequireCaptureAdministrator(_scope);
        var pending = Read(setup);
        if (setup) RequireFreshSetup(pending!);
        if (!Live(pending, "challenged", now) || pending!.Attempt != attempt)
            return false;
        Save(pending with { Phase = "captured", Attempt = "", Identity = identity,
            CaptureId = setup ? Guid.NewGuid().ToString("N") : null }, setup);
        return true;
    }

    /// <summary>Get the opaque selection for the captured setup identity; it is not authorization.</summary>
    public string? GetSetupCaptureId(DateTimeOffset now)
    {
        using var custody = AcquireCustody();
        using var fence = Acquire();
        custody.RevalidateAdministrator();
        if (!custody.ProtectedSetup)
            throw new InvalidOperationException("Protected local Auth setup is required.");
        var pending = Read(setup: true)!;
        if (pending.Phase != "captured") return null;
        RequireFreshSetup(pending);
        return Live(pending, "captured", now) && pending.Identity is not null ? pending.CaptureId : null;
    }

    // Read the exact captured identity only under an existing stopped remote
    // maintenance lease. No account or grant is created by this observation.
    internal ProjectAuthRemoteCaptureSelection? ReadStoppedRemoteCapture(
        ProjectAuthLocalLifecycle maintenance, DateTimeOffset now)
    {
        if (_remoteScope is null)
            throw new InvalidOperationException("Explicit remote Auth scope is required.");
        maintenance.RequireStoppedSetup(_scope);
        if (!maintenance.ProtectedSetup)
            throw new InvalidOperationException("Protected remote Auth setup is required.");
        using var fence = Acquire();
        var pending = Read(setup: true)!;
        if (pending.Phase != "captured") return null;
        RequireFreshSetup(pending);
        if (!Live(pending, "captured", now) || pending.Identity is null || pending.CaptureId is null)
            return null;
        return new ProjectAuthRemoteCaptureSelection(pending.CaptureId, pending.Identity);
    }

    internal static FileStream AcquireRemoteMaintenanceFence(
        IConfiguration configuration, ProjectAuthRemoteScope scope) =>
        CreateRemote(configuration, scope).Acquire();

    /// <summary>Consume only the selected verified capture under stopped maintenance custody.</summary>
    public bool ConfirmAndEnroll(ProjectAuthLocalLifecycle maintenance, ProjectAuthApplicationPolicy policy,
        string expectedCaptureId, ProjectAuthApplicationSchemaProvisioner provision,
        Func<VerifiedGoogleIdentity, bool> humanConfirm, Func<DateTimeOffset> clock)
    {
        ArgumentNullException.ThrowIfNull(maintenance);
        ArgumentNullException.ThrowIfNull(provision);
        ArgumentNullException.ThrowIfNull(humanConfirm);
        ArgumentNullException.ThrowIfNull(clock);
        ProjectAuthStore.ValidateApplicationPolicy(policy);
        if (!Guid.TryParseExact(expectedCaptureId, "N", out var captureId) ||
            captureId == Guid.Empty || captureId.ToString("N") != expectedCaptureId)
            return false;
        maintenance.RequireStoppedSetup(_scope);
        if (!maintenance.ProtectedSetup)
            throw new InvalidOperationException("Protected local Auth setup is required.");
        using var fence = Acquire();
        var pending = Read(setup: true)!;
        if (pending.Phase != "captured" || pending.CaptureId != expectedCaptureId || pending.Identity is null)
            return false;
        RequireFreshSetup(pending);
        if (!Live(pending, "captured", clock()) || !humanConfirm(pending.Identity)) return false;
        var now = clock();
        maintenance.RequireStoppedSetup(_scope);
        if (Read(setup: true) != pending || !Live(pending, "captured", now)) return false;
        RequireFreshSetup(pending);
        var spent = pending with { Phase = "spent", Identity = null, CaptureId = null,
            Attempt = "", ChallengeHash = "" };
        Save(spent, setup: true);
        var identity = pending.Identity;
        Store(setup: true).BootstrapAdministrator(identity.Issuer, identity.Subject, identity.Email, now);
        if (_remoteScope is null)
            _ = ProjectAuthStore.EnrollLocalApplicationPolicy(_db, _id, policy,
                identity.Issuer, identity.Subject, provision);
        else
            _ = ProjectAuthStore.EnrollRemoteApplicationPolicy(_db, _remoteScope, policy,
                identity.Issuer, identity.Subject, provision);
        maintenance.RequireStoppedSetup(_scope);
        VerifyLocalProof();
        if (_remoteScope is null)
            _ = ProjectAuthStore.OpenWithApplicationPolicy(_db, policy, _id);
        else
            _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(_db, _remoteScope, policy);
        Save(spent with { Phase = "enrolled", PolicyBinding = policy.BindingId, PolicyVersion = policy.Version },
            setup: true);
        return true;
    }

    /// <summary>Local terminal confirmation only, with exclusive one-shot consumption.</summary>
    public bool Confirm(Func<VerifiedGoogleIdentity, bool> humanConfirm, Func<DateTimeOffset> clock)
    {
        using var custody = AcquireCustody();
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        if (custody.ProtectedSetup || Present(StatePath(setup: true)))
            throw new InvalidOperationException("Protected Auth setup requires stopped application-policy enrollment.");
        VerifyLocalProof();
        var pending = Read();
        if (!Live(pending, "captured", clock()) || pending!.Identity is null)
            return false;
        if (!humanConfirm(pending.Identity)) return false;
        var now = clock();
        custody.RevalidateAdministrator();
        VerifyLocalProof();
        if (Read() != pending || !Live(pending, "captured", now)) return false;
        var identity = pending.Identity;
        // Consume BEFORE the atomic zero-account transaction. An interruption
        // cannot replay the grant. Explicit rearm is safe only if no account exists.
        Save(pending with { Phase = "spent", Identity = null, Attempt = "", ChallengeHash = "" });
        Store().BootstrapAdministrator(identity.Issuer, identity.Subject, identity.Email, now);
        return true;
    }

    private ProjectAuthLocalLifecycle AcquireCustody() => _remoteScope is null
        ? ProjectAuthLocalLifecycle.AcquireAdministrator(_config)
        : ProjectAuthLocalLifecycle.AcquireRemoteAdministrator(_config, _remoteScope);
}
