"""The console driver of the bootloader environment's jobs (ser2netweb/bootenv/device.py),
continued from test_bootenv_console.py: the cases of the 3.13 review, on the U-Boot simulator
wired straight to an engine Session (in-process on any OS).

  * a printenv that lost characters on the way is read again, and refused when it lost some
    twice (U-Boot's "Environment size" line says how long the list is);
  * `help` with thousands of blank lines is read at once;
  * Linux shells that send the terminal escape sequences around their prompts (bash's
    bracketed paste, busybox's question for the cursor, colours): the prompt named or learnt,
    a read, a missing fw_printenv, method C;
  * reading in Linux: the variables' own text never decides whether fw_printenv failed or
    shows a default environment, and the echo of a line the shell wraps is no variable;
  * a login prompt nobody has seen (it takes the blank line as a user name), a login that
    takes its time, a login and a shell behind another prompt than the one named, "> " as
    another bootloader's prompt;
  * method C cut off: the here-document left, the script removed, fw_setenv never
    interrupted; name=value lines for a tool whose help asks for them (libubootenv);
  * a webhook that answers after the board's countdown; a reset command that restarts
    nothing.

Run: python3 tests/bootenv/test_bootenv_console2.py
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests.bootenv.test_bootenv_console import Board, console, failed, notes, run

from ser2netweb.bootenv import device
from ser2netweb.bootenv.plan import Probe, make_plan
from ser2netweb.bootenv.profile import parse_custom, parse_profile
from ser2netweb.sequences.engine import Session

ENV = {"bootdelay": "2", "console": "ttyS0,115200", "fdtfile": "board.dtb", "path": "a\\b"}
OPTS = parse_profile({})[0]["options"]
LINUX = Probe(mode="linux", fw_tools=True)


class Lossy(Board):
    """`lose`: how many printenv answers lose the line end and name before "fdtfile"'s
    value (or, `one`, a single character of a value)."""
    lose = 0
    one = False

    def _run(self, argv):
        if argv[0] != "printenv" or not self.lose:
            super()._run(argv)
            return
        self.lose -= 1
        real, buf = self.out, bytearray()
        self.out = buf.extend
        super()._run(argv)
        self.out = real
        gone = b"d.dtb" if self.one else b"\r\nfdtfile="
        at = bytes(buf).index(gone)
        self.say(bytes(buf[:at] + buf[at + (1 if self.one else len(gone)):]))


class Terminal(Board):
    """A Linux shell that asks the terminal things: `before` / `after` each prompt."""

    def __init__(self, before="\x1b[?2004h", after="", ps0="", **kw):
        super().__init__(linux=True, **kw)
        self.before, self.after, self.ps0 = before, after, ps0

    def say(self, text):
        if text in ("# ", "> ") and self.state in ("shell", "heredoc"):
            text = self.before + text + self.after
        super().say(text)

    def _shell(self, line):
        if "2004h" in self.before:
            super().say("\x1b[?2004l\r")
        if self.ps0 and line.strip() and "<<" not in line:   # (bash: before the output)
            super().say(self.ps0)
        super()._shell(line)


class Wrapping(Board):
    """A shell with a prompt of `width` characters whose line editor breaks the echo of what
    is typed at 80 columns (busybox ash)."""

    def __init__(self, width, **kw):
        super().__init__(linux=True, **kw)
        self.shown = "b" * (width - 2) + "# "

    def say(self, text):
        super().say(self.shown if text == "# " and self.state == "shell" else text)

    def _edit(self, c):
        super()._edit(c)
        if c.isprintable() and (len(self.shown) + len(self.line)) % 80 == 0:
            super().say("\r\n")


class Getty(Board):
    """A login as agetty / busybox getty and login(1) do it: any user name is asked for a
    password, a wrong one costs `penalty` seconds; the password prompt and the shell come
    after `ask` / `shell` seconds."""

    def __init__(self, penalty=2.0, ask=0.0, shell=0.0, **kw):
        super().__init__(linux=True, **kw)
        self.penalty, self.ask, self.shell_after = penalty, ask, shell
        self.user = ""

    def _later(self, seconds, state, text):
        def show():
            self.state = state
            self.say(text)
        self.state = "waiting"   # (what is typed meanwhile is lost)
        asyncio.get_running_loop().call_later(seconds, show)

    def _line(self, line):
        if self.state == "login":
            if line == "":
                self.say("board login: ")
                return
            self.user = line
            self._later(self.ask, "password", "Password: ")
        elif self.state == "password":
            if (self.user, line) == self.login_pw:
                self._later(self.shell_after, "shell", "# ")
            else:
                self._later(self.penalty, "login", "Login incorrect\r\nboard login: ")
        else:
            super()._line(line)


# ------------------------------------------------------------------ U-Boot's answers
def test_lost_characters():
    async def lost(times, one):
        sim = Lossy(env=ENV)
        sim.lose, sim.one = times, one
        async with console(sim) as con:
            if times > 1:
                await failed(con.read_env(), "device", "characters were lost on the way")
            else:
                env = await con.read_env()
                assert env.vars == ENV, env.vars
                assert env.size[0] == sim._printed(ENV), env.size
                assert any("read once more" in n for n in notes(con)) is bool(times), notes(con)

    async def old():
        # (before the hash table: no -a, the NUL not counted)
        sim = Board(env=ENV, printenv_a=False)
        real = sim._printed
        sim._printed = lambda env: real(env) - 1
        async with console(sim) as con:
            assert (await con.read_env()).vars == ENV

    async def undecodable():
        # (a Latin-1 byte: how many bytes a replaced one was is not known)
        sim = Board(env={"owner": "caf\udce9", "x": "1"})
        sim.say = lambda text: sim.out(text.encode("utf-8", "surrogateescape")
                                       if isinstance(text, str) else text)
        sim._printed = lambda env: 1 + len(b"owner=caf\xe9\nx=1\n")
        async with console(sim) as con:
            env = await con.read_env()
            assert env.vars["owner"] == "caf\ufffd" and env.unsafe == {"owner"}, env

    async def main():
        await asyncio.gather(lost(0, False), lost(1, False), lost(1, True), lost(2, True),
                             old(), undecodable())
    run(main())
    print("printenv: lost characters read again, refused when lost twice; older counts, "
          "undecodable bytes  OK")


def test_help_blank_lines():
    async def main():
        text = "env - the env command\r\nsaveenv   - save it\r\n" + "\r" * 20000 + "!"
        t0 = time.process_time()
        assert device._HELP_LINE.findall(device._norm(text)) == ["env", "saveenv"]
        took = time.process_time() - t0
        assert took < 3, took
        sim = Board()
        async with console(sim) as con:
            assert set((await con.probe()).commands) == set(sim.commands)
    run(main())
    print("help: many blank lines take no time  OK")


# ------------------------------------------------------------------ Linux shells
def test_shell_escapes():
    want = {"bootdelay": "5", "bootargs": "console=ttyS0 root=/dev/mmcblk0p2"}

    async def one(before, after, named="", ps0=""):
        sim = Terminal(before, after, ps0, env=ENV)
        prof = {"options": {"linux": {"shell_prompt": named}}}
        async with console(sim, prof, state="shell", prompt=None) as con:
            con.prompt = named
            assert await con.find_prompt() == "# ", (before, notes(con))
            assert await con.classify() == "linux"
            assert (await con.probe()).fw_tools
            env = await con.read_env()
            assert env.vars == ENV and not env.notes, (env.vars, env.notes)
            plan = make_plan(want, "merge", env.vars, LINUX, OPTS)
            await con.write_c(plan, "j", lambda: None)
            assert {k: sim.stored.get(k) for k in want} == want, sim.stored
            assert sim.files == {} and sim.state == "shell", (sim.files, sim.state)
            # a tool that is not there: said, never 0 variables
            con.o["linux"]["fw_printenv"] = "fw_printenvx"
            await failed(con.read_env(), "device", "fw_printenv failed: -sh: fw_printenvx: "
                                                   "not found")

    async def main():
        await asyncio.gather(one("\x1b[?2004h", ""), one("\x1b[?2004h", "", "# "),
                             one("", "\x1b[6n"), one("\x1b[1;32m", "\x1b[0m"),
                             one("\x1b]0;root@board\x07", ""),
                             one("", "", "", "\x01\x1b[0m\x02"),
                             one("\x1b]3008;end=1;exit=success\x1b\\", "", "",
                                 "\x1b]3008;start=1;type=command;cwd=/\x1b\\"))
    run(main())
    print("shells: bracketed paste, the cursor asked for, colours, a title; no tool  OK")


def test_linux_read():
    async def read(env, **kw):
        async with console(Board(linux=True, env=env, **kw), state="shell", prompt="# ",
                           mode="linux") as con:
            return await con.read_env()

    async def main():
        env = {"altbootcmd": "echo Boot error, recovery; run recovery",
               "check": "echo Bad CRC, using default environment"}
        got = await read(env)
        assert got.vars == env and not got.default_shown and not got.notes, got
        # the tool's own warning, before the variables
        got = await read(env, bad_crc=True, tool_defaults={"a": "1"})
        assert got.vars == {"a": "1"} and got.default_shown, got
        said = "Cannot read environment, using default\r\na=1\r\n"
        got = await read({}, overrides={"fw_printenv": (said, 0)})
        assert got.vars == {"a": "1"} and got.default_shown, got
        # a failure's return code; nothing printed at all
        await failed(read({}, overrides={"fw_printenv": ("a=1\r\nread failed\r\n", 1)}),
                     "device", "fw_printenv failed: a=1")
        await failed(read({}), "device", "fw_printenv failed: it printed no variables")
        # another bootloader's board at a login prompt: no variables, and why
        async with console(Getty(), {"type": "custom"}, custom=parse_custom({}),
                           state="login", prompt=None) as con:
            await failed(con.reach("any"), "login", "the board is at a login prompt")
    run(main())
    print("reading in Linux: values that say error or Bad CRC, the tools' warnings, return "
          "codes, no variables  OK")


def test_wrapped_echo():
    """Wherever the echo of the read's line breaks, nothing of it is taken for a variable,
    and the tool's warning is still found before the first one."""
    async def read(width, **kw):
        sim = Wrapping(width, **kw)
        async with console(sim, state="shell", prompt=sim.shown, mode="linux") as con:
            return await con.read_env()

    async def main():
        widths = range(20, 81)
        for width, got in zip(widths, await asyncio.gather(*(
                read(w, env=ENV) for w in widths)), strict=True):
            assert got.vars == ENV and not got.default_shown and not got.notes, (width, got)
        for width, got in zip(widths, await asyncio.gather(*(
                read(w, env={}, bad_crc=True, tool_defaults={"a": "1"}) for w in widths)),
                strict=True):
            assert got.vars == {"a": "1"} and got.default_shown, (width, got)
    run(main())
    print("reading in Linux: the typed line's echo wrapped at any place  OK")


# ------------------------------------------------------------------ prompts
def test_logins():
    prof = {"options": {"timeout_s": 5}, "credentials": {"login_password": "secret"}}

    async def unseen(**kw):
        # a login prompt printed before the job came
        sim = Getty(**kw)
        async with console(sim, prof, state="login", prompt=None) as con:
            assert await con.reach("any") == "login", notes(con)
            await con.login()
            assert con.mode == "linux" and con.logged_in and sim.state == "shell"
            await con.logout()
            assert sim.state == "login"

    async def named():
        # the bootloader's prompt is named, the board runs Linux: still found
        opts = {**prof, "options": {"timeout_s": 5, "prompt": "=> "}}
        async with console(Getty(), opts, state="login", prompt=None) as con:
            con.prompt = "=> "
            assert await con.reach("any") == "login", notes(con)
        sim = Board(linux=True)
        async with console(sim, opts, state="shell", prompt=None) as con:
            con.prompt = "=> "
            assert await con.reach("linux") == "linux" and con.prompt == "# "
        reset = {"options": {"prompt": "=> ", "reset": {"method": "dtr", "pulse_ms": 10}}}
        sim = Board(linux=True, bootdelay=1)
        async with console(sim, reset, state="shell", prompt=None) as con:
            con.prompt = "=> "
            assert await con.reach("uboot") == "uboot" and sim.boots == 1, notes(con)

    async def other_uboot():
        # U-Boot under another prompt than the one named: both are said
        async with console(Board(), {"options": {"prompt": "U-Boot> "}}, prompt=None) as con:
            con.prompt = "U-Boot> "
            e = await failed(con.reach("any"), "prompt", "“=> ”")
            assert "“U-Boot> ”" in e.detail, e.detail

    async def gt():
        # another bootloader whose prompt is "> " (hush's continuation otherwise)
        async with console(Board(prompt="> "), {"type": "custom"}, custom=parse_custom({}),
                           prompt=None) as con:
            assert await con.reach("any") == "custom" and con.prompt == "> ", notes(con)

    async def wrong():
        sim = Getty(penalty=1.0)
        bad = {**prof, "credentials": {"login_password": "no"}}
        async with console(sim, bad, state="login", prompt="board login: ",
                           mode="login") as con:
            await failed(con.login(), "login", "the Linux login did not give a shell")
            assert not con.logged_in   # (nothing is typed at the login prompt again)

    async def main():
        await asyncio.gather(unseen(), unseen(ask=1.5, shell=4.0), named(), other_uboot(),
                             gt(), wrong())
    run(main())
    print("logins: a prompt nobody saw, slow ones, a wrong password; prompts other than the "
          "one named  OK")


# ------------------------------------------------------------------ method C cut off
def test_method_c_cut_off():
    plan = make_plan({"wifi_psk": "hunter2 " * 40}, "merge", {}, LINUX, OPTS)

    async def deaf():
        # the shell's "> " never comes: Ctrl-C ends the here-document, the prompt is back
        sim = Board(linux=True)
        real = sim.say
        sim.say = lambda text: None if text == "> " else real(text)
        async with console(sim, state="shell", prompt="# ", mode="linux") as con:
            con.timeout = 0.5
            await failed(con.write_c(plan, "j", lambda: None), "timeout", "“> ”")
            assert sim.state == "shell" and sim.files == {} and not con.script, sim.state

    async def stopped(at):
        # stopped: this session sends nothing more; the job's end clears up on a fresh one
        sim = Board(linux=True)
        async with console(sim, state="shell", prompt="# ", mode="linux") as con:
            fw, line = sim._sh, sim._line

            def on_line(text):
                line(text)
                if at == "heredoc" and sim.state == "heredoc" and len(sim.heredoc[2]) == 2:
                    con.s.stop()

            def sh(cmd):
                if cmd.startswith(at) and "--help" not in cmd:
                    con.s.stop()
                return fw(cmd)
            sim._sh, sim._line = sh, on_line
            await failed(con.write_c(plan, "j", lambda: None), "stopped")
            first = con.s
            fresh = con.s = Session(first.link, first.inbox, options=first.options,
                                    transcript=first.transcript)
            fresh.start()
            await con.end_script()
            assert sim.state == "shell" and sim.files == {}, (at, sim.state, sim.files)
            interrupted = any(e["text"] == "Ctrl-C" for e in first.transcript.tail(500))
            assert interrupted is (at != "fw_setenv"), at   # (it may be writing the flash)
            assert ("wifi_psk" in sim.stored) is (at == "fw_setenv"), sim.stored
            await fresh.close()

    async def main():
        await asyncio.gather(deaf(), *(stopped(at) for at in ("heredoc", "cksum",
                                                              "fw_setenv")))
    run(main())
    print("method C cut off: no prompt, stopped in the here-document, at cksum and at "
          "fw_setenv  OK")


class LibTool(Board):
    """fw_setenv as libubootenv's: name=value lines, a line without "=" left out."""
    HELP = ("Usage: fw_setenv [OPTION]\r\n -s, --script <filename>\r\n\r\nScript Syntax:\r\n"
            " key=value\r\n lines starting with '#' are treated as comment\r\n"
            " lines without '=' are ignored\r\n")

    def _sh(self, cmd):
        argv = cmd.split()
        if argv[:2] == ["fw_setenv", "--help"]:
            self.rc = 0
            return self.HELP
        if argv[:2] == ["fw_setenv", "-s"]:
            self.rc = 0
            for ln in self.files[argv[2]].splitlines():
                name, eq, value = ln.partition("=")
                if eq and value:
                    self.stored[name] = value
                elif eq:
                    self.stored.pop(name, None)
            return ""
        return super()._sh(cmd)


def test_script_syntax():
    async def main():
        want = {"bootdelay": "5", "bootargs": "console=ttyS0 root=/dev/x", "fdtfile": ""}
        for tool in (LibTool, Board):
            sim = tool(linux=True, env=ENV)
            async with console(sim, state="shell", prompt="# ", mode="linux") as con:
                plan = make_plan(want, "merge", ENV, LINUX, OPTS)
                await con.write_c(plan, "j", lambda: None)
            assert sim.stored == {"bootdelay": "5", "console": "ttyS0,115200",
                                  "path": "a\\b", "bootargs": want["bootargs"]}, sim.stored
    run(main())
    print("method C: the script in the syntax the board's fw_setenv reads  OK")


# ------------------------------------------------------------------ resets
def test_resets():
    hook = {"options": {"reset": {"method": "webhook"}, "autoboot": {"timeout_s": 5}},
            "credentials": {"webhook_url": "http://pdu.test/x"}}

    async def late(late=True, own_pattern=False):
        # the PDU switches at once and answers only when the board's countdown is over: it
        # was stopped (the prompt), or it ran out (Linux)
        sim = Board(bootdelay=40, linux=True)
        prof = hook
        if own_pattern:
            prof = {**hook, "options": {**hook["options"],
                                        "autoboot": {"regex": "stop autoboot", "timeout_s": 5}}}
        async with console(sim, prof) as con:
            async def switch(started):
                started()
                sim.power_on()
                while late and sim.state not in ("prompt", "login"):
                    await asyncio.sleep(0.05)
            con.webhook_reset = switch
            await con.reset_and_stop()
            assert sim.state == "prompt" and con.was_reset, sim.state
            assert await con.find_prompt() == "=> "

    async def answers_first():
        # ... and one that answers before the board starts
        sim = Board(bootdelay=40, linux=True)
        async with console(sim, hook) as con:
            async def switch(started):
                started()
                asyncio.get_running_loop().call_later(0.5, sim.power_on)
            con.webhook_reset = switch
            await con.reset_and_stop()
            assert sim.state == "prompt", sim.state

    async def fails():
        sim = Board(linux=True)
        async with console(sim, hook) as con:
            async def switch(started):
                started()
                await asyncio.sleep(0.1)
                raise device.StepFailed("reset", "the reset webhook answered HTTP 500")
            con.webhook_reset = switch
            await failed(con.reset_and_stop(), "reset", "HTTP 500")

    async def cancelled():
        # the job is cancelled: the webhook's own clean-up runs before that goes on
        ended = []
        async with console(Board(linux=True), hook) as con:
            async def switch(started):
                try:
                    started()
                    await asyncio.sleep(30)
                finally:
                    ended.append(1)
            con.webhook_reset = switch
            task = asyncio.ensure_future(con.reset_and_stop())
            await asyncio.sleep(0.2)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert ended == [1] and task.cancelled()

    async def nothing_restarts():
        # `reset` at a Linux shell restarts nothing: the login this job made is known to be
        # open still
        prof = {"options": {"reset": {"method": "command"}, "autoboot": {"timeout_s": 1}},
                "credentials": {"login_password": "secret"}}
        sim = Getty()
        async with console(sim, prof, state="login", prompt=None) as con:
            await failed(con.reach("uboot"), "autoboot", "no autoboot text came")
            assert con.logged_in and con.unsure and not con.was_reset and sim.boots == 0
            await con.resync()
            await con.logout()
            assert sim.state == "login", sim.state

    async def main():
        await asyncio.gather(late(), late(False), late(own_pattern=True),
                             answers_first(), fails(), cancelled(), nothing_restarts())
    run(main())
    print("resets: a PDU that answers late, early, with an error; cancelled; a command that "
          "restarts nothing  OK")


def main():
    test_lost_characters()
    test_help_blank_lines()
    test_shell_escapes()
    test_linux_read()
    test_wrapped_echo()
    test_logins()
    test_method_c_cut_off()
    test_script_syntax()
    test_resets()
    print("\nPASS: the bootloader jobs on difficult consoles")


if __name__ == "__main__":
    main()
