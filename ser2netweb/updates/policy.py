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


# ---- the window (auto lane) ----
def window_at(w: Any, now: float, *, localtime=time.localtime,
              mktime=time.mktime) -> Optional[Window]:
    """The window of the settings `w` (config.UpdateWindow) that `now` is in
    (start <= now < end), else None. A window that crosses midnight belongs to the day it
    began; local time, so a window on a day the clock changes may be an hour shorter or
    longer."""
    raise NotImplementedError


def last_window(w: Any, now: float, *, localtime=time.localtime,
                mktime=time.mktime) -> Optional[Window]:
    """The latest window of `w` that has ended by `now` (within the last eight days), else
    None."""
    raise NotImplementedError


def next_window(w: Any, now: float, *, localtime=time.localtime,
                mktime=time.mktime) -> Window:
    """The first window of `w` that begins after `now`."""
    raise NotImplementedError


def spread_s(node_id: str, w: Any) -> int:
    """How many seconds into each window this node starts its automatic installs, so that
    nodes with the same window don't all restart at once: from the node's id
    (deterministic), below min(SPREAD_MAX_S, half the window); 0 for "any time"."""
    raise NotImplementedError


def catching_up(w: Any, now: float, seen: float, started_at: float, *,
                localtime=time.localtime, mktime=time.mktime) -> bool:
    """With w.missed "at-start": True when this node did not run during its last window
    (`seen`, the start of the latest window its loop ran in, is older than that window's
    start), it started CATCH_UP_DELAY_S ago or more, and the next window has not begun."""
    raise NotImplementedError


def decide(*, mode: str, offered: Optional[dict], staged: Optional[dict],
           installer_kind: str, restarts: bool, available: bool, why_not: str,
           trusted: Optional[list], failed: Optional[dict], approved: Optional[dict],
           busy: list, window: Any, seen: float, started_at: float, now: float,
           node_id: str, current: str) -> Decision:
    """What the auto mode does now (UPDATE_SPEC_P3.md 2.2): the first of off, nothing,
    manual, approval-needed, waiting-download, waiting-window, waiting-busy that applies,
    else install."""
    raise NotImplementedError
