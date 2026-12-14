import Foundation

struct LocalEngineSnapshot {
    let runtimeInstalled: Bool
    let engineRunning: Bool
    let modelCached: Bool
    let installing: Bool
    let percent: Int
    let message: String
    let error: String?

    func toDictionary() -> [String: Any] {
        var dict: [String: Any] = [
            "runtimeInstalled": runtimeInstalled,
            "engineRunning": engineRunning,
            "modelCached": modelCached,
            "installing": installing,
            "percent": percent,
            "message": message,
        ]
        if let error {
            dict["error"] = error
        }
        return dict
    }
}

final class BackendManager {
    private var serverProcess: Process?
    private var logHandle: FileHandle?
    private var outputPipe: Pipe?
    private let baseURL = "http://127.0.0.1:8765"
    private let logLock = NSLock()
    private var lineBuffer = ""

    private var installing = false
    private var engineReady = false
    private var setupPercent = 0
    private var setupMessage = ""
    private var setupError: String?
    private var modelPollTimer: Timer?

    var onEngineStateChange: ((LocalEngineSnapshot) -> Void)?

    private var bundledBootstrapScript: URL? {
        guard let url = Bundle.main.resourceURL?.appendingPathComponent("server/bootstrap.sh"),
              FileManager.default.fileExists(atPath: url.path) else {
            return nil
        }
        return url
    }

    private var devProjectRoot: String? {
        if let root = Bundle.main.infoDictionary?["MSProjectRoot"] as? String,
           !root.isEmpty,
           root != "__PROJECT_ROOT__",
           FileManager.default.fileExists(atPath: root) {
            return root
        }
        return nil
    }

    var isRuntimeInstalled: Bool {
        if bundledBootstrapScript != nil {
            guard let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
                return false
            }
            let runtimeDir = appSupport.appendingPathComponent("MeetingScribe/runtime", isDirectory: true)
            let uvicornPath = runtimeDir.appendingPathComponent(".venv/bin/uvicorn").path
            let stampPath = runtimeDir.appendingPathComponent(".deps_sha256").path
            return FileManager.default.isExecutableFile(atPath: uvicornPath)
                && FileManager.default.fileExists(atPath: stampPath)
        }
        return devProjectRoot != nil
    }

    var isWhisperModelCachedOnDisk: Bool {
        let snapshotsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo/snapshots", isDirectory: true)
        guard let entries = try? FileManager.default.contentsOfDirectory(at: snapshotsDir, includingPropertiesForKeys: nil) else {
            return false
        }
        for snap in entries {
            let cfg = snap.appendingPathComponent("config.json").path
            let w1 = snap.appendingPathComponent("weights.safetensors").path
            let w2 = snap.appendingPathComponent("model.safetensors").path
            if FileManager.default.fileExists(atPath: cfg)
                && (FileManager.default.fileExists(atPath: w1) || FileManager.default.fileExists(atPath: w2)) {
                return true
            }
        }
        return false
    }

    func currentEngineSnapshot() -> LocalEngineSnapshot {
        return LocalEngineSnapshot(
            runtimeInstalled: isRuntimeInstalled,
            engineRunning: engineReady,
            modelCached: isWhisperModelCachedOnDisk,
            installing: installing,
            percent: setupPercent,
            message: setupMessage,
            error: setupError
        )
    }

    private func notifyState() {
        let snap = currentEngineSnapshot()
        if Thread.isMainThread {
            onEngineStateChange?(snap)
        } else {
            DispatchQueue.main.async {
                self.onEngineStateChange?(snap)
            }
        }
    }

    func checkHealth(completion: @escaping (_ ok: Bool, _ nativeSupport: Bool) -> Void) {
        guard let url = URL(string: "\(baseURL)/health") else {
            completion(false, false)
            return
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: req) { [weak self] data, response, _ in
            guard let http = response as? HTTPURLResponse,
                  http.statusCode == 200,
                  let data,
                  let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (json["status"] as? String) == "ok" else {
                self?.engineReady = false
                completion(false, false)
                return
            }
            let native = (json["nativeSupport"] as? Bool) ?? false
            self?.engineReady = native
            completion(true, native)
        }.resume()
    }

    /// Auto-start local engine silently if runtime is already installed; never blocks new users.
    func startSilentlyIfInstalled(onReady: (() -> Void)? = nil) {
        checkHealth { [weak self] ok, nativeSupport in
            guard let self else { return }
            if ok && nativeSupport {
                self.engineReady = true
                self.notifyState()
                DispatchQueue.main.async { onReady?() }
                return
            }
            guard self.isRuntimeInstalled else {
                self.notifyState()
                return
            }
            self.ensureRunning(
                includeModelDownload: false,
                onReady: { onReady?() },
                onError: { _ in }
            )
        }
    }

    func ensureRunning(
        includeModelDownload: Bool = false,
        onProgress: ((_ percent: Int, _ message: String) -> Void)? = nil,
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        checkHealth { [weak self] ok, nativeSupport in
            guard let self else { return }
            if ok && nativeSupport {
                self.engineReady = true
                if includeModelDownload && !self.isWhisperModelCachedOnDisk {
                    DispatchQueue.main.async {
                        self.triggerModelDownloadFlow(onReady: onReady, onError: onError)
                    }
                    return
                }
                self.installing = false
                self.setupPercent = 100
                self.setupError = nil
                self.setupMessage = "本机免费 Whisper 语音引擎已就绪"
                self.notifyState()
                DispatchQueue.main.async { onReady() }
                return
            }

            if ok && !nativeSupport {
                let err = "检测到端口 8765 正在运行旧版本本地引擎。请先关闭占用 8765 端口的程序后重试。"
                self.installing = false
                self.setupError = err
                self.setupMessage = err
                self.notifyState()
                DispatchQueue.main.async { onError(err) }
                return
            }

            let launchTarget: (scriptPath: String, workDir: String, isBundled: Bool)
            if let bundled = self.bundledBootstrapScript {
                let runtimeWorkDir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
                    .appendingPathComponent("MeetingScribe/runtime", isDirectory: true)
                try? FileManager.default.createDirectory(at: runtimeWorkDir, withIntermediateDirectories: true)
                launchTarget = (bundled.path, runtimeWorkDir.path, true)
            } else if let root = self.devProjectRoot {
                let startScript = "\(root)/scripts/start-server.sh"
                guard FileManager.default.fileExists(atPath: startScript) else {
                    let err = "未找到启动脚本：\(startScript)"
                    self.installing = false
                    self.setupError = err
                    self.notifyState()
                    DispatchQueue.main.async { onError(err) }
                    return
                }
                launchTarget = (startScript, root, false)
            } else {
                let err = "应用内置转写引擎资源不完整，请重新下载安装最新版本。"
                self.installing = false
                self.setupError = err
                self.notifyState()
                DispatchQueue.main.async { onError(err) }
                return
            }

            let firstSetup = launchTarget.isBundled && !self.isRuntimeInstalled
            let timeoutSec: TimeInterval = firstSetup ? 600.0 : 45.0

            DispatchQueue.main.async {
                self.installing = firstSetup || includeModelDownload
                self.setupError = nil
                self.setupPercent = firstSetup ? 6 : 60
                self.setupMessage = firstSetup
                    ? "正在初始化本机免费 Python 3.12 与 MLX Whisper 环境（仅首次需要约 1 分钟）..."
                    : "正在启动本机免费语音转写引擎..."
                self.notifyState()
                onProgress?(self.setupPercent, self.setupMessage)
            }

            let scaleMax = (includeModelDownload && !self.isWhisperModelCachedOnDisk) ? 45 : 95

            do {
                try self.launchServerProcess(
                    scriptPath: launchTarget.scriptPath,
                    workDir: launchTarget.workDir,
                    onProgress: { [weak self] pct, msg in
                        guard let self else { return }
                        let scaled = max(5, min(scaleMax, Int(Double(pct) * Double(scaleMax) / 100.0)))
                        self.setupPercent = scaled
                        self.setupMessage = msg
                        self.notifyState()
                        onProgress?(scaled, msg)
                    }
                )
                self.pollUntilReady(
                    deadline: Date().addingTimeInterval(timeoutSec),
                    onReady: { [weak self] in
                        guard let self else { return }
                        self.engineReady = true
                        if includeModelDownload && !self.isWhisperModelCachedOnDisk {
                            self.triggerModelDownloadFlow(onReady: onReady, onError: onError)
                        } else {
                            self.installing = false
                            self.setupPercent = 100
                            self.setupError = nil
                            self.setupMessage = "本机免费 Whisper 语音引擎已就绪"
                            self.notifyState()
                            onReady()
                        }
                    },
                    onError: { [weak self] err in
                        guard let self else { return }
                        self.installing = false
                        self.setupError = err
                        self.setupMessage = err
                        self.notifyState()
                        onError(err)
                    }
                )
            } catch {
                let err = "启动本地引擎失败：\(error.localizedDescription)"
                DispatchQueue.main.async {
                    self.installing = false
                    self.setupError = err
                    self.setupMessage = err
                    self.notifyState()
                    onError(err)
                }
            }
        }
    }

    private func triggerModelDownloadFlow(
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        installing = true
        setupError = nil
        setupPercent = max(setupPercent, 48)
        setupMessage = "运行环境已装好，正在通过国内加速镜像下载 Whisper Turbo 语音模型（约 1.6 GB，仅首次需要）..."
        notifyState()

        guard let url = URL(string: "\(baseURL)/api/model/download") else {
            onReady()
            return
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 15
        URLSession.shared.dataTask(with: req) { [weak self] _, _, err in
            DispatchQueue.main.async {
                guard let self else { return }
                if let err {
                    let msg = "触发语音模型下载失败：\(err.localizedDescription)"
                    self.installing = false
                    self.setupError = msg
                    self.setupMessage = msg
                    self.notifyState()
                    onError(msg)
                    return
                }
                self.startPollingModelDownload(onReady: onReady, onError: onError)
            }
        }.resume()
    }

    private func startPollingModelDownload(
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        modelPollTimer?.invalidate()
        modelPollTimer = Timer.scheduledTimer(withTimeInterval: 1.2, repeats: true) { [weak self] _ in
            guard let self, let url = URL(string: "\(self.baseURL)/api/model/status") else { return }
            URLSession.shared.dataTask(with: url) { data, _, _ in
                guard let data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    return
                }
                let cached = (obj["cached"] as? Bool) ?? false
                let downloading = (obj["downloading"] as? Bool) ?? false
                let modelPct = (obj["percent"] as? Int) ?? 0
                let msg = (obj["message"] as? String) ?? ""
                let errStr = obj["error"] as? String

                DispatchQueue.main.async {
                    if cached {
                        self.modelPollTimer?.invalidate()
                        self.modelPollTimer = nil
                        self.installing = false
                        self.setupPercent = 100
                        self.setupError = nil
                        self.setupMessage = "本机免费 Whisper 语音引擎与模型已全部就绪！"
                        self.notifyState()
                        onReady()
                        return
                    }
                    if let errStr, !errStr.isEmpty, !downloading {
                        self.modelPollTimer?.invalidate()
                        self.modelPollTimer = nil
                        self.installing = false
                        self.setupError = errStr
                        self.setupMessage = errStr
                        self.notifyState()
                        onError(errStr)
                        return
                    }
                    let combined = 48 + Int(Double(modelPct) * 0.52)
                    self.setupPercent = max(48, min(99, combined))
                    if !msg.isEmpty {
                        self.setupMessage = msg
                    }
                    self.notifyState()
                }
            }.resume()
        }
    }

    private func launchServerProcess(
        scriptPath: String,
        workDir: String,
        onProgress: ((_ percent: Int, _ message: String) -> Void)?
    ) throws {
        let logDir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask).first!
            .appendingPathComponent("Logs/MeetingScribe", isDirectory: true)
        try FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
        let logUrl = logDir.appendingPathComponent("server.log")
        if !FileManager.default.fileExists(atPath: logUrl.path) {
            FileManager.default.createFile(atPath: logUrl.path, contents: nil)
        }
        try? self.logHandle?.close()
        let logHandle = try FileHandle(forWritingTo: logUrl)
        _ = try? logHandle.seekToEnd()
        self.logHandle = logHandle

        let pipe = Pipe()
        self.outputPipe = pipe
        self.lineBuffer = ""

        pipe.fileHandleForReading.readabilityHandler = { [weak self] fh in
            let data = fh.availableData
            guard !data.isEmpty else {
                fh.readabilityHandler = nil
                return
            }
            guard let self else { return }
            self.logLock.lock()
            try? self.logHandle?.write(contentsOf: data)
            if let chunk = String(data: data, encoding: .utf8) {
                self.lineBuffer += chunk
                let lines = self.lineBuffer.components(separatedBy: "\n")
                self.lineBuffer = lines.last ?? ""
                let completeLines = lines.dropLast()
                self.logLock.unlock()
                for line in completeLines {
                    let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                    if trimmed.hasPrefix("MS_SETUP_PROGRESS|") {
                        let parts = trimmed.split(separator: "|", maxSplits: 2).map(String.init)
                        if parts.count == 3, let pct = Int(parts[1]) {
                            DispatchQueue.main.async {
                                onProgress?(pct, parts[2])
                            }
                        }
                    }
                }
            } else {
                self.logLock.unlock()
            }
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = [scriptPath]
        proc.currentDirectoryURL = URL(fileURLWithPath: workDir)
        var env = ProcessInfo.processInfo.environment
        let extraPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = env["PATH"].map { "\(extraPath):\($0)" } ?? extraPath
        let tmpDir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("MeetingScribe/tmp", isDirectory: true)
        try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        env["TMPDIR"] = tmpDir.path
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["MEETING_SCRIBE_PARENT_PID"] = String(ProcessInfo.processInfo.processIdentifier)
        proc.environment = env
        proc.standardOutput = pipe
        proc.standardError = pipe
        try proc.run()
        self.serverProcess = proc
    }

    private func tailServerLog(maxLines: Int = 8) -> String {
        let logUrl = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask).first!
            .appendingPathComponent("Logs/MeetingScribe/server.log")
        guard let content = try? String(contentsOf: logUrl, encoding: .utf8) else { return "" }
        let lines = content.components(separatedBy: .newlines).filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
        return lines.suffix(maxLines).joined(separator: "\n")
    }

    private func pollUntilReady(
        deadline: Date,
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        if let proc = serverProcess, !proc.isRunning {
            let tail = tailServerLog()
            let detail = tail.isEmpty ? "请检查 ~/Library/Logs/MeetingScribe/server.log" : "最近日志：\n\(tail)"
            DispatchQueue.main.async {
                onError("本地转写引擎启动异常退出（退出码 \(proc.terminationStatus)）。\(detail)")
            }
            return
        }

        checkHealth { [weak self] ok, nativeSupport in
            guard let self else { return }
            if ok && nativeSupport {
                DispatchQueue.main.async { onReady() }
                return
            }
            if Date() >= deadline {
                DispatchQueue.main.async {
                    onError("等待本地 MLX Whisper 引擎就绪超时，请检查网络连接或查看 ~/Library/Logs/MeetingScribe/server.log")
                }
                return
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.6) {
                self.pollUntilReady(deadline: deadline, onReady: onReady, onError: onError)
            }
        }
    }

    func shutdownEngineCleanly() {
        modelPollTimer?.invalidate()
        modelPollTimer = nil
        outputPipe?.fileHandleForReading.readabilityHandler = nil
        outputPipe = nil

        if let proc = serverProcess {
            if proc.isRunning {
                proc.terminate()
                let deadline = Date().addingTimeInterval(1.5)
                while proc.isRunning && Date() < deadline {
                    Thread.sleep(forTimeInterval: 0.05)
                }
                if proc.isRunning {
                    kill(proc.processIdentifier, SIGKILL)
                }
            }
            serverProcess = nil
        } else if let url = URL(string: "\(baseURL)/api/shutdown") {
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.timeoutInterval = 0.5
            let sem = DispatchSemaphore(value: 0)
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = 0.5
            config.timeoutIntervalForResource = 0.5
            let session = URLSession(configuration: config)
            session.dataTask(with: req) { _, _, _ in
                sem.signal()
            }.resume()
            _ = sem.wait(timeout: .now() + 0.6)
            session.invalidateAndCancel()
        }
        engineReady = false
        logLock.lock()
        try? logHandle?.close()
        logHandle = nil
        logLock.unlock()
    }
}
