import test from "node:test";
import assert from "node:assert/strict";
import {
  CLOSE_MS, GIVE_UP_MS, RESUME_KEY, RESUME_WINDOW_MS, TEXT, TEXT_BURST, TEXT_PER_SECOND, TextPacer, callingText, endedText, forgetResume,
  isPopup, micConstraints, micFailureText, nextAttemptAt, noticeText, parseLink, qrPlan, readResume, refusalText, saveResume, socketScheme, stateText, transcriptLabel,
} from "../server/src/mvc_server/page/call-logic.js";

const id = "A".repeat(21) + "_", token = "b-".repeat(21) + "c"; // 22 and 43 base64url characters, as the server makes them

test("an open link gives the call id and the open ticket", () => {
  assert.deepEqual(parseLink(`#open.${id}.${token}`), { kind: "open", id, token });
});

test("a join link gives the call id and the join secret", () => {
  assert.deepEqual(parseLink(`#${id}.${token}`), { kind: "join", id, token });
});

test("the old .a flag and any other extra segment are no link", () => {
  for (const hash of [`#${id}.${token}.a`, `#open.${id}.${token}.a`, `#${id}.${token}.`, `#open.${id}.${token}.b`])
    assert.equal(parseLink(hash), null, hash);
});

test("a malformed fragment is no link", () => {
  for (const hash of ["", "#", `#${id}`, `#${id}.`, `#.${token}`, `${id}.${token}`, `#${id}.${token}x`, `#${id}x.${token}`,
    `#${id}.${token.slice(1)}`, `#${id}.${token.slice(1)}=`, `#${id}.${token.slice(1)}+`, `#${id}.${token}\n`,
    `#${id}.${token.slice(1)}%`, `#open.${id}`, `#open${id}.${token}`, `#Open.${id}.${token}`, `#join.${id}.${token}`,
    `open.${id}.${token}`, undefined, null, 7])
    assert.equal(parseLink(hash), null, JSON.stringify(hash));
});

test("the socket is ws: only for a page on a loopback host that came over http", () => {
  assert.equal(socketScheme("https:", "example.test"), "wss:");
  for (const host of ["example.test", "192.168.1.5", "localhost.example", "127.0.0.2", "[::2]"])
    assert.equal(socketScheme("http:", host), "wss:", host);
  for (const host of ["localhost", "127.0.0.1", "[::1]"]) {
    assert.equal(socketScheme("http:", host), "ws:", host);
    assert.equal(socketScheme("https:", host), "wss:", host);
  }
});

test("each server state has its line", () => {
  assert.deepEqual(
    ["ringing", "listening", "hearing", "transcribing", "agent_working", "agent_paused", "agent_speaking"].map(stateText),
    ["Ringing…", "Listening…", "Hearing you…", "Writing it down…", "Agent is working…",
      "The agent was stopped. Continue in the session.", "Agent is speaking…"]);
});

test("a state the page does not know has no line", () => {
  for (const s of ["", "active", "ended", "Ringing", "constructor", "__proto__", "toString", undefined, null, 1])
    assert.equal(stateText(s), null);
});

test("each end reason has its words", () => {
  assert.deepEqual(
    ["hangup", "agent_quiet", "agent_gone", "ring_timeout", "user_left", "declined", "max_duration", "error"].map(endedText),
    ["The agent ended the call", "The agent went quiet, so the call ended", "The agent's session closed", "Missed call",
      "You ended the call", "You ended the call", "The call reached its 30-minute limit", "The call failed"]);
});

test("an unknown end reason reads as a plain end", () => {
  for (const r of [undefined, null, "", "constructor", "something_new"]) assert.equal(endedText(r), TEXT.ended);
});

test("the server's notices have their words; any other code has none", () => {
  assert.equal(noticeText("stt_failed"), "Didn't catch that.");
  assert.equal(noticeText("not_understood"), "Didn't catch that.");
  assert.equal(noticeText("unknown_voice"), TEXT.voiceUnknown);
  assert.equal(noticeText("preview_busy"), TEXT.previewBusy);
  assert.equal(noticeText("tts_failed"), TEXT.speechFailed);
  for (const code of ["", "other", "constructor", "__proto__", undefined]) assert.equal(noticeText(code), null);
});

test("transcript lines are labelled by who spoke", () => {
  assert.equal(transcriptLabel("you"), "You");
  assert.equal(transcriptLabel("agent"), "Agent");
  for (const who of ["", "You", "user", "constructor", undefined]) assert.equal(transcriptLabel(who), null);
});

test("the ring names the caller", () => {
  assert.equal(callingText("refactor session"), "refactor session is calling");
});

test("taken_over and already_answered end the call wherever they come", () => {
  for (const joined of [false, true]) {
    assert.equal(refusalText("taken_over", joined), "This call was opened in another tab");
    assert.equal(refusalText("already_answered", joined), "This call was already answered in another tab");
  }
});

test("a refused credential: the link is no longer valid", () => {
  for (const joined of [false, true]) assert.equal(refusalText("bad_secret", joined), "This call link is no longer valid");
  for (const joined of [false, true]) assert.equal(refusalText("spent", joined), "This call link is no longer valid");
});

test("closed: on the first join the link is no longer valid; after a join the call has ended", () => {
  assert.equal(refusalText("closed", false), "This call link is no longer valid");
  assert.equal(refusalText("closed", true), TEXT.ended);
});

test("a busy server or a close without a message does not end the call", () => {
  for (const joined of [false, true])
    for (const code of ["busy", null, "something_new", "constructor"]) assert.equal(refusalText(code, joined), null, `${code} ${joined}`);
});

test("the page's other fixed texts", () => {
  assert.equal(TEXT.reconnecting, "Connection lost. Reconnecting…");
  assert.equal(TEXT.micAsking, "Allow the microphone to take the call.");
  assert.equal(TEXT.micRefused, "Microphone access was refused. Allow it in the browser settings, then click Try again.");
  assert.equal(TEXT.busy, "The call service is busy. Try again in a minute.");
  assert.ok(Object.isFrozen(TEXT));
});

/** An error as the browser throws it: a DOMException-like name, and a message that must never be shown. */
const named = (name, message = "secret-looking s3cr3t message") => Object.assign(new Error(message), { name });

test("a microphone refused by the person or the browser tells them how to allow it", () => {
  for (const name of ["NotAllowedError", "SecurityError"]) assert.equal(micFailureText(named(name)), TEXT.micRefused, name);
});

test("any other microphone failure names the error, and only its name", () => {
  for (const name of ["NotFoundError", "NotReadableError", "OverconstrainedError", "AbortError", "TypeError"]) {
    const text = micFailureText(named(name));
    assert.equal(text, `The microphone could not be started (${name}).`, name);
    assert.ok(!text.includes("s3cr3t"), name);
  }
});

test("an error without a well-formed name gets the plain text", () => {
  for (const error of [undefined, null, "NotFoundError", {}, { name: "" }, { name: 7 }, { name: "Not Found" },
    { name: "Error<script>" }, { name: "A".repeat(65) }, { name: "refactor (x)" }])
    assert.equal(micFailureText(error), TEXT.micFailed, JSON.stringify(error));
});

test("an audio set-up failure at Answer is never read as a refusal", () => {
  assert.equal(micFailureText(named("NotAllowedError"), false), "The microphone could not be started (NotAllowedError).");
  assert.equal(micFailureText(undefined, false), TEXT.micFailed);
});

/** The start times of the attempts after a drop at 0, each attempt failing `takes` ms after it started. */
function schedule(takes) {
  const starts = [];
  let now = 0, attempts = 0;
  for (let at; (at = nextAttemptAt(0, now, attempts)) !== null; attempts++) {
    starts.push(at);
    now = at + takes;
  }
  return starts;
}

test("a dropped call is retried after 1, 2, 4 and 8 s, then every 15 s, until 60 s have passed", () => {
  assert.equal(RESUME_WINDOW_MS, 60_000);
  assert.deepEqual(schedule(0), [1000, 3000, 7000, 15000, 30000, 45000, 60000]);
});

test("each wait counts from the end of the attempt before it, and no attempt starts after the window", () => {
  assert.deepEqual(schedule(10_000), [1000, 13000, 27000, 45000]);
});

test("the page gives up 75 s after a drop: the window and slack for an attempt under way", () => {
  assert.equal(GIVE_UP_MS, 75_000);
  assert.equal(nextAttemptAt(5000, 50_000, 4), 65_000);
  assert.equal(nextAttemptAt(5000, 60_000, 4), null);
});

test("text keeps to half of the server's rate: a burst of 20, then 10 a second", () => {
  assert.equal(TEXT_PER_SECOND, 10);
  assert.equal(TEXT_BURST, 20);
  const pacer = new TextPacer();
  for (let i = 0; i < 20; i++) assert.equal(pacer.take(0), 0);
  const wait = pacer.take(0);
  assert.ok(wait >= 100 && wait <= 101, `waits ${wait} ms`);
  assert.ok(pacer.take(50) > 0);
  assert.equal(pacer.take(wait), 0);
  assert.ok(pacer.take(wait) > 0);
});

test("however fast the page wants to send, the server's 20 a second with a burst of 40 is never passed", () => {
  let tokens = 40, at = 0, seed = 1, sent = 0;
  const pacer = new TextPacer(), wanted = [];
  for (let now = 0; now < 30_000; now += 7) {
    seed = (seed * 16807) % 2147483647;
    if (seed % 3 === 0) wanted.push(now);
    while (wanted.length && pacer.take(now) === 0) {
      wanted.shift();
      tokens = Math.min(40, tokens + (now - at) * 20 / 1000);
      at = now;
      assert.ok(tokens >= 1, `the server would refuse the message at ${now} ms`);
      tokens -= 1;
      sent++;
    }
  }
  assert.ok(sent > 250, `only ${sent} sent`);
});

/** A Storage-like map; `broken` throws on every call, as storage that the browser blocks does. */
function storage(entries = {}, broken = false) {
  const map = new Map(Object.entries(entries));
  const guard = () => { if (broken) throw new Error("blocked"); };
  return {
    map,
    getItem: (k) => { guard(); return map.get(k) ?? null; },
    setItem: (k, v) => { guard(); map.set(k, String(v)); },
    removeItem: (k) => { guard(); map.delete(k); },
  };
}

test("the resume secret is kept with its call id, read back, and forgotten", () => {
  const s = storage();
  saveResume(s, id, token);
  assert.deepEqual(JSON.parse(s.map.get(RESUME_KEY)), { id, secret: token });
  assert.deepEqual(readResume(s), { id, secret: token });
  forgetResume(s);
  assert.equal(readResume(s), null);
});

test("a stored resume of the wrong shape is none, and blocked storage is no failure", () => {
  for (const value of ["", "x", "null", "[]", JSON.stringify({ id, secret: "short" }), JSON.stringify({ id: "x", secret: token }),
    JSON.stringify({ id, secret: 7 })])
    assert.equal(readResume(storage({ [RESUME_KEY]: value })), null, value);
  const blocked = storage({}, true);
  saveResume(blocked, id, token);
  forgetResume(blocked);
  assert.equal(readResume(blocked), null);
  assert.equal(readResume(undefined), null);
});

test("the awaiting state and the agent_stopped end have words", () => {
  assert.equal(stateText("agent_stopped_awaiting"), "Stopped — say what to do instead");
  assert.equal(endedText("agent_stopped"), "The agent stopped the call");
});

test("the pop-up marker is a query key of its own", () => {
  assert.equal(isPopup("?popup"), true);
  assert.equal(isPopup("?x=1&popup"), true);
  assert.equal(isPopup(""), false);
  assert.equal(isPopup("?popups"), false);
  assert.equal(CLOSE_MS, 3000);
});

// --- moving a call ----------------------------------------------------------------------------------------------------------

test("a move link gives the call id and the move ticket", () => {
  assert.deepEqual(parseLink(`#move.${id}.${token}`), { kind: "move", id, token });
  for (const hash of [`#move.${id}`, `#move.${id}.${token}.a`, `#Move.${id}.${token}`, `#move.${id}.${token.slice(1)}`])
    assert.equal(parseLink(hash), null, hash);
});

test("the moving texts are the ones the design names", () => {
  assert.equal(TEXT.moveToPhone, "Move to phone");
  assert.equal(TEXT.onOtherDevice, "On your other device");
  assert.equal(TEXT.takeBack, "Take back");
  assert.equal(TEXT.moveBack, "Move back");
  assert.equal(TEXT.moved, "This call moved to another device");
  assert.equal(TEXT.scanToMove, "Scan with your phone to move the call. Works once, for 60 seconds.");
});

test("moved ends the call at any stage, and a spent ticket reads as a dead link", () => {
  for (const joined of [false, true]) {
    assert.equal(refusalText("moved", joined), TEXT.moved);
    assert.equal(refusalText("spent", joined), TEXT.unavailable);
  }
});

test("move_unavailable has words", () => {
  assert.equal(noticeText("move_unavailable"), TEXT.moveUnavailable);
});

test("qrPlan puts the rows in a square with a quiet zone of 4 modules, in whole pixels", () => {
  const plan = qrPlan(["101", "010", "101"], 110);
  assert.equal(plan.modules, 11); // 3 + 2 * 4
  assert.equal(plan.scale, 10);
  assert.equal(plan.side, 110);
  assert.deepEqual(plan.dark, [[4, 4], [6, 4], [5, 5], [4, 6], [6, 6]]);
  assert.ok(plan.dark.every(([x, y]) => x >= 4 && y >= 4 && x < 7 && y < 7)); // nothing in the quiet zone
});

test("qrPlan never scales below one pixel and refuses rows that are not a square of 0 and 1", () => {
  assert.equal(qrPlan(["1".repeat(300)].concat(Array(299).fill("0".repeat(300))), 100).scale, 1);
  for (const rows of [[], "101", ["10", "1"], ["10", "1x"], ["10", 11], null, undefined, [["1", "0"], ["0", "1"]]])
    assert.equal(qrPlan(rows, 100), null, JSON.stringify(rows));
});

test("the microphone is asked for with echo cancellation, unless the query says noaec", () => {
  const on = { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } };
  assert.deepEqual(micConstraints(""), on);
  assert.deepEqual(micConstraints("?popup"), on);
  assert.deepEqual(micConstraints("?noaec"), { audio: { ...on.audio, echoCancellation: false } });
  assert.deepEqual(micConstraints("?popup&noaec"), { audio: { ...on.audio, echoCancellation: false } });
});
