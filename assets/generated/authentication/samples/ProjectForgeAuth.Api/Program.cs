using ProjectForge.Auth.Runtime;

var localServe = args is ["local-serve"];
var localInit = args is ["local-init"];
var localBackup = args is ["local-backup"];
var localRotate = args is ["local-rotate"];
var localArm = args is ["local-admin-arm"];
var localConfirm = args is ["local-admin-confirm"];
var remoteCapture = args is ["remote-capture"];
var remoteServe = args is ["remote-serve"];
var remoteOperator = args is [string mode] && mode is
    "remote-init" or "remote-admin-arm" or "remote-evidence" or "remote-maintenance-evidence" or
    "remote-select" or "remote-enroll" or "remote-rotate";
var builder = WebApplication.CreateBuilder(
    localServe || localInit || localBackup || localRotate || localArm || localConfirm ||
    remoteCapture || remoteServe || remoteOperator
        ? Array.Empty<string>() : args);
if (localArm || localConfirm)
{
    if (Console.IsInputRedirected || Console.IsOutputRedirected)
        throw new InvalidOperationException("Use the interactive local terminal for administrator authorization.");
    var admin = new ProjectAuthLocalAdministrator(builder.Configuration);
    if (localArm)
    {
        Console.WriteLine("Open https://localhost/local-admin in the trusted local browser.");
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
    ProjectAuthRemoteLifecycle.RunOperatorCommand(args[0], builder.Configuration,
        CreateRemotePolicy(), static (_, _) => { }, static _ => { });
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
    throw new ArgumentException("Unknown command; supported host actions: admin-init, local-init, local-serve, local-backup, local-rotate, local-admin-arm, local-admin-confirm, remote-init, remote-capture, remote-serve, remote-admin-arm, remote-evidence, remote-select, remote-enroll, remote-rotate.");

if (!localServe && (
    builder.Configuration["ProjectForge:Authentication:LocalStoreId"] is not null ||
    builder.Configuration["ProjectForge:Authentication:LocalKeyRingProof"] is not null ||
    builder.Configuration["ProjectForge:Authentication:LocalKeyRingProofFile"] is not null))
    throw new InvalidOperationException("Use the explicit local-serve entrypoint for local persistence.");
var remotePolicy = remoteServe ? CreateRemotePolicy() : null;
using var remoteLease = remoteCapture || remoteServe
    ? ProjectAuthRemoteLifecycle.AcquireExisting(builder.Configuration) : null;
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
        static (_, _, _, _) => false, static (_, _, _, _) => false);

public partial class Program { }
