"""Installing a release the update check found (ser2netweb/updates/: install/, guards.py,
selfcheck.py, the checker's install flow), with installers that only note what they are
asked (the Windows and the Linux installer have tests of their own) and a stand-in for
GitHub on 127.0.0.1: the real GitHub is never asked, nothing is installed on this machine.

  * which installer an installation has: none for a package manager's, a container's or
    a source tree's; pip's for a pip / pipx environment; the platform's for the
    standalone binary, asked with the Windows service's name;
  * a pip environment: the staged, verified wheel with the running Python (--user in the
    user's own packages), only where the environment can be written (not without pip, in
    a --target folder or a Python the system manages); a wheel that is not the verified
    one is not installed; the end of pip's output when it fails; the way back: the version
    that runs kept as a wheel of its own files before pip runs (one the real pip installs,
    into a scratch folder), installed again when the new version does not run as it did
    or was started twice before without finishing its check of itself;
  * what an installation would interrupt (a lent CAN adapter, a capture, a replay, a job,
    a timeline, a timed capture of a mapping, an import that waits), in both languages,
    and the clients it would disconnect;
  * the check of itself: what runs is noted, the new version waits for it to run again
    and writes result.json; the version that was to be replaced finds out what became of
    the update (rolled back, failed, nothing after ten minutes);
  * the flow: an admin's install() checks, downloads and verifies, keeps config.json,
    writes pending.json and request.json and only then calls the installer, one at a
    time; never another version than the one offered, the same or an older one, a
    refused release, a release without its approval when it could not be verified (who
    approved is kept in staged.json and the audit log), an installation that can't, or
    while it would interrupt something (unless forced); the mode download stages a
    release as soon as it is found, once, and never one that failed before; a failed or
    rolled-back installation is remembered, reported once and cleaned up; the new
    version reports itself at its first start, also with the mode off, and
    update_installed goes out once;
  * the REST API: `install` in GET /api/v1/updates (no folder, address or other path for
    any token), POST /api/v1/updates/install for an admin token only (202, 400, 403, 409),
    in openapi.json, API 1.6.0 with the feature update-install;
  * the pages: "Install" in the dashboard's banner and Settings -> Updates for admins,
    the step before it (what it interrupts, the approval), the progress the page asks
    for, how it ended; the reason and the command where the installation can't; what
    root's installer trusts; in Turkish too;
  * the command line: --update [--version X] [--from DIR] [--yes].

Run: python3 tests/updates/test_update_install.py
"""
import asyncio
import contextlib
import hashlib
import importlib
import io
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import ser2netweb

# an update goes to X.Y.Z only: a pre-release (X.Y.Z-rc.N) runs these tests as the release it leads to
ser2netweb.__version__ = ser2netweb.__version__.split("-")[0]
from tests._asgi import App, cookies, header
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, cli, i18n, layout
from ser2netweb.config import AppConfig, UpdateSettings, UpdateSource
from ser2netweb.state import AppState
from ser2netweb.updates import MANIFEST, SUMS, guards, howto, install, selfcheck, service, stage
from ser2netweb.updates.howto import _word
from ser2netweb.updates.install import pip as pipmod
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"
OLDER = "3.0.0"
PW = "update-install-pass-1"
CSRF = "update-install-csrf"
TOKENS = {role: f"s2n_{role}_token_for_the_install_tests"
          for role in ("viewer", "operator", "admin")}

# These tests' installation is a pip environment, whatever runs them (a source checkout
# here): the file a release has for it is the wheel. (A kind that is given stays as given.)
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


def wheel(version: str) -> str:
    return f"ser2netweb-{version}-py3-none-any.whl"


def in_json(path: str, ascii: bool = True) -> str:
    """`path` as it appears inside JSON text (a Windows path's backslashes doubled)."""
    return json.dumps(path, ensure_ascii=ascii)[1:-1]


def lane(name: str):
    """A platform's installer module, None where it can't be imported."""
    try:
        return importlib.import_module(f"ser2netweb.updates.install.{name}")
    except ImportError:
        return None


class Fake(install.Installer):
    """An installer that notes what it is asked. `then(data_dir, request)` runs in
    begin(): what the real one would do next."""

    def __init__(self, kind=install.LINUX_SYSTEMD, restarts=True, ok=True, why="", then=None):
        super().__init__(kind=kind, restarts=restarts)
        self.ok, self.why, self.then = ok, why, then
        self.calls: list = []
        self.seen: list = []

    def available(self):
        return self.ok, "" if self.ok else self.why

    def begin(self, data_dir, request):
        # what the contract promises an installer: both files are written, the staged
        # file is the verified one, and nobody holds the lock
        pending = install.read_pending(data_dir)
        asked = install.valid_request(install.read_json(
            install.file_path(data_dir, install.REQUEST_FILE)))
        staged = stage.read_staged(data_dir)
        assert pending is not None and asked == request, (pending, asked, request)
        assert pending["id"] == request["id"] and pending["to"] == request["version"]
        assert pending["from"] == request["from"] == __version__
        assert pending["installer"] == self.kind
        assert staged is not None and staged["asset"] == request["asset"], staged
        stage.verify_staged(data_dir, staged)
        with install.locked(data_dir):
            pass
        self.seen.append({"pending": pending, "staged": staged})
        self.calls.append(request)
        if self.then is not None:
            self.then(data_dir, request)


@contextlib.contextmanager
def installer(fake):
    """`fake` is this installation's installer inside the block."""
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


class Notifier:
    def __init__(self, events=("update_available", "update_installed", "update_failed")):
        self.settings = types.SimpleNamespace(enabled=True, events=list(events))
        self.sent: list = []

    def emit(self, event, key, mapping, detail="", **kw):
        if not self.settings.enabled or event not in self.settings.events:
            return False
        self.sent.append((event, key, detail))
        return True

    def of(self, event):
        return [s for s in self.sent if s[0] == event]


def make_state(tmp, **updates):
    cfg = AppConfig()
    cfg.updates = UpdateSettings(**updates)
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, service_name="", notifier=Notifier())
    st.lines, st.audits, st.backups = [], [], []
    st.log = st.lines.append
    st.audit = lambda ip, action, detail="", user="": st.audits.append((ip, action, detail, user))
    # (the backup of config.json: noted with whether the hand-over was still to come)
    st.store = types.SimpleNamespace(
        backup_current=lambda **_kw: st.backups.append(install.read_pending(tmp) is None)
        or "config-20261204T000000Z.json")
    return st


def checker(st, gh):
    c = service.UpdateChecker(st)
    c.api = c.site = gh.url
    return c


async def until(cond, timeout=10.0, what="it"):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what() if callable(what) else what}")
        await asyncio.sleep(0.02)


def refused(code, coro, *words):
    """Awaiting `coro` raises InstallRefused with that code (run inside a scenario)."""
    async def run():
        try:
            await coro
        except service.InstallRefused as e:
            assert e.code == code, (e.code, str(e))
            for word in words:
                assert word in str(e), (word, str(e))
            return e
        raise AssertionError(f"started, expected {code}")
    return run()


def files_of(data_dir):
    folder = install.updates_dir(data_dir)
    return sorted(n for n in os.listdir(folder)
                  if n not in ("staged", install.LOCK_FILE)) if os.path.isdir(folder) else []


# ---------------------------------------------------------------------------- installers
def test_installer_for():
    state = types.SimpleNamespace(service_name="line2")
    for kind in (layout.SOURCE, layout.PACKAGE, layout.HOMEBREW, layout.SNAP, layout.DISTRO,
                 layout.WINGET, layout.SCOOP, layout.CHOCOLATEY, howto.DOCKER):
        inst = install.installer_for(state, kind=kind, platform="linux")
        assert type(inst) is install.Installer and (inst.kind, inst.restarts) == ("", False)
        ok, why = inst.available()
        assert ok is False and "its own tool" in why, (kind, why)
        try:
            inst.begin("/data", {})
        except install.InstallError as e:
            assert str(e) == why
        else:
            raise AssertionError(f"{kind} installed something")
    inst = install.installer_for(state, kind=layout.PIP, platform="linux")
    assert isinstance(inst, pipmod.PipInstaller) and (inst.kind, inst.restarts) == ("pip", False)
    # no release binary for this system: no installer
    assert type(install.installer_for(state, kind=layout.STANDALONE,
                                      platform="darwin")) is install.Installer
    # the standalone binary: the platform's installer, asked with the service's name
    for name, platform, made in (("windows", "win32", Fake(install.WINDOWS_SERVICE)),
                                 ("linux", "linux", Fake(install.LINUX_SYSTEMD))):
        module = lane(name)
        if module is None:   # (the other platform's installer: not importable here)
            assert isinstance(install.installer_for(state, kind=layout.STANDALONE,
                                                    platform=platform), install.Unavailable)
            continue
        kept = getattr(module, "installer", None)
        asked: list = []
        module.installer = lambda *a, made=made, asked=asked: asked.append(a) or made
        try:
            got = install.installer_for(state, kind=layout.STANDALONE, platform=platform)
            assert got is made and asked == [("line2",) if name == "windows" else ()], asked
            if name == "windows":
                install.installer_for(types.SimpleNamespace(), kind=layout.STANDALONE,
                                      platform=platform)
                assert asked[-1] == ("",), "not a service: no name"
            module.installer = lambda *a: "no installer"
            got = install.installer_for(state, kind=layout.STANDALONE, platform=platform)
            assert isinstance(got, install.Unavailable) and got.available()[0] is False
            del module.installer   # a build without it says so
            got = install.installer_for(state, kind=layout.STANDALONE, platform=platform)
            assert isinstance(got, install.Unavailable) and "this build" in got.available()[1]
        finally:
            if kept is not None:
                module.installer = kept
            elif hasattr(module, "installer"):
                del module.installer
    assert install.RESTARTING == (install.WINDOWS_SERVICE, install.LINUX_SYSTEMD)
    print("installer_for: none for a package manager's, a container's or a source tree's "
          "installation; pip's; the platform's for the standalone binary, with the "
          "service's name  OK")


def test_pip():
    with tempfile.TemporaryDirectory() as tmp:
        site_dir = os.path.join(tmp, "venv", "lib", "site-packages")
        package = os.path.join(site_dir, "ser2netweb")
        os.makedirs(package)
        python = os.path.join(tmp, "venv", "bin", "python")
        kept = (pipmod.site.getsitepackages, pipmod.site.getusersitepackages,
                pipmod._has_pip, pipmod._externally_managed)
        pipmod.site.getsitepackages = lambda: [site_dir]
        pipmod.site.getusersitepackages = lambda: os.path.join(tmp, "user-site")
        pipmod._has_pip = lambda: True
        pipmod._externally_managed = lambda: False
        try:
            runs: list = []
            answers: list = []
            installed: list = []   # (what the wheel pip is given holds when it runs)

            def run(cmd, timeout):
                runs.append((cmd, timeout))
                if cmd[-1].endswith(".whl"):
                    with open(cmd[-1], "rb") as fh:
                        installed.append(fh.read())
                return answers.pop(0)
            inst = pipmod.PipInstaller(executable=python, package_dir=package, run=run)
            assert (inst.kind, inst.restarts) == (install.PIP, False)
            assert inst.available() == (True, "")
            data_dir = os.path.join(tmp, "data")
            folder = install.staged_dir(data_dir, "9.9.9")
            os.makedirs(folder)
            name = wheel("9.9.9")
            path = os.path.join(folder, name)
            content = b"the wheel of 9.9.9"
            with open(path, "wb") as fh:
                fh.write(content)
            asset = {"key": "wheel", "name": name, "size": len(content),
                     "sha256": hashlib.sha256(content).hexdigest()}
            request = install.new_request("9.9.9", asset, "admin", running="9.9.8")
            answers[:] = [(0, "Successfully installed ser2netweb-9.9.9\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            # pip is given a private copy of the staged wheel, checked (the data folder's
            # file can't change under it), which goes afterwards
            copy = runs[0][0][-1]
            assert runs[0] == ([python, "-c", pipmod._PIP, "install", "--upgrade", "--no-input",
                                "--disable-pip-version-check", copy], pipmod.PIP_TIMEOUT_S), runs
            assert os.path.basename(copy) == name and copy != path and installed == [content]
            assert not os.path.exists(os.path.dirname(copy)), "the copy goes"
            assert runs[1][0][:2] == [python, "-c"] and "ser2netweb" in runs[1][0][2]

            def fails(*words, req=request):
                before = len(runs)
                try:
                    inst.begin(data_dir, req)
                except install.InstallError as e:
                    for word in words:
                        assert word in str(e), (word, str(e))
                    return len(runs) - before
                raise AssertionError("installed")
            # pip fails: the end of what it wrote is the reason
            answers[:] = [(1, "Collecting starlette\n  Downloading ...\nERROR: Could not find "
                           "a version that satisfies the requirement starlette>=9\n")]
            assert fails("exit code 1", "Could not find a version") == 1
            long = "\n".join(f"line {i}" for i in range(2000)) + "\nERROR: the last line"
            assert pipmod.tail(long).startswith("… ") and pipmod.tail(long).endswith(
                "ERROR: the last line") and len(pipmod.tail(long)) <= pipmod.TAIL_CHARS + 2
            # pip says fine, but a new Python still finds the version before
            answers[:] = [(0, "ok\n"), (0, "9.9.8\n")]
            assert fails("still has ser2netweb 9.9.8") == 2
            # a wheel that is not the staged, verified one: pip is not run
            with open(path, "wb") as fh:
                fh.write(b"X" * len(content))
            assert fails("not the file that was verified") == 0
            os.remove(path)
            assert fails("can't be read") == 0
            if hasattr(os, "symlink") and os.name == "posix":
                real = os.path.join(tmp, "elsewhere.whl")
                with open(real, "wb") as fh:
                    fh.write(content)
                os.symlink(real, path)
                assert fails() == 0, "never through a link"
                os.remove(path)
            with open(path, "wb") as fh:
                fh.write(content)
            for change in ({"key": "linux-x64"}, {"name": "../" + name}, {"name": "x.tar.gz"}):
                bad = dict(request, asset={**asset, **change})
                assert fails("not the wheel", req=bad) == 0, change
            # the user's own packages: --user
            pipmod.site.getsitepackages = lambda: []
            pipmod.site.getusersitepackages = lambda: site_dir
            assert inst.available() == (True, "") and inst.command(path)[-2:] == ["--user", path]
            # where pip can't, or must not: the command the check shows stays
            pipmod.site.getusersitepackages = lambda: os.path.join(tmp, "user-site")
            ok, why = inst.available()
            assert not ok and "--target" in why, why
            assert fails("--target") == 0
            pipmod.site.getsitepackages = lambda: [site_dir]
            pipmod._has_pip = lambda: False
            assert "pip is not available" in inst.available()[1]
            pipmod._has_pip = lambda: True
            pipmod._externally_managed = lambda: True
            assert "EXTERNALLY-MANAGED" in inst.available()[1]
            pipmod._externally_managed = lambda: False
            if os.name == "posix" and os.geteuid() != 0:
                os.chmod(site_dir, 0o555)
                try:
                    ok, why = inst.available()
                    assert not ok and "can't be written" in why, why
                finally:
                    os.chmod(site_dir, 0o755)
            assert inst.available() == (True, "")
        finally:
            (pipmod.site.getsitepackages, pipmod.site.getusersitepackages,
             pipmod._has_pip, pipmod._externally_managed) = kept
    # a command that can't be started, and one that does not end (its time limit long
    # enough for a Python to start and print on a busy machine: run_all -j, coverage)
    code, said = pipmod._run([os.path.join(os.sep, "no", "such", "python")], 5.0)
    assert code == 127 and said, (code, said)
    code, said = pipmod._run([sys.executable, "-c", "import time; print('x', flush=True); "
                              "time.sleep(30)"], 5.0)
    assert code == 124 and "not finished" in said and "x" in said, (code, said)
    # a Ctrl-C (KeyboardInterrupt) while pip runs: pip goes on to its end, then the
    # interrupt goes on
    if os.name == "posix" and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        with tempfile.TemporaryDirectory() as tmp:
            done = os.path.join(tmp, "done")
            threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
            t0 = time.monotonic()
            try:
                pipmod._run([sys.executable, "-c", f"import time; time.sleep(1.5); "
                             f"open({done!r}, 'w').close()"], 30.0)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("the interrupt was lost")
            assert os.path.exists(done) and time.monotonic() - t0 >= 1.4, "pip ended first"
    print("pip: the staged, verified wheel with the running Python (--user in the user's own "
          "packages); not without pip, in a --target folder, a managed or a read-only "
          "environment; a wheel that is not the verified one is not installed; pip's last "
          "words when it fails  OK")


def _wheel(path, version, files, tag="py3-none-any"):
    """A wheel of a stand-in ser2netweb `version` with `files` ({path in the wheel: bytes})."""
    info = f"ser2netweb-{version}.dist-info"
    every = {**files,
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: ser2netweb\nVersion: "
                                 f"{version}\n".encode(),
             f"{info}/WHEEL": f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                              f"Tag: {tag}\n".encode(),
             f"{info}/top_level.txt": b"ser2netweb\n"}
    record = [f"{n},{pipmod._record_hash(d)},{len(d)}" for n, d in every.items()]
    record.append(f"{info}/RECORD,,")
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in every.items():
            zf.writestr(name, data)
        zf.writestr(f"{info}/RECORD", "\n".join(record) + "\n")
    return path


def _pip_installs(wheel_path, target):
    """pip itself installs the wheel into the folder `target` (no index, no dependency;
    compiled, as pip does by default): (exit code, what it said)."""
    return pipmod._run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-index",
                        "--no-input", "--disable-pip-version-check", "--target", target,
                        wheel_path], 300.0)


def test_pip_way_back():
    """pip / pipx: the version that runs is kept as a wheel before pip replaces it (from its
    own files, each as pip's RECORD has it), and installed again from there."""
    if pipmod._has_pip() is False:
        print("SKIP: pip's way back: no pip in this Python")
        return
    files = {"ser2netweb/__init__.py": b'__version__ = "9.9.8"\n',
             "ser2netweb/web/static/app.js": b"// the browser's part\n" * 50,
             "ser2netweb/locale/tr.json": '{"Save": "Kaydet"}\n'.encode()}
    with tempfile.TemporaryDirectory() as tmp:
        # pip installs 9.9.8 as it does (its RECORD, INSTALLER, compiled files)
        site_dir = os.path.join(tmp, "site-packages")
        original = _wheel(os.path.join(tmp, "ser2netweb-9.9.8-py3-none-any.whl"), "9.9.8", files)
        code, said = _pip_installs(original, site_dir)
        assert code == 0, said
        record = os.path.join(site_dir, "ser2netweb-9.9.8.dist-info", "RECORD")
        with open(record, encoding="utf-8") as fh:
            assert ".pyc," in fh.read(), "pip compiled it (and its RECORD says so)"
        with open(record, "a", encoding="utf-8") as fh:   # (a venv's console script)
            fh.write("../../../bin/ser2netweb,sha256=AAAA,12\n")
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        path, sha256, size = pipmod.wheel_of_installed(site_dir, "9.9.8", out)
        assert os.path.basename(path) == "ser2netweb-9.9.8-py3-none-any.whl", path
        with open(path, "rb") as fh:
            raw = fh.read()
        assert (hashlib.sha256(raw).hexdigest(), len(raw)) == (sha256, size)
        with zipfile.ZipFile(path) as zf:
            names = sorted(zf.namelist())
            record = zf.read("ser2netweb-9.9.8.dist-info/RECORD").decode()
        assert names == sorted([*files, "ser2netweb-9.9.8.dist-info/METADATA",
                                "ser2netweb-9.9.8.dist-info/WHEEL",
                                "ser2netweb-9.9.8.dist-info/top_level.txt",
                                "ser2netweb-9.9.8.dist-info/RECORD"]), names
        assert "INSTALLER" not in record and "ser2netweb-9.9.8.dist-info/RECORD,," in record
        # ... which pip installs as it installed the original
        again = os.path.join(tmp, "again")
        code, said = _pip_installs(path, again)
        assert code == 0, said
        for name, data in files.items():
            with open(os.path.join(again, *name.split("/")), "rb") as fh:
                assert fh.read() == data, name
        # what it refuses to keep: another version, a file changed since, none at all
        for args, words in (((site_dir, "9.9.7", out), "has ser2netweb 9.9.8, not 9.9.7"),
                            ((os.path.join(tmp, "nothing"), "9.9.8", out), "no ser2netweb")):
            try:
                pipmod.wheel_of_installed(*args)
            except install.InstallError as e:
                assert words in str(e), (words, str(e))
            else:
                raise AssertionError(args)
        changed = os.path.join(site_dir, "ser2netweb", "locale", "tr.json")
        with open(changed, "ab") as fh:
            fh.write(b" ")
        try:
            pipmod.wheel_of_installed(site_dir, "9.9.8", out)
        except install.InstallError as e:
            assert "ser2netweb/locale/tr.json was changed after pip installed it" in str(e), e
        else:
            raise AssertionError("a changed file was kept")
        with open(changed, "wb") as fh:
            fh.write(files["ser2netweb/locale/tr.json"])

        # the installer: kept before pip runs, previous.json; installed again from there
        runs: list = []
        answers: list = []

        given: list = []   # (what the wheel pip is given holds when it runs)
        timeouts: list = []

        def run(cmd, timeout):
            runs.append(cmd)
            timeouts.append(timeout)
            if cmd[-1].endswith(".whl"):
                with open(cmd[-1], "rb") as fh:
                    given.append(fh.read())
            return answers.pop(0)
        python = os.path.join(tmp, "venv", "bin", "python")
        inst = pipmod.PipInstaller(executable=python,
                                   package_dir=os.path.join(site_dir, "ser2netweb"), run=run)
        kept = (pipmod.site.getsitepackages, pipmod.site.getusersitepackages,
                pipmod._has_pip, pipmod._externally_managed)
        pipmod.site.getsitepackages = lambda: [site_dir]
        pipmod.site.getusersitepackages = lambda: os.path.join(tmp, "user-site")
        pipmod._has_pip = lambda: True
        pipmod._externally_managed = lambda: False
        try:
            data_dir = os.path.join(tmp, "data")
            staged = install.staged_dir(data_dir, "9.9.9")
            os.makedirs(staged)
            new = _wheel(os.path.join(staged, wheel("9.9.9")), "9.9.9", files)
            with open(new, "rb") as fh:
                content = fh.read()
            asset = {"key": "wheel", "name": wheel("9.9.9"), "size": len(content),
                     "sha256": hashlib.sha256(content).hexdigest()}
            request = install.new_request("9.9.9", asset, "admin", running="9.9.8")
            folder = pipmod.previous_dir(data_dir)
            os.makedirs(folder)
            os.chmod(folder, 0o700)   # (as keep() makes it: this account's own)
            with open(os.path.join(folder, "ser2netweb-9.9.7-py3-none-any.whl"), "wb") as fh:
                fh.write(b"the copy of the update before")
            answers[:] = [(0, "Successfully installed ser2netweb-9.9.9\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            keep = pipmod.read_kept(data_dir)
            assert keep is not None, inst.notes
            assert (keep["version"], keep["name"], keep["request"]) == (
                "9.9.8", "ser2netweb-9.9.8-py3-none-any.whl", request["id"]), keep
            assert sorted(os.listdir(folder)) == ["previous.json",
                                                  "ser2netweb-9.9.8-py3-none-any.whl"]
            assert inst.notes == [f"9.9.8 is kept as {os.path.join(folder, keep['name'])}, "
                                  "for the way back"], inst.notes
            assert os.path.basename(runs[0][-1]) == wheel("9.9.9") and runs[0][-1] != new
            assert given == [content] and len(runs) == 2
            # the way back: a private copy of the kept wheel, checked, is installed
            pending = install.new_pending(request, install.PIP, {})
            runs.clear()
            given.clear()
            answers[:] = [(0, "Successfully installed ser2netweb-9.9.8\n"), (0, "9.9.8\n")]
            back = inst.roll_back(data_dir, pending)
            assert back == os.path.join(folder, keep["name"])
            copy = runs[0][-1]
            assert runs[0] == [python, "-c", pipmod._PIP, "install", "--force-reinstall", "--no-deps",
                               "--no-index", "--no-input", "--disable-pip-version-check",
                               copy], runs
            assert copy != back and os.path.basename(copy) == keep["name"]
            with open(back, "rb") as fh:
                assert given == [fh.read()]
            assert not os.path.exists(copy), "the copy goes"
            assert pipmod.back_command(data_dir, "9.9.8", python) == \
                f"{_word(python)} -m pip install --force-reinstall --no-deps {_word(back)}"
            assert pipmod.back_command(data_dir, "9.9.7", python) == \
                f"{_word(python)} -m pip install ser2netweb==9.9.7", "no copy of that one"

            def refused(*words, req=pending, pops=0):
                before = len(runs)
                try:
                    inst.roll_back(data_dir, req)
                except install.InstallError as e:
                    for word in words:
                        assert word in str(e), (word, str(e))
                    assert len(runs) - before == pops, runs
                    return
                raise AssertionError("rolled back")
            answers[:] = [(1, "ERROR: nothing\n")]
            refused("pip could not install", "exit code 1", "ERROR: nothing", pops=1)
            answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
            refused("this environment has ser2netweb 9.9.9", pops=2)
            refused("no copy of 9.9.8 was kept", req=dict(pending, id="0" * 16))
            refused("no copy of 9.9.7 was kept", req=dict(pending, **{"from": "9.9.7"}))
            with open(back, "ab") as fh:
                fh.write(b"X")
            refused("the kept copy of 9.9.8 is not the one kept")
            # a copy that can't be made: the update goes on without the way back, and says so
            with open(changed, "ab") as fh:
                fh.write(b" ")
            runs.clear()
            answers[:] = [(0, "Successfully installed ser2netweb-9.9.9\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            assert len(runs) == 2 and pipmod.read_kept(data_dir) is None
            assert inst.notes[0].startswith("WARNING: 9.9.8 could not be kept for the way back"
                                            " (ser2netweb/locale/tr.json was changed after pip "
                                            "installed it): should 9.9.9 not run as it did, it "
                                            "is not rolled back"), inst.notes
            with open(changed, "wb") as fh:
                fh.write(files["ser2netweb/locale/tr.json"])
            # ... nor a fault nobody thought of: the update goes on, said
            real_wheel_of = pipmod._wheel_of
            pipmod._wheel_of = lambda *a: (_ for _ in ()).throw(ValueError("odd RECORD"))
            try:
                answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
                inst.begin(data_dir, request)
            finally:
                pipmod._wheel_of = real_wheel_of
            assert "(ValueError: odd RECORD)" in inst.notes[0], inst.notes
            # what lies outside the site folder (a console script, a drive's path) is no
            # file of the wheel's
            for rel in ("../../../bin/ser2netweb", "/usr/bin/x", "C:/Python/Scripts/x.exe",
                        "c:\\\\x", "\\\\server\\\\x"):
                assert pipmod._outside(rel), rel
            assert not pipmod._outside("ser2netweb/web/static/app.js")
            # written as the data folder's owner where root runs it (as_owner); in it only
            # ser2netweb's wheels and its own temporary files go
            entered: list = []

            @contextlib.contextmanager
            def owner():
                entered.append(True)
                yield
            inst.as_owner = owner
            for left in ("notes.txt", "ser2netweb-9.9.7-py3-none-any.whl",
                         "previous.json.0123abcd.tmp"):
                with open(os.path.join(folder, left), "wb") as fh:
                    fh.write(b"x")
            answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            assert entered == [True] and "is kept as" in inst.notes[0], inst.notes
            assert sorted(os.listdir(folder)) == ["notes.txt", "previous.json",
                                                  "ser2netweb-9.9.8-py3-none-any.whl"]
            inst.as_owner = None
            if os.name == "posix":
                # never through a link: previous/ (or the kept wheel) a link is not used,
                # and nothing is written or removed where it points
                elsewhere = os.path.join(tmp, "elsewhere")
                os.makedirs(elsewhere)
                with open(os.path.join(elsewhere, "ser2netweb-1.0.0-py3-none-any.whl"),
                          "wb") as fh:
                    fh.write(b"someone else's")
                shutil.rmtree(folder)
                os.symlink(elsewhere, folder)
                answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
                inst.begin(data_dir, request)
                assert "never through a link" in inst.notes[0], inst.notes
                assert os.listdir(elsewhere) == ["ser2netweb-1.0.0-py3-none-any.whl"]
                assert pipmod.read_kept(data_dir) is None
                refused("can't be used", "never through a link")
                os.remove(folder)
                answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
                inst.begin(data_dir, request)
                os.rename(back, back + ".real")
                os.symlink(back + ".real", back)
                refused("the kept copy of 9.9.8 can't be read")
                os.remove(back)
                os.rename(back + ".real", back)
                # this account's own, and nobody else may write it
                os.chmod(folder, 0o777)
                assert pipmod.read_kept(data_dir) is None
                refused("not this account's own, or others can write it")
                answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
                inst.begin(data_dir, request)
                assert "others can write it" in inst.notes[0], inst.notes
                os.chmod(folder, 0o700)
                # the wheel's own mode is not asked (its SHA-256 is previous.json's, which
                # nobody else may write): one an earlier build left 0664 is used
                os.chmod(back, 0o664)
                answers[:] = [(0, "ok\n"), (0, "9.9.8\n")]
                timeouts.clear()
                inst.roll_back(data_dir, pending)
                assert timeouts == [pipmod.ROLLBACK_TIMEOUT_S, 60.0], timeouts
                kept_file = os.path.join(folder, "previous.json")
                os.chmod(kept_file, 0o664)
                refused("no copy of 9.9.8 was kept")
                os.chmod(kept_file, 0o600)
                # copies are written 0600, whatever the umask
                old_umask = os.umask(0)
                try:
                    answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
                    inst.begin(data_dir, request)
                finally:
                    os.umask(old_umask)
                assert stat.S_IMODE(os.stat(back).st_mode) == 0o600
                assert stat.S_IMODE(os.stat(kept_file).st_mode) == 0o600
                # a FIFO in the staged wheel's place is no file, and holds nobody
                os.remove(new)
                os.mkfifo(new)
                t0 = time.monotonic()
                try:
                    inst.begin(data_dir, request)
                except install.InstallError as e:
                    assert "the staged wheel is not a regular file" in str(e), e
                else:
                    raise AssertionError("a FIFO was installed")
                assert time.monotonic() - t0 < 10
        finally:
            (pipmod.site.getsitepackages, pipmod.site.getusersitepackages,
             pipmod._has_pip, pipmod._externally_managed) = kept
    print("pip's way back: the version that runs kept as a wheel of its own files (each as "
          "pip's RECORD has it; one pip installs as the original) before pip runs; installed "
          "again with --force-reinstall --no-deps --no-index from a private copy; a copy that "
          "is not the one kept, another update's or none: not; previous/ or the copy a link, "
          "not this account's own or writable by others: not used; only ser2netweb's wheels "
          "removed there; written as the data folder's owner (as_owner); can't be kept, for "
          "whatever reason: the update goes on, said  OK")


# ---------------------------------------------------------------------------- guards
def test_guards():
    m1 = types.SimpleNamespace(id="m1", name="Line 1")
    m2 = types.SimpleNamespace(id="m2", name="Line 2")
    rows = [{"id": "b1", "name": "Bench", "state": "lent", "sessions": []},
            {"id": "b2", "name": "Rig", "state": "running", "sessions": [1, 2, 3],
             "lend": {"lent": False},
             "jobs": [{"id": "t1", "kind": "capture", "user": "op", "state": "running"},
                      {"id": "t2", "kind": "replay", "user": "op", "state": "running"},
                      {"id": "t3", "kind": "id-sweep", "user": "op", "state": "running"}]},
            {"id": "b3", "name": "Idle", "state": "running", "sessions": [],
             "lend": {"lent": True}}]
    timelines = [types.SimpleNamespace(finished=True), types.SimpleNamespace(finished=False)]
    state = types.SimpleNamespace(
        config=types.SimpleNamespace(mappings=[m1, m2], can_buses=[1, 2, 3]),
        can=types.SimpleNamespace(snapshot=lambda: rows, records=types.SimpleNamespace(
            timeline_jobs=lambda: timelines)),
        captures=types.SimpleNamespace(left=lambda m: 120.0 if m.id == "m2" else None),
        pending_imports={"new": {"created": time.monotonic(), "user": "op"},
                         "old": {"created": time.monotonic() - 1000.0, "user": "gone"}},
        supervisor=types.SimpleNamespace(all_status=lambda: {
            "m1": {"state": "running", "client_count": 2}, "m2": {"client_count": 1},
            "m3": {"client_count": "many"}}))
    busy = guards.busy(state)
    assert busy == [
        "CAN bus “Bench”: its adapter is lent out over USB/IP.",
        "CAN bus “Rig”: a capture is running.",
        "CAN bus “Rig”: a replay is running.",
        "CAN bus “Rig”: a job is running (id-sweep).",
        "CAN bus “Idle”: its adapter is lent out over USB/IP.",
        "A serial + CAN timeline is being recorded.",
        "Mapping “Line 2”: a timed capture is running.",
        "A mappings import was uploaded and waits to be confirmed (op)."], busy
    assert guards.counts(state) == {"clients": 3, "can_clients": 3}
    token = i18n.set_language("tr")
    try:
        tr = guards.busy(state)
        assert tr[0] == "“Bench” CAN hattı: adaptörü USB/IP üzerinden ödünç verilmiş." \
            and len(tr) == len(busy) and not set(tr) & set(busy), tr
    finally:
        i18n.reset(token)
    # nothing runs; a state that lacks what is asked (a test's stand-in) is not looked at
    idle = types.SimpleNamespace(config=AppConfig(), pending_imports={})
    assert guards.busy(idle) == [] and guards.counts(idle) == {"clients": 0, "can_clients": 0}
    broken = types.SimpleNamespace(
        config=types.SimpleNamespace(mappings=[m1], can_buses=[1]),
        can=types.SimpleNamespace(snapshot=lambda: 1 / 0),
        captures=types.SimpleNamespace(left=lambda m: 1 / 0))
    assert guards.busy(broken) == [], "a status that can't be read stops no update"
    print("guards: a lent CAN adapter, a capture, a replay, a job, a timeline, a mapping's "
          "timed capture, an import that waits (not one that expired); the clients, for "
          "information; in Turkish  OK")


# ---------------------------------------------------------------------------- self-check
class Engine:
    """A stand-in for what the check of itself looks at: mappings, CAN buses, the UI."""

    def __init__(self):
        self.mappings = {"m1": types.SimpleNamespace(id="m1", name="Line 1", enabled=True),
                         "m2": types.SimpleNamespace(id="m2", name="Line 2", enabled=True)}
        self.buses = {"b1": types.SimpleNamespace(id="b1", name="Bench", enabled=True)}
        self.status = {"m1": {"state": "running"}, "m2": {"state": "running"}}
        self.rows = [{"id": "b1", "name": "Bench", "state": "running"}]
        self.config = types.SimpleNamespace(
            get_mapping=self.mappings.get, get_can_bus=self.buses.get,
            can_buses=list(self.buses.values()), mappings=list(self.mappings.values()))
        self.supervisor = types.SimpleNamespace(all_status=lambda: self.status)
        self.can = types.SimpleNamespace(snapshot=lambda: self.rows)
        self.lines, self.audits = [], []
        self.log = self.lines.append
        self.audit = lambda ip, action, detail="", user="": self.audits.append(
            (ip, action, detail, user))
        self.notifier = Notifier()


def test_selfcheck():
    e = Engine()
    e.status["m3"] = {"state": "device-missing"}
    snap = selfcheck.snapshot(e)
    assert snap == {"mappings": ["m1", "m2"], "can_buses": ["b1"]}, snap
    assert selfcheck.snapshot(types.SimpleNamespace(config=AppConfig())) == {
        "mappings": [], "can_buses": []}
    assert selfcheck.unmet(e, snap) == []
    e.status["m2"] = {"state": "error", "last_error": "could not open port /dev/ttyUSB7"}
    e.rows[0] = {"id": "b1", "name": "Bench", "state": "adapter-missing", "error": "no adapter"}
    assert selfcheck.unmet(e, snap) == [
        "the mapping 'Line 2' does not run (error: could not open port /dev/ttyUSB7)",
        "the CAN bus 'Bench' is not up (adapter-missing: no adapter)"], selfcheck.unmet(e, snap)
    # switched off or removed since: not expected to run
    e.mappings["m2"].enabled = False
    del e.buses["b1"]
    assert selfcheck.unmet(e, snap) == []
    e.mappings["m2"].enabled = True
    del e.status["m2"]
    assert selfcheck.unmet(e, snap) == ["the mapping 'Line 2' does not run (not started)"]
    # it runs from when it listens: not before its port was opened (or a client has to open it)
    e.status["m2"] = {"state": "running", "device": "", "waiting": False}
    assert selfcheck.unmet(e, snap) == ["the mapping 'Line 2' has not opened its serial port "
                                        "yet"], selfcheck.unmet(e, snap)
    e.status["m2"]["waiting"] = True
    assert selfcheck.unmet(e, snap) == []
    e.status["m2"] = {"state": "running", "device": "/dev/ttyUSB7", "waiting": False}
    assert selfcheck.unmet(e, snap) == []
    e.status["m2"] = {"state": "running"}
    # the admin UI must listen, where there is one
    e.admin_guard = types.SimpleNamespace(server=None)
    assert selfcheck.unmet(e, snap) == ["the admin UI does not listen"]
    e.admin_guard.server = types.SimpleNamespace(started=True)
    assert selfcheck.unmet(e, snap) == []

    with tempfile.TemporaryDirectory() as tmp:
        request = install.new_request(__version__, {"key": "wheel", "name": wheel(__version__),
                                                    "sha256": "a" * 64, "size": 1},
                                      "admin", running=OLDER)
        pending = install.new_pending(request, install.LINUX_SYSTEMD, snap)
        assert install.valid_pending(pending) is pending
        for change in ({"id": "x"}, {"to": "3.3"}, {"to": "3.3.1-rc.1"}, {"from": 7},
                       {"started_at": "now"}, {"started_at": True}, {"snapshot": []},
                       {"snapshot": {"mappings": [1], "can_buses": []}},
                       {"snapshot": {"mappings": []}}, {"installer": None}):
            assert install.valid_pending({**pending, **change}) is None, change

        async def checks():
            # everything runs again a moment later: ok at once, well before the limit
            e.status["m2"] = {"state": "starting"}
            asyncio.get_running_loop().call_later(
                0.2, lambda: e.status.update(m2={"state": "running"}))
            t = time.monotonic()
            assert await selfcheck.check(e, pending, timeout=10.0, poll=0.05) == []
            assert 0.15 < time.monotonic() - t < 5.0
            # it never does: the problems, at the limit
            e.status["m2"] = {"state": "reconnecting"}
            t = time.monotonic()
            problems = await selfcheck.check(e, pending, timeout=0.3, poll=0.05)
            assert problems == ["the mapping 'Line 2' does not run (reconnecting)"], problems
            assert 0.25 < time.monotonic() - t < 3.0
            return problems
        problems = asyncio.run(checks())
        os.makedirs(install.updates_dir(tmp))
        result = selfcheck.write_result(tmp, pending, problems)
        assert result == install.read_result(tmp, pending["id"]) and result["ok"] is False
        assert result["version"] == __version__ and result["problems"] == problems
        assert install.read_result(tmp, "0" * 16) is None, "another request's"

        # the version that was to be replaced: what became of the update
        old = dict(pending, **{"from": __version__, "to": MINOR})
        os.remove(install.file_path(tmp, install.RESULT_FILE))
        assert selfcheck.ended(tmp, old) is None, "its installer may still be at work"
        out = install.file_path(tmp, install.OUTCOME_FILE)
        install.write_json(out, install.new_outcome({"id": "f" * 16}, install.ROLLED_BACK, "x"))
        assert selfcheck.ended(tmp, old) is None, "another request's outcome"
        asked = {"id": old["id"], "from": __version__, "version": MINOR}
        install.write_json(out, install.new_outcome(asked, install.ROLLED_BACK,
                                                    "the service did not start"))
        assert selfcheck.ended(tmp, old) == ("rolled-back", "the service did not start")
        selfcheck.write_result(tmp, old, problems)   # (what the new version said of itself)
        assert selfcheck.ended(tmp, old) == (
            "rolled-back", f"the service did not start: {problems[0]}")
        install.write_json(out, install.new_outcome(asked, install.FAILED, ""))
        assert selfcheck.ended(tmp, old) == (
            "failed", f"the new version reported: {problems[0]}")
        os.remove(install.file_path(tmp, install.RESULT_FILE))
        assert selfcheck.ended(tmp, old) == ("failed", "the installer gave no reason")
        install.write_json(out, install.new_outcome(asked, install.INSTALLED, ""))
        state, why = selfcheck.ended(tmp, old)
        assert state == "failed" and f"but {__version__} runs" in why, why
        os.remove(out)
        # (from the hand-over's own time: a slow machine spends seconds on the checks above)
        late = float(old["started_at"]) + install.PENDING_STALE_S + 1
        assert selfcheck.ended(tmp, old, now=late - 5) is None
        state, why = selfcheck.ended(tmp, old, now=late)
        assert state == "failed" and "did not report anything within 10 minutes" in why, why
        state, why = selfcheck.ended(tmp, dict(old, installer=install.PIP), now=late)
        assert state == "failed" and f"{__version__} still runs after the restart" in why, why
        assert install.stale(old, now=old["started_at"] - 700), "a clock that was set back"

    selfcheck.report_installed(e, pending)
    assert e.notifier.sent == [("update_installed", f"update:{__version__}",
                                f"{OLDER} → {__version__}")], e.notifier.sent
    assert e.audits[-1][:2] == ("local", "update_installed") and pending["id"] in e.audits[-1][2]
    assert pending["id"] in e.lines[-1] and "what ran before runs again" in e.lines[-1]
    selfcheck.report_failed(e, old, install.ROLLED_BACK, "it did not start")
    assert e.notifier.sent[-1] == ("update_failed", f"update:{MINOR}",
                                   f"{__version__} → {MINOR}: failed and was rolled back: it "
                                   "did not start"), e.notifier.sent[-1]
    assert e.lines[-1].startswith("WARNING: updates: request") and e.audits[-1][1] == \
        "update_failed"
    n = len(e.notifier.sent)
    selfcheck.report_failed(e, old, install.FAILED, "why", notify=False)
    assert len(e.notifier.sent) == n and e.audits[-1][2].startswith(
        f"{__version__} → {MINOR}: failed: why")
    print("the check of itself: what runs is noted; the new version waits for it to run "
          "again (at most its limit) and writes result.json; the old one learns what became "
          "of the update: rolled back, failed, nothing after ten minutes; reported once  OK")


# ---------------------------------------------------------------------------- the flow
def test_install_flow():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        st = make_state(tmp)

        async def scenario():
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                # notify: found, shown, nothing fetched
                assert not os.path.exists(install.updates_dir(tmp)), "nothing is downloaded"
                await c.refresh(force=True)
                status = c.status()["install"]
                assert status == {"available": True, "why": "", "kind": "linux-systemd",
                                  "restarts": True, "state": "idle", "version": "",
                                  "detail": "", "progress": None, "staged": None,
                                  "last": None, "auto": None}, status
                # never another version than the one offered: the same, an older one
                await refused("not-found", c.install(PATCH, by="admin"), f"offers {MINOR}")
                await refused("not-found", c.install(__version__, by="admin"))
                await refused("not-found", c.install(OLDER, by="admin"))
                await refused("not-found", c.install("../" + MINOR, by="admin"))
                assert not fake.calls and not os.path.exists(install.updates_dir(tmp))
                n = len(gh.requests)
                out = await c.install(MINOR, by="admin", ip="10.0.0.9")
                assert out["state"] == "downloading" and out["version"] == MINOR, out
                # one at a time
                await refused("busy", c.install(MINOR, by="someone-else"), "already")
                await c.wait_installing()
                assert len(fake.calls) == 1 and st.backups == [True], \
                    "config.json is kept once, before the hand-over"
                request = fake.calls[0]
                assert request["version"] == MINOR and request["requested_by"] == "admin"
                assert request["from"] == __version__ and request["service"] == ""
                assert request["asset"]["key"] == "wheel" and request["asset"]["name"] == \
                    wheel(MINOR)
                assert fake.seen[0]["pending"]["snapshot"] == {"mappings": [], "can_buses": []}
                assert fake.seen[0]["staged"]["verification"]["file_attestation"] == "ok"
                assert any(f"/files/v{MINOR}/{wheel(MINOR)}" in p
                           for _m, p, _h in gh.requests[n:]), "fetched at the admin's click"
                status = c.install_status()
                assert status["state"] == "installing" and status["version"] == MINOR, status
                assert status["staged"] == {"version": MINOR, "state": "available",
                                            "source": "github", "approved": False,
                                            "staged_at": fake.seen[0]["staged"]["staged_at"]}
                assert st.audits == [("10.0.0.9", "update_install",
                                      f"{__version__} → {MINOR} (linux-systemd, request "
                                      f"{request['id']})", "admin")], st.audits
                assert any(request["id"] in line and "installing ser2netweb" in line
                           for line in st.lines), st.lines
                assert any("config.json is kept as backups/" in line for line in st.lines)
                await refused("busy", c.install(MINOR, by="admin"), "already")
                # the installer refuses (nothing changed): said, remembered, cleaned up
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome(request, install.FAILED,
                                                       "the release is not newer"))
                await until(lambda: c.install_status()["state"] == "failed", what="the outcome")
                status = c.install_status()
                assert status["detail"] == "the release is not newer" and status["staged"] is None
                assert status["last"]["state"] == "failed" and status["last"]["version"] == MINOR
                assert status["last"]["from"] == __version__
                assert files_of(tmp) == [] and stage.read_staged(tmp) is None, files_of(tmp)
                saved = service.load_state(c.path)
                assert saved["failed"][0]["version"] == MINOR and saved["failed"][0][
                    "reason"] == "the release is not newer", saved["failed"]
                assert saved["last"]["id"] == request["id"] and saved["last"]["to"] == MINOR
                assert c.failed_before(MINOR)["reason"] == "the release is not newer"
                assert c.failed_before(MAJOR) is None
                assert st.notifier.of("update_failed") == [
                    ("update_failed", f"update:{MINOR}",
                     f"{__version__} → {MINOR}: failed: the release is not newer")]
                assert st.audits[-1][:2] == ("local", "update_failed")
                # an admin may try the version again
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                assert len(fake.calls) == 2 and c.install_status()["state"] == "installing"
                # rolled back, and the new version had said why: one notification, its own
                second = fake.calls[1]
                selfcheck.write_result(tmp, fake.seen[1]["pending"],
                                       ["the mapping 'Line 1' does not run (error)"])
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome(second, install.ROLLED_BACK,
                                                       "the new version was not healthy"))
                await until(lambda: c.install_status()["state"] == "rolled-back")
                assert c.install_status()["detail"] == (
                    "the new version was not healthy: the mapping 'Line 1' does not run "
                    "(error)")
                assert len(st.notifier.of("update_failed")) == 1, "the new version told already"
                assert len(service.load_state(c.path)["failed"]) == 1, "once per version"
                assert files_of(tmp) == []
                await c.stop()
        asyncio.run(scenario())
    print("install(): only the version offered; download, verify, the backup, pending.json "
          "and request.json, then the installer, one at a time; a refusal or a rollback is "
          "remembered, reported once and cleaned up; an admin may try again  OK")


def test_install_refusals():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir)
        mirror = os.path.join(tmp, "the share")
        os.makedirs(mirror)
        files, manifest, sums = release_files(MINOR)
        for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
            with open(os.path.join(mirror, name), "wb") as fh:
                fh.write(data)

        async def scenario():
            # off: nothing is installed
            st = make_state(data_dir, mode="off")
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await refused("off", c.install(MINOR, by="admin"))
            # an installation that can't; a release that does not update from this version
            gh.publish(MINOR)
            st = make_state(data_dir)
            with installer(Fake(kind=install.PIP, restarts=False, ok=False,
                                why="the environment can't be written")):
                c = checker(st, gh)
                await c.check()
                await refused("not-installable", c.install(MINOR, by="admin"),
                              "can't be written")
            with installer(install.Installer()):
                c = checker(st, gh)
                await c.check()
                await refused("not-installable", c.install(MINOR, by="admin"), "own tool")
            assert not os.path.exists(install.updates_dir(data_dir))
            with installer(fake):
                c = checker(st, gh)
                await c._load()
                await c.check()
                c.result["problems"] = [{"code": "min-from", "args": [MINOR, "9.0.0"]}]
                await refused("not-installable", c.install(MINOR, by="admin"), "by hand")
                c.result["problems"] = []
                # what it would interrupt: not without force
                st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
                e = await refused("busy", c.install(MINOR, by="admin"), "interrupt")
                assert e.busy == ["A mappings import was uploaded and waits to be confirmed "
                                  "(op)."], e.busy
                assert not fake.calls
                # an update that is under way (another process's): not a second one (one
                # from this version is followed as its own: test_after_a_restart)
                st.pending_imports = {}
                os.makedirs(install.updates_dir(data_dir), exist_ok=True)
                other = install.new_request(MINOR, {"key": "wheel", "name": wheel(MINOR),
                                                    "sha256": "a" * 64, "size": 1}, "cli",
                                            running=OLDER)
                install.write_json(install.file_path(data_dir, install.PENDING_FILE),
                                   install.new_pending(other, install.PIP, {}))
                await refused("busy", c.install(MINOR, by="admin"), "under way")
                os.remove(install.file_path(data_dir, install.PENDING_FILE))
                st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
                await c.install(MINOR, by="admin", force=True)
                await c.wait_installing()
                assert len(fake.calls) == 1 and st.audits[-1][2].endswith(", forced)"), st.audits
                await c.stop()
            # a refused release is never installed
            install.clean_up(data_dir)
            stage.remove_staged(data_dir)
            every = gh.publish(MAJOR)
            gh.releases[f"v{MAJOR}"]["files"][wheel(MAJOR)] = b"y" * len(every[wheel(MAJOR)])
            st = make_state(data_dir)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                assert c.result["state"] == "rejected"
                await refused("not-found", c.install(MAJOR, by="admin"), "offers no release")
            # a release that could not be verified completely: only with the approval
            gh.down = True
            st = make_state(data_dir, sources=[UpdateSource("folder", path=mirror)])
            fake = Fake(kind=install.PIP, restarts=False)
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                assert c.result["state"] == "unverified", c.result
                await refused("approval-needed", c.install(MINOR, by="admin"), "approve")
                assert not fake.calls and stage.read_staged(data_dir) is None
                await c.install(MINOR, by="Ayşe", ip="10.0.0.7", approve_unverified=True)
                await c.wait_installing()
                assert len(fake.calls) == 1
                staged = stage.read_staged(data_dir)
                assert staged["state"] == "unverified" and staged["approved_by"] == "Ayşe"
                assert fake.seen[0]["staged"]["approved_by"] == "Ayşe", "before the installer"
                approve = [a for a in st.audits if a[1] == "update_approve"]
                assert approve == [("10.0.0.7", "update_approve",
                                    f"{MINOR} from folder, not verified (github unreachable, "
                                    "sums ok)", "Ayşe")], st.audits
                assert st.audits[-1][1] == "update_install" and st.audits[-1][3] == "Ayşe"
                assert any("approved by Ayşe" in line for line in st.lines)
                # replaced in place: ser2netweb has to be restarted, and nothing else starts
                status = c.install_status()
                assert status["state"] == "waiting-restart" and status["restarts"] is False
                assert files_of(data_dir) == ["pending.json", "request.json"]
                await refused("busy", c.install(MINOR, by="admin", approve_unverified=True),
                              "waits for a restart")
                await c.stop()
        asyncio.run(scenario())
    print("install() refuses: updates off, an installation that can't, a release that "
          "does not update from this version, what it would interrupt (unless forced), an "
          "update under way, a refused release, an unverified one without its approval "
          "(who approved: staged.json and the audit log)  OK")


def test_installer_fails():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        st = make_state(tmp)

        def breaks(data_dir, request):
            raise install.InstallError("the program's folder can't be written")

        async def scenario():
            with installer(Fake(kind=install.WINDOWS_EXE, restarts=False, then=breaks)):
                c = checker(st, gh)
                await c.check()
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                status = c.install_status()
                assert status["state"] == "failed" and status["detail"] == \
                    "the program's folder can't be written", status
                assert files_of(tmp) == [] and stage.read_staged(tmp) is None
                assert c.failed_before(MINOR) and len(st.notifier.of("update_failed")) == 1
                await c.stop()
            # a download that fails is no installation: nothing is remembered or notified
            stage.remove_staged(tmp)
            st2 = make_state(tmp)
            every = gh.publish(MAJOR)
            gh.no_digests = True
            gh.releases[f"v{MAJOR}"]["files"][wheel(MAJOR)] = b"z" * len(every[wheel(MAJOR)])
            fake = Fake()
            with installer(fake):
                c = checker(st2, gh)
                os.remove(c.path)
                await c.check()
                await c.install(MAJOR, by="admin")
                await c.wait_installing()
                status = c.install_status()
                assert status["state"] == "failed" and "SHA-256" in status["detail"], status
                assert not fake.calls and c.failed_before(MAJOR) is None
                assert st2.notifier.of("update_failed") == [] and status["last"] is None
                assert files_of(tmp) == [] and st2.backups == []
                await c.stop()
        asyncio.run(scenario())
    print("an installer that fails: remembered, reported, cleaned up; a download that fails "
          "is no installation  OK")


def test_download_mode():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)

        def fetched(since=0):
            return [p for _m, p, _h in gh.requests[since:] if p.startswith("/files/")
                    and p.endswith(".whl")]

        async def scenario():
            st = make_state(tmp, mode="download")
            fake = Fake(kind=install.PIP, restarts=False)
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                await c.wait_installing()
                status = c.install_status()
                assert status["state"] == "staged" and status["version"] == MINOR, status
                assert status["staged"]["state"] == "available" and not fake.calls
                assert fetched() == [f"/files/v{MINOR}/{wheel(MINOR)}"]
                assert any("is downloaded and verified" in line for line in st.lines)
                assert st.audits == [] and st.backups == [], "nothing is installed by itself"
                # the next check finds it staged: nothing is fetched again
                n = len(gh.requests)
                await c.check()
                await c.wait_installing()
                assert fetched(n) == []
                # the admin's click installs what is there
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                assert len(fake.calls) == 1 and fetched(n) == []
                assert c.install_status()["state"] == "waiting-restart"
                await c.stop()
            # a version whose installation failed is not fetched again by itself
            install.clean_up(tmp)
            stage.remove_staged(tmp)
            st = make_state(tmp, mode="download")
            data = service.load_state(os.path.join(tmp, service.STATE_FILE))
            data["failed"] = [{"version": MINOR, "at": time.time(), "reason": "it did not start"}]
            service.save_state(os.path.join(tmp, service.STATE_FILE), data)
            with installer(fake):
                c = checker(st, gh)
                await c._load()
                n = len(gh.requests)
                await c.check()
                await c.wait_installing()
                assert fetched(n) == [] and stage.read_staged(tmp) is None
                assert c.install_status()["state"] == "idle"
                # ... a newer release is
                gh.publish(MAJOR)
                await c.check()
                await c.wait_installing()
                assert fetched(n) == [f"/files/v{MAJOR}/{wheel(MAJOR)}"]
                assert c.install_status()["staged"]["version"] == MAJOR
                await c.stop()
            # an installation that can't install it: nothing is fetched
            stage.remove_staged(tmp)
            os.remove(os.path.join(tmp, service.STATE_FILE))
            for mode, inst in (("download", install.Installer()), ("notify", fake)):
                st = make_state(tmp, mode=mode)
                with installer(inst):
                    c = checker(st, gh)
                    n = len(gh.requests)
                    await c.check()
                    await c.wait_installing()
                    assert fetched(n) == [] and stage.read_staged(tmp) is None, mode
                    if mode == "notify":
                        # switched to download: what was found is fetched now, once
                        c._wake = asyncio.Event()
                        st.config.updates.mode = "download"
                        c.settings_changed()
                        await c.wait_installing()
                        assert fetched(n) == [f"/files/v{MAJOR}/{wheel(MAJOR)}"]
                        c.settings_changed()
                        await c.wait_installing()
                        assert len(fetched(n)) == 1
                    await c.stop()
            # a download that fails: said once, tried again at the next check only
            stage.remove_staged(tmp)
            every = gh.publish(f"{V.major + 2}.0.0")
            name = wheel(f"{V.major + 2}.0.0")
            gh.no_digests = True
            gh.releases[f"v{V.major + 2}.0.0"]["files"][name] = b"q" * len(every[name])
            st = make_state(tmp, mode="auto")
            with installer(fake):
                c = checker(st, gh)
                os.remove(c.path)
                for _ in range(2):
                    await c.check()
                    await c.wait_installing()
                status = c.install_status()
                assert status["state"] == "idle" and "SHA-256" in status["detail"] and \
                    status["version"] == f"{V.major + 2}.0.0" and status["staged"] is None, status
                assert len([x for x in st.lines if "could not be downloaded" in x]) == 1
                assert len(fetched()) - len(set(fetched())) >= 1, "tried again at the next check"
                c._wake = asyncio.Event()
                n = len(gh.requests)
                c.settings_changed()
                await c.wait_installing()
                assert fetched(n) == [], "not again for the same check"
                assert st.notifier.of("update_failed") == []
                await c.stop()
        asyncio.run(scenario())
    print("the mode download: a release is fetched and verified as soon as it is found, "
          "once, and installed at an admin's click; never one that failed before, and not "
          "where the installation can't install it; a failed download is said once  OK")


def _notify_socket(folder):
    """A stand-in for systemd's notify socket ($NOTIFY_SOCKET): what is sent to it is read
    back by _notify_close()."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    path = os.path.join(folder, "notify.sock")
    sock.bind(path)
    sock.setblocking(False)
    kept = os.environ.get("NOTIFY_SOCKET")
    os.environ["NOTIFY_SOCKET"] = path
    return sock, kept, path


def _notify_close(told):
    """What the stand-in received; $NOTIFY_SOCKET as it was."""
    if told is None:
        return ""
    sock, kept, path = told
    said = []
    while True:
        try:
            said.append(sock.recv(4096).decode())
        except BlockingIOError:
            break
    sock.close()
    os.remove(path)
    if kept is None:
        os.environ.pop("NOTIFY_SOCKET", None)
    else:
        os.environ["NOTIFY_SOCKET"] = kept
    return "\n".join(said)


def _pending(data_dir, *, frm, to, kind, snapshot=None, age=0.0):
    os.makedirs(install.updates_dir(data_dir), exist_ok=True)
    request = install.new_request(to, {"key": "wheel", "name": wheel(to), "sha256": "a" * 64,
                                       "size": 1}, "admin", running=frm)
    pending = install.new_pending(request, kind, snapshot or {})
    pending["started_at"] -= age
    install.write_json(install.file_path(data_dir, install.PENDING_FILE), pending)
    install.write_json(install.file_path(data_dir, install.REQUEST_FILE), request)
    return pending


def _stuck(c, st, data_dir, pending):
    """What a test that waits for a handed-over update's outcome shows when it waits too
    long: the status, the log, the files, the checker's tasks (where each one waits), what
    the watcher would read now, the threads."""
    tasks = []
    for t in list(c._after):
        where = [f"{f.f_code.co_name}:{f.f_lineno}" for f in t.get_stack(limit=4)]
        frame = getattr(t.get_coro(), "cr_frame", None)
        watched = (frame.f_locals.get("pending") or {}).get("id") if frame else None
        tasks.append((t.get_name(), "done" if t.done() else "running", where,
                      f"watches {watched}"))
    try:
        verdict = selfcheck.ended(data_dir, pending)
    except Exception as e:  # (what it raises is the answer)
        verdict = f"{type(e).__name__}: {e}"
    return (f"failed: {c.install_status()}, {st.lines[-4:]}, {files_of(data_dir)}, "
            f"the test's request {pending['id']}, "
            f"tasks {tasks}, work {c._work}, ended() now {verdict}, outcome "
            f"{install.read_json(install.file_path(data_dir, install.OUTCOME_FILE))}, "
            f"threads {[th.name for th in threading.enumerate()]}")


def test_after_a_restart():
    kept_limit, kept_watch = install.SELF_CHECK_S, service.WATCH_S
    service.WATCH_S = 0.05
    try:
        with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
            async def scenario():
                # ---- no update under way, the mode off: a start makes and asks nothing
                st = make_state(tmp, mode="off")
                c = checker(st, gh)
                await c.start()
                await asyncio.sleep(0.2)
                await c.stop()
                assert os.listdir(tmp) == [] and st.lines == [] and gh.requests == []

                # ---- the new version's first start, the mode off (the command line's
                # update): result.json is written, and nothing is asked of anybody
                st = make_state(tmp, mode="off")
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.LINUX_SYSTEMD)
                c = checker(st, gh)
                await c.start()
                await until(lambda: install.read_result(tmp, pending["id"]) is not None,
                            what="result.json")
                result = install.read_result(tmp, pending["id"])
                assert result["ok"] is True and result["version"] == __version__, result
                await until(lambda: c.install_status()["state"] == "installed")
                assert st.notifier.of("update_installed") == [
                    ("update_installed", f"update:{__version__}", f"{OLDER} → {__version__}")]
                assert [a[1] for a in st.audits] == ["update_installed"], st.audits
                assert gh.requests == [] and c.status() == {
                    "mode": "off", "current": __version__, "state": "off", "ring": "main", "ring_wait_days": 0}
                # its installer reads the result, says how it ended, and the files go
                assert "pending.json" in files_of(tmp) and "result.json" in files_of(tmp)
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome({"id": pending["id"], "from": OLDER,
                                                        "version": __version__},
                                                       install.INSTALLED, ""))
                await until(lambda: files_of(tmp) == [], what="the files to go")
                last = c.last()
                assert last["state"] == "installed" and last["to"] == __version__ and \
                    last["from"] == OLDER, last
                await c.stop()

                # ---- checked again for the same update (root's updater, stopped before it
                # said how the update ended, wrote pending.json again): reported once
                st = make_state(tmp, mode="off")
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, started_at=time.time()))
                c = checker(st, gh)
                await c.start()
                await until(lambda: install.read_result(tmp, pending["id"]) is not None,
                            what="result.json")
                assert install.read_result(tmp, pending["id"])["ok"] is True
                await until(lambda: c.install_status()["state"] == "installed")
                assert st.notifier.sent == [] and st.audits == [], (st.notifier.sent, st.audits)
                assert any(f"request {pending['id']}: checked again, as before: installed" in x
                           for x in st.lines), st.lines
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome({"id": pending["id"], "from": OLDER,
                                                        "version": __version__},
                                                       install.INSTALLED, ""))
                await until(lambda: files_of(tmp) == [], what="the files to go")
                assert c.last()["at"] == last["at"], "the outcome kept as it was"
                await c.stop()

                # ---- with the check on, and a state file that names the version before:
                # update_installed once, not also from the check's own notice
                data = service.load_state(os.path.join(tmp, service.STATE_FILE))
                data["version"] = OLDER
                service.save_state(os.path.join(tmp, service.STATE_FILE), data)
                st = make_state(tmp)
                _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                c = checker(st, gh)
                await c.start()
                await until(lambda: c.install_status()["state"] == "installed")
                await c._load()
                assert len(st.notifier.of("update_installed")) == 1, st.notifier.sent
                assert not any("this node was updated from" in x and "request" not in x
                               for x in st.lines), st.lines
                await until(lambda: files_of(tmp) == [])   # (no installer waits: at once)
                assert service.load_state(c.path)["version"] == __version__
                await c.stop()
                # ... and without an update of its own, the check's notice stays
                data = service.load_state(os.path.join(tmp, service.STATE_FILE))
                data["version"] = OLDER
                service.save_state(os.path.join(tmp, service.STATE_FILE), data)
                st = make_state(tmp)
                c = checker(st, gh)
                await c.start()
                await c._load()
                assert len(st.notifier.of("update_installed")) == 1
                assert any("this node was updated from" in x for x in st.lines)
                await c.stop()

                # ---- the new version does not run as the one before: not ok, said once
                install.SELF_CHECK_S = 0.3
                eng = Engine()
                eng.status["m2"] = {"state": "error", "last_error": "port busy"}
                st = make_state(tmp, mode="off")
                st.config, st.supervisor, st.can = eng.config, eng.supervisor, eng.can
                st.config.updates = UpdateSettings(mode="off")
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.LINUX_EXE,
                                   snapshot={"mappings": ["m1", "m2"], "can_buses": ["b1"]})
                wrote: list = []
                real = selfcheck.write_result
                selfcheck.write_result = lambda d, p, problems: wrote.append(
                    real(d, p, problems)) or wrote[-1]
                try:
                    c = checker(st, gh)
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "failed")
                finally:
                    selfcheck.write_result = real
                assert wrote[0]["ok"] is False and wrote[0]["id"] == pending["id"]
                assert wrote[0]["problems"] == [
                    "the mapping 'Line 2' does not run (error: port busy)"], wrote
                failed = st.notifier.of("update_failed")
                assert len(failed) == 1 and "does not run as" in failed[0][2] and \
                    "Line 2" in failed[0][2], failed
                assert c.install_status()["detail"] == wrote[0]["problems"][0]
                await c.stop()

                # ---- ... a pip update: the version before, kept at the hand-over, is
                # installed again (it runs from the next restart)
                class Back(install.Installer):
                    def __init__(self, fails=""):
                        super().__init__(kind=install.PIP)
                        self.fails, self.asked = fails, []

                    def roll_back(self, data_dir, pending):
                        self.asked.append(pending["id"])
                        if self.fails:
                            raise install.InstallError(self.fails)
                        return "kept.whl"

                def pip_state():
                    st = make_state(tmp, mode="off")
                    st.config, st.supervisor, st.can = eng.config, eng.supervisor, eng.can
                    st.config.updates = UpdateSettings(mode="off")
                    return st
                os.remove(os.path.join(tmp, service.STATE_FILE))
                st = pip_state()
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP,
                                   snapshot={"mappings": ["m1", "m2"], "can_buses": ["b1"]})
                with installer(Back()) as back:
                    c = checker(st, gh)
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "rolled-back")
                    await until(lambda: files_of(tmp) == [], what="the files to go")
                assert back.asked == [pending["id"]]
                status = c.install_status()
                assert status["version"] == __version__ and "Line 2" in status["detail"] and \
                    f"{OLDER} is installed again: restart ser2netweb to run it" in \
                    status["detail"], status
                failed = st.notifier.of("update_failed")
                assert len(failed) == 1 and "failed and was rolled back" in failed[0][2] and \
                    "Line 2" in failed[0][2], failed
                assert c.last()["state"] == "rolled-back" and c.failed_before(__version__)
                assert any(f"{OLDER} is installed again, from the copy kept" in x
                           for x in st.lines), st.lines
                await c.stop()
                # ... the way back fails: what to do by hand
                os.remove(os.path.join(tmp, service.STATE_FILE))
                st = pip_state()
                _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP,
                         snapshot={"mappings": ["m2"], "can_buses": []})
                with installer(Back(fails="pip could not install it")):
                    c = checker(st, gh)
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "failed")
                detail = c.install_status()["detail"]
                # (no copy here: the command takes it from the index)
                assert f"and {OLDER} could not be installed again (pip could not install it): " \
                       "by hand, " in detail and f"-m pip install ser2netweb=={OLDER}, then " \
                       "restart ser2netweb" in detail, detail
                assert c.last()["state"] == "failed"
                await c.stop()
                install.SELF_CHECK_S = kept_limit
                # ... started twice before without finishing its check: back at this start,
                # without checking again
                os.remove(os.path.join(tmp, service.STATE_FILE))
                st = pip_state()
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, starts=2))
                with installer(Back()) as back:
                    c = checker(st, gh)
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "rolled-back")
                    await until(lambda: files_of(tmp) == [])
                assert back.asked == [pending["id"]]
                assert f"{__version__} was started 2 times before and never finished its " \
                       "check of itself" in c.install_status()["detail"]
                await c.stop()
                # ... each start is counted until the check of itself is done
                st = make_state(tmp, mode="off")
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, starts=1))
                c = checker(st, gh)
                await c.start()
                assert install.read_json(install.file_path(tmp, install.PENDING_FILE))[
                    "starts"] == 2
                await until(lambda: c.install_status()["state"] == "installed")
                await c.stop()
                install.clean_up(tmp)
                # ... first thing at the start, awaited (not beside what crashed before)
                os.remove(os.path.join(tmp, service.STATE_FILE))
                st = pip_state()
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, starts=2))
                told = _notify_socket(tmp) if hasattr(socket, "AF_UNIX") else None
                try:
                    with installer(Back()) as back:
                        c = checker(st, gh)
                        await c.before_start()
                        assert back.asked == [pending["id"]], \
                            "done when before_start() returns"
                        assert c.install_status()["state"] == "rolled-back"
                        assert install.read_pending(tmp) is None
                        await c.start()   # (once only)
                        assert back.asked == [pending["id"]]
                finally:
                    said = _notify_close(told)
                if told is not None:   # (systemd's start timeout is extended for pip)
                    usec = int((pipmod.ROLLBACK_TIMEOUT_S + 60) * 1e6)
                    assert f"EXTEND_TIMEOUT_USEC={usec}" in said, said
                assert not st.notifier.of("update_installed"), st.notifier.sent
                await c.stop()
                # ... a fault there is said, and the start goes on
                st = make_state(tmp, mode="off")
                c = checker(st, gh)

                async def breaks():
                    raise OSError(13, "Permission denied")
                c._before_start = breaks
                await c.before_start()
                assert any("WARNING: updates: what an update left at the start could not be "
                           "dealt with (PermissionError: [Errno 13] Permission denied): the start "
                           "goes on" in x for x in st.lines), st.lines
                # ... a check of itself that went well wins over the count (its pending.json
                # could not be removed: a sharing violation on Windows)
                st = make_state(tmp, mode="off")
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, starts=2))
                selfcheck.write_result(tmp, pending, [])
                with installer(Back()) as back:
                    c = checker(st, gh)
                    await c.before_start()
                    assert back.asked == [], "not rolled back"
                    assert install.read_json(install.file_path(tmp, install.PENDING_FILE))[
                        "starts"] == 2, "and not counted"
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "installed")
                assert back.asked == []
                await c.stop()
                install.clean_up(tmp)
                st = make_state(tmp, mode="off")   # (the state file says it, result.json gone)
                pending = _pending(tmp, frm=OLDER, to=__version__, kind=install.PIP)
                data = service.load_state(os.path.join(tmp, service.STATE_FILE))
                data["last"] = {"id": pending["id"], "from": OLDER, "to": __version__,
                                "state": "installed", "detail": "", "at": time.time()}
                service.save_state(os.path.join(tmp, service.STATE_FILE), data)
                install.write_json(install.file_path(tmp, install.PENDING_FILE),
                                   dict(pending, starts=2))
                with installer(Back()) as back:
                    c = checker(st, gh)
                    await c.before_start()
                    assert back.asked == [] and install.read_json(install.file_path(
                        tmp, install.PENDING_FILE))["starts"] == 2
                    await c.start()
                    await until(lambda: c.install_status()["state"] == "installed")
                assert back.asked == []
                await c.stop()
                install.clean_up(tmp)
                # AppState.start_engine asks for it before anything else runs
                calls: list = []

                class Stop(Exception):
                    pass

                async def first():
                    calls.append("before_start")
                    raise Stop
                engine = types.SimpleNamespace(
                    updates=types.SimpleNamespace(before_start=first),
                    prune_mapping_logs=lambda: calls.append("prune_mapping_logs"))
                try:
                    await AppState.start_engine(engine)
                except Stop:
                    pass
                assert calls == ["before_start"], calls

                # ---- the old version, running again: rolled back by the installer
                install.clean_up(tmp)
                st = make_state(tmp)
                pending = _pending(tmp, frm=__version__, to=MINOR, kind=install.WINDOWS_SERVICE)
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome({"id": pending["id"],
                                                        "from": __version__, "version": MINOR},
                                                       install.ROLLED_BACK,
                                                       "the service did not start"))
                c = checker(st, gh)
                await c.start()
                await until(lambda: c.install_status()["state"] == "rolled-back")
                status = c.install_status()
                assert status["version"] == MINOR and status["detail"] == \
                    "the service did not start", status
                assert c.failed_before(MINOR)["reason"] == "the service did not start"
                assert len(st.notifier.of("update_failed")) == 1 and files_of(tmp) == []
                assert st.notifier.of("update_installed") == []
                await c.stop()

                # ---- ... or nothing came of it: failed once ten minutes have passed
                st = make_state(tmp, mode="off")
                _pending(tmp, frm=__version__, to=MINOR, kind=install.LINUX_SYSTEMD,
                         age=install.PENDING_STALE_S - 1.5)
                c = checker(st, gh)
                await c.start()
                await asyncio.sleep(0.4)
                assert c.install_status()["state"] == "installing", "its installer may work"
                await until(lambda: c.install_status()["state"] == "failed", timeout=10)
                assert "did not report anything within 10 minutes" in \
                    c.install_status()["detail"]
                assert files_of(tmp) == []
                await c.stop()

                # ---- an update of other versions than this one: its files go
                st = make_state(tmp, mode="off")
                _pending(tmp, frm=OLDER, to="3.0.1", kind=install.PIP)
                c = checker(st, gh)
                await c.start()
                await until(lambda: files_of(tmp) == [])
                assert c.install_status()["state"] == "idle" and st.notifier.sent == []
                assert any("its files are removed" in x for x in st.lines)
                await c.stop()

                # ---- an update another process handed over while this one runs
                # (ser2netweb --update): followed as one of its own
                st = make_state(tmp)
                c = checker(st, gh)
                await c.start()
                _pending(tmp, frm=__version__, to=MINOR, kind=install.PIP)
                await c.refresh(force=True)
                assert c.install_status()["state"] == "waiting-restart"
                # (stopped first, and removed until it is gone: on Windows a file that a
                # thread of the checker reads just then can't be removed)
                await c.stop()
                end = time.monotonic() + 5.0
                while True:
                    install.clean_up(tmp)
                    if not files_of(tmp) or time.monotonic() > end:
                        break
                    await asyncio.sleep(0.05)
                assert files_of(tmp) == [], files_of(tmp)
                st = make_state(tmp)
                c = checker(st, gh)
                await c.start()
                pending = _pending(tmp, frm=__version__, to=MINOR, kind=install.LINUX_SYSTEMD)
                await c.refresh(force=True)
                assert c.install_status()["state"] == "installing"
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   install.new_outcome({"id": pending["id"], "from": __version__,
                                                        "version": MINOR}, install.FAILED,
                                                       "the release is not newer"))
                began = time.monotonic()
                await until(lambda: c.install_status()["state"] == "failed", timeout=30.0,
                            what=lambda: _stuck(c, st, tmp, pending))
                if time.monotonic() - began > 5.0:
                    print(f"      (the outcome took {time.monotonic() - began:.1f} s to be "
                          f"noticed: {_stuck(c, st, tmp, pending)})")
                assert c.install_status()["detail"] == "the release is not newer"
                assert len(st.notifier.of("update_failed")) == 1 and files_of(tmp) == []
                await c.stop()
                data = service.load_state(os.path.join(tmp, service.STATE_FILE))
                data.pop("failed", None)
                data.pop("last", None)
                service.save_state(os.path.join(tmp, service.STATE_FILE), data)

                # ---- a start without an update under way: what the update before left
                # goes (the staged file its installer still ran from); a release that
                # waits to be installed stays
                left = install.staged_dir(tmp, __version__)
                os.makedirs(left)
                with open(os.path.join(left, "ser2netweb-windows-x64.exe"), "wb") as fh:
                    fh.write(b"MZ")
                waits = install.staged_dir(tmp, MINOR)
                os.makedirs(waits)
                with open(os.path.join(waits, wheel(MINOR)), "wb") as fh:
                    fh.write(b"abc")
                install.write_json(os.path.join(waits, "staged.json"), {
                    "version": MINOR, "asset": {"key": "wheel", "name": wheel(MINOR),
                                                "sha256": "a" * 64, "size": 3},
                    "source": {"kind": "github", "where": ""}, "verification": {},
                    "state": "available", "approved_by": "", "staged_at": 1.0})
                install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                                   {"id": "0" * 16, "state": "installed"})
                st = make_state(tmp, mode="off")
                c = checker(st, gh)
                await c.start()
                assert not os.path.exists(left) and files_of(tmp) == []
                assert stage.read_staged(tmp)["version"] == MINOR
                await c.stop()
                assert gh.requests == [], "none of this asks the sources"
            asyncio.run(scenario())
    finally:
        install.SELF_CHECK_S, service.WATCH_S = kept_limit, kept_watch
    print("after a restart: the new version checks itself and writes result.json, also with "
          "the mode off; update_installed once; one that does not run as before says so; "
          "the old version learns of a rollback or of an installer that never reported; "
          "another update's files go  OK")


def test_places_stay_out():
    plain = service.without_places
    share = "/mnt/the share/ser2netweb"
    assert plain(f"folder {share}: No such file or directory", [share]) == \
        "folder …: No such file or directory"
    assert plain("url https://mirror.lan/s2n/: HTTP 404") == "url …: HTTP 404"
    assert plain(r"C:\Users\ada\Downloads\x.exe can't be written (see \\srv\share)") == \
        "… can't be written (see …)"
    assert plain("the units are missing (/etc/systemd/system/x.path): run sudo sh "
                 "ser2netweb-install.sh") == \
        "the units are missing (…): run sudo sh ser2netweb-install.sh"
    # a path with spaces that is no known place: every part of it that shows a separator
    assert plain("/opt/my tools/bin dir/ser2netweb could not be replaced") == \
        "… could not be replaced"
    for kept in ("pip / pipx and/or TCP/IP", "3.2.0 → 3.3.0: failed (HTTP 503)",
                 "the mapping 'Line 1' does not run", "type application/json"):
        assert plain(kept) == kept, plain(kept)
    assert plain("a b", ["", "a"]) == "a b", "a place of one character is none"
    print("a public status: \"…\" where a problem or a reason names a folder, an address or "
          "another path; plain words stay  OK")


# ---------------------------------------------------------------------------- REST, pages
def _mirror(tmp: str, version: str) -> str:
    folder = os.path.join(tmp, "the share", "ser2netweb")
    os.makedirs(folder)
    files, manifest, sums = release_files(version)
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return folder


def _config(folder: str, **updates) -> dict:
    return {
        "users": [{"username": u, "password_hash": auth.hash_password(PW), "role": r,
                   "pwd_version": 1} for u, r in (("admin", "admin"), ("op", "operator"))],
        "api_tokens": [{"id": f"{i:016x}", "name": role, "sha256": auth.hash_token(raw),
                        "role": role, "created": 1700000000, "expires": 0}
                       for i, (role, raw) in enumerate(TOKENS.items(), 1)],
        "updates": {"mode": "notify", "sources": [{"kind": "folder", "path": folder}],
                    "require_github_match": False, **updates}}


def _sign_in(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def _api(a: App, method: str, role: str, body=None, path: str = "/api/v1/updates"):
    st, _h, text = a.call(method, path, json_body=body,
                          headers={"Authorization": f"Bearer {TOKENS[role]}"})
    return st, json.loads(text) if text.strip().startswith("{") else text


def _raw(a: App, role: str, raw: bytes, path: str = "/api/v1/updates/install"):
    """A POST whose body is these bytes (not JSON an object makes)."""
    async def call():
        out = {"status": 0, "body": b""}
        sent = [False]

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
                 "query_string": b"", "root_path": "",
                 "headers": [(b"host", b"127.0.0.1:8080"),
                             (b"authorization", f"Bearer {TOKENS[role]}".encode()),
                             (b"content-type", b"application/json"),
                             (b"content-length", str(len(raw)).encode())],
                 "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
        await a.app(scope, receive, send)
        return out["status"], json.loads(out["body"])
    return a.loop.run_until_complete(call())


def _settle(a: App, cond=None, timeout: float = 10.0) -> None:
    """Let the app's loop run: the installation under way, then until `cond()`."""
    async def run():
        await a.state.updates.wait_installing()
        end = time.monotonic() + timeout
        while cond is not None and not cond():
            assert time.monotonic() < end, "timed out"
            await asyncio.sleep(0.02)
    a.loop.run_until_complete(run())


def _stop(a: App) -> None:
    a.loop.run_until_complete(a.state.updates.stop())


def test_rest_api():
    kept_watch = service.WATCH_S
    service.WATCH_S = 0.05
    try:
        with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
            folder = _mirror(tmp, MINOR)
            fake = Fake()
            with installer(fake), App(_config(folder)) as a:
                a.state.updates.api = a.state.updates.site = gh.url
                st, out = _api(a, "GET", "viewer")
                assert st == 200 and set(out["install"]) == {
                    "available", "why", "kind", "restarts", "state", "version", "detail",
                    "progress", "staged", "last", "auto"}, out
                assert out["install"]["available"] is True and out["install"]["state"] == "idle"
                assert out["install"]["kind"] == "linux-systemd" and out["install"]["restarts"]
                path = "/api/v1/updates/install"
                # an admin token's only; a body that says what to install
                st, out = _api(a, "POST", "viewer", {"version": MINOR}, path)
                assert st == 403 and out["error"] == "forbidden", (st, out)
                st, out = _api(a, "POST", "operator", {"version": MINOR}, path)
                assert st == 403 and "admin token" in out["detail"], (st, out)
                assert _raw(a, "admin", b"not json")[0] == 400
                assert _raw(a, "admin", b"[1]")[0] == 400 and _raw(a, "admin", b"")[0] == 400
                for body in ({}, {"version": 5}, {"version": " "}, {"version": MINOR, "force": 1},
                             {"version": MINOR, "approve_unverified": "yes"},
                             {"version": MINOR, "drop_live": 1},
                             {"version": MINOR, "really": True}):
                    st, out = _api(a, "POST", "admin", body, path)
                    assert st == 400 and out["error"] == "invalid_request", (body, st, out)
                # nothing is offered yet; then only what is
                st, out = _api(a, "POST", "admin", {"version": MINOR}, path)
                assert st == 409 and out["error"] == "not_found", (st, out)
                st, out = _api(a, "POST", "admin", {})
                assert st == 200 and out["state"] == "available" and \
                    out["install"]["available"] is True, out
                for version in (PATCH, __version__, OLDER):
                    st, out = _api(a, "POST", "admin", {"version": version}, path)
                    assert st == 409 and out["error"] == "not_found", (version, st, out)
                # what it would interrupt
                a.state.pending_imports["t"] = {"created": time.monotonic(), "user": "op"}
                st, out = _api(a, "POST", "admin", {"version": MINOR}, path)
                assert st == 409 and out["error"] == "busy" and out["busy"] == [
                    "A mappings import was uploaded and waits to be confirmed (op)."], out
                # (drop_live, what a rollout sends, is for live changes only)
                st, out = _api(a, "POST", "admin", {"version": MINOR, "drop_live": True}, path)
                assert st == 409 and len(out["busy"]) == 1, out
                assert not fake.calls
                st, out = _api(a, "POST", "admin", {"version": MINOR, "force": True}, path)
                assert st == 202 and out["install"]["state"] == "downloading" and \
                    out["install"]["version"] == MINOR and out["how"]["label"], out
                st, out = _api(a, "POST", "admin", {"version": MINOR, "force": True}, path)
                assert st == 409 and out["error"] == "busy" and "busy" not in out, out
                _settle(a)
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == \
                    "api-token:admin", fake.calls
                st, out = _api(a, "GET", "viewer")
                assert out["install"]["state"] == "installing" and \
                    out["install"]["staged"]["source"] == "folder", out
                assert in_json(folder) not in json.dumps(out) and \
                    in_json(tmp) not in json.dumps(out)
                records = a.state.read_audit()
                assert any(r["action"] == "update_install" and r["user"] == "api-token:admin"
                           and ", forced)" in r["detail"] for r in records), records[:3]
                # the installer's own words about a path stay out of what any token reads
                where = os.path.join(tmp, "program files", "ser2netweb.exe")
                install.write_json(install.file_path(a.tmp, install.OUTCOME_FILE),
                                   install.new_outcome(fake.calls[0], install.ROLLED_BACK,
                                                       f"{where} could not be replaced"))
                _settle(a, lambda: a.state.updates.install_status()["state"] == "rolled-back")
                st, out = _api(a, "GET", "viewer")
                assert out["install"]["state"] == "rolled-back" and \
                    out["install"]["detail"] == "… could not be replaced", out["install"]
                assert out["install"]["last"]["detail"] == "… could not be replaced"
                assert in_json(tmp) not in json.dumps(out), "no path for any token"
                assert a.state.updates.install_status(public=False)["detail"] == \
                    f"{where} could not be replaced"
                # a source that fails: its folder is not named either, to any token
                os.rename(folder, folder + " (moved)")
                a.state.updates._manual_at = 0.0
                st, out = _api(a, "POST", "admin", {})
                assert out["state"] == "failed" and in_json(folder) in json.dumps(out), \
                    "an admin's own call gets it whole"
                for role in TOKENS:
                    st, out = _api(a, "GET", role)
                    text = json.dumps(out, ensure_ascii=False)
                    assert out["state"] == "failed" and in_json(folder, False) not in text \
                        and in_json(tmp, False) not in text
                    assert out["problems"][0]["text"].startswith("folder …: "), out["problems"]
                os.rename(folder + " (moved)", folder)
                # in the description of the API
                st, _h, spec = a.call("GET", "/api/v1/openapi.json")
                spec = json.loads(spec)
                post = spec["paths"]["/updates/install"]["post"]
                assert set(post["responses"]) >= {"202", "400", "401", "403", "409"}, post
                assert post["requestBody"]["content"]["application/json"]["schema"][
                    "required"] == ["version"]
                props = spec["components"]["schemas"]["UpdateStatus"]["properties"]
                assert set(props["install"]["properties"]) == set(out["install"]), props
                st, _h, info = a.call("GET", "/api/v1/info",
                                      headers={"Authorization": f"Bearer {TOKENS['viewer']}"})
                info = json.loads(info)
                assert info["api"] == "1.15.0" and "update-install" in info["features"], info
                _stop(a)

            # a release that could not be verified completely: only with the approval
            gh.down = True
            fake = Fake(kind=install.PIP, restarts=False)
            with installer(fake), App(_config(folder, require_github_match=True)) as a:
                a.state.updates.api = a.state.updates.site = gh.url
                st, out = _api(a, "POST", "admin", {})
                assert out["state"] == "unverified", out
                st, out = _api(a, "POST", "admin", {"version": MINOR}, path)
                assert st == 409 and out["error"] == "approval_needed", (st, out)
                st, out = _api(a, "POST", "admin",
                               {"version": MINOR, "approve_unverified": True}, path)
                assert st == 202, (st, out)
                _settle(a)
                assert len(fake.calls) == 1
                assert stage.read_staged(a.tmp)["approved_by"] == "api-token:admin"
                assert any(r["action"] == "update_approve" and r["user"] == "api-token:admin"
                           for r in a.state.read_audit())
                st, out = _api(a, "GET", "operator")
                assert out["install"]["state"] == "waiting-restart" and \
                    out["install"]["staged"] == {
                        "version": MINOR, "state": "unverified", "source": "folder",
                        "approved": True,
                        "staged_at": stage.read_staged(a.tmp)["staged_at"]}, out["install"]
                assert "api-token" not in json.dumps(out), "who approved: the audit log's"
                _stop(a)

            # an installation that can't: said, with the reason (without its paths)
            cant = Fake(kind=install.PIP, restarts=False, ok=False,
                        why=f"{os.path.join(tmp, 'venv')} can't be written by its account")
            with installer(cant), App(_config(folder, mode="off")) as a:
                st, out = _api(a, "POST", "admin", {"version": MINOR}, path)
                assert st == 409 and out["error"] == "updates_off", (st, out)
                assert _api(a, "GET", "viewer")[1] == {"mode": "off", "current": __version__,
                                                       "state": "off", "ring": "main", "ring_wait_days": 0}
                a.state.config.updates.mode = "notify"
                gh.down = False
                a.state.updates.api = a.state.updates.site = gh.url
                _api(a, "POST", "admin", {})
                st, out = _api(a, "GET", "viewer")
                assert out["install"]["available"] is False and out["install"]["why"] == \
                    "… can't be written by its account" and out["install"]["kind"] == "pip", out
                st, out = _api(a, "POST", "admin", {"version": MINOR}, path)
                assert st == 409 and out["error"] == "not_installable" and tmp in out["detail"]
                _stop(a)
    finally:
        service.WATCH_S = kept_watch
    print("REST API: install in GET /api/v1/updates (no folder, address or path for any "
          "token); POST /api/v1/updates/install for an admin token only: 400, 403, 409 "
          "not_found / busy / approval_needed / not_installable / updates_off, 202; in "
          "openapi.json; API 1.6.0 with update-install  OK")


def _section(page: str) -> str:
    return page.split('id="updates"', 1)[1].split("</section>", 1)[0]


def test_pages():
    kept_watch = service.WATCH_S
    service.WATCH_S = 0.05
    try:
        with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
            folder = _mirror(tmp, MINOR)
            fake = Fake()
            with installer(fake), App(_config(folder)) as a:
                a.state.updates.api = a.state.updates.site = gh.url
                a.state.store.save(a.state.config)   # (a config.json to keep a backup of)
                _api(a, "POST", "admin", {})
                admin, op = _sign_in(a, "admin"), _sign_in(a, "op")
                link = f'href="/settings?install={MINOR}#updates"'
                # the dashboard: "Install" for admins, instead of the command to type
                st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
                banner = page.split('id="update-banner"', 1)[1].split("Settings → Updates", 1)[0]
                assert link in banner and f"Install {MINOR}…" in banner, banner
                assert "How to update this installation" not in banner
                assert 'id="update-result"' not in page
                st, _h, page = a.call("GET", "/", headers={"Cookie": op})
                assert 'id="update-banner"' not in page and "?install=" not in page
                # Settings -> Updates
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                section = _section(page)
                assert link in section and 'id="update-install"' in section
                assert "hx-get" not in section.split('id="update-install"', 1)[1].split(">", 1)[0], \
                    "nothing is under way: the page asks for nothing"
                assert "It installs an update by itself (Install, above) and restarts" in section
                assert '<option value="download" >' in section and '<option value="auto" >' in section
                assert 'id="update-confirm"' not in section
                # the step before: what happens, and nothing to tick while nothing is in the way
                st, _h, page = a.call("GET", f"/settings?install={MINOR}", headers={"Cookie": admin})
                step = _section(page).split('id="update-confirm"', 1)[1].split(
                    'id="update-install"', 1)[0]
                assert f"Install ser2netweb {MINOR}" in step and "Install now" in step
                assert 'action="/settings/updates/install"' in step
                assert f'name="version" value="{MINOR}"' in step
                assert 'name="force"' not in step and 'name="approve_unverified"' not in step
                assert "the installer puts this version back" in step
                assert link not in _section(page), "the step is open: not offered a second time"
                # ... with something in the way: listed, and to be ticked
                a.state.pending_imports["t"] = {"created": time.monotonic(), "user": "op"}
                st, _h, page = a.call("GET", f"/settings?install={MINOR}", headers={"Cookie": admin})
                step = _section(page).split('id="update-confirm"', 1)[1]
                assert "Installing now interrupts:" in step and "waits to be confirmed (op)" in step
                assert '<input type="checkbox" name="force" required>' in step
                # another version, or a role that may not: no step
                st, _h, page = a.call("GET", f"/settings?install={PATCH}", headers={"Cookie": admin})
                assert f"ser2netweb {PATCH} can’t be installed now" in _section(page)
                assert 'action="/settings/updates/install"' not in _section(page)
                st, _h, page = a.call("GET", f"/settings?install={MINOR}", headers={"Cookie": op})
                assert st == 200 and "update-confirm" not in page
                for method, path in (("POST", "/settings/updates/install"),
                                     ("GET", "/api/updates/install")):
                    st, _h, text = a.call(method, path, headers={"Cookie": op},
                                          fields={"_csrf": CSRF, "version": MINOR}
                                          if method == "POST" else None)
                    assert st == 403 and "admin" in text, (method, path, st)
                st, _h, text = a.call("POST", "/settings/updates/install",
                                      headers={"Cookie": admin}, fields={"version": MINOR})
                assert st == 403 and "CSRF" in text
                # posted without the tick: the step again, with why; nothing started
                form = {"_csrf": CSRF, "version": MINOR}
                st, _h, page = a.call("POST", "/settings/updates/install",
                                      headers={"Cookie": admin}, fields=form)
                assert st == 400 and "tick “Install anyway” to go on" in page and \
                    'name="force" required' in page and not fake.calls
                # ticked: it starts, and the page asks how far it is
                st, h, _ = a.call("POST", "/settings/updates/install", headers={"Cookie": admin},
                                  fields=dict(form, force="on"))
                assert st == 303 and header(h, "location") == "/settings#updates", st
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                assert f"The installation of ser2netweb {MINOR} has started" in page
                _settle(a)
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == "admin"
                assert any(r["action"] == "update_install" and r["user"] == "admin"
                           for r in a.state.read_audit())
                assert os.listdir(os.path.join(a.tmp, "backups")), "config.json was kept"
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                box = _section(page).split('id="update-install"', 1)[1]
                assert box.startswith(' hx-get="/api/updates/install" hx-trigger="every 2s" '
                                      'hx-swap="innerHTML">'), box[:120]
                assert f"ser2netweb {MINOR} is being installed: ser2netweb restarts" in box
                assert link not in _section(page)
                st, h, part = a.call("GET", "/api/updates/install", headers={"Cookie": admin})
                assert st == 200 and "is being installed" in part and "<html" not in part
                digest = header(h, "x-content-hash")
                st, _h, part = a.call("GET", "/api/updates/install", headers={
                    "Cookie": admin, "X-Content-Hash": digest})
                assert st == 204 and part == "", "nothing new: the page keeps what it shows"
                st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
                assert f"ser2netweb {MINOR} is being installed: Settings → Updates" in page
                assert link not in page
                # rolled back: the page is told once more, and stops asking
                install.write_json(install.file_path(a.tmp, install.OUTCOME_FILE),
                                   install.new_outcome(fake.calls[0], install.ROLLED_BACK,
                                                       "<b>the service</b> did not start"))
                _settle(a, lambda: a.state.updates.install_status()["state"] == "rolled-back")
                st, _h, part = a.call("GET", "/api/updates/install", headers={
                    "Cookie": admin, "X-Content-Hash": digest})
                assert st == 286, st
                assert (f"The update to {MINOR} failed and was rolled back: &lt;b&gt;the "
                        "service&lt;/b&gt; did not start") in part, part
                assert "This version is not downloaded or installed by itself again" in part \
                    and link in part, part
                assert f"Installing {MINOR} failed before" not in part, "the reason: said above"
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                assert "hx-get" not in _section(page).split('id="update-install"', 1)[1].split(
                    ">", 1)[0]
                st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
                result = page.split('id="update-result"', 1)[1].split("</div>", 1)[0]
                assert "banner error" in page.split('id="update-result"', 1)[0][-60:]
                assert f"The update to {MINOR} failed and was rolled back (" in result
                assert "Installing it failed before:" not in page and link in page
                st, _h, page = a.call("GET", "/", headers={"Cookie": op})
                assert 'id="update-result"' not in page
                # in Turkish
                st, _h, page = a.call("GET", "/settings", headers={
                    "Cookie": admin + "; ser2net_lang=tr"})
                assert f"{MINOR} sürümünü kur…" in page and "geri alındı" in page
                # later (another start, another day): why it failed is still told where
                # the version is offered, and the last installation in Settings
                a.state.updates._set("idle")
                a.state.updates._data["last"]["at"] -= 2 * 86400
                st, _h, part = a.call("GET", "/api/updates/install", headers={"Cookie": admin})
                assert st == 286 and (f"Installing {MINOR} failed before (&lt;b&gt;the service"
                                      "&lt;/b&gt; did not start)") in part, part
                assert f"Last installation: {MINOR} failed and was rolled back, " in part
                st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
                assert 'id="update-result"' not in page and link in page
                assert "Installing it failed before: &lt;b&gt;the service" in page
                _stop(a)

            # ---- unverified: the approval is asked for, and kept
            gh.down = True
            fake = Fake(kind=install.PIP, restarts=False)
            with installer(fake), App(_config(folder, require_github_match=True,
                                              mode="download")) as a:
                a.state.updates.api = a.state.updates.site = gh.url
                _api(a, "POST", "admin", {})
                _settle(a)
                assert stage.read_staged(a.tmp) is None, "not fetched by itself"
                admin = _sign_in(a, "admin")
                st, _h, page = a.call("GET", f"/settings?install={MINOR}", headers={"Cookie": admin})
                section = _section(page)
                assert '<option value="download" selected>' in section
                step = section.split('id="update-confirm"', 1)[1]
                assert '<input type="checkbox" name="approve_unverified" required>' in step
                assert f"I approve installing ser2netweb {MINOR} all the same" in step
                assert "ser2netweb then has to be restarted" in step
                st, _h, page = a.call("POST", "/settings/updates/install",
                                      headers={"Cookie": admin}, fields=form)
                assert st == 400 and "tick the approval to install it" in page and not fake.calls
                st, _h, _ = a.call("POST", "/settings/updates/install", headers={"Cookie": admin},
                                   fields=dict(form, approve_unverified="on"))
                assert st == 303
                _settle(a)
                assert len(fake.calls) == 1 and stage.read_staged(a.tmp)["approved_by"] == "admin"
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                assert f"ser2netweb {MINOR} is in place. Restart ser2netweb to finish" in page
                assert 'hx-get="/api/updates/install"' in page, "until it was restarted"
                _stop(a)

            # ---- an installation that can't: the reason, and the command as before
            gh.down = False
            cant = Fake(kind=install.WINDOWS_EXE, restarts=False, ok=False,
                        why="the folder of the exe is <read-only>")
            with installer(cant), App(_config(folder)) as a:
                _api(a, "POST", "admin", {})
                admin = _sign_in(a, "admin")
                st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
                banner = page.split('id="update-banner"', 1)[1].split("Settings → Updates", 1)[0]
                how = howto.howto(MINOR)
                assert ("This installation can’t install the update by itself: the folder of "
                        "the exe is &lt;read-only&gt;") in banner, banner
                assert f"How to update this installation ({how.label}):" in banner
                for i, command in enumerate(how.commands, 1):
                    assert (f'<div class="snippet-row mb-sm"><code class="mono token-box" '
                            f'id="update-cmd-{i}">{command}</code>') in banner, banner
                assert "?install=" not in page
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                section = _section(page)
                assert "It can’t install an update by itself now: the folder of the exe" in section
                assert "?install=" not in section and 'id="update-trusted"' not in section
                for i, command in enumerate(how.commands, 1):
                    assert (f'<code class="mono token-box" id="updates-cmd-{i}">{command}'
                            "</code>") in section
                st, _h, page = a.call("GET", f"/settings?install={MINOR}", headers={"Cookie": admin})
                assert "can’t be installed now" in _section(page)
                _stop(a)
            # ... and one that is updated with its own tool says nothing of installing
            with installer(install.Installer()), App(_config(folder)) as a:
                _api(a, "POST", "admin", {})
                admin = _sign_in(a, "admin")
                st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                section = _section(page)
                assert "by itself" not in section.split("</p>", 1)[1] and "?install=" not in page
                st, out = _api(a, "GET", "viewer")
                assert out["install"]["available"] is False and out["install"]["kind"] == ""
                _stop(a)

            # ---- the Linux binary under systemd: what root's installer trusts
            linux = lane("linux")
            if linux is not None:
                kept = getattr(linux, "trusted_sources", None)
                linux.trusted_sources = lambda: [{"kind": "github"},
                                                 {"kind": "folder", "path": "/mnt/other"}]
                try:
                    with installer(Fake()), App(_config(folder)) as a:
                        admin = _sign_in(a, "admin")
                        st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                        section = _section(page)
                        trusted = section.split('id="update-trusted"', 1)[1].split("</p>", 1)[0]
                        assert '<span class="mono">github</span>' in trusted and \
                            '<span class="mono">folder /mnt/other</span>' in trusted, trusted
                        assert f"Not among them: folder {folder}." in section, section[-900:]
                        linux.trusted_sources = lambda: [{"kind": "folder", "path": folder + "/"}]
                        a.state.updates._asked_at = 0.0
                        st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
                        assert 'id="update-trusted"' in page and "Not among them" not in page
                        _stop(a)
                finally:
                    if kept is not None:
                        linux.trusted_sources = kept
                    else:
                        del linux.trusted_sources
    finally:
        service.WATCH_S = kept_watch
    print("pages: Install in the banner and Settings -> Updates for admins; the step before "
          "it (what it interrupts, the approval); the progress the page asks for, 204 while "
          "nothing changed, 286 once it ended; how it ended, on the dashboard too; the "
          "reason and the command where the installation can't; what root's installer "
          "trusts; Turkish  OK")


# ---------------------------------------------------------------------------- command line
class _Terminal(io.StringIO):
    def isatty(self):
        return True


def _update(config, **kw):
    out, err = io.StringIO(), io.StringIO()
    raw = io.BytesIO()
    kept = sys.stdout
    sys.stdout = types.SimpleNamespace(buffer=raw, flush=lambda: None, write=out.write)
    try:
        with contextlib.redirect_stderr(err):
            code = cli.update(config, **kw)
    finally:
        sys.stdout = kept
    return code, raw.getvalue().decode("utf-8") + out.getvalue(), err.getvalue()


def _audit_log(data_dir):
    try:
        with open(os.path.join(data_dir, "audit.log"), encoding="utf-8") as fh:
            return [line.rstrip("\n").split("\t") for line in fh]
    except OSError:
        return []


def test_command_line():
    from ser2netweb import accounts
    assert cli.UPDATE_ACTOR == accounts.ACTOR
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        where = {"api": gh.url, "site": gh.url}

        def fresh(name, config=None):
            data = os.path.join(tmp, name)
            os.makedirs(data)
            path = os.path.join(data, "config.json")
            if config is not None:
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(config, fh)
            return data, path
        # an installation that does not install by itself: said, nothing touched
        data, config = fresh("none")
        code, out, err = _update(config, yes=True, **where)
        assert code == 1 and "does not install an update by itself" in out and \
            "--check-update" in out, (out, err)
        assert os.listdir(data) == [] and gh.requests == []
        cant = Fake(kind=install.PIP, restarts=False, ok=False, why="no pip here")
        with installer(cant):
            code, out, err = _update(config, yes=True, **where)
        assert code == 1 and "by itself: no pip here" in out and os.listdir(data) == []

        fake = Fake(kind=install.PIP, restarts=False)
        fake.as_owner = None   # (pip's: what it keeps in the data folder, as its owner)
        with installer(fake):
            # it asks first: not without a terminal, and "no" installs nothing
            data, config = fresh("asks", {"admin_ui": {"port": 8080}})
            code, out, err = _update(config, stdin=io.StringIO(""), **where)
            assert code == 1 and "asks before it installs" in err and "--yes" in err, err
            # (nor where nobody answers: Windows calls NUL a terminal)
            code, out, err = _update(config, stdin=_Terminal(""), **where)
            assert code == 1 and "asks before it installs" in err and "--yes" in err, err
            code, out, err = _update(config, stdin=_Terminal("n\n"), **where)
            assert code == 1 and f"Install ser2netweb {MINOR} over {__version__} now?" in out
            assert "nothing was installed" in err and not fake.calls
            assert files_of(data) == [] and _audit_log(data) == []
            code, out, err = _update(config, stdin=_Terminal("y\n"), **where)
            assert code == 0 and len(fake.calls) == 1, (out, err)
            assert callable(fake.as_owner), "the data folder is written as its owner's"
            with fake.as_owner():   # (not root here: nothing changes)
                pass
            assert f"ser2netweb {MINOR} is in place" in out and "next start" in out, out
            assert "release notes: https://github.com/haliskilic/ser2netweb/releases/tag/v" in out
            request = fake.calls[0]
            assert request["requested_by"] == "(command line)" and request["service"] == ""
            assert fake.seen[0]["pending"]["snapshot"] == {"mappings": [], "can_buses": []}
            assert files_of(data) == ["pending.json", "request.json"]
            records = _audit_log(data)
            assert len(records) == 1 and records[0][1:] == [
                "local", "update_install",
                f"{__version__} → {MINOR} (pip, request {request['id']})", "(command line)"]
            assert "config.json is kept as backups/" in out and os.listdir(
                os.path.join(data, "backups"))
            # one at a time
            code, out, err = _update(config, yes=True, **where)
            assert code == 1 and "under way already" in err and len(fake.calls) == 1

            # --yes; only the version asked for; up to date
            data, config = fresh("yes")
            code, out, err = _update(config, yes=True, version=PATCH, **where)
            assert code == 1 and f"have ser2netweb {MINOR}, not {PATCH}" in err, err
            assert files_of(data) == []
            code, out, err = _update(config, yes=True, version=MINOR, **where)
            assert code == 0 and len(fake.calls) == 2, (out, err)
            gh.publish(__version__)
            data, config = fresh("current")
            code, out, err = _update(config, yes=True, **where)
            assert code == 0 and "up to date" in out and len(fake.calls) == 2, (out, err)
            code, out, err = _update(config, yes=True, version=MINOR, **where)
            assert code == 1 and len(fake.calls) == 2

            # --from DIR: that folder, whatever config.json's sources are
            mirror = _mirror(tmp, MAJOR)
            data, config = fresh("from", {"updates": {"require_github_match": False}})
            n = len(gh.requests)
            code, out, err = _update(config, yes=True, source_dir=mirror, **where)
            assert code == 0 and len(fake.calls) == 3 and fake.calls[2]["version"] == MAJOR
            assert f"update sources: folder {mirror}" in out and len(gh.requests) == n
            assert stage.read_staged(data)["source"] == {"kind": "folder", "where": mirror}
            code, out, err = _update(config, yes=True, source_dir=os.path.join(tmp, "nowhere"),
                                     **where)
            assert code == 1 and "is not a folder" in err
            # ... not verified (GitHub can't be reached): only named and confirmed, or typed
            gh.down = True
            data, config = fresh("unverified")
            code, out, err = _update(config, yes=True, source_dir=mirror, **where)
            assert code == 1 and f"--version {MAJOR}" in err and "could not be verified" in out
            assert files_of(data) == [] and len(fake.calls) == 3
            code, out, err = _update(config, source_dir=mirror, stdin=_Terminal("yes\n"), **where)
            assert code == 1 and "not approved" in err and len(fake.calls) == 3
            code, out, err = _update(config, source_dir=mirror, stdin=_Terminal(""), **where)
            assert code == 1 and f"--version {MAJOR}" in err and len(fake.calls) == 3, err
            code, out, err = _update(config, source_dir=mirror, stdin=_Terminal(f"{MAJOR}\n"),
                                     **where)
            assert code == 0 and len(fake.calls) == 4, (out, err)
            assert stage.read_staged(data)["approved_by"] == "(command line)"
            assert [r[2] for r in _audit_log(data)] == ["update_approve", "update_install"]
            data, config = fresh("unverified-yes")
            code, out, err = _update(config, yes=True, version=MAJOR, source_dir=mirror, **where)
            assert code == 0 and len(fake.calls) == 5, (out, err)
            assert fake.seen[4]["staged"]["approved_by"] == "(command line)"
            gh.down = False
            gh.publish(MINOR)

        # an installer that fails: said, the files go, the audit log has both
        def breaks(data_dir, request):
            raise install.InstallError("the wheel could not be installed")
        with installer(Fake(kind=install.PIP, restarts=False, then=breaks)):
            data, config = fresh("fails")
            code, out, err = _update(config, yes=True, **where)
            assert code == 1 and "the wheel could not be installed" in err, err
            assert files_of(data) == []
            assert [r[2] for r in _audit_log(data)] == ["update_install", "update_failed"]

        # an installer that restarts ser2netweb: its outcome is waited for
        def ends(state, detail=""):
            def then(data_dir, request):
                install.write_json(install.file_path(data_dir, install.OUTCOME_FILE),
                                   install.new_outcome(request, state, detail))
            return then
        with installer(Fake(kind=install.WINDOWS_SERVICE, then=ends(install.INSTALLED))):
            data, config = fresh("service")
            code, out, err = _update(config, yes=True, **where)
            assert code == 0 and f"ser2netweb {MINOR} is installed and runs" in out, (out, err)
        with installer(Fake(kind=install.WINDOWS_SERVICE,
                            then=ends(install.ROLLED_BACK, "the service did not start"))):
            data, config = fresh("service-back")
            code, out, err = _update(config, yes=True, **where)
            assert code == 1 and "(rolled-back): the service did not start" in err, err

        # root, for the system's binary: staged in a folder of root's own, then the Linux
        # installer's install_release with the id pending.json has
        asked: list = []

        def direct(code, state=None):
            def install_release(data_dir, version, staged_file, *, request_id="", say=None):
                with open(staged_file, "rb") as fh:
                    size = len(fh.read())
                pending = install.read_pending(data_dir)
                asked.append((data_dir, version, staged_file, request_id, size, pending))
                say("root's installer speaking")
                if state is not None:
                    install.write_json(install.file_path(data_dir, install.OUTCOME_FILE),
                                       install.new_outcome({"id": request_id, "from": __version__,
                                                            "version": version}, state, "refused"))
                return code
            return install_release
        data, config = fresh("root")
        code, out, err = _update(config, yes=True, direct=direct(0), **where)
        assert code == 0 and "root's installer speaking" in out and \
            f"ser2netweb {MINOR} is installed and runs" in out, (out, err)
        got_dir, version, staged_file, rid, size, pending = asked[0]
        assert (got_dir, version) == (data, MINOR) and size == 2048
        assert os.path.basename(staged_file) == wheel(MINOR) and not staged_file.startswith(data)
        assert not os.path.exists(staged_file), "root's own folder goes afterwards"
        assert pending["id"] == rid and pending["installer"] == install.LINUX_SYSTEMD and \
            (pending["from"], pending["to"]) == (__version__, MINOR), pending
        assert stage.read_staged(data) is None, "nothing staged in the service's folder"
        assert files_of(data) == ["pending.json"], "the new version finds it"
        assert [r[2] for r in _audit_log(data)] == ["update_install"]
        data, config = fresh("root-refused")
        code, out, err = _update(config, yes=True, direct=direct(1, install.FAILED), **where)
        assert code == 1 and f"ser2netweb {MINOR} was not installed: refused" in out, (out, err)
        assert files_of(data) == [], "nothing changed, nothing restarted: its files go"
        data, config = fresh("root-back")
        code, out, err = _update(config, yes=True, direct=direct(1, install.ROLLED_BACK), **where)
        assert code == 1 and files_of(data) == ["outcome.json", "pending.json"], \
            "the version that runs again deals with these"

    # the options
    args = cli.parse_args(["--update", "--version", "1.2.3", "--from", "d", "--yes"])
    assert (args.update, args.version, args.update_from, args.yes) == (True, "1.2.3", "d", True)
    assert cli.parse_args([]).update is False and cli.parse_args(["--update"]).yes is False
    for argv in (["--yes"], ["--from", "d"], ["--update", "--version"],
                 ["--update", "--make-update-mirror", "d"], ["--version", "1.2.3"]):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                cli.parse_args(argv)
        except SystemExit as e:
            assert e.code == 2, argv
        else:
            raise AssertionError(argv)
    seen: list = []
    kept = cli.update, cli.system_ca_certificates
    cli.update = lambda config, **kw: seen.append((config, kw)) or 0
    cli.system_ca_certificates = lambda: seen.append("ca")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            assert cli.main(["--update", "--data-dir", tmp, "--version", "1.2.3", "--from", "d",
                             "--yes", "--service-name", "line2"]) == 0
            assert seen == ["ca", (os.path.join(tmp, "config.json"), {
                "version": "1.2.3", "source_dir": "d", "yes": True, "service_name": "line2"})]
            seen.clear()
            assert cli.main(["--update", "--data-dir", tmp]) == 0
            assert seen[1][1] == {"version": None, "source_dir": None, "yes": False,
                                  "service_name": "ser2netweb"}, seen
    finally:
        cli.update, cli.system_ca_certificates = kept
    print("command line: --update asks first (or --yes), installs only the version asked "
          "for, --from DIR; an unverified release only named and confirmed, or typed; one "
          "at a time; an installer that restarts ser2netweb is waited for; root's run for "
          "the system's binary goes to the Linux installer  OK")


_watched: dict = {"data": "", "owner": False, "outside": []}   # (an audit hook stays for good)


def _watch_writes(event, args):
    data = _watched["data"]
    if not data or _watched["owner"]:
        return
    if event == "open":
        if not isinstance(args[2], int) or not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            return
    elif event not in ("os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.chmod",
                       "shutil.rmtree"):
        return
    paths = args[:2] if event == "os.rename" else args[:1]
    for path in paths:
        if isinstance(path, str) and os.path.abspath(path).startswith(data + os.sep):
            _watched["outside"].append((event, os.path.relpath(path, data)))


def test_written_as_the_owner():
    """--update as root in another account's data folder (stood in for: this isn't root):
    everything in it is written and removed as that account; what only root can read in
    --from DIR is read by root; a release staged before is used again, a refused one goes;
    what is root's in updates/ is said."""
    sys.addaudithook(_watch_writes)

    def owner_of(hidden=""):
        @contextlib.contextmanager
        def as_owner(folder):
            was, _watched["owner"] = _watched["owner"], True
            if hidden:
                os.rename(hidden, hidden + ".hidden")   # (a folder that account can't read)
            try:
                yield
            finally:
                if hidden:
                    os.rename(hidden + ".hidden", hidden)
                _watched["owner"] = was
        return as_owner

    kept = cli._as_owner_of, cli._other_owner, cli._roots_updates_folder
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        mirror = _mirror(tmp, MAJOR)
        cli._other_owner = os.stat
        cli._roots_updates_folder = lambda folder: ""   # (tried below; root may run this)
        try:
            cases = [("verified", False, ""), ("named", True, "")]
            if os.name == "posix":   # (elsewhere nobody acts as another account)
                cases.append(("unreadable", False, mirror))
            for name, github, hidden in cases:
                data = os.path.join(tmp, name)
                os.makedirs(os.path.join(data, "updates", "staged", "1.0.0"))
                config = os.path.join(data, "config.json")
                with open(config, "w", encoding="utf-8") as fh:
                    json.dump({"updates": {"require_github_match": github}}, fh)
                _watched.update(data=data, outside=[])
                cli._as_owner_of = owner_of(hidden)
                fake = Fake(kind=install.PIP, restarts=False)
                begin = fake.begin

                def unwatched(folder, request, begin=begin, data=data):
                    _watched["data"] = ""   # (the stand-in takes the lock itself)
                    begin(folder, request)
                    _watched["data"] = data
                fake.begin = unwatched
                where = {"source_dir": mirror, "api": "http://127.0.0.1:9",
                         "site": "http://127.0.0.1:9"}
                with installer(fake):
                    code, out, err = _update(config, **where)
                    assert code == 1 and "fetching" in out and "asks before" in err or github, err
                    code, out, err = _update(config, yes=True, version=MAJOR, **where)
                assert "is there already, verified again" in out, (name, out)
                assert code == 0 and len(fake.calls) == 1, (name, err, out)
                assert not _watched["outside"], (name, _watched["outside"][:6])
                assert os.listdir(os.path.join(data, "updates", "staged")) == [MAJOR]
            # the source's files don't agree any more: what was staged of it goes
            install.clean_up(data)
            stage.remove_staged(data)
            _watched.update(data="", outside=[])
            cli._as_owner_of = owner_of()
            with installer(Fake(kind=install.PIP, restarts=False)):
                assert _update(config, **where)[0] == 1
                assert stage.read_staged(data) is not None
                with open(os.path.join(mirror, SUMS), "w") as fh:
                    fh.write("0" * 64 + "  " + wheel(MAJOR) + "\n")
                _watched["data"] = data
                code, out, err = _update(config, **where)
            _watched["data"] = ""
            assert code == 1 and "is refused" in err, err
            assert stage.read_staged(data) is None and not _watched["outside"], _watched
        finally:
            _watched["data"] = ""
            cli._as_owner_of, cli._other_owner, cli._roots_updates_folder = kept
        if os.name == "posix":
            real = os.geteuid, os.stat, os.lstat
            data = os.path.join(tmp, "verified")
            updates = os.path.join(data, "updates")
            staged = os.path.join(updates, "staged")
            root = types.SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR)
            account = types.SimpleNamespace(st_uid=991, st_gid=990, st_mode=stat.S_IFDIR)

            def said(roots: str) -> str:
                """What is said when `roots` is root's and all else in the folder isn't."""
                os.geteuid = lambda: 0
                os.stat = lambda p, **k: account if p == data else real[1](p, **k)
                os.lstat = lambda p, **k: root if p == roots else (
                    real[2](p, **k) and account)
                try:
                    return cli._roots_updates_folder(data)
                finally:
                    os.geteuid, os.stat, os.lstat = real
            for path in (updates, staged, os.path.join(staged, MAJOR),
                         os.path.join(updates, "update.lock"),
                         os.path.join(updates, "pending.json")):
                assert os.path.lexists(path) and said(path).startswith(f"{path} belongs to root")
                assert f"chown -R 991:990 '{updates}'" in said(path), said(path)
            assert said("") == ""
    print("--update as root: what it writes and removes in the data folder is the folder's "
          "owner's; a --from folder only root can read; what is root's in updates/ is said  OK")


# --update in an interpreter of its own, as the command line has it: what is imported, and
# what is asked of the network, while root acts as the data folder's owner
_AS_OWNER = """
import contextlib, os, sys
from ser2netweb import cli
from ser2netweb.updates import howto, install
if sys.platform == "win32":   # (there --update never acts as another account, and what
    from ser2netweb import winservice   # sets a file's access rights loads this)
found, inside = [], [False]
def network(event, args):
    if inside[0] and event.startswith(("socket.", "urllib.")):
        found.append(event)
sys.addaudithook(network)
@contextlib.contextmanager
def as_owner(folder):
    before, was = set(sys.modules), inside[0]
    inside[0] = True
    try:
        yield
    finally:
        inside[0] = was
        found.extend(sorted(set(sys.modules) - before))
class Fake(install.Installer):
    def available(self):
        return True, ""
    def begin(self, data_dir, request):
        pass
cli._as_owner_of, cli._other_owner = as_owner, os.stat
cli._roots_updates_folder = lambda folder: ""
install.installer_for = lambda state: Fake(kind=install.PIP, restarts=False)
howto.asset_key = lambda kind=None: "wheel"
code = cli.update(sys.argv[1], version=sys.argv[2], yes=True)
sys.stdout.flush()
print("while acting as the owner:", found)
sys.exit(code)
"""


def test_nothing_loaded_as_the_owner():
    """--update as root in another account's data folder, from a web server: the sources are
    asked as root, and no module is loaded first while root acts as that account, which may
    be unable to read them (the files the standalone binary unpacked are root's only)."""
    import functools
    import http.server
    import subprocess

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    with tempfile.TemporaryDirectory() as tmp:
        mirror = _mirror(tmp, MAJOR)
        srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Quiet, directory=mirror))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            config = os.path.join(tmp, "data", "config.json")
            os.makedirs(os.path.dirname(config))
            with open(config, "w", encoding="utf-8") as fh:
                json.dump({"updates": {"require_github_match": False, "sources": [
                    {"kind": "url", "url": f"http://localhost:{srv.server_port}/"}]}}, fh)
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            done = subprocess.run(
                [sys.executable, "-c", _AS_OWNER, config, MAJOR], cwd=root, timeout=120,
                capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "NO_PROXY": "*"})
        finally:
            srv.shutdown()
            srv.server_close()
        assert done.returncode == 0, (done.stdout[-600:], done.stderr[-600:])
        assert "while acting as the owner: []" in done.stdout, done.stdout[-600:]
        assert stage.read_staged(os.path.dirname(config))["version"] == MAJOR
    print("--update as root from a web server: nothing is asked or loaded for the first time "
          "while root acts as the data folder's owner  OK")


def test_outcome_already_removed():
    """The new version read the installer's outcome.json and removed it before --update
    looked: update-state.json says how it ended. An exit code 0 for the version that runs."""
    from ser2netweb.updates import service

    with tempfile.TemporaryDirectory() as tmp:
        mirror = _mirror(tmp, MAJOR)
        kept = cli.UPDATE_OUTCOME_EXTRA_S, install.HEALTH_TIMEOUT_S
        cli.UPDATE_OUTCOME_EXTRA_S, install.HEALTH_TIMEOUT_S = 2.0, 1.0
        try:
            for state, files_gone, expected in (
                    (install.INSTALLED, True, 0), (install.ROLLED_BACK, True, 1),
                    (install.INSTALLED, False, 1)):   # (the installer still decides)
                def then(data_dir, request, state=state, files_gone=files_gone):
                    service.save_state(os.path.join(data_dir, service.STATE_FILE), {
                        "format": service.STATE_FORMAT,
                        "last": {"id": request["id"], "state": state, "detail": "said so"}})
                    if files_gone:
                        install.clean_up(data_dir)
                data = os.path.join(tmp, f"{state}-{files_gone}")
                os.makedirs(data)
                config = os.path.join(data, "config.json")
                with open(config, "w", encoding="utf-8") as fh:
                    json.dump({"updates": {"require_github_match": False}}, fh)
                with installer(Fake(kind=install.WINDOWS_SERVICE, then=then)):
                    code, out, err = _update(config, yes=True, source_dir=mirror)
                assert code == expected, (state, files_gone, code, err)
                if state == install.ROLLED_BACK:
                    assert "(rolled-back): said so" in err, err
                elif not files_gone:
                    assert "has not said how it ended" in err, err
        finally:
            cli.UPDATE_OUTCOME_EXTRA_S, install.HEALTH_TIMEOUT_S = kept
        # the version that runs, asked for by name: up to date, as without --version
        with installer(Fake(kind=install.PIP, restarts=False)):
            code, out, err = _update(config, yes=True, version=__version__, source_dir=mirror)
        assert code == 0 and f"up to date: ser2netweb {__version__}" in out, (code, err)
    print("--update: an outcome the new version removed first is read from update-state.json; "
          "--version X of the version that runs is up to date  OK")


def main():
    test_installer_for()
    test_pip()
    test_pip_way_back()
    test_guards()
    test_selfcheck()
    test_install_flow()
    test_install_refusals()
    test_installer_fails()
    test_download_mode()
    test_after_a_restart()
    test_places_stay_out()
    test_rest_api()
    test_pages()
    test_command_line()
    test_written_as_the_owner()
    test_nothing_loaded_as_the_owner()
    test_outcome_already_removed()
    print("\nPASS: installing a release (the flow, the check of itself, REST, pages, "
          "--update)")


if __name__ == "__main__":
    main()
