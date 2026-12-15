using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Text;

namespace MeetingScribe.Core;

public static class Wav16kFormat
{
    public const int SampleRate = 16000;
    public const int Channels = 1;
    public const int BitsPerSample = 16;

    public static byte[] MakeHeader(uint dataByteCount)
    {
        var header = new byte[44];
        Encoding.ASCII.GetBytes("RIFF", header.AsSpan(0, 4));
        BinaryPrimitives.WriteUInt32LittleEndian(header.AsSpan(4, 4), unchecked(36u + dataByteCount));
        Encoding.ASCII.GetBytes("WAVE", header.AsSpan(8, 4));
        Encoding.ASCII.GetBytes("fmt ", header.AsSpan(12, 4));
        BinaryPrimitives.WriteUInt32LittleEndian(header.AsSpan(16, 4), 16u);
        BinaryPrimitives.WriteUInt16LittleEndian(header.AsSpan(20, 2), 1); // PCM
        BinaryPrimitives.WriteUInt16LittleEndian(header.AsSpan(22, 2), Channels);
        BinaryPrimitives.WriteUInt32LittleEndian(header.AsSpan(24, 4), SampleRate);
        BinaryPrimitives.WriteUInt32LittleEndian(header.AsSpan(28, 4), SampleRate * Channels * (BitsPerSample / 8));
        BinaryPrimitives.WriteUInt16LittleEndian(header.AsSpan(32, 2), Channels * (BitsPerSample / 8));
        BinaryPrimitives.WriteUInt16LittleEndian(header.AsSpan(34, 2), BitsPerSample);
        Encoding.ASCII.GetBytes("data", header.AsSpan(36, 4));
        BinaryPrimitives.WriteUInt32LittleEndian(header.AsSpan(40, 4), dataByteCount);
        return header;
    }
}

public sealed class Wav16kTrackWriter : IDisposable
{
    public string FilePath { get; }
    private readonly FileStream _stream;
    private readonly object _lock = new();
    private long _samplesWritten;
    private long _unsyncedSamples;
    private bool _finalized;

    public long SamplesWritten
    {
        get
        {
            lock (_lock)
            {
                return _samplesWritten;
            }
        }
    }

    public Wav16kTrackWriter(string filePath)
    {
        FilePath = filePath;
        var parent = Path.GetDirectoryName(filePath);
        if (!string.IsNullOrEmpty(parent))
        {
            Directory.CreateDirectory(parent);
        }

        _stream = new FileStream(filePath, FileMode.Create, FileAccess.ReadWrite, FileShare.Read);
        var header = Wav16kFormat.MakeHeader(0);
        _stream.Write(header, 0, header.Length);
        _stream.Flush();
    }

    public void Append(ReadOnlySpan<short> samples, double? activeElapsedSec = null)
    {
        if (samples.IsEmpty) return;
        lock (_lock)
        {
            if (_finalized) return;

            if (activeElapsedSec.HasValue)
            {
                var expectedEnd = (long)(Math.Max(0.0, activeElapsedSec.Value) * Wav16kFormat.SampleRate);
                var projectedEnd = _samplesWritten + samples.Length;
                var gap = expectedEnd - projectedEnd;
                if (gap > 1280)
                {
                    WriteZerosLocked(gap);
                }
            }

            WriteSamplesLocked(samples);
            if (_unsyncedSamples >= Wav16kFormat.SampleRate)
            {
                UpdateHeaderLocked();
                _unsyncedSamples = 0;
            }
        }
    }

    public void FinalizeTrack(double? totalElapsedSec = null)
    {
        lock (_lock)
        {
            if (_finalized) return;
            if (totalElapsedSec.HasValue)
            {
                var targetSamples = (long)(Math.Max(0.0, totalElapsedSec.Value) * Wav16kFormat.SampleRate);
                if (targetSamples > _samplesWritten)
                {
                    WriteZerosLocked(targetSamples - _samplesWritten);
                }
            }
            UpdateHeaderLocked();
            _stream.Flush(flushToDisk: true);
            _stream.Dispose();
            _finalized = true;
        }
    }

    private void WriteZerosLocked(long count)
    {
        var zeros = new byte[16000]; // 8000 Int16 samples
        var remaining = count;
        while (remaining > 0)
        {
            var batch = (int)Math.Min(remaining, 8000);
            _stream.Write(zeros, 0, batch * 2);
            _samplesWritten += batch;
            _unsyncedSamples += batch;
            remaining -= batch;
        }
    }

    private void WriteSamplesLocked(ReadOnlySpan<short> samples)
    {
        var bytes = new byte[samples.Length * 2];
        for (var i = 0; i < samples.Length; i++)
        {
            BinaryPrimitives.WriteInt16LittleEndian(bytes.AsSpan(i * 2, 2), samples[i]);
        }
        _stream.Write(bytes, 0, bytes.Length);
        _samplesWritten += samples.Length;
        _unsyncedSamples += samples.Length;
    }

    private void UpdateHeaderLocked()
    {
        var dataBytes = (uint)Math.Min((long)(uint.MaxValue - 36u), _samplesWritten * 2L);
        var header = Wav16kFormat.MakeHeader(dataBytes);
        var currentPos = _stream.Position;
        _stream.Seek(0, SeekOrigin.Begin);
        _stream.Write(header, 0, header.Length);
        _stream.Seek(currentPos, SeekOrigin.Begin);
        _stream.Flush();
    }

    public void Dispose()
    {
        FinalizeTrack();
    }
}

public static class AudioMeterMath
{
    public static float RmsToMeterLevel(float rms)
    {
        if (rms <= 0.0025f)
        {
            return 0f;
        }
        var db = 20.0f * MathF.Log10(MathF.Max(rms, 1e-6f));
        var norm = (db + 48.0f) / 42.0f;
        return Math.Clamp(norm, 0f, 1f);
    }
}

/// <summary>
/// Smooth speech-aware microphone auto-gain (AGC) with adaptive ambient noise floor and soft limiter.
/// Boosts quiet high-SNR inputs (Bluetooth HFP / low-gain headsets / far-field mics) up to ~+23 dB
/// while keeping steady room/fan noise unamplified (~1.0x) and never boosting pure silence.
/// </summary>
public sealed class MicAutoGainProcessor
{
    private float _currentGain = 1.0f;
    private float _noiseFloorRms = 0.0005f;
    private bool _initializedFloor;
    private const float TargetRms = 0.095f;
    private const float MaxGain = 14.0f;
    private const float MinGain = 1.0f;

    public (float[] Boosted, float RawPeak, float AppliedGain) Process(ReadOnlySpan<float> samples)
    {
        if (samples.IsEmpty)
        {
            return (Array.Empty<float>(), 0f, _currentGain);
        }

        double sumSq = 0;
        float rawPeak = 0;
        for (var i = 0; i < samples.Length; i++)
        {
            var s = samples[i];
            sumSq += (double)s * s;
            var a = MathF.Abs(s);
            if (a > rawPeak) rawPeak = a;
        }
        var rms = (float)Math.Sqrt(sumSq / samples.Length);

        if (!_initializedFloor)
        {
            _initializedFloor = true;
            _noiseFloorRms = Math.Clamp(rms, 0.00005f, 0.015f);
        }
        else if (rms < _noiseFloorRms)
        {
            _noiseFloorRms = _noiseFloorRms * 0.85f + rms * 0.15f;
        }
        else if (rms < _noiseFloorRms * 2.8f)
        {
            _noiseFloorRms = _noiseFloorRms * 0.96f + rms * 0.04f;
        }
        else
        {
            _noiseFloorRms = _noiseFloorRms * 0.998f + rms * 0.002f;
        }
        _noiseFloorRms = Math.Clamp(_noiseFloorRms, 0.00005f, 0.015f);

        var speechGate = MathF.Max(0.0008f, _noiseFloorRms * 3.0f);
        var maxSafeGain = Math.Clamp(0.025f / MathF.Max(_noiseFloorRms, 0.0001f), MinGain, MaxGain);
        if (rms >= speechGate)
        {
            var desiredByRms = TargetRms / MathF.Max(rms, 1e-5f);
            var desiredByPeak = 0.82f / MathF.Max(rawPeak, 1e-5f);
            var desired = Math.Clamp(MathF.Min(desiredByRms, desiredByPeak), MinGain, maxSafeGain);
            _currentGain = desired < _currentGain
                ? _currentGain * 0.45f + desired * 0.55f
                : _currentGain * 0.72f + desired * 0.28f;
        }
        else if (rms < speechGate * 0.8f)
        {
            _currentGain = MinGain + (_currentGain - MinGain) * 0.992f;
            if (_currentGain < MinGain + 0.01f) _currentGain = MinGain;
        }

        var gain = _currentGain;
        var output = new float[samples.Length];
        if (MathF.Abs(gain - 1.0f) < 0.02f)
        {
            samples.CopyTo(output);
            return (output, rawPeak, 1.0f);
        }

        for (var i = 0; i < samples.Length; i++)
        {
            var v = samples[i] * gain;
            if (v > 0.88f)
            {
                output[i] = 0.88f + 0.12f * MathF.Tanh((v - 0.88f) / 0.12f);
            }
            else if (v < -0.88f)
            {
                output[i] = -0.88f + 0.12f * MathF.Tanh((v + 0.88f) / 0.12f);
            }
            else
            {
                output[i] = v;
            }
        }
        return (output, rawPeak, gain);
    }
}

/// <summary>
/// Real-time 16 kHz dual-track acoustic echo canceller (NLMS + waveform/envelope DTD + residual echo gate)
/// paired with echo-aware AGC and a noise-floor-calibrated perceptual VU meter.
/// Mirrors macOS DualTrackAudioProcessor identically so Windows loudspeaker meetings never amplify echo.
/// </summary>
public sealed class DualTrackAudioProcessor
{
    private readonly object _lock = new();
    private readonly bool _dualMode;
    private const int FrameLen = 160;      // 10 ms at 16 kHz
    private const int RemBufLen = 6400;    // 400 ms reference lookback
    private const int MicHistLen = 1024;   // 64 ms waveform xcorr window
    private const int EnvLen = 200;        // 2.0 s of 10 ms envelopes
    private const int NlmsLen = 128;       // 8 ms adaptive FIR around fine lag

    private readonly float[] _remBuf = new float[RemBufLen];
    private readonly float[] _micHist = new float[MicHistLen];
    private readonly float[] _remEnv = new float[EnvLen];
    private readonly float[] _micEnv = new float[EnvLen];
    private readonly float[] _nlmsW = new float[NlmsLen];
    private readonly List<float> _remPending = new();
    private readonly List<float> _micPending = new();

    private int _envCount;
    private int _frameIdx;

    private bool _echoCoupled;
    private bool _leakInitialized;
    private int _estLagSamples = 640;
    private float _estLeakRatio = 0.08f;
    private float _lastWaveCorr;
    private int _consecutiveWaveHits;
    private int _couplingHits;
    private int _echoHoldFrames;

    private float _gateGain = 1.0f;
    private float _agcGain = 1.0f;
    private float _noiseFloor = 0.001f;
    private bool _floorInit;
    private float _lastVu;

    public DualTrackAudioProcessor(bool dualMode)
    {
        _dualMode = dualMode;
    }

    public void ResetForDeviceSwitch()
    {
        lock (_lock)
        {
            Array.Clear(_nlmsW, 0, _nlmsW.Length);
            _echoCoupled = false;
            _leakInitialized = false;
            _consecutiveWaveHits = 0;
            _couplingHits = 0;
            _echoHoldFrames = 0;
            _lastWaveCorr = 0;
            _gateGain = 1.0f;
            _agcGain = 1.0f;
            _floorInit = false;
            _micPending.Clear();
        }
    }

    public void PushRemote(ReadOnlySpan<short> pcm)
    {
        if (!_dualMode || pcm.IsEmpty) return;
        lock (_lock)
        {
            const float scale = 1.0f / 32768.0f;
            for (var i = 0; i < pcm.Length; i++)
            {
                _remPending.Add(pcm[i] * scale);
            }

            var offset = 0;
            while (_remPending.Count - offset >= FrameLen)
            {
                Array.Copy(_remBuf, FrameLen, _remBuf, 0, RemBufLen - FrameLen);
                double sumSq = 0;
                for (var i = 0; i < FrameLen; i++)
                {
                    var v = _remPending[offset + i];
                    _remBuf[RemBufLen - FrameLen + i] = v;
                    sumSq += (double)v * v;
                }
                var rms = (float)Math.Sqrt(sumSq / FrameLen);
                Array.Copy(_remEnv, 1, _remEnv, 0, EnvLen - 1);
                _remEnv[EnvLen - 1] = rms;
                offset += FrameLen;
            }
            if (offset > 0)
            {
                _remPending.RemoveRange(0, offset);
            }
        }
    }

    public (short[] Pcm, float Level) ProcessMic(ReadOnlySpan<short> pcm)
    {
        if (pcm.IsEmpty) return (Array.Empty<short>(), 0f);
        lock (_lock)
        {
            const float scale = 1.0f / 32768.0f;
            for (var i = 0; i < pcm.Length; i++)
            {
                _micPending.Add(pcm[i] * scale);
            }

            var outPcm = new List<short>(pcm.Length);
            var maxVu = 0f;
            var processedAny = false;
            var offset = 0;
            var frame = new float[FrameLen];

            while (_micPending.Count - offset >= FrameLen)
            {
                for (var i = 0; i < FrameLen; i++) frame[i] = _micPending[offset + i];
                offset += FrameLen;
                var (outFrame, vu) = ProcessMicFrameLocked(frame);
                processedAny = true;
                if (vu > maxVu) maxVu = vu;
                for (var i = 0; i < outFrame.Length; i++)
                {
                    var c = Math.Clamp(outFrame[i], -1.0f, 1.0f);
                    outPcm.Add((short)(c * 32767.0f));
                }
            }
            if (offset > 0)
            {
                _micPending.RemoveRange(0, offset);
            }
            if (processedAny)
            {
                _lastVu = maxVu;
            }
            return (outPcm.ToArray(), _lastVu);
        }
    }

    private (float Corr, int Lag) FastWaveXcorrLocked(int lagMin, int lagMax, int step)
    {
        const int subCount = MicHistLen / 2;
        float mMean = 0;
        for (var i = 0; i < subCount; i++) mMean += _micHist[i * 2];
        mMean /= subCount;

        var mZero = new float[subCount];
        float mNormSq = 0;
        for (var i = 0; i < subCount; i++)
        {
            var v = _micHist[i * 2] - mMean;
            mZero[i] = v;
            mNormSq += v * v;
        }
        var mNorm = MathF.Sqrt(mNormSq);
        if (mNorm < 1e-6f) return (0f, _estLagSamples);

        float bestC = 0;
        var bestLag = _estLagSamples;
        var lo = Math.Max(0, lagMin);
        var hi = Math.Min(RemBufLen - MicHistLen, lagMax);
        for (var lag = lo; lag <= hi; lag += step)
        {
            var start = RemBufLen - lag - MicHistLen;
            float rMean = 0;
            for (var i = 0; i < subCount; i++) rMean += _remBuf[start + i * 2];
            rMean /= subCount;

            float dot = 0;
            float rNormSq = 0;
            for (var i = 0; i < subCount; i++)
            {
                var rv = _remBuf[start + i * 2] - rMean;
                dot += mZero[i] * rv;
                rNormSq += rv * rv;
            }
            var rNorm = MathF.Sqrt(rNormSq);
            if (rNorm >= 1e-5f)
            {
                var c = MathF.Abs(dot) / (mNorm * rNorm + 1e-12f);
                if (c > bestC)
                {
                    bestC = c;
                    bestLag = lag;
                }
            }
        }
        return (bestC, bestLag);
    }

    private void UpdateEnvelopeModelLocked()
    {
        var cnt = Math.Min(_envCount, EnvLen);
        if (cnt < 40) return;
        var baseIdx = EnvLen - cnt;

        float bestC = 0;
        var bestLagF = _estLagSamples / FrameLen;
        var evaluatedAnyLag = false;
        for (var lf = 0; lf <= 21; lf++)
        {
            var nPairs = cnt - lf;
            if (nPairs < 30) continue;
            float sumA = 0, sumB = 0;
            var activeN = 0;
            for (var i = 0; i < nPairs; i++)
            {
                var a = _remEnv[baseIdx + i];
                if (a > 0.008f)
                {
                    sumA += a;
                    sumB += _micEnv[baseIdx + i + lf];
                    activeN++;
                }
            }
            if (activeN < 15) continue;
            evaluatedAnyLag = true;
            var meanA = sumA / activeN;
            var meanB = sumB / activeN;
            float cov = 0, varA = 0, varB = 0;
            for (var i = 0; i < nPairs; i++)
            {
                var a = _remEnv[baseIdx + i];
                if (a > 0.008f)
                {
                    var da = a - meanA;
                    var db = _micEnv[baseIdx + i + lf] - meanB;
                    cov += da * db;
                    varA += da * da;
                    varB += db * db;
                }
            }
            if (varA > 1e-12f && varB > 1e-12f)
            {
                var c = cov / MathF.Sqrt(varA * varB);
                if (c > bestC)
                {
                    bestC = c;
                    bestLagF = lf;
                }
            }
        }

        if (bestC >= 0.40f)
        {
            _echoCoupled = true;
            _couplingHits = Math.Min(10, _couplingHits + 2);
            var ratios = new List<float>();
            var nPairs = cnt - bestLagF;
            for (var i = 0; i < nPairs; i++)
            {
                var a = _remEnv[baseIdx + i];
                if (a > 0.012f)
                {
                    ratios.Add(_micEnv[baseIdx + i + bestLagF] / MathF.Max(a, 1e-5f));
                }
            }
            if (ratios.Count >= 12)
            {
                ratios.Sort();
                var med = Math.Clamp(ratios[ratios.Count / 2], 0.003f, 1.2f);
                _estLeakRatio = _leakInitialized ? (_estLeakRatio * 0.65f + med * 0.35f) : med;
                _leakInitialized = true;
            }
        }
        else if (evaluatedAnyLag && bestC < 0.18f && _lastWaveCorr < 0.25f)
        {
            _couplingHits = Math.Max(0, _couplingHits - 1);
            if (_couplingHits == 0) _echoCoupled = false;
        }
    }

    private (float[] Out, float Vu) ProcessMicFrameLocked(float[] frame)
    {
        _frameIdx++;
        _envCount++;

        Array.Copy(_micHist, FrameLen, _micHist, 0, MicHistLen - FrameLen);
        Array.Copy(frame, 0, _micHist, MicHistLen - FrameLen, FrameLen);

        double rawSumSq = 0;
        for (var i = 0; i < FrameLen; i++) rawSumSq += (double)frame[i] * frame[i];
        var rawRms = (float)Math.Sqrt(rawSumSq / FrameLen);

        Array.Copy(_micEnv, 1, _micEnv, 0, EnvLen - 1);
        _micEnv[EnvLen - 1] = rawRms;

        float remRecentPeak = 0;
        if (_dualMode)
        {
            for (var i = EnvLen - 26; i < EnvLen; i++)
            {
                if (_remEnv[i] > remRecentPeak) remRecentPeak = _remEnv[i];
            }
        }
        var remActive = _dualMode && remRecentPeak > 0.008f;

        if (_dualMode && _frameIdx % 20 == 0)
        {
            UpdateEnvelopeModelLocked();
        }

        if (_dualMode)
        {
            var xcorrPeriod = (_frameIdx < 100 || !_echoCoupled || _lastWaveCorr < 0.32f) ? 2 : 4;
            if (remActive && rawRms > 0.0003f && (_frameIdx % xcorrPeriod == 0))
            {
                float c;
                int lag;
                if (_echoCoupled && _lastWaveCorr >= 0.32f)
                {
                    (c, lag) = FastWaveXcorrLocked(Math.Max(0, _estLagSamples - 160), Math.Min(3520, _estLagSamples + 160), 4);
                    if (c < 0.30f)
                    {
                        var coarse = FastWaveXcorrLocked(0, 3520, 16);
                        if (coarse.Corr > c)
                        {
                            (c, lag) = FastWaveXcorrLocked(Math.Max(0, coarse.Lag - 24), Math.Min(3520, coarse.Lag + 24), 2);
                        }
                    }
                }
                else
                {
                    var coarse = FastWaveXcorrLocked(0, 3520, 16);
                    (c, lag) = FastWaveXcorrLocked(Math.Max(0, coarse.Lag - 24), Math.Min(3520, coarse.Lag + 24), 2);
                }

                _lastWaveCorr = c;
                if (c >= 0.38f || (_echoCoupled && c >= 0.30f))
                {
                    _consecutiveWaveHits++;
                    if (Math.Abs(lag - _estLagSamples) > 48) Array.Clear(_nlmsW, 0, _nlmsW.Length);
                    _estLagSamples = lag;
                    if (_consecutiveWaveHits >= 2 || c >= 0.45f)
                    {
                        _echoCoupled = true;
                        _couplingHits = Math.Min(10, _couplingHits + 2);
                    }
                    var lf = Math.Clamp(lag / FrameLen, 0, EnvLen - 1);
                    var rAtLag = _remEnv[EnvLen - 1 - lf];
                    if (rAtLag > 0.008f)
                    {
                        var instRatio = Math.Clamp(rawRms / rAtLag, 0.003f, 1.2f);
                        _estLeakRatio = _leakInitialized ? (_estLeakRatio * 0.72f + instRatio * 0.28f) : instRatio;
                        _leakInitialized = true;
                    }
                }
                else
                {
                    _consecutiveWaveHits = 0;
                }
            }
            else if (!remActive)
            {
                _lastWaveCorr *= 0.85f;
                _consecutiveWaveHits = 0;
            }
        }

        var lagF = Math.Clamp(_estLagSamples / FrameLen, 0, EnvLen - 1);
        var tLo = Math.Max(0, lagF - 2);
        var tHi = Math.Min(EnvLen - 1, lagF + 18);
        float remTailRms = 0;
        if (_dualMode && tHi >= tLo)
        {
            for (var off = tLo; off <= tHi; off++)
            {
                var v = _remEnv[EnvLen - 1 - off];
                if (v > remTailRms) remTailRms = v;
            }
        }
        var expectedEcho = remTailRms * _estLeakRatio;

        var isPureEcho = false;
        var isDoubleTalk = false;
        if (_dualMode)
        {
            if (remActive)
            {
                var strongWaveMatch = (_lastWaveCorr >= 0.42f) || (_echoCoupled && _lastWaveCorr >= 0.28f);
                if (strongWaveMatch)
                {
                    if (_echoCoupled && rawRms > MathF.Max(0.035f, expectedEcho * 3.0f) && _lastWaveCorr < 0.48f)
                    {
                        isDoubleTalk = true;
                    }
                    else
                    {
                        isPureEcho = true;
                        _echoHoldFrames = 15;
                    }
                }
                else if (_echoCoupled && rawRms <= MathF.Max(0.0025f, expectedEcho * 2.3f))
                {
                    isPureEcho = true;
                    _echoHoldFrames = Math.Max(_echoHoldFrames, 12);
                }
                else if (_echoCoupled && rawRms > MathF.Max(0.015f, expectedEcho * 2.3f))
                {
                    isDoubleTalk = true;
                    _echoHoldFrames = 0;
                }
            }
            else if (_echoHoldFrames > 0)
            {
                _echoHoldFrames--;
                if (_echoCoupled && rawRms <= MathF.Max(0.003f, expectedEcho * 2.1f))
                {
                    isPureEcho = true;
                }
            }
        }

        var cleaned = new float[FrameLen];
        Array.Copy(frame, cleaned, FrameLen);
        if (_dualMode && _echoCoupled && remActive)
        {
            const int half = NlmsLen / 2;
            var adapt = isPureEcho && !isDoubleTalk;
            const float mu = 0.25f;
            for (var i = 0; i < FrameLen; i++)
            {
                var refEnd = RemBufLen - FrameLen + i - _estLagSamples + half;
                var refStart = refEnd - NlmsLen;
                if (refStart >= 0 && refEnd <= RemBufLen)
                {
                    float yHat = 0;
                    float normSq = 1e-4f;
                    for (var k = 0; k < NlmsLen; k++)
                    {
                        var xk = _remBuf[refStart + k];
                        yHat += _nlmsW[k] * xk;
                        normSq += xk * xk;
                    }
                    var err = frame[i] - yHat;
                    cleaned[i] = err;
                    if (adapt)
                    {
                        var step = (mu * err) / normSq;
                        for (var k = 0; k < NlmsLen; k++)
                        {
                            _nlmsW[k] += step * _remBuf[refStart + k];
                        }
                    }
                }
            }
        }

        var targetGate = isPureEcho ? 0.015f : 1.0f;
        var gateAlpha = targetGate < _gateGain ? 0.78f : 0.30f;
        _gateGain = _gateGain * (1.0f - gateAlpha) + targetGate * gateAlpha;
        if (_gateGain < 0.995f)
        {
            for (var i = 0; i < FrameLen; i++) cleaned[i] *= _gateGain;
        }

        double cSumSq = 0;
        float cPeak = 0;
        for (var i = 0; i < FrameLen; i++)
        {
            var v = cleaned[i];
            cSumSq += (double)v * v;
            var a = MathF.Abs(v);
            if (a > cPeak) cPeak = a;
        }
        var cRms = (float)Math.Sqrt(cSumSq / FrameLen);

        if (!remActive && !isPureEcho && _echoHoldFrames == 0)
        {
            if (!_floorInit)
            {
                _floorInit = true;
                _noiseFloor = Math.Clamp(cRms, 0.00005f, 0.012f);
            }
            else if (cRms < _noiseFloor)
            {
                _noiseFloor = _noiseFloor * 0.85f + cRms * 0.15f;
            }
            else if (cRms < _noiseFloor * 2.5f)
            {
                _noiseFloor = _noiseFloor * 0.96f + cRms * 0.04f;
            }
            else
            {
                _noiseFloor = _noiseFloor * 0.998f + cRms * 0.002f;
            }
            _noiseFloor = Math.Clamp(_noiseFloor, 0.00005f, 0.012f);

            var speechGate = MathF.Max(0.0008f, _noiseFloor * 3.0f);
            var maxSafeGain = Math.Clamp(0.022f / MathF.Max(_noiseFloor, 0.0001f), 1.0f, 12.0f);
            if (cRms >= speechGate)
            {
                var desByRms = 0.095f / MathF.Max(cRms, 1e-5f);
                var desByPeak = 0.82f / MathF.Max(cPeak, 1e-5f);
                var desired = Math.Clamp(MathF.Min(desByRms, desByPeak), 1.0f, maxSafeGain);
                _agcGain = desired < _agcGain
                    ? _agcGain * 0.45f + desired * 0.55f
                    : _agcGain * 0.78f + desired * 0.22f;
            }
            else
            {
                _agcGain = 1.0f + (_agcGain - 1.0f) * 0.99f;
                if (_agcGain < 1.01f) _agcGain = 1.0f;
            }
        }
        else
        {
            var decay = isPureEcho ? 0.60f : 0.78f;
            _agcGain = 1.0f + (_agcGain - 1.0f) * decay;
            if (_agcGain < 1.01f) _agcGain = 1.0f;
        }

        var output = cleaned;
        if (_agcGain > 1.02f)
        {
            output = new float[FrameLen];
            for (var i = 0; i < FrameLen; i++)
            {
                var v = cleaned[i] * _agcGain;
                if (v > 0.88f) output[i] = 0.88f + 0.12f * MathF.Tanh((v - 0.88f) / 0.12f);
                else if (v < -0.88f) output[i] = -0.88f + 0.12f * MathF.Tanh((v + 0.88f) / 0.12f);
                else output[i] = v;
            }
        }

        double outSumSq = 0;
        for (var i = 0; i < FrameLen; i++) outSumSq += (double)output[i] * output[i];
        var outRms = (float)Math.Sqrt(outSumSq / FrameLen);

        float vu;
        if (isPureEcho || _gateGain < 0.25f)
        {
            vu = 0f;
        }
        else
        {
            var effFloor = MathF.Max(0.0022f, _noiseFloor * _agcGain * 1.45f);
            var excess = MathF.Sqrt(MathF.Max(0f, outRms * outRms - effFloor * effFloor));
            if (excess <= 0.0025f)
            {
                vu = 0f;
            }
            else
            {
                var db = 20.0f * MathF.Log10(MathF.Max(excess, 1e-6f));
                vu = Math.Clamp((db + 44.0f) / 38.0f, 0f, 1f);
            }
        }
        return (output, vu);
    }
}

public sealed class LinearResamplerTo16k
{
    private readonly double _step;
    private readonly List<float> _buffer = new();
    private double _readPos;

    public LinearResamplerTo16k(double inputSampleRate)
    {
        var safeRate = inputSampleRate > 0 ? inputSampleRate : 48000.0;
        _step = safeRate / Wav16kFormat.SampleRate;
    }

    public (short[] Pcm, float RmsLevel) Process(ReadOnlySpan<float> monoSamples)
    {
        if (monoSamples.IsEmpty)
        {
            return (Array.Empty<short>(), 0f);
        }

        double sumSq = 0;
        for (var i = 0; i < monoSamples.Length; i++)
        {
            var s = monoSamples[i];
            sumSq += (double)s * s;
            _buffer.Add(s);
        }
        var rms = (float)Math.Sqrt(sumSq / monoSamples.Length);
        var level = AudioMeterMath.RmsToMeterLevel(rms);

        var estCount = (int)(_buffer.Count / Math.Max(0.1, _step)) + 2;
        var output = new List<short>(estCount);

        if (_step > 1.05)
        {
            while (_readPos + _step <= _buffer.Count)
            {
                var startIdx = Math.Max(0, (int)Math.Floor(_readPos));
                var endIdx = Math.Min(_buffer.Count, Math.Max(startIdx + 1, (int)Math.Floor(_readPos + _step)));
                float acc = 0;
                for (var idx = startIdx; idx < endIdx; idx++)
                {
                    acc += _buffer[idx];
                }
                var val = acc / (endIdx - startIdx);
                var clamped = Math.Clamp(val, -1.0f, 1.0f);
                output.Add((short)(clamped * 32767.0f));
                _readPos += _step;
            }
        }
        else if (Math.Abs(_step - 1.0) <= 0.05)
        {
            var startIdx = (int)Math.Floor(_readPos);
            for (var idx = startIdx; idx < _buffer.Count; idx++)
            {
                var clamped = Math.Clamp(_buffer[idx], -1.0f, 1.0f);
                output.Add((short)(clamped * 32767.0f));
            }
            _readPos = _buffer.Count;
        }
        else
        {
            while ((int)Math.Floor(_readPos) + 1 < _buffer.Count)
            {
                var i0 = (int)Math.Floor(_readPos);
                var frac = (float)(_readPos - i0);
                var val = _buffer[i0] * (1.0f - frac) + _buffer[i0 + 1] * frac;
                var clamped = Math.Clamp(val, -1.0f, 1.0f);
                output.Add((short)(clamped * 32767.0f));
                _readPos += _step;
            }
        }

        var consumed = Math.Min(_buffer.Count, (int)Math.Floor(_readPos));
        if (consumed > 0)
        {
            _buffer.RemoveRange(0, consumed);
            _readPos -= consumed;
        }

        return (output.ToArray(), level);
    }
}

public static class DualWavMixer
{
    public static void MixDualWavsToMixed(string? micPath, string? remotePath, string outputPath)
    {
        var hasMic = !string.IsNullOrWhiteSpace(micPath) && File.Exists(micPath);
        var hasRemote = !string.IsNullOrWhiteSpace(remotePath) && File.Exists(remotePath);

        if (hasMic && !hasRemote)
        {
            File.Copy(micPath!, outputPath, overwrite: true);
            return;
        }
        if (hasRemote && !hasMic)
        {
            File.Copy(remotePath!, outputPath, overwrite: true);
            return;
        }
        if (!hasMic && !hasRemote)
        {
            using var emptyWriter = new Wav16kTrackWriter(outputPath);
            emptyWriter.FinalizeTrack();
            return;
        }

        using var micFs = new FileStream(micPath!, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        using var remFs = new FileStream(remotePath!, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        if (micFs.Length > 44) micFs.Seek(44, SeekOrigin.Begin);
        if (remFs.Length > 44) remFs.Seek(44, SeekOrigin.Begin);

        using var writer = new Wav16kTrackWriter(outputPath);
        const int chunkBytes = 65536;
        var mBuf = new byte[chunkBytes];
        var rBuf = new byte[chunkBytes];

        while (true)
        {
            var mRead = micFs.Read(mBuf, 0, chunkBytes);
            var rRead = remFs.Read(rBuf, 0, chunkBytes);
            var mSamples = mRead / 2;
            var rSamples = rRead / 2;
            var maxCount = Math.Max(mSamples, rSamples);
            if (maxCount == 0) break;

            var mixed = new short[maxCount];
            for (var i = 0; i < maxCount; i++)
            {
                var mv = i < mSamples ? BinaryPrimitives.ReadInt16LittleEndian(mBuf.AsSpan(i * 2, 2)) : 0;
                var rv = i < rSamples ? BinaryPrimitives.ReadInt16LittleEndian(rBuf.AsSpan(i * 2, 2)) : 0;
                var sum = mv + rv;
                mixed[i] = (short)Math.Clamp(sum, short.MinValue, short.MaxValue);
            }
            writer.Append(mixed);
        }
        writer.FinalizeTrack();
    }
}
