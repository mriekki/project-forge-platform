using Microsoft.Extensions.Configuration;

namespace ProjectForge.Auth.Runtime;

/// <summary>Private operator observation, not an enrollment grant. Do not log identity data.</summary>
public sealed record ProjectAuthRemoteCaptureSelection(string CaptureId, VerifiedGoogleIdentity Identity);

public sealed record ProjectAuthRemoteEvidence(
    string IdentitySha256, int Accounts, string Phase, string StoreId,
    DateTimeOffset EarliestExpiry, int KeyCount);

public sealed class ProjectAuthRemoteAdministrator
{
    private readonly ProjectAuthLocalAdministrator _administrator;
    private readonly IConfiguration _configuration;

    public ProjectAuthRemoteAdministrator(IConfiguration configuration)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        _configuration = configuration;
        _administrator = ProjectAuthLocalAdministrator.CreateRemote(
            configuration, ProjectAuthRemoteScope.FromConfiguration(configuration));
    }

    public ProjectAuthRemoteEvidence ObserveEvidence(bool maintenance = false) =>
        _administrator.ObserveRemoteEvidence(maintenance);

    public void PrepareSetup() => _administrator.PrepareSetup();

    public string Arm(DateTimeOffset now) => _administrator.Arm(now);

    public string? Begin(string challenge, DateTimeOffset now) =>
        _administrator.Begin(challenge, now);

    public bool CaptureVerifiedIdentity(
        string attempt, VerifiedGoogleIdentity identity, DateTimeOffset now) =>
        _administrator.CaptureVerifiedIdentity(attempt, identity, now);

    public string? GetSetupCaptureId(DateTimeOffset now) =>
        _administrator.GetSetupCaptureId(now);

    public ProjectAuthRemoteCaptureSelection? ReadStoppedCapture(
        ProjectAuthRemoteLifecycle maintenance, DateTimeOffset now)
    {
        ArgumentNullException.ThrowIfNull(maintenance);
        maintenance.RequireConfiguration(_configuration);
        return _administrator.ReadStoppedRemoteCapture(maintenance.Lease, now);
    }

    // The explicitly selected immutable issuer/subject/email and capture ID
    // must match the one live verified capture at consumption time.
    public bool ConfirmSelectedAndEnroll(
        ProjectAuthRemoteLifecycle maintenance, ProjectAuthApplicationPolicy policy,
        ProjectAuthRemoteCaptureSelection selection,
        ProjectAuthApplicationSchemaProvisioner provision,
        Func<DateTimeOffset> clock)
    {
        ArgumentNullException.ThrowIfNull(selection);
        ArgumentNullException.ThrowIfNull(selection.Identity);
        var expected = selection.Identity;
        return ConfirmAndEnroll(maintenance, policy, selection.CaptureId, provision,
            actual => actual.Issuer == expected.Issuer && actual.Subject == expected.Subject &&
                actual.Email == expected.Email && actual.EmailVerified && expected.EmailVerified,
            clock);
    }

    public bool ConfirmAndEnroll(
        ProjectAuthRemoteLifecycle maintenance,
        ProjectAuthApplicationPolicy policy,
        string expectedCaptureId,
        ProjectAuthApplicationSchemaProvisioner provision,
        Func<VerifiedGoogleIdentity, bool> humanConfirm,
        Func<DateTimeOffset> clock)
    {
        ArgumentNullException.ThrowIfNull(maintenance);
        maintenance.RequireConfiguration(_configuration);
        return _administrator.ConfirmAndEnroll(maintenance.Lease, policy,
            expectedCaptureId, provision, humanConfirm, clock);
    }

    public static void VerifyEnrolledSetup(
        IConfiguration configuration, ProjectAuthApplicationPolicy policy)
    {
        ArgumentNullException.ThrowIfNull(configuration);
        ArgumentNullException.ThrowIfNull(policy);
        var administrator = new ProjectAuthRemoteAdministrator(configuration);
        administrator._administrator.VerifyRemoteEnrolledSetup(policy);
    }
}
