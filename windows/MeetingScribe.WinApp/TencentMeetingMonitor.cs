using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MeetingScribe.Core;
using NAudio.CoreAudioApi;
using NAudio.CoreAudioApi.Interfaces;

namespace MeetingScribe.WinApp;

public sealed class TencentMeetingMonitor : IDisposable
{
    private readonly object _lock = new();
    private CancellationTokenSource? _cts;
    private TencentMeetingState _lastState = TencentMeetingState.NotRunning;
    private bool _autoRecordEnabled;
    private bool _didAutoTriggerThisCall;
    private int _notInMeetingStreak;

    public bool AutoRecordEnabled
    {
        get
        {
            lock (_lock) return _autoRecordEnabled;
        }
        set
        {
            lock (_lock) _autoRecordEnabled = value;
            SavePref(value);
        }
    }

    public Func<bool> IsRecordingProvider { get; set; } = () => false;
    public Func<bool> IsAutoStartedRecordingProvider { get; set; } = () => false;
    public Action<TencentMeetingState>? OnStateChange { get; set; }
    public Action? OnAutoStartRequested { get; set; }
    public Action? OnAutoStopRequested { get; set; }

    public TencentMeetingMonitor()
    {
        _autoRecordEnabled = LoadPref();
    }

    public TencentMeetingState CurrentState()
    {
        lock (_lock) return _lastState;
    }

    public void Start()
    {
        Stop();
        var cts = new CancellationTokenSource();
        _cts = cts;
        Task.Run(() => PollLoopAsync(cts.Token), cts.Token);
    }

    public void Stop()
    {
        try { _cts?.Cancel(); } catch { }
        _cts?.Dispose();
        _cts = null;
    }

    private async Task PollLoopAsync(CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            var state = ProbeCurrentState();
            HandleProbedState(state);
            var delayMs = state == TencentMeetingState.NotRunning ? 6000 : 4000;
            try
            {
                await Task.Delay(delayMs, ct).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                break;
            }
        }
    }

    private void HandleProbedState(TencentMeetingState state)
    {
        bool changed;
        bool shouldAutoStart = false;
        bool shouldAutoStop = false;

        lock (_lock)
        {
            changed = state != _lastState;
            _lastState = state;

            if (state == TencentMeetingState.InMeeting)
            {
                _notInMeetingStreak = 0;
                if (_autoRecordEnabled && !_didAutoTriggerThisCall && !IsRecordingProvider())
                {
                    _didAutoTriggerThisCall = true;
                    shouldAutoStart = true;
                }
            }
            else if (_didAutoTriggerThisCall)
            {
                if (state == TencentMeetingState.NotRunning)
                {
                    _didAutoTriggerThisCall = false;
                    _notInMeetingStreak = 0;
                    if (IsAutoStartedRecordingProvider())
                    {
                        shouldAutoStop = true;
                    }
                }
                else
                {
                    _notInMeetingStreak += 1;
                    if (_notInMeetingStreak >= 2)
                    {
                        _didAutoTriggerThisCall = false;
                        _notInMeetingStreak = 0;
                        if (IsAutoStartedRecordingProvider())
                        {
                            shouldAutoStop = true;
                        }
                    }
                }
            }
        }

        if (changed) OnStateChange?.Invoke(state);
        if (shouldAutoStart) OnAutoStartRequested?.Invoke();
        if (shouldAutoStop) OnAutoStopRequested?.Invoke();
    }

    public static TencentMeetingState ProbeCurrentState()
    {
        var ownPid = Environment.ProcessId;
        var tmPids = new HashSet<int>();
        try
        {
            foreach (var proc in Process.GetProcesses())
            {
                try
                {
                    var pid = proc.Id;
                    if (pid == ownPid) continue;
                    string? title = null;
                    try { title = proc.MainWindowTitle; } catch { }
                    if (TencentMeetingIdentity.IsTencentMeetingProcess(
                            processName: proc.ProcessName,
                            mainWindowTitle: title,
                            processId: pid,
                            ownProcessId: ownPid))
                    {
                        tmPids.Add(pid);
                    }
                }
                catch { }
                finally
                {
                    proc.Dispose();
                }
            }
        }
        catch
        {
            return TencentMeetingState.NotRunning;
        }

        if (tmPids.Count == 0)
        {
            return TencentMeetingState.NotRunning;
        }

        return IsAnyPidAudioActive(tmPids)
            ? TencentMeetingState.InMeeting
            : TencentMeetingState.Standby;
    }

    private static bool IsAnyPidAudioActive(HashSet<int> targetPids)
    {
        try
        {
            using var enumerator = new MMDeviceEnumerator();
            foreach (var flow in new[] { DataFlow.Render, DataFlow.Capture })
            {
                foreach (var role in new[] { Role.Communications, Role.Multimedia })
                {
                    MMDevice? device = null;
                    try
                    {
                        device = enumerator.GetDefaultAudioEndpoint(flow, role);
                        var sessions = device.AudioSessionManager.Sessions;
                        for (var i = 0; i < sessions.Count; i++)
                        {
                            var session = sessions[i];
                            try
                            {
                                var pid = (int)session.GetProcessID;
                                if (targetPids.Contains(pid) && session.State == AudioSessionState.AudioSessionStateActive)
                                {
                                    return true;
                                }
                            }
                            catch { }
                        }
                    }
                    catch { }
                    finally
                    {
                        device?.Dispose();
                    }
                }
            }
        }
        catch { }
        return false;
    }

    private static bool LoadPref()
    {
        try
        {
            if (!File.Exists(AppPaths.PrefsPath)) return false;
            using var doc = JsonDocument.Parse(File.ReadAllText(AppPaths.PrefsPath));
            if (doc.RootElement.TryGetProperty("autoRecordEnabled", out var prop) && prop.ValueKind == JsonValueKind.True)
            {
                return true;
            }
        }
        catch { }
        return false;
    }

    private static void SavePref(bool enabled)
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
            dict["autoRecordEnabled"] = enabled;
            File.WriteAllText(AppPaths.PrefsPath, JsonSerializer.Serialize(dict, new JsonSerializerOptions { WriteIndented = true }));
        }
        catch { }
    }

    public void Dispose()
    {
        Stop();
    }
}
