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

func rmsToMeterLevel(_ rms: Float) -> Float {
    // Perceptual logarithmic dB VU scale for digital system audio: <= -52 dB -> 0.0, -48 dB .. -6 dB -> 0.0 .. 1.0
    if rms <= 0.0025 {
        return 0.0
    }
    let db = 20.0 * log10f(max(rms, 1e-6))
    let norm = (db + 48.0) / 42.0
    return max(0.0, min(1.0, norm))
}

/// Smooth speech-aware microphone auto-gain (AGC) with adaptive ambient noise floor & soft limiter.
/// Boosts quiet high-SNR inputs (Bluetooth HFP / low-gain headsets / far-field mics) up to ~+23 dB
/// while keeping steady room/fan noise unamplified (~1.0x) and never boosting pure silence.
final class MicAutoGainProcessor {
    private var currentGain: Float = 1.0
    private var noiseFloorRms: Float = 0.0005
    private var initializedFloor = false
    private let targetRms: Float = 0.095
    private let maxGain: Float = 14.0
    private let minGain: Float = 1.0

    func process(_ samples: [Float]) -> (boosted: [Float], rawPeak: Float, appliedGain: Float) {
        guard !samples.isEmpty else { return ([], 0, currentGain) }
        var sumSq: Float = 0
        var rawPeak: Float = 0
        for s in samples {
            sumSq += s * s
            let a = abs(s)
            if a > rawPeak { rawPeak = a }
        }
        let rms = sqrtf(sumSq / Float(samples.count))

        // Seed noise floor from initial input so steady ambient room noise (~0.004)
        // isn't mistaken for quiet speech, while ultra-quiet headsets (~0.00007) still get full AGC.
        if !initializedFloor {
            initializedFloor = true
            noiseFloorRms = max(0.00005, min(0.015, rms))
        } else if rms < noiseFloorRms {
            noiseFloorRms = noiseFloorRms * 0.85 + rms * 0.15
        } else if rms < noiseFloorRms * 2.8 {
            noiseFloorRms = noiseFloorRms * 0.96 + rms * 0.04
        } else {
            noiseFloorRms = noiseFloorRms * 0.998 + rms * 0.002
        }
        noiseFloorRms = max(0.00005, min(0.015, noiseFloorRms))

        let speechGate = max(0.0008, noiseFloorRms * 3.0)
        // Prevent amplified background floor from ever exceeding -32 dB (~0.025)
        let maxSafeGain = max(minGain, min(maxGain, 0.025 / max(noiseFloorRms, 0.0001)))
        if rms >= speechGate {
            // Limit gain both by target speech RMS and peak headroom (avoid clipping)
            let desiredByRms = targetRms / max(rms, 1e-5)
            let desiredByPeak = 0.82 / max(rawPeak, 1e-5)
            let desired = max(minGain, min(maxSafeGain, min(desiredByRms, desiredByPeak)))
            if desired < currentGain {
                // Fast downward attack so sudden loud speech never clips
                currentGain = currentGain * 0.45 + desired * 0.55
            } else {
                // Smooth upward boost for quiet speakers
                currentGain = currentGain * 0.72 + desired * 0.28
            }
        } else if rms < speechGate * 0.8 {
            // Gently release toward 1.0 during non-speech (~3-5s hold) so room noise isn't pumped
            currentGain = minGain + (currentGain - minGain) * 0.992
            if currentGain < minGain + 0.01 { currentGain = minGain }
        }

        let gain = currentGain
        if abs(gain - 1.0) < 0.02 {
            return (samples, rawPeak, 1.0)
        }

        var out = [Float](repeating: 0, count: samples.count)
        for i in 0..<samples.count {
            let v = samples[i] * gain
            // Soft-knee limiter above 0.88 prevents harsh digital clipping
            if v > 0.88 {
                out[i] = 0.88 + 0.12 * tanhf((v - 0.88) / 0.12)
            } else if v < -0.88 {
                out[i] = -0.88 + 0.12 * tanhf((v + 0.88) / 0.12)
            } else {
                out[i] = v
            }
        }
        return (out, rawPeak, gain)
    }
}

/// Real-time 16 kHz dual-track acoustic echo canceller (NLMS + waveform/envelope DTD + residual echo gate)
/// paired with echo-aware AGC and a noise-floor-calibrated perceptual VU meter.
/// - Never boosts speaker echo when remote audio is active (freezes AGC & suppresses speaker bleed).
/// - Preserves simultaneous double-talk and boosts genuine quiet near-end speech when remote is silent.
/// - Automatically bypasses echo suppression when user wears headphones (zero correlation).
final class DualTrackAudioProcessor {
    private let lock = NSLock()
    private let dualMode: Bool
    private let frameLen = 160       // 10 ms at 16 kHz
    private let remBufLen = 6400     // 400 ms remote reference lookback
    private let micHistLen = 1024    // 64 ms waveform window for fine xcorr
    private let envLen = 200         // 2.0 s of 10 ms RMS envelopes
    private let nlmsLen = 128        // 8 ms adaptive FIR around fine acoustic lag

    private var remBuf: [Float]
    private var micHist: [Float]
    private var remEnv: [Float]
    private var micEnv: [Float]
    private var remPending: [Float] = []
    private var micPending: [Float] = []

    private var envCount = 0
    private var frameIdx = 0

    private var echoCoupled = false
    private var leakInitialized = false
    private var estLagSamples = 640  // ~40 ms initial guess
    private var estLeakRatio: Float = 0.08
    private var estEnvCorr: Float = 0.0
    private var lastWaveCorr: Float = 0.0
    private var consecutiveWaveHits = 0
    private var couplingHits = 0
    private var echoHoldFrames = 0

    private var nlmsW: [Float]
    private var gateGain: Float = 1.0

    private var agcGain: Float = 1.0
    private var noiseFloor: Float = 0.001
    private var floorInit = false
    private var lastVu: Float = 0.0

    init(dualMode: Bool) {
        self.dualMode = dualMode
        self.remBuf = [Float](repeating: 0, count: remBufLen)
        self.micHist = [Float](repeating: 0, count: micHistLen)
        self.remEnv = [Float](repeating: 0, count: envLen)
        self.micEnv = [Float](repeating: 0, count: envLen)
        self.nlmsW = [Float](repeating: 0, count: nlmsLen)
    }

    func resetForDeviceSwitch() {
        lock.lock()
        defer { lock.unlock() }
        for i in 0..<nlmsLen { nlmsW[i] = 0 }
        echoCoupled = false
        leakInitialized = false
        consecutiveWaveHits = 0
        couplingHits = 0
        echoHoldFrames = 0
        lastWaveCorr = 0
        gateGain = 1.0
        agcGain = 1.0
        floorInit = false
        micPending.removeAll(keepingCapacity: true)
    }

    func pushRemote(pcm: [Int16]) {
        guard dualMode, !pcm.isEmpty else { return }
        lock.lock()
        defer { lock.unlock() }
        let scale: Float = 1.0 / 32768.0
        remPending.reserveCapacity(remPending.count + pcm.count)
        for s in pcm {
            remPending.append(Float(s) * scale)
        }
        var offset = 0
        while remPending.count - offset >= frameLen {
            let end = offset + frameLen
            // Shift remBuf left by frameLen and append new 10 ms frame
            remBuf.withUnsafeMutableBufferPointer { dst in
                guard let base = dst.baseAddress else { return }
                memmove(base, base.advanced(by: frameLen), (remBufLen - frameLen) * MemoryLayout<Float>.size)
                var sumSq: Float = 0
                for i in 0..<frameLen {
                    let v = remPending[offset + i]
                    base[remBufLen - frameLen + i] = v
                    sumSq += v * v
                }
                let rms = sqrtf(sumSq / Float(frameLen))
                remEnv.withUnsafeMutableBufferPointer { eb in
                    guard let eBase = eb.baseAddress else { return }
                    memmove(eBase, eBase.advanced(by: 1), (envLen - 1) * MemoryLayout<Float>.size)
                    eBase[envLen - 1] = rms
                }
            }
            offset = end
        }
        if offset > 0 {
            remPending.removeFirst(offset)
        }
    }

    func processMic(pcm: [Int16]) -> (pcm: [Int16], level: Float) {
        guard !pcm.isEmpty else { return ([], 0) }
        lock.lock()
        defer { lock.unlock() }

        let scale: Float = 1.0 / 32768.0
        micPending.reserveCapacity(micPending.count + pcm.count)
        for s in pcm {
            micPending.append(Float(s) * scale)
        }

        var outPcm: [Int16] = []
        outPcm.reserveCapacity(pcm.count)
        var maxVu: Float = 0.0
        var processedAny = false
        var offset = 0

        while micPending.count - offset >= frameLen {
            let frame = Array(micPending[offset..<(offset + frameLen)])
            offset += frameLen
            let (outFrame, vu) = processMicFrameLocked(frame)
            processedAny = true
            if vu > maxVu { maxVu = vu }
            for v in outFrame {
                let c = max(-1.0 as Float, min(1.0 as Float, v))
                outPcm.append(Int16(c * 32767.0))
            }
        }
        if offset > 0 {
            micPending.removeFirst(offset)
        }
        if processedAny {
            lastVu = maxVu
        }
        return (outPcm, lastVu)
    }

    private func fastWaveXcorrLocked(lagMin: Int, lagMax: Int, step: Int) -> (corr: Float, lag: Int) {
        // Subsample 1024-sample window by 2 -> 512 samples (random chance max over 200 lags < 0.18)
        let subCount = micHistLen / 2
        var mMean: Float = 0
        for i in 0..<subCount { mMean += micHist[i * 2] }
        mMean /= Float(subCount)

        var mZero = [Float](repeating: 0, count: subCount)
        var mNormSq: Float = 0
        for i in 0..<subCount {
            let v = micHist[i * 2] - mMean
            mZero[i] = v
            mNormSq += v * v
        }
        let mNorm = sqrtf(mNormSq)
        if mNorm < 1e-6 { return (0, estLagSamples) }

        var bestC: Float = 0
        var bestLag = estLagSamples
        var lag = max(0, lagMin)
        let hi = min(remBufLen - micHistLen, lagMax)
        while lag <= hi {
            let start = remBufLen - lag - micHistLen
            var rMean: Float = 0
            for i in 0..<subCount { rMean += remBuf[start + i * 2] }
            rMean /= Float(subCount)

            var dot: Float = 0
            var rNormSq: Float = 0
            for i in 0..<subCount {
                let rv = remBuf[start + i * 2] - rMean
                dot += mZero[i] * rv
                rNormSq += rv * rv
            }
            let rNorm = sqrtf(rNormSq)
            if rNorm >= 1e-5 {
                let c = abs(dot) / (mNorm * rNorm + 1e-12)
                if c > bestC {
                    bestC = c
                    bestLag = lag
                }
            }
            lag += step
        }
        return (bestC, bestLag)
    }

    private func updateEnvelopeModelLocked() {
        let cnt = min(envCount, envLen)
        guard cnt >= 40 else { return }
        let baseIdx = envLen - cnt

        var bestC: Float = 0
        var bestLagF = estLagSamples / frameLen
        var evaluatedAnyLag = false
        for lf in 0...21 {
            let nPairs = cnt - lf
            if nPairs < 30 { continue }
            var sumA: Float = 0
            var sumB: Float = 0
            var activeN = 0
            for i in 0..<nPairs {
                let a = remEnv[baseIdx + i]
                if a > 0.008 {
                    sumA += a
                    sumB += micEnv[baseIdx + i + lf]
                    activeN += 1
                }
            }
            if activeN < 15 { continue }
            evaluatedAnyLag = true
            let meanA = sumA / Float(activeN)
            let meanB = sumB / Float(activeN)
            var cov: Float = 0
            var varA: Float = 0
            var varB: Float = 0
            for i in 0..<nPairs {
                let a = remEnv[baseIdx + i]
                if a > 0.008 {
                    let da = a - meanA
                    let db = micEnv[baseIdx + i + lf] - meanB
                    cov += da * db
                    varA += da * da
                    varB += db * db
                }
            }
            if varA > 1e-12 && varB > 1e-12 {
                let c = cov / sqrtf(varA * varB)
                if c > bestC {
                    bestC = c
                    bestLagF = lf
                }
            }
        }

        estEnvCorr = bestC
        if bestC >= 0.40 {
            echoCoupled = true
            couplingHits = min(10, couplingHits + 2)
            var ratios: [Float] = []
            let nPairs = cnt - bestLagF
            for i in 0..<nPairs {
                let a = remEnv[baseIdx + i]
                if a > 0.012 {
                    ratios.append(micEnv[baseIdx + i + bestLagF] / max(a, 1e-5))
                }
            }
            if ratios.count >= 12 {
                ratios.sort()
                let med = max(0.003, min(1.2, ratios[ratios.count / 2]))
                estLeakRatio = leakInitialized ? (estLeakRatio * 0.65 + med * 0.35) : med
                leakInitialized = true
            }
        } else if evaluatedAnyLag && bestC < 0.18 && lastWaveCorr < 0.25 {
            couplingHits = max(0, couplingHits - 1)
            if couplingHits == 0 {
                echoCoupled = false
            }
        }
    }

    private func processMicFrameLocked(_ frame: [Float]) -> (out: [Float], vu: Float) {
        frameIdx += 1
        envCount += 1

        // Update 64ms mic waveform history
        micHist.withUnsafeMutableBufferPointer { dst in
            guard let base = dst.baseAddress else { return }
            memmove(base, base.advanced(by: frameLen), (micHistLen - frameLen) * MemoryLayout<Float>.size)
            for i in 0..<frameLen {
                base[micHistLen - frameLen + i] = frame[i]
            }
        }

        var rawSumSq: Float = 0
        for s in frame { rawSumSq += s * s }
        let rawRms = sqrtf(rawSumSq / Float(frameLen))

        micEnv.withUnsafeMutableBufferPointer { eb in
            guard let eBase = eb.baseAddress else { return }
            memmove(eBase, eBase.advanced(by: 1), (envLen - 1) * MemoryLayout<Float>.size)
            eBase[envLen - 1] = rawRms
        }

        var remRecentPeak: Float = 0
        if dualMode {
            for i in (envLen - 26)..<envLen {
                if remEnv[i] > remRecentPeak { remRecentPeak = remEnv[i] }
            }
        }
        let remActive = dualMode && remRecentPeak > 0.008

        if dualMode && frameIdx % 20 == 0 {
            updateEnvelopeModelLocked()
        }

        // Waveform cross-correlation lag/echo lock (only when dualMode & remote active)
        if dualMode {
            let xcorrPeriod = (frameIdx < 100 || !echoCoupled || lastWaveCorr < 0.32) ? 2 : 4
            if remActive && rawRms > 0.0003 && (frameIdx % xcorrPeriod == 0) {
                var c: Float = 0
                var lag = estLagSamples
                if echoCoupled && lastWaveCorr >= 0.32 {
                    let narrow = fastWaveXcorrLocked(
                        lagMin: max(0, estLagSamples - 160),
                        lagMax: min(3520, estLagSamples + 160),
                        step: 4
                    )
                    c = narrow.corr
                    lag = narrow.lag
                    if c < 0.30 {
                        let coarse = fastWaveXcorrLocked(lagMin: 0, lagMax: 3520, step: 16)
                        if coarse.corr > c {
                            let fine = fastWaveXcorrLocked(
                                lagMin: max(0, coarse.lag - 24),
                                lagMax: min(3520, coarse.lag + 24),
                                step: 2
                            )
                            c = fine.corr
                            lag = fine.lag
                        }
                    }
                } else {
                    let coarse = fastWaveXcorrLocked(lagMin: 0, lagMax: 3520, step: 16)
                    let fine = fastWaveXcorrLocked(
                        lagMin: max(0, coarse.lag - 24),
                        lagMax: min(3520, coarse.lag + 24),
                        step: 2
                    )
                    c = fine.corr
                    lag = fine.lag
                }

                lastWaveCorr = c
                if c >= 0.38 || (echoCoupled && c >= 0.30) {
                    consecutiveWaveHits += 1
                    if abs(lag - estLagSamples) > 48 {
                        for k in 0..<nlmsLen { nlmsW[k] = 0 }
                    }
                    estLagSamples = lag
                    if consecutiveWaveHits >= 2 || c >= 0.45 {
                        echoCoupled = true
                        couplingHits = min(10, couplingHits + 2)
                    }
                    let lagF = min(envLen - 1, max(0, lag / frameLen))
                    let rAtLag = remEnv[envLen - 1 - lagF]
                    if rAtLag > 0.008 {
                        let instRatio = max(0.003, min(1.2, rawRms / rAtLag))
                        if !leakInitialized {
                            estLeakRatio = instRatio
                            leakInitialized = true
                        } else {
                            estLeakRatio = estLeakRatio * 0.72 + instRatio * 0.28
                        }
                    }
                } else {
                    consecutiveWaveHits = 0
                }
            } else if !remActive {
                lastWaveCorr *= 0.85
                consecutiveWaveHits = 0
            }
        }

        // Compute reverb-dilated expected echo around estimated lag
        let lagF = min(envLen - 1, max(0, estLagSamples / frameLen))
        let tLo = max(0, lagF - 2)
        let tHi = min(envLen - 1, lagF + 18)
        var remTailRms: Float = 0
        if dualMode && tHi >= tLo {
            for offsetF in tLo...tHi {
                let v = remEnv[envLen - 1 - offsetF]
                if v > remTailRms { remTailRms = v }
            }
        }
        let expectedEcho = remTailRms * estLeakRatio

        var isPureEcho = false
        var isDoubleTalk = false
        if dualMode {
            if remActive {
                let strongWaveMatch = (lastWaveCorr >= 0.42) || (echoCoupled && lastWaveCorr >= 0.28)
                if strongWaveMatch {
                    if echoCoupled && rawRms > max(0.035, expectedEcho * 3.0) && lastWaveCorr < 0.48 {
                        isDoubleTalk = true
                    } else {
                        isPureEcho = true
                        echoHoldFrames = 15 // 150ms reverb holdover
                    }
                } else if echoCoupled && rawRms <= max(0.0025, expectedEcho * 2.3) {
                    isPureEcho = true
                    echoHoldFrames = max(echoHoldFrames, 12)
                } else if echoCoupled && rawRms > max(0.015, expectedEcho * 2.3) {
                    isDoubleTalk = true
                    echoHoldFrames = 0
                }
            } else if echoHoldFrames > 0 {
                echoHoldFrames -= 1
                if echoCoupled && rawRms <= max(0.003, expectedEcho * 2.1) {
                    isPureEcho = true
                }
            }
        }

        // NLMS linear echo subtraction when coupled and remote active
        var cleaned = frame
        if dualMode && echoCoupled && remActive {
            let half = nlmsLen / 2
            let adapt = isPureEcho && !isDoubleTalk
            let mu: Float = 0.25
            for i in 0..<frameLen {
                let refEnd = remBufLen - frameLen + i - estLagSamples + half
                let refStart = refEnd - nlmsLen
                if refStart >= 0 && refEnd <= remBufLen {
                    var yHat: Float = 0
                    var normSq: Float = 1e-4
                    for k in 0..<nlmsLen {
                        let xk = remBuf[refStart + k]
                        yHat += nlmsW[k] * xk
                        normSq += xk * xk
                    }
                    let err = frame[i] - yHat
                    cleaned[i] = err
                    if adapt {
                        let step = (mu * err) / normSq
                        for k in 0..<nlmsLen {
                            nlmsW[k] += step * remBuf[refStart + k]
                        }
                    }
                }
            }
        }

        // Smooth residual echo gate
        let targetGate: Float = isPureEcho ? 0.015 : 1.0
        let gateAlpha: Float = (targetGate < gateGain) ? 0.78 : 0.30
        gateGain = gateGain * (1.0 - gateAlpha) + targetGate * gateAlpha
        if gateGain < 0.995 {
            for i in 0..<frameLen { cleaned[i] *= gateGain }
        }

        // Echo-aware AGC: ONLY adapts upward when remote is SILENT and NOT echo!
        var cSumSq: Float = 0
        var cPeak: Float = 0
        for v in cleaned {
            cSumSq += v * v
            let a = abs(v)
            if a > cPeak { cPeak = a }
        }
        let cRms = sqrtf(cSumSq / Float(frameLen))

        if !remActive && !isPureEcho && echoHoldFrames == 0 {
            if !floorInit {
                floorInit = true
                noiseFloor = max(0.00005, min(0.012, cRms))
            } else if cRms < noiseFloor {
                noiseFloor = noiseFloor * 0.85 + cRms * 0.15
            } else if cRms < noiseFloor * 2.5 {
                noiseFloor = noiseFloor * 0.96 + cRms * 0.04
            } else {
                noiseFloor = noiseFloor * 0.998 + cRms * 0.002
            }
            noiseFloor = max(0.00005, min(0.012, noiseFloor))

            let speechGate = max(0.0008, noiseFloor * 3.0)
            let maxSafeGain = max(1.0 as Float, min(12.0 as Float, 0.022 / max(noiseFloor, 0.0001)))
            if cRms >= speechGate {
                let desByRms = 0.095 / max(cRms, 1e-5)
                let desByPeak = 0.82 / max(cPeak, 1e-5)
                let desired = max(1.0 as Float, min(maxSafeGain, min(desByRms, desByPeak)))
                agcGain = (desired < agcGain)
                    ? (agcGain * 0.45 + desired * 0.55)
                    : (agcGain * 0.78 + desired * 0.22)
            } else {
                agcGain = 1.0 + (agcGain - 1.0) * 0.99
                if agcGain < 1.01 { agcGain = 1.0 }
            }
        } else {
            // Remote active or echo holdover: NEVER boost upward! Fast release on echo so prior turn AGC never boosts speaker return
            let decay: Float = isPureEcho ? 0.60 : 0.78
            agcGain = 1.0 + (agcGain - 1.0) * decay
            if agcGain < 1.01 { agcGain = 1.0 }
        }

        var out = cleaned
        if agcGain > 1.02 {
            for i in 0..<frameLen {
                let v = cleaned[i] * agcGain
                if v > 0.88 {
                    out[i] = 0.88 + 0.12 * tanhf((v - 0.88) / 0.12)
                } else if v < -0.88 {
                    out[i] = -0.88 + 0.12 * tanhf((v + 0.88) / 0.12)
                } else {
                    out[i] = v
                }
            }
        }

        // Noise-floor-calibrated perceptual VU meter (quiet room & suppressed echo stay 0.0)
        var outSumSq: Float = 0
        for v in out { outSumSq += v * v }
        let outRms = sqrtf(outSumSq / Float(frameLen))

        let vu: Float
        if isPureEcho || gateGain < 0.25 {
            vu = 0.0
        } else {
            let effFloor = max(0.0022, noiseFloor * agcGain * 1.45)
            let excess = sqrtf(max(0.0, outRms * outRms - effFloor * effFloor))
            if excess <= 0.0025 {
                vu = 0.0
            } else {
                let db = 20.0 * log10f(max(excess, 1e-6))
                vu = max(0.0, min(1.0, (db + 44.0) / 38.0))
            }
        }
        return (out, vu)
    }
}

struct AudioInputDeviceInfo {
    let id: AudioDeviceID
    let uid: String
    let name: String
    let isDefault: Bool
    let isVirtual: Bool
    let isMuted: Bool
    let inputVolume: Float
    let sampleRate: Double

    func toDictionary() -> [String: Any] {
        return [
            "uid": uid,
            "name": name,
            "isDefault": isDefault,
            "isVirtual": isVirtual,
            "isMuted": isMuted,
            "inputVolume": Double(inputVolume),
            "sampleRate": sampleRate,
        ]
    }
}

enum AudioInputDeviceCatalog {
    static func defaultInputDeviceID() -> AudioDeviceID {
        var devID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        _ = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &devID)
        return devID
    }

    static func listInputDevices() -> [AudioInputDeviceInfo] {
        let defID = defaultInputDeviceID()
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size) == noErr,
              size > 0 else {
            return []
        }
        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &ids) == noErr else {
            return []
        }

        var result: [AudioInputDeviceInfo] = []
        for id in ids {
            guard inputChannelCount(id) > 0 else { continue }
            let uid = deviceStringProp(id, selector: kAudioDevicePropertyDeviceUID)
            let name = deviceStringProp(id, selector: kAudioObjectPropertyName)
            if uid.isEmpty || name.isEmpty { continue }
            // Skip CoreAudio's transient private aggregate devices
            if uid.hasPrefix("CADefaultDeviceAggregate") || name.hasPrefix("MeetingScribeAggregate") {
                continue
            }
            let transport = deviceTransportType(id)
            let isVirtual = (transport == kAudioDeviceTransportTypeVirtual || transport == kAudioDeviceTransportTypeAggregate)
            let (vol, muted) = deviceVolumeAndMute(id)
            let sr = deviceSampleRate(id)
            result.append(
                AudioInputDeviceInfo(
                    id: id,
                    uid: uid,
                    name: name,
                    isDefault: id == defID,
                    isVirtual: isVirtual,
                    isMuted: muted,
                    inputVolume: vol,
                    sampleRate: sr
                )
            )
        }
        // Sort: system default first, then real hardware mics, then virtual devices
        result.sort { a, b in
            if a.isDefault != b.isDefault { return a.isDefault }
            if a.isVirtual != b.isVirtual { return !a.isVirtual }
            return a.name.localizedCaseInsensitiveCompare(b.name) == .orderedAscending
        }
        return result
    }

    static func resolveInputDevice(preferredUID: String?) -> AudioInputDeviceInfo? {
        let devices = listInputDevices()
        if let uid = preferredUID?.trimmingCharacters(in: .whitespacesAndNewlines), !uid.isEmpty {
            if let exact = devices.first(where: { $0.uid == uid }) {
                return exact
            }
        }
        if let def = devices.first(where: { $0.isDefault }) {
            return def
        }
        return devices.first
    }

    private static func inputChannelCount(_ id: AudioDeviceID) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr, size > 0 else { return 0 }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr else { return 0 }
        let abl = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        return abl.reduce(0) { $0 + Int($1.mNumberChannels) }
    }

    private static func deviceStringProp(_ id: AudioDeviceID, selector: AudioObjectPropertySelector) -> String {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfStr: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &cfStr) == noErr,
              let val = cfStr?.takeRetainedValue() else {
            return ""
        }
        return val as String
    }

    private static func deviceTransportType(_ id: AudioDeviceID) -> UInt32 {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyTransportType,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var t: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        _ = AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &t)
        return t
    }

    private static func deviceSampleRate(_ id: AudioDeviceID) -> Double {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var sr: Double = 0
        var size = UInt32(MemoryLayout<Double>.size)
        _ = AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &sr)
        return sr
    }

    private static func deviceVolumeAndMute(_ id: AudioDeviceID) -> (Float, Bool) {
        var vol: Float = 1.0
        var muted = false
        var szF = UInt32(MemoryLayout<Float32>.size)
        var szU = UInt32(MemoryLayout<UInt32>.size)
        for elem: UInt32 in [0, 1] {
            var addrV = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyVolumeScalar,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: elem
            )
            if AudioObjectHasProperty(id, &addrV) {
                var v: Float32 = 1.0
                if AudioObjectGetPropertyData(id, &addrV, 0, nil, &szF, &v) == noErr {
                    vol = v
                    break
                }
            }
        }
        for elem: UInt32 in [0, 1] {
            var addrM = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyMute,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: elem
            )
            if AudioObjectHasProperty(id, &addrM) {
                var m: UInt32 = 0
                if AudioObjectGetPropertyData(id, &addrM, 0, nil, &szU, &m) == noErr {
                    muted = (m != 0)
                    break
                }
            }
        }
        return (vol, muted)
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
        let level = rmsToMeterLevel(rms)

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

    fileprivate static func queryFirstInputStreamFormat(deviceID: AudioObjectID) -> AudioStreamBasicDescription? {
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

        let mono = Self.extractMonoFloat(buffers: buffers, asbd: formatASBD)
        guard !mono.isEmpty else { return }
        let (pcm, level) = resampler.process(monoSamples: mono)
        if !pcm.isEmpty || level > 0 {
            onPcmSamples?(pcm, level)
        }
    }

    fileprivate static func extractMonoFloat(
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
    // CoreAudio HAL direct capture pipeline (works reliably for default AND non-default devices
    // without AVAudioEngine's CADefaultDeviceAggregate conflicts or AudioUnitSetProperty silent-0 bugs).
    private var activeDeviceID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private var formatASBD = AudioStreamBasicDescription()

    // Fallback AVAudioEngine (used only if HAL IOProc fails on system default device)
    private var fallbackEngine: AVAudioEngine?
    private var fallbackConfigObserver: NSObjectProtocol?

    private var defaultInputListenerBlock: AudioObjectPropertyListenerBlock?
    private var deviceSampleRateListenerBlock: AudioObjectPropertyListenerBlock?
    private var deviceAliveListenerBlock: AudioObjectPropertyListenerBlock?
    private var listenedDeviceID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)

    private var pendingRestartWork: DispatchWorkItem?
    private let controlQueue = DispatchQueue(label: "com.meetingscribe.mic.control", qos: .userInitiated)
    private let ioQueue = DispatchQueue(label: "com.meetingscribe.mic.io", qos: .userInteractive)
    private let stateLock = NSLock()
    private var isActive = false
    private var generation: UInt64 = 0
    private var preferredDeviceUID: String?
    private(set) var activeDeviceInfo: AudioInputDeviceInfo?

    var onPcmSamples: (([Int16], Float) -> Void)?
    var onActiveDeviceChanged: ((AudioInputDeviceInfo?) -> Void)?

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

    func start(preferredDeviceUID: String? = nil) throws {
        stateLock.lock()
        self.preferredDeviceUID = preferredDeviceUID
        self.isActive = true
        stateLock.unlock()

        do {
            try startPipelineLocked()
            installDefaultInputDeviceListener()
        } catch {
            stateLock.lock()
            self.isActive = false
            self.generation &+= 1
            stateLock.unlock()
            removeDefaultInputDeviceListener()
            stopPipelineOnly()
            throw error
        }
    }

    func switchDevice(preferredDeviceUID: String?) throws {
        stateLock.lock()
        self.preferredDeviceUID = preferredDeviceUID
        let active = self.isActive
        stateLock.unlock()

        guard active else { return }
        pendingRestartWork?.cancel()
        pendingRestartWork = nil
        stopPipelineOnly()
        try startPipelineLocked()
    }

    private func queryDeviceInputFormat(deviceID: AudioDeviceID, fallbackSampleRate: Double) -> AudioStreamBasicDescription {
        var asbd = AudioStreamBasicDescription()
        var devFmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamFormat,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var devFmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        _ = AudioObjectGetPropertyData(deviceID, &devFmtAddr, 0, nil, &devFmtSize, &asbd)
        if asbd.mSampleRate <= 0 || asbd.mChannelsPerFrame == 0 {
            if let streamFmt = SystemAudioTapCapture.queryFirstInputStreamFormat(deviceID: deviceID) {
                asbd = streamFmt
            }
        }
        if asbd.mSampleRate <= 0 {
            asbd.mSampleRate = fallbackSampleRate > 0 ? fallbackSampleRate : 48000.0
        }
        if asbd.mChannelsPerFrame == 0 {
            asbd.mChannelsPerFrame = 1
        }
        if asbd.mBitsPerChannel == 0 || asbd.mFormatFlags == 0 {
            asbd.mBitsPerChannel = 32
            asbd.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked
        }
        return asbd
    }

    private func startPipelineLocked() throws {
        stateLock.lock()
        let prefUID = self.preferredDeviceUID
        self.generation &+= 1
        let myGen = self.generation
        stateLock.unlock()

        guard let targetDev = AudioInputDeviceCatalog.resolveInputDevice(preferredUID: prefUID) else {
            throw MeetingScribeAudioError.captureSetupFailed("未检测到可用的麦克风输入设备。")
        }

        self.activeDeviceInfo = targetDev
        onActiveDeviceChanged?(targetDev)

        let asbd = queryDeviceInputFormat(deviceID: targetDev.id, fallbackSampleRate: targetDev.sampleRate)
        self.formatASBD = asbd

        let localResampler = LinearResamplerTo16k(inputSampleRate: asbd.mSampleRate)
        let capturedAsbd = asbd

        var procID: AudioDeviceIOProcID?
        let createStatus = AudioDeviceCreateIOProcIDWithBlock(&procID, targetDev.id, ioQueue) {
            [weak self] _, inInputData, _, _, _ in
            guard let self else { return }
            self.stateLock.lock()
            let valid = self.isActive && self.generation == myGen
            self.stateLock.unlock()
            guard valid else { return }

            let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInputData))
            guard !buffers.isEmpty else { return }
            let mono = SystemAudioTapCapture.extractMonoFloat(buffers: buffers, asbd: capturedAsbd)
            guard !mono.isEmpty else { return }

            // Pass raw linear 16kHz PCM to NativeDualRecorder so DualTrackAudioProcessor runs
            // reference-aware AEC BEFORE any echo-aware microphone AGC!
            let (pcm, level) = localResampler.process(monoSamples: mono)
            if !pcm.isEmpty || level > 0 {
                self.onPcmSamples?(pcm, level)
            }
        }

        if createStatus == noErr, let validProcID = procID {
            let startStatus = AudioDeviceStart(targetDev.id, validProcID)
            if startStatus == noErr {
                self.activeDeviceID = targetDev.id
                self.ioProcID = validProcID
                installActiveDeviceListeners(deviceID: targetDev.id)
                return
            }
            _ = AudioDeviceDestroyIOProcID(targetDev.id, validProcID)
        }

        // Fallback to plain AVAudioEngine only if HAL failed on the system default device
        if targetDev.isDefault {
            try startFallbackAVAudioEngine(myGen: myGen)
            return
        }

        throw MeetingScribeAudioError.captureSetupFailed(
            "无法启动麦克风「\(targetDev.name)」（CoreAudio 错误码 \(createStatus)）。请尝试切换其他麦克风或检查麦克风权限。"
        )
    }

    private func startFallbackAVAudioEngine(myGen: UInt64) throws {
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

        inputNode.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            guard let self, let channelData = buffer.floatChannelData else { return }
            self.stateLock.lock()
            let valid = self.isActive && self.generation == myGen
            self.stateLock.unlock()
            guard valid else { return }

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

        fallbackConfigObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: audioEngine,
            queue: nil
        ) { [weak self] _ in
            self?.scheduleRestart()
        }

        audioEngine.prepare()
        try audioEngine.start()
        self.fallbackEngine = audioEngine
    }

    private func installActiveDeviceListeners(deviceID: AudioDeviceID) {
        removeActiveDeviceListeners()
        guard deviceID != AudioDeviceID(kAudioObjectUnknown) else { return }
        listenedDeviceID = deviceID

        var srAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let srBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.scheduleRestart()
        }
        if AudioObjectAddPropertyListenerBlock(deviceID, &srAddr, controlQueue, srBlock) == noErr {
            deviceSampleRateListenerBlock = srBlock
        }

        var aliveAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceIsAlive,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let aliveBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.scheduleRestart()
        }
        if AudioObjectAddPropertyListenerBlock(deviceID, &aliveAddr, controlQueue, aliveBlock) == noErr {
            deviceAliveListenerBlock = aliveBlock
        }
    }

    private func removeActiveDeviceListeners() {
        let devID = listenedDeviceID
        if devID != AudioDeviceID(kAudioObjectUnknown) {
            if let srBlock = deviceSampleRateListenerBlock {
                var srAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioDevicePropertyNominalSampleRate,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                _ = AudioObjectRemovePropertyListenerBlock(devID, &srAddr, controlQueue, srBlock)
            }
            if let aliveBlock = deviceAliveListenerBlock {
                var aliveAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioDevicePropertyDeviceIsAlive,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                _ = AudioObjectRemovePropertyListenerBlock(devID, &aliveAddr, controlQueue, aliveBlock)
            }
        }
        deviceSampleRateListenerBlock = nil
        deviceAliveListenerBlock = nil
        listenedDeviceID = AudioDeviceID(kAudioObjectUnknown)
    }

    private func installDefaultInputDeviceListener() {
        removeDefaultInputDeviceListener()
        var inAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            guard let self else { return }
            self.stateLock.lock()
            let pref = (self.preferredDeviceUID ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            self.stateLock.unlock()
            // Only auto-rebind on system default change when user chose "follow system default"
            if pref.isEmpty {
                self.scheduleRestart()
            }
        }
        if AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &inAddr, controlQueue, block) == noErr {
            defaultInputListenerBlock = block
        }
    }

    private func removeDefaultInputDeviceListener() {
        if let block = defaultInputListenerBlock {
            var inAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            _ = AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &inAddr, controlQueue, block)
            defaultInputListenerBlock = nil
        }
    }

    private func scheduleRestart() {
        stateLock.lock()
        let active = self.isActive
        stateLock.unlock()
        guard active else { return }

        pendingRestartWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let stillActive = self.isActive
            self.stateLock.unlock()
            guard stillActive else { return }
            self.stopPipelineOnly()
            try? self.startPipelineLocked()
        }
        pendingRestartWork = work
        controlQueue.asyncAfter(deadline: .now() + 0.35, execute: work)
    }

    private func stopPipelineOnly() {
        stateLock.lock()
        self.generation &+= 1
        stateLock.unlock()

        removeActiveDeviceListeners()

        if let proc = ioProcID, activeDeviceID != AudioDeviceID(kAudioObjectUnknown) {
            _ = AudioDeviceStop(activeDeviceID, proc)
            _ = AudioDeviceDestroyIOProcID(activeDeviceID, proc)
        }
        ioProcID = nil
        activeDeviceID = AudioDeviceID(kAudioObjectUnknown)

        if let obs = fallbackConfigObserver {
            NotificationCenter.default.removeObserver(obs)
            fallbackConfigObserver = nil
        }
        if let engine = fallbackEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        fallbackEngine = nil
    }

    func stop() {
        stateLock.lock()
        self.isActive = false
        self.generation &+= 1
        stateLock.unlock()

        pendingRestartWork?.cancel()
        pendingRestartWork = nil
        removeDefaultInputDeviceListener()
        stopPipelineOnly()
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
    let activeMicName: String
    let activeMicUid: String
    let activeMicIsVirtual: Bool
    let activeMicMuted: Bool
}

struct RecorderStopInfo {
    let sessionId: String
    let durationSec: Double
    let title: String
    let mode: String
}

final class NativeDualRecorder {
    private static let preferredMicDefaultsKey = "ms_preferred_mic_uid"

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
    private var dualProcessor: DualTrackAudioProcessor?

    private var micLevel: Float = 0
    private var remoteLevel: Float = 0
    private var lastMicUpdate = Date.distantPast
    private var lastRemoteUpdate = Date.distantPast
    private var activeMicDevice: AudioInputDeviceInfo?

    var preferredMicUID: String {
        get { UserDefaults.standard.string(forKey: Self.preferredMicDefaultsKey) ?? "" }
        set {
            let clean = newValue.trimmingCharacters(in: .whitespacesAndNewlines)
            if clean.isEmpty {
                UserDefaults.standard.removeObject(forKey: Self.preferredMicDefaultsKey)
            } else {
                UserDefaults.standard.set(clean, forKey: Self.preferredMicDefaultsKey)
            }
        }
    }

    func listAudioInputsPayload() -> [String: Any] {
        let devices = AudioInputDeviceCatalog.listInputDevices()
        let selected = preferredMicUID
        stateLock.lock()
        let curActive = activeMicDevice
        stateLock.unlock()
        let resolved = curActive ?? AudioInputDeviceCatalog.resolveInputDevice(preferredUID: selected)
        return [
            "devices": devices.map { $0.toDictionary() },
            "selectedUid": selected,
            "activeUid": resolved?.uid ?? "",
            "activeName": resolved?.name ?? "",
            "activeIsVirtual": resolved?.isVirtual ?? false,
            "activeMuted": resolved?.isMuted ?? false,
        ]
    }

    func setPreferredMicDevice(uid: String) throws -> [String: Any] {
        preferredMicUID = uid
        stateLock.lock()
        let cap = isRecording ? micCapture : nil
        let proc = dualProcessor
        stateLock.unlock()
        if let cap {
            proc?.resetForDeviceSwitch()
            try cap.switchDevice(preferredDeviceUID: uid.isEmpty ? nil : uid)
        } else {
            let resolved = AudioInputDeviceCatalog.resolveInputDevice(preferredUID: uid)
            stateLock.lock()
            activeMicDevice = resolved
            stateLock.unlock()
        }
        return listAudioInputsPayload()
    }

    func currentSnapshot() -> RecorderStatusSnapshot {
        stateLock.lock()
        let activeDev = activeMicDevice
        let rec = isRecording
        let paused = isPaused
        let sid = sessionId
        let m = mode
        let t = title
        let now = Date()
        let elapsed = activeElapsedLocked(at: now)
        let mLv = (!rec || paused || now.timeIntervalSince(lastMicUpdate) > 0.28) ? Float(0) : micLevel
        let rLv = (!rec || paused || now.timeIntervalSince(lastRemoteUpdate) > 0.28) ? Float(0) : remoteLevel
        let autoSt = autoStarted
        stateLock.unlock()

        let resolved = activeDev ?? AudioInputDeviceCatalog.resolveInputDevice(preferredUID: preferredMicUID)
        return RecorderStatusSnapshot(
            isRecording: rec,
            isPaused: paused,
            sessionId: sid,
            mode: m,
            title: t,
            elapsedSec: elapsed,
            micLevel: mLv,
            remoteLevel: rLv,
            autoStarted: autoSt,
            activeMicName: resolved?.name ?? "",
            activeMicUid: resolved?.uid ?? "",
            activeMicIsVirtual: resolved?.isVirtual ?? false,
            activeMicMuted: resolved?.isMuted ?? false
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
                    let proc = DualTrackAudioProcessor(dualMode: mode == "dual")
                    self.stateLock.lock()
                    self.dualProcessor = proc
                    self.stateLock.unlock()

                    if needsMic {
                        mWriter = try Wav16kTrackWriter(url: dir.appendingPathComponent("mic.wav"))
                        let cap = MicrophoneCapture()
                        cap.onPcmSamples = { [weak self] pcm, level in
                            self?.handleTrackSamples(source: "mic", pcm: pcm, level: level)
                        }
                        cap.onActiveDeviceChanged = { [weak self] devInfo in
                            guard let self else { return }
                            self.stateLock.lock()
                            self.activeMicDevice = devInfo
                            self.stateLock.unlock()
                        }
                        let prefUid = self.preferredMicUID
                        try cap.start(preferredDeviceUID: prefUid.isEmpty ? nil : prefUid)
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
        dualProcessor = nil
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
        let proc = dualProcessor
        stateLock.unlock()

        guard active else { return }

        var samplesToWrite = pcm
        var meterLevel = level
        if source == "remote" {
            proc?.pushRemote(pcm: pcm)
        } else if let proc, !pcm.isEmpty {
            let processed = proc.processMic(pcm: pcm)
            samplesToWrite = processed.pcm
            meterLevel = processed.level
        }

        stateLock.lock()
        if isRecording && !isPaused {
            if source == "mic" {
                micLevel = meterLevel
                lastMicUpdate = Date()
            } else {
                remoteLevel = meterLevel
                lastRemoteUpdate = Date()
            }
        }
        stateLock.unlock()

        guard let writer, !samplesToWrite.isEmpty else { return }
        writer.append(samples: samplesToWrite, activeElapsedSec: elapsed)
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

        // 1b. Test MicAutoGainProcessor: boosts quiet high-SNR speech without amplifying dead silence or steady room noise
        let agc = MicAutoGainProcessor()
        // Seed low headset noise floor (~0.00007, matching real 18:16 profile)
        _ = agc.process([Float](repeating: 0.00007, count: 2048))
        var quietVoice = [Float](repeating: 0, count: 2048)
        for i in 0..<2048 {
            quietVoice[i] = 0.004 * sinf(2.0 * .pi * 220.0 * Float(i) / 48000.0)
        }
        var agcBoosted: [Float] = []
        for _ in 0..<8 {
            let (b, _, _) = agc.process(quietVoice)
            agcBoosted = b
        }
        let agcPeak = agcBoosted.reduce(Float(0)) { max($0, abs($1)) }
        guard agcPeak >= 0.03 else {
            fputs("Self-test failed: MicAutoGainProcessor did not boost quiet speech (peak=\(agcPeak))\n", stderr)
            return false
        }
        let agcSilence = MicAutoGainProcessor()
        let (_, _, silGain) = agcSilence.process([Float](repeating: 0.00005, count: 2048))
        guard silGain <= 1.05 else {
            fputs("Self-test failed: MicAutoGainProcessor amplified near-silence (gain=\(silGain))\n", stderr)
            return false
        }
        // Negative: steady office room ambient noise (~0.005) must stay unamplified
        let agcRoom = MicAutoGainProcessor()
        var roomGain: Float = 1.0
        for _ in 0..<12 {
            let (_, _, g) = agcRoom.process([Float](repeating: 0.005, count: 2048))
            roomGain = g
        }
        guard roomGain <= 1.1 else {
            fputs("Self-test failed: MicAutoGainProcessor amplified steady room noise (gain=\(roomGain))\n", stderr)
            return false
        }
        guard rmsToMeterLevel(0.015) >= 0.2 && rmsToMeterLevel(0.001) == 0.0 else {
            fputs("Self-test failed: perceptual dB meter scale invalid\n", stderr)
            return false
        }

        // 1c. Test DualTrackAudioProcessor: crushes speaker echo, keeps quiet room flat 0, preserves double-talk & quiet near-end speech
        let dualProc = DualTrackAudioProcessor(dualMode: true)
        let lagSamples = 640 // 40 ms acoustic lag
        var remSig = [Int16](repeating: 0, count: 32000) // 2.0s speech-like broadband signal
        for i in 0..<remSig.count {
            let t = Float(i) / 16000.0
            let env: Float = 0.5 + 0.5 * sinf(2.0 * .pi * 3.1 * t)
            let v = env * (0.14 * sinf(2.0 * .pi * 260.0 * t) + 0.11 * sinf(2.0 * .pi * 730.0 * t) + 0.08 * sinf(2.0 * .pi * 1490.0 * t))
            remSig[i] = Int16(max(-1.0, min(1.0, v)) * 32767.0)
        }
        var echoMic = [Int16](repeating: 0, count: 32000)
        for i in lagSamples..<echoMic.count {
            echoMic[i] = Int16(Float(remSig[i - lagSamples]) * 0.18)
        }
        var echoActiveFrames = 0
        var echoTailSq: Double = 0
        var echoTailN = 0
        for f in 0..<200 {
            let s = f * 160
            dualProc.pushRemote(pcm: Array(remSig[s..<(s + 160)]))
            let (out, vu) = dualProc.processMic(pcm: Array(echoMic[s..<(s + 160)]))
            if f >= 40 { // after 400ms initial convergence
                if vu > 0.08 { echoActiveFrames += 1 }
                for x in out { let fv = Double(x) / 32768.0; echoTailSq += fv * fv; echoTailN += 1 }
            }
        }
        let echoOutRms = sqrt(echoTailSq / Double(max(1, echoTailN)))
        guard echoActiveFrames <= 3 && echoOutRms < 0.005 else {
            fputs("Self-test failed: DualTrackAudioProcessor leaked speaker echo (activeFrames=\(echoActiveFrames), outRms=\(echoOutRms))\n", stderr)
            return false
        }
        // Double-talk on same processor: loud uncorrelated near-end voice breaks through cleanly
        var dtActiveFrames = 0
        var dtOutSq: Double = 0
        var dtOutN = 0
        for f in 0..<100 {
            let s = f * 160
            let rChunk = Array(remSig[s..<(s + 160)])
            var mChunk = [Int16](repeating: 0, count: 160)
            for j in 0..<160 {
                let idx = s + j
                let t = Float(idx) / 16000.0
                let echoPart = (idx >= lagSamples) ? Float(remSig[idx - lagSamples]) / 32768.0 * 0.18 : 0.0
                let nearVoice: Float = 0.22 * sinf(2.0 * .pi * 410.0 * t + 0.7) + 0.12 * sinf(2.0 * .pi * 980.0 * t)
                let comb = max(-1.0, min(1.0, echoPart + nearVoice))
                mChunk[j] = Int16(comb * 32767.0)
            }
            dualProc.pushRemote(pcm: rChunk)
            let (out, vu) = dualProc.processMic(pcm: mChunk)
            if f >= 15 {
                if vu > 0.25 { dtActiveFrames += 1 }
                for x in out { let fv = Double(x) / 32768.0; dtOutSq += fv * fv; dtOutN += 1 }
            }
        }
        let dtOutRms = sqrt(dtOutSq / Double(max(1, dtOutN)))
        guard dtActiveFrames >= 50 && dtOutRms >= 0.08 else {
            fputs("Self-test failed: DualTrackAudioProcessor suppressed double-talk (activeFrames=\(dtActiveFrames), outRms=\(dtOutRms))\n", stderr)
            return false
        }
        // Quiet room (remote silent, steady ambient floor ~0.004) must stay VU=0.0
        let roomProc = DualTrackAudioProcessor(dualMode: true)
        let silent160 = [Int16](repeating: 0, count: 160)
        var roomMaxVu: Float = 0
        for f in 0..<60 {
            var room160 = [Int16](repeating: 0, count: 160)
            for j in 0..<160 {
                let v: Float = ((f * 160 + j) % 2 == 0 ? 0.004 : -0.004)
                room160[j] = Int16(v * 32767.0)
            }
            roomProc.pushRemote(pcm: silent160)
            let (_, vu) = roomProc.processMic(pcm: room160)
            if vu > roomMaxVu { roomMaxVu = vu }
        }
        guard roomMaxVu == 0.0 else {
            fputs("Self-test failed: DualTrackAudioProcessor false-triggered VU in quiet room (maxVu=\(roomMaxVu))\n", stderr)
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
