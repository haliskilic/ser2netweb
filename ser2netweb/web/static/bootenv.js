// ser2netweb: a board's bootloader environment (issue #201) in the pages.
//
// Three places use it: the console's bootloader pane (_console.html: read the board, compare
// with its default environment, return to it, apply a profile, one variable, several
// boards, the board's snapshots — compared with each other or with another board's — and
// its jobs; on a console that can't type, only what is stored), Settings → Bootloader
// profiles (settings.html, operators and admins: the profiles, applying one to several
// boards, the reset queue) and (3.8.0) the mapping form's Bootloader part (admins: the
// board's type, connection settings and default environment). Everything goes through
// /api/bootenv, /api/mappings/{mid}/bootenv and /api/mappings/{mid}/bootloader
// (routes/bootenv.py); the jobs run on the server. Server texts go into the page as text
// only (textContent).
(function () {
  "use strict";

  // (the page's texts: the first holder there is — the console's, Settings', the mapping
  // form's: the same texts — read once one is there)
  var texts = null;
  function t(key, fallback) {
    if (!texts) {
      var holder = document.querySelector("[data-bootenv-i18n]");
      if (holder) { try { texts = JSON.parse(holder.getAttribute("data-bootenv-i18n") || "{}") || {}; } catch (e) { texts = {}; } }
    }
    var s = texts ? texts[key] : undefined;
    if (s === undefined || s === null) s = fallback === undefined ? key : fallback;
    return words(Array.isArray(s) ? s[1] : s, arguments, 2);
  }
  // a text with a count `n` ({0}): its key holds [the form for 1, the form for other numbers]
  function tn(key, n) {
    t(key);   // (the texts are read)
    var forms = texts ? texts[key] : undefined;
    return words(Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : key, arguments, 1);
  }
  function words(s, values, from) {
    s = String(s);
    for (var i = from; i < values.length; i++) s = s.split("{" + (i - from) + "}").join(values[i]);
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
  // a button a script finds in any language (the screenshots: tools/dev)
  function named(b, name) {
    b.setAttribute("data-be-act", name);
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
  // a poll that got no good answer goes on, with growing pauses (a reverse proxy's 502, a
  // short network loss): what it says meanwhile, and the pause before the next one. Only a
  // 404 ends it (`gone`): the server does not know the job any more
  function gone(r) { return r.status === 404; }
  function retrying(r) { return (r.status && r.status < 500 ? why(r) + " " : "") + t("retrying"); }
  function pause(fails) { return Math.min(15000, 1000 * Math.pow(2, Math.min(fails, 4) - 1)); }

  // ------------------------------------------------------------ shared views
  // a difference: the board → what is wanted, or (`headA`, `headB`) two snapshots
  function diffTable(diff, headA, headB) {
    var table = el("table", "grid be-diff");
    var head = el("tr");
    [t("variable"), headA || t("board"), headB || t("wanted")].forEach(function (h) { head.appendChild(el("th", "", h)); });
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
      if (b.verify) facts.push(b.verify.ok ? t("res_verified") : tn("res_mismatch", b.verify.mismatch.length));
      if (b.reboot && b.reboot.ok) facts.push(t("res_reboot"));
    }
    if (b.op === "get") facts.push(b.value === null || b.value === undefined ? t("res_unset", "", b.name) : t("res_value", "", b.name, b.value));
    if (b.op === "pull" && b.vars) facts.push(tn("res_vars", Object.keys(b.vars).length));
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
      det.appendChild(el("summary", "", tn("count_vars", Object.keys(b.vars).length)));
      det.appendChild(varsTable(b.vars));
      box.appendChild(det);
    }
    return box;
  }
  // an action's refusal said in `note` (and no older one left there); `onOk` when it went through
  function refusedIn(note, call, onOk) {
    return call.then(function (r) {
      note.textContent = r.ok ? "" : why(r);
      note.hidden = r.ok;
      if (r.ok && onOk) onOk();
    });
  }
  // a job's status, polled until it ends; `onEnd(status)`
  function follow(box, jid, onEnd) {
    var line = el("p", "muted", t("loading")), last = "", fails = 0;
    var said = el("p", "err");
    said.hidden = true;
    var stop = btn(t("stop"), "danger", function () { refusedIn(said, api("POST", "/bootenv/jobs/" + jid + "/stop")); });
    var link = el("a", "", t("transcript"));
    link.href = meta("ser2net-base") + "/api/bootenv/jobs/" + jid + "/transcript";
    box.appendChild(row(line, stop, link));
    box.appendChild(said);
    var out = el("div");
    box.appendChild(out);
    function tick() {
      if (!document.body.contains(box)) return;
      api("GET", "/bootenv/jobs/" + jid + "?transcript=0").then(function (r) {
        if (!r.ok && gone(r)) { line.textContent = why(r); stop.hidden = true; return; }
        if (!r.ok) {
          line.textContent = (last ? last + " — " : "") + retrying(r);
          setTimeout(tick, pause(++fails));
          return;
        }
        fails = 0;
        var st = r.data, pr = st.progress || {};
        var running = st.state === "running" || st.state === "queued";
        var text = t("state_" + st.state, st.state);
        if (running && pr.phase) {
          text += " · " + t("phase", "", t("ph_" + pr.phase, pr.phase));
          if (pr.total) text += " (" + (pr.done || pr.bytes || 0) + "/" + pr.total + ")";
          // (a webhook reset waiting in the reset queue for its PDU)
          if (typeof pr.queue === "number" && pr.queue > 0) text += " · " + t("queue_pos", "", pr.queue);
        }
        line.textContent = last = text;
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
  // (the opener names the mapping; data-stored-only: a console that can't type — read-only,
  // a Modbus gateway, a serial↔serial bridge — where no job runs: its snapshots, comparisons
  // and jobs only)
  var P = null;
  function openPane(opener) {
    var pane = document.getElementById("bootenv-pane");
    if (!pane) return;
    var root = opener.getAttribute("data-mapping") !== null ? opener
             : (document.getElementById("console-cmds") || opener);
    P = {root: root, pane: pane, mid: root.getAttribute("data-mapping"),
         name: root.getAttribute("data-mapping-name"), admin: root.getAttribute("data-admin") === "1",
         stored: opener.getAttribute("data-stored-only") === "1"};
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
    if (P.stored) {   // (no job runs here: what is stored)
      pane.appendChild(el("p", "muted", t("stored_only")));
      pane.appendChild(row(btn(t("compare_default"), "", compareDefault),
                           named(btn(t("snapshots"), "", snapshotsView), "snapshots"),
                           named(btn(t("jobs"), "", jobsView), "jobs")));
    } else pane.appendChild(row(btn(t("pull"), "primary", pull), btn(t("compare_default"), "", compareDefault),
                         btn(t("to_default"), "", toDefault), btn(t("apply"), "", applyForm),
                         btn(t("one_var"), "", varForm),
                         btn(t("bulk"), "", function () {
                           bulkForm(view(t("bulk_title")), {admin: P.admin, mid: P.mid});
                         }),
                         named(btn(t("snapshots"), "", snapshotsView), "snapshots"),
                         named(btn(t("jobs"), "", jobsView), "jobs")));
    P.info = el("div", "be-info");
    P.body = el("div", "be-body");
    pane.appendChild(P.info);
    pane.appendChild(P.body);
    showDefault();
  }
  function showDefault(withDiff) {
    var mine = P;   // (another board's pane opened meanwhile: this answer is not its default)
    api("GET", "/mappings/" + enc(P.mid) + "/bootenv/default").then(function (r) {
      if (mine !== P) return;
      P.info.innerHTML = "";
      if (!r.ok) { P.info.appendChild(el("p", "err", why(r))); return; }
      var d = r.data;
      // (3.8.0: an entry with the profile "" keeps only the board's settings: no default)
      if (d.default && !d.default.profile) d.default = null;
      P.def = d.default;
      if (d.power_on_pending) {   // (a two-step reset's power-on request not answered; sent
        // again or cancelled from a pane where jobs run, or Settings → Bootloader profiles)
        P.info.appendChild(powerLine(d.power_on_pending, P.mid, P.admin && !P.stored, function () { showDefault(withDiff); }));
      }
      if (d.dirty) {
        var warn = el("p", "warn", t("dirty", "", d.dirty.detail || ""));
        P.info.appendChild(warn);
        if (P.admin) {
          var kept = el("span", "err");
          P.info.appendChild(row(btn(t("dirty_clear"), "", function () {
            refusedIn(kept, api("DELETE", "/mappings/" + enc(P.mid) + "/bootenv/dirty"), function () { showDefault(withDiff); });
          }), kept));
        }
      }
      if (!d.default) { P.info.appendChild(el("p", "muted", t("default_none"))); return; }
      P.info.appendChild(el("p", "", t("default_is", "", d.default.profile, d.default.mode)));
      // (this board's parameter values: the removed Bootloader page listed them)
      var vals = d.default.values || {};
      if (Object.keys(vals).length) P.info.appendChild(el("p", "mono muted", JSON.stringify(vals)));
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
  // a view of its own in the pane: what an answer that comes after another view was opened
  // (or the pane closed) would write goes nowhere (alive)
  function view(title) {
    var box = el("div");
    fresh(title).appendChild(box);
    return box;
  }
  function alive(box) { return document.body.contains(box); }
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
      var res = el("div");
      var go = btn(t("start"), "primary", function () {
        go.disabled = true;
        res.innerHTML = "";
        var body = {profile: pick.value, mode: mode.value, method: method.value, values: params.values()};
        if (reboot.box.checked) body.verify = "reboot";
        if (nosave.box.checked) body.save = false;
        if (force.box.checked) body.force = true;
        if (first.box.checked) body.reset_first = true;
        if (ack.box.checked) body.ack_unsaved = true;
        if (fresh_board.box.checked) body.new_board = true;
        api("POST", "/mappings/" + enc(P.mid) + "/bootenv/" + (mode.value === "factory" ? "factory" : "apply"), body)
          .then(function (r2) {
            if (!r2.ok) go.disabled = false;   // (put right, it can be started again)
            started(res, r2, function () { showDefault(true); });
          });
      });
      box.appendChild(row(go));
      box.appendChild(res);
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
  // one profile (or each board's default environment) on several mappings: in the pane
  // (ctx.mid ticked) and on a profile of Settings → Bootloader profiles (ctx.profile)
  function bulkForm(box, ctx) {
    Promise.all([api("GET", "/bootenv/profiles"), api("GET", "/bootenv/mappings")]).then(function (rs) {
      if (!alive(box)) return;
      if (!rs[0].ok || !rs[1].ok) { box.appendChild(el("p", "err", why(rs[0].ok ? rs[1] : rs[0]))); return; }
      var profiles = rs[0].data.profiles.filter(function (p) { return !p.problem; });
      var src = select([["default", t("src_default")], ["profile", t("src_profile")]],
                       ctx.profile ? "profile" : "default");
      var pick = select(profiles.map(function (p) { return [p.name, p.name]; }),
                        ctx.profile || (profiles.length ? profiles[0].name : ""));
      var modes = [["merge", t("mode_merge")]];
      if (ctx.admin) modes.push(["exact", t("mode_exact")], ["factory", t("mode_factory")]);
      var mode = select(modes, "merge");
      box.appendChild(row(field(t("source"), src), field(t("profile"), pick), field(t("mode"), mode)));
      var list = el("div", "be-maps");
      var boxes = {};
      bootMappings(rs[1].data.mappings).forEach(function (m) {
        var c = check(m.name + (m.default ? " (" + m.default + ")" : ""), m.id === ctx.mid);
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
  // the mappings that have a bootloader (3.8.0: GET /bootenv/mappings says each one's
  // type; one of type none shows no bootloader UI)
  function bootMappings(list) {
    return (list || []).filter(function (m) { return !(m.bootloader && m.bootloader.type === "none"); });
  }
  function bulkView(box, bid) {
    var table = el("table", "grid");
    var said = el("p", "err"), trouble = el("p", "warn"), fails = 0;
    said.hidden = trouble.hidden = true;
    var stop = btn(t("stop_all"), "danger", function () { refusedIn(said, api("POST", "/bootenv/bulks/" + bid + "/stop")); });
    box.appendChild(row(el("h4", "", t("results")), stop));
    box.appendChild(said);
    box.appendChild(trouble);
    box.appendChild(table);
    function tick() {
      if (!document.body.contains(box)) return;
      api("GET", "/bootenv/bulks/" + bid).then(function (r) {
        trouble.textContent = r.ok ? "" : gone(r) ? why(r) : retrying(r);
        trouble.hidden = r.ok;
        if (!r.ok) {
          if (gone(r)) stop.hidden = true; else setTimeout(tick, pause(++fails));
          return;
        }
        fails = 0;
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

  // this board's snapshots (what was read from it, the backups and the environments after
  // a write): view one; compare one with another of this board's or with another board's
  // latest or chosen one; an admin saves one as a profile or deletes it
  function snapshotsView() {
    var box = view(t("snapshots"));
    var mid = P.mid, name = P.name, admin = P.admin;
    Promise.all([api("GET", "/bootenv/snapshots?mapping=" + enc(mid)), api("GET", "/bootenv/mappings")]).then(function (rs) {
      if (!alive(box)) return;
      if (!rs[0].ok) { box.appendChild(el("p", "err", why(rs[0]))); return; }
      var snaps = rs[0].data.snapshots;
      if (!snaps.length) { box.appendChild(el("p", "muted", t("default_nosnap"))); return; }
      var out = el("div");
      var table = el("table", "grid");
      var head = el("tr");
      [t("taken"), t("kind"), "serial#", ""].forEach(function (h) { head.appendChild(el("th", "", h)); });
      table.appendChild(head);
      snaps.slice(0, 200).forEach(function (s) {
        var tr = el("tr");
        tr.appendChild(el("td", "", when(s.taken)));
        tr.appendChild(el("td", "", t("k_" + s.kind, s.kind) + " · " + tn("count_vars", s.count)));
        tr.appendChild(el("td", "mono", (s.identity || {})["serial#"] || ""));
        var acts = el("td", "be-acts");
        acts.appendChild(btn(t("view"), "", function () {
          api("GET", "/bootenv/snapshots/" + enc(s.id)).then(function (r2) {
            out.innerHTML = "";
            if (!r2.ok) { out.appendChild(el("p", "err", why(r2))); return; }
            out.appendChild(el("h4", "", t("snapshot") + " " + s.id + " — " + when(s.taken)));
            out.appendChild(varsTable(r2.data.vars));
          });
        }));
        if (admin) {
          acts.appendChild(btn(t("save_as"), "", function () {
            var pname = window.prompt(t("q_profile_name"), (name || "board") + "-" + s.id.slice(0, 4));
            if (!pname) return;
            api("POST", "/bootenv/profiles", {name: pname, from_snapshot: s.id}).then(function (r2) {
              out.innerHTML = "";
              out.appendChild(el("p", r2.ok ? "" : "err", r2.ok ? t("saved_profile", "", pname) : why(r2)));
            });
          }));
          acts.appendChild(btn(t("delete"), "danger", function () {
            if (!window.confirm(t("q_delete", "", s.id))) return;
            api("DELETE", "/bootenv/snapshots/" + enc(s.id)).then(function (r2) {
              if (!r2.ok) { out.innerHTML = ""; out.appendChild(el("p", "err", why(r2))); return; }
              if (P && alive(box)) snapshotsView();
            });
          }));
        }
        tr.appendChild(acts);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      box.appendChild(wrap);
      var maps = rs[1].ok ? rs[1].data.mappings : [];
      var others = bootMappings(maps).filter(function (m) { return m.id !== mid; });
      var me = maps.filter(function (m) { return m.id === mid; })[0];
      var def = me && me["default"] ? {profile: me["default"], mode: me.default_mode} : null;
      box.appendChild(compareForm(name, mid, snaps, others, def, out));
      box.appendChild(out);
    });
  }
  function snapLabel(s) { return when(s.taken) + " · " + t("k_" + s.kind, s.kind); }
  // does `name` match one of the patterns (as the server's fnmatch: *, ?, [...], [!...])
  function matches(name, patterns) {
    return (patterns || []).some(function (p) {
      var re = "^" + String(p).replace(/[.+^${}()|\\]/g, "\\$&").replace(/\*/g, ".*")
        .replace(/\?/g, ".").replace(/\[!/g, "[^") + "$";
      try { return new RegExp(re).test(name); } catch (e) { return false; }
    });
  }
  // a snapshot of this board (a) with another of this board's, another board's or (`def`:
  // the mapping has one) its default environment (b)
  function compareForm(name, mid, snaps, others, def, out) {
    var form = el("div", "be-compare");
    form.appendChild(el("h4", "", t("compare")));
    var mine = snaps.slice(0, 200).map(function (s) { return [s.id, snapLabel(s)]; });
    var a = select(mine, mine[0][0]);
    var kinds = [];
    if (mine.length > 1) kinds.push(["this", t("cmp_this")]);
    if (others.length) kinds.push(["other", t("cmp_other")]);
    if (def) kinds.push(["default", t("cmp_default")]);
    if (!kinds.length) { form.appendChild(el("p", "muted", t("cmp_nothing"))); return form; }
    var kind = select(kinds, kinds[0][0]);
    var b = select(mine, mine.length > 1 ? mine[1][0] : mine[0][0]);
    var board = select(others.map(function (m) { return [m.id, m.name]; }), others.length ? others[0].id : "");
    var theirs = select([["", t("latest")]], "");
    var bField = field(t("snapshot"), b), boardField = field(t("board"), board), theirsField = field(t("snapshot"), theirs);
    var theirSnaps = {}, asked = 0;
    function loadTheirs() {
      var want = board.value, mine = ++asked;   // (only the last answer counts)
      theirs.innerHTML = "";
      theirSnaps = {};
      var latest = el("option", "", t("latest"));
      latest.value = "";
      theirs.appendChild(latest);
      if (!want) return;
      api("GET", "/bootenv/snapshots?mapping=" + enc(want)).then(function (r) {
        if (!r.ok || mine !== asked) return;
        r.data.snapshots.slice(0, 200).forEach(function (s) {
          theirSnaps[s.id] = s;
          var o = el("option", "", snapLabel(s));
          o.value = s.id;
          theirs.appendChild(o);
        });
      });
    }
    function shown() {
      bField.hidden = kind.value !== "this";
      boardField.hidden = theirsField.hidden = kind.value !== "other";
    }
    kind.addEventListener("change", shown);
    board.addEventListener("change", loadTheirs);
    form.appendChild(row(field(t("cmp_this_board"), a), field(t("cmp_with"), kind), bField, boardField, theirsField));
    shown();
    if (others.length) loadTheirs();
    form.appendChild(row(named(btn(t("compare_go"), "", function () {
      var byId = {};
      snaps.forEach(function (s) { byId[s.id] = s; });
      var sideB, labelB;
      var labelA = name + " · " + snapLabel(byId[a.value] || {});
      if (kind.value === "default") { compareDefaultWith(a.value, labelA); return; }
      if (kind.value === "this") {
        sideB = {snapshot: b.value};
        labelB = snapLabel(byId[b.value] || {});
      } else {
        var other = others.filter(function (m) { return m.id === board.value; })[0];
        if (!other) return;
        sideB = theirs.value ? {snapshot: theirs.value} : {latest: other.id};
        labelB = other.name + " · " + (theirs.value && theirSnaps[theirs.value] ? snapLabel(theirSnaps[theirs.value]) : t("latest"));
      }
      if (kind.value === "this") labelB = name + " · " + labelB;
      api("POST", "/bootenv/diff", {a: {snapshot: a.value}, b: sideB}).then(function (r) {
        showDiff(r, labelA, labelB);
      });
    }), "compare")));
    // a chosen snapshot with the default environment, as "Compare with the default" does
    // the latest one: in merge mode only the default's variables count, and the profile's
    // protected ones never do (they are written back in every mode)
    function compareDefaultWith(sid, labelA) {
      var labelB = t("cmp_default_head", "", def.profile);
      api("GET", "/bootenv/profiles/" + enc(def.profile)).then(function (r) {
        if (!r.ok) { out.innerHTML = ""; out.appendChild(el("p", "err", why(r))); return; }
        var keep = (r.data.options || {}).protected || [];
        api("POST", "/bootenv/diff", {a: {snapshot: sid}, b: {"default": mid},
                                       only_b: def.mode !== "exact"}).then(function (r2) {
          if (r2.ok) r2.data.diff = r2.data.diff.filter(function (d) { return !matches(d.name, keep); });
          showDiff(r2, labelA, labelB);
        });
      });
    }
    function showDiff(r, labelA, labelB) {
      out.innerHTML = "";
      if (!r.ok) { out.appendChild(el("p", "err", why(r))); return; }
      out.appendChild(el("h4", "", labelA + " → " + labelB));
      out.appendChild(r.data.diff.length ? diffTable(r.data.diff, labelA, labelB) : el("p", "", t("no_diff")));
    }
    return form;
  }
  // this board's jobs (or every board's): their state, the transcript, a running one
  // stopped, one's details
  function jobsView() {
    var box = view(t("jobs"));
    var mid = P.mid;
    var scope = select([["one", t("this_board")], ["all", t("all_boards")]], "one");
    var list = el("div"), details = el("div"), said = el("p", "err"), trouble = el("p", "warn");
    said.hidden = trouble.hidden = true;
    box.appendChild(row(field(t("show"), scope)));
    box.appendChild(said);
    box.appendChild(trouble);
    box.appendChild(list);
    box.appendChild(details);
    var timer = null, fails = 0, drawn = "";
    function load() {
      clearTimeout(timer);
      if (!alive(box)) return;
      var all = scope.value === "all";
      api("GET", "/bootenv/jobs" + (all ? "" : "?mapping=" + enc(mid))).then(function (r) {
        if (!alive(box) || all !== (scope.value === "all")) return;
        trouble.textContent = r.ok ? "" : retrying(r);
        trouble.hidden = r.ok;
        if (!r.ok) { timer = setTimeout(load, pause(++fails)); return; }
        fails = 0;
        // (drawn again when a job changed, and not under a pressed pointer or a selection
        // (app.js busyIn): the next poll draws it; the focus stays on a job's control)
        var jobs = r.data.jobs.slice(0, 50), key = JSON.stringify([all, jobs]);
        var held = key !== drawn && typeof busyIn === "function" && busyIn(list);
        if (key !== drawn && !held) {
          var had = document.activeElement, id = had && had.id && list.contains(had) ? had.id : "";
          drawn = key;
          draw(jobs, all);
          var again = id ? document.getElementById(id) : null;
          if (again && list.contains(again)) again.focus({preventScroll: true});
        }
        if (held || r.data.jobs.some(function (j) { return j.state === "running" || j.state === "queued"; })) timer = setTimeout(load, 3000);
      });
    }
    function draw(jobs, all) {
      list.innerHTML = "";
      if (!jobs.length) { list.appendChild(el("p", "muted", t("none"))); return; }
      var table = el("table", "grid");
      jobs.forEach(function (j) {
        var tr = el("tr"), jid = "be-job-" + j.id;
        var running = j.state === "running" || j.state === "queued";
        tr.appendChild(el("td", "", when(j.started)));
        if (all) tr.appendChild(el("td", "", j.mapping_name || j.mapping || ""));
        tr.appendChild(el("td", "", j.title));
        var res = j.result || {};
        tr.appendChild(el("td", j.state === "failed" ? "err" : "", t("state_" + j.state, j.state) + (res.detail ? " — " + res.detail : "")));
        var acts = el("td", "be-acts");
        var more = btn(t("details"), "", function () {
          details.innerHTML = "";
          details.appendChild(el("h4", "", (j.mapping_name || "") + " — " + j.title));
          var inner = el("div");
          details.appendChild(inner);
          follow(inner, j.id, load);
        });
        more.id = jid + "-details";
        acts.appendChild(more);
        var a = el("a", "", t("transcript"));
        a.href = meta("ser2net-base") + "/api/bootenv/jobs/" + enc(j.id) + "/transcript";
        a.id = jid + "-transcript";
        acts.appendChild(a);
        if (running) {
          var stop = btn(t("stop"), "danger", function () {
            refusedIn(said, api("POST", "/bootenv/jobs/" + enc(j.id) + "/stop")).then(load);
          });
          stop.id = jid + "-stop";
          acts.appendChild(stop);
        }
        tr.appendChild(acts);
        table.appendChild(tr);
      });
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      list.appendChild(wrap);
    }
    scope.addEventListener("change", load);
    load();
  }

  // ------------------------------------------------------------ Settings → Bootloader profiles
  // (operators read, admins edit: data-admin; viewers never get the section)
  var G = null;
  function initSettings(root) {
    G = {root: root, admin: root.getAttribute("data-admin") === "1"};
    G.msg = root.querySelector("[data-be-msg]");
    var add = root.querySelector("[data-be-new]");
    if (add) add.addEventListener("click", function () { editor(null); });
    loadProfiles();
    loadSettings();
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
        var refused = el("span", "err");
        if (G.admin) box.appendChild(row(btn(t("power_ack"), "danger", function () {
          if (!window.confirm(t("q_power_ack"))) return;
          refusedIn(refused, api("DELETE", "/bootenv/power-on/unreadable"), loadSettings);
        }), refused));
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
        tr.appendChild(el("td", "", typeName(p.type) + " · " + tn("count_vars", Object.keys(p.vars || {}).length)
                          + (p.used_by && p.used_by.length ? " · " + t("used_by", "", (p.used_by_names || p.used_by).join(", ")) : "")));
        var acts = el("td", "be-acts");
        acts.appendChild(btn(G.admin ? t("edit") : t("view"), "", function () { editor(p); }));
        // (apply it to several boards: operators in merge mode, admins in every mode)
        if (!p.problem) acts.appendChild(btn(t("bulk"), "", function () { bulkPanel(p); }));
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
  function closer(box) {
    return btn(t("close"), "", function () { box.hidden = true; box.innerHTML = ""; });
  }
  // "Apply to several boards" on a profile: the console pane's form with the profile chosen
  function bulkPanel(p) {
    var box = section("bulk");
    box.hidden = false;
    box.innerHTML = "";
    box.appendChild(el("h3", "", t("bulk_title") + ": " + p.name));
    var inner = el("div");
    box.appendChild(inner);
    bulkForm(inner, {admin: G.admin, profile: p.name});
    box.appendChild(row(closer(box)));
    box.scrollIntoView({block: "nearest"});
  }
  function varsToText(vars) {
    return Object.keys(vars || {}).map(function (k) { return k + "=" + vars[k]; }).join("\n");
  }
  // a line that is no name=value goes into `bad` (but empty lines, # comments and the line
  // printenv ends with)
  function textToVars(text, bad) {
    var out = {};
    text.split(/\r?\n/).forEach(function (line) {
      if (!line.trim() || line.charAt(0) === "#" || /^Environment size: /.test(line)) return;
      var i = line.indexOf("=");
      if (i > 0) out[line.slice(0, i)] = line.slice(i + 1);
      else bad.push(line);
    });
    return out;
  }
  function typeName(type) { return type === "uboot" ? "U-Boot" : type === "custom" ? t("type_custom", "custom") : type; }
  // a profile's own options (how it is written); the board's connection settings (prompt,
  // pacing, autoboot, reset, Linux login, a custom dialect, secrets) are the mapping's since
  // 3.8.0 (mapping → Edit → Bootloader): a profile from 3.7 keeps its own in config.json,
  // unused (legacy_board), and an edit here sends them back as they are
  var PROFILE_OPTIONS = ["method", "ram_addr", "protected", "volatile", "save", "reboot_verify"];
  function pick(obj, keys, keep) {
    var out = {};
    Object.keys(obj || {}).forEach(function (k) { if ((keys.indexOf(k) >= 0) === keep) out[k] = obj[k]; });
    return out;
  }
  function editor(p) {
    var box = section("editor");
    box.hidden = false;
    box.innerHTML = "";
    var ro = !G.admin;
    box.appendChild(el("h3", "", p ? p.name : t("new")));
    if (p && p.legacy_board) box.appendChild(el("p", "warn", t("legacy_board")));
    var name = input("text", p ? p.name : "", {maxlength: "64", autocapitalize: "none", spellcheck: "false"});
    name.disabled = !!p || ro;
    var type = select([["uboot", typeName("uboot")], ["custom", typeName("custom")]], p ? p.type : "uboot");
    var desc = input("text", p ? p.description : "", {maxlength: "500"});
    var vars = input("textarea", p ? varsToText(p.vars) : "", {rows: "10", spellcheck: "false", "class": "mono"});
    var params = input("textarea", JSON.stringify(p ? p.params : [], null, 1), {rows: "3", spellcheck: "false", "class": "mono"});
    var options = input("textarea", JSON.stringify(p ? pick(p.options, PROFILE_OPTIONS, true) : {}, null, 1),
                        {rows: "6", spellcheck: "false", "class": "mono"});
    [type, desc, vars, params, options].forEach(function (c) { c.disabled = ro; });
    box.appendChild(row(field(t("name"), name), field(t("type"), type)));
    box.appendChild(field(t("description"), desc));
    box.appendChild(field(t("vars_text"), vars));
    box.appendChild(field(t("params_json"), params));
    box.appendChild(field(t("options_json"), options));
    var res = el("p", "");
    if (G.admin) box.appendChild(row(btn(t("save"), "primary", function () {
      var body, bad = [], given = textToVars(vars.value, bad);
      if (bad.length) {
        res.className = "err";
        res.textContent = t("vars_bad", "", bad.slice(0, 5).join(" · ") + (bad.length > 5 ? " …" : ""));
        return;
      }
      try {
        body = {type: type.value, description: desc.value, vars: given,
                params: JSON.parse(params.value || "[]"),
                // (what a 3.7 profile carries for the board goes back unchanged)
                options: Object.assign(pick(p && p.options, PROFILE_OPTIONS, false),
                                        JSON.parse(options.value || "{}"))};
      } catch (e) { res.textContent = t("bad_json"); res.className = "err"; return; }
      if (p && p.custom && type.value === "custom") body.custom = p.custom;
      var req = p ? api("PUT", "/bootenv/profiles/" + enc(p.name), body)
                  : api("POST", "/bootenv/profiles", Object.assign({name: name.value}, body));
      req.then(function (r) {
        res.className = r.ok ? "" : "err";
        res.textContent = r.ok ? t("saved") + ((r.data.warnings || []).length ? " " + r.data.warnings.join("; ") : "") : why(r);
        if (r.ok) loadProfiles();
      });
    }), closer(box)));
    else box.appendChild(row(closer(box)));
    box.appendChild(res);
    box.scrollIntoView({block: "nearest"});
  }

  // ------------------------------------------------------------ the mapping form's Bootloader part
  // (3.8.0, #251; admins, _mapping_form.html) The board's type, its connection settings and
  // its default environment, built from the fieldset's data-bootloader (routes/bootenv.py
  // form_view: a secret only as "set") into F.state, which each field keeps up to date.
  // The fields have no name: the mapping's own save never posts them. When the mapping is
  // saved (its form's answer: htmx:beforeSwap, X-Mapping-Id names a new one), what changed
  // is saved: PUT /mappings/{id}/bootloader first, then PUT or DELETE .../bootenv/default.
  // A refusal is said in the feedback area, and the form opens again on the mapping (saved
  // by then) with what was typed and the reason at its field (`kept`); a form the server
  // shows again (400: the mapping was not saved) keeps what was typed here too.
  var REDACTED = "********";
  var SECRETS = ["stop_string", "login_password", "webhook_url", "webhook_off_url",
                 "webhook_on_url", "webhook_header"];
  var kept = null;   // {key: the mapping's id ("" new), state, error: {path, text} | null}

  function clone(x) { return x === undefined ? undefined : JSON.parse(JSON.stringify(x)); }
  // JSON with sorted keys, without what is undefined (did a part change?)
  function stable(x) {
    if (Array.isArray(x)) return "[" + x.map(stable).join(",") + "]";
    if (x && typeof x === "object") {
      return "{" + Object.keys(x).sort().filter(function (k) { return x[k] !== undefined; })
        .map(function (k) { return JSON.stringify(k) + ":" + stable(x[k]); }).join(",") + "}";
    }
    return JSON.stringify(x === undefined ? null : x);
  }
  function given(o) {   // what is filled in, by name
    var out = {};
    Object.keys(o || {}).sort().forEach(function (k) {
      if (o[k] !== undefined && o[k] !== null && String(o[k]).trim() !== "") out[k] = String(o[k]).trim();
    });
    return out;
  }
  function formState(data) {
    var b = data.board || {}, d = data["default"], creds = {};
    SECRETS.forEach(function (k) { creds[k] = {set: !!(b.credentials || {})[k], value: "", clear: false}; });
    var o = clone(b.options || {});
    ["autoboot", "reset", "linux"].forEach(function (k) { if (!o[k] || typeof o[k] !== "object") o[k] = {}; });
    return {type: b.type === "uboot" || b.type === "custom" ? b.type : "none", options: o,
            custom: clone(b.custom && typeof b.custom === "object" ? b.custom : {}), creds: creds,
            def: {profile: (d && d.profile) || "", mode: (d && d.mode) || "merge",
                  values: clone((d && d.values) || {}), ram_addr: (d && d.ram_addr) || "",
                  expect: clone((d && d.expect) || {})}};
  }
  // what was typed (`keep`, a form shown again) on what is stored now (`now`): a secret
  // stays "set" as it is stored now
  function keptOn(keep, now) {
    var s = clone(keep);
    SECRETS.forEach(function (k) {
      var c = s.creds[k] || {value: "", clear: false};
      s.creds[k] = {set: now.creds[k].set, value: c.value || "", clear: !!c.clear && now.creds[k].set};
    });
    return s;
  }
  function boardBody(s) {
    var creds = {};
    SECRETS.forEach(function (k) {
      var c = s.creds[k];
      creds[k] = c.value !== "" ? c.value : (c.clear && c.set ? "" : REDACTED);
    });
    return {type: s.type, options: s.options, custom: s.custom, credentials: creds};
  }
  function defaultBody(s) {
    var d = s.def;
    if (!d.profile) return null;
    var out = {profile: d.profile, mode: d.mode || "merge", values: given(d.values)};
    if (String(d.ram_addr || "").trim()) out.ram_addr = String(d.ram_addr).trim();
    var expect = given(d.expect);
    if (Object.keys(expect).length) out.expect = expect;
    return out;
  }

  // the fields: each keeps obj[key] up to date and is known by its path (a refusal's;
  // data-be-path: a script finds it in any language)
  function known(F, path, control) {
    F.paths[path] = control;
    control.setAttribute("data-be-path", path);
    return control;
  }
  function labelled(text, control) {
    var l = el("label", "", text);
    l.appendChild(control);
    return l;
  }
  function grid(cols) {
    var g = el("div", "grid" + cols);
    for (var i = 1; i < arguments.length; i++) if (arguments[i]) g.appendChild(arguments[i]);
    return g;
  }
  function shown(v) { return v === undefined || v === null ? "" : String(v); }
  function textField(F, path, obj, key, attrs) {
    var i = input("text", shown(obj[key]), Object.assign({autocomplete: "off", autocapitalize: "none",
                                                          spellcheck: "false"}, attrs || {}));
    i.addEventListener("input", function () { obj[key] = i.value; });
    return known(F, path, i);
  }
  function numberField(F, path, obj, key) {
    var i = input("number", shown(obj[key]), {step: "any"});
    i.addEventListener("input", function () {
      var v = i.value.trim();
      if (v === "") delete obj[key];   // (the built-in one)
      else obj[key] = isFinite(Number(v)) ? Number(v) : v;
    });
    return known(F, path, i);
  }
  function selectField(F, path, obj, key, options, then) {
    var s = select(options, shown(obj[key]));
    s.addEventListener("change", function () { obj[key] = s.value; if (then) then(); });
    return known(F, path, s);
  }
  function checkField(F, path, obj, key, text) {
    var c = input("checkbox");
    c.checked = !!obj[key];
    c.addEventListener("change", function () { obj[key] = c.checked; });
    var l = el("label", "chk chk-pad");
    l.appendChild(known(F, path, c));
    l.appendChild(document.createTextNode(" " + text));
    return l;
  }
  // a secret: never shown; whether one is stored, a new one typed, or the stored one removed
  function secretField(F, key, type) {
    var c = F.state.creds[key];
    var i = input(type || "text", c.value, {autocomplete: type === "password" ? "new-password" : "off",
                                            autocapitalize: "none", spellcheck: "false",
                                            placeholder: c.set ? t("bf_unchanged") : ""});
    if (type === "password") { i.setAttribute("data-1p-ignore", ""); i.setAttribute("data-lpignore", "true"); }
    i.addEventListener("input", function () { c.value = i.value; });
    known(F, "board.credentials." + key, i);
    var l = el("label", "", t("cred_" + key) + " ");
    l.appendChild(el("span", c.set ? "tag tag-ok" : "tag", c.set ? t("bf_set") : t("bf_not_set")));
    l.setAttribute("data-be-secret", key);
    l.appendChild(i);   // (a stored one: its placeholder says a blank field keeps it)
    var wrap = el("div", "be-secret");
    wrap.appendChild(l);
    if (c.set) {
      var x = input("checkbox");
      x.checked = c.clear;
      x.addEventListener("change", function () { c.clear = x.checked; });
      x.setAttribute("data-be-clear", key);
      var xl = el("label", "chk");
      xl.appendChild(x);
      xl.appendChild(document.createTextNode(" " + t("bf_remove")));
      wrap.appendChild(xl);
    }
    return wrap;
  }
  function group(title, hint) {
    var g = el("div", "be-group");
    var h = el("p", "be-group-title", title);
    if (hint) { h.appendChild(document.createTextNode(" ")); h.appendChild(el("span", "muted", "(" + hint + ")")); }
    g.appendChild(h);
    return g;
  }
  function folded(title, open) {
    var d = el("details", "be-group");
    if (open) d.open = true;
    d.appendChild(el("summary", "", title));
    return d;
  }
  function profileNamed(F, name) {
    return F.profiles.filter(function (p) { return p.name === name; })[0] || null;
  }

  function initForm(box) {
    var data;
    try { data = JSON.parse(box.getAttribute("data-bootloader") || "{}") || {}; } catch (e) { data = {}; }
    var F = {box: box, data: data, key: data.mapping || "", profiles: data.profiles || [],
             choices: data.choices || {}, initial: formState(data), paths: {}, error: null,
             rev: data.rev || ""};
    for (var n = box.parentNode; n; n = n.parentNode) {
      if (n.tagName === "FORM") { F.form = n; break; }
    }
    // (a form the server shows again after a refused save: its mapping is not saved)
    F.reshown = !F.form || F.form.getAttribute("data-dirty") === "1";
    F.fields = F.form ? postedFields(F.form) : "";
    F.state = formState(data);
    if (kept && kept.key === F.key) {   // (what was typed is not saved: the form's guard asks)
      F.state = keptOn(kept.state, F.initial);
      F.error = kept.error;
      if (F.form) F.form.setAttribute("data-dirty", "1");
    }
    kept = null;
    box._beForm = F;
    F.msg = box.querySelector("[data-be-form-msg]");
    F.body = box.querySelector("[data-be-form-body]");
    var type = known(F, "board.type", box.querySelector("[data-be-type]"));
    type.value = F.state.type;
    type.addEventListener("change", function () { typeChanged(F, type.value); });
    buildForm(F);
    showFields(F);
    if (F.error) formError(F, F.error);
  }
  function buildForm(F) {
    var s = F.state, o = s.options, d = s.def, body = F.body, ch = F.choices;
    body.innerHTML = "";
    if (F.data.problem) body.appendChild(el("p", "warn-text mb-sm", t("bf_problem", "", F.data.problem)));
    body.appendChild(el("p", "muted mb-sm", t("bf_jobs_note")));

    // the default environment: a profile (of the board's type), its values, the identity
    var dg = group(t("bf_default"), t("bf_default_hint"));
    var prof = known(F, "default.profile", el("select"));
    // the profiles of the board's type that can be used; one that can't be read is listed,
    // not offered; the one assigned also when it can't be used here (it is said why)
    F.fillProfiles = function () {
      prof.innerHTML = "";
      var opts = [["", t("bf_profile_none"), false]];
      F.profiles.forEach(function (p) {
        var why = unusable(F, p.name);
        if (p.name === d.profile) opts.push([p.name, why ? t("bf_profile_unusable", "", p.name, why) : p.name, false]);
        else if (!why) opts.push([p.name, p.name, false]);
        else if (p.problem) opts.push([p.name, t("bf_profile_unusable", "", p.name, why), true]);
      });
      if (d.profile && !profileNamed(F, d.profile)) {
        opts.push([d.profile, t("bf_profile_unusable", "", d.profile, unusable(F, d.profile)), false]);
      }
      opts.forEach(function (o2) {
        var op = el("option", "", o2[1]);
        op.value = o2[0];
        op.disabled = o2[2];
        if (o2[0] === d.profile) op.selected = true;
        prof.appendChild(op);
      });
      prof.value = d.profile;
    };
    var params = known(F, "default.values", el("div", "be-params"));
    function fillParams() {
      params.innerHTML = "";
      var p = profileNamed(F, d.profile), names = {};
      // (an empty RAM address: the profile's)
      if (F.paths["default.ram_addr"]) F.paths["default.ram_addr"].setAttribute("placeholder", (p && p.ram_addr) || "${loadaddr}");
      if (!p) return;
      (Array.isArray(p.params) ? p.params : []).forEach(function (x) {
        if (!x || typeof x.name !== "string" || !x.name) return;
        names[x.name] = true;
        var hint = x["default"] ? t("bf_param_default", "", x["default"]) : "";
        var path = "default.values." + x.name, ctl;
        if (x.kind === "choice") {
          ctl = selectField(F, path, d.values, x.name, [["", hint || "—"]].concat(
            (x.choices || []).map(function (c) { return [c, c]; })));
        } else ctl = textField(F, path, d.values, x.name, {placeholder: hint});
        params.appendChild(labelled((x.label || x.name) + " ({" + x.name + "})", ctl));
      });
      Object.keys(d.values).forEach(function (k) { if (!names[k]) delete d.values[k]; });
    }
    prof.addEventListener("change", function () {
      d.profile = prof.value;
      F.cleared = "";
      fillParams();
      showFields(F);
    });
    F.fillParams = fillParams;
    var modes = (ch.mode || ["merge", "exact"]).map(function (m) { return [m, t("mode_" + m, m)]; });
    F.defDetail = el("div");
    F.defDetail.appendChild(params);
    F.defDetail.appendChild(grid(3,
      labelled(t("ram_addr"), textField(F, "default.ram_addr", d, "ram_addr", {"class": "mono", placeholder: "${loadaddr}"})),
      labelled(t("expect_serial"), textField(F, "default.expect.serial#", d.expect, "serial#", {"class": "mono"})),
      labelled(t("bf_expect_ethaddr"), textField(F, "default.expect.ethaddr", d.expect, "ethaddr", {"class": "mono"}))));
    F.paths["default.expect"] = F.paths["default.expect.serial#"];
    var mode = labelled(t("mode"), selectField(F, "default.mode", d, "mode", modes));
    F.defFields = [mode];
    dg.appendChild(grid(2, labelled(t("profile"), prof), mode));   // (the modes' long texts)
    F.defNote = el("p", "warn-text mb-sm");
    F.defNote.setAttribute("data-be-default-note", "");
    dg.appendChild(F.defNote);
    dg.appendChild(F.defDetail);
    body.appendChild(dg);
    F.fillProfiles();
    fillParams();

    // how the board is reached: its prompt, the autoboot stop
    var a = o.autoboot;
    var cg = group(t("bf_connection"));
    cg.appendChild(grid(3,
      labelled(t("bf_prompt"), textField(F, "board.options.prompt", o, "prompt", {"class": "mono"})),
      labelled(t("bf_timeout"), numberField(F, "board.options.timeout_s", o, "timeout_s"))));
    var keys = [["space", t("key_space")], ["enter", t("key_enter")], ["ctrl-c", t("key_ctrlc")],
                ["text", t("key_text")]].filter(function (k) { return !ch.key || ch.key.indexOf(k[0]) >= 0; });
    F.stop = secretField(F, "stop_string", "password");
    cg.appendChild(grid(3,
      labelled(t("bf_autoboot_regex"), textField(F, "board.options.autoboot.regex", a, "regex", {"class": "mono"})),
      labelled(t("bf_autoboot_key"), selectField(F, "board.options.autoboot.key", a, "key", keys,
                                                 function () { showFields(F); })),
      labelled(t("bf_autoboot_timeout"), numberField(F, "board.options.autoboot.timeout_s", a, "timeout_s"))));
    cg.appendChild(grid(3, F.stop));
    body.appendChild(cg);

    // the reset: none, its command, a DTR / RTS pulse, a webhook in one or two steps
    var r = o.reset, rg = group(t("bf_reset"));
    var methods = (ch.reset || ["none", "command", "dtr", "rts", "webhook"]).map(function (m) { return [m, t("rs_" + m, m)]; });
    var hookMethods = (ch.webhook_method || ["POST", "GET", "PUT"]).map(function (m) { return [m, m]; });
    F.cmdF = labelled(t("bf_reset_command"), textField(F, "board.options.reset.command", r, "command", {"class": "mono"}));
    F.pulseF = labelled(t("bf_pulse_ms"), numberField(F, "board.options.reset.pulse_ms", r, "pulse_ms"));
    F.activeF = checkField(F, "board.options.reset.active", r, "active", t("bf_active"));
    F.modeF = labelled(t("bf_webhook_mode"), selectField(F, "board.options.reset.webhook_mode", r, "webhook_mode",
      [["single", t("wh_single")], ["two_step", t("wh_two_step")]], function () { showFields(F); }));
    F.settleF = labelled(t("bf_settle"), numberField(F, "board.options.reset.settle_s", r, "settle_s"));
    rg.appendChild(grid(3, labelled(t("bf_reset_method"), selectField(F, "board.options.reset.method", r, "method", methods,
                                                                     function () { showFields(F); })),
                        F.cmdF, F.pulseF, F.activeF, F.modeF, F.settleF));
    F.hook = el("div");
    F.single = grid(3, secretField(F, "webhook_url"),
                    labelled(t("method"), selectField(F, "board.options.reset.webhook_method", r, "webhook_method", hookMethods)),
                    labelled(t("bf_body"), textField(F, "board.options.reset.webhook_body", r, "webhook_body", {"class": "mono"})));
    F.two = el("div");
    F.two.appendChild(grid(3, secretField(F, "webhook_off_url"),
                           labelled(t("bf_off_method"), selectField(F, "board.options.reset.off_method", r, "off_method", hookMethods)),
                           labelled(t("bf_off_body"), textField(F, "board.options.reset.off_body", r, "off_body", {"class": "mono"}))));
    F.two.appendChild(grid(3, secretField(F, "webhook_on_url"),
                           labelled(t("bf_on_method"), selectField(F, "board.options.reset.on_method", r, "on_method", hookMethods)),
                           labelled(t("bf_on_body"), textField(F, "board.options.reset.on_body", r, "on_body", {"class": "mono"}))));
    F.two.appendChild(grid(3, labelled(t("bf_off_s"), numberField(F, "board.options.reset.off_s", r, "off_s"))));
    var header = secretField(F, "webhook_header");
    header.querySelector("label").appendChild(el("span", "sub", t("bf_header_hint")));
    F.hook.appendChild(F.single);
    F.hook.appendChild(F.two);
    F.hook.appendChild(grid(3, header));
    rg.appendChild(F.hook);
    body.appendChild(rg);

    // the console's pace and limits; a board that runs Linux; another bootloader's commands
    var pg = folded(t("bf_pacing"));
    pg.appendChild(grid(3,
      labelled(t("bf_char_delay"), numberField(F, "board.options.char_delay_ms", o, "char_delay_ms")),
      labelled(t("bf_line_delay"), numberField(F, "board.options.line_delay_ms", o, "line_delay_ms")),
      checkField(F, "board.options.echo", o, "echo", t("bf_echo"))));
    pg.appendChild(grid(3,
      labelled(t("bf_line_max"), numberField(F, "board.options.line_max", o, "line_max")),
      labelled(t("bf_max_args"), numberField(F, "board.options.max_args", o, "max_args"))));
    body.appendChild(pg);
    var lx = o.linux, lg = folded(t("bf_linux"));
    lg.appendChild(grid(3,
      labelled(t("bf_user"), textField(F, "board.options.linux.user", lx, "user")),
      secretField(F, "login_password", "password"),
      labelled(t("bf_shell_prompt"), textField(F, "board.options.linux.shell_prompt", lx, "shell_prompt", {"class": "mono"}))));
    lg.appendChild(grid(3,
      labelled(t("bf_fw_printenv"), textField(F, "board.options.linux.fw_printenv", lx, "fw_printenv", {"class": "mono"})),
      labelled(t("bf_fw_setenv"), textField(F, "board.options.linux.fw_setenv", lx, "fw_setenv", {"class": "mono"})),
      labelled(t("bf_tmp_dir"), textField(F, "board.options.linux.tmp_dir", lx, "tmp_dir", {"class": "mono"}))));
    lg.appendChild(checkField(F, "board.options.linux.sudo", lx, "sudo", t("bf_sudo")));
    body.appendChild(lg);
    var c = s.custom;
    F.custom = folded(t("bf_custom"), true);
    F.custom.appendChild(grid(3,
      labelled(t("bf_c_set"), textField(F, "board.custom.set", c, "set", {"class": "mono"})),
      labelled(t("bf_c_delete"), textField(F, "board.custom.delete", c, "delete", {"class": "mono"})),
      labelled(t("bf_c_save"), textField(F, "board.custom.save", c, "save", {"class": "mono"}))));
    F.custom.appendChild(grid(3,
      labelled(t("bf_c_read"), textField(F, "board.custom.read", c, "read", {"class": "mono"})),
      labelled(t("bf_c_read_regex"), textField(F, "board.custom.read_regex", c, "read_regex", {"class": "mono"})),
      labelled(t("bf_c_factory"), textField(F, "board.custom.factory", c, "factory", {"class": "mono"}))));
    var quotes = (ch.quote || ["none", "single", "double", "backslash"]).map(function (q) { return [q, t("q_" + q, q)]; });
    var errors = input("textarea", (c.errors || []).join("\n"), {rows: "3", spellcheck: "false", "class": "mono"});
    errors.addEventListener("input", function () {
      c.errors = errors.value.split(/\r?\n/).map(function (x) { return x.trim(); }).filter(Boolean);
    });
    known(F, "board.custom.errors", errors);
    F.custom.appendChild(grid(3, labelled(t("bf_c_quote"), selectField(F, "board.custom.quote", c, "quote", quotes)),
                              labelled(t("bf_c_errors"), errors)));
    body.appendChild(F.custom);
  }
  // why the profile `name` can't be the default environment of a board of the type chosen
  // ("" when it can)
  function unusable(F, name) {
    var p = profileNamed(F, name);
    if (!p) return t("bf_profile_gone");
    if (p.problem) return p.problem;
    return p.type !== F.state.type && F.state.type !== "none" ? t("bf_profile_other_type") : "";
  }
  // another type: a default environment of the other type is removed (when saved) unless a
  // profile of the new type is chosen; back to its type, it is the default again
  function typeChanged(F, kind) {
    var d = F.state.def;
    F.state.type = kind;
    if (kind !== "none") {
      var p = profileNamed(F, d.profile);
      if (d.profile && p && !p.problem && p.type !== kind) {
        F.cleared = d.profile;
        d.profile = "";
      } else if (!d.profile && F.cleared && (profileNamed(F, F.cleared) || {}).type === kind) {
        d.profile = F.cleared;
        F.cleared = "";
      }
      F.fillParams();
    }
    showFields(F);
  }
  // what is shown for the type, the profile, the stop and the reset chosen
  function showFields(F) {
    var s = F.state, r = s.options.reset, hook = r.method === "webhook";
    F.body.hidden = s.type === "none";
    F.custom.hidden = s.type !== "custom";
    F.fillProfiles();
    var why = s.def.profile ? unusable(F, s.def.profile) : "";
    F.defNote.textContent = F.cleared && !s.def.profile ? t("bf_default_cleared", "", F.cleared)
      : why ? t("bf_default_unusable", "", s.def.profile, why) : "";
    F.defNote.hidden = !F.defNote.textContent;
    F.defDetail.hidden = !s.def.profile;
    F.defFields.forEach(function (f) { f.hidden = !s.def.profile; });
    F.stop.hidden = s.options.autoboot.key !== "text";
    F.cmdF.hidden = r.method !== "command";
    F.pulseF.hidden = F.activeF.hidden = !(r.method === "dtr" || r.method === "rts");
    F.modeF.hidden = F.hook.hidden = !hook;
    F.settleF.hidden = !r.method || r.method === "none";
    F.single.hidden = r.webhook_mode === "two_step";
    F.two.hidden = r.webhook_mode !== "two_step";
  }
  // a refusal: the reason at its field (the nearest one its path names), and above
  function formError(F, e) {
    var path = e.path || "", target = null;
    for (var p = path; p; p = p.indexOf(".") > 0 ? p.slice(0, p.lastIndexOf(".")) : "") {
      if (F.paths[p]) { target = F.paths[p]; break; }
    }
    F.msg.hidden = false;
    F.msg.textContent = t("bf_fix", "", (path ? path.replace(/^(board|default)\./, "") + ": " : "") + e.text);
    if (!target) return;
    var note = el("span", "err-text be-err", e.text);
    note.setAttribute("data-be-err", path);
    target.setAttribute("aria-invalid", "true");
    if (target.parentNode) target.parentNode.appendChild(note);
    for (var n = target.parentNode; n && n !== F.box; n = n.parentNode) {
      if (n.tagName === "DETAILS") n.open = true;
    }
    if (target.focus) target.focus();
  }
  function notify(kind, text) {
    if (window.feedback && window.feedback.show) window.feedback.show(null, kind, text);
  }
  function clearErrors(F) {
    F.msg.hidden = true;
    F.msg.textContent = "";
    F.box.querySelectorAll("[data-be-err]").forEach(function (n) {
      if (n.parentNode) n.parentNode.removeChild(n);
    });
    Object.keys(F.paths).forEach(function (k) { F.paths[k].removeAttribute("aria-invalid"); });
  }
  // the board, then the default environment, each if it changed (`p`: what the form held
  // when it was sent); done(), or failed(error {path, text}, answer) at the first refusal.
  // A board saved is the form's starting point from then on (its revision too: `F`, the
  // form when it stays open)
  function saveParts(p, mid, F, done, failed) {
    function refused(part, r) {
      var d = r.data || {}, path = d.path ? (part === "default" ? "default." : "") + d.path : "";
      failed({path: path, text: path && d.message ? d.message : why(r)}, r);
    }
    var board = p.board ? api("PUT", "/mappings/" + enc(mid) + "/bootloader",
                              p.rev ? Object.assign({rev: p.rev}, p.board) : p.board)
                        : Promise.resolve({ok: true});
    board.then(function (r) {
      if (!r.ok) { refused("board", r); return; }
      if (p.board && F) {   // (the default environment is still the one it was)
        var def = F.initial.def;
        F.initial = formState(r.data || {});
        F.initial.def = def;
        if (r.data && r.data.rev) F.rev = r.data.rev;
      }
      if (!p.def) { done(); return; }
      var path = "/mappings/" + enc(mid) + "/bootenv/default";
      var req = p.def.body ? api("PUT", path, p.def.body)
              : (p.def.had ? api("DELETE", path) : Promise.resolve({ok: true}));
      req.then(function (r2) {
        if (!r2.ok && r2.status !== 404) { refused("default", r2); return; }   // (404: gone already)
        done();
      });
    });
  }
  function rowsChanged() {
    if (window.htmx) window.htmx.trigger(document.body, "refreshMappings");
  }
  // the mapping was saved (`mid`): its Bootloader part after it; refused: the form again,
  // with what was typed and why
  function saveAfter(p, mid) {
    if (!mid || (!p.board && !p.def)) return;
    saveParts(p, mid, null, function () {
      notify("ok", t("bf_saved", "", p.name));
      rowsChanged();
    }, function (error, r) {
      notify("warn", t("bf_not_saved", "", p.name, why(r)));
      kept = {key: mid, state: p.state, error: error};
      var panel = document.getElementById("form-panel");
      if (panel && !panel.firstChild && window.htmx) {   // (unless something else was opened)
        window.htmx.ajax("GET", meta("ser2net-base") + "/api/mappings/" + enc(mid) + "/form",
                         {target: "#form-panel", swap: "innerHTML show:top"});
      }
    });
  }
  // only the Bootloader part of a mapping's form changed: it alone is saved, the mapping is
  // not sent (its save would apply it again); the form closes when it is saved, else shows
  // why at the field
  function saveOnly(F, p) {
    F.saving = true;
    clearErrors(F);
    saveParts(p, F.key, F, function () {
      F.saving = false;
      notify("ok", t("bf_saved", "", p.name));
      rowsChanged();
      F.form.removeAttribute("data-dirty");
      var panel = document.getElementById("form-panel");
      if (panel && panel.contains(F.form)) {
        panel.innerHTML = "";
        if (window.panelFocus && window.panelFocus.back) window.panelFocus.back();
      }
    }, function (error, r) {
      F.saving = false;
      // (changed meanwhile: saving again replaces that change, as the answer says)
      if (r.status === 409 && r.data && r.data.rev) F.rev = r.data.rev;
      notify("warn", t("bf_only_not_saved", "", p.name, why(r)));
      formError(F, error);
    });
  }
  // the mapping's own fields as the form posts them (the CSRF token aside): the same as
  // when it was shown means only the Bootloader part can have changed
  function postedFields(form) {
    var out = [];
    ["input", "select", "textarea"].forEach(function (tag) {
      form.querySelectorAll(tag).forEach(function (c) {
        var name = c.getAttribute("name");
        if (!name || name === "_csrf") return;
        out.push(name + "=" + (c.type === "checkbox" || c.type === "radio" ? (c.checked ? "on:" : "off:") : "")
                 + c.value);
      });
    });
    return out.join("\n");
  }
  // which button sent the mapping's form ("Apply and save as default" saves the mapping
  // as default: it is sent)
  var submitter = null;
  document.addEventListener("submit", function (e) { submitter = e.submitter || null; }, true);
  // the mapping form is sent: what its Bootloader part holds, and what of it changed
  document.addEventListener("htmx:beforeRequest", function (e) {
    var f = e.detail && e.detail.elt;
    if (!f || f.tagName !== "FORM" || !f.querySelector) return;
    var box = f.querySelector("[data-bootloader-form]"), F = box && box._beForm;
    if (!F) return;
    var by = submitter;
    submitter = null;
    if (F.saving) { e.preventDefault(); return; }
    var name = f.querySelector('input[name="name"]'), s = clone(F.state);
    var p = {key: F.key, state: s, name: name ? name.value : "", rev: F.rev,
      board: stable(boardBody(s)) !== stable(boardBody(F.initial)) ? boardBody(s) : null,
      def: s.type !== "none" && stable(defaultBody(s)) !== stable(defaultBody(F.initial))
        ? {body: defaultBody(s), had: !!F.initial.def.profile} : null};
    if (F.key && !F.reshown && (p.board || p.def) && postedFields(f) === F.fields
        && !(by && by.getAttribute && by.getAttribute("name") === "save_default")) {
      e.preventDefault();
      saveOnly(F, p);
      return;
    }
    e.detail.beForm = p;
  });
  document.addEventListener("htmx:beforeSwap", function (e) {
    var p = e.detail && e.detail.beForm, xhr = e.detail && e.detail.xhr;
    if (!p || !xhr) return;
    e.detail.beForm = null;
    if (xhr.status >= 200 && xhr.status < 300) saveAfter(p, xhr.getResponseHeader("X-Mapping-Id") || p.key);
    else if (xhr.status === 400 || xhr.status === 422) kept = {key: p.key, state: p.state, error: null};
  });

  // ------------------------------------------------------------ start
  function scan() {
    var opener = document.querySelector("[data-bootenv-open]");
    if (opener && !opener._be) {
      opener._be = true;
      opener.addEventListener("click", function () { openPane(opener); });
      // (the row's Bootloader button: the console opens with its pane)
      if (opener.getAttribute("data-bootenv-autoopen") !== null) openPane(opener);
    }
    if (P && !document.body.contains(P.pane)) P = null;
    var settings = document.querySelector("[data-bootenv-settings]");
    if (settings && !settings._be) { settings._be = true; initSettings(settings); }
    var form = document.querySelector("[data-bootloader-form]");
    if (form && !form._beForm) initForm(form);
  }
  document.addEventListener("htmx:afterSettle", scan);
  if (document.readyState !== "loading") scan();
  else document.addEventListener("DOMContentLoaded", scan);
})();
