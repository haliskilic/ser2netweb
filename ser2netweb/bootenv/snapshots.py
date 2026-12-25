"""A mapping's bootloader environments as they were read from its board: a pull, the
backup an apply takes before it writes, the environment after it. Kept on disk under the
data folder:

    data/bootenv/<mapping id>/<taken ms>-<snapshot id>.json
      {"id", "mapping", "mapping_name", "kind": pull | backup | after, "taken", "by",
       "job", "identity": {"serial#", "ethaddr", "board", "board_name", "version"},
       "vars": {...}, "size": [used, limit] | null, "multiline": [...], "notes": [...]}

The last KEEP_PER_MAPPING of a mapping are kept (the oldest go first); a mapping that is
gone from the configuration loses its folder at the next start (prune). A backup restores
the board by an exact apply of it. File I/O: call these in a worker thread.

Each mapping's newest snapshot is known without reading the folders again (latest_of:
the dashboard asks for every mapping's at each refresh): an index built once (index(),
at the start) and kept by save, delete and prune — the only writers of the folders.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import threading
import time
from typing import Any, Optional

from ..config import remove_when_free

KEEP_PER_MAPPING = 100
DIRTY = "dirty.json"
KINDS = ("pull", "backup", "after")
IDENTITY = ("serial#", "ethaddr", "board", "board_name")
_FILE = re.compile(r"(\d+)-([0-9a-f]{12})\.json")
_SLOT = re.compile(r"[0-9a-f]{12}")
_DIRTY_FILE = re.compile(r"dirty(?:-([0-9a-f]{12}))?\.json")
_MID = re.compile(r"[A-Za-z0-9_]{1,64}")


def identity_of(vars: dict[str, str], version: str = "") -> dict[str, str]:
    out = {k: vars[k] for k in IDENTITY if vars.get(k)}
    if version:
        out["version"] = version
    return out


class Snapshots:
    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        # mapping id -> (taken ms, id, path) of its newest snapshot (None until index())
        self._latest: Optional[dict[str, tuple[int, str, str]]] = None

    def _dir(self, mid: str) -> str:
        if not _MID.fullmatch(mid):
            raise ValueError("not a mapping id")
        return os.path.join(self.folder, mid)

    def _files(self, mid: str) -> list[tuple[int, str, str]]:
        """(taken ms, id, path) of a mapping's snapshots, oldest first."""
        try:
            names = os.listdir(self._dir(mid))
        except (OSError, ValueError):
            return []
        out = []
        for name in names:
            m = _FILE.fullmatch(name)
            if m:
                out.append((int(m.group(1)), m.group(2), os.path.join(self._dir(mid), name)))
        return sorted(out)

    def _mappings(self) -> list[str]:
        try:
            return [n for n in os.listdir(self.folder) if _MID.fullmatch(n)
                    and os.path.isdir(os.path.join(self.folder, n))]
        except OSError:
            return []

    def save(self, mapping: str, mapping_name: str, kind: str, vars: dict[str, str], *,
             by: str = "", job: str = "", version: str = "",
             size: Optional[tuple[int, int]] = None, multiline: Any = (),
             notes: Any = (), unsafe: Any = ()) -> dict[str, Any]:
        """Keep a snapshot; it (with its id)."""
        sid = secrets.token_hex(6)
        taken = time.time()
        snap = {"id": sid, "mapping": mapping, "mapping_name": mapping_name, "kind": kind,
                "taken": round(taken, 3), "by": by, "job": job,
                "identity": identity_of(vars, version), "vars": dict(vars),
                "size": list(size) if size else None, "multiline": sorted(multiline),
                "unsafe": sorted(unsafe),
                "notes": list(notes)[:20]}
        folder = self._dir(mapping)
        with self._lock:
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{int(taken * 1000)}-{sid}.json")
            tmp = path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(snap, fh, ensure_ascii=False)
                os.replace(tmp, path)
            except OSError:   # (no half-written file is left on a full disk)
                with contextlib.suppress(OSError):
                    os.remove(tmp)
                raise
            files = self._files(mapping)
            for _ms, _sid, old in files[:max(0, len(files) - KEEP_PER_MAPPING)]:
                with contextlib.suppress(OSError):
                    os.remove(old)
            if self._latest is not None:
                self._index_one(mapping)
        return snap

    # ---------------- the newest snapshot of each mapping (module docstring)
    def _index_one(self, mid: str) -> None:
        files = self._files(mid)
        if files:
            self._latest[mid] = files[-1]   # type: ignore[index]
        else:
            self._latest.pop(mid, None)   # type: ignore[union-attr]

    def index(self) -> None:
        """Build the index of each mapping's newest snapshot (at the start; a reader sees
        the old index or the whole new one)."""
        with self._lock:
            latest = {}
            for mid in self._mappings():
                files = self._files(mid)
                if files:
                    latest[mid] = files[-1]
            self._latest = latest

    def latest_of(self, mid: str) -> Optional[tuple[str, str]]:
        """(id, path) of the mapping's newest snapshot, from the index (built now when it
        was not yet), or None."""
        if self._latest is None:
            self.index()
        found = (self._latest or {}).get(mid)
        return (found[1], found[2]) if found else None

    def read(self, path: str) -> Optional[dict[str, Any]]:
        """A snapshot by its file (latest_of), None when it can't be read."""
        try:
            with open(path, encoding="utf-8") as fh:
                snap = json.load(fh)
        except (OSError, ValueError):
            return None
        return snap if isinstance(snap, dict) else None

    def _find(self, sid: str) -> Optional[str]:
        if not re.fullmatch(r"[0-9a-f]{12}", sid or ""):
            return None
        for mid in self._mappings():
            for _ms, s, path in self._files(mid):
                if s == sid:
                    return path
        return None

    def get(self, sid: str) -> Optional[dict[str, Any]]:
        path = self._find(sid)
        if path is None:
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                snap = json.load(fh)
        except (OSError, ValueError):
            return None
        return snap if isinstance(snap, dict) else None

    def listing(self, mapping: str = "") -> list[dict[str, Any]]:
        """Summaries (no variables), newest first."""
        out = []
        for mid in ([mapping] if mapping else self._mappings()):
            for _ms, _sid, path in self._files(mid):
                try:
                    with open(path, encoding="utf-8") as fh:
                        snap = json.load(fh)
                except (OSError, ValueError):
                    continue
                if isinstance(snap, dict):
                    snap["count"] = len(snap.pop("vars", None) or {})
                    out.append(snap)
        return sorted(out, key=lambda s: -(s.get("taken") or 0))

    def latest(self, mapping: str, kinds: tuple[str, ...] = KINDS) -> Optional[dict[str, Any]]:
        for _ms, sid, _path in reversed(self._files(mapping)):
            snap = self.get(sid)
            if snap is not None and snap.get("kind") in kinds:
                return snap
        return None

    def delete(self, sid: str) -> bool:
        path = self._find(sid)
        if path is None:
            return False
        with self._lock:
            try:   # (Windows: again while a reader has it open)
                remove_when_free(path)
            except OSError:
                return False
            finally:
                if self._latest is not None:
                    self._index_one(os.path.basename(os.path.dirname(path)))
            return True

    # a mapping marked dirty (service.BootEnv: its board's RAM environment changed and not
    # stored): <mapping>/dirty.json, flushed to the disk before it counts (it is written
    # before a job's first RAM change: a power cut of the server must not lose it); a
    # `slot` keeps another board's mark that was on this mapping (dirty-<slot>.json)
    @staticmethod
    def _dirty_name(slot: str) -> str:
        if slot and not _SLOT.fullmatch(slot):
            raise ValueError("not a mark slot")
        return f"dirty-{slot}.json" if slot else DIRTY

    def mark(self, mid: str, info: dict[str, Any], slot: str = "") -> None:
        folder = self._dir(mid)
        name = self._dirty_name(slot)
        with self._lock:
            os.makedirs(folder, exist_ok=True)
            tmp = os.path.join(folder, name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(info, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, os.path.join(folder, name))
            if os.name == "posix":   # (the rename itself, on disk)
                fd = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    def unmark(self, mid: str, slot: str = "") -> None:
        with self._lock, contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(self._dir(mid), self._dirty_name(slot)))

    def marks(self) -> dict[str, dict[str, Any]]:
        """{key: mark}: key the mapping's id (its own mark) or "<id>@<slot>" (another
        board's that was on it); each mark has "mapping". A mark file that exists but
        can't be read is a mark too (the latch must not open by itself)."""
        out: dict[str, dict[str, Any]] = {}
        for mid in self._mappings():
            try:
                names = os.listdir(self._dir(mid))
            except OSError:
                continue
            for name in names:
                m = _DIRTY_FILE.fullmatch(name)
                if m is None:
                    continue
                key = mid + (f"@{m.group(1)}" if m.group(1) else "")
                try:
                    with open(os.path.join(self._dir(mid), name), encoding="utf-8") as fh:
                        info = json.load(fh)
                    if not isinstance(info, dict):
                        raise ValueError("not an object")
                except (OSError, ValueError) as e:
                    info = {"state": "unreadable", "since": 0, "job": "", "by": "",
                            "detail": f"the mark could not be read ({type(e).__name__}): "
                                      "reset the board, or an admin clears the mark"}
                out[key] = {**info, "mapping": mid}
        return out

    def prune(self, mapping_ids: set[str]) -> int:
        """The folders of mappings that are gone; how many."""
        gone = 0
        for mid in self._mappings():
            if mid in mapping_ids:
                continue
            with contextlib.suppress(OSError):
                for name in os.listdir(self._dir(mid)):
                    if _DIRTY_FILE.fullmatch(name):
                        os.remove(os.path.join(self._dir(mid), name))
            for _ms, _sid, path in self._files(mid):
                with contextlib.suppress(OSError):
                    os.remove(path)
            with contextlib.suppress(OSError):
                os.rmdir(self._dir(mid))
                gone += 1
            with self._lock:
                if self._latest is not None:
                    self._index_one(mid)
        return gone
