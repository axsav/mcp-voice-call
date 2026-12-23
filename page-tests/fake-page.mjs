// A fake browser for call.js under node --test: elements parsed from the real index.html, a socket the test drives, fake
// audio nodes, a wake lock, both storages and a clock the test advances. Each page loads its own copy of call.js.
import { readFileSync } from "node:fs";

const pageDir = new URL("../server/src/mvc_server/page/", import.meta.url);
const html = readFileSync(new URL("index.html", pageDir), "utf8");
let loads = 0;
const GLOBALS = ["window", "document", "navigator", "location", "history", "localStorage", "sessionStorage", "matchMedia",
  "WebSocket", "AudioContext", "AudioWorkletNode", "performance", "setTimeout", "clearTimeout", "setInterval", "clearInterval"];
const LEVELS = ["log", "info", "warn", "error", "debug", "trace"];
// The real ones, saved once: every page puts them back, in whatever order the pages close.
const ORIGINAL = GLOBALS.map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)]);
const ORIGINAL_CONSOLE = Object.fromEntries(LEVELS.map((level) => [level, console[level]]));

export const ID = "A".repeat(21) + "_", SECRET = "s".repeat(43), TICKET = "t".repeat(43); // the shapes the server makes
export const R1 = "1".repeat(43), R2 = "2".repeat(43);
export const VOICES = [
  { id: "af_heart", name: "Heart", language: "en", accent: "American", gender: "female" },
  { id: "bm_george", name: "George", language: "en", accent: "British", gender: "male" },
];
export const ITALIAN = [
  { id: "if_sara", name: "Sara", language: "it", gender: "female" },
  { id: "im_nicola", name: "Nicola", language: "it", gender: "male" },
];

/** An error like a DOMException's: its name says what failed; its message is the browser's and is never shown. */
function named(name) {
  return Object.assign(new Error(`fake ${name} message`), { name });
}

class Clock {
  now = 1000;
  timers = new Map();
  next = 1;
  set = (fn, ms, every) => {
    const id = this.next++;
    this.timers.set(id, { at: this.now + Math.max(0, ms || 0), fn, every });
    return id;
  };
  clear = (id) => { this.timers.delete(id); };
  /** Runs every timer due within `ms`, each at its own time, in order. */
  advance(ms) {
    const end = this.now + ms;
    for (;;) {
      let due = null;
      for (const [id, t] of this.timers) if (t.at <= end && (due === null || t.at < due[1].at)) due = [id, t];
      if (due === null) break;
      const [id, t] = due;
      this.now = t.at;
      if (t.every) t.at += t.every;
      else this.timers.delete(id);
      t.fn();
    }
    this.now = end;
  }
}

class Listeners {
  listeners = {};
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  /** Fires `type` here; returns the event, so a test can see whether its default was prevented. */
  fire(type, init = {}) {
    const event = { type, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...init };
    for (const fn of this.listeners[type] ?? []) fn(event);
    return event;
  }
}

export class Element extends Listeners {
  constructor(tag, attrs = {}, text = "") {
    super();
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.hidden = "hidden" in attrs;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.type = attrs.type ?? "";
    this.name = attrs.name ?? "";
    this.value = attrs.value ?? "";
    this.textContent = text;
    this.children = [];
    this.parts = [];
    this.parent = null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...nodes) {
    for (const n of nodes) {
      this.parts.push(n);
      if (n instanceof Element) {
        n.parent = this;
        this.children.push(n);
      }
    }
  }
  replaceChildren(...nodes) {
    for (const c of this.children) c.parent = null;
    this.children = [];
    this.parts = [];
    this.append(...nodes);
  }
  remove() {
    if (this.parent === null) return;
    this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent.parts = this.parent.parts.filter((c) => c !== this);
    this.parent = null;
  }
  get firstElementChild() { return this.children[0] ?? null; }
  get text() { return this.parts.length ? this.parts.map((p) => (p instanceof Element ? p.text : String(p))).join("") : this.textContent; }
  /** This element and every element below it, depth first. */
  *all() {
    yield this;
    for (const c of this.children) yield* c.all();
  }
  setPointerCapture() {}
  /** A canvas's 2d context: it records the rectangles filled, with the fill style each had. */
  getContext() {
    return (this.context ??= {
      fillStyle: "", rects: [],
      fillRect(x, y, w, h) { this.rects.push({ fill: this.fillStyle, x, y, w, h }); },
    });
  }
}

export class FakeSocket {
  constructor(url, page) {
    this.url = url;
    this.sent = [];
    this.closedWith = null;
    this.bufferedAmount = 0;
    page.sockets.push(this);
  }
  send(data) { this.sent.push(data); }
  close(code) { this.closedWith = code ?? 1005; }
  // the test's side
  open() { this.onopen?.(); }
  say(message) { this.onmessage?.({ data: typeof message === "string" || message instanceof ArrayBuffer ? message : JSON.stringify(message) }); }
  drop(code = 1006) { this.onclose?.({ code }); }
  get texts() { return this.sent.filter((d) => typeof d === "string").map((d) => JSON.parse(d)); }
  get frames() { return this.sent.filter((d) => d instanceof ArrayBuffer); }
}

/** A Storage over a Map the test can read and share between page loads (a reload keeps sessionStorage). */
function fakeStorage(map) {
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

/**
 * Loads a fresh copy of call.js on a fake page whose address ends in `hash`, and lets its first microtasks run (the page
 * connects and asks for the microphone as it opens). Options: mic = "ok" | "refused" (NotAllowedError) | "missing"
 * (NotFoundError) | "manual" (granted when the test calls page.grantMic(), refused with a name by page.denyMic(name)) | any
 * other error name, which getUserMedia rejects with; it is the answer to every getUserMedia until the test sets page.micMode.
 * audio = "ok" | "manual" (the first worklet loads when the test calls page.grantAudio()) | an error name the first worklet
 * fails with; page.audioMode likewise. lock = "ok" | "manual" (the wake lock is granted when the test calls page.grantLock()).
 * stored = {key: value} in localStorage; session = a Map that is sessionStorage (pass the one of an earlier page to reload
 * it). sampleRate of the context; protocol and host of the page's address; prefersDark = the system's colour scheme;
 * audioState "suspended" = autoplay blocked: the context starts suspended and resume() leaves it so until a tap.
 * Open one page at a time: call.js reaches its clock and its globals when it runs.
 */
export async function openPage(t, hash = `#open.${ID}.${TICKET}`,
  { mic = "ok", audio = "ok", lock: lockMode = "ok", stored = {}, session = new Map(), sampleRate = 48000, protocol = "http:",
    host = "127.0.0.1:8765", prefersDark = false, audioState = "running", search = "" } = {}) {
  const page = {
    clock: new Clock(), closed: 0, micMode: mic, audioMode: audio, audioState, sockets: [], replaced: [], logged: [],
    storage: new Map(Object.entries(stored)), session, tracks: [], contexts: [], nodes: [], locks: [], media: [],
  };
  const byId = new Map();
  for (const m of html.matchAll(/<(\w+) ([^>]*)>([^<]*)/g)) {
    const attrs = Object.fromEntries([...m[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map((a) => [a[1], a[2] ?? ""]));
    const el = new Element(m[1], attrs, m[3].trim());
    if (attrs.id) byId.set(attrs.id, el);
  }
  page.el = (id) => byId.get(id);

  const root = new Element("html", { lang: "en" });
  const document = new Listeners();
  Object.assign(document, {
    visibilityState: "visible", title: "Call", documentElement: root, body: new Element("body"),
    getElementById: (id) => byId.get(id) ?? null,
    createElement: (tag) => new Element(tag),
    querySelectorAll: () => [],
  });
  class Context {
    constructor() {
      this.sampleRate = sampleRate;
      this.state = page.audioState;
      this.modules = [];
      this.destination = {};
      this.audioWorklet = {
        addModule: async (url) => {
          if (this.modules.length === 0) {
            if (page.audioMode === "manual") await new Promise((resolve) => { page.grantAudio = resolve; });
            else if (page.audioMode !== "ok") throw named(page.audioMode);
          }
          this.modules.push(String(url));
        },
      };
      page.contexts.push(this);
    }
    createMediaStreamSource() { return { connect() {} }; }
    resume() { if (page.audioState === "running" && this.state !== "closed") this.state = "running"; return Promise.resolve(); }
    close() { this.state = "closed"; return Promise.resolve(); }
  }
  class Node {
    constructor(context, name, options) {
      this.name = name;
      this.options = options;
      this.posted = [];
      this.port = { postMessage: (m) => this.posted.push(m), onmessage: null };
      page.nodes.push(this);
    }
    connect() {}
  }
  const navigator = {
    mediaDevices: {
      getUserMedia: async (constraints) => {
        page.media.push(constraints);
        if (page.micMode === "refused") throw named("NotAllowedError");
        if (page.micMode === "missing") throw named("NotFoundError");
        if (page.micMode === "manual") {
          await new Promise((resolve, reject) => {
            page.grantMic = resolve;
            page.denyMic = (name) => reject(named(name));
          });
        } else if (page.micMode !== "ok") throw named(page.micMode);
        const track = { stopped: false, stop() { this.stopped = true; } };
        page.tracks.push(track);
        return { getTracks: () => [track] };
      },
    },
    wakeLock: {
      request: async () => {
        if (lockMode === "manual") await new Promise((resolve) => { page.grantLock = resolve; });
        const lock = { released: false, release: async () => { lock.released = true; }, addEventListener() {} };
        page.locks.push(lock);
        return lock;
      },
    },
  };
  const fakes = {
    window: Object.assign(new Listeners(), { close: () => { page.closed++; } }), document, navigator,
    location: { hash, pathname: "/call/", search, protocol, host, hostname: new URL(`${protocol}//${host}`).hostname },
    history: { replaceState: (state, title, url) => page.replaced.push(url) },
    localStorage: fakeStorage(page.storage), sessionStorage: fakeStorage(session),
    matchMedia: (q) => ({ matches: q === "(prefers-color-scheme: dark)" && prefersDark }),
    WebSocket: class extends FakeSocket { constructor(url) { super(url, page); } },
    AudioContext: Context, AudioWorkletNode: Node,
    performance: { now: () => page.clock.now },
    setTimeout: (fn, ms) => page.clock.set(fn, ms, 0), clearTimeout: page.clock.clear,
    setInterval: (fn, ms) => page.clock.set(fn, ms, ms), clearInterval: page.clock.clear,
  };
  page.window = fakes.window;
  page.document = document;
  for (const k of GLOBALS) Object.defineProperty(globalThis, k, { value: fakes[k], configurable: true, writable: true });
  for (const level of LEVELS) console[level] = (...args) => page.logged.push([level, ...args]);
  t.after(() => {
    for (const [k, d] of ORIGINAL) if (d) Object.defineProperty(globalThis, k, d); else delete globalThis[k];
    Object.assign(console, ORIGINAL_CONSOLE);
  });

  await import(new URL(`call.js?page=${++loads}`, pageDir));
  page.socket = () => page.sockets.at(-1);
  page.flush = () => new Promise((resolve) => setImmediate(resolve));
  await page.flush();
  page.visibleText = (id) => (page.el(id).hidden ? null : page.el(id).text);
  page.lines = () => page.el("transcript").children.map((li) => li.children.map((c) => c.text).join(" "));
  page.mic = () => page.nodes.find((n) => n.name === "mic");
  page.play = () => page.nodes.find((n) => n.name === "play");
  /** The voice chooser's radio and Preview button for `id`. */
  page.voice = (id) => {
    const all = [...page.el("voices").all()];
    return { radio: all.find((e) => e.type === "radio" && e.value === id), preview: all.find((e) => e.getAttribute("data-preview") === id) };
  };
  /** The Speech panel's radio for `setting` = `value`. */
  page.speech = (setting, value) => [...page.el("speech").all()].find((e) => e.type === "radio" && e.name === `speech-${setting}` && e.value === value);
  /** Opens the newest socket and answers its first message with joined. */
  page.join = (resume = R1, extra = {}) => {
    const s = page.socket();
    s.open();
    s.say({ type: "joined", resume, caller: "refactor session", reason: "Tests pass; one design question", voices: VOICES,
      voice_by_language: { en: "af_heart" }, ...extra });
    return s;
  };
  /** Clicks Answer and lets the audio set-up finish. */
  page.answer = async () => {
    page.el("answer").fire("click");
    await page.flush();
  };
  return page;
}
