"""A CAN log file played back into a bus (ReplayJob): through the hub's transmit path and
policy, as a session of kind "job" of the user who started it (the hub's transmit audit
names that user; a transmit lock, the allow-list, the rate limit apply to it as to any
client).

Any file formats/ reads (candump, ASC, CSV, TRC, pcapng/pcap, BLF; .gz too), or a time
range or session of the bus's traffic history (history_replay.HistoryReplayJob, the same
job with another source). Options (ReplaySpec): a speed factor, a number of loops, start
and end offsets from the file's first frame, an identifier filter and remapping, the frames
of one bus of the file, rx or tx frames only, fixed gaps instead of the file's time stamps,
as fast as the bus takes them (asap), step mode (the next frame on request), pause /
resume. Frames are sent at absolute deadlines (the time of the first
frame plus each frame's offset divided by the speed, on the monotonic clock), so delays
never add up; a frame handed to the hub later than late_ms after its deadline counts as
late, and the echo of each frame tells how far behind the plan it went on the wire (lag).
At most a window of frames (half the session's queue) waits for its answer at a time, and
fewer on a bus that takes long to send them (a low bit rate, other traffic): a file faster
than the bus takes goes out late, at the bus's pace, and none is refused for a full queue or
given up (max_age_ms) for having waited behind the others.

A replay is refused (JobError with the hub's refusal code) when transmission is not
allowed when it starts: the bus is stopped or listen-only, transmission is off, the user
may not send, somebody else holds the transmit lock. Such a refusal while it runs ends
it (failed); a frame refused on its own (id-not-allowed, fd-on-classic-bus, raw-dlc-off: a
DLC of 9..15 on a bus without cc-len8-dlc, bad-frame, bad-length, rate-limit, queue-full)
is counted and skipped. Error frames of the file are
never sent."""
from __future__ import annotations

import gzip as gzip_module
import os
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Generator, Optional, cast

from ..i18n import ngettext
from .formats import FORMATS, FormatError, FormatUnavailable, Reader, open_reader
from .frame import (CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_RAW_DLC_SHIFT, Frame, TxRequest,
                    parse_id)
from .jobs import HubPort, Job, JobError, refusal_error
from .record import FrameFilter, _bool, _known_keys, _number, _text

if TYPE_CHECKING:
    import logging

# a refusal that ends a replay (transmission is not allowed any more); others skip a frame
ENDING = frozenset({"stopped", "listen-only", "tx-disabled", "not-allowed", "locked"})
_SEND_FLAGS = F_FD | F_BRS | (0x0F << F_RAW_DLC_SHIFT)
SPEED_MIN, SPEED_MAX = 0.01, 1000.0
LOOPS_MAX = 1_000_000
FIRST_S = 5.0          # how long the start looks for the first frame of a file
STOP_EVERY = 256       # records read between two looks at a stop
# what reading a damaged file raises (zlib.error: a .gz whose compressed data is broken)
_UNREADABLE = (FormatError, OSError, EOFError, ValueError, zlib.error)


@dataclass
class ReplaySpec:
    speed: float = 1.0            # 2: twice as fast, 0.5: half as fast
    loops: int = 1                # 0: until stopped
    start_s: float = 0.0          # from the file's first frame
    end_s: float = 0.0            # 0: to its end
    ids: str = ""                 # identifiers and ranges as tx.allow_ids ("" every one)
    exclude: bool = False         # every identifier but those
    remap: dict[str, str] = field(default_factory=dict)   # "123": "456", "18DAF110x": "7E0"
    bus: str = ""                 # only the frames of this bus of the file ("" every bus)
    direction: str = "all"        # all | rx | tx: the frames the file has as received / sent
    gap_ms: float = 0.0           # > 0: one frame every gap_ms, the time stamps ignored
    loop_gap_ms: float = 0.0      # between the last frame of a loop and the first of the next
    step: bool = False            # step mode: a frame only on step()
    late_ms: float = 5.0          # handed over later than this after its time: late
    format: str = ""              # the file's format ("" from its content)
    max_age_ms: int = 0           # a frame not sent within this is given up (0: the bus's)
    asap: bool = False            # every frame as soon as the bus takes it (no times)

    KEYS: ClassVar[tuple[str, ...]] = (
        "speed", "loops", "start_s", "end_s", "ids", "exclude", "remap", "bus", "direction",
        "gap_ms", "loop_gap_ms", "step", "late_ms", "format", "max_age_ms", "asap")

    @classmethod
    def from_dict(cls, d: Any) -> ReplaySpec:
        d = _known_keys(d, cls.KEYS, "replay")
        w = "replay"
        loops = d.get("loops", 1)
        if isinstance(loops, bool) or not isinstance(loops, int) or not 0 <= loops <= LOOPS_MAX:
            raise JobError("bad-request", f"replay.loops must be 0 (endless) to {LOOPS_MAX}.")
        remap = d.get("remap") or {}
        if not isinstance(remap, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                  for k, v in remap.items()):
            raise JobError("bad-request", "replay.remap must map identifiers to identifiers.")
        max_age = d.get("max_age_ms", 0) or 0
        if isinstance(max_age, bool) or not isinstance(max_age, int) or \
                not 0 <= max_age <= 600_000:
            raise JobError("bad-request", "replay.max_age_ms must be 0 to 600000.")
        spec = cls(speed=_number(d, "speed", 1.0, w, SPEED_MIN, SPEED_MAX) or 1.0, loops=loops,
                   start_s=_number(d, "start_s", 0.0, w, 0, 1e9) or 0.0,
                   end_s=_number(d, "end_s", 0.0, w, 0, 1e9) or 0.0,
                   ids=_text(d, "ids", "", w, 2000), exclude=_bool(d, "exclude", False, w),
                   remap=dict(remap), bus=_text(d, "bus", "", w),
                   direction=_text(d, "direction", "all", w),
                   gap_ms=_number(d, "gap_ms", 0.0, w, 0, 3_600_000) or 0.0,
                   loop_gap_ms=_number(d, "loop_gap_ms", 0.0, w, 0, 3_600_000) or 0.0,
                   step=_bool(d, "step", False, w),
                   late_ms=_number(d, "late_ms", 5.0, w, 0, 60_000) or 0.0,
                   format=_text(d, "format", "", w), max_age_ms=max_age,
                   asap=_bool(d, "asap", False, w))
        spec.check()
        return spec

    def check(self) -> None:
        if self.direction not in ("all", "rx", "tx"):
            raise JobError("bad-request", "replay.direction must be all, rx or tx.")
        if self.asap and self.gap_ms:
            raise JobError("bad-request", "replay.asap and replay.gap_ms don't go together: "
                           "as fast as possible, or a fixed gap.")
        if self.end_s and self.end_s <= self.start_s:
            raise JobError("bad-request", "replay.end_s must be after start_s.")
        if self.format and self.format not in FORMATS:
            raise JobError("bad-request", f"replay.format must be one of {', '.join(FORMATS)} "
                           "(or empty: told from the file).")
        self.filter()
        self.remap_ids()

    def filter(self) -> FrameFilter:
        return FrameFilter(ids=self.ids, exclude=self.exclude, errors=False,
                           rx=self.direction in ("all", "rx"), tx=self.direction in ("all", "tx"))

    def remap_ids(self) -> dict[int, int]:
        out = {}
        for a, b in self.remap.items():
            try:
                out[parse_id(a)] = parse_id(b)
            except ValueError as e:
                raise JobError("bad-request", f"replay.remap: {e}") from None
        return out

    def to_dict(self) -> dict[str, Any]:
        return {k: (dict(v) if isinstance(v, dict) else v)
                for k in self.KEYS for v in (getattr(self, k),)}


class _Stopped(Exception):
    """The replay ended while its file was read."""


class _LogFile:
    """A log file (also .gz) as the readers read it (read, readline), up to `size` bytes (a
    file still being written: what it had when the replay started; a line cut there is left
    out). Each read looks at `stop` (_Stopped when it is true) and at `deadline`
    (time.monotonic(); FormatError after it), so a file that holds nothing for long, or a
    small .gz that unpacks to very much, holds up neither a stop nor the start."""

    def __init__(self, path: str, size: Optional[int] = None,
                 stop: Optional[Callable[[], bool]] = None,
                 deadline: Optional[float] = None) -> None:
        gz = path.endswith(".gz")
        self.name = path[:-3] if gz else path
        self._f: Any = gzip_module.open(path, "rb") if gz else open(path, "rb")
        self._size = None if gz else size
        self._stop = stop
        self._deadline = deadline
        self._pos = 0

    def _look(self) -> None:
        if self._stop is not None and self._stop():
            raise _Stopped()
        if self._deadline is not None and time.monotonic() > self._deadline:
            raise FormatError(f"no CAN frame found in it within {FIRST_S:g} s (the first "
                              f"{self._pos / 1e6:.1f} MB)")

    def read(self, n: int = -1) -> bytes:
        self._look()
        if self._size is not None:
            room = max(0, self._size - self._pos)
            n = room if n < 0 else min(n, room)
        data: bytes = self._f.read(n)
        self._pos += len(data)
        return data

    def readline(self, n: int = -1) -> bytes:
        self._look()
        if self._size is None:
            data: bytes = self._f.readline(n)
        else:
            room = max(0, self._size - self._pos)
            data = self._f.readline(room if n < 0 else min(n, room))
            if len(data) == room and data and not data.endswith(b"\n") and self._f.read(1):
                self._pos += room
                return b""
        self._pos += len(data)
        return data

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, pos: int) -> int:
        self._f.seek(pos)
        self._pos = pos
        return pos

    def close(self) -> None:
        self._f.close()


def open_log(path: str, fmt: str = "", *, size: Optional[int] = None,
             stop: Optional[Callable[[], bool]] = None,
             deadline: Optional[float] = None) -> Reader:
    """A reader of a log file (also .gz; the rest: _LogFile). JobError bad-request /
    unavailable."""
    try:
        f = _LogFile(path, size, stop, deadline)
        try:
            reader = open_reader(cast(Any, f), fmt or None)
        except BaseException:
            f.close()
            raise
        reader._owns_file = True     # (its close() closes the file: Windows deletes no open one)
        return reader
    except FormatUnavailable as e:
        raise JobError("unavailable", str(e)) from None
    except _UNREADABLE as e:
        raise JobError("bad-request", f"{os.path.basename(path)}: {e}") from None


def discard_upload(path: str) -> None:
    """Deletes an uploaded log file and the folder of its own it was put in (RecordManager
    .upload_path)."""
    try:
        os.remove(path)
    except OSError:
        pass
    try:
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass


WAKE = "replay"   # a HubPort event of the replay's own: something changed, look again


class ReplayJob(Job):
    """See the module docstring. A job of the bus (jobs.Job): JobRegistry.add() starts it
    (JobError with the hub's refusal code when transmission is not allowed, bad-request /
    not-found / unavailable for the file); pause(), resume(), step(n), set_step(on), stop()
    and cancel() control it from any thread; status()["result"] says how far it is.
    `name`: what the result calls the file (default: its base name); `discard`: the file is
    the replay's own (an upload), deleted with its folder when the replay ends."""

    kind = "replay"
    Params = ReplaySpec
    transmits = True
    source = "file"       # where the frames come from (history_replay.py: "history")
    source_checked = False   # check_source() ran (before the registry's lock)
    WINDOW = 256          # frames handed to the hub and not answered yet, at most
    WINDOW_START = 16     # ... at first (it grows while they are answered soon: _answered)
    DRAIN_S = 1.0         # how much longer than a frame's max_age the end waits for a result
    PUBLISH_S = 0.25      # the status shows the frames' results at least this often
    BATCH_NS = 200_000    # frames due within this much of the first of a batch go with it

    def __init__(self, hub: Any, params: Any = None, *, user: str, role: str, peer: str = "",
                 audit: Optional[Callable[[str, str, str, str], None]] = None, path: str = "",
                 log: Optional[logging.Logger] = None, name: str = "",
                 discard: bool = False) -> None:
        spec = params if isinstance(params, ReplaySpec) else ReplaySpec.from_dict(params)
        super().__init__(hub, spec, user=user, role=role, peer=peer, audit=audit)
        self.spec = spec
        self.path = path
        self.log = log
        # what the status calls the file (an upload's own name), and whether the file is
        # the replay's own (an upload): deleted when it ends
        self.name = name or os.path.basename(path)
        self.discard = discard
        self._filter = spec.filter()
        self._remap = spec.remap_ids()
        self._tx: Optional[HubPort] = None
        self._cv = threading.Condition()
        self._paused_at: Optional[int] = None
        self._shift = 0                # ns the plan moved by pauses and steps
        self._base = 0                 # monotonic ns of offset 0
        self._wall_base = 0            # time.time_ns() at _base
        self._steps = 0
        self._step_mode = spec.step
        self._rebase = False
        self._ref = 0
        self._planned: dict[int, int] = {}   # ref -> planned wall time (ns)
        self._outstanding = 0
        self._window = self._window_max = self.WINDOW
        self._handed: dict[int, int] = {}    # ref -> monotonic ns it was handed over
        self._shrunk = 0               # answers to come before the window shrinks again
        self._went = False             # a frame was sent since the last one that expired
        self._size: Optional[int] = None     # the file's size when the replay started
        self._end_error: Optional[JobError] = None
        self.stopped_by = ""
        # progress
        self.total = 0                 # frames per loop (after the filters)
        self.duration_s = 0.0          # of one loop, at speed 1
        self._partial = False          # stopped while it counted: total, duration unknown
        self.loop = 0
        self.submitted = 0
        self.sent = 0
        self.expired = 0
        self.failed = 0
        self.refused: dict[str, int] = {}
        self.skipped = 0               # error frames, frames of other buses, filtered
        self.unreadable = 0            # what of the file could not be read as a frame ...
        self.unreadable_first = ""     # ... and why, of the first
        self.late = 0
        self.max_late_ms = 0.0
        self.lag_sum_ms = 0.0
        self.lag_count = 0
        self.lag_max_ms = 0.0
        self.position_s = 0.0
        self._published = 0.0
        self._dirty = False            # results or frames the status does not show yet

    # ------------------------------------------------------------------ the job
    def prepare(self) -> None:
        """Checks the source (unless check_source() ran already: RecordManager runs it
        before the job registry's lock) and the transmission policy now (in the caller's
        thread)."""
        if not self.source_checked:
            self.check_source()
        self._tx = self.port(kind="job", may_tx=True, want_own=False, want_errors=False,
                             filters=((CAN_ERR_FLAG, CAN_ERR_FLAG),))
        tx = getattr(self.hub.bus, "tx", None)
        queue = getattr(tx, "session_queue", 1000) if tx is not None else 1000
        self._window_max = max(1, min(self.WINDOW, int(queue) // 2 or 1))
        self._window = min(self.WINDOW_START, self._window_max)
        code = self._tx.refusal(0)
        if code in ENDING:
            raise refusal_error(code)
        self._publish()

    def check_source(self) -> None:
        """JobError unless the file is there and holds a CAN frame."""
        self.source_checked = True
        if not self.path or not os.path.isfile(self.path):
            raise JobError("not-found", f"No such file: {os.path.basename(self.path)}.")
        try:   # (what is added from now on, also by this replay's frames, is not read)
            self._size = os.path.getsize(self.path)
        except OSError:
            pass
        reader = open_log(self.path, self.spec.format, size=self._size,
                          deadline=time.monotonic() + FIRST_S)
        try:   # (a file that holds no frame at all is no CAN log: refused now)
            first = next(iter(reader), None)
        except _UNREADABLE as e:
            raise JobError("bad-request", f"{self.name}: {e}") from None
        finally:
            reader.close()
        if first is None:
            why = f" ({reader.problems[0]})" if reader.problems else ""
            raise JobError("bad-request", f"{self.name}: no CAN frame in it{why}.")

    def nothing_text(self) -> str:
        """Why a replay with nothing to send ends (English, as JobError texts)."""
        return "No frame of the file is in the window and passes the filters."

    def run(self) -> None:
        self._scan()
        if self.stopping():
            self._publish()     # (the status says who stopped it)
            return
        if not self.total:
            raise JobError("bad-request", self.nothing_text())
        self.progress(0, self.total * self.spec.loops if self.spec.loops else None)
        self._publish()
        loops = self.spec.loops
        loop_gap = int(self.spec.loop_gap_ms * 1e6)
        start_offset = 0
        self._base = time.monotonic_ns()
        self._wall_base = time.time_ns()
        n = 0
        while not self.stopping() and self._end_error is None and (loops == 0 or n < loops):
            n += 1
            self.loop = n
            last = self._play(start_offset)
            if last is None:
                break
            if n == 1:
                self._first_loop_done()
            if self.spec.asap:
                # (no times: the next loop goes loop_gap after this one's last frame is out)
                self._drain()
                start_offset = time.monotonic_ns() - self._base - self._shift + loop_gap
            else:
                start_offset = last + loop_gap \
                    + (int(self.spec.gap_ms * 1e6) if self.spec.gap_ms else 0)
        if self._end_error is None and not self.stopping():
            self._drain()
        self._publish()
        if self.log is not None:
            self.log.info("CAN replay %s of %s ended: %d of %d frame(s) sent, %d late, "
                          "refused %s", self.id, self.name, self.sent,
                          self.submitted, self.late, self.refused or "none")
        if self._end_error is not None:
            raise self._end_error

    def summary(self) -> str:
        text = ngettext("{0} frame sent.", "{0} frames sent.", self.sent).format(self.sent)
        if self.unreadable:
            text += " " + ngettext(
                "{0} line of the file could not be read and was left out ({1}).",
                "{0} lines of the file could not be read and were left out ({1}).",
                self.unreadable).format(self.unreadable, self.unreadable_first)
        return text

    def history_details(self) -> dict[str, Any]:
        spec = self.spec
        return {"source": self.source, "file": self.name, "speed": spec.speed,
                "asap": spec.asap, "loops": spec.loops, "direction": spec.direction,
                "ids": spec.ids, **self.source_details()}

    def history_result(self) -> dict[str, Any]:
        return {"sent": self.sent, "submitted": self.submitted, "late": self.late,
                "expired": self.expired, "failed": self.failed, "refused": dict(self.refused),
                "stopped_by": self.stopped_by}

    # ------------------------------------------------------------------ control
    def pause(self) -> None:
        with self._cv:
            if self._paused_at is None and not self.finished:
                self._paused_at = time.monotonic_ns()
        self._poke()

    def resume(self) -> None:
        with self._cv:
            if self._paused_at is not None:
                self._shift += time.monotonic_ns() - self._paused_at
                self._paused_at = None
                if not self._step_mode:
                    self._steps = 0      # (steps left over are not for a later pause)
        self._poke()

    def step(self, count: int = 1) -> int:
        """In step mode (or paused): the next `count` frames go now (else nothing).
        Returns the steps waiting."""
        with self._cv:
            if self._step_mode or self._paused_at is not None:
                self._steps += max(0, int(count))
            steps = self._steps
        self._poke()
        return steps

    def set_step(self, on: bool) -> None:
        """Step mode on or off (off: the rest keeps the file's times from the next frame)."""
        with self._cv:
            if self._step_mode and not on:
                self._rebase = True
                self._steps = 0
            self._step_mode = bool(on)
        self._poke()

    def stop(self, user: str = "") -> None:
        """Ends the replay (the frames not sent yet are dropped); it ends as cancelled."""
        if user:
            self.stopped_by = user
        self.cancel()

    def _cleanup(self) -> None:
        super()._cleanup()
        if self.discard and self.path:
            discard_upload(self.path)

    def _poke(self) -> None:
        port = self._tx
        if port is not None:
            port.event(WAKE, {})
        self._publish()

    # ------------------------------------------------------------------ hub events
    def _pump(self, timeout: float) -> None:
        """Takes what the port has (waiting up to `timeout` for something): the results of
        the frames, the hub's end, the replay's own wake-ups."""
        port = self._tx
        if port is None:
            return
        for item in port.take(timeout, self._stop):
            if item[0] != "event":
                continue
            if item[1] == "tx":
                self._result(item[2])
                self._dirty = True
            elif item[1] == "closed" and self._end_error is None:
                self._end_error = JobError("closed", "The CAN bus stopped.")
        # (the status follows what was sent at least every PUBLISH_S, also between steps)
        if self._dirty and time.monotonic() - self._published >= self.PUBLISH_S:
            self._publish()

    def _result(self, data: dict[str, Any]) -> None:
        result = data.get("result", "")
        ref = int(data.get("ref") or 0)
        with self._cv:
            handed = self._handed.pop(ref, None)
            if handed is None:          # (given up already: _drain)
                return
            self._answered(result, time.monotonic_ns() - handed)
            self._outstanding = max(0, self._outstanding - 1)
            planned = self._planned.pop(ref, None)
            if result == "sent":
                self.sent += 1
                ts = data.get("ts") or 0
                if planned is not None and ts:
                    lag = max(0.0, (int(ts) - planned) / 1e6)
                    self.lag_sum_ms += lag
                    self.lag_count += 1
                    self.lag_max_ms = max(self.lag_max_ms, lag)
            elif result == "expired":
                self.expired += 1
            elif result in ("failed", "flushed"):
                self.failed += 1
            else:
                self.refused[result] = self.refused.get(result, 0) + 1
                if result in ENDING and self._end_error is None:
                    e = refusal_error(result)
                    self._end_error = JobError(result, "Transmission is not allowed any "
                                               "more: " + e.detail)

    def _max_age_ns(self) -> int:
        """How long a frame may wait before the hub gives it up."""
        tx = getattr(self.hub.bus, "tx", None)
        ms = self.spec.max_age_ms or getattr(tx, "max_age_ms", 0) or 2000
        return max(1, int(ms)) * 1_000_000

    def _answered(self, result: str, waited: int) -> None:
        """(under _cv) Sizes the window by how long the frames wait for their turn on the
        bus: it grows while the answers come soon and the window is what holds the replay
        back, and halves when a frame waited long, well before frames expire for having
        waited behind the others. Frames that expire though nothing goes out at all (nobody
        acknowledges) say nothing about the pace: the window grows."""
        age = self._max_age_ns()
        self._shrunk = max(0, self._shrunk - 1)
        grow = shrink = False
        if result == "sent":
            self._went = True
            shrink = waited * 4 > age
            grow = waited * 8 < age and self._outstanding * 2 >= self._window
        elif result == "expired":
            shrink, self._went = self._went, False
            grow = not shrink
        if shrink and not self._shrunk:
            self._window = max(1, self._window // 2)
            self._shrunk = self._outstanding      # (those handed over before it)
        elif grow:
            self._window = min(self._window_max, self._window + 1)

    # ------------------------------------------------------------------ the thread
    def _records(self) -> Generator[tuple[Frame, bool], None, None]:
        """The frames of the source, in order: (frame, usable) (not usable: a frame of
        another bus of the file; skipped, but the window's offsets count from the first
        frame of the file)."""
        try:
            reader = open_log(self.path, self.spec.format, size=self._size, stop=self._ended)
        except _Stopped:
            return
        bus = self.spec.bus
        try:
            for n, rec in enumerate(reader, 1):
                if not n % STOP_EVERY and self._ended():
                    return
                yield rec.frame, not bus or rec.bus == bus
        except _Stopped:
            return
        except _UNREADABLE as e:
            # (damaged after the start's check, a .gz cut short: the file's error, no crash)
            raise JobError("bad-request", f"{self.name}: {e}") from None
        finally:
            if reader.skipped > self.unreadable:    # (each loop reads the same file)
                self.unreadable = reader.skipped
                self.unreadable_first = reader.problems[0] if reader.problems else ""
            reader.close()

    def _frames(self) -> Generator[tuple[int, TxRequest], None, None]:
        """(offset in ns from the first frame of the window, at speed 1, the request) of the
        frames of one loop (asap: all at offset 0)."""
        spec = self.spec
        first_ts: Optional[int] = None
        window_ts: Optional[int] = None
        k = 0
        records = self._records()
        try:
            for f, usable in records:
                if first_ts is None:
                    first_ts = f.ts
                if f.can_id & CAN_ERR_FLAG or not usable or not self._filter.match(f):
                    self.skipped += 1
                    continue
                rel = f.ts - first_ts
                if rel < spec.start_s * 1e9:
                    self.skipped += 1
                    continue
                if spec.end_s and rel > spec.end_s * 1e9:
                    break
                if window_ts is None:
                    window_ts = f.ts
                if spec.asap:
                    offset = 0
                elif spec.gap_ms:
                    offset = int(k * spec.gap_ms * 1e6)
                else:
                    offset = max(0, f.ts - window_ts)
                k += 1
                can_id = f.can_id
                key = can_id & ~CAN_RTR_FLAG
                if key in self._remap:
                    can_id = self._remap[key] | (can_id & CAN_RTR_FLAG)
                yield offset, TxRequest(0, can_id, f.flags & _SEND_FLAGS, f.length,
                                        b"" if can_id & CAN_RTR_FLAG else f.data, 0,
                                        self.spec.max_age_ms * 1_000_000)
        finally:
            records.close()

    def _scan(self) -> None:
        """The frames and the duration of one loop (stops when the replay is stopped)."""
        count = 0
        last = 0
        for offset, _req in self._frames():
            count += 1
            last = offset
            if not count % 4096 and self.stopping():
                break
        self._partial = self.stopping()
        self.skipped = 0            # (counted again while it plays)
        self.total = count
        self.duration_s = last / 1e9

    def _first_loop_done(self) -> None:
        """After the first loop (a source that counted beforehand only roughly corrects it
        here)."""

    def _play(self, loop_offset: int) -> Optional[int]:
        """One loop; the plan's offset of its last frame (None: it stopped)."""
        speed = self.spec.speed
        late_ns = int(self.spec.late_ms * 1e6)
        last = loop_offset
        batch: list[tuple[int, TxRequest]] = []
        due = 0      # the plan's time when the batch's first frame was due
        frames = self._frames()
        try:
            for offset, req in frames:
                planned = loop_offset + (offset if self.spec.gap_ms else int(offset / speed))
                last = planned
                # frames due by the time the batch goes join it, at most a window of them
                # (a replay behind its plan would else take every overdue frame at once); a
                # later one waits
                if batch and (planned > due + self.BATCH_NS or len(batch) >= self._window
                              or self._stepping()):
                    if not self._send(batch, late_ns):
                        return None
                    batch = []
                if not batch:
                    if not self._wait_for(planned):
                        return None
                    due = max(planned, time.monotonic_ns() - self._base - self._shift)
                batch.append((planned, req))
            if batch and not self._send(batch, late_ns):
                return None
        finally:
            frames.close()
        return last

    def _stepping(self) -> bool:
        return self._step_mode or self._paused_at is not None

    def _deadline(self, planned: int) -> int:
        return self._base + self._shift + planned

    def _ended(self) -> bool:
        return self.stopping() or self._end_error is not None

    def _wait_for(self, planned: int) -> bool:
        """Waits until the frame planned at `planned` ns is due (or a step is asked for in
        step mode); False when the replay ends."""
        while True:
            if self._ended():
                return False
            with self._cv:
                if self._rebase:
                    self._rebase = False
                    now = time.monotonic_ns()
                    self._shift = now - self._base - planned
                    if self._paused_at is not None:
                        self._paused_at = now    # (the pause up to now is in the plan)
                stepping = self._stepping()
                if stepping and self._steps > 0:
                    self._steps -= 1
                    # (the plan follows: the rest keeps its times from this frame on)
                    now = time.monotonic_ns()
                    self._shift = now - self._base - planned
                    if self._paused_at is not None:
                        self._paused_at = now
                    return True
            if stepping:
                self._pump(0.2)
                continue
            left = self._deadline(planned) - time.monotonic_ns()
            if left <= 0:
                return True
            seconds = left / 1e9
            if seconds > 0.03:
                self._pump(min(seconds - 0.02, 0.2))
            else:
                self._sleep(seconds)

    @staticmethod
    def _sleep(seconds: float) -> None:
        """The last part of a wait (time.sleep: high resolution on Windows since Python
        3.11, unlike a timed lock wait)."""
        time.sleep(seconds)

    def _send(self, batch: list[tuple[int, TxRequest]], late_ns: int) -> bool:
        """Hands a batch to the hub: no more frames at a time than the window has room
        for (WINDOW frames handed over and not answered), waiting for answers before the
        rest. The session's queue holds twice the window, so a replay behind its plan
        sends late rather than having frames refused as queue-full."""
        i = 0
        while i < len(batch):
            room = self._room()
            port = self._tx
            if not room or port is None:
                return False
            piece = batch[i:i + room]
            i += len(piece)
            with self._cv:
                reqs = []
                now_mono = time.monotonic_ns()
                for planned, req in piece:
                    self._ref = self._ref % 0x7FFFFFFF + 1
                    reqs.append(req._replace(ref=self._ref))
                    self._handed[self._ref] = now_mono
                    # (as fast as possible: how long after it was handed over it was on
                    # the bus; else after its planned time)
                    self._planned[self._ref] = time.time_ns() if self.spec.asap else \
                        self._wall_base + self._shift + planned
                    late = now_mono - self._deadline(planned)
                    if late > late_ns and not self._step_mode and not self.spec.asap:
                        self.late += 1
                        self.max_late_ms = max(self.max_late_ms, late / 1e6)
                self._outstanding += len(reqs)
                self.submitted += len(reqs)
                self.position_s = piece[-1][0] / 1e9
            port.send(reqs)
            self.progress(self.submitted)
            self._dirty = True
            if self.submitted % 64 < len(reqs):
                self._publish()
        return not self._ended()

    def _room(self) -> int:
        """Waits until fewer than the window's frames are unanswered, and none of them for
        half its max_age; how many more it takes now (0: the replay ends)."""
        while True:
            self._pump(0)
            if self._ended():
                return 0
            with self._cv:
                room = self._window - self._outstanding
                oldest = next(iter(self._handed.values()), None)
                if oldest is not None and \
                        (time.monotonic_ns() - oldest) * 2 > self._max_age_ns():
                    room = 0
            if room > 0:
                return room
            self._pump(0.05)

    def _drain(self) -> None:
        """Waits for the results of the frames handed over: as long as they keep coming, and
        after the last one for as long as a frame may wait in the hub. Frames still without
        a result then count as expired."""
        patience = self._max_age_ns() / 1e9 + self.DRAIN_S
        deadline = time.monotonic() + patience
        while self._outstanding and time.monotonic() < deadline and not self._ended():
            before = self._outstanding
            self._pump(0.05)
            if self._outstanding < before:
                deadline = time.monotonic() + patience
        if self._outstanding and not self._ended():
            with self._cv:
                self.expired += self._outstanding
                self._outstanding = 0
                self._planned.clear()
                self._handed.clear()

    def _publish(self) -> None:
        self._published = time.monotonic()
        self._dirty = False
        with self._cv:
            spec = self.spec
            out = {
                "file": self.name, "frames": None if self._partial else self.total,
                "duration_s": None if self._partial else round(
                    self.total * spec.gap_ms / 1e3 if spec.gap_ms
                    else self.duration_s / spec.speed, 6),
                "loop": self.loop, "submitted": self.submitted, "sent": self.sent,
                "expired": self.expired, "failed": self.failed, "refused": dict(self.refused),
                "skipped": self.skipped, "unreadable": self.unreadable,
                "unreadable_first": self.unreadable_first, "late": self.late,
                "max_late_ms": round(self.max_late_ms, 3),
                "lag_avg_ms": round(self.lag_sum_ms / self.lag_count, 3)
                if self.lag_count else None,
                "lag_max_ms": round(self.lag_max_ms, 3), "position_s": round(self.position_s, 6),
                "step_mode": self._step_mode, "paused": self._paused_at is not None,
                "steps_waiting": self._steps, "stopped_by": self.stopped_by,
                "source": self.source, **self.source_details()}
        with self._lock:
            self.result_data = out

    def source_details(self) -> dict[str, Any]:
        """What the status says of the source besides its name (`file`)."""
        return {}
