"""The CAN client package (clients/ser2netweb-can, its own MIT-licensed distribution):

  * its copy of the native stream protocol is byte for byte ser2netweb/can/stream.py, so
    the client and the server cannot drift apart;
  * its packaging: the distribution and import names, MIT with its own LICENSE, Python 3.9
    or later, websockets as the one dependency (python-can as an extra), the command and
    the python-can entry point, none of the server's code imported;
  * its own tests pass (clients/ser2netweb-can/tests, unittest, run in a child process):
    the client library, the command, the python-can interface and the bridges against the
    fake server they bring (127.0.0.1 only). The vcan bridge parts need vcan0/vcan1 (the
    test network namespace and CI's CAN job have them; SER2NETWEB_VCAN_TESTS=1 turns their
    skip into a failure); the python-can parts need python-can (SER2NETWEB_OPTIONAL_TESTS=1
    likewise).

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/test_can_client_package.py
"""
from __future__ import annotations

import ast
import glob
import os
import re
import subprocess
import sys

from _server import ROOT

CLIENT = os.path.join(ROOT, "clients", "ser2netweb-can")
PACKAGE = os.path.join(CLIENT, "ser2netweb_can")


def read(*parts: str) -> str:
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def test_stream_copy_is_identical():
    with open(os.path.join(ROOT, "ser2netweb", "can", "stream.py"), "rb") as a, \
            open(os.path.join(PACKAGE, "stream.py"), "rb") as b:
        server, client = a.read(), b.read()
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


def test_client_tests():
    env = dict(os.environ, PYTHONPATH=CLIENT, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s",
                           os.path.join(CLIENT, "tests"), "-v"], cwd=CLIENT, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=220)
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


def main():
    test_stream_copy_is_identical()
    test_packaging()
    test_client_tests()
    print("\nPASS: the CAN client package")


if __name__ == "__main__":
    main()
