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
    time limit (at most 24 h: more is refused); the REST API (/api/v1/replays, POST
    .../stop), the replays list, Stop;
  * replay-start, replay-client and replay-end are LINE_EVENTs (by the user who started /
    stopped it), replay_start / replay_stop / replay_end audit records;
  * refusals: a viewer (token or session) may list but not start or stop; nothing to
    replay, a deleted mapping, another mapping's port, too many at once; invalid input;
  * the web UI's Replay box: the form for operators only, the list, start and stop;
  * the review's and the re-review's regressions (run_review, run_rereview): the loop is
    never kept (timed speed 0, a looped chunk, a crafted reply index), memory (one reader
    per job, a shared and counted cache, small readers, Modbus requests unanswered, the
    same answer kept once), the replays' own threads, matching (two requests in one read,
    a shorter request that begins a longer one, unmatched counted once), half-closed
    clients, Modbus broadcasts, where it listens (connect-out, disabled server, an admin's
    bind keeping TLS), the end on a mapping change, at most 8 at once.

Run: python3 tests/history/test_history_replay.py
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._server import free_port

from ser2netweb.engine import modbus
from ser2netweb.engine import replay as replay_mod
from ser2netweb.history import records as R
from ser2netweb.history.manager import mapping_key
from ser2netweb.history import reader as reader_mod
from ser2netweb.history.reader import HistoryReader
from ser2netweb.web.auth import hash_password, hash_token

PW = "hist-replay-pass-1"
CSRF = "hist-replay-csrf"
OP_T, VIEW_T = "s2n_replay-op", "s2n_replay-view"
A, B, G = "a00000000001", "b00000000001", "c00000000001"
OUT, ONE = "d00000000001", "e00000000001"   # a connect-out mapping, one with 1 connection
RR, G2, O2, TL = "f00000000001", "f00000000002", "f00000000003", "f00000000004"
DN, TR = "f00000000005", "f00000000006"
ADMIN_T = "s2n_replay-admin"


def tls_files(tmp: str) -> tuple[str, str] | None:
    """A self-signed certificate and its key (None without openssl)."""
    if not shutil.which("openssl"):
        return None
    cert, key = os.path.join(tmp, "cert.pem"), os.path.join(tmp, "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout",
                    key, "-out", cert, "-days", "1", "-subj", "/CN=localhost"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert, key


def config(tls: tuple[str, str] | None = None) -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("op", "operator"), ("view", "viewer"))]

    # (enabled: a server mapping's replay listens as it does; a disabled one's is local)
    def m(mid, name, **net):
        return {"id": mid, "name": name, "enabled": True,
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
                         {**m(OUT, "out"), "enabled": False, "network": {
                             "mode": "client", "remote_host": "10.1.2.3", "remote_port": 5000,
                             "bind_ip": "0.0.0.0"}},
                         {**m(ONE, "one"), "network": {
                             "bind_ip": "127.0.0.1", "port": free_port(),
                             "max_connections": 1}},
                         m(RR, "rr", max_connections=8),
                         m(DN, "dn", max_connections=8),
                         m(TR, "tr", max_connections=8),
                         m(G2, "gw2", protocol="modbus"),
                         {**m(O2, "out2"), "enabled": False, "network": {
                             "mode": "client", "remote_host": "10.1.2.3",
                             "remote_port": 5000}}]
            + ([m(TL, "tls", tls=True, tls_cert=tls[0], tls_key=tls[1])] if tls else [])}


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
        store.flush().result(60)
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
    tmp = tempfile.mkdtemp(prefix="s2n-replay-tls-")
    tls = tls_files(tmp)
    try:
        with App(config(tls)) as a:
            a.loop.run_until_complete(a.state.write_config())
            a.loop.run_until_complete(a.state.history.start())
            try:
                run(a)
                run_review(a)
                run_rereview(a, tls is not None)
                run_round4(a, tls is not None)
            finally:
                a.loop.run_until_complete(a.state.replays.close())
                a.loop.run_until_complete(a.state.history.close())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run(a: App) -> None:
    sids = write_traffic(a)
    key, gkey = mapping_key(A), mapping_key(G)
    robot, watch = Client(a, token=OP_T), Client(a, token=VIEW_T)
    op, view = Client(a, user="op"), Client(a, user="view")
    loop = a.loop
    to_device_before = len([e for e in events(a, key) if e.type == R.TO_DEVICE])

    # ---- timed, as recorded
    st, hdrs, text = a.call("POST", f"/api/v1/history/{key}/replay", json_body={
        "mode": "timed"}, headers=robot.headers)
    job = json.loads(text)
    assert st == 201, job
    assert dict(hdrs)["location"] == f"/api/v1/replays/{job['id']}", hdrs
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
    st, one = robot.call("GET", f"/api/v1/replays/{job['id']}")
    assert st == 200 and one["served"] == 1 and one["sent"] == len(want) and \
        one["progress"] == 1.0, one
    # the replays are /api/v1/replays (not a generic /api/v1/jobs: the console's and the
    # bootloader environment's jobs are their own), stopped with POST .../stop like those
    # and a CAN bus's replays; DELETE is no stop
    st, _ = robot.call("DELETE", f"/api/v1/replays/{job['id']}")
    assert st == 405 and robot.call("GET", f"/api/v1/replays/{job['id']}")[1]["state"] == \
        "running", st
    for old in ("/api/v1/jobs", f"/api/v1/jobs/{job['id']}"):
        assert robot.call("GET", old)[0] == 404, old
    # stop it: REST POST .../stop
    st, one = robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    st, one = robot.call("GET", f"/api/v1/replays/{job['id']}")
    assert one["answered"] == 6 and one["unmatched"] >= 6, one
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    # one session: only its requests are known
    st, job = robot.call("POST", f"/api/v1/history/{key}/replay",
                         {"mode": "reply", "session": sids["s1"]})
    assert st == 201 and job["recorded"]["requests"] == 2, job
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    assert len(clients) == 3, clients
    # (no port, address or client address in the line's events: viewers read them; the
    # audit log and the operators' jobs list have the port, the app log the clients)
    for e in starts + ends + clients:
        assert not {"port", "address", "peer"} & set(e.attrs), e.attrs
    assert any("client 127.0.0.1:" in line for line in a.lines), a.lines[-20:]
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
    st, out = watch.call("GET", "/api/v1/replays")
    assert st == 200 and len(out["replays"]) >= 6, out
    # (a viewer sees no port or address: the port gives the recorded traffic away)
    assert all(j["port"] is None and j["address"] is None for j in out["replays"]), out
    st, mine = robot.call("GET", "/api/v1/replays")
    assert all(j["port"] for j in mine["replays"]), mine
    st, out = watch.call("GET", f"/api/v1/replays?line={gkey}")
    assert st == 200 and [j["line"] for j in out["replays"]] == [gkey], out
    st, out = watch.call("POST", f"/api/v1/replays/{out['replays'][0]['id']}/stop")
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
        robot.call("POST", f"/api/v1/replays/{first['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{out['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
            data = await asyncio.wait_for(r.read(1 << 16), 5)
            assert data, got   # (closed: it would read nothing for ever)
            got += len(data)
        w.close()
        stop.set()
        return await probe, got
    assert st == 201, job
    worst, got = loop.run_until_complete(looped(job["port"]))
    # (a pass takes 100 ms at least: at most 10 + 1 in a second; a coarse clock, Windows,
    # gives many chunks the first one's time: a pass is all of them)
    per_pass = sum(len(e.data) for e in events(a, one)
                   if e.type == R.FROM_DEVICE and e.ts == first_ns)
    assert worst < 0.1 and 0 < got <= per_pass * 11, (worst, got, per_pass)
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    a.state.history.store(mapping_key(G)).flush().result(60)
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
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    print("modbus: frame by frame, an unanswered request stays unanswered  OK")

    # ---- the reply index counts its memory and stops at its cap; an answer is capped
    idx = replay_mod.ReplyIndex(False, 200_000).build(   # (its budget: 200 KB)
        os.path.join(a.state.history.folder, one), replay_mod.ReplaySpec(key=one))
    assert idx.truncated and idx.size <= 200_000 and 0 < len(idx) < 302, (idx.size, len(idx))
    print("reply: the index counts its memory and stops at its cap  OK")

    # ---- where it listens: a connect-out mapping on 127.0.0.1 only; an admin's explicit
    # bind address with allowed client IPs; an operator may not give one
    oline = a.state.history.line(out)
    oline.from_device(b"hello out")
    a.state.history.store(out).flush().result(60)
    st, job = robot.call("POST", f"/api/v1/history/{out}/replay", {})
    assert st == 201 and job["local"] is True and \
        job["address"] == f"127.0.0.1:{job['port']}", job
    socks = [s.getsockname()[0] for s in a.state.replays.get(job["id"])._server.sockets]
    assert socks == ["127.0.0.1"], socks
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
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
    root.call("POST", f"/api/v1/replays/{job['id']}/stop")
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


def run_rereview(a: App, tls: bool) -> None:
    """The regressions of the re-review of PR #210, through the app's own replays."""
    loop = a.loop
    robot, root = Client(a, token=OP_T), Client(a, token=ADMIN_T)
    rr, g2, o2 = mapping_key(RR), mapping_key(G2), mapping_key(O2)
    rline = a.state.history.line(rr)
    replays = a.state.replays

    def flush(key: str) -> None:
        a.state.history.store(key).flush().result(30)

    # ---- timed, looped on a short range: one reader for the job, the range read from
    # the history once and shared by its clients and passes; nothing on asyncio's default
    # executor; the memory it kept counted and given back
    rline.from_device(b"tick\r\n")
    flush(rr)
    first_ns = [e.ts for e in events(a, rr) if e.type == R.FROM_DEVICE][-1]

    # (where the history is read and the index built: the threads' names; asyncio's default
    # executor is left alone, the rest of the app uses it meanwhile)
    where: set[str] = set()
    real_take, real_build = replay_mod._Source._take, replay_mod.ReplyIndex.build

    def take(it, pace):
        where.add(threading.current_thread().name.rpartition("_")[0])
        return real_take(it, pace)

    def build(self, folder, spec, cancel=None):
        where.add(threading.current_thread().name.rpartition("_")[0])
        return real_build(self, folder, spec, cancel)

    async def shared() -> replay_mod.ReplayJob:
        job = await replays.start(replay_mod.ReplaySpec.of(rr, {
            "mode": "timed", "speed": 1, "loop": True, "from": first_ns, "to": first_ns}),
            user="op")

        async def client() -> int:
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            got, end = 0, time.monotonic() + 1.0
            while time.monotonic() < end:
                data = await asyncio.wait_for(r.read(1 << 16), 5)
                assert data, got   # (closed: it would read nothing for ever)
                got += len(data)
            w.close()
            return got
        got = await asyncio.gather(*(client() for _ in range(4)))
        assert all(got), got
        return job
    with mock.patch.object(replay_mod._Source, "_take", staticmethod(take)), \
            mock.patch.object(replay_mod.ReplyIndex, "build", build):
        job = loop.run_until_complete(shared())
        idx_job = loop.run_until_complete(replays.start(
            replay_mod.ReplaySpec.of(mapping_key(A), {"mode": "reply"}), user="op"))
    assert where == {"replay-read", "replay-index"}, where
    src = job.source
    assert job.loops >= 8 and src.complete and src.reads <= 2, (job.loops, src.reads)
    assert replays.memory == src.cached + idx_job.index.size > 0, replays.memory
    loop.run_until_complete(replays.stop(job.id))
    loop.run_until_complete(replays.stop(idx_job.id))
    assert replays.memory == 0, replays.memory
    print("timed loop: one reader, read once and shared, off the default executor; the "
          "memory counted and given back  OK")

    # ---- a timed client streams with a small reader: about a block and a batch, not the
    # reader's whole block cache
    n = 60_000
    for i in range(n):
        rline.from_device(b"%07d\n" % i)
    flush(rr)

    async def stream_all() -> int:
        job = await replays.start(replay_mod.ReplaySpec.of(rr, {"mode": "timed", "speed": 0}),
                                  user="op")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        gc.collect()
        tracemalloc.start()
        base = tracemalloc.get_traced_memory()[0]
        got = 0
        while got < 8 * n:
            data = await asyncio.wait_for(r.read(1 << 16), 30)
            assert data, got   # (closed: it would read nothing for ever)
            got += len(data)
        held = tracemalloc.get_traced_memory()[0] - base
        tracemalloc.stop()
        w.close()
        await replays.stop(job.id)
        return held
    # (the decoded blocks the readers of the process share are the engine's, bounded by
    # reader.CACHE_BYTES: kept small here, what the replay itself holds is measured)
    with mock.patch.object(replay_mod, "TIMED_CACHE_MAX", 64 * 1024), \
            mock.patch.object(reader_mod._CACHE, "budget", 256 * 1024):
        held = loop.run_until_complete(stream_all())
    assert held < 4 * 1024 * 1024, held
    print(f"timed: a client streams holding {held / 1e6:.1f} MB  OK")

    # ---- speed 0: what is due goes in one write (not one per recorded chunk)
    writes = []
    real = replay_mod.ReplayJob._write

    def counted(self, client, data):
        writes.append(len(data))
        real(self, client, data)

    async def fast() -> None:
        job = await replays.start(replay_mod.ReplaySpec.of(rr, {"mode": "timed", "speed": 0,
                                                                "from": first_ns + 1}),
                                  user="op")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        got = 0
        while got < 8 * n:
            data = await asyncio.wait_for(r.read(1 << 16), 30)
            assert data, got   # (closed: it would read nothing for ever)
            got += len(data)
        w.close()
        await replays.stop(job.id)
    with mock.patch.object(replay_mod.ReplayJob, "_write", counted):
        loop.run_until_complete(fast())
    assert sum(writes) == 8 * n and len(writes) <= 8 * n // 1024, len(writes)
    print(f"timed speed 0: {n} chunks in {len(writes)} writes  OK")

    # ---- a timed client that half-closes its sending side still gets the stream
    async def half_close() -> bytes:
        job = await replays.start(replay_mod.ReplaySpec.of(rr, {
            "mode": "timed", "speed": 0, "from": first_ns, "to": first_ns}), user="op")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        w.write_eof()                     # (as `nc -N host port < /dev/null`)
        try:
            return await asyncio.wait_for(r.readexactly(6), 5)
        finally:
            w.close()
            await replays.stop(job.id)
    assert loop.run_until_complete(half_close()) == b"tick\r\n"
    print("timed: a client that half-closes gets the stream  OK")

    # ---- reply: linear on a crafted index (64 requests of 4 KB with one 4095-byte prefix),
    # the job's unmatched count right; a shorter request that begins a longer one waits for
    # it; answers in their recorded order, the same answer kept once
    sid = rline.open_session("raw", "10.0.0.7:1")
    for j in range(64):
        rline.to_device(sid, b"A" * 4095 + bytes([0x80 + j]))
        rline.from_device(b"OK%d" % j)
    for ask, answer in ((b"AT", b"SHORT\r\n"), (b"AT\r", b"LONG\r\n")):
        rline.to_device(sid, ask)
        rline.from_device(answer)
        time.sleep(0.06)
    for answer in (b"V1", b"V1", b"V1", b"V2"):
        rline.to_device(sid, b"POLL?")
        rline.from_device(answer)
        time.sleep(0.06)
    rline.close_session(sid)
    flush(rr)
    st, job = robot.call("POST", f"/api/v1/history/{rr}/replay",
                         {"mode": "reply", "session": sid})
    assert st == 201 and job["recorded"]["requests"] == 67, job
    index = replays.get(job["id"]).index
    polled = index.answers[b"POLL?"]
    assert polled.unique == [b"V1", b"V2"] and list(polled.runs) == [3, 1], polled.unique

    async def crafted(port: int) -> float:
        stop = asyncio.Event()
        probe = asyncio.create_task(lag_probe(stop))
        r, w = await asyncio.open_connection("127.0.0.1", port)
        for _ in range(64):
            w.write(b"A" * 4096)
            await w.drain()
        w.write_eof()
        assert await asyncio.wait_for(r.read(), 30) == b""   # (nothing it sent is recorded)
        w.close()
        stop.set()
        return await probe
    t0 = time.monotonic()
    worst = loop.run_until_complete(crafted(job["port"]))
    took = time.monotonic() - t0
    assert worst < 0.1 and took < 20, (worst, took)
    st, one = robot.call("GET", f"/api/v1/replays/{job['id']}")
    assert one["unmatched"] == 64 * 4096 and one["answered"] == 0, one

    async def prefixes(port: int) -> list[bytes]:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        out = []
        w.write(b"AT")
        await w.drain()
        await asyncio.sleep(0.05)
        w.write(b"\r")                    # (the rest of the longer request)
        out.append(await read_until(r, 6))
        w.write(b"AT")                    # (alone: answered once REQUEST_GAP_S passed)
        out.append(await read_until(r, 7))
        for _ in range(5):
            w.write(b"POLL?")
            out.append(await read_until(r, 2))
        w.write(b"zzzzzzzzzz")
        await w.drain()
        await asyncio.sleep(0.1)
        w.close()
        return out
    got = loop.run_until_complete(prefixes(job["port"]))
    assert got == [b"LONG\r\n", b"SHORT\r\n", b"V1", b"V1", b"V1", b"V2", b"V1"], got
    loop.run_until_complete(asyncio.sleep(0.1))
    st, one = robot.call("GET", f"/api/v1/replays/{job['id']}")
    assert one["unmatched"] == 64 * 4096 + 10, one
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    # (one request answered the same many times: one answer kept)
    sid = rline.open_session("raw", "10.0.0.8:1")
    for _ in range(3000):
        rline.to_device(sid, b"\x01\x03\x00\x00\x00\x01\x84\x0a")
        rline.from_device(b"\x01\x03\x02\x00\x2a\x38\x5b")
    rline.close_session(sid)
    flush(rr)
    idx = replay_mod.ReplyIndex(False).build(os.path.join(a.state.history.folder, rr),
                                             replay_mod.ReplaySpec(key=rr, session=sid))
    same = idx.answers[b"\x01\x03\x00\x00\x00\x01\x84\x0a"]
    assert len(same.unique) == 1 and list(same.runs) == [3000] and idx.size < 4096, idx.size
    print(f"reply: linear on a crafted index (worst stall {worst * 1000:.0f} ms), unmatched "
          f"counted once, a shorter request waits for a longer one, answers in order and "
          f"each kept once  OK")

    # ---- Modbus: unanswered requests hold nothing while the index is built; a broadcast
    # write is answered with its echo, as the gateway does, a broadcast read with 0x0B
    gline = a.state.history.line(g2)
    read = modbus.read_pdu(3, 0, 1)
    for s in range(3):
        m = gline.open_session("modbus-tcp", f"10.0.1.{s}:5020")
        for tid in range(20_000):
            gline.to_device(m, modbus.rtu_wrap(2, read), unit=2, tid=tid)   # (offline)
        gline.close_session(m)
    m = gline.open_session("modbus-tcp", "10.0.1.9:5020")
    gline.to_device(m, modbus.rtu_wrap(3, read), unit=3, tid=1)
    gline.from_device(modbus.rtu_wrap(3, b"\x03\x02\x00\x2a"), m, unit=3, tid=1)
    gline.close_session(m)
    flush(g2)
    gc.collect()
    with mock.patch.object(reader_mod._CACHE, "budget", 256 * 1024):   # (the engine's)
        tracemalloc.start()
        idx = replay_mod.ReplyIndex(True).build(os.path.join(a.state.history.folder, g2),
                                                replay_mod.ReplaySpec(key=g2))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert len(idx) == 1 and peak < 8 * 1024 * 1024, (len(idx), peak)
    st, job = robot.call("POST", f"/api/v1/history/{g2}/replay", {"mode": "reply"})
    assert st == 201, job

    async def broadcast(port: int) -> tuple[bytes, bytes]:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        write = modbus.write_single_coil_pdu(5, True)
        w.write(modbus.build_tcp_adu(7, 0, write) + modbus.build_tcp_adu(8, 0, read))
        await w.drain()
        one = await read_until(r, 7 + len(write))
        two = await read_until(r, 9)
        w.close()
        return one, two
    one, two = loop.run_until_complete(broadcast(job["port"]))
    assert one == modbus.build_tcp_adu(7, 0, modbus.write_single_coil_pdu(5, True)), one
    assert two == modbus.build_tcp_adu(8, 0, bytes([0x83, modbus.GATEWAY_TARGET_FAILED])), two
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    print(f"modbus: unanswered requests hold nothing (build peak {peak / 1e6:.1f} MB); a "
          f"broadcast write gets its echo  OK")

    # ---- an operator gets no network port by editing a connect-out mapping into a
    # disabled server; once it is enabled, the replay ends and a new one listens like it
    oline = a.state.history.line(o2)
    oline.from_device(b"hello o2")
    flush(o2)
    st, body = robot.call("PATCH", f"/api/v1/mappings/{O2}",
                          {"network": {"mode": "server", "bind_ip": "127.0.0.1",
                                       "port": free_port()}})
    assert st == 200 and body.get("enabled") is not True, body
    st, job = robot.call("POST", f"/api/v1/history/{o2}/replay", {})
    assert st == 201 and job["local"] is True, job
    st, body = robot.call("PATCH", f"/api/v1/mappings/{O2}", {"enabled": True})
    assert st == 200, body
    loop.run_until_complete(asyncio.sleep(1.5))
    j = replays.get(job["id"])
    assert j.state == "ended" and j.why == "mapping changed", j.to_dict()
    st, job = robot.call("POST", f"/api/v1/history/{o2}/replay", {})
    assert st == 201 and job["local"] is False, job
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    print("binding: a disabled server mapping's replay is local; enabled, as the mapping  OK")

    # ---- an admin's explicit bind keeps a TLS mapping's TLS
    if tls:
        tkey = mapping_key(TL)
        a.state.history.line(tkey).from_device(b"secret over tls")
        flush(tkey)
        st, job = root.call("POST", f"/api/v1/history/{tkey}/replay",
                            {"bind": "127.0.0.1", "allowed": ["127.0.0.1"]})
        assert st == 201 and job["explicit"] is True, job

        async def over_tls(port: int) -> bytes:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            r, w = await asyncio.open_connection("127.0.0.1", port, ssl=ctx)
            got = await read_until(r, 15)
            w.close()
            return got
        assert loop.run_until_complete(over_tls(job["port"])) == b"secret over tls"
        root.call("POST", f"/api/v1/replays/{job['id']}/stop")
        print("binding: an admin's explicit bind keeps the mapping's TLS  OK")
    else:
        print("SKIP binding with TLS: no openssl")


def _folder_now(folder: str) -> str:
    """The files of a line's folder and their sizes (for a test that stalls)."""
    try:
        return ", ".join(f"{n} {os.path.getsize(os.path.join(folder, n))}"
                         for n in sorted(os.listdir(folder)))
    except OSError as e:
        return repr(e)


def _threads_now() -> str:
    """What the replays' threads do now, compact (run_all shows a test's last 2000 chars)."""
    import sys as _sys
    import traceback
    pool = replay_mod._POOL[0] if replay_mod._POOL else None
    out = [f"queue {pool._work_queue.qsize() if pool else None}"]
    frames = _sys._current_frames()
    for t in threading.enumerate():
        if t.name.startswith("replay-") and t.ident in frames:
            inner = traceback.extract_stack(frames[t.ident])[-4:]
            out.append(t.name + ": " + " < ".join(
                f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in reversed(inner)))
    return "; ".join(out)


def run_round4(a: App, tls: bool) -> None:
    """The regressions of the third review of PR #210, through the app's own replays."""
    loop = a.loop
    robot, root = Client(a, token=OP_T), Client(a, token=ADMIN_T)
    replays, hist = a.state.replays, a.state.history
    dn, tr = mapping_key(DN), mapping_key(TR)
    dline = hist.line(dn)

    def flush(key: str) -> None:
        hist.store(key).flush().result(30)

    # ---- reply: the client takes what was written before more is (a short request with
    # a long answer, sent many times in one read), plain and over TLS
    big = os.urandom(64 * 1024)
    sid = dline.open_session("raw", "10.0.2.1:1")
    dline.to_device(sid, b"?")
    dline.from_device(big)
    dline.close_session(sid)
    flush(dn)
    n = 300

    async def flood(port: int, ctx=None) -> tuple[int, int]:
        r, w = await asyncio.open_connection("127.0.0.1", port, ssl=ctx)
        w.write(b"?" * n)
        await w.drain()
        await asyncio.sleep(0.5)          # (reads nothing meanwhile)
        job = next(j for j in replays.running() if j.port == port)
        held = max(c.writer.transport.get_write_buffer_size() for c in job.clients)
        answered = job.answered
        got = 0
        while got < n * len(big):
            got += len(await asyncio.wait_for(r.read(1 << 20), 30))
        w.close()
        assert got == n * len(big), got
        return held, answered
    st, job = robot.call("POST", f"/api/v1/history/{dn}/replay", {"mode": "reply",
                                                                  "session": sid})
    assert st == 201, job
    held, answered = loop.run_until_complete(flood(job["port"]))
    assert held <= 4 * len(big) and answered < n, (held, answered)
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    note = f"plain (buffer {held // 1024} KB, {answered} of {n} answered while not read)"
    if tls:
        tkey = mapping_key(TL)
        tline = hist.line(tkey)
        sid_t = tline.open_session("raw", "10.0.2.2:1")
        tline.to_device(sid_t, b"?")
        tline.from_device(big)
        tline.close_session(sid_t)
        flush(tkey)
        st, job = root.call("POST", f"/api/v1/history/{tkey}/replay",
                            {"mode": "reply", "session": sid_t, "bind": "127.0.0.1",
                             "allowed": ["127.0.0.1"]})
        assert st == 201, job
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        held, answered = loop.run_until_complete(flood(job["port"], ctx))
        # (asyncio's TLS transport buffers up to 512 KB of its own before it pauses)
        assert held <= 512 * 1024 + 4 * len(big) and answered < n, (held, answered)
        root.call("POST", f"/api/v1/replays/{job['id']}/stop")
        note += f", TLS (buffer {held // 1024} KB, {answered} answered)"
    print(f"reply: backpressure within a read: {note}  OK")

    # ---- reply-index builds: one at a time on a thread of their own (a timed replay
    # starts and ends meanwhile), given up when their start is, when the line is cleared
    # and at shutdown, bounded in time
    d_first = time.time_ns()
    for i in range(20_000):
        dline.from_device(b"%07d\n" % i)
    flush(dn)
    release = threading.Event()
    real_build = replay_mod.ReplyIndex.build

    def held_build(self, folder, spec, cancel=None):
        release.wait(20)
        return real_build(self, folder, spec, cancel)

    async def timed_meanwhile() -> tuple[float, float]:
        builds = [asyncio.ensure_future(replays.start(replay_mod.ReplaySpec.of(
            dn, {"mode": "reply", "session": sid}), user="op")) for _ in range(2)]
        await asyncio.sleep(0.2)
        t0 = time.monotonic()
        job = await replays.start(replay_mod.ReplaySpec.of(dn, {"mode": "timed",
                                                                "speed": 0}), user="op")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        assert await asyncio.wait_for(r.read(10), 5)
        w.close()
        started = time.monotonic() - t0
        t0 = time.monotonic()
        await replays.stop(job.id)
        stopped = time.monotonic() - t0
        release.set()
        for job in await asyncio.gather(*builds):
            await replays.stop(job.id)
        return started, stopped
    with mock.patch.object(replay_mod.ReplyIndex, "build", held_build):
        started, stopped = loop.run_until_complete(timed_meanwhile())
    assert started < 3 and stopped < 2, (started, stopped)

    real_side = replay_mod._device_side

    def slow_side(ev):
        time.sleep(0.0002)
        return real_side(ev)

    def build_thread_free() -> float:
        t0 = time.monotonic()
        replay_mod._BUILD_POOL[0].submit(lambda: None).result(60)
        return time.monotonic() - t0

    async def given_up(how: str) -> float:
        task = asyncio.ensure_future(replays.start(replay_mod.ReplaySpec.of(
            dn, {"mode": "reply"}), user="op"))
        while not replays._builds:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        if how == "cancel":
            task.cancel()
        elif how == "clear":
            replays.history_cleared(dn, "cleared")
        else:
            await replays.close()
        with contextlib.suppress(asyncio.CancelledError, replay_mod.ReplayRefused):
            await task
        return await asyncio.to_thread(build_thread_free)
    with mock.patch.object(replay_mod, "_device_side", slow_side), \
            mock.patch.object(replay_mod, "CHECK_EVERY", 64):
        frees = {how: loop.run_until_complete(given_up(how))
                 for how in ("cancel", "clear", "close")}
        with mock.patch.object(replay_mod, "BUILD_MAX_S", 0.3):
            t0 = time.monotonic()
            st, job = robot.call("POST", f"/api/v1/history/{dn}/replay", {"mode": "reply"})
            took = time.monotonic() - t0
    assert all(t < 1.5 for t in frees.values()), frees
    assert st == 201 and job["recorded"]["truncated"] is True and took < 15, (took, job)
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    print(f"reply builds: one at a time beside the timed reads (a start {started:.2f} s, "
          f"an end {stopped:.2f} s), given up at once ({frees}), bounded in time  OK")

    # ---- timed: what is due within a slice goes in one write (8 clients of a 1 ms stream)
    tline = hist.line(tr)
    t_first = time.time_ns()
    for i in range(1500):
        tline.from_device(b"%04d" % i)
        time.sleep(0.001)
    flush(tr)
    writes: dict[int, int] = {}
    real_write = replay_mod.ReplayJob._write

    def counted(self, client, data):
        writes[id(client)] = writes.get(id(client), 0) + 1
        real_write(self, client, data)

    recorded = [e for e in events(a, tr) if e.type == R.FROM_DEVICE]
    want = sum(len(e.data) for e in recorded)
    # (writes: about one per slice of the playback, plus one per recorded gap longer than a
    # slice; a coarse clock, Windows: 1 ms sleeps last ~15 ms, every chunk is its own slice)
    tss = [e.ts for e in recorded]
    gaps = sum(1 for x, y in zip(tss, tss[1:]) if y - x > replay_mod.SLICE_S * 1e9)
    bound = int((tss[-1] - tss[0]) / 1e9 / replay_mod.SLICE_S * 1.5) + gaps + 20

    async def dense() -> tuple[float, list[int]]:
        job = await replays.start(replay_mod.ReplaySpec.of(tr, {
            "mode": "timed", "speed": 1, "from": t_first}), user="op")
        ticks = 0
        stop = asyncio.Event()

        async def meter() -> None:
            # (ticks of 1 ms: how often the loop comes round to a timer. A loop spinning on
            # sleep(0) would take the GIL back so often that the replays' read threads never
            # get it: CPython's convoy effect, not the replay's cost)
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.001)

        async def client() -> int:
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            got = 0
            try:
                while got < want:
                    data = await asyncio.wait_for(r.read(1 << 16), 10)
                    if not data:
                        break
                    got += len(data)
            except asyncio.TimeoutError:
                src = job.source
                print(f"STALL: {_threads_now()}", flush=True)   # (run_all shows stdout's end)
                raise AssertionError(
                    f"a client got {got} of {want} B; job sent {job.sent}, clients "
                    f"{len(job.clients)}, from {job.spec.from_ns} to {job.spec.to_ns}; "
                    f"source reads {src.reads if src else None}, loading "
                    f"{src._loading is not None if src else None}, reader "
                    f"{src._reader is not None if src else None}; folder "
                    f"{_folder_now(job.folder)}; {_threads_now()}") from None
            finally:
                w.close()
            return got
        m = asyncio.ensure_future(meter())
        await asyncio.sleep(0.5)
        idle = ticks / 0.5
        ticks = 0
        t0 = time.monotonic()
        got = await asyncio.gather(*(client() for _ in range(8)))
        busy = ticks / (time.monotonic() - t0)
        stop.set()
        await m
        await replays.stop(job.id)
        return busy / idle, got
    with mock.patch.object(replay_mod.ReplayJob, "_write", counted):
        rate, got = loop.run_until_complete(dense())
    assert want == 4 * 1500 and got == [want] * 8 and len(writes) == 8, \
        (want, got, len(writes))
    assert max(writes.values()) <= min(bound, 1500), (writes, bound, gaps)
    if gaps < 100:   # (chunks closer than a slice: far fewer writes than chunks)
        assert max(writes.values()) <= 1500 // 4, (writes, bound, gaps)
    print(f"timed: 8 clients of a 1 ms stream, {max(writes.values())} writes each for 1500 "
          f"chunks, 1 ms timers at {rate * 100:.0f} % of their idle rate  OK")

    # ---- the timed cache counts what it holds
    async def cached() -> tuple[int, int]:
        job = await replays.start(replay_mod.ReplaySpec.of(dn, {"mode": "timed", "speed": 0,
                                                                "from": d_first}),
                                  user="op")
        gc.collect()
        tracemalloc.start()
        base = tracemalloc.get_traced_memory()[0]
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        got = 0
        while got < 8 * 20_000:
            data = await asyncio.wait_for(r.read(1 << 16), 30)
            assert data, got   # (closed: it would read nothing for ever)
            got += len(data)
        for _ in range(250):               # (the pass's last read: the end of the range)
            if job.source.complete:
                break
            await asyncio.sleep(0.02)
        w.close()
        job.source.close_reader()          # (the reader's blocks are not the cache)
        gc.collect()
        held = tracemalloc.get_traced_memory()[0] - base
        tracemalloc.stop()
        counted_ = job.source.cached
        assert job.source.complete, job.source.reads
        await replays.stop(job.id)
        return held, counted_
    held, counted_ = loop.run_until_complete(cached())
    assert held <= 1.3 * counted_ + 256 * 1024, (held, counted_)
    print(f"timed cache: counted {counted_ / 1e6:.2f} MB, holds {held / 1e6:.2f} MB  OK")

    # ---- matching: a taken request's tail does not hold the next one back; the looks at
    # the requests ending at a place go to those that may still count
    sid2 = dline.open_session("raw", "10.0.2.3:1")
    for ask in (b"AB", b"C", b"BCD") + tuple(b"Z" * k for k in range(1, 41)):
        dline.to_device(sid2, ask)
        dline.from_device(b"<%d>" % len(ask))
        time.sleep(0.06)
    dline.close_session(sid2)
    flush(dn)
    st, job = robot.call("POST", f"/api/v1/history/{dn}/replay", {"mode": "reply",
                                                                  "session": sid2})
    assert st == 201, job

    async def edges(port: int) -> tuple[float, bytes]:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"AB")
        assert await read_until(r, 3) == b"<2>"
        t0 = time.monotonic()
        w.write(b"C")
        assert await read_until(r, 3) == b"<1>"
        took = time.monotonic() - t0
        w.write(b"Z" * 45 + b"AB")        # (Z^40, then Z^5: the A says it is complete)
        got = await read_until(r, 10)
        w.close()
        return took, got
    with mock.patch.object(replay_mod, "REQUEST_GAP_S", 5.0):
        took, got = loop.run_until_complete(edges(job["port"]))
    assert took < 2 and got == b"<40><5><2>", (took, got)
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    print("matching: no wait after a taken request's tail; the right requests looked at  OK")

    # ---- a half-closed client that streams counts against max connections; one gone
    # during a long gap is let go after the idle time, and the replay goes idle
    one = mapping_key(ONE)
    st, job = robot.call("POST", f"/api/v1/history/{one}/replay", {"mode": "timed",
                                                                   "speed": 0.05})
    assert st == 201, job

    async def streams(port: int) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write_eof()
        assert await asyncio.wait_for(r.read(100), 5)
        await asyncio.sleep(0.3)
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        try:
            second = await asyncio.wait_for(r2.read(100), 3)
        except ConnectionError:
            second = b""
        w.close()
        w2.close()
        return second
    assert loop.run_until_complete(streams(job["port"])) == b""   # (max_connections 1)
    robot.call("POST", f"/api/v1/replays/{job['id']}/stop")
    gap_first = time.time_ns()
    dline.from_device(b"before the gap")
    time.sleep(0.3)
    dline.from_device(b"after the gap")
    flush(dn)

    async def departed() -> replay_mod.ReplayJob:
        job = await replays.start(replay_mod.ReplaySpec.of(dn, {
            "mode": "timed", "speed": 0.01, "from": gap_first}), user="op")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        assert await read_until(r, 14) == b"before the gap"
        w.close()                         # (gone during a 30 s gap)
        job.spec.idle_s = 0.5
        for _ in range(60):
            if job.state == "ended":
                break
            await asyncio.sleep(0.1)
        return job
    job = loop.run_until_complete(departed())
    assert job.state == "ended" and job.why == "idle" and not job.clients, job.to_dict()
    print("clients: a half-closed one that streams holds its place; one gone in a gap is "
          "let go and the replay goes idle  OK")

    # ---- clearing a line's history ends its replays (and drops what they keep); one
    # whose start is trimmed away ends too
    st, timed = robot.call("POST", f"/api/v1/history/{dn}/replay", {"mode": "timed"})
    st2, reply = robot.call("POST", f"/api/v1/history/{dn}/replay", {"mode": "reply",
                                                                     "session": sid})
    assert st == 201 and st2 == 201, (timed, reply)
    assert loop.run_until_complete(hist.delete(dn, user="admin")) == "cleared"
    for jid in (timed["id"], reply["id"]):
        j = replays.get(jid)
        assert j.state == "ended" and j.why == "history cleared", j.to_dict()
    assert replays.memory == 0, replays.memory
    loop.run_until_complete(hist.set_line(tr, {"mb": 1}, user="admin"))
    st, job = robot.call("POST", f"/api/v1/history/{tr}/replay", {"mode": "timed",
                                                                  "loop": True})
    assert st == 201, job
    for _ in range(40):                   # (3 MB through a 1 MB line: it goes round)
        tline.from_device(os.urandom(64 * 1024))
        if _ % 8 == 7:
            flush(tr)
    flush(tr)
    loop.run_until_complete(asyncio.sleep(1.5))
    j = replays.get(job["id"])
    assert j.state == "ended" and j.why == "history trimmed", j.to_dict()
    print("a clear ends the line's replays; a replay whose start is gone ends  OK")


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


def test_end_reasons_named() -> None:
    """3.6.1: every reason a replay ends for is said in words in the replay list and named
    in the OpenAPI description of `why`."""
    import inspect
    import re

    from ser2netweb.web.routes import replay as replay_routes

    reasons = set(re.findall(r'return "([a-z ]+)"', inspect.getsource(
        replay_mod.ReplayJob._over)))
    reasons |= set(re.findall(r'": "(history [a-z]+)"', inspect.getsource(
        replay_mod.ReplayManager.history_cleared)))
    reasons |= {"stopped", "shutdown"}
    assert {"history trimmed", "history cleared", "history deleted", "idle"} <= reasons, reasons
    template = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "ser2netweb",
                            "web", "templates", "_replay_list.html")
    with open(template, encoding="utf-8") as fh:
        whys = fh.read().split("%}", 1)[0]
    named = set(re.findall(r'"([a-z ]+)": _\(', whys))
    assert reasons <= named, reasons - named
    why = replay_routes.openapi_schemas()["Replay"]["properties"]["why"]["description"]
    assert all(r in why for r in reasons), (reasons, why)
    print(f"end reasons: all {len(reasons)} said in the replay list and in OpenAPI  OK")


def main() -> int:
    test_parse_time()
    test_end_reasons_named()
    test_replay()
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
