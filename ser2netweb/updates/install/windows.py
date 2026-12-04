"""The Windows service's exe, and an exe run by hand: installing a staged release
(ser2netweb/updates/install/__init__.py has the files the processes hand to each other).

A service (LocalSystem) can't replace the exe it runs, so its update has a process of its
own. ServiceInstaller.begin(), in the service, starts the STAGED exe as

    <data>\\updates\\staged\\<version>\\ser2netweb-windows-x64.exe --apply-update
        --data-dir <data> [--service-name NAME]

detached from the service, which that process stops a moment later: in no job object of
the service's, with none of its handles, with a working directory that is not replaced, and
without what PyInstaller's launcher left in the service's environment (a one-file exe that
takes it for its own runs from the service's unpacked files, which go when the service
stops).

apply_update() is that process. It holds <data>\\updates\\update.lock for as long as it
works (a second one does nothing), takes request.json away and then

  1. refuses unless it is the staged file of that request, staged.json, the release's
     manifest and SHA256SUMS agree about that file, the file has that size and SHA-256, the
     release is verified or an admin approved it, no account but SYSTEM and Administrators
     can change the data folder, the staged files, the program folder or a folder above the
     data folder, the service is one --install-service installed from the exe with this
     data folder, and the version is a release newer than the installed one (asked of the
     installed exe itself, whatever request.json says);
  2. has winservice.upgrade_exe() stop the service, put the exe in place and start it; the
     exe it replaced stays as <exe>.old, and comes back when the new one does not start;
  3. waits HEALTH_TIMEOUT_S for the new version's result.json (the request's id, ok) and
     the service running; if not, winservice.restore_previous() puts the old exe back and
     starts it;
  4. writes outcome.json: installed (the replaced exe is now <exe>.previous, the one kept
     there before is gone), rolled-back (the previous version runs again) or failed
     (nothing was changed, or the previous version could not be started again: the detail
     says which), and every step into <data>\\updates\\update.log.

An exe run by hand replaces its own file (ExeInstaller): the running exe is renamed to
<exe>.previous and the staged one copied in its place; the next start runs the new version.
The process that still runs is pointed at the renamed file, since PyInstaller reads the
modules it loads later from the exe by its path.

Standard library only.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Optional

from ... import __version__, clock, layout, winservice
from .. import MANIFEST, SUMS
from ..manifest import MANIFEST_MAX_BYTES, NAME, SUMS_MAX_BYTES, Manifest, ManifestError
from ..manifest import check_sums, parse_sums
from ..manifest import parse as parse_manifest
from ..version import classify, newer
from ..version import parse as parse_version
from . import (
    FAILED, HEALTH_TIMEOUT_S, INSTALLED, LOCK_FILE, OUTCOME_FILE, REQUEST_FILE, RESULT_FILE,
    ROLLED_BACK, STAGED_FILE, WINDOWS_EXE, WINDOWS_SERVICE, InstallError, Installer, file_path,
    new_outcome, read_json, remove, staged_dir, updates_dir, valid_request, write_json,
)

ASSET_KEY = "windows-x64"          # this platform's file in a release's manifest
LOG_NAME = "update.log"            # the installer's own log, in <data>/updates/
LOG_MAX_BYTES = 256 * 1024         # past this it starts anew (the old one kept as .1)
VERSION_TIMEOUT_S = 120.0          # how long the installed exe may take to say its version
POLL_S = 1.0                       # how often the installer looks for result.json
# CreateProcess flags (winbase.h): no console of the parent's, a process group of its own,
# outside the parent's job object where that job lets a process leave; no console window
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
# what PyInstaller's launcher sets for the process it starts, and what makes a launcher that
# finds them start anew all the same
_LAUNCHER_PREFIXES = ("_PYI_", "_MEIPASS")
_LAUNCHER_RESET = "PYINSTALLER_RESET_ENVIRONMENT"
_LAUNCHER_ARCHIVE = "_PYI_ARCHIVE_FILE"
_LIB_OVERRIDE = ("SER2NETWEB_LIB_OVERRIDE", "SER2NET_LIB_OVERRIDE")
# (as ser2netweb.datalock: the locked byte is far past the holder's process id)
_LOCK_OFFSET = 1 << 30

_popen: Callable[..., Any] = subprocess.Popen
_sleep: Callable[[float], None] = time.sleep
_started: list[Any] = []   # (a Popen object dropped while its process runs complains)


def _windows() -> bool:
    return sys.platform == "win32"


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _executable() -> str:
    return os.path.abspath(sys.executable)


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


# --------------------------------------------------------------------------
# the staged release
# --------------------------------------------------------------------------
def staged_exe(data_dir: str, request: dict[str, Any]) -> str:
    """Where the file `request` names is staged: <data>/updates/staged/<version>/<name>.
    InstallError unless it asks for this platform's file by a plain name."""
    asset = request["asset"]
    if asset.get("key") != ASSET_KEY:
        raise InstallError(f"the request is for the file {asset.get('key')!r} of the release, "
                           f"this installation takes {ASSET_KEY}")
    if not NAME.fullmatch(asset["name"]):
        raise InstallError(f"{asset['name']!r} is not a file name")
    return os.path.join(staged_dir(data_dir, request["version"]), asset["name"])


def _read_small(path: str, limit: int) -> bytes:
    """A small file's bytes (a regular file, never through a link). Raises InstallError."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        if os.path.islink(path):
            raise InstallError(f"{path} is a link")
        fd = os.open(path, flags)
    except OSError as e:
        raise InstallError(f"{path}: {e.strerror or e}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InstallError(f"{path} is not a file")
        raw = b""
        while len(raw) <= limit:
            chunk = os.read(fd, limit + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError as e:
        raise InstallError(f"{path}: {e.strerror or e}") from None
    finally:
        os.close(fd)
    if len(raw) > limit:
        raise InstallError(f"{path} is larger than {limit} bytes")
    return raw


def file_digest(path: str) -> tuple[str, int]:
    """(SHA-256 in hex, size) of a regular file that is no link. Raises InstallError."""
    h, size = hashlib.sha256(), 0
    try:
        if os.path.islink(path) or not stat.S_ISREG(os.lstat(path).st_mode):
            raise InstallError(f"{path} is not a file")
        with open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                h.update(chunk)
                size += len(chunk)
    except OSError as e:
        raise InstallError(f"{path}: {e.strerror or e}") from None
    return h.hexdigest(), size


def verify_staged(data_dir: str, request: dict[str, Any], path: str) -> Manifest:
    """`path` is the file `request` names, as it was staged: staged.json, the staged
    manifest and SHA256SUMS agree with the request about it, the release is verified (or an
    admin approved it), and the file has that size and SHA-256. Returns the release's
    manifest; raises InstallError."""
    version, asset = request["version"], request["asset"]
    folder = staged_dir(data_dir, version)
    wanted = (asset["name"], asset["sha256"], asset["size"])
    staged = read_json(os.path.join(folder, STAGED_FILE))
    if staged is None:
        raise InstallError(f"ser2netweb {version} is not staged ({STAGED_FILE} is missing "
                           f"in {folder}, or is not one)")
    was = staged.get("asset")
    if staged.get("version") != version or not isinstance(was, dict) or \
            (was.get("key"), was.get("name"), was.get("sha256"), was.get("size")) != \
            (ASSET_KEY, *wanted):
        raise InstallError(f"{STAGED_FILE} names another file than the request")
    approved = staged.get("approved_by")
    if staged.get("state") != "available" and not (
            staged.get("state") == "unverified" and isinstance(approved, str)
            and approved.strip()):
        raise InstallError(f"the staged ser2netweb {version} is not verified, and no admin "
                           "approved it")
    try:
        manifest = parse_manifest(_read_small(os.path.join(folder, MANIFEST),
                                              MANIFEST_MAX_BYTES))
        sums = parse_sums(_read_small(os.path.join(folder, SUMS), SUMS_MAX_BYTES))
    except ManifestError as e:
        raise InstallError(f"the staged release's files can't be used: {e}") from None
    listed = manifest.asset(ASSET_KEY)
    if manifest.version != version or listed is None or \
            (listed.name, listed.sha256, listed.size) != wanted:
        raise InstallError(f"the staged {MANIFEST} names another file than the request")
    differ = check_sums(manifest, sums)
    if differ:
        raise InstallError(f"the staged {MANIFEST} and {SUMS} don't agree ("
                           + ", ".join(f"{problem} {name}" for problem, name in differ[:3])
                           + ")")
    found = file_digest(path)
    if found != (asset["sha256"], asset["size"]):
        raise InstallError(f"{path} is not the file of the release: SHA-256 {found[0]}, "
                           f"{found[1]} bytes; the manifest says {asset['sha256']}, "
                           f"{asset['size']} bytes")
    return manifest


# --------------------------------------------------------------------------
# who can change what a LocalSystem service is about to run
# --------------------------------------------------------------------------
def unsafe_locations(paths: list[str], rights: int = winservice.DANGEROUS_RIGHTS,
                     unknown: bool = True) -> list[str]:
    """Of `paths`, those an account other than SYSTEM and Administrators can change, each
    as '<path> (<who>)'; with `unknown` also those whose permissions can't be read (not
    known is not safe)."""
    out = []
    for path in paths:
        who = winservice.writable_by_non_admins(path, rights)
        if who is None and unknown:
            out.append(f"{path} (its permissions can't be read)")
        elif who:
            out.append(f"{path} ({', '.join(who)})")
    return out


def _data_problems(data_dir: str) -> list[str]:
    """What is unsafe about a service's data folder for an update: the folder, its
    updates folder, and the folders above it that another account could rename (and so put
    a data folder of its own in its place)."""
    paths = [p for p in (data_dir, updates_dir(data_dir)) if os.path.lexists(p)] or [data_dir]
    above, folder = [], os.path.dirname(os.path.abspath(data_dir))
    while True:
        above.append(folder)
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return unsafe_locations(paths) + [
        f"{entry}, a folder above the data folder, which they can rename"
        for entry in unsafe_locations(above, winservice.RENAME_RIGHTS, unknown=False)]


def _staged_problems(data_dir: str, version: str, exe: str) -> list[str]:
    """What is unsafe about a staged release's files and their folders (one that is
    missing is verify_staged()'s to report)."""
    folder = staged_dir(data_dir, version)
    return unsafe_locations([p for p in (
        os.path.dirname(folder), folder, exe, os.path.join(folder, STAGED_FILE),
        os.path.join(folder, MANIFEST), os.path.join(folder, SUMS)) if os.path.lexists(p)])


def _unsafe_text(problems: list[str]) -> str:
    return ("accounts other than SYSTEM and Administrators can change " + "; ".join(problems)
            + ": nothing is installed from or to such a place (--install-service restricts "
            "the service's folders again)")


def _program_folder_writable() -> None:
    """The account this process runs as (the service's) can put a file into the program
    folder; else InstallError, before a service is stopped for nothing."""
    folder = winservice.install_dir()
    why = folder_problem(folder)
    if why:
        raise InstallError(f"the service's account can't write {folder} ({why}), so it can't "
                           "replace its exe: run the new exe with --install-service from an "
                           "elevated prompt")


# --------------------------------------------------------------------------
# one update at a time: <data>/updates/update.lock
# --------------------------------------------------------------------------
def take_lock(data_dir: str) -> Optional[int]:
    """Take the lock of this data folder's updates without waiting: its file descriptor,
    held until release_lock() or the end of the process (however it ends: the operating
    system drops it), or None when another process holds it. OSError when the lock file
    can't be opened."""
    fd = os.open(file_path(data_dir, LOCK_FILE),
                 os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    with contextlib.suppress(OSError):  # (only who holds it, for a reader)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd


def release_lock(fd: Optional[int]) -> None:
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)  # closing the file drops the lock


# --------------------------------------------------------------------------
# starting the installer, and other ser2netweb executables
# --------------------------------------------------------------------------
def clean_environment(environ: Optional[Any] = None) -> dict[str, str]:
    """The environment for a ser2netweb exe that must stand on its own: without what
    PyInstaller's launcher put into this process's (a one-file exe that finds it takes this
    process's unpacked files for its own, and loses them when this process ends), and
    without SER2NETWEB_LIB_OVERRIDE (the installer runs the staged program's own code)."""
    source = os.environ if environ is None else environ
    env = {k: v for k, v in source.items()
           if not k.upper().startswith(_LAUNCHER_PREFIXES) and k.upper() not in _LIB_OVERRIDE}
    env[_LAUNCHER_RESET] = "1"
    return env


def _neutral_dir() -> Optional[str]:
    """A working directory that is neither replaced nor another account's: System32."""
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    folder = os.path.join(root, "System32")
    return folder if os.path.isdir(folder) else None


def command(exe: str, data_dir: str, service_name: str) -> list[str]:
    """The installer's command line: the staged exe with --apply-update."""
    cmd = [exe, "--apply-update", "--data-dir", os.path.abspath(data_dir)]
    if service_name != winservice.DEFAULT_NAME:
        cmd += ["--service-name", service_name]
    return cmd


def start_detached(cmd: list[str]) -> int:
    """Start `cmd` so that it outlives this process and the service it is: no console,
    its own process group, outside this process's job object (when the job refuses that:
    inside it), none of this process's handles (only the three standard ones, on NUL), the
    system folder as its working directory. Returns its process id; raises InstallError."""
    def launch(flags: int) -> Any:
        return _popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, close_fds=True, cwd=_neutral_dir(),
                      env=clean_environment(), creationflags=flags)

    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
    try:
        try:
            proc = launch(flags)
        except PermissionError:  # a job object that keeps its processes: inside it, then
            proc = launch(flags & ~CREATE_BREAKAWAY_FROM_JOB)
    except OSError as e:
        raise InstallError(f"the installer could not be started ({cmd[0]}): "
                           f"{e.strerror or e}") from None
    _started.append(proc)
    return int(proc.pid)


def in_job() -> Optional[bool]:
    """Whether this process is in a job object, which may end it with the process that
    made the job (None: not known, or not on Windows). For the installer's log."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                          ctypes.POINTER(wintypes.BOOL)]
        answer = wintypes.BOOL()
        if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(answer)):
            return None
        return bool(answer.value)
    except Exception:
        return None


def installed_version(exe: str) -> Optional[str]:
    """The version the ser2netweb program file `exe` says it is (--version); None when it
    doesn't say one."""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=VERSION_TIMEOUT_S, stdin=subprocess.DEVNULL,
                             env=clean_environment(), cwd=_neutral_dir(),
                             creationflags=CREATE_NO_WINDOW if _windows() else 0)
    except (OSError, subprocess.SubprocessError):
        return None
    said = re.fullmatch(r"ser2netweb (\S+)", out.stdout.strip())
    if out.returncode != 0 or said is None or parse_version(said.group(1)) is None:
        return None
    return said.group(1)


# --------------------------------------------------------------------------
# the installers
# --------------------------------------------------------------------------
def _request(request: Optional[dict[str, Any]]) -> dict[str, Any]:
    checked = valid_request(request)
    if checked is None:
        raise InstallError("not a request to install a release")
    return checked


def _newer_than_this(version: str) -> None:
    if classify(__version__, version) is None:
        raise InstallError(f"ser2netweb {version} is not a release newer than this one "
                           f"({__version__})")


@dataclasses.dataclass
class ServiceInstaller(Installer):
    """ser2netweb as a Windows service that runs the exe --install-service put into
    %ProgramFiles%\\ser2netweb: the staged exe installs itself and restarts the service."""
    kind: str = WINDOWS_SERVICE
    restarts: bool = True
    service_name: str = winservice.DEFAULT_NAME

    def _where(self) -> tuple[str, str]:
        """(the service's exe, its data folder). Raises InstallError with why this service
        can't install an update by itself."""
        if not _windows():
            raise InstallError("a Windows service updates itself on Windows only")
        if not _frozen():
            raise InstallError("only the standalone exe installs an update by itself; a "
                               "service from a source checkout is updated like the checkout")
        try:
            name = winservice.check_name(self.service_name)
            registered = winservice.registration(name)
        except winservice.ServiceError as e:
            raise InstallError(str(e)) from None
        exe = winservice.installed_exe_path(name)
        if not _same_file(_executable(), exe) or not _same_file(registered["executable"], exe):
            raise InstallError(f"the service '{name}' does not run the copy --install-service "
                               f"keeps in {winservice.install_dir()}: run the new exe with "
                               "--install-service once")
        data_dir = winservice.state_dir(registered["data_dir"], registered["config"])
        problems = unsafe_locations([os.path.dirname(exe), exe]) + _data_problems(data_dir)
        if problems:
            raise InstallError(_unsafe_text(problems))
        return exe, data_dir

    def available(self) -> tuple[bool, str]:
        try:
            self._where()
        except InstallError as e:
            return False, str(e)
        return True, ""

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        """Start the staged exe as this service's installer (blocking: it reads the staged
        file once more first). Returns once that process runs; the service is stopped by
        it soon after."""
        request = _request(request)
        _exe, own_data = self._where()
        if not _same_file(own_data, data_dir):
            raise InstallError(f"the service '{self.service_name}' keeps its data in "
                               f"{own_data}, not in {data_dir}")
        if request.get("service") != self.service_name:
            raise InstallError(f"the request is for the service {request.get('service')!r}, "
                               f"this one is '{self.service_name}'")
        _newer_than_this(request["version"])
        staged = staged_exe(data_dir, request)
        problems = _staged_problems(data_dir, request["version"], staged)
        if problems:
            raise InstallError(_unsafe_text(problems))
        verify_staged(data_dir, request, staged)
        _program_folder_writable()
        try:
            lock = take_lock(data_dir)
        except OSError as e:
            raise InstallError(f"{file_path(data_dir, LOCK_FILE)}: {e.strerror or e}") from None
        if lock is None:
            raise InstallError("another update is being installed")
        release_lock(lock)  # (the installer takes it for itself)
        start_detached(command(staged, data_dir, self.service_name))


@dataclasses.dataclass
class ExeInstaller(Installer):
    """The standalone exe run by hand: its file is replaced where it is, and the next
    start runs the new version."""
    kind: str = WINDOWS_EXE
    restarts: bool = False

    def available(self) -> tuple[bool, str]:
        if not _windows():
            return False, "the exe replaces itself on Windows only"
        if not _frozen() or layout.kind() != layout.STANDALONE:
            return False, ("only the standalone exe replaces itself; this installation is "
                           "updated with its own tool")
        if _replaced:
            return False, (f"ser2netweb {_replaced[0]} is in place already and runs from the "
                           "next start: restart ser2netweb first")
        exe = _executable()
        if running_archive(exe) is None:
            return False, ("this build can't replace its program file while it runs: stop "
                           f"ser2netweb and put the new file in place of {exe}")
        why = folder_problem(os.path.dirname(exe))
        if why:
            return False, (f"{os.path.dirname(exe)}, the folder of the exe, can't be written "
                           f"({why}): run ser2netweb from a folder its account may change, or "
                           "replace the exe by hand")
        return True, ""

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        """Replace the running exe with the staged one (blocking: it copies and reads the
        file). Returns once the new file is in place; ser2netweb runs on as it is until it
        is restarted."""
        request = _request(request)
        ok, why = self.available()
        if not ok:
            raise InstallError(why)
        _newer_than_this(request["version"])
        staged = staged_exe(data_dir, request)
        verify_staged(data_dir, request, staged)
        try:
            lock = take_lock(data_dir)
        except OSError as e:
            raise InstallError(f"{file_path(data_dir, LOCK_FILE)}: {e.strerror or e}") from None
        if lock is None:
            raise InstallError("another update is being installed")
        try:
            swap_running_exe(staged, request["asset"]["sha256"], request["asset"]["size"])
            _replaced.append(request["version"])
        finally:
            release_lock(lock)


def installer(service_name: str = "") -> Installer:
    """How this installation of the standalone exe installs a staged release: as the
    service `service_name` when it runs as one (AppState.service_name), else as an exe
    run by hand."""
    return ServiceInstaller(service_name=service_name) if service_name else ExeInstaller()


# --------------------------------------------------------------------------
# an exe run by hand: its own file replaced while it runs
# --------------------------------------------------------------------------
_probed: dict[str, tuple[float, str]] = {}   # folder -> (when, why it can't be written)
_replaced: list[str] = []  # the version this process put in its exe's place (till it ends)
PROBE_KEPT_S = 60.0
REPLACE_RETRY_S = 20.0     # how long a rename is tried again while the file is in use


def folder_problem(folder: str) -> str:
    """Why a file can't be put into `folder` ('' when one can): found by making one, at
    most once a minute."""
    now = time.monotonic()
    known = _probed.get(folder)
    if known is not None and now - known[0] < PROBE_KEPT_S:
        return known[1]
    probe = os.path.join(folder, f".ser2netweb-{secrets.token_hex(4)}.tmp")
    why = ""
    try:
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.remove(probe)
    except OSError as e:
        why = e.strerror or str(e)
    _probed[folder] = (now, why)
    return why


def running_archive(exe: str) -> Any:
    """PyInstaller's reader of the modules inside the running one-file exe, when it reads
    them from `exe` by that path: it opens the file again for each module that is loaded
    later, so a process whose exe was renamed and replaced would read the new file with the
    old one's table. None for anything else (not such a build, a PyInstaller that works
    another way): then the exe is not replaced while it runs."""
    try:
        import pyimod02_importers
    except ImportError:
        return None
    reader = getattr(pyimod02_importers, "pyz_archive", None)
    path = getattr(reader, "_filename", None)
    if not isinstance(path, str) or not callable(getattr(reader, "extract", None)) \
            or not _same_file(path, exe):
        return None
    return reader


def _point_at(reader: Any, path: str, launcher: Optional[str]) -> None:
    """The running process reads its modules from `path`, its exe under a new name. With
    `launcher` (what PyInstaller's launcher is to find in the environment as this process's
    exe) a ser2netweb exe this process starts by the old path, as the CAN database parser,
    is not taken for a part of this process: the launcher compares the two, and one that is
    another version must unpack its own files."""
    reader._filename = path
    if launcher is not None:
        os.environ[_LAUNCHER_ARCHIVE] = launcher


def _replace(src: str, dst: str) -> None:
    """os.replace, tried again for REPLACE_RETRY_S while Windows says the file is in use
    (a scanner that looks at an exe that was just written)."""
    end = time.monotonic() + REPLACE_RETRY_S
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            _sleep(0.5)


def swap_running_exe(staged: str, sha256: str, size: int, *, exe: Optional[str] = None,
                     reader: Any = None) -> str:
    """Put a copy of `staged` (which must have that SHA-256 and size where it lands) in
    place of the running exe: the running one is renamed (Windows lets a running exe be
    renamed, not overwritten) and ends as <exe>.previous, in place of the one kept there
    before, which stays until the new file is in place. Returns that path. On a failure
    the exe is as it was: InstallError."""
    exe = _executable() if exe is None else exe
    reader = running_archive(exe) if reader is None else reader
    if reader is None:
        raise InstallError("this build can't replace its program file while it runs")
    new, old, previous = exe + ".new", exe + ".old", exe + winservice.PREVIOUS_SUFFIX
    was, launcher = reader._filename, os.environ.get(_LAUNCHER_ARCHIVE)
    named = launcher is not None and _same_file(launcher, exe)  # (while the file is there)
    try:
        shutil.copyfile(staged, new)
        if os.name == "posix":  # (where a file's mode says whether it is a program)
            shutil.copymode(exe, new)
        if file_digest(new) != (sha256, size):
            raise InstallError(f"the copy of {staged} in {os.path.dirname(exe)} is not the "
                               "file of the release")
        _replace(exe, old)
        _point_at(reader, old, old if named else None)
        try:
            _replace(new, exe)
        except OSError:
            _replace(old, exe)
            _point_at(reader, was, launcher if named else None)
            raise
    except OSError as e:
        remove(new)
        raise InstallError(f"the exe could not be replaced ({e.filename or exe}: "
                           f"{e.strerror or e})") from None
    except InstallError:
        remove(new)
        raise
    with contextlib.suppress(OSError):  # (else it stays as .old until the next update)
        _replace(old, previous)
        _point_at(reader, previous, previous if named else None)
        return previous
    return old


# --------------------------------------------------------------------------
# --apply-update: the installer process of a service's update
# --------------------------------------------------------------------------
class Log:
    """The installer's own log (it has no console): <data>/updates/update.log, one line
    per step with the time and the request's id; also printed, for whoever runs it in a
    console. Never raises."""

    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(updates_dir(data_dir), LOG_NAME)
        self.prefix = ""
        self._fh: Any = None
        with contextlib.suppress(OSError):
            if os.path.getsize(self.path) > LOG_MAX_BYTES:
                os.replace(self.path, self.path + ".1")
        with contextlib.suppress(OSError):
            self._fh = open(self.path, "a", encoding="utf-8", errors="replace")

    def __call__(self, text: str) -> None:
        line = f"{clock.stamp()} {self.prefix}{' '.join(str(text).split())}"
        if self._fh is not None:
            with contextlib.suppress(OSError, ValueError):
                self._fh.write(line + "\n")
                self._fh.flush()
        with contextlib.suppress(OSError, ValueError, UnicodeError):
            print(line, flush=True)

    def close(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError, ValueError):
                self._fh.close()
            self._fh = None


def wait_healthy(data_dir: str, request: dict[str, Any], service_name: str,
                 timeout: Optional[float] = None) -> str:
    """Wait for the new version's check of itself: result.json with the request's id that
    says ok, and the service running. '' once both are so; else why not: what the new
    version reports, or that `timeout` seconds (HEALTH_TIMEOUT_S) went by."""
    path = file_path(data_dir, RESULT_FILE)
    timeout = HEALTH_TIMEOUT_S if timeout is None else timeout
    end = time.monotonic() + timeout
    why = (f"ser2netweb {request['version']} did not report within {timeout:g} s that it "
           "runs as before")
    while True:
        result = read_json(path) if os.path.exists(path) else None
        if result is not None and result.get("id") == request["id"]:
            if result.get("version") != request["version"]:
                return (f"ser2netweb {result.get('version')!r} answered, not "
                        f"{request['version']}")
            if result.get("ok") is not True:
                problems = result.get("problems")
                said = "; ".join(str(p) for p in problems[:5]) if isinstance(problems, list) \
                    else ""
                return (f"ser2netweb {request['version']} reports that it does not run as "
                        f"before{': ' + said if said else ''}")
            try:
                if winservice.service_running(service_name):
                    return ""
            except winservice.ServiceError:
                pass
            why = (f"ser2netweb {request['version']} reported no problem, but the service "
                   "does not run")
        if time.monotonic() >= end:
            return why
        _sleep(POLL_S)


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _write_outcome(data_dir: str, request: dict[str, Any], state: str, detail: str,
                   log: Callable[[str], None]) -> None:
    """outcome.json, tried for a while: Windows refuses to replace a file another process
    is reading just then."""
    path = file_path(data_dir, OUTCOME_FILE)
    for attempt in range(20):
        try:
            write_json(path, new_outcome(request, state, detail))
            return
        except OSError as e:
            if attempt == 19:
                log(f"{OUTCOME_FILE} could not be written: {e.strerror or e}")
            else:
                _sleep(0.25)


def _checks(data_dir: str, name: str, request: dict[str, Any],
            log: Callable[[str], None]) -> None:
    """Everything that must hold before the service is touched. Raises InstallError."""
    version = request["version"]
    if not name or request.get("service") != name:
        raise InstallError(f"the request is for the service {request.get('service')!r}, the "
                           f"installer was started for {name!r}")
    try:
        winservice.check_name(name)
    except winservice.ServiceError as e:
        raise InstallError(str(e)) from None
    own, staged = _executable(), staged_exe(data_dir, request)
    if os.path.islink(staged) or not _same_file(own, staged):
        raise InstallError(f"--apply-update is for the staged file {staged}; this is {own}")
    if __version__ != version:
        raise InstallError(f"this file is ser2netweb {__version__}, the request asks for "
                           f"{version}")
    dest = winservice.installed_exe_path(name)
    problems = (_data_problems(data_dir) + _staged_problems(data_dir, version, staged)
                + unsafe_locations([winservice.install_dir(), dest]))
    if problems:
        raise InstallError(_unsafe_text(problems))
    manifest = verify_staged(data_dir, request, own)
    log(f"this is the file {STAGED_FILE} and the release's {MANIFEST} name (SHA-256 "
        f"{request['asset']['sha256']})")
    try:
        registered = winservice.registration(name)
    except winservice.ServiceError as e:
        raise InstallError(str(e)) from None
    if not _same_file(registered["executable"], dest):
        raise InstallError(f"the service '{name}' does not run the copy --install-service "
                           f"keeps in {winservice.install_dir()}")
    installed = installed_version(dest)
    if installed is None:
        raise InstallError(f"{dest} did not say which version it is")
    log(f"the service '{name}' runs ser2netweb {installed} ({dest})")
    if classify(installed, version) is None:
        raise InstallError(f"ser2netweb {version} is not a release newer than the installed "
                           f"{installed}")
    if manifest.min_from and newer(manifest.min_from, installed):
        raise InstallError(f"ser2netweb {installed} is older than {manifest.min_from}, the "
                           f"oldest version that updates to {version} by itself")
    _program_folder_writable()


def _install(data_dir: str, name: str, request: dict[str, Any], log: Log) -> int:
    version = request["version"]

    def finish(state: str, detail: str) -> int:
        detail = _one_line(detail)
        _write_outcome(data_dir, request, state, detail, log)
        log(f"{state}: {detail}")
        return 0 if state == INSTALLED else 1

    def not_running(detail: str) -> int:
        # the one end an admin must act on: also where they look first
        winservice.report_event(name, f"The update of the ser2netweb service '{name}' to "
                                      f"{version} failed, and the service does not run: "
                                      f"{detail}\n\nDetails: {log.path}")
        return finish(FAILED, detail)

    for stale in (RESULT_FILE, OUTCOME_FILE):   # (an earlier update's)
        remove(file_path(data_dir, stale))
    try:
        _checks(data_dir, name, request, log)
    except InstallError as e:
        return finish(FAILED, f"not installed, nothing was changed: {e}")

    def placed(path: str) -> None:
        asset = request["asset"]
        if file_digest(path) != (asset["sha256"], asset["size"]):
            raise InstallError(f"{path} is not the file of the release after it was copied")

    try:
        winservice.upgrade_exe(name, data_dir, verify=placed, log=log)
    except winservice.UpgradeError as e:
        if e.running:
            return finish(ROLLED_BACK, f"ser2netweb {version} was not installed: {e}")
        return not_running(f"ser2netweb {version} was not installed: {e}")
    except winservice.ServiceError as e:
        return finish(FAILED, f"not installed, nothing was changed: {e}")
    log(f"ser2netweb {version} is in place and the service runs; waiting up to "
        f"{HEALTH_TIMEOUT_S:g} s for its check of itself ({RESULT_FILE})")
    try:
        problem = wait_healthy(data_dir, request, name)
    except Exception as e:  # a fault of the installer: not a reason to keep the new version
        problem = f"the new version could not be checked ({type(e).__name__}: {e})"
    if not problem:
        kept = None
        try:
            kept = winservice.keep_previous(name)
        except winservice.ServiceError as e:
            log(f"note: {e}")
        return finish(INSTALLED, f"ser2netweb {version} runs"
                      + (f"; the previous exe is kept as {kept}" if kept else ""))
    log(f"{problem}: putting the previous version back")
    try:
        restored, running, note = winservice.restore_previous(name)
    except winservice.ServiceError as e:
        restored, running, note = False, False, str(e)
    if restored and running:
        return finish(ROLLED_BACK, f"{problem}; {note}")
    if running:
        return finish(FAILED, f"{problem}; {note}")
    return not_running(f"{problem}; {note}")


def apply_update(data_dir: str, service_name: str = "") -> int:
    """--apply-update on this platform (see install.apply_update): the installer process a
    service's ServiceInstaller.begin() started. 0: installed; 1: nothing changed, rolled
    back or failed (outcome.json and update.log say which)."""
    if not _windows() or not _frozen():
        print("ser2netweb: --apply-update is the installer of a Windows service that runs "
              "the standalone exe", file=sys.stderr)
        return 1
    data_dir = os.path.abspath(data_dir)
    winservice.redirect_missing_stdio()
    log = Log(data_dir)
    try:
        try:
            lock = take_lock(data_dir)
        except OSError as e:
            log(f"no update to install here ({e.filename}: {e.strerror or e})")
            return 1
        if lock is None:
            log("another update is being installed here: this installer does nothing")
            return 1
        try:
            request = valid_request(read_json(file_path(data_dir, REQUEST_FILE)))
            if request is None:
                log(f"no request to install ({REQUEST_FILE} is missing, or is not one)")
                return 1
            remove(file_path(data_dir, REQUEST_FILE))
            name = service_name or str(request.get("service") or "")
            log.prefix = f"[{request['id']}] "
            job = in_job()
            log(f"update to ser2netweb {request['version']} for the service '{name}', asked "
                f"for by {str(request.get('requested_by'))[:80]!r} from "
                f"{str(request.get('from'))[:40]!r}; installer {_executable()} (process "
                f"{os.getpid()}, in a job object: "
                f"{'not known' if job is None else 'yes' if job else 'no'})")
            try:
                return _install(data_dir, name, request, log)
            except Exception as e:  # a fault of the installer itself: said where it is read
                detail = f"the installer stopped on an error: {type(e).__name__}: {e}"
                _write_outcome(data_dir, request, FAILED, _one_line(detail), log)
                log(f"{FAILED}: {detail}")
                return 1
        finally:
            release_lock(lock)
    finally:
        log.close()
