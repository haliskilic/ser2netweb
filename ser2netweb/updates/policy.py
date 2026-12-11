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
one) and its check of itself passed, none of them failed it or was rolled back from it
(remembered per version), none went silent while it installed it, and updates.ring_wait_days
have passed since the first early-ring node was seen running it (without any early-ring
node: since this node found it). With no early-ring node and no wait the gate is open at
once, as before. An admin's approval does not open it; an admin's Install and a fleet
rollout don't ask it. What the nodes said is kept in the record of observe() (the update
state file's "rings").

Standard library only: pure functions of what the update checker knows (service.py calls
decide() on every pass of its loop in the auto mode).
"""
from __future__ import annotations

import datetime
import hashlib
import os
import time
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
    is older than that window's start) and the next window has not begun: from when it
    catches up (CATCH_UP_DELAY_S after `started_at`, its start); else None."""
    if getattr(w, "missed", "wait") != "at-start" or any_time(w):
        return None
    last = last_window(w, now, localtime=localtime, mktime=mktime)
    if last is None or _number(seen) >= last.start:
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
RING_SETTLE_S = 1800.0           # one updated another way (no check of itself to tell)
                                 # counts as running a release well once up this long
GATES = ("open", "waiting", "held")
EARLY_STATES = ("healthy", "checking", "installing", "behind", "failed", "rolled-back",
                "silent")
RING_EARLY_KEPT = 64             # early-ring nodes the record keeps (the last heard from)
RING_VERSIONS_KEPT = 10          # releases it keeps (the newest)
_FAILED = ("failed", "rolled-back")
_UNDER_WAY = ("installing", "waiting-restart")   # a node's install states of an update
_DAY_S = 86400.0


@dataclass(frozen=True)
class Gate:
    """The ring gate of the release `version` for this node: "open" (it may be installed
    by itself), "waiting" (for the early-ring nodes `waiting_for`, or until `ready_at`) or
    "held" (`held_by` failed it or was rolled back from it, or went silent while it
    installed it: `hold` "failed", "rolled-back" or "silent"); `why` in words (English,
    one line); `early`: each early-ring node ({"id", "node", "version", "state"
    (EARLY_STATES), "heard_at"}); `ready_at`: when the wait ends or ended (None while the
    early ring does not run it, or it is held)."""
    state: str
    why: str = ""
    version: str = ""
    ready_at: Optional[float] = None
    waiting_for: tuple[str, ...] = ()
    held_by: str = ""
    early: tuple[dict[str, Any], ...] = ()
    hold: str = ""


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


def ring_report(data: Any) -> Optional[dict[str, Any]]:
    """A cluster node's /api/cluster/local answer as the ring reads it: {"id", "name",
    "ring" ("early", "main"; "" for a node before 3.5.0, which is in no ring), "version",
    "install" (its install state), "latest" (the release its check found), "last"
    ({"to", "state", "at"} of its last installation, or None), "uptime_s"}; None without
    an id."""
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
            "uptime_s": _time(data.get("uptime_s")) or 0.0}


def ring_record(value: Any) -> dict[str, Any]:
    """The ring's record as the update state file keeps it ("rings"), whatever it holds:
      early     node id -> {"name", "version", "install", "latest", "last", "uptime_s",
                "heard_at"}: each early-ring node as it last answered (heard_at by this
                node's clock);
      versions  version -> {"found_at" (this node's check found it), "healthy_at" (an
                early-ring node was first seen running it well), "failed": node id ->
                {"name", "state", "at" (by its clock), "seen"}, "said" (the gate last
                logged)}.
    A copy: changing it changes nothing else."""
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
                             "uptime_s": _time(e.get("uptime_s")) or 0.0,
                             "heard_at": _time(e.get("heard_at"))}
    versions: dict[str, dict[str, Any]] = {}
    raw_versions = v["versions"] if isinstance(v.get("versions"), dict) else {}
    for ver, x in raw_versions.items():
        if not isinstance(x, dict) or parse(ver) is None:
            continue
        failed = {}
        raw_failed = x["failed"] if isinstance(x.get("failed"), dict) else {}
        for nid, f in raw_failed.items():
            if isinstance(f, dict) and _word(nid) and f.get("state") in _FAILED:
                failed[_word(nid)] = {"name": _word(f.get("name")) or _word(nid),
                                      "state": f["state"], "at": _time(f.get("at")),
                                      "seen": _time(f.get("seen"))}
        versions[ver] = {"found_at": _time(x.get("found_at")),
                         "healthy_at": _time(x.get("healthy_at")), "failed": failed,
                         "said": x["said"] if x.get("said") in GATES else ""}
    return {"early": early, "versions": versions}


def _of(rec: dict[str, Any], version: str) -> dict[str, Any]:
    """The record's entry of `version`, made when it has none."""
    return rec["versions"].setdefault(version, {"found_at": None, "healthy_at": None,
                                                "failed": {}, "said": ""})


def _trim(rec: dict[str, Any]) -> None:
    early = sorted(rec["early"].items(), key=lambda kv: kv[1]["heard_at"] or 0.0)
    rec["early"] = dict(early[-RING_EARLY_KEPT:])
    keep = sorted(rec["versions"], key=_order)[-RING_VERSIONS_KEPT:]
    rec["versions"] = {v: rec["versions"][v] for v in keep}


def _order(version: str) -> tuple:
    v = parse(version)
    return v.key() if v is not None else ()


def _state_of(e: dict[str, Any], version: str) -> str:
    """What an early-ring node (an entry of the record, as it last answered) shows of
    `version` (EARLY_STATES but silent): failed / rolled-back (its last installation was of
    `version` and did not hold), healthy (it runs `version` or a newer one and its check of
    itself passed; updated another way, without that check: up for RING_SETTLE_S), checking
    (it runs it, not that long yet), installing (an update under way), behind (an older
    version)."""
    last = e.get("last") or {}
    if last.get("to") == version and last.get("state") in _FAILED:
        return str(last["state"])
    runs = str(e.get("version") or "")
    if parse(runs) is None or newer(version, runs):
        return "installing" if e.get("install") in _UNDER_WAY and \
            e.get("latest") == version else "behind"
    if e.get("install") in _UNDER_WAY:
        return "installing"
    if last.get("to") == runs:   # its own installation of what it runs
        return "healthy" if last.get("state") == "installed" else (
            str(last["state"]) if last.get("state") in _FAILED else "checking")
    return "healthy" if (e.get("uptime_s") or 0.0) >= RING_SETTLE_S else "checking"


def observe(record: Any, reports: list[dict[str, Any]], now: float,
            own_id: str = "") -> tuple[dict[str, Any], bool]:
    """The ring's record (ring_record) after the cluster nodes' answers `reports`
    (ring_report()s) at `now`: an early-ring node is noted (heard_at `now`), one in another
    ring dropped; the version an early-ring node runs well is noted as healthy from `now`
    (the first time), and its last installation, when it failed or was rolled back, as a
    failure of that version (lifted only by a later installation of it there that held).
    Returns (the record, whether more than when they were heard from changed)."""
    rec = ring_record(record)
    changed = False
    for r in reports:
        if not isinstance(r, dict) or not r.get("id") or r["id"] == own_id:
            continue
        nid = r["id"]
        if r.get("ring") != "early":
            changed = rec["early"].pop(nid, None) is not None or changed
            continue
        entry = {k: r.get(k) for k in ("name", "version", "install", "latest", "last")}
        before = rec["early"].get(nid)
        if before is None or any(before.get(k) != v for k, v in entry.items()):
            changed = True
        rec["early"][nid] = {**entry, "uptime_s": r.get("uptime_s") or 0.0, "heard_at": now}
        last = r.get("last") or {}
        to = str(last.get("to") or "")
        if parse(to) is not None and last.get("state") in _FAILED:
            failed = _of(rec, to)["failed"]
            if nid not in failed or failed[nid].get("at") != last.get("at"):
                failed[nid] = {"name": r.get("name") or nid, "state": last["state"],
                               "at": last.get("at"), "seen": now}
                changed = True
        elif parse(to) is not None and last.get("state") == "installed":
            failed = (rec["versions"].get(to) or {}).get("failed") or {}
            if nid in failed and failed[nid].get("at") != last.get("at"):
                del failed[nid]   # (installed there since, and it held)
                changed = True
        runs = str(r.get("version") or "")
        if parse(runs) is not None and _state_of(rec["early"][nid], runs) == "healthy":
            x = _of(rec, runs)
            if x["healthy_at"] is None:
                x["healthy_at"] = now
                changed = True
    _trim(rec)
    return rec, changed


def note_found(record: Any, version: str, now: float) -> tuple[dict[str, Any], bool]:
    """The record with when this node's check first found `version` (the main ring's wait
    counts from it when there is no early-ring node); whether that was new."""
    rec = ring_record(record)
    if parse(version) is None:
        return rec, False
    x = _of(rec, version)
    if x["found_at"] is not None:
        return rec, False
    x["found_at"] = now
    _trim(rec)
    return rec, True


def _since(rec: dict[str, Any], version: str) -> Optional[float]:
    """When an early-ring node was first seen running `version` or a newer one well."""
    times = [x["healthy_at"] for v, x in rec["versions"].items()
             if x["healthy_at"] is not None and not newer(version, v)]
    return min(times) if times else None


_STATE_WORDS = {"healthy": "runs it", "checking": "runs it, its check of itself not done",
                "installing": "installs it", "behind": "runs an older version",
                "failed": "its installation failed", "rolled-back": "was rolled back",
                "silent": "not heard from"}


def ring_gate(*, ring: str, wait_days: Any, version: str, record: Any, now: float,
              cluster: bool = True, localtime=time.localtime) -> Gate:
    """The ring gate of the release `version` for a node in the ring `ring` that waits
    `wait_days` (UpdateSettings.ring / ring_wait_days), by the record (ring_record) at
    `now`; `cluster`: whether the LAN cluster is on (off: no early-ring node is heard from
    or waited for; what failed stays remembered). The early ring, or no release: open.
    Held: an early-ring node failed `version` or was rolled back from it, or was last heard
    from while it installed it and is silent since (more than RING_HEARD_S). Waiting: an
    early-ring node heard from within RING_HEARD_S does not run it well yet, or `wait_days`
    have not passed since the first early-ring node was seen running it (or a newer one)
    well, or, with no early-ring node to go by, since this node found it."""
    days = wait_days if isinstance(wait_days, int) and not isinstance(wait_days, bool) \
        and wait_days > 0 else 0
    if ring == "early":
        return Gate("open", "this node is in the early ring: it takes a release as it comes",
                    version)
    if not version or parse(version) is None:
        return Gate("open")
    rec = ring_record(record)
    x = rec["versions"].get(version) or {"found_at": None, "failed": {}}
    early: list[dict[str, Any]] = []
    fresh: list[tuple[dict[str, Any], str]] = []
    silent: list[tuple[dict[str, Any], str]] = []
    for nid, e in sorted(rec["early"].items(), key=lambda kv: (kv[1]["name"].lower(), kv[0])):
        heard = cluster and now - float(e["heard_at"] or 0.0) <= RING_HEARD_S
        state = _state_of(e, version)
        early.append({"id": nid, "node": e["name"], "version": e["version"],
                      "state": state if heard else "silent", "heard_at": e["heard_at"]})
        (fresh if heard else silent).append((e, state))
    out = tuple(early)
    failed = sorted(x["failed"].values(), key=lambda f: f.get("seen") or 0.0)
    if failed:
        f = failed[0]
        how = "was rolled back from" if f["state"] == "rolled-back" else "failed to install"
        return Gate("held", f"early-ring node {f['name']} {how} ser2netweb {version}: the main "
                            "ring does not install it by itself", version,
                    held_by=f["name"], early=out, hold=f["state"])
    for e, state in silent:
        if cluster and state in ("installing", "checking"):
            return Gate("held", f"early-ring node {e['name']} was installing ser2netweb "
                                f"{version} when it was last heard from "
                                f"({local_text(e['heard_at'] or 0.0, localtime)}): the main "
                                "ring does not install it by itself", version,
                        held_by=e["name"], early=out, hold="silent")
    behind = [(e, state) for e, state in fresh if state != "healthy"]
    if behind:
        said = ", ".join(f"{e['name']} ({_STATE_WORDS.get(state, state)})"
                         for e, state in behind)
        return Gate("waiting", f"the main ring waits for the early ring to run ser2netweb "
                               f"{version}: {said}", version,
                    waiting_for=tuple(e["name"] for e, _state in behind), early=out)
    since = _since(rec, version)
    after = "the early ring ran it" if since is not None or fresh else "this node found it"
    if since is None:
        since = now if fresh else (x.get("found_at") or now)
    ready = min(since, now) + days * _DAY_S   # (a time to come: the clock was set back)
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


def decide(*, mode: str, offered: Optional[dict], staged: Optional[dict],
           installer_kind: str, restarts: bool, available: bool, why_not: str,
           trusted: Optional[list], failed: Optional[dict], approved: Optional[dict],
           busy: list, window: Any, seen: float, started_at: float, now: float,
           node_id: str, current: str, gate: Optional[Gate] = None,
           localtime=time.localtime, mktime=time.mktime) -> Decision:
    """What the auto mode does now (UPDATE_SPEC_P3.md 2.2): the first of off, nothing,
    manual, approval-needed, waiting-download, waiting-ring, waiting-window, waiting-busy
    that applies, else install.

    `offered`: the check's result (service.recheck'd); `staged`: the staged release's
    staged.json; `installer_kind` / `restarts` / `available` / `why_not`: this
    installation's installer; `trusted`: the sources root's updater accepts (the Linux
    binary under systemd; None for any other installation); `failed`: {"version", "at",
    "reason"} when installing the offered version failed before; `approved`: the admin's
    approval {"version", "by", "at", "reasons"}; `busy`: guards.busy(); `window`:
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
    ok = isinstance(approved, dict) and approved.get("version") == version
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
