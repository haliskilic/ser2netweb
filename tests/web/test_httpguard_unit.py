"""ser2netweb/web/httpguard.py, in this process: the admin UI's sockets, its TLS context and
the guarded protocol's less common turns (tests/web/test_admin_limits.py has the limits
through a real server):

  * listen(): an address of the name that is not on this machine is skipped when the name
    has others (localhost -> ::1 without IPv6); a family the machine has no sockets for
    too; none left: an error that says so; one address that can't be used: its error;
  * ssl_context(): the client CA file and the cipher list uvicorn's config names;
  * a request whose client waits for "100 Continue" while the app has not read its body
    yet is not timed out (the server holds the body up, not the client);
  * a refused request's body that is no valid body while it is drained (Connection:
    close): the connection closes at once, not at the deadline;
  * with both connection limits 0, closed WebSocket connections are still let go of;
  * shutting down ends the TLS handshakes still in progress, and a handshake that ends
    after the shutdown began gets no service.

Run: python3 tests/web/test_httpguard_unit.py
"""
import asyncio
import contextlib
import os
import shutil
import socket
import ssl
import sys
import tempfile
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need
from tests._server import free_port

import uvicorn

from ser2netweb.web import httpguard


def _close(sockets) -> None:
    for s in sockets:   # (a closed one reserves nothing: netguard._reserved_clash)
        s.close()


# ---------------------------------------------------------------- listen()
def test_listen_addresses() -> None:
    async def main():
        loop = asyncio.get_running_loop()
        port = free_port()
        real = loop.getaddrinfo

        def infos(*addresses):
            async def fake(host, p, **kw):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, p)) for a in addresses]
            return fake

        # 192.0.2.1 (TEST-NET-1) is on no machine: skipped, the loopback one is used
        with mock.patch.object(loop, "getaddrinfo", infos("192.0.2.1", "127.0.0.1")):
            socks = await httpguard.listen("gateway.test", port, 5)
        try:
            assert [s.getsockname() for s in socks] == [("127.0.0.1", port)], socks
            with socket.create_connection(("127.0.0.1", port), timeout=5):
                pass   # listening already
        finally:
            _close(socks)
        # only that one: its error, with the address
        with mock.patch.object(loop, "getaddrinfo", infos("192.0.2.1")):
            try:
                await httpguard.listen("gateway.test", port, 5)
            except OSError as e:
                assert f"cannot listen on 192.0.2.1 port {port}:" in str(e), e
            else:
                raise AssertionError("an address that is not on this machine was taken")
        # an IPv6 address on a machine whose sockets have no IPv6: skipped; none left: said so
        made = socket.socket

        def no_ipv6(family=socket.AF_INET, *a, **k):
            if family == socket.AF_INET6:
                raise OSError(97, "Address family not supported by protocol")
            return made(family, *a, **k)

        async def v6_and_v4(host, p, **kw):
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]

        async def v6_only(host, p, **kw):
            return (await v6_and_v4(host, p))[:1]

        with mock.patch.object(httpguard.socket, "socket", no_ipv6):
            with mock.patch.object(loop, "getaddrinfo", v6_and_v4):
                socks = await httpguard.listen("localhost", port, 5)
            try:
                assert [s.family for s in socks] == [socket.AF_INET], socks
            finally:
                _close(socks)
            with mock.patch.object(loop, "getaddrinfo", v6_only):
                try:
                    await httpguard.listen("localhost", port, 5)
                except OSError as e:
                    assert f"cannot listen on localhost port {port}: none of its addresses " \
                           "is on this machine" in str(e), e
                else:
                    raise AssertionError("listened without a socket")
        assert loop.getaddrinfo == real

    asyncio.run(main())
    print("listen(): an address that is not here or a family without sockets is skipped; "
          "none left, or the only one unusable: an error naming it  OK")


# ---------------------------------------------------------------- ssl_context()
def _pair(folder: str) -> tuple[str, str, str]:
    from tests._pki import TestCA
    ca = TestCA(folder)
    cert, key = ca.issue(folder, "ui", ["127.0.0.1"])
    return ca.path, cert, key


def test_ssl_context_options(folder: str) -> None:
    ca, cert, key = _pair(folder)
    config = types.SimpleNamespace(ssl_version=ssl.PROTOCOL_TLS_SERVER,
                                   ssl_cert_reqs=ssl.CERT_OPTIONAL, ssl_ca_certs=ca,
                                   ssl_ciphers="ECDHE+AESGCM")
    ctx = httpguard.ssl_context(cert, key, config)
    assert ctx.verify_mode == ssl.CERT_OPTIONAL
    assert ctx.cert_store_stats()["x509_ca"] == 1, ctx.cert_store_stats()
    below_13 = [c["name"] for c in ctx.get_ciphers() if c["protocol"] != "TLSv1.3"]
    assert below_13 and all("ECDHE" in n and "GCM" in n for n in below_13), below_13
    config.ssl_ciphers = "NO-SUCH-CIPHER"
    try:
        httpguard.ssl_context(cert, key, config)
    except ssl.SSLError:
        pass
    else:
        raise AssertionError("a cipher list that names none was taken")
    print("ssl_context(): the client CA file and the cipher list of uvicorn's config are "
          "used; a cipher list that names none is refused  OK")


# ---------------------------------------------------------------- a running server
class Running:
    """A uvicorn server in this process with the guard (as runtime serves the admin UI)."""

    def __init__(self, app, timeout: float, ssl_ctx=None) -> None:
        admin = types.SimpleNamespace(max_connections=0, max_connections_per_ip=0,
                                      request_timeout_s=timeout)
        self.logs: list[str] = []
        self.guard = httpguard.AdminGuard(admin, self.logs.append, ssl_ctx)
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, loop="asyncio", log_level="warning",
            lifespan="off", http=httpguard.protocol_class(self.guard)))

    async def __aenter__(self) -> "Running":
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.02)
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.should_exit = True
        await self.task


def _read_all(s: socket.socket, timeout: float) -> tuple[bytes, float]:
    """Everything until the server closes (or `timeout`): (bytes, seconds it took)."""
    t0 = time.monotonic()
    s.settimeout(timeout)
    out = b""
    with contextlib.suppress(OSError):
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
    return out, time.monotonic() - t0


def test_expect_continue_held_by_the_app() -> None:
    async def app(scope, receive, send):
        await asyncio.sleep(2.5)   # the app takes its time before it reads the body
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        answer = b"got %d" % len(body)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-length", str(len(answer)).encode())]})
        await send({"type": "http.response.body", "body": answer})

    def client(port: int) -> tuple[bytes, float]:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            t0 = time.monotonic()
            s.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n"
                      b"Expect: 100-continue\r\nConnection: close\r\n\r\n")
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(4096)
                assert chunk, "closed before 100 Continue: " + buf.decode("latin-1")
                buf += chunk
            assert buf.startswith(b"HTTP/1.1 100"), buf
            s.sendall(b"hello")
            rest, _t = _read_all(s, 10)
            return buf + rest, time.monotonic() - t0

    async def main():
        async with Running(app, timeout=1) as run:
            out, took = await asyncio.to_thread(client, run.port)
            assert b"HTTP/1.1 200" in out and out.endswith(b"got 5"), out
            assert took > 2.0 and run.guard.timeouts == 0, (took, run.guard.timeouts)

    asyncio.run(main())
    print("a client waiting for 100 Continue while the app has not read the body yet is "
          "not timed out (2.5 s with a 1 s deadline)  OK")


def test_bad_body_while_draining() -> None:
    async def refuse(scope, receive, send):   # answers before reading the body
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-length", b"4"), (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": b"big!"})

    def client(port: int) -> tuple[bytes, float]:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            s.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                      b"Connection: close\r\n\r\n5\r\nhello\r\n")
            buf = b""
            while b"big!" not in buf:
                chunk = s.recv(4096)
                assert chunk, buf
                buf += chunk
            s.sendall(b"zz-not-a-chunk-size\r\n")   # what follows is no chunked body
            rest, took = _read_all(s, 10)
            return buf + rest, took

    async def main():
        async with Running(refuse, timeout=5) as run:
            out, took = await asyncio.to_thread(client, run.port)
            assert out.startswith(b"HTTP/1.1 413") and b"big!" in out, out
            assert took < 4, f"closed after {took:.1f} s: at the deadline, not at once"
            assert run.guard.timeouts == 0

    asyncio.run(main())
    print("a refused request's body that turns invalid while it is drained: closed at once "
          "(not at the deadline)  OK")


def test_shutdown_ends_tls_handshakes(folder: str) -> None:
    _ca, cert, key = _pair(folder)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"served"})

    client_ctx = ssl.create_default_context()
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE

    async def main():
        async with Running(app, timeout=10, ssl_ctx=ctx) as run:
            guard = run.guard
            # a client that connects and starts no handshake: one in progress
            raw = await asyncio.to_thread(socket.create_connection, ("127.0.0.1", run.port), 5)
            try:
                end = time.monotonic() + 5
                while not guard._handshakes and time.monotonic() < end:
                    await asyncio.sleep(0.02)
                assert len(guard._handshakes) == 1, guard._handshakes
                guard.close()   # shutting down
                got, took = await asyncio.to_thread(_read_all, raw, 5)
                assert got == b"" and took < 4, (got, took)
                end = time.monotonic() + 5
                while guard._handshakes and time.monotonic() < end:
                    await asyncio.sleep(0.02)
                assert not guard._handshakes
            finally:
                raw.close()
            # a handshake that ends once the shutdown began: no request is served on it
            stopping = types.SimpleNamespace(should_exit=False)
            guard.server = stopping
            raw = await asyncio.to_thread(socket.create_connection, ("127.0.0.1", run.port), 5)
            try:
                end = time.monotonic() + 5
                while not guard._handshakes and time.monotonic() < end:
                    await asyncio.sleep(0.02)
                stopping.should_exit = True

                def handshake() -> bytes:
                    with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls_sock:
                        with contextlib.suppress(OSError):
                            tls_sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                        return _read_all(tls_sock, 5)[0]

                try:
                    got = await asyncio.to_thread(handshake)
                except (ssl.SSLError, OSError):
                    got = b""
                assert b"served" not in got, got
            finally:
                raw.close()
                guard.server = run.server

    asyncio.run(main())
    print("shutting down: TLS handshakes in progress are ended, one that ends afterwards "
          "is not served  OK")


def test_closed_websockets_forgotten() -> None:
    """A connection that became a WebSocket isn't taken out by its protocol: without limits
    (both 0), where nothing counts the connections, the closed ones go now and then."""
    admin = types.SimpleNamespace(max_connections=0, max_connections_per_ip=0,
                                  request_timeout_s=10)
    guard = httpguard.AdminGuard(admin, print)

    class Transport:
        closed = False

        def get_extra_info(self, name, default=None):
            return ("127.0.0.1", 50000) if name == "peername" else default

        def is_closing(self):
            return self.closed

    open_one = Transport()
    assert guard.admit(open_one)
    for _ in range(500):
        t = Transport()
        assert guard.admit(t)
        t.closed = True
    held = guard.connections._members   # (len() of the pool itself drops the closed ones)
    assert len(held) < 100 and open_one in held, f"{len(held)} transports held"
    print("no connection limits: closed WebSocket connections are let go of  OK")


def main() -> None:
    folder = tempfile.mkdtemp(prefix="s2n-guard-")
    try:
        test_listen_addresses()
        test_closed_websockets_forgotten()
        if need("cryptography", what="test certificates: ssl_context, TLS handshakes"):
            test_ssl_context_options(folder)
            test_shutdown_ends_tls_handshakes(folder)
        test_expect_continue_held_by_the_app()
        test_bad_body_while_draining()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nPASS: the admin UI's sockets, TLS context and guarded protocol")


if __name__ == "__main__":
    main()
