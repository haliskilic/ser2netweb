"""The test harness itself: tests/run_all.py and the helpers the tests share.

Checked:
  * every tests/test_*.py is in run_all's PORTABLE or SOCAT list, once (a file in neither
    never runs), and every listed file exists; a listed file that is gone fails the run;
  * a test that runs past the timeout is killed with everything it started (servers,
    socat): run_all kills its process group (POSIX) or its process tree (Windows
    taskkill /T), so nothing is left holding ports, devices or the output pipes;
  * a test file passes only when it also reached its end: its last line starts with PASS (or
    SKIP), so one ended half-way by a sys.exit(0) of the code under test fails;
  * -v shows the end of a passing file's stderr, and the summary names a pass with an error
    there (a background task or a thread that died);
  * (POSIX) what an ended file left running is killed and named, and SIGTERM / SIGHUP stop
    the running tests with what they started, as Ctrl+C does;
  * -j N: files run N at a time (two that wait for each other both pass), each one's
    PASS / FAIL block (stdout and stderr) printed whole, failures and skips collected; the
    longest first (DURATIONS), the SERIAL ones apart, every name there a listed file; -j
    parsed (auto, bad values refused); free_port() / free_udp_port() claim their port in
    run_all's folder of ports, so two files running at once never get the same one;
  * _server.Server: a port taken (by something that answers) before the server binds it
    is noticed, and the server started again on another free port;
  * _server.Server cleans up (the process, its temp folder) when its start fails, and
    show_log_on_failure prints the server's log only while a test fails;
  * _server.Server fails a test whose server does not stop within the product's own limits
    (and shows its log); the tests' MQTT broker and LDAP directory serve nobody once closed;
  * no test starts the server with its output on a pipe it never reads;
  * no test says it skips something in a line that doesn't start with SKIP (run_all lists
    only those);
  * no test listens on a fixed port in 1024-65535 (free_port() / free_udp_port() / port 0
    instead), unless a "# fixed port: <why>" comment says why (fixed_ports below);
  * no test file picks a free port by itself: _server's helpers claim it (own_port_pickers);
  * every tests/...py path a test file names (its "Run:" line, a pointer to another) exists;
  * tests/flake_hunt.py (the weekly flake hunt): every round runs whatever the ones before
    did, the failing rounds' logs are kept (the passing ones removed), the summary (stdout
    and $GITHUB_STEP_SUMMARY) names the files that failed in each round and a round that
    ended without its summary, and the exit code says whether any round failed;
  * tests/coverage_run.py: in a helper process of a coverage run (python -I) the CAN
    database parser's file size limit of 0 becomes FSIZE_FLOOR, so coverage can save that
    process's data; its .pth line does that in isolated processes only (POSIX).

Run: python3 tests/packaging/test_harness.py
"""
import ast
import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import run_all
from tests import _server
from tests import flake_hunt
from tests._optional import need
from tests._server import Server, show_log_on_failure

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _py_files():
    """Every .py file under tests/ (relative POSIX path, absolute path), skipping fixtures."""
    out = []
    for folder, dirs, files in os.walk(HERE):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "fixtures"))
        for name in sorted(files):
            if name.endswith(".py"):
                full = os.path.join(folder, name)
                out.append((os.path.relpath(full, HERE).replace(os.sep, "/"), full))
    return out


def test_every_test_is_registered():
    listed = run_all.PORTABLE + run_all.SOCAT
    twice = sorted({n for n in listed if listed.count(n) > 1})
    assert not twice, f"listed more than once in tests/run_all.py: {twice}"
    files = sorted(rel for rel, _ in _py_files() if os.path.basename(rel).startswith("test_"))
    missing = [n for n in files if n not in listed]
    assert not missing, f"never run (add them to PORTABLE or SOCAT in tests/run_all.py): {missing}"
    gone = [n for n in listed if n not in files]
    assert not gone, f"listed in tests/run_all.py but not there: {gone}"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert run_all.run_one("test_this_file_is_not_there.py") is False
    assert out.getvalue().startswith("FAIL  test_this_file_is_not_there.py  (missing"), out.getvalue()
    print(f"run_all: all {len(files)} test files listed once; a listed file that is gone fails  OK")


# a "test" that starts a helper process (as a test starts a server) and then hangs; the
# helper touches its heartbeat file until it is killed
_HANGS = """
import os, subprocess, sys, time
beat = os.path.join(os.path.dirname(os.path.abspath(__file__)), "beat")
subprocess.Popen([sys.executable, "-c",
    "import sys, time\\nwhile True:\\n    open(sys.argv[1], 'a').close(); "
    "__import__('os').utime(sys.argv[1]); time.sleep(0.1)", beat])
print("started the helper", flush=True)
time.sleep(600)
"""


def test_timeout_kills_what_the_test_started():
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    try:
        script, beat = os.path.join(d, "hangs.py"), os.path.join(d, "beat")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(_HANGS)
        t0 = time.monotonic()
        code, out, _err = run_all.run_test(script, timeout=5)
        assert code is None and "started the helper" in out, (code, out)
        assert time.monotonic() - t0 < 60, "collecting the output waited for the helper"
        assert os.path.exists(beat), "the helper never ran"
        time.sleep(1.0)
        before = os.path.getmtime(beat)
        time.sleep(1.5)
        assert os.path.getmtime(beat) == before, "the helper the test started still runs"
    finally:
        for _ in range(20):  # (on Windows the helper's file may take a moment to let go)
            try:
                for name in os.listdir(d):
                    os.remove(os.path.join(d, name))
                os.rmdir(d)
                break
            except OSError:
                time.sleep(0.2)
    print("run_all: a test past its timeout is killed with what it started, its output kept  OK")


# two "tests" that each wait for the other to have started: they pass only side by side
_MEETS = """
import os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
me, other = sys.argv[0][-4:-3], {"x": "y", "y": "x"}[sys.argv[0][-4:-3]]
open(os.path.join(here, me + ".started"), "w").close()
end = time.monotonic() + 60
while not os.path.exists(os.path.join(here, other + ".started")):
    if time.monotonic() > end:
        sys.exit("the other never ran next to me")
    time.sleep(0.05)
print("PASS: met", other)
"""


def test_parallel_runs():
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    scripts = {
        "meet_x.py": _MEETS, "meet_y.py": _MEETS,
        "skips.py": 'print("one part")\nprint("SKIP: the other part (no such tool)")\n'
                    'print("PASS: the rest")\n',
        "fails.py": ('import sys\nprint("what it printed")\n'
                     'sys.stderr.write("Traceback: the reason\\n")\nsys.exit(3)\n'),
    }
    for name, text in scripts.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    here = run_all.HERE
    out = io.StringIO()
    try:
        run_all.HERE = d
        skipped: list = []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            failed = run_all.run_many(["meet_x.py", "meet_y.py", "skips.py", "fails.py",
                                       "gone.py"], 2, skipped=skipped)
    finally:
        run_all.HERE = here
        for name in os.listdir(d):
            os.remove(os.path.join(d, name))
        os.rmdir(d)
    text = out.getvalue()
    assert sorted(failed) == ["fails.py", "gone.py"] and skipped == ["skips.py"], (failed, text)
    blocks = re.split(r"(?m)^(?=PASS|FAIL)", text)[1:]
    assert len(blocks) == 5, text
    by_name = {b.split()[1]: b for b in blocks}
    assert by_name["meet_x.py"].startswith("PASS  meet_x.py  ("), text
    assert by_name["meet_y.py"].startswith("PASS  meet_y.py  ("), text
    # a failure's stdout and stderr right under its FAIL line, before the next file's block
    assert re.match(r"FAIL  fails\.py  \([\d.]+s\)\nwhat it printed\nTraceback: the reason\n$",
                    by_name["fails.py"]), text
    assert by_name["skips.py"].endswith("\n      SKIP: the other part (no such tool)\n"), text
    assert by_name["gone.py"].startswith("FAIL  gone.py  (missing"), text
    print("run_all -j: files side by side, each one's block whole (stdout + stderr), failures "
          "and skipped parts collected  OK")


# a "test" that ends and leaves a helper process running, whose output goes nowhere; {tail}:
# how it goes on
_LEAVES = """
import subprocess, sys, time
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)  # left-by-a-test"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(__file__ + ".pids", "w").write(str(p.pid))
{tail}
"""


def _gone(pid: int, wait: float = 10.0) -> bool:
    """The process has ended (a zombie nobody waits for has too) within ``wait`` seconds."""
    import psutil
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


def _posix_with_psutil(what: str) -> bool:
    if os.name != "posix":
        print(f"SKIP {what}: POSIX process groups and signals")
        return False
    return need("psutil", what=what)


def test_what_a_file_left_running():
    if not _posix_with_psutil("what an ended test file left running"):
        return
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    try:
        for name, tail, ok in (("passes.py", 'print("PASS")', True),
                               ("fails.py", 'sys.exit("the reason")', False)):
            script = os.path.join(d, name)
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(_LEAVES.format(tail=tail))
            out = io.StringIO()
            with mock.patch.object(run_all, "HERE", d), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(out):
                assert run_all.run_one(name) is ok, out.getvalue()
            with open(script + ".pids", encoding="utf-8") as fh:
                pid = int(fh.read())
            assert _gone(pid), f"{name}: the process it started still runs"
            assert "      (left running, killed: " in out.getvalue(), out.getvalue()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("run_all: what an ended file left running is killed and named in its block  OK")


def test_sigterm_stops_the_running_tests():
    if not _posix_with_psutil("SIGTERM / SIGHUP to run_all"):
        return
    import signal
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    script = os.path.join(d, "waits.py")
    try:
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(_LEAVES.format(tail="time.sleep(300)"))
        # (SIGHUP as in a terminal, also when this test itself runs under nohup)
        runner = ("import signal, sys; signal.signal(signal.SIGHUP, signal.SIG_DFL); "
                  "from tests import run_all; run_all.HERE = sys.argv[1]; "
                  "run_all.PORTABLE[:] = ['waits.py']; sys.exit(run_all.main(sys.argv[2:]))")
        # as coverage's handler, there before run_all's: it ends the process it is in, alone
        own = ("import os, signal\n"
               "def ends(sig, _frame):\n"
               "    signal.signal(sig, signal.SIG_DFL)\n"
               "    os.kill(os.getpid(), sig)\n"
               "signal.signal(signal.SIGTERM, ends)\n")
        for sig, args, before in ((signal.SIGTERM, [], ""), (signal.SIGTERM, ["-j", "2"], ""),
                                  (signal.SIGTERM, [], own), (signal.SIGHUP, [], "")):
            log = os.path.join(d, "run.log")
            with open(log, "wb") as fh:
                proc = subprocess.Popen([sys.executable, "-c", before + runner, d, *args],
                                        cwd=os.path.dirname(HERE), stdin=subprocess.DEVNULL,
                                        stdout=fh, stderr=fh)
            try:
                pid, end = 0, time.monotonic() + 60
                while not pid and time.monotonic() < end and proc.poll() is None:
                    with contextlib.suppress(OSError, ValueError):
                        with open(script + ".pids", encoding="utf-8") as fh:
                            pid = int(fh.read())
                    time.sleep(0.05)
                assert pid, "the test never started: " + open(log, encoding="utf-8").read()
                proc.send_signal(sig)
                assert proc.wait(timeout=30) != 0, "a stopped run is no pass"
                assert _gone(pid), f"{sig.name} {args}: what the running test started goes on"
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            os.remove(script + ".pids")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("run_all: SIGTERM / SIGHUP stop the running tests with what they started  OK")


def _run_scripts(scripts: dict, verbose: bool = False, **lists) -> tuple[dict, str]:
    """run_all.run_one() on each of ``scripts`` (name -> text, in a folder of their own):
    ({name: passed}, all it wrote on stdout and stderr)."""
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    out = io.StringIO()
    try:
        for name, text in scripts.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        with mock.patch.object(run_all, "HERE", d), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            passed = {name: run_all.run_one(name, verbose, **lists) for name in scripts}
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return passed, out.getvalue()


def test_ends_at_its_last_line():
    """Status 0 alone is no pass: something under test may have ended the process."""
    passed, text = _run_scripts({
        "whole.py": 'print("one  OK")\nprint("\\nPASS: all of it")\n',
        "skips_all.py": 'print("SKIP: POSIX only")\nraise SystemExit(0)\n',
        "ends_early.py": ('import sys\nprint("one  OK")\nsys.exit(0)\n'
                          'print("PASS: never reached")\n'),
        "early_pass.py": 'print("PASS: part one")\nprint("two  OK")\nraise SystemExit\n',
        "silent.py": "",
        "fails_late.py": 'print("PASS: all of it")\nraise SystemExit(2)\n',
    })
    assert passed == {"whole.py": True, "skips_all.py": True, "ends_early.py": False,
                      "early_pass.py": False, "silent.py": False, "fails_late.py": False}, passed
    assert re.search(r"(?m)^FAIL  ends_early\.py  \([\d.]+s, status 0, but its last line is no "
                     r"PASS or SKIP line: ended early\?\)\none  OK$", text), text
    assert re.search(r"(?m)^FAIL  fails_late\.py  \([\d.]+s\)$", text), text
    print("run_all: a file that ends with status 0 before its last line (PASS / SKIP) fails  OK")


def test_unnoticed_errors_are_named():
    """A background task or a thread that dies next to checks that pass."""
    scripts = {
        "task.py": ('import asyncio, gc, sys\nasync def dies():\n    raise RuntimeError("task died")\n'
                    'async def main():\n    t = asyncio.create_task(dies())\n'
                    '    await asyncio.sleep(0)\n    del t\n    gc.collect()\n'
                    'asyncio.run(main())\nsys.stderr.write("later line\\n" * 1000)\nprint("PASS")\n'),
        "thread.py": ('import threading\ndef check():\n    assert 1 == 2, "in a thread"\n'
                      't = threading.Thread(target=check)\nt.start()\nt.join()\nprint("PASS")\n'),
        "quiet.py": 'import sys\nsys.stderr.write("only a note\\n")\nprint("PASS")\n',
    }
    unnoticed: list = []
    passed, text = _run_scripts(scripts, verbose=True, unnoticed=unnoticed)
    assert all(passed.values()) and unnoticed == ["task.py", "thread.py"], (passed, unnoticed)
    for said in ("exception was never retrieved", "RuntimeError: task died", "later line",
                 "AssertionError: in a thread", "only a note"):
        assert re.search(f"(?m)^      .*{said}", text), (said, text[-1500:])
    unnoticed.clear()
    _passed, text = _run_scripts(scripts, unnoticed=unnoticed)
    assert "died" not in text and unnoticed == ["task.py", "thread.py"], (text, unnoticed)
    print("run_all: -v shows a passing file's stderr; one with an error there is named  OK")


def test_parallel_plan_and_jobs():
    listed = run_all.PORTABLE + run_all.SOCAT
    unknown = [n for n in [*run_all.SERIAL, *run_all.DURATIONS, *run_all.TIMEOUTS]
               if n not in listed]
    assert not unknown, f"SERIAL / DURATIONS / TIMEOUTS name files run_all doesn't list: {unknown}"
    assert _server.CLAIM_S > max([run_all.TEST_TIMEOUT, *run_all.TIMEOUTS.values()]), \
        "a port claim must outlive the longest time limit of a test file"
    assert len(set(run_all.SERIAL)) == len(run_all.SERIAL), run_all.SERIAL
    rest, alone = run_all.schedule(listed)
    assert alone == [n for n in listed if n in run_all.SERIAL] and not set(rest) & set(alone)
    assert sorted(rest + alone) == sorted(listed)
    times = [run_all.DURATIONS.get(n, 0) for n in rest]
    assert times == sorted(times, reverse=True), "the longest first"
    short = [n for n in rest if n not in run_all.DURATIONS]
    assert short == [n for n in listed if n not in run_all.DURATIONS and n not in alone], \
        "the others as listed"
    cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    for argv, want in ((["-j", "3"], 3), (["-j3"], 3), (["--jobs=2", "-v"], 2),
                       (["--socat", "--jobs", "5"], 5), (["-j", "auto"], cpus), (["-v"], 1)):
        assert run_all.jobs_from(argv) == want, (argv, want)
    for bad in (["-j", "0"], ["-j", "x"], ["-j"], ["--jobs=-2"]):
        try:
            run_all.jobs_from(bad)
        except SystemExit as e:
            assert "-j takes a number" in str(e), e
        else:
            raise AssertionError(f"{bad} accepted")
    print("run_all -j: the longest files first, the SERIAL ones apart, -j N / auto parsed, "
          "a bad value refused  OK")


def test_port_claims():
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    old = os.environ.get("SER2NETWEB_TEST_PORTS")
    try:
        os.environ["SER2NETWEB_TEST_PORTS"] = d
        assert _server._claimed("40001") is True
        assert _server._claimed("40001") is False, "another file running now has it"
        past = time.time() - _server.CLAIM_S - 5   # a claim of a file that has ended
        os.utime(os.path.join(d, "40001"), (past, past))
        assert _server._claimed("40001") is True and _server._claimed("40001") is False
        tcp, udp = _server.free_port(), _server.free_udp_port()
        assert os.path.exists(os.path.join(d, str(tcp))), os.listdir(d)
        assert os.path.exists(os.path.join(d, f"udp-{udp}")), os.listdir(d)
        os.environ["SER2NETWEB_TEST_PORTS"] = os.path.join(d, "gone")
        assert _server._claimed("40002") is True, "run_all has ended: no claims"
        del os.environ["SER2NETWEB_TEST_PORTS"]
        assert _server._claimed("40001") is True, "not run by run_all -j: no claims"
    finally:
        if old is None:
            os.environ.pop("SER2NETWEB_TEST_PORTS", None)
        else:
            os.environ["SER2NETWEB_TEST_PORTS"] = old
        for name in os.listdir(d):
            os.remove(os.path.join(d, name))
        os.rmdir(d)
    print("_server: free_port() / free_udp_port() claim their port among the files run_all "
          "-j runs at once (a stale claim is free again)  OK")


def test_server_moves_off_a_taken_port():
    srv = Server({})
    taken = srv.port
    holder = socket.socket()
    holder.bind(("127.0.0.1", taken))
    holder.listen()
    holder.settimeout(0.2)
    answered = []
    stop = threading.Event()

    def answer() -> None:   # (another process's server: it answers wait_served)
        while not stop.is_set():
            try:
                conn, _ = holder.accept()
            except OSError:
                continue
            with conn:
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nno")
            answered.append(1)

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), srv:
            assert answered, "the stand-in never answered (the case was not made)"
            assert srv.port != taken and srv.base.endswith(f":{srv.port}"), (
                taken, srv.port, srv.output()[-1500:])
            assert srv.env["SER2NETWEB_PORT"] == str(srv.port)
            with urllib.request.urlopen(srv.base + "/healthz", timeout=10) as r:
                assert r.read().decode().strip() != "no", "the stand-in answered"
    finally:
        stop.set()
        thread.join(5)
        holder.close()
    assert f"port {taken} was taken by another process" in out.getvalue(), out.getvalue()
    print("_server: a port taken before the server bound it: started again on another one  OK")


class _FailsAfterStart(Server):
    def start(self):
        super().start()
        raise AssertionError("a start that fails after the process is up")


def test_server_cleans_up_a_failed_start():
    srv = _FailsAfterStart({})
    try:
        with srv:
            raise RuntimeError("the with block must not run")
    except AssertionError:
        pass
    assert srv.proc is None, "the server process was left running"
    assert not os.path.exists(srv.tmp), "the server's temp folder was left behind"

    d = tempfile.mkdtemp(prefix="s2n_harness_")
    with open(os.path.join(d, "server.log"), "w", encoding="utf-8") as fh:
        fh.write("the server's last words\n")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        show_log_on_failure(d)  # nothing fails here
    assert out.getvalue() == "", out.getvalue()
    with contextlib.redirect_stdout(out), contextlib.suppress(AssertionError):
        try:
            raise AssertionError("a failing test")
        finally:
            show_log_on_failure(d)
    assert "the server's last words" in out.getvalue(), out.getvalue()
    os.remove(os.path.join(d, "server.log"))
    os.rmdir(d)
    print("_server: a failed start stops the server and removes its folder; the log is "
          "shown when a test fails  OK")


def test_a_server_that_hangs_at_its_stop():
    from ser2netweb import runtime
    limits = (runtime.SHUTDOWN_HTTP_TIMEOUT_S + runtime.SHUTDOWN_ENGINE_TIMEOUT_S
              + runtime.SHUTDOWN_HISTORY_TIMEOUT_S)
    assert limits + 5 <= _server.STOP_S <= 60, (limits, _server.STOP_S)
    if os.name != "posix":
        print("SKIP a server that hangs at its stop: SIGTERM (Windows ends it at once)")
        return
    code = ("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('its last words', flush=True)\ntime.sleep(300)\n")

    def hangs() -> Server:
        srv = Server({})
        srv.log_path = os.path.join(srv.tmp, "server.log")
        srv._log = open(srv.log_path, "wb")
        srv.proc = subprocess.Popen([sys.executable, "-c", code], stdout=srv._log,
                                    stderr=subprocess.STDOUT)
        end = time.monotonic() + 30
        while "its last words" not in srv.output():
            assert time.monotonic() < end, "the stand-in never started"
            time.sleep(0.05)
        return srv

    for failing in (None, RuntimeError("the test's own failure")):
        srv = hangs()
        proc = srv.proc
        out = io.StringIO()
        raised = None
        with mock.patch.object(_server, "STOP_S", 0.5), contextlib.redirect_stdout(out):
            try:
                try:
                    if failing:
                        raise failing
                finally:
                    srv.__exit__()
            except (AssertionError, RuntimeError) as e:
                raised = e
        if failing:
            assert raised is failing, raised
        else:
            assert "did not stop within" in str(raised), raised
        assert "its last words" in out.getvalue(), out.getvalue()
        assert proc.poll() is not None and srv.proc is None and not os.path.exists(srv.tmp)
    print("_server: a server that hangs at its stop is killed, its log shown, the test fails  OK")


def test_closed_helpers_serve_nobody():
    """The MQTT broker and the LDAP directory once closed: not one more client."""
    from tests._mqtt_broker import MqttBroker
    connect = b"\x10\x0d\x00\x04MQTT\x04\x02\x00\x3c\x00\x01c"
    bind = b"\x30\x0c\x02\x01\x01\x60\x07\x02\x01\x03\x04\x00\x80\x00"
    helpers = [("broker", MqttBroker(), connect)]
    if need("ldap3", what="the LDAP directory, closed"):
        from tests._ldap_server import FakeDirectory
        helpers.append(("directory", FakeDirectory({}, {}), bind))
    for what, helper, request in helpers:
        with helper:
            with socket.create_connection(("127.0.0.1", helper.port), timeout=10) as c:
                c.sendall(request)
                assert c.recv(16), f"the {what} doesn't answer while it is open"
        got = b""
        with contextlib.suppress(OSError):   # refused, or reset
            with socket.create_connection(("127.0.0.1", helper.port), timeout=10) as c:
                c.sendall(request)
                got = c.recv(16)
        assert got == b"", f"the {what} answered after it was closed: {got!r}"
    print("the MQTT broker and the LDAP directory of the tests: closed means closed  OK")


def _is_pipe(node) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "PIPE"


def test_no_unread_server_pipes():
    """A server's output on a pipe nobody reads blocks the server once the pipe is full."""
    found = []
    for name, full in _py_files():
        with open(full, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and getattr(call.func, "attr", getattr(
                    call.func, "id", "")) in ("Popen", "create_subprocess_exec")):
                continue
            runs_server = any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                              and n.value.endswith(("ser2netweb.py", "ser2net.py"))
                              for n in ast.walk(call))
            piped = [k.arg for k in call.keywords if k.arg in ("stdout", "stderr")
                     and _is_pipe(k.value)]
            if runs_server and piped:
                found.append(f"{name}:{call.lineno} ({', '.join(piped)}=PIPE)")
    assert not found, ("a server started with its output on a pipe (use _server.Server or "
                       f"_server.server_log): {found}")
    print("no test starts the server with its output on an unread pipe  OK")


def _said(node) -> str:
    """The text a print's first argument begins with, a value in it as {}."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp):
        return _said(node.left) + _said(node.right)
    return "{}"


def hidden_skips(src: str) -> list[int]:
    """The lines of ``src`` that print that something is skipped in a way run_all doesn't
    see: not at the start of the line, in a line that is no result (its end is no OK) and
    not the file's last one (PASS: ..., after a SKIP line)."""
    return [n.lineno for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "print" and n.args
            and re.search(r"(?i)\bskip(ped)?\b", text := _said(n.args[0]))
            and not re.match(r"\s*(SKIP|PASS)\b", text) and not text.rstrip().endswith("OK")]


def test_skips_are_seen():
    found = []
    for name, full in _py_files():
        if os.path.basename(name).startswith("test_"):
            with open(full, encoding="utf-8") as fh:
                found += [f"{name}:{line}" for line in hidden_skips(fh.read())]
    assert not found, ("a skipped part whose line doesn't start with SKIP (run_all doesn't "
                       f"list it): {found}")
    sample = ('print("SKIP: no PTYs")\nprint("skipped: no PTYs")\nprint(f"links: {x}, skipped")\n'
              'print("  (SKIP the client)")\nprint("a line skipped, one kept  OK")\n'
              'print("\\nPASS: helper (skipped)")\n')
    assert hidden_skips(sample) == [2, 3, 4], hidden_skips(sample)
    print("every skipped part is said in a line run_all sees (SKIP first)  OK")


def test_paths_named_in_tests_exist():
    """"Run: python3 tests/<area>/test_x.py" and the like still name a file after a move."""
    root, gone = os.path.dirname(HERE), []
    for name, full in _py_files():
        with open(full, encoding="utf-8") as fh:
            for number, line in enumerate(fh, 1):
                gone += [f"{name}:{number}: {path}"
                         for path in re.findall(r"(?<![\w/.-])tests/[\w/]+\.py\b", line)
                         if not os.path.exists(os.path.join(root, path))]
    assert not gone, "test files name paths that are not there:\n  " + "\n  ".join(gone)
    print("every tests/...py path the test files name exists  OK")


def own_port_pickers(src: str) -> list[str]:
    """Functions of ``src`` that bind port 0, let it go and return the number."""
    out = []
    for f in ast.walk(ast.parse(src)):
        if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = {n.func.attr: n for n in ast.walk(f)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        bind = calls.get("bind")
        any_port = (bind is not None and bind.args and isinstance(bind.args[0], ast.Tuple)
                    and len(bind.args[0].elts) >= 2
                    and isinstance(bind.args[0].elts[1], ast.Constant)
                    and bind.args[0].elts[1].value == 0)
        lets_go = "close" in calls or any(isinstance(n, ast.With) for n in ast.walk(f))
        returns = any(isinstance(n, ast.Return) and n.value is not None for n in ast.walk(f))
        if any_port and lets_go and returns and "getsockname" in calls and "listen" not in calls:
            out.append(f"{f.name} (line {f.lineno})")
    return out


def test_ports_come_from_the_shared_helpers():
    """A port a file picks by itself is not claimed: under run_all -j another file can be
    given the same one before it is bound."""
    found = []
    for name, full in _py_files():
        # (not the scripts run by themselves: tests/*_smoke.py)
        if os.path.basename(name).startswith(("test_", "_")) and name != "_server.py":
            with open(full, encoding="utf-8") as fh:
                found += [f"{name}: {what}" for what in own_port_pickers(fh.read())]
    assert not found, ("a port picked without a claim; use _server.free_port() / "
                       f"free_udp_port(): {found}")
    with open(os.path.join(HERE, "_server.py"), encoding="utf-8") as fh:
        seen = [what.split()[0] for what in own_port_pickers(fh.read())]
    assert seen == ["free_port", "free_udp_port"], seen   # (the check finds such functions)
    print("free ports come from _server's helpers, which claim them  OK")


# What makes a test function one that listens: it starts mappings, a server or a process
# (which may listen) itself.
_STARTS = re.compile(r"\b(apply_mapping|Server|Popen|create_subprocess_exec|start_server|"
                     r"create_datagram_endpoint|start_all)\(|\.start\(|ser2netweb\.py")
# where a port number is given: a mapping's network / the admin UI / the cluster's discovery,
# a function parameter or keyword named like a port, a variable named PORT / UI / ..._PORT
_PORT_KEYS = {"port", "network_port", "discovery_port", "SER2NETWEB_PORT", "SER2NET_PORT"}
_NETWORK_KEYS = {"mode", "protocol", "bind_ip", "max_connections", "tls", "kick_old_user",
                 "udp_peer_host", "require_login"}
_PORT_NAME = re.compile(r"(?i)(^|_)(port|ui)(_|$)|port$|^ui")
_LISTEN = re.compile(r"(?:TCP|UDP)\d?-LISTEN:(\d+)")


def _number(node):
    """The port number a literal (or str(literal), or literal + i) gives, if in 1024-65535."""
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        v = node.value
        n = v if isinstance(v, int) else int(v) if isinstance(v, str) and v.isdigit() else None
        return n if n is not None and 1024 <= n <= 65535 else None
    if isinstance(node, ast.BinOp):
        return _number(node.left) or _number(node.right)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "str" and node.args):
        return _number(node.args[0])
    return None


def fixed_ports(path: str) -> list[str]:
    """Fixed port numbers a test listens on, as "file:line: what": in a function that starts
    something (or one whose result such a function uses, a config builder), or at module
    level in a file that starts something. Exempt: a "# fixed port: <why>" comment on the
    line, on the statement it is in, or in the comment lines right above that statement."""
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    if not _STARTS.search(src):
        return []
    tree, lines = ast.parse(src), src.splitlines()
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    defs = {n.name: n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    params = {name: [a.arg for a in f.args.posonlyargs + f.args.args] for name, f in defs.items()}
    direct = {name for name, f in defs.items() if _STARTS.search(ast.get_source_segment(src, f))}
    starting = set(direct)
    while True:  # ... and what calls those
        more = {name for name, f in defs.items() if name not in starting and any(
            isinstance(c, ast.Call) and getattr(c.func, "id", None) in starting
            for c in ast.walk(f))}
        if not more:
            break
        starting |= more
    feeding = {c.func.id for name in direct for c in ast.walk(defs[name])
               if isinstance(c, ast.Call) and getattr(c.func, "id", None) in defs
               and not isinstance(parent.get(c), ast.Expr)}
    constants = {n.targets[0].id: n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                 and _number(n.value)}
    hits = []

    def port_given(value, what):
        if _number(value):
            hits.append((value, f"{what} {_number(value)}"))
        for n in ast.walk(value):  # a constant used as the port: report its assignment
            if isinstance(n, ast.Name) and n.id in constants:
                hits.append((constants[n.id], f"{n.id} = {_number(constants[n.id].value)}"))

    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and _PORT_NAME.search(t.id) and _number(n.value):
                    hits.append((n, f"{t.id} = {_number(n.value)}"))
        elif isinstance(n, ast.Dict):
            keys = {k.value for k in n.keys if isinstance(k, ast.Constant)}
            outer = parent.get(n)
            network = bool(keys & _NETWORK_KEYS) or (isinstance(outer, ast.Dict) and any(
                v is n and isinstance(k, ast.Constant) and k.value in ("network", "admin_ui")
                for k, v in zip(outer.keys, outer.values)))
            for k, v in zip(n.keys, n.values):
                if (isinstance(k, ast.Constant) and k.value in _PORT_KEYS
                        and (network or k.value != "port")):
                    port_given(v, f"{k.value!r}:")
        elif isinstance(n, ast.Call):
            for kw in n.keywords:
                if kw.arg in _PORT_KEYS:
                    port_given(kw.value, f"{kw.arg}=")
            names = params.get(getattr(n.func, "id", None), [])
            for name, arg in zip(names, n.args):
                if "port" in name.lower():
                    port_given(arg, f"{n.func.id}({name}=)")
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = n.args.posonlyargs + n.args.args
            for a, d in zip(args[len(args) - len(n.args.defaults):], n.args.defaults):
                if "port" in a.arg.lower() and _number(d):
                    hits.append((d, f"def {n.name}({a.arg}={_number(d)})"))
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            for m in _LISTEN.finditer(n.value):
                if 1024 <= int(m.group(1)) <= 65535:
                    hits.append((n, m.group(0)))

    def listens(node):
        func = None
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func = node  # the outermost one
        return func is None or func.name in starting or func.name in feeding

    def explained(node):
        stmt = node
        while not isinstance(stmt, ast.stmt) and stmt in parent:
            stmt = parent[stmt]
        first = getattr(stmt, "lineno", node.lineno)
        span = lines[first - 1:node.lineno]
        i = first - 2
        while i >= 0 and lines[i].lstrip().startswith("#"):
            span.append(lines[i])
            i -= 1
        return any("# fixed port:" in ln for ln in span)

    name = os.path.basename(path)
    return sorted({f"{name}:{node.lineno}: {what}" for node, what in hits
                   if listens(node) and not explained(node)})


def test_no_fixed_listening_ports():
    """A fixed port in the ephemeral range (Linux 32768-60999, Windows 49152-65535) can still
    be held by an earlier test's closed client socket (TIME_WAIT): the bind then fails, even
    with SO_REUSEADDR; below it, another program may hold it (a database on 8086, say)."""
    found = [hit for _name, full in _py_files()
             for hit in fixed_ports(full)]
    assert not found, ("a test listens on a fixed port; use _server.free_port() / "
                       "free_udp_port() or port 0, or explain it with a '# fixed port: <why>' "
                       "comment:\n  " + "\n  ".join(found))
    # the check finds what it is meant to find
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    sample = os.path.join(d, "test_sample.py")
    with open(sample, "w", encoding="utf-8") as fh:
        fh.write('PORT = 47101\n'
                 'UI = 8085  # fixed port: the stub below only prints it\n'
                 'def start(dev, port):\n'
                 '    return sup.apply_mapping({"network": {"bind_ip": "127.0.0.1", "port": port}})\n'
                 'def config(n):\n'
                 '    return {"network": {"mode": "server", "port": 4000 + n}}\n'
                 'def test_a():\n'
                 '    start("/dev/x", 47303)\n'
                 '    start("/dev/y", PORT)\n'
                 '    Server(config(1))\n'
                 '    # fixed port: a stub peer reports it, nothing listens there\n'
                 '    peer = {"network": {"mode": "server",\n'
                 '                        "port": 4555}}\n'
                 'def test_b():\n'
                 '    return {"network": {"mode": "server", "port": 5000}}  # only validated\n')
    got = fixed_ports(sample)
    os.remove(sample)
    os.rmdir(d)
    assert got == ["test_sample.py:1: PORT = 47101", "test_sample.py:6: 'port': 4000",
                   "test_sample.py:8: start(port=) 47303"], got
    print("no test listens on a fixed port without saying why (free_port / port 0)  OK")


# a stand-in for run_all.py: round 1 passes, rounds 2 and 3 fail (serial/x.py in both), round
# 4 dies without its summary (the round's number counted in a file next to it)
_ROUNDS = """
import os, sys
count = os.path.join(os.path.dirname(os.path.abspath(__file__)), "count")
n = int(open(count).read()) + 1 if os.path.exists(count) else 1
open(count, "w").write(str(n))
print("args", sys.argv[1:])
if n == 1 or "--pass" in sys.argv:
    print("PASS  serial/x.py  (1.0s)\\n" + "-" * 40 + "\\n2 passed, 0 failed")
elif n in (2, 3):
    failed = ["serial/x.py", "web/y.py"] if n == 2 else ["serial/x.py"]
    print("FAIL  serial/x.py  (1.0s)\\n" + "-" * 40 + f"\\n{2 - len(failed)} passed, "
          f"{len(failed)} failed\\nFAILED: " + ", ".join(failed))
    sys.exit(1)
else:
    print("Traceback (most recent call last): the runner itself broke")
    sys.exit(3)
"""


def test_flake_hunt():
    d = tempfile.mkdtemp(prefix="s2n_harness_")
    try:
        fake = os.path.join(d, "fake_run_all.py")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(_ROUNDS)
        logs, summary = os.path.join(d, "logs"), os.path.join(d, "summary.md")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), \
                contextlib.redirect_stdout(out):
            code = flake_hunt.hunt(4, ["-j", "4"], logs, cmd=[sys.executable, fake])
        text = out.getvalue()
        assert code == 1, text
        for n in (1, 2, 3, 4):   # every round ran, its output shown as it came
            assert f"===== flake hunt: round {n} of 4 =====" in text, text
        assert sorted(os.listdir(logs)) == ["round-2.log", "round-3.log", "round-4.log"], \
            "the failing rounds' logs only"
        with open(os.path.join(logs, "round-2.log"), encoding="utf-8") as fh:
            log = fh.read()
        assert "args ['-j', '4']" in log and "FAILED: serial/x.py, web/y.py" in log, log
        with open(summary, encoding="utf-8") as fh:
            md = fh.read()
        assert md in text, "the same summary on stdout and in the job summary"
        assert md.startswith("### Flake hunt: 4 rounds of `tests/run_all.py -j 4`\n"), md
        assert re.search(r"(?m)^\| 1 \| passed \(2 files, \d+ s\) \|  \|$", md), md
        assert re.search(r"(?m)^\| 2 \| 2 of 2 files failed \(\d+ s\) \| `serial/x\.py`, "
                         r"`web/y\.py` \|$", md), md
        assert re.search(r"(?m)^\| 3 \| 1 of 2 files failed \(\d+ s\) \| `serial/x\.py` \|$", md)
        assert re.search(r"(?m)^\| 4 \| ended without its summary \(exit 3, \d+ s\): see its "
                         r"log \|  \|$", md), md
        assert "| `serial/x.py` | 2, 3 |\n| `web/y.py` | 2 |\n" in md, md
        assert md.endswith("\n3 of 4 rounds failed\n"), md
        # all rounds pass: exit 0, no log left, no summary file without GITHUB_STEP_SUMMARY
        shutil.rmtree(logs)
        os.remove(summary)
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), \
                contextlib.redirect_stdout(io.StringIO()) as quiet:
            code = flake_hunt.hunt(2, ["--pass"], logs, cmd=[sys.executable, fake])
        assert code == 0 and os.listdir(logs) == [] and not os.path.exists(summary), \
            quiet.getvalue()
        assert quiet.getvalue().rstrip().endswith("all 2 rounds passed"), quiet.getvalue()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert flake_hunt.options(["--socat", "-j", "4", "-v"]) == \
        (3, "flake-logs", ["--socat", "-j", "4", "-v"])
    assert flake_hunt.options(["--rounds", "2", "-j", "4", "--logs=out", "-v"]) == \
        (2, "out", ["-j", "4", "-v"])
    assert flake_hunt.options(["--rounds=5", "--logs", "x"]) == (5, "x", [])
    for bad in (["--rounds", "0"], ["--rounds", "x"], ["--rounds"], ["--logs"]):
        try:
            flake_hunt.options(bad)
        except SystemExit as e:
            assert str(e).startswith("flake_hunt.py: "), e
        else:
            raise AssertionError(f"{bad} accepted")
    with contextlib.redirect_stdout(io.StringIO()) as shown:
        try:
            flake_hunt.options(["-j", "4", "--help"])
        except SystemExit as e:
            assert e.code == 0, e
        else:
            raise AssertionError("--help went on to run_all")
    assert "tests/flake_hunt.py [--rounds N]" in shown.getvalue()
    print("flake_hunt: every round runs, the failing rounds' logs are kept, the summary names "
          "the files that failed in each round (and a round without its summary)  OK")


def test_coverage_helper_limits():
    from tests import coverage_run
    line = coverage_run.helper_hook("/hook", {"TMPDIR": "/t", "COVERAGE_PROCESS_START": "/p",
                                              "SER2NETWEB_COV_DATA": "/d"})
    assert line.startswith("import os, sys; ") and line.endswith("\n"), line
    assert f"sys.flags.isolated and exec(compile(open(os.path.join(_s2n[0], " \
        f"{coverage_run.HELPER_LIMITS!r})" in line, line
    if os.name != "posix":
        print("SKIP coverage_run's file size floor: no resource limits here")
        return
    import resource
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    floor = coverage_run.FSIZE_FLOOR
    if hard != resource.RLIM_INFINITY and hard < floor:
        print(f"SKIP coverage_run's file size floor: this process may write {hard} bytes")
        return
    probe = coverage_run._LIMITS_CODE + (
        "import json, resource, sys\n"
        f"sys.path.insert(0, {os.path.dirname(HERE)!r})\n"
        "from ser2netweb.can.decode import dbc\n"
        "print(json.dumps([dbc._limit('RLIMIT_FSIZE', 0), "
        "resource.getrlimit(resource.RLIMIT_FSIZE), dbc._limit('RLIMIT_CPU', 50, 1), "
        "resource.getrlimit(resource.RLIMIT_CPU)]))\n")
    res = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True,
                         timeout=60, check=False)
    assert res.returncode == 0, res.stderr[-2000:]
    fsize_ok, fsize, cpu_ok, cpu = json.loads(res.stdout)
    assert fsize_ok and fsize == [floor, floor], fsize
    assert cpu_ok and cpu[0] <= 50, "the other limits as the parser asks"
    print(f"coverage_run: a helper's file size limit of 0 becomes {floor >> 20} MB (room for "
          "coverage's data), in isolated processes only  OK")


if __name__ == "__main__":
    test_every_test_is_registered()
    test_timeout_kills_what_the_test_started()
    test_parallel_runs()
    test_ends_at_its_last_line()
    test_unnoticed_errors_are_named()
    test_what_a_file_left_running()
    test_sigterm_stops_the_running_tests()
    test_parallel_plan_and_jobs()
    test_port_claims()
    test_server_moves_off_a_taken_port()
    test_server_cleans_up_a_failed_start()
    test_a_server_that_hangs_at_its_stop()
    test_closed_helpers_serve_nobody()
    test_no_unread_server_pipes()
    test_skips_are_seen()
    test_no_fixed_listening_ports()
    test_ports_come_from_the_shared_helpers()
    test_paths_named_in_tests_exist()
    test_flake_hunt()
    test_coverage_helper_limits()
    print("\nPASS: the test harness (run_all, shared helpers)")
