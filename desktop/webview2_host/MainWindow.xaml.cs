using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;
using Microsoft.Web.WebView2.Core;

namespace SmmDesktop;

public partial class MainWindow : Window
{
    readonly HostOptions _options;
    readonly List<string> _navigations = [];
    readonly HashSet<string> _hosts = [];
    Process? _python;
    PipeHost? _pipe;
    readonly object _ipcGate = new();
    readonly Queue<byte[]> _pendingWebMessages = new();
    bool _ipcReady;
    bool _ipcEnded;
    bool _pageReady;
    bool _closing;
    bool _closingInProgress;
    bool _readerStop;
    bool _probeStarted;
    bool _viewportMatched;
    bool _shutdownAccepted;
    string? _handshakeError;
    string? _processFailed;
    Dictionary<string, object?>? _chrome;
    ManualResetEventSlim? _shutdownReply;
    TaskCompletionSource<bool>? _shutdownReplyTcs;

    public MainWindow(HostOptions options)
    {
        _options = options;
        InitializeComponent();
        SourceInitialized += (_, _) =>
        {
            var source = HwndSource.FromHwnd(new WindowInteropHelper(this).Handle);
            source?.AddHook(WndProc);
        };
        Loaded += OnLoaded;
        Closing += OnClosing;
        Closed += OnClosed;
        Activated += (_, _) => Dispatcher.BeginInvoke(() => SyncSurface("activated"));
        StateChanged += (_, _) =>
        {
            HostLog.Write("window-state", WindowState.ToString());
            Dispatcher.BeginInvoke(() => SyncSurface("state-" + WindowState));
        };
        DpiChanged += (_, args) =>
        {
            HostLog.Write("dpi", null, new Dictionary<string, object?>
            {
                ["from"] = args.OldDpi.DpiScaleX,
                ["to"] = args.NewDpi.DpiScaleX
            });
            Dispatcher.BeginInvoke(() => SyncSurface("dpi"));
        };
        IsVisibleChanged += (_, _) =>
        {
            HostLog.Write("visible", IsVisible.ToString());
            if (IsVisible)
                Dispatcher.BeginInvoke(() => SyncSurface("shown"));
        };
        SizeChanged += (_, _) =>
        {
            if (WebView.ActualWidth < 2 || WebView.ActualHeight < 2)
                HostLog.Write("webview-zero-size", null, SurfaceFields());
        };
    }

    async Task<string> ResolveCloudDropAsync(string message)
    {
        JsonNode? envelope;
        try { envelope = JsonNode.Parse(message); }
        catch (JsonException) { return message; }
        if (envelope is not JsonObject request || request["params"] is not JsonObject parameters
            || parameters["action"]?.ToString() != "cloud-replace-zip")
            return message;
        JsonObject arguments;
        try { arguments = JsonNode.Parse(parameters["arguments"]?.ToString() ?? "") as JsonObject ?? new(); }
        catch (JsonException) { return message; }
        arguments.Remove("_host_drop");
        if (arguments.Remove("dropFile"))
        {
            arguments["_host_drop_failed"] = true;
            string? objectId = null;
            var web = WebView.CoreWebView2;
            try
            {
                var evaluated = await web.CallDevToolsProtocolMethodAsync("Runtime.evaluate",
                    JsonSerializer.Serialize(new { expression =
                        "(() => { const file = window.__smmZipDrop; delete window.__smmZipDrop; return file; })()" }));
                using var result = JsonDocument.Parse(evaluated);
                if (result.RootElement.GetProperty("result").TryGetProperty("objectId", out var value))
                {
                    objectId = value.GetString();
                    var fileInfo = await web.CallDevToolsProtocolMethodAsync("DOM.getFileInfo",
                        JsonSerializer.Serialize(new { objectId }));
                    using var file = JsonDocument.Parse(fileInfo);
                    var path = file.RootElement.GetProperty("path").GetString();
                    if (path is not null && Path.IsPathFullyQualified(path) &&
                        Path.GetExtension(path).Equals(".zip", StringComparison.OrdinalIgnoreCase))
                    {
                        arguments["_host_drop"] = path;
                        arguments.Remove("_host_drop_failed");
                    }
                }
            }
            catch (Exception ex) when (ex is COMException or InvalidOperationException or JsonException
                                       or KeyNotFoundException or ArgumentException) { }
            finally
            {
                if (objectId is not null)
                    try { await web.CallDevToolsProtocolMethodAsync("Runtime.releaseObject",
                        JsonSerializer.Serialize(new { objectId })); }
                    catch (Exception ex) when (ex is COMException or InvalidOperationException) { }
            }
        }
        parameters["arguments"] = arguments.ToJsonString();
        return request.ToJsonString();
    }

    async void OnLoaded(object sender, RoutedEventArgs e)
    {
        try
        {
            await StartHostAsync();
        }
        catch (Exception ex)
        {
            NotifyBackendDisconnected();
            HostLog.Write("startup-failed", ex.Message);
            WriteEvidence(new Dictionary<string, object?>
            {
                ["ok"] = false,
                ["stage"] = "startup",
                ["error"] = ex.ToString(),
                ["handshakeError"] = _handshakeError,
                ["navigations"] = _navigations,
                ["hosts"] = _hosts.ToArray()
            });
            if (!_options.Probe)
            {
                System.Windows.MessageBox.Show("SMM 宿主启动失败。\n" + ex.Message, InstallPaths.CandidateProductName,
                    System.Windows.MessageBoxButton.OK, System.Windows.MessageBoxImage.Error);
            }
            Close();
        }
    }

    async Task StartHostAsync()
    {
        NativeDialogs.StubPath = _options.HostStub;
        NativeDialogs.Owner = this;
        if (!string.IsNullOrWhiteSpace(_options.Evidence))
            NativeDialogs.CallLogPath = Path.Combine(_options.Evidence, "host-calls.json");
        var productionPreview = string.IsNullOrWhiteSpace(_options.IsolatedRoot) && !_options.AllowProduction;
        Title = productionPreview
            ? InstallPaths.CandidateProductName + " · 只读"
            : InstallPaths.CandidateProductName;

        var userData = InstallPaths.ResolveUserData(_options.IsolatedRoot, _options.UserData);
        if (InstallPaths.IsUnderProgramFiles(userData))
            throw new InvalidOperationException("WebView2 用户数据不能写到 Program Files。");
        Directory.CreateDirectory(userData);
        // Set after the WPF Window exists. Setting this during Application.OnStartup
        // can crash FontCache URI init under pytest's process environment.
        Environment.SetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR", "FF171E22");
        var logDir = InstallPaths.ResolveLogDir(_options.IsolatedRoot, _options.Evidence, userData);
        Directory.CreateDirectory(logDir);
        HostLog.Init(logDir);
        HostLog.Write("startup", null, new Dictionary<string, object?>
        {
            ["probe"] = _options.Probe,
            ["writable"] = _options.Writable,
            ["isolated"] = !string.IsNullOrWhiteSpace(_options.IsolatedRoot),
            ["allowProduction"] = _options.AllowProduction,
            ["bgEnv"] = Environment.GetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR")
        });

        string? runtimeVersion = null;
        try
        {
            runtimeVersion = CoreWebView2Environment.GetAvailableBrowserVersionString();
        }
        catch (WebView2RuntimeNotFoundException ex)
        {
            HostLog.Write("webview2-runtime-missing", ex.Message);
            throw new InvalidOperationException("未检测到 WebView2 Runtime。请安装 Microsoft Edge WebView2 运行时后再打开候选版。", ex);
        }
        if (string.IsNullOrWhiteSpace(runtimeVersion))
            throw new InvalidOperationException("未检测到 WebView2 Runtime。请安装 Microsoft Edge WebView2 运行时后再打开候选版。");
        HostLog.Write("webview2-runtime", runtimeVersion);

        HostLog.Write("corewebview2", "create-begin");
        var env = await CoreWebView2Environment.CreateAsync(null, userData);
        await WebView.EnsureCoreWebView2Async(env);
        HostLog.Write("corewebview2", "create-ok", new Dictionary<string, object?>
        {
            ["browserPid"] = (int)WebView.CoreWebView2.BrowserProcessId,
            ["source"] = WebView.CoreWebView2.Source
        });
        WebView.AllowExternalDrop = true;
        WebView.DefaultBackgroundColor = System.Drawing.Color.FromArgb(255, 23, 30, 34);
        WebView.CoreWebView2.Settings.AreDefaultContextMenusEnabled = false;
        WebView.CoreWebView2.Settings.AreDevToolsEnabled = _options.Probe;
        WebView.CoreWebView2.Settings.IsZoomControlEnabled = false;
        WebView.CoreWebView2.Settings.AreHostObjectsAllowed = false;
        await WebView.CoreWebView2.AddScriptToExecuteOnDocumentCreatedAsync(FrontendDiagScript);
        WebView.CoreWebView2.ProcessFailed += (_, args) =>
        {
            _processFailed = args.ProcessFailedKind.ToString();
            HostLog.Write("process-failed", _processFailed, new Dictionary<string, object?>
            {
                ["kind"] = args.ProcessFailedKind.ToString(),
                ["reason"] = args.Reason.ToString(),
                ["exit"] = args.ExitCode,
                ["desc"] = args.ProcessDescription,
                ["pythonAlive"] = _python is { HasExited: false },
                ["replay"] = false
            });
            Dispatcher.BeginInvoke(() => HandleProcessFailed(args));
        };
        WebView.CoreWebView2.NewWindowRequested += (_, args) => args.Handled = true;
        WebView.CoreWebView2.NavigationStarting += (_, args) =>
        {
            _navigations.Add(args.Uri);
            HostLog.Write("nav-start", args.Uri);
            if (Uri.TryCreate(args.Uri, UriKind.Absolute, out var uri))
                _hosts.Add(uri.Scheme + "://" + uri.Host);
            if (IsAllowedNavigation(args.Uri))
                return;
            args.Cancel = true;
            HostLog.Write("nav-cancel", args.Uri);
        };
        WebView.CoreWebView2.DOMContentLoaded += (_, _) =>
            HostLog.Write("dom-loaded", WebView.CoreWebView2.Source);
        WebView.CoreWebView2.WebMessageReceived += async (_, args) =>
        {
            if (!IsAllowedNavigation(args.Source))
                return;
            var text = args.TryGetWebMessageAsString();
            if (string.IsNullOrEmpty(text))
                return;
            if (IsDiagMessage(text, out var diag))
            {
                HostLog.Write("frontend", diag.GetValueOrDefault("kind")?.ToString(), diag);
                return;
            }
            text = await ResolveCloudDropAsync(text);
            var bytes = System.Text.Encoding.UTF8.GetBytes(text);
            var oauth = OAuthId(text, "id");
            if (oauth is not null)
                HostLog.Write("oauth-webmessage", oauth, new Dictionary<string, object?> { ["status"] = "received" });
            try
            {
                lock (_ipcGate)
                {
                    if (_ipcEnded)
                        return;
                    if (!_ipcReady || _pipe is null)
                    {
                        if (_pendingWebMessages.Count < 32)
                            _pendingWebMessages.Enqueue(bytes);
                        return;
                    }
                    _pipe.WriteRaw(bytes);
                }
                if (oauth is not null)
                    HostLog.Write("oauth-pipe-request", oauth, new Dictionary<string, object?> { ["status"] = "sent" });
            }
            catch (Exception ex) when (ex is IOException or InvalidOperationException)
            {
                NotifyBackendDisconnected();
            }
        };

        var resourceRoot = InstallPaths.ResourceRoot(_options.RepoRoot);
        HostLog.Write("resource-root", resourceRoot, new Dictionary<string, object?>
        {
            ["repo"] = _options.RepoRoot,
            ["python"] = _options.Python,
            ["backend"] = InstallPaths.ResolveBackend(_options.Python)
        });
        var assembled = Path.Combine(userData, "assembled");
        PageAssembler.WriteAssembledPage(Path.Combine(resourceRoot, "frontend", "web"), assembled);
        WebView.CoreWebView2.SetVirtualHostNameToFolderMapping(
            "smm.local", assembled, CoreWebView2HostResourceAccessKind.Allow);
        HostLog.Write("virtual-host", "smm.local");
        WebView.CoreWebView2.NavigationCompleted += async (_, args) =>
        {
            HostLog.Write("nav-complete", WebView.CoreWebView2.Source, new Dictionary<string, object?>
            {
                ["ok"] = args.IsSuccess,
                ["status"] = args.WebErrorStatus.ToString(),
                ["browserPid"] = (int)WebView.CoreWebView2.BrowserProcessId
            });
            if (!args.IsSuccess)
                return;
            if (WebView.CoreWebView2.Source is not string source
                || !source.StartsWith("https://smm.local/", StringComparison.OrdinalIgnoreCase))
                return;
            SyncSurface("nav-complete");
            if (!_viewportMatched)
            {
                await MatchCssViewportAsync();
                _viewportMatched = true;
            }
            _pageReady = true;
            TryStartProbe();
        };
        var backendTask = StartBackend(resourceRoot, userData, logDir);
        HostLog.Write("nav-request", "https://smm.local/index.html");
        WebView.CoreWebView2.Navigate("https://smm.local/index.html");
        await backendTask;
    }

    static bool IsAllowedNavigation(string uri)
    {
        if (string.Equals(uri, "about:blank", StringComparison.OrdinalIgnoreCase))
            return true;
        return uri.StartsWith("https://smm.local/", StringComparison.OrdinalIgnoreCase);
    }

    const string FrontendDiagScript = """
        (() => {
          if (!window.chrome || !window.chrome.webview) return;
          const send = (kind, extra) => {
            try {
              window.chrome.webview.postMessage(JSON.stringify(Object.assign({
                v: 1, type: 'diag', kind, ready: document.readyState, href: String(location.href || '')
              }, extra || {})));
            } catch (e) {}
          };
          window.addEventListener('error', ev => send('js-error', { m: String(ev.message || '').slice(0, 160) }));
          window.addEventListener('unhandledrejection', ev => send('js-reject', {
            m: String((ev.reason && ev.reason.message) || ev.reason || '').slice(0, 160)
          }));
          document.addEventListener('DOMContentLoaded', () => send('dom', { hasApp: !!document.getElementById('app') }));
          send('script', { hasWebView: true });
        })()
        """;

    static bool IsDiagMessage(string text, out Dictionary<string, object?> fields)
    {
        fields = new Dictionary<string, object?>();
        try
        {
            using var doc = JsonDocument.Parse(text);
            if (!doc.RootElement.TryGetProperty("type", out var type) || type.GetString() != "diag")
                return false;
            foreach (var prop in doc.RootElement.EnumerateObject())
            {
                if (prop.Name is "params" or "payload" or "arguments" or "result")
                    continue;
                fields[prop.Name] = prop.Value.ValueKind == JsonValueKind.String
                    ? prop.Value.GetString()
                    : JsonElementToObject(prop.Value);
            }
            return true;
        }
        catch (JsonException)
        {
            return false;
        }
    }

    Dictionary<string, object?> SurfaceFields() => new()
    {
        ["winState"] = WindowState.ToString(),
        ["visible"] = IsVisible,
        ["wvW"] = WebView.ActualWidth,
        ["wvH"] = WebView.ActualHeight,
        ["wvVis"] = WebView.Visibility.ToString()
    };

    void SyncSurface(string reason)
    {
        if (WebView.CoreWebView2 is null)
            return;
        HostLog.Write("surface-sync", reason, SurfaceFields());
    }

    void HandleProcessFailed(CoreWebView2ProcessFailedEventArgs args)
    {
        WriteEvidence(new Dictionary<string, object?>
        {
            ["ok"] = false,
            ["stage"] = "webview2-process",
            ["error"] = _processFailed,
            ["reason"] = args.Reason.ToString(),
            ["pythonAlive"] = _python is { HasExited: false },
            ["replay"] = false
        });
        var kind = args.ProcessFailedKind;
        if (kind is CoreWebView2ProcessFailedKind.GpuProcessExited
            or CoreWebView2ProcessFailedKind.UtilityProcessExited
            or CoreWebView2ProcessFailedKind.SandboxHelperProcessExited)
        {
            SyncSurface("gpu-utility-exit");
            return;
        }
        if (kind is CoreWebView2ProcessFailedKind.RenderProcessExited
            or CoreWebView2ProcessFailedKind.FrameRenderProcessExited)
        {
            if (_options.Probe && string.Equals(_options.Scenario, "crash", StringComparison.OrdinalIgnoreCase))
                return;
            try
            {
                WebView.CoreWebView2?.Reload();
                HostLog.Write("render-reload", "document-only; commands are not replayed");
            }
            catch (Exception ex)
            {
                HostLog.Write("render-reload-failed", ex.Message);
                if (!_options.Probe)
                    System.Windows.MessageBox.Show("页面进程已退出。正在执行的业务不会自动重试。", InstallPaths.CandidateProductName);
            }
            return;
        }
        if (!_options.Probe)
            System.Windows.MessageBox.Show("页面进程已退出。正在执行的业务不会自动重试。", InstallPaths.CandidateProductName);
    }

    async Task StartBackend(string resourceRoot, string userData, string logDir)
    {
        var name = "smm-" + Guid.NewGuid().ToString("N");
        _pipe = new PipeHost(name);
        HostLog.Write("pipe-server-created", name, new Dictionary<string, object?>
        {
            ["acl"] = _pipe.HasAppContainerGrant ? "current-user-and-current-appcontainer" : "current-user",
            ["processSession"] = Process.GetCurrentProcess().SessionId
        });
        var pythonLog = Path.Combine(logDir, "python-backend.log");
        var backend = InstallPaths.ResolveBackend(_options.Python);
        var bundled = InstallPaths.IsBundledBackend(backend);
        var start = new ProcessStartInfo
        {
            FileName = backend,
            WorkingDirectory = bundled ? AppContext.BaseDirectory : resourceRoot,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        if (!bundled)
        {
            start.ArgumentList.Add("-u");
            start.ArgumentList.Add("-m");
            start.ArgumentList.Add("desktop.smm_runtime");
        }
        start.ArgumentList.Add("--pipe");
        start.ArgumentList.Add(name);
        start.ArgumentList.Add("--log-file");
        start.ArgumentList.Add(pythonLog);
        if (!string.IsNullOrWhiteSpace(_options.IsolatedRoot))
        {
            start.ArgumentList.Add("--isolated-root");
            start.ArgumentList.Add(_options.IsolatedRoot);
        }
        if (_options.Writable)
            start.ArgumentList.Add("--writable");
        if (_options.AllowProduction)
            start.ArgumentList.Add("--allow-production");
        else if (string.IsNullOrWhiteSpace(_options.IsolatedRoot))
            start.ArgumentList.Add("--read-only");
        start.Environment["PYTHONUNBUFFERED"] = "1";
        start.Environment["QT_QPA_PLATFORM"] = "windows";
        if (_options.Probe)
            start.Environment["SMM_PROBE_EVENTS"] = "1";
        start.Environment.Remove("PYTEST_CURRENT_TEST");
        // Candidate Start Menu / no --allow-production must not inherit a developer
        // shell's daily-entry env and accidentally open production writable.
        if (!_options.AllowProduction)
        {
            start.Environment.Remove("SMM_PYTHON_DAILY_ENTRY");
            start.Environment.Remove("SMM_ALLOW_PRODUCTION_BACKEND");
        }
        HostLog.Write("python-start", bundled ? "SmmRuntime.exe" : "python-module");
        _python = Process.Start(start) ?? throw new InvalidOperationException("无法启动 Python 业务进程");
        HostLog.Write("python-pid", null, new Dictionary<string, object?> { ["pythonPid"] = _python.Id });
        var pythonOut = Path.Combine(Path.GetDirectoryName(pythonLog)!, "python-stdout.log");
        var pythonErr = Path.Combine(Path.GetDirectoryName(pythonLog)!, "python-stderr.log");
        _ = DrainAsync(_python.StandardOutput, pythonOut);
        _ = DrainAsync(_python.StandardError, pythonErr);
        var handshake = bundled ? TimeSpan.FromSeconds(90) : TimeSpan.FromSeconds(30);
        try
        {
            using var connected = new CancellationTokenSource(handshake);
            await _pipe.WaitForConnectionAsync(connected.Token);
        }
        catch (OperationCanceledException)
        {
            var hint = File.Exists(pythonLog) ? File.ReadAllText(pythonLog) : "";
            _handshakeError = "named pipe 未连接。" + (_python.HasExited ? $" 后端已退出 code={_python.ExitCode}." : " 后端仍在运行。") + hint;
            HostLog.Write("pipe-timeout", _handshakeError);
            throw new InvalidOperationException(_handshakeError);
        }
        HostLog.Write("pipe-connected");
        var hello = await Task.Run(() => _pipe.ReadMessage()).WaitAsync(handshake);
        if (hello is null || !hello.TryGetValue("type", out var type) || type.GetString() != "hello")
        {
            _handshakeError = "named pipe 未完成 hello 握手";
            HostLog.Write("hello-failed");
            throw new InvalidOperationException(_handshakeError);
        }
        HostLog.Write("hello-ok");
        lock (_ipcGate)
        {
            _ipcReady = true;
            while (_pendingWebMessages.Count > 0)
                _pipe.WriteRaw(_pendingWebMessages.Dequeue());
        }
        _ = Task.Run(() =>
        {
            try { ReadBackend(); }
            catch (Exception ex)
            {
                HostLog.Write("pipe-reader-failed", ex.GetType().Name);
            }
            finally { NotifyBackendDisconnected(); }
        });
        if (Dispatcher.CheckAccess())
            TryStartProbe();
        else
            Dispatcher.BeginInvoke(TryStartProbe);
    }

    void TryStartProbe()
    {
        if (!_options.Probe || _probeStarted || !_pageReady || !_ipcReady)
            return;
        _probeStarted = true;
        _ = RunProbeAsync();
    }

    static async Task DrainAsync(StreamReader reader, string path)
    {
        await using var writer = new StreamWriter(path, false, System.Text.Encoding.UTF8);
        while (true)
        {
            var line = await reader.ReadLineAsync();
            if (line is null)
                break;
            await writer.WriteLineAsync(line);
            await writer.FlushAsync();
        }
    }

    void ReadBackend()
    {
        // Keep reading through busy close refusals. Stopping on _closing alone
        // dropped the shutdown reply and killed IPC after the first cancel.
        while (_pipe != null && !_readerStop)
        {
            var message = _pipe.ReadMessage();
            if (message is null)
            {
                HostLog.Write("pipe-eof", null, new Dictionary<string, object?>
                {
                    ["pythonAlive"] = _python is { HasExited: false },
                    ["pythonExit"] = _python is { HasExited: true } ? _python.ExitCode : null
                });
                break;
            }
            if (message.TryGetValue("type", out var type) && type.GetString() == "host")
            {
                var cmd = message["cmd"].GetString() ?? "";
                var id = message["id"].GetString() ?? "";
                var args = message.TryGetValue("params", out var rawParams) ? rawParams : default;
                var oauth = cmd == "dialog.file" && args.ValueKind == JsonValueKind.Object
                    && args.TryGetProperty("oauth_trace", out var tag) && tag.ValueKind == JsonValueKind.String
                    ? tag.GetString() : null;
                if (IsOAuthId(oauth))
                {
                    // Keep the pipe reader available for EOF and shutdown while the native modal is open.
                    Dispatcher.BeginInvoke(() => ReplyOAuthPicker(id, args, oauth!));
                    continue;
                }
                Dictionary<string, object?> result;
                try
                {
                    result = Dispatcher.Invoke(() => NativeDialogs.Handle(cmd, args));
                }
                catch (Exception ex)
                {
                    HostLog.Write("host-call-failed", cmd, new Dictionary<string, object?> { ["errorType"] = ex.GetType().Name });
                    result = new Dictionary<string, object?> { ["error"] = "Windows 原生操作未能完成。" };
                }
                _pipe?.WriteMessage(new { v = 1, type = "host_res", id, result });
                if (_options.Probe && cmd == "dialog.file")
                    HostLog.Write("native-file-reply", id, new Dictionary<string, object?>
                    {
                        ["cancelled"] = result.GetValueOrDefault("cancelled") is true,
                        ["pathReturned"] = result.GetValueOrDefault("path") is string path && path.Length > 0,
                        ["error"] = result.ContainsKey("error")
                    });
                continue;
            }
            if (message.TryGetValue("type", out var kind) && kind.GetString() is "evt" or "res")
            {
                var id = message.TryGetValue("id", out var rid) ? rid.GetString() : "";
                var name = message.TryGetValue("name", out var evt) ? evt.GetString() : "";
                if (kind.GetString() == "res" && id == "shutdown")
                {
                    var accepted = message.TryGetValue("ok", out var ok) && ok.ValueKind == JsonValueKind.True
                        && message.TryGetValue("result", out var result)
                        && result.ValueKind == JsonValueKind.Object
                        && result.TryGetProperty("closed", out var closed)
                        && closed.ValueKind == JsonValueKind.True;
                    _shutdownAccepted = accepted;
                    HostLog.Write("shutdown-reply", accepted ? "closed" : "busy");
                    _shutdownReply?.Set();
                    Interlocked.Exchange(ref _shutdownReplyTcs, null)?.TrySetResult(accepted);
                    continue;
                }
                // BeginInvoke: OnClosing may be waiting on the UI thread for shutdown-reply.
                Dispatcher.BeginInvoke(() =>
                {
                    if (WebView.CoreWebView2 is null)
                    {
                        HostLog.Write("ipc-drop", kind.GetString(), new Dictionary<string, object?>
                        {
                            ["id"] = id,
                            ["name"] = name
                        });
                        return;
                    }
                    WebView.CoreWebView2.PostWebMessageAsString(JsonSerializer.Serialize(message));
                    if (name == "bridge.response" && message.TryGetValue("payload", out var payload)
                        && payload.ValueKind == JsonValueKind.String)
                    {
                        var oauth = OAuthId(payload.GetString() ?? "", "request");
                        if (oauth is not null)
                            HostLog.Write("oauth-webmessage-reply", oauth, new Dictionary<string, object?>
                            {
                                ["status"] = "sent", ["messageType"] = "bridge.response"
                            });
                    }
                    if (kind.GetString() == "res")
                        HostLog.Write("ipc-res", id);
                });
            }
        }
    }

    static bool IsOAuthId(string? id) =>
        id is { Length: > 6 and <= 80 } && id.StartsWith("oauth-", StringComparison.Ordinal)
        && id.All(c => char.IsAsciiLetterOrDigit(c) || c is '-' or '_');

    static string? OAuthId(string text, string key)
    {
        if (!text.Contains("oauth-", StringComparison.Ordinal))
            return null;
        try
        {
            using var doc = JsonDocument.Parse(text);
            if (doc.RootElement.ValueKind == JsonValueKind.Object && doc.RootElement.TryGetProperty(key, out var id)
                && id.ValueKind == JsonValueKind.String && IsOAuthId(id.GetString()))
                return id.GetString();
        }
        catch (JsonException) { }
        return null;
    }

    void NotifyBackendDisconnected()
    {
        lock (_ipcGate)
        {
            if (_ipcEnded) return;
            _ipcEnded = true;
            _ipcReady = false;
            _pendingWebMessages.Clear();
        }
        Interlocked.Exchange(ref _shutdownReplyTcs, null)?.TrySetResult(true);
        Dispatcher.BeginInvoke(() =>
        {
            if (_closing || WebView.CoreWebView2 is null) return;
            try
            {
                WebView.CoreWebView2.PostWebMessageAsString(
                    """{"v":1,"type":"evt","name":"bridge.disconnected","payload":{"code":"pipe_disconnected"}}""");
            }
            catch (InvalidOperationException) { }
        });
    }

    void ReplyOAuthPicker(string id, JsonElement args, string requestId)
    {
        lock (_ipcGate)
        {
            if (_ipcEnded) return;
        }
        var timer = Stopwatch.StartNew();
        HostLog.Write("oauth-native-picker", requestId, new Dictionary<string, object?>
        {
            ["status"] = "start", ["hostId"] = id
        });
        Dictionary<string, object?> result;
        try
        {
            result = NativeDialogs.Handle("dialog.file", args);
        }
        catch (Exception)
        {
            result = new Dictionary<string, object?> { ["error"] = "Windows 原生操作未能完成。" };
        }
        var error = result.ContainsKey("error");
        var cancelled = result.GetValueOrDefault("cancelled") is true;
        var pathReturned = result.GetValueOrDefault("path") is string path && path.Length > 0;
        HostLog.Write("oauth-native-picker", requestId, new Dictionary<string, object?>
        {
            ["status"] = error || (!cancelled && !pathReturned) ? "failed" : cancelled ? "cancelled" : "selected",
            ["code"] = error ? "native_picker_failed" : !cancelled && !pathReturned ? "missing_path" : "-",
            ["hostId"] = id, ["pathReturned"] = pathReturned, ["elapsedMs"] = timer.ElapsedMilliseconds
        });
        try
        {
            lock (_ipcGate)
            {
                if (_ipcEnded || _pipe is null) return;
                _pipe.WriteMessage(new { v = 1, type = "host_res", id, result });
            }
            HostLog.Write("oauth-host-res", requestId, new Dictionary<string, object?>
            {
                ["status"] = "sent", ["hostId"] = id, ["elapsedMs"] = timer.ElapsedMilliseconds
            });
        }
        catch (Exception ex) when (ex is IOException or InvalidOperationException)
        {
            HostLog.Write("oauth-host-res", requestId, new Dictionary<string, object?>
            {
                ["status"] = "failed", ["code"] = "pipe_write_failed", ["hostId"] = id,
                ["elapsedMs"] = timer.ElapsedMilliseconds
            });
            NotifyBackendDisconnected();
        }
    }

    const string GeometryScript = """
        (() => {
          const box = (sel) => {
            const nodes = [...document.querySelectorAll(sel)];
            const el = nodes.find(n => { const r = n.getBoundingClientRect(); return r.width>0 && r.height>0; }) || nodes[0];
            if (!el) return null;
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            let textW = r.width, textH = r.height;
            try {
              const range = document.createRange();
              range.selectNodeContents(el);
              const tr = range.getBoundingClientRect();
              if (tr.width > 0) { textW = tr.width; textH = tr.height; }
            } catch (e) {}
            return {
              sel, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
              textW: Math.round(textW), textH: Math.round(textH),
              hidden: !!(el.hidden || s.display === 'none' || s.visibility === 'hidden'),
              overflowY: s.overflowY, color: s.color, bg: s.backgroundColor, fontSize: s.fontSize,
              fontFamily: s.fontFamily, fontWeight: s.fontWeight, letterSpacing: s.letterSpacing,
              text: (el.innerText || '').slice(0, 180)
            };
          };
          return {
            inner: {
              w: innerWidth, h: innerHeight, dpr: devicePixelRatio, href: location.href,
              vvw: visualViewport ? visualViewport.width : innerWidth,
              vvh: visualViewport ? visualViewport.height : innerHeight,
              scale: visualViewport ? visualViewport.scale : 1
            },
            mode: document.querySelector('.mode')?.textContent || '',
            h1: box('.page-heading h1'),
            rail: box('.rail'),
            querybar: box('.querybar'),
            viewport: box('#viewport'),
            grid: box('#grid'),
            card: box('.card'),
            cardTitle: box('.card-title'),
            inspector: box('#inspector'),
            inspectorFacts: box('.inspector-scroll'),
            custom: box('#custom-space'),
            archiveLog: box('#archive-log'),
            archiveProgress: box('#archive-progress'),
            archiveTable: box('.archive-table-wrap'),
            customSettings: box('.custom-panel'),
            deployment: box('#deployment-space'),
            acquisition: box('#acquisition-space'),
            settings: box('#app-settings-dialog'),
            gameMenu: box('#game-menu'),
            cards: document.querySelectorAll('.card').length,
            assets: (typeof S !== 'undefined' && S.assets) ? S.assets.length : 0,
            space: (typeof S !== 'undefined' && S.space) ? S.space : '',
            selected: (typeof S !== 'undefined' && S.selected) ? S.selected.size : 0
          };
        })()
        """;

    async Task RunProbeAsync()
    {
        var snapshot = new Dictionary<string, object?>();
        var scenes = new Dictionary<string, object?>();
        try
        {
            JsonElement page = default;
            var started = DateTime.UtcNow;
            for (var i = 0; i < 150; i++)
            {
                await EvalVoid(
                    "if(document.getElementById('game')?.querySelector('option[value=\"42\"]')&&document.getElementById('game').value!=='42')" +
                    "{document.getElementById('game').value='42';document.getElementById('game').dispatchEvent(new Event('change'));}");
                page = await EvalObject(
                    "({href:location.href,games:document.getElementById('game')?.options?.length||0," +
                    "assets:(typeof S!=='undefined'&&S.assets)?S.assets.length:0," +
                    "cards:document.querySelectorAll('.card').length," +
                    "titles:[...document.querySelectorAll('.card-title')].map(e=>e.textContent)," +
                    "error:document.getElementById('results')?.textContent||''})");
                if (page.TryGetProperty("assets", out var assets) && assets.GetInt32() >= 1)
                    break;
                await Task.Delay(200);
            }
            await MatchCssViewportAsync();
            snapshot["interactiveMs"] = (DateTime.UtcNow - started).TotalMilliseconds;
            snapshot["bootstrap"] = JsonElementToObject(page);
            snapshot["source"] = WebView.CoreWebView2?.Source;
            snapshot["webviewPx"] = new Dictionary<string, object?> { ["w"] = WebView.ActualWidth, ["h"] = WebView.ActualHeight };
            snapshot["chrome"] = _chrome;
            snapshot["session"] = HostLog.SessionId;
            snapshot["bgEnv"] = Environment.GetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR");
            snapshot["browserPid"] = WebView.CoreWebView2 is null ? 0 : (int)WebView.CoreWebView2.BrowserProcessId;

            if (_options.Scenario is "oauth-json-import" or "oauth-json-restart" or "oauth-json-cancel" or "oauth-json-malformed")
            {
                if (string.IsNullOrEmpty(_options.IsolatedRoot) || !string.IsNullOrEmpty(_options.HostStub))
                    throw new InvalidOperationException("OAuth probe requires an isolated root and a real file picker.");
                var reopen = _options.Scenario == "oauth-json-restart";
                var expected = _options.Scenario switch
                {
                    "oauth-json-cancel" => "cancelled",
                    "oauth-json-malformed" => "failed",
                    _ => "imported"
                };
                await EvalVoid("window.__smmScenario=null;$('cloud-nav').click();" +
                    (reopen
                        ? "void (async()=>{const state=await rpc('cloud-state');window.__smmScenario={ok:state.client===true&&state.connection==='disconnected'};})()"
                        : "$('cloud-link-actions').querySelector('details').open=true;$('cloud-import').click();" +
                          "void (async()=>{while(cloudView.importing) await new Promise(resolve=>setTimeout(resolve,50));" +
                          "const status=$('cloud-client-status');" +
                          $"const expected={JsonSerializer.Serialize(expected)};" +
                          "const outcome=status.dataset.phase;const ready=!$('cloud-import').disabled;" +
                          "const valid=expected==='imported'?cloudView.state?.client===true&&!$('cloud-connect').hidden:" +
                          "expected==='failed'?status.textContent.includes('不是有效的 JSON'):!status.textContent;" +
                          "window.__smmScenario={ok:outcome===expected&&ready&&valid,outcome,ready};})()"));
                var result = await WaitScenarioAsync(reopen ? 50 : 1350);
                snapshot["scenario"] = result;
                snapshot["ok"] = result is Dictionary<string, object?> oauth && oauth.GetValueOrDefault("ok") is true;
                if (!string.IsNullOrEmpty(_options.Evidence))
                {
                    await using var screenshot = File.Create(Path.Combine(_options.Evidence, "oauth-terminal.png"));
                    await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, screenshot);
                }
                WriteEvidence(snapshot);
                Close();
                return;
            }

            if (_options.Scenario == "cloud-v2-e2e")
            {
                if (string.IsNullOrEmpty(_options.IsolatedRoot))
                    throw new InvalidOperationException("cloud-v2-e2e probe requires an isolated root.");
                await EvalVoid("window.__smmScenario=null;$('cloud-nav').click();" +
                    "void (async()=>{" +
                    "const deadline=Date.now()+20000;" +
                    "while(Date.now()<deadline&&!(cloudView.state?.v2?.enabled&&cloudView.state?.connection==='connected'&&!$('cloud-space').hidden&&(cloudResolveAppId()||cloudView.state?.v2?.game?.app_id))){await refreshCloud(true);await new Promise(r=>setTimeout(r,250));}" +
                    "const selectedGame=String(cloudResolveAppId()||cloudView.state?.v2?.game?.app_id||'');" +
                    "const st0=await rpc('cloud-state',{app_id:selectedGame});" +
                    "const gameTitle=($('v2-game-title')?.textContent||'').trim();" +
                    "const gameCount=$('game')?.options?.length||(cloudView.state?.v2?.games||[]).length;" +
                    "const noDupGameSelect=!$('v2-game-select');" +
                    "const noGotoTasks=!$('v2-btn-goto-tasks')&&!$('v2-compact-kpi');" +
                    "const backupSelectedHidden=$('v2-backup-selected')?.hidden===true;" +
                    "const modTableCols=$('v2-mods-table')?$('v2-mods-table').querySelectorAll('thead th').length:0;" +
                    "const hasCoverageRing=Boolean($('v2-kpi-coverage-ring')&&$('v2-kpi-coverage-ring-text'));" +
                    "if(selectedGame&&!$('v2-btn-full').disabled){$('v2-btn-full').click();}" +
                    "const d2=Date.now()+130000;" +
                    "let st1=st0;" +
                    "while(Date.now()<d2){st1=await rpc('cloud-state',{app_id:selectedGame});const hb=st1.v2?.history_batches||[];if(hb.length>0&&hb[0].state&&!['QUEUED','RUNNING','PAUSING'].includes(hb[0].state)&&!st1.v2?.active_batch){break;}await new Promise(r=>setTimeout(r,300));}" +
                    "await refreshCloud(true);" +
                    "let historyBatchCards=0,restoreBatchBtns=0;" +
                    "if((st1.v2?.history_batches||st1.v2?.batches||[]).length>0){$('cloud-tab-history').click();$('v2-history-btn').click();const d3=Date.now()+20000;while(Date.now()<d3){st1=await rpc('cloud-state',{app_id:selectedGame});if((st1.v2?.history||[]).length>0)break;await new Promise(r=>setTimeout(r,250));}await refreshCloud(true);historyBatchCards=$('v2-history-batches').querySelectorAll('[data-v2-history-batch]').length;restoreBatchBtns=$('v2-history-batches').querySelectorAll('[data-v2-restore-batch]').length;}" +
                    "$('cloud-tab-tasks').click();" +
                    "const panelVisible=!$('cloud-space').hidden&&!$('cloud-view-tasks').hidden;" +
                    "const summaryText=($('v2-batch-summary').textContent||'').trim();" +
                    "const tasksEmptyCalm=summaryText.includes('当前没有正在执行的备份任务')&&$('v2-batch-select').hidden&&$('v2-batch-state').hidden;" +
                    "const rowCount=$('v2-tasks-body').querySelectorAll('tr').length;" +
                    "const taskTableCols=$('v2-task-table')?$('v2-task-table').querySelectorAll('thead th').length:0;" +
                    "const batches=st1.v2?.history_batches||st1.v2?.batches||[];" +
                    "const tasks=st1.v2?.tasks||[];" +
                    "const history=st1.v2?.history||[];" +
                    "const batchItems=batches[0]?.items||[];" +
                    "window.__smmScenario={ok:Boolean(st1.v2?.enabled)&&panelVisible&&noDupGameSelect&&noGotoTasks&&backupSelectedHidden&&hasCoverageRing&&modTableCols===8&&Boolean(selectedGame)&&Boolean(gameTitle)&&batches.length>0&&batches[0]?.state==='COMPLETED'&&tasksEmptyCalm&&tasks.length===0&&taskTableCols===4&&batchItems.length>=2&&historyBatchCards>0&&restoreBatchBtns>0," +
                    "v2_enabled:Boolean(st1.v2?.enabled),panel_visible:panelVisible,no_dup_game_select:noDupGameSelect,no_goto_tasks:noGotoTasks,backup_selected_hidden:backupSelectedHidden,has_coverage_ring:hasCoverageRing,mod_table_cols:modTableCols,client:Boolean(st1.client),connection:st1.connection," +
                    "selected_game:selectedGame,game_title:gameTitle,game_count:gameCount,batch_count:batches.length,batch_state:batches[0]?.state||null,tasks_empty_calm:tasksEmptyCalm,task_count:tasks.length,row_count:rowCount,task_table_cols:taskTableCols,history_count:history.length,history_batch_cards:historyBatchCards,restore_batch_btns:restoreBatchBtns," +
                    "cloud_message:($('cloud-message').textContent||'').trim(),v2_error:st1.v2?.error||'',summary_text:summaryText};" +
                    "})()");
                var result = await WaitScenarioAsync(1800);
                snapshot["scenario"] = result;
                snapshot["ok"] = result is Dictionary<string, object?> cv2 && cv2.GetValueOrDefault("ok") is true;
                if (!string.IsNullOrEmpty(_options.Evidence))
                {
                    async Task Snap(string name)
                    {
                        await Task.Delay(250);
                        await using var s = File.Create(Path.Combine(_options.Evidence, name));
                        await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, s);
                    }
                    await Snap("03_tasks_monitor.png");
                    await EvalVoid("$('cloud-tab-overview').click();");
                    await Snap("01_overview_game_mods.png");
                    await EvalVoid("(()=>{const d=$('cloud-link-actions')?.querySelector('details');if(d)d.open=true;})();");
                    await Snap("02_connection_drawer.png");
                    await EvalVoid("(()=>{const d=$('cloud-link-actions')?.querySelector('details');if(d)d.open=false;$('cloud-tab-failed').click();})();");
                    await Snap("04_failed_management.png");
                    await EvalVoid("$('cloud-tab-history').click();");
                    await Snap("05_history_recovery.png");
                    await EvalVoid("(()=>{$('cloud-tab-overview').click();const t=$('cloud-theme');if(t){t.value='light';t.dispatchEvent(new Event('change'));}})();");
                    await Task.Delay(450);
                    await Snap("06_light_theme_overview.png");
                }
                WriteEvidence(snapshot);
                Close();
                return;
            }

            if (string.Equals(_options.Scenario, "busy-shutdown", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["busyShutdown"] = await RunBusyShutdownAsync();
                snapshot["pythonPid"] = _python?.Id;
                snapshot["pythonAlive"] = _python is { HasExited: false };
                snapshot["ok"] = snapshot["busyShutdown"] is Dictionary<string, object?> busy
                    && busy.TryGetValue("ok", out var busyOk)
                    && busyOk is true;
                WriteEvidence(snapshot);
                // Wait out probe-hold so the final Close is an idle, non-Kill shutdown.
                if (int.TryParse(Environment.GetEnvironmentVariable("SMM_PROBE_HOLD_BUSY_MS"), out var holdMs) && holdMs > 0)
                    await Task.Delay(holdMs + 500);
                Close();
                return;
            }

            if (string.Equals(_options.Scenario, "p4-native-cancel", StringComparison.OrdinalIgnoreCase)
                || string.Equals(_options.Scenario, "p4-native-ok", StringComparison.OrdinalIgnoreCase)
                || string.Equals(_options.Scenario, "live-native-folder", StringComparison.OrdinalIgnoreCase)
                || string.Equals(_options.Scenario, "live-native-file", StringComparison.OrdinalIgnoreCase)
                || string.Equals(_options.Scenario, "live-native-open-path", StringComparison.OrdinalIgnoreCase)
                || string.Equals(_options.Scenario, "active-shutdown", StringComparison.OrdinalIgnoreCase))
            {
                if (string.Equals(_options.Scenario, "live-native-open-path", StringComparison.OrdinalIgnoreCase))
                {
                    var reveal = Path.Combine(_options.IsolatedRoot, "incoming");
                    Directory.CreateDirectory(reveal);
                    snapshot["scenario"] = RunOpenPathScenario(reveal);
                }
                else if (string.Equals(_options.Scenario, "active-shutdown", StringComparison.OrdinalIgnoreCase))
                {
                    snapshot["activeShutdown"] = await RunActiveShutdownAsync();
                    snapshot["ok"] = snapshot["activeShutdown"] is Dictionary<string, object?> row
                        && row.TryGetValue("ok", out var activeOk)
                        && activeOk is true;
                    WriteEvidence(snapshot);
                    if (IsVisible)
                        Close();
                    return;
                }
                else if (string.Equals(_options.Scenario, "live-native-file", StringComparison.OrdinalIgnoreCase))
                {
                    await EvalVoid("window.__smmScenario=null;" +
                        "(rpc('archive-pick-tool',{game:$('game').value},true)" +
                        ".then(r=>window.__smmScenario=r,e=>window.__smmScenario={error:String(e&&e.message||e)}),0)");
                    snapshot["scenario"] = await WaitScenarioAsync(120);
                }
                else
                {
                    await EvalVoid("window.__smmScenario=null;" +
                        "(rpc('archive-pick-source',{game:$('game').value},true)" +
                        ".then(r=>window.__smmScenario=r,e=>window.__smmScenario={error:String(e&&e.message||e)}),0)");
                    snapshot["scenario"] = await WaitScenarioAsync(120);
                }
                snapshot["ok"] = page.TryGetProperty("assets", out var loadedNative) && loadedNative.GetInt32() >= 1;
                WriteEvidence(snapshot);
                Close();
                return;
            }

            var sceneDir = Path.Combine(_options.Evidence, "scenes");
            Directory.CreateDirectory(sceneDir);
            async Task Capture(string name, string? ready = null)
            {
                if (!string.IsNullOrWhiteSpace(ready))
                {
                    for (var i = 0; i < 50; i++)
                    {
                        var ok = await EvalObject($"Boolean({ready})");
                        if (ok.ValueKind is JsonValueKind.True)
                            break;
                        await Task.Delay(40);
                    }
                }
                await Task.Delay(200);
                var geometry = JsonElementToObject(await EvalObject(GeometryScript));
                var shot = Path.Combine(sceneDir, name + ".png");
                await using (var stream = File.Create(shot))
                    await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream);
                scenes[name] = new Dictionary<string, object?> { ["geometry"] = geometry, ["screenshot"] = shot };
            }

            await Capture("library");
            snapshot["whiteRatio"] = await SampleWhiteRatioAsync();
            await EvalVoid("if(S.assets[0]){toggleSelection(S.assets[0].token);inspect(S.assets[0]);}");
            await Capture("inspector", "!!document.getElementById('inspector') && !document.getElementById('inspector').hidden");
            await EvalVoid("$('search').value='Alpha';$('search').dispatchEvent(new Event('input'));");
            await Capture("search");
            await EvalVoid("if(S.assets[1])toggleSelection(S.assets[1].token);");
            await Capture("multiselect");
            await EvalVoid("document.getElementById('deployment-nav').click()");
            await Capture("deployment", "S.space==='deployment' && document.querySelector('h1')?.textContent==='部署工作台'");
            await EvalVoid("document.getElementById('acquisition-nav').click()");
            await Capture("acquire", "S.space==='acquire' && document.querySelector('h1')?.textContent==='获取与同步' && (document.getElementById('summary')?.textContent||'').includes('统一注册')");
            snapshot["heading"] = JsonElementToObject(await EvalObject(HeadingScript));
            await EvalVoid("document.getElementById('custom-nav').click()");
            await Capture("custom", "S.space==='custom' && document.querySelector('h1')?.textContent==='自定义功能'");
            await EvalVoid("document.getElementById('library-nav').click();document.getElementById('app-settings').click()");
            await Capture("settings", "!!document.getElementById('app-settings-dialog')?.open");
            await EvalVoid("document.getElementById('app-settings-dialog')?.close();openGameMenu();");
            await Capture("game_menu");

            if (string.Equals(_options.Scenario, "deploy", StringComparison.OrdinalIgnoreCase))
            {
                await EvalVoid("window.__smmScenario=null;" + DeployScenarioScript);
                snapshot["scenario"] = await WaitScenarioAsync();
            }
            else if (string.Equals(_options.Scenario, "cloud-current-local", StringComparison.OrdinalIgnoreCase))
            {
                await Capture("cloud-current-update-detected",
                    "S.assets.some(row => row.app_id === 916440 && row.cloud_status === 'UPDATE_PENDING')");
                await EvalVoid("""
                    window.__smmScenario = null;
                    (async () => {
                      const samples = S.assets.filter(row => row.app_id === 916440 && row.cloud_status);
                      const asset = samples.find(row => row.cloud_status === 'UPDATE_PENDING') || samples[0];
                      if (!asset || samples.some(row => row.content_status !== 'healthy')) throw Error('Cloud-only Anno fixture not indexed');
                      await inspect(asset);
                      const pending = asset.cloud_status === 'UPDATE_PENDING';
                      const args = {game: $('game').value, snapshot: S.snapshot,
                        token: asset.token, internal_id: asset.internal_id};
                      const packageCount = {};
                      for (const sample of samples) {
                        const index = await rpc('asset-management', {...args, token: sample.token, internal_id: sample.internal_id});
                        packageCount[sample.internal_id] = index.files.files.length;
                      }
                      const renamed = await rpc('metadata-save', {...args,
                        fields: {display_name: 'Isolated Anno Metadata Verified',
                          custom_description: '', user_notes: 'edited with source physically absent'}}, true);
                      if (!renamed.success) throw Error('Detached metadata edit failed');
                      await load();
                      if (!S.assets.some(row => row.internal_id === asset.internal_id
                          && row.name === 'Isolated Anno Metadata Verified')) throw Error('Edited name missing from library');
                      const deployed = [];
                      for (const sample of samples) {
                        const current = S.assets.find(row => row.internal_id === sample.internal_id);
                        try {
                          const installed = await rpc('deploy', {game: $('game').value, snapshot: S.snapshot,
                            token: current.token, internal_id: current.internal_id}, true);
                          deployed.push({id: current.internal_id, ok: installed.success, target: installed.deployment?.target});
                        } catch(error) {
                          deployed.push({id: current.internal_id, ok: false, error: String(error)});
                        }
                        await load();
                      }
                      window.__smmScenario = {ok: deployed.every(row => row.ok), id: asset.internal_id,
                        count: samples.length, pending, packageCount, metadataSaved: true, deployed};
                    })().catch(error => {window.__smmScenario = {ok: false, error: String(error)};});
                    """);
                snapshot["scenario"] = await WaitScenarioAsync();
                if (snapshot["scenario"] is Dictionary<string, object?> assetRow
                    && assetRow.ContainsKey("deployed"))
                {
                    await Capture("cloud-current-deployed");
                    await EvalVoid("""
                        window.__smmScenario = null;
                        (async () => {
                          const deployed = S.assets.filter(row => row.app_id === 916440 && row.deployed);
                          if (!deployed.length) throw Error('Missing deployed Anno fixtures');
                          for (const sample of deployed) {
                            const asset = S.assets.find(row => row.internal_id === sample.internal_id);
                            const removed = await rpc('undeploy', {game: $('game').value, snapshot: S.snapshot,
                              token: asset.token, internal_id: asset.internal_id}, true);
                            if (!removed.success) throw Error(removed.error || 'Undeploy failed');
                            await load();
                          }
                          window.__smmScenario = {ok: true, count: deployed.length, undeployed: !S.assets.some(row => row.deployed)};
                        })().catch(error => {window.__smmScenario = {ok: false, error: String(error)};});
                        """);
                    snapshot["assetUndeploy"] = await WaitScenarioAsync();
                }
            }
            else if (string.Equals(_options.Scenario, "stability", StringComparison.OrdinalIgnoreCase))
            {
                await EvalVoid("document.getElementById('library-nav').click()");
                await Task.Delay(200);
                await MatchCssViewportAsync();
                await EvalVoid("window.__smmStability=null;" + StabilityScript);
                for (var i = 0; i < 80; i++)
                {
                    var raw = await EvalObject("window.__smmStability");
                    if (raw.ValueKind is JsonValueKind.Array)
                    {
                        snapshot["stability"] = JsonElementToObject(raw);
                        break;
                    }
                    await Task.Delay(100);
                }
            }
            else if (string.Equals(_options.Scenario, "native", StringComparison.OrdinalIgnoreCase))
            {
                _ = Task.Run(async () =>
                {
                    for (var i = 0; i < 40; i++)
                    {
                        await Task.Delay(250);
                        if (DismissOwnedDialog())
                            return;
                    }
                });
                await EvalVoid(
                    "window.__smmScenario=null;" +
                    "(rpc('archive-pick-source',{game:$('game').value},true)" +
                    ".then(r=>window.__smmScenario=r,e=>window.__smmScenario={error:String(e&&e.message||e)}),0)");
                snapshot["scenario"] = await WaitScenarioAsync();
            }
            else if (string.Equals(_options.Scenario, "p4", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["p4visual"] = await RunP4VisualAsync(sceneDir);
                snapshot["scenario"] = await RunP4LifecycleAsync();
            }
            else if (string.Equals(_options.Scenario, "p4-native-cancel", StringComparison.OrdinalIgnoreCase)
                     || string.Equals(_options.Scenario, "p4-native-ok", StringComparison.OrdinalIgnoreCase)
                     || string.Equals(_options.Scenario, "live-native-folder", StringComparison.OrdinalIgnoreCase))
            {
                await EvalVoid("window.__smmScenario=null;" +
                    "(rpc('archive-pick-source',{game:$('game').value},true)" +
                    ".then(r=>window.__smmScenario=r,e=>window.__smmScenario={error:String(e&&e.message||e)}),0)");
                snapshot["scenario"] = await WaitScenarioAsync(120);
            }
            else if (string.Equals(_options.Scenario, "live-native-file", StringComparison.OrdinalIgnoreCase))
            {
                await EvalVoid("window.__smmScenario=null;" +
                    "(rpc('archive-pick-tool',{game:$('game').value},true)" +
                    ".then(r=>window.__smmScenario=r,e=>window.__smmScenario={error:String(e&&e.message||e)}),0)");
                snapshot["scenario"] = await WaitScenarioAsync(120);
            }
            else if (string.Equals(_options.Scenario, "live-native-open-path", StringComparison.OrdinalIgnoreCase))
            {
                var reveal = Path.Combine(_options.IsolatedRoot, "incoming");
                Directory.CreateDirectory(reveal);
                snapshot["scenario"] = RunOpenPathScenario(reveal);
            }
            else if (string.Equals(_options.Scenario, "batch-share", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunBatchShareScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> batchRow
                    && batchRow.TryGetValue("ok", out var batchOk)
                    && batchOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "snapshot-ui", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunSnapshotUiScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> snapRow
                    && snapRow.TryGetValue("ok", out var snapOk)
                    && snapOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "modal-isolation", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunModalIsolationScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> modalRow
                    && modalRow.TryGetValue("ok", out var modalOk)
                    && modalOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "other-game-group", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunOtherGameGroupScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> otherRow
                    && otherRow.TryGetValue("ok", out var otherOk)
                    && otherOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "other-registration-e2e", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunOtherRegistrationE2EScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> regE2eRow
                    && regE2eRow.TryGetValue("ok", out var regE2eOk)
                    && regE2eOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "other-import", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunOtherImportScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> importRow
                    && importRow.TryGetValue("ok", out var importOk)
                    && importOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "registration-wizard", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunRegistrationWizardScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> wizRow
                    && wizRow.TryGetValue("ok", out var wizOk)
                    && wizOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "wh3-workbench", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunWh3WorkbenchScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> wh3Row
                    && wh3Row.TryGetValue("ok", out var wh3Ok)
                    && wh3Ok is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "wh3-order-ux", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunWh3OrderUxScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> orderUx
                    && orderUx.TryGetValue("ok", out var orderOk)
                    && orderOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "wh3-order-gui-block", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunWh3OrderGuiBlockScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> guiBlock
                    && guiBlock.TryGetValue("ok", out var guiOk)
                    && guiOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "inspector-latency", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunInspectorLatencyScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> inspRow
                    && inspRow.TryGetValue("ok", out var inspOk)
                    && inspOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "library-status-filter", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["scenario"] = await RunLibraryStatusFilterScenarioAsync(sceneDir);
                if (snapshot["scenario"] is Dictionary<string, object?> statusRow
                    && statusRow.TryGetValue("ok", out var statusOk)
                    && statusOk is true)
                    snapshot["ok"] = true;
            }
            else if (string.Equals(_options.Scenario, "active-shutdown", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["activeShutdown"] = await RunActiveShutdownAsync();
                snapshot["ok"] = snapshot["activeShutdown"] is Dictionary<string, object?> row
                    && row.TryGetValue("ok", out var activeOk)
                    && activeOk is true;
                WriteEvidence(snapshot);
                // External harness may already have closed the window; Close is idempotent.
                if (IsVisible)
                    Close();
                return;
            }
            else if (string.Equals(_options.Scenario, "busy-shutdown", StringComparison.OrdinalIgnoreCase))
            {
                snapshot["busyShutdown"] = await RunBusyShutdownAsync();
            }
            else if (string.Equals(_options.Scenario, "crash", StringComparison.OrdinalIgnoreCase))
            {
                KillOwnedWebView2();
                for (var i = 0; i < 40 && string.IsNullOrEmpty(_processFailed); i++)
                    await Task.Delay(100);
            }

            if (!string.Equals(_options.Scenario, "crash", StringComparison.OrdinalIgnoreCase)
                && !string.Equals(_options.Scenario, "busy-shutdown", StringComparison.OrdinalIgnoreCase))
            {
                Width = 1280;
                Height = 800;
                await Task.Delay(400);
                await Capture("resized");
                Width = 1600;
                Height = 900;
                await Task.Delay(400);
                await Capture("restored");
                WebView.ZoomFactor = 1.25;
                await Task.Delay(400);
                await Capture("zoom125");
                WebView.ZoomFactor = 1.5;
                await Task.Delay(400);
                await Capture("zoom150");
                WebView.ZoomFactor = 1.0;
                await Task.Delay(200);
            }

            snapshot["scenes"] = scenes;
            snapshot["navigations"] = _navigations;
            snapshot["hosts"] = _hosts.ToArray();
            snapshot["pythonPid"] = _python?.Id;
            snapshot["pythonAlive"] = _python is { HasExited: false };
            snapshot["dotnet"] = System.Runtime.InteropServices.RuntimeInformation.FrameworkDescription;
            snapshot["processFailed"] = _processFailed;
            snapshot["pythonAliveAfter"] = _python is { HasExited: false };
            var crashed = string.Equals(_options.Scenario, "crash", StringComparison.OrdinalIgnoreCase);
            if (!crashed)
            {
                snapshot["ipc"] = JsonElementToObject(await EvalObject(
                    "({events:window.__smmIpc?.events||0,orderOk:window.__smmIpc?.orderOk!==false,lastSeq:window.__smmIpc?.lastSeq??null})"));
                var shot = Path.Combine(_options.Evidence, "library.png");
                Directory.CreateDirectory(_options.Evidence);
                await using (var stream = File.Create(shot))
                    await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream);
                snapshot["screenshot"] = shot;
            }
            snapshot["ok"] = crashed
                ? !string.IsNullOrEmpty(_processFailed)
                : page.TryGetProperty("assets", out var loaded) && loaded.GetInt32() >= 1
                    && string.Equals(WebView.CoreWebView2?.Source, "https://smm.local/index.html", StringComparison.OrdinalIgnoreCase);
            if (_options.Scenario == "cloud-current-local")
                snapshot["ok"] = snapshot["ok"] is true
                    && snapshot.GetValueOrDefault("scenario") is Dictionary<string, object?> deployed
                    && deployed.GetValueOrDefault("ok") is true
                    && snapshot.GetValueOrDefault("assetUndeploy") is Dictionary<string, object?> removed
                    && removed.GetValueOrDefault("ok") is true
                    && removed.GetValueOrDefault("undeployed") is true;
        }
        catch (Exception ex)
        {
            snapshot["ok"] = string.Equals(_options.Scenario, "crash", StringComparison.OrdinalIgnoreCase)
                && !string.IsNullOrEmpty(_processFailed);
            snapshot["processFailed"] = _processFailed;
            snapshot["pythonAliveAfter"] = _python is { HasExited: false };
            snapshot["probeError"] = ex.ToString();
            snapshot["scenes"] = scenes;
        }
        WriteEvidence(snapshot);
        Close();
    }

    const string HeadingScript = """
        (() => {
          const el = document.querySelector('.page-heading h1') || document.querySelector('h1');
          if (!el) return null;
          const s = getComputedStyle(el);
          const r = el.getBoundingClientRect();
          const summary = document.getElementById('summary');
          const range = document.createRange();
          range.selectNodeContents(el);
          const tr = range.getBoundingClientRect();
          return {
            text: el.textContent, summary: summary ? summary.textContent : '',
            fontFamily: s.fontFamily, fontSize: s.fontSize, fontWeight: s.fontWeight,
            letterSpacing: s.letterSpacing, dpr: devicePixelRatio,
            elementW: r.width, offsetWidth: el.offsetWidth, scrollWidth: el.scrollWidth,
            textRangeW: tr.width, parentW: el.parentElement ? el.parentElement.getBoundingClientRect().width : 0,
            summaryW: summary ? summary.getBoundingClientRect().width : 0,
            fontsReady: !!(document.fonts && document.fonts.status === 'loaded')
          };
        })()
        """;

    const string DeployScenarioScript = """
        (async () => {
          const wait = (ms) => new Promise(r => setTimeout(r, ms));
          const asset = (S.assets || []).find(a => a.name === 'RoundTripMod') || S.assets[0];
          if (!asset) { window.__smmScenario = {ok:false, error:'no asset'}; return; }
          inspect(asset);
          toggleSelection(asset.token);
          const started = Date.now();
          const pending = runCommand('deploy', {}, {asset, snapshot:S.snapshot, game:$('game').value, epoch:S.epoch});
          document.getElementById('custom-nav').click();
          let result = null;
          let error = '';
          try { result = await pending; }
          catch (exc) { error = String(exc && exc.message || exc); }
          document.getElementById('library-nav').click();
          await wait(400);
          const again = (S.assets || []).find(a => a.internal_id === asset.internal_id);
          window.__smmScenario = {
            ok: !error && !!result && !!(again && again.deployed),
            spaceAfter: S.space,
            deployed: !!(again && again.deployed),
            elapsedMs: Date.now() - started,
            result, error,
            resultsText: document.getElementById('results')?.textContent || ''
          };
        })()
        """;

    async Task MatchCssViewportAsync()
    {
        JsonElement inner = default;
        if (!_options.OuterOnly)
        {
            var targetW = _options.ClientWidth > 0 ? _options.ClientWidth : 1600;
            var targetH = _options.ClientHeight > 0 ? _options.ClientHeight : 840;
            for (var i = 0; i < 24; i++)
            {
                inner = await EvalObject(
                    "({w:innerWidth,h:innerHeight,dpr:devicePixelRatio," +
                    "vvw:visualViewport?visualViewport.width:innerWidth," +
                    "vvh:visualViewport?visualViewport.height:innerHeight," +
                    "scale:visualViewport?visualViewport.scale:1})");
                var w = inner.GetProperty("w").GetDouble();
                var h = inner.GetProperty("h").GetDouble();
                var dpr = Math.Max(0.5, inner.GetProperty("dpr").GetDouble());
                if (Math.Abs(w - targetW) < 1 && Math.Abs(h - targetH) < 1)
                    break;
                await Dispatcher.InvokeAsync(() =>
                    SetClientPixels((int)Math.Round(targetW * dpr), (int)Math.Round(targetH * dpr)));
                await Task.Delay(50);
            }
        }
        inner = await EvalObject(
            "({w:innerWidth,h:innerHeight,dpr:devicePixelRatio," +
            "vvw:visualViewport?visualViewport.width:innerWidth," +
            "vvh:visualViewport?visualViewport.height:innerHeight," +
            "scale:visualViewport?visualViewport.scale:1})");
        var hwnd = new WindowInteropHelper(this).EnsureHandle();
        GetWindowRect(hwnd, out var windowRect);
        GetClientRect(hwnd, out var clientRect);
        _chrome = new Dictionary<string, object?>
        {
            ["windowWidth"] = ActualWidth,
            ["windowHeight"] = ActualHeight,
            ["webViewWidth"] = WebView.ActualWidth,
            ["webViewHeight"] = WebView.ActualHeight,
            ["assignedWidth"] = Width,
            ["inner"] = JsonElementToObject(inner),
            ["zoomFactor"] = WebView.ZoomFactor,
            ["chromeWidth"] = ActualWidth - WebView.ActualWidth,
            ["chromeHeight"] = ActualHeight - WebView.ActualHeight,
            ["win32WindowW"] = windowRect.Right - windowRect.Left,
            ["win32WindowH"] = windowRect.Bottom - windowRect.Top,
            ["win32ClientW"] = clientRect.Right - clientRect.Left,
            ["win32ClientH"] = clientRect.Bottom - clientRect.Top,
            ["outerOnly"] = _options.OuterOnly,
            ["osDpiScale"] = VisualTreeHelper.GetDpi(this).DpiScaleX,
            ["workAreaDip"] = new Dictionary<string, object?>
            {
                ["w"] = SystemParameters.WorkArea.Width,
                ["h"] = SystemParameters.WorkArea.Height
            },
            ["zoomIsNotOsDpi"] = true,
            ["note"] = "WPF Width includes non-client chrome; innerWidth is CSS px of the WebView2 client. ZoomFactor is not OS DPI."
        };
        if (!string.IsNullOrWhiteSpace(_options.Evidence))
        {
            Directory.CreateDirectory(_options.Evidence);
            File.WriteAllText(Path.Combine(_options.Evidence, "chrome.json"),
                JsonSerializer.Serialize(_chrome, new JsonSerializerOptions { WriteIndented = true }));
        }
    }

    void SetClientPixels(int clientPxW, int clientPxH)
    {
        var hwnd = new WindowInteropHelper(this).EnsureHandle();
        GetWindowRect(hwnd, out var windowRect);
        GetClientRect(hwnd, out var clientRect);
        var extraW = (windowRect.Right - windowRect.Left) - (clientRect.Right - clientRect.Left);
        var extraH = (windowRect.Bottom - windowRect.Top) - (clientRect.Bottom - clientRect.Top);
        var dpi = VisualTreeHelper.GetDpi(this);
        Width = (clientPxW + extraW) / dpi.DpiScaleX;
        Height = (clientPxH + extraH) / dpi.DpiScaleY;
        SetWindowPos(hwnd, IntPtr.Zero, 0, 0, clientPxW + extraW, clientPxH + extraH, SwpNomove | SwpNozorder);
        UpdateLayout();
    }

    const uint SwpNomove = 0x0002;
    const uint SwpNozorder = 0x0004;

    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr hWnd, out WinRect lpRect);

    [DllImport("user32.dll")]
    static extern bool GetClientRect(IntPtr hWnd, out WinRect lpRect);

    [DllImport("user32.dll")]
    static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int x, int y, int cx, int cy, uint flags);

    [DllImport("user32.dll")]
    static extern bool SetCursorPos(int x, int y);

    [DllImport("user32.dll")]
    static extern void mouse_event(uint dwFlags, uint dx, uint dy, uint dwData, UIntPtr dwExtraInfo);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint access, bool inherit, int pid);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr handle);

    [DllImport("ntdll.dll")]
    static extern int NtQueryInformationProcess(IntPtr processHandle, int infoClass, ref ProcessBasicInformation info, int size, out int returnLength);

    [DllImport("user32.dll")]
    static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr hWnd, out int lpdwProcessId);

    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetClassName(IntPtr hWnd, char[] lpClassName, int nMaxCount);

    [DllImport("user32.dll")]
    static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [StructLayout(LayoutKind.Sequential)]
    struct ProcessBasicInformation
    {
        public IntPtr ExitStatus;
        public IntPtr PebBaseAddress;
        public IntPtr AffinityMask;
        public IntPtr BasePriority;
        public IntPtr UniqueProcessId;
        public IntPtr InheritedFromUniqueProcessId;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct WinRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct WinPoint
    {
        public int X;
        public int Y;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct MinMaxInfo
    {
        public WinPoint Reserved;
        public WinPoint MaxSize;
        public WinPoint MaxPosition;
        public WinPoint MinTrackSize;
        public WinPoint MaxTrackSize;
    }

    IntPtr WndProc(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        const int wmGetMinMaxInfo = 0x0024;
        if (msg == wmGetMinMaxInfo && _options.ClientWidth > 0 && !_options.OuterOnly)
        {
            var info = Marshal.PtrToStructure<MinMaxInfo>(lParam);
            info.MaxTrackSize = new WinPoint { X = 16384, Y = 16384 };
            Marshal.StructureToPtr(info, lParam, true);
        }
        return IntPtr.Zero;
    }

    const string StabilityScript = """
        (async () => {
          const wait = (ms) => new Promise(r => setTimeout(r, ms));
          const shot = (name) => {
            const card = document.querySelector('.card');
            const r = card ? card.getBoundingClientRect() : null;
            const insp = document.getElementById('inspector');
            return {
              name, space: S.space, scroll: document.getElementById('viewport')?.scrollTop || 0,
              cards: document.querySelectorAll('.card').length,
              card: r ? {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)} : null,
              inspectorHidden: !insp || insp.hidden, inner: innerWidth
            };
          };
          const frames = [];
          const vp = document.getElementById('viewport');
          frames.push(shot('start'));
          if (vp) {
            vp.scrollTop = 400; await wait(80); frames.push(shot('scroll1'));
            vp.scrollTop = 1800; await wait(80); frames.push(shot('scroll2'));
            vp.scrollTop = 0; await wait(80); frames.push(shot('scrollHome'));
          }
          for (let i = 0; i < Math.min(8, (S.assets||[]).length); i++) {
            inspect(S.assets[i]); await wait(40);
          }
          frames.push(shot('inspectorBurst'));
          document.getElementById('search').value = 'Alpha';
          document.getElementById('search').dispatchEvent(new Event('input'));
          await wait(80); frames.push(shot('search'));
          document.getElementById('search').value = '';
          document.getElementById('search').dispatchEvent(new Event('input'));
          await wait(80); frames.push(shot('searchClear'));
          for (const id of ['deployment-nav','acquisition-nav','custom-nav','library-nav']) {
            document.getElementById(id).click(); await wait(160);
            frames.push(shot(id));
          }
          window.__smmStability = frames;
        })()
        """;

    async Task<object?> RunBatchShareScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            // Prefer Stardew Valley when present in the isolated library.
            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "const opt=[...document.getElementById('game').options].find(o=>o.value==='413150');" +
                "if(opt){document.getElementById('game').value='413150';await load();}" +
                "window.__smmScenario={game:document.getElementById('game').value};})()");
            report["gameSelect"] = await WaitScenarioAsync(60);

            await EvalVoid("document.getElementById('acquisition-nav').click()");
            await Task.Delay(250);
            var entry = JsonElementToObject(await EvalObject(
                "({hasAdd:!!document.getElementById('acquisition-add')," +
                "hasBatch:!!document.getElementById('batch-share-open')," +
                "hasActions:!!document.querySelector('.registration-entry-actions')," +
                "addLeftOfBatch:(()=>{const a=document.getElementById('acquisition-add');" +
                "const b=document.getElementById('batch-share-open');" +
                "if(!a||!b)return false;return a.getBoundingClientRect().left<=b.getBoundingClientRect().left;})()})"));
            report["entry"] = entry;
            await CaptureScene(sceneDir, "acquire_entry");

            await EvalVoid("document.getElementById('acquisition-add').click()");
            await Task.Delay(200);
            var addOpen = JsonElementToObject(await EvalObject(
                "({open:!!document.getElementById('registration-dialog')?.open," +
                "heading:(document.getElementById('registration-heading')?.textContent||'')})"));
            report["addMod"] = addOpen;
            await CaptureScene(sceneDir, "add_mod");
            await EvalVoid("document.getElementById('registration-dialog')?.close()");

            await EvalVoid("document.getElementById('batch-share-open').click()");
            await Task.Delay(200);
            await CaptureScene(sceneDir, "batch_share_open");

            var inputPath = "";
            if (!string.IsNullOrWhiteSpace(_options.Evidence))
            {
                var candidate = Path.Combine(_options.Evidence, "batch-share-input.txt");
                if (File.Exists(candidate))
                    inputPath = candidate;
            }
            if (string.IsNullOrWhiteSpace(inputPath))
            {
                var fallback = Path.Combine(
                    InstallPaths.ResourceRoot(_options.RepoRoot),
                    "tests", "fixtures", "batch_share", "stardew_share_37.txt");
                if (File.Exists(fallback))
                    inputPath = fallback;
            }
            if (string.IsNullOrWhiteSpace(inputPath))
                throw new InvalidOperationException("missing batch-share-input.txt");

            var paste = File.ReadAllText(inputPath);
            var pasteJson = System.Text.Json.JsonSerializer.Serialize(paste);
            await EvalVoid("document.getElementById('batch-share-source').value='nexus';");

            async Task<object?> MeasureBatchLayoutAsync() =>
                JsonElementToObject(await EvalObject(
                    "(()=>{const dlg=document.getElementById('batch-share-dialog');" +
                    "const grid=document.querySelector('#batch-share-dialog .batch-share-grid');" +
                    "const pasteEl=document.querySelector('#batch-share-dialog .batch-share-paste');" +
                    "const previewEl=document.querySelector('#batch-share-dialog .batch-share-preview');" +
                    "const ta=document.getElementById('batch-share-text');" +
                    "const heading=pasteEl?.querySelector('h3');" +
                    "const list=document.getElementById('batch-share-list');" +
                    "const confirm=document.getElementById('batch-share-confirm');" +
                    "const parseBtn=document.getElementById('batch-share-parse');" +
                    "const footer=dlg?.querySelector('footer');" +
                    "const dr=dlg?.getBoundingClientRect(); const fr=footer?.getBoundingClientRect();" +
                    "const pr=pasteEl?.getBoundingClientRect(); const vr=previewEl?.getBoundingClientRect();" +
                    "const tr=ta?.getBoundingClientRect(); const gr=grid?.getBoundingClientRect();" +
                    "const hr=heading?.getBoundingClientRect();" +
                    "return {listScroll:(list?.scrollHeight||0)>(list?.clientHeight||0)," +
                    "confirmVisible:!!confirm && !confirm.hidden && (confirm.getBoundingClientRect().bottom<=(window.innerHeight||0)+1)," +
                    "parseVisible:!!parseBtn && !parseBtn.hidden && (parseBtn.getBoundingClientRect().width>40)," +
                    "footerInDialog:!!fr && !!dr && fr.bottom<=dr.bottom+2," +
                    "rowCount:document.querySelectorAll('#batch-share-list .batch-share-row').length," +
                    "counts:document.getElementById('batch-share-counts')?.textContent||''," +
                    "game:document.getElementById('batch-share-game')?.textContent||''," +
                    "source:document.getElementById('batch-share-source')?.value||''," +
                    "textWidth:tr?.width||0,pasteWidth:pr?.width||0,previewWidth:vr?.width||0,gridWidth:gr?.width||0," +
                    "textFillsPaste:!!tr && !!pr && tr.width>=pr.width*0.92," +
                    "columnsBalanced:!!pr && !!vr && !!gr && Math.abs(pr.width-vr.width)<=Math.max(48,gr.width*0.12)," +
                    "headingAboveText:!!hr && !!tr && hr.bottom<=tr.top+2," +
                    "textWiderThan200:!!tr && tr.width>=280};})()"));

            report["layoutOpen"] = await MeasureBatchLayoutAsync();

            // Auto-parse path: set value then fire input (same path as paste/typing).
            await EvalVoid($"document.getElementById('batch-share-text').value={pasteJson};");
            await EvalVoid("document.getElementById('batch-share-text').dispatchEvent(new Event('input',{bubbles:true}))");
            object? autoPreview = null;
            for (var i = 0; i < 160; i++)
            {
                var ready = JsonElementToObject(await EvalObject(
                    "({done:!!window.batchSharePreview,counts:document.getElementById('batch-share-counts')?.textContent||''," +
                    "status:document.getElementById('batch-share-status')?.textContent||''})"));
                if (ready is Dictionary<string, object?> readyRow
                    && readyRow.TryGetValue("done", out var done)
                    && done is true)
                {
                    autoPreview = ready;
                    break;
                }
                await Task.Delay(100);
            }
            report["autoParse"] = autoPreview ?? new Dictionary<string, object?> { ["done"] = false };
            await CaptureScene(sceneDir, "batch_share_preview");

            // Manual re-parse: tweak text then click 解析预览.
            await EvalVoid(
                "(()=>{const ta=document.getElementById('batch-share-text');" +
                "ta.value=ta.value.replace('(13005)','(13005) 手动重解析');" +
                "ta.dispatchEvent(new Event('input',{bubbles:true}));})()");
            await Task.Delay(200);
            await EvalVoid("document.getElementById('batch-share-parse').click()");
            object? manualPreview = null;
            for (var i = 0; i < 120; i++)
            {
                var ready = JsonElementToObject(await EvalObject(
                    "({done:!!window.batchSharePreview,counts:document.getElementById('batch-share-counts')?.textContent||''," +
                    "status:document.getElementById('batch-share-status')?.textContent||''})"));
                if (ready is Dictionary<string, object?> readyRow
                    && readyRow.TryGetValue("done", out var done)
                    && done is true
                    && readyRow.TryGetValue("status", out var status)
                    && status is string statusText
                    && statusText.Contains("尚未注册", StringComparison.Ordinal))
                {
                    manualPreview = ready;
                    break;
                }
                await Task.Delay(100);
            }
            report["manualParse"] = manualPreview ?? new Dictionary<string, object?> { ["done"] = false };
            await CaptureScene(sceneDir, "batch_share_manual_parse");

            var layout = await MeasureBatchLayoutAsync();
            report["layout"] = layout;

            var previewMeta = JsonElementToObject(await EvalObject(
                "(()=>{const p=window.batchSharePreview||{};" +
                "const rows=p.rows||[];" +
                "return {parsed:p.counts?.parsed||0,ready:p.counts?.ready||0,unique:p.counts?.unique||0," +
                "ids:rows.filter(r=>r.external_id).map(r=>r.external_id)," +
                "urls:rows.filter(r=>r.url).map(r=>r.url).slice(0,8)," +
                "readyIds:rows.filter(r=>r.enabled&&r.state==='ready').map(r=>r.id)};})()"));
            report["previewMeta"] = previewMeta;

            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "try{const btn=document.getElementById('batch-share-confirm');" +
                "if(btn && !btn.hidden){btn.click();" +
                "for(let i=0;i<240;i++){await new Promise(r=>setTimeout(r,100));" +
                "if(!document.getElementById('batch-share-dialog')?.open)break;}" +
                "window.__smmScenario={confirmed:true," +
                "message:document.getElementById('acquisition-message')?.textContent||''," +
                "pinned:(S.pinnedNewIds||[]).length," +
                "assets:(S.assets||[]).length," +
                "sessionHead:(S.sessionOrder||[]).slice(0,8)};}" +
                "else{window.__smmScenario={confirmed:false,reason:'no-confirm'};}" +
                "}catch(e){window.__smmScenario={error:String(e&&e.message||e)};}})()");
            report["confirm"] = await WaitScenarioAsync(180);
            await CaptureScene(sceneDir, "batch_share_after_confirm");

            await EvalVoid("document.getElementById('batch-share-open').click()");
            await Task.Delay(150);
            await EvalVoid("document.getElementById('batch-share-cancel').click()");
            await Task.Delay(100);
            report["cancelReopen"] = JsonElementToObject(await EvalObject(
                "({closed:!document.getElementById('batch-share-dialog')?.open," +
                "addStill:!!document.getElementById('acquisition-add')})"));

            await EvalVoid("document.getElementById('library-nav').click()");
            await Task.Delay(200);
            await CaptureScene(sceneDir, "library_after_batch");
            report["library"] = JsonElementToObject(await EvalObject(
                "({space:S.space,assets:(S.assets||[]).length,session:(S.sessionOrder||[]).length})"));

            static bool Flag(object? value) => value is true;
            static bool AtLeast(object? value, long min) =>
                value is long l && l >= min
                || value is int i && i >= min
                || value is double d && d >= min;

            var parsedOk = previewMeta is Dictionary<string, object?> pm
                && pm.TryGetValue("parsed", out var parsedObj)
                && AtLeast(parsedObj, 37);
            var entryOk = entry is Dictionary<string, object?> er
                && er.TryGetValue("hasAdd", out var ha) && Flag(ha)
                && er.TryGetValue("hasBatch", out var hb) && Flag(hb)
                && er.TryGetValue("addLeftOfBatch", out var left) && Flag(left);
            var addOk = addOpen is Dictionary<string, object?> ao
                && ao.TryGetValue("open", out var openAdd) && Flag(openAdd);
            var layoutOk = layout is Dictionary<string, object?> lo
                && lo.TryGetValue("footerInDialog", out var footerOk) && Flag(footerOk)
                && lo.TryGetValue("textFillsPaste", out var fills) && Flag(fills)
                && lo.TryGetValue("columnsBalanced", out var balanced) && Flag(balanced)
                && lo.TryGetValue("headingAboveText", out var headingOk) && Flag(headingOk)
                && lo.TryGetValue("textWiderThan200", out var wide) && Flag(wide)
                && lo.TryGetValue("parseVisible", out var parseVis) && Flag(parseVis);
            var autoOk = report["autoParse"] is Dictionary<string, object?> ap
                && ap.TryGetValue("done", out var autoDone) && Flag(autoDone);
            var manualOk = report["manualParse"] is Dictionary<string, object?> mp
                && mp.TryGetValue("done", out var manDone) && Flag(manDone);
            var confirmOk = report["confirm"] is Dictionary<string, object?> cr
                && cr.TryGetValue("confirmed", out var conf) && Flag(conf);
            report["ok"] = parsedOk && entryOk && addOk && layoutOk && autoOk && manualOk && confirmOk;
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
            HostLog.Write("batch-share-scenario-failed", ex.Message);
        }
        return report;
    }

    async Task<object?> MeasureClosedDialogAsync(string id) =>
        JsonElementToObject(await EvalObject(
            "(()=>{const d=document.getElementById(" + System.Text.Json.JsonSerializer.Serialize(id) + ");" +
            "if(!d)return {exists:false};" +
            "const cs=getComputedStyle(d); const r=d.getBoundingClientRect();" +
            "return {exists:true,open:!!d.open,hiddenAttr:d.hasAttribute('hidden')," +
            "display:cs.display,visibility:cs.visibility,position:cs.position," +
            "zIndex:cs.zIndex,width:r.width,height:r.height,top:r.top,left:r.left," +
            "inFlow:cs.display!=='none'&&cs.visibility!=='hidden'&&r.height>0," +
            "parent:d.parentElement?.id||d.parentElement?.tagName||''};})()"));

    async Task<object?> RunOtherImportScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='__other__';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(500);
            for (var i = 0; i < 50; i++)
            {
                var ready = await EvalObject("S.assets && document.getElementById('game').value==='__other__'");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }

            await EvalVoid("document.getElementById('library-nav')?.click();");
            await Task.Delay(150);
            await EvalVoid("openRegistration();");
            await Task.Delay(450);

            var layout = JsonElementToObject(await EvalObject(
                "(()=>{const d=document.getElementById('registration-dialog');" +
                "const cs=getComputedStyle(d);const r=d.getBoundingClientRect();" +
                "const belonging=document.getElementById('wizard-belonging');" +
                "const modes=[...document.querySelectorAll('#registration-mode-group [data-reg-mode]')].map(b=>({mode:b.dataset.regMode,active:b.classList.contains('is-active'),text:b.textContent.trim(),disabled:!!b.disabled}));" +
                "const footer=d.querySelector('footer');const fr=footer?.getBoundingClientRect();" +
                "const pick=document.getElementById('import-pick');" +
                "return {open:!!d.open,mode:d.dataset.mode||'',heading:document.getElementById('registration-heading')?.textContent||''," +
                "subtitle:document.getElementById('registration-subtitle')?.textContent||''," +
                "display:cs.display,width:r.width,height:r.height,top:r.top,left:r.left," +
                "belongingVisible:!!belonging&&!belonging.hidden," +
                "modes,pickLabel:pick?.textContent||''," +
                "sourceDefault:document.getElementById('local-platform')?.value||''," +
                "nextVisible:!document.getElementById('registration-next')?.hidden," +
                "nextLabel:document.getElementById('registration-next')?.textContent||''," +
                "cancelVisible:!document.getElementById('registration-cancel')?.hidden," +
                "classicHidden:!!document.getElementById('registration-inputs')?.hidden," +
                "steps:[...document.querySelectorAll('#registration-steps-classic li')].map(li=>li.textContent.replace(/\\s+/g,' ').trim())," +
                "footerBottom:fr?(fr.bottom<= (window.innerHeight+2)):false," +
                "belongingSelect:!!document.getElementById('other-belonging-select')," +
                "createBtn:!!document.getElementById('other-create-game')," +
                "manageBtn:!!document.getElementById('other-manage-games')};})()"));
            report["layout"] = layout;
            await CaptureScene(sceneDir, "other_import_empty");

            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "try{const ctx={game:$('game').value,snapshot:S.snapshot,epoch:S.epoch};" +
                "const r=await rpc('other-game-create',{...ctx,name:'独立游戏 A'},true);" +
                "otherCustomGames=r.games||[];S.customGames=otherCustomGames.slice();" +
                "fillOtherBelongingSelect(r.game?.name||'独立游戏 A');" +
                "window.__smmScenario={name:r.game?.name||'',count:(r.games||[]).length,belonging:$('other-belonging-select').value};" +
                "}catch(e){window.__smmScenario={error:String(e&&e.message||e)};}})()");
            report["createdGame"] = await WaitScenarioAsync(80);
            await CaptureScene(sceneDir, "other_import_game_selected");

            await EvalVoid(
                "window.__smmScenario=null;(async()=>{try{" +
                "const acq=await rpc('acquisition');const incoming=acq.incoming||'';" +
                "if(!incoming){window.__smmScenario={ok:false,reason:'no-incoming'};return;}" +
                "const probe=await rpc('admit-import-paths',{game:$('game').value,snapshot:S.snapshot,epoch:S.epoch," +
                "paths:[incoming.replace(/[\\\\/]+$/,'')+'\\\\sample_mod']},true).catch(e=>({error:String(e&&e.message||e)}));" +
                "if(probe.error){window.__smmScenario={ok:false,reason:probe.error,incoming};return;}" +
                "setWizardInputMode('folder',{clearSource:false});" +
                "$('import-source').value=(probe.sources&&probe.sources[0])||'';" +
                "localArchivePaths=[];" +
                "$('import-title').value='样本 Mod';" +
                "await $('registration-next').onclick();" +
                "const stage=$('registration-dialog').dataset.stage;" +
                "if(stage==='review')await $('registration-next').onclick();" +
                "const previewOpen=$('registration-dialog').dataset.stage==='confirm';" +
                "window.__smmScenario={ok:previewOpen||!!$('registration-error').textContent,previewOpen,stage:$('registration-dialog').dataset.stage," +
                "error:$('registration-error').textContent||'',sources:probe.sources||[],incoming};" +
                "}catch(e){window.__smmScenario={ok:false,reason:String(e&&e.message||e)};}})()");
            report["importPreview"] = await WaitScenarioAsync(120);
            await CaptureScene(sceneDir, "other_import_preview_or_error");

            await EvalVoid("if(document.getElementById('registration-dialog').open)document.getElementById('registration-dialog').close();");
            await Task.Delay(200);
            var closed = await MeasureClosedDialogAsync("registration-dialog");
            report["closedDialog"] = closed;

            await EvalVoid("document.getElementById('game').value='413150';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(400);
            await EvalVoid("openRegistration();");
            await Task.Delay(350);
            var classic = JsonElementToObject(await EvalObject(
                "(()=>{const d=document.getElementById('registration-dialog');" +
                "const belonging=document.getElementById('wizard-belonging');" +
                "return {open:!!d.open,mode:d.dataset.mode||''," +
                "heading:document.getElementById('registration-heading')?.textContent||''," +
                "otherPanelHidden:!belonging||!!belonging.hidden," +
                "classicVisible:!!document.getElementById('registration-mode-group')&&!document.getElementById('wizard-mode-card')?.hidden," +
                "pickLabel:document.getElementById('import-pick')?.textContent||''};})()"));
            report["classicSteam"] = classic;
            await CaptureScene(sceneDir, "steam_import_unchanged");
            await EvalVoid("if(document.getElementById('registration-dialog').open)document.getElementById('registration-dialog').close();");

            static bool Flag(object? value) => value is true;
            var layoutOk = layout is Dictionary<string, object?> L
                && Flag(L.TryGetValue("open", out var op) ? op : null)
                && L.TryGetValue("mode", out var mode) && mode is string ms && ms == "other"
                && L.TryGetValue("heading", out var h) && h is string hs && hs.Contains("其它")
                && Flag(L.TryGetValue("classicHidden", out var ch) ? ch : null)
                && Flag(L.TryGetValue("nextVisible", out var nv) ? nv : null)
                && Flag(L.TryGetValue("cancelVisible", out var cv) ? cv : null)
                && L.TryGetValue("sourceDefault", out var src) && src is string ss && ss == "Other"
                && Flag(L.TryGetValue("belongingVisible", out var bv) ? bv : null)
                && Flag(L.TryGetValue("belongingSelect", out var bs) ? bs : null)
                && Flag(L.TryGetValue("createBtn", out var cb) ? cb : null)
                && Flag(L.TryGetValue("manageBtn", out var mb) ? mb : null);
            var classicOk = classic is Dictionary<string, object?> C
                && (C.TryGetValue("mode", out var cm) ? cm : "") is string cms && string.IsNullOrEmpty(cms)
                && Flag(C.TryGetValue("otherPanelHidden", out var oph) ? oph : null)
                && Flag(C.TryGetValue("classicVisible", out var clv) ? clv : null);
            var closedOk = closed is Dictionary<string, object?> Cd
                && !(Cd.TryGetValue("inFlow", out var flow) && Flag(flow));
            report["ok"] = layoutOk && classicOk && closedOk;
            report["checks"] = new Dictionary<string, object?>
            {
                ["layoutOk"] = layoutOk,
                ["classicOk"] = classicOk,
                ["closedOk"] = closedOk,
            };
        }
        catch (Exception ex)
        {
            report["error"] = ex.Message;
            report["ok"] = false;
        }
        return report;
    }

    async Task<object?> RunOtherRegistrationE2EScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("window.__promptCalled=false;window.prompt=function(){window.__promptCalled=true;return null;};");
            await EvalVoid("document.getElementById('game').value='__other__';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(450);
            await EvalVoid("document.getElementById('library-add')?.click();");
            await Task.Delay(400);
            await CaptureScene(sceneDir, "01_step1_initial");

            // 1. Open inline create game, test cancel & validation (empty, duplicate), then create.
            await EvalVoid("document.getElementById('other-create-game').click();");
            await Task.Delay(120);
            await EvalVoid("document.getElementById('other-create-cancel').click();");
            await Task.Delay(100);
            var afterCancel = JsonElementToObject(await EvalObject("({inlineHidden:document.getElementById('other-create-inline').hidden,promptCalled:window.__promptCalled})"));
            report["after_cancel"] = afterCancel;

            await EvalVoid("document.getElementById('other-create-game').click();");
            await Task.Delay(100);
            await EvalVoid("document.getElementById('other-create-submit').click();");
            await Task.Delay(100);
            var emptyErr = (await EvalObject("document.getElementById('other-create-error').textContent||''")).GetString() ?? "";
            report["empty_error"] = emptyErr;

            await EvalVoid("document.getElementById('other-create-name').value='小众游戏 A';document.getElementById('other-create-submit').click();");
            await Task.Delay(120);
            var dupErr = (await EvalObject("document.getElementById('other-create-error').textContent||''")).GetString() ?? "";
            report["dup_error"] = dupErr;

            await EvalVoid("document.getElementById('other-create-name').value='杀戮尖塔 2';");
            await Task.Delay(100);
            var step1Rect = JsonElementToObject(await EvalObject(
                "(()=>{const r=id=>document.getElementById(id).getBoundingClientRect();" +
                "const sel=r('other-belonging-select'),btn=r('other-create-game'),mgr=r('other-manage-games');" +
                "const cin=r('other-create-name'),can=r('other-create-cancel'),sub=r('other-create-submit');" +
                "const sc=document.getElementById('wizard-scroll');" +
                "return {selTop:sel.top,selBot:sel.bottom,selH:sel.height,btnTop:btn.top,btnBot:btn.bottom,btnH:btn.height,mgrTop:mgr.top,mgrH:mgr.height," +
                "cinTop:cin.top,cinBot:cin.bottom,cinH:cin.height,canTop:can.top,canBot:can.bottom,canH:can.height,subTop:sub.top,subBot:sub.bottom,subH:sub.height," +
                "overflowX:sc.scrollWidth>sc.clientWidth+1};})()"
            ));
            report["step1_rect"] = step1Rect;
            await CaptureScene(sceneDir, "02_inline_create_game");

            await EvalVoid("document.getElementById('other-create-submit').click();");
            await Task.Delay(450);
            var createdState = JsonElementToObject(await EvalObject("({selected:document.getElementById('other-belonging-select').value,inlineHidden:document.getElementById('other-create-inline').hidden,promptCalled:window.__promptCalled})"));
            report["created_state"] = createdState;

            // 2. Switch to URL mode, capture step 1.
            await EvalVoid("document.querySelector('#registration-mode-group [data-reg-mode=\"url\"]').click();");
            await Task.Delay(150);
            await CaptureScene(sceneDir, "03_step1_url_mode");

            // 3. Go to Step 2, fill Other platform + title + URL.
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(200);
            await EvalVoid(
                "(()=>{const p=document.getElementById('registration-platform');p.value='Other';p.dispatchEvent(new Event('change'));" +
                "document.getElementById('registration-name').value='测试 Mod 111';" +
                "document.getElementById('registration-url').value='https://example.com/mods/350';})()"
            );
            await Task.Delay(150);
            var step2Rect = JsonElementToObject(await EvalObject(
                "(()=>{const r=id=>document.getElementById(id).getBoundingClientRect();" +
                "const lp=r('wizard-url-platform-label'),ln=r('wizard-reg-name-label');" +
                "const sp=r('registration-platform'),sn=r('registration-name'),su=r('registration-url');" +
                "const sc=document.getElementById('wizard-scroll');" +
                "return {vw:window.innerWidth,lpTop:lp.top,lnTop:ln.top," +
                "spTop:sp.top,spBot:sp.bottom,spH:sp.height,snTop:sn.top,snBot:sn.bottom,snH:sn.height," +
                "suW:su.width,overflowX:sc.scrollWidth>sc.clientWidth+1};})()"
            ));
            report["step2_rect"] = step2Rect;
            await CaptureScene(sceneDir, "04_step2_fill_info");

            // 4. Back to Step 1 and forward again -> verify form values preserved.
            await EvalVoid("document.getElementById('registration-back').click();");
            await Task.Delay(150);
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(150);
            var preserved = JsonElementToObject(await EvalObject(
                "({platform:document.getElementById('registration-platform').value," +
                "name:document.getElementById('registration-name').value," +
                "url:document.getElementById('registration-url').value," +
                "belonging:document.getElementById('other-belonging-select').value})"
            ));
            report["preserved"] = preserved;

            // 5. Preview (Step 3).
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(500);
            var previewText = (await EvalObject("document.getElementById('registration-preview').innerText||''")).GetString() ?? "";
            var errText = (await EvalObject("document.getElementById('registration-error').textContent||''")).GetString() ?? "";
            report["preview_text"] = previewText;
            report["preview_error"] = errText;
            await CaptureScene(sceneDir, "05_step3_confirm");

            // 6. Confirm registration -> verify dialog closed & asset appears in library.
            await EvalVoid("document.getElementById('registration-confirm').click();");
            for (int i = 0; i < 40; i++)
            {
                await Task.Delay(200);
                var open = (await EvalObject("String(document.getElementById('registration-dialog').open)")).GetString() ?? "";
                if (open == "false") break;
            }
            await Task.Delay(400);
            var afterConfirm = JsonElementToObject(await EvalObject(
                "({dialogOpen:document.getElementById('registration-dialog').open," +
                "error:document.getElementById('registration-error').textContent||''," +
                "caption:document.getElementById('game-caption').textContent||''," +
                "assets:S.assets.map(a=>({name:a.name,game:a.game_name,platform:a.platform,url:a.source_url}))})"
            ));
            report["after_confirm"] = afterConfirm;
            await CaptureScene(sceneDir, "06_after_register_library");

            // 7. Error preservation check: open again for existing game, try Nexus invalid URL, verify inputs stay intact.
            await EvalVoid("document.getElementById('library-add')?.click();");
            await Task.Delay(350);
            await EvalVoid("document.getElementById('other-belonging-select').value='杀戮尖塔 2';document.getElementById('other-belonging-select').dispatchEvent(new Event('change'));");
            await EvalVoid("document.querySelector('#registration-mode-group [data-reg-mode=\"url\"]').click();");
            await Task.Delay(120);
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(150);
            await EvalVoid(
                "(()=>{const p=document.getElementById('registration-platform');p.value='Nexus';p.dispatchEvent(new Event('change'));" +
                "document.getElementById('registration-name').value='失败保留测试';" +
                "document.getElementById('registration-url').value='https://evil.example/not-nexus';})()"
            );
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(400);
            var failState = JsonElementToObject(await EvalObject(
                "({stage:document.getElementById('registration-dialog').dataset.stage," +
                "error:document.getElementById('registration-error').textContent||''," +
                "name:document.getElementById('registration-name').value," +
                "url:document.getElementById('registration-url').value})"
            ));
            report["fail_state"] = failState;
            await EvalVoid("if(document.getElementById('registration-dialog').open)document.getElementById('registration-dialog').close();");

            static double Num(Dictionary<string, object?> d, string k) =>
                d.TryGetValue(k, out var v) && v is IConvertible c ? Convert.ToDouble(c) : double.NaN;
            bool step1GeomOk = step1Rect is Dictionary<string, object?> s1
                && Math.Abs(Num(s1, "selTop") - Num(s1, "btnTop")) <= 2.0
                && Math.Abs(Num(s1, "selBot") - Num(s1, "btnBot")) <= 2.0
                && Math.Abs(Num(s1, "cinTop") - Num(s1, "subTop")) <= 2.0
                && Math.Abs(Num(s1, "cinBot") - Num(s1, "subBot")) <= 2.0
                && s1["overflowX"] is false;
            bool step2GeomOk = step2Rect is Dictionary<string, object?> s2
                && s2["overflowX"] is false
                && (Num(s2, "vw") <= 1280.0
                    || (Math.Abs(Num(s2, "spTop") - Num(s2, "snTop")) <= 2.0
                        && Math.Abs(Num(s2, "spBot") - Num(s2, "snBot")) <= 2.0
                        && Math.Abs(Num(s2, "spH") - Num(s2, "snH")) <= 2.0
                        && Math.Abs(Num(s2, "lpTop") - Num(s2, "lnTop")) <= 2.0));

            bool ok = step1GeomOk && step2GeomOk
                && afterCancel is Dictionary<string, object?> ac && ac["inlineHidden"] is true && ac["promptCalled"] is false
                && !string.IsNullOrEmpty(emptyErr) && !string.IsNullOrEmpty(dupErr)
                && createdState is Dictionary<string, object?> cs && (cs["selected"] as string) == "杀戮尖塔 2" && cs["promptCalled"] is false
                && preserved is Dictionary<string, object?> pr && (pr["name"] as string) == "测试 Mod 111" && (pr["url"] as string) == "https://example.com/mods/350"
                && previewText.Contains("杀戮尖塔 2") && previewText.Contains("https://example.com/mods/350")
                && afterConfirm is Dictionary<string, object?> af && af["dialogOpen"] is false
                && failState is Dictionary<string, object?> fs && (fs["name"] as string) == "失败保留测试" && (fs["url"] as string) == "https://evil.example/not-nexus" && !string.IsNullOrEmpty(fs["error"] as string);
            report["ok"] = ok;
        }
        catch (Exception ex)
        {
            report["exception"] = ex.ToString();
        }
        return report;
    }

    async Task<object?> RunRegistrationWizardScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='413150';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(400);
            await EvalVoid("document.getElementById('library-nav')?.click();");
            await Task.Delay(150);
            await EvalVoid("openRegistration();");
            await Task.Delay(400);

            async Task<object?> ModeShot(string mode, string scene)
            {
                await EvalVoid($"setWizardInputMode('{mode}');");
                await Task.Delay(120);
                var row = JsonElementToObject(await EvalObject(
                    "(()=>{const pick=document.getElementById('import-pick');" +
                    "return {mode:wizardInputMode,kind:document.getElementById('registration-kind').value," +
                    "format:document.getElementById('import-kind').value," +
                    "pick:pick?.textContent||'',pickVisible:!!pick&&!pick.closest('[hidden]')&&!document.getElementById('wizard-content-local')?.hidden," +
                    "localVisible:!document.getElementById('wizard-content-local')?.hidden," +
                    "urlVisible:!document.getElementById('wizard-content-url')?.hidden," +
                    "offlineVisible:!document.getElementById('registration-offline-fields')?.hidden," +
                    "workshopVisible:!document.getElementById('workshop-fields')?.hidden," +
                    "next:document.getElementById('registration-next')?.textContent||''," +
                    "stage:document.getElementById('registration-dialog').dataset.stage||''};})()"));
                await CaptureScene(sceneDir, scene);
                return row;
            }

            report["folder"] = await ModeShot("folder", "wizard_mode_folder");
            report["zip"] = await ModeShot("zip", "wizard_mode_zip");
            // Batch is disabled for Steam-local identity; switch platform first.
            await EvalVoid("document.getElementById('local-platform').value='Other';updateLocalPlatform();");
            report["batch"] = await ModeShot("batch", "wizard_mode_batch");
            report["url"] = await ModeShot("url", "wizard_mode_url");
            report["offline"] = await ModeShot("offline", "wizard_mode_offline");
            report["workshop"] = await ModeShot("workshop", "wizard_mode_workshop");

            await EvalVoid("setWizardInputMode('folder');document.getElementById('import-source').value='C:\\\\tmp\\\\sample_mod';");
            await EvalVoid("document.getElementById('registration-next').click();");
            await Task.Delay(200);
            var review = JsonElementToObject(await EvalObject(
                "(()=>({stage:document.getElementById('registration-dialog').dataset.stage," +
                "platformVisible:!document.getElementById('wizard-platform-label')?.hidden," +
                "next:document.getElementById('registration-next')?.textContent||''," +
                "back:!document.getElementById('registration-back')?.hidden}))()"));
            report["review"] = review;
            await CaptureScene(sceneDir, "wizard_step_review");

            await EvalVoid("document.getElementById('registration-back').click();");
            await Task.Delay(120);
            await EvalVoid("if(document.getElementById('registration-dialog').open)document.getElementById('registration-dialog').close();");
            await Task.Delay(150);
            report["closed"] = await MeasureClosedDialogAsync("registration-dialog");

            // Other belonging reuses the same wizard.
            await EvalVoid("document.getElementById('game').value='__other__';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(400);
            await EvalVoid("openRegistration();");
            await Task.Delay(350);
            var other = JsonElementToObject(await EvalObject(
                "(()=>({mode:document.getElementById('registration-dialog').dataset.mode||''," +
                "belonging:!document.getElementById('wizard-belonging')?.hidden," +
                "modes:document.querySelectorAll('#registration-mode-group [data-reg-mode]').length," +
                "heading:document.getElementById('registration-heading')?.textContent||''}))()"));
            report["other"] = other;
            await CaptureScene(sceneDir, "wizard_other_belonging");
            await EvalVoid("if(document.getElementById('registration-dialog').open)document.getElementById('registration-dialog').close();");

            static bool Flag(object? value) => value is true;
            static string Str(object? value) => value as string ?? "";
            bool ModeOk(object? row, string mode, string kind, string? format, bool local, bool url, bool offline, bool workshop, string pickContains)
            {
                if (row is not Dictionary<string, object?> M) return false;
                return Str(M.TryGetValue("mode", out var m) ? m : null) == mode
                    && Str(M.TryGetValue("kind", out var k) ? k : null) == kind
                    && (format == null || Str(M.TryGetValue("format", out var f) ? f : null) == format)
                    && Flag(M.TryGetValue("localVisible", out var lv) ? lv : null) == local
                    && Flag(M.TryGetValue("urlVisible", out var uv) ? uv : null) == url
                    && Flag(M.TryGetValue("offlineVisible", out var ov) ? ov : null) == offline
                    && Flag(M.TryGetValue("workshopVisible", out var wv) ? wv : null) == workshop
                    && Str(M.TryGetValue("pick", out var p) ? p : null).Contains(pickContains);
            }
            var modesOk = ModeOk(report["folder"], "folder", "local", "folder", true, false, false, false, "文件夹")
                && ModeOk(report["zip"], "zip", "local", "zip", true, false, false, false, "压缩包")
                && ModeOk(report["batch"], "batch", "local", "batch", true, false, false, false, "批量")
                && ModeOk(report["url"], "url", "url", null, false, true, false, false, "")
                && ModeOk(report["offline"], "offline", "offline", null, false, false, true, false, "")
                && ModeOk(report["workshop"], "workshop", "workshop", null, false, false, false, true, "");
            // URL/offline/workshop: pickContains "" always true via Contains; for url localVisible false so pick may still exist but local card hidden.
            if (report["url"] is Dictionary<string, object?> urlRow)
                modesOk = modesOk && !Flag(urlRow.TryGetValue("localVisible", out var ul) ? ul : null);
            var reviewOk = review is Dictionary<string, object?> R
                && Str(R.TryGetValue("stage", out var st) ? st : null) == "review"
                && Flag(R.TryGetValue("platformVisible", out var pv) ? pv : null)
                && Str(R.TryGetValue("next", out var nx) ? nx : null).Contains("注册");
            var otherOk = other is Dictionary<string, object?> O
                && Str(O.TryGetValue("mode", out var om) ? om : null) == "other"
                && Flag(O.TryGetValue("belonging", out var ob) ? ob : null);
            var closedOk = report["closed"] is Dictionary<string, object?> Cd
                && !(Cd.TryGetValue("inFlow", out var flow) && Flag(flow));
            report["ok"] = modesOk && reviewOk && otherOk && closedOk;
            report["checks"] = new Dictionary<string, object?>
            {
                ["modesOk"] = modesOk,
                ["reviewOk"] = reviewOk,
                ["otherOk"] = otherOk,
                ["closedOk"] = closedOk,
            };
        }
        catch (Exception ex)
        {
            report["error"] = ex.Message;
            report["ok"] = false;
        }
        return report;
    }

    async Task<object?> RunOtherGameGroupScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            var picker = JsonElementToObject(await EvalObject(
                "(()=>{const opts=[...document.getElementById('game').options].map(o=>({value:o.value,text:o.text}));" +
                "return {opts,last:opts.at(-1)||null,hasOther:opts.some(o=>o.value==='__other__'&&o.text==='其它')};})()"));
            report["picker"] = picker;
            await EvalVoid("document.getElementById('game').value='__other__';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(500);
            for (var i = 0; i < 40; i++)
            {
                var ready = await EvalObject("S.assets && document.getElementById('game').value==='__other__'");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await CaptureScene(sceneDir, "other_group_library");
            var cards = JsonElementToObject(await EvalObject(
                "(()=>{const nodes=[...document.querySelectorAll('.card')].slice(0,12).map(el=>({" +
                "name:el.querySelector('.card-title')?.textContent||''," +
                "meta:el.querySelector('.platform')?.textContent||''}));" +
                "return {count:S.assets.length,caption:document.getElementById('game-caption')?.textContent||''," +
                "metaKind:(S.assets[0]&&S.assets[0].meta_kind)||''," +
                "sourcePlatform:(S.assets[0]&&S.assets[0].source_platform)||''," +
                "platforms:[...new Set(S.assets.map(a=>a.platform))]," +
                "gameNames:[...new Set(S.assets.map(a=>a.game_name).filter(Boolean))]," +
                "sourceKept:S.assets.every(a=>!!a.source_platform),nodes};})()"));
            report["otherLibrary"] = cards;
            await EvalVoid("if(S.assets[0]){inspect(S.assets[0]);}");
            await Task.Delay(250);
            await CaptureScene(sceneDir, "other_group_inspector");
            var inspector = JsonElementToObject(await EvalObject(
                "(()=>{const src=document.querySelector('.inspector-source');" +
                "return {text:src?.textContent||'',spans:[...src?.querySelectorAll('span')||[]].map(s=>s.textContent)};})()"));
            report["inspector"] = inspector;

            await EvalVoid("document.getElementById('game').value='413150';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(500);
            for (var i = 0; i < 40; i++)
            {
                var ready = await EvalObject("document.getElementById('game').value==='413150' && Array.isArray(S.assets)");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await CaptureScene(sceneDir, "stardew_library_unchanged");
            var steam = JsonElementToObject(await EvalObject(
                "(()=>({count:S.assets.length,metaKind:(S.assets[0]&&S.assets[0].meta_kind)||'source'," +
                "platforms:[...new Set(S.assets.map(a=>a.platform))]," +
                "hasGameMeta:S.assets.some(a=>a.meta_kind==='game')}))()"));
            report["stardewLibrary"] = steam;

            static bool Flag(object? value) => value is true;
            static int AsInt(object? value) => value switch
            {
                int i => i,
                long l => checked((int)l),
                double d => (int)d,
                _ => -1,
            };
            var pickerOk = picker is Dictionary<string, object?> p
                && p.TryGetValue("hasOther", out var hasOther) && Flag(hasOther);
            var otherOk = cards is Dictionary<string, object?> c
                && AsInt(c.TryGetValue("count", out var count) ? count : null) >= 3
                && c.TryGetValue("metaKind", out var mk) && mk is string mks && mks == "game"
                && c.TryGetValue("sourceKept", out var kept) && Flag(kept)
                && c.TryGetValue("gameNames", out var names) && names is System.Collections.IList list && list.Count >= 2;
            var steamOk = steam is Dictionary<string, object?> s
                && s.TryGetValue("hasGameMeta", out var hg) && hg is false;
            report["ok"] = pickerOk && otherOk && steamOk;
            report["checks"] = new Dictionary<string, object?>
            {
                ["pickerOk"] = pickerOk,
                ["otherOk"] = otherOk,
                ["steamOk"] = steamOk,
            };
        }
        catch (Exception ex)
        {
            report["error"] = ex.Message;
            report["ok"] = false;
        }
        return report;
    }

    async Task<object?> RunLibraryStatusFilterScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();
            await EvalVoid("document.getElementById('library-nav')?.click();");
            await Task.Delay(250);
            for (var i = 0; i < 50; i++)
            {
                var ready = await EvalObject("Array.isArray(S.assets) && S.assets.length > 0");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await EvalVoid(
                "window.__smmStatusFilter=null;(async()=>{" +
                "const wait=ms=>new Promise(r=>setTimeout(r,ms));" +
                "S.browse='all';" +
                "document.querySelectorAll('[data-browse]').forEach(el=>el.classList.toggle('active',el.dataset.browse==='all'));" +
                "document.getElementById('search').value='';" +
                "document.getElementById('type').value='';" +
                "document.getElementById('platform').value='';" +
                "document.getElementById('collection').value='';" +
                "document.getElementById('collection').hidden=true;" +
                "const opts=[...document.querySelectorAll('#status option')].map(o=>o.value);" +
                "const allowed=['all','deployed','undeployed','content_missing','disabled'];" +
                "const removed=['anomaly','invalid','conflict','offline_present','offline_missing','error'];" +
                "const menuOk=allowed.every(v=>opts.includes(v)) && removed.every(v=>!opts.includes(v)) && opts.length===5;" +
                "document.getElementById('status').value='offline_present';" +
                "if(typeof sanitizeLibraryStatusFilter==='function')sanitizeLibraryStatusFilter();" +
                "filter(); await wait(40);" +
                "const legacyReset=document.getElementById('status').value==='all';" +
                "const counts={};" +
                "for(const value of allowed){" +
                "  document.getElementById('status').value=value; filter(); await wait(40);" +
                "  counts[value]=Array.isArray(S.rows)?S.rows.length:0;" +
                "}" +
                "document.getElementById('status').value='all'; filter(); await wait(20);" +
                "const deployedOk=(counts.deployed||0)>=1;" +
                "const undeployedOk=(counts.undeployed||0)>=1;" +
                "const missingOk=(counts.content_missing||0)>=1;" +
                "const disabledOk=(counts.disabled||0)>=1;" +
                "const allOk=(counts.all||0)>=4;" +
                "window.__smmStatusFilter={" +
                "  ok:menuOk&&legacyReset&&allOk&&deployedOk&&undeployedOk&&missingOk&&disabledOk," +
                "  menuOk,legacyReset,opts,counts,total:S.assets.length,browse:S.browse" +
                "};" +
                "})()");
            Dictionary<string, object?>? summary = null;
            for (var i = 0; i < 80; i++)
            {
                var ready = await EvalObject("window.__smmStatusFilter");
                if (ready.ValueKind is JsonValueKind.Object)
                {
                    summary = JsonElementToObject(ready) as Dictionary<string, object?>;
                    break;
                }
                await Task.Delay(50);
            }
            await CaptureScene(sceneDir, "library_status_filter");
            report["summary"] = summary;
            report["ok"] = summary is not null
                && summary.TryGetValue("ok", out var okFlag)
                && okFlag is true;
            report["checks"] = new Dictionary<string, object?>
            {
                ["menu"] = summary is not null
                    && summary.TryGetValue("menuOk", out var menu)
                    && menu is true,
                ["legacy"] = summary is not null
                    && summary.TryGetValue("legacyReset", out var legacy)
                    && legacy is true,
            };
        }
        catch (Exception ex)
        {
            report["error"] = ex.Message;
            report["ok"] = false;
            HostLog.Write("library-status-filter-scenario-failed", ex.Message);
        }
        return report;
    }

    async Task<object?> RunInspectorLatencyScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();
            await EvalVoid("document.getElementById('library-nav')?.click();");
            await Task.Delay(300);
            for (var i = 0; i < 50; i++)
            {
                var ready = await EvalObject("Array.isArray(S.assets) && S.assets.length > 2");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            // Measure first-click first paint vs verified detail, then rapid A→B→A.
            await EvalVoid(
                "window.__smmInspectorLatency=null;(async()=>{" +
                "const wait=ms=>new Promise(r=>setTimeout(r,ms));" +
                "const desc=()=>document.getElementById('inspector-description')?.textContent||'';" +
                "const waitText=t=>/正在读取/.test(t||'');" +
                "const a=S.assets[0], b=S.assets[1]||S.assets[0];" +
                "const t0=performance.now();" +
                "inspect(a);" +
                "let firstPaint=-1, firstHasDesc=false;" +
                "for(let i=0;i<80;i++){" +
                "  const t=desc();" +
                "  if(t && !waitText(t)){firstPaint=performance.now()-t0; firstHasDesc=true; break;}" +
                "  await wait(16);" +
                "}" +
                "let verified=-1;" +
                "for(let i=0;i<120;i++){" +
                "  if(S.details && !S.details.preview && S.current?.token===a.token){verified=performance.now()-t0; break;}" +
                "  await wait(16);" +
                "}" +
                "const t1=performance.now(); inspect(b); await wait(30); inspect(a);" +
                "let rapidOk=false, rapidMs=-1;" +
                "for(let i=0;i<100;i++){" +
                "  if(S.current?.token===a.token && S.details && !S.details.preview && S.details.internal_id===a.internal_id){" +
                "    rapidOk=true; rapidMs=performance.now()-t1; break;" +
                "  }" +
                "  await wait(16);" +
                "}" +
                "const finalText=desc();" +
                "window.__smmInspectorLatency={" +
                "  ok:firstHasDesc && rapidOk && !waitText(finalText)," +
                "  firstPaintMs:firstPaint, verifiedMs:verified, rapidMs," +
                "  firstHasDesc, rapidOk, waitTextFinal:waitText(finalText)," +
                "  cacheHit:!!(S.detailCache&&S.detailCache.get(String(a.internal_id)))," +
                "  name:a?.name||'', second:b?.name||''" +
                "};" +
                "})()");
            Dictionary<string, object?>? summary = null;
            for (var i = 0; i < 120; i++)
            {
                var ready = await EvalObject("window.__smmInspectorLatency");
                if (ready.ValueKind is JsonValueKind.Object)
                {
                    summary = JsonElementToObject(ready) as Dictionary<string, object?>;
                    break;
                }
                await Task.Delay(50);
            }
            await CaptureScene(sceneDir, "inspector_latency");
            report["summary"] = summary;
            report["ok"] = summary is not null
                && summary.TryGetValue("ok", out var okFlag)
                && okFlag is true;
            report["checks"] = new Dictionary<string, object?>
            {
                ["firstPaint"] = summary is not null
                    && summary.TryGetValue("firstHasDesc", out var fd)
                    && fd is true,
                ["rapid"] = summary is not null
                    && summary.TryGetValue("rapidOk", out var ro)
                    && ro is true,
            };
        }
        catch (Exception ex)
        {
            report["error"] = ex.Message;
            report["ok"] = false;
            HostLog.Write("inspector-latency-scenario-failed", ex.Message);
        }
        return report;
    }

    async Task<object?> RunWh3WorkbenchScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='1142710';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(600);
            for (var i = 0; i < 80; i++)
            {
                var ready = await EvalObject("document.getElementById('game').value==='1142710' && Array.isArray(S.assets)");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await EvalVoid("document.getElementById('deployment-nav').click();if(typeof selectWorkbench==='function')selectWorkbench('current');");
            await Task.Delay(500);
            for (var i = 0; i < 80; i++)
            {
                var ready = await EvalObject("S.space==='deployment' && deploymentData && deploymentData.game==='1142710'");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await CaptureScene(sceneDir, "wh3_workbench_order");
            var summary = JsonElementToObject(await EvalObject(
                "(()=>{const rows=deploymentData?.rows||[];" +
                "const warnings=rows.filter(r=>!!(r.warning||'').trim());" +
                "const auth=warnings.filter(r=>/未获文件操作授权|reparse|链接/.test(r.warning||''));" +
                "const domWarn=document.querySelectorAll('.order-warning').length;" +
                "return {game:deploymentData?.game||'',rowCount:rows.length,warningCount:warnings.length," +
                "authWarnCount:auth.length,domWarn,enabled:!!deploymentData?.enabled," +
                "orderPath:deploymentData?.order_path||'',projectionPath:deploymentData?.projection_path||''," +
                "sampleWarnings:warnings.slice(0,5).map(r=>({name:r.name,warning:r.warning}))};})()"));
            report["summary"] = summary;
            await CaptureScene(sceneDir, "wh3_workbench_order_detail");
            static bool Flag(object? value) => value is true;
            static double AsNum(object? value) => value switch
            {
                double d => d,
                int i => i,
                long l => l,
                float f => f,
                _ => 0,
            };
            var ok = summary is Dictionary<string, object?> S
                && AsNum(S.TryGetValue("rowCount", out var rc) ? rc : null) >= 40
                && AsNum(S.TryGetValue("authWarnCount", out var aw) ? aw : null) == 0
                && AsNum(S.TryGetValue("domWarn", out var dw) ? dw : null) == 0;
            report["ok"] = ok;
            report["checks"] = new Dictionary<string, object?>
            {
                ["rowsPresent"] = summary is Dictionary<string, object?> s1 && AsNum(s1.TryGetValue("rowCount", out var r1) ? r1 : null) >= 40,
                ["noAuthFalsePositives"] = summary is Dictionary<string, object?> s2 && AsNum(s2.TryGetValue("authWarnCount", out var a1) ? a1 : null) == 0,
                ["noDomWarnings"] = summary is Dictionary<string, object?> s3 && AsNum(s3.TryGetValue("domWarn", out var d1) ? d1 : null) == 0,
            };
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
        }
        return report;
    }

    async Task<object?> RunWh3OrderGuiBlockScenarioAsync(string sceneDir)
    {
        // Official host proof: a 2s order-save delay lives in the Python
        // smm_runtime process. WPF UI + WebView2 renderer must keep beating.
        var report = new Dictionary<string, object?> { ["ok"] = false };
        var wpfBeats = new List<double>();
        var wpfTimer = new System.Windows.Threading.DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(50)
        };
        var wpfWatch = System.Diagnostics.Stopwatch.StartNew();
        wpfTimer.Tick += (_, _) => wpfBeats.Add(wpfWatch.Elapsed.TotalMilliseconds);
        static double AsNum(object? value) => value switch
        {
            null => 0,
            double d => d,
            float f => f,
            int i => i,
            long l => l,
            decimal m => (double)m,
            string s when double.TryParse(s, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out var n) => n,
            JsonElement je when je.ValueKind == JsonValueKind.Number => je.GetDouble(),
            JsonElement je when je.ValueKind == JsonValueKind.String && double.TryParse(je.GetString(), System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out var n) => n,
            _ => Convert.ToDouble(value, System.Globalization.CultureInfo.InvariantCulture)
        };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='1142710';document.getElementById('game').dispatchEvent(new Event('change'));");
            for (var i = 0; i < 120; i++)
            {
                var ready = await EvalObject("document.getElementById('game').value==='1142710' && Array.isArray(S.assets) && S.assets.length>=40");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await EvalVoid("document.getElementById('deployment-nav').click();if(typeof selectWorkbench==='function')selectWorkbench('current');");
            for (var i = 0; i < 120; i++)
            {
                var ready = await EvalObject("S.space==='deployment' && deploymentData && deploymentData.enabled && (deploymentData.rows||[]).length>=40");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }

            var orderPath = await EvalObject("deploymentData.order_path||''");
            var orderPathText = orderPath.GetString() ?? "";
            var beforeBytes = orderPathText.Length > 0 && File.Exists(orderPathText)
                ? await File.ReadAllBytesAsync(orderPathText)
                : Array.Empty<byte>();
            var beforeOrder = JsonElementToObject(await EvalObject("deploymentData.order.slice()"));
            var beforeVersion = await EvalObject("deploymentData.version");

            await EvalVoid(
                "(()=>{window.__guiHb={t:[],maxGap:0,last:performance.now()};" +
                "window.__guiHb.timer=setInterval(()=>{const n=performance.now();" +
                "const gap=n-window.__guiHb.last;if(gap>window.__guiHb.maxGap)window.__guiHb.maxGap=gap;" +
                "window.__guiHb.last=n;window.__guiHb.t.push(n);},50);" +
                "window.__guiSaveStates=[];" +
                "window.__guiSaveTimer=setInterval(()=>{window.__guiSaveStates.push({" +
                "t:performance.now(),state:document.getElementById('order-save-status')?.dataset.state||''," +
                "saving:!!orderSaving,pending:!!orderPending});},80);})()");

            wpfTimer.Start();
            var mid = await EvalObject("deploymentData.order[Math.min(20,deploymentData.order.length-1)]");
            var midId = mid.GetString() ?? "";
            var clickAt = wpfWatch.Elapsed.TotalMilliseconds;
            await EvalVoid(
                "document.querySelector('[data-order-id=\"" + midId + "\"] [data-order-up]:not(:disabled)')?.click()");

            // Non-dangerous UI while save is delayed: scroll + focus search + WPF resize pulse.
            string midDelayState = "";
            var midFileUnchanged = true;
            var scrollOk = false;
            var searchFocusOk = false;
            for (var i = 0; i < 40; i++)
            {
                var scrollTop = 180 + (i % 5) * 20;
                await EvalVoid(
                    "document.getElementById('deployment-list').scrollTop=" + scrollTop + ";" +
                    "document.getElementById('order-search')?.focus({preventScroll:true});");
                if (i == 8)
                {
                    Width = Math.Abs(Width - 1728) < 0.5 ? 1700 : 1728;
                    var st = JsonElementToObject(await EvalObject(
                        "({state:document.getElementById('order-save-status')?.dataset.state||''," +
                        "saving:!!orderSaving,scroll:document.getElementById('deployment-list').scrollTop," +
                        "active:(document.activeElement&&document.activeElement.id)||''})"));
                    if (st is Dictionary<string, object?> midMap)
                    {
                        midDelayState = Convert.ToString(midMap.TryGetValue("state", out var s) ? s : "") ?? "";
                        scrollOk = AsNum(midMap.TryGetValue("scroll", out var sc) ? sc : null) >= 180;
                        searchFocusOk = string.Equals(
                            Convert.ToString(midMap.TryGetValue("active", out var a) ? a : ""),
                            "order-search",
                            StringComparison.Ordinal);
                    }
                    if (orderPathText.Length > 0 && File.Exists(orderPathText) && beforeBytes.Length > 0)
                    {
                        var midBytes = await File.ReadAllBytesAsync(orderPathText);
                        midFileUnchanged = beforeBytes.Length == midBytes.Length
                            && beforeBytes.SequenceEqual(midBytes);
                    }
                }
                await Task.Delay(50);
            }

            for (var i = 0; i < 120; i++)
            {
                var settled = await EvalObject("!orderSaving && !orderPending");
                if (settled.ValueKind is JsonValueKind.True) break;
                await Task.Delay(50);
            }
            var settleAt = wpfWatch.Elapsed.TotalMilliseconds;
            wpfTimer.Stop();

            var hb = JsonElementToObject(await EvalObject(
                "({maxGap:window.__guiHb?.maxGap||0,beats:(window.__guiHb?.t||[]).length," +
                "states:(window.__guiSaveStates||[]).slice(),state:document.getElementById('order-save-status')?.dataset.state||''," +
                "order:deploymentData.order.slice(),version:deploymentData.version})"));
            await EvalVoid(
                "clearInterval(window.__guiHb?.timer);clearInterval(window.__guiSaveTimer);" +
                "window.__guiHb=null;window.__guiSaveStates=null;");

            // Second reorder after delayed save — version ownership must still accept it.
            var mid2 = await EvalObject("deploymentData.order[Math.min(15,deploymentData.order.length-1)]");
            var mid2Id = mid2.GetString() ?? "";
            await EvalVoid(
                "document.querySelector('[data-order-id=\"" + mid2Id + "\"] [data-order-down]:not(:disabled)')?.click()");
            for (var i = 0; i < 80; i++)
            {
                var settled = await EvalObject("!orderSaving && !orderPending");
                if (settled.ValueKind is JsonValueKind.True) break;
                await Task.Delay(50);
            }
            var afterSecond = JsonElementToObject(await EvalObject(
                "({order:deploymentData.order.slice(),state:document.getElementById('order-save-status')?.dataset.state||''," +
                "version:deploymentData.version})"));

            var fileMatches = false;
            if (orderPathText.Length > 0 && File.Exists(orderPathText) && afterSecond is Dictionary<string, object?> afterMap)
            {
                try
                {
                    var disk = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(
                        await File.ReadAllTextAsync(orderPathText));
                    if (disk != null && disk.TryGetValue("order", out var diskOrder)
                        && afterMap.TryGetValue("order", out var uiOrderObj))
                    {
                        var diskList = JsonSerializer.Deserialize<List<string>>(diskOrder.GetRawText()) ?? new();
                        var uiList = uiOrderObj as IEnumerable<object?>;
                        var uiStrings = uiList?.Select(x => Convert.ToString(x) ?? "").ToList() ?? new List<string>();
                        fileMatches = diskList.SequenceEqual(uiStrings);
                    }
                }
                catch (Exception ex)
                {
                    report["fileError"] = ex.Message;
                }
            }

            double wpfMaxGap = 0;
            for (var i = 1; i < wpfBeats.Count; i++)
                wpfMaxGap = Math.Max(wpfMaxGap, wpfBeats[i] - wpfBeats[i - 1]);

            var jsMaxGap = hb is Dictionary<string, object?> hbMap
                ? AsNum(hbMap.TryGetValue("maxGap", out var g) ? g : null)
                : 9999;
            var earlySaved = false;
            if (hb is Dictionary<string, object?> hbStates
                && hbStates.TryGetValue("states", out var statesObj)
                && statesObj is IEnumerable<object?> states)
            {
                foreach (var row in states)
                {
                    if (row is not Dictionary<string, object?> st) continue;
                    var state = Convert.ToString(st.TryGetValue("state", out var s) ? s : "") ?? "";
                    var saving = st.TryGetValue("saving", out var sav) && sav is true;
                    // Must never present「已保存」while the Bridge still holds orderSaving.
                    if (saving && string.Equals(state, "saved", StringComparison.Ordinal))
                        earlySaved = true;
                }
            }

            var uiResponsive = jsMaxGap < 500 && wpfMaxGap < 500;
            var midSaving = string.Equals(midDelayState, "saving", StringComparison.Ordinal);
            var finalOk = fileMatches && !earlySaved && midSaving && midFileUnchanged
                && uiResponsive && scrollOk && searchFocusOk
                && afterSecond is Dictionary<string, object?> fin
                && string.Equals(Convert.ToString(fin.TryGetValue("state", out var fs) ? fs : ""), "saved", StringComparison.Ordinal);

            report["ok"] = finalOk;
            report["threadModel"] = new Dictionary<string, object?>
            {
                ["host"] = "WPF+WebView2",
                ["bridgeProcess"] = "desktop.smm_runtime (separate Python)",
                ["bridgeDispatchThread"] = "Python Qt GUI thread via PipeSession QueuedConnection",
                ["wpfUiThread"] = "does not run order-save; only forwards pipe messages",
                ["qtWebEngineNote"] = "Qt WebChannel slots share the Qt GUI thread; not this host",
            };
            report["timing"] = new Dictionary<string, object?>
            {
                ["clickToSettleMs"] = settleAt - clickAt,
                ["jsHeartbeatMaxGapMs"] = jsMaxGap,
                ["wpfHeartbeatMaxGapMs"] = wpfMaxGap,
                ["wpfBeatCount"] = wpfBeats.Count,
            };
            report["midDelay"] = new Dictionary<string, object?>
            {
                ["saveState"] = midDelayState,
                ["fileUnchanged"] = midFileUnchanged,
                ["scrollOk"] = scrollOk,
                ["searchFocusOk"] = searchFocusOk,
            };
            report["checks"] = new Dictionary<string, object?>
            {
                ["uiResponsive"] = uiResponsive,
                ["noEarlySaved"] = !earlySaved,
                ["midSaving"] = midSaving,
                ["midFileUnchanged"] = midFileUnchanged,
                ["fileMatches"] = fileMatches,
                ["secondReorderSaved"] = afterSecond is Dictionary<string, object?> a2
                    && string.Equals(Convert.ToString(a2.TryGetValue("state", out var s2) ? s2 : ""), "saved", StringComparison.Ordinal),
                ["versionChanged"] = !string.Equals(
                    Convert.ToString(beforeVersion.ValueKind == JsonValueKind.String ? beforeVersion.GetString() : beforeVersion.ToString()),
                    Convert.ToString(afterSecond is Dictionary<string, object?> a3 && a3.TryGetValue("version", out var v) ? v : null),
                    StringComparison.Ordinal),
            };
            report["beforeOrder"] = beforeOrder;
            report["afterSecond"] = afterSecond;
            report["heartbeat"] = hb;
            await CaptureScene(sceneDir, "wh3_order_gui_block_final");
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
            HostLog.Write("wh3-order-gui-block-failed", ex.Message);
        }
        finally
        {
            wpfTimer.Stop();
        }
        return report;
    }

    async Task<object?> RunWh3OrderUxScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='1142710';document.getElementById('game').dispatchEvent(new Event('change'));");
            await Task.Delay(600);
            for (var i = 0; i < 100; i++)
            {
                var ready = await EvalObject("document.getElementById('game').value==='1142710' && Array.isArray(S.assets) && S.assets.length>=40");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }
            await EvalVoid("document.getElementById('deployment-nav').click();if(typeof selectWorkbench==='function')selectWorkbench('current');");
            await Task.Delay(500);
            for (var i = 0; i < 100; i++)
            {
                var ready = await EvalObject("S.space==='deployment' && deploymentData && deploymentData.enabled && (deploymentData.rows||[]).length>=40");
                if (ready.ValueKind is JsonValueKind.True) break;
                await Task.Delay(100);
            }

            await CaptureScene(sceneDir, "wh3_order_ux_initial");

            var layout = JsonElementToObject(await EvalObject(
                "(()=>{const list=document.getElementById('deployment-list');" +
                "const top0=list.getBoundingClientRect().top;" +
                "const h0=document.querySelector('.deployment-heading').getBoundingClientRect().height;" +
                "setOrderSaveStatus('saving','保存中…');" +
                "const top1=list.getBoundingClientRect().top;" +
                "setOrderSaveStatus('saved','已保存');" +
                "const top2=list.getBoundingClientRect().top;" +
                "setOrderSaveStatus('error','保存失败');" +
                "const top3=list.getBoundingClientRect().top;" +
                "setOrderSaveStatus('saved','已保存');" +
                "const row=document.querySelector('.deployment-row')?.getBoundingClientRect();" +
                "return {top0,top1,top2,top3,h0,h1:document.querySelector('.deployment-heading').getBoundingClientRect().height," +
                "compact:!!document.getElementById('current-deployment-view')?.classList.contains('order-workbench-compact')," +
                "helpHidden:!!document.getElementById('deployment-help-panel')?.hidden," +
                "toolbar:!document.getElementById('order-toolbar')?.hidden," +
                "rowH:row?.height||0,rowCount:(deploymentData.rows||[]).length," +
                "hasMore:!!document.querySelector('[data-order-more]')," +
                "hasLegacyTop:!document.querySelector('[data-order-top]')," +
                "statusH:document.getElementById('deployment-status').getBoundingClientRect().height};})()"));

            await CaptureScene(sceneDir, "wh3_order_ux_status");

            // Search locate
            await EvalVoid(
                "(()=>{const name=deploymentData.rows[Math.min(30,deploymentData.rows.length-1)].name;" +
                "document.getElementById('order-search').value=name;runOrderSearch(name);})()");
            await Task.Delay(200);
            var search = JsonElementToObject(await EvalObject(
                "({hits:orderSearchHits.length,current:!!document.querySelector('.order-search-current')," +
                "rows:document.querySelectorAll('.deployment-row').length,orderLen:deploymentData.order.length})"));
            await EvalVoid("document.getElementById('order-search-clear').click()");

            // Continuous up/down without list-top jump
            await EvalVoid("document.getElementById('deployment-list').scrollTop=320;window.__uxScroll=document.getElementById('deployment-list').scrollTop;");
            var mid = await EvalObject("deploymentData.order[Math.min(18,deploymentData.order.length-1)]");
            var midId = mid.GetString() ?? "";
            for (var i = 0; i < 4; i++)
            {
                await EvalVoid(
                    "document.querySelector('[data-order-id=\"" + midId + "\"] [data-order-up]:not(:disabled)')?.click()");
                await Task.Delay(60);
            }
            for (var i = 0; i < 80; i++)
            {
                var settled = await EvalObject("!orderSaving && !orderPending");
                if (settled.ValueKind is JsonValueKind.True) break;
                await Task.Delay(50);
            }
            var afterMoves = JsonElementToObject(await EvalObject(
                "({scroll:document.getElementById('deployment-list').scrollTop," +
                "listTop:document.getElementById('deployment-list').getBoundingClientRect().top," +
                "order:deploymentData.order.slice(),saveState:document.getElementById('order-save-status')?.dataset.state||''})"));
            await CaptureScene(sceneDir, "wh3_order_ux_after_moves");

            // Pointer drag via DevTools Input protocol into WebView2 (not DragEvent).
            await EvalVoid("document.getElementById('deployment-list').scrollTop=0");
            await Task.Delay(120);
            var dragGeom = JsonElementToObject(await EvalObject(
                "(()=>{const rows=[...document.querySelectorAll('.deployment-row')];" +
                "const handle=rows[3]?.querySelector('.drag-handle');" +
                "const from=handle?.getBoundingClientRect();" +
                "const to=rows[8]?.getBoundingClientRect();" +
                "const hit=from?document.elementFromPoint(from.left+from.width/2, from.top+from.height/2):null;" +
                "return {fromX:from?(from.left+from.width/2):0,fromY:from?(from.top+from.height/2):0," +
                "toX:to?(to.left+to.width/2):0,toY:to?(to.top+to.height*0.75):0," +
                "before:deploymentData.order.slice(),id:rows[3]?.dataset.orderId||''," +
                "hitHandle:!!(hit&&hit.closest&&hit.closest('.drag-handle'))};})()"));
            var dragOk = false;
            var dropLine = false;
            string? dragError = null;
            if (dragGeom is Dictionary<string, object?> dg
                && AsDouble(dg, "fromX") > 0 && AsDouble(dg, "toY") > 0
                && WebView.CoreWebView2 is not null)
            {
                try
                {
                    var beforeOrder = dg.TryGetValue("before", out var beforeObj) ? beforeObj : null;
                    var fx = AsDouble(dg, "fromX");
                    var fy = AsDouble(dg, "fromY");
                    var tx = AsDouble(dg, "toX");
                    var ty = AsDouble(dg, "toY");
                    await DispatchWebMouseAsync("mouseMoved", fx, fy, 0);
                    await Task.Delay(40);
                    await DispatchWebMouseAsync("mousePressed", fx, fy, 1);
                    await Task.Delay(80);
                    var pressed = await EvalObject("!!orderDrag");
                    if (pressed.ValueKind is not JsonValueKind.True)
                    {
                        // Fallback: dispatch mouse events at the handle element (still not DragEvent).
                        await EvalVoid(
                            "(()=>{const h=document.querySelectorAll('.deployment-row')[3]?.querySelector('.drag-handle');" +
                            "if(!h)return;const r=h.getBoundingClientRect();const x=r.left+r.width/2,y=r.top+r.height/2;" +
                            "h.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true,clientX:x,clientY:y,button:0,buttons:1}));})()");
                        await Task.Delay(40);
                    }
                    for (var step = 1; step <= 12; step++)
                    {
                        var x = fx + (tx - fx) * step / 12.0;
                        var y = fy + (ty - fy) * step / 12.0;
                        await DispatchWebMouseAsync("mouseMoved", x, y, 1);
                        await EvalVoid(
                            "document.getElementById('deployment-list').dispatchEvent(new MouseEvent('mousemove',{bubbles:true,cancelable:true,clientX:" +
                            x.ToString(System.Globalization.CultureInfo.InvariantCulture) + ",clientY:" +
                            y.ToString(System.Globalization.CultureInfo.InvariantCulture) + ",buttons:1}))");
                        await Task.Delay(30);
                    }
                    dropLine = (await EvalObject("!!orderDrag && !!document.querySelector('.order-drop-before,.order-drop-after')")).ValueKind is JsonValueKind.True;
                    await CaptureScene(sceneDir, "wh3_order_ux_drag_indicator");
                    await DispatchWebMouseAsync("mouseReleased", tx, ty, 0);
                    await EvalVoid(
                        "document.getElementById('deployment-list').dispatchEvent(new MouseEvent('mouseup',{bubbles:true,cancelable:true,clientX:" +
                        tx.ToString(System.Globalization.CultureInfo.InvariantCulture) + ",clientY:" +
                        ty.ToString(System.Globalization.CultureInfo.InvariantCulture) + ",button:0,buttons:0}))");
                    await Task.Delay(250);
                    for (var i = 0; i < 80; i++)
                    {
                        var settled = await EvalObject("!orderSaving && !orderPending");
                        if (settled.ValueKind is JsonValueKind.True) break;
                        await Task.Delay(50);
                    }
                    var afterDrag = JsonElementToObject(await EvalObject("deploymentData.order.slice()"));
                    dragOk = afterDrag is List<object?> afterList
                        && beforeOrder is List<object?> beforeList
                        && afterList.Count == beforeList.Count
                        && !afterList.SequenceEqual(beforeList);
                }
                catch (Exception dragEx)
                {
                    dragError = dragEx.Message;
                }
            }
            report["dragError"] = dragError;
            report["dragGeom"] = dragGeom;

            // Rules panel + more menu
            await EvalVoid("document.getElementById('order-rules-toggle').click()");
            await Task.Delay(120);
            var rulesOpen = (await EvalObject("document.getElementById('order-rules-panel').matches(':popover-open')")).ValueKind is JsonValueKind.True;
            await EvalVoid("document.getElementById('order-rules-panel').hidePopover()");
            await EvalVoid("document.querySelectorAll('[data-order-more]')[1]?.click()");
            await Task.Delay(120);
            var moreOpen = (await EvalObject("document.getElementById('order-more-menu').matches(':popover-open')")).ValueKind is JsonValueKind.True;
            await EvalVoid("document.getElementById('order-more-menu').hidePopover()");

            // Snapshot tab regression
            await EvalVoid("document.getElementById('snapshot-tab').click()");
            await Task.Delay(250);
            var snapOk = (await EvalObject("workbenchView==='snapshots' && !document.getElementById('order-more-menu').matches(':popover-open')")).ValueKind is JsonValueKind.True;
            await EvalVoid("document.getElementById('current-deployment-tab').click()");
            await Task.Delay(200);

            static double AsDouble(Dictionary<string, object?> map, string key)
                => map.TryGetValue(key, out var v) ? v switch
                {
                    double d => d,
                    int i => i,
                    long l => l,
                    float f => f,
                    _ => 0
                } : 0;

            static double Num(object? value) => value switch
            {
                double d => d,
                int i => i,
                long l => l,
                float f => f,
                _ => 0
            };

            var layoutOk = layout is Dictionary<string, object?> L
                && Math.Abs(Num(L.GetValueOrDefault("top0")) - Num(L.GetValueOrDefault("top1"))) < 0.5
                && Math.Abs(Num(L.GetValueOrDefault("top0")) - Num(L.GetValueOrDefault("top2"))) < 0.5
                && Math.Abs(Num(L.GetValueOrDefault("top0")) - Num(L.GetValueOrDefault("top3"))) < 0.5
                && L.GetValueOrDefault("compact") is true
                && L.GetValueOrDefault("helpHidden") is true
                && L.GetValueOrDefault("toolbar") is true
                && L.GetValueOrDefault("hasMore") is true
                && L.GetValueOrDefault("hasLegacyTop") is true
                && Num(L.GetValueOrDefault("rowH")) is >= 68 and <= 90
                && Num(L.GetValueOrDefault("statusH")) == 0
                && Num(L.GetValueOrDefault("rowCount")) >= 40;

            var searchOk = search is Dictionary<string, object?> S
                && Num(S.GetValueOrDefault("hits")) >= 1
                && S.GetValueOrDefault("current") is true
                && Num(S.GetValueOrDefault("rows")) == Num(S.GetValueOrDefault("orderLen"));

            report["layout"] = layout;
            report["search"] = search;
            report["afterMoves"] = afterMoves;
            report["dragOk"] = dragOk;
            report["dropLine"] = dropLine;
            report["rulesOpen"] = rulesOpen;
            report["moreOpen"] = moreOpen;
            report["snapOk"] = snapOk;
            report["ok"] = layoutOk && searchOk && dragOk && dropLine && rulesOpen && moreOpen && snapOk;
            report["checks"] = new Dictionary<string, object?>
            {
                ["layoutOk"] = layoutOk,
                ["searchOk"] = searchOk,
                ["dragOk"] = dragOk,
                ["dropLine"] = dropLine,
                ["rulesOpen"] = rulesOpen,
                ["moreOpen"] = moreOpen,
                ["snapOk"] = snapOk,
            };
            await CaptureScene(sceneDir, "wh3_order_ux_final");
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
        }
        return report;
    }

    async Task<object?> RunModalIsolationScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='1142710';await load();");
            await Task.Delay(350);
            await EvalVoid("document.getElementById('deployment-nav').click()");
            await Task.Delay(200);
            await EvalVoid("document.getElementById('snapshot-tab').click()");
            await Task.Delay(350);
            await EvalVoid("(()=>{const btn=document.querySelector('[data-snapshot-open]');if(btn)btn.click();})()");
            await Task.Delay(300);

            var baseline = JsonElementToObject(await EvalObject(
                "({space:S.space,workbench:typeof workbenchView==='undefined'?null:workbenchView," +
                "scrollY:window.scrollY||document.documentElement.scrollTop||0," +
                "bodyScroll:document.body.scrollHeight,clientH:document.documentElement.clientHeight," +
                "docScroll:document.documentElement.scrollHeight," +
                "active:(document.activeElement&&(document.activeElement.id||document.activeElement.tagName))||''})"));
            report["baselinePage"] = baseline;
            report["closedOnSnapshot"] = await MeasureClosedDialogAsync("batch-share-dialog");
            await CaptureScene(sceneDir, "modal_isolation_snapshot_closed");

            // Snapshot update open+cancel must not open batch-share.
            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "const btn=document.querySelector('[data-snapshot-update]');" +
                "if(!btn){window.__smmScenario={ran:false};return;}" +
                "btn.click();await new Promise(r=>setTimeout(r,100));" +
                "const snapOpen=!!document.getElementById('snapshot-dialog')?.open;" +
                "document.getElementById('snapshot-cancel')?.click();" +
                "await new Promise(r=>setTimeout(r,80));" +
                "window.__smmScenario={ran:true,snapOpen:snapOpen," +
                "batchOpen:!!document.getElementById('batch-share-dialog')?.open};})()");
            report["afterSnapshotUpdateCancel"] = await WaitScenarioAsync(40);
            report["closedAfterUpdate"] = await MeasureClosedDialogAsync("batch-share-dialog");
            await CaptureScene(sceneDir, "modal_isolation_after_snapshot_update");

            // Legitimate open path from acquisition.
            await EvalVoid("document.getElementById('acquisition-nav').click()");
            await Task.Delay(250);
            await EvalVoid("document.getElementById('batch-share-open').click()");
            await Task.Delay(200);
            var opened = JsonElementToObject(await EvalObject(
                "(()=>{const d=document.getElementById('batch-share-dialog');" +
                "const cs=getComputedStyle(d); const r=d.getBoundingClientRect();" +
                "const mid=window.innerHeight/2; const cx=window.innerWidth/2;" +
                "return {open:!!d.open,display:cs.display,position:cs.position," +
                "topLayer:d.matches(':modal')," +
                "centered:Math.abs((r.top+r.bottom)/2-mid)<Math.max(120,window.innerHeight*0.25)" +
                "&&Math.abs((r.left+r.right)/2-cx)<Math.max(160,window.innerWidth*0.3)," +
                "height:r.height,width:r.width};})()"));
            report["openedFromAcquire"] = opened;
            await CaptureScene(sceneDir, "modal_isolation_batch_open");

            await EvalVoid("document.getElementById('batch-share-cancel').click()");
            await Task.Delay(150);
            report["closedAfterBatch"] = await MeasureClosedDialogAsync("batch-share-dialog");

            await EvalVoid("document.getElementById('deployment-nav').click()");
            await Task.Delay(200);
            await EvalVoid("document.getElementById('snapshot-tab').click()");
            await Task.Delay(250);
            report["closedBackOnSnapshot"] = await MeasureClosedDialogAsync("batch-share-dialog");
            var pageAfter = JsonElementToObject(await EvalObject(
                "({scrollY:window.scrollY||document.documentElement.scrollTop||0," +
                "docScroll:document.documentElement.scrollHeight," +
                "clientH:document.documentElement.clientHeight," +
                "batchInDom:!!document.getElementById('batch-share-dialog')," +
                "space:S.space})"));
            report["pageAfter"] = pageAfter;
            await CaptureScene(sceneDir, "modal_isolation_back_snapshot");

            static bool Flag(object? value) => value is true;
            static bool ClosedOk(object? value) =>
                value is Dictionary<string, object?> row
                && row.TryGetValue("exists", out var exists) && Flag(exists)
                && row.TryGetValue("open", out var open) && open is false
                && row.TryGetValue("display", out var display) && display is string d && d == "none"
                && row.TryGetValue("inFlow", out var inFlow) && inFlow is false;

            var openOk = opened is Dictionary<string, object?> op
                && op.TryGetValue("open", out var isOpen) && Flag(isOpen)
                && op.TryGetValue("topLayer", out var top) && Flag(top)
                && op.TryGetValue("centered", out var centered) && Flag(centered);
            var afterUpdate = report["afterSnapshotUpdateCancel"] is Dictionary<string, object?> au
                && (
                    (au.TryGetValue("ran", out var ran) && ran is false)
                    || (au.TryGetValue("batchOpen", out var batchOpen) && batchOpen is false)
                );

            report["ok"] = ClosedOk(report["closedOnSnapshot"])
                && ClosedOk(report["closedAfterUpdate"])
                && ClosedOk(report["closedAfterBatch"])
                && ClosedOk(report["closedBackOnSnapshot"])
                && afterUpdate
                && openOk;
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
            HostLog.Write("modal-isolation-scenario-failed", ex.Message);
        }
        return report;
    }

    async Task<object?> RunSnapshotUiScenarioAsync(string sceneDir)
    {
        var report = new Dictionary<string, object?> { ["ok"] = false };
        try
        {
            if (_options.ClientWidth > 0 && _options.ClientHeight > 0)
                await MatchCssViewportAsync();

            await EvalVoid("document.getElementById('game').value='1142710';await load();");
            await Task.Delay(400);
            await EvalVoid("document.getElementById('deployment-nav').click()");
            await Task.Delay(250);
            await EvalVoid("document.getElementById('snapshot-tab').click()");
            await Task.Delay(400);

            // Prefer selecting the first snapshot card when present.
            await EvalVoid(
                "(()=>{const btn=document.querySelector('[data-snapshot-open]');if(btn)btn.click();})()");
            for (var i = 0; i < 80; i++)
            {
                var ready = JsonElementToObject(await EvalObject(
                    "({ready:!!document.querySelector('.snapshot-member')," +
                    "rows:document.querySelectorAll('.snapshot-member').length," +
                    "records:document.querySelectorAll('.snapshot-record').length})"));
                if (ready is Dictionary<string, object?> row
                    && row.TryGetValue("ready", out var readyFlag)
                    && readyFlag is true)
                {
                    report["loaded"] = ready;
                    break;
                }
                await Task.Delay(100);
            }
            await CaptureScene(sceneDir, "snapshot_ui_main");

            var layout = JsonElementToObject(await EvalObject(
                "(()=>{const body=document.querySelector('.snapshot-body');" +
                "const side=document.querySelector('.snapshot-sidebar');" +
                "const list=document.getElementById('snapshot-list');" +
                "const legend=document.querySelector('.snapshot-legend');" +
                "const content=document.querySelector('.snapshot-content');" +
                "const card=document.querySelector('.snapshot-record.active')||document.querySelector('.snapshot-record');" +
                "const actions=card?.querySelector('.snapshot-record-actions');" +
                "const member=document.querySelector('.snapshot-member');" +
                "const cover=document.querySelector('.snapshot-cover');" +
                "const dot=document.querySelector('.snapshot-member .snapshot-dot');" +
                "const title=document.querySelector('.snapshot-comparison-heading');" +
                "const br=body?.getBoundingClientRect(); const sr=side?.getBoundingClientRect();" +
                "const cr=content?.getBoundingClientRect(); const lr=legend?.getBoundingClientRect();" +
                "const ar=actions?.getBoundingClientRect(); const mr=member?.getBoundingClientRect();" +
                "const cvr=cover?.getBoundingClientRect(); const dr=dot?.getBoundingClientRect();" +
                "const btns=[...document.querySelectorAll('.snapshot-record-actions button')].map(b=>b.textContent.trim());" +
                "const statuses=[...document.querySelectorAll('.snapshot-member')].map(m=>m.dataset.status);" +
                "const legendText=legend?.textContent?.replace(/\\s+/g,' ').trim()||'';" +
                "return {innerW:innerWidth,innerH:innerHeight," +
                "bodyW:br?.width||0,sideW:sr?.width||0,contentW:cr?.width||0," +
                "legendBottomOfSide:!!lr&&!!sr&&lr.bottom<=sr.bottom+2&&lr.top>=(list?.getBoundingClientRect().bottom||0)-1," +
                "legendHorizontal:!!legend&&getComputedStyle(legend).display==='flex'," +
                "legendText," +
                "hasUpdate:btns.includes('更新'),hasRename:btns.includes('重命名'),hasDelete:btns.includes('删除')," +
                "actionsHorizontal:!!actions&&getComputedStyle(actions).display==='flex'," +
                "memberH:mr?.height||0,coverW:cvr?.width||0,coverH:cvr?.height||0," +
                "dotLeftOfCover:!!dr&&!!cvr&&dr.right<=cvr.left+1," +
                "coverLeftOfText:!!cvr&&!!member&&cvr.right<=(member.querySelector('.snapshot-member-text')?.getBoundingClientRect().left||0)+1," +
                "hasNormal:statuses.includes('normal'),hasMissing:statuses.includes('missing'),hasExtra:statuses.includes('extra')," +
                "titleText:title?.textContent?.replace(/\\s+/g,' ').trim()||''," +
                "rowCount:statuses.length," +
                "comparisonScroll:(document.getElementById('snapshot-comparison')?.scrollHeight||0)>(document.getElementById('snapshot-comparison')?.clientHeight||0)," +
                "noGroupSections:!document.querySelector('.snapshot-group')};})()"));
            report["layout"] = layout;
            await CaptureScene(sceneDir, "snapshot_ui_layout");

            // Same-name create must refuse.
            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "try{document.getElementById('snapshot-create').click();" +
                "await new Promise(r=>setTimeout(r,80));" +
                "const name=document.querySelector('.snapshot-record strong')?.textContent||'一周目·美化·优化';" +
                "document.getElementById('snapshot-name').value=name;" +
                "document.getElementById('snapshot-form').requestSubmit();" +
                "for(let i=0;i<80;i++){await new Promise(r=>setTimeout(r,50));" +
                "const err=document.getElementById('snapshot-error')?.textContent||'';" +
                "if(err.includes('同名')||err.includes('已存在')){window.__smmScenario={rejected:true,error:err};return;}}" +
                "window.__smmScenario={rejected:false,error:document.getElementById('snapshot-error')?.textContent||'',open:!!document.getElementById('snapshot-dialog')?.open};" +
                "}catch(e){window.__smmScenario={error:String(e&&e.message||e)};}})()");
            report["sameName"] = await WaitScenarioAsync(80);
            await EvalVoid("if(document.getElementById('snapshot-dialog')?.open)document.getElementById('snapshot-cancel').click()");
            await CaptureScene(sceneDir, "snapshot_ui_same_name");

            // Update confirm dialog opens from card button.
            await EvalVoid(
                "window.__smmScenario=null;(async()=>{" +
                "try{const btn=document.querySelector('[data-snapshot-update]');" +
                "if(!btn){window.__smmScenario={opened:false,reason:'no-update'};return;}" +
                "btn.click();await new Promise(r=>setTimeout(r,80));" +
                "window.__smmScenario={opened:!!document.getElementById('snapshot-dialog')?.open," +
                "title:document.getElementById('snapshot-dialog-title')?.textContent||''," +
                "note:document.getElementById('snapshot-dialog-note')?.textContent||''," +
                "submit:document.getElementById('snapshot-submit')?.textContent||''};" +
                "}catch(e){window.__smmScenario={error:String(e&&e.message||e)};}})()");
            report["updateDialog"] = await WaitScenarioAsync(40);
            await CaptureScene(sceneDir, "snapshot_ui_update_dialog");
            await EvalVoid("if(document.getElementById('snapshot-dialog')?.open)document.getElementById('snapshot-cancel').click()");

            // Existing add/deploy tab still reachable.
            await EvalVoid("document.getElementById('current-deployment-tab').click()");
            await Task.Delay(200);
            report["currentDeploy"] = JsonElementToObject(await EvalObject(
                "({visible:!document.getElementById('current-deployment-view')?.hidden," +
                "snapshotHidden:!!document.getElementById('snapshot-view')?.hidden})"));
            await CaptureScene(sceneDir, "snapshot_ui_current_deploy");

            static bool Flag(object? value) => value is true;
            static bool AtLeast(object? value, double min) =>
                value is double d && d >= min
                || value is long l && l >= min
                || value is int i && i >= min;

            var layoutOk = layout is Dictionary<string, object?> lo
                && lo.TryGetValue("hasUpdate", out var hu) && Flag(hu)
                && lo.TryGetValue("hasRename", out var hr) && Flag(hr)
                && lo.TryGetValue("hasDelete", out var hd) && Flag(hd)
                && lo.TryGetValue("legendHorizontal", out var lh) && Flag(lh)
                && lo.TryGetValue("legendBottomOfSide", out var lb) && Flag(lb)
                && lo.TryGetValue("dotLeftOfCover", out var dc) && Flag(dc)
                && lo.TryGetValue("coverLeftOfText", out var ct) && Flag(ct)
                && lo.TryGetValue("hasNormal", out var hn) && Flag(hn)
                && lo.TryGetValue("hasMissing", out var hm) && Flag(hm)
                && lo.TryGetValue("hasExtra", out var he) && Flag(he)
                && lo.TryGetValue("noGroupSections", out var ng) && Flag(ng)
                && lo.TryGetValue("coverW", out var cw) && AtLeast(cw, 30)
                && lo.TryGetValue("memberH", out var mh) && AtLeast(mh, 40)
                && lo.TryGetValue("sideW", out var sw) && AtLeast(sw, 220)
                && sw is double sideW && sideW <= 320;
            var sameOk = report["sameName"] is Dictionary<string, object?> sn
                && sn.TryGetValue("rejected", out var rej) && Flag(rej);
            var updateOk = report["updateDialog"] is Dictionary<string, object?> ud
                && ud.TryGetValue("opened", out var opened) && Flag(opened);
            var currentOk = report["currentDeploy"] is Dictionary<string, object?> cd
                && cd.TryGetValue("visible", out var vis) && Flag(vis);
            report["ok"] = layoutOk && sameOk && updateOk && currentOk;
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.Message;
            HostLog.Write("snapshot-ui-scenario-failed", ex.Message);
        }
        return report;
    }

    async Task CaptureScene(string sceneDir, string name)
    {
        Directory.CreateDirectory(sceneDir);
        var shot = Path.Combine(sceneDir, name + ".png");
        await using var stream = File.Create(shot);
        await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream);
    }

    async Task<Dictionary<string, object?>> RunP4VisualAsync(string sceneDir)
    {
        var frames = new List<Dictionary<string, object?>>();
        async Task Shot(string name)
        {
            var geometry = JsonElementToObject(await EvalObject(GeometryScript));
            var png = Path.Combine(sceneDir, "p4-" + name + ".png");
            await using (var stream = File.Create(png))
                await WebView.CoreWebView2!.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream);
            frames.Add(new Dictionary<string, object?> { ["name"] = name, ["geometry"] = geometry, ["png"] = png });
        }

        await EvalVoid("document.getElementById('library-nav').click()");
        await Task.Delay(120);
        await Shot("library");
        await EvalVoid("window.__smmStability=null;" + StabilityScript);
        for (var i = 0; i < 80; i++)
        {
            var raw = await EvalObject("window.__smmStability");
            if (raw.ValueKind is JsonValueKind.Array)
                break;
            await Task.Delay(100);
        }
        await Shot("afterStability");
        var keys = new[]
        {
            ("Escape", false, "afterEsc"),
            ("a", true, "afterCtrlA")
        };
        foreach (var (key, ctrl, name) in keys)
        {
            await EvalVoid(
                "document.getElementById('viewport')?.focus();" +
                $"document.dispatchEvent(new KeyboardEvent('keydown',{{key:{JsonSerializer.Serialize(key)},ctrlKey:{(ctrl ? "true" : "false")},bubbles:true}}));");
            await Task.Delay(80);
            await Shot(name);
        }
        await EvalVoid(
            "window.__p4Drag=null;" +
            "(function(){const list=document.getElementById('collection-list')||document.getElementById('deployment-list');" +
            "if(!list){window.__p4Drag={ok:false,reason:'no-list'};return;}" +
            "const ev=new DragEvent('dragover',{bubbles:true,cancelable:true});" +
            "list.dispatchEvent(ev); window.__p4Drag={ok:true,defaultPrevented:ev.defaultPrevented,id:list.id};})();");
        var drag = JsonElementToObject(await EvalObject("window.__p4Drag"));
        Dispatcher.Invoke(() => WindowState = WindowState.Maximized);
        await Task.Delay(250);
        await Shot("maximized");
        Dispatcher.Invoke(() => WindowState = WindowState.Normal);
        await Task.Delay(250);
        await Shot("restored");
        Dispatcher.Invoke(() => { Width = 1280; Height = 800; });
        await Task.Delay(250);
        await Shot("shrunk");
        Dispatcher.Invoke(() => { Width = 1600; Height = 900; });
        await Task.Delay(250);
        await Shot("grown");
        return new Dictionary<string, object?>
        {
            ["frames"] = frames,
            ["stability"] = JsonElementToObject(await EvalObject("window.__smmStability")),
            ["drag"] = drag,
            ["osDpi"] = _chrome?["osDpiScale"]
        };
    }

    async Task<object?> RunP4LifecycleAsync()
    {
        var incoming = Path.Combine(_options.IsolatedRoot, "incoming");
        var paths = new Dictionary<string, string?>
        {
            ["single"] = Path.Combine(incoming, "Original"),
            ["batch"] = Path.Combine(incoming, "BatchRoot"),
            ["archiveSource"] = Path.Combine(_options.IsolatedRoot, "mod", "Game"),
            ["archiveOut"] = Path.Combine(incoming, "archive-out"),
            ["tool"] = File.Exists(@"D:\Software\Bandzip\bc.exe") ? @"D:\Software\Bandzip\bc.exe" : ""
        };
        await EvalVoid("window.__p4=" + JsonSerializer.Serialize(paths) + ";window.__smmScenario=null;" + P4LifecycleScript);
        return await WaitScenarioAsync(400);
    }

    Dictionary<string, object?> RunOpenPathScenario(string path)
    {
        using var doc = JsonDocument.Parse(JsonSerializer.Serialize(new { path }));
        var result = NativeDialogs.Handle("shell.open_path", doc.RootElement);
        HostLog.Write("open-path", path, result);
        return new Dictionary<string, object?>
        {
            ["ok"] = result.TryGetValue("ok", out var ok) && ok is true,
            ["path"] = path,
            ["result"] = result
        };
    }

    async Task<object?> RunActiveShutdownAsync()
    {
        if (string.IsNullOrWhiteSpace(_options.IsolatedRoot))
            return new Dictionary<string, object?> { ["skipped"] = true, ["reason"] = "isolated-root-missing" };

        // Inflate the registered RoundTripMod payload so DeployWorker stays busy
        // long enough for the harness to PostMessage(WM_CLOSE).
        var modDir = Path.Combine(_options.IsolatedRoot, "mod", "Game", "RoundTripMod");
        Directory.CreateDirectory(modDir);
        for (var i = 0; i < 48; i++)
        {
            var chunk = Path.Combine(modDir, $"payload-{i:00}.bin");
            if (!File.Exists(chunk))
                await File.WriteAllBytesAsync(chunk, new byte[512 * 1024]);
        }

        await EvalVoid(
            "window.__smmScenario=null;window.__smmDeployResult=null;" +
            "(async()=>{" +
            "const asset=(S.assets||[]).find(a=>a.name==='RoundTripMod')||(S.assets||[])[0];" +
            "if(!asset){window.__smmScenario={error:'no asset'};return;}" +
            "inspect(asset);toggleSelection(asset.token);" +
            "window.__smmScenario={started:true,internal_id:asset.internal_id};" +
            "runCommand('deploy',{},{asset,snapshot:S.snapshot,game:$('game').value,epoch:S.epoch})" +
            ".then(r=>window.__smmDeployResult=r,e=>window.__smmDeployResult={error:String(e&&e.message||e)});" +
            "})()");
        await WaitScenarioAsync(40);

        var marker = Path.Combine(_options.Evidence, "active-shutdown-ready.json");
        Directory.CreateDirectory(_options.Evidence);
        File.WriteAllText(marker, JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["ready"] = true,
            ["pythonPid"] = _python?.Id,
            ["hostPid"] = Environment.ProcessId
        }));
        HostLog.Write("active-shutdown-ready", marker);

        var sawBusy = false;
        var forceKill = false;
        void Persist(string stage)
        {
            if (string.IsNullOrWhiteSpace(_options.Evidence))
                return;
            var snapshot = new Dictionary<string, object?>
            {
                ["ok"] = sawBusy && !forceKill,
                ["stage"] = stage,
                ["activeShutdown"] = new Dictionary<string, object?>
                {
                    ["skipped"] = false,
                    ["sawBusy"] = sawBusy,
                    ["forceKill"] = forceKill,
                    ["pythonAlive"] = _python is { HasExited: false },
                    ["pythonPid"] = _python?.Id,
                    ["ok"] = sawBusy && !forceKill
                }
            };
            try
            {
                WriteEvidence(snapshot);
            }
            catch
            {
                /* window may already be tearing down */
            }
        }

        for (var i = 0; i < 240; i++)
        {
            var logPath = Path.Combine(
                InstallPaths.ResolveLogDir(_options.IsolatedRoot, _options.Evidence, _options.UserData),
                "host-lifecycle.jsonl");
            if (File.Exists(logPath))
            {
                var text = File.ReadAllText(logPath);
                if (text.Contains("\"shutdown-busy\"", StringComparison.Ordinal)
                    || text.Contains("\"detail\":\"busy\"", StringComparison.Ordinal))
                {
                    if (!sawBusy)
                    {
                        sawBusy = true;
                        Persist("saw-busy");
                    }
                }
                if (text.Contains("shutdown-hang", StringComparison.Ordinal))
                    forceKill = true;
            }
            if (!IsVisible)
            {
                Persist("window-hidden");
                break;
            }
            if (_python is null || _python.HasExited)
            {
                Persist("python-exited");
                break;
            }
            await Task.Delay(250);
        }
        Persist("final");
        return new Dictionary<string, object?>
        {
            ["skipped"] = false,
            ["sawBusy"] = sawBusy,
            ["forceKill"] = forceKill,
            ["pythonAlive"] = _python is { HasExited: false },
            ["pythonPid"] = _python?.Id,
            ["ok"] = sawBusy && !forceKill
        };
    }

    async Task<object?> RunBusyShutdownAsync()
    {
        // Requires SMM_PROBE_HOLD_BUSY_MS so the runtime keeps Bridge._busy occupied.
        // Proves host/runtime shutdown refusal without Kill mid-work.
        await Task.Delay(200);
        _shutdownAccepted = false;
        using var reply = new ManualResetEventSlim(false);
        _shutdownReply = reply;
        bool gotReply;
        try
        {
            _pipe?.WriteMessage(new { v = 1, type = "req", id = "shutdown", cmd = "shutdown", @params = new { } });
            gotReply = reply.Wait(5000);
        }
        finally
        {
            _shutdownReply = null;
        }
        var refusedWhileAlive = gotReply && !_shutdownAccepted && _python is { HasExited: false };
        HostLog.Write("busy-shutdown-probe", refusedWhileAlive ? "refused" : "unexpected", new Dictionary<string, object?>
        {
            ["gotReply"] = gotReply,
            ["accepted"] = _shutdownAccepted,
            ["pythonAlive"] = _python is { HasExited: false }
        });
        return new Dictionary<string, object?>
        {
            ["skipped"] = false,
            ["sawBusy"] = refusedWhileAlive,
            ["gotReply"] = gotReply,
            ["accepted"] = _shutdownAccepted,
            ["pythonAlive"] = _python is { HasExited: false },
            ["pythonPid"] = _python?.Id,
            ["holdMs"] = Environment.GetEnvironmentVariable("SMM_PROBE_HOLD_BUSY_MS"),
            ["ok"] = refusedWhileAlive
        };
    }

    const string P4LifecycleScript = """
        (async () => {
          const wait = (ms) => new Promise(r => setTimeout(r, ms));
          const fail = (error) => { window.__smmScenario = {ok:false, error}; };
          try {
            document.getElementById('library-nav').click();
            await wait(200);
            const first = (S.assets || [])[0];
            if (!first) return fail('no asset');
            const scrollBefore = document.getElementById('viewport')?.scrollTop || 0;
            inspect(first);
            await runCommand('favorite-set', {value: true}, {asset:first, snapshot:S.snapshot, game:$('game').value, epoch:S.epoch});
            await rpc('import-folder', {
              source: window.__p4.single, workshop_id: '990701', title: 'P4 Imported Mod',
              game: $('game').value, snapshot: S.snapshot
            }, true);
            if (typeof load === 'function') await load();
            await wait(200);
            const names = (S.assets || []).map(a => a.name);
            const importedAsset = (S.assets || []).find(a => a.name === 'P4 Imported Mod');
            let files = null;
            if (importedAsset) {
              inspect(importedAsset);
              document.getElementById('inspector-file-toggle')?.click();
              files = await rpc('asset-management', {
                game: $('game').value, snapshot: S.snapshot, token: importedAsset.token, internal_id: importedAsset.internal_id
              });
              if (files && files.version) {
                await runCommand('file-selection', {mode: 'all', version: files.version}, {
                  asset: importedAsset, snapshot: S.snapshot, game: $('game').value, epoch: S.epoch
                });
              }
            }
            const round = (S.assets || []).find(a => a.name === 'RoundTripMod') || first;
            inspect(round); toggleSelection(round.token);
            const deployed = await runCommand('deploy', {}, {asset:round, snapshot:S.snapshot, game:$('game').value, epoch:S.epoch});
            document.getElementById('deployment-nav').click(); await wait(200);
            document.getElementById('library-nav').click(); await wait(200);
            const afterDeploy = (S.assets || []).find(a => a.internal_id === round.internal_id);
            const undeployed = await runCommand('undeploy', {}, {asset:afterDeploy, snapshot:S.snapshot, game:$('game').value, epoch:S.epoch});
            const redeployed = await runCommand('deploy', {}, {
              asset: (S.assets || []).find(a => a.internal_id === round.internal_id),
              snapshot: S.snapshot, game: $('game').value, epoch: S.epoch
            });
            let archive = {skipped: true};
            if (window.__p4.tool) {
              document.getElementById('custom-nav').click(); await wait(200);
              await rpc('archive-save', {
                game: $('game').value, source_dir: window.__p4.archiveSource, output_dir: window.__p4.archiveOut,
                tool_path: window.__p4.tool, format: '7z', level: 1, open_output: false
              }, true);
              await rpc('archive-start', {
                game: $('game').value, source_dir: window.__p4.archiveSource, output_dir: window.__p4.archiveOut,
                tool_path: window.__p4.tool, format: '7z', level: 1, open_output: false
              }, true);
              for (let i = 0; i < 80; i++) {
                archive = await rpc('archive-state', {game: $('game').value, page: 0});
                if (!archive.running) break;
                await wait(250);
              }
              document.getElementById('library-nav').click(); await wait(150);
              document.getElementById('custom-nav').click(); await wait(150);
            }
            const favorite = (S.assets || []).find(a => a.internal_id === first.internal_id);
            window.__smmScenario = {
              ok: names[0] === 'P4 Imported Mod' && !!(afterDeploy && afterDeploy.deployed) && !!redeployed,
              imported: names[0],
              namesHead: names.slice(0, 4),
              favorite: !!(favorite && favorite.favorite),
              scrollBefore, scrollAfter: document.getElementById('viewport')?.scrollTop || 0,
              filesOpen: !!(document.getElementById('inspector-files') && !document.getElementById('inspector-files').hidden),
              deployed: !!(afterDeploy && afterDeploy.deployed),
              undeploy: !!undeployed, redeploy: !!redeployed, archive, files
            };
          } catch (exc) { fail(String(exc && exc.message || exc)); }
        })()
        """;

    async Task<object?> WaitScenarioAsync(int tries = 200)
    {
        for (var i = 0; i < tries; i++)
        {
            var raw = await EvalObject("window.__smmScenario");
            if (raw.ValueKind is JsonValueKind.Object)
                return JsonElementToObject(raw);
            await Task.Delay(100);
        }
        return new Dictionary<string, object?> { ["ok"] = false, ["error"] = "scenario timeout" };
    }

    void KillOwnedWebView2()
    {
        var ids = new HashSet<int>();
        try
        {
            if (WebView.CoreWebView2 is not null)
                ids.Add(unchecked((int)WebView.CoreWebView2.BrowserProcessId));
        }
        catch
        {
            /* controller may already be gone */
        }
        var root = Environment.ProcessId;
        foreach (var proc in Process.GetProcessesByName("msedgewebview2"))
        {
            try
            {
                if (ids.Contains(proc.Id) || IsDescendant(proc.Id, root))
                    ids.Add(proc.Id);
            }
            catch
            {
                /* skip inaccessible processes */
            }
        }
        foreach (var id in ids)
        {
            try
            {
                Process.GetProcessById(id).Kill(entireProcessTree: false);
            }
            catch
            {
                /* best-effort owned WebView2 only */
            }
        }
    }

    static bool IsDescendant(int pid, int root)
    {
        for (var i = 0; i < 8 && pid > 0; i++)
        {
            if (pid == root)
                return true;
            pid = ParentProcessId(pid);
        }
        return false;
    }

    static int ParentProcessId(int pid)
    {
        var handle = OpenProcess(0x1000, false, pid);
        if (handle == IntPtr.Zero)
            return 0;
        try
        {
            var info = new ProcessBasicInformation();
            if (NtQueryInformationProcess(handle, 0, ref info, Marshal.SizeOf<ProcessBasicInformation>(), out _) != 0)
                return 0;
            return unchecked((int)info.InheritedFromUniqueProcessId.ToInt64());
        }
        finally
        {
            CloseHandle(handle);
        }
    }

    static bool DismissOwnedDialog()
    {
        var found = IntPtr.Zero;
        EnumWindows((hwnd, _) =>
        {
            GetWindowThreadProcessId(hwnd, out var pid);
            if (pid != Environment.ProcessId || !IsWindowVisible(hwnd))
                return true;
            var cls = new char[256];
            GetClassName(hwnd, cls, cls.Length);
            var name = new string(cls).TrimEnd('\0');
            if (name is "#32770" || name.Contains("Dialog", StringComparison.Ordinal))
            {
                found = hwnd;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        if (found == IntPtr.Zero)
            return false;
        PostMessage(found, 0x0010, IntPtr.Zero, IntPtr.Zero);
        return true;
    }

    async Task<double?> SampleWhiteRatioAsync()
    {
        if (WebView.CoreWebView2 is null)
            return null;
        try
        {
            using var buffer = new MemoryStream();
            await WebView.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, buffer);
            buffer.Position = 0;
            using var bitmap = new System.Drawing.Bitmap(buffer);
            var white = 0;
            var total = 0;
            for (var y = 0; y < bitmap.Height; y += 8)
            {
                for (var x = 0; x < bitmap.Width; x += 8)
                {
                    var pixel = bitmap.GetPixel(x, y);
                    total++;
                    if (pixel.R > 240 && pixel.G > 240 && pixel.B > 240)
                        white++;
                }
            }
            return total == 0 ? null : (double)white / total;
        }
        catch (Exception ex)
        {
            HostLog.Write("paint-sample-failed", ex.Message);
            return null;
        }
    }

    async Task<JsonElement> EvalObject(string script)
    {
        var raw = await WebView.ExecuteScriptAsync(script);
        using var doc = JsonDocument.Parse(string.IsNullOrWhiteSpace(raw) ? "null" : raw);
        return doc.RootElement.Clone();
    }

    Task EvalVoid(string script) => WebView.ExecuteScriptAsync(script);

    async Task DispatchWebMouseAsync(string type, double x, double y, int buttons)
    {
        if (WebView.CoreWebView2 is null)
            return;
        var payload = JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["type"] = type,
            ["x"] = x,
            ["y"] = y,
            ["button"] = "left",
            ["buttons"] = buttons,
            ["clickCount"] = type is "mousePressed" or "mouseReleased" ? 1 : 0,
            ["pointerType"] = "mouse",
        });
        await WebView.CoreWebView2.CallDevToolsProtocolMethodAsync("Input.dispatchMouseEvent", payload);
    }

    static object? JsonElementToObject(JsonElement element)
    {
        return element.ValueKind switch
        {
            JsonValueKind.Object => element.EnumerateObject().ToDictionary(p => p.Name, p => JsonElementToObject(p.Value)),
            JsonValueKind.Array => element.EnumerateArray().Select(JsonElementToObject).ToList(),
            JsonValueKind.String => element.GetString(),
            JsonValueKind.Number => element.TryGetInt64(out var n) ? n : element.GetDouble(),
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            _ => null
        };
    }

    void WriteEvidence(Dictionary<string, object?> snapshot)
    {
        if (string.IsNullOrWhiteSpace(_options.Evidence))
            return;
        Directory.CreateDirectory(_options.Evidence);
        File.WriteAllText(Path.Combine(_options.Evidence, "probe.json"),
            JsonSerializer.Serialize(snapshot, new JsonSerializerOptions { WriteIndented = true }));
    }

    void OnClosing(object? sender, System.ComponentModel.CancelEventArgs e)
    {
        // Never block the WPF UI thread on synchronous pipe waits.
        if (_python is null || _python.HasExited || _shutdownAccepted)
        {
            _readerStop = true;
            _closing = true;
            return;
        }

        e.Cancel = true;
        if (_closingInProgress)
            return;
        _closingInProgress = true;
        _ = BeginGracefulShutdownAsync();
    }

    async Task BeginGracefulShutdownAsync()
    {
        var maxGraceMs = _options.Probe ? 60000 : 10000;
        const int perCallTimeoutMs = 2000;
        var sw = Stopwatch.StartNew();
        var accepted = false;
        try
        {
            while (sw.ElapsedMilliseconds < maxGraceMs)
            {
                if (_python is null || _python.HasExited || _ipcEnded)
                {
                    accepted = true;
                    break;
                }

                var tcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                Volatile.Write(ref _shutdownReplyTcs, tcs);
                try
                {
                    await Task.Run(() => _pipe?.WriteMessage(new
                    {
                        v = 1,
                        type = "req",
                        id = "shutdown",
                        cmd = "shutdown",
                        @params = new { }
                    })).ConfigureAwait(false);
                }
                catch (Exception ex)
                {
                    Interlocked.CompareExchange(ref _shutdownReplyTcs, null, tcs);
                    HostLog.Write("shutdown-error", ex.Message);
                    if (_python is null || _python.HasExited || _ipcEnded)
                    {
                        accepted = true;
                        break;
                    }
                    await Task.Delay(200).ConfigureAwait(false);
                    continue;
                }

                var completed = await Task.WhenAny(tcs.Task, Task.Delay(perCallTimeoutMs)).ConfigureAwait(false);
                Interlocked.CompareExchange(ref _shutdownReplyTcs, null, tcs);
                if (completed == tcs.Task)
                {
                    if (tcs.Task.Result)
                    {
                        accepted = true;
                        break;
                    }
                    HostLog.Write("shutdown-busy", "refused");
                }
                else
                {
                    HostLog.Write("shutdown-busy", "timeout");
                }
                await Task.Delay(200).ConfigureAwait(false);
            }

            if (!accepted && _python is { HasExited: false })
            {
                if (_options.Probe)
                {
                    _closingInProgress = false;
                    return;
                }
                HostLog.Write("shutdown-grace-timeout", $"grace period ({maxGraceMs}ms) expired; closing host");
            }
            else if (accepted && _python is { HasExited: false })
            {
                var exitSw = Stopwatch.StartNew();
                while (exitSw.ElapsedMilliseconds < 3000 && _python is { HasExited: false })
                    await Task.Delay(50).ConfigureAwait(false);
                if (_python is { HasExited: false })
                {
                    HostLog.Write("shutdown-hang", "backend accepted close but did not exit");
                    StopBackendProcess(force: true);
                }
            }

            _shutdownAccepted = true;
            _readerStop = true;
            _closing = true;
            await Dispatcher.InvokeAsync(Close);
        }
        catch (Exception ex)
        {
            HostLog.Write("shutdown-error", ex.Message);
            _shutdownAccepted = true;
            _readerStop = true;
            _closing = true;
            try
            {
                await Dispatcher.InvokeAsync(Close);
            }
            catch
            {
                /* closing */
            }
        }
    }

    void OnClosed(object? sender, EventArgs e)
    {
        _readerStop = true;
        _closing = true;
        try { _pipe?.Dispose(); } catch { /* closing */ }
        _pipe = null;
        // Only force-kill if the process is still around after a successful close path.
        // Busy refusals cancel Closing, so OnClosed does not run while work is active.
        StopBackendProcess(force: _shutdownAccepted);
    }

    void StopBackendProcess(bool force = false)
    {
        if (_python is null)
            return;
        try
        {
            if (_python.HasExited)
                return;
            if (!force)
            {
                HostLog.Write("shutdown-skip-kill", "backend still running; refusing forced terminate");
                return;
            }
            _python.Kill(entireProcessTree: true);
            _python.WaitForExit(5000);
        }
        catch
        {
            /* closing */
        }
    }
}
