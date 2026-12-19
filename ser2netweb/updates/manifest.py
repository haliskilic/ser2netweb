"""update-manifest.json: the installable files of a release, each with its name, size and
SHA-256 (equal to the release's SHA256SUMS), what release.yml attaches to every release:

    {"format": 1, "version": "3.3.0", "tag": "v3.3.0", "date": "2026-12-20",
     "notes_url": "https://github.com/haliskilic/ser2netweb/releases/tag/v3.3.0",
     "min_from": "3.0.0",
     "assets": {"windows-x64": {"name": "ser2netweb-windows-x64.exe", "sha256": "…",
                                "size": 41234567}, "linux-x64": …, "linux-arm64": …,
                "deb-amd64": …, "deb-arm64": …, "rpm-x86_64": …, "rpm-aarch64": …,
                "wheel": …, "sdist": …}}

`min_from`: the oldest version that may update to this one by itself; an older one is told
to update by hand. A folder that holds a release (ser2netweb --make-update-mirror) has the
same files: update-manifest.json, SHA256SUMS and the assets.

    python -m ser2netweb.updates.manifest build OUT --version 3.3.0 --changelog CHANGELOG.md
    python -m ser2netweb.updates.manifest verify OUT

`build` writes OUT/update-manifest.json from the files in OUT (release.yml, before it writes
SHA256SUMS); `verify` checks the manifest against the files and SHA256SUMS. Standard
library only.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import time
from typing import Any, Optional

from . import MANIFEST, REPO, SUMS
from .version import parse as parse_version
from .version import pep440

FORMAT = 1
MANIFEST_MAX_BYTES = 64 * 1024     # what a manifest may be (it is about 2 KB)
SUMS_MAX_BYTES = 64 * 1024         # SHA256SUMS likewise (about 2 KB)
ASSET_MAX_BYTES = 512 * 1024 * 1024  # one installable file (the executables are ~40 MB)
# the first version under this name (3.0.0); ser2net 2.x is moved over by hand
MIN_FROM = "3.0.0"
# a file's name in a release or a folder: no path, no leading dot
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}")
_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SUMS_LINE = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)")


class ManifestError(ValueError):
    """A manifest or SHA256SUMS that can't be used (the text says why, in English)."""


def asset_names(version: str) -> dict[str, str]:
    """The installable files of a release of `version`, by their key in the manifest (as
    tools/release/release_guard.py names the release's files)."""
    v, p = version, pep440(version)
    return {"windows-x64": "ser2netweb-windows-x64.exe",
            "linux-x64": "ser2netweb-linux-x64",
            "linux-arm64": "ser2netweb-linux-arm64",
            "deb-amd64": f"ser2netweb_{v}_amd64.deb",
            "deb-arm64": f"ser2netweb_{v}_arm64.deb",
            "rpm-x86_64": f"ser2netweb-{v}-1.x86_64.rpm",
            "rpm-aarch64": f"ser2netweb-{v}-1.aarch64.rpm",
            "wheel": f"ser2netweb-{p}-py3-none-any.whl",
            "sdist": f"ser2netweb-{p}.tar.gz"}


@dataclasses.dataclass(frozen=True)
class Asset:
    key: str
    name: str
    sha256: str
    size: int


@dataclasses.dataclass(frozen=True)
class Manifest:
    version: str
    tag: str
    date: str
    notes_url: str
    min_from: str
    assets: dict[str, Asset]
    sha256: str = ""   # of the manifest file itself

    def asset(self, key: str) -> Optional[Asset]:
        return self.assets.get(key)

    def files(self) -> dict[str, tuple[str, int]]:
        """name -> (sha256, size): what two manifests of one release must agree on."""
        return {a.name: (a.sha256, a.size) for a in self.assets.values()}

    def same_release(self, other: "Manifest") -> bool:
        """Whether `other` describes the same files of the same version (a folder's
        manifest against GitHub's)."""
        return self.version == other.version and self.files() == other.files()

    def view(self) -> dict[str, Any]:
        """As the status shows it (GET /api/v1/updates)."""
        return {"version": self.version, "date": self.date, "notes_url": self.notes_url,
                "min_from": self.min_from}


def sha256_file(path: str) -> tuple[str, int]:
    """(SHA-256 in hex, size) of a file (blocking)."""
    h, size = hashlib.sha256(), 0
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def build(folder: str, version: str, date: str, *, min_from: str = MIN_FROM,
          repo: str = REPO) -> dict[str, Any]:
    """The manifest of the release files of `version` in `folder` (each must be there).
    Raises ManifestError."""
    v = parse_version(version)
    if v is None or version.startswith("v"):
        raise ManifestError(f"{version!r} is not a version X.Y.Z (or X.Y.Z-rc.N)")
    if not _DATE.fullmatch(date):
        raise ManifestError(f"{date!r} is not a date YYYY-MM-DD")
    if min_from and parse_version(min_from) is None:
        raise ManifestError(f"{min_from!r} is not a version")
    assets = {}
    for key, name in asset_names(version).items():
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            raise ManifestError(f"{name} is not in {folder}")
        sha, size = sha256_file(path)
        assets[key] = {"name": name, "sha256": sha, "size": size}
    return {"format": FORMAT, "version": version, "tag": f"v{version}", "date": date,
            "notes_url": f"https://github.com/{repo}/releases/tag/v{version}",
            "min_from": min_from, "assets": assets}


def dumps(manifest: dict[str, Any]) -> bytes:
    """The file's bytes: sorted keys, two spaces, a final newline (the same for the same
    release every time)."""
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def changelog_date(path: str, version: str) -> str:
    """The date of `version`'s section in CHANGELOG.md ("## [X.Y.Z] — YYYY-MM-DD")."""
    heading = re.compile(rf"## \[{re.escape(version)}\] — (\d{{4}}-\d{{2}}-\d{{2}})")
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = heading.fullmatch(line.rstrip())
            if m:
                return m.group(1)
    raise ManifestError(f"{path} has no dated section for {version}")


def parse(raw: bytes) -> Manifest:
    """A manifest from its file's bytes. Raises ManifestError for anything that is not a
    manifest this version can read."""
    if len(raw) > MANIFEST_MAX_BYTES:
        raise ManifestError(f"larger than {MANIFEST_MAX_BYTES} bytes")
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        # (RecursionError: JSON nested too deep for Python 3.10 - 3.13's decoder)
        raise ManifestError(f"not JSON ({e})") from None
    if not isinstance(d, dict):
        raise ManifestError("not a JSON object")
    if d.get("format") != FORMAT:
        raise ManifestError(f"format {d.get('format')!r}, this version reads {FORMAT}")
    version = d.get("version")
    if parse_version(version) is None or not isinstance(version, str) or version.startswith("v"):
        raise ManifestError(f"version {version!r} is not a version")
    if d.get("tag") != f"v{version}":
        raise ManifestError(f"tag {d.get('tag')!r} is not v{version}")
    date = d.get("date")
    if not isinstance(date, str) or not _DATE.fullmatch(date):
        raise ManifestError(f"date {date!r} is not YYYY-MM-DD")
    notes = d.get("notes_url", "")
    # (the release's own pages only: a manifest sends nobody to another site)
    if not isinstance(notes, str) or len(notes) > 500 or not notes.startswith(
            f"https://github.com/{REPO}/"):
        notes = ""
    min_from = d.get("min_from", "")
    if min_from and parse_version(min_from) is None:
        raise ManifestError(f"min_from {min_from!r} is not a version")
    raw_assets = d.get("assets")
    if not isinstance(raw_assets, dict) or not raw_assets:
        raise ManifestError("no assets")
    assets: dict[str, Asset] = {}
    names: set[str] = set()
    for key, a in raw_assets.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key) or not isinstance(a, dict):
            raise ManifestError(f"asset {key!r} can't be read")
        name, sha, size = a.get("name"), a.get("sha256"), a.get("size")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ManifestError(f"asset {key}: the name {name!r} is not a file name")
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            raise ManifestError(f"asset {key}: sha256 {sha!r} is not 64 hex digits")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= ASSET_MAX_BYTES:
            raise ManifestError(f"asset {key}: size {size!r} is not 1..{ASSET_MAX_BYTES}")
        if name in names or name in (MANIFEST, SUMS):
            raise ManifestError(f"asset {key}: {name} is named twice")
        names.add(name)
        assets[key] = Asset(key, name, sha, size)
    return Manifest(version=version, tag=f"v{version}", date=date, notes_url=notes,
                    min_from=min_from or "", assets=assets,
                    sha256=hashlib.sha256(raw).hexdigest())


def parse_sums(raw: bytes) -> dict[str, str]:
    """SHA256SUMS (sha256sum's lines: "<hex>  <name>", or "<hex> *<name>") as
    {name: sha256}. Raises ManifestError for anything else."""
    if len(raw) > SUMS_MAX_BYTES:
        raise ManifestError(f"{SUMS} is larger than {SUMS_MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ManifestError(f"{SUMS} is not text") from None
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _SUMS_LINE.fullmatch(line.rstrip("\r"))
        if m is None or not NAME.fullmatch(m.group(2)):
            raise ManifestError(f"{SUMS} has a line that is no checksum: {line[:80]!r}")
        name, sha = m.group(2), m.group(1).lower()
        if out.get(name, sha) != sha:
            raise ManifestError(f"{SUMS} lists {name} twice, with different checksums")
        out[name] = sha
    if not out:
        raise ManifestError(f"{SUMS} is empty")
    return out


def check_sums(manifest: Manifest, sums: dict[str, str]) -> list[tuple[str, str]]:
    """What doesn't agree between a manifest and its release's SHA256SUMS, as (problem,
    file name): "sums-missing" (not listed), "sums-differ" (another checksum), and the
    manifest's own line, when SHA256SUMS has one ("manifest-differs")."""
    out = []
    for a in manifest.assets.values():
        if a.name not in sums:
            out.append(("sums-missing", a.name))
        elif sums[a.name] != a.sha256:
            out.append(("sums-differ", a.name))
    if manifest.sha256 and MANIFEST in sums and sums[MANIFEST] != manifest.sha256:
        out.append(("manifest-differs", MANIFEST))
    return out


def verify_folder(folder: str) -> list[str]:
    """What is wrong with a folder that holds a release (release.yml's out/, a mirror): the
    manifest must be readable, each of its files there with its size and SHA-256, and
    SHA256SUMS must list each with the same checksum, the manifest too. [] when it is
    right. Blocking (reads every file)."""
    problems = []
    try:
        with open(os.path.join(folder, MANIFEST), "rb") as fh:
            manifest = parse(fh.read(MANIFEST_MAX_BYTES + 1))
        with open(os.path.join(folder, SUMS), "rb") as fh:
            sums = parse_sums(fh.read(SUMS_MAX_BYTES + 1))
    except (OSError, ManifestError) as e:
        return [str(e)]
    for problem, name in check_sums(manifest, sums):
        problems.append(f"{SUMS}: {problem} {name}")
    if MANIFEST not in sums:
        problems.append(f"{SUMS} does not list {MANIFEST}")
    for a in manifest.assets.values():
        try:
            sha, size = sha256_file(os.path.join(folder, a.name))
        except OSError as e:
            problems.append(f"{a.name}: {e.strerror or e}")
            continue
        if (sha, size) != (a.sha256, a.size):
            problems.append(f"{a.name}: size {size} / SHA-256 {sha}, the manifest says "
                            f"{a.size} / {a.sha256}")
    return problems


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m ser2netweb.updates.manifest",
                                 description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help=f"write OUT/{MANIFEST} from the release files in OUT")
    b.add_argument("folder")
    b.add_argument("--version", required=True, help="X.Y.Z or X.Y.Z-rc.N")
    b.add_argument("--date", help="YYYY-MM-DD (default: the CHANGELOG's, else today, UTC)")
    b.add_argument("--changelog", help="CHANGELOG.md, for the version's date")
    b.add_argument("--min-from", default=MIN_FROM,
                   help=f"the oldest version that updates by itself (default {MIN_FROM})")
    v = sub.add_parser("verify", help=f"check OUT/{MANIFEST} against the files and {SUMS}")
    v.add_argument("folder")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "build":
            date = args.date or (changelog_date(args.changelog, args.version) if args.changelog
                                 else time.strftime("%Y-%m-%d", time.gmtime()))
            manifest = build(args.folder, args.version, date, min_from=args.min_from)
            data = dumps(manifest)
            with open(os.path.join(args.folder, MANIFEST), "wb") as fh:
                fh.write(data)
            sys.stdout.write(data.decode("utf-8"))
            return 0
        problems = verify_folder(args.folder)
    except (OSError, ManifestError) as e:
        print(f"update manifest: {e}", file=sys.stderr)
        return 1
    if problems:
        print(f"update manifest: {args.folder} does not agree:\n  " + "\n  ".join(problems),
              file=sys.stderr)
        return 1
    print(f"update manifest OK: {args.folder}/{MANIFEST} matches its files and {SUMS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
