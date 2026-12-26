"""The Fleet updates page's requests (ser2netweb/updates/fleetnet.py) against stand-ins on
127.0.0.1: what an answer that is not a usable one becomes, and the subnet scan's probe of
odd servers.

  * a node's address split (where): no host, another scheme, a port out of range; the
    default ports; the path its routes are under;
  * call(): an answer that is no JSON (or no UTF-8) is None, a Date header that is no date
    is None, a connection closed without an answer is unreachable, an answer that stalls
    after its headers ends by the call's deadline (the connection kept open or closed with
    the answer); only X-Ser2net-* headers of the caller go out (printable ASCII, short),
    never one that stands for the authentication;
  * open_stream(): plain HTTP only with the tick, a download read as it comes, another
    answer read as JSON (or None), a redirect and a refused token, a connection closed
    without an answer; an answer that closes the connection keeps the download's read
    timeout, and wake() ends a read under way (POSIX);
  * the reasons a connection failed, in English; a deadline that passed before the
    connection was made ends its reads at once;
  * certificate() of an address where nothing listens; a node whose certificate is not
    the one confirmed and that refuses the second connection (the one checked against the
    CAs) is unreachable (needs cryptography);
  * the scan's probe: an answer too large, another status, a chunked answer (and a broken
    one), no JSON, not an object, no answer in time, an address that can't be reached; a
    TLS server that is not ser2netweb is not asked again over plain HTTP (cryptography);
    the scan's progress.

Run: python3 tests/updates/test_fleetnet.py
"""
import asyncio
import http.server
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need
from tests._server import free_port

from ser2netweb.updates import USER_AGENT, fleetnet
from ser2netweb.updates.fleetnet import NodeError

HEALTH = {"status": "ok", "mappings": 4}


def raises(code, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except NodeError as e:
        assert e.code == code, (code, e.code, str(e))
        return e
    raise AssertionError(f"no NodeError {code}")


# ---------------------------------------------------------------------------- an HTTP stand-in
class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # (as ser2netweb's own server: the connection stays open)

    def log_message(self, *a):
        pass

    def _send(self, status, body, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        srv = self.server
        srv.seen.append((self.path, dict(self.headers.items())))
        p = self.path
        if p == "/ok":
            return self._send(200, json.dumps({"a": 1}).encode())
        if p == "/text":
            return self._send(200, b"<html>not json</html>", "text/html")
        if p == "/not-utf8":
            return self._send(200, b'{"a": "\xff\xfe"}')
        if p == "/bad-date":
            self.send_response_only(200)       # (no Date of its own: ours)
            self.send_header("Date", "the day after tomorrow")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return None
        if p in ("/stall", "/stall-close", "/dribble-close"):   # its headers, then nothing
            self.send_response(200)
            self.send_header("Content-Length", "100")
            if p != "/stall":   # (an answer that closes the connection: http.client takes
                self.send_header("Connection", "close")   # the socket from conn then)
            self.end_headers()
            if p == "/dribble-close":
                self.wfile.write(b"x")
            self.wfile.flush()
            srv.stop.wait(15)
            self.close_connection = True
            return None
        if p == "/close":                      # closed without an answer
            self.close_connection = True
            return None
        if p == "/redirect":
            return self._send(301, b"", extra={"Location": "http://elsewhere/"})
        if p == "/refused":
            return self._send(401, b'{"error": "unauthorized"}')
        if p == "/missing":
            return self._send(404, b'{"error": "not_found", "detail": "no such file"}')
        if p == "/missing-text":
            return self._send(404, b"Not Found", "text/plain")
        if p == "/download":
            return self._send(200, b"0123456789" * 5000, "application/octet-stream",
                              {"Content-Disposition": 'attachment; filename="x.bin"'})
        return self._send(404, b"{}")


class _Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class Stand:
    def __init__(self):
        self.httpd = _Quiet(("127.0.0.1", 0), _Handler)
        self.httpd.seen = []
        self.httpd.stop = threading.Event()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------------------- a raw TCP stand-in
class Raw:
    """A TCP server on 127.0.0.1 that answers each connection with `answer(request)` (bytes,
    or None: no answer until it closes); a TLS ClientHello is closed at once (so the
    probe's HTTPS try fails and it tries plain HTTP)."""

    def __init__(self, answer):
        self.answer = answer
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.conns = []
        self.requests = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stop.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            c.settimeout(10)
            first = c.recv(4096)
            if first[:1] == b"\x16":
                c.close()
                return
            self.requests.append(first)
            out = self.answer(first)
            if out is None:
                self.stop.wait(10)
            else:
                c.sendall(out)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.stop.set()
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass


def http_answer(status_line, body, headers=""):
    return (f"{status_line}\r\n{headers}Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n").encode() + body


# ---------------------------------------------------------------------------- tests
def test_where_and_reasons():
    w = fleetnet.where("HTTPS://Node.Example/base/")
    assert (w.scheme, w.host, w.port, w.base, w.https) == (
        "https", "node.example", 443, "/base", True), w
    w = fleetnet.where("http://10.0.0.1")
    assert (w.port, w.base, w.https) == (80, "", False), w
    w = fleetnet.where("https://[fd00::7]:9443")
    assert (w.host, w.port) == ("fd00::7", 9443), w
    for bad in ("https://h:99999", "https://h:port", "ftp://h", "https://", "h:8080",
                "x" * 300):
        e = raises("unreachable", fleetnet.where, bad)
        assert str(e).startswith("not an http(s) address: ") and len(str(e)) <= 224, str(e)
    # a host or a path no request can be made with: said, not a UnicodeError later
    for bad, why in (("https://192.168.1..5:8443", "empty"), ("https://node..plant.local", "empty"),
                     ("https://" + "x" * 64 + ".example", "longer than 63"),
                     ("http://10.0.0.5:8080/a\u011f", "percent-encoded"),
                     ("http://a\x7fb:8080", "control character")):
        for call in (fleetnet.where, fleetnet.certificate,
                     lambda u: fleetnet.call(u, "GET", "/api/v1/info", plain_ok=True),
                     lambda u: fleetnet.open_stream(u, "/x", token="t", plain_ok=True)):
            e = raises("unreachable", call, bad)
            assert why in str(e), (bad, str(e))
    assert fleetnet.where("https://m\u00fcnchen.example/a%C4%9F").host == "m\u00fcnchen.example"
    e = raises("unreachable", fleetnet.call, "http://127.0.0.1:9", "GET", "/a\u011f",
               plain_ok=True)   # (a path of the caller's)
    # the reasons, in English
    cert = ssl.SSLCertVerificationError(1, "verify failed")
    cert.verify_message = "self-signed certificate"
    assert fleetnet._reason(cert) == "certificate not accepted: self-signed certificate"
    tls = ssl.SSLError(1, "x")
    tls.reason = "WRONG_VERSION_NUMBER"
    assert fleetnet._reason(tls) == "TLS failed: WRONG_VERSION_NUMBER"
    assert fleetnet._reason(socket.timeout("timed out")) == "timed out"
    assert fleetnet._reason(TimeoutError()) == "timed out"
    assert fleetnet._reason(socket.gaierror(-2, "Name or service not known")) == \
        "the name could not be resolved"
    assert fleetnet._reason(ConnectionRefusedError(111, "Connection refused")) == \
        "connection refused"
    assert fleetnet._reason(OSError(113, "No route to host")) == "No route to host"
    assert fleetnet._reason(OSError("plain")) == "plain"
    assert fleetnet._reason(ValueError()) == "ValueError"
    # only the caller's X-Ser2net-* headers, printable ASCII, short
    got = fleetnet._extra({"X-Ser2net-Acting-User": "admin", "x-ser2net-ok": "a b",
                           "Authorization": "Bearer other", "Host": "evil",
                           "X-Ser2net-Long": "x" * 601, "X-Ser2net-Ctl": "a\r\nb",
                           "X-Ser2net-Utf": "é", "X-Ser2net-Num": 5,
                           "X-Ser2net-Ünï": "x"})
    assert got == {"X-Ser2net-Acting-User": "admin", "x-ser2net-ok": "a b"}, got
    assert fleetnet._extra(None) == {}
    print("addresses split (no host, another scheme, a port out of range refused; default "
          "ports, the path); the reasons in English; only X-Ser2net-* headers of the "
          "caller  OK")


def test_deadline_before_connection():
    end = fleetnet._Deadline(0)
    limit = time.monotonic() + 10
    while not end.fired:
        assert time.monotonic() < limit, "the deadline never fired"
        time.sleep(0.01)
    a, b = socket.socketpair()
    try:
        a.settimeout(5)
        b.sendall(b"late")
        t0 = time.monotonic()
        end.watch(types.SimpleNamespace(sock=a))   # (a connection made after its deadline)
        try:
            got = a.recv(10)
        except OSError:
            got = b""
        assert got in (b"", b"late") and time.monotonic() - t0 < 2, got
        if got == b"late":   # (some systems still hand over what had come: then the end)
            try:
                got = a.recv(10)
            except OSError:
                got = b""
            assert got == b"", got
    finally:
        a.close()
        b.close()
        end.cancel()
    # (fired, so it has passed: on Windows before Python 3.13 a timer may fire up to a
    # tick of the coarse monotonic clock early)
    assert end.left() < 2 * time.get_clock_info("monotonic").resolution, end.left()
    print("a deadline that passed before the connection was made ends its reads at once  OK")


def test_call_answers():
    s = Stand()
    try:
        r = fleetnet.call(s.url, "GET", "/ok", token="s2n_t", plain_ok=True,
                          headers={"X-Ser2net-Acting-User": "op", "Authorization": "x"})
        assert (r.status, r.data, r.tls, r.fingerprint) == (200, {"a": 1}, "", ""), r
        assert r.date is not None and abs(r.date - time.time()) < 60, r.date
        hdrs = s.httpd.seen[-1][1]
        assert hdrs["Authorization"] == "Bearer s2n_t" and hdrs["User-Agent"] == USER_AGENT
        assert hdrs["X-Ser2net-Acting-User"] == "op" and hdrs["Accept"] == "application/json"
        # no JSON / no UTF-8: None, the status kept; a Date that is none: None
        for path in ("/text", "/not-utf8"):
            r = fleetnet.call(s.url, "GET", path, plain_ok=True)
            assert r.status == 200 and r.data is None, (path, r)
        assert r.headers == {"content-type": "application/json"}, r.headers
        r = fleetnet.call(s.url, "GET", "/bad-date", plain_ok=True)
        assert (r.status, r.data, r.date) == (200, {}, None), r
        # closed without an answer
        e = raises("unreachable", fleetnet.call, s.url, "GET", "/close", plain_ok=True)
        assert "closed" in str(e).lower() or "without response" in str(e), str(e)
        # an answer that stalls after its headers ends by the call's deadline, not by the
        # read's own timeout (5 s): the connection kept open (Windows, before 3.7.2: the
        # read already waiting ran to its timeout) or closed with the answer (before 3.7.2:
        # the deadline had no socket to end, on every system)
        for path in ("/stall", "/stall-close"):
            t0 = time.monotonic()
            e = raises("unreachable", fleetnet.call, s.url, "GET", path, plain_ok=True,
                       timeout=5, deadline=0.5)
            took = time.monotonic() - t0
            assert str(e) == "no whole answer within 0.5 s", (path, str(e))
            assert took < 3, (path, took)
        # a refused token
        e = raises("token-refused", fleetnet.call, s.url, "GET", "/refused", token="t",
                   plain_ok=True)
        assert e.status == 401
        # a POST carries its JSON body
        r = fleetnet.call(s.url, "GET", "/ok", plain_ok=True, body={"k": "v"})
        assert r.status == 200 and s.httpd.seen[-1][1]["Content-Type"] == "application/json"
    finally:
        s.close()
    print("call(): an answer that is no JSON or no UTF-8 is None, a Date that is none is "
          "None, closed without an answer is unreachable, a stalled answer ends by the "
          "deadline, a refused token  OK")


def test_wait_for_the_answer():
    """`wait`: a longer wait for the answer than for the connection."""
    def slow(_request):
        time.sleep(1.2)
        return http_answer("HTTP/1.1 200 OK", b'{"state": "current"}')
    s = Raw(slow)
    url = f"http://127.0.0.1:{s.port}"
    try:
        raises("unreachable", fleetnet.call, url, "POST", "/x", plain_ok=True, timeout=0.4,
               deadline=0.8)
        r = fleetnet.call(url, "POST", "/x", plain_ok=True, timeout=0.4, deadline=0.8, wait=20.0)
        assert (r.status, r.data) == (200, {"state": "current"}), r
    finally:
        s.close()
    print("an answer that takes longer than a connection may: with `wait` it is read  OK")


def test_open_stream():
    s = Stand()
    try:
        e = raises("plain-http", fleetnet.open_stream, s.url, "/download", token="t")
        assert s.httpd.seen == [], "nothing sent without the tick"
        st = fleetnet.open_stream(s.url, "/download", token="s2n_t", plain_ok=True,
                                  headers={"X-Ser2net-Acting-User": "op"})
        try:
            assert st.status == 200 and st.data is None, st.status
            assert st.headers["content-disposition"] == 'attachment; filename="x.bin"'
            got = b""
            while chunk := st.read(4096):
                got += chunk
            assert got == b"0123456789" * 5000, len(got)
        finally:
            st.close()
        hdrs = s.httpd.seen[-1][1]
        assert hdrs["Authorization"] == "Bearer s2n_t" and hdrs["Accept"] == "*/*"
        assert hdrs["X-Ser2net-Acting-User"] == "op"
        # another answer: its JSON (closed already), or None
        st = fleetnet.open_stream(s.url, "/missing", token="t", plain_ok=True)
        assert (st.status, st.data) == (404, {"error": "not_found",
                                              "detail": "no such file"}), st.data
        st = fleetnet.open_stream(s.url, "/missing-text", token="t", plain_ok=True)
        assert (st.status, st.data) == (404, None)
        e = raises("redirect", fleetnet.open_stream, s.url, "/redirect", token="t",
                   plain_ok=True)
        assert e.status == 301
        e = raises("token-refused", fleetnet.open_stream, s.url, "/refused", token="t",
                   plain_ok=True)
        assert e.status == 401
        raises("unreachable", fleetnet.open_stream, s.url, "/close", token="t", plain_ok=True)
        # an answer that closes the connection (http.client takes the socket from conn):
        # the download's own read timeout holds (not the connection's 5 s) ...
        st = fleetnet.open_stream(s.url, "/dribble-close", token="t", plain_ok=True,
                                  timeout=5, read_timeout=0.5)
        try:
            assert st.read(10) == b"x"
            t0 = time.monotonic()
            try:
                got = st.read(10)
            except OSError as e:
                got = e
            took = time.monotonic() - t0
            assert isinstance(got, OSError) and str(got) == "timed out", got
            assert took < 3, took
        finally:
            st.close()
        # ... and wake() ends a read under way in another thread at once
        if sys.platform == "win32":
            print("SKIP: wake() of a read already waiting: Windows does not end it when its "
                  "socket is shut down (a download's keep-alive frames bound it)")
        else:
            st = fleetnet.open_stream(s.url, "/dribble-close", token="t", plain_ok=True,
                                      read_timeout=30)
            out = {}

            def reader():
                try:
                    out["got"] = st.read(10)
                except OSError as e:
                    out["got"] = e
            try:
                assert st.read(10) == b"x"
                th = threading.Thread(target=reader, daemon=True)
                th.start()
                th.join(0.3)
                assert th.is_alive(), f"the read did not wait: {out}"
                t0 = time.monotonic()
                st.wake()
                th.join(10)
                assert not th.is_alive() and time.monotonic() - t0 < 3, out
                assert out["got"] == b"" or isinstance(out["got"], OSError), out
            finally:
                st.close()
    finally:
        s.close()
    print("open_stream(): plain HTTP only with the tick, a download read as it comes, "
          "another answer read as its JSON (or None), a redirect, a refused token, closed "
          "without an answer; an answer that closes the connection: the download's read "
          "timeout, wake() ends a read under way  OK")


def test_certificate_unreachable():
    url = f"https://127.0.0.1:{free_port()}"
    e = raises("unreachable", fleetnet.certificate, url, timeout=3)
    assert str(e), e
    print("certificate(): nothing listens: unreachable  OK")


def test_tls_second_connection():
    if not need("cryptography", what="a node whose second (CA-checked) connection fails"):
        return
    from tests._pki import TestCA

    tmp = tempfile.mkdtemp(prefix="s2n-fleetnet-")
    try:
        ca = TestCA(tmp)
        cert, key = ca.issue(tmp, "one", ["127.0.0.1"], self_signed=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        lsock = socket.socket()
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        port = lsock.getsockname()[1]

        def once():   # one TLS handshake, then nothing listens any more
            c, _ = lsock.accept()
            lsock.close()
            try:
                with ctx.wrap_socket(c, server_side=True) as t:
                    t.settimeout(5)
                    t.recv(1)
            except OSError:
                pass
        th = threading.Thread(target=once, daemon=True)
        th.start()
        e = raises("unreachable", fleetnet.call, f"https://127.0.0.1:{port}", "GET",
                   "/api/v1/info", token="s2n_secret", pin="00" * 32, timeout=3)
        assert e.fingerprint == "", e.fingerprint
        th.join(10)

        # the scan: a TLS server that is not ser2netweb is not asked again in plain HTTP
        class NotUs(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.hits.append(self.path)
                body = b'{"status": "ok"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        srv = _Quiet(("127.0.0.1", 0), NotUs)
        srv.hits = []
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            got = asyncio.run(fleetnet.probe("127.0.0.1", srv.server_address[1], 3.0))
            assert got is None and srv.hits == ["/api/v1/health"], (got, srv.hits)
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("a node whose certificate is not the one confirmed and that refuses the second, "
          "CA-checked connection: unreachable; a TLS server that is not ser2netweb is not "
          "asked again over plain HTTP  OK")


def test_probe_answers():
    body = json.dumps(HEALTH).encode()
    chunked = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
               + b"%x;ext=1\r\n%s\r\n" % (5, body[:5]) + b"%x\r\n%s\r\n" % (
                   len(body) - 5, body[5:]) + b"0\r\n\r\n")
    cases = {
        "too large": (lambda _r: b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
                      + b" " * (fleetnet.PROBE_REPLY_MAX + 10), None),
        "another status": (lambda _r: http_answer("HTTP/1.1 503 Busy", body), None),
        "no status": (lambda _r: b"\r\n\r\n" + body, None),
        "chunked": (lambda _r: chunked, 4),
        "broken chunks": (lambda _r: b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                          b"\r\nzz\r\n" + body, None),
        "no JSON": (lambda _r: http_answer("HTTP/1.1 200 OK", b"<html>"), None),
        "no UTF-8": (lambda _r: http_answer("HTTP/1.1 200 OK", b"\xff\xfe"), None),
        "not an object": (lambda _r: http_answer("HTTP/1.1 200 OK", b"[1, 2]"), None),
        "not ser2netweb": (lambda _r: http_answer("HTTP/1.1 200 OK", b'{"status": "ok"}'),
                           None),
        "no answer": (lambda _r: None, None),
    }
    for what, (answer, mappings) in cases.items():
        r = Raw(answer)
        try:
            t0 = time.monotonic()
            got = asyncio.run(fleetnet.probe("127.0.0.1", r.port, 0.5))
            took = time.monotonic() - t0
        finally:
            r.close()
        if mappings is None:
            assert got is None, (what, got)
        else:
            assert got == {"address": "127.0.0.1", "port": r.port, "scheme": "http",
                           "url": f"http://127.0.0.1:{r.port}", "fingerprint": "",
                           "mappings": mappings}, (what, got)
        assert took < 8, (what, took)
        assert all(q.startswith(b"GET /api/v1/health HTTP/1.1\r\n") for q in r.requests), \
            (what, r.requests)
    assert fleetnet._unchunk(b"3\r\nabc\r\n0\r\n\r\n") == b"abc"
    assert fleetnet._unchunk(b"3\r\nabc\r\n") == b"abc", "no last chunk: what came"
    assert fleetnet._unchunk(b"x\r\n") == b""
    print("the scan's probe: an answer too large, another status, none, a chunked answer "
          "(and a broken one), no JSON, no UTF-8, not an object, not ser2netweb, no answer "
          "in time  OK")


def test_probe_unreachable_and_progress():
    # an address a connection can't be made to (not refused: an error of its own)
    t0 = time.monotonic()
    assert asyncio.run(fleetnet.probe("255.255.255.255", 8080, 1.0)) is None
    assert time.monotonic() - t0 < 6
    # nothing listens: None at once
    assert asyncio.run(fleetnet.probe("127.0.0.1", free_port(), 1.0)) is None

    # a close that fails is let go
    class Writer:
        closed = False

        def close(self):
            self.closed = True

        async def wait_closed(self):
            raise ConnectionResetError("reset")
    w = Writer()
    asyncio.run(fleetnet._close(w))
    assert w.closed

    # the scan's progress: after each probe, the last one with every probe done
    seen = []
    r = Raw(lambda _r: http_answer("HTTP/1.1 200 OK", json.dumps(HEALTH).encode()))
    try:
        targets = [("127.0.0.1", r.port), ("127.0.0.1", free_port())]
        found = asyncio.run(fleetnet.scan(targets, parallel=1, timeout=1.0,
                                          progress=lambda d, t: seen.append((d, t))))
    finally:
        r.close()
    assert seen == [(1, 2), (2, 2)], seen
    assert [(f["port"], f["scheme"]) for f in found] == [(r.port, "http")], found
    print("the scan's probe: an address that can't be reached and one where nothing listens "
          "are None; a close that fails is let go; the scan's progress after each probe  OK")


def main():
    test_where_and_reasons()
    test_deadline_before_connection()
    test_call_answers()
    test_wait_for_the_answer()
    test_open_stream()
    test_certificate_unreachable()
    test_tls_second_connection()
    test_probe_answers()
    test_probe_unreachable_and_progress()
    print("\nPASS: the Fleet updates page's requests")


if __name__ == "__main__":
    main()
