// Loaded in <head> (before the page draws): the theme chosen with the button, if any, from
// localStorage (this browser only; nothing is sent anywhere), and the class that turns on
// the tabs and copy buttons (without JavaScript the page shows every install panel).
(function () {
  var root = document.documentElement;
  root.classList.add("js");
  try {
    var theme = localStorage.getItem("ser2netweb-theme");
    if (theme === "light" || theme === "dark") root.setAttribute("data-theme", theme);
  } catch (e) { /* storage blocked: the system's theme */ }
})();
