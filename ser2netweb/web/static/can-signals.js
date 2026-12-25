// ser2netweb CAN signals: a bus page's Signals tab (its databases, the decoded values, a
// small plot of a signal's recent values, sending a frame by signal values), its
// Simulation tab (the rest-bus simulation: nodes, start / stop, live values, what it
// sends), and a traced frame's signals (the Trace tab's detail box). They call
// /api/can/... (routes/can_tools.py) through can.js's CAN helpers. Vanilla JS, no inline
// script (CSP); server texts go into the page as textContent only.
(function () {
  "use strict";
  var t = CAN.t, tn = CAN.tn, api = CAN.api, el = CAN.el;
  var PLOTS_MAX = 4;

  function bus(page) { return "/buses/" + encodeURIComponent(page.getAttribute("data-bid")); }
  function busy(b, on) { if (b) b.disabled = on; }
  function shown(v) {
    if (v === null || v === undefined) return "–";
    // (a whole number in full, as far as a double holds it exactly: a counter, a serial number)
    if (typeof v === "number" && Number.isSafeInteger(v)) return String(v);
    if (typeof v === "number") return Math.abs(v) >= 1e12 || (v !== 0 && Math.abs(v) < 1e-3) ? v.toExponential(4) : String(+v.toFixed(6));
    return String(v);
  }
  function size(n) {
    if (n === null || n === undefined) return "–";
    return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : n >= 1024 ? Math.round(n / 1024) + " KB" : n + " B";
  }
  function cell(tr, label, text, cls) {
    var td = el("td", cls || "", text);
    if (label) td.setAttribute("data-label", label);
    tr.appendChild(td);
    return td;
  }

  // ------------------------------------------------------------ a small plot
  // (3.10.0) one series per plot, in the theme's series
  // colour (--series-1, validated against the plot's surface in both themes); a 2px line
  // with round joins, an 8px end dot ringed in the surface colour, hairline grid lines at the
  // top, middle and bottom in --grid; text in the text colours, never the series colour.
  // A crosshair finds the nearest sample under the pointer — or the keyboard: ← → move it,
  // Home / End jump, Escape hides it — with a readout of the value and how long ago it was;
  // for screen readers the plot is a slider over its samples, its value text the readout.
  // The colours are read at every draw: the plots follow a theme change at once.
  function cssVar(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    return v && v.trim() ? v.trim() : fallback;
  }
  var PAD = {left: 6, right: 10, top: 18, bottom: 18};
  function points(ts, vs) {
    var pts = [];
    for (var i = 0; i < vs.length; i++) if (vs[i] !== null && isFinite(vs[i])) pts.push([ts[i], +vs[i]]);
    return pts;
  }
  function scales(canvas, pts) {
    var w = canvas.clientWidth || 300, h = canvas.clientHeight || 120;
    var left = PAD.left, right = w - PAD.right, top = PAD.top, bottom = h - PAD.bottom;
    var lo = pts[0][1], hi = pts[0][1], t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    pts.forEach(function (p) { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; });
    var flat = hi === lo;
    if (flat) { hi += 1; lo -= 1; }
    var span = Math.max(1, t1 - t0);
    return {w: w, h: h, left: left, right: right, top: top, bottom: bottom, lo: lo, hi: hi, flat: flat,
            t0: t0, t1: t1, span: span,
            x: function (tm) { return left + (right - left) * (tm - t0) / span; },
            y: function (v) { return bottom - (bottom - top) * (v - lo) / (hi - lo); }};
  }
  // `canvas`: the values `vs` at the times `ts` (ms), the newest at the right edge
  function plot(canvas, ts, vs, unit) {
    canvas._data = {pts: points(ts, vs), unit: unit};
    draw(canvas);
  }
  function draw(canvas) {
    var d = canvas._data;
    if (!d) return;
    var ratio = window.devicePixelRatio || 1, w = canvas.clientWidth || 300, h = canvas.clientHeight || 120;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
      canvas.width = Math.round(w * ratio);
      canvas.height = Math.round(h * ratio);
    }
    var g = canvas.getContext("2d");
    if (!g) return;
    g.setTransform(ratio, 0, 0, ratio, 0, 0);
    g.clearRect(0, 0, w, h);
    var text = cssVar("--muted", "#888"), line = cssVar("--series-1", "#338ced"),
        grid = cssVar("--grid", "#333"), cross = cssVar("--crosshair", "#888"),
        surface = cssVar("--bg", "#0f1419");
    g.font = "12px " + cssVar("--font", "system-ui, sans-serif");
    var pts = d.pts;
    if (!pts.length) {
      g.fillStyle = text;
      g.fillText(t("plot_none", "no values yet"), PAD.left, h / 2);
      return;
    }
    var S = scales(canvas, pts);
    // the grid: top (the largest value), middle, bottom (the smallest), hairlines
    g.strokeStyle = grid;
    g.lineWidth = 1;
    g.beginPath();
    [S.top, (S.top + S.bottom) / 2, S.bottom].forEach(function (yy) {
      yy = Math.round(yy) + 0.5;
      g.moveTo(S.left, yy); g.lineTo(S.right, yy);
    });
    g.stroke();
    // the series
    g.strokeStyle = line;
    g.lineWidth = 2;
    g.lineJoin = "round";
    g.lineCap = "round";
    g.beginPath();
    pts.forEach(function (p, j) { var px = S.x(p[0]), py = S.y(p[1]); if (j) g.lineTo(px, py); else g.moveTo(px, py); });
    g.stroke();
    function dot(p, fill) {
      g.beginPath();
      g.arc(S.x(p[0]), S.y(p[1]), 4, 0, 2 * Math.PI);
      g.fillStyle = fill;
      g.fill();
      g.lineWidth = 2;
      g.strokeStyle = surface;
      g.stroke();
    }
    // the axis texts: the largest and smallest value at the left, the time span at the right
    var u = d.unit ? " " + d.unit : "";
    g.fillStyle = text;
    g.fillText(shown(S.flat ? pts[0][1] : S.hi) + u, S.left, S.top - 5);
    if (!S.flat) g.fillText(shown(S.lo) + u, S.left, S.bottom + 14);
    var secs = t("plot_span", "{0} s", (S.span / 1000).toFixed(S.span < 10000 ? 1 : 0));
    g.fillText(secs, S.right - g.measureText(secs).width, S.bottom + 14);
    // the crosshair (pointer or keyboard) and the newest value's dot
    var i = held(canvas);
    if (i !== null && pts[i]) {
      var cx = Math.round(S.x(pts[i][0])) + 0.5;
      g.strokeStyle = cross;
      g.lineWidth = 1;
      g.beginPath();
      g.moveTo(cx, S.top - 2); g.lineTo(cx, S.bottom + 2);
      g.stroke();
      dot(pts[i], line);
    }
    if (i !== pts.length - 1) dot(pts[pts.length - 1], line);
    readout(canvas, S);
  }
  // the sample the crosshair is on: what is held is a time (the pointer's, or where the
  // keyboard went) or "the latest", so it stays on that sample while new values come in
  function held(canvas) {
    var d = canvas._data, h = canvas._held;
    if (!h || !d || !d.pts.length) return null;
    if (h.latest) return d.pts.length - 1;
    var best = 0;
    for (var i = 1; i < d.pts.length; i++)
      if (Math.abs(d.pts[i][0] - h.t) < Math.abs(d.pts[best][0] - h.t)) best = i;
    return best;
  }
  function hold(canvas, i) {
    var d = canvas._data;
    canvas._held = i === null || !d || !d.pts[i] ? null
      : i === d.pts.length - 1 ? {latest: true} : {t: d.pts[i][0]};
  }
  function readoutText(d, i) {
    var p = d.pts[i], last = d.pts[d.pts.length - 1], ago = (last[0] - p[0]) / 1000;
    return [shown(p[1]) + (d.unit ? " " + d.unit : ""),
            ago < 0.05 ? t("plot_latest", "latest")
              : t("plot_ago", "{0} s before the latest", ago.toFixed(ago < 10 ? 1 : 0))];
  }
  // the readout next to the crosshair: the value (strong), then how long before the newest;
  // the plot, a slider over the samples for the keyboard, says the same (aria-valuetext)
  function readout(canvas, S) {
    var tip = canvas._tip, d = canvas._data, i = held(canvas);
    if (d && d.pts.length) {
      var at = i === null ? d.pts.length - 1 : i, said = readoutText(d, at);
      canvas.setAttribute("aria-valuemax", String(d.pts.length - 1));
      canvas.setAttribute("aria-valuenow", String(at));
      canvas.setAttribute("aria-valuetext", said[0] + ", " + said[1]);
    }
    if (!tip) return;
    if (i === null) { tip.hidden = true; return; }
    var p = d.pts[i], text = readoutText(d, i);
    tip.firstChild.textContent = text[0];
    tip.lastChild.textContent = text[1];
    tip.hidden = false;
    var box = canvas.parentNode, x = S.x(p[0]) + canvas.offsetLeft, y = S.y(p[1]) + canvas.offsetTop;
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var left = x + 12 + tw > box.clientWidth - 4 ? x - 12 - tw : x + 12;
    // beside the crosshair, level with the sample, inside the plot area (clear of the axis texts)
    var top = Math.max(canvas.offsetTop + PAD.top + 2,
                       Math.min(y - th / 2, canvas.offsetTop + canvas.clientHeight - PAD.bottom - th - 2));
    tip.style.left = Math.round(Math.max(4, left)) + "px";
    tip.style.top = Math.round(top) + "px";
  }
  // the crosshair's sample: the nearest by time to the pointer's x
  function nearest(canvas, clientX) {
    var d = canvas._data;
    if (!d || !d.pts.length) return null;
    var S = scales(canvas, d.pts), r = canvas.getBoundingClientRect(), x = clientX - r.left;
    var tm = S.t0 + (x - S.left) / (S.right - S.left) * S.span, best = 0;
    for (var i = 1; i < d.pts.length; i++)
      if (Math.abs(d.pts[i][0] - tm) < Math.abs(d.pts[best][0] - tm)) best = i;
    return best;
  }
  function hoverable(canvas, box) {
    var tip = el("div", "sig-tip");
    tip.appendChild(el("span", "sig-tip-v", ""));
    tip.appendChild(el("span", "sig-tip-t", ""));
    tip.hidden = true;
    tip.setAttribute("aria-hidden", "true");
    box.appendChild(tip);
    canvas._tip = tip;
    canvas._held = null;
    canvas.tabIndex = 0;
    canvas.setAttribute("aria-valuemin", "0");
    function set(i) {
      hold(canvas, i);
      draw(canvas);
    }
    canvas.addEventListener("pointermove", function (e) { set(nearest(canvas, e.clientX)); });
    canvas.addEventListener("pointerleave", function () { if (document.activeElement !== canvas) set(null); });
    canvas.addEventListener("focus", function () {
      var d = canvas._data;
      if (d && d.pts.length && !canvas._held) set(d.pts.length - 1);
    });
    canvas.addEventListener("blur", function () { set(null); });
    canvas.addEventListener("keydown", function (e) {
      var d = canvas._data, n = d ? d.pts.length : 0, i = held(canvas);
      if (!n) return;
      if (i === null) i = n - 1;
      var j = e.key === "ArrowLeft" ? i - 1 : e.key === "ArrowRight" ? i + 1
            : e.key === "Home" ? 0 : e.key === "End" ? n - 1 : e.key === "Escape" ? null : -2;
      if (j === -2) return;
      e.preventDefault();
      set(j === null ? null : Math.max(0, Math.min(n - 1, j)));
    });
  }
  // a theme change redraws every plot in the new colours
  if (window.MutationObserver) new MutationObserver(function () {
    document.querySelectorAll("canvas.sig-canvas").forEach(draw);
  }).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});

  function initDatabases(page, onChange) {
    var panel = page.querySelector('[data-tab-panel="signals"]');
    var body = panel.querySelector("[data-dbs-body]"), form = panel.querySelector("[data-db-upload]");
    var admin = page.getAttribute("data-is-admin") === "1";
    var L = {name: t("db_file", "File"), att: t("db_attached", "Attached"), msgs: t("db_messages", "Messages / signals"),
             size: t("db_size", "Size")};
    function render(d) {
      var dbs = (d && d.databases) || [];
      page.setAttribute("data-has-db", dbs.some(function (x) { return x.attached; }) ? "1" : "0");
      body.textContent = "";
      if (!dbs.length) {
        var tr = el("tr", "empty"), td = el("td", "muted", t("db_none", "No database yet."));
        td.colSpan = 5;
        tr.appendChild(td);
        body.appendChild(tr);
      }
      dbs.forEach(function (db) {
        var tr = el("tr"), name = cell(tr, L.name, db.name, "mono");
        if (db.error) { name.appendChild(el("div", "err-small", db.error)); }
        if (db.warnings && db.warnings.length) {
          var more = el("details", "sub"), ul = el("ul", "cell-list");
          more.appendChild(el("summary", "", tn("db_warnings", "{0} warning", "{0} warnings", db.warnings.length, db.warnings.length)));
          db.warnings.forEach(function (w) { ul.appendChild(el("li", "", w)); });
          more.appendChild(ul);
          name.appendChild(more);
        }
        cell(tr, L.att, db.attached ? t("db_yes", "yes") : t("db_no", "no"));
        cell(tr, L.msgs, db.loaded ? (db.messages + " / " + db.signals + (db.format ? " · " + db.format.toUpperCase() : "")) : "–", "mono");
        cell(tr, L.size, size(db.size), "mono");
        var td = el("td", "col-actions"), acts = el("div", "row-actions");
        td.appendChild(acts);
        if (admin) {
          var rm = el("button", "btn sm danger", t("db_remove", "Remove"));
          rm.type = "button";
          rm.id = "db-" + db.name.replace(/[^A-Za-z0-9_-]/g, "_") + "-remove";
          rm.addEventListener("click", function () {
            if (!window.confirm(t("q_db_remove", "Remove the database {0}? The bus no longer decodes its messages.", db.name))) return;
            busy(rm, true);
            api("DELETE", bus(page) + "/databases/" + encodeURIComponent(db.name)).then(function (res) {
              busy(rm, false);
              if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
              render(res.data);
              onChange();
            });
          });
          acts.appendChild(rm);
        }
        tr.appendChild(td);
        body.appendChild(tr);
      });
    }
    function load() {
      api("GET", bus(page) + "/databases").then(function (res) { if (res.ok) render(res.data); });
    }
    if (form) form.addEventListener("submit", function (e) {
      e.preventDefault();
      var input = form.querySelector('input[type="file"]'), file = input.files && input.files[0];
      var msg = form.querySelector("[data-db-msg]"), go = form.querySelector('button[type="submit"]');
      if (!file) return;
      var max = 16 * 1048576;
      if (file.size > max) { CAN.banner(msg, "error", t("db_too_large", "A database file is at most 16 MB.")); return; }
      busy(go, true);
      CAN.banner(msg, "notice", t("db_checking", "Checking {0}…", file.name));
      var attach = form.querySelector('[name="attach"]').checked;
      CAN.upload("PUT", bus(page) + "/databases/" + encodeURIComponent(file.name) + "?attach=" + (attach ? "1" : "0"), file).then(function (res) {
        busy(go, false);
        if (!res.ok) {
          if (res.status === 413) CAN.banner(msg, "error", t("db_too_large", "A database file is at most 16 MB."), null, true);
          else if (res.status !== 401) CAN.banner(msg, "error", CAN.failText(res), null, true);
          return;
        }
        var d = res.data.database || {};
        CAN.banner(msg, "ok", d.name + ": " +
          CAN.tn("db_msgs_n", "{0} message", "{0} messages", d.messages, d.messages) + ", " +
          CAN.tn("sig_total", "{0} signal", "{0} signals", d.signals, d.signals) + ".", (d.warnings || []).concat(res.data.warnings || []), true);
        input.value = "";
        render(res.data);
        onChange();
      });
    });
    return load;
  }

  // ------------------------------------------------------------ the values and plots
  function initSignals(page) {
    var panel = page.querySelector('[data-tab-panel="signals"]');
    if (!panel) return;
    var body = panel.querySelector("[data-sig-body]"), count = panel.querySelector("[data-sig-count]");
    var filterBox = panel.querySelector("[data-sig-filter]"), plotsBox = panel.querySelector("[data-sig-plots]");
    var rows = {}, plots = {}, inFlight = false, last = null, defs = null, defsText = "", dbsSeen = null;
    var L = {msg: t("sig_message", "Message"), sig: t("sig_signal", "Signal"), value: t("sig_value", "Value"),
             raw: t("sig_raw", "Raw"), range: t("sig_range", "Min / max"), plot: t("sig_plot", "Plot")};
    function key(m, s) { return m + "\u0000" + s; }
    function addPlot(m, s, unit) {
      var k = key(m, s);
      if (plots[k]) return;
      if (Object.keys(plots).length >= PLOTS_MAX) { CAN.say("warn", t("plot_max", "At most {0} plots at a time.", PLOTS_MAX)); return false; }
      var c = el("div", "sig-plot"), head = el("div", "sig-plot-head"), cv = el("canvas", "sig-canvas");
      head.appendChild(el("span", "mono", m + "." + s));
      var now = el("span", "muted sig-plot-now", "");
      head.appendChild(now);
      var x = el("button", "btn sm", "×");
      x.type = "button";
      x.setAttribute("aria-label", t("plot_close", "Close the plot of {0}", m + "." + s));
      x.addEventListener("click", function () { dropPlot(k); });
      head.appendChild(x);
      c.appendChild(head);
      cv.setAttribute("role", "slider");   // (its samples, by the keyboard: hoverable)
      cv.setAttribute("aria-label", t("plot_of", "Recent values of {0}", m + "." + s));
      c.appendChild(cv);
      hoverable(cv, c);
      plotsBox.appendChild(c);
      plots[k] = {m: m, s: s, unit: unit, box: c, canvas: cv, now: now, ts: [], vs: [], since: 0};
      loadPlot(plots[k]);
      return true;
    }
    function dropPlot(k) {
      var p = plots[k];
      if (!p) return;
      if (p.box.parentNode) p.box.parentNode.removeChild(p.box);
      delete plots[k];
      var r = rows[k];
      if (r) r._plot.checked = false;
    }
    // (one request of a plot at a time: one that answers late, a slow server, does not
    // pile up its 1-s refreshes on the browser's few connections to the server)
    function loadPlot(p) {
      if (p.inFlight) return;
      p.inFlight = true;
      api("GET", bus(page) + "/signals/history?message=" + encodeURIComponent(p.m) + "&signal=" + encodeURIComponent(p.s)).then(function (res) {
        p.inFlight = false;
        if (!res.ok || !plots[key(p.m, p.s)]) return;
        p.ts = res.data.t_ms || [];
        p.vs = res.data.values || [];
        p.unit = res.data.unit || p.unit;
        var lastV = p.vs.length ? p.vs[p.vs.length - 1] : null;
        p.now.textContent = lastV === null ? "" : shown(lastV) + (p.unit ? " " + p.unit : "");
        plot(p.canvas, p.ts, p.vs, p.unit);
      });
    }
    function makeRow(m, s) {
      var tr = el("tr");
      tr._cells = {msg: cell(tr, L.msg, "", "mono"), sig: cell(tr, L.sig, s, "mono"), value: cell(tr, L.value, "", "mono sig-value"),
                   raw: cell(tr, L.raw, "", "mono"), range: cell(tr, L.range, "", "mono")};
      var td = cell(tr, L.plot, ""), box = el("input");
      box.type = "checkbox";
      box.setAttribute("aria-label", t("plot_of", "Recent values of {0}", m + "." + s));
      box.addEventListener("change", function () {
        if (box.checked) { if (addPlot(m, s, tr._unit) === false) box.checked = false; }
        else dropPlot(key(m, s));
      });
      td.appendChild(box);
      tr._plot = box;
      return tr;
    }
    function render() {
      var d = last || {}, msgs = d.messages || [], f = (filterBox.value || "").trim().toLowerCase();
      var keep = {}, n = 0, total = 0, i = 0;
      msgs.forEach(function (m) {
        (m.signals || []).forEach(function (s) {
          total++;
          if (f && (m.name + "." + s.name).toLowerCase().indexOf(f) === -1) return;
          n++;
          var k = key(m.name, s.name), tr = rows[k] || (rows[k] = makeRow(m.name, s.name)), c = tr._cells;
          keep[k] = true;
          tr._unit = s.unit;
          var msgText = m.name + " (" + m.id + ") · " + m.count;
          if (c.msg.textContent !== msgText) c.msg.textContent = msgText;
          var v = s.text !== null && s.text !== undefined ? s.text + " (" + shown(s.value) + ")" : shown(s.value) + (s.unit ? " " + s.unit : "");
          if (c.value.textContent !== v) c.value.textContent = v;
          c.raw.textContent = shown(s.raw);
          c.range.textContent = shown(s.min) + " / " + shown(s.max);
          if (body.children[i] !== tr) body.insertBefore(tr, body.children[i] || null);
          i++;
        });
      });
      Object.keys(rows).forEach(function (k) {
        if (!keep[k]) { if (rows[k].parentNode) rows[k].parentNode.removeChild(rows[k]); if (!plots[k]) delete rows[k]; }
      });
      var empty = body.querySelector("tr.empty");
      if (n && empty) body.removeChild(empty);
      if (!n) {
        if (!empty) { empty = el("tr", "empty"); var td = el("td", "muted"); td.colSpan = 6; empty.appendChild(td); body.appendChild(empty); }
        empty.firstChild.textContent = !d.databases || !d.databases.some(function (x) { return x.attached; })
          ? t("sig_no_db", "No database is attached: upload one above (admins).")
          : total ? t("sig_no_match", "No signal matches the filter.") : d.running === false
            ? t("sig_not_running", "The bus is not running.") : t("sig_none", "No frame of the databases’ messages came yet.");
      }
      var said = f ? t("sig_shown", "{0} of {1} shown", n, total) : tn("sig_total", "{0} signal", "{0} signals", total, total);
      if (d.dropped) said += " · " + tn("sig_dropped", "{0} frame not decoded (too many at once)", "{0} frames not decoded (too many at once)", d.dropped, d.dropped);
      count.textContent = said;
    }
    function poll() {
      Object.keys(plots).forEach(function (k) { loadPlot(plots[k]); });
      if (inFlight) return;
      inFlight = true;
      api("GET", bus(page) + "/signals").then(function (res) {
        inFlight = false;
        if (!res.ok) return;
        last = res.data;
        render();
        // the send form's messages follow the bus and its databases (started, attached or
        // removed elsewhere while this page is open)
        var seen = JSON.stringify((last.databases || []).map(function (x) {
          return [x.name, x.attached, x.loaded, x.messages, x.signals];
        }));
        if (last.running !== false && seen !== dbsSeen) {
          if (dbsSeen !== null || !defs) { defs = null; loadDefs(); }
          dbsSeen = seen;
        }
      });
    }
    filterBox.addEventListener("input", render);
    var dbs = initDatabases(page, function () { defs = null; loadDefs(); setTimeout(poll, 800); });
    CAN.whileShown(panel, "signals", 1000, poll);
    document.addEventListener("can:tab", function (e) { if (e.detail === "signals") { dbs(); loadDefs(); } });
    if (!panel.hidden) dbs();   // (shown at once: its can:tab came before this script's)

    // ---- send by signal values
    var form = panel.querySelector("[data-sig-send]");
    function loadDefs() {
      if (!form || defs) return;
      api("GET", bus(page) + "/signals/messages").then(function (res) {
        if (!res.ok) return;
        var list = res.data.messages || [], text = JSON.stringify(list);
        // (a bus that does not run answers with none: asked again, not kept)
        defs = res.data.running === false || !list.length ? null : list;
        if (text === defsText) return;   // (what is typed stays)
        defsText = text;
        var sel = form.querySelector("[data-sig-send-msg]"), keepV = sel.value;
        sel.textContent = "";
        if (!list.length) {
          var o = el("option", "", t("sig_send_none", "— no database attached —"));
          o.value = "";
          sel.appendChild(o);
        }
        list.forEach(function (m) {
          var o = el("option", "", m.name + " (" + m.id + ")");
          o.value = m.name;
          sel.appendChild(o);
        });
        if (keepV) sel.value = keepV;
        if (sel.selectedIndex < 0) sel.selectedIndex = 0;
        fields();
      });
    }
    // a value name's number: what its raw value stands for
    function physical(s, raw) { return +raw * s.scale + s.offset; }
    function same(a, b) { return Math.abs(a - b) <= 1e-9 * Math.max(1, Math.abs(a), Math.abs(b)); }
    // does every value the signal can take have a name? (else a number can be given too)
    function allNamed(s, raws) {
      if (s.float) return false;
      var low = s.minimum === undefined ? null : s.minimum, high = s.maximum === undefined ? null : s.maximum;
      var n = Math.pow(2, s.length);
      if (low !== null && high !== null && s.scale) n = Math.min(n, Math.floor((high - low) / Math.abs(s.scale) + 1e-9) + 1);
      return raws.filter(function (raw) {
        var v = physical(s, raw);
        return (low === null || v >= low || same(v, low)) && (high === null || v <= high || same(v, high));
      }).length >= n;
    }
    // (a signal of another multiplexer value can't go in the same frame: the one edited
    // last is sent)
    function together(a, b) {
      return !a || !b || a.by !== b.by || !a.when || !b.when || a.when.some(function (x) {
        return b.when.some(function (y) { return x[0] <= y[1] && y[0] <= x[1]; });
      });
    }
    function edited(input) {
      return function () {
        input.setAttribute("data-edited", "1");
        Array.prototype.forEach.call(form.querySelectorAll("[data-sig][data-edited]"), function (x) {
          if (x !== input && !together(x._page, input._page)) x.removeAttribute("data-edited");
        });
      };
    }
    // when a multiplexed signal is in the frame: "Page = 1", "Page = 2 … 4, 7"
    function pageText(s) {
      return s.selected_by + " = " + s.selected_when.map(function (r) { return r[0] === r[1] ? r[0] : r[0] + " … " + r[1]; }).join(", ");
    }
    function numberField(s) {
      var input = el("input");
      input.type = "number";
      input.step = "any";
      input.value = s.start === null || s.start === undefined ? "" : String(s.start);
      // (the range is checked once it is edited: a start value may lie outside it — "not
      // available" — and is not sent as a value)
      function limit() {
        if (s.minimum !== null && s.minimum !== undefined) input.min = String(s.minimum);
        if (s.maximum !== null && s.maximum !== undefined) input.max = String(s.maximum);
      }
      input.addEventListener("input", limit);
      input.addEventListener("change", limit);
      return input;
    }
    // the signals' fields: a number, or (a signal with value names) a choice of the names,
    // and of "a number" with its field unless every value has a name. [data-sig] is the
    // control that says what is sent (its _value: the call's value, undefined for none; its
    // _text: in words)
    function fields() {
      var sel = form.querySelector("[data-sig-send-msg]"), box = form.querySelector("[data-sig-send-fields]");
      var m = (defs || []).filter(function (x) { return x.name === sel.value; })[0];
      box.textContent = "";
      if (!m) return;
      m.signals.forEach(function (s) {
        var label = el("label", "sig-field"), raws = Object.keys(s.choices || {});
        var start = typeof s.start !== "number" ? "" : raws.filter(function (raw) { return same(physical(s, raw), s.start); })[0] || "";
        // (no name fits the start value: it is shown as the number it is)
        var number = !raws.length || !start || !allNamed(s, raws) ? numberField(s) : null, input = number, range = null;
        label.appendChild(document.createTextNode(s.name + (s.unit ? " (" + s.unit + ")" : "")));
        if (raws.length) {
          input = el("select");
          raws.forEach(function (raw) {
            var o = el("option", "", s.choices[raw] + " (" + raw + ")");
            o.value = raw;
            input.appendChild(o);
          });
          if (number) {
            var other = el("option", "", t("sig_number", "a number"));
            other.value = "";
            input.insertBefore(other, input.firstChild);
            number.setAttribute("aria-label", s.name + ": " + t("sig_number", "a number"));
            number.setAttribute("data-sig-number", s.name);
            number.addEventListener("input", edited(input));
            number.addEventListener("change", edited(input));
          }
          input.value = start;
          input._value = function () {
            if (!input.value) return number.value === "" ? undefined : +number.value;
            var name = s.choices[input.value];
            // (a name of several raw values: the number, since the server takes the first
            // value of that name)
            return raws.filter(function (raw) { return s.choices[raw] === name; }).length > 1 ? physical(s, input.value) : name;
          };
          input._text = function () { return input.value ? s.choices[input.value] + " (" + input.value + ")" : number.value; };
        } else {
          input._value = function () { return input.value === "" ? undefined : +input.value; };
          input._text = function () { return input.value; };
        }
        input._page = s.selected_by ? {by: s.selected_by, when: s.selected_when} : null;
        input.setAttribute("data-sig", s.name);
        input.setAttribute("data-kind", raws.length ? "choice" : "number");
        input.addEventListener("input", edited(input));
        input.addEventListener("change", edited(input));
        label.appendChild(input);
        if (number && number !== input) label.appendChild(number);
        if (s.e2e) {
          input.disabled = true;
          if (number) number.disabled = true;
          label.appendChild(el("span", "sub", s.e2e === "counter" ? t("sig_counter", "rolling counter: filled in") : t("sig_checksum", "checksum: filled in")));
        } else if (number && s.minimum !== null && s.maximum !== null && s.minimum !== undefined) {
          range = el("span", "sub", shown(s.minimum) + " … " + shown(s.maximum));
          label.appendChild(range);
        }
        if (s.selected_by && s.selected_when) label.appendChild(el("span", "sub", t("sig_only_with", "only with {0}", pageText(s))));
        if (number && number !== input) {
          var sync = function () {
            number.hidden = !!input.value;
            number.disabled = input.disabled || number.hidden;
            if (range) range.hidden = number.hidden;
          };
          input.addEventListener("change", sync);
          sync();
        }
        box.appendChild(label);
      });
    }
    if (form) {
      form.querySelector("[data-sig-send-msg]").addEventListener("change", fields);
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        if (form.reportValidity && !form.reportValidity()) return;
        var message = form.querySelector("[data-sig-send-msg]").value;
        if (!message) return;
        var values = {}, parts = [];
        Array.prototype.forEach.call(form.querySelectorAll("[data-sig]"), function (i) {
          var v = i.disabled || !i.getAttribute("data-edited") ? undefined : i._value();
          if (v === undefined) return;
          values[i.getAttribute("data-sig")] = v;
          parts.push(i.getAttribute("data-sig") + "=" + i._text());
        });
        var go = form.querySelector('button[type="submit"]'), results = form.querySelector("[data-sig-send-results]");
        busy(go, true);
        api("POST", bus(page) + "/signals/send", {message: message, values: values,
                                                  base: form.querySelector("[data-sig-send-base]").value}).then(function (res) {
          busy(go, false);
          var li = el("li");
          if (!res.ok) { if (res.status === 401) return; li.className = "warn-text"; li.textContent = message + " — " + CAN.failText(res); }
          else {
            var r = res.data;
            li.className = r.result === "sent" ? "ok-text" : "warn-text";
            li.textContent = CAN.hhmm(Date.now() / 1000) + "  " + message + (parts.length ? " " + parts.join(" ") : "") + " → " +
              r.can_id + "#" + String(r.data || "").toUpperCase() + " — " + CAN.resultText(r.result, r.error) + (r.seq ? " (#" + r.seq + ")" : "");
          }
          results.insertBefore(li, results.firstChild);
          while (results.children.length > 10) results.removeChild(results.lastChild);
        });
      });
      if (!panel.hidden) loadDefs();
    }
  }

  // ------------------------------------------------------------ the rest-bus simulation
  function initSimulation(page) {
    var panel = page.querySelector('[data-tab-panel="simulation"]');
    if (!panel) return;
    var stateBox = panel.querySelector("[data-rb-state]"), nodesBox = panel.querySelector("[data-rb-nodes]");
    var msgsBox = panel.querySelector("[data-rb-msgs]"), inFlight = false, lastNodes = "", lastState = "", cards = {};
    var start = panel.querySelector("[data-rb-start]"), stop = panel.querySelector("[data-rb-stop]");
    var reset = panel.querySelector("[data-rb-reset]");
    // (drawn again when the databases' nodes change: not under a pressed pointer or a
    // selection, CAN.redraw)
    function nodes(d) {
      var avail = d.available || [], key = JSON.stringify(avail) + (d.running ? JSON.stringify(d.nodes) : "");
      if (key === lastNodes) return;
      CAN.redraw(nodesBox, function () {
        lastNodes = key;
        var wanted = {};
        Array.prototype.forEach.call(nodesBox.querySelectorAll("input:checked"), function (i) { wanted[i.value] = true; });
        (d.nodes || []).forEach(function (n) { wanted[n] = true; });
        Array.prototype.slice.call(nodesBox.querySelectorAll("label, p")).forEach(function (x) { nodesBox.removeChild(x); });
        if (!avail.length) { nodesBox.appendChild(el("p", "muted", t("rb_no_nodes", "The attached databases name no node that sends."))); return; }
        avail.forEach(function (n) {
          var label = el("label", "chk"), box = el("input");
          box.type = "checkbox";
          box.value = n.name;
          box.checked = !!wanted[n.name];
          box.disabled = !n.messages;
          box.id = "rb-node-" + n.name.replace(/[^A-Za-z0-9_-]/g, "_");
          label.appendChild(box);
          label.appendChild(document.createTextNode(" " + n.name + " "));
          label.appendChild(el("span", "muted", tn("rb_msgs", "({0} message, {1} cyclic)", "({0} messages, {1} cyclic)", n.messages, n.cyclic)));
          nodesBox.appendChild(label);
        });
      });
    }
    function setValue(m, s, input) {
      var number = input.getAttribute("data-kind") === "number", v = number ? +input.value : input.value;
      if (number && input.value === "") {   // (emptied, or no number: nothing is sent, the value is back)
        input.removeAttribute("data-typing");
        input.value = input._now || "";
        return;
      }
      api("PUT", bus(page) + "/restbus/values", {message: m, signal: s, value: v}).then(function (res) {
        // (refused too: once the field is left, it shows again what the simulation sends)
        input.removeAttribute("data-typing");
        if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
        render(res.data);
      });
    }
    function msgCard(m) {
      var c = el("div", "rb-msg"), head = el("div", "diag-head");
      head.appendChild(el("strong", "mono", m.name + " (" + m.id + ")"));
      head.appendChild(el("span", "muted", " · " + (m.cycle_ms ? t("rb_every", "every {0} ms", m.cycle_ms) : t("rb_event", "on demand"))));
      c.appendChild(head);
      c._stats = el("div", "sub mono");
      c.appendChild(c._stats);
      if (!m.cycle_ms) {
        var send = el("button", "btn sm", t("rb_send", "Send now"));
        send.type = "button";
        send.id = "rb-" + m.name.replace(/[^A-Za-z0-9_-]/g, "_") + "-send";
        send.addEventListener("click", function () {
          api("POST", bus(page) + "/restbus/send", {message: m.name}).then(function (res) {
            if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
            CAN.say(res.data.result === "queued" ? "ok" : "warn", m.name + " — " + CAN.resultText(res.data.result === "queued" ? "sent" : res.data.result));
          });
        });
        c.appendChild(send);
      }
      var grid = el("div", "sig-fields");
      c._inputs = {};
      Object.keys(m.signals || {}).forEach(function (name) {
        var s = m.signals[name], label = el("label", "sig-field"), input = el("input");
        label.appendChild(document.createTextNode(name + (s.unit ? " (" + s.unit + ")" : "")));
        input.type = typeof s.value === "number" ? "number" : "text";
        input.step = "any";
        input.setAttribute("data-kind", typeof s.value === "number" ? "number" : "text");
        input.addEventListener("input", function () { input.setAttribute("data-typing", "1"); });
        input.addEventListener("change", function () { setValue(m.name, name, input); });
        label.appendChild(input);
        grid.appendChild(label);
        c._inputs[name] = input;
      });
      c.appendChild(grid);
      return c;
    }
    function drawState(d) {
      if (d.bus_running === false) CAN.banner(stateBox, "warn", t("rb_bus_stopped", "The bus is not running."));
      else if (d.running)
        CAN.banner(stateBox, "ok", t("rb_running", "Runs since {0}, started by {1}: {2}.", CAN.hhmm(d.since), d.user, (d.nodes || []).join(", ")),
                   (d.skipped || []).map(function (k) { return t("rb_skipped", "{0} ({1}) left out: {2}", k.message, k.id, CAN.resultText(k.why)); }));
      else CAN.banner(stateBox, d.error ? "warn" : "notice", d.error ? t("rb_failed", "Not running: {0}", d.error) : t("rb_stopped", "Not running."));
    }
    function render(d) {
      nodes(d);
      start.disabled = !!d.running || d.bus_running === false;
      stop.disabled = !d.running;
      reset.disabled = !d.running;
      // (a live region: written when what it says changed, not at every poll)
      var state = JSON.stringify([d.bus_running === false, !!d.running, d.since, d.user, d.running ? d.nodes : "", d.skipped, d.error]);
      if (state !== lastState) drawState(d);
      lastState = state;
      var msgs = d.messages || [], keep = {};
      if (!msgs.length) {
        msgsBox.textContent = "";
        cards = {};
        msgsBox.appendChild(el("p", "muted", t("rb_nothing", "Nothing while it does not run.")));
        return;
      }
      var p = msgsBox.querySelector("p.muted");
      if (p) msgsBox.removeChild(p);
      msgs.forEach(function (m, i) {
        var c = cards[m.name] || (cards[m.name] = msgCard(m));
        keep[m.name] = true;
        c._stats.textContent = t("rb_stats", "sent {0} · skipped {1} · failed {2}", m.sent || 0, m.skipped || 0, m.failed || 0) +
          (m.measured_period_ms ? " · " + t("rb_period", "period {0} ms", (+m.measured_period_ms).toFixed(1)) : "") +
          " · " + String(m.data || "").toUpperCase();
        Object.keys(m.signals || {}).forEach(function (name) {
          var input = c._inputs[name], s = m.signals[name];
          if (!input) return;
          var v = input._now = s.value === null || s.value === undefined ? "" : String(s.value);
          if (input === document.activeElement || input.getAttribute("data-typing")) return;
          if (input.value !== v) input.value = v;
          input.classList.toggle("edited", !!s.edited);
        });
        if (msgsBox.children[i] !== c) msgsBox.insertBefore(c, msgsBox.children[i] || null);
      });
      Object.keys(cards).forEach(function (k) {
        if (!keep[k]) { if (cards[k].parentNode) cards[k].parentNode.removeChild(cards[k]); delete cards[k]; }
      });
    }
    function poll() {
      if (inFlight) return;
      inFlight = true;
      api("GET", bus(page) + "/restbus").then(function (res) {
        inFlight = false;
        if (res.ok) render(res.data);
      });
    }
    function call(b, path, body) {
      busy(b, true);
      api("POST", bus(page) + "/restbus/" + path, body).then(function (res) {
        busy(b, false);
        if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); poll(); return; }
        render(res.data);
        if (window.htmx) htmx.trigger(document.body, "refreshCan");
      });
    }
    start.addEventListener("click", function () {
      var picked = Array.prototype.map.call(nodesBox.querySelectorAll("input:checked"), function (i) { return i.value; });
      if (!picked.length) { CAN.say("error", t("rb_pick", "Tick the nodes to play.")); return; }
      call(start, "start", {nodes: picked});
    });
    stop.addEventListener("click", function () { call(stop, "stop", {}); });
    reset.addEventListener("click", function () { call(reset, "reset", {}); });
    CAN.whileShown(panel, "simulation", 1500, poll);
  }

  // ------------------------------------------------------------ a traced frame's signals
  function initTraceDecode(page) {
    document.addEventListener("can:frame", function (e) {
      var f = e.detail;
      if (page.getAttribute("data-has-db") !== "1" || !f || !f.box) return;
      var id = CAN.idText(f.id) + (f.id & 0x80000000 ? "x" : "");
      api("GET", bus(page) + "/signals/decode?id=" + encodeURIComponent(id) + "&data=" + CAN.hex(f.data, "")).then(function (res) {
        if (!res.ok || !res.data.message || f.box.getAttribute("data-seq") !== String(f.seq)) return;
        var lines = ["", t("tr_signals", "signals of {0}", res.data.message) + (res.data.database ? "  (" + res.data.database + ")" : "")];
        (res.data.signals || []).forEach(function (s) {
          lines.push("  " + s.name + " = " + (s.text !== null && s.text !== undefined ? s.text + " (" + shown(s.value) + ")" : shown(s.value) + (s.unit ? " " + s.unit : "")) +
                     "   " + t("tr_raw", "raw") + " " + shown(s.raw));
        });
        f.box.textContent += lines.join("\n");
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector('[data-can-page="bus"]');
    if (!page) return;
    initSignals(page);
    initSimulation(page);
    initTraceDecode(page);
  });
})();
