using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows.Forms;
using MeetingScribe.Core;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace MeetingScribe.WinApp;

public sealed class MainForm : Form
{
    private const string DefaultStudioRemoteUrl = "https://spacebit.cn/meeting-scribe/app/studio.html";
    private const int DwmwaUseImmersiveDarkMode = 20;

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

    private readonly NativeDualRecorder _recorder = new();
    private readonly TencentMeetingMonitor _tmMonitor = new();
    private readonly BackendManager _backend = new();
    private readonly UpdateManager _updater = new();
    private readonly LocalWebServer _localWeb;

    private readonly WebView2 _webView;
    private readonly NotifyIcon _trayIcon;
    private readonly ToolStripMenuItem _tmMenuItem;
    private readonly ToolStripMenuItem _progressMenuItem;
    private readonly ToolStripMenuItem _startMenuItem;
    private readonly ToolStripMenuItem _pauseMenuItem;
    private readonly ToolStripMenuItem _stopMenuItem;
    private readonly ToolStripMenuItem _autoRecordMenuItem;
    private readonly ToolStripMenuItem _updateMenuItem;
    private readonly System.Windows.Forms.Timer _stateTimer;

    private readonly Icon _normalIcon;
    private readonly Icon _recordingIcon;

    private bool _isWebLoaded;
    private bool _allowRealExit;
    private int? _processingPercent;
    private string _processingLabel = string.Empty;

    public MainForm()
    {
        var bundledWeb = Path.Combine(AppContext.BaseDirectory, "Resources", "web");
        _localWeb = new LocalWebServer(bundledWebDir: Directory.Exists(bundledWeb) ? bundledWeb : null);

        _normalIcon = AppIconFactory.CreateBrandIcon(64, recordingDot: false);
        _recordingIcon = AppIconFactory.CreateBrandIcon(64, recordingDot: true);

        Text = "腾讯会议纪要助手";
        Icon = _normalIcon;
        Width = 1280;
        Height = 840;
        MinimumSize = new Size(960, 640);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(11, 13, 17);

        _webView = new WebView2
        {
            Dock = DockStyle.Fill,
            DefaultBackgroundColor = Color.FromArgb(11, 13, 17),
        };
        Controls.Add(_webView);

        // System tray menu
        var trayMenu = new ContextMenuStrip();
        _tmMenuItem = new ToolStripMenuItem("腾讯会议：未运行") { Enabled = false };
        _progressMenuItem = new ToolStripMenuItem("") { Enabled = false, Visible = false };
        _startMenuItem = new ToolStripMenuItem("● 开始双轨录音（我 + 腾讯会议）", null, (_, _) => StartRecordingFromUi("dual", DefaultMeetingTitle(), autoStarted: false));
        _pauseMenuItem = new ToolStripMenuItem("⏸ 暂停录音", null, (_, _) => TogglePauseFromTray()) { Visible = false };
        _stopMenuItem = new ToolStripMenuItem("■ 结束录音并生成纪要", null, (_, _) => StopRecordingExternal()) { Visible = false };
        _autoRecordMenuItem = new ToolStripMenuItem("⚡ 进腾讯会议自动开录", null, (_, _) =>
        {
            _tmMonitor.AutoRecordEnabled = !_tmMonitor.AutoRecordEnabled;
            UpdateTrayUi();
            PushTencentMeetingStatus();
        })
        { Checked = _tmMonitor.AutoRecordEnabled };
        var openItem = new ToolStripMenuItem("🖥 打开主工作台窗口", null, (_, _) => ShowMainWindow());
        var hideItem = new ToolStripMenuItem("🙈 隐藏到系统托盘", null, (_, _) => Hide());
        _updateMenuItem = new ToolStripMenuItem("🔄 检查更新…", null, (_, _) => _ = CheckForUpdatesInteractiveAsync());
        var verItem = new ToolStripMenuItem($"当前版本 v{_updater.CurrentVersion}") { Enabled = false };
        var quitItem = new ToolStripMenuItem("退出腾讯会议纪要助手", null, (_, _) => RequestCleanExit());

        trayMenu.Items.AddRange(new ToolStripItem[]
        {
            _tmMenuItem,
            _progressMenuItem,
            new ToolStripSeparator(),
            _startMenuItem,
            _pauseMenuItem,
            _stopMenuItem,
            new ToolStripSeparator(),
            _autoRecordMenuItem,
            new ToolStripSeparator(),
            openItem,
            hideItem,
            new ToolStripSeparator(),
            _updateMenuItem,
            verItem,
            new ToolStripSeparator(),
            quitItem,
        });

        _trayIcon = new NotifyIcon
        {
            Icon = _normalIcon,
            Text = "腾讯会议纪要助手 · 就绪",
            ContextMenuStrip = trayMenu,
            Visible = true,
        };
        _trayIcon.DoubleClick += (_, _) => ShowMainWindow();

        _stateTimer = new System.Windows.Forms.Timer { Interval = 250 };
        _stateTimer.Tick += (_, _) =>
        {
            var snap = _recorder.CurrentSnapshot();
            if (!snap.IsRecording)
            {
                _stateTimer.Stop();
                UpdateTrayUi();
                return;
            }
            UpdateTrayUi();
            PushRecorderState();
        };

        SetupMonitorsAndCallbacks();

        Load += async (_, _) => await InitializeAsync();
        Activated += (_, _) => _updater.CheckIfStale(TimeSpan.FromHours(4));
        FormClosing += OnMainFormClosing;
    }

    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        try
        {
            var dark = 1;
            DwmSetWindowAttribute(Handle, DwmwaUseImmersiveDarkMode, ref dark, sizeof(int));
        }
        catch { }
    }

    private void SetupMonitorsAndCallbacks()
    {
        _tmMonitor.IsRecordingProvider = () => _recorder.CurrentSnapshot().IsRecording;
        _tmMonitor.IsAutoStartedRecordingProvider = () =>
        {
            var snap = _recorder.CurrentSnapshot();
            return snap.IsRecording && snap.AutoStarted;
        };
        _tmMonitor.OnStateChange = _ => RunOnUi(() =>
        {
            UpdateTrayUi();
            PushTencentMeetingStatus();
        });
        _tmMonitor.OnAutoStartRequested = () => RunOnUi(() =>
        {
            StartRecordingFromUi("dual", DefaultMeetingTitle(), autoStarted: true);
        });
        _tmMonitor.OnAutoStopRequested = () => RunOnUi(StopRecordingExternal);

        _backend.OnEngineStateChange = snap => RunOnUi(() => PushLocalEngineState(snap));

        _updater.IsBusyRecordingProvider = () => _recorder.CurrentSnapshot().IsRecording;
        _updater.OnStateChange = _ => RunOnUi(() =>
        {
            UpdateTrayUi();
            PushUpdateStatus();
        });
        _updater.OnWillTerminateForUpdate = () => RunOnUi(RequestCleanExit);
    }

    private async Task InitializeAsync()
    {
        _localWeb.Start(preferredPort: 8766);
        _tmMonitor.Start();
        _backend.StartSilentlyIfInstalled();

        try
        {
            Directory.CreateDirectory(AppPaths.WebView2UserDataDir);
            var env = await CoreWebView2Environment.CreateAsync(userDataFolder: AppPaths.WebView2UserDataDir);
            await _webView.EnsureCoreWebView2Async(env);
        }
        catch (Exception ex)
        {
            var res = MessageBox.Show(
                $"初始化 Microsoft Edge WebView2 运行时失败：{ex.Message}\n\nWindows 10 部分精简版需要安装官方 WebView2 Runtime。点击「确定」打开微软官方下载页。",
                "需要 WebView2 运行时",
                MessageBoxButtons.OKCancel,
                MessageBoxIcon.Warning);
            if (res == DialogResult.OK)
            {
                try
                {
                    Process.Start(new ProcessStartInfo("https://go.microsoft.com/fwlink/p/?LinkId=2124703") { UseShellExecute = true });
                }
                catch { }
            }
            RequestCleanExit();
            return;
        }

        var core = _webView.CoreWebView2;
        core.Settings.AreDefaultContextMenusEnabled = true;
        core.Settings.IsStatusBarEnabled = false;
        await core.AddScriptToExecuteOnDocumentCreatedAsync(
            "window.__MEETING_SCRIBE_NATIVE__ = true; window.__MEETING_SCRIBE_PLATFORM__ = 'win32';");

        core.WebMessageReceived += (_, e) => HandleWebMessage(e.WebMessageAsJson);
        core.NavigationCompleted += (_, _) =>
        {
            _isWebLoaded = true;
            PushTencentMeetingStatus();
            PushUpdateStatus();
            PushLocalEngineState(_backend.CurrentSnapshot());
            UpdateTrayUi();
            if (_recorder.CurrentSnapshot().IsRecording)
            {
                PushRecorderState();
            }
        };

        var remoteUrl = Environment.GetEnvironmentVariable("MEETING_SCRIBE_STUDIO_URL");
        if (string.IsNullOrWhiteSpace(remoteUrl)) remoteUrl = DefaultStudioRemoteUrl;

        await _localWeb.SyncFromCloudAsync(remoteUrl, TimeSpan.FromMilliseconds(1800));
        core.Navigate(_localWeb.StudioUrl);

        _ = Task.Run(async () =>
        {
            await Task.Delay(4000).ConfigureAwait(false);
            await _updater.CheckForUpdatesAsync(userInitiated: false).ConfigureAwait(false);
        });
    }

    private void HandleWebMessage(string rawJson)
    {
        try
        {
            using var doc = JsonDocument.Parse(rawJson);
            var root = doc.RootElement;
            if (!root.TryGetProperty("id", out var idEl) || !root.TryGetProperty("action", out var actEl)) return;
            var reqId = idEl.GetString() ?? "";
            var action = actEl.GetString() ?? "";
            var hasPayload = root.TryGetProperty("payload", out var payloadEl) && payloadEl.ValueKind == JsonValueKind.Object;

            switch (action)
            {
                case "getStatus":
                    {
                        var snap = _recorder.CurrentSnapshot();
                        ReplyBridge(reqId, true, new Dictionary<string, object?>
                        {
                            ["isRecording"] = snap.IsRecording,
                            ["isPaused"] = snap.IsPaused,
                            ["sessionId"] = snap.SessionId,
                            ["mode"] = snap.Mode,
                            ["title"] = snap.Title,
                            ["elapsedSec"] = snap.ElapsedSec,
                            ["tencentMeetingState"] = _tmMonitor.CurrentState().ToWireString(),
                            ["autoRecord"] = _tmMonitor.AutoRecordEnabled,
                            ["appVersion"] = _updater.CurrentVersion,
                            ["appBuild"] = _updater.CurrentBuild,
                            ["platform"] = "win32",
                            ["updateState"] = _updater.CurrentSnapshot().ToDictionary(),
                            ["localEngineState"] = _backend.CurrentSnapshot().ToDictionary(),
                        });
                        break;
                    }

                case "startRecording":
                    {
                        var mode = hasPayload && payloadEl.TryGetProperty("mode", out var m) ? (m.GetString() ?? "dual") : "dual";
                        var title = hasPayload && payloadEl.TryGetProperty("title", out var t) ? (t.GetString() ?? DefaultMeetingTitle()) : DefaultMeetingTitle();
                        try
                        {
                            var sid = _recorder.Start(mode, title, autoStarted: false);
                            _stateTimer.Start();
                            UpdateTrayUi();
                            PushRecorderState();
                            ReplyBridge(reqId, true, new Dictionary<string, object?> { ["sessionId"] = sid });
                        }
                        catch (Exception ex)
                        {
                            ReplyBridge(reqId, false, null, ex.Message);
                        }
                        break;
                    }

                case "pauseRecording":
                    _recorder.Pause();
                    UpdateTrayUi();
                    PushRecorderState();
                    ReplyBridge(reqId, true, new Dictionary<string, object?> { ["paused"] = true });
                    break;

                case "resumeRecording":
                    _recorder.Resume();
                    UpdateTrayUi();
                    PushRecorderState();
                    ReplyBridge(reqId, true, new Dictionary<string, object?> { ["paused"] = false });
                    break;

                case "stopRecording":
                    {
                        _stateTimer.Stop();
                        var info = _recorder.Stop();
                        if (info == null)
                        {
                            ReplyBridge(reqId, false, null, "当前未在录音");
                            return;
                        }
                        UpdateTrayUi();
                        PushRecorderState();
                        ReplyBridge(reqId, true, new Dictionary<string, object?>
                        {
                            ["sessionId"] = info.SessionId,
                            ["durationSec"] = info.DurationSec,
                            ["title"] = info.Title,
                            ["mode"] = info.Mode,
                        });
                        break;
                    }

                case "setAutoRecord":
                    {
                        var enabled = hasPayload && payloadEl.TryGetProperty("enabled", out var en) && en.ValueKind == JsonValueKind.True;
                        _tmMonitor.AutoRecordEnabled = enabled;
                        UpdateTrayUi();
                        PushTencentMeetingStatus();
                        ReplyBridge(reqId, true, new Dictionary<string, object?> { ["autoRecord"] = enabled });
                        break;
                    }

                case "saveFile":
                    {
                        var filename = hasPayload && payloadEl.TryGetProperty("filename", out var fn) ? (fn.GetString() ?? "会议纪要.md") : "会议纪要.md";
                        var textContent = hasPayload && payloadEl.TryGetProperty("textContent", out var tc) && tc.ValueKind == JsonValueKind.String ? tc.GetString() : null;
                        var sessionId = hasPayload && payloadEl.TryGetProperty("sessionId", out var sid) && sid.ValueKind == JsonValueKind.String ? sid.GetString() : null;
                        HandleSaveFile(reqId, filename, textContent, sessionId);
                        break;
                    }

                case "setProcessingProgress":
                    {
                        var active = hasPayload && payloadEl.TryGetProperty("active", out var a) && a.ValueKind == JsonValueKind.True;
                        var pct = hasPayload && payloadEl.TryGetProperty("percent", out var p) && p.TryGetInt32(out var pv) ? pv : 0;
                        var lbl = hasPayload && payloadEl.TryGetProperty("label", out var l) ? (l.GetString() ?? "转写中") : "转写中";
                        if (active)
                        {
                            _processingPercent = Math.Clamp(pct, 0, 100);
                            _processingLabel = lbl;
                        }
                        else
                        {
                            _processingPercent = null;
                            _processingLabel = string.Empty;
                        }
                        UpdateTrayUi();
                        ReplyBridge(reqId, true, new Dictionary<string, object?> { ["ok"] = true });
                        break;
                    }

                case "checkForUpdates":
                    _ = Task.Run(async () =>
                    {
                        var snap = await _updater.CheckForUpdatesAsync(userInitiated: true).ConfigureAwait(false);
                        RunOnUi(() => ReplyBridge(reqId, true, snap.ToDictionary()));
                    });
                    break;

                case "installUpdate":
                    try
                    {
                        _ = _updater.StartInstallAvailableUpdateAsync();
                        ReplyBridge(reqId, true, new Dictionary<string, object?> { ["started"] = true });
                    }
                    catch (Exception ex)
                    {
                        ReplyBridge(reqId, false, null, ex.Message);
                    }
                    break;

                case "setUpdateFeedUrl":
                    {
                        var feedUrl = hasPayload && payloadEl.TryGetProperty("feedUrl", out var f) ? f.GetString() : null;
                        _updater.SetCustomFeedUrl(feedUrl);
                        ReplyBridge(reqId, true, _updater.CurrentSnapshot().ToDictionary());
                        break;
                    }

                case "installLocalEngine":
                    {
                        var includeModel = !hasPayload || !payloadEl.TryGetProperty("includeModelDownload", out var inc) || inc.ValueKind != JsonValueKind.False;
                        _ = _backend.EnsureRunningAsync(includeModelDownload: includeModel);
                        ReplyBridge(reqId, true, _backend.CurrentSnapshot().ToDictionary());
                        break;
                    }

                default:
                    ReplyBridge(reqId, false, null, $"未知的原生操作: {action}");
                    break;
            }
        }
        catch { }
    }

    private void HandleSaveFile(string reqId, string filename, string? textContent, string? sessionId)
    {
        using var dlg = new SaveFileDialog
        {
            FileName = filename,
            Filter = "所有文件 (*.*)|*.*",
            OverwritePrompt = true,
        };
        if (dlg.ShowDialog(this) != DialogResult.OK)
        {
            ReplyBridge(reqId, true, new Dictionary<string, object?> { ["saved"] = false });
            return;
        }
        try
        {
            if (textContent != null)
            {
                File.WriteAllText(dlg.FileName, textContent, new UTF8Encoding(false));
                ReplyBridge(reqId, true, new Dictionary<string, object?> { ["saved"] = true, ["path"] = dlg.FileName });
                return;
            }
            if (!string.IsNullOrWhiteSpace(sessionId))
            {
                var recDir = Path.Combine(AppPaths.RecordingsDir, sessionId);
                string? src = null;
                foreach (var name in new[] { "mixed.wav", "remote.wav", "mic.wav" })
                {
                    var p = Path.Combine(recDir, name);
                    if (File.Exists(p)) { src = p; break; }
                }
                if (src == null)
                {
                    ReplyBridge(reqId, false, null, "未找到原始录音文件");
                    return;
                }
                File.Copy(src, dlg.FileName, overwrite: true);
                ReplyBridge(reqId, true, new Dictionary<string, object?> { ["saved"] = true, ["path"] = dlg.FileName });
                return;
            }
            ReplyBridge(reqId, false, null, "缺少可导出的内容");
        }
        catch (Exception ex)
        {
            ReplyBridge(reqId, false, null, $"保存失败：{ex.Message}");
        }
    }

    private void StartRecordingFromUi(string mode, string title, bool autoStarted)
    {
        try
        {
            var sid = _recorder.Start(mode, title, autoStarted);
            _stateTimer.Start();
            UpdateTrayUi();
            PushRecorderState();
            PushEvent(new Dictionary<string, object?>
            {
                ["type"] = "recording_started",
                ["sessionId"] = sid,
                ["title"] = title,
                ["mode"] = mode,
            });
        }
        catch (Exception ex)
        {
            _stateTimer.Stop();
            UpdateTrayUi();
            PushEvent(new Dictionary<string, object?>
            {
                ["type"] = "recorder_error",
                ["message"] = ex.Message,
            });
            ShowMainWindow();
        }
    }

    private void TogglePauseFromTray()
    {
        var snap = _recorder.CurrentSnapshot();
        if (!snap.IsRecording) return;
        if (snap.IsPaused) _recorder.Resume();
        else _recorder.Pause();
        UpdateTrayUi();
        PushRecorderState();
    }

    private void StopRecordingExternal()
    {
        _stateTimer.Stop();
        var info = _recorder.Stop();
        if (info == null) return;
        UpdateTrayUi();
        PushRecorderState();
        ShowMainWindow();
        PushEvent(new Dictionary<string, object?>
        {
            ["type"] = "recording_stopped",
            ["sessionId"] = info.SessionId,
            ["durationSec"] = info.DurationSec,
            ["title"] = info.Title,
            ["mode"] = info.Mode,
        });
    }

    private async Task CheckForUpdatesInteractiveAsync()
    {
        var cur = _updater.CurrentSnapshot();
        if (cur.Phase == "available")
        {
            PromptInstallUpdate(cur);
            return;
        }
        ShowMainWindow();
        var snap = await _updater.CheckForUpdatesAsync(userInitiated: true);
        RunOnUi(() =>
        {
            if (snap.Phase == "available")
            {
                PromptInstallUpdate(snap);
            }
            else if (snap.Phase is "up_to_date" or "error")
            {
                MessageBox.Show(
                    this,
                    snap.Message,
                    snap.Phase == "error" ? "检查更新失败" : "已是最新版本",
                    MessageBoxButtons.OK,
                    snap.Phase == "error" ? MessageBoxIcon.Warning : MessageBoxIcon.Information);
            }
        });
    }

    private void PromptInstallUpdate(UpdateSnapshot snap)
    {
        ShowMainWindow();
        var notes = string.IsNullOrWhiteSpace(snap.Notes) ? "" : $"\n\n更新内容：\n{snap.Notes}";
        var res = MessageBox.Show(
            this,
            $"当前版本为 v{snap.CurrentVersion}，发现新版本 v{snap.LatestVersion}。\n点击「是」将后台下载校验并自动重启（已有录音、声纹与配置均会保留）。{notes}",
            $"发现新版本 v{snap.LatestVersion}",
            MessageBoxButtons.YesNo,
            MessageBoxIcon.Information);
        if (res == DialogResult.Yes)
        {
            try { _ = _updater.StartInstallAvailableUpdateAsync(); } catch { }
        }
    }

    private void UpdateTrayUi()
    {
        var snap = _recorder.CurrentSnapshot();
        var tm = _tmMonitor.CurrentState();
        var upd = _updater.CurrentSnapshot();

        _trayIcon.Icon = snap.IsRecording ? _recordingIcon : _normalIcon;

        string tip;
        if (snap.IsRecording)
        {
            var t = FormatMmSs(snap.ElapsedSec);
            tip = snap.IsPaused ? $"腾讯会议纪要助手 · 已暂停 {t}" : $"腾讯会议纪要助手 · 录音中 {t}";
        }
        else if (_processingPercent.HasValue)
        {
            tip = $"腾讯会议纪要助手 · {_processingLabel} ({_processingPercent}%)";
        }
        else if (tm == TencentMeetingState.InMeeting)
        {
            tip = "腾讯会议纪要助手 · 腾讯会议通话中";
        }
        else
        {
            tip = $"腾讯会议纪要助手 v{_updater.CurrentVersion}";
        }
        _trayIcon.Text = tip.Length > 63 ? tip[..63] : tip;

        _tmMenuItem.Text = tm switch
        {
            TencentMeetingState.InMeeting => "🟢 腾讯会议：通话中",
            TencentMeetingState.Standby => "腾讯会议：已打开（待机）",
            _ => "腾讯会议：未运行",
        };

        if (_processingPercent.HasValue)
        {
            _progressMenuItem.Text = $"⏳ {_processingLabel} ({_processingPercent}%)";
            _progressMenuItem.Visible = true;
        }
        else
        {
            _progressMenuItem.Visible = false;
        }

        _startMenuItem.Visible = !snap.IsRecording;
        _pauseMenuItem.Visible = snap.IsRecording;
        _stopMenuItem.Visible = snap.IsRecording;
        _pauseMenuItem.Text = snap.IsPaused ? "▶ 继续录音" : "⏸ 暂停录音";
        _autoRecordMenuItem.Checked = _tmMonitor.AutoRecordEnabled;

        _updateMenuItem.Text = upd.Phase switch
        {
            "available" => $"⬆️ 发现新版本 v{upd.LatestVersion}（立即更新）",
            "checking" => "🔄 正在检查更新...",
            "downloading" => $"⬇️ 正在下载更新 ({upd.DownloadProgress}%)...",
            "verifying" or "installing" => "⚙️ 正在校验并安装更新...",
            _ => "🔄 检查更新…",
        };
    }

    private void ReplyBridge(string id, bool ok, object? data, string? errorMsg = null)
    {
        if (!_isWebLoaded || _webView.CoreWebView2 == null) return;
        var envelope = new Dictionary<string, object?>
        {
            ["__kind"] = "bridge_response",
            ["id"] = id,
            ["ok"] = ok,
            ["data"] = data,
            ["errorMsg"] = errorMsg,
        };
        _webView.CoreWebView2.PostWebMessageAsJson(JsonSerializer.Serialize(envelope));
    }

    private void PushEvent(Dictionary<string, object?> evt)
    {
        if (!_isWebLoaded || _webView.CoreWebView2 == null) return;
        var envelope = new Dictionary<string, object?>
        {
            ["__kind"] = "native_event",
            ["event"] = evt,
        };
        _webView.CoreWebView2.PostWebMessageAsJson(JsonSerializer.Serialize(envelope));
    }

    private void PushRecorderState()
    {
        var snap = _recorder.CurrentSnapshot();
        PushEvent(new Dictionary<string, object?>
        {
            ["type"] = "recorder_state",
            ["isRecording"] = snap.IsRecording,
            ["isPaused"] = snap.IsPaused,
            ["sessionId"] = snap.SessionId,
            ["mode"] = snap.Mode,
            ["title"] = snap.Title,
            ["elapsedSec"] = snap.ElapsedSec,
            ["micLevel"] = snap.MicLevel,
            ["remoteLevel"] = snap.RemoteLevel,
        });
    }

    private void PushTencentMeetingStatus()
    {
        PushEvent(new Dictionary<string, object?>
        {
            ["type"] = "tencent_meeting_status",
            ["state"] = _tmMonitor.CurrentState().ToWireString(),
            ["autoRecord"] = _tmMonitor.AutoRecordEnabled,
        });
    }

    private void PushUpdateStatus()
    {
        var dict = _updater.CurrentSnapshot().ToDictionary();
        dict["type"] = "update_status";
        PushEvent(dict);
    }

    private void PushLocalEngineState(LocalEngineSnapshot snap)
    {
        var dict = snap.ToDictionary();
        dict["type"] = "local_engine_state";
        PushEvent(dict);
    }

    private void ShowMainWindow()
    {
        if (!Visible) Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    private void OnMainFormClosing(object? sender, FormClosingEventArgs e)
    {
        if (!_allowRealExit && e.CloseReason == CloseReason.UserClosing)
        {
            if (_recorder.CurrentSnapshot().IsRecording || _processingPercent.HasValue)
            {
                e.Cancel = true;
                Hide();
                _trayIcon.ShowBalloonTip(
                    2500,
                    "腾讯会议纪要助手仍在后台工作",
                    "正在录音或生成纪要，点击右下角托盘图标可随时恢复窗口。",
                    ToolTipIcon.Info);
                return;
            }
        }
        CleanupBeforeExit();
    }

    private void RequestCleanExit()
    {
        _allowRealExit = true;
        CleanupBeforeExit();
        Application.Exit();
    }

    private void CleanupBeforeExit()
    {
        _stateTimer.Stop();
        _tmMonitor.Stop();
        if (_recorder.CurrentSnapshot().IsRecording)
        {
            _recorder.Stop();
        }
        _localWeb.Stop();
        _backend.ShutdownEngineCleanly();
        _trayIcon.Visible = false;
        _trayIcon.Dispose();
    }

    private void RunOnUi(Action action)
    {
        if (IsDisposed) return;
        if (InvokeRequired)
        {
            try { BeginInvoke(action); } catch { }
        }
        else
        {
            action();
        }
    }

    private static string DefaultMeetingTitle()
    {
        var now = DateTime.Now;
        return $"{now.Month}月{now.Day}日 {now:HH:mm} 会议";
    }

    private static string FormatMmSs(double seconds)
    {
        var safe = Math.Max(0, (int)Math.Round(seconds));
        return $"{safe / 60:D2}:{safe % 60:D2}";
    }
}
