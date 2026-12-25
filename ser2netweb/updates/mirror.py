"""ser2netweb --make-update-mirror DIR [--version X]: fill a folder with a release from GitHub,
for nodes that take their updates from a network folder (a source "folder") or a web server
that serves it (a source "url").

The folder gets the release's update-manifest.json, its SHA256SUMS and every file the
manifest lists, each downloaded only after the checks: the manifest must agree with
SHA256SUMS and with the SHA-256 GitHub's API lists for each file, and GitHub must have an
attestation that release.yml built the manifest and each file for that tag; each file must
have its size and SHA-256. A file that is there already with both is kept. Everything is
downloaded beside what is there (<name>.new) and gets its name only once all of it is there,
the manifest last: until then the folder stays the release it was, also when the run is cut
off. The files of the release it replaces are removed then (only those its manifest listed,
and what a run that was cut off left: update-manifest.json.new says which). File names come
from the manifest, which allows plain names only: nothing is written outside DIR. Blocking.
"""
from __future__ import annotations

import os
from typing import Callable, Optional

from . import MANIFEST, SUMS, github
from .manifest import (NAME, ManifestError, check_sums, parse, parse_sums, sha256_file,
                       verify_folder)
from .net import FetchError, download
from .version import parse as parse_version


NEW = ".new"   # what a file is called until all of them are there


class MirrorError(Exception):
    """Why the folder could not be filled (English)."""


def _inside(folder: str, name: str) -> str:
    """The path of `name` in `folder`; MirrorError for a name that is not a plain file name
    or would lead elsewhere."""
    if not NAME.fullmatch(name):
        raise MirrorError(f"{name!r} is not a plain file name")
    path = os.path.join(folder, name)
    real_folder = os.path.realpath(folder)
    if os.path.dirname(os.path.realpath(path)) != real_folder and not os.path.islink(path):
        raise MirrorError(f"{name} would be written outside {folder}")
    return path


def _put(tmp: str, path: str) -> None:
    """Rename `tmp` over `path`, tried again for a moment while a node reads it (Windows
    refuses then). Raises OSError."""
    from ..config import replace_when_free

    replace_when_free(tmp, path)


def _is(path: str, sha256: str, size: int) -> bool:
    """Whether `path` is a regular file (no link) with that SHA-256 and size."""
    try:
        return os.path.isfile(path) and not os.path.islink(path) \
            and sha256_file(path) == (sha256, size)
    except OSError:
        return False


def _write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.remove(tmp)
    with open(tmp, "xb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    _put(tmp, path)


def _old_names(folder: str, manifest: str = MANIFEST) -> set[str]:
    """The files the manifest in `folder` (a release mirrored before) lists."""
    try:
        with open(os.path.join(folder, manifest), "rb") as fh:
            return {a.name for a in parse(fh.read()).assets.values()}
    except (OSError, ManifestError):
        return set()


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def make_mirror(folder: str, version: Optional[str] = None, *,
                say: Callable[[str], None] = print, api: Optional[str] = None,
                site: Optional[str] = None) -> str:
    """Fill `folder` with the release `version` (X.Y.Z; default: the latest). Returns the
    version mirrored; raises MirrorError."""
    try:
        if version:
            v = parse_version(version)
            if v is None:
                raise MirrorError(f"{version!r} is not a version X.Y.Z")
            if not v.is_release:
                raise MirrorError(f"{version} is a pre-release: a mirror holds releases only")
            rel = github.release(f"v{v}", api=api)
        else:
            found, _etag = github.latest_release(api=api)
            if found is None:  # (a 304, which a request without an ETag doesn't get)
                raise MirrorError("GitHub named no release")
            rel = found
        if not github.is_release(rel):
            raise MirrorError(f"{rel.tag} is a pre-release or a draft")
        say(f"release {rel.tag}: the update manifest and {SUMS}")
        raw_manifest, raw_sums = github.manifest_and_sums(rel.tag, site=site)
    except FetchError as e:
        if e.status == 404:
            raise MirrorError("GitHub has no such release, or the release has no update "
                              f"manifest (releases before 3.3.0): {e}") from None
        raise MirrorError(f"GitHub: {e}") from None
    try:
        manifest, sums = parse(raw_manifest), parse_sums(raw_sums)
    except ManifestError as e:
        raise MirrorError(f"{rel.tag}: {e}") from None
    if manifest.tag != rel.tag:
        raise MirrorError(f"the manifest of {rel.tag} is for {manifest.tag}")
    if problems := check_sums(manifest, sums):
        raise MirrorError(f"the manifest of {rel.tag} does not agree with {SUMS}: "
                          + ", ".join(f"{code} {name}" for code, name in problems))
    for a in manifest.assets.values():
        listed = (rel.files.get(a.name) or {}).get("digest", "")
        if listed.startswith("sha256:") and listed[7:] != a.sha256:
            raise MirrorError(f"GitHub lists another SHA-256 for {a.name} than the manifest")
    for sha, name in [(manifest.sha256, MANIFEST)] + [(a.sha256, a.name)
                                                       for a in manifest.assets.values()]:
        att = github.attestation(sha, rel.tag, api=api)
        if att.state != "ok":
            why = {"missing": "GitHub has none", "other": f"it names {att.detail}",
                   "listed": "its bundle could not be read",
                   "unknown": f"GitHub's API could not be asked: {att.detail}"}[att.state]
            raise MirrorError(f"no attestation that {github.WORKFLOW} built {name} for "
                              f"{rel.tag} ({why})")
    say(f"{MANIFEST} and {len(manifest.assets)} files attested by {github.WORKFLOW} at {rel.tag}")
    os.makedirs(folder, exist_ok=True)
    cut_off = _old_names(folder, MANIFEST + NEW)   # (of a run that was cut off)
    old = _old_names(folder) | cut_off
    for name in sorted(cut_off):
        _remove(_inside(folder, name + NEW + ".part"))   # (killed in the middle of a file)
        if name not in manifest.files():
            _remove(_inside(folder, name + NEW))
    fetched = []
    try:
        _write(_inside(folder, MANIFEST + NEW), raw_manifest)
        for a in manifest.assets.values():
            path, new = _inside(folder, a.name), _inside(folder, a.name + NEW)
            if _is(path, a.sha256, a.size):
                say(f"{a.name}: there already")
                _remove(new)
                continue
            if _is(new, a.sha256, a.size):
                say(f"{a.name}: downloaded already")
            else:
                say(f"{a.name}: downloading {a.size} bytes")
                try:
                    download(github.file_url(rel.tag, a.name, site), new, size=a.size,
                             sha256=a.sha256)
                except FetchError as e:
                    raise MirrorError(f"{a.name}: {e}") from None
            fetched.append((new, path))
        # everything is there: now the names, in a moment
        for new, path in fetched:
            _put(new, path)
        _write(_inside(folder, SUMS), raw_sums)
        _write(_inside(folder, MANIFEST), raw_manifest)
        _remove(_inside(folder, MANIFEST + NEW))
    except OSError as e:
        raise MirrorError(f"{folder}: {e.strerror or e}") from None
    for name in sorted(old - set(manifest.files())):
        try:
            path = _inside(folder, name)
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
                say(f"{name}: removed (of the release before)")
        except (OSError, MirrorError):
            pass
    if problems_left := verify_folder(folder):
        raise MirrorError("the folder does not agree with its manifest: "
                          + "; ".join(problems_left))
    say(f"{folder} holds ser2netweb {manifest.version}")
    return manifest.version
