"""The traffic history in the web layer (ser2netweb/web/routes/history.py): the REST API
under /api/v1/history, the History tab's calls under /api/history, its pages, Settings ->
Traffic history, the dashboard's one-time notice, the metrics and the notifications. In
this process (tests/_asgi.py), on histories with known content (tests/_history_data.py).

Checked:
  * who sees what: viewer tokens and viewer sessions get sessions, line events and the
    length and direction of the traffic, never its bytes (no hex, text, Modbus, CAN id);
    a search in the traffic and a download that holds it are 403 for them, the session
    lists are not; operator and admin tokens and sessions see it all; a token with the
    scope "History: read" sees it all too but reaches nothing else (not the mappings, not
    the settings; GET /info yes), a fleet-scoped token no history at all;
  * no token changes sizes or deletes (403 also for an admin's token); an admin's session
    does (config.json, the line's LINE_EVENT, the audit log), an operator's does not;
    Settings -> Traffic history (default size, a line's size or off, a deleted line's
    history deleted) for admins only; the mapping form and the mapping PATCH keep no
    history settings;
  * the events: filters (session, direction, type, text, hex, CAN id), cursor paging in
    both orders without a gap or a repeat across segments, a tail (follow) after "last",
    times as RFC 3339; Modbus decoded for a Modbus gateway always and for another mapping
    on request; the page's sessions;
  * downloads stream with a file name, are audited (history_export / api_history_export)
    and a raw archive verifies; verify answers the chain's state;
  * the pages: a mapping's panel (3.8.0: tabs - the traffic history, the log, the trace
    files for operators), the CAN bus page's History tab, /history/<key> for a line that
    is gone, with its link back to every line's history (/history, the top bar's "All
    history"); the dashboard's notice for admins once (then read);
  * a search is one per user at a time (a newer one ends the older);
  * the metrics (ser2net_history_*), the notifications history_paused / history_gap /
    history_broken (off for a target whose event list does not name them);
  * OpenAPI describes every history route; /info has the feature traffic-history.

Run: python3 tests/history/test_history_web.py
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import types
import zipfile

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies

from tests import _history_data as data

from ser2netweb import storage
from ser2netweb.config import NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, AppConfig
from ser2netweb.history.reader import HistoryReader, verify_path
from ser2netweb.history.segment import read_manifest, write_manifest
from ser2netweb.web import auth
from ser2netweb.web.routes import history as hroutes

PW = "history-admin-pass-1"
CSRF = "history-web-csrf"
TOKENS = {"viewer": "s2n_history_viewer_token", "operator": "s2n_history_operator_token",
          "admin": "s2n_history_admin_legacy_token", "reader": "s2n_history_read_scope_token",
          "fleet": "s2n_history_fleet_monitor_token"}
GONE = "m-a00000000077"


def config(**more):
    def user(name, role):
        return {"username": name, "password_hash": auth.hash_password(PW), "role": role,
                "pwd_version": 1}

    return {
        "instance_id": "4157000000000001",
        "users": [user("admin", "admin"), user("op", "operator"), user("view", "viewer")],
        "api_token_hash": auth.hash_token(TOKENS["admin"]), "api_token_role": "admin",
        "api_tokens": [
            {"id": "00000000000000d1", "name": "viewer", "sha256": auth.hash_token(TOKENS["viewer"]),
             "role": "viewer", "created": 1700000000, "expires": 0},
            {"id": "00000000000000d2", "name": "operator",
             "sha256": auth.hash_token(TOKENS["operator"]), "role": "operator",
             "created": 1700000000, "expires": 0}],
        "scoped_api_tokens": [
            {"id": "00000000000000e1", "name": "collector", "sha256": auth.hash_token(TOKENS["reader"]),
             "scope": "history-read", "created": 1700000000, "expires": 0},
            {"id": "00000000000000e2", "name": "fleet", "sha256": auth.hash_token(TOKENS["fleet"]),
             "scope": "fleet-monitor", "created": 1700000000, "expires": 0}],
        "mappings": [
            {"id": data.MAPPING_ID, "name": "PLC-1", "enabled": False,
             "serial": {"port": "/dev/s2n-hist-a1"}, "network": {"port": 47101}},
            {"id": data.GATEWAY_ID, "name": "Modbus-GW", "enabled": False,
             "serial": {"port": "/dev/s2n-hist-a2"},
             "network": {"port": 47102, "protocol": "modbus"}},
            {"id": "a00000000009", "name": "many", "enabled": False,
             "serial": {"port": "/dev/s2n-hist-a9"}, "network": {"port": 47109}}],
        "can_buses": [{"id": data.BUS_ID, "name": "bench", "enabled": False,
                       "adapter": {"backend": "sim", "channel": "hist"}}],
        **more}


def fill(a) -> None:
    """The histories of tests/_history_data.py, a busy line and a gone line, in the app's
    data folder."""
    folder = a.state.history.folder
    data.build_all(folder)
    data.build_many(folder)
    data.build_mapping(folder)  # (the same content again, for the gone line below)
    os.rename(os.path.join(folder, data.MAPPING_KEY), os.path.join(folder, GONE))
    man = read_manifest(os.path.join(folder, GONE))
    write_manifest(os.path.join(folder, GONE), {**man, "key": GONE, "label": "Old-PLC",
                                                "deleted": True})
    shutil.rmtree(os.path.join(folder, data.MAPPING_KEY), ignore_errors=True)
    data.build_mapping(folder)


def api(a, method, path, token=None, body=None):
    hdrs = {"Authorization": f"Bearer {token}"} if token else {}
    st, h, text = a.call(method, path, json_body=body, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def sign_in(a, user):
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, (user, st)
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def ui(a, cookie, method, path, body=None, fields=None):
    hdrs = {"Cookie": cookie}
    if method != "GET":
        hdrs["X-CSRF-Token"] = CSRF
    st, h, text = a.call(method, path, json_body=body, fields=fields, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def header(h, name):
    return next((v for k, v in h if k == name.lower()), None)


def data_events(doc):
    return [e for e in doc["events"] if "dir" in e]


# ---------------------------------------------------------------------------- tests
def test_who_sees_what(a, sessions):
    K = data.MAPPING_KEY
    st, doc, _ = api(a, "GET", "/api/v1/history", TOKENS["viewer"])
    keys = {x["key"]: x for x in doc["lines"]}
    assert st == 200 and {K, data.GATEWAY_KEY, data.BUS_KEY, GONE} <= set(keys), keys
    assert keys[GONE]["deleted"] and keys[GONE]["label"] == "Old-PLC", keys[GONE]
    assert keys[K]["used"] > 0 and keys[K]["coverage_s"] > 0 and keys[K]["limit_mb"] == 100
    for who, token in (("viewer", TOKENS["viewer"]), ("operator", TOKENS["operator"]),
                       ("admin", TOKENS["admin"]), ("reader", TOKENS["reader"])):
        st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?limit=5000&text=1", token)
        assert st == 200, (who, st, doc)
        evs = data_events(doc)
        assert evs and all("dir" in e and "len" in e for e in evs), who
        sees = who != "viewer"
        assert all(("hex" in e) == sees and ("text" in e) == sees for e in evs), who
        assert doc["content"] == sees, who
        assert (data.SECRET.decode() in json.dumps(doc)) == sees, who
        assert any(e["type"] == "line_event" for e in doc["events"]), who
        st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?q=secret", token)
        assert (st == 200) == sees and (st == 403) != sees, (who, st)
        st, _d, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=text", token)
        assert (st == 200) == sees and (st == 403) != sees, (who, st)
        st, text, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=sessions-csv", token)
        assert st == 200 and "10.0.0.5:51234" in text and data.SECRET.decode() not in text
    st, doc, _ = api(a, "GET", f"/api/v1/history/{data.BUS_KEY}/events", TOKENS["viewer"])
    assert all("can_id" not in e and "hex" not in e for e in doc["events"]), doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{data.BUS_KEY}/events?can_id=123",
                     TOKENS["viewer"])
    assert st == 403, st
    # the web UI: the same for the session's role
    for who, cookie in sessions.items():
        st, doc, _ = ui(a, cookie, "GET", f"/api/history/{K}/events?limit=5000&text=1")
        assert st == 200, (who, st)
        sees = who != "view"
        assert all(("hex" in e) == sees for e in data_events(doc)), who
        st, _d, _ = ui(a, cookie, "GET", f"/api/history/{K}/export?format=jsonl")
        assert (st == 200) == sees, (who, st)
    print("who sees what: viewers (tokens and sessions) get sessions, events and lengths, "
          "never the bytes, no search in them, only the session lists to download; "
          "operators, admins and History: read see it all  OK")


def test_scopes(a):
    K = data.MAPPING_KEY
    reader, fleet = TOKENS["reader"], TOKENS["fleet"]
    for path in ("/api/v1/history", f"/api/v1/history/{K}", f"/api/v1/history/{K}/sessions",
                 f"/api/v1/history/{K}/events", f"/api/v1/history/{K}/verify",
                 f"/api/v1/history/{K}/export?format=csv", "/api/v1/info"):
        st, _d, _ = api(a, "GET", path, reader)
        assert st == 200, (path, st)
        st, _d, _ = api(a, "GET", path, fleet)
        assert st == (200 if path == "/api/v1/info" else 403), (path, st)
    for method, path in (("GET", "/api/v1/mappings"), ("GET", "/api/v1/status"),
                         ("GET", "/api/v1/history/settings"), ("GET", "/api/v1/can/buses"),
                         ("PUT", f"/api/v1/history/{K}/settings"), ("DELETE", f"/api/v1/history/{K}"),
                         ("GET", "/api/v1/metrics"), ("GET", f"/api/v1/history/{K}/nothing")):
        st, doc, _ = api(a, method, path, reader, body={} if method == "PUT" else None)
        assert st in (403, 404, 405) and st != 200, (method, path, st)
        if st == 403:
            assert "History: read" in doc["detail"], doc
    st, doc, _ = api(a, "GET", "/api/v1/info", reader)
    assert doc["caller"]["scope"] == "history-read" and "traffic-history" in doc["features"]
    assert doc["api"] == "1.14.0", doc
    assert auth.scope_allows("history-read", "GET", f"/api/v1/history/{K}/events")
    assert not auth.scope_allows("history-read", "GET", f"/api/v1/history/{K}/events/x")
    assert not auth.scope_allows("history-read", "POST", f"/api/v1/history/{K}/events")
    assert not auth.scope_allows("history-read", "GET", "/api/v1/history/x-1/events")
    print("History: read reaches the history's reading calls and /info, nothing else; a "
          "fleet-scoped token no history  OK")


def test_settings_and_deletion(a, sessions):
    K = data.MAPPING_KEY
    for token in TOKENS.values():
        for method, path, body in (("PUT", "/api/v1/history/settings", {"default_mb": 50}),
                                   ("PUT", f"/api/v1/history/{K}/settings", {"mb": 10}),
                                   ("DELETE", f"/api/v1/history/{GONE}", None)):
            st, _d, _ = api(a, method, path, token, body)
            assert st == 403, (token, method, path, st)
    op = sessions["op"]
    st, _d, _ = ui(a, op, "PUT", f"/api/history/{K}/settings", {"mb": 10})
    assert st == 403, st
    st, _d, _ = ui(a, op, "DELETE", f"/api/history/{GONE}")
    assert st == 403, st
    admin = sessions["admin"]
    st, doc, _ = ui(a, admin, "PUT", f"/api/history/{K}/settings", {"mb": 7})
    assert st == 200 and doc["limit_mb"] == 7 and doc["own_limit"], (st, doc)
    st, doc, _ = ui(a, admin, "PUT", f"/api/history/{K}/settings", {"mb": 0})
    assert st == 400 and doc["error"] == "validation", doc
    st, doc, _ = ui(a, admin, "PUT", "/api/history/m-nosuchline/settings", {"mb": 5})
    assert st == 404, (st, doc)
    st, doc, _ = ui(a, admin, "PUT", "/api/history/settings", {"default_mb": 250})
    assert st == 200 and doc["default_mb"] == 250 and "totals" in doc, doc
    with open(a.state.store.path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["history"] == {"default_mb": 250, "lines": {K: {"mb": 7}}}, saved["history"]
    actions = [r.get("action") for r in a.state.read_audit()]
    assert "history_line" in actions and "history_default" in actions, actions
    st, doc, _ = ui(a, admin, "DELETE", f"/api/history/{GONE}")
    assert st == 200 and doc["done"] == "deleted", doc
    assert not os.path.isdir(os.path.join(a.state.history.folder, GONE))
    assert "history_delete" in [r.get("action") for r in a.state.read_audit()]
    st, doc, _ = ui(a, admin, "PUT", f"/api/history/{K}/settings", {})
    assert st == 200 and not doc["own_limit"], doc
    # Settings -> Traffic history: admins only
    st, page, _ = ui(a, admin, "GET", "/settings")
    assert st == 200 and 'id="traffic-history"' in page and "Old-PLC" not in page, st
    st, page, _ = ui(a, op, "GET", "/settings")
    assert st == 200 and 'id="traffic-history"' not in page
    for path, fields in (("/settings/history", {"default_mb": "120"}),
                         ("/settings/history/line", {"key": K, "mode": "off"}),
                         ("/settings/history/delete", {"key": data.BUS_KEY})):
        st, _t, _h = a.call("POST", path, fields={**fields, "_csrf": CSRF},
                            headers={"Cookie": op})
        assert st == 403, (path, st)
    st, _t, h = a.call("POST", "/settings/history", fields={"default_mb": "120", "_csrf": CSRF},
                       headers={"Cookie": admin})
    assert st == 303 and a.state.config.history.default_mb == 120, st
    st, _t, h = a.call("POST", "/settings/history", fields={"default_mb": "0", "_csrf": CSRF},
                       headers={"Cookie": admin})
    assert st == 400 and a.state.config.history.default_mb == 120, st
    st, _t, h = a.call("POST", "/settings/history/line",
                       fields={"key": K, "mode": "off", "_csrf": CSRF}, headers={"Cookie": admin})
    assert st == 303 and a.state.config.history.lines[K] == {"off": True}, st
    st, _t, h = a.call("POST", "/settings/history/line",
                       fields={"key": K, "mode": "default", "_csrf": CSRF},
                       headers={"Cookie": admin})
    assert st == 303 and K not in a.state.config.history.lines
    # the mapping's own settings never carry the history's
    st, doc, _ = api(a, "PATCH", f"/api/v1/mappings/{data.MAPPING_ID}", TOKENS["operator"],
                     {"history": {"off": True}})
    assert K not in a.state.config.history.lines, (st, doc)
    st, form, _ = ui(a, op, "GET", f"/api/mappings/{data.MAPPING_ID}/form")
    assert st == 200 and "default_mb" not in form and 'name="history' not in form
    print("sizes and deletions: no token (an admin's neither), an admin's session yes "
          "(config.json, audit), an operator no; Settings -> Traffic history for admins; "
          "the mapping form and PATCH carry none  OK")


def test_events_and_paging(a):
    K, many = data.MAPPING_KEY, "m-a00000000009"
    op = TOKENS["operator"]
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?session=1", op)
    sids = {e["sid"] for e in doc["events"]}
    assert sids <= {0, 1} and 1 in sids, sids
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?dir=to&type=to_device", op)
    assert doc["events"] and all(e["dir"] == "to" for e in doc["events"]), doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?qhex=01%2003%2004", op)
    assert len(doc["events"]) == 1 and doc["events"][0]["hex"].startswith("010304"), doc
    assert doc["sessions"] == {}, doc   # (a reply to every client: session 0)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?q=LOGIN", op)
    assert len(doc["events"]) == 1 and doc["sessions"]["1"]["user"] == "ali", doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?from=2027-01-15T08:00:00.010Z"
                               "&to=2027-01-15T08:00:00.012Z", op)
    assert [e["no"] for e in doc["events"]] and all(
        data.START + 10**7 <= e["ts"] <= data.START + 12 * 10**6 for e in doc["events"]), doc
    for bad in ("dir=sideways", "type=nothing", "from=yesterday", "limit=0", "order=up",
                "cursor=x", "can_id=zz", "session=x"):
        st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?{bad}", op)
        assert st == 400 and doc["error"] == "validation", (bad, st, doc)
    st, _d, _ = api(a, "GET", "/api/v1/history/m-nosuchline/events", op)
    assert st == 404
    st, _d, _ = api(a, "GET", "/api/v1/history/nothing/events", op)
    assert st == 404
    # paging across segments, both orders: no gap, no repeat
    with HistoryReader(os.path.join(a.state.history.folder, many)) as r:
        assert len(r.segments()) >= 2
        every = [e.no for e in r.iter_events()]
    for order in ("asc", "desc"):
        seen, cursor = [], None
        while True:
            path = f"/api/v1/history/{many}/events?limit=700&order={order}" + (
                f"&cursor={cursor}" if cursor else "")
            st, doc, _ = api(a, "GET", path, op)
            assert st == 200, doc
            seen += [e["no"] for e in doc["events"]]
            cursor = doc["next"]
            if not cursor:
                break
        assert seen == (every if order == "asc" else every[::-1]), order
    # a tail after "last"
    st, doc, _ = api(a, "GET", f"/api/v1/history/{many}/events?order=asc&cursor={every[-1]}", op)
    assert doc["events"] == [] and doc["complete"], doc
    # Modbus: a gateway always, another mapping on request
    st, doc, _ = api(a, "GET", f"/api/v1/history/{data.GATEWAY_KEY}/events", op)
    mb = [e for e in doc["events"] if e.get("modbus")]
    assert len(mb) == 5, doc
    resp = next(e for e in mb if e["modbus"][0]["kind"] == "response")
    assert resp["modbus"][0]["values"] == [7, 9] and resp["modbus"][0]["rtt_ms"] == 1.0, resp
    assert resp["meta"] == {"unit": 1, "tid": 5}, resp
    assert any(e["modbus"][0].get("crc") == "bad" for e in mb), mb
    st, doc, _ = api(a, "GET", f"/api/v1/history/{data.GATEWAY_KEY}/events?modbus=0", op)
    assert not any(e.get("modbus") for e in doc["events"])
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events", op)
    assert not any(e.get("modbus") for e in doc["events"])
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?modbus=1", op)
    assert len([e for e in doc["events"] if e.get("modbus")]) == 2, doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{data.GATEWAY_KEY}/events", TOKENS["viewer"])
    assert not any(e.get("modbus") or e.get("hex") for e in doc["events"])
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/sessions?limit=2", op)
    assert [s["sid"] for s in doc["sessions"]] == [3, 2] and doc["next"] == "2", doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/sessions?cursor=2", op)
    assert [s["sid"] for s in doc["sessions"]] == [1] and doc["sessions"][0]["duration_s"]
    print("events: filters, a time range, bad values 400, unknown lines 404; cursor paging "
          "across segments in both orders without gaps or repeats, a tail; Modbus for a "
          "gateway always, for a mapping on request, never for a viewer; sessions paged  OK")


def test_downloads_and_verify(a, sessions):
    K = data.MAPPING_KEY
    st, text, h = api(a, "GET", f"/api/v1/history/{K}/export?format=text&utc=1&modbus=1",
                      TOKENS["operator"])
    assert st == 200 and "RTU unit 1 FC03" in text, st
    assert 'filename="PLC-1_history.log"' in header(h, "content-disposition"), h
    audit = a.state.read_audit()
    rec = next(r for r in audit if r.get("action") == "api_history_export")
    assert rec["user"] == "api-token:operator" and K in rec["detail"] and "text" in rec["detail"]
    st, h, _blob = a.call("GET", f"/api/v1/history/{K}/export?format=raw",
                         headers={"Authorization": f"Bearer {TOKENS['reader']}"})
    tmp = tempfile.mkdtemp(prefix="s2n_hw_")
    try:
        # (the test client decodes bodies as text: fetch the zip through the exporter's
        # own iterator to get its bytes)
        assert st == 200 and header(h, "content-type") == "application/zip"
        zpath = os.path.join(tmp, "a.zip")
        st2, _t, _h = ui(a, sessions["op"], "GET", f"/api/history/{K}/export?format=csv&gzip=1")
        assert st2 == 200 and header(_h, "content-type") == "application/gzip"
        from ser2netweb.history import export as hx
        with open(zpath, "wb") as fh:
            for piece in hx.iter_export(a.state.history.reader(K), "raw"):
                fh.write(piece)
        assert zipfile.is_zipfile(zpath) and verify_path(zpath)["ok"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert "history_export" in [r.get("action") for r in a.state.read_audit()]
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=candump", TOKENS["operator"])
    assert st == 400, (st, doc)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=zip", TOKENS["operator"])
    assert st == 400, (st, doc)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/verify", TOKENS["viewer"])
    assert st == 200 and doc["status"] == "verified" and doc["ok"], doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}", TOKENS["viewer"])
    assert doc["chain"] == "verified", doc
    print("downloads: streamed with a file name, audited (REST and web UI), gzip, a raw "
          "archive that verifies; formats for another kind of line refused; verify  OK")


def test_pages_and_notice(a, sessions):
    view, admin = sessions["view"], sessions["admin"]
    st, page, _ = ui(a, view, "GET", f"/api/mappings/{data.MAPPING_ID}/history")
    assert st == 200 and "data-history" in page and 'data-content="0"' in page, st
    assert 'name="q"' not in page, "a viewer gets no search in the traffic"
    # the panel's tabs by role: the log for everybody, the trace files for operators
    tabs = re.findall(r'data-mh-tab="(\w+)"', page)
    assert tabs == ["traffic", "log"], tabs
    assert f'hx-get="/api/mappings/{data.MAPPING_ID}/log?in=history"' in page
    st, log, _ = ui(a, view, "GET", f"/api/mappings/{data.MAPPING_ID}/log?in=history")
    assert st == 200 and 'hx-target="#mh-log"' in log and 'id="panel-title"' not in log
    st, page, _ = ui(a, sessions["op"], "GET", f"/api/mappings/{data.MAPPING_ID}/history")
    assert 'data-content="1"' in page and 'name="q"' in page and "data-h-delete" not in page
    assert re.findall(r'data-mh-tab="(\w+)"', page) == ["traffic", "log", "traces"]
    assert f'hx-get="/api/mappings/{data.MAPPING_ID}/traces?in=history"' in page
    st, page, _ = ui(a, admin, "GET", f"/api/mappings/{data.GATEWAY_ID}/history")
    assert 'data-modbus="always"' in page and "data-h-delete" in page
    assert 'data-history-slot="replay"' in page and "data-h-replay-range" in page
    assert "data-h-cover-hint" in page and "data-h-resize" in page, "an admin's size link"
    st, page, _ = ui(a, sessions["op"], "GET", f"/api/mappings/{data.GATEWAY_ID}/history")
    assert "data-h-cover-hint" in page and "data-h-resize" not in page
    st, page, _ = ui(a, view, "GET", f"/can/{data.BUS_ID}")
    assert st == 200 and 'id="tab-history"' in page and 'data-key="c-b00000000001"' in page
    assert "history.js" in page
    st, page, _ = ui(a, view, "GET", f"/history/{data.MAPPING_KEY}")
    assert st == 200 and "data-history" in page, st
    assert '<a class="btn sm" id="history-all" href="/history">← All history</a>' in page
    assert '<a href="/history" title="The traffic history of every line of every node">' \
        'All history</a>' in page, "the top bar's link"
    st, page, _ = ui(a, view, "GET", "/history/m-nosuchline")
    assert st == 404, st
    st, page, _ = ui(a, admin, "GET", "/")
    assert 'id="history-notice"' in page and "history.js" in page, "the admin's notice"
    assert 'id="history-notice-fit"' not in page, "the sizes fit this disk"
    # a disk too small for the sizes: the notice warns as Settings does, with its numbers
    saved = storage.space
    storage.space = lambda _p: (300 * 1024 * 1024, 1024 * 1024 * 1024)
    try:
        st, page, _ = ui(a, admin, "GET", "/")
        st, settings_page, _ = ui(a, admin, "GET", "/settings")
    finally:
        storage.space = saved
    fit = page.split('id="history-notice-fit">', 1)[1].split("</p>", 1)[0]
    # (the history's own floor on a 1 GB disk: the shared 256 MB + its 64 MB minimum margin)
    assert "short" in fit and "300 MB free now" in fit and "below 320 MB free" in fit, fit
    assert fit in settings_page, "the same sentence and numbers as Settings"
    st, page, _ = ui(a, view, "GET", "/")
    assert 'id="history-notice"' not in page
    st, rows, _ = ui(a, view, "GET", "/api/status")
    assert st == 200 and f'id="m-{data.MAPPING_ID}-history"' in rows, "every role's button"
    st, _t, h = a.call("POST", "/settings/history/notice", fields={"_csrf": CSRF},
                       headers={"Cookie": sessions["op"]})
    assert st == 403
    st, _t, h = a.call("POST", "/settings/history/notice", fields={"_csrf": CSRF},
                       headers={"Cookie": admin})
    assert st == 303, st
    st, page, _ = ui(a, admin, "GET", "/")
    assert 'id="history-notice"' not in page, "read once: gone"
    print("pages: a mapping's panel (viewer without search, admin with size and deletion, "
          "the replay slot), the CAN bus page's tab, /history/<key>; the dashboard's notice "
          "for admins until read  OK")


def test_searches_one_per_user():
    s = hroutes.Work()
    ali, veli = ("events", "ali", "m-x"), ("events", "veli", "m-x")
    first = s.begin(ali)
    second = s.begin(ali)
    other = s.begin(veli)
    assert first.is_set() and not second.is_set() and not other.is_set()
    s.end(ali, first)   # (the older one ending leaves the newer)
    assert s.running(ali)
    s.end(ali, second)
    assert not s.running(ali) and s.running(veli)
    s.close()

    class SlowReader:
        def iter_events(self, *a, **kw):
            for i in range(1, 10**6):
                yield types.SimpleNamespace(no=i)

    cancel = threading.Event()
    cancel.set()
    page = hroutes.page_of(SlowReader(), None, None, {}, None, 500, "asc", 3.0, cancel)
    assert page["cancelled"] and not page["complete"] and page["next"] == "1", page
    print("pages: a user's newer page of a line ends the older, a cancelled page says where "
          "to go on  OK")


def test_metrics_and_notifications(a):
    st, text, _ = api(a, "GET", "/api/v1/metrics", TOKENS["admin"])
    assert st == 200, st
    line = f'line="{data.MAPPING_KEY}",kind="mapping",name="PLC-1"'
    assert f"ser2net_history_bytes{{{line}}}" in text, text[-2000:]
    assert f"ser2net_history_coverage_seconds{{{line}}}" in text
    assert f"ser2net_history_recording{{{line}}} 0" in text
    assert "# TYPE ser2net_history_bytes gauge" in text
    assert f"ser2net_history_chain_ok{{{line}}} 1" in text   # (verified above)
    assert {"history_paused", "history_gap", "history_broken"} <= set(NOTIFY_EVENTS)
    assert not {"history_paused", "history_gap", "history_broken"} & set(NOTIFY_DEFAULT_EVENTS)
    old = AppConfig.from_dict({"notifications": {"enabled": True, "events": ["device_lost"],
                                                 "webhook_url": "https://example.com/h"}})
    assert old.notifications.events == ["device_lost"], "a saved list keeps what it has"

    from ser2netweb import notify

    class Store:
        def __init__(self):
            self.u = {"paused": "", "error": "", "totals": {"gaps": 0, "bytes": 0}}

        def usage(self):
            return self.u

    store = Store()
    sent = []
    hist = types.SimpleNamespace(present=lambda: {"m-x1": ("mapping", "PLC-9", {})},
                                 store=lambda key: store)

    async def verify(key):
        return {"status": "broken", "broken_at": 3, "problem": "changed"}
    hist.verify = verify
    state = types.SimpleNamespace(history=hist, log=lambda m: None,
                                  config=types.SimpleNamespace(notifications=types.SimpleNamespace(
                                      enabled=True, events=["history_paused", "history_gap",
                                                            "history_broken"],
                                      repeat_s=0, mask_personal_data=False)))
    n = notify.Notifier(state)
    n.emit = lambda event, key, name, detail="", **kw: sent.append((event, key, name, detail))

    async def go():
        n.check_history(1000.0)
        assert sent == [], sent   # (the first look: what it has now is no news)
        store.u = {"paused": "disk-low", "error": "no room", "totals": {"gaps": 1, "bytes": 40}}
        n.check_history(1030.0)
        n.check_history(1060.0)   # (still paused: not again)
        n.check_history(1000.0 + notify.HISTORY_FIRST_VERIFY_S + 1)
        await n._history_verifying
    asyncio.run(go())
    events = [e[0] for e in sent]
    assert events == ["history_paused", "history_gap", "history_broken"], sent
    assert "no room" in sent[0][3] and "40 bytes" in sent[1][3] and "segment 3" in sent[2][3]
    print("metrics: ser2net_history_* per line; notifications history_paused (once), "
          "history_gap, history_broken (the daily check), not in a saved list  OK")


def test_replay_slot():
    """The replay lanes' templates plug into the History tab's slot when they exist."""
    import jinja2

    from ser2netweb.web.server import TEMPLATES_DIR

    env = jinja2.Environment(loader=jinja2.ChoiceLoader([
        jinja2.DictLoader({"_history_replay_mapping.html":
                           '<div id="plugged" data-key="{{ history.key }}"></div>'}),
        jinja2.FileSystemLoader(TEMPLATES_DIR)]),
        autoescape=True)
    env.globals["_"] = lambda s, **kw: s % kw if kw else s
    ctx = {"key": data.MAPPING_KEY, "label": "PLC-1", "kind": "mapping", "content": True,
           "is_admin": False, "modbus": "option", "encoding": "utf-8", "formats": [],
           "default_mb": 100, "max_mb": 100000, "page": 500}
    page = env.get_template("_history.html").render(history=ctx, base="")
    slot = page.split('data-history-slot="replay">', 1)[1]
    assert slot.lstrip().startswith(f'<div id="plugged" data-key="{data.MAPPING_KEY}">'), slot[:200]
    page = env.get_template("_history.html").render(history={**ctx, "kind": "can",
                                                             "key": data.BUS_KEY}, base="")
    assert 'id="plugged"' not in page, "no CAN plug-in: an empty slot"
    # the serial lane's Replay box, as shipped: loaded for an operator, nothing for a viewer
    real = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES_DIR), autoescape=True)
    real.globals["_"] = env.globals["_"]
    page = real.get_template("_history.html").render(history=ctx, base="/s2n")
    slot = page.split('data-history-slot="replay">', 1)[1]
    assert slot.lstrip().startswith(
        f'<div hx-get="/s2n/api/history/{data.MAPPING_KEY}/replay" hx-trigger="load"'), slot[:200]
    page = real.get_template("_history.html").render(history={**ctx, "content": False}, base="")
    assert "/replay" not in page.split('data-history-slot="replay">', 1)[1].split("</div>", 1)[0]
    print("replay slot: _history_replay_<kind>.html is included when it exists; a mapping's "
          "is the serial Replay box, for operators  OK")


def test_actor_shown(a, sessions):
    """auth and via of a session and a line event reach the History tab, which shows them
    next to the user name: an account named like a cluster call is told apart from one."""
    from ser2netweb.history.store import HistoryStore
    key = "m-a000000000a7"
    clock = data.Clock()
    st = HistoryStore(os.path.join(a.state.history.folder, key), key, limit=10 * 1024 * 1024,
                      label="actors", kind="mapping", wall_ns=clock.wall, ref_ns=clock.ref)
    real = st.open_session("raw", "10.0.0.5:1", "ali (via nodeA)", "operator", auth="cluster",
                           via="nodeA")
    fake = st.open_session("raw", "10.0.0.6:1", "ali (via nodeA)", "operator", auth="local")
    st.event("live-change", "ali (via nodeA)", 0, auth="cluster", via="nodeA")
    st.to_device(real, b"a")
    st.to_device(fake, b"b")
    st.close()
    for who in (TOKENS["viewer"], TOKENS["operator"]):
        status, doc, _ = api(a, "GET", f"/api/v1/history/{key}/events?order=asc", who)
        assert status == 200, (status, doc)
        assert doc["sessions"][str(real)]["auth"] == "cluster", doc["sessions"]
        assert doc["sessions"][str(real)]["via"] == "nodeA"
        assert doc["sessions"][str(fake)]["auth"] == "local"
        assert "via" not in doc["sessions"][str(fake)]
        ev = next(e for e in doc["events"] if e["type"] == "line_event")
        assert ev["attrs"]["auth"] == "cluster" and ev["attrs"]["via"] == "nodeA", ev
        status, doc, _ = api(a, "GET", f"/api/v1/history/{key}/sessions", who)
        by = {s["sid"]: s for s in doc["sessions"]}
        assert by[real]["auth"] == "cluster" and by[real]["via"] == "nodeA"
        assert by[fake]["auth"] == "local"
    st_, page, _ = ui(a, sessions["view"], "GET", f"/history/{key}")
    assert st_ == 200
    import html
    texts = json.loads(html.unescape(page.split('data-texts="', 1)[1].split('"', 1)[0]))
    assert texts["auths"]["cluster"] and texts["auths"]["local"] and "{0}" in texts["via"]
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "ser2netweb", "web",
                           "static", "history.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert "self.userText(s)" in js and "this.userText(s)" in js and "self.userText(a)" in js
    assert 'this.t("via", o.via)' in js
    print("actors: a session's and a line event's auth and via reach the History tab, shown "
          "next to the user name (a lookalike name told apart)  OK")


def test_can_text():
    """history.js's canText (its code, run with node): a remote request has the length it
    asks for."""
    node = shutil.which("node")
    if not node:
        print("SKIP: node is not installed: history.js's canText is not run")
        return
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "ser2netweb",
                           "web", "static", "history.js"), encoding="utf-8") as fh:
        js = fh.read()
    code = [re.search(p, js, re.S) for p in (
        r"\n  function pad\(.*?\n", r"\n  History\.prototype\.hexText = .*?\n  \};\n",
        r"\n  History\.prototype\.canText = .*?\n  \};\n")]
    assert all(code), code
    events = [({"can_id": 0x7DF | 0x40000000, "len": 0, "can_len": 8, "hex": ""}, "7DF [8] RTR"),
              ({"can_id": 0x7DF | 0x40000000, "len": 0, "hex": ""}, "7DF [0] RTR"),
              ({"can_id": 0x123, "len": 2, "can_len": 2, "hex": "0a0b"}, "123 [2] 0A 0B"),
              ({"can_id": 0x98FF50E5, "len": 1, "hex": "01", "result": "refused"},
               "18FF50E5x [1] 01 (refused)")]
    script = ("function History() {}" + "".join(m.group(0) for m in code if m)
              + "var h = new History();"
              "process.stdout.write(JSON.stringify(JSON.parse(require('fs').readFileSync(0, "
              "'utf8')).map(function (e) { return h.canText(e); })));")
    out = subprocess.run([node, "-e", script], input=json.dumps([e for e, _t in events]),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [t for _e, t in events], out.stdout
    print("the History tab's CAN frames: a remote request's length (node)  OK")


def test_texts_in_the_pages_language(a, sessions):
    """3.6.1: the History tab's calls answer in the page's language (the REST API stays
    English); the download formats are titled in it; a delete the system refuses says what
    failed, its text (and path) in the log only."""
    K = data.MAPPING_KEY
    tr = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..",
                                     "ser2netweb", "locale", "tr.json"), encoding="utf-8"))
    op, view = sessions["op"] + "; ser2net_lang=tr", sessions["view"] + "; ser2net_lang=tr"
    for query, text in (("session=x", tr["{0} is a whole number, not {1}"].format("session",
                                                                                 "'x'")),
                        ("qhex=zz", tr["qhex is bytes in hexadecimal (01 A2 ff), not {0}"]
                         .format("'zz'"))):
        st, doc, _ = ui(a, op, "GET", f"/api/history/{K}/events?{query}")
        assert st == 400 and doc["detail"] == text, (query, st, doc)
    st, doc, _ = ui(a, op, "GET", f"/api/history/{data.BUS_KEY}/events?can_id=xyz")
    assert st == 400 and doc["detail"].startswith("can_id onaltılık"), doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?session=x", TOKENS["operator"])
    assert st == 400 and doc["detail"] == "session is a whole number, not 'x'", doc
    st, doc, _ = ui(a, view, "GET", f"/api/history/{K}/events?q=abc")
    assert st == 403 and doc["detail"] == tr[
        "the traffic itself (bytes, frames, a search in them, a download that holds them) is "
        "for operators and admins"], doc
    st, page, _ = ui(a, op, "GET", f"/api/mappings/{data.MAPPING_ID}/history")
    assert f'value="text">{tr["Text (trace format)"]}</option>' in page, "the formats"
    assert f'value="raw">{tr["Raw archive (.zip)"]}</option>' in page
    st, doc, _ = api(a, "GET", "/api/v1/history/archive", TOKENS["admin"])
    assert {"name": "raw", "title": "Raw archive (.zip)"} in doc["formats"]["mapping"], doc
    # a delete the system refuses: what failed, not the system's text with its path
    real = a.state.history.delete

    async def refused(key, **_kw):
        raise PermissionError(13, "Permission denied", "/srv/secret-place/m-x/00000001.s2h")

    a.state.history.delete = refused
    try:
        st, doc, _ = ui(a, sessions["admin"] + "; ser2net_lang=tr", "DELETE",
                        f"/api/history/{GONE}")
    finally:
        a.state.history.delete = real
    assert st == 409 and doc["error"] == "conflict" and "secret-place" not in doc["detail"], doc
    assert doc["detail"].startswith("Bu trafik geçmişinin dosyaları"), doc
    assert any("secret-place" in line and GONE in line for line in a.lines), "in the log"
    print("the History tab's answers in the page's language (REST English), the formats "
          "titled in it, a refused delete without the system's text  OK")


def test_openapi(a):
    st, spec, _ = api(a, "GET", "/api/v1/openapi.json")
    paths = spec["paths"]
    for method, path, _role, _name in hroutes.CALLS:
        assert method.lower() in paths["/history" + path], (method, path)
    assert spec["info"]["version"] == "1.14.0"
    print("OpenAPI: every history call described  OK")


def test_settings_only_deleted_lines():
    """#241: Settings -> Traffic history must render (HTTP 200) when every mapping and CAN
    bus has been deleted while deleted lines still hold history on disk."""
    cfg = config(mappings=config()["mappings"][:1], can_buses=[])
    with App(cfg) as a:
        data.build_mapping(a.state.history.folder)
        admin = sign_in(a, "admin")
        st, _body, _h = a.call("DELETE", f"/api/mappings/{data.MAPPING_ID}",
                               headers={"Cookie": admin, "X-CSRF-Token": CSRF})
        assert st == 200, st
        lines = a.loop.run_until_complete(a.state.history.lines())
        assert [i for i in lines if not i["deleted"]] == [], lines
        assert [i["key"] for i in lines if i["deleted"]] == [data.MAPPING_KEY], lines
        for lang in ("en", "tr"):
            st, page, _ = ui(a, f"{admin}; ser2net_lang={lang}", "GET", "/settings")
            assert st == 200, (lang, st)
            assert 'id="traffic-history"' in page, lang
            assert ("history-deleted" in page and data.MAPPING_KEY in page
                    and "UTC" in page), lang
    print("Settings with zero active lines and deleted history lines (EN + TR): HTTP 200  OK")


def test_template_macro_scopes():
    """#241: no Jinja macro defined inside an if/for block may be called outside that block."""
    import glob
    from jinja2 import nodes
    from ser2netweb.web.server import make_templates

    env = make_templates().env
    tpl_root = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "ser2netweb", "web", "templates")
    for path in sorted(glob.glob(os.path.join(tpl_root, "**", "*.html"), recursive=True)):
        with open(path, encoding="utf-8") as fh:
            ast = env.parse(fh.read())
        rel = os.path.relpath(path, tpl_root)
        # Map each macro name -> tuple of enclosing If/For branch containers at its definition
        defined: dict[str, list[tuple[tuple[int, str], ...]]] = {}
        calls: list[tuple[str, int, tuple[tuple[int, str], ...]]] = []

        def walk(node, scope: tuple[tuple[int, str], ...]) -> None:
            if isinstance(node, nodes.Macro):
                defined.setdefault(node.name, []).append(scope)
                for child in node.body:
                    walk(child, scope)
                return
            if isinstance(node, nodes.Call) and isinstance(node.node, nodes.Name):
                calls.append((node.node.name, node.lineno, scope))
            if isinstance(node, nodes.If):
                walk(node.test, scope)
                for child in node.body:
                    walk(child, (*scope, (id(node), "body")))
                for i, elif_node in enumerate(node.elif_):
                    walk(elif_node, (*scope, (id(node), f"elif{i}")))
                for child in node.else_:
                    walk(child, (*scope, (id(node), "else")))
                return
            if isinstance(node, nodes.For):
                walk(node.iter, scope)
                for child in node.body:
                    walk(child, (*scope, (id(node), "for")))
                for child in node.else_:
                    walk(child, (*scope, (id(node), "forelse")))
                return
            for child in node.iter_child_nodes():
                walk(child, scope)

        walk(ast, ())
        for name, lineno, call_scope in calls:
            if name not in defined:
                continue
            ok = any(call_scope[:len(def_scope)] == def_scope for def_scope in defined[name])
            assert ok, (f"{rel}:{lineno}: macro {name!r} called outside the conditional block "
                        "where it was defined")
    print("templates: every Jinja macro is defined in a scope covering all its call sites  OK")


if __name__ == "__main__":
    test_searches_one_per_user()
    test_replay_slot()
    test_settings_only_deleted_lines()
    test_template_macro_scopes()
    test_can_text()
    with App(config()) as a:
        fill(a)
        sessions = {u: sign_in(a, u) for u in ("admin", "op", "view")}
        test_who_sees_what(a, sessions)
        test_scopes(a)
        test_events_and_paging(a)
        test_downloads_and_verify(a, sessions)
        test_pages_and_notice(a, sessions)
        test_metrics_and_notifications(a)
        test_settings_and_deletion(a, sessions)
        test_actor_shown(a, sessions)
        test_texts_in_the_pages_language(a, sessions)
        test_openapi(a)
    print("\nPASS: the traffic history in the web layer")
