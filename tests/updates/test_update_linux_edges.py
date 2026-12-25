"""root's updater of the Linux binary (ser2netweb/updates/install/linux.py): the edges
test_update_linux.py leaves out, on its system in a scratch folder (its Box: GitHub is the
stand-in on 127.0.0.1, systemctl writes down what it was asked, "root" is whoever runs the
test).

  * names by descriptor: a name taken away whatever it is (missing, an empty folder, a
    folder renamed aside; in a folder that can't be written it stays, and that is said);
    a JSON file whose name holds what can't be taken away leaves no temporary file;
  * the program's folder: a copy larger or smaller than the release's file leaves nothing;
    a swap without its new file changes no name; a file system without hard links gets a
    copy as .previous; an fsync the file system refuses ends nothing; free space that
    can't be told refuses nothing, no room refuses;
  * the trust file: its folder a file, the file a folder, GitHub's address with a space or
    a broken IPv6 literal; entries left out are said in the update's journal;
  * the sources: no file for this CPU in the release, GitHub's files out of reach, a size
    GitHub lists that is not the manifest's, GitHub's manifest unreadable for the
    comparison, a folder's manifest too large, a web server without the release, an
    https:// server trusted without the comparison (nothing sent to GitHub);
  * the lock not a regular file (a FIFO): the request answered, an update a run before
    began can't be finished, sudo ser2netweb --update refused; a request that can't be
    taken away stays; outcome.json that can't be written is said; a program folder that
    can't be written refuses;
  * SIGTERM during the copy: nothing changed; the updater in a thread other than the main
    one (no signal handlers there);
  * a fault of its own (an exception): before the swap (apply_update, install_release:
    failed, the traceback in the journal), after it (rolled back), while it finishes an
    update a run before began (failed, the note goes);
  * finishing an update that did not end: a program that can't be read, pending.json that
    can't be written again (the update still proven and kept), another update asked for
    since in a folder that can't take the program before back, the way back after a bad
    report in such a folder (the note stays, and the next run takes the update back);
  * systemctl not installed, or one that does not end in time;
  * the binary run by hand: begin() while it is not available, a folder that can't be
    opened; how a time and a line the journal can't show come out.

The parts that rest on file permissions are skipped when root runs the test (root is not
held by them).

Run: python3 tests/updates/test_update_linux_edges.py   (Linux)
"""
import contextlib
import dataclasses
import errno
import io
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time

if not sys.platform.startswith("linux"):
    print("SKIP: the updater of the Linux binary runs on Linux")
    raise SystemExit(0)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub
from tests.updates.test_update_linux import (NAME, NEW, OLD, OLD_PROGRAM, Box, mirror,
                                             one_file_build, read, refused, rolled_back,
                                             sha, write)

from ser2netweb.updates import MANIFEST, SUMS, github, install
from ser2netweb.updates.install import linux
from ser2netweb.updates.net import Fetched, FetchError

AS_ROOT = os.geteuid() == 0


@contextlib.contextmanager
def patched(obj, name: str, value):
    kept = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, kept)


@contextlib.contextmanager
def mode(path: str, bits: int):
    """`path` with the permission bits `bits` for a while."""
    kept = stat.S_IMODE(os.stat(path).st_mode)
    os.chmod(path, bits)
    try:
        yield
    finally:
        os.chmod(path, kept)


def permissions_hold(what: str) -> bool:
    if AS_ROOT:
        print(f"SKIP: {what}: root is not held by file permissions")
        return False
    return True


def raises(exc, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except exc as e:
        return e
    raise AssertionError(f"{getattr(fn, '__name__', fn)} did not raise {exc.__name__}")


def noted(box: Box, every: dict, phase: str, **changes) -> dict:
    """root's note of an update under way, as a run that was killed leaves it."""
    doc = {"format": 1, "id": "ab" * 8, "from": OLD, "to": NEW, "sha256": sha(every[NAME]),
           "size": len(every[NAME]), "phase": phase, "helper": False,
           "snapshot": {"mappings": ["m1"], "can_buses": []}, "at": time.time(), **changes}
    write(box.note_file, json.dumps(doc).encode())
    return doc


def swapped(box: Box, every: dict) -> None:
    """The program's folder as an update's swap leaves it: the release's file in place, the
    program before as .previous."""
    write(box.bin + ".previous", OLD_PROGRAM, 0o755)
    write(box.bin, every[NAME], 0o755)


def fresh(box: Box) -> None:
    """The program before in place again, nothing of an update left in the box."""
    write(box.bin, OLD_PROGRAM, 0o755)
    for path in (box.bin + ".previous", box.note_file):
        if os.path.lexists(path):
            os.remove(path)
    for name in (install.OUTCOME_FILE, install.RESULT_FILE, install.PENDING_FILE,
                 install.REQUEST_FILE):
        install.remove(box.path(name))
    box.calls.clear()
    box.log.clear()


# ---------------------------------------------------------------------------- small parts
def test_names_and_lines():
    tmp = tempfile.mkdtemp(prefix="s2n_edges_")
    fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
    me = (os.getuid(), os.getgid())
    try:
        assert linux._take_away(fd, "missing") is True, "a name that is not there is gone"
        os.mkdir(os.path.join(tmp, "empty"))
        assert linux._take_away(fd, "empty") is True and os.listdir(tmp) == []
        os.makedirs(os.path.join(tmp, "full", "sub"))
        assert linux._take_away(fd, "full") is True
        aside = os.listdir(tmp)
        assert len(aside) == 1 and aside[0].startswith("full.") and aside[0].endswith(
            ".refused"), aside
        # a JSON file whose name holds a folder that can't be taken away: an error, and
        # neither its temporary file nor anything else changed
        os.makedirs(os.path.join(tmp, "outcome.json", "sub"))
        with patched(linux, "_take_away", lambda _fd, _name: False):
            raises(OSError, linux._write_json_at, fd, "outcome.json", {"state": "x"}, me)
        assert sorted(os.listdir(tmp)) == sorted([*aside, "outcome.json"]), os.listdir(tmp)
        assert os.listdir(os.path.join(tmp, "outcome.json")) == ["sub"]
        # ... one that can is set aside, and the file written whole
        linux._write_json_at(fd, "outcome.json", {"state": "x"}, me)
        assert install.read_json(os.path.join(tmp, "outcome.json")) == {"state": "x", "format": 1}
        assert len([n for n in os.listdir(tmp) if n.endswith(".refused")]) == 2
        if permissions_hold("a name in a folder that can't be written"):
            write(os.path.join(tmp, "stuck"), b"x")
            with mode(tmp, 0o555):
                assert linux._take_away(fd, "stuck") is False
            assert read(os.path.join(tmp, "stuck")) == b"x"
    finally:
        os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)

    # what the trust file may name as an address
    for value in (None, 5, "", "http://a b/", "http://x\x00y/", "h" * (linux.TRUST_URL_MAX + 1),
                  "http://[::1/", "http://user:pw@host/", "ftp://host/", "http:///path"):
        assert linux._http_url(value) is False, value
    for value in ("https://mirror.example/ser2netweb/", "http://[::1]:8080/", "http://10.0.0.1"):
        assert linux._http_url(value) is True, value
    # a time the journal can't show
    for value in ("yesterday", None, True, 1e300, -1e300, float("nan")):
        assert linux._when(value) == "at a time it did not note", value
    assert linux._when(0).startswith("at 19") and linux._when(time.time()).startswith("at 20")

    # a line the journal can't take: ASCII with escapes in a C locale, nothing when it is gone
    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
    with contextlib.redirect_stdout(out):
        linux._print("update: asked for by 'operatör'")
    out.flush()
    assert out.buffer.getvalue() == b"update: asked for by 'operat\\xf6r'\n", out.buffer.getvalue()
    closed = io.StringIO()
    closed.close()

    class Broken(io.StringIO):
        def write(self, _text):
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")
    for stream in (closed, Broken()):
        with contextlib.redirect_stdout(stream):
            linux._print("update: a line for nobody")   # (no exception: the update goes on)
    print("names by descriptor: missing, an empty folder, a folder set aside, one that stays "
          "in a read-only folder; a JSON file that can't be written leaves nothing; trust "
          "addresses, times and journal lines that can't be shown  OK")


def test_program_file():
    tmp = tempfile.mkdtemp(prefix="s2n_edges_")
    path = os.path.join(tmp, "ser2netweb")
    write(path, OLD_PROGRAM, 0o755)
    new = b"the new release\n" * 200
    staged = os.path.join(tmp, "staged")
    write(staged, new)
    program = linux._Program(path)

    def copy(size: int) -> None:
        src = os.open(staged, os.O_RDONLY)
        try:
            program.copy(src, size, sha(new))
        finally:
            os.close(src)
    try:
        # the staged file is not the release's size: nothing is left of the copy
        for size, why in ((len(new) - 1, f"larger than the release's {len(new) - 1} bytes"),
                          (len(new) + 1, f"has {len(new)} bytes, the release's has "
                                         f"{len(new) + 1}")):
            e = raises(linux._Refused, copy, size)
            assert why in str(e), e
            assert sorted(os.listdir(tmp)) == ["ser2netweb", "staged"], os.listdir(tmp)
        # a swap without its new file: no name changes, the .previous of the update before
        # stays where it was
        write(path + ".previous", b"the program two updates ago", 0o755)
        raises(FileNotFoundError, program.swap)
        assert sorted(os.listdir(tmp)) == ["ser2netweb", "ser2netweb.previous", "staged"]
        assert read(path) == OLD_PROGRAM and read(path + ".previous") == \
            b"the program two updates ago"
        # a file system without hard links: the program before is copied as .previous,
        # with its mode
        copy(len(new))

        def no_links(*_args, **_kw):
            raise OSError(errno.EPERM, "Operation not permitted")
        with patched(os, "link", no_links):
            program.swap()
        assert read(path) == new and read(path + ".previous") == OLD_PROGRAM
        st = os.stat(path + ".previous")
        assert st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o755, oct(st.st_mode)
        assert read(os.path.join(tmp, ".ser2netweb.previous.old")) == \
            b"the program two updates ago", "the one before set aside until the update holds"
        program.commit()
        assert sorted(os.listdir(tmp)) == ["ser2netweb", "ser2netweb.previous", "staged"]
        # free space: no room refuses, space that can't be told refuses nothing
        assert program.room_for(1 << 20) is True and program.room_for(1 << 62) is False
        program.close()
        assert program.room_for(1 << 62) is True, "a folder whose free space can't be told"
        # a run without a note marks nothing
        run = linux._Run(linux.System(binary=path, data_dir=tmp, run=lambda a, t: (0, "")),
                         tmp, lambda _line: None)
        program = linux._Program(path)
        run.mark(program, "back")
        assert not os.path.lexists(os.path.join(tmp, ".ser2netweb.update"))
    finally:
        program.close()
        shutil.rmtree(tmp, ignore_errors=True)
    # a file system that refuses fsync on a folder (procfs here): the update holds or ends
    # all the same
    proc = linux._Program("/proc/self/ser2netweb")
    try:
        try:
            os.fsync(proc.fd)
        except OSError as e:
            assert e.errno == errno.EINVAL, e
            proc.commit()
            proc.forget()
        else:
            print("SKIP: a folder that refuses fsync: this kernel's procfs takes it")
    finally:
        proc.close()
    print("the program's folder: a copy of another size leaves nothing; a swap without its "
          "new file changes no name; without hard links .previous is a copy; no room "
          "refuses; free space or fsync that can't be had stop nothing  OK")


def test_fsync_fails():
    """The folder's fsync fails once its names are changed (a worn SD card): the change is
    there, so the update goes on, and the way back too."""
    real = os.fsync

    def folders_fail(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and names_changed():
            raise OSError(errno.EIO, "Input/output error")
        real(fd)
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        for result in ("ok", "not-ok"):
            box = Box(gh, result=result)

            def names_changed(box=box):
                return os.path.lexists(box.bin + ".previous") or "restart " \
                    + linux.SERVICE in box.calls
            try:
                box.ask()
                with patched(os, "fsync", folders_fail):
                    code = box.apply()
                state = (box.outcome() or {}).get("state")
                if result == "ok":
                    assert (code, state) == (0, "installed"), (code, box.outcome())
                    assert box.program() == every[NAME]
                else:
                    assert (code, state) == (1, "rolled-back"), (code, box.outcome())
                    assert box.program() == OLD_PROGRAM and box.names() == ["ser2netweb"]
                    assert box.calls.count(f"restart {linux.SERVICE}") == 2, box.calls
                assert box.note() is None
            finally:
                box.close()
    print("an fsync of the program's folder that fails after the renames: installed, or "
          "rolled back and restarted, as without it  OK")


# ---------------------------------------------------------------------------- trust, sources
def test_trust_file():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        me = os.getuid()
        try:
            # the trust file's folder is a file; the trust file is a folder
            not_folder = os.path.join(box.tmp, "etc-file")
            write(not_folder, b"x")
            trust = linux.read_trust(os.path.join(not_folder, "update-trust.json"), me)
            assert trust.sources == [] and f"({not_folder}: Not a directory)" in trust.problem, \
                trust.problem
            os.remove(box.trust_file)
            os.mkdir(box.trust_file)
            trust = linux.read_trust(box.trust_file, me)
            assert trust.sources == [] and "can't be used (not a file)" in trust.problem, trust
            box.ask()
            refused(box, "can't be used (not a file)", "installs nothing until")
            os.rmdir(box.trust_file)
            # GitHub's addresses: a space, a broken IPv6 literal
            for api in ("http://127.0.0.1 /", "http://[::1"):
                box.trust({"github": {"api": api, "site": gh.url}}, github_at=False)
                trust = linux.read_trust(box.trust_file, me)
                assert trust.sources == [] and '"github" must be' in trust.problem, (api, trust)
            # entries it can't use are left out, and the update's journal says which
            box.trust({"sources": [{"kind": "github"}, {"kind": "url", "url": "http://[::1/"},
                                   {"kind": "url", "url": "https://mirror .example/"}]})
            box.ask()
            assert box.apply() == 0 and box.outcome()["state"] == "installed", box.log
            notes = [line for line in box.log if ": note: " in line]
            assert len(notes) == 2 and "sources[1] is left out" in notes[0] and \
                "sources[2] is left out" in notes[1], notes
            assert box.program() == every[NAME]
        finally:
            box.close()
    print("the trust file: its folder a file, the file a folder, GitHub's address with a "
          "space or a broken IPv6 literal: nothing trusted; entries left out are said in the "
          "update's journal  OK")


def test_sources():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        try:
            # the release has no file for this CPU
            box.ask()
            refused(box, "the release has no file for this installation (linux-riscv64)",
                    asset_key="linux-riscv64")
            # GitHub's files out of reach (not a 404): try again later
            def unreachable(tag, site=None):
                raise FetchError("HTTP 502", status=502)
            with patched(github, "manifest_and_sums", unreachable):
                box.ask()
                out = refused(box, f"GitHub's files of v{NEW} could not be fetched (HTTP 502)")
                assert out["retry"] is True, out
            for status in (403, None):   # (GitHub's limit of requests, no connection)
                def limited(tag, api=None, status=status):
                    raise FetchError("not now", status=status)
                with patched(github, "release", limited):
                    box.ask()
                    assert refused(box, "try again later")["retry"] is True
            real_attestation = github.attestation
            for state, retry in (("unknown", True), ("missing", None)):
                def attestation(sha, tag, api=None, state=state):
                    return dataclasses.replace(real_attestation(sha, tag, api=api),
                                               state=state)
                with patched(github, "attestation", attestation):
                    box.ask()
                    assert refused(box, "no attestation").get("retry") is retry, state
            # the API lists the file's SHA-256, but another size than the manifest's
            real = github.release

            def other_size(tag, api=None):
                r = real(tag, api=api)
                r.files[NAME] = {**r.files[NAME], "size": r.files[NAME]["size"] + 1}
                return r
            with patched(github, "release", other_size):
                box.ask()
                refused(box, f"GitHub lists another size for {NAME} than the manifest of v{NEW}")

            # a folder: GitHub's manifest to compare it with can't be read
            folder = mirror(box, every)
            box.trust({"sources": [{"kind": "folder", "path": folder}]})
            gh.publish(NEW, manifest=b"{}")
            box.ask()
            refused(box, f"GitHub's manifest of v{NEW} can't be read")
            assert gh.publish(NEW) == every, "the stand-in's release is the same again"
            # ... its own manifest is larger than a manifest may be
            write(os.path.join(folder, MANIFEST), b" " * (linux.MANIFEST_MAX_BYTES + 1), 0o644)
            box.ask()
            refused(box, f"the folder {folder}: {MANIFEST}: larger than "
                         f"{linux.MANIFEST_MAX_BYTES} bytes")
            # a web server that does not have the release
            url = f"{gh.url}/files/v9.9.9"
            box.trust({"sources": [{"kind": "url", "url": url}]})
            box.ask()
            assert "retry" not in refused(box, f"the web server {url}: HTTP 404")

            # an https:// server root trusts without the comparison: its manifest and
            # SHA256SUMS alone, nothing sent to GitHub
            server = "https://mirror.example/ser2netweb"
            asked: list[str] = []

            def served(url, *, max_bytes, **_kw):
                asked.append(url)
                body = every[url.rsplit("/", 1)[1]]
                assert len(body) <= max_bytes
                return Fetched(200, body, "", None)
            box.trust({"sources": [{"kind": "url", "url": server}],
                       "require_github_match": False})
            del gh.requests[:]
            with patched(linux, "fetch", served):
                box.ask()
                assert box.apply() == 0, box.log
            assert asked == [f"{server}/{MANIFEST}", f"{server}/{SUMS}"], asked
            # (the name goes behind the path; letters outside ASCII are encoded)
            del asked[:]
            with patched(linux, "fetch", served), contextlib.suppress(KeyError):
                linux._from_url("https://mirror.example/güncel?key=a", NEW, "linux-x64",
                                linux.Trust(sources=[], require_github_match=False), OLD)
            assert asked[0] == f"https://mirror.example/g%C3%BCncel/{MANIFEST}?key=a", asked
            assert gh.requests == [], "nothing is sent to GitHub"
            assert box.program() == every[NAME] and box.outcome()["state"] == "installed"
            assert any(f"the web server {server} has {NEW}" in line and
                       "root trusts the server: no comparison with GitHub" in line
                       for line in box.log), box.log
        finally:
            box.close()
    print("the sources: no file for this CPU, GitHub's files out of reach, a size GitHub "
          "lists that is not the manifest's, GitHub's manifest unreadable for a folder, a "
          "folder's manifest too large, a web server without the release, an https:// "
          "server trusted without the comparison  OK")


# ---------------------------------------------------------------------------- folders, lock
def test_lock_and_folders():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        folder = os.path.dirname(box.bin)
        lock = os.path.join(folder, ".ser2netweb.lock")
        staged = os.path.join(box.tmp, "root-staged")
        write(staged, every[NAME])
        said: list[str] = []
        try:
            # the lock is not a regular file (a FIFO there): the request is answered
            os.mkfifo(lock, 0o600)
            box.ask()
            refused(box, f"{folder} can't be written (.ser2netweb.lock is not a regular file)")
            # ... an update a run before began can't be finished, and its note stays
            noted(box, every, "restart")
            assert box.apply() == 1 and box.calls == [] and box.outcome() is None, box.log
            assert any("an update a run before began did not end, and" in line and
                       "it can't be finished" in line for line in box.log), box.log
            assert box.note()["id"] == "ab" * 8
            os.remove(box.note_file)
            # ... sudo ser2netweb --update is refused
            assert linux.install_release(box.data, NEW, staged, request_id="cd" * 8,
                                         system=box.system, say=said.append) == 1, said
            out = box.outcome()
            assert (out["state"], out["id"]) == ("failed", "cd" * 8) and \
                "is not a regular file" in out["detail"], out
            assert box.unchanged()
            os.remove(lock)
            fresh(box)
            # no room in the program's folder
            with patched(linux._Program, "room_for", lambda self, size: False):
                box.ask()
                refused(box, f"{folder} has no room for {len(every[NAME])} bytes")

            if permissions_hold("folders that can't be written"):
                # a request that can't be taken away stays, and nothing is done
                request = box.ask()
                with mode(box.updates, 0o555):
                    code = box.apply()
                assert code == 1 and box.outcome() is None and box.unchanged(), box.log
                assert any("request.json could not be taken away: nothing done" in line
                           for line in box.log), box.log
                assert install.read_json(box.path(install.REQUEST_FILE)) == request
                os.remove(box.path(install.REQUEST_FILE))
                # outcome.json that can't be written is said
                del said[:]
                with mode(box.updates, 0o555):
                    code = linux.install_release(box.data, OLD, staged, system=box.system,
                                                 say=said.append)
                assert code == 1 and box.outcome() is None, said
                assert any("is not newer than the installed" in line for line in said), said
                assert any("outcome.json could not be written (Permission denied)" in line
                           for line in said), said
                # the program's folder can't be written (the lock is there): refused
                assert os.path.isfile(lock)
                box.ask()
                with mode(folder, 0o555):
                    code = box.apply()
                out = box.outcome()
                assert code == 1 and out["state"] == "failed" and \
                    out["detail"] == f"{folder}: Permission denied", out
                assert box.unchanged() and not os.path.lexists(box.path(install.REQUEST_FILE))
        finally:
            box.close()
    print("the lock not a regular file: the request answered, an unfinished update left for "
          "later, sudo ser2netweb --update refused; no room; a request that can't be taken "
          "away stays; outcome.json that can't be written is said; a program folder that "
          "can't be written refuses  OK")


def test_signals_and_threads():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        handler = signal.getsignal(signal.SIGTERM)
        try:
            # SIGTERM while the file is copied: the copy goes, nothing else changed
            real_copy = linux._Program.copy

            def copy_then_stop(self, src, size, sha256):
                real_copy(self, src, size, sha256)
                assert os.path.isfile(os.path.join(self.folder, self.new))
                signal.raise_signal(signal.SIGTERM)
            with patched(linux._Program, "copy", copy_then_stop):
                box.ask()
                refused(box, "the updater was stopped")
            assert signal.getsignal(signal.SIGTERM) is handler, "the handler before is back"
            # in a thread other than the main one (no signal handlers can be set there)
            box.ask()
            box.calls.clear()
            box.log.clear()
            got: dict = {}
            t = threading.Thread(target=lambda: got.update(code=linux.apply_update(
                box.data, system=box.system, say=box.log.append)))
            t.start()
            t.join(60)
            assert got.get("code") == 0, (got, box.log)
            assert box.program() == every[NAME] and box.outcome()["state"] == "installed"
            assert signal.getsignal(signal.SIGTERM) is handler
        finally:
            box.close()
    print("SIGTERM during the copy: nothing changed; the updater in another thread than the "
          "main one installs without signal handlers  OK")


# ---------------------------------------------------------------------------- faults
def test_faults_of_its_own():
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        staged = os.path.join(box.tmp, "root-staged")
        write(staged, every[NAME])
        said: list[str] = []
        try:
            # before the swap: failed, said with its traceback, nothing changed
            def odd(tag, api=None):
                raise ValueError("an answer it did not expect")
            with patched(github, "release", odd):
                request = box.ask()
                assert box.apply() == 1, box.log
                out = box.outcome()
                assert (out["state"], out["id"]) == ("failed", request["id"]), out
                assert out["detail"] == "the updater failed (ValueError: an answer it did not " \
                                        "expect)", out
                trace = [line for line in box.log if line.startswith("  ")]
                assert trace[0] == "  Traceback (most recent call last):" and \
                    trace[-1] == "  ValueError: an answer it did not expect", trace
                assert box.unchanged() and not os.path.lexists(box.path(install.REQUEST_FILE))
                # ... sudo ser2netweb --update likewise
                assert linux.install_release(box.data, NEW, staged, request_id="cd" * 8,
                                             system=box.system, say=said.append) == 1
                out = box.outcome()
                assert (out["state"], out["id"]) == ("failed", "cd" * 8) and \
                    out["detail"].startswith("the updater failed (ValueError"), out
                assert box.unchanged()
            # after the swap: taken back
            def crashes(_box):
                raise RuntimeError("the report could not be read")
            box.result = crashes
            box.ask()
            rolled_back(box, "the updater failed (RuntimeError: the report could not be read)")
            box.result = "ok"
            fresh(box)
            # while it finishes an update a run before began: failed, the note goes, the
            # files are left as they are for a look by hand
            swapped(box, every)
            doc = noted(box, every, "restart")
            box.write_result(install.new_result(doc["id"], NEW, []))

            def broken(_args, _timeout):
                raise RuntimeError("systemctl crashed")
            assert box.apply(run=broken) == 1, box.log
            out = box.outcome()
            assert (out["state"], out["id"]) == ("failed", doc["id"]), out
            assert "the updater failed (RuntimeError: systemctl crashed) while it finished an " \
                   "update that did not end" == out["detail"], out
            assert box.note() is None and box.program() == every[NAME]
            assert read(box.bin + ".previous") == OLD_PROGRAM
            assert any("are to be looked at by hand" in line for line in box.log), box.log
        finally:
            box.close()
    print("a fault of its own: before the swap failed (with its traceback), after it rolled "
          "back, while finishing an update failed with the note gone  OK")


def test_finish_edges():
    if not permissions_hold("finishing an update in folders that can't be written"):
        return
    with FakeGitHub() as gh:
        every = gh.publish(NEW)
        box = Box(gh)
        folder = os.path.dirname(box.bin)
        try:
            # the program can't be read: nothing more can be done, the note goes
            swapped(box, every)
            noted(box, every, "restart", at="yesterday")
            with mode(box.bin, 0o000):
                code = box.apply()
            out = box.outcome()
            assert code == 1 and (out["state"], out["id"]) == ("failed", "ab" * 8), out
            assert out["detail"] == f"the updater was stopped, and {box.bin} can't be read " \
                                    "(Permission denied)", out
            assert box.note() is None and box.calls == [], box.calls
            assert any("it began at a time it did not note" in line for line in box.log), box.log
            fresh(box)

            # pending.json can't be written again: said, and the update is still proven by
            # the new version's report (here once the folder can be written again) and kept
            swapped(box, every)
            doc = noted(box, every, "swap")

            def reports(b: Box) -> None:
                os.chmod(b.updates, 0o755)
                b.write_result(install.new_result(doc["id"], NEW, []))
            box.result = reports
            try:
                with mode(box.updates, 0o555):
                    code = box.apply()
            finally:
                box.result = "ok"
            out = box.outcome()
            assert code == 0 and (out["state"], out["id"]) == ("installed", doc["id"]), \
                (out, box.log)
            assert any("pending.json could not be written (Permission denied)" in line
                       for line in box.log), box.log
            assert box.note() is None and box.program() == every[NAME]
            assert install.read_pending(box.data) is None
            fresh(box)

            # another update asked for since, by the version before; the program's folder
            # can't take the program before back: failed, the note stays for the next run
            swapped(box, every)
            doc = noted(box, every, "restart")
            box.pending(request={"id": "ef" * 8, "from": OLD, "version": "3.2.2"})
            with mode(folder, 0o555):
                code = box.apply()
                kept = box.note()
            out = box.outcome()
            assert code == 1 and (out["state"], out["id"]) == ("failed", doc["id"]), out
            assert f"was never checked, and another update ({'ef' * 8}) was asked for since " \
                   f"by {OLD}" in out["detail"], out
            assert f"and {OLD} could not be put back (Permission denied): it is " \
                   f"{box.bin}.previous" in out["detail"], out
            assert any("note: .ser2netweb.update could not be written (Permission denied)"
                       in line for line in box.log), box.log
            assert kept is not None and kept["phase"] == "restart", kept
            assert box.calls == [] and box.program() == every[NAME]
            assert read(box.bin + ".previous") == OLD_PROGRAM
            fresh(box)

            # the new version reports problems, and the folder can't take the program before
            # back: failed, the note stays; the next run takes the update back
            def bad_report(b: Box) -> None:
                os.chmod(folder, 0o555)
                b.write_result(install.new_result(b.request["id"], NEW, ["mapping m2 is down"]))
            box.result = bad_report
            request = box.ask()
            try:
                code = box.apply()
                kept = box.note()
            finally:
                os.chmod(folder, 0o755)
                box.result = "ok"
            out = box.outcome()
            assert code == 1 and (out["state"], out["id"]) == ("failed", request["id"]), out
            assert out["detail"] == (
                "the new version reports problems: mapping m2 is down; and 3.2.0 could not be "
                f"put back (Permission denied): it is {box.bin}.previous"), out
            assert any("note: .ser2netweb.update could not be written" in line
                       for line in box.log), box.log
            assert kept is not None and kept["phase"] == "restart" and \
                kept["id"] == request["id"], kept
            assert box.program() == every[NAME]
            rolled_back(box, "the new version reports problems: mapping m2 is down")
            assert box.note() is None
        finally:
            for path in (folder, box.updates):
                os.chmod(path, 0o755)
            box.close()
    print("finishing an update that did not end: a program that can't be read; pending.json "
          "that can't be written again (still proven, kept); another update since, or a "
          "bad report, in a folder that can't take the program before back (the note "
          "stays, the next run takes it back)  OK")


# ---------------------------------------------------------------------------- systemctl, exe
def test_systemctl_and_exe():
    with FakeGitHub() as gh:
        gh.publish(NEW)
        box = Box(gh)
        said: list[str] = []
        try:
            # no systemctl in the system's folders (never one of $PATH)
            empty = os.path.join(box.tmp, "no-programs")
            os.makedirs(empty)
            real = dataclasses.replace(box.system, run=None, systemctl="")
            with patched(linux, "PROGRAM_DIRS", (empty,)):
                run = linux._Run(real, box.data, said.append)
                assert run.systemctl("is-active", linux.SERVICE) == (
                    127, "systemctl is not installed")
                assert run.state(linux.SERVICE) == "systemctl is not installed"
            # one that does not end in time: ended, and said
            slow = os.path.join(empty, "systemctl")
            write(slow, b"#!/bin/sh\nexec sleep 30\n", 0o755)
            with patched(linux, "SYSTEMCTL_TIMEOUT_S", 0.3):
                run = linux._Run(dataclasses.replace(real, systemctl=slow), box.data,
                                 said.append)
                t0 = time.monotonic()
                assert run.systemctl("restart", linux.SERVICE) == (
                    124, "systemctl restart did not finish in 0 s")
                assert time.monotonic() - t0 < 15

            # the binary run by hand: begin() while it can't, a folder it can't open
            other = os.path.join(box.tmp, "opt", "bin", "ser2netweb")
            write(other, OLD_PROGRAM, 0o755)
            by_hand = dataclasses.replace(box.system, executable=other, frozen=True)
            request = box.ask()
            e = raises(install.InstallError, linux.ExeInstaller(
                system=dataclasses.replace(by_hand, frozen=False)).begin, box.data, request)
            assert str(e) == "this is not the standalone binary", e
            if permissions_hold("a program folder that can't be read"):
                inst = linux.ExeInstaller(system=by_hand)
                with mode(os.path.dirname(other), 0o300), one_file_build(other):
                    assert inst.available() == (True, "")
                    e = raises(install.InstallError, inst.begin, box.data, request)
                assert str(e) == f"{other}: Permission denied", e
                assert read(other) == OLD_PROGRAM and \
                    os.listdir(os.path.dirname(other)) == ["ser2netweb"]
        finally:
            box.close()
    print("systemctl not installed, or one that does not end in time; the binary run by "
          "hand: begin() while it is not available, a folder it can't open  OK")


def main():
    test_names_and_lines()
    test_program_file()
    test_fsync_fails()
    test_trust_file()
    test_sources()
    test_lock_and_folders()
    test_signals_and_threads()
    test_faults_of_its_own()
    test_finish_edges()
    test_systemctl_and_exe()
    print("\nPASS: root's updater of the Linux binary, its edges")


if __name__ == "__main__":
    main()
