using System.Text;
using System.Security.Cryptography;
using System.Text.Json;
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
    private readonly ProjectAuthRecoveredAdmission? _recovered;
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
        bool protectedSetup = false, ProjectAuthRemoteScope? remoteScope = null,
        bool inspectHeldRecovery = false, ProjectAuthRecoveredAdmission? recovered = null)
    {
        if (recovered is not null && (fresh || administrator || inspectHeldRecovery || remoteScope is null))
            throw new InvalidOperationException("Recovered serving requires exact existing remote custody.");
        _recovered = recovered;
        if (inspectHeldRecovery && (fresh || administrator || remoteScope is null))
            throw new InvalidOperationException("Held recovery inspection requires exact stopped remote custody.");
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
            config.GetSection(Prefix + "Recovery").GetChildren().Any() ||
            (config[ProjectAuthIsolatedRecoveryCommand.ServingSelectionKey] is not null) != (_recovered is not null))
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
                if (inspectHeldRecovery)
                {
                    if (!ProtectedSetup) throw new InvalidOperationException("Protected held recovery required.");
                    ValidateExistingMaterial();
                }
                else ValidateExisting(probeRecovery: !administrator);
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

    private void ValidateExistingMaterial()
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
    }

    private void ValidateExisting(bool probeRecovery = true)
    {
        ValidateExistingMaterial();
        if (_recovered is not null)
        {
            if (!ProtectedSetup) throw new InvalidOperationException("Recovered serving requires protected enrolled custody.");
            _recovered.VerifyReadOnly();
            RequireSetupScope(CurrentSetupScope());
            return;
        }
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

    internal static ProjectAuthLocalLifecycle AcquireRecoveredExisting(IConfiguration config,
        ProjectAuthRemoteScope scope, ProjectAuthRecoveredAdmission recovered) =>
        new(config, fresh: false, remoteScope: scope, recovered: recovered);

    internal ProjectAuthRecoveredAdmission? RecoveredAdmission => _recovered;

    internal void VerifyRecoveredServing()
    {
        if (_recovered is null) return;
        if (!HasLiveServingLease) throw new InvalidOperationException("Recovered runtime lifetime is closed.");
        // Do not require absence of a transient legitimate SQLite journal
        // while another request writes; the Auth Store checks the mirror
        // within its own transaction.
        if (PrivateRoot(_data) != _dataIdentity || PrivateRoot(_control) != _controlIdentity ||
            Owned(Path.Combine(_data, "runtime.lock"), false) != _fenceIdentity ||
            Owned(_db, false) != _dbIdentity || Owned(_proof, false) != _proofIdentity ||
            Owned(Path.Combine(_control, "administrator.lock"), false) != _adminIdentity ||
            PrivateRoot(_keys) != _keysIdentity)
        {
            _recovered.DenyPermanently();
            throw new InvalidOperationException("Recovered runtime material identity changed.");
        }
        _recovered.VerifyExternal(requireAdmitted: true);
        _recovered.VerifyReadOnly();
    }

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
        {
            if (_recovered is not null) throw new InvalidOperationException("Recovered store cannot enroll or capture.");
            ValidateCaptureRegistration(_config);
        }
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
                    ?? throw new InvalidOperationException("Remote Auth requires the exact enrolled policy."), _recovered);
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
        _recovered?.Admit();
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
        IConfiguration config, ProjectAuthApplicationPolicy policy, Action<SqliteConnection> inspectBackup) =>
        BackupRemoteKeys(config, policy, inspectBackup, rotate: true, out _);

    internal ProjectAuthRemoteBackupResult BackupRemote(
        IConfiguration config, ProjectAuthApplicationPolicy policy, Action<SqliteConnection> inspectBackup)
    {
        var result = BackupRemoteKeys(config, policy, inspectBackup, rotate: false, out var inventory);
        return new(result.BackupId, result.ScopeIdentitySha256, result.EarliestExpiry,
            result.KeyCount, inventory!);
    }

    // Read-only verification of a specifically reviewed stopped backup. The
    // expected digest is supplied from outside the copied roots. Success is
    // artifact evidence only: it never grants restore or serving admission.
    internal void VerifyReviewedRemoteBackup(IConfiguration config, ProjectAuthApplicationPolicy policy,
        string backupId, string expectedInventorySha256, Action<SqliteConnection> inspectBackup)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        if (_remoteScope is null || !ProtectedSetup ||
            !Guid.TryParseExact(backupId, "N", out var id) || id == Guid.Empty ||
            backupId != id.ToString("N") || expectedInventorySha256 is null ||
            expectedInventorySha256.Length != 64 ||
            expectedInventorySha256.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')))
            throw new InvalidOperationException("Exact reviewed protected remote backup identity required.");
        ArgumentNullException.ThrowIfNull(policy);
        ArgumentNullException.ThrowIfNull(inspectBackup);
        RequireStoppedSetup(SetupScope.FromRemote(config, _remoteScope));
        using var administratorFence = ProjectAuthLocalAdministrator.AcquireRemoteMaintenanceFence(config, _remoteScope);
        ProjectAuthLocalAdministrator.CreateRemote(config, _remoteScope).VerifyCompletedSetup(policy);
        var root = Absolute(config[Prefix + "Remote:MaintenanceBackupRoot"]);
        var setupPath = Path.Combine(_control, "enrollment-setup.json");
        var setupIdentity = Owned(setupPath, false);
        var setupBytes = File.ReadAllBytes(setupPath);
        VerifyReviewedBackupArtifact(root, _remoteScope, backupId, expectedInventorySha256, policy,
            inspectBackup, setupBytes);
        if (Owned(setupPath, false) != setupIdentity || !File.ReadAllBytes(setupPath).SequenceEqual(setupBytes))
            throw new InvalidOperationException("Source enrollment setup changed during backup verification.");
        RequireStoppedSetup(_scope);
    }

    // Shared read-only artifact verifier. A destination recovery job has only
    // the selected backup mounted, not the original data/control or key roots.
    private void VerifyReviewedBackupArtifact(string root, ProjectAuthRemoteScope source,
        string backupId, string expectedInventorySha256, ProjectAuthApplicationPolicy policy,
        Action<SqliteConnection> inspectBackup, byte[]? expectedSourceSetup = null,
        Action<string, string, byte[]>? verifiedCopy = null)
    {
        if (!Guid.TryParseExact(backupId, "N", out var id) || id == Guid.Empty ||
            backupId != id.ToString("N") || expectedInventorySha256 is null ||
            expectedInventorySha256.Length != 64 ||
            expectedInventorySha256.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')))
            throw new InvalidOperationException("Exact reviewed backup identity required.");
        if (Within(root, _data) || Within(_data, root) || Within(root, _control) || Within(_control, root))
            throw new InvalidOperationException("Independent private maintenance backup root required.");
        var rootIdentity = PrivateRoot(root);
        if (rootIdentity == _dataIdentity || rootIdentity == _controlIdentity)
            throw new InvalidOperationException("Maintenance backup aliases protected storage.");
        var backup = Path.Combine(root, backupId);
        var backupIdentity = PrivateRoot(backup);
        var keys = Path.Combine(backup, "keys");
        var keyIdentity = PrivateRoot(keys);
        var required = new[] { "project.sqlite", "keyring.proof", "runtime.lock",
            "administrator.lock", "enrollment-setup.json" };
        var rootEntries = required.Concat(new[] { "keys", "inventory.json", "complete" })
            .OrderBy(name => name, StringComparer.Ordinal).ToArray();

        string[] Entries(string directory) => Directory.EnumerateFileSystemEntries(directory)
            .Select(path => Path.GetFileName(path)!).OrderBy(name => name, StringComparer.Ordinal).ToArray();
        void RequireRootEntries()
        {
            if (PrivateRoot(root) != rootIdentity || PrivateRoot(backup) != backupIdentity ||
                PrivateRoot(keys) != keyIdentity || !Entries(backup).SequenceEqual(rootEntries))
                throw new InvalidOperationException("Reviewed backup root or exact inventory changed.");
        }
        T ReadBound<T>(string path, Func<FileStream, T> read)
        {
            var before = Owned(path, directory: false);
            using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
            if (ProjectAuthRecoveryAdmission.ReadIdentity(
                    stream.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != before)
                throw new InvalidOperationException("Reviewed backup file identity changed.");
            var value = read(stream);
            if (Owned(path, directory: false) != before)
                throw new InvalidOperationException("Reviewed backup file identity changed.");
            return value;
        }
        byte[] Metadata(string path) => ReadBound(path, stream =>
        {
            if (stream.Length > 1024 * 1024)
                throw new InvalidOperationException("Reviewed backup metadata exceeds the supported bound.");
            var bytes = new byte[checked((int)stream.Length)];
            stream.ReadExactly(bytes);
            if (stream.ReadByte() != -1)
                throw new InvalidOperationException("Reviewed backup metadata changed.");
            return bytes;
        });
        string Hash(string path) => ReadBound(path,
            stream => Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant());
        void ExactFields(JsonElement element, IEnumerable<string> names)
        {
            if (element.ValueKind != JsonValueKind.Object ||
                !element.EnumerateObject().Select(field => field.Name)
                    .OrderBy(name => name, StringComparer.Ordinal)
                    .SequenceEqual(names.OrderBy(name => name, StringComparer.Ordinal)))
                throw new InvalidOperationException("Reviewed backup inventory fields do not match.");
        }

        RequireRootEntries();
        var keyNames = Entries(keys);
        if (keyNames.Length == 0)
            throw new InvalidOperationException("Reviewed backup has no keys.");
        var inventoryPath = Path.Combine(backup, "inventory.json");
        var inventoryBytes = Metadata(inventoryPath);
        if (Convert.ToHexString(SHA256.HashData(inventoryBytes)).ToLowerInvariant() != expectedInventorySha256)
            throw new InvalidOperationException("Reviewed backup inventory digest does not match.");
        using var inventory = JsonDocument.Parse(inventoryBytes);
        var record = inventory.RootElement;
        ExactFields(record, new[] { "schemaVersion", "backupId", "sourceScopeSha256",
            "storeId", "policyBinding", "policyVersion", "files" });
        if (record.GetProperty("schemaVersion").GetInt32() != 1 ||
            record.GetProperty("backupId").GetString() != backupId ||
            record.GetProperty("sourceScopeSha256").GetString() != source.IdentitySha256 ||
            record.GetProperty("storeId").GetString() != source.StoreId ||
            record.GetProperty("policyBinding").GetGuid() != policy.BindingId ||
            record.GetProperty("policyVersion").GetInt32() != policy.Version)
            throw new InvalidOperationException("Reviewed backup scope or policy does not match.");
        var files = record.GetProperty("files");
        var expectedFiles = required.Concat(keyNames.Select(name => "keys/" + name)).ToArray();
        ExactFields(files, expectedFiles);
        var scopeMarker = Encoding.UTF8.GetBytes(source.IdentitySha256 + ":" + source.StoreId);
        void VerifyBytes()
        {
            RequireRootEntries();
            if (!Entries(keys).SequenceEqual(keyNames) || Hash(inventoryPath) != expectedInventorySha256 ||
                !Metadata(Path.Combine(backup, "complete")).SequenceEqual(scopeMarker) ||
                !Metadata(Path.Combine(backup, "runtime.lock")).SequenceEqual(
                    Encoding.UTF8.GetBytes(ProjectAuthStore.ProtectedRemotePrefix +
                        source.IdentitySha256 + ":" + source.StoreId)) ||
                !Metadata(Path.Combine(backup, "administrator.lock")).SequenceEqual(scopeMarker) ||
                (expectedSourceSetup is not null && !Metadata(Path.Combine(backup, "enrollment-setup.json"))
                    .SequenceEqual(expectedSourceSetup)))
                throw new InvalidOperationException("Reviewed backup custody evidence does not match.");
            foreach (var relative in expectedFiles)
                if (Hash(Path.Combine(backup, relative)) != files.GetProperty(relative).GetString())
                    throw new InvalidOperationException("Reviewed backup file digest does not match.");
        }
        VerifyBytes();
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(Path.Combine(backup, "keyring.proof"));
        ProjectAuthRemoteKeyRing.VerifyForMaintenance(keys, source, proof);
        var database = Path.Combine(backup, "project.sqlite");
        RefuseSidecars(database);
        // Existing policy/identity validation uses a read-only SQLite handle.
        _ = ProjectAuthStore.OpenRemoteWithApplicationPolicy(database, source, policy);
        using (var copy = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = database, Mode = SqliteOpenMode.ReadOnly, Pooling = false,
        }.ToString()))
        {
            copy.Open();
            using var integrity = copy.CreateCommand();
            integrity.CommandText = "PRAGMA integrity_check;";
            if (integrity.ExecuteScalar() is not "ok")
                throw new InvalidOperationException("Reviewed backup database integrity failed.");
            using var credentials = copy.CreateCommand();
            credentials.CommandText =
                "SELECT COUNT(*) FROM main.sqlite_schema WHERE lower(name) GLOB 'passkey_*';";
            if (Convert.ToInt64(credentials.ExecuteScalar()) != 0)
                throw new InvalidOperationException("Passkey recovery is outside the reviewed backup scope.");
            inspectBackup(copy);
        }
        RefuseSidecars(database);
        VerifyBytes();
        if (verifiedCopy is not null)
        {
            verifiedCopy(database, files.GetProperty("project.sqlite").GetString()!,
                Metadata(Path.Combine(backup, "enrollment-setup.json")));
            RefuseSidecars(database);
            VerifyBytes();
        }
    }

    /// <summary>
    /// Fresh destination only, using a separately verified stopped-source backup.
    /// The host must supply independent physical mounts and exact source-stop
    /// evidence. This internal operation leaves external and database HOLDs;
    /// it is not an admission, enrollment, or general restore command.
    /// </summary>
    internal static void ReconstructHeldIsolatedCopy(IConfiguration configuration, string backupRoot,
        string sourceClientId, ProjectAuthApplicationPolicy policy,
        ProjectAuthIsolatedRecoveryAuthority authority, ProjectAuthIsolatedRecoveryAuthority.Selection selected,
        Action<SqliteConnection> inspectBackup, DateTimeOffset now)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        ArgumentNullException.ThrowIfNull(authority);
        ArgumentNullException.ThrowIfNull(inspectBackup);
        ArgumentNullException.ThrowIfNull(selected);
        ProjectAuthStore.ValidateApplicationPolicy(policy);
        var binding = selected.Binding;
        var destination = ProjectAuthRemoteScope.FromConfiguration(configuration);
        if (destination != binding.Destination || selected.PolicyBinding != policy.BindingId ||
            selected.PolicyVersion != policy.Version || policy.RecoveryInvalidate is null ||
            string.IsNullOrWhiteSpace(sourceClientId))
            throw new InvalidOperationException("Exact reviewed destination and offline application policy required.");
        var root = Absolute(backupRoot);
        var data = Path.GetDirectoryName(Absolute(configuration[Prefix + "DbPath"]))!;
        var control = Path.GetDirectoryName(Absolute(configuration[Prefix + "Remote:ProofFile"]))!;
        authority.RequireDisjointRoots(root, data, control);
        if (Within(root, data) || Within(data, root) || Within(root, control) || Within(control, root))
            throw new InvalidOperationException("Backup and fresh destination roots must be separate.");

        authority.WithAdvancedHold(selected, () =>
        {
            // Existing fresh initializer's custody constructor only: no
            // bootstrap account, schema provisioning, or fresh enrollment.
            using var lifecycle = new ProjectAuthLocalLifecycle(configuration, fresh: true,
                protectedSetup: true, remoteScope: destination);
            lifecycle.VerifyReviewedBackupArtifact(root, binding.Source, selected.BackupId,
                binding.BackupInventorySha256, policy, inspectBackup,
                verifiedCopy: (database, databaseDigest, setupBytes) =>
                {
                    if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("Linux required.");
                    // Copy only verified DB bytes, never the source key ring,
                    // proof, runtime fence, admin fence or setup as authority.
                    var setup = ProjectAuthLocalAdministrator.ValidateReviewedRecoverySetup(
                        setupBytes, binding.Source, sourceClientId, policy);
                    var sourceIdentity = lifecycle.Owned(database, directory: false);
                    using (var input = new FileStream(database, FileMode.Open, FileAccess.Read, FileShare.Read))
                    {
                        if (ProjectAuthRecoveryAdmission.ReadIdentity(
                            input.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != sourceIdentity)
                            throw new InvalidOperationException("Reviewed backup DB identity changed.");
                        using var output = new FileStream(lifecycle._db, new FileStreamOptions
                        {
                            Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None,
                            UnixCreateMode = PrivateFile
                        });
                        input.CopyTo(output);
                        output.Flush(flushToDisk: true);
                    }
                    if (lifecycle.Owned(database, directory: false) != sourceIdentity)
                        throw new InvalidOperationException("Reviewed backup DB changed during copy.");
                    using (var copied = File.OpenRead(lifecycle._db))
                        if (Convert.ToHexString(SHA256.HashData(copied)).ToLowerInvariant() != databaseDigest)
                            throw new InvalidOperationException("Fresh destination DB does not match reviewed backup bytes.");
                    lifecycle.RefuseSidecars();
                    SyncDirectory(lifecycle._data);
                    using (var db = new SqliteConnection(new SqliteConnectionStringBuilder
                    {
                        DataSource = lifecycle._db, Mode = SqliteOpenMode.ReadWrite, Pooling = false,
                    }.ToString()))
                    {
                        db.Open();
                        using var command = db.CreateCommand();
                        command.CommandText = "PRAGMA journal_mode=DELETE;";
                        if (command.ExecuteScalar() is not "delete")
                            throw new InvalidOperationException("Recovery requires durable rollback journal mode.");
                        command.CommandText = "PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;";
                        command.ExecuteNonQuery();
                        using var tx = db.BeginTransaction(deferred: false);
                        ProjectAuthStore.CreateHeldRecoveryMirror(db, tx, policy, binding);
                        ProjectAuthStore.InvalidateHeldIsolatedCopy(db, tx, policy, binding, now);
                        tx.Commit();
                    }
                    lifecycle.RefuseSidecars();
                    Directory.CreateDirectory(lifecycle._keys, PrivateDirectory);
                    var proof = ProjectAuthRemoteKeyRing.InitializeFresh(lifecycle._keys, destination);
                    WriteFresh(lifecycle._proof, Encoding.UTF8.GetBytes(proof));
                    WriteFresh(Path.Combine(lifecycle._control, "administrator.lock"),
                        Encoding.UTF8.GetBytes(destination.IdentitySha256 + ":" + destination.StoreId));
                    ProjectAuthRemoteKeyRing.VerifyExisting(lifecycle._keys, destination, proof);
                    ProjectAuthLocalAdministrator.CreateRemote(configuration, destination)
                        .ReconstructReviewedCompletedSetup(setup, policy);
                    _ = lifecycle.Owned(lifecycle._db, false);
                    _ = lifecycle.Owned(lifecycle._proof, false);
                    _ = lifecycle.PrivateRoot(lifecycle._keys);
                    SyncDirectory(lifecycle._keys);
                    SyncDirectory(lifecycle._data);
                    SyncDirectory(lifecycle._control);
                    // No normal ValidateExisting/AdmitServing: the v2 mirror
                    // deliberately remains HELD. Partial work is never removed
                    // or resumed as fresh.
                });
        });
    }

    // No caller-supplied success flag. Re-observe exact completed invalidation
    // and custody under BOTH the external epoch fence and stopped destination
    // lifecycle/admin fences. This digest is review evidence, not permission
    // to serve, and does not clear or mutate either HOLD.
    internal static string InspectHeldIsolatedCopy(IConfiguration configuration,
        ProjectAuthApplicationPolicy policy, ProjectAuthIsolatedRecoveryAuthority authority,
        ProjectAuthIsolatedRecoveryAuthority.Selection selected, Action<SqliteConnection> inspectRecovered,
        string? reviewedCompletion = null)
    {
        ArgumentNullException.ThrowIfNull(authority);
        ArgumentNullException.ThrowIfNull(inspectRecovered);
        ProjectAuthStore.ValidateApplicationPolicy(policy);
        var destination = ProjectAuthRemoteScope.FromConfiguration(configuration);
        if (destination != selected.Binding.Destination || selected.PolicyBinding != policy.BindingId ||
            selected.PolicyVersion != policy.Version || policy.RecoveryInvalidate is null)
            throw new InvalidOperationException("Exact reviewed recovered destination required.");
        authority.RequireDisjointRoots(Path.GetDirectoryName(Absolute(configuration[Prefix + "DbPath"]))!,
            Path.GetDirectoryName(Absolute(configuration[Prefix + "Remote:ProofFile"]))!);
        string? result = null;
        void InspectAndOptionallyComplete()
        {
            using var lifecycle = new ProjectAuthLocalLifecycle(configuration, fresh: false,
                remoteScope: destination, inspectHeldRecovery: true);
            using var admin = ProjectAuthLocalAdministrator.AcquireRemoteMaintenanceFence(configuration, destination);
            string[] Entries(string path) => Directory.EnumerateFileSystemEntries(path)
                .Select(Path.GetFileName).OrderBy(name => name, StringComparer.Ordinal).Select(name => name!).ToArray();
            string Identity(ProjectAuthRecoveryAdmission.Inode inode) =>
                FormattableString.Invariant($"{inode.DeviceMajor}:{inode.DeviceMinor}:{inode.Number}:{inode.Uid}:{inode.Mode}:{inode.Nlink}");
            string HashFile(string path)
            {
                var inode = lifecycle.Owned(path, false);
                // The existing leases already hold these two exact files
                // exclusively. Read their bound descriptors, not new opens.
                if (path == Path.Combine(lifecycle._data, "runtime.lock") ||
                    path == Path.Combine(lifecycle._control, "administrator.lock"))
                {
                    var handle = path == Path.Combine(lifecycle._data, "runtime.lock")
                        ? lifecycle.Handle : admin.SafeFileHandle;
                    var length = RandomAccess.GetLength(handle);
                    if (length is < 1 or > 256 ||
                        ProjectAuthRecoveryAdmission.ReadIdentity(handle.DangerousGetHandle().ToInt32(), "", 0x1000) != inode)
                        throw new InvalidOperationException("Recovered fence identity differs.");
                    var bytes = new byte[(int)length];
                    if (RandomAccess.Read(handle, bytes, 0) != length || lifecycle.Owned(path, false) != inode)
                        throw new InvalidOperationException("Recovered fence changed.");
                    return Identity(inode) + ":" + Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant();
                }
                using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
                if (ProjectAuthRecoveryAdmission.ReadIdentity(
                    stream.SafeFileHandle.DangerousGetHandle().ToInt32(), "", 0x1000) != inode)
                    throw new InvalidOperationException("Recovered material substituted.");
                var digest = Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
                if (lifecycle.Owned(path, false) != inode)
                    throw new InvalidOperationException("Recovered material changed.");
                return Identity(inode) + ":" + digest;
            }

            string Snapshot()
            {
                lifecycle.ValidateExistingMaterial();
                lifecycle.RequireSetupScope(lifecycle.CurrentSetupScope());
                if (!Entries(lifecycle._data).SequenceEqual(new[] { "keys", "project.sqlite", "runtime.lock" }) ||
                    !Entries(lifecycle._control).SequenceEqual(new[] {
                        "administrator.lock", "enrollment-setup.json", "keyring.proof" }))
                    throw new InvalidOperationException("Recovered material inventory is incomplete or unexpected.");
                ProjectAuthLocalAdministrator.CreateRemote(configuration, destination).VerifyCompletedSetup(policy);
                var proof = ProjectAuthLocalKeyRing.ReadProofFile(lifecycle._proof);
                ProjectAuthRemoteKeyRing.VerifyExisting(lifecycle._keys, destination, proof);
                var keys = Entries(lifecycle._keys);
                if (keys.Length != 1)
                    throw new InvalidOperationException("Fresh recovered key inventory must contain one independent key.");
                var files = new SortedDictionary<string, string>(StringComparer.Ordinal)
                {
                    ["dataRoot"] = Identity(lifecycle._dataIdentity),
                    ["controlRoot"] = Identity(lifecycle._controlIdentity),
                    ["keysRoot"] = Identity(lifecycle.PrivateRoot(lifecycle._keys)),
                    ["database"] = HashFile(lifecycle._db),
                    ["runtimeFence"] = HashFile(Path.Combine(lifecycle._data, "runtime.lock")),
                    ["administratorFence"] = HashFile(Path.Combine(lifecycle._control, "administrator.lock")),
                    ["setup"] = HashFile(Path.Combine(lifecycle._control, "enrollment-setup.json")),
                    ["proof"] = HashFile(lifecycle._proof),
                    ["keys/" + keys[0]] = HashFile(Path.Combine(lifecycle._keys, keys[0])),
                };
                return Convert.ToHexString(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(new
                {
                    version = 1, operation = selected.Binding.OperationId,
                    source = selected.Binding.Source.IdentitySha256, destination = destination.IdentitySha256,
                    inventory = selected.Binding.BackupInventorySha256, schema = selected.Binding.SchemaSha256,
                    epoch = selected.Binding.AdvancedEpoch, image = selected.ImageSha256,
                    stopped = selected.StoppedCustodySha256, policy = policy.BindingId,
                    policyVersion = policy.Version, files
                }))).ToLowerInvariant();
            }

            var before = Snapshot();
            using (var db = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = lifecycle._db, Mode = SqliteOpenMode.ReadOnly, Pooling = false
            }.ToString()))
            {
                db.Open();
                using (var tx = db.BeginTransaction(deferred: true))
                {
                    ProjectAuthStore.VerifyCompletedHeldRecovery(db, tx, policy, selected.Binding);
                    tx.Commit();
                }
                inspectRecovered(db);
            }
            if (Snapshot() != before)
                throw new InvalidOperationException("Recovered material changed during held inspection.");
            if (reviewedCompletion is not null)
            {
                if (before != reviewedCompletion)
                    throw new InvalidOperationException("Stopped recovered material differs from exact owner review.");
                using var db = new SqliteConnection(new SqliteConnectionStringBuilder
                {
                    DataSource = lifecycle._db, Mode = SqliteOpenMode.ReadWrite, Pooling = false
                }.ToString());
                db.Open();
                using var pragma = db.CreateCommand();
                pragma.CommandText = "PRAGMA journal_mode=DELETE;";
                if (pragma.ExecuteScalar() is not "delete")
                    throw new InvalidOperationException("Recovery completion requires durable SQLite rollback journal.");
                pragma.CommandText = "PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;";
                pragma.ExecuteNonQuery();
                using var tx = db.BeginTransaction(deferred: false);
                ProjectAuthStore.CommitReviewedRecoveryMirror(db, tx, policy, selected.Binding, before);
                tx.Commit();
            }
            result = before;
        }
        if (reviewedCompletion is null)
            authority.WithAdvancedHold(selected, InspectAndOptionallyComplete);
        else
            authority.WithReviewedCompletion(selected, reviewedCompletion, InspectAndOptionallyComplete);
        return result ?? throw new InvalidOperationException("Held recovery observation incomplete.");
    }

    private ProjectAuthRemoteKeyMaintenanceResult BackupRemoteKeys(
        IConfiguration config, ProjectAuthApplicationPolicy policy, Action<SqliteConnection> inspectBackup,
        bool rotate, out string? inventorySha256)
    {
        inventorySha256 = null;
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
        // Backup-only adds an exact inventory for reviewed isolated recovery.
        // This is artifact integrity evidence, not an admission or restore
        // authorization receipt. Existing rotation sets stay compatible.
        if (!rotate)
        {
            var entries = new SortedDictionary<string, string>(StringComparer.Ordinal);
            foreach (var relative in new[] { "project.sqlite", "keyring.proof",
                         "runtime.lock", "administrator.lock", "enrollment-setup.json" }
                     .Concat(Directory.EnumerateFiles(keys).Select(file => "keys/" + Path.GetFileName(file))))
            {
                var file = Path.Combine(backup, relative);
                var before = Owned(file, directory: false);
                using var stream = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.Read);
                if (ProjectAuthRecoveryAdmission.ReadIdentity(stream.SafeFileHandle.DangerousGetHandle().ToInt32(),
                    "", 0x1000) != before)
                    throw new InvalidOperationException("Remote backup inventory file identity changed.");
                entries.Add(relative, Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant());
                if (Owned(file, directory: false) != before)
                    throw new InvalidOperationException("Remote backup inventory file identity changed.");
            }
            var inventory = JsonSerializer.SerializeToUtf8Bytes(new
            {
                schemaVersion = 1, backupId, sourceScopeSha256 = _remoteScope.IdentitySha256,
                storeId = _id, policyBinding = policy.BindingId, policyVersion = policy.Version,
                files = entries,
            });
            WriteFresh(Path.Combine(backup, "inventory.json"), inventory);
            inventorySha256 = Convert.ToHexString(SHA256.HashData(inventory)).ToLowerInvariant();
            RequireStoppedSetup(_scope);
        }
        SyncDirectory(backup);
        WriteFresh(Path.Combine(backup, "complete"),
            Encoding.UTF8.GetBytes(_remoteScope.IdentitySha256 + ":" + _id));
        SyncDirectory(backup);
        SyncDirectory(backupRoot);
        var result = rotate
            ? ProjectAuthRemoteKeyRing.RotateExisting(_keys, _remoteScope, _proof)
            : ProjectAuthRemoteKeyRing.Observe(_keys, _remoteScope, proof, maintenance: true);
        // Only the explicitly replaced proof inode may change in this lease.
        if (rotate) _proofIdentity = Owned(_proof, directory: false);
        RequireStoppedSetup(_scope);
        return new ProjectAuthRemoteKeyMaintenanceResult(
            backupId, _remoteScope.IdentitySha256, result.EarliestExpiry, result.KeyCount);
    }

    public void Dispose()
    {
        _administratorLease?.Dispose();
        _lease?.Dispose();
        _recovered?.Dispose();
    }
}
