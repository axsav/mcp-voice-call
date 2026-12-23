// The call page. It reads the open ticket or the join secret from the link's fragment, joins the call on the server's socket
// (/v1/calls/<id>/ws) at once (the ticket lasts 60 s), asks for the microphone at the same time, and clears the fragment once
// joined. Answer is the moment the join becomes final: it starts the audio and sends "answer". Then it sends the microphone,
// plays the agent, and resumes after a drop or a reload. The ticket and join secret live in memory only; the resume secret in
// sessionStorage, so this tab can take the call back after a reload. The rules that need no DOM are in call-logic.js, the
// audio arithmetic in audio-math.js, the voice chooser's in voices.js, the speech settings' in speech-settings.js and the theme's in theme.js.
// A move link (#move.<id>.<ticket>) waits for a tap, then takes the call; the page holding a call can show a QR code to move it,
// and the page that lost the line waits quietly with Take back (the server's "line" messages say which it is).
import { FrameCutter, pcm16ToFloat, resampleLinear } from "./audio-math.js";
import {
  CLOSE_MS, GIVE_UP_MS, NOTICE_MS, TEXT, TRANSCRIPT_LINES, TextPacer, callingText, endedText, forgetResume, isPopup, micConstraints, micFailureText, nextAttemptAt,
  noticeText, parseLink, qrPlan, readResume, refusalText, saveResume, socketScheme, stateText, transcriptLabel,
} from "./call-logic.js";
import { THEME_KEY, initialTheme, nextTheme } from "./theme.js";
import { SPEECH_KEY_PREFIX, SPEECH_SETTINGS, callChoices, knownChoice, storedChoice } from "./speech-settings.js";
import { LANGUAGE_NAMES, VOICE_KEY_PREFIX, offeredVoices, storedVoice, voiceLabel, voicesByLanguage } from "./voices.js";

const AGENT_RATE = 24000; // the server's audio
const SILENCE = new ArrayBuffer(640); // one 20 ms frame of zeros, sent in place of the microphone (see sendFrame)
const MAX_BUFFERED_BYTES = 6400; // 200 ms of frames: past it, frames are dropped rather than queued behind a stalled network
// From its open on, a socket that hears nothing this long has gone: a joined one hears the server's ping every 15 s, and the
// server answers a first message at once.
const SILENT_SOCKET_MS = 25_000;
const CHECK_EVERY_MS = 5000;
// In a call the server takes 5 s without a message for a page that is gone. While the sound cannot run yet (a reload into
// the call, before the click the browser wants), the page sends a frame of silence this often instead.
const KEEP_ALIVE_MS = 1000;
const PREVIEW_GIVE_UP_MS = 20_000; // a preview that never reports its end is over after this long
const OUTBOX_MAX = 32; // text messages waiting for the pacer; more are dropped
const CLOSE_TAKEN_OVER = 4409;
const PTT_KEY = "mvc.ptt";
const QR_PIXELS = 264; // about the size the QR code is drawn at, before the page scales it
const MIC = micConstraints(location.search);

const $ = (id) => document.getElementById(id);
const ui = {
  call: $("call"), theme: $("theme"), voice: $("voice"), voices: $("voices"), voicebox: $("voicebox"), speech: $("speech"), lamp: $("lamp"), caller: $("caller"),
  reason: $("reason"), line: $("line"), notice: $("notice"), retry: $("retry"), mic: $("mic"), micretry: $("micretry"),
  incoming: $("incoming"), answer: $("answer"), decline: $("decline"), transcript: $("transcript"), controls: $("controls"),
  talk: $("talk"), interrupt: $("interrupt"), mute: $("mute"), hangup: $("hangup"), ptt: $("ptt"), ptthint: $("ptthint"),
  after: $("after"), take: $("take"), moveto: $("moveto"), moveback: $("moveback"), movepanel: $("movepanel"), qr: $("qr"),
  movehint: $("movehint"),
};

// --- theme --------------------------------------------------------------------------------------------------------------

const prefersDark = () => typeof matchMedia === "function" && matchMedia("(prefers-color-scheme: dark)").matches;
let themePick = load(THEME_KEY);

function showTheme() {
  const theme = initialTheme(themePick, prefersDark());
  if (themePick === "light" || themePick === "dark") document.documentElement.setAttribute("data-theme", themePick);
  ui.theme.setAttribute("aria-label", `Switch to ${nextTheme(theme)} theme`);
}

ui.theme.addEventListener("click", () => {
  themePick = nextTheme(initialTheme(themePick, prefersDark()));
  store(THEME_KEY, themePick);
  showTheme();
});
showTheme();

// --- the call's state ---------------------------------------------------------------------------------------------------

const popup = isPopup(location.search);
const link = parseLink(location.hash);
const saved = link === null && location.hash.length <= 1 ? readResume(sessionStorage) : null; // a reload of this tab
const callId = link?.id ?? saved?.id ?? null;
let credential = link; // the open ticket, join secret or move ticket, until the first joined
let started = link?.kind !== "move"; // a move link waits for a tap: the microphone needs one, and the ticket lasts 60 s
let resumeSecret = saved?.secret ?? null;

let socket = null; // the attempt under way, or the joined connection
let joined = false; // socket has had its "joined"
let everJoined = false; // joined once in this page load
let ringing = false; // the server's last state was ringing
let answering = false, answered = false; // Answer is setting up the audio; the call is answered on this page
let over = false, endPhase = null; // the call is over for this page: nothing reconnects; how it ended
let droppedAt = 0, attempts = 0, retryTimer = 0, giveUpTimer = 0, watchdog = 0, lastHeard = 0, noticeTimer = 0, pumpTimer = 0;
let keepAlive = 0, previewTimer = 0;
let muted = false, talking = false, holdToTalk = load(PTT_KEY) === "1";
let role = "holder", peer = false, canMove = false; // the server's line: who holds the call, whether another page waits
let taking = false; // Take back was tapped: the microphone is wanted although the server has not made this page holder yet
let needTap = false; // this page became holder without a tap and the microphone needs one
let lastState = null, moveTimer = 0; // the call's last live state; the timer that takes the QR code down
let askingMic = false; // getUserMedia is under way
let stream = null; // the microphone, asked for as the page opens
let ctx = null, play = null, micNode = null, wakeLock = null, audioStart = null; // the audio, from the first click that needs it
let soundBlocked = false; // the audio context waits for a click
let voices = {}, previewButtons = []; // the voice chosen per language; the chooser's Preview buttons
let voiceRadios = {}; // the voice radios by voice id
const voicesChangedWhileWaiting = new Set(); // the languages whose voice was clicked on this page while it waited for the call
let speechChoices = {}; // the shown choice per speech setting
let speechRadios = {}; // per speech setting, its radios by value
const changedWhileWaiting = new Set(); // the speech settings clicked on this page while it waited for the call
const changedSinceJoined = new Set(); // the speech settings clicked on this page since the last joined
let previewing = null, previewMark = 0; // the voice whose preview is playing; the player's mark for its end
const pacer = new TextPacer(), outbox = [];

// --- the microphone -----------------------------------------------------------------------------------------------------

/**
 * Asks for the microphone. Answer stays disabled until it is live; a refusal or a missing device is explained with Try
 * again. The audio context and the worklets wait for a click (startAudio), which uses this stream. True once it is live.
 */
async function getMic() {
  if (over || askingMic || stream !== null) return stream !== null;
  askingMic = true;
  showMic(TEXT.micAsking, false);
  let media;
  try {
    media = await navigator.mediaDevices.getUserMedia(MIC);
  } catch (e) {
    askingMic = false;
    if (!over) showMic(micFailureText(e), true);
    return false;
  }
  askingMic = false;
  if (over || (role === "waiting" && !taking)) { // the call ended, or went to the other page while the browser was asking
    for (const track of media.getTracks()) track.stop();
    if (!over) showMic("", false);
    return false;
  }
  stream = media;
  showMic("", false);
  hookMic();
  update();
  return true;
}

function showMic(text, tryAgain) {
  showText(ui.mic, text);
  ui.micretry.hidden = !tryAgain;
}

// --- the socket ---------------------------------------------------------------------------------------------------------

function hello() {
  if (resumeSecret !== null) return { type: "resume", secret: resumeSecret };
  if (credential.kind === "move") return { type: "move", ticket: credential.token };
  return credential.kind === "open" ? { type: "open", ticket: credential.token } : { type: "join", secret: credential.token };
}

/** One attempt: the first open or join, or a resume with the latest resume secret. Only one runs at a time. */
function connect() {
  const first = JSON.stringify(hello());
  let ws;
  try {
    ws = new WebSocket(`${socketScheme(location.protocol, location.hostname)}//${location.host}/v1/calls/${callId}/ws`);
  } catch {
    return refused(null);
  }
  ws.binaryType = "arraybuffer";
  socket = ws;
  ws.onopen = () => {
    ws.send(first);
    watchSilence();
  };
  ws.onmessage = (e) => { if (ws === socket) received(e.data); };
  ws.onclose = (e) => { if (ws === socket) refused(e?.code === CLOSE_TAKEN_OVER ? "taken_over" : null); };
}

/** From the open on, an attempt as much as a joined connection: SILENT_SOCKET_MS without a message is a close. */
function watchSilence() {
  lastHeard = performance.now();
  clearInterval(watchdog);
  watchdog = setInterval(() => { if (performance.now() - lastHeard > SILENT_SOCKET_MS) refused(null); }, CHECK_EVERY_MS);
}

function received(data) {
  lastHeard = performance.now();
  if (typeof data !== "string") {
    if (joined && role === "holder") playAgent(data);
    return;
  }
  let m;
  try { m = JSON.parse(data); } catch { return; }
  if (m === null || typeof m !== "object") return;
  if (m.type === "error") return refused(typeof m.code === "string" ? m.code : null);
  if (!joined) {
    if (m.type === "joined" && typeof m.resume === "string") onJoined(m);
    return;
  }
  if (m.type === "state") onState(m.state, m.reason);
  else if (m.type === "transcript") addTranscript(transcriptLabel(m.who), m.text);
  else if (m.type === "notice") onNotice(m.code);
  else if (m.type === "line") onLine(m.role, m.peer === true, m.speech, m.voice_by_language);
  else if (m.type === "speech") followSpeech(m.setting, m.value);
  else if (m.type === "move_ticket") showMoveCode(m.qr, m.expires_s);
  else if (m.type === "flush") {
    play?.port.postMessage({ flush: true });
    endPreview();
  } else if (m.type === "audio_end" && m.preview === true) previewPlayed();
  // ping, the end of a say's audio, and any type the page does not know: hearing it was enough for the silence watch
}

function onJoined(m) {
  joined = true;
  resumeSecret = m.resume; // every joined brings a new one: the one before is spent
  saveResume(sessionStorage, callId, resumeSecret);
  if (credential !== null) {
    credential = null;
    clearAddress(); // the address bar and later history entries hold nothing usable
  }
  clearTimeout(giveUpTimer); // resumed in time
  const resumed = everJoined;
  if (!everJoined) {
    everJoined = true;
    const caller = String(m.caller ?? "");
    ui.caller.setAttribute("data-caller", caller);
    showText(ui.caller, caller);
    showText(ui.reason, typeof m.reason === "string" ? m.reason : "");
    // A call answered before this page joined keeps its choices: this browser's stored ones are for a call it answers itself.
    const follow = m.answered === true;
    showVoices(m.voices, voiceMap(m.voice_by_language), follow);
    showSpeech(callChoices(m.speech), follow);
  }
  canMove = m.can_move === true;
  ui.retry.hidden = true;
  // The server keeps mute and voice per connection. A resume sends no "answer": the state that follows "joined" drives the page.
  if (muted) sendText({ type: "mute", on: true });
  const callVoices = voiceMap(m.voice_by_language);
  for (const [code, id] of Object.entries(voices)) if (id !== callVoices[code]) sendText({ type: "voice", id });
  const callSpeech = callChoices(m.speech);
  if (resumed) resumeChoices(callSpeech);
  else for (const { setting } of SPEECH_SETTINGS) if (speechChoices[setting] !== callSpeech[setting]) sendSpeech(setting, speechChoices[setting]);
  changedSinceJoined.clear();
  update();
}

function onState(state, reason) {
  if (state === "ended") {
    end(endedText(reason));
    if (reason !== "error") closeSoon(); // "The call failed" stays on screen for the user to read
    return;
  }
  const text = stateText(state);
  if (text === null) return;
  lastState = text;
  ui.line.textContent = role === "waiting" ? TEXT.onOtherDevice : text;
  ui.lamp.setAttribute("data-line", state);
  ringing = state === "ringing";
  if (ringing && answered) answered = false; // the answer was lost in a drop: the call still rings, so Answer again
  else if (!ringing && !answered) {
    // The call is answered, but not in this page load: a reload into the call. Its audio starts now; a browser that wants
    // a click first gets one asked for, and frames of silence keep the socket alive until then.
    answered = true;
    if (role === "waiting") { update(); return; } // the other page holds the sound and the microphone
    startAudio().then((failure) => { if (failure !== null && !over) showMic(failure, false); });
  }
  update();
}

function onNotice(code) {
  const text = noticeText(code);
  if (code === "tts_failed" || code === "preview_busy" || code === "unknown_voice") endPreview(); // no more preview audio comes
  if (text !== null) showNotice(text);
}

// --- moving the call ----------------------------------------------------------------------------------------------------

/** The server says who holds the call and whether another page waits. The waiting page lets the microphone and the sound go. */
function onLine(newRole, hasPeer, callSpeech, callVoices) {
  if (newRole !== "holder" && newRole !== "waiting") return;
  const was = role;
  role = newRole;
  peer = hasPeer;
  if (role === "waiting") {
    needTap = false;
    hideMoveCode();
    releaseAudio();
    ui.line.textContent = TEXT.onOtherDevice;
  } else if (was === "waiting") {
    if (lastState !== null) ui.line.textContent = lastState;
    takeHere(); // no tap behind this when the other page gave the call
    takeChoices(callChoices(callSpeech), voiceMap(callVoices)); // the server dropped what this page changed while it waited
  }
  update();
}

/**
 * A page that resumes after a drop sends the speech choices it changed since the last joined (a send may have been lost)
 * and follows the call's for the rest, so a choice made elsewhere meanwhile, as by the agent, stays.
 */
function resumeChoices(call) {
  for (const { setting } of SPEECH_SETTINGS) {
    if (changedSinceJoined.has(setting)) sendSpeech(setting, speechChoices[setting]);
    else followSpeech(setting, call[setting]);
  }
}

/**
 * The page that takes the call back keeps the speech choices and voices it changed while it waited and follows the call's for
 * the rest, so the last explicit choice wins wherever it was made. A voice the call does not name is sent, as before.
 */
function takeChoices(call, callVoices) {
  for (const { setting } of SPEECH_SETTINGS) {
    if (changedWhileWaiting.has(setting)) sendSpeech(setting, speechChoices[setting]);
    else followSpeech(setting, call[setting]);
  }
  changedWhileWaiting.clear();
  for (const [code, id] of Object.entries(voices)) {
    if (voicesChangedWhileWaiting.has(code) || !followVoice(code, callVoices[code])) sendText({ type: "voice", id });
  }
  voicesChangedWhileWaiting.clear();
}

/** This page holds the call: its microphone must be sending within seconds, so it is asked for now. */
async function takeHere() {
  const failure = await startAudio();
  if (over || role !== "holder") return;
  if (failure !== null) showMic(failure, false);
  const ok = failure === null && await getMic();
  if (over || role !== "holder") return;
  needTap = !ok && !askingMic; // the browser wants a tap: the button below; silence keeps the line alive until then
  update();
}

/** The waiting page holds no microphone and plays nothing. */
function releaseAudio() {
  for (const track of stream?.getTracks() ?? []) track.stop();
  stream = null;
  if (micNode !== null) {
    micNode.port.onmessage = null;
    try { micNode.disconnect(); } catch { /* it is gone already */ }
    micNode = null;
  }
  play?.port.postMessage({ flush: true });
  endPreview();
  showMic("", false);
}

function showMoveCode(rows, seconds) {
  const plan = role === "holder" ? qrPlan(rows, QR_PIXELS) : null;
  if (plan === null) return hideMoveCode();
  const canvas = ui.qr, paint = canvas.getContext("2d");
  canvas.width = canvas.height = plan.side;
  paint.fillStyle = "#fff";
  paint.fillRect(0, 0, plan.side, plan.side);
  paint.fillStyle = "#000";
  for (const [x, y] of plan.dark) paint.fillRect(x * plan.scale, y * plan.scale, plan.scale, plan.scale);
  showText(ui.movehint, TEXT.scanToMove);
  ui.movepanel.hidden = false;
  clearTimeout(moveTimer);
  moveTimer = setTimeout(hideMoveCode, (Number.isFinite(seconds) && seconds > 0 ? seconds : 60) * 1000);
}

function hideMoveCode() {
  clearTimeout(moveTimer);
  ui.movepanel.hidden = true;
}

/**
 * The button of the moving section, by what it does: on a move link, the tap that connects and takes the call; on the waiting
 * page, Take back; on a page that became holder without a tap, the tap its microphone needs. Each starts the sound and asks
 * for the microphone inside the tap, which the browser wants.
 */
async function tapTake() {
  if (over) return;
  if (!started) { // the move link: connect now, the ticket's 60 s are running
    started = true;
    startAudio();
    connect();
    getMic();
    return update();
  }
  const waiting = role === "waiting";
  if (waiting) sendText({ type: "take" });
  taking = waiting;
  needTap = false;
  update();
  const failure = await startAudio();
  if (failure !== null) showMic(failure, false);
  else await getMic();
  taking = false;
  if (over) return;
  needTap = role === "holder" && stream === null && !askingMic;
  update();
}

/**
 * The attempt or the joined connection is over without an end: the server's error (its code), a close without one, or
 * silence (null). The call ends here (call-logic's refusalText), or a refused first open or join offers Try again, or the
 * next resume attempt is planned on the 60-second window. Whatever is still running, a drop ends the call GIVE_UP_MS after it.
 */
function refused(code) {
  if (over) return;
  const final = refusalText(code, everJoined);
  if (final !== null) return end(final, final === TEXT.unavailable ? "unavailable" : "ended");
  retire();
  if (resumeSecret === null) { // the first open or join was not granted: its credential may still work
    ui.line.textContent = TEXT.busy;
    ui.retry.hidden = false;
    return;
  }
  if (joined) { // a drop: the window starts now
    joined = false;
    dropped();
    ui.line.textContent = TEXT.reconnecting;
    ui.lamp.setAttribute("data-line", "reconnecting");
    update();
  }
  const now = performance.now(), at = nextAttemptAt(droppedAt, now, attempts);
  if (at === null) return end(TEXT.ended);
  retryTimer = setTimeout(() => { attempts++; connect(); }, at - now);
}

function dropped() {
  droppedAt = performance.now();
  attempts = 0;
  clearTimeout(giveUpTimer);
  giveUpTimer = setTimeout(() => end(TEXT.ended), GIVE_UP_MS);
}

/** Lets the current socket go: its events are no longer heard, and it is closed normally. */
function retire() {
  const ws = socket;
  socket = null;
  clearInterval(watchdog);
  clearTimeout(pumpTimer);
  outbox.length = 0; // nothing waits for the next connection: mute and voice are sent again after the resume
  endPreview();
  if (ws === null) return;
  ws.onopen = ws.onmessage = ws.onclose = null;
  try { ws.close(1000); } catch { /* it is closing already */ }
}

/** The end, for any reason: the socket is closed, the microphone stopped, the agent's audio dropped, the screen let go. */
function end(text, phase = "ended") {
  if (over) return;
  over = true;
  endPhase = phase;
  clearTimeout(retryTimer);
  clearTimeout(giveUpTimer);
  clearTimeout(noticeTimer);
  clearInterval(keepAlive);
  retire();
  joined = false;
  forgetResume(sessionStorage);
  if (credential !== null) clearAddress(); // a dead link leaves the address too
  ui.line.textContent = text;
  ui.lamp.setAttribute("data-line", phase);
  ui.notice.hidden = ui.retry.hidden = ui.voice.hidden = true;
  ui.voice.open = false;
  showMic("", false);
  stopAudio();
  update();
}

function clearAddress() {
  history.replaceState(null, "", location.pathname + location.search);
}

/** A text message on the joined connection, paced to stay inside the server's limit. Nothing is kept for a later connection. */
function sendText(message) {
  if (!joined || outbox.length >= OUTBOX_MAX) return;
  outbox.push(JSON.stringify(message));
  pump();
}

function pump() {
  clearTimeout(pumpTimer);
  while (outbox.length > 0) {
    const wait = pacer.take(performance.now());
    if (wait > 0) {
      pumpTimer = setTimeout(pump, wait);
      return;
    }
    socket.send(outbox.shift());
  }
}

/** Decline or hang up, then the end. Not paced: the pacer keeps to half of the server's limit, so one more message fits. */
function sendLast(message, reason) {
  if (joined) socket.send(JSON.stringify(message));
  end(endedText(reason));
  closeSoon();
}

/** A pop-up window closes itself a moment after an end the call itself made; a failure end leaves its words on screen. */
function closeSoon() {
  if (popup) setTimeout(() => window.close(), CLOSE_MS);
}

// --- audio --------------------------------------------------------------------------------------------------------------

/** The audio context with both worklets and the player; null once they run, otherwise the text to show. One set-up at a time. */
function startAudio() {
  audioStart ??= setUpAudio().then((failure) => {
    if (failure !== null) audioStart = null; // the next click tries again
    return failure;
  });
  return audioStart;
}

async function setUpAudio() {
  let context = null, playNode;
  try {
    context = new AudioContext(); // inside the click, before any await: the browser lets the sound start
    await context.audioWorklet.addModule(new URL("mic-worklet.js", import.meta.url));
    await context.audioWorklet.addModule(new URL("play-worklet.js", import.meta.url));
    playNode = new AudioWorkletNode(context, "play", { numberOfInputs: 0, numberOfOutputs: 1, outputChannelCount: [1] });
    playNode.connect(context.destination);
  } catch (e) {
    context?.close().catch(() => {});
    return micFailureText(e, false);
  }
  ctx = context;
  play = playNode;
  play.port.onmessage = (e) => { if (e.data?.played === previewMark) endPreview(); };
  if (over) {
    stopAudio(); // the call ended while the audio was being set up
    return null;
  }
  hookMic();
  wakeAudio();
  holdWakeLock();
  return null;
}

/** The microphone into its worklet, once both the stream and the context are there. */
function hookMic() {
  if (ctx === null || stream === null || micNode !== null || over) return;
  try {
    const node = new AudioWorkletNode(ctx, "mic", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
    const cutter = new FrameCutter(ctx.sampleRate);
    node.port.onmessage = (e) => { for (const frame of cutter.push(e.data)) sendFrame(frame); };
    ctx.createMediaStreamSource(stream).connect(node);
    node.connect(ctx.destination); // silent; see mic-worklet.js
    micNode = node;
  } catch (e) {
    showMic(micFailureText(e, false), false);
  }
}

/**
 * One 20 ms frame to the server: the microphone's, or silence while muted, and with push to talk while it is not held (the
 * turn is exactly the time it is held). Silence rather than nothing, so the socket never goes quiet.
 */
function sendFrame(frame) {
  if (!joined || !answered || role !== "holder" || socket.bufferedAmount > MAX_BUFFERED_BYTES) return;
  socket.send(muted || (holdToTalk && !talking) ? SILENCE : frame);
}

/** The agent's PCM16 at 24 kHz, at the context's rate, into the playback queue. */
function playAgent(buffer) {
  if (play === null) return;
  const samples = resampleLinear(pcm16ToFloat(new Int16Array(buffer, 0, buffer.byteLength >> 1)), AGENT_RATE, ctx.sampleRate);
  play.port.postMessage(samples, [samples.buffer]);
}

function stopAudio() {
  for (const track of stream?.getTracks() ?? []) track.stop();
  play?.port.postMessage({ flush: true });
  ctx?.close().catch(() => {});
  wakeLock?.release().catch(() => {});
  wakeLock = null;
}

/** A context that the browser holds back (autoplay) or the system suspended is started again. */
function wakeAudio() {
  if (over || ctx === null) return;
  if (ctx.state === "running") return soundRuns();
  ctx.resume().catch(() => {}).then(() => {
    if (ctx.state === "running") soundRuns();
    else if (answered && !soundBlocked) {
      soundBlocked = true;
      showNotice(TEXT.soundOff, false);
      update();
    }
  });
}

function soundRuns() {
  if (!soundBlocked) return;
  soundBlocked = false;
  ui.notice.hidden = true;
  update();
}

/** While answered and the sound cannot run, frames of silence keep the call's socket alive (see KEEP_ALIVE_MS). */
function keepSocketAlive() {
  const needed = joined && answered && !over && role === "holder"
    && (micNode === null || ctx === null || ctx.state !== "running");
  if (needed && socket.bufferedAmount <= MAX_BUFFERED_BYTES) socket.send(SILENCE);
}

/** Keeps the screen on during the call. Failure is ignored: the call works without it. */
async function holdWakeLock() {
  if (over || !answered || wakeLock !== null || !navigator.wakeLock || document.visibilityState !== "visible") return;
  try {
    const lock = await navigator.wakeLock.request("screen");
    if (over || wakeLock !== null) {
      lock.release().catch(() => {});
      return;
    }
    wakeLock = lock;
    lock.addEventListener("release", () => { if (wakeLock === lock) wakeLock = null; });
  } catch { /* ignored */ }
}

// --- voices -------------------------------------------------------------------------------------------------------------

/** The call's voice per language from a joined message: only string ids count. */
function voiceMap(m) {
  const map = {};
  if (m !== null && typeof m === "object") for (const [code, id] of Object.entries(m)) if (typeof id === "string") map[code] = id;
  return map;
}

function showVoices(list, callVoices, follow) {
  const offered = offeredVoices(list);
  ui.voicebox.hidden = offered.length === 0;
  if (offered.length === 0) return;
  const groups = voicesByLanguage(offered), ids = offered.map((v) => v.id);
  voices = {};
  voiceRadios = {};
  for (const [code] of groups) {
    const followed = follow && ids.includes(callVoices[code]);
    const chosen = followed ? callVoices[code] : storedVoice(localStorage, ids, callVoices[code] ?? null, code);
    if (chosen !== null) voices[code] = chosen;
    if (followed) store(VOICE_KEY_PREFIX + code, chosen);
  }
  const rows = [];
  for (const [code, group] of groups) {
    if (groups.length > 1) rows.push(groupHeading(code));
    rows.push(...group.map((v) => voiceRow(v, code)));
  }
  ui.voices.replaceChildren(...rows);
}

/** The Speech panel's settings, each shown as the browser's stored choice, else the call's. The panel is shown once joined. */
function showSpeech(call, follow) {
  const fieldsets = [];
  speechRadios = {};
  for (const { setting, legend, values } of SPEECH_SETTINGS) {
    speechRadios[setting] = {};
    speechChoices[setting] = follow ? call[setting] : storedChoice(localStorage, setting, call[setting]);
    if (follow) store(SPEECH_KEY_PREFIX + setting, call[setting]);
    const fieldset = document.createElement("fieldset"), title = document.createElement("legend"), list = document.createElement("ul");
    title.textContent = legend;
    list.className = "choices";
    for (const [value, text] of values) {
      const item = document.createElement("li"), label = document.createElement("label"), radio = document.createElement("input");
      const name = document.createElement("span");
      radio.type = "radio";
      radio.name = `speech-${setting}`;
      radio.value = value;
      radio.checked = value === speechChoices[setting];
      speechRadios[setting][value] = radio;
      radio.addEventListener("change", () => {
        if (!radio.checked) return;
        speechChoices[setting] = value;
        store(SPEECH_KEY_PREFIX + setting, value);
        changedSinceJoined.add(setting);
        if (role === "waiting") changedWhileWaiting.add(setting);
        sendSpeech(setting, value);
      });
      name.textContent = text;
      label.append(radio, name);
      item.append(label);
      list.append(item);
    }
    fieldset.append(title, list);
    fieldsets.push(fieldset);
  }
  ui.speech.replaceChildren(...fieldsets);
  ui.voice.hidden = false;
}

/** The agent changed a choice: show it and keep it as a click would, without sending it back. Anything unknown is ignored. */
function followSpeech(setting, value) {
  if (!knownChoice(setting, value) || speechRadios[setting] === undefined) return;
  speechChoices[setting] = value;
  store(SPEECH_KEY_PREFIX + setting, value);
  changedSinceJoined.delete(setting); // the newer choice is the call's: an earlier click here is not sent again
  changedWhileWaiting.delete(setting);
  for (const [name, radio] of Object.entries(speechRadios[setting])) radio.checked = name === value;
}

/** The call's voice for a language, chosen elsewhere: show it and keep it as a click would. False when this page does not offer it. */
function followVoice(code, id) {
  if (typeof id !== "string" || voiceRadios[id] === undefined) return false;
  voices[code] = id;
  store(VOICE_KEY_PREFIX + code, id);
  for (const [other, radio] of Object.entries(voiceRadios)) if (radio.name === voiceRadios[id].name) radio.checked = other === id;
  return true;
}

function sendSpeech(setting, value) {
  sendText({ type: "speech", setting, value });
}

/** With more than one language, each group of voices has its language's name over it. */
function groupHeading(code) {
  const heading = document.createElement("li");
  heading.className = "group";
  heading.textContent = LANGUAGE_NAMES[code] ?? code;
  return heading;
}

function voiceRow(v, code) {
  const row = document.createElement("li"), label = document.createElement("label"), radio = document.createElement("input");
  const name = document.createElement("span"), preview = document.createElement("button");
  radio.type = "radio";
  radio.name = `voice-${code}`;
  radio.value = v.id;
  radio.checked = v.id === voices[code];
  voiceRadios[v.id] = radio;
  radio.addEventListener("change", () => {
    if (!radio.checked) return;
    voices[code] = v.id;
    store(VOICE_KEY_PREFIX + code, v.id);
    if (role === "waiting") voicesChangedWhileWaiting.add(code);
    sendText({ type: "voice", id: v.id });
  });
  name.textContent = voiceLabel(v);
  label.append(radio, name);
  preview.type = "button";
  preview.className = "preview";
  preview.textContent = "Preview";
  preview.setAttribute("data-preview", v.id);
  preview.setAttribute("aria-pressed", "false");
  preview.setAttribute("aria-label", `Preview ${v.name || v.id}`);
  preview.addEventListener("click", () => startPreview(v.id));
  previewButtons.push(preview);
  row.append(label, preview);
  return row;
}

/** A short fixed sentence in voice `id`, over the call's socket. The click lets the sound start; one preview at a time. */
async function startPreview(id) {
  if (!joined || previewing !== null) return;
  previewing = id;
  showPreview();
  const failure = await startAudio();
  if (failure !== null || !joined || previewing !== id) {
    if (failure !== null) showNotice(failure);
    return endPreview();
  }
  sendText({ type: "preview", id });
  clearTimeout(previewTimer);
  previewTimer = setTimeout(endPreview, PREVIEW_GIVE_UP_MS);
}

/** The server sent the preview's last audio: it is over once the player reaches this point. */
function previewPlayed() {
  if (previewing === null) return;
  if (play === null) return endPreview();
  previewMark++;
  play.port.postMessage({ mark: previewMark });
}

function endPreview() {
  if (previewing === null) return;
  previewing = null;
  previewMark++; // a mark still queued no longer counts
  clearTimeout(previewTimer);
  showPreview();
}

function showPreview() {
  for (const button of previewButtons) {
    const on = button.getAttribute("data-preview") === previewing;
    button.textContent = on ? "Playing" : "Preview";
    button.setAttribute("aria-pressed", String(on));
    button.disabled = previewing !== null && !on;
  }
}

// --- the screen ---------------------------------------------------------------------------------------------------------

/** Shows each part of the page for where the call stands. */
function update() {
  const shown = endPhase ?? (ringing && !answered ? "ringing" : answered ? "active" : "connecting");
  ui.call.setAttribute("data-phase", shown);
  const caller = ui.caller.getAttribute("data-caller") ?? "";
  if (everJoined) ui.caller.textContent = shown === "ringing" ? callingText(caller) : caller;
  document.title = shown === "ringing" ? callingText(caller) : caller !== "" ? caller : "Call";
  ui.incoming.hidden = over || answered || !everJoined;
  ui.answer.disabled = !joined || !ringing || answering || stream === null;
  ui.decline.disabled = !joined || !ringing || answering;
  ui.controls.hidden = over || !answered;
  ui.after.hidden = !over;
  const live = joined && !over, holder = role === "holder";
  const takeText = !started ? TEXT.takeThis : role === "waiting" ? TEXT.takeBack : TEXT.takeHere;
  ui.take.textContent = takeText;
  ui.take.hidden = over || (started && !(live && (role === "waiting" || needTap)));
  ui.moveto.textContent = TEXT.moveToPhone;
  ui.moveto.hidden = !(live && answered && holder && canMove);
  ui.moveback.textContent = TEXT.moveBack;
  ui.moveback.hidden = !(live && answered && holder && peer);
  for (const part of [ui.interrupt, ui.mute]) part.hidden = !holder;
  ui.talk.hidden = ui.ptthint.hidden = !holdToTalk || !holder;
  ui.ptt.checked = holdToTalk;
  if (!over && answered && keepAlive === 0) keepAlive = setInterval(keepSocketAlive, KEEP_ALIVE_MS);
}

function showText(element, text) {
  element.textContent = text;
  element.hidden = text === "";
}

/** A notice for NOTICE_MS, or until the next one when `fades` is false. */
function showNotice(text, fades = true) {
  showText(ui.notice, text);
  clearTimeout(noticeTimer);
  // A sound that still waits for a click keeps its notice once a passing one fades.
  if (fades) noticeTimer = setTimeout(() => showText(ui.notice, soundBlocked ? TEXT.soundOff : ""), NOTICE_MS);
}

function addTranscript(label, text) {
  if (label === null || typeof text !== "string") return;
  const item = document.createElement("li"), who = document.createElement("span"), said = document.createElement("span");
  item.className = label === "You" ? "you" : "agent";
  who.className = "speaker";
  said.className = "said";
  who.textContent = label;
  said.textContent = text;
  item.append(who, said);
  ui.transcript.append(item);
  while (ui.transcript.children.length > TRANSCRIPT_LINES) ui.transcript.firstElementChild.remove();
}

function talk(down) {
  if (talking === down) return;
  talking = down;
  ui.talk.setAttribute("aria-pressed", String(down));
  sendText({ type: "talk", down });
}

function load(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function store(key, value) {
  try { localStorage.setItem(key, value); } catch { /* remembered for this page only */ }
}

// --- controls -----------------------------------------------------------------------------------------------------------

ui.micretry.addEventListener("click", async () => {
  await getMic();
  needTap = role === "holder" && stream === null && !askingMic;
  update();
});
ui.take.addEventListener("click", () => tapTake());
ui.moveto.addEventListener("click", () => sendText({ type: "move_ticket" }));
ui.moveback.addEventListener("click", () => sendText({ type: "give" }));

// A first open or join that was refused for now (busy, a lost connection) is tried again with the same credential.
ui.retry.addEventListener("click", () => {
  if (over || everJoined || socket !== null || credential === null) return;
  ui.retry.hidden = true;
  ui.line.textContent = TEXT.connecting;
  connect();
});

/** Answer: the audio set-up, then "answer". The join becomes final on the server. */
async function answerCall() {
  if (!joined || !ringing || answering || answered || stream === null) return;
  answering = true;
  update();
  const failure = await startAudio();
  answering = false;
  if (over) return;
  if (failure !== null) showMic(failure, false); // nothing is sent; Answer stays and tries again
  else if (joined && ringing) {
    answered = true;
    showMic("", false);
    sendText({ type: "answer" });
    holdWakeLock();
  } // else the socket dropped meanwhile: Answer comes back with the resume
  update();
}

ui.answer.addEventListener("click", () => answerCall());
ui.decline.addEventListener("click", () => { if (joined && ringing && !answering) sendLast({ type: "decline" }, "declined"); });
ui.hangup.addEventListener("click", () => sendLast({ type: "hangup" }, "user_left"));

ui.mute.addEventListener("click", () => {
  muted = !muted;
  ui.mute.textContent = muted ? "Unmute" : "Mute";
  ui.mute.setAttribute("aria-pressed", String(muted));
  sendText({ type: "mute", on: muted });
});

// Interrupt works with push to talk on too: nothing the user says cuts the agent off, so this button (and Escape in Claude
// Code) is how it is stopped at once.
ui.interrupt.addEventListener("click", () => sendText({ type: "interrupt" }));

ui.talk.addEventListener("pointerdown", (e) => {
  if (!holdToTalk || !e.isPrimary || e.button !== 0) return;
  e.preventDefault();
  ui.talk.setPointerCapture(e.pointerId);
  talk(true);
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture", "blur"]) ui.talk.addEventListener(type, () => talk(false));
ui.talk.addEventListener("keydown", (e) => {
  if (!holdToTalk || e.key !== "Enter") return;
  e.preventDefault();
  if (!e.repeat) talk(true);
});
ui.talk.addEventListener("keyup", (e) => {
  if (!holdToTalk || e.key !== "Enter") return;
  e.preventDefault();
  talk(false);
});
ui.talk.addEventListener("contextmenu", (e) => e.preventDefault());

// With push to talk on, the space bar is held to talk when nothing that Space works is focused: the page itself, or the
// hold-to-talk button. On a focused button, switch, radio or the voice menu Space keeps its own job, so the page stays usable
// from the keyboard (push to talk can be switched off again). A held key repeats its keydown; talk goes once.
const isSpace = (e) => e.code === "Space" || e.key === " ";
const spaceTalks = (e) => holdToTalk && answered && !over && role === "holder"
  && (e.target === ui.talk || e.target === document.body || e.target === document.documentElement || e.target == null);
let spaceHeld = false; // this Space press started the turn
document.addEventListener("keydown", (e) => {
  if (!isSpace(e) || !spaceTalks(e)) return;
  e.preventDefault();
  if (e.repeat) return;
  spaceHeld = true;
  talk(true);
});
document.addEventListener("keyup", (e) => {
  if (!isSpace(e)) return;
  if (spaceTalks(e)) e.preventDefault(); // no click on the focused hold-to-talk button either
  if (!spaceHeld) return;
  spaceHeld = false; // released wherever the focus went meanwhile
  talk(false);
});
window.addEventListener("blur", () => {
  spaceHeld = false;
  talk(false);
});

ui.ptt.addEventListener("change", () => {
  talk(false);
  holdToTalk = ui.ptt.checked;
  store(PTT_KEY, holdToTalk ? "1" : "0");
  update();
});

// The voice chooser closes on a click outside it and on Escape, as a menu does.
document.addEventListener("pointerdown", (e) => { if (ui.voice.open && !ui.voice.contains(e.target)) ui.voice.open = false; });
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !ui.voice.open) return;
  ui.voice.open = false;
  ui.voice.querySelector("summary").focus();
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || ctx === null) return;
  wakeAudio();
  holdWakeLock(); // the browser lets the lock go whenever the page is hidden
});
document.addEventListener("pointerdown", wakeAudio);
document.addEventListener("keydown", wakeAudio);

// --- start --------------------------------------------------------------------------------------------------------------

if (callId === null) {
  end(TEXT.unavailable, "unavailable");
} else {
  if (saved !== null) dropped(); // a reload: the server counts its 60 s from the old page's drop
  update();
  if (started) {
    connect();
    getMic();
  } else {
    ui.line.textContent = TEXT.moveReady;
    ui.lamp.setAttribute("data-line", "ringing");
  }
}
