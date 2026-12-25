"""Modbus framing helpers for the RTU<->TCP gateway (pure stdlib, no deps).

A Modbus *gateway* lets Modbus/TCP masters on the network talk to Modbus/RTU
slaves on a serial bus. The two encodings share the same PDU (function code +
data); they differ only in the envelope:

  RTU ADU:  [unit][PDU][CRC16-lo][CRC16-hi]
  TCP ADU:  [txn-hi][txn-lo][0][0][len-hi][len-lo][unit][PDU]   (MBAP header)

So gatewaying is: strip one envelope, apply the other, preserving unit id and
(for TCP) the transaction id. These helpers are deliberately side-effect free so
they can be unit-tested without any serial hardware.
"""
from __future__ import annotations

import math
import struct
from typing import NamedTuple, Optional

MBAP_LEN = 7  # txn(2) + proto(2) + length(2) + unit(1)
MAX_PDU = 253  # Modbus PDU max (256-byte ADU minus addr+CRC)
MAX_ADU = MAX_PDU + 3  # an RTU frame at most: unit + PDU + CRC

READ_HOLDING = 3   # read holding registers
READ_INPUT = 4     # read input registers


def crc16(data: bytes) -> int:
    """Modbus RTU CRC-16 (polynomial 0xA001, init 0xFFFF), returned as an int."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def rtu_wrap(unit: int, pdu: bytes) -> bytes:
    """Build an RTU ADU: unit + PDU + CRC16 (little-endian, as Modbus requires)."""
    body = bytes([unit & 0xFF]) + pdu
    crc = crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def rtu_unwrap(frame: bytes) -> tuple[int, bytes]:
    """Validate an RTU ADU and return (unit, PDU). Raises ValueError on a short
    frame or a CRC mismatch."""
    if len(frame) < 4:  # unit + at least 1 PDU byte + 2 CRC
        raise ValueError("RTU frame too short")
    body, crc_lo, crc_hi = frame[:-2], frame[-2], frame[-1]
    if crc16(body) != (crc_lo | (crc_hi << 8)):
        raise ValueError("RTU CRC mismatch")
    return body[0], body[1:]


# The length of a slave's reply (Modbus Application Protocol v1.1b3), counted as an RTU
# frame (unit + PDU + CRC): fixed for these function codes ...
_FIXED_REPLY = {5: 8, 6: 8, 7: 5, 11: 8, 15: 8, 16: 8, 22: 10}
# ... and 5 + the byte count that follows the function code for these (FC1-4 reads,
# 12 comm event log, 17 report server id, 20/21 file records, 23 read/write registers)
_COUNTED_REPLY = frozenset({1, 2, 3, 4, 12, 17, 20, 21, 23})
_READ_FIFO_QUEUE = 24  # 6 + a two-byte byte count


def rtu_reply_length(head: bytes | bytearray) -> Optional[int]:
    """The length of the RTU reply that starts with ``head`` (its unit id first), from the
    function code and byte count at its start, as libmodbus frames replies: the whole
    frame's length once ``head`` holds them, else the least it can be (read that many
    bytes, then ask again). None when the function code does not tell (FC8 diagnostics,
    FC43, user-defined and unknown codes): such a reply ends where the line goes quiet."""
    if len(head) < 2:
        return 4  # unit + function + CRC: no frame is shorter
    function = head[1]
    if function & 0x80:  # an exception: unit, function | 0x80, exception code, CRC
        return 5
    if function in _FIXED_REPLY:
        return _FIXED_REPLY[function]
    if function in _COUNTED_REPLY:
        return 5 + head[2] if len(head) > 2 else 5
    if function == _READ_FIFO_QUEUE:
        return 6 + int.from_bytes(head[2:4], "big") if len(head) > 3 else 6
    return None


# a request's whole RTU length by its function code (unit + PDU + CRC): fixed ...
_FIXED_REQUEST = {1: 8, 2: 8, 3: 8, 4: 8, 5: 8, 6: 8, 7: 4, 8: 8, 11: 4, 12: 4, 17: 4,
                  22: 10, 24: 6}
# ... or a byte count at this offset of the frame, plus what comes around it
_COUNTED_REQUEST = {15: (6, 9), 16: (6, 9), 23: (10, 13), 20: (2, 5), 21: (2, 5)}


def rtu_request_length(head: bytes | bytearray) -> Optional[int]:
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


# write requests whose reply is their echo: the whole request, or its first 5 bytes
# (function, start address, quantity)
_ECHO_REPLY = frozenset({5, 6, 22})
_ECHO_HEAD_REPLY = frozenset({15, 16})


def reply_mismatch(request: bytes, reply: bytes) -> str:
    """Why the PDU ``reply`` is not the answer to the PDU ``request``, or "" when it can be.
    It has to be an exception for the request's function, or carry that function and: for
    a read of bits or registers (FC1-4, FC23) the byte count the quantity read gives; for
    a write, its echo (FC5, FC6, FC22: the whole request; FC15, FC16: its first 5 bytes).
    Other functions are matched by function code only.

    A read's reply carries no address, so the reply to an earlier read of the same unit,
    function and quantity passes, as does any exception for that function: the gateway keeps
    in mind which requests got no reply (ModbusGatewayRunner._owed) to tell a late one."""
    function = request[0] if request else 0
    if not reply:
        return "an empty reply"
    if reply[0] == (function | 0x80) & 0xFF:
        return ""
    if reply[0] != function:
        return f"an FC{reply[0]} reply to FC{function}"
    if function in (1, 2, 3, 4, 23) and len(request) >= 5:
        quantity = int.from_bytes(request[3:5], "big")
        want = (quantity + 7) // 8 if function in (1, 2) else 2 * quantity
        got = reply[1] if len(reply) > 1 else 0
        if got != want:
            unit = "bit" if function in (1, 2) else "register"
            return f"{got} data bytes for {quantity} {unit}(s) of FC{function}"
        if bytes(reply) == bytes(request):  # (registers 512, 1024, ...: it looks like one)
            return f"the FC{function} request itself (an adapter's echo)"
    elif function in _ECHO_REPLY or function in _ECHO_HEAD_REPLY:
        echo = bytes(request) if function in _ECHO_REPLY else bytes(request[:5])
        if bytes(reply) != echo:
            return f"an FC{function} reply that is not the request's echo ({bytes(reply).hex(' ')})"
    return ""


class ReplyScan(NamedTuple):
    span: Optional[tuple[int, int]]  # buf[start:end] is the reply (None: not found)
    pending: bool  # a frame from the unit has begun and may still be completed
    started: bool  # a frame from the unit began in buf at all
    rejected: str = ""  # why the last whole frame from the unit was not the reply


def find_reply(buf: bytes | bytearray, unit: int, request: bytes, *,
               quiet: bool = False) -> ReplyScan:
    """Look for the reply to ``request`` (a PDU sent to ``unit``) in ``buf``, the bytes read
    off the line since it was sent. They may begin with bytes no request is waiting for
    (the late tail of an earlier reply, noise), which are skipped.

    A reply starts with ``unit`` and the request's function code (or its exception code),
    is as long as its header says (rtu_reply_length), passes its CRC and answers the
    request (reply_mismatch); a whole frame that answers something else is skipped too.
    ``quiet``: the line has gone quiet since buf's last byte, so a frame whose length its
    header does not give, or that fails its CRC at that length (a slave that miscounts),
    may end with buf: it is then tried as a whole too."""
    function = request[0] if request else 0
    starts = (function, (function | 0x80) & 0xFF)
    pending = started = False
    rejected = ""
    for start in range(len(buf) - 1):
        if buf[start] != unit or buf[start + 1] not in starts:
            continue
        started = True
        length = rtu_reply_length(buf[start:start + 4])
        ends = []
        if length is None:
            pending = True  # it ends where the line goes quiet
        elif length <= MAX_ADU:
            if start + length <= len(buf):
                ends.append(start + length)
            else:
                pending = True
        if quiet and len(buf) - start <= MAX_ADU and len(buf) not in ends:
            ends.append(len(buf))
        for end in ends:
            try:
                _unit, pdu = rtu_unwrap(bytes(buf[start:end]))
            except ValueError:
                continue
            why = reply_mismatch(request, pdu)
            if not why:
                return ReplyScan((start, end), pending, started, rejected)
            rejected = why
    return ReplyScan(None, pending, started, rejected)


def build_tcp_adu(txn: int, unit: int, pdu: bytes) -> bytes:
    """Build a Modbus/TCP ADU (MBAP header + PDU)."""
    length = len(pdu) + 1  # unit id + PDU
    return (bytes([(txn >> 8) & 0xFF, txn & 0xFF, 0, 0,
                   (length >> 8) & 0xFF, length & 0xFF, unit & 0xFF]) + pdu)


def take_tcp_adu(buf: bytearray) -> tuple[int, int, bytes] | None:
    """Pop one complete Modbus/TCP ADU from a streaming buffer.

    Returns (txn, unit, pdu) and removes the consumed bytes from ``buf``; returns
    None if a full frame isn't buffered yet. Raises ValueError on a framing error
    (non-zero protocol id, or a length that leaves no function code or goes past the
    largest PDU) so the caller can drop the peer.
    """
    if len(buf) < MBAP_LEN:
        return None
    txn = (buf[0] << 8) | buf[1]
    proto = (buf[2] << 8) | buf[3]
    length = (buf[4] << 8) | buf[5]
    unit = buf[6]
    if proto != 0:
        raise ValueError("not Modbus/TCP (protocol id != 0)")
    if not (2 <= length <= MAX_PDU + 1):  # unit id + at least a function code
        raise ValueError(f"invalid MBAP length {length}")
    total = MBAP_LEN + (length - 1)  # length counts unit id, already in the header
    if len(buf) < total:
        return None
    pdu = bytes(buf[MBAP_LEN:total])
    del buf[:total]
    return txn, unit, pdu


def take_rtu_request(buf: bytearray, quiet: bool = False) -> tuple[int, bytes] | None:
    """Pop one RTU request (RTU over TCP: a master's bytes, its frames with their CRC) from a
    streaming buffer: (unit, pdu), or None if it is not whole yet. Its function code gives its
    length; one of a function whose request length is not known ends where the master pauses
    (``quiet``: nothing has come for a while). Raises ValueError for one whose CRC is wrong or
    that is longer than any frame, so the caller can drop the peer: nothing tells where the
    next one begins."""
    if len(buf) < 4:
        return None
    length = rtu_request_length(buf)
    if length is None:
        if not quiet and len(buf) <= MAX_ADU:
            return None
        length = len(buf)
    if length > MAX_ADU:
        raise ValueError(f"an RTU request of {length} bytes")
    if len(buf) < length:
        return None
    frame = bytes(buf[:length])
    unit, pdu = rtu_unwrap(frame)
    del buf[:length]
    return unit, pdu


def request_framing(buf: bytes | bytearray, quiet: bool = False) -> str:
    """Whether a connection's first request is Modbus/TCP ("tcp") or RTU over TCP ("rtu"), or
    "" while its bytes don't tell. RTU is tried first: a CRC that is right at the length the
    function code gives is no coincidence (1 in 65536), while the RTU request 01 03 00 00 00 02
    C4 0B also reads as a Modbus/TCP one. ``quiet``: the master has paused. Raises ValueError
    for bytes that are neither.

    While what came is the beginning of a right RTU request it is never taken for a Modbus/TCP
    one, whole as that may look: an FC16 write to register 0 cut after 12 bytes would become
    another write to another unit. The rest is waited for (the caller bounds that time). And a
    Modbus/TCP request has to be as long as its function says, and what follows it to go on as
    Modbus/TCP, so that a damaged RTU write is refused rather than read as one."""
    if len(buf) < 4:
        return ""
    length = rtu_request_length(buf)
    end = len(buf) if length is None else length
    if end <= min(len(buf), MAX_ADU):
        try:
            rtu_unwrap(bytes(buf[:end]))
            return "rtu"
        except ValueError:
            pass
    # may more bytes still make it an RTU request?
    rtu_open = len(buf) <= MAX_ADU if length is None else len(buf) < length <= MAX_ADU
    tcp_open, tcp_whole = _tcp_requests(buf)
    if tcp_whole and (length is None or not rtu_open or not _rtu_consistent(buf)):
        return "tcp"
    if not tcp_open and (not rtu_open or (quiet and length is None)):
        raise ValueError("neither Modbus/TCP nor RTU with a right CRC")
    if len(buf) > MAX_ADU + MBAP_LEN:
        raise ValueError("neither Modbus/TCP nor RTU")
    return ""


def _rtu_consistent(buf: bytes | bytearray) -> bool:
    """Whether the beginning of an RTU request agrees with itself: the quantity of FC15, FC16
    and FC23 is one that is allowed, and the byte count (once it is there) goes with it."""
    def quantity(at: int) -> int:
        return int.from_bytes(buf[at:at + 2], "big")
    function = buf[1]
    if function == 15 and len(buf) >= 7:
        return 1 <= quantity(4) <= 1968 and buf[6] == (quantity(4) + 7) // 8
    if function == 16 and len(buf) >= 7:
        return 1 <= quantity(4) <= 123 and buf[6] == 2 * quantity(4)
    if function == 23:
        return (len(buf) < 6 or 1 <= quantity(4) <= 125) and (len(buf) < 11 or (
            1 <= quantity(8) <= 121 and buf[10] == 2 * quantity(8)))
    return True


def _tcp_requests(buf: bytes | bytearray) -> tuple[bool, bool]:
    """(whether ``buf`` can be Modbus/TCP requests one after the other, whether the first is
    whole)."""
    at, whole = 0, False
    while at < len(buf):
        head = buf[at:at + MBAP_LEN + 1]
        if any(head[2:4]):
            return False, False
        if len(head) < 6:
            break
        size = int.from_bytes(head[4:6], "big")
        if not 2 <= size <= MAX_PDU + 1 or (len(head) > MBAP_LEN
                                            and not 1 <= head[MBAP_LEN] <= 127):
            return False, False
        if at + 6 + size > len(buf):
            break
        # (as an RTU frame: the unit, the PDU and two bytes for the CRC)
        need = rtu_request_length(buf[at + 6:at + 6 + size] + b"\0\0")
        if size < 3 if need is None else (need != size + 2 and head[MBAP_LEN] != DIAGNOSTICS):
            return False, False     # (an unknown function without data is no first request)
        whole = True
        at += 6 + size
    return True, whole


class RequestReader:
    """A master's requests from the bytes of its connection. ``framing``: "tcp" (Modbus/TCP),
    "rtu" (RTU over TCP), or "auto": told by its first request, then for good."""

    def __init__(self, framing: str = "tcp") -> None:
        self.framing = "" if framing == "auto" else framing
        self.buf = bytearray()

    def take(self, quiet: bool = False) -> tuple[int | None, int, bytes] | None:
        """The next whole request, (transaction id, unit, pdu) (None for the id: RTU), or
        None. ``quiet``: the master has sent nothing for RTU_PAUSE_S. Raises ValueError for a
        framing error (the peer can only be dropped)."""
        if not self.framing:
            self.framing = request_framing(self.buf, quiet)
        if self.framing == "tcp":
            return take_tcp_adu(self.buf)
        request = take_rtu_request(self.buf, quiet) if self.framing == "rtu" else None
        return None if request is None else (None, *request)

    @property
    def wants_pause(self) -> bool:
        """Whether a pause of the master would end what it has sent so far."""
        return bool(self.buf) and self.framing != "tcp"

    def answer(self, txn: int | None, unit: int, pdu: bytes) -> bytes:
        return rtu_wrap(unit, pdu) if txn is None else build_tcp_adu(txn, unit, pdu)


# "auto": the first request of a connection has to be whole, and so tell its framing, this long
# after its first byte
FIRST_REQUEST_S = 3.0
RTU_PAUSE_S = 0.05  # RTU over TCP: a pause this long ends a request of unknown length


def exception_pdu(function: int, code: int) -> bytes:
    """A Modbus exception PDU: function|0x80 followed by the exception code.
    Code 0x0B = gateway target device failed to respond (RTU timeout), 0x0A = gateway
    path unavailable (the serial port is down)."""
    return bytes([(function | 0x80) & 0xFF, code & 0xFF])


ILLEGAL_FUNCTION = 0x01       # exception code: the function is not allowed here
ILLEGAL_DATA_ADDRESS = 0x02   # exception code: an address the slave does not have
ILLEGAL_DATA_VALUE = 0x03     # exception code: a value (or quantity) it does not take
GATEWAY_PATH_UNAVAILABLE = 0x0A  # exception code: no path to the slaves (the port is down)
GATEWAY_TARGET_FAILED = 0x0B  # exception code for a non-responding RTU slave

# Requests that only read (Modbus Application Protocol v1.1b3): what a read-only gateway
# still forwards. FC1-4 read bits/registers; 7 read exception status, 11/12 comm event
# counter/log, 17 report server id, 20 read file record, 24 read FIFO queue.
_READ_FUNCTIONS = frozenset({1, 2, 3, 4, 7, 11, 12, 17, 20, 24})
DIAGNOSTICS = 8               # FC8: some sub-functions restart a slave or silence it
# ... so only the ones that return data: query data echo, diagnostic register, counters
_READ_DIAGNOSTICS = frozenset({0x00, 0x02, *range(0x0B, 0x13)})
ENCAPSULATED_INTERFACE = 43   # FC43: only MEI type 14 (read device identification) reads
READ_DEVICE_ID = 0x0E


def is_read_request(pdu: bytes) -> bool:
    """True if a request PDU only reads. False for writes (FC5/6/15/16, 21-23), state-changing
    diagnostics (restart, listen-only, clear counters), other FC43 types, the user-defined
    and every unknown function code, and an empty PDU: anything not known to be a read."""
    if not pdu:
        return False
    function = pdu[0]
    if function in _READ_FUNCTIONS:
        return True
    if function == DIAGNOSTICS:
        return len(pdu) >= 3 and int.from_bytes(pdu[1:3], "big") in _READ_DIAGNOSTICS
    if function == ENCAPSULATED_INTERFACE:
        return len(pdu) >= 2 and pdu[1] == READ_DEVICE_ID
    return False


def read_request_whole(pdu: bytes) -> bool:
    """True if a read request (is_read_request) is exactly as long as its function says.
    A slave that frames requests by their length would take what follows a shorter one for
    a request of its own."""
    function = pdu[0] if pdu else 0
    if function in (1, 2, 3, 4, DIAGNOSTICS):
        return len(pdu) == 5
    if function == 20:
        return len(pdu) >= 2 and len(pdu) == 2 + pdu[1]
    if function == _READ_FIFO_QUEUE:
        return len(pdu) == 3
    if function == ENCAPSULATED_INTERFACE:
        return len(pdu) == 4
    return len(pdu) == 1  # FC7, 11, 12, 17


# ---------------------------------------------------------------------------
# Register polling helpers (Modbus master: read registers, decode values)
# ---------------------------------------------------------------------------
def read_pdu(function: int, address: int, count: int) -> bytes:
    """Build a read-registers request PDU (function 3 or 4)."""
    return bytes([function & 0xFF, (address >> 8) & 0xFF, address & 0xFF,
                  (count >> 8) & 0xFF, count & 0xFF])


class SlaveException(ValueError):
    """A slave's exception reply; ``code``: its exception code."""

    def __init__(self, code: int) -> None:
        super().__init__(f"modbus exception 0x{code:02x}")
        self.code = code


def response_data(pdu: bytes, function: int) -> bytes:
    """Return the data bytes of a read-response PDU. Raises ValueError on a Modbus
    exception PDU (function|0x80) or a malformed/short frame."""
    if not pdu:
        raise ValueError("empty PDU")
    if pdu[0] == ((function | 0x80) & 0xFF):
        code = pdu[1] if len(pdu) > 1 else 0
        raise SlaveException(code)
    if pdu[0] != function or len(pdu) < 2:
        raise ValueError("unexpected response function")
    byte_count = pdu[1]
    data = pdu[2:2 + byte_count]
    if len(data) != byte_count:
        raise ValueError("short response data")
    return data


_DTYPE_REGS = {"uint16": 1, "int16": 1, "uint32": 2, "int32": 2, "float32": 2,
               "int64": 4, "uint64": 4, "float64": 4}
DTYPES = tuple(_DTYPE_REGS)
_DTYPE_FMT = {"uint16": ">H", "int16": ">h", "uint32": ">I", "int32": ">i", "float32": ">f",
              "int64": ">q", "uint64": ">Q", "float64": ">d"}
MAX_READ_REGISTERS = 125       # FC3/FC4: the most registers one read may ask for

# How a device lays out a value's bytes in its registers, one letter per byte, A the most
# significant: ABCD is the Modbus convention (each register high byte first, the high
# register first); CDAB has the registers the other way round ("word swap", common for
# 32-bit values), BADC the bytes of each register swapped, DCBA both (little-endian). For a
# 64-bit value the same rule holds for its four registers (CDAB: the lowest one first).
WORD_ORDERS = ("ABCD", "CDAB", "BADC", "DCBA")


def dtype_registers(dtype: str) -> int:
    if dtype not in _DTYPE_REGS:
        raise ValueError(f"unknown dtype {dtype!r}")
    return _DTYPE_REGS[dtype]


def word_order(data: bytes, order: str) -> bytes:
    """Register bytes laid out as ``order`` (see WORD_ORDERS) rearranged to ABCD, or ABCD
    bytes to ``order``: the same rearrangement works both ways."""
    if order == "ABCD":
        return bytes(data)
    if order == "DCBA":
        return bytes(data[::-1])
    words = [bytes(data[i:i + 2]) for i in range(0, len(data), 2)]
    if order == "CDAB":
        return b"".join(reversed(words))
    if order == "BADC":
        return b"".join(w[::-1] for w in words)
    raise ValueError(f"unknown word order {order!r}")


def decode_value(data: bytes, dtype: str, scale: float = 1.0, order: str = "ABCD"):
    """Decode the first `dtype` value from register bytes laid out as `order` (big-endian,
    high register first by default), multiplied by `scale`. Integers stay integers when
    scale is 1; floats/scaled values are floats."""
    need = dtype_registers(dtype) * 2
    chunk = data[:need]
    if len(chunk) < need:
        raise ValueError("not enough data for dtype")
    value = struct.unpack(_DTYPE_FMT[dtype], word_order(chunk, order))[0]
    if scale and scale != 1.0:
        return value * scale
    return value


def decode_string(data: bytes, order: str = "ABCD") -> str:
    """Text held in registers, two characters each: the first in the high byte (ABCD, CDAB)
    or in the low byte (BADC, DCBA, as some devices store it). It ends at the first NUL;
    trailing spaces (padding) are dropped, and bytes that are not UTF-8 read as U+FFFD."""
    raw = word_order(data, "BADC") if order in ("BADC", "DCBA") else bytes(data)
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace").rstrip(" ")


def register_bit(data: bytes, bit: int) -> bool:
    """One bit of the first register in ``data`` (0 = the least significant)."""
    if len(data) < 2:
        raise ValueError("not enough data for a register")
    return bool(int.from_bytes(data[:2], "big") >> bit & 1)


# ---------------------------------------------------------------------------
# Bit reads and writes (Modbus master: FC1/2 read bits, FC5/6/15/16 write)
# ---------------------------------------------------------------------------
READ_COILS = 1                 # read coils (read/write bits)
READ_DISCRETE_INPUTS = 2       # read discrete inputs (read-only bits)
WRITE_SINGLE_COIL = 5
WRITE_SINGLE_REGISTER = 6
WRITE_MULTIPLE_COILS = 15
WRITE_MULTIPLE_REGISTERS = 16

# quantity limits from the Modbus spec: they keep every PDU within MAX_PDU
MAX_READ_BITS = 2000           # FC1/FC2
MAX_WRITE_COILS = 1968         # FC15
MAX_WRITE_REGISTERS = 123      # FC16

_WRITE_FUNCTIONS = (WRITE_SINGLE_COIL, WRITE_SINGLE_REGISTER,
                    WRITE_MULTIPLE_COILS, WRITE_MULTIPLE_REGISTERS)


def _check_int(value: object, lo: int, hi: int, what: str) -> int:
    """Return ``value`` if it is an int in lo..hi, else raise ValueError. bool is
    rejected too: True as an address or register value is a caller bug, not 1."""
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"{what} must be an integer {lo}..{hi}, got {value!r}")
    return value


def _check_span(address: int, count: int) -> None:
    """Validate a start address and that address..address+count-1 stays inside the
    16-bit address space (the PDU can't express anything past 65535)."""
    _check_int(address, 0, 0xFFFF, "address")
    if address + count > 0x10000:
        raise ValueError(f"address {address} + quantity {count} runs past address 65535")


def _coil_state(value: object, what: str) -> bool:
    """A coil state must be a bool (or 0/1): a stray truthy value such as the string
    "0" must never switch an output ON."""
    if not isinstance(value, int) or value not in (0, 1):
        raise ValueError(f"{what} must be True/False (or 1/0), got {value!r}")
    return bool(value)


def read_bits_pdu(function: int, address: int, count: int) -> bytes:
    """Build a read-coils (FC1) or read-discrete-inputs (FC2) request PDU; same layout
    as read_pdu, with a quantity of 1..2000 bits. Raises ValueError on a bad argument."""
    if function not in (READ_COILS, READ_DISCRETE_INPUTS):
        raise ValueError(f"read_bits_pdu needs function {READ_COILS} or "
                         f"{READ_DISCRETE_INPUTS}, got {function!r}")
    _check_int(count, 1, MAX_READ_BITS, "bit count")
    _check_span(address, count)
    return read_pdu(function, address, count)


def decode_bits(data: bytes, count: int) -> list[bool]:
    """Unpack ``count`` bit states from FC1/FC2 response data (see response_data):
    bit 0 (the LSB) of the first byte is the first, lowest-addressed bit. Raises
    ValueError if ``data`` holds fewer than ceil(count / 8) bytes."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"bit count must be a non-negative integer, got {count!r}")
    need = (count + 7) // 8
    if len(data) < need:
        raise ValueError(f"not enough data for {count} bits ({len(data)} of {need} bytes)")
    return [bool((data[i // 8] >> (i % 8)) & 1) for i in range(count)]


def write_single_coil_pdu(address: int, on: bool) -> bytes:
    """Build a write-single-coil (FC5) request PDU: ON is sent as 0xFF00, OFF as 0x0000."""
    _check_int(address, 0, 0xFFFF, "address")
    value = 0xFF00 if _coil_state(on, "coil state") else 0x0000
    return bytes([WRITE_SINGLE_COIL, address >> 8, address & 0xFF, value >> 8, value & 0xFF])


def write_single_register_pdu(address: int, raw: int) -> bytes:
    """Build a write-single-register (FC6) request PDU for a raw 16-bit value 0..65535
    (use encode_value for signed/scaled values)."""
    _check_int(address, 0, 0xFFFF, "address")
    _check_int(raw, 0, 0xFFFF, "register value")
    return bytes([WRITE_SINGLE_REGISTER, address >> 8, address & 0xFF, raw >> 8, raw & 0xFF])


def write_multiple_coils_pdu(address: int, values: list[bool]) -> bytes:
    """Build a write-multiple-coils (FC15) request PDU for 1..1968 coils starting at
    ``address``: quantity, byte count, then the states packed LSB-first."""
    states = [_coil_state(v, f"coil state [{i}]") for i, v in enumerate(values)]
    count = _check_int(len(states), 1, MAX_WRITE_COILS, "coil count")
    _check_span(address, count)
    packed = bytearray((count + 7) // 8)
    for i, on in enumerate(states):
        if on:
            packed[i // 8] |= 1 << (i % 8)
    return bytes([WRITE_MULTIPLE_COILS, address >> 8, address & 0xFF,
                  count >> 8, count & 0xFF, len(packed)]) + bytes(packed)


def write_multiple_registers_pdu(address: int, registers: list[int]) -> bytes:
    """Build a write-multiple-registers (FC16) request PDU for 1..123 raw 16-bit
    register values starting at ``address``."""
    regs = [_check_int(r, 0, 0xFFFF, f"register value [{i}]") for i, r in enumerate(registers)]
    count = _check_int(len(regs), 1, MAX_WRITE_REGISTERS, "register count")
    _check_span(address, count)
    data = b"".join(r.to_bytes(2, "big") for r in regs)
    return bytes([WRITE_MULTIPLE_REGISTERS, address >> 8, address & 0xFF,
                  count >> 8, count & 0xFF, len(data)]) + data


BROADCAST = 0  # unit 0: every slave on the line carries out a write, and none answers


def broadcast_reply(pdu: bytes) -> Optional[bytes]:
    """What a gateway answers a master for a broadcast (unit 0), which no slave answers:
    for a well-formed write, the reply each slave would give it as a unicast, its echo
    (FC5, FC6, FC22: the whole request; FC15, FC16: its first 5 bytes, as
    check_write_response expects). None for anything else."""
    function = pdu[0] if pdu else 0
    if function in (WRITE_SINGLE_COIL, WRITE_SINGLE_REGISTER) and len(pdu) == 5:
        return bytes(pdu)
    if function == 22 and len(pdu) == 7:  # mask write register
        return bytes(pdu)
    if (function in (WRITE_MULTIPLE_COILS, WRITE_MULTIPLE_REGISTERS) and len(pdu) >= 6
            and len(pdu) == 6 + pdu[5]):
        return bytes(pdu[:5])
    return None


def check_write_response(pdu: bytes, request: bytes) -> None:
    """Check a slave's reply to a write ``request`` PDU; returns None if the write was
    acknowledged. FC5/FC6 replies echo the request exactly, FC15/FC16 replies echo its
    function + start address + quantity (the first 5 bytes). Raises ValueError on a
    Modbus exception PDU (function|0x80), a short reply or any mismatch."""
    if len(request) < 5 or request[0] not in _WRITE_FUNCTIONS:
        raise ValueError("request is not a Modbus write PDU (FC5/6/15/16)")
    function = request[0]
    if not pdu:
        raise ValueError("empty PDU")
    if pdu[0] == function | 0x80:
        code = pdu[1] if len(pdu) > 1 else 0
        raise SlaveException(code)
    if pdu[0] != function:
        raise ValueError(f"unexpected response function 0x{pdu[0]:02x}")
    single = function in (WRITE_SINGLE_COIL, WRITE_SINGLE_REGISTER)
    expected = bytes(request) if single else bytes(request[:5])
    if len(pdu) < len(expected):
        raise ValueError(f"short write response ({len(pdu)} of {len(expected)} bytes)")
    if bytes(pdu) != expected:
        raise ValueError(f"write response {bytes(pdu).hex(' ')} does not match "
                         f"the request ({expected.hex(' ')})")


_INT_RANGE = {"uint16": (0, 0xFFFF), "int16": (-0x8000, 0x7FFF),
              "uint32": (0, 0xFFFFFFFF), "int32": (-0x80000000, 0x7FFFFFFF),
              "uint64": (0, (1 << 64) - 1), "int64": (-(1 << 63), (1 << 63) - 1)}


def encode_value(value: float, dtype: str, scale: float = 1.0,
                 order: str = "ABCD") -> list[int]:
    """Inverse of decode_value: the register words that hold ``value`` as ``dtype``, laid
    out as ``order`` (big-endian with the high word first by default).

    The raw value is value / scale (a scale of 0 or 1 means unscaled, exactly as in
    decode_value). float32 / float64 store it as is; integer dtypes round it to the
    nearest integer (ties to even, like round()). Raises ValueError for a non-number, NaN
    or infinity, or a raw value outside the dtype's range."""
    dtype_registers(dtype)  # ValueError for an unknown dtype
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"value must be a number, got {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"value must be a finite number, got {value!r}")
    raw: int | float = value
    if scale and scale != 1.0:
        if not math.isfinite(scale):
            raise ValueError(f"scale must be a finite number, got {scale!r}")
        try:
            raw = value / scale
        except OverflowError:  # an int too large to become a float
            raise ValueError(f"value {value!r} out of range for {dtype}") from None
        if not math.isfinite(raw):
            raise ValueError(f"value {value!r} / scale {scale!r} out of range for {dtype}")
    if dtype in ("float32", "float64"):
        try:  # float() first: a huge int then fails with OverflowError, not struct.error
            packed = struct.pack(_DTYPE_FMT[dtype], float(raw))
        except OverflowError:
            raise ValueError(f"value {value!r} out of range for {dtype}") from None
    else:
        lo, hi = _INT_RANGE[dtype]
        number = raw if isinstance(raw, int) else round(raw)
        if not lo <= number <= hi:
            digits = str(number)  # (a large float has up to 309 of them)
            digits = digits if len(digits) <= 40 else digits[:39] + "…"
            raise ValueError(f"value {value!r} (raw {digits}) out of range for {dtype} "
                             f"({lo}..{hi})")
        packed = struct.pack(_DTYPE_FMT[dtype], number)
    packed = word_order(packed, order)
    return [int.from_bytes(packed[i:i + 2], "big") for i in range(0, len(packed), 2)]
