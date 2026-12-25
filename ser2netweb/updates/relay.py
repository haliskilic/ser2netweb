"""The cluster relay: a node whose update mode is download (or auto) and whose check found a
verified release keeps, beside its own staged file, the files of that release its cluster
peers need, and serves them to them; a node whose source is `peer <node>` takes the release
from there (check.py, stage.py), so machines without internet access, or that should not
each go to GitHub, update from a peer on the LAN.

    <data>/updates/relay/<version>/
        update-manifest.json, SHA256SUMS   as the release has them
        <name> ...                          the files the peers need, each kept only with
                                            the size and SHA-256 of the manifest
        relay.json   {"format": 1, "version", "source": {"kind", "where"},
                      "vouch": {"github": "attested" | "match" | "", "at": <epoch>},
                      "files": {"<name>": {"key", "sha256", "size"}}}

Which files (keep(), with what wanted() found): the manifest's file of every cluster peer
that answers /api/cluster/local with its "updates" - a mode other than off, the manifest key
of its file ("asset") and an installer kind that installs a release by itself
("installer") - and runs an older version. One version is kept (a newer one removes it), at
most RELAY_MAX_BYTES of files in all, and only a release from GitHub, a folder or a web
server (never one that came from another node). From GitHub, every file kept needs
GitHub's attestation, as the one staged for this node does (stage.py). The vouch says what
the relay checked: "attested" (GitHub's release: the manifest's attestation and every
kept file's), "match" (a folder's or web server's release that is the same as GitHub's),
"" (a release that was not compared with GitHub).

Peers ask with the cluster's peer authentication (ser2netweb/web/routes/cluster.py): GET
/api/cluster/update (offer()) and GET /api/cluster/update/file/<version>/<name>
(open_file()). A node with the source `peer <node>` asks through Peers: requests signed
with the cluster key, the answer about the release signed for its request (never the raw
key of a node up to 2.8.0, whose answer nothing vouches for); a file is kept only with the
manifest's size and SHA-256. Whether the manifest is trusted is check.py's to decide:
GitHub's of the same release when GitHub can be reached, else the relay's vouch. Root's
installer of the Linux binary trusts no relay at all (install/linux.py).

Blocking, but for wanted() and Peers' coroutines (Peers' methods are called off the event
loop); standard library only.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import concurrent.futures
import dataclasses
import hashlib
import os
import re
import stat
import time
import urllib.parse
from collections.abc import Iterable
from typing import Any, BinaryIO, Callable, Optional

from . import MANIFEST, SUMS
from . import stage as _stage
from .check import Found
from .install import KINDS, RELAY_DIR, read_json, remove, updates_dir, write_json
from .manifest import (MANIFEST_MAX_BYTES, NAME, SUMS_MAX_BYTES, Asset, Manifest,
                       ManifestError, check_sums, parse, parse_sums)
from .net import FetchError
from .version import newer

RELAY_FILE = "relay.json"
RELAY_MAX_BYTES = 1024 * 1024 * 1024   # the files kept for peers, in all
RELAY_EVERY_S = 900.0                  # how often the relay looks at its peers again
RELAY_ASKED_S = 60.0                   # ... and at most this often when a peer asks it
VOUCHES = ("attested", "match")
SOURCE_KINDS = ("github", "folder", "url")   # the sources a relayed release may come from
FILES_MAX = 32                         # names an offer may list
PEER_TIMEOUT_S = 5.0                   # a peer's answer about its release
ID_SHOWN = 8                           # the characters of a node's id Settings shows
OFFER_PATH = "/api/cluster/update"
FILE_PATH = "/api/cluster/update/file"
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class RelayError(Exception):
    """Why the files of a release are not relayed (English, one line)."""


class Stopped(Exception):
    """A pass of the relay ended because ser2netweb stops."""


def relay_root(data_dir: str) -> str:
    return os.path.join(updates_dir(data_dir), RELAY_DIR)


def relay_dir(data_dir: str, version: str) -> str:
    """<data>/updates/relay/<version> (ValueError for anything but a release X.Y.Z)."""
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError(f"{version!r} is not a release version X.Y.Z")
    return os.path.join(relay_root(data_dir), version)


def _versions(data_dir: str) -> list[str]:
    """The release versions in <data>/updates/relay, the newest first."""
    try:
        names = os.listdir(relay_root(data_dir))
    except OSError:
        return []
    return sorted((n for n in names if _VERSION.fullmatch(n)),
                  key=lambda v: tuple(int(p) for p in v.split(".")), reverse=True)


def remove_all(data_dir: str, keep: str = "") -> None:
    """Remove what is relayed but the version `keep` (and anything else in the folder)."""
    root = relay_root(data_dir)
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if name != keep:
            _stage._remove_folder(os.path.join(root, name))


def drop(data_dir: str, version: str) -> None:
    """Stop relaying `version` (its files go)."""
    try:
        _stage._remove_folder(relay_dir(data_dir, version))
    except ValueError:
        pass


def vouch_of(kind: str, verification: dict[str, Any]) -> str:
    """What a relay vouches for a release from a source of `kind` that its check verified
    as `verification` says (check.py's)."""
    if kind == "github" and verification.get("attestation") == "ok":
        return "attested"
    if kind in ("folder", "url") and verification.get("github") == "match":
        return "match"
    return ""


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def valid_relay(data: Optional[dict[str, Any]], version: str) -> Optional[dict[str, Any]]:
    """A relay.json of `version` that says what one must (else None)."""
    if not isinstance(data, dict) or data.get("version") != version:
        return None
    vouch, source, files = data.get("vouch"), data.get("source"), data.get("files")
    if (not isinstance(vouch, dict) or vouch.get("github") not in (*VOUCHES, "")
            or not _number(vouch.get("at")) or not isinstance(source, dict)
            or source.get("kind") not in SOURCE_KINDS
            or not isinstance(source.get("where"), str) or not isinstance(files, dict)):
        return None
    for name, f in files.items():
        if (not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(f, dict)
                or not isinstance(f.get("key"), str) or not _KEY.fullmatch(f["key"])
                or not isinstance(f.get("sha256"), str) or not _SHA256.fullmatch(f["sha256"])
                or not isinstance(f.get("size"), int) or isinstance(f.get("size"), bool)):
            return None
    return data


def _read(path: str, max_bytes: int) -> bytes:
    """A small file whole, not through a link. Raises OSError."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:   # (checked before fdopen, which refuses a folder: the descriptor is closed then)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{os.path.basename(path)} is not a regular file")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise OSError(f"{os.path.basename(path)} is larger than {max_bytes} bytes")
    return data


def _there(path: str, size: int) -> bool:
    """Whether `path` is a regular file (not a link) of `size` bytes."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == size


@dataclasses.dataclass
class Kept:
    """The release a node relays: its relay.json, the manifest and SHA256SUMS (parsed and
    as they are), and the files that are there ({name: {"key", "sha256", "size"}}, each
    the manifest's)."""
    relay: dict[str, Any]
    manifest: Manifest
    raw_manifest: bytes
    raw_sums: bytes
    files: dict[str, dict[str, Any]]

    @property
    def version(self) -> str:
        return self.manifest.version


def kept(data_dir: str) -> Optional[Kept]:
    """What this node relays (the newest version kept), else None."""
    for version in _versions(data_dir):
        folder = relay_dir(data_dir, version)
        relay = valid_relay(read_json(os.path.join(folder, RELAY_FILE)), version)
        if relay is None:
            continue
        try:
            raw_manifest = _read(os.path.join(folder, MANIFEST), MANIFEST_MAX_BYTES)
            raw_sums = _read(os.path.join(folder, SUMS), SUMS_MAX_BYTES)
            manifest = parse(raw_manifest)
            sums = parse_sums(raw_sums)
        except (OSError, ManifestError):
            continue
        if manifest.version != version or check_sums(manifest, sums):
            continue
        listed = manifest.files()
        files = {name: f for name, f in relay["files"].items()
                 if listed.get(name) == (f["sha256"], f["size"])
                 and _there(os.path.join(folder, name), f["size"])}
        return Kept(relay, manifest, raw_manifest, raw_sums, files)
    return None


def nothing() -> dict[str, Any]:
    """What GET /api/cluster/update answers when nothing is relayed."""
    return {"version": "", "manifest": "", "sums": "", "files": [],
            "vouch": {"github": "", "at": 0}}


def offer(data_dir: str) -> dict[str, Any]:
    """What GET /api/cluster/update answers: {"version", "manifest", "sums" (base64 of the
    files' bytes), "files": [the names a peer can fetch], "vouch": {"github", "at"}};
    nothing() when nothing is relayed."""
    k = kept(data_dir)
    if k is None:
        return nothing()
    vouch = k.relay["vouch"]
    return {"version": k.version, "manifest": base64.b64encode(k.raw_manifest).decode("ascii"),
            "sums": base64.b64encode(k.raw_sums).decode("ascii"), "files": sorted(k.files),
            "vouch": {"github": vouch["github"], "at": vouch["at"]}}


def open_file(data_dir: str, version: str, name: str) -> Optional[tuple[BinaryIO, int]]:
    """A relayed file opened for reading, with its size: only of the version relayed and
    a name its manifest lists, the file there with that size; else None."""
    if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(version, str) \
            or not _VERSION.fullmatch(version):
        return None
    k = kept(data_dir)
    if k is None or k.version != version or name not in k.files:
        return None
    size = k.files[name]["size"]
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(os.path.join(relay_dir(data_dir, version), name), flags)
    except OSError:
        return None
    try:   # (checked before fdopen, which refuses a folder: the descriptor is closed then)
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode) and st.st_size == size:
            return os.fdopen(fd, "rb"), size
    except OSError:
        pass
    os.close(fd)
    return None


def chunks(fh: BinaryIO, size: int) -> Iterable[bytes]:
    """The bytes of an opened relayed file, at most `size` of them; closes it at the end."""
    try:
        left = size
        while left > 0:
            chunk = fh.read(min(_CHUNK, left))
            if not chunk:
                break
            left -= len(chunk)
            yield chunk
    finally:
        fh.close()


def keep(data_dir: str, source: Any, found: Found, verification: dict[str, Any],
         wanted: Iterable[str], cache: Any, *, at: Optional[float] = None,
         local: Optional[dict[str, str]] = None, api: Optional[str] = None,
         site: Optional[str] = None, say: Callable[[str], None] = lambda _line: None,
         skip: Optional[set[str]] = None,
         stop: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
    """Relay the release `found` from `source` (an UpdateSource of SOURCE_KINDS), verified
    as `verification` says (the check's), with the files of the manifest keys `wanted`;
    any other version relayed goes. `cache`: the check's (GitHub's attestations, updated
    in place); `at`: when the release was verified (the vouch's time, now by default);
    `local`: {name: path} of files here already (this node's staged one), copied instead
    of fetched - checked as a download is. A file that can't be had now (the source, its
    attestation, the room for it) is left out, said, and tried again at the next call -
    but for one whose attestation GitHub refuses: its name goes into `skip`, whose names
    are not tried again. `stop()`: asked before each file and while one is fetched; true
    ends the pass at once (Stopped: the next pass begins again). Returns the relay.json
    written. Raises RelayError (nothing changed), OSError, Stopped."""

    def go_on(_done: int = 0) -> None:
        if stop is not None and stop():
            raise Stopped()
    skip = set() if skip is None else skip
    m = found.manifest
    if source.kind not in SOURCE_KINDS:
        raise RelayError(f"a release from a source of the kind {source.kind} is not relayed")
    if check_sums(m, found.sums):
        raise RelayError(f"the manifest of {m.version} and its SHA256SUMS do not agree")
    now = time.time()
    if source.kind == "github" and verification.get("attestation") != "ok":
        try:
            _stage._attested(cache, m.sha256, MANIFEST, m.tag, api, now)
        except _stage.StageError as e:
            raise RelayError(str(e)) from None
        verification = dict(verification, attestation="ok")
    vouch = vouch_of(source.kind, verification)
    folder = relay_dir(data_dir, m.version)
    remove_all(data_dir, keep=m.version)
    if os.path.islink(folder):
        os.remove(folder)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    before = valid_relay(read_json(os.path.join(folder, RELAY_FILE)), m.version) or {}
    listed = m.files()
    files = {name: f for name, f in (before.get("files") or {}).items()
             if listed.get(name) == (f["sha256"], f["size"])
             and _there(os.path.join(folder, name), f["size"])}
    total = sum(f["size"] for f in files.values())
    for key in sorted(set(wanted)):
        go_on()
        asset = m.asset(key)
        if asset is None:
            say(f"ser2netweb {m.version} has no file {key}: nothing to relay for it")
            continue
        if asset.name in files or asset.name in skip:
            continue
        if total + asset.size > RELAY_MAX_BYTES:
            say(f"{asset.name} is not relayed: the files relayed would be more than "
                f"{RELAY_MAX_BYTES} bytes")
            continue
        free = _stage._free(folder)
        if free is not None and free < asset.size + _stage.SPACE_MARGIN:
            say(f"{asset.name} is not relayed: too little free disk space")
            continue
        try:
            _fetch(source, m, asset, os.path.join(folder, asset.name), cache, now,
                   (local or {}).get(asset.name), api, site, go_on)
        except _stage.StageError as e:
            if e.code == "unattested" and not e.retry:
                skip.add(asset.name)
                say(f"{asset.name} is not relayed: {e}")
            else:
                say(f"{asset.name} is not relayed now: {e}")
            continue
        files[asset.name] = {"key": asset.key, "sha256": asset.sha256, "size": asset.size}
        total += asset.size
        say(f"ser2netweb {m.version}: {asset.name} is kept for other cluster nodes")
    for name in os.listdir(folder):   # (a file of a download that was cut off)
        if name not in files and name not in (MANIFEST, SUMS, RELAY_FILE):
            _stage._remove_folder(os.path.join(folder, name))
    _stage._write(os.path.join(folder, MANIFEST), found.raw_manifest)
    _stage._write(os.path.join(folder, SUMS), found.raw_sums)
    relay = {"version": m.version, "source": {"kind": source.kind, "where": source.where()},
             "vouch": {"github": vouch, "at": now if at is None else at}, "files": files}
    write_json(os.path.join(folder, RELAY_FILE), relay)
    return relay


def _fetch(source: Any, m: Manifest, asset: Asset, dest: str, cache: Any, now: float,
           local: Optional[str], api: Optional[str], site: Optional[str],
           progress: Optional[Callable[[int], None]] = None) -> None:
    """One file of the release at `dest`: from GitHub only with its attestation. Raises
    StageError, and what `progress` (called with the bytes so far) raises."""
    if source.kind == "github":
        _stage._attested(cache, asset.sha256, asset.name, m.tag, api, now)
    remove(dest)
    if local:
        try:
            _stage._copy(local, dest, asset, progress)
            return
        except OSError:
            pass   # (not the file it should be: fetched from the source instead)
    _stage._fetch(source, m.tag, asset, dest, site, progress)


# ---- the peers a relay keeps files for ----
async def wanted(cluster: Any, version: str) -> dict[str, list[str]]:
    """The manifest keys of the files the cluster's peers need for `version`: {key:
    [the nodes' names]} of each peer that answers (/api/cluster/local, 3.3.0+) with a
    mode other than off, its file's key, an installer that installs a release by itself
    and a version older than `version`."""
    targets = cluster.all_targets()
    if not targets:
        return {}
    answers = await asyncio.gather(*[cluster.fetch_peer(t) for t in targets],
                                   return_exceptions=True)
    out: dict[str, list[str]] = {}
    for target, data in zip(targets, answers, strict=True):
        if not isinstance(data, dict):
            continue
        u = data.get("updates")
        if not isinstance(u, dict) or u.get("mode") in (None, "off"):
            continue
        key, kind = u.get("asset"), u.get("installer")
        if not isinstance(key, str) or not _KEY.fullmatch(key) or kind not in KINDS \
                or not newer(version, data.get("version")):
            continue
        name = data.get("name") if isinstance(data.get("name"), str) else ""
        out.setdefault(key, []).append((name or str(target.get("ip", "?")))[:64])
    return out


# ---- a node whose source is `peer <node>` ----
def _decoded(value: Any, max_bytes: int, what: str) -> bytes:
    if not isinstance(value, str) or len(value) > (max_bytes * 4) // 3 + 4:
        raise FetchError(f"its answer has no {what} that can be read")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, binascii.Error):
        raise FetchError(f"its answer has no {what} that can be read") from None


def read_offer(data: Any) -> dict[str, Any]:
    """A relay's answer to GET /api/cluster/update, checked: {"version" ("" for none),
    "manifest", "sums" (bytes), "files" [names], "vouch": {"github", "at"}}. Raises
    FetchError."""
    if not isinstance(data, dict):
        raise FetchError("its answer is not a cluster node's")
    version = data.get("version")
    if version == "":
        return {"version": "", "manifest": b"", "sums": b"", "files": [],
                "vouch": {"github": "", "at": 0}}
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise FetchError("its answer names no release version")
    files = data.get("files")
    if not isinstance(files, list) or len(files) > FILES_MAX or not all(
            isinstance(n, str) and NAME.fullmatch(n) for n in files):
        raise FetchError("its answer has no list of files that can be read")
    vouch: dict[str, Any] = data["vouch"] if isinstance(data.get("vouch"), dict) else {}
    github = vouch.get("github")
    return {"version": version,
            "manifest": _decoded(data.get("manifest"), MANIFEST_MAX_BYTES, MANIFEST),
            "sums": _decoded(data.get("sums"), SUMS_MAX_BYTES, SUMS), "files": list(files),
            "vouch": {"github": github if github in VOUCHES else "",
                      "at": vouch.get("at") if _number(vouch.get("at")) else 0}}


class Peers:
    """The cluster nodes `peer <node>` sources name, asked through this node's cluster
    (ClusterDiscovery `cluster`, whose coroutines run on the event loop `loop`). Its
    methods block: call them off that loop (the check's and the download's thread)."""

    def __init__(self, cluster: Any, loop: asyncio.AbstractEventLoop,
                 timeout: float = PEER_TIMEOUT_S) -> None:
        self.cluster = cluster
        self.loop = loop
        self.timeout = timeout

    def _call(self, coro: Any, timeout: Optional[float]) -> Any:
        """Run `coro` on the loop and wait for it (FetchError when it takes longer than
        `timeout`, or the loop stops)."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                return fut.result(1.0)
            except concurrent.futures.TimeoutError:
                if fut.done():   # (it ended meanwhile, or with a TimeoutError of its own:
                    return fut.result()   # the same class since Python 3.11)
                if not self.loop.is_running() or (end is not None and time.monotonic() > end):
                    fut.cancel()
                    raise FetchError("no answer in time") from None

    async def _find(self, node: str) -> dict[str, Any]:
        """The fetch target of the node `node` names: its id, the start of its id that
        Settings -> LAN cluster shows (ID_SHOWN characters or more), or its name. Raises
        FetchError."""
        if not self.cluster.cluster.active:
            raise FetchError("the LAN cluster is off on this node (Settings → LAN cluster)")
        targets = self.cluster.all_targets()
        answers = await asyncio.gather(*[self.cluster.fetch_peer(t, timeout=self.timeout)
                                         for t in targets], return_exceptions=True)
        started, named = [], []
        for target, data in zip(targets, answers, strict=True):
            data = data if isinstance(data, dict) else {}
            ids = [i for i in (data.get("id"), target.get("id")) if isinstance(i, str) and i]
            if node in ids:
                return target
            if len(node) >= ID_SHOWN and any(i.startswith(node) for i in ids):
                started.append(target)
            name = data.get("name") or target.get("name")
            if isinstance(name, str) and name.casefold() == node.casefold():
                named.append(target)
        for found in (started, named):
            if len(found) == 1:
                return found[0]
            if found:
                raise FetchError(f"several cluster nodes answer to {node}: name it by its "
                                 "whole ID")
        raise FetchError(f"no cluster node with the ID or name {node} answers")

    def info(self, node: str) -> dict[str, Any]:
        """What the node `node` relays (read_offer()). Raises FetchError."""
        async def ask() -> Optional[dict[str, Any]]:
            target = await self._find(node)
            return await self.cluster.get_peer(target, OFFER_PATH, timeout=self.timeout,
                                               signed=True)
        data = self._call(ask(), self.timeout * 6)
        if data is None:
            raise FetchError("no signed answer about its release (a node running 3.3.0 or "
                             "newer, with this cluster key?)")
        return read_offer(data)

    def download(self, node: str, version: str, asset: Asset, dest: str,
                 progress: Optional[Callable[[int], None]] = None) -> None:
        """The file `asset` of `version` from the node `node`, at `dest` when it is
        exactly the manifest's size with its SHA-256: written to <dest>.part first, renamed
        only then (else removed). Raises FetchError, OSError, and what progress raises."""
        path = (f"{FILE_PATH}/{urllib.parse.quote(version, safe='')}/"
                f"{urllib.parse.quote(asset.name, safe='')}")
        part = dest + ".part"
        remove(part)
        h, got = hashlib.sha256(), 0
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                def write(chunk: bytes) -> None:
                    nonlocal got
                    got += len(chunk)
                    if got > asset.size:
                        raise OSError(f"larger than the {asset.size} bytes the manifest says")
                    h.update(chunk)
                    fh.write(chunk)
                    if progress is not None:
                        progress(got)

                async def fetch() -> int:
                    target = await self._find(node)
                    return int(await self.cluster.download_peer(target, path, write,
                                                                asset.size))
                status = self._call(fetch(), None)
                fh.flush()
                os.fsync(fh.fileno())
            if status != 200:
                raise FetchError(f"HTTP {status}" if status else "no answer")
            if got != asset.size:
                raise FetchError(f"{got} bytes, the manifest says {asset.size}")
            if h.hexdigest() != asset.sha256:
                raise FetchError(f"SHA-256 {h.hexdigest()}, the manifest says {asset.sha256}")
            os.replace(part, dest)
        except BaseException:
            remove(part)
            raise
