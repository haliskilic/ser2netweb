"""The archive's rounds and its watcher (ser2netweb/history/archive/manager.py) where
something happens at the wrong moment or lasts too long: each test on its own, with folder
destinations in this process (tests/_asgi.py).

Checked:
  * the watcher keeps a few numbers of each segment, not the lines' block indexes: a second
    look opens no closed segment, however many lines there are, and plans the same files.

Run: python3 tests/history/test_history_archive_rounds.py
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App

from ser2netweb.history import reader as hr
from ser2netweb.history.archive import manager as am

MIDS = [f"a000000000{n:02d}" for n in range(1, 11)]
KEYS = [f"m-{m}" for m in MIDS]
K1, K2 = KEYS[:2]


def config(lines=2, mb=1, **more):
    """`lines` mappings (L1, L2, ...) whose histories keep `mb` MB each."""
    return {"instance_id": "4157000000000007", "admin_ui": {"node_name": "node-r"},
            "mappings": [{"id": m, "name": f"L{n + 1}", "enabled": False,
                          "serial": {"port": f"/dev/ttyS-r{n}"},
                          "network": {"port": 47300 + n}}   # fixed ports: never started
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


TESTS = [test_look_reads_a_segment_once]


def main():
    for test in TESTS:
        test()
    print("\nPASS: the archive's rounds at awkward moments")


if __name__ == "__main__":
    main()
