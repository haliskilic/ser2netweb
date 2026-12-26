"""The traffic history's web layer at its edges (ser2netweb/web/routes/history.py): what
tests/history/test_history_web.py leaves out. In this process (tests/_asgi.py), on the
histories of tests/_history_data.py.

Checked:
  * query values refused with their reason (400): a flag that is no boolean, a CAN mask
    that is no hexadecimal number, a text mode that is none; a CAN id with a mask selects
    exactly the frames whose masked id matches; a key that is no line key is 404;
  * a line whose store is open (the manager started): its record count and open sessions;
    a raw archive of it is anchored at the store's chain head, taken once per
    FLUSH_EVERY_S for every download of that line, and the archive verifies;
  * a raw archive with a filter, BLF without python-can (501), an invalid default size
    (400, config.json unchanged);
  * a caller whose places are all taken gets 429 busy (sessions, events, verify, a
    download) and gets in again once one is given back; a HEAD of a download (the History
    tab asks it first) answers for the places its GET needs: busy while they are taken,
    also when the reads' are free, and it keeps none;
  * an events page cut at its size: "last" is the last event it has, so going on from it
    (as from "next") leaves nothing out, in both orders;
  * a BLF download's first look at python-can (an import) in a worker thread, its refusal
    in the page's language still;
  * a client that goes away while an events page is being made ends that page's work;
  * the parts on their own: the endpoint wrappers (no token: the least role; a role too
    low: 403), Who's properties, a meter whose allowance is used up, a close that fails,
    a settle that is a coroutine, the OpenAPI parameters of an unknown call;
  * a replay (web/routes/replay.py): the box's form (a session, a custom range, minutes
    back; what it does not offer refused) and a REST body that is no object (400).

Run: python3 tests/history/test_history_web_edges.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from unittest import mock
import types
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from tests import _history_data as data

from starlette.requests import Request

from ser2netweb import i18n
from ser2netweb.engine.modbus import rtu_wrap
from ser2netweb.history.reader import verify_path
from ser2netweb.web import auth
from ser2netweb.web.routes import history as hroutes

PW = "history-edges-pass-1"
CSRF = "history-edges-csrf"
TOKENS = {"viewer": "s2n_hedge_viewer_token", "operator": "s2n_hedge_operator_token",
          "admin": "s2n_hedge_admin_legacy_token"}
K, BUS = data.MAPPING_KEY, data.BUS_KEY


def config() -> dict:
    def user(name, role):
        return {"username": name, "password_hash": auth.hash_password(PW), "role": role,
                "pwd_version": 1}

    return {
        "instance_id": "4157000000000002",
        "users": [user("admin", "admin"), user("op", "operator"), user("view", "viewer")],
        "api_token_hash": auth.hash_token(TOKENS["admin"]), "api_token_role": "admin",
        "api_tokens": [
            {"id": "00000000000000d1", "name": "viewer",
             "sha256": auth.hash_token(TOKENS["viewer"]), "role": "viewer",
             "created": 1700000000, "expires": 0},
            {"id": "00000000000000d2", "name": "operator",
             "sha256": auth.hash_token(TOKENS["operator"]), "role": "operator",
             "created": 1700000000, "expires": 0}],
        "mappings": [
            {"id": data.MAPPING_ID, "name": "PLC-1", "enabled": False,
             "serial": {"port": "/dev/s2n-hedge-a1"}, "network": {"port": 47121}},
            {"id": data.GATEWAY_ID, "name": "Modbus-GW", "enabled": False,
             "serial": {"port": "/dev/s2n-hedge-a2"},
             "network": {"port": 47122, "protocol": "modbus"}}],
        "can_buses": [{"id": data.BUS_ID, "name": "bench", "enabled": False,
                       "adapter": {"backend": "sim", "channel": "hedge"}}]}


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


def ui(a, cookie, method, path, body=None):
    hdrs = {"Cookie": cookie}
    if method != "GET":
        hdrs["X-CSRF-Token"] = CSRF
    st, h, text = a.call(method, path, json_body=body, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


async def _raw(app, path, headers, disconnect=False):
    """One GET whose body is kept as bytes (App.call decodes it as text); `disconnect`: the
    client is gone as soon as the request is read."""
    p, _, q = path.partition("?")
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
             "http_version": "1.1", "method": "GET", "scheme": "http", "path": p,
             "raw_path": p.encode(), "query_string": q.encode(), "root_path": "",
             "headers": [(b"host", b"127.0.0.1:8080")] + [
                 (k.lower().encode(), v.encode()) for k, v in headers.items()],
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
    out = {"status": 0, "headers": {}, "body": b""}
    done, first = asyncio.Event(), [True]

    async def receive():
        if first[0]:
            first[0] = False
            return {"type": "http.request", "body": b"", "more_body": False}
        if not disconnect:
            await done.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in msg["headers"]}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
            if not msg.get("more_body"):
                done.set()

    await asyncio.wait_for(app(scope, receive, send), 60)
    return out["status"], out["headers"], out["body"]


def raw_get(a, path, token):
    return a.loop.run_until_complete(_raw(a.app, path, {"Authorization": f"Bearer {token}"}))


def poll(check, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return check()


# ---------------------------------------------------------------------------- tests
def test_query_values(a):
    admin = TOKENS["admin"]
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/events?text=maybe", admin)
    assert st == 400 and doc["error"] == "validation", (st, doc)
    assert doc["detail"] == "text is true or false, not 'maybe'", doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{BUS}/events?can_id=100&can_mask=zz", admin)
    assert st == 400 and doc["detail"] == "can_mask is a hexadecimal number, not 'zz'", doc
    # 0x100 under the mask 0x700: the standard ids 0x100..0x1FF (0x123, 0x1F0), not the
    # 29-bit one nor the remote frame 0x7DF
    st, doc, _ = api(a, "GET", f"/api/v1/history/{BUS}/events?can_id=100&can_mask=700", admin)
    assert st == 200, (st, doc)
    assert sorted(e["can_id"] for e in doc["events"]) == [0x123, 0x1F0], doc["events"]
    assert all(e["type"] == "can_rx" for e in doc["events"]), doc["events"]
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=text&content=nope", admin)
    assert st == 400 and doc["detail"].startswith("content is one of hex"), (st, doc)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=raw&session=1", admin)
    assert st == 400 and "no filter but the time range" in doc["detail"], (st, doc)
    for bad in ("zzz", "m-", "x-a00000000001"):
        st, doc, _ = api(a, "GET", f"/api/v1/history/{bad}", TOKENS["viewer"])
        assert st == 404 and doc == {"error": "not_found"}, (bad, st, doc)
    print("query values: a flag, a CAN mask, a text mode refused with their reason; an id "
          "under a mask selects its frames; a raw archive takes no filter; no line: 404  OK")


def test_blf_without_python_can(a):
    saved = sys.modules.get("can", None)
    had = "can" in sys.modules
    sys.modules["can"] = None   # (import can raises ImportError)
    try:
        st, doc, _ = api(a, "GET", f"/api/v1/history/{BUS}/export?format=blf", TOKENS["admin"])
    finally:
        if had:
            sys.modules["can"] = saved
        else:
            del sys.modules["can"]
    assert st == 501 and doc["error"] == "unavailable", (st, doc)
    assert "python-can" in doc["detail"], doc
    print("a BLF download without python-can: 501 unavailable, saying what to install  OK")


def test_invalid_default_size(a, admin_cookie):
    before = a.state.config.history.default_mb

    def on_disk():
        try:
            with open(a.state.store.path, "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    saved = on_disk()
    for value in (-1, 0, 10**9, "ten"):
        st, doc, _ = ui(a, admin_cookie, "PUT", "/api/history/settings", {"default_mb": value})
        assert st == 400 and doc["error"] == "validation" and doc["detail"], (value, st, doc)
        assert a.state.config.history.default_mb == before, value
    assert on_disk() == saved, "config.json was written for a refused size"
    st, doc, _ = ui(a, admin_cookie, "PUT", "/api/history/settings", {"default": 5})
    assert st == 400 and doc["error"] == "invalid_request", (st, doc)
    print("an invalid default size: 400 with the reason, nothing changed or saved  OK")


def test_busy(a, op_cookie):
    calls = hroutes.calls_of(a.state)
    work = calls.work
    real_enter = work.enter

    async def quick_enter(kind, user, group="", privileged=False, wait_s=0.0):
        return await real_enter(kind, user, group, privileged, wait_s=0.2)

    work.enter = quick_enter
    held = []
    try:
        for _ in range(hroutes.USER_READS):
            assert work._take("read", "op"), "a free place"
            held.append("read")
        for _ in range(hroutes.USER_DOWNLOADS):
            assert work._take("download", "op", "", True), "a free place"
            held.append("download")
        for path in (f"/api/history/{K}/sessions", f"/api/history/{K}/events",
                     f"/api/history/{K}/verify", f"/api/history/{K}/export?format=csv"):
            st, doc, h = ui(a, op_cookie, "GET", path)
            assert st == 429 and doc["error"] == "busy", (path, st, doc)
            assert header(h, "retry-after") == "2", h
        assert work.held("read", "op") == hroutes.USER_READS
        work.leave("read", "op")
        held.remove("read")
        st, doc, _ = ui(a, op_cookie, "GET", f"/api/history/{K}/sessions")
        assert st == 200 and doc["sessions"], (st, doc)
        st, doc, _ = ui(a, "", "GET", f"/api/history/{K}/sessions")   # (no session)
        assert st == 401 and doc == {"error": "unauthorized"}, (st, doc)
    finally:
        work.enter = real_enter
        for kind in held:
            work.leave(kind, "op", "", kind == "download")
    assert work.held("read", "op") == 0 and work.held("download", "op") == 0
    print("busy: a caller with all their places taken gets 429 (Retry-After) on sessions, "
          "events, verify and downloads, and gets in once one is free  OK")


def test_head_asks_for_the_downloads_places(a, op_cookie, view_cookie):
    """The History tab asks HEAD before it leaves for a download's address: a GET that
    would be refused as busy is refused there, so the tab says it and stays."""
    work = hroutes.calls_of(a.state).work
    real_enter = work.enter

    async def quick_enter(kind, user, group="", privileged=False, wait_s=0.0):
        return await real_enter(kind, user, group, privileged, wait_s=0.2)

    def ask(cookie, path):
        out = []
        for method in ("HEAD", "GET"):
            st, h, _ = a.call(method, path, headers={"Cookie": cookie})
            out.append((st, header(h, "retry-after")))
        return out

    text, lists = (f"/api/history/{K}/export?format={f}" for f in ("text", "sessions-csv"))
    held: list = []

    def hold(*place):
        assert work._take(*place), place
        held.append(place)

    work.enter = quick_enter
    try:
        for _ in range(hroutes.USER_DOWNLOADS):
            hold("download", "op", "", True)
        assert ask(op_cookie, text) == [(429, "2")] * 2, ask(op_cookie, text)
        for _ in range(hroutes.USER_LISTS):
            hold("list", "view")
        assert ask(view_cookie, lists) == [(429, "2")] * 2, ask(view_cookie, lists)
        # one place free: the HEAD says so and keeps none (the GET that follows has it)
        work.leave(*held.pop(hroutes.USER_DOWNLOADS - 1))
        before = work.held("download"), work.held("list"), work.held("read")
        assert ask(op_cookie, text) == [(200, None)] * 2, ask(op_cookie, text)
        assert poll(lambda: (work.held("download"), work.held("list"),
                             work.held("read")) == before), (work._held, before)
        # a download needs no read's place, nor does its HEAD
        for _ in range(hroutes.USER_READS):
            hold("read", "op")
        assert ask(op_cookie, text) == [(200, None)] * 2, ask(op_cookie, text)
    finally:
        work.enter = real_enter
        for place in held:
            work.leave(*place)
    assert not work._held and not any(work._total.values()), (work._held, work._total)
    print("a HEAD of a download: busy while the places its GET needs are taken (a viewer's "
          "session list: the viewers'), else its headers, no place kept  OK")


def test_last_of_a_cut_page(a):
    """A page cut where its answer grew past PAGE_BYTES (Modbus decoded: more than the
    reading estimated): "last" is the last event given, not the last one read."""
    key, n = "m-a000000000c9", 60
    st_ = data._store(a.state.history.folder, key, "polls", "mapping", data.Clock())
    sid = st_.open_session("modbus-tcp", "10.0.0.7:5020", "", "")
    regs = bytes(range(250))   # (125 registers, as a large poll reads)
    for i in range(n):
        st_.to_device(sid, rtu_wrap(1, bytes([3, 0, 0, 0, 125])))
        st_.from_device(rtu_wrap(1, bytes([3, 250]) + regs), sid, unit=1, tid=i)
    st_.close_session(sid, "client-closed")
    st_.close()
    base = f"/api/v1/history/{key}/events?limit=5000&modbus=1&type=from_device"

    def walk(order, by):
        got, cursor, cut = [], "", 0
        for _ in range(4 * n):
            st, doc, _ = api(a, "GET", f"{base}&order={order}" + (
                f"&cursor={cursor}" if cursor != "" else ""), TOKENS["operator"])
            assert st == 200, (st, doc)
            nos = [e["no"] for e in doc["events"]]
            got += nos
            if doc["full"]:
                assert doc["last"] == nos[-1] == int(doc["next"]) and not doc["complete"], \
                    (order, doc["last"], doc["next"], nos[-1])
                cut += 1
            if doc["complete"]:
                return got, cut
            cursor = doc[by]
        raise AssertionError(f"{order}, by {by}: no end")

    page_bytes = hroutes.PAGE_BYTES
    hroutes.PAGE_BYTES = 40_000
    try:
        for order in ("asc", "desc"):
            by_next, cut = walk(order, "next")
            assert len(by_next) == len(set(by_next)) == n and cut >= 2, (len(by_next), cut)
            by_last, _cut = walk(order, "last")
            assert by_last == by_next, (order, len(by_last), "of", len(by_next))
    finally:
        hroutes.PAGE_BYTES = page_bytes
    print("an events page cut at its size: last is the last event it has; going on from "
          "last or from next gives every event once, in both orders  OK")


def test_blf_checked_off_the_loop(a, op_cookie):
    """The first look at python-can imports it (a tenth of a second here, more on a small
    board): the bridges and every other request do not wait for it."""
    real, looks = hroutes.hx.check, []

    def check(fmt, kind):
        looks.append((fmt, threading.current_thread() is threading.main_thread(),
                      i18n.current()))
        raise hroutes.hx.FormatUnavailable(i18n._(
            "BLF files are written through python-can, which is not installed: pip install "
            "python-can"))

    hroutes.hx.check = check
    try:
        st, doc, _ = ui(a, op_cookie + "; ser2net_lang=tr", "GET",
                        f"/api/history/{BUS}/export?format=blf")
    finally:
        hroutes.hx.check = real
    assert looks == [("blf", False, "tr")], looks
    assert st == 501 and doc["detail"].startswith("BLF dosyaları python-can ile"), (st, doc)
    print("BLF: python-can looked for in a worker thread, in the page's language  OK")


def test_client_gone_ends_the_page(a):
    real = hroutes.events_answer
    seen = {}

    def slow(reader, flt, start, end, cursor, limit, order, content, text, modbus,
             encoding, cancel):
        seen["started"] = True
        seen["cancelled"] = cancel.wait(20)   # (until the call says the client is gone)
        return real(reader, flt, start, end, cursor, limit, order, content, text, modbus,
                    encoding, cancel)

    hroutes.events_answer = slow
    try:
        t0 = time.monotonic()
        st, _h, body = a.loop.run_until_complete(_raw(
            a.app, f"/api/v1/history/{K}/events",
            {"Authorization": f"Bearer {TOKENS['operator']}"}, disconnect=True))
        took = time.monotonic() - t0
    finally:
        hroutes.events_answer = real
    assert seen.get("started") and seen.get("cancelled") is True, seen
    assert took < 15, took
    doc = json.loads(body)
    assert st == 200 and doc["cancelled"] is True and doc["complete"] is False, (st, doc)
    assert hroutes.calls_of(a.state).work.held("read") == 0
    print(f"a client gone during an events page: its making told to end ({took:.2f} s), "
          "its place given back  OK")


def test_live_store(a):
    a.loop.run_until_complete(a.state.history.start())
    try:
        st_ = a.state.history.store(K)
        assert st_ is not None, "the manager opened the line's store"
        sid = st_.open_session("raw", "10.0.0.99:1234", "op", "operator")
        st_.to_device(sid, b"live bytes\r\n")
        line = {}

        def seen_open():   # (the store's writer thread counts it: soon, not at once)
            line.update(api(a, "GET", f"/api/v1/history/{K}", TOKENS["viewer"])[1])
            return line.get("open_sessions") == 1

        assert poll(seen_open), line
        assert isinstance(line["records"], int) and line["records"] > 0, line
        assert line["recording"] is True and line["content"] is False, line
        work = hroutes.calls_of(a.state).work
        assert K not in work._heads
        st, h, blob = raw_get(a, f"/api/v1/history/{K}/export?format=raw", TOKENS["operator"])
        assert st == 200 and h["content-type"] == "application/zip", (st, h)
        taken, head = work._heads[K]
        assert head is not None and head.get("seq") is not None, head
        st, h, blob2 = raw_get(a, f"/api/v1/history/{K}/export?format=raw", TOKENS["admin"])
        assert st == 200 and work._heads[K] == (taken, head), "the head is taken again"
        tmp = tempfile.mkdtemp(prefix="s2n-hedge-")
        try:
            for i, b in enumerate((blob, blob2)):
                path = os.path.join(tmp, f"{i}.zip")
                with open(path, "wb") as fh:
                    fh.write(b)
                assert zipfile.is_zipfile(path)
                result = verify_path(path)
                assert result["ok"], result
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        st_.close_session(sid, "client-closed")
        # (a download writes what the line collected first: the bytes just written are in)
        st, text, _ = api(a, "GET", f"/api/v1/history/{K}/export?format=jsonl",
                          TOKENS["operator"])
        assert st == 200 and b"live bytes\r\n".hex() in text, (st, text[-500:])
    finally:
        a.loop.run_until_complete(a.state.history.close())
    print("a live line: its records and open sessions; a raw archive anchored at its chain "
          "head, taken once for two downloads; both archives verify  OK")


# ---------------------------------------------------------------------------- the parts
def _request(state=None, token=None, user=None, path="/api/v1/history"):
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"",
             "headers": [], "client": ("192.0.2.4", 1234), "state": {}}
    req = Request(scope)
    if token is not None:
        req.state.api_token = token
    if user is not None:
        req.state.user = user
    return req


def test_endpoint_wrappers():
    got = []

    async def handler(request, who):
        got.append(who)
        return hroutes._error(200, "ok")

    resp = asyncio.run(hroutes._api_endpoint(None, handler, "viewer")(_request()))
    assert resp.status_code == 200 and got[-1].user == "api-token", got
    assert got[-1].role == "viewer" and got[-1].rest and got[-1].ip == "192.0.2.4"
    viewer = types.SimpleNamespace(role="viewer", audit_label="api-token:v", scope="",
                                   scopes=())
    resp = asyncio.run(hroutes._api_endpoint(None, handler, "operator")(_request(token=viewer)))
    assert resp.status_code == 403, resp.status_code
    assert json.loads(resp.body) == {"error": "forbidden",
                                     "detail": "an operator or admin token is needed"}
    assert len(got) == 1, "the handler ran for a refused call"
    assert hroutes.who_of_session(_request()) is None
    who = hroutes.Who("admin", "admin", "admin", "::1", False)
    assert who.admin_session and who.content
    assert not hroutes.Who("admin", "admin", "admin", "::1", True).admin_session
    assert not hroutes.Who("op", "operator", "op", "::1", False).admin_session
    reader = hroutes.Who("t", "viewer", "t", "::1", True, "", ("history-read",))
    assert reader.content and not reader.admin_session
    print("the wrappers: no token is the least role, a role too low is 403 before the "
          "handler; Who: an admin's session only is admin_session  OK")


def test_meter_and_close():
    meter = hroutes._Meter()
    sent = []

    async def send(msg):
        sent.append(msg)

    asyncio.run(meter.send(send, {"type": "http.response.body", "body": b"x" * 10}))
    assert meter.sent == 10 and len(sent) == 1
    meter.allow = 0
    try:
        asyncio.run(meter.send(send, {"type": "http.response.body", "body": b"y"}))
    except hroutes.SlowClient as e:
        assert "bytes/s" in str(e), e
    else:
        raise AssertionError("a used-up allowance sent on")
    assert len(sent) == 1, "a piece went out after the allowance was used up"

    class Failing:
        closed = 0

        def close(self):
            Failing.closed += 1
            raise OSError("already gone")

    hroutes._close(Failing())          # (no exception: the download ends either way)
    hroutes._close(object())           # (nothing to close)
    assert Failing.closed == 1
    pull = hroutes._Pull(iter([b"a", b"b"]), pool=None)
    assert pull.next() == b"a"
    pull.stop()
    assert pull.next() is None and pull.cancel.is_set()
    print("the meter refuses a client whose allowance is used up; a close that fails is "
          "swallowed; a stopped pull gives nothing more  OK")


def test_settle_and_openapi():
    calls_done = []

    async def settle(key):
        await asyncio.sleep(0)
        calls_done.append(key)

    state = types.SimpleNamespace(history=types.SimpleNamespace(settle=settle))
    calls = hroutes.HistoryCalls(state)
    try:
        asyncio.run(calls._settle("m-x"))
        assert calls_done == ["m-x"], calls_done
        state.history = types.SimpleNamespace(settle=lambda key: calls_done.append(key))
        asyncio.run(calls._settle("m-y"))
        assert calls_done == ["m-x", "m-y"], calls_done
        state.history = types.SimpleNamespace()
        asyncio.run(calls._settle("m-z"))   # (a history without settle: nothing to do)
    finally:
        calls.work.close()
    names = {p["name"] for p in hroutes.query_parameters("export")}
    assert {"format", "gzip", "content", "can_mask"} <= names, names
    try:
        hroutes.query_parameters("verify")
    except ValueError as e:
        assert str(e) == "verify"
    else:
        raise AssertionError("an unknown call has no query parameters")
    print("a settle that is a coroutine is awaited, a plain one called; the OpenAPI "
          "parameters of an unknown call: ValueError  OK")


def test_replay_form():
    from ser2netweb.engine.replay import ReplayRefused
    from ser2netweb.web.routes import replay as rroutes

    spec = rroutes._form_spec(K, {"range": "session", "session": "3", "mode": "timed"})
    assert spec.session == 3 and spec.from_ns is None, spec
    spec = rroutes._form_spec(K, {"range": "custom", "from": "1800000000000000000",
                                  "to": "2027-01-15T08:00:01Z", "idle": "2", "hours": "1"})
    assert spec.from_ns == 1800000000000000000 and spec.to_ns == 1800000001000000000, spec
    assert spec.idle_s == 120 and spec.max_s == 3600, spec
    t0 = time.time_ns()
    spec = rroutes._form_spec(K, {"range": "15"})
    assert t0 - 15 * 60 * 10**9 <= spec.from_ns <= time.time_ns() - 15 * 60 * 10**9, spec
    for form, said in (({"range": "7"}, "Choose what to replay."),
                       ({"range": "soon"}, "Choose what to replay."),
                       ({"range": "5", "idle": "a while"}, "idle is not a number."),
                       ({"range": "5", "hours": "1h"}, "hours is not a number.")):
        try:
            rroutes._form_spec(K, form)
        except ReplayRefused as e:
            assert e.code == "invalid" and str(e) == said, (form, e.code, str(e))
        else:
            raise AssertionError(f"{form}: taken")
    print("the replay box's form: a session, a custom range, minutes back; a range it does "
          "not offer and numbers that are none refused  OK")


def test_folder_not_readable(a):
    """A line's folder that can't be listed now: 503 with a text, the system's own only in
    the log."""
    reader = a.state.history.reader(K)

    def fails():
        raise OSError(24, "Too many open files", "/data/history/x")

    with mock.patch.object(reader, "segments", fails):
        for call in ("sessions", "events"):
            st, doc, _ = api(a, "GET", f"/api/v1/history/{K}/{call}", TOKENS["operator"])
            assert st == 503 and doc["error"] == "unavailable", (call, st, doc)
            assert "can't be read now" in doc["detail"] and "/data" not in doc["detail"], doc
    assert sum("its files can't be read now: [Errno 24]" in x for x in a.lines) == 2, a.lines
    print("a folder that can't be listed: 503, the reason in the log  OK")


def test_refused_replay_keeps_the_form(a, cookie):
    from html import unescape
    st, _h, page = a.call("POST", f"/api/history/{K}/replay", headers={
        "Cookie": cookie, "X-CSRF-Token": CSRF}, fields={
        "range": "custom", "from": "2027-01-15T08:00:00Z", "to": "2027-01-15T09:00:00Z",
        "mode": "reply", "speed": "4", "loop": "1", "port": "15001", "idle": "30",
        "hours": "2", "bind": "192.0.2.7", "allowed": "", "_csrf": CSRF})
    page = unescape(page)
    assert st == 200 and "data-replay-error" in page, (st, page[:300])
    for part in ('value="custom" selected', 'value="2027-01-15T08:00:00Z"', 'value="30"',
                 'value="2027-01-15T09:00:00Z"', 'value="reply" selected', 'value="4"',
                 'value="1" checked', 'value="15001"', 'value="192.0.2.7"'):
        assert part in page, part
    assert page.count(" selected") == 2, page
    st, _h, page = a.call("GET", f"/api/history/{K}/replay?session=3",
                          headers={"Cookie": cookie})
    assert st == 200 and 'value="session" selected' in page and page.count(" selected") == 1
    for body in ({"session": 1e400}, {"speed": 10 ** 400}, {"idle_s": 10 ** 400}):
        st, doc, _ = api(a, "POST", f"/api/v1/history/{K}/replay", TOKENS["operator"],
                         json.loads(json.dumps(body)))
        assert st == 400 and doc["error"] == "invalid", (list(body), st, doc)
    print("a refused replay's box keeps what was typed; numbers beyond a float refused  OK")


def test_replay_body(a):
    for body in ([1, 2], "replay", 5):
        st, doc, _ = api(a, "POST", f"/api/v1/history/{K}/replay", TOKENS["operator"], body)
        assert st == 400 and doc == {"error": "invalid_json", "detail": "object expected"}, \
            (body, st, doc)
    st, _h, text = a.call("POST", f"/api/v1/history/{K}/replay", raw_body=b"{not json",
                          headers={"Authorization": f"Bearer {TOKENS['operator']}",
                                   "Content-Type": "application/json"})
    assert st == 400 and json.loads(text) == {"error": "invalid_json"}, (st, text)
    assert a.state.replays.list(None, content=True) == [], "a replay started"
    print("a replay's REST body that is no object: 400, nothing started  OK")


def main() -> None:
    t0 = time.monotonic()
    test_endpoint_wrappers()
    test_meter_and_close()
    test_settle_and_openapi()
    test_replay_form()
    with App(config()) as a:
        data.build_all(a.state.history.folder)
        test_query_values(a)
        test_blf_without_python_can(a)
        test_invalid_default_size(a, sign_in(a, "admin"))
        op = sign_in(a, "op")
        test_busy(a, op)
        test_head_asks_for_the_downloads_places(a, op, sign_in(a, "view"))
        test_last_of_a_cut_page(a)
        test_blf_checked_off_the_loop(a, op)
        test_client_gone_ends_the_page(a)
        test_replay_body(a)
        test_folder_not_readable(a)
        test_refused_replay_keeps_the_form(a, sign_in(a, "admin"))
        test_live_store(a)
    print(f"\nPASS: the traffic history's web layer at its edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
