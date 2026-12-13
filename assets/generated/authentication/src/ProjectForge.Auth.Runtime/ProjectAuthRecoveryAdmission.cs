using System;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// Opt-in, fail-closed runtime admission precursor for the reviewed hold-only
/// recovery v1. NO operator command, restore, traffic release or passkey
/// activation is implemented here. Even a valid state remains CLOSED until B
/// independently qualifies stop/drain/restart prevention and traffic release.
/// </summary>
public sealed class ProjectAuthRecoveryAdmission
{
    public const string Mode = "hold-only-v1";
    public const string Prefix = "ProjectForge:Authentication:Recovery:";
    private const int O_RDONLY = 0;
    private const int O_NOFOLLOW = 0x20000;
    private const int O_CLOEXEC = 0x80000;
    private const int LOCK_EX = 2;
    private const int LOCK_NB = 4;
    private const int LOCK_UN = 8;
    private const int AT_FDCWD = -100;
    private const int AT_EMPTY_PATH = 0x1000;
    private const int AT_SYMLINK_NOFOLLOW = 0x100;
    private const uint STATX_BASIC_STATS = 0x7ff;
    private static readonly Regex ScopePattern = new(
        @"^[a-z0-9-]{1,64}/[a-z0-9-]{1,64}/[a-z0-9-]{1,64}$",
        RegexOptions.CultureInvariant);
    private readonly string _lock;
    private readonly string _owner;
    private readonly string _epoch;
    private readonly string _authDb;
    private readonly string _scope;
    private readonly uint _ownerUid;
    private readonly ulong _expectedLockInode;
    private readonly uint _expectedDeviceMajor;
    private readonly uint _expectedDeviceMinor;

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenNative([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);
    [DllImport("libc", EntryPoint = "flock", SetLastError = true)]
    private static extern int Flock(int fd, int operation);
    [DllImport("libc", EntryPoint = "close", SetLastError = true)]
    private static extern int CloseNative(int fd);
    [DllImport("libc", EntryPoint = "geteuid")]
    internal static extern uint EffectiveUid();
    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int Statx(int fd, [MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        int flags, uint mask, IntPtr data);

    internal readonly record struct Inode(ulong Number, uint DeviceMajor, uint DeviceMinor,
        uint Uid, ushort Mode, uint Nlink);

    internal static Inode ReadIdentity(int fd, string path, int flags)
    {
        var buffer = Marshal.AllocHGlobal(256);
        try
        {
            for (var i = 0; i < 256; i += 8)
                Marshal.WriteInt64(buffer, i, 0);
            if (Statx(fd, path, flags, STATX_BASIC_STATS, buffer) != 0)
                throw new IOException("Recovery lock identity cannot be verified.");
            var mask = unchecked((uint)Marshal.ReadInt32(buffer));
            if ((mask & STATX_BASIC_STATS) != STATX_BASIC_STATS)
                throw new IOException("Recovery lock identity is incomplete.");
            return new Inode(
                unchecked((ulong)Marshal.ReadInt64(buffer, 32)),
                unchecked((uint)Marshal.ReadInt32(buffer, 136)),
                unchecked((uint)Marshal.ReadInt32(buffer, 140)),
                unchecked((uint)Marshal.ReadInt32(buffer, 20)),
                unchecked((ushort)Marshal.ReadInt16(buffer, 28)),
                unchecked((uint)Marshal.ReadInt32(buffer, 16)));
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    private static void RequireOwner(Inode stat, uint uid)
    {
        // S_IFREG=0100000, S_IFDIR=0040000; deny group/other write.
        if (stat.Uid != uid || stat.Nlink == 0 || (stat.Mode & 0x12) != 0)
            throw new IOException("Recovery owner metadata is not protected.");
    }

    public static bool LegacyDatabaseHasRecoveryMarker(string dbPath)
    {
        if (string.IsNullOrWhiteSpace(dbPath) || !File.Exists(dbPath))
            return false;
        using var db = ReadOnly(dbPath);
        using var cmd = db.CreateCommand();
        cmd.CommandText = """
            SELECT COUNT(*) FROM sqlite_master
            WHERE type='table' AND name='auth_recovery_mirror';
            """;
        return Convert.ToInt32(cmd.ExecuteScalar(), CultureInfo.InvariantCulture) != 0;
    }

    public static ProjectAuthRecoveryAdmission? FromConfiguration(
        IConfiguration config, string authDbPath)
    {
        var mode = config[Prefix + "Mode"];
        if (string.IsNullOrEmpty(mode))
        {
            // Partial loss of recovery configuration must not silently
            // downgrade even when the Auth DB has disappeared or been
            // replaced with a pre-enrollment snapshot. B additionally owns
            // the protected host policy and forbids old-image restarts.
            foreach (var suffix in new[] {
                "OwnerRoot", "EpochDbPath", "Scope", "OwnerUid",
                "LockInode", "LockDeviceMajor", "LockDeviceMinor" })
                if (config[Prefix + suffix] is not null)
                    throw new InvalidOperationException(
                        "Partial Auth recovery config cannot select legacy mode.");
            if (LegacyDatabaseHasRecoveryMarker(authDbPath))
                throw new InvalidOperationException("Auth recovery enrollment forbids legacy rollback.");
            return null;
        }
        if (!string.Equals(mode, Mode, StringComparison.Ordinal))
            throw new InvalidOperationException("Unreviewed Auth recovery mode.");
        if (!OperatingSystem.IsLinux())
            throw new PlatformNotSupportedException("Protected Auth recovery requires Linux.");
        var root = config[Prefix + "OwnerRoot"];
        var epoch = config[Prefix + "EpochDbPath"];
        var scope = config[Prefix + "Scope"];
        if (string.IsNullOrWhiteSpace(root) || !Path.IsPathFullyQualified(root) ||
            string.IsNullOrWhiteSpace(epoch) || !Path.IsPathFullyQualified(epoch) ||
            (string.IsNullOrWhiteSpace(scope) || !ScopePattern.IsMatch(scope)) ||
            !uint.TryParse(config[Prefix + "OwnerUid"], NumberStyles.None,
                CultureInfo.InvariantCulture, out var ownerUid) ||
            ownerUid == 0 || ownerUid == EffectiveUid() ||
            !ulong.TryParse(config[Prefix + "LockInode"], NumberStyles.None,
                CultureInfo.InvariantCulture, out var inode) || inode == 0 ||
            !uint.TryParse(config[Prefix + "LockDeviceMajor"], NumberStyles.None,
                CultureInfo.InvariantCulture, out var major) ||
            !uint.TryParse(config[Prefix + "LockDeviceMinor"], NumberStyles.None,
                CultureInfo.InvariantCulture, out var minor))
            throw new InvalidOperationException("Exact protected operator and lock identity required.");
        return new ProjectAuthRecoveryAdmission(
            root, epoch, authDbPath, scope, ownerUid, inode, major, minor);
    }

    public ProjectAuthRecoveryAdmission(string root, string epochDb, string authDb,
        string scope, uint ownerUid, ulong lockInode,
        uint lockDeviceMajor, uint lockDeviceMinor)
    {
        if (!OperatingSystem.IsLinux())
            throw new PlatformNotSupportedException();
        if (!Path.IsPathFullyQualified(root) || !Path.IsPathFullyQualified(epochDb) ||
            !Path.IsPathFullyQualified(authDb) || (string.IsNullOrWhiteSpace(scope) || !ScopePattern.IsMatch(scope)) ||
            ownerUid == 0 || ownerUid == EffectiveUid() || lockInode == 0)
            throw new ArgumentException("Separate absolute operator-owned recovery scope required.");
        var canonicalRoot = Path.TrimEndingDirectorySeparator(Path.GetFullPath(root));
        var canonicalEpoch = Path.GetFullPath(epochDb);
        var canonicalAuth = Path.GetFullPath(authDb);
        if (canonicalEpoch == canonicalAuth ||
            canonicalEpoch.StartsWith(canonicalRoot + Path.DirectorySeparatorChar,
                StringComparison.Ordinal) ||
            canonicalAuth.StartsWith(canonicalRoot + Path.DirectorySeparatorChar,
                StringComparison.Ordinal))
            throw new ArgumentException("Recovery owner, Auth and epoch stores require distinct roots.");
        _lock = Path.Combine(canonicalRoot, "auth-recovery.lock");
        _owner = Path.Combine(canonicalRoot, "auth-recovery-control.sqlite");
        _epoch = canonicalEpoch;
        _authDb = canonicalAuth;
        _scope = scope;
        _ownerUid = ownerUid;
        _expectedLockInode = lockInode;
        _expectedDeviceMajor = lockDeviceMajor;
        _expectedDeviceMinor = lockDeviceMinor;
    }

    private static SqliteConnection ReadOnly(string path)
    {
        if (!File.Exists(path) || new FileInfo(path).LinkTarget is not null)
            throw new IOException("Required recovery store is unavailable.");
        var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = path, Mode = SqliteOpenMode.ReadOnly, Pooling = false
        }.ToString());
        db.Open();
        return db;
    }

    /// <summary>
    /// Observes the same protected lock and durable external hold/mirror/epoch
    /// under one kernel fence. Returns FALSE on any missing/uncertain state.
    /// TRUE only confirms a coherent HOLD; it NEVER authorizes a request.
    /// </summary>
    public bool HasConsistentHold()
    {
        try
        {
            using var hold = AcquireProtectedLock();
            // An owner-only HOLD cannot be stored on a runtime-owned or
            // hard-linked SQLite file, even if its content currently matches.
            var ownerFile = ReadIdentity(AT_FDCWD, _owner, AT_SYMLINK_NOFOLLOW);
            RequireOwner(ownerFile, _ownerUid);
            if ((ownerFile.Mode & 0xF000) != 0x8000 || ownerFile.Nlink != 1)
                throw new IOException("Operator control store identity is unsafe.");
            using var owner = ReadOnly(_owner);
            using var mirror = ReadOnly(_authDb);
            using var epoch = ReadOnly(_epoch);
            static string? Value(SqliteConnection db, string sql)
            {
                using var cmd = db.CreateCommand();
                cmd.CommandText = sql;
                return cmd.ExecuteScalar() as string;
            }
            var external = Value(owner, """
                SELECT operation_id || ':' || scope_id FROM auth_recovery_control
                WHERE singleton=1 AND schema_version=1 AND phase='HELD';
                """);
            var local = Value(mirror, """
                SELECT operation_id || ':' || scope_id FROM auth_recovery_mirror
                WHERE singleton=1 AND schema_version=1 AND phase='HELD';
                """);
            var scopedEpoch = Value(epoch, """
                SELECT scope_id FROM auth_recovery_epoch
                WHERE singleton=1 AND schema_version=1;
                """);
            return !string.IsNullOrWhiteSpace(external) &&
                string.Equals(external, local, StringComparison.Ordinal) &&
                string.Equals(scopedEpoch, _scope, StringComparison.Ordinal) &&
                external.EndsWith(":" + _scope, StringComparison.Ordinal);
        }
        catch (Exception ex) when (ex is IOException or SqliteException
            or InvalidOperationException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    private IDisposable AcquireProtectedLock() =>
        AcquireExactLock(_lock, _ownerUid, _expectedLockInode, _expectedDeviceMajor, _expectedDeviceMinor);

    internal static IDisposable AcquireExactLock(string path, uint ownerUid, ulong inode,
        uint deviceMajor, uint deviceMinor)
    {
        var parent = Path.GetDirectoryName(path)!;
        var directory = ReadIdentity(AT_FDCWD, parent, AT_SYMLINK_NOFOLLOW);
        RequireOwner(directory, ownerUid);
        if ((directory.Mode & 0xF000) != 0x4000)
            throw new IOException("Recovery parent must be a real directory.");
        int fd = OpenNative(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
        if (fd < 0)
            throw new IOException("Recovery lock unavailable.");
        try
        {
            var opened = ReadIdentity(fd, "", AT_EMPTY_PATH);
            var named = ReadIdentity(AT_FDCWD, path, AT_SYMLINK_NOFOLLOW);
            RequireOwner(opened, ownerUid);
            // A same-name replacement must not become the new fence authority,
            // even when the owning UID and mode are otherwise unchanged.
            // B must pin these exact values in its owner-reviewed placement.
            if (opened.Number != inode ||
                opened.DeviceMajor != deviceMajor ||
                opened.DeviceMinor != deviceMinor)
                throw new IOException("Recovery lock identity differs from reviewed placement.");
            if ((opened.Mode & 0xF000) != 0x8000 || opened.Nlink != 1 || opened != named ||
                Flock(fd, LOCK_EX | LOCK_NB) != 0)
                throw new IOException("Recovery fence unavailable or substituted.");
            // After taking the fence, inspect again against same opened inode;
            // a rename cannot silently turn a new pathname into authority.
            if (opened != ReadIdentity(AT_FDCWD, path, AT_SYMLINK_NOFOLLOW))
                throw new IOException("Recovery fence identity changed.");
            return new NativeLock(fd);
        }
        catch
        {
            CloseNative(fd);
            throw;
        }
    }

    private sealed class NativeLock(int fd) : IDisposable
    {
        private int _fd = fd;
        public void Dispose()
        {
            if (_fd < 0) return;
            Flock(_fd, LOCK_UN);
            CloseNative(_fd);
            _fd = -1;
        }
    }
}


/// <summary>
/// Owner-side external authority for the bounded fresh isolated recovery.
/// The existing hold-only admission remains unchanged. Every state here,
/// including ADVANCED, is a denial state, not permission to start serving.
/// Deployment must independently establish the exact stopped runtime and
/// mount identities before using this internal contract.
/// </summary>
internal sealed class ProjectAuthIsolatedRecoveryAuthority
{
    internal sealed record Selection(ProjectAuthStore.IsolatedRecoveryBinding Binding,
        string BackupId, string ImageSha256, string StoppedCustodySha256,
        Guid PolicyBinding, int PolicyVersion);

    private readonly string _ownerRoot, _epochRoot, _lock, _control, _epoch;
    private readonly uint _uid, _callerUid;
    private readonly bool _observeOnly;
    private readonly ProjectAuthRecoveryAdmission.Inode _lockIdentity, _ownerIdentity, _epochIdentity;
    private const int NoFollow = 0x100;
    private const int AtCwd = -100;
    // Nonsecret operation/scope digests only. Host custody keeps these
    // directories outside copied roots and mounts them read-only for the
    // distinct nonowner runtime UID; filesystem metadata independently
    // prohibits that UID from writing authority even on the host.
    private const UnixFileMode OwnerFile = UnixFileMode.UserRead | UnixFileMode.UserWrite |
        UnixFileMode.GroupRead | UnixFileMode.OtherRead;

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenDirectory([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);
    [DllImport("libc", EntryPoint = "fsync", SetLastError = true)]
    private static extern int Sync(int fd);
    [DllImport("libc", EntryPoint = "close", SetLastError = true)]
    private static extern int Close(int fd);

    internal ProjectAuthIsolatedRecoveryAuthority(string ownerRoot, string epochRoot,
        uint ownerUid, ulong lockInode, uint lockMajor, uint lockMinor,
        IReadOnlyList<string> excludedRoots, bool observeOnly = false)
    {
        if (!OperatingSystem.IsLinux() || ownerUid == 0)
            throw new InvalidOperationException("Exact separate Linux recovery operator required.");
        _callerUid = ProjectAuthRecoveryAdmission.EffectiveUid();
        if (_callerUid == 0 || (observeOnly ? _callerUid == ownerUid : _callerUid != ownerUid))
            throw new InvalidOperationException("Recovery authority requires the exact operator or distinct nonowner observer.");
        _uid = ownerUid;
        _observeOnly = observeOnly;
        _ownerRoot = Canonical(ownerRoot);
        _epochRoot = Canonical(epochRoot);
        if (excludedRoots.Count < 4)
            throw new InvalidOperationException("Source, destination and backup roots must be excluded.");
        foreach (var excluded in excludedRoots.Select(Canonical).Append(_epochRoot))
            if (Overlap(_ownerRoot, excluded) ||
                (excluded != _epochRoot && Overlap(_epochRoot, excluded)))
                throw new InvalidOperationException("External recovery authority must be outside copied roots.");
        _ownerIdentity = DirectoryIdentity(_ownerRoot);
        _epochIdentity = DirectoryIdentity(_epochRoot);
        if (_ownerIdentity == _epochIdentity)
            throw new InvalidOperationException("Independent external recovery roots required.");
        _lock = Path.Combine(_ownerRoot, "auth-recovery.lock");
        _control = Path.Combine(_ownerRoot, "auth-recovery-control.sqlite");
        _epoch = Path.Combine(_epochRoot, "auth-recovery-epoch.sqlite");
        _lockIdentity = FileIdentity(_lock);
        if (_lockIdentity.Number != lockInode || _lockIdentity.DeviceMajor != lockMajor ||
            _lockIdentity.DeviceMinor != lockMinor)
            throw new InvalidOperationException("Exact reviewed recovery fence required.");
    }

    private static string Canonical(string path)
    {
        if (!Path.IsPathFullyQualified(path) || Path.GetFullPath(path) != path ||
            Path.TrimEndingDirectorySeparator(path) != path || path == "/")
            throw new InvalidOperationException("Exact absolute recovery path required.");
        for (var dir = new DirectoryInfo(path); dir is not null; dir = dir.Parent)
            if (dir.LinkTarget is not null)
                throw new InvalidOperationException("Recovery path contains a linked ancestor.");
        return path;
    }

    private static bool Overlap(string a, string b) =>
        a == b || a.StartsWith(b + "/", StringComparison.Ordinal) ||
        b.StartsWith(a + "/", StringComparison.Ordinal);

    internal void RequireDisjointRoots(params string[] roots)
    {
        VerifyRoots();
        foreach (var root in roots.Select(Canonical))
        {
            var identity = ProjectAuthRecoveryAdmission.ReadIdentity(AtCwd, root, NoFollow);
            if (Overlap(_ownerRoot, root) || Overlap(_epochRoot, root) ||
                (identity.Number == _ownerIdentity.Number && identity.DeviceMajor == _ownerIdentity.DeviceMajor &&
                    identity.DeviceMinor == _ownerIdentity.DeviceMinor) ||
                (identity.Number == _epochIdentity.Number && identity.DeviceMajor == _epochIdentity.DeviceMajor &&
                    identity.DeviceMinor == _epochIdentity.DeviceMinor))
                throw new InvalidOperationException("Copied storage aliases external recovery authority.");
        }
    }

    private ProjectAuthRecoveryAdmission.Inode DirectoryIdentity(string path)
    {
        _ = Canonical(path);
        var id = ProjectAuthRecoveryAdmission.ReadIdentity(AtCwd, path, NoFollow);
        if (id.Uid != _uid || (id.Mode & 0xf000) != 0x4000 ||
            (id.Mode & 0x1ff) != 0x1ed)
            throw new InvalidOperationException("External recovery root must be owner-controlled and observer-readable.");
        return id;
    }

    private ProjectAuthRecoveryAdmission.Inode FileIdentity(string path)
    {
        var id = ProjectAuthRecoveryAdmission.ReadIdentity(AtCwd, path, NoFollow);
        if (id.Uid != _uid || (id.Mode & 0xf000) != 0x8000 ||
            id.Nlink != 1 || (id.Mode & 0x1ff) != 0x1a4)
            throw new InvalidOperationException("External recovery file must be owner-controlled, observer-readable and unlinked.");
        return id;
    }

    private void VerifyRoots()
    {
        if (ProjectAuthRecoveryAdmission.EffectiveUid() != _callerUid ||
            DirectoryIdentity(_ownerRoot) != _ownerIdentity ||
            DirectoryIdentity(_epochRoot) != _epochIdentity || FileIdentity(_lock) != _lockIdentity)
            throw new InvalidOperationException("External recovery custody changed.");
    }

    private IDisposable Fence()
    {
        VerifyRoots();
        var fence = ProjectAuthRecoveryAdmission.AcquireExactLock(_lock, _uid, _lockIdentity.Number,
            _lockIdentity.DeviceMajor, _lockIdentity.DeviceMinor);
        try { VerifyRoots(); return fence; }
        catch { fence.Dispose(); throw; }
    }

    private void SyncRoot(string root, ProjectAuthRecoveryAdmission.Inode expected)
    {
        // O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, directory fsync after creation.
        int fd = OpenDirectory(root, 0x10000 | 0x20000 | 0x80000);
        if (fd < 0) throw new IOException("Recovery root cannot be synchronized.");
        try
        {
            if (ProjectAuthRecoveryAdmission.ReadIdentity(fd, "", 0x1000) != expected || Sync(fd) != 0)
                throw new IOException("Recovery root synchronization failed.");
        }
        finally { Close(fd); }
    }

    private static string SelectionDigest(Selection selected)
    {
        ArgumentNullException.ThrowIfNull(selected);
        var b = selected.Binding;
        static bool Id(string value) => Guid.TryParseExact(value, "N", out var id) &&
            id != Guid.Empty && id.ToString("N") == value;
        static bool Sha(string value) => value is not null && value.Length == 64 &&
            value.All(c => c is >= '0' and <= '9' or >= 'a' and <= 'f');
        if (!Id(b.OperationId) || !Id(selected.BackupId) || !Sha(b.BackupInventorySha256) ||
            !Sha(b.SchemaSha256) || !Sha(selected.ImageSha256) || !Sha(selected.StoppedCustodySha256) ||
            selected.PolicyBinding == Guid.Empty || selected.PolicyVersion <= 0 ||
            b.PreviousEpoch != 0 || b.AdvancedEpoch != 1 ||
            b.Source.OwnerRepo != b.Destination.OwnerRepo || b.Source.AppSlug != b.Destination.AppSlug ||
            b.Source.StoreId == b.Destination.StoreId || b.Source.Environment == b.Destination.Environment ||
            b.Source.PublicOrigin == b.Destination.PublicOrigin ||
            b.Source.TargetHostIdSha256 != b.Destination.TargetHostIdSha256 ||
            b.Source.DaemonIdSha256 != b.Destination.DaemonIdSha256 ||
            b.Source.PolicyInventorySha256 != b.Destination.PolicyInventorySha256 ||
            new[] {b.Source.DataRootIdentitySha256, b.Source.ControlRootIdentitySha256,
                   b.Destination.DataRootIdentitySha256, b.Destination.ControlRootIdentitySha256}.Distinct().Count() != 4)
            throw new InvalidOperationException("Exact fresh same-host isolated recovery selection required.");
        return Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(
            System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(new {
                version = 2, operation = b.OperationId, backup = selected.BackupId,
                inventory = b.BackupInventorySha256, schema = b.SchemaSha256,
                source = b.Source.IdentitySha256, destination = b.Destination.IdentitySha256,
                image = selected.ImageSha256, stoppedCustody = selected.StoppedCustodySha256,
                policyBinding = selected.PolicyBinding, policyVersion = selected.PolicyVersion,
                previous = b.PreviousEpoch, advanced = b.AdvancedEpoch
            }))).ToLowerInvariant();
    }

    private SqliteConnection Open(string path, bool fresh = false, bool readOnly = false)
    {
        VerifyRoots();
        if ((_observeOnly && !readOnly) || (readOnly && fresh))
            throw new InvalidOperationException("Nonowner recovery observation cannot write authority.");
        ProjectAuthLocalLifecycle.RefuseSidecars(path);
        if (fresh)
        {
            if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException();
            // CreateNew refuses a prior, partial or substituted authority.
            using var file = new FileStream(path, new FileStreamOptions {
                Mode = FileMode.CreateNew, Access = FileAccess.Write,
                UnixCreateMode = OwnerFile, Share = FileShare.None
            });
            file.Flush(flushToDisk: true);
        }
        var expected = FileIdentity(path);
        var db = new SqliteConnection(new SqliteConnectionStringBuilder {
            DataSource = path, Mode = readOnly ? SqliteOpenMode.ReadOnly : SqliteOpenMode.ReadWrite, Pooling = false
        }.ToString());
        try
        {
            db.Open();
            using var cmd = db.CreateCommand();
            cmd.CommandText = readOnly ? "PRAGMA journal_mode;" : "PRAGMA journal_mode=DELETE;";
            if (cmd.ExecuteScalar() is not "delete")
                throw new InvalidOperationException("External authority requires bounded durable SQLite journal mode.");
            if (!readOnly)
            {
                cmd.CommandText = "PRAGMA synchronous=FULL;";
                cmd.ExecuteNonQuery();
            }
            if (FileIdentity(path) != expected)
                throw new InvalidOperationException("External authority file was substituted.");
            return db;
        }
        catch { db.Dispose(); throw; }
    }

    private static int Change(SqliteConnection db, string sql, params (string, object)[] values)
    {
        using var tx = db.BeginTransaction(deferred: false);
        using var cmd = db.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = sql;
        foreach (var (key, value) in values) cmd.Parameters.AddWithValue(key, value);
        int count = cmd.ExecuteNonQuery();
        tx.Commit();
        return count;
    }

    private static (string Phase, long Epoch) Read(SqliteConnection db, string table, string digest,
        string operation, string destination)
    {
        // Table names are private constants, never caller input.
        using var cmd = db.CreateCommand();
        cmd.CommandText = $"SELECT singleton,schema_version,selection_sha256,operation_id,scope_id,phase,epoch FROM {table};";
        using var row = cmd.ExecuteReader();
        if (!row.Read() || row.GetValue(0) is not 1L || row.GetValue(1) is not 2L ||
            row.GetString(2) != digest || row.GetString(3) != operation ||
            row.GetString(4) != destination || row.GetValue(6) is not long epoch)
            throw new InvalidOperationException("External recovery authority differs from exact selection.");
        var phase = row.GetString(5);
        if (row.Read()) throw new InvalidOperationException("External recovery authority is ambiguous.");
        return (phase, epoch);
    }

    private static void Create(SqliteConnection db, string table, string digest, Selection selection)
    {
        Change(db, $"""
            CREATE TABLE {table}(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version INTEGER NOT NULL CHECK(schema_version=2),
                selection_sha256 TEXT NOT NULL, operation_id TEXT NOT NULL,
                scope_id TEXT NOT NULL, phase TEXT NOT NULL,
                epoch INTEGER NOT NULL CHECK(epoch IN (0,1)));
            INSERT INTO {table} VALUES(1,2,$digest,$operation,$scope,'HELD',0);
            """, ("$digest", digest), ("$operation", selection.Binding.OperationId),
            ("$scope", selection.Binding.Destination.IdentitySha256));
    }

    internal void BeginHeld(Selection selected)
    {
        if (_observeOnly) throw new InvalidOperationException("Nonowner recovery observer cannot establish authority.");
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        // Both authority stores must be absent. Interrupted creation is not
        // silently reinitialized, even if the destination copy is absent.
        if (Directory.EnumerateFileSystemEntries(_ownerRoot).Any(path => path != _lock) ||
            Directory.EnumerateFileSystemEntries(_epochRoot).Any())
            throw new InvalidOperationException("Existing or partial external authority cannot be recreated.");
        using (var owner = Open(_control, fresh: true))
            Create(owner, "auth_recovery_control", digest, selected);
        SyncRoot(_ownerRoot, _ownerIdentity);
        using (var epoch = Open(_epoch, fresh: true))
            Create(epoch, "auth_recovery_epoch", digest, selected);
        SyncRoot(_epochRoot, _epochIdentity);
        VerifyRoots();
    }

    private (string Phase, long Epoch) Observe(SqliteConnection owner, SqliteConnection epoch,
        Selection selected, string digest)
    {
        var op = selected.Binding.OperationId;
        var scope = selected.Binding.Destination.IdentitySha256;
        var control = Read(owner, "auth_recovery_control", digest, op, scope);
        var current = Read(epoch, "auth_recovery_epoch", digest, op, scope);
        if (control.Epoch != 0 || current.Phase != "HELD" ||
            (control.Phase, current.Epoch) is not (("HELD", 0) or ("ADVANCING", 0) or
                ("ADVANCING", 1) or ("ADVANCED", 1)))
            throw new InvalidOperationException("Missing, stale, ahead or inconsistent external recovery state.");
        return (control.Phase, current.Epoch);
    }

    internal void AdvanceEpoch(Selection selected)
    {
        if (_observeOnly) throw new InvalidOperationException("Nonowner recovery observer cannot advance authority.");
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        using var owner = Open(_control);
        using var epoch = Open(_epoch);
        if (Observe(owner, epoch, selected, digest) != ("HELD", 0))
            throw new InvalidOperationException("Recovery advance already attempted; explicit reconciliation required.");
        if (Change(owner, "UPDATE auth_recovery_control SET phase='ADVANCING' WHERE singleton=1 AND phase='HELD';") != 1)
            throw new InvalidOperationException("Could not durably record recovery advance intent.");
        VerifyRoots();
        if (Change(epoch, "UPDATE auth_recovery_epoch SET epoch=1 WHERE singleton=1 AND epoch=0;") != 1)
            throw new InvalidOperationException("External epoch could not advance exactly once.");
        if (Observe(owner, epoch, selected, digest) != ("ADVANCING", 1))
            throw new InvalidOperationException("External epoch observation differs after advance.");
        if (Change(owner, "UPDATE auth_recovery_control SET phase='ADVANCED' WHERE singleton=1 AND phase='ADVANCING';") != 1)
            throw new InvalidOperationException("Recovery advance remains unresolved.");
        VerifyRoots();
    }

    internal sealed record InterruptedAdvanceReview(string OperationId, long ObservedEpoch,
        string ReviewSha256);

    // Only under the independently pinned authority lock. Hash the exact
    // durable files, not a caller-supplied phase or receipt. A re-created
    // authority or changed phase invalidates the previously reviewed digest.
    private InterruptedAdvanceReview ReviewInterruptedAdvance(Selection selected, string digest,
        SqliteConnection owner, SqliteConnection epoch)
    {
        var observed = Observe(owner, epoch, selected, digest);
        if (observed.Phase != "ADVANCING" || observed.Epoch is not (0 or 1))
            throw new InvalidOperationException("No exact interrupted epoch advancement to reconcile.");
        string Snapshot(string path)
        {
            ProjectAuthLocalLifecycle.RefuseSidecars(path);
            var identity = FileIdentity(path);
            using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
            if (ProjectAuthRecoveryAdmission.ReadIdentity(
                stream.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != identity)
                throw new InvalidOperationException("External authority changed during reconciliation review.");
            var hash = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(stream)).ToLowerInvariant();
            if (FileIdentity(path) != identity)
                throw new InvalidOperationException("External authority changed during reconciliation review.");
            return FormattableString.Invariant(
                $"{identity.DeviceMajor}:{identity.DeviceMinor}:{identity.Number}:{identity.Uid}:{identity.Mode}:{hash}");
        }
        var ownerSnapshot = Snapshot(_control);
        var epochSnapshot = Snapshot(_epoch);
        VerifyRoots();
        if (Observe(owner, epoch, selected, digest) != observed)
            throw new InvalidOperationException("Interrupted epoch authority changed during review.");
        var reviewSha = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(
            System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(new {
                version = 1, selection = digest, phase = observed.Phase, epoch = observed.Epoch,
                owner = ownerSnapshot, authority = epochSnapshot
            }))).ToLowerInvariant();
        return new(selected.Binding.OperationId, observed.Epoch, reviewSha);
    }

    internal InterruptedAdvanceReview InspectInterruptedAdvance(Selection selected)
    {
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        using var owner = Open(_control, readOnly: true);
        using var epoch = Open(_epoch, readOnly: true);
        return ReviewInterruptedAdvance(selected, digest, owner, epoch);
    }

    // Explicit owner reconciliation only; the host must independently
    // retain the exact reviewed stopped source/destination custody. This
    // may finish an already recorded epoch advance, but never releases
    // HOLD, recreates authority, replays DB invalidation or grants serving.
    internal void ReconcileInterruptedAdvance(Selection selected, InterruptedAdvanceReview reviewed)
    {
        if (_observeOnly)
            throw new InvalidOperationException("Nonowner recovery observer cannot reconcile authority.");
        ArgumentNullException.ThrowIfNull(reviewed);
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        using var owner = Open(_control);
        using var epoch = Open(_epoch);
        if (ReviewInterruptedAdvance(selected, digest, owner, epoch) != reviewed)
            throw new InvalidOperationException("Exact reviewed interrupted epoch observation required.");
        if (reviewed.ObservedEpoch == 0 &&
            Change(epoch, "UPDATE auth_recovery_epoch SET epoch=1 WHERE singleton=1 AND epoch=0;") != 1)
            throw new InvalidOperationException("Interrupted epoch remains held.");
        VerifyRoots();
        if (Observe(owner, epoch, selected, digest) != ("ADVANCING", 1) ||
            Change(owner, "UPDATE auth_recovery_control SET phase='ADVANCED' WHERE singleton=1 AND phase='ADVANCING';") != 1)
            throw new InvalidOperationException("Interrupted advancement remains unresolved.");
        VerifyRoots();
        if (Observe(owner, epoch, selected, digest) != ("ADVANCED", 1))
            throw new InvalidOperationException("Reconciled advancement could not be verified.");
    }

    private static string? ReviewedCompletion(SqliteConnection owner, Selection selected, string digest)
    {
        using var probe = owner.CreateCommand();
        probe.CommandText = "SELECT type FROM main.sqlite_schema WHERE name='auth_recovery_completion' COLLATE NOCASE;";
        using (var row = probe.ExecuteReader())
        {
            if (!row.Read()) return null;
            if (row.GetString(0) != "table" || row.Read())
                throw new InvalidOperationException("Ambiguous external recovery completion.");
        }
        using var cmd = owner.CreateCommand();
        cmd.CommandText = """
            SELECT singleton,schema_version,selection_sha256,operation_id,scope_id,epoch,completion_sha256
            FROM main.auth_recovery_completion;
            """;
        using var record = cmd.ExecuteReader();
        if (!record.Read() || record.GetValue(0) is not 1L || record.GetValue(1) is not 1L ||
            record.GetString(2) != digest || record.GetString(3) != selected.Binding.OperationId ||
            record.GetString(4) != selected.Binding.Destination.IdentitySha256 ||
            record.GetValue(5) is not 1L)
            throw new InvalidOperationException("External completion differs from exact recovered authority.");
        var completion = record.GetString(6);
        if (!ValidCompletionDigest(completion) || record.Read())
            throw new InvalidOperationException("Malformed or ambiguous external completion.");
        return completion;
    }

    private static bool ValidCompletionDigest(string value) =>
        value is not null && value.Length == 64 && value.All(c => c is >= '0' and <= '9' or >= 'a' and <= 'f');

    // Explicit owner decision on the exact independently observed stopped
    // destination digest. This does NOT itself clear HOLD or allow serving.
    // The same-image destination must re-prove every byte and transactionally
    // commit the matching completion mirror under this exact external fence.
    internal void AuthorizeReviewedCompletion(Selection selected, string completion)
    {
        if (_observeOnly || !ValidCompletionDigest(completion))
            throw new InvalidOperationException("Exact independent owner completion review required.");
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        using var owner = Open(_control);
        using var epoch = Open(_epoch, readOnly: true);
        if (Observe(owner, epoch, selected, digest) != ("ADVANCED", 1) ||
            ReviewedCompletion(owner, selected, digest) is not null)
            throw new InvalidOperationException("Recovery completion requires a fresh explicit reviewed decision.");
        Change(owner, """
            CREATE TABLE main.auth_recovery_completion(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version INTEGER NOT NULL CHECK(schema_version=1),
                selection_sha256 TEXT NOT NULL, operation_id TEXT NOT NULL,
                scope_id TEXT NOT NULL, epoch INTEGER NOT NULL CHECK(epoch=1),
                completion_sha256 TEXT NOT NULL);
            INSERT INTO main.auth_recovery_completion VALUES(1,1,$selection,$operation,$scope,1,$completion);
            """, ("$selection", digest), ("$operation", selected.Binding.OperationId),
            ("$scope", selected.Binding.Destination.IdentitySha256), ("$completion", completion));
        VerifyRoots();
        if (Observe(owner, epoch, selected, digest) != ("ADVANCED", 1) ||
            ReviewedCompletion(owner, selected, digest) != completion)
            throw new InvalidOperationException("External reviewed completion could not be verified.");
    }

    internal void WithReviewedCompletion(Selection selected, string completion, Action action)
    {
        ArgumentNullException.ThrowIfNull(action);
        if (!ValidCompletionDigest(completion))
            throw new InvalidOperationException("Exact reviewed completion digest required.");
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        var ownerId = FileIdentity(_control);
        var epochId = FileIdentity(_epoch);
        using var owner = Open(_control, readOnly: true);
        using var epoch = Open(_epoch, readOnly: true);
        void Verify()
        {
            VerifyRoots();
            if (FileIdentity(_control) != ownerId || FileIdentity(_epoch) != epochId ||
                Observe(owner, epoch, selected, digest) != ("ADVANCED", 1) ||
                ReviewedCompletion(owner, selected, digest) != completion)
                throw new InvalidOperationException("Exact reviewed completion authority unavailable.");
        }
        Verify();
        action();
        Verify();
    }

    // Retain the independent operator fence for the whole recovered
    // runtime lifetime. A cooperating owner cannot reconcile while serving.
    // Every guarded access re-observes exact authority; uncertainty is sticky.
    internal sealed class ServingFence : IDisposable
    {
        private readonly ProjectAuthIsolatedRecoveryAuthority _authority;
        private readonly Selection _selection;
        private readonly string _digest, _completion;
        private readonly ProjectAuthRecoveryAdmission.Inode _owner, _epoch;
        private readonly IDisposable _fence;
        private readonly object _gate = new();
        private bool _failed, _disposed;
        internal ServingFence(ProjectAuthIsolatedRecoveryAuthority authority, Selection selection, string completion)
        {
            if (!authority._observeOnly || !ValidCompletionDigest(completion))
                throw new InvalidOperationException("Serving requires the distinct nonowner recovery runtime.");
            _authority = authority;
            _selection = selection;
            _digest = SelectionDigest(selection);
            _completion = completion;
            _fence = authority.Fence();
            try
            {
                _owner = authority.FileIdentity(authority._control);
                _epoch = authority.FileIdentity(authority._epoch);
                Verify();
            }
            catch { _fence.Dispose(); throw; }
        }
        internal void Verify()
        {
            lock (_gate)
            {
                if (_failed || _disposed)
                    throw new InvalidOperationException("Recovered runtime authority is closed or uncertain.");
                try
                {
                    _authority.VerifyRoots();
                    if (_authority.FileIdentity(_authority._control) != _owner ||
                        _authority.FileIdentity(_authority._epoch) != _epoch)
                        throw new InvalidOperationException("Recovered runtime authority identity changed.");
                    using var owner = _authority.Open(_authority._control, readOnly: true);
                    using var epoch = _authority.Open(_authority._epoch, readOnly: true);
                    if (_authority.Observe(owner, epoch, _selection, _digest) != ("ADVANCED", 1) ||
                        ReviewedCompletion(owner, _selection, _digest) != _completion ||
                        _authority.FileIdentity(_authority._control) != _owner ||
                        _authority.FileIdentity(_authority._epoch) != _epoch)
                        throw new InvalidOperationException("Recovered runtime authority differs from reviewed completion.");
                    _authority.VerifyRoots();
                }
                catch { _failed = true; throw; }
            }
        }
        public void Dispose()
        {
            lock (_gate)
            {
                if (_disposed) return;
                _disposed = true;
                _fence.Dispose();
            }
        }
    }

    internal ServingFence AcquireServingFence(Selection selected, string completion) =>
        new(this, selected, completion);

    // The callback may perform the bounded offline DB transaction while
    // the external authority is fenced. After explicit completion review,
    // only the matching completion operation is allowed; no copy/replay.
    internal void WithAdvancedHold(Selection selected, Action action)
    {
        ArgumentNullException.ThrowIfNull(action);
        var digest = SelectionDigest(selected);
        using var fence = Fence();
        var ownerId = FileIdentity(_control);
        var epochId = FileIdentity(_epoch);
        using var owner = Open(_control, readOnly: true);
        using var epoch = Open(_epoch, readOnly: true);
        if (Observe(owner, epoch, selected, digest) != ("ADVANCED", 1) ||
            ReviewedCompletion(owner, selected, digest) is not null)
            throw new InvalidOperationException("Exact advanced external HOLD required before destination mutation.");
        action();
        VerifyRoots();
        if (FileIdentity(_control) != ownerId || FileIdentity(_epoch) != epochId ||
            Observe(owner, epoch, selected, digest) != ("ADVANCED", 1) ||
            ReviewedCompletion(owner, selected, digest) is not null)
            throw new InvalidOperationException("External recovery HOLD changed during destination mutation.");
    }
}
