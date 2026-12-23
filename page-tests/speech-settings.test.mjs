import { test } from "node:test";
import assert from "node:assert/strict";
import { SPEECH_KEY_PREFIX, SPEECH_SETTINGS, callChoices, knownChoice, storedChoice } from "../server/src/mvc_server/page/speech-settings.js";

const FALLBACKS = { speed: "normal", pace: "normal", listening: "accurate" };
const storageOf = (entries) => ({ getItem: (k) => entries[k] ?? null });

test("knownChoice is true for every listed pair and nothing else", () => {
  for (const { setting, values } of SPEECH_SETTINGS) for (const [value] of values) assert.equal(knownChoice(setting, value), true);
  assert.equal(knownChoice("speed", "long"), false);
  assert.equal(knownChoice("volume", "loud"), false);
  assert.equal(knownChoice(undefined, undefined), false);
  assert.equal(knownChoice("speed", 1), false);
});

test("callChoices takes the call's known values and falls back for the rest", () => {
  assert.deepEqual(callChoices({ speed: "fast", pace: "long", listening: "fast" }), { speed: "fast", pace: "long", listening: "fast" });
  for (const input of [undefined, null, "x", [], 5]) assert.deepEqual(callChoices(input), FALLBACKS);
  assert.deepEqual(callChoices({ speed: "warp", pace: 5 }), FALLBACKS);
  assert.deepEqual(callChoices({ speed: "slow", pace: "warp" }), { ...FALLBACKS, speed: "slow" });
});

test("storedChoice gives a known stored value, else the fallback", () => {
  assert.equal(storedChoice(storageOf({ [SPEECH_KEY_PREFIX + "speed"]: "fast" }), "speed", "normal"), "fast");
  for (const garbled of ["1.2", ""]) assert.equal(storedChoice(storageOf({ "mvc.speech.speed": garbled }), "speed", "normal"), "normal");
  assert.equal(storedChoice(storageOf({}), "pace", "short"), "short");
  const blocked = { getItem() { throw new Error("blocked"); } };
  assert.equal(storedChoice(blocked, "listening", "accurate"), "accurate");
});
