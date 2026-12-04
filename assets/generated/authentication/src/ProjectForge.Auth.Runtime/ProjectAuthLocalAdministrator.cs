using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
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
    private static readonly Uri Origin = new("https://localhost/");
    private const UnixFileMode PrivateFile = UnixFileMode.UserRead | UnixFileMode.UserWrite;
    private readonly string _id, _client, _db, _keys, _proof, _control, _lock, _state;
    private readonly IConfiguration _config;
    private readonly uint _uid;

    private sealed record Pending(string StoreId, string ClientId, string Origin,
        string Phase, string ChallengeHash, string Attempt, long Expires,
        VerifiedGoogleIdentity? Identity);

    public ProjectAuthLocalAdministrator(IConfiguration config)
    {
        if (!OperatingSystem.IsLinux() || (_uid = ProjectAuthRecoveryAdmission.EffectiveUid()) == 0)
            throw new InvalidOperationException("Local administrator authorization requires a nonroot Linux owner.");
        _config = config;
        _id = config[Prefix + "LocalStoreId"] ?? "";
        _client = config[Prefix + "Google:ClientId"] ?? "";
        _db = config[Prefix + "DbPath"] ?? "";
        _keys = config[Prefix + "DataProtectionKeysPath"] ?? "";
        _proof = config[Prefix + "LocalKeyRingProofFile"] ?? "";
        if (!Uri.TryCreate(config[Prefix + "PublicOrigin"], UriKind.Absolute, out var origin) ||
            string.IsNullOrWhiteSpace(_client) || _client.Length > 1024 ||
            !Path.IsPathFullyQualified(_db) || !Path.IsPathFullyQualified(_keys) ||
            !Path.IsPathFullyQualified(_proof) ||
            config[Prefix + "LocalKeyRingProof"] is not null ||
            config.GetValue<bool>(Prefix + "Passkeys:Enabled") ||
            config.GetSection(Prefix + "Recovery").GetChildren().Any())
            throw new InvalidOperationException("Exact local administrator authorization scope required.");
        ProjectAuthLocalKeyRing.RequireLocalIdentity(_id, origin);
        _control = Path.GetDirectoryName(_proof)!;
        if (_proof != Path.Combine(_control, "keyring.proof") ||
            _db == _proof || _control == Path.GetDirectoryName(_db))
            throw new InvalidOperationException("Independent local administrator control root required.");
        _lock = Path.Combine(_control, "administrator.lock");
        _state = Path.Combine(_control, "administrator.json");
        RequirePrivate(_control, true);
        RequirePrivate(_lock, false);
    }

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
            if (ProjectAuthRecoveryAdmission.ReadIdentity(
                    stream.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != expected ||
                RequirePrivate(_lock, false) != expected || stream.Length != 32)
                throw new InvalidOperationException("Local administrator fence substituted.");
            var bytes = new byte[32];
            stream.ReadExactly(bytes);
            if (Encoding.UTF8.GetString(bytes) != _id)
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

    private ProjectAuthStore Store() => ProjectAuthStore.OpenExistingLocalStore(_db, _id);

    private Pending? Read()
    {
        if (!File.Exists(_state) && new FileInfo(_state).LinkTarget is null)
            return null;
        _ = RequirePrivate(_state, false);
        if (new FileInfo(_state).Length is < 1 or > 16384)
            throw new InvalidOperationException("Local administrator authorization state invalid.");
        var value = JsonSerializer.Deserialize<Pending>(File.ReadAllBytes(_state));
        if (value is null || value.StoreId != _id || value.ClientId != _client ||
            value.Origin != Origin.AbsoluteUri)
            throw new InvalidOperationException("Local administrator authorization scope differs.");
        return value;
    }

    private void Save(Pending value)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        if (File.Exists(_state) || new FileInfo(_state).LinkTarget is not null)
            _ = RequirePrivate(_state, false);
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
        File.Move(temporary, _state, overwrite: true);
    }

    private static string Hash(string challenge) =>
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(challenge)));

    private static bool ChallengeFormat(string value) => value.Length == 64 &&
        value.All(ch => ch is >= '0' and <= '9' or >= 'a' and <= 'f');

    private bool Live(Pending? pending, string phase, DateTimeOffset now) =>
        pending is not null && pending.Phase == phase &&
        pending.Expires > now.ToUnixTimeSeconds() &&
        pending.Expires <= now.AddMinutes(10).ToUnixTimeSeconds() &&
        !Store().HasAnyAccounts();

    private void VerifyLocalProof() =>
        ProjectAuthLocalKeyRing.VerifyExisting(_keys, _id, Origin,
            ProjectAuthLocalKeyRing.ReadProofFile(_proof));

    /// <summary>Call only from the explicitly invoked local operator command.</summary>
    public string Arm(DateTimeOffset now)
    {
        using var custody = ProjectAuthLocalLifecycle.AcquireAdministrator(_config);
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        VerifyLocalProof();
        _ = Read(); // refuse foreign/corrupt evidence rather than rearm it
        if (Store().HasAnyAccounts())
            throw new InvalidOperationException("First administrator already provisioned.");
        var challenge = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();
        Save(new Pending(_id, _client, Origin.AbsoluteUri, "armed", Hash(challenge), "",
            now.AddMinutes(10).ToUnixTimeSeconds(), null));
        return challenge;
    }

    /// <summary>Only a matching one-use local challenge starts an OIDC attempt.</summary>
    public string? Begin(string challenge, DateTimeOffset now)
    {
        if (!ChallengeFormat(challenge)) return null;
        using var custody = ProjectAuthLocalLifecycle.AcquireAdministrator(_config);
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        var pending = Read();
        if (!Live(pending, "armed", now) || pending!.ChallengeHash != Hash(challenge))
            return null;
        var attempt = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();
        Save(pending with { Phase = "challenged", ChallengeHash = "", Attempt = attempt });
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
        using var custody = ProjectAuthLocalLifecycle.AcquireAdministrator(_config);
        using var lease = Acquire();
        custody.RevalidateAdministrator();
        var pending = Read();
        if (!Live(pending, "challenged", now) || pending!.Attempt != attempt)
            return false;
        Save(pending with { Phase = "captured", Attempt = "", Identity = identity });
        return true;
    }

    /// <summary>Local terminal confirmation only, with exclusive one-shot consumption.</summary>
    public bool Confirm(Func<VerifiedGoogleIdentity, bool> humanConfirm, Func<DateTimeOffset> clock)
    {
        using var custody = ProjectAuthLocalLifecycle.AcquireAdministrator(_config);
        using var lease = Acquire();
        custody.RevalidateAdministrator();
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
}
