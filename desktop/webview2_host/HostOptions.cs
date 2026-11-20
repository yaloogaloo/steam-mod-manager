using System.Globalization;
using System.IO;

namespace SmmDesktop;

public sealed class HostOptions
{
    public string IsolatedRoot { get; init; } = "";
    public bool Probe { get; init; }
    public bool Writable { get; init; }
    public string Evidence { get; init; } = "";
    public string UserData { get; init; } = "";
    public string Python { get; init; } = "";
    public string RepoRoot { get; init; } = "";
    public string HostStub { get; init; } = "";
    public double ClientWidth { get; init; }
    public double ClientHeight { get; init; }
    public bool AllowProduction { get; init; }
    public bool OuterOnly { get; init; }
    public string Scenario { get; init; } = "";

    public static HostOptions Parse(string[] args)
    {
        string Flag(string name)
        {
            var index = Array.IndexOf(args, name);
            return index >= 0 && index + 1 < args.Length ? args[index + 1] : "";
        }

        double Number(string name)
        {
            return double.TryParse(Flag(name), NumberStyles.Float, CultureInfo.InvariantCulture, out var value)
                ? value
                : 0;
        }

        var isolated = Flag("--isolated-root");
        if (string.IsNullOrWhiteSpace(isolated))
            isolated = Environment.GetEnvironmentVariable("SMM_ISOLATED_ROOT") ?? "";
        var evidence = Flag("--evidence");
        var userData = Flag("--user-data");
        if (string.IsNullOrWhiteSpace(userData))
            userData = Environment.GetEnvironmentVariable("SMM_WEBVIEW2_USER_DATA") ?? "";
        if (string.IsNullOrWhiteSpace(userData) && !string.IsNullOrWhiteSpace(evidence))
            userData = Path.Combine(evidence, "webview2_profile");
        var python = Flag("--python");
        if (string.IsNullOrWhiteSpace(python))
            python = Environment.GetEnvironmentVariable("SMM_PYTHON") ?? "";
        return new HostOptions
        {
            IsolatedRoot = isolated,
            Probe = args.Contains("--probe"),
            Writable = args.Contains("--writable"),
            Evidence = evidence,
            UserData = userData,
            Python = python,
            RepoRoot = Flag("--repo"),
            HostStub = Flag("--host-stub"),
            ClientWidth = Number("--client-width"),
            ClientHeight = Number("--client-height"),
            AllowProduction = args.Contains("--allow-production"),
            OuterOnly = args.Contains("--outer-only"),
            Scenario = Flag("--scenario")
        };
    }
}
