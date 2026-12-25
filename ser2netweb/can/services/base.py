"""What the network services of a CAN bus share: the listener and its retries, who may
connect (allowed_client_ips, max_clients: the rules of engine/access.AccessPolicy), the
hub session of each client, the counters of the bus status, and a TCP client that reads
commands and writes frames.

A client is a session of the bus's hub (CanHub.open_session): kind = the service's name,
user = the client's IP address, peer = ip:port, role viewer, or operator with may_tx when
the service's `tx` is on. The hub's transmit path (its policy, the allow-list of
identifiers, the locks, the rate limit) decides about every frame a client sends; the
service answers a refusal in its protocol's way. Frames reach a client through a LoopSink:
a client that reads too slowly loses the oldest frames, which are counted (`lost`).

Counters (the bus status, ServiceSet.snapshot): frames_in = frames from the network the
hub took to send, frames_out = frames sent to the network, errors = bad input, refused
or failed transmissions, refused = connections (or datagrams) turned away."""
from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from ...config import host_port
from ...engine import bindhint
from ...engine.access import AccessPolicy, connection_order
from ...engine.netguard import (BindError, LogEvery, RefusalLog, client_label, peer_address,
                                start_server)
from ...engine.sockopts import enable_keepalive
from ..config import CanService
from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, Frame
from ..hub import LoopSink

if TYPE_CHECKING:
    from . import ServiceSet

RETRY_S = 5.0               # a listener that could not take its port tries again this often
NOTHING = ((CAN_ERR_FLAG, CAN_ERR_FLAG),)   # a hub filter no data frame passes
WRITE_LIMIT = 1 << 20       # replies a client does not read: past this it is dropped
CLOSE_S = 1.0               # how long a closing connection may take to send what it has
SINK_FRAMES = 20000         # frames held for a client that reads slowly (then: lost)
PENDING_MAX = 20000         # transmissions a client waits results for (bounded bookkeeping)
KEEPALIVE = (60, 10, 6)     # TCP keepalive: idle s, interval s, probes (a dead client: ~2 min)


def exact_filter(can_id: int) -> tuple[int, int]:
    """The hub filter (id, mask) of one identifier's data frames (not its remote ones)."""
    if can_id & CAN_EFF_FLAG:
        return can_id, CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_EFF_MASK
    return can_id, CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_SFF_MASK


def ts_text(ts: int) -> str:
    """ns since the epoch as socketcand writes a time: seconds.microseconds."""
    return f"{ts // 1_000_000_000}.{ts // 1000 % 1_000_000:06d}"


@dataclass
class _Policy:
    """A service's client rules in the shape engine/access.AccessPolicy reads."""
    allowed_client_ips: list[str]
    max_connections: int
    priority_client_ips: list[str] = field(default_factory=list)
    writer_client_ips: list[str] = field(default_factory=list)
    kick_old_user: bool = False
    mode: str = "server"
    protocol: str = "raw"


class Service:
    """One network service of a bus (socketcand, slcan, cannelloni, pcap)."""

    name: ClassVar[str] = ""
    # the settings a running service can't take: a change to one starts it afresh
    restart_keys: ClassVar[tuple[str, ...]] = ("bind_ip", "port")
    retry_s: ClassVar[float] = RETRY_S

    def __init__(self, owner: ServiceSet, cfg: CanService) -> None:
        self.owner = owner
        self.cfg = cfg
        self.state = "stopped"      # stopped | listening | error
        self.error = ""
        self.hint = ""
        self.where = ""             # where it listens, for the log and the status
        self.clients: list[Any] = []
        self.connections = 0        # clients admitted so far
        self.frames_in = 0
        self.frames_out = 0
        self.errors = 0
        self.refused = 0
        self.lost = 0
        self.since = 0.0
        self._policy = AccessPolicy(self._policy_of(cfg))  # type: ignore[arg-type]
        self.log_refusal = RefusalLog(self.info)
        self.log_often = LogEvery(self.info)
        self._retry: Optional[asyncio.Task[None]] = None

    # ------------------------------------------------------------------ the owner's calls
    @property
    def hub(self) -> Any:
        return self.owner.hub

    def max_clients(self) -> int:
        return max(1, int(self.cfg.max_clients or 1))

    def _policy_of(self, cfg: CanService) -> _Policy:
        ips = cfg.allowed_client_ips if isinstance(cfg.allowed_client_ips, list) else []
        return _Policy([str(x) for x in ips], self.max_clients())

    async def start(self) -> None:
        """Takes the address and port; when that fails, says why and tries again every
        retry_s seconds."""
        self.since = time.time()
        try:
            await self.open()
        except BindError as e:
            self._bind_failed(e)
            self._retry = asyncio.get_running_loop().create_task(
                self._retry_loop(), name=f"can-{self.name}-retry")
            return
        except Exception as e:  # (a hand-edited port or address no listener can have)
            self.state, self.error = "error", str(e) or type(e).__name__
            self.warning(f"can't listen on {host_port(self.cfg.bind_ip, self.cfg.port)}: "
                         f"{self.error}")
            await self.close()
            return
        self._listening()

    async def stop(self) -> None:
        task, self._retry = self._retry, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.drop_clients("the service stopped")
        await self.close()
        if self.state != "stopped":
            self.info("stopped")
        self.state = "stopped"

    def update(self, cfg: CanService) -> bool:
        """Takes a changed setting live (allowed clients, tx, max_clients); False when the
        service must start afresh (restart_keys)."""
        if any(getattr(cfg, k) != getattr(self.cfg, k) for k in self.restart_keys):
            return False
        self.cfg = cfg
        self._policy = AccessPolicy(self._policy_of(cfg))  # type: ignore[arg-type]
        for c in list(self.clients):
            if not self._policy.allowed(c.ip):
                self.info(f"client {c.peer} is no longer in the allowed list")
                c.close("no longer in the allowed list")
            else:
                c.set_tx(self.may_tx())
        self.updated()
        return True

    def may_tx(self) -> bool:
        return self.cfg.tx is True

    def role(self) -> str:
        return "operator" if self.may_tx() else "viewer"

    async def drop_clients(self, reason: str) -> None:
        clients = list(self.clients)
        for c in clients:
            c.close(reason)
        if clients:
            await asyncio.wait([asyncio.ensure_future(c.finished(CLOSE_S + 0.5))
                                for c in clients])

    def attached(self) -> None:
        """The bus's hub is there (again)."""

    def detached(self) -> None:
        """The bus's hub is going away (the bus stops or starts afresh): its sessions end."""
        for c in list(self.clients):
            c.close("the CAN bus stopped")

    def updated(self) -> None:
        """After a live change (update)."""

    def snapshot(self) -> dict[str, Any]:
        return {"enabled": True, "state": self.state, "error": self.error, "hint": self.hint,
                "listen": self.where, "tx": self.may_tx(), "max_clients": self.max_clients(),
                "allowed_client_ips": list(self._policy.net.allowed_client_ips),
                "since": self.since, "connections": self.connections,
                "clients": [c.describe() for c in self.clients],
                "frames_in": self.frames_in, "frames_out": self.frames_out,
                "errors": self.errors, "refused": self.refused, "lost": self.lost}

    # ------------------------------------------------------------------ for the services
    async def open(self) -> None:
        """Takes the address and port (raises BindError)."""
        raise NotImplementedError

    async def close(self) -> None:
        """Gives the address and port back."""

    def info(self, msg: str) -> None:
        self.owner.log.info("%s: %s", self.name, msg)

    def warning(self, msg: str) -> None:
        self.owner.log.warning("%s: %s", self.name, msg)

    def admit(self, ip: str, label: str) -> bool:
        """Whether a new client may connect (its refusal is logged, at most once a minute
        per reason)."""
        if self.hub is None:
            self.refused += 1
            self.log_refusal(f"rejected {label}: the CAN bus is not running")
            return False
        verdict = self._policy.admit(ip, label, self.clients, self.log_refusal, kick=False)
        if not verdict.admitted:
            self.refused += 1
        return verdict.admitted

    def allowed(self, ip: str) -> bool:
        return self._policy.allowed(ip)

    def bind_hosts(self) -> list[str]:
        return [self.cfg.bind_ip]

    # ------------------------------------------------------------------ inside
    def _listening(self) -> None:
        self.state = "listening"
        self.error = self.hint = ""
        self.info(f"listening on {self.where}")

    def _bind_failed(self, e: BindError, again: bool = False) -> None:
        name = bindhint.hint(e, int(self.cfg.port or 0))
        text = str(e) or type(e).__name__
        changed = text != self.error
        self.state, self.error, self.hint = "error", text, name
        if changed or not again:
            extra = bindhint.explain(name)
            self.warning(f"can't listen on {host_port(self.cfg.bind_ip, self.cfg.port)}: {text}"
                         + (f" ({extra})" if extra else "")
                         + f"; trying again every {self.retry_s:g} s")

    async def _retry_loop(self) -> None:
        while True:
            await asyncio.sleep(self.retry_s)
            try:
                await self.open()
            except BindError as e:
                self._bind_failed(e, again=True)
                continue
            self._listening()
            self._retry = None
            return


class TcpService(Service):
    """A service that listens on TCP: one TcpClient per connection."""

    client_class: ClassVar[type[TcpClient]]

    def __init__(self, owner: ServiceSet, cfg: CanService) -> None:
        super().__init__(owner, cfg)
        self.listener: Any = None
        self.port = int(cfg.port or 0)

    async def open(self) -> None:
        self.listener = await start_server(self._connected, self.bind_hosts(),
                                           int(self.cfg.port), log=self.info)
        socks = self.listener.sockets or []
        port = socks[0].getsockname()[1] if socks else self.cfg.port
        self.port = port
        self.where = host_port(self.cfg.bind_ip, port)

    async def close(self) -> None:
        listener, self.listener = self.listener, None
        if listener is None:
            return
        listener.close()
        with contextlib.suppress(asyncio.TimeoutError, OSError):
            await asyncio.wait_for(listener.wait_closed(), CLOSE_S)

    async def _connected(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        ip, port = peer_address(writer)
        label = client_label(ip, port)
        if self.listener is None or not self.admit(ip, label):
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), CLOSE_S)
            return
        client = self.client_class(self, reader, writer, ip, port)
        self.clients.append(client)
        self.connections += 1
        self.info(f"client {label} connected")
        try:
            await client.run()
        except Exception:
            self.owner.log.exception("%s: client %s failed", self.name, label)
        finally:
            with contextlib.suppress(ValueError):
                self.clients.remove(client)
            self.info(f"client {label} disconnected: {client.reason or 'closed'}")


class Endpoint:
    """The far end of a service (a TCP client, cannelloni's UDP peer) as a session of the
    hub: what it sends goes through submit(), what it gets comes through `sink`."""

    def __init__(self, service: Service, ip: str, port: int) -> None:
        self.service = service
        self.ip = ip
        self.peer = client_label(ip, port)
        self.since = time.time()
        self.session: Any = None
        self.sink = LoopSink(asyncio.get_running_loop(), maxlen=SINK_FRAMES)
        self.frames_in = 0
        self.frames_out = 0
        self.errors = 0
        self._pending: set[int] = set()       # refs of transmissions queued in the hub
        self.last_ref = 0                     # the ref of the last frame handed over

    def open_session(self, hub: Any, want_errors: bool,
                     filters: tuple[tuple[int, int], ...] = ()) -> None:
        self.session = hub.open_session(self.service.name, self.ip, self.service.role(),
                                        self.peer, self.service.may_tx(), self.sink,
                                        want_errors=want_errors, filters=filters)

    def close_session(self) -> None:
        hub, s, self.session = self.service.hub, self.session, None
        if s is not None:
            if hub is not None:
                hub.close_session(s)
            self.service.lost += self.sink.lost

    def set_tx(self, may_tx: bool) -> None:
        s = self.session
        if s is not None:
            s.role = "operator" if may_tx else "viewer"
            s.may_tx = may_tx

    def describe(self) -> dict[str, Any]:
        s = self.session
        return {"peer": self.peer, "session": s.id if s is not None else None,
                "since": self.since, "frames_in": self.frames_in,
                "frames_out": self.frames_out, "errors": self.errors, "lost": self.sink.lost,
                **self.details()}

    def details(self) -> dict[str, Any]:
        return {}

    def submit(self, requests: list[Any], again: str = "") -> list[str]:
        """Hands frames to the hub's transmit path: per frame "queued" or the refusal
        code (counted here: frames_in, errors; a refusal also in the log, at most once a
        minute). `again`: the code of a refusal after which the caller hands the frame
        over again (no error)."""
        hub = self.service.hub
        if hub is None or self.session is None:
            self.error_seen(len(requests))
            return ["stopped"] * len(requests)
        reqs = []
        for r in requests:
            self.last_ref += 1
            reqs.append(r._replace(ref=self.last_ref))
        codes = hub.submit(self.session, reqs)
        for r, code in zip(reqs, codes, strict=True):
            if code == "queued":
                self.frames_in += 1
                self.service.frames_in += 1
                if len(self._pending) < PENDING_MAX:
                    self._pending.add(r.ref)
            elif code != again:
                self.error_seen()
        refused = [c for c in codes if c not in ("queued", again)]
        if refused:
            self.service.log_often(f"client {self.peer}: {len(refused)} frame(s) refused "
                                   f"({refused[0]})")
        return codes

    def error_seen(self, count: int = 1) -> None:
        self.errors += count
        self.service.errors += count

    def count_out(self, count: int) -> None:
        self.frames_out += count
        self.service.frames_out += count

    def subscribe(self, filters: tuple[tuple[int, int], ...],
                  want_errors: Optional[bool] = None) -> None:
        hub = self.service.hub
        if hub is not None and self.session is not None:
            hub.subscribe(self.session, filters=filters, want_errors=want_errors)

    def tx_result(self, info: dict[str, Any]) -> None:
        """A `tx` event: a frame queued by submit() that was not sent counts as an error
        (a refusal at submit() was counted then)."""
        ref = info.get("ref")
        if ref in self._pending:
            self._pending.discard(ref)
            if info.get("result") != "sent":
                self.error_seen()
                self.service.log_often(f"client {self.peer}: a frame was not sent "
                                       f"({info.get('result')}"
                                       + (f", {info['error']}" if info.get("error") else "")
                                       + ")")


class TcpClient(Endpoint):
    """A TCP client of a service: its hub session, a task that reads what the client sends
    (received()) and one that writes the frames and events of its session (frames(),
    event()). Replies are written at once (send()); a client that does not read them is
    dropped once WRITE_LIMIT bytes wait."""

    want_errors: ClassVar[bool] = True
    start_filters: ClassVar[tuple[tuple[int, int], ...]] = ()
    read_size: ClassVar[int] = 4096

    def __init__(self, service: TcpService, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, ip: str, port: int) -> None:
        super().__init__(service, ip, port)
        self.service: TcpService = service
        self.reader = reader
        self.writer = writer
        self.priority = False                  # (AccessPolicy's client shape)
        self.seq = connection_order()
        self.connected_at = time.monotonic()
        self.reason = ""
        self._closing = False
        self._done = asyncio.Event()
        self._finished = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError, AttributeError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # a client gone without a word (cable, Wi-Fi, a crashed PC) gives its place back
            with contextlib.suppress(OSError, AttributeError, ValueError, OverflowError):
                enable_keepalive(sock, *KEEPALIVE)

    # ------------------------------------------------------------------ AccessPolicy's
    @property
    def closing(self) -> bool:
        return self._closing

    def kick(self, reason: str = "kicked") -> None:
        self.close(reason)

    # ------------------------------------------------------------------ life
    async def run(self) -> None:
        hub = self.service.hub
        if hub is None:
            self.reason = "the CAN bus is not running"
            self._finished.set()
            self._close_transport()
            return
        loop = asyncio.get_running_loop()
        try:
            self.open_session(hub, self.want_errors, self.start_filters)
            await self._unless_closed(self.started())
            if not self._closing:
                self._tasks = [loop.create_task(self._read_loop()),
                               loop.create_task(self._write_loop())]
                await self._done.wait()
        finally:
            for t in self._tasks:
                t.cancel()
            for t in self._tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            try:
                self.stopped()
            except Exception:
                self.service.owner.log.exception("%s: client %s: cleaning up failed",
                                                 self.service.name, self.peer)
            if self.session is not None:
                hub.close_session(self.session)
                self.session = None
                self.service.lost += self.sink.lost
            self._closing = True
            await self._close_writer()
            self._finished.set()

    async def _unless_closed(self, coro: Any) -> None:
        """Runs `coro` (a greeting, a handshake) until it ends or the client is closed."""
        task = asyncio.ensure_future(coro)
        closed = asyncio.ensure_future(self._done.wait())
        try:
            await asyncio.wait({task, closed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (task, closed):
                t.cancel()
            await asyncio.gather(task, closed, return_exceptions=True)
        if not task.cancelled():
            task.result()

    def close(self, reason: str) -> None:
        if self._closing:
            return
        self._closing = True
        self.reason = reason
        self._done.set()

    async def finished(self, timeout: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._finished.wait(), timeout)

    # ------------------------------------------------------------------ for the protocols
    async def started(self) -> None:
        """Connected, its session open, before anything is read (a greeting, a
        handshake)."""

    def received(self, data: bytes) -> None:
        """What the client sent."""

    def frames(self, batch: list[Frame]) -> bytes:
        """The bytes to send for frames of the session."""
        return b""

    def event(self, kind: str, data: dict[str, Any]) -> bytes:
        """The bytes to send for an event of the session ("tx" results are counted
        before)."""
        return b""

    async def before_frames(self) -> None:
        """Waits, when frames must not be sent yet."""

    async def before_read(self) -> None:
        """Waits, when what the client sends must not be read yet (TCP holds it back
        meanwhile: the client's sending blocks)."""

    def stopped(self) -> None:
        """The client is gone: timers, tasks."""

    def send(self, data: bytes) -> None:
        """Writes a reply now."""
        if self._closing or not data:
            return
        try:
            self.writer.write(data)
        except (ConnectionError, OSError, RuntimeError) as e:
            self.close(f"connection lost: {e}")
            return
        if self.writer.transport.get_write_buffer_size() > WRITE_LIMIT:
            self.close("it does not read what it is sent")

    # ------------------------------------------------------------------ inside
    async def _read_loop(self) -> None:
        try:
            while not self._closing:
                await self.before_read()
                if self._closing:
                    return
                data = await self.reader.read(self.read_size)
                if not data:
                    self.close("closed by the client")
                    return
                self.received(data)
                # (read() doesn't wait while more has come already: the rest of the
                # server has its turn between two parts of one client's input)
                await asyncio.sleep(0)
        except (ConnectionError, OSError) as e:
            self.close(f"connection lost: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.service.owner.log.exception("%s: client %s: reading failed",
                                             self.service.name, self.peer)
            self.close(f"failed: {e}")

    async def _write_loop(self) -> None:
        try:
            while not self._closing:
                item = await self.sink.get()
                if item[0] == "frames":
                    await self.before_frames()
                    data = self.frames(item[1])
                else:
                    kind, info = item[1], item[2]
                    if kind == "closed":
                        self.close("the CAN bus stopped")
                        return
                    if kind == "tx":
                        self.tx_result(info)
                    data = self.event(kind, info)
                if data and not self._closing:
                    self.writer.write(data)
                    await self.writer.drain()
        except (ConnectionError, OSError) as e:
            self.close(f"connection lost: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.service.owner.log.exception("%s: client %s: writing failed",
                                             self.service.name, self.peer)
            self.close(f"failed: {e}")

    async def _close_writer(self) -> None:
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), CLOSE_S)
        except (asyncio.TimeoutError, ConnectionError, OSError, RuntimeError):
            self._close_transport()

    def _close_transport(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.transport.abort()

