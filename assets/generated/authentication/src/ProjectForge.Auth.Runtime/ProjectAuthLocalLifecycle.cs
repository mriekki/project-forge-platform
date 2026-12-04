using System.Text;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>Explicit local application boundary, not a Docker manager.
/// All supported local app processes and offline maintenance use the same
/// private kernel lock. The caller still must bind checkout/context/volumes,
/// ensure no other writers or privileged mounts and authorize fresh setup.
/// </summary>
public sealed class ProjectAuthLocalLifecycle : IDisposable
{
    private const string Prefix = "ProjectForge:Authentication:";
    private static readonly Uri Origin = new("https://localhost/");
    private const UnixFileMode PrivateFile = UnixFileMode.UserRead | UnixFileMode.UserWrite;
    private const UnixFileMode PrivateDirectory = PrivateFile | UnixFileMode.UserExecute;
    private readonly FileStream? _lease;
    private readonly SafeFileHandle? _administratorLease;
    private readonly IConfiguration _config;
    private readonly ProjectAuthRecoveryAdmission.Inode _dataIdentity, _controlIdentity, _fenceIdentity;
    private ProjectAuthRecoveryAdmission.Inode? _dbIdentity, _keysIdentity, _proofIdentity, _adminIdentity;
    private bool _offlineAdministrator;
    private bool _serving;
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

    private void RefuseSidecars()
    {
        foreach (var suffix in new[] { "-wal", "-shm", "-journal" })
            if (Present(_db + suffix))
                throw new InvalidOperationException("Unexpected SQLite sidecar; explicit recovery required.");
    }

    private ProjectAuthLocalLifecycle(IConfiguration config, bool fresh, bool administrator = false)
    {
        if (!OperatingSystem.IsLinux() || IntPtr.Size != 8)
            throw new InvalidOperationException("Local Auth lifecycle requires the qualified Linux application runtime.");
        _config = config;
        _uid = ProjectAuthRecoveryAdmission.EffectiveUid();
        if (_uid == 0)
            throw new InvalidOperationException("Local Auth lifecycle must run as the nonroot owner.");
        _id = config[Prefix + "LocalStoreId"] ?? "";
        if (!Uri.TryCreate(config[Prefix + "PublicOrigin"], UriKind.Absolute, out var origin))
            throw new InvalidOperationException("Exact local HTTPS origin required.");
        ProjectAuthLocalKeyRing.RequireLocalIdentity(_id, origin);
        _db = Absolute(config[Prefix + "DbPath"]);
        _data = Path.GetDirectoryName(_db)!;
        _keys = Absolute(config[Prefix + "DataProtectionKeysPath"]);
        _proof = Absolute(config[Prefix + "LocalKeyRingProofFile"]);
        _control = Path.GetDirectoryName(_proof)!;
        if (_db != Path.Combine(_data, "project.sqlite") || _keys != Path.Combine(_data, "keys") ||
            _proof != Path.Combine(_control, "keyring.proof") || Within(_data, _control) ||
            Within(_control, _data) || config[Prefix + "LocalKeyRingProof"] is not null ||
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
                _lease!.Write(Encoding.UTF8.GetBytes(_id));
                _lease!.Flush(flushToDisk: true);
            }
            else
            {
                if (administrator) ProveAdministratorCustody();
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
        var buffer = new byte[32];
        if (RandomAccess.GetLength(Handle) != buffer.Length ||
            RandomAccess.Read(Handle, buffer, 0) != buffer.Length ||
            Encoding.UTF8.GetString(buffer) != _id)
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
    }

    public static ProjectAuthLocalLifecycle AcquireExisting(IConfiguration config) => new(config, fresh: false);

    internal static ProjectAuthLocalLifecycle AcquireAdministrator(IConfiguration config) =>
        new(config, fresh: false, administrator: true);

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

    // Called only by the explicit local serving entrypoint, after runtime
    // registration has succeeded. Keep the original exclusive flock for
    // the whole serving lifetime. Publishing the marker and atomically
    // downgrading range 0 admits concurrent serialized admin operations.
    public void AdmitServing()
    {
        if (_lease is null || _serving)
            throw new InvalidOperationException("Exact local serving lease required.");
        ValidateExisting();
        _ = ProjectAuthStore.OpenExistingLocalStore(_db, _id);
        ProjectAuthLocalKeyRing.VerifyExisting(_keys, _id, Origin,
            ProjectAuthLocalKeyRing.ReadProofFile(_proof));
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

    public static void InitializeFresh(IConfiguration config)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        using var scope = new ProjectAuthLocalLifecycle(config, fresh: true);
        Directory.CreateDirectory(scope._keys, PrivateDirectory);
        _ = ProjectAuthStore.CreateLocalStore(scope._db, scope._id);
        var proof = ProjectAuthLocalKeyRing.InitializeFresh(scope._keys, scope._id, Origin);
        WriteFresh(scope._proof, Encoding.UTF8.GetBytes(proof));
        WriteFresh(Path.Combine(scope._control, "administrator.lock"), Encoding.UTF8.GetBytes(scope._id));
        scope.RefuseSidecars();
        ProjectAuthLocalKeyRing.VerifyExisting(scope._keys, scope._id, Origin, proof);
        // Interrupted initialization leaves the fence and partial files; no
        // automatic removal, retry-as-fresh or repair is permitted.
    }

    public void BackupAndOptionallyRotate(IConfiguration config, bool rotate)
    {
        if (!OperatingSystem.IsLinux()) throw new InvalidOperationException("Linux required.");
        using var administratorFence = ProjectAuthLocalAdministrator.AcquireMaintenanceFence(config);
        var backupRoot = Absolute(config[Prefix + "LocalBackupRoot"]);
        if (Within(backupRoot, _data) || Within(_data, backupRoot) ||
            Within(backupRoot, _control) || Within(_control, backupRoot))
            throw new InvalidOperationException("Independent private backup root required.");
        var backupIdentity = PrivateRoot(backupRoot);
        if (backupIdentity == PrivateRoot(_data) || backupIdentity == PrivateRoot(_control))
            throw new InvalidOperationException("Backup root aliases runtime storage.");
        var store = ProjectAuthStore.OpenExistingLocalStore(_db, _id);
        var proof = ProjectAuthLocalKeyRing.ReadProofFile(_proof);
        ProjectAuthLocalKeyRing.VerifyForMaintenance(_keys, _id, Origin, proof);
        var backup = Path.Combine(backupRoot, Guid.NewGuid().ToString("N"));
        if (Present(backup)) throw new InvalidOperationException("Backup destination already exists.");
        Directory.CreateDirectory(backup, PrivateDirectory);
        var keys = Path.Combine(backup, "keys");
        Directory.CreateDirectory(keys, PrivateDirectory);
        var database = Path.Combine(backup, "project.sqlite");
        store.Backup(database);
        _ = ProjectAuthStore.OpenExistingLocalStore(database, _id);
        foreach (var source in Directory.EnumerateFiles(_keys))
        {
            _ = Owned(source, directory: false);
            WriteFresh(Path.Combine(keys, Path.GetFileName(source)), File.ReadAllBytes(source));
        }
        WriteFresh(Path.Combine(backup, "keyring.proof"), Encoding.UTF8.GetBytes(proof));
        WriteFresh(Path.Combine(backup, "runtime.lock"), Encoding.UTF8.GetBytes(_id));
        WriteFresh(Path.Combine(backup, "administrator.lock"), Encoding.UTF8.GetBytes(_id));
        ProjectAuthLocalKeyRing.VerifyForMaintenance(keys, _id, Origin, proof);
        RefuseSidecars();
        // Complete marker only after actual SQLite integrity/identity and
        // keyring continuity verification. Partial backup is retained but
        // not a restore authorization. Restore is a separate operation.
        WriteFresh(Path.Combine(backup, "complete"), Encoding.UTF8.GetBytes(_id));
        if (rotate) ProjectAuthLocalKeyRing.RotateExisting(_keys, _id, Origin, _proof);
    }

    public void Dispose()
    {
        _administratorLease?.Dispose();
        _lease?.Dispose();
    }
}
