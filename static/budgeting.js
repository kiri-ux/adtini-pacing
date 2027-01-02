/* The Budgeting expand fills itself the first time it opens.
 *
 * It starts open (kiri, Nov 2026), but a grid per product is the heaviest
 * thing on the order page, so the page is served without it and the grids
 * come in right after. A product that isn't live is folded, and its grid
 * loads when it is opened (kiri 1/2).
 */
(function () {
  "use strict";

  var drawer = document.getElementById("budgetdrawer");
  var box = document.getElementById("budgetgrids");
  if (!drawer || !box) return;

  function fill(into, src, query) {
    into.dataset.loaded = "1";
    fetch(src + (query ? (src.indexOf("?") < 0 ? "?" : "&") + query : ""), { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
      .then(function (html) { into.innerHTML = html; into.style.opacity = ""; })
      .catch(function () {
        delete into.dataset.loaded;
        into.style.opacity = "";
        into.innerHTML = '<p class="empty">Could not load. Close and open again.</p>';
      });
  }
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
