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

A remote request is sent with length 0: the traffic history keeps no DLC for it.

The job's start, end and settings are LINE_EVENTs replay-start / replay-end in the bus's
history (source "history", from, to, session) and audit records (can_job_start, can_job_end;
the web layer adds can_history_replay with the range).
"""
from __future__ import annotations

import datetime
import time
from collections import Counter
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Generator, Iterator, Optional

from ..history import records as R
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, Frame, fmt_id
from .jobs import JobError
from .record import FrameFilter
from .replay import ReplayJob, ReplaySpec

if TYPE_CHECKING:
    import logging

FIRST_S = 3.0          # how long the start looks for the first frame of the range
PREVIEW_S = 3.0        # how long a preview counts at most
PREVIEW_IDS = 20       # identifiers a preview names (the most frequent)
FLUSH_S = 5.0          # how long the start waits for the store to write what it collected
_DIRECTIONS = ("all", "rx", "tx")
_FILE_KEYS = ("bus", "format")   # ReplaySpec's keys a history has no use for


def parse_time(value: Any, what: str) -> Optional[int]:
    """ns since the epoch from an integer (ns), a text of digits (ns) or RFC 3339 text
    ("2026-12-13T10:00:00Z", "...+03:00"; without an offset: local time); None for
    None / "". JobError bad-request for anything else."""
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
        except ValueError:
            raise JobError("bad-request", f"replay.{what}: {value!r} is not a time (ns "
                           "since 1970, or RFC 3339 like 2026-12-13T10:00:00Z).") from None
        if t.tzinfo is None:
            t = t.astimezone()   # (local time)
        return int(t.timestamp() * 1_000_000) * 1000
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


def history_frames(reader: Any, spec: HistoryReplaySpec, *, until_no: int,
                   to_ns: Optional[int], deadline: Optional[float] = None,
                   stopped: Optional[list[bool]] = None
                   ) -> Iterator[tuple[str, Frame]]:
    """("rx" | "tx" | "skip", frame) of the CAN records of the history the spec picks (its
    range, session and direction; record numbers up to `until_no`), oldest first. "skip":
    a record the replay leaves out (a frame that did not reach the bus, the other
    direction); the frame's seq is the record number. `deadline` (time.monotonic()): it
    stops then and sets stopped[0]."""
    want_rx = spec.direction in ("all", "rx")
    want_tx = spec.direction in ("all", "tx")
    n = 0
    for ev in reader.iter_events(spec.from_ns, to_ns, session=spec.session or None,
                                 types=("can_rx", "can_tx")):
        if ev.no > until_no:
            return
        n += 1
        if deadline is not None and not n % 512 and time.monotonic() > deadline:
            if stopped is not None:
                stopped[0] = True
            return
        can_id = ev.can_id
        if can_id is None:
            continue
        data = ev.data
        f = Frame(ev.no, ev.ts, 0, can_id, ev.can_flags, len(data), data, 0)
        if ev.type == R.CAN_TX:
            if ev.can_result != "ok" or not want_tx or (spec.session and ev.sid != spec.session):
                yield "skip", f
                continue
            yield "tx", f
        else:
            yield ("rx" if want_rx else "skip"), f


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

    # ------------------------------------------------------------------ the source
    def check_source(self) -> None:
        """The history must have the range (and the session), with a CAN frame in it; its
        end is fixed now (to: not after now; the newest record number now)."""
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
        found = any(kind != "skip" and not f.can_id & CAN_ERR_FLAG
                    for kind, f in self._history_frames(time.monotonic() + FIRST_S, stopped))
        if not found and not stopped[0]:
            raise JobError("bad-request", "No CAN frame of the bus's traffic history is in "
                           "this range (frames that did not reach the bus and error frames "
                           "are never sent).")
        self.name = history_name(self.spec, self._to_ns)

    def _history_frames(self, deadline: Optional[float] = None,
                 stopped: Optional[list[bool]] = None) -> Iterator[tuple[str, Frame]]:
        return history_frames(self.reader, self.spec, until_no=self._until_no,
                              to_ns=self._to_ns, deadline=deadline, stopped=stopped)

    def _records(self) -> Generator[tuple[Frame, bool], None, None]:
        for kind, f in self._history_frames():
            yield f, kind != "skip"

    def source_details(self) -> dict[str, Any]:
        return {"from": str(self.spec.from_ns) if self.spec.from_ns is not None else None,
                "to": str(self._to_ns) if self._to_ns is not None else None,
                "session": self.spec.session}

    def history_details(self) -> dict[str, Any]:
        d = super().history_details()
        d.pop("file", None)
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
