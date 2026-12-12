"""Replay of a serial or network line's traffic history as a virtual device (#205).

A replay job opens a temporary TCP port where ser2netweb plays the recorded device side of
a time range (or one session) of a mapping's history; nothing goes to a real serial port.
The port binds as the mapping's listener does (its bind IP, both address families when it
takes them; a serial<->serial bridge, which has no network side, binds 127.0.0.1), takes
the clients its allowed_client_ips let in (at most the mapping's max_connections, and
CLIENTS_MAX), uses its TLS certificate when it has one, closes once no client has been
connected for `idle_s` and after `max_s` at the latest (REPLAY_MAX_S: 24 h).

Modes:
  timed    each client gets the device side as it was recorded (FROM_DEVICE; a serial
           pair's A>B), from the beginning when it connects: with the original gaps
           divided by `speed` (speed 0: as fast as possible), again and again with `loop`.
           What a client sends is read and dropped.
  reply    request/response, for polled protocols: what went to the device (TO_DEVICE, a
           pair's B>A) up to the device's answer is a request, the answer what came back
           before the next request. When a client sends bytes equal to a recorded request,
           the recorded answer follows (the next one each time when the request was
           answered several times, round and round). Bytes that are no request (and no
           start of one) are skipped one by one; what waits for more is dropped after
           REQUEST_GAP_S without a byte. A Modbus gateway's line speaks Modbus/TCP here:
           a client's request (unit, PDU) is looked up as the RTU request the gateway put on
           the bus (its unit map applied) and answered with the recorded reply's PDU under
           the client's transaction id; one never recorded gets exception 0x0B.

What is loaded is held in memory: at most LOAD_MAX_BYTES (the rest is left out and the job
says truncated). ReplayManager (state.replays) runs the jobs: at most REPLAYS_MAX at once on
a node; start, stop and the automatic end are audited (replay_start / replay_stop /
replay_end) and LINE_EVENTs of the line (replay-start, replay-client, replay-end).
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime
import os
import secrets
import socket
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from ..config import ConfigError, host_port, modbus_unit_map
from ..history import records as R
from ..history.capture import mapping_event
from ..history.reader import HistoryReader
from ..i18n import _
from . import modbus, netguard
from .access import AccessPolicy, server_ssl

if TYPE_CHECKING:
    from ..config import MappingConfig

REPLAY_MAX_S = 24 * 3600        # a replay's port is open at most this long
REPLAY_DEFAULT_S = 3600
IDLE_DEFAULT_S = 600            # ... and closes after this long without a client
IDLE_MIN_S = 10
REPLAYS_MAX = 8                 # replays running at once on a node
CLIENTS_MAX = 8                 # clients of one replay at once
LOAD_MAX_BYTES = 32 * 1024 * 1024
REQUESTS_MAX = 20000            # distinct requests of a reply replay
PREFIX_MAX = 256                # requests up to this long are also known by their starts
REQUEST_GAP_S = 1.0             # reply mode: a part of a request waits this long for more
SPEED_RANGE = (0.01, 1000.0)
FINISHED_KEPT = 50              # finished jobs listed (with why they ended)
CHUNK = 4096
MODES = ("timed", "reply")


class ReplayRefused(Exception):
    """A replay that can't be started: `code` (for the REST API: invalid, not_found,
    busy, empty, gone, port) and the text (the UI shows it)."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


def parse_time(value: Any) -> Optional[int]:
    """A time of the REST API and the forms: epoch ns (a number, or digits), or RFC 3339
    ("2026-12-13T10:00:00Z", "...+03:00"; one without a zone is UTC). None for None or
    "". Raises ValueError."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{value!r} is no time")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    when = datetime.datetime.fromisoformat(text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return int(when.timestamp() * 1e9)


@dataclass
class ReplaySpec:
    """What to replay and how (see the module docstring)."""
    key: str                        # "m-<mapping id>"
    from_ns: Optional[int] = None
    to_ns: Optional[int] = None
    session: Optional[int] = None   # one session (and the device side of its time)
    mode: str = "timed"
    speed: float = 1.0              # timed: 1 = as recorded, 2 = twice as fast, 0 = asap
    loop: bool = False
    port: int = 0                   # 0: any free port
    idle_s: float = IDLE_DEFAULT_S
    max_s: float = REPLAY_DEFAULT_S

    @classmethod
    def of(cls, key: str, given: dict) -> "ReplaySpec":
        """From a REST body or a form (text values); raises ReplayRefused("invalid")."""
        def number(name: str, default: float, lo: float, hi: float) -> float:
            raw = given.get(name)
            if raw is None or raw == "":
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise ReplayRefused("invalid", _("{0} is not a number.").format(name)) from None
            if isinstance(raw, bool) or not lo <= value <= hi:
                raise ReplayRefused("invalid", _("{0} is from {1} to {2}.").format(
                    name, f"{lo:g}", f"{hi:g}"))
            return value

        try:
            from_ns, to_ns = parse_time(given.get("from")), parse_time(given.get("to"))
        except (TypeError, ValueError, OverflowError):
            raise ReplayRefused("invalid", _("A time is epoch nanoseconds or RFC 3339 "
                                             "(2026-12-13T10:00:00Z).")) from None
        if from_ns is not None and to_ns is not None and to_ns < from_ns:
            raise ReplayRefused("invalid", _("The end of the range is before its start."))
        mode = str(given.get("mode") or "timed")
        if mode not in MODES:
            raise ReplayRefused("invalid", _("The mode is timed or reply."))
        session = given.get("session")
        if session in (None, ""):
            sid = None
        else:
            try:
                sid = int(session)
            except (TypeError, ValueError):
                sid = -1
            if isinstance(session, bool) or sid < 0:
                raise ReplayRefused("invalid", _("The session is a session number."))
        speed = number("speed", 1.0, 0.0, SPEED_RANGE[1])
        if 0 < speed < SPEED_RANGE[0]:
            raise ReplayRefused("invalid", _("speed is 0 (as fast as possible) or from {0} "
                                             "to {1}.").format(f"{SPEED_RANGE[0]:g}",
                                                               f"{SPEED_RANGE[1]:g}"))
        loop = given.get("loop")
        return cls(key=key, from_ns=from_ns, to_ns=to_ns, session=sid, mode=mode,
                   speed=speed, loop=loop is True or str(loop).lower() in ("1", "true",
                                                                          "on", "yes"),
                   port=int(number("port", 0, 0, 65535)),
                   idle_s=number("idle_s", IDLE_DEFAULT_S, IDLE_MIN_S, REPLAY_MAX_S),
                   max_s=number("max_s", REPLAY_DEFAULT_S, 60, REPLAY_MAX_S))


# ---------------------------------------------------------------------------- the recording
@dataclass
class Recording:
    """What a replay plays, loaded from the history."""
    timed: list[tuple[int, bytes]] = field(default_factory=list)   # (ts ns, device bytes)
    answers: dict[bytes, list[bytes]] = field(default_factory=dict)  # request -> answers
    prefixes: set[bytes] = field(default_factory=set)   # the starts of the short requests
    long: list[bytes] = field(default_factory=list)     # the requests over PREFIX_MAX
    longest: int = 0                # the longest request
    first_ns: Optional[int] = None
    last_ns: Optional[int] = None
    size: int = 0                   # bytes held
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.timed and not self.answers


def _device_side(ev: R.Event) -> Optional[bool]:
    """True: the device sent it, False: it went to the device, None: neither (a
    reply-mode pairing leaves out bytes the Modbus gateway dropped)."""
    if ev.type == R.FROM_DEVICE:
        return True
    if ev.type == R.TO_DEVICE:
        return False
    if ev.type == R.PAIR:
        return ev.direction == "A>B"
    return None


def load_recording(folder: str, spec: ReplaySpec,
                   limit: int = LOAD_MAX_BYTES) -> Recording:
    """Read what the replay plays from the line's history folder (blocking: a worker
    thread)."""
    rec = Recording()
    types = ("to_device", "from_device", "pair")
    request = bytearray()
    answer = bytearray()

    def commit() -> None:
        if request and answer:
            key = bytes(request)
            known = rec.answers.get(key)
            if known is None:
                if len(rec.answers) >= REQUESTS_MAX:
                    rec.truncated = True
                    return
                known = rec.answers[key] = []
                rec.longest = max(rec.longest, len(key))
                if len(key) <= PREFIX_MAX:
                    rec.prefixes.update(key[:i] for i in range(1, len(key)))
                else:
                    rec.long.append(key)
                rec.size += len(key)
            known.append(bytes(answer))
            rec.size += len(answer)

    with HistoryReader(folder) as reader:
        for ev in reader.iter_events(spec.from_ns, spec.to_ns, session=spec.session,
                                     types=types):
            side = _device_side(ev)
            data = ev.data
            if side is None or not data:
                continue
            if rec.size >= limit:
                rec.truncated = True
                break
            if rec.first_ns is None:
                rec.first_ns = ev.ts
            rec.last_ns = ev.ts
            dropped = bool(ev.meta and ev.meta.get("dropped"))
            if spec.mode == "timed":
                if side:
                    rec.timed.append((ev.ts, data))
                    rec.size += len(data)
                continue
            if not side:
                if answer:              # a new request: the one before is answered
                    commit()
                    request.clear()
                    answer.clear()
                request += data
            elif request and not dropped:
                answer += data
        if spec.mode == "reply":
            commit()
    return rec


# ---------------------------------------------------------------------------- the job
class ReplayJob:
    """One replay: its port, clients and progress (see the module docstring)."""

    def __init__(self, manager: "ReplayManager", spec: ReplaySpec, mapping: MappingConfig,
                 rec: Recording, user: str) -> None:
        self.id = secrets.token_hex(8)
        self.manager = manager
        self.spec = spec
        self.mapping_id = mapping.id
        self.name = mapping.name
        self.rec = rec
        self.user = user
        self.started = time.time()
        self.ended: Optional[float] = None
        self.why = ""                       # why it ended
        self.state = "starting"             # starting | running | ended
        self.port = 0
        self.address = ""
        self.clients: set = set()
        self.served = 0                     # clients served in all
        self.sent = 0                       # bytes sent to clients
        self.answered = 0                   # reply mode: requests answered
        self.unmatched = 0                  # reply mode: bytes no request matched
        self.loops = 0                      # timed: plays finished
        self.position_ns: Optional[int] = None   # timed: the newest record played
        self._server: Optional[netguard.Listener] = None
        self._task: Optional[asyncio.Task] = None
        self._idle_since = time.monotonic()
        self._deadline = time.monotonic() + spec.max_s
        self._end_lock = asyncio.Lock()
        modbus_tcp = mapping.kind == "net" and mapping.network.protocol == "modbus"
        self.modbus_tcp = modbus_tcp and spec.mode == "reply"
        self._unit_map = modbus_unit_map(mapping.options) if modbus_tcp else {}
        net = mapping.network
        self._local_only = mapping.kind != "net"
        self._access = AccessPolicy(net)
        self._max_clients = max(1, min(int(net.max_connections or 1), CLIENTS_MAX))
        self._net = net
        self._next: dict[bytes, int] = collections.defaultdict(int)  # answers given

    # ---- life
    async def open(self) -> None:
        """Bind the port (raises ReplayRefused("port")) and begin watching for the end."""
        net = self._net
        hosts = ["127.0.0.1"] if self._local_only else netguard.listen_hosts(net)
        ssl = None if self._local_only else server_ssl(net)
        port = self.spec.port
        allowed = None if self._local_only else self._allowed
        for attempt in range(5):
            try_port = port or (_free_port(hosts) if len(hosts) > 1 else 0)
            try:
                self._server = await netguard.start_server(
                    self._on_client, hosts, try_port, ssl=ssl, allowed=allowed,
                    log=self.manager.log)
                break
            except netguard.BindError as e:
                if port or attempt == 4:
                    raise ReplayRefused("port", _("The port can't be opened: {0}").format(
                        e)) from None
        assert self._server is not None  # noqa: S101 - (the loop breaks or raises)
        self.port = self._server.sockets[0].getsockname()[1]
        where = "127.0.0.1" if self._local_only else (
            "*" if net.both_families else net.bind_ip)
        self.address = host_port(where, self.port)
        self.state = "running"
        self._idle_since = time.monotonic()
        self._task = asyncio.create_task(self._watch(), name=f"replay:{self.id}")

    async def end(self, why: str, user: str = "") -> bool:
        """Close the port and the clients; False when it had ended already."""
        async with self._end_lock:
            if self.state == "ended":
                return False
            self.state, self.why, self.ended = "ended", why, time.time()
        if self._server is not None:
            self._server.close()
        for c in list(self.clients):
            c.abort()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)
        mapping_event(self.manager.state, self.mapping_id, "replay-end", user, job=self.id,
                      why=why, port=self.port, clients=self.served, bytes=self.sent)
        self.manager.ended(self, user)
        return True

    async def _watch(self) -> None:
        while self.state == "running":
            await asyncio.sleep(1.0)
            now = time.monotonic()
            if now >= self._deadline:
                await self.end("time limit")
                return
            if not self.clients and now - self._idle_since >= self.spec.idle_s:
                await self.end("idle")
                return

    # ---- clients
    def _allowed(self, ip: str) -> bool:
        return self._access.allowed(ip)

    async def _on_client(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        ip, port = netguard.peer_address(writer)
        label = netguard.client_label(ip, port)
        if self.state != "running" or len(self.clients) >= self._max_clients or (
                not self._local_only and not self._access.allowed(ip)):
            writer.close()
            return
        client = _Client(writer)
        self.clients.add(client)
        self.served += 1
        mapping_event(self.manager.state, self.mapping_id, "replay-client", job=self.id,
                      peer=label)
        try:
            if self.spec.mode == "timed":
                await self._play(client, reader)
            elif self.modbus_tcp:
                await self._answer_modbus(client, reader)
            else:
                await self._answer(client, reader)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.clients.discard(client)
            if not self.clients:
                self._idle_since = time.monotonic()
            with contextlib.suppress(Exception):
                writer.close()

    async def _send(self, client: "_Client", data: bytes) -> None:
        client.writer.write(data)
        self.sent += len(data)
        await client.writer.drain()

    async def _play(self, client: "_Client", reader: asyncio.StreamReader) -> None:
        drain = asyncio.ensure_future(_discard(reader))  # (what it sends is dropped)
        try:
            speed = self.spec.speed
            while True:
                prev: Optional[int] = None
                for ts, data in self.rec.timed:
                    if drain.done():
                        return
                    if speed and prev is not None and ts > prev:
                        await asyncio.sleep((ts - prev) / 1e9 / speed)
                    prev = ts
                    await self._send(client, data)
                    self.position_ns = ts
                self.loops += 1
                if not self.spec.loop:
                    break
                if not speed:
                    await asyncio.sleep(0)  # (a loop as fast as possible lets others run)
            await drain  # played: the connection stays until the client closes it
        finally:
            drain.cancel()

    async def _answer(self, client: "_Client", reader: asyncio.StreamReader) -> None:
        rec = self.rec
        buf = bytearray()
        while True:
            try:
                data = await asyncio.wait_for(reader.read(CHUNK),
                                              REQUEST_GAP_S if buf else None)
            except asyncio.TimeoutError:
                self.unmatched += len(buf)  # (a part of a request that was never finished)
                buf.clear()
                continue
            if not data:
                return
            buf += data
            while buf:
                key = bytes(buf)
                if key in rec.answers:
                    buf.clear()
                    await self._send(client, self._pick(key))
                    self.answered += 1
                    break
                if key in rec.prefixes or (len(buf) < rec.longest and any(
                        r.startswith(key) for r in rec.long)):
                    break  # (more is on its way)
                del buf[0]
                self.unmatched += 1

    async def _answer_modbus(self, client: "_Client", reader: asyncio.StreamReader) -> None:
        buf = bytearray()
        while True:
            data = await reader.read(CHUNK)
            if not data:
                return
            buf += data
            while True:
                try:
                    frame = modbus.take_tcp_adu(buf)
                except ValueError:
                    return  # (not Modbus/TCP: as the gateway, the connection ends)
                if frame is None:
                    break
                txn, unit, pdu = frame
                key = modbus.rtu_wrap(self._unit_map.get(unit, unit), pdu)
                if key in self.rec.answers:
                    reply = self._pick(key)
                    rpdu = reply[1:-2] if len(reply) >= 4 else reply
                    self.answered += 1
                else:
                    rpdu = modbus.exception_pdu(pdu[0] if pdu else 0,
                                                modbus.GATEWAY_TARGET_FAILED)
                    self.unmatched += len(pdu)
                await self._send(client, modbus.build_tcp_adu(txn, unit, rpdu))

    def _pick(self, key: bytes) -> bytes:
        """The next recorded answer to a request (round and round)."""
        answers = self.rec.answers[key]
        i = self._next[key]
        self._next[key] = (i + 1) % len(answers)
        return answers[i]

    # ---- what the pages and the REST API show
    def to_dict(self) -> dict[str, Any]:
        s, rec = self.spec, self.rec
        total = rec.last_ns - rec.first_ns if rec.first_ns is not None and \
            rec.last_ns is not None else 0
        done = (self.position_ns - rec.first_ns) if (
            self.position_ns is not None and rec.first_ns is not None) else 0
        return {"id": self.id, "kind": "replay", "line": s.key, "mapping_id": self.mapping_id,
                "name": self.name, "state": self.state, "why": self.why, "user": self.user,
                "mode": s.mode, "speed": s.speed, "loop": s.loop, "from": s.from_ns,
                "to": s.to_ns, "session": s.session, "port": self.port,
                "address": self.address, "modbus_tcp": self.modbus_tcp,
                "started": self.started, "ended": self.ended,
                "closes_at": None if self.state == "ended" else
                self.started + s.max_s, "idle_s": s.idle_s,
                "clients": len(self.clients), "served": self.served, "sent": self.sent,
                "answered": self.answered, "unmatched": self.unmatched, "loops": self.loops,
                "recorded": {"first": rec.first_ns, "last": rec.last_ns,
                             "chunks": len(rec.timed), "requests": len(rec.answers),
                             "bytes": rec.size, "truncated": rec.truncated},
                "progress": (min(1.0, done / total) if total else
                             (1.0 if self.loops else 0.0)) if s.mode == "timed" else None}


class _Client:
    __slots__ = ("writer",)

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.transport.abort()


async def _discard(reader: asyncio.StreamReader) -> None:
    while await reader.read(CHUNK):
        pass


def _free_port(hosts: list[str]) -> int:
    """A port free on IPv4 and IPv6 alike right now, for a listener on both wildcards (a
    port 0 there would give each its own)."""
    if socket.has_ipv6:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
                with contextlib.suppress(OSError, AttributeError):
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.bind(("::", 0))
                return int(s.getsockname()[1])
        except OSError:  # (IPv6 switched off on this host)
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))  # (a probe for a free port, closed at once)
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------------- the manager
class ReplayManager:
    """The replays of an AppState (state.replays); see the module docstring."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.jobs: dict[str, ReplayJob] = {}
        self.finished: collections.deque = collections.deque(maxlen=FINISHED_KEPT)

    def log(self, msg: str) -> None:
        self.state.log(f"replay: {msg}")

    def running(self) -> list[ReplayJob]:
        return [j for j in self.jobs.values() if j.state != "ended"]

    def get(self, jid: str) -> Optional[ReplayJob]:
        job = self.jobs.get(jid)
        if job is not None:
            return job
        return next((j for j in self.finished if j.id == jid), None)

    def list(self, key: Optional[str] = None) -> list[dict[str, Any]]:
        """The jobs running and the last FINISHED_KEPT finished, newest first."""
        jobs = list(self.jobs.values()) + [j for j in self.finished if j.id not in self.jobs]
        return [j.to_dict() for j in sorted(jobs, key=lambda j: -j.started)
                if key is None or j.spec.key == key]

    def _mapping(self, key: str) -> MappingConfig:
        if not key.startswith("m-"):
            raise ReplayRefused("invalid", _("Only the history of a mapping can be replayed "
                                             "as a virtual device."))
        m = self.state.config.get_mapping(key[2:])
        if m is None:
            if self.state.history.exists(key):
                raise ReplayRefused("gone", _("The mapping of this history was deleted: its "
                                              "replay would have no address to listen on."))
            raise ReplayRefused("not_found", _("There is no mapping with the traffic history "
                                               "key {0}.").format(key))
        return m

    def _check_port(self, m: MappingConfig, port: int) -> None:
        """A port asked for: not the admin UI's, nor another mapping's listener's."""
        if not port:
            return
        _ip, ui_port, _tls = self.state.admin_serving()
        if port == ui_port:
            raise ReplayRefused("port", _("Port {0} is the web UI's.").format(port))
        for other in self.state.config.mappings:
            if other.kind == "net" and other.network.listens and other.network.port == port:
                raise ReplayRefused("port", _("Port {0} is the port of the mapping “{1}”.")
                                    .format(port, other.name))
        for job in self.running():
            if job.port == port:
                raise ReplayRefused("port", _("Port {0} is taken by another replay.")
                                    .format(port))

    async def start(self, spec: ReplaySpec, *, user: str = "", ip: str = "local") -> ReplayJob:
        """Load what to play, open the port, record it. Raises ReplayRefused."""
        m = self._mapping(spec.key)
        if len(self.running()) >= REPLAYS_MAX:
            raise ReplayRefused("busy", _("{0} replays are running already: stop one "
                                          "first.").format(REPLAYS_MAX))
        self._check_port(m, spec.port)
        folder = os.path.join(self.state.history.folder, spec.key)
        store = self.state.history.store(spec.key)
        if store is not None:  # (what it collected in the last second too)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.wrap_future(store.flush()), 10)
        try:
            rec = await asyncio.to_thread(load_recording, folder, spec)
        except OSError as e:
            raise ReplayRefused("empty", _("The history can't be read: {0}").format(e)) \
                from None
        if rec.empty:
            raise ReplayRefused("empty", _("Nothing to replay: the history has no traffic of "
                                           "the device side there."))
        job = ReplayJob(self, spec, m, rec, user)
        try:
            await job.open()
        except ConfigError as e:  # (its TLS files)
            raise ReplayRefused("port", str(e)) from None
        self.jobs[job.id] = job
        what = (f"{m.name} ({spec.key}): {spec.mode}, port {job.port}"
                + (f", session {spec.session}" if spec.session is not None else ""))
        self.log(f"started {job.id}: {what}" + (f" by {user}" if user else ""))
        self.state.audit(ip, "replay_start", what, user=user)
        mapping_event(self.state, m.id, "replay-start", user, job=job.id, mode=spec.mode,
                      speed=spec.speed, loop=spec.loop, port=job.port, address=job.address,
                      session=spec.session, from_ns=spec.from_ns, to_ns=spec.to_ns,
                      bytes=rec.size, truncated=rec.truncated)
        return job

    async def stop(self, jid: str, *, user: str = "", ip: str = "local") -> Optional[ReplayJob]:
        """Stop a replay (None: no such job); one that ended already is left as it is."""
        job = self.get(jid)
        if job is None:
            return None
        if await job.end("stopped", user):
            self.state.audit(ip, "replay_stop", f"{job.name} ({job.spec.key}): port "
                             f"{job.port}", user=user)
        return job

    def ended(self, job: ReplayJob, user: str) -> None:
        """A job's end (ReplayJob.end): kept in the finished list."""
        self.jobs.pop(job.id, None)
        self.finished.append(job)
        self.log(f"ended {job.id} ({job.name}, port {job.port}): {job.why}")
        if job.why in ("idle", "time limit"):
            self.state.audit("local", "replay_end", f"{job.name} ({job.spec.key}): port "
                             f"{job.port}, {job.why}")

    async def close(self) -> None:
        """At shutdown: every replay ends."""
        await asyncio.gather(*(j.end("shutdown") for j in self.running()),
                             return_exceptions=True)


__all__ = ["MODES", "REPLAYS_MAX", "REPLAY_MAX_S", "ReplayJob", "ReplayManager",
           "ReplayRefused", "ReplaySpec", "Recording", "load_recording", "parse_time"]
