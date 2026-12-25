"""The socketcand protocol on TCP (default port 29536), as python-can's socketcand interface,
SavvyCAN and other socketcand clients speak it: `< command args >` both ways.

  < hi >                          the greeting, alone in its segment
  < open BUS >  -> < ok >         BUS: the bus's name, its adapter's channel (can0) or its id
  < rawmode >   -> < ok >         every frame: < frame ID sec.usec HEX >, an error frame
                                  < error CLASS sec.usec >, on a CAN FD bus a CAN FD frame
                                  < fdframe ID FLAGS sec.usec HEX >; sending:
                                  < send ID DLC B0 B1 .. > and < fdsend ID FLAGS LEN B0 .. >
  < bcmmode >   -> < ok >         (the mode after open) < add s us ID DLC B.. > (cyclic),
                                  < update ID DLC B.. >, < delete ID >, < send ID DLC B.. >,
                                  < filter s us ID DLC MASK.. >, < subscribe s us ID >,
                                  < unsubscribe ID >; frames: < frame ID sec.usec B0 B1 .. >
  < controlmode > -> < ok >       < statistics MS > -> < stat RBYTES RPACKETS TBYTES TPACKETS >
                                  every MS (0: off)
  < isotpmode > -> < ok >         < isotpconf TX RX FLAGS BS STMIN [WFTMAX TXPAD RXPAD EXT
                                  RXEXT] >, < sendpdu HEX >; PDUs: < pdu sec.usec HEX >;
                                  while ISOTP_QUEUE PDUs wait to go out, what the client
                                  sends is not read (socketcand's write() blocks the same)
  < echo >      -> < echo >

What the reference (linux-can/socketcand) does is kept where clients rely on it: an
identifier of 8 hex digits is a 29-bit one (SavvyCAN also sets bit 31; a shorter one is an
11-bit one, padded or not), identifiers are written %03X / %08X, a frame without data
keeps the double space before ">" (python-can splits on it), the cyclic jobs and filters of
BCM mode live with the mode (and end when the client leaves it). The bus is shared, so
< BUS B .. > and < BUS C .. > (bit timing, controller modes) are refused with an error.

python-can up to 4.6.1 reads the greeting and each < ok > with one recv() and compares it
whole: each goes out in a segment of its own (TCP_NODELAY), and frames wait HOLD_S after the
ok of < rawmode > (they are held, not dropped).

A refusal is answered < error TEXT >; in raw mode as < error 000 sec.usec TEXT >, which
python-can reads as an error frame (its parser takes the second word for a time stamp).
Timers of BCM mode are the hub's periodic jobs (not the kernel's CAN_BCM)."""
from __future__ import annotations

import asyncio
import contextlib
import socket
import string
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, ClassVar, Optional
from xml.sax.saxutils import quoteattr

from ...asyncwait import wait_for
from ..decode.isotp import CF, FC, FF, SF, FS_CTS, FS_OVFLW, FS_WAIT, IsoTpDecoder, stmin_ns
from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK,
                     F_BRS, F_ESI, F_FD, FD_LENGTHS, Frame, TxRequest)
from ..hub import HubError
from .base import NOTHING, TcpClient, TcpService, exact_filter, ts_text

HOLD_S = 0.25            # frames wait this long after the ok of < rawmode >
MAX_COMMAND = 9000       # the longest command (< sendpdu > of 4095 bytes in hex)
RX_OPS_MAX = 256         # BCM filters / subscriptions per client
JOBS_MAX = 256           # BCM cyclic frames per client
STAT_MIN_MS = 100        # the shortest statistics interval
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04   # struct canfd_frame.flags
BEACON_PORT = 42000
BEACON_S = 3.0
_HEX = frozenset(string.hexdigits)
MODES = ("rawmode", "bcmmode", "controlmode", "isotpmode")
KNOWN = frozenset(("open", "echo", "send", "fdsend", "add", "update", "delete", "filter",
                   "muxfilter", "subscribe", "unsubscribe", "statistics", "isotpconf",
                   "sendpdu") + MODES)

# ISO-TP (linux/can/isotp.h)
ISOTP_LISTEN_MODE, ISOTP_EXTEND_ADDR, ISOTP_TX_PADDING = 0x001, 0x002, 0x004
ISOTP_RX_PADDING, ISOTP_FORCE_TXSTMIN, ISOTP_RX_EXT_ADDR = 0x008, 0x080, 0x200
ISOTP_PAD = 0xCC         # the kernel's default padding byte
ISOTP_MAX = 4095         # the longest PDU (12-bit length of a classic first frame)
N_BS_S = 1.0             # a flow control may take this long
ISOTP_QUEUE = 16         # PDUs that may wait to go out; then the client's input waits too
WAITS_MAX = 16           # flow control WAITs in a row a transfer takes
ISOTP_AHEAD = 32         # consecutive frames handed to the hub ahead of their results ...
ISOTP_AHEAD_NS = 20_000_000   # ... with a gap (STmin): only this much of the transfer (2 at least)


class SyntaxProblem(ValueError):
    """A command this service can't read (its text is the reply)."""


def parse_can_id(text: str) -> int:
    """An identifier as socketcand clients write it: hex; 8 digits (SavvyCAN with bit 31
    set) or a value above 7FF is a 29-bit one."""
    if not 1 <= len(text) <= 8 or not set(text) <= _HEX:
        raise SyntaxProblem(f"not an identifier: {text}")
    value = int(text, 16)
    if len(text) == 8 or value > CAN_SFF_MASK:
        return (value & CAN_EFF_MASK) | CAN_EFF_FLAG
    return value


def parse_bytes(words: list[str]) -> bytes:
    out = bytearray()
    for w in words:
        if not 1 <= len(w) <= 2 or not set(w) <= _HEX:
            raise SyntaxProblem(f"not a data byte: {w}")
        out.append(int(w, 16))
    return bytes(out)


def parse_number(text: str, base: int = 10, high: int = 0xFFFFFFFF) -> int:
    try:
        value = int(text, base)
    except ValueError:
        raise SyntaxProblem(f"not a number: {text}") from None
    if not 0 <= value <= high or not text.isascii() or not text.isalnum():
        raise SyntaxProblem(f"out of range: {text}")
    return value


def id_text(can_id: int) -> str:
    if can_id & CAN_EFF_FLAG:
        return f"{can_id & CAN_EFF_MASK:08X}"
    return f"{can_id & CAN_SFF_MASK:03X}"


def raw_line(f: Frame) -> str:
    """A frame as raw mode writes it ("" for a remote request: socketcand has none)."""
    if f.can_id & CAN_ERR_FLAG:
        return f"< error {f.can_id & CAN_EFF_MASK:03X} {ts_text(f.ts)} >"
    if f.can_id & CAN_RTR_FLAG:
        return ""
    if f.flags & F_FD:
        flags = CANFD_FDF | (CANFD_BRS if f.flags & F_BRS else 0) | \
            (CANFD_ESI if f.flags & F_ESI else 0)
        return f"< fdframe {id_text(f.can_id)} {flags:X} {ts_text(f.ts)} {f.data.hex().upper()} >"
    return f"< frame {id_text(f.can_id)} {ts_text(f.ts)} {f.data.hex().upper()} >"


def bcm_line(f: Frame) -> str:
    """A frame as BCM mode writes it: its data bytes each followed by a space."""
    data = "".join(f"{b:02X} " for b in f.data)
    return f"< frame {id_text(f.can_id)} {ts_text(f.ts)} {data}>"


@dataclass
class _RxOp:
    """A BCM filter (content: mask) or subscription (mask None), with its throttle."""
    can_id: int
    interval_ns: int
    mask: Optional[bytes]
    last: Optional[bytes] = None
    sent_ns: int = 0
    pending: Optional[Frame] = None
    timer: Optional[asyncio.TimerHandle] = None


class SocketcandClient(TcpClient):
    want_errors = False
    start_filters = NOTHING

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.mode = "nobus"        # nobus | bcm | raw | control | isotp
        self.bus_name = ""
        self._buf = bytearray()
        self._hold_until = 0.0
        self._jobs: dict[int, str] = {}         # identifier -> the hub's periodic job
        self._rx_ops: dict[int, _RxOp] = {}
        self._stats_task: Optional[asyncio.Task[None]] = None
        self._isotp: Optional[_IsoTp] = None

    async def started(self) -> None:
        self.send(b"< hi >")
        await self.writer.drain()

    def details(self) -> dict[str, Any]:
        return {"mode": self.mode, "bus": self.bus_name, "jobs": len(self._jobs),
                "subscriptions": len(self._rx_ops)}

    # ------------------------------------------------------------------ input
    def received(self, data: bytes) -> None:
        buf = self._buf
        buf += data
        while buf and not self.closing:
            start = buf.find(b"<")
            if start < 0:
                buf.clear()
                break
            end = buf.find(b">", start)
            if end < 0:
                if start:
                    del buf[:start]
                if len(buf) > MAX_COMMAND:
                    buf.clear()
                    self.bad("command too long")
                break
            text = buf[start + 1:end].decode("ascii", "replace")
            del buf[:end + 1]
            try:
                self.command(text.strip())
            except SyntaxProblem as e:
                self.bad(str(e))
            except HubError as e:
                self.error_seen()
                self.reply_error(e.code)

    def command(self, text: str) -> None:
        words = text.split()
        if not words:
            raise SyntaxProblem("unknown command")
        cmd = words[0]
        if cmd == "echo":
            self.send(b"< echo >")
            return
        if cmd not in KNOWN and len(words) >= 2 and words[1] in ("B", "C"):
            raise SyntaxProblem("the bus is shared: its bit timing and modes are set in "
                                "ser2netweb")
        if self.mode == "nobus":
            if cmd != "open":
                raise SyntaxProblem("unknown command")
            self._open(text[4:].strip())
            return
        if cmd in MODES:
            self.set_mode(cmd[:-4])
            return
        # (only the commands' own methods: _<mode>_<command>)
        handler = getattr(self, f"_{self.mode}_{cmd}", None) if cmd in KNOWN else None
        if handler is None:
            raise SyntaxProblem("a bus is open already" if cmd == "open" else "unknown command")
        handler(words[1:])

    def bad(self, text: str) -> None:
        self.error_seen()
        self.service.log_often(f"client {self.peer}: {text}")
        self.reply_error(text)

    def reply_error(self, text: str) -> None:
        if self.mode == "raw":
            self.send(f"< error 000 {ts_text(time.time_ns())} {text} >".encode("ascii", "replace"))
        else:
            self.send(f"< error {text} >".encode("ascii", "replace"))

    # ------------------------------------------------------------------ modes
    def _open(self, name: str) -> None:
        hub = self.service.hub
        if hub is None:
            raise SyntaxProblem("could not open bus")
        bus = hub.bus
        names = [n for n in (bus.name, bus.adapter.channel, hub.link().name, bus.id) if n]
        if name not in names and name.lower() not in [n.lower() for n in names]:
            raise SyntaxProblem("could not open bus")
        self.bus_name = name
        self.mode = "bcm"
        self.send(b"< ok >")

    def set_mode(self, mode: str) -> None:
        if self.mode == "bcm" and mode != "bcm":
            self._bcm_clear()
        if self.mode == "control" and mode != "control":
            self._stats_stop()
        if self.mode == "isotp" and mode != "isotp":
            self._isotp_stop()
        self.mode = mode
        if mode == "raw":
            self.subscribe((), want_errors=True)
            self._hold_until = time.monotonic() + HOLD_S
        elif mode == "bcm":
            self._bcm_filters()
        else:
            self.subscribe(NOTHING, want_errors=False)
        self.send(b"< ok >")

    # ------------------------------------------------------------------ raw mode
    def _raw_send(self, args: list[str]) -> None:
        self._send_frame(*self._frame(args))

    def _raw_fdsend(self, args: list[str]) -> None:
        if len(args) < 3:
            raise SyntaxProblem("syntax error in fdsend command")
        can_id = parse_can_id(args[0])
        flags = parse_number(args[1], 16, 0xFF)
        length = parse_number(args[2], 10, 64)
        data = parse_bytes(args[3:])
        if length not in FD_LENGTHS or len(data) != length:
            raise SyntaxProblem("syntax error in fdsend command")
        self._send_frame(can_id, data, F_FD | (F_BRS if flags & CANFD_BRS else 0))

    def _frame(self, args: list[str]) -> tuple[int, bytes, int]:
        if len(args) < 2:
            raise SyntaxProblem("syntax error in send command")
        can_id = parse_can_id(args[0])
        dlc = parse_number(args[1], 10, 8)
        data = parse_bytes(args[2:])
        if len(data) != dlc:
            raise SyntaxProblem("syntax error in send command")
        return can_id, data, 0

    def _send_frame(self, can_id: int, data: bytes, flags: int) -> None:
        code = self.submit([TxRequest(0, can_id, flags, len(data), data, 0, 0)])[0]
        if code != "queued":
            self.reply_error(code)

    async def before_frames(self) -> None:
        wait = self._hold_until - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    async def before_read(self) -> None:
        iso = self._isotp
        if iso is not None:
            await iso.room()

    def frames(self, batch: list[Frame]) -> bytes:
        mode = self.mode
        if mode == "raw":
            lines = [line for line in map(raw_line, batch) if line]
            self.count_out(len(lines))
            return "".join(lines).encode("ascii")
        if mode == "bcm" and self._rx_ops:
            lines = [line for line in map(self._bcm_frame, batch) if line]
            self.count_out(len(lines))
            return "".join(lines).encode("ascii")
        if mode == "isotp" and self._isotp is not None:
            for f in batch:
                self._isotp.on_frame(f)
        return b""

    # ------------------------------------------------------------------ BCM mode
    def _bcm_send(self, args: list[str]) -> None:
        self._send_frame(*self._frame(args))

    def _bcm_add(self, args: list[str]) -> None:
        if len(args) < 4:
            raise SyntaxProblem("syntax error in add command")
        period = self._interval(args[0], args[1])
        can_id, data, _flags = self._frame(args[2:])
        hub = self.service.hub
        old = self._jobs.pop(can_id, None)
        if old is not None:
            hub.periodic_remove(self.session, old)
        elif len(self._jobs) >= JOBS_MAX:
            raise SyntaxProblem(f"at most {JOBS_MAX} cyclic frames")
        request = TxRequest(0, can_id, 0, len(data), data, 0, 0)
        self._jobs[can_id] = hub.periodic_add(self.session, request, period)

    def _bcm_update(self, args: list[str]) -> None:
        can_id, data, _flags = self._frame(args)
        job = self._jobs.get(can_id)
        if job is not None:
            request = TxRequest(0, can_id, 0, len(data), data, 0, 0)
            self.service.hub.periodic_update(self.session, job, request)

    def _bcm_delete(self, args: list[str]) -> None:
        if len(args) != 1:
            raise SyntaxProblem("syntax error in delete command")
        job = self._jobs.pop(parse_can_id(args[0]), None)
        if job is not None:
            self.service.hub.periodic_remove(self.session, job)

    def _bcm_filter(self, args: list[str]) -> None:
        if len(args) < 4:
            raise SyntaxProblem("syntax error in filter command")
        interval = self._interval(args[0], args[1], allow_zero=True)
        can_id, mask, _flags = self._frame(args[2:])
        self._rx_op(_RxOp(can_id, interval, mask.ljust(8, b"\x00")))

    def _bcm_subscribe(self, args: list[str]) -> None:
        if len(args) != 3:
            raise SyntaxProblem("syntax error in subscribe command")
        interval = self._interval(args[0], args[1], allow_zero=True)
        self._rx_op(_RxOp(parse_can_id(args[2]), interval, None))

    def _bcm_unsubscribe(self, args: list[str]) -> None:
        if len(args) != 1:
            raise SyntaxProblem("syntax error in unsubscribe command")
        op = self._rx_ops.pop(parse_can_id(args[0]), None)
        if op is not None:
            if op.timer is not None:
                op.timer.cancel()
            self._bcm_filters()

    def _bcm_muxfilter(self, args: list[str]) -> None:
        raise SyntaxProblem("muxfilter is not supported")

    @staticmethod
    def _interval(sec: str, usec: str, allow_zero: bool = False) -> int:
        ns = parse_number(sec, 10, 86400) * 1_000_000_000 + parse_number(usec, 10) * 1000
        if not allow_zero and not ns:
            raise SyntaxProblem("the interval must not be 0")
        return ns

    def _rx_op(self, op: _RxOp) -> None:
        old = self._rx_ops.get(op.can_id)
        if old is None and len(self._rx_ops) >= RX_OPS_MAX:
            raise SyntaxProblem(f"at most {RX_OPS_MAX} filters")
        if old is not None and old.timer is not None:
            old.timer.cancel()
        self._rx_ops[op.can_id] = op
        self._bcm_filters()

    def _bcm_filters(self) -> None:
        filters = tuple(exact_filter(can_id) for can_id in self._rx_ops) or NOTHING
        self.subscribe(filters, want_errors=False)

    def _bcm_frame(self, f: Frame) -> str:
        """What a frame makes a filter or subscription send now ("" also when it is
        held by the throttle, or changed nothing a filter looks at)."""
        if f.can_id & (CAN_RTR_FLAG | CAN_ERR_FLAG) or f.flags & F_FD:
            return ""
        op = self._rx_ops.get(f.can_id)
        if op is None:
            return ""
        if op.mask is not None:
            data = f.data.ljust(8, b"\x00")
            masked = bytes(a & b for a, b in zip(data[:8], op.mask[:8], strict=True))
            if op.last is not None and masked == op.last:
                return ""
            op.last = masked
        now = time.monotonic_ns()
        if not op.interval_ns or now - op.sent_ns >= op.interval_ns:
            op.sent_ns = now
            return bcm_line(f)
        op.pending = f
        if op.timer is None:
            delay = (op.sent_ns + op.interval_ns - now) / 1e9
            op.timer = asyncio.get_running_loop().call_later(delay, self._throttled, op)
        return ""

    def _throttled(self, op: _RxOp) -> None:
        op.timer = None
        f, op.pending = op.pending, None
        if f is not None and self._rx_ops.get(op.can_id) is op and self.mode == "bcm":
            op.sent_ns = time.monotonic_ns()
            self.count_out(1)
            self.send(bcm_line(f).encode("ascii"))

    def _bcm_clear(self) -> None:
        hub = self.service.hub
        for job in self._jobs.values():
            if hub is not None:
                with contextlib.suppress(HubError):
                    hub.periodic_remove(self.session, job)
        self._jobs.clear()
        for op in self._rx_ops.values():
            if op.timer is not None:
                op.timer.cancel()
        self._rx_ops.clear()

    # ------------------------------------------------------------------ control mode
    def _control_statistics(self, args: list[str]) -> None:
        if len(args) != 1:
            raise SyntaxProblem("syntax error in statistics command")
        ms = parse_number(args[0], 10, 86_400_000)
        self._stats_stop()
        if ms:
            self._stats_task = asyncio.get_running_loop().create_task(
                self._stats(max(STAT_MIN_MS, ms) / 1000))

    async def _stats(self, interval: float) -> None:
        while not self.closing:
            await asyncio.sleep(interval)
            hub = self.service.hub
            if hub is None:
                return
            t = hub.snapshot()["totals"]
            self.send(f"< stat {t.get('rx_bytes', 0)} {t['rx']} {t.get('tx_bytes', 0)} "
                      f"{t['tx']} >".encode("ascii"))

    def _stats_stop(self) -> None:
        task, self._stats_task = self._stats_task, None
        if task is not None:
            task.cancel()

    # ------------------------------------------------------------------ ISO-TP mode
    def _isotp_isotpconf(self, args: list[str]) -> None:
        if len(args) < 5:
            raise SyntaxProblem("syntax error in isotpconf command")
        tx_id, rx_id = parse_can_id(args[0]), parse_can_id(args[1])
        flags = parse_number(args[2], 16)
        bs = parse_number(args[3], 10, 255)
        stmin = parse_number(args[4], 16, 255)
        rest = [parse_number(a, 16 if i else 10, 255) for i, a in enumerate(args[5:10])]
        if ((flags & ISOTP_RX_EXT_ADDR and len(args) < 10)
                or (flags & ISOTP_EXTEND_ADDR and len(args) < 9)
                or (flags & ISOTP_RX_PADDING and len(args) < 8)
                or (flags & ISOTP_TX_PADDING and len(args) < 7)):
            raise SyntaxProblem("syntax error in isotpconf command")
        rest += [0] * (5 - len(rest))
        wftmax, txpad, _rxpad, ext, rx_ext = rest
        self._isotp_stop()
        self._isotp = _IsoTp(self, tx_id, rx_id, flags, bs, stmin, wftmax,
                             txpad if len(args) > 6 else ISOTP_PAD, ext,
                             rx_ext if flags & ISOTP_RX_EXT_ADDR else ext)
        self.subscribe((exact_filter(rx_id),), want_errors=False)

    def _isotp_sendpdu(self, args: list[str]) -> None:
        if self._isotp is None:
            raise SyntaxProblem("no isotpconf yet")
        text = args[0] if len(args) == 1 else ""
        if not text or len(text) % 2 or not set(text) <= _HEX:
            raise SyntaxProblem("sendpdu: not an even number of hex digits")
        if len(text) // 2 > ISOTP_MAX:
            raise SyntaxProblem(f"sendpdu: at most {ISOTP_MAX} bytes")
        self._isotp.send(bytes.fromhex(text))

    def _isotp_stop(self) -> None:
        iso, self._isotp = self._isotp, None
        if iso is not None:
            iso.stop()

    def tx_result(self, info: dict[str, Any]) -> None:
        super().tx_result(info)
        if self._isotp is not None:
            self._isotp.on_tx(info)

    def max_age_ns(self) -> int:
        """How long a frame may wait to be sent (the bus's tx.max_age_ms)."""
        hub = self.service.hub
        return max(1, hub.bus.tx.max_age_ms if hub is not None else 1) * 1_000_000

    def rate_limit(self) -> int:
        """The frames a second the bus takes from this client (tx.rate_limit; 0: any)."""
        hub = self.service.hub
        return max(0, hub.bus.tx.rate_limit) if hub is not None else 0

    def stopped(self) -> None:
        if self.mode == "bcm":
            self._bcm_clear()
        self._stats_stop()
        self._isotp_stop()


class _IsoTp:
    """One ISO-TP connection of a client (socketcand's isotpmode): PDUs it sends go out as
    single / first + consecutive frames paced by the receiver's flow control (STmin as the
    gap the hub keeps between frames of the session). The consecutive frames are handed to
    the hub a few at a time, as the results of those before them come (on_tx): a long
    transfer doesn't wait in the hub past a frame's maximum age, and the wait for a flow
    control starts when the frame it answers is on the bus. Frames above the bus's rate
    limit are handed over once it takes them again (_hand_over). A frame that was not sent
    ends the transfer, with an error for the client. Frames from the other end are put
    together by decode.isotp.IsoTpDecoder, with a flow control from here after each first
    frame and block. At most ISOTP_QUEUE PDUs wait (room()): a client that sends faster
    than the bus takes them is held back by TCP, not kept in memory."""

    def __init__(self, client: SocketcandClient, tx_id: int, rx_id: int, flags: int, bs: int,
                 stmin: int, wftmax: int, txpad: int, ext: int, rx_ext: int) -> None:
        self.client = client
        self.tx_id, self.rx_id = tx_id, rx_id
        self.flags = flags
        self.bs, self.stmin, self.wftmax = bs, stmin, wftmax
        self.txpad = txpad
        extended = bool(flags & ISOTP_EXTEND_ADDR)
        self.prefix = bytes([ext]) if extended else b""
        self.rx_addr: Optional[int] = rx_ext if extended else None
        pair: tuple[int, ...] = (rx_id, tx_id, rx_ext, ext) if extended else (rx_id, tx_id)
        self.decoder = IsoTpDecoder((pair,), max_length=ISOTP_MAX)
        self.queue: deque[bytes] = deque()
        self._room = asyncio.Event()
        self._room.set()
        self._task: Optional[asyncio.Task[None]] = None
        self._fc: Optional[asyncio.Future[tuple[int, int, int]]] = None
        self._open: set[int] = set()         # frames of the PDU in the hub, no result yet
        self._failed = ""                    # why one of them was not sent
        self._progress = asyncio.Event()
        # once the rate limit has refused a frame: how many it surely takes, as of when
        self._tokens: Optional[float] = None
        self._tokens_t = 0.0
        self._rx_left = 0
        self._rx_cfs = 0
        self._expiry: Optional[asyncio.TimerHandle] = None

    # ------------------------------------------------------------------ sending
    def send(self, pdu: bytes) -> None:
        if self.flags & ISOTP_LISTEN_MODE:
            raise SyntaxProblem("sendpdu: the connection only listens")
        self.queue.append(pdu)
        if len(self.queue) >= ISOTP_QUEUE:
            self._room.clear()
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._send_all())

    async def room(self) -> None:
        """Until fewer than ISOTP_QUEUE PDUs wait (at once when the connection stops)."""
        await self._room.wait()

    def _pad(self, frame: bytes) -> bytes:
        if self.flags & ISOTP_TX_PADDING:
            return frame.ljust(8, bytes([self.txpad]))
        return frame

    def _req(self, frame: bytes, gap_ns: int = 0, max_age_ns: int = 0) -> TxRequest:
        frame = self._pad(frame)
        return TxRequest(0, self.tx_id, 0, len(frame), frame, gap_ns, max_age_ns)

    async def _hand_over(self, reqs: list[TxRequest]) -> str:
        """Frames of the PDU to the hub, their results awaited (_sent), those above the rate
        limit as soon as it takes them; "" or why the transfer can't go on."""
        clock = asyncio.get_running_loop().time
        while reqs:
            rate, n = self.client.rate_limit(), len(reqs)
            if rate and self._tokens is not None:
                now = clock()
                self._tokens = min(float(rate), self._tokens + (now - self._tokens_t) * rate)
                self._tokens_t = now
                if self._tokens < 1:
                    await asyncio.sleep((1 - self._tokens) / rate)
                    if self._failed:
                        return self._failed
                    continue
                n = min(n, int(self._tokens))
            codes = self.client.submit(reqs[:n], "rate-limit" if rate else "")
            first = self.client.last_ref - n + 1
            self._open.update(first + i for i, code in enumerate(codes) if code == "queued")
            problem = next((code for code in codes if code != "queued"), "")
            if problem and not (rate and problem == "rate-limit"):
                return problem
            taken = codes.index(problem) if problem else n
            reqs = reqs[taken:]
            if problem:     # (above the limit: so are all after it)
                self._tokens, self._tokens_t = 0.0, clock()
            elif self._tokens is not None:
                self._tokens -= taken
        return ""

    def on_tx(self, info: dict[str, Any]) -> None:
        """The result of a frame this client sent."""
        ref = info.get("ref")
        if ref not in self._open:
            return
        self._open.discard(ref)
        if info.get("result") != "sent" and not self._failed:
            self._failed = f"isotp: a frame was not sent ({info.get('result')})"
        self._progress.set()

    async def _sent(self, most: int, gap_ns: int = 0) -> str:
        """Until at most `most` of the frames handed over have no result yet; "" or why the
        transfer can't go on."""
        # (longer than any of them may wait in the hub: it may be in the adapter, where
        # nobody acknowledges it)
        limit = (self.client.max_age_ns() + (most + 1) * gap_ns) / 1e9 + N_BS_S
        while len(self._open) > most and not self._failed:
            self._progress.clear()
            try:
                await wait_for(self._progress.wait(), limit)
            except asyncio.TimeoutError:
                return "isotp: a frame was not sent in time"
        return self._failed

    async def _send_all(self) -> None:
        try:
            while self.queue and not self.client.closing:
                pdu = self.queue.popleft()
                if len(self.queue) < ISOTP_QUEUE:
                    self._room.set()
                problem = await self._send_pdu(pdu)
                if problem:
                    self.client.error_seen()
                    self.client.service.log_often(f"client {self.client.peer}: ISO-TP: {problem}")
                    self.client.reply_error(problem)
        finally:
            self._task = None
            self.queue.clear()      # (only when the client goes, or sending failed)
            self._room.set()

    async def _send_pdu(self, pdu: bytes) -> str:
        room = 8 - len(self.prefix)
        n = len(pdu)
        self._open.clear()
        self._failed = ""
        if n <= room - 1:
            return await self._hand_over([self._req(self.prefix + bytes([n]) + pdu)])
        loop = asyncio.get_running_loop()
        self._fc = loop.create_future()   # (now: the answer may overtake the result)
        head = self.prefix + bytes([0x10 | (n >> 8), n & 0xFF]) + pdu[:room - 2]
        problem = await self._hand_over([self._req(head)]) or await self._sent(0)
        if problem:
            return problem
        pos, sn, waits = room - 2, 1, 0
        while pos < n:
            fc = self._fc
            try:
                status, bs, stmin = await wait_for(fc, N_BS_S)
            except asyncio.TimeoutError:
                return "isotp: no flow control"
            if self._fc is fc:          # (else a newer one has come already)
                self._fc = loop.create_future()
            if status == FS_WAIT:
                waits += 1
                if waits > WAITS_MAX:
                    return "isotp: the receiver keeps waiting"
                continue
            if status == FS_OVFLW:
                return "isotp: the receiver has no room for the PDU"
            if status != FS_CTS:
                return "isotp: bad flow control"
            waits = 0
            gap = stmin_ns(self.stmin if self.flags & ISOTP_FORCE_TXSTMIN else stmin)
            count = bs or n
            ahead = max(2, min(ISOTP_AHEAD, ISOTP_AHEAD_NS // gap)) if gap else ISOTP_AHEAD
            while pos < n and count:
                reqs: list[TxRequest] = []
                while pos < n and count and len(self._open) + len(reqs) < ahead:
                    chunk = pdu[pos:pos + room - 1]
                    # (the gaps before it are no waiting: its maximum age comes after them)
                    age = self.client.max_age_ns() + (len(self._open) + len(reqs) + 1) * gap \
                        if gap else 0
                    reqs.append(self._req(self.prefix + bytes([0x20 | sn]) + chunk, gap, age))
                    pos += len(chunk)
                    sn = (sn + 1) & 0x0F
                    count -= 1
                problem = await self._hand_over(reqs) or await self._sent(ahead - 1, gap)
                if problem:
                    return problem
            problem = await self._sent(0, gap * ahead)
            if problem:
                return problem
        self._fc = None
        return ""

    # ------------------------------------------------------------------ receiving
    def on_frame(self, f: Frame) -> None:
        if f.can_id != self.rx_id or f.can_id & (CAN_RTR_FLAG | CAN_ERR_FLAG):
            return
        body = f.data
        if self.rx_addr is not None:
            if not body or body[0] != self.rx_addr:
                return
            body = body[1:]
        if not body:
            return
        kind = body[0] >> 4
        if kind == FC:
            if len(body) >= 3 and self._fc is not None:
                if self._fc.done():     # (not looked at yet: the newer one counts)
                    self._fc = asyncio.get_running_loop().create_future()
                self._fc.set_result((body[0] & 0x0F, body[1], body[2]))
            return
        if kind not in (SF, FF, CF):
            return
        pdus = self.decoder.feed(f)
        answer = not self.flags & ISOTP_LISTEN_MODE
        if kind == FF and len(body) >= 2:
            length, start = ((body[0] & 0x0F) << 8) | body[1], 2
            if length == 0 and len(body) >= 6:
                length, start = int.from_bytes(body[2:6], "big"), 6
            self._rx_left = max(1, length - len(body[start:]))
            self._rx_cfs = 0
            if answer:
                self._flow_control(f.ts, FS_OVFLW if length > ISOTP_MAX else FS_CTS)
        elif kind == CF and self._rx_left > 0:
            self._rx_left -= len(body) - 1
            self._rx_cfs += 1
            if answer and self.bs and self._rx_cfs >= self.bs and self._rx_left > 0:
                self._rx_cfs = 0
                self._flow_control(f.ts, FS_CTS)
        self._deliver(pdus)
        self._arm_expiry()

    def _flow_control(self, ts: int, status: int) -> None:
        frame = self.prefix + bytes([0x30 | status, self.bs, self.stmin])
        self.client.submit([self._req(frame)])
        if status == FS_CTS:   # (the decoder sees it as it would on the bus)
            fc = self._pad(frame)
            self._deliver(self.decoder.feed(Frame(0, ts, 0, self.tx_id, 0, len(fc), fc, 0)))

    def _deliver(self, pdus: list[Any]) -> None:
        for pdu in pdus:
            if pdu.can_id != self.rx_id:
                continue
            if pdu.length > 7 - len(self.prefix):
                self._rx_left = 0   # (a multi-frame transfer ended)
            if not pdu.complete:
                self.client.error_seen()
                self.client.service.log_often(f"client {self.client.peer}: ISO-TP: a PDU "
                                              f"broke off ({pdu.error})")
                continue
            self.client.count_out(1)
            self.client.send(f"< pdu {ts_text(pdu.end_ns)} {pdu.data.hex().upper()} >"
                             .encode("ascii"))

    def _arm_expiry(self) -> None:
        if self._expiry is None and self._rx_left > 0:
            self._expiry = asyncio.get_running_loop().call_later(0.5, self._expire)

    def _expire(self) -> None:
        self._expiry = None
        self._deliver(self.decoder.expire(time.time_ns()))
        self._arm_expiry()

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        self.queue.clear()
        self._room.set()


class SocketcandService(TcpService):
    name = "socketcand"
    client_class = SocketcandClient
    beacon_port: ClassVar[int] = BEACON_PORT
    beacon_s: ClassVar[float] = BEACON_S

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._beacon: Optional[asyncio.Task[None]] = None
        self.beacons = 0

    async def open(self) -> None:
        await super().open()
        self.updated()

    async def close(self) -> None:
        self._beacon_stop()
        await super().close()

    def updated(self) -> None:
        if self.cfg.beacon is True and self.listener is not None:
            if self._beacon is None:
                self._beacon = asyncio.get_running_loop().create_task(
                    self._beacon_loop(), name="can-socketcand-beacon")
        else:
            self._beacon_stop()

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        snap["beacon"] = self._beacon is not None
        snap["beacons"] = self.beacons
        return snap

    def _beacon_stop(self) -> None:
        task, self._beacon = self._beacon, None
        if task is not None:
            task.cancel()

    def beacon_text(self, ip: str) -> bytes:
        """The UDP announcement (socketcand's <CANBeacon>), with the address clients
        connect to."""
        hub = self.hub
        bus = hub.bus if hub is not None else self.owner.bus
        if bus is None:
            return b""
        name = bus.name if bus.name and not any(c.isspace() for c in bus.name) else (
            bus.adapter.channel or bus.id)
        return (f"<CANBeacon name={quoteattr(socket.gethostname())} type=\"SocketCAN\" "
                f"description=\"ser2netweb\"><URL>can://{ip}:{self.port}</URL>"
                f"<Bus name={quoteattr(name)}/></CANBeacon>").encode("utf-8")

    def beacon_targets(self) -> list[tuple[str, str]]:
        """(the address of the URL, the broadcast address) for each IPv4 network this
        listener takes clients from."""
        bind = self.cfg.bind_ip
        out = []
        try:
            import psutil
            nics = psutil.net_if_addrs()
        except Exception:
            return []
        for addrs in nics.values():
            for a in addrs:
                if getattr(a, "family", None) != socket.AF_INET or not getattr(a, "broadcast",
                                                                                None):
                    continue
                if bind in (a.address, "0.0.0.0"):
                    out.append((a.address, a.broadcast))
        return out

    async def _beacon_loop(self) -> None:
        said = False
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setblocking(False)
            while True:
                targets = self.beacon_targets()
                if not targets and not said:
                    self.info("the beacon is not sent: no IPv4 network with a broadcast "
                              f"address takes clients of {self.cfg.bind_ip}")
                    said = True
                for ip, broadcast in targets:
                    try:
                        sock.sendto(self.beacon_text(ip), (broadcast, self.beacon_port))
                        self.beacons += 1
                    except OSError as e:
                        self.log_often(f"the beacon to {broadcast} failed: {e}")
                await asyncio.sleep(self.beacon_s)
        finally:
            sock.close()
