"""The traffic histories of all lines of an AppState (state.history): one HistoryStore per
mapping ("m-<id>") and CAN bus ("c-<id>") in data/history/<key>/, opened and closed as the
lines and the `history` settings come and go.

The lines are what the live configuration has (state.config: a live delete counts, a
restart that brings the default back opens it again). A line whose history is off has no
store (what it recorded stays and can be read). A line that is gone keeps its folder:
manifest.json says deleted=true and keeps its label, it is listed with the others, and an
admin deletes it (delete()). The settings are config.json's `history` section
(config.HistorySettings), changed here by an admin (set_default, set_line) through
state.edit_config: written at once, a LINE_EVENT in each line it changes and an audit
record.

For the capture points: ``state.history.line(key)`` is a Line, a handle that stays the same
for the life of the AppState and forwards to the line's store while there is one (history
on, opened); while there is none its calls do nothing (open_session returns
records.SID_UNATTRIBUTED: what is handed over with it is no session's, never ser2netweb's
own sid 0). Calls only queue: from the event loop, the CAN hub's reader thread or any
other thread. Keys: mapping_key(mapping id), bus_key(bus id).

The manager looks at the configuration every SYNC_S seconds (and at once after its own
changes and on sync()): new lines get a store (opened in a worker thread: it reads the
newest segment), a renamed line's manifest takes the new name, a gone line's store closes
with deleted=true. All stores share one pool.WriterPool (writer threads, the memory budget
and the room-making at the free-space floor), closed with the manager; the folders of lines
without a store (deleted, or history off) take part in the room-making too (a deleted line
keeps no segment for it, a live one keeps one).

Every ANCHOR_S seconds and when the stores close, the chain head of each line whose head
moved (HistoryStore.chain_head()) is appended to data/history/anchors.log ("<key> seq=N
size=N records=N chain=<hex> ts=<ns>"), and one audit record (history_anchors) keeps the
length and SHA-256 of anchors.log as it is then: the audit log stays small, and a change
to anchors.log (a head removed or edited along with the newest segments) is found against
it. Deleting a line's history appends a reset ("<key> reset ts=<ns> why=deleted"), so a
folder made again later is not checked against a head of the one deleted. At start the
newest head per line is read back (and anchors.log checked against the newest audit
record: anchors_problem). verify() checks the line against its head, so removing the
newest segments, or all of a line's files, is found too; anchor() hands it out (for a file
next to an uploaded archive). No head is written when a store opens: that would take what
is on disk after a restart, removals made while stopped included, as the truth.

Readers (reader()) are kept for the READERS_MAX lines read last and let go after
READER_IDLE_S without use; the blocks they decode share one cache (reader.CACHE_BYTES).
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import os
import secrets
import shutil
import sys
import threading
import time
from typing import Any, Callable, Optional

from .. import storage
from ..config import (ConfigError, HistorySettings, history_key_kind, history_line_entry,
                      history_mb, lock_down_dir)
from ..i18n import _
from . import budget
from . import records as R
from .pool import WriterPool
from .reader import (HistoryReader, anchor_text, anchors_digest_text, anchors_log,
                     chained_lines, line_hash, parse_anchors_digest, reset_text, write_archive)
from .segment import read_manifest, while_busy, write_manifest
from .store import HistoryStore, _fsync_dir

MB = 1024 * 1024
SYNC_S = 2.0
OPEN_AT_ONCE = 4      # stores opened at the same time (each reads its newest segment)
DELETED = ".deleted-"  # + key-random: a line's folder while it is deleted (no line's name)
REMOVE_RETRY_S = 3.0  # Windows: a folder whose files a reader has open, tried again so long
ANCHOR_S = 3600.0     # how often the chain heads that moved go to anchors.log
ANCHORS = "anchors.log"
ANCHORS_MAX = 4 * MB  # past this, anchors.log is written again with the newest heads only
ANCHORS_ACTION = "history_anchors"
HEAD_WAIT_S = 30.0    # a store's chain head is waited for this long (a slow disk)
STORE_WAIT_S = 60.0   # ... and a flush or chain head a request needs
CLOSE_S = 8.0         # close(): the stores have this long to write what is queued
READERS_MAX = 8       # readers kept (the lines read last)
READER_IDLE_S = 300.0  # a reader not used this long is let go


def mapping_key(mapping_id: str) -> str:
    return f"m-{mapping_id}"


def bus_key(bus_id: str) -> str:
    return f"c-{bus_id}"


def mapping_settings(m: Any) -> dict[str, Any]:
    """What a mapping's SNAPSHOT records show of its settings (no secrets)."""
    def serial(s: Any) -> dict[str, Any]:
        return {k: getattr(s, k, None) for k in ("port", "baudrate", "bytesize", "parity",
                                                   "stopbits", "flowcontrol")}

    net = m.network
    d: dict[str, Any] = {"kind": m.kind, "enabled": m.enabled, "serial": serial(m.serial),
                         "network": {k: getattr(net, k, None) for k in (
                             "mode", "protocol", "bind_ip", "port", "remote_host",
                             "remote_port", "max_connections", "read_only")}}
    d["network"]["tls"] = bool(getattr(net, "tls", False))
    if m.kind == "serialbridge":
        d["serial_b"] = serial(m.serial_b)
    return d


def bus_settings(b: Any) -> dict[str, Any]:
    """What a CAN bus's SNAPSHOT records show of its settings (no secrets)."""
    adapter, timing = getattr(b, "adapter", None), getattr(b, "bus", None)
    return {"enabled": getattr(b, "enabled", True),
            "adapter": {k: getattr(adapter, k, None) for k in ("backend", "channel")},
            "bus": {k: getattr(timing, k, None) for k in (
                "bitrate", "sample_point", "fd", "data_bitrate", "listen_only", "manage")}}


class Line:
    """A capture point's handle on one line's history (see the module docstring): the
    HistoryStore API, forwarded to the line's store while it has one.

    `settle`: set by a capture point that collects traffic before it hands it over
    (history/capture.py: Recorder.flush); the manager calls it before it acts on the line's
    store (a clear, a new size, history off, a close), so those come after that traffic."""

    __slots__ = ("key", "store", "settle")

    def __init__(self, key: str) -> None:
        self.key = key
        self.store: Optional[HistoryStore] = None
        self.settle: Optional[Callable[[], None]] = None

    @property
    def recording(self) -> bool:
        st = self.store
        return st is not None and st.recording

    def open_session(self, kind: str, peer: str = "", user: str = "", role: str = "", *,
                     ts: Optional[int] = None, mono_ns: Optional[int] = None,
                     **attrs: Any) -> int:
        st = self.store
        if st is None:
            return R.SID_UNATTRIBUTED
        return st.open_session(kind, peer, user, role, ts=ts, mono_ns=mono_ns, **attrs)

    def close_session(self, sid: int, reason: str = "", *, ts: Optional[int] = None,
                      mono_ns: Optional[int] = None, **counters: Any) -> None:
        st = self.store
        if st is not None:
            st.close_session(sid, reason, ts=ts, mono_ns=mono_ns, **counters)

    def to_device(self, sid: int, data: bytes, **meta: Any) -> None:
        st = self.store
        if st is not None:
            st.to_device(sid, data, **meta)

    def from_device(self, data: bytes, sid: int = 0, **meta: Any) -> None:
        st = self.store
        if st is not None:
            st.from_device(data, sid, **meta)

    def pair(self, tag: str, data: bytes) -> None:
        st = self.store
        if st is not None:
            st.pair(tag, data)

    def data_batch(self, records: Any, mono_ns: Optional[int] = None) -> None:
        st = self.store
        if st is not None:
            st.data_batch(records, mono_ns)

    def can_rx(self, frames: Any, mono_ns: Optional[int] = None, *,
               offset_ns: Optional[int] = None) -> None:
        st = self.store
        if st is not None:
            st.can_rx(frames, mono_ns, offset_ns=offset_ns)

    def offer_can_rx(self, frames: Any, mono_ns: Optional[int] = None, *,
                     offset_ns: Optional[int] = None) -> bool:
        st = self.store
        return st.offer_can_rx(frames, mono_ns, offset_ns=offset_ns) if st is not None else True

    def offer_can(self, items: Any, mono_ns: Optional[int] = None, *,
                  offset_ns: Optional[int] = None) -> bool:
        st = self.store
        return st.offer_can(items, mono_ns, offset_ns=offset_ns) if st is not None else True

    def can_tx(self, sid: int, frame: Any, result: str, mono_ns: Optional[int] = None, *,
               offset_ns: Optional[int] = None) -> None:
        st = self.store
        if st is not None:
            st.can_tx(sid, frame, result, mono_ns, offset_ns=offset_ns)

    def offer_can_tx(self, sid: int, frame: Any, result: str,
                     mono_ns: Optional[int] = None, *, offset_ns: Optional[int] = None) -> bool:
        st = self.store
        return st.offer_can_tx(sid, frame, result, mono_ns, offset_ns=offset_ns) \
            if st is not None else True

    def offer_can_tx_many(self, items: Any, mono_ns: Optional[int] = None, *,
                          offset_ns: Optional[int] = None) -> bool:
        st = self.store
        return st.offer_can_tx_many(items, mono_ns, offset_ns=offset_ns) \
            if st is not None else True

    def event(self, what: str, user: str = "", sid: int = 0, *, ts: Optional[int] = None,
              mono_ns: Optional[int] = None, **details: Any) -> None:
        st = self.store
        if st is not None:
            st.event(what, user, sid, ts=ts, mono_ns=mono_ns, **details)

    def lost(self, count: int, unit: str = "bytes", why: str = "", sid: int = 0, *,
             ts: Optional[int] = None, mono_ns: Optional[int] = None, **details: Any) -> None:
        st = self.store
        if st is not None:
            st.lost(count, unit, why, sid, ts=ts, mono_ns=mono_ns, **details)

    def set_settings(self, settings: dict[str, Any]) -> None:
        st = self.store
        if st is not None:
            st.set_settings(settings)


class HistoryManager:
    """See the module docstring. Created with the AppState; start() / close() with its
    engine (AppState.start_engine / stop_engine)."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.folder = os.path.join(state.data_dir, "history")
        self._stores: dict[str, HistoryStore] = {}
        self._lines: dict[str, Line] = {}
        self._pushed: dict[str, Any] = {}      # key -> (label, settings) given to its store
        self._readers: collections.OrderedDict[str, HistoryReader] = collections.OrderedDict()
        self._readers_lock = threading.Lock()
        self._verified: dict[str, dict[str, Any]] = {}
        self._anchors: dict[str, dict[str, Any]] = {}   # key -> its newest chain head written
        self._anchors_lock = threading.Lock()           # (anchors.log is appended under it)
        self._written: dict[str, tuple[int, int, str]] = {}   # key -> its head last written
        self._unconfirmed: set[str] = set()   # keys with anchors.log lines no record confirms
        # (lines, the hash of the last, bytes) of anchors.log as this process last wrote it
        self._log_state: Optional[tuple[int, str, int]] = None
        self.anchors_problem = ""   # anchors.log does not match the audit log's record of it
        self._anchor_due = 0.0
        self._anchor_task: Optional[asyncio.Task] = None
        self._closing: list[HistoryStore] = []   # stores close() closes (a second call waits)
        # called by delete() with (key, "cleared" | "deleted") before it clears or deletes a
        # line's history (a capture point's collected traffic, a replay's index)
        self.on_clear: list[Callable[[str, str], None]] = []
        self._first: dict[str, tuple[str, dict[str, Any]]] = {}   # a store's first record
        self.pool = WriterPool(log=lambda msg: self.state.log(msg))   # (state.log as it is then)
        self.pool.dormant = self._dormant
        # (the archive's files being made count as free: archiving never makes the
        # history delete records)
        self.pool.credit = self._archive_held
        self._present_keys: frozenset[str] = frozenset()   # (for the pool's threads)
        self._lock: Optional[asyncio.Lock] = None
        self._task: Optional[asyncio.Task] = None
        self._closed = True

    # ---------------------------------------------------------------- life
    def _alock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def start(self) -> None:
        """Open the store of every line whose history is on; mark the folders of lines
        that are gone as deleted; then follow the configuration."""
        self._closed = False
        self.pool.reopen()
        present = set(self.present())
        self._present_keys = frozenset(present)
        await asyncio.to_thread(self._prepare, present)
        try:
            await asyncio.to_thread(self._read_anchors)
        except Exception as e:  # (no anchor to check against: said, never silently)
            self.anchors_problem = f"the chain heads in {ANCHORS} can't be read: {e}"
            self.state.log(f"history: {self.anchors_problem}")
        await asyncio.to_thread(self._finish_deletes)
        await self.sync()
        self._anchor_due = time.monotonic() + ANCHOR_S
        self._task = asyncio.create_task(self._follow(), name="history-sync")

    async def close(self, timeout: float = CLOSE_S) -> None:
        """Close every store within `timeout` seconds (sessions still open are closed
        "shutdown"; traffic that can't be written in time is counted, a GAP "shutdown")
        and write their last chain heads to anchors.log. Called again (the engine's stop
        ran out of time while it waited), it waits for the stores it was closing."""
        self._closed = True
        for name in ("_task", "_anchor_task"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        for key in list(self._lines):
            self.settle(key)
        self._closing += self._stores.values()
        self._stores.clear()
        for line in self._lines.values():
            line.store = None
        stores = list(self._closing)
        await asyncio.gather(*(asyncio.to_thread(st.close, timeout) for st in stores))
        heads = [st.final_head for st in stores if st.final_head is not None]
        try:
            await asyncio.to_thread(self._append_heads, heads)
        except Exception as e:
            self.state.log(f"history: the last chain heads were not written: {e}")
        self._closing = []
        await asyncio.to_thread(self.pool.close)
        with self._readers_lock:
            readers = list(self._readers.values())
            self._readers.clear()
        for r in readers:
            r.close()

    def _prepare(self, present: set[str]) -> None:
        """Blocking: the history folder (private), and deleted=true in the manifests of
        lines that are gone (a replaced config.json, a deletion while it was stopped)."""
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            lock_down_dir(self.folder)
        except OSError:
            pass
        for key in self._folders():
            if key in present:
                continue
            folder = os.path.join(self.folder, key)
            man = read_manifest(folder)
            if man is not None and not man.get("deleted"):
                try:
                    write_manifest(folder, {**man, "deleted": True})
                except OSError:
                    pass

    async def _follow(self) -> None:
        while True:
            await asyncio.sleep(SYNC_S)
            try:
                await self.sync()
                if time.monotonic() >= self._anchor_due and (
                        self._anchor_task is None or self._anchor_task.done()):
                    self._anchor_due = time.monotonic() + ANCHOR_S
                    # (on its own: a store that is slow to answer holds up no sync)
                    self._anchor_task = asyncio.create_task(self.write_anchors(),
                                                            name="history-anchors")
                self._let_readers_go()
            except Exception as e:  # never let the follower die
                self.state.log(f"history: following the configuration failed: {e}")

    # ---------------------------------------------------------------- chain heads
    def _anchors_path(self) -> str:
        return os.path.join(self.folder, ANCHORS)

    def _newest_digest(self) -> Optional[tuple[int, str]]:
        for record in self.state.read_audit():   # (newest first)
            if record.get("action") == ANCHORS_ACTION:
                got = parse_anchors_digest(record.get("detail", ""))
                if got is not None:
                    return got
        return None

    def _read_anchors(self) -> None:
        """At start (blocking): anchors.log against the audit log's newest record of it
        (reader.anchors_log). Only the lines it confirms give chain heads; lines after them
        (written after the last record: a stop before it was recorded, or put in by hand)
        are "unconfirmed" and not used. When the file does not hold what the record says,
        or there is no record, anchors_problem says so for the life of the process (and an
        audit record history_anchors_changed keeps it). The file is then written again from
        the confirmed heads (the next record is of what this process wrote, never of an
        edit). A rewrite a stop cut short (anchors.log.new, recorded, not renamed yet) is
        finished first."""
        path = self._anchors_path()
        digest = self._newest_digest()

        def content(p: str) -> str:
            try:
                with open(p, "rb") as fh:
                    return fh.read().decode("utf-8", "replace")
            except FileNotFoundError:
                return ""

        text = content(path)
        got = anchors_log(text, digest)
        if got["problem"] and digest is not None and os.path.exists(path + ".new"):
            new = anchors_log(content(path + ".new"), digest)
            if not new["problem"]:
                while_busy(os.replace, path + ".new", path)
                text, got = content(path), new
        problem = got["problem"] if text else ""
        if problem:
            self.state.audit("local", ANCHORS_ACTION + "_changed", problem)
        with self._anchors_lock:
            self._anchors.update(got["heads"])
            self._unconfirmed = set(got["unconfirmed"])
            self._written = {k: (h["seq"], h["size"], h["chain"])
                             for k, h in got["heads"].items()}
            self._log_state = None
            if problem or got["unconfirmed"] or (text and got["lines"] == 0):
                self._rewrite_anchors("written again at start")
            else:
                self._log_state = (got["lines"], got["last"], len(text.encode("utf-8")))
        self.anchors_problem = problem

    def _append_heads(self, heads: list[dict[str, Any]]) -> int:
        """Append the heads that moved since the last ones written to anchors.log (one
        audit record says what it holds then); the number written (blocking)."""
        with self._anchors_lock:
            written = self._written
            changed = [h for h in heads
                       if written.get(h["key"]) != (h["seq"], h["size"], h["chain"])]
            if not changed:
                return 0
            for h in changed:
                self._anchors[h["key"]] = h
            self._append_anchor_lines([anchor_text(h) for h in changed],
                                      f"{len(changed)} chain head(s)")
            for h in changed:
                written[h["key"]] = (h["seq"], h["size"], h["chain"])
                self._unconfirmed.discard(h["key"])
            return len(changed)

    def _append_anchor_lines(self, texts: list[str], what: str) -> None:
        """(under _anchors_lock) Append lines to anchors.log's hash chain, synced, then the
        audit record of how many lines it has and the hash of the last. The file is first
        checked against what this process last wrote: when it differs (changed while
        running), anchors_problem and an audit record say so and it is written again from
        the heads in memory, never blessed. Past ANCHORS_MAX it is written again with the
        newest head of each line. Raises OSError."""
        path = self._anchors_path()
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        state = self._log_state
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            data = b""
        if state is None or len(data) != state[2] or (
                state[0] and not data.endswith(b"\n")) or (
                state[0] and line_hash(data.rstrip(b"\n").rsplit(b"\n", 1)[-1]
                                       .decode("utf-8", "replace")) != state[1]):
            if state is not None:
                problem = (f"{ANCHORS} was changed while ser2netweb ran (not what it last "
                           "wrote): written again from the chain heads it holds")
                self.anchors_problem = self.anchors_problem or problem
                self.state.audit("local", ANCHORS_ACTION + "_changed", problem)
            self._rewrite_anchors(what)
            return
        if len(data) + sum(len(t) + 75 for t in texts) > ANCHORS_MAX:
            self._rewrite_anchors(f"{what}, {ANCHORS} written again")
            return
        body, last = chained_lines(texts, state[1])
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        self._log_state = (state[0] + len(texts), last, len(data) + len(body.encode("utf-8")))
        self._audit_anchors(what)

    def _rewrite_anchors(self, what: str) -> None:
        """(under _anchors_lock) anchors.log written anew: the newest head of each line, a
        chain from the start; beside it first (anchors.log.new, its name synced too), then
        recorded (the audit log synced), then renamed over it and the folder synced. A power
        cut at any point leaves a pair that agrees: before the record, the old file and its
        record (the .new is not looked at); after it, the .new and its record, and the next
        start finishes the rename (_read_anchors). Renaming before the record would leave
        the new file with the old record: a false anchors_problem. Raises OSError."""
        path = self._anchors_path()
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        heads = [anchor_text(h) for _k, h in sorted(self._anchors.items())]
        body, last = chained_lines(heads)
        data = body.encode("utf-8")
        with open(path + ".new", "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _fsync_dir(self.folder)   # (the .new is there before the record says so)
        self._log_state = (len(heads), last, len(data))
        self._audit_anchors(what)
        with contextlib.suppress(OSError):   # (the record is on disk before the rename)
            with open(self.state.audit_path, "ab") as fh:
                os.fsync(fh.fileno())
        while_busy(os.replace, path + ".new", path)
        _fsync_dir(self.folder)

    def _audit_anchors(self, what: str) -> None:
        state = self._log_state
        if state is None:
            return
        self.state.audit("local", ANCHORS_ACTION,
                         f"{what}: {anchors_digest_text(state[0], state[1])}")

    def _anchor_reset(self, key: str, why: str) -> None:
        """A line's history is deleted: its chain heads no longer apply (blocking; before
        its files go, so a stop in between leaves no stale head). Raises OSError (the head
        stays then)."""
        with self._anchors_lock:
            head, written = self._anchors.pop(key, None), self._written.pop(key, None)
            try:   # (a rewrite instead of the append leaves its head out as well)
                self._append_anchor_lines([reset_text(key, time.time_ns(), why)],
                                          f"{key} {why}")
            except OSError:
                if head is not None:
                    self._anchors[key] = head
                if written is not None:
                    self._written[key] = written
                raise
            self._unconfirmed.discard(key)

    async def write_anchors(self) -> int:
        """Append the chain head of every open line whose head moved to anchors.log now
        (also hourly and at close()); the number written."""
        async def head_of(key: str, st: HistoryStore) -> Optional[dict[str, Any]]:
            try:
                return await asyncio.wait_for(asyncio.wrap_future(st.chain_head()),
                                              HEAD_WAIT_S)
            except Exception as e:  # (paused, slow disk: the next hour tries again)
                self.state.log(f"history {key}: no chain head written: {e!r}")
                return None

        got = await asyncio.gather(*(head_of(k, st) for k, st in list(self._stores.items())))
        heads = [h for h in got if h]
        try:
            return await asyncio.to_thread(self._append_heads, heads)
        except OSError as e:
            self.state.log(f"history: the chain heads were not written to {ANCHORS}: {e}")
            return 0

    def anchor(self, key: str) -> Optional[dict[str, Any]]:
        """The newest chain head of the line written to the audit log ({"key", "seq",
        "size", "records", "chain", "ts"}), None when there is none yet."""
        head = self._anchors.get(key)
        return dict(head) if head is not None else None

    async def chain_head(self, key: str) -> Optional[dict[str, Any]]:
        """The line's chain head now (written and synced first; not audited), None when
        the line has no open store."""
        st = self._stores.get(key)
        if st is None:
            return None
        self.settle(key)
        return await asyncio.wait_for(asyncio.wrap_future(st.chain_head()), STORE_WAIT_S)

    def _dormant(self) -> list[tuple[str, bool]]:
        """For the pool's make_room (any thread): the line folders, each with whether its
        line exists (it keeps one segment then: also a line deleted live while the saved
        default still has it, until the deletion is saved); the pool leaves out those with
        a store."""
        present = self._present_keys | self._default_keys()
        return [(os.path.join(self.folder, key), key in present) for key in self._folders()]

    def _default_keys(self) -> frozenset[str]:
        """The lines of the saved default configuration (state.saved: a line deleted live
        is still there until the deletion is saved)."""
        saved = getattr(self.state, "saved", None)
        if saved is None:
            return frozenset()
        return frozenset([mapping_key(m.id) for m in getattr(saved, "mappings", [])]
                         + [bus_key(b.id) for b in getattr(saved, "can_buses", [])])

    def _folders(self) -> list[str]:
        """The keys of the line folders in data/history (blocking)."""
        try:
            names = os.listdir(self.folder)
        except OSError:
            return []
        return sorted(n for n in names if history_key_kind(n) is not None
                      and os.path.isdir(os.path.join(self.folder, n)))

    # ---------------------------------------------------------------- lines
    def present(self) -> dict[str, tuple[str, str, dict[str, Any]]]:
        """The lines the live configuration has: key -> (kind, label, settings)."""
        cfg = self.state.config
        out: dict[str, tuple[str, str, dict[str, Any]]] = {}
        for m in cfg.mappings:
            out[mapping_key(m.id)] = ("mapping", m.name or m.id, mapping_settings(m))
        for b in cfg.can_buses:
            out[bus_key(b.id)] = ("can", b.label(), bus_settings(b))
        return out

    def line(self, key: str) -> Line:
        """The capture points' handle on a line (see Line)."""
        line = self._lines.get(key)
        if line is None:
            line = self._lines[key] = Line(key)
            line.store = self._stores.get(key)
        return line

    def store(self, key: str) -> Optional[HistoryStore]:
        """The line's open store, None when it has none (off, gone, not opened yet)."""
        return self._stores.get(key)

    async def ensure(self, key: str) -> Optional[HistoryStore]:
        """The line's store, opened now if the line exists and its history is on (it is
        otherwise opened within SYNC_S)."""
        if key not in self._stores and not self._closed:
            await self.sync()
        return self._stores.get(key)

    def limit(self, key: str) -> Optional[int]:
        """The bytes the line keeps, None when its history is off."""
        mb = self.state.config.history.limit_mb(key)
        return None if mb is None else mb * MB

    async def sync(self) -> None:
        """Bring the stores in line with the configuration now (see the module docstring)."""
        if self._closed:
            return
        async with self._alock():
            await self._sync()

    async def _sync(self) -> None:
        present = self.present()
        self._present_keys = frozenset(present)
        to_open = []
        for key, (kind, label, settings) in present.items():
            limit = self.limit(key)
            st = self._stores.get(key)
            if limit is None:
                if st is not None:
                    await self._close_store(key, deleted=False)
                continue
            if st is None:
                to_open.append((key, kind, label, settings, limit))
                continue
            if st.limit != limit:
                self.settle(key)
                st.set_limit(limit)
            if self._pushed.get(key) != (label, settings):
                self._pushed[key] = (label, settings)
                if st.label != label:
                    st.set_label(label)
                st.set_settings(settings)
        for key in [k for k in self._stores if k not in present]:
            await self._close_store(key, deleted=True)
        if to_open:
            gate = asyncio.Semaphore(OPEN_AT_ONCE)

            async def one(args: tuple) -> None:
                async with gate:
                    await self._open_store(*args)

            await asyncio.gather(*(one(a) for a in to_open))

    async def _open_store(self, key: str, kind: str, label: str, settings: dict[str, Any],
                          limit: int) -> Optional[HistoryStore]:
        def make() -> HistoryStore:
            with self.pool.room_lock:  # (not while its folder is a dormant one to make room in)
                return HistoryStore(os.path.join(self.folder, key), key, limit=limit,
                                    label=label, kind=kind, settings=settings,
                                    log=self.state.log, pool=self.pool)

        task = asyncio.ensure_future(asyncio.to_thread(make))
        try:
            st = await asyncio.shield(task)
        except asyncio.CancelledError:   # (close() as it opened: the store is closed after)
            task.add_done_callback(_close_orphan)
            raise
        except Exception as e:
            self.state.log(f"history {key}: can't be opened: {e}")
            return None
        if self._closed:
            await asyncio.to_thread(st.close)
            return None
        first = self._first.pop(key, None)
        if first is not None:   # (before any capture point has the store: its first record)
            st.event(first[0], **first[1])
        self._stores[key] = st
        self._pushed[key] = (label, settings)
        self.line(key).store = st
        return st

    async def _close_store(self, key: str, deleted: bool) -> None:
        self.settle(key)
        st = self._stores.pop(key, None)
        self._pushed.pop(key, None)
        line = self._lines.get(key)
        if line is not None:
            line.store = None
        if st is None:
            return
        if deleted:
            st.set_deleted(True)
        await asyncio.to_thread(st.close)

    # ---------------------------------------------------------------- reading
    def reader(self, key: str) -> HistoryReader:
        """A reader of the line's folder (also a deleted line's; no file is looked at here,
        so it may be called on the event loop). The READERS_MAX read last are kept. Raises
        ConfigError for a key that is no line key."""
        if history_key_kind(key) is None:
            raise ConfigError(_("{0} is not the traffic history key of a mapping or a CAN "
                                "bus.").format(key))
        gone = None
        with self._readers_lock:
            r = self._readers.get(key)
            if r is None:
                r = self._readers[key] = HistoryReader(os.path.join(self.folder, key),
                                                       folder=True)
                r.live_index = lambda seq, k=key: self._live_index(k, seq)
                if len(self._readers) > READERS_MAX:
                    gone = self._readers.popitem(last=False)[1]
            else:
                self._readers.move_to_end(key)
            r.used_at = time.monotonic()
        if gone is not None:
            gone.close()
        return r

    def _live_index(self, key: str, seq: int) -> Any:
        """For a reader (in its thread): the session index of the segment the line's store
        writes now (HistoryStore.open_index), None without a store."""
        st = self._stores.get(key)
        if st is None:
            return None
        return st.open_index().result(timeout=STORE_WAIT_S / 6)

    def _let_readers_go(self) -> None:
        """Close the readers not used for READER_IDLE_S."""
        idle = time.monotonic() - READER_IDLE_S
        with self._readers_lock:
            gone = [k for k, r in self._readers.items() if r.used_at < idle]
            readers = [self._readers.pop(k) for k in gone]
        for r in readers:
            r.close()

    def exists(self, key: str) -> bool:
        """The line exists, or its folder does (blocking: a stat)."""
        return key in self.present() or (history_key_kind(key) is not None and os.path.isdir(
            os.path.join(self.folder, key)))

    async def lines(self) -> list[dict[str, Any]]:
        """Every line with a history: the lines of the configuration and the folders of
        lines that are gone. Each {key, kind ("mapping" | "can"), id, label, deleted, off,
        limit (bytes; None: off or deleted), limit_mb, own_limit (an entry of its own in
        the settings), used (bytes), oldest / newest (ns), recording (a store is open),
        paused / error (why it does not write now), chain (the last verify()'s result:
        "verified" | "broken" | "empty", None when not checked yet), broken_at, anchor
        (the newest chain head in the audit log, None)}."""
        present = self.present()
        hs = self.state.config.history
        stats = {key: st.usage() for key, st in self._stores.items()}
        verified = dict(self._verified)
        anchors = {k: dict(v) for k, v in self._anchors.items()}

        def collect() -> list[dict[str, Any]]:
            out = []
            on_disk = set(self._folders())
            for key in sorted(set(present) | on_disk):
                kind, ident = history_key_kind(key) or ("", key)
                p = present.get(key)
                mb = hs.limit_mb(key) if p is not None else None
                item: dict[str, Any] = {
                    "key": key, "kind": kind, "id": ident, "label": p[1] if p else ident,
                    "deleted": p is None, "off": p is not None and mb is None,
                    "limit": mb * MB if mb is not None else None, "limit_mb": mb,
                    "own_limit": key in hs.lines, "used": 0, "oldest": None, "newest": None,
                    "recording": key in stats, "paused": "", "error": "",
                    "chain": (verified.get(key) or {}).get("status"),
                    "broken_at": (verified.get(key) or {}).get("broken_at"),
                    "anchor": anchors.get(key)}
                if key in stats:
                    u = stats[key]
                    item.update(used=u["used"], oldest=u["oldest"], newest=u["newest"],
                                paused=u["paused"], error=u["error"])
                elif key in on_disk:
                    try:   # (a reader for this alone: the cached ones are the lines read)
                        with HistoryReader(os.path.join(self.folder, key), folder=True) as r:
                            u = r.usage()
                    except Exception:
                        u = {}
                    item.update(used=u.get("used", 0), oldest=u.get("oldest"),
                                newest=u.get("newest"))
                    if p is None:
                        man = read_manifest(os.path.join(self.folder, key)) or {}
                        item["label"] = str(man.get("label") or ident)
                out.append(item)
            return out

        return await asyncio.to_thread(collect)

    def _archive_held(self) -> int:
        archive = getattr(self.state, "archive", None)
        held = getattr(archive, "held", None)
        return int(held()) if held is not None else 0

    async def totals(self) -> dict[str, Any]:
        """The disk the histories may take against what it has: used (bytes now),
        planned (the limits of the lines that record, plus what the others keep), free /
        total (the disk; None when unknown), floor (storage.history_floor(): the free
        space the history keeps, above the shared floor), fits (planned <= what the history
        may grow to: free + used - floor), short (bytes it is short by)."""
        lines = await self.lines()
        used = sum(item["used"] for item in lines)
        planned = sum(item["limit"] if item["limit"] is not None else item["used"]
                      for item in lines)
        found = await asyncio.to_thread(storage.space, self.state.data_dir)
        if found is None:
            return {"used": used, "planned": planned, "free": None, "total": None,
                    "floor": None, "fits": True, "short": 0}
        free, total = found
        floor = storage.history_floor(total)
        room = free + used - floor
        return {"used": used, "planned": planned, "free": free, "total": total,
                "floor": floor, "fits": planned <= room, "short": max(0, planned - room)}

    async def verify(self, key: str, executor: Any = None, cpu: str = "search") -> dict[str, Any]:
        """HistoryReader.verify() of the line against its newest chain head (anchors.log;
        off the event loop: in `executor`, by default the loop's); the result is kept for
        lines(). "anchors_log": "changed" (and a warning) when anchors.log does not match
        the audit log's record of it."""
        reader = self.reader(key)
        st = self._stores.get(key)
        if st is not None:  # (what was anchored may still wait to be written)
            self.settle(key)
            await asyncio.wait_for(asyncio.wrap_future(st.flush()), STORE_WAIT_S)
        result = await budget.run(executor, cpu,   # (the CPU budget's: budget.py)
                                  reader.verify, self._anchors.get(key))
        if self.anchors_problem:
            result["anchors_log"] = "changed"
            result["warning"] = "; ".join(w for w in (result.get("warning"),
                                                      self.anchors_problem) if w)
        elif key in self._unconfirmed:
            result["anchors_log"] = "unconfirmed"
            result["warning"] = "; ".join(w for w in (result.get("warning"), (
                f"{ANCHORS} had chain heads of this line the audit log has no record of "
                "(written after its last record: a stop before it was recorded, or put in "
                "by hand); they were not used")) if w)
        self._verified[key] = {**result, "at": time.time()}
        return result

    async def archive(self, key: str, out: Any, from_ns: Optional[int] = None,
                      to_ns: Optional[int] = None) -> dict[str, Any]:
        """reader.write_archive() of the line (what its store collected is written first;
        its chain head now goes into the archive's manifest)."""
        self.reader(key)  # (the key check)
        st = self._stores.get(key)
        head = None
        if st is not None:
            self.settle(key)
            head = await asyncio.wait_for(asyncio.wrap_future(st.chain_head()), STORE_WAIT_S)
        return await asyncio.to_thread(write_archive, os.path.join(self.folder, key), out,
                                       from_ns, to_ns, head)

    # ---------------------------------------------------------------- settings (admin)
    async def set_default(self, mb: Any, *, user: str = "", ip: str = "local") -> None:
        """The size every line without one of its own keeps (MB). Written to config.json;
        each line it changes gets a LINE_EVENT history-limit (by `user`) and drops its
        oldest segments when it is lowered; one audit record. Raises ConfigError."""
        value = history_mb(mb)
        async with self._alock():
            async with self.state.edit_config():
                hs = self.state.config.history
                was, hs.default_mb = hs.default_mb, value
            if was == value:
                return
            for key, st in list(self._stores.items()):
                limit = self.limit(key)
                if limit is not None and st.limit != limit:
                    self.settle(key)
                    st.set_limit(limit, user)
            self.state.audit(ip, "history_default", f"{was} MB -> {value} MB", user)
            await self._sync()

    async def set_line(self, key: str, setting: Any, *, user: str = "",
                       ip: str = "local") -> None:
        """A line's own setting: {} (the default size), {"mb": N} or {"off": true}.
        Written to config.json; a LINE_EVENT in the line (history-limit, history-off,
        history-on, by `user`) and an audit record. Turning it off keeps what it has.
        Raises ConfigError."""
        entry = history_line_entry(setting)
        if history_key_kind(key) is None or not await asyncio.to_thread(self.exists, key):
            raise ConfigError(_("There is no mapping or CAN bus with the traffic history key "
                                "{0}.").format(key))
        async with self._alock():
            async with self.state.edit_config():
                lines = self.state.config.history.lines
                was = dict(lines.get(key) or {})
                if entry:
                    lines[key] = entry
                else:
                    lines.pop(key, None)
            if was == entry:
                return
            limit = self.limit(key)
            st = self._stores.get(key)
            if st is not None:
                self.settle(key)
            if st is not None and limit is None:
                st.event("history-off", user=user)
                await self._close_store(key, deleted=False)
            elif st is not None and limit is not None:
                st.set_limit(limit, user)
            elif limit is not None and key in self.present():
                self._first[key] = ("history-on", {"user": user, "limit": limit})
                await self._sync()
                self._first.pop(key, None)
            self.state.audit(ip, "history_line", f"{key}: {_describe(was)} -> "
                             f"{_describe(entry)}", user)

    @contextlib.asynccontextmanager
    async def changing(self, *, user: str = "", ip: str = "local", why: str = ""):
        """For a caller that changes config.json's `history` section some other way (a
        backup restore that takes its traffic-history settings too):

            async with state.history.changing(user=..., ip=..., why="backup X"):
                async with state.edit_config():
                    state.config.history = ...

        Afterwards each change is applied as set_default / set_line apply theirs: a
        LINE_EVENT by `user` in every line it changes (history-limit, history-off,
        history-on; a MARK when a smaller size drops segments) and an audit record per
        change (with `why`). The follower doesn't apply it first meanwhile (without the
        user). Nothing happens when the section didn't change (the block raised)."""
        async with self._alock():
            before = copy.deepcopy(self.state.config.history)
            try:
                yield
            finally:
                await self._apply_change(before, user, ip, why)

    async def _apply_change(self, before: HistorySettings, user: str, ip: str,
                            why: str) -> None:
        after = self.state.config.history
        if after == before:
            return
        note = f" ({why})" if why else ""
        if after.default_mb != before.default_mb:
            self.state.audit(ip, "history_default",
                             f"{before.default_mb} MB -> {after.default_mb} MB{note}", user)
        for key in sorted(set(before.lines) | set(after.lines)):
            was, now = before.lines.get(key) or {}, after.lines.get(key) or {}
            if was != now:
                self.state.audit(ip, "history_line",
                                 f"{key}: {_describe(was)} -> {_describe(now)}{note}", user)
        for key, st in list(self._stores.items()):
            limit = self.limit(key)
            if limit is None or st.limit != limit:
                self.settle(key)
            if limit is None:
                st.event("history-off", user=user)
                await self._close_store(key, deleted=False)
            elif st.limit != limit:
                st.set_limit(limit, user)
        if self._closed:   # (the engine is not running: its start opens what is on)
            return
        for key in self.present():
            limit = self.limit(key)
            if key not in self._stores and before.limit_mb(key) is None and limit is not None:
                self._first[key] = ("history-on", {"user": user, "limit": limit})
        await self._sync()
        self._first.clear()

    async def delete(self, key: str, *, user: str = "", ip: str = "local") -> str:
        """Delete a line's history. A line that records is cleared (its store goes on: a
        MARK and a LINE_EVENT history-cleared by `user`, the session ids and the chain go
        on): "cleared". The folder of a line that is gone, or whose history is off, is
        deleted whole (a gone line's settings entry with it): "deleted". An audit record
        either way. Raises ConfigError for a line without a history, OSError when its files
        can't be deleted (Windows: a download has one open): nothing is deleted then."""
        if history_key_kind(key) is None:
            raise ConfigError(_("There is no mapping or CAN bus with the traffic history key "
                                "{0}.").format(key))
        async with self._alock():
            st = self._stores.get(key)
            folder = os.path.join(self.folder, key)
            if st is not None:
                self.settle(key)
                self._cleared(key, "cleared")
                await asyncio.wrap_future(st.clear(user))
                done = "cleared"
            else:
                if not await asyncio.to_thread(os.path.isdir, folder):
                    raise ConfigError(_("There is no mapping or CAN bus with the traffic "
                                        "history key {0}.").format(key))
                man = await asyncio.to_thread(read_manifest, folder) or {}
                self._cleared(key, "deleted")
                with self._readers_lock:
                    r = self._readers.pop(key, None)
                if r is not None:
                    r.close()
                await asyncio.to_thread(self._delete_folder, key, folder)
                if key not in self.present() and key not in self._default_keys() and \
                        key in self.state.config.history.lines:   # (gone from the default too)
                    async with self.state.edit_config():
                        self.state.config.history.lines.pop(key, None)
                done = "deleted"
            self._verified.pop(key, None)
            label = st.label if st is not None else str(man.get("label") or key)
            self.state.audit(ip, "history_clear" if done == "cleared" else "history_delete",
                             f"{key} ({label})", user)
            return done


    def _cleared(self, key: str, why: str) -> None:
        for fn in list(self.on_clear):
            try:
                fn(key, why)
            except Exception as e:  # (never in the way of the delete)
                self.state.log(f"history {key}: an on_clear callback failed: {e!r}")

    def _delete_folder(self, key: str, folder: str) -> None:
        """Delete a line's folder whole (blocking), or raise OSError with nothing deleted: it
        gets another name first, which fails as a whole where one of its files is open
        (Windows). The chain heads are reset before its files go, so a folder made again
        later is not checked against the old ones (_finish_deletes: also after a stop in
        between)."""
        aside = os.path.join(self.folder, f"{DELETED}{key}-{secrets.token_hex(4)}")
        head = self._anchors.get(key)
        with self.pool.room_lock:
            try:
                _retried(os.rename, folder, aside)
            except FileNotFoundError:
                if os.path.lexists(folder):
                    raise
            try:
                self._anchor_reset(key, "deleted")
                before = _names(aside)
                try:
                    _remove_tree(aside)
                except OSError as e:
                    if _names(aside) == before:
                        raise
                    # (part of it is gone: it is no history any more)
                    self.state.log(f"history {key}: deleted, but files of it are left in "
                                   f"{aside}: {e}; tried again at the next start")
            except OSError:
                if os.path.lexists(aside):
                    _retried(os.rename, aside, folder)
                    if head is not None:   # (it holds again)
                        try:
                            self._append_heads([head])
                        except OSError as e:
                            self.state.log(f"history {key}: its chain head can't be written "
                                           f"again: {e}")
                raise

    def _finish_deletes(self) -> None:
        """At start (blocking): what a deletion that was cut short left behind."""
        with self.pool.room_lock:
            for name in _names(self.folder) or ():
                key = name[len(DELETED):].rpartition("-")[0]
                if not name.startswith(DELETED) or history_key_kind(key) is None:
                    continue
                try:
                    # (no folder since: the stop may have come before the reset)
                    if key in self._anchors and not os.path.isdir(
                            os.path.join(self.folder, key)):
                        self._anchor_reset(key, "deleted")
                    shutil.rmtree(os.path.join(self.folder, name))
                except OSError as e:
                    self.state.log(f"history {key}: files of its deleted history are left in "
                                   f"{name}: {e}")

    def settle(self, key: str) -> None:
        """What a capture point collected for the line (Line.settle) goes to its store now,
        before the manager acts on it (also before a chain head, a verify, an archive)."""
        line = self._lines.get(key)
        settle = line.settle if line is not None else None
        if settle is not None:
            try:
                settle()
            except Exception as e:  # (never in the way of the manager's own work)
                self.state.log(f"history {key}: what was collected can't be handed over: {e}")


def _close_orphan(task: "asyncio.Future[HistoryStore]") -> None:
    """A store opened while its manager closed: closed in a thread of its own."""
    if task.cancelled() or task.exception() is not None:
        return
    threading.Thread(target=task.result().close, args=(CLOSE_S,), daemon=True,
                     name="history-orphan-close").start()


def _describe(entry: dict[str, Any]) -> str:
    if entry.get("off"):
        return "off"
    return f"{entry['mb']} MB" if "mb" in entry else "default"


def _names(folder: str) -> Optional[list[str]]:
    try:
        return sorted(os.listdir(folder))
    except OSError:
        return None


def _remove_tree(folder: str) -> None:
    """Delete a folder (_retried); one that is gone is no error. Raises OSError."""
    with contextlib.suppress(FileNotFoundError):
        _retried(shutil.rmtree, folder)


def _retried(op: Callable[..., Any], *args: Any) -> None:
    """op(*args); on Windows, while a reader has one of a folder's files open, tried again
    for up to REMOVE_RETRY_S."""
    end = time.monotonic() + REMOVE_RETRY_S
    while True:
        try:
            op(*args)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= end:
                raise
            time.sleep(0.05)
