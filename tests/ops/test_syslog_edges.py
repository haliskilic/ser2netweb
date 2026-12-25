"""Syslog forwarding (ser2netweb/syslog_out.py): the edges test_syslog.py leaves out.

  * a service line's severity follows its ERROR: / WARNING: prefix, also behind a mapping's
    or CAN bus's name; nothing is queued once the forwarder stopped;
  * the 'system' stream has what all.log has: other libraries' errors and the lines of the
    loggers below "ser2net", each line once;
  * "leave out personal data": no account name in the lines and audit details that carry one;
  * the TCP connection has keepalive on; more than 1024 open files don't cost a connection
    per message; new messages don't cut the reconnect pause short;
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

import logging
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

from ser2netweb import logsetup, notify, syslog_out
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


def _queued(fwd) -> list[str]:
    """The messages waiting in a forwarder that does not send (taken out)."""
    out = [m.decode() for m in fwd._queue]
    fwd._queue.clear()
    return out


def test_severity_behind_a_name():
    err, warn, info = (syslog_out.SEVERITY_ERR, syslog_out.SEVERITY_WARNING,
                       syslog_out.SEVERITY_INFO)
    for line, want in (("[PLC] ERROR: bus-off on can0", err),
                       ("[PLC] WARNING: certificate files can't be loaded", warn),
                       ("[line [3]] ERROR: gone", err),
                       ("[PLC] serial open: /dev/ttyS1", info),
                       ("[PLC] no ERROR: here", info),
                       ("[PLC] content rule 'x' matched what the device sent: [a] ERROR: b", info)):
        assert syslog_out._system_severity(line) == want, line
    print("severity behind a mapping's or bus's name  OK")


def test_system_stream_has_what_all_log_has():
    s = SyslogSettings(enabled=True, host="127.0.0.1", port=9, streams=["system"])
    logger = logging.getLogger("ser2net")
    level, logger.propagate = logger.level, False
    logger.setLevel(logging.INFO)
    fwd = syslog_out.SyslogForwarder(lambda: s, hostname_fn=lambda: "gw",
                                     on_error=logger.info)
    fwd._ensure_thread_locked = lambda: None   # (nothing is sent: the queue is read)
    libs = logsetup.LibraryLogHandler(logger)

    def app_log(msg):   # as AppState.log()
        logger.info(msg)
        fwd.emit_system(msg)
    try:
        fwd.start()
        fwd.start()   # (one handler, not two)
        app_log("mapping started")
        logger.info("AUDIT 10.0.0.1 login")   # (the audit stream's)
        fwd._log_error("delivery failed")      # (its own: never a loop)
        libs.handle(logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1,
                                      "Exception in ASGI application", None, None))
        logging.getLogger("ser2net.can.jobs").warning("a CAN job %s", "failed")
        logger.warning("console job listener failed")
        got = [(int(m[1:m.index(">")]) % 8, m.split("] ", 1)[1]) for m in _queued(fwd)]
        assert got == [(6, "mapping started"),
                       (3, "ERROR: uvicorn.error: Exception in ASGI application"),
                       (4, "a CAN job failed"), (4, "console job listener failed")], got
        fwd.stop(timeout=0)
        assert not [h for h in logger.handlers if isinstance(h, logsetup.ForwardHandler)]
    finally:
        fwd.stop(timeout=0)
        logger.setLevel(level)
    print("the system stream: library errors and other loggers' lines, each once  OK")


def test_account_names_left_out():
    for name in ("alice.kaya", "Ali Veli"):   # (a directory's names may have a space)
        _account_names_left_out(name)
    # a name the configuration does not have: all of it, not only its last or first word
    for line, want in (
            ("HTTP h GET /a by b -> 200 by Ali Veli (token:g)",
             "HTTP h GET /a by b -> 200 by (name left out) (token:g)"),
            ("HTTP h POST /settings/users/Ali Veli/role -> 303",
             "HTTP h POST /settings/users/(name left out)/role -> 303")):
        # (known, a part of it known, unknown, and accounts named like words of the line)
        for names in ({"Ali Veli"}, {"Ali"}, {"Veli"}, set(), {"token", "users", "Ali Veli"}):
            got = syslog_out._mask_system_text(line, names)
            assert "Ali" not in got and "Veli" not in got, (names, got)
            if not names & {"token", "users"}:
                assert got == want, (names, got)
    # a long word is no slow case: it was quadratic, about 2 s for this one
    began = time.perf_counter()
    syslog_out._mask_system_text("HTTP h GET /" + "ab-" * 2700 + " -> 303", {"Ali Veli"})
    assert time.perf_counter() - began < 0.5
    print("personal data left out: account names in system lines, audit details, alerts  OK")


def _account_names_left_out(name):
    ip = "10.7.8.9"
    lines = [  # as the product writes them
        f"failed login for {name!r} from {ip}",
        f"failed login for {name!r} from 2001:db8:5:1::7",
        f"sign-ins under {name!r} are refused for now: 10 failed in 15 minutes",
        f"OIDC login denied for {name!r}: their groups give no role",
        f"{name!r} signed out everywhere: too many of its sessions were ended",
        f"failed two-factor code for {name!r} from {ip}",
        f"HTTP {ip} GET /api/v1/mappings -> 200 by {name} (token:grafana)",
        f"HTTP {ip} POST /settings/users/{name}/role -> 303",
        f"[PLC] console opened by {name} ({ip}:51000)",
        f"[hall] CAN stream opened by {name} ({ip}, session 7, operator)",
        f"[hall] lent to {name} from {ip} until 12:00",
        f"access token 'grafana' of {name!r} created (role: viewer)",
        f"all sessions of {name} signed out",
        f"live settings: saved as default: PLC (by {name})",
        f"fleet: {name} asks 3 node(s) to install",
        f"updates: the approval of ser2netweb 3.12.0 (by {name}) ended",
        f"login: {name} (operator, local) from {ip}",
        f"user deleted: {name}"]
    s = SyslogSettings(enabled=True, host="collector.example", mask_personal_data=True,
                       streams=["audit", "alerts", "system"])
    config = types.SimpleNamespace(users=[types.SimpleNamespace(username=name),
                                          types.SimpleNamespace(username="admin")],
                                   personal_tokens=[types.SimpleNamespace(user="o'neil")])
    assert notify.account_names(config) == {name, "admin", "o'neil"}
    fwd = syslog_out.SyslogForwarder(lambda: s, names_fn=lambda: notify.account_names(config))
    for line in lines:
        fwd.emit_system(line)
    config.users.pop(0)   # deleted: still left out
    for line in lines:
        fwd.emit_system(line)
    fwd.emit_system("token of o'neil used")
    for action, detail in (("ldap_login_denied", f"local account {name}"),
                           ("oidc_login_denied", f"ldap account {name}"),
                           ("access_token_revoke", f"{name} (token:grafana)"),
                           ("can_lend_take", f"can0: lent to {name} from {ip} until 12:00"),
                           ("api_can_lend_take", f"can0: lent to {name} from {ip} until 12:00"),
                           ("update_unapprove", f"3.12.0 (approved by {name})")):
        fwd.emit_audit(ip, action, detail, user=name)
    fwd.emit_alert("update_installed", detail=f"3.12.0 (approved by {name})")
    got = _queued(fwd)
    assert len(got) == 2 * len(lines) + 8
    for m in got:
        assert not any(part in m for part in (name, *name.split(), "o'neil", ip)), m
    # names the configuration does not have (a directory's user, another node's)
    for line in (lines[0], lines[3], lines[4], lines[6], lines[10], lines[13],
                 f"[PLC] saved by cluster-peer:hall-2/{name}"):
        got = syslog_out._mask_system_text(line)
        assert not any(part in got for part in name.split()), got
    # an account named like a word of the lines ("admin") goes only where one is named
    for line, want in (("admin UI: TLS certificate loaded", None),
                       ("listening on 127.0.0.1 for admin UI", "listening on 127.0.0.x for admin UI"),
                       ("password of bob set by an admin; signed out", None),
                       ("[PLC] console opened by admin", "[PLC] console opened by (name left out)"),
                       ("failed login for 'admin' from h", "failed login for (name left out) from h")):
        got = syslog_out._mask_system_text(line, {"admin"})
        assert got == (want or line), got


def test_connection_has_keepalive():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    s = SyslogSettings(enabled=True, host="127.0.0.1", port=srv.getsockname()[1], transport="tcp")
    sock = syslog_out._open_stream(s)
    try:
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
        if sys.platform == "linux":
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 60
            assert 0 < sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) <= 180_000
    finally:
        sock.close()
        srv.close()
    # a system that refuses the options: the connection is used without them
    real = syslog_out.sockopts
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    s.port = srv.getsockname()[1]

    def refuse(*_a):
        raise OSError(92, "Protocol not available")
    syslog_out.sockopts = types.SimpleNamespace(enable_keepalive=refuse)
    try:
        syslog_out._open_stream(s).close()
    finally:
        syslog_out.sockopts = real
        srv.close()
    print("the connection to the collector has TCP keepalive  OK")


def test_many_open_files():
    if sys.platform == "win32":
        print("SKIP: select() has no such limit on Windows")
        return
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1400:
        print(f"SKIP: at most {hard} files may be open here")
        return
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1400), hard))
    held = []
    cli = peer = None
    try:
        while not held or held[-1] < 1024:
            held.append(os.open(os.devnull, os.O_RDONLY))
        cli, peer = _tcp_pair()
        assert cli.fileno() >= 1024
        assert syslog_out._stream_socket_alive(cli) is True, "an open connection is given up"
        peer.close()
        assert _wait_for(lambda: syslog_out._stream_socket_alive(cli) is False)
    finally:
        for sock in (cli, peer):
            if sock is not None:
                sock.close()
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    print("a connection with a descriptor past 1024 is kept while it is open  OK")


def test_messages_do_not_shorten_the_pause():
    s = SyslogSettings(enabled=True, host="collector.example", port=6514, transport="tcp",
                       streams=["system"])
    tries: list[float] = []
    real, first = syslog_out._open_stream, syslog_out.BACKOFF_INITIAL_S

    def refused(*_a, **_kw):
        tries.append(time.monotonic())
        raise ConnectionRefusedError(111, "Connection refused")
    syslog_out._open_stream = refused
    syslog_out.BACKOFF_INITIAL_S = 0.4
    fwd = syslog_out.SyslogForwarder(lambda: s)
    try:
        fwd.start()
        fwd.emit_system("first")
        assert _wait_for(lambda: tries)
        end = time.monotonic() + 1.0
        while time.monotonic() < end:   # (pauses 0.4 and 0.8 s: at most two more tries)
            fwd.emit_system("one more line")
            time.sleep(0.01)
        assert 1 <= len(tries) <= 3, f"{len(tries)} tries in 1 s"
        assert all(b - a >= 0.39 for a, b in zip(tries, tries[1:], strict=False)), tries
        # a new configuration is tried at once, and a stop ends the pause
        syslog_out.BACKOFF_INITIAL_S = 60.0
        fwd.reconfigure()
        before = len(tries)
        assert _wait_for(lambda: len(tries) > before)
        assert _wait_for(lambda: fwd.status()["failed_total"] >= len(tries))
        before = len(tries)
        fwd.reconfigure()
        assert _wait_for(lambda: len(tries) > before), "a new configuration waited"
        thread = fwd._thread
        fwd.stop(timeout=5.0)
        assert not thread.is_alive(), "stop() waited for the pause"
    finally:
        syslog_out._open_stream, syslog_out.BACKOFF_INITIAL_S = real, first
        fwd.stop(timeout=0.5)
    print("the reconnect pause lasts, however many messages come; a new configuration or a "
          "stop ends it  OK")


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
    test_severity_behind_a_name()
    test_system_stream_has_what_all_log_has()
    test_account_names_left_out()
    test_connection_has_keepalive()
    test_many_open_files()
    test_messages_do_not_shorten_the_pause()
    test_udp_name_resolution_failures()
    test_idle_socket_check_plain_tcp()
    test_idle_socket_check_tls()
    test_worker_stops_when_switched_off_behind_its_back()
    test_empty_host_while_stopping()
    test_stop_delivers_queued_records()
    print("\nPASS: syslog forwarding edges")


if __name__ == "__main__":
    main()
