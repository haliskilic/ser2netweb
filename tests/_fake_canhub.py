"""A stand-in for a CAN hub (ser2netweb/can/hub.py) for the tests of the jobs (jobs.py,
drivertest.py, bittiming.py's scan): the calls a job makes on a hub, and a scripted DUT.

    hub = FakeHub(dut=lambda hub, session, req: ...)   # called for each submitted frame
    hub.echo(session, req)               # the job's own frame back (its echo)
    hub.reply(session, 0x78, b"...")     # a frame from the bus to that session
    hub.tx(session, req, "expired")      # the `tx` event of a request

The DUT runs in the job's thread, inside submit(): what it delivers is in the job's inbox
before submit() returns, so a test decides the exact order of echoes, answers and events.
A DUT returns the submit code ("queued" when it returns None). A session gets what it asked
for only, by the hub's own rule (its filters, which go for its own echoes too, own frames,
error frames)."""
from __future__ import annotations

import itertools
import time
import types
from typing import Any, Callable, Optional

from ser2netweb.can.backend import BusSettings, LinkInfo
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import ORIGIN_BUS, Frame, TxRequest
from ser2netweb.can.hub import CanHub, HubError


class FakeHub:
    def __init__(self, *, dut: Optional[Callable[..., Optional[str]]] = None,
                 bus: Optional[dict] = None, tx: Optional[dict] = None,
                 refusal: Optional[str] = None, wanted: Optional[dict] = None,
                 actual: Optional[dict] = None, load: float = 0.0, confirms: bool = True,
                 settings_result: Optional[Callable[[BusSettings], dict]] = None) -> None:
        self.bus = CanBusConfig.from_dict({
            "name": "fake", "adapter": {"backend": "sim", "channel": "fake"},
            "bus": {"bitrate": 500000, **(bus or {})}, "tx": {"enabled": True, **(tx or {})}})
        self.state = "running"
        self.dut = dut
        self.refusal = refusal
        self.wanted = wanted if wanted is not None else {"bitrate": 500000}
        self.actual = actual
        self.load = load
        self.confirms = confirms      # the adapter gives transmit echoes (tx.confirms)
        self.dropped = 0
        self.snapshots = 0
        self.snapshot_error: Optional[Exception] = None
        self.settings_result = settings_result
        self.settings_error: Optional[Exception] = None
        self.settings_log: list[BusSettings] = []
        self.lock: Optional[str] = None
        self.lock_error: Optional[HubError] = None
        self.release_error: Optional[Exception] = None
        self.link_info = LinkInfo(state="error-active", up=True, tec=0, rec=0)
        self.sessions: list[Any] = []
        self.closed: list[Any] = []
        self.sent: list[tuple[Any, TxRequest]] = []
        self.history: Any = None
        self._sid = itertools.count(1)
        self._seq = itertools.count(1)

    # ------------------------------------------------------------------ the hub's calls
    def open_session(self, kind: str, user: str, role: str, peer: str, may_tx: bool, sink: Any,
                     *, want_own: bool = False, want_errors: bool = True,
                     filters: tuple = ()) -> Any:
        s = types.SimpleNamespace(id=next(self._sid), kind=kind, user=user, role=role,
                                  may_tx=may_tx, sink=sink, want_own=want_own,
                                  want_errors=want_errors, filters=tuple(filters))
        self.sessions.append(s)
        return s

    def close_session(self, s: Any) -> None:
        self.closed.append(s)

    def submit(self, s: Any, requests: list[TxRequest]) -> list[str]:
        codes = []
        for req in requests:
            self.sent.append((s, req))
            code = self.dut(self, s, req) if self.dut is not None else None
            codes.append(code or "queued")
        return codes

    def tx_refusal(self, s: Any, can_id: int, flags: int, _raw: bool) -> Optional[str]:
        return self.refusal

    def snapshot(self) -> dict[str, Any]:
        self.snapshots += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return {"totals": {"dropped": self.dropped}, "tx": {"confirms": self.confirms},
                "settings": {"wanted": self.wanted, "actual": self.actual}}

    def load_percent(self) -> float:
        return self.load

    def link(self) -> LinkInfo:
        return self.link_info

    def lock_holder(self, kind: str) -> Optional[str]:
        return self.lock

    def lock_take(self, user: str, kinds: Any, seconds: float, text: str = "", *,
                  role: str = "", peer: str = "") -> None:
        if self.lock_error is not None:
            raise self.lock_error
        self.lock = user

    def lock_release(self, user: str, kinds: Any = (), *, role: str = "", peer: str = "") -> None:
        if self.release_error is not None:
            raise self.release_error
        self.lock = None

    def settings_set(self, s: Any, settings: BusSettings) -> dict[str, Any]:
        if self.settings_error is not None:
            raise self.settings_error
        self.settings_log.append(settings)
        if self.settings_result is not None:
            return self.settings_result(settings)
        return {"ok": True}

    # ------------------------------------------------------------------ the DUT's side
    def frame(self, can_id: int, data: bytes = b"", *, flags: int = 0,
              origin: int = ORIGIN_BUS, hw: int = 0, length: Optional[int] = None) -> Frame:
        return Frame(next(self._seq), time.time_ns(), hw, can_id, flags,
                     len(data) if length is None else length, bytes(data), origin)

    @staticmethod
    def deliver(s: Any, *frames: Frame) -> None:
        wanted = [f for f in frames if CanHub._wants(s, f)]
        if wanted:
            s.sink.frames(wanted)

    def echo(self, s: Any, req: TxRequest, *, data: Optional[bytes] = None, hw: int = 0,
             can_id: Optional[int] = None) -> Frame:
        """The job's own frame as the hub hands it back (origin: its session)."""
        f = self.frame(req.can_id if can_id is None else can_id,
                       req.data if data is None else data, flags=req.flags, origin=s.id,
                       hw=hw)
        self.deliver(s, f)
        return f

    def reply(self, s: Any, can_id: int, data: bytes = b"", *, flags: int = 0,
              hw: int = 0) -> Frame:
        f = self.frame(can_id, data, flags=flags, hw=hw)
        self.deliver(s, f)
        return f

    @staticmethod
    def tx(s: Any, req: TxRequest, result: str = "sent", **extra: Any) -> None:
        s.sink.event("tx", {"ref": req.ref, "result": result, "ts": time.time_ns(), **extra})

    @staticmethod
    def event(s: Any, kind: str, data: Optional[dict] = None) -> None:
        s.sink.event(kind, data or {})
