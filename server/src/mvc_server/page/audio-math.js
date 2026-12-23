// Audio arithmetic for the call page. No DOM: node --test checks it (page-tests/).
// The phone sends 16 kHz PCM16 mono in frames of 320 samples (20 ms, 640 bytes); the server sends 24 kHz PCM16 mono.
// Typed arrays keep the platform's byte order. Every platform a browser runs this page on is little-endian, as the PCM is.

export const FRAME_RATE = 16000, FRAME_SAMPLES = 320;

/** One float sample to PCM16: clipped to ±1, a negative sample × 32768, any other × 32767, rounded. */
function pcm16(sample) {
  const s = Math.max(-1, Math.min(1, sample));
  return Math.round(s < 0 ? s * 32768 : s * 32767);
}

/** Float samples to PCM16 (an Int16Array of the same length). */
export function floatToPcm16(float32) {
  const out = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i++) out[i] = pcm16(float32[i]);
  return out;
}

/** PCM16 samples to floats in [-1, 1). */
export function pcm16ToFloat(int16) {
  const out = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) out[i] = int16[i] / 32768;
  return out;
}

/**
 * Linear resampling of one block, round(n × toRate / fromRate) samples long; past the last input sample it holds that sample.
 * Returns the input itself when the rates are equal.
 */
export function resampleLinear(float32, fromRate, toRate) {
  if (fromRate === toRate) return float32;
  const n = float32.length, step = fromRate / toRate;
  const out = new Float32Array(Math.round(n * toRate / fromRate));
  for (let i = 0; i < out.length; i++) {
    const pos = i * step, at = Math.floor(pos);
    const a = float32[Math.min(at, n - 1)], b = float32[Math.min(at + 1, n - 1)];
    out[i] = a + (b - a) * (pos - at);
  }
  return out;
}

// Decimating to 16 kHz folds everything above 8 kHz into the speech band, so a faster microphone is low-passed first: a
// Hamming-windowed sinc with its -6 dB point at 7 kHz, below the 8 kHz that 16 kHz can carry. It is flat within 0.1 dB up to
// 5 kHz and more than 40 dB down from 9 kHz on. Its length grows with the input rate, so the band between stays the same in
// Hz: 2 × ceil(6 × rate / 16000) + 1 taps, 37 at 48 kHz.
const LOW_PASS_HZ = 7000, HALF_TAPS_PER_FRAME_SAMPLE = 6;

/** The low-pass's taps for `rate`, symmetric and summing to 1, so a constant or a ramp passes unchanged, only delayed. */
function lowPassTaps(rate) {
  const n = 2 * Math.ceil(HALF_TAPS_PER_FRAME_SAMPLE * rate / FRAME_RATE) + 1, middle = (n - 1) / 2, fc = LOW_PASS_HZ / rate;
  const taps = new Float64Array(n);
  let sum = 0;
  for (let i = 0; i < n; i++) {
    const x = i - middle;
    const sinc = x === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * x) / (Math.PI * x);
    taps[i] = sinc * (0.54 - 0.46 * Math.cos(2 * Math.PI * i / (n - 1)));
    sum += taps[i];
  }
  for (let i = 0; i < n; i++) taps[i] /= sum;
  return taps;
}

/** The low-pass over a stream of blocks: causal, so each block gives as many samples as it had; it keeps the last inputs it needs. */
class LowPass {
  constructor(rate) {
    this.taps = lowPassTaps(rate);
    this.past = new Float32Array(this.taps.length - 1); // the inputs before the block, oldest first
  }

  apply(block) {
    const taps = this.taps, past = this.past, out = new Float32Array(block.length);
    for (let i = 0; i < block.length; i++) {
      let sum = 0;
      for (let j = 0; j < taps.length; j++) sum += taps[j] * (i >= j ? block[i - j] : past[past.length + i - j]);
      out[i] = sum;
    }
    const fromBlock = Math.min(block.length, past.length), kept = new Float32Array(past.length);
    kept.set(past.subarray(fromBlock));
    kept.set(block.subarray(block.length - fromBlock), past.length - fromBlock);
    this.past = kept;
    return out;
  }
}

/**
 * Microphone blocks of any size, at the microphone's rate, in; 16 kHz PCM16 frames of exactly 320 samples (ArrayBuffers of
 * 640 bytes) out. Above 16 kHz the input is low-passed first (LowPass), which keeps every block's length. Output sample k is
 * read at input position k × rate / 16000, interpolated linearly, as soon as the input has passed position (k + 1) × rate / 16000.
 * The read position carries over from block to block: N input samples give floor(N × 16000 / rate) output samples in all,
 * however they were cut. Positions are whole numbers, so a long call does not drift. 16 kHz input passes through untouched.
 */
export class FrameCutter {
  constructor(inputRate) {
    if (!(inputRate > 0)) throw new RangeError("inputRate must be a positive sample rate");
    this.rate = inputRate;
    this.lowPass = inputRate > FRAME_RATE ? new LowPass(inputRate) : null;
    this.seen = 0; // input samples pushed so far
    this.made = 0; // output samples made so far
    this.tail = new Float32Array(0); // the input from index tailStart on, which the next output samples still need
    this.tailStart = 0;
    this.frame = new Int16Array(FRAME_SAMPLES);
    this.filled = 0;
  }

  push(block) {
    const float32 = this.lowPass === null ? block : this.lowPass.apply(block);
    const input = concat(this.tail, float32), start = this.tailStart;
    this.seen += float32.length;
    const frames = [];
    while ((this.made + 1) * this.rate <= this.seen * FRAME_RATE) {
      const num = this.made * this.rate, at = Math.floor(num / FRAME_RATE);
      const a = input[at - start], b = at + 1 < this.seen ? input[at + 1 - start] : a;
      this.frame[this.filled++] = pcm16(a + (b - a) * ((num - at * FRAME_RATE) / FRAME_RATE));
      this.made++;
      if (this.filled === FRAME_SAMPLES) {
        frames.push(this.frame.buffer);
        this.frame = new Int16Array(FRAME_SAMPLES);
        this.filled = 0;
      }
    }
    const next = Math.floor(this.made * this.rate / FRAME_RATE); // the first input sample the next output sample reads
    this.tail = input.slice(next - start);
    this.tailStart = next;
    return frames;
  }
}

function concat(a, b) {
  if (a.length === 0) return b;
  const out = new Float32Array(a.length + b.length);
  out.set(a);
  out.set(b, a.length);
  return out;
}
