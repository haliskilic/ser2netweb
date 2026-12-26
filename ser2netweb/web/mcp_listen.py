"""What a device answers, as an assistant needs it (3.14.0; the acting tools, web/mcp_act.py).

    ear = Ear("utf-8")                      # runner.add_monitor(ear)
    here = ear.spot()                       # (then the command is sent)
    why = await listen(ear, Ends(text="=> "), here, Echo("printenv", here), until)
    ear.shown(8192, nonce)                  # (the text, how many characters were left out)

A console's answer is no message with an end: it comes in pieces, the command that was typed
comes back first (the echo), and the prompt at its end has no line feed. listen() waits for one
of:
  * a text or a regular expression (Ends.text, Ends.regex) in the output as the assistant reads
    it (without escape sequences). It doesn't count inside the echo of the command, nor in what
    the device still had to say before it (the prompt of the command before): what comes after
    the echo counts, and a match without any echo only once it is clear that none comes. The
    rest of the line it stands in is read too;
  * a prompt (Ends.prompt): the device is quiet and its last line, without a line feed, looks
    like a prompt, a login, a password question, a pager or a yes-or-no question (standing());
  * silence (Ends.quiet_s) after it said something; with Ends.prompt the echo alone is not
    something: the command is still running;
  * the time, or the port or the mapping going away.

Only regular expressions of our own run here; the caller's go to the console's regex worker
(sequences/regexwork.py). An Ear keeps the beginning and the end of what came, so a boot log
that is longer than an answer may be costs no more memory than KEEP."""
from __future__ import annotations

import asyncio
import codecs
import re
import time
from dataclasses import dataclass
from typing import NamedTuple, Optional

from .. import asyncwait
from ..sequences.regexwork import POOL
from .mcp import OUTPUT_MAX, clean

KEEP = 128 * 1024          # characters of the output's end kept (half of it at least)
HEAD = OUTPUT_MAX // 4     # ... and of its beginning
RAW_KEEP = OUTPUT_MAX // 3 + 1   # bytes from the beginning (the hexadecimal form)
OPEN_MAX = 256             # an escape sequence that hasn't ended is waited for up to this long
ECHO_LOOK = 8192           # the echo is looked for in this much output after the command
ECHO_MAX = 4096
ECHO_SURE = 3              # a shorter command is its echo only where the output begins
ECHO_WAIT_S = 1.0          # no echo this long after the command was sent: none comes (a busy
                           # device's prompt of the command before may be there long before) ...
ECHO_PAUSE_S = 0.5         # ... unless its beginning is there and it goes on within this
PROMPT_QUIET_S = 0.25      # a prompt is one when nothing follows it for this long
SETTLE_S, SETTLE_MAX_S = 0.15, 1.0   # after a match: the rest of its line
REGEX_BACK = 2048          # characters before the new ones a regular expression looks at
REGEX_EVERY_S = 0.05
CR_S = 0.1                 # a CR with nothing after it for this long is a line end


def _whole(text: str) -> int:
    """Up to where `text` can be cleaned: before a CR (its LF may follow) or an escape
    sequence at its end that hasn't come whole."""
    end = len(text)
    while end and text[end - 1] == "\r" and len(text) - end < OPEN_MAX:
        end -= 1
    at = text.rfind("\x1b", max(0, end - OPEN_MAX), end)
    return at if at >= 0 and _UNFINISHED.match(text, at, end) else end


_UNFINISHED = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|[\]PX^_][^\x07\x1b\x9c\n]*|[ -/]*)?\Z")


class Spot(NamedTuple):
    """A place in what an Ear gets: characters and bytes before it."""
    pos: int
    raw: int


class Ear:
    """A monitor on a line (MappingRunner.add_monitor): what the device sends while it is on."""

    def __init__(self, encoding: str = "utf-8") -> None:
        try:
            self._decoder = codecs.getincrementaldecoder(encoding)("replace")
        except LookupError:
            self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.came = asyncio.Event()
        self.gone = ""       # why nothing more comes: "port_lost", "stopped"
        self.clear()

    def clear(self) -> None:
        """Forget what came (it was there before the question)."""
        self._decoder.reset()
        self._open = ""      # (what _whole() left)
        self.head = ""
        self.text = ""       # clean (mcp.clean): what the assistant reads
        self.base = 0        # the position of text[0] in all that came
        self.raw = bytearray()
        self.count = 0       # bytes in all
        self.last = 0.0      # when something came last (monotonic; 0.0: nothing yet)

    # ---- the runner's side
    def feed(self, data: bytes) -> None:
        if not data:
            return
        self.last = time.monotonic()
        self.count += len(data)
        if len(self.raw) < RAW_KEEP:
            self.raw += data[:RAW_KEEP - len(self.raw)]
        text = self._open + self._decoder.decode(bytes(data))
        at = _whole(text)
        self._open = text[at:]
        self._add(clean(text[:at]))
        self.came.set()

    def _add(self, text: str) -> None:
        if len(self.head) < HEAD:
            self.head += text[:HEAD - len(self.head)]
        self.text += text
        if len(self.text) > KEEP:
            drop = len(self.text) - KEEP // 2
            self.text = self.text[drop:]
            self.base += drop

    def line_ended(self) -> None:
        """The CR at the end of what came is a line end of its own: no LF followed it."""
        if self._open and not self._open.strip("\r"):
            self._open = ""
            self._add("\n")

    def port_lost(self) -> None:
        self.gone = self.gone or "port_lost"
        self.came.set()

    def close(self) -> None:
        self.gone = self.gone or "stopped"
        self.came.set()

    # ---- what came
    @property
    def end(self) -> int:
        return self.base + len(self.text)

    def spot(self) -> Spot:
        return Spot(self.end, self.count)

    def since(self, pos: int) -> str:
        return self.text[max(0, pos - self.base):]

    def shown(self, limit: int, nonce: str) -> tuple[str, int]:
        """At most about `limit` characters: all of it, or its beginning and its end with a
        line between them that says how much is missing; and how much that is."""
        if self.end <= limit and not self.base:
            return clean(self.text), 0
        first = self.head[:limit // 4]
        last = self.text[-(limit - len(first)):]
        left = self.end - len(first) - len(last)
        return (f"{clean(first)}\n[{nonce} {left} characters left out here]\n{clean(last)}",
                left)


@dataclass(frozen=True)
class Ends:
    """What ends an answer, whichever comes first (module docstring)."""
    text: str = ""
    regex: str = ""
    quiet_s: float = 0.0
    prompt: bool = False


def _squash(text: str) -> str:
    return "".join(text.split())   # (a terminal breaks a long line where it likes)


class Echo:
    """The device's echo of the command line `line`, in what an Ear gets from `spot` on."""

    def __init__(self, line: str, spot: Spot, wait_s: float = ECHO_WAIT_S) -> None:
        self.want = _squash(line)[:ECHO_MAX]
        self.pos = spot.pos
        self.after = -1 if self.want else spot.pos   # the position after it (-1: not seen)
        self.until = time.monotonic() + wait_s
        self._full = False

    def look(self, ear: Ear) -> None:
        if self.after >= 0 or self._full or ear.base > self.pos:
            return
        text = ear.since(self.pos)[:ECHO_LOOK]
        self._full = len(text) == ECHO_LOOK
        at = _squash(text).find(self.want)
        if at < 0 or (at and len(self.want) < ECHO_SURE):
            return
        left = at + len(self.want)
        for i, c in enumerate(text):
            left -= not c.isspace()
            if not left:
                self.after = self.pos + i + 1
                return

    def settled(self, ear: Ear, now: float) -> bool:
        """The echo is there, or none comes any more."""
        if self.after >= 0:
            return True
        if now < self.until:
            return False
        return now - ear.last >= ECHO_PAUSE_S or not self._begun(ear)

    def _begun(self, ear: Ear) -> bool:
        """Is what came last the beginning of the echo?"""
        got = _squash(ear.since(max(self.pos, ear.end - 2 * ECHO_MAX)))
        at = got.rfind(self.want[:16])
        return (at >= 0 and self.want.startswith(got[at:])) or any(
            self.want.startswith(got[-n:])
            for n in range(1, min(len(got), len(self.want) - 1, 16) + 1))

    def damaged(self, ear: Ear) -> bool:
        """The device echoed the command's beginning and then something else: characters were
        lost on the way."""
        got = _squash(ear.since(self.pos)[:ECHO_LOOK])
        return self.after < 0 and len(self.want) >= 8 and self.want[:4] in got


# what a console's last line says when it waits, checked in this order. Each takes time in
# proportion to the line (at most STANDING characters)
STANDING = 200
_STANDING = (
    ("password", re.compile(r"(?i)pass(?:word|phrase|code)[^:]{0,60}:\s*$")),
    ("login", re.compile(r"(?i)(?:login|user ?name):\s*$")),
    ("pager", re.compile(r"(?i)--\s?more\s?--|\(END\)\s*$|press .{0,20}key to continue")),
    ("question", re.compile(r"(?i)[\[(]y(?:es)?/no?[\])]\s*[?:]?\s*$|\(yes/no[^)]{0,40}\)\?\s*$")),
    # one # $ or > at the end: after a word, "/ ", or alone ("=> ", ">> ", ">>> " too); not
    # the ##### of a transfer, nor its first ("Loading: #")
    ("prompt", re.compile(r"(?:^|[^\s:#$>]|[^\s:] |^>{1,2}|[^\s>]>)[#$>]\s{0,2}$")),
)


def standing(text: str) -> str:
    """What the device waits for, by the last line of its output: password, login, pager,
    question, prompt, or "" (nothing that is known, or the line has ended)."""
    line = text[max(text.rfind("\n") + 1, len(text) - STANDING):]
    if not line.strip():
        return ""
    return next((what for what, pattern in _STANDING if pattern.search(line)), "")


async def _found(ear: Ear, ends: Ends, pos: int) -> tuple[str, int]:
    """("wait_for" | "wait_regex" | "", the position after the match) from `pos` on."""
    if ends.text:
        at = ear.text.find(ends.text, max(0, pos - ear.base))
        if at >= 0:
            return "wait_for", ear.base + at + len(ends.text)
    if ends.regex:
        # (from the beginning of the line, for ^ and what stands before the match)
        lo = max(0, pos - ear.base)
        begin = max(ear.text.rfind("\n", max(0, lo - REGEX_BACK), lo) + 1, lo - REGEX_BACK, 0)
        base = ear.base + begin
        got = await POOL.search(ends.regex, ear.text[begin:], lo - begin)
        if got is not None:
            return "wait_regex", base + got[1]
    return "", 0


async def listen(ear: Ear, ends: Ends, spot: Spot, echo: Optional[Echo], until: float,
                 settle: bool = True) -> str:
    """Wait for the end of the answer that begins at `spot`, until the monotonic time `until`:
    wait_for, wait_regex, prompt, quiet, timeout, port_lost or stopped. `settle`: the rest of the
    line a match is in comes with it. Raises the regex worker's errors."""
    looked = spot.pos         # what was looked through for the text or the expression
    regex_at = 0.0
    while True:
        ear.came.clear()
        at = now = time.monotonic()
        wake = [until]
        if ear.last and now - ear.last >= CR_S:
            ear.line_ended()
        else:
            wake.append(ear.last + CR_S)
        begin, settled = spot.pos, True
        if echo is not None:
            echo.look(ear)
            begin, settled = max(begin, echo.after), echo.settled(ear, now)
            if not settled:
                wake.append(echo.until if now < echo.until else ear.last + ECHO_PAUSE_S)
        if (ends.text or ends.regex) and ear.end > looked:
            if ends.regex and now - regex_at < REGEX_EVERY_S and now < until:
                wake.append(regex_at + REGEX_EVERY_S)
            else:
                regex_at, upto = now, ear.end
                back = REGEX_BACK if ends.regex else len(ends.text) - 1
                why, end = await _found(ear, ends, max(begin, looked - back))
                if why and (settled or now >= until):
                    if settle:
                        await _rest_of_line(ear, end, until)
                    return why
                if settled:   # (else: is the match the command before's? the echo tells)
                    looked = upto
        if ear.gone:
            return ear.gone
        if ear.count > spot.raw:   # (it said something)
            silent, said = now - ear.last, ear.since(begin)
            if ends.prompt and settled:
                if silent < PROMPT_QUIET_S:
                    wake.append(ear.last + PROMPT_QUIET_S)
                elif ("\n" in said or echo is None or not echo.want or echo.after < 0) \
                        and standing(said):
                    return "prompt"
            if ends.quiet_s:
                if silent < ends.quiet_s:
                    wake.append(ear.last + ends.quiet_s)
                elif not ends.prompt or said.strip():
                    return "quiet"
        now = time.monotonic()
        if now >= until:
            return "timeout"
        # (what was still to come at `at` counts, also when its time has come since, or this would
        # sleep past it: with a clock of 16 ms ticks, Windows before Python 3.13, that is common)
        try:
            await asyncwait.wait_for(ear.came.wait(), max(0.005, min(
                (w for w in wake if w > at - 0.001), default=now) - now))
        except asyncio.TimeoutError:
            pass


async def _rest_of_line(ear: Ear, end: int, until: float) -> None:
    last = min(until, time.monotonic() + SETTLE_MAX_S)
    while "\n" not in ear.since(end) and not ear.gone:
        now = time.monotonic()
        wait = min(last, ear.last + SETTLE_S) - now
        if wait <= 0:
            return
        ear.came.clear()
        try:
            await asyncwait.wait_for(ear.came.wait(), wait)
        except asyncio.TimeoutError:
            pass
