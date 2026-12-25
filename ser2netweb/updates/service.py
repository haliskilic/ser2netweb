"""The update checker a running ser2netweb has (AppState.updates).

While updates.mode is not "off" it checks the sources (check.py) once every check_every_h
hours, with jitter: the first time 15 to 45 minutes after the start (also after a restart
that missed a check), then check_every_h hours (plus up to a tenth of that, at most an hour)
after the last check, whatever it found; an admin's "Check now" (Settings -> Updates,
POST /api/v1/updates) checks at once, at most once a minute. GitHub's rate limit is
respected (the API is not asked before the time its answer named). With the mode "off"
nothing at all happens: no request, no state file.

What a check found is kept in update-state.json in the data folder with what the next one
needs (GitHub's ETag and the release's manifest and SHA256SUMS, the attestations found,
the next time, the versions a notification went out for), so a restart neither checks
again early nor notifies twice. A newer release found is logged once per version and sent
as the update_available notification (opt-in, like every event); the first start of a newer
version than the one that ran before sends update_installed. Admins see it on the dashboard
and in Settings -> Updates, the REST API at GET /api/v1/updates, other cluster nodes in
/api/cluster/local (summary()).

Installing (where the installation can update itself: install/): an admin's "Install
<version>" (install()) checks what it would interrupt (guards.py), downloads and verifies
this installation's file (stage.py; the modes download and auto have done that already,
as soon as the release was found), keeps config.json in backups/, writes pending.json and
request.json and hands over to the installer. Its states, for the pages and the API:

  idle             nothing to tell
  downloading      the file is being fetched and verified
  staged           a verified release waits to be installed
  installing       handed over to the installer; after the restart: the new version
                   checks itself
  waiting-restart  the program is replaced: ser2netweb has to be restarted (pip, a binary
                   run by hand)
  installed        the new version runs as the one before did
  failed           it could not be downloaded or installed (nothing was changed), or the
                   new version does not run as the one before did
  rolled-back      the installer put the version before back (pip: the new version
                   installed it again; it runs from the next restart)

An instance that finds pending.json at its start deals with it, whatever the mode
(selfcheck.py): the new version checks itself and writes result.json; the old one waits for
the installer's outcome. A pip update's new version that does not run as the one before
did, or whose earlier starts never finished that check (pip.STARTS_MAX; counted and acted
on first thing at a start, before the engine: before_start), installs the version before
again from the copy kept at the hand-over (_pip_back, pip.roll_back). A
version whose installation failed is kept in the state file
("failed") and never downloaded by itself again; an admin may still install it. The last
installation's outcome is kept too ("last").

The cluster relay (relay.py): in the modes download and auto, with the LAN cluster on, a
check that found a verified release from GitHub, a folder or a web server keeps the files
of it the other nodes need (they say which in /api/cluster/local: summary()), once the
check is done and again every RELAY_EVERY_S while it runs (or soon when a node asks for
the release), for /api/cluster/update. Another mode, or the cluster off: nothing is kept.
A node whose `peer` source answered without its file (or that relays nothing yet) checks
again PEER_RETRY_S later.

The mode auto (policy.py): on every pass of its loop the checker decides (_auto()) whether
the release found is installed now, by itself: only a patch release this node verified
itself, downloaded and verified, on an installation that restarts by itself, inside the
maintenance window (spread over the nodes of a cluster), while nothing runs that it would
interrupt; one attempt per version and window. A minor or major release, and one this
node did not verify itself, waits for an admin's approval (approve()); the window then
installs it. A node that was off during its window catches up after its start with
updates.window.missed "at-start". The loop sleeps until the decision's next time (at
least AUTO_MIN_SLEEP_S). An approval and the window this node's loop last ran in are kept
in update-state.json ("approved", "auto"). A cluster node's request (a fleet rollout,
peer_install()) installs only what this node verified itself, and only with
updates.allow_peer_install.

Whatever the mode, an update another process handed over (`ser2netweb --update`) is
followed at once: the task update-follow looks at pending.json every FOLLOW_S and adopts a
new one (and notes what runs here in it when the command line could not).

Update rings (policy.py: ring_gate): while a release is offered, a node in the main ring
(updates.ring, the default) looks at the cluster's early-ring nodes (_ring_look: their
/api/cluster/local answers, signed links only; nothing else is asked): in the mode auto from
its loop, at most every RING_POLL_S (RING_IDLE_POLL_S while the ring changes nothing) and
once more just before an automatic install; in the modes notify and download only when a
page or the REST API asks (refresh()), with the same limit; an early-ring node never. What
they said is kept in update-state.json ("rings": each early-ring node as it last answered,
and per release when this node found it, when an early-ring node was first seen running it
well and which ones failed it). The mode auto installs a release by itself only while its
gate is open (decide(): waiting-ring); its loop also asks once after each scheduled check,
so that the early ring is known before the next release is found; the log and the audit log say when the gate of a
release opens (update_ring_open) or holds it (update_ring_hold). In the other modes the gate
is shown for information. An admin's Install and a fleet rollout don't ask it.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import re
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterable
from typing import Any, Optional

from .. import __version__, asyncwait, i18n
from .. import sdnotify as _sdnotify
from . import REPO
from . import check as _check
from . import guards as _guards
from . import howto as _howto
from . import install as _install
from . import policy as _policy
from . import relay as _relay
from . import selfcheck as _selfcheck
from . import stage as _stage
from .check import Cache
from .install import pip as _pip
from .manifest import parse_sums
from .version import MAJOR, MINOR, classify, newer

STATE_FILE = "update-state.json"
STATE_FORMAT = 1
FIRST_DELAY_S = (15 * 60.0, 45 * 60.0)   # the first check after a start, at random in this
JITTER_MAX_S = 3600.0                    # at most this much later than check_every_h ...
JITTER_SHARE = 0.1                       # ... and at most this share of it
MANUAL_MIN_S = 60.0                      # "Check now" asks the sources at most this often
IDLE_S = 300.0                           # while off: how often the mode is looked at again
NOTIFIED_KEPT = 20                       # versions a notification went out for, remembered
FAILED_KEPT = 10                         # versions whose installation failed, remembered
ASK_AGAIN_S = 30.0                       # how long what the installer said it can do is kept
WATCH_S = 2.0                            # how often the installer's outcome is looked for
INSTALL_STATES = ("idle", "downloading", "staged", "installing", "waiting-restart",
                  "installed", "failed", "rolled-back")
DOWNLOAD_MODES = ("download", "auto")    # a newer release is downloaded when it is found
PEER_RETRY_S = 300.0     # a `peer` source without this node's file: checked again this soon
PEER_RETRIES = 6         # ... this many times for a release, then as planned
PEER_CHECK_WAIT_S = 3.0  # a cluster node's request waits this long for a check here (its
                         # answer has to be there within 6 s); the check goes on by itself
ASKED_KEPT_S = 180.0     # what such a check found answers that node's next request this long
RECHECK_S = 5.0          # the sources or the comparison changed: checked again this soon
RESUME_DOWNLOAD_S = 60.0  # after a start: when a release found before is downloaded
RETRY_AT_MAX_S = 86400.0  # GitHub's "ask again" is a day away at most (net.retry_at)
AWAKE_GAP_S = 300.0      # no pass of update-follow for longer: this computer slept
SAID_KEPT = 100          # the relay's log lines remembered (each is said once)
AUTO_MIN_SLEEP_S = 30.0  # the mode auto: the loop looks again at most this often
FOLLOW_S = 3.0           # how often pending.json is looked at (another process's hand-over)
RING_SAVE_S = 3600.0     # when the early-ring nodes were heard from: saved at most this often
RING_POLL_S = 900.0      # a main-ring node asks the cluster's nodes at most this often ...
RING_IDLE_POLL_S = 3600.0  # ... and this often while the ring changes nothing (no wait, no
                           # early-ring node known, no failure noted)
RING_FRESH_S = 60.0      # just before an automatic install: asked again unless this recent
# the install states in which this process has an update of its own under way
UNDER_WAY = ("downloading", "installing", "waiting-restart")
_lock = threading.Lock()


def _waits_for_peer(result: dict[str, Any]) -> bool:
    """Whether a check waits for a cluster node: the one that answered does not have this
    installation's file yet, or no source answered and a node relays nothing yet."""
    codes = {p.get("code") for p in result.get("problems") or [] if isinstance(p, dict)}
    if (result.get("source") or {}).get("kind") == "peer":
        return "asset-missing" in codes
    return result.get("state") == "failed" and "peer-nothing" in codes


class InstallRefused(Exception):
    """Why an installation an admin asked for was not started (the text: English, one
    line). `code`: "off" (updates are off), "busy" (one is under way, or it would interrupt
    what `busy` lists and was not forced), "not-found" (not the release that is offered),
    "not-installable" (this installation, or this release, can't), "approval-needed" (an
    unverified release without its approval, or one this node did not verify itself for an
    automatic install or a peer's request), "not-auto" (an approval outside the auto
    mode), "not-needed" (an approval of a release that needs none), "not-allowed" (a peer's
    request while updates.allow_peer_install is off)."""

    def __init__(self, code: str, text: str, busy: Optional[list[str]] = None) -> None:
        super().__init__(text)
        self.code = code
        self.busy = busy or []


def _self_verified(staged: dict[str, Any]) -> tuple[bool, str]:
    """policy.self_verified() of a staged release (its staged.json)."""
    return _policy.self_verified(str((staged.get("source") or {}).get("kind") or ""),
                                 str(staged.get("state") or ""), staged.get("verification"),
                                 str(staged.get("approved_by") or ""), staged=True)


def _signature(path: str) -> Optional[tuple[int, int, int]]:
    """(inode, mtime in ns, size) of a file, None when it is not there: whether it is
    another file than the one looked at before."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def jitter(interval_s: float, rng: Optional[random.Random] = None) -> float:
    """A random delay added to a check's time, so that many nodes don't all ask at once."""
    return (rng or random).uniform(0.0, min(JITTER_MAX_S, interval_s * JITTER_SHARE))


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value == value and value > 0 else 0.0


def load_state(path: str) -> dict[str, Any]:
    """The state file's content ({} when it is missing or makes no sense)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("format") == STATE_FORMAT else {}


def save_state(path: str, data: dict[str, Any]) -> None:
    """Rewrite the state file whole (a temporary file renamed over it). Raises OSError."""
    with _lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


def cache_from(data: dict[str, Any], now: Optional[float] = None) -> Cache:
    """What the state file keeps for a check. (GitHub's "ask again" time further away than
    it can be was kept while the clock ran ahead: it is dropped.)"""
    retry_at = _number((data.get("github") or {}).get("retry_at")) \
        if isinstance(data.get("github"), dict) else 0.0
    if retry_at > (time.time() if now is None else now) + RETRY_AT_MAX_S + 60.0:
        retry_at = 0.0
    g: dict[str, Any] = data["github"] if isinstance(data.get("github"), dict) else {}
    attested: dict[str, Any] = data["attested"] if isinstance(data.get("attested"), dict) else {}

    def text(value: Any) -> str:
        return value if isinstance(value, str) else ""
    digests: dict[str, Any] = g["digests"] if isinstance(g.get("digests"), dict) else {}
    return Cache(etag=text(g.get("etag")), tag=text(g.get("tag")),
                 manifest=text(g.get("manifest")).encode("utf-8"),
                 sums=text(g.get("sums")).encode("utf-8"),
                 digests={k: v for k, v in digests.items()
                          if isinstance(k, str) and isinstance(v, str)},
                 attested={k: v for k, v in attested.items()
                           if isinstance(k, str) and v == "ok"},
                 retry_at=retry_at)


def cache_to(cache: Cache) -> dict[str, Any]:
    return {"github": {"etag": cache.etag, "tag": cache.tag,
                       "manifest": cache.manifest.decode("utf-8", "replace"),
                       "sums": cache.sums.decode("utf-8", "replace"),
                       "digests": dict(cache.digests), "retry_at": cache.retry_at},
            "attested": dict(list(cache.attested.items())[-50:])}


def recheck(result: dict[str, Any], current: str = __version__) -> dict[str, Any]:
    """A kept result as it stands for `current` (this version may be the one it found)."""
    latest = result.get("latest") if isinstance(result.get("latest"), dict) else None
    if result.get("state") in ("available", "unverified", "rejected") and latest and \
            not newer(latest.get("version"), current):
        result = dict(result, state="current", problems=[])
    if latest and latest.get("version"):
        result = dict(result, latest=dict(latest, kind=classify(current, latest["version"])))
    if any(isinstance(e, dict) and e.get("problem") for e in result.get("sources") or []):
        # (why a source failed, in the reader's language)
        result = dict(result, sources=[
            dict(e, error=_check.problem_text(e["problem"]["code"], e["problem"]["args"]))
            if e.get("problem") else e for e in result["sources"]])
    return result


def _keeps(result: dict[str, Any], offer: dict[str, Any]) -> bool:
    """Whether a check that found `result` leaves the release `offer` (an earlier check's
    result) offered: no source answered, or only one after the source that had it, which
    did not answer now and has nothing newer than this version."""
    if result.get("state") == "failed":
        return True
    had = offer.get("source") or {}
    return result.get("state") == "current" and any(
        e.get("state") == "failed" and (e.get("kind"), e.get("where")) ==
        (had.get("kind"), had.get("where")) for e in result.get("sources") or [])


_DRIVE = re.compile(r"[A-Za-z]:[\\/]")
_TWO_WORDS = re.compile(r"[A-Za-z]{1,15}/[A-Za-z]{1,15}")   # and/or, TCP/IP
_EDGES = "()[]{}<>,;:'\"“”‘’"


def _names_a_place(word: str, after_one: bool) -> bool:
    """Whether a word of a sentence looks like a path or an address, or goes on with one
    that has a space in it (`after_one`): anything with a slash or a backslash, but two
    plain words that follow no path."""
    if "://" in word or "\\" in word or _DRIVE.match(word) is not None:
        return True
    return "/" in word and word != "/" and (after_one or _TWO_WORDS.fullmatch(word) is None)


def without_places(text: str, places: Iterable[str] = ()) -> str:
    """`text` with "…" where it names one of `places` (folders, addresses: replaced as
    they are, spaces and all) or anything else that looks like a path or a URL: what
    GET /api/v1/updates, which any token may read, says of a problem or a reason. (Of a
    path with spaces that is none of `places`, a word without a separator may stay.)"""
    for place in sorted({p for p in places if isinstance(p, str) and len(p) > 1},
                        key=len, reverse=True):
        text = text.replace(place, "…")
    words, after_one = [], False
    for word in text.split(" "):
        core = word.strip(_EDGES)
        after_one = "…" in core or _names_a_place(core, after_one)
        words.append(word.replace(core, "…") if after_one and core else word)
    return re.sub(r"…(?:\s+…)+", "…", " ".join(words))


class UpdateChecker:
    def __init__(self, state) -> None:
        self.state = state
        self.result: dict[str, Any] = {}      # the last check's (check.run_check)
        self.next_at: Optional[float] = None  # epoch seconds of the next scheduled check
        self._data: dict[str, Any] = {}       # the state file
        self._loaded = False
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._check_lock: Optional[asyncio.Lock] = None
        self._load_lock: Optional[asyncio.Lock] = None
        self._saving: Optional[asyncio.Lock] = None   # one write of the state file at a time
        self._manual_at = 0.0                 # time.monotonic() of the last "Check now"
        self._save_failed = False
        self._rng = random.Random()  # noqa: S311 (when to check, no secret)
        # GitHub's addresses (tests point them at a local stand-in)
        self.api: Optional[str] = None
        self.site: Optional[str] = None
        # ---- installing (the module docstring) ----
        self._install: dict[str, str] = {"state": "idle", "version": "", "detail": ""}
        self._progress: tuple[int, int] = (0, 0)       # bytes of the download: done, in all
        self._installer: Optional[_install.Installer] = None   # as it was last asked ...
        self._available: tuple[bool, str] = (False, "")        # ... what it can do, ...
        self._trusted: Optional[list[dict[str, str]]] = None   # ... whom root's one trusts
        self._staged: Optional[dict[str, Any]] = None  # the staged release (its staged.json)
        self._asked_at = 0.0                           # time.monotonic() of that
        self._pending: Optional[dict[str, Any]] = None  # pending.json found at the start
        self._starting: Optional[asyncio.Lock] = None  # one install() decides at a time
        self._work: Optional[asyncio.Task] = None      # the download or hand-over under way
        # what follows a hand-over or a restart: waiting for the outcome, the self-check
        self._after: set[asyncio.Task] = set()
        self._download_said: tuple[str, str] = ("", "")  # (version, why) logged last
        # (version, the check's time) a download was started for by itself
        self._download_tried: tuple[str, Any] = ("", None)
        self._stopping = False
        # ---- the cluster relay (the module docstring) ----
        # (source, Found, verification, when) of the verified release the last check found
        self._relay_from: Optional[tuple[Any, _check.Found, dict[str, Any], float]] = None
        self._relaying: Optional[asyncio.Task] = None
        self._relay_at: Optional[float] = None         # time.monotonic() of the last pass
        self._relay_skip: dict[str, set[str]] = {}     # version -> files GitHub won't attest
        self._relay_said: set[str] = set()
        # ---- the mode auto, following another process's hand-over ----
        self.clock = time.time        # what the window is decided by (tests replace it)
        self.started_at = 0.0         # when start() ran (self.clock), for catching up
        self._began = False           # before_start() ran
        self._nudge: Optional[asyncio.Event] = None    # the loop decides again now
        self._auto_said: tuple[str, str, str] = ("", "", "")   # (version, state, why) logged
        self._follow: Optional[asyncio.Task] = None
        self._follow_sig: Optional[tuple[int, int, int]] = None  # pending.json last adopted
        self._snapshot_said = False
        self._ring_saved_at = 0.0     # (self.clock) the early-ring nodes' answers last saved
        self._ring_polled_at = 0.0    # (self.clock) the cluster's nodes last asked (rings)
        self._awake_at = 0.0          # (self.clock) the last pass of update-follow
        # time.monotonic() at which the loop starts the download of the release found (after
        # a start, and when a staged file turned out to be another one), None: not
        self._fetch_at: Optional[float] = None
        self._peer_tries: tuple[str, int] = ("", 0)   # (version, checks that waited for it)
        self._asked_check: Optional[asyncio.Task] = None   # a check a cluster node asked for
        self._asked_ended: Optional[float] = None   # time.monotonic() of its end
        self._asked_busy = False   # a request to install was answered "busy" because of it

    # ---- what the others read ----
    @property
    def settings(self):
        return self.state.config.updates

    @property
    def path(self) -> str:
        return os.path.join(self.state.data_dir, STATE_FILE)

    def asset_key(self) -> Optional[str]:
        return _howto.asset_key(_howto.install_kind())

    def _places(self) -> list[str]:
        """The folders and addresses a public status does not name."""
        places = [s.where() for s in self.settings.sources]
        places += [str(e.get("where") or "") for e in (self.result or {}).get("sources") or []]
        places += [self.state.data_dir, os.path.dirname(sys.executable), sys.prefix,
                   os.path.expanduser("~")]
        return places

    def status(self, public: bool = True) -> dict[str, Any]:
        """The status, as GET /api/v1/updates answers it (English). `public` (any token
        may read that answer): no folder, address or other path in it; what names one has
        "…" in its place. An admin's own calls (the POSTs) get it whole."""
        s = self.settings
        # (the update ring in every mode, also off: a Fleet updates page shows it, 3.5.0)
        out: dict[str, Any] = {"mode": s.mode, "current": __version__, "state": "off",
                               "ring": s.ring, "ring_wait_days": s.ring_wait_days}
        if not s.active:
            return out
        r = recheck(self.result) if self.result else {}
        places = self._places() if public else []
        problems = []
        for p in r.get("problems") or []:
            args = [without_places(a, places) for a in p["args"]] if public else p["args"]
            problems.append({"code": p["code"], "args": args,
                             "text": _check.problem_text(p["code"], args)})
        out.update(state=r.get("state", "pending"), checked_at=r.get("checked_at"),
                   next_check_at=self.next_at, latest=r.get("latest"),
                   source=(r.get("source") or {}).get("kind"),
                   verification=r.get("verification") or {}, problems=problems,
                   sources=[{"kind": e.get("kind"), "state": e.get("state")}
                            for e in r.get("sources") or []],
                   install=self.install_status(public))
        return out

    def offered(self) -> Optional[dict[str, Any]]:
        """The newer release to show (available, unverified or rejected), else None: the
        last check's, or, when that check did not reach the source that had it, the one
        found before (the state file's "offer")."""
        if not self.settings.active or not self.result:
            return None
        r = recheck(self.result)
        if r.get("state") in ("available", "unverified", "rejected"):
            return r if self._fits(r) else None
        offer = self._data.get("offer")
        if not isinstance(offer, dict) or not _keeps(r, offer) or not self._fits(offer):
            return None
        offer = recheck(offer)
        return offer if offer.get("state") in ("available", "unverified") else None

    def _fits(self, found: dict[str, Any]) -> bool:
        """Whether what a check found, or a staged release, is what the settings ask for
        now: its source is still one of the sources, and it was compared with GitHub when
        that is wanted. (One that names no source fits.)"""
        source, s = found.get("source"), self.settings
        if not isinstance(source, dict) or not source.get("kind"):
            return True
        kind, where = source["kind"], str(source.get("where") or "")
        if not any(x.kind == kind and _policy._same_place(x.where(), where)
                   for x in s.sources):
            return False
        return kind == "github" or not s.require_github_match or \
            (found.get("verification") or {}).get("github") != "skipped"

    def _drop_unfit(self) -> bool:
        """After a change of the sources or the comparison with GitHub: what a check found
        by the settings before is not shown or installed any more, and the sources are asked
        again soon. Whether it was dropped."""
        if not self.result or self._fits(self.result):
            return False
        self.result = {}
        self.next_at = time.time() + RECHECK_S
        self.state.log("updates: the sources, or the comparison with GitHub, changed since the "
                       "last check: they are asked again")
        return True

    def summary(self) -> dict[str, Any]:
        """What other cluster nodes are told (/api/cluster/local): the mode, the state, the
        version found; the manifest's key of this installation's file ("asset") and the
        kind of its installer ("installer", "" for one that installs nothing by itself),
        which a node that relays releases keeps a file for; for a fleet rollout whether the
        installer restarts ser2netweb ("restarts"), the install state ("install"), the
        auto mode's state ("auto", "" in another mode), whether the release found waits
        for an admin's approval ("approval"), the last installation ("last": id, to,
        state, at) and whether this node takes a cluster node's request to install the
        release it verified ("peer_install": updates.allow_peer_install, and it can); its
        update ring ("ring": early / main, also while updates are off; the main-ring nodes
        go by it) and the versions whose installation failed here ("failed": [{"version",
        "at"}], without the reasons: a main-ring node holds such a release even when this
        node runs a newer one since). 3.5.0 too: "ring_wait_days"; "peer_manage"
        (updates.allow_peer_install: a cluster node's Fleet updates page may check, approve
        and install here) and, while a release is offered that this installation does not
        install by itself, "how" (its kind, label and the commands to run, in English).
        Nothing about the sources."""
        s = self.settings
        if not s.active:
            return {"mode": s.mode, "state": "off", "ring": s.ring,
                    "ring_wait_days": s.ring_wait_days, "peer_manage": False}
        r = recheck(self.result) if self.result else {}
        offered = self.offered()   # (also when the last check did not reach its source)
        latest = (offered or r).get("latest") or {}
        inst = self.installer
        last = self.last()
        ist = self.install_status()
        auto = ist["auto"]
        can = self._available[0] and bool(inst.restarts)
        how = None
        version = latest.get("version") or ""
        if version and r.get("state") in ("available", "unverified") and not can:
            with i18n.english():   # (another node shows it: the REST API's language)
                h = _howto.howto(version, service_name=getattr(self.state, "service_name", ""))
            how = {"kind": h.kind, "label": h.label, "commands": list(h.commands)}
        return {"mode": s.mode, "state": r.get("state", "pending"),
                "ring_wait_days": s.ring_wait_days,
                "peer_manage": s.allow_peer_install is True, "how": how,
                "latest": latest.get("version", ""), "kind": latest.get("kind") or "",
                "checked_at": r.get("checked_at"), "asset": self.asset_key() or "",
                "installer": inst.kind, "restarts": bool(inst.restarts),
                "install": ist["state"],
                "auto": auto["state"] if auto is not None else "",
                "approval": auto is not None and auto["state"] == "approval-needed",
                # (not one that only could not be tried: the main ring would hold it)
                "last": {k: last.get(k) for k in ("id", "to", "state", "at")}
                if last is not None and last.get("retry") is not True else None,
                "peer_install": bool(s.allow_peer_install is True and can),
                "ring": s.ring,
                "failed": [{"version": f["version"], "at": f.get("at")}
                           for f in self._data.get("failed") or []
                           if isinstance(f, dict) and isinstance(f.get("version"), str)]}

    # ---- installing: what the others read ----
    @property
    def installer(self) -> _install.Installer:
        """This installation's installer, as refresh() last found it."""
        return self._installer if self._installer is not None else _install.Installer()

    @property
    def trusted(self) -> Optional[list[dict[str, str]]]:
        """The sources root's installer accepts (the Linux binary under systemd), None for
        any other installation."""
        return self._trusted

    def staged(self) -> Optional[dict[str, Any]]:
        """The staged release that is newer than this version (its staged.json), else
        None."""
        s = self._staged
        return s if s is not None and newer(s.get("version"), __version__) else None

    def last(self) -> Optional[dict[str, Any]]:
        """The outcome of the last installation: {"id", "from", "to", "state", "detail",
        "at"}; None when there was none."""
        last = self._data.get("last")
        return last if isinstance(last, dict) and isinstance(last.get("to"), str) else None

    def failed_before(self, version: str) -> Optional[dict[str, Any]]:
        """{"version", "at", "reason"} when installing `version` failed before."""
        for entry in self._data.get("failed") or []:
            if isinstance(entry, dict) and entry.get("version") == version:
                return entry
        return None

    def went_back(self, version: str) -> Optional[dict[str, Any]]:
        """last() when `version` was installed here and an older one runs now: somebody
        put it back by hand."""
        last = self.last()
        return last if last is not None and last["to"] == version \
            and last.get("state") == _install.INSTALLED and newer(version, __version__) \
            else None

    def install_status(self, public: bool = True) -> dict[str, Any]:
        """The `install` part of the status: whether this installation installs an update
        by itself (and why not), the installation under way or the last one."""
        ok, why = self._available
        inst = self.installer
        offered = self.offered()
        wanted = ((offered or {}).get("latest") or {}).get("version") \
            if offered is not None and offered.get("state") != "rejected" else None
        staged = self.staged()
        if staged is not None and staged["version"] != wanted:
            staged = None   # (not the release that is offered now: the next download's)
        state, version, detail = (self._install[k] for k in ("state", "version", "detail"))
        if state == "idle" and staged is not None:
            state, version = "staged", staged["version"]
        done, total = self._progress
        last = self.last()
        places = self._places() if public else []

        def said(text: Any) -> str:
            return without_places(str(text or ""), places) if public else str(text or "")
        return {
            "available": ok, "why": "" if ok else said(why), "kind": inst.kind,
            "restarts": bool(inst.restarts), "state": state, "version": version,
            "detail": said(detail),
            "progress": min(100, done * 100 // total) if state == "downloading" and total
            else None,
            "staged": {"version": staged["version"], "state": staged["state"],
                       "source": staged["source"].get("kind"),
                       "approved": bool(staged.get("approved_by")),
                       "staged_at": staged.get("staged_at")} if staged is not None else None,
            "last": {"version": last["to"], "from": last.get("from", ""),
                     "state": last.get("state", ""), "detail": said(last.get("detail")),
                     "at": last.get("at")} if last is not None else None,
            "auto": self.auto_status(public)}

    # ---- the mode auto: what the others read ----
    def approved(self, version: str = "") -> Optional[dict[str, Any]]:
        """The admin's approval of the release `version` (any version when ""):
        {"version", "by", "at", "reasons"}, else None."""
        a = self._data.get("approved")
        if not isinstance(a, dict) or not isinstance(a.get("version"), str) \
                or (version and a["version"] != version):
            return None
        return a

    def _auto_data(self) -> dict[str, Any]:
        """The state file's "auto": {"seen": the start of the latest window this node's
        loop ran in, "tried": {"version", "window"} of the last automatic attempt}."""
        auto = self._data.get("auto")
        if not isinstance(auto, dict):
            auto = self._data["auto"] = {}
        return auto

    def _tried(self, version: str, key: float) -> bool:
        tried = self._auto_data().get("tried")
        return isinstance(tried, dict) and tried.get("version") == version \
            and tried.get("window") == key

    def _decision(self, now: float) -> _policy.Decision:
        """What the mode auto does now (policy.decide), with what only this checker knows:
        an install that runs, the download, the attempt made in this window already."""
        s = self.settings
        if not s.active or s.mode != "auto":
            return _policy.Decision("off")
        state = self._install["state"]
        work = self._work if self._working() else None
        if state in ("installing", "waiting-restart") or (
                work is not None and work.get_name() == "update-install"):
            return _policy.Decision("installing", f"ser2netweb {self._install['version']} is "
                                                  "being installed")
        offered = self.offered()
        version = str(((offered or {}).get("latest") or {}).get("version") or "")
        ok, why = self._available
        inst = self.installer
        with i18n.english():  # (not the live changes: the mode auto installs all the same)
            busy = _guards.busy(self.state, live=False)
        d = _policy.decide(
            mode=s.mode, offered=offered, staged=self.staged(), installer_kind=inst.kind,
            restarts=bool(inst.restarts), available=ok, why_not=why, trusted=self._trusted,
            failed=self.failed_before(version) if version else None,
            went_back=self.went_back(version) if version else None,
            approved=self.approved(version) if version else None, busy=busy,
            window=s.window, seen=_number(self._auto_data().get("seen")),
            started_at=self.started_at, now=now,
            node_id=str(getattr(self.state.config, "instance_id", "") or ""),
            current=__version__, gate=self._gate(now))
        if d.state == "waiting-download":
            if work is not None:
                return _policy.Decision(d.state, f"ser2netweb {version} is being downloaded "
                                                 "and verified")
            if self._install["version"] == version and self._install["detail"]:
                return _policy.Decision(d.state, f"ser2netweb {version} could not be "
                                                 f"downloaded ({self._install['detail']}): "
                                                 "the next check tries again")
        if d.state in ("install", "waiting-busy"):
            key = _policy.window_key(s.window, now)
            if self._tried(version, key):
                nxt = _policy.next_window(s.window, now)
                at = nxt.start + _policy.spread_s(
                    str(getattr(self.state.config, "instance_id", "") or ""), s.window)
                return _policy.Decision(
                    "waiting-window", f"ser2netweb {version} was tried in this maintenance "
                                      "window already: the next one, from "
                                      f"{_policy.local_text(at)}", at=at)
        return d

    def auto_status(self, public: bool = True) -> Optional[dict[str, Any]]:
        """The mode auto, as GET /api/v1/updates shows it (`install.auto`; None in another
        mode): what it does now ("state", policy.AUTO_STATES), "why", the "reasons" an
        approval is needed for, the "approved" release ({"by", "at"}), the "window" ("in",
        "next_at", "ends_at", "missed", "catching_up", and "node_at": from when this node
        installs in it, policy.node_from), when it looks again ("next_try_at") and the
        update ring ("ring": ring_status()). `public`: no folder, address or other path in
        "why"."""
        s = self.settings
        if not s.active or s.mode != "auto":
            return None
        now = self.clock()
        d = self._decision(now)
        w = s.window
        cur = _policy.window_at(w, now)
        offered = self.offered()
        version = str(((offered or {}).get("latest") or {}).get("version") or "")
        a = self.approved(version) if version else None
        if d.state == "approval-needed":   # (an approval for other reasons is none for these)
            a = None
        why = without_places(d.why, self._places()) if public else d.why
        seen = _number(self._auto_data().get("seen"))
        node = str(getattr(self.state.config, "instance_id", "") or "")
        return {"state": d.state, "why": why, "reasons": list(d.reasons),
                "approved": {"by": str(a.get("by") or ""), "at": a.get("at")}
                if a is not None else None,
                "window": {"in": cur is not None,
                           "next_at": _policy.next_window(w, now).start,
                           "ends_at": cur.end if cur is not None else None,
                           "missed": w.missed,
                           "catching_up": _policy.catching_up(w, now, seen, self.started_at),
                           "node_at": _policy.node_from(w, now, node, seen, self.started_at)},
                "next_try_at": d.at, "ring": self.ring_status(now)}

    # ---- update rings: what the others read ----
    def _ring_version(self) -> str:
        """The release the ring gate is about: the one the check offers (not a refused
        one), else ""."""
        offered = self.offered()
        if offered is None or offered.get("state") not in ("available", "unverified"):
            return ""
        return str((offered.get("latest") or {}).get("version") or "")

    def _cluster_on(self) -> bool:
        cluster = getattr(self.state, "cluster", None)
        return cluster is not None and bool(cluster.cluster.active)

    def _gate(self, now: float) -> _policy.Gate:
        """The ring gate of the release offered (policy.ring_gate), by what the early-ring
        nodes said last (the state file's "rings")."""
        s = self.settings
        return _policy.ring_gate(ring=s.ring, wait_days=s.ring_wait_days,
                                 version=self._ring_version(), record=self._data.get("rings"),
                                 now=now, cluster=self._cluster_on())

    def ring_status(self, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        """The update ring as GET /api/v1/updates shows it (`install.auto.ring`; the pages
        in every mode; None while updates are off): this node's "ring" and "wait_days", the
        "gate" of the release offered ("version"; policy.GATES), "why" (English),
        "ready_at" (when the main ring's wait ends or ended), "waiting_for" (the early-ring
        nodes that don't run it well yet), "early" (each early-ring node: "id", "node",
        "version", "state" (policy.EARLY_STATES), "heard_at"), "held_by" (the node that
        holds it, or null) and how ("hold": failed, rolled-back, silent; "" unless held).
        Names no folder or address."""
        s = self.settings
        if not s.active:
            return None
        g = self._gate(self.clock() if now is None else now)
        return {"ring": s.ring, "wait_days": s.ring_wait_days, "gate": g.state,
                "version": g.version, "why": g.why, "ready_at": g.ready_at,
                "waiting_for": list(g.waiting_for), "early": [dict(e) for e in g.early],
                "held_by": g.held_by or None, "hold": g.hold, "held_at": g.held_at}

    def _ring_due(self, now: float, fresh: bool) -> bool:
        """Whether the cluster's nodes are asked again now (_ring_look): at most every
        RING_POLL_S while the ring is in use (policy.in_use), every RING_IDLE_POLL_S while
        it is not; `fresh` (just before an automatic install): unless asked within
        RING_FRESH_S. The first time, and after the clock went back, at once."""
        since = now - self._ring_polled_at
        if not self._ring_polled_at or since < 0:
            return True
        if fresh:
            return since >= RING_FRESH_S
        s = self.settings
        busy = _policy.in_use(self._data.get("rings"), s.ring_wait_days, now)
        return since >= (RING_POLL_S if busy else RING_IDLE_POLL_S)

    async def _ring_look(self, fresh: bool = False, check: bool = False) -> None:
        """A main-ring node, while a release is offered: note when the check found it; when
        due (_ring_due), what the cluster's nodes say of their ring (their
        /api/cluster/local answers, shared with the fleet view: a link that is not signed
        is not taken; an id that several nodes use is marked); and say once when the gate
        of the release opens or holds it (the mode auto). The mode auto's loop calls it on
        every pass, refresh() in the modes notify and download (the pages, the REST API);
        an early-ring node never. `check`: after a scheduled check in the mode auto, also
        without a release, so that a node marked early meanwhile is known before the next
        one is found. The state file is saved when more than the times they were heard from
        changed, and those at most every RING_SAVE_S."""
        s = self.settings
        if not s.active or s.ring != "main":
            return
        now = self.clock()
        version = self._ring_version()
        if not version and not check:
            return   # (what the nodes say of a release is all the gate needs)
        cluster = getattr(self.state, "cluster", None)
        reports: list[dict[str, Any]] = []
        shared: set[str] = set()
        asked = cluster is not None and self._cluster_on() and self._ring_due(now, fresh)
        if cluster is not None and asked:
            self._ring_polled_at = now
            if "rings" in self._data:   # (the time nobody asked them is no silence)
                self._data["rings"] = _policy.listen(self._data["rings"], now, bool(version))
            reports, shared = await self._ring_reports(cluster)
        # (the record as it is now: a check may have noted a release meanwhile)
        rec, changed = _policy.note_found(self._data.get("rings"), version, now)
        if asked and rec["asked_at"] is None:
            rec["asked_at"] = now
        heard = bool(reports) or (asked and bool(rec["early"]))
        if reports:
            own = str(getattr(self.state.config, "instance_id", "") or "")
            rec, new = _policy.observe(rec, reports, now, own, shared=shared)
            changed = changed or new
        if rec["early"] or rec["versions"] or "rings" in self._data:   # (else: nothing)
            self._data["rings"] = rec
        changed = self._ring_said(self._gate(now)) or changed
        if changed or (heard and now - self._ring_saved_at >= RING_SAVE_S):
            self._ring_saved_at = now
            await self._save()

    async def _ring_reports(self, cluster: Any) -> tuple[list[dict[str, Any]], set[str]]:
        """The cluster nodes' answers (fetch_peer: shared with the fleet view, reused for
        a few seconds) as policy.ring_report reads them, only from a signed link; and the
        ids the cluster saw used by more than one node (shared_ids)."""
        targets = cluster.all_targets()
        shared_ids = getattr(cluster, "shared_ids", None)
        shared = {str(r.get("id")) for r in shared_ids() if isinstance(r, dict)} \
            if callable(shared_ids) else set()
        if not targets:
            return [], shared
        answers = await asyncio.gather(*[cluster.fetch_peer(t) for t in targets],
                                       return_exceptions=True)
        out = []
        for target, data in zip(targets, answers, strict=True):
            if not isinstance(data, dict) or \
                    (cluster.peer_state(target) or {}).get("auth") != "v2":
                continue
            report = _policy.ring_report(data)
            if report is not None:
                out.append(report)
        return out, shared

    def _ring_said(self, gate: _policy.Gate) -> bool:
        """The mode auto, while the ring is in use (a wait, an early-ring node, a failure
        noted): the log line and the audit record of a gate that opens (update_ring_open)
        or holds the release (update_ring_hold), once per release and change; whether the
        record changed."""
        s = self.settings
        rec = self._data.get("rings")
        if s.mode != "auto" or not gate.version or not isinstance(rec, dict):
            return False
        x = rec["versions"].get(gate.version)
        if x is None or x["said"] == gate.state or not _policy.in_use(
                rec, s.ring_wait_days, self.clock()):
            return False
        before, x["said"] = x["said"], gate.state
        if gate.state == "open":
            self.state.log(f"updates: ring: the gate of ser2netweb {gate.version} is open: "
                           f"{gate.why}")
            self._audit("local", "update_ring_open", gate.why, "auto")
        elif gate.state == "held":
            self.state.log(f"WARNING: updates: ring: {gate.why}")
            self._audit("local", "update_ring_hold", f"{gate.version}: {gate.why}", "auto")
        elif before:
            self.state.log(f"updates: ring: {gate.why}")
        return True

    # ---- running ----
    async def before_start(self) -> None:
        """First thing at a start, before anything runs (AppState.start_engine calls it
        before the mappings and CAN buses start; start() otherwise): the new version of a
        pip update counts this start in pending.json, and one whose STARTS_MAX - 1 starts
        before never finished its check of itself installs the version before again now,
        awaited, before the crash that ended those starts could come again in the middle
        of pip's work. A start that ends before this point is never counted; one whose
        check of itself went well (its result.json, or the state file's last update) is
        not counted either: it checks itself again (_check_itself). systemd's start timeout
        is extended for pip's work (EXTEND_TIMEOUT_USEC; pip.ROLLBACK_TIMEOUT_S bounds it),
        and a fault here is logged: the start goes on."""
        if self._began:
            return
        self._began = True
        try:
            await self._before_start()
        except Exception as e:  # (a fault here must not keep the mappings from starting)
            self.state.log(f"WARNING: updates: what an update left at the start could not be "
                           f"dealt with ({type(e).__name__}: {e}): the start goes on")

    async def _before_start(self) -> None:
        data_dir = self.state.data_dir
        pending = await asyncio.to_thread(_install.read_pending, data_dir)
        if pending is None or pending["to"] != __version__ \
                or pending["installer"] != _install.PIP:
            return
        if await asyncio.to_thread(self._checked_before, pending):
            return
        starts = await asyncio.to_thread(self._started, pending)
        if starts < _pip.STARTS_MAX - 1:
            return
        self._pending = pending   # (this version's own update: no update_installed of _read)
        # (systemd's start timeout must not end pip halfway: it is extended for it)
        _sdnotify.notify(f"EXTEND_TIMEOUT_USEC={int((_pip.ROLLBACK_TIMEOUT_S + 60) * 1e6)}",
                         f"STATUS=installing ser2netweb {pending['from']} again (updates)")
        await self._pip_back(pending, f"{__version__} was started {starts} times before and "
                                      "never finished its check of itself")

    def _checked_before(self, pending: dict[str, Any]) -> bool:
        """Blocking: whether this version checked itself for `pending` already and it went
        well (its result.json, or the state file's last update): a passed check wins over
        the count of starts (pending.json may still be there when its removal failed)."""
        result = _install.read_result(self.state.data_dir, pending["id"])
        if result is not None and result["ok"] is True and result.get("version") == __version__:
            return True
        last = load_state(self.path).get("last")
        return isinstance(last, dict) and last.get("id") == pending["id"] \
            and last.get("state") == _install.INSTALLED

    async def start(self) -> None:
        await self.before_start()   # (when the engine did not call it first)
        self._wake = asyncio.Event()
        self._nudge = asyncio.Event()
        self._check_lock = asyncio.Lock()
        self.started_at = self._awake_at = self.clock()
        await self._resume()   # (an update under way, whatever the mode)
        self._follow_sig = _signature(_install.file_path(self.state.data_dir,
                                                         _install.PENDING_FILE))
        self._task = asyncio.create_task(self._loop(), name="update-check")
        self._follow = asyncio.create_task(self._follow_loop(), name="update-follow")

    async def stop(self) -> None:
        self._stopping = True
        tasks = [t for t in (self._task, self._work, self._relaying, self._follow,
                             self._asked_check, *self._after) if t is not None]
        self._task = self._work = self._relaying = self._follow = self._asked_check = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _later(self, coro: Any, name: str) -> None:
        """Run `coro` beside everything else until it ends, or until stop(); an error that
        ends it is logged (it would otherwise leave the update's state as it was)."""
        task = asyncio.create_task(coro, name=name)
        self._after.add(task)
        task.add_done_callback(self._after.discard)
        task.add_done_callback(self._said_if_failed)

    def _said_if_failed(self, task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is None:
            return
        e = task.exception()
        self.state.log(f"WARNING: updates: {task.get_name()} stopped: {type(e).__name__}: {e}")

    def settings_changed(self) -> None:
        """Settings -> Updates was saved, or config.json reloaded: look again now (and ask
        the sources again soon when what was found does not fit the settings any more)."""
        self._drop_unfit()
        if self._wake is not None:
            self._wake.set()
            with contextlib.suppress(RuntimeError):   # (no event loop: nothing runs yet)
                self._download_found()   # (the mode may be "download" now)
                self._relay_found(0.0)   # (... or the cluster off)

    async def _load(self) -> None:
        """Read the state file once (the first time the mode is on), note an update that
        was installed since the last run, and plan the first check."""
        if self._loaded:
            return
        if self._load_lock is None:
            self._load_lock = asyncio.Lock()
        async with self._load_lock:   # (the loop and a "Check now" at the same time)
            if not self._loaded:
                await self._read()
                self._loaded = True

    async def _read(self) -> None:
        self._data = await asyncio.to_thread(load_state, self.path)
        result = self._data.get("result")
        self.result = recheck(result) if isinstance(result, dict) else {}
        unfit = self._drop_unfit()   # (config.json was changed while it did not run)
        before = self._data.get("version")
        # (an update this node installed itself is reported by its check of itself)
        own = self._pending is not None and self._pending.get("to") == __version__
        if isinstance(before, str) and newer(__version__, before) and not own:
            self.state.log(f"updates: this node was updated from {before} to {__version__}")
            notifier = getattr(self.state, "notifier", None)
            if notifier is not None:
                notifier.emit("update_installed", f"update:{__version__}", "",
                              f"{before} → {__version__}")
        if before != __version__ or (self.approved() is not None and self._drop_approval()):
            self._data["version"] = __version__
            await self._save()
        now = time.time()
        planned = _number(self._data.get("next_at"))
        if unfit or planned - now > self._furthest():
            planned = 0.0
        self.next_at = max(planned, now + self._rng.uniform(*FIRST_DELAY_S))
        self._fetch_at = time.monotonic() + RESUME_DOWNLOAD_S

    def _furthest(self) -> float:
        """How far away a planned check can be (seconds): one further away was planned while
        the clock ran ahead."""
        return max(self.settings.check_every_h * 3600.0, RETRY_AT_MAX_S) + JITTER_MAX_S + 60.0

    def _plan(self, now: float, last_check: Any = None) -> None:
        """The next scheduled check: check_every_h (plus jitter) after the last one (or
        `last_check`; one later than `now` was made while the clock ran ahead: now), not
        before GitHub's rate limit ends when GitHub is the only source."""
        interval = self.settings.check_every_h * 3600.0
        if last_check is None:
            last_check = (self.result or {}).get("checked_at")
        last = min(_number(last_check) or now, now)
        self.next_at = max(last + interval + jitter(interval, self._rng), now + 60.0)
        retry = cache_from(self._data).retry_at
        if retry and all(s.kind == "github" for s in self.settings.sources):
            self.next_at = max(self.next_at, retry)

    async def _loop(self) -> None:
        while True:
            try:
                if not self.settings.active:
                    self.next_at = None
                    self._relay_found()   # (what a mode before relayed goes)
                    await self._sleep(IDLE_S)
                    continue
                await self._load()
                if self._installer is None:   # (its kind: other nodes are told it)
                    await self.refresh(ring=False)
                self._relay_found()
                try:
                    at = await self._auto()
                except Exception as e:  # (a bug of the mode auto delays no check)
                    self.state.log(f"WARNING: updates: auto: {type(e).__name__}: {e}")
                    at = None
                fetch_in = self._fetch_due()
                now = time.time()
                if self.next_at is None and not self.result:
                    self.next_at = now + RECHECK_S   # (switched on again, nothing found yet)
                elif self.next_at is None or self.next_at - now > self._furthest():
                    self._plan(now)
                due = self.next_at if self.next_at is not None else now
                if now < due:
                    wait = min(due - now, IDLE_S if fetch_in is None else fetch_in, IDLE_S)
                    if at is not None:   # (the mode auto: when it decides again)
                        wait = min(wait, max(AUTO_MIN_SLEEP_S, at - self.clock()))
                    woke = await self._sleep(wait)
                    if woke and self.settings.active and self.result:
                        self._plan(time.time())  # (check_every_h may have changed)
                        self._data["next_at"] = self.next_at
                        await self._save()
                    continue
                await self.check()
                if self.settings.mode == "auto":
                    try:
                        await self._ring_look(check=True)
                    except Exception as e:  # (the ring stops no check)
                        self.state.log(f"WARNING: updates: ring: {type(e).__name__}: {e}")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let the loop die
                self.state.log(f"updates: check failed: {type(e).__name__}: {e}")
                self.next_at = time.time() + self.settings.check_every_h * 3600.0

    def _fetch_due(self) -> Optional[float]:
        """Start the download of the release found (_download_found) when the loop is to
        (_fetch_at); in how many seconds that is, None when it is not planned."""
        if self._fetch_at is None:
            return None
        left = self._fetch_at - time.monotonic()
        if left > 0:
            return left
        if self._working():
            return 1.0
        self._fetch_at = None
        self._download_found()
        return None

    async def _sleep(self, seconds: float) -> bool:
        """Sleep, or less when the settings change; whether they did. (Asked of the event
        itself after the wait: a change that comes in together with the timeout is one too,
        and must not stay set for the sleep after it.)"""
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._nudge is None:
            self._nudge = asyncio.Event()
        try:   # (stop() cancels it: never lost on Python 3.10 / 3.11 - asyncwait)
            await asyncwait.wait_for(self._woken(), timeout=max(seconds, 0.0))
        except asyncio.TimeoutError:
            pass
        woke = self._wake.is_set()
        self._wake.clear()
        self._nudge.clear()   # (the mode auto decides again: nothing else changed)
        return woke

    async def _woken(self) -> None:
        """Until the settings change or the loop is nudged."""
        events = [e for e in (self._wake, self._nudge) if e is not None]
        waits = [asyncio.ensure_future(e.wait()) for e in events]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waits:
                w.cancel()

    def nudge(self) -> None:
        """Have the loop decide again now (the mode auto: a download ended, an approval)."""
        if self._nudge is not None:
            self._nudge.set()

    async def check_now(self) -> tuple[dict[str, Any], bool]:
        """An admin's "Check now": (the status, whether the sources were asked; not within
        MANUAL_MIN_S of the last one). Raises RuntimeError while the mode is off."""
        if not self.settings.active:
            raise RuntimeError("updates are off")
        if self._check_lock is None:  # (no loop: a test's state, the command line)
            self._check_lock = asyncio.Lock()
        await self._load()
        await self.refresh()
        now = time.monotonic()
        if self._manual_at and now - self._manual_at < MANUAL_MIN_S:
            return self.status(public=False), False
        self._manual_at = now
        await self.check()
        return self.status(public=False), True

    async def check(self) -> dict[str, Any]:
        """Check the sources now and keep what was found (the state file, the log, a
        notification for a new version)."""
        if self._check_lock is None:
            self._check_lock = asyncio.Lock()
        async with self._check_lock:
            settings = self.settings
            cache = cache_from(self._data)
            key = self.asset_key()
            kept: dict[str, Any] = {}
            try:
                with i18n.english():   # (what is kept and logged, whoever asked for it)
                    result = await asyncio.to_thread(
                        _check.run_check, settings, __version__, key, cache, api=self.api,
                        site=self.site, keep=kept, peers=self._peers())
            except Exception as e:  # a bug: said, and the next check comes as planned
                result = {"state": "failed", "checked_at": time.time(), "source": None,
                          "latest": None, "verification": {}, "sources": [],
                          "problems": [{"code": "source-failed",
                                        "args": ["ser2netweb", f"{type(e).__name__}: {e}"]}]}
            await self._took(result, cache)
            await self._found(result, kept.get("source"), kept.get("found"))
        if self._working():   # (what was found is looked at again when that ended)
            self._fetch_at = time.monotonic()
        self._download_found()
        self._relay_found(0.0)
        return result

    def _peers(self) -> Optional[_relay.Peers]:
        """How this node asks the cluster nodes of `peer` sources (on this event loop)."""
        cluster = getattr(self.state, "cluster", None)
        return _relay.Peers(cluster, asyncio.get_running_loop()) if cluster is not None else None

    async def _found(self, result: dict[str, Any], source: Any,
                     found: Optional[_check.Found]) -> None:
        """Note the release a check verified, for the relay; a release refused now is no
        longer relayed."""
        state = result.get("state")
        if state == "available" and found is not None and source is not None \
                and source.kind in _relay.SOURCE_KINDS:
            self._relay_from = (source, found, dict(result.get("verification") or {}),
                                float(result.get("checked_at") or time.time()))
        elif state == "rejected" and found is not None:
            version = found.manifest.version
            if self._relay_from is not None and \
                    self._relay_from[1].manifest.version == version:
                self._relay_from = None
            await asyncio.to_thread(_relay.drop, self.state.data_dir, version)

    async def _took(self, result: dict[str, Any], cache: Cache) -> None:
        """Keep what a check found: the state file, the log, a notification."""
        previous, offer = self.result, self.offered()
        self._data.update(cache_to(cache))
        self._data["result"] = result
        # (the release found before stays offered while its source does not answer)
        if offer is not None and offer.get("state") != "rejected" and _keeps(result, offer):
            self._data["offer"] = offer
        else:
            self._data.pop("offer", None)
        self._plan(time.time(), result.get("checked_at"))
        if self._again_soon(result) and self.next_at is not None:
            self.next_at = min(self.next_at, time.time() + PEER_RETRY_S)
        self._data["next_at"] = self.next_at
        with i18n.english():
            self._report(previous, result)
        self._drop_approval(result=self._data.get("offer") or result)
        version = str((result.get("latest") or {}).get("version") or "")
        if self.settings.ring == "main" and result.get("state") in ("available", "unverified") \
                and newer(version, __version__):
            # (the main ring's wait counts from it when no early-ring node runs it)
            self._data["rings"], _new = _policy.note_found(self._data.get("rings"), version,
                                                           self.clock(), trim=False)
        await self._save()
        self.result = result   # (shown once it is kept)
        if self._drop_unfit():   # (the settings changed while the sources were asked)
            self.nudge()

    def _again_soon(self, result: dict[str, Any]) -> bool:
        """Whether a check that waits for a cluster node (_waits_for_peer) is made again
        PEER_RETRY_S later: PEER_RETRIES times for a release (or for none), and not for the
        file of an installation that installs nothing by itself (a relay keeps none)."""
        if not _waits_for_peer(result):
            self._peer_tries = ("", 0)
            return False
        if result.get("state") != "failed" and self._installer is not None \
                and self._installer.kind not in _install.KINDS:
            return False
        version = str((result.get("latest") or {}).get("version") or "")
        tries = self._peer_tries[1] if self._peer_tries[0] == version else 0
        self._peer_tries = (version, tries + 1)
        return tries < PEER_RETRIES

    def _drop_approval(self, installed: str = "",
                       result: Optional[dict[str, Any]] = None) -> bool:
        """An admin's approval goes when the check (`result`, else the last one) offers
        another release or none, or when the one it approves is installed (`installed`) or
        runs; whether it went (the state file is the caller's to save). A check that
        reached no source changes nothing."""
        a = self.approved()
        if a is None:
            self._data.pop("approved", None)
            return False
        r = recheck(result if result is not None else self.offered() or self.result or {})
        version = str((r.get("latest") or {}).get("version") or "")
        done = a["version"] == installed or not newer(a["version"], __version__)
        other = r.get("state") in ("current", "available", "unverified", "rejected") and \
            (version != a["version"] or r.get("state") in ("current", "rejected"))
        if not done and not other:
            return False
        del self._data["approved"]
        self.state.log(f"updates: the approval of ser2netweb {a['version']} (by {a.get('by')}) "
                       "is dropped: " + ("it is installed" if done else
                                         f"the update check offers {version} now"
                                         if r.get("state") in ("available", "unverified")
                                         else f"the update check found {r.get('state')}"))
        return True

    def _report(self, previous: dict[str, Any], result: dict[str, Any]) -> None:
        """The log line and the notification of what a check found (once per version)."""
        state, latest = result.get("state"), result.get("latest") or {}
        version = latest.get("version", "")
        texts = "; ".join(_check.problem_text(p["code"], p["args"])
                          for p in result.get("problems") or [])
        source = (result.get("source") or {}).get("kind", "")
        same = (previous.get("state"), (previous.get("latest") or {}).get("version")) == (
            state, version)
        if state in ("available", "unverified"):
            # the mode auto: what an admin has to approve
            reasons = _policy.approval_reasons(__version__, version, source, str(state),
                                               result.get("verification")) \
                if self.settings.mode == "auto" else []
            approval = ("approval needed (" + ", ".join(_policy.REASON_TEXTS.get(x, x)
                                                        for x in reasons) + ")"
                        ) if reasons else ""
            if not same:
                self.state.log(f"updates: ser2netweb {version} is available ({latest.get('kind')} "
                               f"release, from {source}; this node runs {__version__}"
                               + (f"; {approval}" if approval else "") + ")"
                               + (f": {texts}" if texts else ""))
            notified = [v for v in self._data.get("notified") or [] if isinstance(v, str)]
            # (the notifier sends the Syslog alert also with the event off: once per version)
            alerted = [v for v in self._data.get("alerted") or [] if isinstance(v, str)]
            if version not in notified and (version not in alerted or self._event_on()):
                detail = (f"{version} ({latest.get('kind')} release; this node runs "
                          f"{__version__}" + (f"; {approval}" if approval else "")
                          + f") https://github.com/{REPO}/releases/tag/v{version}"
                          + (f"\n{texts}" if texts else ""))
                notifier = getattr(self.state, "notifier", None)
                # (remembered once it is queued: with the event off it goes out at the
                # first check after it is turned on)
                if notifier is not None:
                    if notifier.emit("update_available", f"update:{version}", "", detail):
                        self._data["notified"] = (notified + [version])[-NOTIFIED_KEPT:]
                    if version not in alerted:
                        self._data["alerted"] = (alerted + [version])[-NOTIFIED_KEPT:]
        elif state == "rejected" and not same:
            self.state.log(f"WARNING: updates: ser2netweb {version} from {source} is not "
                           f"offered: {texts}")
        elif state == "failed" and previous.get("state") != "failed":
            self.state.log(f"updates: no update source answered: {texts or 'no source'}")

    def _event_on(self) -> bool:
        """Whether the notifications send update_available."""
        s = getattr(getattr(self.state, "notifier", None), "settings", None)
        return s is None or (bool(getattr(s, "enabled", True))
                             and "update_available" in (getattr(s, "events", None) or []))

    async def _save(self) -> None:
        self._data["format"] = STATE_FORMAT
        self._data.setdefault("version", __version__)
        if self._saving is None:
            self._saving = asyncio.Lock()
        async with self._saving:   # (the latest last)
            try:
                await asyncio.to_thread(save_state, self.path, dict(self._data))
                self._save_failed = False
            except OSError as e:
                if not self._save_failed:
                    self._save_failed = True
                    self.state.log(f"updates: {STATE_FILE} could not be written "
                                   f"({e.strerror or e}): after a restart the next check may "
                                   "come early")

    # ---- installing ----
    def _set(self, state: str, version: str = "", detail: str = "") -> None:
        self._install = {"state": state, "version": version, "detail": detail}

    def _working(self) -> bool:
        return self._work is not None and not self._work.done()

    def _audit(self, ip: str, action: str, detail: str, user: str = "") -> None:
        audit = getattr(self.state, "audit", None)
        if audit is not None:
            audit(ip, action, detail, user=user)

    async def refresh(self, force: bool = False, ring: bool = True) -> None:
        """Ask this installation's installer again what it can do, and read what is
        staged (off the event loop; at most every ASK_AGAIN_S unless `force`). In the
        modes notify and download, with `ring` (the pages, the REST API), the update ring
        is looked at too (_ring_look: the cluster's nodes at most every RING_POLL_S); the
        mode auto's loop does that itself."""
        if ring and self.settings.active and self.settings.mode in ("notify", "download") \
                and self.settings.ring == "main":
            try:
                await self._load()
                await self._ring_look()
            except Exception as e:  # (the ring stops no page)
                self.state.log(f"WARNING: updates: ring: {type(e).__name__}: {e}")
        now = time.monotonic()
        if not force and self._installer is not None and now - self._asked_at < ASK_AGAIN_S:
            return

        def ask() -> tuple[_install.Installer, bool, str, Any, Any, Any]:
            trusted = None
            try:
                inst = _install.installer_for(self.state)
                ok, why = inst.available()
                if inst.kind == _install.LINUX_SYSTEMD:
                    try:
                        from .install import linux

                        listed = getattr(linux, "trusted_sources", None)
                    except ImportError:   # (as installer_for: linux.py off Linux, a test's)
                        listed = None
                    trusted = [dict(s) for s in listed()] if listed is not None else None
            except Exception as e:  # (an installer's bug stops no page)
                inst, ok, why = _install.Unavailable(), False, f"{type(e).__name__}: {e}"
            data_dir = self.state.data_dir
            return (inst, bool(ok), str(why or ""), trusted, _stage.read_staged(data_dir),
                    _install.read_pending(data_dir))
        self._installer, ok, why, self._trusted, self._staged, pending = \
            await asyncio.to_thread(ask)
        self._available = (ok, why)
        self._asked_at = time.monotonic()
        self._adopt(pending)

    def _under_way(self) -> bool:
        """Whether this process has an update of its own under way (or follows one)."""
        return self._working() or bool(self._after) or self._install["state"] in UNDER_WAY

    def _adopt(self, pending: Optional[dict[str, Any]]) -> bool:
        """An update that another process handed over while this one runs
        (`ser2netweb --update`) is followed like one of its own: its outcome is waited
        for, or it waits for the restart; what runs here is noted in its pending.json when
        the command line could not (its snapshot is empty). Whether it was adopted."""
        if pending is None or pending["from"] != __version__ or self._under_way():
            return False
        if pending["installer"] in _install.RESTARTING:
            self._set("installing", pending["to"])
            self._later(self._watch(pending), "update-outcome")
        else:
            self._set("waiting-restart", pending["to"])
        self.state.log(f"updates: request {pending['id']}: an update to {pending['to']} was "
                       f"handed over by another process ({pending['installer'] or 'no '}"
                       " installer): it is followed here")
        snap = pending.get("snapshot") or {}
        if not snap.get("mappings") and not snap.get("can_buses"):
            self._later(self._fill_snapshot(pending), "update-snapshot")
        return True

    async def _fill_snapshot(self, pending: dict[str, Any]) -> None:
        """Note what runs here in the adopted pending.json (same id, the rest as it is),
        so that the new version's check of itself has it to compare with. Best effort: the
        update's lock is tried without waiting; a failure is logged once."""
        snap = _selfcheck.snapshot(self.state)
        if not snap["mappings"] and not snap["can_buses"]:
            return   # (nothing runs: nothing to add)
        data_dir = self.state.data_dir

        def write() -> bool:
            with _install.locked(data_dir):
                now = _install.read_pending(data_dir)
                if now is None or now["id"] != pending["id"] \
                        or now["snapshot"]["mappings"] or now["snapshot"]["can_buses"]:
                    return False
                _install.write_json(_install.file_path(data_dir, _install.PENDING_FILE),
                                    dict(now, snapshot=snap))
                return True
        try:
            wrote = await asyncio.to_thread(write)
        except (_install.InstallError, OSError) as e:
            if not self._snapshot_said:
                self._snapshot_said = True
                why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
                self.state.log(f"updates: request {pending['id']}: what runs here could not "
                               f"be noted in pending.json ({why}): the new version's check of "
                               "itself only sees that it starts")
            return
        if wrote:
            self._follow_sig = _signature(_install.file_path(data_dir, _install.PENDING_FILE))
            self.state.log(f"updates: request {pending['id']}: {len(snap['mappings'])} "
                           f"mapping(s) and {len(snap['can_buses'])} CAN bus(es) run here: "
                           "noted in pending.json for the new version's check of itself")

    async def _follow_loop(self) -> None:
        """The task update-follow: every FOLLOW_S, pending.json is looked at (os.stat
        only); one that is new while this process has no update of its own under way is
        read and adopted (_adopt). refresh() adopts one too."""
        path = _install.file_path(self.state.data_dir, _install.PENDING_FILE)
        while True:
            await asyncio.sleep(FOLLOW_S)
            try:
                self._note_awake()
                sig = _signature(path)
                if sig is None or sig == self._follow_sig or self._under_way():
                    continue   # (a new one is looked at once this process's own has ended)
                self._follow_sig = sig
                pending = await asyncio.to_thread(_install.read_pending, self.state.data_dir)
                if pending is not None and self._adopt(pending):
                    self.nudge()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let it die
                self.state.log(f"updates: pending.json could not be followed: "
                               f"{type(e).__name__}: {e}")

    def _note_awake(self) -> None:
        """This computer runs now; after a sleep (or a clock set ahead) it counts as started
        just now: a window that passed meanwhile was missed (policy.catch_up_from)."""
        now = self.clock()
        if self._awake_at and now - self._awake_at > AWAKE_GAP_S:
            self.started_at = now
        self._awake_at = now

    # ---- the mode auto ----
    async def _auto(self) -> Optional[float]:
        """One pass of the mode auto (the loop): note the window this pass runs in, drop
        an approval that is no longer of use, look at the update ring (_ring_look: the
        cluster's nodes when due, and again just before an install), decide
        (policy.decide), log a change once, and install when the decision says so. Returns
        when to decide again (None: at the next check or IDLE_S)."""
        s = self.settings
        if not s.active or s.mode != "auto":
            self._auto_said = ("", "", "")
            return None
        await self.refresh()
        try:
            await self._ring_look()
        except Exception as e:  # (decided by what the record says)
            self.state.log(f"WARNING: updates: ring: {type(e).__name__}: {e}")
        now = self.clock()
        auto = self._auto_data()
        cur = _policy.window_at(s.window, now)
        changed = self._drop_approval()
        # (in its last minutes nothing is installed any more: not a window it ran in)
        if cur is not None and now < cur.end - _policy.AUTO_END_MARGIN_S \
                and _number(auto.get("seen")) < cur.start:
            auto["seen"] = cur.start
            changed = True
        if changed:
            await self._save()
        d = self._decision(now)
        if d.state == "install" and s.ring == "main" and self._cluster_on():
            # (what the early ring says, asked again just before it installs)
            try:
                await self._ring_look(fresh=True)
            except Exception as e:  # (decided by what the record says)
                self.state.log(f"WARNING: updates: ring: {type(e).__name__}: {e}")
            d = self._decision(now)
        offered = self.offered()
        version = str(((offered or {}).get("latest") or {}).get("version") or "")
        if (version, d.state, d.why) != self._auto_said and d.state not in ("off", "install"):
            # (log once per version and state; a time in `why` that moved is no change)
            if self._auto_said[:2] != (version, d.state):
                self.state.log(f"updates: auto: {d.state}" + (f": {d.why}" if d.why else ""))
            self._auto_said = (version, d.state, d.why)
        if d.state != "install":
            return d.at
        approval = self.approved(version)
        by = "auto" if approval is None else f"auto (approved by {approval.get('by')})"
        key = _policy.window_key(s.window, now)
        # (an approval holds for what it was given for, whatever the download finds)
        reasons = set((approval or {}).get("reasons") or [])
        try:
            await self.install(version, by=by, ip="local", force=False,
                               approve_unverified="unverified" in reasons,
                               verified_only=not reasons - {"minor", "major"}, drop_live=True)
        except InstallRefused as e:
            if e.code == "busy":   # (retried, not counted)
                return now + _policy.AUTO_RETRY_S
            self.state.log(f"updates: auto: ser2netweb {version} was not installed: {e}; "
                           "the next maintenance window tries again")
            auto["tried"] = {"version": version, "window": key}
            await self._save()
            return None
        auto["tried"] = {"version": version, "window": key}
        await self._save()
        self._auto_said = (version, "installing", "")
        self.state.log(f"updates: auto: installing ser2netweb {version} in the maintenance "
                       f"window ({by})")
        return None

    def verified_here(self, version: str) -> tuple[bool, str]:
        """Whether `version` is the release offered and this node verified it itself
        (policy.self_verified: the check's result, else the staged release's), and why
        not."""
        offered = self.offered()
        if offered is None or offered.get("state") == "rejected" \
                or (offered.get("latest") or {}).get("version") != version:
            return False, f"ser2netweb {version} is not the release the update check offers"
        mine, why = _policy.self_verified(str((offered.get("source") or {}).get("kind") or ""),
                                          str(offered.get("state") or ""),
                                          offered.get("verification"))
        staged = self.staged()
        if not mine and staged is not None and staged["version"] == version:
            mine, _why = _policy.self_verified(
                str(staged["source"].get("kind") or ""), staged["state"],
                staged.get("verification"), str(staged.get("approved_by") or ""), staged=True)
        return mine, why

    async def approve(self, version: str, *, by: str, ip: str,
                      approve: bool = True, verified_only: bool = False) -> dict[str, Any]:
        """An admin's approval of `version` (the offered release) for the maintenance
        window, in the auto mode; `approve=False` withdraws it. Kept in update-state.json
        ("approved": one release; dropped when it is installed or another is offered) and
        the audit log (update_approve / update_unapprove); a release that could not be
        verified completely and is staged gets `by` in its staged.json. Returns the status
        (public=False). `verified_only` (a token with a scope, another cluster node): only a
        release this node verified itself - a minor or major one - is approved, never one
        that rests on a relay's vouch, was not verified or not compared with GitHub.
        Raises InstallRefused ("off", "not-auto", "not-found", "not-needed",
        "not-verified")."""
        s = self.settings
        if not s.active:
            raise InstallRefused("off", "updates are off (updates.mode): nothing is approved")
        if s.mode != "auto":
            raise InstallRefused("not-auto", "in this mode an admin installs a release with "
                                             "Install (approvals are for the mode auto)")
        await self._load()
        await self.refresh()
        data_dir = self.state.data_dir
        if not approve:
            a = self.approved(version)
            if a is not None:
                del self._data["approved"]
                await self._save()
                staged = self.staged()
                if staged is not None and staged["version"] == version \
                        and staged.get("approved_by"):
                    self._staged = await asyncio.to_thread(_stage.approve, data_dir, staged, "")
                self._audit(ip, "update_unapprove", f"{version} (approved by {a.get('by')})",
                            by)
                self.state.log(f"updates: the approval of ser2netweb {version} for the "
                               f"maintenance window was withdrawn by {by}")
                self.nudge()
            return self.status(public=False)
        offered = self.offered()
        latest = (offered or {}).get("latest") or {}
        if offered is None or offered.get("state") == "rejected" \
                or latest.get("version") != version:
            found = f"it offers {latest.get('version')}" if offered is not None and \
                offered.get("state") != "rejected" else "it offers no release"
            raise InstallRefused("not-found", f"ser2netweb {version} is not the release the "
                                              f"update check offers ({found})")
        reasons = _policy.approval_reasons(__version__, version,
                                           str((offered.get("source") or {}).get("kind") or ""),
                                           str(offered.get("state")),
                                           offered.get("verification"))
        if not reasons:
            raise InstallRefused("not-needed", f"ser2netweb {version} needs no approval: it is "
                                               "installed in the maintenance window by itself")
        if verified_only and set(reasons) - {"minor", "major"}:
            raise InstallRefused("not-verified", f"ser2netweb {version} is not verified by this "
                                 "node itself (" + ", ".join(
                                     _policy.REASON_TEXTS.get(r, r) for r in reasons
                                     if r not in ("minor", "major")) + "): only an admin of "
                                 "this node approves it")
        self._data["approved"] = {"version": version, "by": by, "at": self.clock(),
                                  "reasons": reasons}
        await self._save()
        staged = self.staged()
        if "unverified" in reasons and staged is not None and staged["version"] == version \
                and staged["state"] == _stage.UNVERIFIED:
            self._staged = await asyncio.to_thread(_stage.approve, data_dir, staged, by)
        self._audit(ip, "update_approve",
                    f"{version} ({', '.join(reasons)}; for the maintenance window)", by)
        self.state.log(f"updates: ser2netweb {version} ({', '.join(reasons)}) was approved "
                       f"for the maintenance window by {by}")
        self.nudge()
        return self.status(public=False)

    def _peer_allowed(self) -> None:
        """A cluster node may manage this node's updates (a Fleet updates page, a fleet
        rollout) only with updates.allow_peer_install. Raises InstallRefused."""
        if self.settings.allow_peer_install is not True:
            raise InstallRefused("not-allowed", "this node does not take update requests from "
                                                "other cluster nodes "
                                                "(updates.allow_peer_install is off)")
        if not self.settings.active:
            raise InstallRefused("off", "updates are off (updates.mode)")

    async def peer_check(self, *, actor: str, node: str, ip: str) -> dict[str, Any]:
        """A cluster node's Fleet updates page asks this node to check now (3.5.0): only
        with updates.allow_peer_install; at most once a minute, as Check now. Returns
        {"checked": whether the sources were asked, "state", "latest"}; the state "checking"
        when the check takes longer than that node waits: it goes on here. Raises
        InstallRefused ("not-allowed", "off")."""
        self._peer_allowed()
        who = f"{actor}@{node}"

        asked = True   # (also when a check another node asked for runs already)

        async def work() -> None:
            nonlocal asked
            out, asked = await self.check_now()
            if asked:
                self._audit(ip, "update_check", f"{out.get('state', '')} (asked by {who})", who)
        if not await self._ask_check(work):
            return {"checked": True, "state": "checking", "latest": ""}
        out = self.status(public=False)
        latest = out.get("latest") or {}
        return {"checked": asked, "state": out.get("state", ""),
                "latest": latest.get("version", "") if isinstance(latest, dict) else ""}

    async def peer_approve(self, version: str, *, approve: bool, actor: str, node: str,
                           ip: str) -> dict[str, Any]:
        """A cluster node's Fleet updates page approves `version` for this node's
        maintenance window (or withdraws that; 3.5.0): only with
        updates.allow_peer_install, otherwise as an admin's approval here (approve()).
        Raises InstallRefused ("not-allowed", "off", "not-auto", "not-found",
        "not-needed")."""
        self._peer_allowed()
        out = await self.approve(version, by=f"{actor}@{node}", ip=ip, approve=approve,
                                 verified_only=True)
        auto = (out.get("install") or {}).get("auto") or {}
        return {"state": auto.get("state", ""), "approved": bool(auto.get("approved"))}

    async def _ask_check(self, work: Callable[[], Coroutine[Any, Any, Any]]) -> bool:
        """Have `work` (a check) done for a cluster node's request, one at a time (one under
        way is waited for instead): whether it is done after PEER_CHECK_WAIT_S
        (_asked_check: its task). It goes on by itself when not, also when the node that
        asked does not wait for the answer any more."""
        task = self._asked_check
        if task is None or task.done():
            def ended(_task: asyncio.Task) -> None:
                self._asked_ended = time.monotonic()
            self._asked_ended = None
            task = self._asked_check = asyncio.create_task(work(), name="update-check-asked")
            task.add_done_callback(self._said_if_failed)
            task.add_done_callback(ended)
        await asyncio.wait({task}, timeout=PEER_CHECK_WAIT_S)
        return task.done()

    async def peer_install(self, version: str, *, actor: str, node: str, rollout: str,
                           force: bool, ip: str) -> dict[str, Any]:
        """A cluster node's request (a fleet rollout) to install `version` here: only with
        updates.allow_peer_install, only the release this node offers and verified itself,
        only on an installation that restarts by itself. Returns the install status once
        the installation has started. Raises InstallRefused ("not-allowed", "off",
        "not-found", "not-installable", "approval-needed", "busy")."""
        s = self.settings
        who = f"{actor}@{node}"
        asked = f"ser2netweb {version} for rollout {rollout} by {who}"
        if s.allow_peer_install is not True:
            raise InstallRefused("not-allowed", "this node does not install a release another "
                                                "cluster node asks for "
                                                "(updates.allow_peer_install is off)")
        if not s.active:
            raise InstallRefused("off", "updates are off (updates.mode): nothing is installed")
        await self._load()

        def offers() -> bool:
            offered = self.offered()
            return offered is not None and offered.get("state") != "rejected" and \
                ((offered.get("latest") or {}).get("version") == version)
        if not offers():
            now, running = time.monotonic(), self._asked_check
            # (the check this request was told to wait for ended without the release: a
            # slow one would be under way at each request, and the answer always "busy")
            waited = self._asked_busy and self._asked_ended is not None \
                and now - self._asked_ended < ASKED_KEPT_S
            self._asked_busy = False
            if not waited and (not self._manual_at or now - self._manual_at >= MANUAL_MIN_S
                               or (running is not None and not running.done())):
                if running is None or running.done():
                    self._manual_at = now
                if not await self._ask_check(self.check):
                    # (a coordinator asks a busy node again in a minute)
                    self._asked_busy = True
                    raise InstallRefused("busy", "its update check, which has not found "
                                                 f"ser2netweb {version} yet, runs now")
            if not offers():
                latest = ((self.offered() or {}).get("latest") or {}).get("version")
                why = ""
                if self.result.get("state") == "failed":
                    with i18n.english():
                        texts = "; ".join(_check.problem_text(p["code"], p["args"])
                                          for p in self.result.get("problems") or [])
                    why = "; its last check failed: " + (without_places(texts, self._places())
                                                         or "no source")
                raise InstallRefused("not-found", f"ser2netweb {version} is not the release "
                                                  "this node's update check offers"
                                                  + (f" (it offers {latest})" if latest else "")
                                                  + why)
        await self.refresh(force=True)
        ok, why = self._available
        if not ok or not self.installer.restarts:
            raise InstallRefused("not-installable", (why or "this installation does not "
                                 "install an update by itself") if not ok else
                                 "this installation does not restart ser2netweb by itself: "
                                 "its admin installs the update")
        failed = self.failed_before(version)
        if failed is not None:
            raise InstallRefused("not-installable", f"installing ser2netweb {version} failed "
                                 f"here before ({failed.get('reason')}): this node's admin "
                                 "installs it")
        offered = self.offered() or {}
        mine, why = _policy.self_verified(str((offered.get("source") or {}).get("kind") or ""),
                                          str(offered.get("state") or ""),
                                          offered.get("verification"))
        staged = self.staged()
        if not mine and staged is not None and staged["version"] == version:
            # (from GitHub: its download asked GitHub for the attestations again)
            mine, _why = _policy.self_verified(
                str(staged["source"].get("kind") or ""), staged["state"],
                staged.get("verification"), str(staged.get("approved_by") or ""), staged=True)
        if not mine:
            raise InstallRefused("approval-needed", f"ser2netweb {version} is not verified by "
                                                    f"this node ({why}): its admin has to "
                                                    "approve it")
        kind = classify(__version__, version)
        by = f"{who} (rollout {rollout})"
        out = await self.install(version, by=by, force=force, ip=ip, verified_only=True,
                                 drop_live=True)
        if kind in (MINOR, MAJOR):
            self._audit(ip, "update_approve",
                        f"{version} ({kind}) through rollout {rollout} by {who}", who)
        self.state.log(f"updates: installing {asked}" + (" (forced)" if force else ""))
        return out

    async def install(self, version: str, *, by: str, force: bool = False,
                      approve_unverified: bool = False, ip: str = "local",
                      verified_only: bool = False, drop_live: bool = False) -> dict[str, Any]:
        """An admin's "Install <version>": `version` must be the release the check offers.
        `by`: who asks (an account, a token's label), `ip`: from where (the audit log);
        `force`: also when it interrupts something (guards.busy); `approve_unverified`:
        the admin's approval of this version when it could not be verified completely;
        `verified_only` (an automatic install, a cluster node's request): the staged
        release must be one this node verified itself (policy.self_verified), else the
        installation ends failed and nothing is handed over. `drop_live`: live changes not
        saved as default don't hold the installation up (guards.busy): the mode auto's own,
        a fleet rollout's (an admin started it); the log says how many its restart drops.
        Returns the status once the installation has started: the download and the
        hand-over go on by themselves (install_status() says how far they are). Raises
        InstallRefused."""
        if not self.settings.active:
            raise InstallRefused("off", "updates are off (updates.mode): nothing is installed")
        if self._starting is None:
            self._starting = asyncio.Lock()
        async with self._starting:
            await self._load()
            await self.refresh(force=True)
            now_state = self._install["state"]
            if self._working() or now_state in ("downloading", "installing"):
                raise InstallRefused("busy", f"ser2netweb {self._install['version']} is being "
                                     "downloaded or installed already")
            if now_state == "waiting-restart":
                raise InstallRefused("busy", f"ser2netweb {self._install['version']} is "
                                     "installed and waits for a restart of ser2netweb")
            offered = self.offered()
            latest = (offered or {}).get("latest") or {}
            if offered is None or offered.get("state") == "rejected" \
                    or latest.get("version") != version:
                found = f"it offers {latest.get('version')}" if offered is not None and \
                    offered.get("state") != "rejected" else "it offers no release"
                raise InstallRefused("not-found", f"ser2netweb {version} is not the release "
                                     f"the update check offers ({found})")
            ok, why = self._available
            if not ok:
                raise InstallRefused("not-installable", why or "this installation does not "
                                     "install updates by itself")
            with i18n.english():
                unfit = [_check.problem_text(p["code"], p["args"])
                         for p in offered.get("problems") or [] if p["code"] == "min-from"]
            if unfit:
                raise InstallRefused("not-installable", unfit[0])
            if offered.get("state") == "unverified" and not approve_unverified:
                raise InstallRefused("approval-needed", f"ser2netweb {version} could not be "
                                     "verified completely: an admin has to approve this "
                                     "version (approve_unverified)")
            pending = await asyncio.to_thread(_install.read_pending, self.state.data_dir)
            if pending is not None and not _install.stale(pending):
                raise InstallRefused("busy", f"an update to {pending['to']} is under way")
            interrupts = _guards.busy(self.state, live=not drop_live)
            if interrupts and not force:
                raise InstallRefused("busy", "installing now would interrupt what runs: "
                                     + " ".join(interrupts), busy=interrupts)
            if drop_live and (dropped := _guards.live_count(self.state)):
                self.state.log(f"updates: installing ser2netweb {version} ({by}): {dropped} "
                               "live change(s) not saved as default are dropped by its "
                               "restart")
            self._set("downloading", version)
            self._progress = (0, 0)
            self._work = asyncio.create_task(
                self._install_now(version, by, ip, approve_unverified, bool(interrupts),
                                  verified_only),
                name="update-install")
            return self.install_status(public=False)

    async def wait_installing(self) -> None:
        """Wait for the download and hand-over that install() or a check started (tests,
        the command line)."""
        work = self._work
        if work is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await work

    async def _stage(self, version: str) -> dict[str, Any]:
        """Download and verify `version` (stage.stage, with the lock of the data folder
        held); what its check found is kept as any check's. Raises StageError,
        InstallError."""
        if self._check_lock is None:
            self._check_lock = asyncio.Lock()
        data_dir = self.state.data_dir
        log = self.state.log
        peers = self._peers()
        loop = asyncio.get_running_loop()
        asked: asyncio.Future = loop.create_future()   # the check's result, once it is there

        def answered(result: dict[str, Any]) -> None:
            if not asked.done():
                asked.set_result(result)

        def checked(result: dict[str, Any]) -> None:   # (in the thread)
            loop.call_soon_threadsafe(answered, result)

        def progress(done: int, total: int) -> None:
            if self._stopping:   # (ends the download: a stop does not wait for it)
                raise _stage.StageError("io", "ser2netweb is stopping")
            self._progress = (done, total)

        def work(cache: Cache) -> tuple[dict[str, Any], dict[str, Any]]:
            with _install.locked(data_dir):
                return _stage.stage(data_dir, self.settings, __version__, self.asset_key(),
                                    cache, version=version, api=self.api, site=self.site,
                                    progress=progress, say=lambda line: log(f"updates: {line}"),
                                    peers=peers, checked=checked)
        # (the lock keeps two checks apart, not a check and this download)
        task: Optional[asyncio.Task] = None
        try:
            async with self._check_lock:
                cache = cache_from(self._data)
                with i18n.english():
                    task = asyncio.create_task(asyncio.to_thread(work, cache))
                await asyncio.wait({task, asked}, return_when=asyncio.FIRST_COMPLETED)
                if asked.done():
                    await self._took(asked.result(), cache)
                elif isinstance(e := task.exception(), _stage.StageError) \
                        and e.result is not None:   # (what the sources said counts)
                    await self._took(e.result, cache)
            staged, _result = await task
        except BaseException:
            if task is not None:
                task.cancel()
            raise
        self._staged = staged
        return staged

    async def _staged_for(self, version: str, mine: bool = False) -> dict[str, Any]:
        """The staged release of `version`: the one that is there when it was verified
        completely (`mine`: by this node itself, policy.self_verified), else staged now.
        Raises StageError, InstallError."""
        have = await asyncio.to_thread(_stage.read_staged, self.state.data_dir)
        if have is not None and (have["version"] != version or not self._fits(have)):
            have = None   # (another release's, or staged by the settings before)
        if have is not None and have["state"] == _stage.AVAILABLE \
                and (not mine or _self_verified(have)[0]):
            self._staged = have
            return have
        try:
            return await self._stage(version)
        except _stage.StageError as e:
            # no source answers now: what was staged of this version before stays
            if e.code == "failed" and have is not None:
                self._staged = have
                return have
            raise

    def _hand_over(self, staged: dict[str, Any], kind: str, by: str,
                   snapshot: dict[str, list[str]]) -> dict[str, Any]:
        """Blocking: with the data folder's lock, check the staged file once more and
        write pending.json and request.json. A staged file that is not the one verified is
        removed: the next try fetches it again. Raises StageError, InstallError, OSError."""
        data_dir = self.state.data_dir
        with _install.locked(data_dir):
            pending = _install.read_pending(data_dir)
            if pending is not None and not _install.stale(pending):
                raise _install.InstallError(f"an update to {pending['to']} is under way")
            try:
                _stage.verify_staged(data_dir, staged)
            except _stage.StageError:
                _stage.remove_staged(data_dir)
                self._staged, self._download_tried = None, ("", None)
                self._fetch_at = time.monotonic()
                raise
            return _install.hand_over(
                data_dir, staged, kind, by, running=__version__,
                service=str(getattr(self.state, "service_name", "") or ""), snapshot=snapshot)

    def _backup(self) -> str:
        """Blocking: keep config.json in backups/ before another version takes over."""
        store = getattr(self.state, "store", None)
        keep = getattr(store, "backup_current", None)
        # (a copy only when config.json is no backup yet: an edit made outside ser2netweb)
        return str(keep(author={"user": "", "via": "file", "ip": "",
                                "what": "kept before an update"}) or "") if keep is not None else ""

    async def _install_now(self, version: str, by: str, ip: str, approve: bool,
                           forced: bool, verified_only: bool = False) -> None:
        """The work of install(): stage, the approval (or, `verified_only`, this node's
        own verification), the backup, the hand-over."""
        log, data_dir = self.state.log, self.state.data_dir
        try:
            staged = await self._staged_for(version, mine=verified_only)
            if verified_only:
                mine, why = _self_verified(staged)
                if not mine:
                    raise _stage.StageError(
                        "unverified", f"not verified by this node ({why}): an admin has to "
                                      f"approve ser2netweb {version}")
            if staged["state"] == _stage.UNVERIFIED:
                if not approve:
                    raise _stage.StageError(
                        "unverified", f"ser2netweb {version} could not be verified "
                        "completely: an admin has to approve this version")
                staged = await asyncio.to_thread(_stage.approve, data_dir, staged, by)
                self._staged = staged
                how = ", ".join(f"{k} {v}" for k, v in
                                sorted((staged.get("verification") or {}).items()))
                log(f"updates: ser2netweb {version} from {staged['source'].get('kind')} is "
                    f"not verified completely ({how}); installing it was approved by {by}")
                self._audit(ip, "update_approve", f"{version} from "
                            f"{staged['source'].get('kind')}, not verified ({how})", by)
            installer = self.installer
            backup = await asyncio.to_thread(self._backup)
            if backup:
                log(f"updates: config.json is kept as backups/{backup} before the update")
            snapshot = _selfcheck.snapshot(self.state)
            request = await asyncio.to_thread(self._hand_over, staged, installer.kind, by,
                                              snapshot)
        except Exception as e:  # StageError, InstallError, OSError; a bug must not leave
            # the state at "downloading" for good
            why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
            if not isinstance(e, (_stage.StageError, _install.InstallError, OSError)):
                why = f"{type(e).__name__}: {e}"
            self._set("failed", version, why)
            log(f"updates: ser2netweb {version} was not installed: {why}")
            if self._fetch_at is not None:   # (its file is fetched again)
                self.nudge()
            return
        pending = {"id": request["id"], "from": request["from"], "to": version,
                   "installer": installer.kind, "started_at": request["requested_at"],
                   "snapshot": snapshot}
        self._audit(ip, "update_install", f"{__version__} → {version} ({installer.kind}, "
                    f"request {request['id']}{', forced' if forced else ''})", by)
        log(f"updates: request {request['id']}: installing ser2netweb {version} over "
            f"{__version__} ({installer.kind}), asked for by {by}; {len(snapshot['mappings'])} "
            f"mapping(s) and {len(snapshot['can_buses'])} CAN bus(es) run")
        self._set("installing", version)
        try:
            await asyncio.to_thread(_install.to_its_end, installer.begin, data_dir, request)
        except Exception as e:  # InstallError, or an installer's bug: nothing was handed over
            await self._ended(pending, _install.FAILED, str(e) or type(e).__name__)
            return
        finally:
            for line in getattr(installer, "notes", None) or []:   # (pip: the way back)
                warn = line.startswith("WARNING: ")
                log(f"{'WARNING: ' if warn else ''}updates: request {request['id']}: "
                    f"{line[len('WARNING: '):] if warn else line}")
        if installer.restarts:
            log(f"updates: request {request['id']}: handed over to the installer, which "
                "restarts ser2netweb")
            self._later(self._watch(pending), "update-outcome")
        else:
            self._set("waiting-restart", version)
            log(f"updates: request {request['id']}: ser2netweb {version} is in place; restart "
                "ser2netweb to finish (the new version checks itself at its start)")

    def _download_found(self) -> None:
        """The modes download and auto: fetch and verify the release the check found, by
        itself; once for what a check found (the next check tries again), not a release
        whose installation failed before, and not where the installation can't install
        it anyway. Raises RuntimeError without a running event loop."""
        if self.settings.mode not in DOWNLOAD_MODES or self._working() \
                or self._install["state"] in ("downloading", "installing", "waiting-restart"):
            return
        offered = self.offered()
        version = ((offered or {}).get("latest") or {}).get("version")
        if offered is None or offered.get("state") != "available" or not version \
                or self.failed_before(version) is not None:
            return
        tried = (str(version), offered.get("checked_at"))
        staged = self.staged()
        # (the mode auto installs by itself only what this node verified itself: a staged
        # release it did not is fetched again, once for what a check found)
        if tried == self._download_tried or (
                staged is not None and staged["version"] == version
                and staged["state"] == _stage.AVAILABLE and self._fits(staged)
                and (self.settings.mode != "auto" or _self_verified(staged)[0])):
            return
        self._work = asyncio.create_task(self._download(version), name="update-download")
        self._download_tried = tried

    async def _download(self, version: str) -> None:
        await self.refresh(ring=False)
        if not self._available[0]:
            return   # (the command for this kind of installation stays)
        pending = await asyncio.to_thread(_install.read_pending, self.state.data_dir)
        if pending is not None:
            return
        self._set("downloading", version)
        self._progress = (0, 0)
        try:
            await self._stage(version)
        except Exception as e:  # StageError, InstallError; a bug must not leave it there
            why = str(e) if isinstance(e, (_stage.StageError, _install.InstallError)) \
                else f"{type(e).__name__}: {e}"
            self._set("idle", version, why)   # (idle, with why its download did not work)
            if self._download_said != (version, why):
                self._download_said = (version, why)
                self.state.log(f"updates: ser2netweb {version} could not be downloaded: {why}")
            return
        finally:
            # (staging asked the sources itself: that check's release was tried too; not
            # what another check found meanwhile, which the loop looks at now)
            if self._fetch_at is None:
                self._download_tried = (version, (self.offered() or self.result
                                                  or {}).get("checked_at"))
            else:
                self.nudge()
        self._set("idle")   # (staged: install_status() says so)
        self.state.log(f"updates: ser2netweb {version} is downloaded and verified: install "
                       "it in Settings → Updates" + (" (the mode auto decides now whether "
                                                    "it installs it by itself)"
                                                    if self.settings.mode == "auto" else ""))
        self.nudge()

    # ---- the cluster relay (relay.py) ----
    def _relays(self) -> bool:
        """Whether this node relays releases to its cluster peers now."""
        cluster = getattr(self.state, "cluster", None)
        s = self.settings
        return cluster is not None and s.active and s.mode in DOWNLOAD_MODES and \
            bool(cluster.cluster.active)

    def _relay_found(self, every: float = _relay.RELAY_EVERY_S) -> None:
        """Start a pass of the relay, unless one runs or the last one began less than
        `every` seconds ago; where this node relays nothing, only when there is something
        to remove. Raises RuntimeError without a running event loop."""
        if self._relaying is not None and not self._relaying.done():
            return
        if not self._relays():
            if not os.path.isdir(_relay.relay_root(self.state.data_dir)):
                return
        elif self._relay_at is not None and time.monotonic() - self._relay_at < every:
            return
        self._relay_at = time.monotonic()
        self._relaying = asyncio.create_task(self._relay(), name="update-relay")

    def relay_asked(self) -> None:
        """A cluster node asked what this one relays: the files its peers need are looked
        at again soon (at most every RELAY_ASKED_S)."""
        with contextlib.suppress(RuntimeError):
            self._relay_found(_relay.RELAY_ASKED_S)

    async def wait_relaying(self) -> None:
        """Wait for the relay's pass under way (tests)."""
        task = self._relaying
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _say_once(self, line: str) -> None:
        if line not in self._relay_said:
            if len(self._relay_said) >= SAID_KEPT:
                self._relay_said.clear()
            self._relay_said.add(line)
            self.state.log(line)

    def _relay_kept(self) -> Optional[tuple[Any, _check.Found, dict[str, Any], float]]:
        """Blocking: the release relayed before (a run before this one, or a check that
        found nothing newer since: this node runs it already), as the relay goes on with
        it: from the source it came from, while that is still one of the sources."""
        k = _relay.kept(self.state.data_dir)
        if k is None:
            return None
        where = (k.relay["source"]["kind"], k.relay["source"]["where"])
        source = next((s for s in self.settings.sources if (s.kind, s.where()) == where), None)
        if source is None:
            return None
        found = _check.Found(k.manifest, parse_sums(k.raw_sums),
                             raw_manifest=k.raw_manifest, raw_sums=k.raw_sums)
        vouch = k.relay["vouch"]
        verification = {"attested": {"attestation": "ok"},
                        "match": {"github": "match"}}.get(vouch["github"], {})
        return source, found, verification, float(vouch["at"])

    async def _relay(self) -> None:
        """One pass of the relay: keep the files the cluster's peers need of the release
        this node verified (relay.keep), or remove what is relayed when this node relays
        nothing."""
        data_dir = self.state.data_dir
        if not self._relays():
            await asyncio.to_thread(_relay.remove_all, data_dir)
            return
        work = self._work
        if work is not None and not work.done():   # (this node's own download first)
            await asyncio.wait([work])
        what = self._relay_from or await asyncio.to_thread(self._relay_kept)
        if what is None:
            return
        source, found, verification, at = what
        version = found.manifest.version
        need = await _relay.wanted(self.state.cluster, version)
        own = self._staged
        local = {own["asset"]["name"]: _stage.staged_file(data_dir, own)} \
            if own is not None and own.get("version") == version else {}
        skip = self._relay_skip.setdefault(version, set())
        said: list[str] = []
        cache = cache_from(self._data)
        limited = cache.retry_at
        try:   # (without the checks' lock: this may download for minutes)
            await asyncio.to_thread(
                _relay.keep, data_dir, source, found, verification, need, cache, at=at,
                local=local, api=self.api, site=self.site, say=said.append, skip=skip,
                stop=lambda: self._stopping)
        except _relay.Stopped:   # (a stop does not wait for it: the next start goes on)
            return
        except (_relay.RelayError, OSError, ValueError) as e:
            why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
            said.append(f"ser2netweb {version} is not relayed to other cluster nodes: "
                        f"{why}")
        # (GitHub's cache is the checks' too: only what was learned here goes into it)
        now = cache_from(self._data)
        now.attested.update(cache.attested)
        if cache.retry_at != limited:
            now.retry_at = cache.retry_at
        self._data.update(cache_to(now))
        await self._save()
        for line in said:
            self._say_once(f"updates: relay: {line}")

    # ---- after a hand-over, after a restart ----
    async def _resume(self) -> None:
        """At the start: an update that is under way (pending.json), whatever the mode."""
        data_dir = self.state.data_dir
        pending = await asyncio.to_thread(_install.read_pending, data_dir)
        self._pending = pending
        if pending is None:
            await asyncio.to_thread(self._tidy)
            return
        if pending["to"] == __version__:
            self._set("installing", __version__)
            self._later(self._check_itself(pending), "update-self-check")
        elif pending["from"] == __version__:
            self._set("installing", pending["to"])
            self._later(self._watch(pending), "update-outcome")
        else:
            self.state.log(f"updates: request {pending['id']}: an update from "
                           f"{pending['from']} to {pending['to']} was under way, but "
                           f"{__version__} runs: its files are removed")
            await asyncio.to_thread(self._clean, "")

    def _clean(self, keep_staged: str) -> None:
        """Blocking: remove an ended update's files and what was staged (but the version
        `keep_staged`)."""
        _install.clean_up(self.state.data_dir)
        _stage.remove_staged(self.state.data_dir, keep=keep_staged)

    def _tidy(self) -> None:
        """Blocking, at a start without an update under way: remove what an update before
        could not (the staged exe a Windows installer still ran from) and what is of no
        use any more (a staged release that is not newer than this version)."""
        data_dir = self.state.data_dir
        if not os.path.isdir(os.path.join(_install.updates_dir(data_dir), _install.STAGED_DIR)):
            return   # (nothing was ever staged here: nothing is touched, or made)
        try:
            with _install.locked(data_dir):
                staged = _stage.read_staged(data_dir)
                keep = staged["version"] if staged is not None and newer(
                    staged["version"], __version__) else ""
                _stage.remove_staged(data_dir, keep=keep)
                if _install.read_pending(data_dir) is None:
                    for name in (_install.RESULT_FILE, _install.OUTCOME_FILE):
                        _install.remove(_install.file_path(data_dir, name))
        except _install.InstallError:
            pass   # (another process prepares an update right now: these are its files)

    async def _remember(self, pending: dict[str, Any], state: str, detail: str,
                        retry: bool = False) -> None:
        """Keep an installation's outcome in the state file ("last"; a failed one's
        version in "failed", but not one that may work later: `retry`)."""
        await self._load()
        now = time.time()
        if not retry:
            failed = [f for f in self._data.get("failed") or []
                      if isinstance(f, dict) and f.get("version") != pending["to"]]
            if state != _install.INSTALLED:
                failed.append({"version": pending["to"], "at": now, "reason": detail})
            self._data["failed"] = failed[-FAILED_KEPT:]
        self._data["last"] = {"id": pending["id"], "from": pending["from"],
                              "to": pending["to"], "state": state, "detail": detail,
                              "at": now, **({"retry": True} if retry else {})}
        if state == _install.INSTALLED:
            self._drop_approval(installed=pending["to"])
        await self._save()

    async def _check_itself(self, pending: dict[str, Any]) -> None:
        """The new version, at its first start: check itself, write result.json, report,
        and remove the update's files once its installer has read the result."""
        data_dir, log = self.state.data_dir, self.state.log
        log(f"updates: request {pending['id']}: {__version__} runs for the first time after "
            f"an update from {pending['from']} and checks itself")
        try:
            problems = await _selfcheck.check(self.state, pending)
        except Exception as e:  # (a version that can't check itself does not run as before)
            problems = [f"the check of itself failed ({type(e).__name__}: {e})"]
        try:
            await asyncio.to_thread(_selfcheck.write_result, data_dir, pending, problems)
        except OSError as e:
            log(f"WARNING: updates: request {pending['id']}: result.json could not be written "
                f"({e.strerror or e}): the installer will take the update for failed")
        await self._load()
        last = self.last() or {}
        state = _install.FAILED if problems else _install.INSTALLED
        if last.get("id") == pending["id"] and last.get("state") == state:
            # (checked again for the same update: root's updater, stopped before it said
            # how it ended, asked for it: reported once)
            log(f"updates: request {pending['id']}: checked again, as before: {state}")
            self._set(state, __version__, "; ".join(problems))
        elif problems and pending["installer"] == _install.PIP:
            await self._pip_back(pending, f"{__version__} does not run as {pending['from']} "
                                          f"did: {'; '.join(problems)}", clean=False)
        elif problems:
            why = "; ".join(problems)
            _selfcheck.report_failed(self.state, pending, _install.FAILED,
                                     f"{__version__} does not run as {pending['from']} did: "
                                     f"{why}")
            self._set("failed", __version__, why)
            await self._remember(pending, _install.FAILED, why)
        else:
            _selfcheck.report_installed(self.state, pending)
            self._set("installed", __version__)
            await self._remember(pending, _install.INSTALLED, "")
        if pending["installer"] in _install.RESTARTING:
            # its installer waits for the result and then says how it ended
            end = time.monotonic() + _install.HEALTH_TIMEOUT_S + 30.0
            while time.monotonic() < end:
                outcome = await asyncio.to_thread(_install.read_outcome, data_dir, pending["id"])
                if outcome is not None:
                    log(f"updates: request {pending['id']}: the installer reports "
                        f"{outcome['state']}"
                        + (f" ({outcome.get('detail')})" if outcome.get("detail") else ""))
                    break
                await asyncio.sleep(WATCH_S)
        await asyncio.to_thread(self._clean, "")
        self._staged = None

    def _started(self, pending: dict[str, Any]) -> int:
        """Blocking, at a start of the new version of a pip update: how many starts of it
        before this one did not finish its check of itself (pending.json's "starts"); this
        one is counted there too (best effort)."""
        starts = pending.get("starts")
        before = starts if isinstance(starts, int) and not isinstance(starts, bool) \
            and starts >= 0 else 0
        try:
            _install.write_json(_install.file_path(self.state.data_dir, _install.PENDING_FILE),
                                dict(pending, starts=before + 1))
        except OSError as e:
            self.state.log(f"updates: request {pending['id']}: this start could not be counted "
                           f"in pending.json ({e.strerror or e})")
        return before

    async def _pip_back(self, pending: dict[str, Any], why: str, clean: bool = True) -> None:
        """A pip update whose new version does not run as the one before did: the version
        before, kept when the update was handed over, is installed again (pip.roll_back);
        it runs from the next restart of ser2netweb. Reported, remembered (the new version
        is not installed by itself again) and, with `clean`, the update's files removed."""
        data_dir, log = self.state.data_dir, self.state.log
        before = pending["from"]
        log(f"updates: request {pending['id']}: {why}: {before} is installed again, from the "
            "copy kept when the update was handed over")

        def back() -> str:
            inst = _install.installer_for(self.state)
            roll_back = getattr(inst, "roll_back", None)
            if not callable(roll_back):
                raise _install.InstallError("this is not the pip installation it was")
            return str(roll_back(data_dir, pending))
        try:
            await asyncio.to_thread(_install.to_its_end, back)
        except Exception as e:  # InstallError, or a bug: what to do by hand is said
            said = str(e) if isinstance(e, _install.InstallError) else \
                f"{type(e).__name__}: {e}"
            detail = (f"{why}; and {before} could not be installed again ({said}): by hand, "
                      f"{_pip.back_command(data_dir, before)}, then restart ser2netweb")
            _selfcheck.report_failed(self.state, pending, _install.FAILED, detail)
            self._set("failed", pending["to"], detail)
            await self._remember(pending, _install.FAILED, detail)
        else:
            detail = f"{why}; {before} is installed again: restart ser2netweb to run it"
            _selfcheck.report_failed(self.state, pending, _install.ROLLED_BACK, detail)
            self._set(_install.ROLLED_BACK, pending["to"], detail)
            await self._remember(pending, _install.ROLLED_BACK, detail)
        if clean:
            await asyncio.to_thread(self._clean, "")
            self._staged = None

    async def _watch(self, pending: dict[str, Any]) -> None:
        """The version an update was to replace: wait for what became of it."""
        while True:
            verdict = await asyncio.to_thread(_selfcheck.ended, self.state.data_dir, pending)
            if verdict is not None:
                break
            await asyncio.sleep(WATCH_S)
        await self._ended(pending, *verdict)

    async def _ended(self, pending: dict[str, Any], outcome: str, why: str) -> None:
        """An installation that did not work: report it (unless the new version did so
        itself), remember its version, remove its files."""
        result = await asyncio.to_thread(_install.read_result, self.state.data_dir,
                                         pending["id"])
        said = await asyncio.to_thread(_install.read_outcome, self.state.data_dir,
                                       pending["id"])
        # (root's updater could not ask its sources now: nothing changed, and the next
        # maintenance window or a rollout may try again)
        retry = outcome == _install.FAILED and said is not None \
            and said["state"] == _install.FAILED and said.get("retry") is True
        told = result is not None and result["ok"] is False
        try:
            _selfcheck.report_failed(self.state, pending, outcome, why, notify=not told)
            await self._remember(pending, outcome, why, retry)
            await asyncio.to_thread(self._clean, "")
        finally:   # (what became of it is shown even when tidying up failed)
            self._staged = None
            self._set(outcome, pending["to"], why)
