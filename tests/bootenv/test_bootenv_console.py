"""The console driver of the bootloader environment's jobs (ser2netweb/bootenv/device.py)
on the U-Boot simulator (tests/_uboot_sim.py), wired straight to an engine Session (no
mapping, no port, no job: in-process on any OS, fast):

  * commands: an error answer (a long line shortened), a prompt that never comes, more
    output than a command may print, quiet() with a board that keeps printing;
  * the prompt: the profile's prompt that the board doesn't show, a continuation prompt
    that is the profile's own, no prompt after Ctrl-C, a Linux shell (not reset without
    a way to), a login reached by its reset command (the user logged in first), a reset
    after which no prompt comes, a wrong password;
  * resets: a DTR line the port can't set, a webhook reset without the queue, the time to
    settle, U-Boot booting its default environment (bad CRC), an autoboot pattern that is
    no valid regex, a keyed stop without its text;
  * reading: bdinfo's memstart/memsize form, fw_printenv failing, a custom profile's read
    regex that is not valid and one whose names can't be written back;
  * writing: method A without a RAM address or with a CRC that doesn't match, method C's
    script arriving damaged and fw_setenv failing, factory resets (custom, -f only),
    saves without a template or nowhere to save, a rollback (custom templates, values
    that only an import carries, an import that fails, what can't be put back).

Run: python3 tests/bootenv/test_bootenv_console.py
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._bootenv_boards import board, split
from tests._uboot_sim import UBootSim

from ser2netweb.bootenv import device
from ser2netweb.bootenv.board import merged
from ser2netweb.bootenv.device import Console
from ser2netweb.bootenv.plan import Plan, Probe, make_plan
from ser2netweb.bootenv.profile import parse_custom, parse_profile
from ser2netweb.sequences.engine import Inbox, Options, Session, StepFailed, Transcript


class SimLink:
    """The engine's Link to a simulator: what is written reaches it a moment later (as on
    a serial line), what it says goes to the session's inbox; a DTR or RTS pulse's end
    resets it (lines=False: a port that can't set them)."""

    def __init__(self, sim, inbox, lines=True):
        self.sim = sim
        sim.out = inbox.feed
        self.levels = {"dtr": True, "rts": True}
        self.lines = lines

    async def write(self, data):
        asyncio.get_running_loop().call_soon(self.sim.feed, bytes(data))

    async def send_break(self):
        pass

    def set_lines(self, **kw):
        if not self.lines:
            return False
        for name, value in kw.items():
            old, self.levels[name] = self.levels[name], value
            if old and not value:
                self.sim.state = "off"
                asyncio.get_running_loop().call_later(self.sim.tick, self.sim.power_on)
        return True


class Board(UBootSim):
    """The simulator with some commands answered otherwise (`overrides`: command ->
    (answer, rc), in U-Boot and in the Linux shell) or RAM that arrives damaged."""

    def __init__(self, *, overrides=None, damage=False, **kw):
        super().__init__(tick=0.02, **kw)
        self.overrides = dict(overrides or {})
        self.damage = damage

    def _run(self, argv):
        if argv[0] in self.overrides:
            text, self.rc = self.overrides[argv[0]]
            self.say(text)
            return
        super()._run(argv)

    def _sh(self, cmd):
        name = cmd.split()[0]
        if name in self.overrides:
            text, self.rc = self.overrides[name]
            return text
        return super()._sh(cmd)

    def rx_done(self, addr, data, padded):
        if self.damage and data:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        super().rx_done(addr, data, padded)


@contextlib.asynccontextmanager
async def console(sim, profile=None, custom=None, state="prompt", prompt="=> ", mode="uboot",
                  lines=True):
    """A Console on `sim` (at `state`, its prompt known unless `prompt` is None); `profile`
    written as 3.7 had it: its connection settings are the mapping's board's since 3.8.0
    (the console gets them merged, as a job does)."""
    inbox = Inbox()
    session = Session(SimLink(sim, inbox, lines), inbox, options=Options(),
                      transcript=Transcript())
    session.start()
    prof, brd = split(profile or {})
    item = merged(parse_profile(prof)[0], board(brd["type"], brd["options"],
                                               brd["credentials"], brd["custom"]))
    con = Console(session, item["options"], item["credentials"], {}, custom=custom)
    if state is not None:
        sim.state = state
    if prompt is not None:
        con.prompt, con.mode = prompt, mode
    try:
        yield con
    finally:
        sim.printing = False
        if sim._task is not None:
            sim._task.cancel()
        await session.close()


async def failed(aw, reason, contains=""):
    try:
        await aw
    except StepFailed as e:
        assert e.reason == reason, (reason, e.reason, e.detail)
        assert contains in e.detail, (contains, e.detail)
        return e
    raise AssertionError(f"did not fail ({reason}: {contains})")


TICK = time.get_clock_info("monotonic").resolution


def notes(con):
    return [e["text"] for e in con.s.transcript.tail(500) if e["kind"] == "note"]


def run(coro):
    asyncio.run(coro)


# ------------------------------------------------------------------ commands
def test_commands():
    async def main():
        sim = Board(env={"bootdelay": "1", "a": "x" * 300})
        async with console(sim) as con:
            e = await failed(con.cmd("y" * 130), "device", "the board answered “Unknown "
                                                           "command")
            assert ("“" + "y" * 117 + "...”") in e.detail, e.detail   # (shortened)
            with mock.patch.object(device, "CAPTURE_MAX", 100):
                await failed(con.cmd("printenv", errors=False), "device",
                             "the board printed more than 100 characters for one command")
            assert "Environment size" in await con.cmd("printenv")   # (fine again)
            await failed(con.cmd("sleep 5", timeout=0.3), "timeout",
                         "the prompt “=> ” did not come within 0.3 s")
            await con.resync()   # (Ctrl-C ends the sleep: the prompt again)
            assert sim.state == "prompt"
            sim.start_printing()
            t0 = time.monotonic()
            got = await con.quiet(0.3, 0.5)   # (never quiet: cut at the limit)
            took = time.monotonic() - t0
            assert "Writing block" in got and 0.4 - 2 * TICK <= took < 2.0, (took, got)
            sim.printing = False
            assert await con.save_entered() is False   # (no saveenv was sent)
    run(main())
    print("commands: errors (a long line shortened), too much output, no prompt, a board "
          "that keeps printing  OK")


# ------------------------------------------------------------------ the prompt
def test_prompts():
    """(Each case on a board of its own, side by side: most of the time is the boards'
    quiet periods.)"""
    async def not_shown():
        # the profile names a prompt the board doesn't show: none is found
        async with console(Board(), {"options": {"prompt": "U-Boot> "}}, prompt=None) as con:
            assert await con.find_prompt() == ""
            assert con._continuation("x\n> ")   # (hush's PS2: not this profile's prompt)
        async with console(Board(), {"options": {"prompt": "> "}}, prompt=None) as con:
            assert con._continuation("x\n> ") is False   # (the profile's prompt is "> ")

    async def silent():
        # no prompt after Ctrl-C (nothing answers)
        async with console(Board(), state="off", prompt=None) as con:
            await failed(con.resync(), "prompt", "no prompt after Ctrl-C")

    async def linux_kept():
        # a Linux shell: the board runs Linux, and the profile has no way to reset it
        sim = Board(linux=True)
        async with console(sim, state="shell", prompt=None) as con:
            assert await con.reach("uboot") == "linux" and con.mode == "linux"
            assert "version" in sim.commands_run[-1]

    async def login_then_reset():
        # a login prompt and a reset command: the user logged in first, then reset (the
        # board's reboot), the autoboot stopped, U-Boot's prompt
        sim = Board(linux=True, bootdelay=1)
        prof = {"options": {"reset": {"method": "command", "command": "reboot"}},
                "credentials": {"login_password": "secret"}}
        async with console(sim, prof, state="login", prompt=None) as con:
            sim.say("\r\nboard login: ")
            assert await con.reach("uboot") == "uboot", notes(con)
            assert con.was_reset and sim.boots == 1 and con.prompt == "=> "
            assert any("prompt “board login:" in n for n in notes(con)), notes(con)
            assert "reboot" in sim.commands_run, sim.commands_run

    async def none_after_reset():
        # no prompt after the reset (a keyed autoboot that a key doesn't stop, no Linux)
        sim = Board(keyed="stop!", bootdelay=1)
        prof = {"options": {"reset": {"method": "command", "command": "reboot"},
                            "autoboot": {"timeout_s": 5}}}
        async with console(sim, prof, state="shell", prompt=None) as con:
            sim.say("# ")
            await failed(con.reach("uboot"), "prompt",
                         "no prompt came after the reset and the autoboot stop")

    async def wrong_password():
        async with console(Board(linux=True), {"credentials": {"login_password": "wrong"}},
                           state="login", prompt="board login: ", mode="login") as con:
            await failed(con.login(), "login", "the Linux login did not give a shell")

    async def main():
        await asyncio.gather(not_shown(), silent(), linux_kept(), login_then_reset(),
                             none_after_reset(), wrong_password())
    run(main())
    print("prompts: the profile's own not shown, PS2 as the prompt, none after Ctrl-C, "
          "Linux kept, a login then a reset, none after a reset, a wrong password  OK")


# ------------------------------------------------------------------ resets
def test_resets():
    async def main():
        dtr = {"options": {"reset": {"method": "dtr", "pulse_ms": 10, "settle_s": 0.3}}}
        async with console(Board(), dtr, lines=False) as con:
            await failed(con.reset_board(), "reset", "the serial port can't set DTR")
        hook = {"options": {"reset": {"method": "webhook"}},
                "credentials": {"webhook_url": "http://pdu.test/x"}}
        async with console(Board(), hook) as con:
            await failed(con.reset_board(), "reset", "a webhook reset needs the reset queue")
        # the pulse, then the profile's settling time; a stored environment that is bad
        sim = Board(bootdelay=1)
        sim.stored_bad = True
        async with console(sim, dtr) as con:
            t0 = time.monotonic()
            await con.reset_board()
            took = time.monotonic() - t0
            # (asyncio runs a timer up to one clock tick early, and before Python 3.13
            # Windows' monotonic clock ticks every 15.6 ms: allowed for, twice)
            assert took >= 0.3 - 2 * TICK, (took, TICK)
            assert sim.boots == 1, sim.boots
            await con.stop_autoboot()
            await asyncio.sleep(0)
        sim = Board(bootdelay=1)
        sim.stored_bad = True
        async with console(sim, dtr) as con:
            await con.reset_and_stop()
            assert con.default_env_seen and con.was_reset, notes(con)
            assert any("U-Boot started with its default environment" in n
                       for n in notes(con)), notes(con)
        # an autoboot pattern that is no valid regex: that error, not "no autoboot text"
        prof = {"options": {"reset": {"method": "dtr", "pulse_ms": 10},
                            "autoboot": {"regex": "(unclosed", "timeout_s": 3}}}
        async with console(Board(bootdelay=1), prof) as con:
            await failed(con.reset_and_stop(), "regex", "is not valid")
        # a keyed stop without its text
        prof = {"options": {"reset": {"method": "dtr", "pulse_ms": 10},
                            "autoboot": {"key": "text", "timeout_s": 3}}}
        async with console(Board(bootdelay=1), prof) as con:
            await failed(con.reset_and_stop(), "autoboot",
                         "stop autoboot with a text, but have none")
    run(main())
    print("resets: a DTR line that can't be set, no queue for a webhook, settling, a bad "
          "CRC boot, an invalid autoboot regex, a keyed stop without its text  OK")


# ------------------------------------------------------------------ reading
def test_reading():
    async def main():
        p = Probe()
        Console._bdinfo(p, "memstart    = 0x80000000\nmemsize     = 0x10000000\n"
                           "relocaddr   = 0x8ff00000\n")
        assert p.dram == [(0x80000000, 0x10000000)] and p.relocaddr == 0x8FF00000, p
        assert p.sp is None
        Console._bdinfo(p, "memstart = 0x0\nmemsize = 0x0\n")
        assert p.dram == [] and p.relocaddr is None
        # fw_printenv that fails
        prof = {"options": {"linux": {"fw_printenv": "fw_printenvx"}}}
        async with console(Board(linux=True), prof, state="shell", prompt="# ",
                           mode="linux") as con:
            await failed(con.read_env(), "device", "fw_printenv failed: -sh: fw_printenvx: "
                                                   "not found")
        # a custom profile's read: names that can't be written back are marked unsafe
        custom = parse_custom({"read": "printenv"})
        sim = Board(env={"ok": "1", "-dash": "2", "esc": "a\x1bb"})
        async with console(sim, {"type": "custom", "custom": {}}, custom=custom,
                           mode="custom") as con:
            env = await con.read_env()
            assert env.vars["ok"] == "1" and env.unsafe == {"-dash", "esc"}, env
        # ... and one whose read regex is not valid
        custom = parse_custom({"read_regex": r"^(?P<name>[)(?P<value>.*)$"})
        async with console(Board(), {"type": "custom"}, custom=custom, mode="custom") as con:
            await failed(con.read_env(), "regex", "is not valid")
    run(main())
    print("reading: bdinfo's memstart/memsize, fw_printenv failing, a custom read (unsafe "
          "names, an invalid regex)  OK")


# ------------------------------------------------------------------ writing
def probe_of(**kw):
    base = dict(mode="uboot", commands=["env", "printenv", "setenv", "saveenv", "loady",
                                        "crc32", "bdinfo"], env_import=True,
                env_default="-a", setenv_force=True, parser="hush", size=(100, 8000),
                dram=[(0x40000000, 0x20000000)], relocaddr=0x5FF00000, sp=0x5EE00000)
    base.update(kw)
    return Probe(**base)


def test_writing():
    async def main():
        async with console(Board()) as con:
            await failed(con.write_a(Plan(mode="merge"), probe_of()), "precheck",
                         "no RAM address for method A")
        # method A: what arrived is not what was sent
        sim = Board(damage=True, env={"loadaddr": "0x40200000"})
        async with console(sim) as con:
            plan = make_plan({"a": "1"}, "merge", dict(sim.env), probe_of(),
                             parse_profile({})[0]["options"])
            assert plan.method == "A", plan.to_dict()
            await failed(con.write_a(plan, probe_of()), "transfer",
                         "nothing was imported")
            assert "a" not in sim.env
        # method C: the script arrives damaged; fw_setenv fails
        plan = make_plan({"a": "1"}, "merge", {}, Probe(mode="linux", fw_tools=True),
                         parse_profile({})[0]["options"])
        for over, reason, why in (({"cksum": ("1 1 /tmp/x\r\n", 0)}, "transfer",
                                   "the script did not arrive whole"),
                                  ({"fw_setenv": ("fw_setenv: cannot write\r\n", 1)},
                                   "device", "fw_setenv failed")):
            sim = Board(linux=True, overrides=over)
            async with console(sim, state="shell", prompt="# ", mode="linux") as con:
                written = []
                await failed(con.write_c(plan, "j1", lambda: written.append(1)), reason, why)
                assert written == ([1] if reason == "device" else []), written
                assert sim.files == {}, sim.files   # (the script is removed anyway)
        # factory: a custom profile's template; a U-Boot with only env default -f
        custom = parse_custom({"factory": "env default -a"})
        sim = Board(env={"x": "1"})
        async with console(sim, {"type": "custom"}, custom=custom, mode="custom") as con:
            await con.factory(Plan(mode="factory"), probe_of(mode="custom"))
            assert "x" not in sim.env and "env default -a" in sim.commands_run
        sim = Board(env={"x": "1"}, env_default="-f")
        async with console(sim) as con:
            await con.factory(Plan(mode="factory"), probe_of(env_default="-f"))
            assert "x" not in sim.env and sim.commands_run[-1] == "env default -f"
        # saves: a custom profile without a save template; nowhere to save (simple parser)
        async with console(Board(), {"type": "custom"}, custom=parse_custom({"save": ""}),
                           mode="custom") as con:
            assert await con.save(probe_of()) == (
                False, "the mapping's bootloader settings have no save template", "ok")
        sim = Board(parser="simple",
                    saveenv_text="Saving Environment to nowhere... not possible\r\n")
        async with console(sim) as con:
            persistent, text, verdict = await con.save(probe_of(parser="simple"))
            assert (persistent, verdict) == (False, "ok") and "nowhere" in text, text
    run(main())
    print("writing: A without an address or with a bad CRC, C's script damaged and "
          "fw_setenv failing, factory (custom, -f), saves without a template or nowhere  OK")


def test_rollback():
    async def main():
        opts = parse_profile({})[0]["options"]
        # a custom profile: the set and delete templates; one without a delete template
        custom = parse_custom({"set": "setenv {name} {value}", "delete": "setenv {name}",
                               "quote": "single"})
        sim = Board(env={"a": "new", "extra": "1", "keep": "x"})
        async with console(sim, {"type": "custom"}, custom=custom, mode="custom") as con:
            left = await con.restore({"a": "old", "keep": "x", "gone": "g"},
                                     probe_of(mode="custom"), None, set(), [])
            assert left == [] and sim.env.get("a") == "old" and "extra" not in sim.env
            assert sim.env.get("gone") == "g", sim.env
        custom = parse_custom({"delete": "", "quote": "single"})
        sim = Board(env={"a": "1", "extra": "1"})
        async with console(sim, {"type": "custom"}, custom=custom, mode="custom") as con:
            left = await con.restore({"a": "1"}, probe_of(mode="custom"), None, set(), [])
            assert left == ["extra"] and sim.env["extra"] == "1", (left, sim.env)
        # U-Boot: a value no setenv line carries goes by an import (method A); what can't
        # be put back (multi-line, undeletable, an unsafe name, a delete without proof)
        sim = Board(env={"a": "x", "loadaddr": "0x40200000", "baudrate": "9600",
                         "multi": "m2", "-odd": "1", "new": "1"})
        backup = {"a": "it's", "loadaddr": "0x40200000", "baudrate": "115200",
                  "multi": "m1", "-odd": "2"}
        async with console(sim) as con:
            plan = make_plan({"a": "x"}, "merge", backup, probe_of(), opts)
            assert plan.ram_addr is not None, plan.to_dict()
            left = await con.restore(backup, probe_of(), plan, {"multi"}, ["filesize"],
                                     complete=False)
            assert sim.env["a"] == "it's", sim.env   # (imported)
            assert left == ["-odd", "multi", "new"], left
            assert any("rollback: " in n for n in notes(con)), notes(con)
        # the import fails (what arrived is damaged): its names are left
        sim = Board(damage=True, env={"a": "x", "loadaddr": "0x40200000"})
        async with console(sim) as con:
            backup = {"a": "it's", "loadaddr": "0x40200000"}
            plan = make_plan({"a": "x"}, "merge", backup, probe_of(), opts)
            left = await con.restore(backup, probe_of(), plan, set(), ["filesize"])
            assert left == ["a"] and sim.env["a"] == "x", (left, sim.env)
        # without a RAM address such a value can't be put back
        sim = Board(env={"a": "x"})
        async with console(sim) as con:
            left = await con.restore({"a": "it's"}, probe_of(), None, set(), [])
            assert left == ["a"], left
    run(main())
    print("rollback: custom templates (and none to delete), values by import, an import "
          "that fails, what can't be put back  OK")


def main():
    test_commands()
    test_prompts()
    test_resets()
    test_reading()
    test_writing()
    test_rollback()
    print("\nPASS: the bootloader jobs' console driver")


if __name__ == "__main__":
    main()
