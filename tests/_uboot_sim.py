"""A simulated U-Boot (and the Linux it boots) for the bootloader environment tests, on a
pseudo-terminal (PtySim: the mapping's serial port is the PTY's other end, opened by
pyserial as a real port) or as a tests/_device.py FakeDevice (DeviceSim: portable).

    sim = UBootSim(parser="hush", env={"bootdelay": "2"}, ...)
    pty = await PtySim(sim).start()        # pty.path: the mapping's serial port
    sim.stored / sim.env                   # the stored and the running environment

What it does, as U-Boot does it (the parts the tests need):
  * boot: a banner, "Hit any key to stop autoboot: N" (a key stops it; AUTOBOOT_KEYED:
    "Autoboot in N seconds, enter the password" and only the stop string does), else
    "Starting kernel ..." and Linux (linux=True: a login, a shell with fw_printenv,
    fw_setenv -s, here-documents, cksum) or nothing;
  * the prompt "=> " with echo and line editing (backspace, Ctrl-C, Ctrl-U kills the
    line), a line buffer of `cbsize` characters, characters lost beyond `rx_buffer` in one
    read (a UART without flow control), the hush or the simple parser (quotes, ;, ${var},
    max args; a backslash read inside hush's single quotes too, as U-Boot's hush does); an
    empty line repeats the last line when all its commands are repeatable (env, echo,
    printenv, run, crc32, ...), as U-Boot does; hush: an open quote waits for the rest at
    the continuation prompt "> " (Ctrl-C drops it), `a && b` runs b only when a returned
    success (saveenv fails when it did not store); `sleep N` runs silently and drops every
    key but Ctrl-C (a flash command's ctrlc() polling); a stored environment that is bad
    (stored_bad) boots with "bad CRC, using default environment";
  * version, help (the commands it has), help env / setenv / printenv, echo, printenv
    [-a] [name] (the whole list escaped as env export -t, then "Environment size"; names
    starting with "." only with -a; one name as it is),
    setenv [-f], env import [-d] -t, env default [-f] -a | -f, env delete, run, saveenv
    (its answer: save_answer, after save_delay), crc32, loady (YMODEM) and loadx (XMODEM)
    into its RAM, bdinfo, reset; write-once variables (ethaddr, serial#: "Can't
    overwrite"), an environment size limit; each command can be left out (no env import,
    no crc32, no saveenv, ...).
The running environment becomes the stored one only at saveenv; a reset (the reset
command, a DTR pulse on a DeviceSim) starts again from the stored one.
"""
from __future__ import annotations

import asyncio
import binascii
import contextlib
import fnmatch
import os
import re
import zlib

SOH, STX, EOT, ACK, NAK, CAN = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18
ALL_COMMANDS = ("version", "help", "echo", "printenv", "setenv", "env", "saveenv", "crc32",
                "loady", "loadx", "bdinfo", "reset", "boot", "run", "sleep")
# (U-Boot's U_BOOT_CMD repeatable flag: an empty line runs these again)
REPEATABLE = ("version", "help", "echo", "printenv", "env", "crc32", "run", "bdinfo")
DRAM = (0x40000000, 0x20000000)
RELOC = 0x5FF00000
SP = 0x5EE00000


class UBootSim:
    def __init__(self, *, version="2023.01", parser="hush", env=None, missing=(),
                 env_size=8192, keyed="", bootdelay=2, linux=False, cbsize=1024,
                 rx_buffer=0, write_once=("ethaddr", "serial#"), env_default="-a",
                 setenv_force=True, tick=0.05, prompt="=> ", defaults=None,
                 login=("root", "secret"), saveenv_text=None, save_fails=0,
                 bad_crc=False, tool_defaults=None, printing=False, save_answer=None,
                 save_delay=0.0, cut_printenv=False, save_ok=True, printenv_a=True,
                 bad_after_save=False):
        self.version, self.parser = version, parser
        base = {"bootdelay": str(bootdelay), "baudrate": "115200",
                "loadaddr": "0x40200000", "bootcmd": "run distro_bootcmd",
                "stdin": "serial", "stdout": "serial", "stderr": "serial"}
        self.defaults = dict(defaults if defaults is not None else base)
        self.stored = dict(env if env is not None else self.defaults)
        self.env = dict(self.stored)
        self.commands = [c for c in ALL_COMMANDS if c not in missing]
        self.missing = set(missing)
        self.env_size, self.keyed, self.linux = env_size, keyed, linux
        self.cbsize, self.rx_buffer, self.write_once = cbsize, rx_buffer, tuple(write_once)
        self.env_default, self.setenv_force = env_default, setenv_force
        self.tick, self.prompt, self.login_pw = tick, prompt, login
        self.saveenv_text = saveenv_text
        # saveenv erases the (single) copy, then fails this many times ("Flash buffer write
        # timeout", as QEMU 8.2's pflash does)
        self.save_fails = save_fails
        # Linux: fw_printenv shows the tools' compiled-in default (u-boot-tools on a board
        # whose environment was never saved); fw_setenv -s writes onto that default
        self.bad_crc, self.tool_defaults = bad_crc, dict(tool_defaults or {})
        self.printing = printing   # keeps printing (a boot, a flash write) until stopped
        # saveenv stores and answers this (another medium's or version's text), after
        # save_delay seconds (a slow flash)
        self.save_answer, self.save_delay = save_answer, save_delay
        self.cut_printenv = cut_printenv   # printenv stops before "Environment size"
        self.save_ok = save_ok             # False: saveenv prints save_answer, stores nothing
        self.printenv_a = printenv_a       # printenv knows -a (since U-Boot 2013.01)
        self.last_line = ""
        self.ps2 = ""                      # hush: a line with an open quote, waiting
        self.pending: list[list[str]] = []   # (what follows a slow saveenv's && )
        self.stored_bad = False            # the stored copy is damaged (bad CRC)
        self.bad_after_save = bad_after_save   # saveenv says OK, the copy is damaged
        self.out = lambda data: None   # set by the transport
        self.state = "off"             # off, autoboot, prompt, rx, kernel, login, password, shell
        self.line = ""
        self.keybuf = ""
        self.ram: dict[int, bytes] = {}
        self.rx: object = None
        self.boots = 0
        self.saves = 0
        self.heard = bytearray()
        self.lost = 0
        self.files: dict[str, str] = {}
        self.heredoc: tuple[str, str, list[str]] | None = None
        self._task: asyncio.Task | None = None
        self.commands_run: list[str] = []
        self.rc = 0

    # ---------------- output
    def say(self, text: str | bytes) -> None:
        self.out(text.encode("utf-8") if isinstance(text, str) else text)

    # ---------------- boot
    async def _print(self) -> None:
        n = 0
        while self.printing:
            n += 1
            self.say(f"Writing block {n} ...\r\n")
            await asyncio.sleep(0.1)

    def start_printing(self) -> None:
        self.printing = True
        asyncio.ensure_future(self._print())

    def power_off(self) -> None:
        """No power (a PDU's outlet switched off): nothing runs or answers, what is typed
        is lost, and the RAM environment with it at the next power_on."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self.printing = False
        self.rx = None
        self.state = "off"
        self.power_offs = getattr(self, "power_offs", 0) + 1

    def power_on(self) -> None:
        """Boot (again) from the stored environment."""
        if self._task is not None:
            self._task.cancel()
        if self.rx is not None:
            self.rx = None
        self.env = dict(self.defaults if self.stored_bad else self.stored)
        self.line, self.keybuf, self.heredoc, self.ps2 = "", "", None, ""
        self.boots += 1
        self.state = "booting"
        self._task = asyncio.ensure_future(self._boot())

    async def _boot(self) -> None:
        await asyncio.sleep(self.tick)
        self.say(f"\r\n\r\nU-Boot {self.version} (Jan 01 2024 - 00:00:00 +0000)\r\n\r\n"
                 "DRAM:  512 MiB\r\n")
        self.say("Loading Environment from Flash... " + (
            "*** Warning - bad CRC, using default environment\r\n\r\n" if self.stored_bad
            else "OK\r\n"))
        self.say("In:    serial\r\nOut:   serial\r\nErr:   serial\r\n")
        delay = int(self.env.get("bootdelay", "2") or 0)
        self.state = "autoboot"
        self.keybuf = ""
        if self.keyed:
            self.say(f"Autoboot in {delay} seconds, enter the password to stop\r\n")
        else:
            self.say(f"Hit any key to stop autoboot: {delay} ")
        for n in range(delay * 4, 0, -1):
            await asyncio.sleep(self.tick * 2)
            if self.state != "autoboot":
                return
            if n % 4 == 0 and not self.keyed:
                self.say(f"\b\b{n // 4 - 1} ")
        if self.state != "autoboot":
            return
        self.say("\r\nStarting kernel ...\r\n\r\n")
        self.state = "kernel"
        if self.linux:
            await asyncio.sleep(self.tick * 4)
            self.say("[    0.000000] Booting Linux on physical CPU 0x0\r\n")
            await asyncio.sleep(self.tick * 4)
            self.state = "login"
            self.say("\r\nboard login: ")

    def _to_prompt(self) -> None:
        self.state = "prompt"
        self.line = ""
        self.say("\r\n" + self.prompt)

    # ---------------- input
    def feed(self, data: bytes) -> None:
        if self.rx_buffer and len(data) > self.rx_buffer:
            self.lost += len(data) - self.rx_buffer
            data = data[:self.rx_buffer]
        self.heard += data
        if self.state == "rx":
            self.rx.on_bytes(data)   # type: ignore[attr-defined]
            return
        for b in data:
            self._char(chr(b))

    def _char(self, c: str) -> None:
        st = self.state
        if st == "autoboot":
            if self.keyed:
                self.keybuf = (self.keybuf + c)[-len(self.keyed):]
                if self.keybuf == self.keyed:
                    self._to_prompt()
            else:
                self._to_prompt()
            return
        if st == "busy":   # (a running command: only Ctrl-C reaches it)
            if c == "\x03":
                self.state = "prompt"
                self.say("\r\n" + self.prompt)
            return
        if st in ("prompt", "shell", "login", "password", "heredoc", "ps2"):
            self._edit(c)

    def _edit(self, c: str) -> None:
        echo = self.state != "password"
        if c == "\r" or c == "\n":
            if c == "\n" and self.state == "prompt":
                return
            line, self.line = self.line, ""
            self.say("\r\n")
            self._line(line)
        elif c == "\x03":
            self.line = ""
            if self.state == "ps2":   # (hush: the open line is dropped, not run)
                self.ps2, self.state = "", "prompt"
                self.say("\r\n" + self.prompt)
            elif self.state == "prompt":
                self.say("<INTERRUPT>" if self.parser == "hush" else "")
                self.say("\r\n" + self.prompt)
            elif self.state in ("shell", "heredoc"):
                self.heredoc = None
                self.state = "shell"
                self.say("^C\r\n# ")
            else:
                self.say("\r\nboard login: ")
                self.state = "login"
        elif c == "\x15":   # Ctrl-U: the line is killed (erased on the screen)
            if echo and self.line:
                self.say("\b \b" * len(self.line))
            self.line = ""
        elif c in ("\b", "\x7f"):
            if self.line:
                self.line = self.line[:-1]
                if echo:
                    self.say("\b \b")
        elif len(self.line) >= self.cbsize - 1 and self.state == "prompt":
            self.say("\a")
        else:
            self.line += c
            if echo:
                self.say(c)

    def _line(self, line: str) -> None:
        st = self.state
        if st == "ps2":
            line, self.ps2, self.state, st = self.ps2 + "\n" + line, "", "prompt", "prompt"
        if st == "prompt" and self.parser == "hush" and line.count("'") % 2:
            self.ps2, self.state = line, "ps2"   # (an open quote: the rest comes next)
            self.say("> ")
            return
        if st == "prompt":
            if line == "":   # (U-Boot: the last line again, when it is repeatable)
                line = self.last_line
                try:
                    again = bool(line) and all(c[0] in REPEATABLE
                                               for c in self._commands(line))
                except _Usage:
                    again = False
                if not again:
                    self.say(self.prompt)
                    return
            else:
                self.last_line = line
            self.commands_run.append(line)
            try:
                for cmd in self._commands(line):
                    # (hush: a && b runs b only after a returned success)
                    parts: list[list[str]] = [[]]
                    for w in cmd:
                        if w == "&&" and self.parser == "hush":
                            parts.append([])
                        else:
                            parts[-1].append(w)
                    for idx, part in enumerate(parts):
                        if self.state != "prompt":
                            return
                        if not part:
                            continue
                        self.rc = 0
                        self._run(part)
                        if self.state == "saving":   # (the rest after its answer)
                            self.pending = parts[idx + 1:]
                            return
                        if self.rc:
                            break
            except _Usage as e:
                self.rc = 1
                self.say(str(e))
            if self.state == "prompt":
                self.say(self.prompt)
        elif st == "login":
            if line == self.login_pw[0]:
                self.state = "password"
                self.say("Password: ")
            else:
                self.say("board login: ")
        elif st == "password":
            if line == self.login_pw[1]:
                self.state = "shell"
                self.say("# ")
            else:
                self.state = "login"
                self.say("Login incorrect\r\nboard login: ")
        elif st == "heredoc":
            path, mark, lines = self.heredoc   # type: ignore[misc]
            if line == mark:
                if path.startswith("b64:"):
                    import base64
                    path = path[4:]
                    self.files[path] = base64.b64decode("".join(lines)).decode("utf-8")
                else:
                    self.files[path] = "".join(x + "\n" for x in lines)
                self.heredoc = None
                self.state = "shell"
                self.say("# ")
            else:
                lines.append(line)
                self.say("> ")
        elif st == "shell":
            self._shell(line)

    # ---------------- the parsers
    def _expand(self, text: str) -> str:
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                      lambda m: self.env.get(m.group(1) or m.group(2), ""), text)

    def _commands(self, line: str) -> list[list[str]]:
        return self._hush(line) if self.parser == "hush" else self._simple(line)

    def _hush(self, line: str) -> list[list[str]]:
        cmds, words, word, have = [], [], "", False
        i = 0
        while i < len(line):
            c = line[i]
            if c == "'":
                # (U-Boot's hush reads a backslash inside single quotes too: \x is x, and
                # after \' the quote still ends)
                j = i + 1
                while j < len(line) and line[j] != "'":
                    if line[j] == "\\" and j + 1 < len(line):
                        j += 1
                        if line[j] == "'":
                            break
                    word += line[j]
                    j += 1
                if j >= len(line):
                    raise _Usage("syntax error\r\n")
                have = True
                i = j + 1
                continue
            if c == '"':
                j = line.find('"', i + 1)
                if j < 0:
                    raise _Usage("syntax error\r\n")
                word += self._expand(line[i + 1:j])
                have = True
                i = j + 1
                continue
            if c == "\\" and i + 1 < len(line):
                word += line[i + 1]   # (busybox-like; old U-Boot keeps it, never sent here)
                have = True
                i += 2
                continue
            if c == "$":
                m = re.match(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                             line[i:])
                if m:
                    word += self.env.get(m.group(1) or m.group(2), "")
                    have = True
                    i += m.end()
                    continue
            if c in " \t":
                if have:
                    words.append(word)
                word, have = "", False
                i += 1
                continue
            if c == ";":
                if have:
                    words.append(word)
                if words:
                    cmds.append(words)
                words, word, have = [], "", False
                i += 1
                continue
            word += c
            have = True
            i += 1
        if have:
            words.append(word)
        if words:
            cmds.append(words)
        return cmds

    def _simple(self, line: str) -> list[list[str]]:
        # split at ; outside single quotes (\; escapes)
        parts, cur, inq, prev = [], "", False, ""
        for c in line:
            if c == "'" and prev != "\\":
                inq = not inq
            if c == ";" and not inq and prev != "\\" and cur:
                parts.append(cur)
                cur, prev = "", ""
                continue
            cur += c
            prev = c
        if cur:
            parts.append(cur)
        cmds = []
        for part in parts:
            # process_macros: single quotes removed, ${var} expanded outside them
            out, state, prev, i = "", 0, "", 0
            while i < len(part):
                c = part[i]
                if state == 0:
                    if c == "'" and prev != "\\":
                        state = 3
                    elif c == "$" and prev != "\\":
                        m = re.match(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$\(([A-Za-z_]\w*)\)",
                                     part[i:])
                        if m:
                            out += self.env.get(m.group(1) or m.group(2), "")
                            i += m.end()
                            prev = ""
                            continue
                        out += c
                    else:
                        out += c
                elif state == 3:
                    if c == "'" and prev != "\\":
                        state = 0
                    else:
                        out += c
                prev = c
                i += 1
            words = out.split()
            if len(words) > 16:
                raise _Usage("** Too many args (max. 16) **\r\n")
            if words:
                cmds.append(words)
        return cmds

    # ---------------- commands
    def _printed(self, env: dict[str, str]) -> int:
        """What U-Boot's printenv counts (hexport_r): the list as printed, its escapes
        included, and a NUL."""
        return 1 + sum(len(f"{k}={v}".encode()) + v.count("\\") + v.count("\n") + 1
                       for k, v in env.items())

    def _bytes(self, env: dict[str, str]) -> int:
        return sum(len(k.encode()) + len(v.encode()) + 2 for k, v in env.items())

    def _set(self, name: str, value: str, force: bool = False, quiet: bool = False) -> bool:
        exists = name in self.env
        if name in self.write_once and exists and not force:
            if not quiet:
                self.say(f'## Error: Can\'t {"overwrite" if value else "delete"} "{name}"\r\n')
            return False
        if value == "":
            self.env.pop(name, None)
            return True
        after = dict(self.env)
        after[name] = value
        if self._bytes(after) > self.env_size - 5:
            if not quiet:
                self.say(f'## Error inserting "{name}" variable, errno=12\r\n')
            return False
        self.env[name] = value
        return True

    def _run(self, argv: list[str]) -> None:
        cmd, args = argv[0], argv[1:]
        if cmd not in self.commands:
            self.rc = 1
            self.say(f"Unknown command '{cmd}' - try 'help'\r\n")
            return
        if cmd == "version":
            self.say(f"U-Boot {self.version} (Jan 01 2024 - 00:00:00 +0000)\r\n\r\n"
                     "arm-linux-gnueabihf-gcc (GCC) 12.2.0\r\nGNU ld (GNU Binutils) 2.40\r\n")
        elif cmd == "help":
            if not args:
                for c in sorted(self.commands):
                    self.say(f"{c:<10} - the {c} command\r\n")
            elif args[0] == "env" and "env" in self.commands:
                self.say("env - environment handling commands\r\n\r\nUsage:\r\n")
                if self.env_default == "-a":
                    self.say("env default [-f] -a - [forcibly] reset default environment\r\n")
                elif self.env_default == "-f":
                    self.say("env default -f - reset default environment\r\n")
                self.say("env delete [-f] var [...] - [forcibly] delete variable(s)\r\n"
                         "env export [-t | -b | -c] [-s size] addr [var ...] - export\r\n")
                if "env import" not in self.missing:
                    self.say("env import [-d] [-t [-r] | -b | -c] addr [size] [var ...] - "
                             "import environment\r\n")
                self.say("env print [-a | name ...] - print environment\r\n"
                         "env set [-f] name [arg ...]\r\n")
            elif args[0] == "printenv":
                self.say("printenv - print environment variables\r\n\r\nUsage:\r\n"
                         + ("printenv [-a]\r\n    - print [all] values of all environment "
                            "variables\r\n" if self.printenv_a else
                            "printenv\r\n    - print values of all environment variables\r\n")
                         + "printenv name ...\r\n    - print value of environment variable "
                         "'name'\r\n")
            elif args[0] == "setenv":
                self.say("setenv - set environment variables\r\n\r\nUsage:\r\n"
                         + ("setenv [-f] name value ...\r\n" if self.setenv_force
                            else "setenv name value ...\r\n"))
            else:
                self.say(f"{args[0]} - the {args[0]} command\r\n")
        elif cmd == "echo":
            self.say(" ".join(args) + "\r\n")
        elif cmd == "printenv":
            show_all = self.printenv_a and "-a" in args
            args = [a for a in args if not (self.printenv_a and a == "-a")]
            if args:
                for name in args:
                    if name in self.env:
                        self.say(f"{name}={self.env[name]}\r\n")
                    else:
                        self.say(f'## Error: "{name}" not defined\r\n')
            else:
                # (the whole list escaped as env export -t: hexport_r with '\n')
                for k in sorted(self.env):
                    if k.startswith(".") and not show_all:
                        continue   # (H_HIDE_DOT)
                    v = self.env[k].replace("\\", "\\\\").replace("\n", "\\\n")
                    self.say(f"{k}={v}\n".replace("\n", "\r\n"))
                if not self.cut_printenv:
                    shown = {k: v for k, v in self.env.items()
                             if show_all or not k.startswith(".")}
                    self.say(f"\r\nEnvironment size: {self._printed(shown)}/"
                             f"{self.env_size - 5} bytes\r\n")
        elif cmd == "setenv" or (cmd == "env" and args[:1] == ["set"]):
            if cmd == "env":
                args = args[1:]
            force = bool(args) and args[0] == "-f" and self.setenv_force
            if force:
                args = args[1:]
            if not args:
                raise _Usage("Usage:\r\nsetenv name value ...\r\n")
            if not self._set(args[0], " ".join(args[1:]), force):
                self.rc = 1
        elif cmd == "env":
            self._env(args)
        elif cmd == "saveenv":
            if self.saveenv_text is not None:
                self.rc = 1
                self.say(self.saveenv_text)
                return
            if not self.save_ok:   # (it failed: nothing stored, or U-Boot set its default)
                self.rc = 1
                self.say(self.save_answer or "")
                if "using default environment" in (self.save_answer or ""):
                    self.env = dict(self.defaults)
                return
            if self.save_answer is not None:
                self.stored = dict(self.env)
                self.stored_bad = False
                self.saves += 1
                if self.save_delay:
                    self.state = "saving"
                    asyncio.get_running_loop().call_later(self.save_delay, self._saved)
                    return
                self.say(self.save_answer)
                return
            if self.save_fails:
                self.rc = 1
                self.save_fails -= 1
                self.stored = {}   # (erased, then the write failed: bad CRC at the next boot)
                self.say("Saving Environment to Flash... Erasing Flash...\r\n. done\r\n"
                         "Erased 1 sectors\r\nWriting to Flash... Flash buffer write timeout"
                         "\r\nFailed (1)\r\n")
                return
            self.say("Saving Environment to Flash... Erasing Flash...\r\n. done\r\n"
                     "Writing to Flash... done\r\nOK\r\n")
            self.stored = dict(self.env)
            self.stored_bad = self.bad_after_save
            self.saves += 1
        elif cmd == "crc32":
            addr, size = int(args[0], 16), int(args[1], 16)
            data = self._ram(addr, size)
            self.say(f"crc32 for {addr:08x} ... {addr + size - 1:08x} ==> "
                     f"{zlib.crc32(data) & 0xFFFFFFFF:08x}\r\n")
        elif cmd in ("loady", "loadx"):
            addr = int(args[0], 16) if args else int(self.env.get("loadaddr", "0x40200000"), 16)
            kind = "ymodem" if cmd == "loady" else "xmodem"
            self.say(f"## Ready for binary ({kind}) download to 0x{addr:08X} at 115200 bps...\r\n")
            self.state = "rx"
            self.rx = _Receiver(self, addr, cmd == "loady")
            self.rx.begin()   # type: ignore[attr-defined]
        elif cmd == "bdinfo":
            self.say(f"arch_number = 0x00000000\r\nboot_params = 0x00000000\r\n"
                     f"DRAM bank   = 0x00000000\r\n-> start    = 0x{DRAM[0]:08x}\r\n"
                     f"-> size     = 0x{DRAM[1]:08x}\r\nrelocaddr   = 0x{RELOC:08x}\r\n"
                     f"reloc off   = 0x1fe00000\r\nsp start    = 0x{SP:08x}\r\n")
        elif cmd == "reset":
            self.say("resetting ...\r\n")
            self.state = "off"
            asyncio.get_running_loop().call_later(self.tick, self.power_on)
        elif cmd == "boot":
            self.say("Starting kernel ...\r\n")
        elif cmd == "run":
            for name in args:
                for sub in self._commands(self.env.get(name, "")):
                    self._run(sub)
        elif cmd == "sleep":   # (silent, polls for Ctrl-C only: as sf erase, mmc write)
            self.state = "busy"
            asyncio.get_running_loop().call_later(float(args[0]) if args else 1.0,
                                                  self._slept)

    def _slept(self) -> None:
        if self.state == "busy":
            self.state = "prompt"
            self.say(self.prompt)

    def _saved(self) -> None:
        if self.state == "saving":
            self.say(self.save_answer or "OK\r\n")
            self.state = "prompt"
            pending, self.pending = self.pending, []
            for part in pending:
                if part:
                    self.rc = 0
                    self._run(part)
                    if self.rc:
                        break
            self.say(self.prompt)

    def _ram(self, addr: int, size: int) -> bytes:
        out = bytearray(size)
        for base, data in self.ram.items():
            for i in range(max(addr, base), min(addr + size, base + len(data))):
                out[i - addr] = data[i - base]
        return bytes(out)

    def _env(self, args: list[str]) -> None:
        sub = args[0] if args else ""
        if sub == "import" and "env import" not in self.missing:
            flags = [a for a in args[1:] if a.startswith("-")]
            rest = [a for a in args[1:] if not a.startswith("-")]
            addr, size = int(rest[0], 16), int(rest[1], 16)
            text = self._ram(addr, size).split(b"\0", 1)[0].decode("utf-8", "replace")
            if "-d" in flags:
                self.env = {k: v for k, v in self.env.items() if k in self.write_once}
            ok = True
            for line in text.split("\n"):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                name, _eq, raw = line.lstrip().partition("=")
                value, i = "", 0
                while i < len(raw):
                    if raw[i] == "\\" and i + 1 < len(raw):
                        i += 1
                    value += raw[i]
                    i += 1
                if not self._set(name, value, quiet=True):
                    self.say(f'himport_r: can\'t insert "{name}={value}" into hash table\r\n')
                    ok = ok and name in self.write_once
            if not ok:
                self.say("## Error: Environment import failed: errno = 12\r\n")
        elif sub == "default" and self.env_default:
            force = "-f" in args
            if self.env_default == "-a" and "-a" not in args:
                raise _Usage("Usage:\r\nenv default [-f] -a\r\n")
            if self.env_default == "-f" and not force:
                raise _Usage("Usage:\r\nenv default -f\r\n")
            # (as U-Boot 2025.01 does: write-once variables go too, with or without -f)
            self.env = dict(self.defaults)
            self.say("## Resetting to default environment\r\n")
        elif sub == "delete":
            for name in [a for a in args[1:] if not a.startswith("-")]:
                self._set(name, "", force="-f" in args)
        else:
            self.say(f"Unknown command 'env {sub}' - try 'help env'\r\n")

    def rx_done(self, addr: int, data: bytes, padded: int) -> None:
        self.ram[addr] = data
        size = padded
        self.env["filesize"] = f"{size:x}"
        self.say(f"## Total Size      = 0x{size:08x} = {size} Bytes\r\n")
        self.state = "prompt"
        self.rx = None
        self.say(self.prompt)

    # ---------------- the Linux shell
    def _shell(self, line: str) -> None:
        self.commands_run.append(line)
        m = re.match(r"cat > (\S+) <<'(\S+)'$", line)
        b = re.match(r"\(umask 077; base64 -d > (\S+)\) <<'(\S+)'$", line)
        if m or b:
            self.heredoc = (m.group(1) if m else "b64:" + b.group(1),
                            (m or b).group(2), [])
            self.state = "heredoc"
            self.say("> ")
            return
        out = []
        for part in [p.strip() for p in line.split(";")]:
            if not part:
                continue
            out.append(self._sh(part.replace("$?", str(self.rc))))
            if self.state != "shell":
                return
        self.say("".join(out))
        self.say("# ")

    def _sh(self, cmd: str) -> str:
        argv = cmd.split()
        name = argv[0]
        self.rc = 0
        if name == "echo":
            return " ".join(argv[1:]).replace('"', "") + "\r\n"
        if name == "command" and argv[1:2] == ["-v"]:
            found = [a for a in argv[2:] if a in ("fw_printenv", "fw_setenv", "base64",
                                                  "cksum")]
            self.rc = 0 if len(found) == len(argv[2:]) else 1
            return "".join(f"/usr/bin/{a}\r\n" for a in found)
        if name == "fw_printenv":
            if self.bad_crc:
                return "Warning: Bad CRC, using default environment\r\n" + "".join(
                    f"{k}={v}\r\n" for k, v in sorted(self.tool_defaults.items()))
            return "".join(f"{k}={v}\r\n" for k, v in sorted(self.stored.items()))
        if name == "fw_setenv" and argv[1:2] == ["-s"]:
            text = self.files.get(argv[2])
            if text is None:
                self.rc = 1
                return f"fw_setenv: {argv[2]}: No such file\r\n"
            if self.bad_crc:   # (writes onto the tools' default)
                self.stored, self.bad_crc = dict(self.tool_defaults), False
            for ln in text.splitlines():
                k, _sp, v = ln.partition(" ")
                if v.strip() == "":
                    self.stored.pop(k, None)
                else:
                    self.stored[k] = v.lstrip(" \t")
            self.env = dict(self.stored)
            self.saves += 1
            return ""
        if name == "cksum":
            text = self.files.get(argv[1])
            if text is None:
                self.rc = 1
                return f"cksum: {argv[1]}: No such file or directory\r\n"
            data = text.encode("utf-8")
            from ser2netweb.bootenv.envtext import posix_cksum
            return f"{posix_cksum(data)} {len(data)} {argv[1]}\r\n"
        if name == "rm":
            self.files.pop(argv[-1], None)
            return ""
        if name == "exit":
            self.state = "login"
            self.say("\r\nboard login: ")
            return ""
        if name == "reboot":
            self.say("reboot: Restarting system\r\n")
            self.state = "off"
            asyncio.get_running_loop().call_later(self.tick, self.power_on)
            return ""
        self.rc = 127
        return f"-sh: {name}: not found\r\n"


class _Usage(Exception):
    pass


class _Receiver:
    """loady (YMODEM) / loadx (XMODEM) with CRC-16 into the simulator's RAM."""

    def __init__(self, sim: UBootSim, addr: int, ymodem: bool) -> None:
        self.sim, self.addr, self.ymodem = sim, addr, ymodem
        self.buf = bytearray()
        self.data = bytearray()
        self.size: int | None = None
        self.expect = 0 if ymodem else 1
        self.started = False
        self.eots = 0
        self.done = False
        self.after_file = False
        self.task: asyncio.Task | None = None

    def begin(self) -> None:
        self.task = asyncio.ensure_future(self._poke())

    async def _poke(self) -> None:
        while not self.started and not self.done and self.sim.rx is self:
            self.sim.say(b"C")
            await asyncio.sleep(0.1)

    def _ack(self, *b: int) -> None:
        self.sim.say(bytes(b))

    def on_bytes(self, data: bytes) -> None:
        self.buf += data
        while self.buf and not self.done:
            b = self.buf[0]
            if b == CAN:
                if self.buf[:3] == bytes([CAN]) * 3:   # (xyzModem_CAN_COUNT)
                    self.done = True
                    if self.task is not None:
                        self.task.cancel()
                    self.sim.say("\r\n## Binary download aborted\r\n")
                    self.sim.state = "prompt"
                    self.sim.rx = None
                    self.sim.say(self.sim.prompt)
                return
            if b == EOT:
                del self.buf[0]
                self.eots += 1
                if self.ymodem and self.eots == 1:
                    self._ack(NAK)
                    continue
                self._ack(ACK)
                if self.ymodem:
                    self.after_file = True
                    self.expect = 0
                    self._ack(ord("C"))
                else:
                    self._finish(len(self.data))
                continue
            if b not in (SOH, STX):
                del self.buf[0]
                continue
            n = 1024 if b == STX else 128
            if len(self.buf) < 3 + n + 2:
                return
            pkt = bytes(self.buf[:3 + n + 2])
            del self.buf[:3 + n + 2]
            seq, inv, payload = pkt[1], pkt[2], pkt[3:3 + n]
            if seq != 0xFF - inv or binascii.crc_hqx(payload, 0) != int.from_bytes(pkt[-2:], "big"):
                self._ack(NAK)
                continue
            self.started = True
            if self.ymodem and seq == 0 and self.expect == 0:
                if self.after_file:   # the batch's end
                    self._ack(ACK)
                    self._finish(self.size or len(self.data))
                    return
                head = payload.split(b"\0")
                fields = head[1].split(b" ") if len(head) > 1 else [b"0"]
                self.size = int(fields[0] or b"0")
                self.expect = 1
                self._ack(ACK, ord("C"))
                continue
            if seq == (self.expect & 0xFF):
                self.data += payload
                self.expect += 1
            self._ack(ACK)

    def _finish(self, padded: int) -> None:
        self.done = True
        if self.task is not None:
            self.task.cancel()
        data = bytes(self.data[:self.size]) if self.size is not None else bytes(self.data)
        loop = asyncio.get_running_loop()
        loop.call_later(0.02, self.sim.rx_done, self.addr, data,
                        len(data) if self.ymodem else padded)


# ------------------------------------------------------------------ transports
class PtySim:
    """The simulator on a pseudo-terminal: `path` is the serial port a mapping opens."""

    def __init__(self, sim: UBootSim) -> None:
        self.sim = sim
        self.master = self.slave = -1
        self.path = ""

    async def start(self, boot: bool = True) -> "PtySim":
        import tty
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        os.set_blocking(self.master, False)
        loop = asyncio.get_running_loop()
        loop.add_reader(self.master, self._read)
        self.sim.out = self._write
        if boot:
            self.sim.power_on()
        return self

    def _read(self) -> None:
        try:
            data = os.read(self.master, 4096)
        except OSError:
            return
        if data:
            self.sim.feed(data)

    def _write(self, data: bytes) -> None:
        self._pending = getattr(self, "_pending", bytearray())
        self._pending += data
        self._flush()

    def _flush(self) -> None:
        loop = asyncio.get_running_loop()
        while self._pending:
            try:
                n = os.write(self.master, self._pending)
            except BlockingIOError:   # (the PTY is full: the rest when it drains)
                loop.add_writer(self.master, self._flush)
                return
            except OSError:
                self._pending.clear()
                break
            del self._pending[:n]
        with contextlib.suppress(Exception):
            loop.remove_writer(self.master)

    def close(self, loop=None) -> None:
        if self.sim._task is not None:
            self.sim._task.cancel()
        rx = self.sim.rx
        if rx is not None and getattr(rx, "task", None) is not None:
            rx.task.cancel()
        with contextlib.suppress(Exception):
            (loop or asyncio.get_running_loop()).remove_reader(self.master)
        with contextlib.suppress(Exception):
            (loop or asyncio.get_running_loop()).remove_writer(self.master)
        for fd in (self.master, self.slave):
            with contextlib.suppress(OSError):
                os.close(fd)


def device_sim(sim: UBootSim):
    """The simulator as a tests/_device.py FakeDevice (in-process, any OS); a DTR or RTS
    pulse (the port's lines going inactive after active) resets it."""
    from tests._device import FakeDevice, FakeSerial

    class LineSerial(FakeSerial):
        def __setattr__(self, name, value):
            old = self.__dict__.get(name)
            object.__setattr__(self, name, value)
            if name in ("dtr", "rts") and old is True and value is False:
                sim.state = "off"
                asyncio.get_running_loop().call_later(sim.tick, sim.power_on)

    class Dev(FakeDevice):
        async def _serve(self, reader, writer):
            self._ends.append(writer)
            sim.out = writer.write
            if sim.state == "off":
                sim.power_on()
            with contextlib.suppress(ConnectionError, OSError):
                while data := await reader.read(4096):
                    self.heard += data
                    sim.feed(data)
            with contextlib.suppress(ValueError):
                self._ends.remove(writer)
            writer.close()

        async def open(self, settings):
            r, w, _ser, port = await super().open(settings)
            return r, w, LineSerial(), port

    return Dev()


def matches(name: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)
