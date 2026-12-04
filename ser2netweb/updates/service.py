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
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import threading
import time
from typing import Any, Optional

from .. import __version__
from . import REPO
from . import check as _check
from . import howto as _howto
from .check import Cache
from .version import classify, newer

STATE_FILE = "update-state.json"
STATE_FORMAT = 1
FIRST_DELAY_S = (15 * 60.0, 45 * 60.0)   # the first check after a start, at random in this
JITTER_MAX_S = 3600.0                    # at most this much later than check_every_h ...
JITTER_SHARE = 0.1                       # ... and at most this share of it
MANUAL_MIN_S = 60.0                      # "Check now" asks the sources at most this often
IDLE_S = 300.0                           # while off: how often the mode is looked at again
NOTIFIED_KEPT = 20                       # versions a notification went out for, remembered
_lock = threading.Lock()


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

    # ---- what the others read ----
    @property
    def settings(self):
        return self.state.config.updates

    @property
    def path(self) -> str:
        return os.path.join(self.state.data_dir, STATE_FILE)

    def asset_key(self) -> Optional[str]:
        return _howto.asset_key(_howto.install_kind())

    def status(self) -> dict[str, Any]:
        """The status, as GET /api/v1/updates answers it (English; no folder path or URL:
        any token may read it)."""
        s = self.settings
        out: dict[str, Any] = {"mode": s.mode, "current": __version__, "state": "off"}
        if not s.active:
            return out
        r = recheck(self.result) if self.result else {}
        out.update(state=r.get("state", "pending"), checked_at=r.get("checked_at"),
                   next_check_at=self.next_at, latest=r.get("latest"),
                   source=(r.get("source") or {}).get("kind"),
                   verification=r.get("verification") or {},
                   problems=[{**p, "text": _check.problem_text(p["code"], p["args"])}
                             for p in r.get("problems") or []],
                   sources=[{"kind": e.get("kind"), "state": e.get("state")}
                            for e in r.get("sources") or []])
        return out

    def offered(self) -> Optional[dict[str, Any]]:
        """The newer release to show (available, unverified or rejected), else None."""
        if not self.settings.active or not self.result:
            return None
        r = recheck(self.result)
        return r if r.get("state") in ("available", "unverified", "rejected") else None

    def summary(self) -> dict[str, Any]:
        """What other cluster nodes are told (/api/cluster/local): the mode, the state, the
        version found. Nothing about the sources."""
        s = self.settings
        if not s.active:
            return {"mode": s.mode, "state": "off"}
        r = recheck(self.result) if self.result else {}
        latest = r.get("latest") or {}
        return {"mode": s.mode, "state": r.get("state", "pending"),
                "latest": latest.get("version", ""), "kind": latest.get("kind") or "",
                "checked_at": r.get("checked_at")}

    # ---- running ----
    async def start(self) -> None:
        self._wake = asyncio.Event()
        self._check_lock = asyncio.Lock()
        self._task = asyncio.create_task(self._loop(), name="update-check")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def settings_changed(self) -> None:
        """Settings -> Updates was saved, or config.json reloaded: look again now."""
        if self._wake is not None:
            self._wake.set()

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
        if isinstance(before, str) and newer(__version__, before):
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
                    await self._sleep(IDLE_S)
                    continue
                await self._load()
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
        now = time.monotonic()
        if self._manual_at and now - self._manual_at < MANUAL_MIN_S:
            return self.status(), False
        self._manual_at = now
        await self.check()
        return self.status(), True

    async def check(self) -> dict[str, Any]:
        """Check the sources now and keep what was found (the state file, the log, a
        notification for a new version)."""
        if self._check_lock is None:
            self._check_lock = asyncio.Lock()
        async with self._check_lock:
            settings = self.settings
            cache = cache_from(self._data)
            key = self.asset_key()
            try:
                result = await asyncio.to_thread(_check.run_check, settings, __version__, key,
                                                 cache, api=self.api, site=self.site)
            except Exception as e:  # a bug: said, and the next check comes as planned
                result = {"state": "failed", "checked_at": time.time(), "source": None,
                          "latest": None, "verification": {}, "sources": [],
                          "problems": [{"code": "source-failed",
                                        "args": ["ser2netweb", f"{type(e).__name__}: {e}"]}]}
            previous = self.result
            self._data.update(cache_to(cache))
            self._data["result"] = result
            self._plan(time.time(), result.get("checked_at"))
            self._data["next_at"] = self.next_at
            self._report(previous, result)
            await self._save()
            self.result = result   # (shown once it is kept)
            return result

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
