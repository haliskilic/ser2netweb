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
first start. Nothing is rolled back: the version before is installed again with
`python -m pip install ser2netweb==<version>`.

Standard library only.
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import os
import site
import stat
import subprocess
import sys
import sysconfig
from typing import Any, Callable, Optional

from ... import layout
from ..manifest import NAME
from ..version import pep440
from . import PIP, InstallError, Installer, staged_dir

PIP_TIMEOUT_S = 900.0   # pip may have dependencies to download
TAIL_CHARS = 1500       # of pip's output, in the reason of a failed installation
_PROBE = "import importlib.metadata as m; print(m.version('ser2netweb'))"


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


def _checked(path: str, sha256: str, size: int) -> None:
    """InstallError unless `path` is a regular file (no link) of that size and SHA-256."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise InstallError(f"the staged wheel can't be read ({e.strerror or e})") from None
    h, got = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise InstallError("the staged wheel is not a regular file")
        while chunk := fh.read(1 << 20):
            h.update(chunk)
            got += len(chunk)
    if (h.hexdigest(), got) != (sha256, size):
        raise InstallError("the staged wheel is not the file that was verified (its size or "
                           "SHA-256 differs)")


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
        code, said = (self.run or _run)(self.command(wheel), PIP_TIMEOUT_S)
        if code != 0:
            raise InstallError(f"pip could not install {name} (exit code {code}): "
                               f"{tail(said) or 'no output'}")
        want = pep440(request["version"])
        now = self.installed_version()
        if now is not None and now != want:
            raise InstallError(f"pip installed {name}, but this environment still has "
                               f"ser2netweb {now}: {tail(said) or 'no output'}")
