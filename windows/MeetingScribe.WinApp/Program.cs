using System;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using MeetingScribe.Core;

namespace MeetingScribe.WinApp;

internal static class Program
{
    private const string SingleInstanceMutexName = "Local\\MeetingScribeWinAppSingleInstance";

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Any(a => string.Equals(a, "--self-test", StringComparison.OrdinalIgnoreCase)))
        {
            return RunSelfTest() ? 0 : 1;
        }

        using var mutex = new Mutex(initiallyOwned: true, SingleInstanceMutexName, out var createdNew);
        if (!createdNew)
        {
            MessageBox.Show(
                "「腾讯会议纪要助手」已在后台运行，请在右下角系统托盘图标中点击打开。",
                "腾讯会议纪要助手",
                MessageBoxButtons.OK,
                MessageBoxIcon.Information);
            return 0;
        }

        ApplicationConfiguration.Initialize();
        Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new MainForm());
        return 0;
    }

    private static bool RunSelfTest()
    {
        var tmpDir = Path.Combine(Path.GetTempPath(), $"ms_selftest_{Guid.NewGuid():N}");
        Directory.CreateDirectory(tmpDir);
        try
        {
            var resampler = new LinearResamplerTo16k(48000.0);
            var sine = new float[48000];
            for (var i = 0; i < sine.Length; i++)
            {
                sine[i] = 0.5f * MathF.Sin(2.0f * MathF.PI * 440.0f * i / 48000.0f);
            }
            var (resampled, level) = resampler.Process(sine);
            if (resampled.Length < 15900 || resampled.Length > 16100 || level <= 0.5f)
            {
                Console.Error.WriteLine("SELF_TEST_FAIL: resampler mismatch");
                return false;
            }

            var micPath = Path.Combine(tmpDir, "mic.wav");
            var remPath = Path.Combine(tmpDir, "remote.wav");
            var mixPath = Path.Combine(tmpDir, "mixed.wav");
            using (var w = new Wav16kTrackWriter(micPath))
            {
                w.Append(resampled[..3200], 0.2);
                w.Append(resampled[..3200], 2.4);
                w.FinalizeTrack(2.4);
            }
            using (var r = new Wav16kTrackWriter(remPath))
            {
                r.Append(resampled, 1.0);
                r.FinalizeTrack(2.4);
            }
            DualWavMixer.MixDualWavsToMixed(micPath, remPath, mixPath);
            var mixData = File.ReadAllBytes(mixPath);
            if (mixData.Length <= 44 || Encoding.ASCII.GetString(mixData, 0, 4) != "RIFF")
            {
                Console.Error.WriteLine("SELF_TEST_FAIL: mixed wav invalid");
                return false;
            }

            if (TencentMeetingIdentity.IsTencentMeetingProcess("腾讯会议纪要助手", mainWindowTitle: "腾讯会议纪要助手") ||
                !TencentMeetingIdentity.IsTencentMeetingProcess("WeMeetApp.exe"))
            {
                Console.Error.WriteLine("SELF_TEST_FAIL: TM identity check failed");
                return false;
            }

            if (!UpdateLogic.IsNewer("0.4.9", 0, "0.4.8", 408) || UpdateLogic.IsNewer("0.4.8", 408, "0.4.8", 408))
            {
                Console.Error.WriteLine("SELF_TEST_FAIL: version compare failed");
                return false;
            }

            Console.WriteLine("SELF_TEST_OK");
            return true;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"SELF_TEST_FAIL: {ex.Message}");
            return false;
        }
        finally
        {
            try { Directory.Delete(tmpDir, recursive: true); } catch { }
        }
    }
}
