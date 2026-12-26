"""Jobs: commands, repeating commands, sequences (one mapping or many at once), file
transfers and programs, run on the server (AppState.sequences).

    job = state.sequences.start_sequence(mid, seq, values, who, item=...)   # Job
    bulk = state.sequences.start_bulk(seq, [(mid, values), ...], who)       # Bulk
    job = state.sequences.start_command(mid, cmd, who, repeat_for_s=600)  # repeat_s: a while
    job = state.sequences.start_transfer(mid, "ymodem", [FileSource(...)], who)
    job = state.sequences.start_custom(mid, "Apply env", body, who)   # body(session, job)
    state.sequences.stop(job.id, who)
    await state.sequences.status_of(job_id) / .transcript_text(job_id)   # running or kept

A sequence, a transfer and a program hold the mapping's port alone while they run
(port.attach; bridge.MappingRunner.hold_writers): what other writers send meanwhile is
discarded and counted (Job.discarded). A single or repeating command writes like any
client and is refused while another job holds the port; a repeating one ends after the
time chosen (REPEAT_FOR_DEFAULT_S, at most REPEAT_FOR_MAX_S) or a number of sends. A job
ends when it is done, fails (a step's result says where and why), is stopped, or its
mapping stops or restarts; a repeating command started from the web console also ends a
few seconds after its user's last console of that mapping closed (console_closed). Every
job is audited when it starts and ends (console_run, console_repeat, console_transfer,
console_program; api_... from the REST API) and logged in the mapping's log; hooks.py tells
listeners about it. In the line's traffic history a job is a session of kind "job" in its
starter's name (port.attach; its id, kind, title and item with it), with a job-start and
a job-end event (the end: its state, reason, detail, bytes sent, what other writers lost
meanwhile); what it sends is recorded in that session's name.

A running job is in memory, with at most engine.TRANSCRIPT_MAX of recent transcript; once
it ended its status and transcript go to disk (store.py: data/jobs/, the last 500 jobs or
200 MB, the oldest go first) and it leaves memory (a job that can't be written stays, at
most MEMORY_KEEP of them). The kept jobs are listed again after a restart; one that was
running when the process stopped is "interrupted". wait() lets a caller wait for a job to
end (the REST API's ?wait=, at most WAIT_MAX_S).

Running needs write permission (operators and admins, as typing in the console); the web
layer checks it, and the mapping must be one a console types to (port.unsupported).
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import os
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from ..config import console_encoding
from ..i18n import _
from . import hooks
from .engine import Options, RunResult, Session, SequenceRun, StepFailed, Transcript
from .model import (BREAK_KEY, Command, Sequence, SequenceError, Step, compile_errors,
                    compile_sequence, resolve_params)
from .port import Busy, Gone, Stopped, attach, unsupported_code
from .regexwork import POOL as REGEX_POOL
from .regexwork import check_params, check_regexes
from .store import JobStore, summary_of
from .xmodem import PROTOCOLS, Source, Transfer

if TYPE_CHECKING:
    from ..state import AppState

JOBS_MAX = 300             # queued and running at once
JOBS_DIR = "jobs"          # finished jobs (data folder; store.py)
MEMORY_KEEP = 50           # finished jobs kept in memory when they could not be written
WAIT_MAX_S = 60.0          # the longest wait() (a reverse proxy cuts longer requests)
REPEAT_FOR_DEFAULT_S = 3600.0   # how long a repeating command repeats when not told
REPEAT_FOR_MAX_S = 86400.0
REPEAT_COUNT_MAX = 10_000_000
BULK_TARGETS_MAX = 256
BULK_CONCURRENCY = 32      # a bulk's mappings running at once
BULKS_KEEP = 20            # bulk runs kept for GET .../bulks/{id} (their jobs: on disk)
BULK_ROWS_KEEP = 4096      # ... and their jobs' summaries in all
CONSOLE_GRACE_S = 5.0      # a console closed: its user's repeats end unless one opens again
STOP_WAIT_S = 5.0          # at shutdown, for the jobs to end
TRANSFERS_DIR = "transfers"  # uploads waiting to be sent (data folder)
CSV_MAX_BYTES = 1024 * 1024
BREAK_NAME = "BREAK"       # the title of a repeated BREAK's job
BREAK_REPEAT_S = 1.0
BREAK_REPEAT_MAX_S = 60.0  # (a BREAK stops some devices: never for longer by one click)


def is_sysrq(key: object) -> bool:
    """One of the keys Linux takes after a BREAK (Documentation/admin-guide/sysrq)."""
    return isinstance(key, str) and len(key) == 1 and key.isascii() and (
        key.isdigit() or key.islower())


@dataclass(frozen=True)
class Who:
    """Who starts or stops a job: `user` acts (an account, "(no login) <ip>", the audit
    name of an admin-issued token), `role`, `label` (the audit log's name), `ip`, `rest`
    (the REST API), `account` (the account whose personal library it may use; "" none),
    `token` (the id of the personal access token a REST caller acts with; "" none),
    `actor` (who the traffic history names for what the job sends: history.capture.Actor,
    the name and how it signed in; None: `user`, a token's when `rest`)."""
    user: str
    role: str
    label: str
    ip: str
    rest: bool = False
    account: str = ""
    token: str = ""
    actor: Any = field(default=None, compare=False)


class JobRefused(Exception):
    """A job is not started: `code` (not_found, unsupported, busy, invalid, limit) and an
    English text; `why` the unsupported code (port.unsupported_code), `rows` for a bulk,
    `job` the id of the job that holds the port (busy)."""

    def __init__(self, code: str, text: str, why: str = "",
                 rows: Optional[list[dict[str, Any]]] = None, job: str = "") -> None:
        super().__init__(text)
        self.code, self.why, self.rows, self.job = code, why, rows or [], job


class Job:
    """One job (module docstring); status() is what the API and the page show."""

    def __init__(self, jobs: Jobs, kind: str, mapping_id: str, mapping_name: str, title: str,
                 who: Who, *, item: str = "", level: str = "", params: Optional[dict] = None,
                 exclusive: bool = True, bulk: str = "", steps_total: int = 0) -> None:
        self.jobs = jobs
        self.id = secrets.token_hex(8)
        self.kind, self.mapping_id, self.mapping_name, self.title = kind, mapping_id, \
            mapping_name, title
        self.who, self.item, self.level = who, item, level
        self.params = dict(params or {})
        self.exclusive, self.bulk = exclusive, bulk
        self.origin = "api" if who.rest else "web"
        self.state = "queued"
        self.started = time.time()
        self.ended: Optional[float] = None
        self.step: Optional[int] = None
        self.steps_total = steps_total
        self.run: Optional[SequenceRun] = None
        self.session: Optional[Session] = None
        self.history: Any = None   # its session in the line's traffic history (port.attach)
        self.result: dict[str, Any] = {}
        self.progress: dict[str, Any] = {}
        self.discarded: dict[str, Any] = {"bytes": 0, "sources": []}
        self.transcript = Transcript()
        self.task: Optional[asyncio.Task] = None
        self.stopped_by = ""
        self.persisted = False    # its status and transcript are on disk (store.py)
        self.on_break: Optional[Callable[[Job], None]] = None
        self._stopped = asyncio.Event()   # a stop was asked for

    @property
    def running(self) -> bool:
        return self.state in ("queued", "running")

    def status(self, steps: bool = True, transcript: int = 0) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id, "kind": self.kind, "mapping": self.mapping_id,
            "mapping_name": self.mapping_name, "title": self.title, "item": self.item,
            "level": self.level, "by": self.who.label, "role": self.who.role,
            "ip": self.who.ip, "origin": self.origin, "exclusive": self.exclusive,
            "params": self.params, "state": self.state, "started": round(self.started, 3),
            "ended": round(self.ended, 3) if self.ended else None, "step": self.step,
            "steps_total": self.steps_total, "discarded": self.discarded}
        if self.bulk:
            d["bulk"] = self.bulk
        if self.progress:
            d["progress"] = dict(self.progress)
        if self.stopped_by:
            d["stopped_by"] = self.stopped_by
        res = dict(self.result)
        if not steps:
            res.pop("steps", None)
        elif self.run is not None and "steps" not in res:
            res["steps"] = [s.to_dict() for s in self.run.result.steps]
        d["result"] = res
        if transcript:
            d["transcript"] = self.transcript.tail(transcript)
        return d

    # ---------------- the engine's callbacks
    def _on_step(self, index: int) -> None:
        self.step = index

    def _sent(self, data: bytes) -> None:
        if hooks._listeners:
            hooks.emit(hooks.JobEvent("sent", self.status(steps=False), data=data))

    def _progress(self, status: dict[str, Any]) -> None:
        self.progress = status


class Bulk:
    """One sequence on many mappings (start_bulk): a job each — the Job while it runs, its
    summary (a status without the steps) once it ended (ended(): nothing of a finished job
    stays in memory but that)."""

    def __init__(self, title: str, who: Who, item: str = "") -> None:
        self.id = secrets.token_hex(8)
        self.title, self.who, self.item = title, who, item
        self.started = time.time()
        self.jobs: list[Job | dict[str, Any]] = []

    def ended(self, job: Job) -> None:
        for i, j in enumerate(self.jobs):
            if j is job:
                self.jobs[i] = job.status(steps=False)

    def running_jobs(self) -> list[Job]:
        return [j for j in self.jobs if isinstance(j, Job) and j.running]

    def status(self) -> dict[str, Any]:
        rows = [j.status(steps=False) if isinstance(j, Job) else j for j in self.jobs]
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        running = bool(self.running_jobs())
        return {"id": self.id, "title": self.title, "item": self.item, "by": self.who.label,
                "started": round(self.started, 3),
                "state": "running" if running else "done", "counts": counts, "jobs": rows}


def summary(status: dict[str, Any]) -> str:
    """A job's result in words, from its status (English: the audit log, the mapping's
    log, the transcript's header)."""
    r = status.get("result") or {}
    progress = status.get("progress") or {}
    state = r.get("state") or status.get("state", "")
    if state == "done":
        out = "done"
        if status.get("kind") == "transfer" and progress:
            out += f" ({progress.get('bytes', 0)} bytes)"
        if status.get("kind") == "repeat" and progress:
            out += f" (sent {progress.get('sent', 0)} times)"
        if r.get("detail"):
            out += f": {r['detail']}"
    else:
        step = r.get("step")
        out = state + (f" at step {step + 1}" if isinstance(step, int) else "")
        if r.get("detail"):
            out += f": {r['detail']}"
    discarded = (status.get("discarded") or {}).get("bytes")
    if discarded:
        out += f"; {discarded} bytes from other writers discarded"
    return out


# the reasons whose detail holds nothing of the traffic (what was typed, what the device
# answered, a board's values)
_PLAIN_REASONS = ("busy", "mapping_stopped", "stopped", "port", "unsupported", "cancelled",
                  "interrupted")


def plain_detail(result: dict[str, Any]) -> str:
    """A job's detail as viewers may read it (the line's history, the mapping's log): why it
    ended in general; the rest is in the job's result and transcript (operators)."""
    detail, reason = str(result.get("detail") or ""), result.get("reason") or ""
    if not detail or not reason or reason in _PLAIN_REASONS:
        return detail if reason else ""
    return f"{reason}: see the job's result"


def header_of(status: dict[str, Any]) -> str:
    """A transcript file's first lines, from the job's status."""
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(status.get("started") or 0))
    lines = [f"# ser2netweb {status.get('kind')} “{status.get('title')}” on "
             f"{status.get('mapping_name')} ({status.get('mapping')}), job {status.get('id')}",
             f"# started {when} by {status.get('by')} ({status.get('origin')}, "
             f"{status.get('ip')})"]
    params = status.get("params") or {}
    if params:
        lines.append("# parameters: " + ", ".join(f"{k}={v}" for k, v in params.items()))
    if status.get("result"):
        lines.append(f"# result: {summary(status)}")
    return "\n".join(lines)


def _tail(entries: list, n: int) -> list[dict[str, Any]]:
    return [{"t": round(e[0], 3), "kind": e[1], "text": e[2]} for e in entries[-n:]]


def mapping_refs(mappings: Any) -> Callable[[str], Optional[str]]:
    """The mapping's id from its id or name (a CSV's column; None: no mapping, or a name
    several have), from the mappings as they are now."""
    ids, names = set(), {}
    for m in mappings:
        ids.add(m.id)
        names[m.name] = m.id if m.name not in names else None
    return lambda ref: ref if ref in ids else names.get(ref)


def parse_targets_csv(text: str, seq: Sequence, lookup: Callable[[str], Optional[str]]
                      ) -> list[tuple[str, dict[str, str]]]:
    """A bulk run's mappings and values from CSV text: a header row with "mapping" (a
    mapping's id or name: `lookup` gives the id) and the parameters' names, then a row per
    mapping (comma, semicolon or tab between the fields). Raises SequenceError naming the
    row."""
    if len(text.encode("utf-8", "replace")) > CSV_MAX_BYTES:
        raise SequenceError("csv", _("is larger than {0} KiB").format(CSV_MAX_BYTES // 1024))
    text = text.lstrip("﻿")
    # the separator the header row has most of (no csv.Sniffer: it can take very long on one
    # long line, and it takes doubled quotation marks for the end of a value)
    first = next((line for line in text.splitlines() if line.strip()), "")
    sep = max(",;\t", key=first.count)
    try:
        rows = [r for r in csv.reader(io.StringIO(text.replace("\0", "")), delimiter=sep,
                                    skipinitialspace=True)
                if any(c.strip() for c in r)]
    except csv.Error as e:   # (a field over the csv module's limit, a stray quote ...)
        raise SequenceError("csv", _("is not CSV that can be read: {0}").format(e)) from None
    if not rows:
        raise SequenceError("csv", _("is empty: a header row (mapping and the parameters' "
                                     "names), then a row per mapping"))
    head = [h.strip() for h in rows[0]]
    if "mapping" not in head:
        raise SequenceError("csv", _("row 1: the header needs a column named “mapping”"))
    names = {p.name for p in seq.params}
    unknown = [h for h in head if h and h != "mapping" and h not in names]
    if unknown:
        raise SequenceError("csv", _("row 1: not a parameter of “{0}”: {1}").format(
            seq.name, ", ".join(unknown)))
    out = []
    for n, row in enumerate(rows[1:], 2):
        values = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(head) if h}
        ref = values.pop("mapping", "")
        mid = lookup(ref)
        if mid is None:
            raise SequenceError("csv", _("row {0}: no mapping has the id or name {1}").format(
                n, repr(ref)))
        out.append((mid, {k: v for k, v in values.items() if v != ""}))
    return out


# the note a kept transcript begins with when its beginning was dropped (Jobs._persist)
_CUT_NOTE = re.compile(r"\[\.\.\. (\d+) characters of the beginning left out\]")


class Jobs:
    def __init__(self, state: AppState) -> None:
        self.state = state
        self._jobs: OrderedDict[str, Job] = OrderedDict()   # running, and not yet on disk
        self._bulks: OrderedDict[str, Bulk] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()
        data_dir = getattr(state, "data_dir", None)
        self.store: Optional[JobStore] = (JobStore(os.path.join(data_dir, JOBS_DIR))
                                          if data_dir else None)

    async def load(self) -> None:
        """At start: the jobs kept on disk (an interrupted one noted in the log); the regex
        workers may be started (again, after a stop_all)."""
        REGEX_POOL.open()
        if self.store is None:
            return
        try:
            await asyncio.to_thread(self.store.load)
        except Exception as e:   # (the job history never keeps the server from starting)
            self.state.log(f"console jobs: the jobs kept could not all be read: "
                           f"{type(e).__name__}: {e}")
        for note in self.store.notes:
            self.state.log(note)
        self.store.notes.clear()

    # ---------------- looking
    def get(self, jid: str) -> Optional[Job]:
        """A job in memory (running, or not yet on disk)."""
        return self._jobs.get(jid)

    def get_bulk(self, bid: str) -> Optional[Bulk]:
        return self._bulks.get(bid)

    def listing(self, mapping_id: str = "") -> list[dict[str, Any]]:
        """The jobs' statuses without their steps (store.summary_of): running first, then
        the finished ones (in memory and on disk), newest first."""
        out = [summary_of(j.status(steps=False)) for j in self._jobs.values()
               if not mapping_id or j.mapping_id == mapping_id]
        if self.store is not None:
            seen = {s["id"] for s in out}
            out += [s for s in self.store.summaries()
                    if s.get("id") not in seen and (not mapping_id
                                                    or s.get("mapping") == mapping_id)]
        running = ("queued", "running")
        return sorted(out, key=lambda s: (s.get("state") not in running,
                                          -(s.get("started") or 0)))

    async def status_of(self, jid: str, transcript: int = 0) -> Optional[dict[str, Any]]:
        """A job's status with its steps (and its last `transcript` entries), from memory or
        disk; None when no job has this id."""
        job = self._jobs.get(jid)
        if job is not None:
            return job.status(transcript=transcript)
        if self.store is None or not self.store.has(jid):
            return None
        status = await asyncio.to_thread(self.store.status, jid)
        if status is not None and transcript:
            entries = await asyncio.to_thread(self.store.transcript, jid) or []
            status["transcript"] = _tail(entries, transcript)
        return status

    async def entries_of(self, jid: str) -> Optional[tuple[int, list[tuple[float, str, str]]]]:
        """A job's transcript, from memory or disk: (how many characters of its beginning were
        dropped, its entries). So a character has the same number in every call. None: no job
        has this id."""
        job = self._jobs.get(jid)
        if job is not None:
            return job.transcript.dropped, list(job.transcript.entries)
        if self.store is None or not self.store.has(jid):
            return None
        kept = await asyncio.to_thread(self.store.transcript, jid) or []
        entries = [(float(ts), str(kind), str(text)) for ts, kind, text in kept]
        # (_persist put the number there)
        if entries and entries[0][1] == "note" and (cut := _CUT_NOTE.fullmatch(entries[0][2])):
            return int(cut[1]), entries[1:]
        return 0, entries

    async def transcript_text(self, jid: str) -> Optional[str]:
        """A job's transcript as a text file (Transcript.render), or None."""
        # (rendered in a worker thread: a full one takes a while)
        job = self._jobs.get(jid)
        if job is not None:
            return await asyncio.to_thread(job.transcript.copy().render,
                                           header_of(job.status(steps=False)))
        if self.store is None or not self.store.has(jid):
            return None
        status = await asyncio.to_thread(self.store.status, jid)
        entries = await asyncio.to_thread(self.store.transcript, jid)
        if status is None:
            return None
        t = Transcript(limit=1 << 62)
        t.entries.extend(tuple(e) for e in entries or [])
        return await asyncio.to_thread(t.render, header_of(status))

    def holder(self, mapping_id: str) -> Optional[Job]:
        """The running job that holds a mapping's port."""
        return next((j for j in self._jobs.values()
                     if j.mapping_id == mapping_id and j.running and j.exclusive
                     and j.state == "running"), None)

    def running_on(self, mapping_id: str) -> list[Job]:
        """The jobs that run on a mapping, or are about to."""
        return [j for j in self._jobs.values() if j.mapping_id == mapping_id and j.running]

    def writers(self, mapping_id: str) -> dict[str, Any]:
        """For a sequence's start dialog: whether jobs can run on the mapping, who else
        writes to it now (bridge.MappingRunner.other_writers), and the job that holds it."""
        mapping = self.state.config.get_mapping(mapping_id)
        runner = self.state.supervisor.get_runner(mapping_id)
        if mapping is None:
            raise JobRefused("not_found", _("no such mapping"))
        code, text = unsupported_code(mapping, runner)
        held = getattr(runner, "writer_hold", None) if runner is not None else None
        job = self.holder(mapping_id)
        return {"mapping": mapping_id, "name": mapping.name, "supported": not code,
                "reason": code, "detail": text,
                "writers": getattr(runner, "other_writers", list)() if not code else [],
                "held_by": (job.status(steps=False) if job is not None else
                            {"title": held.label} if held is not None else None),
                "encoding": console_encoding(mapping.options)}

    # ---------------- starting
    def _target(self, mapping_id: str) -> tuple[Any, Any]:
        mapping = self.state.config.get_mapping(mapping_id)
        runner = self.state.supervisor.get_runner(mapping_id)
        if mapping is None:
            raise JobRefused("not_found", _("no such mapping"))
        code, text = unsupported_code(mapping, runner)
        if code:
            raise JobRefused("unsupported", text, why=code)
        return mapping, runner

    def _room(self, n: int = 1) -> None:
        running = sum(1 for j in self._jobs.values() if j.running)
        if running + n > JOBS_MAX:
            raise JobRefused("limit", _("too many jobs are running ({0} at most)").format(
                JOBS_MAX))

    def _busy(self, runner: Any) -> None:
        held = getattr(runner, "writer_hold", None)
        if held is not None:
            raise JobRefused("busy", f"{held.label} holds the serial port", job=held.job)

    def _label(self, job: Job) -> str:
        """The job as the other writers' refusals and the mapping's log name it."""
        return f"{job.kind} “{job.title}” (job {job.id}, {job.who.label})"

    async def wait(self, job: Job, seconds: float) -> bool:
        """Wait until `job` ends, at most `seconds` (and never more than WAIT_MAX_S);
        whether it did."""
        if job.task is None or job.task.done():
            return not job.running
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(job.task), min(max(seconds, 0), WAIT_MAX_S))
        return not job.running

    def _add(self, job: Job, coro: Awaitable[None]) -> Job:
        self._jobs[job.id] = job
        task = asyncio.ensure_future(self._lifecycle(job, coro))
        job.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._trim()
        return job

    def compile(self, mapping_id: str, seq: Sequence, values: dict[str, str]) -> list:
        mapping = self.state.config.get_mapping(mapping_id)
        enc = console_encoding(mapping.options) if mapping is not None else "utf-8"
        return compile_sequence(seq, values, enc)

    async def start_sequence(self, mapping_id: str, seq: Sequence, values: Any, who: Who, *,
                             item: str = "", level: str = "", bulk: str = "",
                             gate: Optional[asyncio.Semaphore] = None,
                             checked: bool = False,
                             on_break: Optional[Callable[[Job], None]] = None) -> Job:
        """Run `seq` with `values` (checked: model.resolve_params, and unless `checked` its
        regular expressions and its parameters' patterns in the regex worker) on a mapping,
        holding its port. `on_break(job)`: one of its BREAKs is on the line. Raises
        JobRefused (SequenceError: invalid values or expressions)."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        resolved = resolve_params(seq, values)
        if not checked:
            await check_regexes(seq)
            await check_params(seq, resolved)
            mapping, runner = self._target(mapping_id)   # (as it is after the check)
            self._busy(runner)
        actions = compile_sequence(seq, resolved, console_encoding(mapping.options))
        job = Job(self, "sequence", mapping.id, mapping.name, seq.name, who, item=item,
                  level=level, params=resolved, bulk=bulk, steps_total=len(actions))
        job.on_break = on_break
        options = Options(char_delay=seq.char_delay_ms / 1000, line_delay=seq.line_delay_ms / 1000,
                          echo_timeout=seq.echo_timeout_s)

        async def body(session: Session) -> None:
            run = job.run = SequenceRun(session, actions, on_step=job._on_step)
            res: RunResult = await run.run()
            job.result = res.to_dict()

        return self._add(job, self._attached(job, runner, mapping, body, options=options,
                                             errors=compile_errors(seq), gate=gate))

    async def start_bulk(self, seq: Sequence, targets: list[tuple[str, Any]], who: Who, *,
                         item: str = "", level: str = "") -> Bulk:
        """Run `seq` on many mappings at once (at most BULK_CONCURRENCY at a time), each
        with its own values. Every target is checked first (the mapping exists, its
        values, their patterns): any problem refuses the whole run (JobRefused "invalid",
        with `rows`). A mapping a job can't run on now (stopped, held by another job) gets
        a failed job."""
        if not targets:
            raise JobRefused("invalid", _("no mapping to run on"))
        if len(targets) > BULK_TARGETS_MAX:
            raise JobRefused("invalid", _("at most {0} mappings at once").format(
                BULK_TARGETS_MAX))
        await check_regexes(seq)       # (SequenceError: refused whole)
        rows, checked, seen = [], [], set()
        for n, (mid, values) in enumerate(targets):
            mapping = self.state.config.get_mapping(mid)
            problem = ""
            if mapping is None:
                problem = _("no mapping has the id {0}").format(repr(mid))
            elif mid in seen:
                problem = _("this mapping is listed twice")
            else:
                try:
                    resolved = resolve_params(seq, values)
                    await check_params(seq, resolved)
                    compile_sequence(seq, resolved, console_encoding(mapping.options))
                    checked.append((mid, resolved))
                except SequenceError as e:
                    problem = str(e)
            seen.add(mid)
            if problem:
                rows.append({"row": n, "mapping": mid, "error": problem})
        if rows:
            raise JobRefused("invalid", _("some mappings or values are not right"), rows=rows)
        self._room(len(checked))
        bulk = Bulk(seq.name, who, item)
        gate = asyncio.Semaphore(BULK_CONCURRENCY)
        for mid, resolved in checked:
            try:
                job = await self.start_sequence(mid, seq, resolved, who, item=item, level=level,
                                                bulk=bulk.id, gate=gate, checked=True)
            except JobRefused as e:
                mapping = self.state.config.get_mapping(mid)
                job = Job(self, "sequence", mid, mapping.name if mapping else mid, seq.name,
                          who, item=item, level=level, params=resolved, bulk=bulk.id,
                          steps_total=len(seq.steps))
                job.state, job.ended = "failed", time.time()
                job.result = {"state": "failed", "reason": e.code if e.code == "busy"
                              else "unsupported", "detail": str(e), "step": None,
                              "bytes_sent": 0, "why": e.why}
                self._jobs[job.id] = job
                task = asyncio.ensure_future(self._persist(job))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            bulk.jobs.append(job)
            if not job.running:
                bulk.ended(job)
        self._bulks[bulk.id] = bulk
        self._trim_bulks()
        self._audit(who, "console_bulk", f"“{seq.name}” on {len(bulk.jobs)} mappings "
                                         f"(bulk {bulk.id})")
        return bulk

    def start_command(self, mapping_id: str, cmd: Command, who: Who, *, item: str = "",
                      level: str = "", repeat_for_s: Any = None,
                      repeat_count: Any = None) -> Job:
        """Send a command once, or every repeat_s seconds: for `repeat_for_s` seconds
        (REPEAT_FOR_DEFAULT_S when not given, at most REPEAT_FOR_MAX_S) and, when given, at
        most `repeat_count` times; until stopped. It writes like any client (no hold), so
        it is refused while a job holds the port. Raises JobRefused ("invalid": a limit
        out of range). A repeat never sends faster than asked, whatever a pause does on a
        platform: each send waits on the monotonic clock until it is due — the n-th at the
        start + n × repeat_s at the soonest, and a repeat_s after the one before it — so
        it sends at most once per repeat_s since the start."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        seq = cmd.as_sequence()
        actions = compile_sequence(seq, {}, console_encoding(mapping.options))
        kind = "repeat" if cmd.repeat_s else "command"
        for_s, count = REPEAT_FOR_DEFAULT_S, 0
        if cmd.repeat_s:
            if repeat_for_s is not None:
                if isinstance(repeat_for_s, bool) or not isinstance(repeat_for_s, (int, float)) \
                        or not 1 <= repeat_for_s <= REPEAT_FOR_MAX_S:
                    raise JobRefused("invalid", _("repeat_for_s must be 1 to {0} "
                                                 "seconds").format(f"{REPEAT_FOR_MAX_S:g}"))
                for_s = float(repeat_for_s)
            if repeat_count is not None:
                if isinstance(repeat_count, bool) or not isinstance(repeat_count, int) \
                        or not 1 <= repeat_count <= REPEAT_COUNT_MAX:
                    raise JobRefused("invalid", _("repeat_count must be 1 to {0}").format(
                        REPEAT_COUNT_MAX))
                count = repeat_count
        job = Job(self, kind, mapping.id, mapping.name, cmd.name, who, item=item, level=level,
                  exclusive=False, steps_total=1)
        if cmd.repeat_s:
            job.progress = {"sent": 0, "missed": 0, "every_s": cmd.repeat_s,
                            "ends_at": round(time.time() + for_s, 3), "count": count or None}

        async def once(session: Session) -> None:
            run = job.run = SequenceRun(session, actions, on_step=job._on_step)
            job.result = (await run.run()).to_dict()

        async def repeat(session: Session) -> None:
            session.start()
            sent = missed = 0
            action = actions[0]
            job.step = 0
            start = time.monotonic()
            end = start + for_s
            last = start - cmd.repeat_s       # (when the last send began)
            job.progress["ends_at"] = round(time.time() + for_s, 3)
            job.transcript.add("note", f"sending “{action.shown}” every {cmd.repeat_s:g} s "
                                       f"for {for_s:g} s" + (f", at most {count} times"
                                                             if count else ""))
            why = ""
            try:
                while True:
                    if count and sent + missed >= count:
                        why = (f"sent {count} times as asked" if not missed else
                               f"sent {sent} of {count} times")
                        break
                    now = time.monotonic()
                    if now >= end:
                        why = f"repeated for {for_s:g} s as asked"
                        break
                    due = max(start + (sent + missed) * cmd.repeat_s, last + cmd.repeat_s)
                    if now < due:     # (looked at again after the pause: it may end early)
                        await session.delay(min(due, end) - now)
                        continue
                    last = now
                    if not self.may_still_write(job.who):
                        raise StepFailed("stopped", f"{job.who.label} may no longer write to "
                                                    "the device (signed out of the account, "
                                                    "token deleted, role changed)")
                    try:
                        if action.brk:
                            await session.send_break(action.ms)
                        elif action.lines:
                            for line in action.lines:
                                await session.write(line + action.eol)
                        else:
                            await session.write(action.data)
                        sent += 1
                    except StepFailed as e:
                        if e.reason not in ("port", "busy"):
                            raise
                        missed += 1
                    job.progress.update(sent=sent, missed=missed)
                if missed:
                    why += (f" ({missed} missed: the serial port was not open or another job "
                            "held it)")
                job.transcript.add("note", why)
                job.result = {"state": "done", "reason": "", "detail": why, "step": None,
                              "bytes_sent": session.bytes_sent}
            except StepFailed as e:
                failure = session.failure or e
                job.result = {"state": "done" if failure.reason == "stopped" else "failed",
                              "reason": "" if failure.reason == "stopped" else failure.reason,
                              "detail": failure.detail, "step": None,
                              "bytes_sent": session.bytes_sent}
            finally:
                await session.close()

        return self._add(job, self._attached(job, runner, mapping,
                                             repeat if cmd.repeat_s else once,
                                             exclusive=False))

    # ---------------- serial BREAKs (3.13.0)
    def start_break(self, mapping_id: str, who: Who, *, ms: int = 0,
                    repeat_for_s: float = BREAK_REPEAT_MAX_S) -> Job:
        """A BREAK every second (BREAK_REPEAT_S; a longer one with a pause after it), e.g. to
        reach a device's monitor while it boots: a repeating command, so it ends as one does,
        and after BREAK_REPEAT_MAX_S at the latest. Raises JobRefused."""
        every = max(BREAK_REPEAT_S, ms / 1000 + 0.5)
        return self.start_command(
            mapping_id, Command(BREAK_NAME, key=BREAK_KEY, repeat_s=every, ms=ms), who,
            repeat_for_s=min(repeat_for_s, BREAK_REPEAT_MAX_S))

    def repeated_break(self, user: str, mapping_id: str) -> Optional[Job]:
        """The repeated BREAK `user` started on the mapping from the web UI, if one runs."""
        return next((j for j in self._jobs.values() if j.running and j.kind == "repeat"
                     and j.title == BREAK_NAME and not j.item and j.mapping_id == mapping_id
                     and j.who.user == user and not j.who.rest), None)

    async def start_sysrq(self, mapping_id: str, key: str, who: Who, *, ms: int = 0,
                          on_break: Optional[Callable[[Job], None]] = None) -> Job:
        """A BREAK and the SysRq key `key` (is_sysrq) for a Linux console, alone on the port, so
        that nothing another writer sends is taken for the key. `on_break(job)`: the BREAK is
        on the line (whatever comes after). Raises JobRefused."""
        seq = Sequence(name=f"SysRq {key}", steps=[
            Step("send", key=BREAK_KEY, ms=ms),
            Step("delay", seconds=0.05),   # (the receiver is past the break condition)
            Step("send", text=key, eol="none")])
        return await self.start_sequence(mapping_id, seq, {}, who, on_break=on_break)

    def may_still_write(self, who: Who) -> bool:
        """Does whoever started a long job still have write permission? (A repeat ends when
        not: an account deleted or no longer an operator, a REST token deleted, expired or
        made read-only, a personal access token deleted, expired, resting or switched off with
        all of them, open access switched below operator; an assistant token as the desk says:
        revoked, paused, the time it may act in over.)"""
        from ..config import ROLE_RANK
        from ..aitokens import owner_rests
        cfg = self.state.config
        if who.token and any(t.id == who.token for t in cfg.assistant_tokens):
            return self.state.desk.may_go_on(who.token)
        need = ROLE_RANK["operator"]
        if who.token:   # a personal access token: it acts as its account, at most its role
            mine = next((t for t in cfg.personal_tokens if t.id == who.token), None)
            if (mine is None or mine.expired() or cfg.personal_tokens_enabled is not True
                    or ROLE_RANK.get(mine.role, 0) < need):
                return False
            owner = cfg.token_owner(mine)
            return (owner is not None and owner.username == who.account
                    and ROLE_RANK.get(owner.role, 0) >= need
                    and owner_rests(self.state, owner, mine.created,
                                    cfg.personal_token_idle_days) is not True)
        if who.account:
            user = cfg.get_user(who.account)
            return user is not None and ROLE_RANK.get(user.role, 0) >= need
        if who.label.startswith("api-token:"):
            name = who.label[len("api-token:"):]
            tok = next((t for t in cfg.api_tokens if t.name == name), None)
            return tok is not None and not tok.expired() and ROLE_RANK.get(tok.role, 0) >= need
        if who.label == "api-token":
            return bool(cfg.api_token_hash) and ROLE_RANK.get(cfg.api_token_role, 0) >= need
        if who.label == "(no login)":
            ui = cfg.admin_ui
            return not ui.require_login and ROLE_RANK.get(ui.anonymous_role, 0) >= need
        return True

    def transfer_problem(self, mapping_id: str) -> None:
        """Can a file transfer start on the mapping now? Raises JobRefused (not_found,
        unsupported — also when its line settings lose bytes: XON/XOFF flow control or
        fewer than 8 data bits —, busy, limit). Checked before an upload is read too."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        ser = getattr(runner, "serial_instance", None)
        xonxoff = getattr(ser, "xonxoff", None) if ser is not None else None
        bytesize = getattr(ser, "bytesize", None) if ser is not None else None
        if xonxoff is None:
            xonxoff = mapping.serial.flowcontrol == "xonxoff"
        if bytesize is None:
            bytesize = mapping.serial.bytesize
        if xonxoff is True or (isinstance(bytesize, int) and bytesize < 8):
            raise JobRefused("unsupported", "the serial port's settings lose bytes of a binary "
                                            "transfer (XON/XOFF flow control or fewer than 8 "
                                            "data bits): change them first", why="line")

    def start_transfer(self, mapping_id: str, protocol: str, files: list[Source], who: Who,
                       *, cleanup: Optional[Callable[[], Any]] = None) -> Job:
        """Send files with XMODEM / YMODEM (xmodem.py), holding the port. `cleanup` runs
        when the job ends (the uploaded file is deleted)."""
        try:
            self.transfer_problem(mapping_id)
            mapping, runner = self._target(mapping_id)
            if protocol not in PROTOCOLS:
                raise JobRefused("invalid", f"protocol must be one of {', '.join(PROTOCOLS)}")
            if not files or (protocol != "ymodem" and len(files) != 1):
                raise JobRefused("invalid", "XMODEM sends one file, YMODEM one or more")
        except JobRefused:
            if cleanup is not None:
                cleanup()
            raise
        title = ", ".join(f.name for f in files)
        job = Job(self, "transfer", mapping.id, mapping.name, title, who,
                  params={"protocol": protocol})
        job.progress = {"protocol": protocol, "bytes": 0, "total": sum(f.size for f in files)}

        async def body(session: Session) -> None:
            session.start()
            t = Transfer(session, protocol, files, progress=job._progress)
            try:
                job.progress = t.status()
                status = await t.run()
                job.progress = status
                job.result = {"state": "done", "reason": "", "detail": "", "step": None,
                              "bytes_sent": session.bytes_sent}
            except StepFailed as e:
                failure = session.failure or e
                job.progress = t.status()
                job.result = {"state": "stopped" if failure.reason == "stopped" else "failed",
                              "reason": failure.reason, "detail": failure.detail,
                              "step": None, "bytes_sent": session.bytes_sent}
                job.transcript.add("error", failure.detail)
            finally:
                await session.close()
                for f in files:
                    closer = getattr(f, "close", None)
                    if closer is not None:
                        with contextlib.suppress(Exception):
                            await closer()

        return self._add(job, self._attached(job, runner, mapping, body, binary=True,
                                             cleanup=cleanup))

    def start_custom(self, mapping_id: str, title: str,
                     body: Callable[[Session, Job], Awaitable[Optional[dict]]], who: Who, *,
                     exclusive: bool = True, options: Optional[Options] = None,
                     errors: Any = (), kind: str = "program", binary: bool = False,
                     params: Optional[dict] = None) -> Job:
        """Run a program on a mapping: `body(session, job)` drives the device with the
        session's primitives (engine.Session) and returns a result dict (merged into
        job.result; "state" defaults to done). A StepFailed it raises (or lets through)
        fails the job with its reason; set job.step / job.steps_total / job.progress to
        show where it is. The port is held unless exclusive=False; the job is audited,
        logged, stoppable and told to the hooks like any other. For the features built on
        this package (a bootloader's environment, ...)."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        job = Job(self, kind, mapping.id, mapping.name, title, who, exclusive=exclusive,
                  params=params)

        async def run(session: Session) -> None:
            session.start()
            try:
                out = await body(session, job) or {}
                if session.errors:   # (else a program that ended well is done, whatever
                    await session.errors_looked()   # became of the mapping meanwhile)
                job.result = {"state": "done", "reason": "", "detail": "", "step": job.step,
                              "bytes_sent": session.bytes_sent, **out}
            except StepFailed as e:
                failure = session.failure or e
                job.result = {"state": "stopped" if failure.reason == "stopped" else "failed",
                              "reason": failure.reason, "detail": failure.detail,
                              "step": job.step, "bytes_sent": session.bytes_sent}
                job.transcript.add("error", failure.detail)
            finally:
                await session.close()

        return self._add(job, self._attached(job, runner, mapping, run, options=options,
                                             errors=errors, exclusive=exclusive,
                                             binary=binary))

    # ---------------- running
    async def _attached(self, job: Job, runner: Any, mapping: Any,
                        body: Callable[[Session], Awaitable[None]], *,
                        options: Optional[Options] = None, errors: Any = (),
                        exclusive: bool = True, binary: bool = False,
                        gate: Optional[asyncio.Semaphore] = None,
                        cleanup: Optional[Callable[[], Any]] = None) -> None:
        """Run `body` on the mapping's port (port.attach), the job's state around it."""
        try:
            async with gate if gate is not None else contextlib.nullcontext():
                if job._stopped.is_set():
                    job.result = {"state": "stopped", "reason": "stopped",
                                  "detail": f"stopped by {job.stopped_by} before it began",
                                  "step": None, "bytes_sent": 0}
                    return
                if gate is not None:   # (it waited: the mapping may have been restarted)
                    try:
                        mapping, runner = self._target(job.mapping_id)
                    except JobRefused as e:
                        job.result = {"state": "failed", "reason": "mapping_stopped"
                                      if e.why == "stopped" else "unsupported",
                                      "detail": str(e), "step": None, "bytes_sent": 0}
                        return
                try:
                    async with attach(runner, self._label(job), exclusive=exclusive, job=job.id,
                                      encoding=console_encoding(mapping.options),
                                      who=job.who, keep_session=True,
                                      meta={"job_kind": job.kind, "title": job.title,
                                            "item": job.item},
                                      start={"job": job.id, "job_kind": job.kind,
                                             "title": job.title, "item": job.item,
                                             "exclusive": exclusive},
                                      stopped=job._stopped) as port:
                        if not binary:   # (from the first byte: the port may open now)
                            port.inbox.on_text = lambda text: job.transcript.add("received",
                                                                                   text)
                        if (on_break := job.on_break) is not None:
                            port.link.on_break = lambda: on_break(job)
                        job.history = port.session
                        job.state = "running"
                        self._started(job, runner)
                        if self.store is not None:   # (found at the next start if it never
                            await asyncio.to_thread(  # ends: "interrupted")
                                self.store.started, job.status(steps=False))
                        await port.link.wait_open()
                        session = job.session = Session(port.link, port.inbox,
                                                        options=options, errors=errors,
                                                        transcript=job.transcript,
                                                        on_sent=job._sent)
                        session.from_beginning()   # (what came as its port opened too)
                        if job._stopped.is_set():
                            session.stop("stopped", f"stopped by {job.stopped_by}")
                        try:
                            await body(session)
                        finally:
                            if port.hold is not None:
                                job.discarded = port.hold.report()
                except Busy as e:
                    job.result = {"state": "failed", "reason": "busy",
                                  "detail": f"{e} holds the serial port", "step": None,
                                  "bytes_sent": 0}
                except Stopped:   # (it waited for a pattern on DTR / RTS to end)
                    job.result = {"state": "stopped", "reason": "stopped",
                                  "detail": f"stopped by {job.stopped_by} before it began",
                                  "step": None, "bytes_sent": 0}
                except Gone as e:
                    job.result = {"state": "failed", "reason": "mapping_stopped",
                                  "detail": str(e), "step": None, "bytes_sent": 0}
        finally:
            if cleanup is not None:
                with contextlib.suppress(Exception):
                    cleanup()

    async def _lifecycle(self, job: Job, coro: Awaitable[None]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            job.result = job.result or {"state": "stopped", "reason": "stopped",
                                        "detail": "ser2netweb stopped", "step": job.step,
                                        "bytes_sent": 0}
            raise
        except SequenceError as e:
            job.result = {"state": "failed", "reason": "invalid", "detail": str(e),
                          "step": job.step, "bytes_sent": 0}
        except Exception as e:  # a bug must not leave the job running for good
            job.result = {"state": "failed", "reason": "failed",
                          "detail": f"{type(e).__name__}: {e}", "step": job.step,
                          "bytes_sent": 0}
            self.state.log(f"console job {job.id} failed: {type(e).__name__}: {e}")
        finally:
            job.state = job.result.get("state") or "failed"
            if job.state == "running":
                job.state = "failed"
            job.ended = time.time()
            if job.run is not None and "steps" not in job.result:
                job.result["steps"] = [s.to_dict() for s in job.run.result.steps]
            desk = getattr(self.state, "desk", None)
            if desk is not None and job.session is not None and job.session.part:
                desk.unfinished.left(   # (it ended in the middle of a line)
                    f"m-{job.mapping_id}", "" if job.session.part_secret else job.who.label,
                    bytes(job.session.part), job.session.part_at, job.session.part_binary,
                    getattr(job.session.link, "label", ""))
            # nothing of the device stays with the job: its session (the inbox, the link and
            # through it the runner) and its run go (a bulk run keeps only its summary)
            job.session, job.run = None, None
            self._history_end(job)
            self._ended(job)
            await self._persist(job)
            bulk = self._bulks.get(job.bulk) if job.bulk else None
            if bulk is not None:
                bulk.ended(job)
            self._trim()

    async def _persist(self, job: Job) -> None:
        """A finished job's status and transcript to disk (store.py); it then leaves memory
        (a bulk run still holds it, without its transcript). Kept in memory when they can't
        be written."""
        if self.store is None:
            return
        entries = [list(e) for e in job.transcript.entries]
        if job.transcript.dropped:
            entries.insert(0, [job.started, "note", f"[... {job.transcript.dropped} characters "
                                                    "of the beginning left out]"])
        ok = await asyncio.to_thread(self.store.finished, job.status(), entries)
        if ok:
            job.persisted = True
            job.transcript = Transcript()
            self._jobs.pop(job.id, None)

    def _mapping_log(self, mapping_id: str, text: str) -> None:
        runner = self.state.supervisor.get_runner(mapping_id)
        log = getattr(runner, "_log", None)
        if log is not None:
            log(text)
        else:
            self.state.log(text)

    def _audit(self, who: Who, action: str, detail: str) -> None:
        self.state.audit(who.ip, ("api_" if who.rest else "") + action, detail, user=who.label)

    @staticmethod
    def _action(job: Job) -> str:
        return {"sequence": "console_run", "command": "console_run", "repeat": "console_repeat",
                "transfer": "console_transfer",
                "bootenv": "bootenv_job"}.get(job.kind, "console_program")

    def _started(self, job: Job, runner: Any) -> None:
        what = f"{job.kind} “{job.title}”"
        self._mapping_log(job.mapping_id, f"{what} started by {job.who.label} (job {job.id})"
                          + ("; it holds the serial port" if job.exclusive else ""))
        if not job.bulk:
            self._audit(job.who, self._action(job), f"{job.mapping_name}: {what} (job {job.id})"
                        + (f", {', '.join(f'{k}={v}' for k, v in job.params.items())}"
                           if job.params and job.kind == "sequence" else ""))
        hooks.emit(hooks.JobEvent("start", job.status(steps=False)))

    @staticmethod
    def _history_end(job: Job) -> None:
        """The job-end event and the close of the job's traffic history session (once its
        result is known). Viewers read it: nothing of the traffic is in it (plain_detail).
        Never raises: the history only queues."""
        hs, job.history = job.history, None
        if hs is None:
            return
        r = job.result
        try:
            hs.event("job-end", hs.user, job=job.id, state=job.state,
                     reason=r.get("reason", ""), detail=plain_detail(r)[:500],
                     bytes_sent=r.get("bytes_sent", 0),
                     discarded=(job.discarded or {}).get("bytes", 0))
            hs.close(job.state)
        except Exception:
            pass

    def _ended(self, job: Job) -> None:
        status = job.status(steps=False)
        text = summary(status)
        what = f"{job.kind} “{job.title}”"
        # (viewers read the mapping's log)
        shown = summary({**status, "result": {**job.result, "detail": plain_detail(job.result)}})
        self._mapping_log(job.mapping_id, f"{what} (job {job.id}) ended: {shown}")
        self._audit(job.who, self._action(job) + "_end",
                    f"{job.mapping_name}: {what} (job {job.id}"
                    + (f", bulk {job.bulk}" if job.bulk else "") + f"): {text}")
        hooks.emit(hooks.JobEvent("end", job.status(steps=False),
                                  result={**{k: v for k, v in job.result.items()
                                             if k != "steps"},
                                          "discarded": job.discarded}))

    def _trim(self) -> None:
        """Finished jobs that could not be written to disk stay in memory: the last
        MEMORY_KEEP of them (the oldest go first)."""
        finished = sorted((j for j in self._jobs.values() if not j.running),
                          key=lambda j: j.ended or j.started)
        for j in finished[:max(0, len(finished) - MEMORY_KEEP)]:
            del self._jobs[j.id]

    def _trim_bulks(self) -> None:
        """At most BULKS_KEEP bulk runs and BULK_ROWS_KEEP of their jobs are kept for
        GET .../bulks/{id}, the oldest finished ones go first (their jobs are on disk)."""
        rows = sum(len(b.jobs) for b in self._bulks.values())
        for bid in list(self._bulks):
            if len(self._bulks) <= BULKS_KEEP and rows <= BULK_ROWS_KEEP:
                break
            bulk = self._bulks[bid]
            if bulk.running_jobs():
                continue
            rows -= len(bulk.jobs)
            del self._bulks[bid]

    # ---------------- stopping
    def stop(self, jid: str, who: Who) -> Optional[dict[str, Any]]:
        """Stop a job; its status without the steps (None: no such job). A finished one
        is left as it is."""
        job = self._jobs.get(jid)
        if job is None:
            if self.store is not None and self.store.has(jid):
                return next((s for s in self.store.summaries() if s.get("id") == jid), None)
            return None
        if not job.running:
            return job.status(steps=False)
        job.stopped_by = who.label
        job._stopped.set()
        if job.session is not None:
            job.session.stop("stopped", f"stopped by {who.label}")
        self._audit(who, "console_job_stop", f"{job.mapping_name}: {job.kind} “{job.title}” "
                                             f"(job {job.id})")
        return job.status(steps=False)

    def stop_bulk(self, bid: str, who: Who) -> Optional[Bulk]:
        bulk = self._bulks.get(bid)
        if bulk is None:
            return None
        for j in bulk.running_jobs():
            self.stop(j.id, who)
        return bulk

    def console_closed(self, user: str, mapping_id: str, still_open: Callable[[], bool]) -> None:
        """A user's last console of a mapping closed (routes/console.py): the repeating
        commands they started from the web UI on it end, unless a console of it opens
        again within CONSOLE_GRACE_S (switching to the hex view)."""
        if not any(j.kind == "repeat" and j.running and j.origin == "web"
                   and j.mapping_id == mapping_id and j.who.user == user
                   for j in self._jobs.values()):
            return

        def check() -> None:
            if still_open():
                return
            for j in list(self._jobs.values()):
                if j.kind == "repeat" and j.running and j.origin == "web" \
                        and j.mapping_id == mapping_id and j.who.user == user:
                    j._stopped.set()
                    j.stopped_by = "closing the console"
                    if j.session is not None:
                        j.session.stop("stopped", "the console was closed")

        asyncio.get_running_loop().call_later(CONSOLE_GRACE_S, check)

    async def stop_all(self) -> None:
        """At shutdown: stop every job and wait (at most STOP_WAIT_S) for them to end."""
        for j in list(self._jobs.values()):
            if j.running:
                j._stopped.set()
                j.stopped_by = "ser2netweb stopping"
                if j.session is not None:
                    j.session.stop("stopped", "ser2netweb is stopping")
        tasks = [t for t in self._tasks if not t.done()]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=STOP_WAIT_S)
            for t in pending:
                t.cancel()
            for t in pending:
                with contextlib.suppress(BaseException):
                    await t
        await asyncio.to_thread(REGEX_POOL.close)   # (the regex workers: none started again)

    # ---------------- uploads
    def transfers_dir(self) -> str:
        return os.path.join(self.state.data_dir, TRANSFERS_DIR)

    def prune_transfers(self) -> None:
        """At start: uploads a job did not get to send before ser2netweb stopped."""
        folder = self.transfers_dir()
        with contextlib.suppress(OSError):
            for name in os.listdir(folder):
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(folder, name))
