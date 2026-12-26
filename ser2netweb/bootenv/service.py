"""The bootloader environment's jobs (AppState.bootenv), on the console's jobs
(sequences/jobs.py: start_custom holds the port, audits, logs, keeps the transcript on
disk, tells the hooks):

    job = state.bootenv.start_pull(mid, who)                       # a snapshot
    job = state.bootenv.start_apply(mid, who, Source(...), mode="merge")
    job = state.bootenv.start_var(mid, who, "bootdelay", "3")      # get / set / delete
    bulk = state.bootenv.start_bulk(who, [Target(...)], ...)

An apply: reach the prompt (device.Console.reach), probe, read the environment (kept as
the "backup" snapshot), plan (plan.make_plan: the pre-checks; a problem stops it before
anything is written), write (method A, B or C), the protected variables written back,
read all of it back and compare with what was meant (a difference stops it before
saveenv), saveenv (its answer checked; tried once more after a failure), then optionally
reset and compare again. The job's result has it all under "bootenv" (the plan, the
probe, the backup and after snapshots, the read-back's differences, whether it is stored).

The mapping is marked dirty (kept on disk, written before the first change to the board's
RAM environment: a crash, a kill or a power cut of the server leaves it too) for as long
as the board's RAM environment may hold changes that are not stored. The mark goes when
saveenv stored them, when they were rolled back (and checked), when a job reset the board
or found it running Linux (each of these only on evidence about the same board: its
serial# / ethaddr, clear_for), or when an admin cleared it; while it is there no job runs
saveenv on the mapping (it would store those changes too), also after a restart. A job
that fails or is stopped after its first RAM change and before saveenv was sent is rolled
back: the board is reset when its board settings have a way to (RAM is then the stored
environment), else what differs from the backup is put back; a stop of the server (the
job cancelled) leaves the mark. A job that sent saveenv and did not get its answer says
the stored environment is unknown and how to recover (never "nothing was stored"): its
RAM holds the only good copy, so its mark ("save_unknown") stops every reset of this
feature's on that board — asked for, silent, a reset first, a rollback's — until it is
stored or someone acknowledges the loss (ack_unsaved), and every later job says so. One
whose saveenv stored it and that failed later (the check after a reset) says so. While a
job waits for saveenv's answer the mapping is not restarted (wait_saved): closing the
port drops DTR and RTS, which reset a board wired for it. No job resets a board unless
an admin set a reset in the mapping's board settings (none by default: a preview in
3.6.0).

Where the settings come from (3.8.0, #251): how a board is reached and talks — prompt,
autoboot stop, reset, pacing, Linux login, the custom templates, the secrets — is the
mapping's board (board.py), filled with the built-in settings, for every job (pull,
single variable, apply, factory, bulk, the reset queue, method C); a mapping whose board
is of type none has no bootloader, and every job on it is refused (no_bootloader). A
profile gives what an apply writes and its profile-only options (board.PROFILE_ONLY);
one of the other type than the board's (a custom profile on a U-Boot board) is refused.

Who may do what is the web layer's (web/routes/bootenv.py); this trusts its caller.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import csv
import hashlib
import http.client
import io
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from ..config import console_encoding
from ..sequences.engine import Options, Session, StepFailed
from ..sequences.jobs import Bulk, Job, JobRefused, Who
from ..sequences.model import Sequence, SequenceError
from ..i18n import _
from ..sequences.regexwork import LIMIT_S as REGEX_LIMIT_S
from ..sequences.regexwork import POOL as REGEX_POOL
from ..sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable, check_params
from . import board as boardmod
from . import envtext
from . import power as powermod
from . import resetq
from . import section as sect
from .device import KILL_LINE, Console
from .plan import Plan, Probe, differences, make_plan, verify, volatile_of
from .profile import (HOOK_URLS, default_options, params_of, parse_profile, placeholders,
                      resolve_values, resolved_vars)
from .snapshots import Snapshots, identity_of

if TYPE_CHECKING:
    from ..state import AppState

KIND = "bootenv"                 # the jobs' kind
SNAP_DIR = "bootenv"             # data folder
BULK_MAX = 256
BULK_CONCURRENCY = 16            # a bulk's boards talked to at once
CLAIM_WAIT_S = 600.0             # a bulk by serial#: for every board's identity
SAVE_HOLD_S = 90.0               # a mapping's restart waits this long for saveenv's answer
STOP_SAVE_S = 30.0               # a server stop, for every saveenv under way
POWER_FILE = "power-on.json"     # (in SNAP_DIR) power-on requests not answered yet
QUIET_RESET_S = 60.0             # no reset within this long of someone's input
UNSAVED = ("saveenv's outcome on this board is unknown (it was sent and did not report "
           "success), so its RAM environment may be the only good copy: do not reset — run "
           "a pull, or retry saveenv (the apply again, or saveenv at the console)")
SCOPE_ROLE = "bootenv-apply"     # (the role of a scoped token's Who: web/routes/bootenv.py)
BULKS_KEEP = 50
CSV_MAX_BYTES = 1024 * 1024
CSV_ROWS_MAX = 10000
CSV_LINE_MAX = 64 * 1024
CSV_FIELD_MAX = 1024
OPS = ("pull", "apply", "factory", "get", "set", "delete")
NO_BOOTLOADER = "this mapping has no bootloader configured"
STEPS = ("reach", "probe", "backup", "check", "write", "verify", "save", "reboot")


@dataclass
class Source:
    """What an apply writes: a saved profile (`name`), the mapping's default environment
    (`default`), or variables given whole (a file's, `vars`; `base` names a profile whose
    profile-only options — method, protected variables, ... — are used)."""
    kind: str = "profile"          # profile, default, file
    name: str = ""
    vars: dict[str, str] = field(default_factory=dict)
    base: str = ""
    text_name: str = ""            # the uploaded file's name (shown)


def same_board(a: Optional[dict[str, str]], b: Optional[dict[str, str]]) -> Optional[bool]:
    """Are two identities the same board? True / False by serial# and ethaddr (what both
    have), None when they have none in common to compare."""
    seen = False
    for k in ("serial#", "ethaddr"):
        x, y = (a or {}).get(k), (b or {}).get(k)
        if x and y:
            if x != y:
                return False
            seen = True
    return True if seen else None


def _board_text(identity: Optional[dict[str, str]]) -> str:
    return ", ".join(f"{k} {v}" for k, v in (identity or {}).items()
                     if k in ("serial#", "ethaddr") and v)


class Claims:
    """A bulk run by serial#: which board reported which serial#. Every board reads its
    identity first and waits here until all of them did (or failed); a serial# reported
    by two boards stops both before either writes (cloned environments share one)."""

    def __init__(self) -> None:
        self.serials: dict[str, set[str]] = {}
        self.expected: Optional[int] = None
        self.done: set[str] = set()   # the mappings that reported, or ended without
        self.all_in = asyncio.Event()

    def _check(self) -> None:
        if self.expected is not None and len(self.done) >= self.expected:
            self.all_in.set()

    def arrive(self, mid: str, serial: str) -> None:
        self.serials.setdefault(serial, set()).add(mid)
        self.done.add(mid)
        self._check()

    def gone(self, mid: str) -> None:
        """A board that ended before it read its identity (failed, stopped, refused before
        its job began: also told when its job's task ends)."""
        self.done.add(mid)
        self._check()

    def expect(self, n: int) -> None:
        self.expected = n
        self._check()

    def others(self, mid: str, serial: str) -> list[str]:
        return sorted(self.serials.get(serial, set()) - {mid})


@dataclass
class Target:
    """One board of a bulk run: a mapping and its values, or (by serial#) the rows the
    board picks its values from by the serial# it reports."""
    mapping: str
    values: dict[str, str] = field(default_factory=dict)
    by_serial: Optional[dict[str, dict[str, str]]] = None


class BootEnv:
    def __init__(self, state: AppState) -> None:
        self.state = state
        data_dir = getattr(state, "data_dir", None)
        self.snapshots: Optional[Snapshots] = (Snapshots(os.path.join(data_dir, SNAP_DIR))
                                               if data_dir else None)
        self._bulks: OrderedDict[str, Bulk] = OrderedDict()
        self._gate: Optional[asyncio.Semaphore] = None
        self._dirty: dict[str, dict[str, Any]] = {}
        # each mapping's status against its default environment, with what it was worked
        # out from (status_of: the newest snapshot, the default, its profile, the board)
        self._status: dict[str, tuple[Any, str]] = {}
        # mappings whose job waits for saveenv's answer (set when it came)
        self._saving: dict[str, asyncio.Event] = {}
        # the webhook resets' queue per PDU and the power-on requests not answered yet
        # (resetq.py): a board is never left powered off
        self.resetq = resetq.ResetQueue(lambda: sect.reset_queue(self.section),
                                        self._audit_request)
        self.power = powermod.PowerOns(self, resetq.PowerOnStore(
            os.path.join(data_dir, SNAP_DIR, POWER_FILE) if data_dir else None))
        supervisor = getattr(state, "supervisor", None)
        if supervisor is not None and hasattr(supervisor, "before_stop"):
            supervisor.before_stop = self.wait_saved

    async def load(self) -> None:
        """At start: the snapshots of mappings that are gone, the index of each mapping's
        newest one; the dirty marks (also those of a job that was writing when the server
        stopped)."""
        if self.snapshots is None:
            return
        ids = {m.id for m in self.state.config.mappings} | \
            {m.id for m in getattr(getattr(self.state, "saved", None), "mappings", [])}
        gone = await asyncio.to_thread(self.snapshots.prune, ids)
        await asyncio.to_thread(self.snapshots.index)
        self._dirty = await asyncio.to_thread(self.snapshots.marks)
        for key, info in self._dirty.items():
            why = {"writing": "a job was writing its RAM environment when ser2netweb stopped",
                   "default_env": "U-Boot started with its default environment",
                   "unreadable": "its mark could not be read"}.get(
                info.get("state", ""), "a job left its RAM environment changed and not stored")
            board = _board_text(info.get("identity"))
            self.state.log(f"bootloader environment: {info.get('mapping', key)}"
                           + (f" ({board})" if board else "") + f" is marked dirty ({why}): "
                           "no job saves that board's environment until it is reset")
        if gone:
            self.state.log(f"bootloader environment: the snapshots of {gone} mapping(s) that "
                           "no longer exist were deleted")
        # power-on requests of two-step resets not answered when ser2netweb stopped: sent
        # now, before any job runs on those mappings (power_on_first waits for them); a
        # store that can't be read is an alarm (webhook jobs refused until an admin says
        # so); the folder is the owner's only (the pinned requests hold secret headers;
        # one that is not there yet is made so with the first record: PowerOnStore._write)
        store = self.power.store
        await asyncio.to_thread(store.lock_folder)
        for mid, record in (await asyncio.to_thread(store.load)).items():
            self.state.log(f"bootloader environment: {record.get('mapping_name') or mid}: a "
                           "power-on request of a two-step reset was not answered before "
                           "ser2netweb stopped: it is sent now")
        if store.unreadable:
            self.power_alarm(store.unreadable)
        self.power.start_all()

    def power_alarm(self, why: str) -> None:
        """power-on.json could not be read: logged loudly and notified (power.py)."""
        text = (f"{why}: a board may have been left powered off by a two-step reset. The "
                "jobs that can reset a board by webhook are refused until an admin has "
                "checked the boards' power and acknowledged it (Settings → Bootloader "
                "profiles, or DELETE /api/v1/bootenv/power-on/unreadable)")
        self.state.log(f"bootloader environment: ALARM: {text}")
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            with contextlib.suppress(Exception):
                notifier.emit(powermod.EVENT, "power:unreadable", "-", text)

    # ---------------- webhook resets (resetq.py)
    def _audit_request(self, req: resetq.HookRequest, outcome: str,
                       ctx: dict[str, Any]) -> None:
        """Every webhook request: its target, step and outcome (audit log)."""
        mapping = ctx.get("mapping_name") or ctx.get("mapping") or "?"
        job = f" (job {ctx['job']})" if ctx.get("job") else ""
        self.state.audit(ctx.get("ip") or "local", "bootenv_reset_request",
                         f"{mapping}: {req.step} request to {req.target}: {outcome}{job}",
                         user=ctx.get("user") or "")

    def hook_bound(self) -> float:
        """The longest a webhook request may take, its wait in the queue included (a
        request whose answer never comes - a hung name lookup - fails then; it runs on and
        frees its target's slot when it ends)."""
        return float(sect.reset_queue(self.section)["wait_max_s"]) \
            + resetq.REQUEST_TIMEOUT_S + 5

    def power_pending(self, mid: str, admin: bool = False) -> Optional[dict[str, Any]]:
        """A two-step reset's power-on request for this mapping not answered yet (no
        secrets; the PDU's address for admins): the mapping is marked until it is."""
        return self.power.pending(mid, admin)

    async def power_on_first(self, mid: str, outlets: list[str]) -> list[int]:
        """Before a job on `mid` (holding `outlets`): the power-on requests kept for it or
        its outlets are sent (or the tries under way waited for); their HTTP statuses.
        Raises StepFailed when one fails again (the job does nothing else)."""
        keys = self.power.records_for(mid, outlets)
        try:
            return await self.power.before_job(keys, outlets)
        except powermod.PowerOnFailed as e:
            key = e.key or mid   # (the record's mapping: maybe another one on this outlet)
            record = self.power.store.get(key) or {}
            m = self.state.config.get_mapping(key)
            name = m.name if m else record.get("mapping_name") or key
            whose = "" if key == mid else f" (kept for mapping “{name}”, on the same outlet)"
            raise StepFailed("reset", f"the power-on request of an earlier two-step reset is "
                                      f"still not answered{whose} ({e}): the board may be "
                                      "powered off, so nothing else was done. It is retried "
                                      "in the background; an admin can send it again or "
                                      f"cancel it after checking the board's power (“{name}”'s "
                                      "bootloader pane, Settings → Bootloader profiles, or "
                                      f"POST / DELETE /api/v1/mappings/{key}/bootenv/power-on)"
                                      ) from None

    def unreadable_refusal(self) -> str:
        return (f"{self.power.store.unreadable}: a board may have been left powered off by a "
                "two-step reset, so no job that can reset a board by webhook runs until an "
                "admin has checked the boards' power and acknowledged it (Settings → "
                "Bootloader profiles, or DELETE /api/v1/bootenv/power-on/unreadable)")

    async def wait_power_on(self, limit: float = 0.0) -> None:
        """At a server stop (after the jobs were stopped): power.PowerOns.wait_all."""
        await self.power.wait_all(limit)

    # ---------------- looking
    @property
    def section(self) -> dict[str, Any]:
        return self.state.config.bootenv

    def profile(self, name: str) -> Optional[dict[str, Any]]:
        return sect.profile(self.section, name)

    def default_of(self, mid: str) -> Optional[dict[str, Any]]:
        """The mapping's default environment (without its board), None when it has none."""
        return sect.default_of(self.section, mid)

    # ---------------- the mapping's board (board.py)
    def board_kind(self, mid: str) -> str:
        """none, uboot or custom."""
        return boardmod.kind_of(boardmod.of(self.section, mid))

    def board_or_why(self, mid: str) -> tuple[Optional[dict[str, Any]], str]:
        """The mapping's board with every setting filled in, or None and why no job can
        use it (type none; settings this version can't read)."""
        raw = boardmod.of(self.section, mid)
        if boardmod.kind_of(raw) == "none":
            return None, NO_BOOTLOADER
        why = boardmod.problem(raw)
        if why:
            return None, f"the bootloader settings of this mapping can't be used: {why}"
        return boardmod.parse_board(raw, raw), ""

    def usable_board(self, mid: str) -> dict[str, Any]:
        """board_or_why's board. Raises JobRefused: no_bootloader (type none), invalid."""
        board, why = self.board_or_why(mid)
        if board is None:
            raise JobRefused("no_bootloader" if why == NO_BOOTLOADER else "invalid", why)
        return board

    def type_problem(self, mid: str, item: dict[str, Any]) -> str:
        """Why the profile `item` can't run on the mapping's board ("" when it can): a
        profile of the other type (a custom one on a U-Boot board)."""
        return sect.type_problem(self.board_kind(mid), item)

    # ---------------- a board's RAM environment changed and not stored (dirty)
    # A mark belongs to a board on a mapping: it keeps the board's identity (serial#,
    # ethaddr, board) when the job had read it. A saving job is refused when a mark
    # concerns its board: the mapping's own mark unless it names another board, and a mark
    # on any other mapping that names this board (USB adapters that came back in another
    # order). Another board's mark found on a mapping is kept beside the new one (a slot).
    def dirty_of(self, mid: str) -> Optional[dict[str, Any]]:
        return self._dirty.get(mid)

    def concerns(self, mid: str, identity: Optional[dict[str, str]]
                 ) -> list[tuple[str, dict[str, Any]]]:
        """The marks that concern the board `identity` on mapping `mid` (module text)."""
        out = []
        for key, info in self._dirty.items():
            same = same_board(info.get("identity"), identity)
            if info.get("mapping", key.split("@")[0]) == mid:
                if same is not False:
                    out.append((key, info))
            elif same:
                out.append((key, info))
        return out

    def foreign(self, mid: str, identity: Optional[dict[str, str]]
                ) -> list[tuple[str, dict[str, Any]]]:
        """The marks on mapping `mid` that name another board."""
        return [(k, i) for k, i in self._dirty.items()
                if i.get("mapping", k.split("@")[0]) == mid
                and same_board(i.get("identity"), identity) is False]

    def _info(self, mid: str, job: Job, detail: str, state: str,
              identity: Optional[dict[str, str]]) -> dict[str, Any]:
        return {"since": round(time.time(), 3), "job": job.id, "by": job.who.label,
                "detail": detail[:300], "state": state, "mapping": mid,
                "identity": {k: v for k, v in (identity or {}).items()
                             if k in ("serial#", "ethaddr", "board", "board_name") and v}}

    async def _write_mark(self, key: str, info: dict[str, Any]) -> None:
        mid, _sep, slot = key.partition("@")
        if self.snapshots is not None:
            await asyncio.to_thread(self.snapshots.mark, mid, info, slot)

    async def mark_dirty(self, mid: str, job: Job, detail: str, *, state: str = "left",
                         required: bool = False,
                         identity: Optional[dict[str, str]] = None) -> None:
        """Mark the board on the mapping dirty (on disk). `state` "writing": the job's own
        mark before its first RAM change (quiet; `required`: StepFailed "precheck" when it
        can't be kept on disk — nothing is written then); "left": the changes stay;
        "default_env": U-Boot started with its default environment (not loaded)."""
        info = self._info(mid, job, detail, state, identity)
        own = self._dirty.get(mid)
        try:
            named = own is not None and any((own.get("identity") or {}).get(k)
                                            for k in ("serial#", "ethaddr"))
            if own is not None and named and same_board(own.get("identity"),
                                                        identity) is not True:
                # (another board's mark on this mapping — or one that names a board this
                # mark can't be matched with: kept beside, under its slot, never lost)
                slot = hashlib.sha256(json.dumps(own.get("identity"), sort_keys=True)
                                    .encode()).hexdigest()[:12]
                await self._write_mark(f"{mid}@{slot}", own)
                self._dirty[f"{mid}@{slot}"] = own
            await self._write_mark(mid, info)
        except (OSError, ValueError) as e:
            if required:
                raise StepFailed("precheck", "the unsaved-changes mark can't be kept on "
                                             f"disk ({e}): nothing was written") from None
        self._dirty[mid] = info
        if state == "writing":
            return
        job.transcript.add("note", "this board is marked: saveenv's outcome is unknown — no "
                                   "reset of this feature's until it is stored"
                           if state == "save_unknown" else
                           "this mapping is marked dirty: no saveenv until the board is reset")
        self.state.log(f"bootloader environment: {mid}: the board's RAM environment is "
                       f"changed and not stored ({detail[:200]})")

    async def put_mark(self, mid: str, info: dict[str, Any]) -> None:
        """A mark as it was (a rollback put back an environment an earlier job left
        dirty)."""
        self._dirty[mid] = dict(info)
        with contextlib.suppress(OSError, ValueError):
            await self._write_mark(mid, dict(info))

    def mark_now(self, mid: str, job: Job, detail: str,
                 identity: Optional[dict[str, str]] = None, state: str = "left") -> None:
        """mark_dirty without waiting (a job being cancelled: its own mark is on disk
        already, this tells why)."""
        info = self._info(mid, job, detail, state, identity)
        self._dirty[mid] = info
        if self.snapshots is not None:
            with contextlib.suppress(OSError, ValueError):
                self.snapshots.mark(mid, info)

    async def _drop(self, key: str, why: str, quiet: bool) -> bool:
        info = self._dirty.pop(key, None)
        if info is None:
            return False
        mid, _sep, slot = key.partition("@")
        if self.snapshots is not None:
            with contextlib.suppress(OSError, ValueError):
                await asyncio.to_thread(self.snapshots.unmark, mid, slot)
        if not quiet:
            board = _board_text(info.get("identity"))
            self.state.log(f"bootloader environment: {mid}" + (f" ({board})" if board else "")
                           + f": no longer marked dirty ({why})")
        return True

    async def clear_dirty(self, mid: str, why: str, who: Optional[Who] = None) -> bool:
        """An admin's clear (`who`): every mark on the mapping; else the mapping's own."""
        keys = [k for k, i in self._dirty.items()
                if i.get("mapping", k.split("@")[0]) == mid] if who is not None else [mid]
        done = False
        for key in keys:
            info = self._dirty.get(key) or {}
            done = await self._drop(key, why, quiet=who is None and
                                    info.get("state") == "writing") or done
        if who is not None and done:
            self.state.audit(who.ip, ("api_" if who.rest else "") + "bootenv_dirty_clear",
                             f"{mid}: {why}", user=who.label)
        return done

    async def clear_for(self, mid: str, identity: Optional[dict[str, str]], why: str) -> bool:
        """The marks this board's environment being stored, put back or reset clears: only
        on evidence about the same board — a mark that names it (serial# / ethaddr), or a
        mark on this mapping that names no board. A mark that names another board, or any
        board while this one is not known, stays."""
        done = False
        for key, info in list(self._dirty.items()):
            named = any((info.get("identity") or {}).get(k) for k in ("serial#", "ethaddr"))
            here = info.get("mapping", key.split("@")[0]) == mid
            if same_board(info.get("identity"), identity) is True or (here and not named):
                done = await self._drop(key, why, quiet=info.get("state") == "writing") or done
        return done

    def unsaved(self, mid: str, identity: Optional[dict[str, str]]) -> Optional[dict[str, Any]]:
        """A mark that says saveenv's outcome on this board is unknown (its RAM environment
        may be the only good copy), if any concerns it."""
        return next((i for _k, i in self.concerns(mid, identity)
                     if i.get("state") == "save_unknown"), None)

    async def wait_saved(self, mid: str) -> None:
        """Before a mapping's runner stops (engine/supervisor.py): while a job on it waits
        for saveenv's answer, wait for it (at most SAVE_HOLD_S): closing the port drops
        DTR and RTS, which reset a board wired for a DTR/RTS reset in the middle of the
        write (a single-copy environment then comes back with a bad CRC)."""
        done = self._saving.get(mid)
        if done is None:
            return
        self.state.log(f"bootloader environment: {mid}: a job waits for saveenv's answer; "
                       "the mapping stops when it came")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(done.wait(), SAVE_HOLD_S)

    def save_wait_budget(self) -> float:
        """What a server stop adds to the engine's own limit (runtime.stop_engine), so the
        engine's own steps keep theirs: the saveenv answers waited for before the jobs stop
        (STOP_SAVE_S, while a job waits for one: wait_stop_first) and the power-on
        requests' tail at the very end (power.stop_budget, while any is kept:
        wait_power_on)."""
        saving = any(not e.is_set() for e in self._saving.values())
        return (STOP_SAVE_S if saving else 0.0) + self.power.stop_budget()

    async def wait_stop_first(self) -> None:
        """At a server stop, right after power.begin_stop (every reset in its off_s wait
        sends its power-on at once, the kept ones go): every job that waits for saveenv's
        answer gets it, at most STOP_SAVE_S in all, before the jobs are stopped — closing
        its port mid-write drops DTR/RTS, a reset. The power-on requests go on meanwhile
        and after (their tail ends the stop: wait_power_on). A saveenv that did not answer
        by then is cut off with its job (its board stays marked)."""
        events = [e for e in self._saving.values() if not e.is_set()]
        if not events:
            return
        self.state.log(f"bootloader environment: {len(events)} job(s) wait for saveenv's "
                       f"answer: the stop waits for it (at most {STOP_SAVE_S:g} s)")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events)), STOP_SAVE_S)

    def get_bulk(self, bid: str) -> Optional[Bulk]:
        """A bulk run (its finished jobs as their summaries: nothing else of them stays)."""
        group = self._bulks.get(bid)
        if group is not None:
            for j in list(group.jobs):
                if isinstance(j, Job) and not j.running:
                    group.ended(j)
        return group

    def listing(self, mapping_id: str = "") -> list[dict[str, Any]]:
        return [s for s in self.state.sequences.listing(mapping_id) if s.get("kind") == KIND]

    def profile_part(self, mid: str, name: str = "") -> tuple[dict[str, Any], str]:
        """The profile whose profile-only options (method, protected variables, ...) a
        pull, a single variable or an apply of a text uses, and its name: the one named
        (LookupError when there is none; SequenceError when it is of another type than
        the board), else the mapping's default environment's (when it can run there),
        else the built-in ones ("")."""
        kind = self.board_kind(mid)
        item = self.profile(name) if name else None
        if name and item is None:
            raise LookupError(_("no profile is named {0}").format(repr(name)))
        if name and item is not None:
            why = sect.problem(item) or self.type_problem(mid, item)
            if why:
                raise SequenceError("profile", why)
            return sect.normalized(item), name
        d = self.default_of(mid)
        item = self.profile(d["profile"]) if d else None
        if item is None or sect.problem(item) or self.type_problem(mid, item):
            return {"type": kind if kind != "none" else "uboot", "vars": {}, "params": [],
                    "options": default_options(), "credentials": {}}, ""
        return sect.normalized(item), d["profile"] if d else ""

    def connection_profile(self, mid: str, name: str = "") -> dict[str, Any]:
        """What a pull or a single variable runs with: the mapping's board (JobRefused
        when it has none) with profile_part's profile-only options (board.merged)."""
        board = self.usable_board(mid)
        return boardmod.merged(self.profile_part(mid, name)[0], board)

    # ---------------- the board against its default environment
    def default_problem(self, mid: str) -> str:
        """Why the mapping's default environment can't be used ("" when it can, or there
        is none)."""
        d = self.default_of(mid)
        if d is None:
            return ""
        item = self.profile(d.get("profile", ""))
        if item is None:
            return _("no profile is named {0}").format(repr(d.get("profile")))
        return sect.problem(item) or self.type_problem(mid, item)

    def default_diff(self, mid: str, board_vars: dict[str, str]
                     ) -> tuple[Optional[list[dict[str, Any]]], str]:
        """How a board's variables differ from the mapping's default environment (what a
        return to it would change: in merge mode only its variables; the protected and
        U-Boot's runtime ones left out), or None and why it can't be told."""
        d = self.default_of(mid)
        if d is None:
            return None, _("this mapping has no default environment")
        why = self.default_problem(mid)
        if why:
            return None, why
        try:
            item, _vals, wanted, _x = self.resolve(mid, Source("default"), None, partial=True)
        except (SequenceError, LookupError) as e:
            return None, str(e)
        return differences(wanted, d.get("mode") or "merge", board_vars,
                           item.get("options") or {}), ""

    async def status_of(self, mid: str, dumps: Optional[dict[str, str]] = None) -> str:
        """The mapping's bootloader status: "" (type none), no_default, problem (the
        default can't be used: its profile is gone, can't be read or is of the other type
        than the board — also before any snapshot), unread (no snapshot yet), same or
        differs (its newest snapshot against its default environment, as default_diff
        tells). Kept with what it was worked out from: a profile is checked and a snapshot
        read again only when a newer one came or the default, its profile or the board's
        type changed. `dumps`: the profiles' JSON, kept across the calls of one listing."""
        kind = self.board_kind(mid)
        if kind == "none":
            return ""
        d = self.default_of(mid)
        if d is None:
            return "no_default"
        found = self.snapshots.latest_of(mid) if self.snapshots is not None else None
        dumps = {} if dumps is None else dumps
        name = d.get("profile", "")
        if name not in dumps:
            dumps[name] = json.dumps(self.profile(name), sort_keys=True, default=str)
        key = (found[0] if found is not None else None,
               json.dumps(d, sort_keys=True, default=str), dumps[name], kind)
        cached = self._status.get(mid)
        if cached is not None and cached[0] == key:
            return cached[1]
        if self.default_problem(mid):
            status = "problem"
        elif found is None:
            status = "unread"
        else:
            snap = await asyncio.to_thread(self.snapshots.read, found[1])   # type: ignore[union-attr]
            if snap is None:
                return "unread"
            diff, why = self.default_diff(mid, snap.get("vars") or {})
            status = "problem" if why else ("differs" if diff else "same")
        self._status[mid] = (key, status)
        return status

    def marked(self, mid: str) -> bool:
        """Is any unsaved-changes mark on this mapping (its own, or another board's)?"""
        return any(i.get("mapping", k.split("@")[0]) == mid for k, i in self._dirty.items())

    async def rows(self) -> dict[str, dict[str, Any]]:
        """Every mapping's {type, status, dirty} (the dashboard's rows: status_of)."""
        dumps: dict[str, str] = {}
        out = {}
        for m in list(self.state.config.mappings):
            out[m.id] = {"type": self.board_kind(m.id),
                         "status": await self.status_of(m.id, dumps),
                         "dirty": self.marked(m.id)}
        for mid in [k for k in self._status if k not in out]:
            del self._status[mid]
        return out

    # ---------------- what an apply writes
    def resolve(self, mid: str, source: Source, values: Any, *, partial: bool = False
                ) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, Any]]:
        """(profile, its values, the variables filled in, the default environment's
        settings when that is the source). The profile as stored (a job runs it with the
        mapping's board: start_apply). Raises SequenceError / LookupError."""
        extra: dict[str, Any] = {}
        if source.kind == "default":
            d = self.default_of(mid)
            if d is None:
                raise LookupError(_("this mapping has no default environment"))
            if not isinstance(d.get("expect") or {}, dict):   # (a hand edit: never ignored)
                raise SequenceError("expect", _("must be a JSON object"))
            source = Source("profile", d["profile"])
            values = d.get("values") or {}
            extra = d
        if source.kind == "profile":
            item = self.profile(source.name)
            if item is None:
                raise LookupError(_("no profile is named {0}").format(repr(source.name)))
            why = sect.problem(item)
            if why:
                raise SequenceError("profile", why)
            item = sect.normalized(item)
            vals = resolve_values(item, values, partial=partial)
            return item, vals, resolved_vars(item, vals), extra
        # a text, a file, a snapshot's variables: written exactly as they are ({name} is no
        # parameter there)
        base, _name = self.profile_part(mid, source.base)
        item = copy.deepcopy(base)
        item["vars"] = dict(source.vars)
        item["params"] = []
        parse_profile(item, item)   # (checks the variables)
        if values not in (None, {}):
            raise SequenceError("values", _("a text or a file is written as it is: it has "
                                            "no parameters"))
        return item, {}, dict(source.vars), extra

    # ---------------- starting
    def _mapping(self, mid: str) -> Any:
        m = self.state.config.get_mapping(mid)
        if m is None:
            raise JobRefused("not_found", "no such mapping")
        return m

    def _options(self, item: dict[str, Any]) -> Options:
        o = item.get("options") or {}
        return Options(char_delay=float(o.get("char_delay_ms") or 0) / 1000,
                       line_delay=float(o.get("line_delay_ms") or 0) / 1000)

    def _start(self, mid: str, title: str, who: Who, body: Any, item: dict[str, Any],
               params: Optional[dict[str, str]] = None) -> Job:
        self._mapping(mid)
        return self.state.sequences.start_custom(mid, title, body, who, options=self._options(item),
                                                 kind=KIND, params=params or {})

    def start_pull(self, mid: str, who: Who, *, profile: str = "", reset: bool = False,
                   ack_unsaved: bool = False) -> Job:
        """Read the board's environment into a snapshot (kind "pull"); the board is reset
        (when it shows no prompt) only when `reset` (and _Run.may_reset allows it)."""
        self._mapping(mid)
        try:
            item = self.connection_profile(mid, profile)
            name = self.profile_part(mid, profile)[1]
        except (LookupError, SequenceError) as e:
            raise JobRefused("invalid", str(e)) from None

        async def body(session: Session, job: Job) -> dict[str, Any]:
            run = _Run(self, session, job, item, {}, reset=reset, ack_unsaved=ack_unsaved,
                       profile_name=name)
            return await run.guard(run.pull)

        return self._start(mid, "Read the bootloader environment", who, body, item)

    async def start_apply(self, mid: str, who: Who, source: Source, *, values: Any = None,
                          mode: str = "merge", method: str = "auto",
                          reboot_verify: Optional[bool] = None, save: Optional[bool] = None,
                          reset: Optional[bool] = None, force: bool = False,
                          ram_addr: str = "", expect: Optional[dict[str, str]] = None,
                          bulk: str = "", by_serial: Optional[dict[str, dict[str, str]]] = None,
                          title: str = "", reset_first: bool = False,
                          claims: Optional[Claims] = None, ack_unsaved: bool = False,
                          new_board: bool = False) -> Job:
        """Apply (module docstring). Raises JobRefused, SequenceError, LookupError."""
        self._mapping(mid)
        board = self.usable_board(mid)
        if by_serial is not None:   # (the values come with the board's serial#)
            item, vals, wanted, extra = self.resolve(mid, source, {}, partial=True)
        else:
            item, vals, wanted, extra = self.resolve(mid, source, values)
        why = self.type_problem(mid, item)
        if why:
            raise SequenceError("profile", why)
        if by_serial is None:
            await check_patterns(item, vals)
        # (what the caller itself gave: the reset webhook's parameters, _Run)
        given = {k: v for k, v in vals.items() if (values or {}).get(k) not in (None, "")} \
            if by_serial is None and source.kind == "profile" else {}
        unused = sorted(str(k) for k, v in values.items() if v not in (None, "")) \
            if source.kind == "default" and isinstance(values, dict) else []
        # (what the profile writes, with the board's connection settings)
        item = boardmod.merged(item, board)
        if source.kind == "default":
            mode = extra.get("mode") or "merge"
            ram_addr = ram_addr or extra.get("ram_addr") or ""
            # (the admin's identity keys can't be replaced by the caller's)
            expect = {**(expect or {}), **(extra.get("expect") or {})} or None
        # (the profile the job applies, as resolved: a kept power-on request names it)
        name = (extra.get("profile") if source.kind == "default" else
                source.name if source.kind == "profile" else
                self.profile_part(mid, source.base)[1]) or ""
        what = {"default": "the default environment “{0}”".format(extra.get("profile")),
                "file": f"“{source.text_name or 'a text'}”"}.get(source.kind,
                                                                f"“{source.name}”")
        title = title or ("Factory reset" + (f" and {what}" if wanted else "")
                          if mode == "factory" else f"Apply {what} ({mode})")
        args: dict[str, Any] = {"mode": mode, "method": method, "reboot_verify": reboot_verify,
                                "save": save, "force": force, "ram_addr": ram_addr,
                                "expect": expect, "source": source, "by_serial": by_serial,
                                "bulk": bulk, "reset_first": reset_first}

        async def body(session: Session, job: Job) -> dict[str, Any]:
            run = _Run(self, session, job, item, vals, reset=reset, claims=claims,
                       ack_unsaved=ack_unsaved, new_board=new_board, profile_name=name,
                       given=given)
            run.stays_linux = (method if method and method != "auto" else
                               item["options"].get("method")) == "C"
            if unused:
                run.out["warnings"].append(
                    f"the values given ({', '.join(unused[:8])}) were not used: the default "
                    "environment has its own (name its profile to apply it with others)")
            return await run.guard(lambda: run.apply(wanted, **args))

        job = self._start(mid, title, who, body, item, params=vals)
        if bulk:
            job.bulk = bulk
        return job

    def start_var(self, mid: str, who: Who, name: str, value: Optional[str] = None, *,
                  op: str = "get", save: bool = True, force: bool = False, profile: str = "",
                  reset: Optional[bool] = None, ack_unsaved: bool = False) -> Job:
        """One variable: get, set (`value`) or delete. The name is strict
        (envtext.safe_name) and a read never types it (it is picked from printenv)."""
        if not envtext.safe_name(name):
            raise JobRefused("invalid", _("{0} is no variable name that can be named "
                                          "(letters, digits and _ . : / + @ % , # -, not a - "
                                          "or # first)").format(repr(name[:80])))
        self._mapping(mid)
        try:
            item = self.connection_profile(mid, profile)
            pname = self.profile_part(mid, profile)[1]
        except (LookupError, SequenceError) as e:
            raise JobRefused("invalid", str(e)) from None
        if op == "get":
            async def body(session: Session, job: Job) -> dict[str, Any]:
                run = _Run(self, session, job, item, {}, reset=bool(reset),
                           ack_unsaved=ack_unsaved, profile_name=pname)
                return await run.guard(lambda: run.get(name))
            return self._start(mid, f"Read {name}", who, body, item)
        wanted = {name: value if op == "set" and value is not None else ""}
        if envtext.has_control(wanted[name]):
            raise JobRefused("invalid", _("a value with a line break or another control "
                                          "character can't be written through the console"))
        title = f"Set {name}" if op == "set" else f"Delete {name}"

        async def body2(session: Session, job: Job) -> dict[str, Any]:
            run = _Run(self, session, job, item, {}, reset=reset, ack_unsaved=ack_unsaved,
                       profile_name=pname)
            return await run.guard(lambda: run.apply(wanted, mode="merge", method="auto",
                                                     save=save, force=force, single=True))
        return self._start(mid, title, who, body2, item)

    async def start_bulk(self, who: Who, source: Source, targets: list[Target], **kw: Any
                         ) -> Bulk:
        """One apply on many boards; every target checked first (a bad one refuses the
        whole run: JobRefused "invalid" with rows)."""
        if not targets:
            raise JobRefused("invalid", _("no mapping to run on"))
        if len(targets) > BULK_MAX:
            raise JobRefused("invalid", _("at most {0} mappings at once").format(BULK_MAX))
        rows, seen = [], set()
        # (a bulk by serial#: its boards share the rows, checked once)
        checked: dict[int, Optional[SequenceError]] = {}
        for n, t in enumerate(targets):
            await asyncio.sleep(0)   # (many boards: the others get their turn)
            problem = ""
            usable, why_not = self.board_or_why(t.mapping)
            if self.state.config.get_mapping(t.mapping) is None:
                problem = _("no mapping has the id {0}").format(repr(t.mapping))
            elif t.mapping in seen:
                problem = _("this mapping is listed twice")
            elif usable is None:
                problem = why_not
            else:
                try:
                    if t.by_serial is not None:
                        item, _v, _w, _e = self.resolve(t.mapping, source, {}, partial=True)
                        if source.kind == "profile":
                            key = id(t.by_serial)
                            if key not in checked:
                                checked[key] = await _rows_problem(item, t.by_serial)
                            bad = checked[key]
                            if bad is not None:
                                raise bad
                    else:
                        item, vals, _w, _e = self.resolve(t.mapping, source, t.values)
                        await check_patterns(item, vals)
                    why = self.type_problem(t.mapping, item)
                    if why:
                        raise SequenceError("profile", why)
                except (SequenceError, LookupError) as e:
                    problem = str(e)
            seen.add(t.mapping)
            if problem:
                rows.append({"row": n, "mapping": t.mapping, "error": problem})
        if rows:
            raise JobRefused("invalid", _("some mappings or values are not right"), rows=rows)
        title = {"default": "Return to the default environment",
                 "file": f"Apply “{source.text_name or 'a text'}”"}.get(
            source.kind, f"Apply “{source.name}”")
        group = Bulk(title, who)
        claims = Claims() if any(t.by_serial is not None for t in targets) else None
        started = 0
        for t in targets:
            try:
                job: Job | dict[str, Any] = await self.start_apply(
                    t.mapping, who, source, values=t.values, bulk=group.id,
                    by_serial=t.by_serial, claims=claims, **kw)
                started += 1
                task = getattr(job, "task", None)
                if claims is not None and task is not None:
                    # (a job that ends before its body ran — the port busy, the mapping
                    # gone, stopped first — tells the others too: they don't wait for it)
                    task.add_done_callback(lambda _t, c=claims, mid=t.mapping: c.gone(mid))
            except (JobRefused, SequenceError, LookupError) as e:
                m = self.state.config.get_mapping(t.mapping)
                refused = Job(self.state.sequences, KIND, t.mapping, m.name if m else t.mapping,
                              title, who, bulk=group.id)
                refused.state = "failed"
                refused.result = {"state": "failed", "reason": getattr(e, "code", "invalid"),
                                  "detail": str(e), "step": None, "bytes_sent": 0}
                refused.ended = refused.started
                job = refused.status(steps=False)
            group.jobs.append(job)
        if claims is not None:
            claims.expect(started)
        self._bulks[group.id] = group
        while len(self._bulks) > BULKS_KEEP:
            self._bulks.popitem(last=False)
        self.state.audit(who.ip, ("api_" if who.rest else "") + "bootenv_bulk",
                         f"{title} on {len(group.jobs)} mappings (bulk {group.id})",
                         user=who.label)
        return group

    def stop_bulk(self, bid: str, who: Who) -> Optional[Bulk]:
        group = self._bulks.get(bid)
        if group is None:
            return None
        for j in group.running_jobs():
            self.state.sequences.stop(j.id, who)
        return group

    def gate(self) -> asyncio.Semaphore:
        if self._gate is None:
            self._gate = asyncio.Semaphore(BULK_CONCURRENCY)
        return self._gate

    async def snapshot(self, mid: str, kind: str, env: envtext.EnvText, job: Job,
                       version: str = "", required: bool = False) -> Optional[dict[str, Any]]:
        """Keep a snapshot; None when it can't be kept (`required`: StepFailed "precheck",
        nothing was written yet)."""
        if self.snapshots is None:
            return None
        m = self.state.config.get_mapping(mid)
        try:
            return await asyncio.to_thread(
                self.snapshots.save, mid, m.name if m else mid, kind, env.vars, by=job.who.label,
                job=job.id, version=version, size=env.size, multiline=env.multiline,
                unsafe=env.unsafe, notes=env.notes)
        except OSError as e:
            job.transcript.add("note", f"the snapshot could not be kept: {e}")
            if required:
                raise StepFailed("precheck", "the backup snapshot can't be kept on disk "
                                             f"({e.strerror or e}): nothing was written") from None
            return None


def parse_rows_csv(text: str, param_names: set[str], lookup: Any
                   ) -> tuple[list[Target], str]:
    """A bulk run's boards from CSV: a header row with "mapping" (a mapping's id or name;
    `lookup` gives the id) or "serial#" (the board's serial number: every mapping listed in
    `mappings` picks its row by it), and the parameters' names; a row per board. Returns
    (targets for "mapping", key); for "serial#" the targets carry by_serial and no mapping
    (the caller adds the mappings). Raises SequenceError naming the row."""
    if len(text.encode("utf-8", "replace")) > CSV_MAX_BYTES:
        raise SequenceError("csv", _("is larger than {0} KiB").format(CSV_MAX_BYTES // 1024))
    text = text.lstrip("\ufeff").replace("\0", "")
    lines = text.split("\n")
    if len(lines) > CSV_ROWS_MAX + 1:
        raise SequenceError("csv", _("has more than {0} rows").format(CSV_ROWS_MAX))
    if any(len(line) > CSV_LINE_MAX for line in lines):
        raise SequenceError("csv", _("has a line longer than {0} characters").format(
            CSV_LINE_MAX))
    # the separator: the one of , ; tab the header row has most of (no sniffing: it can
    # take very long on a crafted line)
    head_line = lines[0]
    sep = max((",", ";", "\t"), key=head_line.count)
    try:
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=sep)
                if any(c.strip() for c in r)]
    except csv.Error as e:
        raise SequenceError("csv", _("is not CSV that can be read: {0}").format(e)) from None
    if any(len(c) > CSV_FIELD_MAX for r in rows for c in r):
        raise SequenceError("csv", _("has a field longer than {0} characters").format(
            CSV_FIELD_MAX))
    if not rows:
        raise SequenceError("csv", _("is empty: a header row (mapping or serial#, and the "
                                     "parameters' names), then a row per board"))
    head = [h.strip() for h in rows[0]]
    key = "mapping" if "mapping" in head else ("serial#" if "serial#" in head else
                                               ("serial#" if "serial" in head else ""))
    if not key:
        raise SequenceError("csv", _("row 1: the header needs a column named “mapping” or "
                                     "“serial#”"))
    col = "mapping" if key == "mapping" else ("serial#" if "serial#" in head else "serial")
    unknown = [h for h in head if h and h != col and h not in param_names]
    if unknown:
        raise SequenceError("csv", _("row 1: not a parameter: {0}").format(
            ", ".join(unknown)))
    targets: list[Target] = []
    serials: dict[str, dict[str, str]] = {}
    for n, row in enumerate(rows[1:], 2):
        values = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(head) if h}
        ref = values.pop(col, "")
        values = {k: v for k, v in values.items() if v != ""}
        if key == "mapping":
            mid = lookup(ref)
            if mid is None:
                raise SequenceError("csv", _("row {0}: no mapping has the id or name "
                                             "{1}").format(n, repr(ref)))
            targets.append(Target(mid, values))
        else:
            if not ref:
                raise SequenceError("csv", _("row {0}: no serial#").format(n))
            if ref in serials:
                raise SequenceError("csv", _("row {0}: the serial# {1} is listed "
                                             "twice").format(n, repr(ref)))
            serials[ref] = values
    if key == "serial#":
        targets = [Target("", by_serial=serials)]
    return targets, key


# ------------------------------------------------------------------ one job's work
class _Run:
    """The work of one job on its session (module docstring)."""

    def __init__(self, env: BootEnv, session: Session, job: Job, item: dict[str, Any],
                 values: dict[str, str], *, reset: Optional[bool] = None,
                 claims: Optional[Claims] = None, ack_unsaved: bool = False,
                 new_board: bool = False, profile_name: str = "",
                 given: Optional[dict[str, str]] = None) -> None:
        self.env, self.s, self.job = env, session, job
        self.item = item
        self.values = values
        self.options = copy.deepcopy(item.get("options") or default_options())
        # (with what the job's own commands set: loady's filesize)
        self.options["volatile"] = volatile_of(self.options)
        self.reset = reset
        self.reset_ok = False      # (this job may reset the board: decided when it starts)
        self.claims = claims
        self.claimed = False
        self.gated = False
        self.holds_gate = False    # (one of the bulk's BULK_CONCURRENCY turns)
        self.stays_linux = False   # (method C: the board's boot is not stopped)
        self.extra: Optional[Session] = None   # (after a stop: the rollback's session)
        m = env.state.config.get_mapping(job.mapping_id)
        self.encoding = console_encoding(m.options) if m is not None else "utf-8"
        baud = m.serial.baudrate if m is not None else 115200
        self.custom = item.get("custom") if item.get("type") == "custom" else None
        # the reset webhook's parameters: the mapping's default environment's values (an
        # admin's), an admin's own (or the provisioning scope's: `given`) on top; never an
        # operator's, who would choose the outlet that is switched. A parameter's default
        # nobody chose only fills a gap: it never replaces the mapping's outlet
        own = (env.default_of(job.mapping_id) or {}).get("values")
        hook = dict(own) if isinstance(own, dict) else {}
        if job.who.role in ("admin", SCOPE_ROLE):
            hook = {**values, **hook, **(given or {})}
        self.con = Console(session, self.options, item.get("credentials") or {}, values,
                           self.encoding, custom=self.custom, baud=baud, hook_values=hook)
        self.con.webhook_reset = self.webhook_reset   # (through the reset queue)
        self.cancelled = False
        self.out: dict[str, Any] = {"op": "", "warnings": []}
        self.backup: Optional[envtext.EnvText] = None
        self.probe: Optional[Probe] = None
        self.plan: Optional[Plan] = None
        self.prior_dirty: Optional[dict[str, Any]] = None   # (the mark before this job's)
        self.identity: Optional[dict[str, str]] = None      # (the board's, from the backup)
        self.ack_unsaved = ack_unsaved   # (a reset may lose a RAM copy saveenv left unknown)
        self.power_restored = -1         # (a kept power-on request restored power: _reach)
        self.boot_stopped = False        # (... and that boot was stopped already)
        self.held_outlets: list[str] = []   # (the outlets this job holds: power.OutletLocks)
        self.profile_name = profile_name    # (the profile the job applies, as resolved)
        self.new_board = new_board       # (an admin: a never-saved board's "bad CRC" is fine)
        self.resynced = False
        job.steps_total = len(STEPS)

    def step(self, name: str, **progress: Any) -> None:
        self.job.step = STEPS.index(name)
        self.job.progress = {"phase": name, **progress}
        self.s.transcript.add("step", f"{name}" + (f" ({progress})" if progress else ""))

    def _others(self) -> tuple[list[str], float, str]:
        """Who else may use the board: the writers connected now (network clients, web
        consoles that type to it, UDP), and how long ago anyone but a bootloader
        environment job last sent it something (seconds; inf: never) and who (the bridge's
        inputs: a client, a console, a console job — also one that has left)."""
        mid = self.job.mapping_id
        try:
            writers = self.env.state.sequences.writers(mid).get("writers") or []
        except Exception:
            writers = []
        busy = [str(w.get("label")) for w in writers
                if w.get("kind") in ("client", "udp", "console")]
        runner = self.env.state.supervisor.get_runner(mid)
        inputs = dict(getattr(runner, "inputs", None) or {})
        # (a bootloader environment job leaves the board at its prompt: its own writes
        # are left out)
        for who, at in reversed(list(inputs.items())):
            if not who.startswith(KIND + " "):
                return busy, max(0.0, time.monotonic() - at), who
        return busy, float("inf"), ""

    def may_reset(self) -> tuple[bool, bool, str]:
        """(may this job reset a board whose prompt answered but is not the bootloader's,
        may it reset one that does not answer, why not). A prompt that answered means
        nothing runs: asked for (reset true) yes, refused (false) no, not said only when
        nobody else may be using the board. A board that does not answer may be running
        someone's command: only when this job was asked to (reset true), nobody is
        connected, and nobody sent it anything for QUIET_RESET_S."""
        unsaved = self.env.unsaved(self.job.mapping_id, self.identity)
        if unsaved is not None and not self.ack_unsaved:
            # (a failed or unanswered saveenv: no reset of this feature's, asked or not,
            # until someone acknowledges that the RAM copy may be lost)
            return False, False, UNSAVED + "; acknowledge (ack_unsaved: true) to reset anyway"
        busy, idle, who = self._others()
        if busy:
            why = "someone else uses the board (" + ", ".join(busy[:3]) + ")"
        elif idle < QUIET_RESET_S:
            why = (f"the console was used {idle:.0f} s ago ({who}): no reset within "
                   f"{QUIET_RESET_S:g} s of someone's input")
        else:
            why = ""
        if self.reset is False:
            return False, False, "this job was asked not to reset the board"
        if self.reset is None:
            if why:
                self.out["warnings"].append(f"not reset: {why}; ask for a reset to do it "
                                            "anyway")
            return not why, False, (why + "; " if why else "") + \
                "ask for a reset (reset: true) to reset it anyway, once it surely runs nothing"
        return True, not why, why

    async def guard(self, work: Any) -> dict[str, Any]:
        """Run `work`; a failure becomes the job's failed result with what is known (also
        an unexpected error: the result is never lost), after the rollback (H1) and the
        logout of a login it made. A cancellation (the server stops: jobs.stop_all cancels
        what did not end in time) is handled as a failure that can't wait: the dirty mark
        written before the first RAM change stays, with why; then it goes on."""
        try:
            try:
                # (a two-step reset's power-on request still kept here goes first: the
                # board may be powered off)
                await self._power_first()
                return await work()
            except Exception as e:   # (StepFailed, and a bug's: the result is kept)
                if self.claims is not None and not self.claimed:
                    self.claimed = True
                    self.claims.gone(self.job.mapping_id)
                failure = self.s.failure or (e if isinstance(e, StepFailed) else
                                             StepFailed("failed", f"{type(e).__name__}: {e}"))
                stopped = failure.reason == "stopped"
                self.s.transcript.add("error", failure.detail)
                await self._after_failure()
                return {"state": "stopped" if stopped else "failed", "reason": failure.reason,
                        "detail": failure.detail, "step": self.job.step, "bootenv": self.out}
        except asyncio.CancelledError:
            self._cancelled()
            raise
        finally:
            if not self.cancelled:
                with contextlib.suppress(Exception):
                    con = self._fresh()
                    if con.script:   # (method C was cut off: its here-document, its file)
                        with contextlib.suppress(Exception):
                            await con.end_script()
                    if (self.extra is not None or con.unsure) and con.logged_in \
                            and not self.resynced:
                        # (the stop may have cut a line off, or a reset command that
                        # restarted nothing left the login open)
                        await con.resync()
                    await con.logout()
            if self.out.get("save_sent") and not self.out.get("stored"):
                # (saveenv may still run on the board: the quiet window starts now)
                runner = self.env.state.supervisor.get_runner(self.job.mapping_id)
                inputs = getattr(runner, "inputs", None)
                if isinstance(inputs, dict):
                    key = f"saveenv unanswered (job {self.job.id})"
                    inputs.pop(key, None)
                    inputs[key] = time.monotonic()
            if self.extra is not None:
                with contextlib.suppress(Exception):
                    await self.extra.close()
            self._release_outlets()   # (also when cancelled: never left held)

    def _cancelled(self) -> None:
        """The job is cancelled (the server stops): nothing more is sent; the RAM
        environment may hold changes nobody stored, so the mapping stays marked dirty."""
        self.cancelled = True
        if self.claims is not None:
            self.claims.gone(self.job.mapping_id)
        o = self.out
        if o.get("written") and not o.get("stored") and not o.get("rolled_back"):
            detail = ("ser2netweb stopped while the job was " + (
                "waiting for saveenv's answer (the stored environment is unknown)"
                if o.get("save_sent") else "writing or rolling back the RAM environment"))
            o.update({"dirty": True, "note": detail + (
                f": {UNSAVED}" if o.get("save_sent") else ": reset the board before saving")})
            self.job.transcript.add("note", detail + ": this mapping stays marked dirty")
            self.env.mark_now(self.job.mapping_id, self.job, detail, self.identity,
                              state="save_unknown" if o.get("save_sent") else "left")

    # ---------------- webhook resets (resetq.py)
    def _ctx(self) -> dict[str, Any]:
        """Who and what a webhook request is for (its audit record)."""
        m = self.env.state.config.get_mapping(self.job.mapping_id)
        return {"ip": self.job.who.ip, "user": self.job.who.label, "job": self.job.id,
                "mapping": self.job.mapping_id, "mapping_name": m.name if m else ""}

    def _job_outlets(self) -> list[str]:
        """The outlets a webhook reset of the mapping's board switches (with the default
        environment's values; sorted: locks are taken in order)."""
        out: set[str] = set()
        reset = (self.item.get("options") or {}).get("reset") or {}
        if reset.get("method") == "webhook":
            with contextlib.suppress(LookupError, ValueError):
                out.add(resetq.outlet_of(resetq.build(
                    reset, self.item.get("credentials") or {}, self.con.hook_values)))
        return sorted(out)

    def _can_webhook(self) -> bool:
        """Whether this job may reset its board by webhook (the mapping's board's reset)."""
        return ((self.item.get("options") or {}).get("reset") or {}).get(
            "method") == "webhook"

    async def _hold_outlets(self) -> None:
        """The outlets this job's resets switch, held for the whole job: another mapping on
        the same outlet (one board, two consoles) never cuts its power meanwhile."""
        locks = self.env.power.locks
        for outlet in self._job_outlets():
            holder = locks.holder(outlet)
            if holder and holder != self.job.id:
                self.s.transcript.add("note", "another job on a mapping that switches the same "
                                              "outlet is running (one board, two consoles?): "
                                              "this one waits for it")
            await locks.acquire(outlet, self.job.id, race=self.s.race)
            self.held_outlets.append(outlet)

    def _release_outlets(self) -> None:
        for outlet in self.held_outlets:
            self.env.power.locks.release(outlet, self.job.id)
        self.held_outlets = []

    async def _power_first(self) -> None:
        """Before anything else: the outlets held; an unreadable power-on store refuses a
        job that can reset by webhook; the power-on requests kept for this mapping (or its
        outlets) go first (the job waits for their answer — a stop ends the wait, not the
        request); once one restored power, the board's boot is caught as after a reset
        (_reach)."""
        await self._hold_outlets()
        power = self.env.power
        if power.store.unreadable and self._can_webhook():
            raise StepFailed("reset", self.env.unreadable_refusal())
        if not power.records_for(self.job.mapping_id, self.held_outlets):
            return
        self.s.transcript.add("note", "a power-on request of an earlier two-step reset is "
                                      "still kept for this board: it is sent first (the job "
                                      "waits for its answer; a stop ends the wait, not the "
                                      "request)")
        self.job.progress = {**(self.job.progress or {}), "power_on": "waiting"}
        mark = self.s.inbox.end
        await self.con.warm_up()
        power_on = asyncio.ensure_future(self.s.race(self.env.power_on_first(
            self.job.mapping_id, self.held_outlets)))
        try:
            # (the PDU may answer long after it switched: the boot is stopped meanwhile)
            if not self.stays_linux:
                self.boot_stopped = await self.con.stop_beside(power_on, mark)
            statuses = await power_on
        except BaseException:
            power_on.cancel()
            await asyncio.wait({power_on})
            raise
        finally:
            self.job.progress = {k: v for k, v in (self.job.progress or {}).items()
                                 if k != "power_on"}
        if statuses:
            self.s.transcript.add("note", f"the kept power-on request answered HTTP "
                                          f"{statuses[-1]}: the board's boot is caught as "
                                          "after a reset")
            self.power_restored = mark

    def _reset_budget(self) -> float:
        """The longest a reset of the board may legally take (a rollback's limit): a
        two-step webhook's two requests (queue included), its time without power, the
        autoboot wait and the settling."""
        o = self.options
        r = o.get("reset") or {}
        boot = float((o.get("autoboot") or {}).get("timeout_s") or 30) \
            + float(r.get("settle_s") or 0) + 30
        if r.get("method") != "webhook":
            return max(120.0, boot)
        hooks = self.env.hook_bound() * (2 if r.get("webhook_mode") == "two_step" else 1)
        return hooks + float(r.get("off_s") or 0) + boot

    def _queue_pos(self, ahead: Optional[int]) -> None:
        """The job's place in the reset queue, in its progress (and its transcript once);
        nothing once the job has ended (a power-on request it left runs on)."""
        if not self.job.running:
            return
        progress = {k: v for k, v in (self.job.progress or {}).items() if k != "queue"}
        if ahead is not None:
            progress["queue"] = ahead
            if ahead and not getattr(self, "_queued_said", False):
                self._queued_said = True
                self.s.transcript.add("note", f"reset: waiting in the reset queue for its "
                                              f"PDU ({ahead} request(s) before it)")
        self.job.progress = progress

    async def _hook(self, req: resetq.HookRequest, started: Optional[Any] = None,
                    handle: Optional[dict[str, Any]] = None) -> int:
        """A webhook request through the queue; a stop of the job ends its wait there (a
        request already sent runs on: its future in `handle`). Raises StepFailed."""
        what = "the reset webhook" if req.step == "single" else f"the {req.step} request"
        try:
            status = await self.con.s.race(self.env.resetq.run(
                req, position=self._queue_pos, started=started, context=self._ctx(),
                handle=handle), timeout=self.env.hook_bound())
        except resetq.QueueTimeout as e:
            raise StepFailed("reset", str(e)) from None
        except (OSError, ValueError, http.client.HTTPException, asyncio.TimeoutError) as e:
            # (the type only: the text may hold the URL, a secret)
            raise StepFailed("reset", f"{what} failed: {type(e).__name__}") from None
        finally:
            self._queue_pos(None)
        if not 200 <= status < 300:
            raise StepFailed("reset", f"{what} answered HTTP {status}"
                             + (" (a redirect is not followed)" if 300 <= status < 400 else ""))
        return status

    def _say_values(self, reset: dict[str, Any]) -> None:
        """Which parameter values a webhook reset uses (the outlet, say), in the
        transcript."""
        cred = self.item.get("credentials") or {}
        texts = [str(reset.get(k) or "") for k in ("webhook_body", "off_body", "on_body")] \
            + [str(cred.get(k) or "") for k in HOOK_URLS]
        used = sorted(set().union(*(placeholders(t) for t in texts)))
        if used:
            self.con.note("reset: the webhook's parameters: " + ", ".join(
                f"{k}={self.con.hook_values.get(k, '')}" for k in used))

    async def webhook_reset(self, started: Any = None) -> None:
        """The board's webhook reset (Console.reset_board): one request, or a power-off
        request, the board's wait and a power-on request — pinned in its record before the
        off goes out and always sent once the off went (power.py). `started()` is called
        just before the request that brings the power back goes."""
        r = self.options.get("reset") or {}
        try:
            reqs = resetq.build(r, self.item.get("credentials") or {}, self.con.hook_values)
        except (LookupError, ValueError) as e:
            raise StepFailed("reset", f"the reset webhook: {e}") from None
        if len(reqs) == 1:
            self._say_values(r)
            status = await self._hook(reqs[0], started=started)
            self.con.note(f"reset: the webhook answered HTTP {status}")
            return
        power = self.env.power
        if power.stopping:   # (no board is switched off once a server stop began)
            raise StepFailed("reset", "ser2netweb is stopping, so no board is powered off now: "
                                      "the board was not reset")
        off, on = reqs
        self._say_values(r)
        mid = self.job.mapping_id
        m = self.env.state.config.get_mapping(mid)
        outlet = resetq.outlet_of(reqs)
        holder = power.locks.holder(outlet)
        if holder and holder != self.job.id:
            self.con.note("reset: another reset of the same outlet (another mapping's) is "
                          "under way: this one waits for it")
        # (one job on an outlet at a time, across mappings — usually held for the whole job
        # already; a stop ends this wait)
        await power.locks.acquire(outlet, self.job.id, race=self.con.s.race)
        try:
            record = resetq.record_of(
                mapping=mid, mapping_name=m.name if m else mid,
                profile=self.profile_name, values=self.con.hook_values, on=on,
                outlet=outlet, job=self.job.id, by=self.job.who.label)
            handle: dict[str, Any] = {}
            wait = float(r.get("off_s", resetq.OFF_S_DEFAULT))
            try:
                try:
                    await power.arm(record, self.job.id)
                except OSError as e:
                    raise StepFailed("reset", f"the power-on request can't be kept on disk "
                                              f"({e}), so the board was not powered "
                                              "off") from None
                try:
                    status = await self._hook(off, handle=handle)
                except StepFailed as e:
                    if "fut" in handle and e.reason == "reset" and " answered HTTP 4" in e.detail:
                        # (a definite refusal: the PDU most likely switched nothing)
                        self.con.note("reset: the PDU refused the power-off request, so the "
                                      "board was most likely not switched off; its power-on "
                                      "request goes all the same")
                    raise
                self.con.note(f"reset: the power-off request answered HTTP {status}; power on "
                              f"in {wait:g} s")
                # (a server stop ends the wait at once: the power-on goes first — a shorter
                # time without power beats a board left off)
                if not power.stop_event.is_set():
                    with contextlib.suppress(asyncio.TimeoutError):
                        await self.con.s.race(asyncio.wait_for(power.stop_event.wait(), wait))
                if power.stop_event.is_set():
                    self.con.note("reset: ser2netweb is stopping: the power-on request goes "
                                  "now")
            except BaseException:
                # (stopped, failed or cancelled after the off went out: the on goes anyway,
                # once the off has ended; before it went out: the record goes)
                if "fut" in handle:
                    await self._power_on(record, handle["fut"], quiet=True)
                else:
                    with contextlib.suppress(Exception):
                        await power.disown(mid, record["token"], sent=False)
                raise
            await self._power_on(record, handle["fut"], started=started)
        finally:
            power.locks.release(outlet, self.job.id)

    async def _power_on(self, record: dict[str, Any], after: "asyncio.Future[int]",
                        quiet: bool = False, started: Any = None) -> None:
        """The reset's power-on request: once the board's off request has ended, ahead in
        the queue. The job waits for its answer — a stop ends the job's wait, never the
        request (`quiet`: the job already ended by a stop or a failure: waited for a while,
        then left to the background). A failure goes on being retried in the background;
        it is said, and raised unless `quiet`."""
        power = self.env.power
        mid = record["mapping"]
        self.con.note("reset: the power-on request goes once the power-off request has ended "
                      "(a stop of the job does not cut it off)")
        outcome = power.first(record, after=after, position=self._queue_pos, ctx=self._ctx(),
                              started=started)
        try:
            if quiet:
                status = await asyncio.wait_for(asyncio.shield(outcome),
                                                resetq.REQUEST_TIMEOUT_S + 20)
            else:
                status = await self.con.s.race(asyncio.shield(outcome))
        except powermod.PowerOnFailed as e:
            self.out["power_on_pending"] = True
            text = (f"the power-on request: {e}" if e.answered else
                    f"the power-on request failed ({e}): the board may be powered off — it is "
                    "retried in the background until it is answered; an admin can send it "
                    "again or cancel it after checking the board's power")
            self.con.note(f"reset: {text}")
            if not quiet:
                raise StepFailed("reset", text) from None
            self.out["warnings"].append(text)
            return
        except asyncio.TimeoutError:
            self.out["power_on_pending"] = True
            text = ("the power-on request is not answered yet: it goes on in the background "
                    "until it is")
            self.con.note(f"reset: {text}")
            self.out["warnings"].append(text)
            return
        finally:
            power.release_owner(mid)
            self._queue_pos(None)
        self.con.note(f"reset: the power-on request answered HTTP {status}")

    def _fresh(self) -> Console:
        """The console on a session that is not stopped (a stopped job still rolls back
        and logs out, on its own port: the hold lasts until the job's body returns)."""
        if self.s.failure is None:
            return self.con
        if self.extra is None:
            self.extra = Session(self.s.link, self.s.inbox, options=self.s.options,
                                 transcript=self.s.transcript, on_sent=self.s.on_sent,
                                 regex_pool=self.s.regex)
            self.extra.start()
        self.con.s = self.extra
        return self.con

    async def _after_failure(self) -> None:
        """What a failure leaves on the board, said and (when RAM was changed and nothing
        was sent to storage yet) undone."""
        o = self.out
        backup = o.get("backup")
        snap = f" {backup}" if backup else ""
        mid = self.job.mapping_id
        if o.get("stored"):
            if o.get("reboot_default_env"):
                o["storage"] = "not loaded"
                o["note"] = ("saveenv reported success, but after the reset U-Boot started "
                             "with its default environment (bad CRC): the stored copy is "
                             "damaged or was not written. Do not save the default "
                             f"environment: restore the backup snapshot{snap}.")
                return
            o["storage"] = "reported"
            o["note"] = ("saveenv reported success (" + (
                "its return code" if o.get("save_check") == "return code" else "its answer")
                + "); what failed came after it" + (
                " — the check after a reset, so the stored copy was not read back"
                if o.get("reboot_sent") else "") + ".")
            return
        if o.get("ram_replaced"):
            o["storage"] = "unknown"
            o["note"] = ("saveenv failed, and U-Boot replaced its RAM environment with its "
                         "default one (its storage could not be used): do NOT run saveenv — "
                         "it would store the default environment over the stored one, which "
                         "is unchanged unless saveenv erased it. Reset the board, or restore "
                         f"the backup snapshot{snap}.")
            await self.env.mark_dirty(mid, self.job, "U-Boot replaced the RAM environment with "
                                      "its default one: do not save; reset the board",
                                      identity=self.identity)
            return
        if o.get("save_sent"):
            o["storage"] = "unknown"
            o["note"] = (("saveenv's answer is not one known as success or failure"
                          if o.get("save_unknown") else
                          "saveenv was sent and did not report success")
                         + ": the stored environment is unknown (changed or erased?). Do not "
                         "reset or power off the board: its RAM environment is the intended "
                         "one and may be the only good copy — run a pull to see it, or retry "
                         "saveenv (the apply again, or saveenv at the console); no job of "
                         "this feature resets the board until then (unless acknowledged); the "
                         f"backup snapshot{snap} holds what it had.")
            await self.env.mark_dirty(mid, self.job, "saveenv did not report success: "
                                      + UNSAVED, state="save_unknown", identity=self.identity)
            return
        if o.get("c_written"):
            o["storage"] = "unknown"
            o["note"] = ("fw_setenv ran: the board's stored environment was written and may "
                         "differ from the plan; restore the backup snapshot"
                         + (f" {backup}" if backup else "") + " if needed.")
            return
        if not o.get("written"):
            return
        o["storage"] = "unchanged"
        await self._rollback()

    async def _rollback(self) -> None:
        """The RAM environment back as it was before the write: reset the board when the
        board has a way to (RAM is then the stored environment), else put back what
        differs from the backup; checked by reading it again. What can't be put back
        marks the mapping dirty: no other job saves its environment until the board was
        reset (or an admin says so)."""
        o = self.out
        mid = self.job.mapping_id
        con = self._fresh()
        try:
            # (back to a clean prompt first: a stop may have cut this job's line off, or
            # left an open quote — nothing else runs, the job was typing)
            await asyncio.wait_for(con.resync(), 30)
            self.resynced = True
            if con.can_reset() and con.mode == "uboot" and self.reset_ok:
                con.note("rollback: reset the board (its RAM environment is then the stored "
                         "one)")
                await asyncio.wait_for(con.reset_and_stop(), self._reset_budget())
                con.prompt = self.options.get("prompt") or ""
                if not await asyncio.wait_for(con.find_prompt(), 30):
                    raise StepFailed("prompt", "no prompt after the reset")
                o["rolled_back"] = True
                o["rollback"] = "reset"
                await self._after_reset()
                o["note"] = ("nothing was stored, and the board was reset: " + (
                    "but U-Boot started with its default environment (bad CRC): its stored "
                    "environment was not loaded — do not save; restore a snapshot"
                    if con.default_env_seen else
                    "its RAM environment is its stored one again"))
                return
            if self.backup is None or self.probe is None or con.mode == "linux":
                raise StepFailed("failed", "nothing to roll back with")
            left = await asyncio.wait_for(
                con.restore(self.backup.vars, self.probe, self.plan,
                            self.backup.unwritable, list(self.options.get("volatile") or []),
                            complete=self.backup.size is not None),
                300)
            if left:
                raise StepFailed("failed", "could not put back " + ", ".join(left[:8]))
            o["rolled_back"] = True
            if self.prior_dirty is not None:   # (as it was: an earlier job's changes stay)
                await self.env.put_mark(mid, self.prior_dirty)
            else:   # (this board's marks only: another board's stays — F2)
                await self.env.clear_for(mid, self.identity, "the RAM environment was put back")
            o["rollback"] = "restored"
            o["note"] = ("nothing was stored, and the RAM environment was put back as it "
                         "was before the job")
        except Exception as e:   # (whatever it was: the board is not known to be clean)
            detail = e.detail if isinstance(e, StepFailed) else f"{type(e).__name__}: {e}"
            o["rollback"] = "failed"
            o["dirty"] = True
            o["note"] = ("nothing was stored, but the board's RAM environment could not be "
                         f"put back ({detail[:200]}): do not save it — reset the board. Until "
                         "then this mapping is marked as having unsaved changes and no job "
                         "runs saveenv on it.")
            await self.env.mark_dirty(mid, self.job, detail, identity=self.identity)

    async def _after_reset(self) -> None:
        """After this job reset the board: its RAM environment is the stored one — unless
        U-Boot started with its default environment (bad CRC: the stored one was not
        loaded), which is marked (no job saves it) and said."""
        mid = self.job.mapping_id
        if self.con.default_env_seen:
            self.out["stored_env_loaded"] = False
            text = ("U-Boot started with its default environment (bad CRC, or its storage "
                    "could not be read): its stored environment was not loaded — saving now "
                    "would store the default one; restore a snapshot")
            if text not in self.out["warnings"]:
                self.out["warnings"].append(text)
            await self.env.mark_dirty(mid, self.job, "U-Boot started with its default "
                                      "environment (the stored one was not loaded): do not "
                                      "save; restore a snapshot", state="default_env",
                                      identity=self.identity)
        elif self.identity is not None:
            # (before the backup read the board is not known: the marks are cleared then,
            # with its identity — never another board's)
            await self.env.clear_for(mid, self.identity, "the board was reset")

    async def _reach(self, want: str = "uboot") -> str:
        self.step("reach")
        caught = False
        if self.power_restored >= 0 and want != "linux":
            # (power came back just now: the board boots — caught as after a reset)
            start, self.power_restored = self.power_restored, -1
            try:
                await self.con.catch_boot(start, self.boot_stopped)
            except StepFailed as e:
                if self.s.failure is not None or e.reason != "autoboot":
                    raise
                self.con.note(f"{e.detail}: looking for the prompt instead")
            else:
                caught = True
                self.out["warnings"].append("power came back just now (a kept power-on "
                                            "request): the board's boot was stopped")
                await self._after_reset()
        self.reset_ok, silent, why = self.may_reset()
        mode = await self.con.reach(want, may_reset=self.reset_ok, silent_reset=silent,
                                    silent_why=why)
        if self.con.was_reset and not caught:
            self.out["warnings"].append("the board was reset to reach its bootloader")
            await self._after_reset()
        if mode == "login":
            await self.con.login()
            mode = "linux"
        # (a board that runs Linux: its U-Boot RAM environment is gone — its marks are
        # cleared once its identity is read, linux_read)
        return mode

    async def linux_read(self, env: envtext.EnvText) -> None:
        """A board found running Linux (fw_printenv read): the marks for this board — by
        its identity, or naming none on this mapping — go (its U-Boot RAM environment is
        gone with that boot)."""
        if self.con.mode == "linux":
            await self.env.clear_for(self.job.mapping_id, identity_of(env.vars),
                                     "the board runs Linux")

    async def pull(self) -> dict[str, Any]:
        self.out["op"] = "pull"
        await self._reach("any")
        self.step("probe")
        version = ""
        if self.con.mode == "uboot":
            version = await self._version()
        self.step("backup")
        env = await self.con.read_env()
        await self.linux_read(env)
        unsaved = self.env.unsaved(self.job.mapping_id, identity_of(env.vars))
        if unsaved is not None:
            self.out["warnings"].append(UNSAVED)
        snap = await self.env.snapshot(self.job.mapping_id, "pull", env, self.job, version)
        if env.default_shown:
            self.out["warnings"].append("fw_printenv shows a default environment (bad CRC, or "
                                        "fw_env.config points elsewhere): not the board's own")
        if self.con.print_all is False:
            self.out["warnings"].append("this printenv has no -a: variables whose name starts "
                                        "with “.” are not read")
        self.out.update({"snapshot": snap["id"] if snap else None,
                         "identity": identity_of(env.vars, version), "vars": env.vars,
                         "size": list(env.size) if env.size else None,
                         "multiline": sorted(env.multiline), "unsafe": sorted(env.unsafe),
                         "notes": env.notes, "mode": self.con.mode,
                         "dirty": self.env.dirty_of(self.job.mapping_id)})
        return {"detail": f"{len(env.vars)} variables read", "bootenv": self.out}

    async def _version(self) -> str:
        out = await self.con.cmd("version", errors=False)
        m = re.search(r"U-Boot(?: SPL)?\s+\d{4}\.\d{2}[^\r\n]*", out)
        return m.group(0).strip() if m else ""

    async def get(self, name: str) -> dict[str, Any]:
        self.out["op"] = "get"
        await self._reach("any")
        if self.env.unsaved(self.job.mapping_id, None) is not None:
            self.out["warnings"].append(UNSAVED)
        self.step("backup")
        value = await self.con.get_var(name)
        self.out.update({"name": name, "value": value})
        return {"detail": f"{name} is not set" if value is None else f"{name}={value}"[:200],
                "bootenv": self.out}

    async def apply(self, wanted: dict[str, str], *, mode: str, method: str = "auto",
                    reboot_verify: Optional[bool] = None, save: Optional[bool] = None,
                    force: bool = False, ram_addr: str = "",
                    expect: Optional[dict[str, str]] = None, source: Optional[Source] = None,
                    by_serial: Optional[dict[str, dict[str, str]]] = None, bulk: str = "",
                    single: bool = False, reset_first: bool = False) -> dict[str, Any]:
        self.out.update({"op": "set" if single else ("factory" if mode == "factory"
                                                     else "apply"),
                         "mode": mode, "source": source.kind if source else "inline",
                         "profile": source.name if source and source.kind == "profile"
                         else None, "force": force})
        args = (wanted, mode, method, reboot_verify, save, force, ram_addr, expect, by_serial,
                single, reset_first)
        if bulk:
            self.step("reach", waiting=True)
            self.gated = True
            try:
                await self._take_turn()
                return await self._apply(*args)
            finally:
                self._end_turn()
        return await self._apply(*args)

    async def _take_turn(self) -> None:
        """One of the bulk's turns (BootEnv.gate); a stop ends the wait."""
        await self.s.race(self.env.gate().acquire())
        self.holds_gate = True

    def _end_turn(self) -> None:
        if self.holds_gate:
            self.holds_gate = False
            self.env.gate().release()

    async def _apply(self, wanted: dict[str, str], mode: str, method: str,
                     reboot_verify: Optional[bool], save: Optional[bool], force: bool,
                     ram_addr: str, expect: Optional[dict[str, str]],
                     by_serial: Optional[dict[str, dict[str, str]]], single: bool,
                     reset_first: bool) -> dict[str, Any]:
        o = self.options
        mid = self.job.mapping_id
        req = method if method and method != "auto" else (o.get("method") or "auto")
        # (auto: whatever answers; a board that runs Linux gets method C)
        reached = await self._reach({"A": "uboot", "B": "uboot", "C": "linux"}.get(req, "any"))
        if reset_first and self.con.mode == "linux":
            self.out["warnings"].append("no reset first: the board runs Linux, and it is "
                                        "written from there")
        elif reset_first:
            if not self.con.can_reset():
                raise StepFailed("precheck", "a reset first was asked for, but the mapping's "
                                             "bootloader settings have no way to reset the "
                                             "board (an admin sets one)")
            if self.env.unsaved(mid, None) is not None and not self.ack_unsaved:
                raise StepFailed("precheck", "no reset first: " + UNSAVED + "; acknowledge "
                                             "(ack_unsaved: true) to reset anyway")
            self.con.note("reset first, as asked")
            await self.con.reset_and_stop()
            self.con.prompt = o.get("prompt") or ""
            if not await self.con.find_prompt():
                raise StepFailed("prompt", "no prompt came after the reset")
            await self._after_reset()
        self.step("probe")
        probe: Probe = await self.con.probe()
        probe.binary = self._binary_ok()
        self.probe = probe
        self.out["probe"] = probe.to_dict()
        self.step("backup")
        before = await self.con.read_env()
        self.backup = before
        snap = await self.env.snapshot(mid, "backup", before, self.job, probe.version,
                                       required=True)
        self.out["backup"] = snap["id"] if snap else None
        self.out["identity"] = identity_of(before.vars, probe.version)
        self.identity = dict(self.out["identity"])
        await self.linux_read(before)
        if self.env.unsaved(mid, self.identity) is not None:
            self.out["warnings"].append(UNSAVED)
            if not self.ack_unsaved:
                self.reset_ok = False   # (no rollback or reboot reset either)
        if self.con.print_all is False:
            self.out["warnings"].append("this printenv has no -a: variables whose name starts "
                                        "with “.” are not read (nor kept by a factory reset)")
        if self.con.was_reset and not self.con.default_env_seen:
            # (the board was reset: a mark another mapping holds for it is moot too)
            await self.env.clear_for(mid, self.identity, "the board was reset")
        probe.size = before.size
        self.out["probe"]["size"] = list(before.size) if before.size else None
        if by_serial is not None:
            serial = before.vars.get("serial#", "")
            row = by_serial.get(serial)
            if row is None:
                raise StepFailed("identity", f"no row is for this board's serial# {serial!r}"
                                 if serial else "the board has no serial#: its row can't be "
                                                "found")
            await self._claim(serial)
            if self.out["source"] != "file":   # (a text is written as it is)
                # (the default environment's own values, the row's on top)
                vals = resolve_values(self.item, {**self.values, **row}
                                      if self.out["source"] == "default" else row)
                await check_patterns(self.item, vals)
                wanted = resolved_vars(self.item, vals)
                self.con.values = vals
                self.job.params = vals
            # (the identity an admin gave the default environment is never replaced)
            expect = {"serial#": serial, **(expect or {})}
        self.step("check")
        plan: Plan = make_plan(wanted, mode, before.vars, probe, o, method=method,
                               ram_addr=ram_addr, force=force, expect=expect,
                               multiline=before.unwritable, encoding=self.encoding,
                               custom=self.custom, default_shown=before.default_shown)
        self.plan = plan
        self.out["plan"] = plan.to_dict()
        self.out["method"] = plan.method
        self.out["warnings"] += list(plan.warnings)
        do_save = o.get("save", True) if save is None else save
        if single:
            name = next(iter(wanted))
            if name in plan.protected and name not in plan.protected_sets \
                    and wanted[name] != plan.protected[name]:
                plan.problem("protected", f"{name} is protected: the board's value is kept "
                             + ("(an admin can force it)" if wanted[name] != "" else
                                "(it can't be deleted; an admin can force another value)"))
        for _key, info in self.env.foreign(mid, self.identity):
            self.out["warnings"].append(
                "this mapping's unsaved-changes mark is for another board ("
                + _board_text(info.get("identity")) + "): this board ("
                + (_board_text(self.identity) or "?") + ") is not concerned, the mark is kept "
                "for that board")
        # (an unknown save's mark doesn't stop a saving job: retrying saveenv is its remedy
        # — RAM was verified as intended before that saveenv)
        concerned = [(k, i) for k, i in self.env.concerns(mid, self.identity)
                     if i.get("state") != "save_unknown"]
        passed = force or self.new_board
        if concerned and do_save and plan.method != "C":
            key, dirty = concerned[0]
            where = dirty.get("mapping", key.split("@")[0])
            if passed and all(i.get("state") == "default_env" for _k, i in concerned):
                self.out["warnings"].append("past the mark: U-Boot had started with its "
                                            "default environment (" + (
                                                "a new board, as an admin said" if
                                                self.new_board else "forced") + ")")
            elif dirty.get("state") == "default_env":
                plan.problem("dirty", "U-Boot started with its default environment on this "
                                      "board (bad CRC: its stored environment was not "
                                      "loaded): saving now would store the default one — "
                                      "restore a snapshot (an admin can force it)")
            else:
                plan.problem("dirty", "an earlier job left this board's RAM environment changed "
                                      f"and not stored ({dirty.get('detail', '')[:120]}"
                                      + (f"; marked on the mapping {where}: the board has "
                                         "moved" if where != mid else "") + "): saving now "
                                      "would store that too — reset the board first (ask for "
                                      "a reset first), or an admin clears the mark")
        if self.con.default_env_seen and do_save and plan.method != "C" and not passed \
                and not concerned:
            plan.problem("dirty", "U-Boot started with its default environment after the "
                                  "reset (bad CRC: its stored environment was not loaded): "
                                  "saving now would store the default one — restore a "
                                  "snapshot (an admin can force it)")
        if plan.problems:
            code, text = plan.problems[0]
            more = f" (and {len(plan.problems) - 1} more problems)" if len(plan.problems) > 1 \
                else ""
            raise StepFailed("identity" if code == "identity" else "precheck", text + more)
        self.out["diff_planned"] = envtext.diff(before.vars, {**before.vars, **plan.sets},
                                                names=list(plan.sets) + plan.deletes) + \
            [{"name": k, "change": "removed", "a": before.vars[k], "b": None}
             for k in plan.deletes if k in before.vars]
        self.step("write", method=plan.method)
        if plan.method != "C":
            # (on disk before the first RAM change: a crash, a kill or a stop of the server
            # from here on leaves the mapping marked; cleared when stored or rolled back)
            prior = self.env.dirty_of(mid)
            self.prior_dirty = prior if prior is not None and same_board(
                prior.get("identity"), self.identity) is not False else None
            await self.env.mark_dirty(mid, self.job, f"job {self.job.id} ({self.job.who.label}) "
                                      "was writing the board's RAM environment and did not "
                                      "store it", state="writing", required=True,
                                      identity=self.identity)
            self.out["written"] = True
        if mode == "factory":
            await self.con.factory(plan, probe)
        if plan.method == "A":
            await self.con.write_a(plan, probe, progress=self._progress)
        elif plan.method == "B":
            await self.con.write_b(plan, progress=lambda n: self._lines(n, len(plan.lines)))
        elif plan.method == "C":
            await self.con.write_c(plan, self.job.id,
                                   written=lambda: self.out.__setitem__("c_written", True))
        if plan.method != "C":
            await self._protected(plan, probe, mode)
        self.step("verify")
        after = await self.con.read_env(probe.size[0] if probe.size else 128 * 1024)
        mismatch = self._mismatch(plan, after)
        self.out["verify"] = {"ok": not mismatch, "mismatch": mismatch}
        if mismatch:
            names = ", ".join(m["name"] for m in mismatch[:5])
            raise StepFailed("verify", f"the board does not hold what was meant ({names}"
                             + (", ..." if len(mismatch) > 5 else "") + ")"
                             + ("" if plan.method == "C" else ": nothing was stored"))
        persistent = plan.method == "C"
        saved_text = ""
        if plan.method != "C" and do_save:
            self.step("save")
            persistent, saved_text = await self._save(plan, probe)
            # stored — or nowhere to store it (no saveenv, ENV_IS_NOWHERE: RAM is all
            # there is): nothing is left unsaved
            self.out["stored"] = persistent
            await self.env.clear_for(mid, self.identity, "the environment was stored"
                                     if persistent else "the board has nowhere to store it")
        self.out["saved"] = persistent
        self.out["persistent"] = persistent
        if saved_text and not persistent:
            self.out["warnings"].append(f"applied, not persistent: {saved_text[:200]}")
        elif not do_save and plan.method != "C":
            self.out["warnings"].append("applied, not saved (saveenv was not asked for)")
            await self.env.mark_dirty(mid, self.job, "applied without saveenv, as asked",
                                      identity=self.identity)
            self.out["dirty"] = True
        snap = await self.env.snapshot(mid, "after", after, self.job, probe.version)
        self.out["after"] = snap["id"] if snap else None
        self.out["diff"] = envtext.diff(before.vars, after.vars,
                                        ignore=list(o.get("volatile") or []))
        if (o.get("reboot_verify") if reboot_verify is None else reboot_verify) \
                and persistent and plan.method != "C":
            if self.con.can_reset():
                await self._reboot_verify(plan)
            else:   # (no reset unless an admin set one in the board settings)
                self.out["warnings"].append("not checked after a reset: the mapping's "
                                            "bootloader settings have no reset (an admin "
                                            "sets one)")
        n = len(plan.sets) + len(plan.deletes) + len(plan.protected_sets)
        detail = (f"{n} variable(s) written with method {plan.method}"
                  + (", stored" if persistent else ", not stored")
                  + ("; checked after a reset" if self.out.get("reboot") else ""))
        if reached == "linux" and plan.method == "C":
            detail += " (from Linux)"
        return {"detail": detail, "bootenv": self.out}

    def _mismatch(self, plan: Plan, after: envtext.EnvText) -> list[dict[str, Any]]:
        """What the board holds that was not meant: the plan's variables, and (but for
        method C) every other one against the whole environment intended."""
        mismatch = verify(plan, after.vars)
        if plan.intended is not None and plan.method != "C":
            # (every variable, not only the plan's: nothing else may be stored with it)
            ignore = list(self.options.get("volatile") or [])
            listed = {m["name"] for m in mismatch}
            unwritable = self.backup.unwritable if self.backup is not None else set()
            mismatch += [{"name": d["name"], "want": d["b"], "have": d["a"]}
                         for d in envtext.diff(after.vars, plan.intended, ignore=ignore)
                         if d["name"] not in listed and d["name"] not in unwritable]
        return mismatch

    async def _claim(self, serial: str) -> None:
        """A bulk by serial#: wait until every board read its identity (the bulk's gate is
        let go meanwhile, so the others can), then one board per serial#."""
        if self.claims is None:
            return
        self.claimed = True
        self.claims.arrive(self.job.mapping_id, serial)   # (gone() after it changes nothing)
        self.job.progress = {"phase": "backup", "waiting": "the other boards' identity"}
        # (the outlets too: another board of the bulk may share one, and waits for it)
        outlets = bool(self.held_outlets)
        self._end_turn()
        self._release_outlets()
        try:
            await self.s.race(self.claims.all_in.wait(), timeout=CLAIM_WAIT_S)
        except asyncio.TimeoutError:
            raise StepFailed("identity", "the other boards of the bulk did not report their "
                                         f"serial# within {CLAIM_WAIT_S:g} s") from None
        # (the outlets first, then the turn: the order every job takes them in)
        await self._hold_outlets()
        if self.gated:
            await self._take_turn()
        if outlets and not await self.con.find_prompt():
            raise StepFailed("prompt", "the board left its prompt while the other boards of "
                                       "the bulk were read (a reset of the outlet they "
                                       "share?): nothing was written")
        others = self.claims.others(self.job.mapping_id, serial)
        if others:
            raise StepFailed("identity", f"{', '.join(others)} also report(s) the serial# "
                                         f"{serial!r}: no board takes its row")

    async def _save(self, plan: Plan, probe: Probe) -> tuple[bool, str]:
        """saveenv (Console.save: on hush stored only when its return code said so). When
        it failed, the RAM environment is read and checked again and saveenv tried once
        more (the RAM copy is right: storing it again is the remedy) — not when U-Boot
        replaced the RAM environment with its default one (never store that). An answer
        that is neither a known success nor a failure (the simple parser) means the stored
        environment is unknown: no second saveenv, no reset. A stop while saveenv runs does
        not cut it off: its answer is waited for. The mapping is not restarted meanwhile,
        and a server stop waits for it (wait_saved, wait_stop_first)."""
        mid = self.job.mapping_id
        self.out["save_sent"] = True
        self.out["save_check"] = "return code" if probe.parser == "hush" else "answer"
        done = self.env._saving[mid] = asyncio.Event()
        try:
            try:
                persistent, text, verdict = await self._save_once(probe)
            except StepFailed as e:
                if self.con.ram_replaced:
                    self.out["ram_replaced"] = True
                if e.reason != "save" or self.s.failure is not None or self.con.ram_replaced:
                    raise
                first = e.detail
            else:
                self._save_verdict(verdict, text)
                return persistent, text
            self.con.note(f"saveenv failed ({first[:120]}): reading back, then once more")
            after = await self.con.read_env(probe.size[0] if probe.size else 128 * 1024)
            if self._mismatch(plan, after):   # (all of it, as before the first saveenv)
                self.out["ram_replaced"] = True
                raise StepFailed("save", f"{first}; the RAM environment is not what was meant "
                                         "any more (U-Boot replaced it?)")
            try:
                persistent, text, verdict = await self._save_once(probe)
            except StepFailed:
                if self.con.ram_replaced:
                    self.out["ram_replaced"] = True
                raise
            self.out["warnings"].append(f"saveenv failed once ({first[:200]}); the second "
                                        "one succeeded")
            self._save_verdict(verdict, text)
            return persistent, text
        finally:
            done.set()
            if self.env._saving.get(mid) is done:
                del self.env._saving[mid]

    async def _save_once(self, probe: Probe) -> tuple[bool, str, str]:
        try:
            return await self.con.save(probe)
        except StepFailed as e:
            if self.s.failure is None:
                raise
            con = self._fresh()
            if not await con.save_entered():
                # (stopped while the saveenv line was typed: it never ran — its half line
                # is cleared, and the job rolls back as a stop before saveenv)
                self.out["save_sent"] = False
                with contextlib.suppress(Exception):
                    await con.s.send(KILL_LINE, "Ctrl-U")
                raise
            con.save_mark = max(con.save_mark, con.save_line)
            # stopped while saveenv ran (a user, the server): a stop can't undo a flash
            # write — its answer is still waited for, then the stop goes on
            stop = e
        con = self._fresh()
        con.note("stopped while saveenv runs: its answer is waited for first")
        try:
            persistent, text, verdict = await con.save_after_stop(probe)
        except StepFailed:
            raise stop from None
        if verdict.partition(": ")[0] == "ok":
            self.out["stored"] = persistent
            if persistent:
                await self.env.clear_for(self.job.mapping_id, self.identity,
                                         "the environment was stored")
        else:
            self.out["save_unknown"] = True
        raise stop

    def _save_verdict(self, verdict: str, text: str) -> None:
        kind, _sep, note = verdict.partition(": ")
        if note:
            self.out["warnings"].append(f"saveenv: {note}")
        if kind == "unknown":
            # (the simple parser can't run "saveenv && echo": its answer alone, and it is
            # neither a known success nor a failure — never taken as stored)
            self.out["save_unknown"] = True
            raise StepFailed("save", "saveenv's answer is not one known as success or failure "
                                     f"({text[-200:] or 'it printed nothing'}): the stored "
                                     "environment is unknown")

    async def _protected(self, plan: Plan, probe: Probe, mode: str) -> None:
        """The protected variables written back (plan.restore, checked when the plan was
        made): after a factory reset those that differ now, else first sets and forced
        changes."""
        if not plan.restore:
            return
        names = set(plan.protected_sets)
        if mode == "factory":
            now = (await self.con.read_env()).vars
            names |= {n for n, v in plan.restore.items() if now.get(n) != v}
        if names:
            await self.con.write_restore(plan, probe, names)

    def _binary_ok(self) -> bool:
        """Do the port's settings carry a binary transfer (method A)? Not with XON/XOFF
        flow control or fewer than 8 data bits (as jobs.transfer_problem says)."""
        runner = self.env.state.supervisor.get_runner(self.job.mapping_id)
        mapping = self.env.state.config.get_mapping(self.job.mapping_id)
        ser = getattr(runner, "serial_instance", None)
        xonxoff = getattr(ser, "xonxoff", None) if ser is not None else None
        bits = getattr(ser, "bytesize", None) if ser is not None else None
        if xonxoff is None and mapping is not None:
            xonxoff = mapping.serial.flowcontrol == "xonxoff"
        if bits is None and mapping is not None:
            bits = mapping.serial.bytesize
        return not (xonxoff is True or (isinstance(bits, int) and bits < 8))

    def _progress(self, status: dict[str, Any]) -> None:
        self.job.progress = {"phase": "write", "method": "A", **status}

    def _lines(self, done: int, total: int) -> None:
        self.job.progress = {"phase": "write", "method": "B", "done": done, "total": total}

    async def _reboot_verify(self, plan: Plan) -> None:
        """Reset the board and read what it started with: its stored environment (unless
        U-Boot said it used its default one: then the stored copy is damaged or was not
        written)."""
        self.step("reboot")
        self.out["reboot_sent"] = True
        await self.con.reset_and_stop()
        self.con.prompt = self.options.get("prompt") or ""
        if not await self.con.find_prompt():
            raise StepFailed("prompt", "no prompt came after the reset")
        await self._after_reset()
        if self.con.default_env_seen:
            self.out["reboot_default_env"] = True
            raise StepFailed("verify", "after the reset U-Boot started with its default "
                                       "environment (bad CRC): the stored copy is damaged or "
                                       "was not written")
        after = await self.con.read_env()
        mismatch = verify(plan, after.vars)
        self.out["reboot"] = {"ok": not mismatch, "mismatch": mismatch}
        if mismatch:
            # (the board's newest snapshot: what it holds, not what was read before)
            await self.env.snapshot(self.job.mapping_id, "after", after, self.job,
                                    self.probe.version if self.probe else "")
            raise StepFailed("verify", "after the reset the board does not hold what was "
                                       "stored (" + ", ".join(m["name"] for m in mismatch[:5])
                             + ")")


async def _rows_problem(item: dict[str, Any], rows: dict[str, dict[str, str]]
                        ) -> Optional[SequenceError]:
    """What is not right in the values of a bulk by serial# (the first row's), None when
    all are: in a worker thread (there may be thousands), the patterns in the regex
    worker."""
    params = params_of(item)

    def resolve() -> dict[str, dict[str, str]]:
        return {serial: resolve_values(item, vals, f"serial {serial}", params=params)
                for serial, vals in rows.items()}
    try:
        values = await asyncio.to_thread(resolve)
        if any(p.pattern for p in params):
            for serial, vals in values.items():
                await check_patterns(item, vals, f"serial {serial}", params)
    except SequenceError as e:
        return e
    return None


async def check_patterns(item: dict[str, Any], values: dict[str, str],
                         path: str = "values", params: Optional[list[Any]] = None) -> None:
    """The values against their parameters' patterns, in the regex worker (an admin's
    expressions never run in the server process). Raises SequenceError."""
    params = params_of(item) if params is None else params
    if any(p.pattern for p in params):
        await check_params(Sequence(name="profile", params=params), values, path)


async def probe_profile(item: dict[str, Any]) -> None:
    """A profile's regular expressions (the autoboot text, a custom profile's read regex,
    the parameters' patterns) tried in the regex worker before it is saved: one that is
    too slow is refused, as a console sequence's is. Raises SequenceError."""
    found = [("options.autoboot.regex", (item.get("options") or {}).get("autoboot", {})
              .get("regex") or "")]
    if item.get("custom"):
        found.append(("custom.read_regex", item["custom"].get("read_regex") or ""))
    params = params_of(item)
    found += [(f"params[{i}].pattern", p.pattern) for i, p in enumerate(params) if p.pattern]
    await _probe(found)
    await check_patterns(item, {p.name: p.default for p in params if p.default}, "params")


async def probe_board(board: dict[str, Any], path: str = "board") -> None:
    """A board's regular expressions (the autoboot text, the custom templates' read regex)
    tried in the regex worker before it is saved, as a profile's are. Raises
    SequenceError."""
    await _probe([(f"{path}.options.autoboot.regex",
                   board["options"]["autoboot"].get("regex") or ""),
                  (f"{path}.custom.read_regex", board["custom"].get("read_regex") or "")])


async def _probe(found: list[tuple[str, str]]) -> None:
    for where, pattern in found:
        if not pattern:
            continue
        try:
            await REGEX_POOL.probe(pattern)
        except RegexTimeout:
            raise SequenceError(where, _("the regular expression {0} is too slow (it took more "
                                         "than {1} ms on a test text): make it simpler").format(
                pattern, f"{REGEX_LIMIT_S * 1000:g}")) from None
        except RegexInvalid as e:
            raise SequenceError(where, _("is not a valid regular expression: {0}").format(e)) \
                from None
        except RegexUnavailable as e:
            raise SequenceError(where, _("regular expressions can't be checked now: {0}").format(
                e)) from None


def bool_field(value: Any) -> Optional[bool]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(value)


async def wait_all(jobs: list[Job], seconds: float, wait: Any) -> None:
    with contextlib.suppress(Exception):
        await asyncio.gather(*(wait(j, seconds) for j in jobs))
