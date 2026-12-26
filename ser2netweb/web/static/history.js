// ser2netweb History tab (the traffic history, #191): a line's sessions, its events
// (filtered, a page at a time, followed live), the header (size, coverage, hash chain,
// recording) and the downloads. One script for every place the tab is (_history.html:
// the dashboard's mapping panel - whose tabs, with the log and the trace files, are
// here too -, the CAN bus page's History tab, /history/<key>). It calls
// /api/history/<key>/... (ser2netweb/web/routes/history.py: the session cookie and, for a
// change, the X-CSRF-Token header); a line of another node, read through this one, its
// data-api path (/api/history/nodes/<node>/<key>: routes/history_nodes.py). Vanilla JS, no
// inline script (CSP); what comes from the server goes into the page with textContent only.
(function () {
  "use strict";

  function base() {
    var m = document.querySelector('meta[name="ser2net-base"]');
    return m ? m.getAttribute("content") : "";
  }
  // what could turn a cell's text around or break it (controls, line separators, bidi
  // controls: a user name, an address, a line event's text) shown as a symbol
  var UNSAFE = /[\u0000-\u001f\u007f-\u009f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g;
  function clean(s) { return String(s).replace(UNSAFE, "\u00b7"); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = clean(text);
    return e;
  }
  function pad(n, w) { n = String(n); while (n.length < (w || 2)) n = "0" + n; return n; }
  // the keyboard in a tab list (WAI-ARIA tabs, as on the CAN bus page): only the chosen tab
  // takes the Tab key's focus; Left / Right go to the tab before / after it (round the
  // ends), Home / End to the first / last, and show it
  function arrowKeys(tabs, choose) {
    tabs.forEach(function (tab, i) {
      tab.addEventListener("keydown", function (e) {
        var j = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 :
                e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : -2;
        if (j === -2) return;
        e.preventDefault();
        var next = tabs[(j + tabs.length) % tabs.length];
        choose(next);
        next.focus();
      });
    });
  }
  // a row's cells get their column's heading as data-label (the cards a narrow window
  // shows the table as: app.css table.stackable), all but the first, which heads the card
  function headings(body) {
    var table = body.closest ? body.closest("table") : null;
    return table ? Array.prototype.map.call(table.querySelectorAll("thead th"), function (th) { return th.textContent; }) : [];
  }
  function label(tr, heads) {
    Array.prototype.forEach.call(tr.children, function (td, i) {
      if (i && heads[i]) td.setAttribute("data-label", heads[i]);
      else if (!i) td.classList.add("col-name");
    });
  }

  // a ns time (a JSON number: exact to well under a µs) as "2026-12-12 19:52:07.123"
  function timeText(ns, utc) {
    var ms = Math.floor(ns / 1e6), d = new Date(ms);
    if (utc) return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) +
      " " + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()) +
      "." + pad(d.getUTCMilliseconds(), 3) + "Z";
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()) + "." +
      pad(d.getMilliseconds(), 3);
  }
  // the value of a datetime-local input for a ns time (to the ms, the next one with `up`:
  // a range "to" a record holds it)
  function toInput(ns, up) {
    var d = new Date(up ? Math.ceil(ns / 1e6) : Math.floor(ns / 1e6));
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()) + "." + pad(d.getMilliseconds(), 3);
  }
  // a datetime-local input's value (this browser's time) as RFC 3339 in UTC, "" for none
  function inputTime(value) {
    if (!value) return "";
    var d = new Date(value);
    return isNaN(d.getTime()) ? "" : d.toISOString();
  }

  var ASK_MS = 20000;   // how long the header and Follow wait for an answer

  function History(root) {
    this.root = root;
    root._history = this;
    this.key = root.getAttribute("data-key");
    this.apiPath = root.getAttribute("data-api") || "/api/history/" + encodeURIComponent(this.key);
    this.kind = root.getAttribute("data-kind");
    this.content = root.getAttribute("data-content") === "1";
    this.admin = root.getAttribute("data-admin") === "1";
    this.modbusMode = root.getAttribute("data-modbus") || "";
    this.page = parseInt(root.getAttribute("data-page"), 10) || 500;
    this.label = root.getAttribute("data-label") || this.key;
    try { this.texts = JSON.parse(root.getAttribute("data-texts") || "{}"); } catch (e) { this.texts = {}; }
    this.view = "sessions";
    this.started = false;
    this.sessionsNext = null;
    this.olderCursor = null;
    this.newerCursor = null;
    this.followCursor = null;
    this.behind = null;
    this.continueAt = null;
    this.events = [];
    this.sessions = {};
    this.busy = false;
    this.seq = 0;          // the newest events call: an older one's answer is left out
    this.applied = null;   // the filters of the events shown (the form may have others typed)
    this.loadFailed = false;
    this.lastHead = 0;
    this.line = null;
    this.bind();
    var self = this;
    this.timer = setInterval(function () { self.tick(); }, 1500);
    this.tick();
  }

  // (a text with a count {0} is [the form for 1, the form for other numbers])
  History.prototype.t = function (key) {
    var s = this.texts[key];
    if (s === undefined) s = key;
    if (Array.isArray(s)) s = s[arguments[1] === 1 ? 0 : 1];
    for (var i = 1; i < arguments.length; i++) s = String(s).split("{" + (i - 1) + "}").join(arguments[i]);
    return s;
  };
  // a text with a count: [the form for 1, the form for other numbers]
  History.prototype.tn = function (key, n) {
    var forms = this.texts[key];
    return String(Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : forms || key).split("{0}").join(n);
  };
  // a mark was set (app.js): the events show it, once they are what is shown
  document.addEventListener("historyMarked", function (e) {
    document.querySelectorAll("[data-history]").forEach(function (root) {
      var h = root._history;
      if (h && h.key === e.detail.key && h.view === "events") h.load("newest", true);
    });
  });
  History.prototype.q = function (sel) { return this.root.querySelector(sel); };
  // Is there a replay to hand a session or a range to? A CAN bus: the page's replay dialog
  // (_can_history_replay.html, operators), whose script opens on any [data-history-replay]
  // with data-from / data-to (ns) or data-session. A mapping: the replay box in the slot
  // (loaded there by _history_replay_mapping.html), which this script reloads with the choice.
  History.prototype.replayable = function () {
    if (!this.content) return false;
    if (this.kind === "can") return !!document.querySelector("[data-history-replay-dialog]");
    return !!this.q('[data-history-slot="replay"] > *');
  };
  History.prototype.replayInSlot = function (opener) {
    var box = this.q('[data-history-slot="replay"] [data-replay]') || this.q('[data-history-slot="replay"] > *');
    if (!box || !window.htmx) return;
    var parts = [], sid = opener.getAttribute("data-session");
    if (sid) parts.push("session=" + encodeURIComponent(sid));
    else {
      if (opener.getAttribute("data-from")) parts.push("from=" + encodeURIComponent(opener.getAttribute("data-from")));
      if (opener.getAttribute("data-to")) parts.push("to=" + encodeURIComponent(opener.getAttribute("data-to")));
    }
    var self = this;
    window.htmx.ajax("GET", base() + "/api/history/" + encodeURIComponent(this.key) + "/replay?" + parts.join("&"),
                     {target: box, swap: "outerHTML"}).then(function () {
      var now = self.q('[data-history-slot="replay"] > *');
      if (now && now.scrollIntoView) now.scrollIntoView({block: "nearest"});
    });
  };
  History.prototype.visible = function () { return this.root.offsetParent !== null; };

  // (`limit`: ms to wait for the answer; a failed call resolves too, app.js 7)
  History.prototype.api = function (method, path, body, limit) {
    return feedback.call(method, base() + this.apiPath + path, body, limit);
  };
  // the header and Follow ask by themselves: while they fail, the tab is marked as not up
  // to date (a line without a history, or a server busy for a moment, is no failure)
  History.prototype.fresh = function (r) {
    if (r.ok) feedback.stale(this.root, false);
    else if (r.status !== 404 && r.status !== 429) feedback.stale(this.root, true);
  };

  History.prototype.notice = function (text, kind) {
    var n = this.q("[data-h-notice]");
    if (!n) return;
    n.className = "banner " + (kind || "warn");
    n.textContent = text || "";
    n.hidden = !text;
  };
  History.prototype.failed = function (r) {
    // (busy and no room said as the page's own texts; the rest as the server says it, in
    // the page's language)
    if (r.status === 429) { this.notice(this.t("busy"), "warn"); return; }
    if (r.status === 507) { this.notice(this.t("no_room"), "error"); return; }
    var why = feedback.why(r);   // ("": an ended session or no answer, said by app.js)
    if (why) this.notice(why, "error");
  };

  History.prototype.size = function (n) {
    var u = this.texts.units || ["B", "KB", "MB", "GB"], i = 0;
    n = Number(n) || 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(n >= 10 ? 0 : 1) : String(n)) + " " + u[i];
  };
  History.prototype.span = function (s) {
    s = Math.max(0, Math.floor(s));
    var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    if (d) return this.t("d", d) + (h ? " " + this.t("h", h) : "");
    if (h) return this.t("h", h) + (m ? " " + this.t("m", m) : "");
    if (m) return this.t("m", m);
    return this.t("s", s % 60);
  };
  History.prototype.utc = function () {
    var c = this.q("[data-h-utc]");
    return !!(c && c.checked);
  };

  // ------------------------------------------------------------ the controls
  History.prototype.bind = function () {
    var self = this;
    var tabs = Array.prototype.slice.call(this.root.querySelectorAll("[data-h-tab]"));
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () { self.show(tab.getAttribute("data-h-tab")); });
    });
    arrowKeys(tabs, function (tab) { self.show(tab.getAttribute("data-h-tab")); });
    var verify = this.q("[data-h-verify]");
    if (verify) verify.addEventListener("click", function () { self.verify(); });
    var more = this.q("[data-h-sessions-more]");
    if (more) more.addEventListener("click", function () { self.loadSessions(true); });
    var filters = this.q("[data-h-filters]");
    if (filters) {
      filters.addEventListener("submit", function (e) { e.preventDefault(); self.load("newest", true); });
      filters.addEventListener("reset", function () {   // (a session row's click loads by itself)
        if (!self.clearing) setTimeout(function () { self.load("newest", true); }, 0);
      });
    }
    var on = function (sel, fn) { var b = self.q(sel); if (b) b.addEventListener("click", fn); };
    on("[data-h-newest]", function () { self.load("newest", true); });
    on("[data-h-older]", function () { self.load("older", true); });
    on("[data-h-newer]", function () { self.load("newer", true); });
    on("[data-h-jump]", function () { self.load("jump", true); });
    on("[data-h-continue-go]", function () { self.load("continue", true); });
    var follow = this.q("[data-h-follow]");
    if (follow) follow.addEventListener("change", function () {
      if (follow.checked) self.load("newest", true);
    });
    var redraw = function () { self.render(); };
    var utc = this.q("[data-h-utc]");
    if (utc) utc.addEventListener("change", function () { self.render(); self.drawSessions(); });
    var showSel = this.q("[data-h-show]");
    if (showSel) showSel.addEventListener("change", redraw);
    var modbus = this.q("[data-h-modbus]");
    if (modbus) modbus.addEventListener("change", function () { self.load("newest", true); });
    var toggle = this.q("[data-h-download-toggle]"), form = this.q("[data-h-download]");
    if (toggle && form) {
      toggle.addEventListener("click", function () {
        form.hidden = !form.hidden;
        toggle.setAttribute("aria-expanded", form.hidden ? "false" : "true");
        self.formatChanged();
      });
      form.addEventListener("submit", function (e) { e.preventDefault(); self.download(); });
      var fmt = this.q("[data-h-format]");
      if (fmt) fmt.addEventListener("change", function () { self.formatChanged(); });
    }
    var limit = this.q("[data-h-limit]");
    if (limit) limit.addEventListener("submit", function (e) { e.preventDefault(); self.saveLimit(); });
    on("[data-h-delete]", function () { self.remove(); });
    on("[data-h-resize]", function () {
      var admin = self.q(".history-admin");
      if (!admin) return;
      admin.open = true;
      var mb = admin.querySelector('input[name="mb"]');
      if (mb) mb.focus();
    });
    // a mapping's replay buttons go to the replay box in the slot (a CAN bus's dialog has
    // its own script, which takes the same buttons)
    this.root.addEventListener("click", function (e) {
      var opener = e.target.closest ? e.target.closest("[data-history-replay]") : null;
      if (!opener || self.kind === "can" || !self.root.contains(opener)) return;
      e.preventDefault();
      self.replayInSlot(opener);
    });
  };

  History.prototype.show = function (view) {
    this.view = view;
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-h-tab]"), function (tab) {
      var on = tab.getAttribute("data-h-tab") === view;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.setAttribute("tabindex", on ? "0" : "-1");
    });
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-h-view]"), function (p) {
      p.hidden = p.getAttribute("data-h-view") !== view;
    });
    if (view === "events" && !this.eventsLoaded) this.load("newest", true);
  };

  History.prototype.tick = function () {
    if (!document.body.contains(this.root)) { clearInterval(this.timer); return; }
    if (!this.visible()) return;
    var now = Date.now();
    if (!this.started) {
      this.started = true;
      this.head();
      this.loadSessions(false);
      return;
    }
    if (now - this.lastHead > 10000) this.head();
    var follow = this.q("[data-h-follow]");
    if (follow && follow.checked && this.view === "events" && !this.busy) this.load("follow");
  };

  // ------------------------------------------------------------ the header
  History.prototype.head = function () {
    var self = this;
    this.lastHead = Date.now();
    return this.api("GET", "", undefined, ASK_MS).then(function (r) {
      self.fresh(r);
      if (!r.ok || !r.data) return;
      var l = self.line = r.data;
      var used = self.q("[data-h-used]");
      if (used) used.textContent = l.off || l.limit === null ? self.t("used_off", self.size(l.used))
        : self.t("used", self.size(l.used), self.size(l.limit));
      var cov = self.q("[data-h-coverage]");
      if (cov) {
        if (l.coverage_s === null || l.coverage_s === undefined) cov.textContent = self.t("coverage_none");
        else {
          cov.textContent = self.t("coverage", self.span(l.coverage_s));
          cov.title = self.t("from_to", timeText(l.oldest, self.utc()), timeText(l.newest, self.utc()));
        }
      }
      self.drawChain(l.chain, l.broken_at);
      // how far back the limit reaches at the rate written so far: short -> a hint (an
      // admin gets the size form next to it)
      var hint = self.q("[data-h-cover-hint]");
      if (hint) {
        var full = l.limit && l.used && l.coverage_s >= 60 ? l.limit * l.coverage_s / l.used : null;
        hint.hidden = !(full !== null && full < 3600 && !l.off);
        if (!hint.hidden) {
          var text = self.q("[data-h-cover-text]");
          if (text) text.textContent = self.t(self.admin ? "cover_hint_admin" : "cover_hint", self.span(full));
        }
      }
      var st = self.q("[data-h-state]");
      if (st) {
        st.className = l.paused ? "tag-warn" : "";
        st.textContent = l.deleted ? self.t("deleted") : l.off ? self.t("off")
          : l.paused ? self.t("paused", l.error || l.paused) : l.recording ? self.t("recording") : self.t("off");
      }
      var form = self.q("[data-h-limit]");
      if (form && !form.dataset.filled) {
        form.dataset.filled = "1";
        var mode = l.off ? "off" : l.own_limit ? "mb" : "default";
        var radio = form.querySelector('input[name="mode"][value="' + mode + '"]');
        if (radio) radio.checked = true;
        if (l.own_limit && !l.off && l.limit_mb) form.querySelector('input[name="mb"]').value = l.limit_mb;
      }
    });
  };
  History.prototype.drawChain = function (status, at) {
    var c = this.q("[data-h-chain]");
    if (!c) return;
    c.className = status === "broken" ? "tag tag-warn" : status === "verified" ? "tag" : "muted";
    c.textContent = status === "verified" ? this.t("chain_verified") : status === "broken"
      ? this.t("chain_broken", at) : status === "empty" ? this.t("chain_empty") : this.t("chain_unknown");
  };
  History.prototype.verify = function () {
    var self = this, c = this.q("[data-h-chain]");
    if (c) { c.className = "muted"; c.textContent = this.t("chain_checking"); }
    return this.api("GET", "/verify").then(function (r) {
      if (!r.ok || !r.data) { self.failed(r); self.drawChain(null); return; }
      self.drawChain(r.data.status, r.data.broken_at);
      if (r.data.status === "broken" && r.data.problem) self.notice(r.data.problem, "error");
    });
  };

  // ------------------------------------------------------------ sessions
  History.prototype.loadSessions = function (more) {
    var self = this, seq = this.sessionsSeq = (this.sessionsSeq || 0) + 1, btn = this.q("[data-h-sessions-more]");
    if (btn) btn.disabled = true;
    var path = "/sessions?limit=100" + (more && this.sessionsNext ? "&cursor=" + encodeURIComponent(this.sessionsNext) : "");
    return this.api("GET", path).then(function (r) {
      if (seq !== self.sessionsSeq) return;
      if (btn) btn.disabled = false;
      if (!r.ok || !r.data) { self.failed(r); return; }
      self.sessionRows = (more ? self.sessionRows || [] : []).concat(r.data.sessions || []);
      self.sessionsNext = r.data.next;
      self.drawSessions();
    });
  };
  History.prototype.drawSessions = function () {
    var body = this.q("[data-h-sessions]"), self = this;
    if (!body) return;
    var rows = this.sessionRows || [], heads = headings(body);
    body.textContent = "";
    if (!rows.length) {
      var tr = el("tr", "empty"), td = el("td", "muted", this.t("none_sessions"));
      td.colSpan = 9; tr.appendChild(td); body.appendChild(tr);
    }
    var utc = this.utc();
    rows.forEach(function (s) {
      var tr = el("tr", "history-session" + (s.open ? " open" : ""));
      tr.tabIndex = 0;
      tr.title = self.t("session_of", s.sid);
      var cells = [
        ["mono", "#" + s.sid], ["", s.kind || ""], ["", self.userText(s) || "—"], ["mono", s.peer || "—"],
        ["mono nowrap", s.opened ? timeText(s.opened, utc) : self.t("not_kept")],
        ["mono nowrap", s.open ? self.t("open") : s.closed ? timeText(s.closed, utc) : "—"],
        ["nowrap", s.duration_s !== null && s.duration_s !== undefined ? self.span(s.duration_s) : "—"],
        // (a CAN bus counts frames, a mapping bytes)
        ["mono nowrap", self.kind === "can" || (s.bytes_in === undefined && s.bytes_out === undefined)
          ? (s.frames_in !== undefined || s.frames_out !== undefined ? (s.frames_in || 0) + " / " + (s.frames_out || 0) : "—")
          : self.size(s.bytes_in || 0) + " / " + self.size(s.bytes_out || 0)],
        ["", s.reason || ""]
      ];
      cells.forEach(function (c) { tr.appendChild(el("td", c[0], c[1])); });
      if (self.replayable()) {
        var rb = el("button", "btn sm h-replay", self.t("replay"));
        rb.type = "button";
        rb.setAttribute("data-history-replay", "");
        rb.setAttribute("data-session", String(s.sid));
        rb.addEventListener("keydown", function (e) { e.stopPropagation(); });
        tr.lastChild.appendChild(document.createTextNode(" "));
        tr.lastChild.appendChild(rb);
      }
      label(tr, heads);
      var go = function (e) {
        if (e && e.target && e.target.closest && e.target.closest("[data-history-replay]")) return;
        self.sessionEvents(s.sid);
      };
      tr.addEventListener("click", go);
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter") go(); });
      body.appendChild(tr);
    });
    var more = this.q("[data-h-sessions-more]");
    if (more) more.hidden = !this.sessionsNext;
  };
  History.prototype.sessionEvents = function (sid) {
    var f = this.q("[data-h-filters]");
    if (f) {
      this.clearing = true;
      f.reset();
      this.clearing = false;
      var inp = f.querySelector('input[name="session"]');
      if (inp) inp.value = sid;
    }
    this.eventsLoaded = true;   // (loaded here, not by show())
    this.show("events");
    this.load("newest", true);
  };

  // ------------------------------------------------------------ events
  History.prototype.query = function () {
    var f = this.q("[data-h-filters]"), parts = [];
    var add = function (k, v) { if (v !== "" && v !== null && v !== undefined) parts.push(k + "=" + encodeURIComponent(v)); };
    if (f) {
      add("from", inputTime(f.elements.from && f.elements.from.value));
      add("to", inputTime(f.elements.to && f.elements.to.value));
      ["session", "dir", "type", "q", "qhex", "can_id", "can_mask"].forEach(function (k) {
        if (f.elements[k]) add(k, f.elements[k].value.trim());
      });
    }
    return parts;
  };
  History.prototype.modbus = function () {
    if (this.modbusMode === "always") return "1";
    var c = this.q("[data-h-modbus]");
    return c && c.checked ? "1" : "0";
  };
  // `user`: a button of the view (Follow's calls and the reload after a deletion are not:
  // what the notice says stays then). The filters of the form apply with a new view (Apply,
  // Clear, Newest, Go, a session); paging and Follow go on with those of the events shown.
  History.prototype.load = function (mode, user) {
    var self = this, order = "desc", cursor = null;
    var filters = user && (mode === "newest" || mode === "jump") || !this.applied ? this.query() : this.applied;
    var parts = filters.slice(), status = this.q("[data-h-status]");
    var f = this.q("[data-h-filters]");
    if (mode === "older") cursor = this.olderCursor;
    else if (mode === "newer") { order = "asc"; cursor = this.newerCursor; }
    else if (mode === "follow") { order = "asc"; cursor = this.followCursor; }
    else if (mode === "continue") { order = this.continueOrder; cursor = this.continueAt; }
    else if (mode === "jump") {
      order = "asc";
      var at = inputTime(f && f.elements.jump && f.elements.jump.value);
      if (at) parts = parts.filter(function (p) { return p.indexOf("from=") !== 0; }).concat(["from=" + encodeURIComponent(at)]);
    }
    var asked = parts.slice();
    if ((mode === "older" || mode === "newer") && !cursor) {
      if (this.events.length) {
        if (status) status.textContent = this.t(mode === "older" ? "none_older" : "none_newer");
        return;
      }
      // (nothing shown: from the end, or from where a jump found nothing)
      if (mode === "newer" && this.jumped) parts = this.jumped.slice();
    }
    var seq = ++this.seq;
    if (mode !== "follow") { var follow = this.q("[data-h-follow]"); if (follow && mode !== "newest") follow.checked = false; }
    parts.push("order=" + order, "limit=" + this.page);
    if (cursor) parts.push("cursor=" + encodeURIComponent(cursor));
    if (this.content && this.kind === "mapping") parts.push("text=1", "modbus=" + this.modbus());
    this.busy = true;
    if (status && mode !== "follow") status.textContent = this.t("loading");
    return this.api("GET", "/events?" + parts.join("&"), undefined, mode === "follow" ? ASK_MS : 0).then(function (r) {
      if (seq !== self.seq) return;   // another call was made since: its answer is the one to show
      self.busy = false;
      if (mode === "follow") self.fresh(r);
      if (!r.ok || !r.data) {
        if (mode === "follow") return;
        if (status) status.textContent = "";
        self.loadFailed = true;
        self.eventsLoaded = !!self.applied;   // (nothing shown yet: the tab asks again when chosen)
        self.failed(r);
        return;
      }
      if (mode !== "follow" && (user || self.loadFailed)) { self.notice(""); self.loadFailed = false; }
      self.eventsLoaded = true;
      self.applied = filters;
      var d = r.data, evs = d.events || [];
      Object.keys(d.sessions || {}).forEach(function (k) { self.sessions[k] = d.sessions[k]; });
      if (order === "desc") evs = evs.slice().reverse();
      var nos = evs.map(function (e) { return e.no; });
      var lo = nos.length ? Math.min.apply(null, nos) : null, hi = nos.length ? Math.max.apply(null, nos) : null;
      if (mode === "follow") {
        // a full page: the line brings more than Follow shows; it would fall further
        // behind for good, so it jumps to the newest page and says how much it skipped
        if (!d.complete && (d.full || evs.length >= self.page) && hi !== null) {
          self.behind = hi;
          self.load("newest");
          return;
        }
        if (evs.length) {
          self.events = self.events.concat(evs);
          if (self.events.length > 4 * self.page) self.events = self.events.slice(-4 * self.page);
          self.newerCursor = String(hi);
        }
        self.followCursor = d.next || (d.last !== null && d.last !== undefined ? String(d.last) : self.followCursor);
        if (evs.length) { self.render(true); self.rangeButton(); }
        return;
      }
      var cut = !d.complete && !d.full && evs.length < self.page && d.next;
      // nothing older or newer (so far): the events shown stay, and so does where they end
      var kept = !evs.length && self.events.length && (mode === "older" || mode === "newer" || mode === "continue");
      if (!kept) self.events = evs;
      if (mode === "jump") self.jumped = asked;
      else if (mode !== "newer" || evs.length) self.jumped = null;
      if (kept) {
        if (cut && order === "desc") self.olderCursor = d.next;
        else if (cut) self.newerCursor = d.next;
      } else if (order === "desc") {
        self.olderCursor = d.next || null;
        self.newerCursor = hi !== null ? String(hi) : (cursor || null);
        self.followCursor = mode === "newest" ? (hi !== null ? String(hi) : (d.last !== null && d.last !== undefined ? String(d.last) : null)) : self.followCursor;
      } else {
        self.newerCursor = d.next || (hi !== null ? String(hi) : cursor);
        self.olderCursor = lo !== null ? String(lo) : null;
      }
      // a search cut short by the time limit (or ended by a newer one): where to go on
      var cont = self.q("[data-h-continue]");
      if (cont) {
        cont.hidden = !cut;
        if (cut) {
          self.continueAt = d.next;
          self.continueOrder = order;
          self.q("[data-h-continue-text]").textContent = d.cancelled ? self.t("search_replaced") : self.t("searched", d.next);
        }
      }
      if (status) status.textContent = !kept ? self.tn("shown", evs.length)
        : cut ? "" : self.t(order === "desc" ? "none_older" : "none_newer");
      if (mode === "newest" && self.behind !== null) {
        if (lo !== null && lo > self.behind + 1) self.notice(self.t("follow_skipped", lo - self.behind - 1));
        self.behind = null;
      }
      if (kept) return;
      self.rangeButton();
      self.render(mode === "newest");
    });
  };

  // "Replay this range": the times of the events shown (ms, as ns text: a JSON number
  // can't hold every ns, so the range is widened to whole ms)
  History.prototype.rangeButton = function () {
    var b = this.q("[data-h-replay-range]");
    if (!b) return;
    var evs = this.events || [];
    b.hidden = !(evs.length && this.replayable());
    if (b.hidden) return;
    var lo = Math.min.apply(null, evs.map(function (e) { return e.ts; }));
    var hi = Math.max.apply(null, evs.map(function (e) { return e.ts; }));
    b.setAttribute("data-from", String(Math.floor(lo / 1e6)) + "000000");
    b.setAttribute("data-to", String(Math.floor(hi / 1e6) + 1) + "000000");
  };

  // a mark's "Show from here" / "to here": its time in the filters, applied (a "to" before
  // the "from" there, or the other way round, takes the other's place)
  History.prototype.range = function (which, ns) {
    var f = this.q("[data-h-filters]");
    if (!f) return;
    f.elements[which].value = toInput(ns, which === "to");
    var a = f.elements.from, b = f.elements.to;
    if (a.value && b.value && new Date(a.value) > new Date(b.value)) f.elements[which === "to" ? "from" : "to"].value = "";
    this.load("newest", true);
  };

  History.prototype.dirText = function (e) {
    return {"to": "▶", "from": "◀", "A>B": "A→B", "B>A": "B→A"}[e.dir] || "";
  };
  // How a user acted, next to its name: its auth (local account, LDAP, SSO, no sign-in, API
  // token, cluster node; an assistant token's is "AI: <its name>") and, for a cluster peer's call,
  // via (the node). So an account named
  // like a cluster call ("ali (via hub)") or like a token is told apart from one.
  History.prototype.actor = function (o) {
    if (!o || !o.auth) return "";
    var auths = this.texts.auths || {}, parts = [auths[o.auth] || o.auth];
    if (o.assistant) parts = [this.t("assistant", o.assistant)];
    if (o.via) parts.push(this.t("via", o.via));
    return "[" + parts.join(", ") + "]";
  };
  History.prototype.userText = function (o) {
    var tag = this.actor(o);
    return (o && o.user ? o.user : "") + (o && o.user && tag ? " " : "") + tag;
  };
  History.prototype.who = function (sid) {
    if (!sid) return this.t("device");
    var s = this.sessions[String(sid)];
    if (!s) return "#" + sid;
    return "#" + sid + " " + [this.userText(s), s.peer].filter(function (x) { return x; }).join(" ");
  };
  History.prototype.attrsText = function (a) {
    return Object.keys(a || {}).filter(function (k) {
      return k !== "what" && k !== "user" && k !== "auth" && k !== "via" && k !== "assistant" && k !== "mono_ns";
    }).map(function (k) {
      var v = a[k];
      return k + "=" + (typeof v === "object" ? JSON.stringify(v) : String(v));
    }).join(" ");
  };
  History.prototype.modbusText = function (m) {
    var t = this, parts = [(m.proto || "").toUpperCase()];
    if (m.tid !== undefined) parts.push(t.t("mb_tid") + " " + m.tid);
    if (m.unit !== undefined) parts.push(t.t("mb_unit") + " " + m.unit);
    if (m.fc) parts.push(t.t("mb_fc") + pad(m.fc) + " " + (m.function || ""));
    if (m.kind === "exception") parts.push(t.t("mb_exception") + " " + pad(m.exception) + " " + (m.exception_text || ""));
    else {
      parts.push(m.kind === "request" ? t.t("mb_request") : t.t("mb_response"));
      if (m.address !== undefined) parts.push(t.t("mb_addr") + " " + m.address);
      if (m.count !== undefined) parts.push(t.t("mb_count") + " " + m.count);
      if (m.value !== undefined) parts.push(t.t("mb_value") + " " + m.value);
      if (m.values && m.values.length) parts.push(t.t("mb_values") + " " + m.values.slice(0, 32).join(" ") + (m.values.length > 32 ? " …" : ""));
    }
    if (m.crc === "bad") parts.push(t.t("mb_crc_bad") + " (" + m.crc_got + " ≠ " + m.crc_want + ")");
    if (m.error) parts.push("(" + m.error + ")");
    if (typeof m.rtt_ms === "number") parts.push(t.t("mb_rtt", m.rtt_ms.toFixed(1)));
    return parts.join(" · ");
  };
  History.prototype.hexText = function (hex) {
    return hex.replace(/(..)(?!$)/g, "$1 ");
  };
  History.prototype.canText = function (e) {
    var id = e.can_id >>> 0, ext = (id & 0x80000000) !== 0;
    var shown = ext ? pad((id & 0x1FFFFFFF).toString(16).toUpperCase(), 8) + "x" : pad((id & 0x7FF).toString(16).toUpperCase(), 3);
    // (a remote request has no data: the length it asks for)
    var rtr = (id & 0x40000000) !== 0, n = rtr && e.can_len !== undefined ? e.can_len : e.len;
    return shown + " [" + n + "] " + (rtr ? "RTR" : this.hexText(e.hex || "").toUpperCase()) + (e.result && e.result !== "ok" ? " (" + e.result + ")" : "");
  };

  History.prototype.render = function (toBottom) {
    var body = this.q("[data-h-events]"), self = this;
    if (!body) return;
    var utc = this.utc(), show = (this.q("[data-h-show]") || {}).value || "both";
    var cols = 5;
    body.textContent = "";
    if (!this.events.length) {
      var tr0 = el("tr", "empty"), td0 = el("td", "muted", this.t("none_events"));
      td0.colSpan = cols; tr0.appendChild(td0); body.appendChild(tr0);
      return;
    }
    var frag = document.createDocumentFragment(), heads = headings(body);
    this.events.forEach(function (e) {
      var data = e.dir !== undefined, tr = el("tr", "h-ev h-" + e.type);
      tr.appendChild(el("td", "mono nowrap", timeText(e.ts, utc)));
      tr.appendChild(el("td", "mono", self.who(e.sid)));
      var dir = el("td", "mono h-dir", data ? self.dirText(e) : "");
      if (data) dir.title = (self.texts.kinds || {})[e.dir] || e.dir;
      tr.appendChild(dir);
      tr.appendChild(el("td", "mono", data ? e.len : ""));
      var c = el("td", "mono h-content");
      if (data && self.content) {
        // (3.13.0: the adapter's copy of what was sent, not the device's output)
        if (e.meta && e.meta.echo) c.appendChild(el("div", "h-echo muted", self.t("echo")));
        if (e.type === "can_rx" || e.type === "can_tx") c.appendChild(el("div", "", self.canText(e)));
        else {
          if (show !== "text") c.appendChild(el("div", "h-hex", self.hexText(e.hex || "")));
          if (show !== "hex" && e.text !== undefined) c.appendChild(el("div", "h-text", e.text));
        }
        (e.modbus || []).forEach(function (m) {
          c.appendChild(el("div", "h-modbus" + (m.crc === "bad" || m.kind === "exception" ? " bad" : ""), self.modbusText(m)));
        });
      } else if (data) {
        c.appendChild(el("span", "muted", (self.texts.kinds || {})[e.dir] || e.dir));
      } else {
        var a = e.attrs || {}, what = (self.texts.types || {})[e.type] || e.type;
        if (e.type === "line_event") what = a.what || what;
        var isMark = e.type === "line_event" && a.what === "mark";   // (3.13.0)
        if (isMark) {
          what = self.t("mark") + ": " + (a.text || "");
          a = Object.assign({}, a);
          delete a.text;
          if (a.mark) { a.id = a.mark; delete a.mark; }
          tr.classList.add("h-marked");
        }
        if (e.type === "gap") {
          var n = ["bytes", "frames", "records"].filter(function (u) { return a[u]; }).map(function (u) { return self.tn("gap_" + u, a[u]); }).join(", ");
          var why = a.why ? (self.texts.gap_whys || {})[a.why] || a.why : "";
          what = self.t("gap", n || why || "?") + (n && why ? " (" + why + ")" : "");
        }
        c.appendChild(el("strong", "", what));
        var by = e.type === "gap" ? "" : self.userText(a);
        if (by) c.appendChild(el("span", "h-user", " " + by));
        var rest = self.attrsText(e.type === "gap" ? {} : a);
        if (rest) c.appendChild(el("span", "muted", " " + rest));
        if (isMark) [["from", "mark_from"], ["to", "mark_to"]].forEach(function (k) {
          var b = el("button", "btn sm h-mark-" + k[0], self.t(k[1]));
          b.type = "button";
          b.addEventListener("click", function () { self.range(k[0], e.ts); });
          c.appendChild(document.createTextNode(" "));
          c.appendChild(b);
        });
      }
      tr.appendChild(c);
      label(tr, heads);
      frag.appendChild(tr);
    });
    body.appendChild(frag);
    var scroll = this.q("[data-h-scroll]");
    if (toBottom && scroll) scroll.scrollTop = scroll.scrollHeight;
  };

  // ------------------------------------------------------------ downloads, settings
  History.prototype.formatChanged = function () {
    var fmt = (this.q("[data-h-format]") || {}).value, field = this.q("[data-h-content-field]");
    if (field) field.hidden = !(fmt === "text" && this.kind === "mapping");
  };
  History.prototype.download = function () {
    var form = this.q("[data-h-download]"), parts = this.query();
    var fmt = form.elements.format.value;
    parts.unshift("format=" + encodeURIComponent(fmt));
    if (fmt === "raw") parts = parts.filter(function (p) { return /^(format|from|to)=/.test(p); });
    else if (/^sessions-/.test(fmt)) parts = parts.filter(function (p) { return /^(format|from|to|session)=/.test(p); });
    if (form.elements.gzip.checked) parts.push("gzip=1");
    if (form.elements.utc.checked) parts.push("utc=1");
    if (form.elements.content && fmt === "text") parts.push("content=" + encodeURIComponent(form.elements.content.value));
    if (this.kind === "mapping") parts.push("modbus=" + encodeURIComponent(this.modbus()));
    // HEAD first (the same checks, nothing made, not audited): a refusal (busy, no room, a
    // range too big for BLF) is said here and the tab stays as it is, instead of the
    // browser leaving it for the answer's JSON
    var self = this, path = "/export?" + parts.join("&");
    this.notice("");
    return this.api("HEAD", path).then(function (r) {
      if (r.ok) {
        // (this site's own path, never another site's or another kind of address)
        var api = self.apiPath;
        if (!/^\/(?![\/\\])/.test(api)) { self.notice(self.t("failed", 0), "error"); return; }
        window.location.href = window.location.origin + base() + api + path;
        return;
      }
      if (r.status === 429) { self.notice(self.t("busy"), "warn"); return; }
      if (r.status === 507) { self.notice(self.t("no_room"), "error"); return; }
      if (r.status === 400 || r.status === 501) {
        // (why: in a GET's answer, refused as the HEAD was, before anything is made)
        return self.api("GET", path).then(function (g) { self.failed(g.ok ? r : g); });
      }
      self.failed(r);
    });
  };
  History.prototype.saveLimit = function () {
    var self = this, form = this.q("[data-h-limit]");
    var mode = (form.querySelector('input[name="mode"]:checked') || {}).value;
    var body = mode === "off" ? {off: true} : mode === "mb" ? {mb: parseInt(form.elements.mb.value, 10)} : {};
    return this.api("PUT", "/settings", body).then(function (r) {
      if (!r.ok) { self.failed(r); return; }
      self.notice(self.t("saved"), "ok");
      self.head();
    });
  };
  History.prototype.remove = function () {
    var self = this;
    if (!window.confirm(this.t("confirm_delete", this.label))) return;
    return this.api("DELETE", "").then(function (r) {
      if (!r.ok || !r.data) { self.failed(r); return; }
      self.notice(r.data.done === "deleted" ? self.t("deleted_done") : self.t("cleared_done"), "ok");
      self.head();
      if (r.data.done !== "deleted") {
        self.loadSessions(false);
        if (self.eventsLoaded) self.load("newest");
        return;
      }
      // (the line is gone too: there is nothing left to ask for)
      self.seq++;
      self.sessionsSeq = (self.sessionsSeq || 0) + 1;
      self.busy = false;
      self.sessionRows = self.events = [];
      self.sessionsNext = self.olderCursor = self.newerCursor = self.followCursor = null;
      self.drawSessions();
      self.render();
      self.rangeButton();
      var status = self.q("[data-h-status]"), cont = self.q("[data-h-continue]");
      if (status) status.textContent = "";
      if (cont) cont.hidden = true;
    });
  };

  // ------------------------------------------------------------ a mapping's History panel
  // (_history_panel.html, in the dashboard's #form-panel): its tabs, the traffic history
  // (the History above), the log and the trace files. A tab's panel with an hx-get (the
  // log's, the trace files') is loaded when it is shown until a load has worked: a load
  // that failed (the mapping deleted meanwhile, a server error, no connection: htmx swaps
  // nothing then) says so in the tab instead of "Loading…", and choosing the tab again
  // tries once more (app.js says why in its alert). When a loaded tab is shown again,
  // what it shows that refreshes itself (the log: "mhShow") is refreshed at once - not
  // while it is hidden (app.js 1d). What belongs to one tab only (data-mh-only: "Open on
  // a page of its own" is the traffic history's) is shown with that tab.
  function mappingTabs(list) {
    var tabs = Array.prototype.slice.call(list.querySelectorAll('[role="tab"]'));
    var scope = list.parentNode;
    tabs.forEach(function (tab) {
      var panel = document.getElementById(tab.getAttribute("aria-controls"));
      if (!panel || !panel.hasAttribute("hx-get")) return;
      // (its own load only: the log's refreshes inside it bubble up to it too)
      panel.addEventListener("htmx:afterRequest", function (e) {
        if (e.target !== panel) return;
        var d = e.detail || {}, xhr = d.xhr;
        var ok = d.successful !== undefined ? d.successful
                                            : !!xhr && xhr.status >= 200 && xhr.status < 400;
        if (ok) { panel.setAttribute("data-mh-loaded", ""); return; }
        panel.textContent = "";
        panel.appendChild(el("p", "banner error", list.getAttribute("data-failed") || ""))
             .setAttribute("data-mh-failed", "");
      });
    });
    function choose(tab) {
      var key = tab.getAttribute("data-mh-tab");
      tabs.forEach(function (x) {
        var on = x === tab, p = document.getElementById(x.getAttribute("aria-controls"));
        x.setAttribute("aria-selected", on ? "true" : "false");
        x.tabIndex = on ? 0 : -1;
        if (p) p.hidden = !on;
      });
      Array.prototype.forEach.call(scope.querySelectorAll("[data-mh-only]"), function (n) {
        n.hidden = n.getAttribute("data-mh-only") !== key;
      });
      var panel = document.getElementById(tab.getAttribute("aria-controls"));
      if (!panel || !window.htmx) return;
      if (panel.hasAttribute("hx-get") && !panel.hasAttribute("data-mh-loaded")) {
        window.htmx.trigger(panel, "mhLoad");   // (loaded: its htmx:afterRequest above)
      } else {
        Array.prototype.forEach.call(panel.querySelectorAll('[hx-trigger*="mhShow"]'), function (x) {
          window.htmx.trigger(x, "mhShow");
        });
      }
    }
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () { choose(tab); });
    });
    arrowKeys(tabs, choose);
  }

  // ------------------------------------------------------------ start
  function scan(scope) {
    scope = scope || document;
    var found = Array.prototype.slice.call(scope.querySelectorAll ? scope.querySelectorAll("[data-history]") : []);
    if (scope.matches && scope.matches("[data-history]")) found.unshift(scope);
    found.forEach(function (root) {
      if (root.dataset.historyBound) return;
      root.dataset.historyBound = "1";
      new History(root);
    });
    var lists = Array.prototype.slice.call(scope.querySelectorAll ? scope.querySelectorAll("[data-mh-tabs]") : []);
    if (scope.matches && scope.matches("[data-mh-tabs]")) lists.unshift(scope);
    lists.forEach(function (list) {
      if (list.dataset.mhBound) return;
      list.dataset.mhBound = "1";
      mappingTabs(list);
    });
  }
  document.addEventListener("DOMContentLoaded", function () {
    scan(document);
    // the dashboard's panel (#form-panel) gets the tab with htmx
    document.body.addEventListener("htmx:load", function (e) { scan(e.target); });
  });
})();
