using System.IO;
using System.Text.Json;

namespace SmmDesktop;

static class HostLog
{
    static readonly object Gate = new();
    static readonly JsonSerializerOptions JsonOptions = new() { WriteIndented = false };
    static string? _path;
    public static string SessionId { get; } = Guid.NewGuid().ToString("N")[..12];

    public static void Init(string directory)
    {
        Directory.CreateDirectory(directory);
        _path = Path.Combine(directory, "host-lifecycle.jsonl");
        RotateIfNeeded();
        Write("session", "start", new Dictionary<string, object?>
        {
            ["pid"] = Environment.ProcessId,
            ["session"] = SessionId
        });
    }

    public static void Write(string stage, string? detail = null, IReadOnlyDictionary<string, object?>? extra = null)
    {
        if (string.IsNullOrWhiteSpace(_path))
            return;
        var row = new Dictionary<string, object?>
        {
            ["ts"] = DateTimeOffset.Now.ToString("o"),
            ["session"] = SessionId,
            ["pid"] = Environment.ProcessId,
            ["stage"] = stage
        };
        if (!string.IsNullOrWhiteSpace(detail))
            row["detail"] = Truncate(detail, 240);
        if (extra != null)
        {
            foreach (var (key, value) in extra)
            {
                if (key is "params" or "payload" or "body" or "arguments" or "result")
                    continue;
                row[key] = value is string text ? Truncate(text, 160) : value;
            }
        }
        var line = JsonSerializer.Serialize(row, JsonOptions);
        lock (Gate)
        {
            try
            {
                RotateIfNeeded();
                File.AppendAllText(_path, line + Environment.NewLine);
            }
            catch
            {
                /* diagnostics must not break the host */
            }
        }
    }

    static void RotateIfNeeded()
    {
        if (string.IsNullOrWhiteSpace(_path) || !File.Exists(_path))
            return;
        try
        {
            if (new FileInfo(_path).Length < 1_500_000)
                return;
            var bak = _path + ".1";
            if (File.Exists(bak))
                File.Delete(bak);
            File.Move(_path, bak);
        }
        catch
        {
            /* keep writing to the current file */
        }
    }

    static string Truncate(string value, int max) =>
        value.Length <= max ? value : value[..max];
}
