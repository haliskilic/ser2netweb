"""The update check's requests and what it reads from GitHub, against servers that misbehave
(ser2netweb/updates/net.py, github.py, mirror.py). A stand-in server on 127.0.0.1 answers
what each case needs (tests/_fake_github.py for whole releases): the real GitHub is never
asked, nothing is written outside a temporary folder.

  * retry_at(): Retry-After (capped at a day), GitHub's X-RateLimit-* (only once none is
    left), nothing; reason(): an HTTP status, a URLError with a text or an error, a
    certificate refused, a timeout, a name that can't be resolved, an OS error, anything;
  * fetch(): a refusal with Retry-After keeps when to ask again; an answer without a length
    that grows past the limit, one that is cut off, one past the deadline, an address that
    isn't http(s);
  * download(): a status other than 200 (203, a 304 nobody asked for), more or fewer bytes
    than the manifest says, an answer cut off: never a file at the path, no .part left; a
    .part of an earlier download is replaced;
  * github: an answer that is not JSON or names no release, odd assets; an attestation
    answer that is not JSON, empty, bundles that can't be read (not base64, not JSON, no
    object), statements about something else (another predicate, another file, no
    workflow), another workflow's -> ok / other / listed / missing / unknown (with when to
    ask again); answers nested too deep (not JSON, unknown, none read); is_release: a
    draft;
  * --make-update-mirror: a version that isn't one, a pre-release or draft, a 304 for the
    latest release, no such release, GitHub down, a manifest of another release, a
    SHA256SUMS that disagrees, one without the manifest's line, a file that can't be read
    (downloaded again), a .tmp left over, SHA256SUMS that can't be written; _inside()
    refuses names that aren't plain.

Run: python3 tests/updates/test_update_net.py
"""
import contextlib
import email.message
import hashlib
import http.server
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub, bundle, release_files, statement

from ser2netweb.updates import MANIFEST, REPO, SUMS, github, mirror, net
from ser2netweb.updates.manifest import verify_folder
from ser2netweb.updates.mirror import MirrorError, make_mirror
from ser2netweb.updates.net import FetchError, download, fetch


class Stand:
    """A server on 127.0.0.1 whose answers the test sets: routes[path] = fn(handler)."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        stand = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"   # (the connection ends with the answer)

            def log_message(self, *args):
                pass

            def do_GET(self):
                stand.requests.append((self.path, dict(self.headers.items())))
                fn = stand.routes.get(self.path)
                if fn is None:
                    return send(self, 404, b"{}")
                fn(self)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def send(h, status, body=b"", headers=None, length=True):
    h.send_response(status)
    if length:
        h.send_header("Content-Length", str(len(body)))
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.end_headers()
    if body:
        h.wfile.write(body)


def answer(status, body=b"", headers=None, length=True):
    return lambda h: send(h, status, body, headers, length)


def cut_off(promised, body):
    """An answer that says `promised` bytes and ends after `body`."""
    def fn(h):
        h.send_response(200)
        h.send_header("Content-Length", str(promised))
        h.end_headers()
        h.wfile.write(body)
        h.wfile.flush()
    return fn


def stall(promised, body, until):
    """An answer that says `promised` bytes, sends `body` and then nothing (until the
    event `until` is set)."""
    def fn(h):
        h.send_response(200)
        h.send_header("Content-Length", str(promised))
        h.end_headers()
        h.wfile.write(body)
        h.wfile.flush()
        until.wait(30)
    return fn


def fetch_error(fn) -> FetchError:
    try:
        fn()
    except FetchError as e:
        return e
    raise AssertionError("no FetchError")


# ---------------------------------------------------------------------------- net.py
def test_retry_at_and_reason():
    def headers(**kw):
        m = email.message.Message()
        for k, v in kw.items():
            m[k.replace("_", "-")] = v
        return m
    now = 1_800_000_000.0
    assert net.retry_at(None, now) is None
    assert net.retry_at(headers(), now) is None
    assert net.retry_at(headers(Retry_After="120"), now) == now + 120
    assert net.retry_at(headers(Retry_After=" 999999 "), now) == now + 86400, "a day at most"
    reset = headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=str(int(now) + 600))
    assert net.retry_at(reset, now) == now + 600
    far = headers(X_RateLimit_Remaining="0", X_RateLimit_Reset=str(int(now) + 10 * 86400))
    assert net.retry_at(far, now) == now + 86400
    assert net.retry_at(headers(X_RateLimit_Remaining="5", X_RateLimit_Reset="9"), now) is None
    assert net.retry_at(headers(Retry_After="soon", X_RateLimit_Remaining="0",
                                X_RateLimit_Reset="later"), now) is None
    assert abs(net.retry_at(headers(Retry_After="5")) - (time.time() + 5)) < 5, "now: the clock"

    cert = ssl.SSLCertVerificationError(1, "certificate verify failed")
    cert.verify_message = "self-signed certificate"
    cases = [
        (urllib.error.HTTPError("https://x", 502, "Bad Gateway", None, None), "HTTP 502"),
        (urllib.error.URLError("no route to the moon"), "no route to the moon"),
        (urllib.error.URLError(cert), "certificate not accepted: self-signed certificate"),
        (urllib.error.URLError(socket.timeout("timed out")), "timed out"),
        (TimeoutError(), "timed out"),
        (urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
         "the name could not be resolved"),
        (ConnectionRefusedError(111, "Connection refused"), "Connection refused"),
        (OSError("bare"), "bare"),
        (ValueError(""), "ValueError"),
        (ValueError("unknown url type"), "unknown url type"),
    ]
    for e, want in cases:
        assert net.reason(e) == want, (e, net.reason(e), want)
    cert.verify_message = None
    assert net.reason(cert).startswith("certificate not accepted: "), net.reason(cert)
    print("retry_at: Retry-After (a day at most), X-RateLimit-* once none is left, else none; "
          "reason: status, URLError text or cause, certificate, timeout, name, OS error  OK")


def test_fetch():
    with Stand() as s:
        s.routes["/limited"] = answer(429, b"slow down", {"Retry-After": "30"})
        before = time.time()
        e = fetch_error(lambda: fetch(s.url + "/limited", max_bytes=100))
        assert e.status == 429 and str(e) == "HTTP 429" and before + 30 <= e.retry_at \
            <= time.time() + 30, (e.status, e.retry_at)
        s.routes["/rate"] = answer(403, b"{}", {"X-RateLimit-Remaining": "0",
                                                "X-RateLimit-Reset": str(int(before) + 900)})
        e = fetch_error(lambda: fetch(s.url + "/rate", max_bytes=100))
        assert e.status == 403 and e.retry_at == int(before) + 900
        # no Content-Length: read until the limit, not further
        s.routes["/endless"] = answer(200, b"x" * 5000, length=False)
        e = fetch_error(lambda: fetch(s.url + "/endless", max_bytes=1000))
        assert str(e) == "the answer is larger than 1000 bytes" and e.status is None, e
        got = fetch(s.url + "/endless", max_bytes=5000)
        assert got.status == 200 and got.body == b"x" * 5000 and got.etag == ""
        s.routes["/big"] = answer(200, b"y" * 50)
        e = fetch_error(lambda: fetch(s.url + "/big", max_bytes=49))
        assert str(e) == "the answer is larger than 49 bytes"
        # cut off, and past the deadline
        s.routes["/cut"] = cut_off(100, b"z" * 10)
        e = fetch_error(lambda: fetch(s.url + "/cut", max_bytes=1000))
        assert str(e) == "the answer was cut off: 10 of 100 bytes came", e
        release = threading.Event()
        s.routes["/stall"] = stall(100, b"z" * 10, release)
        try:
            e = fetch_error(lambda: fetch(s.url + "/stall", max_bytes=1000, timeout=0.5))
        finally:
            release.set()
        assert str(e) == "timed out" and e.status is None, e
        e = fetch_error(lambda: fetch(s.url + "/big", max_bytes=1000, deadline=-1))
        assert str(e) == "timed out", e
        # the request says only what it must
        s.routes["/etag"] = answer(200, b"{}", {"ETag": ' "abc" '})
        got = fetch(s.url + "/etag", max_bytes=100, etag='"old"', headers={"Accept": "a/b"})
        assert got.etag == '"abc"' and got.body == b"{}"
        path, headers = s.requests[-1]
        assert headers["User-Agent"] == "ser2netweb" and headers["If-None-Match"] == '"old"' \
            and headers["Accept"] == "a/b", headers
    for url in ("ftp://example.com/x", "file:///etc/passwd", "example.com/x"):
        e = fetch_error(lambda url=url: fetch(url, max_bytes=10))
        assert str(e).startswith("not an http(s) address"), (url, e)
    print("fetch: a refusal keeps when to ask again; no length and too long, too large, cut "
          "off, past the deadline refused; only User-Agent and what was asked; http(s) only  OK")


def trickle(promised, until, every_s=0.1):
    """An answer that says `promised` bytes and sends one every `every_s` seconds (until
    the event `until` is set)."""
    def fn(h):
        h.send_response(200)
        h.send_header("Content-Length", str(promised))
        h.end_headers()
        with contextlib.suppress(OSError):   # (the client went away)
            while not until.wait(every_s):
                h.wfile.write(b"x")
                h.wfile.flush()
    return fn


def test_slow_answers():
    """An answer that comes a byte at a time: a fetch ends at its deadline, a download says
    how far it is (and can be ended) at each piece, not once a megabyte is there."""
    done = threading.Event()
    with Stand() as s, tempfile.TemporaryDirectory() as tmp:
        s.routes["/slow"] = trickle(100_000, done)
        ended = threading.Timer(20.0, done.set)   # (what bounds the test if they don't)
        ended.start()
        try:
            t = time.monotonic()
            e = fetch_error(lambda: fetch(s.url + "/slow", max_bytes=200_000, timeout=5,
                                          deadline=1.0))
            took = time.monotonic() - t
            assert str(e) == "timed out" and took < 10, (round(took, 1), str(e))

            def stop(got):
                raise KeyboardInterrupt(got)
            t = time.monotonic()
            try:
                download(s.url + "/slow", os.path.join(tmp, "f"), size=100_000, sha256="0" * 64,
                         progress=stop)
            except KeyboardInterrupt as e:
                took = time.monotonic() - t
                assert e.args[0] < 1000 and took < 10, (round(took, 1), e.args)
            else:
                raise AssertionError("not ended")
            assert os.listdir(tmp) == [], os.listdir(tmp)
        finally:
            ended.cancel()
            done.set()
    print("an answer that trickles: fetch() ends at its deadline, download() reports each "
          "piece  OK")


def test_file_address():
    at = net.file_address
    for base, want in (
            ("https://m.lan/s2n", "https://m.lan/s2n/a.json"),
            ("https://m.lan/s2n/", "https://m.lan/s2n/a.json"),
            ("https://m.lan", "https://m.lan/a.json"),
            ("https://m.lan:8443/güncelle/", "https://m.lan:8443/g%C3%BCncelle/a.json"),
            ("https://m.lan/g%C3%BCncelle", "https://m.lan/g%C3%BCncelle/a.json"),
            ("https://m.lan/a b/", "https://m.lan/a%20b/a.json"),
            ("https://m.lan/s2n?key=ab%20c&x=1", "https://m.lan/s2n/a.json?key=ab%20c&x=1"),
            ("https://m.lan/s2n#top", "https://m.lan/s2n/a.json"),
            ("https://güncel.lan:81/x", "https://xn--gncel-kva.lan:81/x/a.json"),
            ("https://güncel:8443/x/", "https://xn--gncel-kva:8443/x/a.json"),
            ("https://güncel/x", "https://xn--gncel-kva/x/a.json"),
            ("https://jo:p@güncel:81/x", "https://jo:p@xn--gncel-kva:81/x/a.json"),
            ("https://[fd00::1]:8080/x", "https://[fd00::1]:8080/x/a.json")):
        assert at(base, "a.json") == want, (at(base, "a.json"), want)
    assert at("https://m.lan/x", "a+b 1.whl") == "https://m.lan/x/a%2Bb%201.whl"
    print("the address of a file on a web server: letters outside ASCII, a query, a "
          "fragment, what is encoded already  OK")


def test_download():
    data = b"0123456789" * 300
    sha = hashlib.sha256(data).hexdigest()
    with Stand() as s, tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "file.bin")
        part = path + ".part"

        def refused(route, size=len(data), want=""):
            e = fetch_error(lambda: download(s.url + route, path, size=size, sha256=sha))
            assert not os.path.exists(path) and not os.path.exists(part), os.listdir(tmp)
            assert want in str(e), (route, str(e), want)
            return e
        s.routes["/203"] = answer(203, data)
        refused("/203", want="HTTP 203")
        s.routes["/304"] = answer(304)
        refused("/304", want="HTTP 304")
        s.routes["/more"] = answer(200, data + b"!")
        refused("/more", want=f"larger than the {len(data)} bytes the manifest says")
        s.routes["/less"] = answer(200, data[:-1])
        refused("/less", want=f"{len(data) - 1} bytes, the manifest says {len(data)}")
        s.routes["/cut"] = cut_off(len(data), data[:100])
        refused("/cut", want=f"100 bytes, the manifest says {len(data)}")
        release = threading.Event()
        s.routes["/stall"] = stall(len(data), data[:100], release)
        try:
            e = fetch_error(lambda: download(s.url + "/stall", path, size=len(data), sha256=sha,
                                             timeout=0.5))
        finally:
            release.set()
        assert str(e) == "timed out" and not os.path.exists(path) and not os.path.exists(part)
        s.routes["/other"] = answer(200, data[::-1])
        refused("/other", want="SHA-256 ")
        s.routes["/missing"] = answer(404)
        assert refused("/missing").status == 404
        # a .part of a download that was cut off is replaced; progress counts the bytes
        with open(part, "wb") as fh:
            fh.write(b"left over")
        s.routes["/ok"] = answer(200, data)
        seen = []
        download(s.url + "/ok", path, size=len(data), sha256=sha, progress=seen.append)
        with open(path, "rb") as fh:
            assert fh.read() == data
        assert not os.path.exists(part) and seen and seen[-1] == len(data)

        def stop(_n):
            raise KeyboardInterrupt
        os.remove(path)
        try:
            download(s.url + "/ok", path, size=len(data), sha256=sha, progress=stop)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("progress's exception was swallowed")
        assert not os.path.exists(path) and not os.path.exists(part)
    print("download: another status, more / fewer bytes, cut off, another hash: no file, no "
          ".part; a .part left over replaced; progress  OK")


# ---------------------------------------------------------------------------- github.py
def test_github_answers():
    base = f"/repos/{REPO}"
    with Stand() as s:
        for body, want in ((b"<html>", "not JSON"), (b"\xff\xfe", "not JSON"),
                           (b"[]", "names no release"), (b'{"tag_name": 5}', "names no release")):
            s.routes[base + "/releases/latest"] = answer(200, body)
            e = fetch_error(lambda: github.latest_release(api=s.url))
            assert want in str(e), (body, e)
        rel = {"tag_name": "3.4.0", "draft": True, "prerelease": "yes", "html_url": 5,
               "assets": [5, {"name": 7}, {"name": "a", "size": "big", "digest": 1},
                          {"name": "b", "size": 3, "digest": "sha256:" + "0" * 64}]}
        s.routes[base + "/releases/latest"] = answer(200, json.dumps(rel).encode(),
                                                     {"ETag": '"e1"'})
        got, etag = github.latest_release(api=s.url)
        assert (got.tag, got.version, got.draft, got.prerelease, got.url, etag) == (
            "3.4.0", "3.4.0", True, False, "", '"e1"'), got
        assert got.files == {"a": {"size": -1, "digest": ""},
                             "b": {"size": 3, "digest": "sha256:" + "0" * 64}}, got.files
        assert not github.is_release(got), "a draft"
        assert github.is_release(github.Release("v3.4.0", "3.4.0", False, False, "", {}))
        assert not github.is_release(github.Release("v3.4.0-rc.1", "3.4.0-rc.1", False, False,
                                                    "", {}))
        assert not github.is_release(github.Release("vx", "x", False, False, "", {}))
        s.routes[base + "/releases/tags/v1.2.3"] = answer(200, json.dumps(
            {"tag_name": "v1.2.3"}).encode())
        assert github.release("v1.2.3", api=s.url).files == {}
        assert github.file_url("v1.2.3", "a b/c", site=s.url) == \
            f"{s.url}/{REPO}/releases/download/v1.2.3/a%20b%2Fc"
    print("github: an answer that is not JSON or names no release refused; odd assets read "
          "with no size / digest; a draft, a pre-release, no version is no release  OK")


def test_attestations():
    sha = "ab" * 32
    tag = "v3.4.0"
    path = f"/repos/{REPO}/attestations/sha256:{sha}"

    def encoded(obj) -> dict:
        import base64
        raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        return {"dsseEnvelope": {"payload": base64.b64encode(raw).decode()}}

    good = statement(sha, tag)
    no_workflow = statement(sha, tag)
    del no_workflow["predicate"]["buildDefinition"]
    odd_workflow = statement(sha, tag)
    odd_workflow["predicate"]["buildDefinition"]["externalParameters"]["workflow"] = "release"
    unreadable = [5, {"bundle": None}, {"bundle": {"dsseEnvelope": {"payload": "%%%"}}},
                  {"bundle": encoded(b"not json")}, {"bundle": encoded(b"\xff")},
                  {"bundle": encoded([1, 2])}, {"bundle": {"dsseEnvelope": "x"}}]
    about_else = [{"bundle": bundle(statement(sha, tag, predicate="https://spdx.dev/Document"))},
                  {"bundle": bundle(statement("cd" * 32, tag))},
                  {"bundle": encoded(no_workflow)}, {"bundle": encoded(odd_workflow)},
                  {"bundle": encoded({**good, "subject": [5, {"digest": "x"}]})}]
    with Stand() as s:
        def att(body, status=200, headers=None):
            s.routes[path] = answer(status, body if isinstance(body, bytes)
                                    else json.dumps(body).encode(), headers)
            return github.attestation(sha, tag, api=s.url)

        a = att(b"not json")
        assert (a.state, a.detail) == ("unknown", "the answer is not JSON"), a
        assert att([1, 2]).state == "unknown", "an answer that is no object"
        assert att({"attestations": []}).state == "missing"
        assert att({"attestations": "x"}).state == "missing"
        assert att({}).state == "missing"
        assert att({"attestations": unreadable}).state == "listed", "none could be read"
        assert att({"attestations": about_else}).state == "missing", "none about this file"
        a = att({"attestations": about_else + [
            {"bundle": bundle(statement(sha, tag, repo="someone/fork"))},
            {"bundle": bundle(statement(sha, "v9.9.9"))},
            {"bundle": bundle(statement(sha, tag, workflow=".github/workflows/x.yml"))},
            {"bundle": bundle(statement(sha, tag, repo="a/b"))}]})
        assert a.state == "other" and a.detail.count(";") == 2, a
        assert "someone/fork" in a.detail and "refs/tags/v9.9.9" in a.detail, a.detail
        a = att({"attestations": unreadable + about_else + [{"bundle": bundle(good)}]})
        assert (a.state, a.detail) == ("ok", f"{github.WORKFLOW} at {tag}"), a
        upper = statement(sha, tag)
        upper["predicate"]["buildDefinition"]["externalParameters"]["workflow"]["repository"] = \
            f"https://GitHub.com/{REPO}/"
        assert att({"attestations": [{"bundle": encoded(upper)}]}).state == "ok"
        a = att(b"{}", 500)
        assert (a.state, a.detail, a.retry_at) == ("unknown", "HTTP 500", None), a
        reset = int(time.time()) + 1200
        a = att(b"{}", 403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})
        assert a.state == "unknown" and a.retry_at == reset, a
        assert att(b"{}", 404).state == "missing"
    dead = f"http://127.0.0.1:{_dead_port()}"
    a = github.attestation(sha, tag, api=dead)
    assert a.state == "unknown" and a.detail, a
    print("attestations: not JSON / no object -> unknown; none, empty -> missing; bundles that "
          "can't be read -> listed; about something else -> missing; another workflow, "
          "repository or tag -> other; release.yml at the tag -> ok; 500, a rate limit, "
          "unreachable -> unknown (when to ask again)  OK")


def test_github_deep_nesting():
    """GitHub's answers with JSON nested too deep (Python 3.10 - 3.13's decoder: RecursionError;
    the decoder that recurses stands for it on any Python): a release is "not JSON", an
    attestation unknown or none read - never the error itself (before 3.7.2 the update
    check failed there)."""
    import base64

    from tests.updates.test_update_manifest_fuzz import recursing_json

    deep = b"[" * 5000 + b"]" * 5000
    sha, tag = "ab" * 32, "v3.4.0"
    with Stand() as s, recursing_json():
        s.routes[f"/repos/{REPO}/releases/latest"] = answer(200, deep)
        e = fetch_error(lambda: github.latest_release(api=s.url))
        assert "not JSON" in str(e), e
        path = f"/repos/{REPO}/attestations/sha256:{sha}"
        s.routes[path] = answer(200, b'{"attestations": ' + deep + b"}")
        a = github.attestation(sha, tag, api=s.url)
        assert (a.state, a.detail) == ("unknown", "the answer is not JSON"), a
        payload = base64.b64encode(deep).decode()
        s.routes[path] = answer(200, json.dumps({"attestations": [
            {"bundle": {"dsseEnvelope": {"payload": payload}}}]}).encode())
        assert github.attestation(sha, tag, api=s.url).state == "listed", "none read"
    print("github: answers nested too deep - a release that is not JSON, an attestation "
          "unknown or none read, never the error itself  OK")


def _dead_port() -> int:
    from tests._server import free_port
    return free_port()


# ---------------------------------------------------------------------------- mirror.py
def _refused_mirror(folder, version, words, **kw) -> str:
    try:
        make_mirror(folder, version, say=lambda _line: None, **kw)
    except MirrorError as e:
        assert words in str(e), (words, str(e))
        return str(e)
    raise AssertionError(f"mirrored (wanted: {words})")


def test_mirror_refusals():
    with FakeGitHub() as gh, Stand() as s, tempfile.TemporaryDirectory() as tmp:
        folder = os.path.join(tmp, "mirror")
        kw = {"api": gh.url, "site": gh.url}
        _refused_mirror(folder, "nine", "is not a version X.Y.Z", **kw)
        _refused_mirror(folder, "9.0.0-rc.1", "is a pre-release: a mirror holds releases only",
                        **kw)
        gh.publish("9.0.0", prerelease=True, latest=False)
        _refused_mirror(folder, "9.0.0", "v9.0.0 is a pre-release or a draft", **kw)
        _refused_mirror(folder, "9.9.9", "GitHub has no such release", **kw)
        # a 304 nobody asked for (no ETag was sent): no release named
        s.routes[f"/repos/{REPO}/releases/latest"] = answer(304)
        _refused_mirror(folder, None, "GitHub named no release", api=s.url, site=s.url)
        assert "If-None-Match" not in s.requests[-1][1]
        gh.down = True
        _refused_mirror(folder, None, "GitHub: HTTP 503", **kw)
        gh.down = False
        # a release whose manifest is another release's
        _files, other_manifest, _sums = release_files("9.0.4")
        gh.publish("9.0.3", latest=False, manifest=other_manifest)
        _refused_mirror(folder, "9.0.3", "the manifest of v9.0.3 is for v9.0.4", **kw)
        # SHA256SUMS that disagrees with the manifest
        gh.publish("9.0.5", latest=False, sums=release_files("9.0.5", 1024)[2])
        e = _refused_mirror(folder, "9.0.5", "does not agree with SHA256SUMS: sums-differ ", **kw)
        assert e.endswith(f"manifest-differs {MANIFEST}"), e
        assert not os.path.exists(folder), "nothing written before the checks pass"
        # SHA256SUMS without the manifest's line: the files are there, the check after says
        files, manifest, sums = release_files("9.0.6")
        lines = [ln for ln in sums.decode().splitlines(keepends=True) if MANIFEST not in ln]
        gh.publish("9.0.6", latest=False, sums="".join(lines).encode())
        _refused_mirror(folder, "9.0.6", f"does not agree with its manifest: {SUMS} does not "
                        f"list {MANIFEST}", **kw)
    print("--make-update-mirror refuses: not a version, a pre-release (asked, or flagged), a "
          "304 for the latest, no such release, GitHub down, another release's manifest, "
          "SHA256SUMS that disagrees or lacks the manifest  OK")


def test_mirror_cut_off():
    """A run that breaks off changes nothing in the folder: it stays the release it was; the
    next run goes on, and what the broken-off one fetched does not stay."""
    with FakeGitHub() as gh, tempfile.TemporaryDirectory() as tmp:
        kw = {"api": gh.url, "site": gh.url}
        gh.publish("9.2.0")
        folder = os.path.join(tmp, "mirror")
        make_mirror(folder, None, say=lambda _line: None, **kw)
        with open(os.path.join(folder, "notes.txt"), "w") as fh:
            fh.write("the admin's own")

        def read(name):
            with open(os.path.join(folder, name), "rb") as fh:
                return fh.read()

        def publish(version):   # (the exe has the same name in each, not the same bytes)
            files, manifest, sums = release_files(version, 2048 + int(version[-1]))
            return gh.publish(version, files=files, manifest=manifest, sums=sums)

        def cut_run(version, at):
            every = publish(version)
            names = [a["name"] for a in json.loads(every[MANIFEST])["assets"].values()]
            gh.releases[f"v{version}"]["files"] = {n: d for n, d in every.items()
                                                   if n != names[at]}
            # (the API lists it all the same)
            listed = {"tag_name": f"v{version}", "assets": []}
            kept, gh._release_json = gh._release_json, lambda _tag: listed
            try:
                _refused_mirror(folder, None, f"{names[at]}: HTTP 404", **kw)
            finally:
                gh._release_json = kept
            gh.releases[f"v{version}"]["files"] = every
            return every
        old = gh.releases["v9.2.0"]["files"]
        cut_run("9.2.1", -1)
        assert verify_folder(folder) == [], verify_folder(folder)[:1]
        assert read(MANIFEST) == old[MANIFEST], "still 9.2.0"
        # the same release again: only what is missing is fetched
        said = []
        make_mirror(folder, None, say=said.append, **kw)
        assert sum(": downloading " in line for line in said) == 1, said
        # cut off again, and the release after that one mirrored: nothing of it is left
        every = cut_run("9.2.2", -1)
        # (killed in the middle of a file: its .part is there still)
        whl = next(n for n in every if n.endswith(".whl"))
        with open(os.path.join(folder, whl + mirror.NEW + ".part"), "wb") as fh:
            fh.write(b"the first bytes")
        every = publish("9.2.3")
        make_mirror(folder, None, say=lambda _line: None, **kw)
        assert set(os.listdir(folder)) == {*every, "notes.txt"}, \
            sorted(set(os.listdir(folder)) - set(every))
        # cut off between the names: finished by the next run, nothing left either
        publish("9.2.4")
        put, done = mirror._put, []

        def once(tmp_name, path):
            if len(done) == 5:
                raise OSError(5, "Input/output error")
            done.append(path)
            put(tmp_name, path)
        mirror._put = once
        try:
            _refused_mirror(folder, None, "Input/output error", **kw)
        finally:
            mirror._put = put
        every = publish("9.2.5")
        make_mirror(folder, None, say=lambda _line: None, **kw)
        assert set(os.listdir(folder)) == {*every, "notes.txt"}, \
            sorted(set(os.listdir(folder)) - set(every))
    print("--make-update-mirror cut off: the folder stays the release it was, the next run "
          "goes on, nothing is left over  OK")


def test_mirror_files():
    with FakeGitHub() as gh, tempfile.TemporaryDirectory() as tmp:
        kw = {"api": gh.url, "site": gh.url}
        every = gh.publish("9.1.0")
        folder = os.path.join(tmp, "mirror")
        os.makedirs(folder)
        # a .tmp left by a write that was cut off is replaced
        with open(os.path.join(folder, SUMS + ".tmp"), "wb") as fh:
            fh.write(b"half")
        said = []
        assert make_mirror(folder, None, say=said.append, **kw) == "9.1.0"
        assert not os.path.exists(os.path.join(folder, SUMS + ".tmp"))
        with open(os.path.join(folder, SUMS), "rb") as fh:
            assert fh.read() == every[SUMS]
        # a file that can't be read is downloaded again (Linux, not root: mode 000)
        name = next(n for n in every if n.endswith(".whl"))
        path = os.path.join(folder, name)
        if os.name == "posix" and os.geteuid() != 0:
            os.chmod(path, 0)
            said = []
            make_mirror(folder, "9.1.0", say=said.append, **kw)
            assert f"{name}: downloading {len(every[name])} bytes" in said, said
            assert sum("there already" in line for line in said) == 8, said
            with open(path, "rb") as fh:
                assert fh.read() == every[name]
        else:
            print("SKIP a file that can't be read is downloaded again: needs POSIX permissions "
                  "and a user other than root")
        # SHA256SUMS can't be written (a folder in its place): said, with the folder
        gh.publish("9.1.1")
        os.remove(os.path.join(folder, SUMS))
        os.makedirs(os.path.join(folder, SUMS))
        e = _refused_mirror(folder, None, folder + ": ", **kw)
        assert e.startswith(folder + ": "), e
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("../x", ".hidden", "a/b", "", "x" * 201):
            try:
                mirror._inside(tmp, name)
            except MirrorError as e:
                assert "is not a plain file name" in str(e), e
            else:
                raise AssertionError(name)
        assert mirror._inside(tmp, "a.whl") == os.path.join(tmp, "a.whl")
    print("--make-update-mirror: a .tmp left over replaced; a file that can't be read "
          "downloaded again; SHA256SUMS that can't be written said with the folder; only plain "
          "names  OK")


def main():
    test_retry_at_and_reason()
    test_fetch()
    test_slow_answers()
    test_file_address()
    test_download()
    test_github_answers()
    test_attestations()
    test_github_deep_nesting()
    test_mirror_refusals()
    test_mirror_cut_off()
    test_mirror_files()
    print("\nPASS: update requests, GitHub's answers, the update mirror")


if __name__ == "__main__":
    main()
