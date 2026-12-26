"""The step engine: runs commands, sequences and programs against a device on the event
loop, never blocking it.

The engine knows the device through two objects, so it runs on a mapping (port.py: the
runner's serial port under an exclusive-writer hold) or anything else (a test's pair of
queues):
  - a ``Link``: ``await write(data)`` and ``await send_break()``, raising LinkError when
    nothing was written (the port is not open, the mapping stopped);
  - an ``Inbox`` the device's output is fed into (``feed(data)``, synchronously, from the
    reader; ``close(why)`` when no more comes). It keeps the output decoded in the
    mapping's console encoding (at most TEXT_KEEP characters, the oldest dropped) and the
    raw bytes a file transfer reads (xmodem.py).

A ``Session`` on them has the primitives — send (paced, with the echo check), send_line,
send_break, wait, verify, delay, output — and the error patterns; a ``SequenceRun`` runs
a compiled sequence (model.compile_sequence) on a session, step by step, into a
RunResult. A program that drives a device itself (a bootloader's environment) calls the
session's primitives directly in a job (jobs.Jobs.start_custom).

Where a wait looks: a send moves two marks to the end of what came so far; a wait looks
from the wait mark (after the last send or the last match) and moves it past its match; a
verify looks at everything since the last send (also what a wait matched). With the echo
check, the device must echo each text line as sent before its line ending goes out (the
command does not run otherwise): a wrong echo is erased with backspaces and the line sent
once more, then the step fails; the wait mark then starts after the echo. The error
patterns are looked for in everything the device sends during the session: one that comes
fails the step running then (a step has passed only once the output so far was looked at
for them: Session.errors_looked). Regular expressions are matched in the regex worker process
(regexwork.py), never in the server process (re holds the GIL: a thread would not keep the
event loop free), each search with a time limit: one over it fails its step (reason
"regex"). A regex is given as Regex(text) (a plain str is a literal text); the server never
compiles it. A wait or verify looks again, as more comes, from REGEX_OVERLAP characters
before where it looked last, not over everything kept; when its time is up it looks once
more over everything since where it began (a match longer than that which came in pieces).

    session = Session(link, inbox, options=Options(...), errors=compile_errors(seq))
    result = await SequenceRun(session, actions).run()   # session.stop() ends it early
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, TypeVar

from .model import Action
from .regexwork import POOL, LIMIT_S, Pool, RegexInvalid, RegexTimeout, RegexUnavailable

T = TypeVar("T")

TEXT_KEEP = 256 * 1024       # characters of the device's output kept for the waits
REGEX_KEEP = 64 * 1024       # ... and the last of them a regular expression looks at
RAW_KEEP = 256 * 1024        # raw bytes kept for a transfer to read
TRANSCRIPT_MAX = 1024 * 1024  # characters of a running job's transcript kept (oldest go first)
TRANSCRIPT_TAIL = 200        # entries a job's status shows
ERROR_OVERLAP = 1024         # characters an error regex looks back across two reads
REGEX_OVERLAP = 8 * 1024     # ... and a wait's or verify's regex looks back when more comes
REGEX_CONTEXT = 256          # characters before where a regex looks, for lookbehinds
TRANSCRIPT_JOIN_S = 1.0      # received text is one entry (one time) for this long at most
TRANSCRIPT_PAUSE_S = 5.0     # nothing came for this long: a new entry, also within a line
TRANSCRIPT_ENTRY = 4096      # ... and up to about this many characters
TRANSCRIPT_COST = 32         # what an entry counts for besides its text
ECHO_SETTLE_S = 0.2          # after erasing a wrong echo, before the line goes again

# why a run ended other than done (RunResult.reason)
REASONS = ("timeout", "verify", "echo", "error_pattern", "port", "mapping_stopped",
           "stopped", "busy", "invalid", "failed", "cancelled", "transfer", "regex",
           "regex_unavailable", "interrupted")


def regex_failed(pattern: str, e: Exception) -> StepFailed:
    """A regular expression the worker could not run: why (English, a job's result).
    Reason "regex" for one that is too slow or invalid, "regex_unavailable" when the regex
    worker could not run it (its process ended or could not be started)."""
    if isinstance(e, RegexTimeout):
        return StepFailed("regex", f"the regular expression {pattern!r} took longer than "
                                   f"{LIMIT_S * 1000:g} ms on the device's output: make it "
                                   "simpler")
    if isinstance(e, RegexInvalid):
        return StepFailed("regex", f"the regular expression {pattern!r} is not valid: {e}")
    return StepFailed("regex_unavailable", f"the regular expression {pattern!r} could not "
                                           f"be run: the regex worker {e}")


@dataclass(frozen=True)
class Regex:
    """What a wait or verify looks for when it is a regular expression (as text: the regex
    worker compiles and matches it); a plain str is a literal text."""
    pattern: str


WaitPattern = str | Regex | re.Pattern   # (a compiled re.Pattern: its text, inline flags only)


def _regex(pattern: WaitPattern) -> str | Regex:
    return Regex(pattern.pattern) if isinstance(pattern, re.Pattern) else pattern


class LinkError(Exception):
    """Nothing was written: `reason` ("port": the port is not open; "mapping_stopped")."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class StepFailed(Exception):
    """A step, a primitive or a transfer failed: `reason` (REASONS) and `detail` (English)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class Link(Protocol):
    async def write(self, data: bytes) -> None: ...

    async def send_break(self, ms: Optional[int] = None) -> None: ...

    async def play_lines(self, what: str, action: bool = False) -> None: ...


class Inbox:
    """What the device sends, for a running job (module docstring)."""

    def __init__(self, encoding: str = "utf-8", keep: int = TEXT_KEEP,
                 raw_keep: int = RAW_KEEP) -> None:
        try:
            self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        except LookupError:
            self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.keep, self.raw_keep = keep, raw_keep
        self.text = ""            # the decoded output kept
        self.base = 0             # the absolute position of text[0]
        self.raw = bytearray()    # raw bytes not read yet (xmodem.py)
        self.raw_lost = 0         # raw bytes dropped (nobody read them in time)
        self.closed = ""          # why no more comes ("" while it does)
        self.lost = False         # the port went away since this was cleared (exchange.py)
        self.received = 0         # bytes in all
        self._waiters: list[asyncio.Event] = []
        self.on_text: Optional[Callable[[str], None]] = None   # (a transcript)

    @property
    def end(self) -> int:
        """The absolute position after the last character received."""
        return self.base + len(self.text)

    def subscribe(self) -> asyncio.Event:
        """An event set whenever something comes (or the inbox closes); the caller clears it."""
        ev = asyncio.Event()
        self._waiters.append(ev)
        return ev

    def unsubscribe(self, ev: asyncio.Event) -> None:
        with contextlib.suppress(ValueError):
            self._waiters.remove(ev)

    def _wake(self) -> None:
        for ev in self._waiters:
            ev.set()

    def feed(self, data: bytes) -> None:
        """The device sent `data` (synchronously, from its reader)."""
        if not data or self.closed:
            return
        self.received += len(data)
        self.raw += data
        if len(self.raw) > self.raw_keep:
            drop = len(self.raw) - self.raw_keep
            del self.raw[:drop]
            self.raw_lost += drop
        chunk = self._decoder.decode(bytes(data))
        if chunk:
            self.text += chunk
            if len(self.text) > self.keep:
                cut = len(self.text) - self.keep // 2
                self.text = self.text[cut:]
                self.base += cut
            if self.on_text is not None:
                self.on_text(chunk)
        self._wake()

    def close(self, why: str) -> None:
        if not self.closed:
            self.closed = why or "closed"
            self._wake()

    def port_lost(self) -> None:
        self.lost = True
        self._wake()

    def since(self, pos: int) -> str:
        return self.text[max(0, pos - self.base):]

    def take_raw(self) -> bytes:
        out = bytes(self.raw)
        self.raw.clear()
        return out


# ------------------------------------------------------------------ transcript
class Transcript:
    """What a run sent and received, with times, bounded (TRANSCRIPT_MAX characters, an
    entry counted with TRANSCRIPT_COST more: the oldest entries are dropped and counted).
    Kinds: sent, received, step, note, error. Received text that comes together is one
    entry; after TRANSCRIPT_JOIN_S only the rest of a line begun before still joins it, so a
    line's time is when it began, and after TRANSCRIPT_PAUSE_S without any nothing does (a
    device that never ends a line)."""

    def __init__(self, limit: int = TRANSCRIPT_MAX) -> None:
        self.limit = limit
        self.entries: deque[tuple[float, str, str]] = deque()
        self.size = 0
        self.dropped = 0
        self._began = 0.0    # when the last entry began (monotonic)
        self._last = 0.0     # ... and when text was received last

    def add(self, kind: str, text: str) -> None:
        if not text:
            return
        now = time.monotonic()
        paused, self._last = now - self._last >= TRANSCRIPT_PAUSE_S, now
        if kind == "received" and self.entries and self.entries[-1][1] == "received" \
                and not paused and len(self.entries[-1][2]) < TRANSCRIPT_ENTRY:
            ts, _k, old = self.entries[-1]
            n = len(text)
            if now - self._began >= TRANSCRIPT_JOIN_S:   # (the rest of its last line only)
                ended = old.endswith("\n") or (old.endswith("\r") and text[0] != "\n")
                n = 0 if ended else text.find("\n") + 1 or n
            self.entries[-1] = (ts, kind, old + text[:n])
            self.size += n
            text = text[n:]
        if text:
            self.entries.append((time.time(), kind, text))
            self.size += len(text)
            self._began = now
        while self.size + TRANSCRIPT_COST * len(self.entries) > self.limit \
                and len(self.entries) > 1:
            _ts, _k, old = self.entries.popleft()
            self.size -= len(old)
            self.dropped += len(old)

    def copy(self) -> Transcript:
        """As it is now, to render() in another thread."""
        out = Transcript(self.limit)
        out.entries, out.size, out.dropped = self.entries.copy(), self.size, self.dropped
        return out

    def tail(self, n: int = TRANSCRIPT_TAIL) -> list[dict[str, Any]]:
        items = list(self.entries)[-n:]
        return [{"t": round(ts, 3), "kind": kind, "text": text} for ts, kind, text in items]

    def render(self, header: str = "") -> str:
        """As a text file: the received text as it came (control characters shown as
        \\xNN, line breaks kept), the rest one line each."""
        out = [header] if header else []
        if self.dropped:
            out.append(f"[... {self.dropped} characters of the beginning left out]")
        marks = {"sent": ">>", "step": "--", "note": "--", "error": "!!"}
        for ts, kind, text in self.entries:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + \
                f".{int(ts * 1000) % 1000:03d}"
            if kind == "received":
                lines = _printable(text).split("\n")
                out.extend(f"{stamp} << {line}" for line in lines if line or len(lines) == 1)
            else:
                out.append(f"{stamp} {marks.get(kind, '--')} {_printable(text)}")
        return "\n".join(out) + "\n"


# (a table, not a regular expression with a function: a full transcript is 1 MB)
_ESCAPES = {c: f"\\x{c:02x}" for c in (*range(0x20), 0x7F) if c != 0x0A}
_ESCAPES.update({0x09: "\\t", 0x0D: "\\r"})


def _printable(text: str) -> str:
    return text.replace("\r\n", "\n").translate(_ESCAPES)


# ------------------------------------------------------------------ results
@dataclass
class StepResult:
    index: int
    type: str
    shown: str
    note: str = ""
    state: str = "pending"     # pending, running, ok, failed, stopped, skipped
    detail: str = ""
    started: Optional[float] = None
    ms: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"index": self.index, "type": self.type, "shown": self.shown,
                             "state": self.state}
        if self.note:
            d["note"] = self.note
        if self.detail:
            d["detail"] = self.detail
        if self.started is not None:
            d["started"] = round(self.started, 3)
        if self.ms is not None:
            d["ms"] = self.ms
        return d


@dataclass
class RunResult:
    state: str = "running"     # running, done, failed, stopped
    reason: str = ""           # REASONS, when not done
    detail: str = ""
    step: Optional[int] = None  # the step it ended at (failed / stopped)
    steps: list[StepResult] = field(default_factory=list)
    bytes_sent: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "reason": self.reason, "detail": self.detail,
                "step": self.step, "bytes_sent": self.bytes_sent,
                "steps": [s.to_dict() for s in self.steps]}


@dataclass
class Options:
    char_delay: float = 0.0     # seconds after each character
    line_delay: float = 0.0     # seconds after each line
    echo_timeout: float = 2.0


# ------------------------------------------------------------------ the session
@dataclass
class Found:
    """What a wait or verify found: the matched text, where (absolute positions) and the
    regex's groups."""
    text: str
    start: int
    end: int
    groups: tuple = ()
    named: dict = field(default_factory=dict)


class Session:
    """The primitives every job is made of, on one device (module docstring). Every call
    raises StepFailed(reason, detail) when it fails, when the session was stopped (reason
    "stopped"), when an error pattern came ("error_pattern") or when its device went away
    ("mapping_stopped")."""

    def __init__(self, link: Link, inbox: Inbox, *, options: Optional[Options] = None,
                 errors: Any = (), transcript: Optional[Transcript] = None,
                 on_sent: Optional[Callable[[bytes], None]] = None,
                 regex_pool: Optional[Pool] = None) -> None:
        self.link, self.inbox = link, inbox
        self.regex = regex_pool or POOL       # (the regex worker: regexwork.py)
        self.options = options or Options()
        # (literal, regex) pairs, one of them empty (model.compile_errors)
        self.errors: list[tuple[str, str]] = [
            (lit or "", rx.pattern if isinstance(rx, re.Pattern) else (rx or ""))
            for lit, rx in errors]
        self.transcript = transcript if transcript is not None else Transcript()
        self.on_sent = on_sent
        # what a send has sent so far, until all of it is out (unfinished.py)
        self.part: Optional[bytearray] = None
        self.part_secret, self.part_at, self.part_binary = False, 0.0, False
        self.bytes_sent = 0
        self._stop = asyncio.Event()
        self._failure: Optional[StepFailed] = None
        self.send_mark = inbox.end   # where a verify looks from (the last send)
        self.wait_mark = inbox.end   # where a wait looks from (the last send or match)
        self._err_mark = inbox.end
        self._err_from = inbox.end   # (what came before the session is not its error)
        self._changed = inbox.subscribe()
        self._watcher: Optional[asyncio.Future] = None
        self._looked = asyncio.Event()   # (the watcher looked at more, or ended)

    # ---------------- life
    def start(self) -> None:
        """Begin watching for the error patterns and the device going away."""
        if self._watcher is None:
            self._watcher = asyncio.ensure_future(self._watch())

    def from_beginning(self) -> None:
        """Look at everything the inbox got, also what came before the session was made (a
        job's inbox is its own from the moment it has the port: a device that speaks as its
        port opens is heard)."""
        self.send_mark = self.wait_mark = self._err_mark = self._err_from = 0

    async def close(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
            with contextlib.suppress(BaseException):
                await self._watcher
            self._watcher = None
        self.inbox.unsubscribe(self._changed)

    def stop(self, reason: str = "stopped", detail: str = "") -> None:
        """End what runs now and every call after it with StepFailed(`reason`)."""
        if not self._stop.is_set():
            self._failure = StepFailed(reason, detail or "stopped by a user")
            self._stop.set()

    @property
    def failure(self) -> Optional[StepFailed]:
        """Why the session ended (None while it runs)."""
        return self._failure

    def check(self) -> None:
        """Raise the session's failure, if it has one."""
        if self._stop.is_set():
            raise self._failure or StepFailed("stopped", "stopped")

    def _fail(self, reason: str, detail: str) -> None:
        if not self._stop.is_set():
            self._failure = StepFailed(reason, detail)
            self._stop.set()

    async def race(self, aw: Awaitable[T], timeout: Optional[float] = None) -> T:
        """`aw`, unless the session ends first (its StepFailed) or `timeout` passes
        (asyncio.TimeoutError)."""
        if self._stop.is_set():
            if asyncio.iscoroutine(aw):
                aw.close()
            self.check()
        task = asyncio.ensure_future(aw)
        stopper = asyncio.ensure_future(self._stop.wait())
        try:
            done, _ = await asyncio.wait({task, stopper}, timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            task.cancel()
            raise
        finally:
            stopper.cancel()
        if task in done:
            return task.result()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        self.check()
        raise asyncio.TimeoutError

    async def delay(self, seconds: float) -> None:
        self.check()
        if seconds > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await self.race(asyncio.sleep(seconds + 1), timeout=seconds)

    # ---------------- the device's output
    async def _watch(self) -> None:
        """Ends the session when an error pattern comes or the inbox closes."""
        ev = self.inbox.subscribe()
        try:
            while not self._stop.is_set():
                if self.inbox.closed:
                    self._fail("mapping_stopped", self.inbox.closed)
                    return
                if self.errors and self.inbox.end > self._err_mark:
                    try:
                        hit = await self._error_in_new()
                    except StepFailed as e:   # (an error regex over its time limit)
                        self._fail(e.reason, e.detail)
                        return
                    if hit is not None:
                        self._fail("error_pattern", f"the device sent “{hit}”")
                        return
                    self._looked.set()
                ev.clear()
                if self.inbox.closed or (self.errors and self.inbox.end > self._err_mark):
                    continue
                await ev.wait()
        finally:
            self.inbox.unsubscribe(ev)
            self._looked.set()

    async def errors_looked(self) -> None:
        """Wait until what the device sent so far was looked at for the error patterns, and
        raise the session's failure when one is in it. (A regex is searched in the worker
        process: a wait for a text that came in the same read is over before that.)"""
        target = self.inbox.end
        while self.errors and self._err_mark < target and self._watcher is not None \
                and not self._watcher.done():
            self._looked.clear()
            await self.race(self._looked.wait())
        self.check()

    async def _error_in_new(self) -> Optional[str]:
        inbox = self.inbox
        text, base, end = inbox.text, inbox.base, inbox.end
        mark = max(self._err_mark, base)
        for literal, regex in self.errors:   # (the texts first: they need no worker)
            if not regex:
                start = max(base, mark - len(literal) + 1) - base
                if text.find(literal, start) >= 0:
                    self._err_mark = end
                    return literal
        for _literal, regex in self.errors:
            if regex:
                found = await self._search(regex, max(base, mark - ERROR_OVERLAP), text, base)
                # (a match in what came before the session is passed over; one that ends
                # before the mark is new all the same: an earlier look would have ended the
                # session with it, so it needed what came since, a lookahead such as
                # "panic(?=:)" over "panic" and then ": ...")
                while found is not None and found.end <= self._err_from \
                        and found.end > found.start:
                    found = await self._search(regex, found.end, text, base)
                if found is not None and (found.end > mark or found.end > found.start):
                    self._err_mark = end
                    return found.text
        self._err_mark = end
        return None

    async def _search(self, pattern: str, start: int, text: Optional[str] = None,
                      base: int = 0) -> Optional[Found]:
        """The regex `pattern` in the output (or `text` from absolute `base`) from absolute
        `start`, in the regex worker (with REGEX_CONTEXT characters before it, for a
        lookbehind). Raises StepFailed("regex") when the worker can't run it in time."""
        if text is None:
            text, base = self.inbox.text, self.inbox.base
        pos = max(0, start - base, len(text) - REGEX_KEEP)
        ctx = max(0, pos - REGEX_CONTEXT)
        try:
            m = await self.race(self.regex.search(pattern, text[ctx:], pos - ctx))
        except (RegexTimeout, RegexUnavailable, RegexInvalid) as e:
            raise regex_failed(pattern, e) from None
        if m is None:
            return None
        s, e_, groups, named = m
        return Found(text[ctx + s:ctx + e_], base + ctx + s, base + ctx + e_, groups, named)

    async def _find(self, pattern: str | Regex, start: int) -> Optional[Found]:
        if isinstance(pattern, Regex):
            return await self._search(pattern.pattern, start)
        inbox = self.inbox
        text, base = inbox.text, inbox.base
        at = text.find(pattern, max(0, start - base))
        return Found(pattern, base + at, base + at + len(pattern)) if at >= 0 else None

    async def _await(self, pattern: str | Regex, start: int,
                     timeout: float) -> Optional[Found]:
        """`pattern` from absolute `start`, as the output comes, until `timeout`. Each look
        begins a little before where the last one ended (REGEX_OVERLAP for a regex, the
        text's length for a text), not at `start` again; when the time is up, a regex is
        looked for once more from `start` (a match longer than REGEX_OVERLAP)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        back = REGEX_OVERLAP if isinstance(pattern, Regex) else max(len(pattern) - 1, 0)
        scan = start
        while True:
            self.check()
            self._changed.clear()
            seen = self.inbox.end
            found = await self._find(pattern, scan)
            if found is not None:
                return found
            scan = max(start, seen - back)
            left = end - loop.time()
            if left <= 0:
                break
            try:
                await self.race(self._changed.wait(), timeout=left)
            except asyncio.TimeoutError:
                break
        if isinstance(pattern, Regex) and scan > start:
            try:      # (one last look over everything since `start`: best effort)
                return await self._find(pattern, start)
            except StepFailed as e:
                if e.reason != "regex":
                    raise
        return await self._find(pattern, scan)

    async def wait(self, pattern: WaitPattern, timeout: float) -> Found:
        """Wait for `pattern` (a literal text, or a Regex) from the wait mark; the mark
        moves past it. StepFailed("timeout") when it does not come in time."""
        pattern = _regex(pattern)
        found = await self._await(pattern, self.wait_mark, timeout)
        if found is None:
            shown = pattern.pattern if isinstance(pattern, Regex) else pattern
            raise StepFailed("timeout", f"“{shown}” did not come within {timeout:g} s"
                             + self._left_out(pattern, self.wait_mark))
        self.wait_mark = found.end
        return found

    async def verify(self, pattern: WaitPattern, timeout: float) -> Found:
        """`pattern` must be in what came since the last send (StepFailed("verify"))."""
        pattern = _regex(pattern)
        found = await self._await(pattern, self.send_mark, timeout)
        if found is None:
            shown = pattern.pattern if isinstance(pattern, Regex) else pattern
            raise StepFailed("verify", f"“{shown}” was not in the output within "
                                       f"{timeout:g} s" + self._left_out(pattern, self.send_mark))
        return found

    def _left_out(self, pattern: str | Regex, start: int) -> str:
        """What a failed look says when the device sent more since `start` than is looked
        through ("" when all of it was)."""
        inbox = self.inbox
        kept, begin = inbox.keep // 2, inbox.base
        if isinstance(pattern, Regex):
            kept, begin = min(kept, REGEX_KEEP), max(begin, inbox.end - REGEX_KEEP)
        if start >= begin:
            return ""
        return (f" (more came than is kept: only the last {kept // 1024} KB of the output "
                "are looked through)")

    def output(self, since: str = "send") -> str:
        """What the device sent since the last send ("send") or the wait mark ("wait")."""
        return self.inbox.since(self.send_mark if since == "send" else self.wait_mark)

    # ---------------- writing
    async def write(self, data: bytes) -> None:
        """Write `data` as it is (no pacing, nothing in the transcript)."""
        if not data:
            return
        try:
            await self.race(self.link.write(data))
        except LinkError as e:
            raise StepFailed(e.reason, str(e)) from None
        self.bytes_sent += len(data)
        if self.part is not None:
            self.part += data
            self.part_at = time.monotonic()
        if self.on_sent is not None:
            self.on_sent(data)

    async def write_paced(self, data: bytes) -> None:
        """Write `data` a character at a time when the session paces characters."""
        delay = self.options.char_delay
        if delay <= 0 or len(data) <= 1:
            await self.write(data)
            if delay > 0 and data:
                await self.delay(delay)
            return
        for i in range(len(data)):
            await self.write(data[i:i + 1])
            await self.delay(delay)

    def _marks(self) -> None:
        self.send_mark = self.wait_mark = self.inbox.end

    async def send(self, data: bytes, shown: str = "", secret: bool = False,
                   binary: bool = False) -> None:
        """Send bytes (paced), as a send step: the marks move to here first. `binary`: they are
        no text for a prompt."""
        self.check()
        self._marks()
        self.transcript.add("sent", "******" if secret else (shown or data.hex(" ")))
        self.part, self.part_secret, self.part_binary = bytearray(), secret, binary
        await self.write_paced(data)
        self.part = None
        await self.delay(self.options.line_delay)

    async def send_line(self, text: str, eol: bytes = b"\r", *, echo: bool = False,
                        encoding: str = "utf-8", secret: bool = False,
                        data: Optional[bytes] = None, keep_marks: bool = False) -> None:
        """Send one line of text and its ending (paced), with the echo check when asked
        (module docstring; never for a `secret`, which the transcript shows as ******).
        `data`: the text already encoded; `keep_marks`: a later line of the same step
        (verify still looks from the step's first line)."""
        self.check()
        send_mark = self.send_mark
        self._marks()
        if keep_marks:
            self.send_mark = send_mark
        line = data if data is not None else text.encode(encoding)
        self.transcript.add("sent", ("******" if secret else text) + {
            b"\r": "⏎", b"\n": "↵", b"\r\n": "⏎↵"}.get(eol, ""))
        self.part, self.part_secret, self.part_binary = bytearray(), secret, False
        if echo and line and not secret:
            await self._echoed(line, text)
        else:
            await self.write_paced(line)
        await self.write_paced(eol)
        self.part = None
        await self.delay(self.options.line_delay)

    async def send_break(self, ms: int = 0) -> None:
        """A serial BREAK of `ms` milliseconds (0: the mapping's length)."""
        self.check()
        self._marks()
        self.transcript.add("sent", f"BREAK {ms} ms" if ms else "BREAK")
        try:
            await self.race(self.link.send_break(ms) if ms else self.link.send_break())
        except LinkError as e:
            raise StepFailed(e.reason, str(e)) from None

    async def play_lines(self, what: str, action: bool = False) -> None:
        """Play a pattern on DTR / RTS (linesteps), or the mapping's line action `what`."""
        self.check()
        self._marks()
        self.transcript.add("sent", ("line action " if action else "lines ") + what)
        try:
            await self.race(self.link.play_lines(what, action))
        except LinkError as e:
            raise StepFailed(e.reason, str(e)) from None

    async def _echoed(self, line: bytes, text: str) -> None:
        got = ""
        loop = asyncio.get_running_loop()
        for attempt in (1, 2):
            start = self.inbox.end
            await self.write_paced(line)
            end = loop.time() + self.options.echo_timeout
            while True:
                self._changed.clear()
                got = self.inbox.since(start)
                if len(got) >= len(text) or loop.time() >= end:
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await self.race(self._changed.wait(), timeout=end - loop.time())
            if got[:len(text)] == text:
                self.wait_mark = start + len(text)
                return
            self.transcript.add("note", f"echo {got[:len(text)]!r} is not {text!r}"
                                + (": erased, sending it again" if attempt == 1 else ""))
            # (erase what was typed: not what else the device printed meanwhile)
            await self.write_paced(b"\b" * len(line))   # (bytes: a line editor counts them)
            await self.delay(ECHO_SETTLE_S)
        raise StepFailed("echo", f"the device echoed {got[:len(text) + 20]!r} instead of "
                                 f"{text!r}")


# ------------------------------------------------------------------ a sequence
class SequenceRun:
    """One run of compiled actions (model.compile_sequence) on a Session.
    `on_step(index)` is called as each step begins."""

    def __init__(self, session: Session, actions: list[Action],
                 on_step: Optional[Callable[[int], None]] = None) -> None:
        self.session, self.actions, self.on_step = session, actions, on_step
        self.result = RunResult(steps=[StepResult(a.index, a.type, a.shown, a.note)
                                       for a in actions])

    def stop(self, reason: str = "stopped", detail: str = "") -> None:
        self.session.stop(reason, detail)

    async def _step(self, a: Action) -> None:
        s = self.session
        if a.type == "send":
            if a.brk:
                await s.send_break(a.ms)
            elif not a.lines:
                await s.send(a.data, a.shown, binary=True)
            else:
                for i, (text, line) in enumerate(zip(a.texts, a.lines, strict=True)):
                    await s.send_line(text, a.eol, echo=a.echo, data=line, keep_marks=i > 0)
        elif a.type == "wait":
            await s.wait(Regex(a.regex) if a.regex else a.pattern, a.timeout)
        elif a.type == "verify":
            await s.verify(Regex(a.regex) if a.regex else a.pattern, a.timeout)
        elif a.type == "line":
            await s.play_lines(a.lines_action or a.lines_text, bool(a.lines_action))
        else:
            await s.delay(a.seconds)

    async def run(self) -> RunResult:
        """Run every step (or until one fails or the run is stopped); the result."""
        res, s = self.result, self.session
        current: Optional[StepResult] = None
        s.start()
        try:
            for a, sr in zip(self.actions, res.steps, strict=True):
                current = sr
                sr.state, sr.started = "running", time.time()
                if self.on_step is not None:
                    self.on_step(a.index)
                s.transcript.add("step", f"step {a.index + 1}: {a.shown}"
                                         + (f" ({a.note})" if a.note else ""))
                t0 = time.monotonic()
                try:
                    await self._step(a)
                    await s.errors_looked()   # (an error pattern that came during the step)
                finally:
                    sr.ms = int((time.monotonic() - t0) * 1000)
                sr.state = "ok"
            res.state = "done"
        except StepFailed as e:
            # what ended the session (an error pattern, the mapping stopping, a user's
            # stop) is why, rather than the timeout or write error it caused
            failure = s.failure or e
            stopped = failure.reason == "stopped"
            res.state = "stopped" if stopped else "failed"
            res.reason, res.detail = failure.reason, failure.detail
            if current is not None:
                current.state = "stopped" if stopped else "failed"
                current.detail = failure.detail
                res.step = current.index
            s.transcript.add("error", ("stopped" if stopped else "failed")
                             + (f" at step {res.step + 1}" if res.step is not None else "")
                             + f": {failure.detail}")
        finally:
            await s.close()
            res.bytes_sent = s.bytes_sent
        for sr in res.steps:
            if sr.state == "pending":
                sr.state = "skipped"
        return res
