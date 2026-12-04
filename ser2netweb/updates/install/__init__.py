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

Standard library only.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import stat
import sys
import time
from typing import Any, Optional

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
JSON_MAX_BYTES = 64 * 1024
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

INSTALLED, ROLLED_BACK, FAILED = "installed", "rolled-back", "failed"
OUTCOMES = (INSTALLED, ROLLED_BACK, FAILED)

_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_ID = re.compile(r"[0-9a-f]{16}")


class InstallError(Exception):
    """Why an update could not be installed (English, one line; shown to admins)."""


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
    try:
        fd = os.open(path, flags)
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
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def remove(path: str) -> None:
    """Remove one of the files (a link itself, not what it points at); missing is fine."""
    try:
        os.remove(path)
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


def new_outcome(request: dict[str, Any], state: str, detail: str = "") -> dict[str, Any]:
    """outcome.json: how the installer's work on `request` ended (one of OUTCOMES)."""
    if state not in OUTCOMES:
        raise ValueError(state)
    return {"format": FORMAT, "id": request.get("id", ""), "from": request.get("from", ""),
            "to": request.get("version", ""), "state": state, "detail": str(detail)[:1000],
            "finished_at": time.time()}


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
