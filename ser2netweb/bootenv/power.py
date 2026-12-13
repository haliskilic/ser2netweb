"""A board is never left powered off (#221): the power-on requests of two-step webhook
resets, from the record kept before the power-off request goes out until the power-on
request is answered with success.

**The record.** Before a two-step reset (service.py's _Run.webhook_reset) sends its
power-off request, it writes a record to resetq.PowerOnStore (one read-modify-write under
one lock: concurrent resets never lose each other's records): the mapping, the profile's
name, the parameter values the reset used (an admin's), the outlet (a digest of the
resolved URLs: resetq.outlet_of), the job. No URL and no header: the power-on request is
made from the *current* profile when it is sent, so an admin's fix of a profile (a new
token, a moved PDU) is what is sent, and an old secret never goes to an old host. A
profile that is gone or has no power-on webhook any more can't be sent: the record stays
until an admin cancels it.

**Sending.** The reset's own power-on request goes once the board's own power-off request
has *ended* (its future, whatever `in_flight` is: a power-on never overtakes its
power-off), through the queue ahead of the other requests and never timed out there. One
that fails (any answer but 2xx, no answer, no usable profile) is retried in the background
with a growing interval (RETRY_FIRST_S, doubled each time, at most RETRY_MAX_S), without
end, until it succeeds or an admin cancels it (cancel: "I checked the board's power");
an admin may also have it sent again at once. Each failure is logged, said on the
mapping's pane and the Bootloader page, and sent as the notification board_power_off. A
record whose mapping was deleted is tried once more, then dropped (logged).

**Before a job.** A job on a mapping that has a record sends it first (or waits for the
attempt under way) and does nothing else until it is answered; when it fails the job
fails, saying why and how to clear it. A reset of the same outlet from another mapping
waits for the outlet's lock (one reset of an outlet at a time, across mappings).

**Stops and starts.** At a server stop the queue's gap shrinks to resetq.STOP_GAP_S, every
record is tried at once, and the stop waits for them (stop_budget: scaled to how many
there are per PDU, at most STOP_MAX_S); whatever is not answered stays on disk and is sent
first at the next start, before any job runs on its mapping. A store that can't be read
is an alarm (unreadable): every bootloader environment job is refused, a notification
goes out, until an admin acknowledges it after checking the boards' power.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from . import resetq
from . import section as sect

if TYPE_CHECKING:
    from .service import BootEnv

RETRY_FIRST_S = 5.0
RETRY_MAX_S = 300.0
STOP_MAX_S = 120.0        # a server stop waits for the power-on requests at most this long
EVENT = "board_power_off"  # the notification


def _next_try(at: float) -> Callable[[Optional[dict[str, Any]]], Optional[dict[str, Any]]]:
    def change(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return {**old, "next_try": at} if old is not None else None
    return change


class PowerOnFailed(Exception):
    """A power-on request got no success (its record stays: retried in the background)."""


class _Attempt:
    """How a record's next attempt goes: after the board's off request (`after`), within
    the reset's outlet lock (`locked`), reporting its place in the queue (`position`)."""

    def __init__(self, after: Optional["asyncio.Future[int]"] = None, locked: bool = False,
                 position: Optional[Callable[[Optional[int]], None]] = None,
                 ctx: Optional[dict[str, Any]] = None) -> None:
        self.after, self.locked, self.position, self.ctx = after, locked, position, ctx or {}


class PowerOns:
    """The power-on records and their sending (module docstring)."""

    def __init__(self, env: "BootEnv", store: resetq.PowerOnStore) -> None:
        self.env = env
        self.store = store
        self._loops: dict[str, "asyncio.Task[None]"] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._waiters: dict[str, list["asyncio.Future[int]"]] = {}
        self._first: dict[str, _Attempt] = {}
        self._outlets: dict[str, asyncio.Lock] = {}
        self.stopping = False

    # ---------------- looking
    def outlet_lock(self, outlet: str) -> asyncio.Lock:
        lock = self._outlets.get(outlet)
        if lock is None:
            lock = self._outlets[outlet] = asyncio.Lock()
        return lock

    def pending(self, mid: str, admin: bool = False) -> Optional[dict[str, Any]]:
        """A mapping's record as the pages show it (no secrets; the PDU's address for
        admins only)."""
        record = self.store.get(mid)
        if record is None:
            return None
        out = {"since": record.get("since"), "job": record.get("job", ""),
               "by": record.get("by", ""), "mapping_name": record.get("mapping_name") or mid,
               "profile": record.get("profile", ""), "tries": record.get("tries", 0),
               "error": record.get("error", ""), "next_try": record.get("next_try"),
               "state": record.get("state", "pending"),
               "sending": mid in self._loops or record.get("state") == "armed",
               "off_status": record.get("off_status")}
        if admin:
            out["target"] = record.get("target", "")
        return out

    def all_pending(self, admin: bool = False) -> dict[str, dict[str, Any]]:
        return {mid: p for mid in self.store.items() if (p := self.pending(mid, admin))}

    def busy(self) -> bool:
        """Records kept or attempts under way (a server stop waits for them)."""
        return bool(self.store.items() or self._loops)

    def stop_budget(self) -> float:
        """How long a server stop waits for the power-on requests: per PDU, a request and
        the stop's gap each, at most STOP_MAX_S."""
        per: dict[str, int] = {}
        for record in self.store.items().values():
            target = record.get("target", "")
            per[target] = per.get(target, 0) + 1
        if not per:
            return 0.0
        return min(STOP_MAX_S, 10.0 + max(per.values()) * (resetq.STOP_GAP_S + 3.0))

    # ---------------- the request, from the current profile
    def build_on(self, record: dict[str, Any]) -> resetq.HookRequest:
        """The power-on request of `record`, made from its profile as it is now (raises
        PowerOnFailed when it can't be made)."""
        name = record.get("profile", "")
        item = self.env.profile(name) if name else None
        if item is None:
            raise PowerOnFailed(f"its profile “{name}” is gone")
        item = sect.normalized(item)
        reset = (item.get("options") or {}).get("reset") or {}
        if reset.get("method") != "webhook" or reset.get("webhook_mode") != "two_step":
            raise PowerOnFailed(f"its profile “{name}” has no two-step webhook reset any more")
        try:
            reqs = resetq.build(reset, item.get("credentials") or {},
                                dict(record.get("values") or {}))
        except (LookupError, ValueError) as e:
            raise PowerOnFailed(f"its profile “{name}”: {e}") from None
        return reqs[-1]

    # ---------------- sending
    def arm(self, record: dict[str, Any]) -> None:
        """Keep a reset's record before its off request goes out (raises OSError)."""
        self.store.arm(record["mapping"], record)

    def disarm(self, mid: str, token: str) -> None:
        self.store.disarm(mid, token)

    def first(self, record: dict[str, Any], *, after: Optional["asyncio.Future[int]"],
              position: Optional[Callable[[Optional[int]], None]],
              ctx: dict[str, Any]) -> "asyncio.Future[int]":
        """A reset's own power-on request (within the reset's outlet lock), sent once the
        board's off request (`after`) has ended; its outcome. A failure goes on in the
        background (retried) — the record stays."""
        mid = record["mapping"]
        with contextlib.suppress(OSError):
            self.store.update(mid, lambda old: {**old, "state": "pending"}
                              if old is not None and old.get("token") == record["token"]
                              else old)
        self._first[mid] = _Attempt(after=after, locked=True, position=position, ctx=ctx)
        return self._next_outcome(mid)

    def _next_outcome(self, mid: str) -> "asyncio.Future[int]":
        """The outcome of `mid`'s next attempt (its loop started or woken)."""
        fut: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(mid, []).append(fut)
        self._ensure(mid)
        return fut

    def _ensure(self, mid: str) -> None:
        task = self._loops.get(mid)
        if task is None or task.done():
            self._wake[mid] = asyncio.Event()
            self._loops[mid] = asyncio.ensure_future(self._loop(mid))
        else:
            self._wake[mid].set()

    def start_all(self) -> None:
        """At a start (and an admin's retry of all): every record is sent, before any job
        runs on its mapping (power_on_first waits for it)."""
        for mid in self.store.items():
            self._ensure(mid)

    async def _loop(self, mid: str) -> None:
        try:
            while True:
                record = self.store.get(mid)
                if record is None:
                    self._resolve(mid, None, PowerOnFailed("cancelled"))
                    return
                attempt = self._first.pop(mid, None) or _Attempt(ctx={"ip": "local"})
                try:
                    status = await self._attempt(mid, record, attempt)
                except PowerOnFailed as e:
                    self._resolve(mid, None, e)
                    if self.env.state.config.get_mapping(mid) is None:
                        # (the mapping is gone: tried once more, then dropped)
                        self.store.disarm(mid)
                        name = record.get("mapping_name") or mid
                        self.env.state.log(f"bootloader environment: {name}: the mapping was "
                                           "deleted; its power-on request is dropped after "
                                           "one more try")
                        return
                    tries = int((self.store.get(mid) or {}).get("tries") or 1)
                    delay = min(RETRY_MAX_S, RETRY_FIRST_S * 2 ** max(0, tries - 1))
                    with contextlib.suppress(OSError):
                        self.store.update(mid, _next_try(time.time() + delay))
                    wake = self._wake.setdefault(mid, asyncio.Event())
                    if not self.stopping:
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(wake.wait(), delay)
                    wake.clear()
                    if self.stopping and not self._waiters.get(mid):
                        return   # (at a stop: one try each; the rest stays for the start)
                    continue
                self._resolve(mid, status, None)
                return
        finally:
            if self._loops.get(mid) is asyncio.current_task():
                del self._loops[mid]

    def _resolve(self, mid: str, status: Optional[int], error: Optional[BaseException]
                 ) -> None:
        for fut in self._waiters.pop(mid, []):
            if fut.done():
                continue
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(int(status or 0))

    async def _attempt(self, mid: str, record: dict[str, Any], attempt: _Attempt) -> int:
        """One try: after the board's off request ended, the request made from the current
        profile, through the queue (ahead, never timed out), within the outlet's lock."""
        if attempt.after is not None:
            # (a power-on never overtakes its own power-off, whatever in_flight is)
            with contextlib.suppress(Exception):
                await asyncio.shield(attempt.after)
        name = record.get("mapping_name") or mid
        error = ""
        status = 0
        try:
            req = self.build_on(record)
        except PowerOnFailed as e:
            error = str(e)
        else:
            lock = None if attempt.locked else self.outlet_lock(record.get("outlet", ""))
            ctx = {**attempt.ctx, "mapping": mid, "mapping_name": name,
                   "job": attempt.ctx.get("job") or record.get("job", "")}
            try:
                async with (lock if lock is not None else contextlib.nullcontext()):
                    status = await self.env.resetq.run(req, position=attempt.position,
                                                       context=ctx, priority=True)
            except (OSError, ValueError) as e:
                error = f"no answer ({type(e).__name__})"
            finally:
                if attempt.position is not None:
                    attempt.position(None)
            if not error and not 200 <= status < 300:
                error = f"HTTP {status}"
        token = record.get("token", "")
        if not error:
            self.store.disarm(mid, token)
            if int(record.get("tries") or 0):
                self.env.state.log(f"bootloader environment: {name}: the power-on request "
                                   f"was answered (HTTP {status}) after "
                                   f"{record.get('tries')} failed tr(ies)")
            return status
        updated = None
        with contextlib.suppress(OSError):
            updated = self.store.update(mid, lambda old: {
                **old, "tries": int(old.get("tries") or 0) + 1, "error": error,
                "state": "pending"} if old is not None and old.get("token") == token else old)
        tries = int((updated or record).get("tries") or 1)
        text = (f"the power-on request of a two-step reset failed ({error}): the board may be "
                "powered off. It is sent again every few minutes until it is answered; an "
                "admin can send it again or cancel it (the mapping's bootloader pane or the "
                "Bootloader page) after checking the board's power")
        self.env.state.log(f"bootloader environment: {name}: {text} (try {tries})")
        notifier = getattr(self.env.state, "notifier", None)
        if notifier is not None:
            with contextlib.suppress(Exception):
                notifier.emit(EVENT, f"power:{mid}", name, text,
                              extra={"mapping_id": mid, "tries": tries, "error": error})
        raise PowerOnFailed(error)

    # ---------------- jobs, admins, stops
    async def before_job(self, mid: str) -> Optional[int]:
        """Before a job on `mid`: its record's request is sent now (or the attempt under
        way waited for); None when it has none. Raises PowerOnFailed."""
        if self.store.unreadable:
            raise resetq.StoreUnreadable(self.store.unreadable)
        if self.store.get(mid) is None:
            return None
        return await self._next_outcome(mid)

    async def retry(self, mid: str) -> int:
        """An admin: send it again now (from the current profile). Raises PowerOnFailed
        (or KeyError: nothing kept)."""
        if self.store.get(mid) is None:
            raise KeyError(mid)
        return await self._next_outcome(mid)

    def cancel(self, mid: str) -> bool:
        """An admin checked the board's power: the record goes (its loop ends)."""
        if self.store.get(mid) is None:
            return False
        self.store.update(mid, lambda _old: None)
        wake = self._wake.get(mid)
        if wake is not None:
            wake.set()
        return True

    def begin_stop(self) -> None:
        """A server stop: the queue's stop gap, and every record tried at once."""
        self.stopping = True
        self.env.resetq.stop_mode()
        for mid, record in self.store.items().items():
            if record.get("state") != "armed":   # (an armed one: its job sends it)
                self._ensure(mid)

    async def wait_all(self, limit: float = 0.0) -> None:
        """At a server stop (after the jobs were stopped): the attempts under way, at most
        stop_budget(); a record not answered stays for the next start."""
        budget = limit or max(self.stop_budget(), 10.0)
        for mid in self.store.items():   # (the jobs are stopped: every record now)
            self._ensure(mid)
        tasks = [t for t in self._loops.values() if not t.done()]
        if not tasks:
            return
        self.env.state.log(f"bootloader environment: {len(tasks)} power-on request(s) under "
                           f"way: the stop waits for them (at most {budget:.0f} s)")
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), budget)
        left = list(self.store.items())
        if left:
            self.env.state.log(f"bootloader environment: {len(left)} power-on request(s) not "
                               "answered at the stop: they are sent first at the next start")
