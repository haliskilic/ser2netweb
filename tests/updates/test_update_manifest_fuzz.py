"""update-manifest.json, SHA256SUMS and versions read from untrusted bytes, seeded fuzzing, and
the parts of manifest.py the other tests reach only in a subprocess (ser2netweb/updates/
manifest.py, version.py).

  * build(): a version that isn't one (with a "v", too short), a date that isn't one, a
    min_from that isn't a version, a missing file are refused; changelog_date() reads a
    dated section, refuses a missing one;
  * parse(): a min_from that isn't a version, an asset key that can't be one, an asset that
    is no object, JSON nested too deep (the update check then goes on with its next
    source); parse_sums(): too large, not UTF-8;
  * verify_folder(): no manifest, a SHA256SUMS without the manifest's line;
  * main() in this process (what release.yml runs): build with --date, --changelog or
    neither (today, UTC), verify (right, wrong), an error -> 1 with its text; the module as
    `python -m` (its exit code);
  * fuzz (stdlib random, fixed seeds, bounded): a valid manifest made up at random reads
    back as it was (round trip, the same bytes twice); a mutated one (fields of another
    type or value, removed, added, a name twice, bytes cut, flipped or inserted) is read
    exactly when an independent statement of the rules says it is valid, and anything
    else is a ManifestError - never another exception; every manifest read has names,
    hashes and sizes as the rules want; SHA256SUMS: what sha256sum writes (text or binary
    mode, upper case, CRLF, blank lines) reads back, random lines are a ManifestError or
    names / hashes that are right; versions: any text is None or a version whose text
    reads back the same, the order is a total order, classify() and newer() agree.

Run: python3 tests/updates/test_update_manifest_fuzz.py
"""
import contextlib
import hashlib
import io
import json
import os
import random
import re
import string
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import release_files
from tests._server import ROOT

from ser2netweb.updates import MANIFEST, REPO, SUMS
from ser2netweb.updates import manifest as M
from ser2netweb.updates.manifest import ManifestError, build, changelog_date, dumps, parse, parse_sums
from ser2netweb.updates.version import MAJOR, MINOR, PATCH, classify, newer, pep440
from ser2netweb.updates.version import parse as parse_v

ITERATIONS = 1500


def _release_folder(tmp: str, version: str) -> str:
    files, _manifest, _sums = release_files(version)
    out = os.path.join(tmp, "out")
    os.makedirs(out)
    for name, data in files.items():
        with open(os.path.join(out, name), "wb") as fh:
            fh.write(data)
    return out


def _sha256sum(folder: str, leave_out: tuple = ()) -> None:
    lines = []
    for name in sorted(os.listdir(folder)):
        if name in leave_out or name == SUMS:
            continue
        with open(os.path.join(folder, name), "rb") as fh:
            lines.append(f"{hashlib.sha256(fh.read()).hexdigest()}  {name}\n")
    with open(os.path.join(folder, SUMS), "w", encoding="utf-8") as fh:
        fh.write("".join(lines))


def _refused(fn, words: str) -> ManifestError:
    try:
        fn()
    except ManifestError as e:
        assert words in str(e), (words, str(e))
        return e
    raise AssertionError(f"not refused (wanted: {words})")


@contextlib.contextmanager
def recursing_json():
    """json.loads() with the pure-Python scanner, which gives up on JSON nested deeper than
    the recursion limit with RecursionError - as the C scanner of Python 3.10 - 3.13 does
    (3.14's goes deeper than any answer of these sizes)."""
    import json.scanner
    kept = json._default_decoder.scan_once
    json._default_decoder.scan_once = json.scanner.py_make_scanner(json._default_decoder)
    try:
        yield
    finally:
        json._default_decoder.scan_once = kept


# ---------------------------------------------------------------------------- build, read
def test_build_refusals():
    with tempfile.TemporaryDirectory() as tmp:
        out = _release_folder(tmp, "3.3.0")
        _refused(lambda: build(out, "v3.3.0", "2026-12-21"), "is not a version X.Y.Z")
        _refused(lambda: build(out, "3.3", "2026-12-21"), "is not a version X.Y.Z")
        _refused(lambda: build(out, "3.3.0", "21.12.2026"), "is not a date YYYY-MM-DD")
        _refused(lambda: build(out, "3.3.0", "2026-12-21", min_from="three"),
                 "'three' is not a version")
        m = build(out, "3.3.0", "2026-12-21", min_from="")
        assert m["min_from"] == "" and parse(dumps(m)).min_from == "", m["min_from"]
        m = build(out, "3.3.0", "2026-12-21", repo="someone/fork")
        assert m["notes_url"] == "https://github.com/someone/fork/releases/tag/v3.3.0"
        assert parse(dumps(m)).notes_url == "", "a link to another repository is dropped"
        os.remove(os.path.join(out, "ser2netweb-3.3.0.tar.gz"))
        _refused(lambda: build(out, "3.3.0", "2026-12-21"), "ser2netweb-3.3.0.tar.gz is not in")

        changelog = os.path.join(tmp, "CHANGELOG.md")
        with open(changelog, "w", encoding="utf-8") as fh:
            fh.write("# Changelog\n\n## [Unreleased]\n\n## [3.3.1] — 2026-12-22\n- y\n"
                     "## [3.3.0] — 2026-12-21   \n- x\n## [3.3.0-rc.1] — 2026-12-01\n"
                     "## [3.2.0]\n")
        assert changelog_date(changelog, "3.3.0") == "2026-12-21", "trailing blanks ignored"
        assert changelog_date(changelog, "3.3.0-rc.1") == "2026-12-01"
        _refused(lambda: changelog_date(changelog, "3.2.0"), "no dated section for 3.2.0")
        _refused(lambda: changelog_date(changelog, "3.3"), "no dated section for 3.3")
    print("build(): a version with a v or too short, a date, a min_from that isn't a version, a "
          "missing file refused; changelog_date reads the dated section only  OK")


def test_parse_more():
    _files, raw, sums_raw = release_files("3.3.0")

    def changed(edit) -> bytes:
        d = json.loads(raw)
        edit(d)
        return json.dumps(d).encode()

    _refused(lambda: parse(changed(lambda d: d.update(min_from="3.x"))), "min_from '3.x'")
    _refused(lambda: parse(changed(lambda d: d["assets"].update({"Wheel": d["assets"]["wheel"]}))),
             "asset 'Wheel' can't be read")
    _refused(lambda: parse(changed(lambda d: d["assets"].update(wheel="x"))),
             "asset 'wheel' can't be read")
    _refused(lambda: parse(changed(lambda d: d["assets"]["wheel"].update(name=MANIFEST))),
             "named twice")
    _refused(lambda: parse(changed(lambda d: d["assets"]["wheel"].update(
        size=M.ASSET_MAX_BYTES + 1))), "is not 1..")
    _refused(lambda: parse(changed(lambda d: d.update(version="v3.3.0", tag="vv3.3.0"))),
             "is not a version")
    _refused(lambda: parse(b"\xff\xfe{}"), "not JSON")
    # a number int() refuses to read (thousands of digits) is a version like none
    for text in ("9" * 5000 + ".0.0", "3." + "1" * 5000 + ".0", "3.3.0-rc." + "1" * 5000):
        assert parse_v(text) is None and not newer(text, "3.0.0"), text[:20]
        _refused(lambda text=text: parse(changed(lambda d: d.update(
            version=text, tag=f"v{text}"))), "is not a version")
    # the notes: the release's own page only
    for url in (f"https://github.com/{REPO}/../../other/repo",
                f"https://github.com/{REPO}/releases/tag/v3.2.0"):
        assert parse(changed(lambda d, url=url: d.update(notes_url=url))).notes_url == "", url
    m = parse(changed(lambda d: (d.pop("min_from"), d.update(notes_url=5))))
    assert m.min_from == "" and m.notes_url == "", "no min_from: none; a link of no text: none"
    assert m.asset("nosuchkey") is None and m.asset("wheel").size == 2048
    assert m.view() == {"version": "3.3.0", "date": "2026-12-20", "notes_url": "",
                        "min_from": ""}, m.view()
    assert m.same_release(parse(raw)), "the same files and version (other fields aside)"
    assert not m.same_release(parse(changed(lambda d: d["assets"]["wheel"].update(size=2049))))
    _refused(lambda: parse_sums((b"0" * 64 + b"  a\n") * (M.SUMS_MAX_BYTES // 60)), "is larger than")
    _refused(lambda: parse_sums(b"\xff" * 70), "is not text")
    _refused(lambda: parse_sums(b"\n \n\r\n"), "is empty")
    assert parse_sums(sums_raw.replace(b"\n", b"\r\n")) == parse_sums(sums_raw), "CRLF"
    print("parse(): a min_from, an asset key or an asset that can't be one refused; no link, no "
          "min_from read as none; parse_sums(): too large, not text, empty refused  OK")


def test_deep_nesting():
    """JSON nested too deep (Python 3.10 - 3.13: RecursionError) is a manifest that can't be
    read, and the update check goes on with its next source (before 3.7.2 the whole check
    failed there)."""
    from ser2netweb import __version__
    from ser2netweb.config import UpdateSettings, UpdateSource
    from ser2netweb.updates.check import Cache, run_check
    from tests._fake_github import FakeGitHub, newer_than

    deeps = [b"[" * 5000 + b"]" * 5000, b'{"a": ' * 3000 + b"1" + b"}" * 3000]
    assert all(len(d) < M.MANIFEST_MAX_BYTES for d in deeps)
    for deep in deeps:
        _refused(lambda deep=deep: parse(deep), "")   # (this Python's own decoder)
        with recursing_json():
            _refused(lambda deep=deep: parse(deep), "not JSON")
    found = newer_than(__version__)
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh, recursing_json():
        gh.publish(found)
        with open(os.path.join(tmp, MANIFEST), "wb") as fh:
            fh.write(deeps[0])
        with open(os.path.join(tmp, SUMS), "w", encoding="utf-8") as fh:
            fh.write(f"{hashlib.sha256(deeps[0]).hexdigest()}  {MANIFEST}\n")
        r = run_check(UpdateSettings(sources=[UpdateSource("folder", path=tmp),
                                              UpdateSource("github")]),
                      __version__, "wheel", Cache(), api=gh.url, site=gh.url)
    assert r["state"] == "available" and r["latest"]["version"] == found, r
    assert r["source"]["kind"] == "github", r["source"]
    assert r["sources"][0]["state"] == "failed" and "not JSON" in r["sources"][0]["error"], \
        r["sources"]
    print("JSON nested too deep: a manifest that can't be read (this Python's decoder and "
          "one that recurses); the update check goes on with its next source  OK")


def test_verify_folder_more():
    with tempfile.TemporaryDirectory() as tmp:
        out = _release_folder(tmp, "3.3.0")
        problems = M.verify_folder(out)
        assert len(problems) == 1 and MANIFEST in problems[0], problems   # (no manifest)
        with open(os.path.join(out, MANIFEST), "wb") as fh:
            fh.write(dumps(build(out, "3.3.0", "2026-12-21")))
        _sha256sum(out, leave_out=(MANIFEST,))
        assert M.verify_folder(out) == [f"{SUMS} does not list {MANIFEST}"], M.verify_folder(out)
        _sha256sum(out)
        assert M.verify_folder(out) == []
        with open(os.path.join(out, MANIFEST), "ab") as fh:
            fh.write(b" ")                     # still the same manifest, another SHA-256
        assert M.verify_folder(out) == [f"{SUMS}: manifest-differs {MANIFEST}"], \
            M.verify_folder(out)
    print("verify_folder(): no manifest; SHA256SUMS without the manifest's line, or with "
          "another one  OK")


def _main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = M.main(argv)
        except SystemExit as e:   # (argparse)
            code = e.code
    return code, out.getvalue(), err.getvalue()


def test_main():
    with tempfile.TemporaryDirectory() as tmp:
        out = _release_folder(tmp, "3.3.0")
        code, stdout, err = _main(["build", out, "--version", "3.3.0", "--date", "2026-12-21",
                                   "--min-from", "3.1.0"])
        assert code == 0 and not err, err
        with open(os.path.join(out, MANIFEST), "rb") as fh:
            raw = fh.read()
        assert stdout.encode() == raw, "what it writes is what it prints"
        m = parse(raw)
        assert (m.date, m.min_from) == ("2026-12-21", "3.1.0"), m
        changelog = os.path.join(tmp, "CHANGELOG.md")
        with open(changelog, "w", encoding="utf-8") as fh:
            fh.write("## [3.3.0] — 2026-12-24\n")
        code, _stdout, err = _main(["build", out, "--version", "3.3.0", "--changelog", changelog])
        assert code == 0 and parse(open(os.path.join(out, MANIFEST), "rb").read()).date \
            == "2026-12-24", err
        before = time.strftime("%Y-%m-%d", time.gmtime())
        code, stdout, _err = _main(["build", out, "--version", "3.3.0"])
        after = time.strftime("%Y-%m-%d", time.gmtime())
        assert code == 0 and json.loads(stdout)["date"] in (before, after), stdout
        assert json.loads(stdout)["min_from"] == M.MIN_FROM
        # errors: 1 and the reason
        code, stdout, err = _main(["build", out, "--version", "3.3.0", "--changelog",
                                   os.path.join(tmp, "missing.md")])
        assert code == 1 and err.startswith("update manifest: ") and not stdout, err
        code, _stdout, err = _main(["build", out, "--version", "3.4.0", "--changelog", changelog])
        assert code == 1 and "no dated section for 3.4.0" in err, err
        code, _stdout, err = _main(["verify", out])
        assert code == 1 and f"{SUMS}" in err, "no SHA256SUMS yet"
        _sha256sum(out)
        code, stdout, err = _main(["verify", out])
        assert code == 0 and "update manifest OK" in stdout and not err, (stdout, err)
        with open(os.path.join(out, "ser2netweb-linux-x64"), "ab") as fh:
            fh.write(b"!")
        code, _stdout, err = _main(["verify", out])
        assert code == 1 and "does not agree:\n  ser2netweb-linux-x64: size 2049" in err, err
        code, _stdout, err = _main([])
        assert code == 2 and "required" in err, "a command is needed"
        code, _stdout, err = _main(["build", out])
        assert code == 2 and "--version" in err, err
        # the module as release.yml runs it: its exit code is main()'s
        r = subprocess.run([sys.executable, "-m", "ser2netweb.updates.manifest", "verify", out],
                           cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)
        assert r.returncode == 1 and "does not agree" in r.stderr, (r.returncode, r.stderr)
    print("main(): build with --date / --changelog / today, verify right and wrong, errors -> 1 "
          "with the reason, usage -> 2; python -m exits with main()'s code  OK")


# ---------------------------------------------------------------------------- fuzz
_NAME_FIRST = string.ascii_letters + string.digits
_NAME_REST = _NAME_FIRST + "._+-"
_KEY_FIRST = string.ascii_lowercase + string.digits
_KEY_REST = _KEY_FIRST + "_.-"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _rand_version(rnd: random.Random) -> str:
    v = f"{rnd.randint(0, 20)}.{rnd.randint(0, 30)}.{rnd.randint(0, 99)}"
    if rnd.random() < 0.2:
        v += "-" + rnd.choice(["rc.1", "rc.12", "beta", "alpha.3", "0.1"])
    return v


def _rand_text(rnd: random.Random, n: int = 12) -> str:
    pool = string.printable + "éü→\u0000 "
    return "".join(rnd.choice(pool) for _ in range(rnd.randint(0, n)))


def _rand_value(rnd: random.Random, depth: int = 0):
    """Any JSON value, a few levels deep at most."""
    makers = [lambda: None, lambda: True, lambda: False, lambda: rnd.randint(-5, 5),
              lambda: rnd.choice([0, 1, 2**63, -1, 10**30]), lambda: rnd.random() * 1e6,
              lambda: _rand_text(rnd),
              lambda: rnd.choice(["3.3.0", "v3.3.0", "2026-12-20", "0" * 64, "a.whl", ""])]
    if depth < 2:
        makers += [lambda: [_rand_value(rnd, depth + 1) for _ in range(rnd.randint(0, 3))],
                   lambda: {_rand_text(rnd, 6): _rand_value(rnd, depth + 1)
                            for _ in range(rnd.randint(0, 3))}]
    return rnd.choice(makers)()


def _rand_manifest(rnd: random.Random) -> dict:
    version = _rand_version(rnd)
    assets, names = {}, set()
    for _ in range(rnd.randint(1, 9)):
        key = rnd.choice(_KEY_FIRST) + "".join(rnd.choice(_KEY_REST)
                                               for _ in range(rnd.randint(0, 39)))
        name = rnd.choice(_NAME_FIRST) + "".join(rnd.choice(_NAME_REST)
                                                 for _ in range(rnd.randint(0, 60)))
        if key in assets or name in names or name in (MANIFEST, SUMS):
            continue
        names.add(name)
        assets[key] = {"name": name, "sha256": "".join(rnd.choice("0123456789abcdef")
                                                       for _ in range(64)),
                       "size": rnd.choice([1, rnd.randint(1, M.ASSET_MAX_BYTES),
                                           M.ASSET_MAX_BYTES])}
    d = {"format": M.FORMAT, "version": version, "tag": f"v{version}",
         "date": f"{rnd.randint(2000, 2099)}-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}",
         "notes_url": f"https://github.com/{REPO}/releases/tag/v{version}",
         "min_from": rnd.choice(["", "3.0.0", _rand_version(rnd)]), "assets": assets}
    if rnd.random() < 0.2:
        del d["min_from"]
    if rnd.random() < 0.2:
        del d["notes_url"]
    return d


def _valid(d) -> bool:
    """The rules a manifest follows (the module's docstring and ManifestError's cases), said
    once more, independently of parse()."""
    if not isinstance(d, dict) or d.get("format") != 1:
        return False
    v = d.get("version")
    if not isinstance(v, str) or parse_v(v) is None or v.startswith("v") or d.get("tag") != "v" + v:
        return False
    if not isinstance(d.get("date"), str) or not _DATE.fullmatch(d["date"]):
        return False
    mf = d.get("min_from", "")
    if mf and parse_v(mf) is None:
        return False
    assets = d.get("assets")
    if not isinstance(assets, dict) or not assets:
        return False
    names = set()
    for key, a in assets.items():
        if not _KEY.fullmatch(key) or not isinstance(a, dict):
            return False
        name, sha, size = a.get("name"), a.get("sha256"), a.get("size")
        if not isinstance(name, str) or not M.NAME.fullmatch(name) or name in names \
                or name in (MANIFEST, SUMS):
            return False
        if not isinstance(sha, str) or not _HEX64.fullmatch(sha):
            return False
        if type(size) is not int or not 0 < size <= M.ASSET_MAX_BYTES:
            return False
        names.add(name)
    return True


def _mutate(rnd: random.Random, d: dict) -> None:
    keys = ["format", "version", "tag", "date", "notes_url", "min_from", "assets", "extra"]
    asset_fields = ["name", "sha256", "size", "other"]
    kind = rnd.randrange(8)
    if kind == 0:
        d[rnd.choice(keys)] = _rand_value(rnd)
    elif kind == 1:
        d.pop(rnd.choice(keys), None)
    elif kind in (2, 3) and isinstance(d.get("assets"), dict) and d["assets"]:
        a = d["assets"][rnd.choice(list(d["assets"]))]
        if isinstance(a, dict):
            field = rnd.choice(asset_fields)
            if kind == 2:
                a[field] = _rand_value(rnd)
            else:
                a.pop(field, None)
    elif kind == 4 and isinstance(d.get("assets"), dict) and d["assets"]:
        first = next(iter(d["assets"].values()))
        d["assets"][_rand_text(rnd, 8)] = dict(first) if isinstance(first, dict) else first
    elif kind == 5 and isinstance(d.get("assets"), dict) and d["assets"]:
        a = d["assets"][rnd.choice(list(d["assets"]))]
        if isinstance(a, dict):   # a name of the edge: a path, a dot, too long, the manifest
            a["name"] = rnd.choice(["../x", ".x", "a/b", "a\\b", "x" * 201, "x" * 200, MANIFEST,
                                    SUMS, "a b", "ä", "a\n"])
    elif kind == 6 and isinstance(d.get("assets"), dict) and d["assets"]:
        a = d["assets"][rnd.choice(list(d["assets"]))]
        if isinstance(a, dict):   # a hash / size of the edge
            if rnd.random() < 0.5:
                a["sha256"] = rnd.choice(["A" * 64, "0" * 63, "0" * 65, "g" * 64, " " + "0" * 63])
            else:
                a["size"] = rnd.choice([0, -1, M.ASSET_MAX_BYTES + 1, 1.0, True, "1", 2048])
    else:
        d["version"] = rnd.choice(["3.3", "03.3.0", "3.3.0-", "v3.3.0", "3.3.0+x", "3.3.0-rc.1",
                                   " 3.3.0", "3.3.0 "])


def _check_read(m: "M.Manifest", raw: bytes) -> None:
    assert m.tag == "v" + m.version and parse_v(m.version) is not None
    assert m.sha256 == hashlib.sha256(raw).hexdigest()
    assert m.notes_url == "" or m.notes_url.startswith(f"https://github.com/{REPO}/")
    assert m.min_from == "" or parse_v(m.min_from) is not None
    names = [a.name for a in m.assets.values()]
    assert len(set(names)) == len(names) and not set(names) & {MANIFEST, SUMS}
    for key, a in m.assets.items():
        assert a.key == key and M.NAME.fullmatch(a.name) and _HEX64.fullmatch(a.sha256)
        assert type(a.size) is int and 0 < a.size <= M.ASSET_MAX_BYTES


def test_fuzz_manifest():
    seed = 20261218
    rnd = random.Random(seed)
    read = refused = 0
    for i in range(ITERATIONS):
        d = _rand_manifest(rnd)
        try:
            # a valid one reads back as it was, and dumps() is the same every time
            raw = dumps(d)
            m = parse(raw)
            _check_read(m, raw)
            assert m.version == d["version"] and m.date == d["date"]
            assert m.min_from == d.get("min_from", "")
            assert m.notes_url == d.get("notes_url", "")
            assert m.files() == {a["name"]: (a["sha256"], a["size"]) for a in d["assets"].values()}
            assert dumps(json.loads(raw)) == raw
            # mutated: read exactly when the rules say so, else ManifestError
            for _ in range(rnd.randint(1, 3)):
                _mutate(rnd, d)
            raw = json.dumps(d).encode() if rnd.random() < 0.5 else dumps(d)
            if rnd.random() < 0.15:   # bytes cut, flipped or inserted
                p = rnd.randrange(len(raw) + 1)
                raw = rnd.choice([raw[:p], raw[:p] + bytes([rnd.randrange(256)]) + raw[p + 1:],
                                  raw[:p] + os.urandom(rnd.randint(1, 4)) + raw[p:]])
                try:
                    want = _valid(json.loads(raw.decode("utf-8")))
                except (UnicodeDecodeError, ValueError):
                    want = False
            else:
                want = _valid(d)
            try:
                m = parse(raw)
            except ManifestError:
                assert not want, "a valid manifest refused"
                refused += 1
                continue
            assert want, "an invalid manifest read"
            _check_read(m, raw)
            read += 1
        except Exception:
            print(f"fuzz_manifest: seed {seed}, iteration {i}: {raw[:400]!r}")
            raise
    assert read > ITERATIONS // 20 and refused > ITERATIONS // 3, (read, refused)
    # a manifest larger than the limit, whatever it is
    big = dumps({**_rand_manifest(rnd), "pad": "x" * M.MANIFEST_MAX_BYTES})
    _refused(lambda: parse(big), "larger than")
    print(f"fuzz: {ITERATIONS} manifests made up at random read back as they were; mutated, "
          f"{read} read and {refused} refused exactly as the rules say, nothing else raised "
          f"(seed {seed})  OK")


def test_fuzz_sums():
    seed = 4242
    rnd = random.Random(seed)
    for i in range(ITERATIONS):
        want = {}
        lines = []
        for _ in range(rnd.randint(1, 12)):
            name = rnd.choice(_NAME_FIRST) + "".join(rnd.choice(_NAME_REST)
                                                     for _ in range(rnd.randint(0, 40)))
            sha = "".join(rnd.choice("0123456789abcdef") for _ in range(64))
            want[name] = want.get(name, sha)
            shown = want[name].upper() if rnd.random() < 0.2 else want[name]
            lines.append(f"{shown}{rnd.choice(['  ', ' *'])}{name}")
            if rnd.random() < 0.1:
                lines.append(rnd.choice(["", "   ", "\t"]))
        text = rnd.choice(["\n", "\r\n"]).join(lines) + rnd.choice(["", "\n"])
        try:
            assert parse_sums(text.encode()) == want
            # random damage: ManifestError, or still names and hashes that are right
            raw = bytearray(text.encode())
            for _ in range(rnd.randint(1, 3)):
                p = rnd.randrange(len(raw) + 1)
                op = rnd.randrange(3)
                if op == 0:
                    raw[p:p + 1] = b""
                elif op == 1:
                    raw[p:p] = bytes([rnd.choice(b"\n /*.\x00\xffzZ0")])
                else:
                    raw[p:p + 1] = bytes([rnd.randrange(256)])
            try:
                got = parse_sums(bytes(raw))
            except ManifestError:
                continue
            assert got and all(M.NAME.fullmatch(n) and _HEX64.fullmatch(s) for n, s in got.items())
        except Exception:
            print(f"fuzz_sums: seed {seed}, iteration {i}: {text[:400]!r}")
            raise
    print(f"fuzz: {ITERATIONS} SHA256SUMS as sha256sum writes them read back (text / binary "
          f"mode, upper case, CRLF, blank lines); damaged ones refused or right (seed {seed})  OK")


def test_fuzz_versions():
    seed = 7
    rnd = random.Random(seed)
    alphabet = "0123456789.-vrcabeta+ \tV"
    seen = []
    for i in range(ITERATIONS * 2):
        if rnd.random() < 0.5:
            text = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 16)))
        else:
            text = _rand_version(rnd)
            if rnd.random() < 0.3:
                text = rnd.choice(["v", " ", ""]) + text + rnd.choice(["", " ", "\n"])
        try:
            v = parse_v(text)
            if v is None:
                assert classify("1.0.0", text) is None and not newer(text, "0.0.0") \
                    and not newer("0.0.0", text)
                continue
            assert parse_v(str(v)) == v, "its text reads back the same"
            assert str(v) == text.strip().lstrip("v"), (str(v), text)
            assert v.is_release == (v.pre == "")
            if v.is_release:
                assert pep440(str(v)) == str(v)
            seen.append(v)
        except Exception:
            print(f"fuzz_versions: seed {seed}, iteration {i}: {text!r}")
            raise
    assert len(seen) > 100, len(seen)
    for _ in range(ITERATIONS):
        a, b = rnd.choice(seen), rnd.choice(seen)
        ka, kb = a.key(), b.key()
        assert (ka < kb) + (ka == kb) + (ka > kb) == 1
        assert newer(str(a), str(b)) == (ka > kb)
        if (ka == kb) != (a == b):   # (the same key: the same version, or pre-releases
            assert a.pre and b.pre   # spelled alike, rc.01 / rc.1)
        kind = classify(str(a), str(b))
        if kind is None:
            assert not b.is_release or kb <= ka
        else:
            assert b.is_release and kb > ka
            assert kind == (MAJOR if b.major != a.major else
                            MINOR if b.minor != a.minor else PATCH)
    ordered = sorted(seen, key=lambda v: v.key())
    assert all(not newer(str(x), str(y)) for x, y in zip(ordered, ordered[1:], strict=False))
    print(f"fuzz: versions - any text is none or reads back the same; the order is total; "
          f"newer() and classify() agree with it (seed {seed})  OK")


def main():
    test_build_refusals()
    test_parse_more()
    test_deep_nesting()
    test_verify_folder_more()
    test_main()
    test_fuzz_manifest()
    test_fuzz_sums()
    test_fuzz_versions()
    print("\nPASS: update manifest, SHA256SUMS and versions: refusals, main(), fuzzing")


if __name__ == "__main__":
    main()
