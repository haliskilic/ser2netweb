"""The privileged helper's service edges (ser2netweb/helper/daemon.py), next to
tests/can/test_can_helper.py's ops and client:

  * off Linux the helper's modules refuse to load (ImportError; `python -m
    ser2netweb.helper` exits with the reason);
  * programs: looked up only in the system folders (never one that isn't executable),
    run without a shell in the C locale with PATH set to those folders; a program that
    hangs is stopped after its time (124), a missing one is 127, a program left running
    (ethtool --identify) has its message read;
  * what ip / ethtool print maps to the error codes ("busy" included), a link without
    CAN details is not a CAN interface, a missing ip is "not_supported";
  * the allow-list: a symlink (O_NOFOLLOW) or a device file allows nothing, with the
    reason; the USB serial of an adapter without one (or an unreadable one) is "";
  * the socket: a missing folder is made (0750, the socket's group) and the socket gets
    that group; a path that is something else is refused; a listener that fails ends
    serve_forever with the error and removes the socket; stop() and close() after the
    socket is gone are quiet;
  * connections: past MAX_CLIENTS the helper answers "busy"; one that says nothing for
    IDLE_TIMEOUT is closed;
  * requests: an op reserved for a later release is "not_supported", an op that fails
    unexpectedly answers "failed" with the error (and logs its traceback), the helper
    keeps serving; can.identify that ends at once with success answers ok;
  * the command line: no such account / group, not root, no ip, a socket path it can't
    use: each said, exit code 1.

Run: python3 tests/ops/test_helper_service.py   (Linux; binds only Unix sockets)
"""
import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

HELPER_DIR = os.path.join(ROOT, "ser2netweb", "helper")


@contextlib.contextmanager
def patched(obj, **values):
    old = {k: getattr(obj, k) for k in values}
    for k, v in values.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


def test_refuses_to_load_off_linux():
    """Each module checks the platform before anything else (no import of a POSIX-only
    module is tried); this runs on every system."""
    for name, exc in (("daemon.py", ImportError), ("usb.py", ImportError),
                      ("__main__.py", SystemExit)):
        spec = importlib.util.spec_from_file_location(f"_s2n_offlinux_{name[:-3]}",
                                                      os.path.join(HELPER_DIR, name))
        mod = importlib.util.module_from_spec(spec)
        with patched(sys, platform="win32"):
            try:
                spec.loader.exec_module(mod)
            except exc as e:
                assert str(e) == "the ser2netweb helper is a Linux service", (name, e)
            else:
                raise AssertionError(f"{name} loaded off Linux")
    print("off Linux: daemon / usb refuse to import, python -m ser2netweb.helper exits  OK")


if not sys.platform.startswith("linux"):
    test_refuses_to_load_off_linux()
    print("SKIP the helper's service: a Linux service")
    print("\nPASS: helper service (Linux parts skipped)")
    raise SystemExit(0)

from ser2netweb.helper import daemon  # (Linux only)

UID = os.getuid()
TMP = tempfile.mkdtemp(prefix="s2n_hsvc_")
PEER = daemon.Peer(4321, UID, os.getgid())


class FakeProc:
    def __init__(self, rc, err=""):
        self.rc, self.stderr = rc, io.StringIO(err)

    def wait(self, timeout=None):
        return self.rc

    def poll(self):
        return self.rc


class FakeRunner:
    """ip / ethtool: reply(argv) -> (rc, out, err), or raises what it returns as an
    exception."""

    def __init__(self, reply):
        self.reply, self.calls, self.procs = reply, [], []

    def run(self, argv, timeout=20):
        self.calls.append(argv)
        result = self.reply(argv)
        if isinstance(result, BaseException):
            raise result
        return result

    def spawn(self, argv):
        self.calls.append(argv)
        return self.procs.pop(0)


def can0_link(argv):
    if argv[1:3] == ["-details", "-json"]:
        return 0, json.dumps([{"ifname": argv[-1], "linkinfo": {
            "info_kind": "can", "info_data": {"state": "ERROR-ACTIVE", "restart_ms": 0}}}]), ""
    return 0, "", ""


def write_allow(data, name="helper.json"):
    path = os.path.join(TMP, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data))
    os.chmod(path, 0o644)
    return path


def helper(runner=None, ip="/fake/ip", ethtool="/fake/ethtool", **kw):
    logs = []
    h = daemon.Helper(os.path.join(TMP, "unused.sock"), write_allow({"can": [{"interface": "can0"}]}),
                      allowed_uids=(UID,), owner=UID, runner=runner or FakeRunner(can0_link),
                      log=logs.append, ip=ip, ethtool=ethtool, **kw)
    return h, logs


def ask(h, **request):
    return h.handle(json.dumps({"id": 1, **request}).encode(), [], PEER)


def test_programs():
    d = os.path.join(TMP, "bin")
    os.makedirs(d)
    for name, mode in (("tool", 0o644), ("exe", 0o755)):
        with open(os.path.join(d, name), "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(os.path.join(d, name), mode)
    assert daemon.find_program("exe", [d]) == os.path.join(d, "exe")
    assert daemon.find_program("tool", [d]) is None, "not executable: not taken"
    assert daemon.find_program("missing", [d, os.path.join(TMP, "nowhere")]) is None

    r = daemon.Runner()
    rc, out, err = r.run([sys.executable, "-c",
                          "import os, sys; print(os.environ.get('LC_ALL'), os.environ.get('PATH'), "
                          "os.environ.get('HOME')); sys.stderr.write('oops'); sys.exit(3)"])
    assert rc == 3 and err == "oops", (rc, err)
    assert out.split() == ["C", ":".join(daemon.PROGRAM_DIRS), "None"], out
    t0 = time.monotonic()
    rc, out, err = r.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
    assert rc == 124 and out == "" and err.endswith("did not finish in 1 s"), (rc, err)
    assert time.monotonic() - t0 < 15
    rc, out, err = r.run([os.path.join(TMP, "no-such-ip"), "link"])
    assert (rc, out) == (127, "") and err == f"{os.path.join(TMP, 'no-such-ip')}: No such file " \
                                             "or directory", err
    proc = r.spawn([sys.executable, "-c", "import sys; sys.stderr.write('no LED'); sys.exit(2)"])
    try:
        assert proc.wait(30) == 2 and proc.stderr.read() == "no LED"
    finally:
        proc.stderr.close()
    print("programs: system folders only, executable only; C locale, fixed PATH; 124 after "
          "its time, 127 when missing; a spawned one's message read  OK")


def test_classify_and_links():
    assert daemon._classify("RTNETLINK answers: Device or resource busy") == "busy"
    assert daemon.parse_link(json.dumps([{"ifname": "eth0", "link_type": "ether"}])) == \
        daemon.Link(), "no linkinfo: nothing known, not a CAN kind"
    assert daemon.parse_link(json.dumps([{"ifname": "x", "linkinfo": "odd"}])).kind == ""

    def busy(argv):
        if argv[1:3] == ["-details", "-json"]:
            return can0_link(argv)
        return 2, "", "RTNETLINK answers: Device or resource busy\n"
    h, _logs = helper(FakeRunner(busy))
    reply = ask(h, op="can.flush", iface="can0")
    assert reply["error"] == "busy" and "Device or resource busy" in reply["detail"], reply

    h, _logs = helper(FakeRunner(lambda argv: (0, json.dumps([{"ifname": "can0"}]), "")))
    reply = ask(h, op="can.flush", iface="can0")
    assert reply == {"id": 1, "ok": False, "error": "not_supported",
                     "detail": "can0 is not a CAN interface."}, reply

    h, _logs = helper(ip="")
    reply = ask(h, op="can.restart", iface="can0")
    assert reply["error"] == "not_supported" and \
        reply["detail"] == "The program ip (iproute2) is not installed.", reply
    print("ip's messages: busy; a link without CAN details refused; no ip: not supported  OK")


def test_allow_list_and_serial():
    real = write_allow({"can": [{"interface": "can0"}]}, "real.json")
    link = os.path.join(TMP, "linked.json")
    os.symlink(real, link)
    allow = daemon.load_allow_list(link, UID)
    assert allow.can == [] and allow.usb == [] and allow.problem.startswith(f"{link}: ") and \
        allow.problem.endswith("nothing is allowed") and "symbolic links" in allow.problem, \
        allow.problem
    allow = daemon.load_allow_list(os.devnull, UID)
    assert allow.can == [] and allow.problem == f"{os.devnull} is not a file: nothing is allowed", \
        allow.problem
    assert daemon.load_allow_list(real, UID).can == [("can0", "")], "the file itself is read"
    folder = os.path.join(TMP, "folder.json")
    os.makedirs(folder)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        allow = daemon.load_allow_list(folder, UID)
        assert allow.problem == f"{folder} is not a file: nothing is allowed", allow.problem
        daemon.load_allow_list(os.devnull, UID)
    assert len(os.listdir("/proc/self/fd")) == before, "a descriptor stayed open"

    sysfs = os.path.join(TMP, "sys")
    dev = os.path.join(sysfs, "devices", "pci0000:00", "usb1", "1-4")
    os.makedirs(os.path.join(dev, "1-4:1.0", "net", "can3"))
    os.makedirs(os.path.join(sysfs, "class", "net", "can3"))
    os.symlink(os.path.join(dev, "1-4:1.0"), os.path.join(sysfs, "class", "net", "can3", "device"))
    with open(os.path.join(dev, "idVendor"), "w") as fh:
        fh.write("0bfd\n")
    assert daemon.usb_serial("can3", sysfs) == "", "an adapter without a serial number"
    os.makedirs(os.path.join(dev, "serial"))   # (unreadable as a file)
    assert daemon.usb_serial("can3", sysfs) == ""
    os.rmdir(os.path.join(dev, "serial"))
    with open(os.path.join(dev, "serial"), "w") as fh:
        fh.write(" 00A1 \n")
    assert daemon.usb_serial("can3", sysfs) == "00A1"
    assert daemon.usb_serial("can9", sysfs) == "", "no such interface"
    print("allow-list through a symlink or a device file: nothing allowed, said why; an "
          "adapter's missing or unreadable serial is \"\"  OK")


def test_socket_folder_group_and_refusals():
    groups = [g for g in os.getgroups() if g != os.getgid()]
    group = groups[0] if groups else os.getgid()
    path = os.path.join(TMP, "run", "helper.sock")
    h = daemon.Helper(path, os.path.join(TMP, "none.json"), allowed_uids=(UID,), owner=UID,
                      log=lambda _l: None, group=group, ip="", ethtool="")
    srv = h.bind()
    try:
        st = os.stat(os.path.dirname(path))
        assert st.st_gid == group and st.st_mode & 0o7777 == 0o750 & ~_umask(), oct(st.st_mode)
        st = os.stat(path)
        assert st.st_gid == group and st.st_mode & 0o777 == 0o660, (st.st_gid, oct(st.st_mode))
        if not groups:
            print("SKIP: no supplementary group: the socket's chgrp is not exercised")
    finally:
        srv.close()
        os.unlink(path)

    with open(path, "w") as fh:
        fh.write("not a socket")
    try:
        h.bind()
        raise AssertionError("bound over a regular file")
    except SystemExit as e:
        assert str(e) == f"{path} exists and is not a socket", e
    with open(path) as fh:
        assert fh.read() == "not a socket", "left alone"
    os.unlink(path)

    # a listener that fails: serve_forever ends with the error, the socket file goes
    h2 = daemon.Helper(path, os.path.join(TMP, "none.json"), allowed_uids=(UID,), owner=UID,
                       log=lambda _l: None, ip="", ethtool="")
    h2.bind().close()
    try:
        h2.serve_forever()
        raise AssertionError("serve_forever went on without its listener")
    except OSError:
        pass
    assert not os.path.exists(path) and h2._stopping.is_set() and h2._listener is None
    # stop() on a listener that is closed, close() when the socket file is gone: quiet
    h3 = daemon.Helper(path, os.path.join(TMP, "none.json"), allowed_uids=(UID,), owner=UID,
                       log=lambda _l: None, ip="", ethtool="")
    h3.bind()
    h3._listener.close()
    h3.stop(signal.SIGTERM)
    assert h3.stop_signal == signal.SIGTERM and h3._stop_asked
    os.unlink(path)
    h3.close()
    assert h3._listener is None
    print("socket: missing folder made (0750, group), socket 0660 in that group; a non-socket "
          "path refused; a failing listener ends serving and removes the socket; quiet stop "
          "and close  OK")


def _umask():
    old = os.umask(0)
    os.umask(old)
    return old


def test_connection_limits():
    h, logs = helper()
    # every client slot taken: the next connection is told so
    for _ in range(daemon.MAX_CLIENTS):
        assert h._clients.acquire(blocking=False)
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        h._connection(a)
        b.settimeout(5)
        reply = json.loads(b.recv(65536).decode())
        assert reply == {"id": None, "ok": False, "error": "busy",
                         "detail": "The helper has too many connections."}, reply
        assert b.recv(1) == b"", "and disconnected"
    finally:
        b.close()
    for _ in range(daemon.MAX_CLIENTS):
        h._clients.release()

    # a connection that says nothing: closed after IDLE_TIMEOUT, its slot free again
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with patched(daemon, IDLE_TIMEOUT=0.3):
        t = threading.Thread(target=h._connection, args=(a,), daemon=True)
        t0 = time.monotonic()
        t.start()
        b.settimeout(10)
        assert b.recv(1) == b"", "the helper closes an idle connection"
        t.join(5)
    assert 0.2 < time.monotonic() - t0 < 8 and not t.is_alive()
    b.close()
    assert all(h._clients.acquire(blocking=False) for _ in range(daemon.MAX_CLIENTS)), \
        "every slot released"
    print("connections: past MAX_CLIENTS answered busy; an idle one closed after its time, "
          "its slot released  OK")


def test_request_outcomes():
    h, logs = helper()
    with patched(daemon, RESERVED_OPS=("usb.mount",)):
        reply = ask(h, op="usb.mount")
    assert reply == {"id": 1, "ok": False, "error": "not_supported",
                     "detail": "usb.mount is not in this release of the helper."}, reply
    assert logs[-1].startswith("usb.mount: not_supported"), logs[-1]

    def undecodable(argv):
        return UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    h, logs = helper(FakeRunner(undecodable))
    reply = ask(h, op="can.flush", iface="can0")
    assert reply["ok"] is False and reply["error"] == "failed" and reply["detail"].startswith(
        "The helper failed: UnicodeDecodeError: "), reply
    assert any(line.startswith("Traceback") for line in logs), logs
    assert logs[-1].startswith("can.flush can0: failed: UnicodeDecodeError"), logs[-1]
    assert not h.lock.locked(), "the lock is let go"
    assert ask(h, op="ping")["ok"], "the helper goes on serving"

    runner = FakeRunner(can0_link)
    runner.procs.append(FakeProc(0))
    h, logs = helper(runner)
    assert ask(h, op="can.identify", iface="can0", seconds=3) == {"id": 1, "ok": True}
    assert runner.calls[-1] == ["/fake/ethtool", "--identify", "can0", "3"]
    assert "can0" not in h.identifying, "it ended at once: nothing left blinking"
    print("requests: an op reserved for later is not supported; an unexpected failure "
          "answered and logged, serving goes on; identify that ends at once: ok  OK")


def test_stop_waits_for_a_change():
    """A stop in the middle of can.configure: the interface is set up again before
    serve_forever returns (the process ends then), and no change begins after that."""
    down, ran = threading.Event(), []

    def slow(argv):
        if "show" in argv:
            return can0_link(argv)
        ran.append(argv[-1] if argv[-1] in ("up", "down") else "type")
        if ran[-1] == "down":
            down.set()
            time.sleep(0.3)
        return 0, "", ""
    h, _logs = helper(FakeRunner(slow))
    h.socket_path = os.path.join(TMP, "stop.sock")
    h.bind()
    server = threading.Thread(target=h.serve_forever, daemon=True)
    server.start()
    request = {"op": "can.configure", "iface": "can0",
               "settings": dataclasses.asdict(daemon.BusSettings(bitrate=500000))}
    replies = []
    first = threading.Thread(target=lambda: replies.append(ask(h, **request)), daemon=True)
    first.start()
    assert down.wait(10), ran
    h.stop()
    server.join(20)
    assert not server.is_alive() and ran == ["down", "type", "up"], ran
    first.join(10)
    assert replies and replies[0]["ok"] is True, replies
    late = threading.Thread(target=lambda: ask(h, **request), daemon=True)
    late.start()
    late.join(0.3)
    assert ran == ["down", "type", "up"], ran
    h.lock.release()   # (this process goes on: let that thread end)
    late.join(10)
    print("a stop waits for the change under way, and no other begins  OK")


def test_command_line():
    blocker = os.path.join(TMP, "a-file")
    with open(blocker, "w") as fh:
        fh.write("x")
    out = io.StringIO()
    old = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    try:
        with patched(daemon, find_program=lambda name, dirs=(): None), \
                contextlib.redirect_stdout(out):
            code = daemon.main(["--socket", os.path.join(blocker, "helper.sock"),
                                "--allow", os.path.join(TMP, "none.json"),
                                "--user", "s2n-no-such-user", "--group", "s2n-no-such-group"])
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    lines = out.getvalue().splitlines()
    assert code == 1, (code, lines)
    want = ["there is no account s2n-no-such-user: only root may use the helper",
            "there is no group s2n-no-such-group: the socket keeps the helper's own group",
            "ip (iproute2) is not installed: CAN interfaces can't be set up"]
    if os.geteuid() != 0:
        want.insert(2, "not running as root: changes to a CAN interface will fail")
    assert lines[:-1] == want, lines
    assert lines[-1].startswith(f"can't listen on {os.path.join(blocker, 'helper.sock')}: "), lines
    print("command line: missing account / group, not root, no ip, a socket it can't make: "
          "said, exit 1  OK")


def main():
    try:
        test_refuses_to_load_off_linux()
        test_programs()
        test_classify_and_links()
        test_allow_list_and_serial()
        test_socket_folder_group_and_refusals()
        test_connection_limits()
        test_request_outcomes()
        test_stop_waits_for_a_change()
        test_command_line()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("\nPASS: helper service (programs, socket, connections, requests, command line)")


if __name__ == "__main__":
    main()
