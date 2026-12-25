// ser2netweb: the console's commands panel (_console_commands.html, issue #199).
//
// The saved commands and sequences (shared, this mapping's, mine) as buttons; a command
// is sent at once (a repeating one until stopped), a sequence opens its run pane
// (parameters, who else writes now, a preview, Start). The jobs of this mapping are
// polled while the panel is open. Panes below the console: run, edit (a step editor and
// the item's JSON), several mappings (a table of values, or CSV) and send a file
// (XMODEM / YMODEM). Everything goes through /api/console (routes/console_seq.py); the
// jobs run on the server. Server texts go into the page as text only (textContent).
(function () {
  "use strict";

  var texts = null;
  function load() {
    if (texts) return texts;
    texts = {};
    var el = document.querySelector("[data-console-i18n]");
    if (el) { try { texts = JSON.parse(el.getAttribute("data-console-i18n") || "{}") || {}; } catch (e) {} }
    return texts;
  }
  function t(key, fallback) {
    var s = load()[key];
    if (s === undefined || s === null) s = fallback;
    if (Array.isArray(s)) s = s[1];
    s = String(s);
    for (var i = 2; i < arguments.length; i++) s = s.split("{" + (i - 2) + "}").join(arguments[i]);
    return s;
  }
  // a text with a count: its key holds [the form for 1, the form for other numbers]
  function tn(key, one, other, n) {
    var forms = load()[key], s = Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : n === 1 ? one : other;
    for (var i = 3; i < arguments.length; i++) s = s.split("{" + (i - 3) + "}").join(arguments[i]);
    return s;
  }
  function base() {
    var m = document.querySelector('meta[name="ser2net-base"]');
    return m ? m.getAttribute("content") : "";
  }
  function csrf() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute("content") : "";
  }
  function answer(r) {
    return r.text().then(function (text) {
      var data = null;
      try { data = JSON.parse(text); } catch (e) {}
      return {ok: r.ok, status: r.status, data: data, text: text};
    });
  }
  // a call under /api/console: a promise of {ok, status, data (JSON or null), text}
  function api(method, path, body) {
    var headers = {"Accept": "application/json"};
    if (method !== "GET") headers["X-CSRF-Token"] = csrf();
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return (window.csrfFetch || fetch)(base() + "/api/console" + path, {
      method: method, credentials: "same-origin", headers: headers, cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(answer, function () { return {ok: false, status: 0, data: null, text: ""}; });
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
  function clear(node) { node.innerHTML = ""; }
  // (as can.js CAN.redraw) a list drawn again by its polls: only when what it shows (`key`)
  // changed, and not while a pointer is pressed in it, Space is held on a control in it or
  // text in it is selected (app.js busyIn: the next poll draws it); the keyboard focus goes
  // to the control with the same id. `force`: at once (an action of the user's asks for it).
  // False: kept as it was
  function redraw(box, key, draw, force) {
    if (!force && box._drawn === key) return true;
    if (!force && typeof busyIn === "function" && busyIn(box)) return false;
    var had = document.activeElement, id = had && had.id && box.contains(had) ? had.id : "";
    box._drawn = key;
    clear(box);
    draw();
    var again = id ? document.getElementById(id) : null;
    if (again && box.contains(again)) again.focus({preventScroll: true});
    return true;
  }
  function field(label, input) {
    var l = el("label", "", label);
    l.appendChild(input);
    return l;
  }
  function input(type, value, attrs) {
    var i = el("input");
    i.type = type || "text";
    if (value !== undefined && value !== null) i.value = value;
    Object.keys(attrs || {}).forEach(function (k) { i.setAttribute(k, attrs[k]); });
    return i;
  }
  function select(options, value) {
    var s = el("select");
    options.forEach(function (o) {
      var opt = el("option", "", o[1]);
      opt.value = o[0];
      if (o[2]) opt.disabled = true;
      s.appendChild(opt);
    });
    if (value !== undefined) s.value = value;
    return s;
  }
  // what the server said, as text: its detail, else the status
  function why(r) {
    if (r.data && r.data.detail) {
      var d = r.data.detail;
      var m = r.data.path && /^(?:sequence\.|command\.)?steps\[(\d+)\]/.exec(r.data.path);
      if (m && r.data.message) d = t("step_n", "Step {0}", Number(m[1]) + 1) + ": " + r.data.message;
      return d;
    }
    if (r.text && r.status && r.status < 500 && r.text.length < 300 && !r.data) return r.text;
    return t("failed", "That did not work (HTTP {0}).", r.status || "-");
  }

  // ------------------------------------------------------------ the panel's state
  var P = null;   // {root, mid, name, admin, account, lib, timer, pane, jobs, open, steps}

  function say(text, bad) {
    if (!P) return;
    var m = P.root.querySelector("[data-cmd-msg]");
    if (!m) return;
    m.textContent = text || "";
    m.classList.toggle("err", !!bad);
  }

  function init(root) {
    root._cmds = true;
    stop();
    P = {root: root, mid: root.getAttribute("data-mapping"),
         name: root.getAttribute("data-mapping-name"),
         admin: root.getAttribute("data-admin") === "1",
         account: root.getAttribute("data-account") === "1",
         lib: null, timer: 0, pane: document.getElementById("cmds-pane"), jobs: [], open: {}, steps: {}};
    root.querySelector("[data-cmd-new]").addEventListener("click", function () { openEditor(null); });
    root.querySelector("[data-cmd-bulk]").addEventListener("click", function () { openBulk(null); });
    root.querySelector("[data-cmd-transfer]").addEventListener("click", openTransfer);
    refreshLibrary();
    poll();
  }
  function stop() {
    if (P && P.timer) clearTimeout(P.timer);
    P = null;
  }
  function alive() {
    return P && document.body.contains(P.root);
  }

  // ------------------------------------------------------------ the library
  function allItems() {
    var lib = P && P.lib, out = [];
    if (!lib) return out;
    ["personal", "mapping", "shared"].forEach(function (lv) {
      (lib[lv] || []).forEach(function (it) { out.push(it); });
    });
    return out;
  }
  function refreshLibrary() {
    var mine = P;   // (another console opened meanwhile: this answer is not its library)
    return api("GET", "/library?mapping=" + encodeURIComponent(P.mid)).then(function (r) {
      if (mine !== P || !alive()) return;
      if (!r.ok) { say(why(r), true); return; }
      P.lib = r.data;
      ["personal", "mapping", "shared"].forEach(function (lv) {
        var sec = P.root.querySelector('.cmds-group[data-level="' + lv + '"] .cmds-list');
        if (!sec) return;
        clear(sec);
        var items = r.data[lv] || [];
        if (!items.length) sec.appendChild(el("span", "muted", t("empty", "none yet")));
        items.forEach(function (it) { sec.appendChild(itemRow(it, lv)); });
      });
    });
  }
  function mayEdit(level) {
    return !!(P.lib && P.lib.may_edit && P.lib.may_edit[level]);
  }
  function itemRow(it, level) {
    var row = el("div", "cmd-item");
    var b = btn(it.name, it.kind === "sequence" ? "cmd-seq" : "", function () { runItem(it); });
    b.title = (it.description || "") + (it.problem ? " — " + it.problem : "");
    if (it.problem) b.disabled = true;
    row.appendChild(b);
    if (mayEdit(level)) {
      var e = btn("✎", "cmd-edit", function () { openEditor(it); });
      e.setAttribute("aria-label", t("edit", "Edit") + ": " + it.name);
      e.title = t("edit", "Edit");
      row.appendChild(e);
    }
    return row;
  }
  function runItem(it) {
    if (it.kind === "sequence") { openRun(it); return; }
    var mine = P;   // (an answer that comes once another console is open is not said there)
    var running = P.jobs.filter(function (j) {
      return j.item === it.id && j.kind === "repeat" && (j.state === "running" || j.state === "queued");
    })[0];
    if (running) {   // a repeating command's button stops it
      api("POST", "/jobs/" + running.id + "/stop").then(function (r) {
        if (mine !== P) return;
        if (!r.ok) say(why(r), true);
        poll();
      });
      return;
    }
    if (it.repeat_s) { openRepeat(it); return; }
    api("POST", "/run", {item: it.id, mapping: P.mid}).then(function (r) {
      if (mine !== P) return;
      if (!r.ok) { say(why(r), true); return; }
      say(t("sent", "“{0}” sent.", it.name));
      poll();
    });
  }
  // a repeating command: for how long (and how many times at most) is chosen at its start
  function openRepeat(it) {
    var body = pane(t("repeat_title", "Repeat “{0}” every {1} s", it.name, it.repeat_s));
    var g = el("div", "grid2");
    var mins = input("number", 60, {min: "1", max: "1440", step: "1", required: "required"});
    var count = input("number", "", {min: "1", step: "1"});
    g.appendChild(field(t("repeat_for", "For (minutes, at most 1440)"), mins));
    g.appendChild(field(t("repeat_count", "At most this many times (empty: no limit)"), count));
    body.appendChild(g);
    var msg = el("p", "err");
    var bar = el("div", "btn-group mt-sm");
    bar.appendChild(btn(t("start", "Start"), "primary", function (ev) {
      var m = Number(mins.value), req = {item: it.id, mapping: P.mid}, mine = P;
      if (!(m >= 1 && m <= 1440)) { msg.textContent = t("repeat_for", "For (minutes, at most 1440)"); return; }
      req.repeat_for_s = Math.round(m * 60);
      if (count.value !== "") req.repeat_count = Math.floor(Number(count.value));
      ev.target.disabled = true;
      api("POST", "/run", req).then(function (r) {
        if (mine !== P) return;
        ev.target.disabled = false;
        if (!r.ok) { msg.textContent = why(r); return; }
        say(t("repeat_on", "“{0}” is sent every {1} s until {2} (or until you stop it or close the console).",
              it.name, it.repeat_s, clock(r.data.job.progress && r.data.job.progress.ends_at)));
        closePane();
        poll();
      });
    }));
    body.appendChild(bar);
    body.appendChild(msg);
  }
  function clock(epoch) {
    if (!epoch) return "";
    var d = new Date(epoch * 1000);
    return d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  }

  // ------------------------------------------------------------ panes
  function pane(title) {
    var p = P.pane;
    clear(p);
    p.hidden = false;
    var head = el("div", "form-head");
    head.appendChild(el("h4", "", title));
    var actions = el("div", "actions");
    actions.appendChild(btn(t("close", "Close"), "", closePane));
    head.appendChild(actions);
    p.appendChild(head);
    var body = el("div", "cmds-pane-body");
    p.appendChild(body);
    p.scrollIntoView({block: "nearest"});
    return body;
  }
  function closePane() {
    if (!P) return;
    clear(P.pane);
    P.pane.hidden = true;
  }
  function writersBox(box, mid) {
    box.textContent = t("loading", "Loading…");
    return api("GET", "/mappings/" + encodeURIComponent(mid) + "/writers").then(function (r) {
      clear(box);
      if (!r.ok) { box.textContent = why(r); return null; }
      var w = r.data;
      if (!w.supported) {
        box.appendChild(el("p", "err", t("not_here", "Jobs can’t run on this mapping: {0}", w.detail)));
      } else if (w.held_by) {
        box.appendChild(el("p", "warn", t("held", "Another job holds the port now: {0}", w.held_by.title || "")));
      }
      if (w.writers && w.writers.length) {
        box.appendChild(el("p", "", t("writers", "While it runs, only it writes to the device: what these send is discarded and counted (they keep receiving):")));
        var ul = el("ul", "cell-list");
        w.writers.forEach(function (x) { ul.appendChild(el("li", "", x.label)); });
        box.appendChild(ul);
      } else if (w.supported) {
        box.appendChild(el("p", "muted", t("no_writers", "No other client writes to the device now.")));
      }
      return w;
    });
  }
  // a parameter's kind of value, in the page's language
  function kindText(kind) {
    var names = {text: t("kind_text", "text"), integer: t("kind_integer", "a whole number"), ipv4: "IPv4", mac: "MAC",
                 hex: "hex", choice: t("kind_choice", "a choice")};
    return names[kind] || kind;
  }
  function paramInputs(form, params, values) {
    var inputs = {};
    (params || []).forEach(function (p) {
      var i;
      if (p.kind === "choice") {
        i = select((p.choices || []).map(function (c) { return [c, c]; }), values[p.name] || p.default || "");
      } else {
        i = input("text", values[p.name] !== undefined ? values[p.name] : (p.default || ""),
                  {placeholder: p.kind && p.kind !== "text" ? kindText(p.kind) : "", spellcheck: "false"});
      }
      form.appendChild(field((p.label || p.name) + " {" + p.name + "}", i));
      inputs[p.name] = i;
    });
    return inputs;
  }
  function valuesOf(inputs) {
    var out = {};
    Object.keys(inputs).forEach(function (k) { out[k] = inputs[k].value; });
    return out;
  }

  function openRun(it) {
    var body = pane(t("run_title", "Run “{0}” on {1}", it.name, P.name));
    if (it.description) body.appendChild(el("p", "muted", it.description));
    var form = el("div", "grid2");
    if (it.params && it.params.length) body.appendChild(el("p", "", t("params_hint", "Values for the parameters:")));
    body.appendChild(form);
    var inputs = paramInputs(form, it.params, {});
    var who = el("div", "cmds-writers");
    body.appendChild(who);
    writersBox(who, P.mid);
    var prev = el("div", "cmds-preview");
    var bar = el("div", "btn-group mt-sm");
    bar.appendChild(btn(t("preview", "Preview"), "", function () {
      api("POST", "/preview", {item: it.id, params: valuesOf(inputs), mapping: P.mid}).then(function (r) {
        clear(prev);
        if (!r.ok) { prev.appendChild(el("p", "err", why(r))); return; }
        prev.appendChild(el("p", "", t("preview_title", "What will be sent:")));
        var ol = el("ol", "cmds-steps");
        r.data.steps.forEach(function (s) {
          var li = el("li", "", s.shown);
          if (s.note) li.appendChild(el("span", "muted", " — " + s.note));
          ol.appendChild(li);
        });
        prev.appendChild(ol);
      });
    }));
    bar.appendChild(btn(t("start", "Start"), "primary", function (ev) {
      var mine = P;
      ev.target.disabled = true;
      api("POST", "/run", {item: it.id, mapping: P.mid, params: valuesOf(inputs)}).then(function (r) {
        if (mine !== P) return;
        ev.target.disabled = false;
        if (!r.ok) { clear(prev); prev.appendChild(el("p", "err", why(r))); return; }
        say(t("started", "“{0}” started.", it.name));
        P.open[r.data.job.id] = true;
        closePane();
        poll();
      });
    }));
    body.appendChild(bar);
    body.appendChild(prev);
  }

  // ------------------------------------------------------------ the editor
  var KEYS = ["ctrl-c", "ctrl-d", "ctrl-z", "ctrl-x", "ctrl-u", "esc", "enter", "tab", "space",
              "backspace", "delete", "break"];
  (function () { for (var c = 97; c <= 122; c++) { var k = "ctrl-" + String.fromCharCode(c); if (KEYS.indexOf(k) < 0) KEYS.push(k); } })();

  function eolSelect(value, withDefault) {
    var opts = [["cr", "CR"], ["lf", "LF"], ["crlf", "CRLF"], ["none", t("eol_none", "none")]];
    if (withDefault) opts.unshift(["", t("eol_default", "as the sequence")]);
    return select(opts, value || (withDefault ? "" : "cr"));
  }
  // (by what is there, not by its value: hex bytes not typed yet are no text)
  function payloadOf(o) { return o.key ? "key" : (typeof o.hex === "string" && !o.text ? "hex" : "text"); }
  // the field of a text or hex bytes: a text of several lines in a textarea (an <input>
  // drops the line breaks); `payloadIn` gives the text as it was while it was not edited
  function payloadField(value, attrs) {
    var many = /[\r\n]/.test(value), v;
    if (many) {
      v = el("textarea");
      v.rows = Math.min(8, value.split(/\r\n|\r|\n/).length);
      Object.keys(attrs).forEach(function (k) { v.setAttribute(k, attrs[k]); });
      v.value = value;
    } else v = input("text", value, attrs);
    v._was = value;
    v._shown = v.value;
    return v;
  }
  function payloadIn(v) { return v.value === v._shown ? v._was : v.value; }

  function openEditor(it) {
    var isNew = !it;
    var item = it ? JSON.parse(JSON.stringify(it)) : {kind: "command", name: "", text: ""};
    var level = it ? it.level : (P.account ? "personal" : "mapping");
    delete item.level; delete item.mapping; delete item.problem;
    var body = pane(isNew ? t("command", "Command") + " / " + t("sequence", "Sequence")
                          : t("edit", "Edit") + ": " + it.name);
    var msg = el("p", "err");
    var top = el("div", "grid3");
    var kind = select([["command", t("command", "Command")], ["sequence", t("sequence", "Sequence")]],
                      item.kind || "command");
    var name = input("text", item.name || "", {maxlength: "64", required: "required"});
    var levels = [];
    if (P.account) levels.push(["personal", t("level_personal", "Mine (only I see it)"), !mayEdit("personal")]);
    levels.push(["mapping", t("level_mapping", "This mapping"), !mayEdit("mapping")]);
    levels.push(["shared", t("level_shared", "Shared (every operator)"), !mayEdit("shared")]);
    var where = select(levels, level);
    if (!isNew) where.disabled = true;
    top.appendChild(field(t("kind", "Kind"), kind));
    top.appendChild(field(t("name", "Name"), name));
    top.appendChild(field(t("keep_in", "Keep in"), where));
    body.appendChild(top);
    var desc = input("text", item.description || "", {maxlength: "500"});
    body.appendChild(field(t("description", "Description"), desc));
    var form = el("div", "cmds-editor");
    body.appendChild(form);
    var jsonBox = el("textarea", "cmds-json");
    jsonBox.rows = 12;
    jsonBox.spellcheck = false;
    jsonBox.hidden = true;
    jsonBox.setAttribute("aria-label", t("json", "JSON"));

    var shown = kind.value;   // the kind the form shows now
    function collect() {
      var out = {kind: shown, name: name.value.trim()};
      if (desc.value.trim()) out.description = desc.value.trim();
      if (shown === "command") {
        var mode = form.querySelector("[data-f=mode]").value;
        var v = form.querySelector("[data-f=value]");
        if (mode === "key") {
          out.key = form.querySelector("[data-f=key]").value;
          var bms = parseInt(form.querySelector("[data-f=ms]").value, 10);
          if (out.key === "break" && bms) out.ms = bms;
        } else out[mode] = payloadIn(v);
        var eol = form.querySelector("[data-f=eol]").value;
        if (eol) out.eol = eol;
        var rep = parseFloat(form.querySelector("[data-f=repeat]").value);
        if (rep > 0) out.repeat_s = rep;
        return out;
      }
      var num = function (f) { var x = parseFloat(form.querySelector("[data-f=" + f + "]").value); return isNaN(x) ? undefined : x; };
      out.eol = form.querySelector("[data-f=seol]").value;
      out.char_delay_ms = num("cdelay") || 0;
      out.line_delay_ms = num("ldelay") || 0;
      out.echo = form.querySelector("[data-f=echo]").checked;
      if (num("etimeout") !== undefined) out.echo_timeout_s = num("etimeout");
      if (num("timeout") !== undefined) out.timeout_s = num("timeout");
      var errs = form.querySelector("[data-f=errors]").value.split("\n").map(function (s) { return s.replace(/\r$/, ""); })
        .filter(function (s) { return s.trim(); });
      if (errs.length) out.errors = errs.map(function (s) { return s.indexOf("re:") === 0 ? {regex: s.slice(3)} : {text: s}; });
      if (state.params.length) out.params = state.params.map(function (p) {
        var o = {name: p.name};
        ["label", "default", "pattern"].forEach(function (k) { if (p[k]) o[k] = p[k]; });
        if (p.kind && p.kind !== "text") o.kind = p.kind;
        if (p.kind === "choice") { o.choices = (p.choices || []).filter(Boolean); delete o.pattern; }
        return o;
      });
      out.steps = state.steps.map(function (s) {
        var o = {type: s.type};
        if (s.type === "send") {
          var mode = payloadOf(s);
          o[mode] = s[mode] || "";
          if (s.eol) o.eol = s.eol;
          if (s.echo === true || s.echo === false) o.echo = s.echo;
          if (s.key === "break" && Number(s.ms)) o.ms = Number(s.ms);
        } else if (s.type === "wait" || s.type === "verify") {
          if (s.regex) o.regex = s.regex; else o.text = s.text || "";
          if (s.timeout_s !== undefined && s.timeout_s !== "" && s.timeout_s !== null) o.timeout_s = Number(s.timeout_s);
        } else if (s.type === "line") {
          if (typeof s.set === "string") o.set = s.set; else o.action = s.action || "";
        } else {
          o.seconds = Number(s.seconds || 0);
        }
        if (s.note) o.note = s.note;
        return o;
      });
      return out;
    }

    var state = {params: (item.params || []).map(function (p) { return Object.assign({}, p); }),
                 steps: (item.steps || []).map(function (s) { return Object.assign({}, s); })};

    function render() {
      clear(form);
      shown = kind.value;
      if (kind.value === "command") renderCommand(); else renderSequence();
    }
    function renderCommand() {
      var g = el("div", "grid3");
      var mode = select([["text", t("mode_text", "text")], ["hex", t("mode_hex", "hex bytes")], ["key", t("mode_key", "a key")]],
                        payloadOf(item));
      mode.setAttribute("data-f", "mode");
      var v = payloadField(item.text || item.hex || "", {"data-f": "value", spellcheck: "false"});
      var key = select(KEYS.map(function (k) { return [k, k]; }), item.key || "ctrl-c");
      key.setAttribute("data-f", "key");
      var eol = eolSelect(item.eol || "", true);
      eol.setAttribute("data-f", "eol");
      var rep = input("number", item.repeat_s || "", {"data-f": "repeat", min: "0.1", step: "0.1"});
      g.appendChild(field(t("what", "Send"), mode));
      var vf = field("", v), kf = field("", key);
      g.appendChild(vf); g.appendChild(kf);
      g.appendChild(field(t("eol", "Line ending"), eol));
      g.appendChild(field(t("repeat_s", "Repeat every (s, empty: once)"), rep));
      var bf = field(t("break_ms", "BREAK length (ms, empty: the mapping’s)"),
                     input("number", item.ms || "", {"data-f": "ms", min: "50", max: "3000"}));
      g.appendChild(bf);
      function sync() {
        vf.hidden = mode.value === "key"; kf.hidden = mode.value !== "key";
        bf.hidden = mode.value !== "key" || key.value !== "break";
      }
      mode.addEventListener("change", sync);
      key.addEventListener("change", sync);
      sync();
      form.appendChild(g);
    }
    function renderSequence() {
      var fs = el("fieldset");
      fs.appendChild(el("legend", "", t("options", "Options")));
      var g = el("div", "grid3");
      var seol = eolSelect(item.eol || "cr", false);
      seol.setAttribute("data-f", "seol");
      g.appendChild(field(t("eol", "Line ending"), seol));
      g.appendChild(field(t("char_delay", "Pause after each character (ms)"),
                          input("number", item.char_delay_ms || 0, {"data-f": "cdelay", min: "0", max: "1000"})));
      g.appendChild(field(t("line_delay", "Pause after each line (ms)"),
                          input("number", item.line_delay_ms || 0, {"data-f": "ldelay", min: "0", max: "10000"})));
      g.appendChild(field(t("timeout", "Wait timeout (s)"),
                          input("number", item.timeout_s || 10, {"data-f": "timeout", min: "0.1", step: "0.1"})));
      g.appendChild(field(t("echo_timeout", "Echo timeout (s)"),
                          input("number", item.echo_timeout_s || 2, {"data-f": "etimeout", min: "0.1", step: "0.1"})));
      var echo = input("checkbox", null, {"data-f": "echo"});
      echo.checked = !!item.echo;
      var el2 = el("label", "chk-pad");
      el2.appendChild(echo);
      el2.appendChild(document.createTextNode(" " + t("echo", "Check the echo of each line")));
      g.appendChild(el2);
      fs.appendChild(g);
      var errs = el("textarea");
      errs.rows = 2;
      errs.setAttribute("data-f", "errors");
      errs.value = (item.errors || []).map(function (e) { return e.regex ? "re:" + e.regex : e.text; }).join("\n");
      fs.appendChild(field(t("errors", "Stop when the device sends (one per line; re: for a regular expression)"), errs));
      form.appendChild(fs);
      // parameters
      var pf = el("fieldset");
      pf.appendChild(el("legend", "", t("params", "Parameters")));
      var plist = el("div");
      pf.appendChild(plist);
      function renderParams() {
        clear(plist);
        state.params.forEach(function (p, i) {
          var row = el("div", "cmds-row");
          var n = input("text", p.name || "", {placeholder: t("param_name", "Name ({name} in the steps)"), "aria-label": t("param_name", "Name ({name} in the steps)"), maxlength: "32"});
          n.addEventListener("input", function () { p.name = n.value.trim(); });
          var l = input("text", p.label || "", {placeholder: t("param_label", "Label"), "aria-label": t("param_label", "Label")});
          l.addEventListener("input", function () { p.label = l.value; });
          var k = select(["text", "integer", "ipv4", "mac", "hex", "choice"].map(function (x) { return [x, kindText(x)]; }), p.kind || "text");
          k.setAttribute("aria-label", t("param_kind", "Value"));
          k.addEventListener("change", function () { p.kind = k.value; setRule(); });
          var d = input("text", p.default || "", {placeholder: t("param_default", "Default"), "aria-label": t("param_default", "Default")});
          d.addEventListener("input", function () { p.default = d.value; });
          var r = input("text", p.kind === "choice" ? (p.choices || []).join(", ") : (p.pattern || ""),
                        {placeholder: t("param_rule", "Pattern or choices"), "aria-label": t("param_rule", "Pattern or choices")});
          // (the field is the choices or the pattern by the kind there is now, also when
          // it was typed before the kind was chosen)
          function setRule() {
            if (p.kind === "choice") p.choices = r.value.split(",").map(function (s) { return s.trim(); });
            else p.pattern = r.value;
          }
          r.addEventListener("input", setRule);
          [n, l, k, d, r].forEach(function (x) { row.appendChild(x); });
          row.appendChild(btn("✕", "danger", function () { state.params.splice(i, 1); renderParams(); }));
          plist.appendChild(row);
        });
      }
      renderParams();
      pf.appendChild(btn(t("add_param", "Add a parameter"), "", function () { state.params.push({name: "", kind: "text"}); renderParams(); }));
      form.appendChild(pf);
      // steps
      var sf = el("fieldset");
      sf.appendChild(el("legend", "", t("steps", "Steps")));
      var slist = el("ol", "cmds-steprows");
      sf.appendChild(slist);
      function renderSteps() {
        clear(slist);
        state.steps.forEach(function (s, i) { slist.appendChild(stepRow(s, i)); });
      }
      function stepRow(s, i) {
        var li = el("li", "cmds-row");
        var type = select([["send", t("step_send", "send")], ["wait", t("step_wait", "wait for")],
                           ["verify", t("step_verify", "verify")], ["delay", t("step_delay", "delay")], ["line", "DTR / RTS"]], s.type);
        type.setAttribute("aria-label", t("kind", "Kind"));
        type.addEventListener("change", function () {
          var note = s.note;
          Object.keys(s).forEach(function (k) { delete s[k]; });
          s.type = type.value;
          if (note) s.note = note;
          if (s.type === "delay") s.seconds = 1;
          if (s.type === "line") s.action = "";
          renderSteps();
        });
        li.appendChild(type);
        if (s.type === "send") {
          var mode = select([["text", t("mode_text", "text")], ["hex", t("mode_hex", "hex bytes")], ["key", t("mode_key", "a key")]], payloadOf(s));
          mode.setAttribute("aria-label", t("what", "Send"));
          mode.addEventListener("change", function () {
            delete s.text; delete s.hex; delete s.key;
            if (mode.value === "key") s.key = "enter"; else s[mode.value] = "";
            renderSteps();
          });
          li.appendChild(mode);
          if (payloadOf(s) === "key") {
            var key = select(KEYS.map(function (k) { return [k, k]; }), s.key);
            key.setAttribute("aria-label", t("mode_key", "a key"));
            key.addEventListener("change", function () { s.key = key.value; renderSteps(); });
            li.appendChild(key);
            if (s.key === "break") {   // (3.13.0)
              var bms = input("number", s.ms || "", {min: "50", max: "3000", placeholder: t("break_ms", "BREAK length (ms, empty: the mapping’s)"),
                              "aria-label": t("break_ms", "BREAK length (ms, empty: the mapping’s)")});
              bms.addEventListener("input", function () { s.ms = bms.value; });
              li.appendChild(bms);
            }
          } else {
            var m = payloadOf(s);
            var v = payloadField(s[m] || "", {spellcheck: "false", "aria-label": t("what", "Send"), "class": "cmds-grow"});
            v.addEventListener("input", function () { s[m] = payloadIn(v); });
            li.appendChild(v);
            var eol = eolSelect(s.eol || "", true);
            eol.setAttribute("aria-label", t("eol", "Line ending"));
            eol.addEventListener("change", function () { s.eol = eol.value; });
            li.appendChild(eol);
            if (m === "text") {
              var echo = select([["", t("echo_default", "echo: as the sequence")], ["1", t("echo_on", "echo: check")], ["0", t("echo_off", "echo: no")]],
                                s.echo === true ? "1" : s.echo === false ? "0" : "");
              echo.setAttribute("aria-label", t("echo", "Check the echo of each line"));
              echo.addEventListener("change", function () { s.echo = echo.value === "" ? undefined : echo.value === "1"; });
              li.appendChild(echo);
            }
          }
        } else if (s.type === "wait" || s.type === "verify") {
          var pv = input("text", s.regex || s.text || "", {spellcheck: "false", "aria-label": t("step_wait", "wait for"), "class": "cmds-grow"});
          var rx = input("checkbox");
          rx.checked = !!s.regex;
          function upd() {
            delete s.text; delete s.regex;
            if (rx.checked) s.regex = pv.value; else s.text = pv.value;
          }
          pv.addEventListener("input", upd);
          rx.addEventListener("change", upd);
          li.appendChild(pv);
          var rl = el("label", "cmds-inline");
          rl.appendChild(rx);
          rl.appendChild(document.createTextNode(" " + t("regex", "regex")));
          li.appendChild(rl);
          var to = input("number", s.timeout_s !== undefined ? s.timeout_s : "", {min: "0.1", step: "0.1", placeholder: t("timeout", "Wait timeout (s)"), "aria-label": t("timeout", "Wait timeout (s)")});
          to.addEventListener("input", function () { s.timeout_s = to.value === "" ? undefined : to.value; });
          li.appendChild(to);
        } else if (s.type === "line") {   // (3.13.0) a line action of the mapping, or a pattern
          var way = select([["action", t("line_action", "the mapping’s action")], ["set", t("line_set", "these steps")]],
                           typeof s.set === "string" ? "set" : "action");
          way.setAttribute("aria-label", "DTR / RTS");
          way.addEventListener("change", function () {
            delete s.action; delete s.set;
            s[way.value] = "";
            renderSteps();
          });
          li.appendChild(way);
          var lv = input("text", s[way.value] || "", {spellcheck: "false", "class": "cmds-grow", "aria-label": way.selectedOptions[0].textContent,
                         placeholder: way.value === "set" ? "dtr off, rts on, 100 ms, rts off" : ""});
          lv.addEventListener("input", function () { s[way.value] = lv.value; });
          li.appendChild(lv);
        } else {
          var sec = input("number", s.seconds || 0, {min: "0", step: "0.1", "aria-label": t("seconds", "seconds")});
          sec.addEventListener("input", function () { s.seconds = sec.value; });
          li.appendChild(sec);
          li.appendChild(el("span", "muted", t("seconds", "seconds")));
        }
        var note = input("text", s.note || "", {placeholder: t("note", "note"), "aria-label": t("note", "note"), maxlength: "200"});
        note.addEventListener("input", function () { s.note = note.value; });
        li.appendChild(note);
        var up = btn("↑", "", function () { if (i > 0) { state.steps.splice(i - 1, 0, state.steps.splice(i, 1)[0]); renderSteps(); } });
        up.setAttribute("aria-label", t("up", "Move up"));
        var down = btn("↓", "", function () { if (i < state.steps.length - 1) { state.steps.splice(i + 1, 0, state.steps.splice(i, 1)[0]); renderSteps(); } });
        down.setAttribute("aria-label", t("down", "Move down"));
        var rm = btn("✕", "danger", function () { state.steps.splice(i, 1); renderSteps(); });
        rm.setAttribute("aria-label", t("remove", "Remove"));
        li.appendChild(up); li.appendChild(down); li.appendChild(rm);
        return li;
      }
      renderSteps();
      sf.appendChild(btn(t("add_step", "Add a step"), "", function () { state.steps.push({type: "send", text: ""}); renderSteps(); }));
      form.appendChild(sf);
    }
    kind.addEventListener("change", function () { item = collect(); item.kind = kind.value; render(); });
    render();
    body.appendChild(jsonBox);
    var bar = el("div", "btn-group mt-sm");
    bar.appendChild(btn(t("json", "JSON"), "", function () {
      if (jsonBox.hidden) { jsonBox.value = JSON.stringify(collect(), null, 2); jsonBox.hidden = false; }
      else jsonBox.hidden = true;
    }));
    bar.appendChild(btn(t("apply_json", "Use this JSON"), "", function () {
      try { item = JSON.parse(jsonBox.value); } catch (e) { msg.textContent = t("bad_json", "That is not valid JSON."); return; }
      msg.textContent = "";
      kind.value = item.kind || (item.steps ? "sequence" : "command");
      name.value = item.name || "";
      desc.value = item.description || "";
      state.params = (item.params || []).map(function (p) { return Object.assign({}, p); });
      state.steps = (item.steps || []).map(function (s) { return Object.assign({}, s); });
      render();
    }));
    bar.appendChild(btn(t("save", "Save"), "primary", function () {
      var out = collect();
      var req = isNew ? api("POST", "/library", Object.assign({level: where.value, mapping: P.mid}, out))
                      : api("PUT", "/library/" + it.id, out);
      req.then(function (r) {
        if (!r.ok) { msg.textContent = why(r); return; }
        say(t("saved", "Saved."));
        closePane();
        refreshLibrary();
      });
    }));
    if (!isNew) {
      bar.appendChild(btn(t("delete", "Delete"), "danger", function () {
        if (!window.confirm(t("q_delete", "Delete “{0}”?", it.name))) return;
        api("DELETE", "/library/" + it.id).then(function (r) {
          if (!r.ok) { msg.textContent = why(r); return; }
          say(t("deleted", "Deleted."));
          closePane();
          refreshLibrary();
        });
      }));
    }
    body.appendChild(bar);
    body.appendChild(msg);
  }

  // ------------------------------------------------------------ several mappings
  function openBulk(preset) {
    var seqs = allItems().filter(function (it) { return it.kind === "sequence" && !it.problem; });
    var body = pane(t("bulk_title", "Run a sequence on several mappings"));
    if (!seqs.length) { body.appendChild(el("p", "muted", t("bulk_no_seq", "Save a sequence first: a bulk run runs a saved sequence."))); return; }
    var msg = el("p", "err");
    var pick = select(seqs.map(function (s) { return [s.id, s.name]; }), preset ? preset.id : seqs[0].id);
    body.appendChild(field(t("bulk_pick", "Sequence"), pick));
    var maps = el("div", "cmds-maps");
    body.appendChild(el("h4", "", t("bulk_mappings", "Mappings")));
    body.appendChild(maps);
    var table = el("table", "grid cmds-bulk");
    var wrap = el("div", "table-scroll");
    wrap.appendChild(table);
    body.appendChild(wrap);
    var csv = el("textarea");
    csv.rows = 3;
    csv.spellcheck = false;
    body.appendChild(field(t("bulk_csv", "CSV: a header row with “mapping” (id or name) and the parameters, then a row per mapping"), csv));
    var file = input("file", null, {accept: ".csv,text/csv,text/plain"});
    body.appendChild(field(t("bulk_file", "CSV file"), file));
    file.addEventListener("change", function () {
      var f = file.files && file.files[0];
      if (!f) return;
      var rd = new FileReader();
      rd.onload = function () { csv.value = String(rd.result || ""); fill(); };
      rd.readAsText(f);
    });
    csv.addEventListener("paste", function () { setTimeout(function () { if (csv.value.trim()) fill(); }, 0); });
    var filled = "";   // the CSV the table was filled from
    var values = {};   // mapping id -> {param: value}
    var boxes = {};
    function seq() { return seqs.filter(function (s) { return s.id === pick.value; })[0]; }
    function renderTable() {
      clear(table);
      var s = seq(), params = s.params || [];
      var head = el("tr");
      head.appendChild(el("th", "", t("mapping", "Mapping")));
      params.forEach(function (p) { head.appendChild(el("th", "", p.label || p.name)); });
      var thead = el("thead");
      thead.appendChild(head);
      table.appendChild(thead);
      var tb = el("tbody");
      Object.keys(boxes).forEach(function (mid) {
        if (!boxes[mid].checked) return;
        var tr = el("tr");
        tr.appendChild(el("td", "", boxes[mid].getAttribute("data-name")));
        var v = values[mid] || (values[mid] = {});
        params.forEach(function (p) {
          var td = el("td");
          var i = input("text", v[p.name] !== undefined ? v[p.name] : (p.default || ""), {"aria-label": (p.label || p.name), spellcheck: "false"});
          v[p.name] = i.value;
          i.addEventListener("input", function () { v[p.name] = i.value; });
          td.appendChild(i);
          tr.appendChild(td);
        });
        tb.appendChild(tr);
      });
      table.appendChild(tb);
    }
    api("GET", "/mappings").then(function (r) {
      if (!r.ok) { msg.textContent = why(r); return; }
      r.data.mappings.forEach(function (m) {
        var l = el("label", "cmds-inline");
        var c = input("checkbox");
        c.disabled = !m.supported;
        c.setAttribute("data-name", m.name);
        c.checked = m.id === P.mid && m.supported;
        c.addEventListener("change", renderTable);
        boxes[m.id] = c;
        l.appendChild(c);
        l.appendChild(document.createTextNode(" " + m.name));
        maps.appendChild(l);
      });
      renderTable();
    });
    pick.addEventListener("change", function () { values = {}; filled = ""; renderTable(); });
    var results = el("div", "cmds-results");
    var bar = el("div", "btn-group mt-sm");
    // the table from the CSV (`said`: what to say then)
    function fill(said) {
      var text = csv.value, item = pick.value;
      return api("POST", "/targets", {item: item, csv: text}).then(function (r) {
        if (item !== pick.value || text !== csv.value) return;   // (changed meanwhile)
        if (!r.ok) { msg.textContent = why(r); return; }
        msg.textContent = said || "";
        filled = text;
        Object.keys(boxes).forEach(function (k) { boxes[k].checked = false; });
        r.data.targets.forEach(function (x) {
          if (boxes[x.mapping]) { boxes[x.mapping].checked = true; values[x.mapping] = Object.assign({}, x.params); }
        });
        renderTable();
      });
    }
    bar.appendChild(btn(t("bulk_fill", "Fill the table from the CSV"), "", function () { fill(); }));
    bar.appendChild(btn(t("start", "Start"), "primary", function (ev) {
      // a CSV the table does not show yet: it is filled first, for a look before anything
      // is written to a device
      if (csv.value.trim() && csv.value !== filled) {
        ev.target.disabled = true;
        fill(t("bulk_filled", "The table was filled from the CSV: check it, then press Start again.")).then(function () {
          ev.target.disabled = false;
        });
        return;
      }
      var targets = Object.keys(boxes).filter(function (k) { return boxes[k].checked; })
        .map(function (k) { return {mapping: k, params: values[k] || {}}; });
      if (!targets.length) { msg.textContent = t("bulk_none", "Choose at least one mapping."); return; }
      ev.target.disabled = true;
      api("POST", "/run", {item: pick.value, targets: targets}).then(function (r) {
        ev.target.disabled = false;
        if (!r.ok) {
          msg.textContent = why(r);
          if (r.data && r.data.rows) r.data.rows.forEach(function (row) {
            var name = boxes[row.mapping] ? boxes[row.mapping].getAttribute("data-name") : row.mapping;
            msg.appendChild(el("div", "", name + ": " + row.error));
          });
          return;
        }
        msg.textContent = "";
        // (each run has a block of its own; those of runs that ended make room)
        Array.prototype.slice.call(results.children).forEach(function (b) { if (b._ended) results.removeChild(b); });
        var block = el("div", "cmds-run");
        results.insertBefore(block, results.firstChild);
        followBulk(r.data.bulk.id, block);
      });
    }));
    body.appendChild(bar);
    body.appendChild(msg);
    body.appendChild(results);
  }
  // a bulk run in a block of its own, polled until it ends (or the pane is closed); a poll
  // that fails is said above the results, and it goes on, with growing pauses
  function followBulk(bid, box) {
    var note = el("p", "err"), out = el("div"), fails = 0;
    note.hidden = true;
    box.appendChild(note);
    box.appendChild(out);
    function trouble(text) {
      if (note.textContent !== text) note.textContent = text;
      note.hidden = !text;
    }
    function draw(b) {
      var head = el("div", "form-head");
      head.appendChild(el("h4", "", t("bulk_result", "Results")));
      if (b.state === "running") {
        var stop = btn(t("bulk_stop", "Stop all"), "danger", function () {
          api("POST", "/bulks/" + bid + "/stop").then(function (r) { if (!r.ok) trouble(why(r)); });
        });
        stop.id = "cmds-bulk-" + bid + "-stop";
        head.appendChild(stop);
      }
      out.appendChild(head);
      var table = el("table", "grid");
      var tr = el("tr");
      [t("mapping", "Mapping"), t("state", "State"), t("detail", "Detail"), ""].forEach(function (h) { tr.appendChild(el("th", "", h)); });
      var thead = el("thead");
      thead.appendChild(tr);
      table.appendChild(thead);
      var tb = el("tbody");
      b.jobs.forEach(function (j) {
        var row = el("tr");
        row.appendChild(el("td", "", j.mapping_name));
        row.appendChild(stateCell(j));
        row.appendChild(el("td", "", resultText(j)));
        var td = el("td"), link = transcriptLink(j);
        link.id = "cmds-bulk-" + j.id + "-transcript";
        td.appendChild(link);
        row.appendChild(td);
        tb.appendChild(row);
      });
      table.appendChild(tb);
      var wrap = el("div", "table-scroll");
      wrap.appendChild(table);
      out.appendChild(wrap);
    }
    function tick() {
      if (!document.body.contains(box)) return;
      api("GET", "/bulks/" + bid).then(function (r) {
        if (!document.body.contains(box)) return;
        if (!r.ok) {
          fails += 1;
          box._ended = r.status === 404;
          trouble(why(r) + (box._ended ? "" : " " + t("retrying", "No current answer: trying again…")));
          if (!box._ended) setTimeout(tick, Math.min(15000, 1500 * fails));
          return;
        }
        if (fails) trouble("");
        fails = 0;
        var shown = redraw(out, JSON.stringify(r.data), function () { draw(r.data); });
        box._ended = r.data.state !== "running";
        if (!box._ended || !shown) setTimeout(tick, 1500);
      });
    }
    tick();
  }

  // ------------------------------------------------------------ send a file
  function openTransfer() {
    var body = pane(t("transfer_title", "Send a file to {0}", P.name));
    body.appendChild(el("p", "muted", t("transfer_hint", "Start the receiver on the device first (U-Boot: loadx for XMODEM, loady for YMODEM): it waits for the file.")));
    var proto = select([["xmodem", t("proto_xmodem", "XMODEM")], ["xmodem-1k", t("proto_xmodem1k", "XMODEM-1K")],
                        ["ymodem", t("proto_ymodem", "YMODEM")]], "ymodem");
    body.appendChild(field(t("protocol", "Protocol"), proto));
    var file = input("file");
    file.multiple = true;
    body.appendChild(field(t("file", "File"), file));
    var who = el("div", "cmds-writers");
    body.appendChild(who);
    writersBox(who, P.mid);
    var msg = el("p", "err");
    var bar = el("div", "btn-group mt-sm");
    bar.appendChild(btn(t("start", "Start"), "primary", function (ev) {
      var files = Array.prototype.slice.call(file.files || []);
      if (!files.length) { msg.textContent = t("no_file", "Choose a file to send."); return; }
      if (proto.value !== "ymodem") files = files.slice(0, 1);
      var total = files.reduce(function (n, f) { return n + f.size; }, 0);
      var max = Number(load().max_mb || 64) * 1024 * 1024;
      if (total > max) { msg.textContent = t("too_large", "The file is too large (at most {0} MB).", load().max_mb || 64); return; }
      // one file goes as the body itself (the server streams it to its data folder); several
      // (a YMODEM batch) as a form
      var url = base() + "/api/console/transfers?mapping=" + encodeURIComponent(P.mid) + "&protocol=" + encodeURIComponent(proto.value);
      var headers = {"Accept": "application/json", "X-CSRF-Token": csrf()};
      var payload;
      if (files.length === 1) {
        url += "&name=" + encodeURIComponent(files[0].name);
        headers["Content-Type"] = "application/octet-stream";
        payload = files[0];
      } else {
        payload = new FormData();
        files.forEach(function (f) { payload.append("file", f, f.name); });
      }
      ev.target.disabled = true;
      (window.csrfFetch || fetch)(url, {
        method: "POST", credentials: "same-origin", cache: "no-store", body: payload, headers: headers
      }).then(answer, function () { return {ok: false, status: 0, data: null, text: ""}; }).then(function (r) {
        ev.target.disabled = false;
        if (!r.ok) { msg.textContent = why(r); return; }
        say(t("started", "“{0}” started.", r.data.job.title));
        P.open[r.data.job.id] = true;
        closePane();
        poll();
      });
    }));
    body.appendChild(bar);
    body.appendChild(msg);
  }

  // ------------------------------------------------------------ the jobs
  function stateCell(j) {
    var td = el("td");
    td.appendChild(el("span", "state state-job-" + j.state, t("state_" + j.state, j.state)));
    return td;
  }
  function sentText(n) { return tn("progress_sent", "sent {0} time", "sent {0} times", n); }
  function resultText(j) {
    var r = j.result || {};
    if (j.state === "running" || j.state === "queued") return progressText(j);
    var out = "";
    if (r.state && r.state !== "done") {
      out = t("r_" + (r.reason || "failed"), r.reason || "");
      if (typeof r.step === "number") out += " (" + t("at_step", "at step {0}", r.step + 1) + ")";
      if (r.detail) out += ": " + r.detail;
    } else if (j.kind === "transfer" && j.progress) {
      out = t("progress_bytes", "{0} of {1} bytes", j.progress.bytes, j.progress.total);
    } else if (j.kind === "repeat" && j.progress) {
      out = sentText(j.progress.sent);
    }
    if (j.discarded && j.discarded.bytes) out += (out ? " " : "") + tn("discarded", "{0} byte from other writers was discarded.", "{0} bytes from other writers were discarded.",
                                                                                          j.discarded.bytes);
    var refused = ((j.discarded && j.discarded.sources) || []).reduce(function (n, s) {
      return n + (s.breaks || 0) + (s.settings || 0) + (s.messages || 0);
    }, 0);
    if (refused) out += (out ? " " : "") + tn("refused", "{0} request from other writers was refused (MQTT writes, BREAKs, line settings).",
                                              "{0} requests from other writers were refused (MQTT writes, BREAKs, line settings).", refused);
    return out;
  }
  function progressText(j) {
    if (j.kind === "transfer" && j.progress) return t("progress_bytes", "{0} of {1} bytes", j.progress.bytes || 0, j.progress.total || 0);
    if (j.kind === "repeat" && j.progress) {
      return sentText(j.progress.sent || 0)
        + (j.progress.ends_at ? ", " + t("until", "until {0}", clock(j.progress.ends_at)) : "");
    }
    if (typeof j.step === "number" && j.steps_total) return t("progress_step", "step {0} of {1}", j.step + 1, j.steps_total);
    return t("state_" + j.state, j.state);
  }
  function transcriptLink(j) {
    var a = el("a", "", t("transcript", "Transcript"));
    a.href = base() + "/api/console/jobs/" + j.id + "/transcript";
    a.setAttribute("download", "job-" + j.id + ".txt");
    return a;
  }
  // the last jobs, drawn again when one of them changed (redraw); `force`: Details clicked
  function renderJobs(force) {
    var box = P.root.querySelector(".cmds-joblist"), jobs = P.jobs.slice(0, 6);
    if (!box) return;
    var key = JSON.stringify([jobs, jobs.map(function (j) { return !!P.open[j.id]; })]);
    redraw(box, key, function () { drawJobs(box, jobs); }, force);
  }
  function drawJobs(box, jobs) {
    var mine = P;
    if (!jobs.length) { box.appendChild(el("span", "muted", t("no_jobs", "No job ran on this mapping yet."))); return; }
    jobs.forEach(function (j) {
      var row = el("div", "cmd-job"), jid = "cmd-job-" + j.id;
      var top = el("div", "cmd-job-top");
      top.appendChild(el("span", "state state-job-" + j.state, t("state_" + j.state, j.state)));
      top.appendChild(el("strong", "", " " + j.title));
      row.appendChild(top);
      row.appendChild(el("div", "sub", resultText(j)));
      if (j.kind === "transfer" && j.progress && j.progress.total) {
        var bar = el("progress");
        bar.max = j.progress.total;
        bar.value = j.progress.bytes || 0;
        row.appendChild(bar);
      }
      var acts = el("div", "btn-group");
      if (j.state === "running" || j.state === "queued") {
        var stop = btn(t("stop", "Stop"), "danger", function () {
          api("POST", "/jobs/" + j.id + "/stop").then(function (r) { if (!r.ok) say(why(r), true); poll(); });
        });
        stop.id = jid + "-stop";
        acts.appendChild(stop);
      }
      var more = btn(t("details", "Details"), "", function () {
        P.open[j.id] = !P.open[j.id];
        renderJobs(true);
      });
      more.id = jid + "-details";
      more.setAttribute("aria-expanded", P.open[j.id] ? "true" : "false");
      acts.appendChild(more);
      var link = transcriptLink(j);
      link.id = jid + "-transcript";
      acts.appendChild(link);
      row.appendChild(acts);
      if (P.open[j.id]) {
        // (the steps known so far until the answer is there: the list does not jump)
        var det = el("div", "cmd-job-detail");
        row.appendChild(det);
        steps(det, P.steps[j.id]);
        api("GET", "/jobs/" + j.id + "?transcript=0").then(function (r) {
          if (mine !== P) return;
          if (!r.ok) { box._drawn = ""; return; }   // (asked again with the next poll)
          if (!r.data.result || !r.data.result.steps) return;
          P.steps[j.id] = r.data.result.steps;
          clear(det);
          steps(det, r.data.result.steps);
        });
      }
      box.appendChild(row);
    });
  }
  function steps(det, list) {
    if (!list) return;
    var ol = el("ol", "cmds-steps");
    list.forEach(function (s) {
      ol.appendChild(el("li", "step-" + s.state, s.shown + " — " + t("state_" + (s.state === "ok" ? "done" : s.state), s.state)
                                                 + (s.detail ? ": " + s.detail : "")));
    });
    det.appendChild(ol);
  }
  function poll() {
    if (!P) return;
    if (P.timer) clearTimeout(P.timer);
    if (!alive()) { stop(); return; }
    var mine = P;
    api("GET", "/jobs?mapping=" + encodeURIComponent(P.mid)).then(function (r) {
      if (mine !== P || !alive()) return;
      if (r.ok) { P.jobs = r.data.jobs; renderJobs(); }
      var busy = P.jobs.some(function (j) { return j.state === "running" || j.state === "queued"; });
      P.timer = setTimeout(poll, busy ? 1000 : 5000);
    });
  }

  function scan() {
    var root = document.getElementById("console-cmds");
    if (root && !root._cmds) init(root);
    else if (!root && P) stop();
  }
  document.addEventListener("htmx:afterSettle", scan);
  if (document.readyState !== "loading") scan();
  else document.addEventListener("DOMContentLoaded", scan);
})();
