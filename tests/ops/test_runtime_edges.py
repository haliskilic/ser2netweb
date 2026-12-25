"""Start-up and shutdown edges of ser2netweb/runtime.py that the server tests don't reach.

  * SER2NETWEB_PORT alone on a first run: the port picked at the console is overridden
    by the variable, and the start-up log says so;
  * a console with no usable stdin (none, closed, no descriptor) is no terminal;
  * a permission error in a container names the host folder mounted there;
  * a shutdown whose mappings don't stop in time: cut off with a log line; the traffic
    history is then closed on its own budget, and a close that fails or hangs is logged;
  * the Windows service's main(): an unexpected error is reported (the event log entry)
    and raised again; the one-line exits too;
  * a ready hook that fails is logged and the others still run; systemd gets READY=1
    with the mapping count (POSIX: a stand-in $NOTIFY_SOCKET);
  * main(): Ctrl+C while serving ends with exit code 0 and releases the data directory.

Run: python3 tests/ops/test_runtime_edges.py
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import shutil
import socket
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import datalock, runtime
from ser2netweb.config import AdminUI

TMP = os.environ.get("TMPDIR") or None


@contextlib.contextmanager
def env(**values):
    old = {k: os.environ.get(k) for k in values}
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


NO_BIND = dict(SER2NETWEB_BIND_IP=None, SER2NET_BIND_IP=None, SER2NET_PORT=None)


def test_port_variable_wins_over_the_console_choice():
    data = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
    path = os.path.join(data, "config.json")
    asked = []

    def console_choice(admin, notes):  # the operator picks 127.0.0.1:8181 at the console
        asked.append((admin.bind_ip, admin.port))
        return "127.0.0.1", 8181

    try:
        with env(SER2NETWEB_PORT="9393", **NO_BIND), \
                patched(runtime.console, "choose_admin_bind", console_choice):
            _store, cfg = runtime.prepare_config(path)
        assert asked == [("127.0.0.1", 9393)], asked  # (the variable already applied)
        assert (cfg.admin_ui.bind_ip, cfg.admin_ui.port) == ("127.0.0.1", 9393), cfg.admin_ui
        warn = [n for n in cfg.load_notes if "wins over the port chosen" in n]
        assert warn == ["WARNING: SER2NETWEB_PORT sets the admin UI's port (9393) and wins over "
                        "the port chosen (8181) at every start"], cfg.load_notes
        # the same choice as the variable: no warning
        with env(SER2NETWEB_PORT="9393", **NO_BIND), \
                patched(runtime.console, "choose_admin_bind", lambda a, n: ("127.0.0.1", 9393)):
            _store, cfg = runtime.prepare_config(path, reconfigure=True)
        assert not [n for n in cfg.load_notes if "wins over" in n], cfg.load_notes
    finally:
        shutil.rmtree(data, ignore_errors=True)
    print("SER2NETWEB_PORT alone at a first run / --reconfigure: it wins over the console's "
          "port, with a warning  OK")


def test_config_that_cannot_be_read_or_kept():
    data = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
    try:
        path = os.path.join(data, "config.json")

        def write(text):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        for bad in ('{"mappings": [{"name": "m", "options": {"idle_timeout_s": %s}}]}' % ("9" * 401),
                    '{"later": ' + "[" * 200000 + "]" * 200000 + "}"):
            write(bad)
            try:   # (how deep the parser goes depends on the Python version)
                with env(SER2NETWEB_BIND_IP="127.0.0.1"):
                    runtime.prepare_config(path)
            except SystemExit as e:
                assert "is not a valid configuration" in str(e.code), str(e.code)[:200]
        write('{"mappings": [{"id": "aa1", "name": "pump \\ud83d"}]}')
        with env(SER2NETWEB_BIND_IP="127.0.0.1", SER2NETWEB_PORT="9393"):
            _store, cfg = runtime.prepare_config(path)
        assert cfg.admin_ui.port == 9393 and cfg.mappings[0].id == "aa1"
        # (loading puts U+FFFD in the place of what can't be stored, so the file is updated)
        note = [n for n in cfg.load_notes if "can't be stored" in n]
        assert len(note) == 1 and "mappings[0].name" in note[0], cfg.load_notes
        assert cfg.mappings[0].name == "pump \ufffd", cfg.mappings[0].name
        note[0].encode()
    finally:
        shutil.rmtree(data, ignore_errors=True)
    print("config.json with a number too large or nested too deeply: one line; with text that "
          "can't be stored: a warning, and the start goes on  OK")


def test_stdin_that_is_no_terminal():
    class NoFileno:
        def fileno(self):
            raise ValueError("I/O operation on closed file")

    for stdin in (None, object(), NoFileno(), io.StringIO("typed")):
        with patched(sys, "stdin", stdin):
            assert runtime._stdin_is_terminal() is False, stdin
    print("stdin none / without a descriptor / closed / in memory: no terminal  OK")


def test_permission_hint_in_a_container():
    if os.name != "posix" or sys.platform == "win32":
        print("SKIP: owners and modes are POSIX only")
        return
    real_exists = os.path.exists

    def exists(p):
        return True if p in ("/.dockerenv", "/run/.containerenv") else real_exists(p)

    data = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
    try:
        target = os.path.join(data, "config.json")
        err = PermissionError(13, "Permission denied", target)
        with patched(runtime.os.path, "exists", exists):
            text = runtime._os_error(err, data)
        me = f"{os.getuid()}:{os.getgid()}"
        assert text.startswith(f"{target}: Permission denied — its folder belongs to "), text
        assert text.endswith(f"give the data directory to that account: sudo chown -R {me} "
                             f"{data} (in a container: on the host folder mounted there)"), text
        # outside a container: no such remark; without a data directory: read access
        with patched(runtime.os.path, "exists", lambda p: False if p in (
                "/.dockerenv", "/run/.containerenv") else real_exists(p)):
            assert "in a container" not in runtime._os_error(err, data)
        assert runtime._os_error(err, None).endswith(
            f"and ser2netweb runs as {me}: make it readable for that account"), \
            runtime._os_error(err, None)
        two = PermissionError(13, "Permission denied", target, None, target + ".new")
        assert runtime._os_error(two, None).startswith(f"{target} -> {target}.new: ")
    finally:
        shutil.rmtree(data, ignore_errors=True)
    print("permission error: owner, mode, the fix; in a container the host folder  OK")


class _History:
    def __init__(self, mode):
        self.mode = mode
        self.closed_with = None

    async def close(self, budget):
        self.closed_with = budget
        if self.mode == "fails":
            raise RuntimeError("segment index unwritable")
        if self.mode == "hangs":
            await asyncio.sleep(3600)


def _stuck_state(history=None, bootenv_budget=None):
    lines: list[str] = []

    async def stop_engine():
        await asyncio.sleep(3600)

    st = types.SimpleNamespace(stop_engine=stop_engine, log=lines.append, history=history)
    if bootenv_budget is not None:
        st.bootenv = types.SimpleNamespace(save_wait_budget=lambda: bootenv_budget)
    return st, lines


def test_shutdown_cut_off():
    with patched(runtime, "SHUTDOWN_ENGINE_TIMEOUT_S", 0.1), \
            patched(runtime, "SHUTDOWN_HISTORY_TIMEOUT_S", 1.3):
        # no history: one line, the limit it waited
        st, lines = _stuck_state()
        t0 = time.monotonic()
        asyncio.run(runtime.stop_engine(st))
        assert time.monotonic() - t0 < 2, "stop_engine waited past its limit"
        assert lines == ["shutting down: still not done after 0.1 s, exiting anyway"], lines

        # the bootloader environment's save wait comes on top of the limit
        st, lines = _stuck_state(bootenv_budget=0.15)
        asyncio.run(runtime.stop_engine(st))
        assert lines == ["shutting down: still not done after 0.25 s, exiting anyway"], lines

        # the history closes on its own budget (its timeout less a second)
        hist = _History("ok")
        st, lines = _stuck_state(hist)
        asyncio.run(runtime.stop_engine(st))
        assert abs(hist.closed_with - 0.3) < 1e-9, hist.closed_with
        assert len(lines) == 1, lines

        # a close that fails: logged with the error
        st, lines = _stuck_state(_History("fails"))
        asyncio.run(runtime.stop_engine(st))
        assert lines[1] == ("shutting down: the traffic history was not closed cleanly "
                            "(RuntimeError('segment index unwritable'))"), lines

        # a close that hangs: given up after its timeout, logged
        st, lines = _stuck_state(_History("hangs"))
        t0 = time.monotonic()
        asyncio.run(runtime.stop_engine(st))
        took = time.monotonic() - t0
        assert 1.2 < took < 5, took
        assert lines[1].startswith("shutting down: the traffic history was not closed "
                                   "cleanly (TimeoutError"), lines

    # a stop that finishes in time: nothing logged
    done = types.SimpleNamespace(log=lambda s: (_ for _ in ()).throw(AssertionError(s)))

    async def quick():
        return None

    done.stop_engine = quick
    asyncio.run(runtime.stop_engine(done))
    print("shutdown: cut off after its limit (+ bootenv budget); history closed on its own "
          "budget, a failing / hanging close logged  OK")


def test_service_main_reports_errors():
    events: list[tuple] = []
    old = (runtime._as_service, runtime._service_name)

    def boom(config_path, reconfigure=False):
        raise RuntimeError("serial driver crashed")

    def exits(code):
        def main(config_path, reconfigure=False):
            raise SystemExit(code)
        return main

    data = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
    path = os.path.join(data, "config.json")
    try:
        with patched(runtime, "service_stopped_event", lambda *a: events.append(a)):
            with patched(runtime, "main", boom):
                try:
                    runtime.service_main(path, name="s2n-test")
                    raise AssertionError("the error was swallowed")
                except RuntimeError as e:
                    assert str(e) == "serial driver crashed"
            assert events == [("s2n-test", path, "RuntimeError: serial driver crashed")], events
            assert (runtime._as_service, runtime._service_name) == (True, "s2n-test")

            events.clear()
            for code, want in ((3, "exit code 3"), (0, None), (None, None),
                               ("ser2netweb: broken config", "ser2netweb: broken config")):
                with patched(runtime, "main", exits(code)):
                    try:
                        runtime.service_main(path, name="s2n-test")
                    except SystemExit as e:
                        assert e.code == code
                got = events.pop() if events else None
                assert (got[2] if got else None) == want, (code, got)
            with open(os.path.join(data, "all.log"), encoding="utf-8") as fh:
                assert fh.read().rstrip().endswith(" ser2netweb: broken config")
        if os.name != "nt":  # (no event log off Windows: the report says it was not written)
            assert runtime.service_stopped_event("s2n-test", path, "why") is False
    finally:
        runtime._as_service, runtime._service_name = old
        shutil.rmtree(data, ignore_errors=True)
    print("service main(): an error is reported and raised; exit codes reported, 0 not  OK")


def test_ready_hooks_and_notify():
    lines: list[str] = []
    st = types.SimpleNamespace(
        supervisor=types.SimpleNamespace(all_status=lambda: {
            "a": {"state": "running"}, "b": {"state": "stopped"}, "c": {"state": "running"}}),
        config=types.SimpleNamespace(admin_ui=AdminUI(bind_ip="127.0.0.1", port=8099),
                                     mappings=[1, 2, 3]),
        can=types.SimpleNamespace(running_text=lambda: ""),
        log=lines.append)
    called: list[str] = []

    def bad():
        called.append("bad")
        raise OSError("service control manager gone")

    runtime.when_ready(bad)
    runtime.when_ready(lambda: called.append("good"))
    sock = None
    addr = None
    if hasattr(socket, "AF_UNIX") and sys.platform != "win32":
        d = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
        addr = os.path.join(d, "notify")
        if len(addr) < 100:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.bind(addr)
            sock.settimeout(5)
    try:
        with env(NOTIFY_SOCKET=addr if sock else None):
            runtime._announce_ready(st)
            assert called == ["bad", "good"], called
            assert lines == ["WARNING: could not report that ser2netweb is ready: service "
                             "control manager gone"], lines
            if sock:
                msg = sock.recv(4096).decode()
                assert msg == ("READY=1\nSTATUS=2 of 3 mapping(s) running, admin UI on "
                               "127.0.0.1:8099"), msg
            # the hooks run once: a second announcement (the UI listens now) calls none
            runtime._announce_ready(st, "")
            assert called == ["bad", "good"] and len(lines) == 1
            if sock:
                assert sock.recv(4096).startswith(b"READY=1\n")
            runtime._announce_ready(st, "[Errno 98] address already in use")
            if sock:
                msg = sock.recv(4096).decode()
                assert msg.endswith("admin UI not listening yet ([Errno 98] address already "
                                    "in use), trying again"), msg
        if not sock:
            print("SKIP: READY=1 to a stand-in NOTIFY_SOCKET (no AF_UNIX datagrams here)")
    finally:
        if sock:
            sock.close()
            shutil.rmtree(os.path.dirname(addr), ignore_errors=True)
    print("ready: a failing hook is logged, the others run, once; READY=1 with the counts  OK")


def test_main_ctrl_c_exits_cleanly():
    data = tempfile.mkdtemp(prefix="s2n_rt_", dir=TMP)
    path = os.path.join(data, "config.json")
    served = []

    async def serve(store, config, loop_note=""):
        served.append((config.admin_ui.port, datalock.holds(data)))
        raise KeyboardInterrupt

    try:
        with env(SER2NETWEB_BIND_IP="127.0.0.1", SER2NETWEB_PORT="8097"), \
                patched(runtime, "_serve", serve):
            assert runtime.main(path) == 0
        assert served == [(8097, True)], served  # served while holding the lock
        assert os.path.isfile(path)
        # the data directory's lock was released: nobody holds it any more
        assert not datalock.holds(data) and datalock.holder(data) is None
    finally:
        shutil.rmtree(data, ignore_errors=True)
    print("main(): Ctrl+C while serving -> exit code 0, the data directory released  OK")


def main():
    test_port_variable_wins_over_the_console_choice()
    test_config_that_cannot_be_read_or_kept()
    test_stdin_that_is_no_terminal()
    test_permission_hint_in_a_container()
    test_shutdown_cut_off()
    test_service_main_reports_errors()
    test_ready_hooks_and_notify()
    test_main_ctrl_c_exits_cleanly()
    print("\nPASS: runtime start-up and shutdown edges")


if __name__ == "__main__":
    main()
