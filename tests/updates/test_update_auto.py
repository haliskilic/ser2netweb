"""The mode auto (ser2netweb/updates/service.py with policy.py): what installs by itself,
in the maintenance window, what waits for an admin's approval, a cluster node's request
(a fleet rollout); with a stand-in for GitHub on 127.0.0.1, installers that only note
what they are asked and a clock the test sets (the window is never slept through).

  * a patch release this node verified itself installs inside the window (after this
    node's spread), never outside it; the window this node's loop ran in is kept;
  * something that runs (busy) is waited for, tried again every five minutes, and given up
    at the window's end (the next window then);
  * a minor release waits for an admin's approval: approved through the REST API it is
    installed at the next window, by "auto (approved by ...)"; withdrawn, it is not; the
    audit log has update_approve / update_unapprove;
  * a patch release that rests on a cluster relay's vouch, an unverified one: approval
    needed (an approved unverified release is installed with the approval kept in
    staged.json); a version that failed before, an installation that does not restart by
    itself (pip, a binary run by hand: "ready to install"), the Linux binary whose root
    does not trust the source: manual;
  * missed "at-start": a node that was off during its window catches up ten minutes after
    its start; one automatic attempt per version and window;
  * peer_install(): its refusals in their order (not allowed, off, not found after one
    check, not installable, failed before, not verified by this node) and the accepted
    case (verified_only, who asked, the audit lines); summary()'s keys for a rollout;
  * the approve route: 400 / 403 / 409 (updates_off, not_auto, not_found, not_needed),
    200 with `install.auto`; both in openapi.json;
  * the pages: why a release waits for an approval, Approve for the window, Withdraw, in
    Settings -> Updates and the dashboard's banner; the form's mode Automatic, missed window
    and allow_peer_install.

Run: python3 tests/updates/test_update_auto.py
"""
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, layout
from ser2netweb.config import AppConfig, UpdateSettings, UpdateSource, UpdateWindow
from ser2netweb.updates import MANIFEST, SUMS, howto, install, policy, service, stage
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth

V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
NODE = "a1b2c3d4e5f60718"
PW = "update-auto-pass-1"
TOKENS = {role: f"s2n_{role}_token_for_the_auto_tests"
          for role in ("viewer", "operator", "admin")}
W = UpdateWindow(start="02:00", length_min=60)
T0 = policy.next_window(W, time.time()).start          # a window's start, still to come
SPREAD = policy.spread_s(NODE, W)
INSIDE = T0 + SPREAD + 5
OUTSIDE = T0 - 3600
T1 = policy.next_window(W, T0 + 3600).start            # the window after it

# These tests' installation is a pip environment, whatever runs them: the file a release
# has for it is the wheel (the installer is the test's: installer()).
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


def wheel(version):
    return f"ser2netweb-{version}-py3-none-any.whl"


class Fake(install.Installer):
    """An installer that notes what it is asked (begin(): request.json is written)."""

    def __init__(self, kind=install.WINDOWS_SERVICE, restarts=True, ok=True, why=""):
        super().__init__(kind=kind, restarts=restarts)
        self.ok, self.why = ok, why
        self.calls: list = []

    def available(self):
        return self.ok, "" if self.ok else self.why

    def begin(self, data_dir, request):
        assert install.read_pending(data_dir)["id"] == request["id"]
        self.calls.append(request)


@contextlib.contextmanager
def installer(fake):
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Notifier:
    def __init__(self):
        self.sent: list = []

    def emit(self, event, key, mapping, detail="", **kw):
        self.sent.append((event, key, detail))
        return True


def make_state(tmp, **updates):
    cfg = AppConfig()
    cfg.instance_id = NODE
    cfg.updates = UpdateSettings(**{"mode": "auto", "window": UpdateWindow(**vars(W)),
                                    **updates})
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, service_name="", notifier=Notifier())
    st.lines, st.audits = [], []
    st.log = st.lines.append
    st.audit = lambda ip, action, detail="", user="": st.audits.append((ip, action, detail, user))
    st.store = types.SimpleNamespace(backup_current=lambda **_kw: "")
    return st


def checker(st, gh, now=OUTSIDE):
    c = service.UpdateChecker(st)
    c.api = c.site = gh.url
    c.clock = Clock(now)
    c.started_at = now - 86400.0
    return c


def auto(c):
    return c.auto_status(public=False)


async def found(c):
    """Check now and let the mode's download run."""
    await c._load()
    await c.check()
    await c.wait_installing()


def refused(code, coro, *words):
    async def run():
        try:
            await coro
        except service.InstallRefused as e:
            assert e.code == code, (e.code, str(e))
            for word in words:
                assert word in str(e), (word, str(e))
            return e
        raise AssertionError(f"accepted, expected {code}")
    return run()


def actions(st, name):
    return [a for a in st.audits if a[1] == name]


def reset(tmp):
    install.clean_up(tmp)
    stage.remove_staged(tmp)
    with contextlib.suppress(OSError):
        os.remove(os.path.join(tmp, service.STATE_FILE))


# ---------------------------------------------------------------------------- the window
def test_patch_in_the_window():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = make_state(tmp)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                assert c.staged()["version"] == PATCH, "the mode auto downloads it at once"
                at = await c._auto()
                a = auto(c)
                assert a["state"] == "waiting-window" and at == T0 + SPREAD == \
                    a["next_try_at"], (a, at)
                assert a["window"]["in"] is False and a["window"]["next_at"] == T0
                assert not fake.calls and "auto" not in json.dumps(
                    service.load_state(c.path).get("auto") or {})
                # inside the window, before this node's spread: not yet
                c.clock.t = T0 + SPREAD - 1
                await c._auto()
                assert auto(c)["state"] == "waiting-window" and not fake.calls
                assert service.load_state(c.path)["auto"]["seen"] == T0, "the window it ran in"
                c.clock.t = INSIDE
                assert auto(c)["state"] == "install" and auto(c)["window"]["in"] is True
                assert auto(c)["window"]["ends_at"] == T0 + 3600
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["version"] == PATCH
                assert fake.calls[0]["requested_by"] == "auto", fake.calls
                assert auto(c)["state"] == "installing"
                assert actions(st, "update_install")[0][3] == "auto"
                assert any("auto: installing ser2netweb " + PATCH in x for x in st.lines)
                saved = service.load_state(c.path)["auto"]
                assert saved["tried"] == {"version": PATCH, "window": T0}, saved
                assert c.summary()["auto"] == "installing" and c.summary()["restarts"] is True
                await c.stop()
        asyncio.run(scenario())
    print("a patch release this node verified itself: installed inside the window, after "
          "this node's spread, by 'auto'; not outside it; the window it ran in is kept  OK")


def test_busy():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = make_state(tmp)
            st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await found(c)
                at = await c._auto()
                a = auto(c)
                assert a["state"] == "waiting-busy" and at == INSIDE + policy.AUTO_RETRY_S, a
                assert "waits to be confirmed" in a["why"]
                c.clock.t = INSIDE + policy.AUTO_RETRY_S
                st.pending_imports["t"]["created"] = time.monotonic()
                assert await c._auto() == INSIDE + 2 * policy.AUTO_RETRY_S
                assert len([x for x in st.lines if "auto: waiting-busy" in x]) == 1, \
                    "said once"
                # the window's end: given up, the next window
                c.clock.t = T0 + 3600 - policy.AUTO_END_MARGIN_S + 1
                assert await c._auto() == T1 + SPREAD and auto(c)["state"] == "waiting-window"
                assert not fake.calls
                st.pending_imports = {}
                c.clock.t = T1 + SPREAD + 1
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1 and not actions(st, "update_install")[0][2].endswith(
                    "forced)")
                await c.stop()
        asyncio.run(scenario())
    print("busy: waited for, tried again every five minutes, given up at the window's end; "
          "the next window installs it  OK")


def test_one_attempt_per_window():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = make_state(tmp)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await found(c)
                # the staged file changes after it was verified: the hand-over refuses it
                staged = c.staged()
                path = stage.staged_file(tmp, staged)
                with open(path, "r+b") as fh:
                    fh.write(b"X")
                await c._auto()
                await c.wait_installing()
                assert c.install_status()["state"] == "failed" and not fake.calls
                assert c.failed_before(PATCH) is None, "not remembered as failed"
                assert stage.read_staged(tmp) is None, "the changed file is removed"
                c.clock.t = INSIDE + 600
                assert c._fetch_due() is None   # (the loop's next pass: fetched again)
                await c.wait_installing()
                assert c.staged()["version"] == PATCH, c.install_status()
                assert await c._auto() == T1 + SPREAD
                a = auto(c)
                assert a["state"] == "waiting-window" and "tried in this maintenance window" \
                    in a["why"], a
                assert not fake.calls
                # the next window tries again
                c.clock.t = T1 + SPREAD + 1
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1
                await c.stop()
        asyncio.run(scenario())
    print("one automatic attempt per version and window: a hand-over that failed waits for "
          "the next window, which tries again  OK")


def test_catching_up():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            late = T0 + 6 * 3600   # the window T0 has ended; it ran in the one before
            st = make_state(tmp, window=UpdateWindow(**{**vars(W), "missed": "at-start"}))
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, late)
                await found(c)
                c._data["auto"] = {"seen": T0 - 86400}
                c.started_at = late - 10
                assert await c._auto() == late - 10 + policy.CATCH_UP_DELAY_S
                a = auto(c)
                assert a["state"] == "waiting-window" and a["window"]["missed"] == "at-start"
                assert a["window"]["catching_up"] is False
                c.clock.t = late - 10 + policy.CATCH_UP_DELAY_S
                assert auto(c)["window"]["catching_up"] is True
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1, "caught up after the start"
                assert service.load_state(c.path)["auto"]["tried"]["window"] == T0
                await c.stop()
            # it ran during that window: it waits for the next
            reset(tmp)
            st = make_state(tmp, window=UpdateWindow(**{**vars(W), "missed": "at-start"}))
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, late)
                await found(c)
                c._data["auto"] = {"seen": T0}
                c.started_at = late - 3600
                assert await c._auto() == T1 + SPREAD and not fake.calls
                await c.stop()
        asyncio.run(scenario())
    print("missed at-start: a node that was off during its window installs ten minutes "
          "after its start; one that ran then waits for the next window  OK")


# ---------------------------------------------------------------------------- approvals
def _peer_result(version, verification):
    files, _manifest, _sums = release_files(version)
    return {"state": "available", "checked_at": time.time(),
            "source": {"kind": "peer", "where": "node-2"},
            "latest": {"version": version, "kind": "patch"}, "problems": [], "sources": [],
            "verification": verification}


def test_not_self_verified():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        data = os.path.join(tmp, "data")
        os.makedirs(data)
        mirror = os.path.join(tmp, "the share")
        os.makedirs(mirror)
        files, manifest, sums = release_files(PATCH)
        for name, raw in {**files, MANIFEST: manifest, SUMS: sums}.items():
            with open(os.path.join(mirror, name), "wb") as fh:
                fh.write(raw)

        async def scenario():
            # a patch release that rests on a cluster relay's vouch
            st = make_state(data, sources=[UpdateSource("peer", node="node-2")])
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await c._load()
                c.result = _peer_result(PATCH, {"sums": "ok", "github": "unreachable",
                                                "relay": "vouched"})
                await c._auto()
                a = auto(c)
                assert a["state"] == "approval-needed" and a["reasons"] == ["relay"], a
                assert c.summary()["approval"] is True and not fake.calls
                await c.stop()
            # an unverified one (a folder, GitHub out of reach): approved, it is staged and
            # installed with the approval kept in staged.json
            gh.down = True
            st = make_state(data, sources=[UpdateSource("folder", path=mirror)])
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, OUTSIDE)
                await found(c)
                assert c.result["state"] == "unverified" and c.staged() is None
                await c._auto()
                assert auto(c)["reasons"] == ["unverified"] and not fake.calls
                await c.approve(PATCH, by="Ayşe", ip="10.0.0.7")
                assert auto(c)["state"] == "waiting-window"
                c.clock.t = INSIDE
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1
                assert fake.calls[0]["requested_by"] == "auto (approved by Ayşe)"
                assert stage.read_staged(data)["approved_by"] == "auto (approved by Ayşe)"
                assert actions(st, "update_approve")[0][2] == \
                    f"{PATCH} (unverified; for the maintenance window)"
                await c.stop()
            gh.down = False
        asyncio.run(scenario())
    print("approval needed: a patch release that rests on a relay's vouch, an unverified one "
          "(installed once approved, the approval in staged.json)  OK")


def test_manual():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            # a version that failed before
            st = make_state(tmp)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await found(c)
                c._data["failed"] = [{"version": PATCH, "at": 1.0, "reason": "it did not start"}]
                await c._auto()
                a = auto(c)
                assert a["state"] == "manual" and "failed before (it did not start)" in a["why"]
                assert not fake.calls
                await c.stop()
            # pip, a binary run by hand: downloaded, "ready to install"
            reset(tmp)
            for kind in (install.PIP, install.LINUX_EXE):
                st = make_state(tmp)
                fake = Fake(kind=kind, restarts=False)
                with installer(fake):
                    c = checker(st, gh, INSIDE)
                    await found(c)
                    assert c.staged()["version"] == PATCH
                    await c._auto()
                    a = auto(c)
                    assert a["state"] == "manual" and "ready to install" in a["why"], a
                    assert not fake.calls and c.summary()["peer_install"] is False
                    await c.stop()
            # the Linux binary under systemd: root's updater does not trust the source
            stand_in = None
            try:
                from ser2netweb.updates.install import linux
            except ImportError:
                name = "ser2netweb.updates.install.linux"
                linux = stand_in = sys.modules[name] = types.ModuleType(name)
                setattr(sys.modules["ser2netweb.updates.install"], "linux", stand_in)
            kept = getattr(linux, "trusted_sources", None)
            try:
                linux.trusted_sources = lambda: [{"kind": "folder", "path": "/srv/updates"}]
                st = make_state(tmp)
                fake = Fake(kind=install.LINUX_SYSTEMD)
                with installer(fake):
                    c = checker(st, gh, INSIDE)
                    await found(c)
                    await c._auto()
                    a = auto(c)
                    assert a["state"] == "manual" and "root's updater does not trust the " \
                        "source github" in a["why"], a
                    linux.trusted_sources = lambda: [{"kind": "github"}]
                    await c.refresh(force=True)
                    await c._auto()
                    await c.wait_installing()
                    assert len(fake.calls) == 1, auto(c)
                    await c.stop()
            finally:
                if kept is not None:
                    linux.trusted_sources = kept
                else:
                    del linux.trusted_sources
                if stand_in is not None:
                    del sys.modules["ser2netweb.updates.install.linux"]
                    delattr(sys.modules["ser2netweb.updates.install"], "linux")
        asyncio.run(scenario())
    print("manual: a version that failed before; pip and a binary run by hand ('ready to "
          "install'); the Linux binary whose root does not trust the source  OK")


def test_approve():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)

        async def scenario():
            st = make_state(tmp)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await found(c)
                await c._auto()
                a = auto(c)
                assert a["state"] == "approval-needed" and a["reasons"] == ["minor"], a
                assert "approval needed (a minor release)" in st.notifier.sent[0][2]
                assert any(f"{MINOR} is available" in x and "approval needed" in x
                           for x in st.lines)
                await refused("not-found", c.approve(PATCH, by="admin", ip="10.0.0.1"))
                out = await c.approve(MINOR, by="admin", ip="10.0.0.1")
                a = out["install"]["auto"]
                assert a["approved"]["by"] == "admin" and a["state"] == "install", a
                assert service.load_state(c.path)["approved"]["reasons"] == ["minor"]
                assert actions(st, "update_approve") == [
                    ("10.0.0.1", "update_approve",
                     f"{MINOR} (minor; for the maintenance window)", "admin")]
                # withdrawn: nothing; the window then does nothing
                await c.approve(MINOR, by="admin", ip="10.0.0.1", approve=False)
                assert auto(c)["state"] == "approval-needed" and auto(c)["approved"] is None
                assert actions(st, "update_unapprove")[0][2] == \
                    f"{MINOR} (approved by admin)"
                await c._auto()
                assert not fake.calls and "approved" not in service.load_state(c.path)
                # approved again: the window installs it
                await c.approve(MINOR, by="admin", ip="10.0.0.1")
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == \
                    "auto (approved by admin)"
                # another release offered: the approval goes
                gh.publish(f"{V.major}.{V.minor + 2}.0")
                await c.check()
                assert "approved" not in c._data
                assert any("approval of ser2netweb " + MINOR in x for x in st.lines)
                await c.stop()
            # not in another mode, not with updates off; not for a release that needs none
            st = make_state(tmp, mode="download")
            with installer(Fake()):
                c = checker(st, gh)
                await refused("not-auto", c.approve(MINOR, by="admin", ip="x"), "Install")
                st.config.updates.mode = "off"
                await refused("off", c.approve(MINOR, by="admin", ip="x"))
            reset(tmp)
            gh.publish(PATCH)
            st = make_state(tmp)
            with installer(Fake()):
                c = checker(st, gh)
                await found(c)
                await refused("not-needed", c.approve(PATCH, by="admin", ip="x"))
                await c.stop()
        asyncio.run(scenario())
    print("a minor release: approval needed (said in the log and the notification); approved "
          "it installs in the window, withdrawn it does not; dropped when another release is "
          "offered; refused outside the mode auto, with updates off, for one that needs "
          "none  OK")


# ---------------------------------------------------------------------------- a rollout
def test_peer_install():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)
        ask = {"actor": "Ayşe", "node": "node-2", "rollout": "0123456789abcdef",
               "force": False, "ip": "192.0.2.7"}

        async def scenario():
            st = make_state(tmp, mode="off")
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await refused("not-allowed", c.peer_install(PATCH, **ask), "allow_peer_install")
                st.config.updates.allow_peer_install = True
                await refused("off", c.peer_install(PATCH, **ask))
                st.config.updates.mode = "notify"
                n = len(gh.requests)
                await refused("not-found", c.peer_install(MINOR, **ask), f"offers {PATCH}")
                assert len(gh.requests) > n, "one check"
                n = len(gh.requests)
                await refused("not-found", c.peer_install(MINOR, **ask))
                assert len(gh.requests) == n, "not again within a minute"
                fake.ok, fake.why = False, "the program's folder can't be written"
                await refused("not-installable", c.peer_install(PATCH, **ask), "folder")
                fake.ok = True
                fake.restarts = False
                await refused("not-installable", c.peer_install(PATCH, **ask), "restart")
                fake.restarts = True
                c._data["failed"] = [{"version": PATCH, "at": 1.0, "reason": "no"}]
                await refused("not-installable", c.peer_install(PATCH, **ask), "failed")
                c._data["failed"] = []
                kept, sources = c.result, st.config.updates.sources
                c.result = _peer_result(PATCH, {"sums": "ok", "github": "unreachable",
                                                "relay": "vouched"})
                st.config.updates.sources = [UpdateSource("peer", node="node-2")]
                await refused("approval-needed", c.peer_install(PATCH, **ask), "relays it")
                c.result, st.config.updates.sources = kept, sources
                st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
                await refused("busy", c.peer_install(PATCH, **ask))
                assert not fake.calls
                assert c.summary()["peer_install"] is True
                out = await c.peer_install(PATCH, **{**ask, "force": True})
                assert out["state"] == "downloading" and out["version"] == PATCH, out
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == \
                    "Ayşe@node-2 (rollout 0123456789abcdef)"
                assert actions(st, "update_install")[0][0] == "192.0.2.7"
                assert actions(st, "update_install")[0][2].endswith(", forced)")
                assert not actions(st, "update_approve"), "a patch release: no approval"
                assert any("rollout 0123456789abcdef by Ayşe@node-2" in x for x in st.lines)
                await c.stop()
            # a minor release: its audit line says who had it installed
            reset(tmp)
            gh.publish(MINOR)
            st = make_state(tmp, mode="download", allow_peer_install=True)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                await c.peer_install(MINOR, **ask)
                await c.wait_installing()
                assert len(fake.calls) == 1
                assert actions(st, "update_approve") == [
                    ("192.0.2.7", "update_approve",
                     f"{MINOR} (minor) through rollout 0123456789abcdef by Ayşe@node-2",
                     "Ayşe@node-2")], st.audits
                summary = c.summary()
                assert set(summary) >= {"restarts", "install", "auto", "approval", "last",
                                        "peer_install"} and summary["auto"] == ""
                await c.stop()
        asyncio.run(scenario())
    print("peer_install: not allowed, off, not found (after one check), not installable "
          "(can't, does not restart, failed before), not verified by this node, busy; "
          "accepted: installed as '<actor>@<node> (rollout <id>)', a minor one in the "
          "audit log as approved through the rollout  OK")


# ---------------------------------------------------------------------------- REST
def _config(**updates):
    return {
        "instance_id": NODE,
        "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                   "role": "admin", "pwd_version": 1}],
        "api_tokens": [{"id": f"{i:016x}", "name": role, "sha256": auth.hash_token(raw),
                        "role": role, "created": 1700000000, "expires": 0}
                       for i, (role, raw) in enumerate(TOKENS.items(), 1)],
        "updates": {"mode": "auto", "sources": [{"kind": "github"}],
                    "window": {"start": "02:00", "length_min": 60}, **updates}}


def _api(a, method, role, body=None, path="/api/v1/updates/approve"):
    st, _h, text = a.call(method, path, json_body=body,
                          headers={"Authorization": f"Bearer {TOKENS[role]}"})
    return st, json.loads(text) if text.strip().startswith("{") else text


def test_rest():
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        fake = Fake()
        with installer(fake), App(_config()) as a:
            u = a.state.updates
            u.api = u.site = gh.url
            u.clock = Clock(OUTSIDE)
            st, out = _api(a, "POST", "admin", {}, "/api/v1/updates")   # check now
            assert st == 200 and out["state"] == "available", out
            a.loop.run_until_complete(u.wait_installing())
            st, out = _api(a, "GET", "viewer", path="/api/v1/updates")
            auto_ = out["install"]["auto"]
            assert auto_["state"] == "approval-needed" and auto_["reasons"] == ["minor"], auto_
            assert set(auto_) == {"state", "why", "reasons", "approved", "window",
                                  "next_try_at", "ring"}, auto_
            assert set(auto_["window"]) == {"in", "next_at", "ends_at", "missed",
                                            "catching_up", "node_at"}
            # (the window begins at T0; this node installs from its own start in it)
            assert (auto_["window"]["next_at"], auto_["window"]["node_at"]) == (
                T0, T0 + SPREAD), auto_["window"]
            # an admin token's only; a body that says what
            for role in ("viewer", "operator"):
                st, out = _api(a, "POST", role, {"version": MINOR})
                assert st == 403 and out["error"] == "forbidden", (role, st, out)
            for body in ({}, {"version": 5}, {"version": " "}, {"version": MINOR, "approve": 1},
                         {"version": MINOR, "approve": "yes"}, {"version": MINOR, "x": True}):
                st, out = _api(a, "POST", "admin", body)
                assert st == 400 and out["error"] == "invalid_request", (body, st, out)
            st, out = _api(a, "POST", "admin", {"version": PATCH})
            assert st == 409 and out["error"] == "not_found", out
            st, out = _api(a, "POST", "admin", {"version": MINOR})
            assert st == 200 and out["install"]["auto"]["approved"]["by"] == \
                "api-token:admin", out["install"]["auto"]
            assert out["install"]["auto"]["state"] == "waiting-window"
            records = a.state.read_audit()
            assert any(r["action"] == "update_approve" and r["user"] == "api-token:admin"
                       and "for the maintenance window" in r["detail"] for r in records)
            st, out = _api(a, "POST", "admin", {"version": MINOR, "approve": False})
            assert st == 200 and out["install"]["auto"]["approved"] is None
            assert out["install"]["auto"]["state"] == "approval-needed"
            st, out = _api(a, "POST", "admin", {"version": MINOR, "approve": True})
            assert st == 200
            # the next window installs it
            u.clock.t = INSIDE
            a.loop.run_until_complete(u._auto())
            a.loop.run_until_complete(u.wait_installing())
            assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == \
                "auto (approved by api-token:admin)"
            # in the description of the API
            st, _h, spec = a.call("GET", "/api/v1/openapi.json")
            spec = json.loads(spec)
            post = spec["paths"]["/updates/approve"]["post"]
            assert set(post["responses"]) >= {"200", "400", "401", "403", "409"}, post
            assert post["requestBody"]["content"]["application/json"]["schema"][
                "required"] == ["version"]
            props = spec["components"]["schemas"]["UpdateStatus"]["properties"]
            auto_props = props["install"]["properties"]["auto"]["properties"]
            assert set(auto_props) == set(auto_) and \
                auto_props["state"]["enum"] == list(policy.AUTO_STATES)
            st, _h, info = a.call("GET", "/api/v1/info",
                                  headers={"Authorization": f"Bearer {TOKENS['viewer']}"})
            info = json.loads(info)
            assert info["api"] == "1.15.0" and "update-auto" in info["features"], info
            a.loop.run_until_complete(u.stop())
        # 409: another mode, updates off; a release that needs no approval
        for updates, error in (({"mode": "download"}, "not_auto"), ({"mode": "off"},
                                                                     "updates_off")):
            with installer(Fake()), App(_config(**updates)) as a:
                st, out = _api(a, "POST", "admin", {"version": MINOR})
                assert st == 409 and out["error"] == error, (updates, st, out)
        gh.publish(PATCH)
        with installer(Fake()), App(_config()) as a:
            u = a.state.updates
            u.api = u.site = gh.url
            u.clock = Clock(OUTSIDE)
            _api(a, "POST", "admin", {}, "/api/v1/updates")
            st, out = _api(a, "POST", "admin", {"version": PATCH})
            assert st == 409 and out["error"] == "not_needed", out
            st, out = _api(a, "GET", "viewer", path="/api/v1/updates")
            assert out["install"]["auto"]["reasons"] == []
            a.loop.run_until_complete(u.stop())
    print("POST /api/v1/updates/approve: an admin token's only (403), 400 for what is no "
          "approval, 409 not_found / not_needed / not_auto / updates_off, 200 with "
          "install.auto; withdrawn with approve false; in openapi.json; API 1.6.0 with "
          "update-auto  OK")


CSRF = "update-auto-csrf"


def _sign_in(a):
    st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                 "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def _section(page):
    return page.split('id="updates"', 1)[1].split("</section>", 1)[0]


def test_pages():
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        with installer(Fake()), App(_config()) as a:
            u = a.state.updates
            u.api = u.site = gh.url
            u.clock = Clock(OUTSIDE)
            _api(a, "POST", "admin", {}, "/api/v1/updates")
            a.loop.run_until_complete(u.wait_installing())
            cookie = _sign_in(a)
            # approval needed: why, and Approve for the window beside Install
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
            section = _section(page)
            assert st == 200 and 'id="update-approve"' in section, section[:3000]
            assert f"ser2netweb {MINOR} needs an admin’s approval (a minor release)" in section
            # from this node's own start in the window (its spread), as after the approval
            assert "once approved, it is installed by itself in the maintenance window, " \
                   f"from {policy.local_text(T0 + SPREAD)} " in section, section[:3000]
            assert f"from {policy.local_text(T0)} " not in section, "not the window's start"
            assert 'action="/settings/updates/approve"' in section
            assert f'href="/settings?install={MINOR}#updates"' in section
            st, _h, dash = a.call("GET", "/", headers={"Cookie": cookie})
            assert 'id="update-approve"' in dash and 'id="update-install-link"' in dash
            # the form: the mode Automatic, a missed window, other nodes
            assert '<option value="auto" selected>' in section
            assert '<option value="wait" selected>' in section
            assert 'name="updates_allow_peer_install" >' in section
            # approved: when, and Withdraw
            st, h, _ = a.call("POST", "/settings/updates/approve", headers={"Cookie": cookie},
                              fields={"_csrf": CSRF, "version": MINOR, "approve": "1"})
            assert st == 303, st
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
            section = _section(page)
            assert 'id="update-withdraw"' in section and 'id="update-approve"' not in section
            assert f"ser2netweb {MINOR} was approved by admin" in section
            assert f"will be installed by itself in the maintenance window, from " \
                   f"{policy.local_text(T0 + SPREAD)}" in section, section[:4000]
            records = a.state.read_audit()
            assert any(r["action"] == "update_approve" and r["user"] == "admin" for r in records)
            st, h, _ = a.call("POST", "/settings/updates/approve", headers={"Cookie": cookie},
                              fields={"_csrf": CSRF, "version": MINOR, "approve": "0"})
            assert st == 303 and a.state.updates.approved() is None
            # refused: said on the page; no CSRF token: nothing
            st, h, _ = a.call("POST", "/settings/updates/approve", headers={"Cookie": cookie},
                              fields={"_csrf": CSRF, "version": PATCH, "approve": "1"})
            assert st == 303 and a.state.updates.approved() is None
            st, _h, _ = a.call("POST", "/settings/updates/approve", headers={"Cookie": cookie},
                               fields={"version": MINOR, "approve": "1"})
            assert st in (400, 403) and a.state.updates.approved() is None
            # saved: missed at-start and allow_peer_install
            form = {"_csrf": CSRF, "updates_mode": "auto", "updates_sources": "github",
                    "updates_check_every_h": "24", "updates_start": "03:30",
                    "updates_length_min": "90", "updates_missed": "at-start",
                    "updates_allow_peer_install": "on", "updates_require_github_match": "on",
                    **{f"updates_day_{d}": "on" for d in ("mon", "wed")}}
            st, _h, _ = a.call("POST", "/settings/updates", headers={"Cookie": cookie},
                               fields=form)
            s = a.state.config.updates
            assert st == 303 and s.window.missed == "at-start" and s.allow_peer_install is True
            assert (s.window.start, s.window.length_min, s.window.days) == ("03:30", 90,
                                                                            ["mon", "wed"])
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
            section = _section(page)
            assert '<option value="at-start" selected>' in section
            assert 'name="updates_allow_peer_install" checked>' in section
            assert any(r["action"] == "update_settings" and "other cluster nodes may install"
                       in r["detail"] for r in a.state.read_audit())
            form["updates_missed"] = "sometimes"
            st, _h, page = a.call("POST", "/settings/updates", headers={"Cookie": cookie},
                                  fields=form)
            assert st == 400 and "After a missed maintenance window" in page
            a.loop.run_until_complete(u.stop())
    print("pages: why a release waits for an approval, Approve for the window beside Install "
          "(Settings, the dashboard), approved by whom and from when, Withdraw; the mode "
          "Automatic, a missed window and other nodes in the form, saved and refused  OK")


def main():
    test_patch_in_the_window()
    test_busy()
    test_one_attempt_per_window()
    test_catching_up()
    test_not_self_verified()
    test_manual()
    test_approve()
    test_peer_install()
    test_rest()
    test_pages()
    print("\nPASS: the mode auto (the window, approvals, a rollout's request, REST)")


if __name__ == "__main__":
    main()
