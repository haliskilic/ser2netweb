"""A board's reset by webhook (#221): its requests, the queue they go through, and the
power-on requests kept on disk until they were answered.

**Requests.** A profile's webhook reset is one request (webhook_mode "single": a PDU's
power-cycle call, the URL in credentials.webhook_url) or two (webhook_mode "two_step": a
power-off request, the board's wait of off_s seconds, then a power-on request; their URLs
in credentials.webhook_off_url / webhook_on_url), each with its own method and body and
the profile's one secret header line (credentials.webhook_header). Parameters are the
mapping's default environment's values (an admin's, service.py picks them): URL-encoded in
a URL's path and query, never in its scheme or host, JSON strings in a JSON body
(profile.webhook_url / webhook_body). build() makes every request of a reset before the
first one goes out, so a reset whose power-on request can't be made never powers off.

**Queue.** Every webhook request goes through ResetQueue, one queue per target (scheme,
host, port — compared as written: one PDU by name and by address, or over http and https,
is two targets): first in, first out, but a power-on request goes ahead of the others; at
most `in_flight` requests at a time to a target (1) and `gap_s` seconds between a request
to a target and the start and the end of the one before it (1 s). While the server stops,
only power-on requests go out (stop_mode: the admin's gap when they fit the stop's budget,
else less, at least STOP_GAP_FLOOR_S). A request other than a power-on that waited
`wait_max_s` (300 s) fails with QueueTimeout (nothing sent); a power-on request is never
timed out. The settings are
an admin's (config.json's bootenv.reset_queue, section.py), read again on every turn.
Requests to different targets don't wait for each other. A request that was sent is never
cut off: a stop or a cancellation of the job that waits for it leaves it running (its
future: `handle`), its end frees the target's slot, and every request's outcome is audited
(target, step, status). Command and DTR/RTS resets don't use it.

**Never left off** (power.py): before a two-step reset sends its off request, its power-on
request is pinned in PowerOnStore; it is queued only once the board's own off request has
ended, and retried in the background until it is answered or an admin cancels it.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional

from .. import asyncwait
from .profile import (OFF_S_DEFAULT, OFF_S_MAX, WEBHOOK_MODES, header_ok, webhook_body,
                      webhook_url)

__all__ = ["OFF_S_DEFAULT", "OFF_S_MAX", "WEBHOOK_MODES", "HookRequest", "PowerOnStore",
           "QueueStopping", "QueueTimeout", "ResetQueue", "StoreUnreadable", "build",
           "coerce", "outlet_of", "record_of", "request_digest", "routing_header", "salvage",
           "send", "settings_of", "shown_request", "target_of"]
STEPS = ("single", "off", "on")
REQUEST_TIMEOUT_S = 10.0
STOP_GAP_FLOOR_S = 0.5     # a server stop: the power-on requests' gap when time is short
QUEUE_DEFAULTS: dict[str, float] = {"in_flight": 1, "gap_s": 1.0, "wait_max_s": 300.0}
QUEUE_LIMITS: dict[str, tuple[float, float]] = {"in_flight": (1, 16), "gap_s": (0, 60),
                                                "wait_max_s": (5, 3600)}
_DEFAULT_PORTS = {"http": 80, "https": 443}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A webhook's redirect is not followed (its header line, a secret, would go along)."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class QueueTimeout(Exception):
    """A request waited longer than the queue's wait_max_s (nothing was sent)."""


class QueueStopping(QueueTimeout):
    """ser2netweb is stopping: no request but a power-on one goes out (nothing sent)."""


@dataclass
class HookRequest:
    step: str         # STEPS
    url: str          # parameters filled in
    method: str       # POST, GET, PUT
    body: str         # parameters filled in ("" none)
    header: str = ""  # "Name: value" (a secret) or ""

    @property
    def target(self) -> str:
        return target_of(self.url)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "HookRequest":
        return cls(step=str(d.get("step") or "on"), url=str(d.get("url") or ""),
                   method=str(d.get("method") or "POST"), body=str(d.get("body") or ""),
                   header=str(d.get("header") or ""))


def target_of(url: str) -> str:
    """A request's target: scheme://host:port (the port filled in), the queue's key."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:   # (a damaged power-on.json: its try fails and says so)
        return "unknown"
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or _DEFAULT_PORTS.get(scheme, 80)
    except ValueError:
        port = _DEFAULT_PORTS.get(scheme, 80)
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def build(reset: dict[str, Any], credentials: dict[str, str],
          values: dict[str, str]) -> list[HookRequest]:
    """The requests of a profile's webhook reset (module docstring), in order, each one
    that can be sent (profile.webhook_url, header_ok). Raises ValueError (no URL, a
    parameter in a scheme or host, a URL or header line no request can be made of; never
    their text: secrets) or LookupError (a parameter without a value)."""
    header = credentials.get("webhook_header", "")
    if header and not header_ok(header):
        raise ValueError("the header line can't be sent (a name, a colon and a value in "
                         "Latin-1 characters)")
    if (reset.get("webhook_mode") or "single") == "two_step":
        steps = [("off", "webhook_off_url", reset.get("off_method"), reset.get("off_body")),
                 ("on", "webhook_on_url", reset.get("on_method"), reset.get("on_body"))]
    else:
        steps = [("single", "webhook_url", reset.get("webhook_method"),
                  reset.get("webhook_body"))]
    names = {"single": "reset webhook", "off": "power-off webhook", "on": "power-on webhook"}
    out = []
    for step, key, method, body in steps:
        url = credentials.get(key, "")
        if not url:
            raise ValueError(f"the profile's {names[step]} has no URL")
        try:
            url = webhook_url(url, values)
        except ValueError as e:
            raise ValueError(f"{names[step]}: {e}") from None
        out.append(HookRequest(step=step, url=url,
                               method=str(method or "POST"),
                               body=webhook_body(str(body or ""), values), header=header))
    return out


def send(req: HookRequest, timeout: float = REQUEST_TIMEOUT_S) -> int:
    """Send one request (blocking): its HTTP status. A redirect is not followed. Raises
    OSError, ValueError or http.client.HTTPException when it could not be sent or got no
    answer (their texts may hold the URL, a secret: only their type is ever shown)."""
    data = req.body.encode("utf-8")
    # (an admin's http(s) URL: profile.parse_credentials checks the scheme)
    r = urllib.request.Request(req.url, data=data if req.method != "GET" else None,  # noqa: S310
                               method=req.method)
    r.add_header("User-Agent", "ser2netweb-bootenv")
    if data and req.method != "GET":
        r.add_header("Content-Type", "application/json" if data[:1] in (b"{", b"[")
                     else "text/plain")
    if req.header:
        k, _sep, v = req.header.partition(":")
        r.add_unredirected_header(k.strip(), v.strip())
    # (no proxy: the header and the URL are secrets, sent to the admin's host only)
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    try:
        with opener.open(r, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def settings_of(raw: Any) -> dict[str, float]:
    """The queue's settings with the defaults filled in (an unusable value: the default)."""
    out = dict(QUEUE_DEFAULTS)
    if isinstance(raw, dict):
        for key, (low, high) in QUEUE_LIMITS.items():
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and low <= value <= high:
                out[key] = int(value) if key == "in_flight" else float(value)
    return out


class _Entry:
    __slots__ = ("priority",)

    def __init__(self, priority: bool) -> None:
        self.priority = priority


class _Target:
    def __init__(self) -> None:
        self.waiting: list[_Entry] = []
        self.running = 0
        self.last = float("-inf")      # the last request's start or end (loop time)
        self.changed = asyncio.Event()

    def poke(self) -> None:
        """Wake every waiter (the next one checks whether it may go)."""
        self.changed.set()
        self.changed = asyncio.Event()

    def enqueue(self, entry: _Entry) -> None:
        """First come first served — but a power-on request goes ahead of every request
        that is not one (behind the power-on requests before it)."""
        if entry.priority:
            at = sum(1 for e in self.waiting if e.priority)
            self.waiting.insert(at, entry)
        else:
            self.waiting.append(entry)


class ResetQueue:
    """The webhook requests' queue per target (module docstring)."""

    def __init__(self, settings: Callable[[], dict[str, float]],
                 audit: Optional[Callable[[HookRequest, str, dict[str, Any]], None]] = None,
                 sender: Callable[[HookRequest, float], int] = send) -> None:
        self.settings = settings
        self.audit = audit
        self.sender = sender
        self._targets: dict[str, _Target] = {}
        self.stopping = False   # (a server stop: power-on requests only, stop_gaps)
        self.stop_gaps: dict[str, float] = {}

    def waiting(self) -> dict[str, dict[str, int]]:
        """Per target: requests sent and not answered, requests waiting."""
        return {k: {"running": t.running, "waiting": len(t.waiting)}
                for k, t in self._targets.items() if t.running or t.waiting}

    def stop_mode(self, counts: dict[str, int], budget: float) -> None:
        """A server stop: no request but a power-on one goes out any more (QueueStopping);
        the power-on requests keep the admin's gap when `counts[target]` of them fit
        `budget` seconds (about 3 s each besides the gap), else the largest gap that fits
        (at least STOP_GAP_FLOOR_S, or the admin's own when it is smaller)."""
        self.stopping = True
        gap = float(settings_of(self.settings())["gap_s"])
        for target, n in counts.items():
            if n and n * (gap + 3.0) > budget:
                self.stop_gaps[target] = max(min(gap, STOP_GAP_FLOOR_S), budget / n - 3.0)
        for t in self._targets.values():
            t.poke()

    def _conf(self, target: str, priority: bool) -> dict[str, float]:
        conf = settings_of(self.settings())
        if self.stopping and priority:   # (only where they would not fit the stop's time)
            conf["gap_s"] = min(float(conf["gap_s"]),
                                self.stop_gaps.get(target, float(conf["gap_s"])))
        return conf

    async def run(self, req: HookRequest, *,
                  position: Optional[Callable[[int], None]] = None,
                  started: Optional[Callable[[], None]] = None,
                  context: Optional[dict[str, Any]] = None, priority: bool = False,
                  handle: Optional[dict[str, Any]] = None) -> int:
        """Send `req` in its turn: its HTTP status. `position(n)`: the requests before it
        (sent and waiting), each time it changes; `started()`: just before it is sent;
        `handle["fut"]`: the request's future once sent (it runs on when the caller gives
        up: a later step waits for it). `priority`: a power-on request — ahead of the
        others and never timed out. The settings are read again on every turn (an admin's
        change reaches requests already waiting). Raises QueueTimeout (nothing sent),
        OSError / ValueError / http.client.HTTPException (sent, no answer)."""
        loop = asyncio.get_running_loop()
        key = req.target
        t = self._targets.setdefault(key, _Target())
        entry = _Entry(priority)
        t.enqueue(entry)
        start = loop.time()
        shown = -1
        try:
            while True:
                if self.stopping and not priority:
                    raise QueueStopping(f"ser2netweb is stopping: the {req.step} request was "
                                        "not sent")
                conf = self._conf(key, priority)
                ahead = t.running + t.waiting.index(entry)
                if position is not None and ahead != shown:
                    shown = ahead
                    position(ahead)
                now = loop.time()
                ready = t.last + float(conf["gap_s"])
                first = t.waiting[0] is entry and t.running < int(conf["in_flight"])
                if first and now >= ready:
                    break
                deadline = float("inf") if priority else start + float(conf["wait_max_s"])
                if now >= deadline:
                    why = (f"{ahead} request(s) before it" if ahead else
                           "it waited for the gap after the request before it")
                    raise QueueTimeout(
                        f"the {req.step} request waited {now - start:.1f} s in the reset queue "
                        f"for its PDU ({why}; at most {conf['wait_max_s']:g} s) and was not "
                        "sent")
                wait = min(deadline - now, 1.0)   # (a settings change: seen within a second)
                if first:
                    wait = min(wait, ready - now)
                event = t.changed
                # (asyncwait: a request cancelled here ends, never sent after all)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncwait.wait_for(event.wait(), max(wait, 0.001))
        except BaseException:
            with contextlib.suppress(ValueError):
                t.waiting.remove(entry)
            t.poke()
            raise
        t.waiting.remove(entry)
        t.running += 1
        t.last = loop.time()
        t.poke()
        if position is not None and shown != 0:
            position(0)
        if started is not None:
            started()
        fut = loop.run_in_executor(None, self.sender, req, REQUEST_TIMEOUT_S)
        if handle is not None:
            handle["fut"] = fut
        ctx = dict(context or {})

        def done(f: asyncio.Future[int]) -> None:
            # (also when the waiting job was stopped or cancelled: the request ran on)
            t.running -= 1
            t.last = max(t.last, loop.time())
            t.poke()
            if f.cancelled():
                outcome = "cancelled"
            elif f.exception() is not None:
                outcome = f"no answer ({type(f.exception()).__name__})"
            else:
                outcome = f"HTTP {f.result()}"
            if self.audit is not None:
                with contextlib.suppress(Exception):
                    self.audit(req, outcome, ctx)
        fut.add_done_callback(done)
        return await asyncio.shield(fut)


class StoreUnreadable(Exception):
    """power-on.json could not be read (PowerOnStore.unreadable says why)."""


BAD_INFIX = ".bad-"          # power-on.json.bad-<time>: a file that could not be parsed
ACK_SUFFIX = ".acknowledged"  # ... once an admin looked at it
IMPORTED_SUFFIX = ".imported"  # (marker: its readable records are in power-on.json now)
STATES = ("armed", "pending", "review")


def _int(value: Any, default: int = 0) -> int:
    """A count from a record (a hand edit, a damaged file): never raises."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return max(0, value)
    text = str(value).strip()
    return int(text) if text.isdigit() else default


def coerce(record: Any) -> Optional[dict[str, Any]]:
    """A record as this version uses it, its fields checked (None when it has no usable
    pinned request): counts are numbers, texts are texts."""
    if not isinstance(record, dict):
        return None
    req = record.get("request")
    if not isinstance(req, dict) or not isinstance(req.get("url"), str) \
            or not re.match(r"https?://", req.get("url") or "", re.I):
        return None
    out = dict(record)
    out["request"] = HookRequest.from_dict(req).to_dict()
    out["request"]["step"] = "on"
    if out["request"]["method"] not in ("POST", "GET", "PUT"):
        out["request"]["method"] = "POST"
    for key in ("token", "mapping", "mapping_name", "profile", "outlet", "target", "job",
                "by", "error", "review"):
        out[key] = str(out.get(key) or "")
    out["target"] = out["target"] or target_of(out["request"]["url"])
    out["tries"] = _int(out.get("tries"))
    out["gen"] = max(1, _int(out.get("gen"), 1))
    out["state"] = out.get("state") if out.get("state") in STATES else "pending"
    out["values"] = {str(k): str(v) for k, v in (out.get("values") or {}).items()} \
        if isinstance(out.get("values"), dict) else {}
    for key in ("since", "next_try"):
        value = out.get(key)
        out[key] = float(value) if isinstance(value, (int, float)) \
            and not isinstance(value, bool) else None
    if not isinstance(out.get("current"), dict):
        out["current"] = None
    return out


class PowerOnStore:
    """The power-on requests of two-step resets not answered yet, per mapping (module
    docstring): one JSON file, owner-only (it holds the pinned requests, secret header
    included: the same trust as config.json's credentials; the folder is restricted as the
    other stores are). A change is a read-modify-write: the writers take turns on a write
    lock (the file's atomic write — tmp, fsync, replace, the folder's fsync — under it) and
    the map in memory is replaced, never changed in place, under a short memory lock: a
    reader never waits for a disk.

    A file that can't be *parsed* is moved aside (power-on.json.bad-<time>, never
    overwritten); the records that can still be read from it are written into a new
    power-on.json for an admin's review (state "review": never sent by themselves; the bad
    file is marked .imported so they are read only once). The alarm (`unreadable`) lasts —
    also across restarts — while such a file is not acknowledged (acknowledge(): renamed
    .acknowledged). A file that can't be *read* (permissions, an I/O error, no file handle
    left) is never moved: the alarm says so, nothing is written over it (`transient`), and
    reload() tries again."""

    def __init__(self, path: Optional[str]) -> None:
        self.path = path
        self._mem = threading.Lock()      # (the map's swap: short)
        self._write_lock = threading.Lock()  # (the file: writers in turn)
        self._items: dict[str, dict[str, Any]] = {}
        self.unreadable = ""     # why the alarm is on ("" when it is off)
        self.transient = False   # the file is there but could not be read: never written
        self._locked = False     # (its folder made the owner's only, once per process)

    # ---------------- reading
    def load(self) -> dict[str, dict[str, Any]]:
        """Read the file (at a start); the alarm from what can't be read or a bad file not
        acknowledged yet; records read from a bad file written for review."""
        with self._write_lock:
            if self.path is None:
                return self.items()
            self.transient = False
            reasons: list[str] = []
            imported = False
            try:
                data = self._read(self.path)
            except FileNotFoundError:
                data = {}
            except OSError as e:   # (EACCES, EIO, EMFILE…: read again, never moved)
                self.transient = True
                reasons.append(f"{os.path.basename(self.path)} could not be read "
                               f"({type(e).__name__}: {e.strerror or e}); it is read again "
                               "every 30 s and nothing is written over it")
                data = {}
            except ValueError as e:
                aside = self._aside()
                reasons.append(f"{os.path.basename(self.path)} could not be parsed "
                               f"({type(e).__name__}: {str(e)[:120]}); moved aside as "
                               f"{os.path.basename(aside)}")
                data = {}
            data = {k: r for k, r in ((k, coerce(v)) for k, v in data.items()) if r}
            for bad in self.bad_files():
                found = {}
                if not os.path.exists(bad + IMPORTED_SUFFIX):
                    found = salvage(bad)
                    for key, record in found.items():
                        if key not in data:
                            data[key] = {**record, "state": "review",
                                         "review": os.path.basename(bad)}
                            imported = True
                if not any(os.path.basename(bad) in r for r in reasons):
                    reasons.append(f"{os.path.basename(bad)} (a power-on store that could not "
                                   "be parsed) is not acknowledged yet"
                                   + (f"; {len(found)} record(s) read from it wait for an "
                                      "admin's review" if found else ""))
            if imported and not self.transient:
                with contextlib.suppress(OSError):
                    self._write(data)   # (the records for review, once: kept on disk)
                    for bad in self.bad_files():
                        with open(bad + IMPORTED_SUFFIX, "w", encoding="utf-8"):
                            pass
            with self._mem:
                self._items = data
            self.unreadable = "; ".join(reasons)
            return copy.deepcopy(data)

    def reload(self) -> bool:
        """After a read error: try again; True once it could be read (its records kept,
        the alarm off unless a bad file is still not acknowledged)."""
        if not self.transient:
            return False
        before = {k: v for k, v in self.items().items() if v.get("state") == "review"}
        self.load()
        if self.transient:
            return False
        with self._mem:
            items = dict(self._items)
            for key, record in before.items():
                items.setdefault(key, record)
            self._items = items
        return True

    @staticmethod
    def _read(path: str) -> dict[str, Any]:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        data = json.loads(text)
        if not isinstance(data, dict) or not all(
                isinstance(k, str) and isinstance(v, dict) for k, v in data.items()):
            raise ValueError("not an object of records")
        return data

    def _aside(self) -> str:
        path = str(self.path)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        aside = f"{path}{BAD_INFIX}{stamp}"
        n = 1
        while os.path.exists(aside) or os.path.exists(aside + ACK_SUFFIX):
            n += 1
            aside = f"{path}{BAD_INFIX}{stamp}-{n}"
        with contextlib.suppress(OSError):
            os.replace(path, aside)
        return aside

    def bad_files(self) -> list[str]:
        """The files moved aside that an admin has not acknowledged yet."""
        if self.path is None:
            return []
        folder, base = os.path.split(self.path)
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return []
        return [os.path.join(folder, n) for n in names
                if n.startswith(base + BAD_INFIX) and not n.endswith(ACK_SUFFIX)
                and not n.endswith(IMPORTED_SUFFIX)]

    def acknowledge(self) -> list[str]:
        """An admin looked at the bad files (the records read from them stay for review):
        they are renamed .acknowledged; the alarm goes off unless the file can't be read
        at all."""
        done = []
        for bad in self.bad_files():
            with contextlib.suppress(OSError):
                with open(bad, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                # (kept for a look later, without the secret header lines)
                text = re.sub(r'("header"\s*:\s*)"(?:[^"\\]|\\.)*"', r'\1""', text)
                with open(bad, "w", encoding="utf-8") as fh:
                    fh.write(text)
            with contextlib.suppress(OSError):
                os.replace(bad, bad + ACK_SUFFIX)
                done.append(os.path.basename(bad))
            with contextlib.suppress(OSError):
                os.remove(bad + IMPORTED_SUFFIX)
        if not self.transient:
            self.unreadable = ""
        return done

    # ---------------- the records
    def get(self, key: str) -> Optional[dict[str, Any]]:
        with self._mem:
            item = self._items.get(key)
        return copy.deepcopy(item) if item is not None else None

    def items(self) -> dict[str, dict[str, Any]]:
        with self._mem:
            items = self._items
        return copy.deepcopy(items)

    def update(self, key: str, change: Callable[[Optional[dict[str, Any]]],
                                                Optional[dict[str, Any]]]
               ) -> Optional[dict[str, Any]]:
        """`change(record or None)` → the new record (None: removed), written: one
        read-modify-write, the writers in turn. Raises OSError when it can't be written
        (then nothing changed) — always while the file could not be read (transient)."""
        with self._write_lock:
            with self._mem:
                current = self._items
            old = copy.deepcopy(current.get(key))
            new = change(old)
            items = dict(current)
            if new is None:
                if key not in items:
                    return None
                items.pop(key)
            else:
                items[key] = new
            self._write(items)
            with self._mem:
                self._items = items
            return copy.deepcopy(new)

    def arm(self, key: str, record: dict[str, Any]) -> None:
        self.update(key, lambda _old: record)

    def disarm(self, key: str, token: str = "", gen: Optional[int] = None,
               strict: bool = False) -> bool:
        """Remove `key`'s record — only the one with `token` (and generation `gen`), when
        given: a newer or re-targeted one stays. False when it stays (or can't be written;
        `strict`: OSError raised then)."""
        removed = [False]

        def change(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
            if old is None:
                return None
            if (token and old.get("token") != token) or (
                    gen is not None and _int(old.get("gen"), 1) != gen):
                return old
            removed[0] = True
            return None
        try:
            self.update(key, change)
        except OSError:
            if strict:
                raise
            return False
        return removed[0]

    def lock_folder(self) -> None:
        """At a start: the store's folder, when it is there, made the owner's only (the
        pinned requests hold secret headers); one that is not there yet is made so with
        the first record (_write) — nothing is created at a start with nothing to keep."""
        folder = os.path.dirname(self.path) if self.path else ""
        if folder and os.path.isdir(folder):
            from ..config import lock_down_dir   # (config imports this package)
            lock_down_dir(folder)
            self._locked = True

    def _write(self, items: dict[str, dict[str, Any]]) -> None:
        if self.path is None:
            return
        if self.transient:
            raise OSError("the power-on store could not be read, so nothing is written "
                          "over it")
        folder = os.path.dirname(self.path)
        if not items:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path)
            return
        # (the folder: made with the first record — not at a start that has nothing to
        # keep —, the owner's only: the pinned requests hold secret headers)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if not self._locked:
            from ..config import lock_down_dir   # (config imports this package)
            lock_down_dir(folder)
            self._locked = True
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(items, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        if os.name == "posix":   # (the rename itself, on disk)
            dfd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)


def salvage(path: str) -> dict[str, dict[str, Any]]:
    """The records that can still be read from a power-on store that could not be parsed
    (a cut-off write keeps the ones before the cut): each `"<key>": {…}` that decodes to a
    record with a usable pinned request (coerce)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return {}
    found: dict[str, Any] = {}
    try:
        whole = json.loads(text)
        if isinstance(whole, dict):
            found = whole
    except ValueError:
        decoder = json.JSONDecoder()
        for m in re.finditer(r'"([A-Za-z0-9_]{1,64})"\s*:\s*\{', text):
            try:
                value, _end = decoder.raw_decode(text, m.end() - 1)
            except ValueError:
                continue
            found[m.group(1)] = value
    return {k: r for k, r in ((k, coerce(v)) for k, v in found.items())
            if isinstance(k, str) and r}


ROUTING_HEADERS = ("host", "forwarded", "x-forwarded-host", "x-forwarded-proto",
                   "x-forwarded-port", "x-forwarded-server", "x-original-host")


def header_name(header: str) -> str:
    return header.partition(":")[0].strip().lower()


def routing_header(header: str) -> bool:
    """A header line that can change where a request goes (Host, Forwarded, …)."""
    name = header_name(header)
    return bool(name) and (name in ROUTING_HEADERS or name.startswith("x-forwarded-"))


def _mac(key: str, label: bytes, text: str) -> str:
    """An HMAC of `text` with a key made from this node's secret key and `label`: it tells
    nothing about the text, and can't be tried against guesses without the key."""
    derived = hmac.new(key.encode("utf-8"), label, hashlib.sha256).digest()
    return hmac.new(derived, text.encode("utf-8"), hashlib.sha256).hexdigest()


def request_digest(req: HookRequest, key: str) -> str:
    """What an admin confirms: the method, URL and body — and a header line only when it
    can change where the request goes (a token's value is no part of it); keyed with this
    node's secret key (`key`), so a weak secret in the URL can't be guessed from it."""
    head = req.header if routing_header(req.header) else header_name(req.header)
    return _mac(key, b"ser2netweb power-on request",
                f"{req.method}\n{req.url}\n{req.body}\n{head}")[:16]


def shown_request(req: HookRequest, key: str) -> dict[str, str]:
    """A request as the re-target dialog shows it to an admin: its method, its PDU (the
    scheme, host and port: the target) and a fingerprint of its whole URL (an HMAC with
    this node's secret key `key`: two URLs told apart, nothing learnt of them), and its
    body (the profile pages show its template). Never the URL's path or query: keys sit
    there as often as in the header (Home Assistant's /api/webhook/<id>), and the profile
    pages never show a webhook URL either."""
    return {"method": req.method, "url": req.target + "/…",
            "url_mark": _mac(key, b"ser2netweb webhook url", req.url)[:8], "body": req.body}



def outlet_of(reqs: list[HookRequest]) -> str:
    """Which outlet a reset switches: its requests' resolved URLs (a digest: they hold
    secrets). Two mappings whose resets resolve alike switch the same outlet."""
    text = "\n".join(f"{r.method} {r.url}" for r in reqs)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def record_of(*, mapping: str, mapping_name: str, profile: str, values: dict[str, str],
              on: HookRequest, outlet: str, job: str, by: str) -> dict[str, Any]:
    """A two-step reset's power-on record, written before its power-off request goes out
    (state "armed": its job sends it; "pending": the background does; "review": read from
    a file that could not be parsed, an admin decides). The power-on request is pinned as
    it was resolved then (secret header included); the profile is the one the job applied;
    `gen` grows when an admin re-targets it (a try of an older request never removes it)."""
    return {"token": uuid.uuid4().hex, "gen": 1, "state": "armed", "mapping": mapping,
            "mapping_name": mapping_name, "profile": profile, "values": dict(values),
            "request": on.to_dict(), "outlet": outlet, "target": on.target,
            "since": time.time(), "job": job, "by": by, "tries": 0, "error": "",
            "off_status": None, "next_try": None, "current": None}
