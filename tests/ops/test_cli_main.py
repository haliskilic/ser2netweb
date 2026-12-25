"""The command line (ser2netweb/cli.py), driven in-process with argv: exit codes and what
it writes, for the paths the server-level tests don't take.

Checks:
  * option rules: --reload with --set-password / --sign-out-all refused (exit 2);
    --config outside --data-dir warned about; the old start script's name noted;
  * SER2NETWEB_LIB_OVERRIDE (and its 2.9.x name): a folder goes first on sys.path, a
    missing one stops with its variable's name;
  * --licenses from a source checkout, from an executable with its licence file and from
    one without (this version's copy online);
  * `ser2netweb helper` and `python -m ser2netweb.helper` refuse outside Linux;
    `python -m ser2netweb` and `python -m ser2netweb.cli` run the command line;
  * --about: a component whose version can't be read shows '?'; folders on another drive
    or relative ones are not shortened;
  * root's installer is used only by root running the binary ser2netweb-install.sh
    installed, and then --update uses that service's data directory; the exe a Windows
    service runs is recognised by its path; _as_owner_of changes nothing on Windows, for
    a non-root user and for a folder root can't read;
  * --update's failures: config.json that can't be read, another update being prepared,
    a staged file that changed, an installer that fails while ser2netweb runs (outcome
    left for it), an installer's notes, one that restarts and never says how it ended;
  * --install-service (Windows' calls stood in for): refused for a pip install; the
    first-run step prints config.json's notes; the Windows Firewall hint only when
    something listens beyond the loopback;
  * --service: dependencies that can't load are written to all.log and the event log.
Nothing is installed and no service is touched: the Windows and update calls are stand-ins.

Run: python3 tests/ops/test_cli_main.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, ROOT)

from ser2netweb import __version__, cli, layout, winservice
from ser2netweb.updates import install, stage

LINUX = sys.platform.startswith("linux")


@contextlib.contextmanager
def patched(obj, **values):
    """Set attributes of `obj` for the block (a name it didn't have is removed after)."""
    missing = object()
    saved = {k: getattr(obj, k, missing) for k in values}
    for k, v in values.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is missing:
                delattr(obj, k)
            else:
                setattr(obj, k, v)


@contextlib.contextmanager
def environ(**values):
    saved = {k: os.environ.get(k) for k in values}
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def call(fn, *args, **kw):
    """(exit code, stdout, stderr) of fn(*args, **kw): a SystemExit is its exit code (a
    message: 1, and the message goes to stderr, as Python prints it)."""
    out, err, raw = io.StringIO(), io.StringIO(), io.BytesIO()
    kept = sys.stdout
    sys.stdout = types.SimpleNamespace(buffer=raw, flush=lambda: None, write=out.write)
    try:
        with contextlib.redirect_stderr(err):
            try:
                code = fn(*args, **kw)
            except SystemExit as e:
                if isinstance(e.code, str):
                    err.write(e.code + "\n")
                    code = 1
                else:
                    code = e.code or 0
    finally:
        sys.stdout = kept
    return code, raw.getvalue().decode("utf-8") + out.getvalue(), err.getvalue()


def test_option_rules():
    for argv in (["--reload", "--set-password", "admin"], ["--reload", "--sign-out-all"]):
        code, _out, err = call(cli.parse_args, argv)
        assert code == 2 and "--reload can't be combined with --set-password or " \
            "--sign-out-all" in err, (argv, code, err)
    tmp = tempfile.mkdtemp(prefix="s2n_cli_")
    try:
        data, other = os.path.join(tmp, "data"), os.path.join(tmp, "elsewhere")
        os.makedirs(other)
        args = cli.parse_args(["--data-dir", data, "--config", os.path.join(other, "c.json")])
        note = cli.split_layout_note(args)
        assert note.startswith("WARNING: --config ") and f"in {other}" in note, note
        args = cli.parse_args(["--data-dir", data, "--config", os.path.join(data, "c.json")])
        assert cli.split_layout_note(args) == ""
        assert cli.split_layout_note(cli.parse_args(["--config", "c.json"])) == ""
        # main(): the warning on stderr and in the start-up notes, the old script's name too
        from ser2netweb import standalone
        kept = list(standalone.notes)
        try:
            with patched(cli, print_about=lambda: 0):
                code, _out, err = call(cli.main, ["--no-bootstrap", "--about", "--data-dir",
                                                  data, "--config",
                                                  os.path.join(other, "c.json")],
                                       started_as="ser2net.py")
            assert code == 0 and "ser2netweb: WARNING: --config" in err, (code, err)
            assert any(n.startswith("WARNING: --config") for n in standalone.notes)
            assert cli.OLD_SCRIPT_NOTE.format(script="ser2net.py") in standalone.notes
        finally:
            standalone.notes[:] = kept
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("options: --reload alone; --config outside --data-dir warned (stderr and start-up "
          "notes); the old script's name noted  OK")


def test_lib_override():
    tmp = tempfile.mkdtemp(prefix="s2n_lib_")
    missing = os.path.join(tmp, "nowhere")
    try:
        for name in ("SER2NETWEB_LIB_OVERRIDE", "SER2NET_LIB_OVERRIDE"):
            other = "SER2NET_LIB_OVERRIDE" if name.startswith("SER2NETWEB") else \
                "SER2NETWEB_LIB_OVERRIDE"
            with environ(**{name: missing, other: None}):
                code, _out, err = call(cli.main, ["--licenses"])
            assert code == 1 and f"{name}: not a directory: {missing}" in err, (name, err)
        kept = list(sys.path)
        try:
            with environ(SER2NETWEB_LIB_OVERRIDE=f"  {tmp}  ", SER2NET_LIB_OVERRIDE=None):
                cli.apply_lib_override()
            assert sys.path[0] == os.path.abspath(tmp), sys.path[:2]
        finally:
            sys.path[:] = kept
        with environ(SER2NETWEB_LIB_OVERRIDE="", SER2NET_LIB_OVERRIDE=missing):
            cli.apply_lib_override()  # (the new name set to "" turns the old one off)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("SER2NETWEB_LIB_OVERRIDE / SER2NET_LIB_OVERRIDE: a folder first on sys.path, a "
          "missing one stops naming its variable  OK")


def test_licenses():
    assert layout.kind() not in layout.PIP_KINDS, "run from the source checkout"
    code, out, _err = call(cli.print_licenses)
    assert code == 0 and "GNU AGPL-3.0-only" in out and \
        os.path.join(cli.ROOT, "THIRD-PARTY-NOTICES.md") in out, out
    tmp = tempfile.mkdtemp(prefix="s2n_meipass_")
    try:
        with open(os.path.join(tmp, "THIRD-PARTY-LICENSES.txt"), "w", encoding="utf-8") as fh:
            fh.write("bundled licence texts ✓\n")
        with patched(cli, FROZEN=True), patched(sys, _MEIPASS=tmp):
            code, out, _err = call(cli.print_licenses)
        assert code == 0 and out == "bundled licence texts ✓\n", out
        os.remove(os.path.join(tmp, "THIRD-PARTY-LICENSES.txt"))
        with patched(cli, FROZEN=True), patched(sys, _MEIPASS=tmp):
            code, out, _err = call(cli.print_licenses)
        assert code == 0 and f"/blob/v{__version__}/THIRD-PARTY-NOTICES.md" in out, out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("--licenses: the source checkout's notices, an executable's bundled file, else "
          "this version's copy online  OK")


def test_dependencies_without_bootstrap():
    """--no-bootstrap in a package of ser2netweb that has ./lib but no bootstrap.py: ./lib
    goes on sys.path and nothing is checked."""
    tmp = tempfile.mkdtemp(prefix="s2n_nobs_")
    kept_path, kept_mod = list(sys.path), sys.modules.get("bootstrap", None)
    try:
        os.makedirs(os.path.join(tmp, "lib"))
        sys.modules["bootstrap"] = None   # (import bootstrap: ImportError)
        with patched(cli, ROOT=tmp):
            assert cli.load_dependencies(cli.parse_args(["--no-bootstrap"]), refresh=False) \
                is None
        assert sys.path[:2] == [os.path.join(tmp, "lib"), tmp], sys.path[:2]
    finally:
        sys.path[:] = kept_path
        if kept_mod is None:
            sys.modules.pop("bootstrap", None)
        else:
            sys.modules["bootstrap"] = kept_mod
        shutil.rmtree(tmp, ignore_errors=True)
    print("--no-bootstrap without bootstrap.py: ./lib on sys.path, nothing checked  OK")


def test_helper_and_entry_points():
    with patched(sys, platform="win32"):
        code, _out, err = call(cli.main, ["helper", "--help"])
        assert code == 2 and "ser2netweb helper: a Linux service (CAN interfaces)" in err, err
        import runpy
        try:
            runpy.run_module("ser2netweb.helper", run_name="__main__")
        except SystemExit as e:
            assert e.code == "the ser2netweb helper is a Linux service", e.code
        else:
            raise AssertionError("python -m ser2netweb.helper ran outside Linux")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (os.environ.get("PYTHONPATH"), ROOT) if p))
    for module in ("ser2netweb", "ser2netweb.cli"):
        p = subprocess.run([sys.executable, "-m", module, "--version"], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        assert p.returncode == 0 and p.stdout.strip() == f"ser2netweb {__version__}", \
            (module, p.returncode, p.stdout, p.stderr)
    print("helper: refused outside Linux (the command and python -m); python -m ser2netweb "
          "and -m ser2netweb.cli run the command line  OK")


def test_about_details():
    root = os.path.abspath(os.path.join(tempfile.gettempdir(), "s2n_root"))
    inner = os.path.join(root, "pkg")
    # a relative root can't be compared with an absolute path: skipped, not an error
    assert cli._where(inner, [("<rel>", "relative/folder"), ("<r>", root)]) == \
        "<r>" + os.sep + "pkg"
    assert cli._where(root, [("<r>", root)]) == "<r>"
    assert cli._where(inner, [("<rel>", "relative/folder")]) == inner
    # a component without a version of its own or in its metadata: '?'
    from importlib import metadata

    from ser2netweb import optional
    real_load, real_version = optional.load, metadata.version

    def load(module, dist, root=""):
        if dist == "psutil":
            return types.SimpleNamespace(__name__="psutil", __version__=None), None
        return real_load(module, dist, root)

    def version(dist):
        if dist == "psutil":
            raise metadata.PackageNotFoundError(dist)
        return real_version(dist)
    with patched(optional, load=load), patched(metadata, version=version):
        code, out, _err = call(cli.print_about)
    line = next(ln for ln in out.splitlines() if ln.strip().startswith("psutil"))
    assert code == 0 and line.split() == ["psutil", "?", "()"], line
    assert out.startswith(f"ser2netweb {__version__}\nPython "), out[:200]
    print("--about: '?' for a version that can't be read; relative roots not used to "
          "shorten folders  OK")


def test_root_and_windows_detection():
    from ser2netweb.updates import howto
    assert cli._root_installer() is None, "not frozen: never root's installer"
    with patched(sys, platform="win32"):
        assert cli._root_installer() is None, "not Linux"
    if LINUX:
        from ser2netweb.updates.install import linux
        with patched(cli, FROZEN=True), patched(os, geteuid=lambda: 0), \
                patched(sys, executable=howto.INSTALL_SCRIPT_EXECUTABLE):
            assert cli._root_installer() is linux.install_release
        with patched(cli, FROZEN=True), patched(os, geteuid=lambda: 1000), \
                patched(sys, executable=howto.INSTALL_SCRIPT_EXECUTABLE):
            assert cli._root_installer() is None, "not root"
        # a build without the Linux installer: none
        name = "ser2netweb.updates.install.linux"
        kept_attr, kept_mod = install.linux, sys.modules[name]
        del install.linux
        sys.modules[name] = None
        try:
            with patched(cli, FROZEN=True), patched(os, geteuid=lambda: 0), \
                    patched(sys, executable=howto.INSTALL_SCRIPT_EXECUTABLE):
                assert cli._root_installer() is None
        finally:
            sys.modules[name], install.linux = kept_mod, kept_attr
        # --update without --data-dir / --config: then the service's data directory
        seen = []
        with patched(cli, _root_installer=lambda: linux.install_release,
                     system_ca_certificates=lambda: None,
                     update=lambda config, **kw: seen.append(config) or 0):
            assert cli.main(["--update"]) == 0
            assert cli.main(["--update", "--data-dir", "/srv/x"]) == 0
        assert seen == [os.path.join(layout.PACKAGE_DATA_DIR, "config.json"),
                        os.path.join("/srv/x", "config.json")], seen
    else:
        print("SKIP root's installer of the Linux binary: Linux only")
    # the exe a Windows service runs: recognised by its path (stand-ins for Windows)
    with patched(sys, platform="win32"), patched(cli, FROZEN=True):
        exe = winservice.installed_exe_path(winservice.check_name("line2"))
        with patched(sys, executable=exe):
            assert cli._service_of_this_exe("line2") == "line2"
            assert cli._service_of_this_exe("bad name/") == "", "a name it refuses"
        with patched(sys, executable=os.path.join(tempfile.gettempdir(), "other.exe")):
            assert cli._service_of_this_exe("line2") == ""
        # run without --service-name: the service its exe is named after, when registered
        def registration(name):
            if name not in ("line2", "ser2netweb"):
                raise winservice.ServiceError(f"There is no service named '{name}'.")
            return {"executable": winservice.installed_exe_path(name)}
        with patched(winservice, registration=registration):
            for service in ("line2", "ser2netweb"):
                with patched(sys, executable=winservice.installed_exe_path(service)):
                    for asked in ("ser2netweb", "line2"):
                        got = cli._service_of_this_exe(asked)
                        assert got == service, (got, service, asked)
            with patched(sys, executable=winservice.installed_exe_path("line3")):
                assert cli._service_of_this_exe("ser2netweb") == "", "no such service"
    assert cli._service_of_this_exe("line2") == "", "not frozen / not Windows"
    print("root's installer only for root running the installed binary (--update then uses "
          "its service's data directory); a service's exe recognised by its path  OK")


def test_as_owner_of():
    tmp = tempfile.mkdtemp(prefix="s2n_owner_")
    try:
        ran = []
        with patched(sys, platform="win32"):
            with cli._as_owner_of(tmp):
                ran.append("windows")
        with cli._as_owner_of(tmp):
            ran.append("as is")
        if hasattr(os, "geteuid"):
            uid = os.geteuid()
            with patched(os, geteuid=lambda: 0):  # root that can't read the folder: as it is
                with cli._as_owner_of(os.path.join(tmp, "gone")):
                    ran.append("root, no folder")
            assert os.geteuid() == uid
        assert ran[:2] == ["windows", "as is"], ran
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("_as_owner_of: nothing changes on Windows, for a non-root user, or for a folder "
          "root can't read  OK")


# ------------------------------------------------------------------------------- --update
class FakeInstaller:
    def __init__(self, kind=install.PIP, restarts=False, fail=None, notes=()):
        self.kind, self.restarts, self.fail, self.notes = kind, restarts, fail, list(notes)
        self.begun = []

    def available(self):
        return True, ""

    def begin(self, data_dir, request):
        self.begun.append(request["id"])
        if self.fail is not None:
            raise self.fail


STAGED = {"version": "99.0.0", "state": stage.AVAILABLE, "asset": {
    "key": "wheel", "name": "ser2netweb-99.0.0-py3-none-any.whl", "sha256": "0" * 64,
    "size": 1}, "source": {"kind": "folder", "where": "/mirror"}, "verification": {}}


def update(config, fake, **kw):
    """cli.update with `fake` as this installation's installer and a staged release
    (no download)."""
    with patched(install, installer_for=lambda state, **_kw: fake), \
            patched(stage, stage=lambda *a, **k: (dict(STAGED), {})):
        return call(cli.update, config, yes=True, **kw)


@contextlib.contextmanager
def running_ser2netweb(data_dir):
    """Another process holding the data directory's lock, as a running ser2netweb does."""
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys,time; sys.path.insert(0, sys.argv[2]); "
         "from ser2netweb import datalock; assert datalock.acquire(sys.argv[1]) is None; "
         "print('held', flush=True); time.sleep(60)", data_dir, ROOT],
        stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    try:
        assert holder.stdout.readline().strip() == "held"
        yield holder.pid
    finally:
        holder.kill()
        holder.wait(10)
        holder.stdout.close()


def test_update_failures():
    tmp = tempfile.mkdtemp(prefix="s2n_upd_")
    try:
        def fresh(name, text=None):
            folder = os.path.join(tmp, name)
            os.makedirs(folder)
            path = os.path.join(folder, "config.json")
            if text is not None:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
            return folder, path

        _d, config = fresh("unreadable", "{not json")
        code, out, err = update(config, FakeInstaller())
        assert code == 1 and f"--update: {config} can't be read" in err, (out, err)

        data, config = fresh("locked")
        with install.locked(data):   # another update is being prepared
            code, out, err = update(config, FakeInstaller())
        assert code == 1 and "another update is being prepared or installed" in err, err

        data, config = fresh("changed", "{}")
        code, out, err = update(config, FakeInstaller())   # nothing staged on disk
        assert code == 1 and "is not the one that was verified" in err, (out, err)
        assert "config.json is kept as backups/" in out, out

        with patched(stage, verify_staged=lambda data_dir, staged: None):
            # the installer fails while ser2netweb runs: the outcome is left for it
            data, config = fresh("fails-running")
            fake = FakeInstaller(fail=RuntimeError("disk on fire"))
            with running_ser2netweb(data):
                code, out, err = update(config, fake)
            assert code == 1 and "99.0.0 was not installed: RuntimeError: disk on fire" in err
            outcome = install.read_outcome(data, fake.begun[0])
            assert outcome is not None and outcome["state"] == install.FAILED and \
                outcome["detail"] == "RuntimeError: disk on fire", outcome
            assert install.read_pending(data) is not None, "the running one cleans up"
            with open(os.path.join(data, "audit.log"), encoding="utf-8") as fh:
                actions = [line.split("\t")[2] for line in fh]
            assert actions == ["update_install"], actions  # (update_failed: the running one's)

            # an installer's notes (pip: the way back), then "restart to run it"
            data, config = fresh("notes")
            code, out, err = update(config, FakeInstaller(notes=["to go back: pip install x"]))
            assert code == 0 and "to go back: pip install x\n" in out, (out, err)
            assert "ser2netweb 99.0.0 is in place; it runs from the next start" in out

            # an installer that restarts ser2netweb and never says how it ended
            data, config = fresh("silent")
            with patched(install, HEALTH_TIMEOUT_S=0.0), patched(cli, UPDATE_OUTCOME_EXTRA_S=0.0):
                code, out, err = update(config, FakeInstaller(kind=install.LINUX_SYSTEMD,
                                                              restarts=True))
            assert code == 1 and "the installer has not said how it ended" in err, (out, err)
            assert install.updates_dir(data) in err
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("--update: unreadable config.json, another update under way, a staged file that "
          "changed, an installer failing while ser2netweb runs (outcome left), notes, an "
          "installer that never reports  OK")


# ----------------------------------------------------------------------- Windows service
def test_install_service():
    tmp = tempfile.mkdtemp(prefix="s2n_svc_")
    try:
        data = os.path.join(tmp, "data")
        os.makedirs(data)
        # (the address comes from config.json, never from the test's environment)
        quiet = {name: None for base in ("BIND_IP", "PORT", "ADMIN_PASSWORD_FILE")
                 for name in (f"SER2NETWEB_{base}", f"SER2NET_{base}")}
        with patched(winservice, require_windows=lambda: None), environ(**quiet):
            with patched(layout, kind=lambda: layout.PIP):
                code, _out, err = call(cli.main, ["--install-service", "--no-bootstrap",
                                                  "--data-dir", data])
            assert code == 1 and "a pip / pipx install can't be a Windows service" in err, err

            def install_with(admin):
                with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as fh:
                    json.dump({"admin_ui": admin, "users": [], "mystery": 1}, fh)

                def fake_install(name, data_dir, config, *, prepare, **kw):
                    return prepare(os.path.join(data_dir, "config.json"))
                with patched(winservice, install=fake_install):
                    return call(cli.main, ["--install-service", "--no-bootstrap", "--data-dir",
                                           data, "--service-name", "line2"])
            code, out, err = install_with({"bind_ip": "0.0.0.0", "port": 8080})
            assert code == 0, (out, err)
            assert "mystery" in out, "config.json's notes are shown"
            assert "Windows Firewall: this service listens for other hosts" in out, out
            assert winservice.firewall_command("line2") in out
            assert 'delete rule name="ser2netweb (line2)"' in out, out
            code, out, err = install_with({"bind_ip": "127.0.0.1", "port": 8080})
            assert code == 0 and "Windows Firewall" not in out, out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("--install-service: refused for a pip install; config.json's notes shown; the "
          "firewall hint only when something listens beyond the loopback  OK")


def test_firewall_hint():
    """The Windows Firewall hint for whatever listens beyond this machine."""
    from ser2netweb.config import AppConfig

    def mapping(ip):
        return {"id": "bbbbbbbbbbbb", "name": "plc", "serial": {"port": "COM3"},
                "network": {"mode": "server", "bind_ip": ip, "port": 4001}}

    def bus(ip, enabled=True):
        return {"id": "aaaaaaaaaaaa", "name": "line", "enabled": enabled,
                "adapter": {"backend": "sim"},
                "services": {"socketcand": {"enabled": True, "bind_ip": ip, "port": 29536}}}

    def pool(ip, enabled=True):
        return {"name": "rot", "bind_ip": ip, "port": 5000, "enabled": enabled}
    key = "k" * 32
    for expected, extra in (
            (False, {}), (True, {"mappings": [mapping("0.0.0.0")]}),
            (False, {"mappings": [mapping("127.0.0.1")]}),
            (True, {"can_buses": [bus("0.0.0.0")]}), (False, {"can_buses": [bus("127.0.0.1")]}),
            (False, {"can_buses": [bus("0.0.0.0", False)]}),
            (True, {"pools": [pool("0.0.0.0")], "mappings": [mapping("127.0.0.1")]}),
            (False, {"pools": [pool("127.0.0.2")], "mappings": [mapping("127.0.0.1")]}),
            (True, {"cluster": {"enabled": True, "key": key}}),
            (False, {"cluster": {"enabled": True, "key": key, "discovery": False}})):
        cfg = AppConfig.from_dict({"admin_ui": {"bind_ip": "127.0.0.1", "port": 8080}, **extra})
        _code, out, _err = call(lambda cfg=cfg: cli._print_firewall_hint(cfg, "line2") or 0)
        assert ("netsh advfirewall" in out) is expected, (expected, extra, out)
    print("the firewall hint: mappings, port pools, CAN services, the cluster's discovery  OK")


def test_service_messages():
    """--install-service / --uninstall-service with a captured cp1252 output: a path it has
    no letter for is written all the same. --service run by hand: the reason, no traceback."""
    tmp = tempfile.mkdtemp(prefix="s2n_svcsay_")
    line = r"command: C:\Müşteri\ser2netweb"

    class Raw(io.BytesIO):
        def close(self):
            pass

    def says(*a, log=print, **kw):
        log(line)
    try:
        with patched(winservice, require_windows=lambda: None, install=says, uninstall=says), \
                patched(cli, load_dependencies=lambda args, refresh: None):
            for option in ("--uninstall-service", "--install-service"):
                raw = Raw()
                with patched(sys, stdout=io.TextIOWrapper(raw, encoding="cp1252",
                                                          errors="strict")):
                    code = cli.main([option, "--data-dir", tmp])
                assert code == 0 and line.encode("utf-8") in raw.getvalue(), (option, code)

            class Gone(io.BytesIO):
                def write(self, data):
                    raise BrokenPipeError(32, "the reader is gone")
            with patched(sys, stdout=types.SimpleNamespace(buffer=Gone(), flush=lambda: None)):
                assert cli.main(["--uninstall-service", "--data-dir", tmp]) == 0

        def refuses(*a, **kw):
            raise winservice.ServiceError("--service is used by the Service Control Manager")
        with patched(winservice, run=refuses):
            code, _out, err = call(lambda: cli.main(["--service", "--data-dir", tmp]))
        assert code == 1 and err == ("ser2netweb: --service is used by the Service Control "
                                     "Manager\n"), (code, err)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("a captured output's code page never stops an (un)install; --service by hand says "
          "why in one line  OK")


def test_service_start_failure():
    tmp = tempfile.mkdtemp(prefix="s2n_svcrun_")
    events = []
    try:
        def fake_run(name, serve, stop, log_path=None, on_ready=None):
            assert log_path == os.path.join(tmp, winservice.SERVICE_LOG)
            try:
                return serve()
            except SystemExit as e:
                return f"stopped: {e.code}"

        def broken(args, refresh):
            raise SystemExit("ser2netweb: ./lib holds an older release's dependencies")
        with patched(winservice, run=fake_run,
                     report_event=lambda source, text: events.append((source, text)) or True), \
                patched(cli, load_dependencies=broken):
            code = cli.main(["--service", "--data-dir", tmp, "--service-name", "line2"])
        assert code == "stopped: ser2netweb: ./lib holds an older release's dependencies", code
        with open(os.path.join(tmp, "all.log"), encoding="utf-8") as fh:
            log = fh.read()
        assert log.rstrip().endswith("ser2netweb: ./lib holds an older release's dependencies")
        assert events and events[0][0] == "line2" and \
            "The ser2netweb service 'line2' stopped: ser2netweb: ./lib holds" in events[0][1] \
            and os.path.join(tmp, "all.log") in events[0][1], events
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("--service: dependencies that can't load are written to all.log and the event "
          "log  OK")


def main():
    test_option_rules()
    test_lib_override()
    test_licenses()
    test_dependencies_without_bootstrap()
    test_helper_and_entry_points()
    test_about_details()
    test_root_and_windows_detection()
    test_as_owner_of()
    test_update_failures()
    test_install_service()
    test_service_start_failure()
    test_firewall_hint()
    test_service_messages()
    print("\nPASS: the command line")


if __name__ == "__main__":
    main()
