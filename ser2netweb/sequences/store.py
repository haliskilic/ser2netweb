"""Finished console jobs on disk (data/jobs/), so their results and transcripts outlive the
process without being held in memory.

Per finished job two files, named by when it ended (the oldest sort first):
  <ended ms>-<job id>.json            its status (Job.status(): the result, each step's)
  <ended ms>-<job id>.transcript.gz   its transcript: a JSON line [time, kind, text] each
While a job runs, running-<job id>.json holds its status as it began: a job whose process
stopped before it ended (a crash, a power cut) is found at the next start and kept as
"interrupted" (its transcript, in memory only, is lost).

At most JOBS_KEEP jobs and BYTES_KEEP bytes of these files are kept, the oldest go first
(the newest stays, also when it alone is over the size).
The summaries (a status without its steps) of the jobs kept are held in memory for the
list; a job's status with its steps and its transcript are read from disk when asked for.
Every method does file I/O: call it in a worker thread (jobs.Jobs does). A write that
fails (a full or read-only disk) returns False, leaves no part of the job's files behind,
and the job stays in memory instead. An interrupted job that can't be written at the start
is listed from memory and its marker stays for the next start.
"""
from __future__ import annotations

import contextlib
import gzip
import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

JOBS_KEEP = 500
BYTES_KEEP = 200 * 1024 * 1024
_NAME = re.compile(r"(\d{13})-([0-9a-f]{16})\.json")
_TRANSCRIPT = re.compile(r"(\d{13}-[0-9a-f]{16})\.transcript\.gz")
_RUNNING = re.compile(r"running-([0-9a-f]{16})\.json")


# of a bootloader job's result.bootenv: the environments, not in the polled job list (they are in
# the job's own status and in a bulk run's)
_ENV_PARTS = ("vars", "plan", "probe", "diff", "diff_planned")


def summary_of(status: dict[str, Any]) -> dict[str, Any]:
    """A status as the job list shows it: without the steps, the transcript and the board's
    environment (a page polls the list)."""
    out = dict(status)
    out.pop("transcript", None)
    res = dict(out.get("result") or {})
    res.pop("steps", None)
    if isinstance(res.get("bootenv"), dict):
        res["bootenv"] = {k: v for k, v in res["bootenv"].items() if k not in _ENV_PARTS}
    out["result"] = res
    return out


class JobStore:
    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        self._index: OrderedDict[str, dict[str, Any]] = OrderedDict()  # id -> summary
        self._files: dict[str, tuple[str, int]] = {}   # id -> (base name, bytes on disk)
        self.notes: list[str] = []                     # what load() found (for the log)

    # ---------------- paths
    def _path(self, name: str) -> str:
        return os.path.join(self.folder, name)

    def _write(self, name: str, data: bytes) -> int:
        tmp = self._path(name + ".tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, self._path(name))
        except OSError:   # (no half-written file is left on a full disk)
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise
        return len(data)

    def _ensure(self) -> None:
        if not os.path.isdir(self.folder):
            os.makedirs(self.folder, exist_ok=True)
            from ..config import lock_down_dir   # (the transcripts hold device traffic)
            lock_down_dir(self.folder)

    # ---------------- start
    def load(self) -> list[dict[str, Any]]:
        """Read the summaries of the jobs kept; a running-*.json left by a stopped process
        becomes an interrupted job. The summaries, oldest first."""
        with self._lock:
            self._index.clear()
            self._files.clear()
            try:
                names = sorted(os.listdir(self.folder))
            except FileNotFoundError:
                return []
            except OSError as e:
                self.notes.append(f"console jobs: {self.folder} can't be read: {e}")
                return []
            unsaved: list[tuple[str, dict[str, Any]]] = []
            for name in names:
                if name.endswith(".tmp"):
                    with contextlib.suppress(OSError):
                        os.remove(self._path(name))
                    continue
                m = _RUNNING.fullmatch(name)
                if m and (status := self._interrupted(name, m.group(1))) is not None:
                    unsaved.append((m.group(1), status))
            names = sorted(os.listdir(self.folder))
            kept = set(names)
            for name in names:
                m = _TRANSCRIPT.fullmatch(name)
                if m and m.group(1) + ".json" not in kept:   # (its status was never written)
                    with contextlib.suppress(OSError):
                        os.remove(self._path(name))
                m = _NAME.fullmatch(name)
                if not m:
                    continue
                try:
                    with open(self._path(name), encoding="utf-8") as fh:
                        status = json.load(fh)
                    if not isinstance(status, dict) or status.get("id") != m.group(2):
                        raise ValueError("not a job's status")
                except (OSError, ValueError) as e:
                    self.notes.append(f"console jobs: {name} left out: {e}")
                    continue
                self._add(m.group(2), name[:-len(".json")], status)
            for jid, status in unsaved:
                if jid not in self._index:
                    self._index[jid] = summary_of(status)
            for base in self._prune():
                self._remove(base)
            return list(self._index.values())

    def _interrupted(self, name: str, jid: str) -> Optional[dict[str, Any]]:
        """A marker left by a stopped process becomes an interrupted job on disk; its status
        when that can't be written now (the marker stays for the next start), else None."""
        path = self._path(name)
        try:
            with open(path, encoding="utf-8") as fh:
                status = json.load(fh)
            ended = os.path.getmtime(path)
        except (OSError, ValueError):
            with contextlib.suppress(OSError):
                os.remove(path)
            return None
        if not isinstance(status, dict):
            status = {"id": jid}
        status.update(id=jid, state="interrupted", ended=round(ended, 3))
        status["result"] = {"state": "interrupted", "reason": "interrupted",
                            "detail": "ser2netweb stopped while it ran (its transcript is "
                                      "lost)", "step": status.get("step"), "bytes_sent": 0}
        if any(n.endswith(f"-{jid}.json") and _NAME.fullmatch(n)
               for n in os.listdir(self.folder)):
            with contextlib.suppress(OSError):   # (it had ended: only its marker was left)
                os.remove(path)
            return None
        note = (f"console jobs: {status.get('kind', 'job')} “{status.get('title', jid)}” on "
                f"{status.get('mapping_name', '?')} (job {jid}) was interrupted when "
                "ser2netweb stopped")
        try:
            base, size = self._write_files(status, [])
        except (OSError, ValueError, TypeError) as e:
            self.notes.append(f"{note}; it could not be written to {self.folder}: {e}")
            return status
        self._add(jid, base, status, size)
        with contextlib.suppress(OSError):
            os.remove(path)
        self.notes.append(note)
        return None

    # ---------------- a job
    def started(self, status: dict[str, Any]) -> None:
        """A job began: its marker (found at the next start if it never ends)."""
        with contextlib.suppress(OSError):
            self._ensure()
            self._write(f"running-{status['id']}.json", json.dumps(status).encode())

    def finished(self, status: dict[str, Any], entries: list) -> bool:
        """A job ended: its status (with its steps) and transcript ([time, kind, text]
        entries) go to disk, its marker goes. False when they could not be written."""
        try:   # (the files are written without the lock: the list never waits for a disk)
            self._ensure()
            base, size = self._write_files(status, entries)
        except (OSError, ValueError, TypeError):
            with contextlib.suppress(OSError):
                os.remove(self._path(f"running-{status['id']}.json"))
            return False
        self._index_and_prune(str(status["id"]), base, status, size)
        with contextlib.suppress(OSError):
            os.remove(self._path(f"running-{status['id']}.json"))
        return True

    def _write_files(self, status: dict[str, Any], entries: list) -> tuple[str, int]:
        """A job's two files (no lock); their base name and size. Neither stays when one can't
        be written. (Half a surrogate pair in a text is written as "?".)"""
        jid = str(status["id"])
        ended = status.get("ended") or time.time()
        base = f"{int(ended * 1000):013d}-{jid}"
        lines = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
        try:
            size = self._write(base + ".transcript.gz",
                               gzip.compress(lines.encode("utf-8", "replace"), compresslevel=6))
            size += self._write(base + ".json", json.dumps(status, ensure_ascii=False).encode(
                "utf-8", "replace"))
        except (OSError, ValueError, TypeError):
            self._remove(base)
            raise
        return base, size

    def _index_and_prune(self, jid: str, base: str, status: dict[str, Any], size: int) -> None:
        """The job in the index (the lock held only for that), and the files the limits
        drop deleted after."""
        with self._lock:
            old = self._files.get(jid)
            self._add(jid, base, status, size)
            gone = self._prune()
            if old is not None and old[0] != base:
                gone.append(old[0])
        for b in gone:
            self._remove(b)

    def _add(self, jid: str, base: str, status: dict[str, Any], size: int = -1) -> None:
        if size < 0:
            size = 0
            for suffix in (".json", ".transcript.gz"):
                with contextlib.suppress(OSError):
                    size += os.path.getsize(self._path(base + suffix))
        self._index.pop(jid, None)
        self._index[jid] = summary_of(status)
        self._files[jid] = (base, size)
        # (load() adds them in file name order: oldest first; a new one is the newest)

    def _remove(self, base: str) -> None:
        for suffix in (".json", ".transcript.gz"):
            with contextlib.suppress(OSError):
                os.remove(self._path(base + suffix))

    def _prune(self) -> list[str]:
        """Drop the oldest jobs from the index while over the limits (the lock held); the
        base names of their files, to delete."""
        total = sum(size for _b, size in self._files.values())
        gone = []
        # (the newest stays, also when it alone is over the size)
        while len(self._index) > 1 and (len(self._index) > JOBS_KEEP or total > BYTES_KEEP):
            jid, _summary = self._index.popitem(last=False)
            base, size = self._files.pop(jid, ("", 0))
            if base:
                gone.append(base)
            total -= size
        return gone

    # ---------------- reading
    def summaries(self) -> list[dict[str, Any]]:
        """The jobs kept, newest first."""
        with self._lock:
            return list(reversed(self._index.values()))

    def has(self, jid: str) -> bool:
        return jid in self._index

    def status(self, jid: str) -> Optional[dict[str, Any]]:
        """A kept job's whole status (with its steps), or None."""
        with self._lock:
            entry = self._files.get(jid)
            unsaved = self._index.get(jid)
        if entry is None:   # (an interrupted job that could not be written: load())
            return dict(unsaved) if unsaved is not None else None
        try:
            with open(self._path(entry[0] + ".json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def transcript(self, jid: str) -> Optional[list]:
        """A kept job's transcript entries [time, kind, text], or None."""
        with self._lock:
            entry = self._files.get(jid)
        if entry is None:
            return None
        try:
            with gzip.open(self._path(entry[0] + ".transcript.gz"), "rt",
                           encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]
        except (OSError, ValueError, EOFError):
            return None
