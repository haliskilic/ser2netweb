"""Marks in a line's traffic history (3.13.0): a LINE_EVENT "mark" a user, a script or a CI
job sets ("run 812 start"), with a text and, when given, an id. It is a record like the
others: in the hash chain, every export and the archives, and never changed or removed.

Where a time is taken (from / to of the events, the sessions, a download, a replay; the
command line's --from / --to) a mark or a record can stand for its time:

    mark:<id>       the newest mark with that id
    no:<number>     the record with that number (a mark's "no")

    ts = time_of(reader, "mark:run-812-start")     # ns; NoMark when there is none
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from ..i18n import _
from . import records as R
from .export import parse_time
from .reader import SCAN_BUDGET_S, HistoryReader, _Scan

WHAT = "mark"
TEXT_MAX = 200
_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


class NoMark(Exception):
    """No such mark or record in the line's history (or none found within the time a call
    may search)."""


def check(text: Any, mark: Any = None) -> tuple[str, str]:
    """(text, id or "") of a new mark; ValueError says what is wrong."""
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= TEXT_MAX \
            or _CONTROL.search(text.strip()):
        raise ValueError(_("text must be 1 to {0} characters on one line").format(TEXT_MAX))
    if mark is None or mark == "":
        return text.strip(), ""
    if not isinstance(mark, str) or not _ID.fullmatch(mark):
        raise ValueError(_("id must be 1 to 64 letters, digits, '.', '_' or '-'"))
    return text.strip(), mark


def is_mark(ev: Any) -> bool:
    return ev.type == R.LINE_EVENT and ev.attrs.get("what") == WHAT


def view(ev: Any) -> dict[str, Any]:
    """A mark as the REST API shows it: its record number, time (ns), text, id, who."""
    a = ev.attrs
    return {"no": ev.no, "time": ev.ts, "text": str(a.get("text") or ""),
            "id": str(a.get("mark") or ""), "user": str(a.get("user") or "")}


def is_reference(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith(("mark:", "no:"))


def _record(reader: HistoryReader, no: int) -> Optional[Any]:
    return next((ev for ev in reader.iter_events(blocks=(no, no), types=list(R.NAMES))
                 if ev.no == no), None)


def find(reader: HistoryReader, reference: str, hint: Optional[int] = None,
         budget_s: Optional[float] = SCAN_BUDGET_S) -> Any:
    """The event `reference` names (blocking). `hint`: the record number it had when it was
    looked up last (used when that record is still this mark). Raises ValueError for one that
    is none, NoMark."""
    kind, _colon, name = reference.strip().partition(":")
    if kind == "no":
        if not name.isascii() or not name.isdigit() or len(name) > 18:
            raise ValueError(_("no: takes a record's number, not {0}").format(repr(name)))
        ev = _record(reader, int(name))
        if ev is None:
            raise NoMark(_("this history has no record {0} (any more)").format(name))
        return ev
    if not _ID.fullmatch(name):
        raise ValueError(_("mark: takes a mark's id (1 to 64 letters, digits, '.', '_' or "
                           "'-'), not {0}").format(repr(name)))

    def named(ev: Any) -> bool:
        return is_mark(ev) and ev.attrs.get("mark") == name
    if hint is not None and (ev := _record(reader, hint)) is not None and named(ev):
        return ev
    scan = _Scan()
    for ev in reader.iter_events(types=[R.LINE_EVENT], text=f'"mark":"{name}"', order="desc",
                                 deadline=time.monotonic() + budget_s if budget_s else None,
                                 scan=scan):
        if named(ev):
            return ev
    raise NoMark(_("the mark {0} was not found in the newest records within {1} s: use its "
                   "record number (no:123)").format(repr(name), f"{budget_s:g}")
                 if scan.stopped else
                 _("this history has no mark {0}").format(repr(name)))


def time_of(reader: HistoryReader, value: Any, budget_s: Optional[float] = SCAN_BUDGET_S
            ) -> Optional[int]:
    """export.parse_time(), and the references above. Raises ValueError, NoMark."""
    return find(reader, value, budget_s=budget_s).ts if is_reference(value) \
        else parse_time(value)


def page(reader: HistoryReader, from_ns: Optional[int], to_ns: Optional[int],
         cursor: Optional[str], limit: int) -> dict[str, Any]:
    """The line's marks, newest first: {"marks", "next", "complete"} (as reader.events)."""
    got = reader.events(from_ns, to_ns, types=[R.LINE_EVENT], text=f'"what":"{WHAT}"',
                        cursor=cursor, limit=limit, order="desc")
    return {"marks": [view(ev) for ev in got["events"] if is_mark(ev)],
            "next": got["next"], "complete": got["complete"]}
