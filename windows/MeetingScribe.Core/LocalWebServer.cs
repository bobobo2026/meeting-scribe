using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace MeetingScribe.Core;

/// <summary>
/// Ultra-lightweight localhost HTTP static server (127.0.0.1:8766) using pure TcpListener
/// (requires zero Windows HttpListener URLACL or Administrator privileges) with automatic
/// cloud UI hot-sync into %LOCALAPPDATA%\MeetingScribe\web-cache.
/// </summary>
public sealed class LocalWebServer : IDisposable
{
    private static readonly Regex AssetRegex = new(
        @"(?:src|href)=""(\./assets/[^""]+)""",
        RegexOptions.Compiled);

    private readonly string _cacheDir;
    private readonly string? _bundledWebDir;
    private TcpListener? _listener;
    private CancellationTokenSource? _cts;
    private Task? _acceptLoop;

    public int Port { get; private set; } = 8766;
    public string StudioUrl => $"http://127.0.0.1:{Port}/studio.html";

    public LocalWebServer(string? bundledWebDir = null, string? cacheDir = null)
    {
        _bundledWebDir = bundledWebDir;
        _cacheDir = cacheDir ?? AppPaths.WebCacheDir;
    }

    public void Start(int preferredPort = 8766)
    {
        Stop();
        if (!TryStartListener(preferredPort))
        {
            TryStartListener(0);
        }
    }

    private bool TryStartListener(int port)
    {
        try
        {
            var listener = new TcpListener(IPAddress.Loopback, port);
            listener.Start();
            Port = ((IPEndPoint)listener.LocalEndpoint).Port;
            _listener = listener;
            _cts = new CancellationTokenSource();
            _acceptLoop = Task.Run(() => AcceptLoopAsync(listener, _cts.Token));
            return true;
        }
        catch
        {
            return false;
        }
    }

    public void Stop()
    {
        try { _cts?.Cancel(); } catch { }
        try { _listener?.Stop(); } catch { }
        _listener = null;
        _cts?.Dispose();
        _cts = null;
    }

    public static List<string> ExtractRelativeAssets(string html)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        var list = new List<string>();
        foreach (Match m in AssetRegex.Matches(html))
        {
            var rel = m.Groups[1].Value;
            if (!rel.Contains("..") && seen.Add(rel))
            {
                list.Add(rel);
            }
        }
        return list;
    }

    public async Task<bool> SyncFromCloudAsync(string studioRemoteUrl, TimeSpan timeout)
    {
        try
        {
            byte[]? previousHtml = null;
            var prevRoot = GetActiveRootDir();
            if (!string.IsNullOrEmpty(prevRoot))
            {
                var prevStudio = Path.Combine(prevRoot, "studio.html");
                if (File.Exists(prevStudio))
                {
                    try { previousHtml = File.ReadAllBytes(prevStudio); } catch { }
                }
            }

            using var cts = new CancellationTokenSource(timeout);
            using var http = new HttpClient { Timeout = timeout };
            http.DefaultRequestHeaders.CacheControl = new System.Net.Http.Headers.CacheControlHeaderValue
            {
                NoCache = true,
                NoStore = true,
            };

            var htmlBytes = await http.GetByteArrayAsync(studioRemoteUrl, cts.Token).ConfigureAwait(false);
            var html = Encoding.UTF8.GetString(htmlBytes);
            if (!html.Contains("studio", StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            var htmlChanged = previousHtml == null || !htmlBytes.AsSpan().SequenceEqual(previousHtml);

            var remoteUri = new Uri(studioRemoteUrl);
            var baseUri = new Uri(remoteUri, ".");
            var assets = ExtractRelativeAssets(html);

            var stageDir = Path.Combine(Path.GetTempPath(), $"ms_web_sync_{Guid.NewGuid():N}");
            Directory.CreateDirectory(Path.Combine(stageDir, "assets"));
            await File.WriteAllBytesAsync(Path.Combine(stageDir, "studio.html"), htmlBytes, cts.Token).ConfigureAwait(false);

            try
            {
                foreach (var rel in assets)
                {
                    var cleanRel = rel.StartsWith("./", StringComparison.Ordinal) ? rel[2..] : rel;
                    var destPath = Path.Combine(stageDir, cleanRel.Replace('/', Path.DirectorySeparatorChar));
                    var destParent = Path.GetDirectoryName(destPath);
                    if (!string.IsNullOrEmpty(destParent))
                    {
                        Directory.CreateDirectory(destParent);
                    }

                    var cachedAsset = Path.Combine(_cacheDir, cleanRel.Replace('/', Path.DirectorySeparatorChar));
                    if (File.Exists(cachedAsset))
                    {
                        File.Copy(cachedAsset, destPath, overwrite: true);
                        continue;
                    }

                    var assetUri = new Uri(baseUri, cleanRel);
                    var data = await http.GetByteArrayAsync(assetUri, cts.Token).ConfigureAwait(false);
                    if (data.Length == 0)
                    {
                        return false;
                    }
                    await File.WriteAllBytesAsync(destPath, data, cts.Token).ConfigureAwait(false);
                }

                var cacheParent = Path.GetDirectoryName(_cacheDir);
                if (!string.IsNullOrEmpty(cacheParent))
                {
                    Directory.CreateDirectory(cacheParent);
                }

                var backupDir = _cacheDir + ".old";
                if (Directory.Exists(backupDir))
                {
                    Directory.Delete(backupDir, recursive: true);
                }
                if (Directory.Exists(_cacheDir))
                {
                    Directory.Move(_cacheDir, backupDir);
                }
                Directory.Move(stageDir, _cacheDir);
                try
                {
                    if (Directory.Exists(backupDir))
                    {
                        Directory.Delete(backupDir, recursive: true);
                    }
                }
                catch { }
                return htmlChanged;
            }
            finally
            {
                try
                {
                    if (Directory.Exists(stageDir))
                    {
                        Directory.Delete(stageDir, recursive: true);
                    }
                }
                catch { }
            }
        }
        catch
        {
            // Keep existing cache or bundled fallback offline
            return false;
        }
    }

    private string? GetActiveRootDir()
    {
        var cachedStudio = Path.Combine(_cacheDir, "studio.html");
        var hasCache = File.Exists(cachedStudio);
        var hasBundled = !string.IsNullOrWhiteSpace(_bundledWebDir) &&
                         File.Exists(Path.Combine(_bundledWebDir, "studio.html"));

        if (hasCache && hasBundled)
        {
            var cacheTime = File.GetLastWriteTimeUtc(cachedStudio);
            var bundledTime = File.GetLastWriteTimeUtc(Path.Combine(_bundledWebDir!, "studio.html"));
            return bundledTime > cacheTime ? _bundledWebDir : _cacheDir;
        }
        if (hasCache) return _cacheDir;
        return hasBundled ? _bundledWebDir : null;
    }

    private string? ResolveStaticFile(string relPath)
    {
        var normalized = relPath.Replace('/', Path.DirectorySeparatorChar);
        var active = GetActiveRootDir();
        if (!string.IsNullOrEmpty(active))
        {
            var cand = Path.Combine(active, normalized);
            if (File.Exists(cand)) return cand;
        }
        if (!string.IsNullOrEmpty(_bundledWebDir))
        {
            var fallback = Path.Combine(_bundledWebDir, normalized);
            if (File.Exists(fallback)) return fallback;
        }
        return null;
    }

    private async Task AcceptLoopAsync(TcpListener listener, CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            try
            {
                var client = await listener.AcceptTcpClientAsync(ct).ConfigureAwait(false);
                _ = Task.Run(() => HandleClientAsync(client, ct), ct);
            }
            catch (OperationCanceledException)
            {
                break;
            }
            catch
            {
                if (ct.IsCancellationRequested) break;
            }
        }
    }

    private async Task HandleClientAsync(TcpClient client, CancellationToken ct)
    {
        using (client)
        {
            try
            {
                using var stream = client.GetStream();
                stream.ReadTimeout = 3000;
                stream.WriteTimeout = 5000;

                var buf = new byte[16384];
                var read = await stream.ReadAsync(buf, 0, buf.Length, ct).ConfigureAwait(false);
                if (read <= 0) return;

                var reqText = Encoding.UTF8.GetString(buf, 0, read);
                var lineEnd = reqText.IndexOf("\r\n", StringComparison.Ordinal);
                var firstLine = lineEnd >= 0 ? reqText[..lineEnd] : reqText;
                var parts = firstLine.Split(' ', StringSplitOptions.RemoveEmptyEntries);
                if (parts.Length < 2)
                {
                    await WriteResponseAsync(stream, "400 Bad Request", "text/plain", "no-store", Encoding.UTF8.GetBytes("Bad Request"), false, ct).ConfigureAwait(false);
                    return;
                }

                var method = parts[0].ToUpperInvariant();
                var rawPath = parts[1];
                var qIdx = rawPath.IndexOf('?');
                if (qIdx >= 0) rawPath = rawPath[..qIdx];

                var relPath = (rawPath == "/" || string.IsNullOrEmpty(rawPath)) ? "studio.html" : rawPath.TrimStart('/');
                if (relPath.Contains("..") || Path.IsPathRooted(relPath))
                {
                    await WriteResponseAsync(stream, "403 Forbidden", "text/plain", "no-store", Encoding.UTF8.GetBytes("Forbidden"), false, ct).ConfigureAwait(false);
                    return;
                }

                var filePath = ResolveStaticFile(relPath);
                if (filePath == null)
                {
                    await WriteResponseAsync(stream, "404 Not Found", "text/plain", "no-store", Encoding.UTF8.GetBytes("Not Found"), false, ct).ConfigureAwait(false);
                    return;
                }

                var data = await File.ReadAllBytesAsync(filePath, ct).ConfigureAwait(false);
                var ext = Path.GetExtension(filePath).TrimStart('.').ToLowerInvariant();
                var mime = MimeType(ext);
                var cacheControl = ext == "html" ? "no-store, no-cache, must-revalidate" : "public, max-age=3600";
                await WriteResponseAsync(stream, "200 OK", mime, cacheControl, data, method == "HEAD", ct).ConfigureAwait(false);
            }
            catch
            {
                // Ignore closed client sockets
            }
        }
    }

    private static async Task WriteResponseAsync(
        NetworkStream stream,
        string status,
        string contentType,
        string cacheControl,
        byte[] body,
        bool headersOnly,
        CancellationToken ct)
    {
        var header =
            $"HTTP/1.1 {status}\r\n" +
            $"Content-Type: {contentType}\r\n" +
            $"Content-Length: {body.Length}\r\n" +
            $"Cache-Control: {cacheControl}\r\n" +
            "Connection: close\r\n\r\n";
        var headerBytes = Encoding.ASCII.GetBytes(header);
        await stream.WriteAsync(headerBytes, 0, headerBytes.Length, ct).ConfigureAwait(false);
        if (!headersOnly && body.Length > 0)
        {
            await stream.WriteAsync(body, 0, body.Length, ct).ConfigureAwait(false);
        }
        await stream.FlushAsync(ct).ConfigureAwait(false);
    }

    private static string MimeType(string ext) => ext switch
    {
        "html" or "htm" => "text/html; charset=utf-8",
        "js" or "mjs" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" or "jpeg" => "image/jpeg",
        "ico" => "image/x-icon",
        _ => "application/octet-stream",
    };

    public void Dispose()
    {
        Stop();
    }
}
