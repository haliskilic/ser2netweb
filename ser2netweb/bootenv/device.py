"""The console driver of a bootloader environment job: everything said to the board, on an
engine Session (ser2netweb/sequences/engine.py) inside a job (jobs.start_custom).

    con = Console(session, options, credentials, values, encoding, custom=None)
    await con.reach(want="uboot")       # the prompt: as it is, or after a reset
    probe = await con.probe()           # plan.Probe
    env = await con.read_env()          # envtext.EnvText
    await con.write_a(plan) / write_b(plan) / write_c(plan)
    await con.factory(plan)
    saved, persistent, text = await con.save()

Reaching the prompt: Ctrl-C and an empty line, then the last line the board printed is
its prompt (learnt; the profile may name it). A board that prints nothing usable, or one
that runs Linux when its bootloader is wanted, is reset by the profile's way — its reset
command at the prompt, a DTR or RTS pulse (polarity and length), a webhook (a power
switch) — then the autoboot text is caught and the stop key (or the keyed stop string, a
secret) is sent. The prompt is then waited for at the start of a line.

A command's output is what came between its echo and the next prompt, collected as it
comes (a 128 KB environment is longer than the session's inbox keeps). U-Boot's error
texts (ERRORS) fail the step. Every step writes what it does to the transcript; the
keyed stop string and the Linux password are shown there as ****** (the traffic history
records the bytes as sent).
"""
from __future__ import annotations

import asyncio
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
from .plan import Plan, Probe, protected_lines
from .profile import AUTOBOOT_DEFAULT, BOARD_TMP, substitute

# U-Boot's answers that mean a command did not do what it was asked
ERRORS = re.compile(r"## Error|## Can't|Can't overwrite|Can't delete|Unknown command|"
                    r"\*\* Too many args|syntax error|himport_r: can't insert|"
                    r"Environment import failed|Usage:\s*\n", re.I)
_VERSION = re.compile(r"U-Boot(?: SPL)?\s+(\d{4})\.(\d{2})[^\r\n]*")
_HELP_LINE = re.compile(r"(?m)^\s*([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*-\s")
_CRC = re.compile(r"==>\s*([0-9a-fA-F]{8})")
_LOGIN = re.compile(r"(?i)login:\s*$")
_PASSWORD = re.compile(r"(?i)password:\s*$")
_CKSUM = re.compile(r"(?m)^(\d+)\s+(\d+)")
_RC = re.compile(r"s2n-rc=(\d+)")
_AUTOBOOT = re.compile(AUTOBOOT_DEFAULT)
STOP_BYTES = {"space": b" ", "enter": b"\r", "ctrl-c": b"\x03"}
QUIET_S = 0.4
PROMPT_TRIES = 3
WEBHOOK_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 120.0       # printenv of a large environment at a low baud rate
SAVE_TIMEOUT_S = 60.0


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


class Console:
    """A bootloader's (or Linux shell's) prompt on a Session (module docstring)."""

    def __init__(self, session: Session, options: dict[str, Any], credentials: dict[str, str],
                 values: dict[str, str], encoding: str = "utf-8",
                 custom: Optional[dict[str, Any]] = None,
                 note: Optional[Callable[[str], None]] = None) -> None:
        self.s = session
        self.o = options
        self.cred = credentials
        self.values = values
        self.encoding = encoding
        self.custom = custom
        self.timeout = float(options.get("timeout_s") or 10)
        self.prompt = options.get("prompt") or (custom or {}).get("prompt", "") or ""
        self.mode = "custom" if custom is not None else ""
        self.eol = b"\r"
        self._cap: Optional[list[str]] = None
        prev = session.inbox.on_text

        def hook(text: str) -> None:
            if prev is not None:
                prev(text)
            if self._cap is not None:
                self._cap.append(text)
        session.inbox.on_text = hook
        self.note = note or (lambda text: session.transcript.add("note", text))

    # ---------------- low level
    def at_prompt(self, text: str, prompt: Optional[str] = None) -> bool:
        """Does `text` end with the prompt at the start of a line?"""
        prompt = prompt or self.prompt
        return bool(prompt) and text.endswith(prompt) and \
            text[-len(prompt) - 1:-len(prompt)] in ("", "\n", "\r")

    async def wait_prompt(self, timeout: float, prompt: Optional[str] = None) -> None:
        """Wait until the board's output ends with the prompt (or `prompt`) at the start
        of a line, after the session's wait mark (a fixed text: looked for here, no
        regular expression); the wait mark moves to the end."""
        prompt = prompt or self.prompt
        inbox = self.s.inbox
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        ev = inbox.subscribe()
        try:
            while True:
                self.s.check()
                ev.clear()
                if self.at_prompt(inbox.text, prompt) and \
                        inbox.end - len(prompt) >= self.s.wait_mark:
                    self.s.wait_mark = inbox.end
                    return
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
                  errors: bool = True, secret: bool = False) -> str:
        """Send a command line and wait for the prompt; its output (the echo and the
        prompt left out). U-Boot's error texts fail it (StepFailed "device")."""
        self._cap = []
        try:
            if echo is None:   # (a shell's line editor wraps a long line's echo)
                echo = self.mode != "linux" and bool(self.o.get("echo", True))
            await self.s.send_line(line, self.eol, encoding=self.encoding, secret=secret,
                                   echo=echo)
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
    async def find_prompt(self, tries: int = PROMPT_TRIES) -> str:
        """The prompt, learnt from the last line the board prints after an empty line
        (or the profile's, waited for); "" when none comes."""
        for _ in range(tries):
            await self.s.send(b"\x03", "Ctrl-C")
            await self.quiet(0.3, 1.5)
            mark = self.s.inbox.end
            await self.s.send_line("", self.eol)
            got = _norm(await self.quiet(QUIET_S, 3.0, mark))
            if self.prompt:
                if self.at_prompt(got):
                    return self.prompt
                continue
            last = got.rsplit("\n", 1)[-1] if "\n" in got else ""
            if last.strip() and len(last) <= 64 and "autoboot" not in last.lower():
                mark = self.s.inbox.end
                await self.s.send_line("", self.eol)
                again = _norm(await self.quiet(QUIET_S, 3.0, mark))
                if again.endswith("\n" + last):
                    self.prompt = last
                    return last
        return ""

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

    async def reach(self, want: str = "uboot") -> str:
        """The prompt (module docstring): `want` uboot (the bootloader: a board in Linux
        is reset into it, when the profile can), any (whatever answers), linux. Returns
        what answers (Console.mode)."""
        self.note("looking for the prompt")
        prompt = await self.find_prompt()
        if prompt:
            mode = await self.classify()
            self.note(f"prompt “{prompt}” ({mode})")
            if want != "uboot" or mode in ("uboot", "custom"):
                return mode
        reset = (self.o.get("reset") or {}).get("method", "none")
        if reset == "command" and self.mode == "login":
            await self.login()   # (the reset command is typed at the shell)
        if reset == "none":
            if prompt:
                return self.mode
            raise StepFailed("prompt", "no prompt came (Ctrl-C and Enter were sent): the "
                                       "board may be booting, or its prompt is not known; "
                                       "set a reset in the profile to reach the bootloader")
        await self.warm_up()
        await self.reset_board()
        await self.stop_autoboot()
        self.prompt = self.o.get("prompt") or (self.custom or {}).get("prompt", "") or ""
        prompt = await self.find_prompt()
        if not prompt:
            raise StepFailed("prompt", "no prompt came after the reset and the autoboot stop")
        mode = await self.classify()
        self.note(f"prompt “{prompt}” ({mode})")
        return mode

    async def reset_board(self) -> None:
        """Reset the board the profile's way."""
        r = self.o.get("reset") or {}
        how = r.get("method", "none")
        self.s.wait_mark = self.s.inbox.end   # (the autoboot text that comes after it)
        if how == "command":
            command = substitute(r.get("command") or "reset", self.values)
            self.note(f"reset: “{command}”")
            await self.s.send_line(command, self.eol, encoding=self.encoding)
        elif how in ("dtr", "rts"):
            setter = getattr(self.s.link, "set_lines", None)
            active = bool(r.get("active", True))
            pulse = float(r.get("pulse_ms") or 200) / 1000
            self.note(f"reset: {how.upper()} pulse of {pulse * 1000:g} ms (active "
                      f"{'high' if active else 'low'})")
            kw = {how: active}
            if setter is None or not setter(**kw):
                raise StepFailed("reset", f"the serial port can't set {how.upper()} (not open, "
                                          "or the adapter has no such line)")
            await self.s.delay(pulse)
            setter(**{how: not active})
        elif how == "webhook":
            status = await self._webhook()
            self.note(f"reset: the webhook answered HTTP {status}")
        settle = float(r.get("settle_s") or 0)
        if settle:
            await self.s.delay(settle)

    async def _webhook(self) -> int:
        r = self.o.get("reset") or {}
        url = substitute(self.cred.get("webhook_url", ""), self.values)
        if not url:
            raise StepFailed("reset", "the profile's reset webhook has no URL")
        body = substitute(r.get("webhook_body") or "", self.values).encode("utf-8")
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
            req.add_header(k.strip(), v.strip())

        def call() -> int:
            try:
                with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_S) as resp:  # noqa: S310 - an admin's URL
                    return int(resp.status)
            except urllib.error.HTTPError as e:
                return int(e.code)
        try:
            status = await self.s.race(asyncio.to_thread(call), timeout=WEBHOOK_TIMEOUT_S + 2)
        except (OSError, ValueError, asyncio.TimeoutError) as e:
            raise StepFailed("reset", f"the reset webhook failed: {type(e).__name__}") from None
        if not 200 <= status < 300:
            raise StepFailed("reset", f"the reset webhook answered HTTP {status}")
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
        if _PASSWORD.search(got):
            await self.s.send_line(self.cred.get("login_password", ""), self.eol,
                                   encoding=self.encoding, secret=True)
            await self.quiet(1.0, 10.0)
        self.prompt = lx.get("shell_prompt") or ""
        if not await self.find_prompt() or _LOGIN.search(self.prompt):
            raise StepFailed("login", "the Linux login did not give a shell (user name or "
                                      "password?)")
        self.mode = "linux"

    def _sudo(self) -> str:
        return "sudo " if (self.o.get("linux") or {}).get("sudo") else ""

    # ---------------- probe
    async def probe(self) -> Probe:
        p = Probe(mode=self.mode, prompt=self.prompt)
        if self.mode == "linux":
            lx = self.o.get("linux") or {}
            out = await self.cmd(f"command -v {lx.get('fw_printenv')} {lx.get('fw_setenv')}"
                                 "; echo s2n-rc=$?", errors=False)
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
    async def read_env(self) -> EnvText:
        if self.mode == "linux":
            lx = self.o.get("linux") or {}
            out = await self.cmd(f"{self._sudo()}{lx.get('fw_printenv')}",
                                 timeout=READ_TIMEOUT_S, errors=False)
            if re.search(r"(?i)cannot|not found|error", out.split("\n", 1)[0]):
                raise StepFailed("device", f"fw_printenv failed: {out.strip()[:200]}")
            env = envtext.parse(out)
            if re.search(r"(?i)bad CRC", out):
                env.notes.append("fw_printenv: bad CRC, the default environment is shown")
            return env
        if self.custom is not None:
            out = await self.cmd(self.custom["read"], timeout=READ_TIMEOUT_S)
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
            return env
        out = await self.cmd("printenv", timeout=READ_TIMEOUT_S, errors=False)
        return envtext.parse(out)

    async def get_var(self, name: str) -> Optional[str]:
        """One variable's value (None: not set)."""
        if self.custom is not None or self.mode == "linux":
            return (await self.read_env()).vars.get(name)
        out = await self.cmd(f"printenv {name}", errors=False)
        env = envtext.parse(out)
        return env.vars.get(name)

    # ---------------- writing
    async def lines(self, lines: list[tuple[str, str]], progress: Optional[Callable[[int], None]]
                    = None) -> None:
        """Command lines a variable each (method B, the protected ones), each checked."""
        for i, (_name, line) in enumerate(lines):
            await self.cmd(line)
            if progress is not None:
                progress(i + 1)

    async def write_b(self, plan: Plan, progress: Optional[Callable[[int], None]] = None
                      ) -> None:
        self.note(f"method B: {len(plan.lines)} lines")
        await self.lines(plan.lines, progress)

    async def write_a(self, plan: Plan, probe: Probe,
                      progress: Optional[Callable[[dict[str, Any]], None]] = None) -> None:
        data, addr = plan.import_data, plan.ram_addr
        if addr is None:
            raise StepFailed("precheck", "no RAM address for method A")
        size = len(data)
        ymodem = probe.has("loady")
        load = "loady" if ymodem else "loadx"
        self.note(f"method A: {load} of {size} bytes to {hex(addr)}")
        self.s.inbox.take_raw()
        await self.s.send_line(f"{load} {hex(addr)}", self.eol, encoding=self.encoding,
                               echo=bool(self.o.get("echo", True)))
        await xmodem.send(self.s, "ymodem" if ymodem else "xmodem",
                          [xmodem.BytesSource("s2n-env.txt", data)], progress=progress)
        await self.wait_prompt(15)
        if probe.has("crc32"):
            out = await self.cmd(f"crc32 {hex(addr)} {hex(size)}")
            m = _CRC.search(out)
            want = envtext.crc32(data)
            if not m or int(m.group(1), 16) != want:
                raise StepFailed("transfer", f"the CRC32 of what arrived is "
                                             f"{m.group(1) if m else 'unknown'}, not "
                                             f"{want:08x}: nothing was imported")
            self.note(f"crc32 {want:08x} matches")
        else:
            self.note("no crc32 command: checked by reading it back")
        await self.cmd(f"env import -t {hex(addr)} {hex(size)}")

    async def write_protected(self, plan: Plan, probe: Probe, values: dict[str, str]) -> None:
        if values:
            self.note(f"protected: {', '.join(values)}")
            await self.lines(protected_lines(plan, probe, self.o, values, self.encoding))

    async def write_c(self, plan: Plan, job_id: str) -> None:
        """Method C: the fw_setenv script through a here-document, its cksum checked."""
        lx = self.o.get("linux") or {}
        script = envtext.fw_script({**plan.sets, **plan.protected_sets}, plan.deletes)
        data = script.encode(self.encoding)
        path = f"{lx.get('tmp_dir') or BOARD_TMP}/s2n-env-{job_id[:8]}.txt"
        mark = "S2N_EOF_" + secrets.token_hex(4)
        self.note(f"method C: {len(script.splitlines())} lines to {path}, fw_setenv -s")
        # (no echo check: a shell's line editor wraps a long line's echo; the file's
        # cksum is checked instead); the shell asks for each next line with "> "
        for line in [f"cat > {path} <<'{mark}'", *script.splitlines()]:
            await self.s.send_line(line, self.eol, encoding=self.encoding)
            await self.wait_prompt(self.timeout, "> ")
        await self.s.send_line(mark, self.eol, encoding=self.encoding)
        await self.wait_prompt(self.timeout)
        out = await self.cmd(f"cksum {path}", errors=False)
        m = _CKSUM.search(out)
        want = envtext.posix_cksum(data)
        if not m or int(m.group(1)) != want or int(m.group(2)) != len(data):
            await self.cmd(f"rm -f {path}", errors=False)
            raise StepFailed("transfer", "the script did not arrive whole (cksum "
                                         f"{m.group(1) if m else '?'} / {want}): nothing was "
                                         "written")
        out = await self.cmd(f"{self._sudo()}{lx.get('fw_setenv')} -s {path}; "
                             "echo s2n-rc=$?", timeout=SAVE_TIMEOUT_S, errors=False)
        await self.cmd(f"rm -f {path}", errors=False)
        rc = _RC.search(out)
        if not rc or rc.group(1) != "0":
            raise StepFailed("device", f"fw_setenv failed: {out.strip()[:300]}")

    async def factory(self, plan: Plan, probe: Probe) -> None:
        if self.custom is not None:
            await self.cmd(self.custom["factory"], timeout=SAVE_TIMEOUT_S)
            return
        if probe.env_default == "-a":
            line = "env default -f -a" if plan.force else "env default -a"
        else:
            line = "env default -f"
        self.note(f"factory: “{line}”")
        await self.cmd(line, timeout=SAVE_TIMEOUT_S)

    async def save(self, probe: Probe) -> tuple[bool, str]:
        """saveenv: (persistent, what it said). Fails (StepFailed "save") when it says it
        failed."""
        if self.custom is not None:
            if not self.custom.get("save"):
                return False, "the profile has no save template"
            out = await self.cmd(self.custom["save"], timeout=SAVE_TIMEOUT_S)
            return True, out
        if probe.commands and not probe.has("saveenv"):
            return False, "this U-Boot has no saveenv (the environment is not stored)"
        out = await self.cmd("saveenv", timeout=SAVE_TIMEOUT_S, errors=False)
        low = out.lower()
        if "nowhere" in low or "not possible" in low or "not saveable" in low or \
                "unknown command" in low:
            return False, out.strip()
        if re.search(r"(?i)\b(error|failed|failure)\b", out):
            raise StepFailed("save", f"saveenv failed: {out.strip()[:300]}")
        return True, out.strip()
