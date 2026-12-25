"""Following an update another process handed over (ser2netweb/updates/service.py, the task
update-follow): `ser2netweb --update` (or root's updater) writes pending.json while this
ser2netweb runs, and the running one shows it at once, whatever its mode.

  * a hand-over to an installer that restarts ser2netweb is adopted within FOLLOW_S
    (installing), one to a kind that does not restart too (waiting-restart); also with
    updates off; not a second time, and not while this process has an update of its own
    under way;
  * the installer's refusal (outcome.json "failed") is reported (the log, the audit log,
    update_failed) and its files removed at once;
  * what runs here is noted in a pending.json whose snapshot is empty (the command line
    does not know it): same id, the rest as written, once; not while another process
    holds the update's lock (said once).

Run: python3 tests/updates/test_update_follow.py
"""
import asyncio
import os
import tempfile
import time
import types

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb import __version__
from ser2netweb.config import AppConfig, UpdateSettings
from ser2netweb.updates import install, service
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
ASSET = {"key": "linux-x64", "name": "ser2netweb-linux-x64", "sha256": "a" * 64, "size": 1}


class Notifier:
    def __init__(self):
        self.sent: list = []

    def emit(self, event, key, mapping, detail="", **kw):
        self.sent.append((event, key, detail))
        return True


def make_state(tmp, mode="off", running=("m1",)):
    cfg = AppConfig()
    cfg.updates = UpdateSettings(mode=mode)
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, service_name="", notifier=Notifier())
    st.lines, st.audits = [], []
    st.log = st.lines.append
    st.audit = lambda ip, action, detail="", user="": st.audits.append((ip, action, detail, user))
    st.supervisor = types.SimpleNamespace(
        all_status=lambda: {m: {"state": "running"} for m in running})
    return st


def hand_over(tmp, kind, snapshot=None, version=PATCH):
    """What `ser2netweb --update` writes before it starts the installer."""
    request = install.new_request(version, ASSET, "cli", running=__version__)
    os.makedirs(install.updates_dir(tmp), exist_ok=True)
    install.write_json(install.file_path(tmp, install.PENDING_FILE),
                       install.new_pending(request, kind, snapshot or {}))
    install.write_json(install.file_path(tmp, install.REQUEST_FILE), request)
    return request


async def until(cond, timeout=10.0, what="it"):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def files_of(tmp):
    folder = install.updates_dir(tmp)
    return sorted(n for n in os.listdir(folder) if n != install.LOCK_FILE) \
        if os.path.isdir(folder) else []


def test_adopted():
    with tempfile.TemporaryDirectory() as tmp:
        async def scenario():
            st = make_state(tmp)
            c = service.UpdateChecker(st)
            await c.start()
            assert c._follow is not None and c._follow.get_name() == "update-follow"
            request = hand_over(tmp, install.LINUX_SYSTEMD)
            # (timed from when its files are there: their writes' fsyncs alone took more
            # than a second on a busy Windows runner; still well below the FOLLOW_S of 3 s
            # a loop that ignored the setting would wait)
            started = time.monotonic()
            await until(lambda: c.install_status()["state"] == "installing", what="adopted")
            took = time.monotonic() - started
            assert took < service.FOLLOW_S + 2.0, f"adopted after {took:.2f} s"
            assert c.install_status()["version"] == PATCH
            assert len([x for x in st.lines if "handed over by another process" in x]) == 1
            # what runs here is noted, once: same id, the rest as it was
            await until(lambda: install.read_pending(tmp)["snapshot"]["mappings"] == ["m1"],
                        what="the snapshot")
            pending = install.read_pending(tmp)
            assert pending["id"] == request["id"] and pending["to"] == PATCH
            assert pending["installer"] == install.LINUX_SYSTEMD
            # (the file is written in a thread, the line logged once that is back)
            await until(lambda: any("noted in pending.json" in x for x in st.lines),
                        what="the snapshot's line")
            await asyncio.sleep(service.FOLLOW_S * 3)
            assert len([x for x in st.lines if "noted in pending.json" in x]) == 1, st.lines
            assert len([x for x in st.lines if "handed over by another process" in x]) == 1
            # root refuses it: reported and cleaned up at once
            install.write_json(install.file_path(tmp, install.OUTCOME_FILE),
                               install.new_outcome(request, install.FAILED,
                                                   "the release is not newer"))
            await until(lambda: c.install_status()["state"] == "failed", what="the outcome")
            assert c.install_status()["detail"] == "the release is not newer"
            assert files_of(tmp) == [], files_of(tmp)
            assert [e[0] for e in st.notifier.sent] == ["update_failed"], st.notifier.sent
            assert st.audits[-1][1] == "update_failed" and request["id"] in st.audits[-1][2]
            assert c.failed_before(PATCH)["reason"] == "the release is not newer"
            # a kind that does not restart: waits for the restart
            hand_over(tmp, install.PIP)
            await until(lambda: c.install_status()["state"] == "waiting-restart",
                        what="waiting-restart")
            await c.stop()
            assert c._follow is None
        service_follow, service.FOLLOW_S = service.FOLLOW_S, 0.05
        service_watch, service.WATCH_S = service.WATCH_S, 0.05
        try:
            asyncio.run(scenario())
        finally:
            service.FOLLOW_S, service.WATCH_S = service_follow, service_watch
    print("a hand-over by another process: adopted within FOLLOW_S (installing; "
          "waiting-restart for a kind that does not restart), also with updates off; what "
          "runs here noted in its pending.json once; root's refusal reported and cleaned up "
          "at once  OK")


def test_not_twice():
    with tempfile.TemporaryDirectory() as tmp:
        async def scenario():
            # a snapshot the command line wrote stays; nothing runs here: nothing to add
            st = make_state(tmp, mode="notify", running=())
            c = service.UpdateChecker(st)
            await c.start()
            hand_over(tmp, install.WINDOWS_SERVICE, snapshot={"mappings": ["x"]})
            await until(lambda: c.install_status()["state"] == "installing")
            await asyncio.sleep(service.FOLLOW_S * 3)
            assert install.read_pending(tmp)["snapshot"] == {"mappings": ["x"],
                                                             "can_buses": []}
            assert not [x for x in st.lines if "pending.json" in x], st.lines
            await c.stop()
            install.clean_up(tmp)
            # the update's lock is held by another: the snapshot is not written, said once
            st = make_state(tmp)
            c = service.UpdateChecker(st)
            await c.start()
            with install.locked(tmp):
                hand_over(tmp, install.WINDOWS_SERVICE)
                await until(lambda: any("could not be noted" in x for x in st.lines),
                            what="the failure")
                await asyncio.sleep(service.FOLLOW_S * 3)
            assert install.read_pending(tmp)["snapshot"]["mappings"] == []
            assert len([x for x in st.lines if "could not be noted" in x]) == 1
            await c.stop()
            install.clean_up(tmp)
            # this process's own update: not adopted as another's
            st = make_state(tmp, mode="notify")
            c = service.UpdateChecker(st)
            await c.start()
            c._set("downloading", PATCH)
            hand_over(tmp, install.WINDOWS_SERVICE)
            await asyncio.sleep(service.FOLLOW_S * 4)
            assert c.install_status()["state"] == "downloading"
            assert not [x for x in st.lines if "handed over by another process" in x]
            # ... and once it has ended, the hand-over there is looked at
            c._set("failed", PATCH, "the download failed")
            await until(lambda: c.install_status()["state"] == "installing")
            await c.stop()
        service_follow, service.FOLLOW_S = service.FOLLOW_S, 0.05
        try:
            asyncio.run(scenario())
        finally:
            service.FOLLOW_S = service_follow
    print("not adopted twice; a snapshot written already stays; the lock held by another "
          "process: not written, said once; this process's own update is not another's  OK")


def main():
    test_adopted()
    test_not_twice()
    print("\nPASS: following an update another process handed over")


if __name__ == "__main__":
    main()
