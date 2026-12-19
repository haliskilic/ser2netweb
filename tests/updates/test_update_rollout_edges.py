"""A fleet rollout's edges (ser2netweb/updates/rollout.py), with test_update_rollout.py's
stand-ins (its cluster, nodes, UpdateChecker and virtual clock: a run of an hour takes a
moment).

  * why_not: this node that runs the version already; start(): more than NODES_MAX nodes,
    a remote node of the Fleet updates page that is this node or a chosen cluster node
    ("twice");
  * the run: the LAN cluster turned off meanwhile (the next node skipped), a node gone from
    the cluster at its turn (skipped, offline), a node whose update failed (its last
    installation says so: the rollout fails), an error while a node is asked (that node
    failed, not waited for);
  * this node's own installation: busy (tried again a minute later, taken then; skipped
    after a stop or half an hour), failed before the hand-over (its install state), after
    a restart: failed by UpdateChecker.last(), or the old version running again;
  * stop() with no run under way (after a shutdown): the nodes asked are waited for, the
    rest skipped; a stop wakes the real sleep (_nap) at once, not after a minute;
  * rollout.json that can't be written: one warning, the rollout goes on; again after it
    could be written once more; a failure while it ends is in the log (not lost);
  * no rollout: _run, _end and _save do nothing.

Run: python3 tests/updates/test_update_rollout_edges.py
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.updates.test_update_rollout import ME, OLD, X, Node, Updates, World, ended, states

from ser2netweb.updates import install
from ser2netweb.updates import rollout as R
from ser2netweb.updates.service import InstallRefused

BUSY = {"ok": False, "error": "busy", "detail": "a capture runs"}


def two(clock):
    return [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
            Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")]


def three(clock):
    return two(clock) + [Node(clock, "cccc000000000003", "charlie", "10.0.0.4")]


def detail_of(r, name):
    return next(n["detail"] for n in r.status()["nodes"] if n["name"] == name)


def refused(w, code, *args, **kw):
    try:
        w.run(w.rollout.start(*args, by="alice", ip="local", **kw))
    except R.RolloutRefused as e:
        assert e.code == code, (code, e.code, str(e))
        return e
    raise AssertionError(f"not refused: {args} {kw}")


class Fleet:
    """The Fleet updates page as a rollout sees it: remote nodes' rows."""

    def __init__(self, rows):
        self.rows = rows

    async def rollout_rows(self, fresh=False):
        return [dict(r) for r in self.rows]


def remote_row(nid, instance):
    return {"id": R.REMOTE + nid, "name": "far-" + nid, "self": False, "remote": nid,
            "addr": "192.0.2.10:8443", "url": "https://192.0.2.10:8443", "online": True,
            "signed": True, "version": OLD, "caps": [R.CAP],
            "updates": R.read_updates({"mode": "download", "state": "available", "latest": X,
                                       "restarts": True, "peer_install": True}),
            "may_install": True, "token_install": True, "instance": instance, "target": None}


# ---------------------------------------------------------------------------- start
def test_refusals():
    me = {"self": True, "version": X, "updates": {"mode": "download", "restarts": True},
          "available": True, "offered": X}
    assert R.why_not(me, X) == "current"
    assert R.why_not({**me, "version": OLD}, X) == ""
    w = World(two)
    try:
        a = w["alpha"]
        many = [a.id] + [f"{i:016x}" for i in range(R.NODES_MAX)]
        e = refused(w, "not-eligible", X, many)
        assert str(e) == f"at most {R.NODES_MAX} nodes at a time" and not e.nodes, e
        # a remote node that is this node, or a cluster node chosen too: once only
        w.state.fleet = Fleet([remote_row("f1", ME), remote_row("f2", a.id),
                               remote_row("f3", "ffff00000000000f")])
        e = refused(w, "not-eligible", X, [ME, a.id, "fleet:f1", "fleet:f2", "fleet:f3"])
        assert e.nodes == {"fleet:f1": R.WHY_NOT["twice"], "fleet:f2": R.WHY_NOT["twice"]}, \
            e.nodes
        # a remote node alone is not twice, also while the LAN cluster is off
        w.state.config.cluster.enabled = False

        async def alone():
            out = await w.rollout.start(X, ["fleet:f1"], by="alice", ip="local")
            await w.rollout.stop_task()
            return out
        out = w.run(alone())
        assert [n["id"] for n in out["nodes"]] == ["fleet:f1"] and out["nodes"][0]["remote"]
        assert [a[1] for a in w.audits] == ["update_rollout_start"], w.audits
    finally:
        w.close()
    print("why_not: this node at the version already: current; start(): more than "
          f"{R.NODES_MAX} nodes, a remote node that is this node or a chosen cluster node "
          "(twice) refused  OK")


# ---------------------------------------------------------------------------- the run
def test_cluster_off_and_node_gone():
    w = World(three)
    try:
        a, b, c = w["alpha"], w["bravo"], w["charlie"]

        async def go():
            await w.rollout.start(X, [a.id, b.id, c.id], by="alice", ip="local")
            await w.clock.run(lambda: bool(a.asked))
            del w.cluster.nodes[c.addr]                 # charlie leaves the cluster
            await w.clock.run(lambda: states(w.rollout)["bravo"] != "waiting")
            await w.clock.run(ended(w.rollout))
        w.run(go())
        assert states(w.rollout) == {"alpha": "installed", "bravo": "installed",
                                     "charlie": "skipped"}, states(w.rollout)
        assert detail_of(w.rollout, "charlie") == "offline: it did not answer (signed)"
        assert not c.asked and w.rollout.status()["state"] == "done"
    finally:
        w.close()

    w = World(three)
    try:
        a, b, c = w["alpha"], w["bravo"], w["charlie"]

        async def go2():
            await w.rollout.start(X, [a.id, b.id, c.id], by="alice", ip="local")
            await w.clock.run(lambda: bool(a.asked))
            w.state.config.cluster.enabled = False      # an admin turns the cluster off
            await w.clock.run(ended(w.rollout))
        w.run(go2())
        assert states(w.rollout) == {"alpha": "installed", "bravo": "skipped",
                                     "charlie": "skipped"}, states(w.rollout)
        assert {detail_of(w.rollout, n) for n in ("bravo", "charlie")} == {
            "the LAN cluster is off on this node"}
        assert not b.asked and not c.asked
    finally:
        w.close()
    print("the run: a node gone from the cluster at its turn: skipped (offline); the LAN "
          "cluster turned off: the next nodes skipped, not asked  OK")


def test_peer_failed_and_error_while_asked():
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                  outcome="failed"),
                             Node(clock, "bbbb000000000002", "bravo", "10.0.0.3")])
    try:
        async def go():
            await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go())
        st = w.rollout.status()
        assert st["state"] == "failed" and states(w.rollout) == {"alpha": "failed",
                                                                 "bravo": "skipped"}, st
        assert detail_of(w.rollout, "alpha") == \
            f"the update to {X} failed (its Settings → Updates and log say why)"
        assert w.notifier.sent and w.notifier.sent[0][0] == "update_failed"
    finally:
        w.close()

    w = World(two)
    try:
        a = w["alpha"]
        answer = w.cluster.fetch_peer

        async def fetch_peer(t, timeout=2.5):
            if a.asked:
                raise RuntimeError("a bug")
            return await answer(t, timeout)
        w.cluster.fetch_peer = fetch_peer

        async def go2():
            await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
        w.run(go2())
        st = w.rollout.status()
        assert st["state"] == "failed" and st["detail"] == \
            "the rollout's run stopped: RuntimeError: a bug", st
        assert states(w.rollout) == {"alpha": "failed", "bravo": "skipped"}, states(w.rollout)
        assert detail_of(w.rollout, "alpha") == "not waited for: the rollout's run stopped"
        assert detail_of(w.rollout, "bravo") == "not asked: the rollout's run stopped"
        assert w.file()["state"] == "failed"
    finally:
        w.close()
    print("a node's last installation failed: the rollout fails; an error while a node is "
          "asked: that node failed (not waited for), the rest not asked  OK")


# ---------------------------------------------------------------------------- this node
def test_own_busy():
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2")])
    try:
        w.updates.refusals = [InstallRefused("busy", "a capture runs")] * 2

        async def go():
            await w.rollout.start(X, [w["alpha"].id, ME], by="alice", ip="local")
            await w.clock.run(lambda: states(w.rollout)["coordinator"] == "installing")
            await w.rollout.stop_task()
        w.run(go())
        times = [c["version"] for c in w.updates.calls]
        assert times == [X, X, X], w.updates.calls
        own = next(n for n in w.file()["nodes"] if n["self"])
        assert own["state"] == "installing" and own["detail"] == "", own
        said = [line for line in w.lines if "coordinator" in line and "busy" in line]
        assert len(said) == 1 and "busy: a capture runs; tried again in a minute" in said[0], said
    finally:
        w.close()

    # busy, then stopped: skipped; busy for half an hour: skipped with its reason
    for stop in (True, False):
        w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2")])
        try:
            w.updates.refusals = [InstallRefused("busy", "a replay runs")] * 100

            async def go2(w=w, stop=stop):
                await w.rollout.start(X, [w["alpha"].id, ME], by="alice", ip="local")
                await w.clock.run(lambda: detail_of(w.rollout, "coordinator").startswith("busy"))
                if stop:
                    await w.rollout.stop("bob", "local")
                await w.clock.run(ended(w.rollout))
            w.run(go2())
            want = "not asked: the rollout was stopped" if stop else "busy: a replay runs"
            assert detail_of(w.rollout, "coordinator") == want, w.rollout.status()
            assert states(w.rollout)["coordinator"] == "skipped"
            assert w.rollout.status()["state"] == ("stopped" if stop else "done")
            assert len(w.updates.calls) == (1 if stop else 1 + R.BUSY_MAX_S / R.BUSY_RETRY_S), \
                len(w.updates.calls)
        finally:
            w.close()
    print("this node busy: tried again a minute later and taken; skipped after a stop, or "
          "after half an hour with its reason  OK")


def _own_until_installing(w):
    """A rollout of this node alone, until its installation has started; then ser2netweb
    stops (the installer restarts it)."""
    async def go():
        await w.rollout.start(X, [ME], by="alice", ip="local")
        await w.clock.run(lambda: states(w.rollout)["coordinator"] == "installing")
        await w.rollout.stop_task()
    w.run(go())


def _restart(w, last, version):
    """This node restarts: a new process, its UpdateChecker says `last`, it runs
    `version`; the rollout goes on (resume) to its end."""
    w.clock.t += 90
    w.state.started_at = w.clock.t
    w.updates = Updates(offered=None)
    w.state.updates = w.updates
    w.updates._last = last
    kept = R.__version__
    R.__version__ = version
    try:
        w.rollout = w.new_rollout()

        async def after():
            await w.rollout.resume()
            await w.clock.run(ended(w.rollout))
        w.run(after())
    finally:
        R.__version__ = kept


def test_own_verdicts():
    # failed before the hand-over: its install state says so
    w = World()
    try:
        async def go():
            await w.rollout.start(X, [ME], by="alice", ip="local")
            await w.clock.run(lambda: states(w.rollout)["coordinator"] == "installing")
            w.updates.state, w.updates.detail = "failed", "download: HTTP 404"
            await w.clock.run(ended(w.rollout))
        w.run(go())
        assert states(w.rollout) == {"coordinator": "failed"}
        assert detail_of(w.rollout, "coordinator") == "download: HTTP 404"
        assert w.rollout.status()["state"] == "failed"
    finally:
        w.close()

    # after the restart: its last installation failed (with its reason or without); or the
    # old version runs again (no last installation, one of another version, one undated)
    again = f"ser2netweb {OLD} runs again after the update to {X} was handed over"
    for last, want in (
            ({"to": X, "state": "failed", "detail": ""}, f"the update to {X} failed"),
            ({"to": X, "state": "failed", "detail": "the new version did not start"},
             "the new version did not start"),
            (None, again),
            ({"to": "0.0.1", "state": "installed"}, again),
            ({"to": X, "state": "failed", "detail": "x", "at": None}, again)):
        w = World()
        try:
            _own_until_installing(w)
            if last is not None and "at" not in last:
                last = {**last, "at": w.clock.t + 60}
            _restart(w, last, OLD)
            st = w.rollout.status()
            assert st["state"] == "failed" and states(w.rollout) == {"coordinator": "failed"}, st
            assert detail_of(w.rollout, "coordinator") == want, (last, st["nodes"])
            assert w.notifier.sent[-1][0] == "update_failed"
        finally:
            w.close()
    print("this node: failed before the hand-over (its install state); after a restart, failed "
          "by its last installation or because the old version runs again  OK")


# ---------------------------------------------------------------------------- stop, sleep
def test_stop_after_shutdown():
    w = World(two)
    try:
        a, b = w["alpha"], w["bravo"]

        async def go():
            await w.rollout.start(X, [a.id, b.id], by="alice", ip="local")
            await w.clock.run(lambda: bool(a.asked))
            await w.rollout.stop_task()                 # no run under way now
            assert w.rollout.running()
            out = await w.rollout.stop("bob", "203.0.113.9")
            assert out["state"] == "stopping", out
            await w.clock.run(ended(w.rollout))
        w.run(go())
        assert w.rollout.status()["state"] == "stopped"
        assert states(w.rollout) == {"alpha": "installed", "bravo": "skipped"}
        assert detail_of(w.rollout, "bravo") == "not asked: the rollout was stopped"
        assert len(a.asked) == 1 and not b.asked
        assert [x[1] for x in w.audits] == ["update_rollout_start", "update_rollout_stop",
                                            "update_rollout_end"], w.audits
    finally:
        w.close()
    print("stop() with no run under way: the node asked is waited for, the rest skipped  OK")


def test_stop_wakes_the_sleep():
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                  answers=[BUSY] * 5)])
    try:
        w.rollout.sleep = w.rollout._nap   # (real time: asked again in a minute)
        # rollout.json written in a thread, as the real offload does: a stop's own save lets
        # the loop go on before it wakes the sleep. (With the World's inline offload a stop
        # in the very loop turn the rollout began its sleep found no one waiting yet on
        # Python 3.10 / 3.11, whose wait_for() waits in a task of its own: the wake was lost
        # and the sleep ran its minute.)
        w.rollout.offload = asyncio.to_thread
        a = w["alpha"]

        async def go():
            await w.rollout._nap(0)            # (no run: a plain sleep)
            await w.rollout.start(X, [a.id], by="alice", ip="local")
            end = time.monotonic() + 10
            while not (a.asked and detail_of(w.rollout, "alpha").startswith("busy")):
                assert time.monotonic() < end, "never asked"
                await asyncio.sleep(0.01)
            t0 = time.monotonic()
            await w.rollout.stop("bob", "local")
            while w.rollout.running():
                assert time.monotonic() - t0 < 10, "the stop did not end the sleep"
                await asyncio.sleep(0.01)
            return time.monotonic() - t0
        took = w.run(go())
        assert took < R.BUSY_RETRY_S / 2, took
        assert states(w.rollout) == {"alpha": "skipped"} and len(a.asked) == 1
        assert detail_of(w.rollout, "alpha") == "not asked: the rollout was stopped"
        assert w.rollout.status()["state"] == "stopped"
    finally:
        w.close()
    print("a stop wakes the rollout's sleep at once (not a minute later)  OK")


# ---------------------------------------------------------------------------- the file
def test_file_errors():
    w = World(two)
    try:
        fail = [True]

        async def offload(fn, *args):
            if fail[0] and fn == w.rollout._write:
                raise OSError(28, "No space left on device")
            return fn(*args)
        w.rollout.offload = offload
        warning = (f"WARNING: updates: {install.ROLLOUT_FILE} could not be written (No space "
                   "left on device): after a restart the rollout is not continued")

        async def go():
            await w.rollout.start(X, [n.id for n in w.peers], by="alice", ip="local")
            assert w.lines.count(warning) == 1 and w.file() is None
            await w.rollout._save()
            assert w.lines.count(warning) == 1, "said once"
            fail[0] = False
            await w.rollout._save()
            assert w.file()["state"] == "running", "written again"
            fail[0] = True
            await w.rollout._save()
            assert w.lines.count(warning) == 2, "said again after a write that worked"
            await w.clock.run(ended(w.rollout))
        w.run(go())
        assert w.rollout.status()["state"] == "done", "the rollout goes on"
        assert w.lines.count(warning) == 2 and w.file()["state"] == "running", \
            "the last write that worked"
    finally:
        w.close()

    # a failure while the rollout ends is in the log
    w = World(lambda clock: [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2",
                                  outcome="rolled-back")])
    try:
        def emit(*args, **kw):
            raise RuntimeError("the mail server is down")
        w.notifier.emit = emit

        async def go2():
            await w.rollout.start(X, [w["alpha"].id], by="alice", ip="local")
            await w.clock.run(ended(w.rollout))
            for _ in range(20):
                await asyncio.sleep(0)
        w.run(go2())
        assert w.rollout.status()["state"] == "failed" and w.file()["state"] == "failed"
        assert any(line == "WARNING: updates: the rollout stopped: RuntimeError: the mail "
                   "server is down" for line in w.lines), w.lines[-3:]
    finally:
        w.close()

    # no rollout: nothing to run, end or save
    w = World()
    try:
        r = w.rollout

        async def nothing():
            await r._run()
            await r._end()
            await r._save()
        w.run(nothing())
        assert r.status() == {"state": "none"} and r.brief() is None
        assert not os.path.exists(r.path) and not w.lines and not w.audits
    finally:
        w.close()
    print("rollout.json that can't be written: one warning (again after a write that worked), "
          "the rollout goes on; a failure at its end is logged; no rollout: nothing done  OK")


def main():
    test_refusals()
    test_cluster_off_and_node_gone()
    test_peer_failed_and_error_while_asked()
    test_own_busy()
    test_own_verdicts()
    test_stop_after_shutdown()
    test_stop_wakes_the_sleep()
    test_file_errors()
    print("\nPASS: the fleet rollout's edges")


if __name__ == "__main__":
    main()
