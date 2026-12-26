"""When the auto mode installs a release by itself, and what an admin has to approve.

Only a PATCH release is installed without an admin, and only when this node verified it
itself (self_verified), it is staged and verified again at the hand-over, the installation
restarts by itself (install.RESTARTING), its installation never failed before, it is
inside the maintenance window (or catching up after a missed one) and nothing runs that it
would interrupt (guards.busy()). A minor or major release, a release that rests on a
cluster node's word (its relay vouch), an unverified one and a folder's or web server's
release that was not compared with GitHub wait for an admin's approval
(approval_reasons); the window then installs it.

Update rings (3.5.0): a node in the early ring takes a release as it did before; one in the
main ring (the default) installs it by itself only when the ring gate is open (ring_gate):
every early-ring node the cluster heard from in the last RING_HEARD_S runs it (or a newer
one, unless that node's list of failed versions has it) well (its check of itself passed,
or it was updated another way, and it has been up RING_SETTLE_S), none of them failed it or
was rolled back from it (remembered per version), none went silent while it installed it
or checked itself after it, none answers under a node ID several nodes use, an early-ring
node was seen running it at all (an early ring that is only silent opens nothing), and
updates.ring_wait_days have passed since then (with no early-ring node, or all of them
silent for RING_FORGET_S and forgotten: since this node found it; the time in which no
release was offered, so nobody asked them, is no silence: listen()). With no early-ring node
and no wait the gate is open at once, as before. An admin's approval does not open it; an
admin's Install and a fleet rollout don't ask it. What the nodes said is kept in the record
of observe() (the update state file's "rings").

Standard library only: pure functions of what the update checker knows (service.py calls
decide() on every pass of its loop in the auto mode).
"""
from __future__ import annotations

import datetime
import hashlib
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Optional

from .version import MAJOR, MINOR, PATCH, classify, newer, parse

AUTO_RETRY_S = 300.0         # something ran that an install would interrupt: try again then
AUTO_END_MARGIN_S = 300.0    # no automatic install starts this close to a window's end
CATCH_UP_DELAY_S = 600.0     # a node that missed its window catches up this long after start
SPREAD_MAX_S = 1800          # nodes with the same window start up to this far into it

AUTO_STATES = ("off", "nothing", "manual", "approval-needed", "waiting-download",
               "waiting-window", "waiting-busy", "install", "installing", "waiting-ring")
# why a release waits for an admin's approval
REASONS = ("minor", "major", "relay", "unverified", "unchecked")

_SOURCE_KINDS = ("github", "folder", "url", "peer")


@dataclass(frozen=True)
class Window:
    """One maintenance window: from `start` to `end` (epoch seconds)."""
    start: float
    end: float


@dataclass(frozen=True)
class Decision:
    """What the auto mode does now (`state`, one of AUTO_STATES), why (English, one line),
    when to look again (`at`, epoch seconds, None: at the next check) and, for
    approval-needed, the REASONS."""
    state: str
    why: str = ""
    at: Optional[float] = None
    reasons: tuple[str, ...] = ()


def self_verified(source_kind: str, state: str, verification: Any, approved_by: str = "",
                  staged: bool = False) -> tuple[bool, str]:
    """(True, "") when this node verified the release itself, else (False, why): the check
    found it `available` and no admin approved it by hand, and
      github            the manifest's attestation is "ok" (and, once `staged`, the
                        attestation of this installation's file too);
      folder, url, peer this node compared the manifest with GitHub's itself (github
                        "match"; for a peer the relay's vouch then played no part).
    Not self-verified: an unverified release, a peer's release that rests on the relay's
    vouch, a folder's or URL's release that was not compared with GitHub (github
    "skipped": trusted as configured)."""
    v = verification if isinstance(verification, dict) else {}
    if source_kind not in _SOURCE_KINDS:
        return False, f"unknown source {source_kind!r}"
    if state != "available":
        return False, f"the release is {state or 'not checked'}"
    if approved_by:
        return False, f"approved by {approved_by}, not verified by this node"
    if source_kind == "github":
        if v.get("attestation") != "ok":
            return False, "GitHub's attestation of the manifest was not found"
        if staged and v.get("file_attestation") != "ok":
            return False, "GitHub's attestation of this installation's file was not found"
        return True, ""
    if v.get("github") == "match":
        return True, ""
    if source_kind == "peer" and v.get("relay") == "vouched":
        return False, "only the cluster node that relays it compared it with GitHub"
    if v.get("github") == "skipped":
        return False, "not compared with GitHub (require_github_match is off)"
    return False, f"not compared with GitHub ({v.get('github') or 'not checked'})"


def approval_reasons(current: str, version: str, source_kind: str, state: str,
                     verification: Any) -> list[str]:
    """Why installing `version` over `current` waits for an admin's approval (REASONS, in
    that order); [] for a patch release this node verified itself, or one whose GitHub
    attestation the download still has to find (staging requires both attestations)."""
    v = verification if isinstance(verification, dict) else {}
    out: list[str] = []
    kind = classify(current, version)
    if kind == MINOR:
        out.append("minor")
    elif kind == MAJOR:
        out.append("major")
    elif kind != PATCH:
        out.append("unverified")   # (no update at all: never installed; decide() says so)
        return out
    if state == "unverified":
        out.append("unverified")
    elif source_kind == "github":
        pass   # (attestation "ok", or "unknown" until the download asks GitHub again)
    elif v.get("github") != "match":
        if source_kind == "peer" and v.get("relay") == "vouched":
            out.append("relay")
        elif v.get("github") == "skipped":
            out.append("unchecked")
        else:
            out.append("unverified")
    return out


def approval_covers(approved: Any, version: str, reasons: Iterable[str]) -> bool:
    """Whether the admin's approval `approved` ({"version", "reasons", ...}) is for
    `version` and for every one of `reasons` (approval_reasons() now): a minor release
    approved while it was verified is not approved once it is not. An approval of a release
    that was not verified at all covers one a relay vouches for; one that names no reasons
    (none was kept) covers a minor or major release."""
    if not isinstance(approved, dict) or approved.get("version") != version:
        return False
    given = approved.get("reasons")
    covers = {r for r in given if isinstance(r, str)} if isinstance(given, (list, tuple)) \
        else {"minor", "major"}
    if "unverified" in covers:
        covers.add("relay")
    return set(reasons) <= covers


# ---- the window ----
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")   # (config.WEEKDAYS)
_LOOK_BACK_DAYS = 9    # last_window() looks this far back (eight days, and a day's margin)


def _settings(w: Any) -> tuple[frozenset[str], int, int, int]:
    """(the days, the start's hour and minute, the length in minutes) of the window
    settings `w`; what can't be used reads as the default (every day, 02:00, 60 minutes)."""
    days = frozenset(d for d in getattr(w, "days", None) or () if d in _WEEKDAYS)
    try:
        hh, mm = (int(x) for x in str(getattr(w, "start", "02:00")).split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
    except ValueError:
        hh, mm = 2, 0
    length = getattr(w, "length_min", 60)
    if not isinstance(length, int) or isinstance(length, bool):
        length = 60
    return days or frozenset(_WEEKDAYS), hh, mm, min(max(length, 15), 1440)


def any_time(w: Any) -> bool:
    """Whether the window settings `w` say "any time": every day, 1440 minutes (each window
    ends where the next begins)."""
    days, _hh, _mm, length = _settings(w)
    return len(days) == 7 and length >= 1440


def _windows(w: Any, now: float, first: int, last: int, localtime: Any,
             mktime: Any) -> list[Window]:
    """The windows of `w` that begin on the local dates `first`..`last` days from the date
    of `now`, in order. Start and end are local times made into epoch seconds (mktime), so a
    window on a day the clock changes may be an hour shorter or longer."""
    days, hh, mm, length = _settings(w)
    t = localtime(now)
    today = datetime.date(t.tm_year, t.tm_mon, t.tm_mday)
    out = []
    for k in range(first, last + 1):
        d = today + datetime.timedelta(days=k)
        if _WEEKDAYS[d.weekday()] not in days:
            continue
        start = float(mktime((d.year, d.month, d.day, hh, mm, 0, 0, 0, -1)))
        end = float(mktime((d.year, d.month, d.day, hh, mm + length, 0, 0, 0, -1)))
        out.append(Window(start, max(end, start)))
    return out


def window_at(w: Any, now: float, *, localtime=time.localtime,
              mktime=time.mktime) -> Optional[Window]:
    """The window of the settings `w` (config.UpdateWindow) that `now` is in
    (start <= now < end), else None. A window that crosses midnight belongs to the day it
    began; local time, so a window on a day the clock changes may be an hour shorter or
    longer."""
    inside = [x for x in _windows(w, now, -2, 0, localtime, mktime) if x.start <= now < x.end]
    return inside[-1] if inside else None


def last_window(w: Any, now: float, *, localtime=time.localtime,
                mktime=time.mktime) -> Optional[Window]:
    """The latest window of `w` that has ended by `now` (within the last eight days), else
    None."""
    ended = [x for x in _windows(w, now, -_LOOK_BACK_DAYS, 0, localtime, mktime)
             if x.end <= now]
    return max(ended, key=lambda x: x.end) if ended else None


def next_window(w: Any, now: float, *, localtime=time.localtime,
                mktime=time.mktime) -> Window:
    """The first window of `w` that begins after `now`."""
    later = [x for x in _windows(w, now, 0, 8, localtime, mktime) if x.start > now]
    if later:
        return min(later, key=lambda x: x.start)
    # (only with local times that never come: a week later then)
    return Window(now + 7 * 86400.0, now + 7 * 86400.0 + _settings(w)[3] * 60.0)


def spread_s(node_id: str, w: Any) -> int:
    """How many seconds into each window this node starts its automatic installs, so that
    nodes with the same window don't all restart at once: from the node's id
    (deterministic), below min(SPREAD_MAX_S, half the window); 0 for "any time"."""
    if any_time(w):
        return 0
    span = max(1, min(SPREAD_MAX_S, _settings(w)[3] * 60 // 2))
    return int(hashlib.sha256(str(node_id).encode("utf-8")).hexdigest()[:8], 16) % span


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value == value else 0.0


def catch_up_from(w: Any, now: float, seen: float, started_at: float, *,
                  localtime=time.localtime, mktime=time.mktime) -> Optional[float]:
    """With w.missed "at-start", when this node did not run during its last window (`seen`
    is older than that window's start, and it started, `started_at`, only when nothing
    could be installed in that window any more: a node that ran through it in another mode,
    or with other days or times set, missed nothing) and the next window has not begun: from
    when it catches up (CATCH_UP_DELAY_S after its start); else None."""
    if getattr(w, "missed", "wait") != "at-start" or any_time(w):
        return None
    last = last_window(w, now, localtime=localtime, mktime=mktime)
    if last is None or _number(seen) >= last.start \
            or 0.0 < _number(started_at) < last.end - AUTO_END_MARGIN_S:
        return None
    # (the window after the one it missed: it may run now, or come later)
    if now >= next_window(w, last.start, localtime=localtime, mktime=mktime).start:
        return None
    return _number(started_at) + CATCH_UP_DELAY_S


def catching_up(w: Any, now: float, seen: float, started_at: float, *,
                localtime=time.localtime, mktime=time.mktime) -> bool:
    """With w.missed "at-start": True when this node did not run during its last window
    (`seen`, the start of the latest window its loop ran in, is older than that window's
    start), it started CATCH_UP_DELAY_S ago or more, and the next window has not begun."""
    begins = catch_up_from(w, now, seen, started_at, localtime=localtime, mktime=mktime)
    return begins is not None and now >= begins


def node_from(w: Any, now: float, node_id: str, seen: float, started_at: float, *,
              localtime=time.localtime, mktime=time.mktime) -> float:
    """From when this node installs a release by itself (the window's rules only: what it
    waits for besides is decide()'s): its own start in the window it is in (the window's
    start plus spread_s), while that start has passed and the window's last
    AUTO_END_MARGIN_S have not begun; else catching up (w.missed "at-start"), from
    catch_up_from(); else its start in the next window, or the catch-up's when that comes
    first. "Any time": `now`. A time <= `now` means it may install now."""
    if any_time(w):
        return now
    spread = spread_s(node_id, w)
    cur = window_at(w, now, localtime=localtime, mktime=mktime)
    opens = cur.start + spread if cur is not None else None
    if cur is not None and opens is not None and opens <= now < cur.end - AUTO_END_MARGIN_S:
        return opens
    begins = catch_up_from(w, now, seen, started_at, localtime=localtime, mktime=mktime)
    if begins is not None and now >= begins:
        return begins
    nxt = next_window(w, now, localtime=localtime, mktime=mktime)
    at = opens if opens is not None and now < opens else nxt.start + spread
    return min(at, begins) if begins is not None else at


def window_key(w: Any, now: float, *, localtime=time.localtime,
               mktime=time.mktime) -> float:
    """Which window `now` belongs to, for "one automatic attempt per window": the start of
    the window it is in, else (catching up) of the last one; 0 without one."""
    cur = window_at(w, now, localtime=localtime, mktime=mktime)
    if cur is None:
        cur = last_window(w, now, localtime=localtime, mktime=mktime)
    return cur.start if cur is not None else 0.0


def local_text(t: float, localtime=time.localtime) -> str:
    """An epoch time as the server's local time, "YYYY-MM-DD HH:MM"."""
    try:
        return time.strftime("%Y-%m-%d %H:%M", localtime(t))
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


# ---- update rings ----
RINGS = ("early", "main")        # (config.UPDATE_RINGS)
RING_CAP = "update-rings"        # a node's cap: its "updates" summary says its "ring"
RING_HEARD_S = 86400.0           # an early-ring node silent for longer is not waited for
RING_FORGET_S = 7 * 86400.0      # ... and one silent for longer than this is forgotten
RING_PAUSE_S = 2 * 86400.0       # not asked for longer than this: that time is no silence
RING_SETTLE_S = 1800.0           # a node runs a release well once it has been up this long
GATES = ("open", "waiting", "held")
EARLY_STATES = ("healthy", "checking", "installing", "behind", "failed", "rolled-back",
                "shared", "silent")
RING_EARLY_KEPT = 64             # early-ring nodes the record keeps (the last heard from)
RING_VERSIONS_KEPT = 10          # releases it keeps (the newest)
RING_FAILED_KEPT = 10            # versions a node's answer lists as failed there, at most
_FAILED = ("failed", "rolled-back")
# what holds a release in the record's failures: those, and "silent" - an early-ring node
# forgotten after RING_FORGET_S while it was installing the release or checking itself
# after it (its later silence must not reopen the gate: only its own installation of the
# release that held lifts it, _lift)
_HOLDS = (*_FAILED, "silent")
_UNDER_WAY = ("installing", "waiting-restart")   # a node's install states of an update
_DAY_S = 86400.0


@dataclass(frozen=True)
class Gate:
    """The ring gate of the release `version` for this node: "open" (it may be installed
    by itself), "waiting" (for the early-ring nodes `waiting_for`, or until `ready_at`) or
    "held" (`held_by` failed it or was rolled back from it, or went silent while it
    installed it or checked itself after it: `hold` "failed", "rolled-back" or "silent");
    `why` in words (English, one line); `early`: each early-ring node not forgotten
    ({"id", "node", "version", "state" (EARLY_STATES), "heard_at"}); `ready_at`: when the
    wait ends or ended (None while the early ring does not run it, or it is held);
    `held_at`: for a hold by silence, when `held_by` was last heard from."""
    state: str
    why: str = ""
    version: str = ""
    ready_at: Optional[float] = None
    waiting_for: tuple[str, ...] = ()
    held_by: str = ""
    early: tuple[dict[str, Any], ...] = ()
    hold: str = ""
    held_at: Optional[float] = None


def _word(value: Any, limit: int = 64) -> str:
    """A text of a node's answer as the record keeps it: one line, at most `limit`."""
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _time(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value == value and value > 0 else None


def _last(value: Any) -> Optional[dict[str, Any]]:
    """A node's last installation ({"to", "state", "at"}: `at` by its own clock), else
    None."""
    if not isinstance(value, dict) or not _word(value.get("to"), 40):
        return None
    return {"to": _word(value.get("to"), 40), "state": _word(value.get("state"), 40),
            "at": _time(value.get("at"))}


def _failed_list(value: Any) -> dict[str, Optional[float]]:
    """A node's list of the versions whose installation failed there ([{"version", "at"}],
    `at` by its own clock; summary()'s "failed") as {version: at}, the last
    RING_FAILED_KEPT."""
    out: dict[str, Optional[float]] = {}
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and parse(_word(item.get("version"), 40)) is not None:
            out[_word(item.get("version"), 40)] = _time(item.get("at"))
        elif isinstance(item, str) and parse(_word(item, 40)) is not None:
            out[_word(item, 40)] = None
    return dict(list(out.items())[-RING_FAILED_KEPT:])


def ring_report(data: Any) -> Optional[dict[str, Any]]:
    """A cluster node's /api/cluster/local answer as the ring reads it: {"id", "name",
    "ring" ("early", "main"; "" for a node before 3.5.0, which is in no ring), "version",
    "install" (its install state), "latest" (the release its check found), "last"
    ({"to", "state", "at"} of its last installation, or None), "failed" (the versions
    whose installation failed there: {version: at}), "uptime_s"}; None without an id."""
    if not isinstance(data, dict) or not _word(data.get("id")):
        return None
    u: dict[str, Any] = data["updates"] if isinstance(data.get("updates"), dict) else {}
    caps = data.get("caps")
    ring = u.get("ring") if isinstance(caps, list) and RING_CAP in caps \
        and u.get("ring") in RINGS else ""
    nid = _word(data.get("id"))
    return {"id": nid, "name": _word(data.get("name")) or nid, "ring": ring,
            "version": _word(data.get("version"), 40), "install": _word(u.get("install"), 40),
            "latest": _word(u.get("latest"), 40), "last": _last(u.get("last")),
            "failed": _failed_list(u.get("failed")),
            "uptime_s": _time(data.get("uptime_s")) or 0.0}


def _when(value: Any, now: Optional[float]) -> Optional[float]:
    """A time of this node's clock as the record keeps it; one later than `now` (the clock
    ran ahead, and was set right since) is `now`."""
    t = _time(value)
    return min(t, now) if t is not None and now is not None else t


def ring_record(value: Any, now: Optional[float] = None) -> dict[str, Any]:
    """The ring's record as the update state file keeps it ("rings"), whatever it holds:
      early     node id -> {"name", "version", "install", "latest", "last", "failed",
                "uptime_s", "shared", "heard_at", "unasked_s"}: each early-ring node as
                it last answered (heard_at by this node's clock; unasked_s: how much of the
                time since then nobody asked it, listen(); shared: its id was used by more
                than one node);
      asked_at  when this node last asked the cluster's nodes (None: not noted);
      versions  version -> {"found_at" (this node's check found it), "healthy_at" (an
                early-ring node was first seen running it well), "failed": node id ->
                {"name", "state", "at" (by its clock), "seen"}, "said" (the gate last
                logged)}.
    With `now`, a time of this node's clock later than `now` reads as `now`. A copy:
    changing it changes nothing else."""
    v = value if isinstance(value, dict) else {}
    early: dict[str, dict[str, Any]] = {}
    raw_early = v["early"] if isinstance(v.get("early"), dict) else {}
    for nid, e in raw_early.items():
        if not isinstance(e, dict) or not _word(nid) or _time(e.get("heard_at")) is None:
            continue
        early[_word(nid)] = {"name": _word(e.get("name")) or _word(nid),
                             "version": _word(e.get("version"), 40),
                             "install": _word(e.get("install"), 40),
                             "latest": _word(e.get("latest"), 40), "last": _last(e.get("last")),
                             "failed": _failed_list(
                                 [{"version": k, "at": t} for k, t in e["failed"].items()]
                                 if isinstance(e.get("failed"), dict) else e.get("failed")),
                             "uptime_s": _time(e.get("uptime_s")) or 0.0,
                             "shared": e.get("shared") is True,
                             "heard_at": _when(e.get("heard_at"), now),
                             "unasked_s": _time(e.get("unasked_s")) or 0.0}
    versions: dict[str, dict[str, Any]] = {}
    raw_versions = v["versions"] if isinstance(v.get("versions"), dict) else {}
    for ver, x in raw_versions.items():
        if not isinstance(x, dict) or parse(ver) is None:
            continue
        failed = {}
        raw_failed = x["failed"] if isinstance(x.get("failed"), dict) else {}
        for nid, f in raw_failed.items():
            if isinstance(f, dict) and _word(nid) and f.get("state") in _HOLDS:
                failed[_word(nid)] = {"name": _word(f.get("name")) or _word(nid),
                                      "state": f["state"], "at": _time(f.get("at")),
                                      "seen": _when(f.get("seen"), now)}
        versions[ver] = {"found_at": _when(x.get("found_at"), now),
                         "healthy_at": _when(x.get("healthy_at"), now), "failed": failed,
                         "said": x["said"] if x.get("said") in GATES else ""}
    return {"early": early, "versions": versions, "asked_at": _when(v.get("asked_at"), now)}


def _of(rec: dict[str, Any], version: str) -> dict[str, Any]:
    """The record's entry of `version`, made when it has none."""
    return rec["versions"].setdefault(version, {"found_at": None, "healthy_at": None,
                                                "failed": {}, "said": ""})


def _order(version: str) -> tuple:
    v = parse(version)
    return v.key() if v is not None else ()


def _silent_s(e: dict[str, Any], now: float) -> float:
    """How long an early-ring node (an entry of the record) has not answered this node,
    without the time nobody asked it (listen())."""
    return now - (e["heard_at"] or 0.0) - (e.get("unasked_s") or 0.0)


def listen(record: Any, now: float, offered: bool = True) -> dict[str, Any]:
    """The record as the cluster's nodes are asked again at `now`. Only silence while they
    are asked, and while a release is `offered`, counts towards forgetting an early-ring
    node: the time since they were asked last ("asked_at"; without it, since any of them was
    heard from) is taken off when it was longer than RING_PAUSE_S or nothing is offered."""
    rec = ring_record(record, now)
    heard = [e["heard_at"] for e in rec["early"].values() if e["heard_at"]]
    before = rec["asked_at"] or max(heard, default=now)
    pause = max(0.0, now - before)
    if pause > RING_PAUSE_S or not offered:
        for e in rec["early"].values():
            e["unasked_s"] += min(pause, max(0.0, _silent_s(e, now)))
    rec["asked_at"] = now
    return rec


def _trim(rec: dict[str, Any], now: float) -> None:
    """Forget the early-ring nodes not heard from for RING_FORGET_S (what they failed
    stays under versions, and so does each release of the record such a node was
    installing or checking itself after when it went silent: a lasting "silent" failure,
    _forget_silent), keep the last RING_EARLY_KEPT and the newest RING_VERSIONS_KEPT
    releases."""
    for nid, e in list(rec["early"].items()):
        if _silent_s(e, now) > RING_FORGET_S:
            _forget_silent(rec, nid, e, now)
    early = sorted(((nid, e) for nid, e in rec["early"].items()
                    if _silent_s(e, now) <= RING_FORGET_S),
                   key=lambda kv: kv[1]["heard_at"] or 0.0)
    rec["early"] = dict(early[-RING_EARLY_KEPT:])
    keep = sorted(rec["versions"], key=_order)[-RING_VERSIONS_KEPT:]
    rec["versions"] = {v: rec["versions"][v] for v in keep}


def _forget_silent(rec: dict[str, Any], nid: str, e: dict[str, Any], now: float) -> bool:
    """Before an early-ring node silent for RING_FORGET_S is forgotten: each release of the
    record it was installing (or checking itself after) when it was last heard from is
    noted as a failure of that node, state "silent", at that time - the release may be
    what silenced it. Returns whether one was noted."""
    noted = False
    for version in list(rec["versions"]):
        if _installs(e, version):
            noted = _note_failure(rec, nid, str(e.get("name") or nid), version, "silent",
                                  e.get("heard_at"), now) or noted
    return noted


def _installs(e: dict[str, Any], version: str) -> bool:
    """Whether an early-ring node (an entry of the record) was, as it last answered,
    installing `version` or checking itself after it: an update under way there to
    `version`, or under way while it runs `version` (the check of itself)."""
    if e.get("install") not in _UNDER_WAY:
        return False
    runs = str(e.get("version") or "")
    return runs == version or (parse(runs) is not None and newer(version, runs)
                               and e.get("latest") == version)


def _state_of(e: dict[str, Any], version: str) -> str:
    """What an early-ring node (an entry of the record, as it last answered) shows of
    `version` (EARLY_STATES but shared and silent): failed / rolled-back (its last
    installation was of `version` and did not hold, or its list of failed versions has
    it: a newer version it runs is no proof then), healthy (it runs `version` or a newer
    one, its check of itself passed or it was updated another way, and it has been up
    RING_SETTLE_S: a node that keeps restarting never is), checking (it runs it, not that
    long yet, or its check of itself did not say), installing (an update under way),
    behind (an older version)."""
    last = e.get("last") or {}
    if last.get("to") == version and last.get("state") in _FAILED:
        return str(last["state"])
    if version in (e.get("failed") or {}):
        return "failed"
    runs = str(e.get("version") or "")
    if parse(runs) is None or newer(version, runs):
        return "installing" if _installs(e, version) else "behind"
    if e.get("install") in _UNDER_WAY:
        return "installing"
    if last.get("to") == runs:   # its own installation of what it runs
        if last.get("state") in _FAILED:
            return str(last["state"])
        if last.get("state") != "installed":
            return "checking"
    return "healthy" if (e.get("uptime_s") or 0.0) >= RING_SETTLE_S else "checking"


def _note_failure(rec: dict[str, Any], nid: str, name: str, version: str, state: str,
                  at: Optional[float], now: float) -> bool:
    failed = _of(rec, version)["failed"]
    if nid in failed and failed[nid].get("at") == at:
        return False
    failed[nid] = {"name": name or nid, "state": state, "at": at, "seen": now}
    return True


def _lift(rec: dict[str, Any], r: dict[str, Any]) -> bool:
    """A node's later installation that held lifts its own failure of that version (in
    whatever ring it is now): its last installation is of that version, installed, at
    another time than the failure, and its list of failed versions no longer has it."""
    last = r.get("last") or {}
    to = str(last.get("to") or "")
    if last.get("state") != "installed" or to in (r.get("failed") or {}):
        return False
    failed = (rec["versions"].get(to) or {}).get("failed") or {}
    if r["id"] in failed and failed[r["id"]].get("at") != last.get("at"):
        del failed[r["id"]]
        return True
    return False


def observe(record: Any, reports: list[dict[str, Any]], now: float, own_id: str = "",
            shared: Any = ()) -> tuple[dict[str, Any], bool]:
    """The ring's record (ring_record) after the cluster nodes' answers `reports`
    (ring_report()s) at `now`: an early-ring node is noted (heard_at `now`; "shared" when
    its id came in more than one answer or is in `shared`, the ids the cluster saw used
    by several nodes), one in another ring dropped; the version an early-ring node runs
    well is noted as healthy from `now` (the first time); its last installation, when it
    failed or was rolled back, and each version its list of failed versions has, as a
    failure of that version. Any node's later installation of a version that held lifts
    its own failure of it, whatever its ring now. Returns (the record, whether more than
    when they were heard from changed)."""
    rec = ring_record(record, now)
    changed = False
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in reports:
        if isinstance(r, dict) and r.get("id") and r["id"] != own_id:
            groups.setdefault(r["id"], []).append(r)
    twice = {str(s) for s in shared or ()}
    for nid, rs in groups.items():
        if len(rs) == 1 and nid not in twice:   # (copies of one id lift nothing)
            changed = _lift(rec, rs[0]) or changed
        early = [r for r in rs if r.get("ring") == "early"]
        if not early:
            changed = rec["early"].pop(nid, None) is not None or changed
            continue
        r = early[0]
        entry = {k: r.get(k) for k in ("name", "version", "install", "latest", "last",
                                       "failed")}
        entry["shared"] = len(rs) > 1 or nid in twice
        before = rec["early"].get(nid)
        if before is None or any(before.get(k) != v for k, v in entry.items()):
            changed = True
        rec["early"][nid] = {**entry, "uptime_s": r.get("uptime_s") or 0.0, "heard_at": now,
                             "unasked_s": 0.0}
        name = str(r.get("name") or nid)
        last = r.get("last") or {}
        if parse(str(last.get("to") or "")) is not None and last.get("state") in _FAILED:
            changed = _note_failure(rec, nid, name, str(last["to"]), str(last["state"]),
                                    last.get("at"), now) or changed
        for version, at in (r.get("failed") or {}).items():   # (the last one: the same)
            changed = _note_failure(rec, nid, name, version, "failed", at, now) or changed
        runs = str(r.get("version") or "")
        if not entry["shared"] and parse(runs) is not None \
                and _state_of(rec["early"][nid], runs) == "healthy":
            x = _of(rec, runs)
            if x["healthy_at"] is None:
                x["healthy_at"] = now
                changed = True
    _trim(rec, now)
    return rec, changed


def note_found(record: Any, version: str, now: float,
               trim: bool = True) -> tuple[dict[str, Any], bool]:
    """The record with when this node's check first found `version` (the main ring's wait
    counts from it when there is no early-ring node); whether that was new. `trim`: forget
    the nodes that are silent for too long (not before they were asked again: listen())."""
    rec = ring_record(record, now)
    new = parse(version) is not None and _of(rec, version)["found_at"] is None
    if new:
        _of(rec, version)["found_at"] = now
    if trim:
        _trim(rec, now)
    return rec, new


def in_use(record: Any, wait_days: Any, now: float) -> bool:
    """Whether the ring changes anything for a main-ring node: a wait, an early-ring node
    not forgotten, or a failure noted."""
    rec = ring_record(record, now)
    return bool(isinstance(wait_days, int) and not isinstance(wait_days, bool)
                and wait_days > 0) \
        or any(_silent_s(e, now) <= RING_FORGET_S for e in rec["early"].values()) \
        or any(x["failed"] for x in rec["versions"].values())


def _since(rec: dict[str, Any], version: str) -> Optional[float]:
    """When an early-ring node was first seen running `version` or a newer one well."""
    times = [x["healthy_at"] for v, x in rec["versions"].items()
             if x["healthy_at"] is not None and not newer(version, v)]
    return min(times) if times else None


_STATE_WORDS = {"healthy": "runs it", "checking": "runs it, not up long enough or its check "
                "of itself not done", "installing": "installs it",
                "behind": "runs an older version", "failed": "its installation failed",
                "rolled-back": "was rolled back", "silent": "not heard from",
                "shared": "its node ID is used by more than one node"}


def ring_gate(*, ring: str, wait_days: Any, version: str, record: Any, now: float,
              cluster: bool = True, localtime=time.localtime) -> Gate:
    """The ring gate of the release `version` for a node in the ring `ring` that waits
    `wait_days` (UpdateSettings.ring / ring_wait_days), by the record (ring_record) at
    `now`; `cluster`: whether the LAN cluster is on (off: no early-ring node is heard from
    or waited for; what failed stays remembered). The early ring, or no release: open.
    Held: an early-ring node failed `version` or was rolled back from it (remembered), or
    was installing it or checking itself after it when it was last heard from, silent
    since for more than RING_HEARD_S. Waiting: an early-ring node heard from within
    RING_HEARD_S does not run it well yet or answers under a node ID more than one node
    uses; every early-ring node not forgotten is silent and none was ever seen running it
    well (silence opens nothing); or `wait_days` have not passed since the first early-ring
    node was seen running it (or a newer one) well. With no early-ring node to go by (none,
    all forgotten after RING_FORGET_S, or the cluster off), the days count from when this
    node found it."""
    days = wait_days if isinstance(wait_days, int) and not isinstance(wait_days, bool) \
        and wait_days > 0 else 0
    if ring == "early":
        return Gate("open", "this node is in the early ring: it takes a release as it comes",
                    version)
    if not version or parse(version) is None:
        return Gate("open")
    rec = ring_record(record, now)
    x = rec["versions"].get(version) or {"found_at": None, "failed": {}}
    early: list[dict[str, Any]] = []
    fresh: list[tuple[dict[str, Any], str]] = []
    silent: list[dict[str, Any]] = []
    known = [(nid, e) for nid, e in rec["early"].items()
             if _silent_s(e, now) <= RING_FORGET_S]
    for nid, e in sorted(known, key=lambda kv: (kv[1]["name"].lower(), kv[0])):
        heard = cluster and _silent_s(e, now) <= RING_HEARD_S
        state = "shared" if e["shared"] else _state_of(e, version)
        early.append({"id": nid, "node": e["name"], "version": e["version"],
                      "state": state if heard else "silent", "heard_at": e["heard_at"]})
        if heard:
            fresh.append((e, state))
        else:
            silent.append(e)
    out = tuple(early)
    failed = sorted(x["failed"].values(), key=lambda f: f.get("seen") or 0.0)
    if failed:
        f = failed[0]
        how = {"rolled-back": "was rolled back from",
               "silent": "went silent while installing"}.get(f["state"], "failed to install")
        return Gate("held", f"early-ring node {f['name']} {how} ser2netweb {version}: the main "
                            "ring does not install it by itself", version,
                    held_by=f["name"], early=out, hold=f["state"],
                    held_at=f.get("at") if f["state"] == "silent" else None)
    # (one silent for longer than RING_FORGET_S that the record has not forgotten yet holds
    # it the same way: _trim notes it as a lasting failure when it forgets it)
    gone = [e for e in rec["early"].values() if _silent_s(e, now) > RING_FORGET_S]
    for e in silent + gone:
        if cluster and _installs(e, version):
            return Gate("held", f"early-ring node {e['name']} was installing ser2netweb "
                                f"{version} (or checking itself after it) when it was last "
                                f"heard from ({local_text(e['heard_at'] or 0.0, localtime)}): "
                                "the main ring does not install it by itself", version,
                        held_by=e["name"], early=out, hold="silent", held_at=e["heard_at"])
    shared = [e for e, state in fresh if state == "shared"]
    if shared:
        ids = ", ".join(sorted(nid for nid, e in known if any(e is s for s in shared)))
        return Gate("waiting", f"the main ring waits: the node ID {ids} of the early ring is "
                               "used by more than one node (copies of one installation), so "
                               "what it says can't be told apart; give each copy a new "
                               "identity", version,
                    waiting_for=tuple(e["name"] for e in shared), early=out)
    behind = [(e, state) for e, state in fresh if state != "healthy"]
    if behind:
        said = ", ".join(f"{e['name']} ({_STATE_WORDS.get(state, state)})"
                         for e, state in behind)
        return Gate("waiting", f"the main ring waits for the early ring to run ser2netweb "
                               f"{version}: {said}", version,
                    waiting_for=tuple(e["name"] for e, _state in behind), early=out)
    since = _since(rec, version)
    if since is None and cluster and silent and not fresh:
        said = ", ".join(e["name"] for e in silent)
        return Gate("waiting", f"the main ring waits for an early-ring node to be heard from "
                               f"running ser2netweb {version} (not heard from: {said})",
                    version, waiting_for=tuple(e["name"] for e in silent), early=out)
    after = "the early ring ran it" if since is not None or fresh else "this node found it"
    if since is None:
        since = now if fresh else (x.get("found_at") or now)
    ready = min(since, now) + days * _DAY_S
    if now < ready:
        return Gate("waiting", f"the main ring installs ser2netweb {version} from "
                               f"{local_text(ready, localtime)} ({days} days after {after})",
                    version, ready_at=ready, early=out)
    why = " and ".join(([("the early ring runs it")] if fresh else [])
                       + ([f"{days} days have passed since {after}"] if days else []))
    return Gate("open", f"ser2netweb {version}: {why or 'no early-ring node to wait for'}",
                version, ready_at=ready, early=out)


# ---- the decision ----
REASON_TEXTS = {"minor": "a minor release", "major": "a major release",
                "relay": "verified only by the cluster node that relays it",
                "unverified": "not verified", "unchecked": "not compared with GitHub"}


def _same_place(a: str, b: str) -> bool:
    if a.rstrip("/\\") == b.rstrip("/\\"):
        return True
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def root_trusts(source: Any, verification: Any, trusted: Optional[list]) -> bool:
    """Whether root's updater of the Linux binary (whose sources are `trusted`,
    linux.trusted_sources()) installs a release this node took from `source` ({"kind",
    "where"}): the source is one root lists, or root lists GitHub and this node found the
    release the same as GitHub's (root then takes the manifest from GitHub and checks the
    staged file against it)."""
    src = source if isinstance(source, dict) else {}
    v = verification if isinstance(verification, dict) else {}
    kind, where = str(src.get("kind") or ""), str(src.get("where") or "")
    listed = [t for t in trusted or [] if isinstance(t, dict)]
    for t in listed:
        if t.get("kind") != kind or kind not in ("github", "folder", "url"):
            continue
        if kind == "github" or _same_place(str(t.get("path") or t.get("url") or ""), where):
            return True
    return kind != "github" and v.get("github") == "match" and \
        any(t.get("kind") == "github" for t in listed)


def _when_of(entry: Optional[dict]) -> float:
    at = (entry or {}).get("at")
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0


def decide(*, mode: str, offered: Optional[dict], staged: Optional[dict],
           installer_kind: str, restarts: bool, available: bool, why_not: str,
           trusted: Optional[list], failed: Optional[dict], approved: Optional[dict],
           busy: list, window: Any, seen: float, started_at: float, now: float,
           node_id: str, current: str, gate: Optional[Gate] = None,
           went_back: Optional[dict] = None, localtime=time.localtime, mktime=time.mktime) -> Decision:
    """What the auto mode does now (UPDATE_SPEC_P3.md 2.2): the first of off, nothing,
    manual, approval-needed, waiting-download, waiting-ring, waiting-window, waiting-busy
    that applies, else install.

    `offered`: the check's result (service.recheck'd); `staged`: the staged release's
    staged.json; `installer_kind` / `restarts` / `available` / `why_not`: this
    installation's installer; `trusted`: the sources root's updater accepts (the Linux
    binary under systemd; None for any other installation); `failed`: {"version", "at",
    "reason"} when installing the offered version failed before; `went_back`: its
    installation ({"at"}) when it ran here and an older version was put back by hand (only
    an approval given since then installs it by itself again); `approved`: the admin's
    approval {"version", "by", "at", "reasons"}, good for those reasons only; `busy`: guards.busy(); `window`:
    config.UpdateWindow; `seen`: the start of the latest window this node's loop ran in;
    `started_at`: when this process started; `node_id`: config.instance_id (the spread);
    `current`: the version that runs; `gate`: the ring gate of the offered release
    (ring_gate; None: open, as before 3.5.0), which an approval does not open. An approved
    release is downloaded when it is installed (the install stages it, as an admin's
    Install does); any other one must be staged and verified by this node first."""
    if mode != "auto":
        return Decision("off")
    r: dict = offered if isinstance(offered, dict) else {}
    latest: dict = r["latest"] if isinstance(r.get("latest"), dict) else {}
    version = str(latest.get("version") or "")
    state = r.get("state")
    if state not in ("available", "unverified") or not version \
            or classify(current, version) is None:
        return Decision("nothing")
    source: dict = r["source"] if isinstance(r.get("source"), dict) else {}
    verification: dict = r["verification"] if isinstance(r.get("verification"), dict) else {}
    st = staged if isinstance(staged, dict) and staged.get("version") == version else None

    # ---- what only an admin installs ----
    if failed:
        reason = str(failed.get("reason") or "no reason was given")
        return Decision("manual", f"installing ser2netweb {version} failed before ({reason}): "
                                  "it is not installed by itself again; an admin can install "
                                  "it (Install)")
    if went_back and not _when_of(approved) > _when_of(went_back):
        return Decision("manual", f"ser2netweb {version} was installed here before, and "
                                  f"{current} was put back since: it is not installed by "
                                  "itself again; an admin can install it (Install)")
    if not available:
        return Decision("manual", "this installation does not install an update by itself"
                                  + (f" ({why_not})" if why_not else "")
                                  + ": it is updated as Settings → Updates shows")
    if not restarts:
        if st is not None:
            return Decision("manual", f"ready to install: install ser2netweb {version} "
                                      "(Install) and restart ser2netweb")
        return Decision("manual", f"ser2netweb {version} is downloaded first; then install it "
                                  "(Install) and restart ser2netweb: this installation does "
                                  "not restart by itself")
    for p in r.get("problems") or []:
        if isinstance(p, dict) and p.get("code") == "min-from":
            args = [str(a) for a in p.get("args") or []] + ["", ""]
            return Decision("manual", f"ser2netweb {version} updates by itself only from "
                                      f"{args[1] or 'a newer version'} or newer: update this "
                                      "installation by hand")
    if installer_kind == "linux-systemd" and trusted is not None:
        src = st["source"] if st is not None and isinstance(st.get("source"), dict) else source
        ver = st.get("verification") if st is not None else verification
        if not root_trusts(src, ver, trusted):
            where = f"{src.get('kind') or '?'} {src.get('where') or ''}".strip()
            return Decision("manual", f"root's updater does not trust the source {where} "
                                      f"(its trust file): an admin installs ser2netweb "
                                      f"{version} by hand, or adds the source there")

    # ---- what waits for an admin's approval ----
    reasons = approval_reasons(current, version, str(source.get("kind") or ""),
                               str(state), verification)
    ok = approval_covers(approved, version, reasons)
    if reasons and not ok:
        said = ", ".join(REASON_TEXTS.get(x, x) for x in reasons)
        return Decision("approval-needed", f"ser2netweb {version} needs an admin's approval "
                                           f"({said})", reasons=tuple(reasons))

    # ---- downloaded and verified by this node ----
    if not ok:
        if st is None:
            return Decision("waiting-download", f"ser2netweb {version} is not downloaded and "
                                                "verified yet")
        mine, why = self_verified(str((st.get("source") or {}).get("kind") or ""),
                                  str(st.get("state") or ""), st.get("verification"),
                                  str(st.get("approved_by") or ""), staged=True)
        if not mine:
            return Decision("waiting-download", f"the downloaded ser2netweb {version} is not "
                                                f"verified by this node ({why}): it is "
                                                "downloaded again")

    # ---- the main ring: the early ring runs it, the wait has passed (ring_gate) ----
    if gate is not None and gate.state != "open":
        return Decision("waiting-ring", gate.why,
                        at=gate.ready_at if gate.state == "waiting" else None)

    # ---- the window (this node's part of it) ----
    at = node_from(window, now, node_id, seen, started_at, localtime=localtime, mktime=mktime)
    if at > now:
        return Decision("waiting-window", f"ser2netweb {version} is installed in the "
                                          f"maintenance window, from {local_text(at, localtime)}",
                        at=at)

    # ---- nothing that an installation would interrupt ----
    if busy:
        return Decision("waiting-busy", f"installing ser2netweb {version} now would interrupt "
                                        "what runs: " + " ".join(str(b) for b in busy),
                        at=now + AUTO_RETRY_S)
    return Decision("install")
