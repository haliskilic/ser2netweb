"""ISO 15765-2 (ISO-TP) reassembly, as an observer of both directions of a connection.

A connection is a pair of identifiers (a, b): data from A to B comes on a and its flow
control on b; data from B to A on b with flow control on a. A pair (a, None) carries only
single frames (functional requests such as 0x7DF). With ``normal_fixed`` 29-bit
identifiers of the form 0x18DA<TA><SA> (and functional 0x18DB<TA><SA>) are paired by
themselves. Extended / mixed addressing: an address byte before the protocol byte, per
direction.

Classic CAN and CAN FD (CAN_DL > 8): single frames with the escape sequence (SF_DL in the
second byte), first frames with the 32-bit FF_DL escape. Flow control: clear to send /
wait / overflow, block size, STmin (0..127 ms, 0xF1..0xF9 = 100..900 µs, anything else
counts as 127 ms, as the standard says).

``feed(frame)`` returns the PDUs that ended with it (complete, or broken: a sequence
error, an overflow, a new first frame in the middle, a time-out). Timing problems that
did not end the transfer are listed in ``Pdu.violations``: STmin not kept between
consecutive frames, the block size not respected, a consecutive frame before the flow
control, a late flow control (N_Bs) or consecutive frame (N_Cr). A transfer whose flow
control or next consecutive frame does not come within N_Bs / N_Cr ends as "timeout";
the time is the frames' own: ``expire(now_ns)`` applies it when no frame comes."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, F_FD, Frame

SF, FF, CF, FC = 0, 1, 2, 3
FS_CTS, FS_WAIT, FS_OVFLW = 0, 1, 2
_MS = 1_000_000
MAX_VIOLATIONS = 32       # listed per PDU (more are counted)


def stmin_ns(value: int) -> int:
    """The time an STmin byte asks for, in ns."""
    if value <= 0x7F:
        return value * _MS
    if 0xF1 <= value <= 0xF9:
        return (value - 0xF0) * 100_000
    return 0x7F * _MS


@dataclass
class Violation:
    kind: str       # "stmin" | "n_bs" | "n_cr" | "block-size" | "cf-before-fc" | "cf-length" | "length"
    at_ns: int
    detail: str


@dataclass
class Pdu:
    can_id: int                 # the identifier the data came on (CAN_EFF_FLAG for 29 bits)
    reply_id: int | None        # the identifier of its flow control (None: single frames only)
    address: int | None         # the address byte of extended / mixed addressing, else None
    data: bytes
    start_ns: int               # the single or first frame
    end_ns: int                 # the last frame of the transfer
    length: int                 # the length the single / first frame announced
    fd: bool = False
    frames: int = 1             # SF / FF / CF frames (not the flow control)
    complete: bool = True
    error: str = ""             # "" | "sequence" | "timeout" | "interrupted" | "overflow" | "invalid-fs" | "too-long" | "wait-limit"
    violations: list[Violation] = field(default_factory=list)
    more_violations: int = 0    # beyond MAX_VIOLATIONS
    stmin: int | None = None    # the STmin byte of the last flow control
    block_size: int | None = None
    waits: int = 0              # flow control WAIT frames

    def violate(self, kind: str, at_ns: int, detail: str) -> None:
        if len(self.violations) < MAX_VIOLATIONS:
            self.violations.append(Violation(kind, at_ns, detail))
        else:
            self.more_violations += 1


class _Channel:
    """One direction: data on data_id, its flow control on fc_id."""

    def __init__(self, data_id: int, fc_id: int | None, address: int | None,
                 fc_address: int | None) -> None:
        self.data_id, self.fc_id = data_id, fc_id
        self.address, self.fc_address = address, fc_address
        self.pdu: Pdu | None = None
        self.expect_sn = 1
        self.tx_dl = 8
        self.waiting_fc_since: int | None = None   # FF / end of a block: N_Bs runs
        self.last_ts = 0                           # the last frame of the transfer (N_Cr)
        self.last_cf_ts: int | None = None         # STmin is measured from it
        self.block_left = 0                        # CFs left in this block (0: no limit)
        self.block_size = 0
        self.stmin = 0
        self.buf = bytearray()


def _swap(can_id: int) -> int:
    """The other direction of a normal fixed addressing identifier: TA and SA swapped."""
    raw = can_id & CAN_EFF_MASK
    return CAN_EFF_FLAG | (raw & 0x1FFF0000) | ((raw & 0xFF) << 8) | ((raw >> 8) & 0xFF)


class IsoTpDecoder:
    """`pairs`: (a, b) identifier pairs (CAN_EFF_FLAG for 29 bits), or (a, b, address a,
    address b) with extended / mixed addressing; `normal_fixed`: pair 0x18DA/0x18DB 29-bit
    identifiers by themselves; `n_bs_ms` / `n_cr_ms`: how long a flow control / the next
    consecutive frame may take; `stmin_slack_us`: how much earlier than STmin a frame may
    come before it counts (adapter time stamps jitter); `wft_max`: flow control WAITs
    allowed in a row (0: no limit); `max_length`: the longest PDU reassembled."""

    def __init__(self, pairs: Iterable[tuple[int, ...]] = (), *, normal_fixed: bool = False,
                 n_bs_ms: int = 1000, n_cr_ms: int = 1000, stmin_slack_us: int = 0,
                 wft_max: int = 0, max_length: int = 1 << 20, max_channels: int = 512) -> None:
        self.n_bs = n_bs_ms * _MS
        self.n_cr = n_cr_ms * _MS
        self.slack = stmin_slack_us * 1000
        self.wft_max = wft_max
        self.max_length = max_length
        self.max_channels = max_channels
        self.normal_fixed = normal_fixed
        self._data: dict[int, _Channel] = {}
        self._fc: dict[int, _Channel] = {}
        self.ignored = 0          # frames on a known identifier that fit no transfer
        for p in pairs:
            a, b = p[0], p[1]
            addr_a = p[2] if len(p) > 2 else None
            addr_b = p[3] if len(p) > 3 else None
            self.add_pair(a, b, addr_a, addr_b)

    def add_pair(self, a: int, b: int | None, address_a: int | None = None,
                 address_b: int | None = None) -> None:
        self._add(_Channel(a, b, address_a, address_b))
        if b is not None:
            self._add(_Channel(b, a, address_b, address_a))

    def _add(self, ch: _Channel) -> None:
        self._data[ch.data_id] = ch
        if ch.fc_id is not None:
            self._fc[ch.fc_id] = ch

    def _fixed(self, can_id: int) -> None:
        if not self.normal_fixed or not can_id & CAN_EFF_FLAG or len(self._data) >= self.max_channels:
            return
        pf = (can_id >> 16) & 0xFF
        if pf == 0xDA:
            self.add_pair(can_id, _swap(can_id))
        elif pf == 0xDB:
            self.add_pair(can_id, None)

    # ------------------------------------------------------------------ feeding
    def feed(self, frame: Frame) -> list[Pdu]:
        out = self.expire(frame.ts)
        if frame.can_id & (CAN_RTR_FLAG | CAN_ERR_FLAG):
            return out
        cid = frame.can_id
        if cid not in self._data and cid not in self._fc:
            self._fixed(cid)
        data_ch = self._data.get(cid)
        fc_ch = self._fc.get(cid)
        if data_ch is None and fc_ch is None:
            return out
        payload = frame.data
        for ch, addr in ((data_ch, data_ch.address if data_ch else None),
                         (fc_ch, fc_ch.fc_address if fc_ch else None)):
            if ch is None:
                continue
            body = payload
            if addr is not None:
                if not payload or payload[0] != addr:
                    continue
                body = payload[1:]
            if not body:
                continue
            kind = body[0] >> 4
            if kind == FC and ch is fc_ch:
                out += self._flow_control(ch, body, frame)
                return out
            if kind in (SF, FF, CF) and ch is data_ch:
                out += self._data_frame(ch, kind, body, frame, addr is not None)
                return out
        self.ignored += 1
        return out

    def expire(self, now_ns: int) -> list[Pdu]:
        """End the transfers whose flow control or next consecutive frame is overdue."""
        out = []
        for ch in self._data.values():
            pdu = ch.pdu
            if pdu is None:
                continue
            if ch.waiting_fc_since is not None:
                if now_ns - ch.waiting_fc_since > self.n_bs:
                    pdu.violate("n_bs", now_ns, f"no flow control within {self.n_bs // _MS} ms")
                    out.append(self._end(ch, "timeout"))
            elif now_ns - ch.last_ts > self.n_cr:
                pdu.violate("n_cr", now_ns, f"no consecutive frame within {self.n_cr // _MS} ms")
                out.append(self._end(ch, "timeout"))
        return out

    def _end(self, ch: _Channel, error: str = "") -> Pdu:
        pdu = ch.pdu
        if pdu is None:
            raise RuntimeError("no transfer to end")
        pdu.data = bytes(ch.buf[:pdu.length]) if not error else bytes(ch.buf)
        pdu.complete = not error
        pdu.error = error
        ch.pdu = None
        ch.buf = bytearray()
        ch.waiting_fc_since = None
        ch.last_cf_ts = None
        return pdu

    def _data_frame(self, ch: _Channel, kind: int, body: bytes, frame: Frame,
                    addressed: bool) -> list[Pdu]:
        out: list[Pdu] = []
        ts = frame.ts
        can_dl = frame.length
        fd = bool(frame.flags & F_FD)
        if kind in (SF, FF) and ch.pdu is not None:
            out.append(self._end(ch, "interrupted"))
        if kind == SF:
            n = body[0] & 0x0F
            start = 1
            if n == 0 and can_dl > 8:
                if len(body) < 2:
                    return out
                n, start = body[1], 2
            if n == 0 or n > len(body) - start:
                self.ignored += 1
                return out
            out.append(Pdu(ch.data_id, ch.fc_id, ch.address, bytes(body[start:start + n]), ts, ts,
                           n, fd=fd))
            return out
        if kind == FF:
            if len(body) < 2:
                self.ignored += 1
                return out
            n = ((body[0] & 0x0F) << 8) | body[1]
            start = 2
            if n == 0:
                if len(body) < 6:
                    self.ignored += 1
                    return out
                n = int.from_bytes(body[2:6], "big")
                start = 6
            pdu = Pdu(ch.data_id, ch.fc_id, ch.address, b"", ts, ts, n, fd=fd)
            if n > self.max_length:
                pdu.complete, pdu.error = False, "too-long"
                out.append(pdu)
                return out
            if n <= can_dl - (2 if addressed else 1) - (1 if can_dl > 8 else 0):
                pdu.violate("length", ts, f"first frame for {n} bytes, which a single frame holds")
            ch.pdu = pdu
            ch.buf = bytearray(body[start:start + n])
            ch.expect_sn = 1
            ch.tx_dl = can_dl
            ch.waiting_fc_since = ts if ch.fc_id is not None else None
            ch.last_ts = ts
            ch.last_cf_ts = None
            ch.block_left = 0
            if len(ch.buf) >= n:
                out.append(self._end(ch))
            return out
        # consecutive frame
        cur = ch.pdu
        if cur is None:
            self.ignored += 1
            return out
        sn = body[0] & 0x0F
        if ch.waiting_fc_since is not None:
            if cur.stmin is None:
                cur.violate("cf-before-fc", ts, "consecutive frame before any flow control")
            else:
                cur.violate("block-size", ts, f"more than {ch.block_size} frames without a flow control")
                ch.block_left = ch.block_size          # counted as the next block
            ch.waiting_fc_since = None
        if sn != ch.expect_sn:
            cur.end_ns = ts
            out.append(self._end(ch, "sequence"))
            cur.violate("sequence", ts, f"sequence number {sn}, expected {ch.expect_sn}")
            return out
        if ch.last_cf_ts is not None and cur.stmin is not None:
            gap = ts - ch.last_cf_ts
            need = stmin_ns(ch.stmin)
            if gap + self.slack < need:
                cur.violate("stmin", ts, f"{gap / 1000:.0f} µs after the previous frame, STmin "
                                         f"{need / 1000:.0f} µs")
        if ts - ch.last_ts > self.n_cr:
            cur.violate("n_cr", ts, f"{(ts - ch.last_ts) // _MS} ms after the previous frame")
        remaining = cur.length - len(ch.buf)
        chunk = body[1:]
        if len(chunk) < remaining and can_dl != ch.tx_dl:
            cur.violate("cf-length", ts, f"a consecutive frame of {can_dl} bytes, the first had {ch.tx_dl}")
        ch.buf += chunk[:remaining]
        cur.frames += 1
        cur.end_ns = ts
        ch.expect_sn = (sn + 1) & 0x0F
        ch.last_ts = ts
        ch.last_cf_ts = ts
        if len(ch.buf) >= cur.length:
            out.append(self._end(ch))
            return out
        if ch.block_size:
            ch.block_left -= 1
            if ch.block_left <= 0:
                ch.waiting_fc_since = ts
        return out

    def _flow_control(self, ch: _Channel, body: bytes, frame: Frame) -> list[Pdu]:
        pdu = ch.pdu
        ts = frame.ts
        if pdu is None or len(body) < 3:
            self.ignored += 1
            return []
        status = body[0] & 0x0F
        if ch.waiting_fc_since is not None and ts - ch.waiting_fc_since > self.n_bs:
            pdu.violate("n_bs", ts, f"flow control {(ts - ch.waiting_fc_since) // _MS} ms late")
        if status == FS_OVFLW:
            pdu.end_ns = ts
            return [self._end(ch, "overflow")]
        if status == FS_WAIT:
            pdu.waits += 1
            ch.waiting_fc_since = ts
            if self.wft_max and pdu.waits > self.wft_max:
                pdu.end_ns = ts
                return [self._end(ch, "wait-limit")]
            return []
        if status != FS_CTS:
            pdu.end_ns = ts
            return [self._end(ch, "invalid-fs")]
        ch.block_size = body[1]
        ch.block_left = body[1]
        ch.stmin = body[2]
        pdu.stmin, pdu.block_size = body[2], body[1]
        ch.waiting_fc_since = None
        ch.last_ts = ts
        return []


def obd_pairs() -> list[tuple[int, int | None]]:
    """The 11-bit OBD / UDS pairs: 0x7E0..0x7E7 with 0x7E8..0x7EF, and 0x7DF (functional)."""
    pairs: list[tuple[int, int | None]] = [(0x7E0 + i, 0x7E8 + i) for i in range(8)]
    pairs.append((0x7DF, None))
    return pairs
