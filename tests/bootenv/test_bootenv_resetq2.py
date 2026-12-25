"""Bootloader resets by webhook (#221), part 2: the re-review of #222's cases against the
U-Boot simulator and a fake HTTP PDU (tests/test_bootenv_resetq.py has the PDU and part 1).

  * N6: a power-on URL that answers with a banner instead of HTTP: a failed try (logged,
    notified, retried) — the job ends, nothing hangs, the retry loop lives on;
  * N1 / N2: an admin's "send again" or "cancel" while the reset's own job owns the record
    (its off_s wait): refused, the job's own power-on goes, the pane says "in progress";
  * N3: the board settings' power-on URL edited during off_s: the pinned request goes to
    the outlet that was switched off; a kept record whose mapping's board settings now
    resolve elsewhere keep its pinned request (said), and an admin's explicit "use the
    current request" re-targets it (old and new target in the answer);
  * N5: two profiles on boards with the same reset: the record names the profile the job
    applied;
  * N8: once a server stop began no new power-off goes out (the reset fails cleanly);
  * N9: two mappings on one outlet: a job on one holds the outlet for its whole run, so a
    job on the other waits (never cuts the power while the first one saves);
  * L-d: a deleted mapping's record stays (retried) until an admin cancels it.
The reset is a mapping's board's since 3.8.0 (tests/test_bootenv_resetq.py: add, assign).

Run: python3 tests/test_bootenv_resetq2.py
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._uboot_sim import UBootSim
from tests.bootenv.test_bootenv_resetq import PROFILE, Pdu, add, assign, two_step, wait_until
from tests.bootenv.test_bootenv_sim import Rig

from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import power as powermod
from ser2netweb.bootenv import resetq
from ser2netweb.bootenv import section as sect


class Banner:
    """A TCP port that answers like SSH: not HTTP."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _a = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            with conn:
                conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
                time.sleep(0.05)

    def close(self):
        self.sock.close()


def test_rereview():
    names = ["n6", "n1", "n2", "n3", "n3b", "c5", "n8", "a9", "b9"]
    # (the PDU switches before it answers, and a job stops the autoboot once it has the
    # power-on answer: a countdown of bootdelay x 0.16 s at this tick, 1.3 s, outlasts an
    # answer heard late on a loaded runner — 1 gave 0.16 s, missed in CI after 0.3 s)
    sims = {n: UBootSim(env={"bootdelay": "8", "loadaddr": "0x40200000", "serial#": n.upper()},
                        tick=0.02) for n in names}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        notes: list[tuple] = []
        r.state.notifier.emit = lambda event, key, mapping, detail="", **kw: notes.append(
            (event, key, mapping, detail)) or True
        r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
        pdu = Pdu(r, sims)
        banner = Banner()
        try:
            # ---- N6: the power-on URL reaches a banner (a mistyped port): a failed try —
            # the job ends, the record has a try and an error, retried, notified
            prof = two_step(pdu, off_s=0.5)
            prof["credentials"]["webhook_on_url"] = f"http://127.0.0.1:{banner.port}/on/{{n}}"
            add(r, "bannerp", prof)
            assign(r, "n6", "bannerp")
            job = r.apply("n6", "bannerp", values={"n": "n6"}, reset=True, reset_first=True)
            st = r.finish(job, 60)
            assert st["state"] == "failed" and "power-on request failed" in \
                st["result"]["detail"], st["result"]
            pending = bootenv.power_pending("n6")
            assert pending["tries"] >= 1 and "no answer" in pending["error"], pending
            assert any(e[0] == "board_power_off" for e in notes), notes
            hits = banner.hits
            wait_until(r, lambda: banner.hits > hits, 20, "a retry")   # (the loop lives)
            # ... fixed by an admin: the board settings' current request used instead (the
            # URL differs, so only by an explicit action), the board powered on
            r.board("n6", **two_step(pdu, off_s=0.5))
            wait_until(r, lambda: bootenv.power_pending("n6")["current_differs"], 20,
                       "the difference seen")
            pdu.actions["/on/n6"] = lambda: (setattr(sims["n6"], "state", "prompt"),
                                             sims["n6"].say("\r\n=> "))
            shown = bootenv.power_pending("n6", True)
            # (the PDUs and a fingerprint of each URL: never a URL's path — verification V-2)
            assert shown["current_digest"] and shown["current_shown"]["url"] == \
                resetq.target_of(pdu.url) + "/…", shown
            assert shown["request_shown"]["url"] == f"http://127.0.0.1:{banner.port}/…"
            assert shown["request_shown"]["url_mark"] != shown["current_shown"]["url_mark"]
            assert "/on/" not in json.dumps(shown), shown
            old, new = r.run(bootenv.power.adopt("n6", shown["token"], shown["current_digest"]))
            assert old == f"http://127.0.0.1:{banner.port}" and new == resetq.target_of(pdu.url)
            assert r.run(bootenv.power.retry("n6", {"ip": "local"})) == 200
            assert pdu.outlet["n6"] == "on" and bootenv.power_pending("n6") is None
            # ---- N1 / N2: during the reset's off_s the record is its job's: an admin's
            # "send again" and "cancel" are refused, the job's own power-on goes
            add(r, "slow", two_step(pdu, off_s=3))
            assign(r, "n1", "slow")
            job = r.apply("n1", "slow", values={"n": "n1"}, reset=True, reset_first=True)
            wait_until(r, lambda: pdu.outlet.get("n1") == "off", 30, "the off")
            assert bootenv.power_pending("n1")["state"] == "in_progress"
            for action in (lambda: bootenv.power.retry("n1", {"ip": "local"}),
                           lambda: bootenv.power.cancel("n1", "")):
                try:
                    r.run(action())
                except powermod.PowerOnBusy as e:
                    assert "job" in str(e) or "reset is under way" in str(e), e
                else:
                    raise AssertionError("an admin's action on an owned record went through")
            out = r.ok(job, 60)
            assert pdu.paths("n1") == ["/off/n1", "/on/n1"] and pdu.outlet["n1"] == "on", out
            assert bootenv.power_pending("n1") is None
            # ---- N3: the board settings' power-on URL edited during off_s: the pinned
            # request goes to the outlet that was switched off, never to the new one
            add(r, "edited", two_step(pdu, off_s=2))
            assign(r, "n3", "edited")
            job = r.apply("n3", "edited", values={"n": "n3"}, reset=True, reset_first=True)
            wait_until(r, lambda: pdu.outlet.get("n3") == "off", 30, "the off")
            moved = two_step(pdu, off_s=2)
            moved["credentials"]["webhook_on_url"] = pdu.url + "/on/other-{n}"
            r.board("n3", **moved)
            r.ok(job, 60)
            assert pdu.paths("n3") == ["/off/n3", "/on/n3"], pdu.paths("n3")
            assert "/on/other-n3" not in pdu.paths() and pdu.outlet["n3"] == "on"
            # ---- N5: two profiles, boards with the same reset: the record names the one
            # applied
            add(r, "copy-old", two_step(pdu, off_s=2))
            r.add_profile("copy-old", {**PROFILE, "vars": {"x": "1"}})
            add(r, "board", two_step(pdu, off_s=2))
            assign(r, "c5", "board")
            job = r.apply("c5", "board", values={"n": "c5"}, reset=True, reset_first=True)
            wait_until(r, lambda: bootenv.power.store.get("c5") is not None, 30, "the record")
            assert bootenv.power.store.get("c5")["profile"] == "board"
            del r.state.config.bootenv["profiles"]["copy-old"]   # (its copy deleted: no matter)
            r.ok(job, 60)
            assert pdu.outlet["c5"] == "on"
            # ---- N9: two mappings on one outlet (one board, two consoles): a job on one
            # holds the outlet for its whole run; a job on the other waits for it
            add(r, "shared", two_step(pdu, off_s=2))
            assign(r, "a9", "shared", "both")
            assign(r, "b9", "shared", "both")
            r.add_profile("plain", {"vars": {"s2n": "x"}})
            pdu.actions["/off/both"] = sims["a9"].power_off   # (the outlet: a9's board)
            pdu.actions["/on/both"] = sims["a9"].power_on
            ja = r.apply("a9", "shared", values={"n": "both"}, reset=True, reset_first=True)
            wait_until(r, lambda: "/off/both" in pdu.paths(), 30, "a9's off")
            jb = r.apply("b9", "plain")   # (no reset of its own: still waits for a9's job)
            r.ok(ja, 60)
            r.ok(jb, 60)
            tb = r.transcript(jb)
            assert "switches the same outlet" in tb, tb
            # ---- L-d: a deleted mapping's record stays (retried) until an admin cancels it
            pdu.status = 503
            bootenv.power.store.arm("gone1", {**resetq.record_of(
                mapping="gone1", mapping_name="gone board", profile="shared",
                values={"n": "gone1"}, outlet="og",
                on=resetq.HookRequest(step="on", url=pdu.url + "/on/gone1", method="POST",
                                      body="", header="X-Key: k9"),
                job="j", by="admin"), "state": "pending"})
            async def kick():   # (what a start does: on the event loop)
                bootenv.power.start_all()
            r.run(kick())
            wait_until(r, lambda: (bootenv.power_pending("gone1") or {}).get("tries", 0) >= 2,
                       30, "two tries")
            p = bootenv.power_pending("gone1")
            assert p["mapping_gone"] and p["mapping_name"] == "gone board", p
            assert r.run(bootenv.power.cancel("gone1", p["token"]))
            assert bootenv.power_pending("gone1") is None
            pdu.status = 200
            # ---- N8: once a server stop began, no new power-off goes out
            async def stop_begins():
                bootenv.power.begin_stop()
            r.run(stop_begins())
            add(r, "stopp", two_step(pdu, off_s=1))
            assign(r, "n8", "stopp")
            res = r.failed(r.apply("n8", "stopp", values={"n": "n8"}, reset=True,
                                   reset_first=True), "reset", 60)
            assert "stopping" in res["detail"] and "/off/n8" not in pdu.paths(), res
        finally:
            pdu.close()
            banner.close()
    print("re-review: a banner instead of HTTP is a failed try (retried, notified, the job "
          "ends); an admin's send / cancel refused while the reset's job owns the record; "
          "edited board settings never re-target the pinned power-on, an admin's explicit "
          "re-target does; the record names the applied profile; one outlet held for a "
          "whole job across mappings; a deleted mapping's record kept until cancelled; no "
          "power-off once a stop began  OK")


def test_third_review():
    """#222's third review: M1 the stop sends a running reset's power-on first (a 30 s
    saveenv wait emulated), M2 a re-target racing an older try, M3 a stale confirmation,
    L3 a Host header, L4 operators, L5 another mapping's record, L6 the folder, L7 a
    bounded outlet wait."""
    from ser2netweb.bootenv import power as powermod
    from ser2netweb.bootenv.service import POWER_FILE, SNAP_DIR
    from ser2netweb.sequences import jobs as jobsmod
    names = ["m2", "m3", "h3", "s1", "s2", "l7", "st"]
    sims = {n: UBootSim(env={"bootdelay": "1", "loadaddr": "0x40200000", "serial#": n.upper()},
                        tick=0.02) for n in names}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
        pdu = Pdu(r, sims)
        slow = Pdu(r, sims, delay={"on": 1.5, "off": 0.0})

        async def kick():
            bootenv.power.start_all()

        def keep(mid, profile, url, header="X-Key: k9", state="pending"):
            bootenv.power.store.arm(mid, {**resetq.record_of(
                mapping=mid, mapping_name=mid, profile=profile, values={"n": mid},
                outlet=f"o-{mid}", on=resetq.HookRequest(step="on", url=url, method="POST",
                                                         body="", header=header),
                job="j", by="admin"), "state": state})
        try:
            # ---- L6: the folder of the pinned requests is the owner's only — made so with
            # the first record, not at a start with nothing to keep (a data directory a
            # 2.x service's move looks at gets no new folder)
            r.run(bootenv.load())
            folder = os.path.join(r.state.data_dir, SNAP_DIR)
            assert not os.path.exists(folder), os.listdir(folder)
            keep("l6", "none", pdu.url + "/on/l6")
            if os.name == "posix":
                assert os.stat(folder).st_mode & 0o777 == 0o700, oct(os.stat(folder).st_mode)
            bootenv.power.store.disarm("l6")
            # ---- M2: a re-target while an older try is in flight: the older answer does
            # not remove the record; the new request goes, and the admin hears its answer
            r.board("m2", **two_step(pdu, off_s=1))   # (now: PDU "pdu", /on/m2)
            keep("m2", "m2p", slow.url + "/on/m2")         # (pinned: the slow PDU)
            r.run(kick())
            wait_until(r, lambda: bootenv.resetq.waiting().get(
                resetq.target_of(slow.url), {}).get("running", 0) >= 1, 20, "the older try")
            shown = bootenv.power_pending("m2", True)
            assert shown["current_digest"] and "another PDU" in shown["current_differs"]
            old, new = r.run(bootenv.power.adopt("m2", shown["token"],
                                                 shown["current_digest"]))
            assert (old, new) == (resetq.target_of(slow.url), resetq.target_of(pdu.url))
            status = r.run(bootenv.power.retry("m2", {"ip": "local", "user": "admin"}))
            assert status == 200 and bootenv.power_pending("m2") is None
            assert slow.paths("m2") == ["/on/m2"] and pdu.paths("m2") == ["/on/m2"], \
                (slow.paths(), pdu.paths())
            # ---- M3: a confirmation of what is no longer there: refused
            pdu.status = 503
            r.board("m3", **two_step(pdu, off_s=1))
            keep("m3", "m3p", slow.url + "/on/m3")
            slow.status = 503
            r.run(kick())
            wait_until(r, lambda: (bootenv.power_pending("m3", True) or {}).get(
                "current_digest"), 20, "the difference seen")
            shown = bootenv.power_pending("m3", True)
            moved = two_step(pdu, off_s=1)
            moved["credentials"]["webhook_on_url"] = pdu.url + "/on/elsewhere-{n}"
            r.board("m3", **moved)   # (edited again after the page showed it)
            for token, digest in ((shown["token"], shown["current_digest"]),
                                  ("stale", shown["current_digest"])):
                try:
                    r.run(bootenv.power.adopt("m3", token, digest))
                except powermod.PowerOnStale as e:
                    assert "look again" in str(e)
                else:
                    raise AssertionError("a stale confirmation re-targeted")
            assert bootenv.power.store.get("m3")["request"]["url"] == slow.url + "/on/m3"
            # (verification N-b: looking again shows what the settings resolve to now —
            # worked out on the GET, not at the last try —, and that confirmation goes)
            fresh = bootenv.power_pending("m3", True)
            assert fresh["current_digest"] != shown["current_digest"], (fresh, shown)
            r.run(bootenv.power.adopt("m3", fresh["token"], fresh["current_digest"]))
            assert bootenv.power.store.get("m3")["request"]["url"] == \
                pdu.url + "/on/elsewhere-m3"
            r.run(bootenv.power.cancel("m3", shown["token"]))
            pdu.status = slow.status = 200
            # ---- L3 / L4: a Host header change is no rotated token; operators see no
            # PDU address in any field
            hp = two_step(pdu, off_s=1, header="Host: other-pdu.lan")
            r.board("h3", **hp)
            pdu.status = 503
            keep("h3", "h3p", pdu.url + "/on/h3", header="X-Key: k9")
            r.run(kick())
            wait_until(r, lambda: (bootenv.power_pending("h3") or {}).get("tries", 0) >= 1, 20,
                       "a try")
            assert [h["key"] for h in pdu.hits if h["path"] == "/on/h3"] == ["k9"]
            seen = bootenv.power_pending("h3")
            assert "another header line" in seen["current_differs"], seen
            for field in ("target", "current_target", "request_shown", "current_shown",
                          "current_digest"):
                assert field not in seen, field
            assert "127.0.0.1" not in json.dumps(seen), seen
            r.run(bootenv.power.cancel("h3", seen["token"]))
            # ---- L5: a job refused because of another mapping's record on its outlet
            # names that mapping and its endpoint
            add(r, "pair", two_step(pdu, off_s=1))
            assign(r, "s1", "pair", "both")
            assign(r, "s2", "pair", "both")
            pair = bootenv.board_or_why("s1")[0]
            reqs = resetq.build(pair["options"]["reset"], pair["credentials"], {"n": "both"})
            bootenv.power.store.arm("s1", {**resetq.record_of(
                mapping="s1", mapping_name="s1", profile="pair", values={"n": "both"},
                outlet=resetq.outlet_of(reqs), on=reqs[-1], job="j", by="admin"),
                "state": "pending"})
            r.add_profile("plain", {"vars": {"s2n": "x"}})
            res = r.failed(r.apply("s2", "plain"), "reset", 60)
            assert "kept for mapping “s1”" in res["detail"], res
            assert "/api/v1/mappings/s1/bootenv/power-on" in res["detail"], res
            r.run(bootenv.power.cancel("s1", bootenv.power.store.get("s1")["token"]))
            pdu.status = 200
            # ---- L7: a background try waits for its outlet a bounded time, then fails
            keep_wait = powermod.OUTLET_WAIT_S
            powermod.OUTLET_WAIT_S = 0.5
            try:
                keep("l7", "pair", pdu.url + "/on/l7")

                async def held():
                    await bootenv.power.locks.acquire("o-l7", "job-elsewhere")
                    bootenv.power.start_all()
                r.run(held())
                wait_until(r, lambda: "held by a running job" in (
                    bootenv.power_pending("l7") or {}).get("error", ""), 20, "the bounded wait")
                bootenv.power.locks.release("o-l7", "job-elsewhere")
                wait_until(r, lambda: bootenv.power_pending("l7") is None, 30, "sent after all")
            finally:
                powermod.OUTLET_WAIT_S = keep_wait
            # ---- M4: a record failing for days (10,000 tries) or with a damaged count: one
            # try, then the capped wait — never an overflow and a restart storm
            logs: list[str] = []
            real_log = r.state.log
            r.state.log = lambda text, *a, **k: (logs.append(text), real_log(text, *a, **k))
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            port = dead.getsockname()[1]
            dead.close()   # (nothing listens: refused)
            for mid, tries in (("m4a", 10_000), ("m4b", "3x")):
                keep(mid, "pair", f"http://127.0.0.1:{port}/on/{mid}")
                bootenv.power.store.update(mid, lambda old, t=tries: {**old, "tries": t})
            r.run(kick())
            wait_until(r, lambda: resetq._int((bootenv.power.store.get("m4a") or {}).get(
                "tries")) == 10_001, 20, "one try")
            r.run(asyncio.sleep(3))
            assert resetq._int(bootenv.power.store.get("m4a")["tries"]) == 10_001
            assert resetq._int(bootenv.power.store.get("m4b")["tries"]) == 1   # (read as 0)
            assert not any("ended by an error" in ln for ln in logs), logs[-3:]
            nxt = bootenv.power.store.get("m4a")["next_try"]
            assert nxt and nxt - time.time() > powermod.RETRY_MAX_S - 10, nxt
            for mid in ("m4a", "m4b"):
                r.run(bootenv.power.cancel(mid, bootenv.power.store.get(mid)["token"]))
            r.state.log = real_log
            # ---- M1: a server stop while one job waits for saveenv (emulated: 30 s) and
            # another board is in its off_s wait: that board's power-on goes at once
            add(r, "long", two_step(pdu, off_s=60))
            assign(r, "st", "long")
            job = r.apply("st", "long", values={"n": "st"}, reset=True, reset_first=True)
            wait_until(r, lambda: pdu.outlet.get("st") == "off", 30, "the off")
            bootenv._saving["other"] = asyncio.Event()   # (never answers)

            async def server_stop():
                from ser2netweb.bootenv import service as servicemod
                t0 = time.monotonic()
                bootenv.power.begin_stop()
                keep_save, servicemod.STOP_SAVE_S = servicemod.STOP_SAVE_S, 4.0
                try:
                    await bootenv.wait_stop_first()   # (the saveenv wait: 4 s here)
                finally:
                    servicemod.STOP_SAVE_S = keep_save
                keep_stop = jobsmod.STOP_WAIT_S
                jobsmod.STOP_WAIT_S = 0.5
                try:
                    await r.state.sequences.stop_all()
                finally:
                    jobsmod.STOP_WAIT_S = keep_stop
                await bootenv.wait_power_on()
                return t0, time.monotonic() - t0
            t0, took = r.run(server_stop())
            on = [h for h in pdu.hits if h["path"] == "/on/st"]
            assert on and on[0]["start"] - t0 < 3, (on, t0)   # (not after the saveenv wait)
            assert pdu.outlet["st"] == "on" and 3.5 <= took <= 12, took
            assert not job.running
            bootenv._saving.pop("other", None)
            assert not os.path.exists(os.path.join(folder, POWER_FILE)) or \
                not bootenv.power.store.items()
        finally:
            pdu.close()
            slow.close()
    print("third review: a stop sends a reset's power-on at once (a saveenv wait beside it); "
          "a re-target racing an older try still sends the new request; a stale "
          "confirmation is refused; a Host header needs one; operators see no address; a "
          "refusal names the record's mapping; the folder is the owner's; an outlet wait is "
          "bounded  OK")


def test_verification():
    """#222's verification: V-2 a path-keyed webhook URL (Home Assistant's
    /api/webhook/<id>) never reaches an admin's view, and the requests are shown only when
    a re-target is offered; N-a a 200 whose record can't be removed (a full disk) says so
    and is no re-target; V-1 a server stop sends 20 kept power-ons on one PDU (0.6 s each)
    with the admin's gap, in a tail after the mappings and ports stopped (the real
    runtime.stop_engine, a saveenv wait before the jobs)."""
    from ser2netweb import runtime
    from ser2netweb.bootenv import service as servicemod
    sims = {n: UBootSim(env={"bootdelay": "1"}, tick=0.02) for n in ("v2a", "v2b")}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        r.state.config.bootenv["reset_queue"] = sect.parse_reset_queue({"gap_s": 0.2})
        pdu = Pdu(r, {}, delay={"on": 0.6, "off": 0.0})
        logs: list[str] = []
        real_log = r.state.log
        r.state.log = lambda text, *a, **k: (logs.append(text), real_log(text, *a, **k))

        def keep(mid, profile, url):
            bootenv.power.store.arm(mid, {**resetq.record_of(
                mapping=mid, mapping_name=mid, profile=profile, values={"n": mid},
                outlet=f"o-{mid}", on=resetq.HookRequest(step="on", url=url, method="POST",
                                                         body="", header="X-Key: k9"),
                job="j", by="admin"), "state": "pending"})
        try:
            # ---- V-2: the webhook's key sits in the URL's path
            ha = two_step(pdu, off_s=1)
            ha["credentials"]["webhook_on_url"] = pdu.url + "/on/NEW-s3cr3t-{n}"
            for mid in ("v2a", "v2b"):
                r.board(mid, **ha)
            keep("v2a", "ha", pdu.url + "/on/OLD-s3cr3t-v2a")   # (re-target offered)
            keep("v2b", "ha", pdu.url + "/on/NEW-s3cr3t-v2b")   # (the same request)
            seen = bootenv.power_pending("v2a", True)
            assert "s3cr3t" not in json.dumps(seen) and seen["current_digest"], seen
            assert seen["request_shown"]["url"] == seen["current_shown"]["url"] == \
                resetq.target_of(pdu.url) + "/…", seen
            assert seen["request_shown"]["url_mark"] != seen["current_shown"]["url_mark"]
            same = bootenv.power_pending("v2b", True)
            assert not same["current_differs"] and same["target"], same
            for field in ("request_shown", "current_shown", "current_digest"):
                assert field not in same, (field, same)
            assert "s3cr3t" not in json.dumps(bootenv.power.all_pending(True))
            assert "s3cr3t" not in json.dumps(bootenv.power.all_pending(False))
            # (the digest is keyed with this node's secret key: not a plain hash)
            import hashlib
            cur = resetq.build(boardmod.parse_board({"type": "uboot", **ha})["options"]["reset"],
                               ha["credentials"], {"n": "v2a"})[-1]
            plain = hashlib.sha256(f"POST\n{cur.url}\n\nx-key".encode()).hexdigest()[:16]
            assert seen["current_digest"] == resetq.request_digest(
                cur, r.state.config.secret_key) != plain
            for mid in ("v2a", "v2b"):
                r.run(bootenv.power.cancel(mid, bootenv.power.store.get(mid)["token"]))
            # ---- N-a: the PDU answers 200, but the record can't be removed (a full
            # disk): said as such — no "re-targeted" —, the record stays, and once the disk
            # has room again it goes
            keep("na", "plain2", pdu.url + "/on/na")
            full = [True]
            real_write = bootenv.power.store._write

            def write(items):
                if full[0] and "na" not in items:
                    raise OSError(28, "No space left on device")
                real_write(items)
            bootenv.power.store._write = write
            try:
                r.run(bootenv.power.retry("na", {"ip": "local", "user": "admin"}))
            except powermod.PowerOnFailed as e:
                assert e.answered and "HTTP 200 (the board is on)" in str(e) and \
                    "No space left" in str(e) and "re-target" not in str(e), e
            else:
                raise AssertionError("a record that could not be removed went unsaid")
            assert pdu.paths("na") == ["/on/na"] and bootenv.power.store.get("na")
            assert any("could not be written" in ln for ln in logs) and not any(
                "re-target" in ln for ln in logs), logs[-3:]
            full[0] = False
            wait_until(r, lambda: bootenv.power.store.get("na") is None, 30, "removed")
            bootenv.power.store._write = real_write
            # ---- V-1: 20 boards off on one PDU, 0.6 s per request, the admin's gap
            # 0.2 s: the real server stop — a saveenv that never answers (its wait 1 s
            # here), the jobs, the mappings and ports, then the power-ons' tail — sends all
            boards = [f"v1-{i:02d}" for i in range(20)]
            for mid in boards:
                keep(mid, "gone-profile", pdu.url + f"/on/{mid}")
            marks: dict[str, tuple[float, int]] = {}

            def answered():
                return len([h for h in pdu.hits if h["path"].startswith("/on/v1-")
                            and h["status"] == 200])

            def mark(name, real):
                async def step(*a, **k):
                    marks[name] = (time.monotonic(), answered())
                    return await real(*a, **k)
                return step
            r.state.supervisor.stop_all = mark("supervisor", r.state.supervisor.stop_all)
            r.state.ports.stop = mark("ports", r.state.ports.stop)
            bootenv._saving["x"] = asyncio.Event()
            keep_save, servicemod.STOP_SAVE_S = servicemod.STOP_SAVE_S, 1.0
            try:
                budget = bootenv.power.stop_budget()
                assert budget == powermod.STOP_MIN_S + 20 * (0.2 + 3.0), budget
                assert bootenv.save_wait_budget() == 1.0 + budget   # (added to the 20 s)
                t0 = time.monotonic()
                r.run(runtime.stop_engine(r.state))
                took = time.monotonic() - t0
            finally:
                servicemod.STOP_SAVE_S = keep_save
                bootenv._saving.pop("x", None)
            assert answered() == 20 and not bootenv.power.store.items(), pdu.paths()
            assert not any("exiting anyway" in ln for ln in logs), logs[-3:]
            # (the mappings and ports stopped first, not starved: right after the saveenv
            # wait, while the power-ons still went)
            for name in ("supervisor", "ports"):
                at, done = marks[name]
                assert at - t0 < 8 and done < 20, (name, at - t0, done)
            starts = sorted(h["start"] for h in pdu.hits if h["path"].startswith("/on/v1-"))
            gaps = [b - a for a, b in zip(starts, starts[1:])]
            assert min(gaps) >= 0.75, gaps   # (0.6 s each and the admin's 0.2 s between)
            assert 15 <= took < 40, took     # (more than the 14 s a fixed window gave)
        finally:
            r.state.log = real_log
            pdu.close()
    print("verification: a path-keyed webhook URL never reaches a view, the requests are "
          "shown only when a re-target is offered (PDU and fingerprint, keyed digest); a "
          "200 whose record can't be removed says so; a stop sends 20 power-ons with the "
          "admin's gap in a tail after the mappings and ports  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: needs POSIX pseudo-terminals")
        return
    test_rereview()
    test_third_review()
    test_verification()
    print("\nPASS: bootloader resets by webhook, part 2")


if __name__ == "__main__":
    main()
