"""Update rings (ser2netweb/updates/policy.py: ring_gate, observe; service.py: _ring_look):
a node in the early ring takes a release as it comes; one in the main ring (the default)
installs it by itself (the mode auto) only once the cluster's early-ring nodes run it well and
updates.ring_wait_days have passed.

  * the gate, pure: the defaults (main ring, no wait, no early-ring node) open at once; the
    early ring is never held up; what an early-ring node shows of a release (healthy by its
    check of itself or updated another way, and up RING_SETTLE_S: a crash loop never is;
    checking, installing, behind, failed, rolled back, shared, silent); every early-ring
    node heard from within a day must run it well (waiting_for); one silent longer is not
    waited for but listed, unless it went silent while it installed the release or checked
    itself after it (held); an early ring that is only silent opens nothing; a week of
    silence forgets a node; a failure or a rollback holds the release, remembered per
    version, also when seen only in the node's list of failed versions after it went on to
    a newer one (no proof then); only a later installation of it on that node that held
    lifts it, whatever its ring; an id several nodes use keeps it waiting; the days count
    from the first early-ring node seen running it (or a newer one) well, else from when
    this node found it; the cluster off: no node waited for, a failure still holds; a clock
    set back, times stored ahead of the clock; a node's answer as the ring reads it (no
    cap: no ring) and the record as the state file keeps it (whatever it holds);
  * decide(): waiting-ring after the approval and the download, before the window; an
    approval does not open the gate;
  * the checker with stand-in cluster nodes (signed answers only; a node before 3.5.0 has
    no ring): waiting for the early ring, then the days, then installed by itself, with the
    log and audit lines (update_ring_open, update_ring_hold); a rollback holds the release
    across the node's silence and a restart of this node (update-state.json); an admin's
    Install and a fleet rollout's request are not held; one silent while installing holds
    it; a minor release approved still waits ("once approved"); the mode notify shows the
    gate and installs nothing; an early node asks nobody; the cluster off asks nobody; the
    versions that failed here go to the cluster without their reasons;
  * how often the nodes are asked: a main-ring node in the mode auto at most every 15
    minutes (hourly while the ring changes nothing) and once more just before an install;
    the mode notify only when a page asks (its loop never), at most every 15 minutes; an
    early-ring node never;
  * REST (API 1.8.0, feature update-rings): install.auto.ring, the state waiting-ring, in
    openapi.json; /api/cluster/local: the cap update-rings and updates.ring;
  * the pages: Settings -> Updates' ring fields (saved, refused, written to config.json only
    when not the default), the notice ("installs it on <date>", what it waits for, held) in
    Settings and the dashboard's banner, in Turkish too; the fleet view's Ring column with
    the early ring's nodes first;
  * two real nodes in this process (uvicorn on 127.0.0.1, manual peers, signed): the main
    node waits for the early one, is held by its rollback (remembered when the early node
    moves to the main ring), and installs the next release once the early node runs it.

Run: python3 tests/updates/test_update_rings.py
"""
import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import types

import uvicorn
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, _close_loggers, cookies
from tests._fake_github import FakeGitHub
from tests._server import Browser, free_port

from ser2netweb import __version__, i18n, layout
from ser2netweb.config import AppConfig, ConfigStore, UpdateSettings, UpdateWindow
from ser2netweb.state import LOG_STDOUT_ENV, AppState
from ser2netweb.updates import howto, install, policy, service
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth
from ser2netweb.web.routes import cluster as cluster_routes
from ser2netweb.web.routes import updates as updates_view
from ser2netweb.web.server import build_app, make_templates

os.environ.setdefault(LOG_STDOUT_ENV, "off")   # (the in-process nodes' logs: their all.log)
V = parse_v(__version__)
OLD = __version__
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
PATCH2 = f"{V.major}.{V.minor}.{V.patch + 2}"
MINOR = f"{V.major}.{V.minor + 1}.0"
DAY = 86400.0
NOW = 1_800_000_000.0
NODE = "a1b2c3d4e5f60718"
CAPS = ["control", "edit", "live-settings", "can", "updates", "rollout", policy.RING_CAP]
ANY_TIME = UpdateWindow(days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"], start="00:00",
                        length_min=1440)
PW = "update-rings-pass-1"
TOKENS = {role: f"s2n_{role}_token_for_the_ring_tests"
          for role in ("viewer", "operator", "admin")}
CSRF = "update-rings-csrf"

# These tests' installation is a pip environment (its file of a release: the wheel), whatever
# runs them; the installer is the test's (installer()).
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


class Fake(install.Installer):
    """An installer that restarts ser2netweb and notes what it is asked."""

    def __init__(self, kind=install.WINDOWS_SERVICE, restarts=True):
        super().__init__(kind=kind, restarts=restarts)
        self.calls: list = []

    def available(self):
        return True, ""

    def begin(self, data_dir, request):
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


# ---------------------------------------------------------------------------- the gate
def report(nid, name, *, ring="early", version=OLD, install_state="idle", latest="",
           last=None, uptime_s=7200.0, caps=None, failed=()):
    """A node's /api/cluster/local answer as ring_report() reads it (`failed`: the
    versions whose installation failed there, [(version, at)])."""
    return policy.ring_report({
        "id": nid, "name": name, "version": version, "uptime_s": uptime_s,
        "caps": list(CAPS if caps is None else caps),
        "updates": {"mode": "auto", "state": "current", "latest": latest,
                    "install": install_state, "last": last, "ring": ring,
                    "failed": [{"version": v, "at": at} for v, at in failed]}})


def installed(version, at=5000.0, state="installed"):
    return {"id": "0" * 16, "to": version, "state": state, "at": at}


def gate(record, *, now=NOW, ring="main", days=0, version=PATCH, cluster=True):
    return policy.ring_gate(ring=ring, wait_days=days, version=version, record=record,
                            now=now, cluster=cluster, localtime=time.gmtime)


def states(g):
    return {e["node"]: e["state"] for e in g.early}


def test_report_and_record():
    r = report("n1", "plant-1", version=PATCH, last=installed(PATCH), failed=[(OLD, 40.0)])
    assert r == {"id": "n1", "name": "plant-1", "ring": "early", "version": PATCH,
                 "install": "idle", "latest": "", "last": {"to": PATCH, "state": "installed",
                                                            "at": 5000.0},
                 "failed": {OLD: 40.0}, "uptime_s": 7200.0}, r
    # the list of failed versions: only versions, the last 10
    many = [{"version": f"1.0.{i}", "at": i + 1} for i in range(14)] + ["x", 5, {"v": 1}]
    r = policy.ring_report({"id": "n1", "updates": {"failed": many}})
    assert list(r["failed"]) == [f"1.0.{i}" for i in range(4, 14)], r["failed"]
    assert policy.ring_report({"id": "n1", "updates": {"failed": "x"}})["failed"] == {}
    # no cap (a node before 3.5.0) or a ring that is none: no ring
    assert report("n1", "x", caps=CAPS[:-1])["ring"] == ""
    assert report("n1", "x", ring="beta")["ring"] == ""
    for nonsense in (None, "x", [], {}, {"id": ""}, {"id": 5}):
        assert policy.ring_report(nonsense) is None, nonsense
    odd = policy.ring_report({"id": "n2", "name": "a\nb " * 40, "version": 7,
                              "updates": "x", "uptime_s": "long"})
    assert odd["ring"] == "" and odd["name"] == "a b " * 16, odd   # (one line, 64 at most)
    assert odd["version"] == "" and odd["last"] is None and odd["uptime_s"] == 0.0, odd
    # the record: whatever update-state.json holds
    for junk in (None, "x", [], {"early": "x", "versions": 5},
                 {"early": {"n": {"heard_at": "x"}}, "versions": {"not-a-version": {}}}):
        assert policy.ring_record(junk) == {"early": {}, "versions": {}, "asked_at": None}, junk
    rec = policy.ring_record({"early": {"n": {"name": "N", "heard_at": 10, "last": "x"}},
                              "versions": {PATCH: {"failed": {"n": {"state": "boom"},
                                                              "m": {"state": "failed"}},
                                                   "said": "nonsense", "found_at": -1}}})
    assert rec["early"]["n"]["last"] is None and rec["early"]["n"]["heard_at"] == 10.0
    assert set(rec["versions"][PATCH]["failed"]) == {"m"} and \
        rec["versions"][PATCH]["said"] == "" and rec["versions"][PATCH]["found_at"] is None
    print("a node's answer as the ring reads it (no cap: no ring), the record whatever the "
          "state file holds  OK")


def test_defaults_and_early_ring():
    g = gate(None)
    assert g.state == "open" and g.ready_at == NOW and not g.early, g
    assert gate(None, version="").state == "open" and gate(None, version="x").state == "open"
    rec, _c = policy.observe(None, [report("e1", "E1")], NOW)
    g = gate(rec, ring="early", days=7)
    assert g.state == "open" and "early ring" in g.why, g
    # a main-ring node of another ring is not waited for, a node of no ring neither
    rec, changed = policy.observe(None, [report("m1", "M1", ring="main"),
                                         report("o1", "O1", caps=CAPS[:-1])], NOW)
    assert not changed and rec == {"early": {}, "versions": {}, "asked_at": None}
    assert gate(rec).state == "open"
    # this node's own answer (a copy of its id) is not taken
    rec, _c = policy.observe(None, [report(NODE, "me")], NOW, own_id=NODE)
    assert rec["early"] == {}
    print("the defaults (main ring, no wait, no early-ring node): open at once; the early "
          "ring is never held up; other rings and this node are not waited for  OK")


def test_early_states():
    def one(**kw):
        rec, _c = policy.observe(None, [report("e1", "E1", **kw)], NOW)
        return states(gate(rec))["E1"]
    assert one() == "behind"
    assert one(install_state="installing", latest=PATCH) == "installing"
    assert one(install_state="installing", latest=MINOR) == "behind"
    assert one(version=PATCH, install_state="installing") == "installing"
    assert one(version=PATCH, last=installed(PATCH)) == "healthy"
    assert one(version=PATCH2, last=installed(PATCH2)) == "healthy", "a newer one counts"
    assert one(version=PATCH2, last=installed(PATCH2), failed=[(PATCH, 40.0)]) == "failed", \
        "... unless its list of failed versions has this one"
    assert one(version=PATCH, last=installed(PATCH, state="")) == "checking"
    # its check of itself passed, but it has not been up long (a crash loop never is)
    assert one(version=PATCH, last=installed(PATCH), uptime_s=60) == "checking"
    # updated another way (a package manager): up long enough
    assert one(version=PATCH, last=installed(OLD), uptime_s=60) == "checking"
    assert one(version=PATCH, last=None, uptime_s=policy.RING_SETTLE_S) == "healthy"
    assert one(last=installed(PATCH, state="rolled-back")) == "rolled-back"
    assert one(version=PATCH, last=installed(PATCH, state="failed")) == "failed"
    rec, _c = policy.observe(None, [report("e1", "E1")], NOW)
    assert states(gate(rec, now=NOW + policy.RING_HEARD_S + 1))["E1"] == "silent"
    assert set(policy.EARLY_STATES) >= {"healthy", "checking", "installing", "behind",
                                        "failed", "rolled-back", "shared", "silent"}
    print("what an early-ring node shows of a release: healthy (its check of itself or "
          "updated another way, and up half an hour), checking, installing, behind, failed "
          "(also a newer version when its failed list has this one), rolled back, silent  OK")


def test_proof_and_days():
    rec, _c = policy.observe(None, [report("e1", "E1"), report("e2", "E2",
                                                               version=PATCH,
                                                               last=installed(PATCH))], NOW)
    g = gate(rec, days=3)
    assert g.state == "waiting" and g.waiting_for == ("E1",) and g.ready_at is None, g
    assert "E1 (runs an older version)" in g.why and states(g) == {"E1": "behind",
                                                                    "E2": "healthy"}, g
    assert rec["versions"][PATCH]["healthy_at"] == NOW, "E2 runs it well: noted"
    # E1 runs it too, a day later: the days count from E2's
    rec, changed = policy.observe(rec, [report("e1", "E1", version=PATCH,
                                               last=installed(PATCH))], NOW + DAY)
    assert changed and rec["versions"][PATCH]["healthy_at"] == NOW
    g = gate(rec, days=3, now=NOW + DAY)
    assert g.state == "waiting" and g.ready_at == NOW + 3 * DAY and not g.waiting_for, g
    assert g.why == f"the main ring installs ser2netweb {PATCH} from 2027-01-18 08:00 (3 " \
                    "days after the early ring ran it)", g.why
    # (each answer keeps them heard from)
    rec, changed = policy.observe(rec, [report("e1", "E1", version=PATCH, last=installed(PATCH)),
                                        report("e2", "E2", version=PATCH,
                                               last=installed(PATCH))], NOW + 3 * DAY)
    assert not changed, "only the times they were heard from"
    g = gate(rec, days=3, now=NOW + 3 * DAY)
    assert g.state == "open" and "the early ring runs it and 3 days have passed" in g.why, g
    # without a wait: open as soon as the early ring runs it
    assert gate(rec, now=NOW + DAY).state == "open"
    # an early-ring node that runs a newer release counts for this one
    rec2, _c = policy.observe(None, [report("e1", "E1", version=PATCH2,
                                            last=installed(PATCH2))], NOW)
    assert gate(rec2).state == "open" and gate(rec2, days=1, now=NOW + DAY).state == "open"
    # no early-ring node: the days count from when this node found it
    rec3, new = policy.note_found(None, PATCH, NOW)
    assert new and policy.note_found(rec3, PATCH, NOW + 5)[1] is False
    g = gate(rec3, days=2, now=NOW + DAY)
    assert g.state == "waiting" and g.ready_at == NOW + 2 * DAY and \
        "after this node found it" in g.why, g
    assert gate(rec3, days=2, now=NOW + 2 * DAY).state == "open"
    # a clock set back: no wait into the future
    assert gate(rec3, now=NOW - 3600).state == "open"
    assert gate(rec3, days=1, now=NOW - 3600).ready_at == NOW - 3600 + DAY
    print("early proof: every early-ring node heard from runs it well (else waiting_for); "
          "the days from the first one seen running it (a newer one counts), else from when "
          "this node found it; a clock set back  OK")


def test_silence_and_holds():
    rec, _c = policy.observe(None, [report("e1", "E1"), report("e2", "E2", version=PATCH,
                                                               last=installed(PATCH))], NOW)
    # E1 silent for more than a day: not waited for, listed
    later = NOW + policy.RING_HEARD_S + 60
    rec, _c = policy.observe(rec, [report("e2", "E2", version=PATCH,
                                          last=installed(PATCH))], later)
    g = gate(rec, now=later)
    assert g.state == "open" and states(g) == {"E1": "silent", "E2": "healthy"}, g
    # ... unless it went silent while it installed the release
    rec, _c = policy.observe(None, [report("e1", "E1", install_state="installing",
                                           latest=PATCH)], NOW)
    g = gate(rec, now=later)
    assert g.state == "held" and g.held_by == "E1" and g.hold == "silent", g
    assert "was installing ser2netweb" in g.why and "2027-01-15" in g.why, g.why
    assert gate(rec, now=NOW + 60).state == "waiting", "heard from: it is waited for"
    # a rollback holds it, and stays when the node goes silent
    rec, changed = policy.observe(None, [report("e1", "E1", last=installed(
        PATCH, state="rolled-back")), report("e2", "E2", version=PATCH,
                                             last=installed(PATCH))], NOW)
    assert changed and rec["versions"][PATCH]["failed"]["e1"]["state"] == "rolled-back"
    g = gate(rec)
    assert g.state == "held" and g.held_by == "E1" and g.hold == "rolled-back", g
    assert "E1 was rolled back from ser2netweb" in g.why and g.ready_at is None
    g = gate(rec, now=later)
    assert g.state == "held" and states(g)["E1"] == "silent", "remembered per version"
    g = gate(rec, cluster=False, days=0)
    assert g.state == "held", "the cluster off: a failure still holds it"
    # ... another release is not held by it
    assert gate(rec, version=PATCH2).state == "waiting"
    # it answers again: the same failure (its time) changes nothing; one that failed too
    rec, changed = policy.observe(rec, [report("e1", "E1", last=installed(
        PATCH, state="rolled-back"))], NOW + 10)
    assert not changed
    rec, _c = policy.observe(rec, [report("e3", "E3", version=PATCH, last=installed(
        PATCH, at=7000.0, state="failed"))], NOW + 20)
    g = gate(rec)
    assert g.held_by == "E1" and g.hold == "rolled-back", "the first one noted"
    # a later installation of it there that held lifts that node's hold
    rec, changed = policy.observe(rec, [report("e1", "E1", version=PATCH,
                                               last=installed(PATCH, at=9000.0)),
                                        report("e3", "E3", version=PATCH,
                                               last=installed(PATCH, at=9100.0))], NOW + 30)
    assert changed and rec["versions"][PATCH]["failed"] == {}, rec["versions"][PATCH]
    assert gate(rec, now=NOW + 30).state == "open"
    # the cluster off: no early-ring node is waited for, the days count from finding it
    rec, _c = policy.observe(None, [report("e1", "E1")], NOW)
    rec, _c = policy.note_found(rec, PATCH, NOW - DAY)
    assert gate(rec).state == "waiting" and gate(rec, cluster=False).state == "open"
    assert states(gate(rec, cluster=False)) == {"E1": "silent"}
    print("silence: not waited for after a day, unless it went silent while installing it "
          "(held); a rollback or failure holds that release, remembered (silence, the "
          "cluster off), lifted only by a later installation there that held  OK")


def test_failed_list_and_crash_loop():
    """A failure seen only through the node's list of failed versions, after it moved on
    to a newer release (or after this node was away for a week); a crash loop after a
    check of itself that passed."""
    week = NOW + 7 * DAY
    e = report("e1", "E1", version=PATCH2, last=installed(PATCH2, at=6000.0),
               failed=[(PATCH, 5000.0)])
    rec, changed = policy.observe(None, [e], week)
    assert changed and rec["versions"][PATCH]["failed"]["e1"] == {
        "name": "E1", "state": "failed", "at": 5000.0, "seen": week}, rec["versions"]
    g = gate(rec, now=week)
    assert g.state == "held" and g.held_by == "E1" and g.hold == "failed", g
    assert f"E1 failed to install ser2netweb {PATCH}" in g.why
    assert rec["versions"][PATCH2]["healthy_at"] == week, "PATCH2 itself runs well"
    assert gate(rec, version=PATCH2, now=week).state == "open"
    # the same answer again: nothing new; the rollback the last installation names keeps
    # its state (the list has the same time)
    assert policy.observe(rec, [e], week + 60)[1] is False
    rb = report("e2", "E2", last=installed(PATCH, at=5000.0, state="rolled-back"),
                failed=[(PATCH, 5000.0)])
    rec2, _c = policy.observe(None, [rb], NOW)
    assert rec2["versions"][PATCH]["failed"]["e2"]["state"] == "rolled-back"
    # a crash loop: its check of itself passed, but it never stays up for half an hour
    rec3 = None
    for i, up in enumerate((40.0, 300.0, 25.0, 1700.0, 60.0)):
        rec3, _c = policy.observe(rec3, [report("e1", "E1", version=PATCH,
                                                last=installed(PATCH), uptime_s=up)],
                                  NOW + i * 900)
        g = gate(rec3, now=NOW + i * 900)
        assert g.state == "waiting" and states(g) == {"E1": "checking"}, (up, g)
    assert rec3["versions"].get(PATCH, {}).get("healthy_at") is None, rec3["versions"]
    rec3, _c = policy.observe(rec3, [report("e1", "E1", version=PATCH, last=installed(PATCH),
                                            uptime_s=policy.RING_SETTLE_S)], NOW + 5 * 900)
    assert gate(rec3, now=NOW + 5 * 900).state == "open"
    print("a release that failed on an early-ring node is held also when the node runs a "
          "newer one since (its list of failed versions), a newer version is no proof "
          "then; a node that keeps restarting after a check of itself that passed is "
          "never healthy  OK")


def test_lift_after_ring_change():
    rec, _c = policy.observe(None, [report("e1", "E1", last=installed(
        PATCH, at=5000.0, state="rolled-back"), failed=[(PATCH, 5000.0)])], NOW)
    rec, _c = policy.note_found(rec, PATCH, NOW)
    assert gate(rec).state == "held"
    # E1 moves to the main ring: no longer waited for, its rollback still holds
    rec, changed = policy.observe(rec, [report("e1", "E1", ring="main", last=installed(
        PATCH, at=5000.0, state="rolled-back"), failed=[(PATCH, 5000.0)])], NOW + 60)
    assert changed and rec["early"] == {} and gate(rec, now=NOW + 60).state == "held"
    # ... until it installs that release there and it holds: whatever its ring now
    rec, changed = policy.observe(rec, [report("e1", "E1", ring="main", version=PATCH,
                                               last=installed(PATCH, at=9000.0))], NOW + 120)
    assert changed and rec["versions"][PATCH]["failed"] == {}, rec["versions"][PATCH]
    assert gate(rec, now=NOW + 120).state == "open"
    # a node before 3.5.0 (no ring) lifts its own failure too; its failed list still
    # naming the version does not
    rec, _c = policy.observe(None, [report("e1", "E1", failed=[(PATCH, 5000.0)])], NOW)
    still = report("e1", "E1", caps=CAPS[:-1], version=PATCH,
                   last=installed(PATCH, at=9000.0), failed=[(PATCH, 5000.0)])
    rec, _c = policy.observe(rec, [still], NOW + 60)
    assert rec["versions"][PATCH]["failed"], "its list still has it"
    rec, _c = policy.observe(rec, [report("e1", "E1", caps=CAPS[:-1], version=PATCH,
                                          last=installed(PATCH, at=9000.0))], NOW + 120)
    assert rec["versions"][PATCH]["failed"] == {}
    print("a node that moved to the main ring (or runs a release without rings) lifts its "
          "own failure of a release by a later installation of it that held  OK")


def test_shared_ids():
    a = report("e1", "plant-a", version=PATCH, last=installed(PATCH))
    b = report("e1", "plant-b")   # (a copy of the same installation: the same id)
    rec, _c = policy.observe(None, [a, b], NOW)
    assert rec["early"]["e1"]["shared"] is True
    g = gate(rec)
    assert g.state == "waiting" and g.waiting_for == ("plant-a",), g
    assert "the node ID e1 of the early ring is used by more than one node" in g.why, g.why
    assert states(g) == {"plant-a": "shared"}
    assert rec["versions"].get(PATCH, {}).get("healthy_at") is None, "no proof from it"
    # the cluster's own list of ids that several nodes use (their beacons)
    rec, _c = policy.observe(None, [a], NOW, shared=["e1"])
    assert gate(rec).state == "waiting" and rec["early"]["e1"]["shared"]
    rec, _c = policy.observe(rec, [a], NOW + 60)
    assert gate(rec, now=NOW + 60).state == "open", "no longer shared: taken again"
    # copies of one id lift nothing
    rec, _c = policy.observe(None, [report("e1", "E1", failed=[(PATCH, 5000.0)])], NOW)
    rec, _c = policy.observe(rec, [report("e1", "E1", ring="main", version=PATCH,
                                          last=installed(PATCH, at=9000.0)),
                                   report("e1", "E1 copy", ring="main")], NOW + 60)
    assert rec["versions"][PATCH]["failed"], rec["versions"][PATCH]
    print("an early-ring node ID several nodes use (in one look, or in the cluster's list): "
          "the gate waits and names the id; no proof from it, and it lifts nothing  OK")


def test_all_silent_and_forgotten():
    # E1 was heard from (running an older version), then nothing: silence opens nothing
    rec, _c = policy.observe(None, [report("e1", "E1")], NOW)
    rec, _c = policy.note_found(rec, PATCH, NOW)
    later = NOW + 2 * DAY
    g = gate(rec, now=later)
    assert g.state == "waiting" and g.waiting_for == ("E1",) and states(g) == {
        "E1": "silent"}, g
    assert "waits for an early-ring node to be heard from running" in g.why, g.why
    # forgotten after a week: no early ring any more, the days from when this node found it
    gone = NOW + policy.RING_FORGET_S + 60
    g = gate(rec, now=gone, days=1)
    assert g.state == "open" and g.early == () and "this node found it" in g.why, g
    rec2, _c = policy.note_found(rec, PATCH, gone)
    assert rec2["early"] == {}, "the record forgets it too"
    # one that was seen running it well and then went silent: that was the proof
    rec, _c = policy.observe(None, [report("e1", "E1", version=PATCH,
                                           last=installed(PATCH))], NOW)
    g = gate(rec, now=later, days=1)
    assert g.state == "open" and states(g) == {"E1": "silent"}, g
    # silent while its check of itself was pending: held; merely not up long enough: not
    rec, _c = policy.observe(None, [report("e1", "E1", version=PATCH,
                                           install_state="installing")], NOW)
    assert gate(rec, now=later).hold == "silent"
    # ... and stays held once it is forgotten (a week): its silence may be the release's doing
    for installing in (dict(version=PATCH, install_state="installing"),   # checking itself
                       dict(install_state="installing", latest=PATCH)):  # installing it
        rec, _c = policy.observe(None, [report("e1", "E1", **installing)], NOW)
        rec, _c = policy.note_found(rec, PATCH, NOW)
        gone = NOW + policy.RING_FORGET_S + 60
        g = gate(rec, now=gone, days=1)   # (not forgotten by the record yet: held all the same)
        assert g.state == "held" and g.hold == "silent" and g.held_at == NOW, g
        rec, _c = policy.note_found(rec, PATCH, gone)   # (forgets it: a lasting failure)
        assert rec["early"] == {} and rec["versions"][PATCH]["failed"]["e1"] == {
            "name": "E1", "state": "silent", "at": NOW, "seen": gone}, rec
        for when in (gone, gone + 30 * DAY):
            g = gate(json.loads(json.dumps(rec)), now=when, days=1)
            assert g.state == "held" and g.held_by == "E1" and g.hold == "silent" and \
                g.held_at == NOW and "went silent while installing" in g.why, g
        assert gate(rec, now=gone, cluster=False).state == "held", "the cluster off too"
        assert gate(rec, now=gone, version=PATCH2).state == "open", "only that release"
        # its own later installation of it that held lifts it (in whatever ring it is now)
        back = gone + DAY
        rec, changed = policy.observe(rec, [report("e1", "E1", ring="main", version=PATCH,
                                                   last=installed(PATCH, at=back))], back)
        assert changed and rec["versions"][PATCH]["failed"] == {}, rec
        assert gate(rec, now=back, days=1).state == "open"
    rec, _c = policy.observe(None, [report("e1", "E1", version=PATCH, last=installed(PATCH),
                                           uptime_s=60)], NOW)
    g = gate(rec, now=later)
    assert g.state == "waiting" and not g.hold, g
    print("silent while installing, then forgotten after a week: still held (a lasting "
          "failure, kept in the state file), lifted only by its own later installation  OK")
    print("an early ring that is only silent opens nothing (unless one was seen running the "
          "release well); a week of silence forgets a node; silence holds only an install "
          "or a check of itself under way  OK")


def test_time_not_asked():
    """The time nobody asked the early ring (no release was offered) is no silence: a node
    not heard from since is waited for, not forgotten."""
    rec, _c = policy.observe(None, [report("e1", "E1")], NOW)
    for days, offered in ((10, True), (1, False)):
        at = NOW + days * DAY
        r = policy.listen(rec, at, offered)
        assert r["asked_at"] == at and r["early"]["e1"]["heard_at"] == NOW, r
        assert policy.note_found(r, PATCH, at)[0]["early"], "not forgotten"
        g = gate(r, now=at)
        assert g.state == "waiting" and g.waiting_for == ("E1",), g
    # asked from then on without an answer: silent after a day, forgotten after a week
    r = policy.listen(rec, NOW + 10 * DAY)
    r = policy.listen(json.loads(json.dumps(r)), NOW + 11.5 * DAY)
    g = gate(r, now=NOW + 11.5 * DAY)
    assert states(g) == {"E1": "silent"} and g.state == "waiting", g
    for d in range(13, 18):
        r = policy.listen(r, NOW + d * DAY)
    gone = NOW + 17.5 * DAY
    assert gate(r, now=gone).early == () and policy.note_found(r, PATCH, gone)[0]["early"] == {}
    # an answer: heard from again
    back, _c = policy.observe(r, [report("e1", "E1")], NOW + 12 * DAY)
    assert back["early"]["e1"]["unasked_s"] == 0.0, back
    # a record of an earlier version (no asked_at): since it was heard from last
    old = {"early": {"e1": {"name": "E1", "version": OLD, "heard_at": NOW}}, "versions": {}}
    assert gate(policy.listen(old, NOW + 9 * DAY), now=NOW + 9 * DAY).waiting_for == ("E1",)
    print("the time nobody asked the early ring is no silence  OK")


def test_checker_quiet_weeks():
    """No release for a fortnight, then one is found while the early-ring node is away: the
    main ring waits for it. Also for a node that was marked early meanwhile."""
    with FakeGitHub() as gh:
        async def scenario(known):
            with tempfile.TemporaryDirectory() as tmp:
                gh.publish(PATCH if known else OLD)
                peers = Peers()
                peers.add("e1", "test-bench", ring="early" if known else "main")
                st = make_state(tmp, peers)
                fake = Fake()
                with installer(fake):
                    c = checker(st, gh)
                    await found(c)
                    await c._auto()
                    assert auto_ring(c) == (["test-bench"] if known else []), auto_ring(c)
                    # ... that release is gone (withdrawn); weeks without another one: the
                    # loop's passes and its daily checks
                    gh.publish(OLD)
                    peers.set("e1")
                    for day in range(1, 15):
                        c.clock.t = NOW + day * DAY
                        await c.check()
                        await c._ring_look(check=True)   # (as the loop does after it)
                        await c._auto()
                        if day == 2:
                            peers.set("e1", online=False)   # (switched off since)
                    gh.publish(PATCH)
                    c.clock.t += 3600
                    await found(c)
                    await c._auto()
                    await c.wait_installing()
                    a = c.auto_status()
                    assert a["state"] == "waiting-ring" and not fake.calls, \
                        (a["state"], a["ring"]["why"])
                    assert a["ring"]["waiting_for"] == ["test-bench"], a["ring"]
                    await c.stop()

        def auto_ring(c):
            return c.auto_status()["ring"]["waiting_for"]
        asyncio.run(scenario(True))
        asyncio.run(scenario(False))

        async def loop(tmp):   # (the loop's own check, nothing offered)
            peers = Peers()
            peers.add("e1", "test-bench")
            c = checker(make_state(tmp, peers), gh)
            kept = service.FIRST_DELAY_S
            service.FIRST_DELAY_S = (0.0, 0.0)
            try:
                with installer(Fake()):
                    await c.start()
                    end = time.monotonic() + 20
                    while "e1" not in (c._data.get("rings") or {}).get("early", {}):
                        assert time.monotonic() < end, "the early ring was not asked"
                        await asyncio.sleep(0.05)
                    assert c.offered() is None
                    await c.stop()
            finally:
                service.FIRST_DELAY_S = kept
        gh.publish(OLD)
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(loop(tmp))
    print("a quiet fortnight, the early-ring node away when a release is found: the main "
          "ring waits for it, also for one marked early meanwhile  OK")


def test_future_times():
    """Stored times later than now (the clock ran ahead, and was set right since) are now."""
    ahead = NOW + 30 * DAY
    stored = {"early": {"e1": {"name": "E1", "version": PATCH, "install": "idle",
                               "last": installed(PATCH), "uptime_s": 7200,
                               "heard_at": ahead}},
              "versions": {PATCH: {"found_at": ahead, "healthy_at": ahead,
                                   "failed": {}, "said": ""}}}
    rec = policy.ring_record(stored, NOW)
    assert rec["early"]["e1"]["heard_at"] == NOW and \
        rec["versions"][PATCH]["found_at"] == rec["versions"][PATCH]["healthy_at"] == NOW
    assert policy.ring_record(stored)["early"]["e1"]["heard_at"] == ahead, "(without now)"
    g = gate(stored, days=2)
    assert g.state == "waiting" and g.ready_at == NOW + 2 * DAY, g
    rec, _c = policy.observe(stored, [], NOW)
    assert rec["versions"][PATCH]["found_at"] == NOW, "kept as now"
    rec, _c = policy.note_found(stored, PATCH, NOW)   # (as the checker keeps it, at a look)
    assert rec["versions"][PATCH]["found_at"] == rec["versions"][PATCH]["healthy_at"] == NOW
    assert gate(rec, days=2, now=NOW + 2 * DAY).state == "open"
    print("times later than now in the record read as now: the gate is not kept waiting  OK")


def test_record_kept_small():
    reports = [report(f"n{i:03d}", f"N{i}") for i in range(policy.RING_EARLY_KEPT + 6)]
    rec, _c = policy.observe(None, reports[:6], NOW)
    rec, _c = policy.observe(rec, reports[6:], NOW + 1)
    assert len(rec["early"]) == policy.RING_EARLY_KEPT and "n000" not in rec["early"]
    for i in range(policy.RING_VERSIONS_KEPT + 3):
        rec, _c = policy.note_found(rec, f"{V.major}.{V.minor}.{V.patch + 1 + i}", NOW)
    assert len(rec["versions"]) == policy.RING_VERSIONS_KEPT and PATCH not in rec["versions"]
    # a node that moves to the main ring is dropped
    rec, changed = policy.observe(rec, [report("n069", "N69", ring="main")], NOW + 2)
    assert changed and "n069" not in rec["early"]
    print("the record keeps the last 64 early-ring nodes heard from and the 10 newest "
          "releases; a node that moves to the main ring is dropped  OK")


def test_decide():
    def decide(**kw):
        offered = {"state": "available", "source": {"kind": "github", "where": ""},
                   "latest": {"version": kw.pop("version", PATCH)}, "problems": [],
                   "verification": {"attestation": "ok", "sums": "ok"}}
        version = offered["latest"]["version"]
        args = dict(mode="auto", offered=offered,
                    staged={"version": version, "state": "available",
                            "source": {"kind": "github", "where": ""}, "approved_by": "",
                            "verification": {"attestation": "ok",
                                             "file_attestation": "ok"}},
                    installer_kind=install.WINDOWS_SERVICE, restarts=True, available=True,
                    why_not="", trusted=None, failed=None, approved=None, busy=[],
                    window=ANY_TIME, seen=0.0, started_at=NOW - DAY, now=NOW, node_id=NODE,
                    current=OLD)
        args.update(kw)
        return policy.decide(**args)
    assert decide().state == "install" and decide(gate=None).state == "install"
    assert decide(gate=policy.Gate("open")).state == "install"
    d = decide(gate=policy.Gate("waiting", "w", PATCH, ready_at=NOW + DAY))
    assert d.state == "waiting-ring" and d.why == "w" and d.at == NOW + DAY, d
    d = decide(gate=policy.Gate("held", "h", PATCH, ready_at=NOW + DAY, held_by="E1"))
    assert d.state == "waiting-ring" and d.at is None, d
    assert d.state in policy.AUTO_STATES
    held = policy.Gate("held", "h", MINOR, held_by="E1")
    assert decide(version=MINOR, gate=held).state == "approval-needed", "approval first"
    assert decide(version=MINOR, gate=held, approved={"version": MINOR}).state == \
        "waiting-ring", "an approval does not open the gate"
    assert decide(staged=None, gate=held).state == "waiting-download"
    assert decide(mode="notify", gate=held).state == "off"
    w = UpdateWindow(start="02:00", length_min=60)
    outside = policy.next_window(w, NOW).start - 3600
    assert decide(window=w, now=outside, gate=held).state == "waiting-ring"
    assert decide(window=w, now=outside, gate=policy.Gate("open")).state == "waiting-window"
    print("decide(): waiting-ring after the approval and the download, before the window; "
          "an approval does not open the gate; at = when the wait ends  OK")


# ---------------------------------------------------------------------------- the checker
class Peers:
    """The cluster as the update checker sees it: each node's /api/cluster/local answer
    (None: offline) and whether its link is signed."""

    def __init__(self):
        self.cluster = types.SimpleNamespace(active=True)
        self.nodes: dict[str, dict] = {}
        self.asked = 0

    def add(self, nid, name, *, signed=True, online=True, caps=None, **kw):
        self.nodes[nid] = {"name": name, "signed": signed, "online": online,
                           "caps": list(CAPS if caps is None else caps),
                           "target": {"ip": f"10.0.0.{len(self.nodes) + 2}", "port": 8080,
                                      "scheme": "http", "source": "manual"}}
        self.set(nid, **kw)

    def set(self, nid, *, ring="early", version=OLD, install_state="idle", latest="",
            last=None, uptime_s=7200, online=True):
        n = self.nodes[nid]
        n.update(ring=ring, version=version, install=install_state, latest=latest, last=last,
                 uptime_s=uptime_s, online=online)

    def _node(self, t):
        return next(n for n in self.nodes.values() if n["target"]["ip"] == t["ip"])

    def all_targets(self):
        return [n["target"] for n in self.nodes.values()]

    async def fetch_peer(self, t, timeout=2.5):
        self.asked += 1
        n = self._node(t)
        if not n["online"]:
            return None
        nid = next(k for k, v in self.nodes.items() if v is n)
        return {"id": nid, "name": n["name"], "version": n["version"], "caps": n["caps"],
                "uptime_s": n["uptime_s"],
                "updates": {"mode": "auto", "state": "current", "latest": n["latest"],
                            "install": n["install"], "last": n["last"], "ring": n["ring"]}}

    def peer_state(self, t):
        return {"auth": "v2" if self._node(t)["signed"] else "legacy", "problem": "",
                "previous_key": False}


def make_state(tmp, peers=None, **updates):
    cfg = AppConfig()
    cfg.instance_id = NODE
    cfg.updates = UpdateSettings(**{"mode": "auto", "window": UpdateWindow(**vars(ANY_TIME)),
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


def actions(st, name):
    return [a for a in st.audits if a[1] == name]


def test_checker_waits_then_installs():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            peers = Peers()
            peers.add("e1", "early-1")                                  # behind
            peers.add("e9", "early-legacy", signed=False, version=PATCH,
                      last=installed(PATCH))                            # not signed: not taken
            peers.add("o1", "old-node", caps=CAPS[:-1], version=PATCH)  # 3.4: no ring
            peers.add("m1", "main-1", ring="main")
            st = make_state(tmp, peers, ring_wait_days=2)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                assert c.staged()["version"] == PATCH
                at = await c._auto()
                a = c.auto_status(public=True)
                r = a["ring"]
                assert a["state"] == "waiting-ring" and at is None, a
                assert r == {"ring": "main", "wait_days": 2, "gate": "waiting",
                             "version": PATCH, "why": r["why"], "ready_at": None,
                             "waiting_for": ["early-1"],
                             "early": [{"id": "e1", "node": "early-1", "version": OLD,
                                        "state": "behind", "heard_at": NOW}],
                             "held_by": None, "hold": "", "held_at": None}, r
                assert c.summary()["ring"] == "main" and not fake.calls
                assert any("auto: waiting-ring: the main ring waits for the early ring" in x
                           for x in st.lines), st.lines
                # it installs, then runs it and checks itself (looked at every 15 minutes)
                p = service.RING_POLL_S
                peers.set("e1", install_state="installing", latest=PATCH)
                c.clock.t = NOW + p
                await c._auto()
                assert c.auto_status()["ring"]["early"][0]["state"] == "installing"
                peers.set("e1", version=PATCH, install_state="installing", latest=PATCH)
                c.clock.t = NOW + 2 * p
                await c._auto()
                assert c.auto_status()["ring"]["early"][0]["state"] == "installing"
                peers.set("e1", version=PATCH, install_state="installed", latest=PATCH,
                          last=installed(PATCH))
                c.clock.t = NOW + 3 * p
                at = await c._auto()
                a = c.auto_status()
                assert a["state"] == "waiting-ring" and a["ring"]["ready_at"] == \
                    NOW + 3 * p + 2 * DAY == at == a["next_try_at"], a
                saved = service.load_state(c.path)["rings"]
                assert saved["versions"][PATCH]["healthy_at"] == NOW + 3 * p, saved
                assert list(saved["early"]) == ["e1"], "only the signed early-ring node"
                assert not fake.calls and not actions(st, "update_ring_open")
                # two days later (heard from all the while): installed by itself
                for t in (NOW + DAY, NOW + 3 * p + 2 * DAY):
                    c.clock.t = t
                    await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["version"] == PATCH, fake.calls
                assert actions(st, "update_ring_open") == [
                    ("local", "update_ring_open", f"ser2netweb {PATCH}: the early ring runs it "
                     "and 2 days have passed since the early ring ran it", "auto")], st.audits
                assert any(f"ring: the gate of ser2netweb {PATCH} is open" in x
                           for x in st.lines)
                assert peers.asked >= 4 * 5
                await c.stop()
        asyncio.run(scenario())
    print("the checker: waits for the early ring (signed answers only, a 3.4 node has no "
          "ring), then for the days from when it ran it, then installs by itself; "
          "update_ring_open in the audit log  OK")


def test_checker_holds():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            peers = Peers()
            peers.add("e1", "early-1", last=installed(PATCH, state="rolled-back"))
            peers.add("e2", "early-2", version=PATCH, last=installed(PATCH))
            st = make_state(tmp, peers, allow_peer_install=True)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                await c._auto()
                a = c.auto_status()
                assert a["state"] == "waiting-ring" and a["ring"]["gate"] == "held" and \
                    a["ring"]["held_by"] == "early-1" and a["ring"]["hold"] == "rolled-back", a
                assert len(actions(st, "update_ring_hold")) == 1 and not fake.calls
                assert any(x.startswith("WARNING: updates: ring: early-ring node early-1 was "
                                        "rolled back") for x in st.lines), st.lines
                await c._auto()
                assert len(actions(st, "update_ring_hold")) == 1, "said once"
                # early-1 goes silent: still held
                peers.set("e1", online=False)
                c.clock.t = NOW + policy.RING_HEARD_S + 60
                await c._auto()
                r = c.auto_status()["ring"]
                assert r["gate"] == "held" and {e["node"]: e["state"] for e in r["early"]} == {
                    "early-1": "silent", "early-2": "healthy"}, r
                await c.stop()
                # ... also after a restart of this node (update-state.json)
                c = checker(st, gh, NOW + policy.RING_HEARD_S + 120)
                await c._load()
                assert c.auto_status()["ring"]["gate"] == "held"
                # a fleet rollout's request is not held (an admin started it)
                await c.peer_install(PATCH, actor="ayse", node="node-2", rollout="0" * 16,
                                     force=False, ip="10.0.0.9")
                await c.wait_installing()
                assert len(fake.calls) == 1 and "rollout" in fake.calls[0]["requested_by"]
                await c.stop()
            # an admin's Install is not held either
            install.clean_up(tmp)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, NOW + policy.RING_HEARD_S + 180)
                await c._load()
                await c._auto()
                assert c.auto_status()["state"] == "waiting-ring"
                await c.install(PATCH, by="admin", ip="10.0.0.1")
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == "admin"
                await c.stop()
        asyncio.run(scenario())
    print("a rollback on an early-ring node holds the release (update_ring_hold, once), "
          "also when that node goes silent and after a restart of this node; a fleet "
          "rollout's request and an admin's Install are not held  OK")


def test_checker_silent_installing_and_approval():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)

        async def scenario():
            peers = Peers()
            peers.add("e1", "early-1", install_state="installing", latest=MINOR)
            st = make_state(tmp, peers)
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                await c._auto()
                assert c.auto_status()["state"] == "approval-needed"
                assert c.auto_status()["ring"]["gate"] == "waiting"
                # the notice: installed by itself once approved (not "by itself" alone)
                st.updates = c
                view = updates_view.ring_view(st)
                assert view["approval"] is True and view["auto"] is True, view
                await c.approve(MINOR, by="admin", ip="10.0.0.1")
                assert updates_view.ring_view(st)["approval"] is False
                await c._auto()
                assert c.auto_status()["state"] == "waiting-ring", "approved, still waiting"
                peers.set("e1", online=False)
                c.clock.t = NOW + policy.RING_HEARD_S + 1
                await c._auto()
                r = c.auto_status()["ring"]
                assert r["gate"] == "held" and r["hold"] == "silent" and \
                    r["held_by"] == "early-1", r
                assert not fake.calls
                await c.stop()
        asyncio.run(scenario())
    print("an early-ring node that went silent while installing holds the release; an "
          "approved minor release still waits for the gate  OK")


def test_checker_other_modes():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            peers = Peers()
            peers.add("e1", "early-1")
            # the mode notify: the gate shown, nothing installed, no audit line
            st = make_state(tmp, peers, mode="notify")
            fake = Fake()
            with installer(fake):
                c = checker(st, gh)
                await found(c)
                await c._ring_look()
                assert c.auto_status() is None
                r = c.ring_status()
                assert r["gate"] == "waiting" and r["waiting_for"] == ["early-1"], r
                assert not [a for a in st.audits if "ring" in a[1]], st.audits
                assert c.summary()["ring"] == "main" and c.summary()["failed"] == []
                # the versions that failed here, told to the cluster without the reasons
                c._data["failed"] = [{"version": PATCH, "at": 5.0, "reason": "/srv/x: boom"},
                                     "nonsense"]
                assert c.summary()["failed"] == [{"version": PATCH, "at": 5.0}]
                del c._data["failed"]
                await c.stop()
            # an early-ring node asks nobody and installs as before
            st = make_state(tempfile.mkdtemp(dir=tmp), peers, ring="early", ring_wait_days=9)
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                await c.wait_relaying()   # (the relay asks the nodes what they need)
                peers.asked = 0
                await c._auto()
                await c.wait_installing()
                assert peers.asked == 0 and len(fake.calls) == 1, (peers.asked, fake.calls)
                assert c.summary()["ring"] == "early" and c.ring_status()["gate"] == "open"
                await c.stop()
            # the cluster off: nobody asked; no early-ring node, no wait: as before
            peers.cluster.active = False
            st = make_state(tempfile.mkdtemp(dir=tmp), peers)
            with installer(Fake()) as fake:
                c = checker(st, gh)
                await found(c)
                await c.wait_relaying()
                peers.asked = 0
                await c._auto()
                await c.wait_installing()
                assert peers.asked == 0 and len(fake.calls) == 1, (peers.asked, fake.calls)
                assert not [a for a in st.audits if "ring" in a[1]], "the ring is not in use"
                await c.stop()
            # updates off: the ring is still told to the cluster
            st = make_state(tmp, peers, mode="off", ring="early")
            c = service.UpdateChecker(st)
            assert c.summary() == {"mode": "off", "state": "off", "ring": "early",
                                   "ring_wait_days": 0, "peer_manage": False}
            assert c.ring_status() is None
        asyncio.run(scenario())
    print("the mode notify shows the gate and installs nothing; an early-ring node asks "
          "nobody; the cluster off asks nobody (no ring in use: as before); updates off: "
          "the ring is still told  OK")


def _count_looks(c):
    """The times (c.clock) the checker asks the cluster's nodes for the ring."""
    calls: list = []
    ask = c._ring_reports

    async def counted(cluster):
        calls.append(c.clock())
        return await ask(cluster)
    c._ring_reports = counted
    return calls


def test_polling_cadence():
    """When the cluster's nodes are asked for the ring: in the mode auto by a main-ring
    node's loop at most every 15 minutes (hourly while the ring changes nothing) and once
    more just before an install; in the modes notify and download only when a page or the
    REST API asks, at most every 15 minutes; by an early-ring node never."""
    p = service.RING_POLL_S
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            peers = Peers()
            peers.add("e1", "early-1")
            # the mode auto, the ring in use (an early-ring node): every 15 minutes
            st = make_state(tmp, peers)
            with installer(Fake()):
                c = checker(st, gh)
                calls = _count_looks(c)
                await found(c)
                for dt in (0, 60, 300, p - 1, p, p + 60, 2 * p):
                    c.clock.t = NOW + dt
                    await c._auto()
                assert calls == [NOW, NOW + p, NOW + 2 * p], calls
                await c.refresh(force=True)   # (a page: the loop asks in the mode auto)
                assert len(calls) == 3
                await c.stop()
            # ... while the ring changes nothing (no wait, no early-ring node): hourly;
            # outside the window, so nothing is installed
            quiet = Peers()
            quiet.add("m1", "main-1", ring="main")
            w = UpdateWindow(start="02:00", length_min=60)
            t0 = policy.next_window(w, NOW).start - 4 * 3600
            st = make_state(tempfile.mkdtemp(dir=tmp), quiet, window=w)
            with installer(Fake()) as fake:
                c = checker(st, gh, t0)
                calls = _count_looks(c)
                await found(c)
                for dt in (0, p, 2 * p, 3599, 3600, 3600 + p):
                    c.clock.t = t0 + dt
                    await c._auto()
                assert calls == [t0, t0 + 3600] and not fake.calls, calls
                await c.stop()
            # just before an install: asked again (it rolled back meanwhile: not installed)
            ok = Peers()
            ok.add("e1", "early-1", version=PATCH, last=installed(PATCH))
            st = make_state(tempfile.mkdtemp(dir=tmp), ok, window=w)
            with installer(Fake()) as fake:
                c = checker(st, gh, t0)
                calls = _count_looks(c)
                await found(c)
                await c._auto()
                assert c.auto_status()["state"] == "waiting-window" and calls == [t0]
                ok.set("e1", last=installed(PATCH, at=7000.0, state="rolled-back"))
                st.config.updates.window = UpdateWindow(**vars(ANY_TIME))
                c.clock.t = t0 + 120
                await c._auto()
                await c.wait_installing()
                assert calls == [t0, t0 + 120] and not fake.calls, (calls, fake.calls)
                assert c.auto_status()["ring"]["gate"] == "held"
                await c.stop()
            # the mode notify: the loop asks nobody; a page does, at most every 15 minutes
            st = make_state(tempfile.mkdtemp(dir=tmp), peers, mode="notify")
            kept = service.FIRST_DELAY_S, service.IDLE_S
            service.FIRST_DELAY_S, service.IDLE_S = (0.0, 0.0), 0.1
            try:
                c = checker(st, gh)
                calls = _count_looks(c)
                await c.start()
                for _ in range(100):
                    if c.result.get("state") == "available":
                        break
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.5)   # (passes of the loop)
                assert c.result.get("state") == "available" and calls == [], calls
                await c.refresh()
                assert calls == [NOW], "a page asks"
                c.clock.t = NOW + 300
                await c.refresh()
                c.clock.t = NOW + p
                await c.refresh()
                assert calls == [NOW, NOW + p], calls
                assert c.ring_status()["waiting_for"] == ["early-1"]
                await c.stop()
            finally:
                service.FIRST_DELAY_S, service.IDLE_S = kept
            # an early-ring node never asks for the ring
            st = make_state(tempfile.mkdtemp(dir=tmp), peers, ring="early")
            with installer(Fake()):
                c = checker(st, gh)
                calls = _count_looks(c)
                await found(c)
                await c._auto()
                await c.refresh(force=True)
                assert calls == [], calls
                await c.stop()
        asyncio.run(scenario())
    print("polling: a main-ring node in the mode auto asks at most every 15 minutes "
          "(hourly while the ring changes nothing) and once more just before installing; "
          "in the mode notify only a page asks, at most every 15 minutes; an early-ring node "
          "never  OK")


# ---------------------------------------------------------------------------- REST, pages
def _config(**updates):
    return {
        "instance_id": NODE,
        "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                   "role": "admin", "pwd_version": 1}],
        "api_tokens": [{"id": f"{i:016x}", "name": role, "sha256": auth.hash_token(raw),
                        "role": role, "created": 1700000000, "expires": 0}
                       for i, (role, raw) in enumerate(TOKENS.items(), 1)],
        "updates": {"mode": "auto", "sources": [{"kind": "github"}],
                    "window": {"days": list(ANY_TIME.days), "start": "00:00",
                               "length_min": 1440}, **updates}}


def _api(a, method, role, body=None, path="/api/v1/updates"):
    st, _h, text = a.call(method, path, json_body=body,
                          headers={"Authorization": f"Bearer {TOKENS[role]}"})
    return st, json.loads(text) if text.strip().startswith("{") else text


def _sign_in(a):
    st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                 "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def _section(page):
    return page.split('id="updates"', 1)[1].split("</section>", 1)[0]


def test_rest_and_pages():
    with FakeGitHub() as gh:
        gh.publish(PATCH)
        with installer(Fake()), App(_config(ring_wait_days=3)) as a:
            u = a.state.updates
            u.api = u.site = gh.url
            u.clock = Clock(NOW)
            _api(a, "POST", "admin", {})
            a.loop.run_until_complete(u.wait_installing())
            a.loop.run_until_complete(u._auto())
            st, out = _api(a, "GET", "viewer")
            auto_ = out["install"]["auto"]
            r = auto_["ring"]
            assert st == 200 and auto_["state"] == "waiting-ring", auto_
            assert set(r) == {"ring", "wait_days", "gate", "version", "why", "ready_at",
                              "waiting_for", "early", "held_by", "hold", "held_at"}, r
            assert (r["ring"], r["wait_days"], r["gate"], r["version"], r["ready_at"]) == (
                "main", 3, "waiting", PATCH, NOW + 3 * DAY), r
            st, _h, spec = a.call("GET", "/api/v1/openapi.json")
            spec = json.loads(spec)
            auto_props = spec["components"]["schemas"]["UpdateStatus"]["properties"][
                "install"]["properties"]["auto"]["properties"]
            assert set(auto_props["ring"]["properties"]) == set(r), auto_props["ring"]
            assert "waiting-ring" in auto_props["state"]["enum"]
            assert spec["info"]["version"] == "1.13.0"
            st, out = _api(a, "GET", "viewer", path="/api/v1/info")
            assert out["api"] == "1.13.0" and "update-rings" in out["features"], out
            # the pages: the notice and the fields
            cookie = _sign_in(a)
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
            section = _section(page)
            on = policy.local_text(NOW + 3 * DAY)
            assert 'id="update-ring"' in section and (
                f"This node (main ring) installs ser2netweb {PATCH} by itself on {on} (the "
                "server’s time).") in section, section[:4000]
            assert "Install installs it now all the same." in section
            assert '<option value="main" selected>' in section and \
                'name="updates_ring_wait_days" min="0" max="60" value="3"' in section
            st, _h, dash = a.call("GET", "/", headers={"Cookie": cookie})
            assert 'id="update-ring"' in dash and 'id="update-install-link"' in dash
            # saved: the early ring; written to config.json only when not the default
            form = {"_csrf": CSRF, "updates_mode": "auto", "updates_sources": "github",
                    "updates_check_every_h": "24", "updates_start": "00:00",
                    "updates_length_min": "1440", "updates_missed": "wait",
                    "updates_require_github_match": "on", "updates_ring": "early",
                    "updates_ring_wait_days": "5",
                    **{f"updates_day_{d}": "on" for d in ANY_TIME.days}}
            st, _h, _ = a.call("POST", "/settings/updates", fields=form,
                               headers={"Cookie": cookie})
            assert st == 303, st
            s = a.state.config.updates
            assert (s.ring, s.ring_wait_days) == ("early", 5)
            with open(a.state.store.path, encoding="utf-8") as fh:
                saved = json.load(fh)["updates"]
            assert saved["ring"] == "early" and saved["ring_wait_days"] == 5, saved
            records = a.state.read_audit()
            assert any(r["action"] == "update_settings" and "early ring" in r["detail"]
                       for r in records)
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
            section = _section(page)
            assert '<option value="early" selected>' in section
            assert f"This node is in the early ring: it takes ser2netweb {PATCH} as it " \
                   "comes" in section, section[:3000]
            st, out = _api(a, "GET", "viewer")
            assert out["install"]["auto"]["ring"]["gate"] == "open" and \
                out["install"]["auto"]["state"] != "waiting-ring"
            # back to the defaults: the keys leave config.json
            form.update(updates_ring="main", updates_ring_wait_days="0")
            st, _h, _ = a.call("POST", "/settings/updates", fields=form,
                               headers={"Cookie": cookie})
            with open(a.state.store.path, encoding="utf-8") as fh:
                saved = json.load(fh)["updates"]
            assert st == 303 and "ring" not in saved and "ring_wait_days" not in saved, saved
            # refused: said, the form filled in again
            for value, said in (("x", "The main ring’s wait must be a whole number of days."),
                                ("61", "The main ring waits 0 to 60 days.")):
                st, _h, page = a.call("POST", "/settings/updates", headers={"Cookie": cookie},
                                      fields={**form, "updates_ring_wait_days": value,
                                              "updates_ring": "early"})
                assert st == 400 and said in page, (value, st)
                section = _section(page)
                assert '<option value="early" selected>' in section and \
                    f'name="updates_ring_wait_days" min="0" max="60" value="{value}"' \
                    in section, section[-3000:]
            assert a.state.config.updates.ring == "main"
            st, _h, page = a.call("POST", "/settings/updates", headers={"Cookie": cookie},
                                  fields={**form, "updates_ring": "beta"})
            assert st == 400 and "The update ring must be one of early, main." in page
            a.loop.run_until_complete(u.stop())
        # /api/cluster/local: the cap and the ring
        key = "k" * 32
        with installer(Fake()), App({**_config(ring="early"),
                                     "cluster": {"enabled": True, "key": key,
                                                 "discovery": False}}) as a:
            st, _h, body = a.call("GET", "/api/cluster/local", headers={"X-Cluster-Key": key})
            data = json.loads(body)
            assert st == 200 and policy.RING_CAP in data["caps"], data
            assert data["updates"]["ring"] == "early", data["updates"]
            assert cluster_routes.node_updates(data["updates"])["ring"] == "early"
            assert cluster_routes.node_updates({"mode": "notify"})["ring"] == ""
    print("REST (API 1.8.0, update-rings): install.auto.ring, waiting-ring, in openapi.json; "
          "/api/cluster/local: the cap and the ring; Settings -> Updates: the ring and the "
          "days saved (config.json only when not the default), refused with the form filled "
          "in; the notice in Settings and the dashboard  OK")


def _ring_ui(**ring):
    r = {"ring": "main", "wait_days": 0, "gate": "waiting", "version": PATCH, "why": "",
         "ready_at": None, "waiting_for": [], "early": [], "held_by": None, "hold": "",
         "held_at": None,
         "used": True, "auto": True, "approval": False, "early_texts": [],
         "silent_since": "", "ready": "", "install_on": ""}
    r.update(ring)
    return {"ring": r, "offer": PATCH}


def test_notice_markup():
    tpl = make_templates().env.get_template("_update_ring.html")

    def render(**ring):
        return " ".join(tpl.render(ui=_ring_ui(**ring)).split())
    early = [{"node": "A", "state": "healthy", "version": PATCH, "heard_at": NOW},
             {"node": "B", "state": "behind", "version": OLD, "heard_at": NOW}]
    texts = [updates_view.early_text(e) for e in early]
    assert texts == ["A: yes", f"B: not yet (runs {OLD})"], texts
    out = render(waiting_for=["B"], early=early, early_texts=texts, wait_days=2)
    assert f"This node (main ring) installs ser2netweb {PATCH} by itself once the early ring " \
           f"runs it: A: yes, B: not yet (runs {OLD}). Then it waits 2 more days. Install " \
           "installs it now all the same." in out, out
    out = render(waiting_for=["B"], early=early, early_texts=texts, auto=False, wait_days=1)
    assert f"The main ring waits until the early ring runs ser2netweb {PATCH}:" in out and \
        "Then it waits 1 more day." in out, out
    out = render(ready_at=NOW, ready="2027-01-15 08:00", install_on="2027-01-15 08:00")
    assert f"installs ser2netweb {PATCH} by itself on 2027-01-15 08:00 (the server’s time)" \
        in out, out
    out = render(ready_at=NOW, ready="2027-01-15 08:00", auto=False)
    assert f"The main ring’s wait for ser2netweb {PATCH} ends on 2027-01-15 08:00" in out
    # a release that waits for an admin's approval too: installed once approved
    out = render(ready_at=NOW, ready="2027-01-15 08:00", install_on="2027-01-15 08:00",
                 approval=True)
    assert f"installs ser2netweb {PATCH} once approved, on 2027-01-15 08:00 (the server’s " \
           "time)" in out and "by itself on" not in out, out
    out = render(waiting_for=["B"], early=early, early_texts=texts, approval=True)
    assert f"Once approved, this node (main ring) installs ser2netweb {PATCH} when the early " \
           "ring runs it:" in out and "by itself" not in out, out
    out = render(gate="held", held_by="A", hold="rolled-back")
    assert f"Held: the early-ring node A was rolled back from ser2netweb {PATCH}. This node " \
           "(main ring) does not install it by itself. Install installs it now all the " \
           "same." in out, out
    assert 'class="warn-text"' in out
    out = render(gate="held", held_by="A", hold="failed", auto=False)
    assert f"Held: installing ser2netweb {PATCH} failed on the early-ring node A. The main " \
           "ring does not install it by itself." in out, out
    out = render(gate="held", held_by="A", hold="silent", silent_since="2027-01-14 02:10")
    assert f"was installing ser2netweb {PATCH}, or checking itself after it, when it was " \
           "last heard from (2027-01-14 02:10, the server’s time)" in out, out
    out = render(ring="early", gate="open")
    assert f"This node is in the early ring: it takes ser2netweb {PATCH}" in out
    out = render(gate="open", early_texts=["A: yes"])
    assert f"The early ring runs ser2netweb {PATCH}: A: yes." in out
    assert 'id="update-ring"' not in render(used=False) and \
        'id="update-ring"' not in render(version="")
    for state, text in (("checking", "not yet (just started, or checking itself)"),
                        ("installing", "not yet (installing)"), ("failed", "its installation "
                                                                           "failed"),
                        ("rolled-back", "rolled back"), ("silent", "not heard from since"),
                        ("shared", "not taken (another node uses its node ID too)")):
        assert text in updates_view.early_text({"node": "C", "state": state,
                                                "heard_at": NOW}), state
    token = i18n.set_language("tr")
    try:
        out = render(gate="held", held_by="A", hold="rolled-back")
        assert f"Bekletiliyor: erken halkadaki A düğümünde ser2netweb {PATCH} geri alındı." \
            in out, out
        assert updates_view.early_text(early[0]) == "A: evet"
        out = render(waiting_for=["B"], early=early, early_texts=texts, wait_days=3)
        assert "Sonra 3 gün daha bekler." in out, out
    finally:
        i18n.reset(token)
    print("the notice: what the main ring waits for (A: yes, B: not yet), the days, the "
          "date it installs on, held (rolled back, failed, silent), the early ring; nothing "
          "where the ring changes nothing; in Turkish too  OK")


def test_fleet_view():
    tpl = make_templates().env.get_template("_cluster_body.html")

    def node(name, ring, *, online=True, self_=False):
        return {"name": name, "self": self_, "online": online, "addr": f"{name}:8080",
                "ip": name, "port": 8080, "version": OLD, "mappings": [],
                "caps": frozenset(cluster_routes.NODE_CAPS),
                "updates": {"state": "current", "ring": ring} if online else {}}
    out = tpl.render(nodes=[node("this", "main", self_=True), node("old", ""),
                            node("first", "early"), node("gone", "early", online=False),
                            node("second", "early")], can_edit=False)
    table = out.split("cluster-nodes", 1)[1].split("</table>", 1)[0]
    head = re.search(r"<thead>(.*?)</thead>", table, re.S).group(1)
    assert re.findall(r"<th[^>]*>([^<]*)</th>", head) == [
        "Node", "Address", "Version", "Ring", "Updates"], head
    rows = re.findall(r"<tr>(.*?)</tr>", table.split("</thead>", 1)[1], re.S)
    names = [re.search(r"<strong>(.*?)</strong>", r).group(1) for r in rows]
    assert names == ["first", "second", "this", "old", "gone"], names
    rings = [re.search(r'data-label="Ring">(.*?)</td>', r).group(1) for r in rows]
    assert rings[:2] == ['<span class="tag">early</span>'] * 2 and rings[2] == "main" and \
        "—" in rings[3] and "—" in rings[4], rings
    assert all(r.count("<td") == 5 for r in rows)
    assert policy.RING_CAP in cluster_routes.NODE_CAPS
    print("the fleet view: a Ring column (early, main, — for an older or offline node), the "
          "early ring's nodes first  OK")


# ---------------------------------------------------------------------------- two nodes
KEY = "rings-test-cluster-key"
A_ID, B_ID = "ringnodea0000001", "ringnodeb0000002"


class Node:
    """A ser2netweb in this process: its web UI on 127.0.0.1 (uvicorn, an event loop of its
    own in a thread), the cluster on with manual peers only (no broadcast)."""

    def __init__(self, instance_id, name, peers, updates, port):
        self.port = port
        self.tmp = tempfile.mkdtemp(prefix="s2n-rings-")
        cfg = {"instance_id": instance_id, "secret_key": secrets.token_hex(16),
               "admin_ui": {"bind_ip": "127.0.0.1", "port": port, "node_name": name},
               "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                          "role": "admin", "pwd_version": 1}],
               "cluster": {"enabled": True, "key": KEY, "discovery": False,
                           "discovery_port": free_port(), "peers": peers},
               "updates": updates}
        self.state = AppState(ConfigStore(os.path.join(self.tmp, "config.json")),
                              AppConfig.from_dict(cfg))
        self.updates = self.state.updates
        self.loop = asyncio.new_event_loop()
        self.server = uvicorn.Server(uvicorn.Config(
            build_app(self.state), host="127.0.0.1", port=port, lifespan="off",
            log_config=None, log_level="warning", access_log=False))
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.serving = asyncio.run_coroutine_threadsafe(self.server.serve(), self.loop)
        end = time.monotonic() + 15
        while not self.server.started:
            assert time.monotonic() < end and not self.serving.done(), "the node did not start"
            time.sleep(0.05)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def run(self, coro, timeout=60.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        with contextlib.suppress(Exception):
            self.run(self.updates.stop())
        self.server.should_exit = True
        with contextlib.suppress(Exception):
            self.serving.result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_two_nodes():
    a = b = None
    with FakeGitHub() as gh, installer(Fake()) as fake:
        gh.publish(PATCH)
        port_a, port_b = free_port(), free_port()
        try:
            a = Node(A_ID, "line-main", [f"127.0.0.1:{port_b}"],
                     {"mode": "auto", "window": {"days": list(ANY_TIME.days), "start": "00:00",
                                                 "length_min": 1440}}, port_a)
            b = Node(B_ID, "lab-early", [f"127.0.0.1:{port_a}"],
                     {"mode": "notify", "ring": "early"}, port_b)
            a.updates.api = a.updates.site = gh.url
            b.updates.api = b.updates.site = gh.url

            def look():
                """A's pass of the mode auto, with fresh answers of B (as 15 minutes
                later: A asks the cluster for the ring at most that often)."""
                a.state.cluster.forget()
                a.updates._ring_polled_at = 0.0
                a.run(a.updates._auto())
                return a.updates.auto_status()

            a.run(a.updates.check())
            a.run(a.updates.wait_installing())
            a.run(a.updates.wait_relaying())
            st = look()
            r = st["ring"]
            assert st["state"] == "waiting-ring" and r["waiting_for"] == ["lab-early"], st
            assert r["early"][0]["id"] == B_ID and r["early"][0]["state"] == "behind", r
            assert not fake.calls
            # A's fleet view: B first, early
            browser = Browser(a.url)
            browser.login("admin", PW)
            code, _h, page = browser.get("/api/cluster/status")
            table = page.split("cluster-nodes", 1)[1].split("</table>", 1)[0]
            names = re.findall(r"<strong>(.*?)</strong>", table)
            assert code == 200 and names == ["lab-early", "line-main"], names
            assert 'data-label="Ring"><span class="tag">early</span>' in table and \
                'data-label="Ring">main</td>' in table, table
            # B is rolled back from it: A holds it
            b.updates._data["last"] = {"id": "1" * 16, "from": OLD, "to": PATCH,
                                       "state": "rolled-back", "detail": "x",
                                       "at": time.time()}
            st = look()
            assert st["ring"]["gate"] == "held" and st["ring"]["held_by"] == "lab-early", st
            holds = [r for r in a.state.read_audit() if r["action"] == "update_ring_hold"]
            assert len(holds) == 1 and "lab-early was rolled back" in holds[0]["detail"], holds
            # B moves to the main ring: no longer waited for, the release still held
            b.state.config.updates.ring = "main"
            st = look()
            assert st["ring"]["early"] == [] and st["ring"]["gate"] == "held", st["ring"]
            assert not fake.calls
            # the next release, once B (early again) runs it: A installs it by itself
            b.state.config.updates.ring = "early"
            gh.publish(PATCH2)
            a.run(a.updates.check())
            a.run(a.updates.wait_installing())
            a.run(a.updates.wait_relaying())
            st = look()
            assert st["ring"]["version"] == PATCH2 and st["ring"]["gate"] == "waiting", st
            kept = cluster_routes.__version__
            cluster_routes.__version__ = PATCH2   # (what B's answer says it runs)
            try:
                b.updates._data["last"] = {"id": "2" * 16, "from": OLD, "to": PATCH2,
                                           "state": "installed", "detail": "",
                                           "at": time.time()}
                st = look()
                assert st["ring"]["early"][0]["state"] == "checking", "just started"
                b.state.started_mono -= policy.RING_SETTLE_S   # (up half an hour)
                st = look()
            finally:
                cluster_routes.__version__ = kept
            a.run(a.updates.wait_installing())
            assert len(fake.calls) == 1 and fake.calls[0]["version"] == PATCH2, (
                st, fake.calls)
            opens = [r for r in a.state.read_audit() if r["action"] == "update_ring_open"]
            assert len(opens) == 1 and PATCH2 in opens[0]["detail"], opens
        finally:
            for node in (b, a):
                if node is not None:
                    node.close()
    print("two nodes (signed, manual peers): the main node waits for the early one, is held "
          "by its rollback (also once it moved to the main ring), shows it first in the "
          "fleet view, and installs the next release once the early node runs it  OK")


def main():
    test_report_and_record()
    test_defaults_and_early_ring()
    test_early_states()
    test_proof_and_days()
    test_silence_and_holds()
    test_failed_list_and_crash_loop()
    test_lift_after_ring_change()
    test_shared_ids()
    test_all_silent_and_forgotten()
    test_time_not_asked()
    test_checker_quiet_weeks()
    test_future_times()
    test_record_kept_small()
    test_decide()
    test_checker_waits_then_installs()
    test_checker_holds()
    test_checker_silent_installing_and_approval()
    test_checker_other_modes()
    test_polling_cadence()
    test_rest_and_pages()
    test_notice_markup()
    test_fleet_view()
    test_two_nodes()
    print("\nPASS: update rings")


if __name__ == "__main__":
    main()
