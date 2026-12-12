"""Jobs: commands, repeating commands, sequences (one mapping or many at once), file
transfers and programs, run on the server (AppState.sequences).

    job = state.sequences.start_sequence(mid, seq, values, who, item=...)   # Job
    bulk = state.sequences.start_bulk(seq, [(mid, values), ...], who)       # Bulk
    job = state.sequences.start_command(mid, cmd, who)     # repeat_s: until stopped
    job = state.sequences.start_transfer(mid, "ymodem", [FileSource(...)], who)
    job = state.sequences.start_custom(mid, "Apply env", body, who)   # body(session, job)
    state.sequences.stop(job.id, who)
    job.status() / job.transcript.render()

A sequence, a transfer and a program hold the mapping's port alone while they run
(port.attach; bridge.MappingRunner.hold_writers): what other writers send meanwhile is
discarded and counted (Job.discarded). A single or repeating command writes like any
client and is refused while another job holds the port. A job ends when it is done, fails
(a step's result says where and why), is stopped, or its mapping stops or restarts; a
repeating command started from the web console also ends a few seconds after its user's
last console of that mapping closed (console_closed). Every job is audited when it starts
and ends (console_run, console_repeat, console_transfer, console_program; api_... from
the REST API) and logged in the mapping's log; hooks.py tells listeners (the traffic
history) about it. Finished jobs are kept for their status and transcript, across all
mappings: the last FINISHED_KEEP jobs or TRANSCRIPTS_BUDGET of transcripts, whichever is
reached first (the oldest go first). wait() lets a caller wait for a job to end (the REST
API's ?wait=, at most WAIT_MAX_S).

Running needs write permission (operators and admins, as typing in the console); the web
layer checks it, and the mapping must be one a console types to (port.unsupported).
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import os
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from ..config import console_encoding
from . import hooks
from .engine import Options, RunResult, Session, SequenceRun, StepFailed, Transcript
from .model import (Command, Sequence, SequenceError, compile_errors, compile_sequence,
                    resolve_params)
from .port import Busy, attach, unsupported_code
from .xmodem import PROTOCOLS, Source, Transfer

if TYPE_CHECKING:
    from ..state import AppState

JOBS_MAX = 300             # queued and running at once
FINISHED_KEEP = 500        # finished jobs kept for their status and transcript ...
TRANSCRIPTS_BUDGET = 200 * 1024 * 1024  # ... or this much of their transcripts (characters)
WAIT_MAX_S = 60.0          # the longest wait() (a reverse proxy cuts longer requests)
BULK_TARGETS_MAX = 256
BULK_CONCURRENCY = 32      # a bulk's mappings running at once
BULKS_KEEP = 50
CONSOLE_GRACE_S = 5.0      # a console closed: its user's repeats end unless one opens again
STOP_WAIT_S = 5.0          # at shutdown, for the jobs to end
TRANSFERS_DIR = "transfers"  # uploads waiting to be sent (data folder)
CSV_MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Who:
    """Who starts or stops a job: `user` acts (an account, "(no login) <ip>", the audit
    name of an admin-issued token), `role`, `label` (the audit log's name), `ip`, `rest`
    (the REST API), `account` (the account whose personal library it may use; "" none)."""
    user: str
    role: str
    label: str
    ip: str
    rest: bool = False
    account: str = ""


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
        self.result: dict[str, Any] = {}
        self.progress: dict[str, Any] = {}
        self.discarded: dict[str, Any] = {"bytes": 0, "sources": []}
        self.transcript = Transcript()
        self.task: Optional[asyncio.Task] = None
        self.stopped_by = ""
        self._stop_asked = False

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

    def header(self) -> str:
        """The transcript file's first lines."""
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.started))
        lines = [f"# ser2netweb {self.kind} “{self.title}” on {self.mapping_name} "
                 f"({self.mapping_id}), job {self.id}",
                 f"# started {when} by {self.who.label} ({self.origin}, {self.who.ip})"]
        if self.params:
            lines.append("# parameters: " + ", ".join(f"{k}={v}" for k, v in self.params.items()))
        if self.result:
            lines.append(f"# result: {summary(self)}")
        return "\n".join(lines)

    # ---------------- the engine's callbacks
    def _on_step(self, index: int) -> None:
        self.step = index

    def _sent(self, data: bytes) -> None:
        if hooks._listeners:
            hooks.emit(hooks.JobEvent("sent", self.status(steps=False), data=data))

    def _progress(self, status: dict[str, Any]) -> None:
        self.progress = status


class Bulk:
    """One sequence on many mappings (start_bulk): a job each."""

    def __init__(self, title: str, who: Who, item: str = "") -> None:
        self.id = secrets.token_hex(8)
        self.title, self.who, self.item = title, who, item
        self.started = time.time()
        self.jobs: list[Job] = []

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for j in self.jobs:
            counts[j.state] = counts.get(j.state, 0) + 1
        running = any(j.running for j in self.jobs)
        return {"id": self.id, "title": self.title, "item": self.item, "by": self.who.label,
                "started": round(self.started, 3),
                "state": "running" if running else "done", "counts": counts,
                "jobs": [j.status(steps=False) for j in self.jobs]}


def summary(job: Job) -> str:
    """A job's result in words (English: the audit log and the mapping's log)."""
    r = job.result
    state = r.get("state") or job.state
    if state == "done":
        out = "done"
        if job.kind == "transfer" and job.progress:
            out += f" ({job.progress.get('bytes', 0)} bytes)"
        if job.kind == "repeat" and job.progress:
            out += f" (sent {job.progress.get('sent', 0)} times)"
    else:
        step = r.get("step")
        out = state + (f" at step {step + 1}" if isinstance(step, int) else "")
        if r.get("detail"):
            out += f": {r['detail']}"
    if job.discarded.get("bytes"):
        out += f"; {job.discarded['bytes']} bytes from other writers discarded"
    return out


def parse_targets_csv(text: str, seq: Sequence, lookup: Callable[[str], Optional[str]]
                      ) -> list[tuple[str, dict[str, str]]]:
    """A bulk run's mappings and values from CSV text: a header row with "mapping" (a
    mapping's id or name: `lookup` gives the id) and the parameters' names, then a row per
    mapping (comma, semicolon or tab between the fields). Raises SequenceError naming the
    row."""
    if len(text.encode("utf-8", "replace")) > CSV_MAX_BYTES:
        raise SequenceError("csv", f"is larger than {CSV_MAX_BYTES // 1024} KiB")
    text = text.lstrip("﻿")
    try:
        dialect: Any = csv.Sniffer().sniff(text.split("\n", 1)[0], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        raise SequenceError("csv", "is empty: a header row (mapping and the parameters' "
                                   "names), then a row per mapping")
    head = [h.strip() for h in rows[0]]
    if "mapping" not in head:
        raise SequenceError("csv", "row 1: the header needs a column named “mapping”")
    names = {p.name for p in seq.params}
    unknown = [h for h in head if h and h != "mapping" and h not in names]
    if unknown:
        raise SequenceError("csv", f"row 1: not a parameter of “{seq.name}”: "
                                   f"{', '.join(unknown)}")
    out = []
    for n, row in enumerate(rows[1:], 2):
        values = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(head) if h}
        ref = values.pop("mapping", "")
        mid = lookup(ref)
        if mid is None:
            raise SequenceError("csv", f"row {n}: no mapping has the id or name {ref!r}")
        out.append((mid, {k: v for k, v in values.items() if v != ""}))
    return out


class Jobs:
    def __init__(self, state: AppState) -> None:
        self.state = state
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._bulks: OrderedDict[str, Bulk] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()

    # ---------------- looking
    def get(self, jid: str) -> Optional[Job]:
        return self._jobs.get(jid)

    def get_bulk(self, bid: str) -> Optional[Bulk]:
        return self._bulks.get(bid)

    def listing(self, mapping_id: str = "") -> list[Job]:
        """The jobs (running first, then the finished ones, newest first)."""
        jobs = [j for j in self._jobs.values() if not mapping_id or j.mapping_id == mapping_id]
        return sorted(jobs, key=lambda j: (not j.running, -j.started))

    def holder(self, mapping_id: str) -> Optional[Job]:
        """The running job that holds a mapping's port."""
        return next((j for j in self._jobs.values()
                     if j.mapping_id == mapping_id and j.running and j.exclusive
                     and j.state == "running"), None)

    def writers(self, mapping_id: str) -> dict[str, Any]:
        """For a sequence's start dialog: whether jobs can run on the mapping, who else
        writes to it now (bridge.MappingRunner.other_writers), and the job that holds it."""
        mapping = self.state.config.get_mapping(mapping_id)
        runner = self.state.supervisor.get_runner(mapping_id)
        if mapping is None:
            raise JobRefused("not_found", "no such mapping")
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
            raise JobRefused("not_found", "no such mapping")
        code, text = unsupported_code(mapping, runner)
        if code:
            raise JobRefused("unsupported", text, why=code)
        return mapping, runner

    def _room(self, n: int = 1) -> None:
        running = sum(1 for j in self._jobs.values() if j.running)
        if running + n > JOBS_MAX:
            raise JobRefused("limit", f"too many jobs are running ({JOBS_MAX} at most)")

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

    def start_sequence(self, mapping_id: str, seq: Sequence, values: Any, who: Who, *,
                       item: str = "", level: str = "", bulk: str = "",
                       gate: Optional[asyncio.Semaphore] = None) -> Job:
        """Run `seq` with `values` (checked: model.resolve_params) on a mapping, holding
        its port. Raises JobRefused (SequenceError: invalid values)."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        resolved = resolve_params(seq, values)
        actions = compile_sequence(seq, resolved, console_encoding(mapping.options))
        job = Job(self, "sequence", mapping.id, mapping.name, seq.name, who, item=item,
                  level=level, params=resolved, bulk=bulk, steps_total=len(actions))
        options = Options(char_delay=seq.char_delay_ms / 1000, line_delay=seq.line_delay_ms / 1000,
                          echo_timeout=seq.echo_timeout_s)

        async def body(session: Session) -> None:
            run = job.run = SequenceRun(session, actions, on_step=job._on_step)
            res: RunResult = await run.run()
            job.result = res.to_dict()

        return self._add(job, self._attached(job, runner, mapping, body, options=options,
                                             errors=compile_errors(seq), gate=gate))

    def start_bulk(self, seq: Sequence, targets: list[tuple[str, Any]], who: Who, *,
                   item: str = "", level: str = "") -> Bulk:
        """Run `seq` on many mappings at once (at most BULK_CONCURRENCY at a time), each
        with its own values. Every target is checked first (the mapping exists, its
        values): any problem refuses the whole run (JobRefused "invalid", with `rows`). A
        mapping a job can't run on now (stopped, held by another job) gets a failed job."""
        if not targets:
            raise JobRefused("invalid", "no mapping to run on")
        if len(targets) > BULK_TARGETS_MAX:
            raise JobRefused("invalid", f"at most {BULK_TARGETS_MAX} mappings at once")
        rows, checked, seen = [], [], set()
        for n, (mid, values) in enumerate(targets):
            mapping = self.state.config.get_mapping(mid)
            problem = ""
            if mapping is None:
                problem = f"no mapping has the id {mid!r}"
            elif mid in seen:
                problem = "this mapping is listed twice"
            else:
                try:
                    resolved = resolve_params(seq, values)
                    compile_sequence(seq, resolved, console_encoding(mapping.options))
                    checked.append((mid, resolved))
                except SequenceError as e:
                    problem = str(e)
            seen.add(mid)
            if problem:
                rows.append({"row": n, "mapping": mid, "error": problem})
        if rows:
            raise JobRefused("invalid", "some mappings or values are not right", rows=rows)
        self._room(len(checked))
        bulk = Bulk(seq.name, who, item)
        gate = asyncio.Semaphore(BULK_CONCURRENCY)
        for mid, resolved in checked:
            try:
                job = self.start_sequence(mid, seq, resolved, who, item=item, level=level,
                                          bulk=bulk.id, gate=gate)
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
            bulk.jobs.append(job)
        self._bulks[bulk.id] = bulk
        while len(self._bulks) > BULKS_KEEP:
            self._bulks.popitem(last=False)
        self._audit(who, "console_bulk", f"“{seq.name}” on {len(bulk.jobs)} mappings "
                                         f"(bulk {bulk.id})")
        return bulk

    def start_command(self, mapping_id: str, cmd: Command, who: Who, *, item: str = "",
                      level: str = "") -> Job:
        """Send a command once, or every repeat_s seconds until stopped. It writes like
        any client (no hold), so it is refused while a job holds the port."""
        mapping, runner = self._target(mapping_id)
        self._busy(runner)
        self._room()
        seq = cmd.as_sequence()
        actions = compile_sequence(seq, {}, console_encoding(mapping.options))
        kind = "repeat" if cmd.repeat_s else "command"
        job = Job(self, kind, mapping.id, mapping.name, cmd.name, who, item=item, level=level,
                  exclusive=False, steps_total=1)

        async def once(session: Session) -> None:
            run = job.run = SequenceRun(session, actions, on_step=job._on_step)
            job.result = (await run.run()).to_dict()

        async def repeat(session: Session) -> None:
            session.start()
            sent = missed = 0
            action = actions[0]
            job.step = 0
            job.transcript.add("note", f"sending “{action.shown}” every {cmd.repeat_s:g} s")
            try:
                while True:
                    try:
                        if action.brk:
                            await session.send_break()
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
                    job.progress = {"sent": sent, "missed": missed, "every_s": cmd.repeat_s}
                    await session.delay(cmd.repeat_s)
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

    def start_transfer(self, mapping_id: str, protocol: str, files: list[Source], who: Who,
                       *, cleanup: Optional[Callable[[], Any]] = None) -> Job:
        """Send files with XMODEM / YMODEM (xmodem.py), holding the port. `cleanup` runs
        when the job ends (the uploaded file is deleted)."""
        try:
            mapping, runner = self._target(mapping_id)
            self._busy(runner)
            self._room()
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
                if job._stop_asked:
                    job.result = {"state": "stopped", "reason": "stopped",
                                  "detail": f"stopped by {job.stopped_by} before it began",
                                  "step": None, "bytes_sent": 0}
                    return
                try:
                    async with attach(runner, self._label(job), exclusive=exclusive, job=job.id,
                                      encoding=console_encoding(mapping.options)) as port:
                        job.state = "running"
                        self._started(job, runner)
                        if not binary:
                            port.inbox.on_text = lambda text: job.transcript.add("received",
                                                                                   text)
                        await port.link.wait_open()
                        session = job.session = Session(port.link, port.inbox,
                                                        options=options, errors=errors,
                                                        transcript=job.transcript,
                                                        on_sent=job._sent)
                        if job._stop_asked:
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
            self._ended(job)
            self._trim()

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
                "transfer": "console_transfer"}.get(job.kind, "console_program")

    def _started(self, job: Job, runner: Any) -> None:
        what = f"{job.kind} “{job.title}”"
        self._mapping_log(job.mapping_id, f"{what} started by {job.who.label} (job {job.id})"
                          + ("; it holds the serial port" if job.exclusive else ""))
        if not job.bulk:
            self._audit(job.who, self._action(job), f"{job.mapping_name}: {what} (job {job.id})"
                        + (f", {', '.join(f'{k}={v}' for k, v in job.params.items())}"
                           if job.params and job.kind == "sequence" else ""))
        hooks.emit(hooks.JobEvent("start", job.status(steps=False)))

    def _ended(self, job: Job) -> None:
        text = summary(job)
        what = f"{job.kind} “{job.title}”"
        self._mapping_log(job.mapping_id, f"{what} (job {job.id}) ended: {text}")
        self._audit(job.who, self._action(job) + "_end",
                    f"{job.mapping_name}: {what} (job {job.id}"
                    + (f", bulk {job.bulk}" if job.bulk else "") + f"): {text}")
        hooks.emit(hooks.JobEvent("end", job.status(steps=False),
                                  result={**{k: v for k, v in job.result.items()
                                             if k != "steps"},
                                          "discarded": job.discarded}))

    def _trim(self) -> None:
        """Keep the last FINISHED_KEEP finished jobs, and of them only as many as have
        TRANSCRIPTS_BUDGET of transcripts (counted with the running ones'): the oldest
        finished jobs go first."""
        finished = sorted((j for j in self._jobs.values() if not j.running),
                          key=lambda j: j.ended or j.started)
        size = sum(j.transcript.size for j in self._jobs.values())
        while finished and (len(finished) > FINISHED_KEEP or size > TRANSCRIPTS_BUDGET):
            j = finished.pop(0)
            size -= j.transcript.size
            del self._jobs[j.id]
        alive = {j.id for j in self._jobs.values()}
        for bid in [b.id for b in self._bulks.values()
                    if not any(j.id in alive for j in b.jobs)]:
            del self._bulks[bid]

    # ---------------- stopping
    def stop(self, jid: str, who: Who) -> Optional[Job]:
        """Stop a job (None: no such job). A finished one is left as it is."""
        job = self._jobs.get(jid)
        if job is None:
            return None
        if not job.running:
            return job
        job._stop_asked = True
        job.stopped_by = who.label
        if job.session is not None:
            job.session.stop("stopped", f"stopped by {who.label}")
        self._audit(who, "console_job_stop", f"{job.mapping_name}: {job.kind} “{job.title}” "
                                             f"(job {job.id})")
        return job

    def stop_bulk(self, bid: str, who: Who) -> Optional[Bulk]:
        bulk = self._bulks.get(bid)
        if bulk is None:
            return None
        for j in bulk.jobs:
            if j.running:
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
                    j._stop_asked = True
                    j.stopped_by = "closing the console"
                    if j.session is not None:
                        j.session.stop("stopped", "the console was closed")

        asyncio.get_running_loop().call_later(CONSOLE_GRACE_S, check)

    async def stop_all(self) -> None:
        """At shutdown: stop every job and wait (at most STOP_WAIT_S) for them to end."""
        for j in list(self._jobs.values()):
            if j.running:
                j._stop_asked = True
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
