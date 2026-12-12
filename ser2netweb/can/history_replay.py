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
again every loop, and known to be so after the first). Steps of the wall clock the history
recorded (CLOCK records) are taken out of the times, decided by each record's time (a frame
received before a step but written after it keeps its own; _Steps), so a timed replay
neither waits for a step forward nor bursts at a step back. A remote request
is sent with the DLC the history kept for it (length 0 in a history written before it kept
one).

The checks of the start that read the history (the store written first, the range and the
session there, a first frame that would be sent) run before the job is registered
(RecordManager.history_replay), not under the job registry's lock that the bus pages read.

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

from ..history import records as R
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, Frame, TxRequest, fmt_id
from .jobs import JobError
from .record import FrameFilter
from .replay import ReplayJob, ReplaySpec

if TYPE_CHECKING:
    import logging

FIRST_S = 3.0          # how long the start looks for the first frame of the range
PREVIEW_S = 3.0        # how long a preview counts at most
PREVIEW_IDS = 20       # identifiers a preview names (the most frequent)
FLUSH_S = 5.0          # how long the start waits for the store to write what it collected
LOOP_CACHE_BYTES = 8 << 20   # a loop's frames kept for the next loops, at most (compact,
                             # about 26 bytes per classic frame: ~300 000; more: read again)
STOP_EVERY = 256       # records read between two looks at a stop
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
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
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
        if ns < 0:
            raise JobError("bad-request", f"replay.{what} must not be before 1970.")
        return ns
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


def history_frames(reader: Any, spec: HistoryReplaySpec, *, until_no: int,
                   to_ns: Optional[int], deadline: Optional[float] = None,
                   stopped: Optional[list[bool]] = None,
                   stop: Optional[Callable[[], bool]] = None
                   ) -> Iterator[tuple[str, Frame]]:
    """("rx" | "tx" | "skip", frame) of the CAN records of the history the spec picks (its
    range, session and direction; record numbers up to `until_no`), oldest first. "skip":
    a record the replay leaves out (a frame that did not reach the bus, the other
    direction); the frame's seq is the record number, its ts the record's time with the
    wall clock's steps (CLOCK records) since the first record taken out. `deadline`
    (time.monotonic()): it stops then and sets stopped[0]; `stop()` true: it stops (a
    replay that was stopped)."""
    want_rx = spec.direction in ("all", "rx")
    want_tx = spec.direction in ("all", "tx")
    steps = _Steps()
    n = 0
    for ev in reader.iter_events(spec.from_ns, to_ns, session=spec.session or None,
                                 types=("can_rx", "can_tx", "clock")):
        if ev.no > until_no:
            return
        n += 1
        if not n % STOP_EVERY:
            if stop is not None and stop():
                return
            if deadline is not None and time.monotonic() > deadline:
                if stopped is not None:
                    stopped[0] = True
                return
        if ev.type == R.CLOCK:
            steps.add(ev.attrs, ev.ts)
            continue
        can_id = ev.can_id
        if can_id is None:
            continue
        data = ev.data
        f = Frame(ev.no, ev.ts - steps.shift(ev.ts), 0, can_id, ev.can_flags,
                  record_length(ev, data), data, 0)
        if ev.type == R.CAN_TX:
            if ev.can_result != "ok" or not want_tx or (spec.session and ev.sid != spec.session):
                yield "skip", f
                continue
            yield "tx", f
        else:
            yield ("rx" if want_rx else "skip"), f


_CROSS_NS = 1_000_000_000   # (_Steps: how close to the middle of a step back counts as past it)


class _Steps:
    """The wall clock's steps of a range (its CLOCK records: wall_ns, the time after the
    step when the store noticed it, and step_ns), and how much of them a record's time
    holds. A record after a CLOCK record may still carry a time from before that step: a
    frame received before it and handed over later (the CAN feed gathers frames, a full
    memory budget holds them; control records keep the time they happened). So a step is
    taken out of a record's time only when that time lies on the step's later side: for a
    step forward, after the middle of the jump (wall_ns - step/2); for a step back, before
    the middle of the jump back (wall_ns + |step|/2) until the records after the step come
    within _CROSS_NS of that time (then the times before the step are long past: every
    later record counts). A step smaller than twice that may misplace a late frame by at
    most the step."""

    def __init__(self) -> None:
        self._steps: list[list[int]] = []    # [wall_ns, step_ns, its later side reached]

    def add(self, attrs: dict[str, Any], ts: int) -> None:
        """A CLOCK record's attrs (and its own time: wall_ns when it has none)."""
        step, wall = attrs.get("step_ns"), attrs.get("wall_ns", ts)
        if isinstance(step, int) and not isinstance(step, bool) and step and \
                isinstance(wall, int) and not isinstance(wall, bool):
            self._steps.append([wall, step, 0])

    def shift(self, ts: int) -> int:
        out = 0
        for st in self._steps:
            wall, step, reached = st
            if step > 0:
                if ts >= wall - step // 2:
                    out += step
            else:
                middle = wall - step // 2   # (wall + |step| / 2)
                if reached or ts <= middle:
                    out += step
                    if ts >= middle - _CROSS_NS:   # (the records after the step reach the
                        st[2] = 1                  # middle: from now on every one counts)
        return out


def estimate_records(reader: Any, spec: HistoryReplaySpec, *, until_no: int,
                     to_ns: Optional[int]) -> tuple[int, Optional[int], Optional[int]]:
    """From the block index alone (no record decoded): about how many records the range
    (and the session) has, an upper bound (the blocks it touches, every record type), and
    the first / last time of those blocks."""
    lo_ts = spec.from_ns if spec.from_ns is not None else -(1 << 63)
    hi_ts = to_ns if to_ns is not None else (1 << 63)
    lo_no, hi_no = 0, until_no
    if spec.session:
        s = reader.session_table().get(spec.session) or {}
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
    """One loop's frames, compactly (arrays and one bytearray, about 26 bytes per classic
    frame instead of ~290 as tuples), up to LOOP_CACHE_BYTES."""

    def size(self) -> int:
        """Its bytes (the arrays and the data)."""
        return len(self.data) + sum(a.itemsize * len(a) for a in (
            self.offsets, self.ids, self.flags, self.lengths, self.ends))

    def __init__(self) -> None:
        self.offsets = array("q")
        self.ids = array("L")
        self.flags = array("B")
        self.lengths = array("B")
        self.ends = array("L")       # where each frame's data ends in `data`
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
        data = bytes(self.data)
        for k, offset in enumerate(self.offsets):
            end = self.ends[k]
            yield offset, TxRequest(0, self.ids[k], self.flags[k], self.lengths[k],
                                    data[start:end], 0, max_age_ns)
            start = end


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
        if self.spec.session and self.spec.session not in self.reader.session_table():
            raise JobError("not-found", f"The traffic history has no session "
                           f"{self.spec.session} (any more).")
        stopped = [False]
        found = any(kind != "skip" and not f.can_id & CAN_ERR_FLAG and self._filter.match(f)
                    for kind, f in self._history_frames(time.monotonic() + FIRST_S, stopped))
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
                              stop=self._ended)

    def _records(self) -> Generator[tuple[Frame, bool], None, None]:
        for kind, f in self._history_frames():
            yield f, kind != "skip"

    def _frames(self) -> Generator[tuple[int, Any], None, None]:
        """One loop's (offset, request): from the history, or the first loop's kept."""
        if self._cache is not None:
            yield from self._cache.items(self.spec.max_age_ms * 1_000_000)
            return
        keep = _LoopCache() if self.spec.loops != 1 and not self._uncached else None
        count = 0
        for item in super()._frames():
            count += 1
            if keep is not None and not keep.add(*item):
                keep = None                  # (too large: the next loops read the history
                self._uncached = True        # again, without trying to keep it)
            yield item
        # (only a loop read to its end is kept and counted)
        self._loop_frames = count
        if keep is not None:
            self._cache = keep

    def _scan(self) -> None:
        """No decode up front: the block index's estimate (records of the blocks the range
        touches) and the range's span; exact after the first loop."""
        count, first, last = estimate_records(self.reader, self.spec, until_no=self._until_no,
                                              to_ns=self._to_ns)
        self.total = count
        self.estimated = True
        if first is not None and last is not None:
            lo = max(first, self.spec.from_ns or first)
            hi = min(last, self._to_ns or last)
            self.duration_s = max(0, hi - lo) / 1e9

    def _first_loop_done(self) -> None:
        self.total = self._loop_frames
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
    if spec.session and spec.session not in reader.session_table():
        raise JobError("not-found", f"The traffic history has no session {spec.session} "
                       "(any more).")
    filt = spec.filter()
    stopped = [False]
    counts = {"rx": 0, "tx": 0}
    skipped = 0
    ids: Counter[int] = Counter()
    first = last = None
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
