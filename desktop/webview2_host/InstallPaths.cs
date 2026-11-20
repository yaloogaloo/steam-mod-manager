using System.IO;

namespace SmmDesktop;

static class InstallPaths
{
    public static string CandidateProductName => "SMM 候选版";

    public static string LocalAppRoot =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SteamModManager", "SmmDesktop");

    public static string DefaultWebView2UserData => Path.Combine(LocalAppRoot, "EBWebView");

    public static string DefaultLogDir => Path.Combine(LocalAppRoot, "logs");

    public static string ResourceRoot(string? repoRoot)
    {
        // Explicit --repo always wins so python main.py --host webview2 loads
        // live repository frontend sources instead of a packaged snapshot beside the EXE.
        if (!string.IsNullOrWhiteSpace(repoRoot) && File.Exists(Path.Combine(repoRoot, "frontend", "web", "index.html")))
            return Path.GetFullPath(repoRoot);
        var baseDir = AppContext.BaseDirectory;
        if (File.Exists(Path.Combine(baseDir, "frontend", "web", "index.html")))
            return baseDir;
        var dir = new DirectoryInfo(baseDir);
        while (dir != null)
        {
            if (File.Exists(Path.Combine(dir.FullName, "frontend", "web", "index.html")))
                return dir.FullName;
            dir = dir.Parent;
        }
        return Directory.GetCurrentDirectory();
    }

    public static string ResolveBackend(string requestedPython)
    {
        if (!string.IsNullOrWhiteSpace(requestedPython)
            && !requestedPython.Equals("python", StringComparison.OrdinalIgnoreCase)
            && File.Exists(requestedPython))
            return requestedPython;
        var bundled = Path.Combine(AppContext.BaseDirectory, "SmmRuntime.exe");
        if (File.Exists(bundled))
            return bundled;
        return string.IsNullOrWhiteSpace(requestedPython) ? "python" : requestedPython;
    }

    public static bool IsBundledBackend(string fileName) =>
        Path.GetFileName(fileName).Equals("SmmRuntime.exe", StringComparison.OrdinalIgnoreCase);

    public static string ResolveUserData(string isolatedRoot, string requested)
    {
        if (!string.IsNullOrWhiteSpace(requested))
            return requested;
        if (!string.IsNullOrWhiteSpace(isolatedRoot))
            return Path.Combine(isolatedRoot, "webview2_profile");
        return DefaultWebView2UserData;
    }

    public static string ResolveLogDir(string isolatedRoot, string evidence, string userData)
    {
        if (!string.IsNullOrWhiteSpace(evidence))
            return evidence;
        if (!string.IsNullOrWhiteSpace(isolatedRoot))
            return isolatedRoot;
        if (!IsUnderProgramFiles(userData))
            return Path.Combine(userData, "logs");
        return DefaultLogDir;
    }

    public static bool IsUnderProgramFiles(string path)
    {
        if (string.IsNullOrWhiteSpace(path))
            return false;
        var full = Path.GetFullPath(path);
        foreach (var root in new[]
                 {
                     Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                     Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86)
                 })
        {
            if (string.IsNullOrWhiteSpace(root))
                continue;
            var prefix = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            if (full.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                return true;
        }
        return false;
    }
}
