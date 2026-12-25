"""packaging/docker/docker-entrypoint.sh: the account it hands the server to.

The script runs here on scratch paths, with stand-ins for what only root in a container
has (id, the owner of /data as stat tells it, setpriv, which prints what it would start);
tests/docker_smoke.sh runs the image itself. Checked:
- /data of user:group: the server gets both; of root: 10001:10001 (the files handed over);
- /data of a user but of root's group: that user with the group 10001, never group 0,
  neither as the primary nor as a supplementary group;
- without CAP_SETUID and CAP_SETGID (--cap-drop ALL) the start stops with one line that
  says what to do, before anything in /data changes.

Run: python3 tests/packaging/test_docker_entrypoint.py   (stdlib only; Linux)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
SCRIPT = os.path.join(ROOT, "packaging", "docker", "docker-entrypoint.sh")
DOCKER_CAPS = "00000000a80425fb"   # (Docker's default set)


def start(owner: str, caps: str = DOCKER_CAPS, groups: str = "0") -> tuple[int, str, str]:
    """Run it as root on a /data of `owner` (uid:gid): (exit status, output, the chowns)."""
    uid, gid = owner.split(":")
    with tempfile.TemporaryDirectory() as tmp:
        data, bin_dir = os.path.join(tmp, "data"), os.path.join(tmp, "bin")
        os.mkdir(data)
        os.mkdir(bin_dir)
        chowns = os.path.join(tmp, "chowns")
        for name, body in (
                ("id", f'case "$1" in -u) echo 0 ;; -G) echo "{groups}" ;; esac'),
                ("stat", f'case "$*" in "-c %u "*) echo {uid} ;; "-c %g "*) echo {gid} ;; '
                         f'*) exec {shutil.which("stat")} "$@" ;; esac'),
                ("chown", f'echo "$*" >> {chowns}'),
                ("setpriv", 'echo "setpriv $*"')):
            with open(os.path.join(bin_dir, name), "w", encoding="utf-8") as fh:
                fh.write(f"#!/bin/sh\n{body}\n")
            os.chmod(os.path.join(bin_dir, name), 0o755)
        with open(SCRIPT, encoding="utf-8") as fh:
            text = fh.read()
        status = os.path.join(tmp, "status")
        with open(status, "w", encoding="ascii") as fh:
            fh.write(f"Name:\tsh\nCapPrm:\t{caps}\nCapEff:\t{caps}\n")
        # (no serial ports: this machine's are none of the test's business)
        for pattern, here in ((r"(?m)^DATA=.*$", f"DATA={data}"),
                              (r"(?m)^SERIAL=.*$", f'SERIAL="{tmp}/none*"'),
                              (r"/proc/self/status", status)):
            text, n = re.subn(pattern, here, text)
            assert n, pattern
        env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}
        p = subprocess.run(["/bin/sh", "-c", text, "entrypoint"], env=env, capture_output=True,
                           text=True, timeout=30)
        changed = ""
        if os.path.exists(chowns):
            with open(chowns, encoding="utf-8") as fh:
                changed = fh.read()
        return p.returncode, p.stdout + p.stderr, changed


def started(out: str) -> str:
    """The account and groups setpriv starts the server with."""
    runs = re.findall(r"(?m)^setpriv (.*) python /app/ser2netweb\.py ", out)
    assert len(runs) == 1, out
    return runs[0]


def test_account():
    for owner, groups, want in (
            ("1000:1000", "0", "--reuid=1000 --regid=1000 --clear-groups"),
            ("1000:50", "0 20 50", "--reuid=1000 --regid=50 --groups=20"),
            ("10001:10001", "0", "--reuid=10001 --regid=10001 --clear-groups"),
            ("0:0", "0 20", "--reuid=10001 --regid=10001 --groups=20")):
        rc, out, chowns = start(owner, groups=groups)
        assert rc == 0 and started(out) == want, (owner, out)
        if owner != "10001:10001":  # (the scratch folder isn't really that account's)
            assert ("ser2netweb:ser2netweb" in chowns) == (owner == "0:0"), (owner, chowns)
        assert "root's group" not in out, out
    print("/data's owner: user and group as they are, root's handed to 10001  OK")


def test_never_roots_group():
    for uid in ("1000", "10001"):
        rc, out, _chowns = start(f"{uid}:0", groups="0 20")
        assert rc == 0 and started(out) == f"--reuid={uid} --regid=10001 --groups=20", out
        assert f"belongs to uid {uid} and root's group" in out, out
    print("/data of a user and root's group: the server's group is 10001  OK")


def test_dropped_capabilities():
    for owner, account in (("0:0", "10001:10001"), ("1000:1000", "1000:1000"),
                           ("10001:10001", "10001:10001")):
        for caps in ("0" * 16, "0000000000000040", "0000000000000080"):  # none, one of the two
            rc, out, chowns = start(owner, caps)
            assert rc == 1 and "setpriv" not in out and not chowns, (owner, caps, rc, out)
            assert len(out.splitlines()) == 1 and "SETUID and SETGID" in out \
                and f"--user {account}," in out and "--cap-add SETUID --cap-add SETGID" in out, out
    rc, out, _chowns = start("1000:1000", "00000000000000c0")   # just those two: enough
    assert rc == 0 and started(out), out
    print("without SETUID / SETGID: one line says what to do, nothing changed  OK")


def main():
    if not sys.platform.startswith("linux") or not shutil.which("awk"):
        print("SKIP: the image's entrypoint is for Linux")
        return
    test_account()
    test_never_roots_group()
    test_dropped_capabilities()
    print("\nPASS: the Docker entrypoint")


if __name__ == "__main__":
    main()
