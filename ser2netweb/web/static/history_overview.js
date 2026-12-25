// ser2netweb History overview (#204, /history: templates/history_overview.html): every line
// of every node (this one, the LAN cluster's, the remote nodes of Fleet updates) from
// /api/history/overview, and a search of their sessions from /api/history/search
// (ser2netweb/web/routes/history_nodes.py). A line opens its History tab: this node's at
// /history/<key>, another node's at /history/nodes/<node>/<key> (read through this one).
// Vanilla JS, no inline script (CSP); what comes from the server goes into the page with
// textContent only.
(function () {
  "use strict";

  function base() {
    var m = document.querySelector('meta[name="ser2net-base"]');
    return m ? m.getAttribute("content") : "";
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function pad(n, w) { n = String(n); while (n.length < (w || 2)) n = "0" + n; return n; }
  function timeText(ns) {
    var d = new Date(Math.floor(ns / 1e6));
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function inputTime(value) {
    if (!value) return "";
    var d = new Date(value);
    return isNaN(d.getTime()) ? "" : d.toISOString();
  }
  function heads(body) {
    var table = body.closest ? body.closest("table") : null;
    return table ? Array.prototype.map.call(table.querySelectorAll("thead th"), function (th) { return th.textContent; }) : [];
  }
  function label(tr, names) {
    Array.prototype.forEach.call(tr.children, function (td, i) {
      if (i && names[i]) td.setAttribute("data-label", names[i]);
      else if (!i) td.classList.add("col-name");
    });
  }

  function Overview(root) {
    this.root = root;
    try { this.texts = JSON.parse(root.getAttribute("data-texts") || "{}"); } catch (e) { this.texts = {}; }
    var self = this;
    var refresh = root.querySelector("[data-ho-refresh]");
    if (refresh) refresh.addEventListener("click", function () { self.load(); });
    var form = root.querySelector("[data-ho-search]");
    if (form) {
      form.addEventListener("submit", function (e) { e.preventDefault(); self.search(); });
      form.addEventListener("reset", function () {
        setTimeout(function () { self.drawResults(null); }, 0);
      });
    }
    this.load();
  }
  // (a text with a count {0} is [the form for 1, the form for other numbers])
  Overview.prototype.t = function (key) {
    var s = this.texts[key];
    if (s === undefined) s = key;
    if (Array.isArray(s)) s = s[arguments[1] === 1 ? 0 : 1];
    for (var i = 1; i < arguments.length; i++) s = String(s).split("{" + (i - 1) + "}").join(arguments[i]);
    return s;
  };
  // a text with a count: [the form for 1, the form for other numbers]
  Overview.prototype.tn = function (key, n) {
    var forms = this.texts[key];
    return String(Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : forms || key).split("{0}").join(n);
  };
  // a node that can't be read now, as a sentence (old, forbidden, unreachable, busy, error);
  // why it doesn't answer only where there is a reason to say (an admin's, of a remote node:
  // of a cluster node all that is known is that it doesn't)
  Overview.prototype.nodeNote = function (n) {
    var key = {old: "old", forbidden: "forbidden", unreachable: "unreachable", busy: "busy"}[n.status] || "error";
    if (key === "unreachable" && (n.kind !== "remote" || !n.detail)) key = "down";
    if (key === "error" && !n.detail) key = "unread";
    return this.t(key, n.name, n.detail);
  };
  Overview.prototype.size = function (n) {
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0;
    n = Number(n) || 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(n >= 10 ? 0 : 1) : String(n)) + " " + u[i];
  };
  Overview.prototype.span = function (s) {
    s = Math.max(0, Math.floor(s));
    var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    if (d) return this.t("d", d) + (h ? " " + this.t("h", h) : "");
    if (h) return this.t("h", h) + (m ? " " + this.t("m", m) : "");
    if (m) return this.t("m", m);
    return this.t("s", s % 60);
  };
  Overview.prototype.get = function (path) {
    return feedback.call("GET", base() + path);
  };
  Overview.prototype.lineHref = function (node, key) {
    return base() + (node.kind === "self" ? "/history/" + encodeURIComponent(key)
      : "/history/nodes/" + encodeURIComponent(node.node) + "/" + encodeURIComponent(key));
  };
  Overview.prototype.nodeTag = function (kind) {
    return kind === "self" ? this.t("this_node") : kind === "peer" ? this.t("cluster") : this.t("remote");
  };

  // ------------------------------------------------------------ the lines
  Overview.prototype.load = function () {
    var self = this;
    return this.get("/api/history/overview").then(function (r) {
      var body = self.root.querySelector("[data-ho-lines]");
      if (!r.ok || !r.data) {
        body.textContent = "";
        // (an ended session, no answer: said in the feedback area)
        var tr = el("tr", "empty"), td = el("td", "muted", feedback.why(r) || "—");
        td.colSpan = 7; tr.appendChild(td); body.appendChild(tr);
        return;
      }
      self.draw(r.data.nodes || []);
    });
  };
  Overview.prototype.draw = function (nodes) {
    var self = this, body = this.root.querySelector("[data-ho-lines]");
    var notes = this.root.querySelector("[data-ho-notes]"), names = heads(body);
    body.textContent = "";
    notes.textContent = "";
    var count = 0;
    nodes.forEach(function (n) {
      if (n.status !== "ok") notes.appendChild(el("li", "tag-warn", self.nodeNote(n)));
      (n.lines || []).forEach(function (l) {
        count++;
        var tr = el("tr", l.deleted ? "deleted" : "");
        var name = el("td"), a = el("a", "", l.label || l.key);
        a.href = self.lineHref(n, l.key);
        name.appendChild(a);
        if (l.deleted) { name.appendChild(document.createTextNode(" ")); name.appendChild(el("span", "tag tag-warn", self.t("deleted"))); }
        tr.appendChild(name);
        var node = el("td", "", n.name + " ");
        node.appendChild(el("span", "tag", self.nodeTag(n.kind)));
        tr.appendChild(node);
        tr.appendChild(el("td", "", l.kind === "can" ? self.t("can") : self.t("mapping")));
        tr.appendChild(el("td", "mono nowrap", l.off || l.limit === null || l.limit === undefined
          ? self.t("used_off", self.size(l.used)) : self.t("used", self.size(l.used), self.size(l.limit))));
        tr.appendChild(el("td", "nowrap", l.coverage_s === null || l.coverage_s === undefined
          ? self.t("coverage_none") : self.t("coverage", self.span(l.coverage_s))));
        var chain = el("td", l.chain === "broken" ? "tag-warn" : "", l.chain === "verified" ? self.t("chain_verified")
          : l.chain === "broken" ? self.t("chain_broken", l.broken_at) : l.chain === "empty" ? self.t("chain_empty")
          : self.t("chain_unknown"));
        tr.appendChild(chain);
        tr.appendChild(el("td", "mono nowrap", typeof l.archived === "number" ? timeText(l.archived * 1e9) : ""));
        label(tr, names);
        body.appendChild(tr);
      });
    });
    if (!count) {
      var tr = el("tr", "empty"), td = el("td", "muted", this.t("none_lines"));
      td.colSpan = 7; tr.appendChild(td); body.appendChild(tr);
    }
  };

  // ------------------------------------------------------------ the search
  Overview.prototype.search = function () {
    var self = this, form = this.root.querySelector("[data-ho-search]"), parts = [];
    var add = function (k, v) { if (v) parts.push(k + "=" + encodeURIComponent(v)); };
    add("address", form.elements.address.value.trim());
    add("user", form.elements.user.value.trim());
    add("kind", form.elements.kind.value);
    add("from", inputTime(form.elements.from.value));
    add("to", inputTime(form.elements.to.value));
    var status = this.root.querySelector("[data-ho-status]");
    status.textContent = this.t("loading");
    return this.get("/api/history/search?" + parts.join("&")).then(function (r) {
      if (!r.ok || !r.data) {
        status.textContent = feedback.why(r);
        return;
      }
      var text = self.tn("found", (r.data.sessions || []).length);
      if (r.data.complete === false) text += " · " + self.t("incomplete");
      else if (r.data.truncated) text += " · " + self.t("truncated");
      var off = (r.data.nodes || []).filter(function (n) { return n.status !== "ok"; });
      if (off.length) text += " · " + off.map(function (n) { return self.nodeNote(n); }).join("; ");
      status.textContent = text;
      self.drawResults(r.data.sessions || []);
    });
  };
  Overview.prototype.drawResults = function (rows) {
    var self = this, body = this.root.querySelector("[data-ho-results]"), names = heads(body);
    body.textContent = "";
    if (!rows || !rows.length) {
      var tr = el("tr", "empty"), td = el("td", "muted", rows ? this.t("none_sessions") : "");
      td.colSpan = 9; tr.appendChild(td); body.appendChild(tr);
      return;
    }
    rows.forEach(function (s) {
      var tr = el("tr");
      tr.appendChild(el("td", "mono", "#" + s.sid));
      tr.appendChild(el("td", "", s.node_name || s.node));
      var line = el("td"), a = el("a", "", s.label || s.key);
      a.href = self.lineHref({kind: s.node_kind, node: s.node}, s.key);
      line.appendChild(a);
      if (s.deleted) { line.appendChild(document.createTextNode(" ")); line.appendChild(el("span", "tag tag-warn", self.t("deleted"))); }
      tr.appendChild(line);
      tr.appendChild(el("td", "", s.kind || ""));
      tr.appendChild(el("td", "", s.user || "—"));
      tr.appendChild(el("td", "mono", s.peer || "—"));
      tr.appendChild(el("td", "mono nowrap", s.opened ? timeText(s.opened) : "—"));
      tr.appendChild(el("td", "mono nowrap", s.open ? self.t("open") : s.closed ? timeText(s.closed) : "—"));
      // (as history.js: a CAN bus counts frames, a mapping bytes; both once a session closed)
      var moved = s.line_kind === "can" || (s.bytes_in === undefined && s.bytes_out === undefined)
        ? (s.frames_in !== undefined || s.frames_out !== undefined ? (s.frames_in || 0) + " / " + (s.frames_out || 0) : "—")
        : self.size(s.bytes_in || 0) + " / " + self.size(s.bytes_out || 0);
      tr.appendChild(el("td", "mono nowrap", moved));
      label(tr, names);
      body.appendChild(tr);
    });
  };

  document.addEventListener("DOMContentLoaded", function () {
    Array.prototype.forEach.call(document.querySelectorAll("[data-history-overview]"), function (root) {
      new Overview(root);
    });
  });
})();
