"""Edge cases of a Windows update and of the files an update's processes hand to each other
(ser2netweb/updates/install/windows.py and install/__init__.py) that test_update_windows.py
and test_update_files.py leave out; this file reuses test_update_windows.py's stand-in
Windows (its Machine: a Service Control Manager, who may change which file).

Portable (any OS; Windows' own parts through stand-ins: msvcrt's byte-range lock, a
sys.platform of "win32" for one module):
  * the staged release's small files read for a check: a file larger than its limit, a
    folder or (POSIX) a link in a file's place, a read that fails; a manifest of another
    release than staged.json names;
  * the lock of an update on Windows: msvcrt's lock on the byte far past the file's
    content, the holder's process id written; refused while another holds it; one that
    can't be taken (another errno) leaves the block unlocked; a lock file that can't be
    opened stops a service's begin(), an exe's begin() and --apply-update (nothing
    changed, the request stays);
  * which version the installed exe says it is (--version): none for a missing program
    or another program; POSIX, with stand-in programs: the version it says, none when it
    says no release, fails or does not answer in time, and it runs without the library
    override;
  * PyInstaller's reader of the running exe's modules, found only for that very file;
  * an exe run by hand whose kept copy (.previous) can't be replaced: the replaced exe
    stays as .old, the running process reads from there;
  * --apply-update's own troubles: a service name winservice refuses, a check of the new
    version that raises (rolled back), keep_previous or restore_previous failing
    (installed without a kept copy; failed, in the event log), an error nobody foresaw
    (outcome.json says failed); outcome.json tried again while Windows refuses it, given
    up after 20 tries (said in the log); a service that can't be asked whether it runs;
  * the hand-over files: a device in a file's place, a read that fails, a full disk whose
    temporary file can't be removed (the write's error raised), a value JSON can't write
    (no temporary file left), the owner given (POSIX); a sharing violation tried again on
    Windows until BUSY_RETRY_S;
  * installer_for() when the platform's installer can't be imported; --apply-update on
    Windows and on a system without an installer;
  * this process: frozen or not, its exe, whether it is in a job object (Windows only).

Run: python3 tests/updates/test_update_windows_edges.py
"""
import contextlib
import errno
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.updates.test_update_windows import (
    ASSET_NAME, NEW, OLD, OLDER, ask, lock_is_free, machine, read, refused, reports, stage,
    update, write,
)

from ser2netweb import layout, winservice
from ser2netweb.updates import install
from ser2netweb.updates import manifest as manifests
from ser2netweb.updates.install import windows

POSIX = os.name == "posix"


class _Platform:
    """The sys module as one module sees it, with another sys.platform."""

    def __init__(self, platform):
        self.platform = platform

    def __getattr__(self, name):
        return getattr(sys, name)


@contextlib.contextmanager
def patched(*triples):
    """setattr(obj, name, value) for each (obj, name, value), put back after."""
    saved = [(obj, name, getattr(obj, name)) for obj, name, _v in triples]
    try:
        for obj, name, value in triples:
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in reversed(saved):
            setattr(obj, name, value)


class FakeMsvcrt:
    """msvcrt.locking as Windows answers it: `refuse` (an errno) for a byte another
    process holds. `calls`: (mode, bytes, the file position) of each call."""
    LK_NBLCK = 2

    def __init__(self, refuse=None):
        self.refuse = refuse
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        if self.refuse is not None:
            raise OSError(self.refuse, os.strerror(self.refuse))


@contextlib.contextmanager
def msvcrt(fake):
    kept = sys.modules.get("msvcrt")
    sys.modules["msvcrt"] = fake
    try:
        yield fake
    finally:
        if kept is None:
            sys.modules.pop("msvcrt", None)
        else:
            sys.modules["msvcrt"] = kept


# ---------------------------------------------------------------- the staged release
def test_staged_small_files():
    with tempfile.TemporaryDirectory() as data:
        path, asset = stage(data)
        request = install.new_request("3.3.0", asset, "admin", running="3.2.0")
        folder = os.path.dirname(path)
        manifest = os.path.join(folder, "update-manifest.json")
        good = read(manifest)
        windows.verify_staged(data, request, path)

        def verify():
            windows.verify_staged(data, request, path)

        # larger than a manifest may be: not read past its limit
        write(manifest, b" " * (manifests.MANIFEST_MAX_BYTES + 1))
        refused(verify, manifest, f"is larger than {manifests.MANIFEST_MAX_BYTES} bytes")
        # a folder in its place (Windows can't even open one)
        os.remove(manifest)
        os.mkdir(manifest)
        said = refused(verify, manifest)
        assert ("is not a file" in said) if POSIX else (":" in said), said
        os.rmdir(manifest)
        if POSIX:   # a link in its place is not followed, whatever it points at
            elsewhere = os.path.join(data, "elsewhere.json")
            write(elsewhere, good)
            os.symlink(elsewhere, manifest)
            refused(verify, manifest, "is a link")
            os.remove(manifest)
        write(manifest, good)
        # a read that fails: the file and the reason, no partial content used
        real_read = os.read

        def broken(fd, n):
            raise OSError(errno.EIO, "Input/output error")
        os.read = broken
        try:
            refused(lambda: windows._read_small(manifest, 1000), manifest, "Input/output error")
        finally:
            os.read = real_read
        assert windows._read_small(manifest, len(good)) == good
        refused(lambda: windows._read_small(manifest, len(good) - 1), "is larger than")
        # the manifest is for another release, or has no Windows file, while staged.json and
        # the request agree: refused before its checksums are looked at
        doc = json.loads(good)
        for change in ({"version": "3.3.1", "tag": "v3.3.1"},
                       {"assets": {"linux-x64": doc["assets"]["windows-x64"]}}):
            write(manifest, manifests.dumps({**doc, **change}))
            refused(verify, "the staged update-manifest.json names another file than the "
                    "request")
        write(manifest, good)
        verify()
    print("the staged release's small files: larger than their limit, a folder or a link in a "
          "file's place, a read that fails; a manifest of another release than staged.json's  "
          "OK")


# ---------------------------------------------------------------- the lock
def test_lock_on_windows():
    with tempfile.TemporaryDirectory() as data:
        os.makedirs(install.updates_dir(data))
        lock_file = install.file_path(data, install.LOCK_FILE)
        with patched((windows, "sys", _Platform("win32"))), msvcrt(FakeMsvcrt()) as fake:
            fd = windows.take_lock(data)
            assert isinstance(fd, int), fd
            try:
                # the byte far past the file's content, without waiting; then who holds it
                assert fake.calls == [(FakeMsvcrt.LK_NBLCK, 1, 1 << 30)], fake.calls
                assert read(lock_file) == f"{os.getpid()}\n".encode()
            finally:
                windows.release_lock(fd)
            fake.refuse = errno.EACCES   # another process holds the byte
            assert windows.take_lock(data) is None
        with patched((install, "sys", _Platform("win32"))), msvcrt(FakeMsvcrt()) as fake:
            with install.locked(data):
                assert fake.calls == [(FakeMsvcrt.LK_NBLCK, 1, 1 << 30)], fake.calls
            for code in (errno.EACCES, errno.EDEADLK):   # held by another process
                fake.refuse = code
                try:
                    with install.locked(data):
                        raise AssertionError("ran while another process holds the lock")
                except install.InstallError as e:
                    assert "another update is being prepared or installed" in str(e), e
            # a file system that can't lock (any other errno): the block runs without it
            fake.refuse = errno.EINVAL
            ran = []
            with install.locked(data):
                ran.append(True)
            assert ran == [True]
    print("the lock on Windows: msvcrt's lock on the byte at 1 GiB, the holder's process id "
          "written; refused while held (EACCES, EDEADLK); a file system that can't lock runs "
          "the block without it  OK")


def test_lock_file_unusable():
    """A lock file that can't be opened (a folder in its place): nothing is started,
    replaced or stopped, and the reason names the file."""
    with machine() as m:
        path, asset = stage(m.data)
        request = ask(m.data, asset)
        lock = install.file_path(m.data, install.LOCK_FILE)
        os.mkdir(lock)
        refused(lambda: windows.installer(m.name).begin(m.data, request), lock)
        assert not m.started and not m.calls
        # --apply-update: nothing to do here, the request stays for an installer that can
        m.staged()
        code, out = m.apply()
        assert code == 1 and "no update to install here" in out and lock in out, out
        assert m.outcome() is None and not m.calls and m.running
        assert os.path.exists(install.file_path(m.data, install.REQUEST_FILE))
    with by_hand() as (exe, data, staged, asset, reader):
        request = install.new_request("3.3.0", asset, "admin", running="3.2.0")
        os.mkdir(install.file_path(data, install.LOCK_FILE))
        refused(lambda: windows.installer("").begin(data, request),
                install.file_path(data, install.LOCK_FILE))
        assert read(exe) == OLD and reader._filename == exe
        assert not windows._replaced
    print("a lock file that can't be opened: a service's begin() and an exe's begin() refuse "
          "and name it, --apply-update does nothing and leaves the request  OK")


# ---------------------------------------------------------------- the installed exe
def _program(folder, name, script):
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n" + script + "\n")
    os.chmod(path, 0o755)
    return path


def test_installed_version():
    with tempfile.TemporaryDirectory() as tmp:
        assert windows.installed_version(os.path.join(tmp, "missing.exe")) is None
        # another program: it says a version, but not as ser2netweb
        assert windows.installed_version(sys.executable) is None
        if not POSIX:
            print("SKIP: installed_version with stand-in programs: POSIX shell scripts")
            return
        says = _program(tmp, "says", 'test "$1" = --version || exit 9\n'
                        'test -z "$SER2NETWEB_LIB_OVERRIDE" || exit 8\n'
                        'test "$PYINSTALLER_RESET_ENVIRONMENT" = 1 || exit 7\n'
                        'echo "ser2netweb 3.2.0"')
        kept = os.environ.get("SER2NETWEB_LIB_OVERRIDE")
        os.environ["SER2NETWEB_LIB_OVERRIDE"] = tmp
        try:
            assert windows.installed_version(says) == "3.2.0", "it runs on its own code"
        finally:
            if kept is None:
                os.environ.pop("SER2NETWEB_LIB_OVERRIDE", None)
            else:
                os.environ["SER2NETWEB_LIB_OVERRIDE"] = kept
        assert windows.installed_version(_program(tmp, "rc", 'echo "ser2netweb 3.3.0-rc.1"')) \
            == "3.3.0-rc.1"
        for name, script in (("noversion", 'echo "ser2netweb 3.2"'),
                             ("other", 'echo "bridge 3.2.0"'),
                             ("twolines", 'echo "ser2netweb 3.2.0"; echo more'),
                             ("fails", 'echo "ser2netweb 3.2.0"; exit 3')):
            assert windows.installed_version(_program(tmp, name, script)) is None, name
        slow = _program(tmp, "slow", "exec sleep 30")
        with patched((windows, "VERSION_TIMEOUT_S", 0.3)):
            t0 = time.monotonic()
            assert windows.installed_version(slow) is None
            assert time.monotonic() - t0 < 15, "not waited for past its time"
    print("the installed exe's version (--version): the release it says, on its own code; "
          "none for a missing or another program, no release, a failure or no answer in "
          "time  OK")


def test_running_archive():
    with tempfile.TemporaryDirectory() as tmp:
        exe = os.path.join(tmp, "ser2netweb.exe")
        write(exe, OLD)
        other = os.path.join(tmp, "other.exe")
        write(other, OLD)
        reader = SimpleNamespace(_filename=exe, extract=lambda name: None)
        module = types.ModuleType("pyimod02_importers")
        module.pyz_archive = reader
        kept = sys.modules.get("pyimod02_importers")
        sys.modules["pyimod02_importers"] = module
        try:
            assert windows.running_archive(exe) is reader
            assert windows.running_archive(os.path.join(tmp, ".", "ser2netweb.exe")) is reader
            assert windows.running_archive(other) is None, "not the file it reads from"
            reader._filename = 7
            assert windows.running_archive(exe) is None, "a reader of another kind"
            reader._filename = exe
            reader.extract = "not callable"
            assert windows.running_archive(exe) is None
            del module.pyz_archive
            assert windows.running_archive(exe) is None, "a PyInstaller that works otherwise"
        finally:
            if kept is None:
                sys.modules.pop("pyimod02_importers", None)
            else:
                sys.modules["pyimod02_importers"] = kept
    print("PyInstaller's reader of the running exe: only one that reads that very file by "
          "its path  OK")


@contextlib.contextmanager
def by_hand():
    """An exe run by hand (version 3.2.0) in a temporary folder, with 3.3.0 staged in its
    data folder, made the process under test. Yields (exe, data, staged, asset, reader)."""
    work = tempfile.mkdtemp(prefix="s2n_byhand_")
    exe = os.path.join(work, "tools", "ser2netweb.exe")
    data = os.path.join(work, "tools", "data")
    write(exe, OLD)
    staged, asset = stage(data)
    reader = SimpleNamespace(_filename=exe, extract=lambda name: None)
    kept_env = os.environ.get("_PYI_ARCHIVE_FILE")
    try:
        with patched((windows, "_windows", lambda: True), (windows, "_frozen", lambda: True),
                     (windows, "_executable", lambda: exe), (windows, "__version__", "3.2.0"),
                     (windows.layout, "kind", lambda: windows.layout.STANDALONE),
                     (windows, "running_archive", lambda path: reader if path == exe else None),
                     (windows, "REPLACE_RETRY_S", 0.05),
                     (windows, "_sleep", lambda s: time.sleep(0.25))):
            yield exe, data, staged, asset, reader
    finally:
        windows._replaced.clear()
        if kept_env is None:
            os.environ.pop("_PYI_ARCHIVE_FILE", None)
        else:
            os.environ["_PYI_ARCHIVE_FILE"] = kept_env
        shutil.rmtree(work, ignore_errors=True)


def test_swap_keeps_old():
    """The exe it replaced can't become .previous (a folder is in that place): it stays as
    .old, and the running process reads its modules from there."""
    with by_hand() as (exe, _data, staged, asset, reader):
        previous = exe + winservice.PREVIOUS_SUFFIX
        os.mkdir(previous)
        write(os.path.join(previous, "someone's.txt"), b"x")
        os.environ["_PYI_ARCHIVE_FILE"] = exe
        got = windows.swap_running_exe(staged, asset["sha256"], asset["size"], exe=exe,
                                       reader=reader)
        assert got == exe + ".old", got
        assert read(exe) == NEW and read(exe + ".old") == OLD
        assert os.path.isdir(previous) and os.listdir(previous) == ["someone's.txt"]
        assert reader._filename == exe + ".old"
        assert os.environ["_PYI_ARCHIVE_FILE"] == exe + ".old"
        assert not os.path.exists(exe + ".new")
    print("an exe run by hand whose .previous can't be replaced: the replaced exe stays as "
          ".old and the process reads from there  OK")


# ---------------------------------------------------------------- --apply-update's troubles
def test_apply_update_troubles():
    # a service name winservice refuses: nothing touched, said in outcome.json
    with machine() as m:
        _path, asset = m.staged()
        request = ask(m.data, asset, service="bad name")
        code, out = m.apply("bad name")
        outcome = m.outcome()
        assert code == 1 and outcome["state"] == install.FAILED, (out, outcome)
        assert outcome["id"] == request["id"]
        assert "not installed, nothing was changed" in outcome["detail"] and \
            "Service name" in outcome["detail"], outcome
        assert not m.calls and m.running and read(m.exe) == OLD
    # the check of the new version raises: taken for a failure, rolled back
    with machine() as m:
        def broken(*a, **k):
            raise RuntimeError("the clock broke")
        with patched((windows, "wait_healthy", broken)):
            code, outcome, log = update(m, reports(True))
        assert code == 1 and outcome["state"] == install.ROLLED_BACK, outcome
        assert "the new version could not be checked (RuntimeError: the clock broke)" in \
            outcome["detail"], outcome
        assert read(m.exe) == OLD and m.running and not m.events
        assert "putting the previous version back" in log
    # the exe it replaced can't be kept: installed all the same, without a kept copy
    with machine() as m:
        write(m.exe + ".previous", OLDER)

        def cant_keep(name):
            raise winservice.ServiceError("Keeping the previous exe failed: in use")
        with patched((winservice, "keep_previous", cant_keep)):
            code, outcome, log = update(m, reports(True))
        assert code == 0 and outcome["state"] == install.INSTALLED, outcome
        assert outcome["detail"] == "ser2netweb 3.3.0 runs", outcome
        assert "note: Keeping the previous exe failed: in use" in log, log
        assert read(m.exe) == NEW and read(m.exe + ".old") == OLD
        assert read(m.exe + ".previous") == OLDER
    # the previous version can't be put back (the SCM can't be asked): failed, event log
    with machine() as m:
        def cant_restore(name):
            raise winservice.ServiceError("The service manager can't be opened")
        with patched((winservice, "restore_previous", cant_restore)):
            code, outcome, _log = update(m, reports(["mapping m1 does not run"]))
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert "reports that it does not run as before: mapping m1 does not run; The " \
            "service manager can't be opened" in outcome["detail"], outcome
        assert len(m.events) == 1 and m.events[0][0] == m.name
        assert "failed, and the service does not run" in m.events[0][1], m.events
    # an error nobody foresaw: outcome.json says so, the lock is given back
    with machine() as m:
        def odd(*a, **k):
            raise ValueError("an odd registry value")
        with patched((winservice, "upgrade_exe", odd)):
            code, outcome, log = update(m, reports(True))
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert outcome["detail"] == ("the installer stopped on an error: ValueError: an odd "
                                     "registry value"), outcome
        assert "failed: the installer stopped on an error" in log
        assert read(m.exe) == OLD and lock_is_free(m.data)
    print("--apply-update's troubles: a refused service name (nothing touched), a check that "
          "raises (rolled back), no kept copy (installed), no way back (failed, event log), an "
          "unforeseen error (failed, said)  OK")


def test_outcome_written_again():
    with tempfile.TemporaryDirectory() as data:
        os.makedirs(install.updates_dir(data))
        request = install.new_request("3.3.0", {"key": "windows-x64", "name": ASSET_NAME,
                                                "sha256": "a" * 64, "size": 1}, "admin",
                                      running="3.2.0", service="line2")
        real = windows.write_json
        fails, naps, said = [2], [], []

        def busy(path, doc, **kw):
            if fails[0] > 0:
                fails[0] -= 1
                raise PermissionError(13, "The process cannot access the file", path)
            return real(path, doc, **kw)
        with patched((windows, "write_json", busy), (windows, "_sleep", naps.append)):
            windows._write_outcome(data, request, install.ROLLED_BACK, "back", said.append)
            got = install.read_outcome(data, request["id"])
            assert got is not None and got["state"] == install.ROLLED_BACK, got
            assert naps == [0.25, 0.25] and said == [], (naps, said)
            # refused every time: 20 tries, then said in the log (nothing raised)
            install.remove(install.file_path(data, install.OUTCOME_FILE))
            fails[0], naps[:] = 100, []
            windows._write_outcome(data, request, install.FAILED, "x", said.append)
            assert len(naps) == 19 and fails[0] == 80, (naps, fails)
            assert said == ["outcome.json could not be written: The process cannot access "
                            "the file"], said
            assert install.read_json(install.file_path(data, install.OUTCOME_FILE)) is None
    print("outcome.json is tried again while Windows refuses it (20 times, then said in the "
          "log)  OK")


def test_service_not_asked():
    """The new version reported no problem, but whether the service runs can't be asked."""
    with tempfile.TemporaryDirectory() as data:
        os.makedirs(install.updates_dir(data))
        request = install.new_request("3.3.0", {"key": "windows-x64", "name": ASSET_NAME,
                                                "sha256": "a" * 64, "size": 1}, "admin",
                                      running="3.2.0", service="line2")
        install.write_json(install.file_path(data, install.RESULT_FILE),
                           install.new_result(request["id"], "3.3.0", []))
        asked = []

        def cant(name):
            asked.append(name)
            raise winservice.ServiceError("The service manager can't be opened")
        with patched((winservice, "service_running", cant)):
            why = windows.wait_healthy(data, request, "line2", timeout=0)
        assert asked == ["line2"]
        assert why == "ser2netweb 3.3.0 reported no problem, but the service does not run", why
    print("a service that can't be asked whether it runs is not taken for a running one  OK")


# ---------------------------------------------------------------- the hand-over files
def test_handover_files():
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(install.updates_dir(tmp))
        path = install.file_path(tmp, install.PENDING_FILE)
        # a device is no file of an update (and is not read as one)
        assert install.read_json(os.devnull) is None
        # a read that fails: none, nothing raised
        install.write_json(path, {"id": "x"})
        real_read = os.read

        def broken(fd, n):
            raise OSError(errno.EIO, "Input/output error")
        os.read = broken
        try:
            assert install.read_json(path) is None
        finally:
            os.read = real_read
        assert install.read_json(path) == {"format": 1, "id": "x"}
        # a value JSON can't write: raised, the file as it was, no temporary file left
        try:
            install.write_json(path, {"id": object()})
        except TypeError:
            pass
        else:
            raise AssertionError("wrote what JSON can't")
        assert install.read_json(path) == {"format": 1, "id": "x"}
        assert os.listdir(install.updates_dir(tmp)) == ["pending.json"]
        # a disk that is full, and a temporary file that can't be removed after: the error
        # raised is the write's, not the clean-up's
        real_fsync, real_remove, tried = os.fsync, os.remove, []

        def full(fd):
            raise OSError(errno.ENOSPC, "No space left on device")

        def cant_remove(name):
            if name.endswith(".tmp"):
                tried.append(name)
                raise PermissionError(13, "Access is denied", name)
            return real_remove(name)
        os.fsync, os.remove = full, cant_remove
        try:
            install.write_json(path, {"id": "y"})
        except OSError as e:
            assert e.errno == errno.ENOSPC, e
        else:
            raise AssertionError("a failed write passed")
        finally:
            os.fsync, os.remove = real_fsync, real_remove
        assert len(tried) == 1 and os.path.dirname(tried[0]) == install.updates_dir(tmp)
        assert install.read_json(path) == {"format": 1, "id": "x"}
        os.remove(tried[0])
        assert os.listdir(install.updates_dir(tmp)) == ["pending.json"]
        # whose it becomes (root's installer writes as the service account): POSIX only
        if hasattr(os, "fchown"):
            install.write_json(path, {"id": "z"}, owner=(os.getuid(), os.getgid()))
            st = os.stat(path)
            assert (st.st_uid, st.st_gid) == (os.getuid(), os.getgid())
            assert install.read_json(path)["id"] == "z"
    print("the hand-over files: a device is none, a failed read is none, a write that fails "
          "leaves the file as it was and no temporary file; the owner given  OK")


def test_busy_retry_on_windows():
    """_while_busy as Windows needs it (a sharing violation for a moment), with a stand-in
    for sys.platform: tried again until BUSY_RETRY_S, then raised; elsewhere at once."""
    tries = []

    def busy_for(n):
        def op(arg):
            tries.append(arg)
            if len(tries) <= n:
                raise PermissionError(13, "being used by another process")
            return f"done {arg}"
        return op
    with patched((install, "sys", _Platform("win32")), (install, "BUSY_RETRY_S", 5.0)):
        assert install._while_busy(busy_for(3), "a") == "done a" and len(tries) == 4
    tries.clear()
    with patched((install, "sys", _Platform("win32")), (install, "BUSY_RETRY_S", 0.1)):
        t0 = time.monotonic()
        try:
            install._while_busy(busy_for(10 ** 6), "b")
        except PermissionError:
            pass
        else:
            raise AssertionError("not given up")
        assert 0.09 <= time.monotonic() - t0 < 5 and len(tries) >= 2, len(tries)
    tries.clear()
    with patched((install, "sys", _Platform("linux"))):
        try:
            install._while_busy(busy_for(1), "c")
        except PermissionError:
            pass
        else:
            raise AssertionError("tried again where a refusal is the file's permissions")
        assert tries == ["c"]
    # other errors are never tried again
    tries.clear()

    def missing(arg):
        tries.append(arg)
        raise FileNotFoundError(2, "No such file")
    with patched((install, "sys", _Platform("win32"))):
        try:
            install._while_busy(missing, "d")
        except FileNotFoundError:
            pass
        assert tries == ["d"]
    print("a sharing violation is tried again on Windows until BUSY_RETRY_S (then raised), at "
          "once elsewhere; other errors never  OK")


def test_dispatch():
    state = SimpleNamespace(service_name="line2")
    # the platform's installer can't be imported (a build without it): it says so
    name = "ser2netweb.updates.install.windows"
    kept = sys.modules.get(name)
    sys.modules[name] = None   # (import raises ImportError)
    delattr(install, "windows")
    try:
        got = install.installer_for(state, kind=layout.STANDALONE, platform="win32")
        assert isinstance(got, install.Unavailable), got
        assert got.available() == (False, "this build cannot install an update by itself")
        refused(lambda: got.begin("data", {}), "this build cannot install an update by itself")
    finally:
        sys.modules[name] = kept
        install.windows = windows
    assert install.installer_for(state, kind=layout.STANDALONE, platform="win32").kind == \
        install.WINDOWS_SERVICE
    # --apply-update: Windows' installer with the service's name; none elsewhere
    seen = []
    with patched((install, "sys", _Platform("win32")),
                 (windows, "apply_update", lambda d, s: seen.append((d, s)) or 0)):
        assert install.apply_update("data", "line2") == 0 and seen == [("data", "line2")]
    with patched((install, "sys", _Platform("darwin"))), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        assert install.apply_update("data") == 1
    assert "--apply-update is not available on darwin" in err.getvalue(), err.getvalue()
    print("installer_for: a platform's installer that can't be imported is unavailable, said; "
          "--apply-update: Windows' with the service's name, none on other systems  OK")


def test_this_process():
    assert windows._frozen() is bool(getattr(sys, "frozen", False))
    had = hasattr(sys, "frozen")
    kept = getattr(sys, "frozen", None)
    sys.frozen = True
    try:
        assert windows._frozen() is True, "a PyInstaller build"
    finally:
        if had:
            sys.frozen = kept
        else:
            del sys.frozen
    assert windows._executable() == os.path.abspath(sys.executable)
    job = windows.in_job()
    if sys.platform == "win32":
        assert job in (True, False, None), job
    else:
        assert job is None, "not known off Windows"
    print("this process: frozen only as a PyInstaller build, its exe's absolute path; in a job "
          "object: asked on Windows only  OK")


def main():
    test_staged_small_files()
    test_lock_on_windows()
    test_lock_file_unusable()
    test_installed_version()
    test_running_archive()
    test_swap_keeps_old()
    test_apply_update_troubles()
    test_outcome_written_again()
    test_service_not_asked()
    test_handover_files()
    test_busy_retry_on_windows()
    test_dispatch()
    test_this_process()
    print("\nPASS: a Windows update's edge cases, the hand-over files' platform rules")


if __name__ == "__main__":
    main()
