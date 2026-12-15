"""Scaffold conventional .NET tests for new SDK and released Household starters.

Existing Projects and offline reference qualification have separate ownership.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

HOUSEHOLD_APP = "ProjectForgeAuth.Api"
APP_NAMES = ("App.Api", "App.Web", HOUSEHOLD_APP)
TEST_NAMES = ("App.UnitTests", "App.IntegrationTests")


def app_project(app: str) -> str:
    if app not in APP_NAMES:
        raise ValueError("Unsupported .NET SDK starter")
    return f"src/{app}/{app}.csproj"


def markers(app: str) -> list[str]:
    return [
        "Project.sln",
        *([] if app == HOUSEHOLD_APP else
          [f"src/{app}/TestAccess.cs", f"src/{app}/packages.lock.json"]),
        "tests/Backend.runsettings", "tests/BackendTesting.md",
        *[f"tests/{name}/{file}" for name in TEST_NAMES
          for file in (name + ".csproj", "StarterTests.cs", "packages.lock.json")],
    ]


def _project(app: str, integration: bool) -> str:
    packages = [
        ("Microsoft.NET.Test.Sdk", "18.0.1", False),
        ("xunit.v3", "3.2.2", False),
        ("xunit.runner.visualstudio", "3.1.5", True),
        ("coverlet.collector", "8.0.1", True),
    ]
    if integration and app != HOUSEHOLD_APP:
        packages.append(("Microsoft.AspNetCore.Mvc.Testing", "10.0.16", False))
    references = "\n".join(
        f'    <PackageReference Include="{name}" Version="[{version}]"'
        + (' PrivateAssets="all" />' if private else " />")
        for name, version, private in packages
    )
    return f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <IsPackable>false</IsPackable>
    <IsTestProject>true</IsTestProject>
    <RestorePackagesWithLockFile>true</RestorePackagesWithLockFile>
    <RestoreLockedMode Condition="Exists('packages.lock.json')">true</RestoreLockedMode>
  </PropertyGroup>
  <ItemGroup>
{references}
    <ProjectReference Include="../../{app_project(app)}" />
  </ItemGroup>
</Project>
"""


def _unit(app: str) -> str:
    if app == HOUSEHOLD_APP:
        return """using System.Net;
using Microsoft.AspNetCore.Http;
using ProjectForge.Transport;
using Xunit;

public class StarterIngressTests
{
    [Theory]
    [InlineData("192.0.2.20", true)]
    [InlineData("192.0.2.21", false)]
    public void RequiresExactPhysicalPeer(string peer, bool accepted)
    {
        var context = new DefaultHttpContext();
        context.Connection.RemoteIpAddress = IPAddress.Parse(peer);
        context.Request.Host = new HostString("app.example.invalid");
        context.Request.Headers["X-Forwarded-Host"] = "app.example.invalid";
        context.Request.Headers["X-Forwarded-Proto"] = "https";
        context.Request.Headers["X-Forwarded-For"] = "192.0.2.10";
        context.Request.Headers["X-Real-IP"] = "192.0.2.10";
        Assert.Equal(accepted, StrictPublicOriginTransport.TryApply(context,
            IPAddress.Parse("192.0.2.20"), new Uri("https://app.example.invalid")));
        if (accepted)
        {
            Assert.Equal("https", context.Request.Scheme);
            Assert.Equal(IPAddress.Parse("192.0.2.10"), context.Connection.RemoteIpAddress);
            Assert.False(context.Request.Headers.ContainsKey("X-Forwarded-For"));
        }
        else
        {
            Assert.Equal(IPAddress.Parse(peer), context.Connection.RemoteIpAddress);
        }
    }
}
"""
    model = (
        'new WeatherForecast(new DateOnly(2026, 1, 1), celsius, "Sample")'
        if app == "App.Api"
        else "new App.Web.Components.Pages.Weather.WeatherForecast { TemperatureC = celsius }"
    )
    return f"""using Xunit;

public class StarterTemperatureTests
{{
    // These tests exercise the SDK starter's actual conversion property.
    // Replace them with product behavior when the sample is retired.
    [Theory]
    [InlineData(0, 32)]
    [InlineData(2, 35)]
    [InlineData(-2, 29)]
    public void ConvertsStarterTemperature(int celsius, int fahrenheit)
    {{
        var forecast = {model};
        Assert.Equal(fahrenheit, forecast.TemperatureF);
    }}
}}
"""


def _integration(app: str) -> str:
    if app == HOUSEHOLD_APP:
        return r"""using System.Collections.Concurrent;
using System.Diagnostics;
using System.Net;
using System.Net.Http;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.Data.Sqlite;
using Xunit;

public class StarterHttpTests
{
    // The released Auth entrypoint rejects host-builder command arguments.
    // Run the actual built app in a fresh, private working directory instead.
    // Never inherit application environment, local stores, provider credentials
    // or proxy settings; never point this fixture at an existing deployment.
    [Fact]
    public async Task GuardedHttpAndDisposableSqlite()
    {
        var peer = NetworkInterface.GetAllNetworkInterfaces()
            .Where(n => n.OperationalStatus == OperationalStatus.Up)
            .SelectMany(n => n.GetIPProperties().UnicastAddresses)
            .Select(a => a.Address)
            .FirstOrDefault(a => a.AddressFamily == AddressFamily.InterNetwork
                && !IPAddress.IsLoopback(a) && !a.Equals(IPAddress.Any));
        Assert.NotNull(peer);
        var output = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar));
        var configuration = output.Parent!.Name;
        var root = output;
        while (root != null && !File.Exists(Path.Combine(root.FullName, "Project.sln")))
            root = root.Parent;
        Assert.NotNull(root);
        var dll = Path.Combine(root.FullName, "src", "ProjectForgeAuth.Api",
            "bin", configuration, "net10.0", "ProjectForgeAuth.Api.dll");
        Assert.True(File.Exists(dll), "Build the test project and referenced application first.");

        var dotnet = Environment.GetEnvironmentVariable("DOTNET_HOST_PATH");
        if (string.IsNullOrEmpty(dotnet) || !Path.IsPathFullyQualified(dotnet) || !File.Exists(dotnet))
        {
            var executable = OperatingSystem.IsWindows() ? "dotnet.exe" : "dotnet";
            dotnet = (Environment.GetEnvironmentVariable("PATH") ?? "")
                .Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries)
                .Where(Path.IsPathFullyQualified)
                .Select(p => Path.Combine(p, executable)).FirstOrDefault(File.Exists);
        }
        Assert.NotNull(dotnet);
        var temporary = Directory.CreateTempSubdirectory("pf-auth-test-");
        var database = Path.Combine(temporary.FullName, "project.sqlite");
        try
        {
            var start = new ProcessStartInfo(dotnet)
            {
                WorkingDirectory = temporary.FullName, UseShellExecute = false,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            start.ArgumentList.Add(dll);
            start.Environment.Clear();
            const string prefix = "ProjectForge__Authentication__";
            start.Environment["HOME"] = temporary.FullName;
            start.Environment["DOTNET_CLI_HOME"] = temporary.FullName;
            start.Environment["DOTNET_ENVIRONMENT"] = "Testing";
            start.Environment["ASPNETCORE_ENVIRONMENT"] = "Testing";
            start.Environment["ASPNETCORE_CONTENTROOT"] = temporary.FullName;
            start.Environment["DOTNET_CONTENTROOT"] = temporary.FullName;
            start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";
            start.Environment["Logging__LogLevel__Microsoft.Hosting.Lifetime"] = "Information";
            start.Environment[prefix + "DbPath"] = database;
            start.Environment[prefix + "DataProtectionKeysPath"] = Path.Combine(temporary.FullName, "keys");
            start.Environment[prefix + "Google__ClientId"] = "fixture-only.invalid";
            start.Environment[prefix + "Google__ClientSecret"] = "fixture-only-not-a-credential";
            start.Environment[prefix + "PublicOrigin"] = "https://app.example.invalid";
            start.Environment[prefix + "TrustedProxyIp"] = peer.ToString();
            start.Environment["ProjectForge__Feedback__GitHub__Enabled"] = "false";
            var listening = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            var diagnostics = new ConcurrentQueue<string>();
            using var process = new Process { StartInfo = start };
            process.OutputDataReceived += (_, e) =>
            {
                if (e.Data is null) return;
                var match = Regex.Match(e.Data, @"Now listening on: http://127\.0\.0\.1:(\d+)");
                if (match.Success) listening.TrySetResult(int.Parse(match.Groups[1].Value));
            };
            process.ErrorDataReceived += (_, e) =>
            {
                if (e.Data is not null && diagnostics.Count < 12) diagnostics.Enqueue(e.Data);
            };
            Assert.True(process.Start());
            try
            {
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(30));
                var exited = process.WaitForExitAsync(timeout.Token);
                var winner = await Task.WhenAny(listening.Task, exited, Task.Delay(Timeout.Infinite, timeout.Token));
                Assert.True(winner == listening.Task, "Disposable host did not listen: " +
                    string.Join("\n", diagnostics));
                var port = await listening.Task;

                using var direct = Client(IPAddress.Loopback, port);
                using var trusted = Client(peer, port);
                using var denied = await direct.GetAsync("/health", timeout.Token);
                Assert.Equal(HttpStatusCode.Forbidden, denied.StatusCode);
                using var health = await trusted.GetAsync("/health", timeout.Token);
                Assert.Equal(HttpStatusCode.OK, health.StatusCode);
                using var json = JsonDocument.Parse(await health.Content.ReadAsStringAsync(timeout.Token));
                Assert.Equal("healthy", json.RootElement.GetProperty("status").GetString());
                using var anonymous = await trusted.GetAsync("/api/auth/me", timeout.Token);
                Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
            }
            finally
            {
                if (!process.HasExited) process.Kill(entireProcessTree: true);
                using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(10));
                await process.WaitForExitAsync(stop.Token);
            }

            Assert.True(File.Exists(database));
            using var db = new SqliteConnection(new SqliteConnectionStringBuilder
            {
                DataSource = database, Mode = SqliteOpenMode.ReadOnly, Pooling = false
            }.ToString());
            db.Open();
            using var query = db.CreateCommand();
            query.CommandText = "PRAGMA integrity_check;";
            Assert.Equal("ok", query.ExecuteScalar());
            query.CommandText = "PRAGMA user_version;";
            Assert.Equal(1L, query.ExecuteScalar());
        }
        finally
        {
            temporary.Delete(recursive: true);
        }
    }

    private static HttpClient Client(IPAddress peer, int port)
    {
        var handler = new SocketsHttpHandler
        {
            UseProxy = false, AllowAutoRedirect = false,
            ConnectCallback = async (_, cancellationToken) =>
            {
                var socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
                try
                {
                    socket.Bind(new IPEndPoint(peer, 0));
                    await socket.ConnectAsync(new IPEndPoint(IPAddress.Loopback, port), cancellationToken);
                    return new NetworkStream(socket, ownsSocket: true);
                }
                catch { socket.Dispose(); throw; }
            }
        };
        var client = new HttpClient(handler) { BaseAddress = new Uri($"http://127.0.0.1:{port}") };
        client.DefaultRequestHeaders.Host = "app.example.invalid";
        client.DefaultRequestHeaders.Add("X-Forwarded-Host", "app.example.invalid");
        client.DefaultRequestHeaders.Add("X-Forwarded-Proto", "https");
        client.DefaultRequestHeaders.Add("X-Forwarded-For", "192.0.2.10");
        client.DefaultRequestHeaders.Add("X-Real-IP", "192.0.2.10");
        return client;
    }
}
"""
    if app == "App.Api":
        assertion = """        using var response = await client.GetAsync("/weatherforecast");
        response.EnsureSuccessStatusCode();
        using var payload = System.Text.Json.JsonDocument.Parse(
            await response.Content.ReadAsStringAsync());
        Assert.Equal(5, payload.RootElement.GetArrayLength());
        Assert.All(payload.RootElement.EnumerateArray(), item =>
            Assert.True(item.TryGetProperty("temperatureC", out _)));"""
    else:
        assertion = """        using var response = await client.GetAsync("/weather");
        response.EnsureSuccessStatusCode();
        Assert.Contains("Weather", await response.Content.ReadAsStringAsync());"""
    return f"""using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.Hosting;
using Xunit;

public class StarterHttpTests
{{
    [Fact]
    public async Task StarterRouteResponds()
    {{
        using var factory = new WebApplicationFactory<global::Program>()
            .WithWebHostBuilder(builder => builder.UseEnvironment("Development"));
        using var client = factory.CreateClient(new WebApplicationFactoryClientOptions
        {{
            BaseAddress = new Uri("https://localhost"),
            AllowAutoRedirect = false
        }});
{assertion}
    }}
}}
"""


def _dotnet(root: Path, *args: str) -> None:
    subprocess.run(["dotnet", *args], cwd=root, check=True)


def _checked_path(root: Path, relative: str) -> Path:
    path = root / relative
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"Linked starter path refused: {relative}")
    return path


def materialize(root: Path, app: str) -> None:
    """Apply only to a known starter; never overwrite custom test assets."""
    root = root.resolve()
    project = _checked_path(root, app_project(app))
    source = _checked_path(root, f"src/{app}/Program.cs")
    if not project.is_file() or not source.is_file():
        raise ValueError("Materialize the SDK application scaffold first.")
    if any(root.glob("*.sln")) or any(root.glob("*.slnx")):
        raise ValueError("Existing root solution: review test integration manually.")
    for relative in markers(app):
        if _checked_path(root, relative).exists():
            raise ValueError(f"Existing test/scaffold path refused: {relative}")

    # Do not install on a different or customized backend. These exact anchors
    # are from the pinned .NET 10 SDK's default Web API and Blazor templates.
    program = source.read_text(encoding="utf-8-sig")
    weather = None
    weather_text = None
    imports = None
    imports_text = None
    program_text = None
    if app == HOUSEHOLD_APP:
        if ("app.MapProjectForgeAuth();" not in program or
                "UseProjectForgeAuthPublicOrigin(" not in program):
            raise ValueError("Unrecognized Household starter: review tests manually.")
    elif app == "App.Api":
        if 'app.MapGet("/weatherforecast"' not in program or "record WeatherForecast(" not in program:
            raise ValueError("Unrecognized Web API starter: review tests manually.")
    else:
        weather = _checked_path(root, f"src/{app}/Components/Pages/Weather.razor")
        weather_text = weather.read_text(encoding="utf-8")
        if weather_text.count("private class WeatherForecast") != 1 or '@page "/weather"' not in weather_text:
            raise ValueError("Unrecognized Blazor starter: review tests manually.")
        if program.count("MapRazorComponents<App>()") != 1:
            raise ValueError("Unrecognized Blazor host: review tests manually.")
        program_text = program.replace("MapRazorComponents<App>()",
                                       "MapRazorComponents<global::App.Web.Components.App>()")
        imports = _checked_path(root, f"src/{app}/Components/_Imports.razor")
        imports_text = imports.read_text(encoding="utf-8")
        # App.razor's generated App type otherwise shadows the root App
        # namespace inside Razor imports (CS0426 for the App.Web recipe).
        # Qualify only the three default starter imports.
        for name in ("App.Web", "App.Web.Components", "App.Web.Components.Layout"):
            original = f"@using {name}\n"
            if imports_text.count(original) != 1:
                raise ValueError("Unrecognized Blazor imports: review tests manually.")
            imports_text = imports_text.replace(original, f"@using global::{name}\n")

    docs = """# Backend testing

After the standard SDK scaffold is materialized, from the Project root:

    dotnet test Project.sln
    dotnet test tests/App.UnitTests/App.UnitTests.csproj
    dotnet test tests/App.IntegrationTests/App.IntegrationTests.csproj

Use the existing C# Dev Kit Testing panel to run or debug individual tests.
Unit tests exercise actual SDK starter behavior; integration tests use
WebApplicationFactory in process against the actual starter host, without Docker,
provider credentials or existing data. The default SDK starter does not yet own
a database; add disposable database tests when application persistence is added.
Replace the sample weather tests when retiring the sample, not with empty tests.

Optional coverage:

    dotnet test Project.sln --collect:"XPlat Code Coverage"

Coverage XML is generated under the test projects' TestResults directories;
do not commit these outputs. Coverage has no threshold. Keep the generated
NuGet locks under version control; update them deliberately with dependency
changes. Normal CI uses locked restore and rejects a zero-test run.
"""
    if app == HOUSEHOLD_APP:
        docs = docs.replace(
            "Unit tests exercise actual SDK starter behavior; integration tests use\n"
            "WebApplicationFactory in process against the actual starter host, without Docker,\n"
            "provider credentials or existing data. The default SDK starter does not yet own\n"
            "a database; add disposable database tests when application persistence is added.\n"
            "Replace the sample weather tests when retiring the sample, not with empty tests.",
            "Unit tests exercise the existing ingress contract. The integration fixture launches\n"
            "the actual released application in an isolated temporary directory with a\n"
            "loopback-only listener, synthetic credentials and disposable SQLite. Run on\n"
            "Linux/WSL with a local IPv4 interface; no Docker or real provider needed.\n"
            "It tests ordinary startup, not protected local-serve or enabled Feedback.\n"
            "Coverlet measures code in the test process; child-host HTTP coverage is not\n"
            "included. Add application-specific unit/API tests as product behavior evolves.")
    files = {
        **({} if app == HOUSEHOLD_APP else {f"src/{app}/TestAccess.cs": (
            "using System.Runtime.CompilerServices;\n"
            '[assembly: InternalsVisibleTo("App.UnitTests")]\n'
            "public partial class Program { }\n"
        )}),
        "tests/Backend.runsettings": (
            "<RunSettings><RunConfiguration><TreatNoTestsAsError>true</TreatNoTestsAsError>"
            "</RunConfiguration></RunSettings>\n"
        ),
        "tests/BackendTesting.md": docs,
        "tests/App.UnitTests/App.UnitTests.csproj": _project(app, False),
        "tests/App.UnitTests/StarterTests.cs": _unit(app),
        "tests/App.IntegrationTests/App.IntegrationTests.csproj": _project(app, True),
        "tests/App.IntegrationTests/StarterTests.cs": _integration(app),
    }
    # Blazor starter edits are limited to sample-model visibility and root
    # namespace qualification. Exclusive creates protect existing test assets.
    for relative, content in files.items():
        path = _checked_path(root, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(content)
    if weather is not None and weather_text is not None:
        weather.write_text(
            weather_text.replace("private class WeatherForecast", "internal class WeatherForecast"),
            encoding="utf-8",
        )
    if imports is not None and imports_text is not None:
        imports.write_text(imports_text, encoding="utf-8")
    if program_text is not None:
        source.write_text(program_text, encoding="utf-8")
    _dotnet(root, "new", "sln", "--name", "Project", "--format", "sln")
    _dotnet(root, "sln", "Project.sln", "add", app_project(app),
            *[f"tests/{name}/{name}.csproj" for name in TEST_NAMES])
    if app == HOUSEHOLD_APP:
        # Do not request lock creation globally: package-owned project references
        # must remain byte-identical. Test projects own their dependency locks.
        _dotnet(root, "restore", "Project.sln")
    else:
        _dotnet(root, "restore", "Project.sln", "--use-lock-file")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", choices=APP_NAMES)
    args = parser.parse_args()
    materialize(Path(__file__).resolve().parents[2], args.app)
