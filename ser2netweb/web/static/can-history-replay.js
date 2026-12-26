// ser2netweb CAN: replay from the traffic history (_can_history_replay.html). Any element with
// data-history-replay opens the dialog (data-from / data-to: ns since the epoch as text, or
// data-session: a session of the history, fill it in); Preview counts what would go
// (GET /api/can/buses/{id}/replays/history/preview), Start sends it (POST
// .../replays/history), and the Replay tab lists and controls the replay. Vanilla JS, no
// inline script (CSP); server texts go into the page as textContent only.
(function () {
  "use strict";
  var t = CAN.t, api = CAN.api;

  function pad(n, w) { var s = String(n); while (s.length < w) s = "0" + s; return s; }
  // ns since the epoch (text) as a datetime-local value of this browser, and back (as text:
  // ns do not fit a JS number exactly, ms do)
  function toLocal(ns) {
    var ms = +String(ns || "").slice(0, -6);
    if (!ms) return "";
    var d = new Date(ms);
    return d.getFullYear() + "-" + pad(d.getMonth() + 1, 2) + "-" + pad(d.getDate(), 2) + "T" +
           pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" + pad(d.getSeconds(), 2) + "." +
           pad(d.getMilliseconds(), 3);
  }
  function fromLocal(value) {
    if (!value) return "";
    var ms = new Date(value).getTime();
    return isNaN(ms) ? null : String(ms) + "000000";
  }

  function init(page) {
    var dialog = page.querySelector("[data-history-replay-dialog]");
    if (!dialog) return;
    var form = dialog.querySelector("[data-hr-form]"), msg = dialog.querySelector("[data-hr-msg]");
    var bid = page.getAttribute("data-bid"), path = "/buses/" + encodeURIComponent(bid) + "/replays/history";
    function field(name) { return form.querySelector('[name="' + name + '"]'); }
    function say(kind, text) {
      msg.textContent = text || "";
      msg.className = "sub mb-sm" + (kind === "error" ? " err-text" : kind === "ok" ? " ok-text" : "");
    }
    function source() { var s = form.querySelector('input[name="hr_source"]:checked'); return s ? s.value : "range"; }
    function shown() {
      var src = source();
      Array.prototype.forEach.call(form.querySelectorAll("[data-hr-src]"), function (n) {
        var on = n.getAttribute("data-hr-src") === src;
        n.hidden = !on;
        Array.prototype.forEach.call(n.querySelectorAll("input"), function (i) { i.disabled = !on; });
      });
    }
    Array.prototype.forEach.call(form.querySelectorAll('input[name="hr_source"]'), function (r) { r.addEventListener("change", shown); });
    // the settings as the REST call takes them; null (and a message) when something is missing
    function spec() {
      var out = {}, ids = field("ids").value.trim(), dir = field("direction").value;
      if (source() === "session") {
        var n = CAN.whole(field("session").value);
        if (!(n >= 1)) { say("error", t("hr_bad_session", "Give a session number of the history.")); return null; }
        out.session = n;
      } else {
        var from = fromLocal(field("from").value), to = fromLocal(field("to").value);
        if (!from) { say("error", t("hr_bad_time", "Give the start of the range (date and time).")); return null; }
        out.from = from;
        if (to) out.to = to;
      }
      if (dir) out.direction = dir;
      if (ids) { out.ids = ids; out.exclude = field("exclude").checked; }
      return out;
    }
    function query(s) {
      return Object.keys(s).map(function (k) { return k + "=" + encodeURIComponent(String(s[k])); }).join("&");
    }
    function open(from, to, session) {
      say("", "");
      if (session) {
        form.querySelector("#hr-src-session").checked = true;
        field("session").value = session;
      } else {
        form.querySelector("#hr-src-range").checked = true;
        if (from) field("from").value = toLocal(from);
        field("to").value = to ? toLocal(to) : "";
      }
      shown();
      if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
    }
    function close() {
      if (typeof dialog.close === "function") dialog.close(); else dialog.removeAttribute("open");
    }
    page.addEventListener("click", function (e) {
      var opener = e.target.closest ? e.target.closest("[data-history-replay]") : null;
      if (!opener || !page.contains(opener)) return;
      e.preventDefault();
      open(opener.getAttribute("data-from"), opener.getAttribute("data-to"), opener.getAttribute("data-session"));
    });
    dialog.querySelector("[data-hr-cancel]").addEventListener("click", close);
    dialog.querySelector("[data-hr-preview]").addEventListener("click", function () {
      var s = spec(), b = this;
      if (!s) return;
      b.disabled = true;
      say("", t("hr_counting", "Counting…"));
      api("GET", path + "/preview?" + query(s)).then(function (res) {
        b.disabled = false;
        if (!res.ok) { say("error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var p = res.data;
        if (!p.frames) { say("", t("hr_preview_none", "No frame of this range would be sent.")); return; }
        var ids = (p.ids || []).slice(0, 8).map(function (i) { return i.id; }).join(", ") + (p.distinct_ids > 8 ? " …" : "");
        say("ok", p.complete ? CAN.tn("hr_preview", "{0} frame ({1} received, {2} sent by sessions), {3} s, identifiers {4}.",
                                      "{0} frames ({1} received, {2} sent by sessions), {3} s, identifiers {4}.",
                                      p.frames, p.rx, p.tx, (+p.duration_s).toFixed(3), ids)
                             : t("hr_preview_more", "Counted so far (the range is large): {0} frames.", p.frames));
      });
    });
    dialog.querySelector("[data-hr-go]").addEventListener("click", function () {
      var s = spec(), b = this;
      if (!s) return;
      s.speed = +field("speed").value || 1;
      var typed = field("loops"), loops = CAN.whole(typed.value);
      if ((typed.value || (typed.validity && typed.validity.badInput)) && !(loops !== null && loops >= 0)) {
        say("error", t("tool_bad_int", "{0}: enter a whole number.", typed.closest("label").firstChild.textContent.trim()));
        return;
      }
      s.loops = loops === null ? 1 : loops;
      if (field("asap").checked) s.asap = true;
      b.disabled = true;
      api("POST", path, s).then(function (res) {
        b.disabled = false;
        if (!res.ok) { say("error", res.status === 401 ? "" : CAN.failText(res)); return; }
        close();
        CAN.say("ok", t("hr_started", "Replaying from the history: {0} ({1}). The Replay tab shows its progress.",
                        (res.data.result || {}).file || "", res.data.id));
        document.dispatchEvent(new CustomEvent("can:replay-started", {detail: res.data}));
      });
    });
    shown();
  }

  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector('[data-can-page="bus"]');
    if (page) init(page);
  });
})();
