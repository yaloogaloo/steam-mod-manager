using System.IO;
using System.Text.Json;

namespace SmmDesktop;

static class PageAssembler
{
    public static string WriteAssembledPage(string webRoot, string outputDirectory)
    {
        var manifestPath = Path.Combine(webRoot, "bundle.json");
        using var json = JsonDocument.Parse(File.ReadAllText(manifestPath));
        var css = string.Join("\n", json.RootElement.GetProperty("css").EnumerateArray().Select(item =>
            File.ReadAllText(Path.Combine(webRoot, item.GetString()!))));
        var scripts = string.Join("\n", json.RootElement.GetProperty("js").EnumerateArray().Select(item =>
            File.ReadAllText(Path.Combine(webRoot, item.GetString()!))));
        var compat = File.ReadAllText(Path.Combine(webRoot, "qwebchannel_compat.js"));
        var html = File.ReadAllText(Path.Combine(webRoot, "index.html"))
            .Replace("<script src=\"qrc:///qtwebchannel/qwebchannel.js\"></script>", "<script>" + compat + "</script>")
            .Replace("/*STYLE*/", css)
            .Replace("/*SCRIPT*/", scripts);
        Directory.CreateDirectory(outputDirectory);
        var path = Path.Combine(outputDirectory, "index.html");
        File.WriteAllText(path, html);
        return path;
    }
}
