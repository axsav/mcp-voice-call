// The call page's rules that need no DOM, socket or audio: the link, what the page shows for each message, which refusals
// end the call, when a dropped call is tried again, how fast the page may send text, and where the resume secret is kept.
// call.js applies them; node --test checks them (page-tests/).

export const TEXT = Object.freeze({
  connecting: "Connecting…",
  reconnecting: "Connection lost. Reconnecting…",
  ended: "The call has ended",
  unavailable: "This call link is no longer valid",
  takenOver: "This call was opened in another tab",
  answeredElsewhere: "This call was already answered in another tab",
  busy: "The call service is busy. Try again in a minute.",
  notCaught: "Didn't catch that.",
  voiceUnknown: "That voice is not available.",
  previewBusy: "A preview can play when the agent is not speaking. Try again in a moment.",
  speechFailed: "The agent's voice could not be played.",
  soundOff: "Click anywhere to turn the sound on.",
  micAsking: "Allow the microphone to take the call.",
  micRefused: "Microphone access was refused. Allow it in the browser settings, then click Try again.",
  micFailed: "The microphone could not be started.",
  moveToPhone: "Move to phone",
  onOtherDevice: "On your other device",
  takeBack: "Take back",
  moveBack: "Move back",
  moved: "This call moved to another device",
  scanToMove: "Scan with your phone to move the call. Works once, for 60 seconds.",
  takeThis: "Take this call",
  moveReady: "The call is ready to move here.",
  takeHere: "Tap to continue the call here",
  moveUnavailable: "Moving a call is not set up on this server.",
});

export const TRANSCRIPT_LINES = 6, NOTICE_MS = 4000;

// The client opens #open.<call id>.<open ticket>; the join link, its fallback, is #<call id>.<join secret>; the QR code of
// Move to phone carries #move.<call id>.<move ticket>. The call id is 16 random bytes and each token 32, in base64url
// without padding.
const MOVE = /^#move\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;
const OPEN = /^#open\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;
const JOIN = /^#([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;

/** {kind: "open" | "join" | "move", id, token} from the address's fragment, or null when it is no link. */
export function parseLink(hash) {
  if (typeof hash !== "string") return null;
  const move = MOVE.exec(hash);
  if (move) return { kind: "move", id: move[1], token: move[2] };
  const open = OPEN.exec(hash);
  if (open) return { kind: "open", id: open[1], token: open[2] };
  const join = JOIN.exec(hash);
  return join ? { kind: "join", id: join[1], token: join[2] } : null;
}

// A credential never goes in cleartext off this machine (fail closed): only a page on a loopback host that came over http
// gets ws:.
const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** The call socket's scheme for a page at `protocol` (location.protocol) and `hostname` (location.hostname). */
export function socketScheme(protocol, hostname) {
  return protocol === "http:" && LOOPBACK.has(hostname) ? "ws:" : "wss:";
}

export function callingText(caller) {
  return `${caller} is calling`;
}

const STATES = new Map([
  ["ringing", "Ringing…"],
  ["listening", "Listening…"],
  ["hearing", "Hearing you…"],
  ["transcribing", "Writing it down…"],
  ["agent_working", "Agent is working…"],
  ["agent_paused", "The agent was stopped. Continue in the session."],
  ["agent_stopped_awaiting", "Stopped — say what to do instead"],
  ["agent_speaking", "Agent is speaking…"],
]);

/** The status line for one of the server's live states; null for `ended` and for a state the page does not know. */
export function stateText(state) {
  return STATES.get(state) ?? null;
}

const ENDED = new Map([
  ["hangup", "The agent ended the call"],
  ["agent_quiet", "The agent went quiet, so the call ended"],
  ["agent_gone", "The agent's session closed"],
  ["agent_stopped", "The agent stopped the call"],
  ["ring_timeout", "Missed call"],
  ["user_left", "You ended the call"],
  ["declined", "You ended the call"],
  ["max_duration", "The call reached its 30-minute limit"],
  ["key_revoked", "This key was revoked, so the call ended"],
  ["error", "The call failed"],
]);

/** Why the call ended, in words; a reason the page does not know reads as a plain end. */
export function endedText(reason) {
  return ENDED.get(reason) ?? TEXT.ended;
}

const NOTICES = new Map([
  ["stt_failed", TEXT.notCaught],
  ["not_understood", TEXT.notCaught],
  ["unknown_voice", TEXT.voiceUnknown],
  ["preview_busy", TEXT.previewBusy],
  ["tts_failed", TEXT.speechFailed],
  ["move_unavailable", TEXT.moveUnavailable],
]);

/** The words for one of the server's notices; null for any other code. */
export function noticeText(code) {
  return NOTICES.get(code) ?? null;
}

export function transcriptLabel(who) {
  return who === "you" ? "You" : who === "agent" ? "Agent" : null;
}

// A DOMException's name is letters only (NotFoundError, NotReadableError, ...). Anything else, and the error's message, is
// never shown: the text names what failed, nothing from the call or the device.
const ERROR_NAME = /^[A-Za-z]{1,64}$/;

/**
 * The line for a microphone or audio set-up that failed with `error`. `asked` is true when the error came from asking for the
 * microphone (getUserMedia): a refusal by the person or the browser (NotAllowedError, SecurityError) is then TEXT.micRefused,
 * which tells them how to allow it. Any other failure is TEXT.micFailed with the error's name, when it has a well-formed one.
 */
export function micFailureText(error, asked = true) {
  const name = typeof error?.name === "string" && ERROR_NAME.test(error.name) ? error.name : null;
  if (asked && (name === "NotAllowedError" || name === "SecurityError")) return TEXT.micRefused;
  return name === null ? TEXT.micFailed : `The microphone could not be started (${name}).`;
}

/**
 * What a refusal means: the text the call ends with, or null when it goes on. A refusal is the server's error code, or null
 * for a close without one. taken_over (a newer page has the call) and already_answered end it wherever they come;
 * moved (a third device took the call from the page waiting for it) ends it too; bad_secret means this page's credential
 * no longer works, and spent (a right ticket used already or too old) reads the same; closed means the call is over, which
 * before any join here reads as a dead link. busy, a close without a message, or a code the page does not know does not
 * end it: once joined the page resumes on its own; before that it offers Try again (busy is refused before the credential
 * is spent).
 */
export function refusalText(code, wasJoined) {
  if (code === "taken_over") return TEXT.takenOver;
  if (code === "already_answered") return TEXT.answeredElsewhere;
  if (code === "moved") return TEXT.moved;
  if (code === "bad_secret" || code === "spent") return TEXT.unavailable;
  if (code === "closed") return wasJoined ? TEXT.ended : TEXT.unavailable;
  return null;
}

// A QR code is black on white with a quiet zone of 4 modules, whatever the theme: scanners read nothing else reliably.
export const QR_QUIET = 4;

/**
 * How to draw the server's QR rows (strings of "0" and "1", one per row) on a canvas of about `target` pixels: {modules,
 * scale, side, dark}, where `dark` lists the [x, y] module of every dark cell, already moved in by the quiet zone, and
 * `side` is the canvas's width and height. Null when the rows are not a square of 0 and 1.
 */
export function qrPlan(rows, target) {
  if (!Array.isArray(rows) || rows.length === 0) return null;
  const n = rows.length, dark = [];
  for (let y = 0; y < n; y++) {
    if (typeof rows[y] !== "string" || rows[y].length !== n || !/^[01]+$/.test(rows[y])) return null;
    for (let x = 0; x < n; x++) if (rows[y][x] === "1") dark.push([x + QR_QUIET, y + QR_QUIET]);
  }
  const modules = n + 2 * QR_QUIET, scale = Math.max(1, Math.floor(target / modules));
  return { modules, scale, side: modules * scale, dark };
}

// The server keeps a dropped call's line for 60 s. Whatever is still running, the page gives up 75 s after the drop: the
// window and slack for an attempt that started inside it.
export const RESUME_WINDOW_MS = 60_000, GIVE_UP_MS = RESUME_WINDOW_MS + 15_000;

/** The call page was opened as its own window (the client adds `popup` to the query): it closes itself CLOSE_MS after the call. */
export const CLOSE_MS = 3000;
export function isPopup(search) {
  return new URLSearchParams(search).has("popup");
}
/**
 * What the page asks of the microphone. `noaec` in the query turns the browser's echo cancellation off: a test aid, to
 * hear what a device without it sends (add ?noaec before the # of a call link and reload).
 */
export function micConstraints(search) {
  const echoCancellation = !new URLSearchParams(search).has("noaec");
  return { audio: { echoCancellation, noiseSuppression: true, autoGainControl: true, channelCount: 1 } };
}
const BACKOFF_MS = [1000, 2000, 4000, 8000], THEN_EVERY_MS = 15_000;

/**
 * When the next resume attempt starts (ms, on the clock of `droppedAt` and `now`), or null when that would be more than
 * RESUME_WINDOW_MS after the drop: the call is then over. One attempt runs at a time, so `now` is the drop for the first
 * attempt and the end of the one before for every later one; `attempts` is how many this drop has had. The waits are 1, 2,
 * 4 and 8 s, then 15 s.
 */
export function nextAttemptAt(droppedAt, now, attempts) {
  const at = now + (BACKOFF_MS[attempts] ?? THEN_EVERY_MS);
  return at - droppedAt <= RESUME_WINDOW_MS ? at : null;
}

// The server closes a page that sends text faster than 20 messages a second with a burst of 40; the page keeps to half of
// both, so that messages bunched up by the network still fit.
export const TEXT_PER_SECOND = 10, TEXT_BURST = 20;

/** A token bucket for the page's text messages: full at the start, refilled at `perSecond` up to `burst`. */
export class TextPacer {
  constructor(perSecond = TEXT_PER_SECOND, burst = TEXT_BURST) {
    this.perMs = perSecond / 1000;
    this.burst = burst;
    this.tokens = burst;
    this.at = null;
  }

  /** At `now` (ms): 0 when a message may go, and its token is taken; otherwise how many ms to wait, and nothing is taken. */
  take(now) {
    if (this.at !== null) this.tokens = Math.min(this.burst, this.tokens + (now - this.at) * this.perMs);
    this.at = now;
    if (this.tokens >= 1) {
      this.tokens -= 1;
      return 0;
    }
    return Math.ceil((1 - this.tokens) / this.perMs);
  }
}

// --- the resume secret ------------------------------------------------------------------------------------------------------
// Every joined hands the page a new resume secret. It is kept in sessionStorage, with the call id, so that a reload of this
// tab can take the call back: sessionStorage belongs to the tab and ends with it. The open ticket and the join secret stay
// in memory only. Storage the browser blocks is no failure: the call then works without surviving a reload.

export const RESUME_KEY = "mvc.resume";
const CALL_ID = /^[A-Za-z0-9_-]{22}$/, TOKEN = /^[A-Za-z0-9_-]{43}$/;

export function saveResume(storage, id, secret) {
  try { storage.setItem(RESUME_KEY, JSON.stringify({ id, secret })); } catch { /* blocked: no resume after a reload */ }
}

/** {id, secret} of the call this tab held, or null when there is none of the right shape. */
export function readResume(storage) {
  let saved;
  try { saved = JSON.parse(storage.getItem(RESUME_KEY)); } catch { return null; }
  if (saved === null || typeof saved !== "object") return null;
  const { id, secret } = saved;
  return typeof id === "string" && typeof secret === "string" && CALL_ID.test(id) && TOKEN.test(secret) ? { id, secret } : null;
}

export function forgetResume(storage) {
  try { storage.removeItem(RESUME_KEY); } catch { /* blocked: nothing was kept */ }
}
