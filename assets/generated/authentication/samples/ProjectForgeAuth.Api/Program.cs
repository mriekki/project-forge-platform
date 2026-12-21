using Microsoft.Data.Sqlite;
using ProjectForge.Auth.Runtime;

var localServe = args is ["local-serve"];
var localInit = args is ["local-init"];
var localBackup = args is ["local-backup"];
var localRotate = args is ["local-rotate"];
var localArm = args is ["local-admin-arm"];
var localConfirm = args is ["local-admin-confirm"];
var devLoopback = args is ["dev-loopback"];
var remoteCapture = args is ["remote-capture"];
var remoteRecoveredServe = args is ["remote-recovered-serve"];
var remoteServe = args is ["remote-serve"] || remoteRecoveredServe;
var remoteOperator = args is [string mode] && mode is
    "remote-init" or "remote-admin-arm" or "remote-evidence" or "remote-maintenance-evidence" or
    "remote-select" or "remote-enroll" or "remote-rotate" or "remote-backup" or
    "remote-recovery-source-review" or "remote-recovery-begin" or "remote-recovery-advance" or
    "remote-recovery-review-advance" or "remote-recovery-reconcile-advance" or
    "remote-recover-held" or "remote-recovery-inspect" or
    "remote-recovery-authorize-completion" or "remote-recovery-complete";
var builder = WebApplication.CreateBuilder(
    devLoopback || localServe || localInit || localBackup || localRotate || localArm || localConfirm ||
    remoteCapture || remoteServe || remoteOperator
        ? Array.Empty<string>() : args);
if (devLoopback)
{
    using var dev = ProjectAuthLocalDevLoopback.Activate(builder, explicitlyOptedIn: true);
    await using var devApp = builder.Build();
    dev.MapSyntheticAuth(devApp);
    await devApp.StartAsync();
    try
    {
        ProjectAuthLocalDevLoopback.VerifyLoopbackSockets(devApp);
        foreach (var address in devApp.Services
                     .GetRequiredService<Microsoft.AspNetCore.Hosting.Server.IServer>()
                     .Features.Get<Microsoft.AspNetCore.Hosting.Server.Features.IServerAddressesFeature>()!
                     .Addresses)
            Console.WriteLine("Disposable Auth dev-loopback listening at " + address);
        await devApp.WaitForShutdownAsync();
    }
    finally
    {
        await devApp.StopAsync();
    }
    return;
}
if (localArm || localConfirm)
{
    if (Console.IsInputRedirected || Console.IsOutputRedirected)
        throw new InvalidOperationException("Use the interactive local terminal for administrator authorization.");
    var admin = new ProjectAuthLocalAdministrator(builder.Configuration);
    if (localArm)
    {
        var publicOrigin = builder.Configuration["ProjectForge:Authentication:PublicOrigin"];
        if (!Uri.TryCreate(publicOrigin, UriKind.Absolute, out var origin))
            throw new InvalidOperationException("Configured Auth PublicOrigin is required for local administrator setup.");
        Console.WriteLine($"Open {origin.GetLeftPart(UriPartial.Authority)}/local-admin in the trusted local browser.");
        Console.WriteLine("One-time challenge (do not share): " + admin.Arm(DateTimeOffset.UtcNow));
    }
    else
    {
        var granted = admin.Confirm(identity =>
        {
            Console.WriteLine("Verified issuer: " + identity.Issuer);
            Console.WriteLine("Verified subject: " + identity.Subject);
            Console.WriteLine("Verified email: " + identity.Email);
            Console.Write("Type APPROVE to authorize this exact first administrator: ");
            return Console.ReadLine() == "APPROVE";
        }, () => DateTimeOffset.UtcNow);
        if (!granted) throw new InvalidOperationException("No current locally confirmed administrator authorization.");
        Console.WriteLine("First administrator authorized. Sign in normally with Google.");
    }
    return;
}
if (remoteOperator)
{
    // The reference has no application-owned schema or invitation/action
    // state. Its recovery verifier refuses extensions instead of silently
    // claiming that an arbitrary application's policy has been recovered.
    Action<SqliteConnection> inspectBackup = args[0] == "remote-rotate"
        ? static _ => { } : ReferenceRecoveryPolicy.InspectSource;
    if (!ProjectAuthRemoteLifecycle.RunOperatorCommand(args[0], builder.Configuration,
        CreateRemotePolicy(), static (_, _) => { }, inspectBackup, ReferenceRecoveryPolicy.InspectRecovered))
        throw new InvalidOperationException("Unsupported explicit remote Auth command.");
    return;
}
if (localInit)
{
    ProjectAuthLocalLifecycle.InitializeFresh(builder.Configuration);
    Console.WriteLine("Local Auth initialized explicitly.");
    return;
}
if (localBackup || localRotate)
{
    using var maintenance = ProjectAuthLocalLifecycle.AcquireExisting(builder.Configuration);
    maintenance.BackupAndOptionallyRotate(builder.Configuration, localRotate);
    Console.WriteLine("Local Auth backup verified; requested offline operation completed.");
    return;
}
// Keep the existing-only fence for the entire serving process. Never
// select local initialization or serving by environment-setting presence.
using var localLease = localServe ? ProjectAuthLocalLifecycle.AcquireExisting(builder.Configuration) : null;

// The first administrator must be configured explicitly using the Google
// issuer/subject recorded through trusted administration. Nothing automatically
// promotes the first visitor or a member of the shared Household Registry.
if (args is ["admin-init"])
{
    if (builder.Configuration["ProjectForge:Authentication:LocalStoreId"] is not null ||
        builder.Configuration["ProjectForge:Authentication:LocalKeyRingProof"] is not null ||
        builder.Configuration["ProjectForge:Authentication:LocalKeyRingProofFile"] is not null)
        throw new InvalidOperationException(
            "Local existing-store administrator onboarding requires the reviewed verified-identity operation.");
    var path = builder.Configuration["ProjectForge:Authentication:DbPath"]
        ?? throw new InvalidOperationException("App-owned authentication DB path required.");
    var subject = Environment.GetEnvironmentVariable("PF_INITIAL_APP_ADMIN_SUBJECT");
    var email = Environment.GetEnvironmentVariable("PF_INITIAL_APP_ADMIN_EMAIL");
    if (string.IsNullOrWhiteSpace(subject) || string.IsNullOrWhiteSpace(email))
        throw new InvalidOperationException("Preapproved administrator Google subject and email required.");
    var store = new ProjectAuthStore(path);
    store.Initialize();
    store.BootstrapAdministrator(
        "https://accounts.google.com", subject, email, DateTimeOffset.UtcNow);
    Console.WriteLine("Explicit per-Project administrator initialized; no public enrollment opened.");
    return;
}
if (args.Length != 0 && !localServe && !remoteCapture && !remoteServe)
    throw new ArgumentException("Unknown command; supported host actions: admin-init, local-init, local-serve, local-backup, local-rotate, local-admin-arm, local-admin-confirm, remote-init, remote-capture, remote-serve, remote-admin-arm, remote-evidence, remote-maintenance-evidence, remote-select, remote-enroll, remote-rotate, remote-backup, remote-recovery-source-review, remote-recovery-begin, remote-recovery-advance, remote-recovery-review-advance, remote-recovery-reconcile-advance, remote-recover-held, remote-recovery-inspect, remote-recovery-authorize-completion, remote-recovery-complete, remote-recovered-serve.");

if (!localServe && (
    builder.Configuration["ProjectForge:Authentication:LocalStoreId"] is not null ||
    builder.Configuration["ProjectForge:Authentication:LocalKeyRingProof"] is not null ||
    builder.Configuration["ProjectForge:Authentication:LocalKeyRingProofFile"] is not null))
    throw new InvalidOperationException("Use the explicit local-serve entrypoint for local persistence.");
var remotePolicy = remoteServe ? CreateRemotePolicy() : null;
using var remoteLease = remoteRecoveredServe
    ? ProjectAuthRemoteLifecycle.AcquireRecovered(builder.Configuration,
        remotePolicy ?? throw new InvalidOperationException("Recovered serving requires its application policy."))
    : remoteCapture || remoteServe ? ProjectAuthRemoteLifecycle.AcquireExisting(builder.Configuration) : null;
if (remoteCapture)
{
    builder.Services.AddProjectForgeRemoteAuthCapture(builder.Configuration,
        remoteLease ?? throw new InvalidOperationException("Remote capture requires protected lifecycle custody."));
}
else if (remoteServe)
{
    builder.Services.AddProjectForgeRemoteProjectAuthWithApplicationPolicy(builder.Configuration,
        remotePolicy ?? throw new InvalidOperationException("Remote serving requires its application policy."),
        remoteLease ?? throw new InvalidOperationException("Remote serving requires protected lifecycle custody."));
}
else if (localServe)
{
    builder.Services.AddProjectForgeLocalProjectAuth(builder.Configuration);
    builder.Services.AddSingleton(new ProjectAuthLocalAdministrator(builder.Configuration));
}
else
    builder.Services.AddProjectForgeProjectAuth(builder.Configuration);
var app = builder.Build();

// Before any static files, OIDC middleware or endpoints: verify the physical
// Caddy peer, exact host, HTTPS protocol and canonical forwarding evidence.
app.UseProjectForgeAuthPublicOrigin(app.Configuration);
app.UseRateLimiter();
app.UseAuthentication();
app.UseAuthorization();
app.UseDefaultFiles();
app.UseStaticFiles();
app.MapProjectForgeAuth();
localLease?.AdmitServing();
if (remoteCapture)
    (remoteLease ?? throw new InvalidOperationException("Remote capture requires protected lifecycle custody."))
        .AdmitCapture();
if (remoteServe)
    (remoteLease ?? throw new InvalidOperationException("Remote serving requires protected lifecycle custody."))
        .AdmitServing(remotePolicy ?? throw new InvalidOperationException("Remote serving requires its application policy."));
app.Run();

static ProjectAuthApplicationPolicy CreateRemotePolicy() =>
    new(Guid.Parse("a14eb8d4-0460-4510-9c70-4237e15cb439"), 1,
        static (_, _, _) => false, static (_, _, _) => false,
        static (_, _, _, _) => false, static (_, _, _, _) => false)
    {
        RecoveryInvalidate = ReferenceRecoveryPolicy.Invalidate
    };

// Reference-only policy: no extra application tables, triggers, views or
// action links, and no invitation creation. Consumer applications with their
// own policy must supply their own transactional invalidation and inventory
// verifiers. Keep the enrolled policy ID/version and the normal lease gates.
internal static class ReferenceRecoveryPolicy
{
    internal static void InspectSource(SqliteConnection db) => Inspect(db, null, recovered: false);
    internal static void InspectRecovered(SqliteConnection db) => Inspect(db, null, recovered: true);

    internal static bool Invalidate(IReadOnlyList<string> invitationIds, SqliteConnection db, SqliteTransaction tx)
    {
        if (invitationIds.Count != 0) return false;
        Inspect(db, tx, recovered: true);
        return true;
    }

    private static void Inspect(SqliteConnection db, SqliteTransaction? tx, bool recovered)
    {
        var expected = new HashSet<string>(StringComparer.Ordinal)
        {
            "table:accounts", "table:external_identities", "table:invitations", "table:sessions",
            "table:pf_local_store_identity", "table:app_project_auth_policy",
            "index:ix_invites_created_by", "index:ix_invites_recipient", "index:ix_sessions_account"
        };
        if (recovered) expected.Add("table:auth_recovery_mirror");
        using var schema = db.CreateCommand();
        schema.Transaction = tx;
        schema.CommandText = """
            SELECT type || ':' || name FROM main.sqlite_schema
            WHERE name NOT GLOB 'sqlite_*';
            """;
        using (var rows = schema.ExecuteReader())
            while (rows.Read())
                if (!expected.Remove(rows.GetString(0)))
                    throw new InvalidOperationException("Reference recovery refuses unsupported application schema.");
        if (expected.Count != 0)
            throw new InvalidOperationException("Reference recovery requires the exact enrolled reference schema.");
        using var inventory = db.CreateCommand();
        inventory.Transaction = tx;
        inventory.CommandText = """
            SELECT (SELECT COUNT(*) FROM main.invitations) = 0
                AND (SELECT COUNT(*) FROM main.accounts) = 1
                AND (SELECT COUNT(*) FROM main.accounts WHERE is_admin=1 AND disabled=0)=1
                AND (SELECT COUNT(*) FROM main.external_identities)=1;
            """;
        if (inventory.ExecuteScalar() is not 1L)
            throw new InvalidOperationException("Reference recovery refuses unsupported account or invitation inventory.");
        if (recovered)
        {
            inventory.CommandText = "SELECT COUNT(*) FROM main.sessions WHERE revoked_utc IS NULL;";
            if (inventory.ExecuteScalar() is not 0L)
                throw new InvalidOperationException("Reference recovery requires invalidated sessions.");
        }
    }
}

public partial class Program { }
