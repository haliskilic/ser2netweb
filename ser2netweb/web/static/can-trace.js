// ser2netweb CAN bus page, the Trace tab: the bus's frames live, over the native stream
// (ser2netweb/can/stream.py: WebSocket subprotocol ser2netweb.can.v1, binary messages,
// little-endian, the first byte the type). The page keeps the newest MAX_FRAMES frames
// and draws only the rows in view (a list of fixed-height rows over a spacer as high as
// all of them), at most RENDER_MS apart: thousands of frames a second never pile up in
// the page. Newest at the bottom; it follows them unless the list was scrolled up.
// Vanilla JS (no inline script: the Content-Security-Policy allows none); texts through
// CAN.t (the page's data-can-i18n, see can.js).
(function () {
  "use strict";

  var MAX_FRAMES = 20000;      // frames kept (the oldest go in chunks of CHUNK)
  var CHUNK = 2000;
  var HISTORY = 500;           // frames of the server's ring buffer shown at first
  var RENDER_MS = 100;         // the list is drawn at most this often
  var OVERSCAN = 8;            // rows drawn above and below the ones in view
  var FRAMES = 0x01, EVENT = 0x02, CONTROL = 0x11;
  var FRAME_SIZE = 34;         // u64 seq, u64 ts, u64 hw, u32 can_id, u8 flags, u8 len, i32 origin
  var EFF = 0x80000000, RTR = 0x40000000, ERR = 0x20000000, ID_MASK = 0x1FFFFFFF;
  var F_FD = 0x01, F_BRS = 0x02, F_ESI = 0x04, F_TX = 0x08;
  var TWO32 = 4294967296;
  // the DLC of 9..15 a classic frame of 8 bytes carried (flags bits 4-7), else 0
  function rawDlc(f) { return (f.id & ERR) || (f.fl & F_FD) ? 0 : (f.fl >> 4) & 0x0F; }
  // the <id>#... part of frame f's candump line (`ident`: its identifier as text, `data`: its
  // bytes in hex), as the server's candump writes it (formats/candump.py frame_text): an 8-byte
  // classic frame's raw DLC 9..15 as "_X", a remote request's too ("123#R8_C")
  function candumpText(f, ident, data) {
    var raw = rawDlc(f) && f.len === 8 ? "_" + rawDlc(f).toString(16).toUpperCase() : "";
    if (f.id & ERR) return pad(((ERR | (f.id & ID_MASK)) >>> 0).toString(16).toUpperCase(), 8) + "#" + data;
    if (f.id & RTR) return ident + "#R" + (f.len > 0 && f.len <= 8 ? f.len.toString(16).toUpperCase() + raw : "");
    if (f.fl & F_FD) return ident + "##" + ((f.fl & F_BRS ? 1 : 0) | (f.fl & F_ESI ? 2 : 0)).toString(16).toUpperCase() + data;
    return ident + "#" + data + raw;
  }

  var page, panel, scroller, spacer, connEl, countEl, detail;
  var frames = [];             // every frame kept, oldest first (and the loss markers)
  var view = [];               // the ones the filters let through, in order
  var viewStart = 0;           // view[viewStart..] are still in `frames`
  var counter = 0;             // a number per kept item (n), for trimming the view
  var base = null;             // the first frame's time: {hi, lo, sec, ns}
  var lastById = {};           // can_id -> its last frame's time (ns from base)
  var idsKept = 0;             // how many identifiers it has (forgetIds)
  var filter = null, showErrors = true, showOwn = true, timeMode = "abs";
  var paused = false, pausedSkipped = 0;
  var follow = true, moved = -1, dirty = false, timer = 0;
  var rowPool = [], rowH = 20, selected = null;
  var ws = null, opened = false, retries = 0, retryTimer = 0, lastSeq = 0, session = 0;
  var gone = false, waiting = false, reqNo = 0, decoder = null, encoder = null, headerAsked = 0;
  var hubSince = null;

  // ------------------------------------------------------------ times
  // u64 nanoseconds as [seconds, ns] exactly (BigInt where the browser has it; else as
  // close as a double gets, a few hundred ns)
  function split(hi, lo) {
    if (typeof BigInt === "function") {
      var v = BigInt(hi) * BigInt(TWO32) + BigInt(lo), g = BigInt(1000000000);
      var s = v / g;
      return [Number(s), Number(v - s * g)];
    }
    var total = hi * TWO32 + lo, sec = Math.floor(total / 1e9);
    return [sec, Math.max(0, Math.min(999999999, Math.round(total - sec * 1e9)))];
  }
  function pad(n, w) { n = String(n); while (n.length < w) n = "0" + n; return n; }
  // [whole seconds since 1970, ns] of a frame
  function absolute(f) {
    var ns = base.ns + f.t, carry = Math.floor(ns / 1e9);
    return [base.sec + carry, ns - carry * 1e9];
  }
  // seconds with 6 decimals ("+" in front of a delta)
  function seconds(ns, plus) {
    var neg = ns < 0, us = Math.round(Math.abs(ns) / 1000), s = Math.floor(us / 1e6);
    return (neg ? "-" : plus ? "+" : "") + s + "." + pad(us - s * 1e6, 6);
  }
  function timeText(f, prev) {
    if (timeMode === "rel") return seconds(f.t - firstTime());
    if (timeMode === "delta") return prev ? seconds(f.t - prev.t, true) : "";
    if (timeMode === "delta-id") return f.same >= 0 ? seconds(f.same, true) : "";
    var a = absolute(f), d = new Date(a[0] * 1000);
    return pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" + pad(d.getSeconds(), 2) +
           "." + pad(Math.floor(a[1] / 1000), 6);
  }
  function firstTime() {
    for (var i = 0; i < frames.length; i++) if (!frames[i].mark) return frames[i].t;
    return 0;
  }

  // ------------------------------------------------------------ decoding
  function utf8(bytes) {
    if (!decoder) decoder = new TextDecoder("utf-8");
    return decoder.decode(bytes);
  }
  // FRAMES: u16 count, then each frame (FRAME_SIZE bytes and its data)
  function onFrames(buf) {
    var dv = new DataView(buf), count = dv.getUint16(1, true), pos = 3, got = [];
    for (var i = 0; i < count; i++) {
      if (pos + FRAME_SIZE > buf.byteLength) break;   // (a cut message: what came is kept)
      var seq = dv.getUint32(pos + 4, true) * TWO32 + dv.getUint32(pos, true);
      var tsLo = dv.getUint32(pos + 8, true), tsHi = dv.getUint32(pos + 12, true);
      var id = dv.getUint32(pos + 24, true), fl = dv.getUint8(pos + 28);
      var len = dv.getUint8(pos + 29), origin = dv.getInt32(pos + 30, true);
      pos += FRAME_SIZE;
      if (pos + len > buf.byteLength) break;
      if (!base) {
        var parts = split(tsHi, tsLo);
        base = {hi: tsHi, lo: tsLo, sec: parts[0], ns: parts[1]};
      }
      got.push({seq: seq, t: (tsHi - base.hi) * TWO32 + (tsLo - base.lo), id: id, fl: fl,
                len: len, data: new Uint8Array(buf, pos, (id & RTR) && !(id & ERR) ? 0 : len),
                org: origin, same: -1});
      pos += len;
      if (seq > lastSeq) lastSeq = seq;
    }
    if (paused) { pausedSkipped += got.length; mark(); return; }
    for (var j = 0; j < got.length; j++) add(got[j]);
    mark();
  }
  function onEvent(d) {
    switch (d.event) {
      case "hello":
        session = d.session || 0;
        var ring = (d.bus && d.bus.ring) || {}, last = +ring.last_seq || 0;
        var since = d.bus ? d.bus.since : null, restarted = hubSince !== null && since !== hubSince;
        hubSince = since;
        if (lastSeq && (restarted || lastSeq > last)) {
          // a new hub numbers its frames from 1 again: the old numbers mean nothing
          marker(CAN.t("tr_restarted", "the bus started again: its frame numbers start anew"));
          lastSeq = 0;
        }
        var after = lastSeq || Math.max(0, last - HISTORY);
        control({op: "subscribe", filters: [], errors: true, own: true, after_seq: after});
        status(CAN.t("tr_live", "live"));
        break;
      case "reply":
        if (d.op === "subscribe" && d.missed > 0)
          marker(CAN.tn("tr_missed", "{0} frame came while this page was not connected: the server no longer has it",
                        "{0} frames came while this page was not connected: the server no longer has them", d.missed));
        break;
      case "lost":
        if (d.count > 0)
          marker(CAN.tn("tr_lost", "{0} frame lost: this page did not keep up with the bus",
                        "{0} frames lost: this page did not keep up with the bus", d.count));
        break;
      case "state": case "settings": case "lock":
        // the header strip says it (asked for again at once, at most once a second)
        if (Date.now() - headerAsked > 1000 && window.htmx) {
          headerAsked = Date.now();
          htmx.trigger(document.body, "refreshCan");
        }
        break;
    }
  }
  function control(obj) {
    if (!ws || ws.readyState !== 1) return;
    obj.req = ++reqNo;
    if (!encoder) encoder = new TextEncoder();
    var body = encoder.encode(JSON.stringify(obj)), msg = new Uint8Array(body.length + 1);
    msg[0] = CONTROL;
    msg.set(body, 1);
    ws.send(msg.buffer);
  }

  // ------------------------------------------------------------ the frames kept
  function key(f) { return f.id & ERR ? "e" : String(f.id); }
  function add(f) {
    var k = key(f), prev = lastById[k];
    f.same = prev === undefined ? -1 : f.t - prev;
    if (prev === undefined) idsKept++;
    lastById[k] = f.t;
    f.n = ++counter;
    frames.push(f);
    if (passes(f)) view.push(f);
  }
  function marker(text) {
    var m = {mark: true, text: text, n: ++counter, t: frames.length ? frames[frames.length - 1].t : 0};
    frames.push(m);
    view.push(m);
    mark();
  }
  // the oldest out, CHUNK at a time; the view too (and the list keeps what it shows in
  // place when it is scrolled up)
  function trim() {
    if (frames.length <= MAX_FRAMES + CHUNK) return;
    var cut = frames.length - MAX_FRAMES, oldest;
    frames.splice(0, cut);
    oldest = frames[0].n;
    var drop = viewStart;
    while (drop < view.length && view[drop].n < oldest) drop++;
    var removed = drop - viewStart;
    viewStart = drop;
    if (viewStart > CHUNK) { view.splice(0, viewStart); viewStart = 0; }
    if (!follow && removed) moveTo(Math.max(0, scroller.scrollTop - removed * rowH));
    if (idsKept > 2 * MAX_FRAMES) forgetIds();
  }
  // the last times of identifiers whose frames are all gone (a bus with ever new
  // identifiers, a fuzzer's or a load generator's, would keep one for each)
  function forgetIds() {
    var since = firstTime(), kept = {}, n = 0;
    Object.keys(lastById).forEach(function (k) {
      if (lastById[k] >= since) { kept[k] = lastById[k]; n++; }
    });
    lastById = kept;
    idsKept = n;
  }
  // moves the list; its scroll event is not the user's (known by where it stands then). No
  // move gives no event: nothing to wait for
  function moveTo(top) {
    var was = scroller.scrollTop;
    scroller.scrollTop = top;
    if (scroller.scrollTop !== was) moved = scroller.scrollTop;
  }
  function passes(f) {
    if (f.mark) return true;
    if (f.id & ERR) return showErrors;
    if (!showOwn && (f.fl & F_TX)) return false;
    return !filter || CAN.idMatches(filter, f.id);
  }
  function rebuild() {
    view = [];
    viewStart = 0;
    for (var i = 0; i < frames.length; i++) if (passes(frames[i])) view.push(frames[i]);
    selected = null;
    detail.hidden = true;
    mark();
  }

  // ------------------------------------------------------------ drawing
  function mark() {
    dirty = true;
    if (!timer) timer = setTimeout(draw, RENDER_MS);
  }
  function shown() { return !panel.hidden && !document.hidden && scroller.clientHeight > 0; }
  function draw() {
    timer = 0;
    trim();
    updateCount();
    if (!dirty) return;
    if (!shown()) return;   // drawn when it is shown (can:tab, visibilitychange)
    dirty = false;
    var total = view.length - viewStart;
    var height = total * rowH;
    if (spacer.offsetHeight !== height) spacer.style.height = height + "px";
    if (follow) {
      var bottom = Math.max(0, height - scroller.clientHeight);
      if (Math.abs(scroller.scrollTop - bottom) > 1) moveTo(bottom);
    }
    var top = scroller.scrollTop, first = Math.max(0, Math.floor(top / rowH) - OVERSCAN);
    var last = Math.min(total, Math.ceil((top + scroller.clientHeight) / rowH) + OVERSCAN);
    var need = last - first;
    while (rowPool.length < need) rowPool.push(newRow());
    for (var i = 0; i < rowPool.length; i++) {
      var row = rowPool[i];
      if (i >= need) { if (!row.hidden) row.hidden = true; continue; }
      var at = first + i;
      fill(row, view[viewStart + at], at > 0 ? prevFrame(viewStart + at) : null, at);
    }
  }
  function prevFrame(i) {
    for (var j = i - 1; j >= viewStart; j--) if (!view[j].mark) return view[j];
    return null;
  }
  function newRow() {
    var row = document.createElement("div");
    row.className = "trace-row";
    var cells = ["c-time", "c-dir", "c-id", "c-len", "c-data", "c-info"];
    row._cells = cells.map(function (c) {
      var s = document.createElement("span");
      s.className = c;
      row.appendChild(s);
      return s;
    });
    spacer.appendChild(row);
    return row;
  }
  function set(el, text) { if (el.textContent !== text) el.textContent = text; }
  function fill(row, f, prev, at) {
    var c = row._cells, cls = "trace-row";
    row.hidden = false;
    row.style.top = (at * rowH) + "px";
    row._f = f;
    if (f.mark) {
      cls += " lost";
      set(c[0], ""); set(c[1], ""); set(c[2], ""); set(c[3], "");
      set(c[4], "— " + f.text + " —"); set(c[5], "");
    } else {
      var err = !!(f.id & ERR), tx = !!(f.fl & F_TX);
      cls += err ? " err" : tx ? " tx" : "";
      set(c[0], timeText(f, prev));
      set(c[1], tx ? "tx" : "rx");
      set(c[2], err ? CAN.t("tr_error", "error") : CAN.idText(f.id));
      set(c[3], rawDlc(f) ? f.len + " (DLC " + rawDlc(f) + ")" : String(f.len));
      set(c[4], err ? CAN.errorText(f.id, f.data) : (f.id & RTR) ? CAN.t("tr_remote", "remote request") : CAN.hex(f.data, " "));
      set(c[5], flags(f));
    }
    if (f === selected) cls += " sel";
    if (row.className !== cls) row.className = cls;
  }
  function flags(f) {
    var out = [];
    if (f.fl & F_FD) out.push("FD");
    if (f.fl & F_BRS) out.push("BRS");
    if (f.fl & F_ESI) out.push("ESI");
    if ((f.id & RTR) && !(f.id & ERR)) out.push("RTR");
    if ((f.fl & F_TX) && f.org > 0) out.push(f.org === session ? CAN.t("tr_this_page", "this page") : "#" + f.org);
    else if ((f.fl & F_TX) && f.org < 0) out.push(CAN.t("tr_other_program", "other program"));
    return out.join(" ");
  }
  function updateCount() {
    var kept = frames.length - countMarks(), sv = view.length - viewStart;
    var text = CAN.tn("tr_counts", "{0} frame kept · {1} shown", "{0} frames kept · {1} shown", kept, sv);
    if (paused && pausedSkipped)
      text += " · " + CAN.tn("tr_paused_skipped", "{0} frame not kept while paused", "{0} frames not kept while paused", pausedSkipped);
    set(countEl, text);
  }
  var marks = 0;
  function countMarks() {
    // (markers are few: counted when the list changes)
    marks = 0;
    for (var i = 0; i < frames.length; i++) if (frames[i].mark) marks++;
    return marks;
  }

  // ------------------------------------------------------------ one frame in detail
  function showDetail(f) {
    selected = f;
    if (!f || f.mark) { detail.hidden = true; mark(); return; }
    var a = absolute(f), d = new Date(a[0] * 1000), lines = [];
    lines.push(CAN.t("tr_d_time", "time") + "  " + d.toLocaleString() + " +" + pad(a[1], 9) + " ns" +
               "  (" + a[0] + "." + pad(a[1], 9) + ")");
    lines.push("seq  " + f.seq + "   " + (f.fl & F_TX ? "tx" : "rx") +
               (f.org > 0 ? "  #" + f.org : f.org < 0 ? "  " + CAN.t("tr_other_program", "other program") : ""));
    if (f.id & ERR) {
      lines.push(CAN.t("tr_error", "error") + "  " + pad((f.id >>> 0).toString(16).toUpperCase(), 8) +
                 "  " + CAN.errorText(f.id, f.data, true));
    } else {
      var raw = f.id & ID_MASK;
      lines.push("ID  " + CAN.idText(f.id) + "  (" + raw + ", " + (f.id & EFF ? CAN.t("tr_29", "29-bit") : CAN.t("tr_11", "11-bit")) + ")" +
                 "  " + flags(f));
    }
    lines.push(CAN.t("tr_d_len", "length") + "  " + f.len + (rawDlc(f) ? "  (DLC " + rawDlc(f) + ")" : ""));
    if (f.data.length) lines.push(CAN.t("tr_d_data", "data") + "  " + CAN.hex(f.data, " "));
    detail.textContent = lines.join("\n");
    detail.setAttribute("data-seq", String(f.seq));
    detail.hidden = false;
    mark();
    // (can-signals.js adds the frame's signals when the bus has a database)
    if (!(f.id & ERR)) document.dispatchEvent(new CustomEvent("can:frame", {detail: {id: f.id, data: f.data, seq: f.seq, box: detail}}));
  }

  // ------------------------------------------------------------ the connection
  function status(text) { set(connEl, text); }
  function busState() {
    var el = document.querySelector("[data-bus-state]");
    return el ? el.getAttribute("data-bus-state") : "";
  }
  // only a bus that runs has a stream: for one that doesn't, the page waits until its
  // header (refreshed every 2 s) says it runs (no refused connection meanwhile)
  var STREAMING = {running: 1, starting: 1, "adapter-missing": 1};
  function connect() {
    clearTimeout(retryTimer);
    if (gone) return;
    if (!STREAMING[busState()]) {
      waiting = true;
      status(CAN.t("tr_not_running", "the bus is not running: its frames show here once it is started"));
      return;
    }
    waiting = false;
    var scheme = location.protocol === "https:" ? "wss://" : "ws://";
    opened = false;
    try {
      ws = new WebSocket(scheme + location.host + page.getAttribute("data-stream"), "ser2netweb.can.v1");
    } catch (e) { later(5000); return; }
    ws.binaryType = "arraybuffer";
    var me = ws;
    ws.onopen = function () { opened = true; retries = 0; };
    ws.onmessage = function (ev) {
      if (me !== ws || typeof ev.data === "string") return;
      var buf = ev.data, type = new Uint8Array(buf, 0, 1)[0];
      if (type === FRAMES) onFrames(buf);
      else if (type === EVENT) {
        var d = null;
        try { d = JSON.parse(utf8(new Uint8Array(buf, 1))); } catch (e) {}
        if (d) onEvent(d);
      }
    };
    ws.onclose = function (ev) {
      if (me !== ws) return;
      ws = null;
      closed(ev.code);
    };
  }
  function later(ms) {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, ms);
  }
  // why it ended (routes/can_stream.py CLOSE_*), and whether to connect again
  function closed(code) {
    if (!opened) {   // refused: the bus stopped meanwhile (409), or the session ended
      if (!STREAMING[busState()]) { connect(); return; }
      status(busState() === "running"
        ? CAN.t("tr_refused", "could not connect (signed out, or a reverse proxy changed the Host / Origin header): trying again")
        : CAN.t("tr_not_running", "the bus is not running: its frames show here once it is started"));
      later(Math.min(10000, 2000 + 1000 * retries++));
      return;
    }
    switch (code) {
      case 4001:   // (the header is asked first: a bus that stopped is not connected to)
        status(CAN.t("tr_restarting", "the bus stopped or restarted: connecting again"));
        if (window.htmx) htmx.trigger(document.body, "refreshCan");
        later(2500);
        return;
      case 4002: status(CAN.t("tr_access", "closed: signed out, or your access changed")); return;
      case 4003: status(CAN.t("tr_slow", "closed: this page took nothing for too long: connecting again")); later(2000); return;
      case 4004: gone = true; status(CAN.t("tr_gone", "the bus was deleted")); return;
      case 1013: status(CAN.t("tr_busy", "too many traces of this bus are open (4 per user): close one")); later(10000); return;
    }
    status(CAN.t("tr_disconnected", "disconnected: connecting again"));
    later(Math.min(10000, 1000 * ++retries));
  }

  // ------------------------------------------------------------ saving what is shown
  function save(fmt) {
    var name = (page.getAttribute("data-bus-name") || "can").replace(/\s+/g, "") || "can", out = [];
    if (fmt === "csv")
      out.push("seq,time,id,ext,rtr,fd,brs,esi,err,dir,len,data,origin,bus,dlc,hw");
    for (var i = viewStart; i < view.length; i++) {
      var f = view[i];
      if (f.mark) continue;
      var a = absolute(f), err = !!(f.id & ERR), rtr = !!(f.id & RTR) && !err;
      var data = CAN.hex(f.data, "");
      var ident = err ? pad(((f.id & ID_MASK) >>> 0).toString(16).toUpperCase(), 8) : CAN.idText(f.id);
      if (fmt === "csv") {
        out.push([f.seq, a[0] + "." + pad(a[1], 9), ident, f.id & EFF && !err ? 1 : 0, rtr ? 1 : 0,
                  f.fl & F_FD ? 1 : 0, f.fl & F_BRS ? 1 : 0, f.fl & F_ESI ? 1 : 0, err ? 1 : 0,
                  f.fl & F_TX ? "tx" : "rx", f.len, data, f.org, csvCell(name), rawDlc(f) || "", ""].join(","));
        continue;
      }
      out.push("(" + a[0] + "." + pad(Math.floor(a[1] / 1000), 6) + ") " + name + " " + candumpText(f, ident, data) +
               (f.fl & F_TX ? " T" : " R"));
    }
    var blob = new Blob([out.join("\n") + "\n"], {type: fmt === "csv" ? "text/csv" : "text/plain"});
    var link = document.createElement("a"), stamp = new Date();
    link.href = URL.createObjectURL(blob);
    link.download = name.replace(/[^A-Za-z0-9._-]+/g, "_") + "-" + stamp.getFullYear() +
      pad(stamp.getMonth() + 1, 2) + pad(stamp.getDate(), 2) + "-" + pad(stamp.getHours(), 2) +
      pad(stamp.getMinutes(), 2) + pad(stamp.getSeconds(), 2) + (fmt === "csv" ? ".csv" : ".log");
    document.body.appendChild(link);
    link.click();
    setTimeout(function () { URL.revokeObjectURL(link.href); link.parentNode.removeChild(link); }, 1000);
  }
  function csvCell(s) {
    s = /^[=+\-@\t\r]/.test(s) ? "'" + s : s;
    return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  // ------------------------------------------------------------ the controls
  function init() {
    page = document.querySelector('[data-can-page="bus"]');
    panel = page && page.querySelector('[data-tab-panel="trace"]');
    if (!panel || typeof CAN === "undefined") return;
    scroller = panel.querySelector("[data-trace-scroll]");
    spacer = panel.querySelector("[data-trace-spacer]");
    connEl = panel.querySelector("[data-trace-conn]");
    countEl = panel.querySelector("[data-trace-count]");
    detail = panel.querySelector("[data-trace-detail]");
    var head = panel.querySelector(".trace-head");
    var h = head ? parseFloat(getComputedStyle(head).height) : 0;
    if (h > 4) rowH = h;

    scroller.addEventListener("scroll", function () {
      var own = moved === scroller.scrollTop;
      moved = -1;
      if (own) return;
      follow = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - rowH * 1.5;
      dirty = true;
      draw();
    }, {passive: true});
    scroller.addEventListener("click", function (e) {
      var row = e.target.closest ? e.target.closest(".trace-row") : null;
      if (row && row._f) showDetail(row._f === selected ? null : row._f);
    });
    window.addEventListener("resize", function () { dirty = true; mark(); });
    document.addEventListener("visibilitychange", function () { if (!document.hidden) { dirty = true; mark(); } });
    document.addEventListener("can:tab", function () { dirty = true; mark(); });
    document.addEventListener("htmx:afterSettle", function (e) {
      if (waiting && e.target && e.target.id === "can-header" && STREAMING[busState()]) connect();
    });

    var pause = panel.querySelector("[data-trace-pause]");
    pause.addEventListener("click", function () {
      paused = !paused;
      pause.setAttribute("aria-pressed", paused ? "true" : "false");
      pause.textContent = paused ? CAN.t("tr_resume", "Resume") : CAN.t("tr_pause", "Pause");
      if (!paused && pausedSkipped) {
        marker(CAN.tn("tr_skipped", "{0} frame came while paused (not kept)", "{0} frames came while paused (not kept)", pausedSkipped));
        pausedSkipped = 0;
      }
      status(paused ? CAN.t("tr_paused", "paused") : (ws && opened ? CAN.t("tr_live", "live") : connEl.textContent));
      mark();
    });
    panel.querySelector("[data-trace-clear]").addEventListener("click", function () {
      frames = []; view = []; viewStart = 0; lastById = {}; idsKept = 0; selected = null; detail.hidden = true;
      pausedSkipped = 0; follow = true;
      dirty = true;
      mark();
    });
    var box = panel.querySelector("[data-trace-filter]");
    box.addEventListener("input", function () {
      var parsed = CAN.parseIds(box.value);
      box.setCustomValidity(parsed.bad ? CAN.t("ids_bad", "Not an identifier, a range (7E0-7EF) or ID/mask (100/700): {0}", parsed.bad) : "");
      box.title = parsed.bad ? box.validationMessage : "";
      if (parsed.bad) return;
      filter = parsed.list.length ? parsed.list : null;
      rebuild();
    });
    panel.querySelector("[data-trace-errors]").addEventListener("change", function (e) { showErrors = e.target.checked; rebuild(); });
    panel.querySelector("[data-trace-own]").addEventListener("change", function (e) { showOwn = e.target.checked; rebuild(); });
    panel.querySelector("[data-trace-time]").addEventListener("change", function (e) {
      timeMode = e.target.value;
      dirty = true;
      mark();
    });
    panel.querySelector("[data-trace-save]").addEventListener("click", function () {
      save(panel.querySelector("[data-trace-save-format]").value);
    });
    var fmt = panel.querySelector("[data-trace-export-format]"), link = panel.querySelector("[data-trace-export]");
    if (fmt && link) fmt.addEventListener("change", function () {
      link.href = link.href.replace(/format=[^&]*/, "format=" + encodeURIComponent(fmt.value));
    });
    // for tests and the curious: what is kept and drawn
    page._trace = {kept: function () { return frames.length; }, shown: function () { return view.length - viewStart; },
                   rows: function () { return spacer.querySelectorAll(".trace-row:not([hidden])").length; }};
    connect();
  }
  document.addEventListener("DOMContentLoaded", init);
})();
