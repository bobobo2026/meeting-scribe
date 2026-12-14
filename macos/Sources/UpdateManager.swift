import AppKit
import CryptoKit
import Foundation

struct UpdateManifest: Codable {
    let version: String
    let build: Int?
    let pubDate: String?
    let minMacOS: String?
    let notes: String?
    let downloadUrl: String
    let mirrorUrls: [String]?
    let sha256: String?
    let sizeBytes: Int64?
}

enum UpdatePhase: String {
    case idle
    case checking
    case upToDate = "up_to_date"
    case available
    case downloading
    case verifying
    case installing
    case error
}

struct UpdateSnapshot {
    let phase: UpdatePhase
    let currentVersion: String
    let currentBuild: Int
    let latestVersion: String?
    let notes: String?
    let downloadProgress: Int
    let message: String
    let feedUrl: String

    func toDictionary() -> [String: Any] {
        var dict: [String: Any] = [
            "phase": phase.rawValue,
            "currentVersion": currentVersion,
            "currentBuild": currentBuild,
            "downloadProgress": downloadProgress,
            "message": message,
            "feedUrl": feedUrl,
        ]
        if let latestVersion {
            dict["latestVersion"] = latestVersion
        }
        if let notes {
            dict["notes"] = notes
        }
        return dict
    }
}

final class UpdateManager: NSObject, URLSessionDownloadDelegate {
    private static let customFeedDefaultsKey = "ms_custom_update_feed_url"
    private static let defaultFeedFallback = "https://spacebit.cn/meeting-scribe/releases/latest.json"
    private static let defaultRepoFallback = "bobobo2026/meeting-scribe"

    var isBusyRecordingProvider: () -> Bool = { false }
    var onStateChange: ((UpdateSnapshot) -> Void)?
    var onWillTerminateForUpdate: (() -> Void)?

    private var phase: UpdatePhase = .idle
    private var latestManifest: UpdateManifest?
    private var downloadProgress: Int = 0
    private var statusMessage: String = ""
    private var lastCheckDate: Date?

    private var downloadSession: URLSession?
    private var activeDownloadTask: URLSessionDownloadTask?
    private var pendingCandidateURLs: [String] = []
    private var activeManifestForDownload: UpdateManifest?

    var currentVersion: String {
        let raw = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "0.3.0"
        return raw.hasPrefix("__") ? "0.3.0" : raw
    }

    var currentBuild: Int {
        let raw = (Bundle.main.infoDictionary?["CFBundleVersion"] as? String) ?? "3"
        return Int(raw) ?? 3
    }

    var configuredFeedURL: String {
        if let envUrl = ProcessInfo.processInfo.environment["MEETING_SCRIBE_UPDATE_FEED_URL"],
           !envUrl.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return envUrl.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let custom = UserDefaults.standard.string(forKey: Self.customFeedDefaultsKey),
           !custom.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return custom.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let plistUrl = Bundle.main.infoDictionary?["MSUpdateFeedURL"] as? String,
           !plistUrl.isEmpty,
           !plistUrl.hasPrefix("__") {
            return plistUrl
        }
        return Self.defaultFeedFallback
    }

    private var configuredRepo: String {
        if let plistRepo = Bundle.main.infoDictionary?["MSUpdateRepo"] as? String,
           !plistRepo.isEmpty,
           !plistRepo.hasPrefix("__") {
            return plistRepo
        }
        return Self.defaultRepoFallback
    }

    func setCustomFeedURL(_ url: String?) {
        let trimmed = (url ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            UserDefaults.standard.removeObject(forKey: Self.customFeedDefaultsKey)
        } else {
            UserDefaults.standard.set(trimmed, forKey: Self.customFeedDefaultsKey)
        }
        notifyStateChange()
    }

    func currentSnapshot() -> UpdateSnapshot {
        return UpdateSnapshot(
            phase: phase,
            currentVersion: currentVersion,
            currentBuild: currentBuild,
            latestVersion: latestManifest?.version,
            notes: latestManifest?.notes,
            downloadProgress: downloadProgress,
            message: statusMessage,
            feedUrl: configuredFeedURL
        )
    }

    func checkIfStale(minIntervalSeconds: TimeInterval = 4 * 3600) {
        if let last = lastCheckDate, Date().timeIntervalSince(last) < minIntervalSeconds {
            return
        }
        checkForUpdates(userInitiated: false)
    }

    func checkForUpdates(userInitiated: Bool, completion: ((UpdateSnapshot) -> Void)? = nil) {
        if phase == .downloading || phase == .verifying || phase == .installing {
            completion?(currentSnapshot())
            return
        }
        lastCheckDate = Date()
        updateState(phase: .checking, progress: 0, message: "正在检查新版本...")

        let feedUrlStr = configuredFeedURL
        fetchManifest(from: feedUrlStr) { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(let manifest):
                self.handleFetchedManifest(manifest, userInitiated: userInitiated, completion: completion)
            case .failure(let primaryError):
                // Fallback to GitHub Releases API when using default feed
                if feedUrlStr.contains("github.com") || feedUrlStr.contains("spacebit.cn") {
                    self.fetchGitHubLatestFallback { [weak self] fallbackRes in
                        guard let self else { return }
                        switch fallbackRes {
                        case .success(let manifest):
                            self.handleFetchedManifest(manifest, userInitiated: userInitiated, completion: completion)
                        case .failure:
                            self.finishCheckError(primaryError, userInitiated: userInitiated, completion: completion)
                        }
                    }
                } else {
                    self.finishCheckError(primaryError, userInitiated: userInitiated, completion: completion)
                }
            }
        }
    }

    private func finishCheckError(
        _ error: Error,
        userInitiated: Bool,
        completion: ((UpdateSnapshot) -> Void)?
    ) {
        DispatchQueue.main.async {
            if userInitiated {
                self.updateState(
                    phase: .error,
                    progress: 0,
                    message: "检查更新失败：\(error.localizedDescription)"
                )
            } else {
                self.updateState(phase: .idle, progress: 0, message: "")
            }
            completion?(self.currentSnapshot())
        }
    }

    private func handleFetchedManifest(
        _ manifest: UpdateManifest,
        userInitiated: Bool,
        completion: ((UpdateSnapshot) -> Void)?
    ) {
        DispatchQueue.main.async {
            let remoteBuild = manifest.build ?? 0
            if Self.isNewer(
                remoteVersion: manifest.version,
                remoteBuild: remoteBuild,
                than: self.currentVersion,
                currentBuild: self.currentBuild
            ) {
                self.latestManifest = manifest
                self.updateState(
                    phase: .available,
                    progress: 0,
                    message: "发现新版本 v\(manifest.version)（当前 v\(self.currentVersion)）"
                )
            } else {
                self.latestManifest = nil
                self.updateState(
                    phase: .upToDate,
                    progress: 0,
                    message: "当前已是最新版本 v\(self.currentVersion)"
                )
            }
            completion?(self.currentSnapshot())
        }
    }

    func startInstallAvailableUpdate(completion: ((Result<Void, Error>) -> Void)? = nil) {
        guard let manifest = latestManifest else {
            let err = Self.makeError("当前没有待安装的新版本，请先点击「检查更新」。")
            completion?(.failure(err))
            return
        }
        if isBusyRecordingProvider() {
            let err = Self.makeError("当前正在录音中，请先结束录音后再安装更新，避免丢失音频。")
            updateState(phase: .available, progress: 0, message: err.localizedDescription)
            completion?(.failure(err))
            return
        }
        if phase == .downloading || phase == .verifying || phase == .installing {
            completion?(.success(()))
            return
        }

        var urls = [manifest.downloadUrl]
        if let mirrors = manifest.mirrorUrls {
            for m in mirrors where !m.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                urls.append(m)
            }
        }
        pendingCandidateURLs = urls
        activeManifestForDownload = manifest
        downloadNextCandidate()
        completion?(.success(()))
    }

    private func downloadNextCandidate() {
        guard !pendingCandidateURLs.isEmpty else {
            DispatchQueue.main.async {
                self.updateState(phase: .error, progress: 0, message: "下载更新包失败，请检查网络连接后重试。")
            }
            return
        }
        let nextUrlStr = pendingCandidateURLs.removeFirst()
        guard let url = URL(string: nextUrlStr) else {
            downloadNextCandidate()
            return
        }

        DispatchQueue.main.async {
            let ver = self.activeManifestForDownload?.version ?? ""
            self.updateState(phase: .downloading, progress: 1, message: "正在下载 v\(ver) 更新包...")
        }

        downloadSession?.invalidateAndCancel()
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 600
        let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        downloadSession = session
        let task = session.downloadTask(with: url)
        activeDownloadTask = task
        task.resume()
    }

    // MARK: - URLSessionDownloadDelegate

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didWriteData bytesWritten: Int64,
        totalBytesWritten: Int64,
        totalBytesExpectedToWrite: Int64
    ) {
        let expected = totalBytesExpectedToWrite > 0
            ? totalBytesExpectedToWrite
            : (activeManifestForDownload?.sizeBytes ?? 0)
        guard expected > 0 else { return }
        let pct = max(1, min(99, Int((Double(totalBytesWritten) / Double(expected)) * 100.0)))
        if pct != downloadProgress {
            let mbDone = String(format: "%.1f", Double(totalBytesWritten) / 1_048_576.0)
            let mbTotal = String(format: "%.1f", Double(expected) / 1_048_576.0)
            DispatchQueue.main.async {
                self.updateState(
                    phase: .downloading,
                    progress: pct,
                    message: "正在下载更新包 \(pct)%（\(mbDone) / \(mbTotal) MB）..."
                )
            }
        }
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didFinishDownloadingTo location: URL
    ) {
        if let http = downloadTask.response as? HTTPURLResponse, !(200...299).contains(http.statusCode) {
            downloadNextCandidate()
            return
        }

        guard let manifest = activeManifestForDownload else { return }
        let stageDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("ms_update_\(UUID().uuidString)", isDirectory: true)
        let zipPath = stageDir.appendingPathComponent("update.zip")

        do {
            try FileManager.default.createDirectory(at: stageDir, withIntermediateDirectories: true)
            try FileManager.default.moveItem(at: location, to: zipPath)
        } catch {
            DispatchQueue.main.async {
                self.updateState(phase: .error, progress: 0, message: "暂存更新包失败：\(error.localizedDescription)")
            }
            return
        }

        DispatchQueue.global(qos: .userInitiated).async {
            self.verifyAndApplyUpdate(zipPath: zipPath, stageDir: stageDir, manifest: manifest)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let error else { return }
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled {
            return
        }
        if !pendingCandidateURLs.isEmpty {
            downloadNextCandidate()
        } else {
            DispatchQueue.main.async {
                self.updateState(phase: .error, progress: 0, message: "下载更新失败：\(error.localizedDescription)")
            }
        }
    }

    // MARK: - Verify & Atomic Swap

    private func verifyAndApplyUpdate(zipPath: URL, stageDir: URL, manifest: UpdateManifest) {
        DispatchQueue.main.async {
            self.updateState(phase: .verifying, progress: 100, message: "正在校验更新包完整性（SHA-256）...")
        }

        do {
            if let expectedSha = manifest.sha256?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
               !expectedSha.isEmpty {
                let actualSha = try Self.sha256Hex(of: zipPath)
                guard actualSha == expectedSha else {
                    try? FileManager.default.removeItem(at: stageDir)
                    throw Self.makeError("更新包 SHA-256 校验失败，已自动丢弃以保障安全。")
                }
            }

            let unpackDir = stageDir.appendingPathComponent("unpacked", isDirectory: true)
            try FileManager.default.createDirectory(at: unpackDir, withIntermediateDirectories: true)
            let dittoOk = Self.runCommand("/usr/bin/ditto", args: ["-xk", zipPath.path, unpackDir.path])
            guard dittoOk.status == 0 else {
                throw Self.makeError("解压更新包失败：\(dittoOk.stderr)")
            }

            guard let extractedApp = Self.findAppBundle(in: unpackDir) else {
                throw Self.makeError("更新包中未找到有效的 .app 应用目录。")
            }

            let verifySig = Self.runCommand("/usr/bin/codesign", args: ["--verify", "--deep", "--strict", extractedApp.path])
            guard verifySig.status == 0 else {
                throw Self.makeError("新版本应用完整性签名校验未通过：\(verifySig.stderr)")
            }

            let targetAppURL = Self.resolveTargetAppURL()
            guard targetAppURL.pathExtension == "app" else {
                throw Self.makeError("当前不是以 .app 方式运行，无法执行原地自动替换（目标：\(targetAppURL.path)）。")
            }

            DispatchQueue.main.async {
                self.updateState(phase: .installing, progress: 100, message: "校验通过！正在安装 v\(manifest.version) 并自动重启...")
            }

            try Self.scheduleAtomicReplaceAndRelaunch(
                newAppURL: extractedApp,
                targetAppURL: targetAppURL,
                stageDir: stageDir
            )

            DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                self.onWillTerminateForUpdate?()
            }
        } catch {
            try? FileManager.default.removeItem(at: stageDir)
            DispatchQueue.main.async {
                self.updateState(phase: .error, progress: 0, message: error.localizedDescription)
            }
        }
    }

    private static func resolveTargetAppURL() -> URL {
        if let overridePath = ProcessInfo.processInfo.environment["MEETING_SCRIBE_UPDATE_TARGET_APP"],
           !overridePath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return URL(fileURLWithPath: overridePath.trimmingCharacters(in: .whitespacesAndNewlines))
        }
        return Bundle.main.bundleURL
    }

    private static func findAppBundle(in dir: URL) -> URL? {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) else {
            return nil
        }
        for item in items where item.pathExtension == "app" {
            let exe = item.appendingPathComponent("Contents/MacOS/MeetingScribe").path
            if fm.isExecutableFile(atPath: exe) {
                return item
            }
        }
        // Check one level deeper in case zip wraps in a folder
        for item in items {
            var isDir: ObjCBool = false
            if fm.fileExists(atPath: item.path, isDirectory: &isDir), isDir.boolValue {
                if let nested = try? fm.contentsOfDirectory(at: item, includingPropertiesForKeys: nil) {
                    for sub in nested where sub.pathExtension == "app" {
                        let exe = sub.appendingPathComponent("Contents/MacOS/MeetingScribe").path
                        if fm.isExecutableFile(atPath: exe) {
                            return sub
                        }
                    }
                }
            }
        }
        return nil
    }

    private static func scheduleAtomicReplaceAndRelaunch(
        newAppURL: URL,
        targetAppURL: URL,
        stageDir: URL
    ) throws {
        let parentDir = targetAppURL.deletingLastPathComponent().path
        let needsAdmin = !FileManager.default.isWritableFile(atPath: parentDir)
        let pid = ProcessInfo.processInfo.processIdentifier
        let skipRelaunch = ProcessInfo.processInfo.environment["MEETING_SCRIBE_SKIP_RELAUNCH"] == "1"

        let scriptURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("ms_apply_update_\(UUID().uuidString).sh")

        let relaunchCmd = skipRelaunch
            ? "echo 'SKIP_RELAUNCH=1'"
            : "open -n \"$TARGET_APP\" || open \"$TARGET_APP\""

        let swapBlock: String
        if needsAdmin {
            let privScriptURL = stageDir.appendingPathComponent("priv_swap.sh")
            let privScript = """
            #!/usr/bin/env bash
            set -euo pipefail
            NEW_APP=\(shellQuote(newAppURL.path))
            TARGET_APP=\(shellQuote(targetAppURL.path))
            BACKUP_APP="${TARGET_APP}.backup"
            rm -rf "$BACKUP_APP"
            if [ -d "$TARGET_APP" ]; then
              mv "$TARGET_APP" "$BACKUP_APP"
            fi
            if mv "$NEW_APP" "$TARGET_APP"; then
              xattr -dr com.apple.quarantine "$TARGET_APP" 2>/dev/null || true
              rm -rf "$BACKUP_APP"
            else
              if [ -d "$BACKUP_APP" ]; then
                mv "$BACKUP_APP" "$TARGET_APP"
              fi
              exit 1
            fi
            """
            try privScript.write(to: privScriptURL, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: privScriptURL.path)
            let escapedPriv = privScriptURL.path.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
            swapBlock = "/usr/bin/osascript -e 'do shell script \"/bin/bash \\\"\(escapedPriv)\\\"\" with administrator privileges'"
        } else {
            swapBlock = """
            rm -rf "$BACKUP_APP"
            if [ -d "$TARGET_APP" ]; then
              mv "$TARGET_APP" "$BACKUP_APP"
            fi
            if mv "$NEW_APP" "$TARGET_APP"; then
              xattr -dr com.apple.quarantine "$TARGET_APP" 2>/dev/null || true
              rm -rf "$BACKUP_APP"
            else
              if [ -d "$BACKUP_APP" ]; then
                mv "$BACKUP_APP" "$TARGET_APP"
              fi
              exit 1
            fi
            """
        }

        let script = """
        #!/usr/bin/env bash
        set -euo pipefail
        OLD_PID=\(pid)
        NEW_APP=\(shellQuote(newAppURL.path))
        TARGET_APP=\(shellQuote(targetAppURL.path))
        BACKUP_APP="${TARGET_APP}.backup"
        STAGE_DIR=\(shellQuote(stageDir.path))

        for _ in $(seq 1 75); do
          if ! kill -0 "$OLD_PID" 2>/dev/null; then
            break
          fi
          sleep 0.2
        done

        \(swapBlock)

        rm -rf "$STAGE_DIR"
        \(relaunchCmd)
        rm -f "$0"
        """

        try script.write(to: scriptURL, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: scriptURL.path)

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = [scriptURL.path]
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        try proc.run()
    }

    // MARK: - Network Fetchers

    private func fetchManifest(
        from urlString: String,
        completion: @escaping (Result<UpdateManifest, Error>) -> Void
    ) {
        guard let url = URL(string: urlString) else {
            completion(.failure(Self.makeError("无效的更新源地址：\(urlString)")))
            return
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 12
        req.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        req.setValue("MeetingScribe/\(currentVersion)", forHTTPHeaderField: "User-Agent")

        URLSession.shared.dataTask(with: req) { data, response, error in
            if let error {
                completion(.failure(error))
                return
            }
            guard let http = response as? HTTPURLResponse else {
                completion(.failure(Self.makeError("更新服务器无响应")))
                return
            }
            guard (200...299).contains(http.statusCode), let data else {
                completion(.failure(Self.makeError("更新清单 HTTP \(http.statusCode)")))
                return
            }
            do {
                let manifest = try JSONDecoder().decode(UpdateManifest.self, from: data)
                completion(.success(manifest))
            } catch {
                completion(.failure(Self.makeError("更新清单格式解析失败：\(error.localizedDescription)")))
            }
        }.resume()
    }

    private func fetchGitHubLatestFallback(completion: @escaping (Result<UpdateManifest, Error>) -> Void) {
        guard let url = URL(string: "https://api.github.com/repos/\(configuredRepo)/releases/latest") else {
            completion(.failure(Self.makeError("无效的 GitHub 仓库配置")))
            return
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 12
        req.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        req.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        req.setValue("MeetingScribe/\(currentVersion)", forHTTPHeaderField: "User-Agent")

        URLSession.shared.dataTask(with: req) { data, response, error in
            if let error {
                completion(.failure(error))
                return
            }
            guard let http = response as? HTTPURLResponse,
                  (200...299).contains(http.statusCode),
                  let data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let tagName = obj["tag_name"] as? String else {
                completion(.failure(Self.makeError("无法从 GitHub Releases 读取最新版本")))
                return
            }

            let assets = (obj["assets"] as? [[String: Any]]) ?? []
            guard let zipAsset = assets.first(where: { asset in
                let name = (asset["name"] as? String)?.lowercased() ?? ""
                return name.hasSuffix(".zip") && (name.contains("macos") || name.contains("arm64"))
            }),
            let dlUrl = zipAsset["browser_download_url"] as? String else {
                completion(.failure(Self.makeError("最新发布版本未包含 macOS 安装包")))
                return
            }

            let cleanVer = tagName.trimmingCharacters(in: CharacterSet(charactersIn: "vV"))
            let digestStr = (zipAsset["digest"] as? String) ?? ""
            let sha = digestStr.hasPrefix("sha256:") ? String(digestStr.dropFirst("sha256:".count)) : nil
            let manifest = UpdateManifest(
                version: cleanVer,
                build: nil,
                pubDate: obj["published_at"] as? String,
                minMacOS: "14.2",
                notes: obj["body"] as? String,
                downloadUrl: dlUrl,
                mirrorUrls: nil,
                sha256: sha,
                sizeBytes: (zipAsset["size"] as? NSNumber)?.int64Value
            )
            completion(.success(manifest))
        }.resume()
    }

    // MARK: - Helpers

    private func updateState(phase: UpdatePhase, progress: Int, message: String) {
        self.phase = phase
        self.downloadProgress = progress
        self.statusMessage = message
        notifyStateChange()
    }

    private func notifyStateChange() {
        let snap = currentSnapshot()
        if Thread.isMainThread {
            onStateChange?(snap)
        } else {
            DispatchQueue.main.async {
                self.onStateChange?(snap)
            }
        }
    }

    static func parseVersionTuple(_ raw: String) -> [Int] {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let withoutPrefix = (trimmed.hasPrefix("v") || trimmed.hasPrefix("V"))
            ? String(trimmed.dropFirst())
            : trimmed
        let mainPart = withoutPrefix.split(separator: "-", maxSplits: 1).first.map(String.init) ?? withoutPrefix
        let parts = mainPart.split(separator: ".").map { Int($0) ?? 0 }
        return parts.isEmpty ? [0] : parts
    }

    static func isNewer(
        remoteVersion: String,
        remoteBuild: Int,
        than currentVersion: String,
        currentBuild: Int
    ) -> Bool {
        let r = parseVersionTuple(remoteVersion)
        let c = parseVersionTuple(currentVersion)
        let maxLen = max(r.count, c.count)
        for i in 0..<maxLen {
            let rv = i < r.count ? r[i] : 0
            let cv = i < c.count ? c[i] : 0
            if rv != cv {
                return rv > cv
            }
        }
        return remoteBuild > 0 && remoteBuild > currentBuild
    }

    static func sha256Hex(of fileURL: URL) throws -> String {
        let handle = try FileHandle(forReadingFrom: fileURL)
        defer { try? handle.close() }
        var hasher = SHA256()
        while true {
            let chunk = try handle.read(upToCount: 1_048_576) ?? Data()
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
        }
        let digest = hasher.finalize()
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private static func runCommand(_ executable: String, args: [String]) -> (status: Int32, stdout: String, stderr: String) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = args
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        do {
            try proc.run()
            proc.waitUntilExit()
            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            return (
                proc.terminationStatus,
                String(data: outData, encoding: .utf8) ?? "",
                String(data: errData, encoding: .utf8) ?? ""
            )
        } catch {
            return (-1, "", error.localizedDescription)
        }
    }

    private static func shellQuote(_ value: String) -> String {
        return "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    private static func makeError(_ message: String) -> NSError {
        return NSError(domain: "com.meetingscribe.updater", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
    }
}

func runUpdateSelfTest() -> Bool {
    guard UpdateManager.isNewer(remoteVersion: "0.3.1", remoteBuild: 0, than: "0.3.0", currentBuild: 3) else {
        fputs("SELF_TEST_FAIL: semver patch compare failed\n", stderr)
        return false
    }
    guard UpdateManager.isNewer(remoteVersion: "v1.0.0", remoteBuild: 0, than: "0.9.9", currentBuild: 99) else {
        fputs("SELF_TEST_FAIL: semver major compare failed\n", stderr)
        return false
    }
    guard !UpdateManager.isNewer(remoteVersion: "0.3.0", remoteBuild: 3, than: "0.3.0", currentBuild: 3) else {
        fputs("SELF_TEST_FAIL: equal version falsely marked newer\n", stderr)
        return false
    }
    guard UpdateManager.isNewer(remoteVersion: "0.3.0", remoteBuild: 4, than: "0.3.0", currentBuild: 3) else {
        fputs("SELF_TEST_FAIL: build tie-breaker failed\n", stderr)
        return false
    }
    let tmpFile = FileManager.default.temporaryDirectory.appendingPathComponent("ms_sha_test_\(UUID().uuidString).txt")
    defer { try? FileManager.default.removeItem(at: tmpFile) }
    do {
        try Data("hello".utf8).write(to: tmpFile)
        let sha = try UpdateManager.sha256Hex(of: tmpFile)
        guard sha == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824" else {
            fputs("SELF_TEST_FAIL: sha256 mismatch \(sha)\n", stderr)
            return false
        }
    } catch {
        fputs("SELF_TEST_FAIL: sha256 error \(error)\n", stderr)
        return false
    }
    return true
}

func runAutoUpdateE2E() -> Bool {
    guard ProcessInfo.processInfo.environment["MEETING_SCRIBE_UPDATE_FEED_URL"] != nil else {
        fputs("UPDATE_E2E_FAIL: MEETING_SCRIBE_UPDATE_FEED_URL not set\n", stderr)
        return false
    }
    let mgr = UpdateManager()
    var finished = false
    var ok = false
    mgr.onWillTerminateForUpdate = {
        ok = true
        finished = true
    }
    mgr.onStateChange = { snap in
        fputs("UPDATE_E2E_STATE: \(snap.phase.rawValue) \(snap.downloadProgress)% \(snap.message)\n", stderr)
        if snap.phase == .error {
            ok = false
            finished = true
        }
    }
    mgr.checkForUpdates(userInitiated: true) { snap in
        guard snap.phase == .available else {
            fputs("UPDATE_E2E_FAIL: expected available, got \(snap.phase.rawValue) (\(snap.message))\n", stderr)
            ok = false
            finished = true
            return
        }
        mgr.startInstallAvailableUpdate { res in
            if case .failure(let err) = res {
                fputs("UPDATE_E2E_FAIL: \(err.localizedDescription)\n", stderr)
                ok = false
                finished = true
            }
        }
    }
    let deadline = Date().addingTimeInterval(30.0)
    while !finished && Date() < deadline {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.05))
    }
    if ok {
        print("UPDATE_E2E_SCHEDULED_OK")
    }
    return ok
}
