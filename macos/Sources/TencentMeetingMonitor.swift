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

    private var timer: Timer?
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

    static func probeCurrentState() -> TencentMeetingState {
        let runningApps = NSWorkspace.shared.runningApplications
        let tmApps = runningApps.filter { app in
            let bid = app.bundleIdentifier?.lowercased() ?? ""
            let name = app.localizedName?.lowercased() ?? ""
            return bid == "com.tencent.meeting" ||
                   bid.contains("voovmeeting") ||
                   name.contains("腾讯会议") ||
                   name.contains("tencentmeeting")
        }
        guard !tmApps.isEmpty else {
            return .notRunning
        }

        let tmPids = Set(tmApps.map { $0.processIdentifier })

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

        for procObj in processIDs {
            var pidAddr = AudioObjectPropertyAddress(
                mSelector: kAudioProcessPropertyPID,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            var pid: pid_t = 0
            var pidSize = UInt32(MemoryLayout<pid_t>.size)
            let gotPid = AudioObjectGetPropertyData(procObj, &pidAddr, 0, nil, &pidSize, &pid) == noErr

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
                    if bidStr.contains("tencent.meeting") || bidStr.contains("voovmeeting") {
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
        pollOnce()
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { [weak self] _ in
            self?.pollOnce()
        }
    }

    func stop() {
        timer?.invalidate()
        timer = nil
    }

    private func pollOnce() {
        let state = Self.probeCurrentState()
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
        } else {
            if didAutoTriggerThisCall {
                notInMeetingStreak += 1
                if notInMeetingStreak >= 3 {
                    didAutoTriggerThisCall = false
                    notInMeetingStreak = 0
                    if isAutoStartedRecordingProvider() {
                        onAutoStopRequested?()
                    }
                }
            }
        }
    }
}
