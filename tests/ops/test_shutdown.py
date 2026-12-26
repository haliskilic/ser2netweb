"""A stop has an overall time limit, and a stop asked for during start-up is kept.

  - Supervisor.stop_all() stops the runners side by side, for at most STOP_ALL_TIMEOUT_S:
    a runner that hangs (a device, broker or client that stopped answering) is logged by
    name and left to finish, the others are stopped meanwhile, not one after another;
  - runtime.stop_engine() gives the whole engine stop at most SHUTDOWN_ENGINE_TIMEOUT_S
    and says so when it cuts it off;
  - the admin UI's uvicorn gets timeout_graceful_shutdown (a response still under way, a
    large trace download, can't hold up the stop);
  - a job that still blocks a worker thread once everything is stopped (a DNS lookup) is
    logged and left behind: the process ends without it, with main()'s exit code; an
    update's installation (pip) in such a thread is waited for to its end;
  - POSIX: a SIGTERM that arrives while the engine is still starting (docker stop in the
    first seconds; Python is PID 1 in the container) is not lost and does not kill the
    process: the admin UI is not started, the mappings are stopped, it exits with 0;
  - POSIX: an assistant's call that waits for a person's answer when the stop comes is told
    so before its connection ends;
  - the service managers wait for the longest stop before they kill it: docker-compose.yml's
    stop_grace_period (and DOCKER.md's --stop-timeout), every server unit's TimeoutStopSec,
    the snap's stop-timeout, the OpenRC scripts' retry and the Homebrew service's
    stop_timeout (the HTTP stop, the engine, a saveenv answer and the power-on requests'
    tail of the bootloader environment); FreeBSD's and MacPorts' recipes name their limits.
The servers run in child processes on 127.0.0.1.

Run: python3 tests/ops/test_shutdown.py
"""
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT, Server, free_port

from ser2netweb import runtime
from ser2netweb.engine import supervisor
from ser2netweb.engine.supervisor import Supervisor
from ser2netweb.web.auth import hash_password, hash_token


class FakeRunner:
    def __init__(self, name, takes):
        self.mapping = type("M", (), {"name": name})()
        self.takes = takes
        self.stopped = False

    async def stop(self):
        await asyncio.sleep(self.takes)
        self.stopped = True


async def _stop_all():
    lines = []
    sup = Supervisor(logger=lines.append)
    runners = [FakeRunner(f"m{i}", 0.3) for i in range(5)] + [FakeRunner("stuck", 60)]
    sup._runners = {r.mapping.name: r for r in runners}
    with mock.patch.object(supervisor, "STOP_ALL_TIMEOUT_S", 1.0):
        t0 = time.monotonic()
        await sup.stop_all()
        took = time.monotonic() - t0
    assert 0.9 < took < 1.6, f"stop_all took {took:.1f} s"
    assert all(r.stopped for r in runners[:5]), "the other runners must stop meanwhile"
    assert lines == ["stopping: 1 mapping(s) did not stop within 1 s, left to finish on "
                     "their own: stuck"], lines
    assert not sup._runners and len(sup._stopping) == 1
    for task in list(sup._stopping):
        task.cancel()
    await asyncio.sleep(0)

    sup._runners = {f"q{i}": FakeRunner(f"q{i}", 0.3) for i in range(6)}
    t0 = time.monotonic()
    await sup.stop_all()
    took = time.monotonic() - t0
    assert took < 0.9, f"six runners of 0.3 s each took {took:.1f} s: not side by side"
    print(f"stop_all: runners stop side by side; one that hangs is logged and left after "
          f"the timeout ({took:.2f} s for six)  OK")


def test_stop_all():
    asyncio.run(_stop_all())
    asyncio.run(_after_a_late_stop())


async def _after_a_late_stop():
    """A mapping whose stop outlives stop_all's limit holds its turn (Supervisor._turn)
    until it ends; the start_all that follows (an import, a restore) starts the others at
    once and that one in the background when its stop has ended, and a removal of one that
    is gone doesn't wait for it either."""
    from ser2netweb.config import AppConfig
    from ser2netweb.engine.bridge import RunnerStatus
    started, lines = [], []

    class Startable:
        def __init__(self, mapping):
            self.mapping, self.status = mapping, RunnerStatus()

        async def start(self):
            started.append(self.mapping.name)

        async def stop(self):
            pass

    cfg = AppConfig.from_dict({"mappings": [
        {"id": f"{n}00000001", "name": n, "serial": {"port": f"/dev/ser2net-{n}"}}
        for n in ("stuck", "other")]})
    sup = Supervisor(logger=lines.append, lookup=cfg.get_mapping)
    sup._runners = {"stuck00000001": FakeRunner("stuck", 1.2),
                    "gone000000001": FakeRunner("gone", 1.2)}
    with mock.patch.object(supervisor, "STOP_ALL_TIMEOUT_S", 0.3), \
            mock.patch.object(supervisor, "_build_runner", lambda m, _log, _dir, _state=None: Startable(m)):
        await sup.stop_all()
        t0 = time.monotonic()
        await sup.start_all(cfg)
        await sup.remove_mapping("gone000000001")
        took = time.monotonic() - t0
        assert took < 0.5 and started == ["other"], (took, started)
        await asyncio.sleep(1.5)
        assert started == ["other", "stuck"], started
        assert not sup._late and sup.get_runner("stuck00000001") is not None
    print(f"after a stop that outlived the limit: the others start at once ({took:.2f} s), "
          "that one once its stop has ended; a removal doesn't wait  OK")


async def _engine_budget():
    lines = []

    class State:
        def log(self, msg):
            lines.append(msg)

        async def stop_engine(self):
            await asyncio.sleep(60)

    with mock.patch.object(runtime, "SHUTDOWN_ENGINE_TIMEOUT_S", 0.3):
        t0 = time.monotonic()
        await runtime.stop_engine(State())
        took = time.monotonic() - t0
    assert took < 1.0, took
    assert lines == ["shutting down: still not done after 0.3 s, exiting anyway"], lines
    print("the engine stop is cut off after its budget, with a log line  OK")


def test_engine_budget():
    asyncio.run(_engine_budget())


CHILD = textwrap.dedent("""
    import asyncio, os, signal, sys, threading, time
    sys.path.insert(0, {root!r})
    sys.path.insert(0, os.path.join({root!r}, "lib"))
    import uvicorn
    from ser2netweb import runtime, state

    seen = {{}}
    real_start, real_serve = state.AppState.start_engine, uvicorn.Server.serve
    mode = sys.argv[2]

    async def slow_start(self):
        if mode == "sigterm":  # the stop arrives while the engine is still starting
            threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
            await asyncio.sleep(1.5)
        await real_start(self)

        if mode == "worker":  # a job of the default pool that takes long (a DNS lookup)
            busy = threading.Event()
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, lambda: (busy.set(), time.sleep(45)))
            await loop.run_in_executor(None, busy.wait)
            threading.Timer(0.1, runtime.request_shutdown).start()
        if mode == "install":
            # an update being installed and one taken back, next to a job that takes long
            from ser2netweb.updates import install
            from ser2netweb.updates.install import pip
            both = threading.Barrier(3)

            def job(name):
                both.wait(20)
                rc = pip._run([sys.executable, "-c", "import time; time.sleep(6)"], 60)[0]
                time.sleep(0.5)   # (what they do after pip)
                print(name, "DONE", rc, flush=True)

            class Installer(install.Installer):
                def begin(self, data_dir, request):
                    job("INSTALL")

                def roll_back(self, data_dir, pending):
                    job("BACK")

            async def staged(version, mine=False):
                return {{"state": "available"}}
            up, loop = self.updates, asyncio.get_running_loop()
            loop.run_in_executor(None, time.sleep, 45)
            install.installer_for = lambda state: Installer("pip")
            up._installer, up._staged_for = Installer("pip"), staged
            up._hand_over = lambda *a: {{"id": "0" * 16, "from": "1.0.0", "requested_at": 0}}
            up._work = asyncio.ensure_future(up._install_now("9.9.9", "admin", "", False, False))
            up._later(up._pip_back({{"id": "1" * 16, "from": "1.0.0", "to": "9.9.8"}}, "test"),
                      "back")
            await loop.run_in_executor(None, both.wait, 20)
            threading.Timer(0.1, runtime.request_shutdown).start()

    async def serve(self, *a, **k):
        seen["timeout"] = self.config.timeout_graceful_shutdown
        if mode == "config":
            return
        return await real_serve(self, *a, **k)

    state.AppState.start_engine = slow_start
    uvicorn.Server.serve = serve
    rc = runtime.main(sys.argv[1])
    print("RC", rc, "SERVED", seen.get("timeout", "never"), flush=True)
""")


def _run_child(mode):
    work = tempfile.mkdtemp(prefix="s2n_shutdown_")
    try:
        data = os.path.join(work, "data")
        os.makedirs(data)
        cfg = {"admin_ui": {"bind_ip": "127.0.0.1", "port": free_port()},
               "users": [{"username": "admin", "password_hash": hash_password("pw-123456"),
                          "role": "admin", "pwd_version": 1}],
               "mappings": [{"name": "early", "serial": {"port": "/dev/ttyNOPE0"},
                             "network": {"mode": "server", "protocol": "raw",
                                         "bind_ip": "127.0.0.1", "port": free_port()}}]}
        with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        script = os.path.join(work, "child.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(CHILD.format(root=ROOT))
        t0 = time.monotonic()
        out = subprocess.run([sys.executable, script, os.path.join(data, "config.json"), mode],
                             capture_output=True, text=True, timeout=60)
        took = time.monotonic() - t0
        with open(os.path.join(data, "all.log"), encoding="utf-8") as fh:
            log = fh.read()
        return out, took, log
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_blocked_worker_is_left():
    out, took, log = _run_child("worker")
    assert out.returncode == 0, (out.returncode, out.stderr[-500:])
    assert took < 30, f"the stop waited for the worker: {took:.0f} s"
    assert "RC 0" in out.stdout, out.stdout + out.stderr   # (main() returned: its caller goes on)
    assert "1 worker thread(s) still busy after 1 s, ending without them: ser2netweb_" in log, log
    print(f"a job that blocks a worker thread is named and left behind ({took:.1f} s)  OK")


def test_installation_is_finished():
    out, took, log = _run_child("install")
    # (what the service says of it is in the log: one that never began)
    assert out.returncode == 0, "\n".join((str(out.returncode), out.stderr[-300:], log[-1500:]))
    # (both before main() returned, which releases the data folder)
    done, _sep, _rest = out.stdout.partition("RC 0")
    assert "INSTALL DONE 0" in done and "BACK DONE 0" in done, out.stdout + out.stderr
    assert "waiting for an update's installation to end" in log, log[-2000:]
    assert "1 worker thread(s) still busy after 1 s, ending without them: ser2netweb_" in log, log
    assert took < 40, f"the stop waited for the other worker: {took:.0f} s"
    print(f"an update being installed is finished before the process ends, the other job "
          f"left behind ({took:.1f} s)  OK")


def test_service_managers_wait_long_enough():
    from ser2netweb.bootenv import power, service
    # the longest a stop takes (runtime's comment), with a margin to the service managers'
    # limits (#222: 179 s against 180 s before)
    longest = (runtime.SHUTDOWN_HTTP_TIMEOUT_S + runtime.SHUTDOWN_ENGINE_TIMEOUT_S
               + service.STOP_SAVE_S + power.STOP_MAX_S + runtime.SHUTDOWN_HISTORY_TIMEOUT_S
               + runtime.WORKER_GRACE_S)
    assert longest <= 170, longest
    longest += runtime.SHUTDOWN_MARGIN_S

    def read(*parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
            return fh.read()
    grace = re.search(r"(?m)^\s*stop_grace_period:\s*(\d+)s\s*$", read("docker-compose.yml"))
    assert grace and int(grace.group(1)) >= longest, (grace, longest)
    docker = read("docs", "DOCKER.md")
    for said in re.findall(r"--stop-timeout (\d+)", docker) + re.findall(r"stop -t (\d+)",
                                                                         docker):
        assert int(said) >= longest, (said, longest)
    units = [u for u in glob.glob(os.path.join(ROOT, "packaging", "systemd", "ser2netweb*.service"))
             if not re.search(r"-(helper|update)", os.path.basename(u))]
    # (not the AUR's: make_pkgbuild.py makes it from the last release's unit at a release)
    units += [u for u in glob.glob(os.path.join(ROOT, "packaging", "**", "ser2netweb.service"),
                                   recursive=True)
              if os.sep + "aur" + os.sep not in u and u not in units]
    assert len(units) >= 8, units
    for unit in units:
        found = re.findall(r"(?m)^TimeoutStopSec=(\d+)$", read(unit))
        assert found and int(found[-1]) >= longest, (unit, found, longest)
    # (root's updater waits for a restart, which has the unit's whole stop in it)
    if sys.platform.startswith("linux"):
        from ser2netweb.updates.install import linux
        stop = re.findall(r"(?m)^TimeoutStopSec=(\d+)$", read(
            "packaging", "systemd", "ser2netweb-standalone.service"))
        assert linux.SYSTEMCTL_TIMEOUT_S >= int(stop[-1]) + 30, linux.SYSTEMCTL_TIMEOUT_S
    nix = re.search(r"TimeoutStopSec = (\d+);", read("packaging", "nix", "module.nix"))
    assert nix and int(nix.group(1)) >= longest
    snap = re.search(r"(?m)^\s*stop-timeout:\s*(\d+)s\b", read("snap", "snapcraft.yaml"))
    assert snap and int(snap.group(1)) >= longest, snap
    # OpenRC (Alpine's supervise-daemon, Gentoo's start-stop-daemon; its default is 5 s)
    for initd in (("packaging", "alpine", "ser2netweb", "ser2netweb.initd"),
                  ("packaging", "gentoo", "net-misc", "ser2netweb", "files", "ser2netweb.initd")):
        retry = re.search(r'(?m)^retry="TERM/(\d+)/KILL/\d+"$', read(*initd))
        assert retry and int(retry.group(1)) >= longest, (initd, retry)
    # the Homebrew formula's service (launchd's ExitTimeOut, systemd's TimeoutStopSec)
    brew = re.search(r"(?m)^    stop_timeout (\d+)$", read("packaging", "homebrew", "make_formula.py"))
    assert brew and int(brew.group(1)) >= longest, brew
    from ser2netweb import winservice   # (--install-service / --uninstall-service, an update)
    assert winservice.STOP_TIMEOUT_S >= longest, (winservice.STOP_TIMEOUT_S, longest)
    # where the service manager can't be told (FreeBSD's shutdown, MacPorts' daemondo), the
    # recipe says what limits a stop
    assert "rcshutdown_timeout" in read("packaging", "freebsd", "net", "ser2netweb", "files",
                                        "pkg-message.in")
    assert "A stop gets 20 s" in read("packaging", "macports", "net", "ser2netweb", "Portfile")
    print(f"docker-compose.yml, DOCKER.md, {len(units)} systemd units, the NixOS module, the "
          f"snap, the OpenRC scripts and the Homebrew service wait at least {longest:g} s "
          "before they kill a stop; FreeBSD and MacPorts say what limits it  OK")


def test_uvicorn_graceful_timeout():
    out, _took, _log = _run_child("config")
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"RC 0 SERVED {runtime.SHUTDOWN_HTTP_TIMEOUT_S}" in out.stdout, out.stdout + out.stderr
    print(f"the admin UI's uvicorn gets timeout_graceful_shutdown="
          f"{runtime.SHUTDOWN_HTTP_TIMEOUT_S}  OK")


def test_sigterm_while_starting():
    if os.name != "posix":
        print("SKIP (part): stop signals during start-up are POSIX only (the Windows "
              "service stops through request_shutdown)")
        return
    out, took, log = _run_child("sigterm")
    assert out.returncode == 0, (out.returncode, out.stdout, out.stderr)
    assert "RC 0 SERVED never" in out.stdout, out.stdout
    assert "stop requested while starting — the admin UI is not started" in log, log[-2000:]
    assert "shutting down — stopping all mappings" in log and "[early] stopped" in log, \
        log[-2000:]
    assert took < 20, took
    print(f"SIGTERM while the engine starts: kept, the admin UI not started, the mappings "
          f"stopped, exit 0 ({took:.1f} s)  OK")


def test_stop_answers_waiting_calls():
    if os.name != "posix":
        print("SKIP (part): a stop by a signal is POSIX only")
        return
    token, got = "s2n_" + "a" * 40, []
    server = Server({
        "mappings": [{"id": "aa11", "name": "Board", "enabled": True, "kind": "net",
                      "serial": {"port": "/dev/nothing-here"},
                      "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}}],
        "users": [{"username": "op", "password_hash": "x", "role": "operator"}],
        "assistant_tokens": [{"id": "ab" * 8, "name": "rig", "sha256": hash_token(token),
                           "created": time.time(), "lines": ["m-aa11"],
                           "rights": {"read": "free", "send": "ask"}}]}).start()
    try:
        def ask():
            request = urllib.request.Request(
                f"{server.base}/api/v1/mappings/aa11/exchange", method="POST",
                data=json.dumps({"text": "id"}).encode(), headers={
                    "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=30) as r:
                    got.append((r.status, r.read()))
            except urllib.error.HTTPError as e:
                got.append((e.code, json.loads(e.read())))
            except OSError as e:
                got.append((0, repr(e)))
        waiter = threading.Thread(target=ask)
        waiter.start()
        waiter.join(1.5)
        assert waiter.is_alive(), (got, server.output()[-1500:])
        began = time.monotonic()
        server.proc.terminate()
        waiter.join(20)
        took = time.monotonic() - began
        assert got and got[0][0] == 403 and "stopping" in got[0][1]["detail"], got
        assert took < runtime.SHUTDOWN_HTTP_TIMEOUT_S, took
        assert server.proc.wait(30) == 0
    finally:
        server.stop()
    print(f"a stop tells an assistant's call that waits ({took:.1f} s)  OK")


if __name__ == "__main__":
    test_stop_all()
    test_engine_budget()
    test_service_managers_wait_long_enough()
    test_uvicorn_graceful_timeout()
    test_sigterm_while_starting()
    test_stop_answers_waiting_calls()
    test_blocked_worker_is_left()
    test_installation_is_finished()
    print("\nPASS: the stop has an overall time limit; a stop during start-up is kept")
