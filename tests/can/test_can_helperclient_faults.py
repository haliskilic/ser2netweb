"""The helper's client (ser2netweb/can/helperclient.py) against helpers that misbehave, on
Unix sockets in a temporary folder (no helper of this computer is asked):

  * a helper that refuses this peer answers and closes before it has read the request: a
    request larger than the socket's buffer fails to send, and the answer is still read;
  * an answer longer than MAX_LINE without its newline; a connection reset by the helper
    while the client waits; the error kinds of an answer (and a refusal without a reason);
  * can.rcvbuf: the client's own socket goes along (SCM_RIGHTS), the size comes back; an
    answer without a size is an error;
  * not Linux: the client refuses at once and get() finds no helper.

Run: python3 tests/can/test_can_helperclient_faults.py   (Linux; binds only Unix sockets)
"""
import contextlib
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import helperclient as hc
from ser2netweb.can.backend import AdapterMissing, NotPermitted, NotSupported
from ser2netweb.helper import MAX_LINE


class _Proxy:
    def __init__(self, real, **over):
        self._real, self._over = real, over

    def __getattr__(self, name):
        return self._over[name] if name in self._over else getattr(self._real, name)


def _raises(cls, fn, *args, contains="", **kw):
    try:
        fn(*args, **kw)
    except cls as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{fn} did not raise {cls.__name__}")


def test_not_linux():
    saved = hc.sys
    if sys.platform.startswith("linux"):
        hc.sys = _Proxy(sys, platform="win32")
    try:
        hc.forget()
        assert hc.get() is None
        e = _raises(hc.HelperNotSupported, hc.HelperClient("/nowhere.sock").ping,
                    contains="The ser2netweb helper is a Linux service.")
        assert isinstance(e, NotSupported)
    finally:
        hc.sys = saved
        hc.forget()
    print("not Linux: the client refuses at once, get() finds no helper  OK")


@contextlib.contextmanager
def _helper(folder, name, behaviour):
    """A helper on folder/name that takes one connection and does `behaviour(conn)`."""
    path = os.path.join(folder, name)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    seen = {}

    def serve():
        conn, _ = srv.accept()
        try:
            behaviour(conn, seen)
        finally:
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        yield hc.HelperClient(path, timeout=5), seen
    finally:
        t.join(10)
        srv.close()
        assert not t.is_alive(), "the stand-in helper did not finish"


def _answer(reply):
    def behaviour(conn, seen):
        line = b""
        while b"\n" not in line:
            chunk = conn.recv(65536)
            if not chunk:
                break
            line += chunk
        seen["request"] = json.loads(line.split(b"\n", 1)[0])
        conn.sendall(json.dumps(reply).encode() + b"\n")
    return behaviour


def helpers_that_misbehave(folder):
    # refuses this peer: answers and closes without reading what was sent
    def refuse(conn, seen):
        conn.sendall(json.dumps({"ok": False, "error": "not_permitted",
                                 "detail": "uid 4321 may not use the helper"}).encode() + b"\n")

    with _helper(folder, "refuse.sock", refuse) as (client, _seen):
        e = _raises(hc.HelperNotPermitted, client.call, "ping", pad="x" * (2 << 20),
                    contains="uid 4321 may not use the helper")
        assert isinstance(e, NotPermitted)

    # an answer that never ends
    def endless(conn, seen):
        conn.recv(65536)
        try:
            conn.sendall(b"x" * (MAX_LINE + 4096))
            conn.recv(1)   # (until the client gives up)
        except OSError:
            pass

    with _helper(folder, "long.sock", endless) as (client, _seen):
        _raises(hc.HelperError, client.ping, contains="The ser2netweb helper's answer is too long.")

    # reset: the helper goes away with the request unread while the client waits
    def reset(conn, seen):
        conn.recv(1, socket.MSG_PEEK)

    with _helper(folder, "reset.sock", reset) as (client, _seen):
        _raises(hc.HelperError, client.ping,
                contains="The ser2netweb helper's connection failed: Connection reset by peer.")

    # the error kinds; a refusal without a reason
    for reply, cls, text in (
            ({"ok": False, "error": "not_found", "detail": "no can7"}, AdapterMissing, "no can7"),
            ({"ok": False, "error": "not_supported", "detail": "vcan"}, NotSupported, "vcan"),
            ({"ok": False, "error": "busy"}, hc.HelperError, "The ser2netweb helper refused it."),
            ({"ok": "yes"}, hc.HelperError, "refused it"),
            ([1, 2], hc.HelperError, "The ser2netweb helper's answer is not JSON.")):
        with _helper(folder, "kinds.sock", _answer(reply)) as (client, seen):
            e = _raises(cls, client.restart, "can7", contains=text)
            assert isinstance(e, hc.HelperError)
        assert seen["request"] == {"id": 1, "op": "can.restart", "iface": "can7"}, seen
        os.unlink(os.path.join(folder, "kinds.sock"))
    print("misbehaving helpers: a refusal before the request was read still answered, an "
          "answer too long, a reset while waiting, the error kinds  OK")


def rcvbuf_passes_the_socket(folder):
    def take(conn, seen, reply):
        msg, fds, _flags, _addr = socket.recv_fds(conn, 65536, 4)
        seen["request"] = json.loads(msg.split(b"\n", 1)[0])
        seen["kinds"] = [stat.S_ISSOCK(os.fstat(fd).st_mode) for fd in fds]
        seen["inodes"] = [os.fstat(fd).st_ino for fd in fds]
        for fd in fds:
            os.close(fd)
        conn.sendall(json.dumps(reply).encode() + b"\n")

    mine = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        with _helper(folder, "rcvbuf.sock",
                     lambda c, s: take(c, s, {"ok": True, "size": 425984})) as (client, seen):
            assert client.raise_rcvbuf(mine, 212992) == 425984
        assert seen["request"] == {"id": 1, "op": "can.rcvbuf", "size": 212992}, seen
        assert seen["kinds"] == [True] and seen["inodes"] == [os.fstat(mine.fileno()).st_ino]
        for reply in ({"ok": True}, {"ok": True, "size": "425984"}):
            with _helper(folder, "rcvbuf2.sock",
                         lambda c, s, r=reply: take(c, s, r)) as (client, _seen):
                _raises(hc.HelperError, client.raise_rcvbuf, mine, 212992,
                        contains="The ser2netweb helper's answer has no size.")
            os.unlink(os.path.join(folder, "rcvbuf2.sock"))
    finally:
        mine.close()
    print("can.rcvbuf: the client's own socket passed along, the size back; an answer "
          "without a size refused  OK")


def main():
    test_not_linux()
    if not sys.platform.startswith("linux"):
        print("SKIP the helper's client against stand-in helpers: a Linux service")
        print("\nPASS: the helper's client when the helper misbehaves")
        return 0
    folder = tempfile.mkdtemp(prefix="s2nhc")
    try:
        helpers_that_misbehave(folder)
        rcvbuf_passes_the_socket(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nPASS: the helper's client when the helper misbehaves")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
