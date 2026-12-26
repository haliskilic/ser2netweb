"""Staging a release (ser2netweb/updates/stage.py): this installation's file, downloaded and
verified into <data>/updates/staged/<version>/. A stand-in for GitHub on 127.0.0.1
(tests/_fake_github.py), temporary folders and a local web server: the real GitHub is never
asked.

  * GitHub: the manifest, SHA256SUMS and the file as the release has them, staged.json
    (what was verified, and how); the attestation of the manifest AND of the file are
    required: one that is missing or names another workflow refuses the release, one that
    can't be asked now means "try again later"; a file that is not the manifest's is not
    kept (no .part either); a file that is there already is not fetched again, but checked
    again; a newer release replaces the staged one; never the same version, an older one,
    a pre-release, another version than the one asked for, a release that does not update
    from this version by itself or that has no file for this installation; too little
    free disk space stops it before the download; the progress is reported;
  * a folder and a web server: trusted as configured (available), the same as GitHub's
    release (available), GitHub out of reach (unverified: staged, to be approved by an
    admin: approve() notes who), another release than GitHub's (refused, and what was
    staged goes); a file changed after the manifest was made is not kept;
  * what is staged is read back only when it is what it says: its version by the folder's
    name, plain file names only, the file there with its size; verify_staged() finds a
    changed file; a link in the folder's place is not written through;
  * the lock of the data folder: one process prepares an update at a time, a process that
    ended holds nothing.

Run: python3 tests/updates/test_update_stage.py
"""
import functools
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__
from ser2netweb.config import UpdateSettings, UpdateSource
from ser2netweb.updates import MANIFEST, SUMS, install, stage
from ser2netweb.updates.check import Cache
from ser2netweb.updates.manifest import dumps
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"


def wheel(version: str) -> str:
    return f"ser2netweb-{version}-py3-none-any.whl"


def refused(code: str, call, *words: str) -> stage.StageError:
    """`call()` raises StageError with that code (and those words)."""
    try:
        call()
    except stage.StageError as e:
        assert e.code == code, (e.code, str(e))
        for word in words:
            assert word in str(e), (word, str(e))
        return e
    raise AssertionError(f"staged, expected {code}")


def github(gh, data_dir, cache=None, key="wheel", current=__version__, **kw):
    return stage.stage(data_dir, UpdateSettings(), current, key, cache or Cache(),
                       api=gh.url, site=gh.url, **kw)


def folder_of(data_dir: str, version: str) -> str:
    return install.staged_dir(data_dir, version)


def test_github():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        every = gh.publish(MINOR)
        seen, said = [], []
        cache = Cache()
        staged, result = github(gh, tmp, cache, progress=lambda d, t: seen.append((d, t)),
                                say=said.append)
        folder = folder_of(tmp, MINOR)
        name = wheel(MINOR)
        data = every[name]
        assert sorted(os.listdir(folder)) == sorted([MANIFEST, SUMS, name, "staged.json"]), \
            os.listdir(folder)
        for kept in (MANIFEST, SUMS, name):
            with open(os.path.join(folder, kept), "rb") as fh:
                assert fh.read() == every[kept], f"{kept} as the release has it"
        with open(os.path.join(folder, "staged.json"), encoding="utf-8") as fh:
            on_disk = json.load(fh)
        assert on_disk == staged and set(staged) == {
            "format", "version", "asset", "source", "verification", "state", "approved_by",
            "staged_at"}, staged
        assert staged["format"] == 1 and staged["version"] == MINOR
        assert staged["asset"] == {"key": "wheel", "name": name, "size": len(data),
                                   "sha256": hashlib.sha256(data).hexdigest()}
        assert staged["source"] == {"kind": "github", "where": ""}
        assert staged["verification"] == {"sums": "ok", "attestation": "ok",
                                          "file_attestation": "ok"}, staged
        assert staged["state"] == "available" and staged["approved_by"] == ""
        assert abs(staged["staged_at"] - time.time()) < 60
        assert result["state"] == "available" and result["latest"]["version"] == MINOR
        assert seen and seen[-1] == (len(data), len(data)), seen
        assert any("fetching" in line for line in said) and any("staged" in line for line in said)
        paths = [p for _m, p, _h in gh.requests]
        file_sha = hashlib.sha256(data).hexdigest()
        assert f"/repos/haliskilic/ser2netweb/attestations/sha256:{file_sha}" in paths, \
            "the attestation of the file that is installed is asked for"
        assert f"/files/v{MINOR}/{name}" in paths
        assert stage.read_staged(tmp) == staged
        assert stage.staged_file(tmp, staged) == os.path.join(folder, name)
        stage.verify_staged(tmp, staged)

        # again: the file is there, so it is checked, not fetched (and nothing is asked of
        # the API but the latest release, by its ETag)
        n = len(gh.requests)
        again, _r = github(gh, tmp, cache, say=said.append)
        new = [p for _m, p, _h in gh.requests[n:]]
        assert new == ["/repos/haliskilic/ser2netweb/releases/latest"], new
        assert again["asset"] == staged["asset"] and "there already" in said[-2], said[-2:]

        # a changed file of the same size is found, and replaced by the release's
        with open(os.path.join(folder, name), "r+b") as fh:
            fh.write(b"X")
        refused("io", lambda: stage.verify_staged(tmp, staged), "not the one")
        assert stage.read_staged(tmp) is not None, "its size is right: found when installed"
        github(gh, tmp, cache)
        with open(os.path.join(folder, name), "rb") as fh:
            assert fh.read() == data
        # a file of another size is not what staged.json says is staged
        with open(os.path.join(folder, name), "ab") as fh:
            fh.write(b"!")
        assert stage.read_staged(tmp) is None

        # a newer release replaces the staged one: one release is kept
        gh.publish(MAJOR)
        newer, _r = github(gh, tmp, cache)
        assert newer["version"] == MAJOR
        assert os.listdir(os.path.dirname(folder)) == [MAJOR], os.listdir(os.path.dirname(folder))
        assert stage.read_staged(tmp)["version"] == MAJOR
        stage.remove_staged(tmp)
        assert stage.read_staged(tmp) is None and os.listdir(os.path.dirname(folder)) == []
    print("GitHub: the manifest, SHA256SUMS, the file and staged.json; both attestations "
          "asked for; a file that is there is checked, not fetched; a changed one found; a "
          "newer release replaces the staged one  OK")


def test_github_refusals():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # no attestation of the file (the manifest's is there): refused, nothing staged
        every = gh.publish(MINOR, attest=False)
        tag = f"v{MINOR}"
        gh.attest(hashlib.sha256(every[MANIFEST]).hexdigest(), tag)
        e = refused("unattested", lambda: github(gh, tmp), wheel(MINOR), "GitHub has none")
        assert e.retry is False and e.result["state"] == "available", e.result
        assert stage.read_staged(tmp) is None and not os.path.exists(
            os.path.join(folder_of(tmp, MINOR), "staged.json"))
        # ... one of another workflow, one for another tag
        file_sha = hashlib.sha256(every[wheel(MINOR)]).hexdigest()
        gh.attest(file_sha, tag, workflow=".github/workflows/someone-else.yml")
        refused("unattested", lambda: github(gh, tmp), "someone-else.yml")
        gh.attestations[file_sha] = []
        gh.attest(file_sha, "v0.0.1")
        refused("unattested", lambda: github(gh, tmp), "refs/tags/v0.0.1")
        # the manifest's attestation missing: no approval installs a release from GitHub
        gh.attestations.clear()
        gh.attest(file_sha, tag)
        e = refused("unattested", lambda: github(gh, tmp), MANIFEST)
        assert e.result["state"] == "unverified", e.result
        assert stage.read_staged(tmp) is None
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # the attestations can't be asked now: "try again later", never "fine"
        gh.publish(MINOR)
        kept, how = gh.answer, ["down"]

        def answer(h):
            if "/attestations/" not in h.path:
                return kept(h)
            if how[0] == "down":
                return gh._send(h, 503, b"down")
            return gh._send(h, 403, b'{"message": "API rate limit exceeded"}', headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 600)})
        gh.answer = answer
        e = refused("unattested", lambda: github(gh, tmp), "try again later")
        assert e.retry is True and stage.read_staged(tmp) is None
        # ... GitHub's rate limit: its end is kept, and the API not asked again before it
        how[0] = "limit"
        cache = Cache()
        e = refused("unattested", lambda: github(gh, tmp, cache), "limit of requests")
        assert e.retry is True and cache.retry_at > time.time(), cache.retry_at
        n = len(gh.requests)
        refused("failed", lambda: github(gh, tmp, cache), "limit of requests")
        assert len(gh.requests) == n and stage.read_staged(tmp) is None
        gh.answer = kept
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # the file is not the manifest's (same size; the API lists no digests): not kept
        every = gh.publish(MINOR)
        gh.no_digests = True
        gh.releases[f"v{MINOR}"]["files"][wheel(MINOR)] = b"x" * len(every[wheel(MINOR)])
        refused("io", lambda: github(gh, tmp), "SHA-256")
        folder = folder_of(tmp, MINOR)
        assert not any(n.startswith(wheel(MINOR)) for n in os.listdir(folder)), os.listdir(folder)
        assert stage.read_staged(tmp) is None
        # ... and with the API's digests the release is refused before anything is fetched
        gh.no_digests = False
        e = refused("rejected", lambda: github(gh, tmp), "GitHub lists another SHA-256")
        assert e.result["state"] == "rejected"
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # never the same version, an older one, a pre-release
        gh.publish(__version__)
        refused("current", lambda: github(gh, tmp), "no newer release")
        refused("current", lambda: github(gh, tmp, current=MAJOR), "no newer release")
        gh.publish(PATCH, prerelease=True)
        refused("current", lambda: github(gh, tmp))
        # only the version asked for
        gh.publish(MINOR)
        refused("current", lambda: github(gh, tmp, version=PATCH), f"have ser2netweb {MINOR}")
        assert github(gh, tmp, version=MINOR)[0]["version"] == MINOR
        stage.remove_staged(tmp)
        # no file for this installation; a release that does not update from this version
        refused("unsuitable", lambda: github(gh, tmp, key=None), "no file")
        refused("unsuitable", lambda: github(gh, tmp, key="solaris-sparc"), "solaris-sparc")
        files, manifest, _sums = release_files(MAJOR)
        d = json.loads(manifest)
        d["min_from"] = MINOR
        raw = dumps(d)
        sums = "".join(f"{hashlib.sha256(x).hexdigest()}  {n}\n"
                       for n, x in sorted({**files, MANIFEST: raw}.items())).encode()
        gh.publish(MAJOR, manifest=raw, sums=sums)
        refused("unsuitable", lambda: github(gh, tmp), "by hand")
        assert github(gh, tmp, current=MINOR)[0]["version"] == MAJOR, "from min_from on"
        stage.remove_staged(tmp)
        # too little free disk space: said before anything is fetched
        gh.publish(f"{V.major + 2}.0.0")
        kept, n = stage._free, len(gh.requests)
        stage._free = lambda folder: 1024
        try:
            refused("space", lambda: github(gh, tmp), "free")
        finally:
            stage._free = kept
        assert not any("/files/" in p and p.endswith(".whl") for _m, p, _h in gh.requests[n:])
        # no source answers
        gh.down = True
        e = refused("failed", lambda: github(gh, tmp), "no update source answered")
        assert e.result["state"] == "failed"
    print("GitHub: a missing attestation (of the file or of the manifest) or one of another "
          "workflow or tag refuses the release; one that can't be asked is \"try again "
          "later\"; a file that is not the manifest's is not kept; never the same version, an "
          "older one, a pre-release or another than asked for; min_from; no file for this "
          "installation; disk space  OK")


def _mirror(tmp: str, version: str, name: str = "mirror", tamper: bool = False) -> str:
    folder = os.path.join(tmp, name)
    os.makedirs(folder)
    files, manifest, sums = release_files(version)
    if tamper:  # consistent in itself, but not GitHub's files
        files = {n: d[:-1] + b"!" for n, d in files.items()}
        d = json.loads(manifest)
        for a in d["assets"].values():
            a["sha256"] = hashlib.sha256(files[a["name"]]).hexdigest()
        manifest = dumps(d)
        sums = "".join(f"{hashlib.sha256(x).hexdigest()}  {n}\n"
                       for n, x in sorted({**files, MANIFEST: manifest}.items())).encode()
    for fname, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, fname), "wb") as fh:
            fh.write(data)
    return folder


def test_folder_and_url():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir)
        # (a folder with a space in its name, as a share has)
        same = _mirror(tmp, MINOR, "the share")
        other = _mirror(tmp, MINOR, "another", tamper=True)

        def from_folder(path, **kw):
            s = UpdateSettings(sources=[UpdateSource("folder", path=path)], **kw)
            return stage.stage(data_dir, s, __version__, "wheel", Cache(), api=gh.url,
                               site=gh.url)
        # trusted as configured: nothing is asked of GitHub
        staged, _r = from_folder(same, require_github_match=False)
        assert staged["state"] == "available" and staged["source"] == {
            "kind": "folder", "where": same}, staged
        assert staged["verification"] == {"sums": "ok", "github": "skipped"}, staged
        assert gh.requests == []
        with open(stage.staged_file(data_dir, staged), "rb") as fh, \
                open(os.path.join(same, wheel(MINOR)), "rb") as src:
            assert fh.read() == src.read()
        # the same files as GitHub's release
        gh.publish(MINOR)
        staged, _r = from_folder(same)
        assert staged["state"] == "available" and staged["verification"]["github"] == "match"
        assert "file_attestation" not in staged["verification"]
        # GitHub out of reach: staged, but unverified; an admin's approval is noted
        gh.down = True
        staged, _r = from_folder(same)
        assert staged["state"] == "unverified" and staged["approved_by"] == "", staged
        assert staged["verification"]["github"] == "unreachable"
        approved = stage.approve(data_dir, staged, "admin")
        assert approved["approved_by"] == "admin" and stage.read_staged(data_dir) == approved
        gh.down = False
        # another release than GitHub's: refused, and what was staged goes
        e = refused("rejected", lambda: from_folder(other), "differ from GitHub")
        assert e.result["verification"]["github"] == "mismatch"
        assert stage.read_staged(data_dir) is None, "what was staged is not to be installed"
        assert os.listdir(os.path.dirname(folder_of(data_dir, MINOR))) == []
        # a file changed after the manifest was made (same size, then another size)
        path = os.path.join(same, wheel(MINOR))
        with open(path, "rb") as fh:
            good = fh.read()
        with open(path, "wb") as fh:
            fh.write(b"y" * len(good))
        refused("io", lambda: from_folder(same, require_github_match=False), "SHA-256")
        left = os.listdir(folder_of(data_dir, MINOR))
        assert not any(n.startswith(wheel(MINOR)) for n in left), left
        with open(path, "wb") as fh:
            fh.write(good + b"more")
        refused("io", lambda: from_folder(same, require_github_match=False))
        os.remove(path)
        refused("io", lambda: from_folder(same, require_github_match=False), "copied")
        with open(path, "wb") as fh:
            fh.write(good)

        # the same files from a web server
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass
        httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Quiet, directory=same))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}"
            s = UpdateSettings(sources=[UpdateSource("url", url=url)],
                               require_github_match=False)
            stage.remove_staged(data_dir)
            staged, _r = stage.stage(data_dir, s, __version__, "wheel", Cache())
            assert staged["state"] == "available" and staged["source"] == {
                "kind": "url", "where": url}, staged
            with open(stage.staged_file(data_dir, staged), "rb") as fh:
                assert fh.read() == good
        finally:
            httpd.shutdown()
            httpd.server_close()
    print("a folder and a web server: trusted as configured, the same as GitHub's release, "
          "GitHub out of reach -> unverified and an approval noted, another release than "
          "GitHub's -> refused and unstaged; a changed file is not kept  OK")


def test_what_is_read_back():
    asset = {"key": "wheel", "name": wheel(MINOR), "sha256": "a" * 64, "size": 3}
    good = {"format": 1, "version": MINOR, "asset": asset, "source": {"kind": "github",
            "where": ""}, "verification": {}, "state": "available", "approved_by": "",
            "staged_at": 1.0}
    assert stage.valid_staged(good, MINOR) is good and stage.valid_staged(good) is good
    for change in ({"version": MAJOR}, {"state": "rejected"}, {"asset": []}, {"source": "x"},
                   {"asset": {**asset, "name": "../escape.whl"}},
                   {"asset": {**asset, "name": "a/b.whl"}},
                   {"asset": {**asset, "name": ".hidden"}},
                   {"asset": {**asset, "sha256": "A" * 64}},
                   {"asset": {**asset, "sha256": "a" * 63}},
                   {"asset": {**asset, "size": "3"}}, {"asset": {**asset, "size": True}},
                   {"approved_by": 7}):
        assert stage.valid_staged({**good, **change}, MINOR) is None, change
    assert stage.valid_staged(None) is None and stage.valid_staged([]) is None
    with tempfile.TemporaryDirectory() as tmp:
        assert stage.read_staged(tmp) is None, "no updates folder"
        folder = folder_of(tmp, MINOR)
        os.makedirs(folder)
        assert stage.read_staged(tmp) is None, "no staged.json"
        install.write_json(os.path.join(folder, "staged.json"), good)
        assert stage.read_staged(tmp) is None, "the file is not there"
        with open(os.path.join(folder, asset["name"]), "wb") as fh:
            fh.write(b"abc")
        assert stage.read_staged(tmp) == good
        refused("io", lambda: stage.verify_staged(tmp, good))   # (another SHA-256)
        # a staged.json of another version than its folder, a folder that names none
        os.rename(folder, folder_of(tmp, MAJOR))
        assert stage.read_staged(tmp) is None
        os.rename(folder_of(tmp, MAJOR), os.path.join(os.path.dirname(folder), "latest"))
        assert stage.read_staged(tmp) is None
        stage.remove_staged(tmp)
        assert os.listdir(os.path.dirname(folder)) == []
        if hasattr(os, "symlink") and os.name == "posix":
            # a link in the staged folder's place: staging does not write through it
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            os.symlink(outside, folder)
            mirror = _mirror(tmp, MINOR)
            s = UpdateSettings(sources=[UpdateSource("folder", path=mirror)],
                               require_github_match=False)
            staged, _r = stage.stage(tmp, s, __version__, "wheel", Cache())
            assert os.listdir(outside) == [] and not os.path.islink(folder)
            assert stage.read_staged(tmp) == staged
            # ... and the staged file itself is no link to something else
            path = stage.staged_file(tmp, staged)
            os.rename(path, path + ".real")
            os.symlink(path + ".real", path)
            assert stage.read_staged(tmp) is None
            refused("io", lambda: stage.verify_staged(tmp, staged))
    print("what is staged is read back only when it is what it says (its folder's version, "
          "plain file names, the file with its size); a link is neither written nor read "
          "through  OK")


_HOLD = """
import sys, time
sys.path.insert(0, sys.argv[1])
from ser2netweb.updates import install
with install.locked(sys.argv[2]):
    print("held", flush=True)
    time.sleep(float(sys.argv[3]))
"""


def test_staged_order():
    """A release staged beside an old one that could not be removed: the newer one is read,
    by its numbers."""
    with tempfile.TemporaryDirectory() as tmp:
        for version in ("3.9.1", "3.10.0", "3.10.0-rc.1", "notes"):
            folder = os.path.join(install.updates_dir(tmp), install.STAGED_DIR, version)
            os.makedirs(folder)
            with open(os.path.join(folder, "f.whl"), "wb") as fh:
                fh.write(b"x")
            install.write_json(os.path.join(folder, install.STAGED_FILE), {
                "version": version, "state": "available", "approved_by": "",
                "asset": {"key": "wheel", "name": "f.whl", "sha256": "0" * 64, "size": 1},
                "source": {"kind": "github", "where": ""}, "verification": {}})
        got = stage.read_staged(tmp)
        assert got is not None and got["version"] == "3.10.0", got
    print("two staged releases: the newer one by its numbers is read (3.10.0, not 3.9.1)  OK")


def test_lock():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    with tempfile.TemporaryDirectory() as tmp:
        with install.locked(tmp):
            assert os.path.isfile(install.file_path(tmp, install.LOCK_FILE))
            try:
                with install.locked(tmp):
                    raise AssertionError("held twice")
            except install.InstallError as e:
                assert "another update" in str(e)
        with install.locked(tmp):   # free again
            pass
        # another process holds it; once that process has ended (however), it is free
        proc = subprocess.Popen([sys.executable, "-c", _HOLD, root, tmp, "30"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert proc.stdout.readline().strip() == b"held", proc.stderr.read()
            try:
                with install.locked(tmp):
                    raise AssertionError("held by two processes")
            except install.InstallError:
                pass
        finally:
            proc.kill()
            proc.communicate()
        with install.locked(tmp):
            pass
        # a folder that can't be made: the block runs without the lock
        blocked = os.path.join(tmp, "a-file")
        open(blocked, "w").close()
        with install.locked(blocked):
            pass
    print("the lock: one process prepares an update at a time; a process that ended (also "
          "killed) holds nothing  OK")


def main():
    test_github()
    test_github_refusals()
    test_folder_and_url()
    test_what_is_read_back()
    test_staged_order()
    test_lock()
    print("\nPASS: staging a release (GitHub stand-in, a folder, a web server)")


if __name__ == "__main__":
    main()
