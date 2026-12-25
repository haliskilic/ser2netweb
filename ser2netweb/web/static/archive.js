// Settings → Traffic history → Archive destinations (archive.html, routes/archive.py): the
// form shows the fields of the chosen kind, a live preview of the file name, Test
// connection (a saved destination's, and the form's before it is saved) with the SFTP host
// key to confirm. The page's calls: /api/history/archive/... with the X-CSRF-Token header.
// Vanilla JS, no inline script (CSP); what comes from the server goes in as text.
(function () {
  "use strict";

  var root = document.querySelector("[data-archive]");
  if (!root) return;
  var base = root.getAttribute("data-base") || "";
  var texts = {};
  try { texts = JSON.parse(root.getAttribute("data-texts") || "{}"); } catch (e) { texts = {}; }

  function csrf() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute("content") : "";
  }

  function call(method, path, body) {
    var headers = {"Accept": "application/json"};
    if (method !== "GET") headers["X-CSRF-Token"] = csrf();
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return fetch(base + "/api/history/archive" + path, {
      method: method, headers: headers, credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {ok: false, detail: "HTTP " + r.status}; })
        .then(function (data) {
          if (!r.ok && data && data.detail && data.ok === undefined) data.ok = false;
          return data;
        });
    });
  }

  // a test's answer, shown in `box`; `onConfirm(key)` for an SFTP host key to confirm
  function showResult(box, data, onConfirm) {
    box.hidden = false;
    box.textContent = "";
    var line = document.createElement("div");
    line.className = data.ok ? "tag-ok" : "warn-small";
    line.textContent = (data.ok ? texts.ok : texts.failed) + " " + (data.detail || data.error || "");
    box.appendChild(line);
    if (data.host_key && data.fingerprint) {
      var p = document.createElement("div");
      p.className = "warn-small";
      p.textContent = (data.changed ? texts.changed : texts.fingerprint) + " ";
      var fp = document.createElement("span");
      fp.className = "mono";
      fp.textContent = data.fingerprint;
      p.appendChild(fp);
      box.appendChild(p);
      if (onConfirm) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn sm";
        btn.textContent = texts.confirm;
        btn.addEventListener("click", function () { onConfirm(data.host_key, box); });
        box.appendChild(btn);
      }
    }
  }

  // ------------------------------------------------------------- the list's Test buttons
  Array.prototype.forEach.call(document.querySelectorAll("[data-archive-test]"), function (btn) {
    btn.addEventListener("click", function () {
      var id = btn.getAttribute("data-archive-test");
      var row = btn.closest("[data-archive-row]");
      var box = row ? row.querySelector("[data-archive-result]") : null;
      if (!box) return;
      box.hidden = false;
      box.textContent = texts.testing;
      btn.disabled = true;
      call("POST", "/" + encodeURIComponent(id) + "/test").then(function (data) {
        // (a changed key is confirmed only in the destination's form)
        showResult(box, data, data.changed ? null : function (key) {
          call("PUT", "/" + encodeURIComponent(id) + "/host-key", {host_key: key})
            .then(function () { window.location.reload(); });
        });
        if (data.changed) {
          var note = document.createElement("div");
          note.textContent = texts.changed_edit;
          box.appendChild(note);
        }
      }).catch(function (e) {
        showResult(box, {ok: false, detail: String(e)});
      }).then(function () { btn.disabled = false; });
    });
  });

  // ------------------------------------------------------------- the form
  var form = document.querySelector("[data-archive-form]");
  if (!form) return;
  var protocol = form.querySelector("[data-archive-protocol]");

  function kind() { return protocol ? protocol.value : "folder"; }

  function showFields() {
    var k = kind();
    Array.prototype.forEach.call(form.querySelectorAll("[data-for]"), function (el) {
      var on = el.getAttribute("data-for").split(" ").indexOf(k) >= 0;
      el.hidden = !on;
      Array.prototype.forEach.call(el.querySelectorAll("input, select, textarea"), function (i) {
        i.disabled = !on;
      });
    });
    var port = form.querySelector("[data-archive-port]");
    if (port) {
      var defaults = {sftp: "22", ftps: "21", ftp: "21", smb: "445"};
      port.placeholder = defaults[k] || "";
    }
  }

  function showLines() {
    var chosen = form.querySelector('[data-archive-lines-mode][value="chosen"]');
    var box = form.querySelector("[data-archive-lines]");
    if (box && chosen) box.hidden = !chosen.checked;
  }

  function value(name) {
    var el = form.querySelector('[name="' + name + '"]');
    return el && !el.disabled ? el.value : "";
  }

  function checked(name) {
    var el = form.querySelector('[name="' + name + '"]');
    return !!(el && el.checked);
  }

  // the form as the REST API's destination (routes/archive.py form_to_data does the same)
  function destination() {
    var k = kind();
    var folders = {folder: "folder_local", smb: "folder_smb", s3: "folder_s3"};
    var d = {
      id: value("id"), name: value("name") || "test", protocol: k, host: value("host"),
      port: value("port") || 0, bucket: value("bucket"), region: value("region"),
      s3_addressing: value("s3_addressing") || "path", ca_file: value("ca_file"),
      plain_trusted: checked("plain_trusted"), service_account: checked("service_account"),
      host_key: value("host_key"),
      folder: value(folders[k] || "folder_remote"),
      url: (k === "webdav" || k === "s3") ? value("url_" + k) : "",
      username: value(k === "s3" ? "access_key" : "dest_username"),
      format: value("format"), can_format: value("can_format"),
      schedule: value("schedule"), template: value("template")
    };
    var creds = {};
    ["password", "ssh_key", "ssh_key_passphrase", "secret_key"].forEach(function (n) {
      var v = value("cred_" + n);
      if (v) creds[n] = v;
    });
    if (checked("forget_secrets")) {
      ["password", "ssh_key", "ssh_key_passphrase", "secret_key"].forEach(function (n) {
        if (!(n in creds)) creds[n] = null;
      });
    }
    d.credentials = creds;
    return d;
  }

  // The SFTP host key the form sends is that of the server in it: with another server name
  // or port typed the field is empty (Test connection then shows that server's key as one to
  // confirm, and a save leaves it to be confirmed), back at the one before it is there again.
  var keyField = form.querySelector("[data-archive-host-key]");
  var confirmedField = form.querySelector("[data-archive-host-key-confirmed]");
  var keys = {};   // a server -> its key, and "1" when it was confirmed in this form
  function server(host, port) { return String(host).trim() + " " + (parseInt(port, 10) || 0); }
  function raw(name) {   // (also of a field the chosen kind hides and switches off)
    var el = form.querySelector('[name="' + name + '"]');
    return el ? el.value : "";
  }
  function pickKey() {
    var k = keys[server(raw("host"), raw("port"))] || {key: "", confirmed: ""};
    if (keyField) keyField.value = k.key;
    if (confirmedField) confirmedField.value = k.confirmed;
  }
  if (keyField) {
    try {
      var stored = JSON.parse(keyField.getAttribute("data-pinned") || "null");
      if (stored) keys[server(stored.host, stored.port)] = {key: stored.key, confirmed: ""};
    } catch (e) { /* (none) */ }
    if (keyField.value) {
      keys[server(raw("host"), raw("port"))] = {
        key: keyField.value, confirmed: confirmedField ? confirmedField.value : ""};
    }
  }

  var testBtn = form.querySelector("[data-archive-test-form]");
  var testBox = form.querySelector("[data-archive-test-result]");
  if (testBtn && testBox) {
    testBtn.addEventListener("click", function () {
      var tested = server(raw("host"), raw("port"));
      testBox.hidden = false;
      testBox.textContent = texts.testing;
      testBtn.disabled = true;
      call("POST", "/test", destination()).then(function (data) {
        showResult(testBox, data, function (key, box) {
          keys[tested] = {key: key, confirmed: "1"};
          pickKey();
          var note = document.createElement("div");
          note.textContent = texts.confirmed_new;
          box.appendChild(note);
        });
      }).catch(function (e) {
        showResult(testBox, {ok: false, detail: String(e)});
      }).then(function () { testBtn.disabled = false; });
    });
  }

  // ------------------------------------------------------------- the file name's preview
  var tmpl = form.querySelector("[data-archive-template]");
  var out = form.querySelector("[data-archive-preview]");
  var timer = null;
  function preview() {
    if (!tmpl || !out) return;
    var q = "?template=" + encodeURIComponent(tmpl.value) +
      "&format=" + encodeURIComponent(value("format") || "text") +
      "&gzip=" + (checked("gzip") ? "1" : "0");
    var lines = form.querySelectorAll('[name="lines"]:checked');
    var chosen = form.querySelector('[data-archive-lines-mode][value="chosen"]');
    if (chosen && chosen.checked && lines.length) q += "&line=" + encodeURIComponent(lines[0].value);
    call("GET", "/preview" + q).then(function (data) {
      out.textContent = data.error ? texts.preview_error + " " + data.error :
        (data.path || "") + (data.changes ? "" : "  — " + texts.no_change);
      out.className = data.error || !data.changes ? "mono warn-small" : "mono";
    }).catch(function () { out.textContent = ""; });
  }
  function later() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(preview, 250);
  }

  if (protocol) protocol.addEventListener("change", showFields);
  Array.prototype.forEach.call(form.querySelectorAll("[data-archive-lines-mode]"), function (r) {
    r.addEventListener("change", function () { showLines(); later(); });
  });
  form.addEventListener("input", function (e) {
    var n = e.target && e.target.name;
    if (n === "template" || n === "format" || n === "gzip" || n === "lines") later();
    if (n === "host" || n === "port") pickKey();
  });
  form.addEventListener("change", function (e) {
    var n = e.target && e.target.name;
    if (n === "format" || n === "gzip" || n === "lines") later();
  });
  showFields();
  showLines();
  preview();
})();
