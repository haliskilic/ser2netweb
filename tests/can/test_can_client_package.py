"""The CAN client package (clients/ser2netweb-can, its own MIT-licensed distribution):

  * its copy of the native stream protocol is byte for byte ser2netweb/can/stream.py, so
    the client and the server cannot drift apart;
  * its packaging: the distribution and import names, MIT with its own LICENSE, Python 3.9
    or later, websockets as the one dependency (python-can as an extra), the command and
    the python-can entry point, none of the server's code imported;
  * its version: a release of ser2netweb whose client package is not the one recorded in
    clients/ser2netweb-can/released.json needs a new client version, else PyPI keeps the
    old code (release.yml skips a version that is there). --record writes the file;
  * the gaps it sends along with a program's frames, against the server's own scheduler (in
    virtual time): a program that never pauses is not later and later, a transfer keeps its
    separation time, a burst goes out as fast as without gaps;
  * its own tests pass (clients/ser2netweb-can/tests, unittest, run in a child process):
    the client library, the command, the python-can interface and the bridges against the
    fake server they bring (127.0.0.1 only). The vcan bridge parts need vcan0/vcan1 (the
    test network namespace and CI's CAN job have them; SER2NETWEB_VCAN_TESTS=1 turns their
    skip into a failure); the python-can parts need python-can (SER2NETWEB_OPTIONAL_TESTS=1
    likewise).

It binds 127.0.0.1: run it inside a network namespace locally.

With --dist DIST (CI's job "pypi package ser2netweb-can (build)", whose artifact
pypi-client-dist release.yml publishes) it checks the sdist and the wheel `python -m build`
made of the client instead of running its tests (binds nothing): the two files of
ser2netweb_can/_version.py's version; the wheel has exactly the package, byte for byte as
this tree has it (so its stream.py is the server's), the MIT LICENSE in its .dist-info, the
METADATA PyPI shows (name, version, MIT, Python 3.9+, websockets and the python-can extra,
the README as its description, the project's links) and the two entry points, the command
ser2netweb-can and the python-can interface ser2netweb (ser2netweb_can.plugin:Ser2netwebBus);
the sdist has the same package, pyproject.toml, README.md, LICENSE and MANIFEST.in, and
nothing else of the tree (no tests).

Run: python3 tests/can/test_can_client_package.py
     python3 tests/can/test_can_client_package.py --dist pypi-client-dist
     python3 tests/can/test_can_client_package.py --record      # a release with a new client version
"""
from __future__ import annotations

import argparse
import ast
import configparser
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT

CLIENT = os.path.join(ROOT, "clients", "ser2netweb-can")
PACKAGE = os.path.join(CLIENT, "ser2netweb_can")
RELEASED = os.path.join(CLIENT, "released.json")


def read(*parts: str) -> str:
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def read_bytes(*parts: str) -> bytes:
    with open(os.path.join(*parts), "rb") as fh:
        return fh.read()


def server_stream() -> bytes:
    return read_bytes(ROOT, "ser2netweb", "can", "stream.py")


def test_stream_copy_is_identical():
    server, client = server_stream(), read_bytes(PACKAGE, "stream.py")
    assert server == client, ("clients/ser2netweb-can/ser2netweb_can/stream.py differs from "
                              "ser2netweb/can/stream.py: copy the server's file over")
    print("stream.py of the client package is the server's, byte for byte  OK")


def test_packaging():
    toml = read(CLIENT, "pyproject.toml")
    for line in ('name = "ser2netweb-can"', 'license = "MIT"', 'license-files = ["LICENSE"]',
                 'requires-python = ">=3.9"', 'dependencies = ["websockets>=14.2"]',
                 'python-can = ["python-can>=4.3"]',
                 'ser2netweb-can = "ser2netweb_can.cli:main"',
                 '[project.entry-points."can.interface"]',
                 'ser2netweb = "ser2netweb_can.plugin:Ser2netwebBus"',
                 'packages = ["ser2netweb_can"]'):
        assert line in toml, f"clients/ser2netweb-can/pyproject.toml lacks {line}"
    licence = read(CLIENT, "LICENSE")
    assert licence.startswith("MIT License") and "Copyright (c) 2026 Halis KILIÇ" in licence
    readme = read(CLIENT, "README.md")
    assert "MIT" in readme and "AGPL" in readme, "the client README says how it is licensed"
    # PyPI shows the README: a relative link there leads nowhere
    relative = [t for t in re.findall(r"\]\(([^)\s]+)\)", readme)
                if not t.startswith(("https://", "#"))]
    assert not relative, f"clients/ser2netweb-can/README.md has relative links: {relative}"
    # (setuptools would put tests/test*.py, without their helpers, into the sdist)
    with open(os.path.join(CLIENT, "MANIFEST.in"), encoding="utf-8") as fh:
        manifest = [ln.split() for ln in fh if ln.strip() and not ln.startswith("#")]
    assert ["prune", "tests"] in manifest, manifest
    # the server's pyproject.toml leaves the client out of the ser2netweb distribution
    assert 'include = ["ser2netweb", "ser2netweb.*"]' in read(ROOT, "pyproject.toml")
    # nothing of the server is imported (the client is a separate, MIT-licensed package)
    for path in glob.glob(os.path.join(PACKAGE, "*.py")):
        tree = ast.parse(read(path), path)
        for node in ast.walk(tree):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                     [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level
                     else [])
            bad = [n for n in names if n == "ser2netweb" or n.startswith("ser2netweb.")]
            assert not bad, f"{os.path.relpath(path, ROOT)} imports the server: {bad}"
    version = re.search(r'__version__ = "([^"]+)"', read(PACKAGE, "_version.py"))
    assert version, "ser2netweb_can/_version.py has the version"
    print(f"ser2netweb-can {version.group(1)}: MIT, Python >= 3.9, websockets only, the "
          "command and the python-can entry point; no server imports  OK")


def client_now() -> dict[str, str]:
    """The client's version, its code's hash (without _version.py, line ends as git keeps
    them) and the server's version, as released.json has them."""
    digest = hashlib.sha256()
    for name, data in sorted(package_files().items()):
        if not name.endswith("/_version.py"):
            data = data.replace(b"\r\n", b"\n")
            digest.update(f"{name} {len(data)}\n".encode() + data)
    server = re.search(r'__version__ = "([^"]+)"', read(ROOT, "ser2netweb", "__init__.py"))
    assert server, "ser2netweb/__init__.py has the version"
    return {"client": client_version()[0], "server": server.group(1),
            "sha256": digest.hexdigest()}


def test_version_follows_the_code():
    with open(RELEASED, encoding="utf-8") as fh:
        released = json.load(fh)
    problem = version_problem(released, client_now())
    assert not problem, problem
    # (what it finds: a release with other code under the same version, a version not recorded)
    was = {"client": "0.1.0", "server": "3.1.0", "sha256": "a"}
    assert not version_problem(was, {**was, "sha256": "b"}), "development after 3.1.0"
    assert not version_problem(was, {**was, "server": "3.2.0"}), "the same client again"
    assert "Raise" in version_problem(was, {**was, "server": "3.2.0", "sha256": "b"})
    assert "--record" in version_problem(was, {**was, "client": "0.1.1", "sha256": "b"})
    print("the client's version follows its code  OK")


def version_problem(released: dict[str, str], now: dict[str, str]) -> str:
    if now["client"] != released["client"]:
        return (f"clients/ser2netweb-can is {now['client']}, released.json says "
                f"{released['client']}: run tests/can/test_can_client_package.py --record")
    if now["sha256"] != released["sha256"] and now["server"] != released["server"]:
        return (f"clients/ser2netweb-can changed since it was released as {now['client']} with "
                f"{released['server']}: PyPI would keep the old code. Raise ser2netweb_can/"
                "_version.py, then run tests/can/test_can_client_package.py --record")
    return ""


def paced(writes_ns: list[int], *, echo_ms: float = 0.3, bitrate: int = 500000,
          carry: bool = True) -> list[tuple[int, int]]:
    """(start, end) on the bus of the frames a program writes at these times: the client's
    Pacer, then the server's scheduler, with a clock of their own. [] for one not sent."""
    from ser2netweb.can import scheduler
    from ser2netweb.can.config import CanBusConfig
    from ser2netweb.can.frame import TxRequest, frame_bits
    if CLIENT not in sys.path:
        sys.path.insert(0, CLIENT)
    from ser2netweb_can.frames import TxResult
    from ser2netweb_can.pacing import Pacer
    clock = [1_000_000_000]
    bus = CanBusConfig.from_dict({"name": "x", "adapter": {"backend": "sim", "channel": "x"},
                                  "bus": {"bitrate": bitrate},
                                  "tx": {"enabled": True, "session_queue": 5000}})
    pacer = Pacer(max_age_ms=bus.tx.max_age_ms, clock=lambda: clock[0] / 1e9)
    sent: dict[int, tuple[int, int]] = {}
    wire: list[tuple[int, int, tuple]] = []      # start, end, frame

    class Host:
        def __init__(self) -> None:
            self.bus = bus

        def tx_refusal(self, *_a: object) -> None: ...

        def tx_state_changed(self) -> None: ...

        def load_percent(self) -> float:
            return 0.0

        def tx_clean(self) -> int:
            return len(sent)

        def tx_outcomes(self, outcomes: list) -> None:
            for o in outcomes:
                pacer.result(TxResult(0, o.result))

    class Session:
        id, user = 1, "u"

    class Backend:
        confirms_tx, tx_capacity = True, 138

        def send(self, *frame: object) -> None:
            start = max(clock[0], wire[-1][1] if wire else 0)
            bits = sum(frame_bits(*frame[:3]))
            wire.append((start, start + int(bits * 1e9 / bitrate), frame))

    saved, scheduler._now_ns = scheduler._now_ns, lambda: clock[0]
    try:
        sched = scheduler.TxScheduler(Host())
        sched.attach(Backend())
        t0, i = clock[0], 0
        while i < len(writes_ns) or wire or any(q.items for q in sched._queues.values()):
            now = clock[0]
            while i < len(writes_ns) and t0 + writes_ns[i] <= now:
                gap = pacer.gap_us(writes_ns[i]) if carry else 0
                pacer.handed()
                sched.submit(Session, [TxRequest(i + 1, 0x123, 0, 8, i.to_bytes(8, "big"),
                                                 gap * 1000, 0)])
                i += 1
            while wire and wire[0][1] + int(echo_ms * 1e6) <= now:
                start, end, frame = wire.pop(0)
                sched.on_echo(*frame)
                pacer.result(TxResult(0, "sent"))
                sent[int.from_bytes(frame[3], "big")] = (start - t0, end - t0)
            out: list = []
            with sched._cv:     # (which it lets go while the adapter takes a frame)
                sched._expire(now, out)
                sched._feed(now, out, [])
            sched._host.tx_outcomes(out)
            times = [now + max(1000, int(min(sched._wait_s(now)) * 1e9))]
            if i < len(writes_ns):
                times.append(t0 + writes_ns[i])
            if wire:
                times.append(wire[0][1] + int(echo_ms * 1e6))
            clock[0] = max(now + 1, min(t for t in times if t > now))
    finally:
        scheduler._now_ns = saved
    return [sent.get(n, ()) for n in range(len(writes_ns))]


def test_gaps_against_the_scheduler():
    for period_ms, seconds in ((10, 90), (2, 20)):
        writes = [n * period_ms * 1_000_000 for n in range(seconds * 1000 // period_ms)]
        got = paced(writes)
        lost = got.count(())
        assert not lost, f"{lost} of {len(got)} frames expired, one every {period_ms} ms"
        late = max(end - at for (_s, end), at in zip(got, writes, strict=True)) / 1e6
        assert late < 700, f"{late:.0f} ms late, a frame every {period_ms} ms"
    # an ISO-TP transfer of 4095 bytes, 1 ms from the end of a frame to the next one
    got = paced([n * 1_000_000 for n in range(587)])
    least = min(b[0] - a[1] for a, b in zip(got, got[1:], strict=False)) / 1e6
    assert least > 0.9, f"the separation time went down to {least:.2f} ms"
    # written back to back: as fast as without gaps
    burst = [n * 5_000 for n in range(1000)]
    took, plain = paced(burst)[-1][1], paced(burst, carry=False)[-1][1]
    assert took <= plain * 1.05, f"{took / 1e6:.0f} ms, {plain / 1e6:.0f} without gaps"
    print("the client's gaps with the server's scheduler: steady frames stay in time, a "
          "transfer keeps its separation time, a burst its speed  OK")


def test_client_tests():
    env = dict(os.environ, PYTHONPATH=CLIENT, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s",
                           os.path.join(CLIENT, "tests"), "-v"], cwd=CLIENT, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=400)
    # the "SKIP ..." lines of skipped parts go on to run_all's summary
    for line in proc.stdout.splitlines():
        if line.startswith("SKIP"):
            print(line)
    ran = re.search(r"^Ran (\d+) tests?", proc.stderr, re.M)
    if proc.returncode != 0 or not ran:
        sys.stdout.write(proc.stdout[-3000:])
        sys.stderr.write(proc.stderr[-6000:])
    assert proc.returncode == 0 and ran, "the client package's tests failed (output above)"
    print(f"clients/ser2netweb-can/tests: {ran.group(1)} tests passed  OK")


def client_version() -> tuple[str, str]:
    """ser2netweb_can/_version.py's version, as it is and as PEP 440 writes it in the
    files' names and METADATA (0.2.0-rc.1 is 0.2.0rc1)."""
    raw = re.search(r'__version__ = "([^"]+)"', read(PACKAGE, "_version.py"))
    assert raw, "ser2netweb_can/_version.py has the version"
    try:
        from packaging.version import Version
    except ImportError:  # pip's copy
        from pip._vendor.packaging.version import Version
    return raw.group(1), str(Version(raw.group(1)))


def package_files() -> dict[str, bytes]:
    """The package's files in this tree (no bytecode), by their path in the wheel."""
    out = {}
    for folder, dirs, files in os.walk(PACKAGE):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if not name.endswith((".pyc", ".pyo")):
                path = os.path.join(folder, name)
                out[os.path.relpath(path, CLIENT).replace(os.sep, "/")] = read_bytes(path)
    return out


def fail(msg: str) -> None:
    print(f"FAIL: {msg}")
    raise SystemExit(1)


def check_dist(dist: str) -> None:
    raw, v = client_version()
    stem = f"ser2netweb_can-{v}"
    wheel_name, sdist_name = f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"
    names = sorted(os.listdir(dist))
    if names != sorted([wheel_name, sdist_name]):
        fail(f"{dist} holds {names}, not {sdist_name} and {wheel_name}")
    pkg = package_files()
    licence = read_bytes(CLIENT, "LICENSE")
    readme = read(CLIENT, "README.md")

    info = f"{stem}.dist-info"
    with zipfile.ZipFile(os.path.join(dist, wheel_name)) as z:
        files = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    own = {f"{info}/{n}" for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt",
                                   "top_level.txt", "licenses/LICENSE")}
    if set(files) != set(pkg) | own:
        fail(f"the wheel's files: missing {sorted((set(pkg) | own) - set(files))}, "
             f"extra {sorted(set(files) - set(pkg) - own)}")
    changed = sorted(n for n in pkg if files[n] != pkg[n])
    if changed:
        fail(f"the wheel's {changed} differ from this tree's")
    if files["ser2netweb_can/stream.py"] != server_stream():
        fail("the wheel's ser2netweb_can/stream.py is not ser2netweb/can/stream.py")
    if files[f"{info}/licenses/LICENSE"] != licence or not licence.startswith(b"MIT License"):
        fail("the wheel's LICENSE is not clients/ser2netweb-can/LICENSE (MIT)")
    wheel_meta = files[f"{info}/WHEEL"].decode("utf-8").splitlines()
    for line in ("Root-Is-Purelib: true", "Tag: py3-none-any"):
        if line not in wheel_meta:
            fail(f"the wheel's WHEEL has no {line!r}")
    if files[f"{info}/top_level.txt"].decode("utf-8").split() != ["ser2netweb_can"]:
        fail(f"top_level.txt: {files[f'{info}/top_level.txt']!r}")

    # METADATA, the page PyPI shows: the headers, then the README as the description
    metadata = files[f"{info}/METADATA"].decode("utf-8")
    headers, _, body = metadata.partition("\n\n")
    lines = headers.splitlines()
    for line in ("Name: ser2netweb-can", f"Version: {v}", "Requires-Python: >=3.9",
                 "License-Expression: MIT", "License-File: LICENSE",
                 "Description-Content-Type: text/markdown", "Provides-Extra: python-can",
                 "Classifier: Typing :: Typed"):
        if line not in lines:
            fail(f"the wheel's METADATA has no {line!r}")
    requires = sorted(ln for ln in lines if ln.startswith("Requires-Dist: "))
    if requires != ["Requires-Dist: python-can>=4.3; extra == \"python-can\"",
                    "Requires-Dist: websockets>=14.2"]:
        fail(f"the wheel's dependencies: {requires}")
    summary = [ln for ln in lines if ln.startswith("Summary: ")]
    if len(summary) != 1 or len(summary[0]) > len("Summary: ") + 512:
        fail(f"the wheel's METADATA needs one Summary line of at most 512 characters: {summary}")
    urls = [ln.split(", ", 1)[-1] for ln in lines if ln.startswith("Project-URL: ")]
    if not urls or any(not u.startswith("https://github.com/haliskilic/ser2netweb") for u in urls):
        fail(f"the wheel's project links: {urls}")
    if any(ln.startswith("Classifier: License ::") for ln in lines):
        fail("a licence classifier next to License-Expression (PEP 639: one or the other)")
    if body.rstrip("\n") != readme.rstrip("\n"):
        fail("the wheel's description is not clients/ser2netweb-can/README.md")

    # the command and the python-can interface, pointing at what the package defines
    entry = configparser.ConfigParser(delimiters=("=",))
    entry.optionxform = str  # (keep the names as they are)
    entry.read_string(files[f"{info}/entry_points.txt"].decode("utf-8"))
    got = {s: dict(entry[s]) for s in entry.sections()}
    want = {"console_scripts": {"ser2netweb-can": "ser2netweb_can.cli:main"},
            "can.interface": {"ser2netweb": "ser2netweb_can.plugin:Ser2netwebBus"}}
    if got != want:
        fail(f"the wheel's entry points: {got}, not {want}")
    for target in (t for group in want.values() for t in group.values()):
        module, _, attr = target.partition(":")
        tree = ast.parse(files[module.replace(".", "/") + ".py"])
        if not any(isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == attr
                   for n in tree.body):
            fail(f"the entry point {target}: no {attr} in {module}")
    print(f"{wheel_name}: the package ({len(pkg)} files, byte for byte this tree's; "
          "stream.py the server's), the MIT LICENSE, METADATA (MIT, Python >= 3.9, "
          "websockets, the extra python-can, the README), ser2netweb-can = "
          "ser2netweb_can.cli:main and the python-can interface ser2netweb  OK")

    top = f"{stem}/"
    with tarfile.open(os.path.join(dist, sdist_name)) as t:
        members = {m.name: m for m in t.getmembers() if m.isfile()}
        if any(not n.startswith(top) for n in members):
            fail("an sdist file outside its folder")
        sfiles = {n[len(top):]: t.extractfile(m).read()  # (regular files only)
                  for n, m in members.items()}
    tree_files = dict(pkg, **{n: read_bytes(CLIENT, n) for n in
                              ("pyproject.toml", "README.md", "LICENSE", "MANIFEST.in")})
    generated = {"PKG-INFO", "setup.cfg"}
    extra = {n for n in set(sfiles) - set(tree_files) - generated
             if not n.startswith("ser2netweb_can.egg-info/")}
    if extra or not set(tree_files) | generated <= set(sfiles):
        fail(f"the sdist: extra {sorted(extra)}, missing "
             f"{sorted((set(tree_files) | generated) - set(sfiles))}")
    changed = sorted(n for n in tree_files if sfiles[n] != tree_files[n])
    if changed:
        fail(f"the sdist's {changed} differ from this tree's")
    if f"Version: {v}" not in sfiles["PKG-INFO"].decode("utf-8").splitlines():
        fail(f"the sdist's PKG-INFO is not version {v}")
    print(f"{sdist_name}: the same package, pyproject.toml, README.md, LICENSE, MANIFEST.in "
          "and nothing else of the tree  OK")
    if raw != v:
        print(f"(version {raw} is {v} in the files' names and METADATA)")


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dist", help="the folder python -m build wrote the client's files to: "
                                   "check them instead of running the client's tests")
    ap.add_argument("--record", action="store_true",
                    help="write released.json for the client as it is now, and stop")
    args = ap.parse_args(argv)
    if args.record:
        with open(RELEASED, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(client_now(), fh, indent=2)
            fh.write("\n")
        print(f"recorded: {client_now()}")
        return
    test_stream_copy_is_identical()
    test_packaging()
    test_version_follows_the_code()
    if args.dist:
        check_dist(args.dist)
        print("\nPASS: the CAN client package's sdist and wheel")
        return
    test_gaps_against_the_scheduler()
    test_client_tests()
    print("\nPASS: the CAN client package")


if __name__ == "__main__":
    main(sys.argv[1:])
