using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MeetingScribe.Core;

namespace MeetingScribe.WinApp;

public sealed record LocalEngineSnapshot(
    bool RuntimeInstalled,
    bool EngineRunning,
    bool ModelCached,
    bool Installing,
    int Percent,
    string Message,
    string? Error)
{
    public Dictionary<string, object?> ToDictionary()
    {
        var dict = new Dictionary<string, object?>
        {
            ["runtimeInstalled"] = RuntimeInstalled,
            ["engineRunning"] = EngineRunning,
            ["modelCached"] = ModelCached,
            ["installing"] = Installing,
            ["percent"] = Percent,
            ["message"] = Message,
        };
        if (!string.IsNullOrEmpty(Error))
        {
            dict["error"] = Error;
        }
        return dict;
    }
}

public sealed class BackendManager : IDisposable
{
    private const string BaseUrl = "http://127.0.0.1:8765";
    private static readonly HttpClient SharedHttp = new() { Timeout = TimeSpan.FromSeconds(2.5) };

    private readonly object _lock = new();
    private Process? _serverProcess;
    private StreamWriter? _logWriter;
    private CancellationTokenSource? _modelPollCts;

    private bool _installing;
    private bool _engineReady;
    private int _setupPercent;
    private string _setupMessage = string.Empty;
    private string? _setupError;

    public Action<LocalEngineSnapshot>? OnEngineStateChange { get; set; }

    private static string? BundledBootstrapScript
    {
        get
        {
            var p = Path.Combine(AppContext.BaseDirectory, "Resources", "server", "bootstrap.ps1");
            return File.Exists(p) ? p : null;
        }
    }

    public bool IsRuntimeInstalled
    {
        get
        {
            var py = Path.Combine(AppPaths.RuntimeDir, ".venv", "Scripts", "python.exe");
            var stamp = Path.Combine(AppPaths.RuntimeDir, ".deps_sha256");
            return File.Exists(py) && File.Exists(stamp);
        }
    }

    public bool IsWhisperModelCachedOnDisk
    {
        get
        {
            var hubDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".cache",
                "huggingface",
                "hub");
            if (!Directory.Exists(hubDir)) return false;

            var repoCandidates = new[]
            {
                "models--Systran--faster-whisper-small",
                "models--deepdml--faster-whisper-large-v3-turbo-ct2",
                "models--Systran--faster-whisper-medium",
            };
            foreach (var repoDir in repoCandidates)
            {
                var snapRoot = Path.Combine(hubDir, repoDir, "snapshots");
                if (!Directory.Exists(snapRoot)) continue;
                foreach (var snap in Directory.EnumerateDirectories(snapRoot))
                {
                    if (File.Exists(Path.Combine(snap, "config.json")) &&
                        (File.Exists(Path.Combine(snap, "model.bin")) ||
                         File.Exists(Path.Combine(snap, "model.safetensors"))))
                    {
                        return true;
                    }
                }
            }
            return false;
        }
    }

    public LocalEngineSnapshot CurrentSnapshot()
    {
        lock (_lock)
        {
            return new LocalEngineSnapshot(
                RuntimeInstalled: IsRuntimeInstalled,
                EngineRunning: _engineReady,
                ModelCached: IsWhisperModelCachedOnDisk,
                Installing: _installing,
                Percent: _setupPercent,
                Message: _setupMessage,
                Error: _setupError);
        }
    }

    private void NotifyState()
    {
        OnEngineStateChange?.Invoke(CurrentSnapshot());
    }

    public async Task<(bool Ok, bool NativeSupport)> CheckHealthAsync()
    {
        try
        {
            using var resp = await SharedHttp.GetAsync($"{BaseUrl}/health").ConfigureAwait(false);
            if (!resp.IsSuccessStatusCode)
            {
                lock (_lock) _engineReady = false;
                return (false, false);
            }
            var body = await resp.Content.ReadAsStringAsync().ConfigureAwait(false);
            using var doc = JsonDocument.Parse(body);
            var statusOk = doc.RootElement.TryGetProperty("status", out var s) && s.GetString() == "ok";
            var native = doc.RootElement.TryGetProperty("nativeSupport", out var n) && n.ValueKind == JsonValueKind.True;
            lock (_lock) _engineReady = statusOk && native;
            return (statusOk, native);
        }
        catch
        {
            lock (_lock) _engineReady = false;
            return (false, false);
        }
    }

    public void StartSilentlyIfInstalled()
    {
        Task.Run(async () =>
        {
            var (ok, native) = await CheckHealthAsync().ConfigureAwait(false);
            if (ok && native)
            {
                NotifyState();
                return;
            }
            if (!IsRuntimeInstalled)
            {
                NotifyState();
                return;
            }
            await EnsureRunningAsync(includeModelDownload: false).ConfigureAwait(false);
        });
    }

    public Task EnsureRunningAsync(bool includeModelDownload = false)
    {
        return Task.Run(async () =>
        {
            var (ok, native) = await CheckHealthAsync().ConfigureAwait(false);
            if (ok && native)
            {
                if (includeModelDownload && !IsWhisperModelCachedOnDisk)
                {
                    await TriggerModelDownloadFlowAsync().ConfigureAwait(false);
                    return;
                }
                lock (_lock)
                {
                    _engineReady = true;
                    _installing = false;
                    _setupPercent = 100;
                    _setupError = null;
                    _setupMessage = "本机免费 Whisper 语音引擎已就绪";
                }
                NotifyState();
                return;
            }

            if (ok && !native)
            {
                SetError("检测到端口 8765 正在运行旧版本或其它程序，请关闭占用 8765 端口的程序后重试。");
                return;
            }

            var script = BundledBootstrapScript;
            if (string.IsNullOrEmpty(script))
            {
                SetError("应用内置转写引擎脚本缺失（Resources\\server\\bootstrap.ps1），请重新下载完整压缩包。");
                return;
            }

            var firstSetup = !IsRuntimeInstalled;
            var timeoutSec = firstSetup ? 600 : 50;
            var scaleMax = (includeModelDownload && !IsWhisperModelCachedOnDisk) ? 45 : 95;

            lock (_lock)
            {
                _installing = firstSetup || includeModelDownload;
                _setupError = null;
                _setupPercent = firstSetup ? 6 : 60;
                _setupMessage = firstSetup
                    ? "正在初始化本机独立 Python 3.12 与免费 Whisper 语音引擎（仅首次需要约 1 分钟）..."
                    : "正在启动本机免费语音转写引擎...";
            }
            NotifyState();

            try
            {
                LaunchServerProcess(script, (pct, msg) =>
                {
                    var scaled = Math.Clamp((int)Math.Round(pct * (scaleMax / 100.0)), 5, scaleMax);
                    lock (_lock)
                    {
                        _setupPercent = scaled;
                        _setupMessage = msg;
                    }
                    NotifyState();
                });

                var deadline = DateTime.UtcNow.AddSeconds(timeoutSec);
                while (DateTime.UtcNow < deadline)
                {
                    Process? p;
                    lock (_lock) p = _serverProcess;
                    if (p != null && p.HasExited)
                    {
                        var tail = TailServerLog();
                        var detail = string.IsNullOrWhiteSpace(tail)
                            ? $"请查看日志：{Path.Combine(AppPaths.LogsDir, "server.log")}"
                            : $"最近日志：\n{tail}";
                        SetError($"本地转写引擎启动异常退出（退出码 {p.ExitCode}）。{detail}");
                        return;
                    }

                    var (hOk, hNative) = await CheckHealthAsync().ConfigureAwait(false);
                    if (hOk && hNative)
                    {
                        if (includeModelDownload && !IsWhisperModelCachedOnDisk)
                        {
                            await TriggerModelDownloadFlowAsync().ConfigureAwait(false);
                        }
                        else
                        {
                            lock (_lock)
                            {
                                _engineReady = true;
                                _installing = false;
                                _setupPercent = 100;
                                _setupError = null;
                                _setupMessage = "本机免费 Whisper 语音引擎已就绪";
                            }
                            NotifyState();
                        }
                        return;
                    }

                    await Task.Delay(600).ConfigureAwait(false);
                }

                SetError($"等待本地语音转写引擎就绪超时，请检查网络连接或查看日志：{Path.Combine(AppPaths.LogsDir, "server.log")}");
            }
            catch (Exception ex)
            {
                SetError($"启动本地引擎失败：{ex.Message}");
            }
        });
    }

    private async Task TriggerModelDownloadFlowAsync()
    {
        lock (_lock)
        {
            _installing = true;
            _setupError = null;
            _setupPercent = Math.Max(_setupPercent, 48);
            _setupMessage = "运行环境已装好，正在通过国内加速镜像下载本机免费 Whisper 语音模型（仅首次需要）...";
        }
        NotifyState();

        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, $"{BaseUrl}/api/model/download");
            using var resp = await SharedHttp.SendAsync(req).ConfigureAwait(false);
            resp.EnsureSuccessStatusCode();
        }
        catch (Exception ex)
        {
            SetError($"触发语音模型下载失败：{ex.Message}");
            return;
        }

        _modelPollCts?.Cancel();
        var cts = new CancellationTokenSource();
        _modelPollCts = cts;
        var ct = cts.Token;

        while (!ct.IsCancellationRequested)
        {
            await Task.Delay(1200, ct).ConfigureAwait(false);
            try
            {
                var body = await SharedHttp.GetStringAsync($"{BaseUrl}/api/model/status", ct).ConfigureAwait(false);
                using var doc = JsonDocument.Parse(body);
                var root = doc.RootElement;
                var cached = root.TryGetProperty("cached", out var c) && c.ValueKind == JsonValueKind.True;
                var downloading = root.TryGetProperty("downloading", out var d) && d.ValueKind == JsonValueKind.True;
                var pct = root.TryGetProperty("percent", out var p) && p.TryGetInt32(out var pv) ? pv : 0;
                var msg = root.TryGetProperty("message", out var m) ? (m.GetString() ?? "") : "";
                var err = root.TryGetProperty("error", out var e) ? e.GetString() : null;

                if (cached)
                {
                    lock (_lock)
                    {
                        _installing = false;
                        _setupPercent = 100;
                        _setupError = null;
                        _setupMessage = "本机免费 Whisper 语音引擎与模型已全部就绪！";
                    }
                    NotifyState();
                    return;
                }
                if (!string.IsNullOrWhiteSpace(err) && !downloading)
                {
                    SetError(err);
                    return;
                }
                var combined = Math.Clamp(48 + (int)Math.Round(pct * 0.52), 48, 99);
                lock (_lock)
                {
                    _setupPercent = combined;
                    if (!string.IsNullOrWhiteSpace(msg)) _setupMessage = msg;
                }
                NotifyState();
            }
            catch (OperationCanceledException)
            {
                return;
            }
            catch { }
        }
    }

    private void LaunchServerProcess(string scriptPath, Action<int, string> onProgress)
    {
        Directory.CreateDirectory(AppPaths.LogsDir);
        Directory.CreateDirectory(AppPaths.RuntimeDir);
        Directory.CreateDirectory(AppPaths.TempDir);

        var logPath = Path.Combine(AppPaths.LogsDir, "server.log");
        lock (_lock)
        {
            try { _logWriter?.Dispose(); } catch { }
            _logWriter = new StreamWriter(new FileStream(logPath, FileMode.Append, FileAccess.Write, FileShare.ReadWrite), Encoding.UTF8)
            {
                AutoFlush = true,
            };
        }

        var psi = new ProcessStartInfo
        {
            FileName = "powershell.exe",
            Arguments = $"-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{scriptPath}\"",
            WorkingDirectory = AppPaths.RuntimeDir,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
        };
        psi.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
        psi.Environment["PYTHONUTF8"] = "1";
        psi.Environment["MEETING_SCRIBE_PARENT_PID"] = Environment.ProcessId.ToString();
        psi.Environment["MEETING_SCRIBE_DATA_DIR"] = AppPaths.DataRoot;
        psi.Environment["TMP"] = AppPaths.TempDir;
        psi.Environment["TEMP"] = AppPaths.TempDir;

        var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        void HandleLine(string? line)
        {
            if (line == null) return;
            lock (_lock)
            {
                try { _logWriter?.WriteLine(line); } catch { }
            }
            var trimmed = line.Trim();
            if (trimmed.StartsWith("MS_SETUP_PROGRESS|", StringComparison.Ordinal))
            {
                var parts = trimmed.Split('|', 3);
                if (parts.Length == 3 && int.TryParse(parts[1], out var pct))
                {
                    onProgress(pct, parts[2]);
                }
            }
        }

        proc.OutputDataReceived += (_, e) => HandleLine(e.Data);
        proc.ErrorDataReceived += (_, e) => HandleLine(e.Data);
        proc.Start();
        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();

        lock (_lock)
        {
            _serverProcess = proc;
        }
    }

    private void SetError(string err)
    {
        lock (_lock)
        {
            _installing = false;
            _setupError = err;
            _setupMessage = err;
        }
        NotifyState();
    }

    private static string TailServerLog(int maxLines = 8)
    {
        try
        {
            var logPath = Path.Combine(AppPaths.LogsDir, "server.log");
            if (!File.Exists(logPath)) return string.Empty;
            var lines = new List<string>();
            using var fs = new FileStream(logPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
            using var sr = new StreamReader(fs, Encoding.UTF8);
            while (!sr.EndOfStream)
            {
                var line = sr.ReadLine();
                if (!string.IsNullOrWhiteSpace(line)) lines.Add(line);
            }
            var start = Math.Max(0, lines.Count - maxLines);
            return string.Join("\n", lines.GetRange(start, lines.Count - start));
        }
        catch
        {
            return string.Empty;
        }
    }

    public void ShutdownEngineCleanly()
    {
        try { _modelPollCts?.Cancel(); } catch { }
        _modelPollCts?.Dispose();
        _modelPollCts = null;

        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, $"{BaseUrl}/api/shutdown");
            using var cts = new CancellationTokenSource(TimeSpan.FromMilliseconds(500));
            SharedHttp.SendAsync(req, cts.Token).GetAwaiter().GetResult();
        }
        catch { }

        Process? proc;
        lock (_lock)
        {
            proc = _serverProcess;
            _serverProcess = null;
            _engineReady = false;
        }

        if (proc != null)
        {
            try
            {
                if (!proc.HasExited)
                {
                    proc.WaitForExit(1000);
                }
                if (!proc.HasExited)
                {
                    proc.Kill(entireProcessTree: true);
                }
            }
            catch { }
            finally
            {
                proc.Dispose();
            }
        }

        lock (_lock)
        {
            try { _logWriter?.Dispose(); } catch { }
            _logWriter = null;
        }
    }

    public void Dispose()
    {
        ShutdownEngineCleanly();
    }
}
