"""Installing a release the check found: what an installation can do by itself, and the
files the processes of one update hand to each other.

An update has up to three processes: the running ser2netweb that an admin (or, later, the
maintenance window) told to install a version; an installer outside it where the program
file is not the running process's to replace (a Windows service's exe, the Linux binary
that root owns); and the new version, which checks itself after its first start. They talk
through small JSON files in <data>/updates/:

  staged/<version>/   the verified release: update-manifest.json, SHA256SUMS, this
                      installation's file, staged.json (what was verified, and how)
  request.json        the running ser2netweb -> the installer: install this version
  pending.json        the old version -> the new one: what ran before the update
  result.json         the new version -> the installer: whether it runs as before
  outcome.json        the installer -> ser2netweb: installed, rolled back or failed

Every one is a JSON object with "format": 1, written whole (a temporary file renamed over
it) and read with a size limit, never through a link: on Linux the installer is root's and
the folder is the service account's, so nothing in it is trusted for more than what it
says (ser2netweb/updates/install/linux.py decides from sources root trusts).

  windows.py   the Windows service's exe (and one run by hand)
  linux.py     the Linux binary under systemd (and one run by hand)
  pip.py       a pip / pipx environment
  onefile.py   what the two run by hand share: where the running program reads its modules

installer_for() names the one this installation has. The running ser2netweb (or
`ser2netweb --update`) prepares an update while it holds update.lock (locked(): one process
at a time; the operating system drops it when the process ends), writes pending.json and
then request.json (hand_over()) and calls the installer's begin(). From then on
pending.json says that an update is under way, until the version that runs afterwards has
dealt with it (ser2netweb/updates/selfcheck.py) and removed the files (clean_up()).

Standard library only.
"""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Optional, TypeVar

FORMAT = 1
UPDATES_DIR = "updates"            # in the data folder
STAGED_DIR = "staged"              # updates/staged/<version>/
RELAY_DIR = "relay"                # updates/relay/<version>/: other nodes' files (the relay)
STAGED_FILE = "staged.json"
REQUEST_FILE = "request.json"
PENDING_FILE = "pending.json"
RESULT_FILE = "result.json"
OUTCOME_FILE = "outcome.json"
LOCK_FILE = "update.lock"          # one update at a time
ROLLOUT_FILE = "rollout.json"      # a fleet rollout this node coordinates (rollout.py)
JSON_MAX_BYTES = 64 * 1024
# Windows: a file another handle has open can be neither removed nor replaced, and one
# being replaced or removed can't be opened (a sharing violation); the processes and
# threads of an update hold these files only for a moment, so that is tried again this long
BUSY_RETRY_S = 2.0
HEALTH_TIMEOUT_S = 120.0           # the installer waits this long for result.json after a restart
SELF_CHECK_S = 90.0                # the new version's check of itself takes at most this
PENDING_STALE_S = 600.0            # a pending.json older than this, the old version still running: failed

# the kinds of installation that update themselves (Installer.kind)
WINDOWS_SERVICE = "windows-service"
WINDOWS_EXE = "windows-exe"
LINUX_SYSTEMD = "linux-systemd"
LINUX_EXE = "linux-exe"
PIP = "pip"
KINDS = (WINDOWS_SERVICE, WINDOWS_EXE, LINUX_SYSTEMD, LINUX_EXE, PIP)
# the kinds whose installer is a process of its own that restarts ser2netweb and reports
# in outcome.json; the others replace the program and leave the restart to the admin
RESTARTING = (WINDOWS_SERVICE, LINUX_SYSTEMD)

INSTALLED, ROLLED_BACK, FAILED = "installed", "rolled-back", "failed"
OUTCOMES = (INSTALLED, ROLLED_BACK, FAILED)

_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_ID = re.compile(r"[0-9a-f]{16}")


class InstallError(Exception):
    """Why an update could not be installed (English, one line; shown to admins)."""


def neutral_dir() -> Optional[str]:
    """A working directory for the programs an update starts, neither replaced nor another
    account's: System32 (None when it is not there), "/" elsewhere."""
    if sys.platform != "win32":
        return "/"
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    folder = os.path.join(root, "System32")
    return folder if os.path.isdir(folder) else None


def updates_dir(data_dir: str) -> str:
    return os.path.join(data_dir, UPDATES_DIR)


def staged_dir(data_dir: str, version: str) -> str:
    """<data>/updates/staged/<version> (InstallError for anything but a release X.Y.Z)."""
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise InstallError(f"{version!r} is not a release version X.Y.Z")
    return os.path.join(updates_dir(data_dir), STAGED_DIR, version)


def file_path(data_dir: str, name: str) -> str:
    """One of the files above in <data>/updates/."""
    if name not in (REQUEST_FILE, PENDING_FILE, RESULT_FILE, OUTCOME_FILE, LOCK_FILE):
        raise InstallError(f"{name!r} is not a file of an update")
    return os.path.join(updates_dir(data_dir), name)


def read_json(path: str) -> Optional[dict[str, Any]]:
    """One of the JSON files: its object, or None when it is missing, a link, not a regular
    file, larger than JSON_MAX_BYTES, not JSON or of another format. Never raises for what
    the file holds."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) \
        | getattr(os, "O_BINARY", 0)
    if os.path.isdir(path):
        return None
    try:
        # (Windows: while another handle replaces or removes the file, opening it is a
        # sharing violation for a moment, as write_json's rename meets one: tried again)
        fd = _while_busy(os.open, path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = b""
        while len(raw) <= JSON_MAX_BYTES:
            chunk = os.read(fd, JSON_MAX_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > JSON_MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def write_json(path: str, data: dict[str, Any], *, owner: Optional[tuple[int, int]] = None,
               mode: int = 0o600) -> None:
    """Write one of the JSON files whole: a new temporary file beside it (never an existing
    one, never through a link), renamed over it. `owner` (uid, gid): whose it becomes (the
    installer run by root writes into the service account's folder). Raises OSError."""
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((json.dumps({**data, "format": FORMAT}, sort_keys=True) + "\n")
                     .encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
            if owner is not None and hasattr(os, "fchown"):
                os.fchown(fh.fileno(), owner[0], owner[1])
        _while_busy(os.replace, tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _while_busy(op: Any, *args: Any) -> Any:
    """op(*args); on Windows, while another handle has the file open (PermissionError: a
    sharing violation), tried again for up to BUSY_RETRY_S."""
    end = time.monotonic() + BUSY_RETRY_S
    while True:
        try:
            return op(*args)
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= end:
                raise
            time.sleep(0.02)


def remove(path: str) -> None:
    """Remove one of the files (a link itself, not what it points at); missing is fine.
    (Never left behind only because something read it at that moment: a pending.json that
    stayed would be taken for the next update's.)"""
    try:
        _while_busy(os.remove, path)
    except OSError:
        pass


def new_request(version: str, asset: dict[str, Any], by: str, *, running: str,
                service: str = "") -> dict[str, Any]:
    """request.json: install `version` (its `asset`: key, name, sha256, size), asked for by
    `by` (an account, a token's label, "auto"), from the version `running`."""
    return {"format": FORMAT, "id": secrets.token_hex(8), "version": version,
            "asset": {k: asset[k] for k in ("key", "name", "sha256", "size")},
            "from": running, "requested_by": by, "requested_at": time.time(),
            "service": service}


def new_pending(request: dict[str, Any], installer: str,
                snapshot: dict[str, list[str]]) -> dict[str, Any]:
    """pending.json: what ran before the update (`snapshot`: the ids of the mappings that
    ran and of the CAN buses that were up), for the new version's check of itself."""
    return {"format": FORMAT, "id": request["id"], "from": request["from"],
            "to": request["version"], "installer": installer, "started_at": time.time(),
            "snapshot": {"mappings": list(snapshot.get("mappings") or []),
                         "can_buses": list(snapshot.get("can_buses") or [])}}


def new_result(request_id: str, version: str, problems: list[str]) -> dict[str, Any]:
    """result.json: the new version's check of itself (ok when it found no problem)."""
    return {"format": FORMAT, "id": request_id, "version": version, "ok": not problems,
            "problems": [str(p)[:500] for p in problems[:20]], "checked_at": time.time()}


def new_outcome(request: dict[str, Any], state: str, detail: str = "",
                retry: bool = False) -> dict[str, Any]:
    """outcome.json: how the installer's work on `request` ended (one of OUTCOMES).
    `retry` (FAILED only; left out when false): nothing changed, for a reason that passes
    (a source could not be asked), so the version is no failed one."""
    if state not in OUTCOMES:
        raise ValueError(state)
    return {"format": FORMAT, "id": request.get("id", ""), "from": request.get("from", ""),
            "to": request.get("version", ""), "state": state, "detail": str(detail)[:1000],
            "finished_at": time.time(), **({"retry": True} if retry else {})}


def valid_request(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """A request.json that says what one must (else None): an id, a release version, the
    asset's name, SHA-256 and size as text / a number. What it says is still only a wish:
    the installer decides from what it trusts."""
    if not isinstance(data, dict):
        return None
    asset = data.get("asset")
    if (not isinstance(data.get("id"), str) or not _ID.fullmatch(data["id"])
            or not isinstance(data.get("version"), str)
            or not _VERSION.fullmatch(data["version"]) or not isinstance(asset, dict)
            or not all(isinstance(asset.get(k), str) for k in ("key", "name", "sha256"))
            or not isinstance(asset.get("size"), int) or isinstance(asset.get("size"), bool)):
        return None
    return data


@dataclasses.dataclass
class Installer:
    """How one kind of installation installs a staged release. The default: it can't (a
    package manager's installation, a container, a source tree: the admin runs the command
    the update check shows)."""
    kind: str = ""
    restarts: bool = False   # it restarts ser2netweb itself (else: "restart to finish")

    def available(self) -> tuple[bool, str]:
        """(whether this installation can install an update by itself, why not)."""
        return False, "this kind of installation is updated with its own tool"

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        """Start installing the staged release `request` names (request.json and
        pending.json are written): hand over to the installer process, or replace the
        program in place. Returns once that is done or under way; raises InstallError."""
        raise InstallError(self.available()[1])


@dataclasses.dataclass
class Unavailable(Installer):
    """An installation of a kind that updates itself, but not with this build: `why` says
    it (English)."""
    why: str = "this build cannot install an update by itself"

    def available(self) -> tuple[bool, str]:
        return False, self.why


_T = TypeVar("_T")
_finishing: set[threading.Thread] = set()   # the threads in to_its_end()


def to_its_end(job: Callable[..., _T], *args: Any) -> _T:
    """job(*args), in a worker thread (asyncio.to_thread): an installation, or the way back,
    which a stop of ser2netweb waits for (runtime.leave_workers leaves the other threads'
    jobs behind): the program is being replaced, and what is left to do after pip (is the
    version in place, removing the private copy) belongs to it."""
    me = threading.current_thread()
    _finishing.add(me)
    try:
        return job(*args)
    finally:
        _finishing.discard(me)


def finishing() -> list[threading.Thread]:
    """The threads with a job that a stop waits for (to_its_end)."""
    return [t for t in list(_finishing) if t.is_alive()]


def installer_for(state: Any, *, kind: Optional[str] = None,
                  platform: Optional[str] = None) -> Installer:
    """How this installation installs a staged release: the standalone binary through
    windows.py or linux.py, a pip / pipx environment through pip.py; any other kind (a
    package manager's, a container, a source tree) not at all: Installer(), and the
    command the update check shows stays. `state`: the AppState, or anything with its
    service_name (the Windows service's name when ser2netweb runs as one). `kind` /
    `platform`: howto.install_kind() and sys.platform (tests)."""
    from ... import layout
    from .. import howto

    k = howto.install_kind() if kind is None else kind
    system = sys.platform if platform is None else platform
    made: Any = None
    try:
        if k == layout.STANDALONE and system == "win32":
            from . import windows

            make = getattr(windows, "installer", None)
            made = make(str(getattr(state, "service_name", "") or "")) if make else None
        elif k == layout.STANDALONE and system.startswith("linux"):
            from . import linux

            make = getattr(linux, "installer", None)
            made = make() if make else None
        elif k == layout.PIP:
            from .pip import PipInstaller

            made = PipInstaller()
        else:
            made = Installer()
    except ImportError:   # (a platform's installer imported on another platform)
        made = None
    return made if isinstance(made, Installer) else Unavailable()


# ---- one update at a time ----
# A Windows byte-range lock also keeps other processes from reading that range: the byte
# locked is far past anything written to the file (as ser2netweb/datalock.py's).
_LOCK_OFFSET = 1 << 30


def _os_lock(fd: int) -> bool:
    """Lock `fd` without waiting: False when another process (or another file object of
    this one) holds it. Any other OSError: this file system can't lock."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def locked(data_dir: str) -> Iterator[None]:
    """Hold the lock on <data>/updates/update.lock inside the block, while this process
    prepares an update (it downloads, verifies and writes the hand-over files): a second
    one that tries the same is refused with InstallError, and so is this one while an
    installer process holds it. The lock is the operating system's (flock; on Windows the
    byte at _LOCK_OFFSET), so it goes when the process ends, however it ends; the file
    stays. In a folder that can't be locked the block runs without it (pending.json still
    keeps two installations apart)."""
    folder = updates_dir(data_dir)
    fd = -1
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(folder, LOCK_FILE), os.O_RDWR | os.O_CREAT
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        if not _os_lock(fd):
            os.close(fd)
            raise InstallError("another update is being prepared or installed")
    except OSError:
        if fd >= 0:
            os.close(fd)
        fd = -1
    try:
        yield
    finally:
        if fd >= 0:
            os.close(fd)   # (closing the file drops the lock)


# ---- the hand-over ----
def valid_pending(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """A pending.json that says what one must (else None): the request's id, the version
    that ran and the one to come, the installer's kind, when, and what ran."""
    if not isinstance(data, dict):
        return None
    snap = data.get("snapshot")
    started = data.get("started_at")
    if (not isinstance(data.get("id"), str) or not _ID.fullmatch(data["id"])
            or not all(isinstance(data.get(k), str) and len(data[k]) <= 64
                       for k in ("from", "to", "installer"))
            or not _VERSION.fullmatch(data["to"])
            or not isinstance(started, (int, float)) or isinstance(started, bool)
            or not isinstance(snap, dict)
            or not all(isinstance(snap.get(k), list)
                       and all(isinstance(x, str) for x in snap[k])
                       for k in ("mappings", "can_buses"))):
        return None
    return data


def read_pending(data_dir: str) -> Optional[dict[str, Any]]:
    """pending.json of this data folder: the update that is under way (or waits for a
    restart); None when there is none."""
    return valid_pending(read_json(file_path(data_dir, PENDING_FILE)))


def stale(pending: dict[str, Any], now: Optional[float] = None) -> bool:
    """Whether the installer of `pending` has had its time: PENDING_STALE_S since the
    hand-over (or a time that far in the future: a clock that was set back)."""
    age = (time.time() if now is None else now) - float(pending["started_at"])
    return abs(age) > PENDING_STALE_S


def read_outcome(data_dir: str, request_id: str) -> Optional[dict[str, Any]]:
    """outcome.json when it is about the request `request_id` and names one of OUTCOMES."""
    data = read_json(file_path(data_dir, OUTCOME_FILE))
    if data is None or data.get("id") != request_id or data.get("state") not in OUTCOMES:
        return None
    return data


def read_result(data_dir: str, request_id: str) -> Optional[dict[str, Any]]:
    """result.json when it is about the request `request_id`."""
    data = read_json(file_path(data_dir, RESULT_FILE))
    if data is None or data.get("id") != request_id or not isinstance(data.get("ok"), bool):
        return None
    return data


def hand_over(data_dir: str, staged: dict[str, Any], installer: str, by: str, *,
              running: str, service: str = "",
              snapshot: Optional[dict[str, list[str]]] = None) -> dict[str, Any]:
    """Write what Installer.begin() is called with, for the staged release `staged` (its
    staged.json): pending.json first, then request.json, since on Linux root's installer
    starts as soon as request.json is there. What the update before left (its request,
    result and outcome) goes first. Returns the request. Raises OSError."""
    request = new_request(staged["version"], staged["asset"], by, running=running,
                          service=service)
    os.makedirs(updates_dir(data_dir), mode=0o700, exist_ok=True)
    for name in (REQUEST_FILE, RESULT_FILE, OUTCOME_FILE):
        remove(file_path(data_dir, name))
    write_json(file_path(data_dir, PENDING_FILE),
               new_pending(request, installer, snapshot or {}))
    write_json(file_path(data_dir, REQUEST_FILE), request)
    return request


def clean_up(data_dir: str) -> None:
    """Remove the files of an update that has ended (request, pending, result, outcome).
    The staged release is stage.py's to remove."""
    for name in (REQUEST_FILE, PENDING_FILE, RESULT_FILE, OUTCOME_FILE):
        remove(file_path(data_dir, name))


def apply_update(data_dir: str, service_name: str = "") -> int:
    """--apply-update: the installer process of an update, started by the running
    ser2netweb (Windows: the staged exe, by the service) or by root's unit when
    request.json appears (Linux: the installed binary). It reads request.json in
    <data>/updates/ and does the rest by its platform's rules. Exit code 0: installed;
    1: nothing changed, or rolled back (outcome.json says which)."""
    if sys.platform == "win32":
        from . import windows

        return int(windows.apply_update(data_dir, service_name))
    if sys.platform.startswith("linux"):
        from . import linux

        return int(linux.apply_update(data_dir))
    print(f"ser2netweb: --apply-update is not available on {sys.platform}", file=sys.stderr)
    return 1
