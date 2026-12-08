import Foundation

final class BackendManager {
    private var serverProcess: Process?
    private let baseURL = "http://127.0.0.1:8765"

    private var projectRoot: String? {
        if let root = Bundle.main.infoDictionary?["MSProjectRoot"] as? String,
           !root.isEmpty,
           root != "__PROJECT_ROOT__",
           FileManager.default.fileExists(atPath: root) {
            return root
        }
        return nil
    }

    func checkHealth(completion: @escaping (_ ok: Bool, _ nativeSupport: Bool) -> Void) {
        guard let url = URL(string: "\(baseURL)/health") else {
            completion(false, false)
            return
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: req) { data, response, _ in
            guard let http = response as? HTTPURLResponse,
                  http.statusCode == 200,
                  let data,
                  let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (json["status"] as? String) == "ok" else {
                completion(false, false)
                return
            }
            let native = (json["nativeSupport"] as? Bool) ?? false
            completion(true, native)
        }.resume()
    }

    func ensureRunning(
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        checkHealth { [weak self] ok, nativeSupport in
            guard let self else { return }
            if ok && nativeSupport {
                DispatchQueue.main.async { onReady() }
                return
            }

            if ok && !nativeSupport {
                DispatchQueue.main.async {
                    onError("检测到端口 8765 正在运行旧版本本地引擎（缺少原生直录接口）。请先运行项目 ./scripts/start-native-app.sh 重启引擎。")
                }
                return
            }

            guard let root = self.projectRoot else {
                DispatchQueue.main.async {
                    onError("未找到项目路径 MSProjectRoot，无法自动拉起本地转写引擎。请先运行 ./scripts/start-server.sh。")
                }
                return
            }

            let startScript = "\(root)/scripts/start-server.sh"
            guard FileManager.default.fileExists(atPath: startScript) else {
                DispatchQueue.main.async {
                    onError("未找到启动脚本：\(startScript)")
                }
                return
            }

            do {
                try self.launchServerProcess(scriptPath: startScript, rootPath: root)
                self.pollUntilReady(deadline: Date().addingTimeInterval(35.0), onReady: onReady, onError: onError)
            } catch {
                DispatchQueue.main.async {
                    onError("启动本地引擎失败：\(error.localizedDescription)")
                }
            }
        }
    }

    private func launchServerProcess(scriptPath: String, rootPath: String) throws {
        let logDir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask).first!
            .appendingPathComponent("Logs/MeetingScribe", isDirectory: true)
        try FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
        let logUrl = logDir.appendingPathComponent("server.log")
        FileManager.default.createFile(atPath: logUrl.path, contents: nil)
        let logHandle = try FileHandle(forWritingTo: logUrl)
        _ = try? logHandle.seekToEnd()

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = [scriptPath]
        proc.currentDirectoryURL = URL(fileURLWithPath: rootPath)
        var env = ProcessInfo.processInfo.environment
        let extraPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = env["PATH"].map { "\(extraPath):\($0)" } ?? extraPath
        let tmpDir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("MeetingScribe/tmp", isDirectory: true)
        try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        env["TMPDIR"] = tmpDir.path
        proc.environment = env
        proc.standardOutput = logHandle
        proc.standardError = logHandle
        try proc.run()
        self.serverProcess = proc
    }

    private func pollUntilReady(
        deadline: Date,
        onReady: @escaping () -> Void,
        onError: @escaping (String) -> Void
    ) {
        checkHealth { [weak self] ok, nativeSupport in
            guard let self else { return }
            if ok && nativeSupport {
                DispatchQueue.main.async { onReady() }
                return
            }
            if Date() >= deadline {
                DispatchQueue.main.async {
                    onError("等待本地 MLX Whisper 引擎就绪超时，请查看 ~/Library/Logs/MeetingScribe/server.log")
                }
                return
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.5) {
                self.pollUntilReady(deadline: deadline, onReady: onReady, onError: onError)
            }
        }
    }

    func shutdownIfOwned() {
        if let proc = serverProcess, proc.isRunning {
            proc.terminate()
        }
        serverProcess = nil
    }
}
