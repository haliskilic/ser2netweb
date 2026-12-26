"""The update check against a stand-in for GitHub on 127.0.0.1 (tests/_fake_github.py) and
a temporary folder: the real GitHub is never asked.

  * GitHub: a newer release is found, its manifest checked against SHA256SUMS, the
    SHA-256 the API lists and GitHub's attestations (release.yml at the tag); the second
    check asks only releases/latest with the ETag (304) and nothing else; a newer release
    then is fetched; the same version, a pre-release, a missing attestation, one of another
    workflow, another SHA-256 in the API, a manifest over the size limit;
  * every request says User-Agent: ser2netweb and nothing about this node (no version, no
    id, no other header of ours);
  * GitHub's rate limit: the time it names is kept, and nothing is asked of the API before
    it (the check says so);
  * a folder's release (no GitHub): offered when newer and its files agree; the same, an
    older version, a pre-release are not; a wrong hash rejects it; this installation's file
    missing or resized is said; an older version than the manifest's min_from is told to
    update by hand;
  * a folder that holds a release: compared with GitHub's manifest of the release (the
    same: available; another: rejected; GitHub out of reach: unverified; no such release:
    rejected), or not at all with require_github_match off (not one request to GitHub);
    the URL source likewise from a local web server; a peer source is not asked without
    the cluster (tests/updates/test_update_relay.py asks one), the next source answers; the first
    source that answers wins;
  * the checker (UpdateChecker): nothing at all while the mode is off (no request, no state
    file), the first check after the start delay, at most one scheduled check per
    check_every_h (plus jitter), "Check now" at most once a minute, the state file keeps
    the next time, the ETag and what was found across a restart; update_available is sent
    once per version (also after a restart), update_installed at the first start of a newer
    version;
  * an https:// redirect to http:// is refused.

Run: python3 tests/updates/test_update_check.py
"""
import asyncio
import functools
import hashlib
import http.server
import json
import os
import shutil
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__
from ser2netweb.config import AppConfig, UpdateSettings, UpdateSource
from ser2netweb.updates import MANIFEST, SUMS, net, service
from ser2netweb.updates.check import Cache, run_check
from ser2netweb.updates.manifest import check_sums, dumps, parse_sums
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"
OLDER = "3.0.0"
# what a request of the check may carry (urllib's own and GitHub's API headers)
ALLOWED_HEADERS = {"accept-encoding", "host", "user-agent", "connection", "accept",
                   "x-github-api-version", "if-none-match"}


def github_check(gh, cache, current=__version__, key="wheel", **settings):
    return run_check(UpdateSettings(**settings), current, key, cache, api=gh.url, site=gh.url)


def test_github():
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        cache = Cache()
        r = github_check(gh, cache)
        assert r["state"] == "available", r
        assert r["latest"]["version"] == MINOR and r["latest"]["kind"] == "minor", r
        assert r["verification"] == {"sums": "ok", "attestation": "ok"}, r
        assert r["source"] == {"kind": "github", "where": ""} and not r["problems"], r
        paths = [p for _m, p, _h in gh.requests]
        assert paths[0] == "/repos/haliskilic/ser2netweb/releases/latest", paths
        assert f"/haliskilic/ser2netweb/releases/download/v{MINOR}/{MANIFEST}" in paths
        assert f"/haliskilic/ser2netweb/releases/download/v{MINOR}/{SUMS}" in paths
        attested = [p for p in paths if "/attestations/" in p]
        manifest_sha = hashlib.sha256(gh.releases[f"v{MINOR}"]["files"][MANIFEST]).hexdigest()
        assert attested == [f"/repos/haliskilic/ser2netweb/attestations/sha256:{manifest_sha}"], \
            "the manifest's only: nothing tells GitHub which kind of installation asks"
        for _m, path, headers in gh.requests:
            assert headers.get("User-Agent") == "ser2netweb", (path, headers)
            extra = {k.lower() for k in headers} - ALLOWED_HEADERS
            assert not extra, (path, extra)
            assert __version__ not in json.dumps(headers), "no version in any header"
        # the ETag: the next check asks releases/latest only, and gets a 304
        n = len(gh.requests)
        r2 = github_check(gh, cache)
        new = gh.requests[n:]
        assert [p for _m, p, _h in new] == ["/repos/haliskilic/ser2netweb/releases/latest"], new
        assert new[0][2].get("If-None-Match") == cache.etag and cache.etag, new
        assert r2["state"] == "available" and r2["latest"]["version"] == MINOR, r2
        # a newer release: fetched again (its attestations too)
        gh.publish(MAJOR)
        n = len(gh.requests)
        r3 = github_check(gh, cache)
        assert r3["latest"]["version"] == MAJOR and r3["latest"]["kind"] == "major", r3
        assert any(MANIFEST in p for _m, p, _h in gh.requests[n:])
        # this version itself is the latest: up to date, no manifest fetched
        gh.publish(__version__)
        n = len(gh.requests)
        r4 = github_check(gh, Cache())
        assert r4["state"] == "current" and r4["latest"] == {"version": __version__}, r4
        assert len(gh.requests[n:]) == 1, gh.requests[n:]
        # a pre-release as "latest" (GitHub never answers one; a release flagged as one)
        gh.publish(PATCH, prerelease=True)
        r5 = github_check(gh, Cache())
        assert r5["state"] == "current" and r5["problems"][0]["code"] == "prerelease", r5
    print("GitHub: a newer release with its manifest, SHA256SUMS and attestations; then only "
          "releases/latest with the ETag (304); a newer one fetched again; the same version "
          "or a pre-release not offered; User-Agent ser2netweb and nothing about this node  OK")


def test_github_verification():
    with FakeGitHub() as gh:
        gh.publish(PATCH, attest=False)
        r = github_check(gh, Cache())
        assert r["state"] == "unverified" and r["verification"]["attestation"] == "missing", r
        assert {p["code"] for p in r["problems"]} == {"attestation-missing"}, r
    with FakeGitHub() as gh:
        every = gh.publish(PATCH, attest=False)
        for name, data in every.items():
            if name != SUMS:
                gh.attest(hashlib.sha256(data).hexdigest(), f"v{PATCH}",
                          workflow=".github/workflows/someone-else.yml")
        r = github_check(gh, Cache())
        assert r["state"] == "unverified" and r["verification"]["attestation"] == "other", r
        assert "someone-else.yml" in r["problems"][0]["args"][1], r
    with FakeGitHub() as gh:  # an attestation for another tag
        every = gh.publish(PATCH, attest=False)
        for name, data in every.items():
            gh.attest(hashlib.sha256(data).hexdigest(), "v0.0.1")
        assert github_check(gh, Cache())["verification"]["attestation"] == "other"
    with FakeGitHub() as gh:  # release.yml at the tag, of a repository whose name ends alike
        every = gh.publish(PATCH, attest=False)
        for name, data in every.items():
            gh.attest(hashlib.sha256(data).hexdigest(), f"v{PATCH}",
                      repo="someone/haliskilic/ser2netweb")
        r = github_check(gh, Cache())
        assert r["state"] == "unverified" and r["verification"]["attestation"] == "other", r
    with FakeGitHub() as gh:  # the API lists another SHA-256 for a file than the manifest
        every = gh.publish(PATCH)
        wheel = next(n for n in every if n.endswith(".whl"))
        gh.releases[f"v{PATCH}"]["files"][wheel] = b"something else"
        cache = Cache()
        r = github_check(gh, cache)
        assert r["state"] == "rejected" and {"code": "digest-differs", "args": [wheel]} in \
            r["problems"], r
        r = github_check(gh, cache)  # (304: what the API listed is kept with the release)
        assert r["state"] == "rejected", "the next check (unchanged) refuses it too"
    with FakeGitHub() as gh:  # a manifest that doesn't match SHA256SUMS
        files, manifest, sums = release_files(PATCH)
        d = json.loads(manifest)
        d["assets"]["linux-x64"]["sha256"] = "2" * 64
        gh.publish(PATCH, manifest=dumps(d))
        r = github_check(gh, Cache(), key=None)
        assert r["state"] == "rejected" and r["verification"]["sums"] == "failed", r
    with FakeGitHub() as gh:  # a manifest over the size limit is not read
        gh.publish(PATCH)
        gh.releases[f"v{PATCH}"]["files"][MANIFEST] = b"{" + b" " * 100_000 + b"}"
        r = github_check(gh, Cache())
        assert r["state"] == "failed" and "larger than" in r["sources"][0]["error"], r
    with FakeGitHub() as gh:  # a release without a manifest (before 3.3.0)
        gh.publish(PATCH)
        del gh.releases[f"v{PATCH}"]["files"][MANIFEST]
        r = github_check(gh, Cache())
        assert r["state"] == "failed" and r["problems"][0]["code"] == "no-manifest", r
    print("GitHub: no attestation or one of another workflow / tag -> unverified; another "
          "SHA-256 in the API or SHA256SUMS -> rejected; an oversized manifest is not read; a "
          "release without a manifest  OK")


def test_bad_download_not_kept():
    """One bad answer for the manifest or SHA256SUMS (cut off, a proxy's page), or files
    attached again under the same tag: the next check fetches them again."""
    page = b"<html>blocked by the proxy</html>"
    for name, bad in ((MANIFEST, page), (SUMS, page), (SUMS, None)):
        with FakeGitHub() as gh:
            every = dict(gh.publish(PATCH))
            files = gh.releases[f"v{PATCH}"]["files"]
            # (the API lists what the release has: the bad answer comes on the way)
            listed = gh._release_json(f"v{PATCH}")
            gh._release_json = lambda _tag, listed=listed: listed
            files[name] = bad if bad is not None else every[name].split(b"\n")[0] + b"\n"
            cache = Cache()
            r = github_check(gh, cache)
            assert r["state"] in ("failed", "rejected"), (name, r["state"])
            files[name] = every[name]
            r = github_check(gh, cache)
            assert r["state"] == "available", (r["state"], name, r["problems"])
            n = len(gh.requests)
            assert github_check(gh, cache)["state"] == "available" and \
                len(gh.requests) == n + 1, "kept once it is good: only releases/latest"
            # a state file that holds a bad copy (written by an earlier version)
            broken = Cache(etag=cache.etag, tag=cache.tag, digests=dict(cache.digests),
                           manifest=page, sums=cache.sums)
            assert github_check(gh, broken)["state"] == "available", "repaired"
    with FakeGitHub() as gh:   # attached again: other files under the same tag
        gh.publish(PATCH)
        cache = Cache()
        assert github_check(gh, cache)["state"] == "available"
        files, manifest, sums = release_files(PATCH, 4096)
        gh.publish(PATCH, files=files, manifest=manifest, sums=sums)
        r = github_check(gh, cache)
        assert r["state"] == "available", (r["state"], r["problems"])
    print("a bad copy of the manifest or SHA256SUMS is not kept: the next check fetches "
          "them again, also when the state file has one or the files were attached again  OK")


def test_match_is_githubs():
    """A folder with GitHub's files but a manifest that says something else about them: what
    GitHub's manifest says counts."""
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        files, raw, _sums = release_files(PATCH)
        d = json.loads(raw)
        d["min_from"] = PATCH
        manifest = dumps(d)
        sums = "".join(f"{hashlib.sha256(x).hexdigest()}  {n}\n" for n, x in sorted(
            {**files, MANIFEST: manifest}.items())).encode()
        gh.publish(PATCH, manifest=manifest, sums=sums)

        def edit(d):
            d.update(min_from="", date="2020-01-01")
        folder = _folder(tmp, PATCH, edit=edit)
        with open(os.path.join(folder, MANIFEST), "rb") as fh:
            theirs = fh.read()
        with open(os.path.join(folder, SUMS), "wb") as fh:   # (it agrees with itself)
            fh.write(b"".join(line + b"\n" for line in sums.splitlines()
                              if MANIFEST.encode() not in line)
                     + f"{hashlib.sha256(theirs).hexdigest()}  {MANIFEST}\n".encode())
        kept = {}
        r = run_check(UpdateSettings(sources=[UpdateSource("folder", path=folder)]),
                      __version__, "wheel", Cache(), api=gh.url, site=gh.url, keep=kept)
        assert r["verification"]["github"] == "match", r
        assert [p["code"] for p in r["problems"]] == ["min-from"], r["problems"]
        assert r["latest"]["min_from"] == PATCH and r["latest"]["date"] == "2026-12-20", r
        found = kept["found"]
        assert found.raw_manifest == manifest and not check_sums(
            found.manifest, parse_sums(found.raw_sums)), "GitHub's manifest is staged"
    print("a folder's manifest that has GitHub's files: min_from, the date and the notes "
          "are GitHub's  OK")


def test_odd_source_then_next():
    """A folder whose version has thousands of digits is a source that can't be read: the
    next one is asked."""
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)
        long = "9" * 5000 + ".0.0"
        folder = _folder(tmp, PATCH, edit=lambda d: d.update(version=long, tag=f"v{long}"))
        r = github_check(gh, Cache(), sources=[UpdateSource("folder", path=folder),
                                               UpdateSource()])
        assert r["state"] == "available" and r["source"]["kind"] == "github", r["problems"]
    print("a version of thousands of digits: that source is refused, the next one asked  OK")


def test_rate_limit():
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        gh.rate_limited_until = time.time() + 3600
        cache = Cache()
        r = github_check(gh, cache)
        assert r["state"] == "failed" and r["problems"][0]["code"] == "rate-limited", r
        assert abs(cache.retry_at - gh.rate_limited_until) < 2, cache
        n = len(gh.requests)
        r = github_check(gh, cache)
        assert len(gh.requests) == n, "nothing is asked before the limit ends"
        assert r["problems"][0]["code"] == "rate-limited", r
        gh.rate_limited_until = 0
        cache.retry_at = time.time() - 1
        assert github_check(gh, cache)["state"] == "available"
    print("GitHub's rate limit: its end is kept, nothing asked before it  OK")


def _mirror(tmp, version, *, tamper=False):
    folder = os.path.join(tmp, f"mirror-{version}-{tamper}")
    os.makedirs(folder)
    files, manifest, sums = release_files(version)
    if tamper:  # consistent in itself, but not GitHub's files
        files = {n: d + b"!" for n, d in files.items()}
        d = json.loads(manifest)
        for a in d["assets"].values():
            data = files[a["name"]]
            a["sha256"], a["size"] = hashlib.sha256(data).hexdigest(), len(data)
        manifest = dumps(d)
        sums = "".join(f"{hashlib.sha256(x).hexdigest()}  {n}\n"
                       for n, x in sorted({**files, MANIFEST: manifest}.items())).encode()
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return folder


def _folder(tmp: str, version: str, *, edit=None, sums=None) -> str:
    """A folder that holds a release (as --make-update-mirror leaves one)."""
    folder = os.path.join(tmp, f"mirror-{version}")
    os.makedirs(folder)
    files, raw, sums_raw = release_files(version)
    if edit is not None:
        d = json.loads(raw)
        edit(d)
        raw = dumps(d)
    for name, data in {**files, MANIFEST: raw, SUMS: sums if sums is not None else sums_raw}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return folder


def test_folder_release():
    """A folder's release through run_check (no GitHub: require_github_match off)."""
    with tempfile.TemporaryDirectory() as tmp:
        def check(folder, current="3.2.0", key="wheel"):
            s = UpdateSettings(sources=[UpdateSource("folder", path=folder)],
                               require_github_match=False)
            return run_check(s, current, key, Cache())
        good = _folder(tmp, "3.3.0")
        r = check(good)
        assert r["state"] == "available" and r["latest"]["kind"] == "minor", r
        assert r["verification"] == {"sums": "ok", "github": "skipped"}, r
        assert check(good, current="3.3.0")["state"] == "current", "the same version"
        assert check(good, current="3.4.1")["state"] == "current", "never an older version"
        assert check(good, current="2.9.0")["problems"][0]["code"] == "min-from"
        pre = _folder(tmp, "3.4.0-rc.1")
        r = check(pre)
        assert r["state"] == "current" and r["problems"][0]["code"] == "prerelease", r
        # a wrong hash in the manifest, a wrong size of the file this install needs, a
        # manifest that lacks an asset SHA256SUMS has
        wrong = _folder(tmp, "3.3.1", edit=lambda d: d["assets"]["wheel"].update(sha256="1" * 64))
        r = check(wrong)
        assert r["state"] == "rejected" and {"code": "sums-differ", "args": [
            "ser2netweb-3.3.1-py3-none-any.whl"]} in r["problems"], r
        resized = _folder(tmp, "3.3.2")
        with open(os.path.join(resized, "ser2netweb-3.3.2-py3-none-any.whl"), "ab") as fh:
            fh.write(b"!")
        r = check(resized)
        assert r["state"] == "available" and r["problems"][0]["code"] == "asset-missing", r
        os.remove(os.path.join(resized, "ser2netweb-3.3.2-py3-none-any.whl"))
        assert check(resized)["problems"][0]["code"] == "asset-missing"
        assert check(resized, key=None)["problems"] == [], "Docker needs no file"
        broken = _folder(tmp, "3.3.3", sums=b"no sums here\n")
        r = check(broken)
        assert r["state"] == "failed" and r["problems"][0]["code"] == "manifest-invalid", r
        # a mirror being refreshed: its SHA256SUMS replaced a moment after the manifest
        _f, _m, right = release_files("3.3.4")
        refreshing = _folder(tmp, "3.3.4", sums=right.split(b"\n")[0] + b"\n")  # one line

        def refreshed():
            with open(os.path.join(refreshing, SUMS), "wb") as fh:
                fh.write(right)
        timer = threading.Timer(0.3, refreshed)
        timer.start()
        r = check(refreshing)
        timer.join()
        assert r["state"] == "available", ("read again once the files agree", r)
        empty = os.path.join(tmp, "empty")
        os.makedirs(empty)
        r = check(empty)
        assert r["state"] == "failed" and r["sources"][0]["state"] == "failed", r
    print("a folder's release: offered when newer and matching; the same, an older version "
          "or a pre-release is not; a wrong hash rejects it; a missing or resized file of this "
          "installation is said  OK")


def test_folder_and_url():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        same, other = _mirror(tmp, MINOR), _mirror(tmp, MINOR, tamper=True)

        def folder_check(path, **kw):
            return run_check(UpdateSettings(sources=[UpdateSource("folder", path=path)], **kw),
                             __version__, "wheel", Cache(), api=gh.url, site=gh.url)
        r = folder_check(same)
        assert r["state"] == "available" and r["verification"]["github"] == "match", r
        assert r["source"] == {"kind": "folder", "where": same}, r
        assert [p for _m, p, _h in gh.requests] == [
            f"/haliskilic/ser2netweb/releases/download/v{MINOR}/{MANIFEST}",
            f"/files/v{MINOR}/{MANIFEST}"], "only GitHub's manifest, no API request"
        r = folder_check(other)
        assert r["state"] == "rejected" and r["verification"]["github"] == "mismatch", r
        assert r["problems"][-1]["code"] == "github-mismatch", r
        gh.down = True
        r = folder_check(same)
        assert r["state"] == "unverified" and r["verification"]["github"] == "unreachable", r
        gh.down = False
        del gh.releases[f"v{MINOR}"]
        r = folder_check(same)
        assert r["state"] == "rejected" and r["verification"]["github"] == "missing", r
        gh.requests.clear()
        r = folder_check(other, require_github_match=False)
        assert r["state"] == "available" and r["verification"]["github"] == "skipped", r
        assert gh.requests == [], "trusted as configured: GitHub is not asked at all"

        # the same files from a web server
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass
        shutil.copytree(same, os.path.join(same, "güncelle"))
        handler = functools.partial(Quiet, directory=same)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}/"
            r = run_check(UpdateSettings(sources=[UpdateSource("url", url=url)],
                                         require_github_match=False),
                          __version__, "wheel", Cache())
            assert r["state"] == "available" and r["source"]["kind"] == "url", r
            # ... in a folder with a letter outside ASCII, behind a key the server wants
            r = run_check(UpdateSettings(sources=[UpdateSource("url", url=url + "güncelle?k=ü")],
                                         require_github_match=False),
                          __version__, "wheel", Cache())
            assert r["state"] == "available", r["problems"]
            # the order: a peer (not asked without the cluster: tests/updates/test_update_relay.py
            # asks one), a folder that is not there, then the URL
            r = run_check(UpdateSettings(sources=[
                UpdateSource("peer", node="abcd1234"),
                UpdateSource("folder", path=os.path.join(tmp, "nothing")),
                UpdateSource("url", url=url.rstrip("/"))], require_github_match=False),
                __version__, "wheel", Cache())
            assert r["state"] == "available" and r["source"]["kind"] == "url", r
            assert [e["state"] for e in r["sources"]] == ["failed", "failed", "answered"], r
            assert r["problems"] == [], "the sources that did not answer are in `sources`"
        finally:
            httpd.shutdown()
            httpd.server_close()
        r = run_check(UpdateSettings(sources=[UpdateSource("peer", node="abcd1234")]),
                      __version__, "wheel", Cache())
        assert r["state"] == "failed" and r["problems"][0]["code"] == "peer-elsewhere", r
        r = run_check(UpdateSettings(sources=[]), __version__, "wheel", Cache())
        assert r["state"] == "failed" and r["problems"][0]["code"] == "no-source", r
    print("folder / URL: GitHub's manifest the same -> available, another -> rejected, out "
          "of reach -> unverified, no such release -> rejected; not asked without "
          "require_github_match; a peer only with the cluster; the first source that answers "
          "wins  OK")


class _Notifier:
    def __init__(self, events=("update_available", "update_installed")):
        self.settings = types.SimpleNamespace(enabled=True, events=list(events))
        self.sent: list = []

    def emit(self, event, key, mapping, detail="", **kw):
        if not self.settings.enabled or event not in self.settings.events:
            return False
        self.sent.append((event, key, detail))
        return True


def _state(tmp, **updates):
    cfg = AppConfig()
    cfg.updates = UpdateSettings(**updates)
    lines: list = []
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, log=lines.append,
                               notifier=_Notifier(), service_name="")
    st.lines = lines
    return st


def _checker(st, gh):
    c = service.UpdateChecker(st)
    c.api = c.site = gh.url
    return c


async def _until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.05)


def _awaits(task, name: str) -> bool:
    """Is `task` suspended somewhere in the coroutine `name` (its chain of awaits)?"""
    aw = task.get_coro() if task is not None else None
    while aw is not None:
        if getattr(getattr(aw, "cr_code", None), "co_name", "") == name:
            return True
        aw = getattr(aw, "cr_await", None)
    return False


def test_checker():
    first, idle = service.FIRST_DELAY_S, service.IDLE_S
    tmp = tempfile.mkdtemp(prefix="s2n-upd-")
    try:
        with FakeGitHub() as gh:
            gh.publish(MINOR)

            async def scenario():
                # off: nothing at all, also with a first check that would be due at once
                service.FIRST_DELAY_S, service.IDLE_S = (0.0, 0.0), 0.2
                st = _state(tmp, mode="off")
                c = _checker(st, gh)
                await c.start()
                await asyncio.sleep(0.8)
                assert gh.requests == [] and not os.path.exists(c.path), "nothing while off"
                # (3.5.0: the ring in every mode, for a Fleet updates page)
                assert c.status() == {"mode": "off", "current": __version__, "state": "off",
                                      "ring": "main", "ring_wait_days": 0}
                assert c.summary() == {"mode": "off", "state": "off", "ring": "main",
                                       "ring_wait_days": 0, "peer_manage": False}
                try:
                    await c.check_now()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("checked while off")
                # switched on: the first check comes after the start delay (0 here)
                st.config.updates.mode = "notify"
                c.settings_changed()
                await _until(lambda: c.result.get("state") == "available")
                await c.stop()
                assert c.status()["latest"]["version"] == MINOR
                assert c.summary()["state"] == "available" and c.summary()["latest"] == MINOR
                interval = st.config.updates.check_every_h * 3600.0
                checked = c.result["checked_at"]
                assert checked + interval <= c.next_at <= checked + interval + 3600.0, \
                    (checked, c.next_at)
                assert [e for e, _k, _d in st.notifier.sent] == ["update_available"]
                assert MINOR in st.notifier.sent[0][2] and "releases/tag/v" in \
                    st.notifier.sent[0][2]
                assert any(f"ser2netweb {MINOR} is available" in line for line in st.lines)
                saved = service.load_state(c.path)
                assert saved["version"] == __version__ and saved["notified"] == [MINOR]
                assert saved["github"]["etag"] and saved["next_at"] == c.next_at
                # "Check now": at once, then not again within a minute
                n = len(gh.requests)
                out, asked = await c.check_now()
                assert asked and out["state"] == "available" and len(gh.requests) == n + 1
                out, asked = await c.check_now()
                assert not asked and len(gh.requests) == n + 1
                assert [e for e, _k, _d in st.notifier.sent] == ["update_available"], \
                    "once per version"

                # a restart: the state file's next time, ETag and result are used; no
                # notification again; the first check not before the start delay
                service.FIRST_DELAY_S = (900.0, 2700.0)
                saved = service.load_state(c.path)
                st2 = _state(tmp)
                c2 = _checker(st2, gh)
                n = len(gh.requests)
                before = time.time()
                await c2._load()
                assert c2.result.get("state") == "available", c2.result
                assert c2.next_at >= max(saved["next_at"], before + 900.0)
                assert len(gh.requests) == n and st2.notifier.sent == []
                await c2.check()
                assert st2.notifier.sent == [], "notified before the restart"
                assert len(gh.requests) == n + 1, "only releases/latest (304)"

                # a changed interval while it runs: the next check is planned again, and
                # the state file has the new time (no request for it)
                assert c2.next_at > time.time() + 23 * 3600.0
                await c2.start()
                st2.config.updates.check_every_h = 1
                c2.settings_changed()
                await _until(lambda: c2.next_at is not None
                             and c2.next_at < time.time() + 2 * 3600.0
                             and service.load_state(c2.path).get("next_at") == c2.next_at)
                await c2.stop()
                assert len(gh.requests) == n + 1
                # a change that comes in together with a sleep's timeout counts, and is not
                # left set for the sleep after it (which would plan once more)
                # (the wait _sleep makes: ser2netweb.asyncwait's, asyncio.wait_for on 3.12+)
                kept = service.asyncwait.wait_for

                async def timed_out_with_a_change(waiting, timeout):
                    waiting.close()
                    c2.settings_changed()
                    raise asyncio.TimeoutError
                service.asyncwait.wait_for = timed_out_with_a_change
                try:
                    assert await c2._sleep(0.01) is True
                finally:
                    service.asyncwait.wait_for = kept
                assert await c2._sleep(0.01) is False
                # a stop right after a change ends: Python 3.10 / 3.11's asyncio.wait_for lost
                # the cancellation that came as the sleep was woken, and stop() waited for good
                for turns in range(3):
                    await c2.start()
                    await _until(lambda: _awaits(c2._task, "_sleep"))
                    c2.settings_changed()
                    for _ in range(turns):
                        await asyncio.sleep(0)
                    stopping = asyncio.ensure_future(c2.stop())
                    done, _ = await asyncio.wait({stopping}, timeout=10)
                    assert done, f"stop() {turns} loop turn(s) after a change did not end"

                # update_installed: the first start of a newer version than the last
                data = service.load_state(c.path)
                data["version"] = OLDER
                service.save_state(c.path, data)
                st3 = _state(tmp)
                c3 = _checker(st3, gh)
                await c3._load()
                assert st3.notifier.sent == [("update_installed", f"update:{__version__}",
                                              f"{OLDER} → {__version__}")], st3.notifier.sent
                assert service.load_state(c3.path)["version"] == __version__
                c4 = _checker(_state(tmp), gh)
                await c4._load()
                assert c4.state.notifier.sent == [], "only at that first start"

                # with the event off nothing is remembered as sent: it goes out once it is on
                shutil.rmtree(tmp)
                os.makedirs(tmp)
                st5 = _state(tmp)
                st5.notifier.settings.events = []
                c5 = _checker(st5, gh)
                await c5.check()
                assert st5.notifier.sent == [] and not service.load_state(c5.path).get("notified")
                st5.notifier.settings.events = ["update_available"]
                await c5.check()
                assert [e for e, _k, _d in st5.notifier.sent] == ["update_available"]
            if sys.platform == "win32" and sys.version_info < (3, 11):
                # CPython 3.10's ProactorEventLoop can crash on teardown (gh-87224) with
                # pending self-pipe overlapped I/O after asyncio.to_thread.
                loop = asyncio.SelectorEventLoop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(scenario())
                finally:
                    try:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                        loop.run_until_complete(loop.shutdown_default_executor())
                    finally:
                        asyncio.set_event_loop(None)
                        loop.close()
            else:
                asyncio.run(scenario())
    finally:
        service.FIRST_DELAY_S, service.IDLE_S = first, idle
        shutil.rmtree(tmp, ignore_errors=True)
    rng = __import__("random").Random(1)
    for hours in (1, 24, 168):
        j = [service.jitter(hours * 3600.0, rng) for _ in range(200)]
        assert 0 <= min(j) and max(j) <= min(3600.0, hours * 360.0), (hours, max(j))
    print("checker: nothing while off; the first check after the start delay; the next one "
          "check_every_h (plus jitter) later; Check now once a minute; the state file across "
          "a restart; update_available once per version, update_installed at the first start "
          "of a newer version  OK")


def test_redirect_to_http_refused():
    req = urllib.request.Request("https://github.com/x")
    try:
        net._Redirects().redirect_request(req, None, 302, "Found", {}, "http://evil.example/")
    except urllib.error.HTTPError as e:
        assert "refused" in str(e.msg), e
    else:
        raise AssertionError("followed https -> http")
    for target in ("file:///etc/passwd", "ftp://x/"):
        try:
            net._Redirects().redirect_request(urllib.request.Request("http://a/"), None, 302,
                                              "Found", {}, target)
        except urllib.error.HTTPError:
            continue
        raise AssertionError(target)
    try:
        net.fetch("file:///etc/passwd", max_bytes=10)
    except net.FetchError as e:
        assert "not an http(s) address" in str(e)
    else:
        raise AssertionError("fetched a file:// URL")
    print("an https:// -> http:// (or file://) redirect is refused, a file:// URL too  OK")


def main():
    test_github()
    test_github_verification()
    test_bad_download_not_kept()
    test_match_is_githubs()
    test_odd_source_then_next()
    test_rate_limit()
    test_folder_release()
    test_folder_and_url()
    test_checker()
    test_redirect_to_http_refused()
    print("\nPASS: update check (GitHub stand-in, folders, URLs, the checker)")


if __name__ == "__main__":
    main()
