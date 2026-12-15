"""Bootloader environment jobs against the simulated U-Boot, part 2: the second and third
reviews' groups (tests/test_bootenv_sim.py has the rest and the rig; two files keep each
under run_all's time limit). POSIX pseudo-terminals; skipped on Windows.

  * the second review's: the dirty mark is on disk before the first RAM change and stays
    when the server stops mid-way (the job cancelled), so after a restart no job saves
    until a reset; the first keys are Ctrl-U and a blank line (a line a console user left
    typed is not run, a repeatable command is not repeated; hush and the simple parser);
    saveenv's answers of other media and versions (old NOR, redundant SPI, EEPROM, NAND
    with a bad block) stored once; backslashes written by A and read back exactly
    (U-Boot's printenv escapes them), refused for B; a value of several lines whose later
    line reads serial#=... is not the board's serial#; a reboot verify that fails after
    saveenv says saveenv reported success; a printenv cut short decides nothing; a web
    console user keeps the board from being reset; a bulk by serial# does not wait for a
    job that ended before it began; a mapping restart waits for saveenv's answer; the
    reset webhook takes the admin's values, not an operator's;
  * the third review's: a save counts only on saveenv's return code (hush: `saveenv &&
    echo <nonce>`), quiet failures (2016 MMC / FAT, 2019's empty answer) are failures and
    the simple parser's unknown answer is "storage unknown"; saveenv that set U-Boot's
    default environment is never retried nor followed by saveenv advice; a board running
    a colleague's silent command is not reset, asked or not, within a minute of their
    input; a continuation prompt someone left is left with Ctrl-C; a stop in the middle of
    a line is rolled back after a resync; a stop during saveenv waits for its answer, a
    server stop waits for it, an update waits for the job; the mark follows the board
    when the ports are swapped; hidden ".name" variables are read and kept; after a reset
    that shows "bad CRC" nothing is saved unless forced, and a reboot verify that finds it
    says "not loaded".

Run: python3 tests/test_bootenv_sim2.py
"""
from __future__ import annotations

import asyncio
import http.server
import inspect
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._uboot_sim import UBootSim
from tests.bootenv.test_bootenv_sim import FAST, WHO, Hook, Rig

from ser2netweb.bootenv.service import Source, Target
from ser2netweb.sequences.jobs import Who


OLD_SAVES = {
    # (U-Boot 2016.x common/env_flash.c, single copy; cmd_nvedit's do_env_save)
    "nor": "Saving Environment to Flash...\r\nUn-Protected 1 sectors\r\nErasing Flash...\r\n"
           ". done\r\nErased 1 sectors\r\nWriting to Flash... done\r\nProtected 1 sectors\r\n",
    # (common/env_sf.c with CONFIG_ENV_OFFSET_REDUND)
    "spi": "Saving Environment to SPI Flash...\r\nSF: Detected n25q128a13 with page size 256 "
           "Bytes, erase size 64 KiB, total 16 MiB\r\nErasing SPI flash...Writing to SPI "
           "flash...done\r\nValid environment: 2\r\n",
    # (common/env_eeprom.c: nothing of its own)
    "eep": "Saving Environment to EEPROM...\r\n",
    # (any version, env/nand.c: a bad block in CONFIG_ENV_RANGE)
    "nand": "Saving Environment to NAND... Erasing NAND...\r\n\rSkipping bad block at  "
            "0x00400000\r\n\rErasing at 0x4e0000 -- 100% complete.\r\nWriting to NAND... OK"
            "\r\nOK\r\n",
    "odd": "Saving Environment to Somewhere...\r\nsomething we never saw\r\n",
}


def test_second_review():
    from ser2netweb.sequences import jobs as jobsmod
    from ser2netweb.sequences.jobs import JobRefused
    env0 = {"bootdelay": "2", "loadaddr": "0x40200000"}
    sims = {"n1": UBootSim(env=dict(env0)),
            "c": UBootSim(env=dict(env0)), "cs": UBootSim(env=dict(env0), parser="simple",
                                                          missing=("env import",)),
            "bs": UBootSim(env={**env0, "serial#": "B1", "ml": "first\nserial#=FAKE"}),
            "rv": UBootSim(env=dict(env0)), "cut": UBootSim(env=dict(env0), cut_printenv=True),
            "w": UBootSim(env=dict(env0)), "f2": UBootSim(env={**env0, "serial#": "F"}),
            "g2": UBootSim(env={**env0, "serial#": "G"}),
            "sv": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... OK\r\n",
                           save_delay=1.5),
            **{k: UBootSim(env=dict(env0), save_answer=t) for k, t in OLD_SAVES.items()}}
    op = Who("op", "operator", "op", "127.0.0.1")
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        # ---- N1: the mark is on disk before the first RAM change; a stop of the server
        # (stop_all cancels what did not end in time) leaves it; after a restart no job
        # saves until the board is reset
        r.add_profile("slow", {"vars": {f"v{i}": "x" for i in range(10)},
                               "options": {**FAST, "method": "B", "line_delay_ms": 300}})
        job = r.apply("n1", "slow", reset=False)

        async def lines(n):
            end = time.monotonic() + 60
            while (job.progress or {}).get("done", 0) < n:
                assert time.monotonic() < end, job.progress
                await asyncio.sleep(0.02)
        r.run(lines(2))
        marks = bootenv.snapshots.marks()
        assert marks.get("n1", {}).get("state") == "writing", marks   # (a crash leaves it)
        keep = jobsmod.STOP_WAIT_S
        jobsmod.STOP_WAIT_S = 0.2   # (the rollback is cancelled half-way)
        try:
            r.run(r.state.sequences.stop_all())
        finally:
            jobsmod.STOP_WAIT_S = keep
        assert job.state == "stopped", job.result
        assert "n1" in bootenv.snapshots.marks()
        r.run(r.state.sequences.load())   # (a start: the regex workers again, the marks)
        bootenv._dirty = {}
        r.run(bootenv.load())
        assert bootenv.dirty_of("n1"), "the mark did not survive the restart"
        assert not any(k.startswith("v") for k in sims["n1"].stored)
        res = r.failed(r.start(bootenv.start_var, "n1", op, "y", "1", op="set"), "precheck")
        assert "reset the board first" in res["detail"], res
        assert "y" not in sims["n1"].stored and not any(k.startswith("v")
                                                        for k in sims["n1"].stored)
        r.add_profile("rf", {"vars": {"z": "1"}, "options": {**FAST, "reset": {
            "method": "command"}, "autoboot": {"timeout_s": 10}}})
        out = r.ok(r.apply("n1", "rf", reset=True, reset_first=True), 90)
        assert out["persistent"] and not bootenv.dirty_of("n1")
        assert sims["n1"].stored.get("z") == "1" and not any(
            k.startswith("v") for k in sims["n1"].stored), sims["n1"].stored
        # ---- N2: never a bare Enter first: a line a console user left typed is not run,
        # the last (repeatable) command is not repeated; hush and the simple parser
        for mid in ("c", "cs"):
            r.start(sims[mid].feed, b"env set cnt x${cnt}\r")
            r.start(sims[mid].feed, b"setenv half typed")
            r.run(asyncio.sleep(0.3))
            out = r.ok(r.start(bootenv.start_pull, mid, op))
            assert out["vars"].get("cnt") == "x", (mid, out["vars"])
            assert "half" not in out["vars"] and "half" not in sims[mid].env, mid
            out = r.ok(r.start(bootenv.start_var, mid, op, "cnt"))
            assert out["value"] == "x" and sims[mid].env["cnt"] == "x", (mid, sims[mid].env)
        # ---- N3: other media's and versions' saveenv answers: stored once
        r.add_profile("p4", {"vars": {"bootdelay": "4"}, "options": FAST})
        for mid in OLD_SAVES:
            out = r.ok(r.apply(mid, "p4"))
            assert out["persistent"] and sims[mid].saves == 1, (mid, out)
            assert sims[mid].stored["bootdelay"] == "4"
            # (hush: its return code said so — "saveenv && echo <nonce>")
            assert out["save_check"] == "return code", out
        # ---- N4: backslashes: written by A, read back exactly; refused for B; a value of
        # several lines whose later line reads serial#=... is not the board's serial#
        out = r.ok(r.start(bootenv.start_pull, "bs", op))
        assert out["identity"]["serial#"] == "B1" and out["vars"]["serial#"] == "B1", out
        assert out["vars"]["ml"] == "first\nserial#=FAKE" and "ml" in out["multiline"], out
        for value in ("a\\b\\\\c", "ends with \\", "x\\;reset"):
            out = r.ok(r.start(bootenv.start_var, "bs", op, "q", value, op="set"))
            assert out["method"] == "A" and sims["bs"].stored["q"] == value, \
                (value, sims["bs"].stored.get("q"))
            out = r.ok(r.start(bootenv.start_var, "bs", op, "q"))
            assert out["value"] == value, out
        r.add_profile("bsb", {"vars": {"q2": "a\\b"}, "options": {**FAST, "method": "B"}})
        res = r.failed(r.apply("bs", "bsb"), "precheck")
        assert "backslash" in res["detail"] and "q2" not in sims["bs"].env, res
        # ---- N8: saveenv stored it, the check after a reset failed: said so
        r.add_profile("rv0", {"vars": {"bootdelay": "0"}, "options": {
            **FAST, "reboot_verify": True, "reset": {"method": "command"},
            "autoboot": {"timeout_s": 3}}})
        st = r.finish(r.apply("rv", "rv0", reset=True), 90)
        b = st["result"]["bootenv"]
        assert st["state"] == "failed" and sims["rv"].stored["bootdelay"] == "0", st["result"]
        assert b["storage"] == "reported" and "Do not reset" not in b["note"], b
        # ---- N10: a printenv cut short (no "Environment size") decides nothing
        res = r.failed(r.start(bootenv.start_pull, "cut", op), "device")
        assert "Environment size" in res["detail"], res
        r.failed(r.apply("cut", "p4"), "device")
        assert sims["cut"].saves == 0
        # ---- N9: a web console that types to the board: no reset (unless asked for)
        sims["w"].state = "kernel"
        r.add_profile("rw", {"vars": {"x": "1"}, "options": {**FAST, "reset": {
            "method": "command"}}})
        r.state.sequences.writers = lambda mid: {"writers": [{"kind": "console",
                                                              "label": "op's web console"}]}
        try:
            job = r.apply("w", "rw")
            res = r.failed(job, "no_answer")
            assert "web console" in res["detail"], res
            assert any("web console" in w for w in res["bootenv"]["warnings"]), res
        finally:
            del r.state.sequences.writers
        # ---- N11: a bulk by serial# does not wait for a job that ended before it began
        r.add_profile("ser2", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip"}],
                               "options": FAST})

        async def bulk():
            group = await bootenv.start_bulk(
                WHO, Source("profile", "ser2"),
                [Target(m, by_serial={"F": {"ip": "1.1.1.1"}, "G": {"ip": "2.2.2.2"}})
                 for m in ("f2", "g2")])
            r.state.sequences.stop(group.jobs[0].id, WHO)   # (before its task ran)
            return group
        group = r.run(bulk())
        t0 = time.monotonic()
        r.finish(group.jobs[1], 60)
        assert group.jobs[1].state == "done", group.jobs[1].result
        assert time.monotonic() - t0 < 30 and sims["g2"].stored["ipaddr"] == "2.2.2.2"
        assert "before it began" in (group.jobs[0].result or {}).get("detail", "")
        # ---- N12: a mapping restart waits for saveenv's answer
        job = r.apply("sv", "p4")

        async def restart():
            while (job.progress or {}).get("phase") != "save":
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)
            t = time.monotonic()
            await r.state.supervisor.restart_mapping(r.state.config.get_mapping("sv"))
            return time.monotonic() - t
        waited = r.run(restart())
        st = r.finish(job, 60)
        assert sims["sv"].stored["bootdelay"] == "4" and waited > 0.8, (waited, st["result"])
        assert st["state"] == "done", st["result"]
        # ---- N6: the reset webhook takes the admin's values (the mapping's default
        # environment), never the operator's
        server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            Hook.hits.clear()
            loop = r.loop
            Hook.on_hit = lambda: loop.call_soon_threadsafe(sims["w"].power_on)
            url = f"http://127.0.0.1:{server.server_port}/outlet/{{outlet}}"
            r.add_profile("hook", {"vars": {"k": "{outlet}"},
                                   "params": [{"name": "outlet"}],
                                   "options": {**FAST, "reset": {
                                       "method": "webhook",
                                       "webhook_body": '{"outlet": "{outlet}"}'},
                                       "autoboot": {"timeout_s": 10}},
                                   "credentials": {"webhook_url": url}})
            r.state.config.bootenv.setdefault("mappings", {})["w"] = {
                "profile": "hook", "values": {"outlet": "3"}, "mode": "merge"}
            sims["w"].state = "kernel"
            r.ok(r.start(bootenv.start_apply, "w", op, Source("profile", "hook"),
                         values={"outlet": '4", "outlet": "all'}, reset=True), 60)
            assert Hook.hits[-1][:2] == ("/outlet/3", '{"outlet": "3"}'), Hook.hits
            sims["w"].state = "kernel"
            r.ok(r.apply("w", "hook", values={"outlet": "5/../all"}, reset=True), 60)
            assert Hook.hits[-1][:2] == ("/outlet/5%2F..%2Fall", '{"outlet": "5/../all"}'), \
                Hook.hits
        finally:
            Hook.on_hit = None
            server.shutdown()
        # (a value starting with - is refused for a custom profile's templates only)
        try:
            job = r.start(bootenv.start_var, "w", op, "x", "-1", op="set")
        except JobRefused:
            raise AssertionError("a value starting with - is fine for U-Boot's setenv") \
                from None
        r.ok(job)
        assert sims["w"].stored["x"] == "-1"
    print("second review: the dirty mark before writing and after a server stop, Ctrl-U and a "
          "blank line first, old saveenv answers, backslashes, multi-line values, stored "
          "then failed, printenv cut short, web consoles, bulk, restart during saveenv, "
          "webhook values  OK")


FAILED_SAVES = {
    # (U-Boot 2016.x common/env_mmc.c, no card; env_fat.c + disk/part.c)
    "mmc": "Saving Environment to MMC...\r\n!No MMC card found\r\n",
    "fat": "Saving Environment to FAT...\r\n** Bad device mmc 0 **\r\n",
    # (2018.03-2019.x env/env.c: a medium without save, or not initialized: nothing)
    "quiet": "",
}


class Term:
    """A colleague's terminal: a TCP client of the mapping (its input is the bridge's
    last_input)."""

    def __init__(self, r, mid):
        self.r, self.mid = r, mid

    def send(self, text: bytes, linger: float = 0.3) -> None:
        port = self.r.state.config.get_mapping(self.mid).network.port

        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(text)
            await writer.drain()
            await asyncio.sleep(linger)
            writer.close()
            await asyncio.sleep(0.2)
        self.r.run(go())


def test_third_review():
    from ser2netweb.state import AppState
    from ser2netweb.updates import guards
    env0 = {"bootdelay": "2", "loadaddr": "0x40200000"}
    a1 = {**env0, "serial#": "A1", "ethaddr": "00:11:22:33:44:01"}
    b2 = {**env0, "serial#": "B2", "ethaddr": "00:11:22:33:44:02"}
    sims = {**{f"f_{k}": UBootSim(env=dict(env0), save_ok=False, save_answer=t)
               for k, t in FAILED_SAVES.items()},
            "fs": UBootSim(env=dict(env0), parser="simple", missing=("env import",),
                           save_answer="Saving Environment to Somewhere...\r\nhm\r\n"),
            "sf": UBootSim(env={**env0, "serial#": "S5"}, save_ok=False,
                           save_answer="Saving Environment to SPI Flash...\r\nSF: Unsupported "
                                       "flash IDs: manuf 00\r\n*** Warning - spi_flash_probe() "
                                       "failed, using default environment\r\n"),
            "busy": UBootSim(env=dict(env0)), "ps2": UBootSim(env=dict(env0)),
            "mid": UBootSim(env=dict(env0)),
            "slow": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... "
                                                          "OK\r\n", save_delay=2.0),
            "ma": UBootSim(env=dict(a1)), "mb": UBootSim(env=dict(b2)),
            "dot": UBootSim(env={**env0, ".flags": "ipaddr:i", "s2n_vis": "1"}),
            "noa": UBootSim(env=dict(env0), printenv_a=False),
            "crc": UBootSim(env={**env0, "serial#": "C11"}),
            "dmg": UBootSim(env=dict(env0), bad_after_save=True),
            "stop": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... "
                                                          "OK\r\n", save_delay=2.0)}
    op = Who("op", "operator", "op", "127.0.0.1")
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        r.add_profile("p4", {"vars": {"bootdelay": "4"}, "options": FAST})
        reset = {**FAST, "reset": {"method": "command"}}
        # ---- T1: a save counts only when its return code said so (hush: the nonce);
        # quiet failures (no MMC card, a FAT device, 2019's empty answer) are failures,
        # never "stored" from a RAM read-back; the mark stays
        for k in FAILED_SAVES:
            mid = f"f_{k}"
            res = r.failed(r.apply(mid, "p4"), "save")
            b = res["bootenv"]
            assert b["storage"] == "unknown" and not b.get("stored"), (mid, b)
            assert sims[mid].stored["bootdelay"] == "2" and bootenv.dirty_of(mid), mid
            assert "s2n-saved-" in sims[mid].commands_run[-1], sims[mid].commands_run
        # (the simple parser can't: an answer that is neither is "storage unknown", saveenv
        # once, the mark kept)
        res = r.failed(r.apply("fs", "p4"), "save")
        b = res["bootenv"]
        assert b["storage"] == "unknown" and b.get("save_unknown") and sims["fs"].saves == 1, b
        assert "Do not reset" in b["note"] and "run a pull" in b["note"], b
        assert bootenv.dirty_of("fs")["state"] == "save_unknown", b
        # ---- T5: saveenv set U-Boot's default environment (a failed SPI probe): never
        # retried, never "run saveenv" advice
        res = r.failed(r.apply("sf", "p4"), "save")
        b = res["bootenv"]
        assert b.get("ram_replaced") and "do NOT run saveenv" in b["note"], b
        assert sims["sf"].stored["serial#"] == "S5" and bootenv.dirty_of("sf"), b
        assert sum(c.startswith("saveenv") for c in sims["sf"].commands_run) == 1
        # ---- T2: a board that runs someone's silent command is never reset on a guess
        r.add_profile("rc", {"vars": {"x": "1"}, "options": reset})
        boots = sims["busy"].boots
        Term(r, "busy").send(b"sleep 6\r")
        res = r.failed(r.apply("busy", "rc"), "no_answer")
        assert "ask for a reset" in res["detail"] and sims["busy"].boots == boots, res
        res = r.failed(r.apply("busy", "rc", reset=True), "no_answer")
        assert "the console was used" in res["detail"] and sims["busy"].boots == boots, res
        r.run(asyncio.sleep(6))
        r.ok(r.start(bootenv.start_pull, "busy", op))
        # ---- T3: a continuation prompt (an open quote someone left) is left with Ctrl-C,
        # the half line not run
        Term(r, "ps2").send(b"setenv q 'abc\r")
        assert sims["ps2"].state == "ps2"
        out = r.ok(r.start(bootenv.start_pull, "ps2", op))
        assert "q" not in out["vars"] and sims["ps2"].state == "prompt", out["vars"]
        # ... and a stop in the middle of a line: the rollback resyncs first (Ctrl-C), then
        # resets; nothing of the half line runs
        r.add_profile("chars", {"vars": {f"v{i}": f"value-{i}" for i in range(6)},
                                "options": {**reset, "method": "B", "char_delay_ms": 40}})
        job = r.apply("mid", "chars", reset=True)

        async def mid_line():
            while (job.progress or {}).get("done", 0) < 2:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.45)   # (inside the third line)
        r.run(mid_line())
        r.state.sequences.stop(job.id, WHO)
        st = r.finish(job, 90)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and b.get("rollback") == "reset", (b, r.transcript(job))
        assert not any(k.startswith("v") for k in sims["mid"].env), sims["mid"].env
        assert not bootenv.dirty_of("mid")
        # ---- T4: a stop during saveenv waits for its answer (a stop can't undo a flash
        # write); the server stop waits for every saveenv (stop_engine, before the jobs);
        # an update waits for bootloader environment jobs
        job = r.apply("stop", "p4")

        async def in_save(j):
            while (j.progress or {}).get("phase") != "save":
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
        r.run(in_save(job))
        assert any("bootloader environment job" in t for t in guards.busy(r.state)), \
            guards.busy(r.state)
        r.state.sequences.stop(job.id, WHO)
        st = r.finish(job, 30)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and b.get("stored") and b["storage"] == "reported", b
        assert sims["stop"].stored["bootdelay"] == "4" and not bootenv.dirty_of("stop")
        src = inspect.getsource(AppState.stop_engine)
        assert src.index("bootenv.wait_stop_first") < src.index("sequences.stop_all"), src
        # ---- T6: the mark is the board's: the boards' adapters come back swapped
        r.add_profile("half", {"vars": {"bootcmd": "HALF"}, "options": reset})
        r.ok(r.apply("ma", "half", save=False))
        assert bootenv.dirty_of("ma")["identity"]["serial#"] == "A1"
        pa, pb = r.ptys["ma"].path, r.ptys["mb"].path

        async def swap():
            async with r.state.edit_config():
                r.state.config.get_mapping("ma").serial.port = pb
                r.state.config.get_mapping("mb").serial.port = pa
            for m in ("ma", "mb"):
                await r.state.supervisor.apply_mapping(r.state.config.get_mapping(m))
            await asyncio.sleep(1.0)
        r.run(swap())
        res = r.failed(r.start(bootenv.start_var, "mb", op, "y", "1", op="set"), "precheck")
        assert "the board has moved" in res["detail"] and "y" not in sims["ma"].stored, res
        out = r.ok(r.start(bootenv.start_var, "ma", op, "y", "1", op="set"))   # (board B)
        assert any("for another board" in w for w in out["warnings"]), out
        assert sims["mb"].stored["y"] == "1" and sims["ma"].stored.get("bootcmd") != "HALF"
        res = r.failed(r.start(bootenv.start_var, "mb", op, "y", "1", op="set"), "precheck")
        r.add_profile("p4r", {"vars": {"bootdelay": "4"}, "options": reset})
        out = r.ok(r.apply("mb", "p4r", reset=True, reset_first=True), 60)   # (board A reset)
        assert sims["ma"].stored["bootdelay"] == "4" and "bootcmd" not in sims["ma"].stored
        assert not bootenv.concerns("mb", {"serial#": "A1"}), bootenv._dirty
        # ---- T7: variables whose name starts with "." are read (printenv -a), kept by
        # exact, warned about by factory; a printenv without -a is said
        out = r.ok(r.start(bootenv.start_pull, "dot", op))
        assert out["vars"].get(".flags") == "ipaddr:i" and ".flags" in out["unsafe"], out
        r.add_profile("ex", {"vars": {"bootdelay": "3"}, "options": FAST})
        out = r.ok(r.apply("dot", "ex", mode="exact"))
        assert sims["dot"].stored.get(".flags") == "ipaddr:i" and \
            "s2n_vis" not in sims["dot"].stored, sims["dot"].stored
        out = r.ok(r.start(bootenv.start_pull, "noa", op))
        assert any("no -a" in w for w in out["warnings"]), out
        # ---- T11: U-Boot's own "bad CRC, using default environment" after a reset: the
        # stored environment was not loaded — nothing is saved over it unless forced
        sims["crc"].stored_bad = True
        res = r.failed(r.apply("crc", "p4r", reset=True, reset_first=True), "precheck")
        assert "default environment" in res["detail"], res
        assert bootenv.dirty_of("crc")["state"] == "default_env"
        res = r.failed(r.apply("crc", "p4"), "precheck")   # (later jobs: the mark)
        out = r.ok(r.apply("crc", "p4", force=True))
        assert sims["crc"].stored["bootdelay"] == "4" and not bootenv.dirty_of("crc"), out
        # ... and a reboot verify that finds it: never "stored"
        r.add_profile("rv", {"vars": {"bootdelay": "5"}, "options": {**reset,
                                                                     "reboot_verify": True}})
        res = r.failed(r.apply("dmg", "rv", reset=True), "verify")
        b = res["bootenv"]
        assert b["storage"] == "not loaded" and "default environment" in b["note"], b
    print("third review: saveenv's return code, quiet failures, default environment set by "
          "saveenv, no reset without an answer, continuation prompts, a stop mid-line, a stop "
          "during saveenv, server stops and updates, swapped boards, dot variables, bad CRC "
          "after a reset  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: needs POSIX pseudo-terminals")
        return
    test_second_review()
    test_third_review()


if __name__ == "__main__":
    main()
