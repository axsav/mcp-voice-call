// call.js on a fake page (fake-page.mjs): what it sends, shows, stores and stops.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { ID, ITALIAN, R1, R2, SECRET, TICKET, VOICES, openPage } from "./fake-page.mjs";

const BUSY = "The call service is busy. Try again in a minute.", INVALID = "This call link is no longer valid";
const ASKING = "Allow the microphone to take the call.";
const REFUSED = "Microphone access was refused. Allow it in the browser settings, then click Try again.";
const TAKEN = "This call was opened in another tab";
const MIC = { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } };

/** A page that joined and answered; the socket's sent messages are cleared. */
async function inCall(t, options) {
  const page = await openPage(t, undefined, options);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  await page.answer();
  s.say({ type: "state", state: "listening" });
  s.sent.length = 0;
  return page;
}

/** Advances the clock until the page opens its next socket, and returns it. */
function nextSocket(page) {
  const n = page.sockets.length;
  for (let waited = 0; page.sockets.length === n; waited++) {
    assert.ok(waited < 60_000, "no attempt came");
    page.clock.advance(1);
  }
  return page.socket();
}

/** The microphone worklet's block of `n` samples, all `value`. */
function micBlock(page, n, value) {
  page.mic().port.onmessage({ data: new Float32Array(n).fill(value) });
}

// --- opening and joining ------------------------------------------------------------------------------------------------

test("history_cleared_after_open", async (t) => {
  const page = await openPage(t);
  const s = page.socket();
  assert.equal(s.url, `ws://127.0.0.1:8765/v1/calls/${ID}/ws`);
  s.open();
  assert.deepEqual(s.texts, [{ type: "open", ticket: TICKET }]);
  assert.deepEqual(page.replaced, []); // the fragment stays until the server took the ticket
  page.join();
  assert.deepEqual(page.replaced, ["/call/"]);
  assert.ok(page.replaced.every((url) => !url.includes("#")));
});

test("a join link sends join with its secret", async (t) => {
  const page = await openPage(t, `#${ID}.${SECRET}`);
  page.socket().open();
  assert.deepEqual(page.socket().texts, [{ type: "join", secret: SECRET }]);
});

test("the socket is wss: for a page that is not on a loopback host over http", async (t) => {
  const page = await openPage(t, undefined, { protocol: "https:", host: "calls.example.test" });
  assert.equal(page.socket().url, `wss://calls.example.test/v1/calls/${ID}/ws`);
});

test("without a link or a call to resume the link is no longer valid, and nothing connects", async (t) => {
  for (const hash of ["", `#${ID}`, `#${ID}.${SECRET}.a`, "#open.nonsense"]) {
    const page = await openPage(t, hash);
    assert.equal(page.visibleText("line"), INVALID, hash);
    assert.equal(page.sockets.length, 0, hash);
    assert.equal(page.media.length, 0, hash); // nor is the microphone asked for
    assert.equal(page.el("call").getAttribute("data-phase"), "unavailable");
  }
});

test("the socket opens at once, while the microphone prompt is still open: the ticket must not wait for it", async (t) => {
  const page = await openPage(t, undefined, { mic: "manual" });
  assert.deepEqual(page.media, [MIC]);
  assert.equal(page.sockets.length, 1);
});

test("joined shows who is calling and why, with Answer and Decline", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  assert.equal(page.visibleText("after"), null);
  assert.equal(page.visibleText("caller"), "refactor session is calling");
  assert.equal(page.visibleText("reason"), "Tests pass; one design question");
  assert.equal(page.visibleText("line"), "Ringing…");
  assert.equal(page.document.title, "refactor session is calling");
  assert.equal(page.el("incoming").hidden, false);
  assert.equal(page.el("answer").disabled, false);
  assert.equal(page.el("controls").hidden, true);
  assert.equal(page.el("call").getAttribute("data-phase"), "ringing");
  assert.deepEqual(s.texts.slice(1), []); // nothing before Answer
});

test("answer_enabled_only_when_mic_live", async (t) => {
  const page = await openPage(t, undefined, { mic: "manual" });
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  assert.equal(page.visibleText("mic"), ASKING);
  assert.equal(page.el("answer").disabled, true);
  assert.equal(page.el("decline").disabled, false); // declining needs no microphone
  page.el("answer").fire("click");
  await page.flush();
  assert.ok(!s.texts.some((m) => m.type === "answer"));
  page.grantMic();
  await page.flush();
  assert.equal(page.visibleText("mic"), null);
  assert.equal(page.el("answer").disabled, false);
  await page.answer();
  assert.deepEqual(s.texts.at(-1), { type: "answer" });
  assert.equal(page.media.length, 1); // Answer does not ask again
});

test("Answer starts the context, both worklets and the wake lock, then sends answer", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  await page.answer();
  assert.deepEqual(page.contexts[0].modules.map((u) => u.split("/").at(-1)), ["mic-worklet.js", "play-worklet.js"]);
  assert.equal(page.locks.length, 1);
  assert.deepEqual(s.texts.at(-1), { type: "answer" });
  assert.equal(page.el("incoming").hidden, true);
  assert.equal(page.el("controls").hidden, false);
  assert.equal(page.el("caller").text, "refactor session");
  assert.equal(page.el("call").getAttribute("data-phase"), "active");
});

test("a refused microphone is explained with Try again, which asks again; Answer waits for it", async (t) => {
  const page = await openPage(t, undefined, { mic: "refused" });
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  assert.equal(page.visibleText("mic"), REFUSED);
  assert.equal(page.visibleText("micretry"), "Try again");
  assert.equal(page.el("answer").disabled, true);
  page.el("micretry").fire("click");
  await page.flush();
  assert.equal(page.media.length, 2);
  assert.equal(page.visibleText("mic"), REFUSED);
  page.micMode = "ok"; // allowed in the browser settings
  page.el("micretry").fire("click");
  await page.flush();
  assert.equal(page.visibleText("mic"), null);
  assert.equal(page.visibleText("micretry"), null);
  assert.equal(page.el("answer").disabled, false);
  await page.answer();
  assert.deepEqual(s.texts.at(-1), { type: "answer" });
});

test("a missing microphone names the error; Try again runs one prompt at a time", async (t) => {
  const page = await openPage(t, undefined, { mic: "manual" });
  page.denyMic("NotFoundError");
  await page.flush();
  assert.equal(page.visibleText("mic"), "The microphone could not be started (NotFoundError).");
  page.el("micretry").fire("click");
  page.el("micretry").fire("click"); // a double click: one prompt
  await page.flush();
  assert.equal(page.media.length, 2);
  assert.equal(page.visibleText("mic"), ASKING);
  assert.deepEqual(page.logged, []);
});

test("an audio set-up that fails at Answer sends nothing, keeps the microphone, and Answer tries again", async (t) => {
  const page = await openPage(t, undefined, { audio: "AbortError" });
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  const before = s.sent.length;
  await page.answer();
  assert.equal(page.visibleText("mic"), "The microphone could not be started (AbortError).");
  assert.equal(s.sent.length, before);
  assert.equal(page.contexts[0].state, "closed");
  assert.ok(page.tracks.every((track) => !track.stopped));
  assert.equal(page.el("answer").disabled, false);
  page.audioMode = "ok";
  await page.answer();
  assert.equal(page.media.length, 1);
  assert.equal(page.contexts.length, 2);
  assert.deepEqual(s.sent.slice(before).map((d) => JSON.parse(d)), [{ type: "answer" }]);
});

// --- in the call ------------------------------------------------------------------------------------------------------------

test("microphone blocks go out as 640-byte frames; while muted the frames are silence", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  micBlock(page, 960, 0.5); // 20 ms at 48 kHz
  assert.equal(s.frames.length, 1);
  assert.equal(s.frames[0].byteLength, 640);
  assert.equal(new Int16Array(s.frames[0]).at(-1), 16384);
  page.el("mute").fire("click");
  assert.deepEqual(s.texts, [{ type: "mute", on: true }]);
  assert.equal(page.el("mute").textContent, "Unmute");
  assert.equal(page.el("mute").getAttribute("aria-pressed"), "true");
  micBlock(page, 960, 0.5);
  assert.ok(new Int16Array(s.frames[1]).every((v) => v === 0));
  page.el("mute").fire("click");
  assert.equal(page.el("mute").textContent, "Mute");
  assert.deepEqual(s.texts.at(-1), { type: "mute", on: false });
});

test("no frames go out before Answer, and frames are dropped, not queued, behind a stalled network", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  page.voice("af_heart").preview.fire("click"); // the audio runs for the preview, the call is not answered
  await page.flush();
  micBlock(page, 960, 0.1);
  assert.equal(s.frames.length, 0);
  await page.answer();
  s.bufferedAmount = 64_000;
  micBlock(page, 960, 0.1);
  assert.equal(s.frames.length, 0);
  s.bufferedAmount = 0;
  micBlock(page, 960, 0.1);
  assert.equal(s.frames.length, 1);
});

test("the agent's audio is resampled to the context's rate and queued; flush empties the queue", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  s.say(new Int16Array(960).fill(16384).buffer); // 40 ms at 24 kHz
  const [block] = page.play().posted;
  assert.ok(block instanceof Float32Array);
  assert.equal(block.length, 1920); // 40 ms at 48 kHz
  assert.equal(block[0], 0.5);
  s.say({ type: "flush" });
  assert.deepEqual(page.play().posted.at(-1), { flush: true });
});

test("each state has its line and its lamp; an unknown one changes nothing", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  for (const [state, text] of [["listening", "Listening…"], ["hearing", "Hearing you…"], ["transcribing", "Writing it down…"],
    ["agent_working", "Agent is working…"],
    ["agent_paused", "The agent was stopped. Continue in the session."], ["agent_speaking", "Agent is speaking…"]]) {
    s.say({ type: "state", state });
    assert.equal(page.visibleText("line"), text);
    assert.equal(page.el("lamp").getAttribute("data-line"), state);
  }
  s.say({ type: "state", state: "constructor" });
  s.say({ type: "ping" });
  s.say({ type: "something_new" });
  s.say("not json");
  assert.equal(page.visibleText("line"), "Agent is speaking…");
});

test("a notice shows for four seconds", async (t) => {
  const page = await inCall(t);
  page.socket().say({ type: "notice", code: "stt_failed" });
  assert.equal(page.visibleText("notice"), "Didn't catch that.");
  page.clock.advance(3999);
  assert.equal(page.visibleText("notice"), "Didn't catch that.");
  page.clock.advance(1);
  assert.equal(page.visibleText("notice"), null);
  page.socket().say({ type: "notice", code: "something_else" });
  assert.equal(page.visibleText("notice"), null);
});

test("the last six transcript lines are kept", async (t) => {
  const page = await inCall(t);
  for (let i = 1; i <= 8; i++) page.socket().say({ type: "transcript", who: i % 2 ? "you" : "agent", text: `line ${i}` });
  page.socket().say({ type: "transcript", who: "someone", text: "ignored" });
  assert.deepEqual(page.lines(), ["You line 3", "Agent line 4", "You line 5", "Agent line 6", "You line 7", "Agent line 8"]);
});

test("ended shows the reason in words and lets go of everything", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  s.say({ type: "state", state: "ended", reason: "agent_quiet" });
  assert.equal(page.visibleText("line"), "The agent went quiet, so the call ended");
  assert.equal(page.el("call").getAttribute("data-phase"), "ended");
  assert.equal(page.visibleText("after"), "You can close this tab.");
  assert.equal(s.closedWith, 1000);
  assert.ok(page.tracks.every((track) => track.stopped));
  assert.deepEqual(page.play().posted.at(-1), { flush: true });
  assert.ok(page.locks.every((lock) => lock.released));
  assert.equal(page.contexts[0].state, "closed");
  assert.equal(page.el("controls").hidden, true);
  assert.equal(page.session.size, 0); // nothing left to resume
  s.drop();
  page.clock.advance(120_000);
  assert.equal(page.sockets.length, 1); // never reconnects
});

test("a missed call while ringing", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  s.say({ type: "state", state: "ended", reason: "ring_timeout" });
  assert.equal(page.visibleText("line"), "Missed call");
  assert.equal(page.el("incoming").hidden, true);
});

test("Hang up sends hangup and ends; Decline sends decline and ends", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  page.el("hangup").fire("click");
  assert.deepEqual(s.texts, [{ type: "hangup" }]);
  assert.equal(s.closedWith, 1000);
  assert.equal(page.visibleText("line"), "You ended the call");
  assert.ok(page.tracks.every((track) => track.stopped));

  const ringing = await openPage(t);
  const r = ringing.join();
  r.say({ type: "state", state: "ringing" });
  ringing.el("decline").fire("click");
  assert.deepEqual(r.texts.at(-1), { type: "decline" });
  assert.equal(r.closedWith, 1000);
  assert.equal(ringing.visibleText("line"), "You ended the call");
});

test("the server's refusals of the first open", async (t) => {
  for (const [code, text, tryAgain] of [["bad_secret", INVALID, false], ["closed", INVALID, false],
    ["already_answered", "This call was already answered in another tab", false], ["busy", BUSY, true]]) {
    const page = await openPage(t);
    page.socket().open();
    page.socket().say({ type: "error", code });
    assert.equal(page.visibleText("line"), text, code);
    assert.equal(page.visibleText("retry"), tryAgain ? "Try again" : null, code);
    if (!tryAgain) assert.deepEqual(page.replaced, ["/call/"], code); // a dead link leaves the address too
    page.clock.advance(120_000);
    assert.equal(page.sockets.length, 1, code); // the first open is not tried again on its own
  }
  const closed = await openPage(t);
  closed.socket().drop(1013); // a close without a message
  assert.equal(closed.visibleText("line"), BUSY);
  assert.equal(closed.visibleText("retry"), "Try again");
});

test("Try again after busy sends the same credential on a new socket, one attempt at a time", async (t) => {
  const page = await openPage(t);
  const first = page.socket();
  first.open();
  first.say({ type: "error", code: "busy" });
  assert.equal(first.closedWith, 1000);
  page.el("retry").fire("click");
  page.el("retry").fire("click"); // a double click
  assert.equal(page.sockets.length, 2);
  assert.equal(page.visibleText("retry"), null);
  const again = page.socket();
  again.open();
  assert.deepEqual(again.texts, [{ type: "open", ticket: TICKET }]);
  page.join();
  again.say({ type: "state", state: "ringing" });
  assert.equal(page.visibleText("caller"), "refactor session is calling");
});

test("taken_over_shows_other_tab_text", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  s.say({ type: "error", code: "taken_over" });
  s.drop(4409);
  assert.equal(page.visibleText("line"), TAKEN);
  assert.equal(page.el("call").getAttribute("data-phase"), "ended");
  assert.equal(page.el("incoming").hidden, true);
  assert.equal(page.session.size, 0);
  assert.ok(page.tracks.every((track) => track.stopped));
  page.clock.advance(120_000);
  assert.equal(page.sockets.length, 1); // the other tab has the call: nothing reconnects

  const bare = await openPage(t);
  bare.join();
  bare.socket().drop(4409); // the close alone says the same
  assert.equal(bare.visibleText("line"), TAKEN);
});

test("already_answered after Answer ends the page", async (t) => {
  const page = await inCall(t);
  page.socket().say({ type: "error", code: "already_answered" });
  assert.equal(page.visibleText("line"), "This call was already answered in another tab");
});

// --- drops, resumes and reloads -------------------------------------------------------------------------------------------

test("a drop is resumed after 1 s with the newest resume secret, which every joined replaces", async (t) => {
  const page = await inCall(t);
  page.socket().drop();
  assert.equal(page.visibleText("line"), "Connection lost. Reconnecting…");
  assert.equal(page.el("lamp").getAttribute("data-line"), "reconnecting");
  page.clock.advance(999);
  assert.equal(page.sockets.length, 1);
  page.clock.advance(1);
  const second = page.join(R2);
  assert.deepEqual(second.texts[0], { type: "resume", secret: R1 });
  second.say({ type: "state", state: "listening" });
  assert.equal(page.visibleText("line"), "Listening…");
  second.drop();
  page.clock.advance(1000);
  page.socket().open();
  assert.deepEqual(page.socket().texts[0], { type: "resume", secret: R2 });
});

test("after a resume the page sends mute when muted, but no answer", async (t) => {
  const page = await inCall(t);
  page.el("mute").fire("click");
  page.socket().drop();
  page.clock.advance(1000);
  const s = page.join(R2);
  assert.deepEqual(s.texts.slice(1), [{ type: "mute", on: true }]);
  s.say({ type: "state", state: "listening" });
  assert.equal(page.el("incoming").hidden, true);
  assert.equal(page.el("controls").hidden, false);
  micBlock(page, 960, 0.5);
  assert.equal(s.frames.length, 1);
});

test("an answer lost in a drop: when the call still rings after the resume, Answer comes back", async (t) => {
  const page = await inCall(t);
  page.socket().drop();
  page.clock.advance(1000);
  const r = page.join(R2);
  r.say({ type: "state", state: "ringing" });
  assert.equal(page.el("incoming").hidden, false);
  assert.equal(page.el("answer").disabled, false);
  assert.equal(page.el("controls").hidden, true);
  micBlock(page, 960, 0.5);
  assert.equal(r.frames.length, 0);
  await page.answer();
  assert.deepEqual(r.texts.at(-1), { type: "answer" });
  assert.equal(page.contexts.length, 1); // the audio set up before is used again
});

test("resume attempts run one at a time after 1, 2, 4 and 8 s, then every 15 s, and stop 60 s after the drop", async (t) => {
  const page = await inCall(t);
  const dropped = page.clock.now;
  page.socket().drop();
  const starts = [];
  for (let n = page.sockets.length; page.el("call").getAttribute("data-phase") !== "ended"; ) {
    assert.ok(page.clock.now - dropped < 120_000, "the page never gave up");
    page.clock.advance(1);
    if (page.sockets.length > n) {
      n = page.sockets.length;
      starts.push(page.clock.now - dropped);
      page.socket().drop();
    }
  }
  assert.deepEqual(starts, [1000, 3000, 7000, 15000, 30000, 45000, 60000]);
  assert.ok(page.tracks.every((track) => track.stopped));
});

test("whatever is in flight, the page ends 75 s after the drop", async (t) => {
  const page = await inCall(t);
  page.socket().drop();
  const attempt = nextSocket(page); // it never opens
  page.clock.advance(73_999);
  assert.equal(page.visibleText("line"), "Connection lost. Reconnecting…");
  page.clock.advance(1);
  assert.equal(page.el("call").getAttribute("data-phase"), "ended");
  assert.equal(attempt.closedWith, 1000);
});

test("while reconnecting, busy and a bare close go on; closed ends the call, bad_secret says the link is dead", async (t) => {
  const page = await inCall(t);
  page.socket().drop();
  for (const code of ["busy", null]) {
    const attempt = nextSocket(page);
    attempt.open();
    if (code === null) attempt.drop();
    else attempt.say({ type: "error", code });
    assert.equal(page.visibleText("line"), "Connection lost. Reconnecting…", String(code));
  }
  const last = nextSocket(page);
  last.open();
  last.say({ type: "error", code: "closed" });
  assert.equal(page.visibleText("line"), "The call has ended");

  const other = await inCall(t);
  other.socket().drop();
  const attempt = nextSocket(other);
  attempt.open();
  attempt.say({ type: "error", code: "bad_secret" });
  assert.equal(other.visibleText("line"), INVALID);
});

test("a joined socket that hears nothing for 25 s is given up and resumed", async (t) => {
  const page = await inCall(t);
  page.clock.advance(20_000);
  page.socket().say({ type: "ping" });
  page.clock.advance(24_000);
  assert.equal(page.sockets.length, 1);
  page.clock.advance(6000);
  assert.equal(page.visibleText("line"), "Connection lost. Reconnecting…");
  assert.equal(page.sockets[0].closedWith, 1000);
});

test("resume_secret_kept_in_session_storage", async (t) => {
  const first = await openPage(t);
  first.join(R1);
  assert.deepEqual(JSON.parse(first.session.get("mvc.resume")), { id: ID, secret: R1 });
  first.socket().say({ type: "state", state: "ringing" });

  // The reload: the fragment is gone, sessionStorage stays.
  const page = await openPage(t, "", { session: first.session });
  const s = page.socket();
  assert.equal(s.url, `ws://127.0.0.1:8765/v1/calls/${ID}/ws`);
  s.open();
  assert.deepEqual(s.texts, [{ type: "resume", secret: R1 }]);
  page.join(R2);
  assert.deepEqual(JSON.parse(page.session.get("mvc.resume")), { id: ID, secret: R2 });
  s.say({ type: "state", state: "ringing" });
  assert.equal(page.visibleText("caller"), "refactor session is calling");
  assert.equal(page.el("answer").disabled, false);
});

test("a reload into an answered call goes on with the call, and keeps the socket alive until the sound can start", async (t) => {
  const first = await inCall(t);
  const page = await openPage(t, "", { session: first.session, audioState: "suspended" });
  const s = page.join(R2);
  s.say({ type: "state", state: "listening" });
  await page.flush();
  assert.equal(page.el("controls").hidden, false);
  assert.equal(page.el("incoming").hidden, true);
  assert.ok(!s.texts.some((m) => m.type === "answer"));
  assert.equal(page.visibleText("notice"), "Click anywhere to turn the sound on.");
  page.clock.advance(3000); // the server takes 5 s without a frame for a page that is gone
  assert.ok(s.frames.length >= 2);
  assert.ok(s.frames.every((f) => f.byteLength === 640 && new Int16Array(f).every((v) => v === 0)));
  page.audioState = "running"; // the click lets the audio start
  page.document.fire("pointerdown");
  await page.flush();
  assert.equal(page.visibleText("notice"), null);
  const sent = s.frames.length;
  page.clock.advance(3000);
  assert.equal(s.frames.length, sent); // the microphone's frames take over
});

test("a waiting page that reloads shows the answered call: Hang up, no Answer or Decline, and no microphone", async (t) => {
  const first = await inCall(t);
  const page = await openPage(t, "", { session: first.session });
  const s = page.join(R2, { can_move: true });
  s.say({ type: "line", role: "waiting", peer: true });
  s.say({ type: "state", state: "listening" });
  await page.flush();
  assert.equal(page.el("controls").hidden, false);
  assert.equal(page.el("hangup").hidden, false);
  assert.equal(page.el("incoming").hidden, true);
  assert.equal(page.visibleText("line"), "On your other device");
  assert.ok(page.tracks.every((track) => track.stopped)); // the microphone asked for as the page opened is let go
  assert.equal(page.contexts.length, 0);
});

test("a reload of an ended call: the stored call is refused and forgotten", async (t) => {
  const session = new Map([["mvc.resume", JSON.stringify({ id: ID, secret: R1 })]]);
  const page = await openPage(t, "", { session });
  page.socket().open();
  page.socket().say({ type: "error", code: "closed" });
  assert.equal(page.visibleText("line"), INVALID);
  assert.equal(session.size, 0);
});

// --- voices -----------------------------------------------------------------------------------------------------------------

test("the voice chooser lists the offered voices, the call's voice chosen", async (t) => {
  const page = await openPage(t);
  assert.equal(page.el("voice").hidden, true);
  page.join();
  assert.equal(page.el("voice").hidden, false);
  const heart = page.voice("af_heart"), george = page.voice("bm_george");
  assert.equal(heart.radio.checked, true);
  assert.equal(george.radio.checked, false);
  assert.ok([...page.el("voices").all()].some((e) => e.text === "George · British · male"));
  assert.equal(george.preview.getAttribute("aria-label"), "Preview George");
});

test("no voices offered: no voice chooser, but the Speech panel", async (t) => {
  const page = await openPage(t);
  assert.equal(page.el("voice").hidden, true);
  page.join(R1, { voices: [] });
  assert.equal(page.el("voice").hidden, false);
  assert.equal(page.el("voicebox").hidden, true);
  assert.equal(page.speech("speed", "normal").checked, true);
});

// --- speech settings --------------------------------------------------------------------------------------------------------

const CALL_SPEECH = { speed: "normal", pace: "normal", listening: "accurate" };
const speechMessages = (s) => s.texts.filter((m) => m.type === "speech");
const shown = (page) => ["speed", "pace", "listening"].map((k) => [...page.el("speech").all()]
  .find((e) => e.type === "radio" && e.name === `speech-${k}` && e.checked)?.value);

test("the panel shows the call's speech choices after joined", async (t) => {
  const page = await openPage(t);
  page.join(R1, { speech: { speed: "slow", pace: "long", listening: "fast" } });
  assert.deepEqual(shown(page), ["slow", "long", "fast"]);
  const legends = [...page.el("speech").all()].filter((e) => e.tagName === "LEGEND").map((e) => e.text);
  assert.deepEqual(legends, ["Speaking speed", "Wait before answering", "Listening"]);
  assert.equal(speechMessages(page.socket()).length, 0);
});

test("a stored speed that differs from the call's is sent once and shown", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.speech.speed": "fast" } });
  const s = page.join(R1, { speech: CALL_SPEECH });
  assert.deepEqual(speechMessages(s), [{ type: "speech", setting: "speed", value: "fast" }]);
  assert.deepEqual(shown(page), ["fast", "normal", "accurate"]);
});

test("a garbled stored choice sends nothing and shows the call's value", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.speech.speed": "1.2", "mvc.speech.pace": "" } });
  const s = page.join(R1, { speech: CALL_SPEECH });
  assert.equal(speechMessages(s).length, 0);
  assert.deepEqual(shown(page), ["normal", "normal", "accurate"]);
});

test("choosing a radio stores the choice and sends it", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("pace", "short");
  radio.checked = true;
  radio.fire("change");
  assert.deepEqual(speechMessages(s), [{ type: "speech", setting: "pace", value: "short" }]);
  assert.equal(page.storage.get("mvc.speech.pace"), "short");
  assert.deepEqual(shown(page), ["normal", "short", "accurate"]);
});

test("a joined without speech shows normal, normal, accurate, and choosing still sends", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  assert.deepEqual(shown(page), ["normal", "normal", "accurate"]);
  assert.equal(speechMessages(s).length, 0);
  const radio = page.speech("listening", "fast");
  radio.checked = true;
  radio.fire("change");
  assert.deepEqual(speechMessages(s), [{ type: "speech", setting: "listening", value: "fast" }]);
});

test("a speech message from the server selects the control and stores the choice", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "speech", setting: "speed", value: "slow" });
  assert.equal(page.speech("speed", "slow").checked, true);
  assert.deepEqual(shown(page), ["slow", "normal", "accurate"]);
  assert.equal(page.storage.get("mvc.speech.speed"), "slow");
  assert.equal(speechMessages(s).length, 0);
});

test("a speech message with an unknown setting or value is ignored", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "speech", setting: "volume", value: "loud" });
  s.say({ type: "speech", setting: "speed", value: "warp" });
  s.say({ type: "speech", setting: "speed" });
  assert.deepEqual(shown(page), ["normal", "normal", "accurate"]);
  assert.equal(page.storage.size, 0);
  assert.equal(speechMessages(s).length, 0);
});

test("a speech message leaves the other two choices as they are", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.speech.pace": "long" } });
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "speech", setting: "listening", value: "fast" });
  assert.deepEqual(shown(page), ["normal", "long", "fast"]);
  assert.equal(page.storage.get("mvc.speech.pace"), "long");
  assert.equal(page.storage.has("mvc.speech.speed"), false);
});

test("a resume follows a choice changed while the page was away", async (t) => {
  const page = await openPage(t);
  page.join(R1, { speech: CALL_SPEECH });
  page.socket().drop();
  const s2 = nextSocket(page);
  s2.open();
  s2.say({ type: "joined", resume: R2, caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" },
           speech: { speed: "slow", pace: "long", listening: "fast" } });
  assert.deepEqual(shown(page), ["slow", "long", "fast"]);
  assert.equal(page.storage.get("mvc.speech.speed"), "slow");
  assert.equal(page.storage.get("mvc.speech.pace"), "long");
  assert.equal(page.storage.get("mvc.speech.listening"), "fast");
  assert.equal(speechMessages(s2).length, 0);
});

test("a resume sends again what was clicked before the drop, and follows the call for the rest", async (t) => {
  const page = await openPage(t);
  page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  page.socket().drop();
  const s2 = nextSocket(page);
  s2.open();
  s2.say({ type: "joined", resume: R2, caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" },
           speech: { speed: "normal", pace: "long", listening: "accurate" } });
  assert.deepEqual(speechMessages(s2), [{ type: "speech", setting: "speed", value: "slow" }]);
  assert.deepEqual(shown(page), ["slow", "long", "accurate"]);
});

test("what was clicked before an earlier joined is not sent again on a later resume", async (t) => {
  const page = await openPage(t);
  page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  page.socket().drop();
  const s2 = nextSocket(page);
  s2.open();
  s2.say({ type: "joined", resume: R2, caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" }, speech: CALL_SPEECH });
  s2.drop();
  const s3 = nextSocket(page);
  s3.open();
  s3.say({ type: "joined", resume: "3".repeat(43), caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" },
           speech: { speed: "fast", pace: "normal", listening: "accurate" } });
  assert.equal(speechMessages(s3).length, 0);
  assert.deepEqual(shown(page), ["fast", "normal", "accurate"]);
});

test("after a resume the choice is sent again when the call's differs", async (t) => {
  const page = await openPage(t);
  page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  page.socket().drop();
  const s2 = nextSocket(page);
  s2.open();
  s2.say({ type: "joined", resume: R2, caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" }, speech: CALL_SPEECH });
  assert.deepEqual(speechMessages(s2), [{ type: "speech", setting: "speed", value: "slow" }]);
});

const takeBack = (s, speech) => s.say({ type: "line", role: "holder", peer: false, ...(speech === undefined ? {} : { speech }) });

test("a page that takes the call back adopts the call's speech choices", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "line", role: "waiting", peer: true });
  const before = speechMessages(s).length;
  takeBack(s, { speed: "slow", pace: "long", listening: "fast" });
  await page.flush();
  page.clock.advance(5000);
  assert.deepEqual(shown(page), ["slow", "long", "fast"]);
  assert.equal(page.storage.get("mvc.speech.speed"), "slow");
  assert.equal(page.storage.get("mvc.speech.pace"), "long");
  assert.equal(page.storage.get("mvc.speech.listening"), "fast");
  assert.equal(speechMessages(s).length, before);
});

test("a page that takes the call back sends only what was changed on it while waiting", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "line", role: "waiting", peer: true });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  const before = speechMessages(s).length;
  takeBack(s, { speed: "normal", pace: "long", listening: "fast" });
  await page.flush();
  page.clock.advance(5000);
  assert.deepEqual(speechMessages(s).slice(before), [{ type: "speech", setting: "speed", value: "slow" }]);
  assert.deepEqual(shown(page), ["slow", "long", "fast"]);
});

test("a change made on the page while it held the call is not sent again on a later take-back", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  s.say({ type: "line", role: "waiting", peer: true });
  const before = speechMessages(s).length;
  takeBack(s, { speed: "fast", pace: "normal", listening: "accurate" });
  await page.flush();
  page.clock.advance(5000);
  assert.equal(speechMessages(s).length, before);
  assert.deepEqual(shown(page), ["fast", "normal", "accurate"]);
});

test("a page that takes the call back sends the voice chosen while it waited", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "line", role: "waiting", peer: true });
  const george = page.voice("bm_george").radio;
  george.checked = true;
  george.fire("change");
  page.clock.advance(5000);
  const before = s.texts.filter((m) => m.type === "voice").length;
  takeBack(s);
  await page.flush();
  page.clock.advance(5000);
  const voices = s.texts.filter((m) => m.type === "voice");
  assert.deepEqual(voices.slice(before), [{ type: "voice", id: "bm_george" }]);
});

test("a page that was never waiting sends nothing extra on a holder line", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  const before = s.texts.length;
  takeBack(s);
  await page.flush();
  page.clock.advance(5000);
  assert.equal(s.texts.length, before);
});

test("an unknown_setting notice leaves the page as it is", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "notice", code: "unknown_setting" });
  assert.equal(page.logged.filter(([level]) => level === "error").length, 0);
  assert.deepEqual(shown(page), ["normal", "normal", "accurate"]);
});

test("push to talk's switch is inside the Speech panel, above its hint", () => {
  const html = readFileSync(new URL("../server/src/mvc_server/page/index.html", import.meta.url), "utf8");
  const panel = html.slice(html.indexOf('<details id="voice"'), html.indexOf("</details>"));
  assert.ok(panel.indexOf('id="ptt"') > panel.indexOf('id="speech"') && panel.indexOf('id="ptt"') < panel.indexOf("Changes start with"));
  assert.ok(!html.includes('id="settings"'));
});

test("voice_change_sends_voice_message", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  const george = page.voice("bm_george").radio;
  george.checked = true;
  george.fire("change");
  assert.deepEqual(s.texts.at(-1), { type: "voice", id: "bm_george" });
  assert.equal(page.storage.get("mvc.voice.en"), "bm_george");
});

test("a remembered voice is sent after joined when the call speaks in another", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.voice.en": "bm_george" } });
  const s = page.join();
  assert.deepEqual(s.texts.slice(1), [{ type: "voice", id: "bm_george" }]);
  assert.equal(page.voice("bm_george").radio.checked, true);
  const same = await openPage(t, undefined, { stored: { "mvc.voice.en": "af_heart" } });
  assert.ok(!same.join().texts.some((m) => m.type === "voice"));
  const gone = await openPage(t, undefined, { stored: { "mvc.voice.en": "zf_xiaoxiao" } });
  assert.ok(!gone.join().texts.some((m) => m.type === "voice"));
});

const TWO = { voices: [...VOICES, ...ITALIAN], voice_by_language: { en: "af_heart", it: "if_sara" } };
const groupNames = (page) => [...page.el("voices").all()].filter((e) => e.className === "group").map((e) => e.text);

test("one language: no group headings", async (t) => {
  const page = await openPage(t);
  page.join();
  assert.deepEqual(groupNames(page), []);
  assert.equal(page.el("voices").children.length, 2);
  assert.equal(page.voice("af_heart").radio.name, "voice-en");
});

test("two languages: a heading per language, choice sent per language", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, TWO);
  assert.deepEqual(groupNames(page), ["English", "Italian"]);
  assert.equal(page.voice("if_sara").radio.checked, true);
  assert.equal(page.voice("im_nicola").radio.name, "voice-it");
  const nicola = page.voice("im_nicola").radio;
  nicola.checked = true;
  nicola.fire("change");
  assert.deepEqual(s.texts.at(-1), { type: "voice", id: "im_nicola" });
  assert.equal(page.storage.get("mvc.voice.it"), "im_nicola");
  assert.equal(page.storage.get("mvc.voice.en"), undefined);
});

test("joined sends a stored choice that differs from voice_by_language", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.voice.it": "im_nicola", "mvc.voice.en": "af_heart" } });
  const s = page.join(R1, TWO);
  assert.deepEqual(s.texts.slice(1), [{ type: "voice", id: "im_nicola" }]);
  assert.equal(page.voice("im_nicola").radio.checked, true);
  assert.equal(page.voice("if_sara").radio.checked, false);
});

test("preview_sends_preview_message", async (t) => {
  const page = await openPage(t);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  const button = page.voice("bm_george").preview;
  button.fire("click");
  await page.flush();
  assert.deepEqual(s.texts.at(-1), { type: "preview", id: "bm_george" });
  assert.equal(page.contexts.length, 1); // the click lets the sound start, before Answer
  assert.equal(button.textContent, "Playing");
  assert.equal(button.getAttribute("aria-pressed"), "true");
  s.say(new Int16Array(480).buffer);
  s.say({ type: "audio_end", preview: true });
  const mark = page.play().posted.at(-1);
  assert.equal(typeof mark.mark, "number"); // the player says when everything before it has played
  assert.equal(button.textContent, "Playing");
  page.play().port.onmessage({ data: { played: mark.mark } });
  assert.equal(button.textContent, "Preview");
  assert.equal(button.getAttribute("aria-pressed"), "false");
});

test("a preview that fails, is refused or is flushed is over at once", async (t) => {
  for (const message of [{ type: "notice", code: "tts_failed" }, { type: "notice", code: "preview_busy" }, { type: "flush" }]) {
    const page = await openPage(t);
    const s = page.join();
    const button = page.voice("af_heart").preview;
    button.fire("click");
    await page.flush();
    s.say(message);
    assert.equal(button.textContent, "Preview", JSON.stringify(message));
  }
});

test("tts_failed in a say shows a notice", async (t) => {
  const page = await inCall(t);
  page.socket().say({ type: "notice", code: "tts_failed" });
  assert.equal(page.visibleText("notice"), "The agent's voice could not be played.");
});

// --- talking --------------------------------------------------------------------------------------------------------------

test("space_is_push_to_talk_when_enabled", async (t) => {
  const page = await inCall(t);
  const s = page.socket(), body = page.document.body;
  const key = (type, init = {}) => page.document.fire(type, { key: " ", code: "Space", target: body, ...init });
  assert.equal(key("keydown").defaultPrevented, false); // off: Space is Space
  key("keyup");
  assert.deepEqual(s.texts, []);
  page.el("ptt").checked = true;
  page.el("ptt").fire("change");
  assert.equal(page.el("talk").hidden, false);
  for (let i = 0; i < 4; i++) assert.equal(key("keydown", { repeat: i > 0 }).defaultPrevented, true);
  assert.equal(key("keyup").defaultPrevented, true);
  assert.deepEqual(s.texts, [{ type: "talk", down: true }, { type: "talk", down: false }]);
  page.document.fire("keydown", { key: "a", code: "KeyA", target: body });
  assert.equal(s.texts.length, 2);
  assert.equal(key("keydown", { target: page.el("talk") }).defaultPrevented, true); // the focused hold button talks too
  assert.equal(key("keyup", { target: page.el("talk") }).defaultPrevented, true); // and is not clicked
  assert.deepEqual(s.texts.slice(2), [{ type: "talk", down: true }, { type: "talk", down: false }]);
  key("keydown");
  page.window.fire("blur"); // the window lost focus while held: the turn ends
  assert.deepEqual(s.texts.at(-1), { type: "talk", down: false });
  assert.equal(page.storage.get("mvc.ptt"), "1");
});

test("with push to talk on, Space on a focused button still activates it", async (t) => {
  const page = await inCall(t, { stored: { "mvc.ptt": "1" } });
  const s = page.socket(), mute = page.el("mute");
  for (const target of [mute, page.el("hangup"), page.el("theme"), page.el("ptt")]) {
    assert.equal(page.document.fire("keydown", { key: " ", code: "Space", target }).defaultPrevented, false);
    assert.equal(page.document.fire("keyup", { key: " ", code: "Space", target }).defaultPrevented, false);
  }
  mute.fire("click"); // what the browser does with the Space it was left
  assert.deepEqual(s.texts, [{ type: "mute", on: true }]);
});

test("with push to talk on, Space on the push-to-talk switch toggles it off", async (t) => {
  const page = await inCall(t, { stored: { "mvc.ptt": "1" } });
  const s = page.socket(), ptt = page.el("ptt");
  assert.equal(ptt.checked, true);
  assert.equal(page.document.fire("keydown", { key: " ", code: "Space", target: ptt }).defaultPrevented, false);
  assert.equal(page.document.fire("keyup", { key: " ", code: "Space", target: ptt }).defaultPrevented, false);
  ptt.checked = false; // the browser toggles the focused checkbox
  ptt.fire("change");
  assert.equal(page.el("talk").hidden, true);
  assert.equal(page.storage.get("mvc.ptt"), "0");
  assert.ok(!s.texts.some((m) => m.type === "talk" && m.down));
  page.document.fire("keydown", { key: " ", code: "Space", target: page.document.body });
  assert.ok(!s.texts.some((m) => m.type === "talk" && m.down)); // push to talk is off now
});

test("a Space turn ends at its keyup even when the focus moved meanwhile", async (t) => {
  const page = await inCall(t, { stored: { "mvc.ptt": "1" } });
  const s = page.socket();
  page.document.fire("keydown", { key: " ", code: "Space", target: page.document.body });
  page.document.fire("keyup", { key: " ", code: "Space", target: page.el("mute") });
  assert.deepEqual(s.texts, [{ type: "talk", down: true }, { type: "talk", down: false }]);
});

test("with push to talk on, the microphone goes out only while held; silence otherwise", async (t) => {
  const page = await inCall(t);
  const s = page.socket(), hold = page.el("talk"), first = () => s.frames.map((f) => new Int16Array(f)[0]);
  page.el("ptt").checked = true;
  page.el("ptt").fire("change");
  micBlock(page, 960, 0.5);
  hold.fire("pointerdown", { isPrimary: true, button: 0, pointerId: 1 });
  micBlock(page, 960, 0.5);
  hold.fire("pointerup");
  micBlock(page, 960, 0.5);
  assert.deepEqual(first(), [0, 16384, 0]);
  assert.deepEqual(s.texts, [{ type: "talk", down: true }, { type: "talk", down: false }]);
  page.el("ptt").checked = false;
  page.el("ptt").fire("change");
  micBlock(page, 960, 0.5);
  assert.deepEqual(first(), [0, 16384, 0, 16384]);
  assert.equal(hold.hidden, true);
});

test("Interrupt sends interrupt", async (t) => {
  const page = await inCall(t);
  page.el("interrupt").fire("click");
  assert.deepEqual(page.socket().texts, [{ type: "interrupt" }]);
});

test("no audio mode control and no mode message", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.duplex": "full", "mvc.ptt": "1" } });
  const s = page.join();
  assert.equal(s.texts.some((m) => m.type === "mode"), false);
  assert.doesNotMatch(readFileSync(new URL("../server/src/mvc_server/page/index.html", import.meta.url), "utf8"), /name="duplex"/);
  assert.equal(page.el("ptt").checked, true);
});

test("text is paced: a burst of 20, then 10 a second", async (t) => {
  const page = await inCall(t);
  const s = page.socket();
  for (let i = 0; i < 30; i++) page.el("mute").fire("click");
  assert.equal(s.texts.length, 19); // "answer" took one of the 20 in inCall
  page.clock.advance(1000);
  assert.equal(s.texts.length, 29);
  page.clock.advance(1000);
  assert.equal(s.texts.length, 30);
  assert.deepEqual(s.texts.at(-1), { type: "mute", on: false });
});

test("no credential reaches localStorage, a log or a URL", async (t) => {
  const page = await inCall(t);
  page.socket().drop();
  page.clock.advance(1000);
  page.join(R2);
  page.el("hangup").fire("click");
  assert.deepEqual(page.logged, []);
  const stored = [...page.storage.values()].join(" ");
  for (const secret of [TICKET, R1, R2]) assert.ok(!stored.includes(secret));
  assert.ok(page.replaced.every((url) => !url.includes(TICKET)));
  assert.ok(page.sockets.every((s) => !s.url.includes(TICKET) && !s.url.includes(R1) && !s.url.includes(R2)));
});

// --- theme ------------------------------------------------------------------------------------------------------------------

test("the theme follows the system until toggled; the toggle is remembered", async (t) => {
  const page = await openPage(t, undefined, { prefersDark: true });
  const root = page.document.documentElement;
  assert.equal(root.getAttribute("data-theme"), null); // the stylesheet follows the system
  assert.equal(page.el("theme").getAttribute("aria-label"), "Switch to light theme");
  page.el("theme").fire("click");
  assert.equal(root.getAttribute("data-theme"), "light");
  assert.equal(page.storage.get("mvc.theme"), "light");
  assert.equal(page.el("theme").getAttribute("aria-label"), "Switch to dark theme");
  const next = await openPage(t, undefined, { prefersDark: true, stored: { "mvc.theme": "light" } });
  assert.equal(next.document.documentElement.getAttribute("data-theme"), "light");
});

// --- the pop-up window closes itself --------------------------------------------------------------------------------------

const POPUP = { search: "?popup" };

test("a pop-up closes 3 s after the agent hangs up", async (t) => {
  const page = await inCall(t, POPUP);
  page.socket().say({ type: "state", state: "ended", reason: "hangup" });
  assert.equal(page.visibleText("line"), "The agent ended the call");
  page.clock.advance(2999);
  assert.equal(page.closed, 0);
  page.clock.advance(1);
  assert.equal(page.closed, 1);
});

test("a pop-up closes 3 s after the user hangs up", async (t) => {
  const page = await inCall(t, POPUP);
  page.el("hangup").fire("click");
  page.clock.advance(2999);
  assert.equal(page.closed, 0);
  page.clock.advance(1);
  assert.equal(page.closed, 1);
});

test("a pop-up closes 3 s after Decline while ringing", async (t) => {
  const page = await openPage(t, undefined, POPUP);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  page.el("decline").fire("click");
  page.clock.advance(2999);
  assert.equal(page.closed, 0);
  page.clock.advance(1);
  assert.equal(page.closed, 1);
});

test("a pop-up closes after a missed call", async (t) => {
  const page = await openPage(t, undefined, POPUP);
  const s = page.join();
  s.say({ type: "state", state: "ringing" });
  s.say({ type: "state", state: "ended", reason: "ring_timeout" });
  page.clock.advance(3000);
  assert.equal(page.closed, 1);
});

test("a pop-up stays open after a refusal", async (t) => {
  for (const code of ["taken_over", "bad_secret"]) {
    const page = await openPage(t, undefined, POPUP);
    const s = page.join();
    s.say({ type: "state", state: "ringing" });
    s.say({ type: "error", code });
    page.clock.advance(10_000);
    assert.equal(page.closed, 0, code);
  }
});

test("a pop-up stays open after a server end with reason error", async (t) => {
  const page = await inCall(t, POPUP);
  page.socket().say({ type: "state", state: "ended", reason: "error" });
  page.clock.advance(10_000);
  assert.equal(page.closed, 0);
});

test("a pop-up stays open after already_answered, and after closed once the call was joined", async (t) => {
  const first = await openPage(t, undefined, POPUP);
  const s = first.join();
  s.say({ type: "state", state: "ringing" });
  s.say({ type: "error", code: "already_answered" });
  first.clock.advance(10_000);
  assert.equal(first.closed, 0);
  const second = await inCall(t, POPUP);
  second.socket().say({ type: "error", code: "closed" });
  assert.equal(second.visibleText("line"), "The call has ended");
  second.clock.advance(10_000);
  assert.equal(second.closed, 0);
});

test("a pop-up stays open when a dropped call gives up", async (t) => {
  const page = await inCall(t, POPUP);
  page.socket().drop();
  page.clock.advance(75_000 + 10_000);
  assert.equal(page.el("call").getAttribute("data-phase"), "ended");
  assert.equal(page.closed, 0);
});

test("a pop-up stays open after Escape", async (t) => {
  const page = await inCall(t, POPUP);
  page.socket().say({ type: "state", state: "agent_paused" });
  page.clock.advance(10_000);
  assert.equal(page.closed, 0);
});

test("a tab without the marker never closes", async (t) => {
  const page = await inCall(t, { search: "" });
  page.socket().say({ type: "state", state: "ended", reason: "hangup" });
  page.clock.advance(10_000);
  assert.equal(page.closed, 0);
});

test("a reload of a pop-up keeps the marker", async (t) => {
  const page = await inCall(t, POPUP);
  assert.ok(page.replaced.length > 0 && page.replaced.every((url) => url === "/call/?popup"));
});

// --- moving a call ------------------------------------------------------------------------------------------------------

const MOVE_TICKET = "m".repeat(43);
const MOVE_HASH = `#move.${ID}.${MOVE_TICKET}`;

/** A page that holds an answered call that can move; its socket's sent messages are cleared. */
async function holding(t, extra = {}, options) {
  const page = await openPage(t, undefined, options);
  const s = page.join(R1, { can_move: true, ...extra });
  s.say({ type: "state", state: "ringing" });
  await page.answer();
  s.say({ type: "state", state: "listening" });
  s.say({ type: "line", role: "holder", peer: false });
  s.sent.length = 0;
  return page;
}

const QR_ROWS = ["1010", "0101", "1010", "0101"];

test("a move link connects and asks for the microphone only after a tap, then sends the move hello", async (t) => {
  const page = await openPage(t, MOVE_HASH);
  assert.equal(page.sockets.length, 0);
  assert.equal(page.media.length, 0);
  assert.equal(page.visibleText("take"), "Take this call");
  page.el("take").fire("click");
  await page.flush();
  assert.deepEqual(page.media, [MIC]);
  assert.equal(page.sockets.length, 1);
  assert.equal(page.contexts.length, 1); // the audio context starts inside the tap too
  page.socket().open();
  assert.deepEqual(page.socket().texts, [{ type: "move", ticket: MOVE_TICKET }]);
  page.socket().say({ type: "joined", resume: R1, caller: "refactor session", voices: [], can_move: true });
  assert.deepEqual(page.replaced, ["/call/"]); // the ticket leaves the address once taken
  page.socket().say({ type: "state", state: "listening" });
  page.socket().say({ type: "line", role: "holder", peer: true });
  assert.equal(page.visibleText("take"), null);
  assert.equal(page.visibleText("moveback"), "Move back");
  assert.equal(page.el("controls").hidden, false);
});

test("a refused move ticket ends the page as a dead link", async (t) => {
  const page = await openPage(t, MOVE_HASH);
  page.el("take").fire("click");
  await page.flush();
  page.socket().open();
  page.socket().say({ type: "error", code: "spent" });
  assert.equal(page.visibleText("line"), INVALID);
  assert.equal(page.visibleText("take"), null);
});

test("Move to phone is shown only when the call can move and this page holds it", async (t) => {
  const no = await holding(t, { can_move: false });
  assert.equal(no.visibleText("moveto"), null);

  const page = await holding(t);
  assert.equal(page.visibleText("moveto"), "Move to phone");
  page.socket().say({ type: "line", role: "waiting", peer: true });
  assert.equal(page.visibleText("moveto"), null);
  page.socket().say({ type: "line", role: "holder", peer: true });
  assert.equal(page.visibleText("moveto"), "Move to phone");
});

test("Move to phone asks for a ticket and the answer is drawn on a canvas with a quiet zone", async (t) => {
  const page = await holding(t);
  assert.equal(page.visibleText("movepanel"), null);
  page.el("moveto").fire("click");
  assert.deepEqual(page.socket().texts, [{ type: "move_ticket" }]);
  page.socket().say({ type: "move_ticket", url: "https://192.168.1.50/call/#move.x.y", qr: QR_ROWS, expires_s: 60 });
  assert.equal(page.el("movepanel").hidden, false);
  assert.equal(page.visibleText("movehint"), "Scan with your phone to move the call. Works once, for 60 seconds.");
  const canvas = page.el("qr"), { rects } = canvas.getContext();
  assert.equal(canvas.width, canvas.height); // square
  const whole = rects[0];
  assert.deepEqual([whole.fill, whole.x, whole.y, whole.w, whole.h], ["#fff", 0, 0, canvas.width, canvas.height]);
  const dark = rects.slice(1);
  assert.equal(dark.length, 8);
  assert.ok(dark.every((r) => r.fill === "#000"));
  const scale = dark[0].w;
  assert.equal(canvas.width, (4 + 8) * scale);
  assert.ok(dark.every((r) => r.x >= 4 * scale && r.y >= 4 * scale && r.x < 8 * scale && r.y < 8 * scale));
  assert.ok(!page.logged.some((l) => JSON.stringify(l).includes("192.168.1.50")));
});

test("the QR goes away after its 60 seconds and when the call changes hands", async (t) => {
  const page = await holding(t);
  page.el("moveto").fire("click");
  page.socket().say({ type: "move_ticket", url: "u", qr: QR_ROWS, expires_s: 60 });
  page.clock.advance(59_000);
  assert.equal(page.el("movepanel").hidden, false);
  page.clock.advance(1500);
  assert.equal(page.el("movepanel").hidden, true);
  page.el("moveto").fire("click");
  page.socket().say({ type: "move_ticket", url: "u", qr: QR_ROWS, expires_s: 60 });
  page.socket().say({ type: "line", role: "waiting", peer: true });
  assert.equal(page.el("movepanel").hidden, true);
});

test("a broken move_ticket draws nothing, and move_unavailable says so", async (t) => {
  const page = await holding(t);
  page.socket().say({ type: "move_ticket", url: "u", qr: ["10", "1"], expires_s: 60 });
  assert.equal(page.el("movepanel").hidden, true);
  page.socket().say({ type: "notice", code: "move_unavailable" });
  assert.equal(page.visibleText("notice"), "Moving a call is not set up on this server.");
});

test("waiting shows 'On your other device' and Take back, and lets the microphone and the playback go", async (t) => {
  const page = await holding(t);
  const s = page.socket();
  const track = page.tracks[0], play = page.play();
  s.say({ type: "line", role: "waiting", peer: true });
  assert.equal(page.visibleText("line"), "On your other device");
  assert.equal(page.visibleText("take"), "Take back");
  assert.equal(track.stopped, true);
  assert.deepEqual(play.posted.at(-1), { flush: true });
  assert.equal(page.mic().port.onmessage, null);
  assert.equal(page.visibleText("moveback"), null);
  assert.equal(page.el("mute").hidden, true);
  assert.equal(page.el("hangup").hidden, false); // hanging up on either page ends the call
  // nothing is sent for the microphone, and the agent's voice is not played
  const before = play.posted.length;
  s.say(new ArrayBuffer(960));
  assert.equal(play.posted.length, before);
  page.clock.advance(5000);
  assert.deepEqual(s.frames, []);
  // the call's own state goes on without replacing the words
  s.say({ type: "state", state: "agent_speaking" });
  assert.equal(page.visibleText("line"), "On your other device");
});

test("Take back sends take, asks for the microphone in the tap, and the holder line brings the call back", async (t) => {
  const page = await holding(t);
  const s = page.socket();
  s.say({ type: "line", role: "waiting", peer: true });
  const asked = page.media.length;
  page.el("take").fire("click");
  await page.flush();
  assert.deepEqual(s.texts, [{ type: "take" }]);
  assert.equal(page.media.length, asked + 1);
  s.say({ type: "line", role: "holder", peer: true });
  assert.equal(page.visibleText("take"), null);
  assert.equal(page.visibleText("line"), "Listening…");
  const mic = page.nodes.filter((n) => n.name === "mic").at(-1);
  assert.notEqual(mic.port.onmessage, null);
  s.sent.length = 0;
  mic.port.onmessage({ data: new Float32Array(960).fill(0.5) });
  assert.equal(s.frames.length, 1);
});

test("becoming holder by the other page's give needs no tap when the microphone comes without one", async (t) => {
  const page = await holding(t);
  const s = page.socket();
  s.say({ type: "line", role: "waiting", peer: true });
  const asked = page.media.length;
  s.say({ type: "line", role: "holder", peer: true });
  await page.flush();
  assert.equal(page.media.length, asked + 1);
  assert.equal(page.visibleText("take"), null);
  s.sent.length = 0;
  page.nodes.filter((n) => n.name === "mic").at(-1).port.onmessage({ data: new Float32Array(960).fill(0.5) });
  assert.equal(s.frames.length, 1);
});

test("a give the browser will not let the microphone follow shows a button, and sends nothing until it is tapped", async (t) => {
  const page = await holding(t);
  const s = page.socket();
  s.say({ type: "line", role: "waiting", peer: true });
  page.micMode = "refused";
  s.say({ type: "line", role: "holder", peer: true });
  await page.flush();
  assert.equal(page.visibleText("take"), "Tap to continue the call here");
  page.clock.advance(3000);
  // no microphone yet, so silence keeps the server from taking the page for gone while the user finds the button
  assert.ok(s.frames.length >= 3);
  assert.ok(s.frames.every((f) => new Uint8Array(f).every((b) => b === 0)));
  page.micMode = "ok";
  s.sent.length = 0;
  page.el("take").fire("click");
  await page.flush();
  assert.deepEqual(s.texts, []); // already the holder: no take
  assert.equal(page.visibleText("take"), null);
  page.nodes.filter((n) => n.name === "mic").at(-1).port.onmessage({ data: new Float32Array(960).fill(0.5) });
  assert.equal(s.frames.length, 1);
});

test("a holder whose microphone is still being allowed keeps the line alive with silence", async (t) => {
  const page = await openPage(t, MOVE_HASH, { mic: "manual" });
  page.el("take").fire("click");
  await page.flush();
  const s = page.socket();
  s.open();
  s.say({ type: "joined", resume: R1, caller: "c", voices: [], can_move: true });
  s.say({ type: "state", state: "listening" });
  s.say({ type: "line", role: "holder", peer: false });
  await page.flush();
  s.sent.length = 0;
  page.clock.advance(2500);
  assert.ok(s.frames.length >= 2);
  assert.ok(s.frames.every((f) => new Uint8Array(f).every((b) => b === 0)));
});

test("a holder with a waiting page shows Move back, which sends give", async (t) => {
  const page = await holding(t);
  assert.equal(page.visibleText("moveback"), null);
  page.socket().say({ type: "line", role: "holder", peer: true });
  assert.equal(page.visibleText("moveback"), "Move back");
  page.el("moveback").fire("click");
  assert.deepEqual(page.socket().texts, [{ type: "give" }]);
  page.socket().say({ type: "line", role: "holder", peer: false });
  assert.equal(page.visibleText("moveback"), null);
});

test("error moved says the call moved and ends the page", async (t) => {
  const page = await holding(t);
  page.socket().say({ type: "line", role: "waiting", peer: true });
  page.socket().say({ type: "error", code: "moved" });
  assert.equal(page.visibleText("line"), "This call moved to another device");
  assert.equal(page.el("call").getAttribute("data-phase"), "ended");
  assert.equal(page.visibleText("take"), null);
  page.socket().drop(4409);
  assert.equal(page.visibleText("line"), "This call moved to another device"); // the close after it changes nothing
  assert.equal(page.sockets.length, 1);
});

test("hang up on a waiting page ends the call", async (t) => {
  const page = await holding(t);
  page.socket().say({ type: "line", role: "waiting", peer: true });
  page.el("hangup").fire("click");
  assert.deepEqual(page.socket().texts, [{ type: "hangup" }]);
  assert.equal(page.visibleText("line"), "You ended the call");
});

// --- a call answered elsewhere keeps its choices ------------------------------------------------------------------------------

test("a page that joins a call answered elsewhere follows the call's choices, not its stored ones", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.speech.speed": "fast", "mvc.speech.pace": "short", "mvc.voice.en": "bm_george" } });
  const s = page.join(R1, { speech: { speed: "slow", pace: "long", listening: "fast" }, answered: true });
  assert.deepEqual(shown(page), ["slow", "long", "fast"]);
  assert.equal(page.voice("af_heart").radio.checked, true);
  assert.equal(speechMessages(s).length + s.texts.filter((m) => m.type === "voice").length, 0);
  assert.equal(page.storage.get("mvc.speech.speed"), "slow");
  assert.equal(page.storage.get("mvc.voice.en"), "af_heart");
});

test("a page that joins a call nobody answered yet applies its stored choices", async (t) => {
  const page = await openPage(t, undefined, { stored: { "mvc.speech.speed": "fast", "mvc.voice.en": "bm_george" } });
  const s = page.join(R1, { speech: CALL_SPEECH, answered: false });
  assert.deepEqual(speechMessages(s), [{ type: "speech", setting: "speed", value: "fast" }]);
  assert.deepEqual(s.texts.filter((m) => m.type === "voice"), [{ type: "voice", id: "bm_george" }]);
});

const takeBackVoices = (s, voice_by_language) => s.say({ type: "line", role: "holder", peer: false, speech: CALL_SPEECH, voice_by_language });

test("a page that takes the call back adopts the voice chosen elsewhere meanwhile", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "line", role: "waiting", peer: true });
  const before = s.texts.filter((m) => m.type === "voice").length;
  takeBackVoices(s, { en: "bm_george" });
  await page.flush();
  page.clock.advance(5000);
  assert.equal(s.texts.filter((m) => m.type === "voice").length, before);
  assert.equal(page.voice("bm_george").radio.checked, true);
  assert.equal(page.voice("af_heart").radio.checked, false);
  assert.equal(page.storage.get("mvc.voice.en"), "bm_george");
});

test("a voice clicked while waiting wins over the call's on take-back, once", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  s.say({ type: "line", role: "waiting", peer: true });
  const george = page.voice("bm_george").radio;
  george.checked = true;
  george.fire("change");
  page.clock.advance(5000);
  const before = s.texts.filter((m) => m.type === "voice").length;
  takeBackVoices(s, { en: "af_heart" });
  await page.flush();
  page.clock.advance(5000);
  assert.deepEqual(s.texts.filter((m) => m.type === "voice").slice(before), [{ type: "voice", id: "bm_george" }]);
  s.say({ type: "line", role: "waiting", peer: true });
  const again = s.texts.filter((m) => m.type === "voice").length;
  takeBackVoices(s, { en: "af_heart" });
  await page.flush();
  page.clock.advance(5000);
  assert.equal(s.texts.filter((m) => m.type === "voice").length, again); // the click was spent: the call's voice is followed
  assert.equal(page.voice("af_heart").radio.checked, true);
});

test("a click that the agent then overrode is not sent again on a resume", async (t) => {
  const page = await openPage(t);
  const s = page.join(R1, { speech: CALL_SPEECH });
  const radio = page.speech("speed", "slow");
  radio.checked = true;
  radio.fire("change");
  s.say({ type: "speech", setting: "speed", value: "fast" });
  page.socket().drop();
  const s2 = nextSocket(page);
  s2.open();
  s2.say({ type: "joined", resume: R2, caller: "c", voices: VOICES, voice_by_language: { en: "af_heart" },
           speech: { speed: "fast", pace: "normal", listening: "accurate" } });
  assert.equal(speechMessages(s2).length, 0);
  assert.deepEqual(shown(page), ["fast", "normal", "accurate"]);
});
