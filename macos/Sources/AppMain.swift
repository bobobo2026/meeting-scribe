import AppKit
import Foundation
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKUIDelegate, WKNavigationDelegate {
    private let recorder = NativeDualRecorder()
    private let tmMonitor = TencentMeetingMonitor()
    private let backend = BackendManager()
    private let updater = UpdateManager()
    private let localWeb = LocalWebServer()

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
    private var updateMenuItem: NSMenuItem?
    private var versionMenuItem: NSMenuItem?

    private var processingPercent: Int? = nil
    private var processingLabel: String = ""
    private var stateBroadcastTimer: Timer?
    private var periodicUpdateTimer: Timer?
    private var sigtermSource: DispatchSourceSignal?
    private var didFallbackToLocalWeb = false
    private var promptedBackgroundReadyVersion: String? = nil

    private var studioRemoteURL: URL? {
        if let envUrl = ProcessInfo.processInfo.environment["MEETING_SCRIBE_STUDIO_URL"],
           !envUrl.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           let u = URL(string: envUrl.trimmingCharacters(in: .whitespacesAndNewlines)) {
            return u
        }
        if let plistUrl = Bundle.main.infoDictionary?["MSStudioURL"] as? String,
           !plistUrl.isEmpty,
           !plistUrl.hasPrefix("__"),
           let u = URL(string: plistUrl) {
            return u
        }
        return URL(string: "https://spacebit.cn/meeting-scribe/app/studio.html")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApplication.shared.setActivationPolicy(.regular)
        setupSigtermHandler()
        setupApplicationMenu()
        setupStatusBar()
        setupMainWindow()
        setupMonitors()
        setupUpdater()

        backend.onEngineStateChange = { [weak self] snap in
            self?.pushLocalEngineState(snap)
        }
        // Start local HTTP static server (127.0.0.1:8766) in ~2ms so WKWebView has zero HTTPS->HTTP mixed-content
        // blocking when talking to local Whisper (127.0.0.1:8765), while syncing latest cloud UI assets.
        localWeb.start(preferredPort: 8766)
        if let remoteUrl = studioRemoteURL {
            localWeb.syncFromCloud(studioRemoteURL: remoteUrl, timeout: 1.5) { [weak self] _ in
                self?.loadStudioPage()
            }
        } else {
            loadStudioPage()
        }
        // Silently wake local engine in background only if already installed on this Mac.
        backend.startSilentlyIfInstalled()

        DispatchQueue.main.asyncAfter(deadline: .now() + 4.0) { [weak self] in
            self?.updater.checkForUpdates(userInitiated: false)
        }
        startPeriodicUpdateTimer()
    }

    private func startPeriodicUpdateTimer() {
        periodicUpdateTimer?.invalidate()
        let timer = Timer.scheduledTimer(withTimeInterval: 2 * 3600, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.updater.checkForUpdates(userInitiated: false)
            if let remoteUrl = self.studioRemoteURL {
                self.localWeb.syncFromCloud(studioRemoteURL: remoteUrl, timeout: 5.0) { [weak self] didChange in
                    if didChange {
                        self?.pushEvent(["type": "web_ui_updated"])
                    }
                }
            }
        }
        timer.tolerance = 60
        periodicUpdateTimer = timer
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        updater.checkIfStale(minIntervalSeconds: 2 * 3600)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        sigtermSource?.cancel()
        sigtermSource = nil
        stopStateBroadcastTimer()
        periodicUpdateTimer?.invalidate()
        periodicUpdateTimer = nil
        tmMonitor.stop()
        if recorder.currentSnapshot().isRecording {
            _ = recorder.stop()
        }
        webView?.stopLoading()
        webView?.configuration.userContentController.removeScriptMessageHandler(forName: "nativeBridge")
        localWeb.stop()
        backend.shutdownEngineCleanly()
    }

    private func setupSigtermHandler() {
        signal(SIGTERM, SIG_IGN)
        let src = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        src.setEventHandler {
            NSApplication.shared.terminate(nil)
        }
        src.resume()
        self.sigtermSource = src
    }

    private func setupApplicationMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        let openAppItem = NSMenuItem(title: "打开工作台窗口", action: #selector(menuOpenWindow), keyEquivalent: "0")
        openAppItem.target = self
        appMenu.addItem(openAppItem)
        let checkAppItem = NSMenuItem(title: "检查更新…", action: #selector(menuCheckForUpdates), keyEquivalent: "")
        checkAppItem.target = self
        appMenu.addItem(checkAppItem)
        let verAppItem = NSMenuItem(title: "当前版本 v\(updater.currentVersion)", action: nil, keyEquivalent: "")
        verAppItem.isEnabled = false
        appMenu.addItem(verAppItem)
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
        winMenu.addItem(NSMenuItem(title: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w"))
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

        let hideItem = NSMenuItem(title: "🙈 隐藏主窗口（保留菜单栏）", action: #selector(menuHideWindow), keyEquivalent: "")
        hideItem.target = self
        menu.addItem(hideItem)

        menu.addItem(NSMenuItem.separator())

        let updItem = NSMenuItem(title: "🔄 检查更新…", action: #selector(menuCheckForUpdates), keyEquivalent: "")
        updItem.target = self
        menu.addItem(updItem)
        self.updateMenuItem = updItem

        let verItem = NSMenuItem(title: "当前版本 v\(updater.currentVersion)", action: nil, keyEquivalent: "")
        verItem.isEnabled = false
        menu.addItem(verItem)
        self.versionMenuItem = verItem

        menu.addItem(NSMenuItem.separator())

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
        background:#070b14;color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;gap:14px;padding:32px;box-sizing:border-box;}
        .dot{width:14px;height:14px;border-radius:50%;background:#10b981;box-shadow:0 0 18px #10b981;}
        h2{margin:0;font-size:20px;font-weight:700;}
        .ver{color:#64748b;font-size:12px;margin-top:-8px;}
        .bar-wrap{width:340px;max-width:85vw;height:8px;background:#111827;border:1px solid #1f2937;border-radius:999px;overflow:hidden;}
        .bar-fill{height:100%;width:12%;background:linear-gradient(90deg,#10b981,#38bdf8);border-radius:999px;transition:width 0.35s ease;}
        #setupMsg{color:#94a3b8;font-size:13px;margin:0;text-align:center;max-width:460px;line-height:1.6;}
        #setupPct{color:#34d399;font-size:12px;font-weight:700;font-variant-numeric:tabular-nums;}
        </style></head><body>
        <div class="dot"></div>
        <h2>腾讯会议纪要助手</h2>
        <div class="ver">v\(updater.currentVersion) · 本地纯音频双轨转写</div>
        <div class="bar-wrap"><div id="setupFill" class="bar-fill"></div></div>
        <div id="setupPct">启动中...</div>
        <p id="setupMsg">正在唤醒本地 MLX Whisper 转写分析引擎，请稍候...</p>
        </body></html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    private func updateLoadingPlaceholder(percent: Int, message: String) {
        guard !isWebLoaded else { return }
        let safePct = max(5, min(98, percent))
        let msgLit = jsonLiteral(message) ?? "\"正在初始化...\""
        let js = """
        (function(){
          var f=document.getElementById('setupFill');
          var m=document.getElementById('setupMsg');
          var p=document.getElementById('setupPct');
          if(f) f.style.width='\(safePct)%';
          if(m) m.textContent=\(msgLit);
          if(p) p.textContent='\(safePct)%';
        })();
        """
        webView?.evaluateJavaScript(js, completionHandler: nil)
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
        didFallbackToLocalWeb = false
        if let localStudio = localWeb.studioURL {
            var req = URLRequest(url: localStudio)
            req.cachePolicy = .reloadIgnoringLocalCacheData
            webView?.load(req)
            return
        }
        loadOfflineFallbackStudio()
    }

    private func loadOfflineFallbackStudio() {
        guard !didFallbackToLocalWeb else { return }
        didFallbackToLocalWeb = true
        if backend.currentEngineSnapshot().engineRunning,
           let localUrl = URL(string: "http://127.0.0.1:8765/app/studio.html") {
            webView?.load(URLRequest(url: localUrl))
            return
        }
        if let webDir = Bundle.main.resourceURL?.appendingPathComponent("web", isDirectory: true) {
            let studioFile = webDir.appendingPathComponent("studio.html")
            if FileManager.default.fileExists(atPath: studioFile.path) {
                webView?.loadFileURL(studioFile, allowingReadAccessTo: webDir)
                return
            }
        }
        if let localUrl = URL(string: "http://127.0.0.1:8765/app/studio.html") {
            webView?.load(URLRequest(url: localUrl))
        }
    }

    private func showMainWindow() {
        mainWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if recorder.currentSnapshot().isRecording || processingPercent != nil {
            sender.orderOut(nil)
            return false
        }
        DispatchQueue.main.async {
            NSApplication.shared.terminate(nil)
        }
        return true
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        let host = webView.url?.host ?? ""
        let path = webView.url?.path ?? ""
        if host == "127.0.0.1" || host == "spacebit.cn" || path.hasSuffix("/studio.html") {
            isWebLoaded = true
            pushTencentMeetingStatus()
            pushUpdateStatus()
            pushLocalEngineState(backend.currentEngineSnapshot())
            updateMenuBarUI()
            if recorder.currentSnapshot().isRecording {
                pushRecorderState()
            }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        loadOfflineFallbackStudio()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        if !isWebLoaded {
            loadOfflineFallbackStudio()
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
        updateMenuBarUI()
    }

    private func setupUpdater() {
        updater.isBusyRecordingProvider = { [weak self] in
            self?.recorder.currentSnapshot().isRecording ?? false
        }
        updater.onStateChange = { [weak self] snap in
            guard let self else { return }
            self.updateMenuBarUI()
            self.pushUpdateStatus()
            // If window is hidden in menu bar when silent update becomes ready (and not busy), bring forward to confirm restart
            if snap.phase == .readyToRestart,
               let readyVer = snap.readyVersion,
               self.promptedBackgroundReadyVersion != readyVer,
               !self.recorder.currentSnapshot().isRecording,
               self.processingPercent == nil,
               self.mainWindow?.isVisible != true {
                self.promptedBackgroundReadyVersion = readyVer
                self.presentReadyToRestartAlert(snap: snap)
            }
        }
        updater.onWillTerminateForUpdate = {
            NSApplication.shared.terminate(nil)
        }
    }

    private func startStateBroadcastTimer() {
        stateBroadcastTimer?.invalidate()
        let timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            guard let self else { return }
            let snap = self.recorder.currentSnapshot()
            if !snap.isRecording {
                self.stopStateBroadcastTimer()
                self.updateMenuBarUI()
                return
            }
            self.updateMenuBarUI()
            self.pushRecorderState()
        }
        timer.tolerance = 0.05
        stateBroadcastTimer = timer
    }

    private func stopStateBroadcastTimer() {
        stateBroadcastTimer?.invalidate()
        stateBroadcastTimer = nil
    }

    private static func defaultMeetingTitle() -> String {
        let comp = Calendar.current.dateComponents([.month, .day, .hour, .minute], from: Date())
        let m = comp.month ?? 1
        let d = comp.day ?? 1
        let h = String(format: "%02d", comp.hour ?? 0)
        let min = String(format: "%02d", comp.minute ?? 0)
        return "\(m)月\(d)日 \(h):\(min) 会议"
    }

    private static func formatMmSs(_ seconds: Double) -> String {
        let safe = max(0, Int(seconds.rounded()))
        return String(format: "%02d:%02d", safe / 60, safe % 60)
    }

    private func updateMenuBarUI() {
        let snap = recorder.currentSnapshot()
        let tmState = tmMonitor.currentState()
        let updSnap = updater.currentSnapshot()

        if snap.isRecording {
            let t = Self.formatMmSs(snap.elapsedSec)
            statusItem?.button?.title = snap.isPaused ? "⏸ \(t)" : "🔴 \(t)"
        } else if updSnap.phase == .downloading {
            statusItem?.button?.title = "⬇️ \(updSnap.downloadProgress)%"
        } else if updSnap.phase == .verifying || updSnap.phase == .installing {
            statusItem?.button?.title = "⬇️ 升级中"
        } else if let pct = processingPercent {
            statusItem?.button?.title = "⏳ \(pct)%"
        } else if tmState == .inMeeting {
            statusItem?.button?.title = "🎙️ 会议中"
        } else if updSnap.phase == .readyToRestart {
            statusItem?.button?.title = "🎙️ 纪要 · 待重启"
        } else if updSnap.phase == .available {
            statusItem?.button?.title = "🎙️ 纪要 · 新版"
        } else {
            statusItem?.button?.title = "🎙️ 纪要"
        }

        switch updSnap.phase {
        case .readyToRestart:
            updateMenuItem?.title = "✨ 新版本 v\(updSnap.readyVersion ?? updSnap.latestVersion ?? "") 已就绪（点击立即重启）"
        case .available:
            updateMenuItem?.title = "⬆️ 发现新版本 v\(updSnap.latestVersion ?? "")（立即更新）"
        case .checking:
            updateMenuItem?.title = "🔄 正在检查更新..."
        case .downloading:
            updateMenuItem?.title = "⬇️ 正在下载更新 (\(updSnap.downloadProgress)%)..."
        case .verifying, .installing:
            updateMenuItem?.title = "⚙️ 正在校验并安装更新..."
        default:
            updateMenuItem?.title = "🔄 检查更新…"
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

    @objc private func menuHideWindow() {
        mainWindow?.orderOut(nil)
    }

    @objc private func menuCheckForUpdates() {
        let cur = updater.currentSnapshot()
        if cur.phase == .readyToRestart {
            presentReadyToRestartAlert(snap: cur)
            return
        }
        if cur.phase == .available {
            presentUpdateConfirmationAlert(snap: cur)
            return
        }
        showMainWindow()
        updater.checkForUpdates(userInitiated: true) { [weak self] snap in
            guard let self else { return }
            if snap.phase == .readyToRestart {
                self.presentReadyToRestartAlert(snap: snap)
            } else if snap.phase == .available {
                self.presentUpdateConfirmationAlert(snap: snap)
            } else if snap.phase == .upToDate || snap.phase == .error {
                let alert = NSAlert()
                alert.alertStyle = snap.phase == .error ? .warning : .informational
                alert.messageText = snap.phase == .error ? "检查更新失败" : "已是最新版本"
                alert.informativeText = snap.message
                alert.addButton(withTitle: "知道了")
                alert.runModal()
            }
        }
    }

    private func presentReadyToRestartAlert(snap: UpdateSnapshot) {
        showMainWindow()
        let ver = snap.readyVersion ?? snap.latestVersion ?? ""
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = "新版本 v\(ver) 已更新完成"
        let notesText = (snap.notes?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false)
            ? "\n\n更新内容：\n\(snap.notes!)"
            : ""
        alert.informativeText = "新版本已在后台静默下载并校验就绪，点击「确认并立即重启」将立刻应用更新（约 2 秒，您的录音、声纹与配置均完整保留）。\(notesText)"
        alert.addButton(withTitle: "确认并立即重启")
        alert.addButton(withTitle: "稍后重启")
        if alert.runModal() == .alertFirstButtonReturn {
            updater.applyStagedUpdate(completion: nil)
        }
    }

    private func presentUpdateConfirmationAlert(snap: UpdateSnapshot) {
        showMainWindow()
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = "发现新版本 v\(snap.latestVersion ?? "")"
        let notesText = (snap.notes?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false)
            ? "\n\n更新内容：\n\(snap.notes!)"
            : ""
        alert.informativeText = "当前版本为 v\(snap.currentVersion)。点击「立即更新」将在后台下载校验并自动重启（已有录音、声纹与配置均会保留）。\(notesText)"
        alert.addButton(withTitle: "立即更新并重启")
        alert.addButton(withTitle: "稍后再说")
        if alert.runModal() == .alertFirstButtonReturn {
            updater.startInstallAvailableUpdate(completion: nil)
        }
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
                    self.startStateBroadcastTimer()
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
                    self.stopStateBroadcastTimer()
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
        stopStateBroadcastTimer()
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
        updater.resumeDeferredAutoStageIfNeeded()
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
                "activeMicName": snap.activeMicName,
                "activeMicUid": snap.activeMicUid,
                "activeMicIsVirtual": snap.activeMicIsVirtual,
                "activeMicMuted": snap.activeMicMuted,
                "selectedMicUid": recorder.preferredMicUID,
                "tencentMeetingState": tmMonitor.currentState().rawValue,
                "autoRecord": tmMonitor.autoRecordEnabled,
                "appVersion": updater.currentVersion,
                "appBuild": updater.currentBuild,
                "updateState": updater.currentSnapshot().toDictionary(),
                "localEngineState": backend.currentEngineSnapshot().toDictionary(),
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
            stopStateBroadcastTimer()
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
            updater.resumeDeferredAutoStageIfNeeded()

        case "setAutoRecord":
            let enabled = (payload["enabled"] as? Bool) ?? false
            tmMonitor.autoRecordEnabled = enabled
            updateMenuBarUI()
            pushTencentMeetingStatus()
            replyBridge(id: reqId, ok: true, data: ["autoRecord": enabled])

        case "listAudioInputs":
            replyBridge(id: reqId, ok: true, data: recorder.listAudioInputsPayload())

        case "setAudioInput":
            let uid = (payload["uid"] as? String) ?? ""
            do {
                let info = try recorder.setPreferredMicDevice(uid: uid)
                pushRecorderState()
                replyBridge(id: reqId, ok: true, data: info)
            } catch {
                replyBridge(id: reqId, ok: false, data: nil, errorMsg: "切换麦克风失败：\(error.localizedDescription)")
            }

        case "saveFile":
            let filename = (payload["filename"] as? String) ?? "会议纪要.md"
            let textContent = payload["textContent"] as? String
            let base64Content = payload["base64Content"] as? String
            let sessionId = payload["sessionId"] as? String
            let saveAs = (payload["saveAs"] as? Bool) ?? false
            let directToDownloads = (payload["directToDownloads"] as? Bool) ?? !saveAs
            let autoReveal = (payload["autoReveal"] as? Bool) ?? true
            handleSaveFile(
                reqId: reqId,
                filename: filename,
                textContent: textContent,
                base64Content: base64Content,
                sessionId: sessionId,
                directToDownloads: directToDownloads,
                autoReveal: autoReveal
            )

        case "revealInFolder":
            let rawPath = (payload["path"] as? String) ?? ""
            if ExportFileHelper.revealInFinder(rawPath: rawPath) {
                replyBridge(id: reqId, ok: true, data: ["revealed": true])
            } else {
                replyBridge(id: reqId, ok: false, data: nil, errorMsg: "无法打开该位置：文件不存在或不在允许的导出目录中")
            }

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

        case "checkForUpdates":
            updater.checkForUpdates(userInitiated: true) { [weak self] snap in
                self?.replyBridge(id: reqId, ok: true, data: snap.toDictionary())
            }

        case "installUpdate":
            updater.startInstallAvailableUpdate { [weak self] result in
                switch result {
                case .success:
                    self?.replyBridge(id: reqId, ok: true, data: ["started": true])
                case .failure(let err):
                    self?.replyBridge(id: reqId, ok: false, data: nil, errorMsg: err.localizedDescription)
                }
            }

        case "applyStagedUpdate":
            updater.applyStagedUpdate { [weak self] result in
                switch result {
                case .success:
                    self?.replyBridge(id: reqId, ok: true, data: ["started": true])
                case .failure(let err):
                    self?.replyBridge(id: reqId, ok: false, data: nil, errorMsg: err.localizedDescription)
                }
            }

        case "setAutoUpdate":
            let enabled = (payload["enabled"] as? Bool) ?? false
            updater.setAutoUpdateEnabled(enabled)
            replyBridge(id: reqId, ok: true, data: updater.currentSnapshot().toDictionary())

        case "setUpdateFeedUrl":
            let feedUrl = payload["feedUrl"] as? String
            updater.setCustomFeedURL(feedUrl)
            replyBridge(id: reqId, ok: true, data: updater.currentSnapshot().toDictionary())

        case "installLocalEngine":
            let includeModel = (payload["includeModelDownload"] as? Bool) ?? true
            backend.ensureRunning(
                includeModelDownload: includeModel,
                onReady: { },
                onError: { _ in }
            )
            replyBridge(id: reqId, ok: true, data: backend.currentEngineSnapshot().toDictionary())

        default:
            replyBridge(id: reqId, ok: false, data: nil, errorMsg: "未知的原生操作: \(action)")
        }
    }

    private func writeExportContent(
        to destUrl: URL,
        textContent: String?,
        base64Content: String?,
        sessionId: String?
    ) throws {
        let fm = FileManager.default
        if let textContent {
            try textContent.write(to: destUrl, atomically: true, encoding: .utf8)
            return
        }
        if let base64Content {
            guard let data = Data(base64Encoded: base64Content, options: .ignoreUnknownCharacters) else {
                throw NSError(
                    domain: "MeetingScribe.Export",
                    code: 400,
                    userInfo: [NSLocalizedDescriptionKey: "导出文件内容编码无效"]
                )
            }
            try data.write(to: destUrl, options: .atomic)
            return
        }
        if let sessionId {
            guard ExportFileHelper.isValidSessionId(sessionId) else {
                throw NSError(
                    domain: "MeetingScribe.Export",
                    code: 400,
                    userInfo: [NSLocalizedDescriptionKey: "非法录音会话 ID"]
                )
            }
            let dir = NativeDualRecorder.recordingsRootDir.appendingPathComponent(sessionId, isDirectory: true)
            let candidates = ["mixed.wav", "remote.wav", "mic.wav"].map { dir.appendingPathComponent($0) }
            guard let srcUrl = candidates.first(where: { fm.fileExists(atPath: $0.path) }) else {
                throw NSError(
                    domain: "MeetingScribe.Export",
                    code: 404,
                    userInfo: [NSLocalizedDescriptionKey: "未找到对应的音频文件"]
                )
            }
            if fm.fileExists(atPath: destUrl.path) {
                try fm.removeItem(at: destUrl)
            }
            try fm.copyItem(at: srcUrl, to: destUrl)
            return
        }
        throw NSError(
            domain: "MeetingScribe.Export",
            code: 400,
            userInfo: [NSLocalizedDescriptionKey: "缺少导出内容或录音会话 ID"]
        )
    }

    private func handleSaveFile(
        reqId: String,
        filename: String,
        textContent: String?,
        base64Content: String?,
        sessionId: String?,
        directToDownloads: Bool,
        autoReveal: Bool
    ) {
        if directToDownloads {
            do {
                let destUrl = try ExportFileHelper.uniqueDestinationURL(
                    in: ExportFileHelper.defaultDownloadsDir,
                    filename: filename
                )
                try writeExportContent(
                    to: destUrl,
                    textContent: textContent,
                    base64Content: base64Content,
                    sessionId: sessionId
                )
                ExportFileHelper.registerExportedPath(destUrl.path)
                var revealed = false
                if autoReveal {
                    revealed = ExportFileHelper.revealInFinder(rawPath: destUrl.path)
                }
                replyBridge(id: reqId, ok: true, data: [
                    "saved": true,
                    "path": destUrl.path,
                    "filename": destUrl.lastPathComponent,
                    "folderName": ExportFileHelper.folderDisplayName(for: destUrl),
                    "revealed": revealed,
                ])
            } catch {
                replyBridge(id: reqId, ok: false, data: nil, errorMsg: "保存文件失败：\(error.localizedDescription)")
            }
            return
        }

        let panel = NSSavePanel()
        panel.directoryURL = ExportFileHelper.defaultDownloadsDir
        panel.nameFieldStringValue = ExportFileHelper.sanitizeFilename(filename)
        panel.canCreateDirectories = true

        let finishSave: (NSApplication.ModalResponse) -> Void = { [weak self] resp in
            guard let self else { return }
            guard resp == .OK, let destUrl = panel.url else {
                self.replyBridge(id: reqId, ok: true, data: ["saved": false, "cancelled": true])
                return
            }
            do {
                try self.writeExportContent(
                    to: destUrl,
                    textContent: textContent,
                    base64Content: base64Content,
                    sessionId: sessionId
                )
                ExportFileHelper.registerExportedPath(destUrl.path)
                var revealed = false
                if autoReveal {
                    revealed = ExportFileHelper.revealInFinder(rawPath: destUrl.path)
                }
                self.replyBridge(id: reqId, ok: true, data: [
                    "saved": true,
                    "path": destUrl.path,
                    "filename": destUrl.lastPathComponent,
                    "folderName": ExportFileHelper.folderDisplayName(for: destUrl),
                    "revealed": revealed,
                ])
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
            "activeMicName": snap.activeMicName,
            "activeMicUid": snap.activeMicUid,
            "activeMicIsVirtual": snap.activeMicIsVirtual,
            "activeMicMuted": snap.activeMicMuted,
        ])
    }

    private func pushTencentMeetingStatus() {
        pushEvent([
            "type": "tencent_meeting_status",
            "state": tmMonitor.currentState().rawValue,
            "autoRecord": tmMonitor.autoRecordEnabled,
        ])
    }

    private func pushUpdateStatus() {
        var payload = updater.currentSnapshot().toDictionary()
        payload["type"] = "update_status"
        pushEvent(payload)
    }

    private func pushLocalEngineState(_ snap: LocalEngineSnapshot) {
        var payload = snap.toDictionary()
        payload["type"] = "local_engine_state"
        pushEvent(payload)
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
