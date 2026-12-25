"""The archive's rounds and its watcher (ser2netweb/history/archive/manager.py) where
something happens at the wrong moment or lasts too long: each test on its own, with folder
destinations in this process (tests/_asgi.py).

Checked:
  * the watcher keeps a few numbers of each segment, not the lines' block indexes: a second
    look opens no closed segment, however many lines there are, and plans the same files;
  * a segment the line drops after the file was planned and before it is read: missed, never
    claimed (a text format and the raw archive); numbers an unclean stop skipped are not
    counted as records dropped, also when they are fewer than the store's margin;
  * a round that ends after close(): no new threads, nothing saved;
  * a segment whose file is gone (missed, said), one that can't be read only as the file is
    made (not sent, made again); a folder that is gone or on a read-only file system;
  * a daily, hourly or segment destination whose time went by while ser2netweb was stopped:
    a round at the start;
  * a .sha256 the server refuses holds up neither the other lines nor the backup; a stop
    between a file and its .sha256 does not lose it;
  * a destination corrected, switched off or deleted while its round is under way;
  * Test connection of a dead mount holds up neither another test nor the passphrase;
  * another server in the destination's form: its host key is to be confirmed;
  * archive.json that can't be read for a moment, for good, or with values of a wrong type;
  * the file being made: counted as free space while it is open, closed when the disk is
    full; a damaged block the last file ended inside is passed over.

The watcher runs only where a test asks for it (running(..., archive=True)): elsewhere the
only rounds are those the test asks for (_asked), and a look of the watcher is _looked(),
which holds the rounds it would begin. A test that makes one file or segment fail names it
(_unreadable, _final): the size of a segment may be another's too, and a temporary name
holds random hex digits ("bad" among them, now and then).

Run: python3 tests/history/test_history_archive_rounds.py
"""
import asyncio
import builtins
import contextlib
import dataclasses
import datetime
import errno
import json
import os
import random
import shutil
import sys
import threading
import time
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from ser2netweb.history import reader as hr, store as hs
from ser2netweb.history.archive import crypto, manager as am
from ser2netweb.history.archive import protocols as am_protocols
from ser2netweb.history.archive.protocols import FolderDestination, _Reader

MIDS = [f"a000000000{n:02d}" for n in range(1, 11)]
KEYS = [f"m-{m}" for m in MIDS]
K1, K2 = KEYS[:2]


def config(lines=2, mb=1, **more):
    """`lines` mappings (L1, L2, ...) whose histories keep `mb` MB each."""
    return {"instance_id": "4157000000000007", "admin_ui": {"node_name": "node-r"},
            "mappings": [{"id": m, "name": f"L{n + 1}", "enabled": False,
                          "serial": {"port": f"/dev/ttyS-r{n}"},
                          "network": {"port": 47300 + n}}   # fixed port: never started
                         for n, m in enumerate(MIDS[:lines])],
            "history": {"default_mb": 100, "lines": {k: {"mb": mb} for k in KEYS[:lines]}},
            **more}


def _traffic(a, key, n, seed=1, size=60):
    line = a.state.history.line(key)
    rng = random.Random(seed)
    sid = line.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    for i in range(n):
        line.from_device(b"rep%05d " % i + rng.randbytes(size))
    line.close_session(sid, "client-closed")
    a.state.history.store(key).flush().result(timeout=60)


def _add(a, **fields):
    data = {"name": "nas", "protocol": "folder", "folder": os.path.join(a.tmp, "archive"),
            "format": "jsonl", "gzip": False, "schedule": "hourly",
            "template": "{line}/{seq}.{ext}", **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


class running:
    """An App whose history (and with `archive` its watcher) runs."""

    def __init__(self, cfg, archive=False):
        self.app, self.archive = App(cfg), archive

    def __enter__(self):
        a = self.app.__enter__()
        a.loop.run_until_complete(a.state.history.start())
        if self.archive:
            a.loop.run_until_complete(a.state.archive.start())
        return a

    def __exit__(self, *exc):
        a = self.app
        try:
            a.loop.run_until_complete(a.state.archive.close())
            a.loop.run_until_complete(a.state.history.close())
        finally:
            a.__exit__(*exc)


# ---------------------------------------------------------------------------- the look
def test_look_reads_a_segment_once():
    with running(config(lines=10)) as a:
        arch, history = a.state.archive, a.state.history
        for key in KEYS:
            _traffic(a, key, 2500)
        dest = _add(a, lines=[])
        opened = []
        real_open = hr._FolderSource.open

        def counted(self, name):
            opened.append((os.path.basename(self.folder), name))
            return real_open(self, name)

        hr._FolderSource.open = counted
        try:
            first = arch._measure([dest])[dest.id]
            assert len(opened) >= 20 and set(first) == set(KEYS), (len(opened), sorted(first))
            assert not history._readers, "no reader with a line's block index is kept"
            opened.clear()
            assert arch._measure([dest])[dest.id] == first
            assert opened == [], f"{len(opened)} segments read again, nothing changed"
            _traffic(a, K1, 5, seed=2)
            more = arch._measure([dest])[dest.id]
            assert len(opened) == 1 and opened[0][0] == K1, opened
            assert more[K1]["unsent"] > first[K1]["unsent"]
        finally:
            hr._FolderSource.open = real_open
        # the same plans as from the whole index
        whole, (short, _man) = history.reader(K1).segments(), arch._look(K1)
        assert max(len(i.blocks) for i in whole) > 1 >= max(len(i.blocks) for i in short)
        lo, hi = whole[0].blocks[0].first_no, am.newest_no(whole)
        assert am.newest_no(short) == hi
        for mark in (None, *({"no": n, "gen": 1} for n in (lo, (lo + hi) // 2, hi - 1, hi))):
            after = mark["no"] if mark else lo - 1
            assert am.unsent_bytes(short, after) == am.unsent_bytes(whole, after), mark
            assert am.seg_of(short, after) == am.seg_of(whole, after), mark
            for raw in (False, True):
                for limit in (1, 200_000, am.FILE_SOURCE_MAX):
                    assert am.plan(short, mark, raw, limit) == am.plan(
                        whole, mark, raw, limit), (mark, raw, limit)
        # a round leaves no reader behind either
        history._readers.clear()
        assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        assert not history._readers, list(history._readers)
    print("the watcher's look: a closed segment read once, no block index kept, the same "
          "plans  OK")


def _run(a, coro):
    return a.loop.run_until_complete(coro)


def _asked(a, dest):
    return _run(a, a.state.archive.round(dest.id, ["asked"]))


def _looked(a, arch, *dests):
    """One look of the watcher, as each 15 s; the rounds it would begin are not made."""
    async def held(dest_id, _reasons):
        arch._workers.pop(dest_id, None)

    with mock.patch.object(arch, "_run", held):
        _run(a, arch._check({d.id: float("inf") for d in dests}, False))
        _run(a, asyncio.sleep(0))
    assert not arch._workers, arch._workers


@contextlib.contextmanager
def _unreadable(name, fails):
    """Reading the footer of the segment `name` fails (EIO) while fails() says so, whoever
    reads it; every other segment is read as ever."""
    real_from, real_foot = hr.HistoryReader._read_from, hr.split_footer
    now = threading.local()   # (the segment this thread reads)

    def read_from(self, info, read_at, size):
        now.name = info.name
        try:
            return real_from(self, info, read_at, size)
        finally:
            now.name = None

    def foot(read_at, size, header_len):
        if getattr(now, "name", None) == name and fails():
            raise OSError(errno.EIO, "Input/output error")
        return real_foot(read_at, size, header_len)

    with mock.patch.object(hr.HistoryReader, "_read_from", read_from), \
            mock.patch.object(hr, "split_footer", foot):
        yield


def _final(path):
    """The name a file gets, of its temporary one (".<name>.<token>.part")."""
    name = path.rpartition("/")[2]
    return name[1:].rsplit(".", 2)[0] if name.endswith(".part") else name


def _out(a):
    return os.path.join(a.tmp, "archive")


def _tree(root):
    return sorted(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                  for d, _s, ns in os.walk(root) for n in ns)


def _read(*path):
    with open(os.path.join(*path), encoding="utf-8") as fh:
        return fh.read()


def _numbers(root):
    return sorted(json.loads(x)["no"] for f in _tree(root) if f.endswith(".jsonl")
                  for x in _read(root, f).splitlines())


async def _until(what, seconds=30):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "waited in vain"
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------- what is claimed
def test_dropped_before_the_build():
    for fmt in ("jsonl", "raw"):
        with running(config()) as a:
            _traffic(a, K1, 6000)
            dest = _add(a, format=fmt, lines=[K1])
            infos = [i for i in a.state.history.reader(K1).segments() if i.blocks]
            lost = (infos[0].blocks[0].first_no, infos[0].blocks[-1].last_no)
            store, real, dropped = a.state.history.store(K1), am._Sink, []
            real_write = am.write_archive

            def drop():   # (after the plan was checked, before the history is read)
                if not dropped:
                    dropped.append(store._drop_for_room())

            def sink(*args, **kw):
                drop()
                return real(*args, **kw)

            def write(*args, **kw):
                drop()
                return real_write(*args, **kw)

            am._Sink, am.write_archive = sink, write
            try:
                assert _asked(a, dest) is True, a.state.archive.status(dest.id)["error"]
            finally:
                am._Sink, am.write_archive = real, real_write
            assert dropped == [True], dropped
            st = a.state.archive.status(dest.id)
            assert st["missed"] == lost[1] - lost[0] + 1, (fmt, st["missed"], lost)
            files = [f for f in _tree(_out(a)) if not f.endswith(".sha256")]
            side = _read(_out(a), files[0] + ".sha256")
            assert f"not archived: records {lost[0]}-{lost[1]} " in side, (fmt, side)
            assert f"# records {lost[1] + 1}-" in side, (fmt, side)
            if fmt == "raw":
                with zipfile.ZipFile(os.path.join(_out(a), files[0])) as z:
                    segs = [n for n in z.namelist() if n.endswith(".s2h")]
                assert infos[0].name not in segs and segs, segs
    print("a segment dropped just before the file is made: missed, never claimed  OK")


def test_unclean_stop_numbers():
    with running(config()) as a:
        arch, history = a.state.archive, a.state.history
        dest = _add(a, lines=[K1])
        _traffic(a, K1, 200)
        assert _asked(a, dest) is True
        mark = arch.status(dest.id)["lines"][K1]["no"]
        _traffic(a, K1, 4000, seed=2)   # (the destination is away)
        folder = os.path.join(history.folder, K1)
        shutil.copytree(folder, folder + "-cut")   # (the disk as a power cut leaves it)
        _run(a, history.close())
        shutil.rmtree(folder)
        os.rename(folder + "-cut", folder)
        _run(a, history.start())
        _traffic(a, K1, 100, seed=3)
        blocks = [b for i in history.reader(K1).segments() for b in i.blocks]
        steps = [(p.last_no, n.first_no) for p, n in zip(blocks, blocks[1:], strict=False)
                 if n.first_no > p.last_no + 1]
        assert len(steps) == 1 and steps[0][1] - steps[0][0] > 1_000_000, steps
        _looked(a, arch, dest)
        first = 0
        for more in range(8):   # (until the limit has dropped all from before the cut: how
            # many records that takes depends on the clock, equal times take less room)
            _traffic(a, K1, 14_000 if not more else 4000, seed=4 + more)
            first = next(i.blocks[0].first_no for i in history.reader(K1).segments()
                         if i.blocks)
            if first > steps[0][1]:
                break
        assert first > steps[0][1], (first, steps)
        lost = (steps[0][0] - mark) + (first - steps[0][1])
        # ... kept over a restart
        _run(a, arch.close())
        arch = a.state.archive = am.ArchiveManager(a.state)
        arch._load()
        assert _asked(a, dest) is True, arch.status(dest.id)["error"]
        assert arch.status(dest.id)["missed"] == lost, (arch.status(dest.id)["missed"], lost)
        side = _read(_out(a), "L1/000002.jsonl.sha256")
        assert f"not archived: records {mark + 1}-{first - 1} ({lost}) " in side, side
        # a step alone is no loss: nothing is said
        arch._marks[dest.id]["lines"][K2] = {"no": 5}
        arch._skips[K2] = {"gen": None, "ranges": [[6, 1_000_005]]}
        assert arch._records(K2, 6, 1_000_005) == 0 and arch._records(K2, 6, 1_000_006) == 1
        arch._count_missed(dest, K2, 6, 1_000_005)
        assert arch.status(dest.id)["missed"] == lost
    print("the numbers an unclean stop skipped are not counted as dropped records  OK")


def _cut(a, key):
    """The history as a power cut leaves the disk now, started again."""
    history = a.state.history
    folder = os.path.join(history.folder, key)
    shutil.copytree(folder, folder + "-cut")
    _run(a, history.close())
    shutil.rmtree(folder)
    os.rename(folder + "-cut", folder)
    _run(a, history.start())


def _first(a, key):
    return next(i.blocks[0].first_no for i in a.state.history.reader(key).segments()
                if i.blocks)


def test_skipped_numbers_of_the_history_before():
    for away in (False, True):   # (the new history first seen by this manager, by the next)
        with running(config()) as a:
            arch, history = a.state.archive, a.state.history
            dest = _add(a, lines=[K1])
            folder = os.path.join(history.folder, K1)
            _traffic(a, K1, 200)
            _cut(a, K1)
            _traffic(a, K1, 100, seed=3)
            assert _asked(a, dest) is True
            (lo, hi), = arch._skips[K1]["ranges"]
            assert lo < 1000 and hi > 1_000_000, (lo, hi)
            # only its manifest written again: the same history, the numbers stay known
            _run(a, history.close())
            os.remove(os.path.join(folder, "manifest.json"))
            _run(a, history.start())
            _traffic(a, K1, 5, seed=4)
            gen = arch._skips[K1]["gen"]
            infos, man = arch._look(K1)
            assert man["created_ns"] != gen
            later = [i for i in infos if i.blocks][-1:]   # (the step's segment dropped)
            arch._learn_skips(K1, man["created_ns"],
                              [dataclasses.replace(i, steps=()) for i in later])
            assert arch._skips[K1]["ranges"] == [[lo, hi]], arch._skips
            assert arch._skips[K1]["gen"] == man["created_ns"]
            _run(a, arch._save_missed())
            # begun again: records have these numbers now
            _run(a, history.close())
            shutil.rmtree(folder)
            if away:
                _run(a, arch.close())
                arch = a.state.archive = am.ArchiveManager(a.state)
                arch._load()
                assert arch._skips[K1]["ranges"] == [[lo, hi]], arch._skips
            _run(a, history.start())
            _traffic(a, K1, 300, seed=5)
            assert _asked(a, dest) is True, arch.status(dest.id)["error"]
            assert K1 not in arch._skips, arch._skips
            assert K1 not in json.loads(_read(arch.missed_path))["skipped"]
            mark = arch.status(dest.id)["lines"][K1]["no"]
            _traffic(a, K1, 25_000, seed=6)
            first = _first(a, K1)
            lost = first - 1 - mark
            assert mark < first - 1 < hi, (mark, first)
            assert _asked(a, dest) is True, arch.status(dest.id)["error"]
            assert arch.status(dest.id)["missed"] == lost, (arch.status(dest.id), lost)
            sides = "".join(_read(_out(a), f) for f in _tree(_out(a)) if f.endswith(".sha256"))
            assert f"not archived: records {mark + 1}-{first - 1} ({lost}) " in sides, sides
            # a line whose folder is gone: its entry goes at the next write
            arch._skips["m-gone"] = {"gen": 1, "ranges": [[5, 9]], "no": 10, "seg": [1, 1]}
            arch._missed_changed = True
            _run(a, arch._save_missed())
            assert "m-gone" not in arch._skips
            assert json.loads(_read(arch.missed_path))["skipped"] == {}
    print("the skipped numbers go with their history: one begun again counts its own  OK")


def test_skipped_numbers_named_by_the_mark():
    """The newest segment can't be opened at a start: the store goes on from the segment
    before it, so fewer numbers than its margin are free of records; its MARK says so."""
    real = open
    with running(config()) as a:
        arch, history = a.state.archive, a.state.history
        dest = _add(a, lines=[K1])
        _traffic(a, K1, 4000)
        assert _asked(a, dest) is True
        mark = arch.status(dest.id)["lines"][K1]["no"]
        folder = os.path.join(history.folder, K1)
        _run(a, history.close())
        newest = os.path.join(folder, max(n for n in os.listdir(folder)
                                          if n.endswith(".s2h")))

        def fails(name, *args, **kw):
            if str(name) == newest:
                raise PermissionError(13, "in use", newest)
            return real(name, *args, **kw)

        with mock.patch.object(hs, "open", fails, create=True), \
                mock.patch.object(hs.HistoryStore, "OPEN_WAIT_S", 0):
            _run(a, history.start())
            _traffic(a, K1, 100, seed=2)
        infos, _man = arch._look(K1)
        old = next(i for i in infos if newest.endswith(hs.segment_name(i.seq)))
        new = next(i for i in infos if i.seq == old.seq + 1)
        lo, hi = old.blocks[-1].last_no + 1, new.blocks[0].first_no - 1
        assert 0 < hi - lo + 1 < hs.HistoryStore.NO_MARGIN, (lo, hi)
        assert _asked(a, dest) is True, arch.status(dest.id)["error"]
        assert arch._skips[K1]["ranges"] == [[lo, hi]], (arch._skips, lo, hi)
        assert arch._records(K1, mark + 1, hi + 5) == lo - 1 - mark + 5
        assert not arch.status(dest.id)["missed"], arch.status(dest.id)
        # the segment is read once for it, not at each look
        with mock.patch.object(hr.HistoryReader, "_read", side_effect=AssertionError):
            assert arch._look(K1)[0] == infos
    print("the numbers skipped are those the MARK names, also fewer than the margin  OK")


def test_round_that_outlasts_the_stop():
    """A round close() did not wait for: it ends without new threads and saves nothing (the
    next process may have written archive.json by then)."""
    for how in ("cancelled", "goes on"):
        with running(config()) as a, mock.patch.object(am, "CLOSE_S", 0.1):
            arch = a.state.archive
            dest = _add(a, lines=[K1])
            _traffic(a, K1, 20)

            async def go(arch=arch, dest=dest, how=how):
                began, gate = asyncio.Event(), asyncio.Event()

                async def slow(*_args):
                    began.set()
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        await gate.wait()
                        if how == "cancelled":
                            raise

                with mock.patch.object(arch, "_send_line", slow):
                    task = asyncio.create_task(arch._run(dest.id, ["asked"]))
                    arch._workers[dest.id] = task
                    await asyncio.wait_for(began.wait(), 20)
                    await arch.close()
                    assert not task.done() and not arch._pools, how
                    with open(arch.path, "w", encoding="utf-8") as fh:
                        fh.write("another's")
                    arch._missed_changed = True
                    gate.set()
                    await asyncio.wait([task], timeout=20)
                assert task.done(), how
                assert not arch._pools, (how, arch._pools)
                assert _read(arch.path) == "another's", how
                assert not os.path.exists(arch.missed_path), how
            _run(a, go())
            os.remove(arch.path)
            _run(a, arch.start())   # (started again: its threads are there again)
            assert arch._pools
    print("a round that ends after the stop makes no threads and saves nothing  OK")


def test_segment_unreadable_for_a_moment():
    for fmt in ("raw", "jsonl"):
        for which in ("oldest", "middle", "newest"):
            with running(config()) as a:
                arch, history = a.state.archive, a.state.history
                dest = _add(a, format=fmt, lines=[K1])
                _traffic(a, K1, 9000)
                closed = [i for i in history.reader(K1).segments() if i.closed and i.blocks]
                assert len(closed) >= 3, len(closed)
                bad = closed[{"oldest": 0, "middle": 1, "newest": -1}[which]]
                # (up to the one before it was sent)
                before = bad.blocks[0].first_no - 1
                arch._marks_of(dest.id)["lines"][K1] = {
                    "no": before, "gen": history.reader(K1).manifest()["created_ns"]}
                failed, away = [], [True]

                def fails(failed=failed, away=away):
                    failed.extend(away)
                    return bool(away)

                with _unreadable(bad.name, fails):
                    info = arch._measure([dest])[dest.id][K1]
                    assert failed and info["dropped"] == 0, (fmt, which, info["dropped"])
                    failed.clear()
                    arch._indexes.clear()
                    assert _asked(a, dest) is False and failed, (fmt, which)
                    st = arch.status(dest.id)
                    assert f"segment {bad.seq} " in st["error"], (fmt, which, st["error"])
                    assert not _tree(_out(a)) and st["missed"] == 0, (fmt, which)
                    away.clear()
                    assert _asked(a, dest) is True, arch.status(dest.id)["error"]
                assert arch.status(dest.id)["missed"] == 0
                files = [f for f in _tree(_out(a)) if not f.endswith(".sha256")]
                if fmt == "raw":
                    names = []
                    for f in files:
                        with zipfile.ZipFile(os.path.join(_out(a), f)) as z:
                            names += [n for n in z.namelist() if n.endswith(".s2h")]
                    assert names == [i.name for i in closed if i.seq >= bad.seq], names
                else:
                    assert _numbers(_out(a))[0] <= before + 2, which
    print("a segment that can't be read for a moment is read again, never left out  OK")


def test_segment_file_gone():
    """The file of a segment that was not sent yet is not there any more: its records are
    missed and said, and no file claims them; nothing is taken for missing twice."""
    for fmt in ("raw", "jsonl"):
        with running(config()) as a:
            arch = a.state.archive
            dest = _add(a, format=fmt, lines=[K1])
            _traffic(a, K1, 9000)
            infos = a.state.history.reader(K1).segments()
            gone = [i for i in infos if i.closed][1]
            lo, hi = gone.blocks[0].first_no, gone.blocks[-1].last_no
            os.remove(os.path.join(a.state.history.folder, K1, gone.name))
            assert _asked(a, dest) is True, (fmt, arch.status(dest.id)["error"])
            assert arch.status(dest.id)["missed"] == hi - lo + 1, (fmt, arch.status(dest.id))
            sides = [_read(_out(a), f) for f in _tree(_out(a)) if f.endswith(".sha256")]
            assert sum(f"not archived: records {lo}-{hi} " in s for s in sides) == 1, sides
            ranges = [tuple(map(int, s.split("# records ")[1].split(":")[0].split("-")))
                      for s in sides]
            assert not any(x <= hi and lo <= y for x, y in ranges), (fmt, lo, hi, ranges)
            if fmt == "jsonl":
                nos = _numbers(_out(a))
                assert not any(lo <= n <= hi for n in nos) and len(nos) == len(set(nos))
                assert nos[0] < lo and nos[-1] > hi, (nos[0], nos[-1])
    print("a segment whose file is gone: its records are said to be missing  OK")


def test_build_that_cant_read():
    """A read that fails only while the file is made: the file is not sent, the next round
    makes it whole (a text format and the raw archive)."""
    for fmt in ("raw", "jsonl"):
        with running(config()) as a:
            arch = a.state.archive
            dest = _add(a, format=fmt, lines=[K1])
            _traffic(a, K1, 9000)
            bad = [i for i in a.state.history.reader(K1).segments() if i.closed][1]
            real_build, failed = arch._build, []

            def build(*args, bad=bad, failed=failed, real_build=real_build):
                def fails():   # (each time while the first file is made)
                    if "over" in failed:
                        return False
                    failed.append(bad.name)
                    return True

                try:
                    with _unreadable(bad.name, fails):
                        return real_build(*args)
                finally:
                    failed.append("over")

            arch._build = build
            assert _asked(a, dest) is False and failed[0] == bad.name, (fmt, failed)
            assert not _tree(_out(a)), (fmt, _tree(_out(a)))
            assert _asked(a, dest) is True, arch.status(dest.id)["error"]
            assert arch.status(dest.id)["missed"] == 0
            if fmt == "raw":
                with zipfile.ZipFile(os.path.join(_out(a), next(
                        f for f in _tree(_out(a)) if f.endswith(".zip")))) as z:
                    assert z.getinfo(bad.name).file_size == bad.size
            else:
                nos = _numbers(_out(a))
                assert any(bad.blocks[0].first_no < n < bad.blocks[-1].last_no for n in nos)
    print("a segment that can't be read as the file is made: not sent, made again  OK")


def test_folder_that_is_gone():
    """A folder that had files and is gone (its share is not mounted) is not made again: the
    round and Test connection say so, the line keeps its place. Another folder is made."""
    with running(config()) as a:
        arch = a.state.archive
        dest = _add(a, lines=[K1])
        _traffic(a, K1, 50)
        assert _asked(a, dest) is True, arch.status(dest.id)["error"]
        mark = arch._marks_of(dest.id)["lines"][K1]["no"]
        os.rename(_out(a), _out(a) + ".unmounted")
        _traffic(a, K1, 50, seed=2)
        assert _asked(a, dest) is False
        assert "is gone: is its disk or share mounted?" in arch.status(dest.id)["error"]
        assert not os.path.exists(_out(a)), "made on the disk under the share"
        assert arch._marks_of(dest.id)["lines"][K1]["no"] == mark
        got = _run(a, arch.test(dest))
        assert not got["ok"] and "is gone" in got["detail"], got
        assert not os.path.exists(_out(a))
        os.rename(_out(a) + ".unmounted", _out(a))
        assert _asked(a, dest) is True, arch.status(dest.id)["error"]
        assert arch._marks_of(dest.id)["lines"][K1]["no"] > mark
        other = os.path.join(a.tmp, "other", "place")
        dest = _run(a, arch.save_destination({"folder": other}, dest.id, user="admin"))
        _traffic(a, K1, 50, seed=3)
        assert _asked(a, dest) is True and os.path.isdir(other), arch.status(dest.id)["error"]
    print("a folder that is gone is not made on the disk under its share  OK")


def test_read_only_folder():
    """A folder on a file system that is read-only for the process (also what systemd's
    ProtectSystem= makes so) is said as that, not as the account's rights."""
    if os.name != "posix":
        return
    from ser2netweb import i18n
    from ser2netweb.web.routes.archive import shown_reason
    with running(config()) as a:
        dest = _add(a, lines=[K1])
        real, real_vfs, real_open = os.access, os.statvfs, os.open

        class ReadOnly:
            f_flag = os.ST_RDONLY

        def refused(path, flags, *args, **kw):
            if flags & os.O_CREAT and str(path).startswith(_out(a)):
                raise OSError(errno.EROFS, "Read-only file system", path)
            return real_open(path, flags, *args, **kw)

        os.access, os.statvfs = lambda *_a, **_k: False, lambda _p: ReadOnly
        try:
            said = _run(a, a.state.archive.test(dest))["detail"]
        finally:
            os.access, os.statvfs = real, real_vfs
        assert "is read-only for ser2netweb" in said and "ReadWritePaths=" in said, said
        _traffic(a, K1, 50)
        os.open = refused
        try:
            assert _asked(a, dest) is False
        finally:
            os.open = real_open
        assert "is read-only for ser2netweb" in a.state.archive.status(dest.id)["error"]
        token = i18n.set_language("tr")
        try:
            assert shown_reason("x: " + said).startswith(f"x: {_out(a)} ser2netweb için")
            gone = am_protocols.FOLDER_GONE.format("/mnt/a b")
            assert shown_reason(gone).startswith("arşivin durduğu /mnt/a b klasörü yok")
        finally:
            i18n.reset(token)
    print("a read-only file system is told apart from the account's rights  OK")


# ---------------------------------------------------------------------------- when
def test_overdue_at_the_start():
    now = datetime.datetime(2026, 12, 14, 9, 30).timestamp()
    midnight = datetime.datetime(2026, 12, 14).timestamp()
    with running(config()) as a:
        arch = a.state.archive
        _traffic(a, K1, 10)
        ran = []

        async def fake_run(dest_id, reasons):
            ran.append(reasons)
            arch._workers.pop(dest_id, None)

        def look(first=True):
            ran.clear()
            _run(a, arch._check({}, first))
            _run(a, asyncio.sleep(0))
            return ran[0] if ran else []

        arch._run = fake_run
        real_now, am._now = am._now, lambda: now
        try:
            dest = _add(a, schedule="daily", lines=[K1])
            st = arch._st(dest.id)
            for last_ok, want in ((midnight - 3600, ["daily"]), (now - 60, [])):
                st["last_ok"] = last_ok
                assert look() == want, (last_ok, want, ran)
            st["last_ok"] = midnight - 3600
            assert look(first=False) == [], "only at the start"
            # one that never had a round: from when it was first seen on, over a restart
            st["last_ok"] = None
            arch._marks[dest.id].pop("since", None)
            assert look() == []
            with open(arch.path, encoding="utf-8") as fh:
                assert json.load(fh)["destinations"][dest.id]["since"] == now
            am._now = lambda: now + 24 * 3600
            assert look() == ["daily"]
            # hourly alike; "segment": one that closed and was not sent
            _run(a, arch.save_destination({"schedule": "hourly"}, dest.id))
            st["retry"], st["last_ok"] = False, now + 23 * 3600 - 1800
            assert look() == ["hourly"]
            _run(a, arch.save_destination({"schedule": "segment"}, dest.id))
            st["retry"] = False
            assert look() == []
            _traffic(a, K1, 2500, seed=2)
            arch._seen_seq.clear()
            infos, _man = arch._look(K1)
            arch._marks[dest.id]["lines"][K1] = {"no": infos[0].blocks[0].first_no}
            assert "segment" in look()
        finally:
            am._now = real_now
    for schedule in ("hourly", "daily"):
        for at in (midnight + 5, midnight + 100, now, now + 5 * 3600):
            due = am.last_due(schedule, at, 60)
            assert due <= at < am.next_due(schedule, at, 60) and am.next_due(
                schedule, due - 1, 60) == due, (schedule, at)
    assert am.last_due("segment", now) is None
    print("a schedule's time that went by while nothing ran: a round at the start  OK")


# ---------------------------------------------------------------------------- .sha256
def test_refused_sidecar_holds_up_nobody():
    real_n, crypto.LOG2_N = crypto.LOG2_N, 10
    backups = need("cryptography", what="encrypted configuration backups")
    real = FolderDestination._write
    refuse = [True]

    def write(self, src, path):
        if refuse[0] and "L1/" in path and ".sha256" in path:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(self, src, path)

    FolderDestination._write = write
    try:
        with running(config()) as a:
            arch = a.state.archive
            if backups:
                _run(a, arch.set_passphrase("a long enough passphrase"))
            _traffic(a, K1, 10)
            _traffic(a, K2, 10)
            dest = _add(a, lines=[K1, K2], backups=backups)
            assert _asked(a, dest) is False
            assert arch.status(dest.id)["state"] == "partial", arch.status(dest.id)
            for n in (2, 3):
                _traffic(a, K2, 10, seed=n)
                if backups:
                    os.remove(os.path.join(_out(a), next(
                        f for f in _tree(_out(a)) if f.endswith(".json.enc"))))
                    arch._marks[dest.id].pop("backup")
                assert _asked(a, dest) is False
                st = arch.status(dest.id)
                files = _tree(_out(a))
                assert f"L2/00000{n}.jsonl.sha256" in files, (n, st["error"], files)
                assert not backups or any(f.endswith(".json.enc") for f in files), files
                assert st["state"] == "partial" and set(st["line_errors"]) == {K1}, st
                assert arch._st(dest.id)["line_errors"][K1]["failures"] == n, st
            said = [x for x in a.lines if "L1/000001.jsonl.sha256" in x]
            assert len(said) == 1, said
            # a round of the other lines while L1 waits: its .sha256 waits with it
            _traffic(a, K2, 10, seed=9)
            assert _run(a, arch.round(dest.id)) is False and "L2/000004.jsonl" in _tree(_out(a))
            assert arch._st(dest.id)["line_errors"][K1]["failures"] == 3
            refuse[0] = False
            assert _asked(a, dest) is True, arch.status(dest.id)
            assert "L1/000001.jsonl.sha256" in _tree(_out(a))
            assert "pending" not in arch._marks[dest.id]
    finally:
        FolderDestination._write = real
        crypto.LOG2_N = real_n
    print("a .sha256 that is refused: the other lines and the backup go on  OK")


def test_refused_sidecar_gives_the_others_their_turn():
    real = FolderDestination._write
    tried = []

    def write(self, src, path):
        if ".sha256" in path:
            tried.append(_final(path))
            if tried[-1].startswith("bad"):
                raise PermissionError(errno.EACCES, "Permission denied")
        return real(self, src, path)

    FolderDestination._write = write
    try:
        with running(config()) as a:
            arch = a.state.archive
            _traffic(a, K1, 10)
            dest = _add(a, lines=[K1])
            _asked(a, dest)
            for key in (K1, ""):   # ("": as 3.12.0 kept them, and the backups')
                names = ["L1/bad1", "L1/good1", "L2/good2", "L2/bad2", "L2/good3"]
                arch._marks_of(dest.id)["pending"] = [
                    {"path": f"{n}{len(key)}.jsonl.sha256", "data": "x\n", "key": key}
                    for n in names]
                tried.clear()
                _asked(a, dest)
                bad = [p for p in tried if p.startswith("bad")]
                assert len(bad) == (1 if key else 2), (key, tried)
                for _n in range(3):
                    _asked(a, dest)
                left = sorted(p["path"] for p in arch._marks_of(dest.id)["pending"])
                assert left == [f"L{n}/bad{n}{len(key)}.jsonl.sha256" for n in (1, 2)], left
    finally:
        FolderDestination._write = real
    print("a .sha256 refused for good: the ones after it get their turn  OK")


def test_stop_before_the_sidecar():
    real_n, crypto.LOG2_N = crypto.LOG2_N, 10
    try:
        with running(config()) as a:
            arch = a.state.archive
            backups = need("cryptography", what="encrypted configuration backups")
            if backups:
                _run(a, arch.set_passphrase("a long enough passphrase"))
            _traffic(a, K1, 10)
            dest = _add(a, lines=[K1], backups=backups)
            real = FolderDestination.put

            async def stopped(self, src, path):
                if path.endswith(".sha256"):
                    raise asyncio.CancelledError()
                return await real(self, src, path)

            for ending in (".jsonl", *([".json.enc"] if backups else [])):
                FolderDestination.put = stopped
                try:
                    _asked(a, dest)
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("the round went on")
                finally:
                    FolderDestination.put = real
                bare = [f for f in _tree(_out(a)) if f.endswith(ending)]
                assert len(bare) == 1 and bare[0] + ".sha256" not in _tree(_out(a)), bare
                _run(a, arch.close())
                arch = a.state.archive = am.ArchiveManager(a.state)   # (the next start)
                arch._load()
                if ending == ".jsonl" and backups:
                    conn = arch._open(dest)
                    _run(a, arch._pending(dest, conn))
                else:
                    assert _asked(a, dest) is True, arch.status(dest.id)["error"]
                assert bare[0] + ".sha256" in _tree(_out(a)), (ending, _tree(_out(a)))
    finally:
        crypto.LOG2_N = real_n
    print("a stop between a file (a backup) and its .sha256: it goes up after the start  OK")


# ---------------------------------------------------------------------------- changed meanwhile
def test_corrected_while_the_old_one_is_tried():
    with running(config(), archive=True) as a:
        arch = a.state.archive
        _traffic(a, K1, 10)
        dest = _add(a, lines=[K1], folder=os.path.join(a.tmp, "dead"))
        arch._st(dest.id).update(failures=5, state="failing", error="no answer in time",
                                 retry=True, retry_at=am._mono())
        waiting, answer = threading.Event(), threading.Event()
        real = FolderDestination._connect

        def connect(self):
            if self.dest.folder.endswith("dead"):
                waiting.set()
                answer.wait(30)
                raise TimeoutError("timed out")
            return real(self)

        async def go():
            arch.wake()
            await _until(waiting.is_set)
            await arch.save_destination({"folder": _out(a)}, dest.id)
            answer.set()
            await _until(lambda: arch.status(dest.id)["state"] == "ok", 12)

        FolderDestination._connect = connect
        try:
            _run(a, go())
        finally:
            FolderDestination._connect = real
        assert "L1/000001.jsonl" in _tree(_out(a)) and arch._st(dest.id)["failures"] == 0
        assert not [x for x in a.lines if "failure" in x], "the old address's failure said"
        # a line's own back-off ends with a change too
        arch._st(dest.id)["line_errors"] = {K1: {"failures": 5, "error": "x",
                                                 "retry_at": am._mono() + 1000}}
        _run(a, arch.save_destination({"template": "{line}/n{seq}.{ext}"}, dest.id))
        assert not arch._line_waits(dest.id, K1, am._mono())
    print("a destination corrected while its old address is tried: tried at once as it is  OK")


def test_switched_off_or_deleted_while_sending():
    real_max, real_min = am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN
    real_read = _Reader.read
    am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN = 32 * 1024, 1024   # (many files: a long backlog)

    def slow(self, n=-1):
        time.sleep(0.02)
        return real_read(self, n)

    _Reader.read = slow
    try:
        for what in ("off", "deleted", "template"):
            with running(config(), archive=True) as a:
                arch = a.state.archive
                _traffic(a, K1, 4000)
                dest = _add(a, lines=[K1])

                def files(a=a):
                    return [f for f in _tree(_out(a)) if f.endswith(".jsonl")
                            and "/." not in f]

                async def go(what=what, a=a, arch=arch, dest=dest, files=files):
                    arch.upload_now(dest.id)
                    await _until(lambda: len(files()) >= 2)
                    task = arch._workers[dest.id]
                    if what == "deleted":
                        await arch.delete_destination(dest.id)
                    else:
                        await arch.save_destination(
                            {"enabled": False} if what == "off" else
                            {"template": "{line}/new-{seq}.{ext}"}, dest.id)
                    there = len(files())
                    await asyncio.wait({task}, timeout=30)
                    assert task.done()
                    return there

                there = _run(a, go())
                if what == "template":   # (a round with the new one follows at once)
                    _run(a, _until(lambda f=files: any("new-" in x for x in f()), 12))
                    old = [f for f in files() if "new-" not in f]
                    assert len(old) <= there + 1, (there, len(old))
                    continue
                assert len(files()) <= there + 1, (what, there, len(files()))
                time.sleep(0.3)
                assert len(files()) <= there + 1, (what, "the copy went on")
                if what == "deleted":
                    assert dest.id not in arch._status and dest.id not in arch._marks
                else:
                    assert arch.status(dest.id)["state"] == "off"
                    assert not arch._st(dest.id)["uploading"]
    finally:
        am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN = real_max, real_min
        _Reader.read = real_read
    print("a destination switched off, deleted or changed while files go to it: the round "
          "ends  OK")


def test_other_server_in_the_form():
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    other = key[:-2] + "Ka"
    base = am.destination_from({"name": "s", "protocol": "sftp", "host": "old.example",
                                "username": "u", "credentials": {"password": "p"},
                                "host_key": key})
    typed = {"credentials": {"password": "p"}, "host": "new.example"}
    # (the form always sends the key it was opened with)
    assert am.destination_from({**typed, "host_key": key}, base).host_key == ""
    assert am.destination_from({**typed, "host_key": other}, base).host_key == other, \
        "confirmed in the form for the new server"
    assert am.destination_from({"folder": "x", "credentials": {"password": "p"},
                                "host_key": key}, base).host_key == key, "the same server"
    print("another server in the form: its host key is to be confirmed  OK")


# ---------------------------------------------------------------------------- Test connection
def test_dead_mount_blocks_nobody():
    if not need("cryptography", what="the backup passphrase"):
        return
    real_check, real_n = FolderDestination._check_sync, crypto.LOG2_N
    real_wait = getattr(am, "TEST_S", None)
    crypto.LOG2_N, am.TEST_S = 10, 3.0
    hang, hung = threading.Event(), threading.Event()

    def check(self):
        if self.dest.folder.endswith("dead"):
            hung.set()
            hang.wait(60)
        return real_check(self)

    FolderDestination._check_sync = check
    try:
        with running(config()) as a:
            arch = a.state.archive
            dead = _add(a, name="dead", folder=os.path.join(a.tmp, "dead"))
            good = _add(a, name="good")

            async def go():
                first = asyncio.ensure_future(arch.test(dead))
                await _until(hung.is_set)
                got = await asyncio.wait_for(arch.test(good), 20)
                assert got["ok"], got
                await asyncio.wait_for(arch.set_passphrase("a long enough passphrase"), 20)
                assert await asyncio.wait_for(first, 20) == {
                    "ok": False, "detail": "no answer in time"}

            try:
                _run(a, go())
            finally:
                hang.set()
    finally:
        FolderDestination._check_sync, crypto.LOG2_N = real_check, real_n
        am.TEST_S = real_wait
    print("Test connection of a dead mount: answered in time, the others go on  OK")


# ---------------------------------------------------------------------------- archive.json
def test_state_file_read_errors():
    real_open = builtins.open
    real_tries, am.STATE_TRIES_S = getattr(am, "STATE_TRIES_S", None), 0.5
    try:
        for how in ("once", "always"):
            with running(config()) as a:
                dest = _add(a, lines=[K1])
                _traffic(a, K1, 50)
                assert _asked(a, dest) is True
                _run(a, a.state.archive.close())
                arch = a.state.archive = am.ArchiveManager(a.state)
                hits = []

                def busy(path, *args, how=how, arch=arch, hits=hits, **kw):
                    if path == arch.path and (how == "always" or not hits):
                        hits.append(1)
                        raise PermissionError(errno.EACCES, "used by another process")
                    return real_open(path, *args, **kw)

                with real_open(arch.path, encoding="utf-8") as fh:
                    before = fh.read()
                builtins.open = busy
                try:
                    arch._load()
                finally:
                    builtins.open = real_open
                assert hits
                if how == "once":
                    _traffic(a, K1, 5, seed=2)
                    assert _asked(a, dest) is True
                    nos = _numbers(_out(a))
                    assert len(nos) == len(set(nos)), "records sent twice"
                else:
                    assert arch._marks == {} and _read(arch.path + ".unread") == before
                    assert any("kept as archive.json.unread" in x for x in a.lines)
    finally:
        builtins.open = real_open
        am.STATE_TRIES_S = real_tries
    print("archive.json that can't be read: tried again, else kept aside  OK")


def test_state_file_of_wrong_types():
    did = "00000000000000a1"
    good = {"no": 7, "seq": 2, "gen": 1, "seg": [1, 5], "sent": 5.0}
    for entry in ({"status": {"failures": "many"}},
                  {"status": {"failures": 2, "retry_in": "soon"}},
                  {"status": {"failures": 1, "line_errors": {K1: {"failures": [1]}}}},
                  {"status": {"last_ok": "yesterday"}},
                  {"pending": "x", "backup": [1], "since": "now"},
                  {"pending": [{"path": 1}, "x", {"path": "a.log.sha256", "data": "d"}]}):
        with App(config()) as a:
            arch = a.state.archive
            os.makedirs(arch.folder, exist_ok=True)
            with open(arch.path, "w", encoding="utf-8") as fh:
                json.dump({"destinations": {did: {**entry, "lines": {K1: good}}},
                           "backup": {"number": "x"}}, fh)
            arch._load()
            assert arch._marks[did]["lines"] == {K1: good}, (entry, "the watermark stays")
            assert arch._backup_no == {} and arch.status(did), entry
            assert [x["path"] for x in arch._marks[did].get("pending", [])] == (
                ["a.log.sha256"] if isinstance(entry.get("pending"), list) else []), entry
    for doc in ({"destinations": ["x"]}, ["x"], 5):
        with App(config()) as a:
            os.makedirs(a.state.archive.folder, exist_ok=True)
            with open(a.state.archive.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            a.state.archive._load()
            assert a.state.archive._marks == {}, doc
    # a watermark that is none: that line begins again, the other destination goes on
    with running(config()) as a:
        _traffic(a, K1, 20)
        one = _add(a, name="one", folder=os.path.join(a.tmp, "o1"), lines=[K1])
        two = _add(a, name="two", folder=os.path.join(a.tmp, "o2"), lines=[K1])
        arch = a.state.archive
        with open(arch.path, "w", encoding="utf-8") as fh:
            json.dump({"destinations": {one.id: {"lines": {K1: {"no": "x"}}}}}, fh)
        arch._load()
        _looked(a, arch, one, two)
        assert _asked(a, one) is True and _asked(a, two) is True
        assert any("the watermark" in x and K1 in x for x in a.lines)
    print("archive.json with values of a wrong type: ser2netweb starts, the rest stays  OK")


# ---------------------------------------------------------------------------- the file made
def test_file_being_made_counts_as_free():
    with App(config()) as a:
        arch = a.state.archive
        os.makedirs(arch.tmp, exist_ok=True)
        real = os.scandir

        class Entry:   # (Windows: a listing has the size a file had when last closed)
            def __init__(self, entry):
                self.entry, self.name, self.path = entry, entry.name, entry.path

            def is_file(self, follow_symlinks=True):
                return self.entry.is_file(follow_symlinks=follow_symlinks)

            def stat(self, follow_symlinks=True):
                st = self.entry.stat(follow_symlinks=follow_symlinks)
                return os.stat_result((*st[:6], 0, *st[7:]))

        @contextlib.contextmanager
        def listing(path):
            with real(path) as it:
                yield (Entry(e) for e in it)

        path = os.path.join(arch.tmp, "up.x")
        with open(path, "wb") as fh:
            fh.write(b"x" * 1_000_000)
            fh.flush()
            assert arch.held() == 1_000_000, arch.held()
            os.scandir = listing
            try:
                assert arch.held() == 1_000_000, arch.held()
            finally:
                os.scandir = real
        os.remove(path)
    print("the file being made counts as free space while it is open  OK")


def test_full_disk_at_the_last_flush():
    with App(config()) as a:
        path = os.path.join(a.tmp, "up.x")
        sink = am._Sink(path, True, 10**9, lambda: None, threading.Event())
        sink.write(b"some text " * 100)
        fh = sink.fh

        class Full:
            def write(self, _data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                fh.close()

        sink.fh = Full()
        try:
            sink.close()
        except OSError as e:
            assert e.errno == errno.ENOSPC, e
        else:
            raise AssertionError("the full disk went unsaid")
        assert fh.closed, "open: Windows can't remove it"
    print("a disk full at a file's last bytes: the file is closed  OK")


def test_damaged_block_the_last_file_ended_in():
    kept = am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN, am.FILES_PER_ROUND
    with running(config()) as a:
        arch = a.state.archive
        _traffic(a, K1, 3000)
        dest = _add(a, lines=[K1])
        am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN, am.FILES_PER_ROUND = 100 * 1024, 1024, 1
        try:
            _asked(a, dest)
        finally:
            am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN, am.FILES_PER_ROUND = kept
        mark = arch.status(dest.id)["lines"][K1]["no"]
        reader = a.state.history.reader(K1)
        info, ref = next((i, b) for i in reader.segments() for b in i.blocks
                         if b.first_no <= mark + 1 <= b.last_no)
        assert ref.first_no <= mark, "the file ended inside a block"
        with open(os.path.join(a.state.history.folder, K1, info.name), "r+b") as fh:
            fh.seek(ref.offset + 60)
            byte = fh.read(1)
            fh.seek(ref.offset + 60)
            fh.write(bytes([byte[0] ^ 0xFF]))
        hr._CACHE.drop(reader._token)
        assert _asked(a, dest) is True, arch.status(dest.id)["error"]
        st = arch.status(dest.id)
        assert st["damaged"] == ref.last_no - mark, (st["damaged"], mark, ref)
        assert st["lines"][K1]["no"] > ref.last_no
        sides = "".join(_read(_out(a), f) for f in _tree(_out(a)) if f.endswith(".sha256"))
        assert f"not archived: records {mark + 1}-{ref.last_no} " in sides, sides
    print("a damaged block the last file ended inside: its rest is passed over and said  OK")


TESTS = [test_look_reads_a_segment_once, test_dropped_before_the_build,
         test_unclean_stop_numbers,
         test_skipped_numbers_of_the_history_before,
         test_skipped_numbers_named_by_the_mark, test_round_that_outlasts_the_stop,
         test_segment_unreadable_for_a_moment,
         test_segment_file_gone, test_build_that_cant_read, test_folder_that_is_gone,
         test_read_only_folder, test_overdue_at_the_start,
         test_refused_sidecar_holds_up_nobody,
         test_refused_sidecar_gives_the_others_their_turn, test_stop_before_the_sidecar,
         test_corrected_while_the_old_one_is_tried, test_switched_off_or_deleted_while_sending,
         test_other_server_in_the_form, test_dead_mount_blocks_nobody,
         test_state_file_read_errors, test_state_file_of_wrong_types,
         test_file_being_made_counts_as_free, test_full_disk_at_the_last_flush,
         test_damaged_block_the_last_file_ended_in]


def main():
    for test in TESTS:
        test()
    print("\nPASS: the archive's rounds at awkward moments")


if __name__ == "__main__":
    main()
