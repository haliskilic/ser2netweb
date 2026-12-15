"""A stand-in for GitHub (its releases API, the release files, the artifact attestations of
haliskilic/ser2netweb) on 127.0.0.1, for the update tests: the real GitHub is never asked.

    with FakeGitHub() as gh:
        gh.publish("3.3.0")                       # a release with every installable file
        run_check(settings, "3.2.0", "wheel", Cache(), api=gh.url, site=gh.url)
        gh.requests                               # (method, path, headers) of each request

api.github.com and github.com are both this server (pass gh.url as both). A release file's
download answers with a redirect to /files/..., as GitHub sends it to its file storage.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb.updates import MANIFEST, REPO, SUMS
from ser2netweb.updates.manifest import asset_names, build, dumps
from ser2netweb.updates.version import parse as parse_version

WORKFLOW = ".github/workflows/release.yml"


def statement(sha256: str, tag: str, *, workflow: str = WORKFLOW, repo: str = REPO,
              predicate: str = "https://slsa.dev/provenance/v1") -> dict:
    """An in-toto build provenance statement about a file, as attest-build-provenance
    makes one."""
    return {"_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": "file", "digest": {"sha256": sha256}}],
            "predicateType": predicate,
            "predicate": {"buildDefinition": {"externalParameters": {"workflow": {
                "ref": f"refs/tags/{tag}", "repository": f"https://github.com/{repo}",
                "path": workflow}}}}}


def bundle(st: dict) -> dict:
    payload = base64.b64encode(json.dumps(st).encode()).decode()
    return {"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
            "dsseEnvelope": {"payload": payload, "payloadType": "application/vnd.in-toto+json",
                             "signatures": [{"sig": "AAAA"}]}}


def release_files(version: str, size: int = 2048) -> tuple[dict[str, bytes], bytes, bytes]:
    """(the installable files, update-manifest.json, SHA256SUMS) of a release: small files
    with a content of their own."""
    files = {name: (name.encode() * (size // len(name) + 1))[:size]
             for name in asset_names(version).values()}
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files.items():
            with open(os.path.join(tmp, name), "wb") as fh:
                fh.write(data)
        manifest = dumps(build(tmp, version, "2026-12-20"))
    every = {**files, MANIFEST: manifest}
    sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in sorted(every.items()))
    return files, manifest, sums.encode()


class FakeGitHub:
    def __init__(self) -> None:
        self.releases: dict[str, dict] = {}      # tag -> {"files", "prerelease", "draft"}
        self.latest = ""                         # the tag releases/latest answers
        self.attestations: dict[str, list] = {}  # sha256 -> bundles
        self.requests: list[tuple[str, str, dict]] = []
        self.rate_limited_until = 0              # epoch seconds: the API answers 403 until then
        self.down = False                        # every request: 503
        self.no_digests = False                  # leave "digest" out of the assets
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                with fake._lock:
                    fake.requests.append(("GET", self.path, dict(self.headers.items())))
                fake.answer(self)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "FakeGitHub":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # ---- what it has ----
    def publish(self, version: str, *, latest: bool = True, attest: bool = True,
                prerelease: bool = False, files: dict | None = None,
                manifest: bytes | None = None, sums: bytes | None = None) -> dict:
        """A release of `version` with its files, manifest and SHA256SUMS (made up unless
        given), attested by release.yml at its tag."""
        made, made_manifest, made_sums = release_files(version)
        files = made if files is None else files
        manifest = made_manifest if manifest is None else manifest
        sums = made_sums if sums is None else sums
        tag = f"v{version}"
        every = {**files, MANIFEST: manifest, SUMS: sums}
        self.releases[tag] = {"files": every, "prerelease": prerelease, "draft": False}
        if latest:
            self.latest = tag
        if attest:
            for name, data in every.items():
                if name != SUMS:
                    self.attest(hashlib.sha256(data).hexdigest(), tag)
        return every

    def attest(self, sha256: str, tag: str, **kw) -> None:
        self.attestations.setdefault(sha256, []).append(bundle(statement(sha256, tag, **kw)))

    def api_requests(self) -> list[str]:
        return [p for _m, p, _h in self.requests if p.startswith("/repos/")]

    # ---- answering ----
    def _release_json(self, tag: str) -> dict:
        r = self.releases[tag]
        return {"tag_name": tag, "prerelease": r["prerelease"], "draft": r["draft"],
                "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
                "assets": [{"name": n, "size": len(d),
                            **({} if self.no_digests else
                               {"digest": "sha256:" + hashlib.sha256(d).hexdigest()})}
                           for n, d in sorted(r["files"].items())]}

    def answer(self, h: BaseHTTPRequestHandler) -> None:
        import time
        path = urllib.parse.unquote(urllib.parse.urlsplit(h.path).path)
        if self.down:
            return self._send(h, 503, b"down")
        repo = f"/repos/{REPO}/"
        if path.startswith(repo):
            if self.rate_limited_until > time.time():
                return self._send(h, 403, b'{"message": "API rate limit exceeded"}', headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(self.rate_limited_until))})
            rest = path[len(repo):]
            if rest == "releases/latest":
                if not self.latest:
                    return self._send(h, 404, b"{}")
                body = json.dumps(self._release_json(self.latest)).encode()
                etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
                if h.headers.get("If-None-Match") == etag:
                    return self._send(h, 304, b"", headers={"ETag": etag})
                return self._send(h, 200, body, headers={"ETag": etag})
            if rest.startswith("releases/tags/"):
                tag = rest[len("releases/tags/"):]
                if tag not in self.releases:
                    return self._send(h, 404, b"{}")
                return self._send(h, 200, json.dumps(self._release_json(tag)).encode())
            if rest.startswith("attestations/sha256:"):
                found = self.attestations.get(rest[len("attestations/sha256:"):])
                if not found:
                    return self._send(h, 404, b'{"message": "Not Found"}')
                return self._send(h, 200, json.dumps({"attestations": [
                    {"bundle": b, "repository_id": 1} for b in found]}).encode())
            return self._send(h, 404, b"{}")
        download = f"/{REPO}/releases/download/"
        if path.startswith(download):
            tag, _sep, name = path[len(download):].partition("/")
            if name not in self.releases.get(tag, {}).get("files", {}):
                return self._send(h, 404, b"Not Found")
            return self._send(h, 302, b"", headers={"Location": f"/files/{tag}/{name}"})
        if path.startswith("/files/"):
            tag, _sep, name = path[len("/files/"):].partition("/")
            data = self.releases.get(tag, {}).get("files", {}).get(name)
            if data is None:
                return self._send(h, 404, b"Not Found")
            return self._send(h, 200, data, ctype="application/octet-stream")
        return self._send(h, 404, b"Not Found")

    @staticmethod
    def _send(h, status: int, body: bytes, headers: dict | None = None,
              ctype: str = "application/json") -> None:
        h.send_response(status)
        if status != 304:
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.end_headers()
        if status != 304 and body:
            h.wfile.write(body)


def newer_than(version: str) -> str:
    """A version one patch after `version` (X.Y.Z)."""
    v = parse_version(version)
    assert v is not None
    return f"{v.major}.{v.minor}.{v.patch + 1}"
