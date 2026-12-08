/**
 * Encode raw mono float32 samples into a standard 16-bit PCM WAV buffer.
 */
export function encodePcmWav(samples: Float32Array, sampleRate = 16000): ArrayBuffer {
  const numSamples = samples.length;
  const dataByteLength = numSamples * 2;
  const buffer = new ArrayBuffer(44 + dataByteLength);
  const view = new DataView(buffer);

  const writeAscii = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + dataByteLength, true);
  writeAscii(8, "WAVE");
  writeAscii(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // byte rate
  view.setUint16(32, 2, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeAscii(36, "data");
  view.setUint32(40, dataByteLength, true);

  let offset = 44;
  for (let i = 0; i < numSamples; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }
  return buffer;
}

export function resampleLinear(
  input: Float32Array,
  fromRate: number,
  toRate = 16000
): Float32Array {
  if (fromRate === toRate || input.length === 0) return input;
  const ratio = fromRate / toRate;
  const outLength = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(outLength);
  for (let i = 0; i < outLength; i += 1) {
    const srcPos = i * ratio;
    const idx = Math.floor(srcPos);
    const frac = srcPos - idx;
    const s0 = input[idx] ?? 0;
    const s1 = input[Math.min(idx + 1, input.length - 1)] ?? s0;
    out[i] = s0 + (s1 - s0) * frac;
  }
  return out;
}

export function computeRms(samples: Float32Array): number {
  if (samples.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < samples.length; i += 1) {
    sum += samples[i] * samples[i];
  }
  return Math.sqrt(sum / samples.length);
}

/**
 * Decode any browser-playable audio Blob into mono 16kHz WAV chunks (default 120s per chunk)
 * for direct browser-to-cloud ASR fallback when local Python engine is offline.
 */
export async function sliceAudioBlobTo16kWavChunks(
  blob: Blob,
  chunkDurationSec = 120
): Promise<Array<{ wavBlob: Blob; offsetSec: number; durationSec: number }>> {
  const arr = await blob.arrayBuffer();
  const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
  const ctx = new AudioCtx();
  try {
    const decoded = await ctx.decodeAudioData(arr.slice(0));
    const numCh = decoded.numberOfChannels;
    const len = decoded.length;
    const mono = new Float32Array(len);
    for (let ch = 0; ch < numCh; ch += 1) {
      const chData = decoded.getChannelData(ch);
      for (let i = 0; i < len; i += 1) {
        mono[i] += chData[i] / numCh;
      }
    }
    const resampled = resampleLinear(mono, decoded.sampleRate, 16000);
    if (computeRms(resampled) < 0.002) {
      return [];
    }

    const chunkSamples = chunkDurationSec * 16000;
    const chunks: Array<{ wavBlob: Blob; offsetSec: number; durationSec: number }> = [];
    for (let start = 0; start < resampled.length; start += chunkSamples) {
      const end = Math.min(resampled.length, start + chunkSamples);
      const slice = resampled.subarray(start, end);
      if (computeRms(slice) < 0.0018) continue;
      const wavBuf = encodePcmWav(slice, 16000);
      chunks.push({
        wavBlob: new Blob([wavBuf], { type: "audio/wav" }),
        offsetSec: Math.round((start / 16000) * 100) / 100,
        durationSec: Math.round(((end - start) / 16000) * 100) / 100,
      });
    }
    return chunks;
  } finally {
    await ctx.close();
  }
}
