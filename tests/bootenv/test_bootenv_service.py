"""The bootloader environment's service (ser2netweb/bootenv/service.py) without a running
mapping: its bookkeeping on an in-process state (tests/_asgi.py), and a job's work (_Run)
on the U-Boot simulator wired straight to an engine Session (as test_bootenv_console.py).

  * start-up: the snapshots of a mapping that is gone deleted (said), the dirty marks
    read back and said per state;
  * marks: one that must be on disk before a write and can't be (the job refused before
    anything is written), one that is kept in memory when it can't; nothing to clear;
  * what an apply writes: a profile that can't run, no default environment; refusals of
    jobs (no mapping, a bulk of nothing or of too many), the bulks kept, a snapshot that
    can't be written (said in the job's transcript);
  * the refusals a page shows, in its language;
  * a profile's regular expressions checked before it is saved (a custom read regex, the
    parameters' patterns, the regex worker unavailable);
  * a job's work on the simulator: a printenv without -a, the port's settings from the
    mapping, a write the board doesn't keep (rolled back), a saveenv that says OK and
    stores nothing (found by the check after a reset), a saveenv that lost its
    redundancy (a warning).

Run: python3 tests/bootenv/test_bootenv_service.py
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import board, boards
from tests._server import free_port
from tests.bootenv.test_bootenv_console import Board, SimLink

from ser2netweb import i18n
from ser2netweb.bootenv import envtext, service
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv.board import merged
from ser2netweb.bootenv.service import KIND, Source, Target, _Run, probe_profile
from ser2netweb.sequences.engine import Inbox, Options, Session, StepFailed, Transcript
from ser2netweb.sequences.jobs import Job, JobRefused, Who
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.regexwork import RegexUnavailable

A, B = "map_a", "map_b"
WHO = Who("admin", "admin", "admin", "127.0.0.1")


def config(bootenv=None, serial=None):
    maps = [{"id": mid, "name": mid[4:], "serial": {"port": f"/dev/{mid}", **(serial or {})},
             "network": {"bind_ip": "127.0.0.1", "port": free_port()}} for mid in (A, B)]
    out = {"mappings": maps}
    if bootenv is not None:
        out["bootenv"] = bootenv
    return out


def raises(fn, exc, contains=""):
    try:
        fn()
    except exc as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{exc.__name__} was not raised")


async def araises(aw, exc, contains=""):
    try:
        await aw
    except exc as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{exc.__name__} was not raised")


def test_bookkeeping():
    bootenv = {"profiles": {"broken": {"vars": {"a b": "1"}}, "ok": {"vars": {"x": "1"}}},
               "boards": boards([A, B])}
    with App(config(bootenv)) as a:
        env = a.state.bootenv
        loop = a.loop
        # start-up: a gone mapping's snapshots, the marks of each kind said
        env.snapshots.save("map_gone", "gone", "pull", {"a": "1"})
        for mid, state in ((A, "writing"), (B, "default_env")):
            env.snapshots.mark(mid, {"state": state, "identity": {"serial#": "S" + mid[-1]},
                                     "detail": "x", "job": "j", "by": "x", "since": 1})
        with open(os.path.join(env.snapshots.folder, B, "dirty-aaaaaaaaaaaa.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{cut")
        loop.run_until_complete(env.load())
        assert not os.path.isdir(os.path.join(env.snapshots.folder, "map_gone"))
        assert any("the snapshots of 1 mapping(s) that no longer exist were deleted" in line
                   for line in a.lines), a.lines
        said = [line for line in a.lines if "is marked dirty" in line]
        assert any("map_a (serial# Sa) is marked dirty (a job was writing its RAM "
                   "environment when ser2netweb stopped)" in line for line in said), said
        assert any("(U-Boot started with its default environment)" in line for line in said)
        assert any("map_b is marked dirty (its mark could not be read)" in line
                   for line in said), said
        assert set(env._dirty) == {A, B, f"{B}@aaaaaaaaaaaa"}

        job = Job(a.state.sequences, KIND, A, "a", "t", WHO)
        # a mark that must be on disk before a write and can't be: refused, nothing kept
        # on disk (its temporary file's name is taken by a folder here)
        os.makedirs(os.path.join(env.snapshots.folder, A, "dirty.json.tmp"))
        e = loop.run_until_complete(araises(env.mark_dirty(
            A, job, "writing", state="writing", required=True), StepFailed,
            "the unsaved-changes mark can't be kept on disk"))
        assert e.reason == "precheck"
        # ... and one that needn't be: kept in memory all the same, said in the transcript
        loop.run_until_complete(env.mark_dirty(A, job, "left changed", identity={
            "serial#": "Sa"}))
        assert env.dirty_of(A)["detail"] == "left changed"
        assert any("marked dirty" in t["text"] for t in job.transcript.tail(10))
        os.rmdir(os.path.join(env.snapshots.folder, A, "dirty.json.tmp"))
        # nothing to clear (not an admin's: the mapping's own mark only)
        assert loop.run_until_complete(env.clear_dirty("map_x", "reset")) is False
        assert loop.run_until_complete(env.clear_dirty(A, "the board was reset")) is True
        # nothing waits for saveenv: a stop doesn't wait
        t0 = time.monotonic()
        loop.run_until_complete(env.wait_stop_first())
        assert time.monotonic() - t0 < 1 and env.save_wait_budget() == 0.0

        # what an apply writes
        raises(lambda: env.resolve(A, Source("profile", "broken"), {}), SequenceError,
               "vars.a b")
        raises(lambda: env.resolve(A, Source("default"), {}), LookupError,
               "this mapping has no default environment")
        raises(lambda: env.resolve(A, Source("file", vars={"a": "1"}, base="gone"), None),
               LookupError, "no profile is named 'gone'")
        item, vals, wanted, extra = env.resolve(A, Source("file", vars={"a": "1"},
                                                          base="ok"), None)
        assert wanted == {"a": "1"} and item["params"] == [] and extra == {}
        e = raises(lambda: env.start_pull("nope", WHO), JobRefused, "no such mapping")
        assert e.code == "not_found"
        e = loop.run_until_complete(araises(env.start_bulk(WHO, Source("profile", "ok"), []),
                                            JobRefused, "no mapping to run on"))
        assert e.code == "invalid"
        many = [Target(f"m{i}") for i in range(service.BULK_MAX + 1)]
        loop.run_until_complete(araises(env.start_bulk(WHO, Source("profile", "ok"), many),
                                        JobRefused, "at most 256 mappings at once"))
        # the bulks kept: the oldest goes (no mapping runs: each job is refused, listed)
        with mock.patch.object(service, "BULKS_KEEP", 2):
            groups = [loop.run_until_complete(env.start_bulk(
                WHO, Source("profile", "ok"), [Target(A)])) for _ in range(3)]
        assert env.get_bulk(groups[0].id) is None
        assert [env.get_bulk(g.id).id for g in groups[1:]] == [g.id for g in groups[1:]]
        status = groups[2].status()
        assert status["jobs"][0]["result"]["reason"] == "unsupported", status
    # a snapshot that can't be written: said in the job's transcript, nothing kept
    with App(config(bootenv)) as a:
        env = a.state.bootenv
        folder = env.snapshots.folder
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, B), "w", encoding="utf-8") as fh:
            fh.write("not a folder")   # (a file where the mapping's folder should be)
        job = Job(a.state.sequences, KIND, B, "b", "t", WHO)
        snap = a.loop.run_until_complete(env.snapshot(B, "pull", envtext.parse("a=1\n"), job))
        assert snap is None
        assert any(t["text"].startswith("the snapshot could not be kept:")
                   for t in job.transcript.tail(10)), job.transcript.tail(10)
    print("service: start-up (gone snapshots, marks said), marks that can't be kept, "
          "resolve, refused jobs, bulks kept, a snapshot that can't be written  OK")


def test_refusals_translated():
    """What a page shows of a bulk's, one variable's and the default environment's refusals
    is in the page's language (the REST API and the logs stay English)."""
    bootenv = {"profiles": {"ok": {"vars": {"x": "1"}}}, "boards": boards([A, B]),
               "mappings": {A: {"profile": "gone", "values": {}, "mode": "merge"}}}
    with App(config(bootenv)) as a:
        env = a.state.bootenv

        def texts():
            out = []
            for text in ("a\n1", "mapping;x\nzz;1", "serial#;z\n1;2", "serial#;x\n;1",
                         "serial#\nA\nA"):
                out.append(str(raises(lambda t=text: service.parse_rows_csv(
                    t, {"x"}, lambda _ref: None), SequenceError)))
            out.append(str(raises(lambda: env.start_var(A, WHO, "a;b"), JobRefused)))
            out.append(str(raises(lambda: env.start_var(A, WHO, "a", "1\x03", op="set"),
                                  JobRefused)))
            e = a.loop.run_until_complete(araises(env.start_bulk(
                WHO, Source("profile", "ok"), [Target("nope"), Target(B), Target(B)]),
                JobRefused))
            out += [str(e), *(row["error"] for row in e.rows)]
            out += [env.default_problem(A), env.default_diff(B, {})[1]]
            return out
        english = texts()
        token = i18n.set_language("tr")
        try:
            turkish = texts()
        finally:
            i18n.reset(token)
        same = [x for x, y in zip(english, turkish, strict=True) if x == y]
        assert not same and len(english) == 12, (same, english)
    print("service: the refusals a page shows are translated  OK")


def test_profile_regexes():
    async def main():
        # an empty pattern is no pattern; a custom read regex and parameters' patterns
        await probe_profile({"options": {"autoboot": {"regex": ""}}})
        item = sect.normalized({"type": "custom", "custom": {
            "read_regex": "(?P<name>[)(?P<value>.*)"}})
        e = await araises(probe_profile(item), SequenceError,
                          "is not a valid regular expression")
        assert e.path == "custom.read_regex", e.path
        item = sect.normalized({"vars": {"ip": "{ip}"}, "params": [
            {"name": "ip", "pattern": "10\\.0\\..*", "default": "192.168.1.1"}]})
        e = await araises(probe_profile(item), SequenceError)
        assert e.path.startswith("params"), e
        await service.check_patterns(item, {"ip": "10.0.0.1"})
        await araises(service.check_patterns(item, {"ip": "1.2.3.4"}), SequenceError)
        # the regex worker can't run now: said, not taken as fine
        with mock.patch.object(service.REGEX_POOL, "probe",
                               side_effect=RegexUnavailable("is not running")):
            e = await araises(probe_profile(sect.normalized({})), SequenceError,
                              "regular expressions can't be checked now: is not running")
            assert e.path == "options.autoboot.regex", e.path
        # (a helper kept for waiting on several jobs: errors are swallowed)
        seen = []

        async def wait(job, seconds):
            seen.append((job, seconds))
            raise RuntimeError("ignored")
        await service.wait_all(["j1", "j2"], 3, wait)
        assert seen == [("j1", 3), ("j2", 3)]
    asyncio.run(main())
    print("service: a profile's regexes probed (custom read, parameters, no worker)  OK")


# ------------------------------------------------------------------ a job's work (_Run)
@contextlib.asynccontextmanager
async def run_on(a, sim, mid, item, values=None, lines=True):
    """_Run for a job on `mid`, its session on `sim` (at its prompt)."""
    inbox = Inbox()
    session = Session(SimLink(sim, inbox, lines), inbox, options=Options(),
                      transcript=Transcript())
    session.start()
    sim.state = "prompt"
    job = Job(a.state.sequences, KIND, mid, mid[4:], "Apply", WHO)
    job.session = session
    run = _Run(a.state.bootenv, session, job, item, dict(values or {}))
    try:
        yield run
    finally:
        sim.printing = False
        if sim._task is not None:
            sim._task.cancel()
        await session.close()


async def side_by_side(*cases):
    """Cases on boards and mappings of their own, at once (their time is mostly the
    boards' quiet periods)."""
    await asyncio.gather(*(case() for case in cases))


def test_jobs_on_the_simulator():
    # (what a job runs with: the profile's variables and profile-only options — the reboot
    # check — with the mapping's board settings — its reset, autoboot and timeouts)
    profiles = {"base": {"vars": {"bootdelay": "3", "k": "v"}},
                "dtr": {"vars": {"bootdelay": "3"}, "options": {"reboot_verify": True}}}
    with App(config({"profiles": profiles}, serial={"flowcontrol": "xonxoff"})) as a:
        env = a.state.bootenv
        quick = board(options={"timeout_s": 5})
        base = merged(sect.normalized(profiles["base"]), quick)
        dtr = merged(sect.normalized(profiles["dtr"]), board(options={
            "reset": {"method": "dtr", "pulse_ms": 10}, "autoboot": {"timeout_s": 5}}))

        async def no_print_a():
            # printenv without -a; the mapping's XON/XOFF: method B, not A
            sim = Board(printenv_a=False, env={"bootdelay": "1", "loadaddr": "0x40200000"})
            async with run_on(a, sim, A, base) as run:
                out = await run.guard(lambda: run.apply({"bootdelay": "3", "k": "v"},
                                                        mode="merge"))
            assert out["detail"].startswith("2 variable(s) written with method B, stored"), out
            assert any("this printenv has no -a" in w for w in out["bootenv"]["warnings"])
            assert sim.stored["k"] == "v" and out["bootenv"]["stored"] is True

        async def not_kept():
            # the board answers setenv but keeps nothing: found by the read-back, nothing
            # stored, the RAM environment checked as it was
            sim = Board(overrides={"setenv": ("", 0)}, env={"bootdelay": "1"})
            async with run_on(a, sim, B, base) as run:
                out = await run.guard(lambda: run.apply({"k": "v"}, mode="merge"))
            assert out["state"] == "failed" and out["reason"] == "verify", out
            assert out["detail"].startswith("the board does not hold what was meant (k)") \
                and out["detail"].endswith(": nothing was stored"), out
            assert out["bootenv"]["rollback"] == "restored", out["bootenv"]
            assert out["bootenv"]["storage"] == "unchanged" and sim.saves == 0
            assert env.dirty_of(B) is None

        a.loop.run_until_complete(side_by_side(no_print_a, not_kept))

        async def no_backup():
            # the backup can't be kept on disk: nothing is written, whatever the method
            for linux in (False, True):
                sim = Board(linux=linux, env={"bootdelay": "1", "k": "old"})
                async with run_on(a, sim, A, base) as run:
                    if linux:
                        sim.state = "shell"
                    with mock.patch.object(env.snapshots, "save",
                                           side_effect=OSError(28, "No space left on device")):
                        out = await run.guard(lambda run=run: run.apply({"k": "v"},
                                                                        mode="exact"))
                assert (out["state"], out["reason"]) == ("failed", "precheck"), (linux, out)
                assert "the backup snapshot can't be kept on disk (No space left on " \
                    "device): nothing was written" in out["detail"], out
                assert sim.stored["k"] == "old" and sim.stored["bootdelay"] == "1", sim.stored
            assert env.dirty_of(A) is None

        async def protected_delete():
            sim = Board(env={"bootdelay": "1", "ethaddr": "00:11:22:33:44:55"})
            async with run_on(a, sim, B, base) as run:
                out = await run.guard(lambda: run.apply({"ethaddr": ""}, mode="merge",
                                                        single=True, force=True))
            assert out["reason"] == "precheck" and "it can't be deleted" in out["detail"], out

        a.loop.run_until_complete(protected_delete())
        a.loop.run_until_complete(no_backup())
        # (a snapshot's half-written file does not stay)
        with mock.patch("json.dump", side_effect=OSError(28, "No space left on device")):
            raises(lambda: env.snapshots.save(A, "a", "pull", {"x": "1"}), OSError)
        left = [n for n in os.listdir(os.path.join(env.snapshots.folder, A))
                if n.endswith(".tmp")]
        assert not left, left

        async def save_lost():
            # saveenv says OK and stores nothing: the check after a reset finds it
            sim = Board(overrides={"saveenv": ("Saving Environment to Flash... OK\r\n", 0)},
                        env={"bootdelay": "1"}, bootdelay=1)
            async with run_on(a, sim, A, dtr) as run:
                out = await run.guard(lambda: run.apply({"bootdelay": "3"}, mode="merge"))
            assert out["state"] == "failed" and out["reason"] == "verify", out
            assert "after the reset the board does not hold what was stored (bootdelay)" \
                in out["detail"], out
            assert out["bootenv"]["storage"] == "reported" and sim.boots == 1, out["bootenv"]

        async def redundancy():
            # a redundant NAND: one copy failed, the other written (said as a warning)
            answer = ("Saving Environment to NAND... Erasing NAND...\r\nWriting to NAND... "
                      "FAILED!\r\nredundancy is lost\r\nWriting to NAND... OK\r\nOK\r\n")
            sim = Board(save_answer=answer, env={"bootdelay": "1"})
            async with run_on(a, sim, B, base) as run:
                out = await run.guard(lambda: run.apply({"bootdelay": "2"}, mode="merge"))
            assert out["bootenv"]["stored"] is True, out
            assert any(w.startswith("saveenv: one copy could not be written")
                       for w in out["bootenv"]["warnings"]), out["bootenv"]["warnings"]

        a.loop.run_until_complete(side_by_side(save_lost, redundancy))
    print("jobs on the simulator: no printenv -a, XON/XOFF (method B), a write not kept "
          "(rolled back), a lost save found after a reset, lost redundancy  OK")


def main():
    test_bookkeeping()
    test_refusals_translated()
    test_profile_regexes()
    test_jobs_on_the_simulator()
    print("\nPASS: the bootloader environment's service")


if __name__ == "__main__":
    main()
