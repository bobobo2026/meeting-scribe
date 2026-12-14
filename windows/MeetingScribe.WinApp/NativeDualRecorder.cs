using System;
using System.Buffers.Binary;
using System.IO;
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
    bool AutoStarted);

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

    private MMDeviceEnumerator? _deviceEnumerator;
    private AudioDeviceChangeNotifier? _deviceNotifier;
    private CancellationTokenSource? _micRestartCts;
    private CancellationTokenSource? _remoteRestartCts;

    private float _micLevel;
    private float _remoteLevel;
    private DateTime _lastMicUpdateUtc = DateTime.MinValue;
    private DateTime _lastRemoteUpdateUtc = DateTime.MinValue;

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
                AutoStarted: _autoStarted);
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
        MMDevice device;
        try
        {
            device = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Communications);
        }
        catch
        {
            device = enumerator.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Multimedia);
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

        lock (_stateLock)
        {
            active = _isRecording && !_isPaused;
            elapsed = ActiveElapsedLocked(DateTime.UtcNow);
            writer = source == "mic" ? _micWriter : _remoteWriter;
            if (active)
            {
                if (source == "mic")
                {
                    _micLevel = level;
                    _lastMicUpdateUtc = DateTime.UtcNow;
                }
                else
                {
                    _remoteLevel = level;
                    _lastRemoteUpdateUtc = DateTime.UtcNow;
                }
            }
        }

        if (!active || writer == null || pcm.Length == 0) return;
        writer.Append(pcm, activeElapsedSec: elapsed);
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
