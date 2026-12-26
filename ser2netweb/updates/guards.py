"""What installing an update would interrupt on this node.

An installation restarts ser2netweb (or has it restarted), which disconnects every client
and ends what only runs as long as the process does. busy() lists what would be lost for
good, each as a sentence in the current language (a page's, else English):

  * a CAN bus's adapter that is lent out over USB/IP (the lease ends with the process);
  * a capture, a replay, a test job or a timeline recording on a CAN bus, and a timed
    capture of a mapping (it would go on after the restart, with a gap);
  * a mappings import that was uploaded and waits to be confirmed;
  * live changes of mappings and CAN buses that are not saved as default (ser2netweb/live.py:
    a restart drops them) — not for the mode auto and a fleet rollout (busy(live=False),
    UpdateChecker.install(drop_live=True)), which install all the same and log how many
    they drop (live_count).

While that list is not empty, an install an admin asks for needs `force`. counts() are
for information only: the clients that would be disconnected (they connect again).

`state` is the AppState; what it lacks (a test's stand-in) is not looked at. Standard
library only.
"""
from __future__ import annotations

import time
from typing import Any

from ..i18n import _, ngettext

# how long an uploaded mappings import waits for its confirmation
# (ser2netweb/web/routes/settings.py: PENDING_TTL_S)
IMPORT_WAIT_S = 900.0


def _can_rows(state: Any) -> list[dict[str, Any]]:
    """The status of every CAN bus ([] without one)."""
    can = getattr(state, "can", None)
    if can is None or not getattr(state.config, "can_buses", None):
        return []
    try:
        rows = can.snapshot()
    except Exception:  # (a status that can't be read stops no update)
        return []
    return [r for r in rows if isinstance(r, dict)]


def _job_text(name: str, kind: str) -> str:
    if kind == "capture":
        return _("CAN bus “{0}”: a capture is running.").format(name)
    if kind == "replay":
        return _("CAN bus “{0}”: a replay is running.").format(name)
    return _("CAN bus “{0}”: a job is running ({1}).").format(name, kind)


def live_count(state: Any) -> int:
    """How many live changes are not saved as default (0 without them, or for a stand-in
    without live settings)."""
    changes = getattr(state, "live_changes", None)
    if changes is None:
        return 0
    try:
        return int(changes().count)
    except Exception:  # (a state that can't tell stops no update)
        return 0


def live_changes_text(state: Any) -> str:
    """The sentence about the live changes a restart would drop ("" when there are none)."""
    n = live_count(state)
    if not n:
        return ""
    return ngettext("{0} live change is not saved as default and will be lost.",
                    "{0} live changes are not saved as default and will be lost.", n).format(n)


def busy(state: Any, live: bool = True) -> list[str]:
    """What an installation now would interrupt for good ([]: nothing). live=False: not
    the live changes that are not saved as default (the mode auto installs all the
    same)."""
    out: list[str] = []
    for row in _can_rows(state):
        name = str(row.get("name") or row.get("id") or "?")
        lend = row.get("lend")
        if row.get("state") == "lent" or (isinstance(lend, dict) and lend.get("lent")):
            out.append(_("CAN bus “{0}”: its adapter is lent out over USB/IP.").format(name))
        for job in row.get("jobs") or []:
            if isinstance(job, dict):
                out.append(_job_text(name, str(job.get("kind") or "job")))
    can = getattr(state, "can", None)
    if can is not None and getattr(state.config, "can_buses", None):
        try:
            timelines = [t for t in can.records.timeline_jobs() if not t.finished]
        except Exception:
            timelines = []
        if timelines:
            out.append(_("A serial + CAN timeline is being recorded."))
    captures = getattr(state, "captures", None)
    if captures is not None:
        for m in list(getattr(state.config, "mappings", None) or []):
            try:
                running = captures.left(m) is not None
            except Exception:
                running = False
            if running:
                out.append(_("Mapping “{0}”: a timed capture is running.").format(m.name))
    bootenv = getattr(state, "bootenv", None)
    if bootenv is not None:
        # (a restart in the middle of a bootloader environment job would cut its board off
        # in the middle of a write or of saveenv)
        try:
            jobs = [s for s in bootenv.listing() if s.get("state") in ("queued", "running")]
        except Exception:
            jobs = []
        for s in jobs:
            out.append(_("Mapping “{0}”: a bootloader environment job is running ({1}).")
                       .format(s.get("mapping_name") or s.get("mapping") or "?",
                               s.get("title") or "?"))
        # (a two-step reset's power-on request not answered yet: its board may be off)
        try:
            pending = bootenv.power.all_pending()
        except Exception:
            pending = {}
        for mid, p in pending.items():
            out.append(_("Mapping “{0}”: a power-on request of a two-step reset is not "
                         "answered yet (the board may be powered off).")
                       .format(p.get("mapping_name") or mid))
    sequences = getattr(state, "sequences", None)
    if sequences is not None:
        # (a sequence or a file transfer cut in the middle may leave a device half written;
        # a command that only repeats, for up to a day, is no reason to wait)
        try:
            jobs = [s for s in sequences.listing() if s.get("state") in ("queued", "running")
                    and s.get("kind") not in ("bootenv", "repeat")]
        except Exception:
            jobs = []
        for s in jobs:
            out.append(_("Mapping “{0}”: a console job is running ({1}).")
                       .format(s.get("mapping_name") or s.get("mapping") or "?",
                               s.get("title") or "?"))
    now = time.monotonic()
    for item in list((getattr(state, "pending_imports", None) or {}).values()):
        if isinstance(item, dict) and now - float(item.get("created") or 0.0) <= IMPORT_WAIT_S:
            out.append(_("A mappings import was uploaded and waits to be confirmed "
                         "({0}).").format(item.get("user") or "?"))
    if live and (text := live_changes_text(state)):
        out.append(text)
    return out


def counts(state: Any) -> dict[str, int]:
    """What an installation would disconnect, for information: {"clients": the clients
    connected to mappings, "can_clients": those of the CAN buses}."""
    clients = 0
    supervisor = getattr(state, "supervisor", None)
    if supervisor is not None:
        try:
            statuses = supervisor.all_status()
        except Exception:
            statuses = {}
        for st in statuses.values():
            n = st.get("client_count") if isinstance(st, dict) else 0
            clients += n if isinstance(n, int) and not isinstance(n, bool) else 0
    can_clients = sum(len(r.get("sessions") or []) for r in _can_rows(state))
    return {"clients": clients, "can_clients": can_clients}
