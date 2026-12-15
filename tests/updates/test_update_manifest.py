"""The update manifest and what a version is (ser2netweb/updates/manifest.py, version.py).

  * versions: X.Y.Z and pre-releases in order (rc.2 after rc.1, rc.10 after rc.9, a
    release after its pre-releases); an update is a patch (3.2.0 -> 3.2.1), minor (-> 3.3.0)
    or major (-> 4.0.0); a pre-release, the same and an older version are no update;
  * `python -m ser2netweb.updates.manifest build OUT` (what release.yml runs, standard
    library only, a clean interpreter) writes update-manifest.json from the release files
    with the CHANGELOG's date; `verify OUT` passes once SHA256SUMS lists them all, and fails
    for a file that changed, has another size, is missing, or a SHA256SUMS that differs;
    the asset names are release_guard's;
  * reading a manifest back: one that is right; a wrong hash, a wrong size, a name with a
    path, a missing asset, a format of the future, a tag that isn't its version are refused
    or found by check_sums.

Run: python3 tests/updates/test_update_manifest.py
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import release_files
from tests._server import ROOT

from ser2netweb.updates import MANIFEST, SUMS
from ser2netweb.updates.manifest import (
    ManifestError, asset_names, build, changelog_date, check_sums, dumps, parse, parse_sums,
    verify_folder,
)
from ser2netweb.updates.version import MAJOR, MINOR, PATCH, classify, newer
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.updates.version import pep440


def test_versions():
    assert classify("3.2.0", "3.2.1") == PATCH
    assert classify("3.2.0", "3.3.0") == MINOR
    assert classify("3.2.0", "4.0.0") == MAJOR
    assert classify("3.2.0", "v3.2.5") == PATCH, "a tag is its version"
    assert classify("3.2.0-rc.1", "3.2.0") == PATCH, "a pre-release to its release"
    for offered in ("3.2.0", "3.1.9", "2.9.9", "3.3.0-rc.1", "4.0.0-beta", "3.3", "x", None):
        assert classify("3.2.0", offered) is None, offered
    order = ["3.2.0-rc.1", "3.2.0-rc.2", "3.2.0-rc.9", "3.2.0-rc.10", "3.2.0", "3.2.1",
             "3.10.0", "10.0.0"]
    keys = [parse_v(v).key() for v in order]
    assert keys == sorted(keys), order
    assert newer("3.10.0", "3.9.9") and not newer("3.2.0", "3.2.0") and not newer("x", "1.0.0")
    assert parse_v("03.1.0") is None and parse_v("3.2") is None and parse_v(" v3.2.1 ")
    assert str(parse_v("v3.3.0-rc.2")) == "3.3.0-rc.2" and not parse_v("3.3.0-rc.2").is_release
    assert pep440("3.3.0-rc.1") == "3.3.0rc1" and pep440("3.3.0") == "3.3.0"
    print("versions: order with pre-releases; patch / minor / major; a pre-release, the same "
          "or an older version is no update  OK")


def _release_folder(tmp: str, version: str) -> str:
    files, _manifest, _sums = release_files(version)
    out = os.path.join(tmp, "out")
    os.makedirs(out)
    for name, data in files.items():
        with open(os.path.join(out, name), "wb") as fh:
            fh.write(data)
    return out


def _sha256sum(folder: str) -> None:
    """What release.yml's `sha256sum * > SHA256SUMS` writes."""
    lines = []
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), "rb") as fh:
            lines.append(f"{hashlib.sha256(fh.read()).hexdigest()}  {name}\n")
    with open(os.path.join(folder, SUMS), "w", encoding="utf-8") as fh:
        fh.write("".join(lines))


def _module(*args: str) -> subprocess.CompletedProcess:
    """python -m ser2netweb.updates.manifest from the repository's root, as release.yml runs
    it, without site-packages (-S: the standard library only, no dependency is there)."""
    return subprocess.run([sys.executable, "-E", "-S", "-m", "ser2netweb.updates.manifest",
                           *args],
                          cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)


def test_build_and_verify():
    sys.path.insert(0, os.path.join(ROOT, "tools", "release"))
    import release_guard
    with tempfile.TemporaryDirectory() as tmp:
        assert set(asset_names("3.3.0").values()) <= set(release_guard.release_assets("3.3.0"))
        out = _release_folder(tmp, "3.3.0")
        changelog = os.path.join(tmp, "CHANGELOG.md")
        with open(changelog, "w", encoding="utf-8") as fh:
            fh.write("# Changelog\n\n## [Unreleased]\n\n## [3.3.0] — 2026-12-21\n### Added\n- x\n")
        r = _module("build", out, "--version", "3.3.0", "--changelog", changelog)
        assert r.returncode == 0, r.stderr
        with open(os.path.join(out, MANIFEST), "rb") as fh:
            raw = fh.read()
        m = parse(raw)
        assert (m.version, m.tag, m.date, m.min_from) == ("3.3.0", "v3.3.0", "2026-12-21", "3.0.0")
        assert m.notes_url == "https://github.com/haliskilic/ser2netweb/releases/tag/v3.3.0"
        assert set(m.assets) == {"windows-x64", "linux-x64", "linux-arm64", "deb-amd64",
                                 "deb-arm64", "rpm-x86_64", "rpm-aarch64", "wheel", "sdist"}
        wheel = m.asset("wheel")
        assert wheel.name == "ser2netweb-3.3.0-py3-none-any.whl" and wheel.size == 2048
        assert raw == dumps(json.loads(raw)), "sorted keys, two spaces: the same every time"
        r = _module("verify", out)
        assert r.returncode == 1 and "SHA256SUMS" in r.stderr, "no SHA256SUMS yet"
        _sha256sum(out)
        r = _module("verify", out)
        assert r.returncode == 0 and "matches its files" in r.stdout, r.stderr
        assert verify_folder(out) == []
        # what verify finds
        exe = os.path.join(out, "ser2netweb-linux-x64")
        with open(exe, "r+b") as fh:
            fh.write(b"X")                      # another hash, the same size
        assert any("ser2netweb-linux-x64: size 2048 / SHA-256" in p for p in verify_folder(out))
        with open(exe, "ab") as fh:
            fh.write(b"more")                   # another size
        assert any("size 2052" in p for p in verify_folder(out)), verify_folder(out)
        os.remove(exe)                          # missing
        problems = verify_folder(out)
        assert any(p.startswith("ser2netweb-linux-x64:") for p in problems), problems
        _sha256sum(out)                         # SHA256SUMS now lacks it, and lists the rest
        assert any("sums-missing ser2netweb-linux-x64" in p for p in verify_folder(out))
        r = _module("verify", out)
        assert r.returncode == 1 and "does not agree" in r.stderr, r.stdout
        # build refuses a folder without every file, a version that isn't one, no date
        r = _module("build", out, "--version", "3.3.0", "--date", "2026-12-21")
        assert r.returncode == 1 and "ser2netweb-linux-x64 is not in" in r.stderr, r.stderr
        r = _module("build", out, "--version", "v3.3.0", "--date", "2026-12-21")
        assert r.returncode == 1 and "is not a version" in r.stderr, r.stderr
        try:
            changelog_date(changelog, "3.4.0")
        except ManifestError as e:
            assert "no dated section for 3.4.0" in str(e)
        else:
            raise AssertionError("no date for 3.4.0")
    with tempfile.TemporaryDirectory() as tmp:  # a pre-release's names
        out = _release_folder(tmp, "3.3.0-rc.1")
        names = set(os.listdir(out))
        assert {"ser2netweb-3.3.0rc1-py3-none-any.whl", "ser2netweb_3.3.0-rc.1_amd64.deb"} <= names
        manifest = build(out, "3.3.0-rc.1", "2026-12-01")
        assert manifest["tag"] == "v3.3.0-rc.1" and parse(dumps(manifest)).version == "3.3.0-rc.1"
    print("python -m ser2netweb.updates.manifest: build (the CHANGELOG's date, the files' "
          "sizes and hashes, release_guard's names) and verify (a changed, resized or missing "
          "file, an incomplete SHA256SUMS)  OK")


def test_parse():
    files, raw, sums_raw = release_files("3.3.0")
    m, sums = parse(raw), parse_sums(sums_raw)
    assert check_sums(m, sums) == [], "the release as published"
    assert m.sha256 == hashlib.sha256(raw).hexdigest() and m.files()

    def changed(edit) -> bytes:
        d = json.loads(raw)
        edit(d)
        return json.dumps(d).encode()

    def refused(data: bytes, words: str) -> None:
        try:
            parse(data)
        except ManifestError as e:
            assert words in str(e), (words, str(e))
            return
        raise AssertionError(f"read: {data[:200]!r}")

    refused(b"not json", "not JSON")
    refused(b"[]", "not a JSON object")
    refused(b"{" + b" " * 70000 + b"}", "larger than")
    refused(changed(lambda d: d.update(format=2)), "format 2")
    refused(changed(lambda d: d.update(version="3.3")), "is not a version")
    refused(changed(lambda d: d.update(tag="v3.3.1")), "is not v3.3.0")
    refused(changed(lambda d: d.update(date="20 Dec")), "is not YYYY-MM-DD")
    refused(changed(lambda d: d.update(assets={})), "no assets")
    refused(changed(lambda d: d["assets"]["wheel"].update(sha256="xyz")), "64 hex digits")
    refused(changed(lambda d: d["assets"]["wheel"].update(size=-1)), "size -1")
    refused(changed(lambda d: d["assets"]["wheel"].update(size=True)), "size True")
    refused(changed(lambda d: d["assets"]["wheel"].update(name="../../etc/passwd")),
            "is not a file name")
    refused(changed(lambda d: d["assets"]["wheel"].update(name=".hidden")), "is not a file name")
    refused(changed(lambda d: d["assets"]["sdist"].update(name=d["assets"]["wheel"]["name"])),
            "named twice")
    # a notes link that isn't https, or leads to another site, is dropped, not followed
    for link in ("javascript:alert(1)", "https://example.com/haliskilic/ser2netweb/notes",
                 "https://github.com/someone/else/releases/tag/v3.3.0",
                 "http://github.com/haliskilic/ser2netweb/releases/tag/v3.3.0"):
        assert parse(changed(lambda d, link=link: d.update(notes_url=link))).notes_url == "", link
    # what check_sums finds: a wrong hash, a missing line, the manifest's own line
    wrong = changed(lambda d: d["assets"]["wheel"].update(sha256="0" * 64))
    assert ("sums-differ", "ser2netweb-3.3.0-py3-none-any.whl") in check_sums(parse(wrong), sums)
    fewer = {k: v for k, v in sums.items() if not k.endswith(".whl")}
    assert ("sums-missing", "ser2netweb-3.3.0-py3-none-any.whl") in check_sums(m, fewer)
    assert ("manifest-differs", MANIFEST) in check_sums(parse(wrong), sums)
    for bad in (b"", b"xyz  file\n", b"0" * 64 + b"  ../evil\n",
                b"0" * 64 + b"  a\n" + b"1" * 64 + b"  a\n"):
        try:
            parse_sums(bad)
        except ManifestError:
            continue
        raise AssertionError(f"read {bad!r}")
    assert parse_sums(b"A" * 64 + b" *star\n\n") == {"star": "a" * 64}, "binary mode, upper case"
    print("reading a manifest: the right one; a format, version, tag, date, hash, size, name "
          "or a name twice that is wrong is refused; check_sums finds a wrong hash, a missing "
          "line and the manifest's own line  OK")


def main():
    test_versions()
    test_build_and_verify()
    test_parse()
    print("\nPASS: update manifest, versions")


if __name__ == "__main__":
    main()
