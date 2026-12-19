"""GitHub as an update source: the latest release (GitHub's releases/latest, never a draft
or a pre-release), a release's files, and the artifact attestations GitHub keeps for a
file's SHA-256 (release.yml makes one for every installable file and the manifest).

An attestation's bundle is read, not cryptographically verified (that needs Sigstore's
libraries): it comes over HTTPS from GitHub's API and must name this repository's
release.yml, run for the release's tag, and the file's SHA-256 (`gh attestation verify`
checks the signatures too). Requests to the API (api.github.com: the release, the
attestations) count against GitHub's limit of 60 an hour for an address; the release files
(github.com) don't. Blocking.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import json
import urllib.parse
from typing import Any, Optional

from . import MANIFEST, REPO, SUMS
from .manifest import MANIFEST_MAX_BYTES, SUMS_MAX_BYTES
from .net import FetchError, Fetched, fetch
from .version import parse as parse_version

API = "https://api.github.com"
SITE = "https://github.com"
API_MAX_BYTES = 512 * 1024          # a release's JSON (its notes, ~30 files)
ATTESTATIONS_MAX_BYTES = 4 * 1024 * 1024
WORKFLOW = ".github/workflows/release.yml"
_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
_PROVENANCE = "https://slsa.dev/provenance/"


@dataclasses.dataclass
class Release:
    tag: str
    version: str
    prerelease: bool
    draft: bool
    url: str                      # its page
    files: dict[str, dict]        # name -> {"size": int, "digest": "sha256:…" or ""}


def _release(body: bytes) -> Release:
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):   # (nested too deep: 3.10-3.13)
        raise FetchError("GitHub's answer is not JSON") from None
    if not isinstance(d, dict) or not isinstance(d.get("tag_name"), str):
        raise FetchError("GitHub's answer names no release")
    tag = d["tag_name"]
    files = {}
    for a in d.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str):
            files[a["name"]] = {"size": a.get("size") if isinstance(a.get("size"), int) else -1,
                                "digest": a.get("digest") if isinstance(a.get("digest"), str)
                                else ""}
    url = d["html_url"] if isinstance(d.get("html_url"), str) else ""
    return Release(tag=tag, version=tag[1:] if tag.startswith("v") else tag,
                   prerelease=d.get("prerelease") is True, draft=d.get("draft") is True,
                   url=url, files=files)


def _api(path: str, etag: str = "", max_bytes: int = API_MAX_BYTES,
         api: Optional[str] = None) -> Fetched:
    return fetch(f"{api or API}/repos/{REPO}/{path}", max_bytes=max_bytes, etag=etag,
                 headers=_HEADERS)


def latest_release(etag: str = "", api: Optional[str] = None) -> tuple[Optional[Release], str]:
    """(the latest release, the answer's ETag); (None, etag) when the ETag still holds
    (304, which GitHub doesn't count against the limit). Raises FetchError."""
    got = _api("releases/latest", etag, api=api)
    if got.status == 304:
        return None, etag
    return _release(got.body), got.etag


def release(tag: str, api: Optional[str] = None) -> Release:
    """The release of `tag` (vX.Y.Z). Raises FetchError (status 404: there is none)."""
    return _release(_api(f"releases/tags/{urllib.parse.quote(tag, safe='')}", api=api).body)


def file_url(tag: str, name: str, site: Optional[str] = None) -> str:
    """Where a release's file is downloaded (GitHub sends it on to its file storage)."""
    q = urllib.parse.quote
    return f"{site or SITE}/{REPO}/releases/download/{q(tag, safe='')}/{q(name, safe='')}"


def manifest_and_sums(tag: str, site: Optional[str] = None) -> tuple[bytes, bytes]:
    """The raw update-manifest.json and SHA256SUMS of the release `tag`. Raises
    FetchError (status 404: the release has no such file)."""
    manifest = fetch(file_url(tag, MANIFEST, site), max_bytes=MANIFEST_MAX_BYTES).body
    sums = fetch(file_url(tag, SUMS, site), max_bytes=SUMS_MAX_BYTES).body
    return manifest, sums


def manifest_of(tag: str, site: Optional[str] = None) -> bytes:
    """The raw update-manifest.json of the release `tag` (a folder's is compared with it).
    Raises FetchError (status 404: no such release, or one without a manifest)."""
    return fetch(file_url(tag, MANIFEST, site), max_bytes=MANIFEST_MAX_BYTES).body


@dataclasses.dataclass
class Attestation:
    """What GitHub says about a file's SHA-256:
      ok       a build provenance attestation from release.yml, run for the tag
      other    attestations, but none from release.yml for that tag (`detail`: whose)
      listed   attestations whose bundles the answer doesn't carry (not inspected)
      missing  none
      unknown  the API could not be asked (`detail`: why), e.g. its rate limit"""
    state: str
    detail: str = ""
    retry_at: Optional[float] = None


def _statement(bundle: Any) -> Optional[dict]:
    """The in-toto statement of a Sigstore bundle (its DSSE envelope's payload), else None."""
    try:
        payload = bundle["dsseEnvelope"]["payload"]
        statement = json.loads(base64.b64decode(payload, validate=True).decode("utf-8"))
    except (KeyError, TypeError, ValueError, binascii.Error, UnicodeDecodeError,
            RecursionError):   # (JSON nested too deep for Python 3.10 - 3.13's decoder)
        return None
    return statement if isinstance(statement, dict) else None


def _built_by(statement: dict, sha256: str) -> Optional[tuple[str, str, str]]:
    """(repository, workflow path, ref) of a build provenance statement about `sha256`,
    else None (another statement: an SBOM, another file)."""
    if not str(statement.get("predicateType", "")).startswith(_PROVENANCE):
        return None
    subjects = statement.get("subject") or []
    if not any(isinstance(s, dict) and isinstance(s.get("digest"), dict)
               and s["digest"].get("sha256") == sha256 for s in subjects):
        return None
    try:
        workflow = statement["predicate"]["buildDefinition"]["externalParameters"]["workflow"]
    except (KeyError, TypeError):
        return None
    if not isinstance(workflow, dict):
        return None
    return (str(workflow.get("repository", "")), str(workflow.get("path", "")),
            str(workflow.get("ref", "")))


def attestation(sha256: str, tag: str, api: Optional[str] = None) -> Attestation:
    """Whether GitHub has an attestation that release.yml built the file with this SHA-256
    for `tag` (see Attestation). Never raises."""
    try:
        got = _api(f"attestations/sha256:{sha256}", max_bytes=ATTESTATIONS_MAX_BYTES, api=api)
    except FetchError as e:
        if e.status == 404:
            return Attestation("missing")
        return Attestation("unknown", str(e), e.retry_at)
    try:
        items = json.loads(got.body.decode("utf-8")).get("attestations")
    except (UnicodeDecodeError, ValueError, AttributeError, RecursionError):
        return Attestation("unknown", "the answer is not JSON")
    if not isinstance(items, list) or not items:
        return Attestation("missing")
    seen: list[str] = []
    inspected = 0
    for item in items:
        statement = _statement(item.get("bundle")) if isinstance(item, dict) else None
        if statement is None:
            continue
        inspected += 1
        built = _built_by(statement, sha256)
        if built is None:
            continue
        repository, path, ref = built
        if (repository.rstrip("/").lower() == f"{SITE}/{REPO}".lower() and path == WORKFLOW
                and ref == f"refs/tags/{tag}"):
            return Attestation("ok", f"{WORKFLOW} at {tag}")
        seen.append(f"{repository} {path} {ref}".strip())
    if seen:
        return Attestation("other", "; ".join(seen[:3]))
    return Attestation("listed" if not inspected else "missing")


def is_release(rel: Release) -> bool:
    """A release an update may be: published (no draft), no pre-release by its flag or its
    version."""
    v = parse_version(rel.version)
    return not rel.draft and not rel.prerelease and v is not None and v.is_release
