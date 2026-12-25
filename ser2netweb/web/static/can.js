// ser2netweb CAN pages: the buses (/can), a bus's form (/can/new, /can/{id}/edit) and a
// bus's page (/can/{id}: its tabs but the trace, which is can-trace.js). They call the
// bus's JSON calls (ser2netweb/web/routes/can.py, under /api/can: the session cookie and,
// for a change, the X-CSRF-Token header). Vanilla JS, no inline script (CSP); server texts
// go into the page with textContent only. This file runs before app.js (the page's own
// scripts come first in <head>), so everything that uses app.js waits for DOMContentLoaded.

// shared with can-trace.js
var CAN = (function () {
  "use strict";
  var texts = null;

  // the page's texts (_can_texts.html: <div id="can-i18n" data-can-i18n>, and the other
  // [data-can-i18n] elements: _can_record_texts.html's), also given to app.js's tr() / trn()
  function load() {
    if (texts) return texts;
    texts = {};
    Array.prototype.forEach.call(document.querySelectorAll("[data-can-i18n]"), function (el) {
      var part = {};
      try { part = JSON.parse(el.getAttribute("data-can-i18n") || "{}") || {}; } catch (e) {}
      Object.keys(part).forEach(function (k) { texts[k] = part[k]; });
    });
    if (typeof I18N === "object" && I18N)
      Object.keys(texts).forEach(function (k) { I18N[k] = texts[k]; });
    return texts;
  }
  function t(key, fallback) {
    var s = load()[key] || fallback;
    if (Array.isArray(s)) s = s[1];
    for (var i = 2; i < arguments.length; i++) s = s.split("{" + (i - 2) + "}").join(arguments[i]);
    return s;
  }
  function tn(key, one, other, n) {
    var forms = load()[key], s = Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : n === 1 ? one : other;
    for (var i = 3; i < arguments.length; i++) s = s.split("{" + (i - 3) + "}").join(arguments[i]);
    return s;
  }
  function base() {
    var m = document.querySelector('meta[name="ser2net-base"]');
    return m ? m.getAttribute("content") : "";
  }

  // ------------------------------------------------------------ the JSON calls
  function csrf() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute("content") : "";
  }
  // fetch under /api/can: a promise of {ok, status, data (JSON or null), text}
  function api(method, path, body) {
    var headers = {"Accept": "application/json"};
    if (method !== "GET") headers["X-CSRF-Token"] = csrf();
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return fetch(base() + "/api/can" + path, {
      method: method, credentials: "same-origin", headers: headers, cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function (r) {
      var fresh = r.headers.get("X-CSRF-Token");   // (a sign-in in another tab renewed it)
      if (fresh) {
        var m = document.querySelector('meta[name="csrf-token"]');
        if (m) m.setAttribute("content", fresh);
      }
      return r.text().then(function (text) {
        var data = null;
        try { data = JSON.parse(text); } catch (e) {}
        if (r.status === 401) sessionEnded();
        else if (r.ok) { feedback.drop("session"); feedback.drop("offline"); }
        return {ok: r.ok, status: r.status, data: data, text: text};
      });
    }, function () {
      feedback.show("offline", "error", tr("offline", "The server can’t be reached: this page is not up to date. It updates again as soon as the server answers."));
      return {ok: false, status: 0, data: null, text: ""};
    });
  }
  // a file as the body of a call under /api/can (a database, a log file): the same answer
  function upload(method, path, file) {
    return fetch(base() + "/api/can" + path, {
      method: method, credentials: "same-origin", cache: "no-store", body: file,
      headers: {"Accept": "application/json", "X-CSRF-Token": csrf(),
                "Content-Type": "application/octet-stream"}
    }).then(function (r) {
      return r.text().then(function (text) {
        var data = null;
        try { data = JSON.parse(text); } catch (e) {}
        if (r.status === 401) sessionEnded();
        return {ok: r.ok, status: r.status, data: data, text: text};
      });
    }, function () {
      feedback.show("offline", "error", tr("offline", "The server can’t be reached: this page is not up to date. It updates again as soon as the server answers."));
      return {ok: false, status: 0, data: null, text: ""};
    });
  }
  // an element (with a class and a text)
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  // (3.11.0) a list that draws itself again (its cards or rows, every few seconds while
  // what they show changes) does as the dashboard's tables (app.js 1d): `draw` is not
  // called while a pointer is pressed in `box`, Space or Enter is held on a control in it,
  // or text in it is selected (app.js busyIn), since a click whose press and release
  // straddled a redraw was lost, and so was the selection; the next refresh draws it. When it is drawn, the keyboard focus that was
  // in it goes to the control with the same id, as htmx does after a swap. False: kept.
  function redraw(box, draw) {
    if (box && typeof busyIn === "function" && busyIn(box)) return false;
    var had = document.activeElement, id = box && had && had.id && box.contains(had) ? had.id : "";
    draw();
    if (id && !box.contains(document.activeElement)) {
      var again = document.getElementById(id);
      if (again && box.contains(again)) again.focus({preventScroll: true});
    }
    return true;
  }
  // `fn` every `ms` while `panel` (a tab's) is shown, and once at once when it is shown
  function whileShown(panel, key, ms, fn) {
    if (!panel) return;
    var timer = 0;
    function shown() { return !panel.hidden && !document.hidden; }
    function tick() { clearTimeout(timer); if (shown()) { fn(); timer = setTimeout(tick, ms); } }
    document.addEventListener("can:tab", function (e) { if (e.detail === key) tick(); });
    document.addEventListener("visibilitychange", tick);
    tick();
  }
  function hhmm(epoch) {
    var d = new Date(epoch * 1000);
    return (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes();
  }
  function sessionEnded() {
    var b = base(), path = location.pathname;
    if (b && path.indexOf(b + "/") === 0) path = path.slice(b.length) || "/";
    var here = path + location.search;
    feedback.show("session", "error", tr("session_ended", "Your session has ended: this page is not up to date, and changes can’t be saved until you sign in again."),
                  {href: base() + "/login" + (here !== "/" ? "?next=" + encodeURIComponent(here) : ""), text: tr("sign_in", "Sign in")});
  }
  // why a call failed, in the page's language: the server's text (the UI calls answer in
  // it: a JSON detail, or a role refusal's plain text), else the status
  function failText(res) {
    if (res.data && typeof res.data.detail === "string" && res.data.detail) return res.data.detail;
    if (!res.data && res.text && res.text.length < 2000 && !/^\s*</.test(res.text)) return res.text.trim();
    if (!res.status) return tr("offline", "The server can’t be reached.");
    return res.status >= 500 ? tr("server_error", "Something went wrong on the server (HTTP {0}).", res.status)
                             : tr("failed", "That did not work (HTTP {0}).", res.status);
  }
  function say(kind, text, detail) {
    if (text) feedback.show(null, kind, text, null, detail || "");
  }
  // a banner (kind ok / warn / error) with `text` (and a list), at the top of `box`
  function banner(box, kind, text, items, focus) {
    box.textContent = "";
    if (!text) return null;
    var b = document.createElement("div");
    b.className = "banner " + kind;
    if (kind === "error") b.setAttribute("role", "alert");
    b.setAttribute("tabindex", "-1");
    b.appendChild(document.createTextNode(text));
    if (items && items.length) {
      var ul = document.createElement("ul");
      ul.className = "cell-list";
      items.forEach(function (w) { var li = document.createElement("li"); li.textContent = w; ul.appendChild(li); });
      b.appendChild(ul);
    }
    box.appendChild(b);
    if (focus) b.focus();
    return b;
  }

  // ------------------------------------------------------------ frames
  var EFF = 0x80000000, RTR = 0x40000000, ERR = 0x20000000, ID_MASK = 0x1FFFFFFF;
  function hex(bytes, sep) {
    var out = [];
    for (var i = 0; i < bytes.length; i++) out.push((bytes[i] < 16 ? "0" : "") + bytes[i].toString(16).toUpperCase());
    return out.join(sep);
  }
  function hex2(n, w) { var s = (n >>> 0).toString(16).toUpperCase(); while (s.length < w) s = "0" + s; return s; }
  // as candump writes it: 3 digits for an 11-bit identifier, 8 for a 29-bit one
  function idText(id) { return id & EFF ? hex2(id & ID_MASK, 8) : hex2(id & 0x7FF, 3); }

  // "123, 7E0-7EF, 18DA00F1x, 100/700": {list: [{lo, hi} | {id, mask}, with ext], bad}
  function parseIds(text) {
    var out = {list: [], bad: ""};
    String(text || "").split(/[\s,;]+/).forEach(function (part) {
      if (!part || out.bad) return;
      var m = /^([0-9a-f]{1,8})(x?)(?:([-/])([0-9a-f]{1,8})(x?))?$/i.exec(part);
      if (!m) { out.bad = part; return; }
      var a = parseInt(m[1], 16), b = m[4] !== undefined ? parseInt(m[4], 16) : a;
      var ext = !!(m[2] || m[5]) || a > 0x7FF || (m[3] === "-" && b > 0x7FF);
      if (a > ID_MASK || b > ID_MASK) { out.bad = part; return; }
      if (m[3] === "/") out.list.push({id: a, mask: b, ext: ext});
      else if (b < a) { out.bad = part; return; }
      else out.list.push({lo: a, hi: b, ext: ext});
    });
    return out;
  }
  function idMatches(list, id) {
    var ext = !!(id & EFF), raw = id & ID_MASK;
    for (var i = 0; i < list.length; i++) {
      var f = list[i];
      if (f.mask !== undefined) { if (((raw & f.mask) >>> 0) === ((f.id & f.mask) >>> 0) && (ext === f.ext || !f.ext)) return true; }
      else if (ext === f.ext && raw >= f.lo && raw <= f.hi) return true;
    }
    return false;
  }

  // an error frame (linux/can/error.h: the classes in the identifier, the details in the
  // data) in a few words; `full`: with the error counters and where in the frame
  var LOC = {3: "loc_sof", 2: "loc_id", 6: "loc_id", 4: "loc_id", 5: "loc_id", 7: "loc_id",
             15: "loc_id", 14: "loc_id", 12: "loc_ctrl", 13: "loc_ctrl", 9: "loc_ctrl",
             11: "loc_ctrl", 10: "loc_data", 8: "loc_crc", 24: "loc_crc", 25: "loc_ack",
             27: "loc_ack", 26: "loc_eof", 18: "loc_eof"};
  var LOC_TEXT = {loc_sof: "at the start of the frame", loc_id: "in the identifier",
                  loc_ctrl: "in the control field", loc_data: "in the data", loc_crc: "in the CRC",
                  loc_ack: "in the acknowledge slot", loc_eof: "at the end of the frame"};
  function errorText(id, data, full) {
    var parts = [], d = data || [];
    if (id & 0x040) parts.push(t("err_busoff", "bus-off"));
    if (id & 0x100) parts.push(t("err_restarted", "restarted"));
    if (id & 0x020) parts.push(t("err_ack", "no acknowledgement"));
    if (id & 0x001) parts.push(t("err_txtimeout", "transmit timeout"));
    if (id & 0x002) parts.push(t("err_lostarb", "lost arbitration") + (full && d[0] ? " (bit " + d[0] + ")" : ""));
    if (id & 0x004) {
      var c = d[1] || 0, s = [];
      if (c & 0x30) s.push(t("ctrl_passive", "error passive"));
      else if (c & 0x0C) s.push(t("ctrl_warning", "error warning"));
      if (c & 0x40) s.push(t("ctrl_active", "error active again"));
      if (c & 0x01) s.push(t("ctrl_rx_overflow", "receive buffer overflow"));
      if (c & 0x02) s.push(t("ctrl_tx_overflow", "transmit buffer overflow"));
      parts.push(s.length ? s.join(", ") : t("err_ctrl", "controller problem"));
    }
    if (id & 0x008) {
      var p = d[2] || 0, kinds = [];
      if (p & 0x01) kinds.push(t("prot_bit", "bit error"));
      if (p & 0x02) kinds.push(t("prot_form", "form error"));
      if (p & 0x04) kinds.push(t("prot_stuff", "stuff error"));
      if (p & 0x08) kinds.push(t("prot_bit0", "could not send a dominant bit"));
      if (p & 0x10) kinds.push(t("prot_bit1", "could not send a recessive bit"));
      if (p & 0x20) kinds.push(t("prot_overload", "overload"));
      if (p & 0x40) kinds.push(t("prot_active", "active error flag"));
      var text = kinds.length ? kinds.join(", ") : t("err_prot", "protocol error");
      var loc = LOC[d[3] || 0];
      if (loc) text += " " + t(loc, LOC_TEXT[loc]);
      if (p & 0x80) text += " " + t("prot_tx", "(while sending)");
      parts.push(text);
    }
    if (id & 0x010) parts.push(t("err_trx", "transceiver problem"));
    if ((id & 0x080) && !(id & 0x008)) parts.push(t("err_buserror", "bus error"));
    if (!parts.length && !(id & 0x200)) parts.push(t("err_other", "error frame"));
    var out = parts.join(", ");
    var cnt = trustedCounters(id, d);
    if (cnt) out += (out ? " · " : "") + "TEC " + cnt[0] + " · REC " + cnt[1];
    return out;
  }

  // the counters an error frame carries, or null when it carries none or they cannot be
  // true (errors.trusted_counters: kvaser_usb on Linux 7.0 sends 0 / 0, even when passive)
  function trustedCounters(id, d) {
    if (!(id & 0x200) || d.length < 8) return null;
    var tec = d[6], rec = d[7], high = Math.max(tec, rec);
    if (id & 0x040) return tec >= 128 ? [tec, rec] : null;            // bus-off
    if (!high && (id & (0x080 | 0x008 | 0x020))) return null;         // a bus error raises one
    if (id & 0x100) return [tec, rec];                                // restarted: active
    var st = (id & 0x004) && d.length > 1 ? d[1] : 0;
    if ((st & 0x30) && high < 128) return null;                       // error passive
    if (!(st & 0x30) && (st & 0x0C) && high < 96) return null;        // error warning
    return [tec, rec];
  }

  // a frame's data typed as hex ("DE AD be:ef", "01-02"): the bytes, or null
  function hexBytes(text) {
    var s = String(text || "").replace(/[\s:\-_.,]/g, "");
    if (s.length % 2 || /[^0-9a-f]/i.test(s)) return null;
    var out = [];
    for (var i = 0; i < s.length; i += 2) out.push(parseInt(s.substr(i, 2), 16));
    return out;
  }
  var FD_LENGTHS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64];

  // a send's or a periodic frame's result, in plain words
  var RESULTS = {
    sent: "sent", queued: "not on the bus yet: it may still go out, or be given up",
    expired: "given up: it could not be sent in time (does any other node acknowledge it?)",
    flushed: "dropped by a flush", failed: "failed: the adapter is bus-off or gone",
    stopped: "refused: the bus is not running",
    "listen-only": "refused: the adapter only listens",
    "tx-disabled": "refused: transmission is off for this bus",
    "not-allowed": "refused: your role may not send",
    locked: "refused: somebody else holds the transmit lock",
    "id-not-allowed": "refused: this identifier is not one the bus may send",
    "fd-on-classic-bus": "refused: a CAN FD frame on a bus without CAN FD",
    "raw-dlc-off": "refused: a DLC of 9 to 15 needs a bus with cc-len8-dlc",
    "bad-length": "refused: the data has a length the frame can’t have",
    "rate-limit": "refused: more frames per second than the bus allows",
    "queue-full": "refused: too many frames are waiting already",
    "no-ack": "failed: nobody acknowledged it",
    "bad-frame": "refused: not a valid CAN frame",
    "session-closed": "no result: the bus stopped or started anew first (it may have gone out all the same)"
  };
  function resultText(code, error) {
    var key = String(code || ""), text = RESULTS[key] !== undefined ? t("res_" + key, RESULTS[key]) : key;
    // (a failure that has words of its own says it alone: "failed: nobody acknowledged it")
    if (key === "failed" && error && RESULTS[error] !== undefined) return t("res_" + error, RESULTS[error]);
    // (so does a refusal: its error is the same reason, in the REST API's English)
    if (RESULTS[key] !== undefined && RESULTS[key].indexOf("refused: ") === 0) return text;
    if (error && error !== key && RESULTS[error] !== undefined) text += " (" + t("res_" + error, RESULTS[error]) + ")";
    else if (error && error !== key) text += " (" + error + ")";
    return text;
  }

  // a whole number as typed ("100000", "1e5"), or null
  function whole(text) {
    var s = String(text === null || text === undefined ? "" : text).trim(), n = Number(s);
    return s && Number.isSafeInteger(n) ? n : null;
  }

  return {t: t, tn: tn, whole: whole, base: base, api: api, upload: upload, failText: failText, say: say,
          banner: banner, el: el, whileShown: whileShown, redraw: redraw, hhmm: hhmm,
          hex: hex, idText: idText, parseIds: parseIds, idMatches: idMatches,
          errorText: errorText, hexBytes: hexBytes, FD_LENGTHS: FD_LENGTHS,
          resultText: resultText, texts: load};
})();

(function () {
  "use strict";
  var t = CAN.t, tn = CAN.tn, api = CAN.api;

  function bid(el) { return el.getAttribute("data-bid"); }
  function clock(epoch) {
    var d = new Date(epoch * 1000);
    return (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes();
  }
  function refreshHeader() { if (window.htmx) htmx.trigger(document.body, "refreshCan"); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function busy(button, on) { if (button) button.disabled = on; }

  // ------------------------------------------------------------ start / stop / delete
  // a bus's buttons ([data-can-action]: start, stop, restart, delete) in the buses' table,
  // on its page and in its form; [data-can-call]: flush, busrestart, identify on its page
  function question(action, name, clients) {
    if (action === "stop")
      return clients ? tn("q_stop_clients", "Stop “{1}”? {0} client is disconnected, and it stays stopped until it is started again.",
                          "Stop “{1}”? {0} clients are disconnected, and it stays stopped until it is started again.", clients, name)
                     : t("q_stop", "Stop “{0}”? It stays stopped until it is started again.", name);
    if (action === "restart" && clients)
      return tn("q_restart_clients", "Restart “{1}”? {0} client is disconnected.", "Restart “{1}”? {0} clients are disconnected.", clients, name);
    if (action === "delete")
      return t("q_delete", "Delete CAN bus “{0}”? It is deleted live: its periodic frames and the files kept for it go once the deletion is saved as default (backups keep its settings).", name);
    // live and default settings (ser2netweb/live.py); a row may say more (data-question)
    if (action === "save-default")
      return t("q_save-default", "Save the live settings of “{0}” as its default? ser2netweb then runs them after a restart too.", name);
    if (action === "revert")
      return t("q_revert", "Put “{0}” back to its default? Its live settings are discarded.", name);
    if (action === "flush")
      return t("q_flush", "Drop every frame that is not on the bus yet (the adapter’s queue and every client’s waiting frames)?");
    if (action === "busrestart")
      return t("q_busrestart", "Bring the adapter back from bus-off now?");
    return "";
  }
  var DONE = {start: ["done_start", "“{0}” started."], stop: ["done_stop", "“{0}” stopped."],
              restart: ["done_restart", "“{0}” restarted."], "delete": ["done_delete", "CAN bus “{0}” deleted."],
              "save-default": ["done_save-default", "“{0}” saved as default."],
              revert: ["done_revert", "“{0}” is back to default."]};

  document.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest("[data-can-action], [data-can-call]") : null;
    if (!b || b.disabled) return;
    e.preventDefault();
    var action = b.getAttribute("data-can-action") || b.getAttribute("data-can-call");
    var page = document.querySelector("[data-can-page]");
    var id = bid(b) || (page && page.getAttribute("data-bid"));
    var name = b.getAttribute("data-name") || (page && page.getAttribute("data-bus-name")) || id;
    // (on a bus's page the count of now: its header strip is polled, the button is not)
    var strip = document.querySelector("#can-header [data-clients-now]");
    var clients = strip && b.hasAttribute("data-clients") ? strip.getAttribute("data-clients-now") : b.getAttribute("data-clients");
    var q = b.getAttribute("data-question") || question(action, name, +clients || 0);
    if (q && !window.confirm(q)) return;
    busy(b, true);
    var call = action === "delete" ? api("DELETE", "/buses/" + encodeURIComponent(id))
                                   : api("POST", "/buses/" + encodeURIComponent(id) + "/" + action);
    call.then(function (res) {
      busy(b, false);
      if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
      var d = res.data || {};
      if (action === "flush")
        CAN.say("ok", tn("done_flush", "{0} waiting frame dropped.", "{0} waiting frames dropped.", d.flushed || 0));
      else if (action === "busrestart") CAN.say("ok", t("done_busrestart", "The adapter was told to leave bus-off."));
      else if (action === "identify") CAN.say("ok", t("done_identify", "The adapter’s LED blinks for {0} s.", d.seconds || 5));
      else CAN.say("ok", t(DONE[action][0], DONE[action][1], name));
      (d.warnings || []).forEach(function (w) { CAN.say("warn", w); });
      var st = d.status || {};
      if ((action === "start" || action === "restart") && st.state === "error" && st.error) CAN.say("warn", st.error);
      var after = b.getAttribute("data-after");
      if (after === "reload") location.reload();
      else if (after === "list" || (action === "delete" && page && page.getAttribute("data-can-page") !== "list"))
        location.href = CAN.base() + "/can";
      else refreshHeader();
    });
  });

  // ------------------------------------------------------------ the bus's form
  // (the keys come from the form's own fields; one that would reach an object's prototype
  // is refused all the same)
  var UNSAFE_KEYS = { "__proto__": 1, "constructor": 1, "prototype": 1 };
  function setPath(obj, path, value) {
    var keys = String(path).split("."), o = obj;
    for (var k = 0; k < keys.length; k++) if (UNSAFE_KEYS.hasOwnProperty(keys[k])) return;
    for (var i = 0; i < keys.length - 1; i++) {
      var key = keys[i];
      if (!Object.prototype.hasOwnProperty.call(o, key) || !o[key] || typeof o[key] !== "object") o[key] = {};
      o = o[key];
    }
    o[keys[keys.length - 1]] = value;
  }
  // a field's value by its data-t type
  function typed(f) {
    var type = f.getAttribute("data-t"), v = f.type === "checkbox" ? f.checked : f.value;
    if (type === "int" || type === "float") return v === "" ? 0 : Number(v);
    if (type === "bool" && typeof v === "string") return v === "true";
    if (type === "list") return String(v).split(/[\s,;]+/).filter(function (x) { return x; });
    return v;
  }
  // a list editor's rows ([data-list] > [data-row]: their [data-rk] fields) as a list
  function listJson(box) {
    return Array.prototype.map.call(box.querySelectorAll("[data-row]"), function (row) {
      var item = {};
      Array.prototype.forEach.call(row.querySelectorAll("[data-rk]"), function (f) {
        item[f.getAttribute("data-rk")] = typed(f);
      });
      return item;
    });
  }
  // the fields shown ([data-k], not disabled) as the bus's JSON; a write-only secret
  // ([data-secret]) only when something is typed in it, null when its remove box is ticked;
  // the list editors ([data-list]) as lists
  function formJson(form) {
    var out = {};
    Array.prototype.forEach.call(form.querySelectorAll("[data-k]"), function (f) {
      // (a mode the adapter lacks, greyed out: off)
      if (f.disabled && f.type === "checkbox" && f.hasAttribute("data-cap") && !f.closest("[hidden]"))
        setPath(out, f.getAttribute("data-k"), false);
      if (f.disabled) return;
      if (f.hasAttribute("data-secret") && !f.value) return;
      var type = f.getAttribute("data-t"), v;
      if (f.type === "radio") { if (!f.checked) return; v = f.value; }
      else if (f.type === "checkbox") v = f.checked;
      else if (f.tagName === "SELECT" && f.value === "custom") {
        var c = f.parentNode.querySelector('[name="' + f.getAttribute("data-custom") + '"]');
        v = c ? c.value : "";
      } else v = f.value;
      if (type === "int" || type === "float") v = v === "" ? 0 : Number(v);
      else if (type === "bool" && typeof v === "string") v = v === "true";
      else if (type === "list") v = String(v).split(/[\s,;]+/).filter(function (x) { return x; });
      setPath(out, f.getAttribute("data-k"), v);
    });
    Array.prototype.forEach.call(form.querySelectorAll("[data-secret-clear]"), function (c) {
      if (c.checked && !c.disabled) setPath(out, c.getAttribute("data-secret-clear"), null);
    });
    Array.prototype.forEach.call(form.querySelectorAll("[data-list]"), function (box) {
      if (box.closest("[hidden]")) return;
      setPath(out, box.getAttribute("data-list"), listJson(box));
    });
    return out;
  }
  // a row of a list editor: the fields of its kind (data-kinds) and test (data-ops) shown,
  // the others hidden and disabled (still sent: they keep their values)
  function rowShow(row) {
    var kind = row.querySelector("[data-row-kind]"), op = row.querySelector("[data-row-op]");
    Array.prototype.forEach.call(row.querySelectorAll("[data-kinds], [data-ops]"), function (x) {
      var kinds = x.getAttribute("data-kinds"), ops = x.getAttribute("data-ops");
      var on = (!kinds || !kind || kinds.split(",").indexOf(kind.value) !== -1) &&
               (!ops || !op || ops.split(",").indexOf(op.value) !== -1);
      x.hidden = !on;
      Array.prototype.forEach.call(x.querySelectorAll("input, select"), function (i) { i.disabled = !on; });
    });
  }
  function initLists(form, changed) {
    Array.prototype.forEach.call(form.querySelectorAll("[data-list]"), function (box) {
      Array.prototype.forEach.call(box.querySelectorAll("[data-row]"), rowShow);
      var tpl = box.querySelector("template[data-row-template]"), add = box.querySelector("[data-row-add]");
      if (add && tpl) add.addEventListener("click", function () {
        var row = tpl.content.firstElementChild.cloneNode(true);
        box.insertBefore(row, add);
        rowShow(row);
        changed();
        var first = row.querySelector("input:not([type=hidden]), select");
        if (first) first.focus();
      });
      box.addEventListener("click", function (e) {
        var rm = e.target.closest ? e.target.closest("[data-row-remove]") : null;
        if (!rm) return;
        var row = rm.closest("[data-row]");
        if (row) { row.parentNode.removeChild(row); changed(); }
      });
      box.addEventListener("change", function (e) {
        if (e.target.matches && e.target.matches("[data-row-kind], [data-row-op]")) rowShow(e.target.closest("[data-row]"));
      });
    });
  }
  function adapterLabel(a) {
    var what = a.backend === "sim" ? t("ad_sim", "simulated bus") + " " + (a.channel || "")
             : a.backend === "pythoncan" ? (a.label || ((a.interface || "") + " " + (a.channel || "")))
             : (a.channel || a.name || "");
    var more = [];
    if (a.hardware && a.backend !== "sim") more.push(a.hardware);
    else if (a.driver) more.push(a.driver);
    if (a.serial && String(a.hardware || "").indexOf(a.serial) === -1) more.push(t("ad_serial", "serial {0}", a.serial));
    if (a.virtual) more.push(t("ad_virtual", "virtual"));
    if (a.in_use) more.push(t("ad_in_use", "open in another program"));
    if (a.used_by && a.used_by.length) more.push(t("ad_used_by", "used by {0}", a.used_by.join(", ")));
    return what.trim() + (more.length ? " — " + more.join(" · ") : "");
  }
  // the modes an adapter has (its caps' names; null: it does not say) and those it is known
  // to lack all the same (`without`, a list): the others are greyed out and switched off in
  // the form (data-cap: a checkbox, or a select's option)
  function offerModes(root, modes, without) {
    Array.prototype.forEach.call(root.querySelectorAll("[data-cap]"), function (x) {
      var cap = x.getAttribute("data-cap");
      var lacks = (!!modes && modes.indexOf(cap) === -1) || (!!without && without.indexOf(cap) !== -1);
      if (x.tagName === "OPTION") {
        if (lacks && x.selected) { x.parentNode.value = ""; x.parentNode.dispatchEvent(new Event("change", {bubbles: true})); }
        x.disabled = lacks;
        return;
      }
      if (lacks) x.checked = false;
      x.disabled = lacks;
      var note = x.parentNode.querySelector("[data-cap-note]");
      if (note) note.hidden = !lacks;
    });
  }
  // CAN FD switched off: what only CAN FD has back to not asked for (it would contradict it)
  function fdOnlyOff(root, fdName, prefix) {
    root.addEventListener("change", function (e) {
      if (!e.target.matches || !e.target.matches('[name="' + fdName + '"]') || e.target.value !== "false") return;
      var non = root.querySelector('[name="' + prefix + 'fd_non_iso"]'), tdc = root.querySelector('[name="' + prefix + 'tdc_mode"]');
      if (non) non.checked = false;
      if (tdc && tdc.value) { tdc.value = ""; tdc.dispatchEvent(new Event("change", {bubbles: true})); }
    });
  }
  function initForm(form) {
    var pick = form.querySelector("[data-adapter-pick]"), found = [];
    var msg = form.querySelector("[data-form-msg]"), dirty = false;
    fdOnlyOff(form, "bus.fd", "bus.");
    form.addEventListener("input", function () { dirty = true; });
    form.addEventListener("change", function () { dirty = true; });
    window.addEventListener("beforeunload", function (e) { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
    initLists(form, function () { dirty = true; });

    function field(key) { return form.querySelector('[data-k="' + key + '"]:not([disabled])') || form.querySelector('[data-k="' + key + '"]'); }
    function put(key, value) {
      Array.prototype.forEach.call(form.querySelectorAll('[data-k="' + key + '"]'), function (f) { f.value = value; });
    }
    function loadAdapters() {
      var keep = pick.value;
      pick.disabled = true;
      api("GET", "/adapters").then(function (res) {
        pick.disabled = false;
        if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
        found = (res.data && res.data.adapters) || [];
        while (pick.options.length > 1) pick.remove(1);
        found.forEach(function (a, i) {
          var o = document.createElement("option");
          o.value = String(i);
          o.textContent = adapterLabel(a);
          pick.appendChild(o);
        });
        if (keep && +keep < found.length) pick.value = keep;
        var real = found.filter(function (a) { return a.backend !== "sim"; }).length;
        pick.options[0].textContent = real ? t("ad_pick", "— pick one to fill in the fields below —")
                                           : t("ad_none", "— no adapter found: plug it in, then ↻ —");
      });
    }
    pick.addEventListener("change", function () {
      var a = found[+pick.value];
      if (!pick.value || !a) return;
      var ad = a.adapter || {};
      var backend = ad.backend || a.backend;
      put("adapter.backend", backend);
      put("adapter.channel", backend === "pythoncan" ? "" : (a.channel || ""));
      var match = ad.match || {};
      put("adapter.match.serial", match.serial !== undefined ? match.serial : (a.serial || ""));
      put("adapter.match.usb_path", match.usb_path !== undefined ? match.usb_path : "");
      var pc = ad.pythoncan || {};
      if (backend === "pythoncan") {
        put("adapter.pythoncan.interface", pc.interface || a.interface || "");
        put("adapter.pythoncan.channel", pc.channel || a.channel || "");
      }
      var sel = field("adapter.backend");
      if (sel) sel.dispatchEvent(new Event("change", {bubbles: true}));   // (app.js shows its fields)
      if (a.caps && a.caps.indexOf("fd") === -1) {
        put("bus.fd", "false");
        var fd = field("bus.fd");
        if (fd) fd.dispatchEvent(new Event("change", {bubbles: true}));
      }
      // (python-can: a Kvaser channel's modes through CANlib, none for other interfaces)
      offerModes(form, Array.isArray(a.modes) ? a.modes : (backend === "pythoncan" ? [] : a.modes), a.lacks);
      var name = field("name");
      if (name && !name.value) name.value = backend === "sim" ? "sim" : (a.channel || a.label || "").replace(/\s+/g, "-");
      dirty = true;
    });
    form.querySelector("[data-adapter-refresh]").addEventListener("click", loadAdapters);
    loadAdapters();

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (form.reportValidity && !form.reportValidity()) return;
      // Apply (live: ser2netweb/live.py), or "Apply and save as default" (data-save-default:
      // .../save-default after it; refused, the change stays live and the form says why)
      var buttons = Array.prototype.slice.call(form.querySelectorAll('button[type="submit"]'));
      var asDefault = !!(e.submitter && e.submitter.hasAttribute("data-save-default"));
      var id = form.getAttribute("data-bid");
      var body = formJson(form), isNew = !id;
      buttons.forEach(function (b) { busy(b, true); });
      (isNew ? api("POST", "/buses", body) : api("PATCH", "/buses/" + encodeURIComponent(id), body)).then(function (res) {
        if (!res.ok || !asDefault) return [res, null];
        return api("POST", "/buses/" + encodeURIComponent((res.data || {}).id) + "/save-default")
          .then(function (saved) { return [res, saved]; });
      }).then(function (both) {
        var res = both[0], saved = both[1];
        buttons.forEach(function (b) { busy(b, false); });
        if (!res.ok) {
          if (res.status !== 401) CAN.banner(msg, "error", CAN.failText(res), null, true);
          return;
        }
        dirty = false;
        var d = res.data || {}, warnings = (d.warnings || []).slice();
        if (saved && !saved.ok)
          warnings.push(t("not_default", "It was applied live, but not saved as default: {0}", CAN.failText(saved)));
        var page = CAN.base() + "/can/" + encodeURIComponent(d.id);
        if (!warnings.length) { location.href = page; return; }
        // applied, with something to know: shown here, the form now edits that bus
        form.setAttribute("data-bid", d.id);
        form.setAttribute("data-can-form", "edit");
        try { history.replaceState(history.state, "", page + "/edit"); } catch (err) {}
        var b = CAN.banner(msg, "warn", t("saved_warnings", "Applied. Note:"), warnings, true);
        var a = el("a", "", t("open_bus", "Open the bus’s page"));
        a.href = page;
        b.appendChild(a);
      });
    });
  }

  // ------------------------------------------------------------ the bus's page: tabs
  function initTabs(page) {
    // the bus's own tab list only: the History tab has one of its own inside its panel
    // (Sessions / Events, history.js), which choosing a tab here must not touch
    var list = page.querySelector("[data-bus-tabs]");
    var tabs = list ? Array.prototype.slice.call(list.querySelectorAll('[role="tab"]')) : [];
    if (!tabs.length) return;
    function show(tab, focus) {
      tabs.forEach(function (x) {
        var on = x === tab, p = document.getElementById(x.getAttribute("aria-controls"));
        x.setAttribute("aria-selected", on ? "true" : "false");
        x.tabIndex = on ? 0 : -1;
        if (p) p.hidden = !on;
      });
      if (focus) tab.focus();
      var key = tab.getAttribute("data-tab");
      try { history.replaceState(history.state, "", "#" + key); } catch (e) {}
      var p = document.getElementById(tab.getAttribute("aria-controls"));
      // what refreshes itself in the panel (the clients, the log: hx-trigger "refreshTab")
      // is refreshed at once; the event does not bubble, so a loader is asked once, not again
      // through an hx-get button inside it (the log's Refresh)
      if (p && window.htmx) Array.prototype.forEach.call(p.querySelectorAll('[hx-trigger*="refreshTab"]'), function (x) {
        x.dispatchEvent(new CustomEvent("refreshTab", {bubbles: false}));
      });
      document.dispatchEvent(new CustomEvent("can:tab", {detail: key}));
    }
    tabs.forEach(function (tab, i) {
      tab.addEventListener("click", function () { show(tab, false); });
      tab.addEventListener("keydown", function (e) {
        var j = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : -2;
        if (j === -2) return;
        e.preventDefault();
        show(tabs[(j + tabs.length) % tabs.length], true);
      });
    });
    // the tab the address names (#ids ...): at the start, and when a link changes it
    function fromHash() {
      var wanted = location.hash.replace("#", "");
      var tab = tabs.filter(function (x) { return x.getAttribute("data-tab") === wanted; })[0];
      if (tab && tab.getAttribute("aria-selected") !== "true") show(tab, false);
    }
    window.addEventListener("hashchange", fromHash);
    fromHash();
  }
  // a panel that refreshes itself is not refreshed while its tab is hidden (it is as soon
  // as the tab is shown: show() above)
  document.addEventListener("htmx:beforeRequest", function (e) {
    var x = e.detail.elt;
    if (x && x.closest && x.closest("[data-tab-panel][hidden]")) e.preventDefault();
  });
  function visible(panel) { return panel && !panel.hidden && !document.hidden; }
  // `fn` every `ms` while `panel` is shown (and once at once when it is shown)
  function whileShown(panel, key, ms, fn) {
    if (!panel) return;
    var timer = 0;
    function tick() { clearTimeout(timer); if (visible(panel)) { fn(); timer = setTimeout(tick, ms); } }
    document.addEventListener("can:tab", function (e) { if (e.detail === key) tick(); });
    document.addEventListener("visibilitychange", tick);
    tick();
  }

  // ------------------------------------------------------------ identifiers
  function initIds(page, id) {
    var panel = page.querySelector('[data-tab-panel="ids"]');
    if (!panel) return;
    var body = panel.querySelector("[data-ids-body]"), count = panel.querySelector("[data-ids-count]");
    var box = panel.querySelector("[data-ids-filter]"), sortSel = panel.querySelector("[data-ids-sort]");
    var rows = {}, last = [], filter = null, inFlight = false, changed = [];
    var L = {id: "ID", count: t("ids_count", "Count"), rate: t("ids_rate", "Rate"),
             period: t("ids_period", "Period (ms)"), data: t("ids_data", "Last data"), age: t("ids_age", "Last seen")};
    function num(v, d) { return v === null || v === undefined ? "–" : (+v).toFixed(d); }
    function age(ms) {
      if (ms < 1000) return t("ids_now", "now");
      if (ms < 60000) return t("ids_s_ago", "{0} s ago", Math.floor(ms / 1000));
      if (ms < 3600000) return t("ids_min_ago", "{0} min ago", Math.floor(ms / 60000));
      return t("ids_h_ago", "{0} h ago", Math.floor(ms / 3600000));
    }
    function row(r) {
      var tr = el("tr"), cells = {};
      ["id", "count", "rate", "period", "data", "age"].forEach(function (k) {
        var td = el("td", k === "data" ? "mono ids-data" : "mono");
        td.setAttribute("data-label", L[k]);
        cells[k] = td;
        tr.appendChild(td);
      });
      tr._cells = cells;
      tr._bytes = [];
      return tr;
    }
    function update(tr, r) {
      var c = tr._cells;
      var idText = r.id + (r.rtr ? " RTR" : "") + (r.fd ? " FD" : ""), idKey = idText + (r.timeout ? "!" : "");
      if (tr._idKey !== idKey) {
        tr._idKey = idKey;
        c.id.textContent = idText;
        if (r.timeout) { c.id.appendChild(document.createTextNode(" ")); c.id.appendChild(el("span", "tag tag-warn", t("ids_silent", "silent"))); }
      }
      c.count.textContent = String(r.count) + (r.tx ? " (" + t("ids_tx", "{0} sent", r.tx) + ")" : "");
      c.rate.textContent = r.period_avg_ms ? (1000 / r.period_avg_ms).toFixed(1) + "/s" : "–";
      c.period.textContent = num(r.period_min_ms, 1) + " / " + num(r.period_avg_ms, 1) + " / " + num(r.period_max_ms, 1);
      c.age.textContent = age(r.age_ms || 0);
      // the data, a span per byte: one that changed since the last refresh is marked
      var bytes = (r.data || "").match(/../g) || [];
      if (r.rtr) bytes = [];
      while (tr._bytes.length > bytes.length) c.data.removeChild(tr._bytes.pop());
      for (var i = 0; i < bytes.length; i++) {
        var b = tr._bytes[i], text = bytes[i].toUpperCase();
        if (!b) { b = el("span", "byte", text); c.data.appendChild(b); tr._bytes.push(b); continue; }
        if (b.textContent !== text) {
          b.textContent = text;
          changed.push(b);
        }
      }
      if (r.rtr && c.data.textContent !== t("tr_remote", "remote request")) c.data.textContent = t("tr_remote", "remote request");
    }
    // the changed bytes' fade starts again: one layout for all of them, not one per byte
    function flash() {
      changed.forEach(function (b) { b.classList.remove("chg"); });
      if (changed.length) void body.offsetWidth;
      changed.forEach(function (b) { b.classList.add("chg"); });
      changed = [];
    }
    function sortKey(r) {
      var s = sortSel.value;
      if (s === "count") return -r.count;
      if (s === "rate") return r.period_avg_ms ? r.period_avg_ms : Infinity;
      if (s === "period") return r.period_avg_ms === null ? Infinity : r.period_avg_ms;
      if (s === "age") return r.age_ms;
      return (r.can_id & 0x80000000 ? 0x40000000 : 0) + (r.can_id & 0x1FFFFFFF);
    }
    function render() {
      var shown = last.filter(function (r) { return !filter || CAN.idMatches(filter, r.can_id); });
      shown.sort(function (a, b) { return sortKey(a) - sortKey(b) || a.can_id - b.can_id; });
      var keep = {};
      if (!shown.length) {
        Object.keys(rows).forEach(function (k) { if (rows[k].parentNode) rows[k].parentNode.removeChild(rows[k]); });
        rows = {};
        body.textContent = "";
        var tr = el("tr", "empty"), td = el("td", "muted", last.length ? t("ids_no_match", "No identifier matches the filter.")
                                                                      : t("ids_none", "No frames on the bus yet."));
        td.colSpan = 6;
        tr.appendChild(td);
        body.appendChild(tr);
      } else {
        var empty = body.querySelector("tr.empty");
        if (empty) body.removeChild(empty);
        shown.forEach(function (r, i) {
          var k = String(r.can_id), tr = rows[k] || (rows[k] = row(r));
          keep[k] = true;
          update(tr, r);
          if (body.children[i] !== tr) body.insertBefore(tr, body.children[i] || null);
        });
        Object.keys(rows).forEach(function (k) {
          if (!keep[k]) { if (rows[k].parentNode) rows[k].parentNode.removeChild(rows[k]); delete rows[k]; }
        });
        flash();
      }
      var said = filter ? t("ids_shown", "{0} of {1} shown", shown.length, last.length) : tn("ids_total", "{0} identifier", "{0} identifiers", last.length);
      if (count.textContent !== said) count.textContent = said;
    }
    function poll() {
      if (inFlight) return;
      inFlight = true;
      api("GET", "/buses/" + encodeURIComponent(id) + "/ids").then(function (res) {
        inFlight = false;
        if (!res.ok) { panel.classList.add("stale"); panel.setAttribute("data-stale", tr("stale", "not up to date")); return; }
        panel.classList.remove("stale");
        last = (res.data && res.data.ids) || [];
        render();
      });
    }
    box.addEventListener("input", function () {
      var p = CAN.parseIds(box.value);
      box.setCustomValidity(p.bad ? t("ids_bad", "Not an identifier, a range (7E0-7EF) or ID/mask (100/700): {0}", p.bad) : "");
      if (p.bad) return;
      filter = p.list.length ? p.list : null;
      render();
    });
    sortSel.addEventListener("change", render);
    whileShown(panel, "ids", 1000, poll);
  }

  // ------------------------------------------------------------ transmit
  function initTransmit(page, id) {
    var panel = page.querySelector('[data-tab-panel="transmit"]');
    if (!panel) return;
    var fdBus = page.getAttribute("data-bus-fd") === "1";
    var form = panel.querySelector("[data-can-send]"), check = form.querySelector("[data-send-check]");
    var results = form.querySelector("[data-send-results]");
    var f = function (n) { return form.querySelector('[name="' + n + '"]'); };
    // what is typed: an ID that fits, data of a length the frame can have
    function frame() {
      var idText = f("id").value.trim(), ext = f("ext").checked, rtr = f("rtr").checked;
      var fd = fdBus && f("fd").checked, brs = fd && f("brs").checked;
      var bytes = rtr ? [] : CAN.hexBytes(f("data").value), problem = "";
      var n = /^[0-9a-f]{1,8}$/i.test(idText) ? parseInt(idText, 16) : -1;
      if (n < 0) problem = idText ? t("tx_bad_id", "The ID is 1 to 8 hex digits.") : "";
      else if (!ext && n > 0x7FF) problem = t("tx_id_29", "An 11-bit ID is at most 7FF: tick “29-bit ID” for a larger one.");
      else if (n > 0x1FFFFFFF) problem = t("tx_id_big", "A 29-bit ID is at most 1FFFFFFF.");
      else if (bytes === null) problem = t("tx_bad_data", "The data is hex bytes: two digits each (DE AD BE EF).");
      else if (rtr && fd) problem = t("tx_rtr_fd", "CAN FD has no remote requests.");
      else if (!fd && bytes.length > 8) problem = t("tx_too_long", "A classic frame carries at most 8 bytes (this is {0}).", bytes.length);
      else if (fd && CAN.FD_LENGTHS.indexOf(bytes.length) === -1)
        problem = t("tx_fd_len", "A CAN FD frame carries 0–8, 12, 16, 20, 24, 32, 48 or 64 bytes (this is {0}).", bytes.length);
      // a DLC of 9..15 (cc-len8-dlc): a classic data frame of 8 bytes
      var raw = f("rawdlc") && !f("rawdlc").closest("[hidden]") ? +f("rawdlc").value || 0 : 0;
      if (raw && !problem && (fd || rtr || !bytes || bytes.length !== 8))
        problem = t("tx_raw_dlc", "A DLC of 9 to 15 is for a classic frame with 8 data bytes.");
      var dlc = +f("len").value || 0;
      var body = {id: idText + (ext ? "x" : ""), data: bytes ? CAN.hex(bytes, "") : "",
                  rtr: rtr, fd: fd, brs: brs, len: rtr ? dlc : (bytes ? bytes.length : 0)};
      if (raw) body.dlc = raw;
      return {problem: problem, n: n, body: body, bytes: bytes};
    }
    function recheck() {
      form.querySelector("[data-send-dlc]").hidden = !f("rtr").checked;
      f("data").disabled = f("rtr").checked;
      var fr = frame();
      check.textContent = fr.problem || (fr.bytes && fr.n >= 0 && !f("rtr").checked ? tn("tx_bytes", "{0} byte", "{0} bytes", fr.bytes.length) : "");
      check.className = fr.problem ? "sub warn-text" : "sub";
      f("id").setCustomValidity(fr.problem && /ID/.test(fr.problem) ? fr.problem : "");
    }
    form.addEventListener("input", recheck);
    form.addEventListener("change", recheck);
    // what the bus carries now (CAN FD frames; a DLC of 9 to 15): the header strip says it,
    // also after a change made in the Settings tab or by somebody else
    function carries() {
      var h = document.querySelector("#can-header [data-carries-fd]"), rawdlc = f("rawdlc");
      if (!h) return;
      var fd = h.getAttribute("data-carries-fd") === "1", len8 = h.getAttribute("data-carries-len8") === "1";
      if (fd === fdBus && (!rawdlc || len8 === !rawdlc.closest("label").hidden)) return;
      fdBus = fd;
      page.setAttribute("data-bus-fd", fd ? "1" : "0");
      Array.prototype.forEach.call(panel.querySelectorAll("[data-fd-only]"), function (x) { x.hidden = !fd; });
      if (rawdlc) rawdlc.closest("label").hidden = !len8;
      recheck();
    }
    document.addEventListener("htmx:afterSettle", function (e) {
      if (e.target && e.target.id === "can-header") carries();
    });
    function result(text, ok, line) {
      var li = el("li", ok ? "ok-text" : "warn-text");
      var d = new Date();
      li.textContent = (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes() +
        ":" + (d.getSeconds() < 10 ? "0" : "") + d.getSeconds() + "  " + line + " — " + text;
      results.insertBefore(li, results.firstChild);
      while (results.children.length > 10) results.removeChild(results.lastChild);
    }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var fr = frame();
      if (fr.problem || fr.n < 0) { recheck(); f("id").reportValidity(); return; }
      var line = CAN.idText((fr.body.id.slice(-1) === "x" ? 0x80000000 : 0) + fr.n) + (fr.body.fd ? "##" : "#") +
                 (fr.body.rtr ? "R" + (fr.body.len || "") : fr.body.data.toUpperCase()) +
                 (fr.body.dlc ? "_" + fr.body.dlc.toString(16).toUpperCase() : "");
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      api("POST", "/buses/" + encodeURIComponent(id) + "/send", fr.body).then(function (res) {
        busy(go, false);
        if (!res.ok) { if (res.status !== 401) result(CAN.failText(res), false, line); return; }
        var r = ((res.data && res.data.results) || [])[0] || {};
        result(CAN.resultText(r.result, r.error) + (r.result === "sent" && r.seq ? " (#" + r.seq + ")" : ""),
               r.result === "sent", line);
      });
    });
    recheck();

    // ---- the periodic list
    var pbody = panel.querySelector("[data-periodic-body]"), pform = panel.querySelector("[data-can-periodic]");
    var editing = null, perInFlight = false;
    var PL = {id: "ID", data: t("per_data", "Data"), period: t("per_period", "Period (ms)"), sent: t("per_sent", "Sent"), note: t("per_note", "Note")};
    function cell(tr, key, text, cls) {
      var td = el("td", cls || "", text);
      if (key) td.setAttribute("data-label", PL[key]);
      tr.appendChild(td);
      return td;
    }
    function jobRow(j, own) {
      var tr = el("tr");
      var idc = cell(tr, "id", j.can_id + (j.fd ? " FD" : "") + (j.brs ? " BRS" : ""), "mono");
      if (own && !j.enabled) { idc.appendChild(document.createTextNode(" ")); idc.appendChild(el("span", "tag", t("per_paused", "not sending"))); }
      else if (own && !j.running) { idc.appendChild(document.createTextNode(" ")); idc.appendChild(el("span", "tag tag-warn", t("per_waiting", "waits for the bus"))); }
      if (!own) { idc.appendChild(document.createTextNode(" ")); idc.appendChild(el("span", "tag", t("per_client", "a client’s"))); }
      cell(tr, "data", (j.data || "").toUpperCase().replace(/(..)(?!$)/g, "$1 "), "mono");
      var per = (+j.period_ms).toString() + (j.measured_period_ms ? " (" + (+j.measured_period_ms).toFixed(1) + ")" : "");
      cell(tr, "period", per, "mono");
      var sent = j.sent === null || j.sent === undefined ? "–" : String(j.sent);
      if (j.skipped) sent += " · " + t("per_skipped", "{0} skipped", j.skipped);
      if (j.failed) sent += " · " + t("per_failed", "{0} failed", j.failed);
      cell(tr, "sent", sent, "mono");
      cell(tr, "note", j.note || "");
      var td = el("td", "col-actions"), acts = el("div", "row-actions");
      td.appendChild(acts);
      if (own) {
        var ed = el("button", "btn sm", t("per_edit", "Edit"));
        ed.type = "button";
        ed.id = "per-" + j.id + "-edit";
        ed.addEventListener("click", function () { edit(j); });
        acts.appendChild(ed);
      }
      if (own || page.getAttribute("data-is-admin") === "1") {
        var rm = el("button", "btn sm danger", t("per_remove", "Remove"));
        rm.type = "button";
        rm.id = "per-" + j.id + "-remove";
        rm.addEventListener("click", function () {
          if (!window.confirm(t("q_per_remove", "Stop sending {0} every {1} ms and remove it?", j.can_id, j.period_ms))) return;
          busy(rm, true);
          api("DELETE", "/buses/" + encodeURIComponent(id) + "/periodic/" + encodeURIComponent(j.id)).then(function (res) {
            busy(rm, false);
            if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
            if (editing && editing.id === j.id) endEdit();
            renderJobs(res.data);
          });
        });
        acts.appendChild(rm);
      }
      tr.appendChild(td);
      return tr;
    }
    function renderJobs(d) {
      var own = (d && d.periodic) || [], others = (d && d.session_jobs) || [];
      pbody.textContent = "";
      own.forEach(function (j) { pbody.appendChild(jobRow(j, true)); });
      others.forEach(function (j) { pbody.appendChild(jobRow(j, false)); });
      if (!own.length && !others.length) {
        var tr = el("tr", "empty"), td = el("td", "muted", t("per_none", "No periodic frames."));
        td.colSpan = 6;
        tr.appendChild(td);
        pbody.appendChild(tr);
      }
    }
    function loadJobs() {
      if (perInFlight) return;
      perInFlight = true;
      api("GET", "/buses/" + encodeURIComponent(id) + "/periodic").then(function (res) {
        perInFlight = false;
        // (its counts change while frames go out: not under a pressed pointer or a
        // selection, CAN.redraw)
        if (res.ok) CAN.redraw(pbody, function () { renderJobs(res.data); });
      });
    }
    var pf = function (n) { return pform.querySelector('[name="' + n + '"]'); };
    function edit(j) {
      editing = j;
      pf("id").value = j.can_id;
      pf("data").value = (j.data || "").toUpperCase();
      pf("period_ms").value = j.period_ms;
      pf("note").value = j.note || "";
      pf("enabled").checked = j.enabled !== false;
      pf("fd").checked = !!j.fd;
      pf("brs").checked = !!j.brs;
      pform.querySelector("[data-per-save]").textContent = t("per_save", "Apply changes");
      pform.querySelector("[data-per-cancel]").hidden = false;
      pf("id").focus();
    }
    function endEdit() {
      editing = null;
      pform.reset();
      pform.querySelector("[data-per-save]").textContent = t("per_add", "Add");
      pform.querySelector("[data-per-cancel]").hidden = true;
    }
    pform.querySelector("[data-per-cancel]").addEventListener("click", endEdit);
    pform.addEventListener("submit", function (e) {
      e.preventDefault();
      var bytes = CAN.hexBytes(pf("data").value);
      if (bytes === null) { CAN.say("error", t("tx_bad_data", "The data is hex bytes: two digits each (DE AD BE EF).")); return; }
      var body = {can_id: pf("id").value.trim(), data: CAN.hex(bytes, ""), period_ms: +pf("period_ms").value,
                  enabled: pf("enabled").checked, note: pf("note").value,
                  fd: fdBus && pf("fd").checked, brs: fdBus && pf("fd").checked && pf("brs").checked};
      var go = pform.querySelector("[data-per-save]"), old = editing;
      busy(go, true);
      // an edit is the new frame added, then the old one removed (a frame is never missing)
      api("POST", "/buses/" + encodeURIComponent(id) + "/periodic", body).then(function (res) {
        if (!res.ok) { busy(go, false); if (res.status !== 401) CAN.say("error", CAN.failText(res)); return null; }
        (res.data && res.data.warnings || []).forEach(function (w) { CAN.say("warn", w); });
        if (!old) return res;
        return api("DELETE", "/buses/" + encodeURIComponent(id) + "/periodic/" + encodeURIComponent(old.id));
      }).then(function (res) {
        busy(go, false);
        if (!res) return;
        endEdit();
        if (res.ok) renderJobs(res.data); else loadJobs();
      });
    });
    whileShown(panel, "transmit", 3000, loadJobs);

    // ---- locks
    var lform = panel.querySelector("[data-can-lock]");
    if (lform) {
      var lf = function (n) { return lform.querySelector('[name="' + n + '"]'); };
      var kinds = function () { return ["tx", "config"].filter(function (k) { return lf(k).checked; }); };
      lform.addEventListener("submit", function (e) {
        e.preventDefault();
        if (!kinds().length) { CAN.say("error", t("lock_kinds", "Tick what to lock: transmit, settings or both.")); return; }
        api("POST", "/buses/" + encodeURIComponent(id) + "/lock", {kinds: kinds(), minutes: +lf("minutes").value, note: lf("note").value})
          .then(function (res) {
            if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
            var l = (res.data && res.data.lock) || {};
            CAN.say("ok", t("lock_taken", "You hold the lock until {0}.", clock(l.until || 0)));
            refreshHeader();
          });
      });
      function release(force) {
        var q = "/buses/" + encodeURIComponent(id) + "/lock?kinds=tx,config" + (force ? "&force=true" : "");
        api("DELETE", q).then(function (res) {
          if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
          var gone = (res.data && res.data.released) || [];
          CAN.say("ok", gone.length ? t("lock_released", "Lock released.") : t("lock_none", "You held no lock."));
          refreshHeader();
        });
      }
      lform.querySelector("[data-lock-release]").addEventListener("click", function () { release(false); });
      var brk = lform.querySelector("[data-lock-break]");
      if (brk) brk.addEventListener("click", function () {
        if (window.confirm(t("q_lock_break", "Break every lock of this bus, also those others hold?"))) release(true);
      });
    }
  }

  // ------------------------------------------------------------ live settings
  function initSettings(page, id) {
    var form = page.querySelector("[data-can-settings]");
    if (!form) return;
    var out = form.querySelector("[data-settings-result]");
    fdOnlyOff(form, "fd", "");
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (form.reportValidity && !form.reportValidity()) return;
      var body = {}, problem = "";
      Array.prototype.forEach.call(form.querySelectorAll("[data-s]"), function (f) {
        if (f.disabled) return;
        var k = f.getAttribute("data-s"), v = f.type === "checkbox" ? f.checked : f.value;
        if (f.tagName === "SELECT" && v === "custom") {
          var c = f.parentNode.querySelector('[name="' + f.getAttribute("data-custom") + '"]');
          v = c ? c.value : "";
        }
        if (f.getAttribute("data-st") === "text") v = String(v);   // (the TDC mode)
        else if (v === "true" || v === "false") v = v === "true";
        else if (typeof v === "string" && /point/.test(k)) v = Number(v);
        else if (typeof v === "string") {
          var n = v.trim() ? CAN.whole(v) : 0;
          if (n === null) problem = t("tool_bad_int", "{0}: enter a whole number.", k);
          v = n;
        }
        body[k] = v;
      });
      if (problem) { CAN.banner(out, "error", problem, null, true); return; }
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      api("PUT", "/buses/" + encodeURIComponent(id) + "/settings", body).then(function (res) {
        busy(go, false);
        if (!res.ok) { if (res.status !== 401) CAN.banner(out, "error", CAN.failText(res), null, true); return; }
        var s = (res.data && res.data.settings) || {};
        if (s.ok === false || s.differs)
          CAN.banner(out, "warn", t("set_differs", "Applied, but the adapter runs something else:") + " " + (s.warning || ""), null, true);
        else CAN.banner(out, "ok", t("set_done", "Applied: the adapter runs the new settings now."), null, true);
        refreshHeader();
      });
    });
  }

  // ------------------------------------------------------------ lending (USB/IP)
  function initLending(page, id) {
    var panel = page.querySelector('[data-tab-panel="lending"]');
    if (!panel) return;
    var box = panel.querySelector("[data-lend]"), form = panel.querySelector("[data-can-lend]");
    var giveBack = form ? form.querySelector("[data-lend-return]") : null;
    var skew = 0, lease = null, countdown = 0, inFlight = false;
    var STATES = {reserved: ["lend_reserved", "waiting for the PC to attach it"],
                  attaching: ["lend_attaching", "the PC is attaching it"],
                  attached: ["lend_attached", "attached to {0}"],
                  detached: ["lend_detached", "the PC went away: it may attach it again for a while"]};
    function snippet(key, label, lines) {
      var wrap = el("div", "snippet");
      wrap.appendChild(el("div", "snippet-k", label));
      lines.forEach(function (line, i) {
        var r = el("div", "snippet-row"), code = el("code", "mono token-box", line), b = el("button", "btn sm", t("copy", "Copy"));
        b.type = "button";
        b.id = "lend-" + key + "-" + i + "-copy";
        b.setAttribute("data-copy", "");
        r.appendChild(code);
        r.appendChild(b);
        wrap.appendChild(r);
      });
      return wrap;
    }
    function left() {
      if (!lease) return "";
      var s = Math.max(0, Math.round(lease.until - (Date.now() / 1000 + skew)));
      var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
      return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (sec < 10 ? "0" : "") + sec;
    }
    function render(d) {
      if (typeof d.server_time === "number") skew = d.server_time - Date.now() / 1000;
      lease = d.lease || null;
      box.textContent = "";
      clearInterval(countdown);
      if (lease) {
        var st = STATES[lease.state] || [null, lease.state];
        var p = el("div", "banner warn");
        p.appendChild(document.createTextNode(t("lend_text", "Lent to {0} from {1} until {2}", lease.user, lease.client, clock(lease.until)) + " · "));
        p.appendChild(document.createTextNode(st[0] ? t(st[0], st[1], lease.peer || lease.client) : st[1]));
        p.appendChild(document.createTextNode(" · "));
        var cd = el("span", "mono", t("lend_left", "{0} left", left()));
        p.appendChild(cd);
        box.appendChild(p);
        countdown = setInterval(function () { cd.textContent = t("lend_left", "{0} left", left()); }, 1000);
        if (d.commands) {
          box.appendChild(el("p", "sub", t("lend_how", "On your PC, within the lease (as administrator / with sudo):")));
          box.appendChild(snippet("linux", "Linux", d.commands.linux || []));
          box.appendChild(snippet("windows", t("lend_windows", "Windows (usbip-win2)"), d.commands.windows || []));
          box.appendChild(snippet("detach", t("lend_detach", "To detach it again (then give it back here)"),
                                  (d.commands.linux_detach || []).concat(d.commands.windows_detach || [])));
        }
      } else if (d.available) {
        box.appendChild(el("div", "banner ok", t("lend_free", "The adapter can be lent now (to this browser’s address).")));
      } else {
        box.appendChild(el("div", "banner warn", d.problem || t("lend_no", "The adapter can’t be lent now.")));
      }
      if (form) {
        var mine = lease && d.commands;
        form.querySelector('button[type="submit"]').textContent = mine ? t("lend_extend", "Extend the lease") : t("lend_take", "Lend it to this PC");
        // (d.retry: the problem is what the helper said a while ago; lending asks again)
        form.querySelector('button[type="submit"]').disabled = !mine && !d.available && !d.retry;
        if (giveBack) giveBack.hidden = !lease || !(mine || page.getAttribute("data-is-admin") === "1");
      }
    }
    function load() {
      if (inFlight) return;
      inFlight = true;
      api("GET", "/buses/" + encodeURIComponent(id) + "/lend").then(function (res) {
        inFlight = false;
        // (drawn again every time: the commands to copy are kept under a pressed pointer
        // or a selection, CAN.redraw)
        if (res.ok && res.data) CAN.redraw(box, function () { render(res.data); });
        else if (res.status !== 401) CAN.banner(box, "error", CAN.failText(res));
      });
    }
    if (form) {
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        var go = form.querySelector('button[type="submit"]');
        busy(go, true);
        api("POST", "/buses/" + encodeURIComponent(id) + "/lend", {minutes: +form.querySelector('[name="minutes"]').value}).then(function (res) {
          busy(go, false);
          if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); load(); return; }
          render(res.data);
          refreshHeader();
        });
      });
      if (giveBack) giveBack.addEventListener("click", function () {
        if (!window.confirm(t("q_lend_return", "Give the adapter back? A PC that still has it attached loses it, and the bus is shared again."))) return;
        busy(giveBack, true);
        api("DELETE", "/buses/" + encodeURIComponent(id) + "/lend").then(function (res) {
          busy(giveBack, false);
          if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
          render(res.data);
          refreshHeader();
        });
      });
    }
    whileShown(panel, "lending", 5000, load);
  }

  // ------------------------------------------------------------ "connect from your PC"
  // the server's address as this browser reaches it (behind a reverse proxy the one the
  // server saw may be another)
  function initConnect(page) {
    var box = page.querySelector(".can-connect");
    if (!box) return;
    var seen = box.getAttribute("data-server-url"), mine = location.origin + CAN.base();
    if (!seen || seen === mine) return;
    Array.prototype.forEach.call(box.querySelectorAll(".token-box"), function (c) {
      if (c.textContent.indexOf(seen) !== -1) c.textContent = c.textContent.split(seen).join(mine);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    CAN.texts();
    var form = document.querySelector("form[data-can-form]");
    if (form) initForm(form);
    var page = document.querySelector('[data-can-page="bus"]');
    if (!page) return;
    var id = page.getAttribute("data-bid");
    initConnect(page);
    initIds(page, id);
    initTransmit(page, id);
    initSettings(page, id);
    initLending(page, id);
    initTabs(page);
  });
})();
