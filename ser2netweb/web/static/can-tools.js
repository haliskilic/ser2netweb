// ser2netweb CAN tools: a bus page's Diagnosis tab (the findings and the health report),
// the bit-timing calculator (a bus's Bit timing tab and /can/bittiming) with the bit-rate
// scan, and the Tools tab (the jobs: start, progress, cancel, results, downloads). They
// call /api/can/... (routes/can_tools.py) through can.js's CAN helpers. Vanilla JS, no
// inline script (CSP); server texts go into the page as textContent only.
(function () {
  "use strict";
  var t = CAN.t, tn = CAN.tn, api = CAN.api, el = CAN.el;

  function bus(page) { return "/buses/" + encodeURIComponent(page.getAttribute("data-bid")); }
  function num(v, d) { return v === null || v === undefined || v === "" ? "–" : (+v).toFixed(d); }
  function list(items, cls) {
    var ul = el("ul", cls || "cell-list");
    (items || []).forEach(function (x) { if (x) ul.appendChild(el("li", "", String(x))); });
    return ul;
  }
  function busy(b, on) { if (b) b.disabled = on; }

  // ------------------------------------------------------------ findings
  var SEVERITY = {error: ["diag_error", "problem", "tag-danger"], warning: ["diag_warning", "warning", "tag-warn"],
                  info: ["diag_info", "note", ""]};
  function findingCard(f) {
    var sev = SEVERITY[f.severity] || SEVERITY.info;
    var card = el("div", "diag-item diag-" + (f.severity || "info"));
    card.setAttribute("data-code", f.code || "");
    var head = el("div", "diag-head");
    head.appendChild(el("span", "tag " + sev[2], t(sev[0], sev[1])));
    head.appendChild(document.createTextNode(" "));
    head.appendChild(el("strong", "", f.title || f.code));
    card.appendChild(head);
    if (f.explanation) card.appendChild(el("p", "diag-text", f.explanation));
    if (f.evidence && f.evidence.filter(Boolean).length) {
      card.appendChild(el("div", "diag-k", t("diag_evidence", "What shows it")));
      card.appendChild(list(f.evidence));
    }
    if (f.suggestions && f.suggestions.length) {
      card.appendChild(el("div", "diag-k", t("diag_suggestions", "What to try")));
      card.appendChild(list(f.suggestions));
    }
    return card;
  }
  function renderFindings(box, findings, none) {
    box.textContent = "";
    if (!findings.length) { box.appendChild(el("div", "banner ok", none)); return; }
    findings.forEach(function (f) { box.appendChild(findingCard(f)); });
  }

  function initDiagnosis(page) {
    var panel = page.querySelector('[data-tab-panel="diagnosis"]');
    if (!panel) return;
    var box = panel.querySelector("[data-diag-list]"), last = "", inFlight = false;
    function load() {
      if (inFlight) return;
      inFlight = true;
      api("GET", bus(page) + "/diagnosis").then(function (res) {
        inFlight = false;
        if (!res.ok) { if (res.status !== 401) CAN.banner(box, "error", CAN.failText(res)); last = ""; return; }
        var text = JSON.stringify(res.data.findings);
        if (text === last) return;
        // (not under a pressed pointer or a selection: CAN.redraw)
        if (CAN.redraw(box, function () {
          renderFindings(box, res.data.findings || [], t("diag_none", "Nothing looks wrong on this bus."));
        })) last = text;
      });
    }
    CAN.whileShown(panel, "diagnosis", 3000, load);
    initHealth(panel);
  }

  // ------------------------------------------------------------ the health report
  function row(table, key, value) {
    var tr = el("tr"), th = el("th", "", key), td = el("td");
    th.setAttribute("scope", "row");
    if (value && value.nodeType) td.appendChild(value); else td.textContent = value === undefined || value === null || value === "" ? "–" : String(value);
    tr.appendChild(th);
    tr.appendChild(td);
    table.appendChild(tr);
  }
  function renderHealth(box, r) {
    box.textContent = "";
    var table = el("table", "grid kv health-table"), body = el("tbody");
    table.appendChild(body);
    row(body, t("h_platform", "Platform"), (r.platform || "") + " · Python " + (r.python || ""));
    if (r.kernel) row(body, t("h_kernel", "Linux kernel"), r.kernel.release);
    if (r.af_can) row(body, t("h_sockets", "CAN sockets"), r.af_can.ok ? t("h_sockets_ok", "can be opened")
                                                                       : t("h_sockets_no", "can’t be opened: {0}", r.af_can.error || ""));
    if (r.modules) {
      var mods = Object.keys(r.modules).map(function (name) {
        var m = r.modules[name];
        return name + ": " + (m.loaded ? t("h_loaded", "loaded") : m.builtin ? t("h_builtin", "built in")
                              : m.available ? t("h_available", "available")
                              : m.available === null ? t("h_unseen", "not loaded (this service can’t see which modules are installed)")
                              : t("h_missing", "missing"));
      });
      row(body, t("h_modules", "Kernel modules"), list(mods));
    }
    if (r.linuxcan) row(body, t("h_linuxcan", "Kvaser linuxcan"), r.linuxcan.loaded && r.linuxcan.loaded.length
                        ? r.linuxcan.loaded.join(", ") : t("h_not_loaded", "not loaded"));
    if (r.blacklist) row(body, t("h_blacklist", "Blacklisted modules"), r.blacklist.length
                         ? list(r.blacklist.map(function (b) { return b.module + " — " + b.file + ":" + b.line; }))
                         : t("h_none", "none"));
    if (r.usb) row(body, t("h_usb", "USB CAN adapters"), r.usb.length ? list(r.usb.map(function (d) {
      return d.name + " (" + d.vendor + ":" + d.product_id + ")" + (d.serial ? " · " + t("ad_serial", "serial {0}", d.serial) : "") +
             (d.firmware ? " · " + t("h_firmware", "firmware {0}", d.firmware) : "") +
             " · " + ((d.drivers || []).join(", ") || t("h_no_driver", "no driver")) +
             " · " + ((d.interfaces || []).join(", ") || t("h_no_interface", "no interface")) +
             (d.via_usbip ? " · USB/IP" : "");
    })) : t("h_none", "none"));
    if (r.interfaces) row(body, t("h_interfaces", "CAN interfaces"), r.interfaces.length
                          ? r.interfaces.map(function (i) { return i.name || i.channel || ""; }).join(", ") : t("h_none", "none"));
    if (r.helper) row(body, t("h_helper", "ser2netweb helper"), (r.helper.available ? t("h_yes", "yes") : t("h_no", "no")) +
                      " · CAP_NET_ADMIN " + (r.helper.net_admin ? t("h_yes", "yes") : t("h_no", "no")));
    if (r.python_can) row(body, "python-can", r.python_can.available ? t("h_available", "available")
                                                                     : (r.python_can.problem || t("h_missing", "missing")));
    if (r.adapters_open && r.adapters_open.length) row(body, t("h_open", "Open adapters"), list(r.adapters_open.map(function (a) {
      return [a.name, a.hardware, a.driver, a.firmware ? t("h_firmware", "firmware {0}", a.firmware) : ""].filter(Boolean).join(" · ");
    })));
    var wrap = el("div", "table-scroll");
    wrap.appendChild(table);
    box.appendChild(wrap);
    var f = el("div", "diag-list mt-sm");
    renderFindings(f, r.findings || [], t("h_fine", "Nothing to report about this computer’s CAN side."));
    box.appendChild(f);
  }
  function initHealth(panel) {
    var details = panel.querySelector("[data-health]");
    if (!details) return;
    var box = details.querySelector("[data-health-body]"), loaded = false;
    function load(refresh) {
      var b = details.querySelector("[data-health-refresh]");
      busy(b, true);
      api("GET", "/health" + (refresh ? "?refresh=1" : "")).then(function (res) {
        busy(b, false);
        if (!res.ok) { if (res.status !== 401) CAN.banner(box, "error", CAN.failText(res)); return; }
        loaded = true;
        renderHealth(box, res.data || {});
      });
    }
    details.addEventListener("toggle", function () { if (details.open && !loaded) load(false); });
    details.querySelector("[data-health-refresh]").addEventListener("click", function () { load(true); });
  }

  // ------------------------------------------------------------ bit timing
  function pct(x) { return (100 * x).toFixed(1) + " %"; }
  function regs(r) {
    if (!r) return "";
    return Object.keys(r).map(function (k) { return k + "=" + r[k]; }).join(" ");
  }
  function timingText(x) {
    return t("bt_line", "brp {0}, {1} + {2} quanta (prop {3} + phase {4}), SJW {5}: {6} quanta of {7} ns, sample point {8}, {9} bit/s",
             x.brp, x.tseg1, x.tseg2, x.prop_seg, x.phase_seg1, x.sjw, x.quanta, num(x.tq_ns, 1), pct(x.sample_point),
             num(x.bitrate, 0)) + (x.error_percent ? " (" + t("bt_off", "{0} off", num(x.error_percent, 2) + " %") + ")" : "");
  }
  function timingRows(tbody, rows, name, best) {
    tbody.textContent = "";
    var L = ["", "brp", t("bt_segments", "Segments"), "SJW", t("bt_quanta", "Quanta"), "tq (ns)", t("bt_rate", "Bit rate"),
             t("bt_sp", "Sample point"), t("bt_regs", "Registers")];
    rows.forEach(function (x, i) {
      var tr = el("tr"), cells = [null, String(x.brp), x.prop_seg + " + " + x.phase_seg1 + " + " + x.tseg2, String(x.sjw),
                                  String(x.quanta), num(x.tq_ns, 1), num(x.bitrate, 0) + (x.error_percent ? " (" + num(x.error_percent, 2) + " %)" : ""),
                                  pct(x.sample_point), regs(x.registers) + (x.tdco !== undefined ? " TDCO=" + x.tdco : "")];
      cells.forEach(function (c, j) {
        var td = el("td", j > 0 ? "mono" : "");
        if (j) td.setAttribute("data-label", L[j]);
        if (j === 0) {
          var r = el("input");
          r.type = "radio";
          r.name = name;
          r.value = String(i);
          r.setAttribute("aria-label", t("bt_use", "Use this setting"));
          if (best && x.brp === best.brp && x.tseg1 === best.tseg1 && x.tseg2 === best.tseg2) r.checked = true;
          td.appendChild(r);
        } else td.textContent = c;
        tr.appendChild(td);
      });
      tr._timing = x;
      tbody.appendChild(tr);
    });
    if (!rows.length) {
      var tr = el("tr", "empty"), td = el("td", "muted", t("bt_no_rows", "No setting gives this bit rate."));
      td.colSpan = 9;
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else if (!tbody.querySelector("input:checked")) tbody.querySelector("input").checked = true;
  }
  function picked(tbody) {
    var r = tbody.querySelector("input:checked");
    return r ? r.closest("tr")._timing : null;
  }

  function initBitTiming(root, page) {
    var box = root.querySelector("[data-bt]");
    if (!box) return;
    var form = box.querySelector("[data-bt-form]"), sel = form.querySelector("[data-bt-controller]");
    var clock = form.querySelector("[data-bt-clock]"), fdOnly = form.querySelector("[data-bt-fd-only]");
    var dbit = form.querySelector("[data-bt-dbitrate]"), note = form.querySelector("[data-bt-note]");
    var result = box.querySelector("[data-bt-result]"), rows = box.querySelector("[data-bt-rows]");
    var drows = box.querySelector("[data-bt-drows]"), dataBox = box.querySelector("[data-bt-data]");
    var bid = box.getAttribute("data-bid"), adapterClock = 0, adapterFd = false, lastTdc = null;
    function controllerChanged() {
      var o = sel.options[sel.selectedIndex];
      var fd = o.value === "adapter" ? adapterFd : o.getAttribute("data-fd") === "1";
      var hz = o.value === "adapter" ? adapterClock : +o.getAttribute("data-clock");
      if (hz) clock.value = String(hz / 1e6);
      dbit.disabled = !fd;
      if (!fd) dbit.value = "";
      fdOnly.hidden = !fd || !dbit.value;
      note.textContent = fd ? "" : t("bt_classic", "This controller has no CAN FD data phase.");
    }
    sel.addEventListener("change", controllerChanged);
    dbit.addEventListener("input", function () { fdOnly.hidden = !dbit.value; });
    if (bid) api("GET", "/bittiming/controllers?bus=" + encodeURIComponent(bid)).then(function (res) {
      var first = res.ok && res.data && res.data.controllers && res.data.controllers[0];
      var opt = sel.querySelector("[data-adapter]");
      if (first && first.name === "adapter" && opt) {
        adapterClock = first.clock;
        adapterFd = !!first.data;
        opt.hidden = false;
        opt.disabled = false;
        opt.textContent = first.title;
        sel.value = "adapter";
      }
      controllerChanged();
    });
    else controllerChanged();
    function query() {
      var q = "controller=" + encodeURIComponent(sel.value) + "&clock=" + Math.round(+clock.value * 1e6) +
              "&bitrate=" + encodeURIComponent(form.querySelector("[data-bt-bitrate]").value);
      var sp = form.querySelector("[data-bt-sp]").value, sjw = form.querySelector("[data-bt-sjw]").value;
      var dsp = form.querySelector("[data-bt-dsp]").value;
      if (sp) q += "&sample_point=" + (+sp / 100);
      if (sjw) q += "&sjw=" + encodeURIComponent(sjw);
      if (dbit.value && !dbit.disabled) q += "&data_bitrate=" + encodeURIComponent(dbit.value) + (dsp ? "&data_sample_point=" + (+dsp / 100) : "");
      if (bid) q += "&bus=" + encodeURIComponent(bid);
      return q;
    }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (form.reportValidity && !form.reportValidity()) return;
      var go = form.querySelector('button[type="submit"]');
      busy(go, true);
      api("GET", "/bittiming?" + query()).then(function (res) {
        busy(go, false);
        if (!res.ok) { if (res.status !== 401) CAN.banner(note, "error", CAN.failText(res), null, true); return; }
        var d = res.data;
        note.textContent = "";
        result.hidden = false;
        var best = result.querySelector("[data-bt-best]");
        best.textContent = "";
        best.appendChild(el("div", "bt-best", d.best ? t("bt_best", "Best: {0}", timingText(d.best)) : t("bt_none", "No setting of this controller gives this bit rate at this clock.")));
        if (d.best && d.best.registers) best.appendChild(el("div", "mono bt-regs", regs(d.best.registers)));
        if (d.linux) best.appendChild(el("div", "sub", t("bt_linux", "What Linux picks itself (ip link … bitrate): {0}", timingText(d.linux))));
        var notes = result.querySelector("[data-bt-notes]");
        notes.textContent = "";
        (d.notes || []).forEach(function (n) { notes.appendChild(el("li", "", n)); });
        result.querySelector("[data-bt-count]").textContent = d.count > d.timings.length
          ? t("bt_count_more", "({0} of {1} shown)", d.timings.length, d.count) : tn("bt_count", "({0} setting)", "({0} settings)", d.count);
        timingRows(rows, d.timings || [], "bt-pick", d.best);
        dataBox.hidden = !d.data;
        if (d.data) {
          timingRows(drows, d.data.timings || [], "bt-dpick", d.data.best);
          box.querySelector("[data-bt-dcount]").textContent = tn("bt_count", "({0} setting)", "({0} settings)", d.data.count);
        }
        // above 1 Mbit/s: TDC on (the hint is among the notes), to apply with the setting
        lastTdc = (d.data && d.data.tdc) || null;
        var tdcBox = box.querySelector("[data-bt-tdc-box]");
        if (tdcBox) tdcBox.hidden = !lastTdc;
      });
    });
    // apply / save the picked setting
    function settings() {
      var exact = box.querySelector("[data-bt-exact]"), x = picked(rows), dx = dataBox.hidden ? null : picked(drows), out = {};
      if (!x) return null;
      var take = function (s, prefix) {
        if (exact && exact.checked) Object.keys(s).forEach(function (k) { out[k] = s[k]; });
        else {
          out[prefix + "bitrate"] = s[prefix + "bitrate"];
          out[prefix + "sample_point"] = s[prefix + "sample_point"];
          out[prefix + "sjw"] = s[prefix + "sjw"];
          ["tq", "prop_seg", "phase_seg1", "phase_seg2"].forEach(function (k) { out[prefix + k] = 0; });
        }
      };
      take(x.settings, "");
      if (dx) {
        take(dx.settings, "data_");
        out.fd = true;
        // TDC with this data phase: auto with its sample point, or left to the driver (what
        // was set for another data phase would not fit)
        var tdc = box.querySelector("[data-bt-tdc]"), max = lastTdc && lastTdc.tdco_max;
        var on = lastTdc && tdc && tdc.checked && dx.tdco !== undefined;
        out.tdc_mode = on ? "auto" : "";
        out.tdco = on ? (max ? Math.min(dx.tdco, max) : dx.tdco) : 0;
        out.tdcv = 0;
        out.tdcf = 0;
      }
      return out;
    }
    var out = box.querySelector("[data-bt-applied]");
    var apply = box.querySelector("[data-bt-apply]"), save = box.querySelector("[data-bt-save]");
    if (apply) apply.addEventListener("click", function () {
      var s = settings();
      if (!s) return;
      busy(apply, true);
      api("PUT", "/buses/" + encodeURIComponent(bid) + "/settings", s).then(function (res) {
        busy(apply, false);
        if (!res.ok) { if (res.status !== 401) CAN.banner(out, "error", CAN.failText(res), null, true); return; }
        var r = (res.data && res.data.settings) || {};
        if (r.ok === false || r.differs) CAN.banner(out, "warn", t("set_differs", "Applied, but the adapter runs something else:") + " " + (r.warning || ""), null, true);
        else CAN.banner(out, "ok", t("set_done", "Applied: the adapter runs the new settings now."), null, true);
        if (window.htmx) htmx.trigger(document.body, "refreshCan");
      });
    });
    if (save) save.addEventListener("click", function () {
      var s = settings();
      if (!s || !window.confirm(t("q_bt_save", "Apply this bit timing and start the bus afresh with it? Its clients are disconnected."))) return;
      busy(save, true);
      api("PATCH", "/buses/" + encodeURIComponent(bid), {bus: s}).then(function (res) {
        busy(save, false);
        if (!res.ok) { if (res.status !== 401) CAN.banner(out, "error", CAN.failText(res), null, true); return; }
        CAN.banner(out, "ok", t("bt_saved", "Applied: the bus runs with it."), (res.data && res.data.warnings) || [], true);
        if (window.htmx) htmx.trigger(document.body, "refreshCan");
      });
    });
    // registers -> bit rate
    var rform = box.querySelector("[data-bt-regs]");
    rform.addEventListener("submit", function (e) {
      e.preventDefault();
      var outBox = rform.querySelector("[data-bt-regs-out]");
      var q = "controller=" + encodeURIComponent(sel.value) + "&clock=" + Math.round(+clock.value * 1e6) +
              (rform.querySelector("[data-bt-regs-data]").checked ? "&data=1" : "") + (bid ? "&bus=" + encodeURIComponent(bid) : "");
      var bad = "";
      rform.querySelector("[data-bt-regs-text]").value.split(/[\s,;]+/).forEach(function (part) {
        if (!part) return;
        var m = /^([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(\S+)$/.exec(part);
        if (!m) { bad = part; return; }
        q += "&" + encodeURIComponent(m[1]) + "=" + encodeURIComponent(m[2]);
      });
      if (bad) { CAN.banner(outBox, "error", t("bt_regs_bad", "Write each register as NAME=VALUE: {0}", bad)); return; }
      api("GET", "/bittiming/registers?" + q).then(function (res) {
        if (!res.ok) { if (res.status !== 401) CAN.banner(outBox, "error", CAN.failText(res)); return; }
        CAN.banner(outBox, "ok", timingText(res.data));
      });
    });
  }

  // ------------------------------------------------------------ jobs
  var RECORDING = ["capture", "export", "replay"];
  // the result's table of a kind (as routes/can_tools.py's CSV)
  var TABLES = {canfdtest: ["problems.items"], sequence: ["problems.items"], "id-sweep": ["rows"],
                "timing-matrix": ["steps"], latency: ["histogram_us"], expect: ["missing", "different", "extra", "timing"],
                responder: ["rules"], "bitrate-scan": ["steps", "found"]};
  var STATES = {starting: ["job_starting", "starting"], running: ["job_running", "running"], done: ["job_done", "done"],
                cancelled: ["job_cancelled", "cancelled"], error: ["job_error", "failed"]};
  function dig(o, path) {
    path.split(".").forEach(function (p) { o = o && typeof o === "object" ? o[p] : undefined; });
    return o;
  }
  function cellText(v) {
    if (v === null || v === undefined) return "";
    if (typeof v === "object") return JSON.stringify(v);
    if (typeof v === "number" && !isFinite(v)) return String(v);
    if (typeof v === "number" && v !== Math.round(v)) return String(+v.toFixed(3));
    return String(v);
  }
  function resultTables(job) {
    var wrap = el("div");
    (TABLES[job.kind] || []).forEach(function (path) {
      var rows = dig(job.result || {}, path);
      if (!rows || !rows.length) return;
      wrap.appendChild(el("div", "diag-k", path));
      var cols = [];
      rows.slice(0, 500).forEach(function (r) {
        if (r && typeof r === "object") Object.keys(r).forEach(function (k) { if (cols.indexOf(k) === -1) cols.push(k); });
      });
      if (!cols.length) cols = ["value"];
      var table = el("table", "grid stackable th-wrap job-table"), head = el("tr"), body = el("tbody");
      cols.forEach(function (c) { head.appendChild(el("th", "", c)); });
      var thead = el("thead");
      thead.appendChild(head);
      table.appendChild(thead);
      rows.slice(0, 500).forEach(function (r) {
        var tr = el("tr");
        cols.forEach(function (c) {
          var td = el("td", "mono", cellText(r && typeof r === "object" ? r[c] : r));
          td.setAttribute("data-label", c);
          tr.appendChild(td);
        });
        body.appendChild(tr);
      });
      table.appendChild(body);
      var sc = el("div", "table-scroll");
      sc.appendChild(table);
      wrap.appendChild(sc);
      if (rows.length > 500) wrap.appendChild(el("p", "sub", t("job_more_rows", "{0} more rows: download the result.", rows.length - 500)));
    });
    return wrap;
  }

  function Jobs(page) {
    var self = this, titles = {};
    Array.prototype.forEach.call(page.querySelectorAll("[data-tool-form]"), function (f) {
      var o = page.querySelector('[data-tool-pick] option[value="' + f.getAttribute("data-tool-form") + '"]');
      var h = f.closest("[data-bt-scan]");
      titles[f.getAttribute("data-tool-form")] = o ? o.textContent : h ? h.querySelector("h3").textContent : f.getAttribute("data-tool-form");
    });
    var me = page.getAttribute("data-user"), admin = page.getAttribute("data-is-admin") === "1";
    var cards = {}, open = {}, inFlight = false;
    this.list = page.querySelector("[data-jobs-list]");
    this.scan = page.querySelector("[data-scan-job]");

    function card(j) {
      var c = el("div", "job-item job-" + j.state);
      c.setAttribute("data-job", j.id);
      var head = el("div", "diag-head"), st = STATES[j.state] || [null, j.state];
      head.appendChild(el("strong", "", titles[j.kind] || j.kind));
      head.appendChild(document.createTextNode(" "));
      head.appendChild(el("span", "tag" + (j.state === "error" ? " tag-danger" : j.state === "running" ? " tag-ok" : ""), st[0] ? t(st[0], st[1]) : st[1]));
      if (j.verdict) {
        head.appendChild(document.createTextNode(" "));
        head.appendChild(el("span", "tag " + (j.verdict === "pass" ? "tag-ok" : "tag-danger"), j.verdict === "pass" ? t("job_pass", "pass") : t("job_fail", "fail")));
      }
      head.appendChild(el("span", "muted", " · " + j.id + " · " + j.user + (j.started ? " · " + CAN.hhmm(j.started) : "") +
                                           " · " + num(j.elapsed_s, 1) + " s"));
      c.appendChild(head);
      var p = j.progress || {};
      if (j.state === "running" || j.state === "starting") {
        var bar = el("progress", "job-progress");
        bar.max = 100;
        if (p.percent !== null && p.percent !== undefined) bar.value = p.percent;
        bar.setAttribute("aria-label", t("job_progress", "Progress"));
        c.appendChild(bar);
        if (p.total) c.appendChild(el("span", "muted", " " + p.done + " / " + p.total));
      }
      if (j.summary) c.appendChild(el("p", "diag-text", j.summary));
      if (j.error) c.appendChild(el("div", "banner error", j.error.detail || j.error.code));
      var acts = el("div", "row-actions start");
      if ((j.state === "running" || j.state === "starting") && (j.user === me || admin)) {
        var stop = el("button", "btn sm danger", t("job_cancel", "Cancel"));
        stop.type = "button";
        stop.id = "job-" + j.id + "-cancel";
        stop.addEventListener("click", function () {
          busy(stop, true);
          api("DELETE", bus(page) + "/jobs/" + encodeURIComponent(j.id)).then(function (res) {
            busy(stop, false);
            if (!res.ok && res.status !== 401) CAN.say("error", CAN.failText(res));
            self.refresh();
          });
        });
        acts.appendChild(stop);
      }
      ["json", "csv"].forEach(function (fmt) {
        var a = el("a", "btn sm", fmt.toUpperCase());
        a.href = CAN.base() + "/api/can" + bus(page) + "/jobs/" + encodeURIComponent(j.id) + "/result?format=" + fmt;
        a.setAttribute("download", "");
        a.id = "job-" + j.id + "-" + fmt;
        acts.appendChild(a);
      });
      c.appendChild(acts);
      var det = el("details", "job-details"), sum = el("summary", "", t("job_details", "Result in detail"));
      sum.id = "job-" + j.id + "-details";
      det.appendChild(sum);
      det.open = !!open[j.id];
      det.addEventListener("toggle", function () { open[j.id] = det.open; });
      det.appendChild(resultTables(j));
      var pre = el("pre", "mono job-json", JSON.stringify(j.result || {}, null, 1).slice(0, 20000));
      det.appendChild(pre);
      det.appendChild(el("div", "sub", t("job_params", "Parameters: {0}", JSON.stringify(j.params || {}))));
      c.appendChild(det);
      return c;
    }
    // (a running job's card is drawn again as its progress moves: not under a pressed
    // pointer or a selection, CAN.redraw)
    function render(box, jobs, empty) {
      if (!box) return;
      CAN.redraw(box, function () {
        var keep = {}, pre = box === self.scan ? "s" : "";
        // the cards of jobs that are gone: out of the list and of the page's memory
        jobs.forEach(function (j) { keep[j.id] = true; });
        Array.prototype.slice.call(box.querySelectorAll("[data-job]")).forEach(function (c) {
          var id = c.getAttribute("data-job");
          if (keep[id]) return;
          box.removeChild(c);
          delete cards[pre + id];
        });
        var p = box.querySelector("p.muted");
        if (p && p.parentNode !== box) p = null;
        if (!jobs.length) {   // (a live region: its text is put in once, not at every poll)
          if (p && p.textContent === empty && box.children.length === 1) return;
          box.textContent = "";
          box.appendChild(el("p", "muted", empty));
          return;
        }
        if (p) box.removeChild(p);
        jobs.forEach(function (j, i) {
          var key = JSON.stringify(j), c = cards[pre + j.id];
          if (!c || c._key !== key) {
            var made = card(j);
            made._key = key;
            if (c && c.parentNode === box) box.replaceChild(made, c);
            c = made;
            cards[pre + j.id] = c;
          }
          if (box.children[i] !== c) box.insertBefore(c, box.children[i] || null);
        });
      });
    }
    this.refresh = function () {
      if (inFlight) return;
      inFlight = true;
      api("GET", bus(page) + "/jobs").then(function (res) {
        inFlight = false;
        if (!res.ok) return;
        var jobs = res.data.jobs || [], known = {};
        jobs.forEach(function (j) { known[j.id] = true; });
        Object.keys(open).forEach(function (id) { if (!known[id]) delete open[id]; });
        // (captures, exports and replays are the Recording and Replay tabs')
        render(self.list, jobs.filter(function (j) { return j.kind !== "bitrate-scan" && RECORDING.indexOf(j.kind) < 0; }),
               t("jobs_none", "No job ran on this bus in the last hour."));
        render(self.scan, jobs.filter(function (j) { return j.kind === "bitrate-scan"; }).slice(0, 1), "");
      });
    };
  }

  function collect(form) {
    var params = {}, problem = "";
    Array.prototype.forEach.call(form.querySelectorAll("[data-p]"), function (f) {
      var k = f.getAttribute("data-p"), type = f.getAttribute("data-t"), v = f.value;
      if (type === "bool") params[k] = f.checked;
      else if (type === "int") {
        params[k] = v.trim() ? CAN.whole(v) : 0;
        if (params[k] === null) problem = t("tool_bad_int", "{0}: enter a whole number.", k);
      }
      else if (type === "float") params[k] = +v || 0;
      else if (type === "ints" || type === "floats" || type === "strs") {
        params[k] = v.split(/[\s,;]+/).filter(function (x) { return x; }).map(function (x) {
          return type === "strs" ? x : +x;
        });
        if (type !== "strs" && params[k].some(function (x) { return isNaN(x); })) problem = t("tool_bad_number", "{0}: numbers only, separated by commas.", k);
        else if (type === "ints" && params[k].some(function (x) { return CAN.whole(x) === null; })) problem = t("tool_bad_int", "{0}: enter a whole number.", k);
      } else if (type === "lines") params[k] = v.split(/\n/).map(function (x) { return x.trim(); }).filter(function (x) { return x; });
      else if (type === "json") {
        try { params[k] = v.trim() ? JSON.parse(v) : []; } catch (e) { problem = t("tool_bad_json", "{0} is not valid JSON: {1}", k, e.message); }
      } else params[k] = v;
    });
    var extra = form.querySelector("[data-tool-extra]");
    if (extra && extra.value.trim()) {
      try {
        var more = JSON.parse(extra.value);
        if (!more || typeof more !== "object" || Array.isArray(more)) throw new Error(t("tool_object", "an object is expected"));
        Object.keys(more).forEach(function (k) { params[k] = more[k]; });
      } catch (e) { problem = t("tool_bad_json", "{0} is not valid JSON: {1}", t("tool_extra", "Other parameters"), e.message); }
    }
    return {params: params, problem: problem};
  }

  function initTools(page) {
    var forms = page.querySelectorAll("[data-tool-form]");
    if (!forms.length) return;
    var jobs = new Jobs(page), pick = page.querySelector("[data-tool-pick]");
    if (pick) pick.addEventListener("change", function () {
      Array.prototype.forEach.call(page.querySelectorAll('[data-tab-panel="tools"] [data-tool-form]'), function (f) {
        f.hidden = f.getAttribute("data-tool-form") !== pick.value;
      });
    });
    Array.prototype.forEach.call(forms, function (form) {
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        if (form.reportValidity && !form.reportValidity()) return;
        var kind = form.getAttribute("data-tool-form"), got = collect(form), go = form.querySelector('button[type="submit"]');
        if (got.problem) { CAN.say("error", got.problem); return; }
        var file = form.querySelector("[data-expect-file]");
        var first = (file && file.files && file.files[0] && !(got.params.expected || []).length)
          ? CAN.upload("POST", "/frames-from-log?name=" + encodeURIComponent(file.files[0].name), file.files[0]).then(function (res) {
              if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return false; }
              got.params.expected = res.data.frames;
              if (res.data.truncated) CAN.say("warn", t("tool_truncated", "Only the first {0} frames of the file are expected.", res.data.count));
              if (res.data.unreadable) CAN.say("warn", CAN.tn("tool_unreadable", "{0} line of the file could not be read and is not among them ({1}).", "{0} lines of the file could not be read and are not among them ({1}).", res.data.unreadable, res.data.unreadable_first));
              return true;
            })
          : Promise.resolve(true);
        busy(go, true);
        first.then(function (ok) {
          if (!ok) { busy(go, false); return; }
          return api("POST", bus(page) + "/jobs", {kind: kind, params: got.params}).then(function (res) {
            busy(go, false);
            if (!res.ok) { if (res.status !== 401) CAN.say("error", CAN.failText(res)); return; }
            CAN.say("ok", t("job_started", "Started: {0} ({1}).", res.data.kind, res.data.id));
            jobs.refresh();
          });
        });
      });
    });
    CAN.whileShown(page.querySelector('[data-tab-panel="tools"]'), "tools", 1500, jobs.refresh);
    CAN.whileShown(page.querySelector('[data-tab-panel="bittiming"]'), "bittiming", 1500, function () {
      if (jobs.scan) jobs.refresh();
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector('[data-can-page="bus"]');
    var root = page || document.querySelector('[data-can-page="bittiming"]');
    if (root) initBitTiming(root, page);
    if (!page) return;
    initDiagnosis(page);
    initTools(page);
  });
})();
