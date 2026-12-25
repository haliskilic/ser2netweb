"""What the auto mode may install by itself (ser2netweb/updates/policy.py).

  * self_verified(): only what this node verified itself: from GitHub the manifest's
    attestation (and, staged, the file's too); from a folder, a web server or a cluster
    node GitHub's manifest compared by this node ("match"). Never: an unverified release,
    one an admin approved by hand, a peer's release that rests on the relay's vouch, a
    folder's release not compared with GitHub (require_github_match off);
  * approval_reasons(): minor / major, and relay / unverified / unchecked for what this
    node did not verify itself; none for a verified patch release;
  * the maintenance window: the days it begins on, a window that crosses midnight (the day
    it began), "any time" (every day, 1440 minutes: always inside), both clock changes of
    a year (a window an hour shorter or longer), in a time zone set with time.tzset where
    there is one and with local-time functions of a made-up zone everywhere; the spread
    over the nodes, the end margin, catching up after a missed window;
  * decide(): every row of UPDATE_SPEC_P3.md 2.2, in its order.

Run: python3 tests/updates/test_update_policy.py
"""
import calendar
import contextlib
import os
import time

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb.config import UpdateWindow
from ser2netweb.updates import policy

OK = {"attestation": "ok", "sums": "ok"}
STAGED = {"attestation": "ok", "file_attestation": "ok", "sums": "ok"}
CURRENT, PATCH, MINOR = "3.3.0", "3.3.1", "3.4.0"

# A made-up zone with summer time as Central Europe has it in 2026: UTC+1, and UTC+2 from
# 2026-03-29 01:00 UTC (02:00 local becomes 03:00) to 2026-10-25 01:00 UTC (03:00 local
# becomes 02:00 again); the local-time functions decide() is given on every platform.
DST_ON = calendar.timegm((2026, 3, 29, 1, 0, 0))
DST_OFF = calendar.timegm((2026, 10, 25, 1, 0, 0))


def zone_localtime(t):
    off = 7200 if DST_ON <= t < DST_OFF else 3600
    g = time.gmtime(t + off)
    return time.struct_time(tuple(g)[:8] + (1 if off == 7200 else 0,))


def zone_mktime(tt):
    wall = calendar.timegm(tuple(tt)[:6])
    fits = [wall - off for off in (7200, 3600)
            if tuple(zone_localtime(wall - off))[:6] == tuple(time.gmtime(wall))[:6]]
    return float(min(fits)) if fits else float(wall - 3600)   # (a time the clock skips)


ZONE = {"localtime": zone_localtime, "mktime": zone_mktime}


def local(y, m, d, hh, mm, **fns):
    """Epoch seconds of a local time (the zone's functions, else this process's)."""
    return (fns.get("mktime") or time.mktime)((y, m, d, hh, mm, 0, 0, 0, -1))


@contextlib.contextmanager
def tz(name):
    """This process's local time zone is `name` inside the block (time.tzset)."""
    kept = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if kept is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = kept
        time.tzset()


def window(days=("mon", "tue", "wed", "thu", "fri", "sat", "sun"), start="02:00",
           length=60, missed="wait"):
    return UpdateWindow(days=list(days), start=start, length_min=length, missed=missed)


def test_self_verified():
    yes = [
        ("github", "available", OK, "", False),
        ("github", "available", STAGED, "", True),
        ("folder", "available", {"github": "match"}, "", False),
        ("url", "available", {"github": "match"}, "", True),
        # a peer's release this node compared with GitHub: the vouch played no part
        ("peer", "available", {"github": "match", "relay": "vouched"}, "", False),
        ("peer", "available", {"github": "match", "relay": "none"}, "", True),
    ]
    for args in yes:
        assert policy.self_verified(*args) == (True, ""), args
    no = [
        (("github", "available", OK, "", True), "file"),            # staged: the file's too
        (("github", "available", {"attestation": "unknown"}, "", False), "attestation"),
        (("github", "unverified", {"attestation": "missing"}, "", False), "unverified"),
        (("github", "available", STAGED, "admin", True), "approved by admin"),
        (("github", "rejected", STAGED, "", True), "rejected"),
        (("github", "", STAGED, "", True), "not checked"),
        # the 2026-12-05 decision: a relay's vouch alone never installs by itself
        (("peer", "available", {"github": "unreachable", "relay": "vouched"}, "", True),
         "relays it"),
        (("peer", "available", {"github": "skipped", "relay": "none"}, "", True),
         "require_github_match"),
        (("peer", "unverified", {"github": "unreachable", "relay": "none"}, "", True),
         "unverified"),
        (("folder", "available", {"github": "skipped"}, "", True), "require_github_match"),
        (("url", "unverified", {"github": "unreachable"}, "", True), "unverified"),
        (("url", "available", {}, "", True), "not checked"),
        (("folder", "available", {"github": "match"}, "admin", True), "approved by"),
        (("ftp", "available", {"github": "match"}, "", True), "unknown source"),
        (("github", "available", None, "", False), "attestation"),
    ]
    for args, words in no:
        ok, why = policy.self_verified(*args)
        assert not ok and words in why, (args, why)
    print("self_verified: GitHub's attestations, or GitHub's manifest compared by this node; "
          "never a vouch alone, an approval, an unverified or unchecked release  OK")


def test_approval_reasons():
    cases = [
        (("3.3.0", "3.3.1", "github", "available", OK), []),
        (("3.3.0", "3.3.1", "github", "available", {"attestation": "unknown"}), []),
        (("3.3.0-rc.1", "3.3.0", "github", "available", OK), []),
        (("3.3.0", "3.4.0", "github", "available", OK), ["minor"]),
        (("3.3.0", "4.0.0", "github", "available", OK), ["major"]),
        (("3.3.0", "3.3.1", "github", "unverified", {"attestation": "missing"}),
         ["unverified"]),
        (("3.3.0", "3.4.0", "github", "unverified", {"attestation": "other"}),
         ["minor", "unverified"]),
        (("3.3.0", "3.3.1", "folder", "available", {"github": "match"}), []),
        (("3.3.0", "3.3.1", "folder", "available", {"github": "skipped"}), ["unchecked"]),
        (("3.3.0", "3.3.1", "url", "unverified", {"github": "unreachable"}), ["unverified"]),
        (("3.3.0", "3.3.1", "url", "available", {}), ["unverified"]),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "match", "relay": "vouched"}), []),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "unreachable",
                                                  "relay": "vouched"}), ["relay"]),
        (("3.3.0", "4.0.0", "peer", "available", {"github": "unreachable",
                                                  "relay": "vouched"}), ["major", "relay"]),
        (("3.3.0", "3.3.1", "peer", "available", {"github": "skipped", "relay": "none"}),
         ["unchecked"]),
        (("3.3.0", "3.3.1", "peer", "unverified", {"github": "unreachable", "relay": "none"}),
         ["unverified"]),
        # no update at all (older, the same, a pre-release): never without an admin
        (("3.3.1", "3.3.0", "github", "available", OK), ["unverified"]),
        (("3.3.0", "3.3.0", "github", "available", OK), ["unverified"]),
        (("3.3.0", "3.3.1-rc.1", "github", "available", OK), ["unverified"]),
    ]
    for args, want in cases:
        got = policy.approval_reasons(*args)
        assert got == want, (args, got, want)
        assert all(r in policy.REASONS for r in got), got
    print("approval_reasons: minor / major, relay / unverified / unchecked; none for a "
          "patch this node verified (or whose download still asks GitHub)  OK")


def test_constants():
    assert policy.AUTO_STATES[0] == "off" and "approval-needed" in policy.AUTO_STATES
    assert len(set(policy.AUTO_STATES)) == len(policy.AUTO_STATES)
    d = policy.Decision("waiting-window", at=10.0)
    assert (d.why, d.reasons) == ("", ()) and policy.Window(1.0, 2.0).end == 2.0
    print("the auto states, Decision and Window  OK")


def _windows(fns):
    """The window math with the local-time functions `fns` ({} for this process's)."""
    # the days a window begins on
    w = window(days=("mon", "wed"))
    mon = local(2026, 1, 5, 2, 0, **fns)
    for now, want in ((mon - 1, None), (mon, mon), (mon + 3599, mon), (mon + 3600, None),
                      (local(2026, 1, 6, 2, 30, **fns), None)):
        got = policy.window_at(w, now, **fns)
        assert (got.start if got else None) == want, (now - mon, got)
    tue = local(2026, 1, 6, 2, 30, **fns)
    assert policy.last_window(w, tue, **fns) == policy.Window(mon, mon + 3600)
    assert policy.last_window(w, mon + 60, **fns).start == local(2025, 12, 31, 2, 0, **fns)
    assert policy.next_window(w, mon, **fns).start == local(2026, 1, 7, 2, 0, **fns)
    assert policy.next_window(w, mon - 1, **fns).start == mon
    # a window that crosses midnight belongs to the day it began
    w = window(days=("fri",), start="23:30", length=120)
    fri = local(2026, 1, 9, 23, 30, **fns)
    sat = local(2026, 1, 10, 0, 30, **fns)
    assert policy.window_at(w, sat, **fns) == policy.Window(fri, fri + 7200)
    assert policy.window_at(w, fri + 7200, **fns) is None
    assert policy.last_window(w, fri + 7201, **fns).start == fri
    assert policy.next_window(w, sat, **fns).start == local(2026, 1, 16, 23, 30, **fns)
    # any time: every day for 1440 minutes, also over both clock changes
    w = window(length=1440)
    assert policy.any_time(w) and not policy.any_time(window(days=("mon",), length=1440))
    for y, m, d in ((2026, 1, 5), (2026, 3, 28), (2026, 10, 24)):
        t = local(y, m, d, 0, 0, **fns)
        for now in range(int(t), int(t) + 3 * 86400, 997):
            assert policy.window_at(w, now, **fns) is not None, (y, m, d, now - t)
    # a day the clock changes: an hour shorter in spring, an hour longer in autumn
    w = window(start="00:30", length=180)
    for (y, m, d), seconds in (((2026, 3, 29), 7200), ((2026, 10, 25), 4 * 3600)):
        start = local(y, m, d, 0, 30, **fns)
        got = policy.window_at(w, start + 60, **fns)
        assert got is not None and got.start == start and got.end - got.start == seconds, \
            (y, m, d, got)


def test_window():
    _windows(ZONE)
    said = "a made-up zone's local-time functions"
    if hasattr(time, "tzset"):
        with tz("Europe/Berlin"):
            if time.localtime(local(2026, 7, 1, 12, 0)).tm_isdst == 1:
                _windows({})
                said += " and TZ=Europe/Berlin (time.tzset)"
    print(f"the window ({said}): the days it begins on, across midnight, any time, an hour "
          "shorter or longer on the days the clock changes  OK")


def test_spread_and_catching_up():
    w = window()
    spreads = [policy.spread_s(f"{i:016x}", w) for i in range(64)]
    assert all(0 <= s < 1800 for s in spreads) and len(set(spreads)) > 50, spreads
    assert policy.spread_s("a1b2", w) == policy.spread_s("a1b2", window())
    assert all(policy.spread_s(f"{i:016x}", window(length=15)) < 450 for i in range(64))
    assert max(policy.spread_s(f"{i:016x}", window(length=600)) for i in range(64)) < 1800
    assert policy.spread_s("a1b2", window(length=1440)) == 0, "any time: no spread"
    # catching up: missed at-start, off during the last window, ten minutes after the start
    w = window(missed="at-start")
    day = local(2026, 1, 7, 2, 0, **ZONE)
    now = day + 6 * 3600
    before = day - 86400

    def up(*a, **kw):
        return policy.catching_up(*a, **kw, **ZONE)
    assert up(w, now, before, now - 601) and up(w, now, 0.0, now - 601)
    assert not up(w, now, before, now - 599), "not before CATCH_UP_DELAY_S"
    assert not up(w, now, day, now - 601), "it ran during its last window"
    assert not up(window(), now, before, now - 601), "missed: wait"
    assert not up(w, day + 86400 + 10, before, now), "the next window has begun"
    assert not up(window(length=1440, missed="at-start"), now, before, now - 601)
    # a node that ran through the window missed nothing, whatever its mode or its settings
    # were then; one started when nothing could be installed in it any more did
    end = day + 3600
    assert not up(w, now, 0.0, day - 3 * 86400) and not up(w, now, before, day + 60)
    assert not up(w, now, before, end - policy.AUTO_END_MARGIN_S - 1)
    assert up(w, now, before, end - policy.AUTO_END_MARGIN_S + 60)
    print("spread: deterministic, below half the window and 30 minutes, none for any time; "
          "catching up after a missed window, from ten minutes after the start until the "
          "next window  OK")


W = window()
NODE = "0123456789abcdef"
SPREAD = policy.spread_s(NODE, W)
T0 = local(2026, 1, 7, 2, 0, **ZONE)        # a window's start (the made-up zone)
INSIDE = T0 + SPREAD + 1
GITHUB = {"kind": "github", "where": ""}


def offered(version=PATCH, state="available", source=GITHUB, verification=None, problems=()):
    return {"state": state, "latest": {"version": version}, "source": source,
            "verification": OK if verification is None else verification,
            "problems": list(problems)}


def staged(version=PATCH, state="available", source=GITHUB, verification=None,
           approved_by=""):
    return {"version": version, "state": state, "source": source,
            "verification": STAGED if verification is None else verification,
            "approved_by": approved_by}


def decide(**kw):
    args = dict(mode="auto", offered=offered(), staged=staged(),
                installer_kind="windows-service", restarts=True, available=True, why_not="",
                trusted=None, failed=None, approved=None, busy=[], window=W, seen=0.0,
                started_at=T0 - 86400, now=INSIDE, node_id=NODE, current=CURRENT, **ZONE)
    args.update(kw)
    return policy.decide(**args)


def test_decide():
    def is_(d, state, *words, at=None, reasons=None):
        assert d.state == state, (state, d)
        for word in words:
            assert word in d.why, (word, d)
        if at is not None:
            assert d.at == at, (d.at - T0, at - T0, d)
        if reasons is not None:
            assert d.reasons == tuple(reasons), d
        assert d.state in policy.AUTO_STATES
    folder = {"kind": "folder", "where": "/srv/updates/ser2netweb"}
    # off, nothing
    for mode in ("off", "notify", "download"):
        is_(decide(mode=mode), "off")
    for o in (None, offered(state="rejected"), offered(state="current"), offered(state="failed"),
              offered(version=CURRENT), offered(version="3.2.9"), offered(version="3.3.1-rc.1")):
        is_(decide(offered=o), "nothing")
    # manual: failed before, can't, does not restart, min_from, root does not trust it
    is_(decide(failed={"version": PATCH, "reason": "it did not start"},
               offered=offered(MINOR)), "manual", "failed before (it did not start)")
    # it ran here and an older version was put back by hand: not again by itself, unless an
    # admin approved it since
    back = {"to": PATCH, "state": "installed", "at": 1000.0}
    is_(decide(went_back=back), "manual", PATCH, "was put back since")
    is_(decide(went_back=back, approved={"version": PATCH, "at": 900.0}), "manual")
    is_(decide(went_back=back, approved={"version": PATCH, "at": 1100.0}), "install")
    is_(decide(available=False, why_not="pip is missing"), "manual", "pip is missing")
    is_(decide(restarts=False, installer_kind="pip"), "manual", "ready to install",
        "restart ser2netweb")
    is_(decide(restarts=False, staged=None), "manual", "downloaded first")
    is_(decide(offered=offered(problems=[{"code": "min-from", "args": [PATCH, "3.3.5"]}])),
        "manual", "only from 3.3.5")
    linux = {"installer_kind": "linux-systemd"}
    skipped = {"github": "skipped", "sums": "ok"}
    is_(decide(**linux, trusted=[{"kind": "github"}],
               offered=offered(source=folder, verification=skipped),
               staged=staged(source=folder, verification=skipped),
               approved={"version": PATCH}), "manual", "root's updater does not trust",
        "folder /srv/updates/ser2netweb")
    is_(decide(**linux, trusted=[{"kind": "folder", "path": "/srv/updates/ser2netweb/"}],
               offered=offered(source=folder, verification=skipped),
               staged=staged(source=folder, verification=skipped),
               approved={"version": PATCH, "reasons": ["unchecked"]}), "install")
    match = {"github": "match", "sums": "ok"}
    is_(decide(**linux, trusted=[{"kind": "github"}], offered=offered(source=folder,
               verification=match), staged=staged(source=folder, verification=match)),
        "install")   # (root takes GitHub's manifest and checks the staged file against it)
    is_(decide(**linux, trusted=[], approved={"version": PATCH}), "manual", "github")
    is_(decide(**linux, trusted=[{"kind": "github"}]), "install")
    # approval-needed: minor / major, a relay's vouch, unverified, unchecked
    is_(decide(offered=offered(MINOR), staged=staged(MINOR)), "approval-needed",
        "a minor release", reasons=["minor"])
    is_(decide(offered=offered("4.0.0")), "approval-needed", reasons=["major"])
    peer = {"kind": "peer", "where": "node-2"}
    vouched = {"github": "unreachable", "relay": "vouched", "sums": "ok"}
    is_(decide(offered=offered(source=peer, verification=vouched),
               staged=staged(source=peer, verification=vouched)), "approval-needed",
        "relays it", reasons=["relay"])
    is_(decide(offered=offered(state="unverified", source=folder,
                               verification={"github": "unreachable"})),
        "approval-needed", reasons=["unverified"])
    is_(decide(offered=offered(source=folder, verification=skipped)), "approval-needed",
        reasons=["unchecked"])
    is_(decide(offered=offered(MINOR), approved={"version": PATCH}), "approval-needed")
    # ... approved: downloaded when it is installed, in the window
    is_(decide(offered=offered(MINOR), staged=None, approved={"version": MINOR}), "install")
    is_(decide(offered=offered(state="unverified", source=folder,
                               verification={"github": "unreachable"}), staged=None,
               approved={"version": PATCH, "reasons": ["unverified"]}), "install")
    # ... for what it was approved for only
    away = offered(MINOR, state="unverified", source=folder,
                   verification={"github": "unreachable"})
    for given in ({}, {"reasons": ["minor"]}, {"reasons": ["minor", "unchecked"]}):
        is_(decide(offered=away, approved={"version": MINOR, **given}), "approval-needed",
            reasons=["minor", "unverified"])
    is_(decide(offered=away, approved={"version": MINOR, "reasons": ["minor", "unverified"]}),
        "install")
    is_(decide(offered=offered(source=peer, verification=vouched),
               approved={"version": PATCH, "reasons": ["unverified"]}), "install")
    # waiting-download: not staged, or staged without this node's own verification
    is_(decide(staged=None), "waiting-download", "not downloaded")
    is_(decide(staged=staged(MINOR)), "waiting-download")
    is_(decide(staged=staged(verification=OK)), "waiting-download", "this installation's file")
    is_(decide(staged=staged(approved_by="admin")), "waiting-download", "approved by admin")
    is_(decide(staged=staged(state="unverified")), "waiting-download", "unverified")
    # waiting-window: outside, before this node's spread, in the end margin
    nxt = local(2026, 1, 8, 2, 0, **ZONE)
    is_(decide(now=T0 - 3600), "waiting-window", at=T0 + SPREAD)
    is_(decide(now=T0 + SPREAD - 1), "waiting-window", at=T0 + SPREAD)
    is_(decide(now=T0 + 3600 - policy.AUTO_END_MARGIN_S + 1), "waiting-window",
        at=nxt + SPREAD)
    is_(decide(now=T0 + 3600 - policy.AUTO_END_MARGIN_S - 1), "install")
    is_(decide(now=T0 + 7200, busy=["a capture runs"]), "waiting-window", at=nxt + SPREAD)
    # catching up (missed at-start): from ten minutes after the start
    w = window(missed="at-start")
    late = T0 + 6 * 3600
    is_(decide(window=w, now=late, seen=T0 - 86400, started_at=late - 601), "install")
    is_(decide(window=w, now=late, seen=T0 - 86400, started_at=late - 10), "waiting-window",
        at=late - 10 + policy.CATCH_UP_DELAY_S)
    is_(decide(window=w, now=late, seen=T0, started_at=late - 601), "waiting-window",
        at=nxt + SPREAD)
    # any time: always, no spread
    is_(decide(window=window(length=1440), now=T0 - 3600), "install")
    # waiting-busy, then install
    is_(decide(busy=["CAN bus “a”: a capture is running."]), "waiting-busy", "a capture",
        at=INSIDE + policy.AUTO_RETRY_S)
    is_(decide(), "install")
    print("decide(): off, nothing, manual (failed before, can't, does not restart, min_from, "
          "a source root's updater does not trust), approval-needed (minor, major, relay, "
          "unverified, unchecked), waiting-download, waiting-window (spread, end margin, "
          "catching up, any time), waiting-busy, install  OK")


def test_node_from():
    """From when this node installs: its own start in the window (the spread), not the
    window's start; what decide() waits for in "waiting-window"."""
    nxt = local(2026, 1, 8, 2, 0, **ZONE)

    def node(now, w=W, seen=0.0, started_at=T0 - 86400, node_id=NODE):
        return policy.node_from(w, now, node_id, seen, started_at, **ZONE)
    assert 0 < SPREAD, "the test's node starts some time into the window"
    assert node(T0 - 3600) == T0 + SPREAD, "before the window: this node's start in it"
    assert node(T0 + SPREAD - 1) == T0 + SPREAD, "in the window, before its own start"
    assert node(INSIDE) == T0 + SPREAD <= INSIDE, "inside its part: since then (now)"
    assert node(T0 + 3600 - policy.AUTO_END_MARGIN_S + 1) == nxt + SPREAD, "the end margin"
    assert node(T0 + 7200) == nxt + SPREAD
    other = "fedcba9876543210"
    assert node(T0 - 3600, node_id=other) == T0 + policy.spread_s(other, W) != T0 + SPREAD
    # catching up: from ten minutes after the start, and from then on
    w = window(missed="at-start")
    late = T0 + 6 * 3600
    assert node(late, w, T0 - 86400, late - 10) == late - 10 + policy.CATCH_UP_DELAY_S
    assert node(late, w, T0 - 86400, late - 601) == late - 601 + policy.CATCH_UP_DELAY_S
    assert node(late, w, T0, late - 601) == nxt + SPREAD, "it ran in its last window"
    # any time: now
    assert node(T0 - 3600, window(length=1440)) == T0 - 3600
    # decide() waits for exactly that
    for now in (T0 - 3600, T0 + SPREAD - 1, T0 + 7200):
        d = decide(now=now)
        assert d.state == "waiting-window" and d.at == node(now), (now - T0, d)
    print("node_from(): this node's own start in the window it is in or the next (the "
          "spread), the catch-up, now for any time; decide() waits for it  OK")


def test_service_window_texts():
    # the times decide() names are the server's local times
    assert policy.local_text(T0, zone_localtime) == "2026-01-07 02:00"
    assert policy.window_key(W, INSIDE, **ZONE) == T0
    assert policy.window_key(window(missed="at-start"), T0 + 6 * 3600, **ZONE) == T0
    d = decide(now=T0 - 3600)
    assert "from 2026-01-07 02:" in d.why, d
    print("the window's times as the server's local time; the window an attempt belongs "
          "to  OK")


def main():
    test_self_verified()
    test_approval_reasons()
    test_constants()
    test_window()
    test_spread_and_catching_up()
    test_decide()
    test_node_from()
    test_service_window_texts()
    print("\nPASS: what the auto mode may install by itself, and when")


if __name__ == "__main__":
    main()
