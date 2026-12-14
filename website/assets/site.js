// The landing page's theme button, install tabs (#install-<channel> in the address opens one)
// and copy buttons. No requests, no cookies.
(function () {
  "use strict";
  var root = document.documentElement;

  // The theme button: the system's theme, or the other one; a click switches between the
  // two (so it always leads back to the system's). aria-pressed: the dark theme shows.
  var button = document.getElementById("theme");
  var system = window.matchMedia("(prefers-color-scheme: dark)");
  function show() {
    var chosen = root.getAttribute("data-theme");
    var dark = chosen ? chosen === "dark" : system.matches;
    button.setAttribute("aria-pressed", dark ? "true" : "false");
    button.title = button.getAttribute("data-" + (chosen || "auto"));
  }
  if (button) {
    button.addEventListener("click", function () {
      var theme = root.getAttribute("data-theme") ? null : (system.matches ? "light" : "dark");
      try {
        if (theme) localStorage.setItem("ser2netweb-theme", theme);
        else localStorage.removeItem("ser2netweb-theme");
      } catch (e) { /* storage blocked: for this page only */ }
      if (theme) root.setAttribute("data-theme", theme);
      else root.removeAttribute("data-theme");
      show();
    });
    if (system.addEventListener) system.addEventListener("change", show);
    show();
  }

  document.querySelectorAll("[data-tabs]").forEach(function (box) {
    var tabs = Array.prototype.slice.call(box.querySelectorAll('[role="tab"]'));
    function select(tab, focus) {
      tabs.forEach(function (t) {
        var on = t === tab;
        t.setAttribute("aria-selected", on ? "true" : "false");
        t.tabIndex = on ? 0 : -1;
        document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
      });
      if (focus) tab.focus();
    }
    tabs.forEach(function (tab, i) {
      tab.addEventListener("click", function () {
        select(tab, false);
        history.replaceState(null, "", "#install-" + tab.id.slice(4));
      });
      tab.addEventListener("keydown", function (e) {
        var next = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 :
          e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : null;
        if (next === null) return;
        e.preventDefault();
        select(tabs[(next + tabs.length) % tabs.length], true);
      });
    });
    var wanted = /^#install-([a-z]+)$/.exec(location.hash);
    var first = wanted && document.getElementById("tab-" + wanted[1]);
    select(first || tabs[0], false);
    if (first) document.getElementById("install").scrollIntoView();
  });

  document.querySelectorAll(".copy").forEach(function (copy) {
    var label = copy.textContent;
    copy.addEventListener("click", function () {
      var text = copy.parentNode.querySelector("code").textContent;
      if (!navigator.clipboard) return;
      navigator.clipboard.writeText(text).then(function () {
        copy.textContent = copy.getAttribute("data-copied");
        setTimeout(function () { copy.textContent = label; }, 1500);
      });
    });
  });
})();
