"""When the auto mode installs a release by itself, and what an admin has to approve.

Only a PATCH release is installed without an admin, and only when this node verified it
itself (self_verified), it is staged and verified again at the hand-over, the installation
restarts by itself (install.RESTARTING), its installation never failed before, it is
inside the maintenance window (or catching up after a missed one) and nothing runs that it
would interrupt (guards.busy()). A minor or major release, a release that rests on a
cluster node's word (its relay vouch), an unverified one and a folder's or web server's
release that was not compared with GitHub wait for an admin's approval
(approval_reasons); the window then installs it.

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

from .version import MAJOR, MINOR, PATCH, classify

AUTO_RETRY_S = 300.0         # something ran that an install would interrupt: try again then
AUTO_END_MARGIN_S = 300.0    # no automatic install starts this close to a window's end
CATCH_UP_DELAY_S = 600.0     # a node that missed its window catches up this long after start
SPREAD_MAX_S = 1800          # nodes with the same window start up to this far into it

AUTO_STATES = ("off", "nothing", "manual", "approval-needed", "waiting-download",
               "waiting-window", "waiting-busy", "install", "installing")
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
           node_id: str, current: str, localtime=time.localtime,
           mktime=time.mktime) -> Decision:
    """What the auto mode does now (UPDATE_SPEC_P3.md 2.2): the first of off, nothing,
    manual, approval-needed, waiting-download, waiting-window, waiting-busy that applies,
    else install.

    `offered`: the check's result (service.recheck'd); `staged`: the staged release's
    staged.json; `installer_kind` / `restarts` / `available` / `why_not`: this
    installation's installer; `trusted`: the sources root's updater accepts (the Linux
    binary under systemd; None for any other installation); `failed`: {"version", "at",
    "reason"} when installing the offered version failed before; `approved`: the admin's
    approval {"version", "by", "at", "reasons"}; `busy`: guards.busy(); `window`:
    config.UpdateWindow; `seen`: the start of the latest window this node's loop ran in;
    `started_at`: when this process started; `node_id`: config.instance_id (the spread);
    `current`: the version that runs. An approved release is downloaded when it is
    installed (the install stages it, as an admin's Install does); any other one must be
    staged and verified by this node first."""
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
