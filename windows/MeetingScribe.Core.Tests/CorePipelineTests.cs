using System;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using MeetingScribe.Core;
using Xunit;

namespace MeetingScribe.Core.Tests;

public class CorePipelineTests
{
    [Fact]
    public void ResamplerAndWavTrackWriterAndDualMixerWork()
    {
        var tmpDir = Path.Combine(Path.GetTempPath(), $"ms_win_test_{Guid.NewGuid():N}");
        Directory.CreateDirectory(tmpDir);
        try
        {
            // 1. 48kHz -> 16kHz resampler + RMS
            var resampler = new LinearResamplerTo16k(48000.0);
            var sine = new float[48000];
            for (var i = 0; i < sine.Length; i++)
            {
                sine[i] = 0.5f * MathF.Sin(2.0f * MathF.PI * 440.0f * i / 48000.0f);
            }
            var (resampled, level) = resampler.Process(sine);
            Assert.InRange(resampled.Length, 15900, 16100);
            Assert.True(level > 0.5f);

            // 2. Gap-aligned WAV writer + RIFF header
            var micPath = Path.Combine(tmpDir, "mic.wav");
            var remPath = Path.Combine(tmpDir, "remote.wav");
            var mixPath = Path.Combine(tmpDir, "mixed.wav");

            var chunk = resampled[..3200]; // 0.2s
            using (var micWriter = new Wav16kTrackWriter(micPath))
            {
                micWriter.Append(chunk, activeElapsedSec: 0.2);
                micWriter.Append(chunk, activeElapsedSec: 2.4);
                micWriter.FinalizeTrack(totalElapsedSec: 2.4);
                Assert.True(micWriter.SamplesWritten >= 38000);
                var raw = File.ReadAllBytes(micPath);
                Assert.Equal(44 + micWriter.SamplesWritten * 2, raw.Length);
                Assert.Equal("RIFF", Encoding.ASCII.GetString(raw, 0, 4));
                Assert.Equal("WAVE", Encoding.ASCII.GetString(raw, 8, 4));
            }

            using (var remWriter = new Wav16kTrackWriter(remPath))
            {
                remWriter.Append(resampled, activeElapsedSec: 1.0);
                remWriter.FinalizeTrack(totalElapsedSec: 2.4);
            }

            // 3. Dual-track mixer
            DualWavMixer.MixDualWavsToMixed(micPath, remPath, mixPath);
            var mixBytes = File.ReadAllBytes(mixPath);
            Assert.True(mixBytes.Length > 44);
            Assert.Equal("RIFF", Encoding.ASCII.GetString(mixBytes, 0, 4));
        }
        finally
        {
            Directory.Delete(tmpDir, recursive: true);
        }
    }

    [Fact]
    public void TencentMeetingIdentityPreventsSelfTrigger()
    {
        Assert.False(TencentMeetingIdentity.IsTencentMeetingProcess("MeetingScribe", mainWindowTitle: "腾讯会议纪要助手"));
        Assert.False(TencentMeetingIdentity.IsTencentMeetingProcess("腾讯会议纪要助手", mainWindowTitle: "腾讯会议纪要助手"));
        Assert.False(TencentMeetingIdentity.IsTencentMeetingProcess("WeMeetApp", processId: 1234, ownProcessId: 1234));
        Assert.False(TencentMeetingIdentity.IsTencentMeetingProcess("WeChat", mainWindowTitle: "微信"));
        Assert.True(TencentMeetingIdentity.IsTencentMeetingProcess("WeMeetApp"));
        Assert.True(TencentMeetingIdentity.IsTencentMeetingProcess("wemeetapp.exe"));
        Assert.True(TencentMeetingIdentity.IsTencentMeetingProcess("VooVMeeting.exe"));
        Assert.True(TencentMeetingIdentity.IsTencentMeetingProcess("unknown", mainWindowTitle: "腾讯会议"));
    }

    [Fact]
    public void UpdateLogicVersionCompareAndSha256()
    {
        Assert.True(UpdateLogic.IsNewer("0.4.8", 0, "0.4.7", 407));
        Assert.True(UpdateLogic.IsNewer("v1.0.0", 0, "0.9.9", 99));
        Assert.False(UpdateLogic.IsNewer("0.4.8", 408, "0.4.8", 408));
        Assert.True(UpdateLogic.IsNewer("0.4.8", 409, "0.4.8", 408));

        var tmp = Path.Combine(Path.GetTempPath(), $"ms_sha_{Guid.NewGuid():N}.txt");
        try
        {
            File.WriteAllText(tmp, "hello", new UTF8Encoding(false));
            Assert.Equal("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824", UpdateLogic.Sha256Hex(tmp));
        }
        finally
        {
            File.Delete(tmp);
        }
    }

    [Fact]
    public async Task LocalWebServerServesBundledAssetsAndExtractsReferences()
    {
        var html = "<link rel=\"stylesheet\" href=\"./assets/studio-abc.css\"><script src=\"./assets/studio-def.js\"></script>";
        var refs = LocalWebServer.ExtractRelativeAssets(html);
        Assert.Equal(2, refs.Count);
        Assert.Contains("./assets/studio-abc.css", refs);
        Assert.Contains("./assets/studio-def.js", refs);

        var tmpWeb = Path.Combine(Path.GetTempPath(), $"ms_web_{Guid.NewGuid():N}");
        var tmpCache = Path.Combine(Path.GetTempPath(), $"ms_cache_{Guid.NewGuid():N}");
        Directory.CreateDirectory(tmpWeb);
        try
        {
            await File.WriteAllTextAsync(Path.Combine(tmpWeb, "studio.html"), "<html>studio ok</html>");
            using var srv = new LocalWebServer(bundledWebDir: tmpWeb, cacheDir: tmpCache);
            srv.Start(preferredPort: 0);
            Assert.True(srv.Port > 0);
            using var http = new HttpClient();
            var body = await http.GetStringAsync(srv.StudioUrl);
            Assert.Contains("studio ok", body);
        }
        finally
        {
            Directory.Delete(tmpWeb, recursive: true);
            if (Directory.Exists(tmpCache)) Directory.Delete(tmpCache, recursive: true);
        }
    }

    [Fact]
    public void ExportFileHelperDeduplicatesAndBlocksTraversal()
    {
        var tmpRoot = Path.Combine(Path.GetTempPath(), $"ms_exp_test_{Guid.NewGuid():N}");
        var fakeDl = Path.Combine(tmpRoot, "Downloads");
        var outside = Path.Combine(tmpRoot, "Outside");
        Directory.CreateDirectory(fakeDl);
        Directory.CreateDirectory(outside);
        try
        {
            // Positive: direct write + safe collision deduplication
            var first = ExportFileHelper.AllocateUniquePath(fakeDl, "周例会_纪要.md");
            Assert.Equal("周例会_纪要.md", Path.GetFileName(first));
            File.WriteAllText(first, "# 1", new UTF8Encoding(false));

            var second = ExportFileHelper.AllocateUniquePath(fakeDl, "周例会_纪要.md");
            Assert.Equal("周例会_纪要 (1).md", Path.GetFileName(second));
            File.WriteAllText(second, "# 2", new UTF8Encoding(false));
            Assert.Equal("# 1", File.ReadAllText(first));

            // Negative: path traversal filename cannot escape Downloads
            var evil = ExportFileHelper.AllocateUniquePath(fakeDl, "../../.ssh/authorized_keys");
            Assert.Equal(
                Path.GetFullPath(fakeDl).TrimEnd(Path.DirectorySeparatorChar),
                Path.GetFullPath(Path.GetDirectoryName(evil)!).TrimEnd(Path.DirectorySeparatorChar));
            Assert.Equal("authorized_keys", Path.GetFileName(evil));

            // Negative: sessionId traversal blocked
            Assert.False(ExportFileHelper.IsValidSessionId("../etc"));
            Assert.False(ExportFileHelper.IsValidSessionId("rec/123"));
            Assert.True(ExportFileHelper.IsValidSessionId("rec_20261214_174000"));

            // Positive + Negative: reveal validation + symlink escape blocking
            Assert.NotNull(ExportFileHelper.ValidateRevealPath(first, fakeDl));
            Assert.Null(ExportFileHelper.ValidateRevealPath(Path.Combine(fakeDl, "..", "Outside", "secret.txt"), fakeDl));

            var outsideSecret = Path.Combine(outside, "secret.txt");
            File.WriteAllText(outsideSecret, "secret", new UTF8Encoding(false));
            Assert.Null(ExportFileHelper.ValidateRevealPath(outsideSecret, fakeDl));

            var symlinkPath = Path.Combine(fakeDl, "escape.txt");
            File.CreateSymbolicLink(symlinkPath, outsideSecret);
            Assert.Null(ExportFileHelper.ValidateRevealPath(symlinkPath, fakeDl));

            // Explicitly registered path (e.g. Save As) is allowed
            ExportFileHelper.RegisterExportedPath(outsideSecret);
            Assert.NotNull(ExportFileHelper.ValidateRevealPath(outsideSecret, fakeDl));
        }
        finally
        {
            ExportFileHelper.ClearRegisteredPathsForTesting();
            if (Directory.Exists(tmpRoot)) Directory.Delete(tmpRoot, recursive: true);
        }
    }

    [Fact]
    public void MicAutoGainBoostsQuietSpeechAndIgnoresSilence()
    {
        var agc = new MicAutoGainProcessor();
        // Seed low headset noise floor (~0.00007)
        var quietFloor = new float[2048];
        Array.Fill(quietFloor, 0.00007f);
        agc.Process(quietFloor);

        var quiet = new float[2048];
        for (var i = 0; i < quiet.Length; i++)
        {
            quiet[i] = 0.004f * MathF.Sin(2.0f * MathF.PI * 220.0f * i / 48000.0f);
        }
        float[] boosted = Array.Empty<float>();
        for (var k = 0; k < 8; k++)
        {
            (boosted, _, _) = agc.Process(quiet);
        }
        float maxPeak = 0;
        foreach (var v in boosted) maxPeak = MathF.Max(maxPeak, MathF.Abs(v));
        Assert.True(maxPeak >= 0.03f, $"Expected AGC to boost quiet speech, got peak={maxPeak}");

        var agcSilence = new MicAutoGainProcessor();
        var nearSilence = new float[2048];
        Array.Fill(nearSilence, 0.00005f);
        var (_, _, silGain) = agcSilence.Process(nearSilence);
        Assert.True(silGain <= 1.05f, $"AGC should not amplify silence, got gain={silGain}");

        // Negative: steady office ambient room noise (~0.005) must not be pumped
        var agcRoom = new MicAutoGainProcessor();
        var roomNoise = new float[2048];
        Array.Fill(roomNoise, 0.005f);
        float roomGain = 1.0f;
        for (var k = 0; k < 12; k++)
        {
            (_, _, roomGain) = agcRoom.Process(roomNoise);
        }
        Assert.True(roomGain <= 1.1f, $"AGC should not amplify steady room noise, got gain={roomGain}");

        Assert.True(AudioMeterMath.RmsToMeterLevel(0.015f) >= 0.2f);
        Assert.Equal(0f, AudioMeterMath.RmsToMeterLevel(0.001f));
    }

    [Fact]
    public void DualTrackProcessorSuppressesSpeakerEchoAndPreservesDoubleTalk()
    {
        var proc = new DualTrackAudioProcessor(dualMode: true);
        const int lagSamples = 640; // 40ms acoustic lag
        var remSig = new short[32000];
        for (var i = 0; i < remSig.Length; i++)
        {
            var t = i / 16000.0f;
            var env = 0.5f + 0.5f * MathF.Sin(2.0f * MathF.PI * 3.1f * t);
            var v = env * (0.14f * MathF.Sin(2.0f * MathF.PI * 260.0f * t)
                + 0.11f * MathF.Sin(2.0f * MathF.PI * 730.0f * t)
                + 0.08f * MathF.Sin(2.0f * MathF.PI * 1490.0f * t));
            remSig[i] = (short)(Math.Clamp(v, -1f, 1f) * 32767f);
        }
        var echoMic = new short[32000];
        for (var i = lagSamples; i < echoMic.Length; i++)
        {
            echoMic[i] = (short)(remSig[i - lagSamples] * 0.18f);
        }

        // Negative 1: speaker echo only (user silent) -> VU stays silent and echo RMS is crushed
        var echoActiveFrames = 0;
        double echoTailSq = 0;
        var echoTailN = 0;
        for (var f = 0; f < 200; f++)
        {
            var s = f * 160;
            proc.PushRemote(remSig.AsSpan(s, 160));
            var (outPcm, vu) = proc.ProcessMic(echoMic.AsSpan(s, 160));
            if (f >= 40)
            {
                if (vu > 0.08f) echoActiveFrames++;
                foreach (var x in outPcm) { var fv = x / 32768.0; echoTailSq += fv * fv; echoTailN++; }
            }
        }
        var echoOutRms = Math.Sqrt(echoTailSq / Math.Max(1, echoTailN));
        Assert.True(echoActiveFrames <= 3, $"Speaker echo falsely triggered VU in {echoActiveFrames} frames");
        Assert.True(echoOutRms < 0.005, $"Speaker echo not suppressed: outRms={echoOutRms}");

        // Positive: simultaneous double-talk breaks through cleanly
        var dtActiveFrames = 0;
        double dtOutSq = 0;
        var dtOutN = 0;
        for (var f = 0; f < 100; f++)
        {
            var s = f * 160;
            var mChunk = new short[160];
            for (var j = 0; j < 160; j++)
            {
                var idx = s + j;
                var t = idx / 16000.0f;
                var echoPart = idx >= lagSamples ? remSig[idx - lagSamples] / 32768.0f * 0.18f : 0f;
                var nearVoice = 0.22f * MathF.Sin(2.0f * MathF.PI * 410.0f * t + 0.7f)
                    + 0.12f * MathF.Sin(2.0f * MathF.PI * 980.0f * t);
                mChunk[j] = (short)(Math.Clamp(echoPart + nearVoice, -1f, 1f) * 32767f);
            }
            proc.PushRemote(remSig.AsSpan(s, 160));
            var (outPcm, vu) = proc.ProcessMic(mChunk);
            if (f >= 15)
            {
                if (vu > 0.25f) dtActiveFrames++;
                foreach (var x in outPcm) { var fv = x / 32768.0; dtOutSq += fv * fv; dtOutN++; }
            }
        }
        var dtOutRms = Math.Sqrt(dtOutSq / Math.Max(1, dtOutN));
        Assert.True(dtActiveFrames >= 50, $"Double-talk suppressed: dtActiveFrames={dtActiveFrames}");
        Assert.True(dtOutRms >= 0.08, $"Double-talk output too weak: dtOutRms={dtOutRms}");

        // Negative 2: quiet room steady ambient noise stays VU=0
        var roomProc = new DualTrackAudioProcessor(dualMode: true);
        var silent160 = new short[160];
        var roomMaxVu = 0f;
        for (var f = 0; f < 60; f++)
        {
            var room160 = new short[160];
            for (var j = 0; j < 160; j++)
            {
                room160[j] = (short)(((f * 160 + j) % 2 == 0 ? 0.004f : -0.004f) * 32767f);
            }
            roomProc.PushRemote(silent160);
            var (_, vu) = roomProc.ProcessMic(room160);
            roomMaxVu = MathF.Max(roomMaxVu, vu);
        }
        Assert.Equal(0f, roomMaxVu);
    }
}
