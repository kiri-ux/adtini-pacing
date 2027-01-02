/* Live / All on the order page's Products table. */
(function () {
  "use strict";

  var tabs = document.getElementById("scopetabs");
  var table = document.getElementById("elements");
  if (!tabs || !table) return;

  tabs.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-scope]");
    if (!button) return;
    table.classList.toggle("show-live", button.dataset.scope === "live");
    table.classList.toggle("show-all", button.dataset.scope === "all");
    tabs.querySelectorAll("button[data-scope]").forEach(function (other) {
      other.classList.toggle("on", other === button);
    });
  });
})();
