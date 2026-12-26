"""A board is never left powered off (#221): the power-on requests of two-step webhook
resets, from the record written before the power-off request goes out until the power-on
request is answered with success.

**The record — pinned.** Before a two-step reset (service.py's _Run.webhook_reset) sends
its power-off request it writes a record to resetq.PowerOnStore (one read-modify-write
under one lock, off the event loop: concurrent resets never lose each other's records):
the mapping, the profile the job applied (its name, as the job resolved it — never looked
up by matching settings; shown, and what 3.7 compares with), the parameter values, the
outlet (a digest of the resolved off and on URLs) and the power-on request itself, pinned
as it was resolved (method, URL, body, the secret header line; power-on.json is
owner-only, the same trust as config.json's credentials). Every try sends the pinned
request: the outlet that was switched off is the one switched on. A try compares it with
what the mapping's board settings (board.py: the reset is the board's since 3.8.0) resolve
to now (the same values): when only the header differs (a rotated token) the new header is
adopted by itself; any other difference — another URL, body or method, a mapping deleted,
without a bootloader or no longer resetting in two steps — keeps the pinned request and is
shown (`current`, worked out again whenever a page asks), and an admin may explicitly use
the board settings' current request instead (adopt: bound to the
record's token and the digest of the request the admin was shown — an HMAC with this
node's secret key; the dialog shows each request's method, PDU, a fingerprint of its URL
and its body — never the URL's path or query, which the settings pages never show either —,
confirmed, audited); its generation grows, so a try of the older request under way never
removes it.
A header change that can route elsewhere (Host, Forwarded, X-Forwarded-*) or renames the
header is no rotated token: it needs that confirmation too.

**Sending.** The reset's own power-on request goes once the board's own power-off request
has *ended* (its future, whatever `in_flight` is), through the queue ahead of the other
requests and never timed out there. A record belongs to its reset's job (`owner`) until the
job's first try ended: meanwhile an admin can neither send it again nor cancel it (the job
sends it; stopping the job still sends it), and the pages say "reset in progress". A try
that fails — any answer but 2xx, no answer, *any* error but a cancellation (a banner where
HTTP was expected, TLS, …) — is retried in the background with a growing interval
(RETRY_FIRST_S, doubled each time, at most RETRY_MAX_S), without end, until it succeeds or
an admin cancels it; the retry loop runs under a supervisor that restarts it if it ever
ends by an error. Failures are logged, shown on the mapping's bootloader pane and in
Settings → Bootloader profiles, and notified as board_power_off (one notification per PDU,
naming its boards). A record whose mapping was deleted stays (listed in Settings →
Bootloader profiles) until an admin cancels it.

**Outlets.** A job on a mapping whose board settings reset it by webhook holds its outlet's
lock for the whole job (OutletLocks), so a reset from another mapping
that switches the same outlet (one board, two consoles) waits until it ended — never cuts
the power while the other one writes or saves. A job's power-on requests (its own, or a
kept one it waits for on that outlet) are delegated to it and so never wait for its lock.

**Before a job.** A job sends the kept records of its mapping (and of its outlet) first
and does nothing else until they are answered; when one fails the job fails, saying why
and how to clear it. A stop ends the job's wait, never the request.

**Stops and starts.** Once a server stop begins no new power-off goes out (the queue sends
power-on requests only, and a reset about to switch off fails cleanly); the kept power-on
requests go first — a reset in its off_s wait ends it at once and sends its own (a shorter
time without power beats a board left off) —, beside everything else that stops (the
saveenv answers, the jobs, the mappings and ports), with the admin's gap when they fit the
stop's budget (else less); what is not answered once the rest has stopped gets a tail at
the very end of the stop (wait_all), scaled to how many are left — per PDU a request and the
gap each, at most STOP_MAX_S — and added to the engine's limit (runtime), so it never cuts
the steps before it short (docker-compose.yml's and the systemd units' 180 s cover it); a
service manager that kills the stop sooner leaves the records not answered yet on disk,
sent first at the next start — the ones that went first are done by then.
A store that can't be parsed or read is an alarm (resetq.PowerOnStore: moved aside, or
read again; persistent until acknowledged): jobs that can reset by webhook are refused,
it is notified, and the records read from a bad file wait for an admin's review.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from .. import asyncwait
from . import resetq
from . import section as sect

if TYPE_CHECKING:
    from .service import BootEnv

RETRY_FIRST_S = 5.0
RETRY_MAX_S = 300.0
# a server stop: the power-on requests go at its start, beside the rest, and the ones not
# answered by the end get a last wait (stop_budget): per PDU a request (about 3 s) and the
# admin's gap each, plus STOP_MIN_S, at most STOP_MAX_S
STOP_MIN_S = 10.0
STOP_MAX_S = 110.0         # (runtime: the longest stop stays 10 s under the 180 s)
OUTLET_WAIT_S = 60.0       # a background try waits this long at most for its outlet
STOP_RETRY_S = 1.0         # ... retrying a failed one this often meanwhile
REREAD_S = 30.0            # a store that could not be read is read again this often
EVENT = "board_power_off"  # the notification


def backoff(tries: Any) -> float:
    """The wait before the next try: RETRY_FIRST_S doubled per failed try, at most
    RETRY_MAX_S — computed without ever overflowing (any count, also a damaged one)."""
    n = resetq._int(tries, 1)
    return min(RETRY_MAX_S, RETRY_FIRST_S * 2 ** min(max(0, n - 1), 16))


class PowerOnFailed(Exception):
    """A power-on request got no success (its record stays: retried in the background).
    `key`: the record's mapping, when it is not the job's own; `answered`: the PDU did
    answer with success, but the record could not be removed (it is sent again)."""

    def __init__(self, message: str, key: str = "", answered: bool = False) -> None:
        super().__init__(message)
        self.key = key
        self.answered = answered


class PowerOnStale(Exception):
    """An admin's re-target confirmed something else than what is there now."""


class PowerOnBusy(Exception):
    """An admin's action on a record its reset's job still owns (the job sends it)."""


def _next_try(at: float) -> Callable[[Optional[dict[str, Any]]], Optional[dict[str, Any]]]:
    def change(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return {**old, "next_try": at} if old is not None else None
    return change


class OutletLocks:
    """One holder per outlet at a time (a job, or a background try), re-entrant for the
    same holder; a holder may delegate a record's try to itself (it then runs at once).
    Taking it is one synchronous step — nothing is held by a waiter that is cancelled."""

    def __init__(self) -> None:
        self._owner: dict[str, str] = {}
        self._depth: dict[str, int] = {}
        self._delegates: dict[str, set[str]] = {}
        self._changed: dict[str, asyncio.Event] = {}

    def holder(self, outlet: str) -> str:
        return self._owner.get(outlet, "")

    def _poke(self, outlet: str) -> None:
        ev = self._changed.pop(outlet, None)
        if ev is not None:
            ev.set()

    async def acquire(self, outlet: str, owner: str, key: str = "",
                      race: Optional[Callable[[Any], Any]] = None) -> bool:
        """Hold `outlet` (True), or False when its holder delegated `key` (run without
        holding it). `race`: a job's stop ends the wait (StepFailed)."""
        while True:
            held = self._owner.get(outlet)
            if held == owner:
                self._depth[outlet] += 1
                return True
            if held is not None and key and key in self._delegates.get(outlet, set()):
                return False
            if held is None:
                self._owner[outlet], self._depth[outlet] = owner, 1
                return True
            ev = self._changed.setdefault(outlet, asyncio.Event())
            if race is not None:
                await race(ev.wait())
            else:
                await ev.wait()

    def release(self, outlet: str, owner: str) -> None:
        if self._owner.get(outlet) != owner:
            return
        self._depth[outlet] -= 1
        if self._depth[outlet] <= 0:
            del self._owner[outlet], self._depth[outlet]
            self._delegates.pop(outlet, None)
            self._poke(outlet)

    def delegate(self, outlet: str, key: str) -> None:
        self._delegates.setdefault(outlet, set()).add(key)
        self._poke(outlet)

    def undelegate(self, outlet: str, key: str) -> None:
        self._delegates.get(outlet, set()).discard(key)


class _Attempt:
    """How a record's next try goes: after the board's off request (`after`), within the
    reset's outlet lock (`locked`), reporting its place in the queue (`position`), on whose
    behalf (`ctx`: the audit's ip and user); `started()` is called just before it is
    sent."""

    def __init__(self, after: Optional["asyncio.Future[int]"] = None, locked: bool = False,
                 position: Optional[Callable[[Optional[int]], None]] = None,
                 ctx: Optional[dict[str, Any]] = None,
                 started: Optional[Callable[[], None]] = None) -> None:
        self.after, self.locked, self.position, self.ctx = after, locked, position, ctx or {}
        self.started = started


class PowerOns:
    """The power-on records and their sending (module docstring)."""

    def __init__(self, env: "BootEnv", store: resetq.PowerOnStore) -> None:
        self.env = env
        self.store = store
        self.locks = OutletLocks()
        self._loops: dict[str, "asyncio.Task[None]"] = {}
        self._wake: dict[str, asyncio.Event] = {}
        # (each waiter is answered by the first try that starts after it came)
        self._waiters: dict[str, list[tuple[int, "asyncio.Future[int]"]]] = {}
        self._tries: dict[str, int] = {}
        self._next: dict[str, _Attempt] = {}
        self._owners: dict[str, str] = {}      # mapping → the job id that owns its record
        self._reread: Optional["asyncio.Task[None]"] = None
        self._restart_wait: dict[str, float] = {}
        self._notified: dict[str, set[str]] = {}
        self.stopping = False
        self.stop_event = asyncio.Event()   # (set when a server stop begins)
        self._stop_until = 0.0

    # ---------------- looking
    def pending(self, mid: str, admin: bool = False) -> Optional[dict[str, Any]]:
        """A mapping's record as the pages show it (never the request: it holds secrets;
        the PDUs' addresses for admins only). How it compares with what its mapping's board
        settings resolve to is worked out now (settings edited since the last try are seen at
        once); an admin is shown the requests only when a re-target is offered — their
        method, PDU, URL fingerprint and body (resetq.shown_request), never the URL."""
        record = self.store.get(mid)
        if record is None:
            return None
        state = record.get("state", "pending")
        owned = mid in self._owners
        try:
            _req, current, cur = self._compare(record)
        except Exception:   # (a damaged record or settings: as the last try saw it)
            current, cur = record.get("current"), None
        current = current if isinstance(current, dict) else {}
        out = {"since": record.get("since"), "job": record.get("job", ""),
               "by": record.get("by", ""), "mapping_name": record.get("mapping_name") or mid,
               "profile": record.get("profile", ""), "tries": record.get("tries", 0),
               "error": record.get("error", ""), "next_try": record.get("next_try"),
               "state": "in_progress" if owned else ("pending" if state == "armed" else state),
               "owned": owned, "token": record.get("token", ""),
               "off_status": record.get("off_status"),
               "mapping_gone": self.env.state.config.get_mapping(mid) is None,
               "current_differs": current.get("why", ""),
               "review": record.get("review", ""), "gen": record.get("gen", 1)}
        if admin:
            out.update({"target": record.get("target", ""),
                        "current_target": current.get("target", "")})
            if cur is not None:   # (a re-target is offered: what the admin confirms)
                key = self.env.state.config.secret_key
                pinned = resetq.HookRequest.from_dict(record.get("request") or {})
                out.update({"request_shown": resetq.shown_request(pinned, key),
                            "current_shown": resetq.shown_request(cur, key),
                            "current_digest": resetq.request_digest(cur, key)})
        return out

    def all_pending(self, admin: bool = False) -> dict[str, dict[str, Any]]:
        return {mid: p for mid in self.store.items() if (p := self.pending(mid, admin))}

    def busy(self) -> bool:
        """Records kept or tries under way (a server stop waits for them)."""
        return bool(self.store.items() or self._loops)

    def counts(self) -> dict[str, int]:
        per: dict[str, int] = {}
        for record in self.store.items().values():
            if record.get("state") != "review":
                target = record.get("target", "")
                per[target] = per.get(target, 0) + 1
        return per

    def stop_budget(self) -> float:
        """How long a server stop waits for the power-on requests kept now: per PDU a
        request (about 3 s) and the admin's gap each (resetq.stop_mode keeps the gap when
        they fit), plus STOP_MIN_S, at most STOP_MAX_S; 0 when none is kept."""
        per = self.counts()
        if not per:
            return 0.0
        gap = float(sect.reset_queue(self.env.section)["gap_s"])
        return min(STOP_MAX_S, STOP_MIN_S + max(n * (gap + 3.0) for n in per.values()))

    def records_for(self, mid: str, outlets: list[str]) -> list[str]:
        """The records a job on `mid` waits for first: its own, and any for its outlets."""
        out = []
        for key, record in self.store.items().items():
            if key == mid or (outlets and record.get("outlet") in outlets):
                out.append(key)
        return out

    # ---------------- the request: pinned, compared with the current board settings
    def current_of(self, record: dict[str, Any]) -> tuple[Optional[list[resetq.HookRequest]],
                                                           str]:
        """What the record's mapping's board settings resolve to now with its values
        ([off, on]), or None and why not."""
        mid = str(record.get("mapping") or "")
        if self.env.state.config.get_mapping(mid) is None:
            return None, "its mapping is gone"
        board, why = self.env.board_or_why(mid)
        if board is None:
            return None, f"its mapping: {why}"
        reset = board["options"]["reset"]
        if reset.get("method") != "webhook" or reset.get("webhook_mode") != "two_step":
            return None, "its mapping's bootloader settings have no two-step webhook reset " \
                         "any more"
        try:
            reqs = resetq.build(reset, board["credentials"], dict(record.get("values") or {}))
        except (LookupError, ValueError) as e:
            return None, f"its mapping's bootloader settings: {e}"
        return reqs, ""

    def _compare(self, record: dict[str, Any]) -> tuple[
            resetq.HookRequest, Optional[dict[str, Any]], Optional[resetq.HookRequest]]:
        """The request to send (the pinned one; a header-only difference adopted), the
        record's `current` (None: the board settings resolve to the pinned request) and their
        current request when an admin may use it instead (a re-target)."""
        pinned = resetq.HookRequest.from_dict(record.get("request") or {})
        reqs, why = self.current_of(record)
        if reqs is None:
            return pinned, {"why": why, "target": ""}, None
        cur = reqs[-1]
        routed = (resetq.routing_header(cur.header) or resetq.routing_header(pinned.header)) \
            and cur.header != pinned.header
        renamed = resetq.header_name(cur.header) != resetq.header_name(pinned.header)
        if (cur.method, cur.url, cur.body) != (pinned.method, pinned.url, pinned.body) \
                or routed or renamed:
            # (the PDU's address only in the admins' fields, never in this text)
            why = ("its mapping's bootloader settings now resolve to another request"
                   + (" (another PDU)" if cur.target != pinned.target else
                      " (another header line)" if routed or renamed else
                      " (the same PDU, another URL, body or method)"))
            return pinned, {"why": why, "target": cur.target}, cur
        if cur.header != pinned.header:   # (a rotated token: adopted by itself)
            pinned = resetq.HookRequest(step=pinned.step, url=pinned.url,
                                        method=pinned.method, body=pinned.body,
                                        header=cur.header)
        return pinned, None, None

    # ---------------- a reset's own record
    async def arm(self, record: dict[str, Any], job_id: str) -> None:
        """Keep a reset's record before its off request goes out (raises OSError); the
        job owns it."""
        self._owners[record["mapping"]] = job_id   # (before the write: no gap for admins)
        try:
            await asyncio.to_thread(self.store.arm, record["mapping"], record)
        except BaseException:
            self._owners.pop(record["mapping"], None)
            raise

    async def disown(self, mid: str, token: str, sent: bool) -> None:
        """The reset gave up before (`sent` False: the record goes) or after its off went
        out (the record stays, retried in the background)."""
        self._owners.pop(mid, None)
        if not sent:
            await asyncio.to_thread(self.store.disarm, mid, token)

    def first(self, record: dict[str, Any], *, after: Optional["asyncio.Future[int]"],
              position: Optional[Callable[[Optional[int]], None]],
              ctx: dict[str, Any], started: Optional[Callable[[], None]] = None
              ) -> "asyncio.Future[int]":
        """A reset's own power-on request (within the reset's outlet lock), sent once the
        board's off request (`after`) has ended; its outcome. A failure goes on in the
        background — the record stays."""
        mid = record["mapping"]
        self._next[mid] = _Attempt(after=after, locked=True, position=position, ctx=ctx,
                                   started=started)
        return self._next_outcome(mid)

    def release_owner(self, mid: str) -> None:
        self._owners.pop(mid, None)

    # ---------------- the retry loops
    def _next_outcome(self, mid: str) -> "asyncio.Future[int]":
        fut: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(mid, []).append((self._tries.get(mid, 0) + 1, fut))
        self._ensure(mid)
        return fut

    def _ensure(self, mid: str) -> None:
        task = self._loops.get(mid)
        if task is None or task.done():
            self._wake[mid] = asyncio.Event()
            task = asyncio.ensure_future(self._loop(mid))
            self._loops[mid] = task
            task.add_done_callback(functools.partial(self._supervise, mid))
        else:
            self._wake[mid].set()

    def _supervise(self, mid: str, task: "asyncio.Task[None]") -> None:
        """A loop that ended by an error is restarted (logged) while its record is kept."""
        if self._loops.get(mid) is task:
            del self._loops[mid]
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        # (one log line per restart interval, which doubles while it keeps failing)
        wait = min(RETRY_MAX_S, self._restart_wait.get(mid, RETRY_FIRST_S / 2) * 2)
        self._restart_wait[mid] = wait
        self.env.state.log(f"bootloader environment: {mid}: the power-on retry loop ended by "
                           f"an error ({type(error).__name__}: {error}); it is restarted in "
                           f"{wait:g} s")
        self._resolve(mid, None, PowerOnFailed(f"{type(error).__name__}"), every=True)
        if self.store.get(mid) is not None:
            asyncio.get_running_loop().call_later(wait, self._ensure, mid)

    def start_all(self) -> None:
        """At a start: every kept record is sent (an armed one was its job's: now the
        background's), before any job runs on its mapping (before_job waits for it); one
        under review waits for an admin."""
        for mid, record in self.store.items().items():
            if record.get("state") != "review":
                self._ensure(mid)
        if self.store.transient and self._reread is None:
            self._reread = asyncio.ensure_future(self._read_again())

    async def _read_again(self) -> None:
        """A store that could not be read: tried again every REREAD_S until it can be."""
        try:
            while self.store.transient:
                await asyncio.sleep(REREAD_S)
                if await asyncio.to_thread(self.store.reload):
                    self.env.state.log("bootloader environment: power-on.json could be read "
                                       "again: its records are sent")
                    self.start_all()
        finally:
            self._reread = None

    async def _loop(self, mid: str) -> None:
        last_ok = 0
        try:
            while True:
                record = self.store.get(mid)
                if record is None:
                    self._resolve(mid, last_ok, None if last_ok else
                                  PowerOnFailed("cancelled by an admin"), every=True)
                    return
                attempt = self._next.pop(mid, None)
                if attempt is None and (mid in self._owners or record.get("state") == "review"):
                    # (its job sends it, or an admin reviews it: looked at again when woken)
                    wake = self._wake.setdefault(mid, asyncio.Event())
                    # (wait_all() cancels the loop: asyncwait, never a lost cancellation)
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncwait.wait_for(wake.wait(), RETRY_FIRST_S)
                    wake.clear()
                    continue
                attempt = attempt or _Attempt(ctx={"ip": "local"})
                n = self._tries[mid] = self._tries.get(mid, 0) + 1
                try:
                    status = await self._attempt(mid, record, attempt)
                except asyncio.CancelledError:
                    raise
                except Exception as e:   # (any failure is a failed try: retried)
                    self._resolve(mid, None, e if isinstance(e, PowerOnFailed)
                                  else PowerOnFailed(f"{type(e).__name__}"), upto=n)
                    if self.stopping:
                        if time.monotonic() >= self._stop_until:
                            return   # (the stop's time is up: kept for the next start)
                        delay = STOP_RETRY_S
                    else:
                        delay = RETRY_MAX_S
                        with contextlib.suppress(Exception):   # (never ends the loop)
                            delay = backoff((self.store.get(mid) or {}).get("tries"))
                            await asyncio.to_thread(self.store.update, mid,
                                                    _next_try(time.time() + delay))
                    wake = self._wake.setdefault(mid, asyncio.Event())
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncwait.wait_for(wake.wait(), delay)
                    wake.clear()
                    continue
                last_ok = status
                self._resolve(mid, status, None, upto=n)
                if self._waiters.get(mid) and self.store.get(mid) is not None:
                    continue   # (a newer record, or a waiter that came during the try)
                self._resolve(mid, status, None, every=True)
                return
        finally:
            self._next.pop(mid, None)
            if self._waiters.get(mid):
                self._resolve(mid, None, PowerOnFailed("the try ended"), every=True)

    def _resolve(self, mid: str, status: Optional[int], error: Optional[BaseException],
                 upto: int = 0, every: bool = False) -> None:
        """Answer the waiters whose first try was `upto` or before (`every`: all)."""
        keep = []
        for need, fut in self._waiters.pop(mid, []):
            if not every and need > upto:
                keep.append((need, fut))
                continue
            if fut.done():
                continue
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(int(status or 0))
        if keep:
            self._waiters[mid] = keep

    async def _attempt(self, mid: str, record: dict[str, Any], attempt: _Attempt) -> int:
        """One try: after the board's off request ended, the pinned request (a rotated
        header adopted), through the queue (ahead, never timed out), within the outlet's
        lock (or the job's that delegated it)."""
        if attempt.after is not None:
            # (a power-on never overtakes its own power-off, whatever in_flight is)
            with contextlib.suppress(Exception):
                await asyncio.shield(attempt.after)
        name = record.get("mapping_name") or mid
        token = record.get("token", "")
        gen = resetq._int(record.get("gen"), 1)   # (a re-target meanwhile: this try is old)
        req, current, _cur = self._compare(record)
        if current != record.get("current") or req.header != (record.get("request") or {}).get(
                "header", ""):
            adopted = req.header != (record.get("request") or {}).get("header", "")

            def change(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
                if old is None or old.get("token") != token \
                        or resetq._int(old.get("gen"), 1) != gen:
                    return old
                new = {**old, "current": current}
                if adopted:
                    new["request"] = {**(old.get("request") or {}), "header": req.header}
                return new
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self.store.update, mid, change)
            if adopted:
                self.env.state.log(f"bootloader environment: {name}: the new header line of "
                                   "the mapping's bootloader settings is used for the kept "
                                   "power-on request (the same URL)")
        error = ""
        status = 0
        outlet = record.get("outlet", "")
        holder = f"power:{mid}"
        held = False
        ctx = {**attempt.ctx, "mapping": mid, "mapping_name": name,
               "job": attempt.ctx.get("job") or record.get("job", "")}
        try:
            if not attempt.locked:
                # (a bounded wait: an outlet held by a running job for long is a failed try,
                # retried later — never a wait on a wait)
                try:
                    held = await asyncio.wait_for(self.locks.acquire(outlet, holder, key=mid),
                                                  OUTLET_WAIT_S)
                except asyncio.TimeoutError:
                    raise PowerOnFailed(f"its outlet is held by a running job (on another "
                                        f"mapping?) for over {OUTLET_WAIT_S:g} s") from None
            status = await self.env.resetq.run(req, position=attempt.position, context=ctx,
                                               priority=True, started=attempt.started)
        except asyncio.CancelledError:
            raise
        except PowerOnFailed as e:
            error = str(e)
        except Exception as e:   # (no answer, a banner instead of HTTP, TLS…: a failed try)
            error = f"no answer ({type(e).__name__})"
        finally:
            if held:
                self.locks.release(outlet, holder)
            if attempt.position is not None:
                attempt.position(None)
        if not error and not 200 <= status < 300:
            error = f"HTTP {status}"
        if not error:
            try:
                await asyncio.to_thread(self.store.disarm, mid, token, gen, True)
            except OSError as e:
                # (switched on, but the record could not be removed: it stays — in memory
                # and on disk — and is sent again until it can be; another power-on of an
                # outlet that is on changes nothing)
                self.env.state.log(f"bootloader environment: {name}: the power-on request "
                                   f"was answered (HTTP {status}), but power-on.json could "
                                   f"not be written ({e}): its record stays, so the request "
                                   "is sent again until the record can be removed")
                raise PowerOnFailed(f"the PDU answered HTTP {status} (the board is on), but "
                                    f"its record could not be removed from power-on.json "
                                    f"({e}): the request is sent again until it can be",
                                    answered=True) from None
            now = self.store.get(mid)
            if now is not None and now.get("token") == token \
                    and resetq._int(now.get("gen"), 1) != gen:
                # (re-targeted while this older request went: the record stays, and the
                # new request is sent next — this answer is not the record's)
                self.env.state.log(f"bootloader environment: {name}: an older power-on "
                                   f"request was answered (HTTP {status}) after a re-target: "
                                   "the re-targeted request is sent now")
                raise PowerOnFailed("re-targeted while an older request went: the new one "
                                    "is sent now", key=mid)
            if resetq._int(record.get("tries")):
                self.env.state.log(f"bootloader environment: {name}: the power-on request "
                                   f"was answered (HTTP {status}) after "
                                   f"{resetq._int(record.get('tries'))} failed tr(ies)")
            self._notified.get(record.get("target", ""), set()).discard(name)
            return status

        def failed(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
            if old is None or old.get("token") != token \
                    or resetq._int(old.get("gen"), 1) != gen:
                return old
            return {**old, "tries": resetq._int(old.get("tries")) + 1, "error": error,
                    "state": "pending" if old.get("state") == "armed" else old.get("state")}
        updated = None
        with contextlib.suppress(OSError):
            updated = await asyncio.to_thread(self.store.update, mid, failed)
        tries = resetq._int((updated or record).get("tries"), 1)
        self.env.state.log(f"bootloader environment: {name}: the power-on request of a "
                           f"two-step reset failed ({error}, try {tries}): the board may be "
                           "powered off; it is retried until it is answered or an admin "
                           "cancels it")
        self._notify(record.get("target", ""), error)
        raise PowerOnFailed(error)

    def _notify(self, target: str, error: str) -> None:
        """One notification per PDU, naming its boards (the notifier's repeat interval
        applies per PDU)."""
        notifier = getattr(self.env.state, "notifier", None)
        if notifier is None:
            return
        names = sorted({r.get("mapping_name") or k for k, r in self.store.items().items()
                        if r.get("target") == target and r.get("tries")})
        text = (f"{len(names) or 1} board(s) may be powered off ({', '.join(names[:10])}"
                f"{'…' if len(names) > 10 else ''}): the power-on request of a two-step reset "
                f"to {target} failed ({error}). It is retried until it is answered; an admin "
                "can send it again or cancel it after checking the boards' power (Settings "
                "→ Bootloader profiles)")
        # (a board newly failing on that PDU is said at once, past the repeat interval)
        seen = self._notified.setdefault(target, set())
        new = set(names) - seen
        key = f"power:{target}" + (f":+{len(seen | new)}" if seen and new else "")
        seen |= new
        with contextlib.suppress(Exception):
            notifier.emit(EVENT, key, target, text,
                          extra={"target": target, "boards": names, "error": error})

    # ---------------- jobs, admins, stops
    async def before_job(self, keys: list[str], outlets: list[str]) -> list[int]:
        """Before a job: the records `keys` (its mapping's, its outlets') are sent now, or
        the tries under way waited for — delegated to the job, which holds their outlets.
        Raises PowerOnFailed (for one under review too)."""
        out = []
        for key in keys:
            record = self.store.get(key)
            if record is None:
                continue
            if record.get("state") == "review":
                raise PowerOnFailed("it was read from a power-on store that could not be "
                                    "parsed and waits for an admin's review (send or cancel "
                                    "it in Settings → Bootloader profiles)", key=key)
            outlet = record.get("outlet", "")
            if outlet in outlets:
                self.locks.delegate(outlet, key)
            try:
                out.append(await self._next_outcome(key))
            except PowerOnFailed as e:
                raise PowerOnFailed(str(e), key=key) from None
            finally:
                self.locks.undelegate(outlet, key)
        return out

    async def retry(self, mid: str, ctx: dict[str, Any]) -> int:
        """An admin: send it again now (on the admin's behalf in the audit). Raises
        PowerOnBusy (its reset's job sends it), KeyError (nothing kept), PowerOnFailed."""
        record = self.store.get(mid)
        if record is None:
            raise KeyError(mid)
        if mid in self._owners:
            raise PowerOnBusy("the reset's job is sending it (its wait has not ended yet)")
        if record.get("state") == "review":
            # (a store that can't be written doesn't keep the request from being sent: the
            # try needs no write; the record stays under review if it fails)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self.store.update, mid, lambda old: {
                    **old, "state": "pending"} if old else old)
        self._next[mid] = _Attempt(ctx=ctx)
        return await self._next_outcome(mid)

    async def adopt(self, mid: str, token: str, expect: str) -> tuple[str, str]:
        """An admin: the board settings' current request replaces the pinned one — only the
        record (`token`) and the request (`expect`: resetq.request_digest) the admin saw;
        the record's generation grows, so a try of the older request under way never
        removes it. Old and new target returned (for the audit). Raises PowerOnBusy,
        PowerOnStale, KeyError, PowerOnFailed (the settings resolve to nothing, or the
        record can't be written)."""
        record = self.store.get(mid)
        if record is None:
            raise KeyError(mid)
        if mid in self._owners:
            raise PowerOnBusy("the reset's job is sending it (its wait has not ended yet)")
        if record.get("token") != token:
            raise PowerOnStale("this power-on request was replaced meanwhile: look again")
        reqs, why = self.current_of(record)
        if reqs is None:
            raise PowerOnFailed(why)
        on = reqs[-1]
        if resetq.request_digest(on, self.env.state.config.secret_key) != expect:
            raise PowerOnStale("the bootloader settings changed since the page showed them: "
                               "look again")
        old_target = record.get("target", "")

        def change(old: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
            if old is None or old.get("token") != token:
                return old
            return {**old, "request": on.to_dict(), "target": on.target,
                    "outlet": resetq.outlet_of(reqs), "current": None, "state": "pending",
                    "gen": resetq._int(old.get("gen"), 1) + 1}
        try:
            new = await asyncio.to_thread(self.store.update, mid, change)
        except OSError as e:
            raise PowerOnFailed(f"the power-on store could not be written: {e}; nothing was "
                                "changed or sent") from None
        if new is None or new.get("request", {}).get("url") != on.url:
            raise KeyError(mid)   # (it went meanwhile: nothing was re-targeted)
        return old_target, on.target

    async def cancel(self, mid: str, token: str) -> bool:
        """An admin checked the board's power: the record goes (its loop ends) — only the
        one the admin saw (`token`). Raises PowerOnBusy while its reset's job owns it,
        PowerOnStale when `token` is not the record's (a newer one came meanwhile)."""
        record = self.store.get(mid)
        if record is None:
            return False
        if mid in self._owners:
            raise PowerOnBusy("a reset is under way: its power-on request goes when its wait "
                              "ends (stopping the job sends it too)")
        if record.get("token") != token:
            raise PowerOnStale("this power-on request was replaced meanwhile: look again")
        await asyncio.to_thread(self.store.update, mid, lambda _old: None)
        wake = self._wake.get(mid)
        if wake is not None:
            wake.set()
        return True

    def begin_stop(self) -> None:
        """A server stop: no new power-off; the kept power-on requests go now — beside
        the rest of the stop —, with the admin's gap when they fit the stop's budget
        (stop_budget), retried until it ends (wait_all may give them more)."""
        self.stopping = True
        self.stop_event.set()   # (every reset in its off_s wait sends its power-on now)
        budget = self.stop_budget()
        self._stop_until = time.monotonic() + budget
        self.env.resetq.stop_mode(self.counts(), budget - STOP_MIN_S)
        for mid, record in self.store.items().items():
            if record.get("state") != "review" and mid not in self._owners:
                self._ensure(mid)

    async def wait_all(self, limit: float = 0.0) -> None:
        """At the very end of a server stop (the jobs, mappings and ports have stopped):
        the power-on requests not answered yet, for the budget of what is left now
        (stop_budget; `limit` instead, when given), on top of the time they had since the
        stop began; a record not answered by then stays for the next start."""
        budget = limit or self.stop_budget()
        if not budget:
            return
        self._stop_until = max(self._stop_until, time.monotonic() + budget)
        for mid, record in self.store.items().items():   # (the jobs are stopped now)
            self._owners.pop(mid, None)
            if record.get("state") != "review":
                self._ensure(mid)
        tasks = [t for t in self._loops.values() if not t.done()]
        if not tasks:
            return
        wait = limit or max(0.0, self._stop_until - time.monotonic())
        self.env.state.log(f"bootloader environment: {len(tasks)} power-on request(s) under "
                           f"way: the stop waits for them (at most {wait:.0f} s)")
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), wait)
        left = [k for k, r in self.store.items().items() if r.get("state") != "review"]
        if left:
            self.env.state.log(f"bootloader environment: {len(left)} power-on request(s) not "
                               "answered at the stop: they are sent first at the next start")
