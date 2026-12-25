"""A pip / pipx environment: installing a staged release
(ser2netweb/updates/install/__init__.py has the files the processes hand to each other).

The staged, verified wheel is installed with the Python that runs ser2netweb:

    python -m pip install --upgrade --no-input --disable-pip-version-check <wheel>

pip takes the dependencies the new version needs from where it is configured to look
(PyPI by default; pip.conf or PIP_INDEX_URL name a mirror). Only an environment that
ser2netweb's account can write is updated this way: a virtual environment (pipx's too) or a
user's own packages; not a Python the system's package manager owns (EXTERNALLY-MANAGED,
or a site-packages folder that is root's), and not a folder pip was given with --target.
There the command the update check shows stays.

pip replaces the package's files; the running ser2netweb goes on with the code it has
loaded until it is restarted (restarts = False) - all of its own modules: those it had not
used yet are loaded before pip runs (_load_all) -, and the new version checks itself at its
first start.

The way back. Before pip runs, the version that runs is kept as a wheel in
<data>/updates/previous/ (keep(): made from its own files, as pip's RECORD lists them, each
checked against the SHA-256 there; previous.json names it): a copy of what ran, made
before the swap, so nothing is fetched or trusted that was not installed already. When the
new version does not run as the one before did (its check of itself), or is started the
STARTS_MAX-th time after earlier starts that never finished that check (they stopped or
crashed first), it installs that copy again
(roll_back(): `python -m pip install --force-reinstall --no-deps --no-index <copy>`), and
the version before runs from the next restart; what pip changed of the dependencies for
the new version stays. A copy that can't be made (a file changed since pip installed it,
no RECORD) leaves the update without that way back, and the log says so. The copy stays
until the next update: back by hand with the command back_command() gives.

previous/ and what is in it are reached through the folder's descriptor (never through a
link) and used only when they are this account's own and writable by nobody else
(_Previous); only ser2netweb's wheels and this code's own temporary files are removed
there. root's `ser2netweb --update` writes them as the data folder's owner (as_owner).
What pip installs, a release or the kept copy, is a private copy (tempfile) of the file,
checked against its size and SHA-256 first: nothing can change it after that check.

Standard library only.
"""
from __future__ import annotations

import base64
import contextlib
import csv
import dataclasses
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import pkgutil
import re
import secrets
import shutil
import site
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import zipfile
from typing import Any, Callable, ContextManager, Optional

from ... import layout
from ..howto import _word
from ..manifest import NAME
from ..version import pep440
from . import (FORMAT, JSON_MAX_BYTES, PIP, InstallError, Installer, neutral_dir, remove,
               staged_dir, updates_dir)

PIP_TIMEOUT_S = 900.0   # pip may have dependencies to download
ROLLBACK_TIMEOUT_S = 120.0   # the kept copy, from this machine, no dependency: well within
TAIL_CHARS = 1500       # of pip's output, in the reason of a failed installation
PREVIOUS_DIR = "previous"        # <data>/updates/previous/: the version before, as a wheel
KEPT_FILE = "previous.json"      # ... and what it is
STARTS_MAX = 3   # this start of a new version, after unfinished ones before it: back
# What `python -c` runs first: the working directory is no place to load modules from.
_NO_CWD = "import sys\nsys.path[:] = [p for p in sys.path if p]\n"
_PROBE = _NO_CWD + "import importlib.metadata as m; print(m.version('ser2netweb'))"
# `python -m pip`, which a service's stop does not end halfway: systemd sends SIGTERM to
# every process of the unit, and pip has no way back from that (the package would be left
# incomplete). ser2netweb waits for it to end.
_PIP = _NO_CWD + ("import runpy, signal\n"
                  "for name in ('SIGTERM', 'SIGHUP'):\n"
                  "    if hasattr(signal, name):\n"
                  "        signal.signal(getattr(signal, name), signal.SIG_IGN)\n"
                  "runpy.run_module('pip', run_name='__main__', alter_sys=True)\n")
# what pip writes into an installation's .dist-info for itself, not a wheel's
_INSTALLERS_OWN = ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json")
_TAG = re.compile(r"[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+")


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    """(exit code, what it wrote) of a command; 124 when it did not finish in time (it is
    killed then), 127 when it could not be started. pip is never stopped halfway by an
    interrupt: it runs in a session (Windows: a process group) of its own, which a Ctrl-C
    at the terminal does not reach, and a KeyboardInterrupt of this process waits for it
    to end before it goes on. Its working directory is a neutral one: a file of the folder
    ser2netweb was started in is never taken for a module."""
    extra: dict[str, Any] = {"cwd": neutral_dir()}
    if sys.platform == "win32":   # (a service has no console: none is opened for pip)
        extra["creationflags"] = subprocess.CREATE_NO_WINDOW | \
            subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        extra["start_new_session"] = True
    with tempfile.TemporaryFile() as out:   # (what it writes, whatever happens meanwhile)
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.STDOUT, **extra)
        except OSError as e:
            return 127, e.strerror or str(e)
        end = time.monotonic() + timeout
        interrupted: Optional[BaseException] = None
        code: Optional[int] = None
        while code is None:
            try:
                code = p.wait(timeout=max(0.0, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                out.seek(0)
                said = out.read().decode("utf-8", "replace")
                return 124, f"{said}\n(not finished after {timeout:.0f} s)"
            except KeyboardInterrupt as e:   # (pip goes on to its end, then this does)
                interrupted = e
        out.seek(0)
        said = out.read().decode("utf-8", "replace")
    if interrupted is not None:
        raise interrupted
    return code, said


def _load_all() -> None:
    """Load ser2netweb's own modules that this process has not used yet, while their files
    are still this version's (best effort: some need packages or a system that are not
    there)."""
    for m in list(pkgutil.walk_packages([layout.PACKAGE_DIR], "ser2netweb.",
                                        onerror=lambda _name: None)):
        if m.name.rpartition(".")[2] != "__main__" and m.name not in sys.modules:
            with contextlib.suppress(Exception):
                importlib.import_module(m.name)


def _has_pip() -> bool:
    try:
        return importlib.util.find_spec("pip") is not None
    except (ImportError, ValueError):
        return False


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _externally_managed() -> bool:
    """Whether this Python is the system's own, which its package manager keeps (PEP 668):
    pip refuses to install into it. A virtual environment in it is its user's."""
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return False
    try:
        return os.path.isfile(os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED"))
    except (KeyError, TypeError):
        return False


def tail(output: str, limit: int = TAIL_CHARS) -> str:
    """The end of a command's output as one line (the reason of a failed installation)."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    text = " | ".join(lines)
    return text if len(text) <= limit else "… " + text[-limit:]


_O = os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0
_BIN = getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
# (O_NONBLOCK: a FIFO in a file's place must not hold the reader; a regular file reads as ever)
_READ = os.O_RDONLY | _O | _BIN | getattr(os, "O_NONBLOCK", 0)
_NEW = os.O_RDWR | os.O_CREAT | os.O_EXCL | _O | _BIN   # (the wheel is read back)
# where a folder can be held by its descriptor and what is in it reached through that
_AT = bool(hasattr(os, "O_DIRECTORY") and _O
           and {os.open, os.mkdir, os.unlink, os.rename} <= os.supports_dir_fd)
_KEPT_WHEEL = re.compile(r"ser2netweb-[A-Za-z0-9_.+-]+\.whl")
_OWN_TMP = re.compile(r"(?:ser2netweb-[A-Za-z0-9_.+-]+\.whl|previous\.json)\.[0-9a-f]{8}\.tmp")
_REPARSE_POINT = 0x400   # (FILE_ATTRIBUTE_REPARSE_POINT: a link or a junction on Windows)


def _opened(path: str, what: str) -> int:
    """The descriptor of the regular file `path`, never through a link (InstallError)."""
    try:
        fd = os.open(path, _READ)
    except OSError as e:
        raise InstallError(f"{what} can't be read ({e.strerror or e})") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise InstallError(f"{what} is not a regular file")
    return fd


def _private_copy(src: int, name: str, sha256: str, size: int, what: str,
                  was: str) -> tuple[str, str]:
    """Copy the file `src` (a descriptor, closed here) into a new folder of this account's
    own (tempfile), hashing it: (that folder, the copy's path) when it has that size and
    SHA-256, which pip then installs (nothing can change the copy after it was checked);
    else InstallError, and nothing is left."""
    folder = tempfile.mkdtemp(prefix="ser2netweb-wheel-")
    path = os.path.join(folder, name)
    try:
        with os.fdopen(src, "rb") as fh, os.fdopen(os.open(path, _NEW, 0o600), "wb") as out:
            h, got = hashlib.sha256(), 0
            while got <= size and (chunk := fh.read(1 << 20)):
                h.update(chunk)
                got += len(chunk)   # (past `size`: not that file, read no further)
                out.write(chunk)
    except OSError as e:
        shutil.rmtree(folder, ignore_errors=True)
        raise InstallError(f"{what} can't be copied ({e.strerror or e})") from None
    if (h.hexdigest(), got) != (sha256, size):
        shutil.rmtree(folder, ignore_errors=True)
        raise InstallError(f"{what} is not {was} (its size or SHA-256 differs)")
    return folder, path


# ---- the version before, kept as a wheel (module docstring) ----
def previous_dir(data_dir: str) -> str:
    return os.path.join(updates_dir(data_dir), PREVIOUS_DIR)


def _mine(st: os.stat_result, what: str, others_may_write: bool = False) -> None:
    """InstallError unless `st` is this account's and (unless `others_may_write`: a file
    that is checked by its SHA-256 anyway) no one else can write it (POSIX; elsewhere the
    folder's own permissions decide)."""
    if sys.platform == "win32":
        return
    if st.st_uid != os.geteuid() or (st.st_mode & 0o022 and not others_may_write):
        raise InstallError(f"{what} is not this account's own, or others can write it: it "
                           "is not used")


class _Previous:
    """<data>/updates/previous/, the folder of the kept copy: never reached through a link
    and this account's own (InstallError otherwise). Where the system has them, it is held
    by its descriptor and everything in it reached through that, so that nothing renamed
    or linked meanwhile leads elsewhere."""

    def __init__(self, data_dir: str, create: bool = False) -> None:
        self.path = previous_dir(data_dir)
        self.fd = -1
        try:
            if _AT:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _O \
                    | getattr(os, "O_CLOEXEC", 0)
                up = os.open(updates_dir(data_dir), flags)
                try:
                    if create:
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(PREVIOUS_DIR, 0o700, dir_fd=up)
                    self.fd = os.open(PREVIOUS_DIR, flags, dir_fd=up)
                finally:
                    os.close(up)
                st = os.fstat(self.fd)
            else:
                if create:
                    os.makedirs(self.path, mode=0o700, exist_ok=True)
                st = os.lstat(self.path)
                if not stat.S_ISDIR(st.st_mode) or \
                        getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
                    raise OSError(0, "a link, or not a folder")
            _mine(st, self.path)
        except OSError as e:
            self.close()
            raise InstallError(f"{self.path} can't be used ({e.strerror or e}; never through "
                               "a link)") from None
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> _Previous:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def _at(self, name: str) -> tuple[str, Optional[int]]:
        return (name, self.fd) if self.fd >= 0 else (os.path.join(self.path, name), None)

    def open_read(self, name: str, what: str, others_may_write: bool = False) -> int:
        """A regular file of the folder, this account's own (InstallError); writable by
        nobody else, but where `others_may_write` (_mine)."""
        path, at = self._at(name)
        try:
            fd = os.open(path, _READ, dir_fd=at)
        except OSError as e:
            raise InstallError(f"{what} can't be read ({e.strerror or e})") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise InstallError(f"{what} is not a regular file")
            _mine(st, what, others_may_write)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read_json(self, name: str) -> Optional[dict[str, Any]]:
        """One of the folder's JSON files (install.read_json's rules), None when it can't
        be used."""
        try:
            fd = self.open_read(name, name)
        except InstallError:
            return None
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(JSON_MAX_BYTES + 1)
        try:
            data = json.loads(raw.decode("utf-8")) if len(raw) <= JSON_MAX_BYTES else None
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) and data.get("format") == FORMAT else None

    def open_new(self, name: str) -> int:
        """A new file of the folder (0600; never an existing one). Raises OSError."""
        path, at = self._at(name)
        return os.open(path, _NEW, 0o600, dir_fd=at)

    def replace(self, src: str, dst: str) -> None:
        (a, at), (b, _at) = self._at(src), self._at(dst)
        os.replace(a, b, src_dir_fd=at, dst_dir_fd=at)

    def remove(self, name: str) -> None:
        path, at = self._at(name)
        with contextlib.suppress(OSError):
            os.unlink(path, dir_fd=at)

    def names(self) -> list[str]:
        return os.listdir(self.fd if self.fd >= 0 else self.path)

    def write_json(self, name: str, data: dict[str, Any]) -> None:
        """Write one of the folder's JSON files whole (a new file renamed over it). Raises
        OSError."""
        tmp = f"{name}.{secrets.token_hex(4)}.tmp"
        try:
            with os.fdopen(self.open_new(tmp), "wb") as fh:
                fh.write((json.dumps({**data, "format": FORMAT}, sort_keys=True) + "\n")
                         .encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            self.replace(tmp, name)
        except BaseException:
            self.remove(tmp)
            raise


def _record_hash(data: bytes) -> str:
    """A file's hash as a wheel's RECORD writes it."""
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()) \
        .rstrip(b"=").decode("ascii")


def _read_regular(path: str) -> bytes:
    """A file's bytes, never through a link. Raises OSError."""
    fd = os.open(path, _READ)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(0, "not a regular file")
        return fh.read()


def _installed(site_dir: str) -> Any:
    """ser2netweb's distribution in the folder `site_dir` (importlib.metadata), else
    None."""
    for dist in importlib.metadata.distributions(path=[site_dir]):
        name = str(dist.metadata["Name"] or "")
        if re.sub(r"[-_.]+", "-", name).lower() == "ser2netweb":
            return dist
    return None


def _outside(rel: str) -> bool:
    """Whether a RECORD entry lies outside the site folder (the console script, data
    files): above it, or an absolute path (a drive's too)."""
    parts = rel.split("/")
    return rel.startswith(("/", "\\")) or bool(re.match(r"[A-Za-z]:", rel)) or ".." in parts


def _wheel_of(site_dir: str, version: str) -> tuple[Any, str, str]:
    """(the distribution, its .dist-info folder, the wheel's name) of the ser2netweb
    `version` in `site_dir`. Raises InstallError."""
    dist = _installed(site_dir)
    if dist is None:
        raise InstallError(f"{site_dir} has no ser2netweb as pip installs it (.dist-info)")
    if dist.version != pep440(version):
        raise InstallError(f"{site_dir} has ser2netweb {dist.version}, not {version}")
    files = dist.files
    info = next((str(f.parent) for f in files or [] if f.name == "METADATA"
                 and str(f.parent).endswith(".dist-info") and "/" not in str(f.parent)), "")
    if not files or not info:
        raise InstallError("pip's RECORD of ser2netweb can't be read")
    tags = [line.split(":", 1)[1].strip() for line in (dist.read_text("WHEEL") or "")
            .splitlines() if line.lower().startswith("tag:")]
    if not tags or not _TAG.fullmatch(tags[0]):
        raise InstallError(f"{info}/WHEEL names no tag")
    name = f"{info[:-len('.dist-info')]}-{tags[0]}.whl"
    if not _KEPT_WHEEL.fullmatch(name) or not NAME.fullmatch(name):
        raise InstallError(f"{name!r} is not a wheel's name")
    return dist, info, name


def _listed(dist: Any) -> list[Any]:
    """Every file pip's RECORD of `dist` lists, read as importlib.metadata reads it - also
    those that are gone: since Python 3.12 dist.files leaves them out, and a file removed
    after pip installed it must refuse the copy (it is not the version that runs), not be
    left out of it. Raises InstallError."""
    text = dist.read_text("RECORD")
    if text is None:
        raise InstallError("pip's RECORD of ser2netweb can't be read")
    out = []
    for row in csv.reader(text.splitlines()):
        if not row:
            continue
        f = importlib.metadata.PackagePath(row[0])
        f.hash = importlib.metadata.FileHash(row[1]) if len(row) > 1 and row[1] else None
        out.append(f)
    return out


def _zip_into(fh: Any, site_dir: str, dist: Any, info: str) -> None:
    """Write the wheel of `dist` into the file `fh`, from its files as pip's RECORD lists
    them (each one checked against the SHA-256 there; compiled files, what lies outside
    the folder, such as the console script, and pip's own notes left out: pip makes them
    again). Raises InstallError, OSError."""
    record: list[str] = []
    with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in _listed(dist):
            rel = str(f).replace("\\", "/")
            parts = rel.split("/")
            if _outside(rel) or "__pycache__" in parts or rel.endswith(".pyc") \
                    or (parts[0] == info and len(parts) == 2 and parts[1] in _INSTALLERS_OWN):
                continue
            if f.hash is None or f.hash.mode != "sha256":
                raise InstallError(f"pip's RECORD has no SHA-256 for {rel}")
            try:
                data = _read_regular(os.path.join(site_dir, *parts))
            except OSError as e:
                raise InstallError(f"{rel} can't be read ({e.strerror or e})") from None
            digest = _record_hash(data)
            if digest != f"sha256={f.hash.value}":
                raise InstallError(f"{rel} was changed after pip installed it")
            zf.writestr(zipfile.ZipInfo(rel, (1980, 1, 1, 0, 0, 0)), data,
                        zipfile.ZIP_DEFLATED)
            record.append(f"{rel},{digest},{len(data)}")
        record.append(f"{info}/RECORD,,")
        zf.writestr(zipfile.ZipInfo(f"{info}/RECORD", (1980, 1, 1, 0, 0, 0)),
                    "\n".join(record) + "\n", zipfile.ZIP_DEFLATED)


def _written(fd: int, site_dir: str, dist: Any, info: str) -> tuple[str, int]:
    """Write the wheel into the new file `fd` (closed here): (its SHA-256, size). Raises
    InstallError."""
    try:
        with os.fdopen(fd, "w+b") as fh:
            _zip_into(fh, site_dir, dist, info)
            fh.flush()
            os.fsync(fh.fileno())
            fh.seek(0)
            h, size = hashlib.sha256(), 0
            while chunk := fh.read(1 << 20):
                h.update(chunk)
                size += len(chunk)
    except (OSError, zipfile.BadZipFile, ValueError) as e:
        why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
        raise InstallError(f"the wheel could not be written ({why})") from None
    return h.hexdigest(), size


def wheel_of_installed(site_dir: str, version: str, out_dir: str) -> tuple[str, str, int]:
    """Make a wheel of the ser2netweb `version` that `site_dir` has (_zip_into), in the
    folder `out_dir`. Returns (its path, SHA-256, size). Raises InstallError."""
    dist, info, name = _wheel_of(site_dir, version)
    path = os.path.join(out_dir, name)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    try:
        sha256, size = _written(os.open(tmp, _NEW, 0o600), site_dir, dist, info)
        os.replace(tmp, path)
    except OSError as e:
        remove(tmp)
        raise InstallError(f"the wheel could not be written ({e.strerror or e})") from None
    except BaseException:
        remove(tmp)
        raise
    return path, sha256, size


def _valid_kept(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if data is None or not all(isinstance(data.get(k), str) for k in
                               ("version", "name", "sha256", "request")) \
            or not _KEPT_WHEEL.fullmatch(data["name"]) or not NAME.fullmatch(data["name"]) \
            or not isinstance(data.get("size"), int) or isinstance(data.get("size"), bool):
        return None
    return data


def read_kept(data_dir: str) -> Optional[dict[str, Any]]:
    """previous.json: {"version", "name", "sha256", "size", "request", "kept_at"} of the
    version kept before the last update, else None (none, or a folder or file that is
    not this account's own)."""
    try:
        with _Previous(data_dir) as prev:
            return _valid_kept(prev.read_json(KEPT_FILE))
    except InstallError:
        return None


def back_command(data_dir: str, version: str, python: str = "") -> str:
    """The command that installs `version` again, by hand: from the copy kept of it, else
    from the index pip is configured with."""
    kept = read_kept(data_dir)
    python = python or sys.executable
    command = f"{_word(python)} -m pip install"
    if kept is None or kept["version"] != version:
        return f"{command} ser2netweb=={pep440(version)}"
    path = os.path.join(previous_dir(data_dir), kept["name"])
    return f"{command} --force-reinstall --no-deps {_word(path)}"


@dataclasses.dataclass
class PipInstaller(Installer):
    """`executable`: the Python that runs ser2netweb (sys.executable); `package_dir`: the
    package's folder (layout.PACKAGE_DIR); `run(cmd, timeout) -> (exit code, output)`: how
    a command is run (tests)."""
    kind: str = PIP
    restarts: bool = False
    executable: str = ""
    package_dir: str = ""
    run: Optional[Callable[[list[str], float], tuple[int, str]]] = None
    # what begin() has to say besides (English lines, for the log)
    notes: list[str] = dataclasses.field(default_factory=list)
    # inside it, the data folder is written as its owner's (root's --update: cli.py)
    as_owner: Optional[Callable[[], ContextManager[None]]] = None

    def _python(self) -> str:
        return self.executable or sys.executable

    def _package(self) -> str:
        return os.path.abspath(self.package_dir or layout.PACKAGE_DIR)

    def _user_site(self) -> bool:
        """Whether the package is one of the user's own (pip install --user)."""
        try:
            user = site.getusersitepackages()
        except Exception:  # (a Python without a user site)
            return False
        return bool(user) and _same(os.path.dirname(self._package()), user)

    def available(self) -> tuple[bool, str]:
        folder = os.path.dirname(self._package())
        if not _has_pip():
            return False, "pip is not available in the Python environment ser2netweb runs in"
        try:
            known = list(site.getsitepackages())
        except Exception:  # (an embedded Python without it)
            known = []
        if not self._user_site() and not any(_same(folder, k) for k in known):
            return False, ("ser2netweb was installed into a folder of its own (pip --target): "
                           "update it the way it was installed")
        if _externally_managed():
            return False, ("this Python is managed by the system's package manager "
                           "(EXTERNALLY-MANAGED): update the package the way it was installed")
        if not (os.access(folder, os.W_OK) and os.access(self._package(), os.W_OK)):
            return False, ("the Python environment ser2netweb is installed in can't be "
                           "written by the account it runs as")
        return True, ""

    def command(self, wheel: str) -> list[str]:
        """What installs the wheel `wheel` into this environment."""
        return [self._python(), "-c", _PIP, "install", "--upgrade", "--no-input",
                "--disable-pip-version-check", *(["--user"] if self._user_site() else []),
                wheel]

    def installed_version(self) -> Optional[str]:
        """The version of ser2netweb this environment has now, as a new Python finds it
        (None when that can't be told)."""
        code, said = (self.run or _run)([self._python(), "-c", _PROBE], 60.0)
        lines = [line.strip() for line in said.splitlines() if line.strip()]
        return lines[-1] if code == 0 and lines else None

    def keep(self, data_dir: str, request: dict[str, Any]) -> str:
        """Keep the version that runs (the request's "from") as a wheel in
        <data>/updates/previous/, with previous.json; the copy of the update before goes
        (only ser2netweb's wheels and this code's own temporary files are removed there).
        Returns the wheel's path. Raises InstallError."""
        version = str(request.get("from") or "")
        site_dir = os.path.dirname(self._package())
        dist, info, name = _wheel_of(site_dir, version)
        with _Previous(data_dir, create=True) as prev:
            prev.remove(KEPT_FILE)   # (no copy is named until this one is there)
            tmp = f"{name}.{secrets.token_hex(4)}.tmp"
            try:
                sha256, size = _written(prev.open_new(tmp), site_dir, dist, info)
                prev.replace(tmp, name)
                prev.write_json(KEPT_FILE, {
                    "version": version, "name": name, "sha256": sha256, "size": size,
                    "request": str(request.get("id") or ""), "kept_at": time.time()})
            except OSError as e:
                prev.remove(tmp)
                raise InstallError(f"the copy could not be written ({e.strerror or e})") \
                    from None
            except BaseException:
                prev.remove(tmp)
                raise
            for other in prev.names():   # (the copy of the update before)
                if other != name and (_KEPT_WHEEL.fullmatch(other) or _OWN_TMP.fullmatch(other)):
                    prev.remove(other)
            return os.path.join(prev.path, name)

    def _installs(self, wheel: str, name: str, version: str, *, again: bool) -> None:
        """pip installs the wheel file `wheel` (`name`) of `version`; `again`: the version
        before, from its copy (--force-reinstall --no-deps --no-index). Raises
        InstallError."""
        cmd = [self._python(), "-c", _PIP, "install", "--force-reinstall", "--no-deps",
               "--no-index", "--no-input", "--disable-pip-version-check",
               *(["--user"] if self._user_site() else []), wheel] if again \
            else self.command(wheel)
        code, said = (self.run or _run)(cmd, ROLLBACK_TIMEOUT_S if again else PIP_TIMEOUT_S)
        if code != 0:
            raise InstallError(f"pip could not install {name} (exit code {code}): "
                               f"{tail(said) or 'no output'}")
        now = self.installed_version()
        if now is not None and now != pep440(version):
            raise InstallError(f"pip installed {name}, but this environment "
                               f"{'has' if again else 'still has'} ser2netweb {now}: "
                               f"{tail(said) or 'no output'}")

    def roll_back(self, data_dir: str, pending: dict[str, Any]) -> str:
        """Install the version that ran before the update `pending` describes again, from
        the copy keep() made of it at the hand-over (no index; no dependency changed): a
        private copy of it, checked against previous.json, both this account's own.
        Returns the kept wheel's path. Raises InstallError."""
        before = str(pending.get("from") or "")
        with _Previous(data_dir) as prev:
            kept = _valid_kept(prev.read_json(KEPT_FILE))
            if kept is None or kept["version"] != before \
                    or kept["request"] != pending.get("id"):
                raise InstallError(f"no copy of {before or 'the version before'} was kept "
                                   "when the update was handed over")
            what = f"the kept copy of {before}"
            # (the wheel's own mode is not asked: its size and SHA-256 are previous.json's,
            # which nobody else can write; a copy an earlier build wrote may be 0664)
            folder, copy = _private_copy(prev.open_read(kept["name"], what, True),
                                         kept["name"], kept["sha256"], kept["size"], what,
                                         "the one kept")
            path = os.path.join(prev.path, kept["name"])
        try:
            self._installs(copy, kept["name"], before, again=True)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return path

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        ok, why = self.available()
        if not ok:
            raise InstallError(why)
        asset = request["asset"]
        name = asset["name"]
        if asset.get("key") != "wheel" or not NAME.fullmatch(name) or not name.endswith(".whl"):
            raise InstallError(f"{name!r} is not the wheel of a release")
        staged = os.path.join(staged_dir(data_dir, request["version"]), name)
        # (what pip installs is a private copy, checked: not the data folder's file)
        folder, wheel = _private_copy(_opened(staged, "the staged wheel"), name,
                                      asset["sha256"], asset["size"], "the staged wheel",
                                      "the file that was verified")
        try:
            self.notes = []
            try:
                with self.as_owner() if self.as_owner is not None else contextlib.nullcontext():
                    kept = self.keep(data_dir, request)
                self.notes.append(f"{request.get('from')} is kept as {kept}, for the way back")
            except Exception as e:  # (InstallError, or what nobody thought of: no way back)
                said = str(e) if isinstance(e, InstallError) else f"{type(e).__name__}: {e}"
                self.notes.append(f"WARNING: {request.get('from')} could not be kept for the "
                                  f"way back ({said}): should {request['version']} not run as "
                                  "it did, it is not rolled back")
            if self.as_owner is None and _same(self._package(), layout.PACKAGE_DIR):
                _load_all()   # (the server; `ser2netweb --update` ends after this)
            self._installs(wheel, name, request["version"], again=False)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
