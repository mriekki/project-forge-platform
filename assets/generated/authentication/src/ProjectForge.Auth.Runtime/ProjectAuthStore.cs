// High-coupling Auth store: persistence and sessions.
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
    ProjectAccountDisableParticipant Disable);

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
    private readonly string? _localStoreId;
    private readonly bool _allowEphemeralDevLoopback;
    private bool _initializing;
    private readonly ProjectAuthApplicationPolicy? _applicationPolicy;
    private int _enrollmentBlocked;
    private const string GoogleIssuer = "https://accounts.google.com";
    private static readonly Regex Email = new(
        @"^[^@\s]{1,100}@[^@\s]{1,180}$", RegexOptions.CultureInvariant);
    private static readonly Regex TokenPattern = new(
        @"^[0-9a-f]{64}$", RegexOptions.CultureInvariant);

    public ProjectAuthStore(string databasePath)
        : this(RequireNonEphemeralDirectStore(databasePath), null) { }

    private ProjectAuthStore(string databasePath, ProjectAuthApplicationPolicy? applicationPolicy,
        string? ephemeralStoreId = null, bool initializing = false,
        bool allowEphemeralDevLoopback = false)
    {
        if (string.IsNullOrWhiteSpace(databasePath))
            throw new ArgumentException("App-owned SQLite database path is required.");
        _databasePath = Path.GetFullPath(databasePath);
        _localStoreId = ephemeralStoreId;
        _allowEphemeralDevLoopback = allowEphemeralDevLoopback;
        _initializing = initializing;
        _applicationPolicy = applicationPolicy;
        _connString = new SqliteConnectionStringBuilder
        {
            DataSource = _databasePath,
            Mode = ephemeralStoreId is null && !initializing && applicationPolicy is null
                ? SqliteOpenMode.ReadWriteCreate : SqliteOpenMode.ReadWrite,
            Pooling = false
        }.ToString();
        if (ObserveRetiredStoreState(allowMissingEphemeralIdentity: initializing))
            throw new InvalidOperationException(
                "Protected, legacy, foreign, or unreadable Auth store state is not supported.");
    }

    /// <summary>Open an explicitly enrolled regular store without creating or migrating it.</summary>
    public static ProjectAuthStore OpenExistingApplicationPolicy(
        string databasePath, ProjectAuthApplicationPolicy policy)
    {
        RequireLocalPath(databasePath, mustExist: true);
        ValidateApplicationPolicy(policy);
        var store = new ProjectAuthStore(databasePath, policy);
        store.ValidateServingPolicy();
        return store;
    }

    /// <summary>Compatibility entrypoint for opening an enrolled regular store.</summary>
    public static ProjectAuthStore OpenWithApplicationPolicy(string databasePath,
        ProjectAuthApplicationPolicy policy, string? localStoreId = null)
    {
        if (localStoreId is not null)
            throw new InvalidOperationException("Local Auth identities are retired; open the regular enrolled store.");
        return OpenExistingApplicationPolicy(databasePath, policy);
    }

    private static string RequireNonEphemeralDirectStore(string databasePath) => databasePath;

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
            store = new ProjectAuthStore(databasePath, policy, storeId,
                allowEphemeralDevLoopback: true);
        }
        else
        {
            using (new FileStream(databasePath, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                if (!OperatingSystem.IsWindows())
                    File.SetUnixFileMode(databasePath, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            }
            var initializer = new ProjectAuthStore(databasePath, null, storeId,
                initializing: true, allowEphemeralDevLoopback: true);
            initializer.InitializeCore(storeId);

            var bootstrap = new ProjectAuthStore(databasePath, policy, storeId,
                allowEphemeralDevLoopback: true);
            if (policy is null)
            {
                SeedEphemeralDevLoopbackAccounts(bootstrap, includeBootstrapOnly: false);
                store = bootstrap;
            }
            else
            {
                SeedEphemeralDevLoopbackAccounts(bootstrap, includeBootstrapOnly: true);
                store = EnrollApplicationPolicyCore(
                    databasePath, policy,
                    GoogleIssuer, "dev-loopback-admin", provisionApplicationSchema!,
                    ephemeralStoreId: storeId,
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

    /// <summary>
    /// Enrolls an existing regular Auth store after its trusted first
    /// administrator has been bootstrapped. Application schema and enrollment
    /// commit together; the caller owns the offline boundary.
    /// </summary>
    public static ProjectAuthStore EnrollApplicationPolicy(
        string databasePath, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema)
    {
        if (string.IsNullOrWhiteSpace(databasePath) ||
            !Path.IsPathFullyQualified(databasePath) || !File.Exists(databasePath))
            throw new InvalidOperationException("An existing Project-owned Auth database is required for enrollment.");
        return EnrollApplicationPolicyCore(databasePath, policy,
            administratorIssuer, administratorSubject, provisionApplicationSchema);
    }

    private static ProjectAuthStore EnrollApplicationPolicyCore(
        string databasePath, ProjectAuthApplicationPolicy policy,
        string administratorIssuer, string administratorSubject,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema,
        string? ephemeralStoreId = null, bool allowEphemeralDevLoopback = false,
        Action<SqliteConnection, SqliteTransaction>? afterPolicyEnrollment = null)
    {
        ValidateApplicationPolicy(policy);
        ArgumentNullException.ThrowIfNull(provisionApplicationSchema);
        if (administratorIssuer != GoogleIssuer ||
            string.IsNullOrWhiteSpace(administratorSubject) || administratorSubject.Length > 512)
            throw new ArgumentException("The exact bootstrapped Google administrator identity is required.");

        var store = new ProjectAuthStore(databasePath, policy, ephemeralStoreId,
            allowEphemeralDevLoopback: allowEphemeralDevLoopback);
        using var db = store.OpenDatabase();
        using var tx = db.BeginTransaction(deferred: false);
        store.RefuseRetiredMarkers(db, tx);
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
                authSchema.Count(entry => entry.Type == "table") != (ephemeralStoreId is null ? 4 : 5))
                throw new InvalidOperationException("Application policy enrollment requires a fresh Auth schema.");
        var bootstrap = ReadFreshEnrollmentAdministrator(db, tx, administratorIssuer, administratorSubject);

        provisionApplicationSchema(db, tx);
        store.RefuseRetiredMarkers(db, tx);
        if (!authSchema.SequenceEqual(ReadEnrollmentAuthSchema(db, tx)) ||
            bootstrap != ReadFreshEnrollmentAdministrator(db, tx, administratorIssuer, administratorSubject))
            throw new InvalidOperationException("Application schema provisioning changed Auth schema or state.");
        store.RequireExistingStoreIdentity(db, tx);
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
            store.RequireExistingStoreIdentity(db, tx);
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

    private static string EphemeralIdentitySchema(int storeIdLength) => $"""
        CREATE TABLE pf_local_store_identity (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            store_id TEXT NOT NULL CHECK(length(store_id)={storeIdLength})
        );
        """;

    private static List<(string Type, string Name, string? Definition)> ReadEnrollmentAuthSchema(
        SqliteConnection db, SqliteTransaction? tx, bool includePolicy = false)
    {
        using var cmd = Sql(db, tx, """
            SELECT type, name, sql FROM main.sqlite_schema
            WHERE lower(tbl_name) IN ('accounts','external_identities','invitations','sessions','pf_local_store_identity')
               OR lower(name) IN ('passkey_schema','passkey_users','passkey_credentials',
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

    internal static void ValidateApplicationPolicy(ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        if (policy.BindingId == Guid.Empty || policy.Version < 1 ||
            policy.Create is null || policy.Redeem is null || policy.Revoke is null || policy.Disable is null)
            throw new ArgumentException("A complete and explicitly bound Auth application policy is required.",
                nameof(policy));
    }

    internal bool HasApplicationPolicy => _applicationPolicy is not null;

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

    private void RequireExistingStoreIdentity(SqliteConnection db, SqliteTransaction? tx = null,
        bool allowMissingEphemeralIdentity = false)
    {
        using var marker = Sql(db, tx,
            "SELECT type FROM main.sqlite_schema WHERE lower(name)='pf_local_store_identity';");
        var identityType = marker.ExecuteScalar() as string;
        if (!_allowEphemeralDevLoopback)
        {
            if (identityType is not null)
                throw new InvalidOperationException("Protected, legacy, or foreign Auth store identity is unsupported.");
            return;
        }
        if (identityType is null && allowMissingEphemeralIdentity)
            return;
        if (identityType != "table" || !ProjectAuthLocalDevLoopback.IsEphemeralStoreId(_localStoreId))
            throw new InvalidOperationException("Exact disposable dev-loopback store identity is required.");
        using var identity = Sql(db, tx,
            "SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;");
        if (identity.ExecuteScalar() as string != _localStoreId)
            throw new InvalidOperationException("Disposable dev-loopback store identity does not match.");
    }

    private bool ObserveRetiredStoreState(bool allowMissingEphemeralIdentity = false)
    {
        if (Volatile.Read(ref _enrollmentBlocked) != 0)
            return true;
        if (!File.Exists(_databasePath))
            return false;
        try
        {
            using var db = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = _databasePath,
                Mode = SqliteOpenMode.ReadOnly,
                Pooling = false
            }.ToString());
            db.Open();
            using var marker = Sql(db, null, """
                SELECT EXISTS(SELECT 1 FROM main.sqlite_schema WHERE
                    lower(name) GLOB 'auth_recovery_*' OR
                    (lower(name) GLOB 'pf_local_store_*' AND lower(name)!='pf_local_store_identity'));
                """);
            if (marker.ExecuteScalar() is not 0L)
            {
                Volatile.Write(ref _enrollmentBlocked, 1);
                return true;
            }
            if (!_allowEphemeralDevLoopback)
            {
                using var identity = Sql(db, null, """
                    SELECT EXISTS(SELECT 1 FROM main.sqlite_schema
                        WHERE type='table' AND lower(name)='pf_local_store_identity');
                    """);
                if (identity.ExecuteScalar() is not 0L)
                {
                    Volatile.Write(ref _enrollmentBlocked, 1);
                    return true;
                }
            }
            else
            {
                using var table = Sql(db, null, """
                    SELECT type FROM main.sqlite_schema WHERE lower(name)='pf_local_store_identity';
                    """);
                var identityType = table.ExecuteScalar() as string;
                if (identityType is null && allowMissingEphemeralIdentity)
                    return false;
                if (identityType != "table")
                {
                    Volatile.Write(ref _enrollmentBlocked, 1);
                    return true;
                }
                using var identity = Sql(db, null,
                    "SELECT store_id FROM main.pf_local_store_identity WHERE singleton=1;");
                if (identity.ExecuteScalar() as string != _localStoreId)
                {
                    Volatile.Write(ref _enrollmentBlocked, 1);
                    return true;
                }
            }
            return false;
        }
        catch (Exception error) when (error is SqliteException or IOException or UnauthorizedAccessException)
        {
            Volatile.Write(ref _enrollmentBlocked, 1);
            return true;
        }
    }

    private void RefuseWhileHeld(bool allowMissingEphemeralIdentity = false)
    {
        if (Volatile.Read(ref _enrollmentBlocked) != 0 ||
            ObserveRetiredStoreState(allowMissingEphemeralIdentity))
            throw new InvalidOperationException(
                "Protected, legacy, foreign, or unreadable Auth store state is unsupported.");
    }

    private SqliteConnection OpenDatabase(
        bool readOnly = false, bool allowMissingEphemeralIdentity = false,
        bool allowUninitializedSchema = false)
    {
        RefuseWhileHeld(allowMissingEphemeralIdentity);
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
            RefuseRetiredMarkers(db, null, allowMissingEphemeralIdentity);
            if (!allowUninitializedSchema && _applicationPolicy is null)
                RequirePlainAuthSchema(db, null,
                    _allowEphemeralDevLoopback ? _localStoreId : null,
                    allowApplicationSchema: true);
            return db;
        }
        catch
        {
            db.Dispose();
            throw;
        }
    }

    private void RefuseRetiredMarkers(SqliteConnection db, SqliteTransaction? tx,
        bool allowMissingEphemeralIdentity = false)
    {
        using var marker = Sql(db, tx, """
            SELECT EXISTS(SELECT 1 FROM main.sqlite_schema WHERE
                lower(name) GLOB 'auth_recovery_*' OR
                (lower(name) GLOB 'pf_local_store_*' AND lower(name)!='pf_local_store_identity'));
            """);
        if (marker.ExecuteScalar() is not 0L)
        {
            Volatile.Write(ref _enrollmentBlocked, 1);
            throw new InvalidOperationException("Protected or legacy recovery-marked Auth stores are unsupported.");
        }
        RequireExistingStoreIdentity(db, tx, allowMissingEphemeralIdentity);
    }

    internal void ValidateServingPolicy()
    {
        using var db = OpenDatabase(readOnly: true);
        using var tx = db.BeginTransaction(deferred: true);
        RequireApplicationPolicy(db, tx);
        var ephemeralStoreId = _allowEphemeralDevLoopback ? _localStoreId : null;
        if (_applicationPolicy is null)
        {
            RequirePlainAuthSchema(db, tx, ephemeralStoreId);
            return;
        }
        var hasPasskeys = ReadRegularPasskeySchema(db, tx).Count != 0;
        RequireRegularAuthSchema(db, tx, hasPasskeys, ephemeralStoreId);
    }

    private void RequireApplicationPolicy(SqliteConnection db, SqliteTransaction? tx,
        bool optOutOnly = false)
    {
        RefuseRetiredMarkers(db, tx, _initializing);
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
        _ = OpenExistingApplicationPolicy(databasePath, policy);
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
                    WHERE lower(name) GLOB 'auth_recovery_*' OR
                        lower(name) GLOB 'pf_local_store_*');
                """);
            using var version = Sql(db, tx, "PRAGMA main.user_version;");
            if (unsupported.ExecuteScalar() is not 0L || version.ExecuteScalar() is not 1L)
                throw new InvalidOperationException("Restore invalidation requires a regular Auth v1 store.");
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
        var passkeys = ReadRegularPasskeySchema(db, tx).Count != 0;
        RequireRegularAuthSchema(db, tx, passkeys);

        using var schemaVersion = Sql(db, tx, "PRAGMA main.schema_version;");
        var beforeVersion = schemaVersion.ExecuteScalar();
        var schema = ReadDatabaseSchemaSha256(db, tx);
        var invalidatedAt = Utc(now);
        var core = ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: true);
        var ids = InvalidateOutstandingCredentials(db, tx, invalidatedAt, core);
        if (passkeys)
        {
            using var clear = Sql(db, tx, """
                DELETE FROM main.passkey_recent_google;
                DELETE FROM main.passkey_ceremonies;
                DELETE FROM main.passkey_credentials;
                DELETE FROM main.passkey_users;
                """);
            clear.ExecuteNonQuery();
        }
        if (!participant(ids, db, tx))
            throw new InvalidOperationException("Application restore reconciliation refused.");

        if (ReadInvalidationInventory(db, tx, invalidatedAt, expectedTerminal: false) != core ||
            !Equals(beforeVersion, schemaVersion.ExecuteScalar()) ||
            ReadDatabaseSchemaSha256(db, tx) != schema)
            throw new InvalidOperationException("Restore reconciliation changed Auth records or database schema.");
        RequireRegularEnrollment();
        if (passkeys)
        {
            RequireRegularAuthSchema(db, tx, passkeys: true);
            using var remains = Sql(db, tx, """
                SELECT EXISTS(SELECT 1 FROM main.passkey_recent_google)
                    OR EXISTS(SELECT 1 FROM main.passkey_ceremonies)
                    OR EXISTS(SELECT 1 FROM main.passkey_credentials)
                    OR EXISTS(SELECT 1 FROM main.passkey_users);
                """);
            if (remains.ExecuteScalar() is not 0L)
                throw new InvalidOperationException("Restore reconciliation recreated invalidated passkey records.");
        }
        RequireIntegrity();
        tx.Commit();
    }

    private static string ReadDatabaseSchemaSha256(SqliteConnection db, SqliteTransaction? tx)
    {
        using var schema = Sql(db, tx, """
            SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name;
            """);
        using var rows = schema.ExecuteReader();
        var definitions = new List<string?[]>();
        while (rows.Read())
            definitions.Add([
                rows.GetString(0), rows.GetString(1), rows.GetString(2),
                rows.IsDBNull(3) ? null : rows.GetString(3)
            ]);
        return Convert.ToHexString(SHA256.HashData(
            System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(definitions))).ToLowerInvariant();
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
            throw new InvalidOperationException("Restore invalidation changed core Auth audit state.");
        return ids.AsReadOnly();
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
            RefuseRetiredMarkers(db, null);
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

    private void InitializeCore(string? freshEphemeralStoreId = null)
    {
        using var db = OpenDatabase(
            allowMissingEphemeralIdentity: _initializing, allowUninitializedSchema: true);
        using var tx = db.BeginTransaction(deferred: false);
        RequireApplicationPolicy(db, tx, optOutOnly: true);
        using var cmd = Sql(db, tx, "PRAGMA user_version;");
        var version = Convert.ToInt32(cmd.ExecuteScalar(), CultureInfo.InvariantCulture);
        if (version > 1) throw new InvalidOperationException("Application auth store schema is newer than this Kit.");
        if (version == 1)
        {
            if (freshEphemeralStoreId is not null)
                throw new InvalidOperationException("Fresh dev-loopback initialization found an existing schema.");
            RequirePlainAuthSchema(db, tx);
            return;
        }
        using (var objects = Sql(db, tx, """
            SELECT COUNT(*) FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*';
            """))
            if (Convert.ToInt32(objects.ExecuteScalar(), CultureInfo.InvariantCulture) != 0)
                throw new InvalidOperationException("Auth initialization refuses a non-empty or foreign schema.");
        if (freshEphemeralStoreId is not null &&
            (!_allowEphemeralDevLoopback || freshEphemeralStoreId != _localStoreId))
            throw new InvalidOperationException("Only explicit dev-loopback initialization may add an identity marker.");
        using var schema = Sql(db, tx, AuthV1Schema);
        schema.ExecuteNonQuery();
        if (freshEphemeralStoreId is not null)
        {
            using var marker = Sql(db, tx, $"""
                {EphemeralIdentitySchema(freshEphemeralStoreId.Length)}
                INSERT INTO pf_local_store_identity(singleton,store_id) VALUES(1,$id);
                """, ("$id", freshEphemeralStoreId));
            marker.ExecuteNonQuery();
        }
        tx.Commit();
        _initializing = false;
    }

    private static void RequirePlainAuthSchema(
        SqliteConnection db, SqliteTransaction? tx, string? ephemeralStoreId = null,
        bool allowApplicationSchema = false)
    {
        using var expected = new SqliteConnection("Data Source=:memory:;Pooling=False");
        expected.Open();
        using var reference = expected.BeginTransaction();
        using var create = Sql(expected, reference, AuthV1Schema);
        create.ExecuteNonQuery();
        if (ephemeralStoreId is not null)
        {
            using var markerSchema = Sql(expected, reference,
                EphemeralIdentitySchema(ephemeralStoreId.Length));
            markerSchema.ExecuteNonQuery();
        }
        using var version = Sql(db, tx, "PRAGMA main.user_version;");
        var foreignObjects = 0;
        if (!allowApplicationSchema)
        {
            using var foreign = Sql(db, tx, """
                SELECT COUNT(*) FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*'
                  AND name NOT IN ('accounts','external_identities','invitations','sessions',
                      'ix_invites_created_by','ix_invites_recipient','ix_sessions_account')
                  AND ($ephemeral=0 OR lower(name)!='pf_local_store_identity');
                """, ("$ephemeral", ephemeralStoreId is null ? 0 : 1));
            foreignObjects = Convert.ToInt32(foreign.ExecuteScalar(), CultureInfo.InvariantCulture);
        }
        if (version.ExecuteScalar() is not 1L ||
            foreignObjects != 0 ||
            !ReadEnrollmentAuthSchema(db, tx).SequenceEqual(ReadEnrollmentAuthSchema(expected, reference)))
            throw new InvalidOperationException("Existing Auth schema is not the supported regular schema.");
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
