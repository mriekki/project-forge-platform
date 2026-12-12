namespace ProjectForge.Auth.Runtime;

internal static class ProjectAuthRemoteKeyRing
{
    private const string Purpose = "ProjectForge.Auth.RemoteKeyRing.v1";

    internal static string InitializeFresh(string keysPath, ProjectAuthRemoteScope scope)
    {
        ArgumentNullException.ThrowIfNull(scope);
        return ProjectAuthLocalKeyRing.InitializeFreshBound(
            keysPath, Origin(scope), Purpose, Binding(scope));
    }

    internal static void VerifyExisting(
        string keysPath, ProjectAuthRemoteScope scope, string proof) =>
        _ = Verify(keysPath, scope, proof, maintenance: false);

    internal static DateTimeOffset VerifyExistingUntil(
        string keysPath, ProjectAuthRemoteScope scope, string proof) =>
        Verify(keysPath, scope, proof, maintenance: false);

    internal static void VerifyForMaintenance(
        string keysPath, ProjectAuthRemoteScope scope, string proof) =>
        _ = VerifyForMaintenanceUntil(keysPath, scope, proof);

    internal static DateTimeOffset VerifyForMaintenanceUntil(
        string keysPath, ProjectAuthRemoteScope scope, string proof) =>
        Verify(keysPath, scope, proof, maintenance: true);

    internal static (DateTimeOffset EarliestExpiry, int KeyCount) RotateExisting(
        string keysPath, ProjectAuthRemoteScope scope, string proofPath) =>
        ProjectAuthLocalKeyRing.RotateBound(keysPath, Origin(scope), proofPath,
            Purpose, Binding(scope));

    internal static (DateTimeOffset EarliestExpiry, int KeyCount) Observe(
        string keysPath, ProjectAuthRemoteScope scope, string proof, bool maintenance) =>
        ProjectAuthLocalKeyRing.VerifyBoundInventory(keysPath, Origin(scope), proof,
            Purpose, Binding(scope), maintenance);

    private static DateTimeOffset Verify(
        string keysPath, ProjectAuthRemoteScope scope, string proof, bool maintenance)
    {
        ArgumentNullException.ThrowIfNull(scope);
        return ProjectAuthLocalKeyRing.VerifyBound(
            keysPath, Origin(scope), proof, Purpose, Binding(scope), maintenance);
    }

    private static Uri Origin(ProjectAuthRemoteScope scope) =>
        new(scope.PublicOrigin + "/", UriKind.Absolute);

    private static string Binding(ProjectAuthRemoteScope scope) =>
        scope.IdentitySha256 + ":" + scope.StoreId;
}
