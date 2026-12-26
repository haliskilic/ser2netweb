"""The console's jobs (ser2netweb/sequences/jobs.py) on real mapping runners whose serial
ports are tests/_device.py devices, without the web layer:

  * a running sequence's status (its steps so far, the transcript's tail) and text file,
    waiting for it, stopping it; a finished job read from disk; a stop asked before its
    port opened (nothing is sent), or before a bulk's turn came; a bulk whose next mapping
    stopped meanwhile; a running bulk kept, finished ones dropped past BULKS_KEEP;
  * repeating commands: hex bytes, a starter who may no longer write, a port that
    is gone (the sends are missed and counted, the repeat goes on), the mapping stopping;
  * programs (start_custom): a result, a failed step, a non-exclusive one, an invalid one,
    a bug (logged, failed), one that says it is still running, one that ignores the stop
    at shutdown (cancelled: it keeps the steps it ran);
  * a job that loses the race for the port (busy) or whose mapping stopped first (gone);
  * file transfers: refused protocols and file counts (the upload deleted), XON/XOFF or 7
    data bits from the mapping's settings while the port is closed, a transfer stopped;
  * the jobs kept when their files can't be written (MEMORY_KEEP), a transcript that was
    cut (its note on disk), a mapping gone when its job ends (logged to the server log),
    a traffic history that fails at the job's end, uploads left from a stop deleted;
  * what a device says as its port opens for a job; a transcript rendered off the event
    loop; the refusals of a run in the page's language;
  * a bulk run's targets from CSV (header, delimiters, quotation marks, size, unknown
    columns) and the rules for who may still write.

Run: python3 tests/serial/test_console_jobs.py
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._device import FakeDevice, _fast_pause
from tests.serial.test_console_sequences import _Line

from ser2netweb import i18n
from ser2netweb.config import AppConfig
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner
from ser2netweb.sequences import jobs as jobs_mod
from ser2netweb.sequences import model
from ser2netweb.sequences.engine import StepFailed, Transcript
from ser2netweb.sequences.jobs import JobRefused, Jobs, Who, parse_targets_csv
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.regexwork import POOL
from ser2netweb.sequences.xmodem import FileSource

OP = Who("op", "operator", "op", "127.0.0.1", account="op")


async def until(check, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not check():
        assert loop.time() < end, "timed out"
        await asyncio.sleep(0.02)


class Env:
    """Jobs on a stand-in AppState: `n` mappings m0.., each a started MappingRunner on its
    own FakeDevice (echoing); audit records and log lines kept. `absent`: those mappings'
    devices are unplugged at the start; `serial`: their serial settings."""

    def __init__(self, n=1, store=True, absent=(), serial=None):
        self.n, self.with_store, self.absent, self.serial = n, store, set(absent), serial or {}
        self.logs: list[str] = []
        self.audits: list[tuple] = []

    async def __aenter__(self) -> "Env":
        self.stack = contextlib.AsyncExitStack()
        self.tmp = tempfile.mkdtemp(prefix="s2n-jobs-")
        self.cfg = AppConfig.from_dict({
            "users": [{"username": "op", "password_hash": "x" * 20, "role": "operator",
                       "pwd_version": 1}],
            "mappings": [{"id": f"m{i}", "name": f"M{i}",
                          "serial": {"port": f"/dev/ttyJ{i}", **self.serial.get(i, {})},
                          "network": {"bind_ip": "127.0.0.1", "port": 0}}
                         for i in range(self.n)]})
        self.devices = {}
        for i in range(self.n):
            dev = await FakeDevice(echo=True).start()
            dev.present = i not in self.absent
            self.devices[f"m{i}"] = dev

        async def open_any(settings):   # (/dev/ttyJ<n>: mapping m<n>'s device)
            return await self.devices["m" + settings.port.rsplit("J", 1)[1]].open(settings)

        self.stack.enter_context(mock.patch.object(serial_io, "open_serial", open_any))
        self.stack.enter_context(mock.patch.object(serial_link.Backoff, "pause", _fast_pause))
        self.runners: dict[str, MappingRunner] = {}
        for m in self.cfg.mappings:
            r = MappingRunner(m, logger=self.logs.append)
            await r.start()
            self.runners[m.id] = r
        for mid, r in self.runners.items():
            if int(mid[1:]) not in self.absent:
                await until(lambda r=r, d=self.devices[mid]: r._link.is_open and d.is_open)
        self.state = types.SimpleNamespace(
            data_dir=self.tmp if self.with_store else None, config=self.cfg,
            supervisor=types.SimpleNamespace(get_runner=lambda mid: self.runners.get(mid)),
            audit=lambda ip, action, detail, user="": self.audits.append((action, detail, user)),
            log=self.logs.append)
        self.jobs = Jobs(self.state)
        await self.jobs.load()
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self.jobs.stop_all()
            for r in self.runners.values():
                await asyncio.wait_for(r.stop(), 15)
            for d in self.devices.values():
                await d.close()
            await self.stack.aclose()
        finally:
            POOL.open()   # (stop_all closed the regex workers: other checks may need them)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def heard(self, mid="m0") -> bytes:
        return bytes(self.devices[mid].heard)

    def actions(self) -> list[str]:
        return [a[0] for a in self.audits]


def seq(raw: dict) -> model.Sequence:
    return model.parse_sequence({"name": "s", **raw})


def cmd(raw: dict) -> model.Command:
    return model.parse_command({"name": "c", **raw})


# ------------------------------------------------------------------ CSV and who may write
def test_targets_csv():
    s = seq({"params": [{"name": "ip"}, {"name": "tag", "default": "x"}],
             "steps": [{"type": "send", "text": "{ip} {tag}"}]})
    ids = {"a": "m_a", "m_b": "m_b"}
    look = ids.get
    # a header alone in one column
    assert parse_targets_csv("mapping\na\n", s, look) == [("m_a", {})]
    # a BOM, tabs, a quoted value with a NUL taken out, an empty value left to its default
    got = parse_targets_csv("﻿mapping\tip\ttag\na\t\"10.0.0.1\x00\"\t\nm_b\t10.0.0.2\tz\n",
                            s, look)
    assert got == [("m_a", {"ip": "10.0.0.1"}), ("m_b", {"ip": "10.0.0.2", "tag": "z"})], got
    # quotation marks and separators in the values, as a spreadsheet writes them
    values = ['setenv bootargs "console=ttyS0,115200 quiet"', 'echo "hi"', "a;b\tc", 'x "']
    for sep in ",;\t":
        out = io.StringIO()
        csv.writer(out, delimiter=sep).writerows(
            [["mapping", "ip", "tag"]] + [["a", v, "t1"] for v in values])
        got = parse_targets_csv(out.getvalue(), s, look)
        assert got == [("m_a", {"ip": v, "tag": "t1"}) for v in values], (sep, got)
    assert parse_targets_csv('mapping, ip\na, "1, 2"\n', s, look) == [("m_a", {"ip": "1, 2"})]
    # a first line with many separators and quotation marks: refused at once (a one-line JSON
    # file picked by mistake), in time proportional to its length
    begun = time.process_time()
    for text in ("mapping" + ',"' * 100_000, '{"a": 1, "b": "c", ' * 20_000):
        try:
            parse_targets_csv(text, s, look)
            raise AssertionError("accepted")
        except SequenceError as e:
            assert e.path == "csv", e
    assert time.process_time() - begun < 5, time.process_time() - begun
    for text, why in (("", "is empty"), (",,\n , \n", "is empty"),
                      ("ip,tag\n1,2\n", "the header needs a column named “mapping”"),
                      ("mapping,ip,colour\na,1,red\n", "not a parameter of “s”: colour"),
                      ("mapping;ip\nzz;1\n", "row 2: no mapping has the id or name 'zz'"),
                      ("mapping,ip\n" + "a,1\n" * (jobs_mod.CSV_MAX_BYTES // 4),
                       "is larger than 1024 KiB")):
        try:
            parse_targets_csv(text, s, look)
            raise AssertionError(f"accepted {text[:40]!r}")
        except SequenceError as e:
            assert e.path == "csv" and why in e.message, (text[:40], e.message)
    print("bulk targets from CSV: one column, BOM, tabs, NULs, defaults; empty, no mapping "
          "column, an unknown column or mapping, too large: refused with the row  OK")


def test_may_still_write_tokens():
    cfg = types.SimpleNamespace(api_token_hash="abc", api_token_role="operator")
    js = Jobs(types.SimpleNamespace(config=cfg))
    legacy = Who("api-token", "operator", "api-token", "1.2.3.4", True)
    assert js.may_still_write(legacy)
    cfg.api_token_role = "viewer"
    assert not js.may_still_write(legacy), "the token was made read-only"
    cfg.api_token_hash, cfg.api_token_role = "", "admin"
    assert not js.may_still_write(legacy), "the token was removed"
    # someone the rules don't name (ser2netweb itself, a feature's own job) may go on
    assert js.may_still_write(Who("bootenv", "admin", "bootenv", ""))
    print("a repeat's starter: the single API token of older releases (removed, read-only); "
          "ser2netweb's own jobs go on  OK")


# ------------------------------------------------------------------ sequences and status
async def _running_sequence():
    async with Env() as env:
        js = env.jobs
        s = seq({"params": [{"name": "who", "default": "op"}],
                 "steps": [{"type": "send", "text": "hello {who}"},
                           {"type": "wait", "text": "READY", "timeout_s": 20}]})
        assert [a.preview()["shown"] for a in js.compile("m0", s, {"who": "x"})][0] == \
            "hello x ⏎cr"
        assert js.compile("gone", s, {"who": "x"})[0].lines == [b"hello x"], "utf-8"
        job = await js.start_sequence("m0", s, {}, OP, item="0123456789abcdef",
                                      level="mapping")
        await until(lambda: job.step == 1 and b"hello op\r" in env.heard())
        assert not await js.wait(job, 0.05), "still running"
        st = await js.status_of(job.id, transcript=10)
        assert st["state"] == "running" and st["params"] == {"who": "op"}, st
        assert [x["state"] for x in st["result"]["steps"]] == ["ok", "running"], st["result"]
        assert any(t["kind"] == "sent" and "hello op" in t["text"] for t in st["transcript"])
        text = await js.transcript_text(job.id)
        assert text.startswith("# ser2netweb sequence “s” on M0 (m0), job ") and \
            "# parameters: who=op" in text and ">> hello op⏎" in text, text
        writers = js.writers("m0")
        assert writers["held_by"]["id"] == job.id and writers["supported"], writers
        assert js.stop(job.id, OP)["id"] == job.id
        assert await js.wait(job, 5) and job.state == "stopped", job.result
        assert await js.wait(job, 5), "a finished job: answered at once"
        await until(lambda: job.persisted)
        # on disk now: stopping it again answers its summary, nothing else happens
        audits = len(env.audits)
        again = js.stop(job.id, OP)
        assert again["state"] == "stopped" and "steps" not in again["result"], again
        assert len(env.audits) == audits, "nothing audited for a job that ended"
        assert js.stop("0" * 16, OP) is None
        # its status file gone: no status, no transcript (not an error)
        os.remove(os.path.join(js.store.folder, js.store._files[job.id][0] + ".json"))
        assert await js.status_of(job.id) is None and await js.transcript_text(job.id) is None
        for refused in (lambda: js.writers("gone"), lambda: js.start_command("gone", cmd(
                {"text": "x"}), OP)):
            try:
                refused()
                raise AssertionError("an unknown mapping")
            except JobRefused as e:
                assert e.code == "not_found", e.code
        with mock.patch.object(jobs_mod, "JOBS_MAX", 0):
            try:
                js.start_command("m0", cmd({"text": "x"}), OP)
                raise AssertionError("over JOBS_MAX")
            except JobRefused as e:
                assert e.code == "limit" and "0 at most" in str(e), e
    print("a running sequence: its steps so far, the transcript's tail and text file, who "
          "holds the port; waited for, stopped, read back; an unknown mapping, too many "
          "jobs refused  OK")


async def _stop_before_the_port_opens():
    async with Env(absent={0}) as env:
        js = env.jobs
        job = await js.start_sequence("m0", seq({"steps": [{"type": "send", "text": "boot"}]}),
                                      {}, OP)
        await until(lambda: job.state == "running")
        js.stop(job.id, OP)
        env.devices["m0"].present = True   # (the port opens: the job is stopped already)
        assert await js.wait(job, 10), "it ended"
        assert job.result["state"] == "stopped" and job.result["detail"] == "stopped by op", \
            job.result
        assert b"boot" not in env.heard(), env.heard()
    print("a stop asked while the job waited for its port to open: nothing is sent  OK")


# ------------------------------------------------------------------ repeating commands
async def _repeats():
    async with Env() as env:
        js = env.jobs
        hexed = js.start_command("m0", cmd({"hex": "01 02 ff", "repeat_s": 0.1}), OP,
                                 repeat_count=2)
        assert await js.wait(hexed, 10) and hexed.result["detail"] == \
            "sent 2 times as asked", hexed.result
        assert hexed.progress["sent"] == 2 and hexed.progress["missed"] == 0, hexed.progress
        await until(lambda: env.heard().count(b"\x01\x02\xff") == 2)
        # a starter who may no longer write (an account that is gone): it ends at once
        ghost = Who("ghost", "operator", "ghost", "127.0.0.1", account="ghost")
        gone = js.start_command("m0", cmd({"text": "never", "repeat_s": 0.1}), ghost)
        assert await js.wait(gone, 10) and gone.result["state"] == "done", gone.result
        assert gone.result["detail"].startswith("ghost may no longer write to the device") \
            and gone.progress["sent"] == 0 and b"never" not in env.heard(), gone.result
        # the port gone (unplugged): each send missed and counted, the repeat goes on
        env.devices["m0"].unplug()
        await until(lambda: env.runners["m0"].serial_instance is None)
        lost = js.start_command("m0", cmd({"text": "lost", "repeat_s": 0.1}), OP,
                                repeat_count=3)
        assert await js.wait(lost, 10), lost.result
        assert lost.progress["sent"] == 0 and lost.progress["missed"] == 3 and \
            lost.result["state"] == "done", (lost.progress, lost.result)
        assert lost.result["detail"] == (
            "sent 0 of 3 times (3 missed: the serial port was not open or another job held "
            "it)"), lost.result
        # a send that finds the mapping stopped (its runner says so before its viewers are
        # let go) ends the repeat: failed, not a missed send
        env.devices["m0"].present = True
        await until(lambda: env.runners["m0"].serial_instance is not None)
        flip = js.start_command("m0", cmd({"text": "tock", "repeat_s": 0.1}), OP)
        await until(lambda: flip.progress.get("sent", 0) >= 1)
        env.runners["m0"].status.state = "stopped"
        try:
            assert await js.wait(flip, 10), flip.result
        finally:
            env.runners["m0"].status.state = "running"
        assert flip.result["state"] == "failed" and flip.result["reason"] == \
            "mapping_stopped" and flip.progress["missed"] == 0, (flip.result, flip.progress)
        # the mapping stops under a repeat: it fails (not a missed send)
        stopping = js.start_command("m0", cmd({"text": "tick", "repeat_s": 0.1}), OP)
        await until(lambda: stopping.progress.get("sent", 0) >= 1)
        await env.runners["m0"].stop()
        assert await js.wait(stopping, 10), stopping.result
        assert stopping.result["state"] == "failed" and stopping.result["reason"] == \
            "mapping_stopped" and stopping.result["detail"] == \
            "the mapping stopped or restarted", stopping.result
        assert "console_repeat_end" in env.actions()
    print("repeats: hex bytes; a starter who may no longer write ends it; sends to "
          "a port that is gone are missed and counted; the mapping stopping fails it  OK")


# ------------------------------------------------------------------ programs
async def _programs():
    async with Env() as env:
        js = env.jobs

        async def fine(session, job):
            await session.write(b"prog\r")
            job.step = 3
            return {"detail": "applied", "changed": 2}

        async def failing(session, job):
            await session.write(b"try\r")
            raise StepFailed("verify", "the device said no")

        async def invalid(session, job):
            raise SequenceError("params.x", "is not right")

        async def buggy(session, job):
            raise RuntimeError("boom")

        async def unfinished(session, job):
            return {"state": "running"}

        ok = js.start_custom("m0", "Apply env", fine, OP, kind="bootenv",
                             params={"env": "lab"})
        assert await js.wait(ok, 10), ok.result
        assert ok.result["state"] == "done" and ok.result["changed"] == 2 and \
            ok.result["step"] == 3 and ok.result["bytes_sent"] == 5, ok.result
        assert "bootenv_job" in env.actions() and "bootenv_job_end" in env.actions()
        bad = js.start_custom("m0", "Try", failing, OP, exclusive=False)
        assert await js.wait(bad, 10) and bad.result["reason"] == "verify", bad.result
        assert not bad.exclusive and bad.state == "failed", bad.result
        await until(lambda: bad.persisted)
        st = await js.status_of(bad.id, transcript=5)
        assert st["transcript"][-1]["kind"] == "error" and \
            st["transcript"][-1]["text"] == "the device said no", st
        for body, reason, detail in ((invalid, "invalid", "params.x: is not right"),
                                     (buggy, "failed", "RuntimeError: boom")):
            j = js.start_custom("m0", body.__name__, body, OP)
            assert await js.wait(j, 10) and j.state == "failed", j.result
            assert j.result["reason"] == reason and j.result["detail"] == detail, j.result
        assert any(f"console job {j.id} failed: RuntimeError: boom" in line
                   for line in env.logs), "a bug is logged"
        j = js.start_custom("m0", "unfinished", unfinished, OP)
        assert await js.wait(j, 10) and j.state == "failed", "never left running"
        # the mapping is gone from the server when its job ends: logged to the server log
        removed = {}

        async def slow(session, job):
            removed["m0"] = env.runners.pop("m0")
            await session.delay(0.05)
            return None

        j = js.start_custom("m0", "slow", slow, OP)
        assert await js.wait(j, 10) and j.state == "done", j.result
        env.runners.update(removed)
        assert any(f"(job {j.id}) ended: done" in line for line in env.logs)
    print("programs: a result merged, a failed step, a non-exclusive one, an invalid one, a "
          "bug (logged), one that says it still runs; a mapping gone at its end  OK")


async def _cancelled_at_shutdown():
    async with Env() as env:
        js = env.jobs

        async def stubborn(session, job):
            await asyncio.sleep(30)   # (not the session's: it doesn't notice the stop)

        s = seq({"steps": [{"type": "send", "text": "one"},
                           {"type": "wait", "text": "NEVER", "timeout_s": 30}]})
        job = await js.start_sequence("m0", s, {}, OP)
        await until(lambda: job.step == 1)
        job.task.cancel()   # (what stop_all does to a job that did not end in time)
        await until(lambda: not job.running)
        assert job.result["state"] == "stopped" and job.result["detail"] == \
            "ser2netweb stopped", job.result
        assert [x["state"] for x in job.result["steps"]][:1] == ["ok"], job.result
        other = js.start_custom("m0", "stubborn", stubborn, OP, exclusive=False)
        await until(lambda: other.state == "running")
        with mock.patch.object(jobs_mod, "STOP_WAIT_S", 0.2):
            t0 = time.monotonic()
            await js.stop_all()
        assert time.monotonic() - t0 < 5 and other.state == "stopped" and \
            other.stopped_by == "ser2netweb stopping", other.result
        assert POOL.closed, "no regex worker is started again"
        await js.load()
        assert not POOL.closed
    print("at shutdown a job that ignores the stop is cancelled after STOP_WAIT_S (stopped, "
          "its steps kept)  OK")


# ------------------------------------------------------------------ the port's races
async def _busy_and_gone():
    async with Env() as env:
        js = env.jobs
        runner = env.runners["m0"]

        async def hold(session, job):
            await session.delay(0.3)

        first = js.start_custom("m0", "first", hold, OP)
        second = js.start_custom("m0", "second", hold, OP)   # (both passed the busy check)
        assert await js.wait(first, 10) and await js.wait(second, 10)
        assert first.state == "done" and second.result["reason"] == "busy" and \
            second.result["detail"].startswith("program “first”"), second.result
        late = js.start_custom("m0", "late", hold, OP)
        runner.status.state = "stopped"   # (the mapping stopped before the job got the port)
        try:
            assert await js.wait(late, 10)
        finally:
            runner.status.state = "running"
        assert late.result["reason"] == "mapping_stopped" and \
            late.result["detail"] == "the mapping stopped or restarted", late.result
    print("a job that lost the race for the port fails busy (the holder named); one whose "
          "mapping stopped first fails mapping_stopped  OK")


async def _bulk_turns():
    async with Env(n=3) as env:
        js = env.jobs
        s = seq({"steps": [{"type": "send", "text": "go"},
                           {"type": "wait", "text": "GO", "timeout_s": 20}]})
        with mock.patch.object(jobs_mod, "BULK_CONCURRENCY", 1), \
                mock.patch.object(jobs_mod, "BULKS_KEEP", 1):
            bulk = await js.start_bulk(s, [("m0", {}), ("m1", {}), ("m2", {})], OP)
            first, second, third = bulk.jobs
            await until(lambda: first.step == 1)
            assert second.state == third.state == "queued", "waiting for their turn"
            js.stop(second.id, OP)                       # (before its turn came)
            await env.runners["m2"].stop()               # (its mapping stopped meanwhile)
            # a bulk that finished at once (its mapping is not running) is not kept past
            # BULKS_KEEP; the running one is
            done = await js.start_bulk(s, [("m2", {})], OP)
            assert js.get_bulk(bulk.id) is bulk and js.get_bulk(done.id) is None
            env.devices["m0"].say(b"GO\r\n")             # (the first ends: the next turns)
            for j in (first, second, third):
                assert await js.wait(j, 10), j.result
            assert first.result["state"] == "done", first.result
            assert second.result == {"state": "stopped", "reason": "stopped", "detail":
                                     "stopped by op before it began", "step": None,
                                     "bytes_sent": 0}, second.result
            assert third.result["reason"] == "mapping_stopped" and \
                third.result["detail"] == "the mapping is not running", third.result
            assert env.heard("m1") == b"" and env.heard("m2") == b"", "nothing sent to them"
            assert bulk.status()["state"] == "done"
            # stopping a bulk stops its jobs that still run
            again = await js.start_bulk(s, [("m0", {})], OP)
            await until(lambda: again.jobs[0].step == 1)
            assert js.stop_bulk(again.id, OP) is again and js.stop_bulk("nope", OP) is None
            assert await js.wait(again.jobs[0], 10)
            assert again.status()["jobs"][0]["state"] == "stopped", again.status()
    print("a bulk's turns: a job stopped before its turn, one whose mapping stopped "
          "meanwhile; a running bulk is kept, a finished one goes past BULKS_KEEP; a bulk "
          "stopped  OK")


# ------------------------------------------------------------------ transfers
async def _transfers():
    async with Env(n=2, absent={1}, serial={1: {"flowcontrol": "xonxoff"}}) as env:
        js = env.jobs
        path = os.path.join(env.tmp, "fw.bin")
        with open(path, "wb") as fh:
            fh.write(os.urandom(2000))
        cleaned = []
        for protocol, files, why in (
                ("zmodem", [FileSource(path)], "protocol must be one of xmodem"),
                ("xmodem", [FileSource(path), FileSource(path)], "XMODEM sends one file"),
                ("ymodem", [], "XMODEM sends one file, YMODEM one or more")):
            try:
                js.start_transfer("m0", protocol, files, OP,
                                  cleanup=lambda: cleaned.append(protocol))
                raise AssertionError(f"{protocol} accepted")
            except JobRefused as e:
                assert e.code == "invalid" and why in str(e), (protocol, e)
        assert cleaned == ["zmodem", "xmodem", "ymodem"], "the upload is deleted each time"
        # the port of m1 is closed: its XON/XOFF comes from the mapping's settings
        try:
            js.transfer_problem("m1")
            raise AssertionError("XON/XOFF accepted")
        except JobRefused as e:
            assert e.code == "unsupported" and e.why == "line", e
        env.cfg.get_mapping("m1").serial.flowcontrol = "none"
        env.cfg.get_mapping("m1").serial.bytesize = 7
        try:
            js.transfer_problem("m1")
            raise AssertionError("7 data bits accepted")
        except JobRefused as e:
            assert e.why == "line", e
        env.cfg.get_mapping("m1").serial.bytesize = 8
        js.transfer_problem("m1")
        # a transfer stopped while it waits for the receiver
        job = js.start_transfer("m0", "xmodem", [FileSource(path, "fw.bin")], OP,
                                cleanup=lambda: cleaned.append("sent"))
        await until(lambda: job.state == "running")
        js.stop(job.id, OP)
        assert await js.wait(job, 10), job.result
        assert job.result["state"] == "stopped" and job.result["reason"] == "stopped", \
            job.result
        assert job.progress["protocol"] == "xmodem" and job.progress["total"] == 2000
        assert cleaned[-1] == "sent"
    print("transfers: an unknown protocol or a wrong number of files refused (the upload "
          "deleted); XON/XOFF or 7 data bits from the mapping while its port is closed; a "
          "transfer stopped  OK")


async def _speaks_as_it_opens():
    """A device that says something as its port opens for the job: the first wait sees it, an
    error pattern in it fails the job, and the transcript has it."""
    async with Env() as env:
        js = env.jobs
        real = js.store.started

        def started(status):           # (the port is the job's: before its session is made)
            loop.call_soon_threadsafe(env.devices["m0"].say, b"READY v1\r\n")
            end = time.monotonic() + 10
            while not any("READY v1" in e[2] for e in js.get(status["id"]).transcript.entries):
                if time.monotonic() > end:
                    break
                time.sleep(0.005)
            real(status)

        loop = asyncio.get_running_loop()
        with mock.patch.object(js.store, "started", started):
            job = await js.start_sequence("m0", seq({"steps": [
                {"type": "wait", "text": "READY", "timeout_s": 0.5}]}), {}, OP)
            assert await js.wait(job, 20) and job.result["state"] == "done", job.result
            assert "READY v1" in await js.transcript_text(job.id)
            bad = await js.start_sequence("m0", seq({
                "errors": [{"text": "READY"}],
                "steps": [{"type": "delay", "seconds": 0.5}]}), {}, OP)
            assert await js.wait(bad, 20) and bad.result["reason"] == "error_pattern", \
                bad.result
    print("what a device says as its port opens for a job: seen by the first wait and the "
          "error patterns, in the transcript  OK")


async def _transcript_off_the_loop():
    """A transcript's text file is made in a worker thread (running and kept jobs)."""
    async with Env() as env:
        js = env.jobs
        here, threads = threading.get_ident(), []
        real = Transcript.render

        def render(self, header=""):
            threads.append(threading.get_ident())
            return real(self, header)

        async def body(session, job):
            await session.wait("never", 20)

        with mock.patch.object(Transcript, "render", render):
            job = js.start_custom("m0", "t", body, OP)
            await until(lambda: job.session is not None)
            assert "“t”" in await js.transcript_text(job.id)
            js.stop(job.id, OP)
            await until(lambda: job.persisted)
            assert "“t”" in await js.transcript_text(job.id)
        assert len(threads) == 2 and here not in threads, "rendered on the event loop"
    print("a transcript's text file is made off the event loop  OK")


async def _refusals_in_the_page_language():
    """A Turkish page gets the refusals of a run in Turkish; REST requests run in English."""
    async with Env() as env:
        js = env.jobs
        s = seq({"steps": [{"type": "delay", "seconds": 0}]})
        texts = {}
        for lang in ("en", "tr"):
            token = i18n.set_language(lang)
            try:
                got = []
                for targets in ([("gone", {}), ("m0", {}), ("m0", {})], [],
                                [("m0", {})] * (jobs_mod.BULK_TARGETS_MAX + 1)):
                    try:
                        await js.start_bulk(s, targets, OP)
                        raise AssertionError("accepted")
                    except JobRefused as e:
                        got += [str(e)] + [r["error"] for r in e.rows]
                for kw in ({"repeat_for_s": 0}, {"repeat_count": 0}):
                    try:
                        js.start_command("m0", cmd({"text": "x", "repeat_s": 1}), OP, **kw)
                        raise AssertionError("accepted")
                    except JobRefused as e:
                        got.append(str(e))
                texts[lang] = got
            finally:
                i18n.reset(token)
        assert texts["en"][:3] == ["some mappings or values are not right",
                                   "no mapping has the id 'gone'",
                                   "this mapping is listed twice"], texts["en"]
        same = [a for a, b in zip(texts["en"], texts["tr"], strict=True) if a == b]
        assert not same, f"not translated: {same}"
    print("a refused run's texts in the page's language  OK")


# ------------------------------------------------------------------ memory and disk
async def _kept_in_memory():
    async with Env(store=False) as env:
        js = env.jobs

        async def quick(session, job):
            await session.write(b"q\r")

        assert js.store is None
        j = js.start_custom("m0", "q", quick, OP)
        assert await js.wait(j, 10) and not j.persisted
        assert (await js.status_of(j.id))["state"] == "done"
        assert js.stop(j.id, OP)["state"] == "done", "a finished job is left as it is"
        assert await js.status_of("0" * 16) is None and await js.transcript_text("0" * 16) \
            is None
        assert [x["id"] for x in js.listing("m0")] == [j.id]
    async with Env() as env:
        js = env.jobs
        with open(js.store.folder, "w") as fh:   # (a file where the folder goes)
            fh.write("x")

        async def chatty(session, job):
            job.transcript.limit = 40
            for i in range(5):
                job.transcript.add("note", f"line {i} " + "x" * 10)
            await session.write(b"c\r")

        with mock.patch.object(jobs_mod, "MEMORY_KEEP", 1):
            a = js.start_custom("m0", "a", chatty, OP)
            assert await js.wait(a, 10) and not a.persisted
            b = js.start_custom("m0", "b", chatty, OP)
            assert await js.wait(b, 10)
            assert js.get(a.id) is None and js.get(b.id) is b, "the oldest went"
        os.remove(js.store.folder)
        c = js.start_custom("m0", "c", chatty, OP)
        assert await js.wait(c, 10) and c.persisted, "written once the folder can be made"
        entries = js.store.transcript(c.id)
        assert entries[0][1] == "note" and entries[0][2].startswith("[... ") and \
            "characters of the beginning left out]" in entries[0][2], entries[:2]
        # uploads a stop left behind are deleted at the next start
        os.makedirs(js.transfers_dir(), exist_ok=True)
        for n in ("a-fw.bin", "b-fw.bin"):
            with open(os.path.join(js.transfers_dir(), n), "wb") as fh:
                fh.write(b"x")
        js.prune_transfers()
        assert os.listdir(js.transfers_dir()) == []
    print("jobs whose files can't be written stay in memory (the last MEMORY_KEEP); a cut "
          "transcript's note on disk; leftover uploads deleted at start  OK")


async def _history_that_fails():
    async with Env() as env:
        js = env.jobs

        class Failing(_Line):
            def event(self, what, user="", sid=0, **details):
                if what == "job-end":
                    raise OSError("the history's disk is gone")
                super().event(what, user, sid, **details)

        line = Failing()
        env.runners["m0"].history = line

        async def quick(session, job):
            await session.write(b"h\r")

        j = js.start_custom("m0", "h", quick, OP)
        assert await js.wait(j, 10) and j.state == "done" and j.history is None, j.result
        whats = [r[1] for r in line.records if r[0] == "event"]
        assert "job-start" in whats and "hold-start" in whats and "job-end" not in whats, whats
    print("a traffic history that fails at a job's end doesn't keep the job from ending  OK")


async def _nothing_typed_for_viewers():
    """What viewers read of a job (the job-end event of the line's history, the mapping's
    log) quotes nothing that was typed or answered; the job's own result does."""
    async with Env() as env:
        js, line = env.jobs, _Line()
        env.runners["m0"].history = line

        async def login(session, job):
            raise StepFailed("echo", "the device echoed '' instead of 'hunter2'")

        async def reads(session, job):
            return {"detail": "bootcmd=hunter2", "bootenv": {
                "op": "pull", "vars": {"a": "hunter2"}, "snapshot": "s1"}}

        j = js.start_custom("m0", "login", login, OP)
        assert await js.wait(j, 10)
        k = js.start_custom("m0", "read", reads, OP)
        assert await js.wait(k, 10)
        ends = [r for r in line.records if r[0] == "event" and r[1] == "job-end"]
        assert len(ends) == 2 and "hunter2" not in repr(ends), ends
        assert "echo: see the job's result" in repr(ends[0]), ends
        assert not any("hunter2" in x for x in env.logs), env.logs
        assert "hunter2" in (await js.status_of(j.id))["result"]["detail"]
        # the list the pages poll has no environment, the job's own status does
        listed = {s["id"]: s for s in js.listing()}[k.id]["result"]["bootenv"]
        assert listed == {"op": "pull", "snapshot": "s1"}, listed
        assert (await js.status_of(k.id))["result"]["bootenv"]["vars"] == {"a": "hunter2"}
        # a stop right after the job's files were written, before its marker went: no
        # interrupted copy of it at the next start
        js.store.started({"id": k.id, "kind": "program", "state": "running"})
        again = Jobs(env.state)
        await again.load()
        assert [s["state"] for s in again.listing() if s["id"] == k.id] == ["done"]
        assert len(os.listdir(js.store.folder)) == 4, os.listdir(js.store.folder)
    print("viewers read why a job ended, never what it typed or read; job lists without "
          "the environments; a finished job is not interrupted  OK")


async def _console_still_open():
    async with Env() as env:
        js = env.jobs
        web = Who("op", "operator", "op", "127.0.0.1", account="op")
        rep = js.start_command("m0", cmd({"text": "beat", "repeat_s": 0.1}), web)
        await until(lambda: rep.progress.get("sent", 0) >= 1)
        with mock.patch.object(jobs_mod, "CONSOLE_GRACE_S", 0.05):
            js.console_closed("op", "m0", lambda: True)   # (switched to the hex view)
            sent = rep.progress["sent"]
            await until(lambda: rep.progress["sent"] >= sent + 3)
        assert rep.running, "a console of the mapping is open again: the repeat goes on"
        js.stop(rep.id, web)
        assert await js.wait(rep, 10)
    print("a repeat goes on when its user opened another view of the mapping in time  OK")


def test_jobs():
    async def run():
        await _running_sequence()
        await _stop_before_the_port_opens()
        await _repeats()
        await _programs()
        await _cancelled_at_shutdown()
        await _busy_and_gone()
        await _bulk_turns()
        await _transfers()
        await _speaks_as_it_opens()
        await _transcript_off_the_loop()
        await _refusals_in_the_page_language()
        await _kept_in_memory()
        await _history_that_fails()
        await _nothing_typed_for_viewers()
        await _console_still_open()
    asyncio.run(asyncio.wait_for(run(), 150))


def main():
    test_targets_csv()
    test_may_still_write_tokens()
    test_jobs()
    print("\nPASS: console jobs")


if __name__ == "__main__":
    main()
