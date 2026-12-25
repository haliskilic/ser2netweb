"""The files the processes of an update hand to each other (ser2netweb/updates/install/):

  * request.json, pending.json, result.json and outcome.json say what they must, and a
    request that doesn't is not one;
  * they are written whole (a new temporary file renamed over the old one, never through a
    link) and read with a size limit, never through a link, never anything but a JSON object
    of this format;
  * a file another thread has open for a moment is still removed and replaced, and one
    another thread replaces is still read (Windows: a sharing violation is tried again);
  * the staged folder is named by a release version only;
  * --apply-update reaches the platform's installer with the data folder and the service's
    name.

Run: python3 tests/updates/test_update_files.py
"""
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb import cli
from ser2netweb.updates import install

ASSET = {"key": "linux-x64", "name": "ser2netweb-linux-x64", "sha256": "a" * 64, "size": 12345,
         "more": "left out"}


def test_documents():
    req = install.new_request("3.3.1", ASSET, "admin", running="3.3.0", service="line2")
    assert install.valid_request(req) is req and len(req["id"]) == 16
    assert req["asset"] == {k: ASSET[k] for k in ("key", "name", "sha256", "size")}
    assert (req["version"], req["from"], req["requested_by"], req["service"]) == (
        "3.3.1", "3.3.0", "admin", "line2")
    other = install.new_request("3.3.1", ASSET, "admin", running="3.3.0")
    assert other["id"] != req["id"] and other["service"] == ""
    pending = install.new_pending(req, install.LINUX_SYSTEMD,
                                  {"mappings": ["m1", "m2"], "can_buses": ["b1"]})
    assert (pending["id"], pending["from"], pending["to"], pending["installer"]) == (
        req["id"], "3.3.0", "3.3.1", install.LINUX_SYSTEMD)
    assert pending["snapshot"] == {"mappings": ["m1", "m2"], "can_buses": ["b1"]}
    assert install.new_pending(req, install.PIP, {})["snapshot"] == {"mappings": [],
                                                                    "can_buses": []}
    good = install.new_result(req["id"], "3.3.1", [])
    bad = install.new_result(req["id"], "3.3.1", ["mapping m2 does not run"] * 30)
    assert good["ok"] is True and good["problems"] == []
    assert bad["ok"] is False and len(bad["problems"]) == 20
    out = install.new_outcome(req, install.ROLLED_BACK, "the service did not start")
    assert (out["id"], out["from"], out["to"], out["state"]) == (
        req["id"], "3.3.0", "3.3.1", "rolled-back")
    try:
        install.new_outcome(req, "fine")
    except ValueError:
        pass
    else:
        raise AssertionError("an outcome that is none")
    for change in ({"id": "xyz"}, {"id": 7}, {"version": "3.3"}, {"version": "3.3.1-rc.1"},
                   {"version": "../3.3.1"}, {"asset": []}, {"asset": {**req["asset"], "size": "1"}},
                   {"asset": {**req["asset"], "size": True}},
                   {"asset": {k: v for k, v in req["asset"].items() if k != "sha256"}}):
        assert install.valid_request({**req, **change}) is None, change
    assert install.valid_request(None) is None and install.valid_request({}) is None
    print("request, pending, result and outcome say what they must; a request that doesn't "
          "is none  OK")


def test_files():
    with tempfile.TemporaryDirectory() as tmp:
        assert install.staged_dir(tmp, "3.3.1") == os.path.join(tmp, "updates", "staged", "3.3.1")
        for version in ("3.3", "v3.3.1", "3.3.1-rc.1", "../../etc", "", None):
            try:
                install.staged_dir(tmp, version)
            except install.InstallError:
                pass
            else:
                raise AssertionError(f"a staged folder for {version!r}")
        os.makedirs(install.updates_dir(tmp))
        path = install.file_path(tmp, install.REQUEST_FILE)
        assert path == os.path.join(tmp, "updates", "request.json")
        try:
            install.file_path(tmp, "../config.json")
        except install.InstallError:
            pass
        else:
            raise AssertionError("a file that is none of an update's")
        assert install.read_json(path) is None, "missing"
        req = install.new_request("3.3.1", ASSET, "admin", running="3.3.0")
        install.write_json(path, req)
        assert install.read_json(path) == req
        assert os.listdir(install.updates_dir(tmp)) == ["request.json"], "no temporary file left"
        if os.name == "posix":
            assert os.stat(path).st_mode & 0o777 == 0o600
        install.write_json(path, {"id": "x"})   # (the format is always written)
        assert install.read_json(path) == {"id": "x", "format": 1}
        # not an object of this format, not JSON, too large, a folder
        for raw in (b"[1]", b"{", b'{"format": 2}', b'{"format": 1, "a": "' + b"x" * 70000 + b'"}',
                    b"\xff\xfe"):
            with open(path, "wb") as fh:
                fh.write(raw)
            assert install.read_json(path) is None, raw[:20]
        os.remove(path)
        os.mkdir(path)
        assert install.read_json(path) is None, "a folder"
        os.rmdir(path)
        # a link is neither read nor written through
        if hasattr(os, "symlink") and os.name == "posix":
            outside = os.path.join(tmp, "outside.json")
            with open(outside, "w", encoding="utf-8") as fh:
                json.dump({"format": 1, "secret": True}, fh)
            os.symlink(outside, path)
            assert install.read_json(path) is None, "read through a link"
            install.write_json(path, {"id": "mine"})
            assert not os.path.islink(path) and install.read_json(path)["id"] == "mine"
            with open(outside, encoding="utf-8") as fh:
                assert json.load(fh) == {"format": 1, "secret": True}, "written through a link"
            os.remove(path)
            os.symlink(outside, path)
            install.remove(path)
            assert not os.path.lexists(path) and os.path.exists(outside)
        install.remove(path)   # (missing: fine)
    print("the files: written whole, 0600, read with a size limit, never through a link; "
          "the staged folder by a release version only  OK")


def test_busy_files():
    """Windows refuses to remove or replace a file another handle has open; a reader that
    holds it for a moment must not leave pending.json behind (the next update's would be
    taken for it) nor make a write fail."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(install.updates_dir(tmp))
        path = install.file_path(tmp, install.PENDING_FILE)
        for step in ("remove", "replace"):
            install.write_json(path, {"id": "old"})
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            closer = threading.Timer(0.3, os.close, (fd,))
            closer.start()
            began = time.monotonic()
            try:
                if step == "remove":
                    install.remove(path)
                    assert not os.path.exists(path), "left behind while it was read"
                else:
                    install.write_json(path, {"id": "new"})
                    assert install.read_json(path)["id"] == "new"
            finally:
                closer.join()
            if sys.platform == "win32":
                assert time.monotonic() - began >= 0.25, f"{step}: not tried again?"
        assert sorted(os.listdir(install.updates_dir(tmp))) == ["pending.json"], \
            "no temporary file left"
        # a file that stays open: given up after BUSY_RETRY_S (remove: quietly)
        kept = install.BUSY_RETRY_S
        install.BUSY_RETRY_S = 0.2
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            try:
                install.remove(path)
                assert os.path.exists(path) == (sys.platform == "win32")
            finally:
                os.close(fd)
        finally:
            install.BUSY_RETRY_S = kept
        # a read while another handle replaces the file: Windows refuses the open for that
        # moment (a sharing violation; the CI failure of test_update_follow, which read
        # pending.json while the service noted its snapshot in it)
        install.write_json(path, {"id": "read"})
        real_open, refused = os.open, []

        def busy_open(name, *args, **kw):
            if name == path and len(refused) < 3:
                refused.append(name)
                raise PermissionError(13, "being used by another process", name)
            return real_open(name, *args, **kw)
        os.open = busy_open
        try:
            got = install.read_json(path)
        finally:
            os.open = real_open
        if sys.platform == "win32":
            assert got is not None and len(refused) == 3, (got, refused)
        else:   # (elsewhere a refusal is the file's permissions, not a moment's)
            assert got is None and len(refused) == 1, (got, refused)
        # and for real: one thread rewrites the file over and over, the other reads it
        stop = threading.Event()

        def rewrite():
            n = 0
            while not stop.is_set():
                install.write_json(path, {"id": f"w{n}"})
                n += 1
        writer = threading.Thread(target=rewrite)
        writer.start()
        try:
            misses = sum(install.read_json(path) is None for _ in range(300))
        finally:
            stop.set()
            writer.join()
        assert misses == 0, f"{misses} of 300 reads found no file while it was replaced"
    print("a file another thread reads for a moment is still removed and replaced, one another "
          "thread replaces is still read (Windows: tried again for up to 2 s)  OK")


def test_apply_update():
    calls = []
    name = "windows" if sys.platform == "win32" else "linux"
    if sys.platform == "win32" or sys.platform.startswith("linux"):
        module = getattr(__import__("ser2netweb.updates.install", fromlist=[name]), name, None)
        if module is None:
            module = __import__(f"ser2netweb.updates.install.{name}", fromlist=["x"])
        kept = module.apply_update
        module.apply_update = lambda *a: calls.append(a) or 3
        try:
            assert install.apply_update("/data", "line2") == 3
        finally:
            module.apply_update = kept
        assert calls == [("/data", "line2")] if name == "windows" else calls == [("/data",)], calls
    # the hidden option reaches it with the data folder and the service's name
    args = cli.parse_args(["--apply-update", "--data-dir", "d", "--service-name", "line2"])
    assert args.apply_update is True and cli.parse_args([]).apply_update is False
    seen = []
    kept_apply, kept_ca = install.apply_update, cli.system_ca_certificates
    install.apply_update = lambda data_dir, service: seen.append((data_dir, service)) or 0
    cli.system_ca_certificates = lambda: seen.append("ca")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            assert cli.main(["--apply-update", "--data-dir", tmp, "--service-name", "line2"]) == 0
            assert seen == ["ca", (tmp, "line2")], seen
    finally:
        install.apply_update, cli.system_ca_certificates = kept_apply, kept_ca
    print("--apply-update reaches the platform's installer with the data folder and the "
          "service's name  OK")


def main():
    test_documents()
    test_files()
    test_busy_files()
    test_apply_update()
    print("\nPASS: the files of an update, --apply-update")


if __name__ == "__main__":
    main()
