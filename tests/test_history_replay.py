"""Replay of a mapping's traffic history as a virtual device (issue #205, engine/replay.py,
web/routes/replay.py).

Checked, on the web app in this process (tests/_asgi.py) with the history running and
traffic written into a mapping's line:
  * timed: a client of the replay's port gets the device side as recorded, in order, with
    the recorded gaps (speed 1) or at once (speed 0), again with loop; what it sends is
    dropped; nothing is written to the mapping's line or its serial port;
  * request/response: a recorded request gets its recorded answer (the next one each time,
    round and round), bytes that are no request are skipped; one session only; a Modbus
    gateway's line speaks Modbus/TCP (the client's transaction id, the unit map; 0x0B for a
    request never recorded);
  * the port takes only the mapping's allowed client IPs; it closes when idle and at its
    time limit (at most 24 h: more is refused); the REST API, the jobs list, Stop;
  * replay-start, replay-client and replay-end are LINE_EVENTs (by the user who started /
    stopped it), replay_start / replay_stop / replay_end audit records;
  * refusals: a viewer (token or session) may list but not start or stop; nothing to
    replay, a deleted mapping, another mapping's port, too many at once; invalid input;
  * the web UI's Replay box: the form for operators only, the list, start and stop.

Run: python3 tests/test_history_replay.py
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from _asgi import App, cookies
from _server import free_port

from ser2netweb.engine import modbus
from ser2netweb.engine import replay as replay_mod
from ser2netweb.history import records as R
from ser2netweb.history.manager import mapping_key
from ser2netweb.history.reader import HistoryReader
from ser2netweb.web.auth import hash_password, hash_token

PW = "hist-replay-pass-1"
CSRF = "hist-replay-csrf"
OP_T, VIEW_T = "s2n_replay-op", "s2n_replay-view"
A, B, G = "a00000000001", "b00000000001", "c00000000001"
OUT, ONE = "d00000000001", "e00000000001"   # a connect-out mapping, one with 1 connection
ADMIN_T = "s2n_replay-admin"


def config() -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("op", "operator"), ("view", "viewer"))]

    def m(mid, name, **net):
        return {"id": mid, "name": name, "enabled": False,
                "serial": {"port": f"/dev/s2n-replay-{mid}"},
                "network": {"bind_ip": "127.0.0.1", "port": free_port(), "max_connections": 4,
                            **net}}
    return {"users": users,
            "api_tokens": [
                {"id": "00000000000000f1", "name": "robot", "sha256": hash_token(OP_T),
                 "role": "operator", "created": time.time(), "expires": 0},
                {"id": "00000000000000f2", "name": "watch", "sha256": hash_token(VIEW_T),
                 "role": "viewer", "created": time.time(), "expires": 0},
                {"id": "00000000000000f3", "name": "root", "sha256": hash_token(ADMIN_T),
                 "role": "admin", "created": time.time(), "expires": 0}],
            "mappings": [m(A, "alpha"), m(B, "beta", allowed_client_ips=["10.9.9.9"]),
                         {**m(G, "gw", protocol="modbus"),
                          "options": {"modbus_unit_map": {"9": 1}}},
                         {**m(OUT, "out"), "network": {
                             "mode": "client", "remote_host": "10.1.2.3", "remote_port": 5000,
                             "bind_ip": "0.0.0.0"}},
                         {**m(ONE, "one"), "network": {
                             "bind_ip": "127.0.0.1", "port": free_port(),
                             "max_connections": 1}}]}


class Client:
    def __init__(self, a: App, token: str = "", user: str = "") -> None:
        self.a = a
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}",
                            "X-CSRF-Token": CSRF, "HX-Request": "true"}

    def call(self, method: str, path: str, body=None, fields=None):
        st, _h, text = self.a.call(method, path, json_body=body, fields=fields,
                                   headers=self.headers)
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text


def events(a: App, key: str) -> list:
    store = a.state.history.store(key)
    if store is not None:
        store.flush().result(10)
    with HistoryReader(os.path.join(a.state.history.folder, key)) as r:
        return list(r.iter_events())


def audit(a: App) -> str:
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


async def read_until(reader, n: int, timeout: float = 5.0) -> bytes:
    return await asyncio.wait_for(reader.readexactly(n), timeout)


async def silent(reader, seconds: float) -> bytes:
    try:
        return await asyncio.wait_for(reader.read(4096), seconds)
    except asyncio.TimeoutError:
        return b"(nothing)"


def write_traffic(a: App) -> dict:
    """Traffic in the lines of alpha (two sessions, gaps of 0.2 s) and of the gateway."""
    line = a.state.history.line(mapping_key(A))
    s1 = line.open_session("raw", "10.0.0.1:5000")
    line.from_device(b"BOOT\r\n")
    time.sleep(0.2)
    line.to_device(s1, b"Q1")
    line.from_device(b"A1")
    time.sleep(0.2)
    line.to_device(s1, b"Q2")
    line.from_device(b"A2a")
    line.from_device(b"A2b")
    line.close_session(s1)
    time.sleep(0.01)
    s2 = line.open_session("raw", "10.0.0.2:5000")
    line.to_device(s2, b"Q1")
    line.from_device(b"A1-again")
    line.to_device(s2, b"Q3")
    line.from_device(b"A3")
    line.close_session(s2)
    gw = a.state.history.line(mapping_key(G))
    m = gw.open_session("modbus-tcp", "10.0.0.3:5020")
    read = modbus.read_pdu(3, 0, 1)
    gw.to_device(m, modbus.rtu_wrap(1, read), unit=9, tid=1)
    gw.from_device(modbus.rtu_wrap(1, b"\x03\x02\x00\x2a"), m, unit=9, tid=1)
    gw.close_session(m)
    return {"s1": s1, "s2": s2}


def test_replay() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        a.loop.run_until_complete(a.state.history.start())
        try:
            run(a)
            run_review(a)
        finally:
            a.loop.run_until_complete(a.state.replays.close())
            a.loop.run_until_complete(a.state.history.close())


def run(a: App) -> None:
    sids = write_traffic(a)
    key, gkey = mapping_key(A), mapping_key(G)
    robot, watch = Client(a, token=OP_T), Client(a, token=VIEW_T)
    op, view = Client(a, user="op"), Client(a, user="view")
    loop = a.loop
    to_device_before = len([e for e in events(a, key) if e.type == R.TO_DEVICE])

    # ---- timed, as recorded
    st, job = robot.call("POST", f"/api/v1/history/{key}/replay", {"mode": "timed"})
    assert st == 201, job
    assert job["state"] == "running" and job["port"] and job["user"] == "api-token:robot", job
    assert job["address"] == f"127.0.0.1:{job['port']}" and job["local"] is False, job
    assert job["recorded"]["first"] and job["recorded"]["last"], job

    async def timed(port: int, want: bytes, speed_one: bool) -> float:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        t0 = time.monotonic()
        w.write(b"ignored")
        got = await read_until(r, len(want))
        took = time.monotonic() - t0
        w.close()
        assert got == want, got
        return took

    want = b"BOOT\r\nA1A2aA2bA1-againA3"
    took = loop.run_until_complete(timed(job["port"], want, True))
    assert took >= 0.3, took                  # (the two gaps of 0.2 s; coarse clocks)
    st, one = robot.call("GET", f"/api/v1/jobs/{job['id']}")
    assert st == 200 and one["served"] == 1 and one["sent"] == len(want) and \
        one["progress"] == 1.0, one
    # stop it: REST DELETE
    st, one = robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    assert st == 200 and one["state"] == "ended" and one["why"] == "stopped", one
    # as fast as possible, in a loop, one session only
    st, job = robot.call("POST", f"/api/v1/history/{key}/replay",
                         {"mode": "timed", "speed": 0, "loop": True, "session": sids["s2"]})
    assert st == 201, job
    once = b"A1-againA3"   # (session 2's time only: no BOOT, no answers of session 1)

    async def looped(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        got = await read_until(r, 3 * len(once))
        assert got == once * 3, got
        w.close()
    t0 = time.monotonic()
    loop.run_until_complete(looped(job["port"]))
    assert time.monotonic() - t0 < 2.0
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("timed: as recorded with its gaps, as fast as possible, loop, one session  OK")

    # ---- request/response
    st, job = robot.call("POST", f"/api/v1/history/{key}/replay", {"mode": "reply"})
    assert st == 201 and job["recorded"]["requests"] == 3, job

    async def reply(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        for ask, answer in ((b"Q1", b"A1"), (b"Q2", b"A2aA2b"), (b"Q1", b"A1-again"),
                            (b"Q1", b"A1"), (b"zzQ3", b"A3")):
            w.write(ask)
            await w.drain()
            assert await read_until(r, len(answer)) == answer, ask
        w.write(b"NOPE")
        await w.drain()
        assert await silent(r, 0.3) == b"(nothing)"
        w.write(b"Q")          # (half a request, then the rest)
        await w.drain()
        await asyncio.sleep(0.1)
        w.write(b"3")
        await w.drain()
        assert await read_until(r, 2) == b"A3"
        w.close()
    loop.run_until_complete(reply(job["port"]))
    st, one = robot.call("GET", f"/api/v1/jobs/{job['id']}")
    assert one["answered"] == 6 and one["unmatched"] >= 6, one
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    # one session: only its requests are known
    st, job = robot.call("POST", f"/api/v1/history/{key}/replay",
                         {"mode": "reply", "session": sids["s1"]})
    assert st == 201 and job["recorded"]["requests"] == 2, job
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    # a Modbus gateway's line: Modbus/TCP
    st, job = robot.call("POST", f"/api/v1/history/{gkey}/replay", {"mode": "reply"})
    assert st == 201 and job["modbus_tcp"] is True, job

    async def mb(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(modbus.build_tcp_adu(0x4242, 9, modbus.read_pdu(3, 0, 1)))
        head = await read_until(r, 7)
        assert struct.unpack(">HHHB", head) == (0x4242, 0, 5, 9), head
        assert await read_until(r, 4) == b"\x03\x02\x00\x2a"
        w.write(modbus.build_tcp_adu(7, 9, modbus.read_pdu(3, 5, 1)))   # never recorded
        await read_until(r, 7)
        assert await read_until(r, 2) == bytes([0x83, modbus.GATEWAY_TARGET_FAILED])
        w.close()
    loop.run_until_complete(mb(job["port"]))
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("request/response: answers in turn, skipped bytes, one session, Modbus/TCP  OK")

    # nothing reached the line or the device
    assert len([e for e in events(a, key) if e.type == R.TO_DEVICE]) == to_device_before
    assert (a.state.supervisor.status(A) or {}).get("state", "stopped") == "stopped"

    # ---- the events and the audit records
    evs = [e for e in events(a, key) if e.type == R.LINE_EVENT]
    starts = [e for e in evs if e.attrs["what"] == "replay-start"]
    ends = [e for e in evs if e.attrs["what"] == "replay-end"]
    clients = [e for e in evs if e.attrs["what"] == "replay-client"]
    assert len(starts) == 4 and all(e.attrs["user"] == "api-token:robot" for e in starts), starts
    assert len(ends) == 4 and all(e.attrs["why"] == "stopped" and
                                  e.attrs["user"] == "api-token:robot" for e in ends), ends
    assert len(clients) == 3 and clients[0].attrs["peer"].startswith("127.0.0.1:"), clients
    log = audit(a)
    assert log.count("replay_start") == 5 and log.count("replay_stop") == 5, log[-2000:]
    print("replay-start / -client / -end events, replay_start / replay_stop audited  OK")

    # ---- the allow-list, idle close, the time limit
    bkey = mapping_key(B)
    a.state.history.line(bkey).from_device(b"hello")
    job = loop.run_until_complete(a.state.replays.start(
        replay_mod.ReplaySpec.of(bkey, {"mode": "timed"}), user="t"))

    async def refused(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        try:
            assert await asyncio.wait_for(r.read(), 5) == b""  # (127.0.0.1 is not allowed)
        except ConnectionError:  # (Windows: a reset)
            pass
        w.close()
    loop.run_until_complete(refused(job.port))
    assert job.served == 0
    job.spec.idle_s = 0.3                     # (the form's least is 10 s)
    loop.run_until_complete(asyncio.sleep(1.6))
    assert job.state == "ended" and job.why == "idle", job.to_dict()
    st, out = robot.call("POST", f"/api/v1/history/{key}/replay", {"max_s": 86400 + 1})
    assert st == 400 and out["error"] == "invalid", out
    st, out = robot.call("POST", f"/api/v1/history/{key}/replay", {"max_s": 86400})
    assert st == 201 and abs(out["closes_at"] - out["started"] - 86400) < 1, out
    j = a.state.replays.get(out["id"])
    j._deadline = time.monotonic()
    loop.run_until_complete(asyncio.sleep(1.6))
    assert j.state == "ended" and j.why == "time limit", j.to_dict()
    whys = [e.attrs["why"] for e in events(a, key) if e.type == R.LINE_EVENT
            and e.attrs["what"] == "replay-end"]
    assert whys[-1] == "time limit" and "replay_end" in audit(a), whys
    print("allowed client IPs, closed when idle and at the time limit (24 h at most)  OK")

    # ---- refusals and permissions
    st, out = watch.call("POST", f"/api/v1/history/{key}/replay", {})
    assert st == 403, (st, out)
    st, out = watch.call("GET", "/api/v1/jobs")
    assert st == 200 and len(out["jobs"]) >= 6, out
    # (a viewer sees no port or address: the port gives the recorded traffic away)
    assert all(j["port"] is None and j["address"] is None for j in out["jobs"]), out
    st, mine = robot.call("GET", "/api/v1/jobs")
    assert all(j["port"] for j in mine["jobs"]), mine
    st, out = watch.call("GET", f"/api/v1/jobs?line={gkey}")
    assert st == 200 and [j["line"] for j in out["jobs"]] == [gkey], out
    st, out = watch.call("DELETE", f"/api/v1/jobs/{out['jobs'][0]['id']}")
    assert st == 403, (st, out)
    for body, code in (({"mode": "both"}, "invalid"), ({"speed": -1}, "invalid"),
                       ({"from": "yesterday"}, "invalid"), ({"session": "x"}, "invalid"),
                       ({"from": 10, "to": 5}, "invalid"),
                       ({"from": time.time_ns() + 10**12}, "empty")):
        st, out = robot.call("POST", f"/api/v1/history/{key}/replay", body)
        assert out["error"] == code and st == (400 if code == "invalid" else 409), (body, out)
    st, out = robot.call("POST", "/api/v1/history/m-ffffffffffff/replay", {})
    assert st == 404 and out["error"] == "not_found", out
    st, out = robot.call("POST", "/api/v1/history/c-lab/replay", {})
    assert st == 400, out
    taken = a.state.config.get_mapping(B).network.port
    st, out = robot.call("POST", f"/api/v1/history/{key}/replay", {"port": taken})
    assert st == 409 and out["error"] == "port" and "beta" in out["detail"], out
    with mock.patch.object(replay_mod, "REPLAYS_MAX", 1):
        st, first = robot.call("POST", f"/api/v1/history/{key}/replay", {})
        assert st == 201, first
        st, out = robot.call("POST", f"/api/v1/history/{key}/replay", {})
        assert st == 409 and out["error"] == "busy", out
        robot.call("DELETE", f"/api/v1/jobs/{first['id']}")
    print("refusals: viewer token, invalid input, nothing, unknown, port, busy  OK")
    # a deleted mapping: its history stays and replays on 127.0.0.1 only (its allow-list,
    # which refused 127.0.0.1 above, is gone with it)
    st, _ = op.call("DELETE", f"/api/mappings/{B}")
    assert st == 200
    a.loop.run_until_complete(a.state.history.sync())
    st, out = watch.call("POST", f"/api/v1/history/{bkey}/replay", {})
    assert st == 403, out
    st, out = robot.call("POST", f"/api/v1/history/{bkey}/replay", {"mode": "timed"})
    assert st == 201 and out["deleted"] is True and out["name"] == "beta" and \
        out["address"] == f"127.0.0.1:{out['port']}", out

    async def gone(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        assert await read_until(r, 5) == b"hello"
        w.close()
    loop.run_until_complete(gone(out["port"]))
    robot.call("DELETE", f"/api/v1/jobs/{out['id']}")
    assert "beta (m-b00000000001, deleted)" in audit(a), audit(a)[-1500:]
    print("a deleted mapping's history replays on 127.0.0.1 only  OK")

    # ---- the web UI's Replay box
    st, page = view.call("GET", f"/api/history/{key}/replay")
    assert st == 200 and "data-replay" in page and "replay-form" not in page, page[:300]
    st, page = op.call("GET", f"/api/history/{key}/replay?session={sids['s1']}")
    assert st == 200 and 'name="mode"' in page and 'value="session" selected' in page, page
    st, page = view.call("POST", f"/api/history/{key}/replay", fields={"range": "60"})
    assert st == 403, (st, page)
    st, page = op.call("POST", f"/api/history/{key}/replay",
                       fields={"range": "60", "mode": "reply", "port": "0", "idle": "10",
                               "hours": "1"})
    assert st == 200 and "data-replay-done" in page, page
    jid = next(j["id"] for j in a.state.replays.list(key) if j["state"] == "running")
    assert f"replay-stop-{jid}" in page and a.state.replays.get(jid).user == "op", page
    st, page = op.call("GET", f"/api/history/{key}/replays")
    assert st == 200 and jid in page
    st, page = view.call("POST", f"/api/replays/{jid}/stop")
    assert st == 403, (st, page)
    st, page = op.call("POST", f"/api/replays/{jid}/stop")
    assert st == 200 and "data-replay-done" in page and \
        a.state.replays.get(jid).state == "ended", page
    st, page = op.call("POST", f"/api/history/{key}/replay", fields={"range": "nope"})
    assert st == 200 and "data-replay-error" in page, page
    print("web UI: the box, the form for operators, start and stop  OK")


async def lag_probe(stop: asyncio.Event) -> float:
    """The longest the event loop was kept from a 10 ms tick."""
    worst, last = 0.0, time.perf_counter()
    while not stop.is_set():
        await asyncio.sleep(0.01)
        now = time.perf_counter()
        worst = max(worst, now - last - 0.01)
        last = now
    return worst


def run_review(a: App) -> None:
    """The regressions of the review of PR #210."""
    loop = a.loop
    robot, root = Client(a, token=OP_T), Client(a, token=ADMIN_T)
    one, out = mapping_key(ONE), mapping_key(OUT)
    line = a.state.history.line(one)

    # ---- a timed replay never keeps the loop: speed 0 over many small chunks, and a
    # looped single chunk (one timestamp)
    n = 40_000
    for i in range(n):
        line.from_device(b"%07d\n" % i)
    a.state.history.store(one).flush().result(30)

    async def fast(port: int, want: int) -> tuple[float, int]:
        stop = asyncio.Event()
        probe = asyncio.create_task(lag_probe(stop))
        r, w = await asyncio.open_connection("127.0.0.1", port)
        got = 0
        while got < want:
            data = await asyncio.wait_for(r.read(1 << 16), 30)
            assert data, got
            got += len(data)
        w.close()
        stop.set()
        return await probe, got
    st, job = robot.call("POST", f"/api/v1/history/{one}/replay", {"mode": "timed", "speed": 0})
    assert st == 201, job
    worst, got = loop.run_until_complete(fast(job["port"], 8 * n))
    assert got == 8 * n and worst < 0.25, (worst, got)
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    first_ns = job["recorded"]["first"]
    st, job = robot.call("POST", f"/api/v1/history/{one}/replay",
                         {"mode": "timed", "speed": 1, "loop": True,
                          "from": first_ns, "to": first_ns})   # (the first chunk alone)

    async def looped(port: int) -> tuple[float, int]:
        stop = asyncio.Event()
        probe = asyncio.create_task(lag_probe(stop))
        r, w = await asyncio.open_connection("127.0.0.1", port)
        end, got = time.monotonic() + 1.0, 0
        while time.monotonic() < end:
            got += len(await asyncio.wait_for(r.read(1 << 16), 5))
        w.close()
        stop.set()
        return await probe, got
    assert st == 201, job
    worst, got = loop.run_until_complete(looped(job["port"]))
    assert worst < 0.1 and 0 < got <= 8 * 200, (worst, got)   # (a pass takes 10 ms at least)
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("timed: the loop is never kept (speed 0, 40000 chunks; loop on one chunk)  OK")

    # ---- a client that leaves during a recorded gap frees its place at once (max 1)
    line2 = a.state.history.line(mapping_key(A))
    st, job = robot.call("POST", f"/api/v1/history/{one}/replay",
                         {"mode": "timed", "from": first_ns, "to": first_ns + 1})
    line2.from_device(b"x")   # (any traffic: keeps alpha's line busy, nothing more)

    async def leave_and_come(port: int) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        await read_until(r, 8)
        w.close()
        await asyncio.sleep(0.3)
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        got = await read_until(r2, 8)
        w2.close()
        return got
    assert st == 201, job
    assert loop.run_until_complete(leave_and_come(job["port"])) == b"0000000\n"
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("timed: a client gone is let go at once (max_connections 1)  OK")

    # ---- reply mode: linear work on garbage, both of two requests in one read, a request
    # without an answer is not glued to the next one, a flooding client is let go
    rline = a.state.history.line(one)
    sid = rline.open_session("raw", "10.0.0.9:1")
    for i in range(300):
        rline.to_device(sid, b"\xaa" + bytes([i % 256, i // 256]) + bytes(300 + i))
        rline.from_device(b"OK%d" % i)
        time.sleep(0.0005)
    rline.to_device(sid, b"AT\r")
    rline.from_device(b"OK\r\n")
    time.sleep(0.06)
    rline.to_device(sid, b"FIRE\r")           # (no answer)
    time.sleep(0.06)
    rline.to_device(sid, b"ATI\r")
    rline.from_device(b"MODEM\r\n")
    rline.close_session(sid)
    a.state.history.store(one).flush().result(30)
    st, job = robot.call("POST", f"/api/v1/history/{one}/replay",
                         {"mode": "reply", "session": sid})
    assert st == 201 and job["recorded"]["requests"] == 302, job

    async def reply(port: int) -> float:
        stop = asyncio.Event()
        probe = asyncio.create_task(lag_probe(stop))
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"\xaa" * 65536)                  # (starts of requests, all wrong)
        w.write(b"AT\rATI\r")                     # two requests in one write
        await w.drain()
        assert await read_until(r, 11) == b"OK\r\nMODEM\r\n"
        w.write(b"FIRE\rATI\r")
        await w.drain()
        assert await read_until(r, 7) == b"MODEM\r\n"
        w.close()
        stop.set()
        return await probe
    worst = loop.run_until_complete(reply(job["port"]))
    assert worst < 0.25, worst

    async def flood(port: int) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        try:
            for _ in range(40):
                w.write(b"z" * 65536)
                await w.drain()
        except ConnectionError:
            pass
        try:
            return await asyncio.wait_for(r.read(), 10)
        except ConnectionError:
            return b""
    with mock.patch.object(replay_mod, "UNMATCHED_MAX", 256 * 1024):
        assert loop.run_until_complete(flood(job["port"])) == b""
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    assert a.state.replays.get(job["id"]).index is None   # (a finished job keeps no index)
    print("reply: linear on garbage, two requests in one read, unanswered not glued, a "
          "flooding client let go, a finished job drops its index  OK")

    # ---- Modbus: a unit that does not answer does not take the next unit's answer
    gline = a.state.history.line(mapping_key(G))
    m = gline.open_session("modbus-tcp", "10.0.0.3:5020")
    read = modbus.read_pdu(3, 0, 1)
    gline.to_device(m, modbus.rtu_wrap(2, read), unit=2, tid=5)      # (offline: no reply)
    gline.to_device(m, modbus.rtu_wrap(3, read), unit=3, tid=6)
    gline.from_device(modbus.rtu_wrap(3, b"\x03\x02\x00\x07"), m, unit=3, tid=6)
    gline.close_session(m)
    a.state.history.store(mapping_key(G)).flush().result(10)
    st, job = robot.call("POST", f"/api/v1/history/{mapping_key(G)}/replay",
                         {"mode": "reply", "session": m})
    assert st == 201 and job["recorded"]["requests"] == 1, job

    async def mb(port: int) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(modbus.build_tcp_adu(1, 3, read) + modbus.build_tcp_adu(2, 2, read))
        await w.drain()
        assert await read_until(r, 11) == modbus.build_tcp_adu(1, 3, b"\x03\x02\x00\x07")
        await read_until(r, 7)
        assert await read_until(r, 2) == bytes([0x83, modbus.GATEWAY_TARGET_FAILED])
        w.close()
    loop.run_until_complete(mb(job["port"]))
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("modbus: frame by frame, an unanswered request stays unanswered  OK")

    # ---- the reply index counts its memory and stops at its cap; an answer is capped
    with mock.patch.object(replay_mod, "INDEX_MAX_BYTES", 20_000):
        idx = replay_mod.ReplyIndex(False).build(
            os.path.join(a.state.history.folder, one), replay_mod.ReplaySpec(key=one))
    assert idx.truncated and idx.size <= 20_000 and 0 < len(idx) < 302, (idx.size, len(idx))
    print("reply: the index counts its memory and stops at its cap  OK")

    # ---- where it listens: a connect-out mapping on 127.0.0.1 only; an admin's explicit
    # bind address with allowed client IPs; an operator may not give one
    oline = a.state.history.line(out)
    oline.from_device(b"hello out")
    a.state.history.store(out).flush().result(10)
    st, job = robot.call("POST", f"/api/v1/history/{out}/replay", {})
    assert st == 201 and job["local"] is True and \
        job["address"] == f"127.0.0.1:{job['port']}", job
    socks = [s.getsockname()[0] for s in a.state.replays.get(job["id"])._server.sockets]
    assert socks == ["127.0.0.1"], socks
    robot.call("DELETE", f"/api/v1/jobs/{job['id']}")
    st, outp = robot.call("POST", f"/api/v1/history/{out}/replay",
                          {"bind": "127.0.0.1", "allowed": ["127.0.0.1/32"]})
    assert st == 403 and outp["error"] == "forbidden", outp
    st, outp = root.call("POST", f"/api/v1/history/{out}/replay", {"bind": "127.0.0.1"})
    assert st == 400, outp
    st, job = root.call("POST", f"/api/v1/history/{out}/replay",
                        {"bind": "127.0.0.1", "allowed": ["10.9.9.9"]})
    assert st == 201 and job["explicit"] is True and job["local"] is False, job

    async def refused(port: int) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        try:
            return await asyncio.wait_for(r.read(), 5)
        except ConnectionError:
            return b""
        finally:
            w.close()
    assert loop.run_until_complete(refused(job["port"])) == b""   # (127.0.0.1 not allowed)
    root.call("DELETE", f"/api/v1/jobs/{job['id']}")
    print("binding: connect-out on 127.0.0.1 only; an admin's bind + allowed IPs  OK")

    # ---- a replay ends when its mapping's allow-list changes or the mapping is deleted
    st, job = robot.call("POST", f"/api/v1/history/{mapping_key(A)}/replay", {})
    assert st == 201, job
    st, body = robot.call("PATCH", f"/api/v1/mappings/{A}",
                          {"network": {"allowed_client_ips": ["10.1.1.1"]}})
    assert st == 200, body
    loop.run_until_complete(asyncio.sleep(1.5))
    j = a.state.replays.get(job["id"])
    assert j.state == "ended" and j.why == "mapping changed", j.to_dict()
    st, job = robot.call("POST", f"/api/v1/history/{out}/replay", {})
    assert st == 201, job
    st, _ = robot.call("DELETE", f"/api/v1/mappings/{OUT}")
    assert st == 200
    loop.run_until_complete(asyncio.sleep(1.5))
    j = a.state.replays.get(job["id"])
    assert j.state == "ended" and j.why == "mapping deleted", j.to_dict()
    print("a replay ends when its mapping changes or is deleted  OK")

    # ---- the limit holds for starts at once
    async def many(k: int):
        return await asyncio.gather(*(a.state.replays.start(
            replay_mod.ReplaySpec.of(one, {"mode": "timed"}), user="op") for _ in range(k)),
            return_exceptions=True)
    res = loop.run_until_complete(many(20))
    started = [r for r in res if isinstance(r, replay_mod.ReplayJob)]
    busy = [r for r in res if isinstance(r, replay_mod.ReplayRefused) and r.code == "busy"]
    assert len(started) == replay_mod.REPLAYS_MAX and len(busy) == 20 - len(started), res
    loop.run_until_complete(a.state.replays.close())
    print("at most 8 replays, also for starts at once  OK")


def test_parse_time() -> None:
    p = replay_mod.parse_time
    assert p(None) is None and p("") is None and p(5) == 5 and p("123") == 123
    assert p("1970-01-01T00:00:01Z") == 10**9
    assert p("1970-01-01T03:00:01+03:00") == 10**9
    assert p("1970-01-01T00:00:02") == 2 * 10**9     # (no zone: UTC)
    for bad in ("yesterday", True):
        try:
            p(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    print("times: epoch ns or RFC 3339  OK")


def main() -> int:
    test_parse_time()
    test_replay()
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
