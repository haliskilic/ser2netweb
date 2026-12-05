#!/usr/bin/env python3
"""A fleet rollout for real (CI job "self-update under systemd (binary)", standalone.yml,
after tests/update_smoke.py): it needs root and systemd as PID 1, and it installs a user,
units, /usr/local/bin/ser2netweb and /var/lib/ser2netweb: run it only on a throwaway
machine.

    sudo python3 tests/update_rollout_smoke.py <build A> <next build>

Two nodes of one LAN cluster on 127.0.0.1 (no discovery, no broadcast): build A installed
with systemd/ser2netweb-install.sh (the node, under systemd with root's updater), and build
A run by hand with a data folder of its own (the coordinator, its manual peer the node).
GitHub is the stand-in of tests/_fake_github.py: root's trust file names it for the
updater, and the node's own update check is pointed at it from inside the binary by a
module that SER2NETWEB_LIB_OVERRIDE puts first on its path (a drop-in of the service; the
coordinator has none):

 1. the node (updates.allow_peer_install on) checks and finds the patch "next"; an admin
    token of the coordinator starts a rollout of it to the node
    (POST /api/v1/updates/rollout); the coordinator asks the node, signed; the node
    downloads it, hands it over, root's updater installs it, the node restarts with "next"
    and checks itself; the coordinator sees it and the rollout ends done, the node
    installed;
 2. with allow_peer_install off: a rollout to the node is refused (409 not_eligible, the
    reason named), and the node itself refuses the install request (400 not-allowed);
    nothing is installed.

The node's UpdateChecker.peer_install comes with the phase 3 "auto" lane; on a tree that
has only its skeleton (it raises "not implemented"), the module that points the check at
the stand-in also stands in for it (and for summary()'s peer_install), with the same
rules as far as this test goes, and says so in the output.
"""
import argparse
import hashlib
import inspect
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import update_smoke as us  # (its helpers: the machine, the stand-in's releases)
from _fake_github import FakeGitHub, newer_than
from _server import free_port

from ser2netweb.engine.cluster import (AUTH_HEADER, canonical_target,
                                       format_auth, request_mac)
from ser2netweb.updates import rollout, service

NODE = "http://" + us.LISTEN
SHIM = "/run/update-rollout-smoke/shim"
DROPIN = os.path.join(us.UNITS, us.SERVICE + ".d", "rollout-smoke.conf")
KEY = "rollout-smoke-cluster-key-" + secrets.token_hex(8)
TOKEN = "s2n_rollout_smoke_" + secrets.token_hex(16)
NODE_ID, COORD_ID = "a0b1c2d3e4f50001", "a0b1c2d3e4f50002"
PASSWORD = "rollout-smoke-" + secrets.token_hex(8)

# Test code inside the node's binary: put first on its path under the name of a module the
# server imports when it starts (as tests/test_update_windows.py does), it hands over to
# the real module, then points the update check at the stand-in for GitHub (in the service
# only: root's updater reads root's trust file) and, on a tree without the real
# peer_install, stands in for it.
SHIM_CODE = r'''
import importlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]
sys.modules.pop(__name__, None)
importlib.invalidate_caches()
sys.modules[__name__] = importlib.import_module(__name__)   # the real module, in this one's place


def _setup():
    with open(os.path.join(_HERE, "smoke.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    from ser2netweb.updates import service

    init = service.UpdateChecker.__init__

    def with_github(self, state):
        init(self, state)
        self.api = self.site = cfg["github"]
    service.UpdateChecker.__init__ = with_github
    said = "GitHub is " + cfg["github"]
    if cfg.get("stand_in"):
        _stand_in(service)
        said += "; peer_install and summary()'s peer_install stand in for the auto lane's"
    print("rollout smoke shim: " + said, file=sys.stderr, flush=True)


def _stand_in(service):
    InstallRefused = service.InstallRefused

    def offers(self):
        o = self.offered()
        latest = ((o or {}).get("latest") or {}).get("version")
        return latest if o is not None and o.get("state") == "available" else None

    async def peer_install(self, version, *, actor, node, rollout, force, ip):
        s = self.settings
        if not s.allow_peer_install:
            raise InstallRefused("not-allowed", "updates.allow_peer_install is off on this node")
        if not s.active:
            raise InstallRefused("off", "updates are off on this node")
        if offers(self) != version:
            await self.check()
        if offers(self) != version:
            raise InstallRefused("not-found", f"this node's check does not offer {version}")
        await self.refresh(force=True)
        ok, why = self._available
        if not ok or not self.installer.restarts:
            raise InstallRefused("not-installable", why or "this installation does not restart")
        return await self.install(version, by=f"{actor}@{node} (rollout {rollout})",
                                  force=force, ip=ip)

    summary = service.UpdateChecker.summary

    def with_peer_install(self):
        out = summary(self)
        if out.get("state") != "off":
            out["peer_install"] = bool(self.settings.allow_peer_install and self._available[0]
                                       and self.installer.restarts)
        return out
    service.UpdateChecker.peer_install = peer_install
    service.UpdateChecker.summary = with_peer_install


_setup()
'''


class Coordinator:
    """Build A run by hand as the second node (its own data folder, port and log)."""
    proc: subprocess.Popen
    folder = ""
    port = 0
    log = ""


C = Coordinator()


def say(text: str) -> None:
    print(text, flush=True)


def fail(text: str) -> None:
    raise us.Failure(text)


def stub() -> bool:
    """Whether this tree's peer_install is still the phase 3 skeleton's."""
    return '"not implemented"' in inspect.getsource(service.UpdateChecker.peer_install)


def password_hash(password: str) -> str:
    """A local account's hash as ser2netweb.web.auth.hash_password makes it (scrypt; that
    module needs the web packages, which this script runs without)."""
    n, r, p, salt = 2 ** 14, 8, 5, os.urandom(16)
    dk = hashlib.scrypt(unicodedata.normalize("NFKC", password).encode(), salt=salt, n=n, r=r,
                        p=p, dklen=32, maxmem=128 * r * (n + p + 2) + 1024 * 1024)
    return f"scrypt:{n}:{r}:{p}${salt.hex()}${dk.hex()}"


def accounts() -> dict:
    return {"users": [{"username": "admin", "password_hash": password_hash(PASSWORD),
                       "role": "admin", "pwd_version": 1}],
            "api_tokens": [{"id": "00000000000000a1", "name": "rollout-smoke", "role": "admin",
                            "sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
                            "created": int(time.time()), "expires": 0}]}


def api(base: str, method: str, path: str, body=None) -> tuple:
    """(status, JSON) of a REST API call with the admin token."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + "/api/v1" + path, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", **({"Content-Type": "application/json"}
                                                if data is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def signed_post(path: str, fields: dict) -> tuple:
    """A cluster node's signed request to the node: (status, JSON)."""
    body = urllib.parse.urlencode(fields).encode()
    ts, nonce = f"{time.time():.3f}", secrets.token_hex(16)
    sig = request_mac(KEY, "POST", canonical_target(path, ""), body, COORD_ID, NODE_ID, ts,
                      nonce)
    req = urllib.request.Request(NODE + path, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        AUTH_HEADER: format_auth({"from": COORD_ID, "to": NODE_ID, "ts": ts, "nonce": nonce,
                                  "sig": sig})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def node_config(allow: bool) -> None:
    """The node's config.json (as the account ser2netweb): the cluster, an admin and its
    token, the mode download, allow_peer_install; then a restart."""
    def do() -> None:
        path = os.path.join(us.DATA, "config.json")
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
        config.update(accounts())
        config["instance_id"] = NODE_ID
        config["admin_ui"] = {**config.get("admin_ui", {}), "node_name": "rollout-node"}
        config["cluster"] = {"enabled": True, "key": KEY, "discovery": False, "peers": []}
        config["updates"] = {"mode": "download", "sources": [{"kind": "github"}],
                             "allow_peer_install": allow}
        with open(path + ".smoke", "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)
        os.replace(path + ".smoke", path)
    us.as_service(do)
    us.run("systemctl", "restart", us.SERVICE)
    us.wait("the node answers on /healthz", us.healthy)


def node_finds(version: str) -> None:
    """The node's "Check now" finds `version` (on the stand-in for GitHub)."""
    def found() -> bool:
        st, out = api(NODE, "POST", "/updates", {})
        latest = (out.get("latest") or {}).get("version")
        if st == 200 and latest == version and out.get("state") == "available":
            return True
        found.last = (st, out)
        return False
    found.last = None
    try:
        us.wait(f"the node's update check finds {version}", found, 150)
    except us.Failure:
        fail(f"the node's check did not find {version} on the stand-in (is the module of "
             f"{SHIM} loaded?): {found.last}")


def start_coordinator() -> None:
    C.folder = tempfile.mkdtemp(prefix="s2n_rollout_coord_")
    os.chmod(C.folder, 0o700)
    binary = os.path.join(C.folder, "ser2netweb")
    shutil.copy(os.path.join(us.S.release, us.ASSET), binary)
    os.chmod(binary, 0o755)
    data = os.path.join(C.folder, "data")
    os.makedirs(data, mode=0o700)
    C.port = free_port()
    with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({**accounts(), "instance_id": COORD_ID,
                   "admin_ui": {"bind_ip": "127.0.0.1", "port": C.port,
                                "node_name": "rollout-coordinator"},
                   "cluster": {"enabled": True, "key": KEY, "discovery": False,
                               "peers": [us.LISTEN]},
                   "updates": {"mode": "off"}}, fh)
    C.log = os.path.join(C.folder, "coordinator.log")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SER2NETWEB_", "SER2NET_"))}
    with open(C.log, "wb") as out:
        C.proc = subprocess.Popen([binary, "--data-dir", data], stdout=out,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                  start_new_session=True)

    def up() -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{C.port}/healthz", timeout=3) as r:
                return b"ok" in r.read()
        except OSError:
            return C.proc.poll() is not None and fail(f"the coordinator ended: {tail(C.log)}")
    us.wait("the coordinator answers on /healthz", up, 120)


def tail(path: str, n: int = 4000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()[-n:]
    except OSError as e:
        return str(e)


def coordinator() -> str:
    return f"http://127.0.0.1:{C.port}"


def diagnostics() -> None:
    us.diagnostics()   # (the units' state and journals, the program's and updates' folders)
    if C.log:
        say("--- the coordinator's output")
        say(tail(C.log))
    if C.port:
        try:
            say(f"--- the rollout: {api(coordinator(), 'GET', '/updates/rollout')}")
        except OSError as e:
            say(f"--- the rollout: {e}")


def part(title: str):
    """A part of the test: a failure is said with the diagnostics, and the next part runs."""
    def wrap(fn):
        def go() -> None:
            say(f"\n== {title}")
            try:
                fn()
            except Exception as e:
                us.S.failed.append(title)
                if not isinstance(e, us.Failure):
                    traceback.print_exc()
                say(f"FAIL: {title}: {e}")
                diagnostics()
            else:
                say(f"{title}  OK")
        return go
    return wrap


# ---- the parts ----
def setup(build_a: str, build_next: str) -> None:
    say("== 0. build A as the node (script, updater, the stand-in for GitHub) and as the "
        "coordinator")
    if os.path.lexists(us.BIN):
        fail(f"{us.BIN} exists: tests/update_smoke.py leaves none (--uninstall); not a "
             "throwaway machine?")
    if not us.ARCH:
        fail("no release binary for this machine")
    if os.path.isdir(us.DATA):   # (tests/update_smoke.py's: kept aside, not removed)
        aside = us.DATA + ".before-rollout-smoke"
        shutil.rmtree(aside, ignore_errors=True)
        os.rename(us.DATA, aside)
    us.S.release = tempfile.mkdtemp(prefix="s2n_release_")
    os.chmod(us.S.release, 0o755)
    shutil.copy(build_a, os.path.join(us.S.release, us.ASSET))
    os.chmod(os.path.join(us.S.release, us.ASSET), 0o755)
    for name in ("ser2netweb-standalone.service", "ser2netweb-install.sh"):
        shutil.copy(os.path.join(us.REPO, "systemd", name), us.S.release)
    names = [us.ASSET, "ser2netweb-standalone.service", "ser2netweb-install.sh"]
    us.write(os.path.join(us.S.release, "SHA256SUMS"), "".join(
        f"{us.sha(os.path.join(us.S.release, n))}  {n}\n" for n in names).encode(), 0o644)
    us.S.a_version = us.version_of(os.path.join(us.S.release, us.ASSET))
    us.S.next_version = us.version_of(build_next)
    if us.S.next_version != newer_than(us.S.a_version):
        fail(f"the next build is {us.S.next_version}, build A {us.S.a_version}")
    us.S.next_bytes = us.read(build_next)
    say(f"build A is {us.S.a_version}, the next build {us.S.next_version}")

    say(us.install_a().rstrip())
    us.wait("the node answers on /healthz", us.healthy)
    us.trust({"sources": [{"kind": "github"}]})   # (root's updater: the stand-in)

    stand_in = stub()
    os.makedirs(SHIM, mode=0o755, exist_ok=True)
    os.chmod(os.path.dirname(SHIM), 0o755)
    us.write(os.path.join(SHIM, "uvicorn.py"), SHIM_CODE.encode(), 0o644)
    us.write(os.path.join(SHIM, "smoke.json"), json.dumps(
        {"github": us.S.gh.url, "stand_in": stand_in}).encode(), 0o644)
    os.makedirs(os.path.dirname(DROPIN), exist_ok=True)
    us.write(DROPIN, f"[Service]\nEnvironment=SER2NETWEB_LIB_OVERRIDE={SHIM}\n".encode(), 0o644)
    us.run("systemctl", "daemon-reload")
    if stand_in:
        say("NOTE: this tree's UpdateChecker.peer_install is the phase 3 skeleton's: the "
            "node's own one stands in (allow_peer_install, the offered release, an "
            "installation that restarts, then install())")
    node_config(allow=True)
    us.run("journalctl", "--sync", check=False)
    if "rollout smoke shim: GitHub is " not in us.journal(us.SERVICE, 200):
        fail(f"the node did not load {SHIM}/uvicorn.py")
    start_coordinator()
    say("the node runs build A under systemd with root's updater, the coordinator build A "
        "by hand, both with the cluster key, on 127.0.0.1  OK")


@part("1. a rollout of the patch to the node: installed by root's updater, done")
def rolls_out() -> None:
    x = us.S.next_version
    us.publish(x, us.S.next_bytes)
    node_finds(x)
    st, out = api(coordinator(), "GET", "/updates/rollout")
    if st != 200 or out != {"state": "none"}:
        fail(f"GET /updates/rollout before any: {st} {out}")
    st, out = api(coordinator(), "POST", "/updates/rollout",
                  {"version": x, "nodes": [NODE_ID], "batch": 1})
    if st != 202 or out.get("state") != "running":
        fail(f"POST /updates/rollout: {st} {out}")
    rid = out["id"]
    say(f"   rollout {rid} of {x} started")
    last: dict = {}

    def ended() -> bool:
        _st, now = api(coordinator(), "GET", "/updates/rollout")
        last.update(now)
        return now.get("state") in ("done", "failed", "stopped")
    us.wait(f"rollout {rid} ends", ended, us.install.HEALTH_TIMEOUT_S + 600)
    node = (last.get("nodes") or [{}])[0]
    if last.get("state") != "done" or node.get("state") != "installed":
        fail(f"the rollout ended {last.get('state')}: {last}")
    if node.get("from") != us.S.a_version or not node.get("asked_at"):
        fail(f"the node's entry: {node}")
    if us.version_of(us.BIN) != x or us.sha(us.BIN) != us.sha(us.S.next_bytes):
        fail(f"{us.BIN} is not the next build")
    us.wait("the next version answers on /healthz", us.healthy)
    st, info = api(NODE, "GET", "/info")
    if st != 200 or info.get("version") != x:
        fail(f"the node's /api/v1/info: {st} {info}")
    log = us.journal(us.UPDATER, 60)
    if f"update {x} (" not in log or "installed:" not in log:
        fail(f"root's updater does not say it installed {x}:\n{log}")
    say(f"   {last}")


@part("2. allow_peer_install off: the rollout is refused, so is the node's request")
def not_allowed() -> None:
    node_config(allow=False)
    x2 = newer_than(us.S.next_version)
    us.publish(x2, b"a release the node is never asked to install")
    node_finds(x2)
    st, out = api(coordinator(), "POST", "/updates/rollout",
                  {"version": x2, "nodes": [NODE_ID]})
    why = (out.get("nodes") or {}).get(NODE_ID, "")
    if st != 409 or out.get("error") != "not_eligible" or why != rollout.WHY_NOT["not-allowed"]:
        fail(f"a rollout to a node that does not allow it: {st} {out}")
    st, out = signed_post(rollout.PEER_PATH, {"version": x2, "rollout": secrets.token_hex(8),
                                              "force": "0"})
    if st != 400 or out.get("ok") is not False or out.get("error") != "not-allowed":
        fail(f"the node's answer to the install request: {st} {out}")
    if us.version_of(us.BIN) != us.S.next_version or os.path.lexists(us.REQUEST):
        fail("something was installed, or handed over")
    say(f"   409 not_eligible ({why}); the node: 400 {out.get('error')}: {out.get('detail')}")


def teardown() -> None:
    if getattr(C, "proc", None) is not None and C.proc.poll() is None:
        os.killpg(C.proc.pid, signal.SIGTERM)
        try:
            C.proc.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(C.proc.pid, signal.SIGKILL)
    for path in (DROPIN, os.path.join(SHIM, "uvicorn.py"), os.path.join(SHIM, "smoke.json")):
        us.install.remove(path)
    us.run("systemctl", "daemon-reload", check=False)
    if getattr(us.S, "release", ""):
        us.run("sh", os.path.join(us.S.release, "ser2netweb-install.sh"), "--uninstall",
               check=False)
    if C.folder:
        shutil.rmtree(C.folder, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("build_a", help="the binary to install first, and the coordinator's")
    ap.add_argument("build_next", help="the same tree's binary, one patch later")
    args = ap.parse_args()
    if os.geteuid() != 0:
        ap.error("run it as root (sudo), on a throwaway machine")
    try:
        with FakeGitHub() as us.S.gh:
            try:
                setup(args.build_a, args.build_next)
            except Exception as e:
                if not isinstance(e, us.Failure):
                    traceback.print_exc()
                say(f"FAIL: the installation: {e}")
                diagnostics()
                return 1
            for go in (rolls_out, not_allowed):
                go()
    finally:
        teardown()
    if us.S.failed:
        say("\nFAILED:\n  " + "\n  ".join(us.S.failed))
        return 1
    say("\nPASS: a fleet rollout to the Linux binary under systemd")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
