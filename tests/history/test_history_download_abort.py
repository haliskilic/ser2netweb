"""A download that fails on the way reaches the client broken, never as a complete answer.

A history download is streamed as it is made. GuardMiddleware is a plain ASGI middleware
(since 3.6.0): when the body's iterator raises in the middle (the exporter can't read the
history on: a block damaged, a segment deleted meanwhile), the connection is aborted and
the client sees an incomplete chunked answer, instead of the end of a 200 that looks whole
(what Starlette's BaseHTTPMiddleware made of it). Checked against a real server (uvicorn),
over a socket:

  * a whole download (text, raw archive) arrives complete;
  * the same download with a segment deleted after it began breaks off: http.client raises
    IncompleteRead (or the connection is reset), and all.log says "broken off";
  * the answers otherwise stay as they were: the security headers on a download, on a page,
    on the REST API's refusal and on a body over the limit (413), the CSRF cookie on a page.

Run: python3 tests/history/test_history_download_abort.py
"""
import http.client
import os
import random
import socket
import time

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Server

from ser2netweb.history.store import HistoryStore
from ser2netweb.web import auth

TOKEN = "s2n_history_download_abort_token"
KEY = "m-a000000000aa"   # a line that is gone (its folder only: no store writes it)
SEGMENTS = 8
# The raw archive's segments for its broken-off download. Its export reads ahead of what it
# sends: up to 16 pieces in its queue (3 a segment: about 5 segments of 1 MB), the one in
# its hand, the one the server is sending, and what the server's socket buffers take (some
# MB on Linux): 8 to 12 segments, measured with this client and a 3 s pause before the
# delete. With SEGMENTS, a moment's pause let it read the newest segment before it was
# gone, and the archive came whole (ubuntu py3.11, CI).
RAW_SEGMENTS = 24


def write_history(data_dir: str, count: int = SEGMENTS) -> None:
    """About `count` MB of traffic that doesn't compress, in `count` segments."""
    folder = os.path.join(data_dir, "history", KEY)
    st = HistoryStore(folder, KEY, limit=200 * 1024 * 1024, label="gone-line", kind="mapping",
                      segment_bytes=1024 * 1024)
    sid = st.open_session("raw", "10.0.0.1:1000", "op", "operator")
    rng = random.Random(3)
    for _ in range(count * 260):
        st.from_device(rng.randbytes(4000))
    st.close_session(sid, "client-closed")
    st.close()


def segments(data_dir: str) -> list:
    folder = os.path.join(data_dir, "history", KEY)
    return sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".s2h"))


class _SmallBuffer(http.client.HTTPConnection):
    """A client whose receive buffer is small: the server can't run far ahead of what it
    reads (it waits for the socket)."""

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32 * 1024)
        self.sock.settimeout(self.timeout)
        self.sock.connect((self.host, self.port))


def get(srv, path, token=TOKEN, small=False):
    conn = (_SmallBuffer if small else http.client.HTTPConnection)("127.0.0.1", srv.port,
                                                                   timeout=60)
    conn.request("GET", path, headers={"Authorization": f"Bearer {token}"} if token else {})
    return conn, conn.getresponse()


def remove(path: str) -> None:
    for _ in range(100):   # (Windows: the server may have it open for a moment)
        try:
            os.remove(path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.remove(path)


def test_whole_downloads(srv) -> None:
    for fmt, least in (("text", 20 * 1024 * 1024), ("raw", 7 * 1024 * 1024)):
        conn, resp = get(srv, f"/api/v1/history/{KEY}/export?format={fmt}")
        assert resp.status == 200, (fmt, resp.status)
        body = resp.read()
        conn.close()
        assert len(body) > least, (fmt, len(body))
        for name in ("content-security-policy", "x-frame-options", "x-content-type-options"):
            assert resp.getheader(name), (fmt, name)
        assert resp.getheader("cache-control") == "no-store", resp.getheader("cache-control")
        assert resp.getheader("transfer-encoding") == "chunked", resp.getheaders()
    print("whole downloads (text, raw archive) arrive complete, with the security headers  OK")


def test_broken_off(srv) -> None:
    for fmt in ("text", "raw"):
        files = segments(srv.data)
        conn, resp = get(srv, f"/api/v1/history/{KEY}/export?format={fmt}", small=True)
        assert resp.status == 200, resp.status
        first = resp.read(64 * 1024)
        assert first, fmt
        remove(files[-1])   # (the newest segment: the export is far from it)
        broken = None
        try:
            while resp.read(256 * 1024):
                pass
        except (http.client.IncompleteRead, ConnectionError) as e:
            broken = e
        conn.close()
        assert broken is not None, f"{fmt}: the download ended as if it were whole"
        end = time.monotonic() + 10
        while "broken off" not in srv.output() and time.monotonic() < end:
            time.sleep(0.1)
        assert f"/api/v1/history/{KEY}/export -> broken off (ExportError" in srv.output(), \
            srv.output()[-1500:]
        print(f"{fmt}: a segment deleted on the way: the client sees {type(broken).__name__}, "
              "all.log says broken off  OK")
        if fmt == "text":   # (the raw archive takes a line with all its segments again)
            write_again(srv.data, RAW_SEGMENTS)


def write_again(data_dir: str, count: int = SEGMENTS) -> None:
    folder = os.path.join(data_dir, "history", KEY)
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
    os.rmdir(folder)
    write_history(data_dir, count)


def test_other_answers(srv) -> None:
    conn, resp = get(srv, "/api/v1/history", token="s2n_wrong")
    assert resp.status == 401 and resp.getheader("content-security-policy"), resp.status
    assert resp.getheader("www-authenticate") == "Bearer"
    resp.read()
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
    conn.request("GET", "/login")
    resp = conn.getresponse()
    page = resp.read()
    assert resp.status == 200 and b"<form" in page, resp.status
    assert resp.getheader("x-frame-options") == "DENY"
    cookies = [v for k, v in resp.getheaders() if k.lower() == "set-cookie"]
    assert any("csrf" in c and "HttpOnly" in c for c in cookies), cookies
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
    body = b"x" * (3 * 1024 * 1024)
    conn.request("PUT", "/api/v1/pools", body=body,
                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 413 and resp.getheader("content-security-policy"), resp.status
    conn.close()
    print("other answers as before: the REST API's 401, a page with its CSRF cookie, 413 for "
          "a body over the limit, each with the security headers  OK")


def test_client_gone() -> None:
    """until_gone: a client that goes away before an answer's end ends the handling (a
    quiet stream that sends nothing would never notice otherwise: Starlette 0.46 with an
    ASGI 2.4 server); not after the answer's end (a background task), not before the head
    or while the handler takes the body; a cancel from outside still goes through."""
    import asyncio

    from ser2netweb.web.server import until_gone

    def scope(body: bool = False) -> dict:
        return {"type": "http", "method": "POST" if body else "GET",
                "headers": [(b"content-length", b"5")] if body else []}

    async def case(handler, body=False, gone_after=0.2):
        msgs: asyncio.Queue = asyncio.Queue()
        if body:
            msgs.put_nowait({"type": "http.request", "body": b"hello", "more_body": False})
        else:
            msgs.put_nowait({"type": "http.request", "body": b"", "more_body": False})

        async def receive():
            return await msgs.get()

        sent: list = []

        async def send(m):
            sent.append(m)

        async def leave():
            await asyncio.sleep(gone_after)
            msgs.put_nowait({"type": "http.disconnect"})
        leaver = asyncio.ensure_future(leave())
        try:
            await asyncio.wait_for(until_gone(handler, scope(body), receive, send), 5)
        finally:
            leaver.cancel()
        return sent

    ended: list = []

    async def quiet(receive, send):   # (a live stream with nothing to send)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            await asyncio.sleep(3600)
        finally:
            ended.append("closed")

    async def background(receive, send):   # (the answer whole, then a background task)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        await asyncio.sleep(0.5)   # (the client left meanwhile)
        ended.append("background done")

    async def reads_body(receive, send):
        await asyncio.sleep(0.1)
        got = await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": got["body"], "more_body": False})
        ended.append("echoed")

    async def main_() -> None:
        sent = await case(quiet)
        assert ended == ["closed"] and sent[0]["status"] == 200, (ended, sent)
        await case(background, gone_after=0.1)
        assert ended[-1] == "background done", ended
        sent = await case(reads_body, body=True, gone_after=0.6)
        assert ended[-1] == "echoed" and sent[-1]["body"] == b"hello", (ended, sent)
        outer = asyncio.ensure_future(case(quiet, gone_after=3600))
        await asyncio.sleep(0.2)
        outer.cancel()
        try:
            await outer
            raise AssertionError("a cancel from outside goes through")
        except asyncio.CancelledError:
            pass
        assert ended[-1] == "closed", ended

    asyncio.run(main_())
    print("a client gone before an answer's end ends its handling (a quiet stream too), not "
          "after its end (a background task), not while the handler takes the body; a cancel "
          "from outside goes through  OK")


def main() -> None:
    test_client_gone()
    srv = Server({"users": [{"username": "admin", "role": "admin", "pwd_version": 1,
                             "password_hash": auth.hash_password("abort-test-pass-1")}],
                  "api_token_hash": auth.hash_token(TOKEN), "api_token_role": "operator",
                  "mappings": []})
    write_history(srv.data)
    assert len(segments(srv.data)) >= SEGMENTS - 1, segments(srv.data)
    with srv:
        # (broken first: a whole download before it would leave the line's blocks in the
        # process's block cache, and a segment deleted then would not be missed: what the
        # export sends is still whole)
        test_broken_off(srv)
        write_again(srv.data)
        test_whole_downloads(srv)
        test_other_answers(srv)
    print("\nPASS: a download that fails on the way breaks off")


if __name__ == "__main__":
    main()
