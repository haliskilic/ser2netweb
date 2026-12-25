"""Staging a release: this installation's file of the release the update check found,
downloaded and verified, in <data>/updates/staged/<version>/:

    update-manifest.json, SHA256SUMS   as the source had them
    <the file's name>                  this installation's file (the manifest names it)
    staged.json                        what was verified, and how

stage() asks the sources again (check.run_check: the first that answers wins, with every
check a check makes), so what is installed is what the source has now, and takes the file
from the source that answered: GitHub's release download, a copy from a folder, a download
from a web server. The file is written to <name>.part and gets its name only with the size
and the SHA-256 of the manifest. On top of the check:

  github       the attestations of the manifest and of this installation's file must both
               name release.yml at the release's tag. One that is missing or names
               something else refuses the release; one that can't be asked now (the API out
               of reach, its rate limit) means "try again later", never "fine".
  folder, url  what the check decides: the same files as GitHub's release ("available"), or,
               GitHub out of reach, "unverified": staged, and installed only once an admin
               approved that version (approve()). With require_github_match off they are
               trusted as configured.
  peer         likewise, the file downloaded from that cluster node (relay.Peers); GitHub out
               of reach, the node's vouch makes it "available" (check.py).

Never staged: the version that runs, an older one, a pre-release, a release whose files
don't agree, one whose min_from is newer than the version that runs. One staged release is
kept: staging another removes it. Blocking (run it off the event loop); standard library
only.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import time
from typing import Any, Callable, Optional

from .. import i18n
from . import MANIFEST, SUMS, check, github
from .install import (FORMAT, STAGED_DIR, STAGED_FILE, InstallError, read_json, remove,
                      staged_dir, updates_dir, write_json)
from .manifest import NAME, Asset
from .net import FetchError, download, file_address
from .version import classify, newer
from .version import parse as parse_version

AVAILABLE, UNVERIFIED = "available", "unverified"
SPACE_MARGIN = 64 * 1024 * 1024   # free disk space that must be left after the download
_CHUNK = 1 << 20
_SHA256 = "0123456789abcdef"


class StageError(Exception):
    """Why a release could not be staged (English, one line). `code`:
      current     the sources have nothing newer, or another version than the one asked for
      failed      no source answered
      rejected    the release's files don't agree: it is never installed
      unattested  GitHub's attestation is missing or names something else; with `retry`:
                  it could not be asked now
      unsuitable  the release has no file for this installation, or does not update from
                  this version by itself
      unverified  it could not be verified completely and no admin approved it (the
                  callers': stage() itself stages such a release)
      space       too little free disk space
      io          the file could not be fetched or written
    `result`: what the check that came first found (None: the sources were not asked)."""

    def __init__(self, code: str, text: str, retry: bool = False) -> None:
        super().__init__(text)
        self.code = code
        self.retry = retry
        self.result: Optional[dict[str, Any]] = None


def _problems(result: dict[str, Any]) -> str:
    """A check's problems in words (English), and why each source that failed did."""
    with i18n.english():
        texts = [check.problem_text(p["code"], p["args"]) for p in result.get("problems") or []]
    texts += [f"{e.get('kind')}: {e.get('error')}" for e in result.get("sources") or []
              if e.get("state") == "failed" and e.get("error")]
    return " ".join(dict.fromkeys(texts))


def _sha256_of(path: str) -> tuple[str, int]:
    """(SHA-256, size) of a regular file, not through a link. Raises OSError."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    h, size = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(f"{os.path.basename(path)} is not a regular file")
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _is(path: str, asset: dict[str, Any]) -> bool:
    """Whether `path` is the file `asset` describes (its size and SHA-256)."""
    try:
        return _sha256_of(path) == (asset["sha256"], asset["size"])
    except OSError:
        return False


def _write(path: str, data: bytes) -> None:
    """Write a small file whole: a new temporary file, renamed over it."""
    tmp = path + ".tmp"
    remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        remove(tmp)
        raise


def _copy(src: str, dest: str, asset: Asset,
          progress: Optional[Callable[[int], None]]) -> None:
    """Copy a folder's file to `dest` when it has the manifest's size and SHA-256: written
    to <dest>.part first, as a download is. Raises OSError."""
    part = dest + ".part"
    remove(part)
    h, got = hashlib.sha256(), 0
    try:
        with open(src, "rb") as fin:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as fout:
                while chunk := fin.read(_CHUNK):
                    got += len(chunk)
                    if got > asset.size:
                        raise OSError(f"larger than the {asset.size} bytes the manifest says")
                    h.update(chunk)
                    fout.write(chunk)
                    if progress is not None:
                        progress(got)
                fout.flush()
                os.fsync(fout.fileno())
        if got != asset.size:
            raise OSError(f"{got} bytes, the manifest says {asset.size}")
        if h.hexdigest() != asset.sha256:
            raise OSError(f"SHA-256 {h.hexdigest()}, the manifest says {asset.sha256}")
        os.replace(part, dest)
    except BaseException:
        remove(part)
        raise


def _free(folder: str) -> Optional[int]:
    """The free bytes of the disk `folder` is on, None when that can't be read."""
    try:
        return shutil.disk_usage(folder).free
    except (OSError, ValueError):
        return None


def _folders(data_dir: str) -> list[str]:
    """The names in <data>/updates/staged, in the order of their versions (3.9.1 before
    3.10.0), what is no version first."""
    def order(name: str) -> tuple:
        v = parse_version(name)
        return (1, v.key(), name) if v is not None else (0, (), name)
    try:
        return sorted(os.listdir(os.path.join(updates_dir(data_dir), STAGED_DIR)), key=order)
    except OSError:
        return []


def _remove_folder(path: str) -> None:
    """Remove a staged folder with what is in it (a link in its place: the link)."""
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            os.remove(path)
        else:
            shutil.rmtree(path)
    except OSError:
        pass


def remove_staged(data_dir: str, keep: str = "") -> None:
    """Remove every staged release but the version `keep`."""
    base = os.path.join(updates_dir(data_dir), STAGED_DIR)
    for name in _folders(data_dir):
        if name != keep:
            _remove_folder(os.path.join(base, name))


def valid_staged(data: Optional[dict[str, Any]], version: str = "") -> Optional[dict[str, Any]]:
    """A staged.json that says what one must (else None), of `version` when given."""
    if not isinstance(data, dict):
        return None
    asset, source = data.get("asset"), data.get("source")
    if (not isinstance(data.get("version"), str) or (version and data["version"] != version)
            or data.get("state") not in (AVAILABLE, UNVERIFIED)
            or not isinstance(asset, dict) or not isinstance(source, dict)
            or not all(isinstance(asset.get(k), str) for k in ("key", "name", "sha256"))
            or not NAME.fullmatch(asset["name"])
            or len(asset["sha256"]) != 64 or set(asset["sha256"]) - set(_SHA256)
            or not isinstance(asset.get("size"), int) or isinstance(asset.get("size"), bool)
            or not isinstance(source.get("kind"), str)
            or not isinstance(data.get("approved_by", ""), str)):
        return None
    return data


def read_staged(data_dir: str) -> Optional[dict[str, Any]]:
    """The staged release of this data folder: its staged.json, when the file it names is
    there with its size (the SHA-256 is checked when it is installed); None without one."""
    for name in reversed(_folders(data_dir)):
        try:
            folder = staged_dir(data_dir, name)
        except InstallError:
            continue
        data = valid_staged(read_json(os.path.join(folder, STAGED_FILE)), name)
        if data is None:
            continue
        try:
            st = os.lstat(os.path.join(folder, data["asset"]["name"]))
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size == data["asset"]["size"]:
            return data
    return None


def staged_file(data_dir: str, staged: dict[str, Any]) -> str:
    """The path of the staged release's file."""
    return os.path.join(staged_dir(data_dir, staged["version"]), staged["asset"]["name"])


def verify_staged(data_dir: str, staged: dict[str, Any]) -> None:
    """StageError unless the staged file is still the one staged.json describes."""
    if not _is(staged_file(data_dir, staged), staged["asset"]):
        raise StageError("io", f"the staged file {staged['asset']['name']} is not the one "
                               "that was verified (its size or SHA-256 differs)")


def approve(data_dir: str, staged: dict[str, Any], by: str) -> dict[str, Any]:
    """Note in staged.json that `by` approved installing this unverified release. Returns
    the new staged.json. Raises OSError."""
    staged = dict(staged, approved_by=by)
    write_json(os.path.join(staged_dir(data_dir, staged["version"]), STAGED_FILE), staged)
    return staged


def _attested(cache: check.Cache, sha256: str, name: str, tag: str, api: Optional[str],
              now: float) -> None:
    """StageError unless GitHub attests that release.yml built the file with `sha256` for
    `tag` (cached once it did)."""
    if cache.attested.get(sha256) == "ok":
        return
    if cache.retry_at > now:
        when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(cache.retry_at))
        raise StageError("unattested", f"GitHub's limit of requests from this address is "
                         f"reached, so the attestation of {name} can't be asked before "
                         f"{when} UTC: try again then", retry=True)
    found = github.attestation(sha256, tag, api=api)
    if found.retry_at:
        cache.retry_at = found.retry_at
    if found.state == "ok":
        cache.attested[sha256] = "ok"
        return
    if found.state == "unknown":
        raise StageError("unattested", f"GitHub's attestation of {name} could not be asked "
                         f"({found.detail}): try again later", retry=True)
    why = {"missing": "GitHub has none", "other": f"it names {found.detail}",
           "listed": "its bundle could not be read"}.get(found.state, found.state)
    raise StageError("unattested", f"no attestation that {github.WORKFLOW} built {name} for "
                     f"{tag} ({why}): it is not installed")


def _of(progress: Optional[Callable[[int, int], None]],
        total: int) -> Optional[Callable[[int], None]]:
    """`progress(done, total)` as a download reports it: the bytes so far."""
    if progress is None:
        return None
    report = progress

    def done(got: int) -> None:
        report(got, total)
    return done


def _fetch(source: Any, tag: str, asset: Asset, dest: str, site: Optional[str],
           progress: Optional[Callable[[int], None]], peers: Any = None) -> None:
    """This installation's file from the source that answered, at `dest` (a cluster node's
    through `peers`, relay.Peers). Raises StageError."""
    try:
        if source.kind == "peer":
            if peers is None:
                raise StageError("io", f"the cluster node {source.node} is asked by the "
                                       "running ser2netweb only")
            peers.download(source.node, tag.removeprefix("v"), asset, dest, progress)
        elif source.kind == "github":
            download(github.file_url(tag, asset.name, site), dest, size=asset.size,
                     sha256=asset.sha256, progress=progress)
        elif source.kind == "url":
            download(file_address(source.url, asset.name), dest, size=asset.size,
                     sha256=asset.sha256, progress=progress)
        elif source.kind == "folder":
            _copy(os.path.join(source.path, asset.name), dest, asset, progress)
        else:
            raise StageError("io", f"a source of the kind {source.kind} has no file to take")
    except FetchError as e:
        raise StageError("io", f"{asset.name} could not be downloaded: {e}") from None
    except OSError as e:
        how = "copied" if source.kind == "folder" else "downloaded"
        raise StageError("io", f"{asset.name} could not be {how}: {e.strerror or e}") from None


def stage(data_dir: str, settings: Any, current: str, asset_key: Optional[str],
          cache: check.Cache, *, version: Optional[str] = None, api: Optional[str] = None,
          site: Optional[str] = None, progress: Optional[Callable[[int, int], None]] = None,
          say: Optional[Callable[[str], None]] = None, peers: Any = None,
          checked: Optional[Callable[[dict[str, Any]], None]] = None
          ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Stage the release the sources of `settings` (UpdateSettings) have for an
    installation that runs `current` and needs the manifest's file `asset_key`; with
    `version`, only that version. `cache` is the check's (updated in place); `api` /
    `site`: GitHub's addresses (tests); `progress(done, total)`: bytes of the file so far;
    `say(line)`: what is being done (the log); `peers`: how cluster nodes are asked
    (relay.Peers; None: a `peer` source is not); `checked(result)`: called once everything
    was asked (`cache` changes no more), before the file is fetched. Returns (the staged.json written, the
    check's result it was decided from). Raises StageError; the caller holds
    install.locked()."""
    kept: dict[str, Any] = {}
    result = check.run_check(settings, current, asset_key, cache, api=api, site=site, keep=kept,
                             peers=peers)
    try:
        staged = _stage(data_dir, current, asset_key, cache, result, kept.get("source"),
                        kept.get("found"), version, api, site, progress,
                        say or (lambda _line: None), peers, checked)
    except StageError as e:
        e.result = result
        raise
    return staged, result


def _stage(data_dir: str, current: str, asset_key: Optional[str], cache: check.Cache,
           result: dict[str, Any], source: Any, found: Optional[check.Found],
           version: Optional[str], api: Optional[str], site: Optional[str],
           progress: Optional[Callable[[int, int], None]],
           say: Callable[[str], None], peers: Any = None,
           checked: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
    """stage(), once the sources were asked: `result` is what the check found, `source`
    the one that answered and `found` what it has."""
    state = result.get("state")
    said = _problems(result)
    if state == "failed" or source is None:
        raise StageError("failed", "no update source answered" + (f": {said}" if said else ""))
    if found is None or state == "current":
        raise StageError("current", "the update sources have no newer release than "
                         f"{current}" + (f": {said}" if said else ""))
    m = found.manifest
    where = f"{source.kind} {source.where()}".strip()
    if state == "rejected":
        remove_staged(data_dir)   # (what was staged of it before is not to be installed)
        raise StageError("rejected", f"ser2netweb {m.version} from {where} is refused: "
                         f"{said or 'its files do not agree'}")
    if state not in (AVAILABLE, UNVERIFIED) or classify(current, m.version) is None:
        raise StageError("current", f"ser2netweb {m.version} is no update for {current}")
    if version and m.version != version:
        raise StageError("current", f"the update sources have ser2netweb {m.version}, not "
                         f"{version}")
    if m.min_from and newer(m.min_from, current):
        raise StageError("unsuitable", f"ser2netweb {m.version} updates by itself only from "
                         f"{m.min_from} or newer: update this installation by hand")
    asset = m.asset(asset_key) if asset_key else None
    if asset is None:
        raise StageError("unsuitable", f"ser2netweb {m.version} has no file for this "
                         f"installation ({asset_key or 'no file fits it'})")
    verification = dict(result.get("verification") or {})
    now = time.time()
    if source.kind == "github":
        # an installation from GitHub: both attestations, or nothing is installed
        if verification.get("attestation") != "ok":
            _attested(cache, m.sha256, MANIFEST, m.tag, api, now)
            verification["attestation"] = "ok"
        _attested(cache, asset.sha256, asset.name, m.tag, api, now)
        verification["file_attestation"] = "ok"
        state = AVAILABLE
    try:
        folder = staged_dir(data_dir, m.version)
    except InstallError as e:
        raise StageError("current", str(e)) from None
    if checked is not None:
        checked(result)
    wanted = {"key": asset.key, "name": asset.name, "sha256": asset.sha256, "size": asset.size}
    path = os.path.join(folder, asset.name)
    try:
        remove_staged(data_dir, keep=m.version)
        if os.path.islink(folder):
            os.remove(folder)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if _is(path, wanted):
            say(f"ser2netweb {m.version}: {asset.name} is there already, verified again")
        else:
            free = _free(folder)
            if free is not None and free < asset.size + SPACE_MARGIN:
                raise StageError("space", f"too little free disk space for {asset.name}: "
                                 f"{asset.size + SPACE_MARGIN} bytes are needed, "
                                 f"{free} are free")
            say(f"ser2netweb {m.version}: fetching {asset.name} ({asset.size} bytes) from "
                f"{source.kind}")
            remove(path)
            _fetch(source, m.tag, asset, path, site, _of(progress, asset.size), peers)
        _write(os.path.join(folder, MANIFEST), found.raw_manifest)
        _write(os.path.join(folder, SUMS), found.raw_sums)
        staged = {"version": m.version, "asset": wanted,
                  "source": {"kind": source.kind, "where": source.where()},
                  "verification": verification, "state": state, "approved_by": "",
                  "staged_at": now}
        write_json(os.path.join(folder, STAGED_FILE), staged)
    except StageError:
        raise
    except OSError as e:
        raise StageError("io", f"ser2netweb {m.version} could not be kept in the data "
                         f"folder: {e.strerror or e}") from None
    if progress:
        progress(asset.size, asset.size)
    say(f"ser2netweb {m.version}: staged ({state}; "
        + ", ".join(f"{k} {v}" for k, v in sorted(verification.items())) + ")")
    return {**staged, "format": FORMAT}
