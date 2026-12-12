using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

public sealed record ProjectAuthRemoteScope
{
    private const string Prefix = "ProjectForge:Authentication:Remote:";
    private static readonly Regex Repository = new(
        @"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", RegexOptions.CultureInvariant);
    private static readonly Regex Slug = new(
        @"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", RegexOptions.CultureInvariant);
    private static readonly Regex Sha256 = new(
        @"^[0-9a-f]{64}$", RegexOptions.CultureInvariant);

    private ProjectAuthRemoteScope(string ownerRepo, string appSlug, string environment,
        string storeId, string policyInventorySha256, string targetHostIdSha256,
        string daemonIdSha256, string dataRootIdentitySha256,
        string controlRootIdentitySha256, string dataRoot, string controlRoot,
        string publicOrigin, int effectivePort)
    {
        OwnerRepo = ownerRepo;
        AppSlug = appSlug;
        Environment = environment;
        StoreId = storeId;
        PolicyInventorySha256 = policyInventorySha256;
        TargetHostIdSha256 = targetHostIdSha256;
        DaemonIdSha256 = daemonIdSha256;
        DataRootIdentitySha256 = dataRootIdentitySha256;
        ControlRootIdentitySha256 = controlRootIdentitySha256;
        DataRoot = dataRoot;
        ControlRoot = controlRoot;
        PublicOrigin = publicOrigin;
        EffectivePort = effectivePort;
    }

    public int SchemaVersion => 1;
    public string OwnerRepo { get; }
    public string AppSlug { get; }
    public string Environment { get; }
    public string StoreId { get; }
    public string PolicyInventorySha256 { get; }
    public string TargetHostIdSha256 { get; }
    public string DaemonIdSha256 { get; }
    public string DataRootIdentitySha256 { get; }
    public string ControlRootIdentitySha256 { get; }
    public string DataRoot { get; }
    public string ControlRoot { get; }
    public string PublicOrigin { get; }
    public int EffectivePort { get; }

    internal static bool IsSelected(IConfiguration configuration) =>
        configuration.GetSection("ProjectForge:Authentication:Remote")
            .GetChildren().Any();

    public string IdentitySha256
    {
        get
        {
            var value = string.Join('\n',
                SchemaVersion.ToString(System.Globalization.CultureInfo.InvariantCulture),
                OwnerRepo, AppSlug, Environment, StoreId, PolicyInventorySha256,
                TargetHostIdSha256, DaemonIdSha256, DataRootIdentitySha256,
                ControlRootIdentitySha256, DataRoot, ControlRoot, PublicOrigin,
                EffectivePort.ToString(System.Globalization.CultureInfo.InvariantCulture));
            return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(value)))
                .ToLowerInvariant();
        }
    }

    public static ProjectAuthRemoteScope FromConfiguration(IConfiguration configuration)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        var version = configuration[Prefix + "ScopeVersion"];
        var ownerRepo = configuration[Prefix + "OwnerRepo"];
        var appSlug = configuration[Prefix + "AppSlug"];
        var environment = configuration[Prefix + "Environment"];
        var storeId = configuration[Prefix + "StoreId"];
        var policy = configuration[Prefix + "PolicyInventorySha256"];
        var hostId = configuration[Prefix + "TargetHostIdSha256"];
        var daemonId = configuration[Prefix + "DaemonIdSha256"];
        var dataIdentity = configuration[Prefix + "DataRootIdentitySha256"];
        var controlIdentity = configuration[Prefix + "ControlRootIdentitySha256"];
        var dataRoot = configuration[Prefix + "DataRoot"];
        var controlRoot = configuration[Prefix + "ControlRoot"];
        var publicOrigin = configuration[Prefix + "PublicOrigin"];

        if (version != "1" ||
            ownerRepo is null || !Repository.IsMatch(ownerRepo) ||
            appSlug is null || !Slug.IsMatch(appSlug) ||
            environment is null || !Slug.IsMatch(environment) ||
            !Guid.TryParseExact(storeId, "N", out var id) || id == Guid.Empty ||
            id.ToString("N") != storeId ||
            policy is null || !Sha256.IsMatch(policy) ||
            hostId is null || !Sha256.IsMatch(hostId) ||
            daemonId is null || !Sha256.IsMatch(daemonId) ||
            dataIdentity is null || !Sha256.IsMatch(dataIdentity) ||
            controlIdentity is null || !Sha256.IsMatch(controlIdentity) ||
            dataIdentity == controlIdentity ||
            dataRoot != "/data" || controlRoot != "/control" ||
            !TryCanonicalOrigin(publicOrigin, out var origin))
            throw new InvalidOperationException("Exact typed remote Auth scope is required.");

        return new ProjectAuthRemoteScope(ownerRepo, appSlug, environment, storeId!,
            policy, hostId, daemonId, dataIdentity, controlIdentity, dataRoot,
            controlRoot, origin!.GetLeftPart(UriPartial.Authority),
            origin.IsDefaultPort ? 443 : origin.Port);
    }

    private static bool TryCanonicalOrigin(string? value, out Uri? origin)
    {
        origin = null;
        if (string.IsNullOrEmpty(value) ||
            !Uri.TryCreate(value, UriKind.Absolute, out var parsed) ||
            parsed.Scheme != Uri.UriSchemeHttps ||
            parsed.AbsolutePath != "/" ||
            parsed.Query.Length != 0 ||
            parsed.Fragment.Length != 0 ||
            parsed.UserInfo.Length != 0 ||
            parsed.HostNameType != UriHostNameType.Dns ||
            parsed.Host.Equals("localhost", StringComparison.OrdinalIgnoreCase) ||
            parsed.Host.EndsWith(".localhost", StringComparison.OrdinalIgnoreCase) ||
            parsed.Host.EndsWith(".", StringComparison.Ordinal) ||
            !string.Equals(value, parsed.GetLeftPart(UriPartial.Authority), StringComparison.Ordinal) ||
            !string.Equals(parsed.IdnHost, parsed.Host, StringComparison.Ordinal))
            return false;
        origin = parsed;
        return true;
    }
}
