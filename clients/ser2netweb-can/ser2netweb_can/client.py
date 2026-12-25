"""The client of a ser2netweb CAN bus: CanClient (asyncio) and SyncCanClient (the same,
usable from any thread).

    async with CanClient("https://lab-pc:8080", "lab-can", token) as bus:
        await bus.subscribe(filters=[(0x123, 0x7FF)])
        results = await bus.send([outgoing(0x123, b"\\x01\\x02")])
        async for frame in bus.frames():
            print(frame)

One WebSocket per client (subprotocol ser2netweb.can.v1, `Authorization: Bearer`). After
a broken connection the client connects again by itself and asks for the frames after
the last one it got; what the server could no longer give is reported as a "gap" event
(so are the frames after `after_seq` it no longer keeps), frames the server or this
client had to drop as "lost" events. Nothing is lost silently. When the bus started anew
in between (its numbers start from 1 again), the client takes everything the new run
still has and says so (a gap event with "reset").
"""
from __future__ import annotations

import asyncio
import atexit
import collections
import contextlib
import json
import logging
import socket
import ssl
import statistics
import struct
import sys
import threading
import time
import uuid
import weakref
from typing import (Any, AsyncIterator, Awaitable, Callable, Coroutine, Deque, Dict, Iterable, List,
                    NamedTuple, Optional, Sequence, Set, Tuple, TypeVar)

from . import stream
from ._version import __version__
from .errors import (ApiError, AuthError, CanClientError, ConnectError, Disconnected, Forbidden,
                     NotFound, ProtocolMismatch, RequestRefused, TlsError, printable)
from .frames import Event, Filter, Frame, Item, Outgoing, TxResult
from .rest import RestClient, api_error, check_token, parse_url, stream_url, warn_plain
from .tls import TlsOptions, check_peer

log = logging.getLogger("ser2netweb_can")
T = TypeVar("T")

# a filter no frame passes (the identifier would need the RTR and the error flag at once)
MATCH_NOTHING: Tuple[Filter, ...] = ((0xFFFFFFFF, 0xFFFFFFFF),)
LOCK_KINDS = ("tx", "config")
# the bit timing and the modes the server's settings take (its BusSettings)
SETTINGS_KEYS = frozenset((
    "bitrate", "sample_point", "sjw", "fd", "data_bitrate", "data_sample_point", "data_sjw",
    "listen_only", "one_shot", "restart_ms", "berr_reporting", "tq", "prop_seg", "phase_seg1",
    "phase_seg2", "data_tq", "data_prop_seg", "data_phase_seg1", "data_phase_seg2",
    # the modes for driver tests, and transmitter delay compensation (tdc_mode: "" the
    # driver's choice, "auto", "manual", "off"; tdcv, tdco, tdcf)
    "fd_non_iso", "cc_len8_dlc", "loopback", "presume_ack", "triple_sampling", "tdc_mode",
    "tdcv", "tdco", "tdcf"))
# what only CAN FD has, as when not asked for: CAN FD switched off takes them back to these
FD_ONLY: Dict[str, Any] = {"fd_non_iso": False, "tdc_mode": "", "tdcv": 0, "tdco": 0,
                           "tdcf": 0}
TDC_MODES = ("", "auto", "manual", "off")
# close codes after which connecting again does not help: access refused
PERMANENT_CLOSE_CODES = frozenset((4002,))
STALE_TX_S = 60.0           # a frame without an answer this long is reported as "timeout" ...
STALE_MARGIN_S = 10.0       # ... or this long past its max age, where that is later
MAX_PENDING_TX = 20000      # frames waiting for their answer at a time
# nothing heard of the server this long past the max age of the frames that wait for their
# answer: it is asked (PING); no answer within this time again: the network holds the frames
STALL_MARGIN_S = 1.0
STALL_LOOK_S = 0.5
RETRY_JOBS_S = 2.0          # how often periodic frames the server refused are tried again
# refusals of a periodic frame that trying again does not change (the others pass: the bus
# is starting, somebody holds the lock, transmission is off, ...)
LASTING_REFUSALS = frozenset(("bad-frame", "bad-length", "bad-request", "id-not-allowed",
                              "not-allowed"))
# the bit timing in time quanta, which decides over the rate and the sample point
SEGMENTS = ("tq", "prop_seg", "phase_seg1", "phase_seg2")


async def _wait_for(aw: Awaitable[T], timeout: Optional[float]) -> T:
    """asyncio.wait_for, but a cancellation of the caller is never lost: before Python 3.12
    asyncio's own returns the result when the cancellation comes just after it."""
    fut: asyncio.Future[T] = asyncio.ensure_future(aw)
    try:
        await asyncio.wait({fut}, timeout=timeout)
    except BaseException:
        fut.cancel()
        raise
    if not fut.done():
        fut.cancel()
        await asyncio.wait({fut})
        if fut.cancelled():
            raise asyncio.TimeoutError
    return fut.result()


class ClockEstimate(NamedTuple):
    """The server's clock against this computer's: offset_ns = server time - local time,
    the median of several PING/PONG round trips (rtt_ns their median round trip)."""
    offset_ns: int
    rtt_ns: int
    samples: int
    at: float          # time.monotonic() of the estimate


class PeriodicJob:
    """A frame the server sends every `period` seconds for this client (count times, 0:
    until removed). The server's job id changes when the client connects again."""

    def __init__(self, frame: Outgoing, period: float, count: int = 0) -> None:
        self.frame = frame
        self.period = period
        self.count = count
        self.server_id: Any = None
        self.connection = 0      # the connection of the client server_id belongs to
        self.waiting = ""        # why the server does not take it for now (tried again)
        self.dropped = ""        # why it was given up
        self.started = time.monotonic()

    def remaining(self) -> int:
        """Beats left of a counted job (estimated from the time), 0 for an endless one."""
        if not self.count:
            return 0
        # (the server sends the first beat at once, the next ones a period apart)
        done = int((time.monotonic() - self.started) / self.period) + 1 if self.period else 0
        return max(self.count - done, 0)

    def over(self) -> bool:
        """A counted job whose last beat was at least a period ago."""
        return bool(self.count) and (
            time.monotonic() - self.started > self.count * self.period)

    def __repr__(self) -> str:
        return (f"PeriodicJob(id={self.server_id!r}, can_id=0x{self.frame.can_id:X}, "
                f"period={self.period:g}, count={self.count})")


class _Buffer:
    """Frames and events waiting for the reader: bounded (the oldest go first; the frames
    among them are counted and reported as a "lost" event, where "client"), readable from
    the event loop (get) and from any thread (get_sync)."""

    def __init__(self, maxlen: int) -> None:
        self.maxlen = max(1, maxlen)
        self._items: Deque[Item] = collections.deque()
        self._cond = threading.Condition()
        self._event: Optional[asyncio.Event] = None
        self._dropped = 0
        self.dropped_total = 0
        self.closed = False

    def bind(self) -> None:
        """Called on the event loop (asyncio objects belong to the loop that runs)."""
        self._event = asyncio.Event()

    def put(self, items: Sequence[Item]) -> None:
        with self._cond:
            if self.closed:
                return
            self._items.extend(items)
            over = len(self._items) - self.maxlen
            while over > 0:
                old = self._items.popleft()
                over -= 1
                if isinstance(old, Frame):
                    self._dropped += 1
                elif old.kind == "lost":
                    self._dropped += int(old.data.get("count") or 0)
            self._cond.notify_all()
        if self._event is not None:
            self._event.set()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()
        if self._event is not None:
            self._event.set()

    def __len__(self) -> int:
        return len(self._items)

    def _take(self) -> Optional[Item]:
        if self._dropped:
            n, self._dropped = self._dropped, 0
            self.dropped_total += n
            return Event("lost", {"count": n, "where": "client"})
        if self._items:
            return self._items.popleft()
        return None

    def get_sync(self, timeout: Optional[float] = None) -> Optional[Item]:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                item = self._take()
                if item is not None or self.closed:
                    return item
                if deadline is None:
                    self._cond.wait()
                else:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return None
                    self._cond.wait(left)

    async def get(self, timeout: Optional[float] = None) -> Optional[Item]:
        if self._event is None:
            raise RuntimeError("_Buffer.bind() first")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._cond:
                item = self._take()
                if item is not None or self.closed:
                    return item
            # put() runs on this loop too: nothing can come in between the check and this
            self._event.clear()
            if deadline is None:
                await self._event.wait()
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                try:
                    await _wait_for(self._event.wait(), left)
                except asyncio.TimeoutError:
                    return None


def _ws_check() -> None:
    """websockets' asyncio client (14.2 or later) is there."""
    try:
        import websockets.asyncio.client  # noqa: F401
    except ImportError:
        raise CanClientError("the websockets package (14.2 or later) is missing: "
                             "pip install websockets") from None


def _ws_kwargs_supported(name: str) -> bool:
    import inspect

    from websockets.asyncio.client import connect as ws_connect
    return name in inspect.signature(ws_connect.__init__).parameters


def merged_settings(base: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """The bus settings to send for `changes` on top of `base` (what the bus has), as the
    server's PUT .../settings merges them: CAN FD switched off takes what only CAN FD has
    (FD_ONLY) back to not asked for, and a TDC mode takes the values it can't have back
    to 0 (tdcv, tdco and tdcf without TDC, tdcv in auto mode, where the controller measures
    it), a new bit rate or sample point the time segments of the old one (they would
    decide), unless `changes` names them."""
    merged = {**{k: v for k, v in base.items() if k in SETTINGS_KEYS}, **changes}
    for prefix in ("", "data_"):
        segments = [prefix + key for key in SEGMENTS]
        new_rate = any(key in changes and changes[key] != base.get(key)
                       for key in (prefix + "bitrate", prefix + "sample_point"))
        if new_rate and not any(key in changes for key in segments):
            merged.update({key: 0 for key in segments if merged.get(key)})
    if changes.get("fd") is False:
        for key, value in FD_ONLY.items():
            if key not in changes:
                merged[key] = value
    mode = changes.get("tdc_mode")
    unused = (("tdcv", "tdco", "tdcf") if mode in ("", "off") else ("tdcv",) if mode == "auto"
              else ())
    for key in unused:
        if key not in changes:
            merged[key] = 0
    return merged


def _settings_of(snapshot: dict[str, Any], which: str = "actual") -> dict[str, Any]:
    """settings.actual (or .wanted) of a status snapshot, {} when it has none."""
    s = snapshot.get("settings")
    if isinstance(s, dict):
        part = s.get(which)
        if isinstance(part, dict):
            return part
    return {}


class CanClient:
    """One connection to one CAN bus of a ser2netweb server (asyncio).

    url: the server (http(s)://host:port[/prefix]); bus: its id or name; token: an API
    token of the server (viewer: watch only; operator: send, lock, settings when allowed).
    filters: (can_id, mask) pairs the server applies (frame passes when can_id & mask ==
    filter & mask, any pair; none: everything); errors: error frames too; own: also the
    echoes of the frames this client sent; after_seq: start with the frames after this
    sequence number that the server still keeps (None: from now on; those it no longer
    has are reported as a gap event).
    """

    def __init__(self, url: str, bus: str, token: Optional[str] = None, *,
                 tls: Optional[TlsOptions] = None, filters: Iterable[Filter] = (),
                 errors: bool = True, own: bool = False, after_seq: Optional[int] = None,
                 reconnect: bool = True, queue_frames: int = 100_000, clock_samples: int = 5,
                 clock_interval: float = 60.0, open_timeout: float = 10.0,
                 request_timeout: float = 10.0) -> None:
        parse_url(url)   # (raises ValueError for a URL that is none)
        check_token(token)
        self.url = url
        self.bus_ref = bus
        self.token = token or None
        self.tls = tls or TlsOptions()
        self.user_agent = f"ser2netweb-can/{__version__}"
        self.rest = RestClient(url, self.token, self.tls, timeout=request_timeout,
                               user_agent=self.user_agent)
        self.filters: Tuple[Filter, ...] = tuple((int(i), int(m)) for i, m in filters)
        self.errors = errors
        self.own = own
        self.reconnect = reconnect
        self.clock_samples = clock_samples
        self.clock_interval = clock_interval
        self.open_timeout = open_timeout
        self.request_timeout = request_timeout
        self._first_after = after_seq
        # what the server told
        self.bus_id = ""
        self.bus_name = ""
        self.bus_info: dict[str, Any] = {}    # the bus as the server lists it (its config)
        self.hello: dict[str, Any] = {}
        self.snapshot: dict[str, Any] = {}
        self.session: Any = None
        self.clock: Optional[ClockEstimate] = None
        self.last_seq = 0
        self.closed_reason = ""
        # why the client ended by itself (AuthError, NotFound, ...); None: closed by its
        # owner, or not ended
        self.closed_error: Optional[CanClientError] = None
        self.stats: Dict[str, int] = {"frames": 0, "lost_server": 0, "gaps": 0, "missed": 0,
                                      "reconnects": 0, "tx_sent": 0, "tx_failed": 0}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._buffer = _Buffer(queue_frames)
        self._ws: Any = None
        self._outq: Optional[asyncio.Queue[Optional[bytes]]] = None
        self._conn_tasks: List[asyncio.Task[Any]] = []
        self._conn_done: Optional[asyncio.Event] = None
        self._close_code: Optional[int] = None
        self._close_text = ""
        self._controls: Dict[int, Tuple[str, asyncio.Future[dict[str, Any]],
                                        Optional[Callable[[dict[str, Any]], None]]]] = {}
        self._pongs: Dict[int, asyncio.Future[int]] = {}
        # ref -> its future, its callback, when to stop waiting for the answer
        self._tx: Dict[int, Tuple[asyncio.Future[TxResult],
                                  Optional[Callable[[TxResult], None]], float]] = {}
        # while frames wait for their answer: when the server is asked whether it is there
        # (_probed: it was; when that must have its answer), unless something is heard of it
        self._answer_by: Optional[float] = None
        self._answer_s = 0.0
        self._probed = False
        # names this client to the server at every connection: a new one ends the one before
        # (its periodic frames), which the server may still take for alive
        self._client_id = uuid.uuid4().hex
        self._ref = 0
        self._req = 0
        self._jobs: Dict[int, PeriodicJob] = {}
        self._jobs_lock: Optional[asyncio.Lock] = None    # one request about them at a time
        self._jobs_wake: Optional[asyncio.Event] = None   # try the refused ones again now
        self._had_jobs = False    # a periodic frame of this client was sent
        self._connection = 0      # counts the connections
        self._sessions: Set[Any] = set()
        self._own_seqs: Deque[int] = collections.deque(maxlen=4096)
        self._own_seq_set: Set[int] = set()
        self._epoch: Any = None   # the run of the bus last_seq counts in (its status' since)
        self._closing = False
        self._supervisor: Optional[asyncio.Task[None]] = None
        self._clock_lock: Optional[asyncio.Lock] = None

    # ------------------------------------------------------------------ life cycle
    async def open(self) -> CanClient:
        """Finds the bus, connects, subscribes; raises CanClientError subclasses (AuthError,
        NotFound, TlsError, ConnectError, ProtocolMismatch)."""
        self.loop = asyncio.get_running_loop()
        self._buffer.bind()
        self._clock_lock = asyncio.Lock()
        self._jobs_lock = asyncio.Lock()
        self._jobs_wake = asyncio.Event()
        info = await self.loop.run_in_executor(None, self.rest.bus, self.bus_ref)
        self.bus_info = info
        self.bus_id = str(info.get("id") or self.bus_ref)
        self.bus_name = str(info.get("name") or self.bus_id)
        await self._connect(first=True)
        self._supervisor = self.loop.create_task(self._supervise())
        return self

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._supervisor
        await self._teardown()
        self._finish("closed by this client")

    async def __aenter__(self) -> CanClient:
        return await self.open()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def _need_loop(self) -> asyncio.AbstractEventLoop:
        if self.loop is None:
            raise RuntimeError("CanClient.open() first")
        return self.loop

    @property
    def closed(self) -> bool:
        return self._buffer.closed

    @property
    def lost_client(self) -> int:
        """Frames this client dropped because nobody read them in time."""
        return self._buffer.dropped_total + self._buffer._dropped

    # ------------------------------------------------------------------ connecting
    async def _open_ws(self) -> Any:
        _ws_check()
        from websockets.asyncio.client import connect as ws_connect
        from websockets.exceptions import InvalidHandshake, InvalidStatus
        u = parse_url(self.url)
        warn_plain(u, self.token)
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        kwargs: dict[str, Any] = dict(
            subprotocols=[stream.SUBPROTOCOL], additional_headers=headers,
            user_agent_header=self.user_agent, open_timeout=self.open_timeout,
            max_size=stream.MAX_MESSAGE, compression=None, ping_interval=20, ping_timeout=20,
            close_timeout=5)
        pin_failure: dict[str, TlsError] = {}
        if u.secure:
            kwargs["ssl"] = self.tls.context()
            pin = self.tls.pin()
            if pin is not None:
                kwargs["create_connection"] = _pinned_connection(pin, pin_failure)
        if _ws_kwargs_supported("proxy"):
            kwargs["proxy"] = None   # straight to the server, as the REST calls go

        class _NoRedirects(ws_connect):
            def process_redirect(self, exc: Exception) -> Exception:
                return exc       # never follow one: the token would go along

        try:
            return await _NoRedirects(stream_url(self.url, self.bus_id), **kwargs)
        except InvalidStatus as e:
            body = getattr(e.response, "body", b"") or b""
            try:
                data = json.loads(body.decode("utf-8")) if body else None
            except (UnicodeDecodeError, ValueError):
                data = None
            raise api_error(e.response.status_code, data, body) from None
        except ssl.SSLCertVerificationError as e:
            raise TlsError(f"{u.host}: the server's certificate was not accepted "
                           f"({e.verify_message or e}); give the CA file (--ca-file) or the "
                           "certificate's fingerprint (--fingerprint)") from None
        except CanClientError:
            raise
        except (OSError, asyncio.TimeoutError, InvalidHandshake, EOFError, Exception) as e:
            if "error" in pin_failure:
                raise pin_failure["error"] from None
            raise ConnectError(f"{u.base}: {str(e) or type(e).__name__}") from None

    async def _connect(self, first: bool) -> None:
        loop = self._need_loop()
        from websockets.exceptions import ConnectionClosed
        ws = await self._open_ws()
        try:
            if ws.subprotocol != stream.SUBPROTOCOL:
                raise ProtocolMismatch(f"the server did not take the {stream.SUBPROTOCOL} "
                                       "protocol (is it ser2netweb 3.2 or later?)")
            try:
                message = await _wait_for(ws.recv(), self.open_timeout)
            except asyncio.TimeoutError:
                raise ConnectError("the server sent no hello") from None
            except ConnectionClosed as e:
                raise ConnectError(f"the server closed the stream at once: {_close_text(e)}"
                                   ) from None
            if isinstance(message, str) or stream.message_type(message) != stream.EVENT:
                raise ProtocolMismatch("the server's first message is not the hello event")
            hello = stream.decode_json(message, stream.EVENT)
            if hello.get("event") != "hello":
                raise ProtocolMismatch("the server's first message is not the hello event")
            if hello.get("protocol") != stream.PROTOCOL:
                raise ProtocolMismatch(f"the server speaks protocol {hello.get('protocol')}, "
                                       f"this client {stream.PROTOCOL}: update ser2netweb-can")
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), 2)
            raise
        self.hello = hello
        bus = hello.get("bus")
        self.snapshot = dict(bus) if isinstance(bus, dict) else {}
        self.bus_name = str(self.snapshot.get("name") or self.bus_name)
        session = hello.get("session")
        self.session = session.get("id") if isinstance(session, dict) else session
        if self.session is not None:
            self._sessions.add(self.session)
        server_time = hello.get("server_time")
        if isinstance(server_time, (int, str)) and str(server_time).isdigit() and (
                self.clock is None or not self.clock.samples):
            self.clock = ClockEstimate(int(server_time) - time.time_ns(), 0, 0, time.monotonic())
        # the connection's own state
        self._connection += 1
        self._ws = ws
        self._close_code, self._close_text = None, ""
        self._outq = asyncio.Queue()
        self._answer_by = None
        self._controls, self._pongs = {}, {}
        self._conn_done = asyncio.Event()
        self._conn_tasks = [loop.create_task(self._reader(ws)),
                            loop.create_task(self._writer(ws, self._outq))]
        try:
            ring = self.snapshot.get("ring")
            epoch = self.snapshot.get("since")
            mark = (self._first_after or 0) if first else self.last_seq
            after, reset = self._resume_point(first, ring if isinstance(ring, dict) else {},
                                              epoch)
            # (in the order a reader wants them: back, what is missing, then the frames
            # the server still had, which follow the subscription's reply)
            if not first:
                self.stats["reconnects"] += 1
                self._buffer.put([Event("reconnected", {"after_seq": after})])
            await self._subscribe(after, lambda reply: self._subscribed(
                reply, after, mark if reset or reply.get("reset") else None, epoch))
            if not first:
                await self._restore_jobs()
        except BaseException as e:
            await self._teardown()
            if not first:   # (the reader was told "reconnected": it is gone again)
                self._buffer.put([Event("disconnected", {
                    "reason": self._close_text or "the stream failed right after connecting"
                    + (f": {e}" if isinstance(e, CanClientError) else "")})])
            raise
        self._conn_tasks.append(loop.create_task(self._housekeeping()))

    def _report_gap(self, gap: dict[str, Any]) -> None:
        self.stats["gaps"] += 1
        # (the server counts every frame of the bus: with a filter, or frames of this
        # client's own that it does not get, how many of them it would have got is not known)
        if self.filters or not self.errors or not self.own and (
                self.stats["tx_sent"] or self._had_jobs):
            gap["filtered"] = True
        else:
            self.stats["missed"] += int(gap.get("missed") or 0)
        self._buffer.put([Event("gap", gap)])

    def _resume_point(self, first: bool, ring: dict[str, Any], epoch: Any
                      ) -> Tuple[Optional[int], bool]:
        """after_seq for the subscription, and whether the bus started anew since the
        last connection (`epoch`, the hello's bus.since, changed; or its numbers went
        back). A new run numbers its frames from 1 again: the numbers this client has
        mean nothing there, so it takes everything the new run still has."""
        last_seq = _int(ring.get("last_seq"))
        if first:
            if self._first_after is not None:
                if last_seq is not None and last_seq < self._first_after:
                    return 0, True    # (a number of an earlier run: all of this one's)
                # (the frames up to it are not wanted)
                self.last_seq = max(self.last_seq, self._first_after)
                return self._first_after, False
            if last_seq is not None:      # everything after the hello
                self.last_seq = max(self.last_seq, last_seq)
                return last_seq, False
            return None, False
        mark = self.last_seq
        if (epoch is not None and self._epoch is not None and epoch != self._epoch) or (
                last_seq is not None and last_seq < mark):
            return 0, True
        if not mark and last_seq is None:   # (a server that says nothing of its ring)
            return None, False
        return mark, False

    def _subscribed(self, reply: dict[str, Any], after: Optional[int],
                    reset_from: Optional[int], epoch: Any) -> None:
        """The subscription's reply came (the reader calls this before it reads the frames
        that follow the reply). After a new start of the bus: its numbers and sessions
        from now on. What the server no longer had: a gap event."""
        if reset_from is not None:
            self.last_seq = 0
            self._sessions = {self.session} if self.session is not None else set()
            self._own_seqs.clear()
            self._own_seq_set.clear()
        elif after is not None:   # (the frames up to it are not wanted, now or later)
            self.last_seq = max(self.last_seq, after)
        if epoch is not None:
            self._epoch = epoch
        missed = _int(reply.get("missed")) or 0
        if reset_from is not None:
            # (frames of the old run after reset_from are unknown: the connection broke
            # before it ended)
            self._report_gap({"after_seq": reset_from, "first_seq": reply.get("first_seq"),
                              "missed": missed, "reset": True})
        elif after is not None and missed > 0:
            self._report_gap({"after_seq": after, "first_seq": reply.get("first_seq"),
                              "missed": missed})

    def _resubscribed(self, reply: dict[str, Any], after: Optional[int]) -> None:
        """The reply to a subscribe() on a stream that goes on."""
        missed = _int(reply.get("missed")) or 0
        if after is None:
            return
        gap = {"after_seq": after, "first_seq": reply.get("first_seq"), "missed": missed}
        if reply.get("reset"):   # (after_seq is a number of an earlier run of the bus)
            self._report_gap({**gap, "reset": True})
            return
        self.last_seq = max(self.last_seq, after)
        if missed > 0:
            self._report_gap(gap)

    async def _supervise(self) -> None:
        """Waits for the connection to end, then connects again (or ends the client)."""
        while True:
            if self._conn_done is None:
                return
            await self._conn_done.wait()
            reason = self._close_text or "the connection ended"
            code = self._close_code
            await self._teardown()
            if self._closing:
                return
            if not self.reconnect or code in PERMANENT_CLOSE_CODES:
                self._finish(reason, AuthError(0, "access-changed", reason)
                             if code in PERMANENT_CLOSE_CODES else Disconnected(reason))
                return
            log.warning("bus %s: %s; connecting again", self.bus_name, reason)
            self._buffer.put([Event("disconnected", {"reason": reason})])
            delay = 0.5
            while True:
                await asyncio.sleep(delay)
                if self._closing:
                    return
                try:
                    await self._connect(first=False)
                    log.info("bus %s: connected again", self.bus_name)
                    break
                except (AuthError, Forbidden, NotFound, ProtocolMismatch, TlsError) as e:
                    # (a reverse proxy answers 404 too while the server behind it is away:
                    # only the API's own "not_found" says that the bus is gone)
                    if not isinstance(e, NotFound) or e.code == "not_found":
                        self._finish(str(e), e)
                        return
                    log.info("bus %s: connecting again failed: %s", self.bus_name, e)
                except (CanClientError, OSError) as e:
                    log.info("bus %s: connecting again failed: %s", self.bus_name, e)
                except Exception:   # (never a client that is neither connected nor closed)
                    log.exception("bus %s: connecting again failed", self.bus_name)
                delay = min(delay * 2, 10.0)

    async def _teardown(self) -> None:
        """Ends the connection and fails everything that waits for it."""
        ws, self._ws = self._ws, None
        tasks, self._conn_tasks = self._conn_tasks, []
        current = asyncio.current_task()
        for t in tasks:
            if t is not current:
                t.cancel()
        for t in tasks:
            if t is not current:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), 2)
        reason = self._close_text or "the connection ended"
        for _op, answer, _hook in self._controls.values():
            if not answer.done():
                answer.set_exception(Disconnected(reason))
        self._controls = {}
        for pong in self._pongs.values():
            if not pong.done():
                pong.set_exception(Disconnected(reason))
        self._pongs = {}
        pending, self._tx = self._tx, {}
        for ref, (fut, callback, _t) in pending.items():
            self._settle(ref, fut, callback, TxResult(ref, "disconnected", detail=reason))

    def _finish(self, reason: str, error: Optional[CanClientError] = None) -> None:
        if self._buffer.closed:
            return
        self.closed_reason = reason
        self.closed_error = error
        self._buffer.put([Event("closed", {"reason": reason})])
        self._buffer.close()

    # ------------------------------------------------------------------ the connection's tasks
    async def _reader(self, ws: Any) -> None:
        from websockets.exceptions import ConnectionClosed
        try:
            async for message in ws:
                self._heard()
                if isinstance(message, str):
                    continue
                try:
                    self._dispatch(message)
                except stream.ProtocolError as e:
                    self._close_text = f"the server sent a broken message ({e})"
                    log.warning("bus %s: %s", self.bus_name, self._close_text)
                    return
            self._note_close(ws)
        except ConnectionClosed as e:
            self._close_code = e.rcvd.code if e.rcvd is not None else None
            self._close_text = self._close_text or _close_text(e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # anything else ends this connection, not the client
            self._close_text = f"reading the stream failed: {e!r}"
            log.exception("bus %s: reading the stream failed", self.bus_name)
        finally:
            if self._conn_done is not None:
                self._conn_done.set()

    def _note_close(self, ws: Any) -> None:
        code = getattr(ws, "close_code", None)
        if code is not None:
            reason = getattr(ws, "close_reason", "") or ""
            self._close_code = code
            self._close_text = self._close_text or printable(
                f"the server closed the stream ({code}{': ' + reason if reason else ''})")

    async def _writer(self, ws: Any, queue: asyncio.Queue[Optional[bytes]]) -> None:
        from websockets.exceptions import ConnectionClosed
        try:
            while True:
                message = await queue.get()
                if message is None:
                    return
                await ws.send(message)
        except ConnectionClosed as e:
            self._close_text = self._close_text or _close_text(e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._close_text = f"writing to the stream failed: {e!r}"
        finally:
            if self._conn_done is not None:
                self._conn_done.set()

    async def _housekeeping(self) -> None:
        """The clock estimate (now and every clock_interval), the frames that never got an
        answer, the periodic frames that are over or wait to be taken."""
        next_clock: Optional[float] = 0.0
        if self.snapshot.get("state") == "starting":   # (it may run since the hello)
            await self._learn_settings()
        while True:
            now = time.monotonic()
            if next_clock is not None and now >= next_clock:
                try:
                    await self.sync_clock()
                except (CanClientError, asyncio.TimeoutError) as e:
                    log.debug("bus %s: clock estimate failed: %s", self.bus_name, e)
                next_clock = now + self.clock_interval if self.clock_interval > 0 else None
            if self._stalled():
                return
            now = time.monotonic()
            stale = [ref for ref, (_f, _c, until) in self._tx.items() if now > until]
            for ref in stale:
                fut, callback, _until = self._tx.pop(ref)
                self._settle(ref, fut, callback, TxResult(
                    ref, "timeout", detail="no answer in time"))
            for key in [key for key, job in self._jobs.items() if job.over()]:
                del self._jobs[key]
            if self._jobs_wake is None:
                return
            self._jobs_wake.clear()
            if any(job.waiting for job in self._jobs.values()):
                try:
                    await self._restore_jobs()
                except CanClientError as e:
                    log.debug("bus %s: periodic frames: %s", self.bus_name, e)
            waiting = any(job.waiting for job in self._jobs.values())
            with contextlib.suppress(asyncio.TimeoutError):
                await _wait_for(self._jobs_wake.wait(), RETRY_JOBS_S
                                if waiting or self._answer_by is None else STALL_LOOK_S)

    def _heard(self) -> None:
        """Something came from the server."""
        self._probed = False
        self._answer_by = time.monotonic() + self._answer_s if self._tx else None

    def _stalled(self) -> bool:
        """Whether the network holds back what this client sends (the server answers every
        frame within its max age). The connection is then cut at once, with what the kernel
        still has to send: when the network is back those frames would go onto the bus as if
        they were new."""
        ws, now = self._ws, time.monotonic()
        if not self._tx:
            self._answer_by = None
        if ws is None or self._answer_by is None or now < self._answer_by:
            return False
        if not self._probed:
            self._probed = True
            self._answer_by = now + STALL_MARGIN_S + (
                self.clock.rtt_ns / 1e9 if self.clock else 0.0)
            self._send_raw(stream.encode_ping(time.time_ns()))
            return False
        self._close_text = "the server did not answer in time: frames sent are held back"
        transport = getattr(ws, "transport", None)
        if transport is not None:
            sock = transport.get_extra_info("socket")
            with contextlib.suppress(Exception):   # (closing drops the unsent data)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(
                    "hh" if sys.platform == "win32" else "ii", 1, 0))
            transport.abort()
        if self._conn_done is not None:
            self._conn_done.set()
        return True

    def _send_raw(self, message: bytes) -> None:
        if self._outq is None or self._ws is None:
            raise Disconnected(self.closed_reason or "not connected")
        self._outq.put_nowait(message)

    # ------------------------------------------------------------------ what the server sends
    def _dispatch(self, message: bytes) -> None:
        kind = stream.message_type(message)
        if kind == stream.FRAMES:
            frames = [Frame.from_wire(w) for w in stream.decode_frames(message)]
            if frames:
                self.last_seq = max(self.last_seq, max(f.seq for f in frames))
                if not self.own:  # (the echoes of an earlier connection's frames, replayed)
                    frames = [f for f in frames if not self.is_own(f)]
                self.stats["frames"] += len(frames)
                self._buffer.put(frames)
        elif kind == stream.EVENT:
            self._on_event(stream.decode_json(message, stream.EVENT))
        elif kind == stream.PONG:
            client_time, server_time = stream.decode_pong(message)
            fut = self._pongs.pop(client_time, None)
            if fut is not None and not fut.done():
                fut.set_result(server_time)
        # (other types: a newer server's; ignored)

    def _on_event(self, d: dict[str, Any]) -> None:
        kind = str(d.get("event", ""))
        data = {k: v for k, v in d.items() if k != "event"}
        if kind == "reply":
            self._on_reply(d)
        elif kind == "tx":
            results = d.get("results")
            for r in results if isinstance(results, list) else [d]:
                if isinstance(r, dict):
                    self._on_tx(r)
        elif kind == "lost":
            n = _int(d.get("count")) or 0
            self.stats["lost_server"] += n
            self._buffer.put([Event("lost", {"count": n, "where": "server"})])
        elif kind in ("state", "settings", "lock"):
            if kind == "settings" and isinstance(data.get("settings"), dict):
                self.snapshot["settings"] = data["settings"]
            elif kind == "lock" and isinstance(data.get("locks"), list):
                self.snapshot["locks"] = data["locks"]
            elif kind == "state":
                self.snapshot.update(data)
            self._buffer.put([Event(kind, data)])
            if self._jobs_wake is not None and any(j.waiting for j in self._jobs.values()):
                self._jobs_wake.set()
            # (a `state` event has no settings: a bus whose adapter was not open yet when
            # this client connected has some now)
            if kind == "state" and data.get("state") == "running" and not _settings_of(
                    self.snapshot) and self.loop is not None:
                self._conn_tasks.append(self.loop.create_task(self._learn_settings()))
        elif kind == "closed":
            self._close_text = printable(
                f"the server closed the session ({d.get('reason') or 'no reason'})")
        elif kind and kind != "hello":
            self._buffer.put([Event(kind, data)])

    async def _learn_settings(self) -> None:
        """Asks for the bus's settings; a "settings" event when it has some."""
        try:
            snapshot = await self.status()
        except CanClientError as e:
            log.debug("bus %s: status: %s", self.bus_name, e)
            return
        if _settings_of(snapshot):
            self._buffer.put([Event("settings", {"settings": snapshot["settings"]})])

    def _on_reply(self, d: dict[str, Any]) -> None:
        req = d.get("req")
        entry = self._controls.pop(req, None) if isinstance(req, int) else None
        if entry is None and req is not None:
            # the answer to a request nobody waits for any more (it came too late): a
            # periodic frame it started would run on without this client knowing it
            if d.get("op") == "periodic_add" and d.get("ok") and _job_id(d) is not None:
                self._req += 1
                with contextlib.suppress(Disconnected):
                    self._send_raw(stream.encode_control("periodic_remove", req=self._req,
                                                         job=_job_id(d)))
            return
        if entry is None:  # a server that does not echo "req": the oldest of that op
            for key, (op, _f, _h) in self._controls.items():
                if op == d.get("op"):
                    entry = self._controls.pop(key)
                    break
        if entry is not None and not entry[1].done():
            if entry[2] is not None and d.get("ok", False):
                entry[2](d)    # (before what follows the reply is read)
            entry[1].set_result(d)

    def _on_tx(self, r: dict[str, Any]) -> None:
        ref = _int(r.get("ref"))
        if ref is None:
            return
        result = TxResult(ref, str(r.get("result") or "failed"), _int(r.get("seq")) or 0,
                          _int(r.get("ts")) or 0, _int(r.get("hw")) or 0,
                          str(r.get("detail") or r.get("error") or ""))
        if result.ok and result.seq:
            if len(self._own_seqs) == self._own_seqs.maxlen:
                self._own_seq_set.discard(self._own_seqs[0])
            self._own_seqs.append(result.seq)
            self._own_seq_set.add(result.seq)
        entry = self._tx.pop(ref, None)
        if entry is not None:
            self._settle(ref, entry[0], entry[1], result)

    def _settle(self, ref: int, fut: asyncio.Future[TxResult],
                callback: Optional[Callable[[TxResult], None]], result: TxResult) -> None:
        self.stats["tx_sent" if result.ok else "tx_failed"] += 1
        if not fut.done():
            fut.set_result(result)
        if callback is not None:
            try:
                callback(result)
            except Exception:
                log.exception("bus %s: the result callback failed", self.bus_name)

    # ------------------------------------------------------------------ reading
    async def recv(self, timeout: Optional[float] = None) -> Optional[Item]:
        """The next frame or event; None after `timeout` seconds or when the client is
        closed (then an Event("closed") came before)."""
        return await self._buffer.get(timeout)

    async def stream(self) -> AsyncIterator[Item]:
        """Frames and events until the client is closed."""
        while True:
            item = await self._buffer.get()
            if item is None:
                return
            yield item

    async def frames(self) -> AsyncIterator[Frame]:
        """Frames only (events are left out; a client that must notice loss reads stream())."""
        async for item in self.stream():
            if isinstance(item, Frame):
                yield item

    def is_own(self, frame: Frame) -> bool:
        """Whether a frame is the echo of a frame this client sent."""
        if not frame.echo:
            return False
        if frame.origin in self._sessions:
            return True
        return frame.seq in self._own_seq_set

    def to_local_ns(self, server_ns: int) -> int:
        """A server time stamp on this computer's clock (by the current clock estimate)."""
        return server_ns - (self.clock.offset_ns if self.clock else 0)

    # ------------------------------------------------------------------ sending
    def submit(self, frames: Iterable[Outgoing],
               callback: Optional[Callable[[TxResult], None]] = None
               ) -> List[asyncio.Future[TxResult]]:
        """Hands frames to the server without waiting; each future (and the callback, on
        this loop) gets the frame's TxResult. Call it on the client's event loop."""
        return [fut for _ref, fut in self._submit(frames, callback)]

    def tx_option(self, key: str, default: int) -> int:
        """A number of the bus's transmit settings (max_age_ms, session_queue)."""
        tx = self.bus_info.get("tx")
        value = tx.get(key) if isinstance(tx, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 \
            else default

    def _submit(self, frames: Iterable[Outgoing], callback: Optional[Callable[[TxResult], None]],
                wait: float = 0.0) -> List[Tuple[int, asyncio.Future[TxResult]]]:
        """wait: the caller itself waits this long for the results."""
        loop = self._need_loop()
        bus_age = self.tx_option("max_age_ms", 0)
        checked = [f.checked() for f in frames]
        out: List[Tuple[int, asyncio.Future[TxResult]]] = []
        requests = []
        now = time.monotonic()
        stalled = self._stalled()
        for f in checked:
            ref = self._next_ref()
            fut: asyncio.Future[TxResult] = loop.create_future()
            out.append((ref, fut))
            if self._ws is None:
                self._settle(ref, fut, callback, TxResult(
                    ref, "disconnected", detail=self.closed_reason or "not connected"))
                continue
            if stalled:
                self._settle(ref, fut, callback, TxResult(ref, "expired", detail=self._close_text))
                continue
            if len(self._tx) >= MAX_PENDING_TX:
                self._settle(ref, fut, callback, TxResult(
                    ref, "queue-full", detail=f"{MAX_PENDING_TX} frames of this client wait "
                    "for their answer"))
                continue
            age = (f.max_age_ms or bus_age) / 1000.0
            self._tx[ref] = (fut, callback, now + max(STALE_TX_S, age + STALE_MARGIN_S,
                                                      wait + STALE_MARGIN_S))
            self._answer_s = (age or STALE_MARGIN_S) + STALL_MARGIN_S
            if self._answer_by is None:
                self._answer_by, self._probed = now + self._answer_s, False
            requests.append(stream.WireRequest(ref, f.can_id, f.flags, f.length, f.gap_us,
                                               f.max_age_ms, f.data))
        for i in range(0, len(requests), stream.MAX_BATCH):
            self._send_raw(stream.encode_send(requests[i:i + stream.MAX_BATCH]))
        return out

    def _next_ref(self) -> int:
        while True:
            self._ref = self._ref % 0xFFFFFFFF + 1
            if self._ref not in self._tx:
                return self._ref

    async def send(self, frames: Iterable[Outgoing], timeout: float = 5.0) -> List[TxResult]:
        """Sends frames and waits for their results (in the same order); a frame without an
        answer after `timeout` seconds gets the result "timeout"."""
        pending = self._submit(frames, None, timeout)
        futs = [fut for _ref, fut in pending]
        if futs:
            await asyncio.wait(futs, timeout=timeout)
        results = []
        for ref, fut in pending:
            if fut.done():
                results.append(fut.result())
            else:
                self._tx.pop(ref, None)
                results.append(TxResult(ref, "timeout", detail=f"no answer within {timeout:g} s"))
                self.stats["tx_failed"] += 1
        return results

    # ------------------------------------------------------------------ requests
    async def _control(self, op: str, timeout: Optional[float] = None,
                       hook: Optional[Callable[[dict[str, Any]], None]] = None, **data: Any
                       ) -> dict[str, Any]:
        """A CONTROL request and its reply; `hook` gets a reply with ok true as soon as it
        is read, before the messages after it."""
        loop = self._need_loop()
        self._req += 1
        req = self._req
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._send_raw(stream.encode_control(op, req=req, **data))
        self._controls[req] = (op, fut, hook)
        try:
            reply = await self._answer(fut, timeout or self.request_timeout)
        except asyncio.TimeoutError:
            raise CanClientError(f"{op}: no answer within "
                                 f"{timeout or self.request_timeout:g} s") from None
        finally:
            self._controls.pop(req, None)
        if not reply.get("ok", False):
            raise RequestRefused(op, str(reply.get("error") or "refused"),
                                 str(reply.get("detail") or ""))
        return reply

    async def _answer(self, fut: asyncio.Future[T], timeout: float) -> T:
        """The future's result, Disconnected as soon as the connection ends first,
        asyncio.TimeoutError after `timeout` seconds."""
        ended = self._conn_done
        if ended is None:
            return await _wait_for(fut, timeout)
        waiter: asyncio.Future[Any] = asyncio.ensure_future(ended.wait())
        both: Set[asyncio.Future[Any]] = {fut, waiter}
        try:
            await asyncio.wait(both, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if fut.done():
            return fut.result()
        fut.cancel()
        if ended.is_set():
            raise Disconnected(self._close_text or "the connection ended")
        raise asyncio.TimeoutError

    async def _subscribe(self, after_seq: Optional[int],
                         hook: Optional[Callable[[dict[str, Any]], None]] = None,
                         want: Optional[Tuple[Tuple[Filter, ...], bool, bool]] = None
                         ) -> dict[str, Any]:
        filters, errors, own = want or (self.filters, self.errors, self.own)
        return await self._control("subscribe", hook=hook, filters=[list(f) for f in filters],
                                   errors=errors, own=own, after_seq=after_seq,
                                   client=self._client_id)

    async def subscribe(self, filters: Optional[Iterable[Filter]] = None,
                        errors: Optional[bool] = None, own: Optional[bool] = None,
                        after_seq: Optional[int] = None) -> dict[str, Any]:
        """Changes what the server sends (kept for later reconnects; what it refuses, more
        than 64 filters for one, changes nothing). after_seq: the frames after it that the
        server still has and has not passed over on this connection yet come first. The
        frames it already went through, sent or filtered out, do not come again: a new
        client with after_seq gets those."""
        want = (self.filters if filters is None else tuple((int(i), int(m)) for i, m in filters),
                self.errors if errors is None else errors, self.own if own is None else own)

        def taken(reply: dict[str, Any]) -> None:   # (before the frames after the reply)
            self.filters, self.errors, self.own = want
            self._resubscribed(reply, after_seq)

        return await self._subscribe(after_seq, taken, want)

    async def status(self) -> dict[str, Any]:
        """The bus's status now (also in .snapshot from then on)."""
        def taken(reply: dict[str, Any]) -> None:   # (before the events after the reply)
            bus = reply.get("bus")
            if isinstance(bus, dict):
                self.snapshot = dict(bus)

        await self._control("status", hook=taken)
        return self.snapshot

    async def periodic_add(self, frame: Outgoing, period: float, count: int = 0) -> PeriodicJob:
        """The server sends `frame` every `period` seconds, `count` times (0: until removed or
        until this client goes). The job is added again after a reconnect; while the server
        does not take it then (the bus is starting, somebody holds the lock, ...) it is
        tried again, and "periodic" events say so."""
        if period <= 0:
            raise ValueError("the period must be above 0")
        job = PeriodicJob(frame.checked(), float(period), int(count))
        async with self._need_jobs_lock():
            await self._add_job(job, job.count)
            self._jobs[id(job)] = job
        return job

    def _need_jobs_lock(self) -> asyncio.Lock:
        if self._jobs_lock is None:
            raise RuntimeError("CanClient.open() first")
        return self._jobs_lock

    def _runs(self, job: PeriodicJob) -> bool:
        """Whether the server has the job (its id is one of this connection)."""
        return (job.server_id is not None and job.connection == self._connection
                and self._ws is not None)

    async def _add_job(self, job: PeriodicJob, count: int) -> None:
        connection = self._connection
        reply = await self._control("periodic_add", frame=job.frame.to_json(),
                                    period_ms=job.period * 1000.0, count=count)
        job.server_id, job.connection = _job_id(reply), connection
        self._had_jobs = True

    async def periodic_update(self, job: PeriodicJob, frame: Outgoing) -> None:
        """Another frame (new data, usually) for a periodic job from its next beat on; its
        timing and its count go on as they were. A counted job that has run out takes it
        for nothing."""
        checked = frame.checked()
        async with self._need_jobs_lock():   # (not while it is being added again)
            if job.dropped:
                raise RequestRefused("periodic_update", "not_found", job.dropped)
            if self._runs(job):
                try:
                    await self._control("periodic_update", job=job.server_id,
                                        frame=checked.to_json())
                except Disconnected:
                    pass      # (it is added again with the new data after the reconnect)
                except RequestRefused as e:
                    if e.code != "not_found" or not job.count:
                        raise
            job.frame = checked

    async def periodic_remove(self, job: PeriodicJob) -> None:
        self._jobs.pop(id(job), None)
        async with self._need_jobs_lock():   # (one that is being added again: then its id)
            runs, server_id = self._runs(job), job.server_id
            job.server_id = None
            if runs:
                try:
                    await self._control("periodic_remove", job=server_id)
                except Disconnected:
                    pass      # (it ended with the connection)
                except RequestRefused as e:
                    if e.code != "not_found" or not job.count:
                        raise

    async def _restore_jobs(self) -> None:
        """Adds the periodic frames the server does not have (after a reconnect, or refused
        before). One refused for now stays and is tried again; one refused for good goes."""
        for key, job in list(self._jobs.items()):
            async with self._need_jobs_lock():
                if key not in self._jobs or self._runs(job):   # (removed in between)
                    continue
                count = job.remaining()
                if job.count and not count:
                    del self._jobs[key]
                    continue
                was = job.waiting
                try:
                    await self._add_job(job, count)
                except RequestRefused as e:
                    lasting = e.code in LASTING_REFUSALS
                    if lasting:
                        self._jobs.pop(key, None)
                        job.waiting, job.dropped = "", str(e)
                    else:
                        job.waiting = e.code
                    if lasting or not was:
                        log.warning("bus %s: periodic frame 0x%X %s: %s", self.bus_name,
                                    job.frame.can_id, "not restored" if lasting
                                    else "waits to be restored", e)
                        self._job_event(job, "dropped" if lasting else "waiting", e.code)
                    continue
                job.waiting = ""
                if was:
                    log.warning("bus %s: periodic frame 0x%X is sent again", self.bus_name,
                                job.frame.can_id)
                    self._job_event(job, "running")

    def _job_event(self, job: PeriodicJob, state: str, error: str = "") -> None:
        self._buffer.put([Event("periodic", {"can_id": job.frame.can_id, "state": state,
                                             "error": error})])

    async def lock(self, minutes: float, note: str = "",
                   kinds: Sequence[str] = LOCK_KINDS) -> dict[str, Any]:
        """Takes the transmit and/or settings lock of the bus for this user."""
        return await self._control("lock", kinds=list(kinds), minutes=minutes, note=note)

    async def unlock(self, kinds: Optional[Sequence[str]] = None) -> dict[str, Any]:
        if kinds:
            return await self._control("unlock", kinds=list(kinds))
        return await self._control("unlock")

    async def settings(self, **changes: Any) -> dict[str, Any]:
        """Changes the bus's bit timing or modes (bitrate=, fd=, data_bitrate=,
        listen_only=, the modes for driver tests fd_non_iso=, cc_len8_dlc=, loopback=,
        presume_ack=, triple_sampling=, and tdc_mode= with tdcv=, tdco=, tdcf=); the rest
        stays as the server has it (merged_settings: CAN FD off also takes non-ISO and TDC
        back to not asked for)."""
        unknown = sorted(set(changes) - SETTINGS_KEYS)
        if unknown:
            raise ValueError(f"not bus settings: {', '.join(unknown)}")
        if changes.get("tdc_mode", "") not in TDC_MODES:
            raise ValueError(f"tdc_mode is one of {', '.join(repr(m) for m in TDC_MODES)}")
        base = _settings_of(self.snapshot, "wanted") or _settings_of(self.snapshot)
        merged = merged_settings(base, changes)
        reply = await self._control("settings", settings=merged)
        if isinstance(reply.get("settings"), dict):
            self.snapshot["settings"] = reply["settings"]
        return reply

    async def flush(self) -> dict[str, Any]:
        """Drops what waits to be sent in the server's adapter (operator)."""
        return await self._control("flush")

    async def busrestart(self) -> dict[str, Any]:
        """Takes the adapter out of bus-off now (operator)."""
        return await self._control("busrestart")

    async def sync_clock(self, samples: Optional[int] = None) -> ClockEstimate:
        """Measures the server's clock with PING/PONG (median of `samples` round trips)."""
        loop = self._need_loop()
        if self._clock_lock is None:
            raise RuntimeError("open() first")
        async with self._clock_lock:
            n = max(1, samples or self.clock_samples)
            offsets, rtts = [], []
            for _ in range(n):
                t_wall = time.time_ns()
                while t_wall in self._pongs:
                    t_wall += 1
                t0 = time.perf_counter_ns()
                fut: asyncio.Future[int] = loop.create_future()
                self._pongs[t_wall] = fut
                try:
                    self._send_raw(stream.encode_ping(t_wall))
                    server_time = await self._answer(fut, self.request_timeout)
                finally:
                    self._pongs.pop(t_wall, None)
                rtt = time.perf_counter_ns() - t0
                offsets.append(server_time - (t_wall + rtt // 2))
                rtts.append(rtt)
            self.clock = ClockEstimate(int(statistics.median(offsets)),
                                       int(statistics.median(rtts)), n, time.monotonic())
            return self.clock


def _pinned_connection(pin: bytes, failure: dict[str, TlsError]) -> Any:
    """websockets' ClientConnection that checks the certificate pin as soon as TLS is up,
    before the upgrade request (with the token) is written."""

    from websockets.asyncio.client import ClientConnection

    class PinnedConnection(ClientConnection):
        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            ssl_object = transport.get_extra_info("ssl_object")
            try:
                check_peer(ssl_object.getpeercert(binary_form=True) if ssl_object else None, pin)
            except TlsError as e:
                failure["error"] = e
                transport.abort()

    return PinnedConnection


def _close_text(e: Exception) -> str:
    rcvd = getattr(e, "rcvd", None)
    if rcvd is not None:
        reason = printable(f": {rcvd.reason}") if rcvd.reason else ""
        return f"the server closed the stream ({rcvd.code}{reason})"
    return "the connection broke"


def _job_id(reply: dict[str, Any]) -> Any:
    """The job's id in the reply to periodic_add."""
    for key in ("job", "job_id", "id"):
        if reply.get(key) is not None:
            return reply[key]
    return None


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


async def connect(url: str, bus: str, token: Optional[str] = None, **options: Any) -> CanClient:
    """An open CanClient (see its parameters)."""
    return await CanClient(url, bus, token, **options).open()


# ---------------------------------------------------------------------- threads
# the clients to close when the interpreter ends: after that their threads no longer run, and
# a close() (python-can's bus calls it as it is deleted) would wait for them in vain
_open_clients: weakref.WeakSet[SyncCanClient] = weakref.WeakSet()


@atexit.register
def _close_open_clients() -> None:
    for client in list(_open_clients):
        with contextlib.suppress(Exception):
            client.close()


class SyncCanClient:
    """CanClient for code without asyncio: its event loop runs in a thread of its own and
    every method may be called from any thread. Opens on construction."""

    def __init__(self, url: str, bus: str, token: Optional[str] = None, **options: Any) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="ser2netweb-can", daemon=True)
        self._closed = False
        self._thread.start()
        try:
            self.client = CanClient(url, bus, token, **options)
            timeout = float(options.get("open_timeout", 10.0)) + float(
                options.get("request_timeout", 10.0)) + 5
            self._call(self.client.open(), timeout)
        except BaseException:
            self._stop_loop()
            raise
        _open_clients.add(self)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            with contextlib.suppress(Exception):
                for task in asyncio.all_tasks(self._loop):
                    task.cancel()
                self._loop.run_until_complete(asyncio.sleep(0))
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
                self._loop.run_until_complete(self._loop.shutdown_default_executor())

    def _call(self, coro: Coroutine[Any, Any, T], timeout: Optional[float] = None) -> T:
        if threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("a SyncCanClient method was called on its own event loop")
        if self._closed and self._loop.is_closed() or sys.is_finalizing():
            coro.close()
            raise Disconnected("the client is closed")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout)
        except BaseException:
            fut.cancel()
            raise

    def _stop_loop(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        if not self._thread.is_alive():
            self._loop.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _open_clients.discard(self)
        if sys.is_finalizing():   # (its thread no longer runs)
            return
        try:
            self._call(self.client.close(), 15)
        finally:
            self._stop_loop()

    def __enter__(self) -> SyncCanClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # reading
    def recv(self, timeout: Optional[float] = None) -> Optional[Item]:
        """The next frame or event, None after `timeout` seconds (or once closed)."""
        return self.client._buffer.get_sync(timeout)

    def recv_frame(self, timeout: Optional[float] = None) -> Optional[Frame]:
        """The next frame (events skipped), None after `timeout` seconds."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if deadline is None else max(deadline - time.monotonic(), 0.0)
            item = self.client._buffer.get_sync(left)
            if item is None or isinstance(item, Frame):
                return item
            if deadline is not None and time.monotonic() >= deadline:
                return None

    # sending
    def send(self, frames: Iterable[Outgoing], timeout: float = 5.0) -> List[TxResult]:
        return self._call(self.client.send(list(frames), timeout), timeout + 10)

    def submit(self, frames: Iterable[Outgoing],
               callback: Optional[Callable[[TxResult], None]] = None) -> None:
        """Hands frames over without waiting; `callback` gets each result on the client's
        thread (it must return fast). ValueError for a frame that cannot be sent."""
        checked = [f.checked() for f in frames]

        def go() -> None:
            try:
                self.client._submit(checked, callback)
            except CanClientError as e:
                if callback is not None:
                    for _f in checked:
                        callback(TxResult(0, "disconnected", detail=str(e)))

        self._loop.call_soon_threadsafe(go)

    # requests
    def subscribe(self, filters: Optional[Iterable[Filter]] = None,
                  errors: Optional[bool] = None, own: Optional[bool] = None,
                  after_seq: Optional[int] = None) -> dict[str, Any]:
        return self._call(self.client.subscribe(
            None if filters is None else list(filters), errors, own, after_seq), 30)

    def status(self) -> dict[str, Any]:
        return self._call(self.client.status(), 30)

    def periodic_add(self, frame: Outgoing, period: float, count: int = 0) -> PeriodicJob:
        return self._call(self.client.periodic_add(frame, period, count), 30)

    def periodic_update(self, job: PeriodicJob, frame: Outgoing) -> None:
        self._call(self.client.periodic_update(job, frame), 30)

    def periodic_remove(self, job: PeriodicJob) -> None:
        self._call(self.client.periodic_remove(job), 30)

    def lock(self, minutes: float, note: str = "", kinds: Sequence[str] = LOCK_KINDS
             ) -> dict[str, Any]:
        return self._call(self.client.lock(minutes, note, kinds), 30)

    def unlock(self, kinds: Optional[Sequence[str]] = None) -> dict[str, Any]:
        return self._call(self.client.unlock(kinds), 30)

    def settings(self, **changes: Any) -> dict[str, Any]:
        return self._call(self.client.settings(**changes), 30)

    def flush(self) -> dict[str, Any]:
        return self._call(self.client.flush(), 30)

    def busrestart(self) -> dict[str, Any]:
        return self._call(self.client.busrestart(), 30)

    def sync_clock(self, samples: Optional[int] = None) -> ClockEstimate:
        return self._call(self.client.sync_clock(samples), 60)

    # state
    @property
    def snapshot(self) -> dict[str, Any]:
        return self.client.snapshot

    @property
    def bus_id(self) -> str:
        return self.client.bus_id

    @property
    def bus_name(self) -> str:
        return self.client.bus_name

    @property
    def clock(self) -> Optional[ClockEstimate]:
        return self.client.clock

    @property
    def stats(self) -> Dict[str, int]:
        return self.client.stats

    @property
    def connected(self) -> bool:
        return self.client.connected

    @property
    def closed(self) -> bool:
        return self.client.closed

    def is_own(self, frame: Frame) -> bool:
        return self.client.is_own(frame)

    def to_local_ns(self, server_ns: int) -> int:
        return self.client.to_local_ns(server_ns)


__all__ = ["CanClient", "SyncCanClient", "ClockEstimate", "PeriodicJob", "connect",
           "MATCH_NOTHING", "LOCK_KINDS", "SETTINGS_KEYS", "TDC_MODES", "merged_settings",
           "ApiError"]
