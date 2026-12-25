"""A pip / pipx environment's update: what test_update_install.py's test_pip and
test_pip_way_back leave out (ser2netweb/updates/install/pip.py). Nothing is installed: pip
is never run here (a stand-in answers for it), the environments are folders laid out as pip
leaves them, in a temporary folder.

  * what the environment is: pip missing (a module without a spec), a Python the system
    manages (EXTERNALLY-MANAGED in its standard library; a virtual environment in it is its
    user's; a Python that can't say where its library is), a Python without a user site or
    without site.getsitepackages() (an embedded one: the user's own packages still do);
  * how pip is started: a session of its own (POSIX), no console and a process group of
    its own (Windows, the service has none) - with a stand-in for subprocess; in a neutral
    folder (no module of the current one is run), not ended by a service's SIGTERM; the
    server's own modules loaded before it; the command to run by hand;
  * the copy of the version that runs (wheel_of_installed): refused without pip's RECORD,
    with a WHEEL that names no tag, a .dist-info folder that gives no wheel's name, a
    RECORD entry without a SHA-256, a folder or a FIFO in a file's place, a file that is
    gone since pip installed it (not left out of the copy), a full disk (no temporary file
    left), a folder that is not there; a good one has every file but pip's own notes, the
    compiled ones and what lies outside the site folder;
  * previous/ as Windows reaches it (by its path, no folder descriptors) as well as by its
    descriptor: kept and installed again; a link or a file in its place, a kept wheel that
    is a folder, a previous.json that is no JSON, no UTF-8, too large, or a folder (the copy
    can't be written: no temporary file left); others may write it (POSIX: not used; the
    rule is POSIX's only);
  * a private copy that can't be read: refused, nothing left in the temporary folder.

Run: python3 tests/updates/test_update_pip.py
"""
import contextlib
import errno
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb.updates import install
from ser2netweb.updates.install import pip as pipmod

POSIX = os.name == "posix"
FILES = {"ser2netweb/__init__.py": b'__version__ = "9.9.8"\n',
         "ser2netweb/web/static/app.js": b"// the browser's part\n" * 20}


class _Sys:
    """The sys module as pip.py sees it, with some of its values replaced."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, name):
        return getattr(sys, name)


@contextlib.contextmanager
def patched(*triples):
    saved = [(obj, name, getattr(obj, name)) for obj, name, _v in triples]
    try:
        for obj, name, value in triples:
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in reversed(saved):
            setattr(obj, name, value)


def refused(fn, *words):
    try:
        fn()
    except install.InstallError as e:
        for word in words:
            assert word in str(e), (word, str(e))
        return str(e)
    raise AssertionError(f"accepted; expected a refusal that says {words}")


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def laid_out(site_dir, version="9.9.8", *, files=None, tag="py3-none-any", info=None,
             record=True, extra=(), hashes=None):
    """ser2netweb `version` in `site_dir` as pip leaves it: its files, a .dist-info folder
    (`info`) with METADATA, WHEEL (`tag`; None: no Tag line), INSTALLER and RECORD (none
    unless `record`); `extra`: RECORD lines besides; `hashes`: {file: what RECORD says of
    its hash instead}. Compiled files and the console script as pip adds them."""
    files = dict(FILES if files is None else files)
    info = info or f"ser2netweb-{version}.dist-info"
    ours = {f"{info}/METADATA": f"Metadata-Version: 2.1\nName: ser2netweb\nVersion: "
                                f"{version}\n".encode(),
            f"{info}/WHEEL": ("Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                              + (f"Tag: {tag}\n" if tag is not None else "")).encode(),
            f"{info}/INSTALLER": b"pip\n",
            "ser2netweb/__pycache__/__init__.cpython-314.pyc": b"compiled"}
    every = {**files, **ours}
    for rel, data in every.items():
        write(os.path.join(site_dir, *rel.split("/")), data)
    if record:
        lines = [f"{rel},{(hashes or {}).get(rel, pipmod._record_hash(d))},{len(d)}"
                 for rel, d in every.items()]
        lines += ["../../../bin/ser2netweb,sha256=AAAA,12", *extra, f"{info}/RECORD,,"]
        write(os.path.join(site_dir, info, "RECORD"), ("\n".join(lines) + "\n").encode())
    return site_dir


# ---------------------------------------------------------------------------- the environment
def test_environment():
    with tempfile.TemporaryDirectory() as tmp:
        # pip: a module of that name without a spec is no pip
        kept = sys.modules.get("pip")
        fake = types.ModuleType("pip")
        fake.__spec__ = None
        sys.modules["pip"] = fake
        try:
            assert pipmod._has_pip() is False
        finally:
            if kept is None:
                sys.modules.pop("pip", None)
            else:
                sys.modules["pip"] = kept
        assert isinstance(pipmod._has_pip(), bool)
        # a Python the system manages: EXTERNALLY-MANAGED in its standard library
        stdlib = os.path.join(tmp, "lib", "python3")
        os.makedirs(stdlib)
        config = types.SimpleNamespace(get_path=lambda name: stdlib)
        system = _Sys(prefix="/usr", base_prefix="/usr")
        with patched((pipmod, "sys", system), (pipmod, "sysconfig", config)):
            assert pipmod._externally_managed() is False, "no marker"
            write(os.path.join(stdlib, "EXTERNALLY-MANAGED"), b"[externally-managed]\n")
            assert pipmod._externally_managed() is True
        # ... a virtual environment in it is its user's
        with patched((pipmod, "sys", _Sys(prefix=os.path.join(tmp, "venv"), base_prefix="/usr")),
                     (pipmod, "sysconfig", config)):
            assert pipmod._externally_managed() is False
        # ... a Python that can't say where its library is: not taken for a managed one

        def nowhere(name):
            raise KeyError(name)
        with patched((pipmod, "sys", system),
                     (pipmod, "sysconfig", types.SimpleNamespace(get_path=nowhere))):
            assert pipmod._externally_managed() is False

        # a Python without a user site, or without getsitepackages (an embedded one)
        site_dir = os.path.join(tmp, "site-packages")
        package = os.path.join(site_dir, "ser2netweb")
        os.makedirs(package)
        inst = pipmod.PipInstaller(executable="py", package_dir=package)

        def none():
            raise AttributeError("no user site in this Python")
        with patched((pipmod, "_has_pip", lambda: True),
                     (pipmod, "_externally_managed", lambda: False),
                     (pipmod.site, "getusersitepackages", none),
                     (pipmod.site, "getsitepackages", lambda: [site_dir])):
            assert inst._user_site() is False
            assert inst.available() == (True, "") and "--user" not in inst.command("w.whl")
            pipmod.site.getsitepackages = none
            ok, why = inst.available()
            assert not ok and "--target" in why, why
            pipmod.site.getusersitepackages = lambda: site_dir   # (the user's own packages)
            assert inst.available() == (True, "")
            assert inst.command("w.whl") == ["py", "-c", pipmod._PIP, "install", "--upgrade",
                                             "--no-input", "--disable-pip-version-check",
                                             "--user", "w.whl"]
    print("the environment: no pip (a module without a spec), a Python the system manages "
          "(not a venv in it, not one that can't say), no user site, no getsitepackages "
          "(the user's own packages still do)  OK")


class _Popen:
    """subprocess.Popen as a stand-in: notes how it is started, says "done", exits 0."""
    started = []

    def __init__(self, cmd, stdin=None, stdout=None, stderr=None, **extra):
        _Popen.started.append((cmd, stdin, stderr, extra))
        stdout.write(b"done\n")
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        raise AssertionError("killed")


def test_how_pip_starts():
    fake = types.SimpleNamespace(Popen=_Popen, DEVNULL=subprocess.DEVNULL,
                                 STDOUT=subprocess.STDOUT,
                                 TimeoutExpired=subprocess.TimeoutExpired,
                                 CREATE_NO_WINDOW=0x08000000, CREATE_NEW_PROCESS_GROUP=0x200)
    for platform, extra in (("win32", {"creationflags": 0x08000200}),
                            ("linux", {"start_new_session": True})):
        _Popen.started.clear()
        with patched((pipmod, "sys", _Sys(platform=platform)), (pipmod, "subprocess", fake)):
            extra["cwd"] = pipmod.neutral_dir()
            assert pipmod._run(["py", "-m", "pip", "install", "x.whl"], 30.0) == (0, "done\n")
        assert _Popen.started == [(["py", "-m", "pip", "install", "x.whl"], subprocess.DEVNULL,
                                   subprocess.STDOUT, extra)], (platform, _Popen.started)
    print("pip starts with no input and its output caught: a session of its own (POSIX), no "
          "console and a process group of its own (Windows)  OK")


@contextlib.contextmanager
def env_vars(**values):
    kept = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in kept.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_working_directory():
    """Files named like modules in the folder ser2netweb was started in are not run."""
    here = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        for name in ("pip.py", "random.py", "runpy.py", "signal.py", "importlib.py"):
            write(os.path.join(tmp, name), b"print('PLANTED'); raise SystemExit(3)\n")
        os.chdir(tmp)
        try:
            for cmd in ([sys.executable, "-c", pipmod._PIP, "--version"],
                        [sys.executable, "-c", pipmod._PROBE],
                        [sys.executable, "-m", "pip", "--version"]):
                _code, said = pipmod._run(cmd, 60.0)   # (an environment may have neither)
                assert "PLANTED" not in said, (cmd[1:], said[-300:])
            # ... nor by the boot line alone, were the working directory that folder
            with patched((pipmod, "neutral_dir", lambda: tmp)):
                for code in (pipmod._PIP, pipmod._PROBE):
                    _code, said = pipmod._run([sys.executable, "-c", code, "--version"], 60.0)
                    assert "PLANTED" not in said, said[-300:]
            _code, said = pipmod._run([sys.executable, "-c",
                                       "import os; print(os.getcwd())"], 60.0)
            assert os.path.realpath(said.strip()) != tmp, said
        finally:
            os.chdir(here)
    if pipmod._has_pip():
        code, said = pipmod._run([sys.executable, "-c", pipmod._PIP, "--version"], 60.0)
        assert code == 0 and said.startswith("pip "), (code, said[-300:])
    print("pip and the version check load nothing from the folder ser2netweb was started "
          "in  OK")


def until(cond, what, seconds=30.0):
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def test_stop_does_not_end_pip():
    """A service's stop sends SIGTERM to every process of the unit: pip (a stand-in) goes on
    to its own end."""
    if not POSIX:
        return
    with tempfile.TemporaryDirectory() as tmp:
        ready, go = os.path.join(tmp, "ready"), os.path.join(tmp, "go")
        write(os.path.join(tmp, "pip", "__init__.py"), b"")
        write(os.path.join(tmp, "pip", "__main__.py"), f"""
import os, sys, time
with open({ready + ".tmp"!r}, "w") as fh:
    fh.write(str(os.getpid()))
os.rename({ready + ".tmp"!r}, {ready!r})
end = time.monotonic() + 30
while not os.path.exists({go!r}) and time.monotonic() < end:
    time.sleep(0.02)
print("whole", sys.argv[1:], flush=True)
raise SystemExit(7)
""".encode())
        got = []
        inst = pipmod.PipInstaller(executable=sys.executable, package_dir=tmp)
        with env_vars(PYTHONPATH=tmp):
            t = threading.Thread(target=lambda: got.append(pipmod._run(
                [*inst.command("x.whl")[:4], "x.whl"], 60.0)))
            t.start()
            until(lambda: os.path.exists(ready) or got, "pip never started")
            assert not got, got
            with open(ready, encoding="ascii") as fh:
                pid = int(fh.read())
            for sig in (signal.SIGTERM, signal.SIGHUP):
                os.kill(pid, sig)
            time.sleep(0.2)     # (a signal that ends it has done so by then)
            write(go, b"")
            t.join(60)
        assert got == [(7, "whole ['install', 'x.whl']\n")], got
    print("a stop's SIGTERM (and SIGHUP) does not end pip halfway  OK")


def test_own_modules_loaded_first():
    """The server loads its own modules before pip replaces their files."""
    later = "ser2netweb.can.hub"
    if later in sys.modules:
        raise AssertionError(f"{later} is loaded already: choose another module")
    seen = []

    def run(_cmd, _timeout):
        seen.append(later in sys.modules)
        return 0, "9.9.9\n"
    with tempfile.TemporaryDirectory() as tmp:
        name, content = "ser2netweb-9.9.9-py3-none-any.whl", b"the wheel"
        write(os.path.join(install.staged_dir(tmp, "9.9.9"), name), content)
        request = install.new_request("9.9.9", {
            "key": "wheel", "name": name, "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest()}, "admin", running="9.9.8")
        inst = pipmod.PipInstaller(executable="py", run=run)
        with patched((pipmod.PipInstaller, "available", lambda self: (True, "")),
                     (pipmod.PipInstaller, "keep", lambda self, *_a: "kept")):
            inst.as_owner = contextlib.nullcontext
            inst.begin(tmp, request)
            assert seen[0] is False, "--update ends after it: nothing to load"
            seen.clear()
            inst.as_owner = None
            inst.begin(tmp, request)
    assert seen[0] is True, f"{later} is loaded from the new release's files"
    assert "ser2netweb.__main__" not in sys.modules
    print("ser2netweb's own modules are loaded before pip replaces their files  OK")


def test_command_by_hand():
    with tempfile.TemporaryDirectory() as tmp:
        python = os.path.join(tmp, "Jane Doe", "python")
        said = pipmod.back_command(tmp, "9.9.8", python)
        quoted = f'"{python}"' if os.name == "nt" else f"'{python}'"
        assert said == f"{quoted} -m pip install ser2netweb==9.9.8", said
    print("the command by hand: a Python's path with a space is one word  OK")


# ---------------------------------------------------------------------------- the kept copy
def test_copy_refused():
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        # a good one first: the fixture is what pip leaves
        site_dir = laid_out(os.path.join(tmp, "good"))
        path, sha256, size = pipmod.wheel_of_installed(site_dir, "9.9.8", out)
        assert os.path.basename(path) == "ser2netweb-9.9.8-py3-none-any.whl"
        with open(path, "rb") as fh:
            raw = fh.read()
        assert (hashlib.sha256(raw).hexdigest(), len(raw)) == (sha256, size)
        with zipfile.ZipFile(path) as zf:
            assert sorted(zf.namelist()) == sorted([
                *FILES, "ser2netweb-9.9.8.dist-info/METADATA",
                "ser2netweb-9.9.8.dist-info/WHEEL", "ser2netweb-9.9.8.dist-info/RECORD"])
        os.remove(path)

        def case(name, words, **kw):
            site = laid_out(os.path.join(tmp, name), **kw)
            refused(lambda: pipmod.wheel_of_installed(site, "9.9.8", out), *words)
            assert os.listdir(out) == [], (name, os.listdir(out))
        case("norecord", ["pip's RECORD of ser2netweb can't be read"], record=False)
        case("notag", ["ser2netweb-9.9.8.dist-info/WHEEL names no tag"], tag=None)
        case("oddtag", ["WHEEL names no tag"], tag="py3 none any")
        case("upper", ["'SER2NETWEB-9.9.8-py3-none-any.whl' is not a wheel's name"],
             info="SER2NETWEB-9.9.8.dist-info")
        case("unhashed", ["pip's RECORD has no SHA-256 for ser2netweb/web/static/app.js"],
             hashes={"ser2netweb/web/static/app.js": ""})
        case("md5", ["pip's RECORD has no SHA-256 for ser2netweb/__init__.py"],
             hashes={"ser2netweb/__init__.py": "md5=AAAA"})
        # a folder, or (POSIX) a FIFO, where RECORD lists a file: never read as one (a FIFO
        # holds nobody)
        site = laid_out(os.path.join(tmp, "folder"),
                        extra=(f"ser2netweb/data.bin,{pipmod._record_hash(b'x')},1",))
        os.makedirs(os.path.join(site, "ser2netweb", "data.bin"))
        refused(lambda: pipmod.wheel_of_installed(site, "9.9.8", out),
                "ser2netweb/data.bin can't be read")
        assert os.listdir(out) == []
        if hasattr(os, "mkfifo"):
            os.rmdir(os.path.join(site, "ser2netweb", "data.bin"))
            os.mkfifo(os.path.join(site, "ser2netweb", "data.bin"))
            refused(lambda: pipmod.wheel_of_installed(site, "9.9.8", out),
                    "ser2netweb/data.bin can't be read (not a regular file)")
            assert os.listdir(out) == []
        # a file pip installed that is gone since: refused, not left out of the copy (from
        # Python 3.12 on, importlib.metadata's list of the files skips those that are gone)
        site = laid_out(os.path.join(tmp, "gone"))
        os.remove(os.path.join(site, "ser2netweb", "web", "static", "app.js"))
        refused(lambda: pipmod.wheel_of_installed(site, "9.9.8", out),
                "ser2netweb/web/static/app.js can't be read")
        assert os.listdir(out) == []
        # a full disk while it is written: refused, no temporary file left
        real = os.fsync

        def full(fd):
            raise OSError(errno.ENOSPC, "No space left on device")
        os.fsync = full
        try:
            refused(lambda: pipmod.wheel_of_installed(site_dir, "9.9.8", out),
                    "the wheel could not be written (No space left on device)")
        finally:
            os.fsync = real
        assert os.listdir(out) == []
        # a folder that is not there
        refused(lambda: pipmod.wheel_of_installed(site_dir, "9.9.8", os.path.join(tmp, "no")),
                "the wheel could not be written")
        assert not os.path.exists(os.path.join(tmp, "no"))
    print("the copy of the version that runs: refused without RECORD, with no wheel tag, no "
          "wheel's name, an entry without SHA-256, a file that is no regular file or gone, "
          "a full disk or no folder (nothing left behind); a good one leaves pip's notes, compiled "
          "files and the console script out  OK")


# ---------------------------------------------------------------------------- previous/
@contextlib.contextmanager
def environment(tmp):
    """A pip environment with 9.9.8 in it, 9.9.9 staged, a stand-in for pip that answers
    `answers` in turn. Yields (installer, data_dir, request, runs, answers)."""
    site_dir = laid_out(os.path.join(tmp, "site-packages"))
    data_dir = os.path.join(tmp, "data")
    staged = install.staged_dir(data_dir, "9.9.9")
    content = b"the wheel of 9.9.9"
    name = "ser2netweb-9.9.9-py3-none-any.whl"
    write(os.path.join(staged, name), content)
    asset = {"key": "wheel", "name": name, "size": len(content),
             "sha256": hashlib.sha256(content).hexdigest()}
    request = install.new_request("9.9.9", asset, "admin", running="9.9.8")
    runs, answers = [], []

    def run(cmd, timeout):
        runs.append(cmd)
        return answers.pop(0)
    inst = pipmod.PipInstaller(executable="py", package_dir=os.path.join(site_dir, "ser2netweb"),
                               run=run)
    with patched((pipmod, "_has_pip", lambda: True),
                 (pipmod, "_externally_managed", lambda: False),
                 (pipmod.site, "getsitepackages", lambda: [site_dir]),
                 (pipmod.site, "getusersitepackages", lambda: os.path.join(tmp, "user"))):
        yield inst, data_dir, request, runs, answers


def _kept_cycle(tmp):
    """Keep 9.9.8, then install it again; previous/'s refusals. Returns what was checked."""
    with environment(tmp) as (inst, data_dir, request, runs, answers):
        folder = pipmod.previous_dir(data_dir)
        answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
        inst.begin(data_dir, request)
        kept = pipmod.read_kept(data_dir)
        assert kept is not None and "is kept as" in inst.notes[0], inst.notes
        assert sorted(os.listdir(folder)) == ["previous.json", kept["name"]]
        pending = install.new_pending(request, install.PIP, {})
        answers[:] = [(0, "ok\n"), (0, "9.9.8\n")]
        assert inst.roll_back(data_dir, pending) == os.path.join(folder, kept["name"])
        assert runs[-2][-1].endswith(kept["name"]) and "--no-index" in runs[-2]

        # previous.json that is no JSON, no UTF-8, too large: no copy is known
        kept_file = os.path.join(folder, "previous.json")
        with open(kept_file, "rb") as fh:
            good = fh.read()
        for bad in (b"{not json", b'{"format": 1, "name": "\xff"}',
                    b" " * (install.JSON_MAX_BYTES + 1)):
            write(kept_file, bad)
            assert pipmod.read_kept(data_dir) is None, bad[:20]
            refused(lambda: inst.roll_back(data_dir, pending), "no copy of 9.9.8 was kept")
        write(kept_file, good)
        assert pipmod.read_kept(data_dir) == kept
        # the kept wheel a folder: no file to install
        wheel = os.path.join(folder, kept["name"])
        os.rename(wheel, wheel + ".real")
        os.mkdir(wheel)
        said = refused(lambda: inst.roll_back(data_dir, pending), "the kept copy of 9.9.8")
        assert ("is not a regular file" in said) if POSIX else ("can't be read" in said), said
        os.rmdir(wheel)
        os.rename(wheel + ".real", wheel)
        # previous.json can't be written (a folder in its place): no way back, said; the
        # update goes on, and no temporary file is left
        os.remove(kept_file)
        os.makedirs(os.path.join(kept_file, "x"))
        answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
        inst.begin(data_dir, request)
        assert inst.notes[0].startswith("WARNING: 9.9.8 could not be kept for the way back "
                                        "(the copy could not be written"), inst.notes
        assert not [n for n in os.listdir(folder) if n.endswith(".tmp")], os.listdir(folder)
        assert pipmod.read_kept(data_dir) is None
        shutil.rmtree(kept_file)
        # others may write previous/: not used where that can be told (POSIX)
        if POSIX:
            answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            os.chmod(folder, 0o777)
            assert pipmod.read_kept(data_dir) is None
            with patched((pipmod, "sys", _Sys(platform="win32"))):
                assert pipmod.read_kept(data_dir) is not None, \
                    "on Windows the folder's own permissions decide"
            os.chmod(folder, 0o700)
        # a file, or (POSIX) a link, in previous/'s place: not used, nothing written there
        shutil.rmtree(folder)
        write(folder, b"not a folder")
        assert pipmod.read_kept(data_dir) is None
        refused(lambda: inst.roll_back(data_dir, pending), "can't be used",
                "never through a link")
        answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
        inst.begin(data_dir, request)
        assert "can't be used" in inst.notes[0], inst.notes
        with open(folder, "rb") as fh:
            assert fh.read() == b"not a folder"
        os.remove(folder)
        if POSIX:
            elsewhere = os.path.join(tmp, "elsewhere")
            os.makedirs(elsewhere)
            os.symlink(elsewhere, folder)
            refused(lambda: inst.roll_back(data_dir, pending), "never through a link")
            answers[:] = [(0, "ok\n"), (0, "9.9.9\n")]
            inst.begin(data_dir, request)
            assert "never through a link" in inst.notes[0] and os.listdir(elsewhere) == []
            os.remove(folder)


def test_previous_folder():
    """previous/ reached by its descriptor (where the system has them) and by its path, as
    on Windows: the same rules either way."""
    ways = [("by its path", False)] + ([("by its descriptor", True)] if pipmod._AT else [])
    for what, at in ways:
        with tempfile.TemporaryDirectory() as tmp, patched((pipmod, "_AT", at)):
            try:
                _kept_cycle(tmp)
            except AssertionError as e:
                raise AssertionError(f"{what}: {e}") from e
    print("previous/ by its path (as on Windows) and by its descriptor: kept, installed again; "
          "previous.json no JSON, no UTF-8, too large or a folder (no temporary file left); "
          "the kept wheel a folder; others may write it (POSIX); a file or a link in its "
          "place  OK")


def test_private_copy_unreadable():
    with tempfile.TemporaryDirectory() as tmp:
        scratch = os.path.join(tmp, "scratch")
        os.makedirs(scratch)
        src = os.path.join(tmp, "x.whl")
        write(src, b"wheel")
        fd = os.open(src, os.O_WRONLY | getattr(os, "O_BINARY", 0))   # (can't be read)
        with patched((tempfile, "tempdir", scratch)):
            refused(lambda: pipmod._private_copy(fd, "x.whl", "0" * 64, 5, "the staged wheel",
                                                 "the file"), "the staged wheel can't be copied")
        assert os.listdir(scratch) == [], "the private folder goes"
        try:
            os.close(fd)
        except OSError:
            pass   # (closed with its file object)
        else:
            raise AssertionError("the descriptor was left open")
    print("a private copy that can't be read: refused, its folder removed, the descriptor "
          "closed  OK")


def main():
    test_environment()
    test_how_pip_starts()
    test_working_directory()
    test_stop_does_not_end_pip()
    test_command_by_hand()
    test_own_modules_loaded_first()
    test_copy_refused()
    test_previous_folder()
    test_private_copy_unreadable()
    print("\nPASS: a pip environment's update: what it is, the kept copy, previous/")


if __name__ == "__main__":
    main()
