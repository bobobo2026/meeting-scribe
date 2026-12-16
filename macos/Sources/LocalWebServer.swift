import Foundation
import Network

/// Ultra-lightweight localhost HTTP static server (127.0.0.1:8766) with automatic cloud UI hot-sync.
/// Serving Studio over http://127.0.0.1 avoids WKWebView HTTPS->HTTP mixed-content blocking when talking
/// to the local MLX Whisper engine (http://127.0.0.1:8765), while still permitting HTTPS calls to
/// https://spacebit.cn/meeting-scribe/api/* and syncing fresh cloud UI assets on startup.
final class LocalWebServer {
    private let queue = DispatchQueue(label: "com.meetingscribe.local-web", qos: .userInitiated)
    private var listener: NWListener?
    private(set) var port: UInt16 = 8766

    private var cacheDir: URL {
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
        return appSupport.appendingPathComponent("MeetingScribe/web-cache", isDirectory: true)
    }

    private var bundledWebDir: URL? {
        guard let url = Bundle.main.resourceURL?.appendingPathComponent("web", isDirectory: true),
              FileManager.default.fileExists(atPath: url.appendingPathComponent("studio.html").path) else {
            return nil
        }
        return url
    }

    private var activeRootDir: URL? {
        let fm = FileManager.default
        let cachedStudio = cacheDir.appendingPathComponent("studio.html")
        let hasCache = fm.fileExists(atPath: cachedStudio.path)
        if hasCache, let bundled = bundledWebDir {
            let bundledStudio = bundled.appendingPathComponent("studio.html")
            let cacheDate = (try? fm.attributesOfItem(atPath: cachedStudio.path)[.modificationDate] as? Date) ?? .distantPast
            let bundledDate = (try? fm.attributesOfItem(atPath: bundledStudio.path)[.modificationDate] as? Date) ?? .distantPast
            return bundledDate > cacheDate ? bundled : cacheDir
        }
        if hasCache {
            return cacheDir
        }
        return bundledWebDir
    }

    var studioURL: URL? {
        return URL(string: "http://127.0.0.1:\(port)/studio.html")
    }

    /// Sync latest studio.html and its referenced ./assets/* files from cloud hub into local web-cache.
    /// Runs bounded by `timeout` so app startup stays snappy (<1.5s) and works seamlessly offline.
    /// `completion` receives `didChange == true` when `studio.html` actually updated compared to prior local cache.
    func syncFromCloud(studioRemoteURL: URL, timeout: TimeInterval = 1.8, completion: @escaping (Bool) -> Void) {
        let baseDirURL = studioRemoteURL.deletingLastPathComponent()
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = timeout
        config.timeoutIntervalForResource = timeout + 1.5
        let session = URLSession(configuration: config)

        var req = URLRequest(url: studioRemoteURL)
        req.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData

        var didFinish = false
        let finishOnce: (Bool) -> Void = { changed in
            DispatchQueue.main.async {
                guard !didFinish else { return }
                didFinish = true
                completion(changed)
            }
        }

        // Hard deadline guard so slow networks never stall UI launch
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout + 0.4) {
            finishOnce(false)
        }

        let previousHtmlData: Data? = {
            if let root = self.activeRootDir {
                return try? Data(contentsOf: root.appendingPathComponent("studio.html"))
            }
            return nil
        }()

        session.dataTask(with: req) { [weak self] data, response, _ in
            guard let self,
                  let http = response as? HTTPURLResponse,
                  http.statusCode == 200,
                  let data,
                  let html = String(data: data, encoding: .utf8),
                  html.contains("studio") else {
                session.finishTasksAndInvalidate()
                finishOnce(false)
                return
            }

            let remoteDate: Date? = {
                guard let lastModRaw = http.value(forHTTPHeaderField: "Last-Modified") else { return nil }
                return Self.parseHTTPDate(lastModRaw)
            }()
            if let remoteDate, let bundled = self.bundledWebDir {
                let bundledStudio = bundled.appendingPathComponent("studio.html")
                if let bundledDate = (try? FileManager.default.attributesOfItem(atPath: bundledStudio.path)[.modificationDate] as? Date),
                   remoteDate <= bundledDate {
                    session.finishTasksAndInvalidate()
                    finishOnce(false)
                    return
                }
            }

            let htmlChanged = (previousHtmlData == nil) || (previousHtmlData != data)
            let assetRelPaths = Self.extractRelativeAssets(from: html)
            let fm = FileManager.default
            let stageDir = fm.temporaryDirectory.appendingPathComponent("ms_web_sync_\(UUID().uuidString)", isDirectory: true)
            do {
                try fm.createDirectory(at: stageDir.appendingPathComponent("assets", isDirectory: true), withIntermediateDirectories: true)
                let stagedStudio = stageDir.appendingPathComponent("studio.html")
                try data.write(to: stagedStudio)
                if let remoteDate {
                    try? fm.setAttributes([.modificationDate: remoteDate], ofItemAtPath: stagedStudio.path)
                }
            } catch {
                try? fm.removeItem(at: stageDir)
                session.finishTasksAndInvalidate()
                finishOnce(false)
                return
            }

            let group = DispatchGroup()
            let stateLock = NSLock()
            var allAssetsOk = true

            for rel in assetRelPaths {
                let cleanRel = rel.hasPrefix("./") ? String(rel.dropFirst(2)) : rel
                let assetURL = baseDirURL.appendingPathComponent(cleanRel)
                let destURL = stageDir.appendingPathComponent(cleanRel)
                // Reuse already-cached immutable hashed asset if present
                let cachedAsset = self.cacheDir.appendingPathComponent(cleanRel)
                if fm.fileExists(atPath: cachedAsset.path) {
                    try? fm.createDirectory(at: destURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                    if (try? fm.copyItem(at: cachedAsset, to: destURL)) != nil {
                        continue
                    }
                }

                group.enter()
                session.dataTask(with: assetURL) { assetData, assetResp, _ in
                    defer { group.leave() }
                    guard let aHttp = assetResp as? HTTPURLResponse,
                          aHttp.statusCode == 200,
                          let assetData,
                          !assetData.isEmpty else {
                        stateLock.lock()
                        allAssetsOk = false
                        stateLock.unlock()
                        return
                    }
                    do {
                        try fm.createDirectory(at: destURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                        try assetData.write(to: destURL)
                    } catch {
                        stateLock.lock()
                        allAssetsOk = false
                        stateLock.unlock()
                    }
                }.resume()
            }

            group.notify(queue: DispatchQueue.global(qos: .utility)) {
                var swapped = false
                defer {
                    try? fm.removeItem(at: stageDir)
                    session.finishTasksAndInvalidate()
                    finishOnce(swapped && htmlChanged)
                }
                guard allAssetsOk else { return }
                do {
                    try fm.createDirectory(at: self.cacheDir.deletingLastPathComponent(), withIntermediateDirectories: true)
                    let backupDir = self.cacheDir.deletingLastPathComponent().appendingPathComponent("web-cache.old", isDirectory: true)
                    try? fm.removeItem(at: backupDir)
                    if fm.fileExists(atPath: self.cacheDir.path) {
                        try fm.moveItem(at: self.cacheDir, to: backupDir)
                    }
                    try fm.moveItem(at: stageDir, to: self.cacheDir)
                    try? fm.removeItem(at: backupDir)
                    swapped = true
                } catch {
                    // Preserve existing cache on swap error
                }
            }
        }.resume()
    }

    private static func parseHTTPDate(_ raw: String) -> Date? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let formats = [
            "EEE, dd MMM yyyy HH:mm:ss zzz",
            "EEEE, dd-MMM-yy HH:mm:ss zzz",
            "EEE MMM d HH:mm:ss yyyy",
        ]
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        for fmt in formats {
            formatter.dateFormat = fmt
            if let date = formatter.date(from: trimmed) {
                return date
            }
        }
        return nil
    }

    private static func extractRelativeAssets(from html: String) -> [String] {
        guard let regex = try? NSRegularExpression(pattern: #"(?:src|href)="(\./assets/[^"]+)""#) else {
            return []
        }
        let range = NSRange(html.startIndex..<html.endIndex, in: html)
        var seen = Set<String>()
        var result: [String] = []
        for match in regex.matches(in: html, range: range) {
            if let r = Range(match.range(at: 1), in: html) {
                let s = String(html[r])
                if !s.contains("..") && seen.insert(s).inserted {
                    result.append(s)
                }
            }
        }
        return result
    }

    func start(preferredPort: UInt16 = 8766) {
        stop()
        if !startListener(port: preferredPort) {
            _ = startListener(port: 0)
        }
    }

    private func startListener(port desiredPort: UInt16) -> Bool {
        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        params.requiredLocalEndpoint = NWEndpoint.hostPort(
            host: .ipv4(.loopback),
            port: desiredPort == 0 ? .any : NWEndpoint.Port(rawValue: desiredPort)!
        )

        guard let nwListener = try? NWListener(using: params) else {
            return false
        }

        let sem = DispatchSemaphore(value: 0)
        var startedOk = false
        var signaled = false

        nwListener.stateUpdateHandler = { [weak self] state in
            switch state {
            case .ready:
                if let actual = nwListener.port?.rawValue {
                    self?.port = actual
                }
                startedOk = true
                if !signaled {
                    signaled = true
                    sem.signal()
                }
            case .failed:
                startedOk = false
                if !signaled {
                    signaled = true
                    sem.signal()
                }
            default:
                break
            }
        }

        nwListener.newConnectionHandler = { [weak self] conn in
            self?.handleConnection(conn)
        }

        nwListener.start(queue: queue)
        _ = sem.wait(timeout: .now() + 2.0)

        if startedOk {
            self.listener = nwListener
            return true
        }
        nwListener.cancel()
        return false
    }

    func stop() {
        listener?.cancel()
        listener = nil
    }

    private func handleConnection(_ conn: NWConnection) {
        conn.start(queue: queue)
        conn.receive(minimumIncompleteLength: 1, maximumLength: 16384) { [weak self] data, _, _, error in
            guard let self, error == nil, let data, let reqText = String(data: data, encoding: .utf8) else {
                conn.cancel()
                return
            }
            let firstLine = reqText.components(separatedBy: "\r\n").first ?? ""
            let parts = firstLine.split(separator: " ")
            guard parts.count >= 2 else {
                self.sendResponse(conn, status: "400 Bad Request", contentType: "text/plain", body: Data("Bad Request".utf8))
                return
            }

            let rawPath = String(parts[1]).split(separator: "?", maxSplits: 1).first.map(String.init) ?? "/"
            let relPath = (rawPath == "/" || rawPath.isEmpty) ? "studio.html" : String(rawPath.dropFirst())
            if relPath.contains("..") || relPath.hasPrefix("/") {
                self.sendResponse(conn, status: "403 Forbidden", contentType: "text/plain", body: Data("Forbidden".utf8))
                return
            }

            let fileURL = self.resolveStaticFile(relPath: relPath)
            guard let fileURL, let fileData = try? Data(contentsOf: fileURL) else {
                self.sendResponse(conn, status: "404 Not Found", contentType: "text/plain", body: Data("Not Found".utf8))
                return
            }

            let mime = Self.mimeType(for: fileURL.pathExtension.lowercased())
            let cacheHeader = fileURL.pathExtension.lowercased() == "html"
                ? "no-store, no-cache, must-revalidate"
                : "public, max-age=3600"
            let isHead = parts[0].uppercased() == "HEAD"
            self.sendResponse(
                conn,
                status: "200 OK",
                contentType: mime,
                cacheControl: cacheHeader,
                body: fileData,
                headersOnly: isHead
            )
        }
    }

    private func resolveStaticFile(relPath: String) -> URL? {
        let fm = FileManager.default
        if let root = activeRootDir {
            let cand = root.appendingPathComponent(relPath)
            if fm.fileExists(atPath: cand.path) {
                return cand
            }
        }
        if let bundled = bundledWebDir {
            let fallback = bundled.appendingPathComponent(relPath)
            if fm.fileExists(atPath: fallback.path) {
                return fallback
            }
        }
        return nil
    }

    private func sendResponse(
        _ conn: NWConnection,
        status: String,
        contentType: String,
        cacheControl: String = "no-store",
        body: Data,
        headersOnly: Bool = false
    ) {
        let header = "HTTP/1.1 \(status)\r\n" +
            "Content-Type: \(contentType)\r\n" +
            "Content-Length: \(body.count)\r\n" +
            "Cache-Control: \(cacheControl)\r\n" +
            "Connection: close\r\n\r\n"
        var payload = Data(header.utf8)
        if !headersOnly {
            payload.append(body)
        }
        conn.send(content: payload, completion: .contentProcessed { _ in
            conn.cancel()
        })
    }

    private static func mimeType(for ext: String) -> String {
        switch ext {
        case "html", "htm": return "text/html; charset=utf-8"
        case "js", "mjs": return "application/javascript; charset=utf-8"
        case "css": return "text/css; charset=utf-8"
        case "json": return "application/json; charset=utf-8"
        case "svg": return "image/svg+xml"
        case "png": return "image/png"
        case "jpg", "jpeg": return "image/jpeg"
        case "ico": return "image/x-icon"
        default: return "application/octet-stream"
        }
    }
}
