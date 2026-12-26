// ser2netweb CAN recordings: a bus page's Recording tab (its files, the flight recorder,
// captures with their triggers, the continuous trace for admins) and Replay tab, and the
// serial + CAN timeline's page (/can/timeline). They call /api/can/... (routes/
// can_record.py) through can.js's CAN helpers. Vanilla JS, no inline script (CSP); server
// texts go into the page as textContent only.
(function () {
  "use strict";
  var t = CAN.t, tn = CAN.tn, api = CAN.api, el = CAN.el;

  function busPath(page) { return "/buses/" + encodeURIComponent(page.getAttribute("data-bid")); }
  function busy(b, on) { if (b) b.disabled = on; }
  function pad(n, w) { var s = String(n); while (s.length < w) s = "0" + s; return s; }
  function bytes(n) {
    if (n === null || n === undefined) return "–";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
  }
  // a time (s since the epoch) as this browser's date and time of day
  function stamp(epoch) {
    var d = new Date(epoch * 1000);
    return d.getFullYear() + "-" + pad(d.getMonth() + 1, 2) + "-" + pad(d.getDate(), 2) + " " +
           pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" + pad(d.getSeconds(), 2);
  }
  // ns since the epoch (as text) as a time of day with ms
  function nsClock(ns) {
    var ms = +String(ns || "0").slice(0, -6) || 0, d = new Date(ms);
    return pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" + pad(d.getSeconds(), 2) + "." + pad(ms % 1000, 3);
  }
  function field(form, name) { return form.querySelector('[name="' + name + '"]'); }
  function val(form, name) {
    var e = field(form, name);
    return e && !e.disabled ? String(e.value || "").trim() : "";
  }
  function number(form, name) { var s = val(form, name); return s === "" ? undefined : +s; }
  function checked(form, name) { var e = field(form, name); return !!(e && !e.disabled && e.checked); }
  function hexText(s) { return String(s || "").replace(/[\s:._,-]/g, ""); }
  // the fields of one choice shown, the others hidden and left out ([data-attr="a b"])
  function showFor(box, attr, value) {
    Array.prototype.forEach.call(box.querySelectorAll("[" + attr + "]"), function (n) {
      var on = n.getAttribute(attr).split(" ").indexOf(value) >= 0;
      n.hidden = !on;
      Array.prototype.forEach.call(n.querySelectorAll("input, select, textarea"), function (i) { i.disabled = !on; });
      if (/^(INPUT|SELECT|TEXTAREA)$/.test(n.tagName)) n.disabled = !on;
    });
  }
  function mine(job, page) {
    return job.user === page.getAttribute("data-user") || page.getAttribute("data-is-admin") === "1";
  }
  var STATES = {starting: ["rec_starting", "starting", ""], running: ["rec_running", "running", "tag-ok"],
                done: ["rec_done", "done", ""], cancelled: ["rec_cancelled", "cancelled", "tag-warn"],
                error: ["rec_error", "failed", "tag-danger"]};
  function stateText(state) { var s = STATES[state]; return s ? t(s[0], s[1]) : state; }
  function stateTag(state, text, cls) {
    var s = STATES[state] || [null, state, ""];
    return el("span", "tag " + (cls !== undefined ? cls : s[2]), text || (s[0] ? t(s[0], s[1]) : s[1]));
  }
  function button(text, cls, id, fn) {
    var b = el("button", "btn sm" + (cls ? " " + cls : ""), text);
    b.type = "button";
    if (id) b.id = id;
    b.addEventListener("click", function () { fn(b); });
    return b;
  }
  // a list of cards kept by key: redrawn only when a card's JSON changed, and not while a
  // pointer is pressed in the list or text in it is selected (CAN.redraw: a click on a
  // card's button whose release came after a redraw of its counts was lost)
  function Cards(box, empty) {
    var cards = {};
    return function (items, make) {
      return CAN.redraw(box, function () {
        if (!items.length) {   // (a live region: its text is put in once, not at every poll)
          var only = box.children.length === 1 ? box.firstElementChild : null;
          cards = {};
          if (only && only.className === "muted" && only.textContent === empty) return;
          box.textContent = "";
          box.appendChild(el("p", "muted", empty));
          return;
        }
        // (what is no card: the empty list's text, why an earlier poll failed)
        Array.prototype.slice.call(box.children).forEach(function (x) { if (!x.hasAttribute("data-card")) box.removeChild(x); });
        var keep = {};
        items.forEach(function (it, i) {
          var key = JSON.stringify(it), c = cards[it.id];
          keep[it.id] = true;
          if (!c || c._key !== key) {
            var made = make(it);
            made._key = key;
            made.setAttribute("data-card", it.id);
            if (c && c.parentNode === box) box.replaceChild(made, c);
            c = cards[it.id] = made;
          }
          if (box.children[i] !== c) box.insertBefore(c, box.children[i] || null);
        });
        Object.keys(cards).forEach(function (id) {
          if (keep[id]) return;
          if (cards[id].parentNode === box) box.removeChild(cards[id]);
          delete cards[id];
        });
      });
    };
  }
  // why a list's poll failed, in its place until one answers (said once, not at every poll)
  function trouble(box, res) {
    var text = CAN.failText(res), b = box.children.length === 1 ? box.querySelector(".banner.error") : null;
    if (res.status !== 401 && !(b && b.parentNode === box && b.textContent === text)) CAN.banner(box, "error", text);
  }
  // a GET under /api/can as a file to save (its name from the answer), or why not
  function download(path, fallback) {
    return fetch(CAN.base() + "/api/can" + path, {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      if (!r.ok) return r.text().then(function (text) {
        var data = null;
        try { data = JSON.parse(text); } catch (e) {}
        return {ok: false, status: r.status, data: data, text: text};
      });
      var disp = r.headers.get("Content-Disposition") || "", m = /filename\*=utf-8''([^;]+)|filename="([^"]+)"/i.exec(disp);
      var name = m ? (m[1] ? decodeURIComponent(m[1]) : m[2]) : fallback;
      var headers = r.headers;
      return r.blob().then(function (blob) {
        var link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = name;
        document.body.appendChild(link);
        link.click();
        setTimeout(function () { URL.revokeObjectURL(link.href); link.parentNode.removeChild(link); }, 1000);
        return {ok: true, status: r.status, name: name, size: blob.size, headers: headers};
      });
    }, function () { return {ok: false, status: 0, data: null, text: ""}; });
  }
  function say(box, kind, text) {
    if (!box) return;
    box.textContent = text || "";
    box.className = "sub" + (kind === "error" ? " err-text" : kind === "ok" ? " ok-text" : "");
  }

  // ------------------------------------------------------------ the files
  var FORMAT_NAMES = {candump: "candump", asc: "Vector ASC", csv: "CSV", trc: "PEAK TRC", pcapng: "pcapng",
                      blf: "Vector BLF", "": "–"};
  function Files(page, panel) {
    var body = panel.querySelector("[data-rec-files]"), state = panel.querySelector("[data-rec-trace-state]");
    var keepLine = panel.querySelector("[data-rec-keep]"), operate = page.getAttribute("data-can-operate") === "1";
    var note = panel.querySelector("[data-rec-files-msg]");
    var last = "", inFlight = false, self = this;
    this.files = [];
    function row(f) {
      var tr = el("tr"), name = el("td", "mono rec-name");
      name.setAttribute("data-label", t("rec_file", "File"));
      var a = el("a", "", f.name), rid = "rec-" + encodeURIComponent(f.name);
      a.href = CAN.base() + "/api/can" + busPath(page) + "/recordings/" + encodeURIComponent(f.name);
      a.setAttribute("download", "");
      a.id = rid + "-file";
      name.appendChild(a);
      if (f.writing) { name.appendChild(document.createTextNode(" ")); name.appendChild(el("span", "tag tag-ok", t("rec_writing", "being written"))); }
      if (f.replaying) { name.appendChild(document.createTextNode(" ")); name.appendChild(el("span", "tag tag-warn", t("rec_replaying", "being replayed"))); }
      tr.appendChild(name);
      var cells = [[t("rec_format", "Format"), (FORMAT_NAMES[f.format] || f.format) + (f.gzip ? " · gzip" : "")],
                   [t("rec_size", "Size"), bytes(f.size)], [t("rec_time", "Last written"), stamp(f.time)]];
      cells.forEach(function (c) { var td = el("td", "", c[1]); td.setAttribute("data-label", c[0]); tr.appendChild(td); });
      var acts = el("td", "col-actions"), wrap = el("div", "row-actions");
      var dl = el("a", "btn sm", t("rec_download", "Download"));
      dl.id = rid + "-download";
      dl.href = a.href;
      dl.setAttribute("download", "");
      dl.setAttribute("aria-label", t("rec_download_named", "Download {0}", f.name));
      wrap.appendChild(dl);
      if (operate && !f.writing && !f.replaying) wrap.appendChild(button(t("rec_delete", "Delete"), "danger", rid + "-delete", function (b) {
        if (!window.confirm(t("rec_q_delete", "Delete {0}?", f.name))) return;
        busy(b, true);
        api("DELETE", busPath(page) + "/recordings/" + encodeURIComponent(f.name)).then(function (res) {
          busy(b, false);
          // (a file that can't go now: 409 with the reason in `failed`)
          var not = !res.ok && res.data && res.data.failed && res.data.failed[0];
          if (!res.ok && res.status !== 401)
            CAN.say("error", not && not.detail ? t("rec_not_deleted", "Not deleted: {0}", not.name + " (" + not.detail + ")") : CAN.failText(res));
          self.refresh();
        });
      }));
      acts.appendChild(wrap);
      tr.appendChild(acts);
      return tr;
    }
    // why nothing is written now: the disk is almost full, else the write error
    function pausedText(r) {
      if (!r.paused) return "";
      return " " + (r.paused === "the disk was almost full" ? t("rec_trace_paused", "Paused: the disk is almost full.")
                                                           : t("rec_paused_error", "Paused: the file could not be written ({0}).", r.write_error || "?"));
    }
    self.pausedText = pausedText;
    function traceText(tr, rec) {
      if (!rec || rec.trace !== true) return t("rec_trace_off", "The continuous trace is off.");
      if (!tr) return t("rec_trace_waiting", "The continuous trace is on; it runs while the bus runs.");
      var text = tr.state === "running" ? tn("rec_trace_on", "Continuous trace: on, {0} frame written, {1} lost.",
                                           "Continuous trace: on, {0} frames written, {1} lost.", tr.frames, tr.lost)
                                        : t("rec_trace_stopped", "Continuous trace: stopped.");
      if (tr.file) text += " " + t("rec_trace_file", "Now: {0}.", tr.file);
      text += pausedText(tr);
      if (tr.write_error && !tr.paused) text += " " + tr.write_error;
      if (tr.warning) text += " " + tr.warning;
      return text;
    }
    function render(d) {
      self.files = d.files || [];
      body.textContent = "";
      if (!self.files.length) {
        var tr = el("tr", "empty"), td = el("td", "muted", t("rec_none", "No recordings of this bus yet."));
        td.colSpan = 5;
        tr.appendChild(td);
        body.appendChild(tr);
      }
      self.files.forEach(function (f) { body.appendChild(row(f)); });
      if (state) state.textContent = traceText(d.trace, d.record);
      if (keepLine) {
        var k = d.keep || {};
        keepLine.textContent = tn("rec_count", "{0} file, {1} together.", "{0} files, {1} together.", self.files.length, bytes(d.bytes)) + " " +
          (k.max_age_days ? t("rec_keep_days", "Files older than {0} days are deleted.", +(+k.max_age_days).toFixed(2)) + " " : "") +
          (k.max_mb ? t("rec_keep_mb", "The oldest are deleted while all take more than {0} MB.", k.max_mb) : "");
      }
      Array.prototype.forEach.call(page.querySelectorAll("[data-rec-format] option"), function (o) {
        var have = (d.formats || {})[o.value];
        o.disabled = have === false;
        if (have === false && !o.hasAttribute("data-noted")) {
          o.setAttribute("data-noted", "");
          o.textContent += " (" + t("rec_needs_pycan", "needs python-can") + ")";
        }
      });
      document.dispatchEvent(new CustomEvent("can:recordings", {detail: d}));
    }
    this.refresh = function () {
      if (inFlight) return;
      inFlight = true;
      api("GET", busPath(page) + "/recordings").then(function (res) {
        inFlight = false;
        if (!res.ok) { if (res.status !== 401) CAN.banner(note, "error", CAN.failText(res)); return; }
        CAN.banner(note, "", "");
        var key = JSON.stringify(res.data);
        if (key === last) return;
        // (a file's size grows while it is written: not under a pressed pointer, CAN.redraw)
        if (CAN.redraw(body, function () { render(res.data); })) last = key;
      });
    };
    var all = panel.querySelector("[data-rec-delete-all]");
    if (all) all.addEventListener("click", function () {
      if (!window.confirm(t("rec_q_delete_all", "Delete every recording of this bus that is not being written?"))) return;
      busy(all, true);
      api("DELETE", busPath(page) + "/recordings").then(function (res) {
        busy(all, false);
        if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
        var d = res.data || {};
        CAN.say(d.failed && d.failed.length ? "warn" : "ok",
                tn("rec_deleted", "{0} file deleted.", "{0} files deleted.", (d.deleted || []).length) +
                (d.failed && d.failed.length ? " " + t("rec_not_deleted", "Not deleted: {0}", d.failed.map(function (f) { return f.name + " (" + f.detail + ")"; }).join(", ")) : ""));
        last = "";
        self.refresh();
      });
    });
  }

  // ------------------------------------------------------------ the flight recorder
  function exportQuery(form) {
    var q = [], add = function (k, v) { if (v !== undefined && v !== "") q.push(k + "=" + encodeURIComponent(v)); };
    add("format", val(form, "format"));
    var w = val(form, "window");
    if (w === "last") add("last_s", val(form, "last_s"));
    if (w === "seq") { add("after_seq", val(form, "after_seq")); add("until_seq", val(form, "until_seq")); }
    add("ids", val(form, "ids"));
    if (checked(form, "exclude")) add("exclude", "true");
    ["errors", "rx", "tx"].forEach(function (k) { if (!checked(form, k)) add(k, "false"); });
    if (checked(form, "gzip")) add("gzip", "true");
    if (checked(form, "python_can")) add("python_can", "true");
    return q.join("&");
  }
  function exportSpec(form) {
    var w = val(form, "window"), spec = {format: val(form, "format"), gzip: checked(form, "gzip"),
                                         python_can: checked(form, "python_can"),
                                         filter: {ids: val(form, "ids"), exclude: checked(form, "exclude"),
                                                  errors: checked(form, "errors"), rx: checked(form, "rx"), tx: checked(form, "tx")}};
    if (w === "last") spec.last_s = number(form, "last_s") || 0;
    if (w === "seq") { spec.after_seq = number(form, "after_seq") || 0; spec.until_seq = number(form, "until_seq") || 0; }
    return spec;
  }
  function initExport(page, panel, files) {
    var form = panel.querySelector("[data-rec-export]");
    if (!form) return;
    var msg = form.querySelector("[data-rec-x-msg]"), win = field(form, "window");
    function shown() { showFor(form, "data-when-window", win.value); }
    win.addEventListener("change", shown);
    shown();
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      say(msg, "", t("rec_x_working", "Exporting…"));
      download(busPath(page) + "/ring?" + exportQuery(form), "export.log").then(function (res) {
        busy(go, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var frames = +(res.headers.get("X-Frames") || 0), missing = +(res.headers.get("X-Missing") || 0);
        say(msg, "ok", tn("rec_x_done", "{1}: {0} frame.", "{1}: {0} frames.", frames, res.name) +
            (missing ? " " + tn("rec_x_missing", "{0} frame left the ring while it was read.", "{0} frames left the ring while they were read.", missing) : ""));
      });
    });
    var save = form.querySelector("[data-rec-save]");
    if (save) save.addEventListener("click", function () {
      busy(save, true);
      say(msg, "", t("rec_x_working", "Exporting…"));
      api("POST", busPath(page) + "/recordings", exportSpec(form)).then(function (res) {
        busy(save, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var r = res.data.result || {}, f = (r.files || [])[0] || res.data.id;
        if (res.data.error) say(msg, "error", res.data.error.detail || res.data.error.code);
        else say(msg, "ok", res.status === 202 ? t("rec_x_saving", "Being written: {0}", f)
                                               : tn("rec_x_saved", "Kept as {1}: {0} frame.", "Kept as {1}: {0} frames.", r.frames || 0, f));
        files.refresh();
      });
    });
  }

  // ------------------------------------------------------------ captures
  function triggerOf(fs) {
    var kind = fs.querySelector("[data-trig-kind]").value;
    if (!kind) return null;
    function v(n) { var e = fs.querySelector('[data-tk="' + n + '"]'); return e && !e.disabled ? String(e.value || "").trim() : ""; }
    function on(n) { var e = fs.querySelector('[data-tk="' + n + '"]'); return !!(e && !e.disabled && e.checked); }
    function picked(n) {
      return Array.prototype.filter.call(fs.querySelectorAll('[data-tk="' + n + '"]'), function (c) { return c.checked && !c.disabled; })
        .map(function (c) { return c.value; });
    }
    var o = {kind: kind};
    if (kind === "frame") {
      o.can_id = v("can_id");
      if (o.can_id && on("ext") && !/x$/i.test(o.can_id)) o.can_id += "x";
      o.mask = v("mask");
      o.data = hexText(v("data"));
      o.data_mask = hexText(v("data_mask"));
    } else if (kind === "error") o.classes = picked("classes");
    else if (kind === "state") o.states = picked("states");
    else if (kind === "signal") {
      o.signal = {message: v("message"), signal: v("signal"), op: v("op")};
      if (o.signal.op === "inside" || o.signal.op === "outside") { o.signal.low = +v("low"); o.signal.high = +v("high"); }
      else if (v("value") !== "") o.signal.value = +v("value");
    } else if (kind === "serial") {
      o.mapping = v("mapping");
      o.pattern = v("pattern");
      o.regex = on("regex");
      o.direction = v("direction") || "rx";
    }
    return o;
  }
  function captureSpec(form) {
    var spec = {label: val(form, "label") || "capture", format: val(form, "format"), gzip: checked(form, "gzip"),
                python_can: checked(form, "python_can"), pre_s: number(form, "pre_s") || 0,
                start: triggerOf(form.querySelector('[data-trigger="start"]')),
                stop: triggerOf(form.querySelector('[data-trigger="stop"]')),
                filter: {ids: val(form, "f_ids"), exclude: checked(form, "f_exclude"), errors: checked(form, "f_errors"),
                         rx: checked(form, "f_rx"), tx: checked(form, "f_tx")}};
    var post = number(form, "post_s");
    spec.post_s = post === undefined ? null : post;
    ["max_s", "max_mb", "arm_timeout_s", "rotate_mb", "rotate_minutes"].forEach(function (k) {
      var n = number(form, k);
      if (n !== undefined) spec[k] = n;
    });
    return spec;
  }
  function describeTrigger(tr) {
    if (!tr) return t("cap_start_now", "at once");
    var k = tr.kind;
    if (k === "frame") return t("cap_t_frame", "frame {0}", (tr.can_id || t("cap_any_id", "any ID")) + (tr.mask ? "/" + tr.mask : "") +
                                                  (tr.data ? " · " + tr.data + (tr.data_mask ? "/" + tr.data_mask : "") : ""));
    if (k === "error") return t("cap_t_error", "error frame {0}", (tr.classes || []).join(", "));
    if (k === "state") return t("cap_t_state", "bus state {0}", (tr.states || []).join(", ") || t("cap_any_change", "changes"));
    if (k === "signal") { var s = tr.signal || {}; return t("cap_t_signal", "signal {0}", (s.message || "") + "." + (s.signal || "") + " " + (s.op || "") + " " + (s.value !== undefined ? s.value : (s.low + "…" + s.high))); }
    if (k === "serial") {
      var o = document.querySelector('[data-tk="mapping"] option[value="' + String(tr.mapping || "").replace(/[^A-Za-z0-9_-]/g, "") + '"]');
      return t("cap_t_serial", "“{0}” on {1}", tr.pattern || "", o ? o.textContent : tr.mapping || "");
    }
    return t("cap_t_external", "by hand (Trigger now)");
  }
  function fileLinks(page, files, prefix) {
    var box = el("div", "rec-files");
    (files || []).forEach(function (name, i) {
      if (i) box.appendChild(document.createTextNode(" "));
      var a = el("a", "mono", name);
      a.id = prefix + "-file-" + i;
      a.href = CAN.base() + "/api/can" + busPath(page) + "/recordings/" + encodeURIComponent(name);
      a.setAttribute("download", "");
      box.appendChild(a);
    });
    return box;
  }
  // the engine's English words (the REST API's) in the page's language; what is not known
  // stays as it is
  var ENDS = {"the CAN bus stopped": ["end_bus", "the CAN bus stopped"], "cancelled": ["end_cancelled", "cancelled"],
              "not triggered": ["end_no_trigger", "the trigger never came"], "stop trigger": ["end_stop_trigger", "the stop trigger"],
              "post-trigger time over": ["end_post", "the time after the trigger is over"], "stopped": ["end_stopped", "stopped"],
              "max_s reached": ["end_max_s", "the longest time is over"], "max_mb reached": ["end_max_mb", "the largest size is reached"]};
  function endText(why) {
    if (ENDS.hasOwnProperty(why)) return t(ENDS[why][0], ENDS[why][1]);
    return why.indexOf("stopped by ") === 0 ? t("end_by", "stopped by {0}", why.slice(11)) : why;
  }
  function detailText(tr) {
    var d = tr.detail || tr.kind;
    if (d === "started") return t("cap_start_now", "at once");
    return d.indexOf("bus state ") === 0 ? t("cap_t_state", "bus state {0}", d.slice(10)) : d;
  }
  function Captures(page, panel, files) {
    var box = panel.querySelector("[data-rec-captures]"), inFlight = false, self = this;
    var draw = Cards(box, t("cap_none", "No capture of this bus in the last hour."));
    function card(j) {
      var r = j.result || {}, p = j.params || {}, running = j.state === "running" || j.state === "starting";
      var c = el("div", "job-item job-" + (running && r.phase === "armed" ? "armed" : j.state));
      var head = el("div", "diag-head");
      head.appendChild(el("strong", "", p.label || j.id));
      head.appendChild(document.createTextNode(" "));
      if (running) head.appendChild(r.phase === "armed" ? stateTag("", t("cap_armed", "armed"), "tag-warn")
                                                         : stateTag("running", t("cap_recording", "recording")));
      else head.appendChild(stateTag(j.state));
      head.appendChild(el("span", "muted", " · " + j.id + " · " + j.user + (j.started ? " · " + CAN.hhmm(j.started) : "")));
      c.appendChild(head);
      var lines = el("ul", "cell-list rec-lines");
      function line(text) { lines.appendChild(el("li", "", text)); }
      line(t("cap_starts", "Starts: {0}", describeTrigger(p.start)) + " · " +
           (p.stop ? t("cap_ends_trigger", "ends: {0}", describeTrigger(p.stop)) + (p.post_s ? " + " + p.post_s + " s" : "")
                   : p.post_s !== null && p.post_s !== undefined ? t("cap_ends_after", "ends {0} s after it", p.post_s)
                                                                 : t("cap_ends_stop", "ends when stopped")));
      if (r.trigger) line(t("cap_triggered", "Triggered at {0}: {1}", nsClock(r.trigger.ts), detailText(r.trigger)));
      if (p.pre_s && r.trigger) line(tn("cap_pre", "Before the trigger: {0} frame from the ring ({1} s of {2} s asked).",
                          "Before the trigger: {0} frames from the ring ({1} s of {2} s asked).", r.pre_frames || 0,
                          +(+(r.pre_from_ring || 0)).toFixed(3), p.pre_s));
      if (r.stop_trigger) line(t("cap_stop_at", "Stop trigger at {0}: {1}", nsClock(r.stop_trigger.ts), detailText(r.stop_trigger)));
      line(tn("cap_stats", "{0} frame recorded, {1} lost, {2}.", "{0} frames recorded, {1} lost, {2}.", r.frames || 0, r.lost || 0, bytes(r.bytes || 0)) +
           files.pausedText(r));
      if (r.end_reason) line(t("cap_end", "Ended: {0}", endText(r.end_reason)));
      c.appendChild(lines);
      if (r.files && r.files.length) c.appendChild(fileLinks(page, r.files, "cap-" + j.id));
      if (j.error) c.appendChild(el("div", "banner error", j.error.detail || j.error.code));
      if (running && mine(j, page) && page.getAttribute("data-can-operate") === "1") {
        var acts = el("div", "row-actions start");
        if (r.phase === "armed" || (p.stop && !r.stop_trigger))
          acts.appendChild(button(t("cap_fire", "Trigger now"), "", "cap-" + j.id + "-fire", function (b) { call(b, j, "fire"); }));
        acts.appendChild(button(t("cap_stop", "Stop"), "danger", "cap-" + j.id + "-stop", function (b) { call(b, j, "stop"); }));
        c.appendChild(acts);
      }
      return c;
    }
    function call(b, j, what) {
      busy(b, true);
      api("POST", busPath(page) + "/captures/" + encodeURIComponent(j.id) + "/" + what, what === "fire" ? {} : undefined).then(function (res) {
        busy(b, false);
        if (!res.ok && res.status !== 401) CAN.say("error", CAN.failText(res));
        self.refresh();
        files.refresh();
      });
    }
    this.refresh = function () {
      if (inFlight) return;
      inFlight = true;
      api("GET", busPath(page) + "/captures").then(function (res) {
        inFlight = false;
        if (!res.ok) { trouble(box, res); return; }
        var caps = res.data.captures || [];
        // (the files table follows when a capture begins a file or ends)
        var shape = JSON.stringify(caps.map(function (j) { return [j.id, j.state, (j.result || {}).files]; }));
        if (shape !== self._shape) { self._shape = shape; files.refresh(); }
        draw(caps, card);
      });
    };
  }
  function initCaptureForm(page, panel, caps) {
    var form = panel.querySelector("[data-rec-capture]");
    if (!form) return;
    var msg = form.querySelector("[data-cap-msg]");
    Array.prototype.forEach.call(form.querySelectorAll("[data-trigger]"), function (fs) {
      var kind = fs.querySelector("[data-trig-kind]");
      function shown() { showFor(fs, "data-when", kind.value); }
      kind.addEventListener("change", shown);
      shown();
      var op = fs.querySelector('[data-tk="op"]');
      if (op) {
        var ops = function () { showFor(fs, "data-when-op", op.disabled ? "" : op.value === "inside" || op.value === "outside" ? "range" : "value"); };
        op.addEventListener("change", ops);
        kind.addEventListener("change", ops);
        ops();
      }
    });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      api("POST", busPath(page) + "/captures", captureSpec(form)).then(function (res) {
        busy(go, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var r = res.data.result || {};
        say(msg, "ok", r.phase === "armed" ? t("cap_armed_now", "Armed: {0} waits for its trigger.", res.data.id)
                                           : t("cap_started", "Recording: {0}.", res.data.id));
        caps.refresh();
      });
    });
  }

  // ------------------------------------------------------------ the continuous trace
  function initTraceForm(page, panel, files) {
    var form = panel.querySelector("[data-rec-trace-form]");
    if (!form) return;
    var msg = form.querySelector("[data-trc-msg]");
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var go = form.querySelector('button[type="submit"]'), rec = {trace: checked(form, "trace"), format: val(form, "format"),
                                                                    gzip: checked(form, "gzip")};
      ["rotate_mb", "rotate_minutes", "keep_days", "keep_mb"].forEach(function (k) { var n = number(form, k); if (n !== undefined) rec[k] = n; });
      busy(go, true);
      api("PATCH", busPath(page), {record: rec}).then(function (res) {
        busy(go, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var w = res.data.warnings || [];
        say(msg, w.length ? "warn" : "ok", (res.data.changed === false ? t("trc_same", "Nothing changed.") : t("trc_saved", "Applied.")) +
            (w.length ? " " + w.join(" ") : ""));
        setTimeout(files.refresh, 800);
      });
    });
  }

  // ------------------------------------------------------------ replays
  function replaySpec(form) {
    var spec = {speed: number(form, "speed") || 1, loops: number(form, "loops"), start_s: number(form, "start_s") || 0,
                end_s: number(form, "end_s") || 0, ids: val(form, "ids"), exclude: checked(form, "exclude"),
                direction: val(form, "direction") || "all", step: checked(form, "step")};
    if (checked(form, "asap")) spec.asap = true;
    if (spec.loops === undefined) spec.loops = 1;
    var remap = val(form, "remap");
    if (remap) {
      spec.remap = {};
      remap.split(/[\s,;]+/).forEach(function (part) {
        var m = /^([0-9a-f]{1,8}x?)(?:=|:|->)([0-9a-f]{1,8}x?)$/i.exec(part);
        if (m) spec.remap[m[1]] = m[2]; else if (part) spec.remap[part] = "";
      });
    }
    ["gap_ms", "loop_gap_ms", "late_ms", "max_age_ms"].forEach(function (k) { var n = number(form, k); if (n !== undefined) spec[k] = n; });
    if (spec.asap) delete spec.gap_ms;   // (as fast as possible: no fixed gap either)
    var b = val(form, "bus");
    if (b) spec.bus = b;
    return spec;
  }
  function uploadReplay(path, file, spec, progress) {
    return new Promise(function (resolve) {
      var q = ["name=" + encodeURIComponent(file.name)];
      Object.keys(spec).forEach(function (k) {
        var v = spec[k];
        if (k === "remap") v = Object.keys(v).map(function (a) { return a + "=" + v[a]; }).join(",");
        q.push(k + "=" + encodeURIComponent(String(v)));
      });
      var x = new XMLHttpRequest(), csrf = document.querySelector('meta[name="csrf-token"]');
      x.open("POST", CAN.base() + "/api/can" + path + "?" + q.join("&"));
      x.setRequestHeader("Accept", "application/json");
      x.setRequestHeader("Content-Type", "application/octet-stream");
      x.setRequestHeader("X-CSRF-Token", csrf ? csrf.getAttribute("content") : "");
      x.upload.onprogress = function (e) { if (e.lengthComputable) progress(e.loaded, e.total); };
      x.onload = function () {
        var data = null;
        try { data = JSON.parse(x.responseText); } catch (e) {}
        resolve({ok: x.status >= 200 && x.status < 300, status: x.status, data: data, text: x.responseText});
      };
      x.onerror = function () { resolve({ok: false, status: 0, data: null, text: ""}); };
      x.send(file);
    });
  }
  function Replays(page, panel) {
    var box = panel.querySelector("[data-rp-list]"), inFlight = false, self = this;
    var draw = Cards(box, t("rp_none", "No replay on this bus in the last hour."));
    function card(j) {
      var r = j.result || {}, p = j.params || {}, running = j.state === "running" || j.state === "starting";
      var c = el("div", "job-item job-" + j.state);
      var head = el("div", "diag-head");
      head.appendChild(el("strong", "mono", r.file || j.id));
      head.appendChild(document.createTextNode(" "));
      if (running && r.paused) head.appendChild(stateTag("", t("rp_paused", "paused"), "tag-warn"));
      else if (running && r.step_mode) head.appendChild(stateTag("", t("rp_stepping", "step mode"), "tag-warn"));
      else head.appendChild(stateTag(j.state));
      head.appendChild(el("span", "muted", " · " + j.id + " · " + j.user + (j.started ? " · " + CAN.hhmm(j.started) : "")));
      c.appendChild(head);
      var prog = j.progress || {};
      if (running) {
        var bar = el("progress", "job-progress");
        bar.max = 100;
        // (a history replay's total is an estimate until its first loop is over: no value)
        if (!r.estimated && prog.percent !== null && prog.percent !== undefined) bar.value = prog.percent;
        bar.setAttribute("aria-label", t("rp_progress", "Progress"));
        c.appendChild(bar);
      }
      var lines = el("ul", "cell-list rec-lines");
      function line(text) { lines.appendChild(el("li", "", text)); }
      if (r.estimated) line(t("rp_stats_about", "{0} frames sent (loop {1}), at {2} s; the range holds at most about {3} records.", r.sent || 0,
                              r.loop || 0, (+(r.position_s || 0)).toFixed(3), r.frames || 0));
      else if (p.loops === 0)   // (until stopped: no total to count towards)
        line(tn("rp_stats_endless", "{0} frame sent (loop {1}), at {2} s; {3} frames and {4} s per loop.",
                "{0} frames sent (loop {1}), at {2} s; {3} frames and {4} s per loop.", r.sent || 0, r.loop || 0,
                (+(r.position_s || 0)).toFixed(3), r.frames || 0, (+(r.duration_s || 0)).toFixed(3)));
      // (its position counts on over the loops, as its frames do)
      else line(t("rp_stats", "{0} of {1} frames sent (loop {2}), at {3} s of {4} s.", r.sent || 0, (r.frames || 0) * (p.loops || 1),
                  r.loop || 0, (+(r.position_s || 0)).toFixed(3), ((r.duration_s || 0) * (p.loops || 1)).toFixed(3)));
      var lagAvg = r.lag_avg_ms === null || r.lag_avg_ms === undefined ? "–" : r.lag_avg_ms;
      if (p.asap) line(t("rp_timing_asap", "On the bus {0} ms after they were handed over on average, {1} ms at most.", lagAvg, r.lag_max_ms || 0));
      else line(t("rp_timing", "{0} late (at most {1} ms); on the bus {2} ms after their time on average, {3} ms at most.", r.late || 0,
                  r.max_late_ms || 0, lagAvg, r.lag_max_ms || 0));
      var refused = Object.keys(r.refused || {});
      if (r.unreadable) line(tn("rp_unreadable", "{0} line of the file could not be read and was left out ({1}).",
                                "{0} lines of the file could not be read and were left out ({1}).", r.unreadable, r.unreadable_first));
      if (refused.length || r.expired || r.failed)
        line(t("rp_refused", "Not sent: {0}", refused.map(function (k) { return CAN.resultText(k) + " × " + r.refused[k]; })
          .concat(r.expired ? [CAN.resultText("expired") + " × " + r.expired] : []).concat(r.failed ? [CAN.resultText("failed") + " × " + r.failed] : []).join(", ")));
      var more = (p.ids ? " · " + t("rp_ids", "IDs {0}", (p.exclude ? "¬ " : "") + p.ids) : "") +
                 (p.remap && Object.keys(p.remap).length ? " · " + t("rp_remap", "remap {0}", Object.keys(p.remap).map(function (a) { return a + "→" + p.remap[a]; }).join(", ")) : "");
      if (p.asap) line(t("rp_settings_asap", "As fast as possible, loops {0}{1}.", p.loops === 0 ? "∞" : p.loops, more));
      else line(t("rp_settings", "Speed ×{0}, loops {1}{2}.", p.speed, p.loops === 0 ? "∞" : p.loops, more));
      if (r.stopped_by) line(t("rp_stopped_by", "Stopped by {0}.", r.stopped_by));
      c.appendChild(lines);
      if (j.error) c.appendChild(el("div", "banner error", j.error.detail || j.error.code));
      if (running && mine(j, page)) {
        var acts = el("div", "row-actions start");
        var path = busPath(page) + "/replays/" + encodeURIComponent(j.id) + "/";
        if (r.paused) acts.appendChild(button(t("rp_resume", "Resume"), "", "rp-" + j.id + "-resume", function (b) { call(b, path + "resume"); }));
        else acts.appendChild(button(t("rp_pause", "Pause"), "", "rp-" + j.id + "-pause", function (b) { call(b, path + "pause"); }));
        if (r.paused || r.step_mode) acts.appendChild(button(t("rp_step", "Next frame"), "", "rp-" + j.id + "-step", function (b) { call(b, path + "step", {count: 1}); }));
        acts.appendChild(button(r.step_mode ? t("rp_step_off", "Step mode off") : t("rp_step_on", "Step mode on"), "", "rp-" + j.id + "-stepmode",
                                function (b) { call(b, path + "step-mode", {on: !r.step_mode}); }));
        acts.appendChild(button(t("rp_stop", "Stop"), "danger", "rp-" + j.id + "-stop", function (b) { call(b, path + "stop"); }));
        c.appendChild(acts);
      }
      return c;
    }
    function call(b, path, body) {
      busy(b, true);
      api("POST", path, body).then(function (res) {
        busy(b, false);
        if (!res.ok && res.status !== 401) CAN.say("error", CAN.failText(res));
        self.refresh();
      });
    }
    this.refresh = function () {
      if (inFlight) return;
      inFlight = true;
      api("GET", busPath(page) + "/replays").then(function (res) {
        inFlight = false;
        if (!res.ok) { trouble(box, res); return; }
        draw(res.data.replays || [], card);
      });
    };
  }
  function initReplay(page) {
    var panel = page.querySelector('[data-tab-panel="replay"]');
    if (!panel) return;
    var form = panel.querySelector("[data-rp-form]"), list = new Replays(page, panel), msg = form.querySelector("[data-rp-msg]");
    var pick = form.querySelector("[data-rp-files]"), bar = form.querySelector("[data-rp-upload]");
    function source() { var s = form.querySelector('input[name="source"]:checked'); return s ? s.value : "file"; }
    function shown() { showFor(form, "data-src", source()); }
    Array.prototype.forEach.call(form.querySelectorAll('input[name="source"]'), function (r) { r.addEventListener("change", shown); });
    shown();
    function fill(files) {
      var keep = pick.value;
      pick.textContent = "";
      var usable = files.filter(function (f) { return f.format; });
      if (!usable.length) pick.appendChild(el("option", "", t("rp_no_files", "— no recording of this bus yet —"))).value = "";
      usable.forEach(function (f) {
        var o = el("option", "", f.name + " (" + bytes(f.size) + ")");
        o.value = f.name;
        pick.appendChild(o);
      });
      if (keep) pick.value = keep;
      if (pick.selectedIndex < 0 && pick.options.length) pick.selectedIndex = 0;
    }
    function loadFiles() {
      api("GET", busPath(page) + "/recordings").then(function (res) { if (res.ok) fill(res.data.files || []); });
    }
    document.addEventListener("can:recordings", function (e) { fill(e.detail.files || []); });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var go = form.querySelector('button[type="submit"]'), spec = replaySpec(form), call;
      if (source() === "upload") {
        var file = form.querySelector("#rp-upload").files[0];
        if (!file) { say(msg, "error", t("rp_choose", "Choose a log file first.")); return; }
        bar.hidden = false;
        bar.value = 0;
        call = uploadReplay(busPath(page) + "/replays", file, spec, function (done, total) { bar.value = Math.round(100 * done / total); });
      } else {
        if (!pick.value) { say(msg, "error", t("rp_pick", "Pick a recording of this bus, or a file of yours.")); return; }
        spec.file = pick.value;
        call = api("POST", busPath(page) + "/replays", spec);
      }
      busy(go, true);
      say(msg, "", t("rp_starting", "Starting…"));
      call.then(function (res) {
        busy(go, false);
        if (bar) bar.hidden = true;
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        say(msg, "ok", t("rp_started", "Replaying: {0} ({1}).", (res.data.result || {}).file || "", res.data.id));
        list.refresh();
      });
    });
    CAN.whileShown(panel, "replay", 1000, list.refresh);
    document.addEventListener("can:replay-started", list.refresh);   // (from the history)
    document.addEventListener("can:tab", function (e) { if (e.detail === "replay") loadFiles(); });
    if (!panel.hidden) loadFiles();
  }

  function initRecording(page) {
    var panel = page.querySelector('[data-tab-panel="recording"]');
    if (!panel) return;
    var files = new Files(page, panel), caps = new Captures(page, panel, files);
    initExport(page, panel, files);
    initCaptureForm(page, panel, caps);
    initTraceForm(page, panel, files);
    CAN.whileShown(panel, "recording", 3000, files.refresh);
    CAN.whileShown(panel, "recording", 1000, caps.refresh);
  }

  // ------------------------------------------------------------ the timeline
  var MAX_ROWS = 2000, ASK = 1000;   // rows kept in the page; items asked for at once
  function Timeline(page) {
    var view = page.querySelector("[data-tl-view]"), rows = view.querySelector("[data-tl-rows]");
    var title = view.querySelector("[data-tl-title]"), status = view.querySelector("[data-tl-status]");
    var follow = view.querySelector("[data-tl-follow]"), paused = view.querySelector("[data-tl-pause]");
    var srcSel = view.querySelector("[data-tl-source]"), scroll = view.querySelector("[data-tl-scroll]");
    var self = this, current = null, after = 0, labels = {}, inFlight = null, held = 0, shownCount = 0, fresh = false;
    this.current = function () { return current; };
    function sourceName(src) { return labels[src] || src; }
    function row(it) {
      var tr = el("tr", "tl-" + it.kind + (it.dir ? " tl-" + it.dir : "") + (it.err ? " tl-err" : ""));
      tr.setAttribute("data-src", it.source);
      var what;
      if (it.kind === "frame") {
        if (it.err) what = t("tl_error", "error frame") + ": " + CAN.errorText(parseInt(it.id, 16), CAN.hexBytes(it.data) || [], true);
        else what = it.id + " [" + it.len + "]" + (it.rtr ? " " + t("tr_remote", "remote request") : " " + CAN.hex(CAN.hexBytes(it.data) || [], " ")) +
                    (it.fd ? " FD" : "") + (it.decoded ? "  · " + it.decoded : "");
      } else if (it.kind === "data") what = JSON.stringify(it.text).slice(1, -1);
      else what = "!! " + (it.text || "");
      var cells = [[t("tl_time", "Time"), nsClock(it.ts), "mono"], [t("tl_source", "Source"), sourceName(it.source), ""],
                   [t("tl_dir", "Dir"), it.dir ? it.dir.toUpperCase() : it.kind === "mark" ? "!!" : it.kind === "lost" ? "–" : "", "mono"],
                   [t("tl_what", "What"), what, "mono tl-what"]];
      cells.forEach(function (c) { var td = el("td", c[2], c[1]); td.setAttribute("data-label", c[0]); tr.appendChild(td); });
      return tr;
    }
    function filterRows() {
      var want = srcSel.value;
      shownCount = 0;
      Array.prototype.forEach.call(rows.children, function (r) {
        r.hidden = !!want && r.getAttribute("data-src") !== want;
        if (!r.hidden) shownCount++;
      });
    }
    srcSel.addEventListener("change", filterRows);
    this.show = function (tl) {
      if (!current || current.id !== tl.id) {
        current = tl;
        after = 0;
        fresh = true;
        inFlight = null;   // (an answer on its way is the other timeline's: poll drops it)
        rows.textContent = "";
        held = 0;
        labels = tl.labels || {};
        srcSel.textContent = "";
        var all = el("option", "", t("tl_all_sources", "every source"));
        all.value = "";
        srcSel.appendChild(all);
        Object.keys(labels).forEach(function (k) { var o = el("option", "", labels[k]); o.value = k; srcSel.appendChild(o); });
        view.hidden = false;
        var exp = view.querySelector("[data-tl-export]");
        exp.setAttribute("data-tl-id", tl.id);
      }
      current = tl;
      labels = tl.labels || labels;
      title.textContent = t("tl_title", "{0} ({1})", tl.params && tl.params.label || "timeline", tl.id);
      self.poll();
    };
    this.poll = function () {
      if (!current || inFlight || (paused && paused.getAttribute("aria-pressed") === "true")) return;
      var me = inFlight = {}, first = fresh;
      api("GET", "/timelines/" + encodeURIComponent(current.id) + "/items?after=" + after + "&limit=" + (first ? 1 : ASK)).then(function (res) {
        if (inFlight !== me) return;
        inFlight = null;
        if (!res.ok) { if (res.status !== 401) status.textContent = CAN.failText(res); return; }
        var d = res.data, items = d.items || [], atEnd = scroll.scrollTop + scroll.clientHeight >= scroll.scrollHeight - 4;
        if (first) {   // (only how many there are: the view begins with the newest ones)
          fresh = false;
          after = Math.max(0, d.first_seq - 1, d.last_seq - MAX_ROWS);
          self.poll();
          return;
        }
        // more items came than are fetched, or than the page keeps (a busy bus, a pause, a
        // background tab): a view that follows the newest goes on with them (one that was just
        // opened is MAX_ROWS behind, and a little more by now: it fetches those)
        if (follow.checked && d.last_seq - after > MAX_ROWS + ASK) {
          var skipped = d.last_seq - ASK - after;
          rows.appendChild(row({kind: "lost", ts: String(Date.now()) + "000000", source: "",
                                text: tn("tl_skipped", "{0} item not shown here: the view went on with the newest ones.",
                                         "{0} items not shown here: the view went on with the newest ones.", skipped)}));
          if (atEnd) scroll.scrollTop = scroll.scrollHeight;
          after = d.last_seq - ASK;
          self.poll();
          return;
        }
        if (d.first_seq > after + 1 && after) rows.appendChild(row({kind: "lost", ts: String(Date.now()) + "000000", source: "",
                                                                     text: t("tl_gap", "Some items were dropped for the timeline’s memory limit before they were shown.")}));
        var frag = document.createDocumentFragment(), want = srcSel.value;
        items.forEach(function (it) {
          var r = row(it);
          if (want && it.source !== want) r.hidden = true;
          frag.appendChild(r);
        });
        rows.appendChild(frag);
        while (rows.children.length > MAX_ROWS) rows.removeChild(rows.firstChild);
        if (items.length) after = items[items.length - 1].seq;
        else if (d.last_seq > after && d.first_seq > after) after = d.last_seq;
        held = d.last_seq >= d.first_seq ? d.last_seq - d.first_seq + 1 : 0;
        filterRows();
        status.textContent = tn("tl_status", "{1} · {0} item kept, {2} shown here (the newest {3}).",
                                "{1} · {0} items kept, {2} shown here (the newest {3}).", held, stateText(d.state), shownCount, MAX_ROWS) +
                             (d.dropped ? " " + tn("tl_dropped", "{0} older item dropped for its memory limit.", "{0} older items dropped for its memory limit.", d.dropped) : "");
        if (items.length && follow.checked && atEnd) scroll.scrollTop = scroll.scrollHeight;
        if (d.state !== "running" && !items.length && current) current._ended = true;
        if (items.length >= ASK) self.poll();   // (there is more)
      });
    };
    if (paused) paused.addEventListener("click", function () {
      var on = paused.getAttribute("aria-pressed") !== "true";
      paused.setAttribute("aria-pressed", on ? "true" : "false");
      paused.textContent = on ? t("tl_resume", "Resume") : t("tl_pause", "Pause");
      if (!on) self.poll();
    });
    var exp = view.querySelector("[data-tl-export]");
    exp.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!current) return;
      var q = ["format=" + encodeURIComponent(val(exp, "format"))], go = exp.querySelector('button[type="submit"]');
      ["start", "end"].forEach(function (k) {
        var v = val(exp, k);
        if (v) {
          var parts = v.split(":"), now = new Date(), d = new Date(now.getFullYear(), now.getMonth(), now.getDate(), +parts[0], +parts[1], +(parts[2] || 0));
          q.push(k + "_ns=" + d.getTime() + "000000");
        }
      });
      if (srcSel.value) q.push("sources=" + encodeURIComponent(srcSel.value));
      busy(go, true);
      var msg = exp.querySelector("[data-tl-x-msg]");
      download("/timelines/" + encodeURIComponent(current.id) + "/export?" + q.join("&"), "timeline.txt").then(function (res) {
        busy(go, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        var n = +(res.headers.get("X-Items") || 0);
        say(msg, "ok", tn("tl_x_done", "{1}: {0} item.", "{1}: {0} items.", n, res.name));
      });
    });
    setInterval(function () { if (!document.hidden && current) self.poll(); }, 1000);
  }
  function ruleOf(row) {
    function v(n) { var e = row.querySelector('[data-rk="' + n + '"]'); return e && !e.disabled ? String(e.value || "").trim() : ""; }
    function on(n) { var e = row.querySelector('[data-rk="' + n + '"]'); return !!(e && !e.disabled && e.checked); }
    var kind = v("kind"), rule = {kind: kind, label: v("label"), annotate: on("annotate")};
    if (kind === "serial") { rule.mapping = v("mapping"); rule.pattern = v("pattern"); rule.regex = on("regex"); rule.direction = v("direction") || "rx"; }
    else {
      rule.bus = v("bus");
      var tk = v("trigger"), trig = {kind: tk};
      if (tk === "frame") { trig.can_id = v("can_id"); trig.data = hexText(v("data")); }
      else if (tk === "state") { var s = v("state"); trig.states = s ? [s] : []; }
      rule.trigger = trig;
    }
    if (on("capture")) {
      rule.capture = {label: "timeline", format: v("cap_format") || "candump", pre_s: +v("cap_pre") || 0, post_s: +v("cap_post") || 0};
      if (v("capture_bus")) rule.capture_bus = v("capture_bus");
    }
    var hold = v("holdoff_ms");
    if (hold !== "") rule.holdoff_ms = +hold;
    return rule;
  }
  function initTimeline(page) {
    var form = page.querySelector("[data-tl-form]"), list = page.querySelector("[data-tl-list]");
    var rulesBox = form.querySelector("[data-tl-rules]"), template = page.querySelector("[data-tl-rule-template]");
    var msg = form.querySelector("[data-tl-msg]"), viewer = new Timeline(page), inFlight = false, n = 0;
    var draw = Cards(list, t("tl_none", "No timeline yet: start one above."));
    function addRule() {
      var row = template.firstElementChild.cloneNode(true);
      n += 1;
      Array.prototype.forEach.call(row.querySelectorAll("[data-rk]"), function (x) { x.id = "tl-rule-" + n + "-" + x.getAttribute("data-rk"); });
      var kind = row.querySelector('[data-rk="kind"]'), trig = row.querySelector('[data-rk="trigger"]'), cap = row.querySelector('[data-rk="capture"]');
      function shown() {
        showFor(row, "data-when-kind", kind.value);
        if (kind.value === "can") showFor(row, "data-when-trigger", trig.value);
        showFor(row, "data-when-capture", cap.checked ? "on" : "off");
      }
      [kind, trig, cap].forEach(function (x) { x.addEventListener("change", shown); });
      shown();
      row.querySelector("[data-rule-remove]").addEventListener("click", function () { rulesBox.removeChild(row); });
      rulesBox.appendChild(row);
      var first = row.querySelector("select, input");
      if (first) first.focus();
    }
    form.querySelector("[data-tl-add-rule]").addEventListener("click", addRule);
    function card(tl) {
      var running = tl.state === "running" || tl.state === "starting", r = tl.result || {};
      var c = el("div", "job-item job-" + tl.state + (tl._shown ? " tl-current" : ""));
      var head = el("div", "diag-head");
      head.appendChild(el("strong", "", (tl.params && tl.params.label) || "timeline"));
      head.appendChild(document.createTextNode(" "));
      head.appendChild(stateTag(tl.state));
      head.appendChild(el("span", "muted", " · " + tl.id + " · " + tl.user + (tl.started ? " · " + CAN.hhmm(tl.started) : "")));
      c.appendChild(head);
      var names = Object.keys(tl.labels || {}).map(function (k) { return tl.labels[k]; });
      var lines = el("ul", "cell-list rec-lines");
      lines.appendChild(el("li", "", t("tl_sources", "Sources: {0}", names.join(", "))));
      lines.appendChild(el("li", "", tn("tl_held", "{0} item kept ({1}); {2} older ones dropped for its memory limit.",
                                       "{0} items kept ({1}); {2} older ones dropped for its memory limit.", r.items || 0, bytes(r.bytes || 0), r.dropped || 0)));
      ((tl.params || {}).rules || []).forEach(function (rule) {
        lines.appendChild(el("li", "", tn("tl_rule", "{1}: fired {0} time", "{1}: fired {0} times", rule.fired || 0, rule.label || rule.id) +
                                       (rule.captures && rule.captures.length ? " · " + t("tl_rule_caps", "captures {0}", rule.captures.join(", ")) : "")));
      });
      if (r.end_reason) lines.appendChild(el("li", "", t("cap_end", "Ended: {0}", endText(r.end_reason))));
      c.appendChild(lines);
      if (tl.error) c.appendChild(el("div", "banner error", tl.error.detail || tl.error.code));
      var acts = el("div", "row-actions start");
      acts.appendChild(button(t("tl_show", "Show"), "", "tl-" + tl.id + "-show", function () { viewer.show(tl); inFlight = false; refresh(); }));
      if (mine(tl, page)) {
        if (running) acts.appendChild(button(t("tl_stop", "Stop"), "", "tl-" + tl.id + "-stop", function (b) { call(b, "POST", "/timelines/" + encodeURIComponent(tl.id) + "/stop"); }));
        acts.appendChild(button(t("tl_remove", "Remove"), "danger", "tl-" + tl.id + "-remove", function (b) {
          if (window.confirm(t("tl_q_remove", "Remove timeline {0} and what it holds?", tl.id))) call(b, "DELETE", "/timelines/" + encodeURIComponent(tl.id));
        }));
      }
      c.appendChild(acts);
      return c;
    }
    function call(b, method, path) {
      busy(b, true);
      api(method, path).then(function (res) {
        busy(b, false);
        if (!res.ok && res.status !== 401) CAN.say("error", CAN.failText(res));
        refresh();
      });
    }
    function refresh() {
      if (inFlight) return;
      inFlight = true;
      api("GET", "/timelines").then(function (res) {
        inFlight = false;
        if (!res.ok) { trouble(list, res); return; }
        var tls = res.data.timelines || [], cur = viewer.current();
        tls.forEach(function (x) { x._shown = !!cur && cur.id === x.id; });
        draw(tls, card);
        if (cur) {
          var now = tls.filter(function (x) { return x.id === cur.id; })[0];
          if (now) viewer.show(now);
        } else if (tls.length && tls[0].user === page.getAttribute("data-user") && tls[0].state === "running") viewer.show(tls[0]);
      });
    }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var spec = {label: val(form, "label") || "timeline",
                  buses: Array.prototype.filter.call(form.querySelectorAll('[name="bus"]'), function (c) { return c.checked; }).map(function (c) { return c.value; }),
                  mappings: Array.prototype.filter.call(form.querySelectorAll('[name="mapping"]'), function (c) { return c.checked; }).map(function (c) { return c.value; }),
                  rules: Array.prototype.map.call(rulesBox.querySelectorAll("[data-rule]"), ruleOf)};
      var hold = number(form, "hold_ms");
      if (hold !== undefined) spec.hold_ms = hold;
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      api("POST", "/timelines", spec).then(function (res) {
        busy(go, false);
        if (!res.ok) { say(msg, "error", res.status === 401 ? "" : CAN.failText(res)); return; }
        say(msg, "ok", t("tl_started", "Started: {0}.", res.data.id));
        viewer.show(res.data);
        refresh();
      });
    });
    refresh();
    setInterval(function () { if (!document.hidden) refresh(); }, 3000);
  }

  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector('[data-can-page="bus"]');
    if (page) { initRecording(page); initReplay(page); }
    var tl = document.querySelector('[data-can-page="timeline"]');
    if (tl) initTimeline(tl);
  });
})();
