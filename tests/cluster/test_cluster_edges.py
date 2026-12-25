"""The cluster's discovery and peer calls at their edges (ser2netweb/engine/cluster.py),
next to test_cluster_peer_calls.py: stand-in peers on 127.0.0.1, injected sockets and
transports - nothing here binds a wildcard address or broadcasts.

  * streamed answers (a peer's traffic history download): a frame of an unknown kind, a
    first frame that is not the head, a head that is not a JSON object, a second head -
    each refused; read() after the end frame stays at the end; an answer to an unsigned
    or raw-key request gets no stream signer;
  * open_stream: only to a known peer at a valid address whose id this node learned
    (signed requests); a signed JSON answer counts (also a 400 refusal), an unsigned one
    doesn't, a broken stream head or a peer that is down gives nothing;
  * download_peer: only signed, to a known peer; the status of an answer other than 200
    (also 204), the body passed on in chunks up to its limit - beyond it, an answer that
    stops coming or is cut off before its Content-Length, or a peer that is down: OSError;
  * what a peer's answer teaches: a signing node that takes a request for a replayed one
    (asked once more, then given up), a manual peer that takes the raw key once but
    refuses it later as a signing node ("upgraded"), an auto-discovered older node that
    refuses the raw key, the previous key tried with an older node during a key change,
    an older node that says it signs now; a reply that is no JSON or stops coming is a
    problem the fleet view shows; a signed call is never made with the raw key;
  * no requests once the cluster is off on this node; requests after the interpreter
    began to shut down (its thread pool gone) give nothing instead of raising;
  * bounds: node ids heard (512, the oldest half dropped), runs per id (4), problems
    remembered (256), nonces (a request dated at or before an evicted nonce fails closed);
  * beacons: odd node ids go on the wire as a digest; a beacon address without a packet
    source; two auto entries at one address (the newer kept); a manual entry that can't
    be parsed is skipped;
  * discovery start: a UDP port that can't be bound or a listener that can't be made -
    discovery off with the reason, the socket closed; the beacon loop survives a send
    that fails; two restarts at once leave one socket; no transport, no beacons; without psutil only the global broadcast.

Run: python3 tests/cluster/test_cluster_edges.py
"""
import asyncio
import concurrent.futures
import contextlib
import errno
import hashlib
import http.server
import io
import json
import os
import socket
import sys
import threading
import time
import types
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.config import AppConfig, ClusterSettings
from ser2netweb.engine import cluster as cluster_mod
from ser2netweb.engine.cluster import (AUTH_HEADER, FRAME_DATA, FRAME_END, FRAME_HEAD, KEY_HEADER,
                                       STREAM_TYPE, ClusterDiscovery, PeerAuth, PeerStream,
                                       StreamSigner, _BeaconProtocol, _Nonces, _sign,
                                       key_header_matches, wire_id)

KEY = "edge-shared-key-0001"
OLD_KEY = "edge-previous-key-0002"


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


class Peer:
    """An HTTP server on 127.0.0.1 standing in for a peer: answer(peer, req) -> (status,
    headers, body); a "Content-Length" header given is sent as it is, and "X-Stall" holds
    the connection open after the body until `release` is set (an answer that stops
    coming). `node` checks and signs as a current node does (signed())."""

    def __init__(self, answer, key=KEY, instance_id="peer2222", **cluster):
        cfg = AppConfig()
        cfg.instance_id = instance_id
        cfg.cluster = ClusterSettings(enabled=True, key=key, **cluster)
        self.node = ClusterDiscovery(cfg, lambda m: None)
        self.answer, self.requests = answer, []
        self.release = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = {"method": self.command, "path": self.path, "headers": self.headers,
                       "body": self.rfile.read(n) if n else b""}
                outer.requests.append(req)
                status, headers, body = outer.answer(outer, req)
                self.send_response(status)
                headers = dict(headers)
                stall = headers.pop("X-Stall", None)
                headers.setdefault("Content-Length", str(len(body)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
                if stall:
                    self.wfile.flush()
                    outer.release.wait(20)

            do_GET = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def check(self, req) -> PeerAuth:
        path, _sep, query = req["path"].partition("?")
        return self.node.check_request(req["method"], urllib.parse.unquote(path), query,
                                       req["body"], req["headers"], "127.0.0.1")

    def kinds(self):
        """How each request authenticated: "auth" (signed), "key:<which>" (the raw key)."""
        out = []
        for r in self.requests:
            if r["headers"].get(AUTH_HEADER):
                out.append("auth")
            else:
                raw = r["headers"].get(KEY_HEADER)
                out.append("key:" + ("new" if key_header_matches(KEY, raw) else
                                     "old" if key_header_matches(OLD_KEY, raw) else "?"))
        return out

    def close(self):
        self.release.set()
        self.srv.shutdown()
        self.srv.server_close()


def signed(ok_answer):
    """An answer as a current node gives it: refusals signed when the signature was
    valid, ok_answer(peer, auth, req) -> (status, headers, body) signed for the request
    (a stream is signed frame by frame instead)."""
    def answer(peer, req):
        a = peer.check(req)
        if not a.ok:
            body = json.dumps({"error": "forbidden", "reason": a.reason}).encode()
            return 403, {AUTH_HEADER: peer.node.reply_auth(a, 403, body)}, body
        status, headers, body = ok_answer(peer, a, req)
        if headers.get("Content-Type") != STREAM_TYPE:
            headers = {**headers, AUTH_HEADER: peer.node.reply_auth(a, status, body)}
        return status, headers, body
    return answer


def node(peers=(), key=KEY, log=None, instance_id="self0000", **cluster):
    cfg = AppConfig()
    cfg.instance_id = instance_id
    # fixed port: discovery only starts on stand-in sockets here (FakeSock), nothing binds it
    cfg.cluster = ClusterSettings(enabled=True, key=key, discovery_port=41750, peers=list(peers),
                                  **cluster)
    return ClusterDiscovery(cfg, log or (lambda m: None))


def beacon(key=KEY, **fields):
    payload = {"v": 1, "id": "peer1111", "name": "edge", "ip": "10.0.0.5", "port": 8080,
               "scheme": "http", "t": time.time(), **fields}
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return json.dumps({"d": body, "s": _sign(key, body)}).encode()


# --------------------------------------------------------------------------------------
# streamed answers
# --------------------------------------------------------------------------------------
def stream_of(*frames, raw_tail=b""):
    s = StreamSigner(KEY, "ab" * 16, "peer2222")
    return io.BytesIO(b"".join(s.frame(k, p) for k, p in frames) + raw_tail)


def reader(data: io.BytesIO) -> PeerStream:
    return PeerStream(data, KEY, "ab" * 16, "peer2222")


def refused_read(fn, contains):
    try:
        fn()
    except OSError as e:
        assert contains in str(e), (contains, str(e))
        return
    raise AssertionError(f"not refused ({contains})")


def test_stream_frames():
    head = (FRAME_HEAD, b'{"rows": 2}')
    r = reader(stream_of(head, (FRAME_DATA, b"abc"), (FRAME_END, b"")))
    assert r.read_head() == {"rows": 2} and r.head == {"rows": 2}
    assert r.read() == b"abc" and r.read() is None and r.done
    assert r.read() is None, "after the end frame it stays at the end"

    r = reader(io.BytesIO(b"Z" + (3).to_bytes(4, "big") + b"abc" + b"0" * 64))
    refused_read(r.read_head, "not a streamed answer of a ser2netweb node")
    r = reader(io.BytesIO(FRAME_DATA + (cluster_mod.STREAM_FRAME_MAX + 1).to_bytes(4, "big")))
    refused_read(r.read_head, "not a streamed answer of a ser2netweb node")
    refused_read(reader(stream_of((FRAME_DATA, b"x"))).read_head, "without its head")
    for bad in (b"[1, 2]", b"\xff\xfe", b"not json", b"[" * 100000):
        refused_read(reader(stream_of((FRAME_HEAD, bad))).read_head,
                     "a head that is not JSON")
    r = reader(stream_of(head, head))
    r.read_head()
    refused_read(r.read, "a second head")

    d = node()
    for auth in (PeerAuth(ok=True, legacy=True, key=KEY), PeerAuth(ok=True, key=KEY, nonce=""),
                 PeerAuth(ok=True, key="", nonce="ab" * 16)):
        assert d.stream_signer(auth) is None, auth
    assert isinstance(d.stream_signer(PeerAuth(ok=True, key=KEY, nonce="ab" * 16)), StreamSigner)
    print("streams: unknown kinds, oversized frames, no head, a head that is no JSON object "
          "and a second head refused; the end stays the end; unsigned requests get no "
          "signer  OK")


def stream_answer(frames_of):
    """A stream answer: frames_of(head_json) -> list of (kind, payload)."""
    def ok(peer, a, req):
        s = peer.node.stream_signer(a)
        frames = frames_of()
        return 200, {"Content-Type": STREAM_TYPE}, b"".join(s.frame(k, p) for k, p in frames)
    return ok


def test_open_stream():
    mode = {"now": "stream"}

    def ok(peer, a, req):
        path = req["path"]
        if path == "/api/cluster/local":
            return 200, {}, b'{"id": "peer2222"}'
        if mode["now"] == "stream":
            return stream_answer(lambda: [(FRAME_HEAD, b'{"name": "h.pcapng"}'),
                                          (FRAME_DATA, b"\x0a\x0d\x0d\x0a"),
                                          (FRAME_END, b"")])(peer, a, req)
        if mode["now"] == "nohead":
            return stream_answer(lambda: [(FRAME_DATA, b"x"), (FRAME_END, b"")])(peer, a, req)
        if mode["now"] == "json":
            return 200, {"Content-Type": "application/json"}, b'{"rows": 0}'
        if mode["now"] == "refusal":
            return 400, {"Content-Type": "application/json"}, b'{"error": "bad range"}'
        raise AssertionError(mode)

    peer = Peer(signed(ok))
    plain = Peer(lambda p, req: (200, {AUTH_HEADER: "v2"}, b'{"rows": 1}'))
    down_port = _closed_port()
    d = node(peers=[f"127.0.0.1:{peer.port}", f"127.0.0.1:{plain.port}", "bad host:80",
                    f"127.0.0.1:{down_port}"])
    t, t_plain, t_bad, t_down = d.all_targets()

    async def run():
        # nothing sent before this node knows the peer's id (a signed request teaches it)
        assert await d.open_stream(t, "/api/cluster/history/download", {"line": "m1"}) == \
            (0, None, None) and peer.requests == []
        assert await d.open_stream({"scheme": "http", "ip": "10.9.9.9", "port": 1}, "/x", {}) \
            == (0, None, None), "not a known peer"
        assert await d.open_stream(t_bad, "/x", {}) == (0, None, None), "not a valid address"
        assert (await d.get_peer(t, "/api/cluster/local", signed=True))["id"] == "peer2222"

        status, data, stream = await d.open_stream(t, "/api/cluster/history/download",
                                                   {"line": "m1"}, actor="ayşe")
        try:
            assert (status, data) == (200, None) and stream.head == {"name": "h.pcapng"}
            assert stream.read() == b"\x0a\x0d\x0d\x0a" and stream.read() is None
        finally:
            stream.close()
        body = urllib.parse.parse_qs(peer.requests[-1]["body"].decode())
        assert body == {"line": ["m1"], "_actor": ["ayşe"],
                        "_actor_node": [cluster_mod.node_label(d.config.admin_ui)]}, body

        mode["now"] = "nohead"
        assert await d.open_stream(t, "/dl", {}) == (0, None, None), "a stream without its head"
        mode["now"] = "json"
        assert await d.open_stream(t, "/dl", {}) == (200, {"rows": 0}, None)
        mode["now"] = "refusal"
        assert await d.open_stream(t, "/dl", {}) == (400, {"error": "bad range"}, None), \
            "a signed refusal counts"

        # a peer whose JSON answer is not signed for the request: nothing
        d._links[cluster_mod._target_key(t_plain)] = cluster_mod._Link(id="peer3333")
        assert await d.open_stream(t_plain, "/dl", {}) == (0, None, None)
        assert len(plain.requests) == 1
        # ... nor does it for a signed call (an update relay's question)
        assert await d.get_peer(t_plain, "/api/cluster/local", signed=True) is None
        assert len(plain.requests) == 2 and d.peer_state(t_plain)["problem"] == "unsigned"
        # a peer that is down
        d._links[cluster_mod._target_key(t_down)] = cluster_mod._Link(id="peer4444")
        assert await d.open_stream(t_down, "/dl", {}) == (0, None, None)

        # the interpreter shutting down: its thread pool takes nothing new
        gone = concurrent.futures.ThreadPoolExecutor(1)
        gone.shutdown()
        d._executor = gone
        n = len(peer.requests)
        assert await d.open_stream(t, "/dl", {}) == (0, None, None)
        assert await d.get_peer(t, "/api/cluster/local") is None
        assert len(peer.requests) == n, "nothing sent"
        d._executor = None

        # the cluster turned off here: nothing is sent at all
        d.config.cluster.key = ""
        assert await d.open_stream(t, "/dl", {}) == (0, None, None)
        assert await d.get_peer(t, "/api/cluster/local") is None
        assert d.peer_state(t)["problem"] == "off" and len(peer.requests) == n
        await d.stop()
    try:
        asyncio.run(run())
    finally:
        peer.close()
        plain.close()
    print("open_stream: known peer, valid address, its id learned first; a stream read "
          "frame by frame, signed JSON (a 400 too) taken, unsigned / broken / down give "
          "nothing; a shut-down pool and a cluster turned off send nothing  OK")


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_download_peer():
    data = os.urandom(200_000)
    mode = {"now": "ok"}

    def answer(peer, req):
        m = mode["now"]
        if m == "ok":
            return 200, {}, data
        if m == "missing":
            return 404, {}, b'{"error": "no such file"}'
        if m == "empty":
            return 204, {}, b""
        if m == "stall":
            return 200, {"Content-Length": str(len(data)), "X-Stall": "1"}, data[:1000]
        if m == "cut":  # (then the connection closes: HTTP/1.0)
            return 200, {"Content-Length": str(len(data))}, data[:1000]
        raise AssertionError(m)

    peer = Peer(answer)
    down_port = _closed_port()
    d = node(peers=[f"127.0.0.1:{peer.port}", "bad host:80", f"127.0.0.1:{down_port}"])
    t, t_bad, t_down = d.all_targets()
    d.handle_datagram(beacon(id="old0001", ip="10.0.0.5", port=8080), ("10.0.0.5", 41750))
    t_old = next(x for x in d.all_targets() if x.get("id") == "old0001")

    async def run():
        got = []
        assert await d.download_peer(t, "/api/cluster/update/file", got.append, 1 << 20) == 200
        assert b"".join(got) == data and len(got) > 1, "passed on in chunks"
        assert peer.requests[-1]["headers"].get(AUTH_HEADER) and \
            not peer.requests[-1]["headers"].get(KEY_HEADER), "signed, never the raw key"
        got.clear()
        try:
            await d.download_peer(t, "/f", got.append, 100_000)
            raise AssertionError("past its limit")
        except OSError as e:
            assert str(e) == "the answer is larger than 100000 bytes", e
        assert sum(map(len, got)) <= 100_000
        mode["now"] = "missing"
        got.clear()
        assert await d.download_peer(t, "/f", got.append, 1 << 20) == 404 and got == [], \
            "the body of an answer other than 200 is not passed on"
        mode["now"] = "empty"
        assert await d.download_peer(t, "/f", got.append, 1 << 20) == 204 and got == []
        mode["now"] = "stall"
        t0 = time.monotonic()
        try:
            await d.download_peer(t, "/f", got.append, 1 << 20, timeout=0.5)
            raise AssertionError("an answer that stopped coming passed as whole")
        except OSError as e:
            assert str(e).startswith("the answer could not be read: "), e
        assert time.monotonic() - t0 < 10
        peer.release.set()
        # the connection closed before the Content-Length announced: no 200 (it was one)
        mode["now"] = "cut"
        got.clear()
        try:
            status = await d.download_peer(t, "/f", got.append, 1 << 20)
            raise AssertionError(f"an answer cut off after 1000 bytes passed as whole ({status})")
        except OSError as e:
            assert str(e) == (f"the answer was cut off after 1000 bytes, {len(data) - 1000} more "
                              "announced"), e
        assert sum(map(len, got)) == 1000
        try:
            await d.download_peer(t_down, "/f", got.append, 1 << 20)
            raise AssertionError("a peer that is down answered")
        except OSError as e:
            assert str(e), "says why"
        n = len(peer.requests)
        assert await d.download_peer({"scheme": "http", "ip": "10.9.9.9", "port": 9}, "/f",
                                     got.append, 1) == 0, "not a known peer"
        assert await d.download_peer(t_bad, "/f", got.append, 1) == 0, "not a valid address"
        assert await d.download_peer(t_old, "/f", got.append, 1) == 0, \
            "an older node (the raw key only) is sent nothing"
        assert await d.get_peer(t_old, "/api/cluster/local", signed=True) is None, \
            "nor a signed call: it would get the raw key"
        assert len(peer.requests) == n
        await d.stop()
    try:
        asyncio.run(run())
    finally:
        peer.close()
    print("download_peer: chunks up to the limit, signed only; 404 / 204 statuses, nothing "
          "passed on; stopped, cut off, too large, down: OSError; unknown, invalid or older "
          "peers: nothing sent  OK")


# --------------------------------------------------------------------------------------
# what answers teach
# --------------------------------------------------------------------------------------
def test_replayed_and_unreadable_answers():
    replay = Peer(lambda p, req: (403, {AUTH_HEADER: "v2"},
                                  b'{"error": "forbidden", "reason": "replay"}'))
    mode = {"now": "html"}

    def ok(peer, a, req):
        if mode["now"] == "html":
            return 200, {"Content-Type": "text/html"}, b"<html>a login page</html>"
        return 200, {"Content-Length": "5000", "X-Stall": "1"}, b'{"id": "peer2222", "m'
    other = Peer(signed(ok))
    logs = []
    d = node(peers=[f"127.0.0.1:{replay.port}", f"127.0.0.1:{other.port}"], log=logs.append)
    t_replay, t_other = d.all_targets()

    async def run():
        assert await d.get_peer(t_replay, "/api/cluster/local") is None
        assert replay.kinds() == ["auth", "auth"], "asked once more, then given up"
        assert d.peer_state(t_replay)["problem"] == "error"
        assert logs[-1].endswith("failed: it took a new request for a replayed one"), logs

        assert await d.get_peer(t_other, "/api/cluster/local") is None
        assert d.peer_state(t_other) == {"auth": "v2", "problem": "error",
                                         "previous_key": False}
        assert logs[-1].endswith("failed: not a ser2netweb cluster reply"), logs
        mode["now"] = "stall"
        assert await d.get_peer(t_other, "/api/cluster/local", timeout=0.5) is None
        other.release.set()
        assert d.peer_state(t_other)["problem"] == "error"
        assert "failed: reply not read: " in logs[-1], logs
        await d.stop()
    try:
        asyncio.run(run())
    finally:
        replay.close()
        other.close()
    print("answers: a replay refusal asked once more then given up; a reply that is no JSON "
          "or stops coming is an error the fleet view shows (logged)  OK")


def legacy_peer(accept=(), v2_on_key=False, v2_on_ok=False):
    """A node as releases up to 2.8.0 are (plain 403 for a signed request), accepting the
    raw keys in `accept`; v2_on_key: it refuses the raw key the way a signing node does;
    v2_on_ok: its answers say it understands signed requests."""
    def answer(peer, req):
        raw = req["headers"].get(KEY_HEADER)
        if raw is None:
            return 403, {}, b'{"error": "forbidden"}'
        if v2_on_key:
            return 403, {AUTH_HEADER: "v2"}, b'{"error": "forbidden", "reason": "legacy"}'
        if any(key_header_matches(k, raw) for k in accept):
            return 200, ({AUTH_HEADER: "v2"} if v2_on_ok else {}), b'{"id": "old", "mappings": []}'
        return 403, {}, b'{"error": "forbidden"}'
    return Peer(answer)


def test_raw_key_lessons():
    upgraded = legacy_peer(v2_on_key=True)
    rotated = legacy_peer(accept=(OLD_KEY,))
    says_v2 = legacy_peer(accept=(KEY,), v2_on_ok=True)
    auto_old = legacy_peer(v2_on_key=True)
    logs = []
    d = node(peers=[f"127.0.0.1:{p.port}" for p in (upgraded, rotated, says_v2, auto_old)],
             previous_key=OLD_KEY, log=logs.append)
    t_up, t_rot, t_v2, _manual = d.all_targets()
    # an older node discovered by its beacon, at the address it came from: also a manual
    # peer, so the raw key may go there
    d.handle_datagram(beacon(id="old0001", ip="127.0.0.1", port=auto_old.port),
                      ("127.0.0.1", 41750))
    t_auto = next(x for x in d.all_targets() if x.get("id") == "old0001")
    assert t_auto["source"] == "auto" and t_auto["configured"] and t_auto["from_packet"]

    async def run():
        # took a signed request for one from an older node, then refused the raw key as a
        # signing node does: it is signed to again, and given up when it refuses that too
        assert await d.get_peer(t_up, "/api/cluster/local") is None
        assert upgraded.kinds() == ["auth", "key:new", "auth"], upgraded.kinds()
        assert d.peer_state(t_up)["problem"] == "key"
        # an older node that still has the previous key (a key change under way)
        assert (await d.get_peer(t_rot, "/api/cluster/local"))["id"] == "old"
        assert rotated.kinds() == ["auth", "key:new", "key:old"], rotated.kinds()
        assert d.peer_state(t_rot) == {"auth": "legacy", "problem": "", "previous_key": True}
        # an older node whose answer says it signs now: signed to next time
        assert (await d.get_peer(t_v2, "/api/cluster/local"))["id"] == "old"
        assert says_v2.kinds() == ["auth", "key:new"]
        link = d._links[cluster_mod._target_key(t_v2)]
        assert link.legacy is False and link.auth == "legacy"
        await d.get_peer(t_v2, "/api/cluster/local")
        assert says_v2.kinds()[2] == "auth", says_v2.kinds()
        # the auto-discovered older node refuses the raw key as a signing node: given up
        assert await d.get_peer(t_auto, "/api/cluster/local") is None
        assert auto_old.kinds() == ["key:new"], auto_old.kinds()
        assert d.peer_state(t_auto)["problem"] == "key"
        assert logs[-1].endswith(f"{auto_old.port} failed: HTTP 403: it refused this node's "
                                 "cluster key (the cluster key unsigned (a node running 2.8.0 "
                                 "or older), and legacy authentication is off)"), logs
        await d.stop()
    try:
        asyncio.run(run())
    finally:
        for p in (upgraded, rotated, says_v2, auto_old):
            p.close()
    print("raw-key lessons: 'upgraded' signed to again, the previous key with an older node, "
          "one that says it signs now, an auto-discovered older node refusing  OK")


# --------------------------------------------------------------------------------------
# bounds and beacons
# --------------------------------------------------------------------------------------
def test_bounds():
    d = node()
    for i in range(513):
        d.handle_datagram(beacon(id=f"n{i:04d}", ip=f"10.1.{i // 250}.{i % 250 + 1}"),
                          ("10.1.0.1", 41750))
    assert len(d._ids) == 257, len(d._ids)
    assert "n0512" in d._ids and "n0256" in d._ids and "n0255" not in d._ids and \
        "n0000" not in d._ids, "the oldest half went"

    d = node()
    base = time.time()
    for run in range(6):
        d.handle_datagram(beacon(v=2, id="pX", b=f"run{run:013d}", ips=["10.0.0.5"],
                                 t=base + run), ("10.0.0.5", 41750))
    runs = d._ids["pX"]["runs"]
    assert sorted(runs) == [f"run{r:013d}" for r in (2, 3, 4, 5)], runs
    assert [p["id"] for p in d.peers()] == ["pX"], "the latest run's row"

    logs = []
    d = node(log=logs.append)
    for i in range(257):
        d._note({"ip": f"10.2.{i // 250}.{i % 250 + 1}", "port": 80}, "offline")
    assert len(d._problems) == 1 and len(logs) == 257, (len(d._problems), len(logs))

    n = _Nonces(limit=2)
    assert n.add("a" * 16, 1000.0, 1000.0) and n.add("b" * 16, 1001.0, 1001.0)
    assert not n.add("c" * 16, 1000.0, 1002.0), \
        "dated at the evicted nonce's time: may be that request again - refused"
    assert n.floor == 1000.0 and n.add("d" * 16, 1001.5, 1002.0)
    print("bounds: 512 node ids (oldest half dropped), 4 runs per id, 256 problems, nonces "
          "fail closed  OK")


def test_beacon_details():
    odd = "node with spaces/ü"
    assert wire_id(odd) == hashlib.sha256(odd.encode()).hexdigest()[:16]
    assert wire_id("abc_1.2-3") == "abc_1.2-3" and wire_id("x" * 65) != "x" * 65
    assert wire_id(None) == hashlib.sha256(b"").hexdigest()[:16]

    assert ClusterDiscovery._beacon_address({"ip": "127.0.0.1"}, None) == (None, False)
    assert ClusterDiscovery._beacon_address({"ip": "0.0.0.0"}, ()) == (None, False)
    off = node(key="")   # the cluster key not set yet: beacons are not even read
    off.handle_datagram(beacon(key="", id="peer9999", ip="10.0.0.6"), ("10.0.0.6", 41750))
    off.handle_datagram(beacon(id="peer9998", ip="10.0.0.7"), ("10.0.0.7", 41750))
    assert off.peers() == [] and off.other_key_nodes() == [] and off._ids == {}

    d = node(peers=["10.0.0.9:80", "not a peer", "ftp://10.0.0.8:21", "10.0.0.7:http"])
    assert [(t["ip"], t["port"]) for t in d.manual_targets()] == [("10.0.0.9", 80)], \
        "entries that can't be parsed are skipped"
    assert d.find_target("not a host!", 80) is None and d.find_target("10.0.0.9", 0) is None
    assert d.find_target("10.0.0.9", "80")["source"] == "manual"

    # two nodes advertise one address (one took a new id): the one heard from last
    d.handle_datagram(beacon(id="first01", ip="10.0.0.5", port=8080), ("10.0.0.5", 41750))
    seen = time.monotonic()
    while time.monotonic() == seen:   # (a coarse clock, as on Windows: heard later)
        time.sleep(0.001)
    d.handle_datagram(beacon(id="second2", ip="10.0.0.5", port=8080), ("10.0.0.5", 41750))
    at = [t for t in d.all_targets() if t["ip"] == "10.0.0.5"]
    assert [t["id"] for t in at] == ["second2"], at

    got = []
    proto = _BeaconProtocol(lambda data, addr: got.append((data, addr)))
    proto.error_received(ConnectionRefusedError(errno.ECONNREFUSED, "port unreachable"))
    proto.datagram_received(b"x", ("10.0.0.1", 41750))
    assert got == [(b"x", ("10.0.0.1", 41750))], "an ICMP error is ignored, beacons go on"
    print("beacons: odd ids as a digest, no address without a packet source, unparsable "
          "manual entries skipped, one target per address (the newer), ICMP errors "
          "ignored  OK")


class FakeSock:
    def __init__(self, bind_error=None):
        self.bind_error, self.opts, self.closed, self.bound = bind_error, [], False, None

    def setsockopt(self, *a):
        self.opts.append(a)

    def bind(self, addr):
        if self.bind_error is not None:
            raise self.bind_error
        self.bound = addr

    def close(self):
        self.closed = True


def test_discovery_start_failures():
    made = []

    def sockets(bind_error=None):
        def make(*_a):
            s = FakeSock(bind_error)
            made.append(s)
            return s
        return types.SimpleNamespace(**{k: getattr(socket, k) for k in dir(socket)
                                        if k.isupper()}, socket=make)

    async def run():
        logs = []
        d = node(log=logs.append)
        with patched(cluster_mod, socket=sockets(OSError(errno.EADDRINUSE, "Address in use"))):
            await d.start()
        assert d.discovery_error.startswith("UDP discovery port 41750 unavailable: ") and \
            d.discovery_error.endswith("Address in use"), d.discovery_error
        assert made[-1].closed and not d._running and d._beacon_task is None
        assert "discovery disabled (manual peers still work)" in logs[-1], logs

        loop = asyncio.get_running_loop()

        async def no_endpoint(*a, **k):
            raise OSError(errno.ENOBUFS, "No buffer space available")
        with patched(cluster_mod, socket=sockets()), patched(loop, create_datagram_endpoint=no_endpoint):
            await d.start()
        assert made[-1].bound == ("", 41750) and made[-1].closed, "closed when not taken"
        assert d.discovery_error.startswith("UDP listener on 41750 failed: ") and \
            "No buffer space" in d.discovery_error, d.discovery_error
        assert not d._running and "could not start UDP listener" in logs[-1], logs
    asyncio.run(run())
    print("discovery start: a port that can't be bound, a listener that can't be made: "
          "discovery off with the reason, the socket closed  OK")


def test_restarts_at_once():
    """Two settings saves at once each stop and start discovery: one socket and one beacon
    loop are left, and none after a stop."""
    opened = []

    class Transport(FakeTransport):
        def __init__(self):
            super().__init__()
            opened.append(self)

        def close(self):
            if self in opened:
                opened.remove(self)

    async def run():
        d, loop = node(), asyncio.get_running_loop()

        async def endpoint(*a, **k):
            await asyncio.sleep(0.01)
            return Transport(), None

        async def save():
            await d.stop()
            await d.start()

        def loops():
            return sum(t.get_name() == "cluster-beacon" for t in asyncio.all_tasks())
        fake = types.SimpleNamespace(**{k: getattr(socket, k) for k in dir(socket)
                                        if k.isupper()}, socket=lambda *_a: FakeSock())
        with patched(cluster_mod, socket=fake), patched(loop, create_datagram_endpoint=endpoint), \
                patched(d, _broadcast_addrs=lambda: []):
            await d.start()
            for _ in range(3):
                await asyncio.gather(save(), save())
                assert (len(opened), loops()) == (1, 1), (len(opened), loops())
            await d.stop()
            assert (len(opened), loops()) == (0, 0), (len(opened), loops())
    asyncio.run(run())
    print("two saves of the cluster settings at once: one socket and beacon loop, none "
          "after a stop  OK")


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def close(self):
        pass


def test_beacon_loop():
    async def run():
        logs = []
        d = node(log=logs.append, previous_key=OLD_KEY)
        d._broadcast()   # no transport (discovery not started): nothing, no error
        d._transport = FakeTransport()
        d.cluster.discovery_port = "41750x"   # (a hand-edited value)
        with patched(cluster_mod, BEACON_INTERVAL=0.01):
            task = asyncio.create_task(d._beacon_loop())
            deadline = time.monotonic() + 10
            while sum("beacon send failed" in m for m in logs) < 2:
                assert time.monotonic() < deadline, logs
                await asyncio.sleep(0.01)
            assert not task.done(), "the loop goes on"
            d.cluster.discovery_port = 41750
            while not d._transport.sent:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        first = d._transport.sent[0]
        assert first[1] == ("255.255.255.255", 41750)
        keys = {json.loads(m)["s"] for m, a in d._transport.sent[:2]}
        assert len(keys) == 2, "one beacon per key during a key change"
        assert logs[0].startswith("cluster: beacon send failed: invalid literal"), logs
    asyncio.run(run())

    old = sys.modules.get("psutil")
    sys.modules["psutil"] = None   # (not installed)
    try:
        assert ClusterDiscovery._broadcast_addrs() == ["255.255.255.255"]
    finally:
        if old is None:
            del sys.modules["psutil"]
        else:
            sys.modules["psutil"] = old
    print("beacon loop: a failing send logged and the loop goes on; one beacon per key; no "
          "transport, no beacon; without psutil only the global broadcast  OK")


def main():
    test_stream_frames()
    test_open_stream()
    test_download_peer()
    test_replayed_and_unreadable_answers()
    test_raw_key_lessons()
    test_bounds()
    test_beacon_details()
    test_discovery_start_failures()
    test_restarts_at_once()
    test_beacon_loop()
    print("\nPASS: cluster edges (streams, downloads, lessons, bounds, discovery start)")


if __name__ == "__main__":
    main()
