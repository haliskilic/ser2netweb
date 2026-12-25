"""Driver test tools: what the host side of a CAN driver test needs, each a job
(jobs.Job) that runs in its own thread on a hub session, through the hub's transmit path
and policy, under the name of the user who started it.

    canfdtest       canfdtest -g compatible host: ping 0x77 with 8 bytes counter + i, the
                    DUT answers 0x78 with every byte + 1; up to N in flight; order,
                    content and loss checked; for a count or a time; CAN FD too
    sequence        cansequence-style check of a DUT that sends a counter
    id-sweep        probes identifiers (ranges, around acceptance filters, one-bit-off
                    neighbours, both formats, remote frames) and records which ones the
                    DUT reacts to, against what its filter should let through
    generator       cangen-like load: fixed / increment / random identifier, length and
                    data, bursts and gaps or a target bus load, classic, CAN FD, DLC 9..15
    timing-matrix   for each bit timing of a list: set the bus up, run a short echo
                    exchange (or listen), record pass / fail and the error counters
    latency         request -> response time, with the adapter's own time stamps when
                    there are, as statistics and a histogram
    expect          byte-exact expected frames (a list or a log file) against what came:
                    missing, extra, different bytes, timing
    responder       conditional replies: on identifier / mask (+ data) send a frame after
                    a delay, at most N times; remote-request auto-replies

A DUT is never trusted to behave: every tool reports what it saw, with the loss on this
side (the job's inbox, the hub's backend drops) apart from the DUT's."""
from __future__ import annotations

import dataclasses
import functools
import heapq
import itertools
import random
import re
import time
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Sequence

from ..config import ConfigError
from ..i18n import _, ngettext
from .backend import BusSettings, fd_consistent
from .config import allow_ids_ranges, hex_bytes
from .errors import CAN_ERR_BUSOFF
from .frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK,
                    F_BRS, F_FD, F_RAW_DLC_SHIFT, F_TX, FD_LENGTHS, Frame, fd_length, fmt_id,
                    frame_bits, len_ok, parse_id, plain_id)
from .jobs import (EXACT_MASK, HubPort, Job, JobError, Problems, bad, exact_filter,
                   histogram, refusal_error, summarise)

PUBLISH_S = 0.2          # how often a running job's result is updated for status()
# ... and at most this share of the time goes into making it: a result that took 25 ms to
# make (the statistics of 100 000 intervals) is made again only 0.5 s later, so a long job
# never keeps the interpreter from the reader and the transmit threads
PUBLISH_SHARE = 0.05
SAMPLES_MAX = 100_000    # latencies / intervals kept for the statistics
ROWS_MAX = 4096          # per-probe rows an id sweep lists
EXPECT_KEPT = 200        # missing, different, extra and timed frames an expectation lists each
GIVE_UP_S = 3.0          # a generator waits this long for results that don't come any more
# a generator without a gap: a pass at most every PASS_S, of so many frames per second (more
# than any CAN bus carries), however fast an adapter without a real bus confirms them
PASS_S, PASS_FPS = 0.001, 32_000
T_MS_MAX = 1e12          # an expected frame's time after the start (ms)
NO_FRAMES = ((CAN_ERR_FLAG, CAN_ERR_FLAG),)   # a filter no data frame passes (errors do)


# ---------------------------------------------------------------------------- helpers
def _id(text: str, name: str, extended: bool = False) -> int:
    try:
        can_id = parse_id(str(text))
    except ValueError:
        raise bad(f"{name}: not a CAN identifier: {text!r}.") from None
    if extended and not can_id & CAN_EFF_FLAG:
        can_id |= CAN_EFF_FLAG
    return can_id


def _hex(text: str, name: str) -> bytes:
    try:
        return hex_bytes(text)
    except ConfigError:
        raise bad(f"{name}: not hex bytes: {text!r}.") from None


def _whole(value: Any, name: str, low: int, high: Optional[int] = None) -> int:
    """A whole number of a JSON object ("" and null: 0)."""
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        raise bad(f"{name}: expected a whole number.") from None
    if number < low or high is not None and number > high:
        raise bad(f"{name}: {low} or more." if high is None else f"{name}: {low} to {high}.")
    return number


def _mask(text: str, name: str, can_id: int) -> int:
    """A filter mask as hex text over the identifier's bits ("" = every bit), with the
    format bit always compared."""
    width = CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK
    if not str(text).strip():
        return width | CAN_EFF_FLAG
    t = str(text).strip().rstrip("xX")
    try:
        value = int(t, 16)
    except ValueError:
        raise bad(f"{name}: not a hex mask: {text!r}.") from None
    return (value & width) | CAN_EFF_FLAG


def _flags(fd: bool, brs: bool) -> int:
    return (F_FD if fd else 0) | (F_BRS if fd and brs else 0)


def _each(items: list[tuple[Any, ...]]) -> Iterator[tuple[str, Any]]:
    """("frame", Frame) / (event kind, data) out of HubPort.take()'s items."""
    for item in items:
        if item[0] == "frames":
            for f in item[1]:
                yield "frame", f
        else:
            yield item[1], item[2]


def _hw_or_ts(a: Frame, b: Frame, mode: str) -> tuple[int, str]:
    """b - a in ns on the adapter's clock (both stamped by it) or the kernel's."""
    if mode != "software" and a.hw and b.hw:
        return b.hw - a.hw, "hardware"
    return b.ts - a.ts, "software"


def _diff(got: bytes, expected: bytes) -> list[int]:
    n = max(len(got), len(expected))
    return [i for i in range(n) if (got[i] if i < len(got) else None)
            != (expected[i] if i < len(expected) else None)]


def _ranges(ids: list[int]) -> list[str]:
    """Identifiers (with their flag bits) as "120-12F" ranges, by format and kind."""
    out: list[str] = []
    for key in sorted({i & (CAN_EFF_FLAG | CAN_RTR_FLAG) for i in ids}):
        nums = sorted({plain_id(i) for i in ids if i & (CAN_EFF_FLAG | CAN_RTR_FLAG) == key})
        runs: list[list[int]] = []
        for n in nums:
            if runs and n == runs[-1][1] + 1:
                runs[-1][1] = n
            else:
                runs.append([n, n])
        for low, high in runs:
            a = fmt_id(low | key & CAN_EFF_FLAG)
            b = fmt_id(high | key & CAN_EFF_FLAG)
            text = a if low == high else f"{a}-{b}"
            out.append(text + (" (remote)" if key & CAN_RTR_FLAG else ""))
    return out


class _Base(Job):
    """What the tools share: publishing the partial result, the hub's drop counter, the
    bus's bit rates, whether its adapter confirms what it sends."""

    _published = 0.0
    _publish_every = PUBLISH_S

    def _publish(self, result: dict[str, Any] | Callable[[], dict[str, Any]],
                 force: bool = False) -> None:
        """The partial result, at most every PUBLISH_S (always with `force`). `result` may
        be a function that makes it: then it is made only when it is published, and the
        next one waits in proportion to what it cost (PUBLISH_SHARE)."""
        now = time.monotonic()
        if force or now - self._published >= self._publish_every:
            value = result() if callable(result) else result
            done = time.monotonic()
            self._published = done
            self._publish_every = max(PUBLISH_S, (done - now) / PUBLISH_SHARE)
            with self._lock:
                self.result_data = value

    def _dropped(self) -> int:
        try:
            return int(self.hub.snapshot()["totals"].get("dropped") or 0)
        except Exception:
            return 0

    def _bit_rates(self) -> tuple[int, int]:
        """(bit rate, data bit rate) the bus runs, as far as the adapter says, else the ones
        wanted."""
        settings = self.hub.snapshot().get("settings") or {}
        runs = settings.get("actual") or settings.get("wanted") or {}
        bitrate = max(1, int(runs.get("bitrate") or 500000))
        return bitrate, max(1, int(runs.get("data_bitrate") or bitrate))

    def _confirms(self) -> bool:
        """Whether the bus's adapter confirms the frames it sends: a frame's echo is then the
        moment it was on the wire. Of an adapter that doesn't (most python-can interfaces)
        the hub shows a frame as sent once its estimated time on the wire is over, and the
        answer of a quick device is there before that."""
        return (self.hub.snapshot().get("tx") or {}).get("confirms") is not False


def _least_ns(can_id: int, flags: int, length: int, rates: tuple[int, int]) -> int:
    """The shortest time (ns) a frame may take on the wire: frame_bits() counts the most
    stuff bits it can have, at most a fifth of it. Nothing that comes sooner after it was
    queued is an answer to it."""
    nominal, data = frame_bits(can_id, flags, length)
    return int(0.75e9 * (nominal / rates[0] + data / rates[1]))


# ---------------------------------------------------------------------------- canfdtest
class _Ping:
    __slots__ = ("n", "ref", "can_id", "flags", "data", "echo", "deadline", "overtaken",
                 "expected")

    def __init__(self, n: int, ref: int, can_id: int, flags: int, data: bytes,
                 deadline: int) -> None:
        self.n, self.ref, self.can_id, self.flags, self.data = n, ref, can_id, flags, data
        self.echo: Optional[Frame] = None
        self.deadline = deadline
        self.overtaken = False
        self.expected = bytes((b + 1) & 0xFF for b in data)


class _Echo:
    """canfdtest's generator side on a port: pings out, own echoes and the DUT's pongs
    in, matched by content; what went wrong into `problems`."""

    def __init__(self, port: HubPort, ping: int, pong: int, *, flags: int, length: int,
                 vary: bool, in_flight: int, reply_timeout_ns: int, max_age_ns: int,
                 ignore_other: bool, problems: Problems, clock: str = "auto") -> None:
        self.port = port
        self.ping, self.pong = ping, pong
        self.flags, self.length, self.vary = flags, length, vary
        self.in_flight = in_flight
        self.reply_timeout_ns = reply_timeout_ns
        self.max_age_ns = max_age_ns
        self.ignore_other = ignore_other
        self.problems = problems
        self.clock = clock
        self.out: list[_Ping] = []
        self.by_ref: dict[int, _Ping] = {}
        self.recent: deque[bytes] = deque(maxlen=256)
        self.counter = 0
        self.n = 0
        self.sent = self.ok = self.lost = self.no_echo = self.corrupt = self.out_of_order = 0
        self.duplicates = self.unexpected = self.tx_failed = self.echo_mismatch = 0
        self.other = self.error_frames = self.bus_offs = self.rx_before_echo = 0
        self.stale = 0
        self.latencies: list[float] = []
        self.clocks: dict[str, int] = {}
        self._lengths = [n for n in FD_LENGTHS if n] if flags & F_FD else list(range(1, 9))

    @property
    def completed(self) -> int:
        return self.ok + self.corrupt + self.lost + self.no_echo + self.tx_failed

    def room(self) -> bool:
        return len(self.out) < self.in_flight

    def send(self, now: int) -> Optional[str]:
        """One ping; the hub's refusal code, None when queued."""
        if self.vary:
            length = self._lengths[self.n % len(self._lengths)]
        else:
            length = self.length
        data = bytes((self.counter + i) & 0xFF for i in range(length))
        req = self.port.request(self.ping, data, flags=self.flags, max_age_ns=self.max_age_ns)
        code = self.port.send([req])[0]
        if code != "queued":
            return code
        self.n += 1
        p = _Ping(self.n, req.ref, self.ping, self.flags, data,
                  now + self.max_age_ns + self.reply_timeout_ns)
        self.out.append(p)
        self.by_ref[req.ref] = p
        self.counter = (self.counter + 1) & 0xFF
        self.sent += 1
        return None

    def handle(self, kind: str, payload: Any, now: int) -> None:
        if kind == "tx":
            p = self.by_ref.get(payload.get("ref"))
            if p is not None and payload.get("result") != "sent":
                self._drop(p)
                self.tx_failed += 1
                self.problems.add("tx-failed", n=p.n, result=payload.get("result"),
                                  error=payload.get("error", ""))
            return
        if kind != "frame":
            return
        f: Frame = payload
        if f.can_id & CAN_ERR_FLAG:
            self.error_frames += 1
            if f.can_id & CAN_ERR_BUSOFF:
                self.bus_offs += 1
            return
        if f.origin == self.port.session.id:
            self._own(f, now)
        elif f.can_id == self.pong and not f.flags & F_TX:
            self._pong(f, now)
        elif f.origin != self.port.session.id:
            self.other += 1
            if not self.ignore_other:
                self.unexpected += 1
                self.problems.add("unexpected-frame", id=fmt_id(f.can_id), data=f.data.hex(),
                                  seq=f.seq)

    def _own(self, f: Frame, now: int) -> None:
        for p in self.out:
            if p.echo is None:
                p.echo = f
                p.deadline = now + self.reply_timeout_ns
                if f.can_id != p.can_id or f.data != p.data:
                    self.echo_mismatch += 1
                    self.problems.add("echo-mismatch", n=p.n, expected=p.data.hex(),
                                      got=f.data.hex())
                return

    def _pong(self, f: Frame, now: int) -> None:
        best: Optional[tuple[int, int]] = None
        for i, p in enumerate(self.out):
            d = len(_diff(f.data, p.expected))
            if d == 0:
                best = (0, i)
                break
            if best is None or d < best[0]:
                best = (d, i)
        limit = max(1, max(len(f.data), self.length) // 2)
        if best is None or best[0] > limit:
            if not self.ok and not self.corrupt:
                # before the first answer of this run: a late one to an earlier run's frame
                self.stale += 1
            elif f.data in self.recent:
                self.duplicates += 1
                self.problems.add("duplicate", data=f.data.hex(), seq=f.seq)
            else:
                self.unexpected += 1
                self.problems.add("unexpected-reply", data=f.data.hex(), seq=f.seq)
            return
        d, i = best
        p = self.out[i]
        for older in self.out[:i]:
            older.overtaken = True
        if p.overtaken:
            self.out_of_order += 1
            self.problems.add("out-of-order", n=p.n, seq=f.seq)
        if p.echo is None:
            self.rx_before_echo += 1
        else:
            ns, clock = _hw_or_ts(p.echo, f, self.clock)
            self.clocks[clock] = self.clocks.get(clock, 0) + 1
            if len(self.latencies) < SAMPLES_MAX:
                self.latencies.append(ns / 1000)
        if d == 0:
            self.ok += 1
        else:
            self.corrupt += 1
            self.problems.add("corrupt", n=p.n, bytes=_diff(f.data, p.expected),
                              expected=p.expected.hex(), got=f.data.hex(), seq=f.seq)
        self.recent.append(p.expected)
        self._drop(p)

    def _drop(self, p: _Ping) -> None:
        if p in self.out:
            self.out.remove(p)
        self.by_ref.pop(p.ref, None)

    def expire(self, now: int) -> None:
        for p in [p for p in self.out if p.deadline <= now]:
            self._drop(p)
            if p.echo is None:
                self.no_echo += 1
                self.problems.add("no-echo", n=p.n, data=p.data.hex())
            else:
                self.lost += 1
                self.problems.add("lost", n=p.n, data=p.data.hex(), seq=p.echo.seq)

    def next_deadline(self) -> Optional[int]:
        return min((p.deadline for p in self.out), default=None)

    def stats(self) -> dict[str, Any]:
        return {"sent": self.sent, "completed": self.completed, "ok": self.ok,
                "lost": self.lost, "no_echo": self.no_echo, "corrupt": self.corrupt,
                "out_of_order": self.out_of_order, "duplicates": self.duplicates,
                "unexpected": self.unexpected, "tx_failed": self.tx_failed,
                "echo_mismatch": self.echo_mismatch, "other_frames": self.other,
                "error_frames": self.error_frames, "bus_offs": self.bus_offs,
                "rx_before_echo": self.rx_before_echo, "stale": self.stale,
                "outstanding": len(self.out),
                "latency_us": summarise(self.latencies), "clock": dict(self.clocks)}


@dataclass
class CanfdtestParams:
    ping_id: str = "77"            # canfdtest -i: the host's frames to the DUT
    pong_id: str = ""              # canfdtest -o: the DUT's answers ("": ping_id + 1)
    extended: bool = False         # -e: 29-bit identifiers
    fd: bool = False               # -d: CAN FD frames
    brs: bool = False              # -b: with the bit rate switch
    length: int = 0                # payload bytes (0: 8, CAN FD 64)
    vary_length: bool = False      # every length in turn
    in_flight: int = 50            # -f: frames out at once
    count: int = 1000              # -l: round trips (0: until duration_s or cancelled)
    duration_s: float = 0.0        # 0: no time limit
    reply_timeout_ms: int = 1000   # after the frame went out, the DUT's answer is lost
    ignore_other: bool = True      # -x: other frames on the bus are no fault
    stop_on_error: bool = False    # as canfdtest without -x: end at the first fault
    clock: str = "auto"            # time stamps for the latency: auto | hardware | software

    def check(self) -> None:
        if not 1 <= self.in_flight <= 250:
            raise bad("in_flight: 1 to 250.")
        if self.count < 0 or self.duration_s < 0 or (not self.count and not self.duration_s):
            raise bad("count or duration_s must be given (count 0 runs for duration_s).")
        if self.length and not len_ok(self.length, self.fd):
            raise bad("length: 1 to 8, or a CAN FD length with fd.")
        if self.brs and not self.fd:
            raise bad("brs needs fd.")
        if not 10 <= self.reply_timeout_ms <= 60_000:
            raise bad("reply_timeout_ms: 10 to 60000.")
        if self.clock not in ("auto", "hardware", "software"):
            raise bad("clock: auto, hardware or software.")


def _ping_pong(ping_text: str, pong_text: str, extended: bool) -> tuple[int, int]:
    ping = _id(ping_text, "ping_id", extended)
    if pong_text:
        pong = _id(pong_text, "pong_id", bool(ping & CAN_EFF_FLAG))
    else:
        width = CAN_EFF_MASK if ping & CAN_EFF_FLAG else CAN_SFF_MASK
        pong = (ping & CAN_EFF_FLAG) | ((plain_id(ping) + 1) & width)
    if pong == ping:
        raise bad("pong_id must differ from ping_id.")
    return ping, pong


class CanfdtestHost(_Base):
    """The host side of can-utils' canfdtest (-g): a DUT running `canfdtest` (or any
    firmware that answers ping_id + 1 with every byte + 1) is checked for order,
    content and loss."""

    kind = "canfdtest"
    Params = CanfdtestParams

    def prepare(self) -> None:
        p: CanfdtestParams = self.params
        self.ping, self.pong = _ping_pong(p.ping_id, p.pong_id, p.extended)
        self.flags = _flags(p.fd, p.brs)
        self.length = p.length or (64 if p.fd else 8)
        filters = () if not p.ignore_other else (exact_filter(self.ping), exact_filter(self.pong))
        self.p = self.port(filters=filters)
        self.require_tx(self.p, self.ping, self.flags)
        self.progress(0, p.count or int(p.duration_s * 1000))

    def run(self) -> None:
        p: CanfdtestParams = self.params
        problems = Problems()
        max_age = max(1, int(self.hub.bus.tx.max_age_ms)) * 1_000_000
        e = _Echo(self.p, self.ping, self.pong, flags=self.flags, length=self.length,
                  vary=p.vary_length, in_flight=p.in_flight,
                  reply_timeout_ns=p.reply_timeout_ms * 1_000_000, max_age_ns=max_age,
                  ignore_other=p.ignore_other, problems=problems, clock=p.clock)
        dropped0 = self._dropped()
        t0 = time.monotonic_ns()
        end = t0 + int(p.duration_s * 1e9) if p.duration_s else 0
        while not self.stopping():
            now = time.monotonic_ns()
            sending = (not p.count or e.sent < p.count) and (not end or now < end)
            while sending and e.room():
                code = e.send(now)
                if code is not None:
                    raise refusal_error(code)
                sending = (not p.count or e.sent < p.count) and (not end or now < end)
            if not sending and not e.out:
                break
            wait = 0.05
            deadline = e.next_deadline()
            if deadline is not None:
                wait = min(wait, max(0.0, (deadline - now) / 1e9))
            for kind, payload in _each(self.p.take(wait, self._stop)):
                e.handle(kind, payload, time.monotonic_ns())
            e.expire(time.monotonic_ns())
            if self.p.closed:
                break
            if p.count:
                self.progress(e.completed)
            else:
                self.progress(min(int((time.monotonic_ns() - t0) / 1e6),
                                  int(p.duration_s * 1000)))
            self._publish(functools.partial(self._result, e, problems, dropped0))
            if p.stop_on_error and len(problems):
                break
        result = self._result(e, problems, dropped0)
        self._publish(result, True)
        if len(problems):
            self.verdict = "fail"
        elif e.completed and not self.stopping() and e.completed >= p.count:
            self.verdict = "pass"      # (the count not reached in its time: no verdict)

    def _result(self, e: _Echo, problems: Problems, dropped0: int) -> dict[str, Any]:
        return {**e.stats(), "problems": problems.describe(), "host_lost": self.p.lost,
                "short_of_count": max(0, self.params.count - e.completed),
                "hub_dropped": self._dropped() - dropped0,
                "ping_id": fmt_id(self.ping), "pong_id": fmt_id(self.pong)}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("completed", 0)
        text = ngettext("{0} round trip: {1} good, {2} lost, {3} corrupt, {4} out of order.",
                        "{0} round trips: {1} good, {2} lost, {3} corrupt, {4} out of order.",
                        n).format(n, r.get("ok", 0), r.get("lost", 0) + r.get("no_echo", 0),
                                  r.get("corrupt", 0), r.get("out_of_order", 0))
        return text + _short_of(self, r)


# ---------------------------------------------------------------------------- sequence
@dataclass
class SequenceParams:
    id: str = "2"                  # cansequence -i
    mask: str = ""                 # hex over the identifier's bits ("": exactly id)
    extended: bool = False         # -e
    offset: int = 0                # the counter's first byte
    width: int = 1                 # its bytes (cansequence: 1)
    byteorder: str = "little"
    step: int = 1
    modulus: int = 0               # it wraps here (0: 256 ** width)
    count: int = 0                 # frames to check (0: until duration_s or cancelled)
    duration_s: float = 10.0
    idle_timeout_s: float = 0.0    # end when nothing came for this long (0: never)
    max_problems: int = 0          # cansequence -q: end after this many (0: never)

    def check(self) -> None:
        if not 1 <= self.width <= 8 or not 0 <= self.offset <= 63:
            raise bad("width: 1 to 8; offset: 0 to 63.")
        if self.byteorder not in ("little", "big"):
            raise bad("byteorder: little or big.")
        if self.step < 1 or self.modulus < 0:
            raise bad("step: at least 1; modulus: 0 or more.")
        if self.count < 0 or self.duration_s < 0 or (not self.count and not self.duration_s):
            raise bad("count or duration_s must be given.")
        if self.idle_timeout_s < 0 or self.max_problems < 0:
            raise bad("idle_timeout_s and max_problems: 0 or more.")


class SequenceCheck(_Base):
    """cansequence's receiving side: a DUT sends a counter in its frames; every gap,
    repeat and step back is reported, with the loss on this side apart."""

    kind = "sequence"
    Params = SequenceParams
    transmits = False

    def prepare(self) -> None:
        p: SequenceParams = self.params
        self.ident = _id(p.id, "id", p.extended)
        self.mask = _mask(p.mask, "mask", self.ident)
        self.modulus = p.modulus or 256 ** p.width
        self.p = self.port(may_tx=False, want_own=False,
                           filters=((self.ident & ~CAN_RTR_FLAG, self.mask),))
        self.progress(0, p.count or int(p.duration_s * 1000))

    def run(self) -> None:
        p: SequenceParams = self.params
        problems = Problems()
        state: dict[int, list[Any]] = {}   # can_id -> [expected, last counter, first, wraps]
        counts = {"received": 0, "in_sequence": 0, "gaps": 0, "missing": 0, "repeated": 0,
                  "backwards": 0, "short": 0, "error_frames": 0}
        intervals: list[float] = []
        clocks: dict[str, int] = {}
        last: dict[int, Frame] = {}
        dropped0 = self._dropped()
        t0 = time.monotonic()
        last_rx = t0
        idle = False
        while not self.stopping():
            now = time.monotonic()
            if p.duration_s and now - t0 >= p.duration_s:
                break
            if p.idle_timeout_s and now - last_rx >= p.idle_timeout_s:
                idle = True
                break
            for kind, f in _each(self.p.take(0.1, self._stop)):
                if kind != "frame":
                    continue
                if f.can_id & CAN_ERR_FLAG:
                    counts["error_frames"] += 1
                    continue
                if f.can_id & CAN_RTR_FLAG:
                    continue
                last_rx = time.monotonic()
                counts["received"] += 1
                end = p.offset + p.width
                if f.length < end:
                    counts["short"] += 1
                    problems.add("short", id=fmt_id(f.can_id), len=f.length, seq=f.seq)
                    continue
                value = int.from_bytes(f.data[p.offset:end],
                                       "big" if p.byteorder == "big" else "little")
                prev = last.get(f.can_id)
                if prev is not None:
                    ns, clock = _hw_or_ts(prev, f, "auto")
                    clocks[clock] = clocks.get(clock, 0) + 1
                    if len(intervals) < SAMPLES_MAX:
                        intervals.append(ns / 1e6)
                last[f.can_id] = f
                st = state.get(f.can_id)
                if st is None:
                    state[f.can_id] = [(value + p.step) % self.modulus, value, value, 0]
                    counts["in_sequence"] += 1
                    continue
                expected = st[0]
                if value == expected:
                    counts["in_sequence"] += 1
                    if value < st[1]:
                        st[3] += 1
                else:
                    ahead = (value - expected) % self.modulus
                    if value == st[1]:
                        counts["repeated"] += 1
                        problems.add("repeated", id=fmt_id(f.can_id), got=value, seq=f.seq,
                                     ts=str(f.ts))
                    elif ahead < self.modulus // 2:
                        missing = max(1, ahead // p.step)
                        counts["gaps"] += 1
                        counts["missing"] += missing
                        problems.add("gap", id=fmt_id(f.can_id), expected=expected, got=value,
                                     missing=missing, seq=f.seq, ts=str(f.ts))
                    else:
                        counts["backwards"] += 1
                        problems.add("backwards", id=fmt_id(f.can_id), expected=expected,
                                     got=value, seq=f.seq, ts=str(f.ts))
                st[0] = (value + p.step) % self.modulus
                st[1] = value
            if self.p.closed:
                break
            if p.count:
                self.progress(min(counts["received"], p.count))
                if counts["received"] >= p.count:
                    break
            else:
                self.progress(min(int((time.monotonic() - t0) * 1000), int(p.duration_s * 1000)))
            self._publish(functools.partial(self._result, counts, problems, intervals,
                                            clocks, state, dropped0, False))
            if p.max_problems and len(problems) >= p.max_problems:
                break
        result = self._result(counts, problems, intervals, clocks, state, dropped0, idle)
        self._publish(result, True)
        if not counts["received"]:
            self.verdict = "fail"
        elif len(problems):
            self.verdict = "fail"
        elif not self.stopping() and counts["received"] >= p.count:
            self.verdict = "pass"      # (the count not reached: no verdict)

    def _result(self, counts: dict[str, int], problems: Problems, intervals: list[float],
                clocks: dict[str, int], state: dict[int, list[Any]], dropped0: int,
                idle: bool) -> dict[str, Any]:
        host = self.p.lost + max(0, self._dropped() - dropped0)
        return {**counts, "problems": problems.describe(),
                "ids": {fmt_id(k): {"first": v[2], "last": v[1], "wraps": v[3]}
                        for k, v in list(state.items())[:64]},
                "interval_ms": summarise(intervals), "clock": dict(clocks),
                "host_lost": host, "idle": idle,
                "short_of_count": max(0, self.params.count - counts["received"])}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("received", 0)
        text = ngettext("{0} frame: {1} gaps ({2} missing), {3} repeated, {4} out of order.",
                        "{0} frames: {1} gaps ({2} missing), {3} repeated, {4} out of order.",
                        n).format(n, r.get("gaps", 0), r.get("missing", 0),
                                  r.get("repeated", 0), r.get("backwards", 0))
        if r.get("host_lost"):
            text += " " + ngettext("{0} frame was lost on this side: that gap is not the "
                                   "DUT's.", "{0} frames were lost on this side: those gaps "
                                   "are not the DUT's.", r["host_lost"]).format(r["host_lost"])
        return text + _short_of(self, r)


def _short_of(job: Job, result: dict[str, Any]) -> str:
    """For the summary of a job that ended before the number of frames asked for came."""
    n = result.get("short_of_count", 0)
    if not n or not job.finished or job.verdict:
        return ""
    return " " + ngettext("{0} frame is missing to the count asked for: no verdict.",
                          "{0} frames are missing to the count asked for: no verdict.",
                          n).format(n)


# ---------------------------------------------------------------------------- id sweep
class _Filter:
    __slots__ = ("can_id", "mask", "rtr")

    def __init__(self, can_id: int, mask: int, rtr: Optional[bool]) -> None:
        self.can_id, self.mask, self.rtr = can_id, mask, rtr

    def accepts(self, probe: int) -> bool:
        if (probe & CAN_EFF_FLAG) != (self.can_id & CAN_EFF_FLAG):
            return False
        if self.rtr is not None and bool(probe & CAN_RTR_FLAG) != self.rtr:
            return False
        return (probe & self.mask) == (self.can_id & self.mask)


def _filter(item: Any, i: int) -> _Filter:
    rtr: Optional[bool] = None
    if isinstance(item, str):
        ident, _sep, mask = item.partition("/")
    elif isinstance(item, dict):
        ident, mask = str(item.get("id", "")), str(item.get("mask", ""))
        if item.get("rtr") is not None:
            rtr = bool(item["rtr"])
    else:
        raise bad(f"filters[{i}]: \"id/mask\" or {{\"id\", \"mask\"}}.")
    can_id = _id(ident.strip(), f"filters[{i}]")
    full = _mask(mask, f"filters[{i}]", can_id) & ~CAN_EFF_FLAG
    return _Filter(can_id, full, rtr)


@dataclass
class SweepParams:
    ids: str = ""                  # ranges: "100-1FF, 7DF, 18DA0000x-18DA00FFx"
    filters: list[Any] = field(default_factory=list)   # "120/7F0" or {id, mask, rtr}
    neighbours: bool = True        # a filter's identifier and its one-bit-off neighbours
    both_formats: bool = False     # each probe in the other format as well (11 <-> 29 bit)
    rtr: bool = False              # each probe as a remote frame as well
    data: str = "0000000000000000"
    reply_id: str = ""             # the DUT answers a probe it took with this identifier
    reply_offset: int = 1          # ... or with the probe's identifier + this
    reply_timeout_ms: int = 50
    in_flight: int = 4             # probes out at once (with reply_offset only)
    max_probes: int = 4096

    def check(self) -> None:
        if not self.ids.strip() and not self.filters:
            raise bad("Give ids (ranges) or filters to probe.")
        if not 1 <= self.reply_timeout_ms <= 10_000:
            raise bad("reply_timeout_ms: 1 to 10000.")
        if not 1 <= self.in_flight <= 32 or not 1 <= self.max_probes <= 65_536:
            raise bad("in_flight: 1 to 32; max_probes: 1 to 65536.")


class _Probe:
    __slots__ = ("can_id", "ref", "expected", "reacted", "late", "latency_us", "echo",
                 "deadline", "refused", "reply", "earliest")

    def __init__(self, can_id: int, expected: Optional[bool]) -> None:
        self.can_id = can_id
        self.expected = expected
        self.reacted = False
        self.late = False
        self.latency_us: Optional[float] = None
        self.echo: Optional[Frame] = None
        self.deadline = 0
        self.refused = ""
        self.ref = 0
        self.reply = 0
        self.earliest = 0     # (perf_counter_ns) it can't have been answered before then


class IdSweep(_Base):
    """Acceptance filter test: sends probe frames and watches which ones the DUT reacts
    to (its reply: a fixed identifier, or the probe's + an offset); with the filters the
    DUT should have, every difference is listed."""

    kind = "id-sweep"
    Params = SweepParams

    def prepare(self) -> None:
        p: SweepParams = self.params
        self.filters = [_filter(item, i) for i, item in enumerate(p.filters)]
        self.data = _hex(p.data, "data")
        if len(self.data) > 8:
            raise bad("data: at most 8 bytes.")
        self.fixed_reply = _id(p.reply_id, "reply_id") if p.reply_id else 0
        self.probes, self.truncated = self._probes(p)
        # (no filter, not for a fixed answer identifier either: a session's filters go for
        # its own echoes too, and each probe's has the probe's identifier)
        self.p = self.port()
        # (a probe that may not be sent is listed as refused; none may: no sweep)
        code: Optional[str] = None
        for pr in self.probes:
            code = self.p.refusal(pr.can_id)
            if code != "id-not-allowed":
                break
        if code:
            raise refusal_error(code)
        self.progress(0, len(self.probes))

    def _probes(self, p: SweepParams) -> tuple[list[_Probe], bool]:
        """The probes, at most max_probes, and whether that left identifiers out."""
        ids: list[int] = []
        cut = False
        if p.ids.strip():
            try:
                ranges = allow_ids_ranges(p.ids)
            except ConfigError as e:
                raise bad(f"ids: {e}") from None
            for n, (low, high) in enumerate(ranges, 1):
                if high - low + 1 > p.max_probes:
                    high = low + p.max_probes - 1
                    cut = True
                ids.extend(range(low, high + 1))
                if len(ids) > 4 * p.max_probes:
                    cut = cut or n < len(ranges)
                    break
        for flt in self.filters:
            ids.append(flt.can_id)
            if p.neighbours:
                bits = 29 if flt.can_id & CAN_EFF_FLAG else 11
                ids.extend(flt.can_id ^ (1 << b) for b in range(bits))
        more: list[int] = []
        for can_id in ids:
            more.append(can_id)
            if p.both_formats:
                if can_id & CAN_EFF_FLAG:
                    more.append((plain_id(can_id) >> 18) & CAN_SFF_MASK)
                    more.append(plain_id(can_id) & CAN_SFF_MASK)
                else:
                    more.append(CAN_EFF_FLAG | can_id)
                    more.append(CAN_EFF_FLAG | (can_id << 18))
        if p.rtr:
            more = [x for can_id in more for x in (can_id, can_id | CAN_RTR_FLAG)]
        seen: set[int] = set()
        out: list[_Probe] = []
        for can_id in more:
            if can_id in seen:
                continue
            seen.add(can_id)
            expected = any(f.accepts(can_id) for f in self.filters) if self.filters else None
            out.append(_Probe(can_id, expected))
        return out[:p.max_probes], cut or len(out) > p.max_probes

    def _reply_id(self, can_id: int) -> int:
        if self.fixed_reply:
            return self.fixed_reply
        width = CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK
        return (can_id & CAN_EFF_FLAG) | ((plain_id(can_id) + self.params.reply_offset) & width)

    def run(self) -> None:
        p: SweepParams = self.params
        in_flight = 1 if self.fixed_reply else p.in_flight
        confirms, rates = self._confirms(), self._bit_rates()
        timeout = p.reply_timeout_ms * 1_000_000
        max_age = max(1, int(self.hub.bus.tx.max_age_ms)) * 1_000_000
        out: list[_Probe] = []
        by_ref: dict[int, _Probe] = {}
        finished: deque[_Probe] = deque(maxlen=64)   # for late replies
        queue = deque(self.probes)
        done = 0
        others = 0
        while not self.stopping() and (queue or out):
            now = time.monotonic_ns()
            while queue and len(out) < in_flight:
                pr = queue[0]
                pr.reply = self._reply_id(pr.can_id)
                if any(o.reply == pr.reply for o in out):
                    break
                queue.popleft()
                rtr = bool(pr.can_id & CAN_RTR_FLAG)
                req = self.p.request(pr.can_id, b"" if rtr else self.data,
                                     length=len(self.data), max_age_ns=max_age)
                pr.earliest = time.perf_counter_ns() + _least_ns(pr.can_id, 0, len(self.data),
                                                                 rates)
                code = self.p.send([req])[0]
                if code != "queued":
                    if code in ("id-not-allowed", "bad-frame", "bad-length"):
                        pr.refused = code
                        done += 1
                        continue
                    raise refusal_error(code)
                pr.ref = req.ref
                pr.deadline = now + max_age + timeout
                out.append(pr)
                by_ref[req.ref] = pr
            wait = 0.05
            if out:
                wait = min(wait, max(0.0, (min(o.deadline for o in out) - now) / 1e9))
            for kind, payload in _each(self.p.take(wait, self._stop)):
                t = time.monotonic_ns()
                if kind == "tx":
                    pr2 = by_ref.get(payload.get("ref"))
                    if pr2 is not None and payload.get("result") != "sent":
                        pr2.refused = str(payload.get("result"))
                        if pr2 in out:
                            out.remove(pr2)
                            done += 1
                    continue
                if kind != "frame":
                    continue
                f: Frame = payload
                if f.can_id & CAN_ERR_FLAG:
                    continue
                if f.origin == self.p.session.id:
                    for o in out:
                        if o.echo is None and o.can_id == f.can_id:
                            o.echo = f
                            o.deadline = t + timeout
                            break
                    continue
                # (a fixed answer identifier: only after the probe went out, else it is the
                # answer to the one before)
                hit = next((o for o in out if o.reply == f.can_id and (
                    o.echo is not None or not self.fixed_reply
                    or not confirms and time.perf_counter_ns() >= o.earliest)), None)
                if hit is not None:
                    hit.reacted = True
                    if hit.echo is not None:
                        hit.latency_us = _hw_or_ts(hit.echo, f, "auto")[0] / 1000
                    out.remove(hit)
                    finished.append(hit)
                    done += 1
                    continue
                late = next((o for o in finished if o.reply == f.can_id and not o.reacted), None)
                if late is not None:
                    late.late = True
                else:
                    others += 1
            t = time.monotonic_ns()
            for o in [o for o in out if o.deadline <= t]:
                out.remove(o)
                finished.append(o)
                done += 1
            if self.p.closed:
                break
            self.progress(done)
            self._publish(functools.partial(self._result, others))
        self._publish(self._result(others), True)
        r = self.result_data
        if self.filters:
            if r["unexpected_accept_count"] or r["unexpected_reject_count"]:
                self.verdict = "fail"
            elif not self.stopping() and not self.truncated:
                self.verdict = "pass"

    def _result(self, others: int) -> dict[str, Any]:
        tried = [pr for pr in self.probes if pr.ref and not pr.refused]
        reacted = [pr.can_id for pr in tried if pr.reacted]
        rejected = [pr.can_id for pr in tried if not pr.reacted]
        bad_accept = [pr.can_id for pr in tried if pr.expected is False and pr.reacted]
        bad_reject = [pr.can_id for pr in tried if pr.expected is True and not pr.reacted]
        rows = [{"id": fmt_id(pr.can_id), "ext": bool(pr.can_id & CAN_EFF_FLAG),
                 "rtr": bool(pr.can_id & CAN_RTR_FLAG), "expected": pr.expected,
                 "reacted": pr.reacted, "late": pr.late, "latency_us": pr.latency_us,
                 "refused": pr.refused} for pr in self.probes if pr.ref or pr.refused][:ROWS_MAX]
        return {"probes": len(self.probes), "tried": len(tried), "reacted": len(reacted),
                "refused": sum(1 for pr in self.probes if pr.refused),
                "late": sum(1 for pr in tried if pr.late),
                "accepted": _ranges(reacted), "rejected": _ranges(rejected),
                "unexpected_accept": _ranges(bad_accept), "unexpected_reject": _ranges(bad_reject),
                "unexpected_accept_count": len(bad_accept),
                "unexpected_reject_count": len(bad_reject),
                "other_frames": others, "truncated": self.truncated, "rows": rows}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("tried", 0)
        text = ngettext("{0} probe, the DUT reacted to {1}.",
                        "{0} probes, the DUT reacted to {1}.", n).format(n, r.get("reacted", 0))
        if self.filters:
            text += " " + _("{0} should have been filtered out, {1} should have passed.").format(
                r.get("unexpected_accept_count", 0), r.get("unexpected_reject_count", 0))
        if self.truncated:
            count = r.get("probes", 0)
            text += " " + ngettext(
                "Not every identifier was tried: the sweep was cut at {0} probe.",
                "Not every identifier was tried: the sweep was cut at {0} probes.",
                count).format(count)
        return text


# ---------------------------------------------------------------------------- generator
@dataclass
class GeneratorParams:
    id_mode: str = "random"        # cangen -I: fixed | increment | random
    id: str = "123"                # the fixed identifier
    id_min: str = "0"              # increment / random: from ...
    id_max: str = "7FF"            # ... to (an "x" suffix: 29 bit)
    extended: bool = False         # -e
    mix_formats: bool = False      # random 11 / 29 bit (random identifiers)
    len_mode: str = "random"       # -L: fixed | increment | random
    length: int = 8
    raw_dlc: bool = False          # -8: classic frames with a DLC of 9..15 (8 data bytes)
    data_mode: str = "random"      # -D: fixed | increment | random
    data: str = ""                 # fixed payload (hex, repeated to the length)
    fd: bool = False               # -f
    brs: bool = False              # -b
    rtr: bool = False              # -R: remote frames
    count: int = 0                 # -n: frames (0: until duration_s or cancelled)
    duration_s: float = 10.0
    gap_ms: float = 200.0          # -g: between bursts
    burst: int = 1                 # frames per burst
    target_load_percent: float = 0.0   # pace by bus load instead (0: bursts and gaps)
    seed: int = 0                  # random generator seed (0: a new one)
    max_outstanding: int = 256     # frames of this job queued in the hub at most

    def check(self) -> None:
        for name in ("id_mode", "len_mode", "data_mode"):
            if getattr(self, name) not in ("fixed", "increment", "random"):
                raise bad(f"{name}: fixed, increment or random.")
        if self.count < 0 or self.duration_s < 0 or (not self.count and not self.duration_s):
            raise bad("count or duration_s must be given.")
        if self.rtr and self.fd:
            raise bad("CAN FD has no remote frames.")
        if self.raw_dlc and self.fd:
            raise bad("raw_dlc is for classic frames.")
        if self.brs and not self.fd:
            raise bad("brs needs fd.")
        if not len_ok(self.length, self.fd) and not (self.raw_dlc and 9 <= self.length <= 15):
            raise bad("length: 0 to 8 (raw_dlc: to 15), or a CAN FD length with fd.")
        if not 0 <= self.gap_ms <= 3_600_000 or not 1 <= self.burst <= 10_000:
            raise bad("gap_ms: 0 to 3600000; burst: 1 to 10000.")
        if not 0 <= self.target_load_percent <= 100:
            raise bad("target_load_percent: 0 to 100.")
        if not 1 <= self.max_outstanding <= 10_000:
            raise bad("max_outstanding: 1 to 10000.")


class Generator(_Base):
    """cangen-like traffic through the hub (its queues, window, rate limit, and its
    tx.max_load_percent ceiling for generated traffic): bursts with gaps, or paced to a
    target bus load."""

    kind = "generator"
    Params = GeneratorParams

    def prepare(self) -> None:
        p: GeneratorParams = self.params
        self.ident = _id(p.id, "id", p.extended)
        low, high = _id(p.id_min, "id_min"), _id(p.id_max, "id_max")
        self.low, self.high = plain_id(low), plain_id(high)
        # (29 bit for one limit is 29 bit for the range)
        self.ext = p.extended or bool((low | high | self.ident) & CAN_EFF_FLAG)
        if self.high < self.low:
            raise bad("id_max must not be below id_min.")
        self.fixed = _hex(p.data, "data")
        self.flags = _flags(p.fd, p.brs)
        self.rng = random.Random(p.seed or None)  # noqa: S311 (test traffic, not secrets)
        self.p = self.port(filters=NO_FRAMES, want_own=False)
        self.require_tx(self.p, self.ident if p.id_mode == "fixed" else
                        self.low | (CAN_EFF_FLAG if self.ext else 0), self.flags)
        self.n = 0
        self.next_id = self.low
        self.counter = 0
        self.progress(0, p.count or int(p.duration_s * 1000))

    def _frame(self) -> tuple[int, int, int, bytes]:
        p: GeneratorParams = self.params
        ext = self.ext
        if p.id_mode == "fixed":
            can_id = self.ident
        else:
            if p.mix_formats:
                ext = self.rng.random() < 0.5
            width = CAN_EFF_MASK if ext else CAN_SFF_MASK
            if p.id_mode == "increment":
                num = self.next_id
                self.next_id = self.low if self.next_id >= self.high else self.next_id + 1
            else:
                num = self.rng.randint(self.low, self.high)
            can_id = (num & width) | (CAN_EFF_FLAG if ext else 0)
        flags = self.flags
        if p.fd:
            choices = list(FD_LENGTHS)
        else:
            choices = list(range(16 if p.raw_dlc else 9))
        if p.len_mode == "fixed":
            dlc_len = p.length
        elif p.len_mode == "increment":
            dlc_len = choices[self.n % len(choices)]
        else:
            dlc_len = self.rng.choice(choices)
        length = dlc_len
        if not p.fd and dlc_len > 8:
            flags |= dlc_len << F_RAW_DLC_SHIFT
            length = 8
        elif p.fd:
            length = fd_length(dlc_len)
        if p.rtr:
            return can_id | CAN_RTR_FLAG, flags & ~(0x0F << F_RAW_DLC_SHIFT), min(length, 8), b""
        if p.data_mode == "fixed":
            base = self.fixed or b"\0"
            data = (base * (length // len(base) + 1))[:length]
        elif p.data_mode == "increment":
            data = self.counter.to_bytes(8, "little")[:length].ljust(length, b"\0")
            self.counter = (self.counter + 1) & 0xFFFFFFFFFFFFFFFF
        else:
            data = bytes(self.rng.getrandbits(8) for _i in range(length))
        return can_id, flags, length, data

    def run(self) -> None:
        p: GeneratorParams = self.params
        bitrate, data_rate = self._bit_rates()
        ceiling = float(self.hub.bus.tx.max_load_percent or 0)
        patience = GIVE_UP_S + max(0, int(self.hub.bus.tx.max_age_ms)) / 1000
        pending: dict[int, float] = {}       # ref -> busy seconds of the frame
        results = {"sent": 0, "expired": 0, "flushed": 0}
        refused: dict[str, int] = {}
        failed: dict[str, int] = {}
        counts = {"requested": 0, "held": 0, "error_frames": 0}
        busy_sent = 0.0
        busy_queued = 0.0
        load_max = 0.0
        t0 = time.monotonic()
        next_burst = last_pass = t0
        last_result = t0                     # when a frame was queued or had its result, lately
        end = t0 + p.duration_s if p.duration_s else 0.0
        stop_submit = False
        while not self.stopping():
            now = time.monotonic()
            if (p.count and counts["requested"] >= p.count) or (end and now >= end):
                stop_submit = True
            if stop_submit and not pending:
                break
            if stop_submit and ((end and now >= end + GIVE_UP_S)
                                or now - last_result >= patience):
                break   # what is still queued: reported as outstanding
            wait = 0.05
            if not stop_submit:
                held = ceiling and self.hub.load_percent() > ceiling
                allowed = p.target_load_percent / 100 * (now - t0)
                if held or allowed - busy_queued > p.target_load_percent / 100:
                    # (held back, or more than 1 s behind: no catching up)
                    busy_queued = max(busy_queued, allowed)
                if held:
                    counts["held"] += 1
                elif p.target_load_percent:
                    batch: list[tuple[int, int, int, bytes]] = []
                    while (busy_queued < allowed + 0.002 and len(pending) + len(batch)
                           < p.max_outstanding
                           and not (p.count and counts["requested"] + len(batch) >= p.count)):
                        frame = self._frame()
                        self.n += 1
                        busy_queued += self._busy(frame, bitrate, data_rate)
                        batch.append(frame)
                    self._submit(batch, pending, refused, counts, bitrate, data_rate)
                    wait = 0.002
                elif now >= next_burst:
                    room = p.max_outstanding - len(pending)
                    burst = p.burst if p.gap_ms else max(p.burst, int((now - last_pass)
                                                                      * PASS_FPS))
                    size = min(burst, room)
                    last_pass = now
                    if p.count:
                        size = min(size, p.count - counts["requested"])
                    if size < p.burst and not p.count:
                        counts["held"] += 1
                    frames = []
                    for _i in range(max(0, size)):
                        frames.append(self._frame())
                        self.n += 1
                    self._submit(frames, pending, refused, counts, bitrate, data_rate)
                    next_burst += p.gap_ms / 1000
                    if next_burst < now - 1.0:
                        next_burst = now     # (fell far behind: no catching-up burst)
                    if not p.gap_ms:
                        next_burst = now + PASS_S
                    if p.gap_ms or room > 0:    # (none: until a result comes)
                        wait = max(0.0, min(wait, next_burst - time.monotonic()))
                elif p.gap_ms:
                    wait = max(0.0, min(wait, next_burst - now))
                else:    # (every result would end a take(): they come together after it)
                    self.sleep(next_burst - now)
                    wait = 0.0
            if not stop_submit:
                last_result = time.monotonic()
            for kind, payload in _each(self.p.take(wait, self._stop)):
                if kind == "frame":
                    if payload.can_id & CAN_ERR_FLAG:
                        counts["error_frames"] += 1
                    continue
                if kind != "tx":
                    continue
                busy = pending.pop(payload.get("ref"), None)
                if busy is None:
                    continue
                last_result = time.monotonic()
                result = str(payload.get("result"))
                if result == "sent":
                    results["sent"] += 1
                    busy_sent += busy
                elif result in ("expired", "flushed"):
                    results[result] += 1
                elif result == "failed":
                    error = str(payload.get("error") or "failed")
                    failed[error] = failed.get(error, 0) + 1
                else:
                    refused[result] = refused.get(result, 0) + 1
            if self.p.closed:
                break
            load_max = max(load_max, float(self.hub.load_percent()))
            elapsed = max(1e-6, time.monotonic() - t0)
            if p.count:
                self.progress(min(counts["requested"], p.count))
            else:
                self.progress(min(int(elapsed * 1000), int(p.duration_s * 1000)))
            self._publish(functools.partial(self._result, counts, results, refused, failed,
                                            pending, elapsed, busy_sent, load_max))
        elapsed = max(1e-6, time.monotonic() - t0)
        self._publish(self._result(counts, results, refused, failed, pending, elapsed,
                                   busy_sent, load_max), True)

    @staticmethod
    def _busy(frame: tuple[int, int, int, bytes], bitrate: int, data_rate: int) -> float:
        nominal, data = frame_bits(frame[0], frame[1], frame[2])
        return nominal / bitrate + data / data_rate

    def _submit(self, frames: list[tuple[int, int, int, bytes]], pending: dict[int, float],
                refused: dict[str, int], counts: dict[str, int], bitrate: int,
                data_rate: int) -> None:
        if not frames:
            return
        reqs = [self.p.request(c, d, flags=fl, length=ln) for c, fl, ln, d in frames]
        codes = self.p.send(reqs)
        counts["requested"] += len(reqs)
        for req, code, frame in zip(reqs, codes, frames, strict=True):
            if code == "queued":
                pending[req.ref] = self._busy(frame, bitrate, data_rate)
            elif code in ("stopped", "listen-only", "tx-disabled", "not-allowed", "locked",
                          "fd-on-classic-bus", "raw-dlc-off"):
                raise refusal_error(code)
            else:
                refused[code] = refused.get(code, 0) + 1

    def _result(self, counts: dict[str, int], results: dict[str, int], refused: dict[str, int],
                failed: dict[str, int], pending: dict[int, float], elapsed: float,
                busy_sent: float, load_max: float) -> dict[str, Any]:
        return {**counts, **results, "refused": dict(refused), "failed": dict(failed),
                "outstanding": len(pending), "elapsed_s": round(elapsed, 3),
                "rate_fps": round(results["sent"] / elapsed, 1),
                "load_percent": round(min(100.0, 100 * busy_sent / elapsed), 2),
                "bus_load_max_percent": round(load_max, 2)}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("sent", 0)
        return ngettext("{0} frame sent ({1:.0f} frames/s, this job's bus load {2:.1f} %).",
                        "{0} frames sent ({1:.0f} frames/s, this job's bus load {2:.1f} %).",
                        n).format(n, r.get("rate_fps", 0.0), r.get("load_percent", 0.0))


# ---------------------------------------------------------------------------- matrix
_TIMING_KEYS = ("bitrate", "sample_point", "sjw", "fd", "data_bitrate", "data_sample_point",
                "data_sjw", "tq", "prop_seg", "phase_seg1", "phase_seg2", "data_tq",
                "data_prop_seg", "data_phase_seg1", "data_phase_seg2")


@dataclass
class MatrixParams:
    steps: list[dict[str, Any]] = field(default_factory=list)   # BusSettings timing fields
    bitrates: list[int] = field(default_factory=list)            # or every combination of
    sample_points: list[float] = field(default_factory=list)     # these (0: the adapter's)
    data_bitrates: list[int] = field(default_factory=list)
    data_sample_points: list[float] = field(default_factory=list)
    exchange: str = "echo"         # echo: canfdtest round trips; listen: the DUT's frames
    ping_id: str = "77"
    pong_id: str = ""
    extended: bool = False
    brs: bool = True               # CAN FD steps: pings with the bit rate switch
    rounds: int = 20
    in_flight: int = 1
    reply_timeout_ms: int = 300
    listen_ms: int = 1000          # listen exchange: how long
    min_frames: int = 1            # ... and how many valid frames pass
    settle_ms: int = 700           # after the bus was set up
    step_timeout_s: float = 5.0
    stop_on_fail: bool = False

    def check(self) -> None:
        if self.exchange not in ("echo", "listen"):
            raise bad("exchange: echo or listen.")
        if not self.steps and not self.bitrates:
            raise bad("Give steps, or bitrates (with sample_points, data_bitrates ...).")
        for i, step in enumerate(self.steps):
            if not isinstance(step, dict) or set(step) - set(_TIMING_KEYS):
                raise bad(f"steps[{i}]: an object with {', '.join(_TIMING_KEYS)}.")
        if not 1 <= self.rounds <= 10_000 or not 1 <= self.in_flight <= 50:
            raise bad("rounds: 1 to 10000; in_flight: 1 to 50.")
        if not 0 <= self.settle_ms <= 10_000 or not 0.5 <= self.step_timeout_s <= 600:
            raise bad("settle_ms: 0 to 10000; step_timeout_s: 0.5 to 600.")


class TimingMatrix(_Base):
    """For each bit timing of a list: sets the bus up (through the hub's settings path,
    holding the settings lock), runs a short echo exchange with the DUT (or counts its
    frames), records pass / fail with the error counters; puts the settings back. The
    other settings are the bus's, but transmitter delay compensation: its values belong to
    one data bit timing, so each CAN FD step leaves it to the driver (as BitrateScan)."""

    kind = "timing-matrix"
    Params = MatrixParams
    configures = True

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.transmits = self.params.exchange == "echo"

    def _steps(self) -> list[dict[str, Any]]:
        p: MatrixParams = self.params
        if p.steps:
            out = [dict(s) for s in p.steps]
        else:
            out = []
            for b in p.bitrates:
                for sp in p.sample_points or [0.0]:
                    if p.data_bitrates:
                        for db in p.data_bitrates:
                            for dsp in p.data_sample_points or [0.0]:
                                out.append({"bitrate": b, "sample_point": sp, "fd": True,
                                            "data_bitrate": db, "data_sample_point": dsp})
                    else:
                        out.append({"bitrate": b, "sample_point": sp})
        if len(out) > 64:
            raise bad("At most 64 steps.")
        return out

    def prepare(self) -> None:
        p: MatrixParams = self.params
        self.steps = self._steps()
        self.ping, self.pong = _ping_pong(p.ping_id, p.pong_id, p.extended)
        self.progress(0, len(self.steps))
        if self.transmits:
            probe = self.port()
            self.require_tx(probe, self.ping)
            self.drop_port(probe)
        per_step = p.settle_ms / 1000 + p.step_timeout_s + 2
        self.hold_config(len(self.steps) * per_step + 30)

    def run(self) -> None:
        p: MatrixParams = self.params
        base = self._restore or BusSettings()
        rows: list[dict[str, Any]] = []
        for i, step in enumerate(self.steps):
            if self.stopping():
                break
            settings = self._settings(base, step)
            row = self._run_step(settings, step)
            rows.append(row)
            self.progress(i + 1)
            self._publish(self._result(rows), True)
            if p.stop_on_fail and not row["pass"]:
                break
        self._publish(self._result(rows), True)

    def _settings(self, base: BusSettings, step: dict[str, Any]) -> BusSettings:
        reset = {k: 0 for k in ("sample_point", "sjw", "data_sample_point", "data_sjw", "tq",
                                "prop_seg", "phase_seg1", "phase_seg2", "data_tq",
                                "data_prop_seg", "data_phase_seg1", "data_phase_seg2")}
        values: dict[str, Any] = {**reset, "fd": False}
        values.update(step)
        if values.get("data_bitrate") or values.get("data_tq"):
            values["fd"] = True
        if values["fd"]:
            # (the bus's tdco puts the secondary sample point into its own data bit: at a
            # faster step's it lands outside the bit, and the step would fail for that)
            values.update(tdc_mode="", tdcv=0, tdco=0, tdcf=0)
        if self.transmits:
            values["listen_only"] = False
        values["one_shot"] = False
        try:
            return fd_consistent(dataclasses.replace(base, **values))
        except TypeError as e:
            raise bad(f"steps: {e}") from None

    def _run_step(self, settings: BusSettings, step: dict[str, Any]) -> dict[str, Any]:
        p: MatrixParams = self.params
        started = time.monotonic()
        res = self.apply_settings(settings)
        row: dict[str, Any] = {"step": step, "wanted": dataclasses.asdict(settings),
                               "actual": res.get("actual"), "differs": res.get("differs"),
                               "warning": res.get("warning", ""), "pass": False}
        if not res.get("ok", True):
            row["result"] = "not-applied"
            return row
        self.sleep(p.settle_ms / 1000)
        port = self.port(filters=() if not self.transmits else (
            exact_filter(self.ping), exact_filter(self.pong)))
        try:
            deadline = time.monotonic() + p.step_timeout_s
            if self.transmits:
                row.update(self._echo(port, settings, deadline))
                row["pass"] = row["ok"] == p.rounds
            else:
                row.update(self._listen(port, deadline))
                row["pass"] = row["frames"] >= p.min_frames
        finally:
            self.drop_port(port)
        link = self.hub.link()
        row.update({"state": link.state, "tec": link.tec, "rec": link.rec,
                    "result": "pass" if row["pass"] else "fail",
                    "duration_s": round(time.monotonic() - started, 3)})
        return row

    def _echo(self, port: HubPort, settings: BusSettings, deadline: float) -> dict[str, Any]:
        p: MatrixParams = self.params
        problems = Problems(keep=10)
        flags = _flags(settings.fd, settings.fd and p.brs)
        max_age = max(1, int(self.hub.bus.tx.max_age_ms)) * 1_000_000
        e = _Echo(port, self.ping, self.pong, flags=flags, length=64 if settings.fd else 8,
                  vary=False, in_flight=p.in_flight,
                  reply_timeout_ns=p.reply_timeout_ms * 1_000_000, max_age_ns=max_age,
                  ignore_other=True, problems=problems)
        while not self.stopping() and time.monotonic() < deadline:
            now = time.monotonic_ns()
            while e.sent < p.rounds and e.room():
                code = e.send(now)
                if code is not None:
                    problems.add("refused", result=code)
                    break
            if e.sent >= p.rounds and not e.out:
                break
            for kind, payload in _each(port.take(0.05, self._stop)):
                e.handle(kind, payload, time.monotonic_ns())
            e.expire(time.monotonic_ns())
            if problems.counts.get("refused"):
                break
        stats = e.stats()
        return {k: stats[k] for k in ("sent", "ok", "lost", "no_echo", "corrupt",
                                      "error_frames", "bus_offs", "tx_failed")} | {
            "problems": problems.describe()}

    def _listen(self, port: HubPort, deadline: float) -> dict[str, Any]:
        p: MatrixParams = self.params
        frames = errors = 0
        end = min(deadline, time.monotonic() + p.listen_ms / 1000)
        while not self.stopping():
            left = end - time.monotonic()
            if left <= 0:
                break
            for kind, f in _each(port.take(min(left, 0.1), self._stop)):
                if kind != "frame":
                    continue
                if f.can_id & CAN_ERR_FLAG:
                    errors += 1
                elif not f.flags & F_TX:
                    frames += 1
        return {"frames": frames, "error_frames": errors}

    def _result(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"steps": rows, "passed": sum(1 for r in rows if r["pass"]),
                "failed": sum(1 for r in rows if not r["pass"]), "total": len(self.steps)}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        return ngettext("{0} of {1} setting passed.", "{0} of {1} settings passed.",
                        r.get("total", 0)).format(r.get("passed", 0), r.get("total", 0))


# ---------------------------------------------------------------------------- latency
@dataclass
class LatencyParams:
    request_id: str = "7E0"
    request_data: str = "0201000000000000"
    fd: bool = False
    brs: bool = False
    response_id: str = "7E8"
    response_mask: str = ""        # hex over the identifier's bits ("": exactly)
    response_data: str = ""        # the response starts with these bytes ("": any)
    count: int = 100
    interval_ms: float = 10.0      # from one request to the next (at least)
    timeout_ms: int = 1000
    buckets: int = 20
    bucket_us: float = 0.0         # a fixed bucket width instead
    clock: str = "auto"            # auto | hardware | software
    max_us: float = 0.0            # with it: pass when every response came within it

    def check(self) -> None:
        if not 1 <= self.count <= 100_000:
            raise bad("count: 1 to 100000.")
        if self.interval_ms < 0 or not 1 <= self.timeout_ms <= 60_000:
            raise bad("interval_ms: 0 or more; timeout_ms: 1 to 60000.")
        if self.clock not in ("auto", "hardware", "software"):
            raise bad("clock: auto, hardware or software.")
        if self.brs and not self.fd:
            raise bad("brs needs fd.")


class Latency(_Base):
    """Request -> response time: sends the request, waits for its echo (the moment it
    completed on the wire) and for the first matching response after it. An adapter without
    transmit echoes doesn't tell that moment: it is estimated from when the request was
    handed over and how long it takes on the wire ("clock": "estimated")."""

    kind = "latency"
    Params = LatencyParams

    def prepare(self) -> None:
        p: LatencyParams = self.params
        self.req_id = _id(p.request_id, "request_id")
        self.req_data = _hex(p.request_data, "request_data")
        self.flags = _flags(p.fd, p.brs)
        if not len_ok(len(self.req_data), p.fd):
            raise bad("request_data: a length a frame can have.")
        self.resp_id = _id(p.response_id, "response_id")
        self.resp_mask = _mask(p.response_mask, "response_mask", self.resp_id)
        self.resp_data = _hex(p.response_data, "response_data")
        self.p = self.port(filters=(exact_filter(self.req_id),
                                    (self.resp_id & ~CAN_RTR_FLAG, self.resp_mask)))
        self.require_tx(self.p, self.req_id, self.flags)
        self.progress(0, p.count)

    def _matches(self, f: Frame) -> bool:
        return ((f.can_id & self.resp_mask) == (self.resp_id & self.resp_mask)
                and f.data[:len(self.resp_data)] == self.resp_data)

    def run(self) -> None:
        p: LatencyParams = self.params
        values: list[float] = []
        clocks: dict[str, int] = {}
        counts = {"sent": 0, "ok": 0, "timeouts": 0, "early": 0, "tx_failed": 0}
        max_age = max(1, int(self.hub.bus.tx.max_age_ms)) * 1_000_000
        confirms = self._confirms()
        on_wire = _least_ns(self.req_id, self.flags, len(self.req_data), self._bit_rates())
        for i in range(p.count):
            if self.stopping() or self.p.closed:
                break
            started = time.monotonic()
            req = self.p.request(self.req_id, self.req_data, flags=self.flags,
                                 max_age_ns=max_age)
            completed = time.time_ns() + on_wire        # (without echoes: the earliest)
            earliest = time.perf_counter_ns() + on_wire
            code = self.p.send([req])[0]
            if code != "queued":
                raise refusal_error(code)
            counts["sent"] += 1
            echo: Optional[Frame] = None
            give_up = time.monotonic() + max_age / 1e9 + p.timeout_ms / 1000
            answered = False
            # (without echoes the answer may come before the request shows as sent: that is
            # waited for too, else it would be taken for the next request's)
            while not self.stopping() and not (answered and echo is not None):
                left = give_up - time.monotonic()
                if left <= 0:
                    break
                for kind, payload in _each(self.p.take(min(left, 0.05), self._stop)):
                    if kind == "tx":
                        if payload.get("ref") == req.ref and payload.get("result") != "sent":
                            if not answered:
                                counts["tx_failed"] += 1
                            give_up = 0.0
                        continue
                    if kind != "frame" or payload.can_id & CAN_ERR_FLAG:
                        continue
                    f: Frame = payload
                    if f.origin == self.p.session.id:
                        if echo is None:
                            echo = f
                            give_up = time.monotonic() + p.timeout_ms / 1000
                        continue
                    if answered or not self._matches(f):
                        continue
                    if echo is not None:
                        ns, clock = _hw_or_ts(echo, f, p.clock)
                        clock = clock if confirms else "estimated"
                    elif not confirms and time.perf_counter_ns() >= earliest:
                        ns, clock = max(0, f.ts - completed), "estimated"
                    else:
                        counts["early"] += 1
                        continue
                    clocks[clock] = clocks.get(clock, 0) + 1
                    values.append(ns / 1000)
                    counts["ok"] += 1
                    answered = True
            if not answered and give_up != 0.0 and not self.stopping():
                counts["timeouts"] += 1
            self.progress(i + 1)
            self._publish(functools.partial(self._result, counts, values, clocks))
            rest = p.interval_ms / 1000 - (time.monotonic() - started)
            if rest > 0 and not self.sleep(rest):
                break
        result = self._result(counts, values, clocks)
        self._publish(result, True)
        if p.max_us and counts["sent"]:
            worst = max(values) if values else None
            self.verdict = "pass" if (not counts["timeouts"] and not counts["tx_failed"]
                                      and worst is not None and worst <= p.max_us) else "fail"

    def _result(self, counts: dict[str, int], values: list[float],
                clocks: dict[str, int]) -> dict[str, Any]:
        p: LatencyParams = self.params
        return {**counts, "latency_us": summarise(values),
                "histogram_us": histogram(values, p.buckets, p.bucket_us or None),
                "samples_us": [round(v, 1) for v in values[:2000]], "clock": dict(clocks)}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        lat = r.get("latency_us") or {}
        if not lat.get("count"):
            return ngettext("{0} request, no response.", "{0} requests, no response.",
                            r.get("sent", 0)).format(r.get("sent", 0))
        return ngettext("{0} of {1} request answered; median {2:.0f} µs, max {3:.0f} µs.",
                        "{0} of {1} requests answered; median {2:.0f} µs, max {3:.0f} µs.",
                        r.get("sent", 0)).format(r.get("ok", 0), r.get("sent", 0),
                                                 lat["median"], lat["max"])


# ---------------------------------------------------------------------------- expectation
# records of a log file read_expected reads per frame it may take, at most
SCAN_FACTOR = 10


class Expected:
    """A frame expected (or sent as a stimulus): identifier with its flags, CAN FD
    flags, payload, the time after the start it is expected at (ms, or None)."""
    __slots__ = ("can_id", "flags", "length", "data", "t_ms")

    def __init__(self, can_id: int, flags: int, length: int, data: bytes,
                 t_ms: Optional[float]) -> None:
        self.can_id, self.flags, self.length, self.data, self.t_ms = \
            can_id, flags, length, data, t_ms

    def key(self) -> tuple[int, int]:
        return self.can_id, self.flags & F_FD

    def to_dict(self) -> dict[str, Any]:
        return {"id": fmt_id(self.can_id), "rtr": bool(self.can_id & CAN_RTR_FLAG),
                "fd": bool(self.flags & F_FD), "brs": bool(self.flags & F_BRS),
                "len": self.length, "data": self.data.hex(), "t_ms": self.t_ms}


def parse_frame(item: Any, name: str = "frame") -> Expected:
    """A frame from JSON: {"id", "data", "fd", "brs", "rtr", "len", "t_ms"} or candump's
    text "123#0102", "123#R", "123#R4", "123##1AABB" (CAN FD, flags digit: 1 = BRS), a
    classic frame of 8 bytes with a DLC of 9 to 15 as "123#1122334455667788_C", "123#R8_C"."""
    t_ms: Optional[float] = None
    if isinstance(item, str):
        text = item.strip()
        ident, sep, rest = text.partition("#")
        if not sep:
            raise bad(f"{name}: candump form ID#DATA expected: {item!r}.")
        can_id = _id(ident, name)
        flags = 0
        if rest.startswith("#"):
            if rest[1:2] not in set("0123456789abcdefABCDEF"):
                raise bad(f"{name}: CAN FD form ID##FDATA expected: {item!r}.")
            flags = F_FD | (F_BRS if int(rest[1], 16) & 1 else 0)
            data = _hex(rest[2:], name)
        elif rest[:1] in ("R", "r"):
            m = re.fullmatch(r"([0-8]?)|8_([9A-Fa-f])", rest[1:].strip())
            if m is None:
                raise bad(f"{name}: remote request form ID#R, ID#R4 or ID#R8_C expected: "
                          f"{item!r}.")
            raw = int(m[2] or "0", 16)
            return Expected(can_id | CAN_RTR_FLAG, raw << F_RAW_DLC_SHIFT,
                            8 if raw else int(m[1] or "0"), b"", None)
        else:
            m = re.fullmatch(r"(.*)_([9A-Fa-f])", rest)
            data = b""
            if m is not None:
                try:
                    data = hex_bytes(m[1])
                except ConfigError:
                    pass          # (an "_" between the digits of a byte's text, or no hex)
            if m is not None and len(data) == 8:
                flags = int(m[2], 16) << F_RAW_DLC_SHIFT
            else:
                data = _hex(rest, name)
    elif isinstance(item, dict):
        can_id = _id(str(item.get("id", "")), name)
        flags = _flags(bool(item.get("fd")), bool(item.get("brs")))
        if item.get("rtr"):
            can_id |= CAN_RTR_FLAG
            return Expected(can_id, 0, _whole(item.get("len"), f"{name}.len", 0, 8), b"",
                            _ms(item.get("t_ms"), name))
        data = _hex(str(item.get("data", "")), name)
        t_ms = _ms(item.get("t_ms"), name)
    else:
        raise bad(f"{name}: a frame object or candump text.")
    if not len_ok(len(data), bool(flags & F_FD)):
        raise bad(f"{name}: {len(data)} bytes is no length of this kind of frame.")
    return Expected(can_id, flags, len(data), data, t_ms)


def _ms(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            not abs(value) <= T_MS_MAX:      # (nor NaN, nor infinite)
        raise bad(f"{name}: t_ms must be a number.")
    return float(value)


def read_expected(source: Any, *, timing: bool = True, limit: int = 10_000,
                  fmt: Optional[str] = None, unreadable: Optional[dict[str, Any]] = None
                  ) -> tuple[list[dict[str, Any]], bool]:
    """The frames of a log file (a path or a binary file object, of any format
    formats.open_reader knows) as `expected` items, error frames left out, with their times
    after the file's first frame when `timing`; and whether it stopped before the end. It
    reads only as far as it needs: `limit` frames, or SCAN_FACTOR x `limit` records (error
    frames count too), never the whole file first. FormatError for a file it got no frame
    from because something in it could not be read (the reason); `unreadable` gets the
    `count` of what could not be read and the `first` reason otherwise."""
    from .formats import FormatError, open_reader
    out: list[dict[str, Any]] = []
    t0: Optional[int] = None
    truncated = False
    with open_reader(source, fmt) as reader:
        for n, rec in enumerate(reader, 1):
            f = rec.frame
            if not f.can_id & CAN_ERR_FLAG:
                if t0 is None:
                    t0 = f.ts
                out.append(Expected(f.can_id, f.flags & (F_FD | F_BRS), f.length, f.data,
                                    (f.ts - t0) / 1e6 if timing else None).to_dict())
            if len(out) >= limit or n >= limit * SCAN_FACTOR:
                truncated = True
                break
    if not out and reader.problems:
        raise FormatError(f"no CAN frame in it ({reader.problems[0]})")
    if unreadable is not None:
        unreadable.update(count=reader.skipped,
                          first=reader.problems[0] if reader.problems else "")
    return out, truncated


def expected_from_file(path: Any, *, timing: bool = True, limit: int = 10_000) -> list[dict[str, Any]]:
    """The frames of a log file (a path or a binary file object) as `expected` items:
    read_expected without the flag."""
    return read_expected(path, timing=timing, limit=limit)[0]


def _first(values: Iterator[Any], keep: int) -> list[Any]:
    return list(itertools.islice(values, keep))


def compare(expected: list[Expected], received: list[Frame], *, t0_ns: int = 0,
            ordered: bool = True, tolerance_ms: float = 10.0, others: Sequence[Frame] = (),
            others_count: int = 0, keep: int = EXPECT_KEPT,
            from_first: bool = False) -> dict[str, Any]:
    """Expected frames against received ones: matched, missing, extra, different bytes,
    timing. Pure (the ring buffer's frames can be checked with it too). Of the missing,
    different, extra and timed frames the first `keep` each are listed (of the timed ones
    those out of tolerance first), all are counted. The times count from t0_ns or, with
    `from_first`, so that the first matched frame with a time comes at it. `others_count` frames came besides
    `received` whose identifiers nobody expects, extra ones (`others`: the first of them)."""
    used = [False] * len(received)
    pairs: list[tuple[int, int]] = []          # (expected index, received index)
    missing: list[int] = []
    by_key: dict[tuple[int, int], list[int]] = {}      # where in `received`, ascending
    for j, f in enumerate(received):
        by_key.setdefault((f.can_id, f.flags & F_FD), []).append(j)
    none: list[int] = []

    if ordered:
        pos = 0
        for i, e in enumerate(expected):
            places = by_key.get(e.key(), none)
            n = bisect_left(places, pos)
            if n == len(places):
                missing.append(i)
                continue
            used[places[n]] = True
            pos = places[n] + 1
            pairs.append((i, places[n]))
    else:
        exact: dict[tuple[Any, ...], deque[int]] = {}
        for j, f in enumerate(received):
            exact.setdefault((f.can_id, f.flags & F_FD, f.length, f.data), deque()).append(j)
        rest: list[int] = []
        for i, e in enumerate(expected):
            same = exact.get((*e.key(), e.length, e.data))
            if same:
                j = same.popleft()
                used[j] = True
                pairs.append((i, j))
            else:
                rest.append(i)
        free = {k: deque(j for j in places if not used[j]) for k, places in by_key.items()}
        for i in rest:
            left = free.get(expected[i].key())
            if left:
                j = left.popleft()
                used[j] = True
                pairs.append((i, j))
            else:
                missing.append(i)
        pairs.sort()
    if from_first:
        t0_ns = next((received[j].ts - round(expected[i].t_ms * 1e6) for i, j in pairs
                      if expected[i].t_ms is not None), t0_ns)
    different: list[dict[str, Any]] = []
    different_count = timing_count = 0
    on_time: list[dict[str, Any]] = []
    off_time: list[dict[str, Any]] = []
    timing_failures = 0
    for i, j in pairs:
        e, f = expected[i], received[j]
        if f.data != e.data or f.length != e.length:
            different_count += 1
            if len(different) < keep:
                diff = _diff(f.data, e.data)
                different.append({
                    "index": i, "id": fmt_id(e.can_id), "expected": e.data.hex(),
                    "got": f.data.hex(), "len_expected": e.length, "len_got": f.length,
                    "seq": f.seq,
                    "bytes": [{"i": k,
                               "expected": f"{e.data[k]:02X}" if k < len(e.data) else None,
                               "got": f"{f.data[k]:02X}" if k < len(f.data) else None}
                              for k in diff[:64]]})
        if e.t_ms is not None and t0_ns:
            got = (f.ts - t0_ns) / 1e6
            dev = got - e.t_ms
            ok = abs(dev) <= tolerance_ms
            timing_count += 1
            timing_failures += not ok
            kept = on_time if ok else off_time
            if len(kept) < keep:
                kept.append({"index": i, "id": fmt_id(e.can_id), "expected_ms": e.t_ms,
                             "got_ms": round(got, 3), "deviation_ms": round(dev, 3), "ok": ok})
    timing = sorted((off_time + on_time)[:keep], key=lambda t: t["index"])
    extra = _first((f for k, f in enumerate(received) if not used[k]), keep)
    extra = sorted([*extra, *others], key=lambda f: f.seq)[:keep]
    return {"expected": len(expected), "received": len(received) + others_count,
            "matched": len(pairs) - different_count,
            "missing": [{"index": i, **expected[i].to_dict()} for i in missing[:keep]],
            "missing_count": len(missing),
            "different": different, "different_count": different_count,
            "extra": [{"id": fmt_id(f.can_id), "data": f.data.hex(), "len": f.length,
                       "seq": f.seq,
                       "t_ms": round((f.ts - t0_ns) / 1e6, 3) if t0_ns else None}
                      for f in extra],
            "extra_count": len(received) - len(pairs) + others_count,
            "timing": timing, "timing_count": timing_count, "timing_failures": timing_failures}


@dataclass
class ExpectParams:
    expected: list[Any] = field(default_factory=list)   # frames (objects or candump text)
    stimulus: list[Any] = field(default_factory=list)   # frames sent first, in order
    window_ms: int = 0             # listening time (0: the last expected time + 500, or 2000)
    ordered: bool = True
    tolerance_ms: float = 10.0
    all_ids: bool = False          # every identifier counts (else those expected only)

    def check(self) -> None:
        if not self.expected:
            raise bad("expected: at least one frame.")
        if len(self.expected) > 10_000 or len(self.stimulus) > 1000:
            raise bad("At most 10000 expected and 1000 stimulus frames.")
        if not 0 <= self.window_ms <= 600_000 or self.tolerance_ms < 0:
            raise bad("window_ms: 0 to 600000; tolerance_ms: 0 or more.")


class ExpectationCheck(_Base):
    """Sends the stimulus (if any), listens, and compares what came with the expected
    frames byte by byte; times count from the first stimulus frame's echo, without a
    stimulus from the first matched frame. The result lists the first EXPECT_KEPT missing, different, extra and timed
    frames each and counts them all; the job's parameters show as many of the frames."""

    kind = "expect"
    Params = ExpectParams

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.transmits = bool(self.params.stimulus)

    def prepare(self) -> None:
        p: ExpectParams = self.params
        self.expected = [parse_frame(x, f"expected[{i}]") for i, x in enumerate(p.expected)]
        self.stimulus = [parse_frame(x, f"stimulus[{i}]") for i, x in enumerate(p.stimulus)]
        if p.all_ids:
            filters: tuple[tuple[int, int], ...] = ()
        else:
            keys = sorted({e.can_id for e in self.expected} | {s.can_id for s in self.stimulus})
            filters = tuple((k, EXACT_MASK) for k in keys)   # (remote frames apart)
        self.p = self.port(filters=filters, may_tx=self.transmits)
        if self.stimulus:
            self.require_tx(self.p, self.stimulus[0].can_id, self.stimulus[0].flags)
        last = max((e.t_ms for e in self.expected if e.t_ms is not None), default=None)
        self.window = p.window_ms / 1000 if p.window_ms else (
            (last + 500 + p.tolerance_ms) / 1000 if last is not None else 2.0)
        # (what status() copies for every look at the jobs: not a log file's 10 000 frames)
        self.params = dataclasses.replace(p, expected=p.expected[:EXPECT_KEPT],
                                          stimulus=p.stimulus[:EXPECT_KEPT])
        self.progress(0, int(self.window * 1000))

    def run(self) -> None:
        p: ExpectParams = self.params
        received: list[Frame] = []
        keys = {e.key() for e in self.expected}
        others: list[Frame] = []        # of identifiers nobody expects: the first ones ...
        others_count = 0                # ... and how many
        t0_ns = time.time_ns()
        first_ref = 0
        if self.stimulus:
            reqs = [self.p.request(s.can_id, s.data, flags=s.flags, length=s.length)
                    for s in self.stimulus]
            first_ref = reqs[0].ref
            codes = self.p.send(reqs)
            bad_codes = [c for c in codes if c != "queued"]
            if bad_codes:
                raise refusal_error(bad_codes[0])
            t0_ns = 0
        start = time.monotonic()
        end = start + self.window + (2.0 if self.stimulus else 0.0)
        got_t0 = not self.stimulus
        # (without a stimulus nobody says when it begins: the window counts anew from the
        # first expected frame, unless it was given)
        waiting = not self.stimulus and not p.window_ms and any(
            e.t_ms is not None for e in self.expected)
        while not self.stopping():
            now = time.monotonic()
            if got_t0 and now >= end:
                break
            if not got_t0 and now >= end:
                raise JobError("tx-failed", "The stimulus was not sent within its time.")
            for kind, payload in _each(self.p.take(min(0.1, max(0.0, end - now)), self._stop)):
                if kind == "tx":
                    if payload.get("result") != "sent" and payload.get("ref"):
                        raise JobError("tx-failed", "A stimulus frame was not sent: "
                                       f"{payload.get('result')} {payload.get('error', '')}.")
                    if payload.get("ref") == first_ref and not got_t0:
                        t0_ns = int(payload.get("ts") or time.time_ns())
                        got_t0 = True
                        end = time.monotonic() + self.window
                    continue
                if kind != "frame":
                    continue
                f: Frame = payload
                if f.can_id & CAN_ERR_FLAG or f.origin == self.p.session.id:
                    continue
                if (f.can_id, f.flags & F_FD) in keys:
                    received.append(f)
                    if waiting:
                        waiting = False
                        end = time.monotonic() + self.window
                    continue
                others_count += 1
                if len(others) < EXPECT_KEPT:
                    others.append(f)
            if self.p.closed:
                break
            self.progress(min(int((time.monotonic() - start) * 1000), int(self.window * 1000)))
        result = compare(self.expected, received, t0_ns=t0_ns, ordered=p.ordered,
                         tolerance_ms=p.tolerance_ms, others=others,
                         others_count=others_count, from_first=not self.stimulus)
        self._publish(result, True)
        if self.stopping():
            return
        failed = (result["missing_count"] or result["different_count"]
                  or result["timing_failures"] or result["extra_count"])
        self.verdict = "fail" if failed else "pass"

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("expected", 0)
        text = ngettext(
            "{0} of {1} expected frame matched; {2} missing, {3} different, {4} extra.",
            "{0} of {1} expected frames matched; {2} missing, {3} different, {4} extra.",
            n).format(r.get("matched", 0), n, r.get("missing_count", 0),
                      r.get("different_count", 0), r.get("extra_count", 0))
        late = r.get("timing_failures", 0)
        if late:
            text += " " + ngettext("{0} came outside its time tolerance.",
                                   "{0} came outside their time tolerance.", late).format(late)
        return text


# ---------------------------------------------------------------------------- responder
class _Rule:
    __slots__ = ("index", "can_id", "mask", "rtr", "data", "data_mask", "reply_id",
                 "offset", "reply_data", "mode", "reply_len", "flags", "delay_ns",
                 "max_count", "triggers", "sent", "failed", "refused", "skipped", "latency")

    def __init__(self, index: int, d: dict[str, Any]) -> None:
        name = f"rules[{index}]"
        known = {"id", "mask", "rtr", "data", "data_mask", "reply_id", "reply_offset",
                 "reply_data", "reply_mode", "reply_len", "fd", "brs", "delay_ms", "max_count"}
        if not isinstance(d, dict) or set(d) - known:
            raise bad(f"{name}: an object with {', '.join(sorted(known))}.")
        self.index = index
        self.can_id = _id(str(d.get("id", "")), f"{name}.id")
        self.mask = _mask(str(d.get("mask", "")), f"{name}.mask", self.can_id)
        rtr = d.get("rtr")
        self.rtr = None if rtr is None else bool(rtr)
        self.data = _hex(str(d.get("data", "")), f"{name}.data")
        dm = _hex(str(d.get("data_mask", "")), f"{name}.data_mask")
        self.data_mask = dm or b"\xff" * len(self.data)
        if len(self.data_mask) != len(self.data):
            raise bad(f"{name}: data_mask must be as long as data.")
        self.reply_id = _id(str(d["reply_id"]), f"{name}.reply_id") if d.get("reply_id") else 0
        self.offset = _whole(d.get("reply_offset"), f"{name}.reply_offset", -CAN_EFF_MASK,
                             CAN_EFF_MASK)
        self.reply_data = _hex(str(d.get("reply_data", "")), f"{name}.reply_data")
        self.mode = str(d.get("reply_mode") or "fixed")
        if self.mode not in ("fixed", "copy", "increment"):
            raise bad(f"{name}.reply_mode: fixed, copy or increment.")
        self.reply_len = _whole(d.get("reply_len"), f"{name}.reply_len", 0, 64)
        self.flags = _flags(bool(d.get("fd")), bool(d.get("brs")))
        delay = d.get("delay_ms") or 0
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or \
                not 0 <= delay <= 3_600_000:
            raise bad(f"{name}.delay_ms: 0 to 3600000.")
        self.delay_ns = int(delay * 1_000_000)
        self.max_count = _whole(d.get("max_count"), f"{name}.max_count", 0)
        if not len_ok(self.reply_len, bool(self.flags & F_FD)):
            raise bad(f"{name}: reply_len a frame length.")
        self.triggers = self.sent = self.failed = self.refused = self.skipped = 0
        self.latency: list[float] = []

    def matches(self, f: Frame) -> bool:
        if (f.can_id & self.mask) != (self.can_id & self.mask):
            return False
        if self.rtr is not None and bool(f.can_id & CAN_RTR_FLAG) != self.rtr:
            return False
        if self.data:
            if len(f.data) < len(self.data):
                return False
            for a, b, m in zip(f.data, self.data, self.data_mask, strict=False):
                if a & m != b & m:
                    return False
        return True

    def exhausted(self) -> bool:
        return bool(self.max_count) and self.triggers >= self.max_count

    def reply(self, f: Frame) -> tuple[int, int, int, bytes]:
        if self.reply_id:
            can_id = self.reply_id
        else:
            width = CAN_EFF_MASK if f.can_id & CAN_EFF_FLAG else CAN_SFF_MASK
            can_id = (f.can_id & CAN_EFF_FLAG) | ((plain_id(f.can_id) + self.offset) & width)
        fd = bool(self.flags & F_FD)
        if self.mode == "copy":
            data = f.data
        elif self.mode == "increment":
            data = bytes((b + 1) & 0xFF for b in f.data)
        else:
            data = self.reply_data
        if f.can_id & CAN_RTR_FLAG and self.mode == "fixed":
            length = self.reply_len or f.length      # a remote request names its length
        else:
            length = self.reply_len or len(data)
        length = fd_length(length) if fd else min(length, 8)
        data = (data + bytes(length))[:length]
        return can_id, self.flags, length, data

    def replies_with(self) -> Optional[int]:
        """The identifier of every reply; None when it varies with the frame answered."""
        if self.reply_id:
            return self.reply_id
        width = CAN_EFF_MASK if self.can_id & CAN_EFF_FLAG else CAN_SFF_MASK
        if self.mask & width != width:
            return None
        return (self.can_id & CAN_EFF_FLAG) | ((plain_id(self.can_id) + self.offset) & width)

    def describe(self) -> dict[str, Any]:
        return {"index": self.index, "id": fmt_id(self.can_id), "triggers": self.triggers,
                "sent": self.sent, "failed": self.failed, "refused": self.refused,
                "skipped": self.skipped, "latency_us": summarise(self.latency)}


@dataclass
class ResponderParams:
    rules: list[dict[str, Any]] = field(default_factory=list)
    duration_s: float = 0.0        # 0: until cancelled
    max_total: int = 0             # end after this many replies (0: never)

    def check(self) -> None:
        if not 1 <= len(self.rules) <= 64:
            raise bad("rules: 1 to 64.")
        if self.duration_s < 0 or self.max_total < 0:
            raise bad("duration_s and max_total: 0 or more.")


class Responder(_Base):
    """Conditional replies: a frame that matches a rule (identifier / mask, remote or
    data, data bytes under a mask) gets the rule's reply after its delay, at most
    max_count times. Runs in the job's own thread, woken by every frame that comes in;
    never answers its own frames."""

    kind = "responder"
    Params = ResponderParams

    def prepare(self) -> None:
        p: ResponderParams = self.params
        self.rules = [_Rule(i, d) for i, d in enumerate(p.rules)]
        self.p = self.port(filters=tuple((r.can_id & ~CAN_RTR_FLAG, r.mask) for r in self.rules),
                           want_errors=False)
        first = self.rules[0]
        reply = first.replies_with()
        code = self.p.refusal(first.can_id & ~CAN_RTR_FLAG if reply is None else reply,
                              first.flags)
        if code and not (reply is None and code == "id-not-allowed"):
            raise refusal_error(code)
        self.progress(0, p.max_total or None)

    def run(self) -> None:
        p: ResponderParams = self.params
        due: list[tuple[int, int, int, int, int, bytes, int]] = []   # heap
        by_ref: dict[int, tuple[_Rule, int]] = {}                    # ref -> rule, trigger ts
        total = 0
        order = 0
        t0 = time.monotonic()
        while not self.stopping():
            now = time.monotonic_ns()
            if p.duration_s and time.monotonic() - t0 >= p.duration_s:
                break
            if p.max_total and total >= p.max_total and not by_ref:
                break
            if all(r.exhausted() for r in self.rules) and not due and not by_ref:
                break
            while due and due[0][0] <= now:
                _t, _o, index, can_id, flags, data, ts = heapq.heappop(due)
                rule = self.rules[index]
                req = self.p.request(can_id, data, flags=flags)
                code = self.p.send([req])[0]
                if code == "queued":
                    by_ref[req.ref] = (rule, ts)
                    total += 1
                else:
                    rule.refused += 1
            wait = 0.2
            if due:
                wait = max(0.0, (due[0][0] - time.monotonic_ns()) / 1e9)
            for kind, payload in _each(self.p.take(wait, self._stop)):
                if kind == "tx":
                    entry = by_ref.pop(payload.get("ref"), None)
                    if entry is None:
                        continue
                    rule, ts = entry
                    if payload.get("result") == "sent":
                        rule.sent += 1
                        if payload.get("ts") and len(rule.latency) < SAMPLES_MAX:
                            rule.latency.append((int(payload["ts"]) - ts) / 1000)
                    else:
                        rule.failed += 1
                    continue
                if kind != "frame":
                    continue
                f: Frame = payload
                if f.origin == self.p.session.id or f.can_id & CAN_ERR_FLAG:
                    continue
                for rule in self.rules:
                    if not rule.matches(f):
                        continue
                    if rule.exhausted() or (p.max_total and total + len(due) >= p.max_total):
                        rule.skipped += 1
                        break
                    rule.triggers += 1
                    can_id, flags, length, data = rule.reply(f)
                    order += 1
                    heapq.heappush(due, (time.monotonic_ns() + rule.delay_ns, order, rule.index,
                                         can_id, flags, data, f.ts))
                    break
            if self.p.closed:
                break
            self.progress(total)
            self._publish(functools.partial(self._result, total))
        self._publish(self._result(total), True)

    def _result(self, total: int) -> dict[str, Any]:
        return {"replies": total, "rules": [r.describe() for r in self.rules]}

    def summary(self) -> str:
        r = self.result_data
        if not r:
            return ""
        n = r.get("replies", 0)
        return ngettext("{0} reply sent.", "{0} replies sent.", n).format(n)


JOBS: tuple[type[Job], ...] = (CanfdtestHost, SequenceCheck, IdSweep, Generator,
                               TimingMatrix, Latency, ExpectationCheck, Responder)
