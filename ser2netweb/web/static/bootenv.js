// ser2netweb: a board's bootloader environment (issue #201) in the pages.
//
// Two places use it: the console's bootloader pane (_console.html: read the board, compare
// with its default environment, return to it, apply a profile, one variable, several
// boards) and the Bootloader page (bootenv.html: profiles, snapshots and their
// differences, the mappings' default environments, the jobs). Everything goes through
// /api/bootenv and /api/mappings/{mid}/bootenv (routes/bootenv.py); the jobs run on the
// server. Server texts go into the page as text only (textContent).
(function () {
  "use strict";

  var texts = null;
  function t(key, fallback) {
    if (!texts) {
      texts = {};
      var holder = document.querySelector("[data-bootenv-i18n]");
      if (holder) { try { texts = JSON.parse(holder.getAttribute("data-bootenv-i18n") || "{}") || {}; } catch (e) {} }
    }
    var s = texts[key];
    if (s === undefined || s === null) s = fallback === undefined ? key : fallback;
    s = String(s);
    for (var i = 2; i < arguments.length; i++) s = s.split("{" + (i - 2) + "}").join(arguments[i]);
    return s;
  }
  // a link from the page's texts: only a web page (http:, https:, any host; a path of this
  // site is one too), as the URL parser reads it; none with a control character in it,
  // which the parser would drop ("/\t/host" is another site's page)
  function webLink(value) {
    value = String(value || "");
    if (!value || /[\u0000-\u001f\u007f]/.test(value)) return "";
    try {
      var u = new URL(value, window.location.href);
      return u.protocol === "http:" || u.protocol === "https:" ? u.href : "";
    } catch (e) { return ""; }
  }
  function meta(name) {
    var m = document.querySelector('meta[name="' + name + '"]');
    return m ? m.getAttribute("content") : "";
  }
  function api(method, path, body) {
    var headers = {"Accept": "application/json"};
    if (method !== "GET") headers["X-CSRF-Token"] = meta("csrf-token");
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return fetch(meta("ser2net-base") + "/api" + path, {
      method: method, credentials: "same-origin", headers: headers, cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function (r) {
      var tok = r.headers.get("X-CSRF-Token");
      if (tok) { var m = document.querySelector('meta[name="csrf-token"]'); if (m) m.setAttribute("content", tok); }
      return r.text().then(function (text) {
        var data = null;
        try { data = JSON.parse(text); } catch (e) {}
        return {ok: r.ok, status: r.status, data: data, text: text};
      });
    }, function () { return {ok: false, status: 0, data: null, text: ""}; });
  }
  function why(r) {
    if (r.data && r.data.detail) return r.data.detail + (r.data.rows ? " " + JSON.stringify(r.data.rows) : "");
    if (r.data && r.data.error) return r.data.error;
    return t("failed", "", r.status);
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function btn(label, cls, onclick) {
    var b = el("button", "btn sm" + (cls ? " " + cls : ""), label);
    b.type = "button";
    if (onclick) b.addEventListener("click", onclick);
    return b;
  }
  function input(type, value, attrs) {
    var i = el(type === "textarea" ? "textarea" : "input");
    if (type !== "textarea") i.type = type;
    if (value !== undefined && value !== null) i.value = value;
    Object.keys(attrs || {}).forEach(function (k) { i.setAttribute(k, attrs[k]); });
    return i;
  }
  function select(options, value) {
    var s = el("select");
    options.forEach(function (o) {
      var opt = el("option", "", o[1]);
      opt.value = o[0];
      if (o[0] === value) opt.selected = true;
      s.appendChild(opt);
    });
    return s;
  }
  function field(label, control) {
    var l = el("label", "", label);
    l.appendChild(control);
    return l;
  }
  function row() {
    var r = el("div", "cmds-row");
    for (var i = 0; i < arguments.length; i++) if (arguments[i]) r.appendChild(arguments[i]);
    return r;
  }
  function check(label, checked) {
    var c = input("checkbox");
    c.checked = !!checked;
    var l = el("label", "be-check");
    l.appendChild(c);
    l.appendChild(document.createTextNode(" " + label));
    return {label: l, box: c};
  }
  function when(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    return d.toLocaleString();
  }
  function enc(s) { return encodeURIComponent(s); }

  // ------------------------------------------------------------ shared views
  function diffTable(diff) {
    var table = el("table", "grid be-diff");
    var head = el("tr");
    [t("variable"), t("board"), t("wanted")].forEach(function (h) { head.appendChild(el("th", "", h)); });
    var thead = el("thead");
    thead.appendChild(head);
    table.appendChild(thead);
    var body = el("tbody");
    diff.forEach(function (d) {
      var tr = el("tr", "be-" + d.change);
      tr.appendChild(el("td", "mono", d.name + " (" + t("ch_" + d.change, d.change) + ")"));
      tr.appendChild(el("td", "mono", d.a === null ? t("unset") : d.a));
      tr.appendChild(el("td", "mono", d.b === null ? t("unset") : d.b));
      body.appendChild(tr);
    });
    table.appendChild(body);
    var wrap = el("div", "table-scroll");
    wrap.appendChild(table);
    return wrap;
  }
  function varsTable(vars) {
    var table = el("table", "grid be-diff");
    var body = el("tbody");
    Object.keys(vars || {}).forEach(function (k) {
      var tr = el("tr");
      tr.appendChild(el("td", "mono", k));
      tr.appendChild(el("td", "mono", vars[k]));
      body.appendChild(tr);
    });
    table.appendChild(body);
    var wrap = el("div", "table-scroll");
    wrap.appendChild(table);
    return wrap;
  }
  function resultView(st) {
    var box = el("div", "be-result");
    var r = st.result || {}, b = r.bootenv || {};
    var head = t("state_" + st.state, st.state) + (r.detail ? " — " + r.detail : "");
    var p = el("p", st.state === "failed" ? "err" : (st.state === "stopped" ? "warn" : ""), head);
    box.appendChild(p);
    if (r.reason && st.state !== "done") box.appendChild(el("p", "muted", t("r_" + r.reason, r.reason)));
    if (b.note) box.appendChild(el("p", "muted", b.note));
    var facts = [];
    if (b.method) facts.push(t("res_method", "", b.method));
    if (b.op === "apply" || b.op === "factory" || b.op === "set") {
      if (st.state === "done") facts.push(b.persistent ? t("res_stored") : t("res_not_stored"));
      if (b.verify) facts.push(b.verify.ok ? t("res_verified") : t("res_mismatch", "", b.verify.mismatch.length));
      if (b.reboot && b.reboot.ok) facts.push(t("res_reboot"));
    }
    if (b.op === "get") facts.push(b.value === null || b.value === undefined ? t("res_unset", "", b.name) : t("res_value", "", b.name, b.value));
    if (b.op === "pull" && b.vars) facts.push(t("res_vars", "", Object.keys(b.vars).length));
    if (b.backup) facts.push(t("res_backup", "", b.backup));
    if (facts.length) box.appendChild(el("p", "", facts.join(" · ")));
    if (b.warnings && b.warnings.length) {
      box.appendChild(el("h4", "", t("warnings")));
      var ul = el("ul", "be-warn");
      b.warnings.forEach(function (w) { ul.appendChild(el("li", "warn", w)); });
      box.appendChild(ul);
    }
    if (b.verify && b.verify.mismatch && b.verify.mismatch.length) {
      box.appendChild(diffTable(b.verify.mismatch.map(function (m) {
        return {name: m.name, change: "changed", a: m.have, b: m.want};
      })));
    } else if (b.diff && b.diff.length) {
      box.appendChild(el("h4", "", t("diff_title")));
      box.appendChild(diffTable(b.diff));
    } else if (b.op === "pull" && b.vars) {
      var det = el("details");
      det.appendChild(el("summary", "", t("count_vars", "", Object.keys(b.vars).length)));
      det.appendChild(varsTable(b.vars));
      box.appendChild(det);
    }
    return box;
  }
  // a job's status, polled until it ends; `onEnd(status)`
  function follow(box, jid, onEnd) {
    var line = el("p", "muted", t("loading"));
    var stop = btn(t("stop"), "danger", function () { api("POST", "/bootenv/jobs/" + jid + "/stop"); });
    var link = el("a", "", t("transcript"));
    link.href = meta("ser2net-base") + "/api/bootenv/jobs/" + jid + "/transcript";
    box.appendChild(row(line, stop, link));
    var out = el("div");
    box.appendChild(out);
    function tick() {
      if (!document.body.contains(box)) return;
      api("GET", "/bootenv/jobs/" + jid + "?transcript=0").then(function (r) {
        if (!r.ok) { line.textContent = why(r); return; }
        var st = r.data, pr = st.progress || {};
        var running = st.state === "running" || st.state === "queued";
        var text = t("state_" + st.state, st.state);
        if (running && pr.phase) {
          text += " · " + t("phase", "", t("ph_" + pr.phase, pr.phase));
          if (pr.total) text += " (" + (pr.done || pr.bytes || 0) + "/" + pr.total + ")";
          // (a webhook reset waiting in the reset queue for its PDU)
          if (typeof pr.queue === "number" && pr.queue > 0) text += " · " + t("queue_pos", "", pr.queue);
        }
        line.textContent = text;
        stop.hidden = !running;
        if (running) { setTimeout(tick, 1000); return; }
        out.innerHTML = "";
        out.appendChild(resultView(st));
        if (onEnd) onEnd(st);
      });
    }
    tick();
  }
  function started(box, r, onEnd) {
    if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
    follow(box, r.data.job, onEnd);
  }
  function paramInputs(params, values) {
    var wrap = el("div", "be-params");
    var inputs = {};
    (params || []).forEach(function (p) {
      var i;
      if (p.kind === "choice") i = select((p.choices || []).map(function (c) { return [c, c]; }), values[p.name] || p.default || "");
      else i = input("text", values[p.name] || "", {placeholder: p.default || ""});
      inputs[p.name] = i;
      wrap.appendChild(field((p.label || p.name) + " ({" + p.name + "})", i));
    });
    return {node: wrap, values: function () {
      var out = {};
      Object.keys(inputs).forEach(function (k) { if (inputs[k].value !== "") out[k] = inputs[k].value; });
      return out;
    }};
  }

  // ------------------------------------------------------------ the console's pane
  var P = null;
  function openPane(root) {
    var pane = document.getElementById("bootenv-pane");
    if (!pane) return;
    P = {root: root, pane: pane, mid: root.getAttribute("data-mapping"),
         name: root.getAttribute("data-mapping-name"), admin: root.getAttribute("data-admin") === "1"};
    pane.hidden = false;
    pane.innerHTML = "";
    var head = el("div", "cmds-head");
    var h = el("h4", "", t("title_pane", "", P.name) + " ");
    var badge = el("span", "tag tag-warn be-preview", t("preview"));
    badge.setAttribute("data-be-preview", "");
    h.appendChild(badge);
    head.appendChild(h);
    head.appendChild(btn(t("close"), "", function () { pane.hidden = true; pane.innerHTML = ""; }));
    pane.appendChild(head);
    // (a preview: what it was checked against, and the guide)
    var note = el("p", "muted be-preview-note");
    var link = el("a", "", t("preview_note"));
    var guide = webLink(t("guide_url"));
    if (guide) link.href = guide;
    link.target = "_blank";
    link.rel = "noopener";
    note.appendChild(link);
    pane.appendChild(note);
    pane.appendChild(row(btn(t("pull"), "primary", pull), btn(t("compare_default"), "", compareDefault),
                         btn(t("to_default"), "", toDefault), btn(t("apply"), "", applyForm),
                         btn(t("one_var"), "", varForm), btn(t("bulk"), "", bulkForm)));
    P.info = el("div", "be-info");
    P.body = el("div", "be-body");
    pane.appendChild(P.info);
    pane.appendChild(P.body);
    showDefault();
  }
  function showDefault(withDiff) {
    api("GET", "/mappings/" + enc(P.mid) + "/bootenv/default").then(function (r) {
      if (!P) return;
      P.info.innerHTML = "";
      if (!r.ok) { P.info.appendChild(el("p", "err", why(r))); return; }
      var d = r.data;
      P.def = d.default;
      if (d.power_on_pending) {   // (a two-step reset's power-on request not answered)
        P.info.appendChild(powerLine(d.power_on_pending, P.mid, P.admin, function () { showDefault(withDiff); }));
      }
      if (d.dirty) {
        var warn = el("p", "warn", t("dirty", "", d.dirty.detail || ""));
        P.info.appendChild(warn);
        if (P.admin) P.info.appendChild(row(btn(t("dirty_clear"), "", function () {
          api("DELETE", "/mappings/" + enc(P.mid) + "/bootenv/dirty").then(function () { showDefault(withDiff); });
        })));
      }
      if (!d.default) { P.info.appendChild(el("p", "muted", t("default_none"))); return; }
      P.info.appendChild(el("p", "", t("default_is", "", d.default.profile, d.default.mode)));
      if (d.problem) P.info.appendChild(el("p", "err", d.problem));
      if (!withDiff) return;
      if (!d.latest) P.info.appendChild(el("p", "muted", t("default_nosnap")));
      else if (d.diff && !d.diff.length) P.info.appendChild(el("p", "", t("default_same")));
      else if (d.diff) {
        P.info.appendChild(el("p", "muted", t("snapshot") + ": " + when(d.latest.taken)));
        P.info.appendChild(diffTable(d.diff));
      }
    });
  }
  function fresh(title) {
    P.body.innerHTML = "";
    if (title) P.body.appendChild(el("h4", "", title));
    return P.body;
  }
  function pull() {
    var box = fresh(t("pull"));
    api("POST", "/mappings/" + enc(P.mid) + "/bootenv/pull").then(function (r) {
      started(box, r, function () { showDefault(true); });
    });
  }
  function compareDefault() {
    fresh();
    showDefault(true);
  }
  function toDefault() {
    if (!P.def) { fresh().appendChild(el("p", "muted", t("default_none"))); return; }
    if (!window.confirm(t("q_to_default", "", P.def.profile, P.def.mode))) return;
    var box = fresh(t("to_default"));
    api("POST", "/mappings/" + enc(P.mid) + "/bootenv/apply", {}).then(function (r) {
      started(box, r, function () { showDefault(true); });
    });
  }
  function applyForm() {
    var box = fresh(t("apply_title", "", P.name));
    api("GET", "/bootenv/profiles").then(function (r) {
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      var profiles = r.data.profiles.filter(function (p) { return !p.problem; });
      if (!profiles.length) { box.appendChild(el("p", "muted", t("none"))); return; }
      var pick = select(profiles.map(function (p) { return [p.name, p.name]; }), profiles[0].name);
      var modes = [["merge", t("mode_merge")]];
      if (P.admin) modes.push(["exact", t("mode_exact")], ["factory", t("mode_factory")]);
      var mode = select(modes, "merge");
      var method = select([["auto", t("method_auto")], ["A", t("method_A")], ["B", t("method_B")],
                           ["C", t("method_C")]], "auto");
      var reboot = check(t("reboot_verify")), nosave = check(t("no_save")), force = check(t("force"));
      var first = check(t("reset_first"));
      // (a reset may lose a RAM copy an unknown saveenv left; a new board's "bad CRC")
      var ack = check(t("ack_unsaved")), fresh_board = check(t("new_board"));
      var paramsBox = el("div");
      var params = null;
      function load() {
        var prof = profiles.filter(function (p) { return p.name === pick.value; })[0];
        paramsBox.innerHTML = "";
        params = paramInputs(prof.params, {});
        if ((prof.params || []).length) paramsBox.appendChild(el("p", "muted", t("values")));
        paramsBox.appendChild(params.node);
      }
      pick.addEventListener("change", load);
      box.appendChild(row(field(t("profile"), pick), field(t("mode"), mode), field(t("method"), method)));
      box.appendChild(paramsBox);
      box.appendChild(row(reboot.label, first.label, nosave.label, P.admin ? force.label : null));
      box.appendChild(row(ack.label, P.admin ? fresh_board.label : null));
      load();
      var go = btn(t("start"), "primary", function () {
        go.disabled = true;
        var body = {profile: pick.value, mode: mode.value, method: method.value, values: params.values()};
        if (reboot.box.checked) body.verify = "reboot";
        if (nosave.box.checked) body.save = false;
        if (force.box.checked) body.force = true;
        if (first.box.checked) body.reset_first = true;
        if (ack.box.checked) body.ack_unsaved = true;
        if (fresh_board.box.checked) body.new_board = true;
        var res = el("div");
        box.appendChild(res);
        api("POST", "/mappings/" + enc(P.mid) + "/bootenv/" + (mode.value === "factory" ? "factory" : "apply"), body)
          .then(function (r2) { started(res, r2, function () { showDefault(true); }); });
      });
      box.appendChild(row(go));
    });
  }
  function varForm() {
    var box = fresh(t("one_var"));
    var name = input("text", "", {placeholder: "bootdelay", autocapitalize: "none", spellcheck: "false"});
    var value = input("text", "");
    var force = check(t("force"));
    box.appendChild(el("p", "muted", t("var_hint")));
    var res = el("div");
    function run(method, body, suffix) {
      if (!name.value) return;
      res.innerHTML = "";
      api(method, "/mappings/" + enc(P.mid) + "/bootenv/vars/" + enc(name.value) + (suffix || ""), body)
        .then(function (r) { started(res, r); });
    }
    box.appendChild(row(field(t("name"), name), field(t("value"), value)));
    box.appendChild(row(btn(t("get"), "", function () { run("POST", {}, "/read"); }),
                        btn(t("set"), "primary", function () { run("PUT", {value: value.value, force: force.box.checked || undefined}); }),
                        btn(t("delete"), "danger", function () { run("DELETE", force.box.checked ? {force: true} : undefined); }),
                        P.admin ? force.label : null));
    box.appendChild(res);
  }
  function bulkForm() {
    var box = fresh(t("bulk_title"));
    Promise.all([api("GET", "/bootenv/profiles"), api("GET", "/bootenv/mappings")]).then(function (rs) {
      if (!rs[0].ok || !rs[1].ok) { box.appendChild(el("p", "err", why(rs[0].ok ? rs[1] : rs[0]))); return; }
      var profiles = rs[0].data.profiles.filter(function (p) { return !p.problem; });
      var src = select([["default", t("src_default")], ["profile", t("src_profile")]], "default");
      var pick = select(profiles.map(function (p) { return [p.name, p.name]; }), profiles.length ? profiles[0].name : "");
      var modes = [["merge", t("mode_merge")]];
      if (P.admin) modes.push(["exact", t("mode_exact")], ["factory", t("mode_factory")]);
      var mode = select(modes, "merge");
      box.appendChild(row(field(t("source"), src), field(t("profile"), pick), field(t("mode"), mode)));
      var list = el("div", "be-maps");
      var boxes = {};
      rs[1].data.mappings.forEach(function (m) {
        var c = check(m.name + (m.default ? " (" + m.default + ")" : ""), m.id === P.mid);
        c.box.disabled = !m.supported;
        boxes[m.id] = c.box;
        list.appendChild(c.label);
      });
      box.appendChild(el("h4", "", t("mappings")));
      box.appendChild(list);
      var csv = input("textarea", "", {rows: "4", placeholder: "serial#,ipaddr\nA1234,192.168.1.53"});
      box.appendChild(field(t("csv"), csv));
      box.appendChild(el("p", "muted", t("csv_hint")));
      var res = el("div");
      var go = btn(t("start"), "primary", function () {
        var picked = Object.keys(boxes).filter(function (k) { return boxes[k].checked; });
        if (!picked.length && !csv.value.trim()) { res.textContent = t("pick_none"); return; }
        var body = {mode: mode.value};
        if (src.value === "default") body["default"] = true; else body.profile = pick.value;
        if (csv.value.trim()) { body.csv = csv.value; if (picked.length) body.mappings = picked; }
        else body.mappings = picked;
        go.disabled = true;
        res.innerHTML = "";
        api("POST", "/bootenv/apply-bulk", body).then(function (r) {
          if (!r.ok) { go.disabled = false; res.appendChild(el("p", "err", why(r))); return; }
          bulkView(res, r.data.bulk.id);
        });
      });
      box.appendChild(row(go));
      box.appendChild(res);
    });
  }
  function bulkView(box, bid) {
    var table = el("table", "grid");
    var stop = btn(t("stop_all"), "danger", function () { api("POST", "/bootenv/bulks/" + bid + "/stop"); });
    box.appendChild(row(el("h4", "", t("results")), stop));
    box.appendChild(table);
    function tick() {
      if (!document.body.contains(box)) return;
      api("GET", "/bootenv/bulks/" + bid).then(function (r) {
        if (!r.ok) return;
        table.innerHTML = "";
        var head = el("tr");
        [t("mapping"), t("state"), t("detail")].forEach(function (h) { head.appendChild(el("th", "", h)); });
        table.appendChild(head);
        r.data.jobs.forEach(function (j) {
          var tr = el("tr");
          tr.appendChild(el("td", "", j.mapping_name));
          tr.appendChild(el("td", "", t("state_" + j.state, j.state)));
          var res = j.result || {};
          tr.appendChild(el("td", "", res.detail || (j.progress && j.progress.phase ? t("ph_" + j.progress.phase, j.progress.phase) : "")));
          table.appendChild(tr);
        });
        stop.hidden = r.data.state !== "running";
        if (r.data.state === "running") setTimeout(tick, 1500);
      });
    }
    tick();
  }

  // ------------------------------------------------------------ the Bootloader page
  var G = null;
  function initPage(root) {
    G = {root: root, admin: root.getAttribute("data-admin") === "1"};
    G.msg = root.querySelector("[data-be-msg]");
    root.querySelector("[data-be-new]") && root.querySelector("[data-be-new]").addEventListener("click", function () { editor(null); });
    loadProfiles();
    loadSnapshots();
    loadDefaults();
    loadSettings();
    loadJobs();
  }
  // a kept power-on request: what failed, when it is tried again; an admin sends it again
  // or cancels it (after checking the board's power)
  function powerLine(pw, mid, admin, done) {
    var box = el("div", "be-power");
    var name = pw.mapping_name || mid;
    if (pw.state === "in_progress") {   // (a normal two-step reset: its job sends the on)
      box.appendChild(el("p", "muted", t("power_in_progress", "", name, when(pw.since))));
      return box;
    }
    var text = pw.state === "review" ? t("power_review", "", name, pw.review || "") :
      t("power_pending", "", name, pw.error || t("power_sending"), String(pw.tries || 0));
    if (pw.next_try && pw.state !== "review") text += " " + t("power_next", "", when(pw.next_try));
    if (pw.mapping_gone) text += " " + t("power_gone");
    box.appendChild(el("p", "err", text));
    if (pw.current_differs) box.appendChild(el("p", "muted", t("power_differs", "", pw.current_differs)));
    if (admin) {
      var res = el("span", "muted");
      var acts = [btn(t("power_retry"), "", function () { send({}); })];
      function send(body) {
        res.textContent = t("loading");
        api("POST", "/mappings/" + enc(mid) + "/bootenv/power-on", body).then(function (r) {
          res.textContent = !r.ok ? why(r) : (r.data.sent ? t("power_sent", "", r.data.status) : r.data.error);
          // (409 "changed": what is there now, so confirming again can succeed)
          var fresh = !r.ok && r.data && r.data.power_on_pending, k;
          if (fresh) {
            for (k in pw) if (Object.prototype.hasOwnProperty.call(pw, k)) delete pw[k];
            for (k in fresh) if (Object.prototype.hasOwnProperty.call(fresh, k)) pw[k] = fresh[k];
          }
          if (r.ok && done) done();
        });
      }
      if (pw.current_differs && pw.current_digest) {   // (admins: what they confirm)
        acts.push(btn(t("power_use_current"), "", function () {
          var was = pw.request_shown || {}, now = pw.current_shown || {};
          function line(x) {   // (the PDU and a fingerprint of the URL: never its path or query)
            return (x.method || "") + " " + (x.url || "?") + (x.url_mark ? " #" + x.url_mark : "") +
              (x.body ? "\n" + x.body : "");
          }
          if (!window.confirm(t("q_power_use_current", "", line(was), line(now)))) return;
          // (bound to what was shown: the server refuses when the record or profile changed)
          send({use_current: true, token: pw.token, expect: pw.current_digest});
        }));
      }
      acts.push(btn(t("power_cancel"), "danger", function () {
        if (!window.confirm(t("q_power_cancel"))) return;
        api("DELETE", "/mappings/" + enc(mid) + "/bootenv/power-on?token=" + enc(pw.token || "")).then(function (r) {
          res.textContent = r.ok ? "" : why(r);
          if (r.ok && done) done();
        });
      }));
      acts.push(res);
      box.appendChild(row.apply(null, acts));
    }
    return box;
  }
  // the webhook resets' queue per PDU (an admin's settings; operators see them)
  function loadSettings() {
    var box = section("settings");
    if (!box) return;
    api("GET", "/bootenv/settings").then(function (r) {
      box.innerHTML = "";
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      var q = r.data.reset_queue;
      var inflight = input("number", String(q.in_flight), {min: "1", max: "16", step: "1"});
      var gap = input("number", String(q.gap_s), {min: "0", max: "60", step: "0.1"});
      var waitMax = input("number", String(q.wait_max_s), {min: "5", max: "3600", step: "1"});
      [inflight, gap, waitMax].forEach(function (c) { c.disabled = !G.admin; });
      box.appendChild(el("p", "muted", t("queue_intro")));
      box.appendChild(row(field(t("queue_in_flight"), inflight), field(t("queue_gap"), gap),
                          field(t("queue_wait_max"), waitMax)));
      if (r.data.power_store_unreadable) {   // (an alarm: every job refused until an admin says so)
        box.appendChild(el("p", "err", t("power_unreadable", "", r.data.power_store_unreadable)));
        if (G.admin) box.appendChild(row(btn(t("power_ack"), "danger", function () {
          if (!window.confirm(t("q_power_ack"))) return;
          api("DELETE", "/bootenv/power-on/unreadable").then(function () { loadSettings(); });
        })));
      }
      var pending = r.data.power_on_pending || {};
      Object.keys(pending).forEach(function (mid) {
        box.appendChild(powerLine(pending[mid] || {}, mid, G.admin, loadSettings));
      });
      var res = el("p");
      if (G.admin) box.appendChild(row(btn(t("save"), "primary", function () {
        var body = {reset_queue: {in_flight: Number(inflight.value), gap_s: Number(gap.value),
                                  wait_max_s: Number(waitMax.value)}};
        api("PUT", "/bootenv/settings", body).then(function (r2) {
          res.className = r2.ok ? "" : "err";
          res.textContent = r2.ok ? t("saved") : why(r2);
        });
      })));
      box.appendChild(res);
    });
  }
  function say(text, bad) {
    if (!G || !G.msg) return;
    G.msg.textContent = text || "";
    G.msg.classList.toggle("err", !!bad);
  }
  function section(name) { return G.root.querySelector('[data-be="' + name + '"]'); }
  function loadProfiles() {
    var box = section("profiles");
    api("GET", "/bootenv/profiles").then(function (r) {
      box.innerHTML = "";
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      G.profiles = r.data.profiles;
      if (!G.profiles.length) { box.appendChild(el("p", "muted", t("none"))); return; }
      var table = el("table", "grid");
      G.profiles.forEach(function (p) {
        var tr = el("tr");
        var name = el("td", "mono", p.name);
        if (p.problem) name.appendChild(el("span", "err", " — " + p.problem));
        tr.appendChild(name);
        tr.appendChild(el("td", "", p.type + " · " + t("count_vars", "", Object.keys(p.vars || {}).length)
                          + (p.used_by && p.used_by.length ? " · " + t("used_by", "", (p.used_by_names || p.used_by).join(", ")) : "")));
        var acts = el("td", "be-acts");
        acts.appendChild(btn(G.admin ? t("edit") : t("view"), "", function () { editor(p); }));
        if (G.admin) acts.appendChild(btn(t("delete"), "danger", function () {
          if (!window.confirm(t("q_delete", "", p.name))) return;
          api("DELETE", "/bootenv/profiles/" + enc(p.name)).then(function (r2) {
            say(r2.ok ? t("deleted") : why(r2), !r2.ok);
            loadProfiles();
          });
        }));
        tr.appendChild(acts);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      box.appendChild(wrap);
    });
  }
  function varsToText(vars) {
    return Object.keys(vars || {}).map(function (k) { return k + "=" + vars[k]; }).join("\n");
  }
  function textToVars(text) {
    var out = {};
    text.split(/\r?\n/).forEach(function (line) {
      if (!line.trim() || line.charAt(0) === "#") return;
      var i = line.indexOf("=");
      if (i > 0) out[line.slice(0, i)] = line.slice(i + 1);
    });
    return out;
  }
  function editor(p) {
    var box = section("editor");
    box.hidden = false;
    box.innerHTML = "";
    var ro = !G.admin;
    box.appendChild(el("h3", "", p ? p.name : t("new")));
    var name = input("text", p ? p.name : "", {maxlength: "64", autocapitalize: "none", spellcheck: "false"});
    name.disabled = !!p || ro;
    var type = select([["uboot", "U-Boot"], ["custom", "custom"]], p ? p.type : "uboot");
    var desc = input("text", p ? p.description : "", {maxlength: "500"});
    var vars = input("textarea", p ? varsToText(p.vars) : "", {rows: "10", spellcheck: "false", "class": "mono"});
    var params = input("textarea", JSON.stringify(p ? p.params : [], null, 1), {rows: "3", spellcheck: "false", "class": "mono"});
    var options = input("textarea", JSON.stringify(p ? p.options : {}, null, 1), {rows: "8", spellcheck: "false", "class": "mono"});
    var custom = input("textarea", JSON.stringify(p && p.custom ? p.custom : {}, null, 1), {rows: "5", spellcheck: "false", "class": "mono"});
    [type, desc, vars, params, options, custom].forEach(function (c) { c.disabled = ro; });
    box.appendChild(row(field(t("name"), name), field(t("type"), type)));
    box.appendChild(field(t("description"), desc));
    box.appendChild(field(t("vars_text"), vars));
    box.appendChild(field(t("params_json"), params));
    box.appendChild(field(t("options_json"), options));
    box.appendChild(el("p", "muted", t("reset_hint")));
    var customField = field(t("custom_json"), custom);
    box.appendChild(customField);
    function shown() { customField.hidden = type.value !== "custom"; }
    type.addEventListener("change", shown);
    shown();
    var secrets = {};
    if (G.admin) {
      box.appendChild(el("h4", "", t("credentials")));
      ["stop_string", "login_password", "webhook_url", "webhook_off_url", "webhook_on_url",
       "webhook_header"].forEach(function (k) {
        var set = p && p.credentials && p.credentials[k];
        var i = input(k.indexOf("webhook_") === 0 ? "text" : "password", "",
                      {placeholder: set ? t("is_set") : "", autocomplete: "off"});
        secrets[k] = i;
        box.appendChild(field(t("cred_" + k), i));
      });
    }
    var clear = check(t("clear_secrets"));
    if (G.admin && p) box.appendChild(clear.label);
    var res = el("p", "");
    if (G.admin) box.appendChild(row(btn(t("save"), "primary", function () {
      var body;
      try {
        body = {type: type.value, description: desc.value, vars: textToVars(vars.value),
                params: JSON.parse(params.value || "[]"), options: JSON.parse(options.value || "{}")};
        if (type.value === "custom") body.custom = JSON.parse(custom.value || "{}");
      } catch (e) { res.textContent = t("bad_json"); res.className = "err"; return; }
      body.credentials = {};
      Object.keys(secrets).forEach(function (k) {
        body.credentials[k] = secrets[k].value !== "" ? secrets[k].value : (clear.box.checked ? "" : "********");
      });
      var req = p ? api("PUT", "/bootenv/profiles/" + enc(p.name), body)
                  : api("POST", "/bootenv/profiles", Object.assign({name: name.value}, body));
      req.then(function (r) {
        res.className = r.ok ? "" : "err";
        res.textContent = r.ok ? t("saved") + ((r.data.warnings || []).length ? " " + r.data.warnings.join("; ") : "") : why(r);
        if (r.ok) loadProfiles();
      });
    }), btn(t("close"), "", function () { box.hidden = true; box.innerHTML = ""; })));
    else box.appendChild(row(btn(t("close"), "", function () { box.hidden = true; box.innerHTML = ""; })));
    box.appendChild(res);
    box.scrollIntoView({block: "nearest"});
  }
  function loadSnapshots() {
    var box = section("snapshots");
    api("GET", "/bootenv/snapshots").then(function (r) {
      box.innerHTML = "";
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      var snaps = r.data.snapshots;
      if (!snaps.length) { box.appendChild(el("p", "muted", t("none"))); return; }
      var ticked = [];
      var out = el("div");
      var table = el("table", "grid");
      var head = el("tr");
      ["", t("taken"), t("mapping"), t("kind"), "serial#", ""].forEach(function (h) { head.appendChild(el("th", "", h)); });
      table.appendChild(head);
      snaps.slice(0, 200).forEach(function (s) {
        var tr = el("tr");
        var c = input("checkbox");
        c.addEventListener("change", function () {
          if (c.checked) ticked.push(s.id); else ticked = ticked.filter(function (x) { return x !== s.id; });
        });
        var td = el("td");
        td.appendChild(c);
        tr.appendChild(td);
        tr.appendChild(el("td", "", when(s.taken)));
        tr.appendChild(el("td", "", s.mapping_name));
        tr.appendChild(el("td", "", t("k_" + s.kind, s.kind) + " · " + t("count_vars", "", s.count)));
        tr.appendChild(el("td", "mono", (s.identity || {})["serial#"] || ""));
        var acts = el("td", "be-acts");
        acts.appendChild(btn(t("view"), "", function () {
          api("GET", "/bootenv/snapshots/" + s.id).then(function (r2) {
            out.innerHTML = "";
            if (!r2.ok) { out.appendChild(el("p", "err", why(r2))); return; }
            out.appendChild(el("h4", "", t("snapshot") + " " + s.id + " — " + s.mapping_name));
            out.appendChild(varsTable(r2.data.vars));
          });
        }));
        if (G.admin) {
          acts.appendChild(btn(t("save_as"), "", function () {
            var name = window.prompt(t("q_profile_name"), (s.mapping_name || "board") + "-" + s.id.slice(0, 4));
            if (!name) return;
            api("POST", "/bootenv/profiles", {name: name, from_snapshot: s.id}).then(function (r2) {
              say(r2.ok ? t("saved") : why(r2), !r2.ok);
              if (r2.ok) loadProfiles();
            });
          }));
          acts.appendChild(btn(t("delete"), "danger", function () {
            if (!window.confirm(t("q_delete", "", s.id))) return;
            api("DELETE", "/bootenv/snapshots/" + s.id).then(function () { loadSnapshots(); });
          }));
        }
        tr.appendChild(acts);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      box.appendChild(row(btn(t("compare"), "", function () {
        if (ticked.length !== 2) { out.textContent = t("compare_need"); return; }
        api("POST", "/bootenv/diff", {a: {snapshot: ticked[0]}, b: {snapshot: ticked[1]}}).then(function (r2) {
          out.innerHTML = "";
          if (!r2.ok) { out.appendChild(el("p", "err", why(r2))); return; }
          out.appendChild(el("h4", "", r2.data.a + " → " + r2.data.b));
          out.appendChild(r2.data.diff.length ? diffTable(r2.data.diff) : el("p", "", t("default_same")));
        });
      })));
      box.appendChild(wrap);
      box.appendChild(out);
    });
  }
  function loadDefaults() {
    var box = section("defaults");
    api("GET", "/bootenv/defaults").then(function (r) {
      box.innerHTML = "";
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      var table = el("table", "grid");
      var form = el("div", "be-form");
      r.data.mappings.forEach(function (m) {
        var tr = el("tr");
        tr.appendChild(el("td", "", m.name));
        var d = m.default;
        var cell = el("td", d ? "mono" : "muted", d ? d.profile + " · " + d.mode
                      + (d.values && Object.keys(d.values).length ? " · " + JSON.stringify(d.values) : "") : t("none"));
        if (m.problem) cell.appendChild(el("span", "err", " — " + m.problem));
        tr.appendChild(cell);
        var acts = el("td", "be-acts");
        if (r.data.may_edit) {
          acts.appendChild(btn(t("assign"), "", function () { defaultForm(form, m); }));
          if (d) acts.appendChild(btn(t("remove"), "danger", function () {
            api("DELETE", "/mappings/" + enc(m.mapping) + "/bootenv/default").then(function () { loadDefaults(); });
          }));
        }
        tr.appendChild(acts);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      box.appendChild(wrap);
      box.appendChild(form);
    });
  }
  function defaultForm(box, m) {
    box.innerHTML = "";
    var d = m.default || {};
    var profiles = (G.profiles || []).filter(function (p) { return !p.problem; });
    var pick = select(profiles.map(function (p) { return [p.name, p.name]; }), d.profile || (profiles[0] || {}).name);
    var mode = select([["merge", t("mode_merge")], ["exact", t("mode_exact")]], d.mode || "merge");
    var values = input("textarea", JSON.stringify(d.values || {}), {rows: "2", "class": "mono", spellcheck: "false"});
    var ram = input("text", d.ram_addr || "", {placeholder: "${loadaddr}"});
    var serial = input("text", (d.expect || {})["serial#"] || "");
    box.appendChild(el("h4", "", m.name));
    box.appendChild(row(field(t("profile"), pick), field(t("mode"), mode)));
    box.appendChild(field(t("values_json"), values));
    box.appendChild(row(field(t("ram_addr"), ram), field(t("expect_serial"), serial)));
    var res = el("p");
    box.appendChild(row(btn(t("save"), "primary", function () {
      var body;
      try { body = {profile: pick.value, mode: mode.value, values: JSON.parse(values.value || "{}")}; }
      catch (e) { res.textContent = t("bad_json"); res.className = "err"; return; }
      if (ram.value) body.ram_addr = ram.value;
      if (serial.value) body.expect = {"serial#": serial.value};
      api("PUT", "/mappings/" + enc(m.mapping) + "/bootenv/default", body).then(function (r) {
        res.className = r.ok ? "" : "err";
        res.textContent = r.ok ? t("saved") : why(r);
        if (r.ok) loadDefaults();
      });
    }), btn(t("close"), "", function () { box.innerHTML = ""; })));
    box.appendChild(res);
  }
  function loadJobs() {
    var box = section("jobs");
    api("GET", "/bootenv/jobs").then(function (r) {
      box.innerHTML = "";
      if (!r.ok) { box.appendChild(el("p", "err", why(r))); return; }
      var jobs = r.data.jobs.slice(0, 50);
      if (!jobs.length) { box.appendChild(el("p", "muted", t("none"))); return; }
      var table = el("table", "grid");
      jobs.forEach(function (j) {
        var tr = el("tr");
        tr.appendChild(el("td", "", when(j.started)));
        tr.appendChild(el("td", "", j.mapping_name));
        tr.appendChild(el("td", "", j.title));
        var res = j.result || {};
        tr.appendChild(el("td", j.state === "failed" ? "err" : "", t("state_" + j.state, j.state) + (res.detail ? " — " + res.detail : "")));
        var td = el("td");
        var a = el("a", "", t("transcript"));
        a.href = meta("ser2net-base") + "/api/bootenv/jobs/" + j.id + "/transcript";
        td.appendChild(a);
        tr.appendChild(td);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      box.appendChild(wrap);
      if (r.data.jobs.some(function (j) { return j.state === "running" || j.state === "queued"; })) setTimeout(loadJobs, 3000);
    });
  }

  // ------------------------------------------------------------ start
  function scan() {
    var opener = document.querySelector("[data-bootenv-open]");
    if (opener && !opener._be) {
      opener._be = true;
      opener.addEventListener("click", function () {
        var root = document.getElementById("console-cmds") || opener;
        openPane(root);
      });
    }
    if (P && !document.body.contains(P.pane)) P = null;
    var page = document.getElementById("bootenv-page");
    if (page && !page._be) { page._be = true; initPage(page); }
  }
  document.addEventListener("htmx:afterSettle", scan);
  if (document.readyState !== "loading") scan();
  else document.addEventListener("DOMContentLoaded", scan);
})();
