using System;
using System.IO;

namespace MeetingScribe.Core;

public static class AppPaths
{
    public static string DataRoot
    {
        get
        {
            var envDir = Environment.GetEnvironmentVariable("MEETING_SCRIBE_DATA_DIR");
            if (!string.IsNullOrWhiteSpace(envDir))
            {
                return envDir.Trim();
            }

            if (OperatingSystem.IsWindows())
            {
                var localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
                if (string.IsNullOrWhiteSpace(localApp))
                {
                    localApp = Path.Combine(
                        Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                        "AppData",
                        "Local");
                }
                return Path.Combine(localApp, "MeetingScribe");
            }

            if (OperatingSystem.IsMacOS())
            {
                return Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                    "Library",
                    "Application Support",
                    "MeetingScribe");
            }

            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".local",
                "share",
                "MeetingScribe");
        }
    }

    public static string RecordingsDir => Path.Combine(DataRoot, "recordings");
    public static string RuntimeDir => Path.Combine(DataRoot, "runtime");
    public static string WebCacheDir => Path.Combine(DataRoot, "web-cache");
    public static string WebView2UserDataDir => Path.Combine(DataRoot, "webview2");
    public static string LogsDir => Path.Combine(DataRoot, "logs");
    public static string TempDir => Path.Combine(DataRoot, "tmp");
    public static string PrefsPath => Path.Combine(DataRoot, "win_prefs.json");
}
