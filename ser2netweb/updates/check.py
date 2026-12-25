"""One update check: ask the sources of updates.sources in turn, the first that answers
wins; read its manifest and SHA256SUMS, and decide what the release it has is for this node.

  github  GitHub's latest release. Its version is compared first: only a newer one's
          update-manifest.json and SHA256SUMS are fetched (and kept: an unchanged release,
          by its ETag, asks nothing more). The manifest's checksums must equal SHA256SUMS
          and the SHA-256 GitHub's API lists for each file; GitHub's attestation of the
          manifest must name release.yml at the tag (best effort: when the API can't be
          asked, that is said, not held against it). Nothing a check asks tells which kind
          of installation asks.
  folder  update-manifest.json and SHA256SUMS in a folder; this installation's file must be
  url     there with its size. A web server with the same files (url). Either is compared
          with GitHub's manifest of the same release while updates.require_github_match: a
          difference rejects it, GitHub out of reach leaves it unverified (an admin decides).
  peer    a cluster node that relays what it downloaded (relay.py): its manifest and
          SHA256SUMS, asked with the cluster key (only by the running ser2netweb). Compared
          with GitHub's manifest of the release as a folder's is; GitHub out of reach, the
          node's vouch decides: it checked the release against GitHub itself (available,
          verification "relay": "vouched"), or it did not (unverified). A node that relays
          nothing because its own check found no newer release than this node runs answers
          "current" when no other source does.

The result (a dict, as GET /api/v1/updates shows it; `problems` as codes with their values,
put into words by problem_text in the reader's language):
  state   current     no newer release (a pre-release or an older version is never offered)
          available   a newer release, verified
          unverified  a newer release that could not be verified completely (see problems)
          rejected    a newer release whose files don't agree (checksums, GitHub's): not offered
          failed      no source answered
Blocking (run it off the event loop).
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
import time
from typing import Any, Optional

from ..i18n import _
from . import MANIFEST, SUMS, github
from .manifest import (MANIFEST_MAX_BYTES, SUMS_MAX_BYTES, Manifest, ManifestError, check_sums,
                       parse, parse_sums)
from .net import FetchError, fetch, file_address
from .version import classify, newer
from .version import parse as parse_version

STATES = ("off", "pending", "current", "available", "unverified", "rejected", "failed")
SETTLE_S = 1.0   # a folder's files that don't agree are read again this much later


@dataclasses.dataclass
class Cache:
    """What a check keeps for the next one (the state file): GitHub's ETag of the latest
    release with the release's tag, manifest, SHA256SUMS and the SHA-256 the API lists for
    each file ("sha256:…" by name); the checksums GitHub attested (only "ok" is kept); when
    GitHub's rate limit lets the API be asked again."""
    etag: str = ""
    tag: str = ""
    manifest: bytes = b""
    sums: bytes = b""
    digests: dict[str, str] = dataclasses.field(default_factory=dict)
    attested: dict[str, str] = dataclasses.field(default_factory=dict)
    retry_at: float = 0.0


@dataclasses.dataclass
class Found:
    """What a source has: its manifest and SHA256SUMS (and both as they were fetched: the
    files a staged release keeps)."""
    manifest: Manifest
    sums: dict[str, str]
    files: dict[str, dict] = dataclasses.field(default_factory=dict)  # GitHub's list
    raw_manifest: bytes = b""
    raw_sums: bytes = b""
    # a cluster node's (relay.read_offer): {"files": [the names it has], "vouch": {...}}
    relay: dict[str, Any] = dataclasses.field(default_factory=dict)


def _problem(code: str, *args: object) -> dict[str, Any]:
    return {"code": code, "args": [str(a) for a in args]}


def problem_text(code: str, args: list[str]) -> str:
    """A problem of a check in words (the current language)."""
    a = list(args) + [""] * 3
    texts = {
        "no-source": lambda: _("No update source is set (Settings → Updates)."),
        "source-failed": lambda: f"{a[0]}: {a[1]}",
        "rate-limited": lambda: _("GitHub’s limit of requests from this address is reached; "
                                  "asked again after {0} UTC.").format(a[0]),
        "peer-elsewhere": lambda: _("The cluster node {0} is asked by the running ser2netweb "
                                    "only.").format(a[0]),
        "peer-nothing": lambda: _("The cluster node {0} relays no release now.").format(a[0]),
        "peer-vouched": lambda: _("GitHub could not be reached to check the files of {0} "
                                  "({1}); that node checked them against GitHub before it "
                                  "relayed them.").format(a[0], a[1]),
        "manifest-invalid": lambda: _("The update manifest of {0} can’t be read: {1}").format(
            a[0], a[1]),
        "sums-missing": lambda: _("SHA256SUMS does not list {0}.").format(a[0]),
        "sums-differ": lambda: _("The checksum of {0} differs from SHA256SUMS.").format(a[0]),
        "manifest-differs": lambda: _("The update manifest differs from its line in "
                                      "SHA256SUMS."),
        "digest-differs": lambda: _("GitHub lists another SHA-256 for {0}.").format(a[0]),
        "version-differs": lambda: _("The update manifest is for {0}, the release is {1}.")
        .format(a[0], a[1]),
        "prerelease": lambda: _("{0} is a pre-release: it is not offered.").format(a[0]),
        "attestation-missing": lambda: _("GitHub has no attestation that the release workflow "
                                         "built {0}.").format(a[0]),
        "attestation-other": lambda: _("GitHub’s attestation of {0} names another workflow or "
                                       "tag ({1}).").format(a[0], a[1]),
        "attestation-unknown": lambda: _("GitHub’s attestations could not be checked ({0}).")
        .format(a[0]),
        "github-mismatch": lambda: _("The files of {0} at {1} differ from GitHub’s release: "
                                     "they are not offered.").format(a[0], a[1]),
        "github-missing": lambda: _("GitHub has no release {0} with an update manifest, so "
                                    "{1} can’t be checked against it.").format(a[0], a[1]),
        "github-unreachable": lambda: _("GitHub could not be reached to check the files at "
                                        "{0} ({1}): an admin decides whether to trust them.")
        .format(a[0], a[1]),
        "asset-missing": lambda: _("{0} does not hold {1}, the file this installation "
                                   "needs.").format(a[0], a[1]),
        "min-from": lambda: _("{0} updates by itself only from {1} or newer: update this "
                              "installation by hand.").format(a[0], a[1]),
        "no-manifest": lambda: _("The release {0} has no update manifest.").format(a[0]),
    }
    make = texts.get(code)
    return make() if make else code + (": " + ", ".join(args) if args else "")


def _read_file(path: str, max_bytes: int) -> bytes:
    with open(path, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ManifestError(f"{os.path.basename(path)} is larger than {max_bytes} bytes")
    return data


def _parsed(raw_manifest: bytes, raw_sums: bytes, where: str) -> Found:
    try:
        return Found(parse(raw_manifest), parse_sums(raw_sums), raw_manifest=raw_manifest,
                     raw_sums=raw_sums)
    except ManifestError as e:
        raise _Unusable(_problem("manifest-invalid", where, e)) from None


class _Unusable(Exception):
    """A source whose files can't be read as a release (its problem)."""

    def __init__(self, problem: dict[str, Any]) -> None:
        super().__init__(problem["code"])
        self.problem = problem


@dataclasses.dataclass
class _Run:
    """One check's working state."""
    current: str
    asset_key: Optional[str]
    cache: Cache
    now: float
    api: Optional[str]
    site: Optional[str]
    peers: Any = None   # relay.Peers: how cluster nodes are asked (None: they are not)
    problems: list = dataclasses.field(default_factory=list)
    sources: list = dataclasses.field(default_factory=list)
    verification: dict = dataclasses.field(default_factory=dict)


def _from_github(run: _Run) -> Optional[Found]:
    """GitHub's latest release, when it is newer than this version (None: it isn't)."""
    c = run.cache
    if c.retry_at > run.now:
        when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(c.retry_at))
        raise _Unusable(_problem("rate-limited", when))
    try:
        rel, etag = github.latest_release(c.etag if c.manifest or c.tag else "", api=run.api)
    except FetchError as e:
        if e.retry_at:
            c.retry_at = e.retry_at
            raise _Unusable(_problem("rate-limited", time.strftime(
                "%Y-%m-%d %H:%M", time.gmtime(e.retry_at)))) from None
        raise
    if rel is None:  # unchanged since the last check: what it had is kept
        if not c.tag:  # (a 304 to a request without an ETag)
            c.etag = ""
            raise FetchError("GitHub's answer names no release")
    else:
        c.etag = etag
        if not github.is_release(rel):  # (releases/latest never is one)
            run.problems.append(_problem("prerelease", rel.version))
            c.tag, c.manifest, c.sums, c.digests = rel.tag, b"", b"", {}
            return None
        if rel.tag != c.tag:
            c.tag, c.manifest, c.sums = rel.tag, b"", b""
        c.digests = {name: f["digest"] for name, f in rel.files.items() if f.get("digest")}
    tag = c.tag
    version = tag[1:] if tag.startswith("v") else tag
    if not newer(version, run.current):
        return None
    # what is kept of the release is used while it is usable; else (a download that was cut
    # off, a proxy's page in its place, files attached again since) both files are fetched,
    # and kept only once they are
    raw_manifest, raw_sums = c.manifest, c.sums
    if not _usable(raw_manifest, raw_sums, version, c.digests):
        c.manifest = c.sums = b""
        try:
            raw_manifest, raw_sums = github.manifest_and_sums(tag, site=run.site)
        except FetchError as e:
            if e.status == 404:
                raise _Unusable(_problem("no-manifest", tag)) from None
            raise
    found = _parsed(raw_manifest, raw_sums, f"GitHub {tag}")
    found.files = {name: {"digest": d} for name, d in c.digests.items()}
    if found.manifest.version != version:
        raise _Unusable(_problem("version-differs", found.manifest.version, version))
    if _usable(raw_manifest, raw_sums, version, c.digests):
        c.manifest, c.sums = raw_manifest, raw_sums
    return found


def _usable(raw_manifest: bytes, raw_sums: bytes, version: str,
            digests: dict[str, str]) -> bool:
    """Whether a GitHub release's manifest and SHA256SUMS can be kept for the next check:
    both can be read, are of `version`, agree with each other and with the SHA-256 the API
    lists for the release's files (`digests`)."""
    if not (raw_manifest and raw_sums):
        return False
    try:
        m, sums = parse(raw_manifest), parse_sums(raw_sums)
    except ManifestError:
        return False
    here = {a.name: a.sha256 for a in m.assets.values()}
    here.update({MANIFEST: m.sha256, SUMS: hashlib.sha256(raw_sums).hexdigest()})
    return m.version == version and not check_sums(m, sums) and not any(
        d.startswith("sha256:") and d[7:] != here[name]
        for name, d in digests.items() if name in here)


def _from_folder(path: str) -> Found:
    return _parsed(_read_file(os.path.join(path, MANIFEST), MANIFEST_MAX_BYTES),
                   _read_file(os.path.join(path, SUMS), SUMS_MAX_BYTES), path)


def _settled(read) -> Found:
    """A folder's or web server's files, read again once a second later when the manifest
    and SHA256SUMS don't agree: --make-update-mirror replaces one after the other, and a
    check may come in between."""
    found = read()
    if check_sums(found.manifest, found.sums):
        time.sleep(SETTLE_S)
        found = read()
    return found


def _from_url(url: str) -> Found:
    manifest = fetch(file_address(url, MANIFEST), max_bytes=MANIFEST_MAX_BYTES).body
    sums = fetch(file_address(url, SUMS), max_bytes=SUMS_MAX_BYTES).body
    return _parsed(manifest, sums, url)


def _from_peer(run: _Run, node: str) -> Found:
    """What the cluster node `node` relays (relay.py)."""
    if run.peers is None:
        raise _Unusable(_problem("peer-elsewhere", node))
    offer = run.peers.info(node)
    if not offer["version"]:
        raise _Unusable(_problem("peer-nothing", node))
    found = _parsed(offer["manifest"], offer["sums"], f"peer {node}")
    if found.manifest.version != offer["version"]:
        raise _Unusable(_problem("version-differs", found.manifest.version, offer["version"]))
    found.relay = {"files": offer["files"], "vouch": offer["vouch"]}
    return found


def _peer_is_current(run: _Run, node: str) -> bool:
    """Whether the cluster node `node`, which relays nothing, runs no newer version than
    this one and its own check found it up to date (its /api/cluster/local answer)."""
    peers = run.peers
    if getattr(peers, "cluster", None) is None:
        return False

    async def ask() -> Any:
        return await peers.cluster.fetch_peer(await peers._find(node), timeout=peers.timeout)
    try:
        data = peers._call(ask(), peers.timeout * 6)
    except (FetchError, OSError):
        return False
    updates = data.get("updates") if isinstance(data, dict) else None
    return isinstance(updates, dict) and updates.get("state") == "current" \
        and parse_version(data.get("version")) is not None \
        and not newer(data.get("version"), run.current)


def _attest(run: _Run, sha256: str, name: str, tag: str) -> str:
    """GitHub's attestation of one file (cached once it is "ok"); its problem added."""
    if run.cache.attested.get(sha256) == "ok":
        return "ok"
    if run.cache.retry_at > run.now:
        result = github.Attestation("unknown", "rate limit")
    else:
        result = github.attestation(sha256, tag, api=run.api)
    if result.retry_at:
        run.cache.retry_at = result.retry_at
    if result.state == "ok":
        run.cache.attested[sha256] = "ok"
    elif result.state == "missing":
        run.problems.append(_problem("attestation-missing", name))
    elif result.state == "other":
        run.problems.append(_problem("attestation-other", name, result.detail))
    elif result.state == "unknown":
        run.problems.append(_problem("attestation-unknown", result.detail))
    return result.state


def _verify_github(run: _Run, found: Found) -> tuple[bool, bool]:
    """(rejected, unverified) of a release from GitHub. The manifest's attestation is looked
    up, not the one of this installation's file: the manifest, attested, vouches for every
    file's SHA-256, and the lookup of one file's would tell GitHub which kind of
    installation asks (a download checks the file against the manifest)."""
    m = found.manifest
    rejected = False
    for a in m.assets.values():
        listed = (found.files.get(a.name) or {}).get("digest", "")
        if listed.startswith("sha256:") and listed[7:] != a.sha256:
            run.problems.append(_problem("digest-differs", a.name))
            rejected = True
    state = _attest(run, m.sha256, MANIFEST, m.tag)
    run.verification["attestation"] = state
    return rejected, state in ("other", "missing")


def _verify_elsewhere(run: _Run, found: Found, where: str, path: str,
                      require_github: bool) -> tuple[bool, bool]:
    """(rejected, unverified) of a release from a folder or URL: this installation's file
    there (a folder), GitHub's manifest of the release the same."""
    m = found.manifest
    asset = m.asset(run.asset_key) if run.asset_key else None
    if path and asset is not None:
        try:
            size = os.stat(os.path.join(path, asset.name)).st_size
        except OSError:
            size = -1
        if size != asset.size:
            run.problems.append(_problem("asset-missing", path, asset.name))
    if not require_github:
        run.verification["github"] = "skipped"
        return False, False
    return _compare_github(run, found, where)


def _compare_github(run: _Run, found: Found, where: str) -> tuple[bool, bool]:
    """(rejected, unverified) by GitHub's manifest of the release `found` is (verification
    "github" says how it went). When it has the same files, GitHub's manifest takes the
    place of the source's: what else it says (min_from, the date, the notes) is GitHub's."""
    m = found.manifest
    try:
        raw = github.manifest_of(m.tag, site=run.site)
    except FetchError as e:
        if e.status == 404:
            run.verification["github"] = "missing"
            run.problems.append(_problem("github-missing", m.version, where))
            return True, False
        run.verification["github"] = "unreachable"
        run.problems.append(_problem("github-unreachable", where, e))
        return False, True
    try:
        theirs = parse(raw)
    except ManifestError as e:
        run.verification["github"] = "unreadable"
        run.problems.append(_problem("manifest-invalid", f"GitHub {m.tag}", e))
        return False, True
    if not m.same_release(theirs):
        run.verification["github"] = "mismatch"
        run.problems.append(_problem("github-mismatch", m.version, where))
        return True, False
    run.verification["github"] = "match"
    if theirs.sha256 != m.sha256:
        found.manifest, found.raw_manifest = theirs, raw
        if MANIFEST in found.sums:   # (its line there was the source's manifest's)
            found.sums = {**found.sums, MANIFEST: theirs.sha256}
            found.raw_sums = "".join(f"{sha}  {name}\n" for name, sha in
                                     found.sums.items()).encode("utf-8")
    return False, False


def _verify_peer(run: _Run, found: Found, where: str,
                 require_github: bool) -> tuple[bool, bool]:
    """(rejected, unverified) of a release a cluster node relays: this installation's
    file there; GitHub's manifest of the release the same, as for a folder; GitHub out of
    reach, the node's vouch: it compared the release with GitHub itself (verification
    "relay": "vouched"), or it did not ("none": unverified)."""
    m = found.manifest
    vouched = (found.relay.get("vouch") or {}).get("github") in ("attested", "match")
    asset = m.asset(run.asset_key) if run.asset_key else None
    if asset is not None and asset.name not in (found.relay.get("files") or []):
        run.problems.append(_problem("asset-missing", where, asset.name))
    run.verification["relay"] = "vouched" if vouched else "none"
    if not require_github:
        run.verification["github"] = "skipped"
        return False, False
    before = len(run.problems)
    rejected, unverified = _compare_github(run, found, where)
    if run.verification["github"] == "unreachable" and vouched:
        why = run.problems.pop(before)["args"][1:]   # (the node vouches: no admin decides)
        run.problems.append(_problem("peer-vouched", where, *why))
        return False, False
    return rejected, unverified


def run_check(settings, current: str, asset_key: Optional[str], cache: Cache,
              now: Optional[float] = None, *, api: Optional[str] = None,
              site: Optional[str] = None, keep: Optional[dict] = None,
              peers: Any = None) -> dict[str, Any]:
    """Check the sources of `settings` (UpdateSettings) for a release newer than `current`;
    `asset_key`: the manifest's key of the file this installation would need (None: no
    such file, Docker). `cache` is updated in place. `api` / `site`: GitHub's API and web
    addresses (tests). `keep`: a dict that gets what the source that answered has, for
    the download that follows (stage.py): "source" (its UpdateSource) and "found" (Found,
    None when it has nothing newer). `peers`: how the cluster nodes of `peer` sources are
    asked (relay.Peers; None, as on the command line: they are not). Returns the result
    (module docstring)."""
    run = _Run(current, asset_key, cache, time.time() if now is None else now, api, site,
               peers)
    out: dict[str, Any] = {"state": "failed", "checked_at": run.now, "source": None,
                           "latest": None, "verification": run.verification,
                           "problems": run.problems, "sources": run.sources}
    if not settings.sources:
        run.problems.append(_problem("no-source"))
        return out
    idle: Optional[tuple[Any, dict[str, Any]]] = None   # a node that is up to date itself
    for s in settings.sources:
        before = len(run.problems)  # (those of the sources that did not answer)
        entry: dict[str, Any] = {"kind": s.kind, "where": s.where(), "state": "failed"}
        run.sources.append(entry)
        try:
            if s.kind == "github":
                found = _from_github(run)
            elif s.kind == "peer":
                found = _from_peer(run, s.node)
            elif s.kind == "folder":
                found = _settled(lambda path=s.path: _from_folder(path))
            else:
                found = _settled(lambda url=s.url: _from_url(url))
        except _Unusable as e:
            entry["error"] = problem_text(e.problem["code"], e.problem["args"])
            entry["problem"] = e.problem   # (for a page in another language)
            run.problems.append(e.problem)
            if e.problem["code"] == "peer-nothing" and idle is None \
                    and _peer_is_current(run, s.node):
                idle = (s, entry)
            continue
        except (FetchError, OSError, ManifestError) as e:
            why = getattr(e, "strerror", None) or str(e)
            entry["error"] = why
            run.problems.append(_problem("source-failed", s.label(), why))
            continue
        entry["state"] = "answered"
        out["source"] = {"kind": s.kind, "where": s.where()}
        # the problems of the sources that did not answer are in `sources`
        del run.problems[:before]
        if keep is not None:
            keep.update(source=s, found=found)
        return _decide(run, out, s, found, settings)
    if idle is not None:   # (no other source answered: that node has nothing newer)
        s, entry = idle
        entry.clear()
        entry.update(kind=s.kind, where=s.where(), state="answered")
        run.problems.clear()
        out.update(state="current", source={"kind": s.kind, "where": s.where()},
                   latest={"version": run.current})
        if keep is not None:
            keep.update(source=s, found=None)
    return out


def _decide(run: _Run, out: dict, source, found: Optional[Found], settings) -> dict[str, Any]:
    if found is None:  # (GitHub: nothing newer)
        out["state"] = "current"
        if run.cache.tag:
            out["latest"] = {"version": run.cache.tag.removeprefix("v")}
        return out
    m = found.manifest
    out["latest"] = {**m.view(), "kind": classify(run.current, m.version)}
    parsed = parse_version(m.version)
    if parsed is not None and not parsed.is_release:
        run.problems.append(_problem("prerelease", m.version))
        out["state"] = "current"
        return out
    if out["latest"]["kind"] is None:  # not newer (a folder may hold an older release)
        out["state"] = "current"
        return out
    sums = check_sums(m, found.sums)
    run.problems += [_problem(code, name) for code, name in sums]
    run.verification["sums"] = "failed" if sums else "ok"
    if source.kind == "github":
        rejected, unverified = _verify_github(run, found)
    elif source.kind == "peer":
        rejected, unverified = _verify_peer(run, found, source.label(),
                                            settings.require_github_match)
    else:
        rejected, unverified = _verify_elsewhere(
            run, found, source.label(), source.path if source.kind == "folder" else "",
            settings.require_github_match)
    m = found.manifest   # (GitHub's, once it was compared with it)
    out["latest"].update(m.view())
    if m.min_from and newer(m.min_from, run.current):
        run.problems.append(_problem("min-from", m.version, m.min_from))
    out["state"] = ("rejected" if sums or rejected else
                    "unverified" if unverified else "available")
    return out
