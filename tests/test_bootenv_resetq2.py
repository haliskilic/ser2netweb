"""Bootloader resets by webhook (#221), part 2: the re-review of #222's cases against the
U-Boot simulator and a fake HTTP PDU (tests/test_bootenv_resetq.py has the PDU and part 1).

  * N6: a power-on URL that answers with a banner instead of HTTP: a failed try (logged,
    notified, retried) — the job ends, nothing hangs, the retry loop lives on;
  * N1 / N2: an admin's "send again" or "cancel" while the reset's own job owns the record
    (its off_s wait): refused, the job's own power-on goes, the pane says "in progress";
  * N3: the profile's power-on URL edited during off_s: the pinned request goes to the
    outlet that was switched off; a kept record whose profile now resolves elsewhere keeps
    its pinned request (said), and an admin's explicit "use the current request" re-targets
    it (old and new target in the answer);
  * N5: two profiles with the same reset: the record names the profile the job applied;
  * N8: once a server stop began no new power-off goes out (the reset fails cleanly);
  * N9: two mappings on one outlet: a job on one holds the outlet for its whole run, so a
    job on the other waits (never cuts the power while the first one saves);
  * L-d: a deleted mapping's record stays (retried) until an admin cancels it.

Run: python3 tests/test_bootenv_resetq2.py
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time

from _uboot_sim import UBootSim
from test_bootenv_resetq import Pdu, assign, two_step, wait_until
from test_bootenv_sim import FAST, Rig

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
    sims = {n: UBootSim(env={"bootdelay": "1", "loadaddr": "0x40200000", "serial#": n.upper()},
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
            r.add_profile("bannerp", prof)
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
            # ... fixed by an admin: the profile's current request used instead (the URL
            # differs, so only by an explicit action), the board powered on
            r.add_profile("bannerp", two_step(pdu, off_s=0.5))
            wait_until(r, lambda: bootenv.power_pending("n6")["current_differs"], 20,
                       "the difference seen")
            pdu.actions["/on/n6"] = lambda: (setattr(sims["n6"], "state", "prompt"),
                                             sims["n6"].say("\r\n=> "))
            old, new = r.run(bootenv.power.adopt("n6"))
            assert old == f"http://127.0.0.1:{banner.port}" and new == resetq.target_of(pdu.url)
            assert r.run(bootenv.power.retry("n6", {"ip": "local"})) == 200
            assert pdu.outlet["n6"] == "on" and bootenv.power_pending("n6") is None
            # ---- N1 / N2: during the reset's off_s the record is its job's: an admin's
            # "send again" and "cancel" are refused, the job's own power-on goes
            r.add_profile("slow", two_step(pdu, off_s=3))
            assign(r, "n1", "slow")
            job = r.apply("n1", "slow", values={"n": "n1"}, reset=True, reset_first=True)
            wait_until(r, lambda: pdu.outlet.get("n1") == "off", 30, "the off")
            assert bootenv.power_pending("n1")["state"] == "in_progress"
            for action in (lambda: bootenv.power.retry("n1", {"ip": "local"}),
                           lambda: bootenv.power.cancel("n1")):
                try:
                    r.run(action())
                except powermod.PowerOnBusy as e:
                    assert "job" in str(e) or "reset is under way" in str(e), e
                else:
                    raise AssertionError("an admin's action on an owned record went through")
            out = r.ok(job, 60)
            assert pdu.paths("n1") == ["/off/n1", "/on/n1"] and pdu.outlet["n1"] == "on", out
            assert bootenv.power_pending("n1") is None
            # ---- N3: the profile's power-on URL edited during off_s: the pinned request
            # goes to the outlet that was switched off, never to the new one
            r.add_profile("edited", two_step(pdu, off_s=2))
            assign(r, "n3", "edited")
            job = r.apply("n3", "edited", values={"n": "n3"}, reset=True, reset_first=True)
            wait_until(r, lambda: pdu.outlet.get("n3") == "off", 30, "the off")
            moved = two_step(pdu, off_s=2)
            moved["credentials"]["webhook_on_url"] = pdu.url + "/on/other-{n}"
            r.add_profile("edited", moved)
            r.ok(job, 60)
            assert pdu.paths("n3") == ["/off/n3", "/on/n3"], pdu.paths("n3")
            assert "/on/other-n3" not in pdu.paths() and pdu.outlet["n3"] == "on"
            # ---- N5: two profiles with the same reset: the record names the one applied
            r.add_profile("copy-old", {**two_step(pdu, off_s=2), "vars": {"x": "1"}})
            r.add_profile("board", two_step(pdu, off_s=2))
            assign(r, "c5", "board")
            job = r.apply("c5", "board", values={"n": "c5"}, reset=True, reset_first=True)
            wait_until(r, lambda: bootenv.power.store.get("c5") is not None, 30, "the record")
            assert bootenv.power.store.get("c5")["profile"] == "board"
            del r.state.config.bootenv["profiles"]["copy-old"]   # (its copy deleted: no matter)
            r.ok(job, 60)
            assert pdu.outlet["c5"] == "on"
            # ---- N9: two mappings on one outlet (one board, two consoles): a job on one
            # holds the outlet for its whole run; a job on the other waits for it
            r.add_profile("shared", two_step(pdu, off_s=2))
            assign(r, "a9", "shared", "both")
            assign(r, "b9", "shared", "both")
            r.add_profile("plain", {"vars": {"s2n": "x"}, "options": FAST})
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
            r.add_profile("stopp", two_step(pdu, off_s=1))
            assign(r, "n8", "stopp")
            res = r.failed(r.apply("n8", "stopp", values={"n": "n8"}, reset=True,
                                   reset_first=True), "reset", 60)
            assert "stopping" in res["detail"] and "/off/n8" not in pdu.paths(), res
        finally:
            pdu.close()
            banner.close()
    print("re-review: a banner instead of HTTP is a failed try (retried, notified, the job "
          "ends); an admin's send / cancel refused while the reset's job owns the record; "
          "an edited profile never re-targets the pinned power-on, an admin's explicit "
          "re-target does; the record names the applied profile; one outlet held for a "
          "whole job across mappings; a deleted mapping's record kept until cancelled; no "
          "power-off once a stop began  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: needs POSIX pseudo-terminals")
        return
    test_rereview()


if __name__ == "__main__":
    main()
