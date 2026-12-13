"""The console driver of a bootloader environment job: everything said to the board, on an
engine Session (ser2netweb/sequences/engine.py) inside a job (jobs.start_custom).

    con = Console(session, options, credentials, values, encoding, custom=None, baud=115200)
    await con.reach(want="uboot", may_reset=True)   # the prompt: as it is, or after a reset
    probe = await con.probe()           # plan.Probe
    env = await con.read_env()          # envtext.EnvText
    await con.write_a(plan) / write_b(plan) / write_c(plan)
    await con.factory(plan)
    persistent, text = await con.save()
    await con.restore(backup, probe)    # the RAM environment back as it was (a rollback)
    await con.logout()                  # a Linux login this job made, ended

Reaching the prompt: first listen (a board that keeps printing — a flash write, a boot —
is left alone), then Ctrl-U (kill line: what someone left typed is dropped, by U-Boot's
line editors and a Linux tty alike, and nothing that runs is stopped) and a blank line
(an empty command). Never a bare Enter: U-Boot reads an empty line as "repeat the last
command" (run, sf, nand, env, md, tftpboot, ... are repeatable) — except at a login
prompt, where it is an empty user name — and no Ctrl-C at first contact (it would stop a
command that runs quietly). Ctrl-C is sent only where nothing can be running: at a hush
continuation prompt ("> ": an open quote someone left; it is never taken for the prompt),
and after this job's own line was cut off (resync: a stop, before the rollback types
anything). The last line the board printed is its prompt (learnt; the profile may name
it). A board that runs Linux when its bootloader is wanted is reset by the profile's way —
its reset command at the prompt, a DTR or RTS pulse (polarity and length), a webhook (a
power switch) — when the job may reset it (service.py decides); a board that does not
answer at all may be running a command (a flash write) and is reset only when the job was
asked to and nobody used the console for a while (silent_reset), else the job stops. After
a reset the autoboot text is caught and the stop key (or the keyed stop string, a secret)
is sent, and the boot text is looked at: "bad CRC, using default environment" means the
stored environment was not loaded (default_env_seen). The prompt is then waited for at the
start of a line, with the board quiet after it.

U-Boot prints its whole environment (printenv -a where its help lists -a: variables whose
name starts with "." too) escaped as `env export -t` does — a backslash as \\\\, a line
break as a backslash and a line break — and ends it with "Environment size"; both are read
so (a printenv without that line was cut short: nothing is decided on it). fw_printenv
prints values as they are.

saveenv: on hush it is sent as `saveenv && echo s2n-saved-<nonce>`, and it counts as stored
only when the nonce line comes (do_env_save returns failure for every failed save); on the
simple parser its answer is read (saveenv_answer), and one that is neither a known success
nor a known failure means the stored environment is unknown.

Nothing a user typed reaches a command line unchecked: variable names are strict
(envtext.safe_name) and quoted, values are escaped for the parser (escape.py) and never
hold a control character, U-Boot's setenv lines are always echo-checked, a value is never
named in a command (a single variable is read from the whole printenv), and method C
sends its script base64-encoded, so no value byte reaches the shell's line editor.

A command's output is what came between its echo and the next prompt, collected as it
comes (a 128 KB environment is longer than the session's inbox keeps; at most CAPTURE_MAX
characters). U-Boot's error texts (ERRORS) fail the step. saveenv's answer is read with
what U-Boot's sources print for each storage and version (saveenv_answer). Every step
writes what it does to the transcript; the keyed stop string and the Linux password are
shown there as ****** (the traffic history records the bytes as sent).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import re
import secrets
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from ..sequences import xmodem
from ..sequences.engine import Regex, Session, StepFailed, regex_failed
from ..sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable
from . import envtext
from .envtext import EnvText
from .escape import Unescapable, custom_value, setenv_line
from .plan import UNDELETABLE, Plan, Probe
from .profile import AUTOBOOT_DEFAULT, BOARD_TMP, webhook_body, webhook_url

# U-Boot's answers that mean a command did not do what it was asked
ERRORS = re.compile(r"## Error|## Can't|Can't overwrite|Can't delete|Unknown command|"
                    r"\*\* Too many args|syntax error|himport_r: can't insert|"
                    r"Environment import failed|Usage:\s*\n", re.I)
# saveenv's answers, from U-Boot's sources (v2016.01 common/env_*.c and cmd_nvedit.c;
# v2018.03 to v2025.01 env/*.c, env/env.c; cmd/flash.c, drivers/mtd/nand/raw/nand_util.c):
#   2018.03 and later: env_save prints "Saving Environment to <medium>... " and, after the
#     medium's own lines, "OK", "Failed (<n>)", "not possible" or "not initialized";
#   before 2018.03: "Saving Environment to <medium>..." and only the medium's lines:
#     NOR flash   "Erasing Flash... done / Erased 1 sectors / Writing to Flash... done /
#                 Protected 1 sectors" (flash_sect_protect's last), errors flash_perror's;
#     SPI flash   "Erasing SPI flash...Writing to SPI flash...done" and, redundant,
#                 "Valid environment: 2";
#     NAND        "Erasing NAND... / Writing to NAND... OK" or "FAILED!"; a bad block in
#                 the range prints "Skipping bad block at 0x..." (not an error); redundant:
#                 a failed copy, then the other "OK" and "redundancy is lost";
#     MMC         "Writing to MMC(0)... done" or "failed"; UBI, FAT, ext4 "done" or
#                 "** Unable to ... **";
#     EEPROM, NVRAM, DataFlash  nothing after "Saving Environment to ...".
#     MMC (2016)  "!No MMC card found"; FAT (2016) disk/part.c's "** Bad device mmc 0 **",
#                 "** No partition table - mmc 0 **", "** Invalid partition 1 **";
#     2018.03-2019.x: a medium without save (or not initialized) prints nothing at all;
#     SPI flash   a probe that fails inside saveenv sets the default environment first:
#                 "*** Warning - spi_flash_probe() failed, using default environment".
_SAVE_NOWHERE = re.compile(r"(?i)nowhere|not possible|not saveable|not initialized|"
                           r"can not support")
_SAVE_FAILED = re.compile(r"(?i)Failed \(-?\d+\)|FAILED!|\bfail(?:ed|ure)?\b|## Error|"
                          r"\berrors?\b|\btime ?out\b|timed out|Unable to|Cannot find|"
                          r"can't write|not erased|Programming Error|Aborted|"
                          r"Outside available Flash|not on sector boundary|"
                          r"Unknown (?:Vendor|Type) of Flash|No MMC card found|"
                          r"\*\* Bad device|Bad device specification|Invalid partition|"
                          r"No partition table")
_SAVE_DEFAULTS = re.compile(r"(?i)using default environment")
_SAVE_DONE = re.compile(r"(?i)\b(?:OK|done)\.?$")
# (before 2018.03: the last line of a NOR flash's or a redundant SPI flash's save, or a
# medium that prints nothing at all)
# (an answer with nothing after "Saving Environment to ..." — a 2016 EEPROM, NVRAM or
# DataFlash prints nothing on failure either — proves nothing: "unknown" without the nonce)
_SAVE_QUIET = re.compile(r"(?i)^(?:(?:Un-)?Protected \d+ sectors?|Valid environment: \d+)$")
_SAVE_NOISE = re.compile(r"(?i)^(?:Skipping bad block|Erasing at 0x)")
_VERSION = re.compile(r"U-Boot(?: SPL)?\s+(\d{4})\.(\d{2})[^\r\n]*")
_HELP_LINE = re.compile(r"(?m)^\s*([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*-\s")
_CRC = re.compile(r"==>\s*([0-9a-fA-F]{8})")
_LOGIN = re.compile(r"(?i)login:\s*$")
_PASSWORD = re.compile(r"(?i)password:\s*$")
_CKSUM = re.compile(r"(?m)^(\d+)\s+(\d+)")
_RC = re.compile(r"s2n-rc=(\d+)")
_DEFAULT_ENV = re.compile(r"(?i)bad CRC|using default environment")
_AUTOBOOT = re.compile(AUTOBOOT_DEFAULT)
STOP_BYTES = {"space": b" ", "enter": b"\r", "ctrl-c": b"\x03"}
KILL_LINE = b"\x15"       # Ctrl-U
PS2 = "> "                # hush's continuation prompt
QUIET_S = 0.4
LISTEN_S = 0.6            # before the first key: the board must be quiet this long ...
BUSY_S = 4.0              # ... within this long, else it is busy (printing) and left alone
SETTLE_S = 0.03           # after a prompt: no more output this long
PROMPT_TRIES = 3
WEBHOOK_TIMEOUT_S = 10.0
SAVE_TIMEOUT_S = 60.0
CAPTURE_MAX = 2 * envtext.TEXT_MAX_BYTES   # characters one command's output may have
B64_LINE = 76


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def saveenv_answer(out: str, has_saveenv: bool = True) -> tuple[str, str]:
    """What saveenv's answer says (the table above): ("ok" | "nowhere" | "failed" |
    "defaults" | "unknown", a note). "defaults": U-Boot replaced its RAM environment with
    its default one (a failed probe inside saveenv): never save after it. Failed only on
    an explicit failure ("Unknown command" too when the board's help listed saveenv: a
    mangled line); "unknown": no failure and no known success either (an empty answer
    too) — the stored environment is unknown."""
    if _SAVE_DEFAULTS.search(out):
        return "defaults", "U-Boot replaced its RAM environment with its default one"
    if re.search(r"(?i)unknown command", out):
        return ("failed" if has_saveenv else "nowhere"), ""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", out) if ln.strip()]
    note = ""
    if any("redundancy is lost" in ln for ln in lines):
        # (a redundant NAND: one copy failed, the other was written)
        note = ("one copy could not be written: the environment is stored in the other "
                "copy only (redundancy is lost)")
        lines = [ln for ln in lines if "redundancy is lost" not in ln
                 and not ln.endswith("FAILED!")]
    lines = [ln for ln in lines if not _SAVE_NOISE.match(ln)]
    if not lines:
        return "unknown", note
    last = lines[-1]
    if _SAVE_NOWHERE.search(last) or any(_SAVE_NOWHERE.search(ln) for ln in lines[:2]):
        return "nowhere", note
    if any(_SAVE_FAILED.search(ln) for ln in lines):
        return "failed", note
    if _SAVE_DONE.search(last) or _SAVE_QUIET.match(last):
        return "ok", note
    return "unknown", note


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A webhook's redirect is not followed (its header line, a secret, would go along)."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Console:
    """A bootloader's (or Linux shell's) prompt on a Session (module docstring)."""

    def __init__(self, session: Session, options: dict[str, Any], credentials: dict[str, str],
                 values: dict[str, str], encoding: str = "utf-8",
                 custom: Optional[dict[str, Any]] = None,
                 note: Optional[Callable[[str], None]] = None, baud: int = 115200,
                 hook_values: Optional[dict[str, str]] = None) -> None:
        self.s = session
        self.o = options
        self.cred = credentials
        self.values = values
        # (the reset webhook's parameters: an admin's values, never an operator's —
        # service.py picks them)
        self.hook_values = dict(hook_values or {})
        self.print_all: Optional[bool] = None   # printenv -a (help printenv lists -a)
        self.default_env_seen = False   # the last reset's boot: "using default environment"
        self.was_reset = False          # this job reset the board (its RAM is the stored one)
        self.ram_replaced = False       # saveenv's answer: U-Boot set its default environment
        self.save_mark = -1             # inbox position before the saveenv line, once sent
        self.save_line = -1             # the same, from its first character on
        self.save_nonce = ""
        self.encoding = encoding
        self.custom = custom
        self.baud = max(int(baud or 115200), 50)
        self.timeout = float(options.get("timeout_s") or 10)
        self.prompt = options.get("prompt") or (custom or {}).get("prompt", "") or ""
        self.mode = "custom" if custom is not None else ""
        self.eol = b"\r"
        self.logged_in = False
        self._cap: Optional[list[str]] = None
        self._capped = 0
        prev = session.inbox.on_text

        def hook(text: str) -> None:
            if prev is not None:
                prev(text)
            if self._cap is not None:
                self._capped += len(text)
                if self._capped <= CAPTURE_MAX:
                    self._cap.append(text)
        session.inbox.on_text = hook
        self.note = note or (lambda text: self.s.transcript.add("note", text))

    def read_timeout(self, size: int = 128 * 1024) -> float:
        """How long printenv of `size` bytes may take at the port's baud rate (twice the
        time on the wire, at least 60 s)."""
        return max(60.0, 2 * size * 10 / self.baud + 30)

    # ---------------- low level
    def at_prompt(self, text: str, prompt: Optional[str] = None) -> bool:
        """Does `text` end with the prompt at the start of a line?"""
        prompt = prompt or self.prompt
        return bool(prompt) and text.endswith(prompt) and \
            text[-len(prompt) - 1:-len(prompt)] in ("", "\n", "\r")

    async def wait_prompt(self, timeout: float, prompt: Optional[str] = None) -> None:
        """Wait until the board's output ends with the prompt (or `prompt`) at the start
        of a line, after the session's wait mark, and nothing more comes for SETTLE_S (a
        value that holds the prompt's text is not taken for it); a fixed text looked for
        here, no regular expression. The wait mark moves to the end."""
        prompt = prompt or self.prompt
        inbox = self.s.inbox
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        ev = inbox.subscribe()
        try:
            while True:
                self.s.check()
                if self._cap is not None and self._capped > CAPTURE_MAX:
                    raise StepFailed("device", f"the board printed more than {CAPTURE_MAX} "
                                               "characters for one command")
                ev.clear()
                if self.at_prompt(inbox.text, prompt) and \
                        inbox.end - len(prompt) >= self.s.wait_mark:
                    seen = inbox.end
                    with contextlib.suppress(asyncio.TimeoutError):
                        await self.s.race(ev.wait(), timeout=SETTLE_S)
                    if inbox.end == seen:
                        self.s.wait_mark = inbox.end
                        return
                    continue
                left = end - loop.time()
                if left <= 0:
                    raise StepFailed("timeout", f"the prompt “{prompt}” did not come within "
                                                f"{timeout:g} s")
                with contextlib.suppress(asyncio.TimeoutError):
                    await self.s.race(ev.wait(), timeout=left)
        finally:
            inbox.unsubscribe(ev)

    async def quiet(self, seconds: float = QUIET_S, limit: float = 3.0,
                    start: Optional[int] = None) -> str:
        """What the board prints until it is quiet for `seconds` (at most `limit`), from
        `start` (an inbox position taken before a send; default: now)."""
        inbox = self.s.inbox
        start = inbox.end if start is None else start
        loop = asyncio.get_running_loop()
        end = loop.time() + limit
        ev = inbox.subscribe()
        try:
            while True:
                self.s.check()
                ev.clear()
                before = inbox.end
                left = min(seconds, end - loop.time())
                if left <= 0:
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await self.s.race(ev.wait(), timeout=left)
                if inbox.end == before:
                    break
        finally:
            inbox.unsubscribe(ev)
        return inbox.since(start)

    async def cmd(self, line: str, timeout: Optional[float] = None, *, echo: Optional[bool] = None,
                  errors: bool = True, secret: bool = False,
                  sent: Optional[Callable[[], None]] = None) -> str:
        """Send a command line and wait for the prompt; its output (the echo and the
        prompt left out). U-Boot's error texts fail it (StepFailed "device"). `sent()` is
        called once the line's end went out (the board runs it from then on)."""
        self._cap, self._capped = [], 0
        try:
            if echo is None:   # (a shell's line editor wraps a long line's echo)
                echo = self.mode != "linux" and bool(self.o.get("echo", True))
            await self.s.send_line(line, self.eol, encoding=self.encoding, secret=secret,
                                   echo=echo)
            if sent is not None:
                sent()
            await self.wait_prompt(timeout or self.timeout)
            text = "".join(self._cap)
        finally:
            self._cap = None
        text = _norm(text)
        body = text.split("\n", 1)[1] if "\n" in text else ""
        if body.endswith(self.prompt):
            body = body[:-len(self.prompt)]
        body = body.rstrip("\n")
        if errors:
            self._check(line, body)
        return body

    def _check(self, line: str, out: str) -> None:
        texts = (self.custom or {}).get("errors") or []
        hit = next((t for t in texts if t in out), None)
        if hit is None and self.mode in ("uboot", "custom") and self.custom is None:
            m = ERRORS.search(out)
            hit = m.group(0).strip() if m else None
        if hit:
            shown = line if len(line) <= 120 else line[:117] + "..."
            raise StepFailed("device", f"“{shown}”: the board answered “{out.strip()[:300]}”")

    # ---------------- the prompt
    async def listen(self) -> None:
        """Before the first key: the board must be quiet (a flash write, a boot, an upgrade
        in progress is not interrupted). StepFailed("busy") when it keeps printing."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            mark = self.s.inbox.end
            await self.quiet(LISTEN_S, LISTEN_S + 0.1)
            if self.s.inbox.end == mark:
                return
            if loop.time() - start > BUSY_S:
                raise StepFailed("board_busy", "the board keeps printing (a boot, a flash write, "
                                         "an upgrade?): nothing was sent to it; try again "
                                         "when it is quiet")

    async def find_prompt(self, tries: int = PROMPT_TRIES) -> str:
        """The prompt, learnt from the last line the board prints after Ctrl-U and a
        blank line (_poke; module docstring), or the profile's, waited for; "" when none
        comes."""
        for _attempt in range(tries):
            got = await self._poke()
            if self._continuation(got):
                # (hush waits for the rest of a line someone left with an open quote:
                # nothing runs there, and Ctrl-C drops it without running it)
                self.note("a continuation prompt (an open quote?): Ctrl-C leaves it")
                await self.s.send(b"\x03", "Ctrl-C")
                await self.quiet(0.3, 2.0)
                continue
            if self.prompt:
                if self.at_prompt(got):
                    return self.prompt
                continue
            last = got.rsplit("\n", 1)[-1] if "\n" in got else ""
            if last.strip() and len(last) <= 64 and "autoboot" not in last.lower():
                again = await self._poke()
                if again.endswith("\n" + last):
                    self.prompt = last
                    return last
        return ""

    def _continuation(self, got: str) -> bool:
        """Does the answer end at a continuation prompt ("> ", hush's PS2), not at the
        prompt? (A profile whose prompt is "> " has none.)"""
        if (self.o.get("prompt") or (self.custom or {}).get("prompt") or "") == PS2:
            return False
        last = got.rsplit("\n", 1)[-1] if "\n" in got else got
        return last == PS2 and self.prompt != PS2

    async def resync(self) -> None:
        """Back to a clean prompt after this job's own line was cut off (a stop, a failure
        in the middle of a line): what the cut line still prints is waited out, Ctrl-C
        drops the half line or a continuation (nothing runs: the job was typing it), and
        the prompt is checked."""
        await self.quiet(QUIET_S, 5.0)
        await self.s.send(b"\x03", "Ctrl-C")
        await self.quiet(0.3, 2.0)
        if not await self.find_prompt():
            raise StepFailed("prompt", "no prompt after Ctrl-C")

    async def save_entered(self) -> bool:
        """After a stop while the saveenv line was sent: did its end reach the board (its
        echo ends in a line break, or more came) — saveenv runs — or was it cut off while
        typed (nothing runs; the caller clears the half line)?"""
        if self.save_mark >= 0:
            return True
        if self.save_line < 0:
            return False
        seen = _norm(await self.quiet(QUIET_S, 2.0, self.save_line))
        return "\n" in seen

    async def _poke(self) -> str:
        """Ctrl-U (kill line), then a blank line: U-Boot runs an empty command (which also
        becomes what a later empty line repeats), a shell ignores it; at a login prompt a
        bare Enter (an empty user name). What the board printed after it."""
        tail = _norm(self.s.inbox.text[-200:]).rsplit("\n", 1)[-1]
        login = bool(_LOGIN.search(tail) or _PASSWORD.search(tail))
        mark = self.s.inbox.end
        await self.s.send(KILL_LINE, "Ctrl-U")
        await self.s.send_line("" if login else " ", self.eol)
        return _norm(await self.quiet(QUIET_S, 3.0, mark))

    async def classify(self) -> str:
        """What answers at the prompt: uboot, linux (a shell), login, custom."""
        if self.custom is not None:
            self.mode = "custom"
            return self.mode
        if _LOGIN.search(self.prompt) or _PASSWORD.search(self.prompt):
            self.mode = "login"
            return self.mode
        self.mode = "uboot"
        out = await self.cmd("version", errors=False)
        if "U-Boot" in out:
            return self.mode
        self.mode = "linux" if re.search(r"not found|No such|-sh:|bash:|ash:", out) else "uboot"
        return self.mode

    def can_reset(self) -> bool:
        return (self.o.get("reset") or {}).get("method", "none") != "none"

    async def reach(self, want: str = "uboot", may_reset: bool = True,
                    silent_reset: bool = False, silent_why: str = "") -> str:
        """The prompt (module docstring): `want` uboot (the bootloader: a board in Linux
        is reset into it, when the profile can and `may_reset`), any (whatever answers),
        linux. A board that does not answer is reset only when `silent_reset` (the job was
        asked to and nobody used the console for a while: service.py), else StepFailed
        "no_answer" (`silent_why`: why not). Returns what answers (Console.mode)."""
        self.note("looking for the prompt")
        await self.listen()
        prompt = await self.find_prompt()
        if prompt:
            mode = await self.classify()
            self.note(f"prompt “{prompt}” ({mode})")
            if want != "uboot" or mode in ("uboot", "custom"):
                return mode
            if not self.can_reset() or not may_reset:   # (another prompt answered)
                return self.mode
        else:
            # no answer: the board may run someone's command (a flash write polls for
            # Ctrl-C only and drops every other key): never reset it on a guess
            if not self.can_reset() or not silent_reset:
                why = silent_why if self.can_reset() else (
                    "the profile has no reset, so a board that does not answer can't be "
                    "brought to its bootloader")
                raise StepFailed("no_answer", "the board does not answer (Ctrl-U and a blank "
                                              "line got no prompt): it may be booting or "
                                              "running a command — a flash write, for "
                                              "example — so nothing was reset"
                                 + (f"; {why}" if why else ""))
            self.note("the board does not answer: resetting it, as this job was asked to "
                      "(nobody used its console for a while)")
        if (self.o.get("reset") or {}).get("method") == "command" and self.mode == "login":
            await self.login()   # (the reset command is typed at the shell)
        await self.reset_and_stop()
        self.prompt = self.o.get("prompt") or (self.custom or {}).get("prompt", "") or ""
        prompt = await self.find_prompt()
        if not prompt:
            raise StepFailed("prompt", "no prompt came after the reset and the autoboot stop")
        mode = await self.classify()
        self.note(f"prompt “{prompt}” ({mode})")
        return mode

    async def reset_and_stop(self) -> None:
        """Reset the board and stop its autoboot (the RAM environment is the stored one
        afterwards)."""
        await self.warm_up()
        start = self.s.inbox.end
        await self.reset_board()
        self.logged_in = False
        self.was_reset = True
        await self.stop_autoboot()
        # (the boot says whether U-Boot loaded its stored environment: "Loading Environment
        # from ... *** Warning - bad CRC, using default environment" when it did not)
        self.default_env_seen = bool(_DEFAULT_ENV.search(self.s.inbox.since(start)))
        if self.default_env_seen:
            self.note("U-Boot started with its default environment (bad CRC, or its "
                      "storage could not be read): its stored environment was not loaded")

    async def reset_board(self) -> None:
        """Reset the board the profile's way: its reset command, a DTR/RTS pulse or a
        webhook — never without one (the default "none": an admin sets it)."""
        r = self.o.get("reset") or {}
        how = r.get("method", "none")
        if how == "none":   # (no reset unless an admin set one in the profile)
            raise StepFailed("reset", "the profile has no reset: an admin sets one (the "
                                      "board's reset command, a DTR/RTS pulse or a webhook)")
        self.s.wait_mark = self.s.inbox.end   # (the autoboot text that comes after it)
        if how == "command":
            command = r.get("command") or "reset"
            self.note(f"reset: “{command}”")
            await self.s.send_line(command, self.eol, encoding=self.encoding)
        elif how in ("dtr", "rts"):
            setter = getattr(self.s.link, "set_lines", None)
            active = bool(r.get("active", True))
            pulse = float(r.get("pulse_ms") or 200) / 1000
            self.note(f"reset: {how.upper()} pulse of {pulse * 1000:g} ms (active "
                      f"{'high' if active else 'low'})")
            if setter is None or not setter(**{how: active}):
                raise StepFailed("reset", f"the serial port can't set {how.upper()} (not open, "
                                          "or the adapter has no such line)")
            try:
                await self.s.delay(pulse)
            finally:   # (never left held in reset, also when the job is stopped)
                setter(**{how: not active})
        elif how == "webhook":
            status = await self._webhook()
            self.note(f"reset: the webhook answered HTTP {status}")
        settle = float(r.get("settle_s") or 0)
        if settle:
            await self.s.delay(settle)

    async def _webhook(self) -> int:
        r = self.o.get("reset") or {}
        if not self.cred.get("webhook_url", ""):
            raise StepFailed("reset", "the profile's reset webhook has no URL")
        # (parameters: an admin's values only, URL-encoded in the URL's path and query —
        # never in its scheme or host, profile.parse_credentials — and JSON strings in a
        # JSON body, so the secret header goes to the admin's host only)
        try:
            url = webhook_url(self.cred.get("webhook_url", ""), self.hook_values)
            body = webhook_body(r.get("webhook_body") or "", self.hook_values).encode("utf-8")
        except (LookupError, ValueError) as e:
            raise StepFailed("reset", f"the reset webhook: {e}") from None
        method = r.get("webhook_method") or "POST"
        # (an admin's http(s) URL: profile.parse_credentials checks the scheme)
        req = urllib.request.Request(url, data=body if method != "GET" else None,  # noqa: S310
                                     method=method)
        req.add_header("User-Agent", "ser2netweb-bootenv")
        if body and method != "GET":
            req.add_header("Content-Type", "application/json" if body[:1] in (b"{", b"[")
                           else "text/plain")
        header = self.cred.get("webhook_header", "")
        if header:
            k, _, v = header.partition(":")
            req.add_unredirected_header(k.strip(), v.strip())
        opener = urllib.request.build_opener(_NoRedirect)

        def call() -> int:
            try:
                with opener.open(req, timeout=WEBHOOK_TIMEOUT_S) as resp:
                    return int(resp.status)
            except urllib.error.HTTPError as e:
                return int(e.code)
        try:
            status = await self.s.race(asyncio.to_thread(call), timeout=WEBHOOK_TIMEOUT_S + 2)
        except (OSError, ValueError, asyncio.TimeoutError) as e:
            raise StepFailed("reset", f"the reset webhook failed: {type(e).__name__}") from None
        if not 200 <= status < 300:
            raise StepFailed("reset", f"the reset webhook answered HTTP {status}"
                             + (" (a redirect is not followed)" if 300 <= status < 400 else ""))
        return status

    async def warm_up(self) -> None:
        """Start the regex worker before a reset when the profile has its own autoboot
        pattern: the board's countdown leaves no time for a process to start."""
        pattern = (self.o.get("autoboot") or {}).get("regex") or AUTOBOOT_DEFAULT
        if pattern != AUTOBOOT_DEFAULT:
            with contextlib.suppress(Exception):
                await self.s.race(self.s.regex.search(pattern, "", 0), timeout=20)

    async def wait_fixed(self, regex: re.Pattern[str], timeout: float) -> None:
        """Wait for one of this module's own expressions in what came after the wait mark
        (matched here: a fixed, simple expression); the wait mark moves past it."""
        inbox = self.s.inbox
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        ev = inbox.subscribe()
        try:
            while True:
                self.s.check()
                ev.clear()
                start = max(0, self.s.wait_mark - inbox.base)
                m = regex.search(inbox.text, start)
                if m is not None:
                    self.s.wait_mark = inbox.base + m.end()
                    return
                left = end - loop.time()
                if left <= 0:
                    raise StepFailed("timeout", f"“{regex.pattern}” did not come within "
                                                f"{timeout:g} s")
                with contextlib.suppress(asyncio.TimeoutError):
                    await self.s.race(ev.wait(), timeout=left)
        finally:
            inbox.unsubscribe(ev)

    async def stop_autoboot(self) -> None:
        """Wait for the autoboot text and stop it (the key, or the keyed stop string)."""
        a = self.o.get("autoboot") or {}
        pattern = a.get("regex") or AUTOBOOT_DEFAULT
        try:
            if pattern == AUTOBOOT_DEFAULT:   # (ours: matched here, at once)
                await self.wait_fixed(_AUTOBOOT, float(a.get("timeout_s") or 30))
            else:   # (an admin's: in the regex worker, warmed up before the reset)
                await self.s.wait(Regex(pattern), float(a.get("timeout_s") or 30))
        except StepFailed as e:
            if e.reason != "timeout":
                raise
            raise StepFailed("autoboot", "no autoboot text came after the reset (bootdelay 0, "
                                         "or another text: see the profile's autoboot "
                                         "pattern)") from None
        key = a.get("key") or "space"
        if key == "text":
            stop = self.cred.get("stop_string", "")
            if not stop:
                raise StepFailed("autoboot", "the profile stops autoboot with a text, but "
                                             "has none")
            await self.s.send(stop.encode(self.encoding), secret=True)
        else:
            for _ in range(3):
                await self.s.send(STOP_BYTES.get(key, b" "), f"key {key}")
                await self.s.delay(0.05)
        await self.quiet(QUIET_S, 2.0)

    # ---------------- Linux
    async def login(self) -> None:
        """At a login prompt: the profile's user and password, then the shell's prompt."""
        lx = self.o.get("linux") or {}
        user = lx.get("user") or "root"
        mark = self.s.inbox.end
        await self.s.send_line(user, self.eol, encoding=self.encoding)
        got = _norm(await self.quiet(0.8, 5.0, mark))
        self.logged_in = True
        if _PASSWORD.search(got):
            await self.s.send_line(self.cred.get("login_password", ""), self.eol,
                                   encoding=self.encoding, secret=True)
            await self.quiet(1.0, 10.0)
        self.prompt = lx.get("shell_prompt") or ""
        if not await self.find_prompt() or _LOGIN.search(self.prompt):
            raise StepFailed("login", "the Linux login did not give a shell (user name or "
                                      "password?)")
        self.mode = "linux"

    async def logout(self) -> None:
        """End the login this job made (the shell is not left open to other console users);
        best effort, also after a failure."""
        if not self.logged_in:
            return
        self.logged_in = False
        with contextlib.suppress(Exception):
            mark = self.s.inbox.end
            await self.s.send_line("exit", self.eol, encoding=self.encoding)
            got = _norm(await self.quiet(0.8, 5.0, mark))
            self.note("logged out" if "login" in got.lower() else "logged out (exit sent)")

    def _sudo(self) -> str:
        return "sudo " if (self.o.get("linux") or {}).get("sudo") else ""

    # ---------------- probe
    async def probe(self) -> Probe:
        p = Probe(mode=self.mode, prompt=self.prompt)
        if self.mode == "linux":
            lx = self.o.get("linux") or {}
            out = await self.cmd(f"command -v {lx.get('fw_printenv')} {lx.get('fw_setenv')} "
                                 "base64 cksum; echo s2n-rc=$?", errors=False)
            p.fw_tools = bool(re.search(r"s2n-rc=0\b", out))
            return p
        if self.mode == "custom":
            return p
        out = await self.cmd("version", errors=False)
        m = _VERSION.search(out)
        if m:
            p.version, p.year = m.group(0).strip(), int(m.group(1))
        out = await self.cmd("help", timeout=max(self.timeout, 20), errors=False)
        p.commands = sorted(set(_HELP_LINE.findall(out)))
        if p.has("env"):
            henv = await self.cmd("help env", errors=False)
            p.env_import = "env import" in henv
            p.env_delete = "env delete" in henv
            line = next((ln for ln in henv.split("\n") if "env default" in ln), "")
            p.env_default = "-a" if "-a" in line else ("-f" if line else "")
        hset = await self.cmd("help setenv", errors=False)
        p.setenv_force = bool(re.search(r"setenv\s+\[-f\]", hset))
        out = await self.cmd('echo "s2n"', errors=False)
        last = out.strip().split("\n")[-1].strip() if out.strip() else ""
        p.parser = "hush" if last == "s2n" else ("simple" if last == '"s2n"' else "unknown")
        if p.has("bdinfo"):
            self._bdinfo(p, await self.cmd("bdinfo", errors=False))
        return p

    @staticmethod
    def _bdinfo(p: Probe, out: str) -> None:
        starts = [int(x, 16) for x in re.findall(r"->\s*start\s*=\s*0x([0-9a-fA-F]+)", out)]
        sizes = [int(x, 16) for x in re.findall(r"->\s*size\s*=\s*0x([0-9a-fA-F]+)", out)]
        p.dram = [(a, b) for a, b in zip(starts, sizes, strict=False) if b]
        if not p.dram:
            ms = re.search(r"memstart\s*=\s*0x([0-9a-fA-F]+)", out)
            mz = re.search(r"memsize\s*=\s*0x([0-9a-fA-F]+)", out)
            if ms and mz and int(mz.group(1), 16):
                p.dram = [(int(ms.group(1), 16), int(mz.group(1), 16))]
        m = re.search(r"relocaddr\s*=\s*0x([0-9a-fA-F]+)", out)
        p.relocaddr = int(m.group(1), 16) if m else None
        m = re.search(r"sp start\s*=\s*0x([0-9a-fA-F]+)", out)
        p.sp = int(m.group(1), 16) if m else None

    # ---------------- reading
    async def read_env(self, size: int = 128 * 1024) -> EnvText:
        """The whole environment (printenv, fw_printenv or the custom read command);
        `size`: about how many bytes it has (the read's time limit)."""
        timeout = self.read_timeout(size)
        if self.mode == "linux":
            lx = self.o.get("linux") or {}
            out = await self.cmd(f"{self._sudo()}{lx.get('fw_printenv')}",
                                 timeout=timeout, errors=False)
            if re.search(r"(?i)cannot|not found|error", out.split("\n", 1)[0]):
                raise StepFailed("device", f"fw_printenv failed: {out.strip()[:200]}")
            env = envtext.parse(out)
            if _DEFAULT_ENV.search(out):
                env.default_shown = True
                env.notes.append("fw_printenv shows a default environment (bad CRC, or "
                                 "fw_env.config points elsewhere): not the board's own")
            return env
        if self.custom is not None:
            out = await self.cmd(self.custom["read"], timeout=timeout)
            env = EnvText()
            pattern = self.custom["read_regex"]
            for line in out.split("\n"):   # (an admin's regex: in the regex worker)
                if not line.strip():
                    continue
                try:
                    m = await self.s.race(self.s.regex.search(pattern, line, 0))
                except (RegexTimeout, RegexUnavailable, RegexInvalid) as e:
                    raise regex_failed(pattern, e) from None
                if m is None:
                    continue
                name, value = m[3].get("name") or "", (m[3].get("value") or "").rstrip("\r")
                if envtext.valid_name(name):
                    env.vars[name] = value
                    if not envtext.safe_name(name) or envtext.has_control(value):
                        env.unsafe.add(name)
            return env
        out = await self.cmd(await self._printenv(), timeout=timeout, errors=False)
        # (U-Boot prints the whole list escaped as env export -t, and ends it with its
        # size: without that line the output was cut short, and nothing is decided on it —
        # a backup that lacks variables would make a rollback delete them)
        env = envtext.parse(out, "export")
        if env.size is None:
            raise StepFailed("device", "printenv ended without its “Environment size” line "
                                       "(cut short, or not U-Boot's answer): "
                                       + (out.strip()[-120:] or "nothing came"))
        return env

    async def _printenv(self) -> str:
        """printenv -a when this U-Boot's help lists -a (since 2013.01: variables whose
        name starts with "." too, which plain printenv hides), else printenv."""
        if self.print_all is None:
            out = await self.cmd("help printenv", errors=False)
            self.print_all = bool(re.search(r"printenv\s+\[-a\]|-a\b", out))
            if not self.print_all:
                self.note("this printenv has no -a: variables whose name starts with “.” are "
                          "not read")
        return "printenv -a" if self.print_all else "printenv"

    async def get_var(self, name: str) -> Optional[str]:
        """One variable's value (None: not set): picked from the whole environment, so
        the name is never typed on the board's command line."""
        return (await self.read_env()).vars.get(name)

    # ---------------- writing
    async def lines(self, lines: list[tuple[str, str]], progress: Optional[Callable[[int], None]]
                    = None) -> None:
        """Command lines a variable each (method B, the protected ones), each checked; a
        U-Boot setenv line always with the echo check (nothing runs unless the board
        echoed exactly what was meant)."""
        for i, (_name, line) in enumerate(lines):
            await self.cmd(line, echo=True if self.custom is None else None)
            if progress is not None:
                progress(i + 1)

    async def write_b(self, plan: Plan, progress: Optional[Callable[[int], None]] = None
                      ) -> None:
        self.note(f"method B: {len(plan.lines)} lines")
        await self.lines(plan.lines, progress)

    async def write_a(self, plan: Plan, probe: Probe,
                      progress: Optional[Callable[[dict[str, Any]], None]] = None,
                      data: Optional[bytes] = None) -> None:
        """Method A: `data` (the plan's import text) to the RAM address with loady /
        loadx, its CRC32 compared, then `env import -t` with its true size."""
        data = plan.import_data if data is None else data
        addr = plan.ram_addr
        if addr is None:
            raise StepFailed("precheck", "no RAM address for method A")
        size = len(data)
        ymodem = probe.has("loady")
        load = "loady" if ymodem else "loadx"
        self.note(f"method A: {load} of {size} bytes to {hex(addr)}")
        self.s.inbox.take_raw()
        await self.s.send_line(f"{load} {hex(addr)}", self.eol, encoding=self.encoding,
                               echo=True)
        await xmodem.send(self.s, "ymodem" if ymodem else "xmodem",
                          [xmodem.BytesSource("s2n-env.txt", data)], progress=progress)
        await self.wait_prompt(15)
        if probe.has("crc32"):
            out = await self.cmd(f"crc32 {hex(addr)} {hex(size)}", echo=True)
            m = _CRC.search(out)
            want = envtext.crc32(data)
            if not m or int(m.group(1), 16) != want:
                raise StepFailed("transfer", f"the CRC32 of what arrived is "
                                             f"{m.group(1) if m else 'unknown'}, not "
                                             f"{want:08x}: nothing was imported")
            self.note(f"crc32 {want:08x} matches")
        else:
            self.note("no crc32 command: checked by reading it back")
        await self.cmd(f"env import -t {hex(addr)} {hex(size)}", echo=True)

    async def write_restore(self, plan: Plan, probe: Probe, names: set[str]) -> None:
        """The protected variables of plan.restore named in `names` (those that differ on
        the board now): by their setenv lines, the rest by an import (both checked when the
        plan was made)."""
        lines = [(n, line) for n, line in plan.restore_lines if n in names]
        imported = {n: v for n, v in plan.restore_import.items() if n in names}
        if lines or imported:
            self.note(f"protected: {', '.join(sorted(names))}")
        await self.lines(lines)
        if imported:
            await self.write_a(plan, probe, data=envtext.import_text(imported, self.encoding))

    async def restore(self, backup: dict[str, str], probe: Probe, plan: Optional[Plan],
                      unwritable: set[str], volatile: list[str], complete: bool = True
                      ) -> list[str]:
        """Put the RAM environment back as `backup` was (a rollback after a failed or
        stopped write): what differs now is set again or deleted, by setenv lines (by an
        import what a line can't carry, when method A can be used). A variable is deleted
        only when the backup proves it was not there (`complete`: a U-Boot printenv with
        its size line; a custom profile's read proves nothing). Returns the names it could
        not put back (empty: the RAM environment is the backup again)."""
        now = (await self.read_env()).vars
        diff = envtext.diff(now, backup, ignore=volatile)
        parser = probe.parser if probe.parser in ("hush", "simple") else "simple"
        lines: list[tuple[str, str]] = []
        imported: dict[str, str] = {}
        left: list[str] = []
        for d in diff:
            name, value = d["name"], d["b"] if d["b"] is not None else ""
            if name in unwritable or name in UNDELETABLE or not envtext.safe_name(name) \
                    or (d["b"] is None and not complete):
                left.append(name)
                continue
            try:
                if self.custom is not None:
                    template = self.custom["set"] if value != "" else self.custom["delete"]
                    if not template:
                        raise Unescapable("no delete template")
                    line = template.replace("{name}", name).replace(
                        "{value}", custom_value(value, self.custom.get("quote", "none")))
                else:
                    line = setenv_line(name, value, parser, force=probe.setenv_force,
                                       line_max=max(int(self.o.get("line_max") or 256), 64),
                                       max_args=int(self.o.get("max_args") or 16),
                                       encoding=self.encoding)
                lines.append((name, line))
            except Unescapable:
                if self.custom is None and plan is not None and plan.ram_addr is not None:
                    imported[name] = value
                else:
                    left.append(name)
        self.note(f"rollback: {len(diff)} variable(s) to put back")
        for _name, line in lines:
            with contextlib.suppress(StepFailed):
                await self.cmd(line, echo=True if self.custom is None else None,
                               errors=False)
        if imported and plan is not None:
            try:
                await self.write_a(plan, probe, data=envtext.import_text(imported,
                                                                         self.encoding))
            except StepFailed:
                left += list(imported)
        after = (await self.read_env()).vars
        still = {d["name"] for d in envtext.diff(after, backup, ignore=volatile)}
        return sorted(n for n in still | set(left) if n not in UNDELETABLE)

    async def write_c(self, plan: Plan, job_id: str, written: Callable[[], None]) -> None:
        """Method C: the fw_setenv script base64-encoded through a here-document (no value
        byte reaches the shell's line editor), decoded to a file only this user reads, its
        cksum checked, then fw_setenv -s; the file is removed whatever happens.
        `written()` is called just before fw_setenv runs (the stored environment may change
        from then on)."""
        lx = self.o.get("linux") or {}
        script = envtext.fw_script({**plan.sets, **plan.protected_sets}, plan.deletes)
        data = script.encode(self.encoding)
        folder = lx.get("tmp_dir") or BOARD_TMP
        path = f"{folder}/s2n-env-{secrets.token_hex(8)}.txt"
        mark = "S2N_EOF_" + secrets.token_hex(4)
        encoded = base64.b64encode(data).decode("ascii")
        chunks = [encoded[i:i + B64_LINE] for i in range(0, len(encoded), B64_LINE)] or [""]
        self.note(f"method C: {len(script.splitlines())} lines, base64 to {path}, "
                  "fw_setenv -s")
        try:
            # (no echo check: a shell's line editor wraps a long line's echo; the file's
            # cksum is checked instead); the shell asks for each next line with "> "
            for line in [f"umask 077; base64 -d > {path} <<'{mark}'", *chunks]:
                await self.s.send_line(line, self.eol, encoding=self.encoding)
                await self.wait_prompt(self.timeout, "> ")
            await self.s.send_line(mark, self.eol, encoding=self.encoding)
            await self.wait_prompt(self.timeout)
            out = await self.cmd(f"cksum {path}", errors=False)
            m = _CKSUM.search(out)
            want = envtext.posix_cksum(data)
            if not m or int(m.group(1)) != want or int(m.group(2)) != len(data):
                raise StepFailed("transfer", "the script did not arrive whole (cksum "
                                             f"{m.group(1) if m else '?'} / {want}): nothing "
                                             "was written")
            written()
            out = await self.cmd(f"{self._sudo()}{lx.get('fw_setenv')} -s {path}; "
                                 "echo s2n-rc=$?", timeout=SAVE_TIMEOUT_S, errors=False)
            rc = _RC.search(out)
            if not rc or rc.group(1) != "0":
                raise StepFailed("device", f"fw_setenv failed: {out.strip()[:300]}")
        finally:
            with contextlib.suppress(Exception):
                await self.cmd(f"rm -f {path}", errors=False)

    async def factory(self, plan: Plan, probe: Probe) -> None:
        if self.custom is not None:
            await self.cmd(self.custom["factory"], timeout=SAVE_TIMEOUT_S)
            return
        if probe.env_default == "-a":
            line = "env default -f -a" if plan.force else "env default -a"
        else:
            line = "env default -f"
        self.note(f"factory: “{line}”")
        await self.cmd(line, timeout=SAVE_TIMEOUT_S, echo=True)

    async def save(self, probe: Probe) -> tuple[bool, str, str]:
        """saveenv: (persistent, what it said, its verdict — "ok" (on hush: its return code
        said so, the nonce came) or "unknown" (no failure and no known success, on the
        simple parser: the stored environment is unknown) — with a note after a colon).
        StepFailed "save" when it failed (ram_replaced: U-Boot set its default environment
        on the way). save_mark and save_nonce stay for save_after_stop."""
        if self.custom is not None:
            if not self.custom.get("save"):
                return False, "the profile has no save template", "ok"
            out = await self.cmd(self.custom["save"], timeout=SAVE_TIMEOUT_S)
            return True, out, "ok"
        if probe.commands and not probe.has("saveenv"):
            return False, "this U-Boot has no saveenv (the environment is not stored)", "ok"
        # (hush: the echo runs only when saveenv returned success — do_env_save fails for
        # every failed save, also the quiet ones)
        self.save_nonce = secrets.token_hex(4) if probe.parser == "hush" else ""
        line = (f"saveenv && echo s2n-saved-{self.save_nonce}" if self.save_nonce
                else "saveenv")
        # (save_mark only once the line's end went out: a stop while it is typed is a stop
        # before saveenv — the half line is cleared, nothing waits for an answer)
        self.save_mark = -1
        mark = self.save_line = self.s.inbox.end
        out = await self.cmd(line, timeout=SAVE_TIMEOUT_S, errors=False, echo=True,
                             sent=lambda: setattr(self, "save_mark", mark))
        return self.save_verdict(out, probe)

    async def save_after_stop(self, probe: Probe) -> tuple[bool, str, str]:
        """saveenv was sent and the job was stopped while it ran: a stop can't undo a flash
        write, so its answer is still waited for (on a session that is not stopped), at
        most SAVE_TIMEOUT_S; then read as save() does."""
        self.s.wait_mark = self.save_mark
        await self.wait_prompt(SAVE_TIMEOUT_S)
        out = _norm(self.s.inbox.since(self.save_mark))
        body = out.split("\n", 1)[1] if "\n" in out else ""
        if body.endswith(self.prompt):
            body = body[:-len(self.prompt)]
        return self.save_verdict(body.rstrip("\n"), probe)

    def save_verdict(self, out: str, probe: Probe) -> tuple[bool, str, str]:
        confirmed: Optional[bool] = None
        if self.save_nonce:
            mark = re.compile(rf"(?m)^s2n-saved-{self.save_nonce}\s*$")
            confirmed = bool(mark.search(out))
            out = mark.sub("", out)
        has = probe.has("saveenv") if probe.commands else True
        verdict, note = saveenv_answer(out, has_saveenv=has)
        text = out.strip()
        if verdict == "defaults":
            self.ram_replaced = True
            raise StepFailed("save", f"saveenv failed, and U-Boot replaced its RAM environment "
                                     f"with its default one: {text[:300]}")
        if confirmed and verdict != "failed":   # (a failure text vetoes the nonce)
            return True, text, "ok" + (f": {note}" if note else "")
        if verdict == "nowhere" and not confirmed:
            return False, text, "ok"
        if confirmed is False or verdict == "failed":
            raise StepFailed("save", "saveenv failed" + (
                " (it returned an error)" if confirmed is False else
                " (it printed a failure, although it returned success)" if confirmed else "")
                + f": {text[:300] or 'it printed nothing'}")
        return True, text, verdict + (f": {note}" if note else "")
