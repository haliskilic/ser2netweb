# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — build a standalone ser2netweb executable (no Python install needed).
#   pip install pyinstaller && pyinstaller packaging/pyinstaller/ser2netweb.spec
# Produces dist/ser2netweb(.exe) (a release attaches it as ser2netweb-<platform>).
# Config/logs are written next to the binary (./data).
# Release builds: tools/build/build_standalone_linux.sh (old-glibc container) and
# tools/build/build_standalone_windows.ps1, from .github/workflows/standalone.yml;
# tests/packaging/test_standalone.py checks both.
import os
import subprocess
import sys

from PyInstaller.utils.hooks import collect_all

# (SPECPATH: PyInstaller is building; tests/packaging/test_standalone.py reads the spec without it)
BUILDING = "SPECPATH" in globals()
if BUILDING:
    ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
elif "__file__" in globals():
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
else:
    ROOT = os.getcwd()

# the files the app reads at run time: page templates, static assets, UI translations
# (tests/packaging/test_standalone.py fails when a data file under ser2netweb/ is left out)
datas = [(os.path.join(ROOT, *d.split("/")), d)
         for d in ("ser2netweb/web/templates", "ser2netweb/web/static", "ser2netweb/locale")]
# every bundled component's license (tools/build/third_party.py; `ser2netweb --licenses` prints it).
# The build scripts write it first; a plain `pyinstaller packaging/pyinstaller/ser2netweb.spec`
# gets it written here, from this environment (the interpreter's native libraries' own texts
# only come with the build scripts' --extra), instead of an executable without it.
LICENSES = os.path.join(ROOT, "build", "THIRD-PARTY-LICENSES.txt")
if BUILDING and not os.path.isfile(LICENSES):
    print(f"ser2netweb.spec: {LICENSES} is missing; writing it with tools/build/third_party.py")
    subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build", "third_party.py"),
                    "licenses", LICENSES], check=True)
if os.path.isfile(LICENSES):
    datas.append((LICENSES, "."))
binaries = []
hiddenimports = ["ser2netweb", "ser2netweb.runtime"]

# uvicorn/starlette load submodules dynamically; the optional deps (paho/ldap3/
# authlib/cryptography; python-can, whose adapters' modules are loaded by name, and
# cantools with theirs; asyncssh with bcrypt, smbprotocol with its smbclient, pyspnego's spnego and,
# on Windows, sspilib) are bundled so the binary supports MQTT/LDAP/OIDC, the CAN buses and
# the SFTP / SMB archive destinations out of the box. Missing optional packages are skipped.
for pkg in ["uvicorn", "starlette", "jinja2", "serial", "serial_asyncio_fast",
            "websockets", "multipart", "anyio", "h11", "click", "psutil",
            "paho", "ldap3", "authlib", "pyasn1", "cryptography",
            "can", "wrapt", "packaging", "cantools", "bitstruct", "textparser", "crccheck",
            "argparse_addons", "asyncssh", "bcrypt", "smbprotocol", "smbclient", "spnego",
            "sspilib"]:
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

a = Analysis(
    [os.path.join(ROOT, "ser2netweb.py")],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["bootstrap"],  # the frozen build skips the offline bootstrap (deps are inside)
    noarchive=False,
    # LGPL: ldap3 and python-can (the package `can`) go in as plain .py files (not into the
    # archive), so a user can load a modified version instead with
    # SER2NETWEB_LIB_OVERRIDE=<dir> (see THIRD-PARTY-NOTICES.md)
    module_collection_mode={"ldap3": "py", "can": "py"},
)
# libgcc_s (wanted by cryptography's Rust module) is part of every glibc system, and
# manylinux wheels expect the system's copy; bundling the build machine's would only
# raise the minimum glibc version.
a.binaries = [b for b in a.binaries if not os.path.basename(b[0]).startswith("libgcc_s.so")]
# what the executable carries, for `tools/build/third_party.py sbom --binaries`: which of the
# interpreter's native libraries (expat, mpdecimal, SQLite ...) the SBOM lists
if BUILDING:
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "bundled-binaries.txt"), "w", encoding="utf-8") as fh:
        fh.write("".join(f"{b[0]}\n" for b in a.binaries))
pyz = PYZ(a.pure)
# Windows: stamp the exe with a version resource (tools/build/win_version_info.py writes
# build/win_version.txt from ser2netweb.__version__ at build time) and the ser2netweb icon, so
# Explorer's Details tab shows the version/publisher and the exe no longer carries
# PyInstaller's default console icon. Both are ignored on other platforms.
version_file = os.path.join(ROOT, "build", "win_version.txt")
icon_file = os.path.join(ROOT, "packaging", "assets", "ser2netweb.ico")
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="ser2netweb",
    debug=False, strip=False, upx=False, console=True,
    version=version_file if os.path.isfile(version_file) else None,
    icon=icon_file if os.path.isfile(icon_file) else None,
)
