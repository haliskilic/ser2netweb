"""The Linux binary under systemd, and one run by hand: installing a staged release
(ser2netweb/updates/install/__init__.py has the files the processes hand to each other).

ser2netweb-install.sh's installation: the service runs as the unprivileged account
ser2netweb, and its program, /usr/local/bin/ser2netweb, is root's (a root helper unit runs
the same file), so the service cannot replace it. It asks instead: request.json in
<data>/updates/. packaging/systemd/ser2netweb-update.path sees that file and starts
ser2netweb-update.service, root's run of the INSTALLED binary with --apply-update
(apply_update below).

What root's updater believes. Everything in the data folder is the service account's to
write, so none of it decides anything: not staged.json's word that the release was
verified, not the manifest staged beside the file, not the file, no path and no link in
there. A request is a wish for a version. The updater decides from what root trusts:

  * its own version: only a release NEWER than this binary is installed (never the same
    one, an older one or a pre-release);
  * GitHub over HTTPS: the release's update-manifest.json and SHA256SUMS, which must agree;
    the SHA-256 GitHub's API lists for the manifest and for this installation's file; and
    GitHub's attestation that release.yml built the manifest AND that file for the tag,
    both required (an API that can't be asked is a refusal: try again later);
  * or a folder / a web server that root's own TRUST_FILE lists: its manifest and
    SHA256SUMS, compared with GitHub's manifest of the release while require_github_match
    (GitHub out of reach: refused). Without the comparison that folder is all there is, so
    it must not be the service account's or writable by everyone, and a web server must be
    https://.

The staged file is copied into the program's folder while it is hashed, so the bytes
installed are the bytes checked, whatever happens to the staged file meanwhile, and they
must have the size and SHA-256 the trusted manifest gives for this installation's file
(its key is worked out here, not taken from the request). The updater never runs the
staged file, and never the new binary as root to check it. An account that took the
service over can so make root install a genuine newer release, and nothing else; a
result.json that lies gets it the version before back, or a genuine new one kept.

apply_update, step by step (each one in the journal of ser2netweb-update.service):
  0. one update at a time: a lock in the program's folder, which only root can take (one
     in the data folder could be removed or held by the service account); a run that
     finds it taken waits, then leaves the request where it is;
  1. request.json is read without following a link, with the size limit, and taken away
     before anything else (the path unit starts the updater for as long as it exists); it
     must ask for a release newer than this binary;
  2. the release's manifest and SHA256SUMS from the first trusted source that has it,
     verified as above;
  3. the staged file, opened without following a link anywhere on its way, copied to
     .ser2netweb.new in the program's folder (a new file, readable by nobody until its
     size and SHA-256 are right, then 0755 and root's);
  4. the running program is kept as ser2netweb.previous, the new one renamed into its
     place (atomic), the helper unit restarted when it runs, then ser2netweb.service;
  5. HEALTH_TIMEOUT_S for the new version's result.json (this request's id, ok) and the
     unit active; else the program before is put back and the service restarted, and
     only then is outcome.json written (the new version, stopped by that restart, never
     takes it for its own). The .previous of the update before is dropped only once this
     one succeeded;
  6. outcome.json for ser2netweb: a new file made in the folder (never an existing one,
     never through a link), owned by the data folder's owner, renamed over it.

From step 4 to its end an update has a note of root's beside the program, .<name>.update
(NOTE_FILE: the request's id, the versions, the new file's size and SHA-256, how far it
is, what ran before): written before the swap, removed once the update holds or is taken
back. A run that finds one (its updater was killed, the machine went down) finishes that
update before anything else (_Run.finish): when the program is the new release, by the
new version's result.json, or the service restarted and its report awaited as in step 5
(pending.json written again from the note when the new version took it away), then kept
or put back; when it is not, the names go back to what they were, and the service is
restarted when the new version may have run. ser2netweb-update.path starts the updater
while the note is there (at boot too), so that next run comes at once.

TRUST_FILE, root's (owned by root and writable by no one else, in a folder that is the
same; missing: GitHub only; one that can't be used: nothing is installed):

    {"format": 1,
     "sources": [{"kind": "github"}, {"kind": "folder", "path": "/mnt/updates/ser2netweb"},
                 {"kind": "url", "url": "https://mirror.example/ser2netweb/"}],
     "require_github_match": true}

A "github" object there, {"api": URL, "site": URL}, names other addresses for GitHub's API
and web site: where a site reaches GitHub through a mirror of its own, and how the tests
point the updater at a stand-in. Only this file can do that: the updater takes no address,
no path and no switch from the request or from its environment.

A binary run by hand (not the unit's) replaces itself: begin() copies the staged file next
to the program the same way (checked against the request ser2netweb made from the release
it verified), keeps the running one as <name>.previous, and whoever runs ser2netweb
restarts it. Until then the running process reads the modules it loads for the first time
from <name>.previous (onefile.py), and no other release is put in place.

Standard library only.
"""
from __future__ import annotations

import sys

if not sys.platform.startswith("linux"):
    raise ImportError("the updater of the Linux binary")

import dataclasses
import fcntl
import glob
import hashlib
import json
import os
import posixpath
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
import traceback
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Optional

from ... import __version__, layout
from .. import MANIFEST, SUMS, github, howto
from ..manifest import (MANIFEST_MAX_BYTES, NAME, SUMS_MAX_BYTES, Asset, Manifest,
                        ManifestError, check_sums, parse, parse_sums)
from ..net import FetchError, fetch, file_address
from ..version import newer
from . import (FAILED, FORMAT, HEALTH_TIMEOUT_S, INSTALLED, JSON_MAX_BYTES, LINUX_EXE,
               LINUX_SYSTEMD, OUTCOME_FILE, PENDING_FILE, REQUEST_FILE, RESULT_FILE,
               ROLLED_BACK, STAGED_DIR, UPDATES_DIR, InstallError, Installer, new_outcome,
               new_pending, valid_pending, valid_request)
from .onefile import LAUNCHER_ARCHIVE, point_at, running_archive, same_file

# what ser2netweb-install.sh installs (packaging/systemd/ser2netweb-update.service has the same paths)
BINARY = howto.INSTALL_SCRIPT_EXECUTABLE
DATA_DIR = "/var/lib/ser2netweb"
UNIT_DIR = "/etc/systemd/system"
TRUST_FILE = "/etc/ser2netweb/update-trust.json"
SERVICE = "ser2netweb.service"
HELPER = "ser2netweb-helper.service"
UPDATE_PATH_UNIT = "ser2netweb-update.path"
UPDATE_SERVICE_UNIT = "ser2netweb-update.service"
INSTALL_SCRIPT = "ser2netweb-install.sh"
# where systemctl is looked for: the system's folders, never $PATH
PROGRAM_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
LOCK_WAIT_S = 300.0          # a run that finds another update in progress waits this long
BUSY_EXIT = 75               # ... and then ends with this (EX_TEMPFAIL): the unit's command
                             # never hands such a run over to the binary before
COOL_DOWN_S = 30.0           # ... and one that could not take the request away, before it ends
SYSTEMCTL_TIMEOUT_S = 240.0  # a restart: the unit's TimeoutStopSec (180 s), and the start
TRUST_PATH_MAX, TRUST_URL_MAX = 1024, 2048
# the note of an update between its swap and its end, beside the program (module docstring)
NOTE_FILE = posixpath.join(posixpath.dirname(BINARY), f".{posixpath.basename(BINARY)}.update")
PHASES = ("swap", "restart", "back")   # how far it is: swapping, restarting, going back
NOTE_SNAPSHOT_CHARS = 16 * 1024        # what ran before, as much as the note keeps of it
_COPY_CHUNK = 1 << 20
_ID = re.compile(r"[0-9a-f]{16}")
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# (O_NONBLOCK: a FIFO put in a file's place must not hold the updater)
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
# systemctl's environment: nothing of the updater's own (a standalone binary's library
# path would reach the system's programs), and no chroot test, which needs /proc/1
_ENV = {"PATH": ":".join(PROGRAM_DIRS), "LC_ALL": "C", "SYSTEMD_OFFLINE": "0",
        "SYSTEMD_IGNORE_CHROOT": "1"}


@dataclasses.dataclass(frozen=True)
class System:
    """Where things are and who root is: the installed system's, or a test's own."""
    binary: str = BINARY
    data_dir: str = DATA_DIR            # the data folder the path unit watches
    unit_dir: str = UNIT_DIR
    trust_file: str = TRUST_FILE
    cgroup_file: str = "/proc/self/cgroup"
    service: str = SERVICE
    helper: str = HELPER
    systemctl: str = ""                 # the program ("": the one in PROGRAM_DIRS)
    # how systemctl is run, (arguments, timeout) -> (exit status, output); None: the program
    run: Optional[Callable[[list[str], float], tuple[int, str]]] = None
    root: int = 0                       # the account the updater runs as; root's files are its
    version: str = __version__          # this binary's
    asset_key: Optional[str] = None     # the manifest's key of its file (None: this CPU's)
    executable: Optional[str] = None    # the running program (None: sys.executable)
    frozen: Optional[bool] = None       # ... is a standalone binary (None: sys.frozen)
    health_timeout: float = HEALTH_TIMEOUT_S
    poll: float = 0.5
    lock_wait: float = LOCK_WAIT_S
    cool_down: float = COOL_DOWN_S


class _Refused(Exception):
    """Why nothing is installed (English, one line). `retry`: for a reason that passes (a
    source could not be asked now), so the same request may work later."""

    def __init__(self, why: str, retry: bool = False) -> None:
        super().__init__(why)
        self.retry = retry


class _No(Exception):
    """Why one source has no release to install (English, one line): the next is asked.
    `retry`: it could not be asked now (no connection, GitHub's limit of requests)."""

    def __init__(self, why: str, retry: bool = False) -> None:
        super().__init__(why)
        self.retry = retry


def _line(text: object, limit: int = 300) -> str:
    """Text from outside as one printable line (a log entry, outcome.json's detail)."""
    printable = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(printable.split())[:limit]


def _why(e: OSError) -> str:
    return e.strerror or str(e) or type(e).__name__


# ---------------------------------------------------------------------------------------
# files by descriptor: a folder is opened once, and what is in it reached through that,
# never through a link, so nothing its owner renames or links meanwhile leads elsewhere
# ---------------------------------------------------------------------------------------
def _open_regular(name: str, dir_fd: Optional[int] = None, flags: int = _FILE) -> int:
    """The descriptor of a regular file. Raises OSError (a link with _FILE, a folder, a
    FIFO, a device)."""
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(0, "not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_fd(fd: int, limit: int) -> bytes:
    """What a descriptor has, at most `limit` bytes. Raises OSError (more than that too)."""
    raw = b""
    while len(raw) <= limit:
        chunk = os.read(fd, limit + 1 - len(raw))
        if not chunk:
            break
        raw += chunk
    if len(raw) > limit:
        raise OSError(0, f"larger than {limit} bytes")
    return raw


def _read_at(dir_fd: Optional[int], name: str, limit: int) -> bytes:
    """A small file's bytes (at most `limit`), never through a link. Raises OSError."""
    fd = _open_regular(name, dir_fd)
    try:
        return _read_fd(fd, limit)
    finally:
        os.close(fd)


def _read_json_at(dir_fd: int, name: str) -> Optional[dict[str, Any]]:
    """One of an update's JSON files in the folder `dir_fd` (install.read_json's rules):
    None when it is missing, a link, not a regular file, too large or not an object of this
    format (nested too deep for the parser is not JSON either)."""
    try:
        data = json.loads(_read_at(dir_fd, name, JSON_MAX_BYTES).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def _lstat_at(dir_fd: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None


def _unlink_at(dir_fd: int, name: str) -> None:
    """Remove a name (a link itself, not what it points at); missing is fine."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _take_away(dir_fd: int, name: str) -> bool:
    """Make a name disappear from the folder, whatever is under it: a file or a link is
    removed, an empty folder too, anything else renamed aside. False when it is still
    there."""
    try:
        os.unlink(name, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        pass
    try:
        os.rmdir(name, dir_fd=dir_fd)
        return True
    except OSError:
        pass
    try:
        os.rename(name, f"{name}.{secrets.token_hex(4)}.refused", src_dir_fd=dir_fd,
                  dst_dir_fd=dir_fd)
    except OSError:
        return False
    return True


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _write_json_at(dir_fd: int, name: str, data: dict[str, Any], owner: tuple[int, int]) -> None:
    """Write one of an update's JSON files into the folder `dir_fd`, whole: a new file
    (never an existing one, never through a link) that becomes `owner`'s (uid, gid),
    renamed over the name. Raises OSError."""
    raw = (json.dumps({**data, "format": FORMAT}, sort_keys=True) + "\n").encode("utf-8")
    tmp = f"{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, _NEW, 0o600, dir_fd=dir_fd)
    try:
        try:
            _write_all(fd, raw)
            os.fchown(fd, owner[0], owner[1])
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError:  # (a folder under the name: out of the way, once)
            if not _take_away(dir_fd, name):
                raise
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        _unlink_at(dir_fd, tmp)
        raise


# ---------------------------------------------------------------------------------------
# what root trusts
# ---------------------------------------------------------------------------------------
@dataclasses.dataclass
class Trust:
    """What root's updater accepts (TRUST_FILE): the sources, in order, as
    trusted_sources() gives them; whether a folder's or web server's manifest must equal
    GitHub's; GitHub's addresses when the file names others. `problem`: why the file can't
    be used (then there is no source); `notes`: the entries left out."""
    sources: list[dict[str, str]] = dataclasses.field(
        default_factory=lambda: [{"kind": "github"}])
    require_github_match: bool = True
    api: Optional[str] = None
    site: Optional[str] = None
    problem: str = ""
    notes: list[str] = dataclasses.field(default_factory=list)


def _http_url(value: object, limit: int = TRUST_URL_MAX) -> bool:
    if not isinstance(value, str) or not value or len(value) > limit \
            or any(c.isspace() or not c.isprintable() for c in value):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        host = parts.hostname
    except ValueError:
        return False
    return (parts.scheme.lower() in ("http", "https") and bool(host)
            and parts.username is None and parts.password is None)


def _source(entry: object) -> Optional[dict[str, str]]:
    """One entry of the trust file's "sources" as the updater uses it, None for one it
    can't use (another kind, a key it doesn't know: a misspelt entry never adds trust)."""
    if not isinstance(entry, dict):
        return None
    kind, keys = entry.get("kind"), set(entry)
    if kind == "github" and keys == {"kind"}:
        return {"kind": "github"}
    if kind == "folder" and keys == {"kind", "path"}:
        path = entry["path"]
        if (isinstance(path, str) and posixpath.isabs(path) and len(path) <= TRUST_PATH_MAX
                and all(c.isprintable() for c in path)):
            return {"kind": "folder", "path": path}
    if kind == "url" and keys == {"kind", "url"} and _http_url(entry["url"]):
        return {"kind": "url", "url": entry["url"]}
    return None


def read_trust(path: str = TRUST_FILE, owner: int = 0) -> Trust:
    """The trust file (module docstring). Missing: GitHub only. Not `owner`'s (root's),
    writable by someone else, in a folder that is, a link, or not what it must be: no
    source at all, and `problem` says why."""
    folder, name = os.path.split(path)

    def unusable(why: str) -> Trust:
        return Trust(sources=[], problem=f"{path} can't be used ({why}): the updater "
                                         "installs nothing until it is corrected or removed")

    try:
        dir_fd = os.open(folder or ".", _DIR)
    except FileNotFoundError:
        return Trust()
    except OSError as e:
        return unusable(f"{folder}: {_why(e)}")
    try:
        try:
            fd = os.open(name, _FILE, dir_fd=dir_fd)
        except FileNotFoundError:
            return Trust()
        except OSError as e:
            return unusable("a link" if _is_link(dir_fd, name) else _why(e))
        try:
            st, folder_st = os.fstat(fd), os.fstat(dir_fd)
            if not stat.S_ISREG(st.st_mode):
                return unusable("not a file")
            for what, s in ((path, st), (folder, folder_st)):
                if s.st_uid != owner or s.st_mode & 0o022:
                    return unusable(f"{what} must be owned by root and writable by no one else")
            try:
                raw = _read_fd(fd, JSON_MAX_BYTES)
            except OSError as e:
                return unusable(_why(e))
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        return unusable(f"not JSON: {_line(e, 80)}")
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        return unusable(f'not a JSON object with "format": {FORMAT}')
    entries = data.get("sources", [{"kind": "github"}])
    if not isinstance(entries, list):
        return unusable('"sources" is not a list')
    trust = Trust(sources=[])
    for i, entry in enumerate(entries):
        source = _source(entry)
        if source is None:
            trust.notes.append(
                f'{path}: sources[{i}] is left out (the updater accepts {{"kind": "github"}}, '
                '{"kind": "folder", "path": an absolute path} and {"kind": "url", "url": an '
                "http(s) address})")
        elif source not in trust.sources:
            trust.sources.append(source)
    # (anything but false keeps the comparison: a hand-edited "no" does not switch it off)
    trust.require_github_match = data.get("require_github_match", True) is not False
    where = data.get("github")
    if where is not None:
        if (not isinstance(where, dict) or not where or set(where) - {"api", "site"}
                or not all(_http_url(v, 200) for v in where.values())):
            return unusable('"github" must be {"api": an address, "site": an address}')
        trust.api, trust.site = where.get("api"), where.get("site")
    return trust


def _is_link(dir_fd: int, name: str) -> bool:
    st = _lstat_at(dir_fd, name)
    return st is not None and stat.S_ISLNK(st.st_mode)


def trusted_sources(system: Optional[System] = None) -> list[dict[str, str]]:
    """What root's updater accepts, in its order, each as config.UpdateSource.to_dict()
    writes a source: [{"kind": "github"}] without a trust file, [] while the file can't be
    used (SystemdInstaller.available() says why). For Settings -> Updates."""
    s = system or System()
    return [dict(source) for source in read_trust(s.trust_file, s.root).sources]


@dataclasses.dataclass
class _Found:
    """A release a trusted source has, verified: its manifest, this installation's file in
    it, where it is from and what was checked (for the log)."""
    manifest: Manifest
    asset: Asset
    source: str
    checked: str


def _checked(raw_manifest: bytes, raw_sums: bytes, version: str, key: str, where: str,
             current: str) -> tuple[Manifest, Asset]:
    """A source's manifest and SHA256SUMS as the release `version` with a file for this
    installation. Raises _No."""
    try:
        manifest, sums = parse(raw_manifest), parse_sums(raw_sums)
    except (ManifestError, RecursionError) as e:
        raise _No(f"{where}: {_line(e)}") from None
    if manifest.version != version:
        raise _No(f"{where} holds {manifest.version}, not {version}")
    problems = [f"{code} {name}" for code, name in check_sums(manifest, sums)]
    if MANIFEST not in sums:
        problems.append(f"sums-missing {MANIFEST}")
    if problems:
        raise _No(f"{where}: the manifest and {SUMS} don't agree ({', '.join(problems[:5])})")
    asset = manifest.asset(key)
    if asset is None:
        raise _No(f"{where}: the release has no file for this installation ({key})")
    if manifest.min_from and newer(manifest.min_from, current):
        raise _No(f"{version} updates by itself only from {manifest.min_from} or newer, and "
                  f"this is {current}: update by hand")
    return manifest, asset


def _from_github(version: str, key: str, trust: Trust, current: str) -> _Found:
    tag = f"v{version}"
    try:
        release = github.release(tag, api=trust.api)
    except FetchError as e:
        if e.status == 404:
            raise _No(f"GitHub has no release {tag}") from None
        raise _No(f"GitHub's API could not be asked for {tag} ({_line(e, 80)}): try again "
                  "later", retry=True) from None
    if release.tag != tag or not github.is_release(release):
        raise _No(f"GitHub's {tag} is a draft or a pre-release")
    try:
        raw_manifest, raw_sums = github.manifest_and_sums(tag, site=trust.site)
    except FetchError as e:
        if e.status == 404:
            raise _No(f"GitHub's release {tag} has no update manifest or no {SUMS}") from None
        raise _No(f"GitHub's files of {tag} could not be fetched ({_line(e, 80)})",
                  retry=True) from None
    manifest, asset = _checked(raw_manifest, raw_sums, version, key, f"GitHub {tag}", current)
    for a in manifest.assets.values():  # (any file of the release: the manifest is one piece)
        listed = (release.files.get(a.name) or {}).get("digest", "")
        if listed and listed != f"sha256:{a.sha256}":
            raise _No(f"GitHub lists another SHA-256 for {a.name} than the manifest of {tag}")
    for name, sha, size in ((MANIFEST, manifest.sha256, len(raw_manifest)),
                            (asset.name, asset.sha256, asset.size)):
        listed_file = release.files.get(name) or {}
        if listed_file.get("digest", "") != f"sha256:{sha}":
            raise _No(f"GitHub's API does not list the SHA-256 of {name} of {tag}")
        if listed_file.get("size") != size:
            raise _No(f"GitHub lists another size for {name} than the manifest of {tag}")
    for name, sha in ((MANIFEST, manifest.sha256), (asset.name, asset.sha256)):
        attested = github.attestation(sha, tag, api=trust.api)
        if attested.state != "ok":
            why = {"missing": "GitHub has none", "other": f"it names {attested.detail}",
                   "listed": "its bundle could not be read",
                   "unknown": f"GitHub's API could not be asked ({attested.detail}): try "
                              "again later"}.get(attested.state, attested.state)
            raise _No(f"no attestation that {github.WORKFLOW} built {name} for {tag} "
                      f"({_line(why, 160)})", retry=attested.state == "unknown")
    return _Found(manifest, asset, "GitHub", (
        f"the manifest agrees with {SUMS} and with the SHA-256 GitHub's API lists, and "
        f"GitHub attests that {github.WORKFLOW} built {MANIFEST} and {asset.name} for {tag}"))


def _same_as_github(manifest: Manifest, where: str, trust: Trust) -> None:
    """A folder's or web server's manifest must describe the files GitHub's does. Raises
    _No (GitHub out of reach too: nobody is there to approve an unverified release)."""
    try:
        theirs = parse(github.manifest_of(manifest.tag, site=trust.site))
    except FetchError as e:
        if e.status == 404:
            raise _No(f"GitHub has no release {manifest.version} with an update manifest to "
                      f"compare {where} with") from None
        raise _No(f"GitHub could not be reached to compare {where} with its release "
                  f"({_line(e, 80)})", retry=True) from None
    except (ManifestError, RecursionError) as e:
        raise _No(f"GitHub's manifest of {manifest.tag} can't be read ({_line(e, 80)})") from None
    if not manifest.same_release(theirs):
        raise _No(f"the files at {where} differ from GitHub's release {manifest.version}")


def _from_folder(path: str, version: str, key: str, trust: Trust, current: str,
                 service: tuple[int, int], root: int) -> _Found:
    """`service`: the data folder's owner (uid, gid), the service account where that is
    not root itself."""
    where = f"the folder {path}"
    raw: dict[str, bytes] = {}
    try:
        dir_fd = os.open(path, _DIR)   # (root's own path: as root wrote it)
    except OSError as e:
        raise _No(f"{where}: {_why(e)}") from None
    try:
        stats = [os.fstat(dir_fd)]
        for name, limit in ((MANIFEST, MANIFEST_MAX_BYTES), (SUMS, SUMS_MAX_BYTES)):
            try:
                fd = _open_regular(name, dir_fd, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError as e:
                raise _No(f"{where}: {name}: {_why(e)}") from None
            try:
                stats.append(os.fstat(fd))
                raw[name] = _read_fd(fd, limit)
            except OSError as e:
                raise _No(f"{where}: {name}: {_why(e)}") from None
            finally:
                os.close(fd)
    finally:
        os.close(dir_fd)
    manifest, asset = _checked(raw[MANIFEST], raw[SUMS], version, key, where, current)
    if trust.require_github_match:
        _same_as_github(manifest, where, trust)
        checked = f"the manifest agrees with {SUMS} and describes the files GitHub's does"
    else:
        for st in stats:
            theirs = service[0] != root and (st.st_uid == service[0] or (
                st.st_gid == service[1] and st.st_mode & 0o020))
            if st.st_mode & 0o002 or theirs:
                raise _No(f"{where} is the service account's or writable by everyone: not "
                          "trusted without the comparison with GitHub")
        checked = (f"the manifest agrees with {SUMS} (root trusts the folder: no comparison "
                   "with GitHub)")
    return _Found(manifest, asset, where, checked)


def _from_url(url: str, version: str, key: str, trust: Trust, current: str) -> _Found:
    where = f"the web server {url}"
    if not trust.require_github_match and not url.lower().startswith("https://"):
        raise _No(f"{where} is not https://: not trusted without the comparison with GitHub")
    try:
        raw_manifest = fetch(file_address(url, MANIFEST), max_bytes=MANIFEST_MAX_BYTES).body
        raw_sums = fetch(file_address(url, SUMS), max_bytes=SUMS_MAX_BYTES).body
    except FetchError as e:
        raise _No(f"{where}: {_line(e, 80)}", retry=e.status != 404) from None
    manifest, asset = _checked(raw_manifest, raw_sums, version, key, where, current)
    if trust.require_github_match:
        _same_as_github(manifest, where, trust)
        checked = f"the manifest agrees with {SUMS} and describes the files GitHub's does"
    else:
        checked = (f"the manifest agrees with {SUMS} (root trusts the server: no comparison "
                   "with GitHub)")
    return _Found(manifest, asset, where, checked)


def _trusted_release(version: str, key: str, trust: Trust, current: str,
                     service: tuple[int, int], root: int,
                     say: Callable[[str], None]) -> _Found:
    """The release `version` from the first trusted source that has it, verified by that
    source's rules. Raises _Refused with every source's reason (`retry`: one of them could
    only not be asked now)."""
    if trust.problem:
        raise _Refused(trust.problem)
    reasons, retry = [], False
    for source in trust.sources:
        try:
            if source["kind"] == "github":
                return _from_github(version, key, trust, current)
            if source["kind"] == "folder":
                return _from_folder(source["path"], version, key, trust, current, service, root)
            return _from_url(source["url"], version, key, trust, current)
        except _No as e:
            say(f"not from this source: {e}")
            reasons.append(str(e))
            retry = retry or e.retry
    if not reasons:
        raise _Refused("root's updater trusts no source (the trust file lists none it can use)")
    raise _Refused(f"no source root's updater trusts has a verified release {version}: "
                   + "; ".join(reasons), retry=retry)


# ---------------------------------------------------------------------------------------
# the program's folder
# ---------------------------------------------------------------------------------------
def _kept_snapshot(snapshot: Any) -> dict[str, list[str]]:
    """What ran before (pending.json's snapshot) as the note keeps it: lists of short
    ids, NOTE_SNAPSHOT_CHARS in all at most (the note stays well below JSON_MAX_BYTES)."""
    out: dict[str, list[str]] = {"mappings": [], "can_buses": []}
    room = NOTE_SNAPSHOT_CHARS
    for key in out:
        items = snapshot.get(key) if isinstance(snapshot, dict) else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str) and len(item) + 4 <= room:
                out[key].append(item)
                room -= len(item) + 4
    return out


def _valid_note(doc: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """An update's note (NOTE_FILE) that says what one must, else None."""
    if not isinstance(doc, dict):
        return None
    size = doc.get("size")
    if (not isinstance(doc.get("id"), str) or not _ID.fullmatch(doc["id"])
            or not all(isinstance(doc.get(k), str) and _VERSION.fullmatch(doc[k])
                       for k in ("from", "to"))
            or not isinstance(doc.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"])
            or not isinstance(size, int) or isinstance(size, bool) or size < 0
            or doc.get("phase") not in PHASES or not isinstance(doc.get("helper"), bool)):
        return None
    return {**doc, "snapshot": _kept_snapshot(doc.get("snapshot"))}


class _Program:
    """The program file and its folder (root's; a binary run by hand: its user's). Every
    change goes through the folder's descriptor."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self.folder, self.name = os.path.split(self.path)
        self.new = f".{self.name}.new"                # the verified copy, on its way in
        self.previous = f"{self.name}.previous"       # the program before the last update
        self.before = f".{self.name}.previous.old"    # ... of the update before, for now
        self.lock_name = f".{self.name}.lock"
        self.note_name = f".{self.name}.update"       # an update between its swap and end
        self.fd = os.open(self.folder, _DIR)
        self._lock = -1

    def close(self) -> None:
        for fd in (self._lock, self.fd):
            if fd >= 0:
                os.close(fd)
        self._lock = self.fd = -1

    def lock(self, wait: float, poll: float) -> bool:
        """Take the lock of one update at a time (held until close()): a file of this
        folder that only its owner can open. False when another update still holds it
        after `wait` seconds. Raises OSError when the folder can't have one."""
        fd = os.open(self.lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self.fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(0, f"{self.lock_name} is not a regular file")
            end = time.monotonic() + wait
            while not self._try_lock(fd):
                if time.monotonic() >= end:
                    os.close(fd)
                    return False
                time.sleep(max(min(poll, end - time.monotonic()), 0.01))
        except BaseException:
            os.close(fd)
            raise
        self._lock = fd
        return True

    @staticmethod
    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def exists(self, name: str) -> bool:
        return _lstat_at(self.fd, name) is not None

    def room_for(self, size: int) -> bool:
        try:
            st = os.fstatvfs(self.fd)
        except OSError:
            return True
        return st.f_bavail * st.f_frsize >= size + (1 << 20)

    def discard(self) -> None:
        _unlink_at(self.fd, self.new)

    def copy(self, src: int, size: int, sha256: str) -> None:
        """Copy the file `src` to the new program file while hashing it: exactly `size`
        bytes with that SHA-256, or nothing is left and _Refused says why. The copy is
        nobody's to read until both are right, then 0755 and this account's. Raises
        OSError when the folder can't be written."""
        self.discard()   # (what an interrupted run left)
        out = os.open(self.new, _NEW, 0o600, dir_fd=self.fd)
        done = False
        try:
            digest, got = hashlib.sha256(), 0
            while True:
                chunk = os.read(src, _COPY_CHUNK)
                if not chunk:
                    break
                got += len(chunk)
                if got > size:
                    raise _Refused(f"the staged file is larger than the release's {size} bytes")
                digest.update(chunk)
                _write_all(out, chunk)
            if got != size:
                raise _Refused(f"the staged file has {got} bytes, the release's has {size}")
            if digest.hexdigest() != sha256:   # (its own is not said: root read it)
                raise _Refused(f"the staged file's SHA-256 is not the release's ({sha256})")
            os.fchown(out, os.geteuid(), os.getegid())   # (not a setgid folder's group)
            os.fchmod(out, 0o755)
            os.fsync(out)
            done = True
        finally:
            os.close(out)
            if not done:
                self.discard()

    def _rename(self, old: str, new: str) -> None:
        os.rename(old, new, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def _keep(self) -> None:
        """The running program under its .previous name too: a hard link, or a copy where
        the file system has none."""
        try:
            os.link(self.name, self.previous, src_dir_fd=self.fd, dst_dir_fd=self.fd,
                    follow_symlinks=False)
            return
        except OSError:
            pass
        src = _open_regular(self.name, self.fd)
        try:
            out = os.open(self.previous, _NEW, 0o600, dir_fd=self.fd)
            try:
                while chunk := os.read(src, _COPY_CHUNK):
                    _write_all(out, chunk)
                os.fchmod(out, stat.S_IMODE(os.fstat(src).st_mode))
                os.fsync(out)
            finally:
                os.close(out)
        finally:
            os.close(src)

    def swap(self) -> None:
        """The new program file into place (atomic), the running one kept as .previous;
        the .previous of the update before is set aside until commit(). Raises OSError,
        and then nothing has changed."""
        st = _lstat_at(self.fd, self.name)
        if st is None or not stat.S_ISREG(st.st_mode):
            raise OSError(0, f"{self.path} is not a regular file")
        aside = self.exists(self.previous)
        if aside:
            self._rename(self.previous, self.before)
        try:
            self._keep()
            self._rename(self.new, self.name)
        except BaseException:
            _unlink_at(self.fd, self.previous)
            if aside:
                self._rename(self.before, self.previous)
            raise
        self._sync()

    def _sync(self) -> None:
        """The folder's changes onto the disk, best effort: they are made by now, so a
        failure here must not be taken for one of theirs."""
        try:
            os.fsync(self.fd)
        except OSError:
            pass

    def commit(self) -> None:
        """The update holds: the .previous of the update before goes."""
        _unlink_at(self.fd, self.before)
        self._sync()

    def roll_back(self) -> None:
        """The program before back into place (atomic), and its own .previous back under
        that name. Raises OSError."""
        self._rename(self.previous, self.name)
        if self.exists(self.before):
            self._rename(self.before, self.previous)
        self._sync()

    # ---- the note of an update under way (module docstring) ----
    def note(self, doc: dict[str, Any]) -> None:
        """Write the note, whole, as this account's (0600). Raises OSError."""
        _write_json_at(self.fd, self.note_name, doc, (os.geteuid(), os.getegid()))
        os.fsync(self.fd)

    def noted(self, owner: int) -> tuple[bool, Optional[dict[str, Any]]]:
        """(whether there is a note, what it says when it can be used: a regular file of
        `owner`'s, _valid_note)."""
        st = _lstat_at(self.fd, self.note_name)
        if st is None:
            return False, None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner:
            return True, None
        return True, _valid_note(_read_json_at(self.fd, self.note_name))

    def forget(self) -> None:
        """The update has ended: its note goes."""
        _unlink_at(self.fd, self.note_name)
        self._sync()

    def _digest(self, name: str) -> tuple[int, str]:
        """(size, SHA-256) of a regular file of the folder. Raises OSError."""
        fd = _open_regular(name, self.fd)
        try:
            h = hashlib.sha256()
            while chunk := os.read(fd, _COPY_CHUNK):
                h.update(chunk)
            return os.fstat(fd).st_size, h.hexdigest()
        finally:
            os.close(fd)

    def holds(self, size: int, sha256: str) -> bool:
        """Whether the program file is the one of that size and SHA-256. Raises OSError."""
        st = _lstat_at(self.fd, self.name)
        if st is None or not stat.S_ISREG(st.st_mode) or st.st_size != size:
            return False
        return self._digest(self.name) == (size, sha256)

    def tidy(self) -> None:
        """After an update that stopped before its swap was done, or once its way back had
        put the program before in place: the names as they were before it began (its new
        file gone, the program's second name .previous gone, the .previous of the update
        before back under that name). Raises OSError."""
        self.discard()
        program, previous = _lstat_at(self.fd, self.name), _lstat_at(self.fd, self.previous)
        if program is not None and previous is not None and (
                (program.st_dev, program.st_ino) == (previous.st_dev, previous.st_ino)
                or (program.st_size == previous.st_size
                    and self._digest(self.name) == self._digest(self.previous))):
            _unlink_at(self.fd, self.previous)
            previous = None
        if previous is None and self.exists(self.before):
            self._rename(self.before, self.previous)
        self._sync()


# ---------------------------------------------------------------------------------------
# root's updater
# ---------------------------------------------------------------------------------------
def _print(line: str) -> None:
    """A line for the journal, at once; one that can't be written never stops an update."""
    try:
        try:
            print(line, flush=True)
        except UnicodeEncodeError:   # (an account's name, in a C locale)
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
    except (OSError, ValueError):
        pass


class _Run:
    """One run of root's updater."""

    def __init__(self, system: System, data_dir: str, say: Callable[[str], None]) -> None:
        self.s = system
        self.data_dir = data_dir
        self._say = say
        self.rid = ""          # the request's id
        self.version = ""      # the version asked for
        self.program: Optional[_Program] = None
        self.updates = -1      # <data>/updates
        self.owner = (-1, -1)  # the data folder's owner: whose outcome.json becomes
        self.stopped = False   # SIGTERM / SIGINT came
        self.helper = False    # the helper unit ran when the update began
        self.ran = system.version   # the version before the update (outcome.json's "from")
        self.noting: Optional[dict[str, Any]] = None   # the update's note (NOTE_FILE)

    def say(self, text: str) -> None:
        about = " ".join(x for x in (self.version, f"({self.rid})" if self.rid else "") if x)
        self._say(f"update {about}: {text}" if about else f"update: {text}")

    def close(self) -> None:
        if self.program is not None:
            self.program.close()
            self.program = None
        if self.updates >= 0:
            os.close(self.updates)
            self.updates = -1

    # ---- the data folder ----
    def open_updates(self) -> None:
        """<data>/updates by descriptor: the data folder as root named it, `updates` in it
        never through a link. Raises OSError."""
        data = os.open(self.data_dir, _DIR)
        try:
            st = os.fstat(data)
            self.owner = (st.st_uid, st.st_gid)
            self.updates = os.open(UPDATES_DIR, _DIR | os.O_NOFOLLOW, dir_fd=data)
        finally:
            os.close(data)

    def outcome(self, state: str, detail: str, retry: bool = False) -> None:
        """outcome.json for ser2netweb (step 6); `from` is this binary's version (the
        note's, for an update a run before began), not what a request said."""
        doc = new_outcome({"id": self.rid, "from": self.ran, "version": self.version},
                          state, _line(detail, 1000), retry=retry)
        if self.updates < 0:
            self.say(f"{OUTCOME_FILE} could not be written (no updates folder)")
            return
        try:
            _write_json_at(self.updates, OUTCOME_FILE, doc, self.owner)
        except OSError as e:
            self.say(f"{OUTCOME_FILE} could not be written ({_why(e)})")

    def refuse(self, why: str, retry: bool = False) -> int:
        self.say(f"refused, nothing changed: {_line(why, 1000)}")
        self.outcome(FAILED, why, retry)
        return 1

    def failed(self, e: Exception) -> int:
        """A fault of the updater's own, before the program was replaced (install() takes
        a later one back): said with its traceback, and answered."""
        why = f"the updater failed ({type(e).__name__}: {_line(e, 300)})"
        self.say(why)
        for part in "".join(traceback.format_exception(e)).splitlines():
            self._say("  " + _line(part, 300))
        if self.program is not None:
            self.program.discard()
        if self.updates >= 0:
            self.outcome(FAILED, why)
        self.cool_down()   # (an update's note that is still there starts the next run)
        return 1

    def cool_down(self) -> None:
        """Before a run ends that left the request (or an update's note) in place: the path
        unit starts the next one at once, and this keeps that from being a busy loop."""
        if os.path.lexists(os.path.join(self.data_dir, UPDATES_DIR, REQUEST_FILE)) \
                or os.path.lexists(self.note_path()):
            time.sleep(self.s.cool_down)

    def running(self) -> str:
        """The program this process runs."""
        s = self.s
        return os.path.abspath(sys.executable if s.executable is None else s.executable)

    def installed(self) -> bool:
        """Whether this process runs the installed binary (not ser2netweb.previous, which
        the unit runs only to finish an update the installed one could not)."""
        return posixpath.normpath(self.running()) == \
            posixpath.normpath(os.path.abspath(self.s.binary))

    def note_path(self) -> str:
        folder, name = os.path.split(os.path.abspath(self.s.binary))
        return os.path.join(folder, f".{name}.update")

    # ---- the update's note ----
    def snapshot(self) -> dict[str, list[str]]:
        """What ran before the update, as ser2netweb noted it in pending.json for this
        request (empty when it did not): kept in the note, for pending.json to be written
        again should the new version have taken it away before its check could be asked
        for once more. It only says what the new version must run again."""
        pending = valid_pending(_read_json_at(self.updates, PENDING_FILE)) \
            if self.updates >= 0 else None
        return _kept_snapshot(pending["snapshot"] if pending is not None
                              and pending["id"] == self.rid else None)

    def mark(self, program: _Program, phase: str) -> None:
        """The note says how far the update is (once it was written: best effort)."""
        if self.noting is None:
            return
        self.noting = {**self.noting, "phase": phase, "helper": self.helper,
                       "at": time.time()}
        try:
            program.note(self.noting)
        except OSError as e:
            self.say(f"note: {program.note_name} could not be written ({_why(e)})")

    # ---- systemd ----
    def systemctl(self, *args: str) -> tuple[int, str]:
        """(exit status, what it printed) of systemctl with these arguments."""
        s = self.s
        if s.run is not None:
            return s.run(list(args), SYSTEMCTL_TIMEOUT_S)
        program = s.systemctl or next((p for p in (os.path.join(d, "systemctl")
                                                   for d in PROGRAM_DIRS)
                                       if os.access(p, os.X_OK)), "")
        if not program:
            return 127, "systemctl is not installed"
        try:
            p = subprocess.run([program, *args], capture_output=True, text=True,
                               timeout=SYSTEMCTL_TIMEOUT_S, env=_ENV,
                               stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return 124, f"systemctl {args[0]} did not finish in {SYSTEMCTL_TIMEOUT_S:.0f} s"
        except OSError as e:
            return 127, f"{program}: {_why(e)}"
        return p.returncode, (p.stdout + p.stderr).strip()

    def state(self, unit: str) -> str:
        """A unit's state as systemctl is-active says it ("active", "failed" ...)."""
        _rc, out = self.systemctl("is-active", unit)
        return _line(out.splitlines()[0] if out else "unknown", 40)

    def restart(self, program: Optional[_Program] = None, phase: str = "") -> str:
        """Restart what runs the program: the helper unit when it runs (root's, the same
        file; first, so that ser2netweb finds its own version of it), then the service;
        with `phase`, the note says so first. "" when the service's restart went
        through, else why not."""
        s = self.s
        # (once it was restarted for the update it is restarted for the way back too,
        # whatever the new version made of it)
        if self.helper or self.state(s.helper) == "active":
            self.helper = True
        if program is not None and phase:
            self.mark(program, phase)
        if self.helper:
            rc, out = self.systemctl("restart", s.helper)
            self.say(f"{s.helper} restarted" if rc == 0 else
                     f"note: {s.helper} could not be restarted ({_last(out)})")
        rc, out = self.systemctl("restart", s.service)
        return "" if rc == 0 else f"systemctl restart {s.service} failed ({_last(out)})"

    def judged(self, result: Optional[dict[str, Any]]) -> tuple[Optional[str], str]:
        """What the new version's result.json says of this update: ("", "") when it is this
        request's, of this version, ok, and the service is active; (why, "") when it
        reports problems; (None, what there is) while it does not say that yet."""
        s = self.s
        if result is None or result.get("id") != self.rid:
            return None, "no result.json"
        if result.get("version") != self.version:
            return None, f"a result of version {_line(result.get('version'), 40)!r}"
        if result.get("ok") is True:
            state = self.state(s.service)
            if state == "active":
                return "", ""
            return None, f"the result is ok, but {s.service} is {state}"
        problems = result.get("problems")
        told = "; ".join(_line(p, 200) for p in problems[:5]) \
            if isinstance(problems, list) else ""
        return f"the new version reports problems: {told or 'it does not say which'}", ""

    def healthy(self) -> str:
        """Wait for the new version's word (step 5): "" once result.json has this request's
        id, the version and ok, and the service is active; else why it does not hold."""
        s = self.s
        end = time.monotonic() + s.health_timeout
        seen = "no result.json"
        while True:
            if self.stopped:
                return "the updater was stopped before the new version reported"
            if self.updates < 0:
                return "the data folder has no updates folder for the new version's report"
            verdict, now = self.judged(_read_json_at(self.updates, RESULT_FILE))
            if verdict is not None:
                return verdict
            if now != "no result.json":
                seen = now
            if time.monotonic() >= end:
                return (f"the new version did not report within {s.health_timeout:.0f} s "
                        f"({seen}; {s.service} is {self.state(s.service)})")
            time.sleep(s.poll)

    # ---- the steps ----
    def staged(self, name: str) -> int:
        """The descriptor of the staged file <data>/updates/staged/<version>/<name>: every
        folder on the way opened by descriptor, nothing through a link. Raises _Refused."""
        at, opened = self.updates, []
        try:
            for folder in (STAGED_DIR, self.version):
                at = os.open(folder, _DIR | os.O_NOFOLLOW, dir_fd=at)
                opened.append(at)
            return _open_regular(name, at)
        except OSError as e:
            raise _Refused(f"the staged file {STAGED_DIR}/{self.version}/{name} can't be used "
                           f"({_why(e)})") from None
        finally:
            for fd in opened:
                os.close(fd)

    def install(self, program: _Program, found: _Found, src: int) -> int:
        """Steps 3 to 6 for the verified release `found`, from the file `src`."""
        s, asset = self.s, found.asset
        try:
            if os.fstat(src).st_size != asset.size:
                raise _Refused(f"the staged file has {os.fstat(src).st_size} bytes, the "
                               f"release's {asset.name} has {asset.size}")
            if not program.room_for(asset.size):
                raise _Refused(f"{program.folder} has no room for {asset.size} bytes")
            program.copy(src, asset.size, asset.sha256)
        except _Refused as e:
            return self.refuse(str(e), e.retry)
        except OSError as e:
            return self.refuse(f"{program.folder}: {_why(e)}")
        self.say(f"the staged file is the release's {asset.name} ({asset.size} bytes, SHA-256 "
                 f"{asset.sha256}): copied")
        if self.stopped:
            program.discard()
            return self.refuse("the updater was stopped")
        _unlink_at(self.updates, RESULT_FILE)   # (one an update before left, or a made-up one)
        # (from here to its end the update has its note: a run after one that was killed
        # finishes it)
        self.noting = {"id": self.rid, "from": s.version, "to": self.version,
                       "sha256": asset.sha256, "size": asset.size, "phase": "swap",
                       "helper": False, "snapshot": self.snapshot(), "at": time.time()}
        try:
            program.note(self.noting)
            program.swap()
        except OSError as e:
            program.discard()
            program.forget()
            return self.refuse(f"{program.path} could not be replaced ({_why(e)})")
        self.say(f"{program.path} is {self.version} now; {s.version} is kept as "
                 f"{program.path}.previous")
        return self.prove(program)

    def prove(self, program: _Program) -> int:
        """Step 5 for the new program in place: restart, the new version's report; then
        kept or put back (settle)."""
        s = self.s
        try:
            why = self.restart(program, "restart")
            if not why:
                self.say(f"{s.service} restarted: waiting up to {s.health_timeout:.0f} s for "
                         "the new version's report")
                why = self.healthy()
        except Exception as e:   # (a fault here must not leave an unproven version in place)
            why = f"the updater failed ({type(e).__name__}: {_line(e, 200)})"
        return self.settle(program, why)

    def settle(self, program: _Program, why: str) -> int:
        """The end of an update whose new program is in place: kept when `why` is empty,
        else the program before put back and restarted; then its note goes and
        outcome.json says how it ended (step 6)."""
        s = self.s
        if not why:
            program.commit()
            program.forget()
            self.say(f"installed: {self.version} reports no problem and {s.service} is active")
            self.outcome(INSTALLED, f"{self.version} is installed and runs")
            return 0
        self.say(f"going back to {self.ran}: {_line(why, 1000)}")
        self.mark(program, "back")
        try:
            program.roll_back()
        except OSError as e:
            program.forget()   # (a next run would fail the same way)
            self.say(f"{program.path} could not be put back ({_why(e)}): the version before "
                     f"is {program.path}.previous")
            self.outcome(FAILED, f"{why}; and {self.ran} could not be put back ({_why(e)}): "
                                 f"it is {program.path}.previous")
            return 1
        # (the starts that failed were the new version's: they don't count against this one)
        for unit in (s.service, s.helper) if self.helper else (s.service,):
            self.systemctl("reset-failed", unit)
        again = self.restart()
        program.forget()
        # written once the restart has stopped the new version: the answer is for the
        # version before (which waits for it), not one the new version could take as
        # its own and clear away
        self.outcome(ROLLED_BACK, f"{why}; and {self.ran}, put back, did not start: {again}"
                     if again else why)
        self.say(f"rolled back: {program.path} is {self.ran} again"
                 + (f" ({again})" if again else f", {s.service} restarted"))
        return 1

    def finish(self, program: _Program, own_request: str = "") -> Optional[int]:
        """An update a run before began and did not end (its note is there: that updater
        was killed, or the machine went down): finished before anything else. The program
        is the new release: kept or put back by the new version's result.json, or by its
        report after the service is restarted (pending.json written again from the note
        when it is gone: the new version takes it away once it has checked itself); it is
        not: the names as they were, and the service restarted when the new version may
        have run. `own_request`: the id of the request this run is for, whose
        pending.json may be overwritten. Whatever happens, the note goes: a next run never
        meets it again. Returns the exit code, None when there was nothing to finish."""
        s = self.s
        there, note = program.noted(s.root)
        if not there:
            return None
        if note is None:
            self.say(f"{program.folder}/{program.note_name} is not an update's note: removed")
            program.forget()
            return None
        self.rid, self.version, self.ran = note["id"], note["to"], note["from"]
        self.helper, self.noting = note["helper"], dict(note)
        self.say(f"this update did not end (its updater stopped at the step "
                 f"{note['phase']!r} it began {_when(note.get('at'))}): it is finished now")
        try:
            return self._finish(program, note, own_request)
        except Exception as e:   # (a fault of its own: the note must not start it for ever)
            program.forget()
            why = f"the updater failed ({type(e).__name__}: {_line(e, 300)})"
            self.say(f"{why}: the update is left as it is, {program.path} and "
                     f"{program.path}.previous are to be looked at by hand")
            self.outcome(FAILED, f"{why} while it finished an update that did not end")
            return 1

    def _finish(self, program: _Program, note: dict[str, Any], own_request: str) -> int:
        phase = note["phase"]
        try:
            new = program.holds(note["size"], note["sha256"])
        except OSError as e:
            program.forget()
            self.say(f"{program.path} can't be read ({_why(e)}): nothing more can be done here")
            self.outcome(FAILED, f"the updater was stopped, and {program.path} can't be read "
                                 f"({_why(e)})")
            return 1
        if not new:
            try:
                program.tidy()
            except OSError as e:
                self.say(f"the names next to {program.path} could not be put back as they "
                         f"were ({_why(e)}): look at them by hand")
            program.forget()
            if phase == "swap":
                self.say(f"{program.path} was not replaced yet: nothing changed")
                self.outcome(FAILED, "the updater was stopped before it put the new program "
                                     "in place: nothing changed")
                return 1
            return self._restarted(program, f"the updater was stopped while it went back to "
                                            f"{self.ran}")
        # the program is the new release
        if phase == "back":
            return self.settle(program, "the updater was stopped while it went back to "
                                        f"{self.ran}")
        if self.updates >= 0:
            # (the new version's word, once it may have been started: before the restart
            # began, a result.json is none of its own)
            verdict, _now = self.judged(_read_json_at(self.updates, RESULT_FILE)) \
                if phase == "restart" else (None, "")
            if verdict is not None:
                return self.settle(program, verdict)
            pending = valid_pending(_read_json_at(self.updates, PENDING_FILE))
            if pending is not None and pending["id"] not in (self.rid, own_request):
                return self._overtaken(program, pending)
            if pending is None or pending["id"] != self.rid:
                try:
                    _write_json_at(self.updates, PENDING_FILE, new_pending(
                        {"id": self.rid, "from": self.ran, "version": self.version},
                        LINUX_SYSTEMD, note["snapshot"]), self.owner)
                    self.say(f"{PENDING_FILE} is written again, for the new version's check "
                             "of itself")
                except OSError as e:
                    self.say(f"{PENDING_FILE} could not be written ({_why(e)})")
            # (only what the new version says after this restart counts)
            _unlink_at(self.updates, RESULT_FILE)
        self.say(f"{program.path} is {self.version}: its check of itself is asked for again")
        return self.prove(program)

    def _overtaken(self, program: _Program, pending: dict[str, Any]) -> int:
        """Another update was handed over since (`pending`; its request is for the next
        run): this one's check can't be asked for any more. Kept only when the new version
        itself asked for that update (it ran); else the version before asked (it is what
        runs), or who did is not known: the program before is put back, and the service
        restarted so that it is what runs (a restart after the swap, systemd's own after a
        crash too, ran the new one)."""
        if pending["from"] == self.version:
            program.commit()
            program.forget()
            self.say(f"kept without its own report: {self.version} ran and asked for another "
                     f"update ({pending['id']}) since")
            return 0
        why = (f"{self.version} was never checked, and another update ({pending['id']}) was "
               f"asked for since by {_line(pending['from'], 40) or 'a version it does not say'}")
        self.say(f"going back to {self.ran}: {why}")
        self.mark(program, "back")
        try:
            program.roll_back()
        except OSError as e:
            program.forget()
            self.say(f"{program.path} could not be put back ({_why(e)}): the version before "
                     f"is {program.path}.previous")
            self.outcome(FAILED, f"{why}; and {self.ran} could not be put back ({_why(e)}): "
                                 f"it is {program.path}.previous")
            return 1
        return self._restarted(program, why)

    def _restarted(self, program: _Program, why: str) -> int:
        """The program before is in place again, and the new version may have run: the
        service (and the helper) restarted; outcome.json says so."""
        s = self.s
        for unit in (s.service, s.helper) if self.helper else (s.service,):
            self.systemctl("reset-failed", unit)
        again = self.restart()
        program.forget()
        self.outcome(ROLLED_BACK, f"{why}; and {self.ran} did not start: {again}"
                     if again else why)
        self.say(f"rolled back: {program.path} is {self.ran} again"
                 + (f" ({again})" if again else f", {s.service} restarted"))
        return 1

    def verified(self) -> _Found:
        """Step 2. Raises _Refused."""
        s = self.s
        key = s.asset_key or howto.asset_key(layout.STANDALONE)
        if key is None:
            raise _Refused("there is no release binary for this CPU")
        trust = read_trust(s.trust_file, s.root)
        for note in trust.notes:
            self.say(f"note: {note}")
        if trust.api or trust.site:
            self.say(f"GitHub is asked at {trust.api or github.API} and "
                     f"{trust.site or github.SITE} ({s.trust_file})")
        found = _trusted_release(self.version, key, trust, s.version, self.owner, s.root,
                                 self.say)
        self.say(f"{found.source} has {self.version}: {found.checked}")
        return found

    def from_request(self) -> int:
        """apply_update: the whole of it."""
        s = self.s
        if os.geteuid() != s.root:
            self.say("only root's ser2netweb-update.service installs an update: nothing done")
            return 1
        unfinished = os.path.lexists(self.note_path())   # (an update a run before began)
        try:
            self.open_updates()
        except FileNotFoundError:
            if not unfinished:
                return 0   # (no updates folder: no request)
        except OSError as e:
            self.say(f"{os.path.join(self.data_dir, UPDATES_DIR)} can't be used ({_why(e)}; a "
                     "link is never followed)"
                     + (": the update a run before began is finished without it" if unfinished
                        else ": nothing done"))
            if not unfinished:
                self.cool_down()
                return 1
        before = _lstat_at(self.updates, REQUEST_FILE) if self.updates >= 0 else None
        if before is None and not unfinished:
            return 0   # (started without a request)
        locked = ""
        try:
            program = self.program = _Program(s.binary)
            if not program.lock(s.lock_wait, s.poll):
                self.say("another update is in progress: nothing done"
                         + (", the request stays" if before is not None else ""))
                self.cool_down()
                return BUSY_EXIT
        except OSError as e:   # (a read-only /usr/local: the request is answered below)
            locked = f"{os.path.dirname(s.binary)} can't be written ({_why(e)})"
        if self.program is not None and not locked:
            finished = self.finish(self.program)
            if finished is not None:
                # the program may have changed under this process: a request is for the
                # next run, which the path unit starts as soon as this one ends
                if os.path.lexists(self.note_path()):
                    self.cool_down()
                elif before is not None:
                    self._say("update: the request that waits is taken up by the next run")
                return finished
        if not self.installed():
            # the binary before, run by the unit for an update the installed one could not
            # finish: that was all it was for; a request is the installed binary's to take
            if before is not None:
                self._say(f"update: {self.running()} is not {s.binary}: it takes no request "
                          "(the request stays for the installed binary)")
            return 0
        if before is None:
            if locked:
                self.say(f"an update a run before began did not end, and {locked}: it can't "
                         "be finished")
                self.cool_down()
                return 1
            return 0
        # step 1: the request, read and taken away
        asked = _read_json_at(self.updates, REQUEST_FILE)
        if not _take_away(self.updates, REQUEST_FILE):
            self.say(f"{REQUEST_FILE} could not be taken away: nothing done")
            self.cool_down()
            return 1
        if isinstance(asked, dict) and isinstance(asked.get("id"), str) \
                and _ID.fullmatch(asked["id"]):
            self.rid = asked["id"]
        request = valid_request(asked)
        if request is None:
            what = ("a link" if stat.S_ISLNK(before.st_mode) else
                    "not a file" if not stat.S_ISREG(before.st_mode) else
                    f"larger than {JSON_MAX_BYTES} bytes" if before.st_size > JSON_MAX_BYTES
                    else "not a JSON object that says what a request must")
            return self.refuse(f"{REQUEST_FILE} is not a request ({what})")
        self.version = request["version"]
        self.say(f"asked for by {_line(request.get('requested_by', ''), 60)!r}; this binary "
                 f"is {s.version}")
        if locked or self.program is None:
            return self.refuse(locked)
        if not newer(self.version, s.version):
            return self.refuse(f"{self.version} is not newer than the installed {s.version}")
        try:
            found = self.verified()
            wish, asset = request["asset"], found.asset
            if (wish["key"], wish["name"], wish["sha256"], wish["size"]) != (
                    asset.key, asset.name, asset.sha256, asset.size):
                raise _Refused(
                    f"the request is for {_line(wish['name'], 80)} ({_line(wish['size'], 20)} "
                    f"bytes, SHA-256 {_line(wish['sha256'], 64)}), and this installation's file "
                    f"of the release is {asset.name} ({asset.size} bytes, SHA-256 "
                    f"{asset.sha256})")
            src = self.staged(asset.name)
        except _Refused as e:
            return self.refuse(str(e), e.retry)
        try:
            return self.install(self.program, found, src)
        finally:
            os.close(src)

    def from_file(self, version: str, staged_file: str, request_id: str) -> int:
        """install_release: steps 2 to 6."""
        s = self.s
        self.version = version if isinstance(version, str) and _VERSION.fullmatch(version) else ""
        self.rid = request_id if _ID.fullmatch(request_id or "") else secrets.token_hex(8)
        if os.geteuid() != s.root:
            self.say("only root installs an update of this binary (sudo): nothing done")
            return 1
        if not self.version:
            self.say(f"{_line(version, 40)!r} is not a release version X.Y.Z: nothing done")
            return 1
        try:
            self.open_updates()
        except OSError as e:
            self.say(f"{os.path.join(self.data_dir, UPDATES_DIR)} can't be used ({_why(e)}; a "
                     "link is never followed): nothing done")
            return 1
        try:
            program = self.program = _Program(s.binary)
            if not program.lock(0.0, s.poll):
                self.say("another update is in progress: nothing done")
                return 1
        except OSError as e:
            return self.refuse(f"{os.path.dirname(s.binary)} can't be written ({_why(e)})")
        if self.finish(program, own_request=self.rid) is not None:
            # the program may have changed under this process. No outcome.json for this
            # command's request: the one finish() wrote is for the version that runs (it
            # waits for that update's answer in pending.json, which finish() wrote)
            self._say(f"update {version}: nothing done: an update a run before began did "
                      "not end, and was finished first (above): run this again")
            return 1
        if not newer(self.version, s.version):
            return self.refuse(f"{self.version} is not newer than the installed {s.version}")
        try:
            found = self.verified()
            try:
                src = _open_regular(staged_file)
            except OSError as e:
                raise _Refused(f"{staged_file} can't be used ({_why(e)})") from None
        except _Refused as e:
            return self.refuse(str(e), e.retry)
        try:
            return self.install(program, found, src)
        finally:
            os.close(src)


def _last(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return _line(lines[-1], 200) if lines else "no message"


def _when(t: object) -> str:
    """An epoch time as the local time, for the journal."""
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        return "at a time it did not note"
    try:
        return time.strftime("at %Y-%m-%d %H:%M:%S", time.localtime(t))
    except (ValueError, OverflowError, OSError):
        return "at a time it did not note"


@contextmanager
def _stoppable(run: _Run) -> Iterator[None]:
    """While an update runs, SIGTERM and SIGINT only say "stop": the update ends at its
    next safe point (before the swap: nothing changed; after it: rolled back)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(_signum: int, _frame: object) -> None:
        run.stopped = True

    kept = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in kept.items():
            signal.signal(sig, handler)


def apply_update(data_dir: str, *, system: Optional[System] = None,
                 say: Optional[Callable[[str], None]] = None) -> int:
    """--apply-update, as root from ser2netweb-update.service: install what request.json
    in <data_dir>/updates/ asks for, when it is a genuine newer release (module
    docstring). Exit code 0: installed, or there was no request; 1: refused (nothing
    changed) or rolled back; outcome.json says which, the journal why; BUSY_EXIT: another
    update holds the lock (nothing done). A process that is not the installed binary (the
    unit's fallback, ser2netweb.previous) only finishes an update a run before began, and
    takes no request."""
    run = _Run(system or System(), data_dir, say or _print)
    try:
        with _stoppable(run):
            return run.from_request()
    except Exception as e:
        return run.failed(e)
    finally:
        run.close()


def install_release(data_dir: str, version: str, staged_file: str, *, request_id: str = "",
                    system: Optional[System] = None,
                    say: Optional[Callable[[str], None]] = None) -> int:
    """`sudo ser2netweb --update`, once the command line has checked and staged a release
    as root: the updater's steps 2 to 6 for `version` (X.Y.Z, newer than this binary)
    from `staged_file`, a file of root's own (a root-only temporary folder). The release is
    verified here again, from the sources root trusts, and the file copied while it is
    hashed. `request_id`: the id pending.json was written with, which the new version puts
    into its result.json (without it the update is rolled back after HEALTH_TIMEOUT_S).
    <data_dir>/updates/ must exist: outcome.json is written there. Exit code as
    apply_update's."""
    run = _Run(system or System(), data_dir, say or _print)
    try:
        with _stoppable(run):
            return run.from_file(version, staged_file, request_id)
    except Exception as e:
        return run.failed(e)
    finally:
        run.close()


# ---------------------------------------------------------------------------------------
# what ser2netweb itself does (install.Installer)
# ---------------------------------------------------------------------------------------
def _in_unit(cgroup_file: str, unit: str) -> Optional[bool]:
    """Whether this process runs in the systemd unit `unit`, by its control group; None
    when that can't be told (no such file, a control group namespace)."""
    try:
        with open(cgroup_file, encoding="ascii", errors="replace") as fh:
            lines = fh.read(JSON_MAX_BYTES).splitlines()
    except OSError:
        return None
    groups = [ln.split(":", 2)[2] for ln in lines if ln.count(":") >= 2]
    if not groups or all(g in ("", "/") for g in groups):
        return None
    return any(unit in g.split("/") for g in groups)


@dataclasses.dataclass
class SystemdInstaller(Installer):
    """ser2netweb-install.sh's installation: root's updater installs and restarts."""
    kind: str = LINUX_SYSTEMD
    restarts: bool = True
    system: System = dataclasses.field(default_factory=System)

    def available(self) -> tuple[bool, str]:
        s = self.system
        again = (f"run {INSTALL_SCRIPT} of this release again (sudo sh {INSTALL_SCRIPT}, "
                 "without --no-self-update)")
        missing = [name for name in (UPDATE_PATH_UNIT, UPDATE_SERVICE_UNIT)
                   if not os.path.isfile(os.path.join(s.unit_dir, name))]
        if missing:
            return False, (f"the updater's units are not installed ({', '.join(missing)} in "
                           f"{s.unit_dir}): {again}")
        if not glob.glob(os.path.join(glob.escape(s.unit_dir), "*.wants", UPDATE_PATH_UNIT)):
            return False, (f"self-update is switched off on this system ({UPDATE_PATH_UNIT} is "
                           f"not enabled): sudo systemctl enable --now {UPDATE_PATH_UNIT}")
        trust = read_trust(s.trust_file, s.root)
        if trust.problem:
            return False, trust.problem
        if not trust.sources:
            return False, f"{s.trust_file} lists no source the updater can use"
        return True, ""

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        """request.json is written: the path unit has seen it and starts root's updater,
        which takes it from there. Nothing is left to do but to refuse a data folder the
        path unit does not watch."""
        watched = self.system.data_dir
        if os.path.realpath(data_dir) != os.path.realpath(watched):
            raise InstallError(f"the updater watches {watched}, and this ser2netweb's data is "
                               f"in {data_dir}: update it with {INSTALL_SCRIPT}")


_replaced: list[str] = []   # the version this process put in its binary's place


@dataclasses.dataclass
class ExeInstaller(Installer):
    """The binary run by hand: replaced in place, restarted by whoever runs it."""
    kind: str = LINUX_EXE
    restarts: bool = False
    system: System = dataclasses.field(default_factory=System)

    def _executable(self) -> str:
        s = self.system
        frozen = getattr(sys, "frozen", False) if s.frozen is None else s.frozen
        return (sys.executable if s.executable is None else s.executable) if frozen else ""

    def available(self) -> tuple[bool, str]:
        exe = self._executable()
        if not exe:
            return False, "this is not the standalone binary"
        if _replaced:
            return False, (f"ser2netweb {_replaced[0]} is in place already and runs from the "
                           "next start: restart ser2netweb first")
        folder = os.path.dirname(exe)
        if not os.path.isfile(exe) or os.path.islink(exe):
            return False, f"{exe} is not a regular file: replace it by hand"
        if not os.access(folder, os.W_OK | os.X_OK):
            if posixpath.normpath(exe) == posixpath.normpath(self.system.binary):
                return False, (f"{exe} is root's: update it as root (sudo ser2netweb --update), "
                               f"or with {INSTALL_SCRIPT} of the new release")
            return False, (f"this account can't write {folder}: replace {exe} with the new "
                           "release's file by hand")
        if running_archive(exe) is None:
            return False, ("this build can't replace its program file while it runs: stop "
                           f"ser2netweb and put the new file in place of {exe}")
        return True, ""

    def begin(self, data_dir: str, request: dict[str, Any]) -> None:
        """Replace the running program with the staged file `request` names, when it has
        the size and SHA-256 the request gives (ser2netweb's own, made from the release it
        verified); the program before stays as <name>.previous. Raises InstallError, and
        then nothing has changed."""
        ok, why = self.available()
        if not ok:
            raise InstallError(why)
        asked = valid_request(request)
        if asked is None or not NAME.fullmatch(asked["asset"]["name"]):
            raise InstallError("the request does not name a release file")
        asset = asked["asset"]
        exe = self._executable()
        reader, launcher = running_archive(exe), os.environ.get(LAUNCHER_ARCHIVE)
        named = launcher is not None and same_file(launcher, exe)   # (while the file is there)
        try:
            program = _Program(exe)
        except OSError as e:
            raise InstallError(f"{exe}: {_why(e)}") from None
        try:
            src = -1
            try:
                at = os.open(data_dir, _DIR)
                try:
                    for folder in (UPDATES_DIR, STAGED_DIR, asked["version"]):
                        deeper = os.open(folder, _DIR | os.O_NOFOLLOW, dir_fd=at)
                        os.close(at)
                        at = deeper
                    src = _open_regular(asset["name"], at)
                finally:
                    os.close(at)
                program.copy(src, asset["size"], asset["sha256"])
                program.swap()
                was = os.path.join(program.folder, program.previous)
                point_at(reader, was, was if named else None)
                _replaced.append(asked["version"])
                program.commit()
            except _Refused as e:
                raise InstallError(str(e)) from None
            except OSError as e:
                program.discard()
                raise InstallError(f"{asset['name']} of {asked['version']} could not be put in "
                                   f"place of {program.path} ({_why(e)})") from None
            finally:
                if src >= 0:
                    os.close(src)
        finally:
            program.close()


def installer(system: Optional[System] = None) -> Installer:
    """How this installation installs a staged release: LINUX_SYSTEMD when this process is
    the service ser2netweb-install.sh set up (its binary, in the unit ser2netweb.service):
    root's updater does it and restarts, and available() says when its units are missing
    or switched off; else LINUX_EXE, a binary run by hand, replaced in place where its
    folder can be written."""
    s = system or System()
    frozen = getattr(sys, "frozen", False) if s.frozen is None else s.frozen
    exe = sys.executable if s.executable is None else s.executable
    if frozen and posixpath.normpath(exe) == posixpath.normpath(s.binary):
        unit = _in_unit(s.cgroup_file, s.service)
        if unit or (unit is None and bool(os.environ.get("INVOCATION_ID"))):
            return SystemdInstaller(system=s)
    return ExeInstaller(system=s)
