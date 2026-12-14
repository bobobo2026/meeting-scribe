import AppKit
import CoreAudio
import Foundation

enum TencentMeetingState: String {
    case notRunning = "not_running"
    case standby = "standby"
    case inMeeting = "in_meeting"
}

final class TencentMeetingMonitor {
    private static let autoRecordDefaultsKey = "ms_auto_record_enabled"

    private let probeQueue = DispatchQueue(label: "com.meetingscribe.tm-monitor", qos: .utility)
    private var timer: Timer?
    private var workspaceObservers: [NSObjectProtocol] = []
    private var isProbing = false
    private var isRunning = false
    private var lastState: TencentMeetingState = .notRunning
    private var didAutoTriggerThisCall = false
    private var notInMeetingStreak = 0

    var autoRecordEnabled: Bool {
        didSet {
            UserDefaults.standard.set(autoRecordEnabled, forKey: Self.autoRecordDefaultsKey)
        }
    }

    var isRecordingProvider: () -> Bool = { false }
    var isAutoStartedRecordingProvider: () -> Bool = { false }
    var onStateChange: ((TencentMeetingState) -> Void)?
    var onAutoStartRequested: (() -> Void)?
    var onAutoStopRequested: (() -> Void)?

    init() {
        self.autoRecordEnabled = UserDefaults.standard.bool(forKey: Self.autoRecordDefaultsKey)
    }

    static func isTencentMeetingIdentity(bundleId: String?, localizedName: String?) -> Bool {
        let bid = (bundleId ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let name = (localizedName ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        // Never match our own app ("腾讯会议纪要助手") or any MeetingScribe helper process
        if let ownBid = Bundle.main.bundleIdentifier?.lowercased(), !ownBid.isEmpty, bid == ownBid {
            return false
        }
        if bid.contains("meetingscribe") || name.contains("纪要助手") || name.contains("meetingscribe") {
            return false
        }

        // Strict official Tencent Meeting / VooV Meeting bundle identifiers
        if bid == "com.tencent.meeting" ||
           bid.hasPrefix("com.tencent.meeting.") ||
           bid == "com.tencent.voovmeeting" ||
           bid.hasPrefix("com.tencent.voovmeeting.") {
            return true
        }

        // Fallback to exact localized name only (never substring match on "腾讯会议")
        let exactNames: Set<String> = [
            "腾讯会议",
            "tencent meeting",
            "tencentmeeting",
            "voov meeting",
            "voovmeeting"
        ]
        return exactNames.contains(name)
    }

    static func isTencentMeetingApp(_ app: NSRunningApplication) -> Bool {
        if app.processIdentifier == ProcessInfo.processInfo.processIdentifier {
            return false
        }
        return isTencentMeetingIdentity(bundleId: app.bundleIdentifier, localizedName: app.localizedName)
    }

    static func findTencentMeetingApps() -> [NSRunningApplication] {
        return NSWorkspace.shared.runningApplications.filter(isTencentMeetingApp)
    }

    static func probeCurrentState() -> TencentMeetingState {
        let tmApps = findTencentMeetingApps()
        guard !tmApps.isEmpty else {
            return .notRunning
        }
        let tmPids = Set(tmApps.map { $0.processIdentifier })
        return probeAudioActive(tmPids: tmPids)
    }

    private static func probeAudioActive(tmPids: Set<pid_t>) -> TencentMeetingState {
        var propAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyProcessObjectList,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize) == noErr,
              dataSize > 0 else {
            return .standby
        }

        let count = Int(dataSize) / MemoryLayout<AudioObjectID>.size
        var processIDs = [AudioObjectID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize, &processIDs) == noErr else {
            return .standby
        }

        let ownPid = ProcessInfo.processInfo.processIdentifier
        for procObj in processIDs {
            var pidAddr = AudioObjectPropertyAddress(
                mSelector: kAudioProcessPropertyPID,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            var pid: pid_t = 0
            var pidSize = UInt32(MemoryLayout<pid_t>.size)
            let gotPid = AudioObjectGetPropertyData(procObj, &pidAddr, 0, nil, &pidSize, &pid) == noErr
            if gotPid && pid == ownPid {
                continue
            }

            var matched = gotPid && tmPids.contains(pid)
            if !matched {
                var bidAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioProcessPropertyBundleID,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                var cfBid: Unmanaged<CFString>?
                var bidSize = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
                let gotBid = withUnsafeMutablePointer(to: &cfBid) { ptr in
                    AudioObjectGetPropertyData(procObj, &bidAddr, 0, nil, &bidSize, ptr) == noErr
                }
                if gotBid, let retained = cfBid?.takeRetainedValue() {
                    let bidStr = (retained as String).lowercased()
                    if isTencentMeetingIdentity(bundleId: bidStr, localizedName: nil) {
                        matched = true
                    }
                }
            }

            if matched {
                var outAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioProcessPropertyIsRunningOutput,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                var inAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioProcessPropertyIsRunningInput,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                var runningOut: UInt32 = 0
                var runningIn: UInt32 = 0
                var uSize = UInt32(MemoryLayout<UInt32>.size)
                _ = AudioObjectGetPropertyData(procObj, &outAddr, 0, nil, &uSize, &runningOut)
                uSize = UInt32(MemoryLayout<UInt32>.size)
                _ = AudioObjectGetPropertyData(procObj, &inAddr, 0, nil, &uSize, &runningIn)
                if runningOut != 0 || runningIn != 0 {
                    return .inMeeting
                }
            }
        }
        return .standby
    }

    func currentState() -> TencentMeetingState {
        return lastState
    }

    func start() {
        stop()
        isRunning = true

        let center = NSWorkspace.shared.notificationCenter
        let launchObs = center.addObserver(
            forName: NSWorkspace.didLaunchApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            guard let self else { return }
            if let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
               Self.isTencentMeetingApp(app) {
                self.pollOnce()
            }
        }
        let termObs = center.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            guard let self else { return }
            if let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
               Self.isTencentMeetingApp(app) {
                self.pollOnce()
            }
        }
        workspaceObservers = [launchObs, termObs]
        pollOnce()
    }

    func stop() {
        isRunning = false
        timer?.invalidate()
        timer = nil
        let center = NSWorkspace.shared.notificationCenter
        for obs in workspaceObservers {
            center.removeObserver(obs)
        }
        workspaceObservers.removeAll()
    }

    private func ensurePollingTimer(active: Bool) {
        if !active || !isRunning {
            timer?.invalidate()
            timer = nil
            return
        }
        if timer == nil {
            let t = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
                self?.pollOnce()
            }
            t.tolerance = 1.5
            timer = t
        }
    }

    private func pollOnce() {
        guard isRunning, !isProbing else { return }
        let tmApps = Self.findTencentMeetingApps()
        if tmApps.isEmpty {
            handleProbedState(.notRunning)
            return
        }
        let tmPids = Set(tmApps.map { $0.processIdentifier })
        isProbing = true
        probeQueue.async { [weak self] in
            let state = Self.probeAudioActive(tmPids: tmPids)
            DispatchQueue.main.async {
                guard let self else { return }
                self.isProbing = false
                guard self.isRunning else { return }
                self.handleProbedState(state)
            }
        }
    }

    private func handleProbedState(_ state: TencentMeetingState) {
        if state != lastState {
            lastState = state
            onStateChange?(state)
        }

        if state == .inMeeting {
            notInMeetingStreak = 0
            if autoRecordEnabled && !didAutoTriggerThisCall && !isRecordingProvider() {
                didAutoTriggerThisCall = true
                onAutoStartRequested?()
            }
        } else if didAutoTriggerThisCall {
            if state == .notRunning {
                didAutoTriggerThisCall = false
                notInMeetingStreak = 0
                if isAutoStartedRecordingProvider() {
                    onAutoStopRequested?()
                }
            } else {
                notInMeetingStreak += 1
                if notInMeetingStreak >= 2 {
                    didAutoTriggerThisCall = false
                    notInMeetingStreak = 0
                    if isAutoStartedRecordingProvider() {
                        onAutoStopRequested?()
                    }
                }
            }
        }

        // Only keep the 5s CoreAudio HAL timer active while Tencent Meeting is open
        ensurePollingTimer(active: state != .notRunning || didAutoTriggerThisCall)
    }

    static func runSelfTest() -> Bool {
        guard !isTencentMeetingApp(NSRunningApplication.current),
              !isTencentMeetingIdentity(bundleId: "com.meetingscribe.macos", localizedName: "腾讯会议纪要助手"),
              !isTencentMeetingIdentity(bundleId: nil, localizedName: "腾讯会议纪要助手"),
              !isTencentMeetingIdentity(bundleId: "com.tencent.xinWeChat", localizedName: "WeChat"),
              isTencentMeetingIdentity(bundleId: "com.tencent.meeting", localizedName: "腾讯会议"),
              isTencentMeetingIdentity(bundleId: "com.tencent.voovmeeting", localizedName: "VooV Meeting") else {
            return false
        }
        return true
    }
}
