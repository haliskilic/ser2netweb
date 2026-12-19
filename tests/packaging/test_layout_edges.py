"""Installation layout edges (ser2netweb/layout.py, licences.py, sdnotify.py) that
test_install_layout.py doesn't reach:

  * a package folder whose parent can't be listed has no licence folder (no error);
  * the snap's default data directory: root -> $SNAP_COMMON/data, a user ->
    $SNAP_USER_COMMON/data (the process's own user when not given), the user data folder
    outside a snap; default_data_dir() of a snap install is that;
  * a pip-like install reads its licence texts from its .dist-info/licenses, else from
    the package's own folder;
  * systemd's RELOADING=1 without a monotonic clock reading still goes out (without
    MONOTONIC_USEC).

Run: python3 tests/packaging/test_layout_edges.py
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import layout, licences, sdnotify

TMP = os.environ.get("TMPDIR") or None


def test_licence_dir_of_a_missing_folder():
    gone = os.path.join(TMP or tempfile.gettempdir(), "s2n-no-such-dir", "site-packages",
                        "ser2netweb")
    assert layout._dist_infos(os.path.dirname(gone)) == []
    assert layout.licence_dir(gone) is None
    d = tempfile.mkdtemp(prefix="s2n_lay_", dir=TMP)
    try:
        pkg = os.path.join(d, "site-packages", "ser2netweb")
        os.makedirs(pkg)
        info = os.path.join(d, "site-packages", "ser2netweb-3.7.1.dist-info")
        os.makedirs(info)
        assert layout.licence_dir(pkg) is None, "a .dist-info without licenses/"
        os.makedirs(os.path.join(info, "licenses"))
        os.makedirs(os.path.join(d, "site-packages", "other-1.0.dist-info", "licenses"))
        assert layout.licence_dir(pkg) == os.path.join(info, "licenses")
        # the licences page of such an install reads them there, else from the package
        real_kind, real_dir = layout.kind, layout.licence_dir
        try:
            layout.kind = lambda: layout.PIP
            layout.licence_dir = lambda package_dir=pkg: real_dir(pkg)
            if not getattr(sys, "_MEIPASS", None):
                assert licences._root() == os.path.join(info, "licenses")
                layout.licence_dir = lambda package_dir=pkg: None
                assert licences._root() == licences._ROOT
        finally:
            layout.kind, layout.licence_dir = real_kind, real_dir
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("licence folder: none for a folder that can't be listed; a pip install's "
          ".dist-info/licenses, else the package's  OK")


def test_snap_data_dir():
    env = {"SNAP_COMMON": "/var/snap/ser2netweb/common",
           "SNAP_USER_COMMON": "/home/u/snap/ser2netweb/common"}
    assert layout.snap_data_dir(env, root=True) == "/var/snap/ser2netweb/common/data"
    assert layout.snap_data_dir(env, root=False) == "/home/u/snap/ser2netweb/common/data"
    me_root = getattr(os, "geteuid", lambda: -1)() == 0
    assert layout.snap_data_dir(env) == layout.snap_data_dir(env, root=me_root)
    # outside a snap (or a relative value): the user data folder
    assert layout.snap_data_dir({}, root=True) == layout.user_data_dir()
    assert layout.snap_data_dir({"SNAP_COMMON": "relative/x"}, root=True) == layout.user_data_dir()
    saved = {k: os.environ.get(k) for k in env}
    try:
        os.environ.update(env)
        want = env["SNAP_COMMON" if me_root else "SNAP_USER_COMMON"] + "/data"
        assert layout.default_data_dir("/snap/ser2netweb/12", layout.SNAP) == want
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("snap data directory: root's / a user's common folder, the user data folder "
          "outside a snap  OK")


def test_reloading_without_a_monotonic_reading():
    if not hasattr(socket, "AF_UNIX") or sys.platform == "win32":
        print("SKIP: no systemd notify socket here (AF_UNIX datagrams)")
        return
    d = tempfile.mkdtemp(prefix="s2n_lay_", dir=TMP)
    addr = os.path.join(d, "n")
    if len(addr) >= 100:
        print("SKIP: the temporary folder's path is too long for a unix socket")
        shutil.rmtree(d, ignore_errors=True)
        return
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(addr)
    sock.settimeout(5)
    real = time.clock_gettime_ns

    def broken(clock_id):
        raise OSError(22, "Invalid argument")

    try:
        assert sdnotify.reloading({"NOTIFY_SOCKET": addr}) is True
        assert sock.recv(256).decode().startswith("RELOADING=1\nMONOTONIC_USEC=")
        time.clock_gettime_ns = broken
        assert sdnotify.reloading({"NOTIFY_SOCKET": addr}) is True
        assert sock.recv(256) == b"RELOADING=1"
    finally:
        time.clock_gettime_ns = real
        sock.close()
        shutil.rmtree(d, ignore_errors=True)
    print("RELOADING=1: with MONOTONIC_USEC, and without it when the clock can't be read  OK")


def main():
    test_licence_dir_of_a_missing_folder()
    test_snap_data_dir()
    test_reloading_without_a_monotonic_reading()
    print("\nPASS: layout, licence folder and reload notice edges")


if __name__ == "__main__":
    main()
