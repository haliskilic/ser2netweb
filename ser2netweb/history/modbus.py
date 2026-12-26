"""Modbus frames in a line's traffic history, decoded for display (#193): the History tab
and the text export show them next to the bytes. Display only: the history keeps the raw
bytes, nothing here changes them.

    decode_rtu(frame, request)   one RTU frame (unit, PDU, CRC): its fields, CRC ok / bad
    decode_tcp(adu, request)     one Modbus/TCP ADU (MBAP header, PDU)
    decode_pdu(pdu, request)     a PDU alone: function, address, count, values, exception
    ModbusDecoder                a line's data events in record order: whole frames found
                                 (also an RTU frame that came in pieces), each request
                                 paired with its response and the response time

`request` is the direction: what went to the device is a request (a master asks), what
came from it a response. A decoded frame is a dict of JSON values:

    proto      "rtu" | "tcp"
    unit       the unit id (slave address)
    fc         the function code (without the exception bit)
    function   its name ("Read Holding Registers"; "FC 65" for one without a name)
    kind       "request" | "response" | "exception"
    address, count, values, value, byte_count, sub_function, and_mask, or_mask,
    read_address, read_count, write_address, write_count     as the function has them
    exception, exception_text                                an exception response
    crc        "ok" | "bad" (RTU), crc_got / crc_want (hex text) when bad
    tid, pid, length                                         the MBAP header (TCP)
    error      why the PDU could not be read as its function says (short, cut off)
    summary    one line of English text (the text export, a tooltip)
and once paired (ModbusDecoder): `request_no` (the request's record number) and `rtt_ms`
(the response time) in a response, `response_no` and `rtt_ms` in its request.

Standard library only (the command line's export uses it before any dependency loads).
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from ..engine.modbus import MAX_ADU, rtu_reply_length

FUNCTIONS = {
    1: "Read Coils", 2: "Read Discrete Inputs", 3: "Read Holding Registers",
    4: "Read Input Registers", 5: "Write Single Coil", 6: "Write Single Register",
    7: "Read Exception Status", 8: "Diagnostics", 11: "Get Comm Event Counter",
    12: "Get Comm Event Log", 15: "Write Multiple Coils", 16: "Write Multiple Registers",
    17: "Report Server ID", 20: "Read File Record", 21: "Write File Record",
    22: "Mask Write Register", 23: "Read/Write Multiple Registers", 24: "Read FIFO Queue",
    43: "Encapsulated Interface Transport",
}
EXCEPTIONS = {
    1: "Illegal Function", 2: "Illegal Data Address", 3: "Illegal Data Value",
    4: "Server Device Failure", 5: "Acknowledge", 6: "Server Device Busy",
    8: "Memory Parity Error", 10: "Gateway Path Unavailable",
    11: "Gateway Target Device Failed to Respond",
}
# a request's whole RTU length by its function code (unit + PDU + CRC): fixed ...
_FIXED_REQUEST = {1: 8, 2: 8, 3: 8, 4: 8, 5: 8, 6: 8, 7: 4, 8: 8, 11: 4, 12: 4, 17: 4,
                  22: 10, 24: 6}
# ... or a byte count at this offset of the frame, plus what comes around it
_COUNTED_REQUEST = {15: (6, 9), 16: (6, 9), 23: (10, 13), 20: (2, 5), 21: (2, 5)}
# pieces of one RTU frame are put together while they come within this time of each other
PIECE_GAP_NS = 100_000_000
# values listed in a summary at most (the dict has them all)
SUMMARY_VALUES = 16


def _crc_table() -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
        table.append(c)
    return table


_CRC_TABLE = _crc_table()


def crc16(data: bytes) -> int:
    """Modbus RTU CRC-16 (engine.modbus.crc16's), a byte at a time from a table."""
    crc = 0xFFFF
    table = _CRC_TABLE
    for b in data:
        crc = (crc >> 8) ^ table[(crc ^ b) & 0xFF]
    return crc


def crc_ok(frame: bytes) -> bool:
    """Does an RTU frame end in the CRC of what comes before it (little-endian)?"""
    return len(frame) >= 4 and crc16(frame[:-2]) == (frame[-2] | (frame[-1] << 8))


def function_name(fc: int) -> str:
    return FUNCTIONS.get(fc, f"FC {fc}")


def rtu_request_length(head: bytes) -> Optional[int]:
    """The length of the RTU request that starts with `head` (unit id first), as far as
    its function code tells it: the whole frame's once the byte count is in `head`, else
    the least it can be. None for a function whose request length is not known."""
    if len(head) < 2:
        return 4
    fc = head[1]
    if fc in _FIXED_REQUEST:
        return _FIXED_REQUEST[fc]
    if fc in _COUNTED_REQUEST:
        at, extra = _COUNTED_REQUEST[fc]
        return extra + head[at] if len(head) > at else at + 3
    return None


def _u16(b: bytes, i: int) -> int:
    return (b[i] << 8) | b[i + 1]


def _bits(data: bytes, count: Optional[int] = None) -> list[int]:
    out = [(byte >> bit) & 1 for byte in data for bit in range(8)]
    return out[:count] if count is not None else out


def _regs(data: bytes) -> list[int]:
    return [_u16(data, i) for i in range(0, len(data) - 1, 2)]


def decode_pdu(pdu: bytes, request: bool) -> dict[str, Any]:
    """The fields of a Modbus PDU (function code + data); see the module docstring."""
    out: dict[str, Any] = {}
    if not pdu:
        out.update(kind="request" if request else "response", fc=0, function="",
                   error="empty")
        return out
    code = pdu[0]
    fc = code & 0x7F
    out["fc"] = fc
    out["function"] = function_name(fc)
    body = pdu[1:]
    if code & 0x80 and not request:
        out["kind"] = "exception"
        if body:
            out["exception"] = body[0]
            out["exception_text"] = EXCEPTIONS.get(body[0], f"exception {body[0]}")
        else:
            out["error"] = "cut off"
        return out
    out["kind"] = "request" if request else "response"
    try:
        if request:
            _request_fields(fc, body, out)
        else:
            _response_fields(fc, body, out)
    except IndexError:
        out["error"] = "cut off"
    return out


def _request_fields(fc: int, b: bytes, out: dict[str, Any]) -> None:
    if fc in (1, 2, 3, 4):
        out.update(address=_u16(b, 0), count=_u16(b, 2))
    elif fc == 5:
        raw = _u16(b, 2)
        out.update(address=_u16(b, 0), value=1 if raw == 0xFF00 else 0 if raw == 0 else raw)
    elif fc == 6:
        out.update(address=_u16(b, 0), value=_u16(b, 2))
    elif fc == 15:
        count, n = _u16(b, 2), b[4]
        out.update(address=_u16(b, 0), count=count, byte_count=n,
                   values=_bits(b[5:5 + n], count))
        if len(b) < 5 + n:
            out["error"] = "cut off"
    elif fc == 16:
        n = b[4]
        out.update(address=_u16(b, 0), count=_u16(b, 2), byte_count=n,
                   values=_regs(b[5:5 + n]))
        if len(b) < 5 + n:
            out["error"] = "cut off"
    elif fc == 22:
        out.update(address=_u16(b, 0), and_mask=_u16(b, 2), or_mask=_u16(b, 4))
    elif fc == 23:
        n = b[8]
        out.update(read_address=_u16(b, 0), read_count=_u16(b, 2),
                   write_address=_u16(b, 4), write_count=_u16(b, 6), byte_count=n,
                   values=_regs(b[9:9 + n]))
    elif fc == 8:
        out.update(sub_function=_u16(b, 0), data=b[2:].hex())
    elif fc == 24:
        out.update(address=_u16(b, 0))
    elif b:
        out["data"] = b.hex()


def _response_fields(fc: int, b: bytes, out: dict[str, Any]) -> None:
    if fc in (1, 2):
        n = b[0]
        out.update(byte_count=n, values=_bits(b[1:1 + n]))
        if len(b) < 1 + n:
            out["error"] = "cut off"
    elif fc in (3, 4, 23):
        n = b[0]
        out.update(byte_count=n, values=_regs(b[1:1 + n]))
        if len(b) < 1 + n:
            out["error"] = "cut off"
    elif fc == 5:
        raw = _u16(b, 2)
        out.update(address=_u16(b, 0), value=1 if raw == 0xFF00 else 0 if raw == 0 else raw)
    elif fc == 6:
        out.update(address=_u16(b, 0), value=_u16(b, 2))
    elif fc in (15, 16):
        out.update(address=_u16(b, 0), count=_u16(b, 2))
    elif fc == 22:
        out.update(address=_u16(b, 0), and_mask=_u16(b, 2), or_mask=_u16(b, 4))
    elif fc == 7:
        out.update(value=b[0])
    elif fc == 8:
        out.update(sub_function=_u16(b, 0), data=b[2:].hex())
    elif fc == 11:
        out.update(value=_u16(b, 0), count=_u16(b, 2))
    elif fc == 24:
        count = _u16(b, 2)
        out.update(byte_count=_u16(b, 0), count=count, values=_regs(b[4:4 + 2 * count]))
    elif b:
        out["data"] = b.hex()


def decode_rtu(frame: bytes, request: bool, crc_good: bool = False) -> dict[str, Any]:
    """One RTU frame: unit + PDU + CRC (little-endian). A frame of fewer than 4 bytes is
    decoded as far as it goes ("error": "too short"). `crc_good`: the CRC was checked
    already and is right (not computed again)."""
    out: dict[str, Any] = {"proto": "rtu"}
    if len(frame) < 4:
        out.update(kind="request" if request else "response", unit=frame[0] if frame else 0,
                   fc=frame[1] & 0x7F if len(frame) > 1 else 0, function="",
                   error="too short")
        out["summary"] = summary(out)
        return out
    body = frame[:-2]
    got = frame[-2] | (frame[-1] << 8)
    want = got if crc_good else crc16(body)
    out["unit"] = body[0]
    out.update(decode_pdu(body[1:], request))
    out["crc"] = "ok" if got == want else "bad"
    if got != want:
        out.update(crc_got=f"{got:04X}", crc_want=f"{want:04X}")
    out["summary"] = summary(out)
    return out


def is_tcp_adu(data: bytes) -> bool:
    """Does `data` begin with a Modbus/TCP ADU (MBAP protocol id 0, a length that fits)?"""
    if len(data) < 8:
        return False
    pid, length = _u16(data, 2), _u16(data, 4)
    return pid == 0 and 2 <= length <= 254 and len(data) >= 6 + length


def decode_tcp(adu: bytes, request: bool) -> dict[str, Any]:
    """One Modbus/TCP ADU: MBAP header (transaction id, protocol id, length, unit) + PDU."""
    out: dict[str, Any] = {"proto": "tcp"}
    if len(adu) < 8:
        out.update(kind="request" if request else "response", fc=0, function="",
                   error="too short")
        out["summary"] = summary(out)
        return out
    tid, pid, length, unit = _u16(adu, 0), _u16(adu, 2), _u16(adu, 4), adu[6]
    out.update(tid=tid, pid=pid, length=length, unit=unit)
    out.update(decode_pdu(adu[7:6 + length], request))
    if len(adu) < 6 + length:
        out["error"] = "cut off"
    out["summary"] = summary(out)
    return out


def split_tcp(data: bytes) -> Optional[list[bytes]]:
    """The Modbus/TCP ADUs `data` is made of, exactly (None when it is not that)."""
    out = []
    i = 0
    while i < len(data):
        if not is_tcp_adu(data[i:]):
            return None
        n = 6 + _u16(data, i + 4)
        out.append(data[i:i + n])
        i += n
    return out or None


def _values_text(values: list[int]) -> str:
    shown = " ".join(str(v) for v in values[:SUMMARY_VALUES])
    return shown + (f" … ({len(values)})" if len(values) > SUMMARY_VALUES else "")


def summary(d: dict[str, Any]) -> str:
    """A decoded frame as one line of English text (the text export)."""
    parts = [d.get("proto", "").upper() or "Modbus"]
    if d.get("proto") == "tcp" and "tid" in d:
        parts.append(f"tid {d['tid']}")
    if "unit" in d:
        parts.append(f"unit {d['unit']}")
    fc = d.get("fc")
    if fc:
        parts.append(f"FC{fc:02d} {d.get('function') or function_name(fc)}")
    kind = d.get("kind")
    if kind == "exception":
        code = d.get("exception")
        parts.append(f"exception {code:02d} {d.get('exception_text', '')}".rstrip()
                     if isinstance(code, int) else "exception")
    else:
        if kind == "response":
            parts.append("response")
        for key, label in (("address", "addr"), ("count", "count"), ("read_address", "read"),
                           ("read_count", "count"), ("write_address", "write"),
                           ("write_count", "count"), ("sub_function", "sub"),
                           ("and_mask", "and"), ("or_mask", "or"), ("value", "value")):
            if key in d:
                parts.append(f"{label} {d[key]}")
        if d.get("values"):
            parts.append("values " + _values_text(d["values"]))
    if d.get("crc") == "bad":
        parts.append(f"CRC bad (got {d.get('crc_got')}, expected {d.get('crc_want')})")
    if d.get("error"):
        parts.append(f"({d['error']})")
    if isinstance(d.get("rtt_ms"), (int, float)) and kind != "request":
        parts.append(f"in {d['rtt_ms']:.1f} ms")
    return " ".join(parts)


class ModbusDecoder:
    """A line's data events (records.Event, in record order) decoded as Modbus traffic.

    feed(event) gives the frames that event completes, as [(record number of the event,
    decoded frame)]: an event whose bytes are one RTU frame (its length as the function
    code says, any CRC), several RTU frames back to back (right CRCs) or one or more
    Modbus/TCP ADUs is decoded alone; bytes that are
    less than a frame (a serial port's read cut a frame in pieces) wait for the next
    event of the same direction that came within PIECE_GAP_NS and are decoded with it
    (the frame then belongs to the last of them, `pieces`: how many). Bytes that never
    make a frame are left out, and so is a record longer than MAX_EVENT (no Modbus
    traffic: a few ADUs at most). A response is paired with the request before it, within
    PAIR_WINDOW_NS: Modbus TCP by its transaction id (and session; at most MAX_PENDING
    waiting), RTU with the one request on the bus (the same unit and function); both then
    carry the response time (see the module docstring). `tcp`: also look for Modbus/TCP (a
    raw TCP mapping that carries it); RTU is always looked for. `keep`: also collect the
    frames in `decoded` (record no -> frames: a page of the events view); a download
    streams with keep=False and holds nothing but the pieces and requests waiting."""

    MAX_PENDING = 64
    MAX_EVENT = 4 * MAX_ADU
    PAIR_WINDOW_NS = 10_000_000_000

    def __init__(self, tcp: bool = True, keep: bool = True) -> None:
        self.tcp = tcp
        self.keep = keep
        self._pieces: dict[str, tuple[bytearray, int, int]] = {}   # dir -> (bytes, last ts, n)
        self._pending_rtu: Optional[tuple[int, int, dict[str, Any]]] = None   # (no, ts, frame)
        self._pending_tcp: dict[tuple[int, int], tuple[int, int, dict[str, Any]]] = {}
        self.decoded: dict[int, list[dict[str, Any]]] = {}   # record no -> frames (keep)

    def feed(self, event: Any) -> list[tuple[int, dict[str, Any]]]:
        direction = event.direction
        if direction not in ("to", "from") or not event.is_data:
            return []
        data = bytes(event.data)
        if len(data) > self.MAX_EVENT:
            self._pieces.pop(direction, None)
            return []
        request = direction == "to"
        found: list[dict[str, Any]] = []
        good = crc_ok(data)   # (once: the RTU frame alone, and whether it can be MBAP)
        # (an RTU read of address 0 looks like an MBAP header too: its CRC decides, and an
        # RTU frame of the length its function code gives stays one with a wrong CRC)
        adus = None
        if self.tcp and not good:
            length = (rtu_request_length if request else rtu_reply_length)(data)
            if length != len(data):
                adus = split_tcp(data)
        if adus is not None:
            self._pieces.pop(direction, None)
            found = [decode_tcp(a, request) for a in adus]
        else:
            found = self._rtu(direction, data, event.ts, request, good)
        out = []
        for f in found:
            self._pair(f, event, request)
            out.append((event.no, f))
        if found and self.keep:
            self.decoded.setdefault(event.no, []).extend(found)
        return out

    @staticmethod
    def _verdict(whole: bytes, request: bool, good: Optional[bool] = None
                 ) -> tuple[str, bytes, bytes, bool]:
        """What bytes from the start of a frame are: ("frame", the frame, what follows it,
        its CRC is right), ("wait", ...) for less than a frame (its length known: "wait";
        not known, as for a function code that does not tell it or bytes that are no
        frame: "wait?"), or ("none", ...). `good`: crc_ok(whole), when known already."""
        if good is None:
            good = crc_ok(whole)
        if good:
            return "frame", whole, b"", True     # (a frame its CRC vouches for)
        need = (rtu_request_length if request else rtu_reply_length)(whole)
        if need is None or len(whole) < need:
            if len(whole) >= MAX_ADU:
                return "none", b"", b"", False
            return ("wait?" if need is None else "wait"), b"", b"", False
        first = whole[:need]
        if len(whole) == need:
            return "frame", first, b"", False    # (one frame exactly: its CRC error is shown)
        if crc_ok(first):
            return "frame", first, whole[need:], True
        return "none", b"", b"", False           # (more than one frame, the first not one)

    def _rtu(self, direction: str, data: bytes, ts: int, request: bool,
             good: bool) -> list[dict[str, Any]]:
        """The RTU frames this record completes: usually one, more when several went back to
        back (what follows a frame is one when its CRC says so)."""
        held = self._pieces.pop(direction, None)
        alone = self._verdict(data, request, good)
        if good:   # (this record is a whole frame: what came before it was no frame)
            order = [(alone, bytearray(data), 1)]
        else:
            order = []
            if held is not None and ts - held[1] <= PIECE_GAP_NS:
                buf = held[0] + data
                order.append((self._verdict(bytes(buf), request), buf, held[2] + 1))
            order.append((alone, bytearray(data), 1))
        for wanted in ("frame", "wait", "wait?"):
            for (kind, frame_bytes, rest, ok), buf, pieces in order:
                if kind != wanted:
                    continue
                if kind != "frame":
                    self._pieces[direction] = (buf, ts, pieces)
                    return []
                frame = decode_rtu(frame_bytes, request, crc_good=ok)
                if pieces > 1:
                    frame["pieces"] = pieces
                    frame["summary"] = summary(frame)
                out = [frame]
                while rest:
                    kind, frame_bytes, more, ok = self._verdict(rest, request)
                    if kind != "frame" or not ok:   # (the beginning of the next frame)
                        self._pieces[direction] = (bytearray(rest), ts, 1)
                        break
                    out.append(decode_rtu(frame_bytes, request, crc_good=True))
                    rest = more
                return out
        return []

    def _pair(self, frame: dict[str, Any], event: Any, request: bool) -> None:
        if frame.get("error") == "too short":
            return
        oldest = event.ts - self.PAIR_WINDOW_NS
        if frame["proto"] == "tcp":
            key = (int(event.sid), int(frame.get("tid", -1)))
            pending = self._pending_tcp
            if request:
                pending.pop(key, None)
                pending[key] = (event.no, event.ts, frame)
                while len(pending) > self.MAX_PENDING or (
                        pending and next(iter(pending.values()))[1] < oldest):
                    del pending[next(iter(pending))]
                return
            found = pending.pop(key, None)
            if found is None:   # (a reply to everybody: the transaction id alone)
                key2 = next((k for k in pending if k[1] == key[1]), None)
                found = pending.pop(key2) if key2 is not None else None
        else:
            if request:
                self._pending_rtu = (event.no, event.ts, frame)
                return
            found = self._pending_rtu
            if found is not None and (found[2].get("unit") != frame.get("unit")
                                      or found[2].get("fc") != frame.get("fc")):
                found = None
            if found is not None:
                self._pending_rtu = None
        if found is None or found[1] < oldest:
            return
        no, ts, req = found
        rtt = round((event.ts - ts) / 1e6, 3)
        frame.update(request_no=no, rtt_ms=rtt)
        req.update(response_no=event.no, rtt_ms=rtt)
        if frame.get("fc") in (1, 2) and isinstance(req.get("count"), int) \
                and isinstance(frame.get("values"), list):
            frame["values"] = frame["values"][:req["count"]]   # (the padding bits left out)
        if frame.get("fc") in (3, 4, 23) and isinstance(req.get("address"), int):
            frame.setdefault("address", req["address"])
        elif frame.get("fc") == 23 and isinstance(req.get("read_address"), int):
            frame.setdefault("address", req["read_address"])
        frame["summary"] = summary(frame)
        req["summary"] = summary(req)


def decode_events(events: Iterable[Any], tcp: bool = True) -> dict[int, list[dict[str, Any]]]:
    """The Modbus frames of these events (in record order): record number -> frames."""
    dec = ModbusDecoder(tcp=tcp)
    for ev in events:
        dec.feed(ev)
    return dec.decoded


__all__ = ["FUNCTIONS", "EXCEPTIONS", "ModbusDecoder", "crc16", "crc_ok", "decode_events",
           "decode_pdu", "decode_rtu", "decode_tcp", "function_name", "is_tcp_adu",
           "rtu_request_length", "split_tcp", "summary"]
