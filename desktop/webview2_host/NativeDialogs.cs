using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Interop;
using WinForms = System.Windows.Forms;

namespace SmmDesktop;

static class NativeDialogs
{
    public static string StubPath { get; set; } = "";
    public static string CallLogPath { get; set; } = "";
    public static Window? Owner { get; set; }
    static readonly List<Dictionary<string, object?>> Calls = [];
    // Match Qt QFileDialog empty-start behavior: remember the last successful pick.
    static string LastFileDirectory = "";
    static string LastFolderDirectory = "";

    public static Dictionary<string, object?> Handle(string command, JsonElement args)
    {
        var record = new Dictionary<string, object?>
        {
            ["command"] = command,
            ["title"] = GetString(args, "title"),
            ["filter"] = GetString(args, "filter"),
            ["start"] = GetString(args, "start"),
            ["url"] = GetString(args, "url"),
            ["path"] = GetString(args, "path"),
            ["multiple"] = GetBool(args, "multiple")
        };
        Calls.Add(record);
        FlushLog();
        if (!string.IsNullOrWhiteSpace(StubPath) && File.Exists(StubPath))
        {
            try
            {
                return StubResult(command, args);
            }
            catch (Exception ex)
            {
                record["stubError"] = ex.Message;
                FlushLog();
                return new Dictionary<string, object?>
                {
                    ["cancelled"] = true,
                    ["path"] = "",
                    ["paths"] = Array.Empty<string>(),
                    ["error"] = "host-stub-invalid"
                };
            }
        }

        return command switch
        {
            "dialog.file" => PickFile(args, record),
            "dialog.folder" => PickFolder(args, record),
            "shell.open_url" => OpenUrl(GetString(args, "url")),
            "shell.open_path" => OpenPath(GetString(args, "path")),
            _ => new Dictionary<string, object?> { ["error"] = "unsupported host command" }
        };
    }

    static Dictionary<string, object?> StubResult(string command, JsonElement args)
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(StubPath));
        if (doc.RootElement.TryGetProperty(command, out var spec))
            return JsonSerializer.Deserialize<Dictionary<string, object?>>(spec.GetRawText())
                   ?? new Dictionary<string, object?> { ["cancelled"] = true };
        if (command.StartsWith("shell.", StringComparison.Ordinal))
            return new Dictionary<string, object?> { ["ok"] = true, ["stub"] = true };
        return new Dictionary<string, object?> { ["cancelled"] = true, ["path"] = "", ["paths"] = Array.Empty<string>() };
    }

    static void FlushLog()
    {
        if (string.IsNullOrWhiteSpace(CallLogPath))
            return;
        Directory.CreateDirectory(Path.GetDirectoryName(CallLogPath)!);
        File.WriteAllText(CallLogPath, JsonSerializer.Serialize(Calls, new JsonSerializerOptions { WriteIndented = true }));
    }

    static Dictionary<string, object?> PickFile(JsonElement args, Dictionary<string, object?> record)
    {
        var initial = ResolveInitialDirectory(GetString(args, "start"), LastFileDirectory);
        record["effectiveStart"] = initial;
        FlushLog();
        var dialog = new Microsoft.Win32.OpenFileDialog
        {
            Title = GetString(args, "title"),
            Filter = ToWinFilter(GetString(args, "filter")),
            InitialDirectory = initial,
            Multiselect = GetBool(args, "multiple")
        };
        var ok = (Owner is null ? dialog.ShowDialog() : dialog.ShowDialog(Owner)) == true;
        if (!ok)
            return new Dictionary<string, object?> { ["cancelled"] = true, ["path"] = "", ["paths"] = Array.Empty<string>() };
        RememberFile(dialog.FileName);
        return new Dictionary<string, object?>
        {
            ["cancelled"] = false,
            ["path"] = dialog.FileName,
            ["paths"] = dialog.FileNames,
            ["effectiveStart"] = initial
        };
    }

    static Dictionary<string, object?> PickFolder(JsonElement args, Dictionary<string, object?> record)
    {
        var initial = ResolveInitialDirectory(GetString(args, "start"), LastFolderDirectory);
        record["effectiveStart"] = initial;
        FlushLog();
        using var dialog = new WinForms.FolderBrowserDialog
        {
            Description = GetString(args, "title"),
            SelectedPath = initial,
            UseDescriptionForTitle = true
        };
        var owner = OwnerWin32();
        var ok = (owner is null ? dialog.ShowDialog() : dialog.ShowDialog(owner)) == WinForms.DialogResult.OK;
        if (ok)
            RememberFolder(dialog.SelectedPath);
        return new Dictionary<string, object?>
        {
            ["cancelled"] = !ok,
            ["path"] = ok ? dialog.SelectedPath : "",
            ["effectiveStart"] = initial
        };
    }

    static Dictionary<string, object?> OpenUrl(string url)
    {
        try
        {
            Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
            return new Dictionary<string, object?> { ["ok"] = true };
        }
        catch
        {
            return new Dictionary<string, object?> { ["ok"] = false };
        }
    }

    static Dictionary<string, object?> OpenPath(string path)
    {
        if (!Directory.Exists(path) && !File.Exists(path))
            return new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            // Prefer explorer for folders so the shell window is observable.
            if (Directory.Exists(path))
            {
                Process.Start(new ProcessStartInfo("explorer.exe", "\"" + path + "\"") { UseShellExecute = true });
                return new Dictionary<string, object?> { ["ok"] = true };
            }
            return OpenUrl(path);
        }
        catch
        {
            return new Dictionary<string, object?> { ["ok"] = false };
        }
    }

    static string GetString(JsonElement args, string key) =>
        args.ValueKind == JsonValueKind.Object && args.TryGetProperty(key, out var value)
            ? value.ToString() : "";

    static bool GetBool(JsonElement args, string key) =>
        args.ValueKind == JsonValueKind.Object && args.TryGetProperty(key, out var value) &&
        value.ValueKind is JsonValueKind.True;

    static string DirectoryOrEmpty(string value) =>
        Directory.Exists(value) ? value : "";

    static string ResolveInitialDirectory(string requested, string remembered)
    {
        var explicitDir = DirectoryOrEmpty(requested);
        if (!string.IsNullOrWhiteSpace(explicitDir))
            return explicitDir;
        return DirectoryOrEmpty(remembered);
    }

    static void RememberFile(string path)
    {
        try
        {
            var dir = Path.GetDirectoryName(path);
            if (!string.IsNullOrWhiteSpace(dir) && Directory.Exists(dir))
                LastFileDirectory = dir;
        }
        catch
        {
            /* ignore memory failures */
        }
    }

    static void RememberFolder(string path)
    {
        try
        {
            if (!string.IsNullOrWhiteSpace(path) && Directory.Exists(path))
                LastFolderDirectory = path;
        }
        catch
        {
            /* ignore memory failures */
        }
    }

    static WinForms.IWin32Window? OwnerWin32()
    {
        if (Owner is null)
            return null;
        var handle = new WindowInteropHelper(Owner).Handle;
        return handle == IntPtr.Zero ? null : new WpfWin32Window(handle);
    }

    sealed class WpfWin32Window(IntPtr handle) : WinForms.IWin32Window
    {
        public IntPtr Handle { get; } = handle;
    }

    internal static string ToWinFilter(string qtFilter)
    {
        if (string.IsNullOrWhiteSpace(qtFilter))
            return "All files|*.*";
        var start = qtFilter.IndexOf('(');
        var end = qtFilter.IndexOf(')');
        if (start < 0 || end <= start)
            return "All files|*.*";
        var pattern = qtFilter[(start + 1)..end].Replace(" ", ";");
        return qtFilter[..start].Trim() + "|" + pattern;
    }
}
