using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

// Internal capability bound to a lifetime fence, exact policy and completed
// external+database decision. No public direct Store or boolean bypass.
internal sealed class ProjectAuthRecoveredAdmission : IDisposable
{
    private readonly IConfiguration _configuration;
    private readonly string _selectionJson;
    private readonly ProjectAuthApplicationPolicy _policy;
    private readonly ProjectAuthIsolatedRecoveryAuthority.Selection _selection;
    private readonly string _completion;
    private readonly ProjectAuthIsolatedRecoveryAuthority.ServingFence _fence;
    private readonly string _database;
    private readonly ProjectAuthRecoveryAdmission.Inode _dbIdentity;
    private readonly ProjectAuthRecoveryAdmission.Inode[] _materialRoots;
    private readonly Dictionary<string, (ProjectAuthRecoveryAdmission.Inode Identity, string Digest)> _material;
    private readonly DateTimeOffset _keyExpiry;
    private static readonly string[] MaterialRoots = ["/data", "/control", "/data/keys"];
    private static readonly string[] MaterialFiles = ["/control/keyring.proof", "/control/enrollment-setup.json"];
    private int _failed, _admitted, _disposed;
    internal ProjectAuthRecoveredAdmission(IConfiguration configuration, ProjectAuthApplicationPolicy policy,
        ProjectAuthIsolatedRecoveryAuthority.Selection selection, string completion,
        ProjectAuthIsolatedRecoveryAuthority.ServingFence fence)
    {
        _configuration = configuration;
        _selectionJson = configuration[ProjectAuthIsolatedRecoveryCommand.ServingSelectionKey]!;
        _policy = policy;
        _selection = selection;
        _completion = completion;
        _fence = fence;
        _database = configuration["ProjectForge:Authentication:DbPath"]!;
        try
        {
            _dbIdentity = ProjectAuthRecoveryAdmission.ReadIdentity(-100, _database, 0x100);
            _materialRoots = MaterialRoots.Select(path => Identity(path, true)).ToArray();
            _material = MaterialInventory();
            _keyExpiry = ProjectAuthRemoteKeyRing.VerifyExistingUntil("/data/keys", selection.Binding.Destination,
                ProjectAuthLocalKeyRing.ReadProofFile("/control/keyring.proof"));
            VerifyExternal();
            VerifyReadOnly(integrity: true);
        }
        catch { fence.Dispose(); throw; }
    }

    private static ProjectAuthRecoveryAdmission.Inode Identity(string path, bool directory)
    {
        var info = ProjectAuthRecoveryAdmission.ReadIdentity(-100, path, 0x100);
        if (info.Uid != ProjectAuthRecoveryAdmission.EffectiveUid() ||
            (info.Mode & 0xf1ff) != (directory ? 0x41c0 : 0x8180) ||
            (!directory && info.Nlink != 1))
            throw new InvalidOperationException("Recovered stable material custody changed.");
        return info;
    }

    private static Dictionary<string, (ProjectAuthRecoveryAdmission.Inode Identity, string Digest)> MaterialInventory()
    {
        // Fresh recovered profile has one independently generated DP key.
        // No automatic key generation/rotation is admitted by this lease.
        var keys = Directory.GetFileSystemEntries("/data/keys");
        if (keys.Length != 1)
            throw new InvalidOperationException("Recovered key inventory differs from the fresh reviewed profile.");
        var result = new Dictionary<string, (ProjectAuthRecoveryAdmission.Inode, string)>(StringComparer.Ordinal);
        foreach (var path in MaterialFiles.Concat(keys))
        {
            var id = Identity(path, false);
            using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
            if (stream.Length is < 1 or > 1048576 ||
                ProjectAuthRecoveryAdmission.ReadIdentity(stream.SafeFileHandle.DangerousGetHandle().ToInt32(),
                    "", 0x1000) != id)
                throw new InvalidOperationException("Recovered stable material is unsafe.");
            var digest = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(stream));
            if (Identity(path, false) != id)
                throw new InvalidOperationException("Recovered stable material changed during observation.");
            result.Add(path, (id, digest));
        }
        return result;
    }

    internal void RequirePolicy(ProjectAuthApplicationPolicy policy)
    {
        if (!ReferenceEquals(_policy, policy))
            throw new InvalidOperationException("Exact recovered runtime policy object required.");
    }

    internal void VerifyExternal(bool requireAdmitted = false)
    {
        if (Volatile.Read(ref _disposed) != 0 || Volatile.Read(ref _failed) != 0 ||
            (requireAdmitted && Volatile.Read(ref _admitted) == 0))
            throw new InvalidOperationException("Recovered runtime is not admitted or its authority is uncertain.");
        try
        {
            if (_configuration[ProjectAuthIsolatedRecoveryCommand.ServingSelectionKey] != _selectionJson ||
                ProjectAuthRemoteScope.FromConfiguration(_configuration) != _selection.Binding.Destination ||
                _configuration["ProjectForge:Authentication:DbPath"] != _database ||
                _configuration.GetValue<bool>("ProjectForge:Authentication:Passkeys:Enabled"))
                throw new InvalidOperationException("Recovered runtime configuration changed.");
            ProjectAuthIsolatedRecoveryCommand.VerifyMounts(owner: false, serving: true);
            if (ProjectAuthRecoveryAdmission.ReadIdentity(-100, _database, 0x100) != _dbIdentity ||
                _dbIdentity.Uid != ProjectAuthRecoveryAdmission.EffectiveUid() ||
                (_dbIdentity.Mode & 0xf1ff) != 0x8180 || _dbIdentity.Nlink != 1)
                throw new InvalidOperationException("Recovered database identity changed.");
            var material = MaterialInventory();
            if (DateTimeOffset.UtcNow >= _keyExpiry ||
                !MaterialRoots.Select(path => Identity(path, true)).SequenceEqual(_materialRoots) ||
                material.Count != _material.Count ||
                material.Any(pair => !_material.TryGetValue(pair.Key, out var expected) || expected != pair.Value))
                throw new InvalidOperationException("Recovered key, setup or independent root material changed.");
            _fence.Verify();
        }
        catch { Volatile.Write(ref _failed, 1); throw; }
    }

    internal void VerifyDatabase(SqliteConnection db, SqliteTransaction? tx)
    {
        VerifyExternal();
        try
        {
            if (Path.GetFullPath(db.DataSource) != _database)
                throw new InvalidOperationException("Recovered database connection differs from custody.");
            ProjectAuthStore.VerifyReleasedRecoveryMirror(db, tx, _policy, _selection.Binding, _completion);
            VerifyExternal();
        }
        catch { Volatile.Write(ref _failed, 1); throw; }
    }

    internal void VerifyReadOnly(bool integrity = false)
    {
        VerifyExternal();
        try
        {
            using var db = new SqliteConnection(new SqliteConnectionStringBuilder
            { DataSource = _database, Mode = SqliteOpenMode.ReadOnly, Pooling = false }.ToString());
            db.Open();
            using var tx = db.BeginTransaction(deferred: true);
            VerifyDatabase(db, tx);
            if (integrity)
            {
                using var check = db.CreateCommand();
                check.Transaction = tx;
                check.CommandText = "PRAGMA integrity_check;";
                if (check.ExecuteScalar() is not "ok")
                    throw new InvalidOperationException("Recovered runtime database integrity failed.");
            }
            tx.Commit();
        }
        catch { Volatile.Write(ref _failed, 1); throw; }
    }

    internal void DenyPermanently() => Volatile.Write(ref _failed, 1);

    internal void Admit()
    {
        VerifyReadOnly();
        Volatile.Write(ref _admitted, 1);
    }

    public void Dispose()
    {
        Volatile.Write(ref _disposed, 1);
        Volatile.Write(ref _admitted, 0);
        _fence.Dispose();
    }
}
