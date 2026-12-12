"""ArchiveManager (state.archive): sends each line's traffic history to the archive
destinations (config.json's history.archive), file after file, and the configuration
backups too (encrypted).

What a destination has of a line is its watermark: the number of the last record it got
(record numbers go on across segments and restarts, history/reader.py). Each upload is the
records after it up to the newest one written, so nothing is sent twice and nothing is
left out; the watermark moves only once the file is in place, and it is kept in
data/history/archive.json (private), so a restart goes on where it was. One file holds at
most FILE_SOURCE_MAX bytes of the history as stored; a round sends as many as it takes.
The raw archive format sends whole segments, each once it is closed.

When a destination uploads (a round of all its lines, then the configuration backup):
  * on its schedule: hourly (at the full hour, plus up to two minutes that differ per
    destination), daily (after local midnight) or when a segment of a line closes;
  * at once when the data a line has not sent yet reaches TRIGGER (half) of the line's
    size, whatever the schedule (the next drop of the oldest segment would come before
    the schedule otherwise);
  * at once when config.json changed and the destination receives the backups;
  * when an admin asks (Upload now).
A round that fails is tried again after BACKOFF_S (30 s, 1, 2, 5, 10, 20, 30 min, then
every 30 min); from the FAILING_AFTER-th failure in a row it sends archive_failing. A line
whose oldest segment still holds data the destination has not got while the line is within
two segments of its size (so the next segments the line drops lose it) sends archive_behind
(once until it is caught up). Records the line dropped before they were sent are said in
the next file's .sha256 (and in a text file's first lines), counted, logged, and written to
the line's history as a GAP record.

Each file goes to the name the destination's template gives (template.py; "-2", "-3" when
it is taken), under a temporary name first where the protocol can rename, and gets a
<file>.sha256 next to it: the SHA-256 in the form `sha256sum -c` checks, then comment lines
with the line, the records and times, the line's chain head (HistoryManager.chain_head:
`ser2netweb history verify --anchor` checks a line against it) and what was not archived.
Remote files are never deleted or written over.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import socket
import tempfile
import time
import zlib
from dataclasses import dataclass
from typing import Any, Optional

from ... import __version__
from ...config import CONSOLE_ENCODINGS, ConfigError, history_key_kind, node_label
from .. import export as hx
from ..reader import anchor_text, write_archive
from . import crypto, template
from .protocols import (HostKeyUnknown, UploadError, describe, open_destination,
                        unavailable)

STATE_FILE = "archive.json"        # data/history/archive.json: the watermarks, the status
TMP_DIR = ".archive-tmp"           # data/history/.archive-tmp: the files being sent
CHECK_S = 15.0                     # how often the triggers are looked at
TRIGGER = 0.5                      # of a line's size not sent yet: upload now
FILE_SOURCE_MAX = 256 * 1024 * 1024   # the stored history one file holds at most
FILES_PER_ROUND = 1000
BACKOFF_S = (30, 60, 120, 300, 600, 1200, 1800)
FAILING_AFTER = 3
HOST_KEY_RETRY_S = 3600            # an unconfirmed SFTP host key: tried again so seldom
SPREAD_S = 120                     # an hourly / daily round starts up to so long after


def _now() -> float:
    return time.time()


def next_due(schedule: str, now: float, offset: float = 0.0) -> Optional[float]:
    """When a round on this schedule is due next (unix time), None for "segment" (no time
    of its own)."""
    if schedule == "hourly":
        due = (now // 3600) * 3600 + offset
        return due + 3600 if due <= now else due
    if schedule == "daily":
        t = datetime.datetime.fromtimestamp(now).astimezone()
        midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
        due = midnight.timestamp() + offset
        if due <= now:
            due = (midnight + datetime.timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp() + offset
            if due <= now:   # (a day of 25 hours)
                due += 3600
        return due
    return None


def backoff(failures: int) -> float:
    """The wait before the next try after `failures` failed rounds in a row."""
    return float(BACKOFF_S[min(max(failures, 1), len(BACKOFF_S)) - 1])


def spread(dest_id: str) -> float:
    try:
        return float(int(dest_id[:6], 16) % SPREAD_S)
    except ValueError:
        return 0.0


@dataclass
class Plan:
    """One file of a line: the records after `after` up to `upto`; missed: the records the
    line dropped before the destination got them ((first, last), None); seqs: the raw
    archive's segments (first, last); more: records beyond it wait for the next file."""
    after: int
    upto: int
    missed: Optional[tuple[int, int]]
    seqs: Optional[tuple[int, int]]
    more: bool
    first_ts: Optional[int] = None
    last_ts: Optional[int] = None


@dataclass
class Made:
    """A file made for a destination: its local temporary path, sha256, size, the times of
    its first and last records, the number of events."""
    path: str
    sha256: str
    size: int
    first_ts: Optional[int]
    last_ts: Optional[int]
    count: int


class _Range:
    """A HistoryReader that gives the exporters only the records after `after` up to
    `upto` (and notes the times of the first and last it gave)."""

    def __init__(self, reader: Any, after: int, upto: int) -> None:
        self._r = reader
        self.after, self.upto = after, upto
        self.first_ts: Optional[int] = None
        self.last_ts: Optional[int] = None
        self.count = 0

    def manifest(self) -> Any:
        return self._r.manifest()

    def session_table(self) -> Any:
        return self._r.session_table()

    def sessions(self, *args: Any, **kw: Any) -> Any:
        return self._r.sessions(*args, **kw)

    def _filter(self, *args: Any) -> Any:
        return self._r._filter(*args)

    def iter_events(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                    **filters: Any) -> Any:
        filters.pop("cursor", None)
        for ev in self._r.iter_events(from_ns, to_ns, cursor=str(self.after), **filters):
            if ev.no > self.upto:
                break
            if self.first_ts is None:
                self.first_ts = ev.ts
            self.last_ts = ev.ts
            self.count += 1
            yield ev


def unsent_bytes(infos: list, after: int) -> int:
    """The stored bytes of the records after `after` (a segment that is partly sent counts
    in proportion to its records)."""
    total = 0
    for info in infos:
        if not info.blocks:
            continue
        lo, hi = info.blocks[0].first_no, info.blocks[-1].last_no
        if hi <= after:
            continue
        if lo > after:
            total += info.size
        else:
            total += int(info.size * (hi - after) / max(1, hi - lo + 1))
    return total


def plan(infos: list, mark: Optional[dict[str, Any]], raw: bool,
         limit: int = FILE_SOURCE_MAX) -> Optional[Plan]:
    """The next file of a line whose segments are `infos` (reader.segments()) for a
    destination whose watermark entry is `mark` (None: it has none of the line yet).
    None when there is nothing to send."""
    with_blocks = [i for i in infos if i.blocks]
    if not with_blocks:
        return None
    first_no = with_blocks[0].blocks[0].first_no
    after = int(mark["no"]) if mark else first_no - 1
    missed = None
    if mark and first_no > after + 1:
        missed = (after + 1, first_no - 1)
        after = first_no - 1
    if raw:
        todo = [i for i in with_blocks if i.closed and i.blocks[-1].last_no > after]
        if not todo:
            return None
        taken: list[Any] = []
        size = 0
        for i in todo:
            if taken and size + i.size > limit:
                break
            taken.append(i)
            size += i.size
        return Plan(after, taken[-1].blocks[-1].last_no, missed,
                    (taken[0].seq, taken[-1].seq), len(taken) < len(todo),
                    min(b.min_ts for i in taken for b in i.blocks),
                    max(b.max_ts for i in taken for b in i.blocks))
    last_no = with_blocks[-1].blocks[-1].last_no
    if last_no <= after:
        return None if missed is None else Plan(after, after, missed, None, False)
    size, upto = 0, last_no
    for i in with_blocks:
        hi = i.blocks[-1].last_no
        if hi <= after:
            continue
        size += unsent_bytes([i], after)
        if size >= limit:
            upto = hi
            break
    return Plan(after, upto, missed, None, upto < last_no)


def _plan_of(reader: Any, mark: Optional[dict[str, Any]], raw: bool) -> Optional[Plan]:
    return plan(reader.segments(), mark, raw)


def at_risk(infos: list, after: Optional[int], limit: Optional[int]) -> bool:
    """Would the line's next segment drops lose records the destination has not got? (its
    oldest segment holds some, and the line is within two segments of its size)"""
    with_blocks = [i for i in infos if i.blocks]
    if not with_blocks or not limit:
        return False
    oldest = with_blocks[0]
    if after is not None and oldest.blocks[-1].last_no <= after:
        return False
    used = sum(i.size for i in infos)
    seg = max((i.size for i in infos if i.closed), default=limit // 8)
    return used + 2 * seg >= limit


def gzip_file(src: str, dst: str) -> None:
    z = zlib.compressobj(6, zlib.DEFLATED, 31)
    with open(src, "rb") as fh, open(dst, "wb") as out:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            out.write(z.compress(chunk))
        out.write(z.flush())


def check_destination(dest: Any) -> None:
    """Raises ConfigError when a destination can't be kept (ArchiveDestination.problem)."""
    if problem := dest.problem():
        raise ConfigError(problem)


# ---------------------------------------------------------------------------- changes (admin)
_TEXT_FIELDS = ("name", "protocol", "host", "url", "username", "folder", "bucket", "region",
                "s3_addressing", "ca_file", "format", "can_format", "schedule", "template",
                "host_key")
_BOOL_FIELDS = ("enabled", "plain_trusted", "gzip", "backups")


def destination_from(data: Any, base: Any = None) -> Any:
    """A destination from what an edit sent (the REST API's JSON, the form's fields read
    into the same shape) over `base` (the stored one, None for a new one). A secret that is
    left out, "" or REDACTED keeps the stored one; null removes it. Raises ConfigError
    (not an object, a value of the wrong type); the rest is ArchiveDestination.problem()'s."""
    import copy

    from ...config import (ARCHIVE_SECRETS, REDACTED, ArchiveDestination, new_api_token_id)
    from ...i18n import _

    if not isinstance(data, dict):
        raise ConfigError(_("A destination is a JSON object."))
    known = set(_TEXT_FIELDS) | set(_BOOL_FIELDS) | {"port", "lines", "credentials", "id"}
    if unknown := sorted(set(data) - known):
        raise ConfigError(_("Not a setting of an archive destination: {0}.").format(
            ", ".join(unknown)))
    dest = copy.deepcopy(base) if base is not None else ArchiveDestination(id=new_api_token_id())
    for key in _TEXT_FIELDS:
        if key in data:
            value = data[key]
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ConfigError(_("{0} is text.").format(key))
            setattr(dest, key, value.strip() if key not in ("template",) else value.strip())
    for key in _BOOL_FIELDS:
        if key in data:
            if not isinstance(data[key], bool):
                raise ConfigError(_("{0}: use true or false (JSON booleans), not a string.")
                                  .format(key))
            setattr(dest, key, data[key])
    if "port" in data:
        port = data["port"]
        if isinstance(port, str) and port.strip().isdigit():
            port = int(port.strip())
        elif port in (None, ""):
            port = 0
        if isinstance(port, bool) or not isinstance(port, int):
            raise ConfigError(_("The port is a number from 1 to 65535 (0: the protocol’s own)."))
        dest.port = port
    if "lines" in data:
        lines = data["lines"]
        if lines in (None, "all", ""):
            lines = []
        if not isinstance(lines, list) or not all(isinstance(k, str) for k in lines):
            raise ConfigError(_("The lines are all, or a list of line keys (m-… for a "
                                "mapping, c-… for a CAN bus)."))
        dest.lines = sorted(set(lines))
    if "credentials" in data:
        creds = data["credentials"]
        if creds is None:
            creds = {k: None for k in ARCHIVE_SECRETS}
        if not isinstance(creds, dict):
            raise ConfigError(_("The credentials are a JSON object."))
        if unknown := sorted(set(creds) - set(ARCHIVE_SECRETS)):
            raise ConfigError(_("Not a credential of an archive destination: {0}.").format(
                ", ".join(unknown)))
        kept = dict(dest.credentials or {})
        for k, v in creds.items():
            if v is None:
                kept.pop(k, None)
            elif not isinstance(v, str):
                raise ConfigError(_("{0} is text.").format(k))
            elif v not in ("", REDACTED):
                kept[k] = v.replace("\r\n", "\n") if k == "ssh_key" else v
        dest.credentials = kept
    if base is not None and dest.protocol == "sftp" and "host_key" not in data and (
            dest.host, dest.port, dest.protocol) != (base.host, base.port, base.protocol):
        dest.host_key = ""   # (another server: its key is to be confirmed)
    if base is not None:
        dest.id = base.id
    return dest


def view(dest: Any) -> dict[str, Any]:
    """A destination as the pages and the REST API show it: its secrets REDACTED where set
    (never their value)."""
    from ...config import ARCHIVE_SECRETS, REDACTED

    d = dest.to_dict()
    d["credentials"] = {k: REDACTED if dest.secret(k) else "" for k in ARCHIVE_SECRETS}
    d["where"] = describe(dest)
    from .protocols import fingerprint
    d["host_key_fingerprint"] = fingerprint(dest.host_key) if dest.host_key else ""
    return d


class _Changes:
    """The admin's changes of history.archive (mixed into ArchiveManager)."""

    state: Any

    def _audit(self, action: str, detail: str, user: str, ip: str) -> None:
        self.state.audit(ip, action, detail, user)

    async def save_destination(self: Any, data: Any, dest_id: str = "", *, user: str = "",
                               ip: str = "local") -> Any:
        """Add a destination (no dest_id) or change one; written to config.json at once,
        audited (archive_add / archive_change, without secrets). Returns it. Raises
        ConfigError (KeyError for an unknown dest_id)."""
        from ...config import ARCHIVE_DESTINATIONS_MAX
        from ...i18n import _

        settings = self.state.config.history.archive
        base = settings.get(dest_id) if dest_id else None
        if dest_id and base is None:
            raise KeyError(dest_id)
        if not dest_id and len(settings.destinations) >= ARCHIVE_DESTINATIONS_MAX:
            raise ConfigError(_("At most {0} archive destinations.").format(
                ARCHIVE_DESTINATIONS_MAX))
        dest = destination_from(data, base)
        if dest.backups and not settings.backup_secret:
            raise ConfigError(_("Configuration backups go to a destination only encrypted: "
                                "set the backup passphrase first."))
        check_destination(dest)
        if any(d.name == dest.name and d.id != dest.id for d in settings.destinations):
            raise ConfigError(_("Another destination is called {0}.").format(dest.name))
        async with self.state.edit_config():
            dests = self.state.config.history.archive.destinations
            if base is None:
                dests.append(dest)
            else:
                dests[[d.id for d in dests].index(dest.id)] = dest
        from .protocols import fingerprint

        what = "archive_add" if base is None else "archive_change"
        detail = f"{dest.name} ({dest.protocol}, {describe(dest)})"
        if base is not None and base.credentials != dest.credentials:
            detail += " credentials changed"   # (never which, never their value)
        if dest.host_key and dest.host_key != (base.host_key if base is not None else ""):
            detail += f" host key {fingerprint(dest.host_key)}"
        self._audit(what, detail, user, ip)
        self.changed(dest.id)
        return dest

    async def delete_destination(self: Any, dest_id: str, *, user: str = "",
                                 ip: str = "local") -> Any:
        """Delete a destination (what it received stays where it is). Raises KeyError."""
        settings = self.state.config.history.archive
        dest = settings.get(dest_id)
        if dest is None:
            raise KeyError(dest_id)
        async with self.state.edit_config():
            dests = self.state.config.history.archive.destinations
            dests[:] = [d for d in dests if d.id != dest_id]
        self.forget(dest_id)
        await self._save()
        self._audit("archive_delete", f"{dest.name} ({dest.protocol}, {describe(dest)})",
                    user, ip)
        return dest

    async def pin_host_key(self: Any, dest_id: str, key: Any, *, user: str = "",
                           ip: str = "local") -> Any:
        """Confirm an SFTP server's host key (the line Test connection showed)."""
        from .protocols import fingerprint
        from ...i18n import _

        dest = self.state.config.history.archive.get(dest_id)
        if dest is None:
            raise KeyError(dest_id)
        if not isinstance(key, str) or not fingerprint(key.strip()):
            raise ConfigError(_("The SSH host key is not one (as “ssh-ed25519 AAAA…”)."))
        line = " ".join(key.split()[:2])
        await self.save_destination({"host_key": line}, dest_id, user=user, ip=ip)
        self._audit("archive_host_key", f"{dest.name}: {fingerprint(line)}", user, ip)
        return self.state.config.history.archive.get(dest_id)

    async def set_passphrase(self: Any, passphrase: Optional[str], *, user: str = "",
                             ip: str = "local") -> None:
        """Set the backup passphrase (only the key it gives is kept), or remove it (None:
        no destination receives the backups any more). Audited (never the passphrase)."""
        from ...i18n import _

        if passphrase is None:
            async with self.state.edit_config():
                a = self.state.config.history.archive
                a.backup_secret = {}
                for d in a.destinations:
                    d.backups = False
            self._audit("archive_passphrase", "removed: no configuration backup is sent",
                        user, ip)
            return
        if problem := crypto.passphrase_problem(passphrase):
            raise ConfigError(problem)
        if (missing := crypto.missing()) is not None:
            raise ConfigError(_("Encrypted backups need the cryptography package: {0}").format(
                missing.hint))
        secret = await asyncio.to_thread(crypto.derive, passphrase)
        async with self.state.edit_config():
            self.state.config.history.archive.backup_secret = secret
        for d in self.state.config.history.archive.destinations:   # (sent again, new key)
            (self._marks.get(d.id) or {}).pop("backup", None)
        await self._save()
        self._audit("archive_passphrase", "set (a new key for the configuration backups)",
                    user, ip)
        self.wake()



class ArchiveManager(_Changes):
    """See the module docstring. Created with the AppState; start() / close() with its
    engine."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.folder = os.path.join(state.data_dir, "history")
        self.path = os.path.join(self.folder, STATE_FILE)
        self.tmp = os.path.join(self.folder, TMP_DIR)
        self._marks: dict[str, dict[str, Any]] = {}
        self._status: dict[str, dict[str, Any]] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._asked: set[str] = set()          # Upload now, not started yet
        self._seen_seq: dict[tuple[str, str], int] = {}
        self._behind: dict[tuple[str, str], bool] = {}
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._save_lock = asyncio.Lock()
        self._loaded = False
        self.started = False

    # ---------------------------------------------------------------- life
    async def start(self) -> None:
        await asyncio.to_thread(self._load)
        self._wake = asyncio.Event()
        self.started = True
        self._task = asyncio.create_task(self._watch(), name="history-archive")

    async def close(self) -> None:
        self.started = False
        task, self._task = self._task, None
        tasks = [t for t in [task, *self._workers.values()] if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._workers.clear()
        if self._loaded:
            await self._save()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                doc = json.load(fh)
            marks = doc.get("destinations") if isinstance(doc, dict) else None
            self._marks = {k: v for k, v in (marks or {}).items() if isinstance(v, dict)}
        except FileNotFoundError:
            self._marks = {}
        except (OSError, ValueError) as e:
            self.state.log(f"history archive: {self.path} can't be read ({e}): every "
                           "destination starts again from the oldest record kept")
            self._marks = {}
        for dest_id, m in self._marks.items():
            st = m.get("status")
            if isinstance(st, dict):
                self._status[dest_id] = {**self._blank_status(), **{
                    k: st.get(k) for k in ("last_ok", "last_try", "error", "last_file",
                                           "failures") if k in st}}
        self._loaded = True
        try:   # (what a stop left half made)
            for name in os.listdir(self.tmp):
                os.remove(os.path.join(self.tmp, name))
        except OSError:
            pass

    def _dump(self) -> str:
        doc: dict[str, Any] = {"destinations": {}}
        for dest_id, m in self._marks.items():
            st = self._status.get(dest_id) or {}
            doc["destinations"][dest_id] = {**m, "status": {
                k: st.get(k) for k in ("last_ok", "last_try", "error", "last_file",
                                       "failures")}}
        return json.dumps(doc, indent=1, sort_keys=True)

    def _write(self, text: str) -> None:
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".archive.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    async def _save(self) -> None:
        async with self._save_lock:
            text = self._dump()
            try:
                await asyncio.to_thread(self._write, text)
            except OSError as e:
                self.state.log(f"history archive: {self.path} can't be written: {e}")

    # ---------------------------------------------------------------- config
    @property
    def settings(self) -> Any:
        return self.state.config.history.archive

    def destination(self, dest_id: str) -> Any:
        return self.settings.get(dest_id)

    def forget(self, dest_id: str) -> None:
        """A deleted destination: its watermarks and status go."""
        self._marks.pop(dest_id, None)
        self._status.pop(dest_id, None)
        for k in [k for k in self._seen_seq if k[0] == dest_id]:
            self._seen_seq.pop(k, None)
        for k in [k for k in self._behind if k[0] == dest_id]:
            self._behind.pop(k, None)
        task = self._workers.pop(dest_id, None)
        if task is not None:
            task.cancel()

    def changed(self, dest_id: str = "") -> None:
        """A destination was added or changed: its failures are forgotten (tried at the next
        check, not after its back-off)."""
        if dest_id:
            st = self._status.get(dest_id)
            if st is not None:
                st.update(next_try=None, host_key=None)
                if st.get("state") == "host-key":
                    st["state"] = "idle"
        self.wake()

    def wake(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def upload_now(self, dest_id: str) -> None:
        self._asked.add(dest_id)
        self.wake()

    # ---------------------------------------------------------------- status
    @staticmethod
    def _blank_status() -> dict[str, Any]:
        return {"state": "idle", "last_ok": None, "last_try": None, "error": "",
                "failures": 0, "next_try": None, "next_due": None, "files": 0, "bytes": 0,
                "missed": 0, "last_file": "", "unsent": {}, "behind": [], "host_key": None,
                "uploading": False}

    def _st(self, dest_id: str) -> dict[str, Any]:
        st = self._status.get(dest_id)
        if st is None:
            st = self._status[dest_id] = self._blank_status()
        return st

    def status(self, dest_id: str) -> dict[str, Any]:
        """What a destination did last (for the page, the REST API and the metrics): state
        (idle | uploading | ok | failing | host-key | unavailable | off), last_ok /
        last_try (unix time), error, failures (in a row), next_try / next_due (unix time),
        files / bytes / missed (since the start), last_file, unsent ({line: bytes}),
        behind ([line keys]), host_key ({key, fingerprint, changed} of an SFTP server
        whose key waits for an admin)."""
        dest = self.destination(dest_id)
        st = dict(self._st(dest_id))
        st["unsent"] = dict(st.get("unsent") or {})
        st["behind"] = list(st.get("behind") or [])
        if dest is not None and not dest.enabled:
            st["state"] = "off"
        elif dest is not None and (problem := unavailable(dest.protocol)) is not None:
            st["state"], st["error"] = "unavailable", str(problem)
        if dest is not None and dest.schedule != "segment":
            st["next_due"] = next_due(dest.schedule, _now(), spread(dest.id))
        lines = (self._marks.get(dest_id) or {}).get("lines") or {}
        st["lines"] = {k: {"no": v.get("no"), "seq": v.get("seq"), "at": v.get("at")}
                       for k, v in lines.items() if isinstance(v, dict)}
        backup = (self._marks.get(dest_id) or {}).get("backup") or {}
        st["backup_at"] = backup.get("at")
        return st

    # ---------------------------------------------------------------- the watcher
    async def _watch(self) -> None:
        wake = self._wake or asyncio.Event()
        due: dict[str, float] = {}
        first = True
        while True:
            try:
                await asyncio.wait_for(wake.wait(), CHECK_S)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            try:
                await self._check(due, first)
                first = False
            except Exception as e:   # (the watcher never dies)
                self.state.log(f"history archive: the check failed: {e!r}")

    async def _check(self, due: dict[str, float], first: bool) -> None:
        dests = [d for d in self.settings.destinations if d.enabled]
        ids = {d.id for d in dests}
        for k in [k for k in due if k not in ids]:
            due.pop(k)
        now = _now()
        measured = await asyncio.to_thread(self._measure, dests)
        for dest in dests:
            st = self._st(dest.id)
            info = measured.get(dest.id) or {}
            st["unsent"] = {k: v["unsent"] for k, v in info.items()}
            self._note_behind(dest, info)
            if dest.id in self._workers:
                continue
            reasons = []
            if dest.id in self._asked:
                reasons.append("asked")
            sched = next_due(dest.schedule, now, spread(dest.id))
            if dest.id not in due:
                due[dest.id] = sched if sched is not None else float("inf")
            elif now >= due[dest.id]:
                reasons.append(dest.schedule)
                due[dest.id] = sched if sched is not None else float("inf")
            for key, v in info.items():
                seen = self._seen_seq.get((dest.id, key))
                if seen is None:
                    self._seen_seq[(dest.id, key)] = v["last_seq"]
                elif v["last_seq"] > seen:
                    self._seen_seq[(dest.id, key)] = v["last_seq"]
                    if dest.schedule == "segment":
                        reasons.append("segment")
                if v["limit"] and v["unsent"] >= TRIGGER * v["limit"]:
                    reasons.append("half")
            if dest.backups and self.settings.backup_secret and (
                    await self._backup_changed(dest.id)):
                reasons.append("backup")
            if not reasons:
                continue
            if "asked" not in reasons and st.get("next_try") and now < st["next_try"]:
                continue   # (failing: its back-off decides)
            if st.get("state") == "host-key" and "asked" not in reasons:
                continue
            self._asked.discard(dest.id)
            self._workers[dest.id] = asyncio.create_task(
                self._run(dest.id, reasons), name=f"history-archive:{dest.id}")

    def _lines_of(self, dest: Any) -> list[str]:
        """The line keys a destination takes: its own list, or every line with a history
        (also a deleted line's: what it kept is sent too)."""
        history = self.state.history
        present = list(history.present())
        try:
            on_disk = history._folders()
        except Exception:
            on_disk = []
        keys = sorted(set(present) | set(on_disk))
        if dest.lines:
            wanted = set(dest.lines)
            keys = [k for k in keys if k in wanted]
        return keys

    def _measure(self, dests: list) -> dict[str, dict[str, dict[str, Any]]]:
        """Blocking: for each destination and line, what it has not got yet (bytes), the
        line's limit and newest segment number, whether its next drops lose some."""
        history = self.state.history
        out: dict[str, dict[str, dict[str, Any]]] = {}
        infos_of: dict[str, list] = {}
        for dest in dests:
            marks = (self._marks.get(dest.id) or {}).get("lines") or {}
            for key in self._lines_of(dest):
                if key not in infos_of:
                    try:
                        infos_of[key] = history.reader(key).segments()
                    except Exception:
                        infos_of[key] = []
                infos = infos_of[key]
                mark = marks.get(key)
                after = int(mark["no"]) if isinstance(mark, dict) and "no" in mark else None
                limit = history.limit(key) if key in history.present() else None
                out.setdefault(dest.id, {})[key] = {
                    "unsent": unsent_bytes(infos, after if after is not None else
                                           (infos[0].blocks[0].first_no - 1
                                            if infos and infos[0].blocks else 0)),
                    "limit": limit, "last_seq": infos[-1].seq if infos else 0,
                    "risk": at_risk(infos, after, limit)}
        return out

    def _note_behind(self, dest: Any, info: dict[str, dict[str, Any]]) -> None:
        st = self._st(dest.id)
        behind = []
        for key, v in info.items():
            was = self._behind.get((dest.id, key), False)
            if v["risk"]:
                behind.append(key)
                if not was:
                    label = self._label(key)
                    text = (f"archive {dest.name}: {label} ({key}) has "
                            f"{v['unsent'] // 1024} KB this destination has not got yet, and "
                            "its oldest records go when the line drops its next segments")
                    self.state.log(f"WARNING: history {text}")
                    notifier = getattr(self.state, "notifier", None)
                    if notifier is not None:
                        notifier.emit("archive_behind", f"{dest.id}:{key}", dest.name, text)
            self._behind[(dest.id, key)] = bool(v["risk"])
        st["behind"] = behind

    async def _backup_changed(self, dest_id: str) -> bool:
        digest = await asyncio.to_thread(self._config_digest)
        mark = (self._marks.get(dest_id) or {}).get("backup") or {}
        return digest is not None and mark.get("digest") != digest

    def _config_digest(self) -> Optional[str]:
        try:
            with open(self.state.store.path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            return None

    # ---------------------------------------------------------------- a round
    async def _run(self, dest_id: str, reasons: list[str]) -> None:
        try:
            await self.round(dest_id, reasons)
        finally:
            self._workers.pop(dest_id, None)

    async def round(self, dest_id: str, reasons: Optional[list[str]] = None) -> bool:
        """Send a destination what it has not got (every line, then the configuration
        backup); True when everything went. A failure is noted in its status (and tried
        again after the back-off)."""
        dest = self.destination(dest_id)
        if dest is None:
            return False
        st = self._st(dest_id)
        st.update(uploading=True, last_try=_now(), state="uploading")
        problem = unavailable(dest.protocol)
        if problem is not None:
            st.update(uploading=False, state="unavailable", error=str(problem))
            return False
        conn = open_destination(dest)
        try:
            await conn.connect()
            await self._pending(dest, conn)
            for key in self._lines_of(dest):
                await self._send_line(dest, conn, key)
            if dest.backups and self.settings.backup_secret:
                await self._send_backup(dest, conn)
        except asyncio.CancelledError:
            st.update(uploading=False, state="idle")
            raise
        except HostKeyUnknown as e:
            self._failed(dest, e, host_key=e)
            return False
        except UploadError as e:
            self._failed(dest, e)
            return False
        except Exception as e:
            self.state.log(f"history archive {dest.name}: {e!r}")
            self._failed(dest, UploadError(f"{type(e).__name__}: {e}"))
            return False
        finally:
            await conn.close()
            await self._save()
        st.update(uploading=False, state="ok", last_ok=_now(), error="", failures=0,
                  next_try=None, host_key=None)
        await self._save()
        return True

    def _failed(self, dest: Any, e: UploadError, host_key: Optional[HostKeyUnknown] = None) -> None:
        st = self._st(dest.id)
        failures = int(st.get("failures") or 0) + 1
        wait = HOST_KEY_RETRY_S if host_key is not None else backoff(failures)
        st.update(uploading=False, state="host-key" if host_key is not None else "failing",
                  error=str(e), failures=failures, next_try=_now() + wait,
                  host_key=({"key": host_key.key, "fingerprint": host_key.fingerprint,
                             "changed": type(host_key).__name__ == "HostKeyChanged"}
                            if host_key is not None else None))
        self.state.log(f"history archive {dest.name} ({describe(dest)}): {e} (failure "
                       f"{failures} in a row; tried again in {int(wait)} s)")
        if failures >= FAILING_AFTER or host_key is not None:
            notifier = getattr(self.state, "notifier", None)
            if notifier is not None:
                notifier.emit("archive_failing", dest.id, dest.name,
                              f"archive {dest.name} ({describe(dest)}): {e} ({failures} "
                              "failures in a row)")

    def _marks_of(self, dest_id: str) -> dict[str, Any]:
        m = self._marks.setdefault(dest_id, {})
        m.setdefault("lines", {})
        return m

    async def _pending(self, dest: Any, conn: Any) -> None:
        """The .sha256 files a round before could not send after their file."""
        m = self._marks_of(dest.id)
        pending = list(m.get("pending") or [])
        while pending:
            item = pending[0]
            await conn.put(item["data"].encode("utf-8"), item["path"])
            pending.pop(0)
            m["pending"] = pending
            await self._save()
        m.pop("pending", None)

    def _label(self, key: str) -> str:
        present = self.state.history.present()
        if key in present:
            return present[key][1]
        try:
            man = self.state.history.reader(key).manifest() or {}
        except Exception:
            man = {}
        return str(man.get("label") or key)

    def values(self, key: str, seq: int = 1, ext: str = "log") -> dict[str, Any]:
        """The template's fields of a line (see template.py)."""
        cfg = self.state.config
        kind, ident = history_key_kind(key) or ("", key)
        out: dict[str, Any] = {"node": node_label(cfg.admin_ui), "host": socket.gethostname(),
                               "line": self._label(key), "line_id": ident, "kind": kind,
                               "port": "", "tcp": "", "seq": seq, "ext": ext}
        if kind == "mapping" and (m := cfg.get_mapping(ident)) is not None:
            out["port"] = m.serial.port
            net = m.network
            out["tcp"] = net.remote_port if net.mode == "client" else net.port
        elif kind == "can" and (b := cfg.get_can_bus(ident)) is not None:
            out["port"] = getattr(b.adapter, "channel", "") or ""
        return out

    async def _free(self, conn: Any, path: str, ext: str) -> str:
        """`path`, or its -2, -3, ... name when it (or its .sha256) is taken."""
        candidate = path
        for n in range(2, template.SUFFIX_MAX + 2):
            if not await conn.exists(candidate) and not await conn.exists(candidate + ".sha256"):
                return candidate
            candidate = template.with_suffix(path, n, ext)
        raise UploadError(f"{path}: {template.SUFFIX_MAX} files of that name are there "
                          "already (add {time} or {seq} to the file name template)")

    async def _send_line(self, dest: Any, conn: Any, key: str) -> None:
        history = self.state.history
        kind = hx.line_kind(key)
        fmt = dest.can_format if kind == "can" else dest.format
        info = hx.FORMATS[fmt]
        raw = fmt == "raw"
        gz = dest.gzip and not raw
        ext = info.extension.lstrip(".") + (".gz" if gz else "")
        label = self._label(key)
        for _n in range(FILES_PER_ROUND):
            st_store = history.store(key)
            if st_store is not None:
                await asyncio.wrap_future(st_store.flush())
            reader = history.reader(key)
            m = self._marks_of(dest.id)
            mark = m["lines"].get(key)
            p = await asyncio.to_thread(_plan_of, reader, mark, raw)
            if p is None:
                return
            if p.missed is not None:
                # said once (log, count, GAP record); the next file says it too
                self._note_missed(dest, key, label, p.missed)
                prev = (mark or {}).get("missed")
                missed = [prev[0] if prev else p.missed[0], p.missed[1]]
                mark = m["lines"][key] = {**(mark or {}), "no": p.after, "missed": missed,
                                          "at": _now()}
                await self._save()
                p.missed = (missed[0], missed[1])
            elif mark and isinstance(mark.get("missed"), list):
                p.missed = (int(mark["missed"][0]), int(mark["missed"][1]))
            if p.upto <= p.after:   # (only what was missed: nothing to send)
                return
            head = await history.chain_head(key) or history.anchor(key)
            seq = int((mark or {}).get("seq") or 0) + 1
            made = await asyncio.to_thread(self._make, reader, key, label, fmt, gz, dest, p,
                                           head)
            try:
                if made.count == 0:   # (nothing an export shows: a snapshot alone)
                    m["lines"][key] = {**(mark or {}), "no": p.upto, "at": _now()}
                    await self._save()
                else:
                    values = self.values(key, seq, ext)
                    try:
                        path = template.render(dest.template, values, made.first_ts,
                                               made.last_ts)
                    except template.TemplateError as e:
                        raise UploadError(str(e)) from None
                    path = await self._free(conn, path, ext)
                    await conn.put(made.path, path)
                    m["lines"][key] = {"no": p.upto, "seq": seq, "at": _now()}
                    st = self._st(dest.id)
                    st["files"] = int(st.get("files") or 0) + 1
                    st["bytes"] = int(st.get("bytes") or 0) + made.size
                    st["last_file"] = path
                    await self._save()
                    side = self.sidecar(path, made, key, label, fmt, gz, p, head)
                    await self._put_sidecar(dest, conn, path + ".sha256", side)
            finally:
                try:
                    os.remove(made.path)
                except OSError:
                    pass
            if not p.more:
                return

    async def _put_sidecar(self, dest: Any, conn: Any, path: str, text: str) -> None:
        try:
            await conn.put(text.encode("utf-8"), path)
        except UploadError:
            m = self._marks_of(dest.id)
            m["pending"] = [*(m.get("pending") or []), {"path": path, "data": text}]
            await self._save()
            raise

    def _note_missed(self, dest: Any, key: str, label: str, missed: tuple[int, int]) -> None:
        n = missed[1] - missed[0] + 1
        st = self._st(dest.id)
        st["missed"] = int(st.get("missed") or 0) + n
        why = f"archive {dest.name}: dropped before it was sent"
        self.state.log(f"WARNING: history archive {dest.name}: {label} ({key}) dropped records "
                       f"{missed[0]}-{missed[1]} ({n}) before this destination got them")
        self.state.history.line(key).lost(n, "records", why)

    def _make(self, reader: Any, key: str, label: str, fmt: str, gz: bool, dest: Any,
              p: Plan, head: Optional[dict[str, Any]]) -> Made:
        """Blocking: the file of a plan, in data/history/.archive-tmp."""
        os.makedirs(self.tmp, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=self.tmp, prefix="up.")
        os.close(fd)
        try:
            if fmt == "raw" and p.seqs is not None:
                folder = os.path.join(self.folder, key)
                write_archive(folder, path, head=head, seqs=p.seqs)
                first_ts, last_ts, count = p.first_ts, p.last_ts, p.upto - p.after
            else:
                rng = _Range(reader, p.after, p.upto)
                enc = "utf-8"
                if key[:2] == "m-" and (m := self.state.config.get_mapping(key[2:])) is not None:
                    enc = getattr(getattr(m, "options", None), "console_encoding", "") or "utf-8"
                    if enc not in CONSOLE_ENCODINGS:
                        enc = "utf-8"
                node = node_label(self.state.config.admin_ui)
                with open(path, "wb") as out:
                    if fmt == "text" and p.missed is not None:
                        out.write(f"# NOT ARCHIVED: records {p.missed[0]}-{p.missed[1]} "
                                  f"({p.missed[1] - p.missed[0] + 1}) were dropped from the "
                                  "line's history before this destination got them\n"
                                  .encode("utf-8"))
                    for chunk in hx.iter_export(rng, fmt, key=key, label=label, encoding=enc,
                                                node=node):
                        out.write(chunk)
                first_ts, last_ts, count = rng.first_ts, rng.last_ts, rng.count
            if gz:
                gzipped = path + ".gz"
                gzip_file(path, gzipped)
                os.replace(gzipped, path)
            digest = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
            return Made(path, digest.hexdigest(), os.path.getsize(path), first_ts, last_ts,
                        count)
        except BaseException:
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    def sidecar(self, path: str, made: Made, key: str, label: str, fmt: str, gz: bool,
                p: Plan, head: Optional[dict[str, Any]]) -> str:
        """The <file>.sha256 text (see the module docstring)."""
        name = path.rsplit("/", 1)[-1]
        node = node_label(self.state.config.admin_ui)
        lines = [f"{made.sha256}  {name}",
                 f"# ser2netweb {__version__} traffic history of {label} ({key}) on {node}",
                 f"# records {p.after + 1}-{p.upto}: {hx.iso_utc(made.first_ts)} - "
                 f"{hx.iso_utc(made.last_ts)} ({made.count} events), format {fmt}"
                 + (", gzip" if gz else ""),
                 "# chain head: " + (anchor_text(head) if head else "none (the line does "
                                     "not record now)")]
        if p.missed is not None:
            lines.append(f"# not archived: records {p.missed[0]}-{p.missed[1]} "
                         f"({p.missed[1] - p.missed[0] + 1}) were dropped from the line's "
                         "history before this destination got them")
        return "\n".join(lines) + "\n"

    async def _send_backup(self, dest: Any, conn: Any) -> None:
        secret = self.settings.backup_secret
        data = await asyncio.to_thread(self._config_bytes)
        if data is None or not secret:
            return
        digest = hashlib.sha256(data).hexdigest()
        m = self._marks_of(dest.id)
        mark = m.get("backup") or {}
        if mark.get("digest") == digest:
            return
        if (problem := crypto.missing()) is not None:
            raise UploadError(f"the configuration backup can't be encrypted: {problem}")
        blob = await asyncio.to_thread(crypto.encrypt, data, secret)
        seq = int(mark.get("seq") or 0) + 1
        cfg = self.state.config
        values = {"node": node_label(cfg.admin_ui), "host": socket.gethostname(), "seq": seq,
                  "ext": crypto.EXTENSION}
        now_ns = time.time_ns()
        path = template.render(template.BACKUP_DEFAULT, values, now_ns, now_ns)
        path = await self._free(conn, path, crypto.EXTENSION)
        await conn.put(blob, path)
        m["backup"] = {"digest": digest, "seq": seq, "at": _now()}
        await self._save()
        side = (f"{hashlib.sha256(blob).hexdigest()}  {path.rsplit('/', 1)[-1]}\n"
                f"# ser2netweb {__version__} configuration backup of "
                f"{values['node']}, encrypted (AES-256-GCM, a key from the backup "
                "passphrase): ser2netweb backup decrypt <file>\n")
        await self._put_sidecar(dest, conn, path + ".sha256", side)

    def _config_bytes(self) -> Optional[bytes]:
        try:
            with open(self.state.store.path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    # ---------------------------------------------------------------- for the pages
    async def test(self, dest: Any) -> dict[str, Any]:
        """Test connection: {"ok", "detail", and for an SFTP server whose key is not the
        confirmed one: "host_key", "fingerprint", "changed"}. Nothing is written."""
        if (problem := unavailable(dest.protocol)) is not None:
            return {"ok": False, "detail": str(problem)}
        try:
            detail = await open_destination(dest).check()
        except HostKeyUnknown as e:
            return {"ok": False, "detail": str(e), "host_key": e.key,
                    "fingerprint": e.fingerprint,
                    "changed": type(e).__name__ == "HostKeyChanged"}
        except UploadError as e:
            return {"ok": False, "detail": str(e)}
        except Exception as e:
            return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
        return {"ok": True, "detail": detail}

    def preview(self, tmpl: str, key: str = "", fmt: str = "text", gz: bool = True,
                backup: bool = False) -> dict[str, Any]:
        """The name a file would get now (template.preview) for a line (the first one when
        none is named), or a configuration backup's."""
        now = time.time_ns()
        if backup:
            values = {"node": node_label(self.state.config.admin_ui),
                      "host": socket.gethostname(), "seq": 1, "ext": crypto.EXTENSION}
            return template.preview(template.BACKUP_DEFAULT, values, now, now)
        present = self.state.history.present()
        key = key if key in present else next(iter(present), "")
        info = hx.FORMATS.get(fmt) or hx.FORMATS["text"]
        ext = info.extension.lstrip(".") + (".gz" if gz and fmt != "raw" else "")
        if key:
            values = self.values(key, 1, ext)
        else:   # (no line yet: an example)
            values = {"node": node_label(self.state.config.admin_ui),
                      "host": socket.gethostname(), "line": "line", "line_id": "000000000000",
                      "kind": "mapping", "port": "ttyUSB0", "tcp": 4001, "seq": 1, "ext": ext}
        out = template.preview(tmpl, values, now - 3600 * 10**9, now)
        out["line"] = key
        return out


__all__ = ["ArchiveManager", "Plan", "plan", "unsent_bytes", "at_risk", "next_due",
           "backoff", "check_destination", "STATE_FILE", "TRIGGER", "FILE_SOURCE_MAX"]
