"""A Windows service, and an exe run by hand, install a staged release themselves
(ser2netweb/updates/install/windows.py, with winservice.upgrade_exe / restore_previous).

Portable part (any OS; a stand-in Service Control Manager, test_windows_service.FakeSCM,
and a stand-in for who may change which file):
  * the installer's command line, its environment (nothing of PyInstaller's launcher, no
    SER2NETWEB_LIB_OVERRIDE) and how it is started: detached, a process group of its own,
    out of the service's job object (inside it where the job refuses that), no handle of
    the service's, the system folder as its working directory;
  * a staged release is refused unless staged.json, the manifest, SHA256SUMS and the file
    agree, and it is verified or approved; one update at a time (the lock);
  * every refusal of --apply-update leaves the service untouched and says why in
    outcome.json: not the staged file, another version, a place another account can change
    (the data folder, a folder above it, the staged files, the program folder; permissions
    that can't be read), no such service, another program's, another exe, another data
    folder, not newer than the installed version whatever request.json says;
  * the update: the service stopped, the exe replaced, started, the new version's result
    awaited; installed (the replaced exe kept as .previous, the one kept before gone only
    now); rolled back when the new exe does not start, its copy is not the release's file,
    it reports a problem, reports nothing, or stops; failed when the previous version can't
    be started again (also in the event log);
  * an exe run by hand: the running file renamed, the new one in its place, the process
    that still runs pointed at the renamed file; why not, when it can't.

Windows part, with the built exe (the CI job 'build windows'; SER2NETWEB_STANDALONE_BIN
and SER2NETWEB_STANDALONE_NEXT_BIN, the same program built with a higher version by
`python tests/updates/test_update_windows.py --build-next DIR`):
  * the exe run by hand replaces itself and keeps running, the next start is the new
    version with the same data;
  * SER2NETWEB_SERVICE_TESTS=1, as Administrator: a service installed from the exe is
    updated through its REST API (POST /api/v1/updates/install with an admin token), from
    a folder that holds the "next" release: ser2netweb stages it, keeps config.json in
    backups/, hands it over and starts the staged exe as its installer; a "next" that does
    not start, one whose check of itself finds a problem, and one that reports nothing are
    rolled back, and the old version runs again; then the update that works, by the mode
    auto (the window any time, the folder's release compared with the stand-in for GitHub
    that the shim names): installed by itself, with no install call, as "auto".
Both run test code inside the real exe through a module that SER2NETWEB_LIB_OVERRIDE puts
first on its path (SHIM below): by hand it calls the installer (ser2netweb's flow hands the
release over at a restart there); in the service it makes the "next" version fail to start,
or its check of itself find a problem or write no result, when the test asks for that.
RESULT_BY (SER2NETWEB_UPDATE_RESULT_BY) says who writes the new version's result.json:
"app" (the default: its own check of itself, ser2netweb/updates/selfcheck.py) or "test"
(this file; the new version then writes none).

Run: python3 tests/updates/test_update_windows.py
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub
from tests._server import ROOT, Browser, free_port
from tests.packaging.test_windows_service import FakeSCM, fake_windows

from ser2netweb import __version__, envvars, winservice
from ser2netweb.updates import install
from ser2netweb.updates import manifest as manifests
from ser2netweb.updates.install import windows
from ser2netweb.updates.version import newer
from ser2netweb.web.auth import hash_password, hash_token

WINDOWS = os.name == "nt"
ASSET_NAME = "ser2netweb-windows-x64.exe"
NEW, OLD, OLDER = b"MZ the new build " * 64, b"MZ the build that runs " * 64, b"MZ the one before"
# who writes result.json in the tests with the real exe: "app" or "test" (see above)
RESULT_BY = envvars.get("SER2NETWEB_UPDATE_RESULT_BY", "app")
ADMIN_TOKEN = "s2n_admin_token_of_the_windows_update_test"


def read(path, mode="rb"):
    with open(path, mode) as fh:
        return fh.read()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def stage(data_dir, version="3.3.0", content=NEW, state="available", approved="",
          min_from="3.0.0"):
    """A release staged as ser2netweb's stage step leaves it: the file, the release's
    manifest and SHA256SUMS, staged.json. Returns (the staged exe, its asset entry)."""
    folder = install.staged_dir(data_dir, version)
    path = os.path.join(folder, ASSET_NAME)
    write(path, content)
    asset = {"key": "windows-x64", "name": ASSET_NAME,
             "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    raw = manifests.dumps({
        "format": 1, "version": version, "tag": f"v{version}", "date": "2026-12-04",
        "notes_url": f"https://github.com/haliskilic/ser2netweb/releases/tag/v{version}",
        "min_from": min_from,
        "assets": {"windows-x64": {k: asset[k] for k in ("name", "sha256", "size")}}})
    write(os.path.join(folder, "update-manifest.json"), raw)
    write(os.path.join(folder, "SHA256SUMS"),
          (f"{asset['sha256']}  {ASSET_NAME}\n"
           f"{hashlib.sha256(raw).hexdigest()}  update-manifest.json\n").encode())
    install.write_json(os.path.join(folder, install.STAGED_FILE), {
        "version": version, "asset": asset, "source": {"kind": "folder", "where": "mirror"},
        "verification": {}, "state": state, "approved_by": approved, "staged_at": time.time()})
    return path, asset


def ask(data_dir, asset, version="3.3.0", running="3.2.0", service="line2"):
    """request.json and pending.json, as ser2netweb writes them before it calls begin()."""
    request = install.new_request(version, asset, "admin", running=running, service=service)
    install.write_json(install.file_path(data_dir, install.REQUEST_FILE), request)
    kind = install.WINDOWS_SERVICE if service else install.WINDOWS_EXE
    install.write_json(install.file_path(data_dir, install.PENDING_FILE),
                       install.new_pending(request, kind, {}))
    return request


class Scm(FakeSCM):
    """FakeSCM whose service, once it runs, does what `on_start(scm, svc)` says: the
    stand-in for the version that is in the exe's place. `ran`: the exe that was in place
    at each start."""
    on_start = machine = None

    def StartServiceW(self, svc, *a):  # Win32 name
        if self.machine is not None:
            self.ran.append(read(self.machine.exe) if os.path.exists(self.machine.exe) else None)
        done = super().StartServiceW(svc, *a)
        if self.state(svc)["running"] and self.on_start is not None:
            self.on_start(self, svc)
        return done


class Machine:
    """A stand-in Windows for one test: %ProgramFiles% and %ProgramData% in a temporary
    folder, the service `name` installed from the exe (OLD, version `installed`) with its
    data folder, FakeSCM, and who may change which path (`writable`, `renamable`: path ->
    account names, None for permissions that can't be read). The process under test is
    the service (the installed exe, version `installed`) until staged() makes it the staged
    exe (version `own`), which --apply-update is run by; as_service() goes back."""

    def __init__(self, name="line2", installed="3.2.0", own="3.3.0"):
        w = winservice
        self.work = tempfile.mkdtemp(prefix="s2n_upd_")
        self.name, self.installed, self.own = name, installed, own
        self._env = {k: os.environ.get(k) for k in ("ProgramFiles", "ProgramData")}
        os.environ["ProgramFiles"] = os.path.join(self.work, "Program Files")
        os.environ["ProgramData"] = os.path.join(self.work, "ProgramData")
        self.exe = w.installed_exe_path(name)
        self.data = w.default_service_data_dir(name)
        write(self.exe, OLD)
        os.makedirs(install.updates_dir(self.data))
        self.cmd = w.service_command(name, self.data, frozen=True, executable=self.exe)
        self.calls, self.events, self.started = [], [], []
        self.scm = Scm(self.calls, existing_cmd=self.cmd, name=name)
        self.scm.machine, self.scm.ran = self, []
        self._undo = fake_windows(self.scm, self.cmd, self.calls)
        self.writable, self.renamable = {}, {}
        self.runs = self.exe
        self._saved = [(obj, attr, getattr(obj, attr)) for obj, attr in (
            (w, "writable_by_non_admins"), (w, "report_event"), (w, "_place_exe"),
            (w, "service_running"), (shutil, "copyfile"), (windows, "_windows"),
            (windows, "_frozen"), (windows, "_executable"), (windows, "installed_version"),
            (windows, "__version__"), (windows, "HEALTH_TIMEOUT_S"), (windows, "POLL_S"),
            (windows, "_popen"), (sys, "executable"))]
        w.writable_by_non_admins = self._who
        w.report_event = lambda source, text: self.events.append((source, text)) or True
        windows._windows = windows._frozen = lambda: True
        windows._executable = lambda: self.runs
        windows.installed_version = lambda exe: self.installed
        windows.__version__ = installed
        windows.HEALTH_TIMEOUT_S, windows.POLL_S = 0.4, 0.02
        windows._popen = lambda cmd, **kw: (self.started.append((cmd, kw))
                                            or SimpleNamespace(pid=4242))

    def _who(self, path, rights=winservice.DANGEROUS_RIGHTS):
        if not os.path.lexists(path):
            return None
        table = self.renamable if rights == winservice.RENAME_RIGHTS else self.writable
        return table.get(os.path.abspath(path), [])

    def staged(self, **kw):
        """Stage a release and make its exe the process under test (--apply-update)."""
        path, asset = stage(self.data, **kw)
        self.runs = sys.executable = path   # (winservice._place_exe copies sys.executable)
        windows.__version__ = self.own
        return path, asset

    def as_service(self):
        self.runs, windows.__version__ = self.exe, self.installed

    def apply(self, name=None):
        """Run the installer: (its exit code, what it printed)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = windows.apply_update(self.data, self.name if name is None else name)
        return code, out.getvalue()

    def outcome(self):
        return install.read_json(install.file_path(self.data, install.OUTCOME_FILE))

    def log(self):
        return read(os.path.join(install.updates_dir(self.data), windows.LOG_NAME), "r")

    @property
    def running(self):
        return self.scm.services.get(self.name, {}).get("running")   # (None: no such service)

    def close(self):
        with contextlib.suppress(OSError):   # (a test made it read-only)
            os.chmod(os.path.dirname(self.exe), 0o700)
        self._undo()
        for obj, attr, value in self._saved:
            setattr(obj, attr, value)
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.work, ignore_errors=True)


@contextlib.contextmanager
def machine(**kw):
    m = Machine(**kw)
    try:
        yield m
    finally:
        m.close()


def lock_is_free(data_dir):
    """Nobody holds the lock of this data folder's updates (taken and given back)."""
    fd = windows.take_lock(data_dir)
    windows.release_lock(fd)
    return fd is not None


def refused(fn, *words):
    try:
        fn()
    except install.InstallError as e:
        for word in words:
            assert word in str(e), (word, str(e))
        return str(e)
    raise AssertionError(f"accepted; expected a refusal that says {words}")


# ---------------------------------------------------------------- how the installer starts
def test_command_and_environment():
    data = os.path.abspath(os.path.join("srv", "data dir"))
    exe = os.path.join(data, "updates", "staged", "3.3.0", ASSET_NAME)
    assert windows.command(exe, os.path.join("srv", "data dir"), "ser2netweb") == [
        exe, "--apply-update", "--data-dir", data]
    assert windows.command(exe, data, "line2") == [
        exe, "--apply-update", "--data-dir", data, "--service-name", "line2"]
    # the command line reaches the installer as the hidden option reads it
    from ser2netweb import cli
    args = cli.parse_args(windows.command(exe, data, "line2")[1:])
    assert (args.apply_update, args.data_dir, args.service_name) == (True, data, "line2")
    assert cli.parse_args(windows.command(exe, data, "ser2netweb")[1:]).service_name == "ser2netweb"

    env = windows.clean_environment({
        "PATH": "p", "TEMP": "t", "_PYI_ARCHIVE_FILE": "x.exe", "_PYI_APPLICATION_HOME_DIR": "m",
        "_PYI_PARENT_PROCESS_LEVEL": "1", "_MEIPASS2": "old", "SER2NETWEB_LIB_OVERRIDE": "o",
        "SER2NET_LIB_OVERRIDE": "o", "SER2NETWEB_BIND_IP": "127.0.0.1"})
    assert env == {"PATH": "p", "TEMP": "t", "SER2NETWEB_BIND_IP": "127.0.0.1",
                   "PYINSTALLER_RESET_ENVIRONMENT": "1"}, env
    print("the installer's command line (the default service needs no name) and its "
          "environment: nothing of the launcher's, no library override  OK")


def test_detached_start():
    seen = []
    kept = windows._popen
    try:
        windows._popen = lambda cmd, **kw: seen.append((cmd, kw)) or SimpleNamespace(pid=77)
        assert windows.start_detached(["x.exe", "--apply-update"]) == 77
        cmd, kw = seen[0]
        assert cmd == ["x.exe", "--apply-update"]
        flags = kw["creationflags"]
        assert flags == 0x00000008 | 0x00000200 | 0x01000000, hex(flags)  # detached, group, breakaway
        assert kw["stdin"] == kw["stdout"] == kw["stderr"] == subprocess.DEVNULL
        assert kw["close_fds"] is True, "the service's handles must not go along"
        assert kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        assert not any(k.startswith("_PYI_") for k in kw["env"])
        assert kw["cwd"] == windows._neutral_dir()

        # in a job object that keeps its processes: started inside it
        seen.clear()

        def in_a_job(cmd, **kw):
            seen.append(kw["creationflags"])
            if kw["creationflags"] & windows.CREATE_BREAKAWAY_FROM_JOB:
                raise PermissionError(13, "Access is denied")
            return SimpleNamespace(pid=78)
        windows._popen = in_a_job
        assert windows.start_detached(["x.exe"]) == 78
        assert seen == [0x01000208, 0x00000208], [hex(f) for f in seen]

        def missing(cmd, **kw):
            raise FileNotFoundError(2, "The system cannot find the file specified")
        windows._popen = missing
        refused(lambda: windows.start_detached(["gone.exe"]), "could not be started", "gone.exe")
    finally:
        windows._popen = kept
    print("the installer is started detached, in its own process group, out of the "
          "service's job (inside it when the job refuses), with no handle of the service's "
          " OK")


def test_installer_kinds():
    by_hand, service = windows.installer(""), windows.installer("line2")
    assert (by_hand.kind, by_hand.restarts) == ("windows-exe", False)
    assert (service.kind, service.restarts, service.service_name) == (
        "windows-service", True, "line2")
    assert isinstance(by_hand, install.Installer) and isinstance(service, install.Installer)
    if not WINDOWS:
        for one in (by_hand, service):
            ok, why = one.available()
            assert not ok and "Windows only" in why, why
            refused(lambda one=one: one.begin("data", install.new_request(
                "9.9.9", {"key": "windows-x64", "name": ASSET_NAME, "sha256": "0" * 64,
                          "size": 1}, "admin", running=__version__)), "Windows only")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            assert windows.apply_update("data", "ser2netweb") == 1
        assert "the installer of a Windows service" in said.getvalue()
    with machine() as m:
        windows._frozen = lambda: False
        for one in (windows.installer(""), windows.installer(m.name)):
            ok, why = one.available()
            assert not ok and "only the standalone exe" in why, why
        code, out = m.apply()
        assert code == 1 and m.outcome() is None and "standalone exe" in out, out
        assert not os.path.exists(os.path.join(install.updates_dir(m.data), windows.LOG_NAME))
    print("installer(''): windows-exe, no restart; installer(name): windows-service, "
          "restarts; neither off Windows or from a source checkout  OK")


# ---------------------------------------------------------------- the staged release
def test_staged_release_checked():
    with tempfile.TemporaryDirectory() as data:
        path, asset = stage(data)
        request = install.new_request("3.3.0", asset, "admin", running="3.2.0")
        assert windows.staged_exe(data, request) == path
        assert windows.verify_staged(data, request, path).version == "3.3.0"
        folder = os.path.dirname(path)

        def again(**kw):
            shutil.rmtree(os.path.join(data, "updates"))
            return stage(data, **kw)

        # the request asks for another platform's file, or by a name that is a path
        other = dict(request, asset=dict(asset, key="linux-x64"))
        refused(lambda: windows.staged_exe(data, other), "linux-x64", "windows-x64")
        for name in ("..\\evil.exe", "sub/evil.exe", ".hidden.exe", ""):
            refused(lambda name=name: windows.staged_exe(
                data, dict(request, asset=dict(asset, name=name))), "not a file name")
        refused(lambda: windows.staged_exe(data, dict(request, version="3.3")), "X.Y.Z")

        # the file is not the one the release names
        write(path, NEW[:-1] + b"!")
        refused(lambda: windows.verify_staged(data, request, path), "is not the file of the "
                "release", asset["sha256"])
        write(path, NEW + b"more")
        refused(lambda: windows.verify_staged(data, request, path), "is not the file")
        os.remove(path)
        refused(lambda: windows.verify_staged(data, request, path), ASSET_NAME)
        if os.name == "posix":   # a link in the file's place is not followed
            write(os.path.join(data, "elsewhere.exe"), NEW)
            os.symlink(os.path.join(data, "elsewhere.exe"), path)
            refused(lambda: windows.verify_staged(data, request, path), "is not a file")
            os.remove(path)

        # staged.json: missing, another version, another file, not verified
        again()
        os.remove(os.path.join(folder, install.STAGED_FILE))
        refused(lambda: windows.verify_staged(data, request, path), "is not staged")
        again()
        staged = install.read_json(os.path.join(folder, install.STAGED_FILE))
        for change in ({"version": "3.3.1"}, {"asset": dict(asset, sha256="f" * 64)},
                       {"asset": dict(asset, size=asset["size"] + 1)},
                       {"asset": dict(asset, key="linux-x64")}, {"asset": "x"}):
            install.write_json(os.path.join(folder, install.STAGED_FILE), {**staged, **change})
            refused(lambda: windows.verify_staged(data, request, path), "names another file")
        for state, approved, fine in (("unverified", "", False), ("unverified", "  ", False),
                                      ("rejected", "admin", False), ("", "admin", False),
                                      ("unverified", "admin", True), ("available", "", True)):
            install.write_json(os.path.join(folder, install.STAGED_FILE),
                               {**staged, "state": state, "approved_by": approved})
            if fine:
                windows.verify_staged(data, request, path)
            else:
                refused(lambda: windows.verify_staged(data, request, path),
                        "not verified", "no admin approved")

        # the manifest and SHA256SUMS: for another release, another file, not agreeing
        _p, bigger = again(content=NEW + b"x")
        refused(lambda: windows.verify_staged(data, request, path), "names another file")
        again()
        write(os.path.join(folder, "update-manifest.json"), b"{}")
        refused(lambda: windows.verify_staged(data, request, path), "can't be used")
        again()
        sums = read(os.path.join(folder, "SHA256SUMS")).replace(asset["sha256"].encode(), b"0" * 64)
        write(os.path.join(folder, "SHA256SUMS"), sums)
        refused(lambda: windows.verify_staged(data, request, path), "don't agree", "sums-differ")
        os.remove(os.path.join(folder, "SHA256SUMS"))
        refused(lambda: windows.verify_staged(data, request, path), "SHA256SUMS")
        again()
        windows.verify_staged(data, request, path)
    print("a staged release: the request's file by a plain name; staged.json, the manifest, "
          "SHA256SUMS and the file must agree, verified or approved by an admin  OK")


def test_one_update_at_a_time():
    with machine() as m:
        first = windows.take_lock(m.data)
        assert isinstance(first, int)
        assert windows.take_lock(m.data) is None, "a second holder"
        # a second installer does nothing: no outcome, the request stays, the service too
        _path, asset = m.staged()
        ask(m.data, asset)
        code, out = m.apply()
        assert code == 1 and "another update is being installed" in out, out
        assert m.outcome() is None and not m.calls and m.running
        assert os.path.exists(install.file_path(m.data, install.REQUEST_FILE))
        # nor does the service start one
        m.as_service()
        request = install.read_json(install.file_path(m.data, install.REQUEST_FILE))
        refused(lambda: windows.installer(m.name).begin(m.data, request), "another update")
        assert not m.started
        windows.release_lock(first)
        again = windows.take_lock(m.data)
        assert isinstance(again, int)
        windows.release_lock(again)
        windows.release_lock(None)
    print("one update at a time: while the lock is held a second installer does nothing "
          "and the service starts none  OK")


# ---------------------------------------------------------------- the service starts it
def test_service_begins():
    with machine() as m:
        path, asset = stage(m.data)
        request = ask(m.data, asset)
        service = windows.installer(m.name)
        assert service.available() == (True, "")
        service.begin(m.data, request)
        assert len(m.started) == 1
        cmd, kw = m.started[0]
        assert cmd == [path, "--apply-update", "--data-dir", m.data, "--service-name", m.name]
        assert kw["creationflags"] & windows.DETACHED_PROCESS
        assert not m.calls, "begin() itself neither stops nor changes the service"
        assert os.path.exists(install.file_path(m.data, install.REQUEST_FILE))
        assert lock_is_free(m.data), "the lock is the installer's to take"

        def begin(req=request, data=None):
            windows.installer(m.name).begin(m.data if data is None else data, req)

        # not a request; for another service; not newer than the running version
        refused(lambda: begin({"format": 1}), "not a request")
        refused(lambda: begin(dict(request, service="other")), "for the service 'other'")
        for version in ("3.2.0", "3.1.9", "0.0.1"):
            stage(m.data, version=version)
            refused(lambda v=version: begin(dict(request, version=v)), "not a release newer")
        refused(lambda: begin(data=os.path.join(m.work, "elsewhere")), "keeps its data in")
        # the staged file changed since it was verified
        write(path, OLD)
        refused(begin, "is not the file of the release")
        write(path, NEW)
        # another account can change the staged files, or it can't be told
        folder = os.path.dirname(path)
        for unsafe in (path, folder, os.path.dirname(folder),
                       os.path.join(folder, install.STAGED_FILE)):
            m.writable = {unsafe: ["PC\\user"]}
            refused(begin, "accounts other than SYSTEM and Administrators can change",
                    unsafe, "PC\\user")
            m.writable = {unsafe: None}
            refused(begin, unsafe, "permissions can't be read")
        m.writable = {}
        if os.name == "posix" and os.geteuid() != 0:   # the program folder can't be written
            windows._probed.clear()                    # (what a probe found is kept a minute)
            os.chmod(os.path.dirname(m.exe), 0o500)
            refused(begin, "the service's account can't write", os.path.dirname(m.exe))
            os.chmod(os.path.dirname(m.exe), 0o700)
            windows._probed.clear()
        assert len(m.started) == 1, "nothing was started for a refused request"

        # why a service can't update itself: its folders, its exe, its registration
        for unsafe in (m.exe, os.path.dirname(m.exe), m.data, install.updates_dir(m.data)):
            m.writable = {unsafe: ["BUILTIN\\Users"]}
            ok, why = service.available()
            assert not ok and unsafe in why and "BUILTIN\\Users" in why, why
        m.writable = {}
        above = os.path.dirname(m.data)
        m.renamable = {above: ["PC\\user"]}
        ok, why = service.available()
        assert not ok and above in why and "which they can rename" in why, why
        m.renamable = {above: None}             # (not known above the folder: not counted)
        assert service.available() == (True, "")
        m.renamable = {}
        m.runs = os.path.join(m.work, "Downloads", ASSET_NAME)
        write(m.runs, OLD)
        ok, why = service.available()
        assert not ok and "does not run the copy --install-service keeps" in why, why
        m.runs = m.exe
        ok, why = windows.installer("nosuch").available()
        assert not ok and "There is no service named 'nosuch'" in why, why
        ok, why = windows.installer("bad name").available()
        assert not ok and "Service name" in why, why
        m.scm.services[m.name]["cmd"] = r'"C:\Tools\bridge.exe" -c x.yaml'
        ok, why = service.available()
        assert not ok and "doesn't run ser2netweb" in why, why
        assert len(m.started) == 1
    print("a service starts the staged exe as its installer, once the request, the staged "
          "files and who can change them were checked; available() says why it can't  OK")


# ---------------------------------------------------------------- --apply-update refuses
def test_apply_update_refuses():
    def case(words, prepare=None, name=None, state=install.FAILED, **kw):
        """One refusal: `prepare(m, path, asset)` breaks something; outcome.json says
        `words`, the service was never stopped and its exe is as it was."""
        with machine(**kw) as m:
            path, asset = m.staged()
            request = ask(m.data, asset)
            write(install.file_path(m.data, install.RESULT_FILE), b'{"format": 1, "id": "old"}')
            changed = prepare(m, path, asset) if prepare else None
            if isinstance(changed, dict):
                request = changed
            code, out = m.apply(name)
            outcome = m.outcome()
            assert code == 1 and outcome is not None, out
            assert outcome["state"] == state and outcome["id"] == request["id"], outcome
            assert (outcome["from"], outcome["to"]) == (request["from"], request["version"])
            for word in words:
                assert word in outcome["detail"], (word, outcome["detail"])
            assert "\n" not in outcome["detail"] and "nothing was changed" in outcome["detail"]
            assert not [c for c in m.calls if c[0] in ("stop", "start", "change")], m.calls
            assert m.running is not False and read(m.exe) == OLD
            assert not os.path.exists(m.exe + ".old")
            assert not os.path.exists(install.file_path(m.data, install.REQUEST_FILE)), \
                "the request is taken away"
            assert not os.path.exists(install.file_path(m.data, install.RESULT_FILE)), \
                "an earlier update's result is gone"
            assert request["id"] in m.log() and outcome["detail"] in m.log()
            assert lock_is_free(m.data), "the lock is free again"

    def rewrite(m, **change):
        path = install.file_path(m.data, install.REQUEST_FILE)
        request = {**install.read_json(path), **change}
        install.write_json(path, request)
        return request

    # who runs it, and for whom
    def another_file(m, path, asset):
        m.runs = m.exe
    case(["--apply-update is for the staged file"], another_file)

    def says_another_version(m, path, asset):
        # (staged as 3.3.1, and that release's file by its checksum: but it is 3.3.0)
        m.runs, _asset = stage(m.data, version="3.3.1")
        return rewrite(m, version="3.3.1")
    case(["this file is ser2netweb 3.3.0, the request asks for 3.3.1"], says_another_version)
    case(["for the service 'line2'", "'other'"], name="other")
    case(["for the service ''"], lambda m, path, asset: rewrite(m, service=""))

    # a place another account can change
    def unsafe(which, table="writable", who=("PC\\user",)):
        def prepare(m, path, asset):
            target = which(m, path)
            getattr(m, table)[target] = None if who is None else list(who)
            m.expect = target
        return prepare
    places = {
        "the data folder": lambda m, path: m.data,
        "its updates folder": lambda m, path: install.updates_dir(m.data),
        "the staged folder": lambda m, path: os.path.dirname(os.path.dirname(path)),
        "the version's folder": lambda m, path: os.path.dirname(path),
        "the staged exe": lambda m, path: path,
        "staged.json": lambda m, path: os.path.join(os.path.dirname(path), "staged.json"),
        "the manifest": lambda m, path: os.path.join(os.path.dirname(path), "update-manifest.json"),
        "SHA256SUMS": lambda m, path: os.path.join(os.path.dirname(path), "SHA256SUMS"),
        "the program folder": lambda m, path: os.path.dirname(m.exe),
        "the installed exe": lambda m, path: m.exe,
    }
    for what, which in places.items():
        try:
            case(["accounts other than SYSTEM and Administrators can change", "PC\\user"],
                 unsafe(which))
            case(["permissions can't be read"], unsafe(which, who=None))
        except AssertionError as e:
            raise AssertionError(f"{what}: {e}") from e
    case(["a folder above the data folder, which they can rename", "PC\\user"],
         unsafe(lambda m, path: os.path.dirname(m.data), table="renamable"))
    case(["a folder above the data folder"],
         unsafe(lambda m, path: m.work, table="renamable", who=("BUILTIN\\Users",)))

    # the staged release
    case(["is not the file of the release"], lambda m, path, asset: write(path, NEW + b"!"))
    case(["not verified", "no admin approved"],
         lambda m, path, asset: stage(m.data, state="unverified") and None)
    case(["names another file than the request"],
         lambda m, path, asset: rewrite(m, asset=dict(asset, sha256="0" * 64)))
    case(["is not staged"], lambda m, path, asset: os.remove(
        os.path.join(os.path.dirname(path), install.STAGED_FILE)))

    # the service
    def no_service(m, path, asset):
        del m.scm.services[m.name]
    case(["There is no service named 'line2'"], no_service)

    def foreign(m, path, asset):
        m.scm.services[m.name]["cmd"] = r'"C:\Tools\bridge.exe" --service'
    case(["doesn't run ser2netweb"], foreign)

    def elsewhere(m, path, asset):
        m.scm.services[m.name]["cmd"] = winservice.service_command(
            m.name, m.data, frozen=True, executable=os.path.join(m.work, "ser2netweb.exe"))
    case(["does not run the copy --install-service keeps"], elsewhere)

    def other_data(m, path, asset):
        m.scm.services[m.name]["cmd"] = winservice.service_command(
            m.name, os.path.join(m.work, "other data"), frozen=True, executable=m.exe)
    case(["keeps its data in", "other data"], other_data)

    def unprotected(m, path, asset):
        def refuse(paths, what):
            raise winservice.ServiceError(f"{what} could not be restricted")
        winservice._require_protected = refuse   # (Machine.close() puts fake_windows' back)
    case(["The program folder could not be restricted"], unprotected)

    # never a downgrade, never the same version, whatever the request says
    def said(installed):
        def prepare(m, path, asset):
            m.installed = installed
            return rewrite(m, **{"from": "3.0.0"})
        return prepare
    for installed in ("3.3.0", "3.3.1", "4.0.0", "3.4.0-rc.1"):
        case([f"3.3.0 is not a release newer than the installed {installed}"], said(installed))
    case(["did not say which version it is"], said(None))
    case(["3.2.0 is older than 3.2.5", "updates to 3.3.0 by itself"],
         lambda m, path, asset: stage(m.data, min_from="3.2.5") and None)
    # the service's account can't put a file into the program folder: said before the stop
    if os.name == "posix" and os.geteuid() != 0:
        case(["the service's account can't write", "--install-service"],
             lambda m, path, asset: os.chmod(os.path.dirname(m.exe), 0o500))
    print("--apply-update refuses, with the service untouched and the reason in "
          "outcome.json and update.log: not the staged file, another version or service, a "
          f"place another account can change ({len(places)} places, a folder above the data "
          "folder, unreadable permissions), a release that is not the staged one or not "
          "verified, a service that is not this installation's, a version that is not newer "
          "than the installed one  OK")

    # no request, or none that is one: nothing to answer
    with machine() as m:
        m.staged()
        code, out = m.apply()
        assert code == 1 and "no request to install" in out and m.outcome() is None
        write(install.file_path(m.data, install.REQUEST_FILE), b'{"format": 1, "version": "x"}')
        code, out = m.apply()
        assert code == 1 and "no request to install" in out and m.outcome() is None
        assert not m.calls and m.running
    print("--apply-update without a request (or with one that is none) does nothing  OK")


# ---------------------------------------------------------------- the update itself
def reports(result, other_id=False):
    """What the new version does once the service starts with it: it writes result.json
    (`result`: True ok, a list of problems, None nothing)."""
    def on_start(scm, svc):
        m = scm.machine
        if read(m.exe) != NEW:
            return                      # (the previous version: it runs, and reports nothing)
        request_id = "0" * 16 if other_id else m.request["id"]
        if result is not None:
            install.write_json(install.file_path(m.data, install.RESULT_FILE),
                               install.new_result(request_id, "3.3.0",
                                                  [] if result is True else result))
    return on_start


def update(m, on_start=None, **kw):
    """Stage 3.3.0, ask for it and run the installer. Returns (exit code, outcome, log)."""
    _path, asset = m.staged(**kw)
    m.request = ask(m.data, asset)
    m.scm.on_start = on_start
    code, out = m.apply()
    outcome = m.outcome()
    assert outcome is not None and outcome["id"] == m.request["id"], out
    assert (outcome["from"], outcome["to"]) == ("3.2.0", "3.3.0"), outcome
    assert lock_is_free(m.data), "the lock is free again"
    assert not os.path.exists(m.exe + ".new")
    return code, outcome, m.log()


def test_update_installed():
    with machine() as m:
        write(m.exe + ".previous", OLDER)       # what the update before kept
        log_path = os.path.join(install.updates_dir(m.data), windows.LOG_NAME)
        write(log_path, b"an earlier update\n" * (windows.LOG_MAX_BYTES // 18 + 1))
        seen = {}

        def on_start(scm, svc):
            # (while the new version checks itself, both older exes are still there)
            seen["old"], seen["previous"] = read(m.exe + ".old"), read(m.exe + ".previous")
            reports(True)(scm, svc)
        code, outcome, log = update(m, on_start)
        assert code == 0 and outcome["state"] == install.INSTALLED, outcome
        assert "ser2netweb 3.3.0 runs" in outcome["detail"] and m.exe + ".previous" in outcome["detail"]
        assert read(m.exe) == NEW and m.running
        assert seen == {"old": OLD, "previous": OLDER}, "kept until the update has succeeded"
        assert read(m.exe + ".previous") == OLD and not os.path.exists(m.exe + ".old")
        kinds = [c[0] for c in m.calls]
        assert kinds == ["stop", "lock-free", "start"], m.calls
        assert m.calls[1] == ("lock-free", m.data) and m.calls[2] == ("start", m.cmd), m.calls
        assert not [c for c in m.calls if c[0] == "change"], "the registration is not touched"
        for step in (f"[{m.request['id']}] update to ser2netweb 3.3.0 for the service 'line2'",
                     "this is the file staged.json and the release's update-manifest.json name",
                     "the service 'line2' runs ser2netweb 3.2.0", "installed the program to",
                     "service 'line2' is running", "waiting up to 0.4 s", "installed: "):
            assert step in log, (step, log)
        assert all(line[:4].isdigit() for line in log.splitlines()), log
        assert read(log_path + ".1").startswith(b"an earlier update"), "the large log is kept"
        assert not m.events and m.scm.ran == [NEW]
        # the next one: 3.3.0 is installed now, so the same request is not newer
        m.installed = "3.3.0"
        code, outcome, _log = update(m, reports(True))
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert "not a release newer than the installed 3.3.0" in outcome["detail"]
        assert read(m.exe + ".previous") == OLD and read(m.exe) == NEW
    # the default service: the same, under its own name
    with machine(name="ser2netweb") as m:
        _path, asset = m.staged()
        m.request = ask(m.data, asset, service="ser2netweb")
        m.scm.on_start = reports(True)
        # (an installer started without a name takes the request's)
        with contextlib.redirect_stdout(io.StringIO()):
            assert windows.apply_update(m.data) == 0
        assert m.outcome()["state"] == install.INSTALLED, m.outcome()
        assert read(m.exe) == NEW and m.exe.endswith("ser2netweb.exe")
        assert read(m.exe + ".previous") == OLD
    print("the update: stop, the exe replaced, start, the new version's result awaited: "
          "installed; the replaced exe is kept as .previous and the one before goes only "
          "then; the service's registration is not touched  OK")


def test_update_rolled_back():
    def rolled_back(on_start=None, words=(), prepare=None, state=install.ROLLED_BACK,
                    starts=None):
        with machine() as m:
            write(m.exe + ".previous", OLDER)
            if prepare:
                prepare(m)
            code, outcome, log = update(m, on_start)
            assert code == 1 and outcome["state"] == state, outcome
            for word in words:
                assert word in outcome["detail"], (word, outcome["detail"])
            assert "\n" not in outcome["detail"]
            assert read(m.exe) == OLD, "the previous exe is back"
            assert not os.path.exists(m.exe + ".old")
            assert read(m.exe + ".previous") == OLDER, "the exe kept before is still there"
            if starts is not None:
                assert m.scm.ran == starts, (m.scm.ran, m.calls)
            if state == install.ROLLED_BACK:
                assert m.running and not m.events
                assert "the previous version is running again" in outcome["detail"]
            assert f"{state}: " in log
            return m.calls, outcome, log

    # the new exe does not start: winservice's own rollback
    def fails_to_start(m):
        m.scm.fail_start = True
    rolled_back(prepare=fails_to_start, starts=[NEW, OLD], words=(
        "ser2netweb 3.3.0 was not installed", "did not reach RUNNING",
        "stopped while starting (exit code 3)"))
    # it starts and reports a problem, nothing, for another request, or stops again
    calls, _outcome, log = rolled_back(reports(["mapping m2 does not run", "CAN bus b1 is down"]),
                                       starts=[NEW, OLD],
                                       words=("reports that it does not run as before",
                                              "mapping m2 does not run; CAN bus b1"))
    assert [c[0] for c in calls] == ["stop", "lock-free", "start", "stop", "start"], calls
    assert "putting the previous version back" in log
    rolled_back(reports(None), words=("did not report within 0.4 s that it runs as before",))
    rolled_back(reports(True, other_id=True), words=("did not report within 0.4 s",))

    def stops_again(m):
        real = winservice.service_running

        def asked(name):                # (it stopped before the installer looked)
            m.scm.services[name]["running"] = False
            return real(name)
        winservice.service_running = asked
    rolled_back(reports(True), prepare=stops_again,
                words=("reported no problem, but the service does not run",))

    def another_version(scm, svc):
        if read(scm.machine.exe) == NEW:
            install.write_json(install.file_path(scm.machine.data, install.RESULT_FILE),
                               install.new_result(scm.machine.request["id"], "3.2.0", []))
    rolled_back(another_version, words=("ser2netweb '3.2.0' answered, not 3.3.0",))

    # the copy fails, or is not the release's file once it is in place: never started
    def full_disk(m):
        real = shutil.copyfile

        def copy(src, dst, *a, **k):
            shutil.copyfile = real
            raise OSError(28, "No space left on device")
        shutil.copyfile = copy
    calls, _outcome, _log = rolled_back(prepare=full_disk, starts=[OLD],
                                        words=("No space left on device",))
    assert [c[0] for c in calls] == ["stop", "lock-free", "start"], calls

    def tampered(m):
        real = winservice._place_exe

        def place(dest, log):
            winservice._place_exe = real
            backup = real(dest, log)
            write(dest, NEW[:-1] + b"!")      # changed between the check and its place
            return backup
        winservice._place_exe = place
    calls, _outcome, _log = rolled_back(prepare=tampered, starts=[OLD], words=(
        "is not the file of the release after it was copied",))
    assert [c[0] for c in calls] == ["stop", "lock-free", "stop", "start"], calls
    # the service does not stop in time: it is started again all the same
    def slow_stop(m):
        real = winservice._stop_and_wait

        def stop(api, svc, name, log):
            winservice._stop_and_wait = real
            real(api, svc, name, log)
            raise winservice.ServiceError(f"The service '{name}' did not stop within 60 s.")
        winservice._stop_and_wait = stop
    rolled_back(prepare=slow_stop, starts=[OLD], words=("did not stop within 60 s",))
    # the lock of the data folder stays held (the old process hangs on)
    def held(m):
        def wait(folder, timeout):
            raise winservice.ServiceError("process 99 is running with the data directory")
        winservice._wait_lock_free = wait
    rolled_back(prepare=held, starts=[OLD], words=("process 99 is running",))
    print("rolled back, the previous version running again: a new exe that does not start, "
          "reports a problem, reports nothing, answers for another request or version, or "
          "stops; a copy that fails or is not the release's file; a service that does not "
          "stop in time  OK")

    # the previous version can't be started again: failed, and said in the event log
    with machine() as m:
        def never(scm, svc):
            scm.state(svc)["running"] = False
        code, outcome, log = update(m, never)
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert "did not reach RUNNING" in outcome["detail"]
        assert "the previous version is in place but did not start" in outcome["detail"]
        assert read(m.exe) == OLD and not m.running
        assert len(m.events) == 1 and m.events[0][0] == m.name, m.events
        assert "the service does not run" in m.events[0][1] and "update.log" in m.events[0][1]
    # ... also after the new version ran
    with machine() as m:
        def then_never(scm, svc):
            if read(m.exe) == NEW:
                reports(["no"])(scm, svc)
            else:
                scm.state(svc)["running"] = False
        code, outcome, _log = update(m, then_never)
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert "reports that it does not run as before: no" in outcome["detail"]
        assert "in place but did not start" in outcome["detail"] and len(m.events) == 1
        assert read(m.exe) == OLD and not os.path.exists(m.exe + ".old")
    # the exe the update replaced is gone when it is needed: the new version keeps running
    with machine() as m:
        def loses_backup(scm, svc):
            if os.path.exists(m.exe + ".old"):
                os.remove(m.exe + ".old")
        code, outcome, _log = update(m, loses_backup)
        assert code == 1 and outcome["state"] == install.FAILED, outcome
        assert "is not there to put back" in outcome["detail"], outcome
        assert read(m.exe) == NEW and m.running and not m.events
    print("failed: the previous version can't be started again (event log), or the exe the "
          "update replaced is gone (the new version keeps running)  OK")


def test_winservice_exe_upgrade():
    """winservice's part on its own: what upgrade_exe refuses, keep_previous,
    restore_previous without a backup, uninstall takes the kept exe along."""
    w = winservice
    with machine() as m:
        m.staged()
        for cmd, why in ((r'"C:\x\tool.exe" --service', "doesn't run the copy"),
                         (w.service_command(m.name, m.data, frozen=True,
                                            executable=os.path.join(m.work, "x.exe")),
                          "doesn't run the copy")):
            m.scm.services[m.name]["cmd"] = cmd
            try:
                w.upgrade_exe(m.name, m.data, log=lambda *_: None)
            except w.ServiceError as e:
                assert why in str(e) and not isinstance(e, w.UpgradeError), str(e)
            else:
                raise AssertionError("upgraded a service that is not this installation's")
        m.scm.services[m.name]["cmd"] = m.cmd
        os.remove(m.exe)
        try:
            w.upgrade_exe(m.name, m.data, log=lambda *_: None)
        except w.ServiceError as e:
            assert "doesn't run the copy" in str(e), str(e)
        else:
            raise AssertionError("upgraded without an exe to keep")
        assert not m.calls, m.calls
        write(m.exe, OLD)
        assert w.registration(m.name)["data_dir"] == m.data and w.service_running(m.name)
        assert w.previous_exe_path(m.name) == m.exe + ".previous"
        assert w.keep_previous(m.name) is None, "nothing to keep"
        assert w.restore_previous(m.name) == (False, True, f"{m.exe}.old is not there to put back")
        # the upgrade itself, then the decision about the exe it replaced
        lines = []
        assert w.upgrade_exe(m.name, m.data, log=lines.append) == m.exe + ".old"
        assert read(m.exe) == NEW and read(m.exe + ".old") == OLD and m.running
        assert any("installed the program to" in ln for ln in lines), lines
        assert w.restore_previous(m.name) == (True, True, "the previous version is running again")
        assert read(m.exe) == OLD and not os.path.exists(m.exe + ".old")
        w.upgrade_exe(m.name, m.data, log=lines.append)
        assert w.keep_previous(m.name) == m.exe + ".previous"
        assert read(m.exe + ".previous") == OLD and not os.path.exists(m.exe + ".old")
        # --uninstall-service removes the kept exe with the installed one
        w.uninstall(m.name, log=lines.append)
        assert not os.path.exists(m.exe) and not os.path.exists(m.exe + ".previous")
        assert any(f"removed {m.exe}.previous" in ln for ln in lines), lines
    print("winservice: upgrade_exe refuses a service that is not this installation's "
          "before it stops anything; keep_previous / restore_previous; --uninstall-service "
          "removes the kept exe too  OK")


# ---------------------------------------------------------------- the exe run by hand
def test_exe_by_hand():
    with tempfile.TemporaryDirectory() as work:
        folder = os.path.join(work, "tools")
        exe = os.path.join(folder, "ser2netweb.exe")
        data = os.path.join(folder, "data")
        write(exe, OLD)
        write(exe + ".previous", OLDER)
        staged, asset = stage(data)
        reader = SimpleNamespace(_filename=exe, extract=lambda name: None)
        kept = {k: os.environ.get(k) for k in ("_PYI_ARCHIVE_FILE",)}
        os.environ["_PYI_ARCHIVE_FILE"] = exe
        saved = [(obj, attr, getattr(obj, attr)) for obj, attr in (
            (windows, "_windows"), (windows, "_frozen"), (windows, "_executable"),
            (windows, "running_archive"), (windows, "__version__"), (os, "replace"),
            (windows, "REPLACE_RETRY_S"), (windows, "_sleep"))]
        saved_kind = windows.layout.kind
        try:
            # the swap: the running file renamed, the new one in its place
            if os.name == "posix":
                os.chmod(exe, 0o755)
                os.chmod(staged, 0o600)
            assert windows.swap_running_exe(staged, asset["sha256"], asset["size"], exe=exe,
                                            reader=reader) == exe + ".previous"
            assert read(exe) == NEW and read(exe + ".previous") == OLD
            if os.name == "posix":
                assert os.stat(exe).st_mode & 0o777 == 0o755, "still a program"
            assert sorted(os.listdir(folder)) == ["data", "ser2netweb.exe",
                                                  "ser2netweb.exe.previous"]
            assert reader._filename == exe + ".previous", "the process reads its renamed file"
            assert os.environ["_PYI_ARCHIVE_FILE"] == exe + ".previous"

            # a copy that is not the release's file, a rename that fails: as it was
            write(exe, OLD)
            write(exe + ".previous", OLDER)
            reader._filename = os.environ["_PYI_ARCHIVE_FILE"] = exe
            refused(lambda: windows.swap_running_exe(staged, "0" * 64, asset["size"], exe=exe,
                                                     reader=reader), "is not the file of the release")
            real, tried = os.replace, []

            def replace(src, dst):
                if src.endswith(".new"):
                    tried.append(src)
                    if len(tried) > 1:      # (in use for a moment: tried again; then for good)
                        raise PermissionError(13, "Access is denied", src)
                    raise PermissionError(13, "The process cannot access the file", src)
                return real(src, dst)
            os.replace = replace
            # (the wait far longer than the retry time: Windows' monotonic clock moves in
            # steps of ~16 ms, so a wait just past it may not count as past it)
            windows.REPLACE_RETRY_S, windows._sleep = 0.05, lambda s: time.sleep(0.25)
            refused(lambda: windows.swap_running_exe(staged, asset["sha256"], asset["size"],
                                                     exe=exe, reader=reader),
                    "could not be replaced", "Access is denied")
            os.replace = real
            assert len(tried) == 2, tried
            assert read(exe) == OLD and read(exe + ".previous") == OLDER
            assert sorted(os.listdir(folder)) == ["data", "ser2netweb.exe",
                                                  "ser2netweb.exe.previous"], os.listdir(folder)
            assert reader._filename == exe and os.environ["_PYI_ARCHIVE_FILE"] == exe
            refused(lambda: windows.swap_running_exe(staged, asset["sha256"], asset["size"],
                                                     exe=exe), "can't replace its program file")
            # the launcher's variable is left alone when it names another file
            os.environ["_PYI_ARCHIVE_FILE"] = staged
            windows.swap_running_exe(staged, asset["sha256"], asset["size"], exe=exe, reader=reader)
            assert os.environ["_PYI_ARCHIVE_FILE"] == staged and reader._filename == exe + ".previous"

            # the installer object: why not, and the swap through begin()
            write(exe, OLD)
            reader._filename = exe
            windows._windows = windows._frozen = lambda: True
            windows._executable = lambda: exe
            windows.__version__ = "3.2.0"
            windows.layout.kind = lambda: windows.layout.STANDALONE
            windows.running_archive = lambda path: reader if path == exe else None
            by_hand = windows.installer("")
            assert by_hand.available() == (True, "")
            request = install.new_request("3.3.0", asset, "admin", running="3.2.0")
            for version in ("3.2.0", "3.1.9"):
                refused(lambda v=version: by_hand.begin(data, dict(request, version=v)),
                        "not a release newer than this one (3.2.0)")
            lock = windows.take_lock(data)
            refused(lambda: by_hand.begin(data, request), "another update")
            windows.release_lock(lock)
            write(staged, OLD)
            refused(lambda: by_hand.begin(data, request), "is not the file of the release")
            write(staged, NEW)
            assert read(exe) == OLD
            by_hand.begin(data, request)
            assert read(exe) == NEW and read(exe + ".previous") == OLD
            assert reader._filename == exe + ".previous"
            assert install.read_json(install.file_path(data, install.OUTCOME_FILE)) is None
            # one replacement per run: the next one after the restart
            ok, why = by_hand.available()
            assert not ok and "ser2netweb 3.3.0 is in place already" in why and "restart" in why
            refused(lambda: by_hand.begin(data, request), "restart ser2netweb first")
            windows._replaced.clear()

            windows.layout.kind = lambda: windows.layout.WINGET
            ok, why = by_hand.available()
            assert not ok and "its own tool" in why, why
            windows.layout.kind = lambda: windows.layout.STANDALONE
            windows.running_archive = lambda path: None
            ok, why = by_hand.available()
            assert not ok and "can't replace its program file while it runs" in why and exe in why
            windows.running_archive = lambda path: reader
            if os.name == "posix" and os.geteuid() != 0:
                locked = os.path.join(work, "read only")
                os.mkdir(locked)
                write(os.path.join(locked, "ser2netweb.exe"), OLD)
                os.chmod(locked, 0o500)
                windows._executable = lambda: os.path.join(locked, "ser2netweb.exe")
                ok, why = by_hand.available()
                os.chmod(locked, 0o700)
                assert not ok and locked in why and "can't be written" in why, why
                refused(lambda: by_hand.begin(data, request), "can't be written")
        finally:
            for obj, attr, value in saved:
                setattr(obj, attr, value)
            windows.layout.kind = saved_kind
            windows._replaced.clear()
            for k, v in kept.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert windows.running_archive(sys.executable) is None, "not a one-file build: no reader"
    print("an exe run by hand: the running file renamed to .previous (the one kept before "
          "goes then), the new one in its place, the running process pointed at its renamed "
          "file; as it was after a failure; why not when it can't  OK")


# ---------------------------------------------------------------- with the built exe
BIN = os.path.abspath(envvars.get("SER2NETWEB_STANDALONE_BIN") or "") \
    if envvars.get("SER2NETWEB_STANDALONE_BIN") else ""
NEXT_BIN = os.path.abspath(envvars.get("SER2NETWEB_STANDALONE_NEXT_BIN") or "") \
    if envvars.get("SER2NETWEB_STANDALONE_NEXT_BIN") else ""
PASSWORD = "update-pass-1"
SHIM_MODULE = "uvicorn"     # a module the server imports when it starts, after the override

# Test code inside the running exe: SER2NETWEB_LIB_OVERRIDE puts this file's folder first on
# the program's path, under the name of a module the server imports at its start. It hands
# over to the real module at once, then: says which version started (test-started.json);
# makes this version fail to start as a service when test-fail-start names it; and, when
# test-begin appears, calls this lane's installer where ser2netweb's own update flow will
# (its answer: test-begin.out). All in <data>/updates.
SHIM = r'''
import importlib
import json
import os
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]
sys.modules.pop(__name__, None)
importlib.invalidate_caches()
sys.modules[__name__] = importlib.import_module(__name__)   # the real module, in this one's place


def _arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv[:-1] else ""


_DATA = os.path.abspath(_arg("--data-dir")) if _arg("--data-dir") else ""
_SERVICE = (_arg("--service-name") or "ser2netweb") if "--service" in sys.argv else ""
_UPDATES = os.path.join(_DATA, "updates")


def _write(name, data):
    tmp = os.path.join(_UPDATES, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    for attempt in range(40):       # (Windows: not while the test is reading the old one)
        try:
            os.replace(tmp, os.path.join(_UPDATES, name))
            return
        except OSError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def _read(name):
    try:
        with open(os.path.join(_UPDATES, name), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _load_later():
    """Modules inside the exe that nothing loaded yet are loaded now."""
    import pyimod02_importers
    reader = pyimod02_importers.pyz_archive
    out = {"reader": reader._filename, "launcher": os.environ.get("_PYI_ARCHIVE_FILE", "")}
    for name in ("wave", "smtplib", "ftplib", "poplib", "imaplib", "csv", "zipfile", "tarfile",
                 "xmlrpc.client", "plistlib", "netrc", "mailbox", "sched", "pstats", "timeit",
                 "filecmp", "fileinput", "configparser", "getpass", "optparse"):
        if name in reader.toc and name not in sys.modules:
            try:
                importlib.import_module(name)
                out[name] = "ok"
            except BaseException as e:
                out[name] = type(e).__name__ + ": " + str(e)[:200]
    return out


def _begin(version):
    from ser2netweb.updates import install
    from ser2netweb.updates.install import windows
    out = {"version": version, "service": _SERVICE, "pid": os.getpid(), "exe": sys.executable}
    try:
        one = windows.installer(_SERVICE)
        out["kind"], out["available"] = one.kind, list(one.available())
        out["in_job"] = windows.in_job()
        one.begin(_DATA, install.read_json(install.file_path(_DATA, install.REQUEST_FILE)))
        out["began"] = True
        if not _SERVICE:
            out["later"] = _load_later()
    except BaseException as e:
        out["error"] = type(e).__name__ + ": " + str(e)
    _write("test-begin.out", out)


def _watch(version):
    trigger = os.path.join(_UPDATES, "test-begin")
    while True:
        if os.path.exists(trigger):
            try:
                os.remove(trigger)
            except OSError:
                pass
            else:
                _begin(version)
        time.sleep(0.3)


def _steer_self_check(version):
    """The new version's check of itself (ser2netweb/updates/selfcheck.py), as the test
    asks: test-problem names this version: it finds a problem; test-no-result names it, or
    test-result-by says "test" (the test writes result.json itself): it writes none."""
    from ser2netweb.updates import selfcheck
    if _read("test-problem") == version:
        async def check(state, pending, **kw):
            return ["mapping m1 does not run (the test says)"]
        selfcheck.check = check
    if _read("test-no-result") == version or _read("test-result-by") == "test":
        def write_result(data_dir, pending, problems):
            return {}
        selfcheck.write_result = write_result


if _DATA and os.path.isdir(_UPDATES) and _read("test-github"):
    # (the mode auto's case: GitHub is the test's stand-in, for the folder's comparison)
    from ser2netweb.updates import github as _github
    _github.API = _github.SITE = _read("test-github")

if _DATA and os.path.isdir(_UPDATES):
    from ser2netweb import __version__ as _VERSION
    if _SERVICE and _read("test-fail-start") == _VERSION:
        raise SystemExit(3)             # this version does not start as a service
    if _SERVICE:
        _steer_self_check(_VERSION)
    try:
        _write("test-started.json", {"version": _VERSION, "pid": os.getpid(),
                                     "service": _SERVICE, "time": time.time()})
    except OSError:
        pass                            # (the test then sees no start, and says so)
    threading.Thread(target=_watch, args=(_VERSION,), name="update-test", daemon=True).start()
'''


def next_version(version=__version__):
    """The version of the "next" build: the next patch release."""
    major, minor, patch = (int(n) for n in version.split("-")[0].split("."))
    return f"{major}.{minor}.{patch + 1}"


def exe_version(exe):
    """The version an exe says it is ("? (...)" with what it said when that is none)."""
    out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=300,
                         stdin=subprocess.DEVNULL, env=windows.clean_environment())
    words = out.stdout.split()
    return words[1] if out.returncode == 0 and len(words) == 2 and words[0] == "ser2netweb" \
        else f"? ({out.stdout.strip() or out.stderr.strip()})"


def build_exe(out, version, python=""):
    """Build the standalone exe of this tree as version `version` into the folder `out`
    (dist/ is not touched): a copy of the sources with that version number, nothing else
    changed, built with ser2netweb.spec by the Python the release build used (build/pbs,
    tools/build/build_standalone_windows.ps1: it has PyInstaller and the pinned dependencies),
    else by this one. Returns the exe."""
    began = time.time()
    if not python:
        pbs = os.path.join(ROOT, "build", "pbs", "python", "python.exe")
        python = pbs if os.path.isfile(pbs) else sys.executable
    tree = tempfile.mkdtemp(prefix="s2n_next_")
    try:
        shutil.copy2(os.path.join(ROOT, "ser2netweb.py"), os.path.join(tree, "ser2netweb.py"))
        os.makedirs(os.path.join(tree, "packaging", "pyinstaller"))
        shutil.copy2(os.path.join(ROOT, "packaging", "pyinstaller", "ser2netweb.spec"),
                     os.path.join(tree, "packaging", "pyinstaller", "ser2netweb.spec"))
        shutil.copytree(os.path.join(ROOT, "ser2netweb"), os.path.join(tree, "ser2netweb"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(tree, "packaging", "assets"))
        shutil.copy2(os.path.join(ROOT, "packaging", "assets", "ser2netweb.ico"),
                     os.path.join(tree, "packaging", "assets"))
        licenses = os.path.join(ROOT, "build", "THIRD-PARTY-LICENSES.txt")
        if os.path.isfile(licenses):
            os.makedirs(os.path.join(tree, "build"))
            shutil.copy2(licenses, os.path.join(tree, "build"))
        else:   # (the spec would run tools/build/third_party.py for it: a test build needs none)
            write(os.path.join(tree, "build", "THIRD-PARTY-LICENSES.txt"), b"a test build\n")
        init = os.path.join(tree, "ser2netweb", "__init__.py")
        text = read(init).decode("utf-8")
        line = f'__version__ = "{__version__}"'
        assert text.count(line) == 1, f"{init} has no line {line}"
        write(init, text.replace(line, f'__version__ = "{version}"').encode("utf-8"))
        subprocess.run([python, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
                        "--distpath", os.path.abspath(out),
                        "--workpath", os.path.join(tree, "work"),
                        os.path.join("packaging", "pyinstaller", "ser2netweb.spec")],
                       cwd=tree, check=True, timeout=1800)
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    exe = os.path.join(os.path.abspath(out), "ser2netweb.exe" if WINDOWS else "ser2netweb")
    said = exe_version(exe)
    assert said == version, f"{exe} says it is {said!r}, not {version}"
    print(f"built {exe}: ser2netweb {version} ({os.path.getsize(exe) / 1e6:.1f} MB) in "
          f"{time.time() - began:.0f} s")
    return exe


def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
            return r.read() == b"ok"
    except OSError:
        return False


def wait_for(cond, timeout):
    """What `cond()` returns once that is true, None when it isn't within `timeout` s."""
    end = time.time() + timeout
    while True:
        got = cond()
        if got or time.time() >= end:
            return got or None
        time.sleep(0.5)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def sha256(path):
    return manifests.sha256_file(path)[0]


def served_version(port):
    """The version the running ser2netweb names in its pages, for the admin signed in with
    the password of the test's config.json (so: its accounts as before); None while it
    doesn't answer so."""
    try:
        browser = Browser(f"http://127.0.0.1:{port}")
        browser.login("admin", PASSWORD)
        status, _headers, body = browser.get("/")
    except (OSError, AssertionError):
        return None
    found = re.search(r"<span>ser2netweb (\d+\.\d+\.\d+)</span>", body)
    return found.group(1) if status == 200 and found else None


def write_config(data_dir, port, mirror=""):
    """config.json of a test's data folder: the admin with PASSWORD; with `mirror`, updates
    checked in that folder only (mode notify, nothing compared with GitHub's release) and an
    admin API token (ADMIN_TOKEN); else updates off (the test hands the release over)."""
    os.makedirs(install.updates_dir(data_dir))
    updates = {"mode": "off"}
    tokens = []
    if mirror:
        updates = {"mode": "notify", "sources": [{"kind": "folder", "path": mirror}],
                   "require_github_match": False}
        tokens = [{"id": "00000000000000a1", "name": "update-test", "role": "admin",
                   "sha256": hash_token(ADMIN_TOKEN), "created": 1700000000, "expires": 0}]
    with open(os.path.join(data_dir, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"admin_ui": {"bind_ip": "127.0.0.1", "port": port}, "updates": updates,
                   "api_tokens": tokens,
                   "users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                              "role": "admin", "pwd_version": 1}]}, fh)


def release_folder(folder, version, exe):
    """A folder that holds a release, as --make-update-mirror leaves one (this platform's
    file only): the exe, update-manifest.json and SHA256SUMS."""
    data = read(exe)
    sha = hashlib.sha256(data).hexdigest()
    write(os.path.join(folder, ASSET_NAME), data)
    raw = manifests.dumps({
        "format": 1, "version": version, "tag": f"v{version}", "date": "2026-12-04",
        "notes_url": f"https://github.com/haliskilic/ser2netweb/releases/tag/v{version}",
        "min_from": "3.0.0",
        "assets": {"windows-x64": {"name": ASSET_NAME, "sha256": sha, "size": len(data)}}})
    write(os.path.join(folder, "update-manifest.json"), raw)
    write(os.path.join(folder, "SHA256SUMS"),
          (f"{sha}  {ASSET_NAME}\n{hashlib.sha256(raw).hexdigest()}  update-manifest.json\n")
          .encode())


def api(port, method, path, body=None):
    """A REST API call with the admin token: (HTTP status, the JSON answer); (None, {})
    while nothing answers."""
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError:
        return None, {}
    try:
        answer = json.loads(raw or b"{}")
    except ValueError:
        answer = {"raw": raw[:300].decode("utf-8", "replace")}
    return status, answer if isinstance(answer, dict) else {"answer": answer}


def write_shim(folder):
    os.makedirs(folder)
    with open(os.path.join(folder, SHIM_MODULE + ".py"), "w", encoding="utf-8") as fh:
        fh.write(SHIM)


def started(data_dir, version, since):
    """Whether an instance of `version` started on this data folder after `since` (the
    shim's test-started.json)."""
    said = read_json(os.path.join(install.updates_dir(data_dir), "test-started.json")) or {}
    return said if said.get("version") == version and said.get("time", 0) > since else None


def begin_inside(data_dir, timeout=120):
    """Have the running exe call this lane's installer (the shim's test-begin): what it
    answered."""
    answer = os.path.join(install.updates_dir(data_dir), "test-begin.out")
    install.remove(answer)
    with open(os.path.join(install.updates_dir(data_dir), "test-begin"), "w"):
        pass
    out = wait_for(lambda: read_json(answer), timeout)
    assert out is not None, "the running exe did not answer (is the shim loaded?)"
    return out


def stop_tree(proc):
    """End a one-file exe started by hand: its launcher and the program it started."""
    import psutil

    try:
        kids = psutil.Process(proc.pid).children(recursive=True)
    except psutil.Error:
        kids = []
    proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=20)
    for kid in kids:
        with contextlib.suppress(psutil.Error):
            kid.kill()
    psutil.wait_procs(kids, timeout=20)


def show(title, path, tail=6000):
    try:
        text = read(path)[-tail:].decode("utf-8", "replace")
    except OSError as e:
        text = f"({e.strerror or e})"
    print(f"--- {title}: {path} ---\n{text.rstrip()}\n---")


def test_real_exe_by_hand():
    """Windows, the built exe and its "next" build: an exe run by hand replaces its own
    file while it runs, keeps serving (and loads modules it had not loaded yet from the
    renamed file), and its next start is the new version with the same data."""
    if not (WINDOWS and BIN and NEXT_BIN):
        print("SKIP the exe run by hand replacing itself (Windows, SER2NETWEB_STANDALONE_BIN "
              "and SER2NETWEB_STANDALONE_NEXT_BIN)")
        return
    this, coming = exe_version(BIN), exe_version(NEXT_BIN)
    assert this == __version__ and newer(coming, this), (this, coming)
    work = tempfile.mkdtemp(prefix="s2n upd ")   # (a space in the path, on purpose)
    exe = os.path.join(work, "app", "ser2netweb.exe")
    data = os.path.join(work, "app", "data")
    port = free_port()
    write_config(data, port)
    write_shim(os.path.join(work, "shim"))
    shutil.copyfile(BIN, exe)
    env = dict(os.environ, SER2NETWEB_LIB_OVERRIDE=os.path.join(work, "shim"))
    procs = []

    def start(log_name):
        log = open(os.path.join(work, log_name), "wb")   # (never an unread pipe)
        procs.append(subprocess.Popen([exe, "--data-dir", data], env=env, stdout=log,
                                      stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT))
        log.close()
        return time.time()

    try:
        since = time.time()
        start("first.log")
        assert wait_for(lambda: healthy(port), 120), "the exe did not start"
        assert started(data, this, since), "the shim is not loaded in the exe"
        _staged, asset = stage(data, version=coming, content=read(NEXT_BIN))
        ask(data, asset, version=coming, running=this, service="")
        out = begin_inside(data)
        assert out.get("began") and out["kind"] == "windows-exe" and \
            out["available"] == [True, ""], out
        later = {k: v for k, v in out["later"].items() if k not in ("reader", "launcher")}
        assert later and all(v == "ok" for v in later.values()), out["later"]
        previous = exe + ".previous"
        # (the exe names its own path in full; the test's may have a short 8.3 part)
        assert os.path.samefile(out["later"]["reader"], previous), out
        assert sorted(os.listdir(os.path.dirname(exe))) == [
            "data", "ser2netweb.exe", "ser2netweb.exe.previous"], os.listdir(os.path.dirname(exe))
        assert sha256(exe) == sha256(NEXT_BIN) and sha256(previous) == sha256(BIN)
        assert exe_version(exe) == coming
        assert served_version(port) == this, "the running exe no longer serves its pages"
        print(f"the exe run by hand ({this}) replaced its own file with {coming} while it "
              f"ran: renamed to .previous, still serving, {len(later)} module(s) it had not "
              f"loaded yet loaded from the renamed file ({', '.join(sorted(later))})  OK")
        stop_tree(procs.pop())
        since = start("second.log")
        assert wait_for(lambda: started(data, coming, since), 120), "the new exe did not start"
        assert wait_for(lambda: served_version(port) == coming, 60), served_version(port)
        print(f"started again: ser2netweb {coming}, the same data (the admin signs in)  OK")
    except BaseException:
        for name in ("first.log", "second.log"):
            show(name, os.path.join(work, name))
        show("test-begin.out", os.path.join(install.updates_dir(data), "test-begin.out"))
        raise
    finally:
        for proc in procs:
            stop_tree(proc)
        shutil.rmtree(work, ignore_errors=True)


def sc(*args):
    return subprocess.run(["sc.exe", *args], capture_output=True, text=True, timeout=60)


def icacls(*args):
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return subprocess.run([os.path.join(root, "System32", "icacls.exe"), *args],
                          capture_output=True, text=True, timeout=120)


def test_real_service():
    """Windows, as Administrator, the built exe and its "next" build: a service installed
    from the exe is updated through its REST API (POST /api/v1/updates/install), as an admin
    does it: ser2netweb checks a folder that holds the "next" release, stages it, hands it
    over and starts the staged exe as its installer, which outlives the service's stop,
    replaces the exe and starts the service again. A "next" that does not start, one whose
    check of itself finds a problem, and one that reports nothing are rolled back, and the
    old version runs again; a second installer started meanwhile does nothing; then the
    update that goes well: the new version runs with the same data, the old exe is kept.
    RESULT_BY: whether the new version's own check (ser2netweb/updates/selfcheck.py) writes
    result.json ("app") or this test does ("test")."""
    if not (WINDOWS and BIN and NEXT_BIN and envvars.get("SER2NETWEB_SERVICE_TESTS") == "1"):
        print("SKIP a real service updating itself (Windows + Administrator + "
              "SER2NETWEB_SERVICE_TESTS=1, SER2NETWEB_STANDALONE_BIN and "
              "SER2NETWEB_STANDALONE_NEXT_BIN)")
        return
    import winreg

    w = winservice
    this, coming = exe_version(BIN), exe_version(NEXT_BIN)
    assert this == __version__ and newer(coming, this), (this, coming)
    assert RESULT_BY in ("app", "test"), RESULT_BY
    name = "s2n-upd-" + uuid.uuid4().hex[:6]
    # in %ProgramData%, where a service's data is: no account but SYSTEM and Administrators
    # can rename a folder above it (the installer refuses a data folder where one can)
    base = os.path.join(w.program_data(), "s2n update test " + uuid.uuid4().hex[:6])
    data, shim = os.path.join(base, "data dir"), os.path.join(base, "shim")
    mirror = os.path.join(base, "mirror")
    updates = install.updates_dir(data)
    log_path = os.path.join(updates, windows.LOG_NAME)
    exe = w.installed_exe_path(name)
    port = free_port()
    write_config(data, port, mirror=mirror)
    write_shim(shim)
    release_folder(mirror, coming, NEXT_BIN)
    write(os.path.join(updates, "test-result-by"), RESULT_BY.encode())
    w._harden(base, users_read=True)     # (also: Administrators own what the test made)

    def as_admins():
        # what this (elevated) account writes there belongs to Administrators, as what the
        # service writes belongs to SYSTEM: an account's own file is one its unelevated
        # programs could change
        icacls(updates, "/setowner", f"*{w.ADMINS_SID}", "/T", "/C", "/Q")

    def running():
        return "RUNNING" in sc("query", name).stdout

    def log_text():
        try:
            return read(log_path).decode("utf-8", "replace")
        except OSError:
            return ""

    def status():
        st, out = api(port, "GET", "/api/v1/updates")
        return out if st == 200 else {}

    def flag(file, on):
        path = os.path.join(updates, file)
        if on:
            write(path, coming.encode())
        else:
            install.remove(path)

    def update(label, fail_start=False, problem=False, nothing=False, second=False,
               auto=False):
        """One update to the "next" build, asked for through the REST API (`auto`: none,
        the mode auto installs it after a check now). Returns how the installer says it
        ended: (state, detail, request id)."""
        flag("test-fail-start", fail_start)
        flag("test-problem", problem)
        flag("test-no-result", nothing)
        as_admins()
        before = len(log_text())
        mark = time.time()
        # (the mode auto acts on what a check finds now: its sources' new settings)
        if auto or (status().get("latest") or {}).get("version") != coming:
            st, out = api(port, "POST", "/api/v1/updates")    # Check now
            assert st == 200 and (out.get("latest") or {}).get("version") == coming, (st, out)
            assert not auto or out.get("checked") is True, out
        # (refused while the update before is still being followed: 409 busy)
        answer = []

        def asked():
            st, out = api(port, "POST", "/api/v1/updates/install", {"version": coming})
            answer[:] = [st, out]
            return st == 202
        assert auto or wait_for(asked, 120), (label, answer)
        # the request's id, as the installer logs it when it starts
        found = wait_for(lambda: re.search(r"\[([0-9a-f]{16})\] update to ser2netweb "
                                           + re.escape(coming), log_text()[before:]), 300)
        assert found, (label, "the installer did not start", status().get("install"))
        rid = found.group(1)
        if not fail_start:
            assert wait_for(lambda: started(data, coming, mark), 240), \
                f"{label}: ser2netweb {coming} did not start as the service"
            if second:   # a second installer, while the first waits for the result
                staged = os.path.join(install.staged_dir(data, coming), ASSET_NAME)
                p = subprocess.run([staged, "--apply-update", "--data-dir", data,
                                    "--service-name", name], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=300,
                                   stdin=subprocess.DEVNULL, env=windows.clean_environment())
                assert p.returncode == 1, p.stdout + p.stderr
                assert "another update is being installed here" in log_text(), log_text()
            if RESULT_BY == "test" and not nothing:
                install.write_json(install.file_path(data, install.RESULT_FILE),
                                   install.new_result(rid, coming, [
                                       "mapping m1 does not run (the test says)"]
                                       if problem else []))
        ended = wait_for(lambda: re.search(
            rf"\[{rid}\] (installed|rolled-back|failed): (.*)", log_text()[before:]),
            install.HEALTH_TIMEOUT_S + 300)
        assert ended, (label, "the installer did not end", log_text()[before:][-3000:])
        state, detail = ended.group(1), ended.group(2)
        assert wait_for(lambda: lock_is_free(data), 60), "the installer still holds the lock"
        assert not os.path.exists(exe + ".old") and not os.path.exists(exe + ".new")
        # what the running ser2netweb makes of it (GET /api/v1/updates)
        def told():
            last = (status().get("install") or {}).get("last") or {}
            return last if last.get("state") == state and (last.get("at") or 0) >= mark \
                else None
        seen = wait_for(told, 180)
        assert seen and seen["version"] == coming, (label, state, status())
        return state, detail, mark

    def old_version_again(label, state, detail, mark, *words):
        assert state == install.ROLLED_BACK, (label, state, detail)
        for word in words:
            assert word in detail, (label, word, detail)
        assert "the previous version is running again" in detail, detail
        assert wait_for(lambda: started(data, this, mark), 120), \
            f"{label}: ser2netweb {this} did not start again"
        assert wait_for(running, 60) and wait_for(lambda: served_version(port) == this, 60), \
            (label, sc("query", name).stdout, served_version(port))
        assert sha256(exe) == sha256(BIN), f"{label}: the previous exe is not back"
        assert not os.path.exists(exe + ".previous"), "no update has succeeded yet"
        print(f"{label}: rolled back ({detail}); ser2netweb {this} runs again, with its "
              "accounts  OK")

    try:
        p = subprocess.run([BIN, "--install-service", "--service-name", name, "--data-dir",
                            data], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300, stdin=subprocess.DEVNULL)
        assert p.returncode == 0 and "is running" in p.stdout, p.stdout + p.stderr
        # the shim, in the service's own environment (the SCM reads it at each start)
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Services\{name}", 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "Environment", 0, winreg.REG_MULTI_SZ,
                              [f"SER2NETWEB_LIB_OVERRIDE={shim}"])
        assert wait_for(running, 120), sc("query", name).stdout
        since = time.time()
        assert sc("stop", name).returncode == 0
        assert wait_for(lambda: "STOPPED" in sc("query", name).stdout, 120)
        assert sc("start", name).returncode == 0
        assert wait_for(lambda: started(data, this, since), 120), "the shim is not loaded"
        assert wait_for(lambda: served_version(port) == this, 120), served_version(port)
        inst = wait_for(lambda: status().get("install"), 60)
        assert inst and inst["kind"] == "windows-service" and inst["available"] is True, inst
        print(f"service '{name}' installed from the exe ({this}), data in {data}; it installs "
              f"updates by itself ({inst['kind']}); the result is written by {RESULT_BY}  OK")

        state, detail, mark = update("a new version that does not start", fail_start=True)
        old_version_again("a new version that does not start", state, detail, mark,
                          f"ser2netweb {coming} was not installed", "did not reach RUNNING")
        state, detail, mark = update("a new version that finds a problem", problem=True)
        old_version_again("a new version that finds a problem", state, detail, mark,
                          "reports that it does not run as before",
                          "mapping m1 does not run (the test says)")
        began = time.time()
        state, detail, mark = update("a new version that reports nothing", nothing=True,
                                     second=True)
        old_version_again("a new version that reports nothing", state, detail, mark,
                          f"did not report within {install.HEALTH_TIMEOUT_S:g} s")
        assert time.time() - began >= install.HEALTH_TIMEOUT_S
        print("a second installer started meanwhile did nothing (the lock)  OK")

        # the update that works, by the mode auto: the service is stopped, config.json
        # says auto (the window any time, the folder compared with GitHub: the stand-in the
        # shim names), and the versions the rollbacks above failed with are forgotten (the
        # mode auto never tries one again by itself); started again, a check now finds the
        # release, and it is downloaded, verified and installed with no install call
        with FakeGitHub() as gh:
            gh.publish(coming, files={ASSET_NAME: read(os.path.join(mirror, ASSET_NAME))},
                       manifest=read(os.path.join(mirror, "update-manifest.json")),
                       sums=read(os.path.join(mirror, "SHA256SUMS")))
            write(os.path.join(updates, "test-github"), gh.url.encode())
            assert sc("stop", name).returncode == 0
            assert wait_for(lambda: "STOPPED" in sc("query", name).stdout, 120)
            config_path = os.path.join(data, "config.json")
            config = read_json(config_path)
            config["updates"] = {"mode": "auto", "require_github_match": True,
                                 "sources": [{"kind": "folder", "path": mirror}],
                                 "window": {"days": ["mon", "tue", "wed", "thu", "fri", "sat",
                                                     "sun"],
                                            "start": "00:00", "length_min": 1440}}
            write(config_path, json.dumps(config).encode())
            state_path = os.path.join(data, "update-state.json")
            kept = read_json(state_path) or {}
            kept.pop("failed", None)
            write(state_path, json.dumps(kept).encode())
            since = time.time()
            assert sc("start", name).returncode == 0
            assert wait_for(lambda: started(data, this, since), 120), "not started again"
            assert wait_for(lambda: served_version(port) == this, 120)
            state, detail, mark = update("the update, by the mode auto", auto=True)
            assert state == install.INSTALLED, (state, detail)
            seen = status()
            assert seen["mode"] == "auto" and seen["verification"].get("github") == "match", \
                seen
            with open(os.path.join(data, "audit.log"), encoding="utf-8",
                      errors="replace") as fh:
                assert any(line.split("\t")[2:3] == ["update_install"]
                           and line.rstrip("\n").split("\t")[-1] == "auto" for line in fh), \
                    "no update_install by auto in the audit log"
        assert wait_for(running, 60) and wait_for(lambda: served_version(port) == coming, 60), \
            (sc("query", name).stdout, served_version(port))
        assert started(data, coming, mark)
        assert sha256(exe) == sha256(NEXT_BIN) and sha256(exe + ".previous") == sha256(BIN)
        assert exe + ".previous" in detail, detail
        q = sc("qc", name).stdout
        assert exe in q and data in q and "AUTO_START" in q, q
        with open(os.path.join(data, "config.json"), encoding="utf-8") as fh:
            assert [u["username"] for u in json.load(fh)["users"]] == ["admin"], "config lost"
        with open(os.path.join(data, "all.log"), encoding="utf-8", errors="replace") as fh:
            assert "config.json is kept as backups/" in fh.read(), "no backup before the update"
        print(f"the update, by the mode auto: ser2netweb {coming} runs as the service with "
              f"the same data ({detail}); ser2netweb says so too: "
              f"{status()['install']['last']}  OK")
        jobs = sorted(set(re.findall(r"in a job object: [a-z ]+", log_text())))
        print(f"the installer outlived the service's stop each time ({'; '.join(jobs)})  OK")
        show("the installer's log", log_path, tail=20000)
    except BaseException:
        show("update.log", log_path, tail=12000)
        for file in ("test-started.json", install.PENDING_FILE, install.OUTCOME_FILE):
            show(file, os.path.join(updates, file))
        show("all.log", os.path.join(data, "all.log"))
        show("service.log", os.path.join(data, w.SERVICE_LOG))
        print(sc("query", name).stdout, sc("qc", name).stdout)
        print("program folder:", os.listdir(w.install_dir()) if os.path.isdir(w.install_dir())
              else "none")
        raise
    finally:
        p = subprocess.run([BIN, "--uninstall-service", "--service-name", name],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=300)
        print((p.stdout.strip() or p.stderr.strip()).splitlines()[-1:])
        gone = not os.path.exists(exe) and not os.path.exists(exe + ".previous")
        icacls(base, "/reset", "/T", "/C", "/Q")
        shutil.rmtree(base, ignore_errors=True)
    assert "1060" in sc("query", name).stdout, "the service is still registered"
    assert gone, "--uninstall-service left the exe or the one the update kept"
    print("uninstalled: the exe and the kept previous exe are gone  OK")


def main():
    # what the logs it shows hold ("3.2.0 → 3.2.1") must not stop it on a console of a
    # legacy code page (Windows: cp1252): such a character is written escaped
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="backslashreplace")
    if sys.argv[1:2] == ["--build-next"]:   # the CI job's step before the tests with the exe
        version = sys.argv[sys.argv.index("--build-version") + 1] \
            if "--build-version" in sys.argv[:-1] else next_version()
        build_exe(sys.argv[2], version)
        return
    test_command_and_environment()
    test_detached_start()
    test_installer_kinds()
    test_staged_release_checked()
    test_one_update_at_a_time()
    test_service_begins()
    test_apply_update_refuses()
    test_update_installed()
    test_update_rolled_back()
    test_winservice_exe_upgrade()
    test_exe_by_hand()
    failed = []
    for test in (test_real_exe_by_hand, test_real_service):   # (each on its own machinery:
        try:                                                  # one failing says nothing of
            test()                                            # the other)
        except Exception:
            traceback.print_exc()
            failed.append(test.__name__)
    assert not failed, f"failed: {', '.join(failed)}"
    print("\nPASS: a Windows service and an exe run by hand install an update themselves")


if __name__ == "__main__":
    main()
