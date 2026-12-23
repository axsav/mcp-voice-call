import test from "node:test";
import assert from "node:assert/strict";
import { FrameCutter, floatToPcm16, pcm16ToFloat, resampleLinear } from "../server/src/mvc_server/page/audio-math.js";

test("floats are clipped and scaled", () => {
  assert.deepEqual([...floatToPcm16(Float32Array.of(0, 1, -1, 2, -2, 0.5))], [0, 32767, -32768, 32767, -32768, 16384]);
});

test("pcm16 becomes floats in [-1, 1)", () => {
  assert.deepEqual([...pcm16ToFloat(Int16Array.of(0, 16384, -32768))], [0, 0.5, -1]);
});

test("resampling keeps the duration", () => {
  assert.equal(resampleLinear(new Float32Array(2400), 24000, 48000).length, 4800);
  assert.equal(resampleLinear(new Float32Array(4800), 48000, 16000).length, 1600);
  const same = new Float32Array(160); assert.equal(resampleLinear(same, 16000, 16000), same);
});

test("frames are exactly 320 samples whatever the block size", () => {
  const cutter = new FrameCutter(48000); const frames = [];
  for (const n of [128, 128, 4096, 7]) frames.push(...cutter.push(new Float32Array(n)));
  assert.equal(frames.length, 4);                                   // 4359 samples at 48 kHz are 1453 at 16 kHz: four frames, 173 kept
  assert.ok(frames.every((f) => f.byteLength === 640));
  assert.equal(cutter.push(new Float32Array(441)).length, 1);       // 147 more samples complete the fifth
});

test("a 16 kHz microphone passes through without resampling", () => {
  assert.equal(new FrameCutter(16000).push(new Float32Array(640)).length, 2);
});

// The values, not only the lengths.

test("frames carry the samples as PCM16 little-endian", () => {
  const [frame] = new FrameCutter(16000).push(Float32Array.from({ length: 320 }, (_, i) => (i % 2 ? -0.5 : 0.5)));
  const bytes = new DataView(frame);
  assert.equal(bytes.getInt16(0, true), 16384);
  assert.equal(bytes.getInt16(2, true), -16384);
});

test("48 kHz is read at every third sample, across block edges", () => {
  // The low-pass turns a ramp into the same ramp, delayed: past its first taps, each output sample is 3/1024 above the last.
  const ramp = Float32Array.from({ length: 960 }, (_, i) => i / 1024);
  const cutter = new FrameCutter(48000); const frames = [];
  for (let i = 0; i < ramp.length; i += 100) frames.push(...cutter.push(ramp.subarray(i, i + 100)));
  assert.equal(frames.length, 1);
  const got = new Int16Array(frames[0]);
  for (let k = 40; k < 319; k++) assert.ok([95, 96].includes(got[k + 1] - got[k]), `step ${got[k + 1] - got[k]} at ${k}`);
});

test("a 16 kHz microphone passes through untouched", () => {
  const input = Float32Array.from({ length: 640 }, (_, i) => Math.sin(i * 0.7) * 0.8);
  const frames = new FrameCutter(16000).push(input);
  assert.deepEqual([...frames.flatMap((f) => [...new Int16Array(f)])], [...floatToPcm16(input)]);
});

/** The level of a tone after the cutter, in dB against the tone that went in; the filter's first samples are left out. */
function toneLevelDb(rate, hz) {
  const input = Float32Array.from({ length: rate }, (_, i) => 0.5 * Math.sin(2 * Math.PI * hz * i / rate));
  const cutter = new FrameCutter(rate), out = [];
  for (let i = 0; i < input.length; i += 128) for (const frame of cutter.push(input.subarray(i, i + 128))) out.push(...new Int16Array(frame));
  const steady = out.slice(160);
  const rms = Math.sqrt(steady.reduce((sum, v) => sum + (v / 32768) ** 2, 0) / steady.length);
  return 20 * Math.log10(rms / (0.5 / Math.SQRT2));
}

test("a 12 kHz tone at 48 kHz comes out at least 20 dB down instead of folding to 4 kHz", () => {
  const db = toneLevelDb(48000, 12000);
  assert.ok(db <= -20, `${db.toFixed(1)} dB`);
});

test("a 12 kHz tone at 44.1 kHz comes out at least 20 dB down too", () => {
  const db = toneLevelDb(44100, 12000);
  assert.ok(db <= -20, `${db.toFixed(1)} dB`);
});

test("a 1 kHz tone keeps its level within 1 dB", () => {
  for (const rate of [48000, 44100]) {
    const db = toneLevelDb(rate, 1000);
    assert.ok(Math.abs(db) <= 1, `${rate}: ${db.toFixed(2)} dB`);
  }
});

test("the read position carries over at 44.1 kHz", () => {
  const cutter = new FrameCutter(44100); let frames = 0;
  for (let i = 0; i < 345; i++) frames += cutter.push(new Float32Array(128)).length;
  assert.equal(frames, 50);                                         // 44160 samples are 16021 at 16 kHz: fifty frames, 21 kept
});

test("upsampling interpolates and holds the last sample", () => {
  assert.deepEqual([...resampleLinear(Float32Array.of(0, 1), 24000, 48000)], [0, 0.5, 1, 1]);
});

test("the loudest pcm16 sample stays below 1", () => {
  const [top] = pcm16ToFloat(Int16Array.of(32767));
  assert.ok(top < 1 && top > 0.9999);
});
