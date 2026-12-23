// The voice chooser's rules: how a voice reads, which offered voices are usable, and which one this browser chose.
// The choice, one per language, is kept in localStorage; the server is told over the call's socket and applies it from the next sentence.

export const VOICE_KEY_PREFIX = "mvc.voice.";
const LEGACY_VOICE_KEY = "mvc.voice"; // before voices were per language: the English choice

export const LANGUAGE_NAMES = {
  en: "English", es: "Spanish", fr: "French", hi: "Hindi", it: "Italian", pt: "Portuguese", ja: "Japanese", zh: "Mandarin",
};

/** "Heart · American · female": the parts the speaking service described, else the voice's id. */
export function voiceLabel(v) {
  const parts = [v?.name, v?.accent, v?.gender].filter((p) => typeof p === "string" && p !== "");
  if (parts.length === 0 || typeof v?.name !== "string" || v.name === "") parts.unshift(String(v?.id ?? ""));
  return parts.join(" · ");
}

/** The voices of a joined message that the page can show: objects with a non-empty string id. */
export function offeredVoices(list) {
  return Array.isArray(list) ? list.filter((v) => v !== null && typeof v === "object" && typeof v.id === "string" && v.id !== "") : [];
}

/** The id this browser chose for `language`, when it is among `offered` (ids); else `fallback`, the voice the call speaks that language in. */
export function storedVoice(storage, offered, fallback, language) {
  const keys = language === "en" ? [VOICE_KEY_PREFIX + language, LEGACY_VOICE_KEY] : [VOICE_KEY_PREFIX + language];
  for (const key of keys) {
    let stored = null;
    try { stored = storage.getItem(key); } catch { /* blocked: the call's own voice */ }
    if (typeof stored === "string" && offered.includes(stored)) return stored;
  }
  return fallback;
}

/** The offered voices grouped by language, as [[code, voices]], in the order offered. A voice with no language is English. */
export function voicesByLanguage(voices) {
  const groups = new Map();
  for (const v of voices) {
    const code = typeof v.language === "string" && v.language !== "" ? v.language : "en";
    if (!groups.has(code)) groups.set(code, []);
    groups.get(code).push(v);
  }
  return [...groups];
}
