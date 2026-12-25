"""How this installation is updated, for the dashboard's banner, Settings -> Updates and
--check-update: the kind of installation (layout.kind(), and Docker: a source tree in a
container), the manifest's file it would need, and what to run for a release X.Y.Z.

The texts are in the current language (a page's, else English). Standard library only.
"""
from __future__ import annotations

import dataclasses
import os
import platform as _platform
import posixpath
import shlex
import sys
from typing import Optional

from .. import SOURCE_URL, layout
from ..i18n import _

DOCKER = "docker"
# the user guide's pages (docs/user-guide/)
GUIDE = f"{SOURCE_URL}/blob/main/docs/user-guide"
_IMAGE = "ghcr.io/haliskilic/ser2netweb"
# where ser2netweb-install.sh puts the Linux binary (the package's is layout.PACKAGE_EXECUTABLE)
INSTALL_SCRIPT_EXECUTABLE = "/usr/local/bin/ser2netweb"


def in_container(root: str = "/") -> bool:
    """Whether this runs in a container (Docker's /.dockerenv, Podman's
    /run/.containerenv)."""
    return any(os.path.exists(os.path.join(root, p)) for p in (".dockerenv",
                                                                 "run/.containerenv"))


def install_kind(kind: Optional[str] = None, root: str = "/") -> str:
    """layout.kind(), or DOCKER for a source tree in a container (the image's /app)."""
    k = layout.kind() if kind is None else kind
    return DOCKER if k == layout.SOURCE and in_container(root) else k


def cpu(machine: Optional[str] = None) -> str:
    """"x64" or "arm64" (the release files' names), "" for another CPU."""
    m = (_platform.machine() if machine is None else machine).lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(m, "")


def package_format(root: str = "/") -> str:
    """How the .deb / .rpm / AUR binary package (layout.PACKAGE) was installed: "aur" (its
    licence folder), "deb" (dpkg knows it), else "rpm"."""
    if os.path.isdir(os.path.join(root, "usr/share/licenses/ser2netweb-bin")):
        return "aur"
    if os.path.exists(os.path.join(root, "var/lib/dpkg/info/ser2netweb.list")):
        return "deb"
    return "rpm"


def package_repo(fmt: str, root: str = "/") -> str:
    """The package repository on GitHub Pages this system has ("apt", "dnf", "zypper"),
    else "" (a package installed from its file)."""
    files = {"deb": (("apt", "etc/apt/sources.list.d/ser2netweb.sources"),
                     ("apt", "etc/apt/sources.list.d/ser2netweb.list")),
             "rpm": (("zypper", "etc/zypp/repos.d/ser2netweb.repo"),
                     ("dnf", "etc/yum.repos.d/ser2netweb.repo"))}.get(fmt, ())
    return next((tool for tool, f in files if os.path.exists(os.path.join(root, f))), "")


def asset_key(kind: str, *, platform: str = sys.platform, machine: Optional[str] = None,
              root: str = "/") -> Optional[str]:
    """The manifest's key of the file an installation of `kind` would update to (its
    attestation is looked up too; a folder must hold it): None for Docker, a CPU without
    a release binary or a kind no file fits."""
    arch = cpu(machine)
    if kind in (layout.WINGET, layout.SCOOP, layout.CHOCOLATEY) or (
            kind == layout.STANDALONE and platform == "win32"):
        return "windows-x64"
    if kind in (layout.STANDALONE, layout.SNAP):
        return f"linux-{arch}" if arch and platform.startswith("linux") else None
    if kind == layout.PACKAGE:
        fmt = package_format(root)
        if fmt == "rpm":
            return {"x64": "rpm-x86_64", "arm64": "rpm-aarch64"}.get(arch)
        return {"x64": "deb-amd64", "arm64": "deb-arm64"}.get(arch)
    if kind in layout.PIP_KINDS:
        return "wheel"
    if kind == layout.SOURCE:
        return "sdist"
    return None


@dataclasses.dataclass
class HowTo:
    """How to update: `steps` say what to do (sentences), `commands` are the lines to run
    (none when there is nothing to type), `guide` the part of the user guide
    (docs/user-guide/) about it."""
    kind: str
    label: str
    steps: list[str]
    commands: list[str]
    guide: str

    def view(self) -> dict:
        return dataclasses.asdict(self)

    def without_paths(self) -> dict:
        """view() without where this installation is: "…" for its folder or program,
        "python" for the environment's Python in a command. Other paths (a downloaded
        ./file, /data in a container) are every installation's."""
        out = self.view()
        places = [p for p in (sys.executable, os.path.dirname(layout.PACKAGE_DIR))
                  if p and len(p) > 1]
        for path in sorted(places, key=len, reverse=True):
            for word in (_word(path), path):
                out["steps"] = [s.replace(word, "…") for s in out["steps"]]
                out["commands"] = [c.replace(word, "python" if path == sys.executable else "…")
                                   for c in out["commands"]]
        return out


def _word(path: str, platform: str = sys.platform) -> str:
    """A path as one word of a command line: in quotes when a shell would split it (a
    folder with a space in its name)."""
    if platform == "win32":
        return f'"{path}"' if any(c.isspace() for c in path) else path
    return shlex.quote(path)


def _label(kind: str) -> str:
    return {layout.SOURCE: _("source checkout"), DOCKER: _("Docker container"),
            layout.STANDALONE: _("standalone executable"),
            layout.PACKAGE: _("Linux package (.deb / .rpm / AUR)"),
            layout.PIP: _("Python package (pip / pipx)"), layout.HOMEBREW: _("Homebrew formula"),
            layout.SNAP: _("snap"), layout.WINGET: _("winget package"),
            layout.SCOOP: _("Scoop package"), layout.CHOCOLATEY: _("Chocolatey package"),
            layout.DISTRO: _("distribution package")}.get(kind, kind)


def howto(version: str, kind: Optional[str] = None, *, platform: str = sys.platform,
          machine: Optional[str] = None, root: str = "/", executable: Optional[str] = None,
          prefix: Optional[str] = None, service_name: str = "",
          app_dir: Optional[str] = None, distribution: Optional[str] = None) -> HowTo:
    """How an installation of `kind` (default: this one, install_kind()) is updated to
    `version` (X.Y.Z). The keyword arguments describe the system (tests): `executable` the
    running program (sys.executable), `prefix` Python's (sys.prefix: a pipx environment),
    `service_name` the Windows service's name when it runs as one, `app_dir` a source
    tree's folder, `distribution` a distribution package's distribution."""
    k = install_kind(root=root) if kind is None else kind
    exe = sys.executable if executable is None else executable
    tag = f"v{version}"
    arch = cpu(machine) or "x64"
    restart = _("Then restart ser2netweb.")
    if k == DOCKER:
        return HowTo(k, _label(k), [_(
            "Pull the new image and create the container again, with the same /data volume "
            "(docker run: docker pull {0}:{1}, then the same docker run command).").format(
            _IMAGE, version)], ["docker compose pull", "docker compose up -d"],
            f"{GUIDE}/install.md#docker")
    if k == layout.SOURCE:
        folder = app_dir or os.path.dirname(layout.PACKAGE_DIR)
        if os.path.exists(os.path.join(folder, ".git")):  # (a worktree's is a file)
            steps = [_("Fetch the new release into ser2netweb’s folder ({0}), then restart "
                       "ser2netweb: its first start installs the new dependencies into "
                       "lib/.").format(folder)]
            commands = [f"git -C {_word(folder, platform)} pull --ff-only"]
        else:
            steps = [_("Unpack the source of {0} over ser2netweb’s folder ({1}), keeping its "
                       "data/ and lib/, then restart ser2netweb: its first start installs "
                       "the new dependencies into lib/.").format(tag, folder)]
            commands = []
        return HowTo(k, _label(k), steps, commands, f"{GUIDE}/install.md#upgrading-a-source-install")
    if k == layout.STANDALONE and platform == "win32":
        if service_name:
            flag = "" if service_name == "ser2netweb" else f" --service-name {service_name}"
            return HowTo(k, _label(k), [_(
                "Download ser2netweb-windows-x64.exe of {0}, check it against SHA256SUMS, and "
                "run it from an elevated prompt: it updates the service in place and keeps its "
                "data.").format(tag)], [f"ser2netweb-windows-x64.exe --install-service{flag}"],
                f"{GUIDE}/service.md")
        return HowTo(k, _label(k), [_(
            "Download ser2netweb-windows-x64.exe of {0}, check it against SHA256SUMS, stop "
            "ser2netweb and put the new file in place of {1}, then start it again.").format(
            tag, exe)], [], f"{GUIDE}/install.md#standalone-binary-nothing-else-to-install")
    if k == layout.STANDALONE:
        name = f"ser2netweb-linux-{arch}"
        if posixpath.normpath(exe) == INSTALL_SCRIPT_EXECUTABLE:
            return HowTo(k, _label(k), [_(
                "Download {0}, ser2netweb-standalone.service, ser2netweb-install.sh and "
                "SHA256SUMS of {1} into one folder and run the script there: it checks the "
                "files, replaces the binary and restarts the service (the data stays).")
                .format(name, tag)], ["sudo sh ser2netweb-install.sh"],
                f"{GUIDE}/service.md")
        return HowTo(k, _label(k), [_(
            "Download {0} of {1}, check it against SHA256SUMS, stop ser2netweb and put the new "
            "file in place of {2}, then start it again.").format(name, tag, exe)], [],
            f"{GUIDE}/install.md#standalone-binary-nothing-else-to-install")
    if k == layout.PACKAGE:
        fmt = package_format(root)
        repo = package_repo(fmt, root)
        if fmt == "aur":
            return HowTo(k, _label(k), [_("Update the AUR package, then restart the service "
                                          "(the package doesn’t restart it).")],
                         ["yay -Syu ser2netweb-bin", "sudo systemctl try-restart ser2netweb"],
                         f"{GUIDE}/install.md#arch-linux-aur")
        from_repo = {"apt": ["sudo apt update", "sudo apt install --only-upgrade ser2netweb"],
                     "dnf": ["sudo dnf upgrade ser2netweb"],
                     "zypper": ["sudo zypper refresh", "sudo zypper update ser2netweb"]}.get(repo)
        if from_repo:
            return HowTo(k, _label(k), [_("Update the package from the ser2netweb repository: "
                                          "a running service is restarted.")], from_repo,
                         f"{GUIDE}/install.md#package-repositories-apt-dnf-zypper")
        if fmt == "deb":
            file = f"ser2netweb_{version}_{'amd64' if arch == 'x64' else 'arm64'}.deb"
            command = f"sudo apt install ./{file}"
        else:
            file = f"ser2netweb-{version}-1.{'x86_64' if arch == 'x64' else 'aarch64'}.rpm"
            command = f"sudo dnf install ./{file}"
        return HowTo(k, _label(k), [_("Download {0} of {1} (and SHA256SUMS to check it), then "
                                      "install it: a running service is restarted.").format(
            file, tag)], [command], f"{GUIDE}/install.md#linux-packages-deb--rpm")
    if k == layout.PIP:
        where = (prefix if prefix is not None else sys.prefix).replace("\\", "/").lower()
        if "/pipx/venvs/" in where + "/":
            commands = ["pipx upgrade ser2netweb"]
        else:
            commands = [f"{_word(exe, platform)} -m pip install --upgrade ser2netweb"]
        return HowTo(k, _label(k), [_("Upgrade the package in the environment ser2netweb runs "
                                      "in.") + " " + restart], commands, f"{GUIDE}/install.md#pipx--pip")
    if k == layout.HOMEBREW:
        return HowTo(k, _label(k), [_("Upgrade the formula and restart its service.")],
                     ["brew upgrade ser2netweb", "brew services restart ser2netweb"],
                     f"{GUIDE}/install.md#homebrew-macos-linux")
    if k == layout.SNAP:
        return HowTo(k, _label(k), [_("Snaps update themselves within a few hours of a "
                                      "release; to update now:")],
                     ["sudo snap refresh ser2netweb"], f"{GUIDE}/install.md#snap")
    if k in (layout.WINGET, layout.SCOOP, layout.CHOCOLATEY):
        command = {layout.WINGET: "winget upgrade haliskilic.ser2netweb",
                   layout.SCOOP: "scoop update ser2netweb",
                   layout.CHOCOLATEY: "choco upgrade ser2netweb"}[k]
        steps = [_("Upgrade the package (Chocolatey: from an elevated prompt).") + " " + restart]
        if service_name:
            steps.append(_("The service runs its own copy of the exe: run "
                           "ser2netweb --install-service again from an elevated prompt after "
                           "the upgrade."))
        return HowTo(k, _label(k), steps, [command],
                     f"{GUIDE}/install.md#windows-package-managers-winget-scoop-chocolatey")
    if k == layout.DISTRO:
        name = distribution or (layout.distro_info() or {}).get("distribution", "")
        return HowTo(k, _label(k), [_("Update the package with {0}’s package manager; its "
                                      "version may come some time after the release.").format(
            str(name).strip() or _("the distribution"))], [], f"{GUIDE}/install.md")
    return HowTo(k, _label(k), [], [], f"{GUIDE}/install.md")
