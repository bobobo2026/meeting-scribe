import AppKit
import Foundation
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKUIDelegate, WKNavigationDelegate {
    private let recorder = NativeDualRecorder()
    private let tmMonitor = TencentMeetingMonitor()
    private let backend = BackendManager()

    private var mainWindow: NSWindow?
    private var webView: WKWebView?
    private var isWebLoaded = false

    private var statusItem: NSStatusItem?
    private var tmMenuItem: NSMenuItem?
    private var startMenuItem: NSMenuItem?
    private var pauseMenuItem: NSMenuItem?
    private var stopMenuItem: NSMenuItem?
    private var autoRecordMenuItem: NSMenuItem?
    private var progressMenuItem: NSMenuItem?

    private var processingPercent: Int? = nil
    private var processingLabel: String = ""
    private var stateBroadcastTimer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApplication.shared.setActivationPolicy(.regular)
        setupApplicationMenu()
        setupStatusBar()
        setupMainWindow()
        setupMonitors()

        backend.ensureRunning(
            onReady: { [weak self] in
                self?.loadStudioPage()
            },
            onError: { [weak self] msg in
                self?.showErrorPlaceholder(message: msg)
            }
        )
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        stateBroadcastTimer?.invalidate()
        tmMonitor.stop()
        if recorder.currentSnapshot().isRecording {
            _ = recorder.stop()
        }
        backend.shutdownIfOwned()
    }

    private func setupApplicationMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(NSMenuItem(title: "打开工作台窗口", action: #selector(menuOpenWindow), keyEquivalent: "0"))
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(NSMenuItem(title: "退出腾讯会议纪要助手", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        appMenuItem.submenu = appMenu

        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(NSMenuItem(title: "撤销", action: Selector(("undo:")), keyEquivalent: "z"))
        editMenu.addItem(NSMenuItem(title: "重做", action: Selector(("redo:")), keyEquivalent: "Z"))
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(NSMenuItem(title: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x"))
        editMenu.addItem(NSMenuItem(title: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c"))
        editMenu.addItem(NSMenuItem(title: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v"))
        editMenu.addItem(NSMenuItem(title: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a"))
        editMenuItem.submenu = editMenu

        let winMenuItem = NSMenuItem()
        mainMenu.addItem(winMenuItem)
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(NSMenuItem(title: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m"))
        winMenu.addItem(NSMenuItem(title: "关闭窗口（保持后台）", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w"))
        winMenuItem.submenu = winMenu

        NSApplication.shared.mainMenu = mainMenu
    }

    private func setupStatusBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "🎙️ 纪要"
        item.button?.font = NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .medium)

        let menu = NSMenu()

        let tmItem = NSMenuItem(title: "腾讯会议：未运行", action: nil, keyEquivalent: "")
        tmItem.isEnabled = false
        menu.addItem(tmItem)
        self.tmMenuItem = tmItem

        let progItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        progItem.isEnabled = false
        progItem.isHidden = true
        menu.addItem(progItem)
        self.progressMenuItem = progItem

        menu.addItem(NSMenuItem.separator())

        let startItem = NSMenuItem(title: "● 开始双轨录音（我 + 腾讯会议）", action: #selector(menuStartRecording), keyEquivalent: "")
        startItem.target = self
        menu.addItem(startItem)
        self.startMenuItem = startItem

        let pauseItem = NSMenuItem(title: "⏸ 暂停录音", action: #selector(menuTogglePause), keyEquivalent: "")
        pauseItem.target = self
        pauseItem.isHidden = true
        menu.addItem(pauseItem)
        self.pauseMenuItem = pauseItem

        let stopItem = NSMenuItem(title: "■ 结束录音并生成纪要", action: #selector(menuStopRecording), keyEquivalent: "")
        stopItem.target = self
        stopItem.isHidden = true
        menu.addItem(stopItem)
        self.stopMenuItem = stopItem

        menu.addItem(NSMenuItem.separator())

        let autoItem = NSMenuItem(title: "⚡ 进腾讯会议自动开录", action: #selector(menuToggleAutoRecord), keyEquivalent: "")
        autoItem.target = self
        autoItem.state = tmMonitor.autoRecordEnabled ? .on : .off
        menu.addItem(autoItem)
        self.autoRecordMenuItem = autoItem

        menu.addItem(NSMenuItem.separator())

        let openItem = NSMenuItem(title: "🖥 打开主工作台窗口", action: #selector(menuOpenWindow), keyEquivalent: "")
        openItem.target = self
        menu.addItem(openItem)

        menu.addItem(NSMenuItem(title: "退出腾讯会议纪要助手", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))

        item.menu = menu
        self.statusItem = item
    }

    private func setupMainWindow() {
        let config = WKWebViewConfiguration()
        let userContent = WKUserContentController()
        userContent.add(self, name: "nativeBridge")
        let injectScript = WKUserScript(
            source: "window.__MEETING_SCRIBE_NATIVE__ = true;",
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        userContent.addUserScript(injectScript)
        config.userContentController = userContent

        let wv = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 840), configuration: config)
        wv.uiDelegate = self
        wv.navigationDelegate = self
        wv.setValue(false, forKey: "drawsBackground")
        self.webView = wv

        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 840),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "腾讯会议纪要助手"
        win.minSize = NSSize(width: 960, height: 640)
        win.appearance = NSAppearance(named: .darkAqua)
        win.backgroundColor = NSColor(red: 7.0 / 255.0, green: 11.0 / 255.0, blue: 20.0 / 255.0, alpha: 1.0)
        win.center()
        win.contentView = wv
        win.delegate = self

        showLoadingPlaceholder()
        win.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        self.mainWindow = win
    }

    private func showLoadingPlaceholder() {
        let html = """
        <!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><style>
        body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
        background:#070b14;color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;gap:12px;}
        .dot{width:14px;height:14px;border-radius:50%;background:#10b981;box-shadow:0 0 18px #10b981;}
        p{color:#94a3b8;font-size:13px;margin:0;}
        </style></head><body><div class="dot"></div><h2>腾讯会议纪要助手</h2><p>正在唤醒本地 MLX Whisper 转写分析引擎，请稍候...</p></body></html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    private func showErrorPlaceholder(message: String) {
        let escaped = message
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
        let html = """
        <!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><style>
        body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
        background:#070b14;color:#fecaca;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;gap:12px;padding:32px;text-align:center;}
        p{color:#cbd5e1;font-size:13px;max-width:560px;line-height:1.6;}
        </style></head><body><h2>本地引擎启动失败</h2><p>\(escaped)</p></body></html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    private func loadStudioPage() {
        guard let url = URL(string: "http://127.0.0.1:8765/app/studio.html") else { return }
        webView?.load(URLRequest(url: url))
    }

    private func showMainWindow() {
        mainWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView.url?.host == "127.0.0.1" {
            isWebLoaded = true
            pushTencentMeetingStatus()
            updateMenuBarUI()
        }
    }

    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        if let win = mainWindow {
            panel.beginSheetModal(for: win) { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        } else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
        }
    }

    private func setupMonitors() {
        tmMonitor.isRecordingProvider = { [weak self] in
            self?.recorder.currentSnapshot().isRecording ?? false
        }
        tmMonitor.isAutoStartedRecordingProvider = { [weak self] in
            let snap = self?.recorder.currentSnapshot()
            return (snap?.isRecording ?? false) && (snap?.autoStarted ?? false)
        }
        tmMonitor.onStateChange = { [weak self] _ in
            DispatchQueue.main.async {
                self?.updateMenuBarUI()
                self?.pushTencentMeetingStatus()
            }
        }
        tmMonitor.onAutoStartRequested = { [weak self] in
            DispatchQueue.main.async {
                self?.startRecordingInternal(mode: "dual", title: Self.defaultMeetingTitle(), autoStarted: true, completion: nil)
            }
        }
        tmMonitor.onAutoStopRequested = { [weak self] in
            DispatchQueue.main.async {
                self?.stopRecordingExternal()
            }
        }
        tmMonitor.start()

        stateBroadcastTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.updateMenuBarUI()
            if self.recorder.currentSnapshot().isRecording {
                self.pushRecorderState()
            }
        }
    }

    private static func defaultMeetingTitle() -> String {
        let comp = Calendar.current.dateComponents([.month, .day, .hour, .minute], from: Date())
        let m = comp.month ?? 1
        let d = comp.day ?? 1
        let h = String(format: "%02d", comp.hour ?? 0)
        let min = String(format: "%02d", comp.minute ?? 0)
        return "腾讯会议纪要_\(m)月\(d)日_\(h)\(min)"
    }

    private static func formatMmSs(_ seconds: Double) -> String {
        let safe = max(0, Int(seconds.rounded()))
        return String(format: "%02d:%02d", safe / 60, safe % 60)
    }

    private func updateMenuBarUI() {
        let snap = recorder.currentSnapshot()
        let tmState = tmMonitor.currentState()

        if snap.isRecording {
            let t = Self.formatMmSs(snap.elapsedSec)
            statusItem?.button?.title = snap.isPaused ? "⏸ \(t)" : "🔴 \(t)"
        } else if let pct = processingPercent {
            statusItem?.button?.title = "⏳ \(pct)%"
        } else if tmState == .inMeeting {
            statusItem?.button?.title = "🎙️ 会议中"
        } else {
            statusItem?.button?.title = "🎙️ 纪要"
        }

        if let pct = processingPercent {
            progressMenuItem?.title = "⏳ \(processingLabel) (\(pct)%)"
            progressMenuItem?.isHidden = false
        } else {
            progressMenuItem?.isHidden = true
        }

        switch tmState {
        case .notRunning:
            tmMenuItem?.title = "腾讯会议：未运行"
        case .standby:
            tmMenuItem?.title = "腾讯会议：已打开（待机）"
        case .inMeeting:
            tmMenuItem?.title = "🟢 腾讯会议：通话中"
        }

        startMenuItem?.isHidden = snap.isRecording
        pauseMenuItem?.isHidden = !snap.isRecording
        stopMenuItem?.isHidden = !snap.isRecording
        pauseMenuItem?.title = snap.isPaused ? "▶ 继续录音" : "⏸ 暂停录音"
        autoRecordMenuItem?.state = tmMonitor.autoRecordEnabled ? .on : .off
    }

    @objc private func menuOpenWindow() {
        showMainWindow()
    }

    @objc private func menuStartRecording() {
        startRecordingInternal(mode: "dual", title: Self.defaultMeetingTitle(), autoStarted: false, completion: nil)
    }

    @objc private func menuTogglePause() {
        let snap = recorder.currentSnapshot()
        guard snap.isRecording else { return }
        if snap.isPaused {
            recorder.resume()
        } else {
            recorder.pause()
        }
        updateMenuBarUI()
        pushRecorderState()
    }

    @objc private func menuStopRecording() {
        stopRecordingExternal()
    }

    @objc private func menuToggleAutoRecord() {
        tmMonitor.autoRecordEnabled.toggle()
        updateMenuBarUI()
        pushTencentMeetingStatus()
    }

    private func startRecordingInternal(
        mode: String,
        title: String,
        autoStarted: Bool,
        completion: ((Result<String, Error>) -> Void)?
    ) {
        recorder.start(mode: mode, title: title, autoStarted: autoStarted) { [weak self] result in
            DispatchQueue.main.async {
                guard let self else { return }
                switch result {
                case .success(let sid):
                    self.updateMenuBarUI()
                    self.pushRecorderState()
                    if completion == nil {
                        self.pushEvent([
                            "type": "recording_started",
                            "sessionId": sid,
                            "title": title,
                            "mode": mode,
                        ])
                    }
                    completion?(.success(sid))
                case .failure(let err):
                    self.updateMenuBarUI()
                    if completion == nil {
                        self.pushEvent([
                            "type": "recorder_error",
                            "message": err.localizedDescription,
                        ])
                        self.showMainWindow()
                    }
                    completion?(.failure(err))
                }
            }
        }
    }

    private func stopRecordingExternal() {
        guard let info = recorder.stop() else { return }
        updateMenuBarUI()
        pushRecorderState()
        showMainWindow()
        pushEvent([
            "type": "recording_stopped",
            "sessionId": info.sessionId,
            "durationSec": info.durationSec,
            "title": info.title,
            "mode": info.mode,
        ])
    }

    // MARK: - WKScriptMessageHandler

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "nativeBridge",
              let body = message.body as? [String: Any],
              let reqId = body["id"] as? String,
              let action = body["action"] as? String else {
            return
        }
        let payload = (body["payload"] as? [String: Any]) ?? [:]

        switch action {
        case "getStatus":
            let snap = recorder.currentSnapshot()
            replyBridge(id: reqId, ok: true, data: [
                "isRecording": snap.isRecording,
                "isPaused": snap.isPaused,
                "sessionId": snap.sessionId as Any,
                "mode": snap.mode,
                "title": snap.title,
                "elapsedSec": snap.elapsedSec,
                "tencentMeetingState": tmMonitor.currentState().rawValue,
                "autoRecord": tmMonitor.autoRecordEnabled,
            ])

        case "startRecording":
            let mode = (payload["mode"] as? String) ?? "dual"
            let title = (payload["title"] as? String) ?? Self.defaultMeetingTitle()
            startRecordingInternal(mode: mode, title: title, autoStarted: false) { [weak self] result in
                switch result {
                case .success(let sid):
                    self?.replyBridge(id: reqId, ok: true, data: ["sessionId": sid])
                case .failure(let err):
                    self?.replyBridge(id: reqId, ok: false, data: nil, errorMsg: err.localizedDescription)
                }
            }

        case "pauseRecording":
            recorder.pause()
            updateMenuBarUI()
            pushRecorderState()
            replyBridge(id: reqId, ok: true, data: ["paused": true])

        case "resumeRecording":
            recorder.resume()
            updateMenuBarUI()
            pushRecorderState()
            replyBridge(id: reqId, ok: true, data: ["paused": false])

        case "stopRecording":
            guard let info = recorder.stop() else {
                replyBridge(id: reqId, ok: false, data: nil, errorMsg: "当前未在录音")
                return
            }
            updateMenuBarUI()
            pushRecorderState()
            replyBridge(id: reqId, ok: true, data: [
                "sessionId": info.sessionId,
                "durationSec": info.durationSec,
                "title": info.title,
                "mode": info.mode,
            ])

        case "setAutoRecord":
            let enabled = (payload["enabled"] as? Bool) ?? false
            tmMonitor.autoRecordEnabled = enabled
            updateMenuBarUI()
            pushTencentMeetingStatus()
            replyBridge(id: reqId, ok: true, data: ["autoRecord": enabled])

        case "saveFile":
            let filename = (payload["filename"] as? String) ?? "会议纪要.md"
            let textContent = payload["textContent"] as? String
            let sessionId = payload["sessionId"] as? String
            handleSaveFile(reqId: reqId, filename: filename, textContent: textContent, sessionId: sessionId)

        case "setProcessingProgress":
            let active = (payload["active"] as? Bool) ?? false
            let percent = (payload["percent"] as? Int) ?? Int((payload["percent"] as? Double) ?? 0)
            let label = (payload["label"] as? String) ?? "转写中"
            if active {
                processingPercent = max(0, min(100, percent))
                processingLabel = label
            } else {
                processingPercent = nil
                processingLabel = ""
            }
            updateMenuBarUI()
            replyBridge(id: reqId, ok: true, data: ["ok": true])

        default:
            replyBridge(id: reqId, ok: false, data: nil, errorMsg: "未知的原生操作: \(action)")
        }
    }

    private func handleSaveFile(reqId: String, filename: String, textContent: String?, sessionId: String?) {
        let panel = NSSavePanel()
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        panel.nameFieldStringValue = filename
        panel.canCreateDirectories = true

        let finishSave: (NSApplication.ModalResponse) -> Void = { [weak self] resp in
            guard let self else { return }
            guard resp == .OK, let destUrl = panel.url else {
                self.replyBridge(id: reqId, ok: true, data: ["saved": false])
                return
            }
            do {
                if let textContent {
                    try textContent.write(to: destUrl, atomically: true, encoding: .utf8)
                    self.replyBridge(id: reqId, ok: true, data: ["saved": true, "path": destUrl.path])
                    return
                }
                if let sessionId {
                    let dir = NativeDualRecorder.recordingsRootDir.appendingPathComponent(sessionId, isDirectory: true)
                    let candidates = ["mixed.wav", "remote.wav", "mic.wav"].map { dir.appendingPathComponent($0) }
                    guard let srcUrl = candidates.first(where: { FileManager.default.fileExists(atPath: $0.path) }) else {
                        self.replyBridge(id: reqId, ok: false, data: nil, errorMsg: "未找到对应的音频文件")
                        return
                    }
                    let fm = FileManager.default
                    if fm.fileExists(atPath: destUrl.path) {
                        try fm.removeItem(at: destUrl)
                    }
                    try fm.copyItem(at: srcUrl, to: destUrl)
                    self.replyBridge(id: reqId, ok: true, data: ["saved": true, "path": destUrl.path])
                    return
                }
                self.replyBridge(id: reqId, ok: false, data: nil, errorMsg: "缺少导出内容或录音会话 ID")
            } catch {
                self.replyBridge(id: reqId, ok: false, data: nil, errorMsg: "保存文件失败：\(error.localizedDescription)")
            }
        }

        if let win = mainWindow, win.isVisible {
            panel.beginSheetModal(for: win, completionHandler: finishSave)
        } else {
            finishSave(panel.runModal())
        }
    }

    private func pushRecorderState() {
        let snap = recorder.currentSnapshot()
        pushEvent([
            "type": "recorder_state",
            "isRecording": snap.isRecording,
            "isPaused": snap.isPaused,
            "sessionId": snap.sessionId ?? NSNull(),
            "mode": snap.mode,
            "title": snap.title,
            "elapsedSec": snap.elapsedSec,
            "micLevel": Double(snap.micLevel),
            "remoteLevel": Double(snap.remoteLevel),
        ])
    }

    private func pushTencentMeetingStatus() {
        pushEvent([
            "type": "tencent_meeting_status",
            "state": tmMonitor.currentState().rawValue,
            "autoRecord": tmMonitor.autoRecordEnabled,
        ])
    }

    private func replyBridge(id: String, ok: Bool, data: Any?, errorMsg: String? = nil) {
        let idJSON = jsonLiteral(id) ?? "\"\""
        let dataJSON = data.flatMap { jsonLiteral($0) } ?? "null"
        let errJSON = errorMsg.flatMap { jsonLiteral($0) } ?? "null"
        let js = "window.__onNativeBridgeResponse && window.__onNativeBridgeResponse(\(idJSON), \(ok ? "true" : "false"), \(dataJSON), \(errJSON));"
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    private func pushEvent(_ payload: [String: Any]) {
        guard isWebLoaded, let json = jsonLiteral(payload) else { return }
        let js = "window.__onNativeEvent && window.__onNativeEvent(\(json));"
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    private func jsonLiteral(_ value: Any) -> String? {
        if let str = value as? String {
            guard let data = try? JSONSerialization.data(withJSONObject: [str], options: []),
                  let arrStr = String(data: data, encoding: .utf8),
                  arrStr.count >= 2 else {
                return nil
            }
            return String(arrStr.dropFirst().dropLast())
        }
        guard JSONSerialization.isValidJSONObject(value),
              let data = try? JSONSerialization.data(withJSONObject: value, options: []),
              let str = String(data: data, encoding: .utf8) else {
            return nil
        }
        return str
    }
}
