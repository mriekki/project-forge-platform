using System.Diagnostics;
using System.Net;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Server.Kestrel.Https;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// Disposable, loopback-only Auth sample mode backed by a marked ephemeral store.
/// </summary>
public sealed class ProjectAuthLocalDevLoopback : IDisposable
{
    internal const string EphemeralStoreMarker = "ephemeral-dev-loopback-do-not-deploy";
    internal const string AdminAccountId = "00000000000000000000000000000001";
    internal const string MemberAccountId = "00000000000000000000000000000002";
    internal const string RevokedAccountId = "00000000000000000000000000000003";
    private const UnixFileMode SharedAccess = UnixFileMode.GroupRead | UnixFileMode.GroupWrite |
        UnixFileMode.GroupExecute | UnixFileMode.OtherRead | UnixFileMode.OtherWrite |
        UnixFileMode.OtherExecute;
    private const UnixFileMode SharedWrite = UnixFileMode.GroupWrite | UnixFileMode.OtherWrite;
    private const string AuthenticationPrefix = "ProjectForge:Authentication:";
    private static readonly string[] Personas = ["admin", "member", "revoked", "anonymous"];
    private readonly ProjectAuthStore _store;
    private readonly X509Certificate2 _certificate;

    internal ProjectAuthLocalDevLoopback(
        ProjectAuthStore store, X509Certificate2 certificate)
    {
        _store = store;
        _certificate = certificate;
    }

    /// <summary>
    /// Activates only the explicit Development sample mode and pins Kestrel to
    /// an ephemeral IPv4 loopback socket before the application is built.
    /// </summary>
    public static ProjectAuthLocalDevLoopback Activate(
        WebApplicationBuilder builder, bool explicitlyOptedIn)
        => ActivateCore(builder, explicitlyOptedIn, null, null, null);

    /// <summary>
    /// Activates dev-loopback with a consumer-owned schema and initial data
    /// seeded in the same Auth enrollment transaction.
    /// </summary>
    public static ProjectAuthLocalDevLoopback Activate(
        WebApplicationBuilder builder, bool explicitlyOptedIn,
        ProjectAuthApplicationPolicy policy,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData = null)
        => ActivateCore(builder, explicitlyOptedIn, policy, provisionApplicationSchema, seedDevData);

    private static ProjectAuthLocalDevLoopback ActivateCore(
        WebApplicationBuilder builder, bool explicitlyOptedIn,
        ProjectAuthApplicationPolicy? policy,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData)
    {
        ArgumentNullException.ThrowIfNull(builder);
        ValidateActivation(builder.Configuration, builder.Environment.EnvironmentName,
            explicitlyOptedIn, IsContainer(), OperatingSystem.IsWindows());
        ValidateConfiguredListeners(builder.Configuration);

        var root = FindRepositoryRoot();
        var relativeDatabasePath = Path.Combine(".project-forge", "dev-data", "dev.sqlite");
        RequireGitIgnored(root, relativeDatabasePath);
        var databasePath = Path.GetFullPath(Path.Combine(root, relativeDatabasePath));
        var store = InitializeDatabase(root, databasePath, policy, provisionApplicationSchema, seedDevData);
        var certificate = CreateLocalCertificate();
        try
        {
            ConfigureLoopbackKestrel(builder, certificate);
            builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["ProjectForge:Authentication:DbPath"] = databasePath
            });
            builder.Services.AddSingleton(store);
            builder.Services.AddAntiforgery(options =>
            {
                options.HeaderName = "X-PF-CSRF";
                options.Cookie.Name = "__Host-pf-project-csrf";
                options.Cookie.Path = "/";
                options.Cookie.SecurePolicy = CookieSecurePolicy.Always;
                options.Cookie.SameSite = SameSiteMode.Strict;
            });
            return new ProjectAuthLocalDevLoopback(store, certificate);
        }
        catch
        {
            certificate.Dispose();
            throw;
        }
    }

    internal static void ValidateHostPlatform(bool isWindows)
    {
        if (isWindows)
            throw new PlatformNotSupportedException(
                "dev-loopback is supported only on Linux/WSL2 hosts.");
    }

    internal static void ConfigureLoopbackKestrel(
        WebApplicationBuilder builder, X509Certificate2 certificate) =>
        builder.WebHost.ConfigureKestrel(options =>
            options.Listen(IPAddress.Loopback, 0, listen => listen.UseHttps(certificate)));

    internal static void ValidateActivation(
        IConfiguration configuration, string environmentName, bool explicitlyOptedIn,
        bool isContainer, bool isWindows)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        ValidateHostPlatform(isWindows);
        if (!explicitlyOptedIn)
            throw new InvalidOperationException("The explicit dev-loopback sample opt-in is required.");
        if (!string.Equals(environmentName, Environments.Development, StringComparison.Ordinal))
            throw new InvalidOperationException("dev-loopback is available only in the exact Development environment.");
        if (isContainer)
            throw new InvalidOperationException("dev-loopback is unavailable in containerized hosts.");

        foreach (var pair in configuration.AsEnumerable())
        {
            if (pair.Value is null) continue;
            var segments = pair.Key.Split(':', StringSplitOptions.RemoveEmptyEntries);
            if (segments.Any(segment =>
                    string.Equals(segment, "LocalStoreId", StringComparison.OrdinalIgnoreCase) ||
                    segment.StartsWith("LocalKeyRingProof", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(segment, "Remote", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(segment, "Recovery", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(segment, "TrustedProxyIp", StringComparison.OrdinalIgnoreCase)))
                throw new InvalidOperationException(
                    "dev-loopback cannot be combined with protected local, remote, recovery or proxy settings.");
        }

        if (configuration.AsEnumerable().Any(pair =>
                pair.Value is not null &&
                pair.Key.EndsWith(AuthenticationPrefix + "DbPath", StringComparison.OrdinalIgnoreCase)))
            throw new InvalidOperationException("dev-loopback uses only its fixed ignored database path.");
    }

    internal static void ValidateConfiguredListeners(IConfiguration configuration)
    {
        foreach (var pair in configuration.AsEnumerable())
        {
            if (pair.Value is null) continue;
            if (pair.Key.StartsWith("Kestrel:Endpoints:", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("dev-loopback does not accept configured Kestrel endpoints.");
            if (pair.Key.Equals("urls", StringComparison.OrdinalIgnoreCase) ||
                pair.Key.Equals("ASPNETCORE_URLS", StringComparison.OrdinalIgnoreCase) ||
                pair.Key.Equals("ASPNETCORE_HTTP_PORTS", StringComparison.OrdinalIgnoreCase) ||
                pair.Key.Equals("ASPNETCORE_HTTPS_PORTS", StringComparison.OrdinalIgnoreCase))
            {
                foreach (var address in pair.Value.Split(';', StringSplitOptions.RemoveEmptyEntries))
                    if (!Uri.TryCreate(address, UriKind.Absolute, out var uri) || !uri.IsLoopback)
                        throw new InvalidOperationException("dev-loopback refuses wildcard or non-loopback listener URLs.");
            }
            if (pair.Key.Equals("http_ports", StringComparison.OrdinalIgnoreCase) ||
                pair.Key.Equals("https_ports", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("dev-loopback refuses wildcard port-only listener configuration.");
        }
    }

    internal static bool IsLoopbackAddress(IPAddress? address) =>
        address is not null &&
        (IPAddress.IsLoopback(address) ||
         address.IsIPv4MappedToIPv6 && IPAddress.IsLoopback(address.MapToIPv4()));

    public static void VerifyLoopbackSockets(WebApplication app)
    {
        ArgumentNullException.ThrowIfNull(app);
        var addresses = app.Services.GetRequiredService<Microsoft.AspNetCore.Hosting.Server.IServer>()
            .Features.Get<Microsoft.AspNetCore.Hosting.Server.Features.IServerAddressesFeature>()
            ?.Addresses;
        if (addresses is null || addresses.Count == 0 ||
            addresses.Any(address =>
                !Uri.TryCreate(address, UriKind.Absolute, out var uri) ||
                uri.Scheme != Uri.UriSchemeHttps ||
                uri.Port is < 1 or > 65535 ||
                !IPAddress.TryParse(uri.Host, out var ip) ||
                !IsLoopbackAddress(ip)))
            throw new InvalidOperationException(
                "Kestrel did not expose exclusively verified HTTPS loopback sockets.");
    }

    public void MapSyntheticAuth(WebApplication app)
    {
        ArgumentNullException.ThrowIfNull(app);
        ProjectForgeAuthRuntimeExtensions.MapProjectForgeAuthForDevLoopback(app);
        app.MapGet("/", () => Results.Content(
            "<!doctype html><meta charset='utf-8'><title>Auth dev-loopback</title>" +
            "<h1>Disposable Auth personas</h1><p>Use POST /__dev/persona/{admin|member|revoked|anonymous}.</p>",
            "text/html; charset=utf-8"));
        app.MapPost("/__dev/persona/{persona}", (HttpContext http, string persona) =>
        {
            if (!IsLoopbackRequest(http) || !SameOriginPost(http))
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            if (!Personas.Contains(persona, StringComparer.Ordinal))
                return Results.NotFound();

            var now = DateTimeOffset.UtcNow;
            var currentToken = http.Request.Cookies[ProjectForgeAuthRuntimeExtensions.CookieName];
            if (currentToken is not null)
                _store.RevokeSession(currentToken, now);
            if (persona == "anonymous")
                http.Response.Cookies.Delete(ProjectForgeAuthRuntimeExtensions.CookieName,
                    SessionCookieOptions());
            else
            {
                var (accountId, revoked) = persona switch
                {
                    "admin" => (AdminAccountId, false),
                    "member" => (MemberAccountId, false),
                    _ => (RevokedAccountId, true)
                };
                var session = _store.CreateEphemeralDevLoopbackSession(accountId, now, revoked);
                http.Response.Cookies.Append(ProjectForgeAuthRuntimeExtensions.CookieName,
                    session.Token, SessionCookieOptions(session.ExpiresAt));
            }
            return Results.NoContent();
        });
        app.MapGet("/__dev/persona", (HttpContext http) =>
        {
            if (!IsLoopbackRequest(http))
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            var token = http.Request.Cookies[ProjectForgeAuthRuntimeExtensions.CookieName];
            var account = token is null ? null : _store.GetSession(token, DateTimeOffset.UtcNow);
            var persona = account?.Id switch
            {
                AdminAccountId => "admin",
                MemberAccountId => "member",
                _ => "anonymous"
            };
            return Results.Ok(new { persona });
        });
    }

    private static CookieOptions SessionCookieOptions(DateTimeOffset? expires = null) => new()
    {
        HttpOnly = true,
        Secure = true,
        SameSite = SameSiteMode.Lax,
        Path = "/",
        Expires = expires
    };

    internal static bool IsLoopbackRequest(HttpContext http) =>
        IsLoopbackAddress(http.Connection.RemoteIpAddress) &&
        IsLoopbackHost(http.Request.Host.Host);

    private static bool IsLoopbackHost(string host) =>
        string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase) ||
        IPAddress.TryParse(host, out var address) && IsLoopbackAddress(address);

    private static bool SameOriginPost(HttpContext http)
    {
        var origin = http.Request.Headers.Origin.ToString();
        if (origin.Length == 0) return true;
        return Uri.TryCreate(origin, UriKind.Absolute, out var parsed) &&
            parsed.IsLoopback &&
            parsed.AbsolutePath == "/" &&
            parsed.Query.Length == 0 &&
            parsed.Fragment.Length == 0 &&
            parsed.UserInfo.Length == 0 &&
            string.Equals(parsed.Scheme, http.Request.Scheme, StringComparison.OrdinalIgnoreCase) &&
            string.Equals(parsed.Authority, http.Request.Host.Value, StringComparison.OrdinalIgnoreCase);
    }

    internal static ProjectAuthStore InitializeDatabase(
        string root, string databasePath, ProjectAuthApplicationPolicy? policy = null,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema = null,
        Action<SqliteConnection, SqliteTransaction>? seedDevData = null)
    {
        var expectedPath = Path.GetFullPath(Path.Combine(
            root, ".project-forge", "dev-data", "dev.sqlite"));
        if (!string.Equals(Path.GetFullPath(databasePath), expectedPath,
                OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal))
            throw new InvalidOperationException("dev-loopback uses only its fixed ignored database path.");
        var forgeDirectory = Path.Combine(root, ".project-forge");
        var dataDirectory = Path.Combine(forgeDirectory, "dev-data");
        CreateSafeDirectory(forgeDirectory, requirePrivate: false);
        CreateSafeDirectory(dataDirectory, requirePrivate: true);
        var existing = new FileInfo(databasePath);
        if (existing.LinkTarget is not null)
            throw new InvalidOperationException("dev-loopback database cannot be a symbolic link.");
        if (existing.Exists && !OperatingSystem.IsWindows() &&
            (File.GetUnixFileMode(existing.FullName) & SharedAccess) != 0)
            throw new InvalidOperationException("dev-loopback database must be private to the current user.");
        return ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
            databasePath, policy, provisionApplicationSchema, seedDevData);
    }

    internal static X509Certificate2 CreateLocalCertificate()
    {
        using var key = RSA.Create(2048);
        var request = new CertificateRequest(
            "CN=localhost", key, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        request.CertificateExtensions.Add(
            new X509BasicConstraintsExtension(false, false, 0, false));
        request.CertificateExtensions.Add(new X509KeyUsageExtension(
            X509KeyUsageFlags.DigitalSignature | X509KeyUsageFlags.KeyEncipherment, false));
        var subjectAlternativeNames = new SubjectAlternativeNameBuilder();
        subjectAlternativeNames.AddDnsName("localhost");
        subjectAlternativeNames.AddIpAddress(IPAddress.Loopback);
        request.CertificateExtensions.Add(subjectAlternativeNames.Build());
        return request.CreateSelfSigned(
            DateTimeOffset.UtcNow.AddMinutes(-1), DateTimeOffset.UtcNow.AddDays(1));
    }

    private static void CreateSafeDirectory(string path, bool requirePrivate)
    {
        var directory = new DirectoryInfo(path);
        if (directory.LinkTarget is not null)
            throw new InvalidOperationException("dev-loopback directories cannot be symbolic links.");
        if (!Directory.Exists(path))
        {
            if (OperatingSystem.IsWindows())
                Directory.CreateDirectory(path);
            else
                Directory.CreateDirectory(path,
                    UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        }
        directory.Refresh();
        if (directory.LinkTarget is not null)
            throw new InvalidOperationException("dev-loopback directories cannot be symbolic links.");
        if (!OperatingSystem.IsWindows())
        {
            var disallowedMode = requirePrivate ? SharedAccess : SharedWrite;
            if ((File.GetUnixFileMode(path) & disallowedMode) != 0)
                throw new InvalidOperationException(requirePrivate
                    ? "dev-loopback data directories must be private to the current user."
                    : "dev-loopback parent directories must not be writable by other users.");
        }
    }

    private static string FindRepositoryRoot()
    {
        foreach (var start in new[] { Environment.CurrentDirectory, AppContext.BaseDirectory })
        {
            var current = new DirectoryInfo(Path.GetFullPath(start));
            for (; current is not null; current = current.Parent)
                if (IsProjectRoot(current.FullName))
                    return current.FullName;
        }
        throw new InvalidOperationException(
            "dev-loopback requires the Project Forge Source repository or an Auth-enabled Project root.");
    }

    internal static bool IsProjectRoot(string root)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(root);
        var gitPath = Path.Combine(root, ".git");
        if (!(File.Exists(gitPath) || Directory.Exists(gitPath)) ||
            !File.Exists(Path.Combine(root, ".gitignore")))
            return false;

        return new[]
        {
            Path.Combine("kits", "authentication", "samples", "ProjectForgeAuth.Api", "ProjectForgeAuth.Api.csproj"),
            Path.Combine("tools", "project-forge-auth-kit", "samples", "ProjectForgeAuth.Api", "ProjectForgeAuth.Api.csproj"),
            Path.Combine("src", "ProjectForgeAuth.Api", "ProjectForgeAuth.Api.csproj")
        }.Any(path => File.Exists(Path.Combine(root, path)));
    }

    private static void RequireGitIgnored(string root, string relativePath)
    {
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = "git",
                WorkingDirectory = root,
                UseShellExecute = false
            }
        };
        process.StartInfo.ArgumentList.Add("check-ignore");
        process.StartInfo.ArgumentList.Add("--quiet");
        process.StartInfo.ArgumentList.Add("--no-index");
        process.StartInfo.ArgumentList.Add(relativePath);
        if (!process.Start())
            throw new InvalidOperationException("Could not verify the dev-loopback database ignore rule.");
        process.WaitForExit();
        if (process.ExitCode != 0)
            throw new InvalidOperationException("The fixed dev-loopback database path must be Git-ignored.");
    }

    private static bool IsContainer() =>
        string.Equals(Environment.GetEnvironmentVariable("DOTNET_RUNNING_IN_CONTAINER"), "true",
            StringComparison.OrdinalIgnoreCase) ||
        !string.IsNullOrEmpty(Environment.GetEnvironmentVariable("KUBERNETES_SERVICE_HOST")) ||
        File.Exists("/.dockerenv") || File.Exists("/run/.containerenv");

    public void Dispose() => _certificate.Dispose();
}
