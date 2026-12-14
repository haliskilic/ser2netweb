// The landing page's theme button, install tabs (#install-<channel> in the address opens one)
// and copy buttons. No requests, no cookies.
(function () {
  "use strict";
  var root = document.documentElement;

  var button = document.getElementById("theme");
  if (button) {
    button.addEventListener("click", function () {
      var dark = root.getAttribute("data-theme") === "dark" ||
        (!root.getAttribute("data-theme") &&
          window.matchMedia("(prefers-color-scheme: dark)").matches);
      var theme = dark ? "light" : "dark";
      root.setAttribute("data-theme", theme);
      try { localStorage.setItem("ser2netweb-theme", theme); } catch (e) { /* ignored */ }
    });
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
