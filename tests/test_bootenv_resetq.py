"""Bootloader resets by webhook (#221): one- and two-step webhooks, the reset queue per
PDU, and a board never left powered off.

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

Run: python3 tests/test_bootenv_resetq.py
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

from _uboot_sim import UBootSim
from test_bootenv_sim import FAST, WHO, Rig

from ser2netweb.bootenv import profile as prof
from ser2netweb.bootenv import resetq
from ser2netweb.bootenv import section as sect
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
    item, _w = prof.parse_profile(two)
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
        e = raises(prof.parse_profile, {"vars": {}, "credentials": {key: "http://{h}/x"}},
                   exc=SequenceError)
        assert "fixed host" in str(e), e
        raises(prof.parse_profile, {"vars": {}, "credentials": {key: "ftp://h/x"}},
               exc=SequenceError)
    raises(prof.parse_profile, {"vars": {}, "options": {"reset": {"on_body": "{bad"}}},
           exc=SequenceError)
    raises(prof.parse_profile, {"vars": {}, "options": {"reset": {"off_s": 301}}},
           exc=SequenceError)
    raises(prof.parse_profile, {"vars": {}, "options": {"reset": {"webhook_mode": "x"}}},
           exc=SequenceError)
    # defaults: one step, 5 s, and still no reset at all (the preview's)
    d = prof.parse_profile({"vars": {}})[0]["options"]["reset"]
    assert d["method"] == "none" and d["webhook_mode"] == "single" and d["off_s"] == 5
    # the URLs are secrets: REDACTED in views, kept when REDACTED comes back
    view = prof.view(item, "p")
    assert view["credentials"]["webhook_off_url"] == prof.REDACTED
    assert view["credentials"]["webhook_on_url"] == prof.REDACTED
    again, _w = prof.parse_profile({**two, "credentials": view["credentials"]}, item)
    assert again["credentials"] == item["credentials"]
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
    # the power-on store: atomic, owner-only, read back
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "bootenv", "power-on.json")
        store = resetq.PowerOnStore(path)
        store.arm("m1", resetq.record_of(on, job="j1", by="admin", mapping_name="M1"))
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        again = resetq.PowerOnStore(path)
        assert again.load()["m1"]["request"]["url"] == on.url
        assert not os.path.exists(path + ".tmp")
        again.disarm("m1")
        assert not os.path.exists(path) and not resetq.PowerOnStore(path).load()
    print("requests: two steps with their own URL, method and body; parameters encoded, "
          "never in a host; nothing made without the on; secrets REDACTED; settings; the "
          "power-on store  OK")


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
    (each request may take `delay` seconds); every request is recorded."""

    def __init__(self, r, boards, delay=0.0, status=200):
        self.r, self.boards, self.delay, self.status = r, boards, delay, status
        self.hits: list[dict] = []
        self.actions: dict = {}   # (a path's own action instead of the board's power)
        self.lock = threading.Lock()
        pdu = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                t0 = time.monotonic()
                time.sleep(pdu.delay)
                path = self.path
                status = pdu.status
                self.send_response(status)
                self.end_headers()
                with pdu.lock:
                    pdu.hits.append({"path": path, "body": body, "start": t0,
                                     "end": time.monotonic(), "status": status,
                                     "key": self.headers.get("X-Key", "")})
                if status == 200:
                    pdu.act(path)
            do_PUT = do_GET = do_POST

            def log_message(self, *a):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def act(self, path):
        if path in self.actions:
            self.r.loop.call_soon_threadsafe(self.actions[path])
            return
        parts = path.strip("/").split("/")
        sim = self.boards.get(parts[-1])
        if sim is None:
            return
        fn = {"off": sim.power_off, "on": sim.power_on, "cycle": sim.power_on}.get(parts[0])
        if fn is not None:
            self.r.loop.call_soon_threadsafe(fn)

    def paths(self):
        with self.lock:
            return [h["path"] for h in self.hits]

    def close(self):
        self.server.shutdown()


def two_step(pdu, off_s=1.5):
    return {"vars": {"bootdelay": "1", "s2n": "{n}"}, "params": [{"name": "n"}],
            "options": {**FAST, "reset": {"method": "webhook", "webhook_mode": "two_step",
                                          "off_s": off_s}},
            "credentials": {"webhook_off_url": pdu.url + "/off/{n}",
                            "webhook_on_url": pdu.url + "/on/{n}",
                            "webhook_header": "X-Key: k9"}}


def one_step(pdu):
    return {"vars": {"bootdelay": "1", "s2n": "{n}"}, "params": [{"name": "n"}],
            "options": {**FAST, "reset": {"method": "webhook"}},
            "credentials": {"webhook_url": pdu.url + "/cycle/{n}"}}


def audit_lines(r):
    try:
        with open(r.state.audit_path, encoding="utf-8") as fh:
            return [ln for ln in fh if "bootenv_reset_request" in ln]
    except FileNotFoundError:
        return []


def test_with_boards():
    names = [f"b{i}" for i in range(10)] + ["two", "stop", "crash", "sv", "x1", "x2", "late"]
    sims = {n: UBootSim(env={"bootdelay": "1", "loadaddr": "0x40200000", "serial#": n.upper()},
                        tick=0.02) for n in names}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        pdu = Pdu(r, sims)
        pdu2 = Pdu(r, sims, delay=1.0)
        pdu3 = Pdu(r, sims, delay=1.0)
        try:
            # ---- a two-step reset: off, the board's wait outside the queue, on
            r.add_profile("two", two_step(pdu))
            r.state.config.bootenv["mappings"]["two"] = {"profile": "two",
                                                         "values": {"n": "two"}}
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
            assert not bootenv.power.items() and bootenv.power_pending("two") is None
            lines = audit_lines(r)
            assert any(f"off request to http://127.0.0.1:{pdu.server.server_port}: HTTP 200"
                       in ln for ln in lines), lines
            assert any("on request to" in ln and "HTTP 200" in ln for ln in lines), lines
            # ---- ten concurrent jobs on one PDU: one request at a time, the gap apart
            r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.4})
            r.add_profile("one", one_step(pdu))
            for n in names[:10]:
                r.state.config.bootenv["mappings"][n] = {"profile": "one", "values": {"n": n}}
            before = len(pdu.hits)
            jobs = [r.apply(n, "one", values={"n": n}, reset=True, reset_first=True)
                    for n in names[:10]]
            seen_queue = []

            async def watch():
                while any(j.running for j in jobs):
                    seen_queue.extend((j.progress or {}).get("queue", 0) for j in jobs)
                    await asyncio.sleep(0.02)
            r.run(watch())
            for n, j in zip(names[:10], jobs):
                st = r.finish(j, 120)
                assert st["state"] == "done", (n, st["result"], r.transcript(j))
            cyc = sorted(pdu.hits[before:], key=lambda h: h["start"])
            assert len(cyc) == 10 and {h["path"] for h in cyc} == {f"/cycle/{n}"
                                                                   for n in names[:10]}
            spacing = [cyc[i + 1]["start"] - cyc[i]["end"] for i in range(9)]
            assert min(spacing) >= 0.38, spacing   # (the gap, measured at the PDU)
            assert max(seen_queue) >= 5, max(seen_queue)   # (positions were shown)
            assert any("waiting in the reset queue" in r.transcript(j) for j in jobs)
            # ---- two PDUs: side by side
            r.add_profile("p2", {**one_step(pdu2)})
            r.add_profile("p3", {**one_step(pdu3)})
            for n, p in (("x1", "p2"), ("x2", "p3")):
                r.state.config.bootenv["mappings"][n] = {"profile": p, "values": {"n": n}}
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
                r.state.config.bootenv["mappings"]["x2"] = {"profile": "p2",
                                                            "values": {"n": "x2"}}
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
            # ---- a stop between off and on: the on goes anyway
            r.add_profile("slowoff", two_step(pdu, off_s=4))
            r.state.config.bootenv["mappings"]["stop"] = {"profile": "slowoff",
                                                          "values": {"n": "stop"}}
            job = r.apply("stop", "slowoff", values={"n": "stop"}, reset=True,
                          reset_first=True)

            async def after_off():
                end = time.monotonic() + 30
                while "/off/stop" not in pdu.paths():
                    assert time.monotonic() < end
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.3)
            r.run(after_off())
            assert bootenv.power_pending("stop") is not None   # (kept while it is off)
            r.state.sequences.stop(job.id, WHO)
            st = r.finish(job, 30)
            assert st["state"] == "stopped", st["result"]
            assert pdu.paths()[-2:] == ["/off/stop", "/on/stop"], pdu.paths()
            assert bootenv.power_pending("stop") is None and sims["stop"].state != "off"
            # ---- a server stop between off and on: the on goes before the stop ends
            r.state.config.bootenv["mappings"]["sv"] = {"profile": "slowoff",
                                                        "values": {"n": "sv"}}
            job = r.apply("sv", "slowoff", values={"n": "sv"}, reset=True, reset_first=True)

            async def server_stop():
                end = time.monotonic() + 30
                while "/off/sv" not in pdu.paths():
                    assert time.monotonic() < end
                    await asyncio.sleep(0.02)
                from ser2netweb.sequences import jobs as jobsmod
                keep_wait = jobsmod.STOP_WAIT_S
                jobsmod.STOP_WAIT_S = 0.2
                try:
                    await r.state.sequences.stop_all()
                finally:
                    jobsmod.STOP_WAIT_S = keep_wait
                assert bootenv.save_wait_budget() >= 0
                await bootenv.wait_power_on()
                await r.state.sequences.load()   # (as a start does: jobs may run again)
            r.run(server_stop())
            assert pdu.paths()[-2:] == ["/off/sv", "/on/sv"], pdu.paths()
            assert bootenv.power_pending("sv") is None
            # ---- a crash between off and on: the on request kept on disk is sent at the
            # next start, before any job runs on that mapping
            on = resetq.HookRequest(step="on", url=pdu2.url + "/on/crash", method="POST",
                                    body="", header="")
            bootenv.power.arm("crash", resetq.record_of(on, job="j0", by="admin",
                                                        mapping_name="crash"))
            sims["crash"].power_off()

            def crash_on():   # (powered on: its bootcmd fails, U-Boot's prompt shows)
                sims["crash"].state = "prompt"
                sims["crash"].say("\r\n=> ")
            pdu2.actions["/on/crash"] = crash_on
            heard = {}
            feed = sims["crash"].feed

            def first_byte(data):
                heard.setdefault("t", time.monotonic())
                feed(data)
            sims["crash"].feed = first_byte
            r.run(bootenv.load())   # (a start: the store read, the on request sent)
            r.add_profile("plain", {"vars": {"s2n": "after"}, "options": FAST})
            job = r.apply("crash", "plain")   # (at once: it waits for the on request)
            r.ok(job, 60)
            got = [h for h in pdu2.hits if h["path"] == "/on/crash"]
            assert len(got) == 1 and heard["t"] >= got[0]["end"], (got, heard)
            assert sims["crash"].stored["s2n"] == "after" and not bootenv.power.items()
            assert any("crash: on request to" in ln for ln in audit_lines(r))
            # ---- a PDU that answers 503: the off failed, yet the on went (the board may
            # be off); the on failed too, so the mapping stays marked, and the next job
            # sends it first and does nothing else until it is answered
            pdu.status = 503
            r.state.config.bootenv["mappings"]["late"] = {"profile": "two",
                                                          "values": {"n": "late"}}
            res = r.failed(r.apply("late", "two", values={"n": "late"}, reset=True,
                                   reset_first=True), "reset", 60)
            assert "off request answered HTTP 503" in res["detail"], res
            assert pdu.paths()[-2:] == ["/off/late", "/on/late"], pdu.paths()
            assert any("power-on request failed" in w for w in res["bootenv"]["warnings"])
            pending = bootenv.power_pending("late")
            assert pending and pending["tries"] == 1 and "503" in pending["error"], pending
            heard = len(sims["late"].heard)
            res = r.failed(r.apply("late", "plain"), "reset", 60)
            assert "still not answered" in res["detail"] and "HTTP 503" in res["detail"], res
            assert bootenv.power_pending("late")["tries"] == 2
            assert len(sims["late"].heard) == heard   # (nothing else was done)
            pdu.status = 200

            def late_on():   # (powered on: its bootcmd fails, U-Boot's prompt shows)
                sims["late"].state = "prompt"
                sims["late"].say("\r\n=> ")
            pdu.actions["/on/late"] = late_on
            r.ok(r.apply("late", "plain"), 60)
            assert pdu.paths()[-1] == "/on/late" and bootenv.power_pending("late") is None
        finally:
            for p in (pdu, pdu2, pdu3):
                p.close()
    print("boards: two steps in order (off_s outside the queue), ten jobs on one PDU "
          "serialized with the gap, queue positions shown, PDUs in parallel, a queue "
          "timeout, a stop and a server stop between off and on send on, a crash's on sent "
          "at the next start first, a failed on keeps the mapping marked, every request "
          "audited  OK")


def main():
    test_requests_and_settings()
    test_queue()
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: the simulator part needs POSIX pseudo-terminals")
        return
    test_with_boards()


if __name__ == "__main__":
    main()
