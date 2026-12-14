import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

enum MeetingScribeAudioError: LocalizedError {
    case permissionDenied(String)
    case captureSetupFailed(String)
    case invalidMode(String)

    var errorDescription: String? {
        switch self {
        case .permissionDenied(let msg),
             .captureSetupFailed(let msg),
             .invalidMode(let msg):
            return msg
        }
    }
}

func makeWav16kHeader(dataByteCount: UInt32) -> Data {
    var data = Data(capacity: 44)
    func appendASCII(_ str: String) {
        data.append(contentsOf: str.utf8)
    }
    func appendU32(_ val: UInt32) {
        var le = val.littleEndian
        withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
    }
    func appendU16(_ val: UInt16) {
        var le = val.littleEndian
        withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
    }

    appendASCII("RIFF")
    appendU32(36 &+ dataByteCount)
    appendASCII("WAVE")
    appendASCII("fmt ")
    appendU32(16)
    appendU16(1)       // PCM
    appendU16(1)       // Mono
    appendU32(16000)   // Sample rate
    appendU32(32000)   // Byte rate = 16000 * 1 * 2
    appendU16(2)       // Block align
    appendU16(16)      // Bits per sample
    appendASCII("data")
    appendU32(dataByteCount)
    return data
}

final class Wav16kTrackWriter {
    let url: URL
    private let fileHandle: FileHandle
    private let lock = NSLock()
    private(set) var samplesWritten: Int64 = 0
    private var unsyncedSamples: Int64 = 0
    private var finalized = false

    init(url: URL) throws {
        self.url = url
        let parent = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: url.path, contents: nil)
        self.fileHandle = try FileHandle(forWritingTo: url)
        let header = makeWav16kHeader(dataByteCount: 0)
        try self.fileHandle.write(contentsOf: header)
    }

    func append(samples: [Int16], activeElapsedSec: Double? = nil) {
        guard !samples.isEmpty else { return }
        lock.lock()
        defer { lock.unlock() }
        if finalized { return }

        if let elapsed = activeElapsedSec {
            let expectedEnd = Int64(max(0.0, elapsed) * 16000.0)
            let projectedEnd = samplesWritten + Int64(samples.count)
            let gap = expectedEnd - projectedEnd
            if gap > 1280 {
                writeZerosLocked(count: gap)
            }
        }

        writeSamplesLocked(samples)
        if unsyncedSamples >= 16000 {
            updateHeaderLocked()
            unsyncedSamples = 0
        }
    }

    func finalize(totalElapsedSec: Double? = nil) {
        lock.lock()
        defer { lock.unlock() }
        if finalized { return }
        if let elapsed = totalElapsedSec {
            let targetSamples = Int64(max(0.0, elapsed) * 16000.0)
            if targetSamples > samplesWritten {
                writeZerosLocked(count: targetSamples - samplesWritten)
            }
        }
        updateHeaderLocked()
        try? fileHandle.synchronize()
        try? fileHandle.close()
        finalized = true
    }

    private func writeZerosLocked(count: Int64) {
        var remaining = count
        let chunk = [Int16](repeating: 0, count: 8000)
        while remaining > 0 {
            let batch = Int(min(remaining, Int64(chunk.count)))
            let byteCount = batch * MemoryLayout<Int16>.size
            chunk.withUnsafeBytes { rawBuf in
                if let base = rawBuf.baseAddress {
                    try? fileHandle.write(contentsOf: Data(bytes: base, count: byteCount))
                }
            }
            samplesWritten += Int64(batch)
            unsyncedSamples += Int64(batch)
            remaining -= Int64(batch)
        }
    }

    private func writeSamplesLocked(_ samples: [Int16]) {
        let byteCount = samples.count * MemoryLayout<Int16>.size
        #if _endian(little)
        samples.withUnsafeBytes { rawBuf in
            if let base = rawBuf.baseAddress {
                try? fileHandle.write(contentsOf: Data(bytes: base, count: byteCount))
            }
        }
        #else
        var leSamples = samples.map { $0.littleEndian }
        leSamples.withUnsafeMutableBytes { rawBuf in
            if let base = rawBuf.baseAddress {
                try? fileHandle.write(contentsOf: Data(bytes: base, count: byteCount))
            }
        }
        #endif
        samplesWritten += Int64(samples.count)
        unsyncedSamples += Int64(samples.count)
    }

    private func updateHeaderLocked() {
        let dataBytes = UInt32(min(Int64(UInt32.max - 36), samplesWritten * 2))
        let header = makeWav16kHeader(dataByteCount: dataBytes)
        let currentPos = (try? fileHandle.offset()) ?? UInt64(44 + samplesWritten * 2)
        _ = try? fileHandle.seek(toOffset: 0)
        try? fileHandle.write(contentsOf: header)
        _ = try? fileHandle.seek(toOffset: currentPos)
    }
}

final class LinearResamplerTo16k {
    private let step: Double
    private var buffer: [Float] = []
    private var readPos: Double = 0.0

    init(inputSampleRate: Double) {
        let safeRate = inputSampleRate > 0 ? inputSampleRate : 48000.0
        self.step = safeRate / 16000.0
    }

    func process(monoSamples: [Float]) -> (pcm: [Int16], rmsLevel: Float) {
        guard !monoSamples.isEmpty else { return ([], 0) }
        var sumSq: Float = 0
        for s in monoSamples {
            sumSq += s * s
        }
        let rms = sqrtf(sumSq / Float(monoSamples.count))
        let level = min(1.0, rms * 3.5)

        buffer.append(contentsOf: monoSamples)
        var out: [Int16] = []
        let estCount = Int(Double(buffer.count) / max(0.1, step)) + 2
        out.reserveCapacity(estCount)

        if step > 1.05 {
            while readPos + step <= Double(buffer.count) {
                let startIdx = max(0, Int(floor(readPos)))
                let endIdx = min(buffer.count, max(startIdx + 1, Int(floor(readPos + step))))
                var acc: Float = 0
                for idx in startIdx..<endIdx {
                    acc += buffer[idx]
                }
                let val = acc / Float(endIdx - startIdx)
                let clamped = max(-1.0 as Float, min(1.0 as Float, val))
                out.append(Int16(clamped * 32767.0))
                readPos += step
            }
        } else if abs(step - 1.0) <= 0.05 {
            let startIdx = Int(floor(readPos))
            for idx in startIdx..<buffer.count {
                let clamped = max(-1.0 as Float, min(1.0 as Float, buffer[idx]))
                out.append(Int16(clamped * 32767.0))
            }
            readPos = Double(buffer.count)
        } else {
            while Int(floor(readPos)) + 1 < buffer.count {
                let i0 = Int(floor(readPos))
                let frac = Float(readPos - Double(i0))
                let val = buffer[i0] * (1.0 - frac) + buffer[i0 + 1] * frac
                let clamped = max(-1.0 as Float, min(1.0 as Float, val))
                out.append(Int16(clamped * 32767.0))
                readPos += step
            }
        }

        let consumed = min(buffer.count, Int(floor(readPos)))
        if consumed > 0 {
            buffer.removeFirst(consumed)
            readPos -= Double(consumed)
        }

        return (out, level)
    }
}

final class SystemAudioTapCapture {
    private var tapID: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateDeviceID: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private let queue = DispatchQueue(label: "com.meetingscribe.systemtap", qos: .userInteractive)
    private var resampler: LinearResamplerTo16k?
    private var formatASBD = AudioStreamBasicDescription()
    private var formatListenerBlock: AudioObjectPropertyListenerBlock?
    private var outputDeviceListenerBlock: AudioObjectPropertyListenerBlock?
    private var pendingRestartWork: DispatchWorkItem?
    private var isActive = false

    var onPcmSamples: (([Int16], Float) -> Void)?

    func start() throws {
        isActive = true
        do {
            try startTapPipeline()
            installOutputDeviceListener()
        } catch {
            isActive = false
            cleanupAll()
            throw error
        }
    }

    private func startTapPipeline() throws {
        var myPid = ProcessInfo.processInfo.processIdentifier
        var transAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyTranslatePIDToProcessObject,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var myProcObj: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
        var objSize = UInt32(MemoryLayout<AudioObjectID>.size)
        _ = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &transAddr,
            UInt32(MemoryLayout<pid_t>.size),
            &myPid,
            &objSize,
            &myProcObj
        )

        let excluded: [AudioObjectID] = myProcObj != AudioObjectID(kAudioObjectUnknown) ? [myProcObj] : []
        let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: excluded)
        tapDesc.name = "MeetingScribeSystemTap"
        tapDesc.uuid = UUID()
        tapDesc.isPrivate = true
        tapDesc.muteBehavior = .unmuted

        var createdTap: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
        let tapStatus = AudioHardwareCreateProcessTap(tapDesc, &createdTap)
        guard tapStatus == noErr, createdTap != AudioObjectID(kAudioObjectUnknown) else {
            throw MeetingScribeAudioError.captureSetupFailed(
                "无法创建系统音频捕获通道（错误码 \(tapStatus)）。请在「系统设置 → 隐私与安全性 → 录屏与系统录音 → 仅系统音频录制」中允许「腾讯会议纪要助手」。"
            )
        }
        tapID = createdTap

        var fmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioTapPropertyFormat,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var asbd = AudioStreamBasicDescription()
        var fmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        _ = AudioObjectGetPropertyData(tapID, &fmtAddr, 0, nil, &fmtSize, &asbd)

        let aggDesc: [String: Any] = [
            kAudioAggregateDeviceNameKey: "MeetingScribeAggregate",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [
                [
                    kAudioSubTapUIDKey: tapDesc.uuid.uuidString,
                    kAudioSubTapDriftCompensationKey: true
                ]
            ]
        ]

        var createdAgg: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
        let aggStatus = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &createdAgg)
        guard aggStatus == noErr, createdAgg != AudioObjectID(kAudioObjectUnknown) else {
            cleanupTapOnly()
            throw MeetingScribeAudioError.captureSetupFailed("无法创建虚拟音频聚合设备（错误码 \(aggStatus)）。")
        }
        aggregateDeviceID = createdAgg

        if asbd.mSampleRate <= 0 {
            var devFmtAddr = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyStreamFormat,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: kAudioObjectPropertyElementMain
            )
            var devFmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
            _ = AudioObjectGetPropertyData(aggregateDeviceID, &devFmtAddr, 0, nil, &devFmtSize, &asbd)
        }
        if asbd.mSampleRate <= 0 {
            asbd = Self.queryFirstInputStreamFormat(deviceID: aggregateDeviceID) ?? asbd
        }
        if asbd.mSampleRate <= 0 {
            asbd.mSampleRate = 48000.0
            asbd.mChannelsPerFrame = 2
            asbd.mBitsPerChannel = 32
            asbd.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked
        }

        formatASBD = asbd
        resampler = LinearResamplerTo16k(inputSampleRate: asbd.mSampleRate)

        let fmtBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.refreshTapFormat()
        }
        if AudioObjectAddPropertyListenerBlock(tapID, &fmtAddr, queue, fmtBlock) == noErr {
            formatListenerBlock = fmtBlock
        }

        var procID: AudioDeviceIOProcID?
        let ioStatus = AudioDeviceCreateIOProcIDWithBlock(&procID, aggregateDeviceID, queue) {
            [weak self] _, inInputData, _, _, _ in
            self?.handleIOBuffer(inInputData)
        }
        guard ioStatus == noErr, let validProcID = procID else {
            cleanupTapOnly()
            throw MeetingScribeAudioError.captureSetupFailed("无法注册系统音频采样回调（错误码 \(ioStatus)）。")
        }
        ioProcID = validProcID

        let startStatus = AudioDeviceStart(aggregateDeviceID, validProcID)
        guard startStatus == noErr else {
            cleanupTapOnly()
            throw MeetingScribeAudioError.captureSetupFailed(
                "启动系统音频采集失败（错误码 \(startStatus)）。请检查「系统设置 → 隐私与安全性 → 录屏与系统录音 → 仅系统音频录制」权限。"
            )
        }
    }

    private func installOutputDeviceListener() {
        var outAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.scheduleTapRestart()
        }
        if AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &outAddr, queue, block) == noErr {
            outputDeviceListenerBlock = block
        }
    }

    private func refreshTapFormat() {
        guard isActive, tapID != AudioObjectID(kAudioObjectUnknown) else { return }
        var fmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioTapPropertyFormat,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var asbd = AudioStreamBasicDescription()
        var fmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        if AudioObjectGetPropertyData(tapID, &fmtAddr, 0, nil, &fmtSize, &asbd) == noErr,
           asbd.mSampleRate > 0 {
            formatASBD = asbd
            resampler = LinearResamplerTo16k(inputSampleRate: asbd.mSampleRate)
        }
    }

    private func scheduleTapRestart() {
        guard isActive else { return }
        pendingRestartWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.isActive else { return }
            self.cleanupTapOnly()
            try? self.startTapPipeline()
        }
        pendingRestartWork = work
        queue.asyncAfter(deadline: .now() + 0.35, execute: work)
    }

    func stop() {
        isActive = false
        pendingRestartWork?.cancel()
        pendingRestartWork = nil
        cleanupAll()
    }

    private func cleanupAll() {
        if let block = outputDeviceListenerBlock {
            var outAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultOutputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            _ = AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &outAddr, queue, block)
            outputDeviceListenerBlock = nil
        }
        cleanupTapOnly()
    }

    private func cleanupTapOnly() {
        if let block = formatListenerBlock, tapID != AudioObjectID(kAudioObjectUnknown) {
            var fmtAddr = AudioObjectPropertyAddress(
                mSelector: kAudioTapPropertyFormat,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            _ = AudioObjectRemovePropertyListenerBlock(tapID, &fmtAddr, queue, block)
            formatListenerBlock = nil
        }

        if let proc = ioProcID, aggregateDeviceID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioDeviceStop(aggregateDeviceID, proc)
            _ = AudioDeviceDestroyIOProcID(aggregateDeviceID, proc)
        }
        ioProcID = nil

        if aggregateDeviceID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioHardwareDestroyAggregateDevice(aggregateDeviceID)
            aggregateDeviceID = AudioObjectID(kAudioObjectUnknown)
        }

        if tapID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioHardwareDestroyProcessTap(tapID)
            tapID = AudioObjectID(kAudioObjectUnknown)
        }
    }

    private static func queryFirstInputStreamFormat(deviceID: AudioObjectID) -> AudioStreamBasicDescription? {
        var streamsAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreams,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &streamsAddr, 0, nil, &size) == noErr, size > 0 else {
            return nil
        }
        let count = Int(size) / MemoryLayout<AudioObjectID>.size
        var streamIDs = [AudioObjectID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(deviceID, &streamsAddr, 0, nil, &size, &streamIDs) == noErr,
              let firstStream = streamIDs.first else {
            return nil
        }
        var streamFmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioStreamPropertyVirtualFormat,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var asbd = AudioStreamBasicDescription()
        var fmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        guard AudioObjectGetPropertyData(firstStream, &streamFmtAddr, 0, nil, &fmtSize, &asbd) == noErr else {
            return nil
        }
        return asbd
    }

    private func handleIOBuffer(_ bufferListPtr: UnsafePointer<AudioBufferList>) {
        guard let resampler else { return }
        let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: bufferListPtr))
        guard !buffers.isEmpty else { return }

        let mono = extractMonoFloat(buffers: buffers, asbd: formatASBD)
        guard !mono.isEmpty else { return }
        let (pcm, level) = resampler.process(monoSamples: mono)
        if !pcm.isEmpty || level > 0 {
            onPcmSamples?(pcm, level)
        }
    }

    private func extractMonoFloat(
        buffers: UnsafeMutableAudioBufferListPointer,
        asbd: AudioStreamBasicDescription
    ) -> [Float] {
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let isSignedInt = (asbd.mFormatFlags & kAudioFormatFlagIsSignedInteger) != 0
        let bits = Int(asbd.mBitsPerChannel > 0 ? asbd.mBitsPerChannel : 32)
        let bytesPerSample = max(1, bits / 8)

        // Non-interleaved: one AudioBuffer per channel
        if buffers.count > 1 || (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0 {
            let validBuffers = buffers.filter { $0.mData != nil && $0.mDataByteSize > 0 }
            guard let first = validBuffers.first else { return [] }
            let frameCount = Int(first.mDataByteSize) / bytesPerSample
            guard frameCount > 0 else { return [] }
            var mono = [Float](repeating: 0, count: frameCount)
            let chCount = Float(validBuffers.count)

            for buf in validBuffers {
                guard let raw = buf.mData else { continue }
                let count = min(frameCount, Int(buf.mDataByteSize) / bytesPerSample)
                if isFloat && bits == 32 {
                    let ptr = raw.assumingMemoryBound(to: Float.self)
                    for i in 0..<count { mono[i] += ptr[i] / chCount }
                } else if isSignedInt && bits == 16 {
                    let ptr = raw.assumingMemoryBound(to: Int16.self)
                    for i in 0..<count { mono[i] += (Float(ptr[i]) / 32768.0) / chCount }
                } else if isSignedInt && bits == 32 {
                    let ptr = raw.assumingMemoryBound(to: Int32.self)
                    for i in 0..<count { mono[i] += (Float(ptr[i]) / 2147483648.0) / chCount }
                }
            }
            return mono
        }

        // Interleaved: single AudioBuffer containing all channels
        guard let buf = buffers.first, let raw = buf.mData, buf.mDataByteSize > 0 else { return [] }
        let chCount = max(1, Int(buf.mNumberChannels > 0 ? buf.mNumberChannels : asbd.mChannelsPerFrame))
        let frameCount = Int(buf.mDataByteSize) / (bytesPerSample * chCount)
        guard frameCount > 0 else { return [] }

        var mono = [Float](repeating: 0, count: frameCount)
        let invCh = 1.0 / Float(chCount)

        if isFloat && bits == 32 {
            let ptr = raw.assumingMemoryBound(to: Float.self)
            for f in 0..<frameCount {
                var sum: Float = 0
                let base = f * chCount
                for c in 0..<chCount { sum += ptr[base + c] }
                mono[f] = sum * invCh
            }
        } else if isSignedInt && bits == 16 {
            let ptr = raw.assumingMemoryBound(to: Int16.self)
            for f in 0..<frameCount {
                var sum: Float = 0
                let base = f * chCount
                for c in 0..<chCount { sum += Float(ptr[base + c]) / 32768.0 }
                mono[f] = sum * invCh
            }
        } else if isSignedInt && bits == 32 {
            let ptr = raw.assumingMemoryBound(to: Int32.self)
            for f in 0..<frameCount {
                var sum: Float = 0
                let base = f * chCount
                for c in 0..<chCount { sum += Float(ptr[base + c]) / 2147483648.0 }
                mono[f] = sum * invCh
            }
        }
        return mono
    }
}

final class MicrophoneCapture {
    private var engine: AVAudioEngine?
    private var resampler: LinearResamplerTo16k?
    private var configObserver: NSObjectProtocol?
    private var pendingRestartWork: DispatchWorkItem?
    private let queue = DispatchQueue(label: "com.meetingscribe.mic", qos: .userInteractive)
    private var isActive = false

    var onPcmSamples: (([Int16], Float) -> Void)?

    static func ensureAuthorized(completion: @escaping (Result<Void, Error>) -> Void) {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            completion(.success(()))
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                if granted {
                    completion(.success(()))
                } else {
                    completion(.failure(MeetingScribeAudioError.permissionDenied(
                        "未获得麦克风权限。请前往「系统设置 → 隐私与安全性 → 麦克风」允许「腾讯会议纪要助手」。"
                    )))
                }
            }
        case .denied, .restricted:
            completion(.failure(MeetingScribeAudioError.permissionDenied(
                "麦克风权限被拒绝。请前往「系统设置 → 隐私与安全性 → 麦克风」允许「腾讯会议纪要助手」。"
            )))
        @unknown default:
            completion(.failure(MeetingScribeAudioError.permissionDenied("无法获取麦克风权限状态。")))
        }
    }

    func start() throws {
        isActive = true
        do {
            try startEngineLocked()
        } catch {
            isActive = false
            stopEngineOnly()
            throw error
        }
    }

    private func startEngineLocked() throws {
        let audioEngine = AVAudioEngine()
        let inputNode = audioEngine.inputNode
        var format = inputNode.outputFormat(forBus: 0)
        if format.sampleRate <= 0 || format.channelCount == 0 {
            format = inputNode.inputFormat(forBus: 0)
        }
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw MeetingScribeAudioError.captureSetupFailed("未检测到可用的麦克风输入设备。")
        }

        let localResampler = LinearResamplerTo16k(inputSampleRate: format.sampleRate)
        self.resampler = localResampler

        inputNode.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            guard let self, let channelData = buffer.floatChannelData else { return }
            let frameLength = Int(buffer.frameLength)
            let channelCount = Int(buffer.format.channelCount)
            guard frameLength > 0, channelCount > 0 else { return }

            var mono = [Float](repeating: 0, count: frameLength)
            let invCh = 1.0 / Float(channelCount)
            for ch in 0..<channelCount {
                let samples = channelData[ch]
                for i in 0..<frameLength {
                    mono[i] += samples[i] * invCh
                }
            }
            let (pcm, level) = localResampler.process(monoSamples: mono)
            if !pcm.isEmpty || level > 0 {
                self.onPcmSamples?(pcm, level)
            }
        }

        // Auto-rebind when user plugs in or switches headphones / AirPods mid-recording
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: audioEngine,
            queue: nil
        ) { [weak self] _ in
            self?.scheduleEngineRestart()
        }

        audioEngine.prepare()
        try audioEngine.start()
        self.engine = audioEngine
    }

    private func scheduleEngineRestart() {
        guard isActive else { return }
        pendingRestartWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.isActive else { return }
            self.stopEngineOnly()
            try? self.startEngineLocked()
        }
        pendingRestartWork = work
        queue.asyncAfter(deadline: .now() + 0.35, execute: work)
    }

    private func stopEngineOnly() {
        if let obs = configObserver {
            NotificationCenter.default.removeObserver(obs)
            configObserver = nil
        }
        if let engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        engine = nil
        resampler = nil
    }

    func stop() {
        isActive = false
        pendingRestartWork?.cancel()
        pendingRestartWork = nil
        stopEngineOnly()
    }
}

func mixDualWavsToMixed(micUrl: URL?, remoteUrl: URL?, outputUrl: URL) throws {
    let fm = FileManager.default
    let hasMic = micUrl.map { fm.fileExists(atPath: $0.path) } ?? false
    let hasRemote = remoteUrl.map { fm.fileExists(atPath: $0.path) } ?? false

    if hasMic && !hasRemote, let micUrl {
        if fm.fileExists(atPath: outputUrl.path) { try fm.removeItem(at: outputUrl) }
        try fm.copyItem(at: micUrl, to: outputUrl)
        return
    }
    if hasRemote && !hasMic, let remoteUrl {
        if fm.fileExists(atPath: outputUrl.path) { try fm.removeItem(at: outputUrl) }
        try fm.copyItem(at: remoteUrl, to: outputUrl)
        return
    }
    guard let micUrl, let remoteUrl, hasMic, hasRemote else {
        let writer = try Wav16kTrackWriter(url: outputUrl)
        writer.finalize()
        return
    }

    let micHandle = try FileHandle(forReadingFrom: micUrl)
    let remHandle = try FileHandle(forReadingFrom: remoteUrl)
    defer {
        try? micHandle.close()
        try? remHandle.close()
    }
    _ = try? micHandle.seek(toOffset: 44)
    _ = try? remHandle.seek(toOffset: 44)

    let writer = try Wav16kTrackWriter(url: outputUrl)
    let chunkBytes = 65536

    while true {
        let mData = (try? micHandle.read(upToCount: chunkBytes)) ?? Data()
        let rData = (try? remHandle.read(upToCount: chunkBytes)) ?? Data()
        let mSamples = mData.count / 2
        let rSamples = rData.count / 2
        let maxCount = max(mSamples, rSamples)
        if maxCount == 0 { break }

        var mixed = [Int16](repeating: 0, count: maxCount)
        mData.withUnsafeBytes { mRaw in
            rData.withUnsafeBytes { rRaw in
                let mPtr = mRaw.bindMemory(to: Int16.self)
                let rPtr = rRaw.bindMemory(to: Int16.self)
                for i in 0..<maxCount {
                    let mv = i < mSamples ? Int32(Int16(littleEndian: mPtr[i])) : 0
                    let rv = i < rSamples ? Int32(Int16(littleEndian: rPtr[i])) : 0
                    let sum = mv + rv
                    mixed[i] = Int16(max(Int32(Int16.min), min(Int32(Int16.max), sum)))
                }
            }
        }
        writer.append(samples: mixed)
    }
    writer.finalize()
}

struct RecorderStatusSnapshot {
    let isRecording: Bool
    let isPaused: Bool
    let sessionId: String?
    let mode: String
    let title: String
    let elapsedSec: Double
    let micLevel: Float
    let remoteLevel: Float
    let autoStarted: Bool
}

struct RecorderStopInfo {
    let sessionId: String
    let durationSec: Double
    let title: String
    let mode: String
}

final class NativeDualRecorder {
    static var recordingsRootDir: URL {
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
        return appSupport.appendingPathComponent("MeetingScribe/recordings", isDirectory: true)
    }

    private let stateLock = NSLock()
    private var isRecording = false
    private var isPaused = false
    private var autoStarted = false
    private var sessionId: String?
    private var sessionDir: URL?
    private var mode = "dual"
    private var title = "腾讯会议纪要"

    private var startDate: Date?
    private var pausedAccumSec: TimeInterval = 0
    private var pauseStartedDate: Date?

    private var micCapture: MicrophoneCapture?
    private var systemCapture: SystemAudioTapCapture?
    private var micWriter: Wav16kTrackWriter?
    private var remoteWriter: Wav16kTrackWriter?

    private var micLevel: Float = 0
    private var remoteLevel: Float = 0
    private var lastMicUpdate = Date.distantPast
    private var lastRemoteUpdate = Date.distantPast

    func currentSnapshot() -> RecorderStatusSnapshot {
        stateLock.lock()
        defer { stateLock.unlock() }
        let now = Date()
        let mLv = (!isRecording || isPaused || now.timeIntervalSince(lastMicUpdate) > 0.28) ? Float(0) : micLevel
        let rLv = (!isRecording || isPaused || now.timeIntervalSince(lastRemoteUpdate) > 0.28) ? Float(0) : remoteLevel
        return RecorderStatusSnapshot(
            isRecording: isRecording,
            isPaused: isPaused,
            sessionId: sessionId,
            mode: mode,
            title: title,
            elapsedSec: activeElapsedLocked(at: now),
            micLevel: mLv,
            remoteLevel: rLv,
            autoStarted: autoStarted
        )
    }

    private func activeElapsedLocked(at now: Date) -> Double {
        guard isRecording, let startDate else { return 0 }
        let effectiveEnd = pauseStartedDate ?? now
        return max(0, effectiveEnd.timeIntervalSince(startDate) - pausedAccumSec)
    }

    func start(
        mode: String,
        title: String,
        autoStarted: Bool = false,
        completion: @escaping (Result<String, Error>) -> Void
    ) {
        guard ["dual", "system_only", "mic_only"].contains(mode) else {
            completion(.failure(MeetingScribeAudioError.invalidMode("不支持的采集模式: \(mode)")))
            return
        }

        stateLock.lock()
        if isRecording {
            let sid = sessionId ?? ""
            stateLock.unlock()
            completion(.success(sid))
            return
        }
        stateLock.unlock()

        let needsMic = (mode == "dual" || mode == "mic_only")
        let needsSystem = (mode == "dual" || mode == "system_only")

        let proceedWithPermissions = { [weak self] in
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                guard let self else { return }
                do {
                    let sid = self.makeSessionId()
                    let dir = Self.recordingsRootDir.appendingPathComponent(sid, isDirectory: true)
                    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)

                    var mWriter: Wav16kTrackWriter?
                    var rWriter: Wav16kTrackWriter?
                    var mCap: MicrophoneCapture?
                    var sCap: SystemAudioTapCapture?

                    if needsMic {
                        mWriter = try Wav16kTrackWriter(url: dir.appendingPathComponent("mic.wav"))
                        let cap = MicrophoneCapture()
                        cap.onPcmSamples = { [weak self] pcm, level in
                            self?.handleTrackSamples(source: "mic", pcm: pcm, level: level)
                        }
                        try cap.start()
                        mCap = cap
                    }

                    if needsSystem {
                        rWriter = try Wav16kTrackWriter(url: dir.appendingPathComponent("remote.wav"))
                        let cap = SystemAudioTapCapture()
                        cap.onPcmSamples = { [weak self] pcm, level in
                            self?.handleTrackSamples(source: "remote", pcm: pcm, level: level)
                        }
                        do {
                            try cap.start()
                        } catch {
                            mCap?.stop()
                            mWriter?.finalize()
                            rWriter?.finalize()
                            throw error
                        }
                        sCap = cap
                    }

                    self.stateLock.lock()
                    self.isRecording = true
                    self.isPaused = false
                    self.autoStarted = autoStarted
                    self.sessionId = sid
                    self.sessionDir = dir
                    self.mode = mode
                    self.title = title
                    self.startDate = Date()
                    self.pausedAccumSec = 0
                    self.pauseStartedDate = nil
                    self.micCapture = mCap
                    self.systemCapture = sCap
                    self.micWriter = mWriter
                    self.remoteWriter = rWriter
                    self.micLevel = 0
                    self.remoteLevel = 0
                    self.stateLock.unlock()

                    completion(.success(sid))
                } catch {
                    completion(.failure(error))
                }
            }
        }

        if needsMic {
            MicrophoneCapture.ensureAuthorized { result in
                switch result {
                case .success:
                    proceedWithPermissions()
                case .failure(let err):
                    completion(.failure(err))
                }
            }
        } else {
            proceedWithPermissions()
        }
    }

    func pause() {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard isRecording, !isPaused else { return }
        isPaused = true
        pauseStartedDate = Date()
        micLevel = 0
        remoteLevel = 0
    }

    func resume() {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard isRecording, isPaused else { return }
        if let pDate = pauseStartedDate {
            pausedAccumSec += Date().timeIntervalSince(pDate)
        }
        pauseStartedDate = nil
        isPaused = false
    }

    func stop() -> RecorderStopInfo? {
        stateLock.lock()
        guard isRecording, let sid = sessionId, let dir = sessionDir else {
            stateLock.unlock()
            return nil
        }
        let elapsed = activeElapsedLocked(at: Date())
        let mCap = micCapture
        let sCap = systemCapture
        let mW = micWriter
        let rW = remoteWriter
        let recTitle = title
        let recMode = mode

        isRecording = false
        isPaused = false
        autoStarted = false
        sessionId = nil
        sessionDir = nil
        micCapture = nil
        systemCapture = nil
        micWriter = nil
        remoteWriter = nil
        micLevel = 0
        remoteLevel = 0
        startDate = nil
        pauseStartedDate = nil
        pausedAccumSec = 0
        stateLock.unlock()

        mCap?.stop()
        sCap?.stop()
        mW?.finalize(totalElapsedSec: elapsed)
        rW?.finalize(totalElapsedSec: elapsed)

        let micUrl = mW?.url
        let remUrl = rW?.url
        let mixedUrl = dir.appendingPathComponent("mixed.wav")
        try? mixDualWavsToMixed(micUrl: micUrl, remoteUrl: remUrl, outputUrl: mixedUrl)

        return RecorderStopInfo(
            sessionId: sid,
            durationSec: round(elapsed * 10) / 10,
            title: recTitle,
            mode: recMode
        )
    }

    private func handleTrackSamples(source: String, pcm: [Int16], level: Float) {
        stateLock.lock()
        let active = isRecording && !isPaused
        let elapsed = activeElapsedLocked(at: Date())
        let writer = (source == "mic") ? micWriter : remoteWriter
        if active {
            if source == "mic" {
                micLevel = level
                lastMicUpdate = Date()
            } else {
                remoteLevel = level
                lastRemoteUpdate = Date()
            }
        }
        stateLock.unlock()

        guard active, let writer else { return }
        if !pcm.isEmpty {
            writer.append(samples: pcm, activeElapsedSec: elapsed)
        }
    }

    private func makeSessionId() -> String {
        let fmt = DateFormatter()
        fmt.dateFormat = "yyyyMMdd_HHmmss"
        let ts = fmt.string(from: Date())
        let rand = String(UUID().uuidString.prefix(6)).lowercased()
        return "rec_\(ts)_\(rand)"
    }
}

func runAudioSelfTest() -> Bool {
    let tempDir = FileManager.default.temporaryDirectory
        .appendingPathComponent("ms_selftest_\(UUID().uuidString)", isDirectory: true)
    defer { try? FileManager.default.removeItem(at: tempDir) }

    do {
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)

        // 1. Test 48kHz -> 16kHz resampler
        let resampler = LinearResamplerTo16k(inputSampleRate: 48000.0)
        var sine48k = [Float](repeating: 0, count: 48000)
        for i in 0..<48000 {
            sine48k[i] = 0.5 * sinf(2.0 * .pi * 440.0 * Float(i) / 48000.0)
        }
        let (resampled, level) = resampler.process(monoSamples: sine48k)
        guard resampled.count >= 15900 && resampled.count <= 16100 else {
            fputs("Self-test failed: unexpected resampled length \(resampled.count)\n", stderr)
            return false
        }
        guard level > 0.5 else {
            fputs("Self-test failed: unexpected RMS level \(level)\n", stderr)
            return false
        }

        // 2. Test Wav16kTrackWriter gap alignment & RIFF header
        let micUrl = tempDir.appendingPathComponent("mic.wav")
        let remUrl = tempDir.appendingPathComponent("remote.wav")
        let mixUrl = tempDir.appendingPathComponent("mixed.wav")

        let chunk = Array(resampled.prefix(3200)) // 0.2s
        let micWriter = try Wav16kTrackWriter(url: micUrl)
        micWriter.append(samples: chunk, activeElapsedSec: 0.2)
        micWriter.append(samples: chunk, activeElapsedSec: 2.4)
        micWriter.finalize(totalElapsedSec: 2.4)
        guard micWriter.samplesWritten >= 38000 else {
            fputs("Self-test failed: expected >= 38000 samples after gap compensation, got \(micWriter.samplesWritten)\n", stderr)
            return false
        }

        let micData = try Data(contentsOf: micUrl)
        guard micData.count == 44 + Int(micWriter.samplesWritten) * 2,
              String(data: micData.prefix(4), encoding: .ascii) == "RIFF",
              String(data: micData.subdata(in: 8..<12), encoding: .ascii) == "WAVE" else {
            fputs("Self-test failed: invalid WAV RIFF header\n", stderr)
            return false
        }

        // 3. Test dual-track WAV mixing
        let remWriter = try Wav16kTrackWriter(url: remUrl)
        remWriter.append(samples: resampled, activeElapsedSec: 1.0)
        remWriter.finalize(totalElapsedSec: 2.4)
        try mixDualWavsToMixed(micUrl: micUrl, remoteUrl: remUrl, outputUrl: mixUrl)
        let mixAttr = try FileManager.default.attributesOfItem(atPath: mixUrl.path)
        let mixSize = (mixAttr[.size] as? NSNumber)?.intValue ?? 0
        guard mixSize > 44 else {
            fputs("Self-test failed: mixed.wav too small (\(mixSize))\n", stderr)
            return false
        }

        // 4. Test Tencent Meeting monitor probe & ensure self-app never matches Tencent Meeting
        guard TencentMeetingMonitor.runSelfTest() else {
            fputs("Self-test failed: TencentMeetingMonitor identity matching regression\n", stderr)
            return false
        }
        let tmState = TencentMeetingMonitor.probeCurrentState()
        guard ["not_running", "standby", "in_meeting"].contains(tmState.rawValue) else {
            fputs("Self-test failed: invalid TM state\n", stderr)
            return false
        }

        print("SELF_TEST_OK")
        return true
    } catch {
        fputs("Self-test error: \(error)\n", stderr)
        return false
    }
}
