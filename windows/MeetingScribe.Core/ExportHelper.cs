using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;

namespace MeetingScribe.Core;

public static class ExportFileHelper
{
    private static readonly Regex ValidSessionIdRegex = new(@"^[A-Za-z0-9_-]{3,80}$", RegexOptions.Compiled);
    private static readonly HashSet<char> InvalidChars = BuildInvalidCharSet();
    private static readonly object RegistryLock = new();
    private static readonly LinkedList<string> RegisteredPaths = new();
    private const int MaxRegisteredPaths = 200;

    private static readonly Guid FolderIdDownloads = new("374DE290-123F-4565-9164-39C4925E467B");

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    private static extern int SHGetKnownFolderPath(
        [MarshalAs(UnmanagedType.LPStruct)] Guid rfid,
        uint dwFlags,
        IntPtr hToken,
        out IntPtr ppszPath);

    private static HashSet<char> BuildInvalidCharSet()
    {
        var set = new HashSet<char>(Path.GetInvalidFileNameChars());
        foreach (var ch in new[] { '<', '>', ':', '"', '/', '\\', '|', '?', '*' })
        {
            set.Add(ch);
        }
        return set;
    }

    public static string GetDefaultDownloadsDir()
    {
        if (OperatingSystem.IsWindows())
        {
            IntPtr ptr = IntPtr.Zero;
            try
            {
                if (SHGetKnownFolderPath(FolderIdDownloads, 0, IntPtr.Zero, out ptr) == 0 && ptr != IntPtr.Zero)
                {
                    var known = Marshal.PtrToStringUni(ptr);
                    if (!string.IsNullOrWhiteSpace(known))
                    {
                        return known;
                    }
                }
            }
            catch
            {
                // Fallback below
            }
            finally
            {
                if (ptr != IntPtr.Zero)
                {
                    Marshal.FreeCoTaskMem(ptr);
                }
            }
        }
        return Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
            "Downloads");
    }

    public static bool IsValidSessionId(string? sessionId)
    {
        return !string.IsNullOrWhiteSpace(sessionId) && ValidSessionIdRegex.IsMatch(sessionId);
    }

    public static string SanitizeFilename(string? raw, string fallback = "会议纪要.md")
    {
        var input = (raw ?? string.Empty).Replace('\\', '/');
        var parts = input.Split('/', StringSplitOptions.RemoveEmptyEntries);
        var last = parts.Length > 0 ? parts[^1] : string.Empty;

        var chars = new char[last.Length];
        for (var i = 0; i < last.Length; i++)
        {
            var c = last[i];
            chars[i] = (c < 0x20 || InvalidChars.Contains(c)) ? '_' : c;
        }

        var name = new string(chars).Trim().TrimStart('.').Trim();
        if (string.IsNullOrWhiteSpace(name) || name == "." || name == "..")
        {
            return fallback;
        }

        if (name.Length > 120)
        {
            var ext = Path.GetExtension(name);
            var stem = Path.GetFileNameWithoutExtension(name);
            var maxStem = Math.Max(16, 115 - ext.Length);
            if (stem.Length > maxStem)
            {
                stem = stem[..maxStem];
            }
            name = string.IsNullOrEmpty(ext) ? stem[..Math.Min(120, stem.Length)] : $"{stem}{ext}";
        }
        return name;
    }

    public static string AllocateUniquePath(string directory, string? filename)
    {
        Directory.CreateDirectory(directory);
        var canonDir = ResolveRealPath(directory);
        var safeName = SanitizeFilename(filename);
        var ext = Path.GetExtension(safeName);
        var stem = Path.GetFileNameWithoutExtension(safeName);

        var candidate = Path.GetFullPath(Path.Combine(canonDir, safeName));
        var counter = 1;
        while (File.Exists(candidate) && counter < 1000)
        {
            var nextName = string.IsNullOrEmpty(ext)
                ? $"{stem} ({counter})"
                : $"{stem} ({counter}){ext}";
            candidate = Path.GetFullPath(Path.Combine(canonDir, nextName));
            counter++;
        }
        if (File.Exists(candidate))
        {
            var ts = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            var nextName = string.IsNullOrEmpty(ext)
                ? $"{stem}_{ts}"
                : $"{stem}_{ts}{ext}";
            candidate = Path.GetFullPath(Path.Combine(canonDir, nextName));
        }

        var parent = Path.GetFullPath(Path.GetDirectoryName(candidate) ?? string.Empty);
        var cmp = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        if (!string.Equals(parent.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
                canonDir.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar), cmp))
        {
            throw new InvalidOperationException("非法导出文件名");
        }
        return candidate;
    }

    public static void RegisterExportedPath(string path)
    {
        var real = ResolveRealPath(path);
        var cmp = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        lock (RegistryLock)
        {
            var node = RegisteredPaths.First;
            while (node != null)
            {
                var next = node.Next;
                if (string.Equals(node.Value, real, cmp))
                {
                    RegisteredPaths.Remove(node);
                }
                node = next;
            }
            RegisteredPaths.AddLast(real);
            while (RegisteredPaths.Count > MaxRegisteredPaths)
            {
                RegisteredPaths.RemoveFirst();
            }
        }
    }

    public static void ClearRegisteredPathsForTesting()
    {
        lock (RegistryLock)
        {
            RegisteredPaths.Clear();
        }
    }

    /// <summary>
    /// Resolve canonical real path, following symlinks/reparse points so symlink escapes cannot bypass containment.
    /// </summary>
    public static string ResolveRealPath(string path)
    {
        var full = Path.GetFullPath(path);
        try
        {
            if (File.Exists(full))
            {
                var info = new FileInfo(full);
                var target = info.ResolveLinkTarget(returnFinalTarget: true);
                if (target != null)
                {
                    return Path.GetFullPath(target.FullName);
                }
            }
            else if (Directory.Exists(full))
            {
                var info = new DirectoryInfo(full);
                var target = info.ResolveLinkTarget(returnFinalTarget: true);
                if (target != null)
                {
                    return Path.GetFullPath(target.FullName);
                }
            }
        }
        catch
        {
            // Keep GetFullPath if link target cannot be inspected
        }
        return full;
    }

    public static string? ValidateRevealPath(string? rawPath, string? downloadsDir = null)
    {
        var trimmed = (rawPath ?? string.Empty).Trim();
        if (string.IsNullOrEmpty(trimmed) || trimmed.Contains('\0'))
        {
            return null;
        }
        var segments = trimmed.Replace('\\', '/').Split('/');
        foreach (var seg in segments)
        {
            if (seg == "..")
            {
                return null;
            }
        }

        string full;
        try
        {
            full = Path.GetFullPath(trimmed);
        }
        catch
        {
            return null;
        }

        if (!File.Exists(full))
        {
            return null;
        }

        var resolvedTarget = ResolveRealPath(full);
        var dlDir = ResolveRealPath(string.IsNullOrWhiteSpace(downloadsDir) ? GetDefaultDownloadsDir() : downloadsDir);
        var prefix = dlDir.EndsWith(Path.DirectorySeparatorChar)
            ? dlDir
            : dlDir + Path.DirectorySeparatorChar;
        var cmp = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;

        if (resolvedTarget.StartsWith(prefix, cmp))
        {
            return resolvedTarget;
        }

        lock (RegistryLock)
        {
            foreach (var item in RegisteredPaths)
            {
                if (string.Equals(item, resolvedTarget, cmp))
                {
                    return resolvedTarget;
                }
            }
        }
        return null;
    }

    public static string GetFolderDisplayName(string filePath, string? downloadsDir = null)
    {
        var parent = ResolveRealPath(Path.GetDirectoryName(filePath) ?? string.Empty);
        var dlDir = ResolveRealPath(string.IsNullOrWhiteSpace(downloadsDir) ? GetDefaultDownloadsDir() : downloadsDir);
        var cmp = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        if (string.Equals(
                parent.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
                dlDir.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
                cmp))
        {
            return "下载";
        }
        var leaf = Path.GetFileName(parent.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar));
        return string.IsNullOrWhiteSpace(leaf) ? "下载" : leaf;
    }
}
