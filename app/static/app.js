/* Global News Map frontend.
 * Map rendering is fully self-contained: bundled D3 + bundled Natural Earth
 * GeoJSON. No external tile servers, no CDN calls at runtime.
 *
 * Hierarchy drill-down: continent > region > country.
 * - zoom < 2.2:  continent markers
 * - 2.2 - 4.5:   region markers
 * - zoom >= 4.5: country markers (only countries with stories)
 * Stories are attributed server-side from each country's local news sources
 * (see app/sources.yaml); the client does no keyword matching.
 */
(function () {
  "use strict";

  var W = 960, H = 500;
  var Z_REGION = 2.2, Z_COUNTRY = 4.5;
  var svg = d3.select("#map");
  var projection = d3.geoNaturalEarth1().fitExtent([[8, 8], [W - 8, H - 8]], { type: "Sphere" });
  var path = d3.geoPath(projection);

  var storiesEl = document.getElementById("stories");
  var panelTitle = document.getElementById("panelTitle");
  var panelMeta = document.getElementById("panelMeta");
  var updatedEl = document.getElementById("updated");
  var chipsEl = document.getElementById("chips");
  var panelClose = document.getElementById("panelClose");
  var zoomResetBtn = document.getElementById("zoomReset");
  var zoomTipEl = document.getElementById("zoomTip");
  var freshBadge = document.getElementById("freshBadge");

  // SMA-829: visitor-language UI. The server injects window.GNM_I18N
  // ({lang, strings}) only when translation is enabled; without it tr()
  // (tr) returns the English fallback literal and API URLs are unchanged, so
  // the flag-off page behaves exactly as before.
  var I18N = window.GNM_I18N || null;
  function tr(key, fallback, vars) {
    var s = (I18N && I18N.strings && I18N.strings[key]) || fallback;
    if (vars) {
      Object.keys(vars).forEach(function (k) { s = s.split("{" + k + "}").join(String(vars[k])); });
    }
    return s;
  }
  // Appended to headline/hierarchy API URLs so the server localizes them.
  var LANG_QS = I18N ? "&lang=" + encodeURIComponent(I18N.lang) : "";
  // Manual switcher: the choice persists in a preference cookie (a language
  // code, not an identifier); "Auto" clears it and falls back to the
  // browser language. Reload so server-rendered chrome follows.
  var langSelect = document.getElementById("langSelect");
  if (langSelect) {
    langSelect.addEventListener("change", function () {
      var v = langSelect.value;
      document.cookie = v
        ? "gnm_lang=" + encodeURIComponent(v) + "; path=/; max-age=31536000; SameSite=Lax"
        : "gnm_lang=; path=/; max-age=0; SameSite=Lax";
      window.location.reload();
    });
  }

  // Returning-visitor hook (SMA-381): show "N new since your last visit" on the
  // world view so repeat visitors see the daily crawl is producing fresh value.
  // SMA-497: measurability for the return hook. A returning visitor is anyone
  // with a recorded previous visit; on their first world view of the session
  // we fire return_visit {hours_away, new_count} so the hook's reach is
  // queryable in GA4, and a click on the badge fires return_badge_click.
  // lastVisitTs is also used for the NEW dots on story cards.
  var lastVisitTs = 0;
  var returnVisitFired = false;
  try { lastVisitTs = parseInt(window.localStorage.getItem("gnm_last_visit") || "0", 10) || 0; } catch (e) {}
  function isNewStory(s) {
    if (!lastVisitTs) return false;
    var t = Date.parse(s.published_at || s.fetched_at || "");
    return !!(t && t > lastVisitTs);
  }
  // SMA-524: a visit is recorded for every page view, not just the world view,
  // so deep-link landings (/country/<slug>, /region/<slug> — the AI-assistant
  // and organic-search traffic) count as visits for the return hook.
  function stampVisit() {
    try { window.localStorage.setItem("gnm_last_visit", String(Date.now())); } catch (e) { /* storage unavailable — skip silently */ }
  }
  // SMA-657: shared return-visit firing. Extracted from updateFreshBadge so
  // deep-link landings can fire return_visit too — previously only the world
  // view called updateFreshBadge, so a returning visitor landing on
  // /country/<slug> or /region/<slug> never fired the event, yet stampVisit()
  // still consumed their stamp (verified headless 2026-10-21: homepage
  // re-visit fires {hours_away, new_count}; /country/france with a 30h-old
  // stamp fired nothing and the stamp was overwritten).
  // SMA-851: a return already fired in this tab within the last 30 minutes.
  // Session 7d79db14 (Dec 4) fired return_visit three times in 44s across
  // three full page loads (/, /country/cambodia, /), each with the same
  // hours_away — the localStorage stamp written by the previous load was
  // not what the next load read. A per-tab sessionStorage marker (client
  // only, never sent) makes it one return_visit per return regardless.
  var RETURN_GAP_MS = 30 * 60 * 1000;
  function returnFiredThisTab() {
    try {
      var t = parseInt(window.sessionStorage.getItem("gnm_return_fired") || "0", 10) || 0;
      return Date.now() - t < RETURN_GAP_MS;
    } catch (e) { return false; }
  }
  // True when this page load counts as a return (same gates as the event).
  function isReturnLoad() {
    // SMA-779: stampVisit() runs on every page load, so a second full load
    // inside the same session (reload, second tab) sees a minutes-old stamp
    // and would fire return_visit for what GA still counts as the same,
    // new-user session — the return_visit=3 vs 0-returning-users mismatch.
    // Require a 30-minute gap (GA's session timeout) before a stamp counts
    // as a return, so return_visit aligns with GA's newVsReturning dimension.
    return !!lastVisitTs && !returnVisitFired &&
      Date.now() - lastVisitTs >= RETURN_GAP_MS && !returnFiredThisTab();
  }
  // SMA-851: the badge is phrased as an action (it scrolls to the new
  // stories) rather than a status line — it used to read as dismiss chrome.
  function showFreshBadge(n) {
    if (!(n > 0)) return;
    freshBadge.textContent = tr("fresh_badge", "See {n} new stories ↓", { n: n });
    var hint = tr("fresh_badge_hint", "{n} new since your last visit — show them", { n: n });
    freshBadge.title = hint;
    freshBadge.setAttribute("aria-label", hint);
    freshBadge.classList.remove("hidden");
  }
  function fireReturnVisit(items, showBadge) {
    if (!isReturnLoad()) return;
    returnVisitFired = true;
    try { window.sessionStorage.setItem("gnm_return_fired", String(Date.now())); } catch (e) {}
    var n = items ? items.filter(isNewStory).length : 0;
    trackEvent("return_visit", {
      hours_away: Math.round((Date.now() - lastVisitTs) / 3600000),
      new_count: n
    });
    // SMA-851: stamp as soon as the return is counted, on every path (the
    // boot-time stamp below only runs once the map geometry has loaded).
    stampVisit();
    if (showBadge) showFreshBadge(n);
  }
  function updateFreshBadge(items) {
    try {
      fireReturnVisit(items, true);
      stampVisit();
      // NOTE: lastVisitTs intentionally keeps the *previous* visit's timestamp
      // for the rest of this session, so NEW dots stay correct on drill-down
      // views; only the stored value moves forward.
    } catch (e) { /* storage unavailable (private mode) — skip silently */ }
  }
  freshBadge.addEventListener("click", function () {
    trackEvent("return_badge_click", {});
    freshBadge.classList.add("hidden");
    // SMA-587: a click must take the returning visitor to the new stories,
    // not just dismiss the badge. Scroll the first NEW story into view and
    // flash all of them so "new since your last visit" is findable at a glance.
    var newCards = storiesEl.querySelectorAll("article.story.is-new");
    if (newCards.length) {
      newCards[0].scrollIntoView({ behavior: "smooth", block: "center" });
      for (var i = 0; i < newCards.length; i++) {
        newCards[i].classList.add("flash-new");
        (function (el) { setTimeout(function () { el.classList.remove("flash-new"); }, 2600); })(newCards[i]);
      }
    } else {
      // SMA-851: the visitor moved to a view with no NEW cards before
      // clicking — land on the top of the current list instead of nothing.
      storiesEl.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });

  // SMA-835: server-rendered trending-countries strip (homepage only).
  // trending_click measures strip use; when the map is ready the view
  // switches in place (selectCountry also fires select_country), otherwise
  // — or on a modified/middle click — the real /country/<slug> link
  // navigates and the deep-link boot fires select_country there.
  var trendingStrip = document.getElementById("trendingStrip");
  if (trendingStrip) trendingStrip.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest("a[data-country]") : null;
    if (!a || !trendingStrip.contains(a)) return;
    var admin = a.getAttribute("data-country");
    trackEvent("trending_click", { country: admin, value: a.getAttribute("data-rank") || "" });
    if (e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!continents.length || !mapZoom || !findCountry(admin)) return;
    e.preventDefault();
    selectCountry(admin, true);
  });

  // SMA-1117: server-rendered World in 5 teaser (homepage only). Links
  // navigate normally (country page or /world-in-5); the event only
  // measures use — value is the headline rank, 0 for the heading link.
  var world5Teaser = document.getElementById("world5Teaser");
  if (world5Teaser) world5Teaser.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest("a[data-rank]") : null;
    if (!a || !world5Teaser.contains(a)) return;
    trackEvent("world5_teaser_click", { country: a.getAttribute("data-country") || "", value: a.getAttribute("data-rank") || "" });
  });

  // SMA-927: lightweight country follow. Country deep links engage at
  // ~90% while the homepage sits at ~12-23% (SMA-892), and the passive
  // return badge has never been clicked (SMA-851) — visitors bond with a
  // country, not the site. A Follow button on country views stores the
  // country in localStorage (no account, no email, no backend state); the
  // world view then shows a "You follow" strip with each followed country's
  // stories new since the previous visit (same lastVisitTs/isNewStory as
  // the NEW dots and the return badge). No follows (or cleared storage) =
  // the strip stays hidden and the homepage is unchanged.
  var followBtn = document.getElementById("followBtn");
  var followStrip = document.getElementById("followStrip");
  var FOLLOW_KEY = "gnm_follows";
  var FOLLOW_MAX = 12;
  var FOLLOW_COUNT_LIMIT = 50; // /api/headlines max; a full page shows as "50+"
  var followCounts = {};       // admin -> new-story count (this page load)
  var followCountsStarted = {};
  var followStripShownFired = false;
  function getFollows() {
    try {
      var v = JSON.parse(window.localStorage.getItem(FOLLOW_KEY) || "[]");
      return Array.isArray(v) ? v.filter(function (x) { return typeof x === "string" && x; }) : [];
    } catch (e) { return []; }
  }
  function setFollows(list) {
    try { window.localStorage.setItem(FOLLOW_KEY, JSON.stringify(list)); return true; } catch (e) { return false; }
  }
  function paintFollowBtn() {
    if (!followBtn) return;
    var admin = active.country;
    if (!admin) { followBtn.classList.add("hidden"); return; }
    var on = getFollows().indexOf(admin) !== -1;
    followBtn.textContent = on ? tr("following", "★ Following") : tr("follow", "☆ Follow");
    followBtn.setAttribute("aria-pressed", on ? "true" : "false");
    followBtn.title = on
      ? tr("unfollow_title", "Stop following {country}", { country: admin })
      : tr("follow_title", "Follow {country} — see its new stories on your next visit", { country: admin });
    followBtn.classList.toggle("on", on);
    followBtn.classList.remove("hidden");
  }
  function toggleFollow(via) {
    var admin = active.country;
    if (!admin) return;
    var list = getFollows();
    var i = list.indexOf(admin);
    var following = i === -1;
    if (following) list.unshift(admin);
    else list.splice(i, 1);
    if (!setFollows(list.slice(0, FOLLOW_MAX))) return; // storage unavailable — nothing to promise
    var f = findCountry(admin);
    var params = { country: admin, continent: f ? f.continent.slug : "" };
    if (via) params.via = via;
    trackEvent(following ? "follow_country" : "unfollow_country", params);
    paintFollowBtn();
    renderFollowStrip("follow"); // SMA-1103: the strip appears (or updates) right away
  }
  if (followBtn) followBtn.addEventListener("click", function () {
    hideFollowPrompt();
    toggleFollow();
  });

  // SMA-955: follow_country stayed 0 in 7d — the small header toggle was
  // never noticed. After a story click on a country view (the reader has
  // just shown interest in THAT country) offer the follow once, inline
  // above the story list. Never on landing, never on the world view, never
  // for an already-followed country, at most once per tab session (the
  // per-tab marker is set when shown, so dismissing ends it for the
  // session). The Follow action reuses toggleFollow -> follow_country,
  // tagged via="prompt" so the prompt's share is readable in GA.
  var followPrompt = document.getElementById("followPrompt");
  var followPromptText = document.getElementById("followPromptText");
  var followPromptYes = document.getElementById("followPromptYes");
  var followPromptNo = document.getElementById("followPromptNo");
  //
  // SMA-1049: the click-only trigger rarely fired (follow events still 0 in
  // 7d) — a story click opens a new tab, so many readers never came back to
  // see the prompt. It now also fires once the reader has *read* the
  // country list: scrolled it past the third story, or stayed on it for
  // FOLLOW_PROMPT_DWELL_MS with the tab visible. Frequency stays sane: at
  // most FOLLOW_PROMPT_SESSION_CAP distinct countries per tab session (the
  // per-tab list in FOLLOW_PROMPT_KEY), and "Not now" persists in
  // localStorage so the same country isn't offered again for
  // FOLLOW_PROMPT_COOLDOWN_MS. Mobile shows it as a bottom card (style.css)
  // so it is visible wherever the reader has scrolled.
  //
  // SMA-1075: 13 shown / 0 follows in 7d. On desktop the card sat inline
  // at the top of the panel, so the scroll trigger (past story 3) and a
  // click on a lower story revealed it off-screen; a story click opens the
  // publisher in a new tab, so the click trigger fired while the reader
  // was away; the 20s dwell trigger fired on idle tabs. Now: the card docks
  // to the bottom of the screen on every viewport (style.css); a story
  // click arms the prompt for when the reader comes BACK to this tab
  // (via="return"; via="click" if the tab never lost focus); the dwell
  // trigger is gone; the copy names the actual payoff (the homepage strip),
  // and a follow from the prompt confirms where to find it.
  //
  // SMA-1075 (Jan 2): 19 shown / 6 dismissed / 1 follow in 7d. The
  // per-session cap counted distinct countries, so a reader browsing many
  // countries was asked again on the next one. Now at most ONE prompt per
  // browser session, any country: the per-tab list plus a session cookie
  // (no max-age, so it ends with the browser session and covers new tabs).
  // The per-country "Not now" cooldown is unchanged. The copy now names the
  // strip's real home since SMA-1103: the top of every page.
  var FOLLOW_PROMPT_KEY = "gnm_follow_prompted";            // sessionStorage: JSON list of ADMIN names
  var FOLLOW_DISMISS_KEY = "gnm_follow_prompt_dismissed";   // localStorage: {ADMIN: dismissed-at ms}
  var FOLLOW_PROMPT_SESSION_CAP = 1;
  var FOLLOW_PROMPT_COOKIE = "gnm_follow_prompted";       // session cookie: "1" once a prompt was shown
  var FOLLOW_PROMPT_COOLDOWN_MS = 7 * 86400 * 1000;
  var FOLLOW_PROMPT_CLICK_WAIT_MS = 1500; // tab still focused this long after a click -> show now
  var FOLLOW_PROMPT_DONE_MS = 5000;       // follow confirmation stays this long
  var FOLLOW_PROMPT_MIN_READ_MS = 4000; // scroll only counts after this long on the list
  var FOLLOW_PROMPT_DEPTH = 3;          // stories scrolled past
  var followPromptSeen = [];  // in-memory copy if sessionStorage is unavailable
  var followPromptCountry = null;
  var followPromptVia = null;
  var followReturnCountry = null; // story clicked here; prompt waits for the reader's return
  var followDoneTimer = null;
  var followReadCountry = null;
  var followReadSince = 0;
  function followPromptSession() {
    var list = followPromptSeen.slice();
    try {
      var v = JSON.parse(window.sessionStorage.getItem(FOLLOW_PROMPT_KEY) || "[]");
      if (Array.isArray(v)) v.forEach(function (x) { if (list.indexOf(x) === -1) list.push(x); });
      else if (v) list.push(""); // SMA-955 marker ("1") — counts as one prompt
    } catch (e) {}
    return list;
  }
  function followPromptDismissed(admin) {
    try {
      var m = JSON.parse(window.localStorage.getItem(FOLLOW_DISMISS_KEY) || "{}");
      var at = m && typeof m === "object" ? Number(m[admin]) : 0;
      return !!at && Date.now() - at < FOLLOW_PROMPT_COOLDOWN_MS;
    } catch (e) { return false; }
  }
  function rememberFollowDismiss(admin) {
    try {
      var m = JSON.parse(window.localStorage.getItem(FOLLOW_DISMISS_KEY) || "{}");
      if (!m || typeof m !== "object" || Array.isArray(m)) m = {};
      var now = Date.now();
      Object.keys(m).forEach(function (k) { if (!(now - Number(m[k]) < FOLLOW_PROMPT_COOLDOWN_MS)) delete m[k]; });
      m[admin] = now;
      window.localStorage.setItem(FOLLOW_DISMISS_KEY, JSON.stringify(m));
    } catch (e) {}
  }
  function followPromptCookieSet() {
    return (document.cookie || "").split("; ").indexOf(FOLLOW_PROMPT_COOKIE + "=1") !== -1;
  }
  function followPromptUsed(admin) {
    var seen = followPromptSession();
    return followPromptCookieSet() || seen.indexOf(admin) !== -1 || seen.length >= FOLLOW_PROMPT_SESSION_CAP;
  }
  function hideFollowPrompt() {
    followPromptCountry = null;
    followPromptVia = null;
    if (followDoneTimer) { clearTimeout(followDoneTimer); followDoneTimer = null; }
    if (followPrompt) followPrompt.classList.add("hidden");
  }
  function maybeShowFollowPrompt(via) {
    if (!followPrompt || !followBtn) return;
    var admin = active.country;
    if (!admin || panelLevel !== "country") return;
    if (followPromptCountry === admin) return; // already on screen
    if (followPromptUsed(admin) || getFollows().indexOf(admin) !== -1) return;
    if (followPromptDismissed(admin)) return;
    var seen = followPromptSession();
    seen.push(admin);
    followPromptSeen = seen;
    try { window.sessionStorage.setItem(FOLLOW_PROMPT_KEY, JSON.stringify(seen)); } catch (e) {}
    try { document.cookie = FOLLOW_PROMPT_COOKIE + "=1; path=/; SameSite=Lax"; } catch (e) {}
    var f = findCountry(admin);
    var label = f ? (f.country.label || admin) : admin;
    followPromptCountry = admin;
    followPromptVia = via || "click";
    followPromptText.innerHTML = "<strong>" + esc(tr("follow_prompt_title", "Follow {country}?", { country: label })) +
      "</strong> " + esc(tr("follow_prompt_body", "It appears at the top of every page with a count of its new stories each time you come back. One tap, no account."));
    followPromptYes.textContent = tr("follow_prompt_yes", "☆ Follow {country}", { country: label });
    followPromptNo.textContent = tr("follow_prompt_no", "Not now");
    followPrompt.classList.remove("done");
    followPrompt.classList.remove("hidden");
    trackEvent("follow_prompt_shown", { country: admin, via: followPromptVia });
  }
  function dismissFollowPrompt() {
    var admin = followPromptCountry;
    var via = followPromptVia;
    hideFollowPrompt();
    if (!admin) return;
    rememberFollowDismiss(admin);
    trackEvent("follow_prompt_dismissed", { country: admin, via: via });
  }
  // Read-depth trigger: armed on every country-level render, cleared when
  // the view changes (the scroll check re-verifies the country).
  function armFollowRead(hasStories) {
    followReadCountry = hasStories && panelLevel === "country" ? active.country : null;
    followReadSince = Date.now();
  }
  // SMA-1075: a story click opens the publisher in a new tab. Show the
  // prompt when the reader comes back to this tab (they read a story from
  // this country — the intent-proven moment), or after a short wait if the
  // tab never lost focus (link opened in the background).
  function armFollowReturn() {
    if (!followPrompt || !active.country || panelLevel !== "country") return;
    var admin = active.country;
    followReturnCountry = admin;
    setTimeout(function () {
      if (document.hidden || followReturnCountry !== admin) return;
      followReturnCountry = null;
      if (active.country === admin) maybeShowFollowPrompt("click");
    }, FOLLOW_PROMPT_CLICK_WAIT_MS);
  }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden || !followReturnCountry) return;
    var admin = followReturnCountry;
    followReturnCountry = null;
    if (active.country === admin) maybeShowFollowPrompt("return");
  });
  // A follow from the prompt says where the payoff lives, then fades.
  function confirmFollowPrompt(admin) {
    var f = findCountry(admin);
    var label = f ? (f.country.label || admin) : admin;
    followPromptText.innerHTML = "<strong>" + esc(tr("follow_prompt_done_title", "★ Following {country}", { country: label })) +
      "</strong> " + esc(tr("follow_prompt_done_body", "Find it at the top of every page next time."));
    followPromptCountry = admin; // so a view change hides it (markActive)
    followPrompt.classList.add("done");
    followPrompt.classList.remove("hidden");
    followDoneTimer = setTimeout(hideFollowPrompt, FOLLOW_PROMPT_DONE_MS);
  }
  function checkFollowReadDepth() {
    if (!followReadCountry || followReadCountry !== active.country || panelLevel !== "country") return;
    if (Date.now() - followReadSince < FOLLOW_PROMPT_MIN_READ_MS) return;
    var cards = storiesEl.querySelectorAll("article.story");
    var probe = cards[FOLLOW_PROMPT_DEPTH - 1];
    if (!probe) return;
    if (probe.getBoundingClientRect().bottom <= (window.innerHeight || 0)) {
      followReadCountry = null; // one depth trigger per render
      maybeShowFollowPrompt("scroll");
    }
  }
  var followScrollQueued = false;
  function onFollowScroll() {
    if (followScrollQueued || !followReadCountry) return;
    followScrollQueued = true;
    setTimeout(function () { followScrollQueued = false; checkFollowReadDepth(); }, 250);
  }
  window.addEventListener("scroll", onFollowScroll, { passive: true });
  var panelEl = document.getElementById("panel");
  if (panelEl) panelEl.addEventListener("scroll", onFollowScroll, { passive: true });
  if (followPromptYes) followPromptYes.addEventListener("click", function () {
    var admin = followPromptCountry;
    hideFollowPrompt();
    if (admin && admin === active.country && getFollows().indexOf(admin) === -1) {
      toggleFollow("prompt");
      if (getFollows().indexOf(admin) !== -1) confirmFollowPrompt(admin);
    }
  });
  if (followPromptNo) followPromptNo.addEventListener("click", dismissFollowPrompt);
  function followCountHTML(n) {
    if (n == null) return "";
    if (n === 0) return '<span class="ts-count">' + esc(tr("follow_up_to_date", "up to date")) + "</span>";
    var label = n >= FOLLOW_COUNT_LIMIT ? FOLLOW_COUNT_LIMIT + "+" : String(n);
    return '<span class="ts-count fs-new">' + esc(tr("follow_new", "{n} new", { n: label })) + "</span>";
  }
  // SMA-1103: follow_strip_shown was 0/7d with follows landing. The strip
  // only rendered inside loadWorldHeadlines (the homepage world view), but
  // every real follow happened on a /country/* landing and ~70% of
  // sessions land on country/region pages — so a follower coming back the
  // way they arrived never saw it. It now renders on every page load
  // (homepage, country and region deep links) and right after a follow,
  // and each row shows the country's latest headline, so the follow
  // visibly pays off. The headline line is reserved from the first paint
  // ("…" until the fetch lands), so filling it in never shifts the map.
  var followLatest = {}; // admin -> newest headline title (this page load)
  var FOLLOW_STRIP_LEVEL = window.GNM_INITIAL_COUNTRY ? "country"
    : window.GNM_INITIAL_REGION ? "region"
    : /^\/country\//.test(window.location.pathname || "/") ? "country"
    : /^\/region\//.test(window.location.pathname || "/") ? "region" : "world";
  function renderFollowStrip(via) {
    if (!followStrip) return;
    var follows = getFollows();
    if (!follows.length) {
      followStrip.classList.add("hidden");
      followStrip.innerHTML = "";
      return;
    }
    var links = follows.map(function (admin) {
      var f = continents.length ? findCountry(admin) : null;
      var label = f ? (f.country.label || admin) : admin;
      var latest = followLatest[admin];
      return '<li><a href="/country/' + esc(countrySlug(admin)) + '" data-country="' + esc(admin) + '"' +
        (admin === active.country ? ' class="active"' : "") + ">" +
        '<span class="fs-top">' + esc(label) + followCountHTML(followCounts[admin]) + "</span>" +
        '<span class="fs-headline"' + (latest ? ' title="' + esc(latest) + '"' : "") + ">" +
        esc(latest == null ? "…" : (latest || tr("no_stories", "No stories yet"))) + "</span></a></li>";
    }).join("");
    followStrip.innerHTML = '<span id="followLabel" class="ts-label">' +
      esc(tr("you_follow", "⭐ You follow")) + "</span><ul>" + links + "</ul>";
    followStrip.classList.remove("hidden");
    if (!followStripShownFired) {
      followStripShownFired = true;
      trackEvent("follow_strip_shown", { count: follows.length, level: FOLLOW_STRIP_LEVEL, via: via || "load" });
    }
    follows.forEach(function (admin) {
      if (followCountsStarted[admin]) return;
      followCountsStarted[admin] = true;
      // No &lang=: counting needs no translation spend (SMA-926).
      fetch("/api/headlines?country=" + encodeURIComponent(admin) + "&limit=" + FOLLOW_COUNT_LIMIT)
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (items) {
          items = items || [];
          followCounts[admin] = items.filter(isNewStory).length;
          // Newest first (db.get_headlines order); original-language title —
          // no translation spend for the strip.
          followLatest[admin] = items.length ? (items[0].title || "") : "";
          renderFollowStrip();
        })
        .catch(function () { /* leave the row count-less; the link still works */ });
    });
  }
  // Same in-place switch as the trending strip; modified clicks (or a map
  // that isn't ready yet) fall through to the real /country/<slug> link.
  if (followStrip) followStrip.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest("a[data-country]") : null;
    if (!a || !followStrip.contains(a)) return;
    var admin = a.getAttribute("data-country");
    var fsParams = { country: admin };
    if (followCounts[admin] != null) fsParams.new_count = followCounts[admin];
    trackEvent("follow_strip_click", fsParams);
    if (e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!continents.length || !mapZoom || !findCountry(admin)) return;
    e.preventDefault();
    selectCountry(admin, true);
  });

  var continents = [];
  var active = { continent: null, region: null, country: null }; // slugs / ADMIN
  var panelLevel = "world"; // SMA-566: level of the stories currently rendered
  var mapZoom = null;

  // Continent color system: one distinctive hue per continent. Markers, chips,
  // glows and the breadcrumb all draw from here.
  var CONTINENT_COLORS = {
    "north-america": { c: "#60a5fa", dark: "#1e40af" },
    "latin-america": { c: "#34d399", dark: "#065f46" },
    "europe":        { c: "#a78bfa", dark: "#5b21b6" },
    "africa":        { c: "#fbbf24", dark: "#b45309" },
    "middle-east":   { c: "#fb7185", dark: "#9f1239" },
    "asia-pacific":  { c: "#22d3ee", dark: "#0e7490" }
  };
  function continentColor(slug) {
    var r = CONTINENT_COLORS[slug];
    return r ? r.c : "#38bdf8";
  }
  function hexToRgba(hex, a) {
    var n = parseInt(hex.replace("#", ""), 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }

  // Analytics: best-effort. Only present when a GA4 measurement ID is configured
  // server-side; never blocks the UI or throws if the tag hasn't loaded.
  // SMA-816: every event is also sent to the first-party session log;
  // `sessionExtra` adds props for that log only (the GA payload is unchanged).
  function trackEvent(name, params, sessionExtra) {
    try {
      if (typeof window.gtag === "function") window.gtag("event", name, params || {});
    } catch (e) { /* analytics is optional */ }
    var props = {};
    var k;
    for (k in (params || {})) props[k] = params[k];
    for (k in (sessionExtra || {})) props[k] = sessionExtra[k];
    sessionEvent(name, props);
  }

  // SMA-816: anonymous per-session event log (server: app/sessions.py).
  // The session id is random per tab and lives only in sessionStorage — no
  // cookie, no localStorage, nothing that links two visits. Function
  // declarations with lazy state so early hoisted calls (return_visit) work.
  var gnmSessionId = null;
  function sessionId() {
    if (gnmSessionId) return gnmSessionId;
    var id = "";
    try { id = window.sessionStorage.getItem("gnm_session_id") || ""; } catch (e) {}
    if (!id) {
      try {
        id = window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : "";
      } catch (e) { id = ""; }
      if (!id) {
        for (var i = 0; i < 32; i++) id += Math.floor(Math.random() * 16).toString(16);
      }
      try { window.sessionStorage.setItem("gnm_session_id", id); } catch (e) {}
    }
    gnmSessionId = id;
    return id;
  }
  function sessionEvent(name, props) {
    try {
      var body = JSON.stringify({ session_id: sessionId(), event: name, props: props || {} });
      // text/plain beacon: same-origin, no preflight, survives page unload.
      if (navigator.sendBeacon && navigator.sendBeacon("/api/events", body)) return;
      fetch("/api/events", { method: "POST", body: body, keepalive: true }).catch(function () {});
    } catch (e) { /* analytics is optional */ }
  }
  (function startSession() {
    var isNew = true;
    try { isNew = !window.sessionStorage.getItem("gnm_session_id"); } catch (e) {}
    var ref = "";
    try {
      if (document.referrer) {
        var host = new URL(document.referrer).hostname;
        if (host && host !== window.location.hostname) ref = host;
      }
    } catch (e) {}
    // A reload in the same tab keeps the session id; log it as a page load
    // inside the session rather than a second start.
    sessionEvent(isNew ? "session_start" : "page_load", {
      path: window.location.pathname || "/",
      ref: ref
    });
    var ended = false;
    window.addEventListener("pagehide", function () {
      if (ended) return;
      ended = true;
      sessionEvent("session_end", { path: window.location.pathname || "/" });
    });
    window.addEventListener("pageshow", function (e) { if (e.persisted) ended = false; });
  })();

  // SMA-589: the world headlines used to wait for the full boot chain
  // (hierarchy + the 820KB countries geojson) inside Promise.all below, so
  // early bouncers never saw them. Deep-link state is injected by the
  // server (or visible in the pathname) and /api/top-headlines does not
  // depend on the map geometry, so load them now; the boot chain below
  // re-checks via the same flag so nothing loads twice.
  // SMA-946: the first-visit landing hook banner (SMA-561, iterated in
  // SMA-600/618/649/867) never moved hook_explore off 0-1 per 7d while
  // visitors self-navigated via the map; after a removal test it was
  // deleted for good.
  var worldHeadlinesStarted = false;
  function startWorldHeadlinesOnce() {
    if (worldHeadlinesStarted) return;
    worldHeadlinesStarted = true;
    loadWorldHeadlines();
  }
  var deepLinkBoot = !!(window.GNM_INITIAL_COUNTRY || window.GNM_INITIAL_REGION)
    || /^\/(country|region)\//.test(window.location.pathname || "/");
  if (!deepLinkBoot) startWorldHeadlinesOnce();
  // SMA-1103: every landing — homepage or country/region deep link — shows
  // the follow strip (no-op without follows). Labels repaint once the
  // hierarchy arrives (boot chain below).
  renderFollowStrip();

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // Country URL slugs (SMA-399): mirror of country_slug() in app/main.py —
  // keep the two in sync. selectCountry() pushes /country/<slug> into the
  // URL via the History API; loading that URL deep-links into the country
  // view (the server injects window.GNM_INITIAL_COUNTRY for the first load).
  function countrySlug(admin) {
    return String(admin).toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
  }

  // SMA-688: real history entries (pushState) carrying a view-state
  // payload, so the back button steps through in-app views instead of
  // leaving the site (previously replaceState — mobile back exited
  // entirely). Region selection sets /region/<slug> (was reset to "/"),
  // matching the shareable region pages. Whether setPath pushes or
  // replaces is decided by view identity (navKey), not the path alone —
  // continent views share "/" with the world view, so a path-only rule
  // would replace the landing entry and back would still exit. During
  // boot routing (navBooted false) the select*() calls adopt the landing
  // entry via replaceState; after boot, a view change pushes. While a
  // popstate restore runs (restoringPop), setPath is a no-op.
  var restoringPop = false;
  var navBooted = false;
  var navKey = null; // view key of the current history entry
  function viewKey(viewState) {
    if (!viewState || viewState.view === "world") return "world";
    if (viewState.view === "continent") return "continent:" + viewState.continent;
    if (viewState.view === "region") return "region:" + viewState.region;
    if (viewState.view === "country") return "country:" + viewState.country;
    return "world";
  }
  function setPath(path, viewState) {
    try {
      if (restoringPop) return;
      var k = viewKey(viewState);
      if (!navBooted || k === navKey) {
        window.history.replaceState(viewState || null, "", path);
      } else {
        window.history.pushState(viewState || null, "", path);
      }
      navKey = k;
    } catch (e) { /* sandboxed — ignore */ }
  }

  function countryAdminBySlug(slug) {
    var found = null;
    continents.forEach(function (c) {
      c.regions.forEach(function (r) {
        r.countries.forEach(function (ct) {
          if (countrySlug(ct.name) === slug) found = ct.name;
        });
      });
    });
    return found;
  }

  function regionPlaceBySlug(slug) {
    var found = null;
    continents.forEach(function (c) {
      c.regions.forEach(function (r) {
        if (r.slug === slug) found = [c.slug, r.slug];
      });
    });
    return found;
  }

  function routeFromPathname() {
    var p = window.location.pathname || "/";
    var m = /^\/country\/([a-z0-9-]+)\/?$/.exec(p);
    if (m) {
      var admin = countryAdminBySlug(m[1]);
      if (admin && findCountry(admin)) { selectCountry(admin, true); return; }
    }
    var rm = /^\/region\/([a-z0-9-]+)\/?$/.exec(p);
    if (rm) {
      var place = regionPlaceBySlug(rm[1]);
      if (place && findRegion(place[0], place[1])) { selectRegion(place[0], place[1], true); return; }
    }
    goWorld();
  }

  window.addEventListener("popstate", function (e) {
    if (!continents.length) return; // boot still routing from the pathname
    restoringPop = true;
    try {
      var st = e.state || {};
      if (st.view === "country" && st.country && findCountry(st.country)) {
        selectCountry(st.country, true);
      } else if (st.view === "region" && findRegion(st.continent, st.region)) {
        selectRegion(st.continent, st.region, true);
      } else if (st.view === "continent" && findContinent(st.continent)) {
        selectContinent(st.continent, true);
      } else if (st.view === "world") {
        goWorld();
      } else {
        routeFromPathname();
      }
    } finally {
      restoringPop = false;
      // Keep navKey describing the entry we landed on, so the next
      // setPath pushes/replaces correctly even for stateless entries.
      if (st.view) {
        navKey = viewKey(st);
      } else {
        var p = window.location.pathname || "/";
        var cm = /^\/country\/([a-z0-9-]+)\/?$/.exec(p);
        var rm2 = /^\/region\/([a-z0-9-]+)\/?$/.exec(p);
        if (cm) {
          var adm = countryAdminBySlug(cm[1]);
          navKey = adm ? "country:" + adm : "world";
        } else if (rm2) {
          navKey = "region:" + rm2[1];
        } else {
          navKey = "world";
        }
      }
    }
  });

  function relTime(iso) {
    if (!iso) return "";
    var t = new Date(iso).getTime();
    if (isNaN(t)) return "";
    var s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return tr("just_now", "just now");
    if (s < 3600) return tr("m_ago", "{n}m ago", { n: Math.floor(s / 60) });
    if (s < 86400) return tr("h_ago", "{n}h ago", { n: Math.floor(s / 3600) });
    return tr("d_ago", "{n}d ago", { n: Math.floor(s / 86400) });
  }

  function findContinent(slug) {
    return continents.find(function (c) { return c.slug === slug; });
  }
  function findRegion(contSlug, slug) {
    var c = findContinent(contSlug);
    return c ? c.regions.find(function (r) { return r.slug === slug; }) : null;
  }
  function findCountry(admin) {
    for (var i = 0; i < continents.length; i++) {
      var c = continents[i];
      for (var j = 0; j < c.regions.length; j++) {
        var r = c.regions[j];
        for (var k = 0; k < r.countries.length; k++) {
          if (r.countries[k].name === admin) {
            return { country: r.countries[k], region: r, continent: c };
          }
        }
      }
    }
    return null;
  }
  function regionStories(region) {
    return region.countries.reduce(function (n, c) { return n + (c.stories || 0); }, 0);
  }
  function continentStories(cont) {
    return cont.regions.reduce(function (n, r) { return n + regionStories(r); }, 0);
  }

  // ---------------------------------------------------------------------------
  // Map rendering + zoom
  // ---------------------------------------------------------------------------
  // Distinguish a drag (pan) from a tap so panning the map doesn't trigger
  // marker selection.
  function onTap(selection, handler) {
    selection
      .on("pointerdown", function (e) {
        var t = e.currentTarget;
        t._tapX = e.clientX; t._tapY = e.clientY;
      })
      .on("click", function (e, d) {
        var t = e.currentTarget;
        if (t._tapX != null && Math.hypot(e.clientX - t._tapX, e.clientY - t._tapY) > 6) return;
        handler(d);
      });
  }

  function applyCounterScale() {
    var k = d3.zoomTransform(svg.node()).k;
    svg.selectAll(".zoom-fix").attr("transform", "scale(" + 1 / k + ")");
  }

  function zoomTo(lon, lat, k) {
    var p = projection([lon, lat]);
    svg.transition().duration(600).call(
      mapZoom.transform,
      d3.zoomIdentity.translate(W / 2, H / 2).scale(k).translate(-p[0], -p[1])
    );
  }

  // SMA-563: mobile touch targets. Marker visuals are small (~20px), so each
  // marker gets a transparent hit-area circle with r=22 (44px diameter). The
  // hit area lives inside the .zoom-fix group, which counter-scales against
  // map zoom — so the touch target stays a constant 44px on screen at every
  // zoom level while the visual design is unchanged.
  // fill="transparent" (not "none") keeps the circle a pointer-event target.
  var HIT_R = 22;
  function addHitArea(inner) {
    inner.insert("circle", ":first-child")
      .attr("class", "hitarea")
      .attr("r", HIT_R)
      .attr("fill", "transparent");
  }

  // SMA-563: declutter for dense areas (Europe). Markers whose centers would
  // land within one full touch target (2*HIT_R) of each other get nudged
  // radially apart in projected units, so overlapping hit areas never hide a
  // smaller marker. Runs once at render time; deterministic (golden-angle
  // fallback for exact overlaps).
  function declutter(items, pos, minDist) {
    var placed = [];
    items.forEach(function (d, i) {
      var p = pos(d);
      for (var iter = 0; iter < 12; iter++) {
        var moved = false;
        for (var j = 0; j < placed.length; j++) {
          var q = placed[j];
          var dx = p[0] - q[0], dy = p[1] - q[1];
          var dist = Math.hypot(dx, dy);
          if (dist < minDist) {
            var ang = dist > 0.001 ? Math.atan2(dy, dx) : (i * 2.399963);
            var push = minDist - dist;
            p = [p[0] + Math.cos(ang) * push, p[1] + Math.sin(ang) * push];
            moved = true;
          }
        }
        if (!moved) break;
      }
      placed.push(p);
      d._pos = p;
    });
  }

  function markerGroup(layer, cls) {
    var m = layer.append("g").attr("class", "marker " + cls)
      .attr("tabindex", 0).attr("role", "button");
    m.append("g").attr("class", "zoom-fix");
    return m;
  }

  function decorateMarker(m, d, color, label, sub) {
    m.attr("aria-label", label);
    m.style("filter", "drop-shadow(0 0 7px " + hexToRgba(color, 0.75) + ")");
    var inner = m.select(".zoom-fix");
    addHitArea(inner); // SMA-563: 44px touch target
    inner.append("circle").attr("r", 16).attr("class", "pulse").attr("stroke", color);
    inner.append("circle").attr("r", 10.5).attr("class", "halo");
    inner.append("circle").attr("r", 6.5).attr("class", "dot").attr("fill", color);
    inner.append("text").attr("y", -24).attr("class", "label").text(label);
    if (sub) inner.append("text").attr("y", 30).attr("class", "sublabel").text(sub);
  }

  function drawMap() {
    var defs = svg.append("defs");
    var og = defs.append("radialGradient")
      .attr("id", "oceanGrad").attr("cx", "50%").attr("cy", "42%").attr("r", "78%");
    og.append("stop").attr("offset", "0%").attr("stop-color", "#172a4d");
    og.append("stop").attr("offset", "100%").attr("stop-color", "#0a1426");

    var zl = svg.append("g").attr("class", "zoom-layer");
    zl.append("path").datum({ type: "Sphere" }).attr("class", "ocean").attr("d", path);
    zl.append("path").datum(d3.geoGraticule10()).attr("class", "graticule").attr("d", path);
    zl.selectAll("path.country")
      .data(worldFeatures)
      .join("path")
      .attr("class", "country")
      .attr("d", path);

    // --- Continent markers ---
    var cl = zl.append("g").attr("class", "continent-markers");
    var cm = cl.selectAll("g.cmarker")
      .data(continents.filter(function (c) { return continentStories(c) > 0; }))
      .join("g").attr("class", "marker cmarker")
      .attr("transform", function (d) { return "translate(" + projection([d.lon, d.lat]) + ")"; })
      .attr("tabindex", 0).attr("role", "button")
      .attr("aria-label", function (d) { return d.name; });
    cm.append("g").attr("class", "zoom-fix");
    cm.each(function (d) {
      decorateMarker(d3.select(this), d, continentColor(d.slug), d.name,
        continentStories(d) + " stories");
    });
    onTap(cm, function (d) { selectContinent(d.slug, true); });
    cm.on("keydown", function (e, d) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectContinent(d.slug, true); }
    });

    // --- Region markers ---
    var rl = zl.append("g").attr("class", "region-markers");
    var regions = [];
    continents.forEach(function (c) {
      c.regions.forEach(function (r) {
        if (r.lat != null && regionStories(r) > 0) {
          regions.push({ region: r, continent: c });
        }
      });
    });
    var rm = rl.selectAll("g.rmarker")
      .data(regions)
      .join("g").attr("class", "marker rmarker")
      .attr("transform", function (d) { return "translate(" + projection([d.region.lon, d.region.lat]) + ")"; })
      .attr("tabindex", 0).attr("role", "button")
      .attr("aria-label", function (d) { return d.region.name; });
    rm.append("g").attr("class", "zoom-fix");
    rm.each(function (d) {
      decorateMarker(d3.select(this), d, continentColor(d.continent.slug), d.region.name,
        regionStories(d.region) + " stories");
    });
    onTap(rm, function (d) { selectRegion(d.continent.slug, d.region.slug, true); });
    rm.on("keydown", function (e, d) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectRegion(d.continent.slug, d.region.slug, true); }
    });

    // --- Country markers (only countries with stories) ---
    var kl = zl.append("g").attr("class", "country-markers");
    var countries = [];
    continents.forEach(function (c) {
      c.regions.forEach(function (r) {
        r.countries.forEach(function (ct) {
          if (ct.lat != null && ct.stories > 0) {
            countries.push({ country: ct, region: r, continent: c });
          }
        });
      });
    });
    countries.sort(function (a, b) { return b.country.stories - a.country.stories; });
    // SMA-563: spread markers that would overlap in dense areas before placing
    // them, so every country stays tappable. Biggest (most stories) first.
    declutter(countries,
      function (d) { return projection([d.country.lon, d.country.lat]); },
      HIT_R * 2);
    var km = kl.selectAll("g.kmarker")
      .data(countries, function (d) { return d.country.name; })
      .join("g").attr("class", "marker kmarker")
      .attr("transform", function (d) { return "translate(" + d._pos[0] + "," + d._pos[1] + ")"; })
      .attr("tabindex", 0).attr("role", "button")
      .attr("aria-label", function (d) { return d.country.label; });
    km.append("g").attr("class", "zoom-fix");
    km.each(function (d) {
      var inner = d3.select(this).select(".zoom-fix");
      addHitArea(inner); // SMA-563: 44px touch target
      var color = continentColor(d.continent.slug);
      d3.select(this).style("filter", "drop-shadow(0 0 5px " + hexToRgba(color, 0.7) + ")");
      var r = 4 + Math.min(7, Math.sqrt(d.country.stories) * 2);
      inner.append("circle").attr("class", "halo").attr("r", r + 4.5);
      inner.append("circle").attr("class", "cdot").attr("r", r).attr("fill", color)
        .attr("stroke", "rgba(255,255,255,0.92)").attr("stroke-width", 1);
      inner.append("title").text(d.country.label + " · " + d.country.stories + " stories");
    });
    onTap(km, function (d) { selectCountry(d.country.name, true); });
    km.on("keydown", function (e, d) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectCountry(d.country.name, true); }
    });

    mapZoom = d3.zoom()
      .scaleExtent([1, 8])
      .translateExtent([[-W * 0.6, -H * 0.6], [W * 1.6, H * 1.6]])
      .on("zoom", function (e) {
        zl.attr("transform", e.transform);
        applyCounterScale();
        var k = e.transform.k;
        svg.classed("level-continent", k < Z_REGION)
           .classed("level-region", k >= Z_REGION && k < Z_COUNTRY)
           .classed("level-country", k >= Z_COUNTRY);
        zoomResetBtn.classList.toggle("hidden", k <= 1.05);
        if (zoomTipEl) zoomTipEl.classList.toggle("hidden", k > 1.05);
      });
    svg.call(mapZoom);
    svg.classed("level-continent", true);

    zoomResetBtn.addEventListener("click", function () {
      trackEvent("reset_zoom");
      svg.transition().duration(450).call(mapZoom.transform, d3.zoomIdentity);
    });
  }

  // ---------------------------------------------------------------------------
  // Navigation: breadcrumb + chips
  // ---------------------------------------------------------------------------
  function crumbHTML() {
    var parts = ['<button type="button" class="crumb" data-nav="world">🌐 World</button>'];
    if (active.continent) {
      var c = findContinent(active.continent);
      parts.push('<button type="button" class="crumb" data-nav="continent">' + esc(c ? c.name : active.continent) + "</button>");
    }
    if (active.region) {
      var r = findRegion(active.continent, active.region);
      parts.push('<button type="button" class="crumb" data-nav="region">' + esc(r ? r.name : active.region) + "</button>");
    }
    if (active.country) {
      var f = findCountry(active.country);
      parts.push('<span class="crumb current">' + esc(f ? f.country.label : active.country) + "</span>");
    }
    return parts.join('<span class="crumb-sep">›</span>');
  }

  function drawNav() {
    var html = '<nav class="breadcrumb" aria-label="Location">' + crumbHTML() + "</nav>";
    html += '<div class="chips-row">';
    continents.forEach(function (c) {
      html += '<button type="button" class="chip' + (c.slug === active.continent ? " active" : "") +
        '" data-continent="' + esc(c.slug) + '" style="--chip-color:' + continentColor(c.slug) + '">' +
        esc(c.name) + "</button>";
    });
    html += "</div>";
    chipsEl.innerHTML = html;
    chipsEl.querySelectorAll("[data-nav]").forEach(function (b) {
      b.addEventListener("click", function () {
        var nav = b.getAttribute("data-nav");
        if (nav === "world") goWorld();
        else if (nav === "continent") selectContinent(active.continent, true);
        else if (nav === "region") selectRegion(active.continent, active.region, true);
      });
    });
    chipsEl.querySelectorAll("[data-continent]").forEach(function (b) {
      b.addEventListener("click", function () { selectContinent(b.getAttribute("data-continent"), true); });
    });
  }

  function markActive() {
    svg.selectAll("g.cmarker")
      .classed("active", function (d) { return d.slug === active.continent && !active.region; });
    svg.selectAll("g.rmarker")
      .classed("active", function (d) { return d.region.slug === active.region && !active.country; });
    svg.selectAll("g.kmarker")
      .classed("active", function (d) { return d.country.name === active.country; });
    if (trendingStrip) {
      var tsLinks = trendingStrip.querySelectorAll("a[data-country]");
      for (var i = 0; i < tsLinks.length; i++) {
        tsLinks[i].classList.toggle("active", tsLinks[i].getAttribute("data-country") === active.country);
      }
    }
    if (followStrip) {
      var fsLinks = followStrip.querySelectorAll("a[data-country]");
      for (var j = 0; j < fsLinks.length; j++) {
        fsLinks[j].classList.toggle("active", fsLinks[j].getAttribute("data-country") === active.country);
      }
    }
    paintFollowBtn(); // SMA-927
    if (followPromptCountry && followPromptCountry !== active.country) hideFollowPrompt(); // SMA-955
    drawNav();
  }

  // ---------------------------------------------------------------------------
  // SMA-496: sub-level drill chips inside story panels. The next drill level
  // is one tap away from where the user already is — no map manipulation
  // needed (continent panels get region chips, region panels get country
  // chips). Reuses the existing .chip styling.
  // ---------------------------------------------------------------------------
  function subDrillChipsHTML(items, kind) {
    if (!items || !items.length) return "";
    var btns = items.map(function (it) {
      var label = kind === "region" ? it.name : (it.label || it.name);
      var key = kind === "region" ? it.slug : it.name;
      return '<button type="button" class="chip sub" data-drill-kind="' + kind +
        '" data-drill-key="' + esc(key) + '">' + esc(label) + "</button>";
    }).join("");
    return '<div class="drill-row" aria-label="Drill down"><span class="drill-label">Drill down:</span>' + btns + "</div>";
  }
  function bindSubDrillChips(onTap) {
    storiesEl.querySelectorAll("[data-drill-key]").forEach(function (b) {
      b.addEventListener("click", function () {
        onTap(b.getAttribute("data-drill-kind"), b.getAttribute("data-drill-key"));
      });
    });
  }

  // ---------------------------------------------------------------------------
  // Panel
  // ---------------------------------------------------------------------------
  // SMA-690 (Claude Design "Story card redesign" board): card anatomy is
  // 1) country label link, 2) source · relative time, 3) headline,
  // 4) 1–2 line summary, 5) read CTA. The old per-card share pill
  // (SMA-513/549, a row of its own) was removed because it cost vertical
  // space on every card; the generic panel Share button was retired in
  // SMA-800. SMA-1051 brings back a per-story Share inline in the CTA row
  // (no extra row): it shares /story/<id>, whose server-rendered OG tags
  // carry that story's title, outlet, country and image.
  // SMA-829: a translated headline keeps its original one click/glance
  // away — beneath the translation and as the link tooltip. Mirrors
  // _orig_title_html() in app/main.py.
  function origTitleHTML(s) {
    return '<p class="orig-title" lang="' + esc(s.title_lang || "") + '">' +
      '<span class="orig-label">' + esc(tr("original", "Original")) + ":</span> " +
      esc(s.title) + "</p>";
  }

  // SMA-1051: mirror of _share_button() in app/main.py.
  function shareButtonHTML(s) {
    if (s.id == null) return "";
    return '<button type="button" class="story-share" data-share-id="' + esc(s.id) +
      '" data-share-title="' + esc(s.title) + '" data-share-source="' + esc(s.source || "") +
      '" data-share-country="' + esc(s.country || "") + '">' + esc(tr("share", "↗ Share")) + "</button>";
  }

  // SMA-1050: mirror of _usable_summary() / _summary_expander() in
  // app/main.py. Country cards get a collapsed "Summary" toggle instead of
  // the clamped summary line; no toggle at all without a usable summary
  // (missing, blank, or the headline repeated).
  function usableSummary(s) {
    var sum = (s.summary || "").trim();
    function norm(v) { return (v || "").split(/\s+/).join(" ").trim().toLowerCase(); }
    if (!sum || norm(sum) === norm(s.title) || norm(sum) === norm(s.title_translated)) return "";
    return sum;
  }
  var summarySeq = 0;
  function summaryExpanderHTML(s) {
    var sum = usableSummary(s);
    if (!sum) return "";
    var rid = s.id != null ? "sum-" + s.id : "sum-j" + (++summarySeq);
    return '<button type="button" class="story-expand" data-expand-summary aria-expanded="false" aria-controls="' +
      esc(rid) + '" data-expand-country="' + esc(s.country || "") + '">' +
      '<span class="story-expand-label">' + esc(tr("summary_toggle", "Show summary")) + "</span>" +
      '<span class="story-expand-chevron" aria-hidden="true"></span></button>' +
      '<p class="story-expand-body" id="' + esc(rid) + '" hidden>' + esc(sum) + "</p>";
  }

  function storyCard(s, level) {
    var pub = s.published_at ? relTime(s.published_at) : relTime(s.fetched_at);
    var favicon = "";
    try {
      var host = new URL(s.url).hostname.replace(/^www\./, "");
      favicon = '<img class="favicon" src="https://www.google.com/s2/favicons?domain=' +
        esc(host) + '&sz=32" alt="" loading="lazy" onerror="this.remove()">';
    } catch (e) { /* leave favicon empty on unparseable URL */ }
    var countryLink = "";
    if (level !== "country" && s.country) {
      countryLink = '<a class="story-country" href="/country/' +
        esc(countrySlug(s.country)) + '">' + esc(s.country) + "</a>";
    }
    return (
      '<article class="story' + (isNewStory(s) ? " is-new" : "") + '" data-source="' + esc(s.source || "") + '">' +
        '<div class="meta">' + countryLink +
        '<span class="story-source">' + esc(s.source || "") + "</span>" +
        "<span>" + esc(pub) + "</span></div>" +
        '<h3>' + (isNewStory(s) ? '<span class="newdot" title="New since your last visit">NEW</span>' : "") + favicon + '<a href="' + esc(s.url) + '" target="_blank" rel="noopener"' +
          (s.title_translated ? ' title="' + esc(tr("original", "Original") + ": " + s.title) + '"' : "") +
          ">" + esc(s.title_translated || s.title) + "</a></h3>" +
        (s.title_translated ? origTitleHTML(s) : "") +
        (level === "country" ? summaryExpanderHTML(s)
          : (s.summary ? "<p>" + esc(s.summary) + "</p>" : "")) +
        // SMA-566 (content lever): explicit full-width CTA naming the
        // destination source.
        '<div class="story-cta"><a href="' + esc(s.url) + '" target="_blank" rel="noopener">' +
        (s.source ? tr("read_full_at", "Read the full story at {source}", { source: esc(s.source) })
                  : tr("read_full", "Read the full story")) + " →</a>" +
        shareButtonHTML(s) + "</div>" +
      "</article>"
    );
  }

  // SMA-460: fire a per-render impression event so story CTR
  // (click_story / stories_shown) is measurable per view level.
  // One event per panel render, not per card, to avoid event spam.
  function renderStories(level, title, meta, items, extraHTML) {
    panelLevel = level || "world";
    panelTitle.textContent = title;
    panelMeta.textContent = meta;
    var html = extraHTML || "";
    if (!items.length) {
      html += '<p class="hint">' + esc(tr("no_headlines", "No headlines yet — the next crawl (every 6 hours) will pick this up.")) + "</p>";
    } else {
      html += items.map(function (s) { return storyCard(s, level); }).join("");
    }
    storiesEl.innerHTML = html;
    trackEvent("stories_shown", { level: level, count: items.length });
    armFollowRead(items.length > 0); // SMA-1049: read-depth/dwell follow prompt
    // SMA-851: a returning visitor's deep-link landing gets the badge too,
    // counting the NEW stories in this country/region list (the ones the
    // click scrolls to). Consumed by the first render after boot only.
    if (deepLinkBadgePending) {
      deepLinkBadgePending = false;
      showFreshBadge(storiesEl.querySelectorAll("article.story.is-new").length);
    }
    // SMA-689: the panel used to scrollIntoView on EVERY render at mobile
    // widths — including the boot world render, which scrolled the welcome
    // hook and the map off-screen before the visitor saw either. Scroll
    // only when the render answers an explicit post-boot selection
    // (pendingPanelScroll, set by the select* functions / goWorld).
    // SMA-898: a deep-link boot render ("deeplink") also scrolls, unless the
    // visitor already scrolled the page themselves while it loaded.
    if (pendingPanelScroll && window.innerWidth <= 900 &&
        !(pendingPanelScroll === "deeplink" && window.scrollY > 0)) {
      document.getElementById("panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    pendingPanelScroll = false;
  }

  function fetchHeadlines(params) {
    return fetch("/api/headlines?" + params + "&limit=15" + LANG_QS).then(function (r) { return r.json(); });
  }

  // SMA-687: server-rendered stories (a [data-ssr] block inside #stories)
  // stay on screen until the first fetch replaces them — the panel must
  // never flash a spinner over real content that shipped in the HTML.
  function setLoadingHint() {
    if (!storiesEl.querySelector("[data-ssr]")) {
      storiesEl.innerHTML = '<p class="hint">' + esc(tr("loading_headlines", "Loading headlines…")) + "</p>";
    }
  }

  // SMA-849: the homepage world list was a dead end — 50 bot-free homepage
  // sessions, 1 select (2%), 0 story clicks; visitors read the headlines in
  // place and left. One next step at the end of the world list only: a
  // button to the top story's country. Built from the items already
  // fetched (no extra request); world_list_cta_click measures it and the
  // selectCountry() it triggers fires select_country as a map tap would.
  function worldListEndHTML(items) {
    var pick = "";
    for (var i = 0; i < items.length; i++) {
      if (items[i].country) { pick = items[i].country; break; }
    }
    if (!pick) return "";
    return '<div class="list-end">' +
      '<p class="list-end-prompt">' + esc(tr("list_end_prompt", "Pick a country on the map to see its local headlines.")) + "</p>" +
      '<button type="button" class="list-end-cta" data-list-end-country="' + esc(pick) + '">' +
      esc(tr("list_end_cta", "See local headlines from {country}", { country: pick })) + " →</button>" +
      "</div>";
  }

  function loadWorldHeadlines() {
    // First-visit hook: show the freshest stories immediately so a new visitor
    // sees value without having to click anything (SMA-367), and every visit
    // starts with clickable headlines (SMA-366).
    panelTitle.textContent = tr("top_now", "Top stories right now");
    panelMeta.textContent = "";
    setLoadingHint();
    renderFollowStrip(); // SMA-927: no-op (stays hidden) without follows
    fetch("/api/top-headlines?limit=15" + LANG_QS)
      .then(function (r) { return r.json(); })
      .then(function (items) {
        var hint = '<p class="hint hook">' + esc(tr("world_hint", "Fresh from local outlets worldwide — click a continent or region on the map to drill into local coverage.")) + "</p>";
        updateFreshBadge(items);
        renderStories("world", tr("top_now", "Top stories right now"),
          items.length ? tr("newest", "newest {t}", { t: relTime(items[0].published_at || items[0].fetched_at) }) : "",
          items, hint);
        storiesEl.insertAdjacentHTML("beforeend", worldListEndHTML(items));
      })
      .catch(function () {
        storiesEl.innerHTML = '<p class="hint">' + esc(tr("load_failed", "Could not load headlines. Please try again.")) + "</p>";
      });
  }

  // SMA-689: set by selectContinent/selectRegion/selectCountry/goWorld
  // when (and only when) they run for an explicit post-boot selection;
  // consumed by renderStories() to decide on the mobile panel scroll.
  // SMA-898: boot routing sets it to "deeplink" for country/region landings.
  var pendingPanelScroll = false;
  var deepLinkBadgePending = false; // SMA-851: set by boot routing on a deep-link return
  function noteSelectionScroll() {
    pendingPanelScroll = navBooted && !restoringPop;
  }

  function goWorld() {
    noteSelectionScroll();
    active = { continent: null, region: null, country: null };
    markActive();
    trackEvent("select_world");
    setPath("/", { view: "world" });
    svg.transition().duration(450).call(mapZoom.transform, d3.zoomIdentity);
    loadWorldHeadlines();
  }

  function selectContinent(slug, zoom) {
    noteSelectionScroll();
    var c = findContinent(slug);
    if (!c) return;
    active = { continent: slug, region: null, country: null };
    markActive();
    trackEvent("select_continent", { continent: slug });
    setPath("/", { view: "continent", continent: slug });
    if (zoom) zoomTo(c.lon, c.lat, Z_REGION + 0.3);
    panelTitle.textContent = c.name;
    setLoadingHint();
    panelMeta.textContent = "";
    fetchHeadlines("continent=" + encodeURIComponent(slug))
      .then(function (items) {
        renderStories("continent", c.name,
          tr("stories", "{n} stories", { n: continentStories(c) }) + " · " +
            tr("newest", "newest {t}", { t: items.length ? relTime(items[0].published_at || items[0].fetched_at) : "—" }),
          items, subDrillChipsHTML(c.regions, "region"));
        bindSubDrillChips(function (kind, key) { selectRegion(slug, key, true); });
      })
      .catch(function () {
        storiesEl.innerHTML = '<p class="hint">' + esc(tr("load_failed", "Could not load headlines. Please try again.")) + "</p>";
      });
  }

  function selectRegion(contSlug, slug, zoom) {
    noteSelectionScroll();
    var r = findRegion(contSlug, slug);
    if (!r) return;
    active = { continent: contSlug, region: slug, country: null };
    markActive();
    trackEvent("select_region", { region: slug });
    setPath("/region/" + slug, { view: "region", continent: contSlug, region: slug });
    if (zoom && r.lat != null) zoomTo(r.lon, r.lat, Z_COUNTRY + 0.3);
    panelTitle.textContent = r.name;
    setLoadingHint();
    panelMeta.textContent = "";
    fetchHeadlines("region=" + encodeURIComponent(slug))
      .then(function (items) {
        var drillCountries = (r.countries || []).filter(function (ct) { return ct.stories > 0; });
        renderStories("region", r.name,
          tr("stories", "{n} stories", { n: regionStories(r) }) + " · " +
            tr("newest", "newest {t}", { t: items.length ? relTime(items[0].published_at || items[0].fetched_at) : "—" }),
          items, subDrillChipsHTML(drillCountries, "country"));
        bindSubDrillChips(function (kind, key) { selectCountry(key, true); });
      })
      .catch(function () {
        storiesEl.innerHTML = '<p class="hint">' + esc(tr("load_failed", "Could not load headlines. Please try again.")) + "</p>";
      });
  }

  function selectCountry(admin, zoom) {
    noteSelectionScroll();
    var f = findCountry(admin);
    if (!f) return;
    active = { continent: f.continent.slug, region: f.region.slug, country: admin };
    markActive();
    trackEvent("select_country", { country: admin });
    setPath("/country/" + countrySlug(admin), { view: "country", country: admin });
    if (zoom && f.country.lat != null) zoomTo(f.country.lon, f.country.lat, Math.max(d3.zoomTransform(svg.node()).k, 5));
    var ct = f.country;
    setLoadingHint();
    panelMeta.textContent = "";
    fetchHeadlines("country=" + encodeURIComponent(admin))
      .then(function (items) {
        var sources = (ct.sources || []).length
          ? '<div class="sources"><span class="sources-label">' + esc(tr("sources", "Sources:")) + "</span> " +
            ct.sources.map(function (s) { return "<span class=\"source-tag\">" + esc(s) + "</span>"; }).join(" ") +
            "</div>"
          : "";
        renderStories("country", ct.label,
          tr("stories", "{n} stories", { n: ct.stories || items.length }) + " · " + f.region.name,
          items, sources);
      })
      .catch(function () {
        storiesEl.innerHTML = '<p class="hint">' + esc(tr("load_failed", "Could not load headlines. Please try again.")) + "</p>";
      });
  }

  function refreshStatus() {
    return fetch("/api/status")
      .then(function (r) { return r.json(); })
      .then(function (st) {
        var total = st.total_count || 0;
        var latest = st.last_fetched;
        updatedEl.textContent = latest
          ? tr("updated", "Updated {t} · {n} stories", { t: relTime(latest), n: total })
          : tr("no_stories", "No stories yet");
        return latest;
      })
      .catch(function () { updatedEl.textContent = "status unavailable"; return null; });
  }

  // SMA-487: the Refresh button is gone (refresh_headlines=0 in 7d across
  // 68 sessions). Freshness stays passive: refreshStatus() keeps the
  // "Updated ..." line current on load + every 60s, and freshBadge covers
  // new-arrival discovery.


  panelClose.addEventListener("click", goWorld);
  // SMA-587: the freshBadge click handler lives next to updateFreshBadge()
  // above (track + scroll to new stories + dismiss) — no second listener here.

  // Track outbound story clicks (delegated; story cards are re-rendered).
  storiesEl.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest("a") : null;
    if (!a || !storiesEl.contains(a)) return;
    var art = a.closest("article");
    trackEvent("click_story", {
      level: panelLevel,
      source: art ? art.getAttribute("data-source") || "" : "",
    }, { story: a.href || "" });
    armFollowReturn(); // SMA-955, SMA-1075: shown when the reader returns
  });

  // SMA-566: whole-card click — the card looked static (title in plain ink,
  // no underline until hover, so on touch there was no click cue at all).
  // Clicking anywhere on a card except the share button or a real link
  // opens the story and fires the same click_story event, exactly once.
  storiesEl.addEventListener("click", function (e) {
    if (!e.target || !e.target.closest) return;
    if (e.target.closest("a") || e.target.closest("button")) return;
    var art = e.target.closest("article.story");
    if (!art || !storiesEl.contains(art)) return;
    var link = art.querySelector("h3 a");
    if (!link || !link.href) return;
    trackEvent("click_story", {
      level: panelLevel,
      source: art.getAttribute("data-source") || "",
      via: "card",
    }, { story: link.href });
    window.open(link.href, "_blank", "noopener");
    armFollowReturn(); // SMA-955, SMA-1075: shown when the reader returns
  });

  // SMA-1051: per-story share. A <button>, so neither click_story handler
  // above fires. Web Share sheet when available, else copy the link; a
  // cancelled sheet (AbortError) is not a share, and share_story fires
  // only on a completed share/copy. Never throws.
  function shareStory(btn) {
    var id = btn.getAttribute("data-share-id");
    if (!id) return;
    var url = window.location.origin + "/story/" + encodeURIComponent(id);
    var source = btn.getAttribute("data-share-source") || "";
    var country = btn.getAttribute("data-share-country") || "";
    if (!btn.getAttribute("data-label")) btn.setAttribute("data-label", btn.textContent);
    function done(method) {
      trackEvent("share_story", { level: panelLevel, source: source, country: country, method: method },
        { story: url });
    }
    function copy() {
      if (!navigator.clipboard || !navigator.clipboard.writeText) return;
      navigator.clipboard.writeText(url).then(function () {
        done("clipboard");
        btn.textContent = tr("copied", "✓ Copied");
        setTimeout(function () { btn.textContent = btn.getAttribute("data-label"); }, 1800);
      }).catch(function () { /* clipboard denied — nothing to do */ });
    }
    try {
      if (navigator.share) {
        navigator.share({
          title: btn.getAttribute("data-share-title") || "",
          text: [source, country].filter(Boolean).join(" · "),
          url: url
        }).then(function () { done("web_share"); }).catch(function (err) {
          if (!err || err.name !== "AbortError") copy();
        });
        return;
      }
      copy();
    } catch (e) { /* sharing is optional */ }
  }
  storiesEl.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest("[data-share-id]") : null;
    if (!b || !storiesEl.contains(b)) return;
    shareStory(b);
  });

  // SMA-1050: country-card summary expander. A <button>, so the SMA-566
  // whole-card handler and the link click_story handler both ignore it —
  // expanding never opens the story. Delegated (cards are re-rendered, and
  // SSR cards work once this script loads); expand_summary fires on expand
  // only, never on collapse.
  storiesEl.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest("[data-expand-summary]") : null;
    if (!b || !storiesEl.contains(b)) return;
    var body = document.getElementById(b.getAttribute("aria-controls") || "");
    if (!body) return;
    var open = b.getAttribute("aria-expanded") !== "true";
    b.setAttribute("aria-expanded", open ? "true" : "false");
    body.hidden = !open;
    if (!open) return;
    var art = b.closest("article.story");
    var link = art ? art.querySelector("h3 a") : null;
    trackEvent("expand_summary", {
      level: "country",
      source: art ? art.getAttribute("data-source") || "" : "",
      country: b.getAttribute("data-expand-country") || "",
    }, { story: link && link.href ? link.href : "" });
  });

  // SMA-849: world list-end CTA. With the map ready the view switches in
  // place and the panel returns to the top of the new country list;
  // otherwise the real /country/<slug> page loads — never a dead click.
  storiesEl.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest("[data-list-end-country]") : null;
    if (!b || !storiesEl.contains(b)) return;
    var admin = b.getAttribute("data-list-end-country");
    trackEvent("world_list_cta_click", { country: admin });
    if (!continents.length || !mapZoom || !findCountry(admin)) {
      window.location.href = "/country/" + countrySlug(admin);
      return;
    }
    selectCountry(admin, true);
    var panel = document.getElementById("panel");
    panel.scrollTop = 0;
    if (window.innerWidth <= 900) panel.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  var worldFeatures = [];

  // Country search box (SMA-393): text search over the already-loaded
  // /api/hierarchy data — no new API. Enter/pick selects via the same
  // selectCountry/selectRegion/selectContinent path as a map click.
  var searchInput = document.getElementById("countrySearch");
  var searchResultsEl = document.getElementById("searchResults");
  var searchIndex = [];   // {kind, label, sub, hay, ...ids}
  var searchMatches = [];
  var searchSel = -1;
  var searchFocusFired = false;   // SMA-599: search funnel instrumentation
  var lastNoResultQuery = "";
  // SMA-691: unified dropdown entries (places + story results), the
  // debounced story-fetch token, and recent picks for the empty state.
  var searchEntries = [];
  var searchFetchSeq = 0;
  var searchTimer = null;

  // SMA-683: search was a raw substring match over the official names, so
  // the names people actually type failed: 'usa', 'uae', 'britain',
  // 'holland', 'czech republic', 'burma', 'türkiye' all returned zero
  // results (GA: search_no_results on every search day, search_country
  // ~never). Fix = normalize both sides (case, diacritics, punctuation),
  // add an alias table keyed by admin name, and require whole-word matches
  // for <=2-char query words so 'uk' stops matching only Ukraine and 'us'
  // stops matching Russia/Austria.
  function normSearch(s) {
    return (s || "").toLowerCase().normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "") // strip combining diacritical marks
      .replace(/[^a-z0-9]+/g, " ")
      .replace(/\s+/g, " ").trim();
  }

  var SEARCH_ALIASES = {
    "United States of America": ["usa", "us", "u s a", "america"],
    "United Kingdom": ["uk", "u k", "britain", "great britain", "england",
      "scotland", "wales", "northern ireland"],
    "United Arab Emirates": ["uae", "u a e", "emirates"],
    "Netherlands": ["holland"],
    "Czechia": ["czech republic"],
    "Myanmar": ["burma"],
    "eSwatini": ["swaziland"],
    "Turkey": ["turkiye"],
    "Ivory Coast": ["cote d ivoire"],
    "Democratic Republic of the Congo": ["drc", "dr congo", "congo kinshasa"],
    "Republic of the Congo": ["congo brazzaville", "congo republic"],
    "South Korea": ["republic of korea"],
    "North Korea": ["dprk"],
    "Russia": ["russian federation"],
    "Iran": ["persia"],
    "Palestine": ["west bank", "gaza"]
  };

  function buildSearchIndex() {
    searchIndex = [];
    continents.forEach(function (c) {
      searchIndex.push({
        kind: "continent", label: c.name, sub: "",
        hay: normSearch(c.name), normLabel: normSearch(c.name), aliases: [],
        slug: c.slug
      });
      c.regions.forEach(function (r) {
        searchIndex.push({
          kind: "region", label: r.name, sub: c.name,
          hay: normSearch(r.name + " " + c.name),
          normLabel: normSearch(r.name), aliases: [],
          contSlug: c.slug, slug: r.slug
        });
        r.countries.forEach(function (ct) {
          var aliases = (SEARCH_ALIASES[ct.name] || []).map(normSearch);
          searchIndex.push({
            kind: "country", label: ct.label || ct.name, sub: r.name + " · " + c.name,
            hay: normSearch((ct.label || "") + " " + ct.name + " " + r.name +
              " " + aliases.join(" ")),
            normLabel: normSearch(ct.label || ct.name), aliases: aliases,
            admin: ct.name
          });
        });
      });
    });
  }

  function searchPick(item) {
    closeSearch();
    searchInput.value = "";
    trackEvent("search_country", { kind: item.kind, value: item.label });
    rememberSearch(item);
    if (item.kind === "country") selectCountry(item.admin, true);
    else if (item.kind === "region") selectRegion(item.contSlug, item.slug, true);
    else selectContinent(item.slug, true);
  }

  // SMA-691: story results open the story's country view (per the design
  // board, story results link to country pages) and report on their own
  // GA event so the funnel can separate place picks from story picks.
  function storyPick(story) {
    closeSearch();
    searchInput.value = "";
    trackEvent("search_story", { country: story.country || "", source: story.source || "" });
    if (story.country && findCountry(story.country)) {
      selectCountry(story.country, true);
    } else if (story.url) {
      window.open(story.url, "_blank", "noopener");
    }
  }

  function pickEntry(entry) {
    if (!entry) return;
    if (entry.type === "story") storyPick(entry.story);
    else searchPick(entry.item);
  }

  // SMA-691: recent picks for the search empty state (design board).
  function rememberSearch(item) {
    try {
      var rec = JSON.parse(localStorage.getItem("gnm_recent_searches") || "[]");
      rec = rec.filter(function (r) { return r.label !== item.label; });
      rec.unshift({
        kind: item.kind, label: item.label, admin: item.admin || null,
        contSlug: item.contSlug || null, slug: item.slug || null
      });
      localStorage.setItem("gnm_recent_searches", JSON.stringify(rec.slice(0, 5)));
    } catch (e) { /* private mode */ }
  }

  function recentSearchItems() {
    try {
      var rec = JSON.parse(localStorage.getItem("gnm_recent_searches") || "[]");
      return rec.map(function (r) {
        return searchIndex.filter(function (it) {
          return it.kind === r.kind && it.label === r.label;
        })[0];
      }).filter(Boolean);
    } catch (e) { return []; }
  }

  function closeSearch() {
    searchResultsEl.classList.add("hidden");
    searchResultsEl.innerHTML = "";
    searchInput.setAttribute("aria-expanded", "false");
    searchMatches = [];
    searchEntries = [];
    searchSel = -1;
    searchFetchSeq++;  // invalidate any in-flight story fetch
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
  }

  function paintSearchSel() {
    var items = searchResultsEl.querySelectorAll(".search-item");
    for (var i = 0; i < items.length; i++) {
      items[i].classList.toggle("active", i === searchSel);
      items[i].setAttribute("aria-selected", i === searchSel ? "true" : "false");
    }
  }

  function paintSearchList(rawQuery, storiesPending) {
    var places = searchEntries.filter(function (e) { return e.type === "place"; });
    var stories = searchEntries.filter(function (e) { return e.type === "story"; });
    var html = "";
    if (places.length) {
      html += '<li class="search-group">Places</li>' + places.map(function (e) {
        var it = e.item, i = searchEntries.indexOf(e);
        return '<li role="option" aria-selected="false">' +
          '<button type="button" class="search-item" data-i="' + i + '">' +
          esc(it.label) +
          (it.sub ? ' <span class="sub">' + esc(it.sub) + "</span>" : "") +
          '<span class="kind">' + it.kind + "</span></button></li>";
      }).join("");
    }
    if (stories.length) {
      // SMA-893: the server falls back to nearest matches when no headline
      // holds every word; say so instead of passing them off as exact.
      var near = stories[0].story.match === "near";
      // SMA-917: a typo the server repaired ('fctoryfire') names the fix.
      var suggest = near && stories[0].story.suggest;
      html += (near
        ? '<li class="search-empty">No exact match for <strong>' +
          esc((rawQuery || "").trim()) + "</strong>" +
          (suggest ? " — showing stories for <strong>" + esc(suggest) + "</strong>.</li>"
                   : " — here are the closest stories.</li>") +
          '<li class="search-group">Closest stories</li>'
        : '<li class="search-group">Stories</li>') + stories.map(function (e) {
        var s = e.story, i = searchEntries.indexOf(e);
        var meta = [s.country, s.source].filter(Boolean).join(" · ");
        var when = s.published_at ? relTime(s.published_at) : "";
        return '<li role="option" aria-selected="false">' +
          '<button type="button" class="search-item search-story" data-i="' + i + '">' +
          '<span class="story-title">' + esc(s.title) + "</span>" +
          (meta ? ' <span class="sub">' + esc(meta) + (when ? " · " + esc(when) : "") + "</span>" : "") +
          '<span class="kind">story</span></button></li>';
      }).join("");
    }
    if (!html) {
      html = storiesPending
        ? '<li class="search-empty">Searching headlines…</li>'
        : '<li class="search-empty">No matches for <strong>' +
          esc((rawQuery || "").trim()) +
          '</strong> — try a country, a region, or a topic like “election”.</li>';
    }
    searchResultsEl.innerHTML = html;
    searchResultsEl.classList.remove("hidden");
    searchInput.setAttribute("aria-expanded", "true");
  }

  function renderSearch(q) {
    var query = normSearch(q);
    if (!query) { renderSearchHome(); return; }
    searchFetchSeq++;
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
    var words = query.split(" ");
    var matches = searchIndex.filter(function (it) {
      return words.every(function (w) {
        // SMA-683: <=2-char words must match a whole haystack token, or
        // 'uk' matches Ukraine and 'us' matches Russia/Austria.
        if (w.length <= 2) return (" " + it.hay + " ").indexOf(" " + w + " ") !== -1;
        return it.hay.indexOf(w) !== -1;
      });
    });
    var rank = { country: 0, region: 1, continent: 2 };
    matches.sort(function (a, b) {
      var sa = score(a), sb = score(b);
      return (sa - sb) || (rank[a.kind] - rank[b.kind]) ||
        (a.label < b.label ? -1 : a.label > b.label ? 1 : 0);
    });
    function score(it) {
      if (it.normLabel === query) return 0;
      if (it.aliases.indexOf(query) !== -1) return 0;  // SMA-683: exact alias
      if (it.normLabel.indexOf(query) === 0) return 1;
      return 2;
    }
    searchMatches = matches.slice(0, 8);
    searchEntries = searchMatches.map(function (it) { return { type: "place", item: it }; });
    searchSel = -1;
    var wantsStories = query.replace(/ /g, "").length >= 2;
    paintSearchList(q, wantsStories);
    // SMA-691: story results arrive async; only a query with neither
    // places nor stories counts as a no-result search.
    if (wantsStories) {
      var seq = searchFetchSeq;
      searchTimer = setTimeout(function () {
        fetch("/api/search?q=" + encodeURIComponent(q.trim()) + "&limit=6")
          .then(function (r) { return r.json(); })
          .then(function (stories) {
            if (seq !== searchFetchSeq) return;  // query moved on
            stories = (stories || []).slice(0, 6);
            // SMA-893: near-match fallbacks are still a dead end for GA.
            var exact = stories.length && stories[0].match !== "near";
            if (!exact && !searchMatches.length) {
              // SMA-599: fire once per distinct query so GA can separate
              // "never tried" from "tried and failed".
              if (lastNoResultQuery !== query) {
                lastNoResultQuery = query;
                trackEvent("search_no_results", { query: query.slice(0, 40) });
              }
            }
            if (stories.length) {
              searchEntries = searchEntries.concat(stories.map(function (s) {
                return { type: "story", story: s };
              }));
              searchSel = -1;
              paintSearchList(q);
            } else if (!searchMatches.length) {
              paintSearchList(q);
            }
          })
          .catch(function () {
            // Places remain usable on their own; just clear the
            // "searching" placeholder if nothing else is showing.
            if (seq === searchFetchSeq && !searchEntries.length) paintSearchList(q);
          });
      }, 220);
    }
  }

  // SMA-691: empty-query state from the design board — recent picks,
  // then the most-covered places.
  function renderSearchHome() {
    searchFetchSeq++;
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
    // SMA-997: a tap before /api/hierarchy lands used to close the list —
    // the visitor saw nothing and left. Say it is loading; the index-build
    // paths below repaint once places are ready (searchRefreshIfFocused).
    if (!searchIndex.length) {
      searchEntries = [];
      searchResultsEl.innerHTML = '<li class="search-empty">Loading places…</li>';
      searchResultsEl.classList.remove("hidden");
      searchInput.setAttribute("aria-expanded", "true");
      return;
    }
    var recents = recentSearchItems();
    var popular = searchIndex
      .filter(function (it) { return it.kind === "country"; })
      .sort(function (a, b) {
        return (hierarchyStoryCount(b.admin) - hierarchyStoryCount(a.admin));
      })
      .slice(0, 6);
    searchEntries = [];
    // SMA-997: say what the box does before the visitor has to guess.
    var html = '<li class="search-hint">Tap a country to jump there — or type a country, ' +
      'region or topic (e.g. “election”).</li>';
    if (recents.length) {
      html += '<li class="search-group">Recent</li>' + recents.map(function (it) {
        var i = searchEntries.length;
        searchEntries.push({ type: "place", item: it });
        return '<li role="option" aria-selected="false">' +
          '<button type="button" class="search-item" data-i="' + i + '">' +
          esc(it.label) +
          (it.sub ? ' <span class="sub">' + esc(it.sub) + "</span>" : "") +
          '<span class="kind">' + it.kind + "</span></button></li>";
      }).join("");
    }
    html += '<li class="search-group">Popular places</li>' + popular.map(function (it) {
      var i = searchEntries.length;
      searchEntries.push({ type: "place", item: it });
      return '<li role="option" aria-selected="false">' +
        '<button type="button" class="search-item" data-i="' + i + '">' +
        esc(it.label) +
        (it.sub ? ' <span class="sub">' + esc(it.sub) + "</span>" : "") +
        '<span class="kind">' + hierarchyStoryCount(it.admin) + " stories</span></button></li>";
    }).join("");
    searchSel = -1;
    searchMatches = [];
    searchResultsEl.innerHTML = html;
    searchResultsEl.classList.remove("hidden");
    searchInput.setAttribute("aria-expanded", "true");
  }

  // SMA-997: repaint an open box once the index exists (early focus or
  // typing before the hierarchy arrived).
  function searchRefreshIfFocused() {
    if (document.activeElement === searchInput) renderSearch(searchInput.value);
  }

  // SMA-997: the "( / )" shortcut hint means nothing on touch and pushed
  // the useful words out of the narrow mobile box.
  try {
    if (window.matchMedia && window.matchMedia("(pointer: coarse)").matches) {
      searchInput.placeholder = searchInput.placeholder.replace(/\s*\( \/ \)\s*$/, "");
    }
  } catch (e) { /* keep the default placeholder */ }

  function hierarchyStoryCount(admin) {
    var n = 0;
    continents.forEach(function (c) {
      c.regions.forEach(function (r) {
        r.countries.forEach(function (ct) { if (ct.name === admin) n = ct.stories || 0; });
      });
    });
    return n;
  }

  // SMA-599: funnel denominator — search_country only fires on a pick, so
  // without a focus event "nearly unused" was indistinguishable from
  // "invisible". Fire once per page load on first focus.
  searchInput.addEventListener("focus", function () {
    searchInput.classList.remove("attract"); // SMA-625: attention pulse ends at first use
    if (!searchFocusFired) {
      searchFocusFired = true;
      trackEvent("search_focus", {});
    }
    // SMA-691: focusing an empty box opens the home state (recent +
    // popular places) from the design board.
    if (!searchInput.value) renderSearchHome();
  });

  // SMA-599: "/" focuses search from anywhere (unless already typing).
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
    e.preventDefault();
    searchInput.focus();
  });

  searchInput.addEventListener("input", function () { renderSearch(searchInput.value); });

  searchInput.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      searchInput.value = "";
      closeSearch();
      return;
    }
    if (searchResultsEl.classList.contains("hidden")) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      var n = searchEntries.length;
      if (!n) return;
      searchSel = e.key === "ArrowDown"
        ? (searchSel + 1) % n
        : (searchSel - 1 + n) % n;
      paintSearchSel();
    } else if (e.key === "Enter") {
      e.preventDefault();
      pickEntry(searchEntries[searchSel >= 0 ? searchSel : 0]);
    }
  });

  searchResultsEl.addEventListener("click", function (e) {
    var btn = e.target && e.target.closest ? e.target.closest(".search-item") : null;
    if (!btn) return;
    pickEntry(searchEntries[parseInt(btn.getAttribute("data-i"), 10)]);
  });

  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest(".search-wrap") : null;
    if (!searchResultsEl.classList.contains("hidden") && !t) {
      closeSearch();
    }
  });

  // SMA-599: build the search index from the hierarchy alone, as soon as
  // it arrives. Previously search stayed dead until the 820KB geojson in
  // the Promise.all below also landed (the boot chain SMA-589 decoupled
  // for the hook/headlines), so early visitors could not search at all.
  // The boot handler below re-sets the same data — this is idempotent.
  fetch("/api/hierarchy" + (I18N ? "?lang=" + encodeURIComponent(I18N.lang) : "")).then(function (r) { return r.json(); })
    .then(function (d) {
      if (!continents.length) continents = d.continents;
      if (!searchIndex.length) { buildSearchIndex(); drawNav(); searchRefreshIfFocused(); }
    })
    .catch(function () { /* the boot Promise.all below retries */ });

  Promise.all([
    fetch("/api/hierarchy" + (I18N ? "?lang=" + encodeURIComponent(I18N.lang) : "")).then(function (r) { return r.json(); }),
    fetch("/static/data/countries-110m.geojson").then(function (r) { return r.json(); })
  ]).then(function (res) {
    continents = res[0].continents;
    worldFeatures = res[1].features;
    var hadIndex = searchIndex.length > 0;
    buildSearchIndex();
    if (!hadIndex) searchRefreshIfFocused(); // SMA-997
    drawMap();
    drawNav();
    // SMA-927: a homepage strip painted before the hierarchy arrived used
    // raw admin names; repaint with display labels (counts are cached).
    if (followStrip && !followStrip.classList.contains("hidden")) renderFollowStrip();
    // SMA-399 deep link: a /country/<slug> load boots straight into that
    // country's view (map zoom + story panel). The server injects
    // window.GNM_INITIAL_COUNTRY for those loads; the pathname fallback
    // covers in-app history entries. SMA-511 adds the same for
    // /region/<slug> via window.GNM_INITIAL_REGION ([contSlug, regionSlug]).
    var initialCountry = window.GNM_INITIAL_COUNTRY || null;
    var initialRegion = window.GNM_INITIAL_REGION || null;
    if (!initialCountry) {
      var pm = /^\/country\/([a-z0-9-]+)\/?$/.exec(window.location.pathname || "");
      if (pm) {
        var want = pm[1];
        continents.forEach(function (c) {
          c.regions.forEach(function (r) {
            r.countries.forEach(function (ct) {
              if (countrySlug(ct.name) === want) initialCountry = ct.name;
            });
          });
        });
      }
    }
    if (!initialRegion) {
      var rpm = /^\/region\/([a-z0-9-]+)\/?$/.exec(window.location.pathname || "");
      if (rpm) {
        var rwant = rpm[1];
        continents.forEach(function (c) {
          c.regions.forEach(function (r) {
            if (r.slug === rwant) initialRegion = [c.slug, r.slug];
          });
        });
      }
    }
    // SMA-898: on phones a deep-link landing (e.g. a shared /country/cambodia)
    // left the first story at or below the fold under the nav, map and chips
    // (390x844: card top at 835px; 360x640: 285px below), so visitors who came
    // for that country's stories had to find them by scrolling. Deep-link
    // boot renders now get the same mobile panel scroll as a post-boot
    // selection. The world boot render (/) stays unscrolled (SMA-689).
    // SMA-851: decided now, before the return_visit fetch below sets
    // returnVisitFired, so the deep-link render knows to show the badge.
    var deepLinkReturn = (initialCountry || initialRegion) && isReturnLoad();
    if (initialCountry && findCountry(initialCountry)) {
      deepLinkBadgePending = deepLinkReturn;
      selectCountry(initialCountry, true);
      pendingPanelScroll = "deeplink";
    }
    else if (initialRegion && findRegion(initialRegion[0], initialRegion[1])) {
      // SMA-688: selectRegion() now sets /region/<slug> itself (adopting
      // this deep-link entry via replaceState), so no restore call needed.
      deepLinkBadgePending = deepLinkReturn;
      selectRegion(initialRegion[0], initialRegion[1], true);
      pendingPanelScroll = "deeplink";
    }
    else startWorldHeadlinesOnce();
    // SMA-688: boot routing adopted the landing history entry (navKey set
    // by the boot select, or the world view); from here on, view changes
    // push new entries so Back steps through views.
    navBooted = true;
    if (navKey === null) navKey = "world";
    // SMA-657: deep-link landings never load world headlines, so
    // updateFreshBadge() never runs for them — fire return_visit here from a
    // lightweight top-headlines fetch (event only; SMA-851: the deep-link
    // badge is shown by renderStories() from the country/region list's own
    // NEW cards, via deepLinkBadgePending). lastVisitTs is the session copy, so this must
    // run regardless of the stampVisit() below overwriting the stored value.
    if ((initialCountry || initialRegion) && lastVisitTs > 0 && !returnVisitFired) {
      fetch("/api/top-headlines?limit=15")
        .then(function (r) { return r.json(); })
        .then(function (items) { fireReturnVisit(items, false); })
        .catch(function () { fireReturnVisit(null, false); });
    }
    // SMA-524: stamp the visit on every page load, including deep links —
    // loadWorldHeadlines() also stamps via updateFreshBadge(), so world loads
    // are covered either way; lastVisitTs (session copy) is untouched, so
    // NEW-dot math still uses the previous visit's timestamp.
    stampVisit();
    refreshStatus();
    setInterval(refreshStatus, 60000);
  }).catch(function (err) {
    // SMA-589: if world headlines already loaded independently of the map
    // data, don't wipe them out for a map-only failure.
    if (!worldHeadlinesStarted) {
      storiesEl.innerHTML = '<p class="hint">Failed to load the map. Please reload the page.</p>';
    }
    console.error(err);
  });

  // SMA-1070: installable PWA. The worker only caches /static/* assets (see
  // /sw.js); it is registered after load so it never competes with the
  // first headline fetch, and only on secure origins (https or localhost).
  if ("serviceWorker" in navigator &&
      (location.protocol === "https:" || location.hostname === "localhost" ||
       location.hostname === "127.0.0.1")) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () {});
    });
  }
})();
