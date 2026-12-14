using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Net.Http;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MeetingScribe.Core;

namespace MeetingScribe.WinApp;

public sealed record UpdateSnapshot(
    string Phase,
    string CurrentVersion,
    int CurrentBuild,
    string? LatestVersion,
    string? Notes,
    int DownloadProgress,
    string Message,
    string FeedUrl)
{
    public Dictionary<string, object?> ToDictionary()
    {
        var dict = new Dictionary<string, object?>
        {
            ["phase"] = Phase,
            ["currentVersion"] = CurrentVersion,
            ["currentBuild"] = CurrentBuild,
            ["downloadProgress"] = DownloadProgress,
            ["message"] = Message,
            ["feedUrl"] = FeedUrl,
        };
        if (!string.IsNullOrEmpty(LatestVersion)) dict["latestVersion"] = LatestVersion;
        if (!string.IsNullOrEmpty(Notes)) dict["notes"] = Notes;
        return dict;
    }
}

public sealed class UpdateManager
{
    private const string DefaultFeedUrl = "https://spacebit.cn/meeting-scribe/releases/latest-win.json";
    private readonly object _lock = new();
    private string _phase = "idle";
    private UpdateManifest? _latestManifest;
    private int _downloadProgress;
    private string _statusMessage = string.Empty;
    private string? _customFeedUrl;
    private DateTime _lastCheckUtc = DateTime.MinValue;

    public Func<bool> IsBusyRecordingProvider { get; set; } = () => false;
    public Action<UpdateSnapshot>? OnStateChange { get; set; }
    public Action? OnWillTerminateForUpdate { get; set; }

    public string CurrentVersion { get; }
    public int CurrentBuild { get; }

    public string ConfiguredFeedUrl
    {
        get
        {
            var env = Environment.GetEnvironmentVariable("MEETING_SCRIBE_UPDATE_FEED_URL");
            if (!string.IsNullOrWhiteSpace(env)) return env.Trim();
            lock (_lock)
            {
                if (!string.IsNullOrWhiteSpace(_customFeedUrl)) return _customFeedUrl!;
            }
            return DefaultFeedUrl;
        }
    }

    public UpdateManager()
    {
        var ver = Assembly.GetExecutingAssembly().GetName().Version;
        if (ver != null)
        {
            CurrentVersion = $"{ver.Major}.{ver.Minor}.{Math.Max(0, ver.Build)}";
            CurrentBuild = ver.Major * 10000 + ver.Minor * 100 + Math.Max(0, ver.Build);
        }
        else
        {
            CurrentVersion = "0.4.8";
            CurrentBuild = 408;
        }
        _customFeedUrl = LoadCustomFeed();
    }

    public void SetCustomFeedUrl(string? url)
    {
        var trimmed = (url ?? string.Empty).Trim();
        lock (_lock) _customFeedUrl = string.IsNullOrEmpty(trimmed) ? null : trimmed;
        SaveCustomFeed(_customFeedUrl);
        OnStateChange?.Invoke(CurrentSnapshot());
    }

    public UpdateSnapshot CurrentSnapshot()
    {
        lock (_lock)
        {
            return new UpdateSnapshot(
                Phase: _phase,
                CurrentVersion: CurrentVersion,
                CurrentBuild: CurrentBuild,
                LatestVersion: _latestManifest?.Version,
                Notes: _latestManifest?.Notes,
                DownloadProgress: _downloadProgress,
                Message: _statusMessage,
                FeedUrl: ConfiguredFeedUrl);
        }
    }

    public void CheckIfStale(TimeSpan minInterval)
    {
        lock (_lock)
        {
            if (DateTime.UtcNow - _lastCheckUtc < minInterval) return;
        }
        _ = CheckForUpdatesAsync(userInitiated: false);
    }

    public async Task<UpdateSnapshot> CheckForUpdatesAsync(bool userInitiated)
    {
        lock (_lock)
        {
            if (_phase is "downloading" or "verifying" or "installing")
            {
                return CurrentSnapshot();
            }
            _lastCheckUtc = DateTime.UtcNow;
        }
        UpdateState("checking", 0, "正在检查 Windows 新版本...");

        try
        {
            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(12) };
            http.DefaultRequestHeaders.UserAgent.ParseAdd($"MeetingScribeWin/{CurrentVersion}");
            var url = ConfiguredFeedUrl;
            var sep = url.Contains('?') ? "&" : "?";
            var json = await http.GetStringAsync($"{url}{sep}t={DateTimeOffset.UtcNow.ToUnixTimeSeconds()}").ConfigureAwait(false);
            var manifest = JsonSerializer.Deserialize<UpdateManifest>(json);
            if (manifest == null || string.IsNullOrWhiteSpace(manifest.Version) || string.IsNullOrWhiteSpace(manifest.DownloadUrl))
            {
                throw new InvalidOperationException("更新清单格式无效");
            }

            if (UpdateLogic.IsNewer(manifest.Version, manifest.Build ?? 0, CurrentVersion, CurrentBuild))
            {
                lock (_lock) _latestManifest = manifest;
                UpdateState("available", 0, $"发现新版本 v{manifest.Version}（当前 v{CurrentVersion}）");
            }
            else
            {
                lock (_lock) _latestManifest = null;
                UpdateState("up_to_date", 0, $"当前已是最新版本 v{CurrentVersion}");
            }
        }
        catch (Exception ex)
        {
            if (userInitiated)
            {
                UpdateState("error", 0, $"检查更新失败：{ex.Message}");
            }
            else
            {
                UpdateState("idle", 0, string.Empty);
            }
        }

        return CurrentSnapshot();
    }

    public Task StartInstallAvailableUpdateAsync()
    {
        UpdateManifest? manifest;
        lock (_lock) manifest = _latestManifest;
        if (manifest == null)
        {
            throw new InvalidOperationException("当前没有待安装的新版本，请先点击「检查更新」。");
        }
        if (IsBusyRecordingProvider())
        {
            throw new InvalidOperationException("当前正在录音中，请先结束录音后再安装更新，避免丢失音频。");
        }

        return Task.Run(async () =>
        {
            var stageDir = Path.Combine(Path.GetTempPath(), $"ms_win_update_{Guid.NewGuid():N}");
            Directory.CreateDirectory(stageDir);
            var zipPath = Path.Combine(stageDir, "update.zip");
            try
            {
                UpdateState("downloading", 1, $"正在下载 v{manifest.Version} 更新包...");
                using var http = new HttpClient { Timeout = TimeSpan.FromMinutes(10) };
                using var resp = await http.GetAsync(manifest.DownloadUrl, HttpCompletionOption.ResponseHeadersRead).ConfigureAwait(false);
                resp.EnsureSuccessStatusCode();
                var total = resp.Content.Headers.ContentLength ?? manifest.SizeBytes ?? 0;

                await using (var src = await resp.Content.ReadAsStreamAsync().ConfigureAwait(false))
                await using (var dst = File.Create(zipPath))
                {
                    var buf = new byte[81920];
                    long written = 0;
                    var lastPct = 1;
                    int read;
                    while ((read = await src.ReadAsync(buf).ConfigureAwait(false)) > 0)
                    {
                        await dst.WriteAsync(buf.AsMemory(0, read)).ConfigureAwait(false);
                        written += read;
                        if (total > 0)
                        {
                            var pct = Math.Clamp((int)Math.Round(written * 100.0 / total), 1, 99);
                            if (pct != lastPct)
                            {
                                lastPct = pct;
                                var mbDone = written / 1048576.0;
                                var mbTot = total / 1048576.0;
                                UpdateState("downloading", pct, $"正在下载更新包 {pct}%（{mbDone:F1} / {mbTot:F1} MB）...");
                            }
                        }
                    }
                }

                UpdateState("verifying", 100, "正在校验更新包完整性（SHA-256）...");
                if (!string.IsNullOrWhiteSpace(manifest.Sha256))
                {
                    var actual = UpdateLogic.Sha256Hex(zipPath);
                    if (!string.Equals(actual, manifest.Sha256.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        throw new InvalidOperationException("更新包 SHA-256 校验失败，已自动丢弃以保障安全。");
                    }
                }

                var unpackDir = Path.Combine(stageDir, "unpacked");
                ZipFile.ExtractToDirectory(zipPath, unpackDir, overwriteFiles: true);

                var sourceDir = FindExtractedAppDir(unpackDir)
                    ?? throw new InvalidOperationException("更新包中未找到「腾讯会议纪要助手.exe」。");

                var targetDir = AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
                UpdateState("installing", 100, $"校验通过！正在安装 v{manifest.Version} 并自动重启...");

                ScheduleAtomicReplaceAndRelaunch(sourceDir, targetDir, stageDir);
                await Task.Delay(250).ConfigureAwait(false);
                OnWillTerminateForUpdate?.Invoke();
            }
            catch (Exception ex)
            {
                try { Directory.Delete(stageDir, recursive: true); } catch { }
                UpdateState("error", 0, ex.Message);
            }
        });
    }

    private static string? FindExtractedAppDir(string root)
    {
        if (File.Exists(Path.Combine(root, "腾讯会议纪要助手.exe"))) return root;
        foreach (var dir in Directory.EnumerateDirectories(root))
        {
            if (File.Exists(Path.Combine(dir, "腾讯会议纪要助手.exe"))) return dir;
        }
        return null;
    }

    private static void ScheduleAtomicReplaceAndRelaunch(string sourceDir, string targetDir, string stageDir)
    {
        var pid = Environment.ProcessId;
        var scriptPath = Path.Combine(Path.GetTempPath(), $"ms_apply_update_{Guid.NewGuid():N}.ps1");
        var psScript = $@"
$ErrorActionPreference = 'SilentlyContinue'
$oldPid = {pid}
for ($i = 0; $i -lt 80; $i++) {{
  if (-not (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {{ break }}
  Start-Sleep -Milliseconds 250
}}
Start-Sleep -Milliseconds 400
$src = '{sourceDir.Replace("'", "''")}'
$dst = '{targetDir.Replace("'", "''")}'
$stage = '{stageDir.Replace("'", "''")}'
robocopy $src $dst /E /IS /IT /R:5 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
$exe = Join-Path $dst '腾讯会议纪要助手.exe'
if (Test-Path $exe) {{
  Start-Process -FilePath $exe -WorkingDirectory $dst
}}
Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue
";
        File.WriteAllText(scriptPath, psScript, new UTF8Encoding(encoderShouldEmitUTF8Identifier: true));
        Process.Start(new ProcessStartInfo
        {
            FileName = "powershell.exe",
            Arguments = $"-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"{scriptPath}\"",
            UseShellExecute = false,
            CreateNoWindow = true,
        });
    }

    private void UpdateState(string phase, int progress, string message)
    {
        lock (_lock)
        {
            _phase = phase;
            _downloadProgress = progress;
            _statusMessage = message;
        }
        OnStateChange?.Invoke(CurrentSnapshot());
    }

    private static string? LoadCustomFeed()
    {
        try
        {
            if (!File.Exists(AppPaths.PrefsPath)) return null;
            using var doc = JsonDocument.Parse(File.ReadAllText(AppPaths.PrefsPath));
            if (doc.RootElement.TryGetProperty("customUpdateFeedUrl", out var p) && p.ValueKind == JsonValueKind.String)
            {
                return p.GetString();
            }
        }
        catch { }
        return null;
    }

    private static void SaveCustomFeed(string? url)
    {
        try
        {
            Directory.CreateDirectory(AppPaths.DataRoot);
            Dictionary<string, object?> dict = new();
            if (File.Exists(AppPaths.PrefsPath))
            {
                try
                {
                    dict = JsonSerializer.Deserialize<Dictionary<string, object?>>(File.ReadAllText(AppPaths.PrefsPath)) ?? new();
                }
                catch { }
            }
            if (string.IsNullOrWhiteSpace(url)) dict.Remove("customUpdateFeedUrl");
            else dict["customUpdateFeedUrl"] = url;
            File.WriteAllText(AppPaths.PrefsPath, JsonSerializer.Serialize(dict, new JsonSerializerOptions { WriteIndented = true }));
        }
        catch { }
    }
}
