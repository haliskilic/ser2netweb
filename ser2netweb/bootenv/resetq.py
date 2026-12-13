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
host, port): first in, first out; at most `in_flight` requests at a time to a target (1)
and `gap_s` seconds between a request to a target and the start and the end of the one
before it (1 s); a request that waited `wait_max_s` (300 s) fails with QueueTimeout (the
reset step fails with it, nothing was sent). Requests to different targets don't wait for
each other. The settings are an admin's (config.json's bootenv.reset_queue, section.py).
A two-step reset queues its off and on requests separately; the board's wait is outside
the queue, so other boards' requests go out meanwhile, and its on request is queued only
once its off request was answered (it always follows it). A request that was sent is
never cut off: a stop or a cancellation of the job that waits for it leaves it running,
its end frees the target's slot, and every request's outcome is audited (target, step,
status). Command and DTR/RTS resets don't use it.

**Never left off.** Before a two-step reset sends its off request, its on request is
written to PowerOnStore (atomically, owner-only: it holds the secret header). It is
removed once the on request was answered with success; until then the mapping is marked
(BootEnv.power_pending), a job on it sends it first, and a start of ser2netweb sends it
before any job runs there.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional

from .profile import OFF_S_DEFAULT, OFF_S_MAX, WEBHOOK_MODES, webhook_body, webhook_url

__all__ = ["OFF_S_DEFAULT", "OFF_S_MAX", "WEBHOOK_MODES", "HookRequest", "PowerOnStore",
           "QueueTimeout", "ResetQueue", "build", "send", "settings_of", "target_of"]
STEPS = ("single", "off", "on")
REQUEST_TIMEOUT_S = 10.0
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
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or _DEFAULT_PORTS.get(scheme, 80)
    except ValueError:
        port = _DEFAULT_PORTS.get(scheme, 80)
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def build(reset: dict[str, Any], credentials: dict[str, str],
          values: dict[str, str]) -> list[HookRequest]:
    """The requests of a profile's webhook reset (module docstring), in order. Raises
    ValueError (no URL, a parameter in a scheme or host) or LookupError (a parameter
    without a value)."""
    header = credentials.get("webhook_header", "")
    if (reset.get("webhook_mode") or "single") == "two_step":
        steps = [("off", "webhook_off_url", reset.get("off_method"), reset.get("off_body")),
                 ("on", "webhook_on_url", reset.get("on_method"), reset.get("on_body"))]
    else:
        steps = [("single", "webhook_url", reset.get("webhook_method"),
                  reset.get("webhook_body"))]
    out = []
    for step, key, method, body in steps:
        url = credentials.get(key, "")
        if not url:
            raise ValueError({"single": "the profile's reset webhook has no URL",
                              "off": "the profile's power-off webhook has no URL",
                              "on": "the profile's power-on webhook has no URL"}[step])
        out.append(HookRequest(step=step, url=webhook_url(url, values),
                               method=str(method or "POST"),
                               body=webhook_body(str(body or ""), values), header=header))
    return out


def send(req: HookRequest, timeout: float = REQUEST_TIMEOUT_S) -> int:
    """Send one request (blocking): its HTTP status. A redirect is not followed. Raises
    OSError or ValueError when it could not be sent or got no answer."""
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
    opener = urllib.request.build_opener(_NoRedirect)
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


class _Target:
    def __init__(self) -> None:
        self.waiting: list[object] = []
        self.running = 0
        self.last = float("-inf")      # the last request's start or end (loop time)
        self.changed = asyncio.Event()

    def poke(self) -> None:
        """Wake every waiter (the next one checks whether it may go)."""
        self.changed.set()
        self.changed = asyncio.Event()


class ResetQueue:
    """The webhook requests' queue per target (module docstring)."""

    def __init__(self, settings: Callable[[], dict[str, float]],
                 audit: Optional[Callable[[HookRequest, str, dict[str, Any]], None]] = None,
                 sender: Callable[[HookRequest, float], int] = send) -> None:
        self.settings = settings
        self.audit = audit
        self.sender = sender
        self._targets: dict[str, _Target] = {}

    def waiting(self) -> dict[str, dict[str, int]]:
        """Per target: requests sent and not answered, requests waiting."""
        return {k: {"running": t.running, "waiting": len(t.waiting)}
                for k, t in self._targets.items() if t.running or t.waiting}

    async def run(self, req: HookRequest, *,
                  position: Optional[Callable[[int], None]] = None,
                  started: Optional[Callable[[], None]] = None,
                  context: Optional[dict[str, Any]] = None) -> int:
        """Send `req` in its turn: its HTTP status. `position(n)`: the requests before it
        (sent and waiting), each time it changes; `started()`: just before it is sent.
        Raises QueueTimeout (nothing sent), OSError / ValueError (sent, no answer)."""
        loop = asyncio.get_running_loop()
        conf = settings_of(self.settings())
        key = req.target
        t = self._targets.setdefault(key, _Target())
        entry = object()
        t.waiting.append(entry)
        start = loop.time()
        deadline = start + float(conf["wait_max_s"])
        shown = -1
        try:
            while True:
                ahead = t.running + t.waiting.index(entry)
                if position is not None and ahead != shown:
                    shown = ahead
                    position(ahead)
                now = loop.time()
                ready = t.last + float(conf["gap_s"])
                first = t.waiting[0] is entry and t.running < int(conf["in_flight"])
                if first and now >= ready:
                    break
                if now >= deadline:
                    raise QueueTimeout(
                        f"the {req.step} request waited {now - start:.1f} s in the reset queue "
                        f"for its PDU ({ahead} request(s) before it; at most "
                        f"{conf['wait_max_s']:g} s) and was not sent")
                wait = deadline - now
                if first:
                    wait = min(wait, ready - now)
                event = t.changed
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(event.wait(), max(wait, 0.001))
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


class PowerOnStore:
    """The power-on requests of two-step resets not answered yet, per mapping (module
    docstring): one JSON file, written atomically, readable by the owner only."""

    def __init__(self, path: Optional[str]) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    def load(self) -> dict[str, dict[str, Any]]:
        if self.path is None:
            return dict(self._items)
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            data = {}
        self._items = {k: v for k, v in data.items()
                       if isinstance(k, str) and isinstance(v, dict)
                       and isinstance(v.get("request"), dict)} if isinstance(data, dict) else {}
        return dict(self._items)

    def get(self, mid: str) -> Optional[dict[str, Any]]:
        return self._items.get(mid)

    def items(self) -> dict[str, dict[str, Any]]:
        return dict(self._items)

    def arm(self, mid: str, record: dict[str, Any]) -> None:
        """Keep `record` (raises OSError when it can't be written: then nothing is kept)."""
        items = {**self._items, mid: record}
        self._write(items)
        self._items = items

    def disarm(self, mid: str) -> None:
        if mid not in self._items:
            return
        items = {k: v for k, v in self._items.items() if k != mid}
        with contextlib.suppress(OSError):
            self._write(items)
        self._items = items

    def _write(self, items: dict[str, dict[str, Any]]) -> None:
        if self.path is None:
            return
        folder = os.path.dirname(self.path)
        with self._lock:
            os.makedirs(folder, exist_ok=True)
            if not items:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(self.path)
                return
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


def record_of(req: HookRequest, *, job: str, by: str, mapping_name: str) -> dict[str, Any]:
    return {"request": req.to_dict(), "since": time.time(), "job": job, "by": by,
            "mapping_name": mapping_name, "tries": 0, "error": ""}
