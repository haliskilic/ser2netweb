"""root's updater of the Linux binary (ser2netweb/updates/install/linux.py), run here as a
normal user on a system in a scratch folder: every path is the test's own, GitHub is the
stand-in on 127.0.0.1 (tests/_fake_github.py), systemctl only writes down what it was asked,
and "root" is whoever runs the test. The data folder is treated as the service account's:
whatever is in it must not decide anything.

  * the happy path: a genuine newer release that ser2netweb staged is installed, the binary
    before kept as .previous, the helper unit restarted when it runs, then the service, the
    new version's result.json awaited, outcome.json written;
  * the request: taken away first, whatever it is (a link, a folder, too large, not a
    request); only a release newer than the binary; the asset is this installation's, not
    the one a request names; only root's unit runs it;
  * what root trusts: the trust file (missing: GitHub only; not root's, a link, malformed:
    nothing); GitHub's release, its manifest against SHA256SUMS and the API's SHA-256, the
    attestation of the manifest and of the file, each required; a folder or web server the
    file lists, compared with GitHub's manifest unless root switched that off (then not the
    service account's, not writable by everyone, https:// only);
  * the staged file: never through a link, never a FIFO, exactly the trusted size and
    SHA-256, checked on the bytes that are copied;
  * rollback: a result that is not ok, none in time, one of another request or version, a
    service that is not active, a restart that fails, a stop signal; the .previous of the
    update before survives a failed update and goes with a successful one;
  * the updater killed (SIGKILL; once for real, in a process of its own) after the swap,
    before it, on the way back: root's note of the update stays, and the next run finishes
    the update (the new version's word, or a restart and its report, pending.json written
    again from the note; kept or put back), or puts the names back as they were; a note
    that can't be used, another update asked for since, `sudo ser2netweb --update`;
  * one update at a time (the lock is root's, in the program's folder), outcome.json never
    through a link and owned by the data folder's owner, an updates folder that is a link;
  * the real systemctl call (a program, its environment), `sudo ser2netweb --update`'s
    entry (install_release), and what ser2netweb itself does: installer(), available(),
    begin() under systemd and for a binary run by hand; trusted_sources().

Who writes result.json is one parameter (Box.result): here the test does, in the place of
the new version's self-check.

Run: python3 tests/updates/test_update_linux.py   (Linux)
"""
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import types

if not sys.platform.startswith("linux"):
    print("SKIP: the updater of the Linux binary runs on Linux")
    raise SystemExit(0)

import fcntl  # (POSIX only: after the check above)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)
from tests._fake_github import FakeGitHub, release_files

from ser2netweb.updates import MANIFEST, SUMS, github, install
from ser2netweb.updates.install import linux
from ser2netweb.updates.manifest import build, dumps

OLD, NEW = "3.2.0", "3.2.1"
KEY, NAME = "linux-x64", "ser2netweb-linux-x64"
OLD_PROGRAM = b"#!/bin/sh\n# the installed ser2netweb " + OLD.encode() + b"\n"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def write(path: str, data: bytes, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    os.chmod(path, mode)


def release(version: str, *, min_from: str = "3.0.0", size: int = 2048):
    """(files, manifest, SHA256SUMS) of a release, as _fake_github.release_files makes one,
    with its own min_from."""
    files, _manifest, _sums = release_files(version, size)
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files.items():
            write(os.path.join(tmp, name), data)
        manifest = dumps(build(tmp, version, "2026-12-20", min_from=min_from))
    every = {**files, MANIFEST: manifest}
    sums = "".join(f"{sha(d)}  {n}\n" for n, d in sorted(every.items())).encode()
    return files, manifest, sums


class Killed(BaseException):
    """The updater is killed here (SIGKILL): nothing of it runs on, but what the operating
    system does at a process's end (its files closed, the lock with them)."""


class Box:
    """A system in a scratch folder: the program's folder with the installed binary, /etc
    with the trust file and systemd's units, the data folder as ser2netweb leaves it, and a
    systemctl that writes down what it was asked. `result`: what the "new version" answers
    once it is started ("ok", "not-ok", "none", or a function of the box)."""

    def __init__(self, gh: FakeGitHub, result="ok") -> None:
        self.gh = gh
        self.tmp = tempfile.mkdtemp(prefix="s2n_upd_")
        self.bin = os.path.join(self.tmp, "usr", "local", "bin", "ser2netweb")
        write(self.bin, OLD_PROGRAM, 0o755)
        self.etc = os.path.join(self.tmp, "etc", "ser2netweb")
        os.makedirs(self.etc)
        os.chmod(self.etc, 0o755)
        self.trust_file = os.path.join(self.etc, "update-trust.json")
        self.units = os.path.join(self.tmp, "etc", "systemd", "system")
        os.makedirs(self.units)
        self.data = os.path.join(self.tmp, "var", "lib", "ser2netweb")
        self.updates = os.path.join(self.data, "updates")
        os.makedirs(self.updates)
        os.chmod(self.data, 0o700)
        self.result = result
        self.service, self.helper, self.restart_rc = "active", "inactive", 0
        # the updater is killed at this systemctl call: before it ("before") or once it is
        # done ("after"), as (call, when)
        self.kill: tuple[str, str] | None = None
        self.calls: list[str] = []
        self.log: list[str] = []
        self.request: dict = {}
        self.system = linux.System(
            binary=self.bin, data_dir=self.data, unit_dir=self.units,
            trust_file=self.trust_file, cgroup_file=os.path.join(self.tmp, "cgroup"),
            run=self.systemctl, root=os.getuid(), version=OLD, asset_key=KEY,
            health_timeout=0.6, poll=0.02, lock_wait=0.0, cool_down=0.0,
            executable=self.bin)   # (the updater runs the installed binary)
        self.trust({"sources": [{"kind": "github"}]})

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- root's side ----
    def trust(self, doc, mode: int = 0o644, github_at: bool = True) -> None:
        """Write the trust file (None: remove it), with the stand-in as GitHub's address."""
        if os.path.lexists(self.trust_file):
            os.remove(self.trust_file)
        if doc is None:
            return
        if isinstance(doc, dict):
            doc = {"format": 1, **doc}
            if github_at:
                doc.setdefault("github", {"api": self.gh.url, "site": self.gh.url})
            doc = json.dumps(doc).encode()
        write(self.trust_file, doc, mode)

    def systemctl(self, args: list[str], timeout: float) -> tuple[int, str]:
        kill, self.kill = (self.kill, None) if self.kill and self.kill[0] == " ".join(
            args) else (None, self.kill)
        if kill and kill[1] == "before":
            raise Killed(" ".join(args))
        said = self._systemctl(args)
        if kill:
            raise Killed(" ".join(args))
        return said

    def _systemctl(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(" ".join(args))
        verb, unit = args[0], args[1]
        if verb == "is-active":
            state = self.service if unit == linux.SERVICE else self.helper
            return (0 if state == "active" else 3), state + "\n"
        if verb == "restart" and unit == linux.SERVICE:
            if self.restart_rc:
                return self.restart_rc, "Job for ser2netweb.service failed.\nSee the journal.\n"
            if read(self.bin) != OLD_PROGRAM:   # the new version starts, and says how it is
                self.new_version_reports()
        return 0, ""

    def new_version_reports(self) -> None:
        if callable(self.result):
            self.result(self)
        elif self.result != "none":
            problems = [] if self.result == "ok" else ["mapping m2 does not run", "bus b1 is down"]
            self.write_result(install.new_result(self.request["id"], self.request["version"],
                                                 problems))

    def write_result(self, doc: dict) -> None:
        install.write_json(os.path.join(self.updates, install.RESULT_FILE), doc)

    # ---- the service account's side ----
    def stage(self, version: str = NEW, data: bytes | None = None, name: str = NAME) -> dict:
        """Stage a release as ser2netweb does: its file (the stand-in's, unless given), the
        manifest and SHA256SUMS beside it. Returns the asset as a request names it."""
        files = self.gh.releases.get(f"v{version}", {}).get("files", {})
        data = files[NAME] if data is None else data
        folder = install.staged_dir(self.data, version)
        shutil.rmtree(os.path.join(self.updates, install.STAGED_DIR), ignore_errors=True)
        write(os.path.join(folder, name), data)
        for extra in (MANIFEST, SUMS):
            if extra in files:
                write(os.path.join(folder, extra), files[extra])
        return {"key": KEY, "name": name, "sha256": sha(data), "size": len(data)}

    def ask(self, version: str = NEW, asset: dict | None = None, **changes) -> dict:
        """request.json for `version` (staged first unless the asset is given)."""
        asset = self.stage(version) if asset is None else asset
        self.request = {**install.new_request(version, asset, "admin", running=OLD), **changes}
        install.write_json(self.path(install.REQUEST_FILE), self.request)
        return self.request

    def pending(self, snapshot: dict | None = None, request: dict | None = None) -> dict:
        """pending.json of the request asked last, as ser2netweb writes it before the
        request (install.hand_over)."""
        doc = install.new_pending(request or self.request, linux.LINUX_SYSTEMD, snapshot or {})
        install.write_json(self.path(install.PENDING_FILE), doc)
        return doc

    def path(self, name: str) -> str:
        return os.path.join(self.updates, name)

    @property
    def note_file(self) -> str:
        return os.path.join(os.path.dirname(self.bin), ".ser2netweb.update")

    def note(self) -> dict | None:
        """root's note of an update under way, None when there is none."""
        return install.read_json(self.note_file) if os.path.lexists(self.note_file) else None

    def killed(self, at: str, when: str = "before", **system) -> None:
        """Run the updater and kill it at the systemctl call `at` (Killed)."""
        self.kill = (at, when)
        try:
            self.apply(**system)
        except Killed:
            pass
        else:
            raise AssertionError(f"the updater was not killed at {at!r}: {self.log}")
        assert self.kill is None

    # ---- what happened ----
    def apply(self, **system) -> int:
        self.calls.clear()
        self.log.clear()
        s = dataclasses.replace(self.system, **system) if system else self.system
        return linux.apply_update(self.data, system=s, say=self.log.append)

    def outcome(self) -> dict | None:
        return install.read_json(self.path(install.OUTCOME_FILE))

    def program(self) -> bytes:
        return read(self.bin)

    def names(self) -> list[str]:
        """What the program's folder holds, the lock aside."""
        return sorted(n for n in os.listdir(os.path.dirname(self.bin)) if n != ".ser2netweb.lock")

    def unchanged(self) -> bool:
        return (self.program() == OLD_PROGRAM and self.names() == ["ser2netweb"]
                and not any(c.startswith("restart") for c in self.calls))


def refused(box: Box, *words: str, request_id: str | None = None, **system) -> dict:
    """The request in the box is refused: exit 1, outcome.json "failed" with these words,
    request.json gone, the program, its folder and the service untouched."""
    code = box.apply(**system)
    out = box.outcome()
    assert code == 1 and out is not None and out["state"] == "failed", (code, out, box.log)
    want = box.request.get("id", "") if request_id is None else request_id
    assert out["id"] == want and out["from"] == OLD, out
    for word in words:
        assert word in out["detail"], (word, out["detail"])
    assert "\n" not in out["detail"] and len(out["detail"]) <= 1000
    assert box.unchanged(), (box.names(), box.calls)
    assert not os.path.lexists(box.path(install.REQUEST_FILE)), "the request is taken away"
    assert any("refused, nothing changed" in line for line in box.log), box.log
    os.remove(box.path(install.OUTCOME_FILE))
    return out


def rolled_back(box: Box, *words: str, **system) -> dict:
    """The update in the box is installed and taken back: exit 1, outcome.json
    "rolled-back" with these words, the program before in place and restarted."""
    code = box.apply(**system)
    out = box.outcome()
    assert code == 1 and out is not None and out["state"] == "rolled-back", (code, out, box.log)
    assert out["id"] == box.request["id"] and (out["from"], out["to"]) == (OLD, NEW), out
    for word in words:
        assert word in out["detail"], (word, out["detail"])
    assert box.program() == OLD_PROGRAM and box.names() == ["ser2netweb"], box.names()
    assert stat.S_IMODE(os.stat(box.bin).st_mode) == 0o755
    return out


def test_installs():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            request = box.ask()
            box.write_result(install.new_result(request["id"], NEW, ["a stale one"]))
            write(box.path("pending.json"), b'{"format": 1}')
            assert box.apply() == 0, box.log
            assert box.program() == every[NAME], "the release's file is the program now"
            assert stat.S_IMODE(os.stat(box.bin).st_mode) == 0o755
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            assert read(box.bin + ".previous") == OLD_PROGRAM, "the program before is kept"
            lock = os.path.join(os.path.dirname(box.bin), ".ser2netweb.lock")
            assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600
            assert box.calls == ["is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service",
                                 "is-active ser2netweb.service"], box.calls
            out = box.outcome()
            assert (out["state"], out["id"], out["from"], out["to"]) == (
                "installed", request["id"], OLD, NEW), out
            assert stat.S_IMODE(os.stat(box.path(install.OUTCOME_FILE)).st_mode) == 0o600
            # the request is gone, the files of the others stay, no temporary file is left
            left = sorted(os.listdir(box.updates))
            assert left == ["outcome.json", "pending.json", "result.json", "staged"], left
            assert all(line.startswith(f"update {NEW} ({request['id']}): ") for line in box.log)
            said = "\n".join(box.log)
            for step in ("this binary is 3.2.0", "GitHub has 3.2.1", "attests",
                         "the staged file is the release's", f"SHA-256 {sha(every[NAME])}",
                         "kept as", "restarted", "installed:"):
                assert step in said, (step, said)
            # GitHub was asked for the release, the two files and the two attestations
            api = gh.api_requests()
            assert len(api) == 3 and api[0].endswith(f"/releases/tags/v{NEW}"), api
            assert sorted(p.rsplit(":", 1)[1] for p in api[1:]) == sorted(
                [sha(every[MANIFEST]), sha(every[NAME])]), api
            assert all(h.get("User-Agent") == "ser2netweb" for _m, _p, h in gh.requests)

            # the helper unit runs: restarted first, with the same new file
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            box.helper = "active"
            box.ask()
            assert box.apply() == 0, box.log
            assert box.calls[:3] == ["is-active ser2netweb-helper.service",
                                     "restart ser2netweb-helper.service",
                                     "restart ser2netweb.service"], box.calls
            # nothing asked: nothing done, and that is no failure
            assert box.apply() == 0 and box.calls == [] and box.log == []
            shutil.rmtree(box.updates)
            assert box.apply() == 0 and box.log == []
        finally:
            box.close()
    print("a genuine newer release: copied, swapped in, the program before kept, the helper "
          "and the service restarted, the result awaited, outcome.json written  OK")


def test_request():
    with FakeGitHub() as gh:
        gh.publish(NEW)
        gh.publish("3.1.9", latest=False)
        gh.publish(OLD, latest=False)
        box = Box(gh)
        try:
            # never the same version, never an older one: decided before anything is asked
            for version in (OLD, "3.1.9"):
                box.ask(version)
                refused(box, "is not newer than the installed 3.2.0")
            assert gh.requests == [], "nothing was asked for a version that is not newer"
            # ... whatever the request says it runs
            box.ask(OLD, **{"from": "3.0.0"})
            refused(box, "is not newer")
            # not a request: taken away all the same
            good = box.ask()
            for raw, why, rid in (
                    (b"{", "not a JSON object", ""),
                    (b"[1, 2]", "not a JSON object", ""),
                    (b"[" * 30000 + b"]" * 30000, "not a JSON object", ""),
                    (json.dumps({**good, "pad": "x" * 70000}).encode(), "larger than 65536", ""),
                    (json.dumps({**good, "version": "3.2.1-rc.1"}).encode(), "what a request must",
                     good["id"]),
                    (json.dumps({**good, "version": "../../etc"}).encode(), "what a request must",
                     good["id"]),
                    (json.dumps({**good, "id": "nope"}).encode(), "what a request must", ""),
                    (json.dumps({k: v for k, v in good.items() if k != "asset"}).encode(),
                     "what a request must", good["id"])):
                write(box.path(install.REQUEST_FILE), raw)
                refused(box, "is not a request", why, request_id=rid)
            # a link in its place: not read, removed itself; what it points at stays
            outside = os.path.join(box.tmp, "request-outside.json")
            install.write_json(outside, good)
            os.symlink(outside, box.path(install.REQUEST_FILE))
            refused(box, "is not a request (a link)", request_id="")
            assert install.read_json(outside) == good, "the link's target is untouched"
            # a folder in its place (not empty): out of the way, so the path unit rests
            os.makedirs(os.path.join(box.path(install.REQUEST_FILE), "sub"))
            refused(box, "is not a request (not a file)", request_id="")
            aside = [n for n in os.listdir(box.updates) if n.endswith(".refused")]
            assert len(aside) == 1 and aside[0].startswith("request.json."), os.listdir(box.updates)
            # (a result nested too deep for the parser is none either: test_rollback)
            # the asset is this installation's, whatever the request names
            asset = box.stage()
            for change in ({"key": "windows-x64"}, {"name": "ser2netweb-linux-arm64"},
                           {"sha256": "0" * 64}, {"size": asset["size"] + 1}):
                box.ask(asset={**asset, **change})
                refused(box, "the request is for", "this installation's file of the release is "
                             f"{NAME}")
            # only root's unit: anyone else changes nothing, not even the request
            box.ask()
            assert box.apply(root=os.getuid() + 1) == 1 and box.unchanged()
            assert os.path.exists(box.path(install.REQUEST_FILE)) and box.outcome() is None
            assert "only root's" in box.log[0], box.log
            # a CPU without a release binary
            kept = linux.howto.asset_key
            linux.howto.asset_key = lambda kind: None
            try:
                refused(box, "no release binary for this CPU", asset_key=None)
            finally:
                linux.howto.asset_key = kept
        finally:
            box.close()
    print("the request: taken away first whatever it is (not JSON, too large, a link, a "
          "folder); never the same or an older version; this installation's asset only; "
          "only root  OK")


def test_trust_file():
    with FakeGitHub() as gh:
        gh.publish(NEW)
        box = Box(gh)
        me = os.getuid()
        try:
            # missing: GitHub only (the real one: nothing names another address)
            box.trust(None)
            trust = linux.read_trust(box.trust_file, me)
            assert trust.sources == [{"kind": "github"}] and trust.require_github_match
            assert (trust.api, trust.site, trust.problem, trust.notes) == (None, None, "", [])
            assert linux.trusted_sources(box.system) == [{"kind": "github"}]
            os.rmdir(box.etc)   # (no /etc/ser2netweb at all)
            assert linux.read_trust(box.trust_file, me).sources == [{"kind": "github"}]
            os.makedirs(box.etc)
            os.chmod(box.etc, 0o755)
            # what it may say; what it can't use is left out and said
            box.trust({"sources": [
                {"kind": "folder", "path": "/mnt/updates"}, {"kind": "github"},
                {"kind": "url", "url": "https://mirror.example/ser2netweb/"},
                {"kind": "folder", "path": "/mnt/updates"},              # twice
                {"kind": "peer", "node": "n1"},                          # never trusted
                {"kind": "folder", "path": "relative/folder"},
                {"kind": "url", "url": "https://user:pw@mirror.example/"},
                {"kind": "url", "url": "ftp://mirror.example/"},
                {"kind": "github", "repo": "someone/else"},              # a key it doesn't know
                "github"], "require_github_match": False}, github_at=False)
            trust = linux.read_trust(box.trust_file, me)
            assert trust.sources == [
                {"kind": "folder", "path": "/mnt/updates"}, {"kind": "github"},
                {"kind": "url", "url": "https://mirror.example/ser2netweb/"}], trust.sources
            assert trust.require_github_match is False and trust.problem == ""
            assert [n.split(": ")[1].split(" ")[0] for n in trust.notes] == [
                f"sources[{i}]" for i in (4, 5, 6, 7, 8, 9)], trust.notes
            assert linux.trusted_sources(box.system) == trust.sources
            for value, kept in ((True, True), ("no", True), (0, True), (None, True),
                                (False, False)):
                box.trust({"require_github_match": value})
                assert linux.read_trust(box.trust_file, me).require_github_match is kept, value
            box.trust({})
            trust = linux.read_trust(box.trust_file, me)
            assert trust.sources == [{"kind": "github"}] and trust.api == gh.url == trust.site
            # a file that can't be used: nothing is trusted, and nothing installed
            cases = [
                (lambda: box.trust({}, mode=0o664), "writable by no one else"),
                (lambda: box.trust({}, mode=0o646), "writable by no one else"),
                (lambda: box.trust(b"{not json"), "not JSON"),
                (lambda: box.trust(b"[]"), 'not a JSON object with "format": 1'),
                (lambda: box.trust(json.dumps({"format": 2}).encode()), '"format": 1'),
                (lambda: box.trust({"sources": {"kind": "github"}}), '"sources" is not a list'),
                (lambda: box.trust({"github": {"api": "file:///etc"}}), '"github" must be'),
                (lambda: box.trust({"github": {"api": gh.url, "more": gh.url}}),
                 '"github" must be'),
                (lambda: box.trust({"github": "http://127.0.0.1"}), '"github" must be'),
                (lambda: box.trust(json.dumps({"format": 1, "pad": "x" * 70000}).encode()),
                 "larger than"),
            ]
            for make, why in cases:
                make()
                trust = linux.read_trust(box.trust_file, me)
                assert trust.sources == [] and why in trust.problem, (why, trust.problem)
                assert linux.trusted_sources(box.system) == []
                box.ask()
                refused(box, "can't be used", why, "installs nothing until")
            assert gh.requests == [], "nothing was asked while the trust file can't be used"
            # not root's own, in a folder that is not, a link
            box.trust({})
            assert "owned by root" in linux.read_trust(box.trust_file, me + 1).problem
            os.chmod(box.etc, 0o775)
            assert box.etc in linux.read_trust(box.trust_file, me).problem
            os.chmod(box.etc, 0o755)
            elsewhere = os.path.join(box.tmp, "trust-elsewhere.json")
            os.rename(box.trust_file, elsewhere)
            os.symlink(elsewhere, box.trust_file)
            assert "(a link)" in linux.read_trust(box.trust_file, me).problem
            box.ask()
            refused(box, "can't be used (a link)")
            # no source at all, and one the release is not at
            box.trust({"sources": []})
            box.ask()
            refused(box, "trusts no source")
            empty = os.path.join(box.tmp, "mirror-empty")
            os.makedirs(empty)
            box.trust({"sources": [{"kind": "folder", "path": empty},
                                   {"kind": "folder", "path": empty + "-none"}]})
            box.ask()
            out = refused(box, f"no source root's updater trusts has a verified release {NEW}",
                          f"the folder {empty}: {MANIFEST}: No such file",
                          f"the folder {empty}-none: No such file")
            assert "GitHub" not in out["detail"] and gh.requests == [], "only what root lists"
        finally:
            box.close()
    print("the trust file: missing is GitHub only; root's own, in root's folder, never a "
          "link; entries it can't use are left out; one that can't be used trusts nothing  OK")


def test_github():
    """What GitHub must say before its release is installed."""
    with FakeGitHub() as gh:
        box = Box(gh)
        try:
            # no such release; the staged "release" beside the file counts for nothing
            files, manifest, sums = release(NEW)
            folder = install.staged_dir(box.data, NEW)
            for name, data in {NAME: files[NAME], MANIFEST: manifest, SUMS: sums}.items():
                write(os.path.join(folder, name), data)
            write(os.path.join(folder, install.STAGED_FILE), json.dumps({
                "format": 1, "version": NEW, "state": "available",
                "verification": {"sums": "ok", "attestation": "ok"}}).encode())
            asset = {"key": KEY, "name": NAME, "sha256": sha(files[NAME]), "size": len(files[NAME])}
            box.ask(asset=asset)
            refused(box, f"GitHub has no release v{NEW}")
            # a pre-release by its flag
            gh.publish(NEW, prerelease=True)
            box.ask()
            refused(box, "is a draft or a pre-release")
            # the attestation of the manifest AND of the file, each required
            every = gh.publish(NEW, attest=False)
            gh.attestations.clear()
            box.ask()
            refused(box, f"no attestation that .github/workflows/release.yml built {MANIFEST}",
                    "GitHub has none")
            gh.attest(sha(every[MANIFEST]), f"v{NEW}")
            box.ask()
            refused(box, f"no attestation that .github/workflows/release.yml built {NAME}",
                    "GitHub has none")
            gh.attestations.clear()
            gh.attest(sha(every[NAME]), f"v{NEW}")
            box.ask()
            refused(box, f"built {MANIFEST} for v{NEW}")
            # ... from release.yml, for this tag
            gh.attestations.clear()
            gh.attest(sha(every[MANIFEST]), f"v{NEW}")
            gh.attest(sha(every[NAME]), f"v{NEW}", workflow=".github/workflows/other.yml")
            box.ask()
            refused(box, f"built {NAME}", "it names", "other.yml")
            gh.attestations.clear()
            gh.attest(sha(every[MANIFEST]), f"v{NEW}")
            gh.attest(sha(every[NAME]), "v3.1.0")
            box.ask()
            refused(box, f"built {NAME}", "refs/tags/v3.1.0")
            # ... and "could not be asked" is no yes
            kept = github.attestation
            github.attestation = lambda sha256, tag, api=None: github.Attestation(
                "unknown", "HTTP 403")
            try:
                box.ask()
                refused(box, "GitHub's API could not be asked (HTTP 403)", "try again later")
            finally:
                github.attestation = kept
            # the SHA-256 GitHub's API lists: there, and the manifest's
            gh.publish(NEW)
            gh.no_digests = True
            box.ask()
            refused(box, f"does not list the SHA-256 of {MANIFEST}")
            gh.no_digests = False
            gh.releases[f"v{NEW}"]["files"][NAME] = b"x" * len(every[NAME])
            box.ask(asset=box.stage(data=every[NAME]))
            refused(box, f"GitHub lists another SHA-256 for {NAME}")
            other = next(n for n in every if n.endswith(".whl"))
            gh.publish(NEW)
            gh.releases[f"v{NEW}"]["files"][other] = b"x" * len(every[other])
            box.ask()
            refused(box, f"GitHub lists another SHA-256 for {other}")
            # the manifest and SHA256SUMS: for this version, agreeing, the manifest listed
            files, manifest, sums = release(NEW)
            wrong = sums.replace(sha(files[NAME]).encode(), b"0" * 64)
            gh.publish(NEW, files=files, manifest=manifest, sums=wrong)
            box.ask()
            refused(box, "the manifest and SHA256SUMS don't agree", f"sums-differ {NAME}")
            unlisted = b"".join(ln for ln in sums.splitlines(True) if MANIFEST.encode() not in ln)
            gh.publish(NEW, files=files, manifest=manifest, sums=unlisted)
            box.ask()
            refused(box, "don't agree", f"sums-missing {MANIFEST}")
            _files, later, later_sums = release("3.2.2")
            gh.publish(NEW, files=files, manifest=later, sums=later_sums)
            box.ask()
            refused(box, f"GitHub v{NEW} holds 3.2.2, not {NEW}")
            gh.publish(NEW, files=files, manifest=b"{}", sums=sums)
            box.ask(asset=asset)
            refused(box, f"GitHub v{NEW}:")
            for gone in (SUMS, MANIFEST):
                gh.publish(NEW, files=files, manifest=manifest, sums=sums)
                del gh.releases[f"v{NEW}"]["files"][gone]
                box.ask(asset=asset)
                refused(box, f"GitHub's release v{NEW} has no update manifest or no {SUMS}")
            # a release that updates by itself only from a newer version than this
            files, manifest, sums = release(NEW, min_from="3.2.1")
            gh.publish(NEW, files=files, manifest=manifest, sums=sums)
            box.ask()
            refused(box, "updates by itself only from 3.2.1 or newer", "update by hand")
            # GitHub out of reach, and its rate limit
            gh.publish(NEW)
            gh.down = True
            box.ask()
            refused(box, f"GitHub's API could not be asked for v{NEW} (HTTP 503)",
                    "try again later")
            gh.down = False
            gh.rate_limited_until = time.time() + 600
            box.ask()
            refused(box, "could not be asked", "HTTP 403")
            gh.rate_limited_until = 0
            # and then it is: the same request goes through
            box.ask()
            assert box.apply() == 0 and box.outcome()["state"] == "installed", box.log
        finally:
            box.close()
    print("GitHub: the release, no pre-release, the manifest against SHA256SUMS and the "
          "API's SHA-256, the attestation of the manifest and of the file by release.yml at "
          "the tag, min_from; out of reach or unknown is a refusal  OK")


def mirror(box: Box, files: dict, name: str = "mirror") -> str:
    """A folder that holds a release's manifest and SHA256SUMS (root's: 0755)."""
    folder = os.path.join(box.tmp, name)
    shutil.rmtree(folder, ignore_errors=True)
    for n in (MANIFEST, SUMS):
        write(os.path.join(folder, n), files[n], 0o644)
    os.chmod(folder, 0o755)
    return folder


def test_folder_and_url():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            # a folder root lists, compared with GitHub's manifest: no API request needed
            folder = mirror(box, every)
            box.trust({"sources": [{"kind": "folder", "path": folder}]})
            box.ask()
            assert box.apply() == 0 and box.program() == every[NAME], box.log
            assert gh.api_requests() == [], "the comparison reads GitHub's manifest only"
            assert any("describes the files GitHub's does" in line for line in box.log), box.log
            # ... a web server likewise
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            url = f"{gh.url}/files/v{NEW}"
            box.trust({"sources": [{"kind": "url", "url": url}]})
            box.ask()
            assert box.apply() == 0 and box.program() == every[NAME], box.log
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            # another build under the same version: not GitHub's files
            files, manifest, sums = release_files(NEW, 1024)
            other = mirror(box, {MANIFEST: manifest, SUMS: sums}, "mirror-other")
            box.trust({"sources": [{"kind": "folder", "path": other}]})
            box.ask(asset=box.stage(data=files[NAME]))
            refused(box, f"the files at the folder {other} differ from GitHub's release {NEW}")
            # a release GitHub doesn't have, GitHub out of reach: nobody to compare with
            later = release("3.2.2")
            late = mirror(box, {MANIFEST: later[1], SUMS: later[2]}, "mirror-later")
            box.trust({"sources": [{"kind": "folder", "path": late}]})
            box.ask("3.2.2", asset=box.stage("3.2.2", data=later[0][NAME]))
            refused(box, "GitHub has no release 3.2.2 with an update manifest to compare")
            box.trust({"sources": [{"kind": "folder", "path": folder}]})
            gh.down = True
            box.ask()
            refused(box, "GitHub could not be reached to compare the folder", "HTTP 503")
            # the folder holds another release than the one asked for; its files don't agree
            box.trust({"sources": [{"kind": "folder", "path": late}]})
            box.ask()
            refused(box, f"the folder {late} holds 3.2.2, not {NEW}")
            write(os.path.join(late, SUMS), later[2].replace(b"a", b"b"), 0o644)
            box.ask("3.2.2", asset=box.stage("3.2.2", data=later[0][NAME]))
            refused(box, "the manifest and SHA256SUMS don't agree")
            gh.down = False

            # root switched the comparison off: the folder alone, nothing sent to GitHub
            del gh.requests[:]
            box.trust({"sources": [{"kind": "folder", "path": other}],
                       "require_github_match": False})
            box.ask(asset=box.stage(data=files[NAME]))
            assert box.apply() == 0 and box.program() == files[NAME], box.log
            assert gh.requests == [], "nothing is sent to GitHub"
            assert any("no comparison with GitHub" in line for line in box.log), box.log
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            # ... then it must not be writable by everyone, or the service account's
            os.chmod(other, 0o757)
            box.ask(asset=box.stage(data=files[NAME]))
            refused(box, "is the service account's or writable by everyone")
            os.chmod(other, 0o755)
            os.chmod(os.path.join(other, MANIFEST), 0o646)
            box.ask(asset=box.stage(data=files[NAME]))
            refused(box, "writable by everyone")
        finally:
            box.close()
    print("a folder / web server root lists: its manifest against SHA256SUMS and GitHub's "
          "manifest (GitHub out of reach: refused); without the comparison only a folder "
          "that is nobody else's  OK")


def test_folder_without_comparison():
    """Without the comparison with GitHub: an https:// server only, and never a folder of
    the service account's (told apart from root by the data folder's owner)."""
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            box.trust({"sources": [{"kind": "url", "url": f"{gh.url}/files/v{NEW}"}],
                       "require_github_match": False})
            box.ask()
            refused(box, "is not https://", "not trusted without the comparison with GitHub")
            assert gh.requests == [], "a plain http:// server is not even asked"
            folder = mirror(box, every)
            trust = linux.Trust(sources=[{"kind": "folder", "path": folder}],
                                require_github_match=False)
            me = os.getuid()
            mine = (me, os.stat(folder).st_gid)
            found = linux._from_folder(folder, NEW, KEY, trust, OLD, mine, me)
            assert found.asset.sha256 == sha(every[NAME])
            # the data folder's owner is another account than root: a folder it owns, or
            # one its group may write, is the service account's
            os.chmod(folder, 0o775)
            for service, root in ((mine, me + 1), ((me + 1, mine[1]), me + 2)):
                try:
                    linux._from_folder(folder, NEW, KEY, trust, OLD, service, root)
                except linux._No as e:
                    assert "is the service account's" in str(e), e
                else:
                    raise AssertionError("a folder of the service account's was trusted")
            os.chmod(folder, 0o755)
            assert linux._from_folder(folder, NEW, KEY, trust, OLD, (me + 1, mine[1]), me + 2)
            assert linux._from_folder(folder, NEW, KEY, trust, OLD, (me + 1, mine[1] + 1), me + 2)
        finally:
            box.close()
    print("without the comparison with GitHub: https:// only, and no folder of the service "
          "account's  OK")


def test_staged_file():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        genuine = every[NAME]
        folder = install.staged_dir(box.data, NEW)
        staged = os.path.join(folder, NAME)
        new = os.path.join(os.path.dirname(box.bin), ".ser2netweb.new")
        try:
            asset = box.stage()
            # another content of the same size, a byte more, a byte less
            for data, why in ((b"x" * len(genuine), "the staged file's SHA-256 is not"),
                              (genuine[:-1] + b"!", "the staged file's SHA-256 is not"),
                              (genuine + b"x", "bytes"), (genuine[:-1], "bytes")):
                box.ask(asset=asset)
                write(staged, data)
                out = refused(box, why)
                assert sha(data) not in out["detail"] and not any(
                    sha(data) in line for line in box.log), "what root read is not told"
                assert not os.path.lexists(new), "the copy is not left behind"
            # no staged file; a folder in its place
            box.ask(asset=asset)
            os.remove(staged)
            refused(box, f"the staged file staged/{NEW}/{NAME} can't be used", "No such file")
            box.ask(asset=asset)
            os.mkdir(staged)
            refused(box, "can't be used")
            os.rmdir(staged)
            # a link in its place, even to the genuine file; a link for a folder on the way
            outside = os.path.join(box.tmp, "genuine")
            write(outside, genuine)
            box.ask(asset=asset)
            os.symlink(outside, staged)
            refused(box, "can't be used")
            os.remove(staged)
            write(staged, genuine)
            real = os.path.join(box.tmp, "staged-elsewhere")
            for link in (folder, os.path.dirname(folder)):
                box.ask(asset=asset)
                os.rename(link, real)
                os.symlink(real, link)
                refused(box, "can't be used")
                os.remove(link)
                os.rename(real, link)
            # a FIFO in its place: refused at once, nobody waits for a writer
            box.ask(asset=asset)
            os.remove(staged)
            os.mkfifo(staged)
            started = time.monotonic()
            refused(box, "can't be used (not a regular file)")
            assert time.monotonic() - started < 5
            os.remove(staged)
            # a copy an interrupted run left is not in the way, and the genuine file goes in
            write(new, b"left behind", 0o755)
            write(staged, genuine)
            box.ask(asset=asset)
            assert box.apply() == 0 and box.program() == genuine, box.log
            assert not os.path.lexists(new)
        finally:
            box.close()
    print("the staged file: exactly the trusted size and SHA-256, on the bytes copied; never "
          "through a link, never a FIFO; nothing left behind when it is refused  OK")


def test_rollback():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        started: list[bytes] = []
        try:
            # the new version reports problems: back at once
            box.result = "not-ok"
            box.ask()
            t0 = time.monotonic()
            out = rolled_back(box, "the new version reports problems",
                              "mapping m2 does not run; bus b1 is down", health_timeout=60.0)
            assert time.monotonic() - t0 < 20, "no waiting for the timeout"
            assert box.calls == ["is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service",
                                 "reset-failed ser2netweb.service",
                                 "is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls
            assert out["detail"].count("\n") == 0
            assert any("going back to 3.2.0" in line for line in box.log) and any(
                "rolled back" in line for line in box.log), box.log
            # the answer is written once the version before is restarted: the new version,
            # stopped by that restart, can't take it for its own
            seen: list = []
            kept_run = box.system.run

            def watching(args, timeout):
                if args[0] == "restart" and args[1] == linux.SERVICE:
                    seen.append(install.read_outcome(box.data, box.request["id"]))
                return box.systemctl(args, timeout)
            box.ask()
            rolled_back(box, "reports problems", run=watching)
            assert seen == [None, None], seen
            assert kept_run is box.system.run
            # the helper unit, restarted for the update, is restarted for the way back
            # too, whatever state the new version left it in
            box.helper = "active"

            def helper_fails(b: Box) -> None:
                b.helper = "failed"
                b.write_result(install.new_result(b.request["id"], NEW, ["no"]))
            box.result = helper_fails
            box.ask()
            rolled_back(box, "reports problems: no")
            assert box.calls == ["is-active ser2netweb-helper.service",
                                 "restart ser2netweb-helper.service",
                                 "restart ser2netweb.service",
                                 "reset-failed ser2netweb.service",
                                 "reset-failed ser2netweb-helper.service",
                                 "restart ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls
            box.helper = "inactive"

            # it says nothing in time
            box.result = "none"
            box.ask()
            rolled_back(box, "did not report within 1 s", "no result.json")
            # ... a result that was there before the restart is not its word
            box.ask()
            box.write_result(install.new_result(box.request["id"], NEW, []))
            rolled_back(box, "did not report within", "no result.json")
            # ... nor one of another request, of another version, or behind a link
            box.result = lambda b: b.write_result(install.new_result("0" * 16, NEW, []))
            box.ask()
            rolled_back(box, "did not report within", "no result.json")
            box.result = lambda b: b.write_result(install.new_result(b.request["id"], OLD, []))
            box.ask()
            rolled_back(box, "did not report within", "a result of version '3.2.0'")

            def linked(b: Box) -> None:
                outside = os.path.join(b.tmp, "result-outside.json")
                install.write_json(outside, install.new_result(b.request["id"], NEW, []))
                os.symlink(outside, b.path(install.RESULT_FILE))
            box.result = linked
            box.ask()
            rolled_back(box, "did not report within", "no result.json")
            os.remove(box.path(install.RESULT_FILE))
            # ... nor one that is nested too deep to be read
            box.result = lambda b: write(b.path(install.RESULT_FILE),
                                         b"[" * 30000 + b"]" * 30000)
            box.ask()
            rolled_back(box, "did not report within", "no result.json")
            # ... and "ok" as anything but true is not ok
            box.result = lambda b: b.write_result({**install.new_result(b.request["id"], NEW, []),
                                                   "ok": "yes"})
            box.ask()
            rolled_back(box, "reports problems", "it does not say which")

            # ok, but the service does not run
            box.result, box.service = "ok", "failed"
            box.ask()
            rolled_back(box, "the result is ok, but ser2netweb.service is failed")
            box.service = "active"

            # the restart itself fails: back at once, and that restart is said too
            box.restart_rc = 1
            box.ask()
            out = rolled_back(box, "systemctl restart ser2netweb.service failed",
                              "See the journal.", "put back, did not start")
            box.restart_rc = 0

            # which program each restart started: the new one, then the one before
            def remember(b: Box) -> None:
                started.append(b.program())
            box.result = remember
            box.ask()
            rolled_back(box, "did not report")
            assert started == [every[NAME]], "the new program was in place when it was started"

            # asked to stop while it waits (systemd stops the unit, a shutdown): back
            # (the handler before: the default, or coverage's under tests/coverage_run.py)
            handler = signal.getsignal(signal.SIGTERM)
            box.result = lambda b: os.kill(os.getpid(), signal.SIGTERM)
            box.ask()
            t0 = time.monotonic()
            rolled_back(box, "the updater was stopped before the new version reported",
                        health_timeout=30.0)
            assert time.monotonic() - t0 < 10
            assert signal.getsignal(signal.SIGTERM) is handler, "the handler is put back"
        finally:
            box.close()
    print("rollback: problems reported, no report in time (a stale, foreign or linked "
          "result.json is none), the service not active, a failed restart, a stop: the "
          "program before is back and restarted  OK")


def test_killed_after_the_swap():
    """The updater is killed (SIGKILL: nothing of it runs on) once the new program is in
    place; its next run, which the path unit starts at once, finishes the update."""
    snap = {"mappings": ["m1", "m2"], "can_buses": ["b1"]}
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            # killed at the service's restart: the new program is in place, unproven
            request = box.ask()
            box.pending(snap)
            box.killed("restart ser2netweb.service")
            note = box.note()
            assert note is not None and (note["id"], note["from"], note["to"], note["phase"]) \
                == (request["id"], OLD, NEW, "restart"), note
            assert (note["sha256"], note["size"]) == (sha(every[NAME]), len(every[NAME]))
            assert note["snapshot"] == snap and note["helper"] is False, note
            assert stat.S_IMODE(os.stat(box.note_file).st_mode) == 0o600
            assert box.program() == every[NAME] and box.outcome() is None
            assert box.names() == [".ser2netweb.update", "ser2netweb", "ser2netweb.previous"]
            # the next run (no request: the path unit started it for the note): the
            # service restarted, the new version's report, kept
            assert box.apply() == 0, box.log
            assert box.calls == ["is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service",
                                 "is-active ser2netweb.service"], box.calls
            out = box.outcome()
            assert (out["state"], out["id"], out["from"], out["to"]) == (
                "installed", request["id"], OLD, NEW), out
            assert box.program() == every[NAME] and read(box.bin + ".previous") == OLD_PROGRAM
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            said = "\n".join(box.log)
            assert f"update {NEW} ({request['id']}): this update did not end" in said, said
            assert "'restart'" in said and "installed:" in said, said
            # ... and once more, nothing is left to do
            assert box.apply() == 0 and box.calls == [] and box.log == []

            # killed while it waited, the new version's word there already: kept, no restart
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            os.remove(box.path(install.OUTCOME_FILE))
            request = box.ask()
            box.pending(snap)
            box.killed("is-active ser2netweb.service")
            assert box.note()["phase"] == "restart"
            assert install.read_result(box.data, request["id"])["ok"] is True
            assert box.apply() == 0, box.log
            assert box.calls == ["is-active ser2netweb.service"], box.calls
            assert box.outcome()["state"] == "installed" and box.note() is None

            # killed while it waited, the new version reports problems: put back
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            box.result = "not-ok"
            request = box.ask()
            box.pending(snap)
            box.killed("restart ser2netweb.service", "after")   # (it restarts, then dies)
            assert install.read_result(box.data, request["id"])["ok"] is False
            out = rolled_back(box, "the new version reports problems", "mapping m2")
            assert out["from"] == OLD and box.note() is None
            assert box.calls == ["reset-failed ser2netweb.service",
                                 "is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls

            # the new version took pending.json away (it had checked itself and waited for
            # an answer in vain): written again from the note, for its check of itself
            box.result = "ok"
            request = box.ask()
            box.pending(snap)
            box.killed("restart ser2netweb.service", "after")
            for name in (install.PENDING_FILE, install.RESULT_FILE):
                os.remove(box.path(name))
            seen: list = []

            def checks_again(b: Box) -> None:
                seen.append(install.read_pending(b.data))
                b.write_result(install.new_result(seen[-1]["id"], NEW, []))
            box.result = checks_again
            assert box.apply() == 0, box.log
            pending = seen[0]
            assert (pending["id"], pending["from"], pending["to"], pending["installer"]) == (
                request["id"], OLD, NEW, "linux-systemd"), pending
            assert pending["snapshot"] == snap, "what ran before, from the note"
            assert os.stat(box.path(install.PENDING_FILE)).st_uid == os.stat(box.data).st_uid
            assert box.outcome()["state"] == "installed" and box.note() is None
            assert any("written again" in line for line in box.log), box.log
            box.result = "ok"

            # the helper unit was restarted for the update: so it is for the next run
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            box.helper = "active"
            box.ask()
            box.pending()
            box.killed("restart ser2netweb.service")
            assert box.note()["helper"] is True
            box.helper = "failed"   # (whatever the new version made of it)
            assert box.apply() == 0, box.log
            assert box.calls[:2] == ["restart ser2netweb-helper.service",
                                     "restart ser2netweb.service"], box.calls
            box.helper = "inactive"

            # killed after the swap, before the restart began: a result.json there is none
            # of the new version's (it never ran): taken away, restarted, and its own word
            # awaited (here it never comes)
            for phase_at in ("is-active ser2netweb-helper.service",   # (phase "swap")
                             "restart ser2netweb.service"):           # (phase "restart")
                write(box.bin, OLD_PROGRAM, 0o755)
                install.remove(box.bin + ".previous")
                request = box.ask()
                box.pending()
                box.killed(phase_at)
                assert box.program() == every[NAME]
                made_up = install.new_result(request["id"], NEW, [])
                if phase_at.startswith("restart"):
                    # (once the restart began, a result that says ok would be the new
                    # version's word: here one of another version, which says nothing)
                    made_up["version"] = OLD
                box.write_result(made_up)
                box.result = "none"
                rolled_back(box, "did not report within", "no result.json")
                assert "restart ser2netweb.service" in box.calls and box.note() is None
            box.result = "ok"
        finally:
            box.close()
    print("killed after the swap: the next run finishes the update by the new version's "
          "word (there already, or after a restart; pending.json written again from the "
          "note): kept, or the program before put back  OK")


def test_killed_elsewhere():
    """Killed before the swap was done, or on the way back: the names as they were, the
    version before runs; a note that can't be used goes; another update asked for since."""
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        folder = os.path.dirname(box.bin)

        def noted(phase: str, **changes) -> dict:
            doc = {"format": 1, "id": "ab" * 8, "from": OLD, "to": NEW,
                   "sha256": sha(every[NAME]), "size": len(every[NAME]), "phase": phase,
                   "helper": False, "snapshot": {"mappings": [], "can_buses": []},
                   "at": time.time(), **changes}
            write(box.note_file, json.dumps(doc).encode())
            return doc
        try:
            # on the way back: the program before is in place again, its restart did not
            # come: restarted now
            box.result = "not-ok"
            box.ask()
            box.killed("reset-failed ser2netweb.service")
            assert box.note()["phase"] == "back" and box.program() == OLD_PROGRAM
            box.result = "ok"
            rolled_back(box, "the updater was stopped while it went back to 3.2.0")
            assert box.calls == ["reset-failed ser2netweb.service",
                                 "is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls
            os.remove(box.path(install.OUTCOME_FILE))
            # decided to go back, killed before the program before was in place: put back
            box.ask()
            os.remove(box.path(install.REQUEST_FILE))
            write(os.path.join(folder, ".ser2netweb.new"), every[NAME], 0o755)
            os.rename(box.bin, box.bin + ".previous")
            os.rename(os.path.join(folder, ".ser2netweb.new"), box.bin)
            noted("back", id=box.request["id"])
            rolled_back(box, "stopped while it went back")
            os.remove(box.path(install.OUTCOME_FILE))

            # before the swap was done (as the swap leaves it at each of its steps): the
            # names as they were, nothing restarted, the update failed
            two_ago = b"the program two updates ago"
            for step in ("aside", "linked", "copied"):
                write(box.bin + ".previous", two_ago, 0o755)
                os.rename(box.bin + ".previous", os.path.join(folder, ".ser2netweb.previous.old"))
                if step == "linked":
                    os.link(box.bin, box.bin + ".previous")
                elif step == "copied":
                    write(box.bin + ".previous", OLD_PROGRAM, 0o755)
                write(os.path.join(folder, ".ser2netweb.new"), every[NAME], 0o755)
                noted("swap")
                assert box.apply() == 1, box.log
                out = box.outcome()
                assert (out["state"], out["id"], out["from"]) == ("failed", "ab" * 8, OLD), out
                assert "before it put the new program in place: nothing changed" in \
                    out["detail"], out
                assert box.calls == [], box.calls
                assert box.program() == OLD_PROGRAM and read(box.bin + ".previous") == two_ago
                assert box.names() == ["ser2netweb", "ser2netweb.previous"], (step, box.names())
                os.remove(box.bin + ".previous")
            # ... and the program in place restarted when the new version may have run
            noted("restart")
            assert box.apply() == 1 and box.outcome()["state"] == "rolled-back"
            assert box.calls == ["reset-failed ser2netweb.service",
                                 "is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls
            assert box.names() == ["ser2netweb"], box.names()

            # a note that can't be used: removed, and nothing else done
            for raw, mode in ((b"not JSON", 0o600), (json.dumps({"format": 1, "id": "x"}).encode(),
                                                     0o600)):
                write(box.note_file, raw, mode)
                assert box.apply() == 0 and box.calls == [] and not os.path.lexists(box.note_file)
                assert any("is not an update's note: removed" in line for line in box.log)
            os.symlink(box.path("elsewhere"), box.note_file)
            assert box.apply() == 0 and not os.path.lexists(box.note_file)
            assert not os.path.lexists(box.path("elsewhere"))

            # another update was asked for since (an older updater's units start the
            # updater only for a request), by the version before, which still runs (it
            # took the update for failed after ten minutes, and the same release is asked
            # for again): the new program was never checked, the one before is put back and
            # restarted, and the request is taken up by the run after
            os.remove(box.path(install.OUTCOME_FILE))
            write(box.bin + ".previous", b"the program two updates ago", 0o755)
            request = box.ask()
            box.killed("restart ser2netweb.service")
            for name in (install.PENDING_FILE, install.RESULT_FILE):
                install.remove(box.path(name))
            again = box.ask()
            box.pending()
            assert box.apply() == 1, box.log
            assert box.calls == ["reset-failed ser2netweb.service",
                                 "is-active ser2netweb-helper.service",
                                 "restart ser2netweb.service"], box.calls
            out = box.outcome()
            assert (out["id"], out["state"]) == (request["id"], "rolled-back"), out
            assert "was never checked" in out["detail"] and again["id"] in out["detail"]
            assert box.program() == OLD_PROGRAM and box.note() is None
            assert read(box.bin + ".previous") == b"the program two updates ago"
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            assert os.path.lexists(box.path(install.REQUEST_FILE)), "for the next run"
            assert box.apply() == 0, box.log   # (the next run: the binary before, checked)
            out = box.outcome()
            assert (out["id"], out["state"]) == (again["id"], "installed"), out
            assert any("restart ser2netweb.service" == c for c in box.calls), box.calls
            assert read(box.bin + ".previous") == OLD_PROGRAM
            # ... by the new version itself (it ran: it asks for the next one): kept as it is
            os.remove(box.path(install.OUTCOME_FILE))
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            request = box.ask()
            box.killed("restart ser2netweb.service")
            for name in (install.PENDING_FILE, install.RESULT_FILE):
                install.remove(box.path(name))
            gh.publish("3.2.2")
            later = box.ask("3.2.2")
            box.pending(request={**later, "from": NEW})
            assert box.apply() == 0, box.log
            assert box.calls == [] and box.outcome() is None, (box.calls, box.outcome())
            assert box.program() == every[NAME] and box.note() is None
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            assert os.path.lexists(box.path(install.REQUEST_FILE)), "for the next run"
            assert any("asked for another update" in line and later["id"] in line
                       for line in box.log), box.log
            assert box.apply(version=NEW) == 0, box.log   # (the next run: the new binary)
            assert box.outcome()["id"] == later["id"] and box.outcome()["state"] == "installed"
            assert request["id"] != later["id"]

            # sudo ser2netweb --update while a note is there: the update before is finished
            # first, and the command is to be run again
            os.remove(box.path(install.OUTCOME_FILE))
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            request = box.ask()
            box.pending()
            box.killed("restart ser2netweb.service")
            staged = os.path.join(box.tmp, "staged-by-root")
            write(staged, every[NAME])
            box.calls.clear()
            box.log.clear()
            box.result = "not-ok"
            mine = box.pending(request={"id": "cd" * 8, "from": OLD, "version": NEW})
            code = linux.install_release(box.data, NEW, staged, request_id=mine["id"],
                                         system=box.system, say=box.log.append)
            # the answer stays the one of the update before (the version that runs waits
            # for it, in the pending.json written again for it), not one for the command
            out = box.outcome()
            assert code == 1 and (out["id"], out["state"]) == (request["id"], "rolled-back"), out
            assert "reports problems" in out["detail"], out
            assert install.read_pending(box.data)["id"] == request["id"]
            assert any("finished first" in line and "run this again" in line
                       for line in box.log), box.log
            assert box.program() == OLD_PROGRAM and box.note() is None
            box.result = "ok"
        finally:
            box.close()
    print("killed before the swap was done or on the way back: the names as they were, the "
          "program in place restarted when the new version may have run; a note that "
          "can't be used goes; another update asked for since: put back and restarted "
          "(kept only when the new version asked), its request for the next run; sudo "
          "ser2netweb --update finishes it first, the answer stays that update's  OK")


def _child(args: dict) -> None:
    """The updater in a process of its own, which kills itself (SIGKILL) at the systemctl
    call args["kill"] (test_sigkill)."""
    def run(cmd: list[str], timeout: float) -> tuple[int, str]:
        if " ".join(cmd) == args["kill"]:
            os.kill(os.getpid(), signal.SIGKILL)
        if cmd[0] == "is-active":
            return 3, "inactive\n"
        return 0, ""
    system = linux.System(binary=args["binary"], data_dir=args["data"], unit_dir=args["units"],
                          trust_file=args["trust"], cgroup_file=args["cgroup"], run=run,
                          root=os.getuid(), version=OLD, asset_key=KEY, health_timeout=5,
                          poll=0.02, lock_wait=0.0, cool_down=0.0,
                          executable=args["binary"])
    raise SystemExit(linux.apply_update(args["data"], system=system))


def test_sigkill():
    """A real SIGKILL at the service's restart, in a process of its own: the note stays,
    the lock goes with the process, and the next run finishes the update."""
    import subprocess

    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            request = box.ask()
            box.pending({"mappings": ["m1"], "can_buses": []})
            args = {"binary": box.bin, "data": box.data, "units": box.units,
                    "trust": box.trust_file, "cgroup": os.path.join(box.tmp, "cgroup"),
                    "kill": "restart ser2netweb.service"}
            p = subprocess.run([sys.executable, os.path.abspath(__file__), "--child",
                                json.dumps(args)], capture_output=True, text=True, timeout=120)
            assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr)
            assert "is 3.2.1 now" in p.stdout, p.stdout
            assert box.program() == every[NAME] and box.note()["phase"] == "restart"
            assert box.outcome() is None
            assert box.apply() == 0, box.log   # (the lock went with the process)
            out = box.outcome()
            assert (out["state"], out["id"], out["from"]) == ("installed", request["id"], OLD)
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
        finally:
            box.close()
    print("a real SIGKILL after the swap: the note stays, the lock does not; the next run "
          "finishes the update  OK")


def test_previous_is_kept():
    """ser2netweb.previous is the program before the last update that held."""
    with FakeGitHub() as gh:
        v1 = gh.publish("3.2.1", latest=False)[NAME]
        gh.publish("3.2.2", latest=False)
        v3 = gh.publish("3.2.3")[NAME]
        box = Box(gh)
        previous = box.bin + ".previous"
        try:
            box.ask("3.2.1")
            assert box.apply() == 0 and read(previous) == OLD_PROGRAM
            # an update that is rolled back leaves both as they were
            box.result = "none"
            box.ask("3.2.2")
            assert box.apply(version="3.2.1") == 1, box.log
            assert box.outcome()["state"] == "rolled-back"
            assert box.program() == v1 and read(previous) == OLD_PROGRAM
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            # one that holds moves on
            box.result = "ok"
            box.ask("3.2.3")
            assert box.apply(version="3.2.1") == 0, box.log
            assert box.program() == v3 and read(previous) == v1
            assert box.names() == ["ser2netweb", "ser2netweb.previous"], box.names()
            assert os.stat(previous).st_nlink == 1, "its own file, not the program's"
            # the program must be a file of its own (a link there: update it by hand)
            os.rename(box.bin, box.bin + ".real")
            os.symlink(box.bin + ".real", box.bin)
            gh.publish("3.2.4")
            box.ask("3.2.4")
            assert box.apply(version="3.2.3") == 1 and box.outcome()["state"] == "failed"
            assert "is not a regular file" in box.outcome()["detail"], box.outcome()
            assert os.path.islink(box.bin) and read(previous) == v1, "nothing changed"
        finally:
            box.close()
    print("ser2netweb.previous: the program before the last update that held; a rolled-back "
          "update leaves it  OK")


def test_one_at_a_time():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            folder = os.path.dirname(box.bin)
            held = os.open(os.path.join(folder, ".ser2netweb.lock"),
                           os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(held, fcntl.LOCK_EX)
            # another update holds the lock: nothing at all happens, the request stays, and
            # the exit code says "busy" (the unit's command never hands that over to the
            # binary before)
            request = box.ask()
            assert box.apply() == linux.BUSY_EXIT == 75 and box.unchanged(), box.log
            assert install.read_json(box.path(install.REQUEST_FILE)) == request
            assert box.outcome() is None and gh.requests == []
            assert box.log == ["update: another update is in progress: nothing done, the "
                               "request stays"], box.log
            # ... also while that update's note is there (sudo ser2netweb --update at work)
            note = {"format": 1, "id": "ef" * 8, "from": OLD, "to": "3.2.9",
                    "sha256": "0" * 64, "size": 1, "phase": "restart", "helper": False,
                    "snapshot": {}, "at": time.time()}
            write(box.note_file, json.dumps(note).encode())
            assert box.apply() == linux.BUSY_EXIT and box.calls == [], box.log
            assert box.note()["id"] == "ef" * 8, "the other update's note stays as it is"
            assert install.read_json(box.path(install.REQUEST_FILE)) == request
            os.remove(box.note_file)
            # ... the command line's entry likewise
            staged = os.path.join(box.tmp, "root-staged")
            write(staged, every[NAME])
            said: list[str] = []
            assert linux.install_release(box.data, NEW, staged, system=box.system,
                                         say=said.append) == 1
            assert box.unchanged() and "another update is in progress" in said[-1], said
            # it waits for the other one (lock_wait), and goes on once that is done
            threading.Timer(0.3, lambda: fcntl.flock(held, fcntl.LOCK_UN)).start()
            t0 = time.monotonic()
            assert box.apply(lock_wait=10.0) == 0, box.log
            assert 0.2 < time.monotonic() - t0 < 8 and box.program() == every[NAME]
            os.close(held)
            # the binary before (the unit's fallback) takes no request: it only finishes an
            # update the installed binary could not
            previous = dict(executable=box.bin + ".previous")
            os.remove(box.path(install.OUTCOME_FILE))
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            write(box.bin + ".previous", b"the binary before", 0o755)
            request = box.ask()
            assert box.apply(**previous) == 0 and box.calls == [], box.log
            assert install.read_json(box.path(install.REQUEST_FILE)) == request
            assert box.program() == OLD_PROGRAM and box.outcome() is None
            assert "takes no request" in box.log[0], box.log
            assert box.apply() == 0 and box.program() == every[NAME], box.log
            os.remove(box.path(install.OUTCOME_FILE))
            write(box.bin, OLD_PROGRAM, 0o755)
            box.ask()
            box.pending()
            box.killed("restart ser2netweb.service")   # (its note: the binary before ends it)
            box.result = "none"
            assert box.apply(**previous) == 1, box.log
            assert box.outcome()["state"] == "rolled-back" and box.note() is None
            assert box.program() == OLD_PROGRAM
            box.result = "ok"
            os.remove(box.path(install.OUTCOME_FILE))
            install.remove(box.path(install.PENDING_FILE))
            # a lock in the data folder is nobody's business here: the service account
            # could hold or remove it
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            theirs = os.open(box.path(install.LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(theirs, fcntl.LOCK_EX)
            box.ask()
            assert box.apply() == 0, box.log
            os.close(theirs)
            # a folder that can't have a lock (read-only): the request is answered
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            os.remove(os.path.join(folder, ".ser2netweb.lock"))
            if os.getuid() != 0:
                os.chmod(folder, 0o555)
                try:
                    box.ask()
                    code = box.apply()
                    out = box.outcome()
                finally:
                    os.chmod(folder, 0o755)
                assert code == 1 and out["state"] == "failed" and "can't be written" in \
                    out["detail"], out
                assert box.unchanged() and not os.path.lexists(box.path(install.REQUEST_FILE))
        finally:
            box.close()
    print("one update at a time: a second run does nothing and leaves the request (exit "
          "code 75, also beside the other update's note), or waits for the first; the lock "
          "is root's own, not the data folder's; the binary before takes no request, it only "
          "finishes an update  OK")


def test_outcome_file():
    with FakeGitHub() as gh:
        gh.publish(OLD, latest=False)
        gh.publish(NEW)
        box = Box(gh)
        try:
            # a link where outcome.json goes: replaced itself, never written through
            outside = os.path.join(box.tmp, "outcome-outside.json")
            write(outside, b'{"untouched": true}')
            os.symlink(outside, box.path(install.OUTCOME_FILE))
            chowned = []
            real = os.fchown

            def fchown(fd, uid, gid):
                chowned.append((uid, gid, stat.S_ISREG(os.fstat(fd).st_mode)))
                return real(fd, uid, gid)
            os.fchown = fchown
            try:
                box.ask(OLD)
                assert box.apply() == 1
            finally:
                os.fchown = real
            path = box.path(install.OUTCOME_FILE)
            assert not os.path.islink(path) and box.outcome()["state"] == "failed"
            assert read(outside) == b'{"untouched": true}', "written through a link"
            # it becomes the data folder's owner's, 0600
            st, data = os.stat(path), os.stat(box.data)
            assert (st.st_uid, st.st_gid) == (data.st_uid, data.st_gid)
            assert chowned == [(data.st_uid, data.st_gid, True)], chowned
            assert stat.S_IMODE(st.st_mode) == 0o600
            assert sorted(os.listdir(box.updates)) == ["outcome.json", "staged"]
            # a folder in its place does not keep the answer away
            os.remove(path)
            os.makedirs(os.path.join(path, "sub"))
            box.ask(OLD)
            assert box.apply() == 1 and box.outcome()["state"] == "failed", box.log
            # what a request or a result says reaches it as one printable line
            box.result = lambda b: b.write_result({**install.new_result(
                b.request["id"], NEW, ["line one\nline two\x1b[31m", "x" * 5000])})
            box.ask(requested_by="eve\nupdate 9.9.9 (0000000000000000): installed")
            assert box.apply() == 1
            detail = box.outcome()["detail"]
            assert "line one line two [31m" in detail and len(detail) <= 1000, detail
            assert all("\n" not in line and "\x1b" not in line for line in box.log), box.log
            assert all(line.startswith(f"update {NEW} (") for line in box.log), box.log
        finally:
            box.close()
    print("outcome.json: a new file renamed into place, never through a link, the data "
          "folder's owner's; text from outside is one printable line  OK")


def test_updates_folder_is_a_link():
    with FakeGitHub() as gh:
        gh.publish(NEW)
        box = Box(gh)
        try:
            request = box.ask()
            real = os.path.join(box.tmp, "updates-elsewhere")
            os.rename(box.updates, real)
            os.symlink(real, box.updates)
            assert box.apply() == 1 and box.unchanged(), box.log
            assert "a link is never followed" in box.log[0], box.log
            assert install.read_json(os.path.join(real, install.REQUEST_FILE)) == request
            assert sorted(os.listdir(real)) == ["request.json", "staged"], "nothing written there"
            assert gh.requests == []
            # ... with an update a run before did not end: finished all the same, without
            # the folder (nothing read or written there; the new version can't report: put
            # back), and its note goes, so that no run meets it again
            install.write_json(os.path.join(real, install.PENDING_FILE),
                               install.new_pending(request, linux.LINUX_SYSTEMD, {}))
            folder = os.path.dirname(box.bin)
            write(os.path.join(folder, ".ser2netweb.new"), b"the new release", 0o755)
            os.rename(box.bin, box.bin + ".previous")
            os.rename(os.path.join(folder, ".ser2netweb.new"), box.bin)
            write(box.note_file, json.dumps({
                "format": 1, "id": request["id"], "from": OLD, "to": NEW,
                "sha256": sha(b"the new release"), "size": len(b"the new release"),
                "phase": "restart", "helper": False, "snapshot": {}, "at": 1}).encode())
            box.result = "none"   # (the stand-in for the new version would write there)
            assert box.apply() == 1, box.log
            assert any("is finished without it" in line for line in box.log), box.log
            assert any("no updates folder" in line for line in box.log), box.log
            assert box.program() == OLD_PROGRAM and box.note() is None, box.log
            assert sorted(os.listdir(real)) == ["pending.json", "request.json", "staged"], (
                os.listdir(real), box.log)
            assert box.apply() == 1 and box.calls == [], "the next run: nothing to finish"
            # a note whose update can't be put back as it was (a link in the way, as long as
            # the program, which can't be read through): it goes all the same, said
            os.symlink("x" * len(OLD_PROGRAM), box.bin + ".previous")
            write(box.note_file, json.dumps({
                "format": 1, "id": request["id"], "from": OLD, "to": NEW,
                "sha256": "0" * 64, "size": 5, "phase": "swap", "helper": False,
                "snapshot": {}, "at": 1}).encode())
            assert box.apply() == 1 and box.note() is None, box.log
            assert any("could not be put back as they were" in line for line in box.log)
            os.remove(box.bin + ".previous")
            box.result = "ok"
            # the data folder itself is root's to name: a link there is root's
            os.remove(box.updates)
            os.rename(real, box.updates)
            install.remove(box.path(install.PENDING_FILE))
            alias = os.path.join(box.tmp, "data-alias")
            os.symlink(box.data, alias)
            assert linux.apply_update(alias, system=box.system, say=box.log.append) == 0, box.log
        finally:
            box.close()
    print("an updates folder that is a link: nothing read, nothing written; an update a run "
          "before did not end is finished all the same, and its note goes  OK")


SYSTEMCTL = """#!/bin/sh
here=$(dirname "$0")
echo "$*" >> "$here/calls"
env | sort > "$here/env"
case "$1 $2" in
    "is-active ser2netweb.service") echo active ;;
    "is-active "*) echo inactive; exit 3 ;;
    "restart ser2netweb.service") cp "$here/result.ready" "{updates}/result.json" ;;
esac
"""


def test_systemctl_program():
    """The real call: a program found by its path, with an environment of its own."""
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        tools = os.path.join(box.tmp, "tools")
        program = os.path.join(tools, "systemctl")
        write(program, SYSTEMCTL.replace("{updates}", box.updates).encode(), 0o755)
        kept = {k: os.environ.get(k) for k in ("LD_LIBRARY_PATH", "SYSTEMD_OFFLINE", "LANG")}
        os.environ.update(LD_LIBRARY_PATH="/nowhere/_MEI123", SYSTEMD_OFFLINE="1",
                          LANG="tr_TR.UTF-8")
        try:
            request = box.ask()
            install.write_json(os.path.join(tools, "result.ready"),
                               install.new_result(request["id"], NEW, []))
            assert box.apply(run=None, systemctl=program) == 0, box.log
            assert box.program() == every[NAME]
            assert read(os.path.join(tools, "calls")).decode().splitlines() == [
                "is-active ser2netweb-helper.service", "restart ser2netweb.service",
                "is-active ser2netweb.service"]
            env = dict(line.split("=", 1) for line in
                       read(os.path.join(tools, "env")).decode().splitlines() if "=" in line)
            env.pop("PWD", None)   # (the shell's own)
            env.pop("SHLVL", None)
            env.pop("_", None)
            assert env == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C",
                           "SYSTEMD_OFFLINE": "0", "SYSTEMD_IGNORE_CHROOT": "1"}, env
            # no such program: the update is taken back (and says so), not left half done
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            box.ask()
            out = rolled_back(box, "systemctl restart ser2netweb.service failed", run=None,
                              systemctl=os.path.join(tools, "none"))
            assert "No such file" in out["detail"], out
        finally:
            for k, v in kept.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            box.close()
    print("systemctl: the program by its path, with PATH, LC_ALL and systemd's switches "
          "only (nothing of the updater's environment)  OK")


def test_install_release():
    """`sudo ser2netweb --update`: steps 2 to 6 from a file root staged itself."""
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        staged = os.path.join(box.tmp, "root-only", NAME)
        write(staged, every[NAME])
        rid = "0123456789abcdef"
        said: list[str] = []

        def run(version=NEW, path=staged, **kw):
            del said[:]
            box.calls.clear()
            return linux.install_release(box.data, version, path, system=box.system,
                                         say=said.append, **kw)
        try:
            box.request = {"id": rid, "version": NEW}
            assert run(request_id=rid) == 0, said
            assert box.program() == every[NAME] and read(box.bin + ".previous") == OLD_PROGRAM
            out = box.outcome()
            assert (out["state"], out["id"], out["from"], out["to"]) == ("installed", rid, OLD, NEW)
            assert all(line.startswith(f"update {NEW} ({rid}): ") for line in said), said
            assert "restart ser2netweb.service" in box.calls
            write(box.bin, OLD_PROGRAM, 0o755)
            os.remove(box.bin + ".previous")
            # without the id of pending.json the new version's result is none of this update's
            box.request = {"id": "f" * 16, "version": NEW}
            assert run() == 1 and box.outcome()["state"] == "rolled-back", said
            assert box.outcome()["id"] not in ("", "f" * 16) and box.program() == OLD_PROGRAM
            # the same rules: newer only, a release version, the trusted sources, the bytes
            for version, why in ((OLD, "is not newer"), ("3.1.0", "is not newer")):
                assert run(version) == 1 and why in box.outcome()["detail"], box.outcome()
            for version in ("3.3", "v3.2.1", "3.2.1-rc.1", "", None):
                assert run(version) == 1 and "is not a release version" in said[-1], said
            assert run("3.2.2") == 1 and "GitHub has no release v3.2.2" in box.outcome()["detail"]
            write(staged, b"x" * len(every[NAME]))
            assert run() == 1 and "the staged file's SHA-256 is" in box.outcome()["detail"]
            link = os.path.join(box.tmp, "root-only", "link")
            write(staged, every[NAME])
            os.symlink(staged, link)
            assert run(path=link) == 1 and "can't be used" in box.outcome()["detail"]
            assert run(path=staged + ".none") == 1 and "No such file" in box.outcome()["detail"]
            assert box.unchanged()
            # only root, and only with an updates folder to answer in
            assert linux.install_release(box.data, NEW, staged, say=said.append,
                                         system=dataclasses.replace(box.system,
                                                                    root=os.getuid() + 1)) == 1
            assert "only root installs" in said[-1], said
            shutil.rmtree(box.updates)
            assert run() == 1 and "can't be used" in said[-1] and box.unchanged(), said
        finally:
            box.close()
    print("install_release (sudo ser2netweb --update): the same checks and steps from a file "
          "root staged; the request id is pending.json's  OK")


@contextlib.contextmanager
def one_file_build(exe: str):
    """This process as PyInstaller's one-file build of `exe`: its reader of the modules in
    it, and what its launcher left in the environment. Yields the reader."""
    reader = types.SimpleNamespace(_filename=exe, extract=lambda _name: None)
    module = types.ModuleType("pyimod02_importers")
    module.pyz_archive = reader    # type: ignore[attr-defined]
    kept = os.environ.get("_PYI_ARCHIVE_FILE")
    sys.modules["pyimod02_importers"] = module
    os.environ["_PYI_ARCHIVE_FILE"] = exe
    try:
        yield reader
    finally:
        linux._replaced.clear()
        del sys.modules["pyimod02_importers"]
        os.environ.pop("_PYI_ARCHIVE_FILE", None)
        if kept is not None:
            os.environ["_PYI_ARCHIVE_FILE"] = kept


def test_running_modules():
    """The binary run by hand goes on after it was replaced: it reads the modules it loads
    later from the file it was started from, under its new name, and what it starts by its
    own path is no part of it."""
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            exe = os.path.join(box.tmp, "opt", "ser2netweb")
            write(exe, OLD_PROGRAM, 0o755)
            inst = linux.installer(dataclasses.replace(box.system, executable=exe, frozen=True))
            request = box.ask()
            ok, why = inst.available()     # (no such reader: another kind of build)
            assert not ok and "can't replace its program file while it runs" in why, why
            with one_file_build(exe) as reader:
                staged = os.path.join(install.staged_dir(box.data, NEW), NAME)
                write(staged, b"x" * len(every[NAME]))
                try:
                    inst.begin(box.data, request)
                except install.InstallError:
                    pass
                assert reader._filename == exe == os.environ["_PYI_ARCHIVE_FILE"], "as it was"
                write(staged, every[NAME])
                assert inst.begin(box.data, request) is None
                assert reader._filename == exe + ".previous", reader._filename
                assert read(reader._filename) == OLD_PROGRAM and read(exe) == every[NAME]
                assert os.environ["_PYI_ARCHIVE_FILE"] == exe + ".previous"
                # another one would take that file away: after the restart
                ok, why = inst.available()
                assert not ok and f"ser2netweb {NEW} is in place already" in why, why
            with one_file_build(exe) as reader:   # (a launcher's variable of another file)
                os.environ["_PYI_ARCHIVE_FILE"] = staged
                inst.begin(box.data, request)
                assert os.environ["_PYI_ARCHIVE_FILE"] == staged
        finally:
            box.close()
    print("the binary run by hand reads its modules from the replaced file under its new "
          "name; one replacement until the restart  OK")


def test_installer():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        kept_id = os.environ.pop("INVOCATION_ID", None)
        try:
            cgroup = box.system.cgroup_file
            unit = dataclasses.replace(box.system, executable=box.bin, frozen=True)
            write(cgroup, b"0::/system.slice/ser2netweb.service\n")
            # the service ser2netweb-install.sh set up: root's updater, which restarts
            inst = linux.installer(unit)
            assert (inst.kind, inst.restarts) == (install.LINUX_SYSTEMD, True), inst
            ok, why = inst.available()
            assert not ok and "ser2netweb-update.path, ser2netweb-update.service" in why \
                and "sudo sh ser2netweb-install.sh" in why and "--no-self-update" in why, why
            for name in (linux.UPDATE_PATH_UNIT, linux.UPDATE_SERVICE_UNIT):
                write(os.path.join(box.units, name), b"[Unit]\n", 0o644)
            ok, why = inst.available()
            assert not ok and "switched off" in why and \
                "sudo systemctl enable --now ser2netweb-update.path" in why, why
            wants = os.path.join(box.units, "paths.target.wants")
            os.makedirs(wants)
            os.symlink(os.path.join(box.units, linux.UPDATE_PATH_UNIT),
                       os.path.join(wants, linux.UPDATE_PATH_UNIT))
            assert inst.available() == (True, "")
            box.trust(b"{broken")
            ok, why = inst.available()
            assert not ok and "can't be used (not JSON" in why, why
            box.trust({"sources": []})
            ok, why = inst.available()
            assert not ok and "lists no source the updater can use" in why, why
            box.trust(None)
            assert inst.available() == (True, "")
            # a masked unit (a link to /dev/null) is not an installed one
            os.remove(os.path.join(box.units, linux.UPDATE_SERVICE_UNIT))
            os.symlink("/dev/null", os.path.join(box.units, linux.UPDATE_SERVICE_UNIT))
            assert inst.available()[0] is False
            # begin: the path unit has the request already; only the watched data folder
            request = box.ask()
            assert inst.begin(box.data, request) is None
            assert install.read_json(box.path(install.REQUEST_FILE)) == request
            assert box.program() == OLD_PROGRAM, "ser2netweb itself replaces nothing"
            try:
                inst.begin(os.path.join(box.tmp, "other-data"), request)
            except install.InstallError as e:
                assert "the updater watches" in str(e) and "ser2netweb-install.sh" in str(e), e
            else:
                raise AssertionError("another data folder was accepted")

            # which process is the unit's: its control group; systemd's variable where that
            # can't be read; never another program, never a source tree
            for text, env, kind in (
                    (b"0::/system.slice/ser2netweb.service\n", None, install.LINUX_SYSTEMD),
                    (b"12:pids:/system.slice/ser2netweb.service\n1:name=systemd:/system.slice/"
                     b"ser2netweb.service\n", None, install.LINUX_SYSTEMD),
                    (b"0::/user.slice/user-1000.slice/session-3.scope\n", "x", install.LINUX_EXE),
                    (b"0::/system.slice/ser2netweb-helper.service\n", "x", install.LINUX_EXE),
                    (b"0::/\n", "x", install.LINUX_SYSTEMD), (b"0::/\n", None, install.LINUX_EXE),
                    (None, "x", install.LINUX_SYSTEMD), (None, None, install.LINUX_EXE)):
                if text is None:
                    if os.path.lexists(cgroup):
                        os.remove(cgroup)
                else:
                    write(cgroup, text)
                if env is None:
                    os.environ.pop("INVOCATION_ID", None)
                else:
                    os.environ["INVOCATION_ID"] = env
                assert linux.installer(unit).kind == kind, (text, env)
            os.environ.pop("INVOCATION_ID", None)
            write(cgroup, b"0::/system.slice/ser2netweb.service\n")
            source = dataclasses.replace(unit, frozen=False)
            assert linux.installer(source).kind == install.LINUX_EXE
            other = os.path.join(box.tmp, "opt", "ser2netweb")
            write(other, OLD_PROGRAM, 0o755)
            by_hand = dataclasses.replace(box.system, executable=other, frozen=True)
            assert linux.installer(by_hand).kind == install.LINUX_EXE

            with one_file_build(other) as reader:
                # a binary run by hand: replaced in place, "restart to finish"
                inst = linux.installer(by_hand)
                assert (inst.kind, inst.restarts) == (install.LINUX_EXE, False)
                assert inst.available() == (True, "")
                os.remove(box.path(install.REQUEST_FILE))
                request = box.ask()
                assert inst.begin(box.data, request) is None
                assert read(other) == every[NAME] and read(other + ".previous") == OLD_PROGRAM
                assert stat.S_IMODE(os.stat(other).st_mode) == 0o755
                assert sorted(os.listdir(os.path.dirname(other))) == ["ser2netweb",
                                                                      "ser2netweb.previous"]
                assert box.calls == [] and box.program() == OLD_PROGRAM, "no systemctl, no other file"
                # ... only the file the request was made for; nothing changes otherwise
                write(other, OLD_PROGRAM, 0o755)
                os.remove(other + ".previous")
                linux._replaced.clear()     # (ser2netweb was restarted)
                reader._filename = other
                staged = os.path.join(install.staged_dir(box.data, NEW), NAME)
                for spoil, why in ((lambda: write(staged, b"x" * len(every[NAME])), "SHA-256"),
                                   (lambda: os.remove(staged), "could not be put in place")):
                    spoil()
                    try:
                        inst.begin(box.data, request)
                    except install.InstallError as e:
                        assert why in str(e), e
                    else:
                        raise AssertionError("a staged file that is not the request's was installed")
                    assert read(other) == OLD_PROGRAM and os.listdir(os.path.dirname(other)) == [
                        "ser2netweb"], os.listdir(os.path.dirname(other))
                for bad in ({**request, "asset": {**request["asset"], "name": "../../x"}},
                            {**request, "version": "3.3"}, {}):
                    try:
                        inst.begin(box.data, bad)
                    except install.InstallError as e:
                        assert "does not name a release file" in str(e), e
                    else:
                        raise AssertionError("a request that names no release file was accepted")
                # ... and only where its folder can be written, or it is a file of its own
                assert linux.installer(dataclasses.replace(by_hand, frozen=False)).available() == (
                    False, "this is not the standalone binary")
                if os.getuid() != 0:
                    os.chmod(os.path.dirname(other), 0o555)
                    try:
                        ok, why = inst.available()
                        assert not ok and "can't write" in why and "by hand" in why, why
                        script = linux.installer(dataclasses.replace(
                            by_hand, binary=other, cgroup_file=cgroup + ".none"))
                        ok, why = script.available()
                        assert script.kind == install.LINUX_EXE and not ok and \
                            "sudo ser2netweb --update" in why and "ser2netweb-install.sh" in why, why
                    finally:
                        os.chmod(os.path.dirname(other), 0o755)
                os.rename(other, other + ".real")
                os.symlink(other + ".real", other)
                ok, why = inst.available()
                assert not ok and "is not a regular file" in why, why
        finally:
            if kept_id is not None:
                os.environ["INVOCATION_ID"] = kept_id
            box.close()
    print("installer(): the unit's own binary is linux-systemd (available with the updater's "
          "units installed and enabled and a usable trust file; begin leaves the request to "
          "the path unit), a binary run by hand linux-exe (replaced in place, checked, the "
          "one before kept)  OK")


def main():
    test_installs()
    test_request()
    test_trust_file()
    test_github()
    test_folder_and_url()
    test_folder_without_comparison()
    test_staged_file()
    test_rollback()
    test_killed_after_the_swap()
    test_killed_elsewhere()
    test_sigkill()
    test_previous_is_kept()
    test_one_at_a_time()
    test_outcome_file()
    test_updates_folder_is_a_link()
    test_systemctl_program()
    test_install_release()
    test_running_modules()
    test_installer()
    print("\nPASS: root's updater of the Linux binary")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:   # (test_sigkill's updater)
        _child(json.loads(sys.argv[2]))
    main()
