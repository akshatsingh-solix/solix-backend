/*! MarkHub tag for www.solix.com: product-interest tracking and form linking, under the site's CookieYes consent.
 *
 * Loaded by one Google Tag Manager "Custom HTML" tag on All Pages:
 *   <script src="https://<markhub-api-host>/api/markhub.js" async></script>
 *
 * Consent: follows the CookieYes banner already on solix.com. Nothing is tracked and no identifier is stored until
 * the visitor accepts the "Analytics" category; withdrawing it later stops tracking and removes the identifier.
 * MarkHub shows no banner of its own (markhubConfig.ownBanner = true turns one on, for a site without a consent tool).
 *
 * Before consent nothing is written to the browser (except markhub_internal, which staff set on purpose with
 * ?solix_internal=1). Global Privacy Control: the visitor's network is never looked up with third-party providers.
 *
 * After consent: an anonymous visitor id (renewed after 13 months), and the same journey the prototype site records:
 * page views, engaged reading (45s active, with the seconds), deep scroll (75%), demo/contact/trial clicks (by kind),
 * pricing interest, site searches (?s=), resource views, PDF downloads (by file), lead-form views and the visitor
 * pressing send on a form, batched to /api/track. Every beacon carries the site's host and origin, so MarkHub keeps
 * www.solix.com journeys apart from the prototype's and links each step to the page on www.solix.com.
 *
 * Content tagging: each page view carries the page's WordPress post type and categories/tags (window.markhubPage,
 * printed by the MarkHub plugin; else read from the <body> classes), so MarkHub types and maps pages it has not
 * mapped yet. Jessica (the nextlevel.ai assistant): when a conversation starts, the tag records Jessica's user and
 * session id (chat_start), which is how a lead nextlevel.ai later sends to MarkHub joins this visitor's journey.
 * The theme can also pass the widget's own events: callbacks.onAnalyticsEvent -> window.markhub.jessicaEvent.
 * Adds a hidden "markhub_visitor_id" field to every form, so the WordPress plugin can link the submission to the
 * visitor's browsing. ?solix_internal=1 marks this browser as Solix staff (kept out of every metric).
 *
 * Sandbox / staging copies (an IP-address host, localhost, or a host named sandbox/staging/dev/test/uat/qa/preview):
 * MarkHub flags their traffic as test traffic, never as prospects. A WordPress installed in a sub-folder
 * (http://10.0.0.5/solix.com/) is detected from its REST API link, and paths are sent relative to it, so product
 * mapping works as on the live site. If CookieYes doesn't load on such a copy, the tag shows its own small consent
 * banner there (never on the live site), so tracking can still be tested.
 *
 * Optional settings, before this script loads:
 *   window.markhubConfig = { api: "https://...", ownBanner: false, basePath: "/solix.com", testSite: false }
 */
(function () {
  "use strict";
  if (window.markhub && window.markhub.loaded) return;

  var TAG_VERSION = "2.1.0";
  var cfg = window.markhubConfig || {};
  var script = document.currentScript || document.querySelector('script[src*="/api/markhub.js"]');
  var API = (cfg.api || (script && script.src ? script.src.replace(/\/api\/markhub\.js.*$/, "") : "")).replace(/\/$/, "");
  var PRIVACY = cfg.privacyUrl || "/privacy-policy/";
  var CONSENT_KEY = "markhub-consent"; // "all" | "essential"
  var VID_KEY = "markhub_vid";
  var SESSION_KEY = "markhub_session";
  var TOUCH_KEY = "markhub_touch";
  var INTERNAL_KEY = "markhub_internal";
  var SESSION_IDLE_MS = 30 * 60 * 1000;

  // --- sandbox / sub-folder installs -------------------------------------------------------------------------------
  var TEST_HOST_RX = /(^|[.-])(sandbox|staging|stage|stg|dev|test|uat|qa|preview|local)([.-]|\d|$)/i;
  var testSite = cfg.testSite === true || location.hostname === "localhost" || /^[\d.]+$|:/.test(location.hostname) ||
    TEST_HOST_RX.test(location.hostname);
  // WordPress in a sub-folder: <link rel="https://api.w.org/" href="http://10.0.0.5/solix.com/wp-json/"> gives "/solix.com".
  var BASE = (function () {
    if (typeof cfg.basePath === "string") return cfg.basePath.replace(/\/+$/, "");
    try {
      var l = document.querySelector('link[rel="https://api.w.org/"]');
      if (l && l.href) return new URL(l.href, location.href).pathname.replace(/\/wp-json\/?$/, "").replace(/\/+$/, "");
    } catch (e) { /* no base */ }
    return "";
  })();
  function sitePath(p) {
    p = p || "/";
    if (BASE && (p === BASE || p.indexOf(BASE + "/") === 0)) p = p.slice(BASE.length) || "/";
    return p;
  }
  var FLUSH_MS = 4000;
  var VID_MAX_AGE_MS = 395 * 24 * 3600 * 1000; // 13 months: a new anonymous id after that (CNIL guidance)

  // --- storage that never throws (private windows, blocked storage) ---------------------------------------------
  function get(area, k) { try { return window[area].getItem(k); } catch (e) { return null; } }
  function set(area, k, v) { try { window[area].setItem(k, v); } catch (e) { /* ignore */ } }
  function del(area, k) { try { window[area].removeItem(k); } catch (e) { /* ignore */ } }

  function uid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = (Math.random() * 16) | 0;
      return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
    });
  }

  // --- consent --------------------------------------------------------------------------------------------------
  // www.solix.com already asks through its CookieYes banner: MarkHub follows that choice (the "Analytics" category)
  // and shows nothing of its own. Its own banner below is only for a site without a consent tool, and only when
  // markhubConfig.ownBanner is true.
  var gpc = navigator.globalPrivacyControl === true;
  var cmp = null; // "cookieyes" once detected

  function cookieYes() {
    try {
      if (typeof window.getCkyConsent === "function") {
        var c = window.getCkyConsent();
        if (c && c.categories) return { done: !!c.isUserActionCompleted, analytics: c.categories.analytics === true };
      }
    } catch (e) { /* fall through to the cookie */ }
    var m = document.cookie.match(/(?:^|;\s*)cookieyes-consent=([^;]*)/);
    if (!m) return null;
    var v = decodeURIComponent(m[1]);
    return { done: /action:yes/.test(v), analytics: /analytics:yes/.test(v) };
  }

  function consent() {
    if (cmp === "cookieyes") {
      var c = cookieYes();
      if (!c) return null;
      return c.analytics ? "all" : c.done ? "essential" : null;
    }
    return get("localStorage", CONSENT_KEY) || (gpc ? "essential" : null);
  }
  function granted() { return consent() === "all"; }

  function announce(value) {
    if (cmp) return; // the consent tool updates Google Consent Mode and GTM itself
    var analytics = value === "all" ? "granted" : "denied";
    window.dataLayer = window.dataLayer || [];
    window.dataLayer.push({ event: "markhub_consent", analytics: analytics });
    if (typeof window.gtag === "function") {
      window.gtag("consent", "update", { analytics_storage: analytics, ad_storage: analytics, ad_user_data: analytics, ad_personalization: analytics });
    }
  }

  function choose(value) {
    set("localStorage", CONSENT_KEY, value);
    if (value !== "all") {
      del("localStorage", VID_KEY);
      del("sessionStorage", SESSION_KEY);
      del("sessionStorage", TOUCH_KEY);
      queue = [];
    }
    hideBanner();
    announce(value);
    if (value === "all") start();
  }

  var banner;
  function hideBanner() { if (banner && banner.parentNode) banner.parentNode.removeChild(banner); banner = null; }
  function showBanner() {
    if (banner || !document.body) return;
    banner = document.createElement("div");
    banner.setAttribute("role", "dialog");
    banner.setAttribute("aria-live", "polite");
    banner.setAttribute("aria-label", "Cookie preferences");
    banner.id = "markhub-consent";
    banner.innerHTML =
      '<style>#markhub-consent{position:fixed;left:16px;right:16px;bottom:16px;z-index:2147483000;max-width:720px;margin:0 auto;' +
      "background:#0b1f3a;color:#fff;border-radius:10px;box-shadow:0 8px 30px rgba(0,0,0,.25);padding:16px 18px;font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;" +
      "display:flex;flex-wrap:wrap;gap:12px;align-items:center}" +
      "#markhub-consent p{margin:0;flex:1 1 320px}#markhub-consent a{color:#9cc7ff;text-decoration:underline}" +
      "#markhub-consent .mh-b{display:flex;gap:8px;flex-wrap:wrap}" +
      "#markhub-consent button{font:inherit;cursor:pointer;border-radius:6px;padding:8px 14px;border:1px solid #9cc7ff}" +
      "#markhub-consent .mh-a{background:#fff;color:#0b1f3a;border-color:#fff;font-weight:600}" +
      "#markhub-consent .mh-e{background:transparent;color:#fff}</style>" +
      "<p>We use cookies to understand which solutions interest you and to improve our site. " +
      'Essential cookies are always on. <a href="' + PRIVACY + '">Privacy policy</a></p>' +
      '<div class="mh-b"><button type="button" class="mh-e">Essential only</button>' +
      '<button type="button" class="mh-a">Accept analytics</button></div>';
    banner.querySelector(".mh-a").addEventListener("click", function () { choose("all"); });
    banner.querySelector(".mh-e").addEventListener("click", function () { choose("essential"); });
    document.body.appendChild(banner);
  }

  // --- identity, session, context --------------------------------------------------------------------------------
  // Stored as "<id>.<created, base 36 ms>" so the id can be renewed after 13 months; only <id> is sent.
  function visitorId() {
    if (!granted()) return null;
    var raw = get("localStorage", VID_KEY) || "", now = Date.now(), dot = raw.lastIndexOf(".");
    var id = dot > 0 ? raw.slice(0, dot) : raw;
    var born = dot > 0 ? parseInt(raw.slice(dot + 1), 36) : (raw ? now : NaN); // an undated id from tag 1.x: date it now
    if (!id || !(born > 0) || now - born > VID_MAX_AGE_MS || born > now + 864e5) { id = uid(); born = now; }
    var stored = id + "." + born.toString(36);
    if (stored !== raw) set("localStorage", VID_KEY, stored);
    return id;
  }

  function sessionId() {
    var s = null, now = Date.now();
    try { s = JSON.parse(get("sessionStorage", SESSION_KEY) || "null"); } catch (e) { s = null; }
    if (!s || now - s.last > SESSION_IDLE_MS) s = { id: uid(), last: now, fresh: true };
    else s.fresh = false;
    s.last = now;
    set("sessionStorage", SESSION_KEY, JSON.stringify({ id: s.id, last: s.last }));
    return s;
  }

  // Where the visitor came from: read on the landing page and kept in memory; saved for the session (so later pages
  // know the landing page) only once Analytics is accepted.
  function referrerOrigin() {
    // Only the referring site and path: a full URL's query string can carry personal data.
    try {
      if (!document.referrer) return "";
      var r = new URL(document.referrer);
      return r.host === location.host ? "" : (r.origin + r.pathname).slice(0, 300);
    } catch (e) { return ""; }
  }
  var touch = (function () {
    var t = null;
    try { t = JSON.parse(get("sessionStorage", TOUCH_KEY) || "null"); } catch (e) { t = null; }
    if (t) return t;
    t = { landing: sitePath(location.pathname), referrer: referrerOrigin() };
    var p = new URLSearchParams(location.search);
    ["utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"].forEach(function (k) { if (p.get(k)) t[k] = p.get(k).slice(0, 120); });
    return t;
  })();
  function saveTouch() { set("sessionStorage", TOUCH_KEY, JSON.stringify(touch)); }

  // Staff: ?solix_internal=1 marks this browser as Solix's own (kept out of every MarkHub metric), ?solix_internal=0
  // clears it. Signing in to MarkHub can't mark it here: www.solix.com has its own browser storage.
  var internalFlag = (location.search.match(/[?&]solix_internal=([01])\b/) || [])[1];
  if (internalFlag === "1") set("localStorage", INTERNAL_KEY, "1");
  else if (internalFlag === "0") del("localStorage", INTERNAL_KEY);

  function context() {
    var c = {};
    for (var k in touch) if (touch[k]) c[k] = touch[k];
    c.lang = (document.documentElement.lang || "en").slice(0, 8);
    c.site = location.host;
    c.origin = (location.origin + BASE).slice(0, 200); // where this site's pages live, for links in MarkHub
    c.v = TAG_VERSION;
    if (testSite) c.test = 1;
    if (gpc) c.gpc = 1; // Global Privacy Control: no third-party lookup of the visitor's network
    if (get("localStorage", INTERNAL_KEY) === "1") c.internal = 1;
    return c;
  }

  // --- event queue -----------------------------------------------------------------------------------------------
  var queue = [], timer = null, session = null;

  function send(body, beacon) {
    if (!API) return;
    var url = API + "/api/track", data = JSON.stringify(body);
    if (beacon && navigator.sendBeacon && navigator.sendBeacon(url, new Blob([data], { type: "text/plain" }))) return;
    try { fetch(url, { method: "POST", body: data, headers: { "Content-Type": "text/plain" }, keepalive: true, mode: "cors", credentials: "omit" }); } catch (e) { /* ignore */ }
  }

  function flush(beacon) {
    if (timer) { clearTimeout(timer); timer = null; }
    var vid = visitorId();
    if (!vid || !queue.length) { queue = []; return; }
    var batch = queue.splice(0, 20);
    send({ visitor_id: vid, session_id: (session || sessionId()).id, context: context(), events: batch }, beacon);
    if (queue.length) flush(beacon);
  }

  function track(type, meta, path) {
    if (!granted()) return;
    var ev = { type: type, path: path || sitePath(location.pathname) };
    if (meta) ev.meta = meta;
    queue.push(ev);
    if (!timer) timer = setTimeout(function () { timer = null; flush(true); }, FLUSH_MS);
    if (queue.length >= 20) flush(true);
  }

  // --- what gets tracked -----------------------------------------------------------------------------------------
  var CTA_RX = /\/(products\/request-demo|company\/contact-sales|company\/contact-us)\b|free-trial|get-started|request-demo|contact-sales|\/ai\/signup\b|\/signup\b/i;
  var PRICING_RX = /\/pricing\b|[?&#]pricing\b/i;
  // The kind of call to action, as the prototype names them: demo, trial or contact.
  function ctaKind(href) {
    if (/request-demo|demo/i.test(href)) return "demo";
    if (/free-trial|get-started|signup/i.test(href)) return "trial";
    return "contact";
  }
  var LEAD_FORM_RX = /demo_email|cts_email|new_email|email/;
  var started = false;

  function stampForms() {
    var vid = visitorId();
    if (!vid) return;
    var forms = document.getElementsByTagName("form");
    for (var i = 0; i < forms.length; i++) {
      var f = forms[i], input = f.querySelector('input[name="markhub_visitor_id"]');
      if (!input) {
        input = document.createElement("input");
        input.type = "hidden";
        input.name = "markhub_visitor_id";
        f.appendChild(input);
      }
      input.value = vid;
    }
  }

  function watchForms() {
    var seen = [];
    var forms = document.getElementsByTagName("form");
    for (var i = 0; i < forms.length; i++) {
      var f = forms[i];
      var names = Array.prototype.map.call(f.querySelectorAll("input[name]"), function (x) { return x.name; }).join(" ");
      if (!LEAD_FORM_RX.test(names) || /search/i.test(f.className + " " + (f.id || ""))) continue;
      seen.push(f);
    }
    if (!seen.length) return;
    if (!("IntersectionObserver" in window)) { track("form_view", { form: seen[0].id || seen[0].name || "form" }); return; }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (e.isIntersecting) { track("form_view", { form: e.target.id || e.target.getAttribute("name") || "form" }); io.unobserve(e.target); }
      });
    }, { threshold: 0.4 });
    seen.forEach(function (f) { io.observe(f); });
  }

  function watchReading() {
    var active = 0, last = Date.now(), engagedSent = false, scrollSent = false;
    function bump() { last = Date.now(); }
    ["mousemove", "keydown", "scroll", "touchstart"].forEach(function (e) { window.addEventListener(e, bump, { passive: true }); });
    var tick = setInterval(function () {
      if (document.visibilityState === "visible" && Date.now() - last < 15000) active += 5;
      if (!engagedSent && active >= 45) { engagedSent = true; track("engaged", { seconds: String(active) }); }
      if (engagedSent && scrollSent) clearInterval(tick);
    }, 5000);
    window.addEventListener("scroll", function () {
      if (scrollSent) return;
      var h = document.documentElement, depth = (h.scrollTop + window.innerHeight) / Math.max(h.scrollHeight, 1);
      if (depth >= 0.75) { scrollSent = true; track("deep_scroll"); }
    }, { passive: true });
  }

  // --- content tagging ----------------------------------------------------------------------------------------------
  // What WordPress knows about this page: post type and categories/tags. From the MarkHub plugin (window.markhubPage)
  // when it is installed, else from the classes WordPress puts on <body> (single-<post type>, page-id-<n>).
  function pageContext() {
    var out = {}, mp = window.markhubPage;
    if (mp && typeof mp === "object") {
      if (mp.type) out.wp = String(mp.type).slice(0, 40);
      var terms = [].concat(mp.categories || [], mp.tags || [], mp.terms || []).filter(Boolean).join(", ");
      if (terms) out.terms = terms.slice(0, 190);
      return out;
    }
    var cls = (document.body && document.body.className) || "";
    var m = cls.match(/(?:^|\s)single-(?!format-)([a-z0-9_-]+)/);
    if (m) out.wp = m[1].slice(0, 40);
    else if (/(?:^|\s)page-id-\d+/.test(cls)) out.wp = "page";
    return out;
  }

  // --- Jessica, the AI assistant (nextlevel.ai AI Agents widget) -----------------------------------------------------
  var jessicaSeen = "", jessicaTimer = null;
  function jessicaIds() {
    var w = window.AiAgentsWebWidget, ids = {};
    if (!w) return ids;
    try { var u = typeof w.getUserId === "function" ? w.getUserId() : null; if (u) ids.jessica_user = String(u).slice(0, 120); } catch (e) { /* ignore */ }
    try {
      var si = typeof w.getActiveSession === "function" ? w.getActiveSession() : null;
      if (si && typeof si === "object") {
        var sid = si.session_id || si.sessionId || si.room_name || si.roomName || si.room || si.id;
        if (sid) ids.jessica_session = String(sid).slice(0, 120);
        if (si.agent_id || si.agentId) ids.agent = String(si.agent_id || si.agentId).slice(0, 80);
      } else if (typeof si === "string") ids.jessica_session = si.slice(0, 120);
    } catch (e) { /* ignore */ }
    return ids;
  }
  function jessicaStarted() {
    var ids = jessicaIds(), key = (ids.jessica_session || "") + "|" + (ids.jessica_user || "");
    if (key === "|" || key === jessicaSeen) return;
    jessicaSeen = key;
    track("chat_start", ids);
    flush(true);
  }
  // Works with no change to the widget: checks every few seconds whether a conversation is running.
  function watchJessica() {
    if (jessicaTimer) return;
    jessicaTimer = setInterval(function () {
      if (!started) return;
      var w = window.AiAgentsWebWidget;
      try { if (w && typeof w.isRoomActive === "function" && w.isRoomActive()) jessicaStarted(); } catch (e) { /* ignore */ }
    }, 4000);
  }
  // The widget's own events, passed on by the theme (callbacks.onAnalyticsEvent): opened, started, closed. The widget
  // calls back with one object, { event: "ai_widget_...", event_name: "DYNAMIC_WIDGET_STARTED", ... }; a bare name
  // works too.
  function jessicaEvent(ev) {
    if (!started) return;
    var name = ev && typeof ev === "object" ? (ev.event_name || ev.event || "") : ev;
    name = String(name || "").toUpperCase();
    if (/OPENED|CHAT_BUTTON_PRESSED/.test(name)) track("chat_open", { widget: /STATIC/.test(name) ? "static" : "dynamic" });
    else if (/STARTED|RECONNECTED/.test(name)) setTimeout(jessicaStarted, 1500);
    else if (/DYNAMIC_WIDGET_CLOSED/.test(name)) { jessicaStarted(); track("chat_close"); }
  }

  var wired = false;
  var lastSent = { form: null, at: 0 };
  var lastSearch = { q: null, at: 0 };

  // The header search box (form.searchform, field "s"). On www.solix.com its button hands the words to the Jessica
  // assistant instead of opening a results page, so the search is recorded here, when it is asked.
  function searched(f) {
    var input = f && f.querySelector ? f.querySelector('input[name="s"]') : null;
    var q = input && input.value ? input.value.trim().slice(0, 120) : "";
    var now = Date.now();
    if (!q || (lastSearch.q === q && now - lastSearch.at < 3000)) return;
    lastSearch = { q: q, at: now };
    track("search", { q: q });
  }

  // The visitor pressed send on a lead form: a journey step (no points; the WordPress plugin's copy of the accepted
  // submission is what scores). Sent at once, since a full-page form leaves the page.
  function formSent(f) {
    if (!f || f.tagName !== "FORM") return;
    var names = Array.prototype.map.call(f.querySelectorAll("input[name]"), function (x) { return x.name; }).join(" ");
    if (!LEAD_FORM_RX.test(names) || /search/i.test(f.className + " " + (f.id || ""))) return;
    var id = f.id || f.getAttribute("name") || "form", now = Date.now();
    if (lastSent.form === f && now - lastSent.at < 3000) return; // the click and the submit of one send
    lastSent = { form: f, at: now };
    track("form_submit", { form: id.slice(0, 60) });
    flush(true);
  }

  function start() {
    if (started || !granted()) return;
    started = true;
    saveTouch();
    session = sessionId();
    if (session.fresh) track("session_start");
    var here = sitePath(location.pathname), title = (document.title || "").slice(0, 150);
    var view = { title: title }, pc = pageContext();
    if (pc.wp) view.wp = pc.wp;
    if (pc.terms) view.terms = pc.terms;
    track(/^\/resources\//.test(here) ? "resource_view" : "page_view", view);
    watchJessica();
    // WordPress site search lands on /?s=<query>: the words a visitor searched are a journey step of their own.
    var q = new URLSearchParams(location.search).get("s");
    if (q && q.trim()) { lastSearch = { q: q.trim().slice(0, 120), at: Date.now() }; track("search", { q: lastSearch.q }); }
    if (PRICING_RX.test(here)) track("pricing_intent", { title: title });
    stampForms();
    if (wired) return; // consent withdrawn and given again: the listeners below are already in place
    wired = true;
    watchForms();
    watchReading();
    document.addEventListener("submit", function (e) {
      if (!started) return;
      if (e.target && e.target.querySelector && e.target.querySelector('input[name="s"]')) { searched(e.target); return; }
      stampForms();
      formSent(e.target);
    }, true);
    // Most solix.com forms are sent by jQuery from a button click, without a submit event.
    document.addEventListener("click", function (e) {
      var b = e.target && e.target.closest ? e.target.closest('button, input[type="submit"], input[type="button"], a[role="button"], .search-btn-pop') : null;
      var f = b && b.closest ? b.closest("form") : null;
      if (!f || !started) return;
      if (f.querySelector('input[name="s"]')) { searched(f); return; }
      var t = (b.getAttribute("type") || "").toLowerCase();
      if (t === "submit" || /submit|send|download|request|register|subscribe|get started|sign up/i.test((b.value || b.textContent || "").trim())) formSent(f);
    }, true);
    document.addEventListener("click", function (e) {
      var a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
      if (!a) return;
      var href = a.getAttribute("href") || "";
      if (CTA_RX.test(href)) track("cta_click", { cta: ctaKind(href), label: (a.textContent || "").trim().slice(0, 60), to: href.slice(0, 150) });
      else if (PRICING_RX.test(href)) track("pricing_intent", { label: (a.textContent || "").trim().slice(0, 60), to: href.slice(0, 150) });
      else if (/\.pdf(\?|#|$)/i.test(href)) {
        // The file's own path (/documents/<kind>/<slug>.pdf) is what the page map knows the product of.
        var filePath = "";
        try { filePath = sitePath(new URL(href, location.href).pathname); } catch (err) { filePath = ""; }
        track("resource_download", { file: href.slice(0, 150) }, filePath || undefined);
      }
    }, true);
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") flush(true); });
    window.addEventListener("pagehide", function () { flush(true); });
  }

  function stop() {
    started = false;
    queue = [];
    del("localStorage", VID_KEY);
    del("sessionStorage", SESSION_KEY);
    del("sessionStorage", TOUCH_KEY);
    var inputs = document.querySelectorAll('input[name="markhub_visitor_id"]');
    for (var i = 0; i < inputs.length; i++) inputs[i].parentNode.removeChild(inputs[i]);
  }

  function useCookieYes() {
    cmp = "cookieyes";
    // Accept / Reject / Customise in the CookieYes banner, now or later in the session.
    document.addEventListener("cookieyes_consent_update", function (e) {
      var accepted = (e && e.detail && e.detail.accepted) || [];
      if (accepted.indexOf("analytics") !== -1) start();
      else stop();
    });
    if (granted()) start();
  }

  // A browser marked internal tells the form plugin so, with or without analytics consent: it identifies no one,
  // it only keeps Solix's own test submissions out of the numbers.
  function stampInternal() {
    if (get("localStorage", INTERNAL_KEY) !== "1") return;
    var forms = document.getElementsByTagName("form");
    for (var i = 0; i < forms.length; i++) {
      if (forms[i].querySelector('input[name="markhub_internal"]')) continue;
      var input = document.createElement("input");
      input.type = "hidden";
      input.name = "markhub_internal";
      input.value = "1";
      forms[i].appendChild(input);
    }
  }

  function boot() {
    stampInternal();
    document.addEventListener("submit", stampInternal, true);
    document.addEventListener("click", stampInternal, true); // AJAX forms are sent from a button click, not a submit
    // A sandbox without CookieYes where the visitor already answered MarkHub's own banner: no 10-second wait.
    if (cfg.ownBanner !== true && testSite && get("localStorage", CONSENT_KEY) && !cookieYes()) { useOwnBanner(); return; }
    if (cfg.ownBanner !== true) {
      // CookieYes loads asynchronously: its cookie or API is usually there at once, otherwise wait for it.
      if (cookieYes() || typeof window.getCkyConsent === "function") { useCookieYes(); return; }
      var tries = 0;
      var wait = setInterval(function () {
        tries++;
        if (cookieYes() || typeof window.getCkyConsent === "function" || tries > 40) {
          clearInterval(wait);
          if (tries > 40 && testSite && !cookieYes()) { useOwnBanner(); return; } // a sandbox without CookieYes
          useCookieYes(); // no consent tool after 10s on the live site: nothing is tracked (granted() stays false)
        }
      }, 250);
      document.addEventListener("cookieyes_banner_load", function () { if (!cmp) { clearInterval(wait); useCookieYes(); } });
      return;
    }
    useOwnBanner();
  }

  function useOwnBanner() {
    var c = consent();
    if (c) announce(c);
    if (c === "all") start();
    else if (!c) showBanner();
  }

  window.markhub = {
    loaded: true,
    version: TAG_VERSION,
    openConsent: function () {
      if (cmp === "cookieyes" && typeof window.revisitCkyConsent === "function") window.revisitCkyConsent();
      else showBanner();
    },
    consent: consent,
    visitorId: visitorId,
    track: track,
    jessicaEvent: jessicaEvent,
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
