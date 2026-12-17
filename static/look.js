/* Launcher look: theme toggle, rail pin, custom dropdowns, toasts. */
(function () {
  var root = document.documentElement;

  /* theme: saved choice, else the system setting */
  var tb = document.getElementById('themebtn');
  if (tb) tb.addEventListener('click', function () {
    var dark = !root.classList.contains('dark');
    root.classList.toggle('dark', dark);
    try { localStorage.setItem('theme', dark ? 'dark' : 'light'); } catch (e) {}
  });
  if (window.matchMedia) {
    var mq = matchMedia('(prefers-color-scheme: dark)');
    var follow = function (e) {
      var saved = null; try { saved = localStorage.getItem('theme'); } catch (x) {}
      if (!saved) root.classList.toggle('dark', e.matches);
    };
    if (mq.addEventListener) mq.addEventListener('change', follow);
  }

  /* rail pin */
  var pin = document.querySelector('nav.rail .rpin');
  if (pin) pin.addEventListener('click', function (e) {
    e.preventDefault(); e.stopPropagation();
    var on = !root.classList.contains('railpin');
    root.classList.toggle('railpin', on);
    try { localStorage.setItem('railpin', on ? '1' : '0'); } catch (x) {}
  });

  /* toasts: top right; errors stay until closed */
  var box = null;
  window.toast = function (msg, kind) {
    if (!box) { box = document.createElement('div'); box.id = 'toasts'; document.body.appendChild(box); }
    var t = document.createElement('div');
    var err = kind === 'err' || /\b(error|failed|could not|couldn't|can't|cannot)\b/i.test(msg);
    t.className = 'toast' + (err ? ' err' : '');
    var s = document.createElement('span'); s.textContent = msg; t.appendChild(s);
    var x = document.createElement('button'); x.type = 'button'; x.setAttribute('aria-label', 'Close'); x.innerHTML = '&times;';
    function close() { t.classList.add('out'); setTimeout(function () { t.remove(); }, 250); }
    x.addEventListener('click', close); t.appendChild(x);
    box.appendChild(t);
    if (!err) setTimeout(close, 6000);
  };
  Array.prototype.forEach.call(document.querySelectorAll('p.flash[data-toast]'), function (p) {
    window.toast(p.textContent.trim());
  });

  /* custom dropdowns over native selects; the select stays for forms */
  var openDD = null;
  function label(sel) {
    var o = sel.options[sel.selectedIndex];
    return o ? o.textContent.trim() : '';
  }
  function closeMenu() {
    if (!openDD) return;
    openDD.menu.remove(); openDD.wrap.classList.remove('open'); openDD = null;
  }
  function openMenu(wrap, sel, btn) {
    closeMenu();
    var m = document.createElement('div'); m.className = 'dd-menu'; m.setAttribute('role', 'listbox');
    var items = [];
    Array.prototype.forEach.call(sel.children, function (ch) {
      var add = function (o) {
        var d = document.createElement('div'); d.textContent = o.textContent.trim() || '\u00a0';
        d.setAttribute('role', 'option');
        if (o.disabled) d.className = 'off';
        if (o.selected) d.classList.add('on');
        d.addEventListener('mousedown', function (e) { e.preventDefault(); });
        d.addEventListener('click', function () {
          if (o.disabled) return;
          sel.value = o.value;
          sel.dispatchEvent(new Event('input', { bubbles: true }));
          sel.dispatchEvent(new Event('change', { bubbles: true }));
          btn.querySelector('.dd-val').textContent = label(sel);
          closeMenu(); btn.focus();
        });
        m.appendChild(d); items.push(d);
      };
      if (ch.tagName === 'OPTGROUP') {
        var g = document.createElement('div'); g.className = 'grp'; g.textContent = ch.label; m.appendChild(g);
        Array.prototype.forEach.call(ch.children, add);
      } else add(ch);
    });
    document.body.appendChild(m);
    var r = btn.getBoundingClientRect();
    m.style.minWidth = Math.max(r.width, 180) + 'px';
    var h = m.offsetHeight, top = r.bottom + 6;
    if (top + h > window.innerHeight - 8 && r.top - h - 6 > 8) top = r.top - h - 6;
    m.style.top = top + 'px';
    m.style.left = Math.min(r.left, window.innerWidth - m.offsetWidth - 8) + 'px';
    wrap.classList.add('open');
    openDD = { wrap: wrap, menu: m, items: items, sel: sel, btn: btn, hi: sel.selectedIndex };
    var on = m.querySelector('.on'); if (on) on.scrollIntoView({ block: 'nearest' });
  }
  function enhance(sel) {
    if (sel.multiple || sel.size > 1 || sel.dataset.native != null || sel.closest('.dd')) return;
    var w = sel.offsetWidth;
    var wrap = document.createElement('span'); wrap.className = 'dd';
    var btn = document.createElement('button'); btn.type = 'button'; btn.className = 'dd-btn';
    btn.setAttribute('aria-haspopup', 'listbox');
    if (sel.dataset.label) {
      var lb = document.createElement('i'); lb.className = 'dd-lbl'; lb.textContent = sel.dataset.label + ':';
      btn.appendChild(lb); btn.classList.add('haslbl');
    }
    var sp = document.createElement('span'); sp.className = 'dd-val'; sp.textContent = label(sel); btn.appendChild(sp);
    if (w > 40 && !sel.dataset.label) btn.style.minWidth = w + 'px';
    if (sel.disabled) btn.disabled = true;
    sel.parentNode.insertBefore(wrap, sel); wrap.appendChild(sel); wrap.appendChild(btn);
    sel.tabIndex = -1;
    btn.addEventListener('click', function () {
      if (openDD && openDD.sel === sel) closeMenu(); else openMenu(wrap, sel, btn);
    });
    btn.addEventListener('keydown', function (e) {
      if (!openDD || openDD.sel !== sel) {
        if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openMenu(wrap, sel, btn); }
        return;
      }
      var its = openDD.items, i = openDD.hi;
      if (e.key === 'Escape') { closeMenu(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault(); i = Math.max(0, Math.min(its.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)));
        its.forEach(function (d) { d.classList.remove('hi'); }); its[i].classList.add('hi');
        its[i].scrollIntoView({ block: 'nearest' }); openDD.hi = i;
      }
      if (e.key === 'Enter') { e.preventDefault(); if (its[i]) its[i].click(); }
    });
    sel.addEventListener('change', function () { sp.textContent = label(sel); });
  }
  function scan(rootEl) {
    Array.prototype.forEach.call((rootEl || document).querySelectorAll('select'), enhance);
  }
  document.addEventListener('mousedown', function (e) {
    if (openDD && !openDD.menu.contains(e.target) && !openDD.wrap.contains(e.target)) closeMenu();
  });
  window.addEventListener('scroll', function (e) {
    if (openDD && !openDD.menu.contains(e.target)) closeMenu();
  }, true);
  window.addEventListener('resize', closeMenu);
  scan();
  new MutationObserver(function (muts) {
    muts.forEach(function (m) {
      Array.prototype.forEach.call(m.addedNodes, function (n) {
        if (n.nodeType !== 1) return;
        if (n.tagName === 'SELECT') enhance(n); else if (n.querySelector) scan(n);
      });
    });
  }).observe(document.body, { childList: true, subtree: true });
  window.ddRefresh = function (sel) {
    var w = sel && sel.closest && sel.closest('.dd'); if (w) w.querySelector('.dd-val').textContent = label(sel);
  };
  /* page scripts that set a select's value in code keep the button in step */
  ['value', 'selectedIndex'].forEach(function (k) {
    var d = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, k);
    if (!d || !d.set) return;
    Object.defineProperty(HTMLSelectElement.prototype, k, {
      configurable: true, enumerable: d.enumerable,
      get: function () { return d.get.call(this); },
      set: function (v) { d.set.call(this, v); window.ddRefresh(this); }
    });
  });
})();

/* buyer avatars: white text on dark colors, like the launcher */
(function(){function lum(c){var m=c.match(/\d+(\.\d+)?/g);if(!m)return 1;var v=m.slice(0,3).map(function(x){x=x/255;return x<=.03928?x/12.92:Math.pow((x+.055)/1.055,2.4)});return .2126*v[0]+.7152*v[1]+.0722*v[2]}
var PAL=['#A8E6CF','#2E86DE','#F4C2D7','#8DB33A','#A6192E','#C9A3A0','#F1B434','#78286E','#4FD4E0','#0066B3'];
function run(){document.querySelectorAll('td.team .ini').forEach(function(e){if(!e.style.getPropertyValue('--c')){var h=0,t=e.textContent.trim();for(var i=0;i<t.length;i++)h=(h*31+t.charCodeAt(i))>>>0;e.style.setProperty('--c',PAL[h%PAL.length])}var bg=getComputedStyle(e).backgroundColor;e.classList.toggle('dk',lum(bg)<.35)})}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',run);else run()})();
