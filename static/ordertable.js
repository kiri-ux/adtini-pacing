/* The order table's own behavior: product and buyer colors, saved views, row hover actions.
   Shared by pacing's own pages (look.js) and the launcher's Pacing tab (launcher_page.js),
   where every id from a pacing page starts with "pc-". Uses onColor, buyerHex, nameHex,
   PRODUCT_HEX and prodIcon, which both pages have. */
window.OrderTable = (() => {
  const find = (root, id) => root.querySelector(`[id="${id}"],[id="pc-${id}"]`);
  const say = m => { try { window.toast && window.toast(m); } catch (e) {} };

  // buyer avatars + product chips, same colors as the launcher
  const paint = root => {
    root.querySelectorAll(".ava[data-name]:not([data-p])").forEach(a => { a.dataset.p = 1; const n = a.dataset.name, h = buyerHex(n);
      if (h) { a.style.background = h; a.style.color = onColor(h); a.style.setProperty("--ring", h + "66"); }
      else { const c = nameHex(n); a.style.background = c; a.style.setProperty("--ring", c.replace("hsl", "hsla").replace(")", ",.4)")); } });
    root.querySelectorAll(".pchip[data-prod]:not([data-p])").forEach(p => { p.dataset.p = 1; const h = PRODUCT_HEX[p.dataset.prod]; if (h) p.style.setProperty("--pc", h); if (!p.querySelector("svg")) p.insertAdjacentHTML("afterbegin", prodIcon(p.dataset.prod || "")); });
  };

  // ---- saved views (kiri 12/18): this browser's own one-click lists ----
  // cfg.query() = the filters on screen, cfg.href(filters) = the address of a saved view
  const views = (root, cfg) => {
    const box = find(root, "myviews"), save = find(root, "saveview");
    if (!box || !save) return;
    const KEY = "pacingViews";
    const clean = qs => { const p = new URLSearchParams(qs); p.delete("page"); p.sort(); return p.toString(); };
    const load = () => { try { return JSON.parse(localStorage.getItem(KEY)) || []; } catch (e) { return []; } };
    const store = v => { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch (e) {} };
    const here = clean(cfg.query());
    const draw = () => {
      box.innerHTML = "";
      load().forEach((v, i) => {
        const a = document.createElement("a");
        a.className = "qv mine" + (clean(v.qs) === here ? " on" : "");
        a.href = cfg.href(v.qs);
        a.append(v.name);
        const x = document.createElement("span"); x.className = "x"; x.title = "Remove"; x.textContent = "×"; a.append(x);
        x.addEventListener("click", e => {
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
        if (keep && name) { const all = load(); all.push({ name, qs: here }); store(all); draw(); say("Saved " + name); }
      };
      inp.addEventListener("click", e => e.stopPropagation());
      inp.addEventListener("keydown", e => { e.stopPropagation(); if (e.key === "Enter") { e.preventDefault(); done(true); } if (e.key === "Escape") done(false); });
      inp.addEventListener("blur", () => done(true));
    });
  };

  // ---- row hover actions: pin, open in RZ, copy order #, add note ----
  // Set up once per page: root = where the tables are (they can be redrawn), layer = where the buttons float
  const rows = (root, layer) => {
    const I = d => '<svg viewBox="0 0 24 24" aria-hidden="true">' + d + "</svg>";
    const bar = document.createElement("div");
    bar.className = "racts";
    bar.innerHTML =
      '<button type="button" class="tip" data-a="pin" data-tip="Pin">' + I('<path d="M12 17v5M8 3h8l-1 6 3 3H6l3-3z"/>') + '</button>' +
      '<a class="tip" data-a="rz" data-tip="Open in RZ" target="_blank" rel="noopener">' + I('<path d="M14 3h7v7M10 14 21 3M19 14v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h6"/>') + "</a>" +
      '<button type="button" class="tip" data-a="copy" data-tip="Copy order #">' + I('<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/>') + "</button>" +
      '<a class="tip" data-a="note" data-tip="Add note">' + I('<path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>') + "</a>";
    layer.append(bar);
    let row = null, pins = null, hideT = 0;
    const getPins = () => pins ? Promise.resolve(pins) :
      fetch("/pins", { credentials: "same-origin" }).then(r => r.json()).then(d => (pins = (d.ids || []).map(String)));
    const drawPin = () => getPins().then(p => {
      if (!row) return;
      const on = p.includes(row.dataset.id);
      bar.querySelector("[data-a=pin]").dataset.tip = on ? "Unpin" : "Pin";
      bar.querySelector("[data-a=pin]").classList.toggle("on", on);
    }).catch(() => {});
    const place = tr => {
      const box = tr.closest(".migscroll"); if (!box) return;
      const r = tr.getBoundingClientRect(), s = box.getBoundingClientRect();
      bar.style.top = (r.top + r.height / 2) + "px";
      bar.style.right = Math.max(8, window.innerWidth - s.right + 6) + "px";
    };
    const show = tr => {
      clearTimeout(hideT); hideT = 0;
      if (row === tr) return;
      if (row) row.classList.remove("hov");
      row = tr; tr.classList.add("hov");
      const ord = tr.dataset.ord;
      const rz = bar.querySelector("[data-a=rz]"), cp = bar.querySelector("[data-a=copy]");
      rz.hidden = cp.hidden = !ord;
      if (ord) rz.href = "https://www.reporting.zone/client/iotool/dist/#/items/viewOrder/" + encodeURIComponent(ord);
      bar.querySelector("[data-a=note]").href = "/orders/" + tr.dataset.id + "#notesdrawer";
      place(tr); bar.classList.add("show"); drawPin();
    };
    const hide = () => { if (row && !hideT) hideT = setTimeout(() => { hideT = 0; bar.classList.remove("show"); if (row) row.classList.remove("hov"); row = null; }, 120); };
    root.addEventListener("mouseover", e => {
      if (bar.contains(e.target)) { clearTimeout(hideT); hideT = 0; return; }
      const tr = e.target.closest && e.target.closest("table.ordertable tbody tr[data-id]");
      if (tr) show(tr); else hide();
    });
    (root === document ? document.documentElement : root).addEventListener("mouseleave", hide);
    document.addEventListener("scroll", () => { if (row) place(row); }, true);
    bar.addEventListener("click", e => {
      const b = e.target.closest("button"); if (!b || !row) return;
      if (b.dataset.a === "copy") {
        const o = row.dataset.ord; navigator.clipboard.writeText(o).then(() => say("Copied " + o));
      } else if (b.dataset.a === "pin") {
        const id = row.dataset.id;
        getPins().then(p => {
          const on = !p.includes(id);
          if (on) p.push(id); else p.splice(p.indexOf(id), 1);
          const body = new URLSearchParams(); body.set("on", on ? "1" : "0");
          fetch("/pins/" + encodeURIComponent(id), { method: "POST", body, credentials: "same-origin" });
          const c = find(document, "pincount"); if (c) c.textContent = p.length ? String(p.length) : "";
          drawPin(); say(on ? "Pinned" : "Unpinned");
        });
      }
    });
  };

  return { paint, views, rows };
})();
