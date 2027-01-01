/* Pinned orders, kept on the server. Pins saved in this browser before
   that are sent up once. */
(function () {
  var OLD = 'pinnedOrders', count = document.getElementById('pincount');
  var star = document.getElementById('pinorder'), ids = [];
  function post(id, on) {
    var body = new URLSearchParams(); body.set('on', on ? '1' : '0');
    return fetch('/pins/' + encodeURIComponent(id), { method: 'POST', body: body, credentials: 'same-origin' });
  }
  function draw() {
    if (count) count.textContent = ids.length ? String(ids.length) : '';
    if (star) {
      var on = ids.indexOf(String(star.dataset.id)) >= 0;
      star.classList.toggle('on', on);
      star.title = on ? 'Unpin' : 'Pin';
      star.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
  }
  function load() {
    return fetch('/pins', { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .then(function (d) { ids = (d.ids || []).map(String); draw(); });
  }
  var old = [];
  try { old = JSON.parse(localStorage.getItem(OLD)) || []; } catch (e) {}
  (old.length ? Promise.all(old.map(function (p) { return post(p.id, true); }))
      .then(function () { try { localStorage.removeItem(OLD); } catch (e) {} })
    : Promise.resolve()).then(load).catch(function () {});
  if (star) star.addEventListener('click', function () {
    var id = String(star.dataset.id), on = ids.indexOf(id) < 0;
    if (on) ids.push(id); else ids.splice(ids.indexOf(id), 1);
    draw();
    post(id, on).catch(load);
  });
})();
