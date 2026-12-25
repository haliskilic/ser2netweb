"""Traffic histories with known content for the History tab's tests (test_history_export,
test_history_web): a raw TCP mapping with sessions, a typed password, a line event, a gap
and a Modbus RTU exchange; a Modbus gateway; a CAN bus. Each is written by a HistoryStore
on a clock that moves 1 ms per reading, so the files (and every export of them) are the
same at every run.

    build_all(history_folder) -> {"mapping": key, "gateway": key, "can": key}
"""
from __future__ import annotations

import os
import random
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, Frame
from ser2netweb.engine.modbus import rtu_wrap
from ser2netweb.history.store import HistoryStore

MAPPING_ID, GATEWAY_ID, BUS_ID = "a00000000001", "a00000000002", "b00000000001"
MAPPING_KEY, GATEWAY_KEY, BUS_KEY = f"m-{MAPPING_ID}", f"m-{GATEWAY_ID}", f"c-{BUS_ID}"
START = 1_800_000_000 * 10**9   # 2027-01-15 08:00:00 UTC
SECRET = b"s3cret-pass"
REQ = rtu_wrap(1, bytes([3, 0, 0x10, 0, 2]))
RESP = rtu_wrap(1, bytes([3, 4, 0, 7, 0, 9]))


class Clock:
    """A wall clock that moves 1 ms at each reading of the test's own thread; the store's
    writer thread reads it without moving it (when that thread looks at it is up to the
    scheduler), and the steady clock goes with it."""

    def __init__(self, start: int = START) -> None:
        self.start = start
        self.n = 0
        self._main = threading.current_thread()

    def wall(self) -> int:
        if threading.current_thread() is self._main:
            self.n += 1
        return self.start + self.n * 1_000_000

    def ref(self) -> int:
        return self.start + self.n * 1_000_000


def _store(folder: str, key: str, label: str, kind: str, clock: Clock,
           segment_bytes: int = 0) -> HistoryStore:
    """(one segment unless `segment_bytes`: where a segment begins depends on the writer
    thread's timing, and every one begins with a SNAPSHOT record, which takes a number)"""
    return HistoryStore(os.path.join(folder, key), key, limit=50 * 1024 * 1024, label=label,
                        kind=kind, wall_ns=clock.wall, ref_ns=clock.ref,
                        segment_bytes=segment_bytes or None)


class _Tx:
    def __init__(self, ts: int, can_id: int, data: bytes, flags: int = 0) -> None:
        self.ts, self.can_id, self.data, self.flags = ts, can_id, data, flags


def build_mapping(folder: str) -> str:
    clock = Clock()
    st = _store(folder, MAPPING_KEY, "PLC-1", "mapping", clock)
    st.event("port-open", port="/dev/ttyUSB0")
    s1 = st.open_session("raw", "10.0.0.5:51234", "ali", "operator", may_write=True)
    st.to_device(s1, b"login: ali\r\n")
    st.from_device(b"Password: ")
    st.to_device(s1, SECRET + b"\r\n")
    st.from_device(b"\x1b[32mOK\x1b[0m \xc3\xbc\r\n")
    st.close_session(s1, "client-closed", bytes_in=26, bytes_out=22)
    s2 = st.open_session("telnet", "10.0.0.6:40000", "", "", may_write=True)
    st.to_device(s2, REQ)
    st.from_device(RESP[:4])
    st.from_device(RESP[4:])
    st.lost(12, "bytes", "queue-full")
    st.event("baud-change", user="veli", sid=s2, baudrate=19200)
    for i in range(40):   # (enough for several blocks and segments)
        st.from_device(b"tick %03d\r\n" % i)
    st.open_session("console", "192.0.2.10:6000", "admin", "admin")   # (closed: shutdown)
    st.close()
    return MAPPING_KEY


def build_gateway(folder: str) -> str:
    clock = Clock(START + 10**12)
    st = _store(folder, GATEWAY_KEY, "Modbus-GW", "mapping", clock)
    s1 = st.open_session("modbus-tcp", "10.0.0.7:5020", "", "")
    st.to_device(s1, REQ)
    st.from_device(RESP, s1, unit=1, tid=5)
    st.to_device(s1, rtu_wrap(2, bytes([6, 0, 1, 0, 3])))
    st.from_device(rtu_wrap(2, bytes([0x86, 0x02])), s1, unit=2, tid=6)
    bad = REQ[:-1] + bytes([REQ[-1] ^ 0x55])
    st.to_device(s1, bad)
    st.close_session(s1, "client-closed", bytes_in=20, bytes_out=18)
    st.close()
    return GATEWAY_KEY


def build_can(folder: str) -> str:
    clock = Clock(START + 2 * 10**12)
    st = _store(folder, BUS_KEY, "bench", "can", clock)
    s1 = st.open_session("native", "10.0.0.8:4000", "veli", "operator")
    t = START + 2 * 10**12 + 5 * 10**6
    st.can_rx([Frame(1, t, 0, 0x123, 0, 2, b"\x01\x02", 0),
               Frame(2, t + 10**6, 0, 0x18FF50E5 | CAN_EFF_FLAG, 0, 8, bytes(range(8)), 0),
               Frame(3, t + 2 * 10**6, 0, 0x1F0, F_FD | F_BRS, 12, bytes(range(12)), 0),
               Frame(4, t + 3 * 10**6, 0, 0x7DF | CAN_RTR_FLAG, 0, 0, b"", 0),
               Frame(5, t + 4 * 10**6, 0, CAN_ERR_FLAG | 0x80, 0, 8, bytes(8), 0)])
    st.can_tx(s1, _Tx(t + 6 * 10**6, 0x7E0, b"\x02\x10\x03"), "ok")
    st.can_tx(s1, _Tx(t + 7 * 10**6, 0x7E1, b"\x02\x10\x03"), "refused")
    st.event("bus-state", state="error-passive")
    st.close_session(s1, "client-closed", frames_in=5, frames_out=2)
    st.close()
    return BUS_KEY


def build_many(folder: str, key: str = "m-a00000000009", n: int = 3000) -> str:
    """A line with many records in several segments (its record numbers vary a little from
    run to run: see _store)."""
    clock = Clock(START + 3 * 10**12)
    st = _store(folder, key, "many", "mapping", clock, segment_bytes=16 * 1024)
    sid = st.open_session("raw", "10.0.0.9:1000", "op", "operator")
    rng = random.Random(7)   # (bytes that don't compress: many blocks and segments)
    for i in range(n):
        if i % 2:
            st.to_device(sid, b"cmd %05d " % i + rng.randbytes(24))
        else:
            st.from_device(b"reply %05d " % i + rng.randbytes(40))
        if i % 100 == 99:   # (the writer keeps up: a segment's SNAPSHOT has the time of the
            st.flush().result(30)   # records around it)
    st.close_session(sid, "client-closed")
    st.close()
    return key


def build_all(folder: str) -> dict[str, str]:
    os.makedirs(folder, exist_ok=True)
    return {"mapping": build_mapping(folder), "gateway": build_gateway(folder),
            "can": build_can(folder)}
