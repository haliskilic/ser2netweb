// The landing page's theme button, install tabs (#install-<system> in the address opens one),
// copy buttons and screenshot preview. No requests, no cookies.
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

  // The install tabs, one per system: #install-<id> in the address opens one (also the
  // channel ids of the earlier page), else the visitor's system when it says which.
  var older = { winget: "windows", scoop: "windows", choco: "windows", apt: "debian",
    dnf: "fedora", brew: "macos", pip: "python", binary: "linux", aur: "linux", snap: "linux" };
  function guess() {
    var p = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
    return /win/i.test(p) ? "windows" : /mac/i.test(p) ? "macos" :
      /linux/i.test(p) && !/android/i.test(navigator.userAgent) ? "debian" : null;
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
    var id = wanted && (older[wanted[1]] || wanted[1]);
    var first = id && document.getElementById("tab-" + id);
    var mine = !first && guess();
    select(first || (mine && document.getElementById("tab-" + mine)) || tabs[0], false);
    box.classList.add("ready");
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

  // Progressive screenshot lightbox (<dialog>): without JS links open the full PNG directly.
  var dialog = document.getElementById("lightbox");
  var media = document.getElementById("lightbox-media");
  var titleEl = document.getElementById("lightbox-title");
  var captionEl = document.getElementById("lightbox-caption");
  var closeBtn = document.getElementById("lightbox-close");
  if (dialog && dialog.showModal && media && titleEl && captionEl) {
    document.querySelectorAll(".gallery-link").forEach(function (link) {
      link.addEventListener("click", function (e) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
        e.preventDefault();
        var thumb = link.querySelector("img");
        var img = document.createElement("img");
        img.src = link.getAttribute("href");
        img.alt = thumb ? thumb.alt : "";
        media.textContent = "";
        media.appendChild(img);
        titleEl.textContent = link.getAttribute("data-title") || "";
        captionEl.textContent = link.getAttribute("data-caption") || "";
        dialog.showModal();
      });
    });
    if (closeBtn) closeBtn.addEventListener("click", function () { dialog.close(); });
    dialog.addEventListener("click", function (e) {
      if (e.target === dialog) dialog.close();
    });
  }
})();
