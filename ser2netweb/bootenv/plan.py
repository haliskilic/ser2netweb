"""What an apply does, worked out before anything is written: from the wanted variables
(a profile with its values filled in, or a file's), the mode, the board's environment as
it was read (the backup) and what the probe found.

    plan = make_plan(wanted, "merge", board, probe, options, ...)
    if plan.problems: ...       # refused before anything is written (code, text)
    plan.method                 # A, B or C
    plan.sets / plan.deletes    # what goes to the board
    verify(plan, after)         # the read-back: [] when the board holds what it should

Modes:
  merge    only the listed variables change (an empty value deletes one);
  exact    the board ends with the listed variables only: the others are deleted, except
           the protected ones and those U-Boot sets while it runs (volatile);
  factory  the default environment first (`env default -a`; with force `-f -a`), then the
           listed variables on top.
Protected variables (ethaddr, eth*addr, serial# and the profile's own) keep the board's
value in every mode: they are read before and written back after (a factory reset may
have cleared them). A listed value for one the board lacks is written (a first set: a
new board's MAC address); one that differs from the board's is not, with a warning,
unless the job is forced (an admin's flag: `setenv -f`).

Methods (auto, unless the profile or the request fixes one):
  A  loady (YMODEM; loadx = XMODEM when loady is missing) of the text `env import -t`
     reads to the RAM address, `crc32` of it checked against ours, `env import -t <addr>
     <true size>`; needs env import and a RAM address inside the DRAM the probe found and
     below U-Boot's own (relocaddr, the stack) with a margin;
  B  `setenv` a line each, escaped for the parser (escape.py), paced and echo-checked;
     works on any U-Boot, but not for every value (a single quote, a line too long);
  C  the board runs Linux: the script `fw_setenv -s` reads, through the console.
Auto takes A when the board can, else B; a board that runs Linux takes C.

Pure: no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from . import envtext
from .envtext import matches
from .escape import Unescapable, custom_value, setenv_line
from .profile import DEFAULT_VOLATILE

RAM_MARGIN = 1024 * 1024        # between the data and U-Boot's own memory
# when the profile keeps the default ${loadaddr} and the board has none, these are tried
# (distro boot's variables, set on most boards)
ADDR_FALLBACKS = ("kernel_addr_r", "scriptaddr", "pxefile_addr_r")
MALLOC_GUESS = 64 * 1024 * 1024  # below relocaddr when bdinfo has no stack pointer
SIZE_MARGIN = 16                # bytes kept free in the environment
LINUX_LINE_MAX = 4000           # a terminal's line (canonical mode takes 4095)
# what U-Boot refuses to delete (its environment callbacks: "Baudrate may not be deleted",
# "Can't delete stdin"): an exact apply leaves them
UNDELETABLE = ("baudrate", "stdin", "stdout", "stderr", "ver")
# what a job's own commands set on the board (loady, loadx): volatile whatever the profile
# lists
JOB_SETS = ("filesize", "fileaddr")


@dataclass
class Probe:
    """What the probe found on the board (device.py)."""
    mode: str = "uboot"            # uboot, linux, custom
    prompt: str = ""
    version: str = ""
    year: Optional[int] = None     # U-Boot's version year (2016.01 -> 2016)
    commands: list[str] = field(default_factory=list)
    env_import: bool = False
    env_default: str = ""          # "-a" (env default -a), "-f" (only env default -f), ""
    env_delete: bool = False
    setenv_force: bool = False
    parser: str = "unknown"        # hush, simple, unknown
    size: Optional[tuple[int, int]] = None
    dram: list[tuple[int, int]] = field(default_factory=list)
    relocaddr: Optional[int] = None
    sp: Optional[int] = None
    fw_tools: bool = False         # Linux: fw_printenv and fw_setenv
    binary: bool = True            # the port's settings carry a binary transfer (8 bits,
    #                                no XON/XOFF): method A

    def has(self, command: str) -> bool:
        return command in self.commands

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "prompt": self.prompt, "version": self.version,
                "commands": sorted(c for c in self.commands if c in INTERESTING),
                "env_import": self.env_import, "env_default": self.env_default,
                "env_delete": self.env_delete, "setenv_force": self.setenv_force,
                "parser": self.parser,
                "size": list(self.size) if self.size else None,
                "dram": [[hex(a), hex(b)] for a, b in self.dram],
                "relocaddr": hex(self.relocaddr) if self.relocaddr is not None else None,
                "sp": hex(self.sp) if self.sp is not None else None,
                "fw_tools": self.fw_tools}


INTERESTING = ("env", "printenv", "setenv", "saveenv", "loady", "loadx", "crc32", "bdinfo",
               "reset", "version", "help", "echo")


@dataclass
class Plan:
    mode: str
    method: str = ""
    sets: dict[str, str] = field(default_factory=dict)          # name -> value
    deletes: list[str] = field(default_factory=list)
    protected: dict[str, str] = field(default_factory=dict)     # the board's, kept
    protected_sets: dict[str, str] = field(default_factory=dict)  # written (first / forced)
    expected: dict[str, Optional[str]] = field(default_factory=dict)  # None: absent
    wanted: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    problems: list[tuple[str, str]] = field(default_factory=list)   # (code, text)
    ram_addr: Optional[int] = None
    import_data: bytes = b""
    lines: list[tuple[str, str]] = field(default_factory=list)   # B: (name, command)
    size_after: Optional[int] = None
    force: bool = False
    volatile: list[str] = field(default_factory=list)
    protected_names: list[str] = field(default_factory=list)
    # the protected variables written after the write (a factory reset's write-back of all
    # of them, first sets, forced changes): by setenv lines, or (what a line can't carry)
    # by an import
    restore: dict[str, str] = field(default_factory=dict)
    restore_lines: list[tuple[str, str]] = field(default_factory=list)
    restore_import: dict[str, str] = field(default_factory=dict)
    # the whole environment wanted after (merge, exact; None for factory: its defaults are
    # not known before): what the read-back before saveenv must find, every variable
    intended: Optional[dict[str, str]] = None
    unwritable: set[str] = field(default_factory=set)

    def problem(self, code: str, text: str) -> None:
        self.problems.append((code, text))

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "method": self.method, "sets": dict(self.sets),
                "deletes": list(self.deletes), "protected": dict(self.protected),
                "protected_sets": dict(self.protected_sets), "warnings": list(self.warnings),
                "problems": [{"code": c, "detail": t} for c, t in self.problems],
                "ram_addr": hex(self.ram_addr) if self.ram_addr is not None else None,
                "import_bytes": len(self.import_data), "size_after": self.size_after,
                "force": self.force}


def volatile_of(options: dict[str, Any]) -> list[str]:
    """The profile's volatile names and those a job's own commands set (JOB_SETS)."""
    names = list(options.get("volatile") or [])
    return names + [n for n in JOB_SETS if n not in names]


def left_by_exact(name: str, volatile: list[str]) -> bool:
    """A variable an exact apply leaves on the board by design: one U-Boot refuses to
    delete, a volatile one, one whose name can't be named on a command line."""
    return name in UNDELETABLE or matches(name, volatile) or not envtext.safe_name(name)


def differences(wanted: dict[str, str], mode: str, board: dict[str, str],
                options: dict[str, Any]) -> list[dict[str, Any]]:
    """How the board's variables differ from what an apply of `wanted` in `mode` leaves
    (envtext.diff's shape): the variables it writes or deletes, and for an exact one those
    it would delete — not the ones it leaves by design, nor the protected and U-Boot's
    runtime ones."""
    protected = options.get("protected") or []
    names = list(wanted)
    if mode == "exact":
        volatile = volatile_of(options)
        names += [k for k in board if k not in wanted and not left_by_exact(k, volatile)]
    return [x for x in envtext.diff(board, wanted, names=names, ignore=DEFAULT_VOLATILE)
            if not matches(x["name"], protected)]


def resolve_addr(text: str, board: dict[str, str]) -> Optional[int]:
    """A RAM address as written (hex, or ${variable} / $variable of the board)."""
    text = text.strip()
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", text)
    if m:
        text = board.get(m.group(1), "").strip()
        if not text:
            return None
    try:
        return int(text, 16)
    except ValueError:
        return None


def ram_check(addr: Optional[int], size: int, probe: Probe) -> str:
    """Why the RAM address is not safe for `size` bytes ("" when it is)."""
    if addr is None:
        return "no RAM address: the board's ${loadaddr} is not set; set one in the profile"
    end = addr + max(size, 1)
    if probe.dram and not any(start <= addr and end <= start + length
                              for start, length in probe.dram):
        banks = ", ".join(f"{hex(s)}-{hex(s + n - 1)}" for s, n in probe.dram)
        return f"the RAM address {hex(addr)} is not inside the board's DRAM ({banks})"
    top = probe.sp if probe.sp is not None else (
        probe.relocaddr - MALLOC_GUESS - (probe.size[1] if probe.size else 0)
        if probe.relocaddr is not None else None)
    if top is not None and end + RAM_MARGIN > top:
        return (f"the RAM address {hex(addr)} is too close to U-Boot's own memory (below "
                f"{hex(top)} with a 1 MiB margin)")
    return ""


def _encodes(value: str, encoding: str) -> bool:
    try:
        value.encode(encoding)
    except UnicodeError:
        return False
    return True


def make_plan(wanted: dict[str, str], mode: str, board: dict[str, str], probe: Probe,
              options: dict[str, Any], *, method: str = "auto", ram_addr: str = "",
              force: bool = False, expect: Optional[dict[str, str]] = None,
              multiline: frozenset[str] | set[str] = frozenset(), encoding: str = "utf-8",
              custom: Optional[dict[str, Any]] = None, default_shown: bool = False) -> Plan:
    """The plan (module docstring). `wanted`: the variables with their values filled in;
    `board`: the environment read before; `multiline`: the board's variables that can't be
    written back (a value over several lines or with a control character, a name a command
    line would read); `custom`: a custom profile's templates; `default_shown`: Linux's
    fw_printenv showed its default environment (bad CRC, a wrong fw_env.config)."""
    plan = Plan(mode=mode, force=force, wanted=dict(wanted), unwritable=set(multiline))
    protected_pats = list(options.get("protected") or [])
    plan.protected_names = protected_pats
    plan.volatile = volatile_of(options)
    # ---- identity
    for key, value in (expect or {}).items():
        have = board.get(key)
        if have != value:
            plan.problem("identity", f"the board's {key} is {have!r}, not {value!r}: "
                                     "another board is connected")
    # ---- values
    for name, value in wanted.items():
        if not envtext.safe_name(name):
            plan.problem("invalid", f"{name!r} is no variable name that can be written (only "
                                    "letters, digits and _ . : / + @ % , # -, not a - or # "
                                    "first)")
        elif "\n" in value or "\r" in value:
            plan.problem("multiline", f"{name}: the value spans several lines, which can't "
                                      "be written through the console")
        elif envtext.has_control(value):
            plan.problem("invalid", f"{name}: the value holds a control character (Ctrl-C, "
                                    "Esc, ...), which is never sent to a board")
        elif board.get(name) != value or mode == "factory":
            if envtext.UNDECODED in value:
                plan.problem("invalid", f"{name}: the value holds a character that could "
                                        "not be decoded when it was read: writing it would "
                                        "change it")
            elif not _encodes(value, encoding):
                plan.problem("invalid", f"{name}: the value has characters the mapping's "
                                        f"console encoding ({encoding}) can't carry")
    plan.protected = {k: v for k, v in board.items() if matches(k, protected_pats)}
    for name, value in wanted.items():
        if matches(name, protected_pats):
            if name in board:
                if value == board[name]:
                    continue
                if force and value != "":
                    plan.protected_sets[name] = value
                else:
                    plan.warnings.append(f"{name} is protected: the board's value "
                                         f"{board[name]!r} is kept")
            elif value != "":
                plan.protected_sets[name] = value   # a first set
            continue
        if value == "":
            if name in board or mode == "factory":
                plan.deletes.append(name)
            continue
        if mode != "factory" and board.get(name) == value:
            continue   # (already so)
        plan.sets[name] = value
    if mode == "exact":
        for name in board:
            if name not in wanted and not matches(name, protected_pats) \
                    and not matches(name, plan.volatile) and name not in UNDELETABLE:
                if envtext.safe_name(name):
                    plan.deletes.append(name)
                else:
                    plan.warnings.append(f"{name!r} is left: its name can't be named on a "
                                         "command line")
    if plan.sets.get("baudrate", board.get("baudrate")) != board.get("baudrate") \
            or "baudrate" in plan.deletes:
        if not force:
            plan.problem("baudrate", "the profile changes baudrate: U-Boot switches its "
                                     "console's speed at once and the job loses the board "
                                     "(an admin can force it, then change the mapping's baud "
                                     "rate)")
    elif mode == "factory":
        plan.warnings.append("a factory reset sets the default baudrate: if it differs from "
                             "the mapping's, the board stops answering")
    if mode == "factory" and any(k.startswith(".") for k in board):
        plan.warnings.append("a factory reset deletes the variables whose name starts with "
                             "“.” (" + ", ".join(sorted(k for k in board
                                                        if k.startswith("."))[:5])
                             + "): they are in the backup snapshot")
    for name in plan.sets:
        if name in multiline:
            plan.warnings.append(f"{name}: the board's value spans lines; it is replaced")
    # ---- expected after
    for name, value in wanted.items():
        if not matches(name, protected_pats):
            plan.expected[name] = value if value != "" else None
    for name in plan.deletes:
        plan.expected[name] = None
    for name, value in plan.protected.items():
        plan.expected[name] = plan.protected_sets.get(name, value)
    for name, value in plan.protected_sets.items():
        plan.expected[name] = value
    # ---- the environment's size, and all of it as wanted after
    if mode != "factory":
        after = dict(board)
        for name in plan.deletes:
            after.pop(name, None)
        after.update(plan.sets)
        after.update(plan.protected_sets)
        plan.intended = after
        plan.size_after = envtext.env_bytes(after, encoding)
        if probe.size is not None and plan.size_after > probe.size[1] - SIZE_MARGIN:
            plan.problem("overflow", f"the environment would take {plan.size_after} bytes; "
                                     f"the board's holds {probe.size[1]}: nothing was "
                                     "written")
    elif probe.size is None:
        plan.warnings.append("the size of the default environment is not known before")
    # ---- the method
    _method(plan, probe, options, method, ram_addr, board, encoding, custom)
    if default_shown and plan.method == "C" and not force:
        plan.problem("default_env", "fw_printenv shows a default environment (bad CRC, or "
                                    "fw_env.config points elsewhere): fw_setenv would replace "
                                    "the board's real environment with it (an admin can "
                                    "force it)")
    _restore(plan, probe, options, encoding, custom)
    return plan


def _restore(plan: Plan, probe: Probe, options: dict[str, Any], encoding: str,
             custom: Optional[dict[str, Any]]) -> None:
    """What is written back after the write (Plan.restore), checked before anything is
    written: a value a setenv line can't carry goes by an import when method A can be
    used, else the plan is refused."""
    plan.restore = dict(plan.protected) if plan.mode == "factory" else {}
    plan.restore.update(plan.protected_sets)
    if probe.mode == "linux" or not plan.restore:
        return   # (C writes them with the script)
    parser = probe.parser if probe.parser in ("hush", "simple") else "simple"
    line_max = max(int(options.get("line_max") or 256), 64)
    for name, value in plan.restore.items():
        if name in plan.unwritable:
            plan.problem("unescapable", f"{name} (protected): the board's value can't be "
                                        "written back (several lines, a control "
                                        "character, or bytes the console's encoding can't "
                                        "decode)")
            continue
        try:
            if custom is not None:
                template = custom["set"]
                line = template.replace("{name}", name).replace(
                    "{value}", custom_value(value, custom.get("quote", "none")))
            else:
                line = setenv_line(name, value, parser, force=plan.force and probe.setenv_force,
                                   line_max=line_max, max_args=int(options.get("max_args") or 16),
                                   encoding=encoding)
            plan.restore_lines.append((name, line))
        except Unescapable as e:
            if custom is None and plan.ram_addr is not None and probe.env_import and \
                    probe.binary and (probe.has("loady") or probe.has("loadx")):
                plan.restore_import[name] = value
            else:
                plan.problem("unescapable", f"{name} (protected) could not be written back: "
                                            f"{e}")


def _lines(plan: Plan, probe: Probe, options: dict[str, Any], encoding: str,
           custom: Optional[dict[str, Any]]) -> dict[str, str]:
    """B's command lines (plan.lines); {name: why} of the values B can't write."""
    bad: dict[str, str] = {}
    lines: list[tuple[str, str]] = []
    line_max = int(options.get("line_max") or 256)
    max_args = int(options.get("max_args") or 16)
    parser = probe.parser if probe.parser in ("hush", "simple") else "simple"
    todo = list(plan.sets.items()) + [(k, "") for k in plan.deletes]
    for name, value in todo:
        try:
            if custom is not None:
                template = custom["set"] if value != "" else custom["delete"]
                if not template:
                    raise Unescapable("the profile has no delete template")
                line = template.replace("{name}", name).replace(
                    "{value}", custom_value(value, custom.get("quote", "none")))
                if len(line.encode(encoding, "replace")) > line_max - 1:
                    raise Unescapable("the line is longer than the profile's line limit")
            else:
                line = setenv_line(name, value, parser, line_max=line_max,
                                   max_args=max_args, encoding=encoding)
            lines.append((name, line))
        except Unescapable as e:
            bad[name] = str(e)
    plan.lines = lines
    return bad


def _method(plan: Plan, probe: Probe, options: dict[str, Any], method: str, ram_addr: str,
            board: dict[str, str], encoding: str, custom: Optional[dict[str, Any]]) -> None:
    wanted_method = method if method and method != "auto" else (options.get("method") or "auto")
    if plan.force and plan.protected_sets and any(k in board for k in plan.protected_sets) \
            and probe.mode == "uboot" and not probe.setenv_force:
        plan.problem("unsupported", "this U-Boot's setenv has no -f: a protected variable "
                                    "can't be changed")
    if plan.mode == "factory":
        if probe.mode == "linux":
            plan.problem("unsupported", "fw_setenv has no default environment: a factory "
                                        "reset needs the board in its bootloader")
        elif custom is not None and not custom.get("factory"):
            plan.problem("unsupported", "the profile has no factory template")
        elif custom is None and probe.env_default != "-a" and not (
                probe.env_default == "-f" and plan.force):
            plan.problem("unsupported", "this U-Boot has no `env default -a`"
                         + (" (only `env default -f`: run it forced)"
                            if probe.env_default == "-f" else ""))
    if probe.mode == "linux":
        if wanted_method not in ("auto", "C"):
            plan.problem("unsupported", f"the board runs Linux: method {wanted_method} needs "
                                        "its bootloader's prompt")
        if not probe.fw_tools:
            plan.problem("unsupported", "the board runs Linux without fw_printenv / "
                                        "fw_setenv (u-boot-tools / libubootenv)")
        plan.method = "C"
        for name, value in {**plan.sets, **plan.protected_sets}.items():
            if "\t" in value:
                plan.problem("unescapable", f"{name}: fw_setenv's script reads a tab as the "
                                            "end of the name")
            if value != value.lstrip(" \t"):
                plan.problem("unescapable", f"{name}: fw_setenv drops a value's leading "
                                            "blanks")
            if len(name) + len(value.encode(encoding, "replace")) + 2 > LINUX_LINE_MAX:
                plan.problem("unescapable", f"{name}: the line is longer than a terminal "
                                            "takes")
        return
    if custom is not None:
        if wanted_method not in ("auto", "B"):
            plan.problem("unsupported", "a custom profile writes with its templates "
                                        "(method B)")
        plan.method = "B"
        for name, why in _lines(plan, probe, options, encoding, custom).items():
            plan.problem("unescapable", f"{name}: {why}")
        return
    if wanted_method == "C":
        plan.problem("unsupported", "method C needs the board running Linux; it is in "
                                    "U-Boot")
        return
    bad = _lines(plan, probe, options, encoding, None)
    imported = {**plan.sets, **{k: "" for k in plan.deletes}}
    if all(_encodes(v, encoding) for v in imported.values()):   # (else a problem: make_plan)
        plan.import_data = envtext.import_text(imported, encoding)
    why_a = fallback = ""
    if not probe.binary:
        why_a = ("the serial port's settings lose bytes of a binary transfer (XON/XOFF flow "
                 "control or fewer than 8 data bits)")
    elif not probe.env_import:
        why_a = "this U-Boot has no `env import`"
    elif not (probe.has("loady") or probe.has("loadx")):
        why_a = "this U-Boot has neither loady nor loadx"
    else:
        wanted_addr = ram_addr or options.get("ram_addr") or "${loadaddr}"
        literal = bool(re.fullmatch(r"(0x)?[0-9A-Fa-f]+", wanted_addr.strip()))
        plan.ram_addr = resolve_addr(wanted_addr, board)
        if plan.ram_addr is None and wanted_addr == "${loadaddr}":
            for name in ADDR_FALLBACKS:
                plan.ram_addr = resolve_addr("${%s}" % name, board)
                if plan.ram_addr is not None:
                    fallback = (f"the board has no ${{loadaddr}}: method A uses ${{{name}}} "
                                f"({hex(plan.ram_addr)})")
                    break
        why_a = ram_check(plan.ram_addr, len(plan.import_data), probe)
        if not why_a and not probe.dram and not literal:
            why_a = ("the board's DRAM is not known (no bdinfo) and the RAM address comes "
                     "from its own variables: an admin sets an address in the profile")
        if why_a:
            plan.ram_addr = None
    if not imported:
        plan.method = "B"   # (nothing but protected variables, if any)
    elif wanted_method == "A":
        if why_a:
            plan.problem("unsupported", f"method A: {why_a}")
        plan.method = "A"
    elif wanted_method == "B":
        for name, why in bad.items():
            plan.problem("unescapable", f"{name}: {why}")
        plan.method = "B"
    elif not why_a:
        plan.method = "A"
    else:
        plan.method = "B"
        if bad:
            plan.warnings.append(f"method A can't be used: {why_a}")
            for name, why in bad.items():
                plan.problem("unescapable", f"{name}: {why}")
    if fallback and plan.method == "A":
        plan.warnings.append(fallback)


def verify(plan: Plan, after: dict[str, str]) -> list[dict[str, Any]]:
    """What the board holds that it should not (the read-back): [{"name", "want", "have"}];
    an exact apply also lists what is left over (not a name it leaves by design: one that
    can't be named on a command line, such as a hidden ".name")."""
    out = []
    for name, want in plan.expected.items():
        have = after.get(name)
        if have != want:
            out.append({"name": name, "want": want, "have": have})
    if plan.mode == "exact":
        for name, have in after.items():
            if name not in plan.expected and not matches(name, plan.protected_names) \
                    and not left_by_exact(name, plan.volatile):
                out.append({"name": name, "want": None, "have": have})
    return out
