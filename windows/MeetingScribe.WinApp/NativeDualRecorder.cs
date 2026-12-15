using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MeetingScribe.Core;
using NAudio.CoreAudioApi;
using NAudio.CoreAudioApi.Interfaces;
using NAudio.Wave;

namespace MeetingScribe.WinApp;

public sealed record RecorderStatusSnapshot(
    bool IsRecording,
    bool IsPaused,
    string? SessionId,
    string Mode,
    string Title,
    double ElapsedSec,
    float MicLevel,
    float RemoteLevel,
    bool AutoStarted,
    string ActiveMicName,
    string ActiveMicUid,
    bool ActiveMicIsVirtual,
    bool ActiveMicMuted);

public sealed record RecorderStopInfo(
    string SessionId,
    double DurationSec,
    string Title,
    string Mode);

/// <summary>
/// Pure-audio Windows WASAPI dual-track recorder:
/// - Track 1 (mic.wav): default microphone via WasapiCapture (auto-rebinds on headphone/Bluetooth switch)
/// - Track 2 (remote.wav): Windows system audio via WasapiLoopbackCapture (zero screen-share popup, works with headphones/AirPods/speakers)
/// </summary>
public sealed class NativeDualRecorder : IDisposable
{
    private readonly object _stateLock = new();
    private bool _isRecording;
    private bool _isPaused;
    private bool _autoStarted;
    private string? _sessionId;
    private string? _sessionDir;
    private string _mode = "dual";
    private string _title = "会议纪要";

    private DateTime _startUtc;
    private double _pausedAccumSec;
    private DateTime? _pauseStartUtc;

    private WasapiCapture? _micCapture;
    private WasapiLoopbackCapture? _loopbackCapture;
    private LinearResamplerTo16k? _micResampler;
    private LinearResamplerTo16k? _remoteResampler;
    private Wav16kTrackWriter? _micWriter;
    private Wav16kTrackWriter? _remoteWriter;
    private DualTrackAudioProcessor? _dualProcessor;

    private MMDeviceEnumerator? _deviceEnumerator;
    private AudioDeviceChangeNotifier? _deviceNotifier;
    private CancellationTokenSource? _micRestartCts;
    private CancellationTokenSource? _remoteRestartCts;

    private float _micLevel;
    private float _remoteLevel;
    private DateTime _lastMicUpdateUtc = DateTime.MinValue;
    private DateTime _lastRemoteUpdateUtc = DateTime.MinValue;
    private string _preferredMicUid = LoadPreferredMicUid();
    private string _activeMicName = string.Empty;
    private string _activeMicUid = string.Empty;
    private bool _activeMicIsVirtual;
    private bool _activeMicMuted;

    public string PreferredMicUid
    {
        get { lock (_stateLock) return _preferredMicUid; }
    }

    private static string LoadPreferredMicUid()
    {
        try
        {
            if (!File.Exists(AppPaths.PrefsPath)) return string.Empty;
            using var doc = JsonDocument.Parse(File.ReadAllText(AppPaths.PrefsPath));
            if (doc.RootElement.TryGetProperty("preferredMicUid", out var p) && p.ValueKind == JsonValueKind.String)
            {
                return (p.GetString() ?? string.Empty).Trim();
            }
        }
        catch { }
        return string.Empty;
    }

    private static void SavePreferredMicUid(string uid)
    {
        try
        {
            Directory.CreateDirectory(AppPaths.DataRoot);
            Dictionary<string, object?> dict = new();
            if (File.Exists(AppPaths.PrefsPath))
            {
                try { dict = JsonSerializer.Deserialize<Dictionary<string, object?>>(File.ReadAllText(AppPaths.PrefsPath)) ?? new(); }
                catch { }
            }
            if (string.IsNullOrWhiteSpace(uid)) dict.Remove("preferredMicUid");
            else dict["preferredMicUid"] = uid.Trim();
            File.WriteAllText(AppPaths.PrefsPath, JsonSerializer.Serialize(dict, new JsonSerializerOptions { WriteIndented = true }));
        }
        catch { }
    }

    private static bool IsVirtualMicName(string name)
    {
        var lower = name.ToLowerInvariant();
        return lower.Contains("vb-audio") || lower.Contains("voicemeeter") || lower.Contains("virtual") || lower.Contains("cable output") || lower.Contains("blackhole");
    }

    public Dictionary<string, object?> ListAudioInputsPayload()
    {
        var items = new List<Dictionary<string, object?>>();
        string defId = string.Empty;
        string activeName = string.Empty;
        string activeUid = string.Empty;
        bool activeVirtual = false;
        bool activeMuted = false;

        try
        {
            using var enumerator = new MMDeviceEnumerator();
            try
            {
                using var defDev = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Communications);
                defId = defDev.ID;
            }
            catch
            {
                try
                {
                    using var defDev = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Multimedia);
                    defId = defDev.ID;
                }
                catch { }
            }

            foreach (var dev in enumerator.EnumerateAudioEndPoints(DataFlow.Capture, DeviceState.Active))
            {
                using (dev)
                {
                    bool muted = false;
                    float vol = 1.0f;
                    try
                    {
                        muted = dev.AudioEndpointVolume.Mute;
                        vol = dev.AudioEndpointVolume.MasterVolumeLevelScalar;
                    }
                    catch { }
                    var name = dev.FriendlyName ?? dev.ID;
                    var isVirt = IsVirtualMicName(name);
                    var isDef = string.Equals(dev.ID, defId, StringComparison.OrdinalIgnoreCase);
                    items.Add(new Dictionary<string, object?>
                    {
                        ["uid"] = dev.ID,
                        ["name"] = name,
                        ["isDefault"] = isDef,
                        ["isVirtual"] = isVirt,
                        ["isMuted"] = muted,
                        ["inputVolume"] = vol,
                        ["sampleRate"] = 48000,
                    });
                }
            }
        }
        catch { }

        string selected;
        lock (_stateLock)
        {
            selected = _preferredMicUid;
            activeName = _activeMicName;
            activeUid = _activeMicUid;
            activeVirtual = _activeMicIsVirtual;
            activeMuted = _activeMicMuted;
        }

        if (string.IsNullOrEmpty(activeName) && items.Count > 0)
        {
            var picked = (!string.IsNullOrEmpty(selected)
                ? items.Find(i => string.Equals(i["uid"] as string, selected, StringComparison.OrdinalIgnoreCase))
                : null)
                ?? items.Find(i => (i["isDefault"] as bool?) == true)
                ?? items[0];
            activeName = picked["name"] as string ?? string.Empty;
            activeUid = picked["uid"] as string ?? string.Empty;
            activeVirtual = (picked["isVirtual"] as bool?) == true;
            activeMuted = (picked["isMuted"] as bool?) == true;
        }

        return new Dictionary<string, object?>
        {
            ["devices"] = items,
            ["selectedUid"] = selected,
            ["activeUid"] = activeUid,
            ["activeName"] = activeName,
            ["activeIsVirtual"] = activeVirtual,
            ["activeMuted"] = activeMuted,
        };
    }

    public Dictionary<string, object?> SetPreferredMicDevice(string uid)
    {
        var clean = (uid ?? string.Empty).Trim();
        bool needHotSwitch;
        lock (_stateLock)
        {
            _preferredMicUid = clean;
            needHotSwitch = _isRecording && (_mode == "dual" || _mode == "mic_only");
        }
        SavePreferredMicUid(clean);

        if (needHotSwitch)
        {
            WasapiCapture? oldCap;
            DualTrackAudioProcessor? proc;
            lock (_stateLock)
            {
                oldCap = _micCapture;
                _micCapture = null;
                proc = _dualProcessor;
            }
            proc?.ResetForDeviceSwitch();
            SafeStopCapture(oldCap);
            var (newCap, newRes) = CreateAndStartMicCapture();
            lock (_stateLock)
            {
                if (_isRecording)
                {
                    _micCapture = newCap;
                    _micResampler = newRes;
                }
                else
                {
                    SafeStopCapture(newCap);
                }
            }
        }
        else
        {
            lock (_stateLock)
            {
                _activeMicName = string.Empty;
                _activeMicUid = string.Empty;
            }
        }
        return ListAudioInputsPayload();
    }

    public RecorderStatusSnapshot CurrentSnapshot()
    {
        lock (_stateLock)
        {
            var now = DateTime.UtcNow;
            var mLv = (!_isRecording || _isPaused || (now - _lastMicUpdateUtc).TotalSeconds > 0.28) ? 0f : _micLevel;
            var rLv = (!_isRecording || _isPaused || (now - _lastRemoteUpdateUtc).TotalSeconds > 0.28) ? 0f : _remoteLevel;
            return new RecorderStatusSnapshot(
                IsRecording: _isRecording,
                IsPaused: _isPaused,
                SessionId: _sessionId,
                Mode: _mode,
                Title: _title,
                ElapsedSec: ActiveElapsedLocked(now),
                MicLevel: mLv,
                RemoteLevel: rLv,
                AutoStarted: _autoStarted,
                ActiveMicName: _activeMicName,
                ActiveMicUid: _activeMicUid,
                ActiveMicIsVirtual: _activeMicIsVirtual,
                ActiveMicMuted: _activeMicMuted);
        }
    }

    private double ActiveElapsedLocked(DateTime nowUtc)
    {
        if (!_isRecording) return 0;
        var effectiveEnd = _pauseStartUtc ?? nowUtc;
        return Math.Max(0.0, (effectiveEnd - _startUtc).TotalSeconds - _pausedAccumSec);
    }

    public string Start(string mode, string title, bool autoStarted = false)
    {
        if (mode != "dual" && mode != "system_only" && mode != "mic_only")
        {
            throw new InvalidOperationException($"不支持的采集模式: {mode}");
        }

        lock (_stateLock)
        {
            if (_isRecording && !string.IsNullOrEmpty(_sessionId))
            {
                return _sessionId;
            }
        }

        var needsMic = mode == "dual" || mode == "mic_only";
        var needsSystem = mode == "dual" || mode == "system_only";

        var sid = MakeSessionId();
        var dir = Path.Combine(AppPaths.RecordingsDir, sid);
        Directory.CreateDirectory(dir);

        Wav16kTrackWriter? mWriter = null;
        Wav16kTrackWriter? rWriter = null;
        WasapiCapture? mCap = null;
        WasapiLoopbackCapture? sCap = null;
        LinearResamplerTo16k? mRes = null;
        LinearResamplerTo16k? rRes = null;
        var proc = new DualTrackAudioProcessor(dualMode: mode == "dual");
        lock (_stateLock)
        {
            _dualProcessor = proc;
        }

        try
        {
            if (needsMic)
            {
                mWriter = new Wav16kTrackWriter(Path.Combine(dir, "mic.wav"));
                (mCap, mRes) = CreateAndStartMicCapture();
            }

            if (needsSystem)
            {
                rWriter = new Wav16kTrackWriter(Path.Combine(dir, "remote.wav"));
                (sCap, rRes) = CreateAndStartLoopbackCapture();
            }

            lock (_stateLock)
            {
                _isRecording = true;
                _isPaused = false;
                _autoStarted = autoStarted;
                _sessionId = sid;
                _sessionDir = dir;
                _mode = mode;
                _title = string.IsNullOrWhiteSpace(title) ? "会议纪要" : title;
                _startUtc = DateTime.UtcNow;
                _pausedAccumSec = 0;
                _pauseStartUtc = null;
                _micCapture = mCap;
                _loopbackCapture = sCap;
                _micResampler = mRes;
                _remoteResampler = rRes;
                _micWriter = mWriter;
                _remoteWriter = rWriter;
                _micLevel = 0;
                _remoteLevel = 0;
            }

            InstallDeviceChangeWatcher();
            return sid;
        }
        catch (Exception ex)
        {
            SafeStopCapture(mCap);
            SafeStopCapture(sCap);
            mWriter?.Dispose();
            rWriter?.Dispose();
            throw new InvalidOperationException($"无法启动 Windows 原生双轨录音：{ex.Message}", ex);
        }
    }

    private (WasapiCapture Capture, LinearResamplerTo16k Resampler) CreateAndStartMicCapture()
    {
        using var enumerator = new MMDeviceEnumerator();
        MMDevice? device = null;
        var pref = PreferredMicUid;
        if (!string.IsNullOrEmpty(pref))
        {
            try
            {
                var cand = enumerator.GetDevice(pref);
                if (cand != null && cand.State == DeviceState.Active)
                {
                    device = cand;
                }
            }
            catch { }
        }
        if (device == null)
        {
            try
            {
                device = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Communications);
            }
            catch
            {
                device = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Multimedia);
            }
        }

        bool isMuted = false;
        try { isMuted = device.AudioEndpointVolume.Mute; } catch { }
        var devName = device.FriendlyName ?? device.ID;
        lock (_stateLock)
        {
            _activeMicName = devName;
            _activeMicUid = device.ID;
            _activeMicIsVirtual = IsVirtualMicName(devName);
            _activeMicMuted = isMuted;
        }

        var capture = new WasapiCapture(device);
        var fmt = capture.WaveFormat;
        var resampler = new LinearResamplerTo16k(fmt.SampleRate);
        capture.DataAvailable += (_, e) =>
        {
            if (e.BytesRecorded <= 0) return;
            var mono = ExtractMonoFloat(e.Buffer, e.BytesRecorded, fmt);
            if (mono.Length == 0) return;
            var (pcm, level) = resampler.Process(mono);
            HandleTrackSamples("mic", pcm, level);
        };
        capture.RecordingStopped += (_, e) =>
        {
            if (e.Exception != null)
            {
                ScheduleMicRestart();
            }
        };
        capture.StartRecording();
        return (capture, resampler);
    }

    private (WasapiLoopbackCapture Capture, LinearResamplerTo16k Resampler) CreateAndStartLoopbackCapture()
    {
        using var enumerator = new MMDeviceEnumerator();
        MMDevice device;
        try
        {
            device = enumerator.GetDefaultAudioEndpoint(DataFlow.Render, Role.Multimedia);
        }
        catch
        {
            device = enumerator.GetDefaultAudioEndpoint(DataFlow.Render, Role.Communications);
        }

        var capture = new WasapiLoopbackCapture(device);
        var fmt = capture.WaveFormat;
        var resampler = new LinearResamplerTo16k(fmt.SampleRate);
        capture.DataAvailable += (_, e) =>
        {
            if (e.BytesRecorded <= 0) return;
            var mono = ExtractMonoFloat(e.Buffer, e.BytesRecorded, fmt);
            if (mono.Length == 0) return;
            var (pcm, level) = resampler.Process(mono);
            HandleTrackSamples("remote", pcm, level);
        };
        capture.RecordingStopped += (_, e) =>
        {
            if (e.Exception != null)
            {
                ScheduleRemoteRestart();
            }
        };
        capture.StartRecording();
        return (capture, resampler);
    }

    private void InstallDeviceChangeWatcher()
    {
        RemoveDeviceChangeWatcher();
        try
        {
            _deviceEnumerator = new MMDeviceEnumerator();
            _deviceNotifier = new AudioDeviceChangeNotifier(
                onDefaultCaptureChanged: ScheduleMicRestart,
                onDefaultRenderChanged: ScheduleRemoteRestart);
            _deviceEnumerator.RegisterEndpointNotificationCallback(_deviceNotifier);
        }
        catch
        {
            // Non-fatal if notification registration is unavailable
        }
    }

    private void RemoveDeviceChangeWatcher()
    {
        try
        {
            if (_deviceEnumerator != null && _deviceNotifier != null)
            {
                _deviceEnumerator.UnregisterEndpointNotificationCallback(_deviceNotifier);
            }
        }
        catch { }
        try { _deviceEnumerator?.Dispose(); } catch { }
        _deviceEnumerator = null;
        _deviceNotifier = null;
    }

    private void ScheduleMicRestart()
    {
        bool shouldRestart;
        lock (_stateLock)
        {
            shouldRestart = _isRecording && (_mode == "dual" || _mode == "mic_only");
        }
        if (!shouldRestart) return;

        _micRestartCts?.Cancel();
        var cts = new CancellationTokenSource();
        _micRestartCts = cts;
        Task.Run(async () =>
        {
            try
            {
                await Task.Delay(350, cts.Token).ConfigureAwait(false);
                WasapiCapture? oldCap;
                lock (_stateLock)
                {
                    if (!_isRecording || (_mode != "dual" && _mode != "mic_only")) return;
                    oldCap = _micCapture;
                    _micCapture = null;
                }
                SafeStopCapture(oldCap);
                var (newCap, newRes) = CreateAndStartMicCapture();
                lock (_stateLock)
                {
                    if (!_isRecording)
                    {
                        SafeStopCapture(newCap);
                        return;
                    }
                    _micCapture = newCap;
                    _micResampler = newRes;
                }
            }
            catch { }
        }, cts.Token);
    }

    private void ScheduleRemoteRestart()
    {
        bool shouldRestart;
        lock (_stateLock)
        {
            shouldRestart = _isRecording && (_mode == "dual" || _mode == "system_only");
        }
        if (!shouldRestart) return;

        _remoteRestartCts?.Cancel();
        var cts = new CancellationTokenSource();
        _remoteRestartCts = cts;
        Task.Run(async () =>
        {
            try
            {
                await Task.Delay(350, cts.Token).ConfigureAwait(false);
                WasapiLoopbackCapture? oldCap;
                lock (_stateLock)
                {
                    if (!_isRecording || (_mode != "dual" && _mode != "system_only")) return;
                    oldCap = _loopbackCapture;
                    _loopbackCapture = null;
                }
                SafeStopCapture(oldCap);
                var (newCap, newRes) = CreateAndStartLoopbackCapture();
                lock (_stateLock)
                {
                    if (!_isRecording)
                    {
                        SafeStopCapture(newCap);
                        return;
                    }
                    _loopbackCapture = newCap;
                    _remoteResampler = newRes;
                }
            }
            catch { }
        }, cts.Token);
    }

    public void Pause()
    {
        lock (_stateLock)
        {
            if (!_isRecording || _isPaused) return;
            _isPaused = true;
            _pauseStartUtc = DateTime.UtcNow;
            _micLevel = 0;
            _remoteLevel = 0;
        }
    }

    public void Resume()
    {
        lock (_stateLock)
        {
            if (!_isRecording || !_isPaused) return;
            if (_pauseStartUtc.HasValue)
            {
                _pausedAccumSec += (DateTime.UtcNow - _pauseStartUtc.Value).TotalSeconds;
            }
            _pauseStartUtc = null;
            _isPaused = false;
        }
    }

    public RecorderStopInfo? Stop()
    {
        double elapsed;
        string sid;
        string dir;
        string recTitle;
        string recMode;
        WasapiCapture? mCap;
        WasapiLoopbackCapture? sCap;
        Wav16kTrackWriter? mW;
        Wav16kTrackWriter? rW;

        lock (_stateLock)
        {
            if (!_isRecording || string.IsNullOrEmpty(_sessionId) || string.IsNullOrEmpty(_sessionDir))
            {
                return null;
            }
            elapsed = ActiveElapsedLocked(DateTime.UtcNow);
            sid = _sessionId;
            dir = _sessionDir;
            recTitle = _title;
            recMode = _mode;
            mCap = _micCapture;
            sCap = _loopbackCapture;
            mW = _micWriter;
            rW = _remoteWriter;

            _isRecording = false;
            _isPaused = false;
            _autoStarted = false;
            _sessionId = null;
            _sessionDir = null;
            _micCapture = null;
            _loopbackCapture = null;
            _micResampler = null;
            _remoteResampler = null;
            _micWriter = null;
            _remoteWriter = null;
            _dualProcessor = null;
            _micLevel = 0;
            _remoteLevel = 0;
            _pauseStartUtc = null;
            _pausedAccumSec = 0;
        }

        _micRestartCts?.Cancel();
        _remoteRestartCts?.Cancel();
        RemoveDeviceChangeWatcher();

        SafeStopCapture(mCap);
        SafeStopCapture(sCap);

        mW?.FinalizeTrack(totalElapsedSec: elapsed);
        rW?.FinalizeTrack(totalElapsedSec: elapsed);

        var mixedPath = Path.Combine(dir, "mixed.wav");
        try
        {
            DualWavMixer.MixDualWavsToMixed(mW?.FilePath, rW?.FilePath, mixedPath);
        }
        catch { }

        return new RecorderStopInfo(
            SessionId: sid,
            DurationSec: Math.Round(elapsed, 1),
            Title: recTitle,
            Mode: recMode);
    }

    private void HandleTrackSamples(string source, short[] pcm, float level)
    {
        bool active;
        double elapsed;
        Wav16kTrackWriter? writer;
        DualTrackAudioProcessor? proc;

        lock (_stateLock)
        {
            active = _isRecording && !_isPaused;
            elapsed = ActiveElapsedLocked(DateTime.UtcNow);
            writer = source == "mic" ? _micWriter : _remoteWriter;
            proc = _dualProcessor;
        }

        if (!active) return;

        var samplesToWrite = pcm;
        var meterLevel = level;
        if (source == "remote")
        {
            proc?.PushRemote(pcm);
        }
        else if (proc != null && pcm.Length > 0)
        {
            var processed = proc.ProcessMic(pcm);
            samplesToWrite = processed.Pcm;
            meterLevel = processed.Level;
        }

        lock (_stateLock)
        {
            if (_isRecording && !_isPaused)
            {
                if (source == "mic")
                {
                    _micLevel = meterLevel;
                    _lastMicUpdateUtc = DateTime.UtcNow;
                }
                else
                {
                    _remoteLevel = meterLevel;
                    _lastRemoteUpdateUtc = DateTime.UtcNow;
                }
            }
        }

        if (writer == null || samplesToWrite.Length == 0) return;
        writer.Append(samplesToWrite, activeElapsedSec: elapsed);
    }

    private static float[] ExtractMonoFloat(byte[] buffer, int bytesRecorded, WaveFormat fmt)
    {
        var channels = Math.Max(1, fmt.Channels);
        var bits = fmt.BitsPerSample;
        var bytesPerSample = Math.Max(1, bits / 8);
        var frameSize = bytesPerSample * channels;
        var frameCount = bytesRecorded / frameSize;
        if (frameCount <= 0) return Array.Empty<float>();

        var mono = new float[frameCount];
        var invCh = 1.0f / channels;
        var isFloat = fmt.Encoding == WaveFormatEncoding.IeeeFloat ||
                      (fmt is WaveFormatExtensible ext && ext.SubFormat == NAudio.MediaFoundation.AudioSubtypes.MFAudioFormat_Float);

        if (isFloat && bits == 32)
        {
            for (var f = 0; f < frameCount; f++)
            {
                float sum = 0;
                var baseOff = f * frameSize;
                for (var c = 0; c < channels; c++)
                {
                    sum += BitConverter.ToSingle(buffer, baseOff + c * 4);
                }
                mono[f] = sum * invCh;
            }
        }
        else if (bits == 16)
        {
            for (var f = 0; f < frameCount; f++)
            {
                float sum = 0;
                var baseOff = f * frameSize;
                for (var c = 0; c < channels; c++)
                {
                    sum += BinaryPrimitives.ReadInt16LittleEndian(buffer.AsSpan(baseOff + c * 2, 2)) / 32768.0f;
                }
                mono[f] = sum * invCh;
            }
        }
        else if (bits == 24)
        {
            for (var f = 0; f < frameCount; f++)
            {
                float sum = 0;
                var baseOff = f * frameSize;
                for (var c = 0; c < channels; c++)
                {
                    var o = baseOff + c * 3;
                    int sample = (buffer[o] << 8) | (buffer[o + 1] << 16) | (buffer[o + 2] << 24);
                    sum += sample / 2147483648.0f;
                }
                mono[f] = sum * invCh;
            }
        }
        else if (bits == 32)
        {
            for (var f = 0; f < frameCount; f++)
            {
                float sum = 0;
                var baseOff = f * frameSize;
                for (var c = 0; c < channels; c++)
                {
                    sum += BinaryPrimitives.ReadInt32LittleEndian(buffer.AsSpan(baseOff + c * 4, 4)) / 2147483648.0f;
                }
                mono[f] = sum * invCh;
            }
        }

        return mono;
    }

    private static void SafeStopCapture(IWaveIn? capture)
    {
        if (capture == null) return;
        try { capture.StopRecording(); } catch { }
        try { capture.Dispose(); } catch { }
    }

    private static string MakeSessionId()
    {
        var ts = DateTime.Now.ToString("yyyyMMdd_HHmmss");
        var rand = Guid.NewGuid().ToString("N")[..6].ToLowerInvariant();
        return $"rec_{ts}_{rand}";
    }

    public void Dispose()
    {
        Stop();
    }

    private sealed class AudioDeviceChangeNotifier : IMMNotificationClient
    {
        private readonly Action _onCapture;
        private readonly Action _onRender;

        public AudioDeviceChangeNotifier(Action onDefaultCaptureChanged, Action onDefaultRenderChanged)
        {
            _onCapture = onDefaultCaptureChanged;
            _onRender = onDefaultRenderChanged;
        }

        public void OnDefaultDeviceChanged(DataFlow flow, Role role, string defaultDeviceId)
        {
            if (flow == DataFlow.Capture) _onCapture();
            else if (flow == DataFlow.Render) _onRender();
        }

        public void OnDeviceAdded(string pwstrDeviceId) { }
        public void OnDeviceRemoved(string deviceId) { }
        public void OnDeviceStateChanged(string deviceId, DeviceState newState) { }
        public void OnPropertyValueChanged(string pwstrDeviceId, PropertyKey key) { }
    }
}
