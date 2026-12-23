// The Speech panel's rules: the three settings the call page offers besides the voice, their steps, and the step this browser chose.
// A choice is kept in localStorage; the server is told over the call's socket and applies it from the next sentence or turn, the wait at once.

export const SPEECH_KEY_PREFIX = "mvc.speech.";

// In panel order. The first value listed is not the default: `fallback` is what a call without a choice uses.
export const SPEECH_SETTINGS = [
  { setting: "speed", legend: "Speaking speed", values: [["slow", "Slower"], ["normal", "Normal"], ["fast", "Faster"]], fallback: "normal" },
  { setting: "pace", legend: "Wait before answering", values: [["short", "Short"], ["normal", "Normal"], ["long", "Long"]], fallback: "normal" },
  { setting: "listening", legend: "Listening", values: [["fast", "Faster"], ["accurate", "More accurate"]], fallback: "accurate" },
];

/** True only for a listed setting with one of its listed values. */
export function knownChoice(setting, value) {
  const found = SPEECH_SETTINGS.find((s) => s.setting === setting);
  return found !== undefined && typeof value === "string" && found.values.some(([name]) => name === value);
}

/** The call's choices from a joined message's `speech`: each its value when known, else the setting's fallback. Any input is safe. */
export function callChoices(joinedSpeech) {
  const given = joinedSpeech !== null && typeof joinedSpeech === "object" && !Array.isArray(joinedSpeech) ? joinedSpeech : {};
  return Object.fromEntries(SPEECH_SETTINGS.map(({ setting, fallback }) => [setting, knownChoice(setting, given[setting]) ? given[setting] : fallback]));
}

/** The value this browser stored for `setting` when it is a known one; else `fallback` (also when storage is blocked). */
export function storedChoice(storage, setting, fallback) {
  let stored = null;
  try { stored = storage.getItem(SPEECH_KEY_PREFIX + setting); } catch { /* blocked: the call's own choice */ }
  return knownChoice(setting, stored) ? stored : fallback;
}
