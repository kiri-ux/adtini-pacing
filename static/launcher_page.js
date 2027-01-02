/* Pacing pages drawn inside the launcher itself (launcher.reporting.zone/#pacing), under its own
   menu, header and styles. The launcher loads this file and calls PacingPages.show(path).
   A page that fits HERE is the same page pacing serves on its own, so the numbers can't differ:
   its content goes straight into the launcher page. The others still open in the launcher's frame.

   Styles: pacing's own styles plus the launcher's live ones, kept to #pcview with @scope.
   Ids: the few a pacing page shares with the launcher get "pc-" in front (IDS).
   Scripts: a page's own scripts run as they are, with a document, window and location that stop
   at #pcview, and everything they listen to ends when the page is left.
   No quoted "/name" in this file: launcher_door.py would put /pacing in front. */
window.PacingPages = (() => {
  const BASE = "/pacing";
  const HERE = /^.(my-day|pinned|monthly|home|data|timings|orders.\d+(.details.\d+)?)?$/;
  const SHARED = ["look", "ordertable", "tips"];  // the launcher has its own, or loaded these already
  const IDS = "ordtable|ordscroll|orders|migstats|ordsrc|search|qviews|myviews|saveview|mi|miscroll|buyer";
  const view = document.getElementById("pcview"), ext = document.getElementById("extview"), frame = document.getElementById("extframe");
  const body = document.createElement("div"); body.className = "pwrap"; view.append(body);
  let shown = "", html = "", turn = 0, dirty = false, again = 0;

  const bare = path => path.split("#")[0];
  const local = path => bare(path).split("?")[0].replace(/\/+$/, "") || "/";
  const query = path => bare(path).split("?")[1] || "";
  const inHere = path => HERE.test(local(path));
  // /pacing/orders/1 (an address on the page) -> /orders/1. Null for anything outside pacing
  const ours = address => { const u = new URL(address, location.origin); if (u.origin !== location.origin || !(u.pathname + "/").startsWith("/pacing/")) return null;
    return (u.pathname.slice(7) || "/") + u.search + u.hash; };
  const hashOf = path => "#pacing" + (path === "/" ? "" : path);
  const go = path => { const h = hashOf(path); if (location.hash === h) show(path, true); else location.hash = h; };
  const say = (text, kind) => toast(text, kind || (/\b(error|failed|could not|couldn't|can't|cannot|not loaded|not recognised)\b/i.test(text) ? "bad" : "ok"));

  // ---- styles ----
  const scoped = css => css
    .replace(new RegExp(`#(${IDS})(?![\\w-])`, "g"), "#pc-$1")
    .replace(/:root/g, ":scope")
    .replace(/body\.showlife/g, ".showlife")  // a class a page puts on its body lands on .pwrap
    // "body.dark .x": what's outside the scope has to be named along with it. A rule for the body itself
    // (the launcher's own padding) stays the body's, except dark mode's colors
    .replace(/\b(?:html|body)((?:\.[\w-]+)+)(?=(\s*)([^\s]))/g, (all, cls, gap, next) =>
      /[{,]/.test(next) && cls !== ".dark" ? all : `body${cls} :where(:scope)`);
  // a deploy restarts pacing or the launcher for a moment: ask again on its own before giving up
  const WAITS = [1, 2, 4, 8, 15, 20];
  const steady = async (url, how, live = () => true) => {
    for (let n = 0; ; n++) {
      const r = await fetch(url, how).catch(e => e);
      const down = r instanceof Error || [502, 503, 504].includes(r.status);
      if (!down || n === WAITS.length || !live()) { if (r instanceof Error) throw r; return r; }
      await new Promise(done => setTimeout(done, WAITS[n] * 1000));
    }
  };
  const styles = (async () => {
    const own = await Promise.all(["adtini", "pacing", "look"].map(n => steady(`${BASE}/static/${n}.css`).then(r => { if (!r.ok) throw new Error(n); return r.text(); })));
    const launcher = [...document.head.querySelectorAll("style")].map(x => x.textContent).join("\n");
    const el = document.createElement("style");
    el.textContent = `@scope (#pcview, .pccard) {\n${scoped([own[0], own[1], launcher, own[2]].join("\n"))}\n}\nbody.dark #sub-pacing a.on{background:#2B4A75;border-color:#2B4A75;color:#fff}\n.pccard.pccard.pccard{background:none!important;padding:0}\n.tolaunch{display:inline-flex;vertical-align:middle;margin-left:6px;color:#0066B3;cursor:pointer}.tolaunch svg{width:16px;height:16px;fill:currentColor}body.dark .tolaunch{color:#8FC1F2}`;
    document.head.append(el);
  })();
  const own = document.createElement("style");  // the styles a page brings itself

  // ---- a page's scripts ----
  const code = {};
  const script = url => code[url] ||= steady(url).then(r => { if (!r.ok) throw new Error(url); return r.text(); }).catch(e => { delete code[url]; throw e; });
  let off = null;  // ends the listeners of the page on screen
  const find = id => view.querySelector(`[id="${CSS.escape(id)}"],[id="pc-${CSS.escape(id)}"]`);
  const pick = s => s.replace(new RegExp(`#(${IDS})(?![\\w-])`, "g"), "#pc-$1");
  const through = (real, mine) => new Proxy(real, {
    get(t, k) { if (Object.hasOwn(mine, k)) return mine[k]; const v = t[k]; return typeof v === "function" && !v.prototype ? v.bind(t) : v; },
    set(t, k, v) { t[k] = v; return true; } });
  // the launcher's fetch adds its own header, which Insights turns away (Campaign Recs)
  const plain = (typeof _fetch === "function" ? _fetch : fetch).bind(window);
  const listen = (target, signal) => (type, fn, how) => target.addEventListener(type, fn, { ...(typeof how === "object" ? how : { capture: !!how }), signal });
  function run(codes, path) {
    off?.abort(); off = new AbortController();
    const signal = off.signal, left = []; signal.addEventListener("abort", () => left.forEach(x => x.remove()));
    const put = x => { if (x.matches?.(".flash")) say(x.textContent); else { view.append(x); left.push(x); } return x; };
    const loc = { get href() { return location.origin + BASE + path; }, set href(to) { const p = ours(to); if (p === null) location.href = to; else go(p); },
      hash: path.includes("#") ? "#" + path.split("#")[1] : "", pathname: BASE + local(path), search: query(path) ? "?" + query(path) : "", origin: location.origin,
      reload: () => draw(path) };
    const doc = through(document, { getElementById: find, querySelector: s => view.querySelector(pick(s)), querySelectorAll: s => view.querySelectorAll(pick(s)),
      addEventListener: listen(document, signal), body: through(document.body, { classList: body.classList, appendChild: put, append: put, insertBefore: put }), location: loc });
    const win = through(window, { addEventListener: listen(window, signal), location: loc, document: doc, fetch: plain });
    for (const [url, text] of codes) try { new Function("document", "window", "location", "fetch", `${text}\n//# sourceURL=${url}`)(doc, win, loc, plain); } catch (e) { console.error(url, e); }
  }

  // ---- what a page needs to work here, done again for parts that load later ----
  function prep() {
    const at = local(shown);
    body.querySelectorAll("[id]").forEach(x => { if (new RegExp(`^(${IDS})$`).test(x.id)) x.id = "pc-" + x.id; });
    body.querySelectorAll("label[for]").forEach(x => { if (new RegExp(`^(${IDS})$`).test(x.htmlFor)) x.htmlFor = "pc-" + x.htmlFor; });
    body.querySelectorAll('a[href^="?"]').forEach(a => a.setAttribute("href", BASE + at + a.getAttribute("href")));
    // these would load a pacing page over the launcher
    body.querySelectorAll("[onchange]").forEach(x => { const what = x.getAttribute("onchange"); x.removeAttribute("onchange"); x.dataset.pcgo = /submit\(\)/.test(what) ? "submit" : "href"; });
    body.querySelectorAll("form").forEach(f => { f.submit = () => send(f); });
    // the launcher's hover tips want class "tip", which also changes an element's layout: keep the one it had
    [...body.querySelectorAll("[data-tip]:not(.tip),[data-tt]:not(.tip)")].map(x => [x, getComputedStyle(x)]).map(([x, g]) => [x, g.display, g.position])
      .forEach(([x, display, position]) => { x.classList.add("tip"); if (display !== "none") Object.assign(x.style, { display, position }); });
    OrderTable.paint(body);
    launchLinks();
  }
  // a line on the launcher's list opens its card there
  const lines = () => typeof ORDERS === "undefined" ? [] : ORDERS;
  let wait = 0;
  function launchLinks() {
    const spots = [...body.querySelectorAll("#elements td.orderid:not(:has(.tolaunch)), .crumbc[data-line]:not(:has(.tolaunch))")];
    if (!spots.length) return;
    if (!lines().length) { clearTimeout(wait); wait = setTimeout(launchLinks, 1500); return; }
    const icon = document.querySelector(".ri[data-rgo=queue] svg");
    for (const x of spots) { const id = x.dataset.line || x.textContent.trim(); if (!icon || !lines().some(o => String(o.line_item_id) === id)) continue;
      const a = document.createElement("a"); a.className = "tolaunch tip"; a.dataset.tip = "Open launcher card"; a.href = "#review/" + id; a.append(icon.cloneNode(true));
      a.onclick = e => { e.preventDefault(); (window.openCard || openLine)(id); }; x.append(a); }
  }
  let soon = 0;
  new MutationObserver(() => { if (!soon && shown) soon = requestAnimationFrame(() => { soon = 0; if (shown) prep(); }); }).observe(body, { childList: true, subtree: true });

  const fit = () => { const el = find("ordscroll"); if (!el || el.offsetParent === null) return;
    const pg = el.parentElement.querySelector(".pager");
    view.style.setProperty("--ordtop", Math.max(120, el.getBoundingClientRect().top + scrollY + (pg ? pg.offsetHeight + 16 : 0)) + "px"); };

  // ---- one page ----
  const ROW = '<span class="skel" style="height:18px;margin:16px 0;width:W%"></span>';
  // quiet = the page is already on screen: it stays as is until something in it changed
  async function draw(path, quiet) {
    const mine = ++turn;
    if (!shown) body.innerHTML = `<section class="panel card">${[96, 90, 94, 88, 95, 91, 93].map(w => ROW.replace("W", w)).join("")}</section>`;
    if (!quiet) view.classList.add("pcbusy");
    try {
      const [r] = await Promise.all([steady(BASE + bare(path), { credentials: "same-origin" }, () => mine === turn), styles]);
      const text = await r.text(), doc = new DOMParser().parseFromString(text, "text/html"), got = doc.querySelector(".pwrap");
      if (mine !== turn) return;
      if (!r.ok || !got || !doc.querySelector("nav.rail")) throw new Error(r.status);
      // an order opened by its number ends up at its own address
      const real = ours(r.url);
      if (/^.orders./.test(path) && real && real !== bare(path)) { path = real; history.replaceState(null, "", hashOf(path)); }
      // an order's page is titled like adtini's: Order Details - 26760 - Client
      const h = document.getElementById("pagetitle"), ord = /^.orders./.test(path);
      if (h && !view.hidden) { h.textContent = h.title = ord ? doc.querySelector("nav.sub a").textContent.trim() : doc.title.split(" · ").pop(); h.style.cssText = ord ? "font-size:26px;line-height:34px;overflow:hidden;text-overflow:ellipsis" : ""; }
      // a page still being built asks to be loaded again
      const meta = got.querySelector("meta[http-equiv=refresh]"); clearTimeout(again);
      if (meta) { again = setTimeout(() => { if (!view.hidden && shown === path) draw(path, true); }, parseInt(meta.content, 10) * 1000); meta.remove(); }
      if (quiet && (text === html || dirty)) return;
      const urls = [...doc.querySelectorAll("script[src]")].map(x => x.getAttribute("src")).filter(u => u.startsWith("/pacing/static/") && !SHARED.includes(u.split("/").pop().split(".js")[0]));
      const codes = await Promise.all([...new Set(urls)].map(async u => [u, await script(u)]));
      if (mine !== turn) return;
      got.querySelectorAll("script").forEach(x => x.remove());
      const css = [...got.querySelectorAll("style")].map(x => { x.remove(); return x.textContent; }).join("\n");
      const notes = [...got.querySelectorAll("p.flash[data-toast]")].map(x => { x.remove(); return x.textContent.trim(); });
      own.textContent = css ? `@scope (#pcview) {\n${scoped(css)}\n}` : ""; document.head.append(own);
      // the same page again (a save, a month arrow) keeps its place; another page starts at the top
      const same = local(path) === local(shown), y = scrollY;
      if (same) { view.style.minHeight = view.offsetHeight + "px"; setTimeout(() => { view.style.minHeight = ""; }, 3000); }
      off?.abort();
      body.className = "pwrap";  // pages mark the body with classes: here that is the page's own box
      body.replaceChildren(...got.childNodes);
      shown = path; html = text; dirty = false;
      prep();
      OrderTable.views(body, { query: () => query(path), href: qs => BASE + "/" + (qs ? "?" + qs : "") });
      const sc = find("ordscroll");
      if (sc) sc.addEventListener("scroll", () => sc.classList.toggle("sideways", sc.scrollLeft > 0), { passive: true });
      fit();
      scrollTo(0, same ? y : 0);
      run(codes, path);
      if (!same && path.includes("#")) find(path.split("#")[1])?.scrollIntoView({ block: "start" });
      notes.forEach(n => say(n));
    } catch (e) {
      if (mine !== turn || quiet) return;
      console.error(e);
      off?.abort(); shown = ""; dirty = false;
      body.innerHTML = '<section class="panel card"><b>Pacing did not load.</b> <a href="#" data-again class="chklink">Try again</a></section>';
      body.querySelector("[data-again]").onclick = ev => { ev.preventDefault(); draw(path); };
    } finally { if (mine === turn) { view.classList.remove("pcbusy"); dispatchEvent(new Event("pacingpage")); } }
  }

  // ---- saving ----
  async function send(form, by) {
    const to = by?.getAttribute("formaction") || form.getAttribute("action") || BASE + bare(shown), data = new FormData(form, by || null), at = bare(shown);
    if (form.method !== "post") { const p = new URLSearchParams(); for (const [k, v] of data) if (v !== "") p.append(k, v);
      const where = ours(to) ?? shown, qs = p.toString(); return go(local(where) + (qs ? "?" + qs : "")); }
    view.classList.add("pcbusy");
    try {
      const r = await fetch(to, { method: "POST", credentials: "same-origin", headers: { "X-Launcher-Page": at }, body: form.enctype === "multipart/form-data" ? data : new URLSearchParams(data) });
      const j = r.ok && /json/.test(r.headers.get("Content-Type") || "") ? await r.json() : null;
      if (!j) throw new Error(r.status);
      const next = j.go ? ours(j.go) : at;
      if (next === null || !inHere(next)) { view.classList.remove("pcbusy"); return go(next || "/"); }
      if (bare(shown) !== at) return;  // moved on while it saved
      if (bare(next) !== at) history.replaceState(null, "", hashOf(bare(next)));
      dirty = false;
      await draw(next);
    } catch (e) { view.classList.remove("pcbusy"); say("Could not save. Try again.", "bad"); }
  }
  view.addEventListener("submit", e => {
    if (e.defaultPrevented || e.target.method === "dialog") return;
    e.preventDefault(); send(e.target, e.submitter);
  });
  view.addEventListener("input", e => { if (e.target.closest("form[method=post],[form]") || e.target.form?.method === "post") dirty = true; });
  view.addEventListener("change", e => {
    const t = e.target, f = t.form;
    if (t.dataset.pcgo === "href") { const p = t.value && ours(t.value); if (p) go(p); }
    else if (t.dataset.pcgo === "submit") { if (f) send(f); }
    else if (f?.matches("form.fbar2") && t.matches("select,input[type=checkbox]")) send(f);
  });

  // ---- links ----
  view.addEventListener("click", e => {
    const a = e.target.closest("a[href]"); if (!a || a.target || a.hasAttribute("download") || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
    if (a.getAttribute("href").startsWith("#")) { if (a.getAttribute("href") === "#") e.preventDefault(); return; }
    const to = ours(a.href); if (to === null || /^.export./.test(to)) return;
    e.preventDefault(); go(to);
  });

  // ---- a line's pacing on its launcher card ----
  // The launcher draws its cards again and again, so each line's box is kept and put back
  const boxes = new Map();
  async function fill(box, id) {
    try {
      const [r] = await Promise.all([plain(`${BASE}/line/${encodeURIComponent(id)}`, { credentials: "same-origin" }), styles]);
      if (!r.ok) throw new Error(r.status);
      box.innerHTML = await r.text();
      const urls = [...box.querySelectorAll("script[src]")].map(x => { x.remove(); return x.getAttribute("src"); });
      const doc = through(document, { querySelectorAll: s => box.querySelectorAll(s), querySelector: s => box.querySelector(s) });
      for (const u of urls) new Function("document", "fetch", await script(u))(doc, plain);
      box.hidden = !box.children.length;
    } catch (e) { boxes.delete(id); box.remove(); }
  }
  function cards() {
    document.querySelectorAll("#revlist .revbox:not(.revoldl)").forEach(card => {
      const id = card.id.replace(/^rev-/, ""), head = card.querySelector(".revhd"); if (!head || card.querySelector(":scope > .pccard")) return;
      let b = boxes.get(id);
      if (!b || Date.now() - b.at > 6e5) { b = { at: Date.now(), el: document.createElement("div") }; b.el.className = "pccard"; b.el.hidden = true; boxes.set(id, b); fill(b.el, id);
        b.el.addEventListener("click", e => { const a = e.target.closest("a[href]"), to = a && !a.target && ours(a.href); if (to && !e.ctrlKey && !e.metaKey && !e.shiftKey) { e.preventDefault(); go(to); } }); }
      head.after(b.el);
    });
  }

  // ---- pages still in the frame ----
  const inFrame = path => {
    try { localStorage.setItem("theme", document.body.classList.contains("dark") ? "dark" : "light"); } catch (e) {}
    let at = ""; try { at = frame.contentWindow.location; at = at.pathname.startsWith("/pacing/") ? at.pathname.slice(7) + at.search + at.hash : ""; } catch (e) { at = ""; }
    if (frame.dataset.app === "pacing" && at === path) return;
    frame.dataset.app = "pacing"; frame.onload = null; clearTimeout(frame._t);
    const load = document.getElementById("extload"); load.classList.remove("gone");
    const say1 = document.getElementById("extmsg"); say1.className = "barmsg"; say1.textContent = barMsg();
    document.getElementById("extopen").hidden = true;
    frame.contentWindow.location.replace(BASE + path);
  };
  frame.addEventListener("load", () => {
    if (frame.dataset.app !== "pacing") return;
    let w, at; try { w = frame.contentWindow; at = ours(w.location); } catch (e) { return; }
    if (at === null) return;
    document.getElementById("extload").classList.add("gone");
    if (location.hash.split("/")[0].split("?")[0] !== "#pacing") return;
    if (ext.hidden) return;  // Back puts the frame back to an older page behind the one on screen
    if (inHere(at)) { history.replaceState(null, "", hashOf(at)); show(at); return; }
    if (hashOf(at) !== location.hash) { history.replaceState(null, "", hashOf(at)); tabs(at); }
    // a link to a page that is drawn here leaves the frame; Ctrl K is the launcher's
    w.document.addEventListener("click", e => { const a = e.target.closest && e.target.closest("a[href]"); if (!a || a.target || e.ctrlKey || e.metaKey || e.shiftKey) return;
      const to = ours(a.href); if (to !== null && inHere(to)) { e.preventDefault(); go(to); } }, true);
    w.addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); e.stopPropagation(); window.focus(); document.getElementById("gsearch").click(); } }, true);
  });

  // ---- the launcher's menu row ----
  const tabs = path => document.querySelectorAll("#sub-pacing a").forEach(a => {
    const p = a.hash.replace(/^#pacing/, "") || "/", at = local(path);
    a.classList.toggle("on", p === at || (p === "/" && /^.orders./.test(at))); });

  function show(path, fresh) {
    path = path || "/";
    tabs(path);
    const here = inHere(path);
    view.hidden = !here; ext.hidden = here;
    if (!here) return inFrame(path);
    if (fresh || !shown || bare(path) !== bare(shown)) return draw(path);
    fit(); draw(path, true);
  }

  OrderTable.rows(view, view);
  addEventListener("hashchange", () => { const h = document.getElementById("pagetitle"); if (h) { h.style.cssText = ""; h.removeAttribute("title"); } });
  addEventListener("resize", fit); new ResizeObserver(fit).observe(view);

  return { show, go, cards };
})();
