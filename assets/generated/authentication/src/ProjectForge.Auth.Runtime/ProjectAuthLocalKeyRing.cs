using System.Security.Cryptography;
using System.Text;
using System.Globalization;
using System.Net;
using Microsoft.AspNetCore.DataProtection;
using Microsoft.AspNetCore.DataProtection.KeyManagement;
using Microsoft.Extensions.DependencyInjection;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// Local-only initialization and startup proof for an explicitly owned key directory.
/// The caller must hold the exclusive checkout/volume setup boundary and keep the
/// returned proof in independently bound private checkout configuration, not in
/// the replaceable key volume. No existing directory or proof is repaired here.
/// This is not the Production recovery protocol.
/// </summary>
public static class ProjectAuthLocalKeyRing
{
    private const string Purpose = "ProjectForge.Auth.LocalKeyRing.v1";
    private const UnixFileMode SharedAccess = UnixFileMode.GroupRead | UnixFileMode.GroupWrite |
        UnixFileMode.GroupExecute | UnixFileMode.OtherRead | UnixFileMode.OtherWrite |
        UnixFileMode.OtherExecute;

    internal static string ApplicationName(Uri origin) =>
        "ProjectForge.Auth." + Convert.ToHexString(SHA256.HashData(
            Encoding.UTF8.GetBytes(origin.GetLeftPart(UriPartial.Authority))));

    internal static void RequireLocalIdentity(string storeId, Uri origin)
    {
        if (!Guid.TryParseExact(storeId, "N", out var id) || id == Guid.Empty ||
            !string.Equals(storeId, id.ToString("N"), StringComparison.Ordinal) ||
            !IsCanonicalLocalOrigin(origin))
            throw new InvalidOperationException("Exact local checkout identity and canonical HTTPS root origin required.");
    }

    private static bool IsCanonicalLocalOrigin(Uri origin)
    {
        if (origin is null || !origin.IsAbsoluteUri ||
            origin.Scheme != Uri.UriSchemeHttps ||
            origin.AbsolutePath != "/" ||
            origin.Query.Length != 0 || origin.Fragment.Length != 0 ||
            origin.UserInfo.Length != 0 ||
            origin.HostNameType != UriHostNameType.Dns ||
            !string.Equals(origin.IdnHost, origin.Host, StringComparison.Ordinal) ||
            IPAddress.TryParse(origin.Host, out _) ||
            !IsLowercaseAsciiDnsHost(origin.Host))
            return false;

        var original = origin.OriginalString;
        var schemeSeparator = original.IndexOf("://", StringComparison.Ordinal);
        if (schemeSeparator != Uri.UriSchemeHttps.Length ||
            !string.Equals(original[..schemeSeparator], Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase))
            return false;

        var authorityAndPath = original[(schemeSeparator + 3)..];
        var authorityEnd = authorityAndPath.IndexOfAny(['/', '?', '#']);
        var authority = authorityEnd < 0 ? authorityAndPath : authorityAndPath[..authorityEnd];
        if (authority.Length == 0 || authority.Contains('@'))
            return false;
        var suffix = authorityEnd < 0 ? string.Empty : authorityAndPath[authorityEnd..];
        if (suffix.Length != 0 && suffix != "/")
            return false;

        var colon = authority.LastIndexOf(':');
        var rawHost = colon < 0 ? authority : authority[..colon];
        if (!string.Equals(rawHost, origin.Host, StringComparison.Ordinal))
            return false;

        if (colon < 0)
            return origin.IsDefaultPort;

        var rawPort = authority[(colon + 1)..];
        return int.TryParse(rawPort, NumberStyles.None, CultureInfo.InvariantCulture, out var port) &&
            port is >= 1024 and <= 65535 &&
            string.Equals(rawPort, port.ToString(CultureInfo.InvariantCulture), StringComparison.Ordinal) &&
            origin.Port == port;
    }

    private static bool IsLowercaseAsciiDnsHost(string host)
    {
        if (host.Length is < 1 or > 253 || host.EndsWith(".", StringComparison.Ordinal))
            return false;
        foreach (var label in host.Split('.'))
        {
            if (label.Length is < 1 or > 63 || label[0] == '-' || label[^1] == '-')
                return false;
            foreach (var character in label)
                if (!(character is >= 'a' and <= 'z' or >= '0' and <= '9' or '-'))
                    return false;
        }
        return true;
    }

    private static DirectoryInfo RequirePrivateDirectory(string path)
    {
        // The supported local Compose application runs in Linux. Refuse
        // this candidate mode on an unqualified native filesystem.
        if (!OperatingSystem.IsLinux() || !Path.IsPathFullyQualified(path))
            throw new InvalidOperationException("Local Auth keyring requires an absolute Linux directory.");
        var directory = new DirectoryInfo(path);
        for (DirectoryInfo? entry = directory; entry is not null; entry = entry.Parent)
            if (!entry.Exists || entry.LinkTarget is not null)
                throw new InvalidOperationException("Local Auth keyring directory is missing or linked.");
        if ((File.GetUnixFileMode(directory.FullName) & SharedAccess) != 0)
            throw new InvalidOperationException("Local Auth keyring directory must be private.");
        return directory;
    }

    private static string Inventory(DirectoryInfo directory) => Digest(Entries(directory));

    private static string Digest(SortedDictionary<string, string> entries) =>
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(
            string.Concat(entries.Select(entry => entry.Key + ":" + entry.Value + "\n")))));

    private static SortedDictionary<string, string> Entries(DirectoryInfo directory)
    {
        if (!OperatingSystem.IsLinux())
            throw new InvalidOperationException("Local Auth key inventory requires Linux.");
        var entries = directory.EnumerateFileSystemInfos().OrderBy(x => x.Name, StringComparer.Ordinal).ToArray();
        if (entries.Length is < 1 or > 128)
            throw new InvalidOperationException("Local Auth keyring is empty or outside reviewed bounds.");
        var content = new SortedDictionary<string, string>(StringComparer.Ordinal);
        foreach (var entry in entries)
        {
            // Candidate v1 has only Data Protection key XML files. A changed
            // inventory (including any revocation/rotation) requires explicit
            // maintenance; never silently attest a new set at ordinary start.
            if (entry is not FileInfo file || file.LinkTarget is not null ||
                !file.Name.StartsWith("key-", StringComparison.Ordinal) ||
                !file.Name.EndsWith(".xml", StringComparison.Ordinal) ||
                !Guid.TryParseExact(file.Name[4..^4], "D", out _) ||
                file.Length is < 1 or > 1048576 ||
                (File.GetUnixFileMode(file.FullName) & SharedAccess) != 0)
                throw new InvalidOperationException("Local Auth keyring contains an unsafe or unqualified entry.");
            using var stream = new FileStream(file.FullName, FileMode.Open, FileAccess.Read, FileShare.Read);
            content.Add(file.Name, Convert.ToHexString(SHA256.HashData(stream)));
        }
        return content;
    }

    private static ServiceProvider Provider(DirectoryInfo directory, Uri origin)
    {
        var services = new ServiceCollection();
        services.AddDataProtection().PersistKeysToFileSystem(directory)
            .SetApplicationName(ApplicationName(origin)).DisableAutomaticKeyGeneration();
        return services.BuildServiceProvider();
    }

    /// <summary>Explicit first setup only. A partial failure is a recovery blocker.</summary>
    public static string InitializeFresh(string keysPath, string storeId, Uri origin)
    {
        RequireLocalIdentity(storeId, origin);
        return InitializeFreshBound(keysPath, origin, Purpose, storeId);
    }

    internal static string InitializeFreshBound(
        string keysPath, Uri origin, string purpose, string binding)
    {
        if (string.IsNullOrWhiteSpace(purpose) || string.IsNullOrWhiteSpace(binding))
            throw new InvalidOperationException("Exact Auth keyring proof scope required.");
        var directory = RequirePrivateDirectory(keysPath);
        if (directory.EnumerateFileSystemInfos().Any())
            throw new InvalidOperationException("Fresh keyring initialization requires an empty owned directory.");
        using var services = Provider(directory, origin);
        var now = DateTimeOffset.UtcNow;
        services.GetRequiredService<IKeyManager>().CreateNewKey(now.AddMinutes(-1), now.AddDays(90));
        var inventory = Inventory(directory);
        var protectedProof = services.GetRequiredService<IDataProtectionProvider>()
            .CreateProtector(purpose).Protect(binding + ":" + inventory);
        var proof = inventory + "." + protectedProof;
        _ = VerifyBound(keysPath, origin, proof, purpose, binding, maintenance: false);
        return proof;
    }

    /// <summary>Verify exact existing key material without generation or mutation.</summary>
    public static void VerifyExisting(string keysPath, string storeId, Uri origin, string proof) =>
        _ = VerifyExistingUntil(keysPath, storeId, origin, proof);

    internal static DateTimeOffset VerifyExistingUntil(string keysPath, string storeId, Uri origin, string proof) =>
        Verify(keysPath, storeId, origin, proof, maintenance: false);

    internal static void VerifyForMaintenance(string keysPath, string storeId, Uri origin, string proof) =>
        _ = Verify(keysPath, storeId, origin, proof, maintenance: true);

    private static DateTimeOffset Verify(string keysPath, string storeId, Uri origin, string proof, bool maintenance)
    {
        RequireLocalIdentity(storeId, origin);
        return VerifyBound(keysPath, origin, proof, Purpose, storeId, maintenance);
    }

    internal static DateTimeOffset VerifyBound(
        string keysPath, Uri origin, string proof, string purpose, string binding, bool maintenance) =>
        VerifyBoundInventory(keysPath, origin, proof, purpose, binding, maintenance).EarliestExpiry;

    internal static (DateTimeOffset EarliestExpiry, int KeyCount) VerifyBoundInventory(
        string keysPath, Uri origin, string proof, string purpose, string binding, bool maintenance)
    {
        if (string.IsNullOrWhiteSpace(purpose) || string.IsNullOrWhiteSpace(binding))
            throw new InvalidOperationException("Exact Auth keyring proof scope required.");
        if (string.IsNullOrWhiteSpace(proof) || proof.Length > 8192)
            throw new InvalidOperationException("Independently retained local Auth keyring proof required.");
        var directory = RequirePrivateDirectory(keysPath);
        var entries = Entries(directory);
        var inventory = Digest(entries);
        // Reject changed bytes before asking the key manager to parse them.
        // The clear digest is only a precheck; the encrypted proof below
        // authenticates the expected digest and store identity.
        if (!proof.StartsWith(inventory + ".", StringComparison.Ordinal))
            throw new InvalidOperationException("Local Auth keyring inventory mismatch.");
        using var services = Provider(directory, origin);
        try
        {
            var now = DateTimeOffset.UtcNow;
            var active = services.GetRequiredService<IKeyManager>().GetAllKeys()
                .Where(k => !k.IsRevoked && k.ActivationDate <= now && k.ExpirationDate > now)
                .Select(k => k.ExpirationDate).ToArray();
            if (!maintenance && active.Length == 0)
                throw new InvalidOperationException("Local Auth keyring requires explicit key maintenance.");
            var actual = services.GetRequiredService<IDataProtectionProvider>()
                .CreateProtector(purpose).Unprotect(proof[65..]);
            if (!string.Equals(actual, binding + ":" + inventory, StringComparison.Ordinal) ||
                !string.Equals(inventory, Inventory(directory), StringComparison.Ordinal))
                throw new InvalidOperationException("Local Auth keyring identity or inventory mismatch.");
            // Conservative deadline: stop accepting new requests before any
            // active key in the verified set expires. Maintenance may verify
            // an expired but still authentic old proof for explicit rotation.
            return (active.Length == 0 ? now : active.Min(), entries.Count);
        }
        catch (CryptographicException)
        {
            // Do not disclose protected material or provider exception text.
            throw new InvalidOperationException("Local Auth keyring proof could not be verified.");
        }
    }

    private static FileInfo RequireProofFile(string path)
    {
        if (!OperatingSystem.IsLinux() || !Path.IsPathFullyQualified(path))
            throw new InvalidOperationException("An absolute private Linux proof file is required.");
        var file = new FileInfo(path);
        _ = RequirePrivateDirectory(file.DirectoryName!);
        if (!file.Exists || file.LinkTarget is not null || file.Length is < 1 or > 8192 ||
            (File.GetUnixFileMode(file.FullName) & SharedAccess) != 0)
            throw new InvalidOperationException("Local Auth proof file is missing, linked or not private.");
        return file;
    }

    public static string ReadProofFile(string path) => File.ReadAllText(RequireProofFile(path).FullName);

    /// <summary>
    /// Explicit offline maintenance only. The caller owns the exclusive
    /// checkout/runtime/volume boundary, confirms backup and stops all writers.
    /// The proof file must be on independently protected checkout storage.
    /// Adds exactly one key, never deletes prior keys, and atomically replaces
    /// the proof file after validating the successor. Interruption between
    /// volume and proof writes fails closed; no automatic reset or repair.
    /// </summary>
    public static void RotateExisting(string keysPath, string storeId, Uri origin, string proofPath)
    {
        RequireLocalIdentity(storeId, origin);
        _ = RotateBound(keysPath, origin, proofPath, Purpose, storeId);
    }

    // Shared additive algorithm; the remote caller must retain exact stopped
    // lifecycle custody and a verified independent backup before entering.
    internal static (DateTimeOffset EarliestExpiry, int KeyCount) RotateBound(
        string keysPath, Uri origin, string proofPath, string purpose, string binding)
    {
        if (!OperatingSystem.IsLinux())
            throw new InvalidOperationException("Local Auth key maintenance requires Linux.");
        var directory = RequirePrivateDirectory(keysPath);
        var file = RequireProofFile(proofPath);
        var relative = Path.GetRelativePath(directory.FullName, file.FullName);
        if (relative != ".." && !relative.StartsWith("../", StringComparison.Ordinal))
            throw new InvalidOperationException("Keyring proof must be outside the replaceable keyring directory.");
        var oldProof = ReadProofFile(file.FullName);
        _ = VerifyBound(keysPath, origin, oldProof, purpose, binding, maintenance: true);
        var before = Entries(directory);
        if (before.Count >= 128)
            throw new InvalidOperationException("Local Auth keyring requires reviewed retention maintenance.");
        using (var services = Provider(directory, origin))
        {
            var now = DateTimeOffset.UtcNow;
            services.GetRequiredService<IKeyManager>().CreateNewKey(now.AddMinutes(-1), now.AddDays(90));
        }
        var after = Entries(directory);
        if (after.Count != before.Count + 1 ||
            before.Any(item => !after.TryGetValue(item.Key, out var hash) || hash != item.Value))
            throw new InvalidOperationException("Local Auth rotation did not preserve prior keys.");
        // Persist the new key before replacing its independently retained
        // proof. A partial write remains a recovery HOLD, never a repair.
        var added = after.Keys.Single(name => !before.ContainsKey(name));
        using (var key = new FileStream(Path.Combine(directory.FullName, added),
            FileMode.Open, FileAccess.ReadWrite, FileShare.None))
            key.Flush(flushToDisk: true);
        ProjectAuthLocalLifecycle.SyncDirectory(directory.FullName);
        var inventory = Digest(after);
        string proof;
        using (var services = Provider(directory, origin))
        {
            proof = inventory + "." + services.GetRequiredService<IDataProtectionProvider>()
                .CreateProtector(purpose).Protect(binding + ":" + inventory);
        }
        _ = VerifyBound(keysPath, origin, proof, purpose, binding, maintenance: false);
        if (!string.Equals(ReadProofFile(file.FullName), oldProof, StringComparison.Ordinal))
            throw new InvalidOperationException("Local Auth proof changed during maintenance; recovery required.");

        var temporary = Path.Combine(file.DirectoryName!, ".pf-proof-" + Guid.NewGuid().ToString("N"));
        try
        {
            using (var stream = new FileStream(temporary, new FileStreamOptions
            {
                Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None,
                UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite
            }))
            {
                stream.Write(Encoding.UTF8.GetBytes(proof));
                stream.Flush(flushToDisk: true);
            }
            // Same directory rename, never truncate the prior proof in place.
            // Not a cross-volume transaction: crash recovery must compare both.
            File.Move(temporary, file.FullName, overwrite: true);
            ProjectAuthLocalLifecycle.SyncDirectory(file.DirectoryName!);
            var expiry = VerifyBound(keysPath, origin, ReadProofFile(file.FullName),
                purpose, binding, maintenance: false);
            return (expiry, after.Count);
        }
        finally
        {
            if (File.Exists(temporary)) File.Delete(temporary);
        }
    }
}
