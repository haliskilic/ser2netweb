"""Syslog forwarding (ser2netweb/syslog_out.py): the edges test_syslog.py leaves out.

  * a service line's severity follows its ERROR: / WARNING: prefix; nothing is queued
    once the forwarder stopped;
  * UDP: a name that resolves to nothing, or to addresses no socket can be made for,
    is an error with its reason (test_send answers it as text, never raises);
  * the idle-socket check before a send: urgent data, a reset, a peek that would block,
    a TLS 1.3 session ticket (a readable socket that has no data for the app), a reset
    TLS connection;
  * the worker: settings switched off or to an empty host behind its back clear the
    queue and end it; stop() delivers what is queued within its time limit.

Run: python3 tests/ops/test_syslog_edges.py
"""
from __future__ import annotations

import os
import re
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import syslog_out
from ser2netweb.config import SyslogSettings


def _wait_for(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _tcp_pair():
    """A connected (client, server-side) TCP pair on 127.0.0.1."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname(), timeout=5)
    peer, _ = srv.accept()
    srv.close()
    return cli, peer


def test_system_severity_and_stopped_forwarder():
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(5)
    s = SyslogSettings(enabled=True, host="127.0.0.1", port=rx.getsockname()[1],
                       transport="udp", facility="local3", streams=["system"])
    fwd = syslog_out.SyslogForwarder(lambda: s, hostname_fn=lambda: "gw")
    fwd.start()
    try:
        got = {}
        for line in ("ERROR: serial port gone", "WARNING: slow peer", "mapping started"):
            assert fwd.emit_system(line)
            data = rx.recv(65535).decode()
            got[line] = int(re.match(r"<(\d+)>1 ", data).group(1))
        base = 19 * 8  # local3
        assert got == {"ERROR: serial port gone": base + syslog_out.SEVERITY_ERR,
                       "WARNING: slow peer": base + syslog_out.SEVERITY_WARNING,
                       "mapping started": base + syslog_out.SEVERITY_INFO}, got
    finally:
        fwd.stop(timeout=2.0)
        rx.close()
    # stopped: nothing is queued any more, every stream refuses
    assert fwd.emit_system("ERROR: after stop") is False
    assert fwd.status()["queued"] == 0
    s.streams = ["audit", "alerts", "system"]
    assert fwd.emit_audit("10.0.0.1", "login") is False
    assert fwd.emit_alert("port_error", "m1", "gone") is False
    print("a line's severity from ERROR:/WARNING:, no queueing after stop()  OK")


def test_udp_name_resolution_failures():
    real = syslog_out.socket

    def fake_socket_module(infos, make_socket):
        return types.SimpleNamespace(
            getaddrinfo=lambda host, port, family, kind: infos,
            socket=make_socket, SOCK_DGRAM=real.SOCK_DGRAM, gethostname=real.gethostname)

    s = SyslogSettings(enabled=True, host="syslog.invalid", port=514, transport="udp")
    try:
        # the name resolves to nothing
        syslog_out.socket = fake_socket_module([], real.socket)
        try:
            syslog_out._open_udp("syslog.invalid", 514)
            raise AssertionError("an empty resolution opened a socket")
        except OSError as e:
            assert str(e) == "could not resolve syslog.invalid:514", e
        err = syslog_out.test_send(s, "h", "i")
        assert "syslog.invalid:514" in err, err

        # every address it resolves to refuses a socket: the last refusal is raised
        def refuse(af, kind, proto):
            raise OSError(97, f"family {af} not supported")

        infos = [(real.AF_INET6, real.SOCK_DGRAM, 17, "", ("::1", 514, 0, 0)),
                 (real.AF_INET, real.SOCK_DGRAM, 17, "", ("127.0.0.1", 514))]
        syslog_out.socket = fake_socket_module(infos, refuse)
        try:
            syslog_out._open_udp("syslog.invalid", 514)
            raise AssertionError("no socket could be made, yet it returned")
        except OSError as e:
            assert e.errno == 97 and f"family {real.AF_INET}" in str(e), e
        assert syslog_out.test_send(s, "h", "i") != ""
    finally:
        syslog_out.socket = real
    print("UDP: a name resolving to nothing / no usable address -> an error with the reason  OK")


def test_idle_socket_check_plain_tcp():
    alive = syslog_out._stream_socket_alive
    # a quiet open connection is alive; one with data waiting is alive too
    cli, peer = _tcp_pair()
    try:
        assert alive(cli) is True
        peer.sendall(b"x")
        assert _wait_for(lambda: socket.socket.recv(cli, 1, socket.MSG_PEEK) == b"x")
        assert alive(cli) is True
    finally:
        cli.close()
        peer.close()

    # urgent (out-of-band) data shows as an exceptional condition: not reused
    if hasattr(socket, "MSG_OOB"):
        cli, peer = _tcp_pair()
        try:
            peer.send(b"!", socket.MSG_OOB)
            import select
            assert _wait_for(lambda: bool(select.select([], [], [cli], 0.0)[2]))
            assert alive(cli) is False
        finally:
            cli.close()
            peer.close()

    # the peer reset the connection (RST): the peek fails, not reused
    cli, peer = _tcp_pair()
    try:
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        peer.close()
        import select
        assert _wait_for(lambda: bool(select.select([cli], [], [], 0.0)[0]))
        assert alive(cli) is False
    finally:
        cli.close()

    # a closed socket (no descriptor any more) is not alive either
    dead = socket.socket()
    dead.close()
    assert alive(dead) is False

    # readable, but the peek would block (another reader took the byte): still alive
    cli, peer = _tcp_pair()
    try:
        peer.sendall(b"y")
        assert _wait_for(lambda: socket.socket.recv(cli, 1, socket.MSG_PEEK) == b"y")

        class WouldBlock:
            def fileno(self):
                return cli.fileno()

            def recv(self, n, flags=0):
                raise BlockingIOError(11, "would block")

        assert alive(WouldBlock()) is True
    finally:
        cli.close()
        peer.close()
    print("idle TCP check: quiet / data / urgent data / reset / closed / would-block  OK")


def _tls_setup(d: str):
    from ser2netweb.web import selfsigned

    cert, key = os.path.join(d, "c.crt"), os.path.join(d, "c.key")
    try:
        selfsigned.generate(cert, key, common_name="127.0.0.1")
    except selfsigned.CertError as e:
        return None, None, str(e)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(cert)
    return server_ctx, client_ctx, ""


def _tls_pair(server_ctx, client_ctx):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    box = {}

    def accept():
        raw, _ = srv.accept()
        box["peer"] = server_ctx.wrap_socket(raw, server_side=True)

    th = threading.Thread(target=accept, daemon=True)
    th.start()
    raw = socket.create_connection(srv.getsockname(), timeout=5)
    cli = client_ctx.wrap_socket(raw, server_hostname="127.0.0.1")
    th.join(5)
    srv.close()
    return cli, box["peer"]


def test_idle_socket_check_tls():
    with tempfile.TemporaryDirectory(prefix="s2n_syslog_e_") as d:
        server_ctx, client_ctx, why = _tls_setup(d)
        if server_ctx is None:
            print(f"SKIP: TLS idle check (no certificate maker: {why})")
            return
        if not ssl.HAS_TLSv1_3:
            print("SKIP: TLS idle check (this OpenSSL has no TLS 1.3 session tickets)")
            return
        alive = syslog_out._stream_socket_alive
        cli, peer = _tls_pair(server_ctx, client_ctx)
        try:
            import select
            # TLS 1.3: the server's session tickets arrive after the handshake; the socket
            # reads as readable, but holds no application data: alive, and the timeout of
            # the socket is put back
            cli.settimeout(4.5)
            assert _wait_for(lambda: bool(select.select([cli], [], [], 0.0)[0]))
            assert alive(cli) is True
            assert cli.gettimeout() == 4.5
            # application data waiting: alive
            peer.sendall(b"z")
            assert _wait_for(lambda: bool(select.select([cli], [], [], 0.0)[0]))
            assert alive(cli) is True
        finally:
            cli.close()
            peer.close()

        # the peer resets the TLS connection: not reused
        cli, peer = _tls_pair(server_ctx, client_ctx)
        try:
            raw_peer = socket.socket(fileno=peer.detach())
            raw_peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            raw_peer.close()
            assert _wait_for(lambda: bool(select.select([cli], [], [], 0.0)[0]))
            assert alive(cli) is False
        finally:
            cli.close()
    print("idle TLS check: session tickets only -> alive (timeout restored), data, reset  OK")


def test_worker_stops_when_switched_off_behind_its_back():
    current = [SyslogSettings(enabled=True, host="127.0.0.1", port=_closed_port(),
                              transport="tcp", streams=["system"])]
    errors: list[str] = []
    fwd = syslog_out.SyslogForwarder(lambda: current[0], on_error=errors.append)
    fwd.start()
    try:
        assert fwd.emit_system("one")
        assert fwd.emit_system("two")
        assert _wait_for(lambda: fwd.status()["failed_total"] >= 1, 8)
        assert fwd.status()["queued"] == 2  # nothing delivered, nothing lost yet
        assert errors and errors[0].startswith("syslog: delivery to tcp://127.0.0.1:")
        thread = fwd._thread
        # switched off without reconfigure(): the worker notices at its next turn
        current[0] = SyslogSettings(enabled=False, host="127.0.0.1", port=1)
        with fwd._cond:
            fwd._cond.notify_all()
        assert _wait_for(lambda: not thread.is_alive(), 8), "the worker kept running"
        st = fwd.status()
        assert st["queued"] == 0 and st["connected"] is False and st["enabled"] is False
    finally:
        fwd.stop(timeout=1.0)
    print("settings off behind the worker's back: queue cleared, worker ends  OK")


def test_empty_host_while_stopping():
    current = [SyslogSettings(enabled=True, host="127.0.0.1", port=_closed_port(),
                              transport="tcp", streams=["system"])]
    fwd = syslog_out.SyslogForwarder(lambda: current[0])
    fwd.start()
    try:
        assert fwd.emit_system("queued")
        assert _wait_for(lambda: fwd.status()["failed_total"] >= 1, 8)
        thread = fwd._thread
        current[0] = SyslogSettings(enabled=True, host="  ", port=514, transport="tcp",
                                    streams=["system"])
        t0 = time.monotonic()
        fwd.stop(timeout=3.0)
        assert time.monotonic() - t0 < 3.0, "stop() waited for its whole time limit"
        assert not thread.is_alive()
        assert fwd.status()["queued"] == 0
        assert fwd.status()["up"] is False  # no host: never up
    finally:
        fwd.stop(timeout=0.5)
    print("a host emptied behind the worker's back while stopping: queue dropped, stops  OK")


def test_stop_delivers_queued_records():
    received: list[bytes] = []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    srv.settimeout(5)

    def collect():
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        conn.settimeout(5)
        with conn:
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                received.append(chunk)

    th = threading.Thread(target=collect, daemon=True)
    th.start()
    s = SyslogSettings(enabled=True, host="127.0.0.1", port=srv.getsockname()[1],
                       transport="tcp", framing="newline", streams=["system"])
    fwd = syslog_out.SyslogForwarder(lambda: s, hostname_fn=lambda: "gw")
    try:
        # queued before the worker runs, then stop() right away: the drain sends them
        for i in range(5):
            assert fwd.emit_system(f"drain-{i}")
        assert fwd.status()["queued"] == 5
        fwd.start()
        fwd.stop(timeout=3.0)
        assert fwd.status()["queued"] == 0, fwd.status()
        assert fwd.status()["sent_total"] == 5
    finally:
        fwd.stop(timeout=0.5)
    th.join(5)
    srv.close()
    body = b"".join(received).decode()
    assert [ln.rsplit(" ", 1)[-1] for ln in body.splitlines()] == [f"drain-{i}" for i in range(5)], body
    print("stop() delivers the queued records within its time limit, in order  OK")


def main():
    test_system_severity_and_stopped_forwarder()
    test_udp_name_resolution_failures()
    test_idle_socket_check_plain_tcp()
    test_idle_socket_check_tls()
    test_worker_stops_when_switched_off_behind_its_back()
    test_empty_host_while_stopping()
    test_stop_delivers_queued_records()
    print("\nPASS: syslog forwarding edges")


if __name__ == "__main__":
    main()
