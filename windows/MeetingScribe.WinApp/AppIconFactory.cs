using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Runtime.InteropServices;

namespace MeetingScribe.WinApp;

internal static class AppIconFactory
{
    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    private static extern bool DestroyIcon(IntPtr handle);

    public static Icon CreateBrandIcon(int size = 64, bool recordingDot = false)
    {
        using var bmp = new Bitmap(size, size);
        using (var g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.Clear(Color.Transparent);

            var scale = size / 128f;
            g.ScaleTransform(scale, scale);

            using var bgPath = CreateRoundedRect(new RectangleF(4, 4, 120, 120), 28);
            using var bgBrush = new LinearGradientBrush(
                new PointF(0, 0),
                new PointF(128, 128),
                Color.FromArgb(5, 150, 105),
                Color.FromArgb(15, 118, 110));
            g.FillPath(bgBrush, bgPath);

            // Microphone capsule
            using var micPath = CreateRoundedRect(new RectangleF(48, 24, 32, 50), 16);
            g.FillPath(Brushes.White, micPath);

            // Stand arc & stem
            using var whitePen = new Pen(Color.White, 8f)
            {
                StartCap = LineCap.Round,
                EndCap = LineCap.Round,
            };
            g.DrawArc(whitePen, 34, 30, 60, 60, 0, 180);
            g.DrawLine(whitePen, 64, 90, 64, 106);
            g.DrawLine(whitePen, 48, 106, 80, 106);

            // Sound bars
            using var wavePen = new Pen(Color.FromArgb(230, 167, 243, 208), 7f)
            {
                StartCap = LineCap.Round,
                EndCap = LineCap.Round,
            };
            g.DrawLine(wavePen, 22, 44, 22, 68);
            g.DrawLine(wavePen, 106, 44, 106, 68);

            // Status dot (red when recording, bright emerald otherwise)
            var dotColor = recordingDot
                ? Color.FromArgb(239, 68, 68)
                : Color.FromArgb(52, 211, 153);
            using var dotBrush = new SolidBrush(dotColor);
            using var dotPen = new Pen(Color.White, 3.5f);
            g.FillEllipse(dotBrush, 92, 16, 22, 22);
            g.DrawEllipse(dotPen, 92, 16, 22, 22);
        }

        var hIcon = bmp.GetHicon();
        try
        {
            using var tempIcon = Icon.FromHandle(hIcon);
            return (Icon)tempIcon.Clone();
        }
        finally
        {
            DestroyIcon(hIcon);
        }
    }

    private static GraphicsPath CreateRoundedRect(RectangleF rect, float radius)
    {
        var path = new GraphicsPath();
        var d = radius * 2f;
        path.AddArc(rect.X, rect.Y, d, d, 180, 90);
        path.AddArc(rect.Right - d, rect.Y, d, d, 270, 90);
        path.AddArc(rect.Right - d, rect.Bottom - d, d, d, 0, 90);
        path.AddArc(rect.X, rect.Bottom - d, d, d, 90, 90);
        path.CloseFigure();
        return path;
    }
}
