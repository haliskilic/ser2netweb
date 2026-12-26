"""The files of CAN recordings when things go wrong or meet (record.TraceFiles, captures, the
continuous trace, exports).

Checked: recordings and exports that begin at the same moment under one name have a file each,
none of them deleted or written by another; what a file could not take is counted and noted
once: frames that were still in a buffer when a flush or the close fails, only the frames that
are really missing when a write fails in the middle of a batch or the free space is looked at
after it, with a real limit of the system on the file size too (POSIX); a failure that lasts
is logged once, "written again" only when a frame was written, no empty files pile up; the
clock set back begins a new ASC, TRC or BLF file (their times count from its start) and no
new one of the other formats; the trace's status names its newest files only; the list of
files has the size a file has now.

Pure Python on a stand-in hub (no sockets). Run: python3 tests/can/test_can_record_files.py
"""
from __future__ import annotations

import errno
import io
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._optional import need
from tests.can.test_can_record_triggers import Hub, Logs, _wait

from ser2netweb import storage
from ser2netweb.can import record as rec
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import read_frames
from ser2netweb.can.frame import Frame
from ser2netweb.can.record import Capture, ContinuousTrace, ExportJob, TraceFiles, bus_files

T0 = 1_764_410_400_000_000_000
SEC = 10**9
BID = "lab000000001"


def _tmp():
    return tempfile.mkdtemp(prefix="s2n_can_files_")


def _frames(n, start=1, ts=T0):
    return [Frame(i, ts + i * 1000, 0, 0x100, 0, 4, i.to_bytes(4, "big"), 0)
            for i in range(start, start + n)]


def _read(folder):
    """name -> the numbers of its frames, for the files with any byte."""
    out = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        out[name] = [int.from_bytes(r.frame.data, "big") for r in read_frames(path)] \
            if os.path.getsize(path) else []
    return out


def _bus(**record):
    return CanBusConfig.from_dict({"id": BID, "name": "lab", "adapter": {
        "backend": "sim", "channel": "fake0"}, "record": record})


class Fast(Capture):
    TICK_S, FLUSH_S, RETRY_S = 0.02, 0.05, 0.05


class FastTrace(ContinuousTrace):
    TICK_S, FLUSH_S, RETRY_S = 0.02, 0.05, 0.05


def _log(name):
    log = logging.getLogger(f"test_can_record_files.{name}")
    log.propagate, handler = False, Logs()
    log.setLevel(logging.DEBUG)
    log.handlers = [handler]
    return log, handler


# ------------------------------------------------------------------------ names
class Together:
    """rec.new_trace_path that lets two callers have the same free name at once."""

    def __init__(self):
        self.real = rec.new_trace_path
        self.barrier = threading.Barrier(2)

    def __call__(self, *args, **kw):
        path = self.real(*args, **kw)
        try:
            self.barrier.wait(0.5)
        except threading.BrokenBarrierError:
            pass
        return path

    def __enter__(self):
        rec.new_trace_path = self
        return self

    def __exit__(self, *_exc):
        rec.new_trace_path = self.real


def _both(fn):
    out = {}
    threads = [threading.Thread(target=lambda n=n: out.__setitem__(n, fn(n)))
               for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_two_recordings_of_one_name():
    formats = [("candump", False), ("candump", True)]
    if need("can", what="two BLF recordings of one name (python-can)"):
        formats.append(("blf", False))
    for fmt, gz in formats:
        d = _tmp()
        try:
            def record(n, d=d, fmt=fmt, gz=gz):
                tf = TraceFiles(d, BID, "capture", fmt, gz=gz)
                try:
                    tf.write(_frames(20, start=n * 1000))
                    tf.close()
                except OSError as e:
                    return e
                return tf.files
            with Together():
                got = _both(record)
            assert all(isinstance(g, list) and len(g) == 1 for g in got.values()), (fmt, got)
            files = _numbers(d)
            assert len(files) == 2, (fmt, files)
            for n in (1, 2):
                assert files[got[n][0]] == list(range(n * 1000, n * 1000 + 20)), (fmt, n)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    d = _tmp()
    try:
        hub = Hub()
        hub.add(_frames(30))

        def export(n):
            job = ExportJob(hub, {"until_seq": n * 10}, user="op", role="operator",
                            folder=d).start()
            assert job.wait(20)
            return job.status()["result"]["files"][0]
        with Together():
            got = _both(export)
        files = _read(d)
        assert {len(files[got[n]]) for n in (1, 2)} == {10, 20} and len(files) == 2, files
        # an export that fails before anything is in its file leaves none
        real, rec.open_writer = rec.open_writer, _refuse
        remove, os.remove = os.remove, _remove_closed
        try:
            for gz in (False, True):
                job = ExportJob(hub, {"label": "no", "gzip": gz}, user="op", role="operator",
                                folder=d).start()
                assert job.wait(20) and job.state == "error", job.status()
        finally:
            rec.open_writer, os.remove = real, remove
        assert set(_read(d)) == set(files), os.listdir(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("two recordings, two exports of one name at one moment: a file each  OK")


def _remove_closed(path, _remove=os.remove):
    """os.remove() as Windows has it: not a file that is open, in this process too."""
    fds = "/proc/self/fd"
    for fd in os.listdir(fds) if os.path.isdir(fds) else ():
        try:
            if os.path.samefile(os.path.join(fds, fd), path):
                raise PermissionError(errno.EACCES, "in use", path)
        except FileNotFoundError:   # (this listing's own)
            pass
    _remove(path)


def _refuse(*_a, **_kw):
    raise OSError(errno.EIO, "I/O error")


def _numbers(folder):
    from ser2netweb.can.replay import open_log
    out = {}
    for name in sorted(os.listdir(folder)):
        with open_log(os.path.join(folder, name)) as reader:
            out[name] = [int.from_bytes(r.frame.data, "big") for r in reader]
    return out


# ------------------------------------------------------------------------ what is written
class Disk:
    """The files TraceFiles writes into: a write to the disk of more than `room` bytes in
    all fails (None: it takes everything)."""

    def __init__(self):
        self.room = None
        self.opened = 0

    def __enter__(self):
        rec.open = self.open      # (the module's own name for the built-in)
        return self

    def __exit__(self, *_exc):
        del rec.open

    def open(self, path, mode):
        assert mode == "xb"
        self.opened += 1
        open(path, mode).close()
        return io.BufferedWriter(_Raw(path, self))


class _Raw(io.FileIO):
    def __init__(self, path, disk):
        super().__init__(path, "wb")
        self.disk = disk

    def write(self, data):
        if self.disk.room is not None:
            if self.disk.room <= 0:
                raise OSError(errno.EDQUOT if hasattr(errno, "EDQUOT") else errno.ENOSPC,
                              "Disk quota exceeded")
            data = bytes(data)[:self.disk.room]
            self.disk.room -= len(data)
        return super().write(data)


def test_frames_in_a_buffer_are_not_written():
    d = _tmp()
    try:
        with Disk() as disk:
            tf = TraceFiles(d, BID, "a", "candump")
            tf.write(_frames(10))
            tf.flush()
            disk.room = 0
            tf.write(_frames(5, 11))           # (into the buffer)
            assert tf.frames == 15
            try:
                tf.flush()
                raise AssertionError("a flush that failed passed")
            except OSError:
                pass
            assert tf.frames == 10, tf.frames
            assert list(_read(d).values()) == [list(range(1, 11))]
            # nothing of a file reached the disk: no file
            try:
                tf.write(_frames(5, 16))
                tf.flush()
                raise AssertionError("a flush that failed passed")
            except OSError:
                pass
            assert tf.frames == 10 and len(tf.files) == 1 and len(os.listdir(d)) == 1, tf.files
            # part of what waited did
            size = os.path.getsize(os.path.join(d, tf.files[0])) // 10
            disk.room = size * 3 + 5
            tf = TraceFiles(d, BID, "b", "candump")
            for i in range(8):
                tf.write(_frames(1, 100 + i))
            try:
                tf.close()
                raise AssertionError("a close that failed passed")
            except OSError:
                pass
            assert tf.frames == 3, tf.frames
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("frames that only reached a buffer are not counted as written; an empty file goes  OK")


def test_only_what_is_missing_is_lost():
    d = _tmp()
    try:
        # the third write of a batch of five fails
        real = rec.open_writer
        writes = [0]

        def opener(fmt, out, **opts):
            w = real(fmt, out, **opts)
            write = w.write

            def failing(frames, bus=""):
                writes[0] += 1
                if writes[0] == 3:
                    raise OSError(errno.EIO, "I/O error")
                write(frames, bus)
            w.write = failing
            return w
        rec.open_writer = opener
        try:
            hub = Hub()
            cap = Capture(hub, {}, user="op", role="operator", folder=d).start()
            hub.add(_frames(5000, ts=time.time_ns()))
            _wait(lambda: cap.status()["result"]["lost"])
            cap.stop()
            assert cap.wait(10)
        finally:
            rec.open_writer = real
        r = cap.status()["result"]
        there = sum(len(v) for v in _read(d).values())
        assert there == 2000 and (r["frames"], r["lost"]) == (2000, 3000), (there, r)
        # the free space is looked at after a write that went well
        shutil.rmtree(d)
        check, calls = storage.check_space, [0]

        def space(path, resuming=False):
            calls[0] += 1
            if calls[0] == 2:
                raise storage.LowSpace(errno.ENOSPC, "the disk is almost full (test)")
        storage.check_space = space
        try:
            hub = Hub()
            cap = Capture(hub, {}, user="op", role="operator", folder=d)
            cap.files.SPACE_CHECK_BYTES = 10
            cap.start()
            hub.add(_frames(5, ts=time.time_ns()))
            _wait(lambda: cap.status()["result"]["paused"])
            r = cap.status()["result"]
            assert (r["frames"], r["lost"]) == (5, 0), r
            cap.stop()
            assert cap.wait(10)
        finally:
            storage.check_space = check
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a write failing in a batch: the frames before it count as written  OK")


def test_a_failure_that_lasts():
    d = _tmp()
    log, logs = _log("lasts")
    try:
        with Disk() as disk:
            disk.room = 0
            hub = Hub(_bus(trace=True))
            trace = FastTrace(hub, hub.bus, d, log=log).start()
            sent = 0
            until = time.monotonic() + 1.0
            while time.monotonic() < until or disk.opened < 4:
                hub.add(_frames(1, sent + 1, ts=time.time_ns()))
                sent += 1
                if sent > 5:
                    # (its thread may not have come to the first write yet)
                    _wait(lambda: trace.describe()["paused"] and trace.describe()["write_error"])
                time.sleep(0.005)
                assert time.monotonic() < until + 20, "never tried again"
            _wait(lambda: trace.describe()["lost"] == sent)
            assert trace.describe()["frames"] == 0 and os.listdir(d) == [], os.listdir(d)
            said = [x for x in logs.lines if "written" in x]
            assert len(said) == 1 and "not written (Disk quota exceeded)" in said[0], said[:4]
            disk.room = None
            hub_seq = sent
            while trace.describe()["frames"] < 3:
                hub.add(_frames(1, hub_seq + 1, ts=time.time_ns()))
                hub_seq += 1
                time.sleep(0.01)
                assert hub_seq < sent + 3000, trace.describe()
            assert trace.stop(10)
        s = trace.describe()
        files = _read(d)
        there = sum(len(v) for v in files.values())
        assert s["frames"] == there and s["frames"] + s["lost"] == hub_seq, (s, there, hub_seq)
        assert not s["paused"] and len(files) == 1, s
        said = [x for x in logs.lines if "written" in x]
        assert len(said) == 3 and f"written again ({s['lost']} frame(s) missing)" in said[1], said
        with open(os.path.join(d, s["files"][0]), encoding="utf-8") as f:
            notes = [ln for ln in f if ln.startswith("#")]
        assert len(notes) == 1 and int(notes[0].split()[2]) == s["lost"], notes
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a disk that takes nothing for a while: one line in the log, no empty files, every "
          "frame counted and noted once  OK")


def test_a_real_limit():
    if os.name == "nt":
        print("SKIP: a limit of the file size (RLIMIT_FSIZE is POSIX)")
        return
    import resource
    import signal
    d = _tmp()
    old = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (20_000, old[1]))
        hub = Hub(_bus(trace=True))
        trace = FastTrace(hub, hub.bus, d).start()
        for k in range(300):
            hub.add(_frames(5, k * 5 + 1, ts=time.time_ns()))
            time.sleep(0.002)
        _wait(lambda: trace.describe()["frames"] + trace.describe()["lost"] == 1500)
        assert trace.stop(10)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old)
        signal.signal(signal.SIGXFSZ, handler)
    try:
        s = trace.describe()
        there = sum(len([n for n in v if n]) for v in _whole(d).values())
        assert s["lost"] > 0 and s["frames"] + s["lost"] == 1500, s
        # (a frame whose line was cut, and those of the piece that holds it, count as lost)
        assert s["frames"] <= there <= s["frames"] + 5 * len(s["files"]), (s, there)
        assert all(os.path.getsize(os.path.join(d, n)) for n in os.listdir(d))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a file size the system limits: what is counted is what the files have  OK")


def _whole(folder):
    """As _read, of whole lines."""
    out = {}
    for name in os.listdir(folder):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            out[name] = [1 for ln in f if ln.startswith("(") and ln.endswith("\n")]
    return out


# ------------------------------------------------------------------------ the clock, names
def test_the_clock_set_back():
    formats = ["candump", "csv", "pcapng", "asc", "trc"]
    if need("can", what="a BLF trace over a clock set back (python-can)"):
        formats.append("blf")
    for fmt in formats:
        d = _tmp()
        try:
            tf = TraceFiles(d, BID, "clock", fmt)
            tf.write([Frame(i + 1, T0 + i * SEC, 0, 0x100, 0, 1, b"\x01", 0) for i in range(5)])
            back = T0 - 3600 * SEC
            tf.write([Frame(6, T0 + 5 * SEC, 0, 0x100, 0, 1, b"\x01", 0)]
                     + [Frame(7 + i, back + i * SEC, 0, 0x100, 0, 1, b"\x02", 0)
                        for i in range(5)])
            tf.close()
            relative = fmt in ("asc", "trc", "blf")
            assert len(tf.files) == (2 if relative else 1), (fmt, tf.files)
            assert tf.frames == 11
            times = [r.frame.ts for r in read_frames(os.path.join(d, tf.files[-1]))][-5:]
            assert [t - times[0] for t in times] == [i * SEC for i in range(5)], (fmt, times)
            if fmt in ("asc", "trc"):
                with open(os.path.join(d, tf.files[1]), encoding="utf-8") as f:
                    assert "the clock was set back" in f.read(), fmt
            # frames a little out of order are no step
            tf = TraceFiles(d, BID, "order", fmt)
            tf.write([Frame(1, T0, 0, 0x100, 0, 1, b"\x01", 0),
                      Frame(2, T0 - 1_000_000, 0, 0x100, 0, 1, b"\x01", 0)])
            tf.close()
            assert len(tf.files) == 1, fmt
        finally:
            shutil.rmtree(d, ignore_errors=True)
    print("the clock set back: ASC, TRC and BLF go on in a new file with its own times  OK")


def test_names_and_sizes():
    d = _tmp()
    try:
        hub = Hub(_bus(trace=True))
        trace = FastTrace(hub, hub.bus, d)
        trace.files.rotate_bytes = 1
        trace.start()
        for i in range(30):
            hub.add(_frames(1, i + 1, ts=time.time_ns()))
        _wait(lambda: trace.describe()["frames"] == 30)
        names = trace.describe()["files"]
        assert len(os.listdir(d)) == 30 and len(names) == 20, len(names)
        assert trace.stop(10)
        newest = [f["name"] for f in bus_files(d, BID)]
        assert set(names) <= set(newest)
        # (the size of a file being written: os.stat's; a directory entry's may be old)
        path = os.path.join(d, names[-1])

        class Entry:
            def __init__(self):
                self.name, self.path = names[-1], path

            def stat(self, follow_symlinks=True):
                return os.stat_result((0o100600, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        real, os.scandir = os.scandir, lambda _folder: [Entry()]
        try:
            got = bus_files(d, BID)
        finally:
            os.scandir = real
        assert [f["size"] for f in got] == [os.path.getsize(path)], got
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a trace's status names its newest 20 files; a file's size is the one it has now  OK")


def main():
    test_two_recordings_of_one_name()
    test_frames_in_a_buffer_are_not_written()
    test_only_what_is_missing_is_lost()
    test_a_failure_that_lasts()
    test_a_real_limit()
    test_the_clock_set_back()
    test_names_and_sizes()
    print("\nPASS: CAN recording files")


if __name__ == "__main__":
    main()
