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
        var level = Math.Min(1.0f, rms * 3.5f);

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
