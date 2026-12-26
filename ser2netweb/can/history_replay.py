"""A time range or one session of a CAN bus's traffic history played back into the bus
(#205): replay.ReplayJob with the bus's history (ser2netweb/history/) as its source instead
of a log file. It is the same job in everything else: a job of kind "replay" of the bus
(JobRegistry: listed, paused, stepped and stopped with the other replays, at most 4 jobs per
bus), a hub session of kind "job" of the user who started it, through the bus's transmit
policy, its transmit lock, the allow-list and the rate limit, refused at the start with the
hub's refusal code (operators and admins only, transmission on, not listen-only, nobody
else's transmit lock) and ended when transmission is no longer allowed. Original timing, a
speed factor, fixed gaps or as fast as the bus takes them (asap); loops, step mode, pause.

What it sends (HistoryReplaySpec):
  * from / to: the records' time (ns since the epoch, or RFC 3339 text); `to` is never
    after the start of the replay, and only records written before it started are read
    (record numbers), so the replay never plays its own frames again in a later loop;
  * session: that session's own frames (CAN_TX "ok": they were on the bus) and, with
    direction all or rx, the frames received while it was open;
  * direction: all (default; tx when a session is given), rx (CAN_RX: frames of other
    nodes, and of other programs of this computer), tx (CAN_TX "ok": frames ser2netweb's
    sessions sent). Frames that never reached the bus (refused, expired, failed) and error
    frames are never sent; nor are frames the history lost (GAP records).
  * the identifier filter, remapping, start_s / end_s offsets from the first frame of the
    range, as for a file.

The frames are read from the history as they are played (a history may be gigabytes): the
start counts nothing up front (the block index gives an estimate for the progress, exact
after the first loop), a stop is looked at while records are read, and the frames of one
loop are kept for the next ones, compactly, up to LOOP_CACHE_BYTES (a larger range is read
again every loop, and known to be so after the first). Where a frame lies in time across a
step of the wall clock is the history engine's to say (one mechanism for every line): a
record with a steady stamp (Event.mono_ns; the CAN feed hands each frame over with the
difference between the wall clock and the steady clock when the hub got it) is timed by that
stamp, so a step forward is no pause, a step back no burst, also two steps or the first
clock sync of a computer without a clock (days, years); a record without one is timed by
its recorded time (where the two meet, the second goes on from the first). The steady clock
begins again when the computer starts: frames after a restart of it go on from the last one
before it by the difference of the recorded times (_Boots). A remote request is sent with
the DLC the history kept for it (length 0 in a history written before it kept one).

The checks of the start that read the history (the store written first, the range and the
session there, a first frame that would be sent) run before the job is registered
(RecordManager.history_replay), not under the job registry's lock that the bus pages read.

What the history drops while a replay of it runs (its size limit, somebody clears or deletes
it) ends the replay with an error (history-trimmed, history-cleared) rather than being left
out; the records of a damaged block are left out and counted as skipped.

The job's start and end are LINE_EVENTs replay-start / replay-end in the bus's history
(source "history", from, to, session) and audit records (can_job_start, can_job_end; the web
layer adds can_history_replay with the range).
"""
from __future__ import annotations

import datetime
import time
from array import array
from collections import Counter
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Generator, Iterator, Optional

from ..history import budget
from ..history import records as R
from ..history.reader import _Scan
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, Frame, TxRequest, fmt_id
from .jobs import EndedHub, JobError
from .record import TIME_LIMIT_NS, FrameFilter, digits
from .replay import ReplayJob, ReplaySpec

if TYPE_CHECKING:
    import logging

FIRST_S = 3.0          # how long the start looks for the first frame of the range
PREVIEW_S = 3.0        # how long a preview counts at most
PREVIEW_IDS = 20       # identifiers a preview names (the most frequent)
FLUSH_S = 5.0          # how long the start waits for the store to write what it collected
LOOP_CACHE_BYTES = 8 << 20   # a loop's frames kept for the next loops, at most (compact,
                             # 26 bytes per classic frame: ~320 000; more: read again)
STOP_EVERY = 256       # records read between two looks at a stop
STEP_NS = 1_000_000_000      # the wall clock ran this much apart from the steady one: a step
                             # of it, or another start of the computer
CLOCK_NEAR = 200_000   # records after a step among which the store's CLOCK record of it is
_DIRECTIONS = ("all", "rx", "tx")
_FILE_KEYS = ("bus", "format")   # ReplaySpec's keys a history has no use for


def parse_time(value: Any, what: str) -> Optional[int]:
    """ns since the epoch from an integer (ns), a text of digits (ns) or RFC 3339 text
    ("2026-12-13T10:00:00Z", "...+03:00"; without an offset: local time); None for
    None / "". JobError bad-request for anything else (also a time the platform can't
    convert)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise JobError("bad-request", f"replay.{what} must be a time.")
    if isinstance(value, int):
        if value < 0:
            raise JobError("bad-request", f"replay.{what} must not be before 1970.")
        if value >= TIME_LIMIT_NS:
            raise JobError("bad-request", f"replay.{what} is too large for a time (ns since "
                           "1970).")
        return value
    if isinstance(value, str):
        text = value.strip()
        number = digits(text)
        if number is not None:
            return parse_time(number, what)
        if text[-1:] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            t = datetime.datetime.fromisoformat(text)
            if t.tzinfo is None:
                t = t.astimezone()   # (local time)
            ns = int(t.timestamp() * 1_000_000) * 1000
        except (ValueError, OverflowError, OSError):
            raise JobError("bad-request", f"replay.{what}: {value!r} is not a time (ns "
                           "since 1970, or RFC 3339 like 2026-12-13T10:00:00Z).") from None
        return parse_time(ns, what)
    raise JobError("bad-request", f"replay.{what} must be a time.")


def _iso(ns: Optional[int]) -> str:
    if ns is None:
        return ""
    t = datetime.datetime.fromtimestamp(ns / 1e9, datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass
class HistoryReplaySpec(ReplaySpec):
    from_ns: Optional[int] = None    # "from" in JSON
    to_ns: Optional[int] = None      # "to"
    session: int = 0                 # a session of the history (0: every frame of the range)

    KEYS: ClassVar[tuple[str, ...]] = tuple(k for k in ReplaySpec.KEYS
                                             if k not in _FILE_KEYS) + ("from", "to", "session")

    @classmethod
    def from_dict(cls, d: Any) -> HistoryReplaySpec:
        if d is None:
            d = {}
        if not isinstance(d, dict):
            raise JobError("bad-request", "replay must be an object.")
        unknown = sorted(set(d) - set(cls.KEYS))
        if unknown:
            raise JobError("bad-request", f"replay: unknown key(s) {', '.join(unknown)}.")
        rest = dict(d)
        from_ns = parse_time(rest.pop("from", None), "from")
        to_ns = parse_time(rest.pop("to", None), "to")
        session = rest.pop("session", 0)
        if session is None:
            session = 0
        if isinstance(session, bool) or not isinstance(session, int) or session < 0:
            raise JobError("bad-request", "replay.session must be a session number (1 or "
                           "more).")
        if session and rest.get("direction") in (None, ""):
            rest["direction"] = "tx"   # (a session's own frames)
        base = ReplaySpec.from_dict(rest)
        spec = cls(**{f.name: getattr(base, f.name) for f in fields(ReplaySpec)},
                   from_ns=from_ns, to_ns=to_ns, session=session)
        spec.check()
        return spec

    def check(self) -> None:
        super().check()
        if self.from_ns is None and not self.session:
            raise JobError("bad-request", "replay.from (a time) or replay.session is needed: "
                           "which part of the traffic history to send.")
        if self.from_ns is not None and self.to_ns is not None and self.to_ns <= self.from_ns:
            raise JobError("bad-request", "replay.to must be after replay.from.")

    def filter(self) -> FrameFilter:
        # (rx / tx are the records' kinds here, not the frames' F_TX: history_frames)
        return FrameFilter(ids=self.ids, exclude=self.exclude, errors=False)

    def to_dict(self) -> dict[str, Any]:
        out = {k: (dict(v) if isinstance(v, dict) else v)
               for k in ReplaySpec.KEYS if k not in _FILE_KEYS for v in (getattr(self, k),)}
        out.update({"from": self.from_ns, "to": self.to_ns, "session": self.session})
        return out


def record_length(ev: Any, data: bytes) -> int:
    """A CAN record's length: its data's, or for a remote request the DLC the history kept
    (Event.can_len; 0 in a history written before it kept one)."""
    if ev.can_id is not None and ev.can_id & CAN_RTR_FLAG:
        return int(ev.can_len)
    return len(data)


class _Boots:
    """Tells a restart of the computer from a step of the wall clock: both change how far the
    wall clock is ahead of the steady one, but the store writes a CLOCK record for a step it
    notices (also one while ser2netweb was stopped, within the same start of the computer)."""

    def __init__(self, reader: Any) -> None:
        self.reader = reader
        self.known: list[int] = []        # wall - steady, as seen since the last restart
        self.no = 0                       # the record before
        self.mono = 0

    def restarted(self, no: int, ts: int, mono: int) -> bool:
        """Whether the computer was started again between the record before and this one."""
        ahead, before, last = ts - mono, self.no, self.mono
        self.no, self.mono = no, mono
        for i in range(len(self.known) - 1, -1, -1):
            if abs(ahead - self.known[i]) < STEP_NS:
                self.known[i] = ahead     # (slewing moves it slowly)
                return False
        first, self.known = not self.known, self.known + [ahead]
        if first or self._stepped(before, no, ahead, mono < last - STEP_NS):
            return False
        self.known = [ahead]
        return True

    def _stepped(self, before: int, no: int, ahead: int, back: bool) -> bool:
        """The CLOCK records around these records lead from the offsets known (wall - steady)
        to this one. Without an index to look them up (`back`: the steady clock went back): a
        restart only then."""
        if not hasattr(self.reader, "clock_steps"):
            return not back
        near = (max(0, before - CLOCK_NEAR // 10), no + CLOCK_NEAR)
        steps = [(ev.attrs.get("offset_before_ns"), ev.attrs.get("offset_after_ns"))
                 for ev in self.reader.iter_events(types=("clock",), blocks=near,
                                                   deadline=time.monotonic() + 1.0)]
        todo = [s for s in steps if isinstance(s[0], int) and isinstance(s[1], int)]
        reached = [k for k in self.known if k != ahead]
        while todo:
            linked = [s for s in todo if any(abs(k - end) < STEP_NS for k in reached
                                             for end in s)]
            if not linked:
                return False
            if any(abs(end - ahead) < STEP_NS for s in linked for end in s):
                return True
            reached = [end for s in linked for end in s]
            todo = [s for s in todo if s not in linked]
        return False


def history_frames(reader: Any, spec: HistoryReplaySpec, *, until_no: int,
                   to_ns: Optional[int], deadline: Optional[float] = None,
                   stopped: Optional[list[bool]] = None,
                   stop: Optional[Callable[[], bool]] = None,
                   missing: Optional[Callable[[dict[str, Any]], None]] = None
                   ) -> Iterator[tuple[str, Frame]]:
    """("rx" | "tx" | "skip", frame) of the CAN records of the history the spec picks (its
    range, session and direction; record numbers up to `until_no`), oldest first. "skip":
    a record the replay leaves out (a frame that did not reach the bus, the other
    direction); the frame's seq is the record number, its ts the time it is played at:
    the record's steady stamp where the history has one (Event.mono_ns, on the scale of
    the first frame's time), else its recorded time (see the module docstring). `deadline`
    (time.monotonic()): it stops then and sets stopped[0]; `stop()` true: it stops (a
    replay that was stopped). `missing`: called with the attributes of each block of the
    range that can't be read (why: dropped, damaged; records: how many)."""
    want_rx = spec.direction in ("all", "rx")
    want_tx = spec.direction in ("all", "tx")
    k: Optional[int] = None      # a time = steady stamp + k (records with one) ...
    d: Optional[int] = None      # ... = recorded time + d (records without)
    last: Optional[int] = None   # the time of the frame before
    at: Optional[int] = None     # ... and when it was recorded
    boots = _Boots(reader)
    n = 0
    scan = _Scan()
    for ev in reader.iter_events(spec.from_ns, to_ns, session=spec.session or None,
                                 types=("can_rx", "can_tx", "gap"), deadline=deadline,
                                 cancel=_StopFlag(stop) if stop is not None else None,
                                 scan=scan):
        if ev.no > until_no:
            return
        if ev.type == R.GAP:
            # (the reader's own, for a block; those the store wrote say what never came)
            if missing is not None and ev.attrs.get("why") in ("dropped", "damaged") and \
                    "records" in ev.attrs:
                missing(ev.attrs)
            continue
        n += 1
        if not n % STOP_EVERY:
            if stop is not None and stop():
                return
            if deadline is not None and time.monotonic() > deadline:
                if stopped is not None:
                    stopped[0] = True
                return
        can_id = ev.can_id
        if can_id is None:
            continue
        mono = ev.mono_ns
        if mono is not None:
            restarted = boots.restarted(ev.no, ev.ts, mono)
            if k is None:
                k, d = (ev.ts if last is None else last) - mono, None
            elif restarted and last is not None and at is not None:
                k = last + max(0, ev.ts - at) - mono
            t = mono + k
        else:
            if d is None:
                d, k = (0 if last is None else last - ev.ts), None
            t = ev.ts + d
        last, at = t, ev.ts
        data = ev.data
        f = Frame(ev.no, t, 0, can_id, ev.can_flags, record_length(ev, data), data, 0)
        if ev.type == R.CAN_TX:
            if ev.can_result != "ok" or not want_tx or (spec.session and ev.sid != spec.session):
                yield "skip", f
                continue
            yield "tx", f
        else:
            yield ("rx" if want_rx else "skip"), f
    if scan.stopped and stopped is not None and not (stop is not None and stop()):
        stopped[0] = True


def estimate_records(reader: Any, spec: HistoryReplaySpec, *, until_no: int,
                     to_ns: Optional[int]) -> tuple[int, Optional[int], Optional[int]]:
    """From the block index alone (no record decoded): about how many records the range
    (and the session) has, an upper bound (the blocks it touches, every record type), and
    the first / last time of those blocks."""
    lo_ts = spec.from_ns if spec.from_ns is not None else -(1 << 63)
    hi_ts = to_ns if to_ns is not None else (1 << 63)
    lo_no, hi_no = 0, until_no
    if spec.session:
        s = reader.session(spec.session) or {}
        lo_no = s.get("open_no") or 0
        if s.get("close_no") is not None:
            hi_no = min(hi_no, s["close_no"])
    count = 0
    first = last = None
    for info in reader.segments():
        for ref in info.blocks:
            if ref.max_ts < lo_ts or ref.min_ts > hi_ts:
                continue
            if ref.last_no < lo_no or ref.first_no > hi_no:
                continue
            count += ref.nrec
            first = ref.min_ts if first is None else min(first, ref.min_ts)
            last = ref.max_ts if last is None else max(last, ref.max_ts)
    return count, first, last


class _LoopCache:
    """One loop's frames, compactly (arrays and one bytearray, 26 bytes per classic frame
    instead of ~290 as tuples), up to LOOP_CACHE_BYTES; the later loops read it in place
    (no copy of it per loop)."""

    def size(self) -> int:
        """Its bytes (the arrays and the data)."""
        return len(self.data) + sum(a.itemsize * len(a) for a in (
            self.offsets, self.ids, self.flags, self.lengths, self.ends))

    def __init__(self) -> None:
        self.offsets = array("q")
        self.ids = array("I")
        self.flags = array("B")
        self.lengths = array("B")
        self.ends = array("I")       # where each frame's data ends in `data`
        self.data = bytearray()

    def add(self, offset: int, req: Any) -> bool:
        """False (nothing kept) once the loop is larger than LOOP_CACHE_BYTES."""
        per = (self.offsets.itemsize + self.ids.itemsize + 2 + self.ends.itemsize)
        if len(self.data) + len(req.data) + per * (len(self.offsets) + 1) > LOOP_CACHE_BYTES:
            return False
        self.offsets.append(offset)
        self.ids.append(req.can_id)
        self.flags.append(req.flags)
        self.lengths.append(req.length)
        self.data += req.data
        self.ends.append(len(self.data))
        return True

    def items(self, max_age_ns: int) -> Iterator[tuple[int, TxRequest]]:
        start = 0
        with memoryview(self.data) as data:   # (no add() after the first loop)
            for k, offset in enumerate(self.offsets):
                end = self.ends[k]
                yield offset, TxRequest(0, self.ids[k], self.flags[k], self.lengths[k],
                                        bytes(data[start:end]), 0, max_age_ns)
                start = end


class _StopFlag:
    """Adapt a callable stop predicate to budget.Flag."""
    __slots__ = ("_fn",)

    def __init__(self, fn: Callable[[], bool]) -> None:
        self._fn = fn

    def is_set(self) -> bool:
        return bool(self._fn())


class HistoryReplayJob(ReplayJob):
    """See the module docstring. `reader`: the bus's history.reader.HistoryReader; `flush`:
    has the bus's store write what it collected (None: it has no open store); `key`: the
    line's key ("c-<bus id>")."""

    source = "history"

    def __init__(self, hub: Any, params: Any = None, *, user: str, role: str, peer: str = "",
                 audit: Optional[Callable[[str, str, str, str], None]] = None,
                 reader: Any = None, flush: Optional[Callable[[], Any]] = None,
                 log: Optional[logging.Logger] = None, key: str = "") -> None:
        spec = params if isinstance(params, HistoryReplaySpec) else \
            HistoryReplaySpec.from_dict(params)
        super().__init__(hub, spec, user=user, role=role, peer=peer, audit=audit, path="",
                         log=log, name=history_name(spec))
        self.spec: HistoryReplaySpec = spec
        self.reader = reader
        self.flush = flush
        self.key = key
        self._until_no = 0
        self._to_ns: Optional[int] = spec.to_ns
        self.estimated = False         # total is the block index's estimate (until loop 1)
        self._cache: Optional[_LoopCache] = None
        self._uncached = False         # a loop did not fit LOOP_CACHE_BYTES: read every loop
        self._loop_frames = 0
        self._loop_ns = 0              # the offset of its last frame (at speed 1)
        self._first_no = 0             # the range's first CAN record when the replay started

    # ------------------------------------------------------------------ the source
    def check_source(self) -> None:
        """The history must have the range (and the session), with a CAN frame in it that
        would be sent; its end is fixed now (to: not after now; the newest record number
        now). Reads the history: RecordManager calls it before the job is registered."""
        self.source_checked = True
        if self.reader is None:
            raise JobError("unavailable", "This server keeps no traffic history.")
        if self.flush is not None:
            try:
                self.flush()
            except Exception:  # (what the store has not written yet is not sent)
                pass
        usage = self.reader.usage()
        if not usage.get("segments"):
            raise JobError("not-found", "This CAN bus has no traffic history.")
        self._until_no = int(usage.get("records") or 0)
        now = time.time_ns()
        if self._to_ns is None or self._to_ns > now:
            self._to_ns = now
        if self.spec.session and self.reader.session(self.spec.session) is None:
            raise JobError("not-found", f"The traffic history has no session "
                           f"{self.spec.session} (any more).")
        stopped = [False]
        with budget.slot("replay", _StopFlag(self._ended)):
            found = False
            for kind, f in self._history_frames(time.monotonic() + FIRST_S, stopped):
                self._first_no = self._first_no or f.seq
                if kind != "skip" and not f.can_id & CAN_ERR_FLAG and self._filter.match(f):
                    found = True
                    break
        if not found and not stopped[0]:
            raise JobError("bad-request", self.nothing_text())
        self.name = history_name(self.spec, self._to_ns)

    def nothing_text(self) -> str:
        return ("No frame of the traffic history's range would be sent (frames that did not "
                "reach the bus and error frames never are; check the range, the session, "
                "the direction and the identifiers).")

    def _history_frames(self, deadline: Optional[float] = None,
                        stopped: Optional[list[bool]] = None) -> Iterator[tuple[str, Frame]]:
        return history_frames(self.reader, self.spec, until_no=self._until_no,
                              to_ns=self._to_ns, deadline=deadline, stopped=stopped,
                              stop=self._ended, missing=self._missing)

    def _missing(self, gap: dict[str, Any]) -> None:
        """A block of the range that can't be read: dropped meanwhile, or damaged."""
        if gap.get("why") == "dropped":
            raise self._trimmed()
        records = gap.get("records")
        self.skipped += records if isinstance(records, int) else 0

    @staticmethod
    def _trimmed() -> JobError:
        return JobError("history-trimmed", "The traffic history no longer has all of the range "
                        "(its size limit was reached, or it was cleared): the replay ended.")

    def history_gone(self, why: str) -> None:
        """The bus's history is about to be cleared or deleted (`why`): what was recorded is
        not played any more, nor kept. Any thread."""
        if self.finished or self._end_error is not None:
            return
        self._end_error = JobError(f"history-{why}", f"The traffic history was {why}: the "
                                   "replay ended.")
        self._poke()

    def _release(self, hub: EndedHub) -> None:
        super()._release(hub)
        self._cache = None

    def _records(self) -> Generator[tuple[Frame, bool], None, None]:
        first = True
        for item in self._read_records():
            if first and self._first_no and item[0].seq > self._first_no:
                raise self._trimmed()
            first = False
            yield item
        if first and self._first_no and not self._ended():
            raise self._trimmed()

    def _read_records(self) -> Generator[tuple[Frame, bool], None, None]:
        it = self._history_frames()
        flag = _StopFlag(self._ended)
        while True:
            batch: list[tuple[Frame, bool]] = []
            with budget.slot("replay", flag):
                for _ in range(STOP_EVERY):
                    try:
                        kind, f = next(it)
                    except StopIteration:
                        break
                    batch.append((f, kind != "skip"))
            if not batch:
                break
            yield from batch

    def _frames(self) -> Generator[tuple[int, Any], None, None]:
        """One loop's (offset, request): from the history, or the first loop's kept."""
        if self._cache is not None:
            yield from self._cache.items(self.spec.max_age_ms * 1_000_000)
            return
        keep = _LoopCache() if self.spec.loops != 1 and not self._uncached else None
        count = last = 0
        for item in super()._frames():
            count += 1
            last = item[0]
            if keep is not None and not keep.add(*item):
                keep = None                  # (too large: the next loops read the history
                self._uncached = True        # again, without trying to keep it)
            yield item
        # (only a loop read to its end is kept and counted)
        self._loop_frames = count
        self._loop_ns = last
        if keep is not None:
            self._cache = keep

    def _scan(self) -> None:
        """No decode up front: the block index's estimate (records of the blocks the range
        touches) and the range's span; exact after the first loop."""
        with budget.slot("replay", _StopFlag(self._ended)):
            count, first, last = estimate_records(self.reader, self.spec, until_no=self._until_no,
                                                  to_ns=self._to_ns)
        if not count and self._first_no:
            raise self._trimmed()       # (it had something when it was checked)
        self.total = count
        self.estimated = True
        if first is not None and last is not None:
            lo = max(first, self.spec.from_ns or first)
            hi = min(last, self._to_ns or last)
            self.duration_s = max(0, hi - lo) / 1e9

    def _first_loop_done(self) -> None:
        self.total = self._loop_frames
        self.duration_s = self._loop_ns / 1e9
        self.estimated = False
        self.progress(self.progress_done, self.total * self.spec.loops if self.spec.loops
                      else None)
        if not self.total and self._end_error is None and not self.stopping():
            self._end_error = JobError("bad-request", self.nothing_text())

    def source_details(self) -> dict[str, Any]:
        return {"from": str(self.spec.from_ns) if self.spec.from_ns is not None else None,
                "to": str(self._to_ns) if self._to_ns is not None else None,
                "session": self.spec.session, "estimated": self.estimated}

    def history_details(self) -> dict[str, Any]:
        d = super().history_details()
        d.pop("file", None)
        d.pop("estimated", None)
        return d


def history_name(spec: HistoryReplaySpec, to_ns: Optional[int] = None) -> str:
    """What a history replay's status calls its source (the `file` of a file's)."""
    to_ns = spec.to_ns if spec.to_ns is not None else to_ns
    if spec.session and spec.from_ns is None:
        return f"history, session {spec.session}"
    text = f"history {_iso(spec.from_ns)} .. {_iso(to_ns) or 'now'}"
    return text + (f", session {spec.session}" if spec.session else "")


def preview(reader: Any, spec: HistoryReplaySpec, *, budget_s: float = PREVIEW_S,
            flush: Optional[Callable[[], Any]] = None) -> dict[str, Any]:
    """What a replay of `spec` would send, counted for at most budget_s seconds: frames
    (that would be sent: the direction, the identifier filter, no error frames), rx / tx
    (of those), skipped, first_ts / last_ts (ns as text), duration_s (at speed 1),
    ids [{id, count}] (the most frequent), complete (False: counted only so far)."""
    if flush is not None:
        try:
            flush()
        except Exception:
            pass
    usage = reader.usage()
    if not usage.get("segments"):
        raise JobError("not-found", "This CAN bus has no traffic history.")
    until_no = int(usage.get("records") or 0)
    now = time.time_ns()
    to_ns = spec.to_ns if spec.to_ns is not None and spec.to_ns <= now else now
    if spec.session and reader.session(spec.session) is None:
        raise JobError("not-found", f"The traffic history has no session {spec.session} "
                       "(any more).")
    filt = spec.filter()
    stopped = [False]
    counts = {"rx": 0, "tx": 0}
    skipped = 0
    ids: Counter[int] = Counter()
    first = last = None
    with budget.slot("replay"):
        for kind, f in history_frames(reader, spec, until_no=until_no, to_ns=to_ns,
                                      deadline=time.monotonic() + budget_s, stopped=stopped):
            if kind == "skip" or f.can_id & CAN_ERR_FLAG or not filt.match(f):
                skipped += 1
                continue
            counts[kind] += 1
            ids[f.can_id & ~CAN_RTR_FLAG] += 1
            if first is None:
                first = f.ts
            last = f.ts
    total = counts["rx"] + counts["tx"]
    return {"frames": total, "rx": counts["rx"], "tx": counts["tx"], "skipped": skipped,
            "first_ts": str(first) if first is not None else None,
            "last_ts": str(last) if last is not None else None,
            "duration_s": round((last - first) / 1e9, 6) if first is not None and last is not None
            else 0.0,
            "ids": [{"id": fmt_id(i), "count": c} for i, c in ids.most_common(PREVIEW_IDS)],
            "distinct_ids": len(ids), "complete": not stopped[0],
            "from": str(spec.from_ns) if spec.from_ns is not None else None,
            "to": str(to_ns), "session": spec.session}
