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
on, opened); while there is none its calls do nothing (open_session returns 0). Calls only
queue: from the event loop, the CAN hub's reader thread or any other thread. Keys:
mapping_key(mapping id), bus_key(bus id).

The manager looks at the configuration every SYNC_S seconds (and at once after its own
changes and on sync()): new lines get a store (opened in a worker thread: it reads the
newest segment), a renamed line's manifest takes the new name, a gone line's store closes
with deleted=true. All stores share one pool.WriterPool (writer threads, the memory budget
and the room-making at the free-space floor), closed with the manager; the folders of lines
without a store (deleted, or history off) take part in the room-making too (a deleted line
keeps no segment for it, a live one keeps one).

Every ANCHOR_S seconds and when the stores close, each line's chain head
(HistoryStore.chain_head()) is written to the audit log (history_anchor, "<key> seq=N
size=N records=N chain=<hex> ts=<ns>"); the newest one per line is read back at start.
verify() checks the line against it, so removing the newest segments is found too;
anchor() hands it out (for a file next to an uploaded archive).
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import os
import shutil
import sys
import threading
import time
from typing import Any, Optional

from .. import storage
from ..config import (ConfigError, HistorySettings, history_key_kind, history_line_entry,
                      history_mb, lock_down_dir)
from ..i18n import _
from .pool import WriterPool
from .reader import HistoryReader, anchor_text, parse_anchor, write_archive
from .segment import read_manifest, write_manifest
from .store import HistoryStore

MB = 1024 * 1024
SYNC_S = 2.0
OPEN_AT_ONCE = 4      # stores opened at the same time (each reads its newest segment)
REMOVE_RETRY_S = 3.0  # Windows: a folder whose files a reader has open, tried again so long
ANCHOR_S = 3600.0     # how often the chain heads go to the audit log
ANCHOR_ACTION = "history_anchor"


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
    HistoryStore API, forwarded to the line's store while it has one."""

    __slots__ = ("key", "store")

    def __init__(self, key: str) -> None:
        self.key = key
        self.store: Optional[HistoryStore] = None

    @property
    def recording(self) -> bool:
        st = self.store
        return st is not None and st.recording

    def open_session(self, kind: str, peer: str = "", user: str = "", role: str = "", *,
                     ts: Optional[int] = None, **attrs: Any) -> int:
        st = self.store
        return st.open_session(kind, peer, user, role, ts=ts, **attrs) if st is not None else 0

    def close_session(self, sid: int, reason: str = "", *, ts: Optional[int] = None,
                      **counters: Any) -> None:
        st = self.store
        if st is not None:
            st.close_session(sid, reason, ts=ts, **counters)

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

    def data_batch(self, records: Any) -> None:
        st = self.store
        if st is not None:
            st.data_batch(records)

    def can_rx(self, frames: Any) -> None:
        st = self.store
        if st is not None:
            st.can_rx(frames)

    def offer_can_rx(self, frames: Any) -> bool:
        st = self.store
        return st.offer_can_rx(frames) if st is not None else True

    def can_tx(self, sid: int, frame: Any, result: str) -> None:
        st = self.store
        if st is not None:
            st.can_tx(sid, frame, result)

    def offer_can_tx(self, sid: int, frame: Any, result: str) -> bool:
        st = self.store
        return st.offer_can_tx(sid, frame, result) if st is not None else True

    def offer_can_tx_many(self, items: Any) -> bool:
        st = self.store
        return st.offer_can_tx_many(items) if st is not None else True

    def event(self, what: str, user: str = "", sid: int = 0, *, ts: Optional[int] = None,
              **details: Any) -> None:
        st = self.store
        if st is not None:
            st.event(what, user, sid, ts=ts, **details)

    def lost(self, count: int, unit: str = "bytes", why: str = "", sid: int = 0, *,
             ts: Optional[int] = None, **details: Any) -> None:
        st = self.store
        if st is not None:
            st.lost(count, unit, why, sid, ts=ts, **details)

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
        self._readers: dict[str, HistoryReader] = {}
        self._readers_lock = threading.Lock()
        self._verified: dict[str, dict[str, Any]] = {}
        self._anchors: dict[str, dict[str, Any]] = {}   # key -> the newest chain head audited
        self._anchor_due = 0.0
        self.pool = WriterPool(log=state.log)
        self.pool.dormant = self._dormant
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
        present = set(self.present())
        self._present_keys = frozenset(present)
        await asyncio.to_thread(self._prepare, present)
        try:
            self._anchors.update(await asyncio.to_thread(self._read_anchors))
        except Exception as e:  # (the audit log can't be read: no anchor to check against)
            self.state.log(f"history: the chain heads in the audit log can't be read: {e}")
        await self.sync()
        self._anchor_due = time.monotonic() + ANCHOR_S
        self._task = asyncio.create_task(self._follow(), name="history-sync")

    async def close(self) -> None:
        """Close every store (sessions still open are closed "shutdown") and write their
        last chain heads to the audit log."""
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        stores = list(self._stores.values())
        self._stores.clear()
        for line in self._lines.values():
            line.store = None
        await asyncio.gather(*(asyncio.to_thread(st.close) for st in stores))
        for st in stores:
            if st.final_head is not None:
                self._audit_anchor(st.final_head)
        await asyncio.to_thread(self.pool.stop)
        with self._readers_lock:
            readers, self._readers = list(self._readers.values()), {}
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
                if time.monotonic() >= self._anchor_due:
                    self._anchor_due = time.monotonic() + ANCHOR_S
                    await self.write_anchors()
            except Exception as e:  # never let the follower die
                self.state.log(f"history: following the configuration failed: {e}")

    # ---------------------------------------------------------------- chain heads
    def _read_anchors(self) -> dict[str, dict[str, Any]]:
        """The newest history_anchor record per line in the audit log (blocking)."""
        found: dict[str, dict[str, Any]] = {}
        for record in self.state.read_audit():   # (newest first)
            if record.get("action") != ANCHOR_ACTION:
                continue
            head = parse_anchor(record.get("detail", ""))
            if head is not None and head["key"] not in found:
                found[head["key"]] = head
        return found

    def _audit_anchor(self, head: dict[str, Any]) -> None:
        self._anchors[head["key"]] = head
        self.state.audit("local", ANCHOR_ACTION, anchor_text(head))

    async def write_anchors(self) -> int:
        """Write every open line's chain head to the audit log now (also hourly and at
        close()); the number written."""
        written = 0
        for key, st in list(self._stores.items()):
            try:
                head = await asyncio.wait_for(asyncio.wrap_future(st.chain_head()), 60)
            except Exception as e:  # (paused, slow disk: the next hour tries again)
                self.state.log(f"history {key}: no chain head written: {e!r}")
                continue
            if head:
                self._audit_anchor(head)
                written += 1
        return written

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
        return await asyncio.wrap_future(st.chain_head())

    def _dormant(self) -> list[tuple[str, bool]]:
        """For the pool's make_room (any thread): the line folders, each with whether its
        line exists (it keeps one segment then); the pool leaves out those with a store."""
        present = self._present_keys
        return [(os.path.join(self.folder, key), key in present) for key in self._folders()]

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

        try:
            st = await asyncio.to_thread(make)
        except Exception as e:
            self.state.log(f"history {key}: can't be opened: {e}")
            return None
        if self._closed:
            await asyncio.to_thread(st.close)
            return None
        self._stores[key] = st
        self._pushed[key] = (label, settings)
        self.line(key).store = st
        return st

    async def _close_store(self, key: str, deleted: bool) -> None:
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
        """A reader of the line's folder (also a deleted line's). Raises ConfigError for a
        key that is no line key."""
        if history_key_kind(key) is None:
            raise ConfigError(_("{0} is not the traffic history key of a mapping or a CAN "
                                "bus.").format(key))
        with self._readers_lock:
            r = self._readers.get(key)
            if r is None:
                r = self._readers[key] = HistoryReader(os.path.join(self.folder, key))
            return r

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
                    try:
                        u = self.reader(key).usage()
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

    async def totals(self) -> dict[str, Any]:
        """The disk the histories may take against what it has: used (bytes now),
        planned (the limits of the lines that record, plus what the others keep), free /
        total (the disk; None when unknown), floor (storage.floor()), fits (planned <=
        what the history may grow to: free + used - floor), short (bytes it is short by)."""
        lines = await self.lines()
        used = sum(item["used"] for item in lines)
        planned = sum(item["limit"] if item["limit"] is not None else item["used"]
                      for item in lines)
        found = await asyncio.to_thread(storage.space, self.state.data_dir)
        if found is None:
            return {"used": used, "planned": planned, "free": None, "total": None,
                    "floor": None, "fits": True, "short": 0}
        free, total = found
        floor = storage.floor(total)
        room = free + used - floor
        return {"used": used, "planned": planned, "free": free, "total": total,
                "floor": floor, "fits": planned <= room, "short": max(0, planned - room)}

    async def verify(self, key: str) -> dict[str, Any]:
        """HistoryReader.verify() of the line against its newest chain head in the audit
        log (off the event loop); the result is kept for lines()."""
        reader = self.reader(key)
        st = self._stores.get(key)
        if st is not None:  # (what was anchored may still wait to be written)
            await asyncio.wrap_future(st.flush())
        result = await asyncio.to_thread(reader.verify, self._anchors.get(key))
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
            head = await asyncio.wrap_future(st.chain_head())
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
            if st is not None and limit is None:
                st.event("history-off", user=user)
                await self._close_store(key, deleted=False)
            elif st is not None and limit is not None:
                st.set_limit(limit, user)
            elif limit is not None and key in self.present():
                await self._sync()
                st = self._stores.get(key)
                if st is not None:
                    st.event("history-on", user=user, limit=limit)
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
            if limit is None:
                st.event("history-off", user=user)
                await self._close_store(key, deleted=False)
            elif st.limit != limit:
                st.set_limit(limit, user)
        if self._closed:   # (the engine is not running: its start opens what is on)
            return
        recording = set(self._stores)
        await self._sync()
        for key in set(self._stores) - recording:
            st = self._stores[key]
            if before.limit_mb(key) is None:
                st.event("history-on", user=user, limit=st.limit)

    async def delete(self, key: str, *, user: str = "", ip: str = "local") -> str:
        """Delete a line's history. A line that records is cleared (its store goes on: a
        MARK and a LINE_EVENT history-cleared by `user`, the session ids and the chain go
        on): "cleared". The folder of a line that is gone, or whose history is off, is
        deleted whole (a gone line's settings entry with it): "deleted". An audit record
        either way. Raises ConfigError for a line without a history, OSError when its files
        can't be deleted (Windows: a download has one open)."""
        if history_key_kind(key) is None:
            raise ConfigError(_("There is no mapping or CAN bus with the traffic history key "
                                "{0}.").format(key))
        async with self._alock():
            st = self._stores.get(key)
            folder = os.path.join(self.folder, key)
            if st is not None:
                await asyncio.wrap_future(st.clear(user))
                done = "cleared"
            else:
                if not await asyncio.to_thread(os.path.isdir, folder):
                    raise ConfigError(_("There is no mapping or CAN bus with the traffic "
                                        "history key {0}.").format(key))
                man = await asyncio.to_thread(read_manifest, folder) or {}
                with self._readers_lock:
                    r = self._readers.pop(key, None)
                if r is not None:
                    r.close()
                await asyncio.to_thread(self._remove, folder)
                if key not in self.present() and key in self.state.config.history.lines:
                    async with self.state.edit_config():
                        self.state.config.history.lines.pop(key, None)
                done = "deleted"
            self._verified.pop(key, None)
            if done == "deleted":
                self._anchors.pop(key, None)
            label = st.label if st is not None else str(man.get("label") or key)
            self.state.audit(ip, "history_clear" if done == "cleared" else "history_delete",
                             f"{key} ({label})", user)
            return done


    def _remove(self, folder: str) -> None:
        with self.pool.room_lock:
            _remove_tree(folder)


def _describe(entry: dict[str, Any]) -> str:
    if entry.get("off"):
        return "off"
    return f"{entry['mb']} MB" if "mb" in entry else "default"


def _remove_tree(folder: str) -> None:
    """Delete a line's folder; on Windows, while a reader has one of its files open, tried
    again for up to REMOVE_RETRY_S. Raises OSError."""
    end = time.monotonic() + REMOVE_RETRY_S
    while True:
        try:
            shutil.rmtree(folder)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= end:
                raise
            time.sleep(0.05)
