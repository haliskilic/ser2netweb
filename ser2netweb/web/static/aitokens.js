// The form of an assistant token (Settings -> Assistant tokens): the lines' filter box and count,
// the presets, and "Read", which any other right needs. Without this script the form works as it is.
(function () {
  "use strict";
  var form = document.querySelector("[data-assistant-token]");
  if (!form) return;

  // ---- the lines: a filter over the names and ports, how many are chosen
  var list = form.querySelector("[data-line-list]");
  var all = form.elements.all_lines;
  if (list) {
    var rows = [].slice.call(list.querySelectorAll("[data-line-choice]"));
    var filter = list.querySelector("[data-line-filter]");
    var count = list.querySelector("[data-line-count]");
    // (as the dashboard's search: accents, letter case and Turkish dotted / dotless i ignored)
    var fold = function (s) {
      return s.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").replace(/\u0131/g, "i").toLowerCase();
    };
    rows.forEach(function (r) { r.fold = fold(r.textContent); });
    list.querySelector("[data-line-filter-box]").hidden = rows.length < 8;
    var show = function () {
      var words = fold(filter.value).split(/\s+/).filter(Boolean);
      rows.forEach(function (r) {
        r.hidden = !words.every(function (w) { return r.fold.indexOf(w) >= 0; });
      });
    };
    var tell = function () {
      list.hidden = all.checked;
      var n = rows.filter(function (r) { return r.querySelector("input").checked; }).length;
      count.textContent = count.getAttribute("data-text").replace("{0}", n).replace("{1}", rows.length);
    };
    filter.addEventListener("input", show);
    // (Enter in the box is no "save the form")
    filter.addEventListener("keydown", function (e) { if (e.key === "Enter") e.preventDefault(); });
    form.addEventListener("change", tell);
    tell();
  }

  // ---- whatever a token may do needs "Read" too: it stays on "Yes" meanwhile
  var radios = [].slice.call(form.querySelectorAll("input[type=radio][name^=right_]"));
  var reading = function () {
    var acts = radios.some(function (r) {
      return r.checked && r.name !== "right_read" && r.value !== "no";
    });
    radios.forEach(function (r) {
      if (r.name !== "right_read") return;
      if (acts) r.checked = r.value === "free";
      r.disabled = acts && r.value === "no";
    });
  };
  form.addEventListener("change", reading);
  reading();

  // ---- the presets: they only set the choices below them
  var presets = form.querySelector("[data-presets]");
  presets.hidden = false;
  presets.addEventListener("click", function (e) {
    var b = e.target.closest("[data-preset]");
    if (!b) return;
    var rights = JSON.parse(b.getAttribute("data-preset"));
    radios.forEach(function (r) { r.checked = r.value === (rights[r.name.slice(6)] || "no"); });
    reading();
  });
})();
