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

When a job fails or is stopped after it changed the board's RAM environment and before
saveenv was sent, it is rolled back: the board is reset when the profile has a way to
(RAM is then the stored environment), else what differs from the backup is put back.
When that fails, the mapping is marked dirty (kept on disk): no job runs saveenv on it
(it would store those changes too) until a job reset the board, the board was found in
Linux, or an admin cleared the mark. A job that sent saveenv and did not get its OK says
the stored environment is unknown and how to recover (never "nothing was stored").

Who may do what is the web layer's (web/routes/bootenv.py); this trusts its caller.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import csv
import io
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from ..config import console_encoding
from ..sequences.engine import Options, Session, StepFailed
from ..sequences.jobs import Bulk, Job, JobRefused, Who
from ..sequences.model import Param, Sequence, SequenceError, check_value
from ..i18n import _
from ..sequences.regexwork import LIMIT_S as REGEX_LIMIT_S
from ..sequences.regexwork import POOL as REGEX_POOL
from ..sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable, check_params
from . import envtext
from . import section as sect
from .device import Console
from .plan import Plan, Probe, make_plan, verify
from .profile import (default_options, params_of, parse_profile, placeholders,
                      resolve_values, resolved_vars)
from .snapshots import Snapshots, identity_of

if TYPE_CHECKING:
    from ..state import AppState

KIND = "bootenv"                 # the jobs' kind
SNAP_DIR = "bootenv"             # data folder
BULK_MAX = 256
BULK_CONCURRENCY = 16            # a bulk's boards talked to at once
CLAIM_WAIT_S = 1800.0            # a bulk by serial#: for every board's identity
BULKS_KEEP = 50
CSV_MAX_BYTES = 1024 * 1024
CSV_ROWS_MAX = 10000
CSV_LINE_MAX = 64 * 1024
CSV_FIELD_MAX = 1024
OPS = ("pull", "apply", "factory", "get", "set", "delete")
STEPS = ("reach", "probe", "backup", "check", "write", "verify", "save", "reboot")


@dataclass
class Source:
    """What an apply writes: a saved profile (`name`), the mapping's default environment
    (`default`), or variables given whole (a file's, `vars`; `base` names a profile whose
    connection settings — options, credentials — are used)."""
    kind: str = "profile"          # profile, default, file
    name: str = ""
    vars: dict[str, str] = field(default_factory=dict)
    base: str = ""
    text_name: str = ""            # the uploaded file's name (shown)


class Claims:
    """A bulk run by serial#: which board reported which serial#. Every board reads its
    identity first and waits here until all of them did (or failed); a serial# reported
    by two boards stops both before either writes (cloned environments share one)."""

    def __init__(self) -> None:
        self.serials: dict[str, set[str]] = {}
        self.expected: Optional[int] = None
        self.arrived = 0
        self.all_in = asyncio.Event()

    def _check(self) -> None:
        if self.expected is not None and self.arrived >= self.expected:
            self.all_in.set()

    def arrive(self, mid: str, serial: str) -> None:
        self.serials.setdefault(serial, set()).add(mid)
        self.arrived += 1
        self._check()

    def gone(self) -> None:
        """A board that failed before it read its identity."""
        self.arrived += 1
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

    async def load(self) -> None:
        """At start: the snapshots of mappings that are gone."""
        if self.snapshots is None:
            return
        ids = {m.id for m in self.state.config.mappings} | \
            {m.id for m in getattr(getattr(self.state, "saved", None), "mappings", [])}
        gone = await asyncio.to_thread(self.snapshots.prune, ids)
        self._dirty = await asyncio.to_thread(self.snapshots.marks)
        for mid in self._dirty:
            self.state.log(f"bootloader environment: {mid} is marked dirty (a job left its "
                           "RAM environment changed and not stored): reset the board")
        if gone:
            self.state.log(f"bootloader environment: the snapshots of {gone} mapping(s) that "
                           "no longer exist were deleted")

    # ---------------- looking
    @property
    def section(self) -> dict[str, Any]:
        return self.state.config.bootenv

    def profile(self, name: str) -> Optional[dict[str, Any]]:
        return sect.profile(self.section, name)

    def default_of(self, mid: str) -> Optional[dict[str, Any]]:
        return (self.section.get("mappings") or {}).get(mid)

    # ---------------- a board's RAM environment changed and not stored (dirty)
    def dirty_of(self, mid: str) -> Optional[dict[str, Any]]:
        return self._dirty.get(mid)

    async def mark_dirty(self, mid: str, job: Job, detail: str) -> None:
        info = {"since": round(time.time(), 3), "job": job.id, "by": job.who.label,
                "detail": detail[:300]}
        self._dirty[mid] = info
        job.transcript.add("note", "this mapping is marked dirty: no saveenv until the board "
                                   "is reset")
        if self.snapshots is not None:
            with contextlib.suppress(OSError, ValueError):
                await asyncio.to_thread(self.snapshots.mark, mid, info)
        self.state.log(f"bootloader environment: {mid}: the board's RAM environment is "
                       f"changed and not stored ({detail[:200]})")

    async def clear_dirty(self, mid: str, why: str, who: Optional[Who] = None) -> bool:
        if mid not in self._dirty:
            return False
        del self._dirty[mid]
        if self.snapshots is not None:
            with contextlib.suppress(OSError, ValueError):
                await asyncio.to_thread(self.snapshots.unmark, mid)
        self.state.log(f"bootloader environment: {mid}: no longer marked dirty ({why})")
        if who is not None:
            self.state.audit(who.ip, ("api_" if who.rest else "") + "bootenv_dirty_clear",
                             f"{mid}: {why}", user=who.label)
        return True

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

    def connection_profile(self, mid: str, name: str = "") -> dict[str, Any]:
        """The profile whose connection settings a pull or a single variable uses: the
        one named (LookupError when there is none), else the mapping's default
        environment's, else the defaults."""
        item = self.profile(name) if name else None
        if name and item is None:
            raise LookupError(f"no profile is named {name!r}")
        if item is None:
            d = self.default_of(mid)
            item = self.profile(d["profile"]) if d else None
        if item is None or sect.problem(item):
            return {"type": "uboot", "vars": {}, "params": [], "options": default_options(),
                    "credentials": {}}
        return sect.normalized(item)

    # ---------------- what an apply writes
    def resolve(self, mid: str, source: Source, values: Any, *, partial: bool = False
                ) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, Any]]:
        """(profile, its values, the variables filled in, the default environment's
        settings when that is the source). Raises SequenceError / LookupError."""
        extra: dict[str, Any] = {}
        if source.kind == "default":
            d = self.default_of(mid)
            if d is None:
                raise LookupError("this mapping has no default environment")
            source = Source("profile", d["profile"])
            values = d.get("values") or {}
            extra = d
        if source.kind == "profile":
            item = self.profile(source.name)
            if item is None:
                raise LookupError(f"no profile is named {source.name!r}")
            why = sect.problem(item)
            if why:
                raise SequenceError("profile", why)
            item = sect.normalized(item)
            vals = resolve_values(item, values, partial=partial)
            return item, vals, resolved_vars(item, vals), extra
        base = self.connection_profile(mid, source.base)
        if source.base and self.profile(source.base) is None:
            raise LookupError(f"no profile is named {source.base!r}")
        names = set()
        for v in source.vars.values():
            names |= placeholders(v)
        item = copy.deepcopy(base)
        item["vars"] = dict(source.vars)
        item["params"] = [{"name": n} for n in sorted(names)]
        parse_profile(item, item)   # (checks the variables)
        given = values or {}
        if not isinstance(given, dict):
            raise SequenceError("values", "must be an object of parameter values")
        vals = {}
        for n in sorted(names):
            if n in given:
                vals[n] = check_value(Param(n), given[n], f"values.{n}")
            elif not partial:
                raise SequenceError(f"values.{n}", "needs a value")
        unknown = sorted(set(given) - names)
        if unknown:
            raise SequenceError("values", "not a parameter of this text: " + ", ".join(unknown))
        return item, vals, resolved_vars(item, vals), extra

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

    def start_pull(self, mid: str, who: Who, *, profile: str = "", reset: bool = False) -> Job:
        """Read the board's environment into a snapshot (kind "pull"); the board is reset
        (when it shows no prompt) only when `reset`."""
        try:
            item = self.connection_profile(mid, profile)
        except LookupError as e:
            raise JobRefused("invalid", str(e)) from None

        async def body(session: Session, job: Job) -> dict[str, Any]:
            run = _Run(self, session, job, item, {}, reset=reset)
            return await run.guard(run.pull)

        return self._start(mid, "Read the bootloader environment", who, body, item)

    async def start_apply(self, mid: str, who: Who, source: Source, *, values: Any = None,
                          mode: str = "merge", method: str = "auto",
                          reboot_verify: Optional[bool] = None, save: Optional[bool] = None,
                          reset: Optional[bool] = None, force: bool = False,
                          ram_addr: str = "", expect: Optional[dict[str, str]] = None,
                          bulk: str = "", by_serial: Optional[dict[str, dict[str, str]]] = None,
                          title: str = "", reset_first: bool = False,
                          claims: Optional[Claims] = None) -> Job:
        """Apply (module docstring). Raises JobRefused, SequenceError, LookupError."""
        self._mapping(mid)
        if by_serial is not None:   # (the values come with the board's serial#)
            item, vals, wanted, extra = self.resolve(mid, source, {}, partial=True)
        else:
            item, vals, wanted, extra = self.resolve(mid, source, values)
            await check_patterns(item, vals)
        if source.kind == "default":
            mode = extra.get("mode") or "merge"
            ram_addr = ram_addr or extra.get("ram_addr") or ""
            # (the admin's identity keys can't be replaced by the caller's)
            expect = {**(expect or {}), **(extra.get("expect") or {})} or None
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
            run = _Run(self, session, job, item, vals, reset=reset, claims=claims)
            return await run.guard(lambda: run.apply(wanted, **args))

        job = self._start(mid, title, who, body, item, params=vals)
        if bulk:
            job.bulk = bulk
        return job

    def start_var(self, mid: str, who: Who, name: str, value: Optional[str] = None, *,
                  op: str = "get", save: bool = True, force: bool = False, profile: str = "",
                  reset: Optional[bool] = None) -> Job:
        """One variable: get, set (`value`) or delete. The name is strict
        (envtext.safe_name) and a read never types it (it is picked from printenv)."""
        if not envtext.safe_name(name):
            raise JobRefused("invalid", f"{name[:80]!r} is no variable name that can be "
                                        "named (letters, digits and _ . : / + @ % , # -, not "
                                        "a - or # first)")
        try:
            item = self.connection_profile(mid, profile)
        except LookupError as e:
            raise JobRefused("invalid", str(e)) from None
        if op == "get":
            async def body(session: Session, job: Job) -> dict[str, Any]:
                run = _Run(self, session, job, item, {}, reset=bool(reset))
                return await run.guard(lambda: run.get(name))
            return self._start(mid, f"Read {name}", who, body, item)
        wanted = {name: value if op == "set" and value is not None else ""}
        if envtext.has_control(wanted[name]):
            raise JobRefused("invalid", "a value with a line break or another control "
                                        "character can't be written through the console")
        title = f"Set {name}" if op == "set" else f"Delete {name}"

        async def body2(session: Session, job: Job) -> dict[str, Any]:
            run = _Run(self, session, job, item, {}, reset=reset)
            return await run.guard(lambda: run.apply(wanted, mode="merge", method="auto",
                                                     save=save, force=force, single=True))
        return self._start(mid, title, who, body2, item)

    async def start_bulk(self, who: Who, source: Source, targets: list[Target], **kw: Any
                         ) -> Bulk:
        """One apply on many boards; every target checked first (a bad one refuses the
        whole run: JobRefused "invalid" with rows)."""
        if not targets:
            raise JobRefused("invalid", "no mapping to run on")
        if len(targets) > BULK_MAX:
            raise JobRefused("invalid", f"at most {BULK_MAX} mappings at once")
        rows, seen = [], set()
        for n, t in enumerate(targets):
            problem = ""
            if self.state.config.get_mapping(t.mapping) is None:
                problem = f"no mapping has the id {t.mapping!r}"
            elif t.mapping in seen:
                problem = "this mapping is listed twice"
            else:
                try:
                    if t.by_serial is not None:
                        item, _v, _w, _e = self.resolve(t.mapping, source, {}, partial=True)
                        for serial, vals in t.by_serial.items():
                            if source.kind == "profile":
                                path = f"serial {serial}"
                                await check_patterns(item, resolve_values(item, vals, path),
                                                     path)
                    else:
                        item, vals, _w, _e = self.resolve(t.mapping, source, t.values)
                        await check_patterns(item, vals)
                except (SequenceError, LookupError) as e:
                    problem = str(e)
            seen.add(t.mapping)
            if problem:
                rows.append({"row": n, "mapping": t.mapping, "error": problem})
        if rows:
            raise JobRefused("invalid", "some mappings or values are not right", rows=rows)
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
                       version: str = "") -> Optional[dict[str, Any]]:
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
            return None


def parse_rows_csv(text: str, param_names: set[str], lookup: Any
                   ) -> tuple[list[Target], str]:
    """A bulk run's boards from CSV: a header row with "mapping" (a mapping's id or name;
    `lookup` gives the id) or "serial#" (the board's serial number: every mapping listed in
    `mappings` picks its row by it), and the parameters' names; a row per board. Returns
    (targets for "mapping", key); for "serial#" the targets carry by_serial and no mapping
    (the caller adds the mappings). Raises SequenceError naming the row."""
    if len(text.encode("utf-8", "replace")) > CSV_MAX_BYTES:
        raise SequenceError("csv", f"is larger than {CSV_MAX_BYTES // 1024} KiB")
    text = text.lstrip("\ufeff").replace("\0", "")
    lines = text.split("\n")
    if len(lines) > CSV_ROWS_MAX + 1:
        raise SequenceError("csv", f"has more than {CSV_ROWS_MAX} rows")
    if any(len(line) > CSV_LINE_MAX for line in lines):
        raise SequenceError("csv", f"has a line longer than {CSV_LINE_MAX} characters")
    # the separator: the one of , ; tab the header row has most of (no sniffing: it can
    # take very long on a crafted line)
    head_line = lines[0]
    sep = max((",", ";", "\t"), key=head_line.count)
    try:
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=sep)
                if any(c.strip() for c in r)]
    except csv.Error as e:
        raise SequenceError("csv", f"is not CSV that can be read: {e}") from None
    if any(len(c) > CSV_FIELD_MAX for r in rows for c in r):
        raise SequenceError("csv", f"has a field longer than {CSV_FIELD_MAX} characters")
    if not rows:
        raise SequenceError("csv", "is empty: a header row (mapping or serial#, and the "
                                   "parameters' names), then a row per board")
    head = [h.strip() for h in rows[0]]
    key = "mapping" if "mapping" in head else ("serial#" if "serial#" in head else
                                               ("serial#" if "serial" in head else ""))
    if not key:
        raise SequenceError("csv", "row 1: the header needs a column named “mapping” or "
                                   "“serial#”")
    col = "mapping" if key == "mapping" else ("serial#" if "serial#" in head else "serial")
    unknown = [h for h in head if h and h != col and h not in param_names]
    if unknown:
        raise SequenceError("csv", "row 1: not a parameter: " + ", ".join(unknown))
    targets: list[Target] = []
    serials: dict[str, dict[str, str]] = {}
    for n, row in enumerate(rows[1:], 2):
        values = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(head) if h}
        ref = values.pop(col, "")
        values = {k: v for k, v in values.items() if v != ""}
        if key == "mapping":
            mid = lookup(ref)
            if mid is None:
                raise SequenceError("csv", f"row {n}: no mapping has the id or name {ref!r}")
            targets.append(Target(mid, values))
        else:
            if not ref:
                raise SequenceError("csv", f"row {n}: no serial#")
            if ref in serials:
                raise SequenceError("csv", f"row {n}: the serial# {ref!r} is listed twice")
            serials[ref] = values
    if key == "serial#":
        targets = [Target("", by_serial=serials)]
    return targets, key


# ------------------------------------------------------------------ one job's work
class _Run:
    """The work of one job on its session (module docstring)."""

    def __init__(self, env: BootEnv, session: Session, job: Job, item: dict[str, Any],
                 values: dict[str, str], *, reset: Optional[bool] = None,
                 claims: Optional[Claims] = None) -> None:
        self.env, self.s, self.job = env, session, job
        self.item = item
        self.options = copy.deepcopy(item.get("options") or default_options())
        self.reset = reset
        self.reset_ok = False      # (this job may reset the board: decided when it starts)
        self.claims = claims
        self.claimed = False
        self.gated = False
        self.extra: Optional[Session] = None   # (after a stop: the rollback's session)
        m = env.state.config.get_mapping(job.mapping_id)
        self.encoding = console_encoding(m.options) if m is not None else "utf-8"
        baud = m.serial.baudrate if m is not None else 115200
        self.custom = item.get("custom") if item.get("type") == "custom" else None
        self.con = Console(session, self.options, item.get("credentials") or {}, values,
                           self.encoding, custom=self.custom, baud=baud)
        self.out: dict[str, Any] = {"op": "", "warnings": []}
        self.backup: Optional[envtext.EnvText] = None
        self.probe: Optional[Probe] = None
        self.plan: Optional[Plan] = None
        job.steps_total = len(STEPS)

    def step(self, name: str, **progress: Any) -> None:
        self.job.step = STEPS.index(name)
        self.job.progress = {"phase": name, **progress}
        self.s.transcript.add("step", f"{name}" + (f" ({progress})" if progress else ""))

    def may_reset(self) -> bool:
        """May this job reset the board? Asked for (reset true): yes; refused (false): no;
        not said: only when no network client is connected to the mapping (a colleague's
        flashing tool is not cut off)."""
        if self.reset is not None:
            return self.reset
        try:
            writers = self.env.state.sequences.writers(self.job.mapping_id).get("writers") or []
        except Exception:
            writers = []
        busy = [w for w in writers if w.get("kind") in ("client", "udp")]
        if busy:
            self.out["warnings"].append("not reset: a network client is connected ("
                                        + ", ".join(str(w.get("label")) for w in busy[:3])
                                        + "); ask for a reset to do it anyway")
        return not busy

    async def guard(self, work: Any) -> dict[str, Any]:
        """Run `work`; a failure becomes the job's failed result with what is known (also
        an unexpected error: the result is never lost), after the rollback (H1) and the
        logout of a login it made."""
        try:
            return await work()
        except Exception as e:   # (StepFailed, and a bug's: the result is kept)
            if self.claims is not None and not self.claimed:
                self.claimed = True
                self.claims.gone()
            failure = self.s.failure or (e if isinstance(e, StepFailed) else
                                         StepFailed("failed", f"{type(e).__name__}: {e}"))
            stopped = failure.reason == "stopped"
            self.s.transcript.add("error", failure.detail)
            await self._after_failure()
            out = {"state": "stopped" if stopped else "failed", "reason": failure.reason,
                   "detail": failure.detail, "step": self.job.step, "bootenv": self.out}
            return out
        finally:
            with contextlib.suppress(Exception):
                await self._fresh().logout()
            if self.extra is not None:
                await self.extra.close()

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
        if o.get("save_sent"):
            o["storage"] = "unknown"
            o["note"] = ("saveenv was sent and did not report success: the stored environment "
                         "may be changed or erased. Do not reset or power off the board: its "
                         "RAM environment is as intended — run saveenv again (another apply, "
                         "or at the console), or restore the backup snapshot"
                         + (f" {backup}" if backup else "") + ".")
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
        profile has a way to (RAM is then the stored environment), else put back what
        differs from the backup; checked by reading it again. What can't be put back
        marks the mapping dirty: no other job saves its environment until the board was
        reset (or an admin says so)."""
        o = self.out
        mid = self.job.mapping_id
        con = self._fresh()
        try:
            if con.can_reset() and con.mode == "uboot" and self.reset_ok:
                con.note("rollback: reset the board (its RAM environment is then the stored "
                         "one)")
                await asyncio.wait_for(con.reset_and_stop(), 120)
                con.prompt = self.options.get("prompt") or ""
                if not await asyncio.wait_for(con.find_prompt(), 30):
                    raise StepFailed("prompt", "no prompt after the reset")
                await self.env.clear_dirty(mid, "the board was reset")
                o["rollback"] = "reset"
                o["note"] = ("nothing was stored, and the board was reset: its RAM "
                             "environment is its stored one again")
                return
            if self.backup is None or self.probe is None or con.mode == "linux":
                raise StepFailed("failed", "nothing to roll back with")
            left = await asyncio.wait_for(
                con.restore(self.backup.vars, self.probe, self.plan,
                            self.backup.unwritable, list(self.options.get("volatile") or [])),
                300)
            if left:
                raise StepFailed("failed", "could not put back " + ", ".join(left[:8]))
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
            await self.env.mark_dirty(mid, self.job, detail)

    async def _reach(self, want: str = "uboot") -> str:
        self.step("reach")
        self.reset_ok = self.may_reset()
        mode = await self.con.reach(want, may_reset=self.reset_ok)
        if mode == "login":
            await self.con.login()
            mode = "linux"
        if mode == "linux":   # (U-Boot's RAM environment is gone with its boot)
            await self.env.clear_dirty(self.job.mapping_id, "the board runs Linux")
        return mode

    async def pull(self) -> dict[str, Any]:
        self.out["op"] = "pull"
        await self._reach("any")
        self.step("probe")
        version = ""
        if self.con.mode == "uboot":
            version = await self._version()
        self.step("backup")
        env = await self.con.read_env()
        snap = await self.env.snapshot(self.job.mapping_id, "pull", env, self.job, version)
        if env.default_shown:
            self.out["warnings"].append("fw_printenv shows a default environment (bad CRC, or "
                                        "fw_env.config points elsewhere): not the board's own")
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
            async with self.env.gate():
                self.gated = True
                return await self._apply(*args)
        return await self._apply(*args)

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
        if reset_first and self.con.mode == "uboot":
            if not self.con.can_reset():
                raise StepFailed("precheck", "a reset first was asked for, but the profile "
                                             "has no way to reset the board")
            self.con.note("reset first, as asked")
            await self.con.reset_and_stop()
            self.con.prompt = o.get("prompt") or ""
            if not await self.con.find_prompt():
                raise StepFailed("prompt", "no prompt came after the reset")
            await self.env.clear_dirty(mid, "the board was reset")
        self.step("probe")
        probe: Probe = await self.con.probe()
        probe.binary = self._binary_ok()
        self.probe = probe
        self.out["probe"] = probe.to_dict()
        self.step("backup")
        before = await self.con.read_env()
        self.backup = before
        snap = await self.env.snapshot(mid, "backup", before, self.job, probe.version)
        self.out["backup"] = snap["id"] if snap else None
        self.out["identity"] = identity_of(before.vars, probe.version)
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
            vals = resolve_values(self.item, row) if self.item.get("params") else {}
            await check_patterns(self.item, vals)
            wanted = resolved_vars(self.item, vals)
            self.con.values = vals
            self.job.params = vals
            expect = {**(expect or {}), "serial#": serial}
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
                                          "(an admin can force it)")
        dirty = self.env.dirty_of(mid)
        if dirty and do_save and plan.method != "C":
            plan.problem("dirty", "an earlier job left this board's RAM environment changed "
                                  f"and not stored ({dirty.get('detail', '')[:120]}): saving "
                                  "now would store that too — reset the board first (ask "
                                  "for a reset first), or an admin clears the mark")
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
        mismatch = verify(plan, after.vars)
        if plan.intended is not None and plan.method != "C":
            # (every variable, not only the plan's: nothing else may be stored with it)
            ignore = list(o.get("volatile") or [])
            listed = {m["name"] for m in mismatch}
            mismatch += [{"name": d["name"], "want": d["b"], "have": d["a"]}
                         for d in envtext.diff(after.vars, plan.intended, ignore=ignore)
                         if d["name"] not in listed and d["name"] not in before.unwritable]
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
        self.out["saved"] = persistent
        self.out["persistent"] = persistent
        if saved_text and not persistent:
            self.out["warnings"].append(f"applied, not persistent: {saved_text[:200]}")
        elif not do_save and plan.method != "C":
            self.out["warnings"].append("applied, not saved (saveenv was not asked for)")
            await self.env.mark_dirty(mid, self.job, "applied without saveenv, as asked")
            self.out["dirty"] = True
        snap = await self.env.snapshot(mid, "after", after, self.job, probe.version)
        self.out["after"] = snap["id"] if snap else None
        self.out["diff"] = envtext.diff(before.vars, after.vars,
                                        ignore=list(o.get("volatile") or []))
        if (o.get("reboot_verify") if reboot_verify is None else reboot_verify) \
                and persistent and plan.method != "C":
            await self._reboot_verify(plan)
        n = len(plan.sets) + len(plan.deletes) + len(plan.protected_sets)
        detail = (f"{n} variable(s) written with method {plan.method}"
                  + (", stored" if persistent else ", not stored")
                  + ("; checked after a reset" if self.out.get("reboot") else ""))
        if reached == "linux" and plan.method == "C":
            detail += " (from Linux)"
        return {"detail": detail, "bootenv": self.out}

    async def _claim(self, serial: str) -> None:
        """A bulk by serial#: wait until every board read its identity (the bulk's gate is
        let go meanwhile, so the others can), then one board per serial#."""
        if self.claims is None:
            return
        self.claimed = True
        self.claims.arrive(self.job.mapping_id, serial)
        self.job.progress = {"phase": "backup", "waiting": "the other boards' identity"}
        gate = self.env.gate() if self.gated else None
        if gate is not None:
            gate.release()
        try:
            await self.s.race(self.claims.all_in.wait(), timeout=CLAIM_WAIT_S)
        except asyncio.TimeoutError:
            raise StepFailed("identity", "the other boards of the bulk did not report their "
                                         f"serial# within {CLAIM_WAIT_S:g} s") from None
        finally:
            if gate is not None:
                await gate.acquire()
        others = self.claims.others(self.job.mapping_id, serial)
        if others:
            raise StepFailed("identity", f"{', '.join(others)} also report(s) the serial# "
                                         f"{serial!r}: no board takes its row")

    async def _save(self, plan: Plan, probe: Probe) -> tuple[bool, str]:
        """saveenv; when it fails, the RAM environment is read and checked again and
        saveenv tried once more (the RAM copy is right: storing it again is the remedy)."""
        self.out["save_sent"] = True
        try:
            return await self.con.save(probe)
        except StepFailed as e:
            if e.reason != "save" or self.s.failure is not None:
                raise
            first = e.detail
        self.con.note(f"saveenv failed ({first[:120]}): reading back, then once more")
        after = await self.con.read_env(probe.size[0] if probe.size else 128 * 1024)
        if verify(plan, after.vars):
            raise StepFailed("save", f"{first}; the RAM environment changed meanwhile")
        persistent, text = await self.con.save(probe)
        self.out["warnings"].append(f"saveenv failed once ({first[:200]}); the second one "
                                    "succeeded")
        return persistent, text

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
        self.step("reboot")
        await self.con.reset_and_stop()
        self.con.prompt = self.options.get("prompt") or ""
        if not await self.con.find_prompt():
            raise StepFailed("prompt", "no prompt came after the reset")
        await self.env.clear_dirty(self.job.mapping_id, "the board was reset")
        after = await self.con.read_env()
        mismatch = verify(plan, after.vars)
        self.out["reboot"] = {"ok": not mismatch, "mismatch": mismatch}
        if mismatch:
            raise StepFailed("verify", "after the reset the board does not hold what was "
                                       "stored (" + ", ".join(m["name"] for m in mismatch[:5])
                             + ")")


async def check_patterns(item: dict[str, Any], values: dict[str, str],
                         path: str = "values") -> None:
    """The values against their parameters' patterns, in the regex worker (an admin's
    expressions never run in the server process). Raises SequenceError."""
    params = params_of(item)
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
    await check_patterns(item, {p.name: p.default for p in params if p.default}, "params")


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
