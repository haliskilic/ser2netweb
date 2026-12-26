"""The edges of the CAN recordings (ser2netweb/can/record.py), called directly on a hub
stand-in that the test drives frame by frame (no simulated bus, no timing races):

  * trace files: a bus's file list (bad id, no folder, foreign names, entries that vanish),
    retention when a file can't be deleted or is gone already; TraceFiles refuses a format
    it can't write, writes python-can's candump / CSV, a pcapng interface description and
    drop count, looks at the free space every SPACE_CHECK_BYTES (and closes the file,
    readable, when the disk is full), and survives a writer that fails to note, flush or
    close and a file that can't be opened (no empty file left behind);
  * the specs: every refusal of CaptureSpec, ExportSpec, Trigger and FrameFilter, the
    texts triggers describe themselves with, the frame and error tests, signal conditions;
  * the ring: seq_at_time on an empty ring and on one that moves while it is searched,
    ring_frames stopping a second past end_ns, export_ring's python-can dialects, cancel,
    a filter that keeps nothing, and the notes for frames that left the ring;
  * BLF without python-can: refused for captures and exports (and a broken install), a
    continuous trace written as candump with a warning;
  * captures: the bus stopping while armed (an error) or while recording (done, the file
    kept), watchers that fail to stop, frames before a manual start, max_s with the ring
    caught up, a stop trigger in the middle of a batch, bus states learned while armed and
    from state events, an external stop trigger with post time (frames already taken from
    the ring are not written twice), gaps the ring no longer has counted and noted, write /
    flush / close failures pausing and resuming with notes;
  * continuous trace: a closed hub ends it, an unexpected error is logged, retention at a
    new file (nothing to keep, busy files unknown);
  * exports: the folder missing or not a folder, BLF failing at run time;
  * RecordManager: signal and serial triggers (a serial line through a tap fires a
    capture), history replays without a history or while another one starts, uploads,
    timeline refusals and the number kept, job control by owner / admin, stop_all,
    deletion and maintenance errors and logs.

Pure Python: binds nothing, no subprocesses. Run: python3 tests/can/test_can_record_edge.py
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import gzip
import io
import itertools
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._optional import need

from ser2netweb import storage
from ser2netweb.can import record as rec
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.decode.dbc import MessageDef, SignalDef
from ser2netweb.can.errors import (CAN_ERR_ACK, CAN_ERR_BUSOFF, CAN_ERR_CRTL,
                                   CAN_ERR_CRTL_RX_PASSIVE, CAN_ERR_CRTL_RX_WARNING)
from ser2netweb.can.formats import open_reader, read_frames
from ser2netweb.can.frame import CAN_ERR_FLAG, F_RAW_DLC_SHIFT, F_TX, Frame
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.record import (Capture, CaptureSpec, ContinuousTrace, ExportJob,
                                   ExportSpec, FrameFilter, RecordManager, TraceFiles, Trigger,
                                   bus_files, export_ring, new_trace_path, prune_bus_files,
                                   ring_frames, seq_at_time, signal_test)
from ser2netweb.config import AppConfig

T0 = 1_764_410_400_000_000_000     # 2025-11-29 10:00:00 UTC
MID = "ser000000001"


# ---------------------------------------------------------------------------- helpers
def _wait(predicate, timeout=10.0, what=""):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or predicate}")
        time.sleep(0.005)


def _bus(bid="fake00000001", **extra):
    return CanBusConfig.from_dict({"id": bid, "name": "Fake bench",
                                   "adapter": {"backend": "sim", "channel": "fakecan0"},
                                   **extra})


class FakeHub:
    """What a recording needs of a CanHub: its bus, state, ring (recent) and sessions,
    whose sinks get exactly the batches and events the test hands them."""

    def __init__(self, bus=None):
        self.bus = bus or _bus()
        self.state = "running"
        self.ring: list[Frame] = []
        self.sinks: dict[int, object] = {}
        self.on_open: list[Frame] = []      # delivered to a session the moment it opens
        self._ids = itertools.count(1)
        self._seq = 0
        self._lock = threading.Lock()

    def open_session(self, kind, user, role, peer, may_tx, sink, **_kw):
        s = SimpleNamespace(id=next(self._ids), user=user)
        with self._lock:
            self.sinks[s.id] = sink
        if self.on_open:
            sink.frames(list(self.on_open))
        return s

    def close_session(self, s):
        with self._lock:
            self.sinks.pop(s.id, None)

    def recent(self, after, count):
        with self._lock:
            return [f for f in self.ring if f.seq > after][:count]

    def make(self, can_id, data=b"", ts=None, flags=0, skip=0):
        """A new frame of the bus (after `skip` sequence numbers that never reach the ring)."""
        self._seq += 1 + skip
        return Frame(self._seq, ts if ts is not None else time.time_ns(), 0, can_id, flags,
                     len(data), bytes(data), 0)

    def add(self, frames, deliver=True):
        with self._lock:
            self.ring += frames
            sinks = list(self.sinks.values())
        if deliver:
            for sink in sinks:
                sink.frames(list(frames))
        return frames

    def deliver(self, frames):
        """Hands frames to the sessions only (copies of frames the ring had already)."""
        with self._lock:
            sinks = list(self.sinks.values())
        for sink in sinks:
            sink.frames(list(frames))

    def event(self, kind, data):
        with self._lock:
            sinks = list(self.sinks.values())
        for sink in sinks:
            sink.event(kind, data)


class Fast(Capture):
    TICK_S = 0.02
    FLUSH_S = 0.05
    RETRY_S = 0.05


class FastTrace(ContinuousTrace):
    TICK_S = 0.02
    FLUSH_S = 0.05
    RETRY_S = 0.05


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def text(self, level=logging.DEBUG):
        return "\n".join(r.getMessage() for r in self.records if r.levelno >= level)


def _logger(name):
    lg = logging.getLogger(f"test_can_record_edge.{name}")
    lg.propagate = False
    lg.setLevel(logging.DEBUG)
    for h in list(lg.handlers):
        lg.removeHandler(h)
    h = ListHandler()
    lg.addHandler(h)
    return lg, h


def _err_frame(hub, crtl=0, classes=CAN_ERR_CRTL):
    return hub.make(CAN_ERR_FLAG | classes, bytes([0, crtl, 0, 0, 0, 0, 0, 0]))


@contextlib.contextmanager
def no_python_can(broken=False):
    """python-can missing (import fails), or broken (a module without a spec)."""
    saved = {k: v for k, v in sys.modules.items() if k == "can" or k.startswith("can.")}
    for k in saved:
        del sys.modules[k]
    if broken:
        mod = types.ModuleType("can")
        mod.__spec__ = None
        sys.modules["can"] = mod
    else:
        sys.modules["can"] = None
    try:
        yield
    finally:
        sys.modules.pop("can", None)
        sys.modules.update(saved)


class Faults:
    """What the writers opened meanwhile raise (an exception instance, or None); how
    many flushes went through."""

    def __init__(self):
        self.open = self.write = self.note = self.flush = self.close = None
        self.flushes = 0


class FaultyWriter:
    def __init__(self, inner, faults):
        self.inner, self.faults = inner, faults

    @property
    def size(self):
        return self.inner.size

    def _maybe(self, what):
        e = getattr(self.faults, what)
        if e is not None:
            raise e

    def write(self, frames, bus=""):
        self._maybe("write")
        self.inner.write(frames, bus)

    def note(self, text):
        self._maybe("note")
        return self.inner.note(text)

    def flush(self):
        self._maybe("flush")
        self.inner.flush()
        self.faults.flushes += 1

    def close(self):
        self._maybe("close")
        self.inner.close()


@contextlib.contextmanager
def faulty_writers(faults):
    """A disk that fails when the test says so: the writers TraceFiles opens raise
    `faults`' errors."""
    real = rec.open_writer

    def opener(fmt, out, **opts):
        if faults.open is not None:
            raise faults.open
        return FaultyWriter(real(fmt, out, **opts), faults)

    rec.open_writer = opener
    try:
        yield
    finally:
        rec.open_writer = real


@contextlib.contextmanager
def patched(obj, name, value):
    real = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, real)


class Space:
    """storage.check_space as the test says: full or not; counts the calls."""

    def __init__(self):
        self.full = False
        self.calls = 0

    def __call__(self, path, resuming=False):
        self.calls += 1
        if self.full:
            raise storage.LowSpace(errno.ENOSPC, "the disk is almost full (test)")


def _lines(path):
    with open(path, encoding="utf-8") as f:
        return f.read().splitlines()


def _datas(path):
    return [r.frame.data for r in read_frames(path)]


def _tmp(prefix):
    return tempfile.mkdtemp(prefix=f"s2n_rec_edge_{prefix}_")


def _err(fn, code=None, text=""):
    try:
        fn()
    except JobError as e:
        assert code is None or e.code == code, (e.code, e.detail)
        assert text in e.detail, (text, e.detail)
        return e
    raise AssertionError(f"no JobError ({code}: {text})")


def _value_error(fn, text):
    try:
        fn()
    except ValueError as e:
        assert text in str(e), (text, str(e))
        return
    raise AssertionError(f"no ValueError ({text})")


# ---------------------------------------------------------------------------- files
def test_bus_files_and_retention_errors():
    d = _tmp("files")
    try:
        assert bus_files(d, "../etc") == [], "an invalid bus id lists nothing"
        assert bus_files(os.path.join(d, "missing"), "bus1") == [], "no folder: no files"
        names = ["bus1-a-20250101T000000Z.log", "bus1-b-20250101T000001Z.csv.gz",
                 "bus1-c-20250101T000002Z.bin", "bus10-x-20250101T000000Z.log"]
        for i, name in enumerate(names):
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"x" * (10 + i))
            os.utime(os.path.join(d, name), (1000 + i, 1000 + i))
        os.mkdir(os.path.join(d, "bus1-folder.log"))
        got = bus_files(d, "bus1")
        assert [(f["name"], f["format"], f["gzip"]) for f in got] == [
            (names[0], "candump", False), (names[1], "csv", True), (names[2], "", False)], got
        # an entry that is gone between the listing and its stat is passed over
        real_scandir = os.scandir

        class Vanished:
            name = "bus1-gone-20250101T000003Z.log"
            path = os.path.join(d, name)

            def stat(self, follow_symlinks=True):
                raise FileNotFoundError(errno.ENOENT, "gone", self.path)

        def scandir(path):
            return list(real_scandir(path)) + [Vanished()]
        with patched(os, "scandir", scandir):
            assert [f["name"] for f in bus_files(d, "bus1")] == names[:3]

        # retention: a file already gone counts as deleted, one that can't be deleted stays
        # and the next oldest goes instead (max_bytes)
        real_remove = os.remove
        calls = []

        def remove(path):
            calls.append(os.path.basename(path))
            if path.endswith(names[0]):
                real_remove(path)
                raise FileNotFoundError(errno.ENOENT, "gone meanwhile", path)
            if path.endswith(names[1]):
                raise PermissionError(errno.EACCES, "Permission denied", path)
            real_remove(path)
        with patched(os, "remove", remove):
            gone = prune_bus_files(d, "bus1", max_bytes=12, now=2000)
        assert gone == [names[0], names[2]], gone
        assert calls == names[:3], calls
        assert sorted(os.listdir(d)) == sorted([names[1], names[3], "bus1-folder.log"])
        # by age: a file that can't be deleted is kept and counted against max_bytes
        with patched(os, "remove", remove):
            assert prune_bus_files(d, "bus1", max_age_s=10, max_bytes=1, now=5000) == []
        assert os.path.exists(os.path.join(d, names[1]))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("files: bad id / no folder list nothing, unknown extensions have no format, a "
          "vanished entry is passed over; retention counts a file gone meanwhile as deleted "
          "and keeps one it can't delete  OK")


def test_trace_files_formats():
    d = _tmp("tf")
    try:
        _value_error(lambda: TraceFiles(d, "bus1", "x", "pcap"), "not a format CAN traces")
        _value_error(lambda: TraceFiles(d, "bus1", "x", "blf", gz=True), "compressed already")
        f = Frame(1, T0, 0, 0x123, 12 << F_RAW_DLC_SHIFT, 8, bytes(range(8)), 0)
        # python-can's candump: no raw DLC, no comments at all
        tf = TraceFiles(d, "bus1", "pc", "candump", python_can=True)
        tf.note("not written")
        tf.flush()                       # nothing open: nothing to flush
        tf.write([f])
        tf.note("not written either")
        tf.close()
        assert tf.files and _lines(os.path.join(d, tf.files[0])) == [
            "(1764410400.000000) can0 123#0001020304050607 R"], _lines(os.path.join(d, tf.files[0]))
        # python-can's CSV dialect
        tf = TraceFiles(d, "bus1", "pcsv", "csv", python_can=True)
        tf.write([f])
        tf.close()
        lines = _lines(os.path.join(d, tf.files[0]))
        assert lines[0] == "timestamp,arbitration_id,extended,remote,error,dlc,data", lines
        assert lines[1].startswith("1764410400.0,0x123,0,0,0,12,"), lines
        # pcapng: the bus's description on its interface, frames lost before the next
        # packet as its drop count
        tf = TraceFiles(d, "bus1", "pn", "pcapng", description="Engine bench", bus_tag="vcan7")
        tf.lost(0, "nothing")            # nothing lost: no note
        tf.write([f._replace(seq=1)])
        tf.lost(5, "the test dropped them")
        tf.write([f._replace(seq=2, ts=T0 + 1000)])
        tf.close()
        path = os.path.join(d, tf.files[0])
        with open(path, "rb") as fh:
            raw = fh.read()
        assert b"Engine bench" in raw and b"vcan7" in raw and b"the test dropped them" in raw
        reader = open_reader(path)
        records = list(reader)
        assert len(records) == 2 and reader.dropped == 5, (len(records), reader.dropped)
        assert {r.bus for r in records} == {"vcan7"}
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("TraceFiles: refuses pcap and gzipped BLF, python-can's candump (no raw DLC, no "
          "notes) and CSV, a pcapng interface description and drop count  OK")


def test_trace_files_space_and_failures():
    d = _tmp("tfail")
    space = Space()
    frames = [Frame(i, T0 + i * 1000, 0, 0x100, 0, 2, i.to_bytes(2, "big"), 0)
              for i in range(1, 31)]
    try:
        with patched(storage, "check_space", space):
            # the free space every SPACE_CHECK_BYTES; full -> the file is closed, readable
            tf = TraceFiles(d, "bus1", "space", "candump")
            tf.SPACE_CHECK_BYTES = 60
            tf.write(frames[:10])
            assert space.calls == 2, space.calls        # the open, then 10 lines > 60 bytes
            tf.write(frames[10:11])
            assert space.calls == 2, "less than SPACE_CHECK_BYTES since: not looked at"
            space.full = True
            try:
                tf.write(frames[11:19])
                raise AssertionError("written on a full disk")
            except storage.LowSpace:
                pass
            space.full = False
            assert tf.path == "" and tf.closed_bytes > 0 and tf.frames == 19, tf.frames
            got = [r.frame.seq for r in read_frames(os.path.join(d, tf.files[0]))]
            assert got == list(range(1, 20)), got
            # the next frames go into a new file
            tf.write(frames[20:21])
            assert len(tf.files) == 2 and tf.path.endswith(tf.files[1])
            tf.close()

            faults = Faults()
            with faulty_writers(faults):
                # a note that can't be written: the file is closed, the error raised
                tf = TraceFiles(d, "bus2", "note", "candump")
                tf.write(frames[:2])
                faults.note = OSError(errno.EIO, "I/O error")
                try:
                    tf.note("missing frames")
                    raise AssertionError("a failed note passed")
                except OSError as e:
                    assert e.errno == errno.EIO
                faults.note = None
                assert tf.path == "" and tf.size == tf.closed_bytes > 0
                # a flush that fails: closed too
                tf.write(frames[2:3])
                faults.flush = OSError(errno.EIO, "I/O error")
                try:
                    tf.flush()
                    raise AssertionError("a failed flush passed")
                except OSError:
                    pass
                faults.flush = None
                assert tf.path == "" and len(tf.files) == 2
                # a write and a close that both fail: still nothing open afterwards (the
                # file itself closed, not left to the garbage collector)
                tf.write(frames[3:4])
                raw = tf._raw
                faults.write = OSError(errno.EIO, "I/O error")
                faults.close = OSError(errno.EIO, "I/O error")
                try:
                    tf.write(frames[4:5])
                    raise AssertionError("a failed write passed")
                except OSError:
                    pass
                faults.write = faults.close = None
                assert tf.path == "" and tf._writer is None and tf._raw is None
                assert raw.closed, "the trace file is closed after a failed close"
                # a close that fails (the trailer, the last flush): the file and its gzip
                # stream closed all the same, the error raised, its size counted
                for gz in (False, True):
                    tf = TraceFiles(d, "bus2", f"close-{gz}", "candump", gz=gz)
                    tf.write(frames[:2])
                    raw, gzf, path = tf._raw, tf._gzf, tf.path
                    faults.close = OSError(errno.EIO, "I/O error")
                    try:
                        tf.close()
                        raise AssertionError("a failed close passed")
                    except OSError as e:
                        assert e.errno == errno.EIO
                    faults.close = None
                    assert raw.closed and (gzf is None or gzf.closed), gz
                    assert tf.path == "" and tf._raw is None and tf._gzf is None
                    assert tf.closed_bytes == os.path.getsize(path) > 0
                    if not gz:
                        got = [r.frame.seq for r in read_frames(path)]
                        assert got == [1, 2], got
                    tf.close()                    # (nothing open: nothing to do)
                # a file that can't be opened leaves no empty file behind
                before = set(os.listdir(d))
                faults.open = ValueError("no writer for it")
                tf = TraceFiles(d, "bus3", "open", "candump")
                try:
                    tf.write(frames[:1])
                    raise AssertionError("written without a writer")
                except ValueError:
                    pass
                faults.open = None
                assert set(os.listdir(d)) == before and tf.files == [], os.listdir(d)
        # BLF (python-can writes the file): its last container or header can't be written,
        # the file is closed all the same
        if need("can", what="a BLF trace file whose close fails (python-can)"):
            tf = TraceFiles(d, "bus5", "blf", "blf")
            tf.write(frames[:3])
            blf, path = tf._writer._blf, tf.path

            def full(*_a, **_kw):
                raise OSError(errno.ENOSPC, "No space left on device")
            blf._flush = full
            try:
                tf.close()
                raise AssertionError("a failed close passed")
            except OSError as e:
                assert e.errno == errno.ENOSPC
            assert blf.file.closed, "the BLF file is closed after a failed close"
            assert tf.path == "" and tf.closed_bytes > 0
            os.remove(path)                       # (Windows: only a closed file goes)
        # a file deleted while it is written (POSIX: Windows keeps an open file): its size
        # is not counted, nothing fails
        if os.name != "nt":
            tf = TraceFiles(d, "bus4", "gone", "candump")
            tf.write(frames[:3])
            os.remove(tf.path)
            tf.close()
            assert tf.closed_bytes == 0 and tf.path == ""
        else:
            print("SKIP: deleting a trace file while it is written (Windows keeps it)")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("TraceFiles: the free space every SPACE_CHECK_BYTES (full: closed, readable, a new "
          "file next), a failed note / flush / write+close / close closes the file (and its "
          "gzip stream), a failed open leaves no file, a deleted file is not counted  OK")


# ---------------------------------------------------------------------------- the specs
def test_spec_refusals():
    cases = [
        (lambda: CaptureSpec.from_dict([1]), "capture must be an object."),
        (lambda: CaptureSpec.from_dict({"notes": "yes"}), "capture.notes must be true or false."),
        (lambda: CaptureSpec.from_dict({"pre_s": "1"}), "capture.pre_s must be a number."),
        (lambda: CaptureSpec.from_dict({"pre_s": True}), "capture.pre_s must be a number."),
        (lambda: CaptureSpec.from_dict({"label": 5}),
         "capture.label must be a text of at most 64 characters."),
        (lambda: CaptureSpec.from_dict({"label": "x" * 65}), "at most 64 characters"),
        (lambda: CaptureSpec.from_dict({"filter": "all"}), "capture.filter must be an object."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "error", "classes": "no-ack"}}),
         "capture.start.classes must be a list of texts."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "state", "states": [1]}}),
         "capture.start.states must be a list of texts."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "signal", "signal": "rpm"}}),
         "capture.start.signal must be an object."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "serial", "mapping": MID}}),
         "capture.start.pattern must not be empty."),
        (lambda: CaptureSpec.from_dict({"stop": {"kind": "serial", "mapping": MID,
                                                 "pattern": "x", "direction": "up"}}),
         "capture.stop.direction must be rx, tx or both."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "frame", "can_id": "100",
                                                  "mask": "zz"}}),
         "capture.start.mask must be hex."),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "frame", "data": "zz"}}),
         "capture.start:"),
        (lambda: CaptureSpec.from_dict({"start": {"kind": "frame", "data": "00" * 65}}),
         "capture.start.data is at most 64 bytes."),
        (lambda: ExportSpec.from_dict({"after_seq": -1}),
         "export.after_seq must be a whole number >= 0."),
        (lambda: ExportSpec.from_dict({"start_ns": "12x"}),
         "export.start_ns must be a whole number >= 0."),
        (lambda: ExportSpec.from_dict({"until_seq": True}),
         "export.until_seq must be a whole number >= 0."),
    ]
    for fn, text in cases:
        e = _err(fn, "bad-request")
        assert e.detail == text or text in e.detail, (text, e.detail)
    # None means the default
    spec = CaptureSpec.from_dict({"notes": None, "pre_s": None, "label": None, "max_s": None,
                                  "filter": None})
    assert spec.notes is True and spec.pre_s == 0.0 and spec.label == "capture" and \
        spec.max_s == 86400.0, spec
    spec = ExportSpec.from_dict({"start_ns": "1764410400000000000", "end_ns": None,
                                 "after_seq": 7, "filter": {"ids": "100-1FF", "tx": False}})
    assert spec.start_ns == T0 and spec.end_ns == 0 and spec.after_seq == 7, spec
    d = spec.to_dict()
    assert d["start_ns"] == "1764410400000000000" and d["end_ns"] == "0" and \
        d["filter"] == {"ids": "100-1FF", "exclude": False, "errors": True, "rx": True,
                        "tx": False}, d
    assert ExportSpec.from_dict(d).to_dict() == d, "an export spec reads back what it says"
    print(f"specs: {len(cases)} refusals with their texts; None is the default; an export "
          "spec's times as text round-trip  OK")


def test_triggers_and_filters():
    texts = {
        "frame": ({"kind": "frame", "can_id": "123", "mask": "7F0", "data": "01",
                   "data_mask": "0F"}, "frame 123/7F0 data 01/0F"),
        "error": ({"kind": "error", "classes": ["no-ack", "bus-off"]},
                  "error frame (no-ack, bus-off)"),
        "error any": ({"kind": "error"}, "error frame"),
        "state": ({"kind": "state", "states": ["bus-off"]}, "bus state bus-off"),
        "state any": ({"kind": "state"}, "bus state change"),
        "serial": ({"kind": "serial", "mapping": MID, "pattern": "Fault.*", "regex": True},
                   f"serial {MID} regex 'Fault.*'"),
        "serial text": ({"kind": "serial", "mapping": MID, "pattern": "boot"},
                        f"serial {MID} text 'boot'"),
        "signal": ({"kind": "signal", "signal": {"signal": "rpm", "message": "Engine"}},
                   "signal message=Engine, signal=rpm"),
        "external": ({}, "external"),
    }
    for name, (d, text) in texts.items():
        t = Trigger.from_dict(d)
        assert t.describe_text() == text, (name, t.describe_text())
        assert Trigger.from_dict(t.to_dict()).to_dict() == t.to_dict(), name
    hub = FakeHub()
    err = _err_frame(hub, classes=CAN_ERR_ACK)
    busoff = hub.make(CAN_ERR_FLAG | CAN_ERR_BUSOFF, bytes(8))
    plain = hub.make(0x123, b"\x01\x02")
    # a frame test never fires on an error frame, even one whose id bits match
    t = Trigger.from_dict({"kind": "frame"}).frame_test("bus")
    assert t(plain) == "frame any id" and t(err) is None
    # an error test: error frames only, of the classes asked for
    t = Trigger.from_dict({"kind": "error", "classes": ["bus-off"]}).frame_test("bus")
    assert t(plain) is None and t(err) is None and t(busoff) == "error frame (bus-off)"
    t = Trigger.from_dict({"kind": "error"}).frame_test("bus")
    assert t(err) == "error frame (no-ack)" and \
        t(hub.make(CAN_ERR_FLAG, bytes(8))) == "error frame (unspecified)"
    assert Trigger.from_dict({"kind": "state"}).frame_test("bus") is None
    # a filter by id that leaves error frames out (and keeps them with errors on)
    f = FrameFilter(ids="100-1FF", errors=False)
    assert f.keep([plain, err, hub.make(0x200)]) == [plain]
    assert FrameFilter(ids="100-1FF").keep([plain, err]) == [plain, err]
    assert FrameFilter(tx=False).keep([plain, plain._replace(flags=F_TX)]) == [plain]
    print("triggers: every kind describes itself and round-trips; frame tests skip error "
          "frames, error tests match classes; filters with and without error frames  OK")


def _signals():
    msg = MessageDef(0x120, False, "Engine", 4, signals=[
        SignalDef("gear", 0, 8), SignalDef("rpm", 8, 16, scale=0.5)])

    class Index:
        def find(self, can_id):
            return msg if can_id == 0x120 else None

        def __len__(self):
            return 1

    class Signals:
        index = Index()

        def wait_loaded(self, timeout=30.0):   # (BusSignals': nothing is being read)
            return True

        def message(self, name):
            if name != "Engine":
                from ser2netweb.can.signals import SignalsError
                raise SignalsError("unknown-message", f"no message {name}")
            return msg

    return Signals()


def test_signal_conditions():
    sig = _signals()
    for cond, text in (({"message": "Engine", "signal": "rpm", "unit": "x"},
                        "unknown key(s) unit"),
                       ({"message": "Engine", "signal": "rpm", "value": "3"},
                        "value must be a number"),
                       ({"message": "Engine", "signal": "rpm", "value": True},
                        "value must be a number"),
                       ({"message": "Engine", "signal": "rpm", "op": "inside", "low": 1},
                        "inside / outside need low and high"),
                       ({"message": "Gear", "signal": "rpm"}, "no message Gear"),
                       ({"message": "Engine", "signal": "speed"},
                        "the message Engine has no signal speed")):
        _value_error(lambda c=cond: signal_test(sig, c), text)

    def frame(rpm, gear=1, can_id=0x120, n=4):
        return Frame(1, T0, 0, can_id, 0, n, (bytes([gear]) + (rpm * 2).to_bytes(2, "little")
                                              + b"\x00")[:n], 0)

    test = signal_test(sig, {"message": "Engine", "signal": "rpm", "op": "outside",
                             "low": 1000, "high": 3000})
    assert test(frame(2000)) is None and test(frame(3500)) == "Engine.rpm = 3500"
    assert test(frame(500)) == "Engine.rpm = 500"
    assert test(frame(3500, can_id=0x121)) is None, "another message"
    assert test(frame(3500, can_id=CAN_ERR_FLAG | 0x120)) is None, "an error frame"
    assert test(frame(3500, n=2)) is None, "rpm is not in a frame that short"
    inside = signal_test(sig, {"message": "Engine", "signal": "rpm", "op": "inside",
                               "low": 1000, "high": 3000})
    assert inside(frame(2000)) == "Engine.rpm = 2000" and inside(frame(999)) is None
    change = signal_test(sig, {"message": "Engine", "signal": "rpm", "op": "change",
                               "value": 100})
    assert change(frame(1000)) is None, "the first value is no change"
    assert change(frame(1050)) is None and change(frame(1200)) == "Engine.rpm = 1200"
    for op, hits in ((">=", (2000, 2001, 2500)), ("<=", (1500, 1999, 2000)), ("==", (2000,)),
                     ("!=", (1500, 1999, 2001, 2500)), ("<", (1500, 1999))):
        t = signal_test(sig, {"message": "Engine", "signal": "rpm", "op": op, "value": 2000})
        for rpm in (1500, 1999, 2000, 2001, 2500):
            assert bool(t(frame(rpm))) == (rpm in hits), (op, rpm)
    print("signal conditions: refusals, outside / inside / change and the comparisons, "
          "other messages, error frames and frames too short pass  OK")


# ---------------------------------------------------------------------------- the ring
class RingStub:
    """A ring the test shapes: frames that leave it after `leave_after` reads."""

    def __init__(self, frames, leave_after=0, leave_upto=0):
        self.frames = list(frames)
        self.reads = 0
        self.leave_after, self.leave_upto = leave_after, leave_upto

    def recent(self, after, count):
        self.reads += 1
        if self.leave_after and self.reads > self.leave_after:
            self.frames = [f for f in self.frames if f.seq > self.leave_upto]
        return [f for f in self.frames if f.seq > after][:count]


def _ring(n, start=1, step_ns=1000, t0=T0):
    return [Frame(s, t0 + (s - 1) * step_ns, 0, 0x100 + s % 4, 0, 1, bytes([s % 256]), 0)
            for s in range(start, start + n)]


def test_ring_search_and_export():
    assert seq_at_time(RingStub([]), T0, 41) == 42, "an empty ring: after its end"
    ring = RingStub(_ring(100), leave_after=1, leave_upto=59)
    assert seq_at_time(ring, T0 + 29_000, 100) == 60, \
        "frame 30 left the ring while it was searched: the oldest one it still has"
    # ring_frames stops a second past end_ns, and skips frames after end_ns before that
    frames = [Frame(i + 1, T0 + ts, 0, 0x100, 0, 1, bytes([i]), 0)
              for i, ts in enumerate((0, 10**9, 15 * 10**8, 5 * 10**9, 6 * 10**9))]
    got = [f.seq for chunk in ring_frames(RingStub(frames), 0, end_ns=T0 + 10**9) for f in chunk]
    assert got == [1, 2], got

    d = _tmp("ring")
    try:
        _value_error(lambda: export_ring(RingStub([]), os.path.join(d, "x.blf"), "blf", gz=True),
                     "compressed already")
        ring = _ring(6)
        ring[0] = ring[0]._replace(flags=12 << F_RAW_DLC_SHIFT, length=8, data=bytes(8))
        path = os.path.join(d, "pc.log")
        r = export_ring(RingStub(ring), path, "candump", python_can=True)
        lines = _lines(path)
        assert r["frames"] == 6 and len(lines) == 6 and "_C" not in lines[0], lines
        path = os.path.join(d, "pc.csv")
        export_ring(RingStub(ring), path, "csv", python_can=True)
        assert _lines(path)[0].startswith("timestamp,arbitration_id"), _lines(path)[0]
        # cancelled before the first chunk: nothing exported, said so
        cancel = threading.Event()
        cancel.set()
        r = export_ring(RingStub(ring), os.path.join(d, "c.log"), "candump", cancel=cancel)
        assert r["cancelled"] and r["frames"] == 0 and r["first_seq"] == 0, r
        # a filter that keeps nothing: an empty file (CSV: its header)
        path = os.path.join(d, "none.csv")
        r = export_ring(RingStub(ring), path, "csv", filt=FrameFilter(ids="7FF"))
        assert r["frames"] == 0 and len(_lines(path)) == 1, _lines(path)
        # a range from seq 2 on, of a ring that starts at 5 now: both said in the file
        path = os.path.join(d, "gap.log")
        r = export_ring(RingStub(_ring(3, start=5)), path, "candump", after_seq=1)
        notes = [ln for ln in _lines(path) if ln.startswith("#")]
        assert r["missing"] == 3 and r["frames"] == 3, r
        assert len(notes) == 2 and "the ring held frames from seq 5" in notes[0] and \
            "3 frame(s) left the ring before they were exported" in notes[1], notes
        # python-can's dialect has no comments
        path = os.path.join(d, "gap-pc.log")
        r = export_ring(RingStub(_ring(3, start=5)), path, "candump", after_seq=1,
                        python_can=True)
        assert r["missing"] == 3 and not [ln for ln in _lines(path) if ln.startswith("#")]
        # the writer's close fails (its trailer, a full disk): the error is raised, the file
        # it opened and the gzip stream are closed all the same
        opened = []

        def tracking_open(*a, **kw):
            f = open(*a, **kw)
            opened.append(f)
            return f
        faults = Faults()
        faults.close = OSError(errno.ENOSPC, "No space left on device")
        rec.open = tracking_open
        try:
            with faulty_writers(faults):
                for gz in (False, True):
                    try:
                        export_ring(RingStub(ring), os.path.join(d, f"full{gz}.log"),
                                    "candump", gz=gz)
                        raise AssertionError("a failed close passed")
                    except OSError as e:
                        assert e.errno == errno.ENOSPC
                    assert opened and opened[-1].closed, f"gzip={gz}: the file is left open"
                # a file of the caller's: left open, the gzip stream in it finished
                out = io.BytesIO()
                try:
                    export_ring(RingStub(ring), out, "candump", gz=True)
                    raise AssertionError("a failed close passed")
                except OSError:
                    pass
                assert not out.closed and gzip.decompress(out.getvalue()).count(b"\n") == 6
        finally:
            del rec.open
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("ring: seq_at_time on an empty and a moving ring, ring_frames a second past "
          "end_ns; export_ring: python-can's dialects, cancel, nothing kept, the notes of "
          "frames that left the ring, a failed close closes its file and gzip stream  OK")


def test_blf_without_python_can():
    for broken in (False, True):
        with no_python_can(broken):
            for fn in (lambda: CaptureSpec.from_dict({"format": "blf"}),
                       lambda: ExportSpec.from_dict({"format": "blf"})):
                _err(fn, "unavailable", "BLF files need python-can, which is not installed.")
            # a bad pair is a bad request whatever is installed
            _err(lambda: CaptureSpec.from_dict({"format": "blf", "gzip": True}), "bad-request",
                 "compressed already")
            _err(lambda: CaptureSpec.from_dict({"format": "nope"}), "bad-request",
                 "format must be one of")
    # the continuous trace falls back to candump, with a warning
    d = _tmp("blf")
    lg, logs = _logger("blf")
    hub = FakeHub(_bus(record={"trace": True, "format": "blf"}))
    try:
        with no_python_can():
            trace = FastTrace(hub, hub.bus, d, log=lg)
        assert trace.files.fmt == "candump" and "written as a candump log" in trace.fallback
        trace.start()
        assert "The trace is written as a candump log." in logs.text(logging.WARNING)
        hub.add([hub.make(0x100, b"\x01"), hub.make(0x101, b"\x02")])
        _wait(lambda: trace.written == 2, what="the trace's frames")
        assert trace.stop(5) and trace.ended.is_set()
        desc = trace.describe()
        assert desc["state"] == "stopped" and desc["warning"] == trace.fallback and \
            desc["format"] == "candump" and desc["files"][0].endswith(".log"), desc
        assert _datas(os.path.join(d, desc["files"][0])) == [b"\x01", b"\x02"]
        # an export of BLF when python-can goes missing at run time: unavailable, no file
        job = ExportJob(hub, ExportSpec(format="blf"), user="op", role="operator",
                        folder=os.path.join(d, "exp"))
        with no_python_can():
            job.start()
            assert job.wait(10)
        st = job.status()
        assert st["state"] == "error" and st["error"]["code"] == "unavailable" and \
            "python-can" in st["error"]["detail"], st
        assert os.listdir(os.path.join(d, "exp")) == []
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("BLF without python-can (missing or broken): captures and exports refused as "
          "unavailable, gzip still a bad request; the trace falls back to candump with a "
          "warning; an export failing at run time leaves no file  OK")


# ---------------------------------------------------------------------------- captures
def _capture(hub, spec, d, cls=Fast, user="op", role="operator", log=None):
    return cls(hub, spec, user=user, role=role, folder=d, log=log).start()


def _result(cap):
    return cap.status()["result"]


def test_capture_bus_stops():
    d = _tmp("stops")
    try:
        # while armed: an error, no file
        hub = FakeHub()
        cap = Fast(hub, {"start": {"kind": "frame", "can_id": "100"}}, user="op",
                   role="operator", folder=d)

        class Watcher:
            def __init__(self, fail):
                self.fail, self.stopped = fail, False

            def stop(self):
                self.stopped = True
                if self.fail:
                    raise RuntimeError("the tap is gone")
        cap.watchers = [Watcher(True), Watcher(False)]
        cap.start()
        hub.add([hub.make(0x200)])
        hub.event("closed", {"reason": "the bus stopped"})
        assert cap.wait(10), cap.status()
        st = cap.status()
        assert st["state"] == "error" and st["error"] == {
            "code": "closed", "detail": "The CAN bus stopped before the capture was "
                                        "triggered."}, st
        assert all(w.stopped for w in cap.watchers), "every watcher is stopped"
        assert os.listdir(d) == [] and st["result"]["phase"] == "armed"
        # while recording: done, the file kept
        hub = FakeHub()
        cap = _capture(hub, {"label": "rec"}, d)
        hub.add([hub.make(0x100, bytes([i])) for i in range(3)])
        _wait(lambda: _result(cap)["frames"] == 3, what="3 frames recorded")
        hub.event("closed", {"reason": "the bus stopped"})
        assert cap.wait(10)
        st = cap.status()
        assert st["state"] == "done" and st["error"] is None and \
            st["result"]["end_reason"] == "the CAN bus stopped", st
        assert _datas(os.path.join(d, st["result"]["files"][0])) == [b"\x00", b"\x01", b"\x02"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: the bus stopping while armed is an error (watchers all stopped, no "
          "file), while recording the capture is done with its file  OK")


def test_capture_start_and_limits():
    d = _tmp("limits")
    try:
        # frames that came before the manual start are not recorded
        hub = FakeHub()
        early = [hub.make(0x10, b"\xee")]
        hub.ring += early
        hub.on_open = early
        cap = _capture(hub, {"label": "manual"}, d)
        hub.on_open = []
        hub.add([hub.make(0x100, b"\x01")])
        _wait(lambda: _result(cap)["frames"] == 1)
        cap.stop("op")
        assert cap.wait(10)
        r = _result(cap)
        assert _datas(os.path.join(d, r["files"][0])) == [b"\x01"], "only after the start"
        assert r["trigger"]["kind"] == "manual" and r["end_reason"] == "stopped by op" and \
            r["stopped_by"] == "op", r

        # max_s: it ends by itself, with what the ring has that was not delivered yet
        hub = FakeHub()
        cap = _capture(hub, {"label": "maxs", "max_s": 1.0}, d)
        hub.add([hub.make(0x100, bytes([i])) for i in range(2)])
        _wait(lambda: _result(cap)["frames"] == 2)
        hub.add([hub.make(0x100, bytes([i])) for i in range(2, 4)], deliver=False)
        assert cap.wait(10)
        r = _result(cap)
        assert r["end_reason"] == "max_s reached" and r["frames"] == 4 and \
            r["recovered"] == 2, r
        assert _datas(os.path.join(d, r["files"][0])) == [bytes([i]) for i in range(4)]

        # a stop trigger in the middle of a batch: the frames after it are not recorded
        hub = FakeHub()
        cap = _capture(hub, {"label": "stopper", "stop": {"kind": "frame", "can_id": "7FF"}},
                       d)
        hub.add([hub.make(0x100, b"\x01"), hub.make(0x7FF, b"\x02"), hub.make(0x101, b"\x03")])
        assert cap.wait(10)
        r = _result(cap)
        assert r["end_reason"] == "stop trigger" and r["stop_trigger"]["detail"] == "frame 7FF"
        assert _datas(os.path.join(d, r["files"][0])) == [b"\x01", b"\x02"]

        # a capture made from a spec object that can't be written; one with no folder
        _err(lambda: Capture(hub, CaptureSpec(format="blf", gzip=True), user="op",
                             role="operator", folder=d), "bad-request", "compressed already")
        _err(lambda: Capture(hub, {}, user="op", role="operator", folder="").start(),
             "bad-request", "A capture needs the folder of the traces.")
        _err(lambda: Capture(hub, {}, user="v", role="viewer", folder=d).start(),
             "not-allowed", "operator role")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: frames before a manual start left out, max_s with the ring caught up, "
          "a stop trigger mid-batch, refusals (BLF+gzip spec, no folder, a viewer)  OK")


def test_capture_bus_states():
    d = _tmp("states")
    try:
        # the state the bus is in is learned while armed (a state event, an error frame):
        # the stop trigger fires only when it is entered again
        hub = FakeHub()
        cap = _capture(hub, {"label": "learn", "start": {"kind": "frame", "can_id": "100"},
                             "stop": {"kind": "state", "states": ["error-passive"]}}, d)
        hub.event("state", {"link": {"state": "error-active"}})
        hub.add([_err_frame(hub, CAN_ERR_CRTL_RX_PASSIVE)])
        hub.add([hub.make(0x100, b"\x01")])
        _wait(lambda: _result(cap)["phase"] == "recording")
        hub.add([_err_frame(hub, CAN_ERR_CRTL_RX_PASSIVE)])       # no change: no stop
        hub.add([_err_frame(hub, CAN_ERR_CRTL_RX_WARNING)])       # another state: no stop
        hub.event("state", {"link": {"state": "error-warning"}})  # (the stop trigger's turn)
        hub.add([hub.make(0x101, b"\x02")])                       # (handled after them)
        _wait(lambda: _result(cap)["frames"] == 4)
        assert not cap.finished and _result(cap)["stop_trigger"] is None, cap.status()
        hub.add([_err_frame(hub, CAN_ERR_CRTL_RX_PASSIVE)])       # entered again: stop
        assert cap.wait(10)
        r = _result(cap)
        assert r["stop_trigger"]["detail"] == "bus state error-passive" and \
            r["end_reason"] == "stop trigger", r
        assert r["frames"] == 5, r

        # from state events: the first report is no change, unknown states and other
        # events are passed over
        hub = FakeHub()
        cap = _capture(hub, {"label": "events", "start": {"kind": "state"},
                             "stop": {"kind": "state", "states": ["bus-off"]}}, d)
        hub.event("tx", {"ref": 1})
        hub.event("state", {"link": {"state": "rebooting"}})
        hub.event("state", {})
        hub.event("state", {"link": {"state": "error-active"}})    # (no trigger: see below)
        hub.event("state", {"link": {"state": "error-warning"}})
        _wait(lambda: _result(cap)["phase"] == "recording")
        hub.add([hub.make(0x100, b"\x07")])
        hub.event("state", {"link": {"state": "error-passive"}})
        hub.event("state", {"link": {"state": "bus-off"}})
        assert cap.wait(10)
        r = _result(cap)
        assert r["trigger"]["detail"] == "bus state error-warning" and \
            r["trigger"]["kind"] == "state" and \
            r["stop_trigger"]["detail"] == "bus state bus-off", r
        assert _datas(os.path.join(d, r["files"][0])) == [b"\x07"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: bus states learned while armed (events, error frames) so a stop "
          "trigger fires only on entering one; the first report is no change  OK")


def test_capture_ring_gaps_and_external_stop():
    d = _tmp("gaps")
    try:
        # an external stop trigger with post time: what the ring has up to the trigger is
        # written at once, the same frames arriving late are not written twice
        hub = FakeHub()
        cap = _capture(hub, {"label": "ext", "stop": {"kind": "external"}, "post_s": 1.0}, d)
        hub.add([hub.make(0x100, bytes([i])) for i in range(3)])
        _wait(lambda: _result(cap)["frames"] == 3)
        late = hub.add([hub.make(0x100, bytes([i])) for i in range(3, 6)], deliver=False)
        cap.fire("api", "enough")
        _wait(lambda: _result(cap)["stop_trigger"] is not None)
        assert _result(cap)["frames"] == 6, "caught up from the ring at the trigger"
        hub.deliver(late)                                # the session's copies, late
        hub.add([hub.make(0x100, b"\x06")])
        assert cap.wait(10)
        r = _result(cap)
        assert r["stop_trigger"]["detail"] == "api: enough" and \
            r["end_reason"] == "stop trigger", r
        assert _datas(os.path.join(d, r["files"][0])) == [bytes([i]) for i in range(7)]

        # stopped with frames the ring no longer has: counted, noted, the rest written
        hub = FakeHub()
        cap = _capture(hub, {"label": "gap"}, d)
        hub.add([hub.make(0x100, bytes([i])) for i in range(3)])
        _wait(lambda: _result(cap)["frames"] == 3)
        hub.add([hub.make(0x100, b"\x05", skip=2), hub.make(0x100, b"\x06")], deliver=False)
        cap.stop()
        assert cap.wait(10)
        r = _result(cap)
        path = os.path.join(d, r["files"][0])
        notes = [ln for ln in _lines(path) if ln.startswith("#")]
        assert r["lost"] == 2 and r["recovered"] == 2 and r["end_reason"] == "stopped", r
        assert len(notes) == 1 and "2 frame(s) of the bus not recorded here" in notes[0], notes
        assert _datas(path) == [b"\x00", b"\x01", b"\x02", b"\x05", b"\x06"]

        # an external stop trigger (no post time) with a gap before frames newer than it:
        # the gap is counted and noted, the newer frames are not written
        hub = FakeHub()
        cap = _capture(hub, {"label": "gap2", "stop": {"kind": "external"}}, d)
        hub.add([hub.make(0x100, bytes([i])) for i in range(3)])
        _wait(lambda: _result(cap)["frames"] == 3)
        hub.add([hub.make(0x100, b"\x09", skip=2, ts=time.time_ns() + 10**10)],
                deliver=False)
        cap.fire("api", "now")
        assert cap.wait(10)
        r = _result(cap)
        path = os.path.join(d, r["files"][0])
        notes = [ln for ln in _lines(path) if ln.startswith("#")]
        assert r["lost"] == 2 and r["frames"] == 3 and r["end_reason"] == "stop trigger", r
        assert len(notes) == 1 and "2 frame(s) of the bus not recorded here" in notes[0], notes
        assert _datas(path) == [b"\x00", b"\x01", b"\x02"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: an external stop trigger catches up from the ring and skips the late "
          "copies; a gap the ring no longer has is counted and noted (also one before "
          "frames newer than the trigger)  OK")


def test_capture_write_failures():
    d = _tmp("wfail")
    lg, logs = _logger("wfail")
    faults, space = Faults(), Space()
    sent = 0
    try:
        with patched(storage, "check_space", space), faulty_writers(faults):
            hub = FakeHub()
            cap = _capture(hub, {"label": "eio"}, d, log=lg)

            def send(n=1, skip=0):
                nonlocal sent
                hub.add([hub.make(0x100, (sent + i).to_bytes(2, "big"), skip=skip)
                         for i in range(n)])
                sent += n

            def count(text):
                return sum(text in r.getMessage() for r in logs.records)

            def go_on(what):
                """The fault is over: it tries again with a frame, and says so then."""
                again, frames = count("written again"), _result(cap)["frames"]
                for _ in range(2000):
                    send()
                    if count("written again") > again:
                        break
                    time.sleep(0.005)
                assert count("written again") > again, f"{what}: not written again"
                _wait(lambda: _result(cap)["frames"] > frames and not _result(cap)["paused"],
                      what="the status")
                flushed = faults.flushes
                _wait(lambda: faults.flushes > flushed, what="a flush")

            faults.write = OSError(errno.EIO, "I/O error")
            for _ in range(3):              # each lost: a failed write or while paused
                send()
            _wait(lambda: "I/O error" in logs.text(logging.WARNING), what="the warning")
            _wait(lambda: _result(cap)["lost"] == 3, what="3 frames lost")
            time.sleep(0.2)                 # (several RETRY_S)
            r = _result(cap)
            assert r["paused"] and r["write_error"] and not count("written again"), \
                "nothing was written: it still says so"
            faults.write = None
            go_on("a write")
            # a flush that fails: paused, then on with a new file
            failed = count("not written")
            faults.flush = OSError(errno.EIO, "I/O error")
            _wait(lambda: count("not written") > failed, what="the flush failing")
            faults.flush = None
            go_on("a flush")
            # a gap the ring does not have, whose note can't be written: paused (its frame
            # counted too), on with a new file
            failed = count("not written")
            faults.note = OSError(errno.EIO, "I/O error")
            send(skip=1)
            _wait(lambda: count("not written") > failed, what="the note failing")
            faults.note = None
            go_on("a note")
            # the last close fails: the capture still ends (done), the error said
            faults.close = OSError(errno.EIO, "I/O error")
            cap.stop()
            assert cap.wait(10)
            faults.close = None
        st = cap.status()
        r = st["result"]
        datas, noted = [], 0
        for name in r["files"]:
            path = os.path.join(d, name)
            datas += _datas(path)
            for ln in _lines(path):
                if ln.startswith("#"):
                    assert "the file could not be written meanwhile" in ln, ln
                    noted += int(ln.split()[2])
        assert st["state"] == "done" and r["write_error"] == "I/O error", st
        assert r["frames"] == len(datas) and r["frames"] + r["lost"] == sent + 1, (sent, r)
        assert datas == sorted(set(datas)) and count("written again") == 3
        assert noted == r["lost"] - 1, \
            f"the notes say what was lost but the gap whose note failed ({noted}, {r['lost']})"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: a write, a flush, a note and the last close failing pause the capture "
          "(the frames counted as lost and noted in the next file), it goes on by itself, "
          "and says so once a frame was written  OK")


def test_capture_low_space():
    d = _tmp("full")
    space = Space()
    space.full = True
    try:
        with patched(storage, "check_space", space):
            hub = FakeHub()
            cap = _capture(hub, {"label": "full"}, d)
            hub.add([hub.make(0x100, b"\x00")])            # no file can be opened: paused
            _wait(lambda: _result(cap)["paused"] == "the disk was almost full")
            hub.add([hub.make(0x100, b"\x01")])            # counted while paused
            hub.add([hub.make(0x100, b"\x03", skip=1)])    # and a gap while paused
            _wait(lambda: _result(cap)["lost"] == 4, what="4 frames lost")
            calls = space.calls
            _wait(lambda: space.calls >= calls + 2, what="retries while full")
            assert _result(cap)["paused"] and _result(cap)["files"] == []
            space.full = False
            _wait(lambda: not _result(cap)["paused"], what="room again")
            hub.add([hub.make(0x100, b"\x04")])
            _wait(lambda: _result(cap)["frames"] == 1)
            cap.stop()
            assert cap.wait(10)
        r = _result(cap)
        path = os.path.join(d, r["files"][0])
        assert r["lost"] == 4 and r["write_error"] == "" and len(r["files"]) == 1, r
        notes = [ln for ln in _lines(path) if ln.startswith("#")]
        assert notes and "(the disk was almost full meanwhile)" in notes[0], notes
        # every frame missing is said in the file: the gap while paused too
        said = sum(int(ln.split()[2]) for ln in notes)
        assert said == r["lost"] == 4, (said, notes)
        assert _datas(path) == [b"\x04"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("captures: below the free-space floor nothing is opened, frames and gaps are "
          "counted while it retries, then a new file with a note saying all of them  OK")


# ---------------------------------------------------------------------------- the trace
def test_continuous_trace_edges():
    d = _tmp("trace")
    lg, logs = _logger("trace")
    try:
        hub = FakeHub()
        trace = FastTrace(hub, hub.bus, d, log=lg)
        assert trace.stop() is True, "never started: nothing to wait for"
        trace = FastTrace(hub, hub.bus, d, log=lg).start()
        hub.event("state", {"link": {"state": "error-active"}})   # nothing for a trace
        hub.add([hub.make(0x100, b"\x01")])
        _wait(lambda: trace.written == 1)
        hub.event("closed", {"reason": "the hub stopped"})
        assert trace.ended.wait(10) and trace.hub_gone == "the hub stopped"
        assert trace.describe()["state"] == "stopped" and not hub.sinks
        # an unexpected error in its thread is logged, the trace ends
        faults = Faults()
        with faulty_writers(faults):
            faults.write = RuntimeError("unexpected")
            trace = FastTrace(hub, hub.bus, d, log=lg).start()
            hub.add([hub.make(0x100, b"\x02")])
            assert trace.ended.wait(10)
        failed = [r for r in logs.records if r.levelno == logging.ERROR]
        assert failed and "failed" in failed[0].getMessage() and failed[0].exc_info, \
            logs.text()
        assert not hub.sinks, "its session is closed"
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # retention at a new file: none asked for; busy files that can't be known
    d = _tmp("keep")
    try:
        old = new_trace_path(d, "fake00000001", "old", "candump", ts_ns=T0)
        with open(old, "wb") as f:
            f.write(b"(1.000000) can0 123#00\n" * 100)
        os.utime(old, (time.time() - 10 * 86400, time.time() - 10 * 86400))
        hub = FakeHub(_bus(record={"keep_days": 0, "keep_mb": 0}))
        trace = FastTrace(hub, hub.bus, d, log=lg).start()
        hub.add([hub.make(0x100, b"\x01")])
        _wait(lambda: trace.files.path)
        assert os.path.exists(old), "nothing to keep: nothing deleted"
        assert trace.stop(5)

        def busy():
            raise RuntimeError("the manager is gone")
        hub = FakeHub(_bus(record={"keep_days": 1, "keep_mb": 0.001}))
        trace = FastTrace(hub, hub.bus, d, log=lg, busy=busy).start()
        hub.add([hub.make(0x100, b"\x02")])
        _wait(lambda: trace.files.path)
        assert trace.stop(5)
        assert os.path.exists(old), "the files in use unknown: nothing deleted"
        assert "trace retention skipped: the files in use are not known" in \
            logs.text(logging.WARNING)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("continuous trace: stop before start, a closed hub ends it, an unexpected error "
          "is logged; retention at a new file: none asked, busy files unknown (nothing "
          "deleted)  OK")


def test_export_job_folders():
    d = _tmp("export")
    try:
        hub = FakeHub()
        hub.add(_ring(3), deliver=False)
        _err(lambda: ExportJob(hub, {}, user="op", role="operator", folder="").start(),
             "bad-request", "An export needs the folder of the traces.")
        _err(lambda: ExportJob(hub, {}, user="v", role="viewer", folder=d).start(),
             "not-allowed", "operator role")
        # a viewer may export into a file of its own (a download)
        out = open(os.path.join(d, "mine.log"), "wb")
        try:
            job = ExportJob(hub, {}, user="v", role="viewer", out=out).start()
            assert job.wait(10) and job.state == "done", job.status()
        finally:
            out.close()
        assert len(_lines(os.path.join(d, "mine.log"))) == 3
        assert job.status()["result"]["files"] == [] and job.summary() == "3 frames exported."
        # the folder of the traces is a file: failed, with the system's reason
        blocker = os.path.join(d, "blocker")
        open(blocker, "wb").close()
        job = ExportJob(hub, {}, user="op", role="operator", folder=blocker).start()
        assert job.wait(10)
        st = job.status()
        assert st["state"] == "error" and st["error"]["code"] == "failed" and \
            st["error"]["detail"], st
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("exports: no folder, a viewer saving refused; a viewer's own file; a folder that "
          "is a file fails with the reason  OK")


# ---------------------------------------------------------------------------- the manager
LAB, LAB2 = "lab000000001", "lab000000002"


class FakeRunner:
    def __init__(self):
        self.monitors = []

    def add_traffic_monitor(self, m):
        self.monitors.append(m)

    def discard_traffic_monitor(self, m):
        self.monitors.remove(m)


class FakeCan:
    """What RecordManager needs of a CanManager, around FakeHubs."""

    def __init__(self, d, supervisor=None, history=None, mappings=()):
        cfg = AppConfig.from_dict({"mappings": list(mappings), "can_buses": [
            {"id": bid, "name": name, "adapter": {"backend": "sim", "channel": "fakecan0"},
             "record": {"keep_days": 1, "keep_mb": 0}}
            for bid, name in ((LAB, "lab"), (LAB2, "lab2"))]})
        self.d = d
        self.traces_dir = os.path.join(d, "traces", "can")
        self.jobs = JobRegistry(per_bus=8)
        self.hubs = {bid: FakeHub(cfg.get_can_bus(bid)) for bid in (LAB, LAB2)}
        self.ex: dict = {}
        self.loggers: dict = {}
        self.audits: list = []
        self.state = SimpleNamespace(config=cfg, history=history, supervisor=supervisor)

    def hub(self, bid):
        return self.hubs.get(bid)

    def extras(self, bid):
        return self.ex.get(bid)

    def job_audit(self, bid):
        return lambda *a: self.audits.append(a)

    def data_path(self, bid):
        return os.path.join(self.d, "can", bid)


def _mapping():
    return {"id": MID, "name": "console", "enabled": False,
            "serial": {"port": "/dev/s2n-nope"},
            "network": {"bind_ip": "127.0.0.1", "port": 45999}}


def test_manager_triggers():
    d = _tmp("mgr")
    loop = asyncio.new_event_loop()
    try:
        can = FakeCan(d)
        records = RecordManager(can)
        try:
            hub = can.hubs[LAB]
            # signal triggers through the manager's hook
            spec = {"start": {"kind": "signal", "signal": {"message": "Engine", "signal": "rpm",
                                                          "op": ">", "value": 3000}}}
            _err(lambda: records.capture(LAB, spec, user="op", role="operator"),
                 "bad-request", "signal trigger: no CAN database is attached to this bus")
            can.ex[LAB] = SimpleNamespace(signals=_signals())
            cap = records.capture(LAB, {**spec, "post_s": 0}, user="op", role="operator")
            hub.add([hub.make(0x120, b"\x01" + (2000 * 2).to_bytes(2, "little") + b"\x00"),
                     hub.make(0x120, b"\x01" + (4000 * 2).to_bytes(2, "little") + b"\x00")])
            assert cap.wait(10), cap.status()
            assert _result(cap)["trigger"]["detail"] == "Engine.rpm = 4000"
            # serial triggers need the running application and the mapping
            serial = {"start": {"kind": "serial", "mapping": MID, "pattern": "HardFault"}}
            _err(lambda: records.capture(LAB, serial, user="op", role="operator"),
                 "unavailable", "A serial trigger needs the running application.")
            assert len(can.jobs.jobs(LAB)) == 1, "a refused capture is not registered"
        finally:
            rec.set_signal_hook(None)

        runner = FakeRunner()
        can = FakeCan(d, supervisor=SimpleNamespace(get_runner=lambda mid: runner))
        records = RecordManager(can)
        records.loop = loop
        try:
            _err(lambda: records.capture(LAB, serial, user="op", role="operator"),
                 "not-found", f"No such mapping: {MID}.")
            can = FakeCan(d, supervisor=SimpleNamespace(get_runner=lambda mid: runner),
                          mappings=[_mapping()])
            records = RecordManager(can)
            records.loop = loop
            cap = records.capture(LAB, {**serial, "label": "fault"}, user="op",
                                  role="operator")
            loop.run_until_complete(asyncio.sleep(0.05))     # the tap attaches in the loop
            assert len(runner.monitors) == 1
            hub = can.hubs[LAB]
            hub.add([hub.make(0x100, b"\x01")])
            runner.monitors[0].feed_traffic(0, b"boot ok\r\nE: HardFault at 0x0800\r\n")
            _wait(lambda: _result(cap)["phase"] == "recording", what="the serial trigger")
            assert _result(cap)["trigger"]["detail"] == f"serial: {MID}: E: HardFault at 0x0800"
            hub.add([hub.make(0x100, b"\x02")])
            _wait(lambda: _result(cap)["frames"] == 1)
            records.stop_job(cap.id, user="op", role="operator")
            assert cap.wait(10) and cap.state == "done"
            loop.run_until_complete(asyncio.sleep(0.05))     # ... and detaches there
            assert runner.monitors == [], "the tap is detached when the capture ends"
        finally:
            rec.set_signal_hook(None)
    finally:
        loop.close()
        shutil.rmtree(d, ignore_errors=True)
    print("manager: a signal trigger needs a database, then fires; a serial trigger needs "
          "the application and the mapping, then a line through the tap starts the capture "
          "and the tap is detached at its end  OK")


class BlockingHub(FakeHub):
    """Its ring read for an export waits until the test lets it go."""

    def __init__(self, bus):
        super().__init__(bus)
        self.reading = threading.Event()
        self.go = threading.Event()

    def recent(self, after, count):
        if count == rec.RING_CHUNK:
            self.reading.set()
            self.go.wait(10)
        return super().recent(after, count)


def test_manager_history_uploads_timelines_control():
    d = _tmp("mgr2")
    try:
        can = FakeCan(d)
        records = RecordManager(can)
        try:
            # the traffic history
            _err(lambda: records.history_replay(LAB, {"from": 1}, user="op", role="operator"),
                 "unavailable", "This server keeps no traffic history.")
            _err(lambda: records.history_preview("nosuchbus001", {"from": 1}), "not-found",
                 "No such CAN bus: nosuchbus001.")
            _err(lambda: records.history_preview(LAB, {"from": 1}), "unavailable")
            can.state.history = SimpleNamespace(store=lambda key: None,
                                                reader=lambda key: object())
            gate = records._history_gates.setdefault(LAB, threading.Lock())
            with gate:
                _err(lambda: records.history_replay(LAB, {"from": 1}, user="op",
                                                    role="operator"),
                     "busy", "Another replay from the traffic history of this bus")
            # uploads: none yet; a stray file in the uploads' folder goes
            assert records.prune_uploads(LAB) == 0
            root = os.path.join(can.data_path(LAB), "replay")
            os.makedirs(root)
            for name in ("stray.log", "stuck.log"):
                open(os.path.join(root, name), "wb").close()
            real_remove = os.remove

            def remove(path):
                if path.endswith("stuck.log"):
                    raise PermissionError(errno.EACCES, "Permission denied", path)
                real_remove(path)
            with patched(os, "remove", remove):
                assert records.prune_uploads(LAB) == 1, "only what went is counted"
            assert os.listdir(root) == ["stuck.log"]
            assert records.prune_uploads(LAB) == 1 and os.listdir(root) == []

            # timelines: refusals
            rule = {"kind": "can", "bus": LAB, "trigger": {"kind": "frame", "can_id": "100"}}
            _err(lambda: records.timeline({"buses": [LAB], "rules": [rule]}, user="v",
                                          role="viewer"),
                 "not-allowed", "A timeline with triggers needs the operator role.")
            _err(lambda: records.timeline({"mappings": [MID]}, user="op", role="operator"),
                 "not-found", f"No such mapping: {MID}.")
            can.state.config = AppConfig.from_dict({"mappings": [_mapping()], "can_buses": [
                b.to_dict() for b in can.state.config.can_buses]})
            _err(lambda: records.timeline({"mappings": [MID]}, user="op", role="operator"),
                 "unavailable", "Serial sources need the running application.")
            # the number of ended timelines kept
            records.KEEP_TIMELINES = 2
            ended = []
            for _ in range(3):
                t = records.timeline({"buses": [LAB]}, user="op", role="operator")
                t.stop("op")
                assert t.wait(10)
                ended.append(t.id)
            assert [t.id for t in records.timeline_jobs()] == ended[1:], \
                "KEEP_TIMELINES - 1 ended ones stay beside a new one"
            running = records.timeline({"buses": [LAB, LAB2]}, user="op", role="operator")
            assert [t.id for t in records.timeline_jobs()] == ended[2:] + [running.id]

            # job control: owner or admin
            _err(lambda: records.fire("t999999", user="op", role="operator"), "not-found",
                 "No such job: t999999.")
            cap = records.capture(LAB, {"start": {"kind": "frame", "can_id": "7FF"}},
                                  user="op", role="operator")
            _err(lambda: records.fire(cap.id, user="op2", role="operator"), "not-allowed",
                 "That job belongs to another user.")
            _err(lambda: records.fire(running.id, user="op", role="operator"), "bad-request",
                 "Only a capture takes a trigger.")
            _err(lambda: records.forget_timeline(cap.id, user="op", role="operator"),
                 "bad-request", "Only a timeline is forgotten this way.")
            assert records.fire(cap.id, user="root", role="admin", detail="by hand") is cap
            _wait(lambda: _result(cap)["phase"] == "recording")
            assert _result(cap)["trigger"]["detail"] == "external: by hand"
            assert records.stop_job(cap.id, user="op", role="operator") is cap
            assert cap.wait(10) and cap.state == "done" and _result(cap)["stopped_by"] == "op"
            # a job without stop() is cancelled
            can.hubs[LAB2] = hub = BlockingHub(can.state.config.get_can_bus(LAB2))
            hub.add(_ring(5), deliver=False)
            job = records.export(LAB2, {"label": "slow"}, user="op", role="operator")
            assert hub.reading.wait(10)
            assert records.stop_job(job.id, user="root", role="admin") is job
            hub.go.set()
            assert job.wait(10) and job.state == "cancelled", job.status()
            assert job.status()["result"]["cancelled"] is True
            # stop_all ends the running timelines
            records.stop_all(5)
            assert running.finished and running.state == "done"
        finally:
            rec.set_signal_hook(None)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("manager: history replays without a history or while another starts, uploads "
          "pruned, timeline refusals and the ended ones kept, fire / stop / forget by owner "
          "or admin, a job without stop() cancelled, stop_all  OK")


def test_manager_files():
    d = _tmp("mgr3")
    try:
        can = FakeCan(d)
        records = RecordManager(can)
        try:
            folder = records.folder
            os.makedirs(folder)
            names = []
            for i in range(12):
                path = new_trace_path(folder, LAB, f"old{i:02d}", "candump", ts_ns=T0 + i)
                with open(path, "wb") as f:
                    f.write(b"(1.000000) can0 123#00\n")
                os.utime(path, (time.time() - 3 * 86400, time.time() - 3 * 86400 + i))
                names.append(os.path.basename(path))
            # deletion: one gone meanwhile counts as deleted, one that can't go is said why
            real_remove = os.remove

            def remove(path):
                if path.endswith(names[0]):
                    real_remove(path)
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
                if path.endswith(names[1]):
                    raise PermissionError(errno.EACCES, "Permission denied", path)
                real_remove(path)
            with patched(os, "remove", remove):
                deleted, failed = records.delete_files(LAB, names[:2])
            assert deleted == [names[0]] and failed == [(names[1], "Permission denied")], \
                (deleted, failed)
            # the hourly maintenance logs what went (the first ten names, then "…")
            lg, logs = _logger("mgr3")
            can.loggers[LAB] = lg
            assert records.maintenance() == 11
            text = logs.text(logging.INFO)
            assert "trace retention: deleted 11 file(s): " in text and text.endswith(" …"), text
            assert names[11] not in text and names[10] in text, text
            assert bus_files(folder, LAB) == []
        finally:
            rec.set_signal_hook(None)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("manager: deleting a file gone meanwhile counts it, one that can't go says why; "
          "the maintenance logs ten names and an ellipsis  OK")


def main():
    t0 = time.monotonic()
    test_bus_files_and_retention_errors()
    test_trace_files_formats()
    test_trace_files_space_and_failures()
    test_spec_refusals()
    test_triggers_and_filters()
    test_signal_conditions()
    test_ring_search_and_export()
    test_blf_without_python_can()
    test_capture_bus_stops()
    test_capture_start_and_limits()
    test_capture_bus_states()
    test_capture_ring_gaps_and_external_stop()
    test_capture_write_failures()
    test_capture_low_space()
    test_continuous_trace_edges()
    test_export_job_folders()
    test_manager_triggers()
    test_manager_history_uploads_timelines_control()
    test_manager_files()
    print(f"\nPASS: CAN recordings' edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
