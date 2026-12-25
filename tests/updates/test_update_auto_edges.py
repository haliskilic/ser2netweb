"""The mode auto, the update rings, approvals and a cluster node's requests at their edges
(ser2netweb/updates/service.py with policy.py): what changes between the decision and the
installation, a cluster that fails to answer, a release whose verification differs
between the check and the download. A stand-in for GitHub on 127.0.0.1
(tests/_fake_github.py), installers that only note what they are asked, a clock the test
sets and a cluster the test plays: the real GitHub is never asked, nothing is installed.

  * a download that failed: the mode auto waits for the next check and says why;
  * the moment of the install: another version's update under way since the decision is
    waited for (tried again in five minutes, not counted); an installation that can't
    install any more is tried once per window (the next window tries again);
  * the update rings: a cluster without nodes leaves the wait from when this node found
    the release; the gate that opened and then waits again (an early-ring node appears
    that runs an older version) is said in the log; a cluster that fails to answer is
    logged and changes nothing (the pages, the mode auto's pass, the fresh look just
    before an install, which installs all the same);
  * approvals of an unverified release that is staged: who approved is noted in its
    staged.json, and removed when the approval is withdrawn;
  * a cluster node's requests: none while updates are off; an approval through a Fleet
    updates page (who, the audit line); a release this node did not verify itself in its
    check, but did in its download (the attestations asked again), is "verified here"
    and installed at a rollout's request; GitHub out of reach between the check and the
    download: a rollout's request installs nothing unverified, an admin's Install without
    the approval neither.

Run: python3 tests/updates/test_update_auto_edges.py
"""
import asyncio
import contextlib
import hashlib
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, layout
from ser2netweb.config import AppConfig, UpdateSettings, UpdateSource, UpdateWindow
from ser2netweb.updates import MANIFEST, SUMS, howto, install, policy, service, stage
from ser2netweb.updates.check import Cache
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
OLD = __version__
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"
OLDER = "3.0.0"
NODE = "a1b2c3d4e5f60718"
DAY = 86400.0
NOW = 1_800_000_000.0
W = UpdateWindow(start="02:00", length_min=60)
T0 = policy.next_window(W, time.time()).start          # a window's start, still to come
INSIDE = T0 + policy.spread_s(NODE, W) + 5
ANY_TIME = UpdateWindow(days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"], start="00:00",
                        length_min=1440)
CAPS = ["control", "edit", "updates", "rollout", policy.RING_CAP]

# These tests' installation is a pip environment, whatever runs them: the file a release
# has for it is the wheel. (A kind that is given stays as given.)
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


def wheel(version):
    return f"ser2netweb-{version}-py3-none-any.whl"


class Fake(install.Installer):
    def __init__(self, kind=install.WINDOWS_SERVICE, restarts=True):
        super().__init__(kind=kind, restarts=restarts)
        self.ok = True
        self.calls: list = []

    def available(self):
        return self.ok, "" if self.ok else "the service account can't write the program folder"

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


class FlakyGitHub(FakeGitHub):
    """The GitHub stand-in, whose attestations answer 503 the next `attest_failures`
    times they are asked."""

    def __init__(self):
        super().__init__()
        self.attest_failures = 0

    def answer(self, h):
        if "/attestations/" in h.path and self.attest_failures > 0:
            self.attest_failures -= 1
            return self._send(h, 503, b"busy")
        return super().answer(h)


class Peers:
    """The cluster as the checker sees it: each node's /api/cluster/local answer; `fail`:
    asking it raises (a cluster that can't be asked)."""

    def __init__(self):
        self.cluster = types.SimpleNamespace(active=True)
        self.nodes: dict = {}
        self.fail = False

    def add(self, nid, name, *, ring="early", version=OLD):
        self.nodes[nid] = {"name": name, "ring": ring, "version": version,
                           "target": {"ip": f"10.0.0.{len(self.nodes) + 2}", "port": 8080,
                                      "scheme": "http", "source": "manual"}}

    def all_targets(self):
        if self.fail:
            raise RuntimeError("the cluster's peer list is being rebuilt")
        return [n["target"] for n in self.nodes.values()]

    async def fetch_peer(self, t, timeout=2.5):
        nid, n = next((k, v) for k, v in self.nodes.items() if v["target"]["ip"] == t["ip"])
        return {"id": nid, "name": n["name"], "version": n["version"], "caps": CAPS,
                "uptime_s": 7200,
                "updates": {"mode": "auto", "state": "current", "latest": "",
                            "install": "idle", "last": None, "ring": n["ring"]}}

    def peer_state(self, t):
        return {"auth": "v2", "problem": "", "previous_key": False}


def make_state(tmp, peers=None, **updates):
    cfg = AppConfig()
    cfg.instance_id = NODE
    cfg.updates = UpdateSettings(**{"mode": "auto", "window": UpdateWindow(**vars(W)),
                                    **updates})
    st = types.SimpleNamespace(config=cfg, data_dir=tmp, service_name="", notifier=None)
    st.lines, st.audits = [], []
    st.log = st.lines.append
    st.audit = lambda ip, action, detail="", user="": st.audits.append((ip, action, detail, user))
    st.store = types.SimpleNamespace(backup_current=lambda **_kw: "")
    if peers is not None:
        st.cluster = peers
    return st


def checker(st, gh, now=NOW):
    c = service.UpdateChecker(st)
    c.api = c.site = gh.url
    c.clock = Clock(now)
    c.started_at = now - DAY
    return c


async def found(c):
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


def said(st, *words):
    return [line for line in st.lines if all(w in line for w in words)]


def actions(st, name):
    return [a for a in st.audits if a[1] == name]


def write_pending(data_dir, *, frm, to, kind):
    os.makedirs(install.updates_dir(data_dir), exist_ok=True)
    request = install.new_request(to, {"key": "wheel", "name": wheel(to), "sha256": "a" * 64,
                                       "size": 1}, "cli", running=frm)
    pending = install.new_pending(request, kind, {})
    install.write_json(install.file_path(data_dir, install.PENDING_FILE), pending)
    return pending


# ---------------------------------------------------------------------------- the moment
def test_download_failed():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        every = gh.publish(PATCH)
        gh.no_digests = True
        gh.releases[f"v{PATCH}"]["files"][wheel(PATCH)] = b"z" * len(every[wheel(PATCH)])

        async def scenario():
            st = make_state(tmp)
            with installer(Fake()) as fake:
                c = checker(st, gh, now=INSIDE)
                await found(c)
                assert c.staged() is None and c.install_status()["detail"], c.install_status()
                a = c.auto_status(public=False)
                assert a["state"] == "waiting-download", a
                assert a["why"].startswith(f"ser2netweb {PATCH} could not be downloaded (") and \
                    "SHA-256" in a["why"] and a["why"].endswith(": the next check tries again")
                assert await c._auto() is None and not fake.calls
                await c.stop()
        asyncio.run(scenario())
    print("a download that failed: the mode auto waits for the next check and says why  OK")


def test_refused_at_the_install():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = make_state(tmp)
            with installer(Fake()) as fake:
                c = checker(st, gh, now=INSIDE)
                await found(c)
                assert c.staged()["version"] == PATCH
                # another version's update was handed over since: waited for, not counted
                other = write_pending(tmp, frm=OLDER, to=MAJOR, kind=install.PIP)
                at = await c._auto()
                assert at == INSIDE + policy.AUTO_RETRY_S, at
                assert not fake.calls and "tried" not in service.load_state(c.path)["auto"]
                assert install.read_pending(tmp)["id"] == other["id"]
                os.remove(install.file_path(tmp, install.PENDING_FILE))
                # the installation can't install any more (asked again at the install): one
                # attempt in this window, the next window tries again
                fake.ok = False
                assert await c._auto() is None and not fake.calls
                tried = service.load_state(c.path)["auto"]["tried"]
                assert tried == {"version": PATCH,
                                 "window": policy.window_key(W, INSIDE)}, tried
                assert said(st, f"updates: auto: ser2netweb {PATCH} was not installed:",
                            "can't write the program folder",
                            "the next maintenance window tries again"), st.lines
                fake.ok = True
                await c.refresh(force=True)
                a = c.auto_status(public=False)
                assert a["state"] == "waiting-window" and "tried in this maintenance window " \
                    "already" in a["why"], a
                await c.stop()
        asyncio.run(scenario())
    print("the moment of the install: another version's update under way is waited for (not "
          "counted); an installation that can't install any more is tried once per window  OK")


def test_not_again_by_itself():
    """What the end of an installation says of the next maintenance windows: one the root's
    updater could not try now is tried again, one that failed is not, nor is one an admin
    went back from."""
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = make_state(tmp)
            with installer(Fake(kind=install.LINUX_SYSTEMD)):
                c = checker(st, gh, now=INSIDE)
                await found(c)
                assert c.auto_status(public=False)["state"] == "install"
                for retry in (True, False):
                    pending = write_pending(tmp, frm=__version__, to=PATCH,
                                            kind=install.LINUX_SYSTEMD)
                    install.write_json(
                        install.file_path(tmp, install.OUTCOME_FILE), install.new_outcome(
                            {"id": pending["id"], "from": __version__, "version": PATCH},
                            install.FAILED, "GitHub's API could not be asked", retry=retry))
                    await c._ended(pending, install.FAILED, "GitHub's API could not be asked")
                    assert (c.failed_before(PATCH) is None) == retry, (retry, c._data)
                    # (told to the other nodes only when it failed: the main ring holds it)
                    assert (c.summary()["last"] is None) == retry, c.summary()
                    assert c.last()["state"] == "failed"
                    await found(c)
                    state = c.auto_status(public=False)["state"]
                    assert state == ("install" if retry else "manual"), (retry, state)
                # installed, and the version before runs again
                c._data["failed"] = []
                c._data["last"] = {"id": "1" * 16, "from": __version__, "to": PATCH,
                                   "state": "installed", "detail": "", "at": INSIDE - 60}
                a = c.auto_status(public=False)
                assert a["state"] == "manual" and "was put back since" in a["why"], a
                await c.stop()
        asyncio.run(scenario())
    print("an installation that could not be tried now is tried in the next window; one that "
          "failed, or that an admin went back from, is not  OK")


# ---------------------------------------------------------------------------- the rings
def test_ring_said_and_failing_cluster():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            # a cluster without nodes: the wait counts from when this node found it; the
            # gate opens, then waits again for an early-ring node that appears
            peers = Peers()
            st = make_state(os.path.join(tmp, "a"), peers, ring_wait_days=1,
                            window=UpdateWindow(**vars(ANY_TIME)))
            os.makedirs(st.data_dir)
            with installer(Fake(kind=install.PIP, restarts=False)) as fake:
                c = checker(st, gh)
                await found(c)
                await c._auto()
                r = c.ring_status()
                assert r["gate"] == "waiting" and r["early"] == [] and \
                    r["ready_at"] == NOW + DAY, r
                c.clock.t = NOW + DAY + 1
                await c._auto()
                assert c.ring_status()["gate"] == "open"
                assert said(st, f"updates: ring: the gate of ser2netweb {PATCH} is open")
                assert len(actions(st, "update_ring_open")) == 1
                peers.add("e1", "early-1")
                c.clock.t = NOW + DAY + 1 + service.RING_IDLE_POLL_S
                await c._auto()
                r = c.ring_status()
                assert r["gate"] == "waiting" and r["waiting_for"] == ["early-1"], r
                assert said(st, "updates: ring: the main ring waits for the early ring to run "
                                f"ser2netweb {PATCH}: early-1 (runs an older version)"), st.lines
                assert service.load_state(c.path)["rings"]["versions"][PATCH]["said"] == \
                    "waiting"
                assert not fake.calls and not actions(st, "update_ring_hold")
                await c.stop()
            # a cluster that fails to answer: the pages (the mode notify) ...
            peers = Peers()
            peers.fail = True
            st = make_state(os.path.join(tmp, "b"), peers, mode="notify")
            os.makedirs(st.data_dir)
            with installer(Fake()):
                c = checker(st, gh)
                await found(c)
                await c.refresh(force=True)
                assert said(st, "WARNING: updates: ring: RuntimeError: the cluster's peer list "
                                "is being rebuilt"), st.lines
                assert c.install_status()["available"] is True, "the page is shown all the same"
                await c.stop()
            # ... and the mode auto's pass
            st = make_state(os.path.join(tmp, "c"), peers)
            os.makedirs(st.data_dir)
            with installer(Fake()) as fake:
                c = checker(st, gh, now=T0 - 3600)
                await found(c)
                await c._auto()
                assert said(st, "WARNING: updates: ring: RuntimeError")
                assert c.auto_status()["state"] == "waiting-window" and not fake.calls
                await c.stop()
            # the fresh look just before an install fails: logged, installed all the same
            peers = Peers()
            st = make_state(os.path.join(tmp, "d"), peers,
                            window=UpdateWindow(**vars(ANY_TIME)))
            os.makedirs(st.data_dir)
            st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                at = await c._auto()          # (the cluster asked; something runs: later)
                assert c.auto_status()["state"] == "waiting-busy" and at is not None
                st.pending_imports = {}
                peers.fail = True
                c.clock.t = NOW + 120         # (not due for the ring, due for a fresh look)
                await c._auto()
                await c.wait_installing()
                assert said(st, "WARNING: updates: ring: RuntimeError"), st.lines
                assert len(fake.calls) == 1 and fake.calls[0]["version"] == PATCH
                await c.stop()
        asyncio.run(scenario())
    print("the rings: no nodes, the wait from when it was found; an open gate that waits "
          "again is said; a cluster that fails to answer is logged and changes nothing (the "
          "pages, the pass, the fresh look before an install)  OK")


# ---------------------------------------------------------------------------- approvals
def _share(tmp, version):
    share = os.path.join(tmp, "share")
    os.makedirs(share)
    files, manifest, sums = release_files(version)
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(share, name), "wb") as fh:
            fh.write(data)
    return share


def test_approve_staged_unverified():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.down = True
        share = _share(tmp, MINOR)
        data_dir = os.path.join(tmp, "data")
        sources = [UpdateSource("folder", path=share)]
        staged, _r = stage.stage(data_dir, UpdateSettings(sources=sources), __version__, "wheel",
                                 Cache(), api=gh.url, site=gh.url)
        assert staged["state"] == "unverified" and staged["approved_by"] == ""

        async def scenario():
            st = make_state(data_dir, sources=sources)
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                assert c.offered()["state"] == "unverified"
                out = await c.approve(MINOR, by="Ayşe", ip="10.0.0.7")
                assert out["install"]["auto"]["approved"]["by"] == "Ayşe"
                assert stage.read_staged(data_dir)["approved_by"] == "Ayşe"
                assert actions(st, "update_approve") == [
                    ("10.0.0.7", "update_approve",
                     f"{MINOR} (minor, unverified; for the maintenance window)", "Ayşe")]
                await c.approve(MINOR, by="Can", ip="10.0.0.8", approve=False)
                assert stage.read_staged(data_dir)["approved_by"] == "", "withdrawn"
                assert c.approved() is None
                assert actions(st, "update_unapprove") == [
                    ("10.0.0.8", "update_unapprove", f"{MINOR} (approved by Ayşe)", "Can")]
                assert not fake.calls
                await c.stop()
        asyncio.run(scenario())
    print("an unverified staged release: who approved it is in its staged.json, and goes "
          "when the approval is withdrawn  OK")


# ---------------------------------------------------------------------------- the cluster
def test_peer_requests():
    with tempfile.TemporaryDirectory() as tmp, FlakyGitHub() as gh:
        every = gh.publish(PATCH)
        manifest_sha = hashlib.sha256(every[MANIFEST]).hexdigest()

        async def scenario():
            # updates off: no cluster node's request
            st = make_state(os.path.join(tmp, "off"), mode="off", allow_peer_install=True)
            c = checker(st, gh)
            await refused("off", c.peer_check(actor="admin", node="plant-1", ip="10.0.0.2"),
                          "updates are off")
            await refused("off", c.peer_approve(PATCH, approve=True, actor="admin",
                                                node="plant-1", ip="10.0.0.2"))
            # the check could not ask the attestation, the download did: verified here
            data_dir = os.path.join(tmp, "flaky")
            os.makedirs(data_dir)
            st = make_state(data_dir, mode="download", allow_peer_install=True)
            gh.attest_failures = 2          # (the check's and the download's own check)
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                offered = c.offered()
                assert offered["state"] == "available" and \
                    offered["verification"]["attestation"] == "unknown", offered
                staged = c.staged()
                assert staged["verification"]["attestation"] == "ok" and \
                    staged["verification"]["file_attestation"] == "ok", staged
                asked = [p for _m, p, _h in gh.requests if p.endswith(manifest_sha)]
                assert len(asked) == 3, asked
                mine, why = c.verified_here(PATCH)
                assert mine is True and "attestation" in why, (mine, why)
                assert c.verified_here(MINOR)[0] is False
                out = await c.peer_install(PATCH, actor="admin", node="plant-1", rollout="r1",
                                           force=False, ip="10.0.0.2")
                assert out["state"] == "downloading" and out["version"] == PATCH, out
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == \
                    "admin@plant-1 (rollout r1)", fake.calls
                assert not actions(st, "update_approve"), "a patch release: no approval"
                await c.stop()
        asyncio.run(scenario())

    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)

        async def scenario2():
            # a Fleet updates page approves a minor release here
            st = make_state(tmp, allow_peer_install=True)
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                out = await c.peer_approve(MINOR, approve=True, actor="admin", node="plant-1",
                                           ip="10.0.0.2")
                assert out == {"state": out["state"], "approved": True}, out
                assert out["state"] in ("waiting-window", "waiting-download"), out
                assert actions(st, "update_approve") == [
                    ("10.0.0.2", "update_approve",
                     f"{MINOR} (minor; for the maintenance window)", "admin@plant-1")]
                out = await c.peer_approve(MINOR, approve=False, actor="admin",
                                           node="plant-1", ip="10.0.0.2")
                assert out["approved"] is False and out["state"] == "approval-needed", out
                assert not fake.calls
                await c.stop()
        asyncio.run(scenario2())

    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        share = _share(tmp, MINOR)
        data_dir = os.path.join(tmp, "data")

        async def scenario3():
            # compared with GitHub's release at the check; GitHub out of reach at the
            # download: the staged release is unverified
            st = make_state(data_dir, mode="notify", allow_peer_install=True,
                            sources=[UpdateSource("folder", path=share)])
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                assert c.offered()["verification"]["github"] == "match"
                gh.down = True
                await c.install(MINOR, by="admin")       # an admin, without the approval
                await c.wait_installing()
                s = c.install_status()
                assert s["state"] == "failed" and s["detail"] == (
                    f"ser2netweb {MINOR} could not be verified completely: an admin has to "
                    "approve this version"), s
                assert stage.read_staged(data_dir)["state"] == "unverified"
                gh.down = False
                await c.check()
                assert c.offered()["state"] == "available"
                gh.down = True
                await c.peer_install(MINOR, actor="admin", node="plant-1", rollout="r2",
                                     force=False, ip="10.0.0.2")   # a rollout's request
                await c.wait_installing()
                s = c.install_status()
                assert s["state"] == "failed" and s["detail"].startswith(
                    "not verified by this node (") and s["detail"].endswith(
                    f"an admin has to approve ser2netweb {MINOR}"), s
                assert not fake.calls
                await c.stop()
        asyncio.run(scenario3())
    print("a cluster node's requests: none while updates are off; an approval through a "
          "Fleet updates page; verified here by the download's attestations, installed at a "
          "rollout's request; GitHub out of reach at the download: nothing unverified is "
          "installed (a rollout's request, an admin's Install without the approval)  OK")


def main():
    test_download_failed()
    test_refused_at_the_install()
    test_not_again_by_itself()
    test_ring_said_and_failing_cluster()
    test_approve_staged_unverified()
    test_peer_requests()
    print("\nPASS: the mode auto, rings, approvals and a cluster's requests at their edges")


if __name__ == "__main__":
    main()
