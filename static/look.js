/* Launcher UI, copied from kiri-ux/adtini-launcher static/index.html so pacing
   looks and behaves the same: theme, rail pin + glide, toasts, select chips,
   floating tips, buyer avatars, product chips. */
const esc = v => String(v == null ? "" : v).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const $ = s => document.querySelector(s);
const PRODUCT_HEX = {"Display Ads":"#0066B3","Native Display Ads":"#5C9BD1","Video Ads":"#2B5580","Native Video Ads":"#6D8BAA",
  "Connected TV Ads":"#002D58","CTV + Video Ads":"#4A6F94","Online Audio Ads":"#F1B434","Social Mirror Ads":"#78286E","Social Mirror CTV Ads":"#A0569A",
  "DOOH":"#4FD4E0","DOOH Ads":"#4FD4E0","Digital Out-Of-Home (DOOH) Display & Video Ads":"#4FD4E0","Geo-Framing":"#2FA6B2","Geo-Framing Ads":"#2FA6B2","Geo-Framing Display Ads":"#2FA6B2",
  "YouTube":"#A6192E","YouTube Ads":"#A6192E","YouTube Video Ads":"#A6192E","LinkedIn":"#C9505F","LinkedIn Ads":"#C9505F","Linkedin Ads":"#C9505F"};
const STRATEGY_HEX = {"Behavioral":"#FFB3C1","AI":"#F7D3D0","Retargeting":"#F8D1D1","Keyword":"#F2B9D3","Geo-Fencing":"#D7C8F7",
  "Matching":"#FFD8D8","Geo-Retargeting":"#FFEBCC","Retargeting Lookalike":"#F3D1B8","Lookalike":"#E6B7B9","Cross Platform":"#F2D8D8"};
function onColor(hex) {
  const n = parseInt(hex.slice(1), 16), r = n >> 16, g = n >> 8 & 255, b = n & 255;
  return (r * 299 + g * 587 + b * 114) / 1000 > 150 ? "#16283B" : "#fff";
}
function fmtDate(d) { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d || ""); return m ? `${m[2]}-${m[3]}-${m[1]}` : (d || ""); }
function hexStyle(hex) { if (!hex) return ""; const n = parseInt(hex.slice(1), 16), lum = ((n >> 16) * 299 + (n >> 8 & 255) * 587 + (n & 255) * 114) / 1000;
  return ` style="background:${hex};color:${onColor(hex)}${lum > 235 ? ";border:1px solid #c9ced6" : ""}"`; }
const BUYER_HEX = {"Dan R": "#3A5A99", "Carly M": "#4C8C8C", "Allison G": "#7db5ce", "Tracey G": "#87e3a3", "Christina G": "#9B4F96", "Olivia G": "#a4c0f4", "Katie O": "#A8E6CF", "Greg S": "#adc59a", "Katie P": "#B79BD9", "Hammad": "#d9e8c4", "Crystal P": "#e2b6d7", "Bella D": "#e9b8a7", "Anna T": "#ef7f7f", "Anna H": "#F1E4D1", "Stacy S": "#FF9F56", "Hanna W": "#FFBBD9", "Jennaya S": "#FFC7C2", "Grace P": "#fff5d0", "Jacob R": "#cb9999", "Taylor R": "#9f99d2", "Paulina G": "#2D472C", "Paloma V": "#C83FA9", "Dusti A": "#c3b5d3", "Luke C": "#a20324", "Justice B": "#ffcc05", "Matthew H": "#1790d3", "Samantha F": "#c893ff", "Maria C": "#93efed"};
const buyerHex = n => { const w = (n || "").trim().split(/\s+/); return BUYER_HEX[`${w[0]} ${(w[1] || "")[0] || ""}`] || BUYER_HEX[w[0]] || (w[0] === "Matt" && w[1] === "Hinckley" ? BUYER_HEX["Matthew H"] : ""); };
const nameHex = n => { let h = 0; for (const ch of String(n)) h = (h * 31 + ch.charCodeAt(0)) % 360; return `hsl(${h},45%,48%)`; };
const initials = n => { const w = String(n || "").trim().split(/\s+/); return ((w[0] || "")[0] || "").toUpperCase() + ((w[1] || "")[0] || "").toUpperCase(); };
function toast(msg, kind = "info", retry, items) {
  let box = document.getElementById("toasts");
  if (!box) { box = document.createElement("div"); box.id = "toasts"; document.body.appendChild(box); }
  const t = document.createElement("div"), icon = { ok: "✓", bad: "!", warn: "!", info: "i" }[kind] || "i";
  t.className = `toast ${kind}`;
  t.innerHTML = `<span class="ti">${icon}</span><span class="tmsg"><b>${esc(msg)}</b>${(items || []).length ? `<ul>${items.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}</span>${retry ? "<button class=\"tretry\">Retry</button>" : ""}<i class="tx" title="Close">×</i>`;
  const bye = () => { t.classList.add("out"); setTimeout(() => t.remove(), 260); };
  if (retry) t.querySelector(".tretry").onclick = () => { t.remove(); retry(); };
  t.querySelector(".tx").onclick = bye;
  box.prepend(t); [...box.children].slice(3).forEach(x => x.remove());
  if (kind !== "bad") { let h; const go = () => h = setTimeout(bye, 4200); t.onmouseenter = () => clearTimeout(h); t.onmouseleave = go; go(); }
}
window.toast = (m, k) => toast(m, k === "err" ? "bad" : (k || (/\b(error|failed|could not|couldn't|can't|cannot)\b/i.test(m) ? "bad" : "info")));
document.querySelectorAll("p.flash[data-toast]").forEach(p => toast(p.textContent.trim()));

// theme + rail pin + glide
(() => {
  const rail = document.querySelector("nav.rail"), root = document.documentElement, body = document.body;
  const setDark = on => { body.classList.toggle("dark", on); root.classList.toggle("dark", on); try { localStorage.setItem("theme", on ? "dark" : "light"); } catch (e) {} };
  const dt = $("#darktog"); if (dt) dt.onclick = () => setDark(!body.classList.contains("dark"));
  if (!rail) return;
  if (body.classList.contains("railpin")) rail.classList.add("pinned");
  const pin = rail.querySelector(".rpin");
  if (pin) pin.onclick = e => { e.preventDefault(); e.stopPropagation(); const on = rail.classList.toggle("pinned"); body.classList.toggle("railpin", on); root.classList.toggle("railpin", on); try { localStorage.setItem("railpin", on ? "1" : "0"); } catch (x) {} };
  const glide = document.createElement("span"); glide.className = "rglide"; rail.prepend(glide);
  const glideTo = el => { if (!el) { glide.style.opacity = 0; return; } const r = el.getBoundingClientRect(), rr = rail.getBoundingClientRect();
    glide.style.transform = `translateY(${r.top - rr.top}px)`; glide.style.opacity = 1; };
  const activeIcon = () => rail.querySelector(".ri.on");
  rail.addEventListener("mouseover", e => { const a = e.target.closest(".ri, .mark"); if (a && !a.classList.contains("mark")) glideTo(a); });
  rail.addEventListener("mouseleave", () => glideTo(activeIcon()));
  setTimeout(() => glideTo(activeIcon()), 400);
  const nv = document.querySelector("header nav.views");
  if (nv) {
    const pill = document.createElement("span"); pill.className = "vglide"; nv.prepend(pill);
    const to = el => { if (!el || el.offsetParent === null) return; pill.style.width = el.offsetWidth + "px"; pill.style.transform = `translateX(${el.offsetLeft - 4}px)`; pill.style.opacity = 1; };
    const act = () => nv.querySelector("a.on");
    nv.addEventListener("mouseover", e => { const a = e.target.closest("a"); if (a) to(a); });
    nv.addEventListener("mouseleave", () => to(act()));
    setTimeout(() => to(act()), 400);
  }
})();

const PROD_ICON = {
  tv: '<svg viewBox="0 0 24 24"><path d="M3 5h18v11H3zM8 19h8v2H8z"/></svg>',
  play: '<svg viewBox="0 0 24 24"><path d="M7 4l13 8-13 8z"/></svg>',
  img: '<svg viewBox="0 0 24 24"><path d="M3 4h18v16H3zm3 12h12l-4-5-3 4-2-2z"/></svg>',
  audio: '<svg viewBox="0 0 24 24"><path d="M12 3v10.6A4 4 0 1 0 14 17V7h4V3z"/></svg>',
  social: '<svg viewBox="0 0 24 24"><path d="M4 4h16v12H8l-4 4z"/></svg>',
  pin: '<svg viewBox="0 0 24 24"><path d="M12 2a7 7 0 0 0-7 7c0 5 7 13 7 13s7-8 7-13a7 7 0 0 0-7-7z"/></svg>',
};
const prodIcon = p => /ctv|connected tv/i.test(p) ? PROD_ICON.tv : /video|youtube/i.test(p) ? PROD_ICON.play : /audio/i.test(p) ? PROD_ICON.audio
  : /social|linkedin/i.test(p) ? PROD_ICON.social : /dooh|geo/i.test(p) ? PROD_ICON.pin : PROD_ICON.img;
// buyer avatars + product chips, same colors as the launcher
const paintChips = () => {
  document.querySelectorAll(".ava[data-name]:not([data-p])").forEach(a => { a.dataset.p = 1; const n = a.dataset.name, h = buyerHex(n);
    if (h) { a.style.background = h; a.style.color = onColor(h); a.style.setProperty("--ring", h + "66"); }
    else { const c = nameHex(n); a.style.background = c; a.style.setProperty("--ring", c.replace("hsl", "hsla").replace(")", ",.4)")); } });
  document.querySelectorAll(".pchip[data-prod]:not([data-p])").forEach(p => { p.dataset.p = 1; const h = PRODUCT_HEX[p.dataset.prod]; if (h) p.style.setProperty("--pc", h); if (!p.querySelector("svg")) p.insertAdjacentHTML("afterbegin", prodIcon(p.dataset.prod || "")); });
};
paintChips();

// filters apply on change (the launcher has no Apply button)
document.addEventListener("change", e => { const f = e.target.closest && e.target.closest("form.fbar2"); if (f && e.target.matches("select,input[type=checkbox]")) f.submit(); });

// kiri 12/17: no system dropdowns anywhere (launcher select enhancer, verbatim)
(() => {
  const CHEV = '<svg width="12" height="12" viewBox="0 0 12 12"><path d="M3 4.5l3 3 3-3" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  let menu = null, cur = null, act = -1, typed = "", typedAt = 0;
  const label = sel => { const o = sel.options[sel.selectedIndex]; return o ? o.text : ""; };
  const sync = (sel, btn) => { const o = sel.options[sel.selectedIndex]; btn.querySelector("span").textContent = label(sel) || "Select";
    if (sel.dataset.lab) { const d = [...sel.options].findIndex(x => x.defaultSelected); btn.classList.toggle("fon", sel.selectedIndex !== Math.max(0, d)); }
    btn.classList.toggle("ph", !o || o.value === ""); btn.disabled = sel.disabled; btn.hidden = sel.hidden; };
  function enhance() {
    document.querySelectorAll("select:not([data-xs]):not([multiple])").forEach(sel => {
      sel.dataset.xs = "1";
      const btn = document.createElement("button"); btn.type = "button"; btn.className = "xsbtn " + sel.className;
      btn.setAttribute("aria-haspopup", "listbox"); if (sel.style.cssText) btn.style.cssText = sel.style.cssText;
      if (sel.title) btn.title = sel.title; ["tip", "tt"].forEach(k => { if (sel.dataset[k]) btn.dataset[k] = sel.dataset[k]; });
      btn.innerHTML = (sel.dataset.lab ? `<i class="flab">${esc(sel.dataset.lab)}</i>` : "") + "<span></span>" + CHEV; if (sel.dataset.lab) btn.classList.add("fchipb"); sel.after(btn); sel.classList.add("xsnative"); sync(sel, btn);
      btn._sel = sel; sel._xsbtn = btn;
      sel.addEventListener("change", () => sync(sel, btn));
    });
  }
  function close() { if (menu) { menu.remove(); menu = null; } if (cur) cur.classList.remove("open"); cur = null; act = -1; }
  function pick(i) { const sel = cur && cur._sel, o = sel && sel.options[i]; if (!o || o.disabled) return;
    const btn = cur; close(); if (sel.selectedIndex !== i) { sel.selectedIndex = i; sel.dispatchEvent(new Event("input", { bubbles: true })); sel.dispatchEvent(new Event("change", { bubbles: true })); }
    if (btn.isConnected) { sync(sel, btn); btn.focus(); } }
  function hi(i) { if (!menu) return; const rows = [...menu.querySelectorAll(".xsopt")]; rows.forEach(r => r.classList.remove("act"));
    const r = rows.find(x => +x.dataset.i === i); if (r) { r.classList.add("act"); r.scrollIntoView({ block: "nearest" }); act = i; } }
  function open(btn) {
    close(); const sel = btn._sel; if (!sel || sel.disabled) return; cur = btn; btn.classList.add("open");
    menu = document.createElement("div"); menu.className = "xsmenu"; menu.setAttribute("role", "listbox");
    let html = "", grp = null;
    [...sel.options].forEach((o, i) => {
      const g = o.parentElement.tagName === "OPTGROUP" ? o.parentElement.label : null;
      if (g !== grp) { grp = g; if (g) html += `<div class="xsgrp">${esc(g)}</div>`; }
      if (o.value === "" && /\.\.\.|^pick|^select|^choose/i.test(o.text) && i === 0) return;
      html += `<div class="xsopt${i === sel.selectedIndex ? " on" : ""}${o.disabled ? " off" : ""}" role="option" data-i="${i}"${o.title ? ` data-tip="${esc(o.title)}"` : ""}><span>${esc(o.text)}</span><i>${i === sel.selectedIndex ? "✓" : ""}</i></div>`;
    });
    menu.innerHTML = html || '<div class="xsgrp">Nothing to pick</div>'; document.body.appendChild(menu);
    const r = btn.getBoundingClientRect(), mh = Math.min(menu.scrollHeight, 320), below = innerHeight - r.bottom - 8;
    menu.style.minWidth = Math.max(r.width, 160) + "px"; menu.style.left = Math.min(r.left, innerWidth - menu.offsetWidth - 8) + "px";
    menu.style.top = (below < mh && r.top > below ? r.top - mh - 6 : r.bottom + 6) + "px";
    hi(sel.selectedIndex);
  }
  document.addEventListener("mousedown", e => {
    const o = e.target.closest(".xsopt"); if (o && menu && menu.contains(o)) { e.preventDefault(); pick(+o.dataset.i); return; }
    if (menu && menu.contains(e.target)) { e.preventDefault(); return; }
    const b = e.target.closest(".xsbtn"); if (b) { e.preventDefault(); if (cur === b) close(); else open(b); b.focus(); return; }
    close();
  }, true);
  document.addEventListener("click", e => { if (e.target.closest(".xsbtn")) e.preventDefault(); }, true);
  document.addEventListener("keydown", e => {
    const b = e.target.closest && e.target.closest(".xsbtn");
    if (!menu) { if (b && ["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key)) { e.preventDefault(); open(b); } return; }
    const rows = [...menu.querySelectorAll(".xsopt:not(.off)")].map(x => +x.dataset.i), k = rows.indexOf(act);
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); const c = cur; close(); c && c.focus(); }
    else if (e.key === "ArrowDown") { e.preventDefault(); hi(rows[Math.min(rows.length - 1, k + 1)]); }
    else if (e.key === "ArrowUp") { e.preventDefault(); hi(rows[Math.max(0, k - 1)]); }
    else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); if (act >= 0) pick(act); }
    else if (e.key === "Tab") close();
    else if (e.key.length === 1) { typed = (Date.now() - typedAt > 700 ? "" : typed) + e.key.toLowerCase(); typedAt = Date.now();
      const sel = cur._sel, m = rows.find(i => sel.options[i].text.toLowerCase().startsWith(typed)); if (m != null) hi(m); }
  }, true);
  addEventListener("scroll", e => { if (menu && !menu.contains(e.target)) close(); }, true);
  addEventListener("resize", close);
  let q = 0; new MutationObserver(() => { if (!q) q = requestAnimationFrame(() => { q = 0; enhance();
    document.querySelectorAll("select[data-xs]").forEach(sel => sel._xsbtn && sync(sel, sel._xsbtn)); }); })
    .observe(document.documentElement, { childList: true, subtree: true });
  enhance();
})();

// Hover tips float above the page (launcher #ftip)
(() => {
  const tip = document.getElementById("ftip"); if (!tip) return;
  let cur = null, timer = 0;
  const hide = () => { clearTimeout(timer); cur = null; tip.classList.remove("show"); timer = setTimeout(() => { if (!cur) tip.hidden = true; }, 160); };
  const show = t => {
    const lines = String(t.dataset.tip || "").split("\n").filter(Boolean);
    tip.innerHTML = (t.dataset.tt ? `<div class="tt">${esc(t.dataset.tt)}</div>` : "") +
      lines.map((x, i) => `<div class="${t.dataset.tt || i ? "tl" : ""}">${esc(x).replace(/^([A-Za-z][A-Za-z ()+#&\/-]{0,23}):(?=\s)/, "<b>$1:</b>")}</div>`).join("");
    tip.hidden = false; tip.classList.remove("show");
    const r = t.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight, m = 8;
    let x = r.left + r.width / 2 - w / 2, y = r.bottom + 10, below = true;
    if (y + h > window.innerHeight - m) { y = r.top - h - 10; below = false; }
    x = Math.max(m, Math.min(x, window.innerWidth - w - m));
    tip.style.left = x + "px"; tip.style.top = Math.max(m, y) + "px";
    tip.style.setProperty("--ax", Math.max(12, Math.min(w - 12, r.left + r.width / 2 - x)) + "px");
    tip.classList.toggle("below", below); tip.classList.toggle("above", !below);
    requestAnimationFrame(() => tip.classList.add("show"));
  };
  document.addEventListener("mouseover", e => {
    const t = e.target.closest && e.target.closest("[data-tip], [data-tt]");
    if (t === cur) return;
    if (!t) { if (cur) hide(); return; }
    clearTimeout(timer); cur = t;
    timer = setTimeout(() => { if (cur === t && t.isConnected) show(t); }, tip.classList.contains("show") ? 0 : 220);
  });
  document.addEventListener("scroll", hide, true);
})();

// the list fills the window (launcher fitList); room left for the pager under it
const fitList = () => { const el = document.getElementById("ordscroll"); if (!el || el.offsetParent === null) return;
  const pg = el.parentElement && el.parentElement.querySelector(".pager"), extra = pg ? pg.offsetHeight + 16 : 0;
  document.documentElement.style.setProperty("--ordtop", Math.max(120, el.getBoundingClientRect().top + window.scrollY + extra) + "px"); };
window.addEventListener("resize", fitList); new ResizeObserver(fitList).observe(document.body); setTimeout(fitList, 300);
setTimeout(() => document.body.classList.add("norowanim"), 6000);

// ---- saved views (kiri 12/18): this browser's own one-click lists ----
(() => {
  const box = document.getElementById("myviews"), save = document.getElementById("saveview");
  if (!box || !save) return;
  const KEY = "pacingViews";
  const clean = qs => { const p = new URLSearchParams(qs); p.delete("page"); p.sort(); return p.toString(); };
  const load = () => { try { return JSON.parse(localStorage.getItem(KEY)) || []; } catch (e) { return []; } };
  const store = v => { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch (e) {} };
  const here = clean(location.search);
  const draw = () => {
    box.innerHTML = "";
    load().forEach((v, i) => {
      const a = document.createElement("a");
      a.className = "qv mine" + (clean(v.qs) === here ? " on" : "");
      a.href = (/^\/pacing(\/|$)/.test(location.pathname) ? "/pacing/" : "/") + (v.qs ? "?" + v.qs : "");
      a.innerHTML = esc(v.name) + '<span class="x" title="Remove">&times;</span>';
      a.querySelector(".x").addEventListener("click", e => {
        e.preventDefault(); e.stopPropagation();
        const all = load(); all.splice(i, 1); store(all); draw();
      });
      box.append(a);
    });
  };
  draw();
  save.addEventListener("click", () => {
    if (save.querySelector("input")) return;
    const inp = document.createElement("input");
    inp.className = "qvname"; inp.placeholder = "Name this view"; inp.maxLength = 30;
    save.textContent = ""; save.append(inp); inp.focus();
    let closed = false;
    const done = keep => {
      if (closed) return; closed = true;
      const name = inp.value.trim();
      save.textContent = "+ Save this view";
      if (keep && name) { const all = load(); all.push({ name, qs: here }); store(all); draw(); try { window.toast && window.toast("Saved " + name); } catch (e) {} }
    };
    inp.addEventListener("click", e => e.stopPropagation());
    inp.addEventListener("keydown", e => { e.stopPropagation(); if (e.key === "Enter") { e.preventDefault(); done(true); } if (e.key === "Escape") done(false); });
    inp.addEventListener("blur", () => done(true));
  });
})();

// ---- row hover actions: pin, open in RZ, copy order #, add note ----
(() => {
  const table = document.getElementById("ordtable");
  if (!table) return;
  const I = d => '<svg viewBox="0 0 24 24" aria-hidden="true">' + d + "</svg>";
  const bar = document.createElement("div");
  bar.className = "racts";
  bar.innerHTML =
    '<button type="button" data-a="pin" data-tip="Pin">' + I('<path d="M12 17v5M8 3h8l-1 6 3 3H6l3-3z"/>') + '</button>' +
    '<a data-a="rz" data-tip="Open in RZ" target="_blank" rel="noopener">' + I('<path d="M14 3h7v7M10 14 21 3M19 14v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h6"/>') + "</a>" +
    '<button type="button" data-a="copy" data-tip="Copy order #">' + I('<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/>') + "</button>" +
    '<a data-a="note" data-tip="Add note">' + I('<path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>') + "</a>";
  document.body.append(bar);
  let row = null, pins = null, hideT;
  const getPins = () => pins ? Promise.resolve(pins) :
    fetch("/pins", { credentials: "same-origin" }).then(r => r.json()).then(d => (pins = (d.ids || []).map(String)));
  const drawPin = () => getPins().then(p => {
    if (!row) return;
    const on = p.includes(row.dataset.id);
    bar.querySelector("[data-a=pin]").dataset.tip = on ? "Unpin" : "Pin";
    bar.querySelector("[data-a=pin]").classList.toggle("on", on);
  }).catch(() => {});
  const place = tr => {
    const r = tr.getBoundingClientRect(), s = document.getElementById("ordscroll").getBoundingClientRect();
    bar.style.top = (r.top + r.height / 2) + "px";
    bar.style.right = Math.max(8, window.innerWidth - s.right + 6) + "px";
  };
  const show = tr => {
    clearTimeout(hideT);
    if (row && row !== tr) row.classList.remove("hov");
    row = tr; tr.classList.add("hov");
    const ord = tr.dataset.ord;
    const rz = bar.querySelector("[data-a=rz]"), cp = bar.querySelector("[data-a=copy]");
    rz.hidden = cp.hidden = !ord;
    if (ord) rz.href = "https://www.reporting.zone/client/iotool/dist/#/items/viewOrder/" + encodeURIComponent(ord);
    bar.querySelector("[data-a=note]").href = "/orders/" + tr.dataset.id + "#notesdrawer";
    place(tr); bar.classList.add("show"); drawPin();
  };
  const hide = () => { hideT = setTimeout(() => { bar.classList.remove("show"); if (row) row.classList.remove("hov"); row = null; }, 120); };
  table.addEventListener("mouseover", e => { const tr = e.target.closest("tbody tr[data-id]"); if (tr) show(tr); });
  table.addEventListener("mouseleave", hide);
  bar.addEventListener("mouseenter", () => clearTimeout(hideT));
  bar.addEventListener("mouseleave", hide);
  document.addEventListener("scroll", () => { if (row) place(row); }, true);
  bar.addEventListener("click", e => {
    const b = e.target.closest("button"); if (!b || !row) return;
    if (b.dataset.a === "copy") {
      const o = row.dataset.ord; navigator.clipboard.writeText(o).then(() => { try { window.toast && window.toast("Copied " + o); } catch (e) {} });
    } else if (b.dataset.a === "pin") {
      const id = row.dataset.id;
      getPins().then(p => {
        const on = !p.includes(id);
        if (on) p.push(id); else p.splice(p.indexOf(id), 1);
        const body = new URLSearchParams(); body.set("on", on ? "1" : "0");
        fetch("/pins/" + encodeURIComponent(id), { method: "POST", body, credentials: "same-origin" });
        const c = document.getElementById("pincount"); if (c) c.textContent = p.length ? String(p.length) : "";
        drawPin(); try { window.toast && window.toast(on ? "Pinned" : "Unpinned"); } catch (e) {}
      });
    }
  });
})();

// ---- sticky client column when the table scrolls sideways ----
(() => {
  const sc = document.getElementById("ordscroll");
  if (!sc || !document.getElementById("ordtable")) return;
  sc.addEventListener("scroll", () => sc.classList.toggle("sideways", sc.scrollLeft > 0), { passive: true });
})();

/* Ctrl K / Cmd K focuses the header search, like the launcher */
(function () {
  var inp = document.getElementById('gsearchin'); if (!inp) return;
  try { var q = new URLSearchParams(location.search).get('q'); if (q && /^\/(pacing\/?)?$/.test(location.pathname)) inp.value = q; } catch (e) {}
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); inp.focus(); inp.select(); }
  });
})();
