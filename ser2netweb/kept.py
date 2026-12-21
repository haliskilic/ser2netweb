"""Kept versions of the configuration: "Keep this version" (3.9.0).

An admin keeps a configuration backup - a version of the change history (changes.py) -
for good, with a note (plain text on one line, at most config.KEEP_NOTE_MAX characters; it
may be empty): on the Change history page (Keep… / Stop keeping on its row) or with the
REST API (PUT / DELETE /api/v1/config/versions/{version}/keep, an admin token). The store
(config.ConfigStore) never prunes a kept backup, neither for the newest BACKUPS_KEPT nor by
age (log_max_age_days), and it counts toward neither (so up to BACKUPS_KEPT others plus up
to KEPT_MAX kept ones); Settings -> Configuration backups refuses to delete one until it is
released (Delete all backups leaves the kept ones). Taking a deleted account out of every
backup rewrites a kept one under its name: it stays kept. Identical content is never
written twice (the newest backup stays the one that is kept), and a start or stop that
would update the newest backup in place writes a backup of its own when that one is kept.

Stored next to authors.json, in backups/kept.json: {backup name: {"note", "by", "time"}}
("by": the account, a REST API token's audit name; "time": UTC epoch), written atomically;
the entries of backups that are gone are dropped at its next write. A version written
before 3.8.0 is read with what its upgrade said (changes._upgrade_of: its upgrade's own
save F, a newer backup, which pruning would take after the kept one): keep() notes that with
the mark ("upgrade_used": the mappings whose bootloader had been used), so the version reads
the same once F is gone; an edit of the note keeps it, stopping keeping drops it; keeping
it is refused (config.KeepNotNow, "try again") while what it rests on can't be read now. A kept.json that can't
be read (in use, its permissions, not what ser2netweb writes) is never taken for "nothing
kept": pruning, deleting backups, keeping, releasing and taking an account out of the
backups wait until it is fixed or removed (config.KeptUnreadable), and the Change history
page and Settings -> Configuration backups tell admins (ConfigStore.kept_problem). A
release before 3.9.0 ignores the file: it prunes and deletes kept backups as any other (the
guide's downgrade note) and leaves the file as it is.

Who sees what (view): everyone who sees the versions sees the mark and its note; operators
and admins also who kept it and when, as a version's author. Audited as
config_version_keep / config_version_release, the REST API's with api_ in front.
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Optional

from .config import ROLE_RANK, epoch_or_none

if TYPE_CHECKING:
    from .state import AppState

KEEP_ACTION, RELEASE_ACTION = "config_version_keep", "config_version_release"


def view(entry: Optional[dict[str, Any]], role: str) -> Optional[dict[str, Any]]:
    """A version's mark as `role` sees it: {"note"}, for operators and admins also "by" and
    "time" (RFC 3339, UTC; None when unknown); None when it is not kept."""
    if entry is None:
        return None
    out: dict[str, Any] = {"note": str(entry.get("note") or "")}
    if ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"]:
        when = epoch_or_none(entry.get("time"))
        out["by"] = str(entry.get("by") or "")
        out["time"] = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
                       if when is not None else None)
    return out


def _detail(name: str, note: str = "") -> str:
    return f"{name}: {note}" if note else name


async def keep(state: AppState, name: str, note: str, *, ip: str, user: str,
               api: bool = False, edit: bool = False) -> tuple[dict[str, Any], bool]:
    """Keep backup `name` with `note` (ConfigStore.keep; `edit`: only a kept one's note),
    under the configuration's lock (no save prunes meanwhile); audited when it changed
    something. Returns (its entry, whether it changed); raises what ConfigStore.keep
    raises."""
    async with state.config_lock:
        entry, changed = await asyncio.to_thread(
            lambda: state.store.keep(name, note, user, edit=edit))
    if changed:
        state.audit(ip, ("api_" if api else "") + KEEP_ACTION,
                    _detail(name, str(entry.get("note") or "")), user=user)
    return entry, changed


async def release(state: AppState, name: str, *, ip: str, user: str,
                  api: bool = False) -> bool:
    """Stop keeping backup `name` (ConfigStore.release), under the configuration's lock;
    audited when it was kept. Returns whether it was; raises what ConfigStore.release
    raises."""
    async with state.config_lock:
        was = await asyncio.to_thread(state.store.release, name)
    if was:
        state.audit(ip, ("api_" if api else "") + RELEASE_ACTION, name, user=user)
    return was


async def count(state: AppState) -> int:
    """How many backups are kept now."""
    return len(await asyncio.to_thread(state.store.kept))
