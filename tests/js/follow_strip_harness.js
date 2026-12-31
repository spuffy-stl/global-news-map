// SMA-1103: boots the real app/static/app.js against a minimal stub DOM
// with a seeded gnm_follows entry and prints what the follow strip did.
// Driven by tests/test_follow_strip_dom.py (skipped when node is missing).
//
// Usage: node follow_strip_harness.js <app.js> <scenario JSON>
//   scenario: {path, initialCountry, follows, headlines: {ADMIN: [items]}}
// Prints one JSON line: {hidden, html, events, fetches, errors}.
"use strict";
const fs = require("fs");
const vm = require("vm");

const [appPath, scenarioJson] = process.argv.slice(2);
const sc = JSON.parse(scenarioJson);

function classList() {
  const set = new Set();
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    contains: (c) => set.has(c),
    toggle: (c, on) => {
      const want = on === undefined ? !set.has(c) : !!on;
      if (want) set.add(c); else set.delete(c);
      return want;
    },
    _set: set,
  };
}

const elements = {};
function element(id) {
  if (!elements[id]) {
    const el = {
      id, innerHTML: "", textContent: "", value: "", style: {}, dataset: {},
      classList: classList(),
      setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
      addEventListener() {}, removeEventListener() {},
      querySelector() { return null; }, querySelectorAll() { return []; },
      insertAdjacentHTML(_pos, h) { this.innerHTML += h; },
      appendChild() {}, contains() { return false; }, focus() {}, blur() {},
      scrollIntoView() {}, closest() { return null; },
      getBoundingClientRect() { return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }; },
    };
    // The shell ships the follow strip hidden (index.html).
    if (id === "followStrip" || id === "followBtn" || id === "followPrompt") el.classList.add("hidden");
    elements[id] = el;
  }
  return elements[id];
}

// d3: every call/property is a chainable no-op.
function chain() {
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(_t, prop) {
      if (prop === Symbol.toPrimitive) return () => 0;
      if (prop === "then") return undefined;
      return proxy;
    },
    apply() { return proxy; },
  });
  return proxy;
}

function storage(seed) {
  const m = new Map(Object.entries(seed || {}));
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const events = [];
const fetches = [];
const errors = [];
function jsonResponse(body) {
  return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
}
function fakeFetch(url) {
  url = String(url);
  fetches.push(url);
  const m = url.match(/^\/api\/headlines\?country=([^&]+)/);
  if (m) return jsonResponse((sc.headlines || {})[decodeURIComponent(m[1])] || []);
  if (url.startsWith("/api/top-headlines")) return jsonResponse([]);
  // Hierarchy/geojson/status: never resolve, so the map boot chain stays
  // parked (the strip must not depend on it).
  return new Promise(() => {});
}

const location = { pathname: sc.path || "/", search: "", hash: "", href: "https://globalnewsmap.net" + (sc.path || "/"),
                   protocol: "https:", hostname: "globalnewsmap.net", origin: "https://globalnewsmap.net", reload() {} };
const document = {
  getElementById: element,
  querySelector() { return null; }, querySelectorAll() { return []; },
  addEventListener() {}, createElement: () => element("_tmp" + Math.random()),
  body: element("_body"), documentElement: element("_html"),
  hidden: false, visibilityState: "visible", cookie: "", referrer: "", title: "",
};
const window = {
  document, location, localStorage: storage({ gnm_follows: JSON.stringify(sc.follows || []) }),
  sessionStorage: storage(), innerWidth: 390, innerHeight: 844, scrollY: 0,
  addEventListener() {}, removeEventListener() {},
  history: { pushState() {}, replaceState() {}, state: null },
  matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
  requestAnimationFrame: (f) => setTimeout(f, 0),
  gtag: (_kind, name, params) => events.push({ name, params }),
  GNM_INITIAL_COUNTRY: sc.initialCountry || undefined,
  navigator: { sendBeacon: () => true, clipboard: {}, language: "en" },
};
window.window = window;
const context = vm.createContext({
  window, document, location, navigator: window.navigator, history: window.history,
  localStorage: window.localStorage, sessionStorage: window.sessionStorage,
  fetch: fakeFetch, d3: chain(), console: { log() {}, warn() {}, error: (e) => errors.push(String(e)) },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  requestAnimationFrame: window.requestAnimationFrame, URLSearchParams, encodeURIComponent,
  decodeURIComponent, JSON, Date, Math, Promise, Object, Array, String, Number, RegExp, Error,
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000", getRandomValues: (a) => a },
});

try {
  vm.runInContext(fs.readFileSync(appPath, "utf8"), context, { filename: "app.js" });
} catch (e) {
  errors.push("boot: " + (e && e.stack || e));
}

setTimeout(() => {
  const strip = elements.followStrip;
  process.stdout.write(JSON.stringify({
    hidden: strip ? strip.classList.contains("hidden") : null,
    html: strip ? strip.innerHTML : "",
    events, fetches, errors,
  }) + "\n");
  process.exit(0);
}, 100);
