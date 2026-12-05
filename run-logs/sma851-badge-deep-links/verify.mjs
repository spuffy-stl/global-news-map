// SMA-851 local verification over raw CDP (pattern from run-logs/sma898-measure).
// Usage: node verify.mjs <base-url>
import { spawn } from "node:child_process";
const BASE = process.argv[2] || "http://127.0.0.1:8851";
const BIN = process.env.HOME + "/.cache/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function browser() {
  const port = 9300 + Math.floor(Math.random() * 500);
  const proc = spawn(BIN, ["--headless", "--no-sandbox", "--disable-gpu", `--remote-debugging-port=${port}`,
    "--user-data-dir=/tmp/sma851-chrome-" + port, "about:blank"], { stdio: "ignore" });
  let wsUrl;
  for (let i = 0; i < 50 && !wsUrl; i++) {
    await sleep(200);
    try { const j = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json(); wsUrl = j.find((t) => t.type === "page")?.webSocketDebuggerUrl; } catch {}
  }
  const ws = new WebSocket(wsUrl);
  await new Promise((r) => ws.addEventListener("open", r));
  let id = 0; const pend = new Map();
  ws.addEventListener("message", (e) => { const m = JSON.parse(e.data); if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); } });
  const send = (method, params = {}) => new Promise((r) => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
  const ev = async (expr) => (await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;
  await send("Page.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
  // Record gtag events per page (reset on each document; the stamp is NOT re-seeded here).
  await send("Page.addScriptToEvaluateOnNewDocument", { source: "window.__ev=[];window.gtag=function(){window.__ev.push([].slice.call(arguments));};" });
  const go = async (path, wait = 4000) => { await send("Page.navigate", { url: BASE + path }); await sleep(wait); };
  return { ev, go, close: () => { ws.close(); proc.kill(); } };
}

const STATE = `(() => {
  const b = document.getElementById('freshBadge');
  return {
    path: location.pathname,
    title: (document.getElementById('panelTitle')||{}).textContent,
    cards: document.querySelectorAll('#stories article.story').length,
    newCards: document.querySelectorAll('#stories article.story.is-new').length,
    badgeVisible: !b.classList.contains('hidden'), badgeText: b.textContent, badgeTitle: b.getAttribute('title'),
    hookVisible: !document.getElementById('welcomeHook').classList.contains('hidden'),
    trendingLinks: document.querySelectorAll('#trendingStrip a').length,
    followStripVisible: !document.getElementById('followStrip').classList.contains('hidden'),
    stampAgeMin: Math.round((Date.now() - parseInt(localStorage.getItem('gnm_last_visit')||'0',10))/60000),
    returnFiredMarker: sessionStorage.getItem('gnm_return_fired') ? 'set' : null,
    events: (window.__ev||[]).filter(e => e[0]==='event').map(e => e[1] + (e[2] && Object.keys(e[2]).length ? ' ' + JSON.stringify(e[2]) : '')),
  };
})()`;
const seed = (hoursAgo, extra = "") => `(() => { localStorage.setItem('gnm_last_visit', String(Date.now() - ${hoursAgo}*3600000)); ${extra} return true; })()`;
const out = {};

// 1. Deep-link return on /country/poland (26h-old stamp, seeded once).
{
  const b = await browser();
  await b.go("/api/status", 500);
  await b.ev(seed(26));
  await b.go("/country/poland");
  out["1_deeplink_return_load"] = await b.ev(STATE);
  await b.ev(`document.getElementById('freshBadge').click()`);
  await sleep(300);
  out["1b_after_badge_click"] = await b.ev(`(() => { const s = ${STATE}; s.flashing = document.querySelectorAll('#stories article.flash-new').length; return s; })()`);
  // 2. Second full page load in the same tab: must not re-fire return_visit.
  await b.go("/");
  out["2_same_tab_world_load"] = await b.ev(STATE);
  await b.go("/country/poland");
  out["3_same_tab_country_reload"] = await b.ev(STATE);
  // 4. Triple-fire condition: the stored stamp is old again on the next load
  //    (what session 7d79db14 showed). The per-tab marker must still block it.
  await b.ev(seed(24));
  await b.go("/country/poland");
  out["4_same_tab_stale_stamp_reload"] = await b.ev(STATE);
  b.close();
}
// 5. World-view return (regression): badge + one return_visit; follow strip with a follow.
{
  const b = await browser();
  await b.go("/api/status", 500);
  await b.ev(seed(26, `localStorage.setItem('gnm_follows', JSON.stringify(['Poland']));`));
  await b.go("/");
  out["5_world_return"] = await b.ev(STATE);
  await b.ev(`document.getElementById('freshBadge').click()`);
  await sleep(300);
  out["5b_world_after_click"] = await b.ev(`(() => { const s = ${STATE}; s.flashing = document.querySelectorAll('#stories article.flash-new').length; return s; })()`);
  b.close();
}
// 6. Cold visitor (no stamp): hook shows, no badge, no return_visit.
{
  const b = await browser();
  await b.go("/");
  out["6_cold_world"] = await b.ev(STATE);
  b.close();
}
// 7. Deep-link return within 30 min (SMA-779 gate unchanged): no event, no badge.
{
  const b = await browser();
  await b.go("/api/status", 500);
  await b.ev(seed(0.2));
  await b.go("/country/poland");
  out["7_deeplink_recent_stamp"] = await b.ev(STATE);
  b.close();
}
// 8. Trending strip still tracks (regression).
{
  const b = await browser();
  await b.go("/", 6000);
  await b.ev(`document.querySelector('#trendingStrip a').click()`);
  await sleep(2500);
  out["8_trending_click"] = await b.ev(STATE);
  b.close();
}
console.log(JSON.stringify(out, null, 1));
