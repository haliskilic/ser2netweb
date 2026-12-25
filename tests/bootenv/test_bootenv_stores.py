"""The bootloader environment's files (ser2netweb/bootenv/snapshots.py, resetq.py's
PowerOnStore) and the reset queue's details, in a temporary folder:

  * snapshots: a mapping id that is no folder name, the last KEEP_PER_MAPPING kept, a file
    that can't be read or holds no object (left out, never an error), the latest of a
    kind, deletes, dirty marks (another board's slot; a mark that can't be read is still
    a mark), a gone mapping's folder pruned with its marks;
  * the power-on store: no file at all (memory only), a file that is no object of records
    moved aside (another name when one is taken), a reload when nothing was wrong, the
    records under review kept by a reload, writes refused while the file can't be read,
    salvage of a file that is JSON but holds junk records, coerce's repairs;
  * the queue: a target whose port is no number, the place in the queue reported as 0
    once a request goes beside another (in_flight 2), the started() callback.

Run: python3 tests/bootenv/test_bootenv_stores.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.bootenv import resetq, snapshots
from ser2netweb.bootenv.snapshots import Snapshots, identity_of


def raises(fn, *args, exc=Exception, contains=""):
    try:
        fn(*args)
    except exc as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{fn.__name__}{args!r} did not raise")


def write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def test_snapshots():
    folder = tempfile.mkdtemp(prefix="s2n-snaps-")
    try:
        store = Snapshots(folder)
        raises(store.save, "../etc", "x", "pull", {}, exc=ValueError,
               contains="not a mapping id")
        assert store.listing("../etc") == [] and store.latest("a b") is None
        assert not os.listdir(folder)
        with mock.patch.object(snapshots, "KEEP_PER_MAPPING", 3):
            made = []
            for i in range(5):
                made.append(store.save("m1", "one", "pull", {"n": str(i)}, by="op",
                                       version="U-Boot 2023.01", size=(10, 100),
                                       multiline={"b", "a"}, notes=[f"n{j}" for j in
                                                                    range(30)]))
                time.sleep(0.002)   # (ordered by their time in ms)
        ids = [s["id"] for s in store.listing("m1")]
        assert ids == [s["id"] for s in reversed(made[2:])], ids   # (the oldest went)
        snap = store.get(made[-1]["id"])
        assert snap["multiline"] == ["a", "b"] and len(snap["notes"]) == 20, snap
        assert snap["identity"] == {"version": "U-Boot 2023.01"} and snap["size"] == [10, 100]
        assert store.get(made[0]["id"]) is None
        # ids that are no ids; files that can't be read or hold no object
        for sid in ("", "ZZZZZZZZZZZZ", "../x", made[-1]["id"] + "0"):
            assert store.get(sid) is None, sid
        bad = os.path.join(folder, "m1", f"{int(time.time() * 1000) + 5}-0123456789ab.json")
        write(bad, "{not json")
        listed = os.path.join(folder, "m1", f"{int(time.time() * 1000) + 6}-0123456789ac.json")
        write(listed, "[1, 2]")
        assert store.get("0123456789ab") is None and store.get("0123456789ac") is None
        assert [s["id"] for s in store.listing("m1")] == ids   # (both left out)
        assert store.latest("m1")["id"] == made[-1]["id"]     # (skips them too)
        assert store.latest("m1", kinds=("backup",)) is None
        b = store.save("m1", "one", "backup", {"x": "1", "serial#": "S1", "ethaddr": ""})
        assert store.latest("m1", kinds=("backup",))["id"] == b["id"]
        assert b["identity"] == {"serial#": "S1"}
        assert identity_of({"board": "b", "serial#": "", "x": "1"}, "v") == {"board": "b",
                                                                             "version": "v"}
        # deletes; one that can't be removed (or read: here a folder by that name)
        assert store.delete(b["id"]) is True and store.get(b["id"]) is None
        stuck = os.path.join(folder, "m1", f"{int(time.time() * 1000) + 9}-00000000beef.json")
        os.makedirs(stuck)
        assert store.get("00000000beef") is None and store.delete("00000000beef") is False
        os.rmdir(stuck)
        assert store.delete(b["id"]) is False and store.delete("nope") is False
        # dirty marks: the mapping's own and another board's slot; one that can't be read
        raises(store.mark, "m1", {}, "not-a-slot", exc=ValueError, contains="not a mark slot")
        store.mark("m1", {"state": "left", "identity": {"serial#": "S1"}})
        store.mark("m1", {"state": "left", "identity": {"serial#": "S0"}}, "aaaaaaaaaaaa")
        _mkdir_file(folder, "m2", "dirty.json", "[1]")
        _mkdir_file(folder, "m3", "dirty-bbbbbbbbbbbb.json", "{cut")
        marks = store.marks()
        assert set(marks) == {"m1", "m1@aaaaaaaaaaaa", "m2", "m3@bbbbbbbbbbbb"}, marks
        assert marks["m1"]["mapping"] == "m1" and marks["m1"]["state"] == "left"
        assert marks["m2"]["state"] == "unreadable", marks["m2"]
        assert "the mark could not be read (ValueError)" in marks["m2"]["detail"]
        assert marks["m3@bbbbbbbbbbbb"]["mapping"] == "m3", marks
        assert "JSONDecodeError" in marks["m3@bbbbbbbbbbbb"]["detail"], marks
        store.unmark("m1", "aaaaaaaaaaaa")
        store.unmark("m1", "aaaaaaaaaaaa")   # (gone already: no error)
        assert "m1@aaaaaaaaaaaa" not in store.marks()
        # prune: the folders of mappings that are gone, their marks and snapshots too
        store.save("m2", "two", "pull", {"a": "1"})
        os.makedirs(os.path.join(folder, "not a mapping"))
        write(os.path.join(folder, "stray.json"), "{}")
        assert store.prune({"m1"}) == 2
        assert sorted(os.listdir(folder)) == ["m1", "not a mapping", "stray.json"]
        assert set(store.marks()) == {"m1"} and store.listing("m2") == []
        assert store.prune({"m1"}) == 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("snapshots: ids, the last ones kept, files that can't be read, latest, deletes, "
          "marks (slots, unreadable), prune  OK")


def _mkdir_file(folder, mid, name, text=None):
    os.makedirs(os.path.join(folder, mid), exist_ok=True)
    path = os.path.join(folder, mid, name)
    if text is not None:
        write(path, text)
    return path


def on_record(mid, url="http://pdu:80/on", **kw):
    on = resetq.HookRequest(step="on", url=url, method="POST", body="")
    r = resetq.record_of(mapping=mid, mapping_name=mid, profile="p", values={"o": "1"},
                         on=on, outlet="o1", job="j", by="x")
    r.update(kw)
    return r


def test_power_store():
    folder = tempfile.mkdtemp(prefix="s2n-power-store-")
    try:
        # no file at all: memory only
        mem = resetq.PowerOnStore(None)
        assert mem.load() == {} and mem.bad_files() == [] and mem.reload() is False
        mem.arm("m1", on_record("m1"))
        assert mem.get("m1")["mapping"] == "m1" and mem.disarm("m1") is True
        mem.lock_folder()   # (no folder: nothing to do)

        path = os.path.join(folder, "bootenv", "power-on.json")
        store = resetq.PowerOnStore(path)
        assert store.load() == {} and store.reload() is False   # (nothing was wrong)
        store.arm("m1", on_record("m1"))
        if os.name == "posix":   # (owner-only: the pinned requests hold secret headers)
            assert os.stat(path).st_mode & 0o777 == 0o600
            assert os.stat(os.path.dirname(path)).st_mode & 0o077 == 0
        # disarm: only the record with this token and generation
        assert store.disarm("m1", token="other") is False and store.get("m1")
        assert store.disarm("m1", gen=2) is False and store.get("m1")
        # a write that fails (here: its temporary file's name is taken by a folder):
        # nothing changed, also in memory; disarm says False, or raises when strict
        store.arm("m2", on_record("m2"))
        os.makedirs(path + ".tmp")
        assert store.disarm("m1") is False and store.get("m1") is not None
        raises(store.disarm, "m1", "", None, True, exc=OSError)
        os.rmdir(path + ".tmp")
        assert store.disarm("m2") is True and set(store.items()) == {"m1"}
        assert store.disarm("m1", token=store.get("m1")["token"], gen=1) is True
        assert not os.path.exists(path)   # (no record left: no file)
        # a file that is JSON but no object of records: moved aside (another name when
        # the first is taken), the alarm on
        write(path, json.dumps({"m1": [1]}))
        with mock.patch.object(resetq.time, "strftime", return_value="20261218-000000"):
            write(path + ".bad-20261218-000000.acknowledged", "")
            store.load()
        aside = path + ".bad-20261218-000000-2"
        assert os.path.exists(aside) and not os.path.exists(path), os.listdir(folder)
        assert "not an object of records" in store.unreadable, store.unreadable
        assert store.bad_files() == [aside]
        # a file that can't be read at all: never written over, read again later
        os.makedirs(path)
        store.load()
        assert store.transient and "could not be read" in store.unreadable
        raises(store.update, "m1", lambda old: on_record("m1"), exc=OSError,
               contains="nothing is written over it")
        acked = store.acknowledge()   # (the bad file; the alarm stays: still unreadable)
        assert acked == [os.path.basename(aside)] and store.unreadable, store.unreadable
        os.rmdir(path)
        # a record under review (read from a bad file) is kept by the reload
        with store._mem:
            store._items = {"m9": {**on_record("m9"), "state": "review"}}
        assert store.reload() is True and not store.transient and store.unreadable == ""
        assert store.get("m9")["state"] == "review"
        # salvage: a file that can't be opened; a JSON object whose records are junk
        assert resetq.salvage(os.path.join(folder, "missing")) == {}
        junk = os.path.join(folder, "junk.json")
        write(junk, json.dumps({"m1": on_record("m1"), "m2": {"request": {"url": "ftp://x"}},
                                "m3": "x"}))
        assert list(resetq.salvage(junk)) == ["m1"]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    # coerce: what a hand edit or a damaged file may hold
    r = resetq.coerce({**on_record("m1"), "request": {"url": "https://pdu/on",
                                                      "method": "DELETE"},
                       "tries": True, "gen": "0", "state": "odd", "values": ["x"],
                       "since": True, "next_try": 5, "current": "x", "token": None})
    assert r["request"] == {"step": "on", "url": "https://pdu/on", "method": "POST",
                            "body": "", "header": ""}, r
    assert (r["tries"], r["gen"], r["state"], r["values"]) == (0, 1, "pending", {}), r
    assert (r["since"], r["next_try"], r["current"], r["token"]) == (None, 5.0, None, ""), r
    assert r["target"] == "http://pdu:80", r["target"]   # (from the URL kept: on_record's)
    for bad in ("x", {"request": "x"}, {"request": {"url": 5}},
                {"request": {"url": "file:///etc"}}):
        assert resetq.coerce(bad) is None, bad
    assert resetq._int(True, 7) == 7 and resetq._int("12") == 12 and resetq._int(-3) == 0
    assert resetq._int("x", 2) == 2
    print("power-on store: memory only, owner-only file, disarm by token and generation, "
          "a bad file moved aside, an unreadable one never written, reload, salvage, "
          "coerce  OK")


def test_queue_details():
    assert resetq.target_of("http://PDU:99999/x") == "http://pdu:80"   # (no such port)
    assert resetq.target_of("https://[::1]/x") == "https://[::1]:443"
    assert resetq.target_of("//host/x") == "http://host:80"
    gate = threading.Event()
    calls = []

    def sender(req, timeout):
        calls.append(req.url)
        gate.wait(5)
        return 204

    conf = {"in_flight": 2, "gap_s": 0, "wait_max_s": 300}
    audits = []
    q = resetq.ResetQueue(lambda: conf, lambda req, out, ctx: audits.append((req.url, out)),
                          sender=sender)

    def req(n):
        return resetq.HookRequest(step="single", url=f"http://pdu/{n}", method="POST",
                                  body="")

    async def main():
        seen: list = []
        started: list = []
        first = asyncio.ensure_future(q.run(req(1)))
        await asyncio.sleep(0.05)
        assert q.waiting() == {"http://pdu:80": {"running": 1, "waiting": 0}}
        # beside the first one (in_flight 2): its place is 1 (one sent), then 0 as it goes
        second = asyncio.ensure_future(q.run(req(2), position=seen.append,
                                             started=lambda: started.append(True)))
        end = time.monotonic() + 5
        while len(calls) < 2:
            assert time.monotonic() < end
            await asyncio.sleep(0.01)
        assert seen == [1, 0] and started == [True], (seen, started)
        gate.set()
        assert await first == 204 and await second == 204
        assert q.waiting() == {}
    asyncio.run(main())
    assert sorted(audits) == [("http://pdu/1", "HTTP 204"), ("http://pdu/2", "HTTP 204")]
    print("queue: a port that is no number, the place reported beside a running request, "
          "started()  OK")


def main():
    test_snapshots()
    test_power_store()
    test_queue_details()
    print("\nPASS: the bootloader environment's files and reset queue")


if __name__ == "__main__":
    main()
