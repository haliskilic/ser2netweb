"""What the update checker (ser2netweb/updates/service.py) does from one check to the next,
with a stand-in for GitHub on 127.0.0.1 and an installer that only notes what it is asked:

  * a check that reaches no source (or only one after the source that had the release) leaves
    the release found before offered, approved and installable, also after a restart; a source
    that answers without it ends that;
  * the sources or the comparison with GitHub changed: what the settings before found and
    staged is neither offered nor installed, the sources are asked again soon;
  * an approval holds for the reasons it was given for: a release that is not verified any
    more is not installed by the approval of a minor release;
  * a clock that ran ahead (the next check, GitHub's "ask again") delays nothing for longer
    than it would have been;
  * a download that a restart cut off begins again after the start;
  * a cluster node as the source that has nothing is asked again soon a few times only;
  * the Syslog alert of a release goes out once, whatever the notifications send;
  * what a check logs, sends and keeps is English, whoever clicked;
  * "Check now" is answered while a file is downloaded, for this node or for others; a
    cluster node that asks for a check or an installation gets an answer while a slow check
    runs;
  * missed windows: a node that ran through its window in another mode, or whose window was
    moved, does not catch up; one switched on in the window's last minutes, or that slept
    through it, does.

Run: python3 tests/updates/test_update_checker.py
"""
import asyncio
import contextlib
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub
from tests.updates import test_update_auto as T
from tests.updates.test_update_check import _mirror

from ser2netweb import __version__, i18n
from ser2netweb.config import UpdateSource, UpdateWindow
from ser2netweb.notify import Notifier
from ser2netweb.updates import policy, service, stage

PATCH, MINOR = T.PATCH, T.MINOR


@contextlib.contextmanager
def constant(name, value):
    kept = getattr(service, name)
    setattr(service, name, value)
    try:
        yield
    finally:
        setattr(service, name, kept)


async def until(cond, what, timeout=20.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, f"not in time: {what}"
        await asyncio.sleep(0.02)


class SlowGitHub(FakeGitHub):
    """Answers a path that holds `word` only once `go` is set; `held`: one waits."""

    def __init__(self, word):
        super().__init__()
        self.word, self.go, self.held = word, threading.Event(), threading.Event()

    def answer(self, h):
        if self.word in h.path:
            self.held.set()
            self.go.wait(30)
        super().answer(h)

    def __exit__(self, *exc):
        self.go.set()
        super().__exit__(*exc)


# ---------------------------------------------------------------------------- the offer
def test_failed_check_keeps_the_release():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st, fake = T.make_state(tmp), T.Fake()
            with T.installer(fake):
                c = T.checker(st, gh)
                await T.found(c)
                assert T.auto(c)["state"] == "waiting-window"
                gh.down = True
                await T.found(c)
                assert c.status()["state"] == "failed", c.status()["state"]
                assert T.auto(c)["state"] == "waiting-window", (T.auto(c)["state"], "after a "
                                                                "failed check")
                assert c.offered()["latest"]["version"] == PATCH == c.summary()["latest"]
                n = len(gh.requests)
                await T.found(c)
                assert len(gh.requests) == n + 1, "one check, no download tried again"
                await c.stop()
                c = T.checker(st, gh, T.INSIDE)   # (a restart, in the window; no network)
                await c._load()
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1, (T.auto(c)["state"], c.install_status()["detail"])
                await c.stop()
            # a source further down answers, with this version, while GitHub does not: the
            # release and its approval stay; GitHub answers without it: gone
            T.reset(tmp)
            gh.down = False
            gh.publish(MINOR)
            st = T.make_state(tmp, sources=[UpdateSource(), UpdateSource(
                "folder", path=_mirror(tmp, __version__))])
            with T.installer(T.Fake()):
                c = T.checker(st, gh)
                await T.found(c)
                await c.approve(MINOR, by="admin", ip="local")
                gh.down = True
                await T.found(c)
                assert c.status()["state"] == "current", c.status()["state"]
                assert c.approved(MINOR) and c.offered()["latest"]["version"] == MINOR, \
                    st.lines[-1]
                gh.down = False
                gh.publish(__version__)
                await T.found(c)
                assert c.offered() is None and c.approved() is None, c.offered()
                await c.stop()
        asyncio.run(scenario())
    print("a check that does not reach the source of the release: still offered, approved "
          "and installed in the window; a source that answers without it ends that  OK")


def test_settings_changed():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)
        other = _mirror(tmp, PATCH, tamper=True)      # (agrees with itself, not GitHub's)

        async def scenario(change, mode):
            data = tempfile.mkdtemp(dir=tmp)
            st = T.make_state(data, mode=mode, require_github_match=False,
                              sources=[UpdateSource("folder", path=other)])
            fake = T.Fake()
            with T.installer(fake), constant("RECHECK_S", 0.0):
                c = T.checker(st, gh, T.INSIDE)
                await T.found(c)
                assert c.staged()["verification"]["github"] == "skipped"
                if mode == "auto":
                    await c.approve(PATCH, by="admin", ip="local")
                change(st.config.updates)
                c.settings_changed()
                assert c.offered() is None, "still offered"
                if mode == "auto":
                    await c._auto()
                await T.refused("not-found", c.install(PATCH, by="admin"))
                assert c.next_at <= time.time() + 1, "asked again soon"
                await T.found(c)
                if mode == "auto":
                    await c._auto()
                elif c.offered()["state"] == "available":
                    await c.install(PATCH, by="admin")
                await c.wait_installing()
                if fake.calls:
                    s = stage.read_staged(data)
                    assert s["source"]["kind"] == "github", (s["source"], s["verification"])
                await c.stop()
            return c, fake

        def compare(s):
            s.require_github_match = True

        def github(s):
            s.sources = [UpdateSource()]
        for mode in ("download", "auto"):
            c, fake = asyncio.run(scenario(compare, mode))
            assert c.result["state"] == "rejected" and not fake.calls, c.result["state"]
            c, fake = asyncio.run(scenario(github, mode))
            assert c.result["source"]["kind"] == "github" and len(fake.calls) == 1, fake.calls

        # changed while ser2netweb did not run
        async def restarted():
            data = tempfile.mkdtemp(dir=tmp)
            st = T.make_state(data, mode="notify", require_github_match=False,
                              sources=[UpdateSource("folder", path=other)])
            with T.installer(T.Fake()):
                c = T.checker(st, gh)
                await T.found(c)
                st.config.updates.require_github_match = True
                c = T.checker(st, gh)
                await c._load()
                assert c.offered() is None and c.next_at < time.time() + 3600, c.next_at
        asyncio.run(restarted())
    print("the sources or the comparison changed: what was found and staged before is not "
          "offered or installed, the sources are asked again soon  OK")


def test_approval_scope():
    """A minor release approved while GitHub confirmed it; then GitHub is away and the folder
    has other files under that version: at a check, or only when it is staged."""
    for at_check in (True, False):
        with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
            gh.publish(MINOR)
            folder, other = _mirror(tmp, MINOR), _mirror(tmp, MINOR, tamper=True)
            data = os.path.join(tmp, "data")
            os.makedirs(data)

            async def scenario(folder=folder, other=other, data=data, gh=gh, at_check=at_check):
                st, fake = T.make_state(data, sources=[UpdateSource("folder", path=folder)]), \
                    T.Fake()
                with T.installer(fake):
                    c = T.checker(st, gh)
                    await T.found(c)
                    await c.approve(MINOR, by="token fleet", ip="10.0.0.2", verified_only=True)
                    assert c._data["approved"]["reasons"] == ["minor"]
                    stage.remove_staged(data)   # (its file could not be kept)
                    gh.down = True
                    for name in os.listdir(folder):
                        os.remove(os.path.join(folder, name))
                    for name in os.listdir(other):
                        os.rename(os.path.join(other, name), os.path.join(folder, name))
                    await c.refresh(force=True)
                    if at_check:
                        await T.found(c)
                        a = T.auto(c)
                        assert a["state"] == "approval-needed" and a["approved"] is None and \
                            a["reasons"] == ["minor", "unverified"], (a["state"], a["reasons"])
                    c.clock.t = T.INSIDE
                    await c._auto()
                    await c.wait_installing()
                    assert not fake.calls, ("handed over", at_check)
                    if at_check:   # an admin's approval of it as it is now
                        await c.approve(MINOR, by="admin", ip="local")
                        await c._auto()
                        await c.wait_installing()
                        assert len(fake.calls) == 1, c.install_status()["detail"]
                    await c.stop()
            asyncio.run(scenario())
    print("an approval of a minor release does not install it once it is not verified; an "
          "admin approves that again  OK")


# ---------------------------------------------------------------------------- when
def test_clock_ahead():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)
        far = time.time() + 400 * 86400

        async def scenario():
            st = T.make_state(tmp, mode="notify")
            c = T.checker(st, gh)
            await c._load()
            await c.check()
            data = service.load_state(c.path)
            data["next_at"] = data["result"]["checked_at"] = far
            data["github"]["retry_at"] = far
            service.save_state(c.path, data)
            c = T.checker(st, gh)
            await c._load()
            days = (c.next_at - time.time()) / 86400
            assert days < 1, f"the next check in {days:.1f} days"
            c._plan(time.time())
            days = (c.next_at - time.time()) / 86400
            assert days < 1.1, f"planned again: in {days:.1f} days"
            r = await c.check()
            assert r["state"] == "available", (r["state"], r["problems"])
            # the clock is set right while it runs
            with constant("IDLE_S", 0.05):
                c.next_at = far
                await c.start()
                await until(lambda: c.next_at < time.time() + 2 * 86400, "planned again")
                await c.stop()
        asyncio.run(scenario())
    print("a check, its plan and GitHub's \"ask again\" from a clock that ran ahead: the next "
          "check comes within a day  OK")


def test_download_goes_on():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = T.make_state(tmp, mode="notify")
            with T.installer(T.Fake()), constant("RESUME_DOWNLOAD_S", 0.1), \
                    constant("IDLE_S", 0.1):
                c = T.checker(st, gh)
                await T.found(c)          # (found; the process ended before it was downloaded)
                st.config.updates.mode = "download"
                c = T.checker(st, gh)
                await c.start()
                await until(lambda: c.staged() is not None, "downloaded after the start")
                assert c.next_at > time.time() + 600, "without a scheduled check"
                await c.stop()
        asyncio.run(scenario())
    print("a release found before a restart is downloaded after it  OK")


def test_peer_source_retries():
    def waits(state, code, version):
        return {"state": state, "checked_at": time.time(), "source": {
            "kind": "peer", "where": "a"} if state != "failed" else None,
            "latest": {"version": version} if version else None, "verification": {},
            "sources": [], "problems": [{"code": code, "args": ["a", "b"]}]}

    async def scenario(tmp):
        st = T.make_state(tmp, mode="notify", sources=[UpdateSource("peer", node="a")])

        async def soon(c, result):
            await c._took(result, service.cache_from(c._data))
            return c.next_at < time.time() + service.PEER_RETRY_S + 5
        with T.installer(T.Fake()):
            c = T.checker(st, types.SimpleNamespace(url="http://127.0.0.1:9"))
            await c._load()
            got = [await soon(c, waits("failed", "peer-nothing", "")) for _ in range(12)]
            assert got == [True] * service.PEER_RETRIES + [False] * (12 - service.PEER_RETRIES), \
                got
            # a release found then is waited for afresh
            assert await soon(c, waits("available", "asset-missing", PATCH))
            await c.refresh(force=True)
        with T.installer(T.install.Unavailable()):
            c = T.checker(st, types.SimpleNamespace(url="http://127.0.0.1:9"))
            await c._load()
            await c.refresh(force=True)
            assert not await soon(c, waits("available", "asset-missing", PATCH)), \
                "no relay keeps a file for an installation that installs nothing by itself"
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(scenario(tmp))
    print("a cluster node without the release or the file: asked again soon a few times, "
          "then as planned  OK")


# ---------------------------------------------------------------------------- what is said
def test_syslog_once():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            alerts = []
            st = T.make_state(tmp, mode="notify")
            st.syslog = types.SimpleNamespace(
                emit_alert=lambda event, **kw: alerts.append(event))
            st.config.notifications.enabled = False
            st.notifier = Notifier(st)
            for _ in range(3):   # (restarts too)
                c = T.checker(st, gh)
                await c._load()
                await c.check()
                await c.check()
            assert alerts == ["update_available"], (len(alerts), "alerts of one release")
            # the event ticked later: its notification goes out at the next check
            st.config.notifications.enabled = True
            st.config.notifications.events = ["update_available"]
            await c.check()
            await c.check()
            assert st.notifier._queue.qsize() == 1, st.notifier._queue.qsize()
            gh.publish(MINOR)
            n = len(alerts)
            await c.check()
            assert len(alerts) == n + 1, "the next release"
        asyncio.run(scenario())
    print("the Syslog alert of a release goes out once, with the notifications off too  OK")


def test_english_log():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH, attest=False)

        async def scenario():
            token = i18n.set_language("tr")   # (the page of the admin who clicks)
            try:
                st = T.make_state(tmp, mode="notify", sources=[
                    UpdateSource("peer", node="plant-2"), UpdateSource()])
                c = T.checker(st, gh)
                await c.check_now()
                told = [x for x in st.lines if "is available" in x][0]
                sent = st.notifier.sent[0][2]
                kept = service.load_state(c.path)["result"]["sources"][0]["error"]
                here = service.recheck(c.result)["sources"][0]["error"]
            finally:
                i18n.reset(token)
            want = "GitHub has no attestation that the release workflow built"
            assert want in told and want in sent, told
            assert kept == "The cluster node plant-2 is asked by the running ser2netweb only.", \
                kept
            assert here != kept and "plant-2" in here, "a Turkish page says it in Turkish"
        asyncio.run(scenario())
    print("the log, the notification and the kept error of a check are English; a page says "
          "the error in its own language  OK")


# ---------------------------------------------------------------------------- beside a check
class Cluster:
    """A cluster with one older node that needs the Windows exe."""

    def __init__(self):
        self.cluster = types.SimpleNamespace(active=True)

    def all_targets(self):
        return [{"ip": "10.0.0.9", "port": 8080, "scheme": "http", "source": "manual"}]

    def peer_state(self, _target):
        return {"auth": "v2"}

    async def fetch_peer(self, _target, timeout=2.5):
        return {"id": "b1", "name": "B", "version": "3.3.0", "caps": [], "updates": {
            "mode": "download", "asset": "windows-x64", "installer": "windows-service"}}


def test_check_during_downloads():
    exe = "ser2netweb-windows-x64.exe"
    for word, what in ((T.wheel(PATCH), "this node's file"), (exe, "a file for a peer")):
        with tempfile.TemporaryDirectory() as tmp, SlowGitHub("/files/v" + PATCH + "/" + word) \
                as gh:
            gh.publish(PATCH)

            async def scenario(tmp=tmp, gh=gh, what=what, word=word):
                st = T.make_state(tmp, mode="download")
                if word == exe:
                    st.cluster = Cluster()
                with T.installer(T.Fake()):
                    c = T.checker(st, gh)
                    await c._load()
                    await c.check()
                    await until(gh.held.is_set, "the download began")
                    try:
                        out, asked = await asyncio.wait_for(c.check_now(), 10)
                    except asyncio.TimeoutError:
                        raise AssertionError(f"Check now waits for {what}") from None
                    assert asked and out["state"] == "available", out["state"]
                    assert not gh.go.is_set()
                    gh.go.set()
                    await c.wait_installing()
                    await c.wait_relaying()
                    assert c.staged()["version"] == PATCH, c.install_status()
                    data = service.load_state(c.path)
                    assert data["github"]["tag"] == f"v{PATCH}" and data["attested"], data
                    await c.stop()
            asyncio.run(scenario())
    print("Check now is answered while this node's file, or one for a peer, is downloaded  OK")


def test_newer_during_a_download():
    """What a check finds while a file is downloaded counts once that download ended: a
    newer release is fetched then, and the same one again when its download failed."""
    newer = PATCH.rsplit(".", 1)[0] + "." + str(int(PATCH.rsplit(".", 1)[1]) + 1)
    for release, broken in ((newer, False), (PATCH, True)):
        with tempfile.TemporaryDirectory() as tmp, \
                SlowGitHub(f"/files/v{PATCH}/{T.wheel(PATCH)}") as gh:
            files = gh.publish(PATCH)

            async def scenario(tmp=tmp, gh=gh, files=files, release=release, broken=broken):
                st = T.make_state(tmp, mode="download")
                with T.installer(T.Fake()), constant("RESUME_DOWNLOAD_S", 0.0):
                    c = T.checker(st, gh)
                    await c.start()
                    await until(lambda: c._loaded and c._fetch_at is None, "the loop runs")
                    await c.check()
                    await until(gh.held.is_set, "the download began")
                    if not broken:
                        gh.publish(release)
                    out, asked = await c.check_now()
                    assert asked and out["latest"]["version"] == release, out["latest"]
                    good = files[T.wheel(PATCH)]
                    if broken:   # (this download's bytes are not the manifest's)
                        gh.releases[f"v{PATCH}"]["files"] = {
                            **files, T.wheel(PATCH): b"x" * len(good)}
                        # (the right ones again the moment it ended: the next try comes
                        # at once, a look every now and then would be too late for it)
                        c._work.add_done_callback(
                            lambda _t: gh.releases[f"v{PATCH}"].update(files=files))
                    work = c._work
                    gh.go.set()
                    await until(work.done, "the first download ended")
                    await until(lambda: (c.staged() or {}).get("version") == release,
                                f"{release} is downloaded after the first one ended "
                                f"({'failed' if broken else 'staged'})", 8)
                    await c.stop()
            asyncio.run(scenario())
    print("a check during a download: what it found is downloaded once that one ended  OK")


def test_slow_check_for_a_node():
    """A cluster node's request does not wait for a slow check: the node that asked gives up
    after a few seconds, and would take this one for offline while it installs."""
    with tempfile.TemporaryDirectory() as tmp, SlowGitHub("releases/latest") as gh:
        gh.publish(PATCH)

        async def scenario():
            st = T.make_state(tmp, mode="notify", allow_peer_install=True)
            fake = T.Fake()
            ask = {"actor": "ayse", "node": "node-2", "ip": "10.0.0.9"}
            with T.installer(fake), constant("PEER_CHECK_WAIT_S", 0.2):
                c = T.checker(st, gh)

                async def install():
                    return await asyncio.wait_for(c.peer_install(
                        PATCH, rollout="0" * 16, force=False, **ask), 10)
                for _ in range(2):
                    e = await T.refused("busy", install(), "update check")
                    assert e.busy == [], e.busy
                assert (await c.peer_check(**ask))["state"] == "checking"
                gh.go.set()
                await until(lambda: c.offered() is not None, "the check went on by itself")
                assert len(gh.api_requests()) <= 2, gh.api_requests()   # (one check)
                await install()
                await c.wait_installing()
                assert len(fake.calls) == 1, c.install_status()
                await c.stop()
        asyncio.run(scenario())
    print("a cluster node that asks for an installation or a check while a slow check runs "
          "is answered (busy, checking); the check goes on  OK")


def test_slow_check_without_the_release():
    """A slow check that does not find the release: "busy" while it runs, then "not-found"
    with what it said, not one slow check after the other."""
    class Dead(FakeGitHub):
        def answer(self, h):
            time.sleep(0.5)
            h.send_response(503)
            h.send_header("Content-Length", "0")
            h.end_headers()
    with tempfile.TemporaryDirectory() as tmp, Dead() as gh:
        async def scenario():
            st = T.make_state(tmp, mode="notify", allow_peer_install=True)
            with T.installer(T.Fake()), constant("PEER_CHECK_WAIT_S", 0.1), \
                    constant("MANUAL_MIN_S", 0.2):
                c = T.checker(st, gh)

                def install():
                    return c.peer_install(PATCH, rollout="0" * 16, force=False, actor="ayse",
                                          node="node-2", ip="10.0.0.9")

                async def ended():
                    await until(lambda: c._asked_check.done(), "the check ended")
                    await asyncio.sleep(0.3)   # (longer than MANUAL_MIN_S)
                await T.refused("busy", install())
                await ended()
                n = len(gh.requests)
                await T.refused("not-found", install(), "check failed", "503")
                assert len(gh.requests) == n, "no other check for it"
                # said once: the next request (another rollout) has the sources asked again
                await T.refused("busy", install())
                await ended()
                # ... and so has one that comes long after the check
                with constant("ASKED_KEPT_S", 0.1):
                    await T.refused("busy", install())
                await c.stop()
        asyncio.run(scenario())
    print("a slow check that does not find the release a cluster node asks for: busy, then "
          "not-found with what it said  OK")


# ---------------------------------------------------------------------------- the window
def test_missed_windows():
    window = {**vars(T.W), "missed": "at-start"}
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            late = T.T0 + 8 * 3600        # (10:00; the window was at 02:00)
            # up for days in the mode download, switched to auto now: nothing was missed
            st, fake = T.make_state(tmp, mode="download", window=UpdateWindow(**window)), \
                T.Fake()
            with T.installer(fake):
                c = T.checker(st, gh, late)
                c.started_at = late - 3 * 86400
                await T.found(c)
                st.config.updates.mode = "auto"
                await c._auto()
                await c.wait_installing()
                a = T.auto(c)
                assert not fake.calls and a["state"] == "waiting-window" and \
                    a["window"]["catching_up"] is False, (a["state"], "after the mode")
                # ... the window moved to one that has passed today
                c._data["auto"] = {"seen": T.T0}
                st.config.updates.window = UpdateWindow(**{**window, "start": "06:00"})
                await c._auto()
                await c.wait_installing()
                assert not fake.calls and T.auto(c)["state"] == "waiting-window", \
                    (T.auto(c)["state"], "after the window moved")
                # the computer slept through a window: it catches up
                st.config.updates.window = UpdateWindow(**window)
                c._data["auto"] = {"seen": T.T0}
                c._note_awake()
                c.clock.t = T.T1 + 5 * 3600
                c._note_awake()
                assert await c._auto() == c.clock.t + policy.CATCH_UP_DELAY_S, T.auto(c)
                await c.stop()
            # switched on four minutes before the window's end: too late for it, so missed
            st, fake = T.make_state(tmp, window=UpdateWindow(**window)), T.Fake()
            with T.installer(fake):
                c = T.checker(st, gh, T.T0 + 3600 - 240)
                c.started_at = c.clock.t
                await T.found(c)
                c._data["auto"] = {"seen": T.T0 - 86400}
                await c._auto()
                assert not fake.calls
                c.clock.t += policy.CATCH_UP_DELAY_S + 1
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1, (T.auto(c)["state"], "switched on at its end")
                await c.stop()
        asyncio.run(scenario())
    print("missed windows: not after a change of the mode or of the window; after a sleep, "
          "and when switched on in its last minutes  OK")


def main():
    test_failed_check_keeps_the_release()
    test_settings_changed()
    test_approval_scope()
    test_clock_ahead()
    test_download_goes_on()
    test_peer_source_retries()
    test_syslog_once()
    test_english_log()
    test_check_during_downloads()
    test_newer_during_a_download()
    test_slow_check_for_a_node()
    test_slow_check_without_the_release()
    test_missed_windows()
    print("\nPASS: the update checker from one check to the next")


if __name__ == "__main__":
    main()
