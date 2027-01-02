/* The Budgeting expand fills itself the first time it opens.
 *
 * It starts open (kiri, Nov 2026), but a grid per product is the heaviest
 * thing on the order page, so the page is served without it and the grids
 * come in right after. A product that isn't live is folded, and its grid
 * loads when it is opened (kiri 1/2). Save split shows once something changed;
 * More shows the budget and total columns, remembered per browser.
 */
(function () {
  "use strict";

  var drawer = document.getElementById("budgetdrawer");
  var box = document.getElementById("budgetgrids");
  if (!drawer || !box) return;

  function fill(into, src, query) {
    into.dataset.loaded = "1";
    if (window.LDR && !into.style.opacity) into.innerHTML = window.LDR();  // the launcher's own loader
    fetch(src + (query ? (src.indexOf("?") < 0 ? "?" : "&") + query : ""), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
      .then(function (html) { into.innerHTML = html; into.style.opacity = ""; into.classList.remove("dirty"); })
      .catch(function () {
        delete into.dataset.loaded;
        into.style.opacity = "";
        into.innerHTML = '<p class="empty">Could not load. Close and open again.</p>';
      });
  }
  function wide(on) { box.classList.toggle("allcols", on); }
  try { wide(localStorage.getItem("pacing.allcols") === "1"); } catch (e) {}
  box.addEventListener("click", function (event) {
    if (!event.target.closest(".morecols")) return;
    var on = !box.classList.contains("allcols");
    wide(on);
    try { localStorage.setItem("pacing.allcols", on ? "1" : "0"); } catch (e) {}
  });
  function touched(event) {
    var el = event.target;
    if (el.closest('.pctfix, .pctin, [form="splitform"]')) (el.closest(".foldbody") || box).classList.add("dirty");
  }
  box.addEventListener("input", touched);
  box.addEventListener("change", touched);
  box.addEventListener("click", function (event) { if (event.target.closest(".pctfix")) touched(event); });

  function load() {
    if (drawer.open && !box.dataset.loaded) fill(box, box.dataset.src);
  }
  drawer.addEventListener("toggle", load);

  // toggle doesn't bubble, so it's caught on the way down.
  box.addEventListener("toggle", function (event) {
    var fold = event.target;
    if (!fold.classList.contains("foldprod") || !fold.open) return;
    var body = fold.querySelector(".foldbody");
    if (!body.dataset.loaded) fill(body, fold.dataset.src);
  }, true);

  // Month arrows and Total refetch the grids for that window.
  box.addEventListener("click", function (event) {
    var link = event.target.closest("a.gridnav");
    if (!link) return;
    event.preventDefault();
    var fold = link.closest(".foldprod");
    var into = fold ? fold.querySelector(".foldbody") : box;
    into.style.opacity = "0.5";
    fill(into, (fold || box).dataset.src, link.dataset.q || "");
  });
  load();
})();
