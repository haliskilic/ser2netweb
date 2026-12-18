"""ser2netweb/web/starlette_compat.py: the copy of Starlette's RequestBodyLimitMiddleware in
the cases test_starlette_compat.py doesn't reach, each also run against Starlette's own
(1.6+) where it is installed, which must answer the same:

  * a WebSocket or lifespan scope passes through untouched (no limit in its scope);
  * limits nested in one request: the inner one (a route's) counts for the body the outer
    one reads, also when the body was read before the inner one was reached;
  * a body found too large once the response has started: the error propagates (no
    second response start);
  * a limit a scope had already is put back afterwards; one the middleware set is gone;
  * a Content-Length that is no number counts as none: the body is limited as it is read.

In-process ASGI calls only (binds nothing).

Run: python3 tests/web/test_body_limit_copy.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from starlette.exceptions import HTTPException

from ser2netweb.web import starlette_compat as sc

KEY = sc.MAX_BODY_SIZE_SCOPE_KEY


def implementations():
    """(name, middleware class): the copy, and Starlette's own where it has one."""
    out = [("copy", sc._CopyRequestBodyLimitMiddleware)]
    try:
        from starlette.middleware.body_limit import RequestBodyLimitMiddleware
    except ImportError:
        pass
    else:
        out.append(("starlette", RequestBodyLimitMiddleware))
    return out


def scope(kind: str = "http", content_length: str | None = None, **extra) -> dict:
    headers = [(b"host", b"t")]
    if content_length is not None:
        headers.append((b"content-length", content_length.encode()))
    return {"type": kind, "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": "/", "raw_path": b"/", "query_string": b"",
            "root_path": "", "headers": headers, "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 80), **extra}


async def run(app, sc_, chunks):
    """Call `app` with these body chunks: (status, body, the messages sent)."""
    messages = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
                for i, c in enumerate(chunks)]
    sent: list = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(sc_, receive, send)
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1, sent
    return starts[0]["status"], b"".join(m.get("body", b"") for m in sent
                                         if m["type"] == "http.response.body"), sent


async def read_body(receive) -> bytes:
    body = b""
    while True:
        m = await receive()
        body += m.get("body", b"")
        if not m.get("more_body"):
            return body


def endpoint(seen: list):
    """An ASGI endpoint that reads the whole body and answers its length."""
    async def app(scope_, receive, send):
        seen.append(dict(scope_))
        body = await read_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": str(len(body)).encode()})
    return app


def test_other_scopes_pass_through():
    for name, mw in implementations():
        seen: list = []

        async def inner(scope_, receive, send):
            seen.append((scope_, await receive()))
            await send({"type": "websocket.close", "code": 1000})

        out: list = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(m):
            out.append(m)

        for kind in ("websocket", "lifespan"):
            s = scope(kind)
            asyncio.run(mw(inner, max_body_size=5)(s, receive, send))
            assert KEY not in s and seen[-1][0] is s, (name, kind, s)
        assert out == [{"type": "websocket.close", "code": 1000}] * 2, (name, out)
    print("a WebSocket / lifespan scope passes through untouched  OK")


def test_nested_limits():
    results = {}
    for name, mw in implementations():
        got = []
        # a route's own limit (inner) under the application's (outer)
        app = mw(mw(endpoint([]), max_body_size=10), max_body_size=100)
        got.append(asyncio.run(run(app, scope(content_length="50"), [b"x" * 50]))[:2])
        got.append(asyncio.run(run(app, scope(), [b"x" * 6, b"x" * 6]))[:2])
        got.append(asyncio.run(run(app, scope(content_length="8"), [b"x" * 8]))[:2])
        # a larger inner limit: the outer one's place is taken by it
        app = mw(mw(endpoint([]), max_body_size=1000), max_body_size=100)
        got.append(asyncio.run(run(app, scope(content_length="500"), [b"x" * 500]))[:2])

        # the body was read (in part) before the inner limit was reached
        async def reads_first(scope_, receive, send, _inner=mw(endpoint([]), max_body_size=10)):
            first = await receive()
            assert first["type"] == "http.request"

            async def rest():
                return {"type": "http.request", "body": b"", "more_body": False}
            await _inner(scope_, rest, send)

        app = mw(reads_first, max_body_size=100)
        got.append(asyncio.run(run(app, scope(), [b"x" * 50]))[:2])
        got.append(asyncio.run(run(app, scope(), [b"x" * 9]))[:2])
        results[name] = got
    want = [(413, b"Content Too Large"), (413, b"Content Too Large"), (200, b"8"),
            (200, b"500"), (413, b"Content Too Large"), (200, b"0")]
    for name, got in results.items():
        assert got == want, (name, got)
    print(f"nested limits: the inner one counts, also for a body read before it "
          f"({' = '.join(results)})  OK")


def test_too_large_after_the_response_started():
    for name, mw in implementations():
        async def starts_then_reads(scope_, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await read_body(receive)

        sent: list = []
        messages = [{"type": "http.request", "body": b"x" * 20, "more_body": False}]

        async def receive():
            return messages.pop(0)

        async def send(m):
            sent.append(m)

        try:
            asyncio.run(mw(starts_then_reads, max_body_size=10)(scope(), receive, send))
        except HTTPException as e:
            assert e.status_code == 413, (name, e)
        else:
            raise AssertionError(f"{name}: no error for a body too large after the start")
        assert [m["type"] for m in sent] == ["http.response.start"], (name, sent)
    print("a body too large once the response started: the error propagates, no second "
          "response  OK")


def test_scope_limit_put_back():
    for name, mw in implementations():
        seen: list = []
        s = scope(content_length="4", **{KEY: 7})
        status, body, _sent = asyncio.run(run(mw(endpoint(seen), max_body_size=5), s, [b"abcd"]))
        assert (status, body) == (200, b"4") and seen[0][KEY] == 5, (name, status, seen)
        assert s[KEY] == 7, (name, s.get(KEY))
        s = scope(content_length="4")
        asyncio.run(run(mw(endpoint([]), max_body_size=5), s, [b"abcd"]))
        assert KEY not in s, (name, s)
    print("the scope's own limit is put back afterwards, one set here removed  OK")


def test_content_length_that_is_no_number():
    for name, mw in implementations():
        app = mw(endpoint([]), max_body_size=10)
        assert asyncio.run(run(app, scope(content_length="lots"), [b"x" * 8]))[:2] == \
            (200, b"8"), name
        assert asyncio.run(run(app, scope(content_length="lots"), [b"x" * 6, b"x" * 6]))[:2] \
            == (413, b"Content Too Large"), name
        assert asyncio.run(run(app, scope(content_length="3"), [b"x" * 8]))[:2] == \
            (200, b"8"), (name, "a Content-Length below the limit: the body read counts")
    print("a Content-Length that is no number: limited as the body is read  OK")


def main():
    test_other_scopes_pass_through()
    test_nested_limits()
    test_too_large_after_the_response_started()
    test_scope_limit_put_back()
    test_content_length_that_is_no_number()
    print("\nPASS: the copy of Starlette's body limit, its other cases")


if __name__ == "__main__":
    main()
