using System;
using System.Collections.Generic;
using System.IO;
using System.Security.Cryptography;
using System.Text.Json.Serialization;

namespace MeetingScribe.Core;

public sealed class UpdateManifest
{
    [JsonPropertyName("version")]
    public string Version { get; set; } = string.Empty;

    [JsonPropertyName("build")]
    public int? Build { get; set; }

    [JsonPropertyName("pubDate")]
    public string? PubDate { get; set; }

    [JsonPropertyName("minWindows")]
    public string? MinWindows { get; set; }

    [JsonPropertyName("notes")]
    public string? Notes { get; set; }

    [JsonPropertyName("downloadUrl")]
    public string DownloadUrl { get; set; } = string.Empty;

    [JsonPropertyName("mirrorUrls")]
    public List<string>? MirrorUrls { get; set; }

    [JsonPropertyName("sha256")]
    public string? Sha256 { get; set; }

    [JsonPropertyName("sizeBytes")]
    public long? SizeBytes { get; set; }
}

public static class UpdateLogic
{
    public static int[] ParseVersionTuple(string? raw)
    {
        var trimmed = (raw ?? string.Empty).Trim();
        if (trimmed.StartsWith("v", StringComparison.OrdinalIgnoreCase))
        {
            trimmed = trimmed[1..];
        }
        var dashIdx = trimmed.IndexOf('-');
        if (dashIdx >= 0)
        {
            trimmed = trimmed[..dashIdx];
        }
        var parts = trimmed.Split('.', StringSplitOptions.RemoveEmptyEntries);
        if (parts.Length == 0) return new[] { 0 };
        var result = new int[parts.Length];
        for (var i = 0; i < parts.Length; i++)
        {
            result[i] = int.TryParse(parts[i], out var val) ? val : 0;
        }
        return result;
    }

    public static bool IsNewer(string remoteVersion, int remoteBuild, string currentVersion, int currentBuild)
    {
        var r = ParseVersionTuple(remoteVersion);
        var c = ParseVersionTuple(currentVersion);
        var maxLen = Math.Max(r.Length, c.Length);
        for (var i = 0; i < maxLen; i++)
        {
            var rv = i < r.Length ? r[i] : 0;
            var cv = i < c.Length ? c[i] : 0;
            if (rv != cv)
            {
                return rv > cv;
            }
        }
        return remoteBuild > 0 && remoteBuild > currentBuild;
    }

    public static string Sha256Hex(string filePath)
    {
        using var fs = File.OpenRead(filePath);
        using var sha = SHA256.Create();
        var hash = sha.ComputeHash(fs);
        return Convert.ToHexString(hash).ToLowerInvariant();
    }
}
