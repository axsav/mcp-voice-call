import test from "node:test";
import assert from "node:assert/strict";
import { VOICE_KEY_PREFIX, offeredVoices, storedVoice, voiceLabel, voicesByLanguage } from "../server/src/mvc_server/page/voices.js";

const storage = (entries = {}) => ({ getItem: (k) => entries[k] ?? null });

test("a voice reads as its name, accent and gender", () => {
  assert.equal(voiceLabel({ id: "af_heart", name: "Heart", accent: "American", gender: "female" }), "Heart · American · female");
});

test("a voice the service describes only in part shows what it has, and at least its id", () => {
  assert.equal(voiceLabel({ id: "bm_george", name: "George" }), "George");
  assert.equal(voiceLabel({ id: "bm_george", accent: "British" }), "bm_george · British");
  assert.equal(voiceLabel({ id: "am_x" }), "am_x");
});

test("the stored voice is used when it is offered", () => {
  assert.equal(storedVoice(storage({ "mvc.voice.en": "bm_george" }), ["af_heart", "bm_george"], "af_heart", "en"), "bm_george");
});

test("a stored voice that is not offered gives the fallback", () => {
  assert.equal(storedVoice(storage({ "mvc.voice.en": "zf_xiaoxiao" }), ["af_heart", "bm_george"], "af_heart", "en"), "af_heart");
});

test("no stored voice gives the fallback", () => {
  assert.equal(storedVoice(storage(), ["af_heart", "bm_george"], "af_heart", "en"), "af_heart");
});

test("storage the browser blocks gives the fallback", () => {
  const blocked = { getItem() { throw new Error("blocked"); } };
  assert.equal(storedVoice(blocked, ["af_heart"], "af_heart", "en"), "af_heart");
  assert.equal(storedVoice(undefined, ["af_heart"], "af_heart", "en"), "af_heart");
});

test("only well-formed voices from the joined message are offered", () => {
  const heart = { id: "af_heart", name: "Heart", accent: "American", gender: "female" };
  assert.deepEqual(offeredVoices([heart, { id: 7 }, null, "bm_george", { name: "x" }, { id: "" }]), [heart]);
  for (const v of [undefined, null, "x", {}]) assert.deepEqual(offeredVoices(v), []);
});

test("storedVoice reads the per-language key", () => {
  assert.equal(VOICE_KEY_PREFIX, "mvc.voice.");
  const offered = ["af_heart", "if_sara", "im_nicola"];
  assert.equal(storedVoice(storage({ "mvc.voice.it": "im_nicola" }), offered, "if_sara", "it"), "im_nicola");
  assert.equal(storedVoice(storage({ "mvc.voice.it": "af_heart" }), offered, "if_sara", "it"), "af_heart"); // offered, so usable
  assert.equal(storedVoice(storage({ "mvc.voice.it": "zz_x" }), offered, "if_sara", "it"), "if_sara");
});

test("old single key counts as the English choice", () => {
  const offered = ["af_heart", "bf_emma", "if_sara"];
  assert.equal(storedVoice(storage({ "mvc.voice": "bf_emma" }), offered, "af_heart", "en"), "bf_emma");
  assert.equal(storedVoice(storage({ "mvc.voice": "bf_emma" }), offered, "if_sara", "it"), "if_sara");
  assert.equal(storedVoice(storage({ "mvc.voice": "bf_emma", "mvc.voice.en": "af_heart" }), offered, "x", "en"), "af_heart");
});

test("voicesByLanguage keeps offered order", () => {
  const a = { id: "af_heart", language: "en" }, b = { id: "if_sara", language: "it" }, c = { id: "bm_george", language: "en" };
  assert.deepEqual(voicesByLanguage([a, b, c]), [["en", [a, c]], ["it", [b]]]);
  assert.deepEqual(voicesByLanguage([b, a]).map(([code]) => code), ["it", "en"]);
  assert.deepEqual(voicesByLanguage([{ id: "x" }]), [["en", [{ id: "x" }]]]);
});
