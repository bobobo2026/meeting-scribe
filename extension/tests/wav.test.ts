import { describe, expect, it } from "vitest";
import { encodePcmWav, resampleLinear } from "../src/shared/wav";

describe("wav encoder & resampler", () => {
  it("writes valid RIFF/WAVE PCM16 headers", () => {
    const samples = new Float32Array([0, 0.5, -0.5, 1.0, -1.0]);
    const buf = encodePcmWav(samples, 16000);
    const view = new DataView(buf);
    const riff = String.fromCharCode(
      view.getUint8(0),
      view.getUint8(1),
      view.getUint8(2),
      view.getUint8(3)
    );
    const wave = String.fromCharCode(
      view.getUint8(8),
      view.getUint8(9),
      view.getUint8(10),
      view.getUint8(11)
    );
    expect(riff).toBe("RIFF");
    expect(wave).toBe("WAVE");
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(40, true)).toBe(samples.length * 2);
  });

  it("resamples 48kHz audio down to 16kHz proportionally", () => {
    const input = new Float32Array(4800).fill(0.25);
    const out = resampleLinear(input, 48000, 16000);
    expect(out.length).toBe(1600);
    expect(out[100]).toBeCloseTo(0.25, 4);
  });
});
