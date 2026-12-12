"""Replay of a serial or network line's traffic history as a virtual device (#205).

A replay job opens a temporary TCP port where ser2netweb plays the recorded device side of
a time range (or one session) of a mapping's history; nothing goes to a real serial port.

Where it listens (`binding`):
  * a mapping that listens itself (a TCP server, a UDP mapping without a fixed reply
    address): as that mapping does (its bind IP, both address families when it takes them,
    its allowed_client_ips; a TCP server's TLS certificate);
  * a mapping that does not (connect-out, a UDP mapping with a reply address, a serial
    pair), and a deleted mapping's history (kept until an admin deletes it): 127.0.0.1 only;
  * either way an admin may give an explicit bind address AND allowed client IPs instead.
The job ends when the mapping is deleted or what it listens like changes (address,
allow-list, TLS), when a mapping is set to its port, once no client has been connected for
`idle_s`, and after `max_s` at the latest (REPLAY_MAX_S: 24 h). At most CLIENTS_MAX clients
(and the mapping's max_connections) at once; at most REPLAYS_MAX replays on a node.

Modes:
  timed    each client gets the device side as recorded (FROM_DEVICE; a serial pair's
           A>B) from the start, streamed from the history in batches (nothing is loaded
           whole): on a monotonic schedule of the recorded times divided by `speed` (0: as
           fast as possible), again and again with `loop` (a pass takes LOOP_PASS_MIN_S at
           least). It yields to the event loop every YIELD_BYTES and waits for the client
           to take what was sent (backpressure); a client that leaves during a recorded gap
           is let go at once. What a client sends is dropped.
  reply    request/response, for polled protocols, from an index built off the event loop
           (at most INDEX_MAX_BYTES of estimated memory). Raw lines: what went to the device
           from one session, its chunks less than REQUEST_JOIN_S apart and up to the
           device's first answer, is a request (at most REQUEST_MAX bytes; the last chunk
           alone is a request too), the device's answer what came back before the next
           request or a silence of ANSWER_GAP_S (at most ANSWER_MAX bytes). A request with
           no answer is left out, never glued to the next one. A client's bytes are matched
           at the start of what it sent, in linear time (a dict of the requests' first
           HEAD_MAX bytes, at most CANDIDATES_MAX requests each, compared in place): the
           longest recorded request there is answered with its next recorded answer (round
           and round), then the next one; bytes no request starts with are skipped in one
           step; the start of a longer request waits REQUEST_GAP_S for the rest; a client
           that sends UNMATCHED_MAX bytes that match nothing is let go. Modbus gateway lines
           speak Modbus/TCP: each recorded request (its unit as the master sent it, the
           PDU) is paired with the reply that went to the same session and transaction, a
           request without one (an offline unit, a broadcast, a timeout) stays unanswered;
           a client's request gets the recorded reply's PDU under its own transaction id,
           one never recorded exception 0x0B.

ReplayManager (state.replays) runs the jobs: start, stop and the automatic end are audited
(replay_start / replay_stop / replay_end) and LINE_EVENTs of the line (replay-start,
replay-client, replay-end); a finished job keeps only its summary.
"""
from __future__ import annotations

import asyncio
import bisect
import collections
import contextlib
import datetime
import ipaddress
import os
import re
import secrets
import socket
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional, Sequence

from ..config import (ConfigError, MappingConfig, client_networks, host_port, modbus_unit_map,
                      udp_peer_address)
from ..history import records as R
from ..history.capture import line_of, mapping_event
from ..history.reader import HistoryReader
from ..i18n import _
from . import modbus, netguard
from .access import AccessPolicy, ip_in_nets, parse_nets, server_ssl

if TYPE_CHECKING:
    from ..config import NetworkSettings

REPLAY_MAX_S = 24 * 3600        # a replay's port is open at most this long
REPLAY_DEFAULT_S = 3600
IDLE_DEFAULT_S = 600            # ... and closes after this long without a client
IDLE_MIN_S = 10
REPLAYS_MAX = 8                 # replays running at once on a node
CLIENTS_MAX = 8                 # clients of one replay at once
SPEED_RANGE = (0.01, 1000.0)
FINISHED_KEPT = 50              # finished jobs listed (their summaries)
MODES = ("timed", "reply")
CHUNK = 4096
# timed: what is fetched from the history at a time, how often the playback yields, the
# shortest pass of a loop
BATCH_RECORDS = 512
BATCH_BYTES = 256 * 1024
YIELD_BYTES = 64 * 1024
LOOP_PASS_MIN_S = 0.01
# reply: the index
INDEX_MAX_BYTES = 32 * 1024 * 1024
ENTRY_COST = 160                # estimated memory of a stored bytes object beyond its data
REQUEST_MAX = 4096
ANSWER_MAX = 64 * 1024
REQUEST_JOIN_S = 0.05
ANSWER_GAP_S = 1.0
HEAD_MAX = 8
CANDIDATES_MAX = 64
# reply: per client
REQUEST_GAP_S = 0.2
UNMATCHED_MAX = 1024 * 1024


class ReplayRefused(Exception):
    """A replay that can't be started: `code` (for the REST API: invalid, forbidden,
    not_found, busy, empty, port) and the text (the UI shows it)."""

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


def _ip_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [p for p in re.split(r"[\s,]+", value) if p]
    if isinstance(value, list):
        return [str(p).strip() for p in value if str(p).strip()]
    raise ReplayRefused("invalid", _("The allowed client IPs are a list of IP addresses or "
                                     "networks."))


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
    bind: str = ""                  # an admin's explicit bind address ...
    allowed: list[str] = field(default_factory=list)   # ... and allowed client IPs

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
        bind = str(given.get("bind") or "").strip()
        allowed = _ip_list(given.get("allowed"))
        if bind or allowed:
            if not bind or not allowed:
                raise ReplayRefused("invalid", _("A bind address and allowed client IPs go "
                                                 "together: give both, or neither."))
            try:
                ipaddress.ip_address(bind)
            except ValueError:
                raise ReplayRefused("invalid", _("The bind address {0} is not an IP "
                                                 "address.").format(bind)) from None
            _nets, bad = client_networks(allowed)
            if bad:
                raise ReplayRefused("invalid", _("Not an IP address or network: {0}").format(
                    ", ".join(bad)))
        loop = given.get("loop")
        return cls(key=key, from_ns=from_ns, to_ns=to_ns, session=sid, mode=mode,
                   speed=speed, loop=loop is True or str(loop).lower() in ("1", "true",
                                                                          "on", "yes"),
                   port=int(number("port", 0, 0, 65535)),
                   idle_s=number("idle_s", IDLE_DEFAULT_S, IDLE_MIN_S, REPLAY_MAX_S),
                   max_s=number("max_s", REPLAY_DEFAULT_S, 60, REPLAY_MAX_S),
                   bind=bind, allowed=allowed)


# ---------------------------------------------------------------------------- reading
def _device_side(ev: R.Event) -> Optional[bool]:
    """True: the device sent it, False: it went to the device, None: neither."""
    if ev.type == R.FROM_DEVICE:
        return True
    if ev.type == R.TO_DEVICE:
        return False
    if ev.type == R.PAIR:
        return ev.direction == "A>B"
    return None


_DATA_TYPES = ("to_device", "from_device", "pair")


class _Stream:
    """The device side of a range, read from the history in batches in a worker thread
    (timed playback; nothing is held beyond one batch)."""

    def __init__(self, folder: str, spec: ReplaySpec) -> None:
        self.folder, self.spec = folder, spec
        self._reader: Optional[HistoryReader] = None
        self._it: Any = None

    def _next(self) -> list[tuple[int, bytes]]:
        if self._reader is None:
            self._reader = HistoryReader(self.folder)
            self._it = self._reader.iter_events(self.spec.from_ns, self.spec.to_ns,
                                                session=self.spec.session,
                                                types=("from_device", "pair"))
        out: list[tuple[int, bytes]] = []
        size = 0
        for ev in self._it:
            if _device_side(ev) and ev.data:
                out.append((ev.ts, ev.data))
                size += len(ev.data)
                if len(out) >= BATCH_RECORDS or size >= BATCH_BYTES:
                    break
        return out

    async def batches(self):
        while True:
            batch = await asyncio.to_thread(self._next)
            if not batch:
                return
            yield batch

    def close(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()


def probe(folder: str, spec: ReplaySpec) -> tuple[Optional[int], Optional[int]]:
    """Timed: the times of the first and the last device-side record of the range (None,
    None: nothing to play). Blocking; reads a block or two at each end."""
    found: list[Optional[int]] = []
    with HistoryReader(folder) as reader:
        for order in ("asc", "desc"):
            ts = None
            for ev in reader.iter_events(spec.from_ns, spec.to_ns, session=spec.session,
                                         types=("from_device", "pair"), order=order):
                if _device_side(ev) and ev.data:
                    ts = ev.ts
                    break
            if ts is None:
                return None, None
            found.append(ts)
    return found[0], found[1]


class ReplyIndex:
    """Reply mode: the recorded requests and their answers (see the module docstring).
    Built in a worker thread (build()); matched on the event loop (match())."""

    def __init__(self, modbus_tcp: bool) -> None:
        self.modbus_tcp = modbus_tcp
        self.answers: dict[Any, list[bytes]] = {}   # request (bytes / (unit, pdu)) -> answers
        self.heads: dict[bytes, list[bytes]] = {}   # raw: first HEAD_MAX bytes -> requests
        self.head_lens: list[int] = []
        self.sorted: list[bytes] = []               # raw: the requests, sorted (prefix test)
        self.longest = 0
        self.first_bytes: Optional[re.Pattern] = None
        self.size = 0                               # estimated memory
        self.truncated = False
        self.first_ns: Optional[int] = None
        self.last_ns: Optional[int] = None

    def __len__(self) -> int:
        return len(self.answers)

    # ---- building
    def _add(self, key: Any, answer: bytes) -> bool:
        known = self.answers.get(key)
        cost = len(answer) + ENTRY_COST
        if known is None:
            # (the key, its list of answers, and for a raw request its head entry and its
            # place in the sorted list: _finish_raw)
            cost += (len(key) if isinstance(key, bytes) else len(key[1])) + 3 * ENTRY_COST + 8
        if self.size + cost > INDEX_MAX_BYTES:
            self.truncated = True
            return False
        self.size += cost
        if known is None:
            self.answers[key] = [answer]
        else:
            known.append(answer)
        return True

    def build(self, folder: str, spec: ReplaySpec) -> "ReplyIndex":
        with HistoryReader(folder) as reader:
            events = reader.iter_events(spec.from_ns, spec.to_ns, session=spec.session,
                                        types=_DATA_TYPES)
            if self.modbus_tcp:
                self._pair_modbus(events)
            else:
                self._pair_raw(events)
        if not self.modbus_tcp:
            self._finish_raw()
        return self

    def _pair_raw(self, events: Any) -> None:
        join, gap = int(REQUEST_JOIN_S * 1e9), int(ANSWER_GAP_S * 1e9)
        req = bytearray()
        last_chunk = b""
        req_sid: Optional[int] = None
        req_ts = 0
        req_bad = False
        ans = bytearray()
        ans_ts: Optional[int] = None

        def commit() -> bool:
            if req and not req_bad and ans:
                if not self._add(bytes(req), bytes(ans)):
                    return False
                if last_chunk != bytes(req):   # (the last chunk alone too: see the docstring)
                    self._add(last_chunk, bytes(ans))
            return True

        for ev in events:
            side, data = _device_side(ev), ev.data
            if side is None or not data:
                continue
            if self.first_ns is None:
                self.first_ns = ev.ts
            self.last_ns = ev.ts
            if not side:
                if ans_ts is not None or ev.sid != req_sid or ev.ts - req_ts > join:
                    if not commit():
                        return
                    req, req_bad, ans, ans_ts = bytearray(), False, bytearray(), None
                if len(req) + len(data) > REQUEST_MAX:
                    req_bad = True
                else:
                    req += data
                last_chunk, req_sid, req_ts = data, ev.sid, ev.ts
            elif req and not req_bad and not (ev.meta and ev.meta.get("dropped")):
                if ans_ts is not None and ev.ts - ans_ts > gap:  # (output on its own)
                    if not commit():
                        return
                    req, req_bad, ans, ans_ts = bytearray(), False, bytearray(), None
                    continue
                ans += data[:max(0, ANSWER_MAX - len(ans))]
                ans_ts = ev.ts
        commit()

    def _pair_modbus(self, events: Any) -> None:
        pending: dict[tuple, tuple[int, bytes]] = {}
        for ev in events:
            if ev.type not in (R.TO_DEVICE, R.FROM_DEVICE) or not ev.data:
                continue
            if self.first_ns is None:
                self.first_ns = ev.ts
            self.last_ns = ev.ts
            meta = ev.meta or {}
            try:
                unit, pdu = modbus.rtu_unwrap(ev.data)
            except ValueError:
                continue
            where = (ev.sid, meta.get("tid"))
            if ev.type == R.TO_DEVICE:
                given = meta.get("unit")
                pending[where] = (given if isinstance(given, int) else unit, pdu)
            elif not meta.get("dropped"):
                key = pending.pop(where, None)
                if key is not None and not self._add(key, pdu):
                    return

    def _finish_raw(self) -> None:
        for req in self.answers:
            head = req[:HEAD_MAX]
            cands = self.heads.setdefault(head, [])
            if len(cands) < CANDIDATES_MAX:
                cands.append(req)
            else:
                self.truncated = True
            self.longest = max(self.longest, len(req))
        for cands in self.heads.values():
            cands.sort(key=len, reverse=True)
        self.head_lens = sorted({len(h) for h in self.heads}, reverse=True)
        self.sorted = sorted(self.answers)
        firsts = {r[0] for r in self.answers if r}
        if firsts:
            self.first_bytes = re.compile(b"[" + b"".join(
                re.escape(bytes((b,))) for b in sorted(firsts)) + b"]")

    # ---- matching (raw)
    def at(self, buf: bytearray, i: int) -> Optional[bytes]:
        """The longest recorded request that buf holds whole from i, or None."""
        n = len(buf)
        for k in self.head_lens:
            if i + k > n:
                continue
            cands = self.heads.get(bytes(buf[i:i + k]))
            if not cands:
                continue
            for req in cands:            # (longest first)
                if i + len(req) <= n and buf.startswith(req, i):
                    return req
        return None

    def could_start(self, rest: bytes) -> bool:
        """Is `rest` the start of a recorded request longer than it?"""
        j = bisect.bisect_left(self.sorted, rest)
        return j < len(self.sorted) and len(self.sorted[j]) > len(rest) and \
            self.sorted[j].startswith(rest)

    def skip_to(self, buf: bytearray, i: int) -> int:
        """The first position after i where a recorded request could begin (len(buf):
        none)."""
        if self.first_bytes is None:
            return len(buf)
        m = self.first_bytes.search(buf, i + 1)
        return m.start() if m else len(buf)


# ---------------------------------------------------------------------------- binding
@dataclass
class Binding:
    """Where a replay listens: hosts, the allow-list test (None: everyone, loopback only),
    the TLS context, the address shown, and what it was decided from (fingerprint: a change
    of it ends the replay)."""
    hosts: list[str]
    allowed: Any
    ssl: Any
    shown: str
    local: bool
    fingerprint: tuple


def _listens(m: MappingConfig) -> bool:
    """Does the mapping listen itself (a TCP server; a UDP mapping without a fixed reply
    address)?"""
    net = m.network
    if m.kind != "net":
        return False
    if net.mode == "server":
        return True
    if net.mode == "udp":
        try:
            return udp_peer_address(net) is None
        except ValueError:
            return False
    return False


def _net_print(net: NetworkSettings) -> tuple:
    return (net.mode, net.bind_ip, net.both_families, tuple(net.allowed_client_ips or ()),
            bool(net.tls), net.tls_cert, net.tls_key, net.tls_client_ca,
            net.udp_peer_host, net.udp_peer_port)


def binding(m: Optional[MappingConfig], spec: ReplaySpec) -> Binding:
    """See the module docstring. Raises ConfigError (TLS files that can't be used)."""
    exists = m is not None
    if spec.bind:
        nets = parse_nets(spec.allowed)
        return Binding([spec.bind], lambda ip: ip_in_nets(ip, nets), None, spec.bind, False,
                       ("explicit", exists))
    if m is not None and _listens(m):
        net = m.network
        policy = AccessPolicy(net)
        ssl = server_ssl(net) if net.mode == "server" else None
        return Binding(netguard.listen_hosts(net), policy.allowed, ssl,
                       "*" if net.both_families else net.bind_ip, False,
                       ("mapping", _net_print(net)))
    return Binding(["127.0.0.1"], None, None, "127.0.0.1", True, ("local", exists))


def _fingerprint(m: Optional[MappingConfig], spec: ReplaySpec) -> tuple:
    if spec.bind:
        return ("explicit", m is not None)
    if m is not None and _listens(m):
        return ("mapping", _net_print(m.network))
    return ("local", m is not None)


# ---------------------------------------------------------------------------- the job
class _Client:
    __slots__ = ("writer", "peer", "sent", "position", "loops")

    def __init__(self, writer: asyncio.StreamWriter, peer: str) -> None:
        self.writer, self.peer = writer, peer
        self.sent = 0
        self.position: Optional[int] = None
        self.loops = 0

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.transport.abort()


class ReplayJob:
    """One replay: its port, clients and progress (see the module docstring)."""

    def __init__(self, manager: "ReplayManager", spec: ReplaySpec,
                 mapping: Optional[MappingConfig], user: str, *, name: str = "",
                 modbus_tcp: bool = False, index: Optional[ReplyIndex] = None,
                 span: tuple[Optional[int], Optional[int]] = (None, None)) -> None:
        """`mapping`: None for a deleted mapping's history (`name`: its label, `modbus_tcp`:
        it was a Modbus gateway)."""
        self.id = secrets.token_hex(8)
        self.manager = manager
        self.spec = spec
        self.mapping_id = spec.key[2:]
        self.name = mapping.name if mapping is not None else (name or self.mapping_id)
        self.deleted = mapping is None
        self.user = user
        self.folder = os.path.join(manager.state.history.folder, spec.key) if \
            getattr(manager.state, "history", None) is not None else ""
        self.index = index
        self.first_ns, self.end_ns = span
        self.recorded = {"requests": len(index) if index is not None else None,
                         "bytes": index.size if index is not None else None,
                         "truncated": bool(index is not None and index.truncated),
                         "first": index.first_ns if index is not None else span[0],
                         "last": index.last_ns if index is not None else span[1]}
        self.started = time.time()
        self.ended: Optional[float] = None
        self.why = ""                       # why it ended
        self.state = "starting"             # starting | running | ended
        self.port = 0
        self.address = ""
        self.clients: set[_Client] = set()
        self.served = 0                     # clients served in all
        self.sent = 0                       # bytes sent to clients
        self.answered = 0                   # reply mode: requests answered
        self.unmatched = 0                  # reply mode: bytes no request matched
        self.loops = 0                      # timed: plays finished
        self.reached: Optional[float] = None    # timed: the furthest a client got (0..1)
        self._server: Optional[netguard.Listener] = None
        self._task: Optional[asyncio.Task] = None
        self._idle_since = time.monotonic()
        self._deadline = time.monotonic() + spec.max_s
        self._end_lock = asyncio.Lock()
        if mapping is not None:
            modbus_tcp = mapping.kind == "net" and mapping.network.protocol == "modbus"
        self.modbus_tcp = modbus_tcp and spec.mode == "reply"
        self._unit_map = modbus_unit_map(mapping.options) if (
            self.modbus_tcp and mapping is not None) else {}
        self.binding = binding(mapping, spec)
        self.local = self.binding.local
        self._max_clients = CLIENTS_MAX if mapping is None or spec.bind else \
            max(1, min(int(mapping.network.max_connections or 1), CLIENTS_MAX))
        self._next: dict[Any, int] = collections.defaultdict(int)  # answers given

    # ---- life
    async def open(self) -> None:
        """Bind the port (raises ReplayRefused("port")) and begin watching for the end."""
        b = self.binding
        port = self.spec.port
        for attempt in range(5):
            try_port = port or (_free_port() if len(b.hosts) > 1 else 0)
            try:
                self._server = await netguard.start_server(
                    self._on_client, b.hosts, try_port, ssl=b.ssl, allowed=b.allowed,
                    log=self.manager.log)
                break
            except netguard.BindError as e:
                if port or attempt == 4:
                    raise ReplayRefused("port", _("The port can't be opened: {0}").format(
                        e)) from None
        assert self._server is not None  # noqa: S101 - (the loop breaks or raises)
        self.port = self._server.sockets[0].getsockname()[1]
        self.address = host_port(b.shown, self.port)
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
        self.index = None            # (a finished job keeps its summary only)
        self._next.clear()
        mapping_event(self.manager.state, self.mapping_id, "replay-end", user, job=self.id,
                      why=why, port=self.port, clients=self.served, bytes=self.sent)
        self.manager.ended(self, user)
        return True

    async def _watch(self) -> None:
        while self.state == "running":
            await asyncio.sleep(1.0)
            why = self._over()
            if why:
                await self.end(why)
                return

    def _over(self) -> str:
        """Why the job ends now ("" while it goes on)."""
        now = time.monotonic()
        if now >= self._deadline:
            return "time limit"
        if not self.clients and now - self._idle_since >= self.spec.idle_s:
            return "idle"
        cfg = self.manager.state.config
        m = cfg.get_mapping(self.mapping_id)
        if not self.deleted and m is None:
            return "mapping deleted"
        if _fingerprint(m, self.spec) != self.binding.fingerprint:
            return "mapping changed"
        for other in cfg.mappings:
            if other.enabled and other.kind == "net" and other.network.mode == "server" and \
                    other.network.port == self.port:
                return "port taken by a mapping"
        return ""

    # ---- clients
    async def _on_client(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        ip, port = netguard.peer_address(writer)
        label = netguard.client_label(ip, port)
        allowed = self.binding.allowed
        if self.state != "running" or len(self.clients) >= self._max_clients or (
                allowed is not None and not allowed(ip)):
            writer.close()
            return
        client = _Client(writer, label)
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
            got = self.progress(client)
            if got is not None:
                self.reached = max(self.reached or 0.0, got)
            if not self.clients:
                self._idle_since = time.monotonic()
            with contextlib.suppress(Exception):
                writer.close()

    def _write(self, client: _Client, data: bytes) -> None:
        client.writer.write(data)
        client.sent += len(data)
        self.sent += len(data)

    async def _play(self, client: _Client, reader: asyncio.StreamReader) -> None:
        gone = asyncio.ensure_future(_discard(reader))  # (what it sends is dropped)
        loop = asyncio.get_running_loop()
        speed = self.spec.speed
        try:
            while True:
                start = loop.time()
                first: Optional[int] = None
                pending = 0
                stream = _Stream(self.folder, self.spec)
                try:
                    async for batch in stream.batches():
                        for ts, data in batch:
                            if gone.done() or client.writer.is_closing():
                                return
                            if first is None:
                                first = ts
                            if speed:
                                wait = start + max(0, ts - first) / 1e9 / speed - loop.time()
                                if wait > 0.0005:
                                    if pending:
                                        await client.writer.drain()
                                        pending = 0
                                    if await _wait_or_gone(gone, wait):
                                        return
                            self._write(client, data)
                            client.position = ts
                            pending += len(data)
                            if pending >= YIELD_BYTES:  # (always yields, and backpressure)
                                await client.writer.drain()
                                await asyncio.sleep(0)
                                pending = 0
                        await client.writer.drain()
                        await asyncio.sleep(0)
                        pending = 0
                finally:
                    await asyncio.to_thread(stream.close)
                client.loops += 1
                self.loops += 1
                self.reached = 1.0
                if not self.spec.loop:
                    break
                if await _wait_or_gone(gone, max(0.0, start + LOOP_PASS_MIN_S - loop.time())):
                    return
            await gone  # played: the connection stays until the client closes it
        finally:
            gone.cancel()
            with contextlib.suppress(BaseException):
                await gone

    async def _answer(self, client: _Client, reader: asyncio.StreamReader) -> None:
        index = self.index
        if index is None:
            return
        buf = bytearray()
        unmatched = 0
        while True:
            final = False
            try:
                data = await asyncio.wait_for(reader.read(CHUNK),
                                              REQUEST_GAP_S if buf else None)
            except asyncio.TimeoutError:
                data, final = b"", True   # (what waits for more is taken as it is)
            else:
                if not data:
                    return
            buf += data
            i, n = 0, len(buf)
            while i < n:
                if index.first_bytes is None or not index.first_bytes.match(buf, i):
                    j = index.skip_to(buf, i)   # (a run no request starts in: one step)
                    unmatched += j - i
                    i = j
                    continue
                req = index.at(buf, i)
                # what is left may still grow into a longer request (only the last
                # `longest` bytes can: what is copied here is bounded by REQUEST_MAX)
                longer = not final and n - i < index.longest and \
                    index.could_start(bytes(buf[i:]))
                if req is not None and not longer:
                    self._write(client, self._pick(req))
                    self.answered += 1
                    i += len(req)
                    continue
                if longer:
                    break  # (more of it may come: REQUEST_GAP_S)
                i += 1
                unmatched += 1
            del buf[:i]
            self.unmatched += unmatched
            if unmatched >= UNMATCHED_MAX:
                return  # (a client that sends what was never recorded is let go)
            await client.writer.drain()
            await asyncio.sleep(0)

    async def _answer_modbus(self, client: _Client, reader: asyncio.StreamReader) -> None:
        index = self.index
        if index is None:
            return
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
                key = (unit, pdu)
                if key not in index.answers:
                    key = (self._unit_map.get(unit, unit), pdu)
                if key in index.answers:
                    rpdu = self._pick(key)
                    self.answered += 1
                else:
                    rpdu = modbus.exception_pdu(pdu[0] if pdu else 0,
                                                modbus.GATEWAY_TARGET_FAILED)
                    self.unmatched += len(pdu)
                self._write(client, modbus.build_tcp_adu(txn, unit, rpdu))
            await client.writer.drain()
            await asyncio.sleep(0)

    def _pick(self, key: Any) -> bytes:
        """The next recorded answer to a request (round and round)."""
        answers = self.index.answers[key] if self.index is not None else [b""]
        i = self._next[key] % len(answers)
        self._next[key] = i + 1
        return answers[i]

    # ---- what the pages and the REST API show
    def progress(self, client: _Client) -> Optional[float]:
        if self.spec.mode != "timed":
            return None
        first, end = self.first_ns, self.end_ns
        if client.position is None or first is None:
            return 0.0
        if not end or end <= first:
            return 1.0
        return max(0.0, min(1.0, (client.position - first) / (end - first)))

    def to_dict(self, content: bool = True) -> dict[str, Any]:
        """The job as JSON; without `content` (a viewer) no port or address (the port gives
        the recorded traffic to whoever may connect)."""
        s = self.spec
        clients = list(self.clients)
        progs = [self.progress(c) for c in clients]
        players = [{"peer": c.peer, "sent": c.sent, "loops": c.loops,
                    "progress": p} for c, p in zip(clients, progs, strict=True)]
        out = {"id": self.id, "kind": "replay", "line": s.key, "mapping_id": self.mapping_id,
               "deleted": self.deleted, "name": self.name, "state": self.state,
               "why": self.why, "user": self.user, "mode": s.mode, "speed": s.speed,
               "loop": s.loop, "from": s.from_ns, "to": s.to_ns, "session": s.session,
               "port": self.port, "address": self.address, "local": self.local,
               "explicit": bool(s.bind), "modbus_tcp": self.modbus_tcp,
               "started": self.started, "ended": self.ended,
               "closes_at": None if self.state == "ended" else self.started + s.max_s,
               "idle_s": s.idle_s, "clients": len(self.clients), "served": self.served,
               "sent": self.sent, "answered": self.answered, "unmatched": self.unmatched,
               "loops": self.loops, "players": players, "recorded": dict(self.recorded),
               "progress": max((x for x in [*progs, self.reached] if x is not None),
                               default=0.0) if s.mode == "timed" else None}
        if not content:
            out.update(port=None, address=None, players=[
                {k: v for k, v in p.items() if k != "peer"} for p in players])
        return out


async def _discard(reader: asyncio.StreamReader) -> None:
    while await reader.read(CHUNK):
        pass


async def _wait_or_gone(gone: asyncio.Future, seconds: float) -> bool:
    """Wait `seconds` (also 0: a yield); True when the client left meanwhile."""
    if gone.done():
        return True
    done, _pending = await asyncio.wait({gone}, timeout=seconds)
    return bool(done)


def _free_port() -> int:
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


def _gone_line(folder: str) -> tuple[str, bool]:
    """A deleted mapping's history: its label (manifest.json), and whether it was a Modbus
    gateway (its sessions were Modbus/TCP masters). Blocking."""
    with HistoryReader(folder) as reader:
        label = str((reader.manifest() or {}).get("label") or "")
        kinds = {s.get("kind") for s in reader.session_table().values()}
    return label, "modbus-tcp" in kinds


# ---------------------------------------------------------------------------- the manager
class ReplayManager:
    """The replays of an AppState (state.replays); see the module docstring."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.jobs: dict[str, ReplayJob] = {}
        self.finished: collections.deque = collections.deque(maxlen=FINISHED_KEPT)
        self._starting = 0      # starts under way (they hold a place under REPLAYS_MAX)

    def log(self, msg: str) -> None:
        self.state.log(f"replay: {msg}")

    def running(self) -> list[ReplayJob]:
        return [j for j in self.jobs.values() if j.state != "ended"]

    def get(self, jid: str) -> Optional[ReplayJob]:
        job = self.jobs.get(jid)
        if job is not None:
            return job
        return next((j for j in self.finished if j.id == jid), None)

    def list(self, key: Optional[str] = None, content: bool = True) -> list[dict[str, Any]]:
        """The jobs running and the last FINISHED_KEPT finished, newest first."""
        jobs = list(self.jobs.values()) + [j for j in self.finished if j.id not in self.jobs]
        return [j.to_dict(content) for j in sorted(jobs, key=lambda j: -j.started)
                if key is None or j.spec.key == key]

    def _mapping(self, key: str) -> Optional[MappingConfig]:
        """The mapping of a line key; None for a deleted mapping's history (still on disk).
        Raises ReplayRefused for a key that is no mapping's, or has no history."""
        if not key.startswith("m-"):
            raise ReplayRefused("invalid", _("Only the history of a mapping can be replayed "
                                             "as a virtual device."))
        m = self.state.config.get_mapping(key[2:])
        if m is None and not self.state.history.exists(key):
            raise ReplayRefused("not_found", _("There is no mapping with the traffic history "
                                               "key {0}.").format(key))
        return m

    def _check_port(self, port: int, hosts: Sequence[str]) -> None:
        """A port asked for: not one of ser2netweb's own listeners (the web UI, a port pool,
        a CAN bus's services), nor another mapping's or replay's."""
        if not port:
            return
        cfg = self.state.config
        _ip, ui_port, _tls = self.state.admin_serving()
        if port == ui_port:
            raise ReplayRefused("port", _("Port {0} is the web UI's.").format(port))
        for host in hosts:
            probe_m = MappingConfig.from_dict({"name": "replay", "network": {
                "mode": "server", "bind_ip": host, "port": port}})
            if clash := cfg.own_port_conflict(probe_m):
                raise ReplayRefused("port", clash)
        for other in cfg.mappings:
            if other.kind == "net" and other.network.listens and other.network.port == port:
                raise ReplayRefused("port", _("Port {0} is the port of the mapping “{1}”.")
                                    .format(port, other.name))
        for job in self.running():
            if job.port == port:
                raise ReplayRefused("port", _("Port {0} is taken by another replay.")
                                    .format(port))

    async def start(self, spec: ReplaySpec, *, user: str = "", ip: str = "local",
                    admin: bool = False) -> ReplayJob:
        """Prepare what to play, open the port, record it. Raises ReplayRefused. `admin`:
        the caller may give an explicit bind address (spec.bind)."""
        if spec.bind and not admin:
            raise ReplayRefused("forbidden", _("Only an admin may give a replay its own bind "
                                               "address and allowed client IPs."))
        m = self._mapping(spec.key)
        # (a place under the limit, taken before the first await: starts at once can't
        # all pass the check)
        if len(self.running()) + self._starting >= REPLAYS_MAX:
            raise ReplayRefused("busy", _("{0} replays are running already: stop one "
                                          "first.").format(REPLAYS_MAX))
        self._starting += 1
        try:
            return await self._start(spec, m, user, ip)
        finally:
            self._starting -= 1

    async def _start(self, spec: ReplaySpec, m: Optional[MappingConfig], user: str,
                     ip: str) -> ReplayJob:
        try:
            hosts = binding(m, spec).hosts
        except ConfigError as e:  # (its TLS files)
            raise ReplayRefused("port", str(e)) from None
        self._check_port(spec.port, hosts)
        folder = os.path.join(self.state.history.folder, spec.key)
        flush = getattr(line_of(self.state, spec.key), "flush", None)
        if flush is not None:  # (the traffic its capture points hold)
            flush()
        store = self.state.history.store(spec.key)
        if store is not None:  # (what it collected in the last second too)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.wrap_future(store.flush()), 10)
        label, was_modbus = "", False
        try:
            if m is None:
                label, was_modbus = await asyncio.to_thread(_gone_line, folder)
            modbus_tcp = was_modbus if m is None else (
                m.kind == "net" and m.network.protocol == "modbus")
            index: Optional[ReplyIndex] = None
            span: tuple[Optional[int], Optional[int]] = (None, None)
            if spec.mode == "reply":
                index = await asyncio.to_thread(ReplyIndex(modbus_tcp).build, folder, spec)
                empty = not index.answers
            else:
                span = await asyncio.to_thread(probe, folder, spec)
                empty = span[0] is None
        except OSError as e:
            raise ReplayRefused("empty", _("The history can't be read: {0}").format(e)) \
                from None
        if empty:
            raise ReplayRefused("empty", _("Nothing to replay: the history has no traffic of "
                                           "the device side there."))
        try:
            job = ReplayJob(self, spec, m, user, name=label, modbus_tcp=modbus_tcp,
                            index=index, span=span)
        except ConfigError as e:  # (its TLS files)
            raise ReplayRefused("port", str(e)) from None
        await job.open()
        self.jobs[job.id] = job
        what = (f"{job.name} ({spec.key}{', deleted' if job.deleted else ''}): {spec.mode}, "
                f"on {job.address}"
                + (f", allowed {', '.join(spec.allowed)}" if spec.bind else "")
                + (f", session {spec.session}" if spec.session is not None else ""))
        self.log(f"started {job.id}: {what}" + (f" by {user}" if user else ""))
        self.state.audit(ip, "replay_start", what, user=user)
        mapping_event(self.state, job.mapping_id, "replay-start", user, job=job.id,
                      mode=spec.mode, speed=spec.speed, loop=spec.loop, port=job.port,
                      address=job.address, local=job.local, session=spec.session,
                      from_ns=spec.from_ns, to_ns=spec.to_ns, requests=job.recorded["requests"],
                      truncated=job.recorded["truncated"])
        return job

    async def stop(self, jid: str, *, user: str = "", ip: str = "local") -> Optional[ReplayJob]:
        """Stop a replay (None: no such job); one that ended already is left as it is."""
        job = self.get(jid)
        if job is None:
            return None
        if await job.end("stopped", user):
            self.state.audit(ip, "replay_stop", f"{job.name} ({job.spec.key}): "
                             f"{job.address}", user=user)
        return job

    def ended(self, job: ReplayJob, user: str) -> None:
        """A job's end (ReplayJob.end): kept in the finished list (its summary)."""
        self.jobs.pop(job.id, None)
        self.finished.append(job)
        self.log(f"ended {job.id} ({job.name}, {job.address}): {job.why}")
        if job.why not in ("stopped", "shutdown"):
            self.state.audit("local", "replay_end", f"{job.name} ({job.spec.key}): "
                             f"{job.address}, {job.why}")

    async def close(self) -> None:
        """At shutdown: every replay ends."""
        await asyncio.gather(*(j.end("shutdown") for j in self.running()),
                             return_exceptions=True)


__all__ = ["MODES", "REPLAYS_MAX", "REPLAY_MAX_S", "ReplayJob", "ReplayManager",
           "ReplayRefused", "ReplaySpec", "ReplyIndex", "binding", "parse_time", "probe"]
