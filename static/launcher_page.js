/* Pacing pages drawn inside the launcher itself (launcher.reporting.zone/#pacing), under its own
   menu, header and styles. The launcher loads this file and calls PacingPages.show(path).
   A page listed in HERE is the same page pacing serves on its own, so the numbers can't differ:
   its content goes straight into the launcher page. The others still open in the launcher's frame.

   Styles: pacing's own styles plus the launcher's live ones, kept to #pcview with @scope.
   Ids: every id from a pacing page gets "pc-" in front, since the launcher has an #ordtable too. */
window.PacingPages = (() => {
  const BASE = "/pacing";
  const HERE = ["", "my-day", "pinned", "monthly"];  // no slash in front: launcher_door.py would add /pacing
  const view = document.getElementById("pcview"), ext = document.getElementById("extview"), frame = document.getElementById("extframe");
  const body = document.createElement("div"); body.className = "pwrap"; view.append(body);
  let shown = "", html = "", turn = 0;

  const local = path => path.split("#")[0].split("?")[0].replace(/\/+$/, "") || "/";
  const query = path => (path.split("#")[0].split("?")[1] || "");
  const inHere = path => HERE.includes(local(path).slice(1));
  // /pacing/orders/1 (an address on the page) -> /orders/1. Null for anything outside pacing
  const ours = a => { const u = new URL(a.href, location.origin); if (u.origin !== location.origin || !(u.pathname + "/").startsWith("/pacing/")) return null;
    return (u.pathname.slice(7) || "/") + u.search + u.hash; };
  const hashOf = path => "#pacing" + (path === "/" ? "" : path);
  const go = path => { const h = hashOf(path); if (location.hash === h) show(path, true); else location.hash = h; };

  // ---- styles ----
  const IDS = "ordtable|ordscroll|orders|migstats|ordsrc|search|qviews|myviews|saveview|mi|miscroll";
  const scoped = css => css
    .replace(new RegExp(`#(${IDS})(?![\\w-])`, "g"), "#pc-$1")
    .replace(/:root/g, ":scope")
    // "body.dark .x": what's outside the scope has to be named along with it. A rule for the body itself
    // (the launcher's own padding) stays the body's, except dark mode's colors
    .replace(/\b(?:html|body)((?:\.[\w-]+)+)(?=(\s*)([^\s]))/g, (all, cls, gap, next) =>
      /[{,]/.test(next) && cls !== ".dark" ? all : `body${cls} :where(:scope)`);
  const styles = (async () => {
    const own = await Promise.all(["adtini", "pacing", "look"].map(n => fetch(`${BASE}/static/${n}.css`).then(r => { if (!r.ok) throw new Error(n); return r.text(); })));
    const launcher = [...document.head.querySelectorAll("style")].map(x => x.textContent).join("\n");
    const el = document.createElement("style");
    el.textContent = `@scope (#pcview) {\n${scoped([own[0], own[1], launcher, own[2]].join("\n"))}\n}\n\nbody.dark #sub-pacing a.on{background:#2B4A75;border-color:#2B4A75;color:#fff}`;
    document.head.append(el);
  })();

  // ---- one page ----
  // a page's own <style>, kept to #pcview like the rest; its script is named by data-page (static/<name>.js -> PageStart)
  const own = document.createElement("style"), js = {};
  const script = name => js[name] ||= new Promise((ok, no) => { const s = document.createElement("script"); s.src = `${BASE}/static/${name}.js`;
    s.onload = ok; s.onerror = () => { delete js[name]; no(new Error(name)); }; document.head.append(s); });
  let again = 0;
  const ROW = '<span class="skel" style="height:18px;margin:16px 0;width:W%"></span>';
  const fit = () => { const el = document.getElementById("pc-ordscroll"); if (!el || el.offsetParent === null) return;
    const pg = el.parentElement.querySelector(".pager");
    view.style.setProperty("--ordtop", Math.max(120, el.getBoundingClientRect().top + scrollY + (pg ? pg.offsetHeight + 16 : 0)) + "px"); };
  const ready = (path) => {
    body.querySelectorAll("[id]").forEach(x => { x.id = "pc-" + x.id; });
    // the launcher's hover tips want class "tip", which also changes an element's layout: keep the one it had
    [...body.querySelectorAll("[data-tip]:not(.tip),[data-tt]:not(.tip)")].map(x => [x, getComputedStyle(x)]).map(([x, g]) => [x, g.display, g.position])
      .forEach(([x, display, position]) => { x.classList.add("tip"); if (display !== "none") Object.assign(x.style, { display, position }); });
    OrderTable.paint(body);
    OrderTable.views(body, { query: () => query(path), href: qs => "/pacing/" + (qs ? "?" + qs : "") });
    const sc = document.getElementById("pc-ordscroll");
    if (sc) sc.addEventListener("scroll", () => sc.classList.toggle("sideways", sc.scrollLeft > 0), { passive: true });
    fit();
  };
  // quiet = the page is already on screen: it stays as is until something in it changed
  async function draw(path, quiet) {
    const mine = ++turn;
    const first = !shown;
    if (first) body.innerHTML = `<section class="panel card">${[96, 90, 94, 88, 95, 91, 93].map(w => ROW.replace("W", w)).join("")}</section>`;
    if (!quiet) view.classList.add("pcbusy");
    try {
      const [r] = await Promise.all([fetch(BASE + path, { credentials: "same-origin" }), styles]);
      const text = await r.text(), doc = new DOMParser().parseFromString(text, "text/html"), got = doc.querySelector(".pwrap");
      if (mine !== turn) return;
      if (!r.ok || !got || !got.querySelector("section")) throw new Error(r.status);
      // a page still being built asks to be loaded again
      const meta = got.querySelector("meta[http-equiv=refresh]"); clearTimeout(again);
      if (meta) { again = setTimeout(() => { if (!view.hidden && shown === path) draw(path, true); }, parseInt(meta.content, 10) * 1000); meta.remove(); }
      if (quiet && text === html) return;
      got.querySelectorAll("script").forEach(x => x.remove());
      got.querySelectorAll("[onchange]").forEach(x => x.removeAttribute("onchange"));  // they'd load over the launcher
      const css = [...got.querySelectorAll("style")].map(x => { x.remove(); return x.textContent; }).join("\n");
      const name = got.querySelector("[data-page]")?.dataset.page;
      if (name) await script(name);
      if (mine !== turn) return;
      own.textContent = css ? `@scope (#pcview) {\n${scoped(css)}\n}` : ""; document.head.append(own);
      body.replaceChildren(...got.childNodes);
      shown = path; html = text;
      ready(path);
      if (name) PageStart[name](body);
    } catch (e) {
      if (mine !== turn) return;
      if (quiet) return;
      shown = "";
      body.innerHTML = '<section class="panel card"><b>Pacing did not load.</b> <a href="#" data-again class="chklink">Try again</a></section>';
      body.querySelector("[data-again]").onclick = ev => { ev.preventDefault(); draw(path); };
    } finally { if (mine === turn) view.classList.remove("pcbusy"); }
  }

  // ---- pages still in the frame ----
  const inFrame = path => {
    try { localStorage.setItem("theme", document.body.classList.contains("dark") ? "dark" : "light"); } catch (e) {}
    let at = ""; try { at = frame.contentWindow.location; at = at.pathname.startsWith("/pacing/") ? at.pathname.slice(7) + at.search + at.hash : ""; } catch (e) { at = ""; }
    if (frame.dataset.app === "pacing" && at === path) return;
    frame.dataset.app = "pacing"; frame.onload = null; clearTimeout(frame._t);
    const load = document.getElementById("extload"); load.classList.remove("gone");
    document.getElementById("extmsg").textContent = "Loading Pacing…";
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
      const to = ours(a); if (to !== null && inHere(to)) { e.preventDefault(); go(to); } }, true);
    w.addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); e.stopPropagation(); window.focus(); document.getElementById("gsearch").click(); } }, true);
  });

  // ---- the launcher's menu row ----
  const tabs = path => document.querySelectorAll("#sub-pacing a").forEach(a => {
    const p = a.hash.replace(/^#pacing/, "") || "/", at = local(path);
    a.classList.toggle("on", p === at || (p === "/" && /^.orders./.test(at))); });

  function show(path, again) {
    path = path || "/";
    tabs(path);
    const here = inHere(path);
    view.hidden = !here; ext.hidden = here;
    if (!here) return inFrame(path);
    if (again || path !== shown) return draw(path);
    fit(); draw(path, true);
  }

  // ---- links and filters on the page ----
  view.addEventListener("click", e => {
    const a = e.target.closest("a[href]"); if (!a || a.target || a.hasAttribute("download") || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
    const to = ours(a); if (to === null) return;
    e.preventDefault(); go(to);
  });
  const filter = f => { const p = new URLSearchParams(); for (const [k, v] of new FormData(f)) if (v !== "") p.append(k, v);
    const qs = p.toString(); go(local(shown) + (qs ? "?" + qs : "")); };
  view.addEventListener("submit", e => { if (e.target.matches("form.fbar2, form.controls")) { e.preventDefault(); filter(e.target); } });
  view.addEventListener("change", e => {
    if (e.target.matches(".partnersel")) { if (e.target.value) go(e.target.value.replace(/^.pacing/, "")); return; }
    const f = e.target.closest("form.fbar2, form.controls"); if (f && e.target.matches("select,input[type=checkbox]")) filter(f); });
  OrderTable.rows(view, view);
  addEventListener("resize", fit); new ResizeObserver(fit).observe(view);

  return { show, go };
})();
