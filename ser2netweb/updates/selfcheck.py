"""After an update: the new version's check of itself, and what became of an update for
the version that still (or again) runs.

Before the hand-over the running version notes what runs (snapshot(): the ids of the
mappings that run and of the CAN buses that are up) in pending.json. An instance that finds
pending.json at its start is one of two:

  the new version   (pending "to" is this version) waits until what ran before runs again
                    and its admin UI listens, at most SELF_CHECK_S (check()), and writes
                    result.json (write_result()): ok, or the problems. An installer that
                    restarted ser2netweb waits for that file and puts the version before
                    back when it says "not ok" or does not come.
  the old version   (pending "from" is this version: still running, or running again)
                    looks for the installer's outcome.json (ended()): rolled back or
                    failed, or nothing at all PENDING_STALE_S after the hand-over, and the
                    update has failed.

The checker (service.py) calls these, keeps the outcome in update-state.json and removes
the files; report_installed() / report_failed() write the log line, the audit record and
the notification. Standard library only.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from .. import __version__
from . import install as _install

POLL_S = 1.0   # how often the new version looks whether everything runs again


def snapshot(state: Any) -> dict[str, list[str]]:
    """What runs now: {"mappings": the ids of the mappings whose runner is up,
    "can_buses": the ids of the CAN buses whose hub runs}; not those with a live change
    (ser2netweb/live.py: the restart runs their default, which need not run as they do)."""
    mappings: list[str] = []
    live = _live_ids(state)
    supervisor = getattr(state, "supervisor", None)
    if supervisor is not None:
        mappings = sorted(mid for mid, st in supervisor.all_status().items()
                          if isinstance(st, dict) and st.get("state") == "running"
                          and mid not in live)
    return {"mappings": mappings,
            "can_buses": sorted(bid for bid, row in _can_rows(state).items()
                                if row.get("state") == "running" and bid not in live)}


def _live_ids(state: Any) -> set[str]:
    """The ids of the mappings and CAN buses with a live change (none for a stand-in
    without live settings)."""
    changes = getattr(state, "live_changes", None)
    if changes is None:
        return set()
    try:
        found = changes()
        return set(found.mappings) | set(found.can_buses)
    except Exception:  # (a state that can't tell stops no update)
        return set()


def _can_rows(state: Any) -> dict[str, dict[str, Any]]:
    can = getattr(state, "can", None)
    if can is None or not getattr(state.config, "can_buses", None):
        return {}
    return {str(row.get("id")): row for row in can.snapshot() if isinstance(row, dict)}


def unmet(state: Any, snap: dict[str, list[str]]) -> list[str]:
    """What of `snap` does not run now, each as a sentence (English); [] when everything
    does. A mapping or bus that is gone from the configuration or switched off since is
    not expected to run."""
    problems: list[str] = []
    supervisor = getattr(state, "supervisor", None)
    statuses = supervisor.all_status() if supervisor is not None else {}
    for mid in snap.get("mappings") or []:
        mapping = state.config.get_mapping(mid)
        if mapping is None or not mapping.enabled:
            continue
        st = statuses.get(mid) or {}
        if st.get("state") == "running" and st.get("device") == "" and not st.get("waiting"):
            # (it runs as soon as it listens; its serial port was not opened yet, and an open
            # can take a while to fail. Not one that waits for a client to open it)
            problems.append(f"the mapping {mapping.name!r} has not opened its serial port yet")
        elif st.get("state") != "running":
            why = st.get("last_error") or ""
            problems.append(f"the mapping {mapping.name!r} does not run "
                            f"({st.get('state') or 'not started'}{': ' + why if why else ''})")
    rows = _can_rows(state) if snap.get("can_buses") else {}
    for bid in snap.get("can_buses") or []:
        bus = state.config.get_can_bus(bid)
        if bus is None or not bus.enabled:
            continue
        row = rows.get(bid) or {}
        if row.get("state") != "running":
            why = row.get("error") or ""
            problems.append(f"the CAN bus {bus.name!r} is not up "
                            f"({row.get('state') or 'not started'}{': ' + why if why else ''})")
    guard = getattr(state, "admin_guard", None)
    if guard is not None and not getattr(getattr(guard, "server", None), "started", False):
        problems.append("the admin UI does not listen")
    return problems


async def check(state: Any, pending: dict[str, Any], *, timeout: Optional[float] = None,
                poll: float = POLL_S) -> list[str]:
    """The new version's check of itself: wait until what `pending` says ran before runs
    again, at most `timeout` seconds (SELF_CHECK_S). Returns what still doesn't ([]: all
    is well)."""
    end = time.monotonic() + (_install.SELF_CHECK_S if timeout is None else timeout)
    while True:
        problems = unmet(state, pending["snapshot"])
        if not problems or time.monotonic() >= end:
            return problems
        await asyncio.sleep(poll)


def write_result(data_dir: str, pending: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Write result.json for the request of `pending`. Raises OSError."""
    result = _install.new_result(pending["id"], __version__, problems)
    _install.write_json(_install.file_path(data_dir, _install.RESULT_FILE), result)
    return result


def ended(data_dir: str, pending: dict[str, Any],
          now: Optional[float] = None) -> Optional[tuple[str, str]]:
    """For the version `pending` was to replace: what became of the update, as
    (install.ROLLED_BACK or install.FAILED, why), or None while its installer may still be
    at work. What the new version reported about itself (result.json) is part of the
    reason."""
    result = _install.read_result(data_dir, pending["id"])
    reported = "; ".join(str(p) for p in result.get("problems") or []) \
        if result is not None and not result["ok"] else ""
    outcome = _install.read_outcome(data_dir, pending["id"])
    if outcome is not None:
        if outcome["state"] == _install.INSTALLED:
            return _install.FAILED, (f"the installer reported {pending['to']} as installed, "
                                     f"but {__version__} runs")
        why = str(outcome.get("detail") or "").strip()
        if reported and reported not in why:
            why = f"{why}: {reported}" if why else f"the new version reported: {reported}"
        return outcome["state"], why or "the installer gave no reason"
    if not _install.stale(pending, now):
        return None
    minutes = _install.PENDING_STALE_S / 60
    if pending["installer"] in _install.RESTARTING:
        why = f"the installer did not report anything within {minutes:.0f} minutes"
    else:
        why = (f"{pending['to']} was put in place, but {__version__} still runs after "
               "the restart")
    return _install.FAILED, why + (f"; the new version reported: {reported}" if reported else "")


def _audit(state: Any, action: str, detail: str) -> None:
    audit = getattr(state, "audit", None)
    if audit is not None:
        audit("local", action, detail)


def _notify(state: Any, event: str, version: str, detail: str) -> None:
    notifier = getattr(state, "notifier", None)
    if notifier is not None:
        notifier.emit(event, f"update:{version}", "", detail)


def report_installed(state: Any, pending: dict[str, Any]) -> None:
    """The log line, the audit record and the update_installed notification of an update
    whose new version runs as the one before did."""
    change = f"{pending['from']} → {pending['to']}"
    state.log(f"updates: request {pending['id']}: this node was updated from "
              f"{pending['from']} to {pending['to']}, and what ran before runs again")
    _audit(state, "update_installed", f"{change} (request {pending['id']})")
    _notify(state, "update_installed", pending["to"], change)


def report_failed(state: Any, pending: dict[str, Any], outcome: str, why: str, *,
                  notify: bool = True) -> None:
    """The log line, the audit record and (with `notify`) the update_failed notification of
    an update that did not work; `outcome`: install.ROLLED_BACK or install.FAILED."""
    change = f"{pending['from']} → {pending['to']}"
    what = "failed and was rolled back" if outcome == _install.ROLLED_BACK else "failed"
    state.log(f"WARNING: updates: request {pending['id']}: the update from "
              f"{pending['from']} to {pending['to']} {what}: {why}")
    _audit(state, "update_failed", f"{change}: {what}: {why} (request {pending['id']})")
    if notify:
        _notify(state, "update_failed", pending["to"], f"{change}: {what}: {why}")
