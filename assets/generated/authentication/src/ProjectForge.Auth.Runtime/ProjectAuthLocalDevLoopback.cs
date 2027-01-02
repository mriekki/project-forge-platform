using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Encodings.Web;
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
    private const string CheckoutStoreIdPrefix = EphemeralStoreMarker + ":";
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
    private readonly FileStream? _storeLease;

    internal ProjectAuthLocalDevLoopback(
        ProjectAuthStore store, X509Certificate2 certificate)
        : this(store, certificate, null)
    {
    }

    internal ProjectAuthLocalDevLoopback(
        ProjectAuthStore store, X509Certificate2 certificate, FileStream? storeLease)
    {
        _store = store;
        _certificate = certificate;
        _storeLease = storeLease;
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

    public static ProjectAuthLocalDevLoopback Activate(
        WebApplicationBuilder builder, bool explicitlyOptedIn,
        ProjectAuthApplicationPolicy policy,
        ProjectAuthApplicationSchemaContract schemaContract,
        ProjectAuthApplicationSchemaInspector inspectSchema,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData = null)
        => ActivateCore(builder, explicitlyOptedIn, policy, provisionApplicationSchema,
            seedDevData, schemaContract, inspectSchema);

    private static ProjectAuthLocalDevLoopback ActivateCore(
        WebApplicationBuilder builder, bool explicitlyOptedIn,
        ProjectAuthApplicationPolicy? policy,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData,
        ProjectAuthApplicationSchemaContract? schemaContract = null,
        ProjectAuthApplicationSchemaInspector? inspectSchema = null)
    {
        ArgumentNullException.ThrowIfNull(builder);
        ValidateActivation(builder.Configuration, builder.Environment.EnvironmentName,
            explicitlyOptedIn, IsContainer(), OperatingSystem.IsWindows());
        ValidateConfiguredListeners(builder.Configuration);

        var root = FindRepositoryRoot();
        var relativeDatabasePath = Path.Combine(".project-forge", "dev-data", "dev.sqlite");
        RequireGitIgnored(root, relativeDatabasePath);
        RequireUntracked(root, relativeDatabasePath);
        var databasePath = Path.GetFullPath(Path.Combine(root, relativeDatabasePath));
        var forgeDirectory = Path.Combine(root, ".project-forge");
        var dataDirectory = Path.Combine(forgeDirectory, "dev-data");
        CreateSafeDirectory(forgeDirectory, requirePrivate: false);
        CreateSafeDirectory(dataDirectory, requirePrivate: true);
        var storeLease = AcquireStoreLease(dataDirectory);
        try
        {
            var store = InitializeDatabase(root, databasePath, policy, provisionApplicationSchema,
                seedDevData, schemaContract, inspectSchema);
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
                return new ProjectAuthLocalDevLoopback(store, certificate, storeLease);
            }
            catch
            {
                certificate.Dispose();
                throw;
            }
        }
        catch
        {
            storeLease.Dispose();
            throw;
        }
    }

    internal static void ValidateHostPlatform(bool isWindows)
    {
        if (isWindows)
            throw new PlatformNotSupportedException(
                "dev-loopback is supported only on Linux/WSL2 hosts.");
    }

    internal static bool IsEphemeralStoreId(string? storeId) =>
        string.Equals(storeId, EphemeralStoreMarker, StringComparison.Ordinal) ||
        storeId is { Length: var length } &&
        length == CheckoutStoreIdPrefix.Length + 64 &&
        storeId.StartsWith(CheckoutStoreIdPrefix, StringComparison.Ordinal) &&
        storeId.AsSpan(CheckoutStoreIdPrefix.Length).IndexOfAnyExcept(
            "0123456789abcdef".AsSpan()) < 0;

    private static string GetCheckoutStoreId(string root)
    {
        var checkout = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar);
        var digest = Convert.ToHexStringLower(
            SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(checkout)));
        return CheckoutStoreIdPrefix + digest;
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
        app.MapGet("/", (HttpContext http) =>
        {
            if (!IsLoopbackRequest(http))
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            var returnUrls = http.Request.Query["returnUrl"];
            var returnUrl = http.Request.Query.ContainsKey("returnUrl") &&
                returnUrls.Count == 1 && IsSafeLocalReturnUrl(returnUrls[0]!)
                    ? returnUrls[0]!
                    : "/app/";
            return Results.Content(PersonaPickerHtml(returnUrl), "text/html; charset=utf-8");
        });
        app.MapGet("/api/auth/google", (HttpContext http) =>
        {
            if (!IsLoopbackRequest(http))
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            var location = "/" + QueryString.Create(
                "returnUrl", SafeLocalRefererPath(http)).ToUriComponent();
            return Results.Redirect(location);
        });
        app.MapPost("/__dev/persona/{persona}", (HttpContext http, string persona) =>
        {
            if (!IsLoopbackRequest(http) || !SameOriginPost(http))
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            if (!Personas.Contains(persona, StringComparer.Ordinal))
                return Results.NotFound();
            var returnUrls = http.Request.Query["returnUrl"];
            var hasReturnUrl = http.Request.Query.ContainsKey("returnUrl");
            if (hasReturnUrl &&
                (returnUrls.Count != 1 || !IsSafeLocalReturnUrl(returnUrls[0]!)))
                return Results.BadRequest();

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
            if (!hasReturnUrl) return Results.NoContent();
            http.Response.Headers["Location"] = returnUrls[0]!;
            return Results.StatusCode(StatusCodes.Status303SeeOther);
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

    private static string PersonaPickerHtml(string returnUrl)
    {
        var encodedReturnUrl = HtmlEncoder.Default.Encode(Uri.EscapeDataString(returnUrl));
        return "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">" +
            "<title>Auth dev-loopback</title><body><h1>Disposable Auth personas</h1>" +
            "<p>Select a synthetic account for this dev-loopback browser.</p>" +
            PersonaForm("admin", "Sign in as Admin", encodedReturnUrl) +
            PersonaForm("member", "Sign in as Member", encodedReturnUrl) +
            PersonaForm("revoked", "Revoked persona", encodedReturnUrl) +
            PersonaForm("anonymous", "Anonymous / Sign out", encodedReturnUrl) +
            "</body></html>";
    }

    private static string PersonaForm(string persona, string label, string encodedReturnUrl) =>
        "<form method=\"post\" action=\"/__dev/persona/" + persona +
        "?returnUrl=" + encodedReturnUrl + "\"><button type=\"submit\">" +
        label + "</button></form>";

    private static string SafeLocalRefererPath(HttpContext http)
    {
        var refererValue = http.Request.Headers.Referer.ToString();
        if (!Uri.TryCreate(refererValue, UriKind.Absolute, out var referer) ||
            referer.UserInfo.Length != 0 ||
            !IsLoopbackHost(referer.Host) ||
            !string.Equals(referer.Scheme, http.Request.Scheme, StringComparison.OrdinalIgnoreCase) ||
            !string.Equals(referer.Authority, http.Request.Host.Value, StringComparison.OrdinalIgnoreCase))
            return "/app/";
        var path = referer.PathAndQuery;
        return IsSafeLocalReturnUrl(path) ? path : "/app/";
    }

    private static bool IsSafeLocalReturnUrl(string returnUrl) =>
        returnUrl.StartsWith("/", StringComparison.Ordinal) &&
        !returnUrl.StartsWith("//", StringComparison.Ordinal) &&
        !returnUrl.Contains('\\') &&
        !returnUrl.Any(char.IsControl) &&
        Uri.TryCreate(returnUrl, UriKind.Relative, out var parsed) &&
        !parsed.IsAbsoluteUri;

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
        => InitializeDatabase(root, databasePath, policy, provisionApplicationSchema,
            seedDevData, null, null);

    internal static ProjectAuthStore InitializeDatabase(
        string root, string databasePath, ProjectAuthApplicationPolicy? policy,
        ProjectAuthApplicationSchemaProvisioner? provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData,
        ProjectAuthApplicationSchemaContract? schemaContract,
        ProjectAuthApplicationSchemaInspector? inspectSchema)
    {
        var expectedPath = Path.GetFullPath(Path.Combine(
            root, ".project-forge", "dev-data", "dev.sqlite"));
        if (!string.Equals(Path.GetFullPath(databasePath), expectedPath,
                OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal))
            throw new InvalidOperationException("dev-loopback uses only its fixed ignored database path.");
        ValidateSafeRootPath(root);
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
        if (existing.Exists)
            ValidatePrivateSingleLinkFile(databasePath);
        if ((schemaContract is null) != (inspectSchema is null))
            throw new ArgumentException("A dev-loopback schema contract requires its read-only inspector.");
        if (schemaContract is not null)
        {
            if (policy is null || provisionApplicationSchema is null || inspectSchema is null)
                throw new InvalidOperationException(
                    "Schema-aware dev-loopback requires the exact application callbacks.");
            ValidateSchemaContract(schemaContract);
            var storeId = GetCheckoutStoreId(root);
            if (!existing.Exists)
            {
                var store = ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
                    databasePath, policy, provisionApplicationSchema, seedDevData, storeId);
                var initializedSchema = ReadSchemaInfo(databasePath, inspectSchema);
                if (initializedSchema.SchemaVersion != schemaContract.TargetSchemaVersion ||
                    initializedSchema.Fingerprint != schemaContract.TargetSchema)
                    throw new InvalidOperationException(
                        "The initial dev-loopback schema did not validate against the exact target.");
                return store;
            }
            return OpenOrResetForwardSchema(
                root, databasePath, policy, schemaContract, inspectSchema,
                provisionApplicationSchema, seedDevData, storeId);
        }
        var existingStoreId = existing.Exists
            ? ProjectAuthStore.ReadEphemeralDevLoopbackStoreId(databasePath)
            : GetCheckoutStoreId(root);
        return ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
            databasePath, policy, provisionApplicationSchema, seedDevData, existingStoreId);
    }

    private static ProjectAuthStore OpenOrResetForwardSchema(
        string root, string databasePath, ProjectAuthApplicationPolicy policy,
        ProjectAuthApplicationSchemaContract contract,
        ProjectAuthApplicationSchemaInspector inspectSchema,
        ProjectAuthApplicationSchemaProvisioner provisionApplicationSchema,
        Action<SqliteConnection, SqliteTransaction>? seedDevData,
        string expectedStoreId)
    {
        ValidateSchemaContract(contract);
        var observed = ReadSchemaInfo(databasePath, inspectSchema);
        if (observed.SchemaVersion == contract.TargetSchemaVersion &&
            observed.Fingerprint == contract.TargetSchema)
            return ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
                databasePath, policy, provisionApplicationSchema, seedDevData, expectedStoreId);
        if (observed.SchemaVersion >= contract.TargetSchemaVersion ||
            !contract.SupportedSourceSchemas.TryGetValue(observed.SchemaVersion, out var supported) ||
            supported != observed.Fingerprint)
            throw new InvalidOperationException(
                "The dev-loopback database is newer or not an explicitly supported forward schema source.");

        ProjectAuthStore.ValidateEphemeralDevLoopbackResetSource(
            databasePath, policy.BindingId, expectedStoreId);
        EnsureNoSidecars(databasePath);
        var originalIdentity = ReadLinuxFileIdentity(databasePath);
        EnsureNoPreLeaseDevHost(root);

        var candidate = databasePath + "." + Guid.NewGuid().ToString("N") + ".candidate";
        try
        {
            using (var source = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = databasePath,
                Mode = SqliteOpenMode.ReadWrite,
                Pooling = false,
                DefaultTimeout = 1
            }.ToString()))
            {
                source.Open();
                using (var mode = source.CreateCommand())
                {
                    mode.CommandText = "PRAGMA main.journal_mode;";
                    if (!string.Equals(mode.ExecuteScalar() as string, "delete",
                            StringComparison.OrdinalIgnoreCase))
                        throw new InvalidOperationException(
                            "dev-loopback reset requires rollback-journal mode without WAL sidecars.");
                }
                EnsureNoSidecars(databasePath);
                using (var begin = source.CreateCommand())
                {
                    begin.CommandText = "BEGIN EXCLUSIVE;";
                    try
                    {
                        begin.ExecuteNonQuery();
                    }
                    catch (SqliteException error)
                    {
                        throw new InvalidOperationException(
                            "The dev-loopback database is busy; close active connections before schema reset.",
                            error);
                    }
                }
                using (var readOnly = source.CreateCommand())
                {
                    readOnly.CommandText = "PRAGMA query_only=ON;";
                    readOnly.ExecuteNonQuery();
                }
                var locked = inspectSchema(source);
                if (locked != observed || !contract.SupportedSourceSchemas.TryGetValue(
                        locked.SchemaVersion, out supported) || supported != locked.Fingerprint)
                    throw new InvalidOperationException(
                        "The dev-loopback schema changed before exclusive reset admission.");

                _ = ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
                    candidate, policy, provisionApplicationSchema, seedDevData, expectedStoreId);
                ValidatePrivateSingleLinkFile(candidate);
                var candidateSchema = ReadSchemaInfo(candidate, inspectSchema);
                if (candidateSchema.SchemaVersion != contract.TargetSchemaVersion ||
                    candidateSchema.Fingerprint != contract.TargetSchema)
                    throw new InvalidOperationException(
                        "The dev-loopback candidate did not validate against the exact target schema.");
                EnsureNoPreLeaseDevHost(root);
                CreateSafeDirectory(Path.GetDirectoryName(databasePath)!, requirePrivate: true);
                EnsureNoSidecars(databasePath);
                ValidatePrivateSingleLinkFile(databasePath);
                if (ReadLinuxFileIdentity(databasePath) != originalIdentity)
                    throw new InvalidOperationException(
                        "The original dev-loopback database changed during candidate preparation.");
                ValidatePrivateSingleLinkFile(candidate);
                File.Move(candidate, databasePath, overwrite: true);
            }
            return ProjectAuthStore.OpenOrCreateEphemeralDevLoopbackStore(
                databasePath, policy, provisionApplicationSchema, seedDevData, expectedStoreId);
        }
        finally
        {
            RemoveCandidate(candidate);
        }
    }

    private static void ValidateSchemaContract(ProjectAuthApplicationSchemaContract contract)
    {
        ArgumentNullException.ThrowIfNull(contract);
        if (contract.TargetSchemaVersion < 1 || !IsFingerprint(contract.TargetSchema) ||
            contract.SupportedSourceSchemas is null ||
            contract.SupportedSourceSchemas.Any(source =>
                source.Key < 1 || source.Key >= contract.TargetSchemaVersion ||
                !IsFingerprint(source.Value)))
            throw new ArgumentException("The app-declared dev-loopback schema contract is invalid.");
    }

    private static ProjectAuthApplicationSchemaInfo ReadSchemaInfo(
        string databasePath, ProjectAuthApplicationSchemaInspector inspectSchema)
    {
        using var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = databasePath,
            Mode = SqliteOpenMode.ReadOnly,
            Pooling = false,
            DefaultTimeout = 1
        }.ToString());
        db.Open();
        using (var readOnly = db.CreateCommand())
        {
            readOnly.CommandText = "PRAGMA query_only=ON;";
            readOnly.ExecuteNonQuery();
        }
        var info = inspectSchema(db);
        if (info.SchemaVersion < 1 || !IsFingerprint(info.Fingerprint))
            throw new InvalidOperationException("The app schema validator returned invalid metadata.");
        return info;
    }

    private static bool IsFingerprint(string? value) =>
        value is { Length: 64 } && value.All(character =>
            character is >= '0' and <= '9' or >= 'a' and <= 'f');

    private static void EnsureNoSidecars(string databasePath)
    {
        foreach (var suffix in new[] { "-wal", "-shm", "-journal" })
            if (File.Exists(databasePath + suffix) || new FileInfo(databasePath + suffix).LinkTarget is not null)
                throw new InvalidOperationException(
                    "dev-loopback reset refuses SQLite WAL, shared-memory, or hot-journal sidecars.");
    }

    private static void RemoveCandidate(string candidate)
    {
        foreach (var path in new[] { candidate, candidate + "-wal", candidate + "-shm", candidate + "-journal" })
        {
            var file = new FileInfo(path);
            if (!file.Exists && file.LinkTarget is null)
                continue;
            if (file.LinkTarget is not null)
                throw new InvalidOperationException(
                    "A dev-loopback candidate path changed; preserve it for reconciliation.");
            file.Delete();
        }
    }

    private static void EnsureNoPreLeaseDevHost(string root)
    {
        if (FindUnleasedDevHost(root, "/proc") is { } detail)
            throw new InvalidOperationException(
                $"A running or ambiguous pre-lease dev host exists ({detail}); stop it cleanly before schema reset.");
    }

    internal static bool HasUnleasedDevHost(
        string root, string procRoot, int? currentPid = null, string? userProfile = null) =>
        FindUnleasedDevHost(root, procRoot, currentPid, userProfile) is not null;

    internal static string? FindUnleasedDevHost(
        string root, string procRoot, int? currentPid = null, string? userProfile = null)
    {
        if (!Directory.Exists(procRoot))
            return "proc-unavailable";
        var selfPid = currentPid ?? Environment.ProcessId;
        var currentUser = ReadLinuxUserId().ToString(System.Globalization.CultureInfo.InvariantCulture);
        var fullRoot = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar);
        var projectRoot = fullRoot + Path.DirectorySeparatorChar;
        var launcherAncestors = GetVerifiedLauncherAncestors(procRoot, selfPid, currentUser);
        foreach (var processDirectory in Directory.EnumerateDirectories(procRoot))
        {
            if (!int.TryParse(Path.GetFileName(processDirectory), out var processId) ||
                processId == selfPid || launcherAncestors.Contains(processId))
                continue;
            string command = "unknown";
            try
            {
                var status = File.ReadAllLines(Path.Combine(processDirectory, "status"));
                if (status.Any(line =>
                        line.StartsWith("State:\tZ", StringComparison.Ordinal) ||
                        line.StartsWith("Kthread:\t1", StringComparison.Ordinal)))
                    continue;
                var user = status.FirstOrDefault(line => line.StartsWith("Uid:", StringComparison.Ordinal));
                var userIds = user?.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)
                    .Skip(1).ToArray();
                if (userIds is null || userIds.Length == 0)
                    continue;
                if (!userIds[0].Equals(currentUser, StringComparison.Ordinal))
                    continue;
                command = File.ReadAllText(Path.Combine(processDirectory, "comm")).Trim();
                if (command is "Runner.Listener" or "Runner.Worker")
                    continue;
                string[]? cmdline = null;
                var cmdlinePath = Path.Combine(processDirectory, "cmdline");
                if (File.Exists(cmdlinePath))
                {
                    var arguments = System.Text.Encoding.UTF8.GetString(
                        File.ReadAllBytes(cmdlinePath)).Split('\0');
                    cmdline = arguments is [.., ""]
                        ? arguments[..^1]
                        : arguments;
                }
                string? cwd;
                try
                {
                    cwd = new DirectoryInfo(Path.Combine(processDirectory, "cwd"))
                        .ResolveLinkTarget(returnFinalTarget: true)?.FullName;
                }
                catch (Exception error) when (error is UnauthorizedAccessException or IOException)
                {
                    if (!Directory.Exists(processDirectory) ||
                        IsUnrelatedNonDumpableDaemon(command, cmdline, fullRoot))
                        continue;
                    return $"pid={processId},comm={command},unreadable-cwd";
                }
                if (cwd is null)
                    continue;
                var normalized = Path.GetFullPath(cwd);
                var workingInProject = normalized.StartsWith(projectRoot, StringComparison.Ordinal) ||
                    string.Equals(normalized, fullRoot, StringComparison.Ordinal);
                var cmdlineInProject = cmdline is not null && cmdline.Any(argument =>
                    argument.Contains(fullRoot, StringComparison.Ordinal));
                string? executable = null;
                try
                {
                    executable = new FileInfo(Path.Combine(processDirectory, "exe"))
                        .ResolveLinkTarget(returnFinalTarget: true)?.FullName;
                }
                catch (FileNotFoundException)
                {
                    if (!Directory.Exists(processDirectory))
                        continue;
                    executable = null;
                }
                catch (Exception error) when (error is UnauthorizedAccessException or IOException)
                {
                    if (!Directory.Exists(processDirectory))
                        continue;
                    if (workingInProject || cmdlineInProject ||
                        !IsUnrelatedNonDumpableDaemon(command, cmdline, fullRoot))
                        return $"pid={processId},comm={command},unreadable-exe";
                }
                if (executable is not null &&
                    (Path.GetFullPath(executable).StartsWith(projectRoot, StringComparison.Ordinal) ||
                     string.Equals(Path.GetFullPath(executable), fullRoot,
                         StringComparison.Ordinal)))
                    return $"pid={processId},comm={command},exe-in-project";
                if (!workingInProject && !cmdlineInProject)
                    continue;
                if (IsStandaloneRoslynIdeToolProcess(executable, cmdline, userProfile))
                    continue;
                if (IsDotnetBuildOrIdeToolProcess(command, cmdline, fullRoot))
                    continue;
                if (command.Equals("dotnet", StringComparison.OrdinalIgnoreCase))
                    return $"pid={processId},comm={command},dotnet-in-project";
                var mappings = File.ReadAllText(Path.Combine(processDirectory, "maps"));
                if (mappings.Contains("libcoreclr.so", StringComparison.Ordinal) ||
                    mappings.Contains("libhostfxr.so", StringComparison.Ordinal))
                    return $"pid={processId},comm={command},coreclr-mapped";
                if (string.IsNullOrWhiteSpace(mappings))
                    return $"pid={processId},comm={command},empty-maps";
            }
            catch (FileNotFoundException)
            {
                if (Directory.Exists(processDirectory))
                    return $"pid={processId},comm={command},missing-proc-entry";
                continue;
            }
            catch (DirectoryNotFoundException)
            {
                continue;
            }
            catch (IOException)
            {
                if (!Directory.Exists(processDirectory))
                    continue;
                return $"pid={processId},comm={command},io-error";
            }
            catch (UnauthorizedAccessException)
            {
                if (!Directory.Exists(processDirectory))
                    continue;
                return $"pid={processId},comm={command},access-denied";
            }
        }
        return null;
    }

    private static bool IsStandaloneRoslynIdeToolProcess(
        string? executable, string[]? cmdline, string? userProfile)
    {
        const string serverName = "Microsoft.CodeAnalysis.LanguageServer";
        if (string.IsNullOrWhiteSpace(executable) || cmdline is not { Length: >= 4 } ||
            !Path.GetFileName(executable).Equals(serverName, StringComparison.Ordinal) ||
            !File.Exists(executable))
            return false;

        var profile = userProfile ??
            Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        if (string.IsNullOrWhiteSpace(profile))
            return false;
        string fullCommand;
        string fullExecutable;
        string fullProfile;
        try
        {
            fullCommand = Path.GetFullPath(cmdline[0]);
            fullExecutable = Path.GetFullPath(executable);
            fullProfile = Path.GetFullPath(profile);
        }
        catch (Exception error) when (
            error is ArgumentException or NotSupportedException or PathTooLongException)
        {
            return false;
        }
        if (!Path.IsPathFullyQualified(cmdline[0]) ||
            !string.Equals(fullCommand, fullExecutable, StringComparison.Ordinal))
            return false;

        var roslynDirectory = Directory.GetParent(fullExecutable);
        var extensionDirectory = roslynDirectory?.Parent;
        var extensionsDirectory = extensionDirectory?.Parent;
        var vscodeDirectory = extensionsDirectory?.Parent;
        if (roslynDirectory?.Name != ".roslyn" ||
            extensionDirectory is null ||
            !extensionDirectory.Name.StartsWith(
                "ms-dotnettools.csharp-", StringComparison.Ordinal) ||
            !(extensionDirectory.Name.EndsWith("-linux-x64", StringComparison.Ordinal) ||
              extensionDirectory.Name.EndsWith("-linux-arm64", StringComparison.Ordinal)) ||
            extensionsDirectory?.Name != "extensions" ||
            vscodeDirectory is null ||
            vscodeDirectory.Name is not (
                ".vscode" or ".vscode-insiders" or
                ".vscode-server" or ".vscode-server-insiders") ||
            !string.Equals(vscodeDirectory.Parent?.FullName, fullProfile, StringComparison.Ordinal))
            return false;

        var sessionIndex = Array.IndexOf(cmdline, "--sessionId");
        if (sessionIndex < 0 || sessionIndex != Array.LastIndexOf(cmdline, "--sessionId") ||
            sessionIndex + 1 >= cmdline.Length ||
            string.IsNullOrWhiteSpace(cmdline[sessionIndex + 1]) ||
            cmdline[sessionIndex + 1].StartsWith("-", StringComparison.Ordinal))
            return false;
        var pipeArguments = cmdline.Where(argument =>
            argument.StartsWith("--pipe=", StringComparison.Ordinal)).ToArray();
        return pipeArguments is [var pipeArgument] &&
               pipeArgument.Length > "--pipe=".Length;
    }

    internal static HashSet<int> GetVerifiedLauncherAncestors(
        string procRoot, int selfPid, string currentUser)
    {
        var ancestors = new HashSet<int>();
        var cursor = selfPid;
        for (var depth = 0; depth < 8 && cursor > 1; depth++)
        {
            var currentDir = Path.Combine(procRoot,
                cursor.ToString(System.Globalization.CultureInfo.InvariantCulture));
            if (!TryReadParentPid(currentDir, out var parentPid) ||
                parentPid <= 1 || !ancestors.Add(parentPid))
                break;
            var parentDir = Path.Combine(procRoot,
                parentPid.ToString(System.Globalization.CultureInfo.InvariantCulture));
            if (!IsVerifiedLauncherProcess(parentDir, currentUser))
            {
                ancestors.Remove(parentPid);
                break;
            }
            cursor = parentPid;
        }
        return ancestors;
    }

    private static bool TryReadParentPid(string processDirectory, out int parentPid)
    {
        parentPid = 0;
        try
        {
            var line = File.ReadLines(Path.Combine(processDirectory, "status"))
                .FirstOrDefault(item => item.StartsWith("PPid:", StringComparison.Ordinal));
            var parts = line?.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);
            return parts is { Length: >= 2 } && int.TryParse(parts[1], out parentPid);
        }
        catch (IOException)
        {
            return false;
        }
        catch (UnauthorizedAccessException)
        {
            return false;
        }
    }

    private static bool IsVerifiedLauncherProcess(string processDirectory, string currentUser)
    {
        try
        {
            var status = File.ReadAllLines(Path.Combine(processDirectory, "status"));
            var user = status.FirstOrDefault(line => line.StartsWith("Uid:", StringComparison.Ordinal));
            var userIds = user?.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)
                .Skip(1).ToArray();
            if (userIds is null || userIds.Length == 0 ||
                !userIds[0].Equals(currentUser, StringComparison.Ordinal))
                return false;
            var comm = File.ReadAllText(Path.Combine(processDirectory, "comm")).Trim();
            if (comm is "vsdbg" or "vsdbg-ui")
                return true;
            if (!comm.Equals("dotnet", StringComparison.OrdinalIgnoreCase))
                return false;
            var cmdlinePath = Path.Combine(processDirectory, "cmdline");
            if (!File.Exists(cmdlinePath))
                return false;
            var args = System.Text.Encoding.UTF8.GetString(File.ReadAllBytes(cmdlinePath))
                .Split('\0', StringSplitOptions.RemoveEmptyEntries);
            return args.Length >= 2 &&
                   Path.GetFileName(args[0]).Equals("dotnet", StringComparison.OrdinalIgnoreCase) &&
                   args.Skip(1).Any(arg => arg is "run" or "watch");
        }
        catch (IOException)
        {
            return false;
        }
        catch (UnauthorizedAccessException)
        {
            return false;
        }
    }

    internal static bool IsDotnetBuildOrIdeToolProcess(
        string? command, string[]? cmdline, string fullRoot)
    {
        if (!string.Equals(command, "dotnet", StringComparison.OrdinalIgnoreCase) ||
            cmdline is not { Length: >= 2 } ||
            !Path.GetFileName(cmdline[0]).Equals("dotnet", StringComparison.OrdinalIgnoreCase))
            return false;
        if (cmdline.Any(argument =>
                string.Equals(argument, "dev-loopback", StringComparison.Ordinal) ||
                (argument.Contains(fullRoot, StringComparison.Ordinal) &&
                 argument.EndsWith(".dll", StringComparison.OrdinalIgnoreCase))))
            return false;
        var first = cmdline[1];
        if (first is "build" or "msbuild" or "restore" or "clean" or "pack" or "publish" or
            "nuget" or "tool" or "format" or "workload" or "sdk" or "--info" or
            "--version" or "--list-sdks" or "--list-runtimes")
            return true;
        if (first.Contains(fullRoot, StringComparison.Ordinal))
            return false;
        return Path.GetFileName(first) is "MSBuild.dll" or "VBCSCompiler.dll" or "csc.dll" or
            "fsc.dll" or "Microsoft.CodeAnalysis.LanguageServer.dll" or "rzls.dll" or
            "vstest.console.dll" or "testhost.dll";
    }

    internal static bool IsUnrelatedNonDumpableDaemon(
        string? command, string[]? cmdline, string fullRoot)
    {
        if (string.IsNullOrWhiteSpace(command) ||
            command.Equals("dotnet", StringComparison.OrdinalIgnoreCase))
            return false;
        if (cmdline is null || cmdline.Length == 0)
            return true;
        foreach (var argument in cmdline)
        {
            if (argument.Contains(fullRoot, StringComparison.Ordinal) ||
                argument.Contains("dev.sqlite", StringComparison.Ordinal) ||
                Path.GetFileName(argument).Equals("dotnet", StringComparison.OrdinalIgnoreCase))
                return false;
        }
        return true;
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

    private static void ValidateSafeRootPath(string root)
    {
        for (var current = new DirectoryInfo(Path.GetFullPath(root));
             current is not null;
             current = current.Parent)
        {
            if (current.LinkTarget is not null)
                throw new InvalidOperationException(
                    "dev-loopback checkout path components cannot be symbolic links.");
        }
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
            if (requirePrivate)
            {
                var info = RunLinuxCommand("stat", "-c", "%F|%u", "--", path).Split('|');
                if (info.Length != 2 || info[0] != "directory" ||
                    !int.TryParse(info[1], out var owner) || owner != ReadLinuxUserId())
                    throw new InvalidOperationException(
                        "dev-loopback data directories must be owned by the current user.");
                var fsType = RunLinuxCommand("stat", "-f", "-c", "%T", "--", path);
                if (!IsSupportedLocalFilesystemType(fsType))
                    throw new InvalidOperationException(
                        "dev-loopback requires a local Linux/WSL filesystem, not a shared or mounted filesystem.");
            }
        }
    }

    internal static bool IsSupportedLocalFilesystemType(string? fsType) =>
        fsType is "ext2/ext3" or "ext4" or "xfs" or "btrfs" or "tmpfs" or
            "overlayfs" or "zfs" or "f2fs" or "ramfs";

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

    private static void RequireUntracked(string root, string relativePath)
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
        process.StartInfo.ArgumentList.Add("ls-files");
        process.StartInfo.ArgumentList.Add("--error-unmatch");
        process.StartInfo.ArgumentList.Add("--");
        process.StartInfo.ArgumentList.Add(relativePath);
        if (!process.Start())
            throw new InvalidOperationException("Could not verify the dev-loopback database tracking state.");
        process.WaitForExit();
        if (process.ExitCode == 0)
            throw new InvalidOperationException("dev-loopback database must be untracked.");
        if (process.ExitCode != 1)
            throw new InvalidOperationException("Could not verify the dev-loopback database tracking state.");
    }

    internal static FileStream AcquireStoreLease(string dataDirectory)
    {
        var path = Path.Combine(dataDirectory, "dev.sqlite.lease");
        if (new FileInfo(path).LinkTarget is not null)
            throw new InvalidOperationException("dev-loopback store files must be regular non-linked files.");
        try
        {
            if (File.Exists(path))
            {
                ValidatePrivateSingleLinkFile(path);
                var expected = OperatingSystem.IsWindows()
                    ? default
                    : ReadLinuxFileIdentity(path);
                var existingLease = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None);
                try
                {
                    ValidatePrivateSingleLinkFile(path);
                    if (!OperatingSystem.IsWindows())
                    {
                        var observed = ReadLinuxFileIdentity(path);
                        if (observed.Device != expected.Device || observed.Inode != expected.Inode)
                            throw new InvalidOperationException(
                                "The dev-loopback store lease file changed while acquiring custody.");
                    }
                    return existingLease;
                }
                catch
                {
                    existingLease.Dispose();
                    throw;
                }
            }
            var lease = new FileStream(path, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None);
            try
            {
                if (!OperatingSystem.IsWindows())
                    File.SetUnixFileMode(path, UnixFileMode.UserRead | UnixFileMode.UserWrite);
                ValidatePrivateSingleLinkFile(path);
                return lease;
            }
            catch
            {
                lease.Dispose();
                throw;
            }
        }
        catch (IOException)
        {
            throw new InvalidOperationException("Another dev-loopback host owns the store lease.");
        }
    }

    private static void ValidatePrivateSingleLinkFile(string path)
    {
        var file = new FileInfo(path);
        if (file.LinkTarget is not null || !file.Exists)
            throw new InvalidOperationException("dev-loopback store files must be regular non-linked files.");
        if (OperatingSystem.IsWindows())
            return;
        var identity = ReadLinuxFileIdentity(path);
        if (identity.LinkCount != 1 || identity.UserId != ReadLinuxUserId() ||
            (File.GetUnixFileMode(path) & SharedAccess) != 0)
            throw new InvalidOperationException(
                "dev-loopback store files must be private, single-link files owned by the current user.");
    }

    private static (int LinkCount, int UserId, ulong Device, ulong Inode, string ChangedAt)
        ReadLinuxFileIdentity(string path)
    {
        var output = RunLinuxCommand("stat", "-c", "%F|%h|%u|%d|%i|%z", "--", path);
        var parts = output.Split('|');
        if (parts.Length != 6 || parts[0] is not ("regular file" or "regular empty file") ||
            !int.TryParse(parts[1], out var links) || !int.TryParse(parts[2], out var userId) ||
            !ulong.TryParse(parts[3], out var device) || !ulong.TryParse(parts[4], out var inode) ||
            string.IsNullOrWhiteSpace(parts[5]))
            throw new InvalidOperationException("Cannot verify dev-loopback store file identity.");
        return (links, userId, device, inode, parts[5]);
    }

    private static int ReadLinuxUserId()
    {
        if (!int.TryParse(RunLinuxCommand("id", "-u"), out var userId))
            throw new InvalidOperationException("Cannot verify the dev-loopback host user.");
        return userId;
    }

    private static string RunLinuxCommand(string executable, params string[] arguments)
    {
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = executable,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            }
        };
        foreach (var argument in arguments)
            process.StartInfo.ArgumentList.Add(argument);
        if (!process.Start())
            throw new InvalidOperationException("Cannot inspect dev-loopback file ownership.");
        var output = process.StandardOutput.ReadToEnd();
        process.WaitForExit();
        if (process.ExitCode != 0)
            throw new InvalidOperationException("Cannot inspect dev-loopback file ownership.");
        return output.Trim();
    }

    private static bool IsContainer() =>
        string.Equals(Environment.GetEnvironmentVariable("DOTNET_RUNNING_IN_CONTAINER"), "true",
            StringComparison.OrdinalIgnoreCase) ||
        !string.IsNullOrEmpty(Environment.GetEnvironmentVariable("KUBERNETES_SERVICE_HOST")) ||
        File.Exists("/.dockerenv") || File.Exists("/run/.containerenv");

    public void Dispose()
    {
        _certificate.Dispose();
        _storeLease?.Dispose();
    }
}
