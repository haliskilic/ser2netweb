"""A fleet rollout (ser2netweb/updates/rollout.py): an admin of one node has a release
installed on other cluster nodes, one node first, then a few at a time, this node last.

The cluster is a stand-in (post_peer / fetch_peer answer as nodes would: a node takes the
request, installs, is away while it restarts, then reports the new version and its last
installation), this node's UpdateChecker too, and time is virtual: the rollout's clock and
sleep are the test's, so a run of an hour takes a moment and no test sleeps through one.

  * the canary first and alone, then the others `batch` at a time in the panel's order:
    batch 1 and batch 2; the requests are signed and say the version, the rollout's id,
    force and who asked; a node's own clock (its "at") decides what is new of it;
  * a node that fails, is rolled back or fails before the hand-over stops the rollout:
    nobody else is asked, the rest are skipped, update_failed is sent;
  * skips: offline at its turn, a refusal (approval needed), busy (asked again every
    minute, taken when it is free; skipped after half an hour); a skip is no failure;
  * stop: the nodes asked already are waited for, no other is asked;
  * this node last: its own install() with who and from where, then a restart:
    rollout.json lets the new process decide it by UpdateChecker.last() (installed /
    rolled back) and end the rollout;
  * a restart of this node while nodes were asked: they are waited for again (their
    timeout counts from their "at"), and the rollout goes on;
  * a node that decides nothing within NODE_TIMEOUT_S: failed, "no answer";
  * eligibility: why each kind of node can't (offline, unsigned, before 3.3.0, updates off,
    no restart, current, not allowed; this node: not offered), and start()'s refusals
    (cluster off, one runs, a version nobody found, a node that can't, the canary);
  * read_updates: what an older node or nonsense sends; an error in the run ends the
    rollout as failed; a rollout.json that makes no sense is not continued;
  * the audit records (start, stop, end) and the log lines.

Run: python3 tests/updates/test_update_rollout.py
"""
import asyncio
import heapq
import json
import os
import shutil
import tempfile
import types

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb import __version__
from ser2netweb.config import AppConfig
from ser2netweb.updates import install
from ser2netweb.updates import rollout as R
from ser2netweb.updates.service import InstallRefused
from ser2netweb.updates.version import parse

V = parse(__version__)
X = f"{V.major}.{V.minor}.{V.patch + 1}"          # the release rolled out (a patch)
OLD = __version__
ME = "c0ffee0000000001"
ALL_CAPS = ["control", "edit", "can", "updates", R.CAP]


class Clock:
    """Virtual time: sleep() waits until the test's run() has moved the clock that far."""

    def __init__(self, t=1_800_000_000.0):
        self.t = t
        self._q = []
        self._n = 0

    def __call__(self):
        return self.t

    async def sleep(self, seconds):
        fut = asyncio.get_running_loop().create_future()
        self._n += 1
        heapq.heappush(self._q, (self.t + seconds, self._n, fut))
        await fut

    async def run(self, cond, limit_s=6 * 3600.0):
        """Let everything run; while `cond()` is false, move the clock to the next sleeper."""
        start = self.t
        while True:
            for _ in range(200):
                await asyncio.sleep(0)
            if cond():
                return
            assert self._q, "nothing sleeps, and the condition is not met"
            assert self.t - start <= limit_s, "ran out of (virtual) time"
            when, _n, fut = heapq.heappop(self._q)
            self.t = max(self.t, when)
            if not fut.done():
                fut.set_result(None)


async def inline(fn, *args):
    return fn(*args)


class Node:
    """A cluster node as the rollout sees it through /api/cluster/local and its install
    request: `outcome` what its installation comes to (installed, rolled-back, failed
    before the hand-over: early-failed, or never a word: hang)."""

    def __init__(self, clock, nid, name, ip, *, version=OLD, caps=ALL_CAPS, mode="download",
                 restarts=True, peer_install=True, signed=True, online=True, outcome="installed",
                 skew=-500.0, restart_s=60.0, answers=None):
        self.clock, self.id, self.name, self.ip = clock, nid, name, ip
        self.version, self.caps, self.mode = version, list(caps), mode
        self.restarts, self.peer_install, self.signed, self.online = restarts, peer_install, \
            signed, online
        self.outcome, self.skew, self.restart_s = outcome, skew, restart_s
        self.answers = list(answers or [])   # refusals answered first (dicts), or "none"
        self.asked = []                      # (virtual time, fields, actor)
        self.install = "idle"
        self.last = {"id": "0" * 16, "to": OLD, "state": "installed", "at": 1000.0}
        self.target = {"ip": ip, "port": 8080, "scheme": "http", "source": "manual"}
        self._at = None

    @property
    def addr(self):
        return f"{self.ip}:8080"

    def own_time(self):
        return self.clock() + self.skew

    def _advance(self):
        """Where its installation is now."""
        if self._at is None:
            return
        t = self.clock() - self._at
        if self.outcome == "early-failed":
            if t >= 10:
                self.install = "failed"
            return
        if t >= 20:
            self.install = "installing"
        if self.outcome == "hang" or t < 30 + self.restart_s:
            return
        if self.outcome == "installed":
            self.version, self.install = X, "installed"
        else:
            self.install = "rolled-back"
        self.last = {"id": "1" * 16, "to": X, "state": self.outcome,
                     "at": self._at + 30 + self.restart_s + self.skew}
        self._at = None

    def payload(self):
        self._advance()
        if not self.online:
            return None
        if self._at is not None and self.outcome != "early-failed":
            t = self.clock() - self._at
            if 30 <= t < 30 + self.restart_s:
                return None   # restarting
        return {"id": self.id, "name": self.name, "version": self.version, "caps": self.caps,
                "updates": {"mode": self.mode, "state": "available" if self.version != X
                            else "current", "latest": X, "kind": "patch",
                            "restarts": self.restarts, "install": self.install, "auto": "",
                            "approval": False, "last": self.last,
                            "peer_install": self.peer_install}}

    def ask(self, fields, actor):
        self.asked.append((self.clock(), dict(fields), actor))
        if self.answers:
            a = self.answers.pop(0)
            if a != "lost":   # ("lost": it takes the request, the answer does not come)
                return None if a == "none" else a
            self._at, self.install = self.clock(), "downloading"
            return None
        if not self.online:
            return None
        self._at = self.clock()
        self.install = "downloading"
        return {"ok": True, "at": self.own_time(), "state": "downloading"}


class Cluster:
    """ClusterDiscovery as the rollout uses it."""

    def __init__(self, clock, nodes):
        self.clock, self.nodes = clock, {n.addr: n for n in nodes}
        self.cluster = types.SimpleNamespace(active=True)
        self.posts, self.forgot = [], 0

    def advertised(self):
        return "10.0.0.1", 8080, "http"

    def all_targets(self):
        return [n.target for n in self.nodes.values()]

    def _node(self, t):
        return self.nodes[f"{t['ip']}:{t['port']}"]

    def peer_state(self, t):
        return {"auth": "v2" if self._node(t).signed else "legacy", "problem": ""}

    def forget(self, t=None):
        self.forgot += 1

    async def fetch_peer(self, t, timeout=2.5):
        return self._node(t).payload()

    async def post_peer(self, t, path, fields, timeout=6.0, actor="", *, signed=False):
        assert signed and path == R.PEER_PATH, (signed, path)
        self.posts.append((self._node(t).name, dict(fields), actor))
        return self._node(t).ask(fields, actor)


class Updates:
    """This node's UpdateChecker as the rollout uses it."""

    def __init__(self, offered=X):
        self.offered_version, self.mode, self.restarts, self.available = offered, \
            "download", True, True
        self.calls, self.refusals = [], []
        self.state, self.version, self.detail = "idle", "", ""
        self._last = None

    def summary(self):
        return {"mode": self.mode, "state": "available" if self.offered_version else "current",
                "latest": self.offered_version or "", "kind": "patch",
                "restarts": self.restarts, "install": self.state, "auto": "",
                "approval": False, "last": None, "peer_install": False}

    def offered(self):
        if not self.offered_version:
            return None
        return {"state": "available", "latest": {"version": self.offered_version}}

    def install_status(self, public=True):
        return {"available": self.available, "state": self.state, "version": self.version,
                "detail": self.detail}

    async def install(self, version, *, by, force=False, approve_unverified=False, ip="local",
                      drop_live=False):
        self.calls.append({"version": version, "by": by, "force": force, "ip": ip})
        self.dropped_live = drop_live   # (a rollout's own install: live changes don't count)
        if self.refusals:
            raise self.refusals.pop(0)
        self.state, self.version = "installing", version
        return self.install_status(public=False)

    def last(self):
        return self._last


class Notifier:
    def __init__(self):
        self.sent = []

    def emit(self, event, key, mapping, detail=""):
        self.sent.append((event, key, detail))
        return True


class World:
    """This node (the coordinator) with its stand-ins, in a data folder of its own; `nodes`:
    a function of the clock that makes the other nodes (their order: the panel's)."""

    def __init__(self, nodes=lambda clock: [], offered=X, data_dir=None):
        self.clock = Clock()
        self.data_dir = data_dir or tempfile.mkdtemp(prefix="s2n-rollout-")
        self.lines, self.audits = [], []
        self.peers = list(nodes(self.clock))
        self.cluster = Cluster(self.clock, self.peers)
        self.updates = Updates(offered)
        self.notifier = Notifier()
        cfg = AppConfig.from_dict({"instance_id": ME, "admin_ui": {"node_name": "coordinator"},
                                   "cluster": {"enabled": True, "key": "rollout-test-key-1",
                                               "discovery": False}})
        self.state = types.SimpleNamespace(
            config=cfg, cluster=self.cluster, updates=self.updates, data_dir=self.data_dir,
            log=self.lines.append, notifier=self.notifier, started_at=self.clock.t - 3600,
            audit=lambda ip, action, detail="", user="": self.audits.append(
                (ip, action, detail, user)))
        self.rollout = self.new_rollout()

    def __getitem__(self, name):
        return next(n for n in self.peers if n.name == name)

    def new_rollout(self):
        r = R.Rollout(self.state, clock=self.clock)
        r.sleep, r.offload = self.clock.sleep, inline
        return r

    def run(self, coro):
        return asyncio.run(coro)

    def file(self):
        return install.read_json(self.rollout.path)

    def close(self):
        shutil.rmtree(self.data_dir, ignore_errors=True)


def ended(r):
    return lambda: r.status()["state"] in ("done", "failed", "stopped")


def states(r):
    return {n["name"]: n["state"] for n in r.status()["nodes"]}


def asked_at(node):
    return [t for t, _f, _a in node.asked]


# ---------------------------------------------------------------------------- the run
def four(clock):
    return [Node(clock, f"node{i}00000000000"[:16], name, f"10.0.0.{i}")
            for i, name in ((2, "alpha"), (3, "bravo"), (4, "charlie"), (5, "delta"))]


def test_canary_and_batches():
    for batch in (1, 2):
        w = World(four)
        a, b, c, d = (w[n] for n in ("alpha", "bravo", "charlie", "delta"))

        async def go(w=w, a=a, b=b, c=c, d=d, batch=batch):
            out = await w.rollout.start(X, [d.id, c.id, b.id, a.id], canary=c.id, batch=batch,
                                        force=False, by="alice", ip="198.51.100.7")
            assert out["state"] == "running" and out["batch"] == batch, out
            assert [n["name"] for n in out["nodes"]] == ["charlie", "alpha", "bravo", "delta"], \
                "the canary first, then the panel's order"
            assert [n["canary"] for n in out["nodes"]] == [True, False, False, False]
            assert w.file()["state"] == "running" and w.file()["id"] == out["id"]
            await w.clock.run(ended(w.rollout))
            return out["id"]
        rid = w.run(go())
        st = w.rollout.status()
        assert st["state"] == "done" and st["ended_at"], st
        assert set(states(w.rollout).values()) == {"installed"}, states(w.rollout)
        assert all(n["from"] == OLD for n in st["nodes"])
        # the canary alone, waited for; then `batch` at a time
        t_c, t_a, t_b, t_d = (asked_at(n)[0] for n in (c, a, b, d))
        assert t_c < t_a and t_a >= t_c + 30 + 60, (t_c, t_a)
        if batch == 1:
            assert t_a < t_b < t_d, (t_a, t_b, t_d)
        else:
            assert t_a == t_b < t_d, (t_a, t_b, t_d)
        # every request: signed (the stand-in checks), what it says and who asked
        for name, fields, actor in w.cluster.posts:
            assert fields == {"version": X, "rollout": rid, "force": "0"} and actor == "alice", \
                (name, fields, actor)
        # asked_at is the node's own time (its clock is 500 s behind)
        n0 = st["nodes"][0]
        assert abs(n0["asked_at"] - (t_c - 500)) < 1e-6, n0
        assert w.file() == {**st, "format": 1}, "rollout.json has what the status says"
        acts = [x[1] for x in w.audits]
        assert acts == ["update_rollout_start", "update_rollout_end"], acts
        start, end = w.audits
        assert start[0] == "198.51.100.7" and start[3] == "alice" and X in start[2] \
            and "4 node(s)" in start[2] and f"batch {batch}" in start[2], start
        assert "done" in end[2] and "installed 4" in end[2], end
        assert any("charlie (10.0.0.4:8080): installed" in line for line in w.lines), w.lines
        assert not w.notifier.sent
        w.close()
    print("the canary first and alone, then batch 1 / batch 2 in the panel's order; signed "
          "requests with the version, the id, force and who; the node's own clock  OK")


def test_failure_stops_it():
    for outcome, state in (("rolled-back", "rolled-back"), ("early-failed", "failed")):
        w = World(lambda clock, outcome=outcome: [
            Node(clock, "aaaa000000000001", "alpha", "10.0.0.2", outcome=outcome),
            Node(clock, "bbbb000000000002", "bravo", "10.0.0.3"),
            Node(clock, "cccc000000000003", "charlie", "10.0.0.4")])

        async def go(w=w):
            await w.rollout.start(X, [n.id for n in w.peers], batch=2, by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go())
        st = w.rollout.status()
        assert st["state"] == "failed", st
        assert states(w.rollout) == {"alpha": state, "bravo": "skipped", "charlie": "skipped"}
        assert not w["bravo"].asked and not w["charlie"].asked, "nobody else is asked"
        skipped = [n["detail"] for n in st["nodes"] if n["state"] == "skipped"]
        assert all(d == f"not asked after alpha {state.replace('-', ' ')}" for d in skipped), \
            skipped
        assert st["detail"].startswith(f"alpha (10.0.0.2:8080) {state}"), st["detail"]
        assert w.notifier.sent and w.notifier.sent[0][0] == "update_failed" \
            and "alpha" in w.notifier.sent[0][2], w.notifier.sent
        end = w.audits[-1]
        assert end[1] == "update_rollout_end" and ": failed (" in end[2], end
        w.close()
    print("a node rolled back, or failed before the hand-over: nobody else asked, the rest "
          "skipped, update_failed sent  OK")


def test_skips():
    busy = {"ok": False, "error": "busy", "detail": "a capture runs", "busy": ["capture"]}
    w = World(lambda clock: [
        Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
        Node(clock, "bbbb000000000002", "bravo", "10.0.0.3", answers=[
            {"ok": False, "error": "approval-needed", "detail": "verified only by a relay"}]),
        Node(clock, "cccc000000000003", "charlie", "10.0.0.4", answers=[busy, busy]),
        Node(clock, "dddd000000000004", "delta", "10.0.0.5", answers=[busy] * 40)])
    gone, later, never = w["alpha"], w["charlie"], w["delta"]

    async def go():
        await w.rollout.start(X, [n.id for n in w.peers], batch=3, by="alice", ip="local")
        gone.online = False   # (online when the rollout started, gone at its turn)
        await w.clock.run(ended(w.rollout))
    w.run(go())
    st = w.rollout.status()
    assert st["state"] == "done", st
    assert states(w.rollout) == {"alpha": "skipped", "bravo": "skipped",
                                 "charlie": "installed", "delta": "skipped"}, states(w.rollout)
    detail = {n["name"]: n["detail"] for n in st["nodes"]}
    assert detail["alpha"].startswith("offline"), detail
    assert detail["bravo"] == "approval-needed: verified only by a relay", detail
    assert detail["delta"] == "busy for 30 minutes: a capture runs", detail
    t = asked_at(later)
    assert len(t) == 3 and t[1] - t[0] == R.BUSY_RETRY_S and t[2] - t[1] == R.BUSY_RETRY_S, t
    t = asked_at(never)
    assert len(t) == 31 and t[-1] - t[0] == R.BUSY_MAX_S, (len(t), t[-1] - t[0])
    assert not gone.asked, "an offline node is not sent the request"
    assert "skipped 3" in w.audits[-1][2] and "installed 1" in w.audits[-1][2], w.audits[-1]
    assert not w.notifier.sent, "a skip is no failure"
    w.close()
    print("offline at its turn, a refusal, busy (asked again every minute; skipped after half "
          "an hour): skipped, and the rollout is done  OK")


def test_lost_answer():
    """A node that took the request but whose answer did not come (a slow check there, a
    lost reply) is waited for as any node asked; one that never got it is asked again."""
    for answers, asked in ((["lost"], 1), (["none", "lost"], 2)):
        for outcome in ("installed", "rolled-back"):
            w = World(lambda clock, a=answers, o=outcome: [
                Node(clock, "aaaa000000000001", "alpha", "10.0.0.2", answers=a, outcome=o),
                Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])
            a, b = w["alpha"], w["bravo"]
            # (an older failure of the same version there is not this request's outcome)
            a.last = {"id": "2" * 16, "to": X, "state": "failed", "at": 5000.0}

            async def go(w=w):
                await w.rollout.start(X, [n.id for n in w.peers], batch=5, by="alice",
                                      ip="local")
                await w.clock.run(ended(w.rollout))
            w.run(go())
            got = states(w.rollout)
            want = {"alpha": outcome, "bravo": "installed" if outcome == "installed"
                    else "skipped"}
            assert got == want, (got, answers)
            assert len(asked_at(a)) == asked, asked_at(a)
            if outcome == "installed":
                assert asked_at(b)[0] >= asked_at(a)[-1] + 30 + 60, "after alpha runs it"
            w.close()
    # one that answers /api/cluster/local but never the request: skipped after a few tries
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                  answers=["none"] * 9)])

    async def go2():
        await w.rollout.start(X, [w["alpha"].id], by="alice", ip="local")
        await w.clock.run(ended(w.rollout))
    w.run(go2())
    n = w.rollout.status()["nodes"][0]
    assert n["state"] == "skipped" and n["detail"].startswith("offline"), n
    assert len(w["alpha"].asked) == 1 + R.ASK_AGAIN, w["alpha"].asked
    w.close()
    print("an answer that does not come: the node is looked at, waited for when it took the "
          "request (its outcome counts), asked again when not, then skipped  OK")


def test_stop_while_no_answer():
    """A stop while the answer of a node that took the request may still come: a minute more
    at most, and the node is not called offline."""
    w = World(lambda clock: [OwnDownload(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                         own_s=5000.0),
                             Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])

    async def go():
        await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
        t0 = w.clock.t
        await w.clock.run(lambda: w.clock.t >= t0 + 60)
        await w.rollout.stop("bob", "local")
        t1 = w.clock.t
        await w.clock.run(ended(w.rollout))
        assert w.clock.t - t1 <= R.BUSY_RETRY_S + 2 * R.POLL_S, w.clock.t - t1
    w.run(go())
    a, b = w.rollout.status()["nodes"]
    assert a["state"] == "skipped" and a["detail"] == "not asked again: the rollout was " \
        "stopped", a
    assert b["state"] == "skipped" and not w["bravo"].asked, b
    w.close()
    print("a stop while a node downloads the release for itself: a minute more at most  OK")


def test_audit_of_many():
    from ser2netweb.state import AUDIT_FIELD_MAX
    assert R.AUDIT_MAX == AUDIT_FIELD_MAX[2]
    w = World(lambda clock: [Node(clock, f"{i:016x}", f"gateway-{i:02d}", f"10.0.1.{i}")
                             for i in range(1, 41)])

    async def go():
        out = await w.rollout.start(X, [n.id for n in w.peers], batch=3, force=True,
                                    by="alice", ip="local")
        await w.rollout.stop_task()
        return out["id"]
    rid = w.run(go())
    detail = w.audits[0][2]
    assert len(detail) <= R.AUDIT_MAX and detail.startswith(
        f"{X} to 40 node(s); batch 3, forced (rollout {rid}): gateway-01 (10.0.1.1:8080), "), \
        detail
    left = int(detail.rsplit("and ", 1)[1].split()[0])
    assert detail.count("gateway-") + left == 40 and detail.endswith(" more"), detail
    w.close()
    print("the audit record of a rollout to many nodes: batch, forced and the id first, then "
          "the names that fit  OK")


class OwnDownload(Node):
    """A node whose check inside the request found the release and started its own download
    (`own_s` long): the installation was refused as busy, too late for an answer. After it
    its install state is `after`; `gone_s`: how long it does not answer then."""

    def __init__(self, *args, own_s=200.0, after="idle", gone_s=0.0, **kw):
        super().__init__(*args, **kw)
        self.own_s, self.after, self.gone_s, self._own = own_s, after, gone_s, None

    def ask(self, fields, actor):
        if self._own is None:
            self.asked.append((self.clock(), dict(fields), actor))
            self._own, self.install = self.clock(), "downloading"
            return None
        if self.install == "downloading":
            self.asked.append((self.clock(), dict(fields), actor))
            return {"ok": False, "error": "busy", "detail": "it is being downloaded"}
        return super().ask(fields, actor)

    def payload(self):
        if self._own is not None and len(self.asked) == 1:
            t = self.clock() - self._own - self.own_s
            if t >= 0:
                self.install = self.after
            if 0 <= t < self.gone_s:
                return None
        return super().payload()


def test_lost_answer_own_download():
    """"downloading" alone does not say that the node took the request: one that only
    downloads the release for itself is asked again once that ended."""
    for after, own_s in (("idle", 40.0), ("staged", 200.0)):
        w = World(lambda clock, a=after, s=own_s: [
            OwnDownload(clock, "a" * 16, "alpha", "10.0.0.2", own_s=s, after=a),
            Node(clock, "b" * 16, "bravo", "10.0.0.3")])

        async def go(w=w):
            await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go())
        assert states(w.rollout) == {"alpha": "installed", "bravo": "installed"}, \
            [(n["state"], n["detail"]) for n in w.rollout.status()["nodes"]]
        times = asked_at(w["alpha"])
        assert len(times) == 2 and own_s <= times[1] - times[0] <= own_s + 20, times
        w.close()
    # what the node says after "downloading": its installation failed before the hand-over;
    # it went away (its restart may be the installer's) and never came back; it downloads
    # for as long as a busy node is asked
    for kw, want, word, limit in (
            ({"after": "failed"}, "failed", "before the hand-over", 300),
            ({"gone_s": 1e9}, "failed", "no answer within", R.NODE_TIMEOUT_S + 400),
            ({"own_s": 1e9}, "skipped", "busy for", R.BUSY_MAX_S + 200)):
        w = World(lambda clock, kw=kw: [OwnDownload(clock, "a" * 16, "alpha", "10.0.0.2",
                                                    **kw)])
        t0 = w.clock()

        async def go2(w=w):
            await w.rollout.start(X, [w["alpha"].id], by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go2())
        n = w.rollout.status()["nodes"][0]
        assert n["state"] == want and word in n["detail"], (kw, n["state"], n["detail"])
        assert w.clock() - t0 <= limit, (kw, w.clock() - t0)
        w.close()
    print("an answer that does not come from a node that downloads the release for itself: "
          "asked again after it; failed, gone and endless downloads end as such  OK")


def test_skipped_canary():
    """While no node runs the version, one node at a time is asked: a skipped first node
    passes its part on."""
    refusal = {"ok": False, "error": "approval-needed", "detail": "x"}
    for outcome in ("installed", "rolled-back"):
        w = World(lambda clock, o=outcome: [
            Node(clock, "a" * 16, "first", "10.0.0.2", answers=[refusal]),
            *[Node(clock, f"b{i}" + "0" * 14, f"line-{i}", f"10.0.0.{i + 3}", outcome=o)
              for i in range(4)]])

        async def go(w=w):
            await w.rollout.start(X, [n.id for n in w.peers], batch=5, by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go())
        got = states(w.rollout)
        times = [asked_at(w[f"line-{i}"]) for i in range(4)]
        assert got["first"] == "skipped" and got["line-0"] == outcome, got
        firsts = [n["name"] for n in w.rollout.status()["nodes"] if n["canary"]]
        assert firsts == ["line-0"], firsts
        if outcome == "installed":
            assert times[1][0] >= times[0][0] + 90 and times[1] == times[2] == times[3], times
        else:
            assert times[1:] == [[], [], []], times
        w.close()
    print("the first node skipped: the next one is updated alone, the others wait for it  OK")


def test_stop():
    w = World(lambda clock: [
        Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
        Node(clock, "cccc000000000003", "charlie", "10.0.0.4",
             answers=[{"ok": False, "error": "busy", "detail": "a replay runs"}] * 5),
        Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])
    a, b, c = w["alpha"], w["bravo"], w["charlie"]

    async def go():
        await w.rollout.start(X, [a.id, c.id, b.id], by="alice", ip="local")
        await w.clock.run(lambda: states(w.rollout)["alpha"] == "installed")
        await w.clock.run(lambda: bool(c.asked))           # charlie: busy, asked again soon
        out = await w.rollout.stop("bob", "203.0.113.9")
        assert out["state"] == "stopping" and out["detail"] == "stopped by bob", out
        again = await w.rollout.stop("bob", "203.0.113.9")
        assert again["state"] == "stopping"
        await w.clock.run(ended(w.rollout))
    w.run(go())
    st = w.rollout.status()
    assert st["state"] == "stopped", st
    assert states(w.rollout) == {"alpha": "installed", "charlie": "skipped", "bravo": "skipped"}
    assert not b.asked and len(c.asked) == 1, "after the stop no other node is asked"
    assert [x[1] for x in w.audits] == ["update_rollout_start", "update_rollout_stop",
                                        "update_rollout_end"], w.audits
    assert w.audits[1][0] == "203.0.113.9" and w.audits[1][3] == "bob"
    assert "stopped" in w.audits[2][2]
    w.close()

    # a stop while a node is asked: it is waited for
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
                             Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])

    async def go2():
        await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
        await w.clock.run(lambda: bool(w["alpha"].asked))
        await w.rollout.stop("bob", "local")
        await w.clock.run(ended(w.rollout))
    w.run(go2())
    assert w.rollout.status()["state"] == "stopped"
    assert states(w.rollout) == {"alpha": "installed", "bravo": "skipped"}, states(w.rollout)
    w.close()
    print("stop: the nodes asked already are waited for, no other is asked; one waiting to "
          "be asked again is not  OK")


def test_this_node_last():
    for outcome in ("installed", "rolled-back"):
        w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2")])
        a = w["alpha"]

        async def go(w=w, a=a):
            out = await w.rollout.start(X, [ME, a.id], force=True, by="alice",
                                        ip="198.51.100.7")
            assert [n["name"] for n in out["nodes"]] == ["alpha", "coordinator"], out
            assert out["nodes"][1]["self"] and not out["nodes"][1]["canary"]
            await w.clock.run(lambda: states(w.rollout)["coordinator"] == "installing")
            for _ in range(50):
                await asyncio.sleep(0)
            assert not w.rollout._task.done(), "it waits for the restart"
            await w.rollout.stop_task()   # ... ser2netweb stops: the installer restarts it
        w.run(go())
        rid = w.rollout.status()["id"]
        call = w.updates.calls[0]
        assert call == {"version": X, "by": f"rollout {rid} (alice)", "force": True,
                        "ip": "198.51.100.7"}, call
        assert w.file()["state"] == "running" and states(w.rollout)["alpha"] == "installed"
        own = next(n for n in w.file()["nodes"] if n["self"])
        assert own["state"] == "installing", own

        # the new process: its UpdateChecker reports how its update ended
        w.clock.t += 90
        w.state.started_at = w.clock.t
        w.updates = Updates(offered=None)
        w.state.updates = w.updates
        w.updates._last = {"id": "2" * 16, "from": OLD, "to": X, "state": outcome,
                           "detail": "" if outcome == "installed" else "mapping m1 does not run",
                           "at": w.clock.t + 30}
        kept = R.__version__
        R.__version__ = X if outcome == "installed" else OLD
        try:
            w.rollout = w.new_rollout()

            async def after(w=w):
                await w.rollout.resume()
                assert w.rollout.running()
                await w.clock.run(ended(w.rollout))
            w.run(after())
        finally:
            R.__version__ = kept
        st = w.rollout.status()
        if outcome == "installed":
            assert st["state"] == "done" and states(w.rollout)["coordinator"] == "installed", st
        else:
            assert st["state"] == "failed", st
            own = next(n for n in st["nodes"] if n["self"])
            assert own["state"] == "rolled-back" and own["detail"] == "mapping m1 does not run"
        assert any(f"rollout {rid} of ser2netweb {X} goes on after the start" in line
                   for line in w.lines)
        w.close()

    # this node's own install refused (not busy): skipped
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2")])
    w.updates.refusals = [InstallRefused("approval-needed", "not verified by this node")]

    async def refused():
        await w.rollout.start(X, [ME, w["alpha"].id], by="alice", ip="local")
        await w.clock.run(ended(w.rollout))
    w.run(refused())
    assert w.rollout.status()["state"] == "done"
    own = next(n for n in w.rollout.status()["nodes"] if n["self"])
    assert own["state"] == "skipped" and own["detail"] == \
        "approval-needed: not verified by this node", own
    w.close()
    print("this node last: its own install (by the rollout, from the admin's address, "
          "forced); after the restart rollout.json and UpdateChecker.last() decide it "
          "(installed / rolled back); refused: skipped  OK")


def test_resume_waits_again():
    w = World(lambda clock: [
        Node(clock, "aaaa000000000001", "alpha", "10.0.0.2", restart_s=300),
        Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])
    a = w["alpha"]

    async def go():
        await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
        await w.clock.run(lambda: bool(a.asked))
        await w.rollout.stop_task()   # this node restarts (whatever for)
    w.run(go())
    assert w.file()["state"] == "running" and states(w.rollout)["alpha"] == "asked"
    w.clock.t += 60
    w.rollout = w.new_rollout()

    async def after():
        await w.rollout.resume()
        await w.clock.run(ended(w.rollout))
    w.run(after())
    assert w.rollout.status()["state"] == "done", w.rollout.status()
    assert states(w.rollout) == {"alpha": "installed", "bravo": "installed"}
    assert len(a.asked) == 1, "an asked node is waited for again, not asked again"
    w.close()

    # a node asked before the restart that never says anything: its timeout counts from
    # its "at"
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                  outcome="hang")])

    async def go2():
        await w.rollout.start(X, [w["alpha"].id], by="alice", ip="local")
        await w.clock.run(lambda: bool(w["alpha"].asked))
        await w.rollout.stop_task()
    w.run(go2())
    at = w.file()["nodes"][0]["at"]
    w.clock.t = at + R.NODE_TIMEOUT_S - 100
    w.rollout = w.new_rollout()

    async def after2():
        await w.rollout.resume()
        await w.clock.run(ended(w.rollout))
    w.run(after2())
    st = w.rollout.status()
    assert st["state"] == "failed" and st["nodes"][0]["state"] == "failed", st
    assert st["nodes"][0]["detail"] == "no answer within 20 minutes", st["nodes"][0]
    assert at + R.NODE_TIMEOUT_S <= w.clock.t < at + R.NODE_TIMEOUT_S + R.POLL_S + 1, \
        (w.clock.t - at)
    w.close()
    print("after a restart of this node the nodes asked are waited for again (not asked "
          "again), their timeout from their \"at\"; then it goes on  OK")


def test_timeout():
    w = World(lambda clock: [
        Node(clock, "aaaa000000000001", "alpha", "10.0.0.2", outcome="hang"),
        Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])

    async def go():
        await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
        await w.clock.run(ended(w.rollout))
    w.run(go())
    st = w.rollout.status()
    assert st["state"] == "failed" and states(w.rollout) == {"alpha": "failed",
                                                             "bravo": "skipped"}, st
    t0 = asked_at(w["alpha"])[0]
    assert t0 + R.NODE_TIMEOUT_S <= st["ended_at"] <= t0 + R.NODE_TIMEOUT_S + R.POLL_S
    w.close()
    print(f"a node that decides nothing within {R.NODE_TIMEOUT_S / 60:.0f} minutes: failed, "
          "\"no answer\"  OK")


# ---------------------------------------------------------------------------- who can
def test_eligible_and_refusals():
    w = World(lambda clock: [
        Node(clock, "aaaa000000000001", "ok", "10.0.0.2"),
        Node(clock, "bbbb000000000002", "gone", "10.0.0.3", online=False),
        Node(clock, "cccc000000000003", "unsigned", "10.0.0.4", signed=False),
        Node(clock, "dddd000000000004", "old", "10.0.0.5", caps=["control", "edit"]),
        Node(clock, "eeee000000000005", "off", "10.0.0.6", mode="off"),
        Node(clock, "ffff000000000006", "pip", "10.0.0.7", restarts=False),
        Node(clock, "0000000000000007", "current", "10.0.0.8", version=X),
        Node(clock, "1111000000000008", "closed", "10.0.0.9", peer_install=False)])
    ok = w["ok"]
    got = w.run(w.rollout.eligible(X))
    # (an offline node is known by the id its fleet-view target has: none here)
    want = {ME: "", ok.id: "", "cccc000000000003": R.WHY_NOT["unsigned"],
            "dddd000000000004": R.WHY_NOT["old"], "eeee000000000005": R.WHY_NOT["off"],
            "ffff000000000006": R.WHY_NOT["no-restart"],
            "0000000000000007": R.WHY_NOT["current"],
            "1111000000000008": R.WHY_NOT["not-allowed"]}
    assert got == want, {k: (got.get(k), want.get(k)) for k in set(got) | set(want)
                         if got.get(k) != want.get(k)}
    w["gone"].target["id"] = "bbbb000000000002"
    assert w.run(w.rollout.eligible(X))["bbbb000000000002"] == R.WHY_NOT["offline"]
    assert w.cluster.forgot >= len(w.peers), "eligibility is decided on fresh answers"
    # this node: offered, installable, restarting, older
    w.updates.offered_version = None
    assert w.run(w.rollout.eligible(X))[ME] == R.WHY_NOT["not-offered"]
    w.updates.offered_version, w.updates.available = X, False
    assert w.run(w.rollout.eligible(X))[ME] == R.WHY_NOT["not-installable"]
    w.updates.available, w.updates.restarts = True, False
    assert w.run(w.rollout.eligible(X))[ME] == R.WHY_NOT["no-restart"]
    w.updates.restarts, w.updates.mode = True, "off"
    assert w.run(w.rollout.eligible(X))[ME] == R.WHY_NOT["off"]
    w.updates.mode = "download"

    def refused(code, *args, **kw):
        try:
            w.run(w.rollout.start(*args, by="alice", ip="local", **kw))
        except R.RolloutRefused as e:
            assert e.code == code, (code, e.code, str(e))
            return e
        raise AssertionError(f"not refused: {args} {kw}")

    e = refused("not-eligible", X, [ok.id, "dddd000000000004", "nosuchnode000000"])
    assert e.nodes == {"dddd000000000004": R.WHY_NOT["old"],
                       "nosuchnode000000": "not a node of this cluster"}, e.nodes
    refused("not-eligible", X, [])
    refused("not-found", "99.0.0", [ok.id])
    refused("not-eligible", X, [ok.id], canary="1111000000000008")
    e = refused("not-eligible", X, [ok.id, ME], canary=ME)
    assert e.nodes == {ME: "this node updates itself last"}, e.nodes
    w.state.config.cluster.enabled = False
    refused("cluster-off", X, [ok.id])
    w.state.config.cluster.enabled = True
    assert not w.audits and w.file() is None, "a refused start changes nothing"

    # one at a time; this node alone is its own canary
    async def busy():
        await w.rollout.start(X, [ME], by="alice", ip="local")
        try:
            await w.rollout.start(X, [ok.id], by="alice", ip="local")
        except R.RolloutRefused as e:
            assert e.code == "busy", e.code
        else:
            raise AssertionError("a second rollout started")
        assert w.rollout.status()["nodes"][0]["canary"]
        await w.rollout.stop_task()
    w.run(busy())
    # a version some node found counts, also when this node offers none
    w.updates.offered_version = None
    assert R.candidates(w.run(w.rollout.survey())) == [X]
    assert R.default_version([{"self": True, "offered": "9.0.0"},
                              {"self": False, "updates": {"state": "available",
                                                          "latest": "9.1.0"}}]) == "9.0.0"
    assert R.default_version([{"self": True, "offered": ""},
                              {"self": False, "updates": {"state": "available",
                                                          "latest": "9.1.0"}},
                              {"self": False, "updates": {"state": "rejected",
                                                          "latest": "9.2.0"}},
                              {"self": False, "updates": {"state": "unverified",
                                                          "latest": "9.0.5"}}]) == "9.1.0"
    w.close()
    print("eligibility: offline, unsigned, before 3.3.0, off, no restart, current, not "
          "allowed; this node: not offered / not installable; start()'s refusals; one at a "
          "time  OK")


def test_read_updates():
    assert R.read_updates(None) == {} and R.read_updates("x") == {}
    older = R.read_updates({"mode": "notify", "state": "available", "latest": X, "kind": "patch"})
    assert older == {"mode": "notify", "state": "available", "latest": X, "kind": "patch",
                     "install": "", "auto": "", "restarts": False, "approval": False,
                     "peer_install": False, "last": None, "ring": "",
                     # (3.5.0's Fleet updates page: what an older node does not say)
                     "ring_wait_days": -1, "peer_manage": False, "how": None}, older
    how = R.read_updates({"how": {"kind": "docker", "label": "x" * 99,
                                  "commands": ["docker compose pull", 3, "y" * 400]},
                          "ring_wait_days": 61, "peer_manage": "yes"})
    assert how["how"] == {"kind": "docker", "label": "x" * 80,
                          "commands": ["docker compose pull", "y" * 300]}, how
    assert how["ring_wait_days"] == -1 and how["peer_manage"] is False, how
    odd = R.read_updates({"mode": 3, "restarts": "yes", "peer_install": 1, "state": "x" * 99,
                          "last": {"to": X, "state": "installed", "at": "soon", "id": None}})
    assert odd["mode"] == "" and odd["restarts"] is False and odd["peer_install"] is False
    assert len(odd["state"]) == 40 and odd["last"] == {"id": "", "to": X,
                                                       "state": "installed", "at": None}
    assert R.valid({"id": "nothex", "version": X, "state": "running", "nodes": []}) is None
    print("read_updates: an older node's answer and nonsense read as not eligible  OK")


def test_broken_run():
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
                             Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])

    async def post_peer(*args, **kw):
        raise RuntimeError("a bug")
    w.cluster.post_peer = post_peer

    async def go():
        await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
        await w.clock.run(ended(w.rollout))
    w.run(go())
    st = w.rollout.status()
    assert st["state"] == "failed" and st["detail"] == \
        "the rollout's run stopped: RuntimeError: a bug", st
    assert {n["state"] for n in st["nodes"]} == {"skipped"}, st["nodes"]
    assert not w.rollout.running() and w.file()["state"] == "failed"
    assert any("its run stopped: RuntimeError: a bug" in line for line in w.lines)
    w.close()
    print("an error in the run ends the rollout as failed (not running for good)  OK")


def test_unreadable_file():
    w = World()
    os.makedirs(install.updates_dir(w.data_dir), exist_ok=True)
    with open(w.rollout.path, "w", encoding="utf-8") as fh:
        json.dump({"format": 1, "id": "0123456789abcdef", "version": X, "state": "running",
                   "nodes": [{"id": "x", "state": "dancing"}]}, fh)
    w.run(w.rollout.resume())
    assert w.rollout.status() == {"state": "none"} and not w.rollout.running()
    w.close()
    print("a rollout.json that makes no sense is not continued  OK")


if __name__ == "__main__":
    test_canary_and_batches()
    test_failure_stops_it()
    test_skips()
    test_lost_answer()
    test_lost_answer_own_download()
    test_stop_while_no_answer()
    test_audit_of_many()
    test_skipped_canary()
    test_stop()
    test_this_node_last()
    test_resume_waits_again()
    test_timeout()
    test_eligible_and_refusals()
    test_read_updates()
    test_broken_run()
    test_unreadable_file()
    print("\nPASS: the fleet rollout of an update")
