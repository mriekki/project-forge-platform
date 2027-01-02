using ProjectForge.Auth.Runtime;

var devLoopback = args is ["dev-loopback"];
var builder = WebApplication.CreateBuilder(devLoopback ? Array.Empty<string>() : args);
RejectRetiredAuthSettings(builder.Configuration);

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

if (args is ["admin-init"])
{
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

if (args.Length != 0)
    throw new ArgumentException("Supported sample actions: admin-init and dev-loopback.");

builder.Services.AddProjectForgeProjectAuth(builder.Configuration);
var app = builder.Build();
app.UseProjectForgeAuthPublicOrigin(app.Configuration);
app.UseRateLimiter();
app.UseAuthentication();
app.UseAuthorization();
app.UseDefaultFiles();
app.UseStaticFiles();
app.MapProjectForgeAuth();
app.Run();

static void RejectRetiredAuthSettings(IConfiguration configuration)
{
    const string prefix = "ProjectForge:Authentication:";
    foreach (var setting in configuration.AsEnumerable())
    {
        if (setting.Value is null ||
            !setting.Key.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
            continue;
        var segments = setting.Key[prefix.Length..].Split(':', StringSplitOptions.RemoveEmptyEntries);
        if (segments.Any(segment =>
                segment.StartsWith("Local", StringComparison.OrdinalIgnoreCase) ||
                segment.StartsWith("Remote", StringComparison.OrdinalIgnoreCase) ||
                segment.StartsWith("Recovery", StringComparison.OrdinalIgnoreCase) ||
                segment.StartsWith("Recovered", StringComparison.OrdinalIgnoreCase)))
            throw new InvalidOperationException("Retired protected Auth settings are unsupported.");
    }
}
