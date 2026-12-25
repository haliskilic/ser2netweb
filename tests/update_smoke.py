#!/usr/bin/env python3
"""The updater of the Linux binary for real (CI job "self-update under systemd (binary)",
standalone.yml). It needs root, systemd as PID 1 and the network, as on GitHub's ubuntu
runners, and it installs a user, units, /usr/local/bin/ser2netweb and /var/lib/ser2netweb:
run it only on a throwaway machine.

    sudo python3 tests/update_smoke.py <build A> <next build> [--result-by app|test]
    python3 tests/update_smoke.py --next-version    # the version the next build must have

Build A is installed with packaging/systemd/ser2netweb-install.sh from files laid out as a release
has them; the next build is the same tree with the next patch version. GitHub is the
stand-in of tests/_fake_github.py on 127.0.0.1, which only root's trust file can name;
every request is handed over by the account ser2netweb with the service's own function
(install.hand_over: pending.json, then request.json), and ser2netweb-update.path starts
root's updater on it. Build A runs two mappings: one on a pseudo-terminal, one whose device
is gone; pending.json names those that ran before, which the new version must run again:

 0. the script installs and enables the updater's units, writes the trust file of
    --update-source as the updater reads it; the account ser2netweb sees the updater as
    available; started with nothing to do, the updater does nothing;
 1. refused, nothing changed (the binary, the service's and the helper's processes, the
    program's folder), each answered in outcome.json: the installed version and an older
    one (GitHub not even asked); a release only the data folder knows; a source root does
    not list; a release without attestation; a staged file changed after it was verified;
    a link in its place;
 2. the new version reports problems (a mapping that ran before does not run again):
    rolled back, build A runs again;
 3. a "next" that does not start, so no report comes: rolled back after the two minutes,
    build A runs again;
 4. the next build: installed, the service and the helper run it, the mapping that ran
    before runs again, the build before is ser2netweb.previous; then back by hand, as the
    guide says;
 4c. the updater killed (SIGKILL) once the next build is in place: root's note of the
    update makes ser2netweb-update.path start it again, and that run finishes the update
    (the new version's check of itself, asked for again): installed; back by hand;
 4b. the mode auto (updates.mode "auto", the window any time; ser2netweb asks the stand-in
    for GitHub through a module SER2NETWEB_LIB_OVERRIDE puts first, set in a drop-in of the
    service's unit): a minor release is downloaded and waits for an admin's approval, and
    nothing is handed over; approved through POST /api/v1/updates/approve it is handed
    over by itself, and root's updater, which verifies for itself, refuses it (GitHub no
    longer attests its binary): ser2netweb records that. Then the next build, a patch
    release: installed by itself, with no install call (only a check now), as "auto";
 5. the real GitHub, asked from inside the unit's sandbox for a release it does not have:
    its answer arrives (DNS, the CA certificates, HTTPS under the hardening);
 6. the path unit started the updater once per request; --no-self-update removes the
    units, --uninstall what the updater kept next to the binary.

Who writes result.json is one parameter: --result-by app (the default: the new version's
own check of itself, ser2netweb/updates/selfcheck.py, which also records how the update
ended in update-state.json, checked here, and removes the update's files) or test (this
test, as the account ser2netweb, the moment the new binary is in place: for a build without
that check; with it, both write, and the first the updater reads counts). What the
updater answered is read from outcome.json, or, where ser2netweb took that away first,
from the updater's own lines in the journal.

A failed part is said with the units' journals, the machine is put back to build A, and
the rest still runs: one run shows everything that is wrong.
"""
import argparse
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from tests._fake_github import FakeGitHub, newer_than, release_files
from tests._server import free_port

from ser2netweb import __version__
from ser2netweb.updates import MANIFEST, SUMS, install
from ser2netweb.updates.install import linux
from ser2netweb.updates.manifest import build, dumps

USER = "ser2netweb"
BIN = "/usr/local/bin/ser2netweb"
BIN_DIR = os.path.dirname(BIN)
DATA = "/var/lib/ser2netweb"
UPDATES = os.path.join(DATA, install.UPDATES_DIR)
OUTCOME = os.path.join(UPDATES, install.OUTCOME_FILE)
REQUEST = os.path.join(UPDATES, install.REQUEST_FILE)
TRUST = "/etc/ser2netweb/update-trust.json"
UNITS = "/etc/systemd/system"
SERVICE, HELPER = "ser2netweb.service", "ser2netweb-helper.service"
UPDATER, WATCH = "ser2netweb-update.service", "ser2netweb-update.path"
LISTEN = "127.0.0.1:18093"
MIRROR = "/srv/ser2netweb-updates"   # a folder of root's (empty), for --update-source
STATE_FILE = os.path.join(DATA, "update-state.json")   # how ser2netweb recorded an update
DEVICES = "/run/update-smoke"        # the mappings' serial devices
PTY_MAPPING, GONE_MAPPING = "updsmoke_pty", "updsmoke_gone"
ARCH = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine(), "")
KEY, ASSET = f"linux-{ARCH}", f"ser2netweb-linux-{ARCH}"
BROKEN = b"#!/bin/sh\n# a release that does not start\nexit 3\n"
# the mode auto (part 4b): the stand-in for GitHub, for the service, through a module that
# SER2NETWEB_LIB_OVERRIDE puts first (a drop-in of the service's unit names the folder)
SHIM_DIR = os.path.join(DEVICES, "shim")
DROP_IN = os.path.join(UNITS, SERVICE + ".d", "update-smoke-github.conf")
TOKEN = "s2n_admin_token_of_the_update_smoke"   # an admin API token in config.json
SHIM = '''
import importlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]
sys.modules.pop(__name__, None)
importlib.invalidate_caches()
sys.modules[__name__] = importlib.import_module(__name__)   # the real module, in its place

from ser2netweb.updates import github as _github

# the API and the release files from the stand-in; what an attestation must name stays
# GitHub's own address (github.SITE)
_github.API = "@GITHUB@"
_file_url = _github.file_url
_github.file_url = lambda tag, name, site=None: _file_url(tag, name, site or "@GITHUB@")
'''


class Failure(Exception):
    pass


class State:
    """What the parts share."""
    gh: FakeGitHub
    release: str            # the folder laid out as a release (build A)
    a_version = next_version = ""
    a_sha = ""
    next_bytes = b""
    result_by = "app"
    real_github = True
    pty = -1                # the pseudo-terminal's master side (open for the whole test)
    pty_port = 0            # where the pseudo-terminal's mapping listens
    pids: dict = {}         # the service's and the helper's main processes
    names: list = []        # what the program's folder holds of ser2netweb's
    runs = 0                # how often the updater must have been started
    since = 0.0
    failed: list = []


S = State()


def say(text: str) -> None:
    print(text, flush=True)


def fail(text: str) -> None:
    raise Failure(text)


def run(*cmd: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
    p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    if check and p.returncode != 0:
        fail(f"{' '.join(cmd)}: exit {p.returncode}\n{p.stdout}{p.stderr}")
    return p


def prop(unit: str, name: str) -> str:
    return run("systemctl", "show", "-p", name, "--value", unit).stdout.strip()


def sha(data) -> str:
    if isinstance(data, str):
        h = hashlib.sha256()
        with open(data, "rb") as fh:
            while chunk := fh.read(1 << 20):
                h.update(chunk)
        return h.hexdigest()
    return hashlib.sha256(data).hexdigest()


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def write(path: str, data: bytes, mode: int = 0o600) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
    os.chmod(path, mode)


def version_of(binary: str) -> str:
    said = run(binary, "--version", timeout=120).stdout.strip()
    m = re.fullmatch(r"ser2netweb (\d+\.\d+\.\d+)", said)
    if not m:
        fail(f"{binary} --version said {said!r}")
    return m.group(1)


def healthy() -> bool:
    try:
        with urllib.request.urlopen(f"http://{LISTEN}/healthz", timeout=3) as r:
            return b"ok" in r.read()
    except OSError:
        return False


def wait(what: str, cond, seconds: float = 90.0) -> None:
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            fail(f"{what}: not within {seconds:.0f} s")
        time.sleep(0.5)


def service_account() -> tuple:
    """(uid, gid) of the account ser2netweb."""
    account = pwd.getpwnam(USER)
    return account.pw_uid, account.pw_gid


def system() -> linux.System:
    """The installed system as the updater's code knows it (its defaults)."""
    return linux.System(binary=BIN, data_dir=DATA, unit_dir=UNITS, trust_file=TRUST,
                        root=os.geteuid())


def as_service(fn) -> None:
    """Do something as the account ser2netweb, as the service does it."""
    uid, gid = service_account()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            os.umask(0o077)
            fn()
            code = 0
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(code)
    if os.waitpid(pid, 0)[1] != 0:
        fail("the account ser2netweb could not do that (above)")


def listens(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def mappings() -> None:
    """Two mappings in build A's config.json: one on a pseudo-terminal (it runs), one on a
    device that is gone (it waits for it); the service reads the file again."""
    S.pty, slave = os.openpty()
    device = os.ttyname(slave)
    os.close(slave)
    uid, gid = service_account()
    os.chown(device, uid, gid)
    os.chmod(device, 0o600)
    os.makedirs(DEVICES, mode=0o755, exist_ok=True)
    os.symlink(device, os.path.join(DEVICES, "pty"))
    S.pty_port = free_port()

    def mapping(mid: str, name: str, path: str, port: int) -> dict:
        return {"id": mid, "name": name, "enabled": True, "kind": "net",
                "serial": {"port": path, "baudrate": 115200},
                "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                            "port": port}}
    added = [mapping(PTY_MAPPING, "update smoke pty", os.path.join(DEVICES, "pty"),
                     S.pty_port),
             mapping(GONE_MAPPING, "update smoke gone", os.path.join(DEVICES, "gone"),
                     free_port())]

    def do() -> None:
        path = os.path.join(DATA, "config.json")
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
        config["mappings"] = [m for m in config.get("mappings") or []
                              if m.get("id") not in (PTY_MAPPING, GONE_MAPPING)] + added
        with open(path + ".smoke", "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)
        os.replace(path + ".smoke", path)
    as_service(do)
    run("systemctl", "reload", SERVICE)
    wait(f"build A runs the mapping on {device}", lambda: listens(S.pty_port), 60)


def core_record(rid: str):
    """How ser2netweb recorded the update `rid` (update-state.json's "last"), else None."""
    try:
        data = json.loads(read(STATE_FILE))
    except (OSError, ValueError):
        return None
    last = data.get("last") if isinstance(data, dict) else None
    return last if isinstance(last, dict) and last.get("id") == rid else None


def recorded(request: dict, state: str) -> None:
    """With --result-by app: ser2netweb recorded how the update ended, and took its files
    away (the request, pending.json, result.json, outcome.json)."""
    if S.result_by != "app":
        return
    rid = request["id"]
    wait(f"ser2netweb records the update {rid} as {state}",
         lambda: (core_record(rid) or {}).get("state") == state, 60)
    names = (install.REQUEST_FILE, install.PENDING_FILE, install.RESULT_FILE,
             install.OUTCOME_FILE)
    wait("ser2netweb removes the update's files", lambda: not any(
        os.path.lexists(os.path.join(UPDATES, n)) for n in names), 30)
    say(f"   ser2netweb recorded it: {core_record(rid)}")


# ---- the stand-in's releases, and what the service account stages and asks ----
def a_release(version: str, binary: bytes) -> dict:
    """The files of a release whose Linux binary is `binary`: {name: bytes}, with the
    manifest and SHA256SUMS (the other installable files are small stand-ins)."""
    files, _manifest, _sums = release_files(version)
    files[ASSET] = binary
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files.items():
            write(os.path.join(tmp, name), data)
        manifest = dumps(build(tmp, version, "2026-12-20"))
    every = {**files, MANIFEST: manifest}
    sums = "".join(f"{sha(d)}  {n}\n" for n, d in sorted(every.items())).encode()
    return {**every, SUMS: sums}


def publish(version: str, binary: bytes, attest: bool = True) -> dict:
    """Put a release on the stand-in (the only one it has; attested unless said)."""
    every = a_release(version, binary)
    S.gh.releases.clear()
    S.gh.attestations.clear()
    files = {n: d for n, d in every.items() if n not in (MANIFEST, SUMS)}
    S.gh.publish(version, files=files, manifest=every[MANIFEST], sums=every[SUMS],
                 attest=attest)
    return every


def stage(version: str, every: dict, binary=None, link_to: str = "") -> dict:
    """Stage a release as ser2netweb does (its file, the manifest, SHA256SUMS, staged.json);
    `binary`: other bytes than the release's under the file's name; `link_to`: a link in
    its place. Returns the asset as a request names it (the release's)."""
    data = every[ASSET]
    asset = {"key": KEY, "name": ASSET, "sha256": sha(data), "size": len(data)}

    def do() -> None:
        shutil.rmtree(os.path.join(UPDATES, install.STAGED_DIR), ignore_errors=True)
        folder = install.staged_dir(DATA, version)
        os.makedirs(folder, mode=0o700)
        if link_to:
            os.symlink(link_to, os.path.join(folder, ASSET))
        else:
            write(os.path.join(folder, ASSET), data if binary is None else binary)
        for name in (MANIFEST, SUMS):
            if name in every:
                write(os.path.join(folder, name), every[name])
        install.write_json(os.path.join(folder, install.STAGED_FILE), {
            "format": 1, "version": version, "asset": asset,
            "source": {"kind": "github", "where": ""}, "state": "available",
            "verification": {"sums": "ok", "attestation": "ok"}, "approved_by": "",
            "staged_at": time.time()})
    as_service(do)
    return asset


def ask(version: str, asset: dict, ran=()) -> dict:
    """The hand-over, as ser2netweb makes it when an admin installs (install.hand_over:
    pending.json, naming the mappings `ran`, then request.json)."""
    back, out = os.pipe()   # (the request's id, from the account's process)

    def do() -> None:
        request = install.hand_over(DATA, {"version": version, "asset": asset},
                                    install.LINUX_SYSTEMD, "admin", running=S.a_version,
                                    snapshot={"mappings": list(ran)})
        os.write(out, request["id"].encode())
    try:
        as_service(do)
        os.close(out)
        rid = os.read(back, 64).decode()
    finally:
        os.close(back)
        try:
            os.close(out)
        except OSError:
            pass
    S.runs += 1
    return {"id": rid, "version": version}


def report(request: dict, problems: list) -> None:
    """result.json in the new version's place (--result-by test)."""
    as_service(lambda: install.write_json(
        install.file_path(DATA, install.RESULT_FILE),
        install.new_result(request["id"], request["version"], problems)))


def answered(request: dict):
    """What the updater answered to `request`, by its own lines in the journal (outcome.json
    says the same): {"state", "detail"}, or None while it has not."""
    head = f"update {request['version']} ({request['id']}): "
    run("journalctl", "--sync", check=False)
    log = run("journalctl", "-u", UPDATER, "--since", f"@{int(S.since)}", "-o", "cat",
              "--no-pager", check=False).stdout
    said = [line[len(head):] for line in log.splitlines() if line.startswith(head)]
    why = next((t.split(": ", 1)[1] for t in said if t.startswith("going back to ")), "")
    for text in said:
        if text.startswith("installed: "):
            return {"state": install.INSTALLED, "detail": text}
        if text.startswith("rolled back: "):
            return {"state": install.ROLLED_BACK, "detail": why}
        if text.startswith("refused, nothing changed: "):
            return {"state": install.FAILED, "detail": text.split(": ", 1)[1]}
    return None


def outcome(request: dict, seconds: float = 90.0, on_swap=None) -> dict:
    """Wait for the updater's answer to this request: outcome.json, or its lines in the
    journal where ser2netweb read outcome.json and took it away first. `on_swap` runs
    once the program file was replaced (the moment the new version would start)."""
    inode = os.stat(BIN).st_ino
    end = time.monotonic() + seconds
    journal_at = 0.0
    while time.monotonic() < end:
        out = install.read_json(OUTCOME)
        if out is not None and out.get("id") == request["id"]:
            return out
        if on_swap is not None and os.stat(BIN).st_ino != inode:
            on_swap()
            on_swap = None
        if time.monotonic() >= journal_at:
            journal_at = time.monotonic() + 1.0
            out = answered(request)
            if out is not None:
                return out
        time.sleep(0.05)
    fail(f"no answer to request {request['id']} within {seconds:.0f} s")
    return {}


def expect(out: dict, state: str, *words: str) -> None:
    if out.get("state") != state:
        fail(f"outcome.json says {out.get('state')!r}, not {state!r}: {out}")
    for word in words:
        if not re.search(word, out.get("detail", "")):
            fail(f"outcome.json's detail does not say {word!r}: {out.get('detail')!r}")
    say(f"   outcome {state}: {out.get('detail')}")


# ---- the machine's state ----
def program_names() -> list:
    return sorted(n for n in os.listdir(BIN_DIR)
                  if n.lstrip(".").startswith("ser2netweb") and n != ".ser2netweb.lock")


def baseline() -> None:
    """Remember the state a refused request must leave as it is."""
    wait("the service answers on /healthz", healthy)
    S.pids = {unit: prop(unit, "MainPID") for unit in (SERVICE, HELPER)}
    S.names = program_names()


def unchanged() -> None:
    """Nothing changed: the binary is build A, nothing new next to it, the service's and
    the helper's processes are the ones that ran, the request is gone, the path unit
    waits."""
    if sha(BIN) != S.a_sha:
        fail(f"{BIN} is not build A any more")
    if program_names() != S.names:
        fail(f"{BIN_DIR} holds {program_names()}, before {S.names}")
    for unit, pid in S.pids.items():
        if prop(unit, "MainPID") != pid or prop(unit, "ActiveState") != "active":
            fail(f"{unit} was restarted or stopped ({prop(unit, 'ActiveState')})")
    if os.path.lexists(REQUEST):
        fail("request.json is still there")
    if prop(WATCH, "ActiveState") != "active":
        fail(f"{WATCH} is {prop(WATCH, 'ActiveState')} ({prop(WATCH, 'Result')})")
    if not healthy():
        fail("the service does not answer on /healthz")


def mark() -> None:
    """From now on the updater's starts are counted (the journal's entries by the second:
    none before this is in the second it begins with)."""
    run("journalctl", "--sync", check=False)
    time.sleep(1.1)
    S.since, S.runs = float(int(time.time())), 0


def runs_binary(unit: str) -> bool:
    """Whether the unit is active and its main process runs the file that is BIN now."""
    try:
        return prop(unit, "ActiveState") == "active" and os.stat(
            f"/proc/{prop(unit, 'MainPID')}/exe").st_ino == os.stat(BIN).st_ino
    except OSError:
        return False


def updater_idle() -> None:
    wait(f"{UPDATER} ends", lambda: prop(UPDATER, "ActiveState") in ("inactive", "failed"),
         600)


def runs() -> None:
    """The path unit started the updater exactly once per request (no loop)."""
    updater_idle()
    time.sleep(3)
    updater_idle()
    run("journalctl", "--sync", check=False)
    log = run("journalctl", "-u", UPDATER, "--since", f"@{int(S.since)}", "-o", "cat",
              "--no-pager").stdout
    started = sum(1 for line in log.splitlines() if line.startswith("Starting "))
    if started != S.runs:
        fail(f"the updater was started {started} times for {S.runs} requests")
    if os.path.lexists(REQUEST):
        fail("request.json is still there")


def journal(unit: str, lines: int = 60) -> str:
    run("journalctl", "--sync", check=False)
    return run("journalctl", "-u", unit, "-n", str(lines), "-o", "cat", "--no-pager",
               check=False).stdout


def diagnostics() -> None:
    for unit in (UPDATER, WATCH, SERVICE):
        say(f"--- systemctl status {unit}")
        say(run("systemctl", "status", unit, "--no-pager", "-n", "0", check=False).stdout)
    say(f"--- journal of {UPDATER}")
    say(journal(UPDATER, 80))
    say(f"--- journal of {SERVICE}")
    say(journal(SERVICE, 25))
    say(f"--- {BIN_DIR}: {program_names()}")
    try:
        say(f"--- {UPDATES}: {sorted(os.listdir(UPDATES))}; outcome.json: "
            f"{install.read_json(OUTCOME)}")
    except OSError as e:
        say(f"--- {UPDATES}: {e}")


def trust(doc) -> None:
    """Root's trust file (None: none, GitHub is the real one). The stand-in's address is
    put in unless the file names GitHub's itself."""
    if os.path.lexists(TRUST):
        os.remove(TRUST)
    if doc is None:
        return
    doc = {"format": 1, "github": {"api": S.gh.url, "site": S.gh.url}, **doc}
    write(TRUST, (json.dumps(doc, indent=2) + "\n").encode(), 0o644)


def install_a(*options: str) -> str:
    """sudo sh ser2netweb-install.sh, from the release folder of build A."""
    return run("sh", os.path.join(S.release, "ser2netweb-install.sh"), "--listen", LISTEN,
               *options).stdout


def back_to_a() -> None:
    """After a failed part: build A installed again, the stand-in trusted, nothing left of
    an update."""
    try:
        run("systemctl", "reset-failed", UPDATER, WATCH, SERVICE, check=False)
        install_a()
        for name in program_names():
            if name != "ser2netweb":
                os.remove(os.path.join(BIN_DIR, name))
        trust({"sources": [{"kind": "github"}]})
        install.remove(REQUEST)
        run("systemctl", "restart", HELPER, check=False)
        baseline()
        mark()
    except Exception as e:   # (the next part says what is wrong then)
        say(f"   could not put build A back: {e}")


def part(title: str):
    def wrap(fn):
        def go() -> None:
            say(f"\n== {title}")
            try:
                fn()
            except Exception as e:
                S.failed.append(title)
                if not isinstance(e, Failure):
                    traceback.print_exc()
                say(f"FAIL: {title}: {e}")
                diagnostics()
                back_to_a()
            else:
                say(f"{title}  OK")
        return go
    return wrap


# ---- the parts ----
def fresh_machine() -> None:
    try:
        pwd.getpwnam(USER)
    except KeyError:
        pass
    else:
        fail(f"a {USER} user exists already: not a throwaway machine?")
    for path in (BIN, DATA, os.path.join(UNITS, SERVICE), TRUST):
        if os.path.lexists(path):
            fail(f"{path} exists already: not a throwaway machine?")


def setup(build_a: str, build_next: str) -> None:
    say("== 0. build A, installed by the script with the updater")
    fresh_machine()
    if not ARCH:
        fail(f"no release binary for {platform.machine()}")
    S.release = tempfile.mkdtemp(prefix="s2n_release_")
    os.chmod(S.release, 0o755)
    shutil.copy(build_a, os.path.join(S.release, ASSET))
    for name in ("ser2netweb-standalone.service", "ser2netweb-install.sh"):
        shutil.copy(os.path.join(REPO, "packaging", "systemd", name), S.release)
    names = [ASSET, "ser2netweb-standalone.service", "ser2netweb-install.sh"]
    write(os.path.join(S.release, "SHA256SUMS"), "".join(
        f"{sha(os.path.join(S.release, n))}  {n}\n" for n in names).encode(), 0o644)
    probe = os.path.join(S.release, "next")
    shutil.copy(build_next, probe)
    os.chmod(probe, 0o755)
    os.chmod(os.path.join(S.release, ASSET), 0o755)
    S.a_version = version_of(os.path.join(S.release, ASSET))
    S.next_version = version_of(probe)
    if S.next_version != newer_than(S.a_version):
        fail(f"the next build is {S.next_version}, build A {S.a_version}: build it with the "
             f"version {newer_than(S.a_version)}")
    S.next_bytes = read(probe)
    os.remove(probe)
    S.a_sha = sha(os.path.join(S.release, ASSET))
    say(f"build A is {S.a_version}, the next build {S.next_version}")

    os.makedirs(MIRROR, mode=0o755, exist_ok=True)
    out = install_a("--update-source", MIRROR)
    say(out.rstrip())
    wait("the service answers on /healthz", healthy)
    for unit in (WATCH, UPDATER):
        if read(os.path.join(UNITS, unit)) != read(os.path.join(REPO, "packaging", "systemd", unit)):
            fail(f"{UNITS}/{unit} is not packaging/systemd/{unit}")
    if run("systemctl", "is-enabled", WATCH, check=False).stdout.strip() != "enabled" \
            or prop(WATCH, "ActiveState") != "active":
        fail(f"{WATCH} is not enabled and waiting: {prop(WATCH, 'ActiveState')}")
    written = json.loads(read(TRUST))
    want = {"format": 1, "require_github_match": True,
            "sources": [{"kind": "github"}, {"kind": "folder", "path": MIRROR}]}
    if written != want or os.stat(TRUST).st_uid != os.geteuid() \
            or os.stat(TRUST).st_mode & 0o777 != 0o644:
        fail(f"{TRUST} as --update-source wrote it: {written}")
    say((run("systemd-analyze", "security", "--no-pager", UPDATER,
             check=False).stdout.strip().splitlines() or [""])[-1])

    # the account ser2netweb sees what root's updater accepts, and that it is there
    installed = system()

    def seen() -> None:
        sources = linux.trusted_sources(installed)
        assert sources == want["sources"], sources
        available = linux.SystemdInstaller(system=installed).available()
        assert available == (True, ""), available
    as_service(seen)

    # the helper unit, which runs the same binary as root
    shutil.copy(os.path.join(REPO, "packaging", "systemd", "ser2netweb-helper-standalone.service"),
                os.path.join(UNITS, HELPER))
    run("systemctl", "daemon-reload")
    run("systemctl", "start", HELPER)
    wait("the helper runs", lambda: prop(HELPER, "ActiveState") == "active", 60)
    mappings()

    # from here on GitHub is the stand-in: only root's file can say so
    trust({"sources": [{"kind": "github"}]})
    baseline()
    mark()
    # started with nothing to do: it does nothing, and that is no failure
    run("systemctl", "start", UPDATER)
    S.runs += 1
    unchanged()
    said = [line for line in journal(UPDATER, 10).splitlines() if line.startswith("update")]
    if said or prop(UPDATER, "Result") != "success":
        fail(f"with nothing to do the updater said {said}, and ended as "
             f"{prop(UPDATER, 'Result')}")
    say("the script installed and enabled the updater; --update-source wrote root's trust "
        "file; the account ser2netweb sees it as available; nothing to do: nothing done  OK")


@part("1a. the installed version and an older one: refused, GitHub not asked")
def not_newer() -> None:
    asked = len(S.gh.requests)
    for version in (S.a_version, "1.0.0"):
        every = a_release(version, b"any file: the version decides")
        request = ask(version, stage(version, every))
        expect(outcome(request), "failed",
               f"{re.escape(version)} is not newer than the installed")
        unchanged()
        # root wrote it for the account ser2netweb: its owner, 0600 (a refusal's answer
        # stays: nothing was restarted to read it)
        wait("outcome.json", lambda: (install.read_json(OUTCOME) or {}).get(
            "id") == request["id"], 30)
        o = os.stat(OUTCOME)
        if (o.st_uid, o.st_gid, o.st_mode & 0o777) != (*service_account(), 0o600):
            fail(f"outcome.json: owner {o.st_uid}:{o.st_gid}, mode {o.st_mode & 0o777:o}")
    if len(S.gh.requests) != asked:
        fail(f"GitHub was asked: {S.gh.requests[asked:]}")
    runs()


@part("1b. a release only the data folder knows: refused")
def only_staged() -> None:
    every = a_release("9.9.9", S.next_bytes)   # (a manifest, checksums and a staged.json
    expect(outcome(ask("9.9.9", stage("9.9.9", every))), "failed",   # that say "verified")
           r"GitHub has no release v9\.9\.9")
    unchanged()
    runs()


@part("1c. a source root does not list: refused")
def not_listed() -> None:
    every = publish(S.next_version, S.next_bytes)
    asked = len(S.gh.requests)
    trust({"sources": [{"kind": "folder", "path": MIRROR}]})
    try:
        expect(outcome(ask(S.next_version, stage(S.next_version, every))), "failed",
               "no source root's updater trusts has a verified release",
               re.escape(MIRROR))
    finally:
        trust({"sources": [{"kind": "github"}]})
    unchanged()
    if len(S.gh.requests) != asked:
        fail(f"GitHub, which the trust file did not list, was asked: {S.gh.requests[asked:]}")
    runs()


@part("1d. a release GitHub does not attest: refused")
def not_attested() -> None:
    every = publish(S.next_version, S.next_bytes, attest=False)
    expect(outcome(ask(S.next_version, stage(S.next_version, every))), "failed",
           "no attestation that .github/workflows/release.yml built")
    unchanged()
    runs()


@part("1e. a staged file changed after it was verified, a link in its place: refused")
def tampered() -> None:
    every = publish(S.next_version, S.next_bytes)
    changed = bytearray(S.next_bytes)
    changed[len(changed) // 2] ^= 0x01
    expect(outcome(ask(S.next_version, stage(S.next_version, every, binary=bytes(changed)))),
           "failed", "the staged file's SHA-256 is")
    unchanged()
    genuine = os.path.join(MIRROR, "genuine")
    write(genuine, S.next_bytes, 0o644)
    try:
        expect(outcome(ask(S.next_version, stage(S.next_version, every, link_to=genuine))),
               "failed", "can't be used")
    finally:
        os.remove(genuine)
    unchanged()
    runs()


@part("2. the new version reports problems: rolled back")
def reports_problems() -> None:
    every = publish(S.next_version, S.next_bytes)
    # (pending.json says the mapping whose device is gone ran before: the new version's
    # check waits SELF_CHECK_S for it, then reports it)
    request = ask(S.next_version, stage(S.next_version, every), ran=[GONE_MAPPING])
    if S.result_by == "test":
        out = outcome(request, install.HEALTH_TIMEOUT_S + 240,
                      on_swap=lambda: report(request, ["mapping m1 does not run"]))
        expect(out, "rolled-back", "the new version reports problems: ")
    else:
        out = outcome(request, install.HEALTH_TIMEOUT_S + 240)
        expect(out, "rolled-back", "the new version reports problems: the mapping "
                                   "'update smoke gone' does not run")
    rolled_back(request)


def rolled_back(request: dict) -> None:
    """Build A is the binary again and runs; nothing of the update is left next to it;
    build A recorded the rollback."""
    runs()
    wait("build A answers again", healthy)
    if sha(BIN) != S.a_sha or program_names() != S.names:
        fail(f"{BIN} is not build A again, or something is left: {program_names()}")
    if prop(SERVICE, "MainPID") == S.pids[SERVICE] or not runs_binary(SERVICE):
        fail(f"{SERVICE} does not run build A again ({prop(SERVICE, 'ActiveState')})")
    log = journal(UPDATER, 30)
    if "going back to" not in log or "rolled back:" not in log:
        fail(f"the journal does not say the rollback:\n{log}")
    # ... and the helper, which was restarted with the new binary, runs build A again
    wait("the helper runs build A again", lambda: runs_binary(HELPER), 60)
    wait("build A runs the mapping on the pseudo-terminal again",
         lambda: listens(S.pty_port), 60)
    recorded(request, install.ROLLED_BACK)
    baseline()


@part("3. a next version that does not start: rolled back after the wait")
def does_not_start() -> None:
    every = publish(S.next_version, BROKEN)
    request = ask(S.next_version, stage(S.next_version, every))
    started = time.monotonic()
    out = outcome(request, install.HEALTH_TIMEOUT_S + 240)
    expect(out, "rolled-back",
           rf"did not report within {install.HEALTH_TIMEOUT_S:.0f} s", "no result.json")
    waited = time.monotonic() - started
    if waited < install.HEALTH_TIMEOUT_S:
        fail(f"rolled back after {waited:.0f} s, before the {install.HEALTH_TIMEOUT_S:.0f} s")
    rolled_back(request)


@part("4. the next version: installed, the service and the helper run it; back by hand")
def installs() -> None:
    every = publish(S.next_version, S.next_bytes)
    # (the new version's check waits until the mapping on the pseudo-terminal runs again)
    request = ask(S.next_version, stage(S.next_version, every), ran=[PTY_MAPPING])
    on_swap = (lambda: report(request, [])) if S.result_by == "test" else None
    expect(outcome(request, install.HEALTH_TIMEOUT_S + 240, on_swap=on_swap), "installed",
           re.escape(S.next_version))
    runs()
    if sha(BIN) != sha(S.next_bytes) or version_of(BIN) != S.next_version:
        fail(f"{BIN} is not the next build")
    st = os.stat(BIN)
    if (st.st_uid, st.st_gid, st.st_mode & 0o7777) != (os.geteuid(), os.getegid(), 0o755):
        fail(f"{BIN}: owner {st.st_uid}:{st.st_gid}, mode {st.st_mode & 0o7777:o}")
    if sha(BIN + ".previous") != S.a_sha:
        fail(f"{BIN}.previous is not build A")
    if program_names() != ["ser2netweb", "ser2netweb.previous"]:
        fail(f"{BIN_DIR} holds {program_names()}")
    wait("the next version answers on /healthz", healthy)
    for unit in (SERVICE, HELPER):
        if prop(unit, "MainPID") == S.pids[unit] or not runs_binary(unit):
            fail(f"{unit} does not run the next build ({prop(unit, 'ActiveState')})")
    wait("the next version runs the mapping on the pseudo-terminal", lambda: listens(
        S.pty_port), 60)
    recorded(request, install.INSTALLED)
    log = journal(UPDATER, 30)
    for step in ("GitHub has", "the staged file is the release's", "kept as", "restarted",
                 "installed:"):
        if f"update {S.next_version} ({request['id']}): " not in log or step not in log:
            fail(f"the journal does not say {step!r} with the version and the request:\n{log}")
    say(f"   {S.next_version} is installed and runs; {S.a_version} is {BIN}.previous")

    # back by hand, as docs/user-guide/updates.md says
    run("install", "-m", "0755", BIN + ".previous", BIN)
    run("systemctl", "restart", SERVICE)
    run("systemctl", "try-restart", HELPER)
    wait("build A answers again", healthy)
    if version_of(BIN) != S.a_version or sha(BIN) != S.a_sha:
        fail("the binary before is not back")
    baseline()
    say(f"   back by hand: {S.a_version} runs again")


@part("4c. the updater killed after the swap: started again for its note, it finishes")
def killed_after_the_swap() -> None:
    if S.result_by != "app":
        say("SKIP: --result-by test (the new version's own check is asked for again)")
        return
    note = os.path.join(BIN_DIR, ".ser2netweb.update")
    every = publish(S.next_version, S.next_bytes)
    inode = os.stat(BIN).st_ino
    request = ask(S.next_version, stage(S.next_version, every), ran=[PTY_MAPPING])
    end = time.monotonic() + 180
    while os.stat(BIN).st_ino == inode:
        if time.monotonic() > end:
            fail("the updater did not put the next build in place within 180 s")
        time.sleep(0.02)
    if prop(UPDATER, "ActiveState") != "activating" or not os.path.lexists(note):
        fail(f"the updater ended before it could be killed ({prop(UPDATER, 'ActiveState')})")
    run("systemctl", "kill", "--signal=SIGKILL", UPDATER)
    say("   the updater was killed (SIGKILL) once the next build was in place")
    S.runs += 1   # (ser2netweb-update.path starts it again for its note)
    expect(outcome(request, 2 * install.HEALTH_TIMEOUT_S + 240), "installed",
           re.escape(S.next_version))
    runs()
    if prop(UPDATER, "Result") != "success":
        fail(f"the run that finished it ended as {prop(UPDATER, 'Result')}")
    if os.path.lexists(note):
        fail(f"{note} is still there")
    if sha(BIN) != sha(S.next_bytes) or sha(BIN + ".previous") != S.a_sha:
        fail(f"{BIN} is not the next build, or {BIN}.previous not build A")
    if program_names() != ["ser2netweb", "ser2netweb.previous"]:
        fail(f"{BIN_DIR} holds {program_names()}")
    wait("the next version answers on /healthz", healthy)
    wait("the service runs the next build", lambda: runs_binary(SERVICE), 60)
    wait("the next version runs the mapping on the pseudo-terminal", lambda: listens(
        S.pty_port), 60)
    recorded(request, install.INSTALLED)
    log = journal(UPDATER, 60)
    if f"update {S.next_version} ({request['id']}): this update did not end" not in log:
        fail(f"the journal does not say that the next run finished the update:\n{log}")
    say(f"   the next run finished it: {S.next_version} is installed and runs")
    # back to build A by hand, as in part 4
    run("install", "-m", "0755", BIN + ".previous", BIN)
    run("systemctl", "restart", SERVICE)
    run("systemctl", "try-restart", HELPER)
    wait("build A answers again", healthy)
    baseline()


def api(method: str, path: str, body=None):
    """A REST API call with the admin token: (HTTP status, the JSON answer)."""
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://{LISTEN}/api/v1{path}", data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError:
        return None, {}
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {"raw": raw[:300].decode("utf-8", "replace")}


def status() -> dict:
    st, out = api("GET", "/updates")
    return out if st == 200 else {}


def edit_config(updates: dict, reload: bool = True, forget: bool = False) -> None:
    """config.json's updates, an admin account (the REST API answers 503 until there is
    one: a password nobody knows) and the admin API token, as the account ser2netweb
    writes it; the service reads it again (`reload`: else at its next start). `forget`:
    the versions whose installation failed are taken out of update-state.json too (the
    service is restarted after it)."""
    def do() -> None:
        path = os.path.join(DATA, "config.json")
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
        config["updates"] = updates
        if forget:   # (the versions the parts before failed with: never again by itself)
            path_state = os.path.join(DATA, "update-state.json")
            try:
                with open(path_state, encoding="utf-8") as fh:
                    kept = json.load(fh)
            except (OSError, ValueError):
                kept = None
            if isinstance(kept, dict) and kept.pop("failed", None) is not None:
                with open(path_state + ".smoke", "w", encoding="utf-8") as fh:
                    json.dump(kept, fh)
                os.replace(path_state + ".smoke", path_state)
        if not config.get("users"):
            config["users"] = [{"username": "admin", "role": "admin", "pwd_version": 1,
                                "password_hash": f"scrypt:16384:8:5${os.urandom(16).hex()}"
                                                 f"${os.urandom(32).hex()}"}]
        config["api_tokens"] = [{"id": "00000000000000a1", "name": "update-smoke",
                                 "role": "admin", "created": 1700000000, "expires": 0,
                                 "sha256": hashlib.sha256(TOKEN.encode()).hexdigest()}]
        with open(path + ".smoke", "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)
        os.replace(path + ".smoke", path)
    as_service(do)
    if reload:
        run("systemctl", "reload", SERVICE)
        wait("the service reads config.json again",
             lambda: status().get("mode") == updates["mode"], 60)


def shim(on: bool) -> None:
    """The service asks the stand-in for GitHub (on), or GitHub (off); it is restarted."""
    if on:
        os.makedirs(SHIM_DIR, mode=0o755, exist_ok=True)
        write(os.path.join(SHIM_DIR, "uvicorn.py"),
              SHIM.replace("@GITHUB@", S.gh.url).encode(), 0o644)
        os.makedirs(os.path.dirname(DROP_IN), mode=0o755, exist_ok=True)
        write(DROP_IN, f"[Service]\nEnvironment=SER2NETWEB_LIB_OVERRIDE={SHIM_DIR}\n".encode(),
              0o644)
    else:
        shutil.rmtree(SHIM_DIR, ignore_errors=True)
        shutil.rmtree(os.path.dirname(DROP_IN), ignore_errors=True)
    run("systemctl", "daemon-reload")
    run("systemctl", "restart", SERVICE)
    wait("the service answers on /healthz", healthy)


def checked(version: str) -> None:
    """Check now (POST /api/v1/updates) until the check finds `version` (a check now is
    asked of the sources at most once a minute)."""
    def found() -> bool:
        st, out = api("POST", "/updates")
        return st == 200 and out.get("checked") is True and \
            (out.get("latest") or {}).get("version") == version
    wait(f"a check now finds {version}", found, 150)


def last_recorded(version: str, state: str):
    """update-state.json's "last" when it is `version` in `state`."""
    try:
        last = json.loads(read(STATE_FILE)).get("last") or {}
    except (OSError, ValueError, AttributeError):
        return None
    return last if last.get("to") == version and last.get("state") == state else None


def audited(action: str, user: str) -> list:
    """The audit log's records of `action` by `user` (tab-separated: time, IP, action,
    detail, user)."""
    try:
        text = read(os.path.join(DATA, "audit.log")).decode("utf-8", "replace")
    except OSError:
        return []
    return [f for f in (line.split("\t") for line in text.splitlines())
            if len(f) >= 5 and f[2] == action and f[4] == user]


@part("4b. the mode auto: a minor release waits for an approval; a patch installs by itself")
def automatic() -> None:
    if S.result_by != "app":
        say("SKIP: --result-by test (the mode auto is ser2netweb's own)")
        return
    major, minor_n, _patch = (int(n) for n in S.a_version.split("."))
    minor = f"{major}.{minor_n + 1}.0"
    try:
        auto_mode = {"mode": "auto", "sources": [{"kind": "github"}],
                     "window": {"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                                "start": "00:00", "length_min": 1440}}
        edit_config(auto_mode, reload=False, forget=True)   # (read at the start)
        shim(True)
        wait("the service runs in the mode auto", lambda: status().get("mode") == "auto", 60)
        baseline()
        mark()
        # a minor release: downloaded, and it waits for an admin's approval
        every = publish(minor, b"#!/bin/sh\n# a minor release root's updater refuses\nexit 3\n")
        checked(minor)
        wait(f"{minor} is downloaded and waits for an approval", lambda: (
            (status().get("install") or {}).get("auto") or {}).get("state") ==
            "approval-needed" and ((status().get("install") or {}).get("staged") or {}).get(
            "version") == minor, 120)
        time.sleep(10)
        auto = status()["install"]["auto"]
        if auto["state"] != "approval-needed" or auto["reasons"] != ["minor"]:
            fail(f"a minor release, before the approval: {auto}")
        unchanged()
        say(f"   {minor}: approval-needed ({auto['why']}); nothing was handed over")
        # approved: handed over by itself; root's updater verifies for itself and refuses
        # it (GitHub no longer attests its binary), and ser2netweb records that
        S.gh.attestations.pop(sha(every[ASSET]), None)
        st, out = api("POST", "/updates/approve", {"version": minor})
        approved = ((out.get("install") or {}).get("auto") or {}).get("approved") or {}
        if st != 200 or approved.get("by") != "api-token:update-smoke":
            fail(f"POST /api/v1/updates/approve: {st} {out}")
        S.runs += 1
        wait(f"ser2netweb records root's refusal of {minor}",
             lambda: last_recorded(minor, install.FAILED), 180)
        detail = last_recorded(minor, install.FAILED)["detail"]
        if "no attestation" not in detail:
            fail(f"root's updater refused {minor} for another reason: {detail}")
        if not audited("update_install", "auto (approved by api-token:update-smoke)"):
            fail("the audit log has no update_install by the approved automatic install")
        wait("the mode auto leaves it to an admin now", lambda: (
            (status().get("install") or {}).get("auto") or {}).get("state") == "manual", 60)
        unchanged()
        runs()
        say(f"   approved, it was handed over by itself and root's updater refused it: "
            f"{detail}")
        # the next build, a patch release: installed by itself (no install call)
        publish(S.next_version, S.next_bytes)
        mark()
        checked(S.next_version)
        S.runs += 1
        wait(f"{S.next_version} is installed by itself",
             lambda: last_recorded(S.next_version, install.INSTALLED),
             install.HEALTH_TIMEOUT_S + 240)
        runs()
        if sha(BIN) != sha(S.next_bytes) or version_of(BIN) != S.next_version:
            fail(f"{BIN} is not the next build")
        wait("the next version answers on /healthz", healthy)
        wait("the service runs the next build", lambda: runs_binary(SERVICE), 60)
        if not audited("update_install", "auto"):
            fail("the audit log has no update_install by auto")
        wait("ser2netweb reports it", lambda: status().get("current") == S.next_version and (
            (status().get("install") or {}).get("last") or {}).get("state") ==
            install.INSTALLED, 60)
        say(f"   {S.next_version} was installed by itself, as 'auto'")
    except Exception:
        say(f"   the update status: {json.dumps(status(), indent=1)[:4000]}")
        run("journalctl", "--sync", check=False)
        said = run("journalctl", "-u", SERVICE, "--since", f"@{int(S.since) - 300}", "-o",
                   "cat", "--no-pager", check=False).stdout
        say("   the service's update lines:\n" + "\n".join(
            line for line in said.splitlines() if "updates" in line or "WARNING" in line))
        raise
    finally:
        try:
            edit_config({"mode": "off"})
        except Exception as e:
            say(f"   the mode could not be set off again: {e}")
        shim(False)
        if sha(BIN) != S.a_sha and os.path.exists(BIN + ".previous"):
            run("install", "-m", "0755", BIN + ".previous", BIN)
            run("systemctl", "restart", SERVICE)
            run("systemctl", "try-restart", HELPER)
            wait("build A answers again", healthy)
        baseline()


@part("5. the real GitHub, from inside the unit's sandbox (DNS, CA certificates, HTTPS)")
def real_github() -> None:
    if not S.real_github:
        say("SKIP: --no-real-github")
        return
    trust(None)   # no trust file: GitHub only, and the real one
    try:
        every = a_release("99.0.0", b"a release GitHub does not have")
        out = outcome(ask("99.0.0", stage("99.0.0", every)), 180)
    finally:
        trust({"sources": [{"kind": "github"}]})
    # GitHub's own answer: no such release (or its limit of requests from this address)
    expect(out, "failed", r"GitHub has no release v99\.0\.0|GitHub's API could not be asked "
                          r"for v99\.0\.0 \(HTTP \d+\)")
    unchanged()
    runs()


def teardown() -> None:
    say("\n== 6. --no-self-update removes the updater, --uninstall what it kept")
    out = install_a("--no-self-update")
    if os.path.exists(os.path.join(UNITS, WATCH)) or os.path.exists(os.path.join(UNITS, UPDATER)) \
            or prop(WATCH, "ActiveState") == "active" or "removed the updater" not in out:
        fail(f"--no-self-update left the updater: {out}")
    wait("the service answers on /healthz", healthy)
    write(os.path.join(BIN_DIR, ".ser2netweb.new"), b"left by an interrupted update")
    out = run("sh", os.path.join(S.release, "ser2netweb-install.sh"), "--uninstall").stdout
    left = [n for n in os.listdir(BIN_DIR) if "ser2netweb" in n]
    if left or "update-trust.json as well" not in out:
        fail(f"--uninstall left {left}: {out}")
    say("--no-self-update: the units are gone; --uninstall: nothing of ser2netweb's is left "
        "next to the binary, the trust file is kept and said  OK")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("build_a", nargs="?", help="the binary to install first")
    ap.add_argument("build_next", nargs="?", help="the same tree's binary, one patch later")
    ap.add_argument("--result-by", choices=("app", "test"), default="app",
                    help="who writes result.json: the new version itself (its check of "
                         "itself), or this test")
    ap.add_argument("--no-real-github", action="store_true",
                    help="leave out the one request to the real GitHub (part 5)")
    ap.add_argument("--next-version", action="store_true",
                    help="print the version the next build must have, and exit")
    args = ap.parse_args()
    if args.next_version:
        print(newer_than(__version__))
        return 0
    if not args.build_a or not args.build_next:
        ap.error("give build A and the next build")
    if os.geteuid() != 0:
        ap.error("run it as root (sudo), on a throwaway machine")
    S.result_by, S.real_github = args.result_by, not args.no_real_github
    with FakeGitHub() as S.gh:
        try:
            setup(args.build_a, args.build_next)
        except Exception as e:
            if not isinstance(e, Failure):
                traceback.print_exc()
            say(f"FAIL: the installation: {e}")
            diagnostics()
            return 1
        for go in (not_newer, only_staged, not_listed, not_attested, tampered,
                   reports_problems, does_not_start, installs, killed_after_the_swap,
                   automatic, real_github):
            go()
        try:
            teardown()
        except Exception as e:
            S.failed.append("6. --no-self-update, --uninstall")
            say(f"FAIL: {e}")
    if S.failed:
        say("\nFAILED:\n  " + "\n  ".join(S.failed))
        return 1
    say("\nPASS: the updater of the Linux binary under systemd")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
