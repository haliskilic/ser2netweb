"""The pieces under the console's jobs: a mapping's port as a job sees it
(ser2netweb/sequences/port.py), the public writer hold (hold.py), the job listeners
(hooks.py) and the finished jobs on disk (store.py):

  * port: a job's writes and BREAK refused once another job holds the port, when the port
    is closed or the mapping stopped; DTR / RTS set (recorded) or refused (no port, a port
    that can't); a command (no hold) refused while a hold is in place; the mapping stopping
    while the previous hold's last bytes went out; a traffic history that fails never stops
    a job; a byte's time when the port's settings are not numbers;
  * hold: one at a time, none on a stopped runner, the other writers listed;
  * hooks: a listener that raises is logged once and keeps being called, the others are
    told all the same;
  * store: a folder that can't be read, leftovers of an interrupted write, files that are
    not a job's status, a marker that is no JSON or no object, more jobs than kept at
    load, a job written again (its older files go), a transcript that is not gzip.

Run: python3 tests/serial/test_console_port_store.py
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import shutil
import sys
import tempfile
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._device import FakeDevice, running, until
from tests.serial.test_console_sequences import _Line, raw_mapping

from ser2netweb.sequences import hold, hooks, store
from ser2netweb.sequences.engine import LinkError
from ser2netweb.sequences.jobs import Who
from ser2netweb.sequences.port import Busy, Gone, RunnerLink, attach, frame_seconds, unsupported

WHO = Who("alice", "operator", "alice", "10.0.0.9")


class Stub:
    """A runner as port.attach and hold.held use it, where the real one can't be made to
    (a port whose lines can't be set, the mapping stopping while a hold's work ends)."""

    def __init__(self) -> None:
        self.status = types.SimpleNamespace(state="running")
        self.writer_hold = None
        self.history = None
        self.serial_instance = None
        self.monitors: set = set()
        self.on_deferred = None

    @property
    def stopping(self) -> bool:
        return self.status.state == "stopped"

    async def deferred_done(self) -> None:
        if self.on_deferred is not None:
            self.on_deferred()

    async def lines_idle(self, timeout: float = 0) -> bool:
        return True

    def hold_writers(self, h):
        if self.writer_hold is not None:
            return self.writer_hold
        self.writer_hold = h
        return None

    def release_writers(self, h) -> None:
        if self.writer_hold is h:
            self.writer_hold = None

    def add_monitor(self, mon) -> None:
        self.monitors.add(mon)

    def discard_monitor(self, mon) -> None:
        self.monitors.discard(mon)


async def expect(exc, aw, text=None):
    try:
        await aw
    except exc as e:
        if text is not None:
            assert text in str(e), (text, str(e))
        return e
    raise AssertionError(f"no {exc.__name__}")


# ------------------------------------------------------------------ port and hold
async def _port_on_a_runner():
    m = raw_mapping()
    device = await FakeDevice().start()
    logs: list[str] = []
    try:
        async with running(m, device, logs) as runner:
            assert unsupported(m, runner) == "" and unsupported(m, None) == \
                "the mapping is not running"
            r, w = await asyncio.open_connection("127.0.0.1",
                                                 runner._server.sockets[0].getsockname()[1])
            await until(lambda: runner.status.client_count == 1)
            assert [x["kind"] for x in hold.other_writers(runner)] == ["client"]
            assert hold.other_writers(object()) == [], "a runner that can't tell: nobody"
            # a command writes like any client: refused while a hold is in place, and its
            # link refused once a hold came after it attached
            async with attach(runner, "command “x”", exclusive=False) as cmd_port:
                async with hold.held(runner, "replay “boot.log”", job="9") as h:
                    await expect(Busy, attach(runner, "command “y”", exclusive=False)
                                 .__aenter__(), "replay “boot.log”")
                    e = await expect(LinkError, cmd_port.link.write(b"x"))
                    assert e.reason == "busy" and str(e) == \
                        "replay “boot.log” holds the serial port", e
                    await expect(Busy, hold.held(runner, "second").__aenter__(),
                                 "replay “boot.log”")
                    assert await hold.write(runner, h, b"held\n")
                await until(lambda: b"held\n" in device.heard)
                assert b"x" not in device.heard
                # DTR / RTS on the open port
                assert cmd_port.link.set_lines(rts=False) and runner.serial_instance.rts is \
                    False
                assert cmd_port.link.set_lines(dtr=False, rts=True)
                assert runner.serial_instance.dtr is False and runner.serial_instance.rts
            # the port closed: no write, no BREAK, no lines
            async with attach(runner, "sequence “z”", job="5") as att:
                device.unplug()
                await until(lambda: runner.serial_instance is None)
                e = await expect(LinkError, att.link.write(b"lost"))
                assert e.reason == "port", e
                e = await expect(LinkError, att.link.send_break())
                assert e.reason == "port" and "no serial BREAK was sent" in str(e), e
                assert not att.link.set_lines(dtr=True)
                assert not await att.link.wait_open(0.1), "not open within the time"
            w.close()
            device.present = True
            await until(lambda: runner.serial_instance is not None)
            async with attach(runner, "sequence “late”", job="6") as att:
                await runner.stop()
                e = await expect(LinkError, att.link.write(b"after"))
                assert e.reason == "mapping_stopped", e
                assert not await att.link.wait_open(5), "a stopped mapping: no wait"
            await expect(Gone, hold.held(runner, "after the stop").__aenter__())
            await expect(Gone, attach(runner, "after the stop").__aenter__())
    finally:
        await device.close()
    print("port: a command refused while another job holds the port (and its link once one "
          "came), one hold at a time; DTR / RTS set; a closed port refuses writes, BREAK and "
          "lines; a stopped mapping refuses writes and new holds  OK")


async def _port_stand_ins():
    # the mapping stops while the previous hold's last bytes go out
    for take in (lambda r: hold.held(r, "replay"), lambda r: attach(r, "sequence")):
        stub = Stub()
        stub.on_deferred = lambda s=stub: setattr(s.status, "state", "stopped")
        await expect(Gone, take(stub).__aenter__(), "the mapping stopped or restarted")
        assert stub.writer_hold is None, "no hold taken"
    # a port whose lines can't be set
    stub = Stub()

    class NoLines:
        dtr = True

        @property
        def rts(self):
            return True

        @rts.setter
        def rts(self, value):
            raise OSError("not supported by this adapter")

    stub.serial_instance = NoLines()
    link = RunnerLink(stub, "sequence", None)
    assert not link.set_lines(rts=False)
    # a traffic history that fails: the job's session is not opened, nothing stops the job
    for line in (types.SimpleNamespace(store=object(), open_session=lambda *a, **k: 1 / 0),):
        stub = Stub()
        stub.history = line
        async with attach(stub, "sequence", who=WHO, start={"job": "1"}) as att:
            assert att.session is None and att.hold is stub.writer_hold
    stub = Stub()

    class Broken(_Line):
        def event(self, what, user="", sid=0, **details):
            raise OSError("the history's disk is gone")

    stub.history = Broken()
    link = RunnerLink(stub, "sequence", None)
    link.event("break")                        # (ser2netweb's own session: no raise)
    stub.history = _Line()
    link.event("break", ms=250)
    assert stub.history.records == [("event", "break", 0, "", {"ms": 250})]
    # a byte's time from settings that are not numbers: unknown (0)
    odd = types.SimpleNamespace(baudrate="fast", bytesize=8, parity="N", stopbits=1)
    assert frame_seconds(odd, odd) == 0.0
    assert frame_seconds(types.SimpleNamespace(baudrate=9600, bytesize="eight"), None) == 0.0
    print("port: the mapping stopping while a hold's last bytes go out (no hold taken); a "
          "port whose lines can't be set; a failing traffic history never stops a job; "
          "settings that are not numbers  OK")


def test_port_and_hold():
    asyncio.run(asyncio.wait_for(_port_on_a_runner(), 60))
    asyncio.run(asyncio.wait_for(_port_stand_ins(), 30))


# ------------------------------------------------------------------ hooks
def test_hooks():
    told, warned = [], []

    class Keep(logging.Handler):
        def emit(self, record):
            warned.append(record.getMessage())

    def broken(event):
        told.append(("broken", event.kind))
        raise ValueError("listener bug")

    def fine(event):
        told.append(("fine", event.kind))

    handler = Keep()
    log = logging.getLogger("ser2net")
    log.addHandler(handler)
    try:
        hooks.add_listener(broken)
        hooks.add_listener(broken)   # (once only)
        hooks.add_listener(fine)
        for kind in ("start", "sent", "end"):
            hooks.emit(hooks.JobEvent(kind, {"id": "1"}))
        assert told == [(n, k) for k in ("start", "sent", "end") for n in ("broken", "fine")]
        assert warned == ["console job listener 'broken' failed: ValueError: listener bug"], \
            warned
        hooks.remove_listener(broken)
        hooks.add_listener(broken)
        hooks.emit(hooks.JobEvent("end", {"id": "2"}))
        assert len(warned) == 2, "logged again once it was added again"
    finally:
        hooks.remove_listener(broken)
        hooks.remove_listener(fine)
        log.removeHandler(handler)
    hooks.emit(hooks.JobEvent("start", {"id": "3"}))
    assert len(told) == 8, "removed: not told any more"
    print("hooks: a listener that raises is logged once, keeps being called, and the others "
          "are told all the same  OK")


# ------------------------------------------------------------------ the store
def status(i, **extra):
    return {"id": f"{i:016x}", "kind": "sequence", "title": f"j{i}", "mapping": "m",
            "mapping_name": "M", "state": "done", "started": 1000.0 + i, "ended": 1000.5 + i,
            "result": {"state": "done", "steps": [{"index": 0}]}, **extra}


def test_store():
    root = tempfile.mkdtemp(prefix="s2n-store-")
    try:
        # a folder that can't be read (a file in its place): noted, nothing listed
        blocked = os.path.join(root, "blocked")
        with open(blocked, "w") as fh:
            fh.write("x")
        s = store.JobStore(blocked)
        assert s.load() == [] and len(s.notes) == 1 and "can't be read" in s.notes[0], s.notes
        assert store.JobStore(os.path.join(root, "none")).load() == [], "not there yet"
        folder = os.path.join(root, "jobs")
        s = store.JobStore(folder)
        for i in range(3):
            assert s.finished(status(i), [[1000.0 + i, "sent", f"line {i}"]])
        assert s.transcript("f" * 16) is None and s.status("f" * 16) is None, "unknown"
        # written again with a later end: its older files go
        old = s._files[f"{2:016x}"][0]
        assert s.finished(status(2, ended=1009.5, title="j2 again"), [])
        assert not os.path.exists(os.path.join(folder, old + ".json")), "the older files go"
        assert s.status(f"{2:016x}")["title"] == "j2 again" and s.transcript(f"{2:016x}") == []
        # what a stop, a crash or another program left in the folder
        def put(name, data):
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(data)

        put("0000000002000-00000000000000aa.json.tmp", b"{half")
        put("0000000002000-00000000000000bb.json", b"{not json")
        put("0000000002001-00000000000000cc.json", json.dumps(status(0xdd)).encode())
        put("0000000002002-00000000000000ee.json", b"[1, 2]")
        put("running-00000000000000f1.json", b"{cut")
        put("running-00000000000000f2.json", b"[\"no object\"]")
        put("notes.txt", b"someone's notes")
        # a transcript that is not gzip
        bad_gz = s._files[f"{1:016x}"][0] + ".transcript.gz"
        put(bad_gz, b"not gzip at all")
        again = store.JobStore(folder)
        with mock.patch.object(store, "JOBS_KEEP", 3):
            loaded = again.load()
        ids = [x["id"] for x in loaded]
        assert f"{0xf2:016x}" in ids and f"{0:016x}" not in ids, ids   # (pruned: oldest)
        assert len(ids) == 3, ids
        left_out = sorted(n.split(" left out: ")[0] for n in again.notes if "left out" in n)
        assert left_out == ["console jobs: 0000000002000-00000000000000bb.json",
                            "console jobs: 0000000002001-00000000000000cc.json",
                            "console jobs: 0000000002002-00000000000000ee.json"], again.notes
        names = os.listdir(folder)
        assert not any(n.endswith(".tmp") for n in names), "an interrupted write's leftover"
        assert not any(n.startswith("running-") for n in names), names
        assert "notes.txt" in names, "what isn't a job's is left alone"
        assert not any(f"-{0:016x}." in n for n in names), "the pruned job's files go"
        cut = next(x for x in loaded if x["id"] == f"{0xf2:016x}")
        assert cut["state"] == "interrupted" and cut["result"]["reason"] == "interrupted", cut
        assert again.status(f"{0xf2:016x}")["id"] == f"{0xf2:016x}"
        assert again.transcript(f"{1:016x}") is None, "not gzip: no transcript"
        assert again.transcript(f"{2:016x}") == []
        # a gzip file cut short
        with open(os.path.join(folder, s._files[f"{2:016x}"][0] + ".transcript.gz"),
                  "wb") as fh:
            fh.write(gzip.compress(b'[1, "sent", "x"]\n' * 100)[:30])
        assert again.transcript(f"{2:016x}") is None
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("store: a folder that can't be read, leftovers of an interrupted write, files that "
          "are no job's status, markers that are no JSON or no object, more jobs than kept, "
          "a job written again, a transcript that is not gzip or cut short  OK")


def main():
    test_port_and_hold()
    test_hooks()
    test_store()
    print("\nPASS: console port, hold, hooks, store")


if __name__ == "__main__":
    main()
