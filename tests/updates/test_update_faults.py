"""The update checker (ser2netweb/updates/service.py) when something goes wrong around it: a
bug, a file that can't be written, an installer that can't tell, another process that acts
in the middle, a restart in between. A stand-in for GitHub on 127.0.0.1
(tests/_fake_github.py), installers that only note what they are asked and temporary
folders: the real GitHub is never asked, nothing is installed or restarted.

  * a kept result for this version or an older one is "current" again; GitHub's rate limit
    puts the next check after its end when GitHub is the only source (not with another
    source); a check whose code fails is a failed check that says why;
  * update-state.json that can't be written: said once (again after it worked in
    between); the check goes on;
  * the checker's loop: a failure of a check (here: a notifier that fails) is logged and
    the next check planned a whole interval later; a failure of the mode auto's pass is
    logged and the checks go on; the mode auto's next decision shortens the sleep; off and
    on again plans the next check anew;
  * installers: one whose available() fails is "unavailable" with the reason; the Linux
    binary's installer in a build without linux.py trusts nothing that is listed; a
    backup that fails ends the installation before the hand-over (nothing handed over);
    what an installer notes is logged (its warnings as warnings); another process that
    hands over an update during the download: nothing is handed over a second time; a
    stop during the download ends it (no .part, the lock free, nothing staged);
  * after a restart: Install before any check stages and hands over what the state file
    says was found; a staged release of another version is not the one offered (and goes
    when the one offered is staged); an unverified release staged before is installed
    with its approval when the source is gone meanwhile; the mode download fetches
    nothing while another version's update is under way;
  * a release refused by a later check is no longer relayed;
  * an update handed over by another process: what runs here that can't be read ends the
    snapshot task with a warning; a pending.json replaced meanwhile is not written; the
    follow loop survives a failure and adopts the next one;
  * the new version's check of itself: a check that fails is a failed update (result.json
    says why); a result.json that can't be written is said; a pip update's start that
    can't be counted is said, and with no pip installation to go back with the update
    fails with the command to run by hand; a start while another process holds the
    update lock leaves the staged files alone;
  * the relay after a restart: what was relayed before goes on from the source it came
    from (not from one no longer listed); a relay folder that can't be written is said
    once; the relay's log lines are said once, the memory of them bounded.

Run: python3 tests/updates/test_update_faults.py
"""
import asyncio
import contextlib
import errno
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import ser2netweb

# an update goes to X.Y.Z only: a pre-release (X.Y.Z-rc.N) runs these tests as the release it leads to
ser2netweb.__version__ = ser2netweb.__version__.split("-")[0]
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, layout
from ser2netweb.config import AppConfig, UpdateSettings, UpdateSource, UpdateWindow
from ser2netweb.updates import MANIFEST, SUMS, howto, install, policy, relay, service, stage
from ser2netweb.updates.check import Cache
from ser2netweb.updates.install import pip as pipmod
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"
OLDER = "3.0.0"
NODE = "a1b2c3d4e5f60718"
W = UpdateWindow(start="02:00", length_min=60)
T0 = policy.next_window(W, time.time()).start          # a window's start, still to come
OUTSIDE = T0 - 3600

# These tests' installation is a pip environment, whatever runs them: the file a release
# has for it is the wheel. (A kind that is given stays as given.)
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


def wheel(version: str) -> str:
    return f"ser2netweb-{version}-py3-none-any.whl"


class Fake(install.Installer):
    """An installer that notes what it is asked; `notes`: what it says it did (pip's
    installer notes the way back)."""

    def __init__(self, kind=install.WINDOWS_SERVICE, restarts=True, notes=None):
        super().__init__(kind=kind, restarts=restarts)
        self.calls: list = []
        self._notes = list(notes or [])

    def available(self):
        return True, ""

    def begin(self, data_dir, request):
        assert install.read_pending(data_dir)["id"] == request["id"]
        self.calls.append(request)
        self.notes = self._notes


class Broken(install.Installer):
    def __init__(self):
        super().__init__(kind=install.LINUX_SYSTEMD, restarts=True)

    def available(self):
        raise RuntimeError("the unit file can't be read")


@contextlib.contextmanager
def installer(fake):
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


@contextlib.contextmanager
def patched(obj, name, value):
    kept = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, kept)


class Notifier:
    def __init__(self):
        self.sent: list = []
        self.fail = 0   # the next `fail` emits raise

    def emit(self, event, key, mapping, detail="", **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("the notifier is down")
        self.sent.append((event, key, detail))
        return True


class HookedGitHub(FakeGitHub):
    """The GitHub stand-in, with a hook before a release file is served (`before_file`) and
    a file that is served half, then held until `go` is set (`stall`: its name)."""

    def __init__(self):
        super().__init__()
        self.before_file = None
        self.stall = ""
        self.serving = threading.Event()
        self.go = threading.Event()

    def answer(self, h):
        path = urllib.parse.unquote(urllib.parse.urlsplit(h.path).path)
        if path.startswith("/files/"):
            tag, _sep, name = path[len("/files/"):].partition("/")
            if self.before_file is not None:
                self.before_file(name)
            if self.stall and name == self.stall:
                data = self.releases[tag]["files"][name]
                h.send_response(200)
                h.send_header("Content-Type", "application/octet-stream")
                h.send_header("Content-Length", str(len(data)))
                h.end_headers()
                h.wfile.write(data[:len(data) // 2])
                h.wfile.flush()
                self.serving.set()
                self.go.wait(30)
                h.wfile.write(data[len(data) // 2:])
                return None
        return super().answer(h)

    def __exit__(self, *exc):
        self.go.set()
        super().__exit__(*exc)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make_state(tmp, **updates):
    cfg = AppConfig()
    cfg.instance_id = NODE
    cfg.updates = UpdateSettings(**updates)
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, service_name="", notifier=Notifier())
    st.lines, st.audits, st.backups = [], [], []
    st.log = st.lines.append
    st.audit = lambda ip, action, detail="", user="": st.audits.append((ip, action, detail, user))
    st.store = types.SimpleNamespace(backup_current=lambda **_kw: st.backups.append(1) or "")
    return st


def checker(st, gh=None):
    c = service.UpdateChecker(st)
    if gh is not None:
        c.api = c.site = gh.url
    return c


async def until(cond, timeout=15.0, what="it"):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what() if callable(what) else what}")
        await asyncio.sleep(0.02)


def said(st, *words):
    return [line for line in st.lines if all(w in line for w in words)]


def write_pending(data_dir, *, frm, to, kind, snapshot=None, starts=None):
    os.makedirs(install.updates_dir(data_dir), exist_ok=True)
    request = install.new_request(to, {"key": "wheel", "name": wheel(to), "sha256": "a" * 64,
                                       "size": 1}, "admin", running=frm)
    pending = install.new_pending(request, kind, snapshot or {})
    if starts is not None:
        pending["starts"] = starts
    install.write_json(install.file_path(data_dir, install.PENDING_FILE), pending)
    install.write_json(install.file_path(data_dir, install.REQUEST_FILE), request)
    return pending


def staged_versions(data_dir):
    folder = os.path.join(install.updates_dir(data_dir), install.STAGED_DIR)
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


# ---------------------------------------------------------------------------- the check
def test_results_and_plan():
    old = {"state": "available", "latest": {"version": OLDER, "kind": "minor"},
           "problems": [{"code": "attestation-unknown", "args": ["x"]}]}
    r = service.recheck(old)
    assert r["state"] == "current" and r["problems"] == [] and r["latest"]["kind"] is None, r
    assert service.recheck(dict(old, state="rejected"))["state"] == "current"
    newer = dict(old, latest={"version": PATCH}, state="unverified")
    assert service.recheck(newer)["state"] == "unverified"
    assert service.recheck(newer)["latest"]["kind"] == "patch"
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        until_s = time.time() + 6 * 3600   # (GitHub's reset; a day at most is taken)
        gh.rate_limited_until = until_s

        async def scenario():
            # GitHub alone: the next check after the end of its rate limit
            c = checker(make_state(tmp, check_every_h=1), gh)
            r = await c.check()
            assert r["state"] == "failed" and r["problems"][0]["code"] == "rate-limited", r
            assert c.next_at >= int(until_s), (c.next_at, until_s)
            # with a folder as well: an hour or so
            folder = os.path.join(tmp, "empty")
            os.makedirs(folder)
            c = checker(make_state(tmp, check_every_h=1,
                                   sources=[UpdateSource(), UpdateSource("folder", path=folder)]),
                        gh)
            await c.check()
            assert time.time() + 3000 < c.next_at < time.time() + 3 * 3600, c.next_at
            # the check's own code fails: a failed check that says why
            st = make_state(tmp)
            c = checker(st, gh)

            def bug(*_a, **_kw):
                raise KeyError("sources")
            with patched(service._check, "run_check", bug):
                r = await c.check()
            assert r["state"] == "failed" and r["problems"] == [
                {"code": "source-failed", "args": ["ser2netweb", "KeyError: 'sources'"]}], r
            status = c.status()
            assert status["state"] == "failed" and status["problems"][0]["text"] == \
                "ser2netweb: KeyError: 'sources'", status
            assert said(st, "no update source answered", "KeyError"), st.lines
            assert c.next_at > time.time() + 3600
        asyncio.run(scenario())
    print("a kept result for this version or an older one is current; GitHub's rate limit "
          "puts the next check after it (GitHub alone); a check whose code fails says why  OK")


def test_state_file_unwritable():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        st = make_state(tmp)

        async def scenario():
            c = checker(st, gh)
            os.makedirs(os.path.join(c.path, "in-the-way"))
            await c.check()
            await c.check()
            lines = said(st, "update-state.json could not be written")
            assert len(lines) == 1 and "the next check may come early" in lines[0], st.lines
            assert c.status()["state"] == "available", "the check goes on"
            shutil.rmtree(c.path)
            await c.check()
            assert service.load_state(c.path)["result"]["state"] == "available"
            os.remove(c.path)
            os.makedirs(os.path.join(c.path, "in-the-way"))
            await c.check()
            assert len(said(st, "update-state.json could not be written")) == 2, \
                "said again after it worked in between"
        asyncio.run(scenario())
    print("update-state.json that can't be written: said once, again after it worked in "
          "between; the check goes on  OK")


# ---------------------------------------------------------------------------- the loop
def test_loop():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh, \
            patched(service, "FIRST_DELAY_S", (0.0, 0.0)):
        gh.publish(PATCH)
        st = make_state(tmp, mode="auto", window=UpdateWindow(**vars(W)))
        st.notifier.fail = 1

        async def scenario():
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                c.clock = Clock(OUTSIDE)
                c.started_at = OUTSIDE - 86400.0
                h = st.config.updates.check_every_h * 3600.0
                task = asyncio.ensure_future(c._loop())
                try:
                    # the first check (due at once) fails: logged, the next one an interval on
                    await until(lambda: said(st, "updates: check failed: RuntimeError: the "
                                                 "notifier is down"), what=lambda: st.lines)
                    await until(lambda: c._wake is not None, what="the loop's sleep")
                    assert time.time() + h - 60 < c.next_at <= time.time() + h, c.next_at
                    assert c.result == {} and "result" not in service.load_state(c.path), \
                        "what the failed check found is not kept"
                    # the release found and downloaded (Check now)
                    await c.check()
                    await c.wait_installing()
                    assert c.staged()["version"] == PATCH
                    # the mode auto's pass fails once: logged, the loop goes on
                    real = c._auto
                    calls = []

                    async def auto_once():
                        calls.append(1)
                        if len(calls) == 1:
                            raise ValueError("a bug in the mode auto")
                        return await real()
                    c._auto = auto_once
                    c.settings_changed()
                    await until(lambda: said(st, "WARNING: updates: auto: ValueError: a bug in "
                                                 "the mode auto"), what=lambda: st.lines)
                    c.settings_changed()
                    await until(lambda: said(st, "updates: auto: waiting-window"),
                                what=lambda: st.lines)
                    a = c.auto_status()
                    assert a["state"] == "waiting-window" and a["next_try_at"] > OUTSIDE, a
                    assert not fake.calls, "outside the window"
                    # off, then on again: the next check is planned anew
                    st.config.updates.mode = "off"
                    c.settings_changed()
                    await until(lambda: c.next_at is None, what="off")
                    st.config.updates.mode = "auto"
                    c.settings_changed()
                    await until(lambda: c.next_at is not None, what="planned again")
                    checked = c.result["checked_at"]
                    assert checked + h <= c.next_at <= checked + h + 3600, (c.next_at, checked)
                    assert len(calls) >= 3
                finally:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    await c.stop()
        asyncio.run(scenario())
    print("the loop: a failed check is logged and the next one planned an interval on; a "
          "failed pass of the mode auto is logged and the checks go on; off and on again "
          "plans the next check anew  OK")


# ---------------------------------------------------------------------------- installers
def test_installer_faults():
    with tempfile.TemporaryDirectory() as tmp, HookedGitHub() as gh:
        gh.publish(MINOR)

        async def scenario():
            # available() fails: unavailable, with the reason
            st = make_state(tmp)
            with installer(Broken()):
                c = checker(st, gh)
                await c.check()
                await c.refresh(force=True)
                s = c.install_status(public=False)
                assert s["available"] is False and s["why"] == \
                    "RuntimeError: the unit file can't be read" and s["kind"] == "", s
                try:
                    await c.install(MINOR, by="admin")
                except service.InstallRefused as e:
                    assert e.code == "not-installable" and "unit file" in str(e)
                else:
                    raise AssertionError("installed")
            # the Linux binary's installer in a build without linux.py: nothing listed
            name = "ser2netweb.updates.install.linux"
            had = getattr(install, "linux", None)
            kept_module = sys.modules.get(name)
            sys.modules[name] = None
            if had is not None:
                del install.linux
            try:
                with installer(Fake(kind=install.LINUX_SYSTEMD)):
                    c = checker(make_state(tmp), gh)
                    await c.refresh(force=True)
                    assert c.trusted is None and c.install_status()["available"] is True
                    assert c.installer.kind == install.LINUX_SYSTEMD
            finally:
                if kept_module is not None:
                    sys.modules[name] = kept_module
                else:
                    sys.modules.pop(name, None)
                if had is not None:
                    install.linux = had
            # the backup of config.json fails: nothing is handed over
            st = make_state(tmp)

            def full(**_kw):
                raise RuntimeError("the backups folder is full")
            st.store = types.SimpleNamespace(backup_current=full)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                s = c.install_status()
                assert s["state"] == "failed" and s["detail"] == \
                    "RuntimeError: the backups folder is full", s
                assert not fake.calls and install.read_pending(tmp) is None
                assert said(st, f"ser2netweb {MINOR} was not installed: RuntimeError")
                assert c.failed_before(MINOR) is None, "nothing was handed over"
            # what the installer notes is logged, its warnings as warnings
            st = make_state(tmp)
            fake = Fake(kind=install.PIP, restarts=False, notes=[
                "the version before is kept as a wheel",
                "WARNING: the copy of the version before is incomplete"])
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                rid = fake.calls[0]["id"]
                assert f"updates: request {rid}: the version before is kept as a wheel" \
                    in st.lines, st.lines
                assert f"WARNING: updates: request {rid}: the copy of the version before is " \
                    "incomplete" in st.lines, st.lines
                assert c.install_status()["state"] == "waiting-restart"
            install.clean_up(tmp)
            stage.remove_staged(tmp)
            # another process hands over an update while this one downloads: nothing is
            # handed over a second time
            st = make_state(tmp)
            fake = Fake()
            other: list = []

            def meanwhile(name):
                if name == wheel(MINOR) and not other:
                    other.append(write_pending(tmp, frm=OLDER, to=MAJOR, kind=install.PIP))
            gh.before_file = meanwhile
            try:
                with installer(fake):
                    c = checker(st, gh)
                    await c.check()
                    await c.install(MINOR, by="admin")
                    await c.wait_installing()
            finally:
                gh.before_file = None
            s = c.install_status()
            assert s["state"] == "failed" and s["detail"] == \
                f"an update to {MAJOR} is under way", s
            assert not fake.calls and install.read_pending(tmp)["id"] == other[0]["id"]
            install.clean_up(tmp)
            stage.remove_staged(tmp)
            # a stop during the download ends it
            st = make_state(tmp)
            fake = Fake()
            gh.stall = wheel(MINOR)
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                await c.install(MINOR, by="admin")
                await until(gh.serving.is_set, what="the download")
                assert c.install_status()["state"] == "downloading"
                await c.stop()
                gh.go.set()
                folder = install.staged_dir(tmp, MINOR)

                def ended():
                    if os.path.exists(os.path.join(folder, wheel(MINOR) + ".part")):
                        return False
                    try:
                        with install.locked(tmp):
                            return True
                    except install.InstallError:
                        return False
                await until(ended, what="the download's end")
                assert stage.read_staged(tmp) is None and not fake.calls
                assert not os.path.exists(os.path.join(folder, wheel(MINOR)))
            gh.stall = ""
        asyncio.run(scenario())
    print("installers: available() that fails; no linux.py in the build; a backup that "
          "fails; the installer's notes; another process's hand-over during the download; "
          "a stop during the download  OK")


# ---------------------------------------------------------------------------- restarts
def test_after_a_restart():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        data_dir = os.path.join(tmp, "data")
        gh.publish(PATCH)
        stage.stage(data_dir, UpdateSettings(), __version__, "wheel", Cache(), api=gh.url,
                    site=gh.url)
        gh.publish(MINOR)

        async def scenario():
            fake = Fake()
            with installer(fake):
                first = checker(make_state(data_dir), gh)
                await first.check()
                assert first.offered()["latest"]["version"] == MINOR
                # the restart: Install before any check
                st = make_state(data_dir)
                c = checker(st, gh)
                await c.refresh(force=True)
                s = c.install_status()
                assert c.staged()["version"] == PATCH and s["staged"] is None and \
                    s["state"] == "idle", s
                await c.install(MINOR, by="admin")
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["version"] == MINOR
                assert fake.calls[0]["asset"]["name"] == wheel(MINOR)
                assert staged_versions(data_dir) == [MINOR], "the other one goes"
                await c.stop()
        asyncio.run(scenario())

    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # an unverified release staged before; its folder is gone meanwhile
        data_dir = os.path.join(tmp, "data")
        share = os.path.join(tmp, "share")
        os.makedirs(share)
        files, manifest, sums = release_files(MINOR)
        for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
            with open(os.path.join(share, name), "wb") as fh:
                fh.write(data)
        gh.down = True
        settings = dict(sources=[UpdateSource("folder", path=share)])
        staged, result = stage.stage(data_dir, UpdateSettings(**settings), __version__, "wheel",
                                     Cache(), api=gh.url, site=gh.url)
        assert staged["state"] == "unverified" and result["state"] == "unverified"

        async def scenario2():
            fake = Fake()
            st = make_state(data_dir, **settings)
            with installer(fake):
                c = checker(st, gh)
                await c.check()
                assert c.offered()["state"] == "unverified"
                shutil.rmtree(share)
                await c.install(MINOR, by="Ayşe", approve_unverified=True)
                await c.wait_installing()
                assert len(fake.calls) == 1, c.install_status()
                assert stage.read_staged(data_dir)["approved_by"] == "Ayşe"
                assert said(st, "no update source answered"), "the staging's check said so"
                await c.stop()
        asyncio.run(scenario2())

    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        # the mode download fetches nothing while another version's update is under way
        gh.publish(MINOR)
        write_pending(tmp, frm=OLDER, to=PATCH, kind=install.PIP)

        async def scenario3():
            st = make_state(tmp, mode="download")
            with installer(Fake()):
                c = checker(st, gh)
                await c.check()
                await c.wait_installing()
                assert c.install_status()["state"] == "idle" and c.staged() is None
                assert not any(wheel(MINOR) in p for _m, p, _h in gh.requests)
                assert not said(st, "is downloaded and verified")
                await c.stop()
        asyncio.run(scenario3())
    print("after a restart: Install before any check; a staged release of another version "
          "is not the one offered, and goes; an unverified release staged before is "
          "installed with its approval when its source is gone; the mode download waits "
          "for another version's update  OK")


def test_refused_not_relayed():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        every = gh.publish(MINOR)

        async def scenario():
            c = checker(make_state(tmp), gh)
            await c.check()
            assert c._relay_from is not None and \
                c._relay_from[1].manifest.version == MINOR
            gh.releases[f"v{MINOR}"]["files"][wheel(MINOR)] = b"x" * len(every[wheel(MINOR)])
            r = await c.check()
            assert r["state"] == "rejected" and "digest-differs" in [
                p["code"] for p in r["problems"]], r
            assert c._relay_from is None
            assert relay.kept(tmp) is None
        asyncio.run(scenario())
    print("a release a later check refuses is no longer relayed  OK")


# ---------------------------------------------------------------------------- hand-overs
def test_handed_over():
    with tempfile.TemporaryDirectory() as tmp:
        async def scenario():
            # what runs here can't be read: the snapshot task ends with a warning
            pending = write_pending(tmp, frm=__version__, to=PATCH, kind=install.PIP)
            st = make_state(tmp)

            def unreadable():
                raise RuntimeError("the supervisor is restarting")
            st.supervisor = types.SimpleNamespace(all_status=unreadable)
            with installer(Fake(kind=install.PIP, restarts=False)):
                c = checker(st)
                await c.refresh(force=True)
                assert c.install_status()["state"] == "waiting-restart"
                await until(lambda: said(st, "WARNING: updates: update-snapshot stopped: "
                                             "RuntimeError: the supervisor is restarting"),
                            what=lambda: st.lines)
                assert install.read_pending(tmp)["snapshot"] == {"mappings": [],
                                                                 "can_buses": []}
                assert said(st, f"request {pending['id']}", "handed over by another process")
            # pending.json replaced before the snapshot is written: not written
            pending = write_pending(tmp, frm=__version__, to=PATCH, kind=install.PIP)
            st = make_state(tmp)
            st.supervisor = types.SimpleNamespace(all_status=lambda: {"m1": {"state": "running"}})
            with installer(Fake(kind=install.PIP, restarts=False)):
                c = checker(st)
                await c.refresh(force=True)   # (adopted: the snapshot task is to run)
                newer_one = write_pending(tmp, frm=__version__, to=PATCH, kind=install.PIP)
                await until(lambda: not c._after, what="the snapshot task")
                now = install.read_pending(tmp)
                assert now["id"] == newer_one["id"] and now["snapshot"]["mappings"] == [], now
                assert not said(st, "noted in pending.json")
            # the follow loop survives a failure and adopts the next one
            install.clean_up(tmp)
            st = make_state(tmp)
            with installer(Fake(kind=install.PIP, restarts=False)), \
                    patched(service, "FOLLOW_S", 0.02):
                c = checker(st)
                task = asyncio.ensure_future(c._follow_loop())
                real = install.read_pending
                failed = []

                def broken(data_dir):
                    if not failed:
                        failed.append(1)
                        raise PermissionError(errno.EACCES, "Permission denied")
                    return real(data_dir)
                try:
                    with patched(install, "read_pending", broken):
                        write_pending(tmp, frm=__version__, to=PATCH, kind=install.PIP)
                        await until(lambda: said(st, "pending.json could not be followed: "
                                                     "PermissionError"), what=lambda: st.lines)
                        assert c.install_status()["state"] == "idle"
                        p = write_pending(tmp, frm=__version__, to=PATCH, kind=install.PIP)
                        await until(lambda: c.install_status()["state"] == "waiting-restart",
                                    what=lambda: st.lines)
                        assert said(st, f"request {p['id']}", "handed over by another process")
                finally:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    await c.stop()
        asyncio.run(scenario())
    print("an update another process handed over: a snapshot that can't be read ends its "
          "task with a warning; a pending.json replaced meanwhile is not written; the "
          "follow loop survives a failure and adopts the next one  OK")


# ---------------------------------------------------------------------------- the new version
def test_check_of_itself():
    with tempfile.TemporaryDirectory() as tmp:
        async def scenario():
            # the check of itself fails: a failed update, result.json says why
            pending = write_pending(tmp, frm=OLDER, to=__version__, kind=install.WINDOWS_EXE,
                                    snapshot={"mappings": ["m1"]})
            st = make_state(tmp, mode="off")

            def unreadable():
                raise RuntimeError("the supervisor is gone")
            st.supervisor = types.SimpleNamespace(all_status=unreadable)
            c = checker(st)
            await c.start()
            await until(lambda: c.install_status()["state"] == "failed", what=lambda: st.lines)
            await until(lambda: install.read_pending(tmp) is None, what="the clean-up")
            s = c.install_status()
            assert s["detail"] == "the check of itself failed (RuntimeError: the supervisor is " \
                                  "gone)", s
            assert s["last"]["state"] == "failed" and s["last"]["version"] == __version__
            assert any(a[1] == "update_failed" and pending["id"] in a[2] for a in st.audits)
            await c.stop()
            # result.json can't be written: said; the update is reported as it went
            pending = write_pending(tmp, frm=OLDER, to=__version__, kind=install.WINDOWS_EXE)
            blocked = install.file_path(tmp, install.RESULT_FILE)
            os.makedirs(os.path.join(blocked, "in-the-way"))
            st = make_state(tmp, mode="off")
            c = checker(st)
            await c.start()
            await until(lambda: c.install_status()["state"] == "installed",
                        what=lambda: st.lines)
            assert said(st, f"WARNING: updates: request {pending['id']}: result.json could not "
                            "be written", "will take the update for failed"), st.lines
            assert any(a[1] == "update_installed" for a in st.audits)
            await c.stop()
            shutil.rmtree(blocked)
            install.clean_up(tmp)
        asyncio.run(scenario())

    with tempfile.TemporaryDirectory() as tmp:
        async def scenario2():
            # a pip update's start that can't be counted; no pip installation to go back with
            pending = write_pending(tmp, frm=OLDER, to=__version__, kind=install.PIP,
                                    starts=pipmod.STARTS_MAX - 1)
            st = make_state(tmp, mode="off")
            real = install.write_json

            def read_only(path, data, **kw):
                if os.path.basename(path) == install.PENDING_FILE:
                    raise OSError(errno.EROFS, "Read-only file system")
                return real(path, data, **kw)
            kept_socket = os.environ.pop("NOTIFY_SOCKET", None)
            try:
                with installer(Fake()), patched(install, "write_json", read_only):
                    c = checker(st)
                    await c.before_start()
            finally:
                if kept_socket is not None:
                    os.environ["NOTIFY_SOCKET"] = kept_socket
            assert said(st, f"updates: request {pending['id']}: this start could not be counted "
                            "in pending.json (Read-only file system)"), st.lines
            s = c.install_status()
            assert s["state"] == "failed" and "could not be installed again (this is not the " \
                "pip installation it was): by hand, " in s["detail"], s
            assert s["detail"].startswith(f"{__version__} was started {pipmod.STARTS_MAX - 1} "
                                          "times before"), s["detail"]
            last = service.load_state(c.path)["last"]
            assert last["state"] == "failed" and last["id"] == pending["id"]
            assert any(a[1] == "update_failed" for a in st.audits)
            assert install.read_pending(tmp) is None, "the update's files are removed"
            # a start while another process holds the update lock: the staged files stay
            old = install.staged_dir(tmp, OLDER)
            os.makedirs(old)
            with open(os.path.join(old, "leftover.bin"), "wb") as fh:
                fh.write(b"x")
            with install.locked(tmp):
                c = checker(make_state(tmp, mode="off"))
                await c.start()
                await c.stop()
                assert os.path.isfile(os.path.join(old, "leftover.bin")), "not touched"
            c = checker(make_state(tmp, mode="off"))
            await c.start()
            await c.stop()
            assert not os.path.exists(old), "tidied once the lock is free"
        asyncio.run(scenario2())
    print("the new version: a check of itself that fails; result.json that can't be written; "
          "a pip start that can't be counted, with no pip installation to go back with; a "
          "start while the update lock is held leaves the staged files  OK")


# ---------------------------------------------------------------------------- the relay
class Cluster:
    """The LAN cluster as the checker and the relay see it: one node that runs an older
    version and needs the Linux binary."""

    def __init__(self):
        self.cluster = types.SimpleNamespace(active=True)
        self.target = {"ip": "10.0.0.9", "port": 8080, "scheme": "http", "source": "manual"}

    def all_targets(self):
        return [self.target]

    async def fetch_peer(self, target, timeout=2.5):
        return {"id": "b2", "name": "plant-2", "version": OLDER, "caps": [],
                "updates": {"mode": "download", "asset": "linux-x64",
                            "installer": "linux-systemd"}}

    def peer_state(self, target):
        return {"auth": "v2"}


def test_relay_after_restart():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        every = gh.publish(MINOR)
        binary = "ser2netweb-linux-x64"

        async def scenario():
            st = make_state(tmp, mode="download")
            st.cluster = Cluster()
            with installer(Fake()):
                c = checker(st, gh)
                await c.check()
                await c.wait_installing()
                await c.wait_relaying()
                k = relay.kept(tmp)
                assert k is not None and set(k.files) == {binary}, k
                # the restart: what was relayed goes on, nothing fetched again
                st2 = make_state(tmp, mode="download")
                st2.cluster = st.cluster
                again = checker(st2, gh)
                n = len(gh.requests)
                again._relay_found(0.0)
                await again.wait_relaying()
                assert not [p for _m, p, _h in gh.requests[n:] if binary in p], gh.requests[n:]
                assert set(relay.kept(tmp).files) == {binary}
                assert not said(st2, "not relayed"), st2.lines
                # a source no longer listed: nothing is done with it
                st2.config.updates.sources = [UpdateSource("url", url="http://127.0.0.1:9/x")]
                n = len(gh.requests)
                again._relay_found(0.0)
                await again.wait_relaying()
                assert gh.requests[n:] == [] and relay.kept(tmp) is not None
                # the relay's folder can't be written: said once
                folder = relay.relay_dir(tmp, MINOR)
                shutil.rmtree(folder)
                with open(folder, "wb") as fh:
                    fh.write(b"not a folder")
                for _ in range(2):
                    c._relay_found(0.0)
                    await c.wait_relaying()
                lines = said(st, f"updates: relay: ser2netweb {MINOR} is not relayed to other "
                                 "cluster nodes:")
                assert len(lines) == 1, st.lines
                assert len(every[binary]) == 2048
                await c.stop()
                await again.stop()
            # the relay's lines: each said once, the memory of them bounded
            st3 = make_state(tmp)
            c3 = checker(st3)
            for i in range(service.SAID_KEPT):
                c3._say_once(f"line {i}")
            c3._say_once("line 0")
            assert len(st3.lines) == service.SAID_KEPT
            c3._say_once(f"line {service.SAID_KEPT}")
            c3._say_once("line 0")
            assert st3.lines[-2:] == [f"line {service.SAID_KEPT}", "line 0"], st3.lines[-3:]
        asyncio.run(scenario())
    print("the relay after a restart: goes on from the source it came from (not from one no "
          "longer listed); a folder that can't be written is said once; its lines are said "
          "once, the memory of them bounded  OK")


def main():
    test_results_and_plan()
    test_state_file_unwritable()
    test_loop()
    test_installer_faults()
    test_after_a_restart()
    test_refused_not_relayed()
    test_handed_over()
    test_check_of_itself()
    test_relay_after_restart()
    print("\nPASS: the update checker when something goes wrong")


if __name__ == "__main__":
    main()
