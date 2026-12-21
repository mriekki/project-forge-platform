using System;
using System.Net;
using System.Security.Claims;
using System.Threading.RateLimiting;
using Microsoft.AspNetCore.Antiforgery;
using Microsoft.AspNetCore.DataProtection;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Authentication.OpenIdConnect;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.RateLimiting;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Microsoft.IdentityModel.Tokens;
using Microsoft.Data.Sqlite;
using ProjectForge.Transport;

namespace ProjectForge.Auth.Runtime;

/// <summary>
/// A separate per-Project account/session implementation. Does NOT query the
/// Household Registry in interactive sign-in; Registry membership is not an
/// automatic Project account grant.
/// </summary>
public static class ProjectForgeAuthRuntimeExtensions
{
    public const string GoogleScheme = "PF-Google";
    public const string ExternalScheme = "PF-External";
    public const string CookieName = "__Host-pf-project-session";
    private const string InviteStateKey = "pf-invite-token";
    private const string LocalAdminStateKey = "pf-local-admin-attempt";
    private sealed record LocalKeyAdmission(DateTimeOffset ExpiresAt);
    private sealed record LocalCaptureAdmission;
    private sealed record RemoteKeyAdmission(DateTimeOffset ExpiresAt);
    private sealed record RemoteCaptureAdmission;
    private sealed record RemoteLifecycleAdmission(ProjectAuthRemoteLifecycle Lease, bool Capture);
    public const string CallbackPath = "/signin-pf-google";

    // A Docker secret may be mounted as a file rather than placed in an
    // environment variable (which would be visible in container inspection).
    // Never silently choose between two credentials for the same setting.
    private static string? ReadProtectedSecret(IConfiguration configuration, string key)
    {
        var inline = configuration[key];
        var secretPath = configuration[key + "File"];
        if (!string.IsNullOrWhiteSpace(inline) && !string.IsNullOrWhiteSpace(secretPath))
            throw new InvalidOperationException(
                "A provider credential cannot be configured both inline and through a secret file.");
        if (string.IsNullOrWhiteSpace(secretPath))
            return inline;
        if (!Path.IsPathFullyQualified(secretPath))
            throw new InvalidOperationException(
                "Provider secret file must have an absolute protected path.");
        var file = new FileInfo(secretPath);
        if (!file.Exists || file.LinkTarget is not null || file.Length < 12 || file.Length > 8192)
            throw new InvalidOperationException(
                "Provider secret file is missing, linked, or outside supported size bounds.");
        var value = File.ReadAllText(file.FullName).TrimEnd('\r', '\n');
        if (value.Length < 12 || value.Length > 8192 ||
            value.Contains('\r') || value.Contains('\n'))
            throw new InvalidOperationException(
                "Provider secret file must contain exactly one non-empty credential.");
        return value;
    }

    // Generated local-only application entrypoints must choose this
    // explicitly, independently of the presence of environment settings.
    // Loss of both settings must never fall through to legacy creation.
    public static IServiceCollection AddProjectForgeLocalProjectAuth(
        this IServiceCollection services, IConfiguration configuration) =>
        AddLocalProjectAuth(services, configuration, null);

    public static IServiceCollection AddProjectForgeLocalProjectAuth(
        this IServiceCollection services, IConfiguration configuration,
        ProjectInvitationParticipant participant)
    {
        ArgumentNullException.ThrowIfNull(participant);
        return AddLocalProjectAuth(services, configuration, participant);
    }

    public static IServiceCollection AddProjectForgeLocalProjectAuthWithApplicationPolicy(
        this IServiceCollection services, IConfiguration configuration, ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        return AddLocalProjectAuth(services, configuration, null, policy);
    }

    /// <summary>Register only the protected local first-administrator capture host.</summary>
    public static IServiceCollection AddProjectForgeLocalAuthCapture(
        this IServiceCollection services, IConfiguration configuration, ProjectAuthLocalLifecycle lease)
    {
        ArgumentNullException.ThrowIfNull(lease);
        lease.ValidateCaptureRegistration(configuration);
        AddProjectAuth(services, configuration, null, captureOnly: true);
        services.AddSingleton(new LocalCaptureAdmission());
        services.AddSingleton(new ProjectAuthLocalAdministrator(configuration));
        return services;
    }

    public static IServiceCollection AddProjectForgeRemoteAuthCapture(
        this IServiceCollection services, IConfiguration configuration, ProjectAuthRemoteLifecycle lease)
    {
        ArgumentNullException.ThrowIfNull(lease);
        lease.Register(configuration, capture: true, policy: null);
        var scope = ProjectAuthRemoteScope.FromConfiguration(configuration);
        AddProjectAuth(services, configuration, null, captureOnly: true, remoteScope: scope);
        services.AddSingleton(new RemoteLifecycleAdmission(lease, true));
        services.AddSingleton(new RemoteCaptureAdmission());
        services.AddSingleton(new ProjectAuthRemoteAdministrator(configuration));
        return services;
    }

    public static IServiceCollection AddProjectForgeRemoteProjectAuthWithApplicationPolicy(
        this IServiceCollection services, IConfiguration configuration,
        ProjectAuthApplicationPolicy policy, ProjectAuthRemoteLifecycle lease)
    {
        ArgumentNullException.ThrowIfNull(policy);
        ArgumentNullException.ThrowIfNull(lease);
        lease.Register(configuration, capture: false, policy: policy);
        var scope = ProjectAuthRemoteScope.FromConfiguration(configuration);
        AddProjectAuth(services, configuration, null, policy, remoteScope: scope, recovered: lease.RecoveredAdmission);
        services.AddSingleton(new RemoteLifecycleAdmission(lease, false));
        return services;
    }

    private static IServiceCollection AddLocalProjectAuth(
        IServiceCollection services, IConfiguration configuration,
        ProjectInvitationParticipant? participant, ProjectAuthApplicationPolicy? policy = null)
    {
        if (string.IsNullOrWhiteSpace(configuration["ProjectForge:Authentication:LocalStoreId"]) ||
            string.IsNullOrWhiteSpace(configuration["ProjectForge:Authentication:LocalKeyRingProofFile"]) ||
            configuration["ProjectForge:Authentication:LocalKeyRingProof"] is not null)
            throw new InvalidOperationException("Local Auth requires exact store identity and independent proof file.");
        return AddProjectAuth(services, configuration, participant, policy);
    }

    public static IServiceCollection AddProjectForgeProjectAuth(
        this IServiceCollection services, IConfiguration configuration) =>
        AddProjectAuth(services, configuration, null);

    public static IServiceCollection AddProjectForgeProjectAuth(
        this IServiceCollection services, IConfiguration configuration,
        ProjectInvitationParticipant participant)
    {
        ArgumentNullException.ThrowIfNull(participant);
        return AddProjectAuth(services, configuration, participant);
    }

    public static IServiceCollection AddProjectForgeProjectAuthWithApplicationPolicy(
        this IServiceCollection services, IConfiguration configuration, ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(policy);
        return AddProjectAuth(services, configuration, null, policy);
    }

    private static IServiceCollection AddProjectAuth(
        IServiceCollection services, IConfiguration configuration,
        ProjectInvitationParticipant? participant, ProjectAuthApplicationPolicy? policy = null,
        bool captureOnly = false, ProjectAuthRemoteScope? remoteScope = null,
        ProjectAuthRecoveredAdmission? recovered = null)
    {
        var path = configuration["ProjectForge:Authentication:DbPath"];
        var clientId = configuration["ProjectForge:Authentication:Google:ClientId"];
        var clientSecret = ReadProtectedSecret(configuration, "ProjectForge:Authentication:Google:ClientSecret");
        var originText = configuration["ProjectForge:Authentication:PublicOrigin"];
        var proxyText = configuration["ProjectForge:Authentication:TrustedProxyIp"];
        if (string.IsNullOrWhiteSpace(path) ||
            string.IsNullOrWhiteSpace(clientId) ||
            string.IsNullOrWhiteSpace(clientSecret))
            throw new InvalidOperationException(
                "Exact Project-owned SQLite path, OIDC credentials and reviewed public origin/proxy are required.");
        if (!Uri.TryCreate(originText, UriKind.Absolute, out var origin))
            throw new InvalidOperationException(
                "Exact Project-owned SQLite path, OIDC credentials and reviewed public origin/proxy are required.");
        if (origin.Scheme != Uri.UriSchemeHttps || origin.AbsolutePath != "/" ||
            !string.IsNullOrEmpty(origin.Query) || !string.IsNullOrEmpty(origin.Fragment) ||
            !string.IsNullOrEmpty(origin.UserInfo))
            throw new InvalidOperationException(
                "Exact Project-owned SQLite path, OIDC credentials and reviewed public origin/proxy are required.");
        var proxyParsed = IPAddress.TryParse(proxyText, out var peer);
        if (!proxyParsed || peer is null)
            throw new InvalidOperationException(
                "Exact Project-owned SQLite path, OIDC credentials and reviewed public origin/proxy are required.");
        if (IPAddress.IsLoopback(peer) || peer.Equals(IPAddress.Any) || peer.Equals(IPAddress.IPv6Any))
            throw new InvalidOperationException(
                "Exact Project-owned SQLite path, OIDC credentials and reviewed public origin/proxy are required.");
        // Once an operator has installed an Auth DB recovery marker, absence
        // of the opt-in flag cannot silently resume the legacy writer. The
        // protected mode performs NO application DB initialization at startup.
        if ((configuration[ProjectAuthIsolatedRecoveryCommand.ServingSelectionKey] is not null) != (recovered is not null) ||
            (recovered is not null && (remoteScope is null || captureOnly || policy is null ||
                configuration.GetSection(ProjectAuthRecoveryAdmission.Prefix.TrimEnd(':')).GetChildren().Any())))
            throw new InvalidOperationException("Explicit recovered lifetime registration required.");
        var recovery = recovered is null ? ProjectAuthRecoveryAdmission.FromConfiguration(configuration, path) : null;
        recovered?.VerifyReadOnly();
        var localId = configuration["ProjectForge:Authentication:LocalStoreId"];
        var localProof = configuration["ProjectForge:Authentication:LocalKeyRingProof"];
        var proofFile = configuration["ProjectForge:Authentication:LocalKeyRingProofFile"];
        var passkeysEnabled = configuration.GetValue<bool>("ProjectForge:Authentication:Passkeys:Enabled");
        var remote = remoteScope is not null;
        if (ProjectAuthRemoteScope.IsSelected(configuration) != remote)
            throw new InvalidOperationException("Use the explicit remote Auth lifecycle registration.");
        if (remoteScope is not null &&
            (ProjectAuthRemoteScope.FromConfiguration(configuration) != remoteScope ||
            originText != remoteScope.PublicOrigin ||
            localId is not null || localProof is not null || proofFile is not null ||
            recovery is not null || passkeysEnabled ||
            (!captureOnly && policy is null) || (captureOnly && policy is not null)))
            throw new InvalidOperationException("Exact remote Auth scope and protected persistence are required.");
        var local = localId is not null || localProof is not null || proofFile is not null;
        if (proofFile is not null)
        {
            if (localProof is not null)
                throw new InvalidOperationException("Select exactly one local keyring proof source.");
            localProof = ProjectAuthLocalKeyRing.ReadProofFile(proofFile);
        }
        // Candidate local mode never takes precedence over protected recovery,
        // never enables unqualified passkeys, and cannot infer fresh setup.
        if (local && (recovery is not null || string.IsNullOrWhiteSpace(localId) ||
            string.IsNullOrWhiteSpace(localProof) ||
            configuration.GetValue<bool>("ProjectForge:Authentication:Passkeys:Enabled")))
            throw new InvalidOperationException("Incomplete or incompatible local Auth persistence selection.");
        if (local)
        {
            ProjectAuthLocalKeyRing.RequireLocalIdentity(localId!, origin);
            if (!captureOnly) ProjectAuthLocalAdministrator.VerifyNormalRegistration(configuration, policy);
        }
        var remoteProofFile = configuration["ProjectForge:Authentication:Remote:ProofFile"];
        var remoteProof = remote
            ? ProjectAuthLocalKeyRing.ReadProofFile(remoteProofFile
                ?? throw new InvalidOperationException("Remote Auth requires its independent proof file."))
            : null;
        if (remote && !captureOnly && recovered is null)
            ProjectAuthRemoteAdministrator.VerifyEnrolledSetup(configuration,
                policy ?? throw new InvalidOperationException("Remote Auth serving requires its enrolled policy."));
        if (policy is not null && recovery is null && passkeysEnabled)
            throw new InvalidOperationException("Passkeys are not supported on application-policy enrolled stores.");
        ProjectAuthStore store;
        if (recovery is not null)
        {
            store = new ProjectAuthStore(path, recovery);
            services.AddSingleton(recovery);
        }
        else if (remote)
        {
            store = captureOnly
                ? ProjectAuthStore.OpenRemoteStore(path, remoteScope!)
                : ProjectAuthStore.OpenRemoteWithApplicationPolicy(path, remoteScope!, policy!, recovered);
        }
        else if (policy is not null)
        {
            store = ProjectAuthStore.OpenWithApplicationPolicy(path, policy, localId);
        }
        else if (local)
        {
            store = ProjectAuthStore.OpenLocalStore(path, localId!, allowProtectedLocal: captureOnly);
            store.ValidateServingPolicy();
        }
        else
        {
            store = new ProjectAuthStore(path);
            store.Initialize();
        }
        var redemptionParticipant = policy?.Redeem ?? participant;
        services.AddSingleton(store);

        var keysPath = configuration["ProjectForge:Authentication:DataProtectionKeysPath"];
        if (string.IsNullOrWhiteSpace(keysPath) || !Path.IsPathFullyQualified(keysPath))
            throw new InvalidOperationException(
                "A persistent private per-Project OIDC key directory is required.");
        // A configured key directory must never silently redirect the OIDC
        // correlation/state key ring through a symlink. In particular,
        // chmod on a symlink target can change an unrelated directory.
        var keysDirectory = new DirectoryInfo(keysPath);
        if (keysDirectory.LinkTarget is not null)
            throw new InvalidOperationException(
                "The per-Project OIDC key directory cannot be a symbolic link.");
        if (local)
            services.AddSingleton(new LocalKeyAdmission(
                ProjectAuthLocalKeyRing.VerifyExistingUntil(keysPath, localId!, origin, localProof!)));
        if (remote)
            services.AddSingleton(new RemoteKeyAdmission(
                ProjectAuthRemoteKeyRing.VerifyExistingUntil(keysPath, remoteScope!, remoteProof!)));
        if (recovery is not null && !keysDirectory.Exists)
            throw new InvalidOperationException(
                "A protected recovery must not initialize a missing OIDC keyring.");
        if (!local && !remote && recovery is null)
            Directory.CreateDirectory(keysPath);
        keysDirectory.Refresh();
        if (keysDirectory.LinkTarget is not null || !keysDirectory.Exists)
            throw new InvalidOperationException(
                "The per-Project OIDC key directory is missing or linked.");
        // Existing recovery key material must never be created/chmod-ed just
        // because a hold-only process is started. B separately proves exact
        // keyring material and mount identities before any recovery lifecycle.
        if (!local && !remote && recovery is null && !OperatingSystem.IsWindows())
            File.SetUnixFileMode(keysPath,
                UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        var dataProtection = services.AddDataProtection()
            .PersistKeysToFileSystem(new DirectoryInfo(keysPath))
            .SetApplicationName(ProjectAuthLocalKeyRing.ApplicationName(origin));
        // Local key changes require explicit offline maintenance and a new
        // verified proof. Production automatic key behavior is unchanged.
        if (local || remote)
            dataProtection.DisableAutomaticKeyGeneration();

        // Resend is explicitly Project-scoped. Household infrastructure may
        // provide a verified sending domain, but never a shared API secret.
        var resendKey = ReadProtectedSecret(configuration, "ProjectForge:Authentication:Resend:ApiKey");
        var resendFrom = configuration["ProjectForge:Authentication:Resend:From"];
        if (string.IsNullOrWhiteSpace(resendKey) != string.IsNullOrWhiteSpace(resendFrom))
            throw new InvalidOperationException(
                "Per-Project Resend credential and verified sender address must be configured together.");
        if (!string.IsNullOrWhiteSpace(resendKey))
        {
            services.AddSingleton<IProjectInvitationDelivery>(
                new ResendProjectInvitationDelivery(
                    new HttpClient(new HttpClientHandler { AllowAutoRedirect = false }),
                    resendKey, resendFrom!, origin.GetLeftPart(UriPartial.Authority)));
        }

        services.AddAntiforgery(options =>
        {
            options.HeaderName = "X-PF-CSRF";
            options.Cookie.Name = "__Host-pf-project-csrf";
            options.Cookie.Path = "/";
            options.Cookie.SecurePolicy = CookieSecurePolicy.Always;
            options.Cookie.SameSite = SameSiteMode.Strict;
            options.Cookie.HttpOnly = true;
        });
        services.AddRateLimiter(options =>
        {
            options.RejectionStatusCode = StatusCodes.Status429TooManyRequests;
            options.AddPolicy("project-passkey-ceremonies", http =>
                RateLimitPartition.GetFixedWindowLimiter(
                    http.Connection.RemoteIpAddress?.ToString() ?? "unknown",
                    _ => new FixedWindowRateLimiterOptions
                    {
                        PermitLimit = 12,
                        Window = TimeSpan.FromMinutes(5),
                        AutoReplenishment = true,
                        QueueLimit = 0
                    }));
            options.GlobalLimiter = PartitionedRateLimiter.Create<HttpContext, string>(
                http => RateLimitPartition.GetFixedWindowLimiter(
                    http.Connection.RemoteIpAddress?.ToString() ?? "unknown",
                    _ => new FixedWindowRateLimiterOptions
                    {
                        PermitLimit = 60,
                        Window = TimeSpan.FromMinutes(1),
                        AutoReplenishment = true,
                        QueueLimit = 0
                    }));
        });
        // Do not replace a consuming Project's default authentication scheme.
        // The short-lived external cookie scheme is never used for persistent
        // Project authorization; OIDC ticket handling creates an opaque
        // server-authoritative session cookie and calls HandleResponse().
        services.AddAuthentication()
            .AddCookie(ExternalScheme, options =>
            {
                options.Cookie.Name = "__Host-pf-external";
                options.Cookie.SecurePolicy = CookieSecurePolicy.Always;
                options.Cookie.HttpOnly = true;
                options.Cookie.SameSite = SameSiteMode.Lax;
                options.ExpireTimeSpan = TimeSpan.FromMinutes(10);
                options.SlidingExpiration = false;
            })
            .AddOpenIdConnect(GoogleScheme, options =>
            {
                options.SignInScheme = ExternalScheme;
                options.Authority = "https://accounts.google.com";
                options.ClientId = clientId;
                options.ClientSecret = clientSecret;
                options.ResponseType = "code";
                options.UsePkce = true;
                options.SaveTokens = false;
                options.MapInboundClaims = false;
                options.GetClaimsFromUserInfoEndpoint = false;
                options.CallbackPath = CallbackPath;
                options.Scope.Clear();
                options.Scope.Add("openid");
                options.Scope.Add("email");
                options.TokenValidationParameters = new TokenValidationParameters
                {
                    ValidateIssuer = true,
                    ValidIssuer = "https://accounts.google.com",
                    ValidateAudience = true,
                    ValidAudience = clientId,
                    ValidateIssuerSigningKey = true,
                    NameClaimType = "email"
                };
                options.Events = new OpenIdConnectEvents
                {
                    OnMessageReceived = context =>
                    {
                        if (!TrustedOrigin(context.HttpContext, origin))
                            context.Fail("Public origin is not trusted.");
                        return Task.CompletedTask;
                    },
                    OnTokenValidated = context =>
                    {
                        var issuer = context.SecurityToken?.Issuer;
                        var subject = ExactlyOne(context.Principal, "sub");
                        var email = ExactlyOne(context.Principal, "email");
                        var verified = ExactlyOne(context.Principal, "email_verified");
                        if (issuer != "https://accounts.google.com" ||
                            string.IsNullOrWhiteSpace(subject) ||
                            subject.Length > 512 ||
                            string.IsNullOrWhiteSpace(email) ||
                            !string.Equals(verified, "true", StringComparison.OrdinalIgnoreCase) ||
                            context.Principal?.Identity is not ClaimsIdentity identity)
                        {
                            context.Fail("Verified Google claims required.");
                            return Task.CompletedTask;
                        }
                        identity.AddClaim(new Claim("pf_verified_google_issuer", issuer));
                        return Task.CompletedTask;
                    },
                    OnTicketReceived = context =>
                    {
                        var store = context.HttpContext.RequestServices
                            .GetRequiredService<ProjectAuthStore>();
                        var claims = context.Principal;
                        var issuer = ExactlyOne(claims, "pf_verified_google_issuer");
                        var subject = ExactlyOne(claims, "sub");
                        var email = ExactlyOne(claims, "email");
                        var verified = ExactlyOne(claims, "email_verified");
                        if (!TrustedOrigin(context.HttpContext, origin) ||
                            issuer != "https://accounts.google.com" ||
                            string.IsNullOrWhiteSpace(subject) ||
                            string.IsNullOrWhiteSpace(email) ||
                            !string.Equals(verified, "true", StringComparison.OrdinalIgnoreCase))
                        {
                            context.HandleResponse();
                            context.Response.Redirect("/?auth=unavailable");
                            return Task.CompletedTask;
                        }
                        var google = new VerifiedGoogleIdentity(
                            issuer, subject, email, EmailVerified: true);
                        var time = DateTimeOffset.UtcNow;
                        if (context.Properties?.Items.TryGetValue(LocalAdminStateKey, out var attempt) == true)
                        {
                            // Only the trusted validated Google callback gets here.
                            // Never create an account, redeem an invite, or issue a
                            // session cookie on the one-shot local capture branch.
                            var services = context.HttpContext.RequestServices;
                            var localAdmin = services.GetService<ProjectAuthLocalAdministrator>();
                            var remoteAdmin = services.GetService<ProjectAuthRemoteAdministrator>();
                            var captured = false;
                            if (attempt is not null && (localAdmin is not null || remoteAdmin is not null))
                            {
                                try
                                {
                                    captured = localAdmin is not null
                                        ? localAdmin.CaptureVerifiedIdentity(attempt, google, time)
                                        : remoteAdmin!.CaptureVerifiedIdentity(attempt, google, time);
                                }
                                catch (Exception ex) when (ex is IOException or InvalidOperationException
                                    or UnauthorizedAccessException or System.Text.Json.JsonException
                                    or Microsoft.Data.Sqlite.SqliteException)
                                {
                                    LogAdmissionFailure(context.HttpContext);
                                }
                            }
                            context.HandleResponse();
                            context.Response.Redirect(captured
                                ? "/local-admin"
                                : captureOnly ? "/local-admin" : "/?auth=unavailable");
                            return Task.CompletedTask;
                        }
                        if (context.HttpContext.RequestServices.GetService<LocalCaptureAdmission>() is not null ||
                            context.HttpContext.RequestServices.GetService<RemoteCaptureAdmission>() is not null)
                        {
                            context.HandleResponse();
                            context.Response.Redirect(captureOnly ? "/local-admin" : "/?auth=unavailable");
                            return Task.CompletedTask;
                        }
                        string? invitation = null;
                        context.Properties?.Items.TryGetValue(InviteStateKey, out invitation);
                        ProjectAuthResult result;
                        try
                        {
                            result = string.IsNullOrWhiteSpace(invitation)
                                ? store.SignIn(google, time)
                                : redemptionParticipant is null
                                    ? store.RedeemInvitation(google, invitation, time)
                                    : store.RedeemInvitation(google, invitation, time, redemptionParticipant);
                        }
                        catch (ProjectAuthPolicyEnrollmentException)
                        {
                            LogAdmissionFailure(context.HttpContext);
                            context.HandleResponse();
                            context.Response.Redirect("/?auth=unavailable");
                            return Task.CompletedTask;
                        }

                        // Same generic response for no account, bad invitation,
                        // disabled account and other unapproved principals.
                        if (!result.Succeeded || result.Session is null)
                        {
                            context.HandleResponse();
                            context.Response.Redirect("/?auth=unavailable");
                            return Task.CompletedTask;
                        }
                        // Only the verified Google OIDC callback can create
                        // recent-Google evidence for passkey enrollment/revocation.
                        // Passkey sign-in never creates this step-up authorization.
                        if (context.HttpContext.RequestServices
                            .GetService<ProjectPasskeyWebAuthn>() is not null)
                            store.RecordRecentGoogleSignIn(result.Session.Token, time);
                        context.Response.Cookies.Append(
                            CookieName, result.Session.Token,
                            new CookieOptions
                            {
                                HttpOnly = true, Secure = true,
                                SameSite = SameSiteMode.Lax,
                                Path = "/", Expires = result.Session.ExpiresAt
                            });
                        context.HandleResponse();
                        context.Response.Redirect("/");
                        return Task.CompletedTask;
                    },
                    OnRemoteFailure = context =>
                    {
                        context.HandleResponse();
                        context.Response.Redirect(captureOnly ? "/local-admin" : "/?auth=unavailable");
                        return Task.CompletedTask;
                    },
                    OnRedirectToIdentityProvider = context =>
                    {
                        if (!TrustedOrigin(context.HttpContext, origin))
                        {
                            context.HandleResponse();
                            context.Response.StatusCode = StatusCodes.Status400BadRequest;
                        }
                        return Task.CompletedTask;
                    }
                };
            });

        // Passkeys are a separate, explicit capability. Neither Google-only
        // Projects nor existing Production deployments auto-enable this path.
        if (passkeysEnabled)
        {
            // The hold-only v1 deployment has no B-authorized traffic release
            // or credential recovery yet. Do not mutate passkey schema or
            // inadvertently activate passkey endpoints while it is staged.
            if (recovery is not null)
                throw new InvalidOperationException(
                    "Passkey activation during hold-only recovery is prohibited.");
            var configuredRpId = configuration["ProjectForge:Authentication:Passkeys:RelyingPartyId"];
            if (!string.Equals(configuredRpId, origin.IdnHost, StringComparison.Ordinal))
                throw new InvalidOperationException("Passkeys require the exact Project HTTPS host as RP ID.");
            var name = configuration["ProjectForge:Authentication:Passkeys:DisplayName"];
            var verifier = new ProjectPasskeyWebAuthn(
                origin.GetLeftPart(UriPartial.Authority),
                string.IsNullOrWhiteSpace(name) ? "Project Forge application" : name);
            store.InitializePasskeySchema();
            store.InitializePasskeyStepUpSchema();
            services.AddSingleton(verifier);
        }
        services.AddAuthorization();
        return services;
    }

    public static IApplicationBuilder UseProjectForgeAuthPublicOrigin(
        this IApplicationBuilder app, IConfiguration configuration)
    {
        var expectedText = configuration["ProjectForge:Authentication:PublicOrigin"];
        if (!Uri.TryCreate(expectedText, UriKind.Absolute, out var expected) ||
            expected.Scheme != Uri.UriSchemeHttps)
            throw new InvalidOperationException("Exact configured HTTPS public origin required.");
        var reviewedPeerText = configuration["ProjectForge:Authentication:TrustedProxyIp"];
        if (!IPAddress.TryParse(reviewedPeerText, out var reviewedPeer) ||
            IPAddress.IsLoopback(reviewedPeer) ||
            reviewedPeer.Equals(IPAddress.Any) || reviewedPeer.Equals(IPAddress.IPv6Any))
            throw new InvalidOperationException("An exact reviewed transport peer is required.");
        // Recovery needs this middleware ahead of OIDC, cookies, passkeys and
        // static files. Refuse startup if a caller skipped AddProjectForgeProjectAuth
        // rather than allowing a configuration-only bypass of the hold.
        var recovery = app.ApplicationServices.GetService<ProjectAuthRecoveryAdmission>();
        if (configuration[ProjectAuthRecoveryAdmission.Prefix + "Mode"] is not null &&
            recovery is null)
            throw new InvalidOperationException("Protected Auth recovery gate not registered.");
        var localKeys = app.ApplicationServices.GetService<LocalKeyAdmission>();
        var remoteKeys = app.ApplicationServices.GetService<RemoteKeyAdmission>();
        var remoteSelected = ProjectAuthRemoteScope.IsSelected(configuration);
        var remoteLifecycle = app.ApplicationServices.GetService<RemoteLifecycleAdmission>();
        var capture = app.ApplicationServices.GetService<LocalCaptureAdmission>() is not null ||
            app.ApplicationServices.GetService<RemoteCaptureAdmission>() is not null;
        if ((configuration["ProjectForge:Authentication:LocalStoreId"] is not null ||
            configuration["ProjectForge:Authentication:LocalKeyRingProof"] is not null ||
            configuration["ProjectForge:Authentication:LocalKeyRingProofFile"] is not null) &&
            localKeys is null)
            throw new InvalidOperationException("Local Auth key admission not registered.");
        if (remoteSelected != (remoteLifecycle is not null) ||
            (remoteSelected && (remoteKeys is null || remoteLifecycle!.Capture != capture)))
            throw new InvalidOperationException("Remote Auth lifetime admission not registered.");
        remoteLifecycle?.Lease.RequireConfiguration(configuration);
        // Validate raw Caddy transport and forwarded headers before any
        // auth processing. Never pre-run generic ForwardedHeaders here.
        app.Use(async (context, next) =>
        {
            if (!StrictPublicOriginTransport.TryApply(context, reviewedPeer, expected))
            {
                context.Response.StatusCode = StatusCodes.Status403Forbidden;
                return;
            }
            if (recovery is not null)
            {
                // A coherent external+Auth DB HOLD is evidence of isolation,
                // NOT a traffic permit. B owns a separate independently
                // reviewed release. No OIDC callback, session cookie, CSRF,
                // passkey, health or static response can run in this mode.
                _ = recovery.HasConsistentHold();
                context.Response.Headers.CacheControl = "no-store";
                context.Response.StatusCode = StatusCodes.Status503ServiceUnavailable;
                return;
            }
            if (localKeys is not null && DateTimeOffset.UtcNow >= localKeys.ExpiresAt)
            {
                context.Response.Headers.CacheControl = "no-store";
                context.Response.StatusCode = StatusCodes.Status503ServiceUnavailable;
                return;
            }
            if (remoteLifecycle is not null && !remoteLifecycle.Lease.IsAdmitted(configuration, remoteLifecycle.Capture))
            {
                context.Response.Headers.CacheControl = "no-store";
                context.Response.StatusCode = StatusCodes.Status503ServiceUnavailable;
                return;
            }
            if (remoteKeys is not null && DateTimeOffset.UtcNow >= remoteKeys.ExpiresAt)
            {
                context.Response.Headers.CacheControl = "no-store";
                context.Response.StatusCode = StatusCodes.Status503ServiceUnavailable;
                return;
            }
            if (capture && (context.Request.PathBase.HasValue ||
                context.Request.Path != "/health" && context.Request.Path != "/local-admin" &&
                context.Request.Path != "/api/auth/local-admin" && context.Request.Path != CallbackPath))
            {
                context.Response.StatusCode = StatusCodes.Status404NotFound;
                return;
            }
            // WebAuthn JSON envelopes contain bounded keys and authenticator
            // data, never file uploads. Kestrel's general 30 MiB body limit
            // would allow expensive malformed credential payloads to reach
            // model binding. Restrict *only* passkey POSTs, before reading
            // request bodies; keep other Project API limits unchanged.
            const long passkeyMaxRequestBody = 64 * 1024;
            if (HttpMethods.IsPost(context.Request.Method) &&
                context.Request.Path.StartsWithSegments("/api/auth/passkeys",
                    StringComparison.Ordinal))
            {
                if (context.Request.ContentLength > passkeyMaxRequestBody)
                {
                    context.Response.StatusCode = StatusCodes.Status413PayloadTooLarge;
                    return;
                }
                var sizeFeature = context.Features.Get<IHttpMaxRequestBodySizeFeature>();
                if (sizeFeature is { IsReadOnly: false })
                    sizeFeature.MaxRequestBodySize = passkeyMaxRequestBody;
            }
            context.Response.Headers.CacheControl = "no-store";
            context.Response.Headers["X-Content-Type-Options"] = "nosniff";
            context.Response.Headers["Referrer-Policy"] = "no-referrer";
            context.Response.Headers["Strict-Transport-Security"] = "max-age=31536000";
            await next();
        });
        return app;
    }

    public static IEndpointRouteBuilder MapProjectForgeAuth(
        this IEndpointRouteBuilder endpoints) =>
        MapProjectForgeAuthCore(endpoints, devLoopback: false);

    internal static IEndpointRouteBuilder MapProjectForgeAuthForDevLoopback(
        this IEndpointRouteBuilder endpoints) =>
        MapProjectForgeAuthCore(endpoints, devLoopback: true);

    private static IEndpointRouteBuilder MapProjectForgeAuthCore(
        IEndpointRouteBuilder endpoints, bool devLoopback)
    {
        var capture = endpoints.ServiceProvider.GetService<LocalCaptureAdmission>() is not null ||
            endpoints.ServiceProvider.GetService<RemoteCaptureAdmission>() is not null;
        // Liveness only. The application's strict origin/physical-peer guard
        // runs BEFORE endpoint routing, so even health cannot be reached by
        // a direct/forged host request. Do not use this as restore readiness.
        endpoints.MapGet("/health", (ProjectAuthStore db) =>
            db.IsReadableAndCurrent()
                ? Results.Ok(new { status = "healthy" })
                : Results.StatusCode(StatusCodes.Status503ServiceUnavailable));

        if (!capture && !devLoopback) endpoints.MapGet("/api/auth/google", (HttpContext http) =>
        {
            if (!http.Request.IsHttps) return Results.BadRequest();
            return Results.Challenge(new AuthenticationProperties
            {
                RedirectUri = "/"
            }, [GoogleScheme]);
        });

        // Registered only by the explicit local serving entrypoint. The
        // browser cannot arm or confirm the grant, and no identity is exposed.
        if (endpoints.ServiceProvider.GetService<ProjectAuthLocalAdministrator>() is not null ||
            endpoints.ServiceProvider.GetService<ProjectAuthRemoteAdministrator>() is not null)
        {
            endpoints.MapGet("/local-admin", (HttpContext http, IAntiforgery antiforgery) =>
            {
                var token = System.Net.WebUtility.HtmlEncode(
                    antiforgery.GetAndStoreTokens(http).RequestToken);
                return Results.Content(
                    "<!doctype html><html lang='en'><meta charset='utf-8'><title>Local administrator</title>" +
                    "<h1>Local administrator authorization</h1><p>Arm the one-time challenge in your local terminal. " +
                    "After Google sign-in, confirm the captured identity in that terminal.</p>" +
                    "<form method='post' action='/api/auth/local-admin'>" +
                    "<input type='hidden' name='__RequestVerificationToken' value='" + token + "'>" +
                    "<label>One-time challenge <input type='password' name='challenge' autocomplete='off' maxlength='64' required></label>" +
                    "<button type='submit'>Verify Google identity</button></form></html>",
                    "text/html; charset=utf-8");
            });
            endpoints.MapPost("/api/auth/local-admin", async Task<IResult> (
                HttpContext http, IAntiforgery antiforgery, IServiceProvider services) =>
            {
                if (!http.Request.IsHttps || !await CsrfOk(http, antiforgery) ||
                    !http.Request.HasFormContentType) return Results.BadRequest();
                var form = await http.Request.ReadFormAsync();
                if (form["challenge"].Count != 1) return Results.BadRequest();
                string? attempt;
                try
                {
                    var localAdmin = services.GetService<ProjectAuthLocalAdministrator>();
                    attempt = localAdmin is not null
                        ? localAdmin.Begin(form["challenge"].ToString(), DateTimeOffset.UtcNow)
                        : services.GetRequiredService<ProjectAuthRemoteAdministrator>()
                            .Begin(form["challenge"].ToString(), DateTimeOffset.UtcNow);
                }
                catch (Exception ex) when (ex is IOException or InvalidOperationException
                    or UnauthorizedAccessException or System.Text.Json.JsonException
                    or Microsoft.Data.Sqlite.SqliteException) { return Results.BadRequest(); }
                if (attempt is null) return Results.BadRequest();
                var props = new AuthenticationProperties { RedirectUri = "/local-admin" };
                props.Items[LocalAdminStateKey] = attempt;
                return Results.Challenge(props, [GoogleScheme]);
            });
        }

        if (capture) return endpoints;

        endpoints.MapGet("/api/auth/csrf", (HttpContext http, IAntiforgery antiforgery) =>
        {
            var tokens = antiforgery.GetAndStoreTokens(http);
            return Results.Ok(new { requestToken = tokens.RequestToken });
        });

        // Form POST is an actual browser navigation; invitation token lives
        // inside DataProtection-protected OIDC state rather than a query URL.
        if (!devLoopback) endpoints.MapPost("/api/auth/google/invite", async Task<IResult> (
            HttpContext http, IAntiforgery antiforgery) =>
        {
            if (!await CsrfOk(http, antiforgery) ||
                !http.Request.HasFormContentType)
                return Results.BadRequest();
            var values = await http.Request.ReadFormAsync();
            var token = values["invitationToken"].ToString();
            if (token.Length != 64 ||
                !System.Text.RegularExpressions.Regex.IsMatch(
                    token, "^[0-9a-f]{64}$"))
                return Results.BadRequest();
            var props = new AuthenticationProperties { RedirectUri = "/" };
            props.Items[InviteStateKey] = token;
            return Results.Challenge(props, [GoogleScheme]);
        });

        endpoints.MapGet("/api/auth/me", (HttpContext http, ProjectAuthStore db) =>
        {
            var account = AuthenticatedAccount(http, db);
            return account is null
                ? Results.Unauthorized()
                : Results.Ok(new { accountId = account.Id, isAdministrator = account.IsAdministrator });
        });

        endpoints.MapPost("/api/auth/logout", async Task<IResult> (
            HttpContext http, IAntiforgery antiforgery, ProjectAuthStore db) =>
        {
            if (!await CsrfOk(http, antiforgery)) return Results.BadRequest();
            var token = http.Request.Cookies[CookieName];
            if (token is not null) db.RevokeSession(token, DateTimeOffset.UtcNow);
            http.Response.Cookies.Delete(CookieName, new CookieOptions
            {
                Path = "/", Secure = true, HttpOnly = true, SameSite = SameSiteMode.Lax
            });
            return Results.NoContent();
        });

        endpoints.MapPost("/api/auth/invitations", async Task<IResult> (
            InvitationRequest input, HttpContext http, IAntiforgery antiforgery,
            ProjectAuthStore db) =>
        {
            if (!await CsrfOk(http, antiforgery)) return Results.BadRequest();
            var enrolled = db.HasApplicationPolicy;
            ProjectInvitation invite;
            try
            {
                var now = DateTimeOffset.UtcNow;
                if (enrolled)
                {
                    var token = http.Request.Cookies[CookieName];
                    if (token is null) return Results.StatusCode(StatusCodes.Status403Forbidden);
                    invite = db.CreateInvitationForSession(token, input.RecipientEmail, now);
                }
                else
                {
                    var account = AuthenticatedAccount(http, db);
                    if (account is not { IsAdministrator: true })
                        return Results.StatusCode(StatusCodes.Status403Forbidden);
                    invite = db.CreateInvitation(account.Id, input.RecipientEmail, now);
                }
            }
            catch (ArgumentException) { return Results.BadRequest(); }
            catch (UnauthorizedAccessException) when (enrolled)
            {
                return Results.StatusCode(StatusCodes.Status403Forbidden);
            }
            catch (ProjectAuthPolicyEnrollmentException)
            {
                return ApplicationPolicyUnavailable(http);
            }
            catch (InvalidOperationException ex) when (!enrolled || ex is ProjectInvitationQuotaException)
            {
                return Results.StatusCode(StatusCodes.Status429TooManyRequests);
            }
            catch (Exception ex) when (enrolled && ex is SqliteException or InvalidOperationException or IOException)
            {
                return ApplicationPolicyUnavailable(http);
            }
            try
            {
                var services = http.RequestServices;
                var delivery = enrolled && services.GetRequiredService<IServiceProviderIsService>()
                    .IsService(typeof(IProjectInvitationDelivery))
                    ? services.GetRequiredService<IProjectInvitationDelivery>()
                    : services.GetService<IProjectInvitationDelivery>();
                if (delivery is null)
                    return Results.Ok(new { token = invite.Token, expiresAt = invite.ExpiresAt });
                var delivered = await delivery.SendAsync(
                    enrolled ? input.RecipientEmail.Trim() : input.RecipientEmail,
                    invite.Token, invite.ExpiresAt, http.RequestAborted);
                if (delivered) return Results.NoContent();
                return enrolled ? InvitationDeliveryUnconfirmed(http)
                    : Results.StatusCode(StatusCodes.Status502BadGateway);
            }
            catch (ArgumentException) when (!enrolled) { return Results.BadRequest(); }
            catch (InvalidOperationException) when (!enrolled)
            {
                return Results.StatusCode(StatusCodes.Status429TooManyRequests);
            }
            catch (Exception ex) when (enrolled && (ex is HttpRequestException or IOException
                or ArgumentException or InvalidOperationException or TimeoutException ||
                ex is OperationCanceledException && !http.RequestAborted.IsCancellationRequested))
            {
                return InvitationDeliveryUnconfirmed(http);
            }
        });

        endpoints.MapPost("/api/auth/accounts/{accountId}/disable",
            async Task<IResult> (string accountId, HttpContext http,
                IAntiforgery antiforgery, ProjectAuthStore db) =>
            {
                if (!await CsrfOk(http, antiforgery)) return Results.BadRequest();
                var token = http.Request.Cookies[CookieName];
                if (token is null) return Results.Unauthorized();
                try
                {
                    return db.DisableAccount(token, accountId, DateTimeOffset.UtcNow)
                        ? Results.NoContent() : Results.NotFound();
                }
                // The Project Auth API deliberately has no default ASP.NET
                // authentication scheme: application sessions are validated
                // against SQLite rather than forwarded to cookie auth.
                // Results.Forbid() would throw when no DefaultForbidScheme
                // exists, turning a denied member into an HTTP 500.
                catch (UnauthorizedAccessException)
                {
                    return Results.StatusCode(StatusCodes.Status403Forbidden);
                }
                catch (ProjectAuthPolicyEnrollmentException)
                {
                    return ApplicationPolicyUnavailable(http);
                }
                catch (Exception ex) when (db.HasApplicationPolicy &&
                    ex is SqliteException or InvalidOperationException or IOException)
                {
                    return ApplicationPolicyUnavailable(http);
                }
            });
        if (endpoints.ServiceProvider.GetService<ProjectPasskeyWebAuthn>() is not null)
            endpoints.MapProjectForgePasskeys();
        return endpoints;
    }

    public static bool IsReviewedTransportPeer(IPAddress? observed, IPAddress reviewed) =>
        observed is not null && observed.Equals(reviewed);

    private static void LogAdmissionFailure(HttpContext http) =>
        http.RequestServices.GetRequiredService<ILoggerFactory>()
            .CreateLogger("ProjectForge.Auth.ApplicationPolicy")
            .LogWarning("Auth application-policy admission or mutation could not be completed.");

    private static IResult ApplicationPolicyUnavailable(HttpContext http)
    {
        LogAdmissionFailure(http);
        return Results.StatusCode(StatusCodes.Status503ServiceUnavailable);
    }

    private static IResult InvitationDeliveryUnconfirmed(HttpContext http)
    {
        http.RequestServices.GetRequiredService<ILoggerFactory>()
            .CreateLogger("ProjectForge.Auth.InvitationDelivery")
            .LogWarning("Invitation delivery could not be confirmed after creation.");
        return Results.Json(new { reason = "delivery-unconfirmed", invitationCreated = true },
            statusCode: StatusCodes.Status502BadGateway);
    }

    private static string? ExactlyOne(ClaimsPrincipal? principal, string name)
    {
        var claims = principal?.FindAll(name).Take(2).ToArray();
        return claims?.Length == 1 ? claims[0].Value : null;
    }
    private static bool TrustedOrigin(HttpContext http, Uri origin) =>
        http.Request.IsHttps &&
        string.Equals(http.Request.Host.Host, origin.Host, StringComparison.OrdinalIgnoreCase) &&
        http.Request.Host.Port == (origin.IsDefaultPort ? null : origin.Port);

    internal static ProjectAccount? AuthenticatedAccount(HttpContext http, ProjectAuthStore db)
    {
        var token = http.Request.Cookies[CookieName];
        return token is null ? null : db.GetSession(token, DateTimeOffset.UtcNow);
    }
    internal static async Task<bool> CsrfOk(HttpContext http, IAntiforgery antiforgery)
    {
        try
        {
            await antiforgery.ValidateRequestAsync(http);
            return true;
        }
        catch (AntiforgeryValidationException) { return false; }
    }
    public sealed record InvitationRequest(string RecipientEmail);
}
