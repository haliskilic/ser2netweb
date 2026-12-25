"""Bootloader environment jobs against the simulated U-Boot, part 3: the final check's
findings and the preview's defaults (tests/bootenv/test_bootenv_sim.py has the rig). POSIX
pseudo-terminals; skipped on Windows.

  * F1: after a saveenv that failed or did not answer, the board's RAM holds the only good
    copy: the job and every later one say "do not reset; run a pull or retry saveenv", no
    reset of this feature's (reset first, asked or silent) happens until acknowledged, and
    retrying saveenv (the apply again) stores it and clears the mark;
  * F2: a mark is cleared only on evidence about the same board: a reset first or a pull of
    another board on the marked mapping (U-Boot, or Linux) leaves the moved board's mark;
  * F3: a server stop's limit grows by the saveenv wait and the power-on requests'
    tail (the last step), so the engine's own steps keep their time;
  * F4: a stop while the saveenv line is typed clears the line, rolls back, and does not
    wait for an answer that can't come;
  * F5: who wrote to the board last outlives a restart of the mapping;
  * F6: the retry's read-back compares the whole environment: a failed saveenv that dropped
    a variable is not run again;
  * F7: a never-saved board's "bad CRC" first boot passes for an admin's new_board apply;
  * F8: the simple parser and a medium that prints nothing: unknown, marked;
  * F9: a failure printed by saveenv wins over its return code;
  * the preview's defaults: no reset unless an admin set one (a reboot verify without one
    is skipped; reset_board refuses "none").

Run: python3 tests/bootenv/test_bootenv_sim3.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._uboot_sim import UBootSim
from tests.bootenv.test_bootenv_sim import WHO, Rig
from tests.bootenv.test_bootenv_sim2 import Term

from ser2netweb.bootenv.service import UNSAVED
from ser2netweb.sequences.jobs import Who

OP = Who("op", "operator", "op", "127.0.0.1")
ENV0 = {"bootdelay": "2", "loadaddr": "0x40200000"}
FAIL = "Saving Environment to Flash... Erasing Flash...\r\n. done\r\nWriting to Flash... Flash " \
       "not Erased\r\nFailed (1)\r\n"


class DropSave(UBootSim):
    """saveenv fails and loses a variable of the RAM environment on the way (no "using
    default environment" text: a vendor fork)."""

    def _run(self, argv):
        if argv and argv[0] == "saveenv":
            self.rc = 1
            self.env.pop("ethaddr", None)
            self.say("Saving Environment to Flash... Failed (1)\r\n")
            return
        super()._run(argv)


def test_final_check():
    import ser2netweb.runtime as runtime
    sims = {"un": UBootSim(env={**ENV0, "serial#": "U1"}, save_ok=False, save_answer=FAIL),
            "ma": UBootSim(env={**ENV0, "serial#": "A1", "ethaddr": "00:11:22:33:44:01"}),
            "mb": UBootSim(env={**ENV0, "serial#": "B2", "ethaddr": "00:11:22:33:44:02"}),
            "lx": UBootSim(linux=True, env={"bootdelay": "1", "serial#": "L3"}),
            "ty": UBootSim(env=dict(ENV0)),
            "rs": UBootSim(env=dict(ENV0)),
            "dr": DropSave(env={**ENV0, "ethaddr": "00:11:22:33:44:05"}),
            "nb": UBootSim(env=dict(ENV0)),
            "vt": UBootSim(env=dict(ENV0), save_answer="Saving Environment to MMC...\r\n"
                                                         "!No MMC card found\r\n"),
            "sq": UBootSim(env=dict(ENV0), parser="simple", missing=("env import",),
                           save_answer="Saving Environment to EEPROM...\r\n"),
            "df": UBootSim(env=dict(ENV0))}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        # (the boards reset by their reset command — all but df, the preview's defaults;
        # ma also logs in to Linux: a board that runs it is moved onto its port below)
        reset = {"reset": {"method": "command"}}
        for mid in sims:
            if mid != "df":
                r.board(mid, options=reset)
        r.board("ty", options={**reset, "char_delay_ms": 60})
        r.board("ma", options=reset, credentials={"login_password": "secret"})
        r.add_profile("p4", {"vars": {"bootdelay": "4"}})
        r.add_profile("p5", {"vars": {"bootdelay": "5"}})
        # ---- F1: a failed saveenv leaves the only good copy in RAM
        res = r.failed(r.apply("un", "p4"), "save")
        b = res["bootenv"]
        assert b["storage"] == "unknown" and "Do not reset" in b["note"], b
        assert "run a pull" in b["note"] and "retry saveenv" in b["note"], b
        mark = bootenv.dirty_of("un")
        assert mark["state"] == "save_unknown" and "do not reset" in mark["detail"], mark
        # ... every later job says so, and resets nothing of the board
        boots = sims["un"].boots
        out = r.ok(r.start(bootenv.start_pull, "un", OP, reset=True))
        assert UNSAVED in out["warnings"], out
        out = r.ok(r.start(bootenv.start_var, "un", OP, "bootdelay"))
        assert UNSAVED in out["warnings"] and out["value"] == "4", out
        res = r.failed(r.apply("un", "p4", reset=True, reset_first=True), "precheck")
        assert "do not reset" in res["detail"] and "run a pull" in res["detail"], res
        sims["un"].state = "kernel"   # (it does not answer: asked to reset, still not)
        res = r.failed(r.apply("un", "p4", reset=True), "no_answer")
        assert "do not reset" in res["detail"] and "ack_unsaved" in res["detail"], res
        assert sims["un"].boots == boots
        sims["un"].state = "prompt"
        # ... retrying saveenv (the apply again) is the remedy: stored, the mark gone
        sims["un"].save_ok, sims["un"].save_answer = True, None
        out = r.ok(r.apply("un", "p4"))
        assert out["persistent"] and sims["un"].stored["bootdelay"] == "4", out
        assert not bootenv.dirty_of("un") and sims["un"].boots == boots
        # ... and after another failure, an acknowledged reset first is made
        sims["un"].save_ok, sims["un"].save_answer = False, FAIL
        r.failed(r.apply("un", "p5"), "save")
        assert bootenv.dirty_of("un")["state"] == "save_unknown"
        sims["un"].save_ok, sims["un"].save_answer = True, None
        out = r.ok(r.apply("un", "p5", reset=True, reset_first=True, ack_unsaved=True), 60)
        assert sims["un"].boots == boots + 1 and sims["un"].stored["bootdelay"] == "5", out
        assert not bootenv.dirty_of("un")
        # ---- F8: the simple parser, a medium that prints nothing: unknown, marked
        res = r.failed(r.apply("sq", "p4"), "save")
        assert res["bootenv"]["storage"] == "unknown" and \
            bootenv.dirty_of("sq")["state"] == "save_unknown", res
        # ---- F9: a failure printed by saveenv wins over its return code
        res = r.failed(r.apply("vt", "p4"), "save")
        assert res["bootenv"]["storage"] == "unknown" and \
            "printed a failure" in res["detail"], res
        # ---- F2: a reset first / a pull of another board never clears the moved board's mark
        r.add_profile("half", {"vars": {"bootcmd": "HALF"}})
        job_a = r.apply("ma", "half", save=False)
        r.ok(job_a)
        assert bootenv.dirty_of("ma")["identity"]["serial#"] == "A1"
        pa, pb, pl = r.ptys["ma"].path, r.ptys["mb"].path, r.ptys["lx"].path

        async def ports(**to):
            async with r.state.edit_config():
                for m, port in to.items():
                    r.state.config.get_mapping(m).serial.port = port
            for m in to:
                await r.state.supervisor.apply_mapping(r.state.config.get_mapping(m))
            await asyncio.sleep(1.0)

        def board_a_marked():
            return any((i.get("identity") or {}).get("serial#") == "A1"
                       for i in bootenv._dirty.values())
        r.run(ports(ma=pb, mb=pa))
        r.ok(r.apply("ma", "p4", reset=True, reset_first=True), 60)   # (board B, reset)
        assert board_a_marked(), bootenv._dirty
        res = r.failed(r.start(bootenv.start_var, "mb", OP, "y", "1", op="set"), "precheck")
        assert "the board has moved" in res["detail"], res
        # ... a board that runs Linux on the mapping that holds board A's mark: its pull
        # clears none of it
        sims["lx"].state = "login"
        r.add_profile("lxp", {"vars": {}})
        r.run(ports(ma=pl, lx=pb))
        r.ok(r.start(bootenv.start_pull, "ma", OP, profile="lxp"), 60)
        assert board_a_marked(), bootenv._dirty
        # ... nor does a mark that names no board (U-Boot's default environment seen
        # before the backup read the board) replace one that names a board
        r.run(bootenv.mark_dirty("ma", job_a, "test", state="default_env"))
        assert board_a_marked() and bootenv.dirty_of("ma")["state"] == "default_env"
        r.run(ports(ma=pa, mb=pb, lx=pl))
        # ---- F4: a stop while the saveenv line is typed: cleared, rolled back, no wait
        r.add_profile("slow", {"vars": {"x": "1"}, "options": {"method": "B"}})
        job = r.apply("ty", "slow", reset=False)

        async def typing():
            while (job.progress or {}).get("phase") != "save":
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.5)
        r.run(typing())
        t0 = time.monotonic()
        r.state.sequences.stop(job.id, WHO)
        st = r.finish(job, 90)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and time.monotonic() - t0 < 45, (b, r.transcript(job))
        assert not b.get("save_sent") and b.get("rollback") == "restored", b
        assert sims["ty"].saves == 0 and "x" not in sims["ty"].env, sims["ty"].env
        assert sims["ty"].state == "prompt" and sims["ty"].line == "", sims["ty"].line
        assert not bootenv.dirty_of("ty")
        # ---- F5: who wrote last outlives a restart of the mapping
        r.add_profile("rc", {"vars": {"x": "1"}})
        Term(r, "rs").send(b"sleep 8\r")
        r.run(r.state.supervisor.restart_mapping(r.state.config.get_mapping("rs")))
        r.run(asyncio.sleep(1.0))
        boots = sims["rs"].boots
        res = r.failed(r.apply("rs", "rc", reset=True), "no_answer")
        assert "the console was used" in res["detail"] and sims["rs"].boots == boots, res
        r.run(asyncio.sleep(8))
        # ---- F6: the retry's read-back compares all of it: saveenv dropped a variable
        res = r.failed(r.apply("dr", "p4"), "save")
        b = res["bootenv"]
        assert b.get("ram_replaced") and "do NOT run saveenv" in b["note"], b
        assert sum(c.startswith("saveenv") for c in sims["dr"].commands_run) == 1
        # ---- F7: a never-saved board ("bad CRC" at its first boot), for an admin
        sims["nb"].stored_bad = True
        res = r.failed(r.apply("nb", "p4", reset=True, reset_first=True), "precheck")
        assert "default environment" in res["detail"], res
        out = r.ok(r.apply("nb", "p4", reset=True, reset_first=True, new_board=True), 60)
        assert sims["nb"].stored["bootdelay"] == "4" and not sims["nb"].stored_bad, out
        assert any("a new board" in w for w in out["warnings"]), out
        assert not bootenv.dirty_of("nb")
        # ---- the preview's defaults: no reset unless an admin set one
        r.add_profile("nores", {"vars": {"bootdelay": "6"}, "options": {"reboot_verify": True}})
        out = r.ok(r.apply("df", "nores", reset=True))
        assert "reboot" not in out and "reset" not in sims["df"].commands_run, out
        res = r.failed(r.apply("df", "nores", reset=True, reset_first=True), "precheck")
        assert "an admin sets one" in res["detail"], res
        # ---- F3 (as #222's verification set it): a server stop's limit grows by the
        # saveenv wait (30 s, before the jobs stop) and by the power-on requests' tail (at
        # the very end, after the mappings and ports stopped) — the engine keeps its own 20 s
        import inspect

        from ser2netweb.bootenv import power as powermod
        from ser2netweb.bootenv import service as servicemod
        from ser2netweb.state import AppState
        assert servicemod.STOP_SAVE_S == 30
        assert runtime.SHUTDOWN_HTTP_TIMEOUT_S + runtime.SHUTDOWN_ENGINE_TIMEOUT_S <= 28
        src = inspect.getsource(AppState.stop_engine)
        order = ["bootenv.power.begin_stop", "bootenv.wait_stop_first", "sequences.stop_all",
                 "supervisor.stop_all", "ports.stop", "bootenv.wait_power_on"]
        at = [src.index(s) for s in order]
        assert at == sorted(at), list(zip(order, at))
        assert src.count("wait_power_on") == 1 and src.rstrip().endswith(
            "await self.bootenv.wait_power_on()"), src[-300:]
        keep = servicemod.STOP_SAVE_S
        servicemod.STOP_SAVE_S = 0.5
        bootenv._saving["df"] = asyncio.Event()   # (a saveenv that never answers)
        try:
            assert bootenv.save_wait_budget() == 0.5   # (no power-on request kept)
            t0 = time.monotonic()
            r.run(bootenv.wait_stop_first())
            assert 0.4 <= time.monotonic() - t0 < 2, time.monotonic() - t0
        finally:
            servicemod.STOP_SAVE_S = keep
            bootenv._saving.pop("df", None)
        assert bootenv.save_wait_budget() == 0 and powermod.STOP_MAX_S == 110
    print("final check: an unknown save keeps its RAM copy (no reset until acknowledged, the "
          "retry stores it), quiet media, a failure text over the return code, marks cleared "
          "only by the same board, a stop while saveenv is typed, last writers across a "
          "restart, the retry's whole read-back, new boards, no reset by default, the stop's "
          "budget  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("SKIP: needs POSIX pseudo-terminals")
        return
    test_final_check()
    print("\nPASS: bootloader environment jobs on a simulated U-Boot, part 3")


if __name__ == "__main__":
    main()
