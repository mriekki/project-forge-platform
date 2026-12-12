using System.Text;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using Microsoft.Extensions.Configuration;
using Microsoft.Data.Sqlite;

namespace ProjectForge.Auth.Runtime;

/// <summary>Explicit local application boundary, not a Docker manager.
/// All supported local app processes and offline maintenance use the same
/// private kernel lock. The caller still must bind checkout/context/volumes,
/// ensure no other writers or privileged mounts and authorize fresh setup.
/// </summary>
public sealed class ProjectAuthLocalLifecycle : IDisposable
{
    private const string Prefix = "ProjectForge:Authentication:";
    private const string SetupFencePrefix = ProjectAuthStore.ProtectedLocalPrefix;
    private const UnixFileMode PrivateFile = UnixFileMode.UserRead | UnixFileMode.UserWrite;
    private const UnixFileMode PrivateDirectory = PrivateFile | UnixFileMode.UserExecute;
    private readonly FileStream? _lease;
    private readonly SafeFileHandle? _administratorLease;
    private readonly IConfiguration _config;
    private readonly ProjectAuthRemoteScope? _remoteScope;
    private readonly Uri _origin;
    private readonly ProjectAuthRecoveryAdmission.Inode _dataIdentity, _controlIdentity, _fenceIdentity;
    private ProjectAuthRecoveryAdmission.Inode? _dbIdentity, _keysIdentity, _proofIdentity, _adminIdentity;
    private bool _offlineAdministrator;
    private bool _serving;
    internal bool ProtectedSetup { get; private set; }
    internal bool HasLiveServingLease => _serving && _lease is not null &&
        !_lease.SafeFileHandle.IsClosed && !_lease.SafeFileHandle.IsInvalid;
    private SafeFileHandle Handle => _lease?.SafeFileHandle ?? _administratorLease!;
    private int Fd => Handle.DangerousGetHandle().ToInt32();

    // Linux 64-bit open-file-description locks, separate from the existing
    // exclusive flock on runtime.lock. Byte 0 is shared admitted custody or
    // exclusive transition/maintenance; byte 1 is held only by serving.
    // OFD locks follow the open description, not the process, so the HTTP
    // coordinator and a terminal process use identical exclusion semantics.
    [StructLayout(LayoutKind.Sequential)]
    private struct RangeLock
    {
        public short Type, Whence;
        public long Start, Length;
        public int Pid;
    }
    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenNative([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);
    [DllImport("libc", EntryPoint = "fcntl", SetLastError = true)]
    private static extern int SetRange(int fd, int command, ref RangeLock range);
    [DllImport("libc", EntryPoint = "flock", SetLastError = true)]
    private static extern int Flock(int fd, int operation);
    [DllImport("libc", EntryPoint = "fsync", SetLastError = true)]
    private static extern int Sync(int fd);
    private const short ReadLock = 0, WriteLock = 1, Unlock = 2;
    private const int OfdSetLock = 37, ExclusiveNonblocking = 2 | 4;

    private bool TryRange(short type, long start)
    {
        var range = new RangeLock { Type = type, Whence = 0, Start = start, Length = 1, Pid = 0 };
        if (SetRange(Fd, OfdSetLock, ref range) == 0) return true;
        if (Marshal.GetLastPInvokeError() is 11 or 13) return false;
        throw new IOException("Local Auth custody lock cannot be verified.");
    }

    private void Range(short type, long start)
    {
        if (!TryRange(type, start))
            throw new InvalidOperationException("Local Auth lifecycle custody is already held.");
    }

    private static SafeFileHandle OpenAdministratorFence(string path)
    {
        // O_RDWR | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC; no create and no
        // implicit FileStream flock. Both locks are acquired explicitly.
        var fd = OpenNative(path, 2 | 0x800 | 0x20000 | 0x80000);
        if (fd < 0) throw new IOException("Local Auth runtime fence cannot be opened.");
        return new SafeFileHandle(new IntPtr(fd), ownsHandle: true);
    }
    private readonly string _db, _keys, _proof, _id, _data, _control;
    private readonly SetupScope _scope;
    private readonly uint _uid;

    private static string Absolute(string? value)
    {
        if (string.IsNullOrWhiteSpace(value) || !Path.IsPathFullyQualified(value) ||
            value != Path.GetFullPath(value))
            throw new InvalidOperationException("Exact absolute local runtime paths required.");
        return value;
    }

    private static bool Present(string path) => File.Exists(path) || Directory.Exists(path) ||
        new FileInfo(path).LinkTarget is not null;

    private static bool Within(string path, string root) =>
        path == root || path.StartsWith(root + "/", StringComparison.Ordinal);

    private ProjectAuthRecoveryAdmission.Inode Owned(string path, bool directory)
    {
        var stat = ProjectAuthRecoveryAdmission.ReadIdentity(-100, path, 0x100);
        if (stat.Uid != _uid || (stat.Mode & 0xF000) != (directory ? 0x4000 : 0x8000) ||
            (stat.Mode & 0x1ff) != (directory ? 0x1c0 : 0x180) ||
            (!directory && stat.Nlink != 1))
            throw new InvalidOperationException("Local runtime requires private nonroot-owned regular files and directories.");
        return stat;
    }

    private ProjectAuthRecoveryAdmission.Inode PrivateRoot(string path)
    {
        for (DirectoryInfo? entry = new(path); entry is not null; entry = entry.Parent)
            if (!entry.Exists || entry.LinkTarget is not null)
                throw new InvalidOperationException("Local runtime directory is missing or linked.");
        return Owned(path, directory: true);
    }

    private void RefuseSidecars() => RefuseSidecars(_db);

    internal static void RefuseSidecars(string databasePath)
    {
        foreach (var suffix in new[] { "-wal", "-shm", "-journal" })
            if (Present(databasePath + suffix))
                throw new InvalidOperationException("Unexpected SQLite sidecar; explicit recovery required.");
    }

    internal readonly record struct SetupScope(string? StoreId, string? DatabasePath,
        string? KeysPath, string? ProofPath, string? ClientId, string? Origin,
        string? RemoteScopeSha256)
    {
        internal static SetupScope From(IConfiguration config) =>
            new(config[Prefix + "LocalStoreId"], config[Prefix + "DbPath"],
                config[Prefix + "DataProtectionKeysPath"], config[Prefix + "LocalKeyRingProofFile"],
                config[Prefix + "Google:ClientId"], config[Prefix + "PublicOrigin"], null);

        internal static SetupScope FromRemote(
            IConfiguration config, ProjectAuthRemoteScope scope) =>
            new(scope.StoreId, config[Prefix + "DbPath"],
                config[Prefix + "DataProtectionKeysPath"],
                config[Prefix + "Remote:ProofFile"],
                config[Prefix + "Google:ClientId"], scope.PublicOrigin,
                scope.IdentitySha256);
    }

    private ProjectAuthLocalLifecycle(IConfiguration config, bool fresh, bool administrator = false,
        bool protectedSetup = false, ProjectAuthRemoteScope? remoteScope = null)
    {
        if (!OperatingSystem.IsLinux() || IntPtr.Size != 8)
            throw new InvalidOperationException("Local Auth lifecycle requires the qualified Linux application runtime.");
        _config = config;
        _remoteScope = remoteScope;
        if (remoteScope is null && ProjectAuthRemoteScope.IsSelected(config))
            throw new InvalidOperationException("Use the explicit remote Auth lifecycle entrypoint.");
        _scope = remoteScope is null
            ? SetupScope.From(config)
            : SetupScope.FromRemote(config, ProjectAuthRemoteScope.FromConfiguration(config));
        _uid = ProjectAuthRecoveryAdmission.EffectiveUid();
        if (_uid == 0)
            throw new InvalidOperationException("Local Auth lifecycle must run as the nonroot owner.");
        _id = _scope.StoreId ?? "";
        if (!Uri.TryCreate(_scope.Origin, UriKind.Absolute, out var origin))
            throw new InvalidOperationException("Exact local HTTPS origin required.");
        _origin = origin;
        if (remoteScope is null)
            ProjectAuthLocalKeyRing.RequireLocalIdentity(_id, origin);
        else if (_scope.RemoteScopeSha256 != remoteScope.IdentitySha256 ||
                 _id != remoteScope.StoreId ||
                 config[Prefix + "PublicOrigin"] != remoteScope.PublicOrigin ||
                 remoteScope.DataRoot != config[Prefix + "Remote:DataRoot"] ||
                 remoteScope.ControlRoot != config[Prefix + "Remote:ControlRoot"])
            throw new InvalidOperationException("Exact remote Auth scope and root bindings are required.");
        _db = Absolute(_scope.DatabasePath);
        _data = Path.GetDirectoryName(_db)!;
        _keys = Absolute(_scope.KeysPath);
        _proof = Absolute(_scope.ProofPath);
        _control = Path.GetDirectoryName(_proof)!;
        if (_db != Path.Combine(_data, "project.sqlite") || _keys != Path.Combine(_data, "keys") ||
            _proof != Path.Combine(_control, "keyring.proof") || Within(_data, _control) ||
            Within(_control, _data) || config[Prefix + "LocalKeyRingProof"] is not null ||
            (remoteScope is not null && config[Prefix + "LocalStoreId"] is not null) ||
            config.GetValue<bool>(Prefix + "Passkeys:Enabled") ||
            config.GetSection(Prefix + "Recovery").GetChildren().Any())
            throw new InvalidOperationException("Incompatible local data, independent proof or recovery configuration.");
        _dataIdentity = PrivateRoot(_data);
        _controlIdentity = PrivateRoot(_control);
        if (_dataIdentity == _controlIdentity)
            throw new InvalidOperationException("Local data and independent control must be distinct.");
        var lockPath = Path.Combine(_data, "runtime.lock");
        if (fresh && (Directory.EnumerateFileSystemEntries(_data).Any() ||
                      Directory.EnumerateFileSystemEntries(_control).Any()))
            throw new InvalidOperationException("Explicit fresh initialization requires empty owned data and control roots.");
        var expected = fresh ? (ProjectAuthRecoveryAdmission.Inode?)null : Owned(lockPath, directory: false);
        try
        {
            if (administrator)
                _administratorLease = OpenAdministratorFence(lockPath);
            else
                _lease = new FileStream(lockPath, new FileStreamOptions
                {
                    Mode = fresh ? FileMode.CreateNew : FileMode.Open,
                    Access = FileAccess.ReadWrite, Share = FileShare.None,
                    UnixCreateMode = fresh ? PrivateFile : null
                });
        }
        catch (IOException)
        {
            throw new InvalidOperationException("Local Auth runtime or maintenance already owns the fence, or the fence is missing.");
        }
        try
        {
            // Transition owners retain the original exclusive flock and an
            // exclusive range lock. Administrator operations join only a
            // fully admitted serving lifetime, or hold the exclusive flock
            // themselves. All acquisitions are nonblocking; no lock inversion.
            Range(administrator ? ReadLock : WriteLock, 0);
            _fenceIdentity = ProjectAuthRecoveryAdmission.ReadIdentity(Fd, "", 0x1000);
            if ((expected is not null && _fenceIdentity != expected) ||
                _fenceIdentity != Owned(lockPath, directory: false) ||
                PrivateRoot(_data) != _dataIdentity || PrivateRoot(_control) != _controlIdentity)
                throw new InvalidOperationException("Local Auth fence or directory identity changed.");
            if (fresh)
            {
                if (Directory.EnumerateFileSystemEntries(_data).Any(p => p != lockPath) ||
                    Directory.EnumerateFileSystemEntries(_control).Any())
                    throw new InvalidOperationException("Local initialization scope changed.");
                ProtectedSetup = protectedSetup;
                _lease!.Write(FenceBytes());
                _lease!.Flush(flushToDisk: true);
            }
            else
            {
                if (administrator) ProveAdministratorCustody();
                ProtectedSetup = ReadFence(Handle, _id, _remoteScope);
                ValidateExisting(probeRecovery: !administrator);
            }
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    private void ProveAdministratorCustody()
    {
        if (_offlineAdministrator) return;
        if (Flock(Fd, ExclusiveNonblocking) == 0)
        {
            _offlineAdministrator = true;
            return;
        }
        if (Marshal.GetLastPInvokeError() != 11)
            throw new IOException("Local Auth runtime fence cannot be acquired.");
        // An arbitrary flock holder (including maintenance or an old image)
        // is NOT serving evidence. Only a serving owner publishes byte 1.
        if (TryRange(ReadLock, 1))
        {
            Range(Unlock, 1);
            throw new InvalidOperationException("Local Auth runtime is not an admitted serving owner.");
        }
    }

    private void ValidateExisting(bool probeRecovery = true)
    {
        if (PrivateRoot(_data) != _dataIdentity || PrivateRoot(_control) != _controlIdentity ||
            Owned(Path.Combine(_data, "runtime.lock"), false) != _fenceIdentity ||
            ProjectAuthRecoveryAdmission.ReadIdentity(Fd, "", 0x1000) != _fenceIdentity)
            throw new InvalidOperationException("Local Auth fence or directory identity changed.");
        if (ReadFence(Handle, _id, _remoteScope) != ProtectedSetup)
            throw new InvalidOperationException("Local Auth runtime fence belongs to another store.");
        var db = Owned(_db, false);
        var keys = PrivateRoot(_keys);
        var proof = Owned(_proof, false);
        var admin = Owned(Path.Combine(_control, "administrator.lock"), false);
        if ((_dbIdentity is not null && _dbIdentity != db) ||
            (_keysIdentity is not null && _keysIdentity != keys) ||
            (_proofIdentity is not null && _proofIdentity != proof) ||
            (_adminIdentity is not null && _adminIdentity != admin))
            throw new InvalidOperationException("Local Auth persistence identity changed during custody.");
        _dbIdentity = db;
        _keysIdentity = keys;
        _proofIdentity = proof;
        _adminIdentity = admin;
        foreach (var entry in Directory.EnumerateFileSystemEntries(_keys))
            _ = Owned(entry, directory: false);
        // Conservative for terminal/callback operations too: never open an
        // unexpected SQLite sidecar even during serving. A transient live
        // writer can be retried; no recovery/deletion is inferred from it.
        RefuseSidecars();
        if (probeRecovery && ProjectAuthRecoveryAdmission.FromConfiguration(_config, _db) is not null)
            throw new InvalidOperationException("Protected recovery is incompatible with local Auth lifecycle.");
        var protectedIdentity = _remoteScope is null
            ? ProjectAuthStore.HasProtectedLocalIdentity(_db, _id)
            : ProjectAuthStore.HasProtectedRemoteIdentity(_db, _remoteScope);
        var setupRecord = _remoteScope is null
            ? ProjectAuthLocalAdministrator.HasSetupRecord(_config)
            : ProjectAuthLocalAdministrator.HasRemoteSetupRecord(_config);
        if (protectedIdentity != ProtectedSetup || (!ProtectedSetup && setupRecord))
            throw new InvalidOperationException("Protected Auth setup identity does not match its runtime fence.");
        if (ProtectedSetup) RequireSetupScope(CurrentSetupScope());
    }

    public static ProjectAuthLocalLifecycle AcquireExisting(IConfiguration config) => new(config, fresh: false);

    internal static ProjectAuthLocalLifecycle AcquireRemoteExisting(
        IConfiguration config, ProjectAuthRemoteScope scope) =>
        new(config, fresh: false, remoteScope: scope);

    private byte[] FenceBytes() => Encoding.UTF8.GetBytes(
        _remoteScope is not null
            ? ProjectAuthStore.ProtectedRemotePrefix + _remoteScope.IdentitySha256 + ":" + _id
            : ProtectedSetup ? SetupFencePrefix + _id : _id);

    private static bool ReadFence(
        SafeFileHandle handle, string id, ProjectAuthRemoteScope? remoteScope = null)
    {
        Span<byte> buffer = stackalloc byte[
            ProjectAuthStore.ProtectedRemotePrefix.Length + 64 + 1 + 32];
        var length = RandomAccess.GetLength(handle);
        if (length < 1 || length > ProjectAuthStore.ProtectedRemotePrefix.Length + 64 + 1 + 32 ||
            RandomAccess.Read(handle, buffer[..(int)length], 0) != length)
            throw new InvalidOperationException("Local Auth runtime fence is malformed.");
        var value = Encoding.UTF8.GetString(buffer[..(int)length]);
        if (remoteScope is not null)
        {
            if (value == ProjectAuthStore.ProtectedRemotePrefix +
                remoteScope.IdentitySha256 + ":" + id)
                return true;
            throw new InvalidOperationException("Remote Auth runtime fence belongs to another scope.");
        }
        if (value == id) return false;
        if (value == SetupFencePrefix + id) return true;
        throw new InvalidOperationException("Local Auth runtime fence belongs to another store.");
    }

    internal static bool HasSetupFence(IConfiguration config)
    {
        if (!OperatingSystem.IsLinux()) return false;
        var path = config[Prefix + "DbPath"];
        if (string.IsNullOrWhiteSpace(path) || !Path.IsPathFullyQualified(path)) return false;
        var fence = Path.Combine(Path.GetDirectoryName(path)!, "runtime.lock");
        if (!Present(fence)) return false;
        if (File.GetAttributes(fence).HasFlag(FileAttributes.Directory))
            throw new InvalidOperationException("Local Auth runtime fence is not a file.");
        // Do not join or replace the active process's exclusive lifecycle lock.
        using var handle = new SafeFileHandle(new IntPtr(OpenNative(fence, 0x800 | 0x20000 | 0x80000)), true);
        if (handle.IsInvalid) throw new IOException("Local Auth runtime fence cannot be inspected.");
        return ReadFence(handle, config[Prefix + "LocalStoreId"] ?? "");
    }

    internal static bool HasRemoteSetupFence(
        IConfiguration config, ProjectAuthRemoteScope scope)
    {
        var path = config[Prefix + "DbPath"];
        if (!OperatingSystem.IsLinux() || string.IsNullOrWhiteSpace(path) ||
            !Path.IsPathFullyQualified(path))
            return false;
        var fence = Path.Combine(Path.GetDirectoryName(path)!, "runtime.lock");
        if (!Present(fence)) return false;
        using var handle = new SafeFileHandle(
            new IntPtr(OpenNative(fence, 0x800 | 0x20000 | 0x80000)), true);
        if (handle.IsInvalid)
            throw new IOException("Remote Auth runtime fence cannot be inspected.");
        return ReadFence(handle, scope.StoreId, scope);
    }

    private SetupScope CurrentSetupScope() => _remoteScope is null
        ? SetupScope.From(_config)
        : SetupScope.FromRemote(_config, _remoteScope);

    internal static void SyncDirectory(string path)
    {
        using var handle = new SafeFileHandle(new IntPtr(OpenNative(path, 0x10000 | 0x20000 | 0x80000)), true);
        if (handle.IsInvalid || Sync(handle.DangerousGetHandle().ToInt32()) != 0)
            throw new IOException("Local Auth setup directory could not be synchronized.");
    }

    internal static ProjectAuthLocalLifecycle AcquireAdministrator(IConfiguration config) =>
        new(config, fresh: false, administrator: true);

    internal static ProjectAuthLocalLifecycle AcquireRemoteAdministrator(
        IConfiguration config, ProjectAuthRemoteScope scope) =>
        new(config, fresh: false, administrator: true, remoteScope: scope);

    internal void RevalidateAdministrator()
    {
        if (_administratorLease is null)
            throw new InvalidOperationException("Administrator custody required.");
        // If serving stopped during human confirmation, take the now-free
        // exclusive flock before continuing; a shared custody range still
        // excludes new startup or maintenance. Validate the stopped store.
        ProveAdministratorCustody();
        ValidateExisting();
    }

    internal void RequireCaptureAdministrator(SetupScope scope)
    {
        if (!ProtectedSetup || _offlineAdministrator)
            throw new InvalidOperationException("An admitted local Auth capture host is required.");
        RequireSetupScope(scope);
    }

    private void RequireSetupScope(SetupScope scope)
    {
        if (scope != _scope || _scope != CurrentSetupScope())
            throw new InvalidOperationException("Auth setup custody belongs to another store, scope or OIDC client.");
    }

    internal void RequireStoppedSetup(SetupScope scope)
    {
        if (_lease is null || _lease.SafeFileHandle.IsClosed || _serving)
            throw new InvalidOperationException("Exact stopped local Auth maintenance custody is required.");
        if (ProtectedSetup) RequireSetupScope(scope);
        ValidateExisting();
    }

    internal void ValidateCaptureRegistration(IConfiguration config)
    {
        RequireStoppedSetup(CurrentSetupScope());
        if (!ProtectedSetup)
            throw new InvalidOperationException("Protected local Auth initialization is required for capture.");
        if (_remoteScope is null)
            new ProjectAuthLocalAdministrator(config).VerifyCaptureSetup();
        else
            ProjectAuthLocalAdministrator.CreateRemote(config, _remoteScope).VerifyCaptureSetup();
    }

    // Called only by the explicit local serving entrypoint, after runtime
    // registration has succeeded. Keep the original exclusive flock for
    // the whole serving lifetime. Publishing the marker and atomically
    // downgrading range 0 admits concurrent serialized admin operations.
    public void AdmitServing() => Admit(false, null);

    /// <summary>Admit only the exact enrolled local Auth store under this lease.</summary>
    public void AdmitServing(ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        Admit(false, policy);
    }

    /// <summary>Admit only protected first-administrator capture, never normal serving.</summary>
    public void AdmitCapture() => Admit(true, null);

    private void Admit(bool capture, ProjectAuthApplicationPolicy? policy)
    {
        RequireStoppedSetup(_scope);
        if (capture)
            ValidateCaptureRegistration(_config);
        else
        {
            if (ProtectedSetup)
            {
                if (_remoteScope is null)
                    new ProjectAuthLocalAdministrator(_config).VerifyCompletedSetup(policy);
                else
                    ProjectAuthLocalAdministrator.CreateRemote(_config, _remoteScope)
                        .VerifyCompletedSetup(policy);
            }
            if (_remoteScope is not null)
                _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(_db, _remoteScope, policy
                    ?? throw new InvalidOperationException("Remote Auth requires the exact enrolled policy."));
            else if (policy is null)
                _ = ProjectAuthStore.OpenExistingLocalStore(_db, _id);
            else
                _ = ProjectAuthStore.OpenWithApplicationPolicy(_db, policy, _id);
        }
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        if (_remoteScope is null)
            ProjectAuthLocalKeyRing.VerifyExisting(_keys, _id, _origin, proof);
        else
            ProjectAuthRemoteKeyRing.VerifyExisting(_keys, _remoteScope, proof);
        Range(WriteLock, 1);
        Range(ReadLock, 0);
        _serving = true;
    }

    private static void WriteFresh(string path, byte[] content)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        using var stream = new FileStream(path, new FileStreamOptions
        {
            Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None,
            UnixCreateMode = PrivateFile
        });
        stream.Write(content);
        stream.Flush(flushToDisk: true);
    }

    public static void InitializeFresh(IConfiguration config) =>
        Initialize(config, protectedSetup: false, remoteScope: null);

    /// <summary>Prepare a fresh private store for capture and stopped policy enrollment only.</summary>
    public static void InitializeFreshForEnrollment(IConfiguration config) =>
        Initialize(config, protectedSetup: true, remoteScope: null);

    internal static void InitializeFreshForRemoteEnrollment(
        IConfiguration config, ProjectAuthRemoteScope scope) =>
        Initialize(config, protectedSetup: true, scope);

    private static void Initialize(
        IConfiguration config, bool protectedSetup, ProjectAuthRemoteScope? remoteScope)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        if (protectedSetup && string.IsNullOrWhiteSpace(config[Prefix + "Google:ClientId"]))
            throw new InvalidOperationException("Local Auth setup requires the exact OIDC client.");
        using var lifecycle = new ProjectAuthLocalLifecycle(
            config, fresh: true, protectedSetup: protectedSetup, remoteScope: remoteScope);
        Directory.CreateDirectory(lifecycle._keys, PrivateDirectory);
        if (remoteScope is null)
            _ = ProjectAuthStore.CreateLocalStore(lifecycle._db, lifecycle._id, protectedSetup);
        else
            _ = ProjectAuthStore.CreateRemoteStore(lifecycle._db, remoteScope);
        var proof = remoteScope is null
            ? ProjectAuthLocalKeyRing.InitializeFresh(lifecycle._keys, lifecycle._id, lifecycle._origin)
            : ProjectAuthRemoteKeyRing.InitializeFresh(lifecycle._keys, remoteScope);
        WriteFresh(lifecycle._proof, Encoding.UTF8.GetBytes(proof));
        WriteFresh(Path.Combine(lifecycle._control, "administrator.lock"),
            Encoding.UTF8.GetBytes(remoteScope is null ? lifecycle._id :
                remoteScope.IdentitySha256 + ":" + lifecycle._id));
        lifecycle.RefuseSidecars();
        if (remoteScope is null)
            ProjectAuthLocalKeyRing.VerifyExisting(lifecycle._keys, lifecycle._id, lifecycle._origin, proof);
        else
            ProjectAuthRemoteKeyRing.VerifyExisting(lifecycle._keys, remoteScope, proof);
        if (protectedSetup)
        {
            SyncDirectory(lifecycle._keys);
            SyncDirectory(lifecycle._data);
            if (remoteScope is null)
                new ProjectAuthLocalAdministrator(config).PrepareSetup();
            else
                ProjectAuthLocalAdministrator.CreateRemote(config, remoteScope).PrepareSetup();
        }
        // Interrupted initialization leaves the fence and partial files; no
        // automatic removal, retry-as-fresh or repair is permitted.
    }

    public void BackupAndOptionallyRotate(IConfiguration config, bool rotate) =>
        BackupCore(config, rotate, null, null);

    /// <summary>Verify an enrolled backup copy with Auth and a trusted read-only Project inventory check.</summary>
    public void BackupAndOptionallyRotate(IConfiguration config, bool rotate,
        ProjectAuthApplicationPolicy policy, Action<SqliteConnection> inspectBackup)
    {
        ArgumentNullException.ThrowIfNull(policy);
        ArgumentNullException.ThrowIfNull(inspectBackup);
        BackupCore(config, rotate, policy, inspectBackup);
    }

    private void BackupCore(IConfiguration config, bool rotate, ProjectAuthApplicationPolicy? policy,
        Action<SqliteConnection>? inspectBackup)
    {
        if (_remoteScope is not null)
            throw new InvalidOperationException("Remote Auth backup and key maintenance require separate qualification.");
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        RequireStoppedSetup(SetupScope.From(config));
        using var administratorFence = ProjectAuthLocalAdministrator.AcquireMaintenanceFence(config);
        if (ProtectedSetup)
            new ProjectAuthLocalAdministrator(config).VerifyCompletedSetup(policy);
        var backupRoot = Absolute(config[Prefix + "LocalBackupRoot"]);
        if (Within(backupRoot, _data) || Within(_data, backupRoot) ||
            Within(backupRoot, _control) || Within(_control, backupRoot))
            throw new InvalidOperationException("Independent private backup root required.");
        var backupIdentity = PrivateRoot(backupRoot);
        if (backupIdentity == PrivateRoot(_data) || backupIdentity == PrivateRoot(_control))
            throw new InvalidOperationException("Backup root aliases runtime storage.");
        var store = policy is null ? ProjectAuthStore.OpenExistingLocalStore(_db, _id)
            : ProjectAuthStore.OpenWithApplicationPolicy(_db, policy, _id);
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        ProjectAuthLocalKeyRing.VerifyForMaintenance(_keys, _id, _origin, proof);
        var backup = Path.Combine(backupRoot, Guid.NewGuid().ToString("N"));
        if (Present(backup)) throw new InvalidOperationException("Backup destination already exists.");
        Directory.CreateDirectory(backup, PrivateDirectory);
        var keys = Path.Combine(backup, "keys");
        Directory.CreateDirectory(keys, PrivateDirectory);
        var database = Path.Combine(backup, "project.sqlite");
        store.Backup(database);
        if (policy is null)
            _ = ProjectAuthStore.OpenExistingLocalStore(database, _id);
        else
        {
            _ = ProjectAuthStore.OpenWithApplicationPolicy(database, policy, _id);
            using (var copy = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = database, Mode = SqliteOpenMode.ReadOnly, Pooling = false,
            }.ToString()))
            {
                copy.Open();
                inspectBackup!(copy);
                using var integrity = copy.CreateCommand();
                integrity.CommandText = "PRAGMA integrity_check;";
                if (integrity.ExecuteScalar() is not "ok")
                    throw new InvalidOperationException("Enrolled Auth backup integrity failed.");
            }
            RefuseSidecars(database);
            _ = ProjectAuthStore.OpenWithApplicationPolicy(database, policy, _id);
        }
        foreach (var source in Directory.EnumerateFiles(_keys))
        {
            _ = Owned(source, directory: false);
            WriteFresh(Path.Combine(keys, Path.GetFileName(source)), File.ReadAllBytes(source));
        }
        WriteFresh(Path.Combine(backup, "keyring.proof"), Encoding.UTF8.GetBytes(proof));
        WriteFresh(Path.Combine(backup, "runtime.lock"), FenceBytes());
        WriteFresh(Path.Combine(backup, "administrator.lock"), Encoding.UTF8.GetBytes(_id));
        ProjectAuthLocalKeyRing.VerifyForMaintenance(keys, _id, _origin, proof);
        RefuseSidecars();
        // Complete marker only after actual SQLite integrity/identity and
        // keyring continuity verification. Partial backup is retained but
        // not a restore authorization. Restore is a separate operation.
        WriteFresh(Path.Combine(backup, "complete"), Encoding.UTF8.GetBytes(_id));
        if (rotate) ProjectAuthLocalKeyRing.RotateExisting(_keys, _id, _origin, _proof);
    }

    // A remote backup is a stopped-maintenance prerequisite, not restore
    // authorization. Keep it on a separate bound private mount. The caller's
    // host transition must observe that mount and retain exclusive custody.
    internal ProjectAuthRemoteKeyMaintenanceResult BackupAndRotateRemoteKeys(
        IConfiguration config, ProjectAuthApplicationPolicy policy, Action<SqliteConnection> inspectBackup)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        if (_remoteScope is null || !ProtectedSetup)
            throw new InvalidOperationException("Exact protected remote Auth maintenance is required.");
        ArgumentNullException.ThrowIfNull(policy);
        ArgumentNullException.ThrowIfNull(inspectBackup);
        RequireStoppedSetup(SetupScope.FromRemote(config, _remoteScope));
        using var administratorFence = ProjectAuthLocalAdministrator.AcquireRemoteMaintenanceFence(config, _remoteScope);
        var administrator = ProjectAuthLocalAdministrator.CreateRemote(config, _remoteScope);
        administrator.VerifyCompletedSetup(policy);
        var backupRoot = Absolute(config[Prefix + "Remote:MaintenanceBackupRoot"]);
        if (Within(backupRoot, _data) || Within(_data, backupRoot) ||
            Within(backupRoot, _control) || Within(_control, backupRoot))
            throw new InvalidOperationException("Independent private maintenance backup root required.");
        var backupIdentity = PrivateRoot(backupRoot);
        if (backupIdentity == _dataIdentity || backupIdentity == _controlIdentity)
            throw new InvalidOperationException("Maintenance backup aliases protected storage.");
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        ProjectAuthRemoteKeyRing.VerifyForMaintenance(_keys, _remoteScope, proof);
        var store = ProjectAuthStore.OpenRemoteWithApplicationPolicy(_db, _remoteScope, policy);
        var backupId = Guid.NewGuid().ToString("N");
        var backup = Path.Combine(backupRoot, backupId);
        if (Present(backup)) throw new InvalidOperationException("Maintenance backup already exists.");
        Directory.CreateDirectory(backup, PrivateDirectory);
        var keys = Path.Combine(backup, "keys");
        Directory.CreateDirectory(keys, PrivateDirectory);
        var database = Path.Combine(backup, "project.sqlite");
        store.Backup(database);
        _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(database, _remoteScope, policy);
        using (var copy = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = database, Mode = SqliteOpenMode.ReadOnly, Pooling = false,
        }.ToString()))
        {
            copy.Open();
            inspectBackup(copy);
            using var integrity = copy.CreateCommand();
            integrity.CommandText = "PRAGMA integrity_check;";
            if (integrity.ExecuteScalar() is not "ok")
                throw new InvalidOperationException("Remote Auth maintenance backup integrity failed.");
        }
        RefuseSidecars(database);
        _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(database, _remoteScope, policy);
        using (var copy = new FileStream(database, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
            copy.Flush(flushToDisk: true);
        foreach (var source in Directory.EnumerateFiles(_keys))
        {
            _ = Owned(source, directory: false);
            WriteFresh(Path.Combine(keys, Path.GetFileName(source)), File.ReadAllBytes(source));
        }
        WriteFresh(Path.Combine(backup, "keyring.proof"), Encoding.UTF8.GetBytes(proof));
        WriteFresh(Path.Combine(backup, "runtime.lock"), FenceBytes());
        // Preserve the exact verified fence while retaining its exclusive
        // handle. Reopening the file would conflict with FileShare.None.
        var administratorPath = Path.Combine(_control, "administrator.lock");
        var administratorBytes = Encoding.UTF8.GetBytes(_remoteScope.IdentitySha256 + ":" + _id);
        if (administratorFence.Length != administratorBytes.Length ||
            ProjectAuthRecoveryAdmission.ReadIdentity(
                administratorFence.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) !=
            Owned(administratorPath, directory: false))
            throw new InvalidOperationException("Remote administrator fence changed during backup.");
        administratorFence.Position = 0;
        var retainedFence = new byte[administratorBytes.Length];
        administratorFence.ReadExactly(retainedFence);
        if (!retainedFence.SequenceEqual(administratorBytes))
            throw new InvalidOperationException("Remote administrator fence content changed during backup.");
        WriteFresh(Path.Combine(backup, "administrator.lock"), retainedFence);
        var setupPath = Path.Combine(_control, "enrollment-setup.json");
        _ = Owned(setupPath, directory: false);
        WriteFresh(Path.Combine(backup, "enrollment-setup.json"), File.ReadAllBytes(setupPath));
        ProjectAuthRemoteKeyRing.VerifyForMaintenance(keys, _remoteScope, proof);
        RequireStoppedSetup(_scope);
        // Creating the authorized backup directory may change the parent
        // directory's link count. Keep the stable inode, device, UID and mode
        // comparison, with PrivateRoot still refusing links or unsafe modes.
        var currentBackupIdentity = PrivateRoot(backupRoot);
        if ((currentBackupIdentity with { Nlink = backupIdentity.Nlink }) != backupIdentity)
            throw new InvalidOperationException("Maintenance backup root changed.");
        SyncDirectory(keys);
        SyncDirectory(backup);
        WriteFresh(Path.Combine(backup, "complete"),
            Encoding.UTF8.GetBytes(_remoteScope.IdentitySha256 + ":" + _id));
        SyncDirectory(backup);
        SyncDirectory(backupRoot);
        var result = ProjectAuthRemoteKeyRing.RotateExisting(_keys, _remoteScope, _proof);
        // Only the explicitly replaced proof inode may change in this lease.
        _proofIdentity = Owned(_proof, directory: false);
        RequireStoppedSetup(_scope);
        return new ProjectAuthRemoteKeyMaintenanceResult(
            backupId, _remoteScope.IdentitySha256, result.EarliestExpiry, result.KeyCount);
    }

    public void Dispose()
    {
        _administratorLease?.Dispose();
        _lease?.Dispose();
    }
}
