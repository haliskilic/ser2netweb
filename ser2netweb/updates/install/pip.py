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
loaded until it is restarted (restarts = False), and the new version checks itself at its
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

Standard library only.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import importlib.metadata
import importlib.util
import os
import re
import secrets
import site
import stat
import subprocess
import sys
import sysconfig
import time
import zipfile
from typing import Any, Callable, Optional

from ... import layout
from ..manifest import NAME
from ..version import pep440
from . import (PIP, InstallError, Installer, read_json, remove, staged_dir, updates_dir,
               write_json)

PIP_TIMEOUT_S = 900.0   # pip may have dependencies to download
TAIL_CHARS = 1500       # of pip's output, in the reason of a failed installation
PREVIOUS_DIR = "previous"        # <data>/updates/previous/: the version before, as a wheel
KEPT_FILE = "previous.json"      # ... and what it is
STARTS_MAX = 3   # this start of a new version, after unfinished ones before it: back
_PROBE = "import importlib.metadata as m; print(m.version('ser2netweb'))"
# what pip writes into an installation's .dist-info for itself, not a wheel's
_INSTALLERS_OWN = ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json")
_TAG = re.compile(r"[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+")


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    """(exit code, what it wrote) of a command; 124 when it did not finish in time, 127
    when it could not be started."""
    extra: dict[str, Any] = {}
    if sys.platform == "win32":   # (a service has no console: none is opened for pip)
        extra["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, check=False, **extra)
    except subprocess.TimeoutExpired as e:
        said = e.output.decode("utf-8", "replace") if isinstance(e.output, bytes) else ""
        return 124, f"{said}\n(not finished after {timeout:.0f} s)"
    except OSError as e:
        return 127, e.strerror or str(e)
    return done.returncode, done.stdout.decode("utf-8", "replace")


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


def _checked(path: str, sha256: str, size: int, what: str = "the staged wheel",
             was: str = "the file that was verified") -> None:
    """InstallError unless `path` is a regular file (no link) of that size and SHA-256."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise InstallError(f"{what} can't be read ({e.strerror or e})") from None
    h, got = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise InstallError(f"{what} is not a regular file")
        while chunk := fh.read(1 << 20):
            h.update(chunk)
            got += len(chunk)
    if (h.hexdigest(), got) != (sha256, size):
        raise InstallError(f"{what} is not {was} (its size or SHA-256 differs)")


# ---- the version before, kept as a wheel (module docstring) ----
def previous_dir(data_dir: str) -> str:
    return os.path.join(updates_dir(data_dir), PREVIOUS_DIR)


def _record_hash(data: bytes) -> str:
    """A file's hash as a wheel's RECORD writes it."""
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()) \
        .rstrip(b"=").decode("ascii")


def _read_regular(path: str) -> bytes:
    """A file's bytes, never through a link. Raises OSError."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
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


def wheel_of_installed(site_dir: str, version: str, out_dir: str) -> tuple[str, str, int]:
    """Make a wheel of the ser2netweb `version` that `site_dir` has, from its files as
    pip's RECORD lists them (each one checked against the SHA-256 there; compiled files,
    what lies outside the folder, such as the console script, and pip's own notes left
    out: pip makes them again), in `out_dir`. Returns (its path, SHA-256, size). Raises
    InstallError."""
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
    if not NAME.fullmatch(name):
        raise InstallError(f"{name!r} is not a wheel's name")
    path = os.path.join(out_dir, name)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    record: list[str] = []
    try:
        with zipfile.ZipFile(tmp, "x", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                rel = str(f).replace("\\", "/")
                parts = rel.split("/")
                if rel.startswith("/") or ".." in parts or "__pycache__" in parts \
                        or rel.endswith(".pyc") or (parts[0] == info and len(parts) == 2
                                                    and parts[1] in _INSTALLERS_OWN):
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
        raw = _read_regular(tmp)
        os.replace(tmp, path)
    except (OSError, zipfile.BadZipFile, ValueError) as e:
        remove(tmp)
        why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
        raise InstallError(f"the wheel could not be written ({why})") from None
    except BaseException:
        remove(tmp)
        raise
    return path, hashlib.sha256(raw).hexdigest(), len(raw)


def read_kept(data_dir: str) -> Optional[dict[str, Any]]:
    """previous.json: {"version", "name", "sha256", "size", "request", "kept_at"} of the
    version kept before the last update, else None."""
    data = read_json(os.path.join(previous_dir(data_dir), KEPT_FILE))
    if data is None or not all(isinstance(data.get(k), str) for k in
                               ("version", "name", "sha256", "request")) \
            or not NAME.fullmatch(data["name"]) or not isinstance(data.get("size"), int):
        return None
    return data


def back_command(data_dir: str, version: str, python: str = "") -> str:
    """The command that installs `version` again, by hand: from the copy kept of it, else
    from the index pip is configured with."""
    kept = read_kept(data_dir)
    python = python or sys.executable
    if kept is None or kept["version"] != version:
        return f"{python} -m pip install ser2netweb=={pep440(version)}"
    path = os.path.join(previous_dir(data_dir), kept["name"])
    return f"{python} -m pip install --force-reinstall --no-deps \"{path}\""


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
        return [self._python(), "-m", "pip", "install", "--upgrade", "--no-input",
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
        <data>/updates/previous/, with previous.json; the copy of the update before goes.
        Returns the wheel's path. Raises InstallError."""
        folder = previous_dir(data_dir)
        version = str(request.get("from") or "")
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
        except OSError as e:
            raise InstallError(f"{folder} can't be made ({e.strerror or e})") from None
        path, sha256, size = wheel_of_installed(os.path.dirname(self._package()), version,
                                                folder)
        name = os.path.basename(path)
        try:
            write_json(os.path.join(folder, KEPT_FILE), {
                "version": version, "name": name, "sha256": sha256, "size": size,
                "request": str(request.get("id") or ""), "kept_at": time.time()})
        except OSError as e:
            raise InstallError(f"{KEPT_FILE} could not be written ({e.strerror or e})") \
                from None
        for other in os.listdir(folder):   # (the copy of the update before)
            if other not in (name, KEPT_FILE):
                remove(os.path.join(folder, other))
        return path

    def roll_back(self, data_dir: str, pending: dict[str, Any]) -> str:
        """Install the version that ran before the update `pending` describes again, from
        the copy keep() made of it at the hand-over (no index; no dependency changed).
        Returns the wheel's path. Raises InstallError."""
        before = str(pending.get("from") or "")
        kept = read_kept(data_dir)
        if kept is None or kept["version"] != before or kept["request"] != pending.get("id"):
            raise InstallError(f"no copy of {before or 'the version before'} was kept when "
                               "the update was handed over")
        path = os.path.join(previous_dir(data_dir), kept["name"])
        _checked(path, kept["sha256"], kept["size"], f"the kept copy of {before}",
                 "the one kept")
        cmd = [self._python(), "-m", "pip", "install", "--force-reinstall", "--no-deps",
               "--no-index", "--no-input", "--disable-pip-version-check",
               *(["--user"] if self._user_site() else []), path]
        code, said = (self.run or _run)(cmd, PIP_TIMEOUT_S)
        if code != 0:
            raise InstallError(f"pip could not install {kept['name']} (exit code {code}): "
                               f"{tail(said) or 'no output'}")
        now = self.installed_version()
        if now is not None and now != pep440(before):
            raise InstallError(f"pip installed {kept['name']}, but this environment has "
                               f"ser2netweb {now}: {tail(said) or 'no output'}")
        return path

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        ok, why = self.available()
        if not ok:
            raise InstallError(why)
        asset = request["asset"]
        name = asset["name"]
        if asset.get("key") != "wheel" or not NAME.fullmatch(name) or not name.endswith(".whl"):
            raise InstallError(f"{name!r} is not the wheel of a release")
        wheel = os.path.join(staged_dir(data_dir, request["version"]), name)
        _checked(wheel, asset["sha256"], asset["size"])
        self.notes = []
        try:
            kept = self.keep(data_dir, request)
            self.notes.append(f"{request.get('from')} is kept as {kept}, for the way back")
        except InstallError as e:
            remove(os.path.join(previous_dir(data_dir), KEPT_FILE))
            self.notes.append(f"WARNING: {request.get('from')} could not be kept for the way "
                              f"back ({e}): should {request['version']} not run as it did, "
                              "it is not rolled back")
        code, said = (self.run or _run)(self.command(wheel), PIP_TIMEOUT_S)
        if code != 0:
            raise InstallError(f"pip could not install {name} (exit code {code}): "
                               f"{tail(said) or 'no output'}")
        want = pep440(request["version"])
        now = self.installed_version()
        if now is not None and now != want:
            raise InstallError(f"pip installed {name}, but this environment still has "
                               f"ser2netweb {now}: {tail(said) or 'no output'}")
