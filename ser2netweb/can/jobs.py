"""Jobs on a CAN bus: the driver test tools (drivertest.py) and the bit-rate scan
(bittiming.py). A job runs in a thread of its own and reaches the bus as any client does,
through a session of the hub (HubPort): its frames go through the hub's transmit path, its
policy, queues, locks and audit, under the name of the user who started the job. Progress
and the result are JSON-ready dicts (Job.status()), a job can be cancelled at any time,
and a job that changes the bus settings holds the bus's settings lock while it runs and
puts the settings back at the end.

    job = make_job("canfdtest", hub, {"count": 1000}, user="alice", role="operator")
    job.start()            # raises JobError(code, detail) when it can't run now
    job.status()           # {id, kind, bus, user, state, verdict, progress, result, summary, ...}
    job.cancel(); job.wait(5)

JobRegistry keeps the jobs of the process (the web layer's list) and limits how many run
on one bus. Texts for people (Job.summary(), the findings of diag.py) are translated when
they are asked for, in the language of the request that asks; JobError texts are English,
as the REST API's are."""
from __future__ import annotations

import dataclasses
import itertools
import logging
import math
import threading
import time
import types
import typing
from collections import deque
from typing import Any, Callable, Optional, TypeVar, Union

from ..i18n import _
from .backend import BusSettings
from .frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_RTR_FLAG, CAN_SFF_MASK, Frame, TxRequest
from .hub import ROLE_RANK, HubError

LOG = logging.getLogger("ser2net.can.jobs")

STATES = ("starting", "running", "done", "cancelled", "error")
FINISHED = frozenset(("done", "cancelled", "error"))
INBOX_FRAMES = 200_000        # frames a job's session holds before it drops (and counts)
PROBLEMS_KEPT = 100           # problems a job lists one by one (the rest are only counted)
# a full-identifier filter mask: the identifier, its format and remote bit (CAN_RAW rules)
EXACT_MASK = CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_EFF_MASK

_job_ids = itertools.count(1)
P = TypeVar("P")


class JobError(Exception):
    """A job that can't start, or stopped on a failure: `code` for programs (the hub's
    refusal codes, bad-request, not-allowed, locked, busy, stopped, closed, internal),
    the English text for the log and the REST API."""

    def __init__(self, code: str, detail: str) -> None:
        # (a text of the request may be quoted in it: always one an answer can carry)
        detail = detail.encode("utf-8", "backslashreplace").decode("utf-8")
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------- parameters
def read_params(cls: type[P], data: Optional[dict[str, Any]]) -> P:
    """A job's parameters (`cls`, a dataclass) from a JSON object: every key optional,
    unknown keys and values of the wrong type refused with JobError("bad-request"); then
    the dataclass's own check() (also JobError)."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise JobError("bad-request", "The parameters must be a JSON object.")
    hints = typing.get_type_hints(cls)
    rest = dict(data)
    kw: dict[str, Any] = {}
    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        if f.name in rest:
            kw[f.name] = _coerce(f.name, rest.pop(f.name), hints[f.name])
    if rest:
        raise JobError("bad-request", f"Unknown parameters: {', '.join(sorted(rest))}.")
    obj = cls(**kw)
    check = getattr(obj, "check", None)
    if callable(check):
        check()
    return obj


def _coerce(name: str, value: Any, hint: Any) -> Any:
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin in (Union, types.UnionType):
        if value is None and type(None) in args:
            return None
        inner = [a for a in args if a is not type(None)]
        return _coerce(name, value, inner[0]) if len(inner) == 1 else value
    if hint is Any:
        return _finite(name, value)
    if hint is bool:
        if isinstance(value, bool):
            return value
        raise JobError("bad-request", f"{name}: expected true or false.")
    if hint is int:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or \
                (isinstance(value, float) and not value.is_integer()):
            raise JobError("bad-request", f"{name}: expected a whole number.")
        return int(value)
    if hint is float:
        try:
            if not isinstance(value, bool) and isinstance(value, (int, float)) and \
                    math.isfinite(value):
                return float(value)
        except OverflowError:     # (a whole number no float holds)
            pass
        raise JobError("bad-request", f"{name}: expected a number.")
    if hint is str:
        if isinstance(value, str):
            return value
        raise JobError("bad-request", f"{name}: expected a text.")
    if origin is list:
        if not isinstance(value, list):
            raise JobError("bad-request", f"{name}: expected a list.")
        item = args[0] if args else Any
        return [_coerce(f"{name}[{i}]", v, item) for i, v in enumerate(value)]
    if origin is dict or hint is dict:
        if not isinstance(value, dict):
            raise JobError("bad-request", f"{name}: expected an object.")
        return dict(_finite(name, value))
    return value


def _finite(name: str, value: Any) -> Any:
    """`value`, any JSON: refused with a number in it that JSON can't write (NaN, 1e999):
    the job's status, which has its parameters, could not be answered."""
    todo = [value]
    while todo:
        v = todo.pop()
        if isinstance(v, float) and not math.isfinite(v):
            raise JobError("bad-request", f"{name}: a number that is not finite.")
        if isinstance(v, dict):
            todo += v.values()
        elif isinstance(v, (list, tuple)):
            todo += v
    return value


def params_dict(params: Any) -> dict[str, Any]:
    """A parameters dataclass as JSON."""
    if dataclasses.is_dataclass(params) and not isinstance(params, type):
        return dataclasses.asdict(params)
    return {}


def bad(text: str) -> JobError:
    return JobError("bad-request", text)


def exact_filter(can_id: int) -> tuple[int, int]:
    """A hub session filter that lets exactly this identifier through (data and remote
    frames: the remote bit is not compared)."""
    mask = CAN_EFF_FLAG | (CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK)
    return can_id & ~CAN_RTR_FLAG, mask


# ---------------------------------------------------------------------------- statistics
def summarise(values: list[float]) -> dict[str, Any]:
    """count, min, max, mean, median, p90, p99, stddev of a list of numbers (None when
    empty)."""
    n = len(values)
    if not n:
        return {"count": 0, "min": None, "max": None, "mean": None, "median": None,
                "p90": None, "p99": None, "stddev": None}
    s = sorted(values)
    mean = sum(s) / n
    var = sum((v - mean) ** 2 for v in s) / n

    def q(p: float) -> float:
        return s[min(n - 1, max(0, math.ceil(p * n) - 1))]

    return {"count": n, "min": s[0], "max": s[-1], "mean": mean, "median": q(0.5),
            "p90": q(0.9), "p99": q(0.99), "stddev": math.sqrt(var)}


def histogram(values: list[float], buckets: int = 20,
              width: Optional[float] = None) -> list[dict[str, Any]]:
    """[{from, to, count}] over min..max in `buckets` equal parts (or of `width`)."""
    if not values:
        return []
    low, high = min(values), max(values)
    if width is None or width <= 0:
        buckets = max(1, min(200, buckets))
        width = (high - low) / buckets if high > low else 1.0
    else:
        low = math.floor(low / width) * width
        buckets = max(1, min(1000, math.floor((high - low) / width) + 1))
    counts = [0] * buckets
    for v in values:
        counts[min(buckets - 1, max(0, int((v - low) / width)))] += 1
    return [{"from": low + i * width, "to": low + (i + 1) * width, "count": c}
            for i, c in enumerate(counts)]


def frame_time(f: Frame, hardware: bool) -> int:
    """A frame's time in ns: the adapter's clock (`hardware`) or the kernel's stamp."""
    return f.hw if hardware else f.ts


class Problems:
    """What went wrong in a job: counts by code and the first PROBLEMS_KEPT one by one."""

    def __init__(self, keep: int = PROBLEMS_KEPT) -> None:
        self.keep = keep
        self.counts: dict[str, int] = {}
        self.items: list[dict[str, Any]] = []

    def add(self, code: str, **data: Any) -> None:
        self.counts[code] = self.counts.get(code, 0) + 1
        if len(self.items) < self.keep:
            self.items.append({"code": code, **data})

    def __len__(self) -> int:
        return sum(self.counts.values())

    def describe(self) -> dict[str, Any]:
        return {"counts": dict(self.counts), "items": list(self.items),
                "more": max(0, len(self) - len(self.items))}


# ---------------------------------------------------------------------------- the port
class EndedHub:
    """What a finished job keeps of its hub: the bus. The hub itself holds the bus's recent
    frames, tens of megabytes; one that was stopped meanwhile (the bus restarted, its adapter
    changed) must not stay in memory for as long as the job is listed."""

    state = "stopped"

    def __init__(self, bus: Any) -> None:
        self.bus = bus


class HubPort:
    """A job's way onto the bus: a session of the hub (its user, role, transmit policy,
    locks and audit) whose frames and events land, in the order the hub delivered them,
    in an inbox the job's thread empties with take(). The inbox holds at most
    `max_frames` frames; beyond that new frames are dropped and counted (`lost`)."""

    def __init__(self, hub: Any, *, user: str, role: str, peer: str = "", kind: str = "tool",
                 may_tx: bool = True, filters: tuple[tuple[int, int], ...] = (),
                 want_own: bool = True, want_errors: bool = True,
                 max_frames: int = INBOX_FRAMES) -> None:
        self.hub = hub
        self.max_frames = max(1, max_frames)
        self._cv = threading.Condition()
        self._items: deque[tuple[Any, ...]] = deque()
        self._frames = 0
        self._ref = 0
        self.lost = 0
        self.closed = ""          # why the hub closed the session ("" while open)
        self.session = hub.open_session(kind, user, role, peer, may_tx, self, want_own=want_own,
                                        want_errors=want_errors, filters=tuple(filters))

    # the hub's FrameSink
    def frames(self, batch: list[Frame]) -> None:
        with self._cv:
            room = self.max_frames - self._frames
            if room < len(batch):
                self.lost += len(batch) - max(0, room)
                if room <= 0:
                    return
                batch = batch[:room]
            self._items.append(("frames", batch))
            self._frames += len(batch)
            self._cv.notify_all()

    def event(self, kind: str, data: dict[str, Any]) -> None:
        if isinstance(self.hub, EndedHub):
            return
        with self._cv:
            if kind == "closed":
                self.closed = str(data.get("reason") or "closed")
            self._items.append(("event", kind, data))
            self._cv.notify_all()

    # the job's side
    def take(self, timeout: float, stop: Optional[threading.Event] = None) -> list[tuple[Any, ...]]:
        """What came in since the last call, in order: ("frames", [Frame]) and
        ("event", kind, data) items; waits up to `timeout` s for the first one (less when
        `stop` is set)."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cv:
            while not self._items and not (stop is not None and stop.is_set()) \
                    and not self.closed:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            items = list(self._items)
            self._items.clear()
            self._frames = 0
        return items

    def wake(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def ref(self) -> int:
        """The next request reference of this port (1, 2, ...)."""
        self._ref += 1
        return self._ref

    def request(self, can_id: int, data: bytes = b"", *, flags: int = 0,
                length: Optional[int] = None, ref: Optional[int] = None, gap_ns: int = 0,
                max_age_ns: int = 0) -> TxRequest:
        if length is None:
            length = len(data)
        return TxRequest(self.ref() if ref is None else ref, can_id, flags, length,
                         b"" if can_id & CAN_RTR_FLAG else bytes(data[:length]), gap_ns,
                         max_age_ns)

    def send(self, requests: list[TxRequest]) -> list[str]:
        """hub.submit(): "queued" or the refusal code per request (each also gets its
        `tx` event)."""
        return list(self.hub.submit(self.session, requests))

    def refusal(self, can_id: int, flags: int = 0) -> Optional[str]:
        """The refusal code the hub would give a frame now (None: it would take it)."""
        code = self.hub.tx_refusal(self.session, can_id, flags, False)
        return str(code) if code else None

    def close(self) -> None:
        if not isinstance(self.hub, EndedHub):
            self.hub.close_session(self.session)
        self.wake()

    def let_go(self, hub: EndedHub) -> None:
        """After close(), when the job ended: keeps neither the hub nor what waits in the
        inbox."""
        with self._cv:
            self.hub = hub
            self._items.clear()
            self._frames = 0


def refusal_error(code: str) -> JobError:
    """A JobError for one of the hub's transmit refusal codes."""
    texts = {
        "stopped": "The bus is not running.",
        "listen-only": "The adapter only listens on this bus: it can't send.",
        "tx-disabled": "Transmission is switched off for this bus.",
        "not-allowed": "This account may not transmit on this bus.",
        "locked": "Somebody else holds the transmit lock of this bus.",
        "id-not-allowed": "An identifier of this job is not in the bus's list of allowed ones.",
        "fd-on-classic-bus": "This job sends CAN FD frames, but the bus runs classic CAN.",
        "raw-dlc-off": "This job sends classic frames with a DLC of 9..15, but the bus does "
                       "not run cc-len8-dlc (bus.cc_len8_dlc).",
        "bad-frame": "This job's frame is not a valid CAN frame.",
        "bad-length": "This job's frame has a length CAN does not have.",
        "rate-limit": "The bus's rate limit refused this job's frames.",
        "queue-full": "The transmit queue of this job is full.",
    }
    return JobError(code, texts.get(code, f"The hub refused the frame: {code}."))


# ---------------------------------------------------------------------------- the job
class Job:
    """The base of every job (see the module docstring). A subclass sets `kind`,
    `Params` (a dataclass), `transmits` / `configures`, and implements run() (the job's
    thread; it reads self.params, checks self.stopping(), fills self.result_data and
    self.verdict) and summary()."""

    kind = "job"
    Params: Any = None
    transmits = True          # sends frames: operator role and a bus that may transmit
    configures = False        # changes the bus settings: may configure, the settings lock

    def __init__(self, hub: Any, params: Any = None, *, user: str, role: str, peer: str = "",
                 audit: Optional[Callable[[str, str, str, str], None]] = None) -> None:
        self.hub = hub
        self.id = f"t{next(_job_ids)}"
        self.user = user
        self.role = role if role in ROLE_RANK else "viewer"
        self.peer = peer
        self._audit = audit
        if self.Params is not None and not dataclasses.is_dataclass(params):
            params = read_params(self.Params, params)
        self.params = params
        self.state = "starting"
        self.verdict: Optional[str] = None      # pass | fail | None (no verdict)
        self.error: Optional[dict[str, str]] = None
        self.created = time.time()
        self.started = 0.0
        self.ended = 0.0
        self.progress_done = 0
        self.progress_total: Optional[int] = None
        self.result_data: dict[str, Any] = {}
        self._stop = threading.Event()
        self._done = threading.Event()
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._ports: list[HubPort] = []
        self._dropped_ports: list[HubPort] = []
        self._locked_config = False
        self._restore: Optional[BusSettings] = None
        self._config_session: Any = None
        # who started it, for CanManager's look whether they may still transmit
        # (sequences.jobs.Who; None: not looked at)
        self.starter: Any = None
        self._revoked = ""

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> Job:
        """Checks that the job may run now (JobError when not), opens what it needs and
        starts its thread."""
        with self._lock:
            if self._thread is not None:
                raise JobError("bad-request", "The job was started already.")
            self.check()
            try:
                self.prepare()
            except BaseException:
                self._cleanup()
                raise
            self._thread = threading.Thread(target=self._main, name=f"can-job-{self.id}",
                                            daemon=True)
            self.state = "running"
            self.started = time.time()
        self._record("can_job_start", f"{self.kind} {self.id}")
        self._history("start", **self.history_details())
        self._thread.start()
        return self

    def cancel(self) -> None:
        """Asks the job to stop; it ends soon after with state `cancelled`."""
        self._stop.set()
        for port in list(self._ports):
            port.wake()

    def revoke(self, why: str) -> None:
        """Ends the job with an error: whoever started it may not transmit any more."""
        self._revoked = why
        self.cancel()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """True once the job has finished."""
        return self._done.wait(timeout)

    @property
    def finished(self) -> bool:
        return self.state in FINISHED

    def stopping(self) -> bool:
        return self._stop.is_set()

    def sleep(self, seconds: float) -> bool:
        """Waits; False when the job was cancelled meanwhile."""
        return not self._stop.wait(max(0.0, seconds))

    # ------------------------------------------------------------------ for subclasses
    def check(self) -> None:
        """Raises JobError when the job can't run now: the bus is not running, the role
        is too low, the settings may not be changed by this user."""
        hub = self.hub
        if getattr(hub, "state", "") != "running":
            raise JobError("stopped", "The bus is not running.")
        if self.transmits and ROLE_RANK.get(self.role, 0) < 1:
            raise JobError("not-allowed", "This job sends frames: it needs the operator role.")
        if self.configures:
            may_configure(hub, self.user, self.role)

    def prepare(self) -> None:
        """Opens the job's ports and checks what the hub would refuse (in the caller's
        thread, so start() can refuse at once)."""

    def run(self) -> None:
        raise NotImplementedError

    def summary(self) -> str:
        """One sentence about the result so far, in the language of the caller."""
        return ""

    def history_details(self) -> dict[str, Any]:
        """What the bus's traffic history notes of the job when it starts (<kind>-start)."""
        return {}

    def history_result(self) -> dict[str, Any]:
        """What the bus's traffic history notes of the job when it ends (<kind>-end)."""
        return {}

    def port(self, **kw: Any) -> HubPort:
        """A session of the job on the hub (closed when the job ends)."""
        kw.setdefault("may_tx", self.transmits)
        port = HubPort(self.hub, user=self.user, role=self.role, peer=self.peer, **kw)
        self._ports.append(port)
        return port

    def drop_port(self, port: HubPort) -> None:
        if port in self._ports:
            self._ports.remove(port)
        port.close()
        self._dropped_ports.append(port)

    def require_tx(self, port: HubPort, can_id: int, flags: int = 0) -> None:
        """Raises JobError when the hub would refuse this frame now."""
        code = port.refusal(can_id, flags)
        if code:
            raise refusal_error(code)

    def progress(self, done: int, total: Optional[int] = None) -> None:
        self.progress_done = done
        if total is not None:
            self.progress_total = total

    # ------------------------------------------------------------------ the settings
    def hold_config(self, seconds: float) -> None:
        """Takes the bus's settings lock for this job (kept when the user holds it
        already) and remembers the settings to put back."""
        hub = self.hub
        holder = hub.lock_holder("config")
        if holder is not None and holder != self.user:
            raise JobError("locked", f"{holder} holds the settings lock of this bus.")
        if holder is None:
            try:
                hub.lock_take(self.user, ("config",), max(60.0, seconds),
                              f"{self.kind} test {self.id}", role=self.role, peer=self.peer)
            except HubError as e:
                raise JobError(e.code, e.detail) from None
            self._locked_config = True
        wanted = hub.snapshot()["settings"]["wanted"]
        self._restore = BusSettings(**wanted) if wanted else None

    def apply_settings(self, settings: BusSettings) -> dict[str, Any]:
        """hub.settings_set() through the job's settings session: the hub's result
        ({ok, warning, wanted, actual, differs}). JobError when the hub refuses."""
        if self._config_session is None:
            # (a session without a sink: it receives nothing)
            self._config_session = self.hub.open_session("tool", self.user, self.role,
                                                         self.peer, False, None)
        try:
            return dict(self.hub.settings_set(self._config_session, settings))
        except HubError as e:
            raise JobError(e.code, e.detail) from None

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        """The job as JSON: id, kind, bus, user, role, peer, state, verdict, times,
        progress, params, result (what there is so far), summary (translated), error."""
        with self._lock:
            total = self.progress_total
            done = self.progress_done
            percent = None
            if total:
                percent = round(min(100.0, 100.0 * done / total), 1)
            end = self.ended or time.time()
            return {"id": self.id, "kind": self.kind, "bus": getattr(self.hub.bus, "id", ""),
                    "user": self.user, "role": self.role, "peer": self.peer,
                    "state": self.state, "verdict": self.verdict, "created": self.created,
                    "started": self.started or None, "ended": self.ended or None,
                    "elapsed_s": round(end - self.started, 3) if self.started else 0.0,
                    "progress": {"done": done, "total": total, "percent": percent},
                    "params": params_dict(self.params),
                    "result": _copy(self.result_data), "summary": self._summary(),
                    "error": dict(self.error) if self.error else None}

    def result(self) -> dict[str, Any]:
        with self._lock:
            return _copy(self.result_data)

    # ------------------------------------------------------------------ inside
    def _summary(self) -> str:
        text = self.summary()
        failed = self.result_data.get("restore_error")
        if failed:
            text = (text + " " + _("The bus settings could not be put back: {0}").format(
                failed)).strip()
        return text

    def _main(self) -> None:
        try:
            self.run()
            state = "cancelled" if self._stop.is_set() else "done"
            error = None
        except JobError as e:
            state, error = "error", {"code": e.code, "detail": e.detail}
        except Exception as e:
            LOG.exception("CAN job %s (%s) failed", self.id, self.kind)
            state, error = "error", {"code": "internal", "detail": str(e) or type(e).__name__}
        try:
            self._cleanup()
        except Exception:
            LOG.exception("CAN job %s (%s): cleaning up failed", self.id, self.kind)
        with self._lock:
            if self._revoked and error is None:
                state, error = "error", {"code": "not-allowed", "detail": self._revoked}
            if error is None:
                for port in self._ports:
                    if port.closed:
                        state, error = "error", {"code": "closed", "detail":
                                                 f"The bus closed the job's session: {port.closed}."}
                        break
            self.state = state
            self.error = error
            self.ended = time.time()
        self._record("can_job_end", f"{self.kind} {self.id}: {state}"
                     + (f", {self.verdict}" if self.verdict else ""))
        self._history("end", state=state, verdict=self.verdict,
                      error=error["code"] if error else "", **self.history_result())
        self._release(EndedHub(self.hub.bus))
        self._done.set()

    def _release(self, hub: EndedHub) -> None:
        """The job ended: it stays listed for a while, without what it worked with (the
        hub, its ports' frames). A subclass drops more."""
        for port in self._ports + self._dropped_ports:
            port.let_go(hub)
        self._dropped_ports.clear()
        self.hub = hub

    def _cleanup(self) -> None:
        if self._restore is not None and self._config_session is not None:
            try:
                result = self.hub.settings_set(self._config_session, self._restore)
                # (refused, but the adapter runs them anyway: no step had been applied)
                failed = "" if result.get("ok", True) or not result.get("differs", True) else \
                    str(result.get("warning") or "failed")
            except Exception as e:
                failed = str(e) or type(e).__name__
            if failed:
                LOG.warning("CAN job %s: putting the bus settings back failed: %s", self.id,
                            failed)
                with self._lock:
                    self.result_data["restore_error"] = failed
        self._restore = None
        if self._config_session is not None:
            self.hub.close_session(self._config_session)
            self._config_session = None
        for port in list(self._ports):
            port.close()
        if self._locked_config:
            try:
                self.hub.lock_release(self.user, ("config",), role=self.role, peer=self.peer)
            except Exception:
                LOG.debug("CAN job %s: releasing the settings lock failed", self.id,
                          exc_info=True)
            self._locked_config = False

    def _record(self, action: str, detail: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit(self.user, action, detail, self.peer)
        except Exception:
            LOG.exception("CAN job %s: writing the audit record failed", self.id)

    def _history(self, phase: str, **details: Any) -> None:
        """A LINE_EVENT <kind>-start / <kind>-end (replay-start, capture-end, ... as the
        serial lines' replay-start / capture-start) in the bus's traffic history
        (hub.history) by the job's user: at the start with the job's session, at the end
        without (it is closed by then)."""
        hist = getattr(self.hub, "history", None)
        if hist is None:
            return
        what = f"{self.kind}-{phase}"
        port = self._ports[0] if self._ports and phase == "start" else None
        try:
            hist.event(what, self.user, port.session.id if port is not None else 0,
                       kind=self.kind, job=self.id, **details)
        except Exception:
            LOG.exception("CAN job %s: the traffic history's %s event failed", self.id, what)


def may_configure(hub: Any, user: str, role: str) -> None:
    """Raises JobError unless this user may change the bus settings now (the rules of
    hub.settings_set(): admins; operators when the bus lets them; nobody else holding
    the settings lock; ser2netweb manages the adapter)."""
    rank = ROLE_RANK.get(role, 0)
    if rank < 1 or (rank == 1 and not hub.bus.tx.operators_may_configure):
        raise JobError("not-allowed", "Changing the bus settings needs the admin role "
                       "(or an operator, when the bus lets operators configure it).")
    holder = hub.lock_holder("config")
    if holder is not None and holder != user:
        raise JobError("locked", f"{holder} holds the settings lock of this bus.")
    if not hub.bus.bus.manage:
        raise JobError("not-managed", "This bus leaves the adapter's settings alone "
                       "(bus.manage is off).")


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy(v) for v in value]
    return value


# ---------------------------------------------------------------------------- the registry
def job_kinds() -> dict[str, type[Job]]:
    """The jobs make_job() knows, by kind."""
    from . import bittiming, drivertest
    kinds: dict[str, type[Job]] = {}
    classes: list[type[Job]] = [*drivertest.JOBS, bittiming.BitrateScan]
    for cls in classes:
        kinds[cls.kind] = cls
    return kinds


def make_job(kind: str, hub: Any, params: Optional[dict[str, Any]] = None, *, user: str,
             role: str, peer: str = "",
             audit: Optional[Callable[[str, str, str, str], None]] = None) -> Job:
    """A job of `kind` with its parameters read from JSON (JobError bad-request)."""
    cls = job_kinds().get(kind)
    if cls is None:
        raise JobError("bad-request", f"Unknown job kind {kind!r}.")
    return cls(hub, params, user=user, role=role, peer=peer, audit=audit)


class JobRegistry:
    """The jobs of this process: started through add(), listed, found, cancelled; at
    most `per_bus` running on one bus and only one there that changes its settings;
    finished jobs are kept for `keep_s` seconds (at most `keep` of them)."""

    def __init__(self, *, per_bus: int = 4, keep: int = 50, keep_s: float = 3600.0) -> None:
        self.per_bus = per_bus
        self.keep = keep
        self.keep_s = keep_s
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}

    def add(self, job: Job) -> Job:
        """Starts the job (JobError when it can't run, or `busy` beyond the limits). Its
        place is taken under the registry's lock, its start (which may read files or the
        traffic history) runs after it: the bus pages, which list the jobs on the event
        loop, never wait for a start."""
        with self._lock:
            self._room_locked(job)
            self._jobs[job.id] = job   # (its place while it starts: counted as running)
        try:
            job.start()
        except BaseException:
            with self._lock:
                self._jobs.pop(job.id, None)
            raise
        return job

    def check_room(self, job: Job) -> None:
        """JobError busy when add() would refuse `job` for the limits now: a cheap look
        before a costly preparation (add() looks again)."""
        with self._lock:
            self._room_locked(job)

    def _room_locked(self, job: Job) -> None:
        bus_id = getattr(job.hub.bus, "id", "")
        self._prune_locked()
        running = [j for j in self._jobs.values()
                   if not j.finished and getattr(j.hub.bus, "id", "") == bus_id]
        if len(running) >= self.per_bus:
            raise JobError("busy", f"{len(running)} jobs run on this bus already; "
                           "wait for one to end or cancel one.")
        if job.configures and any(j.configures for j in running):
            raise JobError("busy", "Another job changes the settings of this bus now.")

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def jobs(self, bus_id: Optional[str] = None) -> list[Job]:
        with self._lock:
            self._prune_locked()
            return [j for j in self._jobs.values()
                    if bus_id is None or getattr(j.hub.bus, "id", "") == bus_id]

    def status(self, bus_id: Optional[str] = None) -> list[dict[str, Any]]:
        return [j.status() for j in self.jobs(bus_id)]

    def cancel(self, job_id: str, user: str, role: str) -> bool:
        """Cancels a job: one's own, or any as an admin. False when there is none."""
        job = self.get(job_id)
        if job is None:
            return False
        if job.user != user and role != "admin":
            raise JobError("not-allowed", "That job belongs to another user.")
        job.cancel()
        return True

    def cancel_bus(self, bus_id: str) -> int:
        """Cancels every running job of a bus (it stops or goes away)."""
        count = 0
        for job in self.jobs(bus_id):
            if not job.finished:
                job.cancel()
                count += 1
        return count

    def _prune_locked(self) -> None:
        now = time.time()
        done = sorted((j for j in self._jobs.values() if j.finished), key=lambda j: j.ended)
        for j in done:
            if now - j.ended > self.keep_s:
                del self._jobs[j.id]
        done = [j for j in done if j.id in self._jobs]
        for j in done[:max(0, len(done) - self.keep)]:
            del self._jobs[j.id]
