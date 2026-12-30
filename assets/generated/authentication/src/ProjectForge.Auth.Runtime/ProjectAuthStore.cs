// High-coupling Auth store: persistence, sessions, and recovery.
// Isolate edits and budget for P0 Authentication CI.
// Keep changes minimal; avoid speculative local-only ceremony.

using System;
using System.Collections.Generic;
using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Data.Sqlite;

// Contract tests exercise the offline transaction primitive without exposing
// an operator command or recovery clearance entrypoint.
[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("ProjectForge.Auth.Runtime.ContractTests")]
[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("ProjectForge.Auth.HttpContractTests")]

namespace ProjectForge.Auth.Runtime;

public sealed record ProjectAccount(
    string Id, string Email, string NormalizedEmail, bool EmailVerified,
    bool IsAdministrator, bool Disabled, long CreatedAt);
public sealed record ProjectAuthSession(
    string Token, string AccountId, DateTimeOffset ExpiresAt);
public sealed record VerifiedGoogleIdentity(
    string Issuer, string Subject, string Email, bool EmailVerified);
public sealed record ProjectInvitation(string Token, DateTimeOffset ExpiresAt)
{
    // Server-side opaque identifier, not a bearer credential. Preserve the
    // original positional construction and deconstruction contract.
    public string Id { get; init; } = string.Empty;
}

public sealed record ProjectInvitationRedemption(
    string InvitationId, string InvitedByAccountId,
    VerifiedGoogleIdentity Identity, ProjectAccount Account);

/// <summary>
/// Optional trusted application code. Write only consumer-owned tables in the
/// supplied transaction on the same database. Return false to deny admission.
/// The connection and transaction are borrowed: do not commit, roll back,
/// dispose, retain, open another store, perform external effects or run async
/// work. Auth owns commit and session issuance. This is not a sandbox.
/// </summary>
public delegate bool ProjectInvitationParticipant(
    ProjectInvitationRedemption redemption, SqliteConnection connection,
    SqliteTransaction transaction);

public sealed record ProjectInvitationCreation(
    string InvitationId, ProjectAccount Actor, string RecipientEmail, DateTimeOffset ExpiresAt);

public delegate bool ProjectInvitationCreationParticipant(
    ProjectInvitationCreation invitation, SqliteConnection connection, SqliteTransaction transaction);

public delegate bool ProjectInvitationRevocationParticipant(
    string invitationId, ProjectAccount actor, SqliteConnection connection, SqliteTransaction transaction);

public delegate bool ProjectAccountDisableParticipant(
    ProjectAccount actor, ProjectAccount target, SqliteConnection connection, SqliteTransaction transaction);

/// <summary>Creates fresh Project-owned tables on the borrowed Auth transaction.</summary>
public delegate void ProjectAuthApplicationSchemaProvisioner(
    SqliteConnection connection, SqliteTransaction transaction);

public sealed record ProjectAuthApplicationSchemaInfo(
    int SchemaVersion, string Fingerprint);

public sealed record ProjectAuthApplicationSchemaContract(
    int TargetSchemaVersion, string TargetSchema,
    IReadOnlyDictionary<int, string> SupportedSourceSchemas);

public delegate ProjectAuthApplicationSchemaInfo ProjectAuthApplicationSchemaInspector(
    SqliteConnection readOnlyConnection);

/// <summary>
/// Policy for an explicitly enrolled Project store. The same borrowed-transaction
/// rules as ProjectInvitationParticipant apply to every callback.
/// </summary>
/// <summary>Trusted offline application participant: terminate outstanding
/// action state for the exact Auth invitation IDs, including expired unused
/// invitations. No session or administrator impersonation. Borrowed transaction
/// rules apply; false rolls back all invalidation and identity changes.</summary>
public delegate bool ProjectRecoveryInvalidationParticipant(
    IReadOnlyList<string> invitationIds, SqliteConnection connection, SqliteTransaction transaction);

public sealed record ProjectAuthApplicationPolicy(
    Guid BindingId, int Version, ProjectInvitationCreationParticipant Create,
    ProjectInvitationParticipant Redeem, ProjectInvitationRevocationParticipant Revoke,
    ProjectAccountDisableParticipant Disable)
{
    // Optional for existing serving policies; mandatory for isolated recovery.
    public ProjectRecoveryInvalidationParticipant? RecoveryInvalidate { get; init; }
}

internal sealed class ProjectAuthPolicyEnrollmentException() :
    InvalidOperationException("Auth application policy enrollment does not match.");

internal sealed class ProjectInvitationQuotaException(string message) : InvalidOperationException(message);

public sealed record ProjectAuthResult(
    bool Succeeded, string ReasonCode, ProjectAuthSession? Session, ProjectAccount? Account);

/// <summary>
/// Application-local, durable SQLite identity and opaque-session store.
/// Does not read Household Registry during login or copy application users.
/// No email-only account linking, no implicit admin bootstrap, no tokens in DB.
/// </summary>
public sealed partial class ProjectAuthStore
{
    private readonly string _connString;
    private readonly string _databasePath;
    private readonly ProjectAuthRecoveryAdmission? _recovery;
    private readonly ProjectAuthRecoveredAdmission? _recovered;
    private readonly string? _localStoreId;
    private readonly string? _remoteScopeSha256;
    private readonly bool _allowProtectedLocal;
    private readonly bool _allowEphemeralDevLoopback;
    internal const string ProtectedLocalPrefix = "auth-setup-v1:";
    internal const string ProtectedRemotePrefix = "auth-remote-setup-v1:";
    private readonly ProjectAuthApplicationPolicy? _applicationPolicy;
    // Sticky per-object enrollment/unknown observation. Once the store sees
    // protected or unreadable metadata, no subsequent deletion/replacement
    // may resurrect an old direct instance as a legacy writer.
    private int _enrollmentBlocked;
    private const string GoogleIssuer = "https://accounts.google.com";
    private static readonly Regex Email = new(
        @"^[^@\s]{1,100}@[^@\s]{1,180}$", RegexOptions.CultureInvariant);
    private static readonly Regex TokenPattern = new(
        @"^[0-9a-f]{64}$", RegexOptions.CultureInvariant);

    public ProjectAuthStore(string databasePath,
        ProjectAuthRecoveryAdmission? recovery = null)
        : this(RequireNonEphemeralDirectStore(databasePath), recovery, null, false) { }

    private ProjectAuthStore(string databasePath,
        ProjectAuthRecoveryAdmission? recovery, string? localStoreId, bool initializingLocal,
        ProjectAuthApplicationPolicy? applicationPolicy = null, bool allowProtectedLocal = false,
        string? remoteScopeSha256 = null, ProjectAuthRecoveredAdmission? recovered = null,
        bool allowEphemeralDevLoopback = false)
    {
        if (string.IsNullOrWhiteSpace(databasePath))
            throw new ArgumentException("App-owned SQLite database path is required.");
        _databasePath = Path.GetFullPath(databasePath);
        _recovery = recovery;
        _recovered = recovered;
        if (recovered is not null)
        {
            if (recovery is not null || applicationPolicy is null || remoteScopeSha256 is null)
                throw new InvalidOperationException("Recovered admission is exclusive to the exact remote enrolled policy.");
            recovered.RequirePolicy(applicationPolicy);
            recovered.VerifyExternal();
        }
        _localStoreId = localStoreId;
        _remoteScopeSha256 = remoteScopeSha256;
        _allowProtectedLocal = allowProtectedLocal;
        _allowEphemeralDevLoopback = allowEphemeralDevLoopback;
        _applicationPolicy = applicationPolicy;
        _connString = new SqliteConnectionStringBuilder
        {
            DataSource = _databasePath,
            Mode = localStoreId is null && !initializingLocal && applicationPolicy is null
                ? SqliteOpenMode.ReadWriteCreate : SqliteOpenMode.ReadWrite,
            Pooling = false
        }.ToString();
        // A public direct constructor must not bypass a preexisting recovery
        // enrollment simply by omitting the optional DI-injected admission.
        // Corrupt/unreadable legacy stores are constructible for health
        // diagnostics, but become permanently non-writable (fail closed).
        if (_recovery is null && _recovered is null && ObserveEnrollmentOrUncertainty())
            throw new InvalidOperationException(
                "Recovery-enrolled Auth DB requires protected admission.");
    }

    /// <summary>
    /// Explicit fresh-store primitive for the greenfield Compose integration.
    /// Never reuses or repairs a preexisting path. A partial failure leaves the
    /// file in place for operator recovery, not a second initialization attempt.
    /// The caller owns the exclusive setup boundary and checkout/volume binding.
    /// </summary>
    public static ProjectAuthStore CreateLocalStore(string databasePath, string storeId) =>
        CreateLocalStore(databasePath, storeId, protectedSetup: false);

    internal static ProjectAuthStore CreateLocalStore(string databasePath, string storeId, bool protectedSetup)
    {
        RequireLocalStoreId(storeId);
        RequireLocalPath(databasePath, mustExist: false);
        using (var fresh = new FileStream(databasePath, FileMode.CreateNew,
                   FileAccess.Write, FileShare.None))
        {
            if (!OperatingSystem.IsWindows())
                File.SetUnixFileMode(databasePath, UnixFileMode.UserRead | UnixFileMode.UserWrite);
        }
        var initializer = new ProjectAuthStore(databasePath, null, null, true);
        initializer.InitializeCore(storeId, protectedSetup);
        return OpenLocalStore(databasePath, storeId, protectedSetup);
    }

    internal static ProjectAuthStore CreateRemoteStore(
        string databasePath, ProjectAuthRemoteScope scope)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: false);
        using (var fresh = new FileStream(databasePath, FileMode.CreateNew,
                   FileAccess.Write, FileShare.None))
        {
            if (!OperatingSystem.IsWindows())
                File.SetUnixFileMode(databasePath, UnixFileMode.UserRead | UnixFileMode.UserWrite);
        }
        var initializer = new ProjectAuthStore(databasePath, null, null, true,
            remoteScopeSha256: scope.IdentitySha256);
        initializer.InitializeCore(scope.StoreId, protectedSetup: true,
            remoteScopeSha256: scope.IdentitySha256);
        return OpenRemoteStore(databasePath, scope);
    }

    /// <summary>
    /// Local existing-store primitive. Never creates SQLite files or implicitly
    /// migrates schema. The expected identity is supplied from the independently
    /// bound checkout configuration, not discovered from the database.
    /// </summary>
    public static ProjectAuthStore OpenExistingLocalStore(string databasePath, string storeId) =>
        OpenLocalStore(databasePath, storeId, allowProtectedLocal: false);

    internal static ProjectAuthStore OpenLocalStore(string databasePath, string storeId, bool allowProtectedLocal)
    {
        RequireLocalStoreId(storeId);
        RequireLocalPath(databasePath, mustExist: true);
        RejectEphemeralDevLoopbackStore(databasePath);
        var store = new ProjectAuthStore(databasePath, null, storeId, false, allowProtectedLocal: allowProtectedLocal);
        using var db = store.OpenDatabase();
        return store;
    }

    internal static ProjectAuthStore OpenRemoteStore(
        string databasePath, ProjectAuthRemoteScope scope)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: true);
        RejectEphemeralDevLoopbackStore(databasePath);
        var store = new ProjectAuthStore(databasePath, null, scope.StoreId, false,
            allowProtectedLocal: true, remoteScopeSha256: scope.IdentitySha256);
        using var db = store.OpenDatabase();
        return store;
    }

    /// <summary>Open an explicitly enrolled, existing store without creating or migrating it.</summary>
    public static ProjectAuthStore OpenWithApplicationPolicy(string databasePath,
        ProjectAuthApplicationPolicy policy, string? localStoreId = null)
    {
        RejectEphemeralDevLoopbackStore(databasePath);
        ValidateApplicationPolicy(policy);
        if (localStoreId is not null)
        {
            RequireLocalStoreId(localStoreId);
            RequireLocalPath(databasePath, mustExist: true);
        }
        var store = new ProjectAuthStore(databasePath, null, localStoreId, false, policy, allowProtectedLocal: true);
        store.ValidateServingPolicy();
        return store;
    }

    private static void RejectEphemeralDevLoopbackStore(string databasePath)
    {
        if (string.IsNullOrWhiteSpace(databasePath) || !File.Exists(databasePath))
            return;
        databasePath = Path.GetFullPath(databasePath);

        try
        {
            var options = new SqliteConnectionStringBuilder
            {
                DataSource = databasePath,
                Mode = SqliteOpenMode.ReadOnly,
                Pooling = false
            };
            using var db = new SqliteConnection(options.ToString());
            db.Open();
            using (var markerTable = Sql(db, null, """
                SELECT COUNT(*) FROM main.sqlite_schema
                WHERE type='table' AND name='pf_local_store_identity';
                """))
                if (Convert.ToInt32(markerTable.ExecuteScalar(), CultureInfo.InvariantCulture) == 0)
                    return;

            using var marker = Sql(db, null, """
                SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;
                """);
            var storeId = marker.ExecuteScalar() as string;
            if (ProjectAuthLocalDevLoopback.IsEphemeralStoreId(storeId))
                throw new InvalidOperationException(
                    "Ephemeral dev-loopback Auth databases cannot be opened by protected Auth stores.");
        }
        catch (Exception error) when (
            error is SqliteException or IOException or UnauthorizedAccessException)
        {
            // The constructor's existing enrollment probe marks unreadable stores held.
        }
    }

    private static string RequireNonEphemeralDirectStore(string databasePath)
    {
        RejectEphemeralDevLoopbackStore(databasePath);
        return databasePath;
    }

    internal static ProjectAuthStore OpenOrCreateEphemeralDevLoopbackStore(
        string databasePath, ProjectAuthApplicationPolicy? policy = null,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema = null,
        Action<SqliteConnection, SqliteTransaction>? seedDevData = null)
        => OpenOrCreateEphemeralDevLoopbackStore(databasePath, policy,
            provisionApplicationSchema, seedDevData, ProjectAuthLocalDevLoopback.EphemeralStoreMarker);

    internal static ProjectAuthStore OpenOrCreateEphemeralDevLoopbackStore(
        string databasePath, ProjectAuthApplicationPolicy? policy,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData, string storeId)
    {
        if (!ProjectAuthLocalDevLoopback.IsEphemeralStoreId(storeId))
            throw new ArgumentException("The dev-loopback store identity is invalid.", nameof(storeId));
        if (policy is null)
        {
            if (provisionApplicationSchema is not null || seedDevData is not null)
                throw new ArgumentException("Dev-loopback application seeding requires an application policy.");
        }
        else
        {
            ValidateApplicationPolicy(policy);
            ArgumentNullException.ThrowIfNull(provisionApplicationSchema);
        }

        var exists = File.Exists(databasePath);
        RequireLocalPath(databasePath, mustExist: exists);
        ProjectAuthStore store;
        if (exists)
        {
            var existingStoreId = ReadEphemeralDevLoopbackStoreId(databasePath);
            if (!string.Equals(existingStoreId, storeId, StringComparison.Ordinal))
                throw new InvalidOperationException(
                    "The existing dev-loopback store is not bound to this checkout identity.");
            store = new ProjectAuthStore(databasePath, null,
                storeId, false, policy,
                allowProtectedLocal: true, allowEphemeralDevLoopback: true);
        }
        else
        {
            using (new FileStream(databasePath, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                if (!OperatingSystem.IsWindows())
                    File.SetUnixFileMode(databasePath, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            }
            var initializer = new ProjectAuthStore(databasePath, null, null, initializingLocal: true);
            initializer.InitializeCore(storeId);

            var bootstrap = new ProjectAuthStore(databasePath, null,
                storeId, false, policy,
                allowProtectedLocal: true, allowEphemeralDevLoopback: true);
            if (policy is null)
            {
                SeedEphemeralDevLoopbackAccounts(bootstrap, includeBootstrapOnly: false);
                store = bootstrap;
            }
            else
            {
                SeedEphemeralDevLoopbackAccounts(bootstrap, includeBootstrapOnly: true);
                store = EnrollApplicationPolicyCore(
                    databasePath, storeId, policy,
                    GoogleIssuer, "dev-loopback-admin", provisionApplicationSchema!,
                    allowEphemeralDevLoopback: true,
                    afterPolicyEnrollment: (db, tx) =>
                    {
                        SeedRemainingEphemeralDevLoopbackAccounts(db, tx);
                        seedDevData?.Invoke(db, tx);
                    });
            }
        }

        store.ValidateServingPolicy();
        ValidateEphemeralDevLoopbackStore(store, policy is not null, storeId);
        return store;
    }

    internal static string ReadEphemeralDevLoopbackStoreId(string databasePath)
    {
        using var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = databasePath,
            Mode = SqliteOpenMode.ReadOnly,
            Pooling = false
        }.ToString());
        db.Open();
        using var marker = Sql(db, null, """
            SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;
            """);
        var storeId = marker.ExecuteScalar() as string;
        if (storeId is null || !ProjectAuthLocalDevLoopback.IsEphemeralStoreId(storeId))
            throw new InvalidOperationException("The existing Auth database is not a dev-loopback store.");
        return storeId;
    }

    private static void SeedEphemeralDevLoopbackAccounts(
        ProjectAuthStore store, bool includeBootstrapOnly)
    {
        using var db = store.OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        if (includeBootstrapOnly)
        {
            InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000001",
                "admin", isAdministrator: true, disabled: false, emailVerified: false);
        }
        else
        {
            InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000001",
                "admin", isAdministrator: true, disabled: false, emailVerified: true);
            InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000002",
                "member", isAdministrator: false, disabled: false, emailVerified: true);
            InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000003",
                "revoked", isAdministrator: false, disabled: true, emailVerified: true);
        }
        tx.Commit();
    }

    private static void SeedRemainingEphemeralDevLoopbackAccounts(
        SqliteConnection db, SqliteTransaction tx)
    {
        using (var verifyAdmin = Sql(db, tx, """
            UPDATE main.accounts SET email_verified=1
            WHERE id='00000000000000000000000000000001' AND is_admin=1 AND disabled=0;
            """))
            if (verifyAdmin.ExecuteNonQuery() != 1)
                throw new InvalidOperationException("The dev-loopback bootstrap account is invalid.");
        InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000002",
            "member", isAdministrator: false, disabled: false, emailVerified: true);
        InsertEphemeralDevLoopbackAccount(db, tx, "00000000000000000000000000000003",
            "revoked", isAdministrator: false, disabled: true, emailVerified: true);
    }

    private static void InsertEphemeralDevLoopbackAccount(
        SqliteConnection db, SqliteTransaction tx, string id, string name,
        bool isAdministrator, bool disabled, bool emailVerified)
    {
        var email = name + "@dev-loopback.invalid";
        using (var account = Sql(db, tx, """
            INSERT INTO main.accounts
                (id,email,normalized_email,email_verified,is_admin,disabled,created_utc)
            VALUES($id,$email,$normalized,$verified,$admin,$disabled,$created);
            """, ("$id", id), ("$email", email), ("$normalized", email.ToUpperInvariant()),
            ("$verified", emailVerified ? 1 : 0), ("$admin", isAdministrator ? 1 : 0),
            ("$disabled", disabled ? 1 : 0), ("$created", Utc(DateTimeOffset.UtcNow))))
            account.ExecuteNonQuery();
        using (var identity = Sql(db, tx, """
            INSERT INTO main.external_identities(account_id,issuer,subject)
            VALUES($id,$issuer,$subject);
            """, ("$id", id), ("$issuer", GoogleIssuer), ("$subject", "dev-loopback-" + name)))
            identity.ExecuteNonQuery();
    }

    private static void ValidateEphemeralDevLoopbackStore(
        ProjectAuthStore store, bool hasPolicy, string expectedStoreId)
    {
        using var db = store.OpenDatabase(readOnly: true);
        ValidateEphemeralDevLoopbackAuthRecords(db, null, hasPolicy, expectedStoreId);
    }

    internal static int ValidateEphemeralDevLoopbackResetSource(
        string databasePath, Guid expectedBindingId, string expectedStoreId)
    {
        using var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = databasePath,
            Mode = SqliteOpenMode.ReadOnly,
            Pooling = false
        }.ToString());
        db.Open();
        using var tx = db.BeginTransaction(deferred: true);
        ValidateEphemeralDevLoopbackAuthRecords(
            db, tx, hasPolicy: true, expectedStoreId: expectedStoreId);
        using var policy = Sql(db, tx, """
            SELECT binding_id, policy_version FROM main.app_project_auth_policy;
            """);
        using var row = policy.ExecuteReader();
        if (!row.Read() || row.GetValue(0) is not string binding ||
            binding != expectedBindingId.ToString("N") ||
            row.GetValue(1) is not long version || version < 1 || row.Read())
            throw new InvalidOperationException("The dev-loopback application policy binding is not exact.");
        tx.Commit();
        return checked((int)version);
    }

    private static void ValidateEphemeralDevLoopbackAuthRecords(
        SqliteConnection db, SqliteTransaction? tx, bool hasPolicy, string expectedStoreId)
    {
        using (var personaTable = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema WHERE name='dev_personas';
            """))
            if (Convert.ToInt32(personaTable.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new InvalidOperationException("The legacy dev_personas schema is not supported.");
        var expected = new List<string>
        {
            "index:ix_invites_created_by", "index:ix_invites_recipient", "index:ix_sessions_account",
            "table:accounts", "table:external_identities", "table:invitations", "table:sessions",
            "table:pf_local_store_identity"
        };
        if (hasPolicy) expected.Add("table:app_project_auth_policy");
        expected.Sort(StringComparer.Ordinal);
        using (var schema = Sql(db, tx, """
            SELECT type || ':' || name FROM main.sqlite_schema
            WHERE (name IN ('accounts','external_identities','invitations','sessions',
                'pf_local_store_identity','app_project_auth_policy',
                'ix_invites_created_by','ix_invites_recipient','ix_sessions_account')
               OR tbl_name IN ('accounts','external_identities','invitations','sessions',
                'pf_local_store_identity','app_project_auth_policy'))
            AND name NOT GLOB 'sqlite_*'
            ORDER BY type, name;
            """))
        using (var rows = schema.ExecuteReader())
        {
            var actual = new List<string>();
            while (rows.Read()) actual.Add(rows.GetString(0));
            if (!actual.SequenceEqual(expected, StringComparer.Ordinal))
                throw new InvalidOperationException("The dev-loopback Auth schema inventory is unexpected.");
        }
        using (var version = Sql(db, tx, "PRAGMA main.user_version;"))
            if (Convert.ToInt32(version.ExecuteScalar(), CultureInfo.InvariantCulture) != 1)
                throw new InvalidOperationException("The dev-loopback Auth schema version is unexpected.");
        using (var marker = Sql(db, tx, """
            SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;
            """))
            if (marker.ExecuteScalar() as string != expectedStoreId)
                throw new InvalidOperationException("The dev-loopback Auth store marker is unexpected.");
        using var accounts = Sql(db, tx, """
            SELECT id,email,normalized_email,is_admin,disabled,email_verified
            FROM main.accounts ORDER BY id;
            """);
        using var accountRows = accounts.ExecuteReader();
        var expectedAccounts = new[]
        {
            ("00000000000000000000000000000001", "admin@dev-loopback.invalid", 1, 0, 1),
            ("00000000000000000000000000000002", "member@dev-loopback.invalid", 0, 0, 1),
            ("00000000000000000000000000000003", "revoked@dev-loopback.invalid", 0, 1, 1)
        };
        foreach (var expectedAccount in expectedAccounts)
        {
            if (!accountRows.Read() ||
                accountRows.GetString(0) != expectedAccount.Item1 ||
                accountRows.GetString(1) != expectedAccount.Item2 ||
                accountRows.GetString(2) != expectedAccount.Item2.ToUpperInvariant() ||
                accountRows.GetInt32(3) != expectedAccount.Item3 ||
                accountRows.GetInt32(4) != expectedAccount.Item4 ||
                accountRows.GetInt32(5) != expectedAccount.Item5)
                throw new InvalidOperationException("The dev-loopback synthetic account inventory is unexpected.");
        }
        if (accountRows.Read())
            throw new InvalidOperationException("The dev-loopback synthetic account inventory is unexpected.");
        using (var identityCount = Sql(db, tx, "SELECT COUNT(*) FROM main.external_identities;"))
            if (Convert.ToInt32(identityCount.ExecuteScalar(), CultureInfo.InvariantCulture) != 3)
                throw new InvalidOperationException("The dev-loopback synthetic identity inventory is unexpected.");
        using var identities = Sql(db, tx, """
            SELECT COUNT(*) FROM main.external_identities
            WHERE (account_id,issuer,subject) IN (
                ('00000000000000000000000000000001',$issuer,'dev-loopback-admin'),
                ('00000000000000000000000000000002',$issuer,'dev-loopback-member'),
                ('00000000000000000000000000000003',$issuer,'dev-loopback-revoked'));
            """, ("$issuer", GoogleIssuer));
        if (Convert.ToInt32(identities.ExecuteScalar(), CultureInfo.InvariantCulture) != 3)
            throw new InvalidOperationException("The dev-loopback synthetic identity inventory is unexpected.");
    }

    internal ProjectAuthSession CreateEphemeralDevLoopbackSession(
        string accountId, DateTimeOffset now, bool revoked)
    {
        if (!_allowEphemeralDevLoopback ||
            !ProjectAuthLocalDevLoopback.IsEphemeralStoreId(_localStoreId))
            throw new InvalidOperationException("Only the internal dev-loopback store can issue synthetic sessions.");
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx);
        if (AccountById(db, tx, accountId) is null)
            throw new InvalidOperationException("Synthetic dev-loopback account is not registered.");
        var session = IssueWithin(db, tx, accountId, now);
        if (revoked)
        {
            using var revoke = Sql(db, tx, """
                UPDATE main.sessions SET revoked_utc=$time WHERE token_hash=$token_hash;
                """, ("$time", Utc(now)), ("$token_hash", Hash(session.Token)));
            if (revoke.ExecuteNonQuery() != 1)
                throw new InvalidOperationException("Synthetic dev-loopback session could not be revoked.");
        }
        tx.Commit();
        return session;
    }

    internal static ProjectAuthStore OpenRemoteWithApplicationPolicy(
        string databasePath, ProjectAuthRemoteScope scope, ProjectAuthApplicationPolicy policy,
        ProjectAuthRecoveredAdmission? recovered = null)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RejectEphemeralDevLoopbackStore(databasePath);
        ValidateApplicationPolicy(policy);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: true);
        var store = new ProjectAuthStore(databasePath, null, scope.StoreId, false, policy,
            allowProtectedLocal: true, remoteScopeSha256: scope.IdentitySha256, recovered: recovered);
        store.ValidateServingPolicy();
        return store;
    }

    /// <summary>
    /// Enrolls a fresh regular Auth store after its trusted first administrator
    /// has been bootstrapped. Application schema and enrollment commit together.
    /// The caller must ensure serving is stopped and the database path is the
    /// exact Project-owned store.
    /// </summary>
    public static ProjectAuthStore EnrollApplicationPolicy(
        string databasePath, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema)
    {
        if (string.IsNullOrWhiteSpace(databasePath) ||
            !Path.IsPathFullyQualified(databasePath) || !File.Exists(databasePath))
            throw new InvalidOperationException("An existing Project-owned Auth database is required for enrollment.");
        return EnrollApplicationPolicyCore(databasePath, null, policy,
            administratorIssuer, administratorSubject, provisionApplicationSchema);
    }

    /// <summary>
    /// Enrolls a fresh, exact-identity local Auth store. The caller must stop
    /// serving and hold the existing exclusive local maintenance custody.
    /// </summary>
    public static ProjectAuthStore EnrollLocalApplicationPolicy(
        string databasePath, string storeId, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema)
    {
        RequireLocalStoreId(storeId);
        RequireLocalPath(databasePath, mustExist: true);
        return EnrollApplicationPolicyCore(databasePath, storeId, policy,
            administratorIssuer, administratorSubject, provisionApplicationSchema);
    }

    internal static ProjectAuthStore EnrollRemoteApplicationPolicy(
        string databasePath, ProjectAuthRemoteScope scope, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: true);
        return EnrollApplicationPolicyCore(databasePath, scope.StoreId, policy,
            administratorIssuer, administratorSubject, provisionApplicationSchema,
            scope.IdentitySha256);
    }

    private static ProjectAuthStore EnrollApplicationPolicyCore(
        string databasePath, string? localStoreId, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema,
        string? remoteScopeSha256 = null, bool allowEphemeralDevLoopback = false,
        Action<SqliteConnection, SqliteTransaction>? afterPolicyEnrollment = null)
    {
        ValidateApplicationPolicy(policy);
        ArgumentNullException.ThrowIfNull(provisionApplicationSchema);
        if (administratorIssuer != GoogleIssuer ||
            string.IsNullOrWhiteSpace(administratorSubject) || administratorSubject.Length > 512)
            throw new ArgumentException("The exact bootstrapped Google administrator identity is required.");

        var store = new ProjectAuthStore(databasePath, null, localStoreId, false, policy,
            allowProtectedLocal: true, remoteScopeSha256: remoteScopeSha256,
            allowEphemeralDevLoopback: allowEphemeralDevLoopback);
        using var db = store.OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        store.RefuseRecoveryMirror(db, tx);
        using (var reserved = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE name='app_project_auth_policy' COLLATE NOCASE;
            """))
            if (Convert.ToInt32(reserved.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new ProjectAuthPolicyEnrollmentException();

        var authSchema = ReadEnrollmentAuthSchema(db, tx);
        using (var objects = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
              WHERE name NOT GLOB 'sqlite_*'
              AND name NOT IN ('accounts','external_identities','invitations','sessions',
                  'pf_local_store_identity','ix_invites_created_by','ix_invites_recipient',
                  'ix_sessions_account');
            """))
            if (Convert.ToInt32(objects.ExecuteScalar(), CultureInfo.InvariantCulture) != 0 ||
                authSchema.Count(entry => entry.Type == "table") != (localStoreId is null ? 4 : 5))
                throw new InvalidOperationException("Application policy enrollment requires a fresh Auth schema.");
        var bootstrap = ReadFreshEnrollmentAdministrator(db, tx, administratorIssuer, administratorSubject);

        provisionApplicationSchema(db, tx);
        store.RefuseRecoveryMirror(db, tx);
        if (!authSchema.SequenceEqual(ReadEnrollmentAuthSchema(db, tx)) ||
            bootstrap != ReadFreshEnrollmentAdministrator(db, tx, administratorIssuer, administratorSubject))
            throw new InvalidOperationException("Application schema provisioning changed Auth schema or state.");
        store.RequireExistingLocalSchema(db, tx);
        using (var collision = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE name='app_project_auth_policy' COLLATE NOCASE;
            """))
            if (Convert.ToInt32(collision.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new InvalidOperationException("Application schema provisioning used the reserved Auth enrollment name.");
        using (var marker = Sql(db, tx, AuthPolicySchema + """
            INSERT INTO app_project_auth_policy(singleton,binding_id,policy_version)
            VALUES(1,$binding,$version);
            """, ("$binding", policy.BindingId.ToString("N")),
            ("$version", policy.Version)))
            marker.ExecuteNonQuery();
        store.RequireApplicationPolicy(db, tx);
        afterPolicyEnrollment?.Invoke(db, tx);
        if (allowEphemeralDevLoopback)
        {
            store.RequireExistingLocalSchema(db, tx);
            store.RequireApplicationPolicy(db, tx);
            ValidateEphemeralDevLoopbackAuthRecords(
                db, tx, hasPolicy: true, expectedStoreId: store._localStoreId!);
        }
        tx.Commit();
        return store;
    }

    private const string AuthPolicySchema = """
        CREATE TABLE app_project_auth_policy (
            singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),
            binding_id TEXT NOT NULL,
            policy_version INTEGER NOT NULL CHECK(policy_version>0)
        );
        """;

    private static List<(string Type, string Name, string? Definition)> ReadEnrollmentAuthSchema(
        SqliteConnection db, SqliteTransaction tx, bool includePolicy = false)
    {
        using var cmd = Sql(db, tx, """
            SELECT type, name, sql FROM main.sqlite_schema
            WHERE tbl_name IN ('accounts','external_identities','invitations','sessions','pf_local_store_identity')
               OR name IN ('passkey_schema','passkey_users','passkey_credentials',
                           'passkey_ceremonies','passkey_recent_google')
               OR ($includePolicy=1 AND tbl_name='app_project_auth_policy')
            ORDER BY name;
            """, ("$includePolicy", includePolicy ? 1 : 0));
        using var rows = cmd.ExecuteReader();
        var schema = new List<(string, string, string?)>();
        while (rows.Read())
            schema.Add((rows.GetString(0), rows.GetString(1), rows.IsDBNull(2) ? null : rows.GetString(2)));
        return schema;
    }

    private static (ProjectAccount Account, string CreatedUtc) ReadFreshEnrollmentAdministrator(
        SqliteConnection db, SqliteTransaction tx, string issuer, string subject)
    {
        using (var schema = Sql(db, tx, "PRAGMA main.user_version;"))
            if (Convert.ToInt32(schema.ExecuteScalar(), CultureInfo.InvariantCulture) != 1)
                throw new InvalidOperationException("Only a current Auth v1 store can be enrolled.");
        using var state = Sql(db, tx, """
            SELECT a.id,a.email,a.normalized_email,a.email_verified,a.is_admin,a.disabled,a.created_utc
            FROM main.accounts a JOIN main.external_identities i ON i.account_id=a.id
            WHERE a.is_admin=1 AND a.disabled=0 AND a.email_verified=0
              AND i.issuer=$issuer AND i.subject=$subject
              AND (SELECT COUNT(*) FROM main.accounts)=1
              AND (SELECT COUNT(*) FROM main.external_identities)=1
              AND NOT EXISTS (SELECT 1 FROM main.invitations)
              AND NOT EXISTS (SELECT 1 FROM main.sessions);
            """, ("$issuer", issuer), ("$subject", subject));
        using var row = state.ExecuteReader();
        if (!row.Read())
            throw new InvalidOperationException(
                "Application policy enrollment requires a fresh Auth store and its sole unverified bootstrap administrator.");
        return (ReadAccount(row), row.GetString(6));
    }

    internal static string ReadEmptyLocalSetupSchema(string databasePath, string storeId)
    {
        RequireLocalStoreId(storeId);
        RequireLocalPath(databasePath, mustExist: true);
        var store = new ProjectAuthStore(databasePath, null, storeId, false, allowProtectedLocal: true);
        return ReadEmptySetupSchema(store);
    }

    internal static string ReadEmptyRemoteSetupSchema(
        string databasePath, ProjectAuthRemoteScope scope)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: true);
        return ReadEmptySetupSchema(new ProjectAuthStore(databasePath, null, scope.StoreId,
            false, allowProtectedLocal: true, remoteScopeSha256: scope.IdentitySha256));
    }

    private static string ReadEmptySetupSchema(ProjectAuthStore store)
    {
        using var db = store.OpenDatabase(readOnly: true);
        using var tx = db.BeginTransaction(deferred: true);
        store.RequireApplicationPolicy(db, tx, optOutOnly: true);
        using (var state = Sql(db, tx, """
            SELECT EXISTS(SELECT 1 FROM main.accounts)
                OR EXISTS(SELECT 1 FROM main.external_identities)
                OR EXISTS(SELECT 1 FROM main.invitations)
                OR EXISTS(SELECT 1 FROM main.sessions);
            """))
            if (state.ExecuteScalar() is not 0L)
                throw new InvalidOperationException("Local capture requires an empty Auth store.");

        using var schema = Sql(db, tx, """
            SELECT type, name, tbl_name, sql FROM main.sqlite_schema
            WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name;
            """);
        using var rows = schema.ExecuteReader();
        var definitions = new List<string?[]>();
        while (rows.Read())
            definitions.Add([rows.GetString(0), rows.GetString(1), rows.GetString(2),
                rows.IsDBNull(3) ? null : rows.GetString(3)]);
        return Convert.ToHexString(SHA256.HashData(
            System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(definitions)));
    }

    internal static bool HasProtectedLocalIdentity(string databasePath, string storeId)
    {
        RequireLocalStoreId(storeId);
        RequireLocalPath(databasePath, mustExist: true);
        var store = new ProjectAuthStore(databasePath, null, storeId, false, allowProtectedLocal: true);
        using var db = store.OpenDatabase(readOnly: true);
        using var identity = Sql(db, null, "SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;");
        return identity.ExecuteScalar() as string == ProtectedLocalPrefix + storeId;
    }

    internal static bool HasProtectedRemoteIdentity(
        string databasePath, ProjectAuthRemoteScope scope)
    {
        ArgumentNullException.ThrowIfNull(scope);
        RequireLocalStoreId(scope.StoreId);
        RequireLocalPath(databasePath, mustExist: true);
        var store = new ProjectAuthStore(databasePath, null, scope.StoreId, false,
            allowProtectedLocal: true, remoteScopeSha256: scope.IdentitySha256);
        using var db = store.OpenDatabase(readOnly: true);
        using var identity = Sql(db, null,
            "SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;");
        return identity.ExecuteScalar() as string == RemoteStoreMarker(scope);
    }

    private static string RemoteStoreMarker(ProjectAuthRemoteScope scope) =>
        ProtectedRemotePrefix + scope.IdentitySha256 + ":" + scope.StoreId;

    internal static void ValidateApplicationPolicy(ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        if (policy.BindingId == Guid.Empty || policy.Version < 1 ||
            policy.Create is null || policy.Redeem is null || policy.Revoke is null || policy.Disable is null)
            throw new ArgumentException("A complete and explicitly bound Auth application policy is required.",
                nameof(policy));
    }

    internal bool HasApplicationPolicy => _applicationPolicy is not null;

    private static void RequireLocalStoreId(string storeId)
    {
        if (!Guid.TryParseExact(storeId, "N", out var value) || value == Guid.Empty ||
            !string.Equals(storeId, value.ToString("N"), StringComparison.Ordinal))
            throw new InvalidOperationException("An exact local Auth store identity is required.");
    }

    private static void RequireLocalPath(string path, bool mustExist)
    {
        if (string.IsNullOrWhiteSpace(path) || !Path.IsPathFullyQualified(path))
            throw new InvalidOperationException("An absolute local Auth store path is required.");
        var file = new FileInfo(path);
        if (file.LinkTarget is not null || (mustExist && !file.Exists) ||
            (!mustExist && file.Exists) || file.Directory is null ||
            !file.Directory.Exists || file.Directory.LinkTarget is not null)
            throw new InvalidOperationException("Local Auth store path is missing, linked or already exists.");
    }

    private void RequireExistingLocalSchema(SqliteConnection db, SqliteTransaction? tx = null) =>
        RequireExistingLocalSchema(db, tx, _localStoreId, _allowProtectedLocal, _remoteScopeSha256);

    private static void RequireExistingLocalSchema(SqliteConnection db, SqliteTransaction? tx,
        string? localStoreId, bool allowProtectedLocal, string? remoteScopeSha256)
    {
        // A missing local-mode selection may not silently grant ordinary
        // legacy access to an already marked local database. Existing legacy
        // databases have no marker; the explicit initializer creates it last.
        if (localStoreId is null)
        {
            using var marker = Sql(db, tx, """
                SELECT COUNT(*) FROM main.sqlite_schema WHERE name='pf_local_store_identity';
                """);
            if (Convert.ToInt32(marker.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new InvalidOperationException("A marked local Auth store requires its exact existing-store identity.");
            return;
        }
        using (var schema = Sql(db, tx, "PRAGMA main.user_version;"))
            if (Convert.ToInt32(schema.ExecuteScalar(), CultureInfo.InvariantCulture) != 1)
                throw new InvalidOperationException("Local Auth store schema is not current; explicit migration required.");
        using (var tables = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE type='table' AND name IN
                ('accounts','external_identities','invitations','sessions','pf_local_store_identity');
            """))
            if (Convert.ToInt32(tables.ExecuteScalar(), CultureInfo.InvariantCulture) != 5)
                throw new InvalidOperationException("Local Auth store schema or identity is incomplete.");
        using var identity = Sql(db, tx, "SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;");
        var recordedId = identity.ExecuteScalar() as string;
        if (remoteScopeSha256 is not null)
        {
            if (!allowProtectedLocal ||
                recordedId != ProtectedRemotePrefix + remoteScopeSha256 + ":" + localStoreId)
                throw new InvalidOperationException("Remote Auth store scope does not match this target.");
            return;
        }
        if (recordedId != localStoreId &&
            (!allowProtectedLocal || recordedId != ProtectedLocalPrefix + localStoreId))
            throw new InvalidOperationException("Local Auth store identity does not match this checkout.");
    }

    private bool ObserveEnrollmentOrUncertainty()
    {
        if (Volatile.Read(ref _enrollmentBlocked) != 0) return true;
        try
        {
            if (!ProjectAuthRecoveryAdmission.LegacyDatabaseHasRecoveryMarker(_databasePath))
                return false;
        }
        catch (Exception ex) when (ex is SqliteException or IOException
            or UnauthorizedAccessException)
        {
            // No caller can treat an unreadable/ambiguous enrollment probe
            // as positive authority to create/open a legacy writer.
            Volatile.Write(ref _enrollmentBlocked, 1);
            return false;
        }
        Volatile.Write(ref _enrollmentBlocked, 1);
        return true;
    }

    private void RefuseWhileHeld(bool readOnly = false)
    {
        if (_recovered is not null)
        {
            _recovered.VerifyExternal(requireAdmitted: !readOnly);
            return;
        }
        if (_recovery is not null || Volatile.Read(ref _enrollmentBlocked) != 0 ||
            ObserveEnrollmentOrUncertainty() ||
            Volatile.Read(ref _enrollmentBlocked) != 0)
            throw new InvalidOperationException(
                "Project Auth recovery is held or enrollment is uncertain.");
    }

    private SqliteConnection OpenDatabase(bool readOnly = false)
    {
        // Security boundary against bypassing only the middleware via direct
        // store calls, including session issuance/revocation and passkeys.
        RefuseWhileHeld(readOnly);
        if (_localStoreId is not null)
            RequireLocalPath(_databasePath, mustExist: true);
        var db = new SqliteConnection(readOnly
            ? new SqliteConnectionStringBuilder(_connString) { Mode = SqliteOpenMode.ReadOnly }.ToString()
            : _connString);
        try
        {
            db.Open();
            using (var pragma = db.CreateCommand())
            {
                pragma.CommandText = "PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;";
                pragma.ExecuteNonQuery();
            }
            RefuseRecoveryMirror(db, null);
            RequireExistingLocalSchema(db);
            return db;
        }
        catch
        {
            db.Dispose();
            throw;
        }
    }

    private void RefuseRecoveryMirror(SqliteConnection db, SqliteTransaction? tx)
    {
        if (_recovered is not null)
        {
            _recovered.VerifyDatabase(db, tx);
            return;
        }
        using var marker = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE type='table' AND name='auth_recovery_mirror';
            """);
        if (Convert.ToInt32(marker.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
            Volatile.Write(ref _enrollmentBlocked, 1);
        if (Volatile.Read(ref _enrollmentBlocked) != 0)
            throw new InvalidOperationException("Recovery-enrolled Auth DB cannot be opened for traffic.");
    }

    internal void ValidateServingPolicy()
    {
        using var db = OpenDatabase(readOnly: true);
        using var tx = db.BeginTransaction(deferred: true);
        RequireApplicationPolicy(db, tx);
        using var version = Sql(db, tx, "PRAGMA main.user_version;");
        using var tables = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema WHERE type='table'
            AND name IN ('accounts','external_identities','invitations','sessions');
            """);
        if (Convert.ToInt32(version.ExecuteScalar(), CultureInfo.InvariantCulture) != 1 ||
            Convert.ToInt32(tables.ExecuteScalar(), CultureInfo.InvariantCulture) != 4)
            throw new InvalidOperationException("An initialized Auth store is required for serving.");
    }

    private void RequireApplicationPolicy(SqliteConnection db, SqliteTransaction? tx,
        bool optOutOnly = false)
    {
        RefuseRecoveryMirror(db, tx);
        RequireApplicationPolicyMarker(db, tx, _applicationPolicy, optOutOnly);
    }

    private static void RequireApplicationPolicyMarker(SqliteConnection db, SqliteTransaction? tx,
        ProjectAuthApplicationPolicy? policy, bool optOutOnly = false)
    {
        using (var marker = Sql(db, tx, """
            SELECT s.name, s.type, p.type, p.ncol FROM main.sqlite_schema s
            LEFT JOIN pragma_table_list p ON p.schema='main' AND p.name=s.name
            WHERE s.name='app_project_auth_policy' COLLATE NOCASE;
            """))
        using (var row = marker.ExecuteReader())
        {
            if (!row.Read())
            {
                if (policy is not null)
                    throw new ProjectAuthPolicyEnrollmentException();
                return;
            }
            if (policy is null || optOutOnly || row.GetString(0) != "app_project_auth_policy" ||
                row.GetString(1) != "table" || row.IsDBNull(2) || row.GetString(2) != "table" ||
                row.GetInt32(3) != 3 || row.Read())
                throw new ProjectAuthPolicyEnrollmentException();
        }
        using (var columns = Sql(db, tx, """
            SELECT count(*) FROM pragma_table_xinfo('app_project_auth_policy', 'main')
            WHERE hidden=0 AND "notnull"=1 AND dflt_value IS NULL AND (
                (cid=0 AND name='singleton' AND type='INTEGER' AND pk=1) OR
                (cid=1 AND name='binding_id' AND type='TEXT' AND pk=0) OR
                (cid=2 AND name='policy_version' AND type='INTEGER' AND pk=0));
            """))
            if (Convert.ToInt32(columns.ExecuteScalar(), CultureInfo.InvariantCulture) != 3)
                throw new ProjectAuthPolicyEnrollmentException();
        using var enrollment = Sql(db, tx, """
            SELECT singleton, binding_id, policy_version FROM main.app_project_auth_policy;
            """);
        using var values = enrollment.ExecuteReader();
        if (!values.Read() || values.GetValue(0) is not 1L ||
            values.GetValue(1) is not string binding || binding != policy.BindingId.ToString("N") ||
            values.GetValue(2) is not long version || version != policy.Version || values.Read())
            throw new ProjectAuthPolicyEnrollmentException();
    }

    /// <summary>
    /// Invalidates credentials in an existing, policy-enrolled regular restore copy.
    /// The caller verifies the backup and exact application instance and keeps the
    /// copy private and offline. This operation does not admit it to serving.
    /// The trusted participant performs app-owned DML only and records or verifies
    /// the app's restore generation on the borrowed transaction. This is not a sandbox.
    /// If commit cannot be verified on the exact offline copy, discard and restage it.
    /// </summary>
    public static void InvalidateRestoredRegularStore(string databasePath,
        ProjectAuthApplicationPolicy policy, ProjectRecoveryInvalidationParticipant participant,
        DateTimeOffset now)
    {
        ValidateApplicationPolicy(policy);
        ArgumentNullException.ThrowIfNull(participant);
        RequireLocalPath(databasePath, mustExist: true);
        using var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = databasePath,
            Mode = SqliteOpenMode.ReadWrite,
            ForeignKeys = true,
            Pooling = false
        }.ToString());
        db.Open();
        using var tx = db.BeginTransaction(deferred: false);

        void RequireRegularEnrollment()
        {
            using var unsupported = Sql(db, tx, """
                SELECT EXISTS(SELECT 1 FROM main.sqlite_schema
                    WHERE lower(name) IN ('pf_local_store_identity','auth_recovery_mirror')
                       OR lower(name) GLOB 'passkey_*');
                """);
            using var version = Sql(db, tx, "PRAGMA main.user_version;");
            if (unsupported.ExecuteScalar() is not 0L || version.ExecuteScalar() is not 1L)
                throw new InvalidOperationException("Restore invalidation requires a regular Auth v1 store without passkeys.");
            RequireApplicationPolicyMarker(db, tx, policy);
        }

        void RequireIntegrity()
        {
            using var integrity = Sql(db, tx, "PRAGMA main.integrity_check;");
            using var foreignKeys = Sql(db, tx, "PRAGMA main.foreign_key_check;");
            using var violations = foreignKeys.ExecuteReader();
            if (integrity.ExecuteScalar() is not "ok" || violations.Read())
                throw new InvalidOperationException("Restored database integrity failed.");
        }

        RequireRegularEnrollment();
        RequireIntegrity();
        // Let SQLite normalize the same DDL used by initialization without modifying the copy.
        using (var expected = new SqliteConnection("Data Source=:memory:;Pooling=False"))
        {
            expected.Open();
            using var reference = expected.BeginTransaction();
            using var create = Sql(expected, reference, AuthV1Schema + AuthPolicySchema);
            create.ExecuteNonQuery();
            if (!ReadEnrollmentAuthSchema(db, tx, includePolicy: true)
                .SequenceEqual(ReadEnrollmentAuthSchema(expected, reference, includePolicy: true)))
                throw new InvalidOperationException("Restored Auth schema does not match the supported schema.");
        }

        using var schemaVersion = Sql(db, tx, "PRAGMA main.schema_version;");
        var beforeVersion = schemaVersion.ExecuteScalar();
        var schema = ReadDatabaseSchemaSha256(db, tx, isolatedRecovery: false);
        var invalidatedAt = Utc(now);
        var core = ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: true);
        var ids = InvalidateOutstandingCredentials(db, tx, invalidatedAt, core);
        if (!participant(ids, db, tx))
            throw new InvalidOperationException("Application restore reconciliation refused.");

        if (ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: false) != core ||
            !Equals(beforeVersion, schemaVersion.ExecuteScalar()) ||
            ReadDatabaseSchemaSha256(db, tx, isolatedRecovery: false) != schema)
            throw new InvalidOperationException("Restore reconciliation changed Auth records or database schema.");
        RequireRegularEnrollment();
        RequireIntegrity();
        tx.Commit();
    }

    // Internal transaction building block for the separately authorized
    // isolated recovery driver. NOT an operator entrypoint or fence/epoch
    // authority. The driver must already hold external recovery custody,
    // verify the exact copied backup and install its operation-bound HELD
    // mirror before invoking this. No path opens, copy, admission or clear
    // operation is supplied here. Existing hold-only paths stay closed.
    internal sealed record IsolatedRecoveryBinding(
        string OperationId, string BackupInventorySha256, string SchemaSha256,
        ProjectAuthRemoteScope Source, ProjectAuthRemoteScope Destination,
        long PreviousEpoch, long AdvancedEpoch);

    internal static string IsolatedRecoverySchemaSha256(SqliteConnection db, SqliteTransaction? tx) =>
        ReadDatabaseSchemaSha256(db, tx, isolatedRecovery: true);

    private static string ReadDatabaseSchemaSha256(SqliteConnection db, SqliteTransaction? tx,
        bool isolatedRecovery)
    {
        // Bind the exact reviewed same-image application + Auth schema,
        // including indexes, triggers and views, rather than assume unknown
        // application tables contain no independent credential mechanisms.
        using var schema = Sql(db, tx, """
            SELECT type,name,tbl_name,sql FROM main.sqlite_schema
            WHERE $isolated=0 OR (name NOT GLOB 'sqlite_*' AND tbl_name != 'auth_recovery_mirror')
            ORDER BY type,name;
            """, ("$isolated", isolatedRecovery ? 1 : 0));
        using var rows = schema.ExecuteReader();
        var definitions = new List<string?[]>();
        while (rows.Read())
            definitions.Add([rows.GetString(0), rows.GetString(1), rows.GetString(2),
                rows.IsDBNull(3) ? null : rows.GetString(3)]);
        return Convert.ToHexString(SHA256.HashData(
            System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(definitions))).ToLowerInvariant();
    }

    internal static void CreateHeldRecoveryMirror(SqliteConnection db, SqliteTransaction tx,
        ProjectAuthApplicationPolicy policy, IsolatedRecoveryBinding binding)
    {
        RequireExistingLocalSchema(db, tx, binding.Source.StoreId, true, binding.Source.IdentitySha256);
        RequireApplicationPolicyMarker(db, tx, policy);
        if (IsolatedRecoverySchemaSha256(db, tx) != binding.SchemaSha256)
            throw new InvalidOperationException("Reviewed recovery schema does not match.");
        // No IF NOT EXISTS: a preexisting mirror is a different or partial
        // recovery. Never replace or reuse it.
        using var marker = Sql(db, tx, """
            CREATE TABLE main.auth_recovery_mirror(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version INTEGER NOT NULL CHECK(schema_version=2),
                phase TEXT NOT NULL, operation_id TEXT NOT NULL, scope_id TEXT NOT NULL,
                source_scope_sha256 TEXT NOT NULL, backup_inventory_sha256 TEXT NOT NULL,
                previous_epoch INTEGER NOT NULL, advanced_epoch INTEGER NOT NULL,
                invalidation_complete INTEGER NOT NULL CHECK(invalidation_complete IN (0,1)));
            INSERT INTO main.auth_recovery_mirror VALUES(1,2,'HELD',$operation,$destination,$source,
                $backup,$previous,$advanced,0);
            """, ("$operation", binding.OperationId), ("$destination", binding.Destination.IdentitySha256),
            ("$source", binding.Source.IdentitySha256), ("$backup", binding.BackupInventorySha256),
            ("$previous", binding.PreviousEpoch), ("$advanced", binding.AdvancedEpoch));
        marker.ExecuteNonQuery();
    }

    // Only called with a borrowed exclusive transaction over an isolated
    // destination copy. The caller owns the commit; an exception must abort
    // the entire transaction. Invalidation is never a positive permit.
    internal static void InvalidateHeldIsolatedCopy(SqliteConnection db, SqliteTransaction tx,
        ProjectAuthApplicationPolicy policy, IsolatedRecoveryBinding binding, DateTimeOffset now)
    {
        ValidateApplicationPolicy(policy);
        ArgumentNullException.ThrowIfNull(binding);
        var participant = policy.RecoveryInvalidate ??
            throw new InvalidOperationException("Exact offline application invalidation policy required.");
        var source = binding.Source;
        var destination = binding.Destination;
        static bool Digest(string value) => value is not null && value.Length == 64 &&
            value.All(c => c is >= '0' and <= '9' or >= 'a' and <= 'f');
        if (!Guid.TryParseExact(binding.OperationId, "N", out var operation) ||
            operation == Guid.Empty || operation.ToString("N") != binding.OperationId ||
            !Digest(binding.BackupInventorySha256) || !Digest(binding.SchemaSha256) ||
            source.OwnerRepo != destination.OwnerRepo || source.AppSlug != destination.AppSlug ||
            source.Environment == destination.Environment || source.StoreId == destination.StoreId ||
            source.PublicOrigin == destination.PublicOrigin ||
            source.PolicyInventorySha256 != destination.PolicyInventorySha256 ||
            new[] { source.DataRootIdentitySha256, source.ControlRootIdentitySha256,
                destination.DataRootIdentitySha256, destination.ControlRootIdentitySha256 }.Distinct().Count() != 4 ||
            binding.PreviousEpoch < 0 || binding.PreviousEpoch == long.MaxValue ||
            binding.AdvancedEpoch != binding.PreviousEpoch + 1)
            throw new InvalidOperationException("Exact isolated recovery binding required.");
        // Reuse existing exact source marker and policy validation, without
        // weakening the normal Store constructor / OpenDatabase HOLD checks.
        RequireExistingLocalSchema(db, tx, source.StoreId, true, source.IdentitySha256);
        RequireApplicationPolicyMarker(db, tx, policy);
        RequireHeldRecoveryMirror(db, tx, binding, 0);
        using (var unsupported = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE lower(name) GLOB 'passkey_*';
            """))
            if (Convert.ToInt64(unsupported.ExecuteScalar()) != 0)
                throw new InvalidOperationException("Passkey recovery is outside the isolated profile.");
        if (IsolatedRecoverySchemaSha256(db, tx) != binding.SchemaSha256)
            throw new InvalidOperationException("Reviewed recovery schema does not match.");
        // Bind the exact expected terminal state as well as the original
        // hashes, ownership and audit timestamps. Existing terminal dates
        // must not change, including through a trusted application callback.
        var invalidatedAt = Utc(now);
        var core = ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: true);
        var ids = InvalidateOutstandingCredentials(db, tx, invalidatedAt, core);
        if (!participant(ids, db, tx))
            throw new InvalidOperationException("Application recovery invalidation refused.");
        using (var pending = Sql(db, tx, """
            SELECT EXISTS(SELECT 1 FROM main.sessions WHERE revoked_utc IS NULL)
                OR EXISTS(SELECT 1 FROM main.invitations WHERE consumed_utc IS NULL);
            """))
            if (pending.ExecuteScalar() is not 0L)
                throw new InvalidOperationException("Recovered authentication is not completely invalidated.");
        if (ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: false) != core ||
            IsolatedRecoverySchemaSha256(db, tx) != binding.SchemaSha256)
            throw new InvalidOperationException("Recovery invalidation changed protected inventory.");
        RequireExistingLocalSchema(db, tx, source.StoreId, true, source.IdentitySha256);
        RequireApplicationPolicyMarker(db, tx, policy);
        RequireHeldRecoveryMirror(db, tx, binding, 0);
        using (var identity = Sql(db, tx, """
            UPDATE main.pf_local_store_identity SET store_id=$destination
            WHERE singleton=1 AND store_id=$source;
            """, ("$destination", RemoteStoreMarker(destination)), ("$source", RemoteStoreMarker(source))))
            if (identity.ExecuteNonQuery() != 1)
                throw new InvalidOperationException("Isolated recovery source identity changed.");
        using (var marker = Sql(db, tx, """
            UPDATE main.auth_recovery_mirror SET invalidation_complete=1
            WHERE singleton=1 AND schema_version=2 AND phase='HELD' AND invalidation_complete=0;
            """))
            if (marker.ExecuteNonQuery() != 1)
                throw new InvalidOperationException("Isolated recovery result cannot be recorded.");
        RequireHeldRecoveryMirror(db, tx, binding, 1);
        using var integrity = Sql(db, tx, "PRAGMA integrity_check;");
        if (integrity.ExecuteScalar() is not "ok")
            throw new InvalidOperationException("Isolated recovery database integrity failed.");
    }

    private static string ReadInvalidationInventory(SqliteConnection db, SqliteTransaction tx,
        string invalidatedAt, bool expectedTerminal)
    {
        using var command = Sql(db, tx, """
            SELECT json_array(
                (SELECT json_group_array(json(row)) FROM (
                    SELECT json_array(id,email,normalized_email,email_verified,is_admin,disabled,created_utc) AS row
                    FROM main.accounts ORDER BY id)),
                (SELECT json_group_array(json(row)) FROM (
                    SELECT json_array(account_id,issuer,subject) AS row
                    FROM main.external_identities ORDER BY issuer,subject)),
                (SELECT json_group_array(json(row)) FROM (
                    SELECT json_array(id,recipient_email,recipient_normalized,token_hash,expires_utc,created_by,created_utc,
                        CASE WHEN $expected=1 THEN coalesce(consumed_utc,$time) ELSE consumed_utc END) AS row
                    FROM main.invitations ORDER BY id)),
                (SELECT json_group_array(json(row)) FROM (
                    SELECT json_array(token_hash,account_id,created_utc,expires_utc,
                        CASE WHEN $expected=1 THEN coalesce(revoked_utc,$time) ELSE revoked_utc END) AS row
                    FROM main.sessions ORDER BY token_hash)));
            """, ("$expected", expectedTerminal ? 1 : 0), ("$time", invalidatedAt));
        return (string)command.ExecuteScalar()!;
    }

    private static IReadOnlyList<string> InvalidateOutstandingCredentials(SqliteConnection db,
        SqliteTransaction tx, string invalidatedAt, string expectedCore)
    {
        var ids = new List<string>();
        using (var command = Sql(db, tx,
            "SELECT id FROM main.invitations WHERE consumed_utc IS NULL ORDER BY id;"))
        using (var rows = command.ExecuteReader())
            while (rows.Read()) ids.Add(rows.GetString(0));
        using (var command = Sql(db, tx, """
            UPDATE main.sessions SET revoked_utc=$time WHERE revoked_utc IS NULL;
            UPDATE main.invitations SET consumed_utc=$time WHERE consumed_utc IS NULL;
            """, ("$time", invalidatedAt)))
            command.ExecuteNonQuery();
        if (ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: false) != expectedCore)
            throw new InvalidOperationException("Recovery invalidation changed core audit state.");
        return ids.AsReadOnly();
    }

    private static void RequireHeldRecoveryMirror(SqliteConnection db, SqliteTransaction? tx,
        IsolatedRecoveryBinding binding, long invalidated, string phase = "HELD")
        {
            using var marker = Sql(db, tx, """
                SELECT singleton,schema_version,phase,operation_id,scope_id,source_scope_sha256,
                    backup_inventory_sha256,previous_epoch,advanced_epoch,invalidation_complete
                FROM main.auth_recovery_mirror;
                """);
            using var row = marker.ExecuteReader();
            if (!row.Read() || row.GetValue(0) is not 1L || row.GetValue(1) is not 2L ||
                row.GetString(2) != phase || row.GetString(3) != binding.OperationId ||
                row.GetString(4) != binding.Destination.IdentitySha256 || row.GetString(5) != binding.Source.IdentitySha256 ||
                row.GetString(6) != binding.BackupInventorySha256 ||
                row.GetValue(7) is not long previous || previous != binding.PreviousEpoch ||
                row.GetValue(8) is not long advanced || advanced != binding.AdvancedEpoch ||
                row.GetValue(9) is not long result || result != invalidated || row.Read())
                throw new InvalidOperationException("Exact isolated recovery HOLD mirror required.");
        }

    internal static void VerifyCompletedHeldRecovery(SqliteConnection db, SqliteTransaction tx,
        ProjectAuthApplicationPolicy policy, IsolatedRecoveryBinding binding)
    {
        ValidateApplicationPolicy(policy);
        RequireExistingLocalSchema(db, tx, binding.Destination.StoreId, true, binding.Destination.IdentitySha256);
        RequireApplicationPolicyMarker(db, tx, policy);
        RequireHeldRecoveryMirror(db, tx, binding, 1);
        if (IsolatedRecoverySchemaSha256(db, tx) != binding.SchemaSha256)
            throw new InvalidOperationException("Recovered schema differs from the reviewed backup.");
        using (var command = Sql(db, tx, """
            SELECT EXISTS(SELECT 1 FROM main.sessions WHERE revoked_utc IS NULL)
                OR EXISTS(SELECT 1 FROM main.invitations WHERE consumed_utc IS NULL)
                OR EXISTS(SELECT 1 FROM main.sqlite_schema WHERE lower(name) GLOB 'passkey_*');
            """))
            if (command.ExecuteScalar() is not 0L)
                throw new InvalidOperationException("Recovered authentication is not completely invalidated.");
        using var integrity = Sql(db, tx, "PRAGMA integrity_check;");
        if (integrity.ExecuteScalar() is not "ok")
            throw new InvalidOperationException("Recovered database integrity failed.");
    }

    // Only the offline completion entrypoint calls this after recomputing
    // the exact reviewed held-material digest under both exclusive fences.
    internal static void CommitReviewedRecoveryMirror(SqliteConnection db, SqliteTransaction tx,
        ProjectAuthApplicationPolicy policy, IsolatedRecoveryBinding binding, string completion)
    {
        if (completion is null || completion.Length != 64 ||
            completion.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')))
            throw new InvalidOperationException("Exact reviewed completion digest required.");
        VerifyCompletedHeldRecovery(db, tx, policy, binding);
        using var command = Sql(db, tx, """
            ALTER TABLE main.auth_recovery_mirror ADD COLUMN completion_sha256 TEXT;
            UPDATE main.auth_recovery_mirror SET phase='COMPLETE',completion_sha256=$completion
            WHERE singleton=1 AND schema_version=2 AND phase='HELD' AND invalidation_complete=1;
            """, ("$completion", completion));
        if (command.ExecuteNonQuery() != 1)
            throw new InvalidOperationException("Exact completed recovery mirror could not be committed.");
        VerifyReleasedRecoveryMirror(db, tx, policy, binding, completion);
    }

    internal static void VerifyReleasedRecoveryMirror(SqliteConnection db, SqliteTransaction? tx,
        ProjectAuthApplicationPolicy policy, IsolatedRecoveryBinding binding, string completion)
    {
        // Auth schema and application binding must remain exact even after
        // fresh sign-in creates new (non-restored) sessions and invitations.
        RequireExistingLocalSchema(db, tx, binding.Destination.StoreId, true, binding.Destination.IdentitySha256);
        RequireApplicationPolicyMarker(db, tx, policy);
        RequireHeldRecoveryMirror(db, tx, binding, 1, "COMPLETE");
        using (var shape = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema
            WHERE tbl_name='auth_recovery_mirror' COLLATE NOCASE;
            """))
            if (shape.ExecuteScalar() is not 1L)
                throw new InvalidOperationException("Recovered mirror has unexpected schema objects.");
        using (var shape = Sql(db, tx, """
            SELECT COUNT(*) FROM pragma_table_list
            WHERE schema='main' AND name='auth_recovery_mirror' AND type='table' AND ncol=11;
            """))
            if (shape.ExecuteScalar() is not 1L)
                throw new InvalidOperationException("Recovered mirror is not the expected physical table.");
        using var command = Sql(db, tx, "SELECT completion_sha256 FROM main.auth_recovery_mirror;");
        if (command.ExecuteScalar() is not string actual || actual != completion ||
            IsolatedRecoverySchemaSha256(db, tx) != binding.SchemaSha256)
            throw new InvalidOperationException("Recovered mirror differs from exact external completion.");
    }

    private SqliteConnection OpenCheckedDatabase(bool optOutOnly = false)
    {
        var db = OpenDatabase();
        try
        {
            RequireApplicationPolicy(db, null, optOutOnly);
            return db;
        }
        catch
        {
            db.Dispose();
            throw;
        }
    }

    // The passkey partials use this opt-out-only path.
    private SqliteConnection Open() => OpenCheckedDatabase(optOutOnly: true);

    private static SqliteCommand Sql(SqliteConnection db, SqliteTransaction? tx, string sql,
        params (string, object?)[] bindings)
    {
        var cmd = db.CreateCommand();
        cmd.CommandText = sql;
        cmd.Transaction = tx;
        foreach (var (name, value) in bindings)
            cmd.Parameters.AddWithValue(name, value ?? DBNull.Value);
        return cmd;
    }
    private static string Id() => Guid.NewGuid().ToString("N");
    private static string Utc(DateTimeOffset now) => now.UtcDateTime.ToString("O", CultureInfo.InvariantCulture);
    private static DateTimeOffset ReadUtc(string value) =>
        DateTimeOffset.Parse(value, CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind);
    private static string NormalizeEmail(string email)
    {
        if (email is null) throw new ArgumentException("Email is required.");
        var normalized = email.Trim();
        if (!Email.IsMatch(normalized) || normalized.Length > 254)
            throw new ArgumentException("Valid verified email is required.");
        return normalized.ToUpperInvariant();
    }
    private static bool ValidIdentity(VerifiedGoogleIdentity principal) =>
        principal is not null &&
        principal.Issuer == GoogleIssuer &&
        !string.IsNullOrWhiteSpace(principal.Subject) &&
        principal.Subject.Length <= 512 &&
        principal.EmailVerified &&
        Email.IsMatch(principal.Email ?? "");

    private static string Hash(string token) =>
        Convert.ToHexString(SHA256.HashData(Encoding.ASCII.GetBytes(token)));
    private static string NewToken() => Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant();

    /// <summary>
    /// Read-only application liveness probe for a *currently running* Project.
    /// A missing/corrupt/stale identity database is unhealthy; a health result
    /// does not prove recovered sessions, DataProtection continuity, external
    /// Google/Resend access, backup freshness, or normal traffic acceptance.
    /// Unlike Initialize(), this must NEVER create the missing SQLite file.
    /// </summary>
    public bool IsReadableAndCurrent()
    {
        // A direct stale instance is not a health/readiness escape hatch.
        // Probe enrollment again, even if constructed before operator HOLD.
        try { RefuseWhileHeld(); }
        catch (Exception error) when (error is InvalidOperationException or IOException or UnauthorizedAccessException
            or SqliteException) { return false; }
        try
        {
            var options = new SqliteConnectionStringBuilder(_connString)
            {
                Mode = SqliteOpenMode.ReadOnly,
                Pooling = false
            };
            if (_localStoreId is not null)
                RequireLocalPath(_databasePath, mustExist: true);
            using var db = new SqliteConnection(options.ToString());
            db.Open();
            RefuseRecoveryMirror(db, null);
            RequireExistingLocalSchema(db);
            using var schema = db.CreateCommand();
            schema.CommandText = "PRAGMA user_version;";
            if (Convert.ToInt32(schema.ExecuteScalar(), CultureInfo.InvariantCulture) != 1)
                return false;
            schema.CommandText = """
                SELECT COUNT(*) FROM sqlite_master
                WHERE type = 'table' AND name IN ('accounts', 'sessions');
                """;
            return Convert.ToInt32(schema.ExecuteScalar(), CultureInfo.InvariantCulture) == 2;
        }
        catch (Exception error) when (error is SqliteException or InvalidOperationException or IOException or UnauthorizedAccessException)
        {
            // Only a coarse status may reach the caller. Never reveal a
            // physical DB path or SQLite diagnostic over HTTP.
            return false;
        }
    }

    public void Initialize()
    {
        if (_localStoreId is not null)
            throw new InvalidOperationException("Local existing-store mode forbids implicit initialization.");
        InitializeCore(null);
    }

    private void InitializeCore(string? freshLocalStoreId, bool protectedSetup = false,
        string? remoteScopeSha256 = null)
    {
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx, optOutOnly: true);
        using var cmd = Sql(db, tx, "PRAGMA user_version;");
        var version = Convert.ToInt32(cmd.ExecuteScalar(), CultureInfo.InvariantCulture);
        if (version > 1) throw new InvalidOperationException("Application auth store schema is newer than this Kit.");
        if (version == 1)
        {
            if (freshLocalStoreId is not null)
                throw new InvalidOperationException("Fresh local initialization found an existing schema.");
            return;
        }
        if (freshLocalStoreId is not null && version != 0)
            throw new InvalidOperationException("Fresh local initialization requires an empty schema.");
        using var schema = Sql(db, tx, AuthV1Schema);
        schema.ExecuteNonQuery();
        if (freshLocalStoreId is not null)
        {
            var markerValue = remoteScopeSha256 is not null
                ? ProtectedRemotePrefix + remoteScopeSha256 + ":" + freshLocalStoreId
                : protectedSetup ? ProtectedLocalPrefix + freshLocalStoreId : freshLocalStoreId;
            var idLength = markerValue.Length;
            using var marker = Sql(db, tx, $"""
                CREATE TABLE pf_local_store_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    store_id TEXT NOT NULL CHECK(length(store_id)={idLength})
                );
                INSERT INTO pf_local_store_identity(singleton,store_id) VALUES(1,$id);
                """, ("$id", markerValue));
            marker.ExecuteNonQuery();
        }
        tx.Commit();
    }

    private const string AuthV1Schema = """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY NOT NULL,
                email TEXT NOT NULL,
                normalized_email TEXT NOT NULL UNIQUE,
                email_verified INTEGER NOT NULL CHECK (email_verified IN (0,1)),
                is_admin INTEGER NOT NULL CHECK (is_admin IN (0,1)),
                disabled INTEGER NOT NULL CHECK (disabled IN (0,1)) DEFAULT 0,
                created_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS external_identities (
                account_id TEXT NOT NULL REFERENCES accounts(id),
                issuer TEXT NOT NULL,
                subject TEXT NOT NULL,
                PRIMARY KEY (issuer,subject),
                UNIQUE (account_id,issuer,subject)
            );
            CREATE TABLE IF NOT EXISTS invitations (
                id TEXT PRIMARY KEY NOT NULL,
                recipient_email TEXT NOT NULL,
                recipient_normalized TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_utc TEXT NOT NULL,
                consumed_utc TEXT,
                created_by TEXT NOT NULL REFERENCES accounts(id),
                created_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_invites_created_by ON invitations(created_by,created_utc);
            CREATE INDEX IF NOT EXISTS ix_invites_recipient ON invitations(recipient_normalized,created_utc);
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY NOT NULL,
                account_id TEXT NOT NULL REFERENCES accounts(id),
                created_utc TEXT NOT NULL,
                expires_utc TEXT NOT NULL,
                revoked_utc TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_sessions_account ON sessions(account_id);
            PRAGMA user_version=1;
            """;

    /// <summary>
    /// First administrator is provisioned only through trusted local host
    /// configuration, with a preapproved immutable Google subject.
    /// Email remains unverified until actual Google OIDC assertion.
    /// </summary>
    internal bool HasAnyAccounts()
    {
        using var db = OpenDatabase(readOnly: true);
        using var cmd = Sql(db, null, "SELECT COUNT(*) FROM accounts");
        return Convert.ToInt32(cmd.ExecuteScalar(), CultureInfo.InvariantCulture) != 0;
    }

    public string BootstrapAdministrator(
        string issuer, string subject, string email, DateTimeOffset now)
    {
        if (issuer != GoogleIssuer || string.IsNullOrWhiteSpace(subject) ||
            subject.Length > 512)
            throw new ArgumentException("Preapproved exact Google issuer and subject required.");
        var normalized = NormalizeEmail(email);
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx, optOutOnly: true);
        using (var count = Sql(db, tx, "SELECT COUNT(*) FROM accounts"))
        {
            if (Convert.ToInt32(count.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new InvalidOperationException("First administrator is already provisioned.");
        }
        var id = Id();
        using (var cmd = Sql(db, tx, """
            INSERT INTO accounts (id,email,normalized_email,email_verified,is_admin,disabled,created_utc)
            VALUES ($id,$email,$norm,0,1,0,$time)
            """, ("$id", id), ("$email", email.Trim()), ("$norm", normalized),
            ("$time", Utc(now))))
            cmd.ExecuteNonQuery();
        using (var link = Sql(db, tx, """
            INSERT INTO external_identities (account_id,issuer,subject)
            VALUES ($id,$issuer,$subject)
            """, ("$id", id), ("$issuer", issuer), ("$subject", subject)))
            link.ExecuteNonQuery();
        tx.Commit();
        return id;
    }

    private static ProjectAccount ReadAccount(SqliteDataReader r) =>
        new(r.GetString(0), r.GetString(1), r.GetString(2),
            r.GetInt32(3) != 0, r.GetInt32(4) != 0,
            r.GetInt32(5) != 0, 0);

    private static ProjectAccount? AccountById(
        SqliteConnection db, SqliteTransaction? tx, string id)
    {
        using var cmd = Sql(db, tx, """
            SELECT id,email,normalized_email,email_verified,is_admin,disabled
            FROM accounts WHERE id=$id
            """, ("$id", id));
        using var reader = cmd.ExecuteReader();
        return reader.Read() ? ReadAccount(reader) : null;
    }

    public ProjectAccount? FindGoogleAccount(VerifiedGoogleIdentity principal)
    {
        if (!ValidIdentity(principal)) return null;
        using var db = OpenCheckedDatabase();
        using var cmd = Sql(db, null, """
            SELECT a.id,a.email,a.normalized_email,a.email_verified,a.is_admin,a.disabled
            FROM accounts a JOIN external_identities i ON i.account_id=a.id
            WHERE i.issuer=$iss AND i.subject=$sub
            """, ("$iss", principal.Issuer), ("$sub", principal.Subject));
        using var r = cmd.ExecuteReader();
        return r.Read() ? ReadAccount(r) : null;
    }

    private static ProjectAuthSession IssueWithin(
        SqliteConnection db, SqliteTransaction tx, string accountId, DateTimeOffset now)
    {
        var token = NewToken();
        var expiry = now.AddDays(7);
        using var cmd = Sql(db, tx, """
            INSERT INTO sessions(token_hash,account_id,created_utc,expires_utc)
            VALUES($t,$a,$c,$e)
            """, ("$t", Hash(token)), ("$a", accountId), ("$c", Utc(now)),
                ("$e", Utc(expiry)));
        cmd.ExecuteNonQuery();
        return new ProjectAuthSession(token, accountId, expiry);
    }

    public ProjectAuthResult SignIn(VerifiedGoogleIdentity principal, DateTimeOffset now)
    {
        if (!ValidIdentity(principal))
            return new(false, "google-identity-not-verified", null, null);
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx);
        string? accountId;
        using (var find = Sql(db, tx, """
            SELECT account_id FROM external_identities
            WHERE issuer=$iss AND subject=$sub
            """, ("$iss", principal.Issuer), ("$sub", principal.Subject)))
            accountId = find.ExecuteScalar() as string;
        if (accountId is null)
            return new(false, "account-not-approved", null, null);
        var account = AccountById(db, tx, accountId);
        if (account is null || account.Disabled)
            return new(false, "account-not-approved", null, null);
        // The bound issuer+subject is identity authority, not the current
        // email claim. A changed email never auto-links to another account.
        if (!account.EmailVerified)
        {
            using var promote = Sql(db, tx,
                "UPDATE accounts SET email_verified=1 WHERE id=$id",
                ("$id", accountId));
            promote.ExecuteNonQuery();
            account = account with { EmailVerified = true };
        }
        var session = IssueWithin(db, tx, accountId, now);
        tx.Commit();
        return new(true, "approved-google-account", session, account);
    }

    public ProjectInvitation CreateInvitation(string actorId, string email, DateTimeOffset now) =>
        CreateInvitationCore(actorId, email, now, sessionBound: false);

    /// <summary>Create and record an enrolled invitation using a current Project session.</summary>
    public ProjectInvitation CreateInvitationForSession(string sessionToken, string email, DateTimeOffset now) =>
        CreateInvitationCore(sessionToken, email, now, sessionBound: true);

    private ProjectInvitation CreateInvitationCore(string actorOrSession, string email,
        DateTimeOffset now, bool sessionBound)
    {
        var normalized = NormalizeEmail(email);
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx, optOutOnly: !sessionBound);
        if (sessionBound != HasApplicationPolicy)
            throw new ProjectAuthPolicyEnrollmentException();
        var actor = sessionBound
            ? SessionAccount(db, tx, actorOrSession, now)
            : AccountById(db, tx, actorOrSession);
        if (actor is not { Disabled: false } ||
            (sessionBound ? !actor.EmailVerified : !actor.IsAdministrator))
            throw new UnauthorizedAccessException("Invitation creation is not authorized.");
        var actorId = actor.Id;
        // Keep actor and recipient quotas under the same write lock as insertion.
        using (var adminCount = Sql(db, tx, """
            SELECT COUNT(*) FROM invitations
            WHERE created_by=$admin AND created_utc>$since
            """, ("$admin", actorId), ("$since", Utc(now.AddHours(-1)))))
        {
            if (Convert.ToInt32(adminCount.ExecuteScalar(), CultureInfo.InvariantCulture) >= 5)
                throw new ProjectInvitationQuotaException("Invitation rate limit reached.");
        }
        using (var recipientCount = Sql(db, tx, """
            SELECT COUNT(*) FROM invitations
            WHERE recipient_normalized=$recipient AND created_utc>$since
            """, ("$recipient", normalized), ("$since", Utc(now.AddDays(-1)))))
        {
            if (Convert.ToInt32(recipientCount.ExecuteScalar(), CultureInfo.InvariantCulture) >= 3)
                throw new ProjectInvitationQuotaException("Recipient invitation rate limit reached.");
        }
        var token = NewToken();
        var expiry = now.AddHours(48);
        var inviteId = Id();
        using var cmd = Sql(db, tx, """
            INSERT INTO invitations(id,recipient_email,recipient_normalized,
                                    token_hash,expires_utc,created_by,created_utc)
            VALUES($id,$email,$norm,$hash,$expires,$actor,$created)
            """, ("$id", inviteId), ("$email", email.Trim()), ("$norm", normalized),
                ("$hash", Hash(token)), ("$expires", Utc(expiry)),
                ("$actor", actorId), ("$created", Utc(now)));
        cmd.ExecuteNonQuery();
        if (_applicationPolicy is { } policy &&
            !policy.Create(new(inviteId, actor, email.Trim(), expiry), db, tx))
            throw new UnauthorizedAccessException("Invitation creation is not authorized.");
        tx.Commit();
        return new ProjectInvitation(token, expiry) { Id = inviteId };
    }

    /// <summary>
    /// Invalidate an unused invitation by opaque ID using an active Project
    /// session and the enrolled policy (otherwise a Project administrator).
    /// consumed_utc is a terminal unavailable marker
    /// (redemption OR invalidation), not proof of successful membership.
    /// Keep the row for existing quotas; this does not revoke admitted users.
    /// </summary>
    public bool RevokeInvitation(string administratorSession, string invitationId, DateTimeOffset now)
    {
        if (administratorSession is null || !TokenPattern.IsMatch(administratorSession) ||
            !Guid.TryParseExact(invitationId, "N", out var id) ||
            !string.Equals(id.ToString("N"), invitationId, StringComparison.Ordinal))
            return false;
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx);
        var actor = SessionAccount(db, tx, administratorSession, now);
        if (actor is not { EmailVerified: true } || (!HasApplicationPolicy && !actor.IsAdministrator))
            return false;
        using var revoke = Sql(db, tx, """
            UPDATE invitations SET consumed_utc=$now
            WHERE id=$id AND consumed_utc IS NULL AND expires_utc>$now
            """, ("$id", invitationId), ("$now", Utc(now)));
        if (revoke.ExecuteNonQuery() != 1) return false;
        if (_applicationPolicy is { } policy && !policy.Revoke(invitationId, actor, db, tx))
            return false;
        tx.Commit();
        return true;
    }

    public ProjectAuthResult RedeemInvitation(
        VerifiedGoogleIdentity principal, string token, DateTimeOffset now) =>
        RedeemInvitationCore(principal, token, now, null);

    public ProjectAuthResult RedeemInvitation(
        VerifiedGoogleIdentity principal, string token, DateTimeOffset now,
        ProjectInvitationParticipant participant)
    {
        // Explicit opt-in never falls back to the legacy admission path.
        if (participant is null)
            return new(false, "invitation-unavailable", null, null);
        try { return RedeemInvitationCore(principal, token, now, participant); }
        catch (Exception ex) when (ex is SqliteException or InvalidOperationException
            or IOException or UnauthorizedAccessException or ArgumentException)
        {
            // Includes open/admission, transaction and commit failure.
            // Never retry an uncertain commit or disclose DB diagnostics.
            return new(false, "invitation-unavailable", null, null);
        }
    }

    private ProjectAuthResult RedeemInvitationCore(
        VerifiedGoogleIdentity principal, string token, DateTimeOffset now,
        ProjectInvitationParticipant? participant)
    {
        if (!ValidIdentity(principal) || token is null || !TokenPattern.IsMatch(token))
            return new(false, "invitation-unavailable", null, null);
        var normalized = NormalizeEmail(principal.Email);
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        try { RequireApplicationPolicy(db, tx); }
        catch (ProjectAuthPolicyEnrollmentException)
        {
            return new(false, "invitation-unavailable", null, null);
        }
        if (_applicationPolicy is { } policy && !Equals(policy.Redeem, participant))
            return new(false, "invitation-unavailable", null, null);
        string inviteId, recipient, expiry, inviter;
        using (var cmd = Sql(db, tx, """
            SELECT id,recipient_normalized,expires_utc,created_by
            FROM invitations WHERE token_hash=$hash AND consumed_utc IS NULL
            """, ("$hash", Hash(token))))
        using (var r = cmd.ExecuteReader())
        {
            if (!r.Read()) return new(false, "invitation-unavailable", null, null);
            inviteId = r.GetString(0);
            recipient = r.GetString(1);
            expiry = r.GetString(2);
            inviter = r.GetString(3);
        }
        if (recipient != normalized || now >= ReadUtc(expiry))
            return new(false, "invitation-unavailable", null, null);
        try
        {
            string? accountId = null;
            if (participant is not null)
            {
                using var linked = Sql(db, tx, """
                    SELECT account_id FROM external_identities
                    WHERE issuer=$iss AND subject=$sub
                    """, ("$iss", principal.Issuer), ("$sub", principal.Subject));
                accountId = linked.ExecuteScalar() as string;
            }
            var created = accountId is null;
            if (accountId is null)
            {
                accountId = Id();
                using (var cmd = Sql(db, tx, """
                    INSERT INTO accounts (id,email,normalized_email,email_verified,is_admin,disabled,created_utc)
                    VALUES($id,$email,$norm,1,0,0,$created)
                    """, ("$id", accountId), ("$email", principal.Email.Trim()),
                        ("$norm", normalized), ("$created", Utc(now))))
                    cmd.ExecuteNonQuery();
                using var identity = Sql(db, tx, """
                    INSERT INTO external_identities(account_id,issuer,subject)
                    VALUES($id,$iss,$sub)
                    """, ("$id", accountId), ("$iss", principal.Issuer),
                        ("$sub", principal.Subject));
                identity.ExecuteNonQuery();
            }
            var account = AccountById(db, tx, accountId);
            // Existing account reuse is only by the exact bound provider key,
            // never by email, and cannot promote or change its stored identity.
            if (account is not { Disabled: false, EmailVerified: true } ||
                account.NormalizedEmail != normalized)
                return new(false, "invitation-unavailable", null, null);
            if (participant is not null)
            {
                try
                {
                    if (!participant(new(inviteId, inviter, principal, account), db, tx))
                        return new(false, "invitation-unavailable", null, null);
                }
                catch (Exception)
                {
                    // Trusted application failure: dispose the uncommitted
                    // transaction and return only a generic admission denial.
                    return new(false, "invitation-unavailable", null, null);
                }
            }
            using (var consume = Sql(db, tx, """
                UPDATE invitations SET consumed_utc=$time
                WHERE id=$id AND consumed_utc IS NULL
                """, ("$time", Utc(now)), ("$id", inviteId)))
            {
                if (consume.ExecuteNonQuery() != 1)
                    return new(false, "invitation-unavailable", null, null);
            }
            var session = IssueWithin(db, tx, accountId, now);
            tx.Commit();
            return new(true, created ? "invited-account-created" : "invited-account-reused", session, account);
        }
        catch (SqliteException ex) when (ex.SqliteErrorCode == 19)
        {
            return new(false, "invitation-unavailable", null, null);
        }
    }

    public ProjectAccount? GetSession(string token, DateTimeOffset now)
    {
        if (token is null || !TokenPattern.IsMatch(token)) return null;
        using var db = OpenCheckedDatabase();
        return SessionAccount(db, null, token, now);
    }

    private static ProjectAccount? SessionAccount(
        SqliteConnection db, SqliteTransaction? tx, string token, DateTimeOffset now)
    {
        if (token is null || !TokenPattern.IsMatch(token)) return null;
        using var cmd = Sql(db, tx, """
            SELECT a.id,a.email,a.normalized_email,a.email_verified,a.is_admin,a.disabled,
                   s.expires_utc,s.revoked_utc
            FROM sessions s JOIN accounts a ON a.id=s.account_id
            WHERE s.token_hash=$token
            """, ("$token", Hash(token)));
        using var reader = cmd.ExecuteReader();
        if (!reader.Read() || reader.GetInt32(5) != 0 ||
            !reader.IsDBNull(7) || now >= ReadUtc(reader.GetString(6)))
            return null;
        return ReadAccount(reader);
    }

    public bool RevokeSession(string token, DateTimeOffset now)
    {
        if (token is null || !TokenPattern.IsMatch(token)) return false;
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx);
        using var cmd = Sql(db, tx, """
            UPDATE sessions SET revoked_utc=$time
            WHERE token_hash=$token AND revoked_utc IS NULL
            """, ("$time", Utc(now)), ("$token", Hash(token)));
        var changed = cmd.ExecuteNonQuery() == 1;
        tx.Commit();
        return changed;
    }

    public bool DisableAccount(string adminSession, string accountId, DateTimeOffset now)
    {
        using var db = OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx);
        var admin = SessionAccount(db, tx, adminSession, now);
        if (admin is not { IsAdministrator: true, Disabled: false })
            throw new UnauthorizedAccessException("Administrator required.");
        if (admin.Id == accountId) return false;
        if (_applicationPolicy is { } policy)
        {
            if (admin is not { EmailVerified: true })
                throw new UnauthorizedAccessException("Administrator required.");
            var target = AccountById(db, tx, accountId);
            if (target is not { IsAdministrator: false, Disabled: false }) return false;
            if (!policy.Disable(admin, target, db, tx))
                throw new UnauthorizedAccessException("Account disablement is not authorized.");
        }
        using var cmd = Sql(db, tx,
            "UPDATE accounts SET disabled=1 WHERE id=$id AND disabled=0 AND is_admin=0",
            ("$id", accountId));
        var changed = cmd.ExecuteNonQuery() == 1;
        if (!changed && HasApplicationPolicy) return false;
        tx.Commit();
        return changed;
    }

    public void Backup(string destination)
    {
        // Backup reserves the destination path before Open(), so refuse
        // protected recovery before even creating a candidate file.
        RefuseWhileHeld();
        if (string.IsNullOrWhiteSpace(destination) ||
            !Directory.Exists(Path.GetDirectoryName(Path.GetFullPath(destination))))
            throw new ArgumentException("A new protected backup destination is required.");

        // CreateNew is atomic: it refuses existing paths, including dangling
        // symlinks. A separate File.Exists + File.Create pair has a race that
        // could overwrite another backup between the existence check and open.
        try
        {
            using var reserved = new FileStream(
                destination, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        }
        catch (IOException error)
        {
            throw new ArgumentException(
                "A new protected backup destination is required.", nameof(destination), error);
        }
        try
        {
            if (!OperatingSystem.IsWindows())
                File.SetUnixFileMode(destination, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            using var origin = OpenDatabase();
            using var target = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = destination, Mode = SqliteOpenMode.ReadWrite, Pooling = false
            }.ToString());
            target.Open();
            origin.BackupDatabase(target);
            using var check = Sql(target, null, "PRAGMA integrity_check;");
            if (check.ExecuteScalar() is not string status || status != "ok")
                throw new InvalidOperationException("SQLite backup integrity failed.");
        }
        catch
        {
            try { File.Delete(destination); } catch (IOException) { }
            throw;
        }
    }
}
