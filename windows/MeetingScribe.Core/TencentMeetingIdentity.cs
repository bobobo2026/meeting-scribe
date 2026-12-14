using System;
using System.Collections.Generic;
using System.IO;

namespace MeetingScribe.Core;

public enum TencentMeetingState
{
    NotRunning,
    Standby,
    InMeeting
}

public static class TencentMeetingStateExtensions
{
    public static string ToWireString(this TencentMeetingState state) => state switch
    {
        TencentMeetingState.Standby => "standby",
        TencentMeetingState.InMeeting => "in_meeting",
        _ => "not_running",
    };
}

public static class TencentMeetingIdentity
{
    private static readonly HashSet<string> ExactProcessNames = new(StringComparer.OrdinalIgnoreCase)
    {
        "wemeetapp",
        "wemeet",
        "tencentmeeting",
        "voovmeeting",
        "wemeet_app",
        "wemeetservice",
    };

    /// <summary>
    /// Strictly matches official Tencent Meeting / VooV Meeting Windows processes while
    /// explicitly excluding our own MeetingScribe app ("腾讯会议纪要助手") to avoid
    /// audio playback inside the app ever triggering auto-record.
    /// </summary>
    public static bool IsTencentMeetingProcess(
        string? processName,
        string? executablePath = null,
        string? mainWindowTitle = null,
        int? processId = null,
        int? ownProcessId = null)
    {
        if (processId.HasValue && ownProcessId.HasValue && processId.Value == ownProcessId.Value)
        {
            return false;
        }

        var proc = (processName ?? string.Empty).Trim();
        if (proc.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
        {
            proc = proc[..^4];
        }
        var lowerProc = proc.ToLowerInvariant();
        var lowerPath = (executablePath ?? string.Empty).Trim().ToLowerInvariant();
        var lowerTitle = (mainWindowTitle ?? string.Empty).Trim().ToLowerInvariant();

        // Never match our own app or helper processes
        if (lowerProc.Contains("meetingscribe") ||
            lowerProc.Contains("纪要助手") ||
            lowerPath.Contains("meetingscribe") ||
            lowerPath.Contains("纪要助手") ||
            lowerTitle.Contains("纪要助手") ||
            lowerTitle.Contains("meetingscribe"))
        {
            return false;
        }

        if (ExactProcessNames.Contains(lowerProc))
        {
            return true;
        }

        if (lowerProc.StartsWith("wemeet", StringComparison.OrdinalIgnoreCase) &&
            !lowerProc.Contains("crash") &&
            !lowerProc.Contains("update"))
        {
            return true;
        }

        if (!string.IsNullOrEmpty(lowerPath))
        {
            var fileName = Path.GetFileNameWithoutExtension(lowerPath);
            if (ExactProcessNames.Contains(fileName))
            {
                return true;
            }
        }

        return lowerTitle == "腾讯会议" || lowerTitle == "tencent meeting" || lowerTitle == "voov meeting";
    }
}
