"""Listeners told about every job (command, sequence, repeat, file transfer, program) as
it runs. (The traffic history does not need one: a job is a session of its own there,
opened by port.attach and closed with the job's end by jobs.py.)

    from ser2netweb.sequences import hooks

    def record(event: hooks.JobEvent) -> None:
        ...   # on the event loop: quick, never blocking (queue it)

    hooks.add_listener(record)        # once, at start; hooks.remove_listener(record)

Events (JobEvent.kind):
  "start"   a job begins on a mapping: who (user, role, address, web or REST), what (its
            kind, the library item's id and name, the parameter values), whether it holds
            the port alone (exclusive);
  "sent"    bytes the job wrote to the device (`data`; a transfer's blocks too);
  "end"     the job ended: `result` (its state, reason, detail, the step it ended at, the
            bytes other writers sent that were discarded meanwhile: "discarded").
A listener is called on the event loop, in the order added; one that raises is logged
once and keeps being called. JobEvent.job is the job's status (jobs.Job.status(), without
the transcript), the same for every event of a job.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_LOG = logging.getLogger("ser2net")


@dataclass
class JobEvent:
    kind: str                  # start, sent, end
    job: dict[str, Any]        # jobs.Job.status(): id, kind, mapping, mapping_name, title,
    #                            item, by, role, ip, origin, exclusive, params, started ...
    data: bytes = b""          # "sent"
    result: dict[str, Any] = field(default_factory=dict)  # "end"


Listener = Callable[[JobEvent], None]
_listeners: list[Listener] = []
_failed: set[int] = set()


def add_listener(fn: Listener) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


def remove_listener(fn: Listener) -> None:
    if fn in _listeners:
        _listeners.remove(fn)
    _failed.discard(id(fn))


def emit(event: JobEvent) -> None:
    """Tell every listener (jobs.py calls this)."""
    for fn in list(_listeners):
        try:
            fn(event)
        except Exception as e:  # a listener's bug must not end the job
            if id(fn) not in _failed:
                _failed.add(id(fn))
                _LOG.warning(f"console job listener {getattr(fn, '__name__', fn)!r} failed: "
                             f"{type(e).__name__}: {e}")
