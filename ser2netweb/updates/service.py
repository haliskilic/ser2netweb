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
  rolled-back      the installer put the version before back

An instance that finds pending.json at its start deals with it, whatever the mode
(selfcheck.py): the new version checks itself and writes result.json; the old one waits for
the installer's outcome. A version whose installation failed is kept in the state file
("failed") and never downloaded by itself again; an admin may still install it. The last
installation's outcome is kept too ("last").

The cluster relay (relay.py): in the modes download and auto, with the LAN cluster on, a
check that found a verified release from GitHub, a folder or a web server keeps the files
of it the other nodes need (they say which in /api/cluster/local: summary()), once the
check is done and again every RELAY_EVERY_S while it runs (or soon when a node asks for
the release), for /api/cluster/update. Another mode, or the cluster off: nothing is kept.
A node whose `peer` source answered without its file (or that relays nothing yet) checks
again PEER_RETRY_S later.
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
from collections.abc import Iterable
from typing import Any, Optional

from .. import __version__, i18n
from . import REPO
from . import check as _check
from . import guards as _guards
from . import howto as _howto
from . import install as _install
from . import relay as _relay
from . import selfcheck as _selfcheck
from . import stage as _stage
from .check import Cache
from .manifest import parse_sums
from .version import classify, newer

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
SAID_KEPT = 100          # the relay's log lines remembered (each is said once)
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


def cache_from(data: dict[str, Any]) -> Cache:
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
                 retry_at=_number(g.get("retry_at")))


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
    return result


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
        out: dict[str, Any] = {"mode": s.mode, "current": __version__, "state": "off"}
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
        """The newer release to show (available, unverified or rejected), else None."""
        if not self.settings.active or not self.result:
            return None
        r = recheck(self.result)
        return r if r.get("state") in ("available", "unverified", "rejected") else None

    def summary(self) -> dict[str, Any]:
        """What other cluster nodes are told (/api/cluster/local): the mode, the state, the
        version found; the manifest's key of this installation's file ("asset") and the
        kind of its installer ("installer", "" for one that installs nothing by itself),
        which a node that relays releases keeps a file for. Nothing about the sources."""
        s = self.settings
        if not s.active:
            return {"mode": s.mode, "state": "off"}
        r = recheck(self.result) if self.result else {}
        latest = r.get("latest") or {}
        inst = self.installer
        last = self.last()
        # (phase 3, for a fleet rollout: placeholders until the auto lane fills them in)
        return {"mode": s.mode, "state": r.get("state", "pending"),
                "latest": latest.get("version", ""), "kind": latest.get("kind") or "",
                "checked_at": r.get("checked_at"), "asset": self.asset_key() or "",
                "installer": inst.kind, "restarts": bool(inst.restarts),
                "install": self._install.get("state", "idle"), "auto": "",
                "approval": False,
                "last": {k: last.get(k) for k in ("id", "to", "state", "at")}
                if last is not None else None,
                "peer_install": False}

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
                     "at": last.get("at")} if last is not None else None}

    # ---- running ----
    async def start(self) -> None:
        self._wake = asyncio.Event()
        self._check_lock = asyncio.Lock()
        await self._resume()   # (an update under way, whatever the mode)
        self._task = asyncio.create_task(self._loop(), name="update-check")

    async def stop(self) -> None:
        self._stopping = True
        tasks = [t for t in (self._task, self._work, self._relaying, *self._after)
                 if t is not None]
        self._task = self._work = self._relaying = None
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
        """Settings -> Updates was saved, or config.json reloaded: look again now."""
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
        before = self._data.get("version")
        # (an update this node installed itself is reported by its check of itself)
        own = self._pending is not None and self._pending.get("to") == __version__
        if isinstance(before, str) and newer(__version__, before) and not own:
            self.state.log(f"updates: this node was updated from {before} to {__version__}")
            notifier = getattr(self.state, "notifier", None)
            if notifier is not None:
                notifier.emit("update_installed", f"update:{__version__}", "",
                              f"{before} → {__version__}")
        if before != __version__:
            self._data["version"] = __version__
            await self._save()
        now = time.time()
        planned = _number(self._data.get("next_at"))
        self.next_at = max(planned, now + self._rng.uniform(*FIRST_DELAY_S))

    def _plan(self, now: float, last_check: Any = None) -> None:
        """The next scheduled check: check_every_h (plus jitter) after the last one (or
        `last_check`), not before GitHub's rate limit ends when GitHub is the only source."""
        interval = self.settings.check_every_h * 3600.0
        if last_check is None:
            last_check = (self.result or {}).get("checked_at")
        last = _number(last_check) or now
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
                    await self.refresh()
                self._relay_found()
                now = time.time()
                if self.next_at is None:
                    self._plan(now)
                due = self.next_at if self.next_at is not None else now
                if now < due:
                    woke = await self._sleep(min(due - now, IDLE_S))
                    if woke and self.settings.active and self.result:
                        self._plan(time.time())  # (check_every_h may have changed)
                        self._data["next_at"] = self.next_at
                        await self._save()
                    continue
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let the loop die
                self.state.log(f"updates: check failed: {type(e).__name__}: {e}")
                self.next_at = time.time() + self.settings.check_every_h * 3600.0

    async def _sleep(self, seconds: float) -> bool:
        """Sleep, or less when the settings change; whether they did. (Asked of the event
        itself after the wait: a change that comes in together with the timeout is one too,
        and must not stay set for the sleep after it.)"""
        if self._wake is None:
            self._wake = asyncio.Event()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(seconds, 0.0))
        except asyncio.TimeoutError:
            pass
        woke = self._wake.is_set()
        self._wake.clear()
        return woke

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
                result = await asyncio.to_thread(_check.run_check, settings, __version__, key,
                                                 cache, api=self.api, site=self.site,
                                                 keep=kept, peers=self._peers())
            except Exception as e:  # a bug: said, and the next check comes as planned
                result = {"state": "failed", "checked_at": time.time(), "source": None,
                          "latest": None, "verification": {}, "sources": [],
                          "problems": [{"code": "source-failed",
                                        "args": ["ser2netweb", f"{type(e).__name__}: {e}"]}]}
            await self._took(result, cache)
            await self._found(result, kept.get("source"), kept.get("found"))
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
        previous = self.result
        self._data.update(cache_to(cache))
        self._data["result"] = result
        self._plan(time.time(), result.get("checked_at"))
        if _waits_for_peer(result) and self.next_at is not None:
            self.next_at = min(self.next_at, time.time() + PEER_RETRY_S)
        self._data["next_at"] = self.next_at
        self._report(previous, result)
        await self._save()
        self.result = result   # (shown once it is kept)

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
            if not same:
                self.state.log(f"updates: ser2netweb {version} is available ({latest.get('kind')} "
                               f"release, from {source}; this node runs {__version__})"
                               + (f": {texts}" if texts else ""))
            notified = [v for v in self._data.get("notified") or [] if isinstance(v, str)]
            if version not in notified:
                detail = (f"{version} ({latest.get('kind')} release; this node runs "
                          f"{__version__}) https://github.com/{REPO}/releases/tag/v{version}"
                          + (f"\n{texts}" if texts else ""))
                notifier = getattr(self.state, "notifier", None)
                # (remembered once it is queued: with the event off it goes out at the
                # first check after it is turned on)
                if notifier is not None and notifier.emit("update_available",
                                                          f"update:{version}", "", detail):
                    self._data["notified"] = (notified + [version])[-NOTIFIED_KEPT:]
        elif state == "rejected" and not same:
            self.state.log(f"WARNING: updates: ser2netweb {version} from {source} is not "
                           f"offered: {texts}")
        elif state == "failed" and previous.get("state") != "failed":
            self.state.log(f"updates: no update source answered: {texts or 'no source'}")

    async def _save(self) -> None:
        self._data["format"] = STATE_FORMAT
        self._data.setdefault("version", __version__)
        try:
            await asyncio.to_thread(save_state, self.path, dict(self._data))
            self._save_failed = False
        except OSError as e:
            if not self._save_failed:
                self._save_failed = True
                self.state.log(f"updates: {STATE_FILE} could not be written ({e.strerror or e}): "
                               "after a restart the next check may come early")

    # ---- installing ----
    def _set(self, state: str, version: str = "", detail: str = "") -> None:
        self._install = {"state": state, "version": version, "detail": detail}

    def _working(self) -> bool:
        return self._work is not None and not self._work.done()

    def _audit(self, ip: str, action: str, detail: str, user: str = "") -> None:
        audit = getattr(self.state, "audit", None)
        if audit is not None:
            audit(ip, action, detail, user=user)

    async def refresh(self, force: bool = False) -> None:
        """Ask this installation's installer again what it can do, and read what is
        staged (off the event loop; at most every ASK_AGAIN_S unless `force`)."""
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

    def _adopt(self, pending: Optional[dict[str, Any]]) -> None:
        """An update that another process handed over while this one runs
        (`ser2netweb --update`) is followed like one of its own: its outcome is waited
        for, or it waits for the restart."""
        if pending is None or pending["from"] != __version__ or self._working() \
                or self._after or self._install["state"] in (
                    "downloading", "installing", "waiting-restart"):
            return
        if pending["installer"] in _install.RESTARTING:
            self._set("installing", pending["to"])
            self._later(self._watch(pending), "update-outcome")
        else:
            self._set("waiting-restart", pending["to"])

    def approve(self, version: str, *, by: str, ip: str,
                approve: bool = True) -> dict[str, Any]:
        """An admin's approval of `version` (the offered release) for the maintenance
        window, in the auto mode; `approve=False` withdraws it. Returns the status
        (public=False). Raises InstallRefused ("off", "not-auto", "not-found",
        "not-needed")."""
        raise InstallRefused("not-installable", "not implemented")

    async def peer_install(self, version: str, *, actor: str, node: str, rollout: str,
                           force: bool, ip: str) -> dict[str, Any]:
        """A cluster node's request (a fleet rollout) to install `version` here: only with
        updates.allow_peer_install, only the release this node offers and verified itself,
        only on an installation that restarts by itself. Returns the status once the
        installation has started. Raises InstallRefused ("not-allowed", "off",
        "not-found", "not-installable", "approval-needed", "busy")."""
        raise InstallRefused("not-installable", "not implemented")

    async def install(self, version: str, *, by: str, force: bool = False,
                      approve_unverified: bool = False, ip: str = "local") -> dict[str, Any]:
        """An admin's "Install <version>": `version` must be the release the check offers.
        `by`: who asks (an account, a token's label), `ip`: from where (the audit log);
        `force`: also when it interrupts something (guards.busy); `approve_unverified`:
        the admin's approval of this version when it could not be verified completely.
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
            interrupts = _guards.busy(self.state)
            if interrupts and not force:
                raise InstallRefused("busy", "installing now would interrupt what runs: "
                                     + " ".join(interrupts), busy=interrupts)
            self._set("downloading", version)
            self._progress = (0, 0)
            self._work = asyncio.create_task(
                self._install_now(version, by, ip, approve_unverified, bool(interrupts)),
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
        cache = cache_from(self._data)
        log = self.state.log
        peers = self._peers()

        def progress(done: int, total: int) -> None:
            if self._stopping:   # (ends the download: a stop does not wait for it)
                raise _stage.StageError("io", "ser2netweb is stopping")
            self._progress = (done, total)

        def work() -> tuple[dict[str, Any], dict[str, Any]]:
            with _install.locked(data_dir):
                return _stage.stage(data_dir, self.settings, __version__, self.asset_key(),
                                    cache, version=version, api=self.api, site=self.site,
                                    progress=progress, say=lambda line: log(f"updates: {line}"),
                                    peers=peers)
        async with self._check_lock:
            try:
                staged, result = await asyncio.to_thread(work)
            except _stage.StageError as e:
                if e.result is not None:   # (the sources were asked: what they said counts)
                    await self._took(e.result, cache)
                raise
            await self._took(result, cache)
        self._staged = staged
        return staged

    async def _staged_for(self, version: str) -> dict[str, Any]:
        """The staged release of `version`: the one that is there when it was verified
        completely, else staged now. Raises StageError, InstallError."""
        have = await asyncio.to_thread(_stage.read_staged, self.state.data_dir)
        if have is not None and (have["version"] != version):
            have = None
        if have is not None and have["state"] == _stage.AVAILABLE:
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
        write pending.json and request.json. Raises StageError, InstallError, OSError."""
        data_dir = self.state.data_dir
        with _install.locked(data_dir):
            pending = _install.read_pending(data_dir)
            if pending is not None and not _install.stale(pending):
                raise _install.InstallError(f"an update to {pending['to']} is under way")
            _stage.verify_staged(data_dir, staged)
            return _install.hand_over(
                data_dir, staged, kind, by, running=__version__,
                service=str(getattr(self.state, "service_name", "") or ""), snapshot=snapshot)

    def _backup(self) -> str:
        """Blocking: keep config.json in backups/ before another version takes over."""
        store = getattr(self.state, "store", None)
        keep = getattr(store, "backup_current", None)
        return str(keep() or "") if keep is not None else ""

    async def _install_now(self, version: str, by: str, ip: str, approve: bool,
                           forced: bool) -> None:
        """The work of install(): stage, the approval, the backup, the hand-over."""
        log, data_dir = self.state.log, self.state.data_dir
        try:
            staged = await self._staged_for(version)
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
            await asyncio.to_thread(installer.begin, data_dir, request)
        except Exception as e:  # InstallError, or an installer's bug: nothing was handed over
            await self._ended(pending, _install.FAILED, str(e) or type(e).__name__)
            return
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
        if tried == self._download_tried or (
                staged is not None and staged["version"] == version
                and staged["state"] == _stage.AVAILABLE):
            return
        self._work = asyncio.create_task(self._download(version), name="update-download")
        self._download_tried = tried

    async def _download(self, version: str) -> None:
        await self.refresh()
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
            # (staging asked the sources itself: that check's release was tried too)
            self._download_tried = (version, (self.result or {}).get("checked_at"))
        self._set("idle")   # (staged: install_status() says so)
        self.state.log(f"updates: ser2netweb {version} is downloaded and verified: install "
                       "it in Settings → Updates")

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
        if self._check_lock is None:
            self._check_lock = asyncio.Lock()
        async with self._check_lock:   # (GitHub's cache is the checks' too)
            cache = cache_from(self._data)
            try:
                await asyncio.to_thread(
                    _relay.keep, data_dir, source, found, verification, need, cache, at=at,
                    local=local, api=self.api, site=self.site, say=said.append, skip=skip)
            except (_relay.RelayError, OSError, ValueError) as e:
                why = (e.strerror or str(e)) if isinstance(e, OSError) else str(e)
                said.append(f"ser2netweb {version} is not relayed to other cluster nodes: "
                            f"{why}")
            self._data.update(cache_to(cache))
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

    async def _remember(self, pending: dict[str, Any], state: str, detail: str) -> None:
        """Keep an installation's outcome in the state file ("last"; a failed one's
        version in "failed")."""
        await self._load()
        now = time.time()
        failed = [f for f in self._data.get("failed") or []
                  if isinstance(f, dict) and f.get("version") != pending["to"]]
        if state != _install.INSTALLED:
            failed.append({"version": pending["to"], "at": now, "reason": detail})
        self._data["failed"] = failed[-FAILED_KEPT:]
        self._data["last"] = {"id": pending["id"], "from": pending["from"],
                              "to": pending["to"], "state": state, "detail": detail,
                              "at": now}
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
        if problems:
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
        told = result is not None and result["ok"] is False
        try:
            _selfcheck.report_failed(self.state, pending, outcome, why, notify=not told)
            await self._remember(pending, outcome, why)
            await asyncio.to_thread(self._clean, "")
        finally:   # (what became of it is shown even when tidying up failed)
            self._staged = None
            self._set(outcome, pending["to"], why)
