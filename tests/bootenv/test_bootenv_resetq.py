"""Bootloader resets by webhook (#221): one- and two-step webhooks, the reset queue per
PDU, and a board never left powered off (with the review of #222's cases: C1 concurrent
records, H1 an on only after its own off, H2 background retries and ons ahead in the queue,
H3 requests made from the current profile and an admin's retry / cancel, M1 server stops,
M2 settings changes while queued, M4 one outlet from two mappings, M5 an unreadable store,
L2 PUT bodies, L5 the boot caught after power came back, L7 URLs needed).

  * the requests: one step (today's), two steps (off, the board's wait, on), each with its
    own URL, method and body; parameters an admin's only, URL-encoded in a URL's path and
    query (never its scheme or host), JSON-escaped in a JSON body; a reset whose power-on
    request can't be made never powers off; the URLs are secrets (REDACTED in views);
  * the queue (fake sender): ten requests to one target go one at a time, the gap apart
    (measured: each starts at least the gap after the one before it ended); two targets go
    side by side; a request that waits too long fails (nothing sent) with a clear reason;
    the position is reported; a request already sent is never cut off by a stop;
  * the settings: validated, defaults filled in, kept in config.json only when not default;
  * the power-on store: atomic, owner-only, read back after a restart;
  * against the U-Boot simulator and a fake HTTP PDU (two outlets per board's /off and /on):
    a two-step reset's order and timing; ten concurrent jobs on one PDU serialized with the
    gap (measured at the PDU) and showing their queue position; two PDUs in parallel; a
    queue timeout; a stop between off and on still sends on; a server stop between them
    sends it before the stop ends; a "crash" (the on request kept on disk) sends it at the
    next start, before any job runs on that mapping; a failed on keeps the mapping marked
    and the next job sends it first; every request audited (target, step, status); the
    preview default (no reset) unchanged.
The reset is a mapping's board's since 3.8.0 (bootenv/board.py): the boards here get it
(assign), the profiles hold the variables.

Run: python3 tests/bootenv/test_bootenv_resetq.py
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._uboot_sim import UBootSim
from tests.bootenv.test_bootenv_sim import WHO, Rig

from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import profile as prof
from ser2netweb.bootenv import resetq
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv.service import POWER_FILE, SNAP_DIR
from ser2netweb.sequences.model import SequenceError


def raises(fn, *a, exc=Exception, **kw):
    try:
        fn(*a, **kw)
    except exc as e:
        return e
    raise AssertionError(f"{fn.__name__} did not raise")


# ---------------------------------------------------------------- pure parts
def test_requests_and_settings():
    two = {"vars": {}, "options": {"reset": {
        "method": "webhook", "webhook_mode": "two_step", "off_method": "PUT",
        "off_body": '{"outlet": "{outlet}", "state": "off"}', "on_method": "POST",
        "on_body": "outlet={outlet}&state=on", "off_s": 2.5}},
        "params": [{"name": "outlet"}],
        "credentials": {"webhook_off_url": "https://pdu.example:8443/outlets/{outlet}/off?x=1",
                        "webhook_on_url": "https://pdu.example:8443/outlets/{outlet}/on",
                        "webhook_header": "Authorization: Bearer t0k"}}
    # (the reset is a mapping's board's: board.parse_board, profile.py's checks)
    item = boardmod.parse_board({"type": "uboot", "options": two["options"],
                                 "credentials": two["credentials"]})
    r = item["options"]["reset"]
    assert r["webhook_mode"] == "two_step" and r["off_s"] == 2.5 and r["off_method"] == "PUT"
    evil = 'a/../b?c=1&d#"},"x":"'
    off, on = resetq.build(r, item["credentials"], {"outlet": evil})
    assert off.step == "off" and on.step == "on" and off.method == "PUT"
    assert off.url == ("https://pdu.example:8443/outlets/a%2F..%2Fb%3Fc%3D1%26d%23%22%7D%2C"
                       "%22x%22%3A%22/off?x=1"), off.url
    assert json.loads(off.body) == {"outlet": evil, "state": "off"}, off.body
    assert on.body == "outlet=a%2F..%2Fb%3Fc%3D1%26d%23%22%7D%2C%22x%22%3A%22&state=on", on.body
    assert off.target == on.target == "https://pdu.example:8443" and on.header.endswith("t0k")
    # a missing value or URL: nothing is made (so nothing is powered off)
    raises(resetq.build, r, item["credentials"], {}, exc=LookupError)
    no_on = dict(item["credentials"], webhook_on_url="")
    e = raises(resetq.build, r, no_on, {"outlet": "1"}, exc=ValueError)
    assert "power-on webhook has no URL" in str(e)
    # one step: today's keys
    one, = resetq.build({"webhook_url": ""} | {"webhook_method": "GET"},
                        {"webhook_url": "http://h/{o}"}, {"o": "1 2"})
    assert one.step == "single" and one.url == "http://h/1%202" and one.method == "GET"
    assert resetq.target_of("http://H/x") == "http://h:80"
    assert resetq.target_of("https://[::1]/x") == "https://[::1]:443"
    # parameters never in a scheme or host; bodies valid JSON; bounds
    for key in ("webhook_off_url", "webhook_on_url"):
        e = raises(boardmod.parse_board, {"credentials": {key: "http://{h}/x"}},
                   exc=SequenceError)
        assert "fixed host" in str(e) and e.path == f"board.credentials.{key}", e
        raises(boardmod.parse_board, {"credentials": {key: "ftp://h/x"}}, exc=SequenceError)
    raises(boardmod.parse_board, {"options": {"reset": {"on_body": "{bad"}}},
           exc=SequenceError)
    raises(boardmod.parse_board, {"options": {"reset": {"off_s": 301}}}, exc=SequenceError)
    raises(boardmod.parse_board, {"options": {"reset": {"webhook_mode": "x"}}},
           exc=SequenceError)
    # defaults: one step, 5 s, and still no reset at all (the preview's)
    d = boardmod.parse_board({"type": "uboot"})["options"]["reset"]
    assert d["method"] == "none" and d["webhook_mode"] == "single" and d["off_s"] == 5
    # the URLs are secrets: REDACTED in views, kept when REDACTED comes back
    view = boardmod.view(item)
    assert view["credentials"]["webhook_off_url"] == prof.REDACTED
    assert view["credentials"]["webhook_on_url"] == prof.REDACTED
    again = boardmod.parse_board({**view, "credentials": view["credentials"]}, item)
    assert again["credentials"] == item["credentials"] and again == item
    # (a 3.7 profile with the same reset is still read: kept, no longer used)
    _item, _w = prof.parse_profile(two)
    assert "outlet" not in " ".join(_w)   # (used in the off/on bodies and URLs)
    # the queue's settings
    assert sect.reset_queue({}) == {"in_flight": 1, "gap_s": 1.0, "wait_max_s": 300.0}
    assert sect.parse_reset_queue({"gap_s": 0.25}) == {"in_flight": 1, "gap_s": 0.25,
                                                       "wait_max_s": 300.0}
    for bad in ({"in_flight": 0}, {"in_flight": 1.5}, {"gap_s": -1}, {"wait_max_s": 1},
                {"x": 1}, {"gap_s": True}):
        raises(sect.parse_reset_queue, bad, exc=SequenceError)
    assert sect.to_raw({"profiles": {}, "mappings": {},
                        "reset_queue": sect.parse_reset_queue({})}) == {}
    assert sect.to_raw({"reset_queue": {"in_flight": 2, "gap_s": 1.0, "wait_max_s": 300.0}}) \
        == {"reset_queue": {"in_flight": 2, "gap_s": 1.0, "wait_max_s": 300.0}}
    notes: list[str] = []
    s = sect.normalize({"reset_queue": {"gap_s": 99}}, notes)
    assert notes and sect.reset_queue(s)["gap_s"] == 1.0
    # a webhook reset without its URLs is refused when saved (review L7)
    e = raises(boardmod.parse_board, {"type": "uboot", "options": {"reset": {
        "method": "webhook", "webhook_mode": "two_step"}},
        "credentials": {"webhook_off_url": "http://h/off"}}, exc=SequenceError)
    assert e.path == "board.credentials.webhook_on_url", e
    raises(boardmod.parse_board, {"options": {"reset": {"method": "webhook"}}},
           exc=SequenceError)
    e = raises(prof.parse_profile, {"vars": {}, "options": {"reset": {
        "method": "webhook", "webhook_mode": "two_step"}},
        "credentials": {"webhook_off_url": "http://h/off"}}, exc=SequenceError)
    assert "webhook_on_url" in e.path, e
    # the PUT body: only a missing key means the defaults (review L2)
    for bad in ([], 0, False, "", None):
        raises(sect.parse_reset_queue, bad, exc=SequenceError)
    # the outlet: the resolved URLs (two mappings alike switch the same outlet)
    assert resetq.outlet_of([off, on]) == resetq.outlet_of(
        resetq.build(r, item["credentials"], {"outlet": evil}))
    assert resetq.outlet_of([off, on]) != resetq.outlet_of(
        resetq.build(r, item["credentials"], {"outlet": "2"}))

    def record(i):
        return resetq.record_of(mapping=f"m{i}", mapping_name=f"M{i}", profile="p",
                                values={"outlet": str(i)}, outlet=f"o{i}",
                                on=resetq.HookRequest(step="on", url=f"http://pdu/on/{i}",
                                                      method="POST", body="",
                                                      header="X-Key: s3cret"),
                                job=f"j{i}", by="admin")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "bootenv", "power-on.json")
        store = resetq.PowerOnStore(path)
        store.arm("m1", record(1))
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        again = resetq.PowerOnStore(path)
        kept = again.load()["m1"]
        assert kept["profile"] == "p" and kept["values"] == {"outlet": "1"}
        # (the power-on request pinned as resolved, secret header included: owner-only)
        assert kept["request"]["url"] == "http://pdu/on/1" and kept["target"] == "http://pdu:80"
        assert kept["request"]["header"] == "X-Key: s3cret"
        assert not os.path.exists(path + ".tmp")
        assert not again.disarm("m1", "another token") or again.get("m1")   # (a newer one)
        assert again.disarm("m1", kept["token"]) and again.get("m1") is None
        assert not os.path.exists(path) and not resetq.PowerOnStore(path).load()
        # review C1: concurrent arms (one per thread, as asyncio.to_thread runs them) never
        # lose each other's records, on disk or in memory
        lost = 0
        for _round in range(20):
            store = resetq.PowerOnStore(path)
            barrier = threading.Barrier(10)

            def arm(i, store=store, barrier=barrier):
                barrier.wait()
                store.arm(f"m{i}", record(i))
            threads = [threading.Thread(target=arm, args=(i,)) for i in range(10)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            lost += 10 - len(resetq.PowerOnStore(path).load()) + 10 - len(store.items())
            barrier2 = threading.Barrier(10)

            def disarm(i, store=store, barrier=barrier2):
                barrier.wait()
                store.disarm(f"m{i}")
            threads = [threading.Thread(target=disarm, args=(i,)) for i in range(10)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            lost += len(resetq.PowerOnStore(path).load()) + len(store.items())
        assert lost == 0, lost
        # review M5 / re-review N7: a file that can't be parsed is an alarm, moved aside
        # (never overwritten), its readable records kept for an admin's review; the alarm
        # lasts across restarts until acknowledged
        cut = '{"m1": ' + json.dumps(record(1)) + ', "m2": {"token": "x", "requ'
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(cut)
        bad = resetq.PowerOnStore(path)
        got = bad.load()
        assert "could not be parsed" in bad.unreadable, bad.unreadable
        assert list(got) == ["m1"] and got["m1"]["state"] == "review", got
        aside = [n for n in os.listdir(os.path.dirname(path)) if ".bad-" in n
                 and not n.endswith(".imported")]
        assert len(aside) == 1, aside
        # (the records read from it are written for review at once — third review L2)
        assert json.load(open(path))["m1"]["state"] == "review"
        bad.arm("m2", record(2))
        with open(os.path.join(os.path.dirname(path), aside[0]), encoding="utf-8") as fh:
            assert fh.read() == cut   # (kept as it was)
        restarted = resetq.PowerOnStore(path)
        restarted.load()
        assert "not acknowledged" in restarted.unreadable, restarted.unreadable
        assert restarted.get("m1")["state"] == "review" and restarted.get("m2")
        assert restarted.acknowledge() == aside and not restarted.unreadable
        again = resetq.PowerOnStore(path)
        again.load()
        # (the records under review stay until each is sent or cancelled)
        assert not again.unreadable and again.get("m1")["state"] == "review" and again.get("m2")
        # a file that can't be *read* (permissions): alarmed, never moved, never written over
        if os.name == "posix" and os.geteuid() != 0:
            os.chmod(path, 0)
            try:
                locked = resetq.PowerOnStore(path)
                assert locked.load() == {} and locked.transient, locked.unreadable
                assert "could not be read" in locked.unreadable and os.path.exists(path)
                raises(locked.arm, "m3", record(3), exc=OSError)
                assert not locked.reload()
            finally:
                os.chmod(path, 0o600)
            assert locked.reload() and locked.get("m2") and not locked.unreadable
    # #222 third review M4: the backoff never overflows; damaged counts are read as 0
    from ser2netweb.bootenv import power as powermod
    assert powermod.backoff(10_000) == powermod.RETRY_MAX_S == powermod.backoff(10**30)
    assert powermod.backoff("3x") == powermod.RETRY_FIRST_S == powermod.backoff(None)
    assert powermod.backoff(2) == 2 * powermod.RETRY_FIRST_S
    bad = resetq.coerce({**record(9), "tries": "3x", "gen": "z", "next_try": "soon",
                         "state": "weird", "values": ["no"]})
    assert bad["tries"] == 0 and bad["gen"] == 1 and bad["next_try"] is None
    assert bad["state"] == "pending" and bad["values"] == {}
    assert resetq.coerce({"request": {"url": "ftp://x"}}) is None and resetq.coerce(3) is None
    # third review L1: a reader never waits for a writer's fsync
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "bootenv", "power-on.json")
        store = resetq.PowerOnStore(path)
        store.arm("a", record(1))
        slow = threading.Event()
        real_fsync = os.fsync

        def slow_fsync(fd):
            slow.set()
            time.sleep(0.6)
            real_fsync(fd)
        os.fsync = slow_fsync
        try:
            th = threading.Thread(target=store.arm, args=("b", record(2)))
            th.start()
            assert slow.wait(5)
            t0 = time.monotonic()
            assert store.get("a") is not None and store.get("b") is None   # (not yet)
            assert time.monotonic() - t0 < 0.2, time.monotonic() - t0
            th.join()
        finally:
            os.fsync = real_fsync
        assert store.get("b") is not None
        # third review L2: records read from a bad file are written for review at once;
        # one that was handled does not come back; they outlive an acknowledgement
        os.remove(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"m1": ' + json.dumps(record(1)) + ', "m2": ' + json.dumps(record(2))
                     + ', "m3": {"tok')
        first = resetq.PowerOnStore(path)
        got = first.load()
        assert sorted(got) == ["m1", "m2"] and json.load(open(path))["m1"]["state"] == "review"
        assert first.disarm("m1")   # (an admin sent or cancelled it)
        again = resetq.PowerOnStore(path)
        assert sorted(again.load()) == ["m2"] and again.unreadable   # (not back; alarm on)
        assert again.acknowledge() and not again.unreadable
        later = resetq.PowerOnStore(path)
        assert sorted(later.load()) == ["m2"] and not later.unreadable
        acked = [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".acknowledged")]
        with open(os.path.join(os.path.dirname(path), acked[0]), encoding="utf-8") as fh:
            assert "s3cret" not in fh.read()   # (the acknowledged copy: no secret header)
    print("requests: two steps with their own URL, method and body; parameters encoded, "
          "never in a host; nothing made without the on; URLs needed; secrets REDACTED; "
          "settings; the power-on store (the request pinned, owner-only; concurrent arms "
          "lose nothing; a file that can't be parsed an alarm until acknowledged, its "
          "records for review; one that can't be read never moved or written over)  OK")


def test_queue():
    starts: dict[str, list[tuple[float, float, str]]] = {}
    lock = threading.Lock()

    def sender(req, timeout):
        t0 = time.monotonic()
        time.sleep(0.15 if "slow" in req.url else 0.05)
        with lock:
            starts.setdefault(req.target, []).append((t0, time.monotonic(), req.url))
        return 200

    conf = {"in_flight": 1, "gap_s": 0.2, "wait_max_s": 300}
    audits = []
    q = resetq.ResetQueue(lambda: conf, lambda req, out, ctx: audits.append((req.step, out)),
                          sender=sender)

    def req(url, step="single"):
        return resetq.HookRequest(step=step, url=url, method="POST", body="")

    async def main():
        # ten requests to one PDU: one at a time, each the gap after the one before ended
        seen: dict[int, list[int]] = {}

        def pos(i):
            return lambda n: seen.setdefault(i, []).append(n)
        t0 = time.monotonic()
        got = await asyncio.gather(*(q.run(req(f"http://pdu1/{i}"), position=pos(i))
                                     for i in range(10)))
        took = time.monotonic() - t0
        assert got == [200] * 10
        runs = starts["http://pdu1:80"]
        assert [u for _s, _e, u in runs] == [f"http://pdu1/{i}" for i in range(10)], runs
        gaps = [runs[i + 1][0] - runs[i][1] for i in range(9)]
        assert min(gaps) >= 0.19, gaps
        assert took >= 9 * 0.2 + 10 * 0.05 - 0.05, took
        assert seen[9][0] == 9 and seen[9][-1] == 0 and seen[0] == [0], seen
        # two PDUs side by side (each its own queue)
        t0 = time.monotonic()
        await asyncio.gather(q.run(req("http://pdu2/slow")), q.run(req("http://pdu3/slow")))
        a, b = starts["http://pdu2:80"][0], starts["http://pdu3:80"][0]
        assert b[0] < a[1] and a[0] < b[1], (a, b)   # (they overlapped)
        # two at a time when an admin says so
        conf["in_flight"], conf["gap_s"] = 2, 0
        await asyncio.gather(*(q.run(req(f"http://pdu4/slow{i}")) for i in range(4)))
        r4 = sorted(starts["http://pdu4:80"])
        assert r4[1][0] < r4[0][1] and r4[2][0] >= r4[0][1] - 0.01, r4
        conf["in_flight"], conf["gap_s"] = 1, 0.2
        # waiting too long: nothing sent, a clear reason
        keep = dict(resetq.QUEUE_LIMITS)
        resetq.QUEUE_LIMITS["wait_max_s"] = (0.1, 3600)
        conf["wait_max_s"] = 0.3
        try:
            first = asyncio.ensure_future(q.run(req("http://pdu5/slow")))
            blocked = [asyncio.ensure_future(q.run(req(f"http://pdu5/{i}"))) for i in range(3)]
            await first
            res = await asyncio.gather(*blocked, return_exceptions=True)
            late = [x for x in res if isinstance(x, resetq.QueueTimeout)]
            assert late and "waited" in str(late[0]) and "in the reset queue" in str(late[0])
            sent5 = [u for _s, _e, u in starts["http://pdu5:80"]]
            assert len(sent5) == 1 + res.count(200), (sent5, res)
        finally:
            resetq.QUEUE_LIMITS.update(keep)
            conf["wait_max_s"] = 300
        # review M2: a settings change reaches the requests already waiting
        running, peak = [0], [0]
        conf.update({"in_flight": 3, "gap_s": 0})

        def counting(req, timeout):
            running[0] += 1
            if conf["in_flight"] == 1:
                peak[0] = max(peak[0], running[0])
            time.sleep(0.2)
            running[0] -= 1
            return 200
        q.sender = counting
        tasks = [asyncio.ensure_future(q.run(req(f"http://pdu8/{i}"))) for i in range(9)]
        await asyncio.sleep(0.05)
        conf["in_flight"] = 1
        await asyncio.sleep(0.25)   # (the three sent before the change end)
        peak[0] = 0
        await asyncio.gather(*tasks)
        assert peak[0] == 1, peak
        q.sender = sender
        conf.update({"in_flight": 1, "gap_s": 0.2})
        # review H2: a power-on request goes ahead of the others and is never timed out
        keep = dict(resetq.QUEUE_LIMITS)
        resetq.QUEUE_LIMITS["wait_max_s"] = (0.1, 3600)
        conf["wait_max_s"] = 0.3
        try:
            busy = asyncio.ensure_future(q.run(req("http://pdu9/slow")))
            offs = [asyncio.ensure_future(q.run(req(f"http://pdu9/off{i}", "off")))
                    for i in range(3)]
            await asyncio.sleep(0.01)
            on = asyncio.ensure_future(q.run(req("http://pdu9/on", "on"), priority=True))
            await asyncio.gather(busy, on, *offs, return_exceptions=True)
            urls = [u for _s, _e, u in starts["http://pdu9:80"]]
            assert urls[:2] == ["http://pdu9/slow", "http://pdu9/on"], urls   # (ahead)
            assert on.result() == 200
        finally:
            resetq.QUEUE_LIMITS.update(keep)
            conf["wait_max_s"] = 300
        # review H1: the request's future is handed out once sent (a later step waits for it)
        handle: dict = {}
        await q.run(req("http://pdu10/x"), handle=handle)
        assert handle["fut"].done() and handle["fut"].result() == 200
        # re-review N8: once a stop began only power-on requests go out; they keep the
        # admin's gap when they fit the stop's time, else less (at least the floor)
        conf.update({"in_flight": 1, "gap_s": 2.0})
        q.stop_mode({"http://pdu11:80": 2}, 100.0)
        e = None
        try:
            await q.run(req("http://pdu11/off", "off"))
        except resetq.QueueStopping as err:
            e = err
        assert e is not None and "stopping" in str(e), e
        await asyncio.gather(*(q.run(req(f"http://pdu11/on{i}", "on"), priority=True)
                               for i in range(2)))
        r11 = starts["http://pdu11:80"]
        assert r11[1][0] - r11[0][1] >= 1.95, r11   # (the admin's 2 s: they fit)
        q.stop_mode({"http://pdu12:80": 40}, 100.0)
        assert q.stop_gaps["http://pdu12:80"] == resetq.STOP_GAP_FLOOR_S   # (40 don't fit)
        q.stopping = False
        q.stop_gaps.clear()
        conf.update({"in_flight": 1, "gap_s": 0.2})
        # a cancelled wait leaves the queue; a cancelled send runs on (its slot held)
        t = asyncio.ensure_future(q.run(req("http://pdu6/slow")))
        await asyncio.sleep(0.01)
        t.cancel()
        t0 = time.monotonic()
        await q.run(req("http://pdu6/next"))
        runs6 = starts["http://pdu6:80"]
        assert [u for _s, _e, u in runs6] == ["http://pdu6/slow", "http://pdu6/next"], runs6
        assert runs6[1][0] >= runs6[0][1] + 0.19, runs6
        assert not q.waiting()
    asyncio.run(main())
    assert len(audits) >= 18 and all(o == "HTTP 200" for _s, o in audits), (len(audits), audits)
    print("queue: ten requests to one PDU one at a time, the gap apart (measured); PDUs side "
          "by side; two at a time when set; a too long wait fails, nothing sent; a cancelled "
          "send runs on  OK")


# ---------------------------------------------------------------- the simulator
class Pdu:
    """A fake HTTP PDU: /off/<n>, /on/<n>, /cycle/<n> switch the simulator boards' power
    (switched, then answered; each request may take `delay` seconds, per kind); it
    answers 401 to a wrong X-Key when `key` is set, else `status`; every request recorded
    with its outlet's state after it."""

    def __init__(self, r, boards, delay=0.0, status=200, key=None):
        self.r, self.boards, self.status, self.key = r, boards, status, key
        self.delay = delay if isinstance(delay, dict) else {"off": delay, "on": delay,
                                                             "cycle": delay}
        self.hits: list[dict] = []
        self.outlet: dict[str, str] = {}
        self.actions: dict = {}   # (a path's own action instead of the board's power)
        self.lock = threading.Lock()
        pdu = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                t0 = time.monotonic()
                kind = self.path.strip("/").split("/")[0]
                time.sleep(pdu.delay.get(kind, 0.0))
                got = self.headers.get("X-Key", "")
                status = 401 if pdu.key is not None and got != pdu.key else pdu.status
                if status == 200:
                    pdu.act(self.path)
                with pdu.lock:   # (before the answer: who gets it may look at once)
                    pdu.hits.append({"path": self.path, "body": body, "start": t0,
                                     "end": time.monotonic(), "status": status, "key": got})
                self.send_response(status)
                self.end_headers()
            do_PUT = do_GET = do_POST

            def log_message(self, *a):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def act(self, path):
        parts = path.strip("/").split("/")
        with self.lock:
            self.outlet[parts[-1]] = "off" if parts[0] == "off" else "on"
        if path in self.actions:
            self.r.loop.call_soon_threadsafe(self.actions[path])
            return
        sim = self.boards.get(parts[-1])
        if sim is None:
            return
        fn = {"off": sim.power_off, "on": sim.power_on, "cycle": sim.power_on}.get(parts[0])
        if fn is not None:
            self.r.loop.call_soon_threadsafe(fn)

    def paths(self, board=None):
        with self.lock:
            return [h["path"] for h in self.hits
                    if board is None or h["path"].endswith("/" + board)]

    def close(self):
        self.server.shutdown()


# (bootdelay: the boards' own, test_with_boards - what a board applied it has at its next reset)
PROFILE = {"vars": {"bootdelay": "8", "s2n": "{n}"}, "params": [{"name": "n"}]}


def two_step(pdu, off_s=1.5, header="X-Key: k9"):
    """A board's two-step webhook reset on `pdu` (its outlet: the default environment's
    value n)."""
    return {"options": {"reset": {"method": "webhook", "webhook_mode": "two_step",
                                  "off_s": off_s}},
            "credentials": {"webhook_off_url": pdu.url + "/off/{n}",
                            "webhook_on_url": pdu.url + "/on/{n}",
                            "webhook_header": header}}


def one_step(pdu):
    return {"options": {"reset": {"method": "webhook"}},
            "credentials": {"webhook_url": pdu.url + "/cycle/{n}"}}


def add(r, name, reset):
    """The profile `name` (PROFILE's variables) and the reset (two_step, one_step) the
    boards assign()ed to it get."""
    r.add_profile(name, PROFILE)
    r.__dict__.setdefault("resets", {})[name] = reset


def audit_lines(r):
    try:
        with open(r.state.audit_path, encoding="utf-8") as fh:
            return [ln for ln in fh if "bootenv_reset_request" in ln]
    except FileNotFoundError:
        return []


def disk_records(r):
    path = os.path.join(r.state.data_dir, SNAP_DIR, POWER_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def wait_until(r, cond, timeout=60.0, what="the condition"):
    async def w():
        end = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < end, f"timed out waiting for {what}"
            await asyncio.sleep(0.02)
    r.run(w())


def assign(r, mid, profile, n=None):
    """The mapping's default environment: `profile` with the value n (the reset's
    outlet); its board resets as add() said."""
    r.board(mid, **r.resets[profile])
    r.state.config.bootenv["mappings"][mid] = {"profile": profile, "values": {"n": n or mid}}


def test_with_boards():
    names = [f"b{i}" for i in range(10)] + [f"c{i}" for i in range(10)] + [
        "two", "stop", "crash", "sv", "x1", "x2", "late", "inf", "tok", "s1", "s2"] + [
        f"v{i}" for i in range(6)]
    # (a simulated countdown lasts bootdelay x 0.16 s at this tick, and a PDU switches before
    # it answers: every board gets 1.3 s - also after PROFILE was applied, for its next
    # reset -, so a job that hears its power-on answer late on a loaded runner still stops
    # the autoboot; with 0.16 s a single reset ("two") booted through on CI)
    sims = {n: UBootSim(env={"bootdelay": "8", "loadaddr": "0x40200000",
                             "serial#": n.upper()}, tick=0.02)
            for n in names}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        notes: list[tuple] = []
        r.state.notifier.emit = lambda event, key, mapping, detail="", **kw: notes.append(
            (event, key, mapping, detail)) or True
        pdu = Pdu(r, sims)
        pdu2 = Pdu(r, sims, delay=1.0)
        pdu3 = Pdu(r, sims, delay=1.0)
        try:
            # ---- a two-step reset: off, the board's wait outside the queue, on
            add(r, "two", two_step(pdu))
            assign(r, "two", "two")
            job = r.apply("two", "two", values={"n": "two"}, reset=True, reset_first=True)
            out = r.ok(job, 60)
            hits = [h for h in pdu.hits if h["path"].endswith("/two")]
            assert [h["path"] for h in hits] == ["/off/two", "/on/two"], pdu.hits
            assert hits[1]["start"] - hits[0]["end"] >= 1.45, hits   # (off_s 1.5)
            assert hits[0]["key"] == hits[1]["key"] == "k9"
            assert sims["two"].power_offs == 1 and sims["two"].stored["s2n"] == "two", out
            text = r.transcript(job)
            assert "power-off request answered HTTP 200; power on in 1.5 s" in text, text
            assert "power-on request answered HTTP 200" in text and pdu.url not in text
            assert not bootenv.power.store.items() and bootenv.power_pending("two") is None
            lines = audit_lines(r)
            assert any(f"off request to http://127.0.0.1:{pdu.server.server_port}: HTTP 200"
                       in ln for ln in lines), lines
            assert any("on request to" in ln and "HTTP 200" in ln for ln in lines), lines
            # ---- ten concurrent one-step jobs on one PDU: one request at a time, the gap
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.4})
            add(r, "one", one_step(pdu))
            for n in names[:10]:
                assign(r, n, "one")
            before = len(pdu.hits)
            jobs = [r.apply(n, "one", values={"n": n}, reset=True, reset_first=True)
                    for n in names[:10]]
            seen_queue = []

            async def watch(jobs=jobs):
                while any(j.running for j in jobs):
                    seen_queue.extend((j.progress or {}).get("queue", 0) for j in jobs)
                    await asyncio.sleep(0.02)
            r.run(watch())
            for n, j in zip(names[:10], jobs):
                st = r.finish(j, 120)
                assert st["state"] == "done", (n, st["result"], r.transcript(j))
            cyc = sorted(pdu.hits[before:], key=lambda h: h["start"])
            assert len(cyc) == 10, cyc
            spacing = [cyc[i + 1]["start"] - cyc[i]["end"] for i in range(9)]
            assert min(spacing) >= 0.38, spacing   # (the gap, measured at the PDU)
            assert max(seen_queue) >= 5, max(seen_queue)   # (positions were shown)
            assert any("waiting in the reset queue" in r.transcript(j) for j in jobs)
            # ---- review C1: ten concurrent TWO-step jobs: while every outlet is off, every
            # power-on record is on disk (what a crash relies on); then all powered on
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.1})
            add(r, "twoc", two_step(pdu, off_s=4))
            for n in names[10:20]:
                assign(r, n, "twoc")
            jobs = [r.apply(n, "twoc", values={"n": n}, reset=True, reset_first=True)
                    for n in names[10:20]]
            wait_until(r, lambda: all(pdu.outlet.get(n) == "off" for n in names[10:20]),
                       60, "ten outlets off")
            on_disk = disk_records(r)
            assert sorted(on_disk) == sorted(names[10:20]), sorted(on_disk)
            assert sorted(bootenv.power.store.items()) == sorted(names[10:20])
            for j in jobs:
                assert r.finish(j, 120)["state"] == "done", j.result
            assert all(pdu.outlet[n] == "on" for n in names[10:20]) and not disk_records(r)
            # ---- two PDUs: side by side
            add(r, "p2", one_step(pdu2))
            add(r, "p3", one_step(pdu3))
            assign(r, "x1", "p2")
            assign(r, "x2", "p3")
            j2 = r.apply("x1", "p2", values={"n": "x1"}, reset=True, reset_first=True)
            j3 = r.apply("x2", "p3", values={"n": "x2"}, reset=True, reset_first=True)
            r.ok(j2, 60)
            r.ok(j3, 60)
            a, b = pdu2.hits[0], pdu3.hits[0]
            assert b["start"] < a["end"] and a["start"] < b["end"], (a, b)
            # ---- a request that waits too long fails its reset, nothing sent
            keep = dict(resetq.QUEUE_LIMITS)
            resetq.QUEUE_LIMITS["wait_max_s"] = (0.1, 3600)
            r.state.config.bootenv["reset_queue"] = {"in_flight": 1, "gap_s": 0.4,
                                                     "wait_max_s": 0.5}
            try:
                n2 = len(pdu2.hits)
                ja = r.apply("x1", "p2", values={"n": "x1"}, reset=True, reset_first=True)
                assign(r, "x2", "p2")
                jb = r.apply("x2", "p2", values={"n": "x2"}, reset=True, reset_first=True)
                ends = [r.finish(j, 60) for j in (ja, jb)]   # (whichever came second)
                done = [e for e in ends if e["state"] == "done"]
                late = [e["result"] for e in ends if e["state"] == "failed"]
                assert len(done) == 1 and len(late) == 1, ends
                assert late[0]["reason"] == "reset" and "in the reset queue" in \
                    late[0]["detail"] and "not sent" in late[0]["detail"], late
                assert len(pdu2.hits) == n2 + 1, pdu2.paths()
            finally:
                resetq.QUEUE_LIMITS.update(keep)
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
            # ---- review H1: two at a time, a stop during a slow off: the on goes only once
            # the board's own off has ended, and the outlet ends on
            pdu_slow = Pdu(r, sims, delay={"off": 2.0, "on": 0.0})
            try:
                r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue(
                    {"in_flight": 2, "gap_s": 0})
                add(r, "slowoff1", two_step(pdu_slow, off_s=5))
                assign(r, "inf", "slowoff1")
                job = r.apply("inf", "slowoff1", values={"n": "inf"}, reset=True,
                              reset_first=True)
                wait_until(r, lambda: bootenv.resetq.waiting().get(
                    resetq.target_of(pdu_slow.url), {}).get("running", 0) >= 1, 60, "the off")
                r.run(asyncio.sleep(0.5))
                r.state.sequences.stop(job.id, WHO)
                st = r.finish(job, 60)
                wait_until(r, lambda: len(pdu_slow.hits) == 2, 30, "the on")
                off, on = sorted(pdu_slow.hits, key=lambda h: h["start"])
                assert (off["path"], on["path"]) == ("/off/inf", "/on/inf"), pdu_slow.hits
                assert on["start"] >= off["end"], (off, on)
                assert pdu_slow.outlet["inf"] == "on" and bootenv.power_pending("inf") is None
                assert st["state"] == "stopped", st["result"]
            finally:
                pdu_slow.close()
                r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
            # ---- a stop between off and on: the on goes anyway
            add(r, "slowoff", two_step(pdu, off_s=4))
            assign(r, "stop", "slowoff")
            job = r.apply("stop", "slowoff", values={"n": "stop"}, reset=True,
                          reset_first=True)
            wait_until(r, lambda: "/off/stop" in pdu.paths(), 30, "the off")
            r.run(asyncio.sleep(0.3))
            assert bootenv.power_pending("stop") is not None   # (kept while it is off)
            r.state.sequences.stop(job.id, WHO)
            st = r.finish(job, 30)
            assert st["state"] == "stopped", st["result"]
            assert pdu.paths("stop")[-2:] == ["/off/stop", "/on/stop"], pdu.paths()
            assert bootenv.power_pending("stop") is None and sims["stop"].state != "off"
            # ---- review M4: two mappings that switch the same outlet: one reset at a time
            add(r, "same", two_step(pdu, off_s=3))
            assign(r, "s1", "same", "shared")
            assign(r, "s2", "same", "shared")
            ja = r.apply("s1", "same", values={"n": "shared"}, reset=True, reset_first=True)
            wait_until(r, lambda: "/off/shared" in pdu.paths(), 30, "the first off")
            jb = r.apply("s2", "same", values={"n": "shared"}, reset=True, reset_first=True)
            for j in (ja, jb):
                r.finish(j, 60)
            assert pdu.paths("shared") == ["/off/shared", "/on/shared"] * 2, pdu.paths("shared")
            assert "switches the same outlet" in r.transcript(jb), r.transcript(jb)
            # ---- review M1: a server stop with more boards off than 20 s of gaps allows:
            # every power-on goes before the stop ends (the stop's gap, a scaled budget)
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 4})
            add(r, "long", two_step(pdu, off_s=120))
            vs = [f"v{i}" for i in range(6)]
            for n in vs:
                assign(r, n, "long")
            for n in vs:
                r.apply(n, "long", values={"n": n}, reset=True, reset_first=True)
            wait_until(r, lambda: all(pdu.outlet.get(n) == "off" for n in vs), 120,
                       "six outlets off")

            async def server_stop():
                from ser2netweb.sequences import jobs as jobsmod
                t0 = time.monotonic()
                bootenv.power.begin_stop()
                keep_wait = jobsmod.STOP_WAIT_S
                jobsmod.STOP_WAIT_S = 0.2
                try:
                    await r.state.sequences.stop_all()
                finally:
                    jobsmod.STOP_WAIT_S = keep_wait
                await bootenv.wait_power_on()
                await r.state.sequences.load()   # (as a start does: jobs may run again)
                return time.monotonic() - t0
            took = r.run(server_stop())
            assert all(pdu.outlet[n] == "on" for n in vs), pdu.outlet
            # (the admin's 4 s gap kept: six fit the stop's budget — re-review N8, and
            # #222's verification V-1: never squeezed into a fixed window)
            ons = sorted(h["start"] for h in pdu.hits if h["path"] in {f"/on/{n}" for n in vs})
            assert len(ons) == 6 and min(b - a for a, b in zip(ons, ons[1:])) >= 3.9, ons
            assert took < 45, took
            assert not disk_records(r) and not bootenv.power.store.items()
            # (back to normal for the rest: a stop's mode is for the end of a process)
            bootenv.power.stopping = bootenv.resetq.stopping = False
            bootenv.resetq.stop_gaps.clear()
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
            # ---- a crash between off and on: the record kept on disk is sent at the next
            # start, made from the board settings as they are now, before any job runs on that
            # mapping;
            # the job then catches the board's boot as after a reset (review L5)
            add(r, "crashp", two_step(pdu2, off_s=1))
            assign(r, "crash", "crashp")
            bootenv.power.store.arm("crash", resetq.record_of(
                mapping="crash", mapping_name="crash", profile="crashp",
                values={"n": "crash"}, outlet="o-crash",
                on=resetq.HookRequest(step="on", url=pdu2.url + "/on/crash", method="POST",
                                      body="", header="X-Key: k9"),
                job="j0", by="admin"))
            sims["crash"].power_off()
            heard = {}
            feed = sims["crash"].feed

            def first_byte(data):
                heard.setdefault("t", time.monotonic())
                feed(data)
            sims["crash"].feed = first_byte
            r.run(bootenv.load())   # (a start: the store read, the on request sent)
            r.add_profile("plain", {"vars": {"s2n": "after"}})
            job = r.apply("crash", "plain")   # (at once: it waits for the on request)
            out = r.ok(job, 60)
            got = [h for h in pdu2.hits if h["path"] == "/on/crash"]
            # (nothing is typed before the PDU switched, 1 s after the request came; then the
            # autoboot is stopped at once, also before the PDU's answer)
            assert len(got) == 1 and heard["t"] >= got[0]["start"] + 0.95, (got, heard)
            assert got[0]["key"] == "k9"
            assert sims["crash"].stored["s2n"] == "after" and not bootenv.power.store.items()
            assert any("power came back just now" in w for w in out["warnings"]), out
            assert any("crash: on request to" in ln for ln in audit_lines(r))
            # ---- review H2: a failing on is retried in the background by itself (no job
            # needed), notified, and the next job sends it first and does nothing else
            pdu.status = 503
            assign(r, "late", "two")
            res = r.failed(r.apply("late", "two", values={"n": "late"}, reset=True,
                                   reset_first=True), "reset", 60)
            assert "off request answered HTTP 503" in res["detail"], res
            assert pdu.paths("late")[-2:] == ["/off/late", "/on/late"], pdu.paths()
            assert any("power-on request failed" in w for w in res["bootenv"]["warnings"])
            pending = bootenv.power_pending("late")
            assert pending and pending["tries"] == 1 and "503" in pending["error"], pending
            assert "target" not in pending and "target" in bootenv.power_pending("late", True)
            target = resetq.target_of(pdu.url)
            assert any(e[0] == "board_power_off" and e[1] == f"power:{target}"
                       and "late" in e[3] for e in notes), notes   # (one per PDU)
            heard_before = len(sims["late"].heard)
            res = r.failed(r.apply("late", "plain"), "reset", 60)
            assert "still not answered" in res["detail"] and "HTTP 503" in res["detail"], res
            assert "/bootenv/power-on" in res["detail"], res   # (how to clear it)
            assert len(sims["late"].heard) == heard_before   # (nothing else was done)
            pdu.status = 200

            def late_on():   # (powered on: its bootcmd fails, U-Boot's prompt shows)
                sims["late"].state = "prompt"
                sims["late"].say("\r\n=> ")
            pdu.actions["/on/late"] = late_on
            # (no job: the background retry sends it, within its growing interval)
            wait_until(r, lambda: bootenv.power_pending("late") is None, 30,
                       "the background retry")
            assert pdu.outlet["late"] == "on"
            # ---- review H3: a refused token: the admin fixes the board settings, and the kept
            # request is made from them as they are now (the new header, never the old)
            pdu.key = "good"
            add(r, "tokp", two_step(pdu, off_s=0.5, header="X-Key: expired"))
            assign(r, "tok", "tokp")
            job = r.apply("tok", "tokp", values={"n": "tok"}, reset=True, reset_first=True)
            res = r.failed(job, "reset", 60)
            assert "answered HTTP 401" in res["detail"], res
            assert "tok" not in pdu.outlet   # (never switched)
            assert "most likely not switched off" in r.transcript(job)
            r.board("tok", **two_step(pdu, off_s=0.5, header="X-Key: good"))   # (fixed)

            def tok_on():   # (powered on: its bootcmd fails, U-Boot's prompt shows)
                sims["tok"].state = "prompt"
                sims["tok"].say("\r\n=> ")
            pdu.actions["/on/tok"] = tok_on
            # (an admin: send it again now — the pinned request; the settings' new header is
            # adopted by itself since only the header differs; the audit names the admin)
            status = r.run(bootenv.power.retry("tok", {"ip": "10.9.9.9", "user": "alice"}))
            assert status == 200 and bootenv.power_pending("tok") is None
            assert [h["key"] for h in pdu.hits if h["path"] == "/on/tok"][-1] == "good"
            assert pdu.outlet["tok"] == "on"
            assert any("tok: on request to" in ln and "alice" in ln and "HTTP 200" in ln
                       for ln in audit_lines(r)), audit_lines(r)[-3:]
            # ... a record whose board settings no longer reset in two steps keeps its pinned
            # request (said); an admin cancels it after checking the board's power
            pdu.status = 503
            r.board("tok")
            bootenv.power.store.arm("tok", {**resetq.record_of(
                mapping="tok", mapping_name="tok", profile="gone-profile", values={},
                outlet="o", on=resetq.HookRequest(step="on", url=pdu.url + "/on/tok",
                                                  method="POST", body="", header="X-Key: good"),
                job="j", by="admin"), "state": "pending"})
            res = r.failed(r.apply("tok", "plain"), "reset", 60)
            assert "HTTP 503" in res["detail"], res
            assert "no two-step webhook reset any more" in \
                bootenv.power_pending("tok")["current_differs"]
            tok = bootenv.power.store.get("tok")["token"]
            assert r.run(bootenv.power.cancel("tok", tok)) and bootenv.power_pending("tok") is None
            pdu.status = 200
            r.ok(r.apply("tok", "plain"), 60)
            pdu.key = None
            # ---- review M5 / re-review N7: a store that can't be parsed: an alarm that
            # refuses the jobs that can reset by webhook (only those), notified, and lasts
            # across a restart until an admin acknowledges it
            path = os.path.join(r.state.data_dir, SNAP_DIR, POWER_FILE)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            r.run(bootenv.load())
            assert "could not be parsed" in bootenv.power.store.unreadable
            res = r.failed(r.apply("x1", "plain"), "reset", 60)   # (x1: a webhook default)
            assert "could not be parsed" in res["detail"] and "acknowledged" in res["detail"]
            assert any(e[0] == "board_power_off" and e[1] == "power:unreadable"
                       and "can reset a board by webhook" in e[3] for e in notes), notes
            r.ok(r.apply("sv", "plain"), 60)   # (sv: no webhook reset anywhere — L-e)
            r.run(bootenv.load())   # (a restart: still on)
            assert "not acknowledged" in bootenv.power.store.unreadable
            bootenv.power.store.acknowledge()   # (an admin acknowledged it: REST test)
            r.ok(r.apply("x1", "plain"), 60)
        finally:
            for p in (pdu, pdu2, pdu3):
                p.close()
    print("boards: two steps in order (off_s outside the queue); ten one-step jobs on one PDU "
          "serialized with the gap; ten concurrent two-step jobs all kept on disk while off; "
          "PDUs in parallel; a queue timeout; with two at a time an on only after its own "
          "off; a stop and a server stop (many boards, the stop's gap) send every on; one "
          "outlet from two mappings one reset at a time; a crash's on sent first from the "
          "current board settings, the boot caught; a failing on retried by itself and notified; a "
          "fixed token used by the retry; an admin's cancel; an unreadable store an alarm  OK")


def main():
    test_requests_and_settings()
    test_queue()
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("SKIP the simulator part: needs POSIX pseudo-terminals")
        return
    test_with_boards()
    print("\nPASS: bootloader resets by webhook")


if __name__ == "__main__":
    main()
