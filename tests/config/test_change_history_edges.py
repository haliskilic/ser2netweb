"""The change history at its edges (ser2netweb/changes.py, web/routes/changes.py): what
tests/config/test_change_history.py leaves out.

  * differences: lists of objects that no field tells apart are compared by position;
    MISSING shows as such; a version has an item or not (item_present);
  * reading versions: a backup gone meanwhile is unknown, one that can't be read or holds
    no UTF-8 is unreadable; the summaries' pass: a pass told to stop does nothing, a pair
    whose difference fails is unreadable (both files) and the list goes on, a reading that
    failed for now is tried again; its process: lines that are no JSON are skipped, a
    process that stops before reading its request falls back (the log says why), a state
    shutting down reads no further; the worker refuses a request that is none (exit 2);
    a result naming a file outside the pass is ignored;
  * the versions list: config.json missing (nothing is current), a backup named after a
    newer time than it was written (the clock was behind: its file's time), config.json
    changed by hand (the default's changes against the newest backup, none when that one
    can't be read); an audit line whose time can't be read is skipped;
  * a CAN bus's sending: a state without CAN, a hub that fails, periodic frames that can't
    be sent or are off; database files no longer stored;
  * restore: refused with its reason (an unknown kind, a name that is no backup, an id
    that is none, a backup that is no configuration or whose settings can't be read, a
    port that clashes now - nothing changed); a CAN bus whose database files are gone
    comes back without them; a record in the traffic history that fails is logged;
  * the page and the REST API: an unreadable version (409 / its text), nothing to restore,
    each refusal's text, a secret's change shown only as set, what a CAN bus restore says.
No sockets: the app runs in this process (tests/_asgi.py); the mappings stay disabled.

Run: python3 tests/config/test_change_history_edges.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb import changes, clock
from ser2netweb import config as config_module
from ser2netweb.config import ConfigError
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes import changes as rchanges

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PW = "change-edges-pass-1"
CSRF = "change-edges-csrf"
OP_T, ADMIN_T = "s2n_chedge-op", "s2n_chedge-admin"
A, B, BUS = "a00000000001", "b00000000001", "d00000000001"
REAL_NOW = config_module.now


def token(tid: str, name: str, raw: str, role: str) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def config() -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"))]
    return {"users": users,
            "api_tokens": [token("00000000000000e2", "robot", OP_T, "operator"),
                           token("00000000000000e3", "root", ADMIN_T, "admin")],
            "mappings": [{"id": A, "name": "alpha", "enabled": False,
                          "serial": {"port": "/dev/s2n-chedge-a"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45401},
                          "mqtt": {"host": "broker", "password": "first-secret"}},
                         {"id": B, "name": "beta", "enabled": False,
                          "serial": {"port": "/dev/s2n-chedge-b"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45402}}],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "s2n-chedge"},
                           "services": {"socketcand": {"enabled": True, "port": 45490}},
                           "signals": {"databases": ["engine.dbc"]}}]}


def run(a: App, coro):
    return a.loop.run_until_complete(coro)


def at(epoch):
    config_module.now = REAL_NOW if epoch is None else (lambda: epoch)


def save(a: App, epoch: float) -> str:
    """config.json written now as at `epoch`: the backup it makes (newest)."""
    at(epoch)
    try:
        run(a, a.state.write_config())
    finally:
        at(None)
    return a.state.store.backup_names()[0]


def backup_path(a: App, name: str) -> str:
    return os.path.join(a.state.store.backup_dir, name)


def rest(a: App, tok: str, method: str, path: str, body=None):
    st, h, text = a.call(method, path, json_body=body,
                         headers={"Authorization": f"Bearer {tok}"})
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


def session(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                      fields={"username": user, "password": PW, "_csrf": CSRF})
    assert st == 303, (user, st)
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def form(a: App, cookie: str, fields: dict):
    return a.call("POST", "/changes/restore", fields={"_csrf": CSRF, **fields},
                  headers={"Cookie": cookie})


def page(a: App, cookie: str, path: str) -> tuple[int, str]:
    st, _h, text = a.call("GET", path, headers={"Cookie": cookie})
    return st, text.replace("<wbr>", "")


class StubState:
    """A state for the summaries' pass (weak references, as _STOPPED keeps them)."""

    def __init__(self, folder: str = "") -> None:
        self.lines: list[str] = []
        # (its backups newest first, as ConfigStore.backup_names: changes.upgrade_links;
        # none kept: ConfigStore.kept, changes._kept_used)
        self.store = types.SimpleNamespace(backup_dir=folder, backup_names=lambda: sorted(
            (n for n in os.listdir(folder) if n.startswith("config-")), reverse=True)
            if folder else [], kept=lambda: {})

    def log(self, msg: str) -> None:
        self.lines.append(msg)


# ---------------------------------------------------------------------------- units
def test_differences_by_position() -> None:
    assert repr(changes.MISSING) == "MISSING"
    old = {"rules": [{"match": "a", "to": 1}, {"match": "b", "to": 2}]}
    new = {"rules": [{"match": "a", "to": 1}, {"match": "b", "to": 3}, {"match": "c"}]}
    got = [(f.path, f.old, f.new) for f in changes.fields(old, new)]
    assert got == [("rules[1].to", 2, 3), ("rules[2].match", changes.MISSING, "c")], got
    # (a list told apart by "name", once each: by name, whatever the order)
    got = [(f.path, f.old, f.new) for f in changes.fields(
        {"x": [{"name": "p", "v": 1}, {"name": "q", "v": 1}]},
        {"x": [{"name": "q", "v": 2}, {"name": "p", "v": 1}]})]
    assert got == [("x[q].v", 1, 2)], got
    # (the same name twice: by position)
    got = [(f.path, f.old, f.new) for f in changes.fields(
        {"x": [{"name": "p", "v": 1}, {"name": "p", "v": 2}]},
        {"x": [{"name": "p", "v": 1}]})]
    assert got == [("x[1].name", "p", changes.MISSING), ("x[1].v", 2, changes.MISSING)], got
    doc = {"mappings": [{"id": A}, "junk"], "can_buses": [{"id": BUS}]}
    assert changes.item_present(doc, changes.MAPPING, A)
    assert not changes.item_present(doc, changes.MAPPING, B)
    assert changes.item_present(doc, changes.CAN_BUS, BUS)
    assert not changes.item_present({}, changes.CAN_BUS, BUS)
    print("differences: lists no field tells apart by position, MISSING shown as such; "
          "item_present  OK")


def test_reading_versions() -> None:
    def store_raising(exc):
        def read_backup(name):
            raise exc
        return types.SimpleNamespace(store=types.SimpleNamespace(read_backup=read_backup))

    for exc, kind in ((FileNotFoundError("gone"), changes.UnknownVersion),
                      (PermissionError("in use"), changes.UnreadableVersion),
                      (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
                       changes.UnreadableVersion),
                      (ConfigError("No such backup."), changes.UnknownVersion)):
        try:
            changes._read_backup(store_raising(exc), "config-20260101T000000Z.json")
        except kind:
            pass
        else:
            raise AssertionError(f"{exc!r}: not {kind.__name__}")
    folder = tempfile.mkdtemp(prefix="s2n-chedge-")
    try:
        good = os.path.join(folder, "config-20260101T000000Z.json")
        with open(good, "w", encoding="utf-8") as fh:
            json.dump({"mappings": []}, fh)
        doc, status = changes._read_file(good)
        assert status == "ok" and doc["mappings"] == [], (status, doc)
        real = changes.normalized

        def short_of_memory(doc, text=None):
            raise MemoryError()

        changes.normalized = short_of_memory
        try:
            assert changes._read_file(good) == (None, "again")   # (tried again later)
        finally:
            changes.normalized = real
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("reading versions: gone meanwhile unknown; in use, not UTF-8 unreadable; a "
          "reading short of memory tried again  OK")


def _backups(folder: str, n: int) -> list[str]:
    """n backups in `folder` (oldest first), each with another session time-out."""
    names = []
    for k in range(n):
        name = f"config-2026010{k + 1}T000000Z.json"
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            json.dump({"session_timeout_s": 600 + k}, fh)
        names.append(name)
    return names


def test_pass() -> None:
    folder = tempfile.mkdtemp(prefix="s2n-chedge-")
    try:
        n1, n2, n3 = _backups(folder, 3)
        jobs = [(n2, n3), (n1, n2)]
        got: list[dict] = []
        changes._pass(folder, jobs, got.append, stopped=lambda: True)
        assert got == [], "a pass told to stop worked"
        # (the pause after each pair: the calls of time.sleep, not a measured time - a
        # monotonic clock that ticks every 15.6 ms (Windows) may show less)
        slept: list[float] = []

        class Clock:
            def __getattr__(self, name):
                return getattr(time, name)

            def sleep(self, seconds):
                slept.append(seconds)

        changes.time = Clock()
        try:
            changes._pass(folder, jobs, got.append, delay=0.01)
        finally:
            changes.time = time
        assert slept == [0.01, 0.01], slept
        assert [(m["older"], m["newer"]) for m in got] == jobs, got
        assert all(m["summary"]["settings"] == ["general"] for m in got), got
        got.clear()
        real = changes.diff
        calls = []

        def failing(a, b, *args, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("whatever a file holds")
            return real(a, b, *args, **kw)

        changes.diff = failing
        try:
            changes._pass(folder, jobs, got.append)
        finally:
            changes.diff = real
        assert got[0]["summary"] is None and got[0]["files"] == {n2: "unreadable",
                                                                 n3: "unreadable"}, got[0]
        assert got[1]["summary"]["settings"] == ["general"], "the list went on"
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("the summaries' pass: told to stop it does nothing; a difference that fails makes "
          "its pair unreadable and the list goes on; a delay between pairs  OK")


def _fake_worker(script: str):
    return lambda: [sys.executable, "-c", script]


def test_pass_process() -> None:
    folder = tempfile.mkdtemp(prefix="s2n-chedge-")
    real_cmd = changes.worker_command
    try:
        n1, n2 = _backups(folder, 2)
        line = json.dumps({"older": n1, "newer": n2, "summary": None,
                           "files": {n1: "ok", n2: "ok"}})
        state = StubState(folder)
        got: list[dict] = []
        changes.worker_command = _fake_worker(
            "import sys\nsys.stdin.read()\nprint('not JSON at all')\n"
            f"print({line!r})\nprint('{{broken')\n")
        assert changes._run_pass_process(state, folder, [(n1, n2)], got.append) is True
        assert got == [json.loads(line)], got
        assert not changes._PROCS, changes._PROCS
        # a process that stops before it reads its request: told, worked out elsewhere
        got.clear()
        changes.worker_command = _fake_worker(
            "import sys\nsys.stderr.write('no such module')\nraise SystemExit(3)\n")
        many = [(n1, n2)] * 40000   # (more than a pipe holds: its writing fails)
        assert changes._run_pass_process(state, folder, many, got.append) is False
        assert got == [] and "exit status 3" in state.lines[-1], state.lines
        assert "no such module" in state.lines[-1], state.lines
        # a state shutting down reads no further
        changes.worker_command = _fake_worker(
            f"import sys\nsys.stdin.read()\nprint({line!r})\nprint({line!r})\n")
        changes._STOPPED.add(state)
        try:
            assert changes._run_pass_process(state, folder, [(n1, n2)], got.append) is True
        finally:
            changes._STOPPED.discard(state)
        assert got == [], got
        # a result that names a file outside the pass: only the pass's files count
        ghost = json.dumps({"older": n1, "newer": n2,
                            "summary": {"mappings": [], "can_buses": [],
                                        "settings": ["general"]},
                            "files": {n1: "ok", n2: "ok", "config-20990101T000000Z.json":
                                      "unreadable"}})
        changes.worker_command = _fake_worker(f"import sys\nsys.stdin.read()\nprint({ghost!r})\n")
        changes._summaries(state, [n2, n1])
        assert changes._UNREADABLE[folder] == set(), changes._UNREADABLE[folder]
        (summary,) = changes._SUMMARIES[folder].values()
        assert summary.settings == ["general"], summary
    finally:
        changes.worker_command = real_cmd
        changes._SUMMARIES.pop(folder, None)
        changes._UNREADABLE.pop(folder, None)
        shutil.rmtree(folder, ignore_errors=True)
    print("the pass's process: lines that are no JSON skipped; one that stops before "
          "reading its request falls back, its error logged; a state shutting down reads no "
          "further; a file outside the pass ignored  OK")


def test_worker_refuses() -> None:
    # the pass's process as a frozen build starts it (ser2netweb.py WORKER_ARG)
    cmd = [sys.executable, os.path.join(ROOT, "ser2netweb.py"), changes.WORKER_ARG]
    r = subprocess.run(cmd, input=b"not json", capture_output=True, timeout=60, cwd=ROOT)
    assert r.returncode == 2 and r.stdout == b"", (r.returncode, r.stdout, r.stderr[-400:])
    # (the same function in this process, its stop signals given back after each)
    folder = tempfile.mkdtemp(prefix="s2n-chedge-")
    n1, n2 = _backups(folder, 2)
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    real_in, real_out = sys.stdin, sys.stdout
    try:
        for request, code in (
                (b'{"folder": "x"}', 2), (b'{"folder": "x", "jobs": 5}', 2),
                (b'{"folder": "x", "jobs": [["a", "b", "c"]]}', 2),
                (json.dumps({"folder": folder, "jobs": [["../" + n1, n2]]}).encode(), 2),
                (json.dumps({"folder": folder, "jobs": [[n1, n2]]}).encode(), 0)):
            sys.stdin = types.SimpleNamespace(buffer=io.BytesIO(request))
            sys.stdout = out = io.StringIO()
            try:
                got = changes.worker_main()
            finally:
                sys.stdin, sys.stdout = real_in, real_out
                for sig, handler in saved.items():
                    signal.signal(sig, handler)
            assert got == code, (request, got)
            lines = [json.loads(x) for x in out.getvalue().splitlines()]
            if code:
                assert lines == [], (request, lines)
            else:
                assert [(m["older"], m["newer"], m["summary"]["settings"]) for m in lines] \
                    == [(n1, n2, ["general"])], lines
    finally:
        sys.stdin, sys.stdout = real_in, real_out
        shutil.rmtree(folder, ignore_errors=True)
    print("the worker: a request that is none refused (exit 2, nothing written), as the "
          "frozen build starts it too; a pair answered as one JSON line  OK")


def test_audit_and_sending() -> None:
    d = tempfile.mkdtemp(prefix="s2n-chedge-")
    try:
        path = os.path.join(d, "audit.log")
        t0 = 1_800_000_000.0
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("no time here\t10.0.0.1\tconfig_save\t\tu\n")
            fh.write("\t".join([clock.stamp(t0), "10.0.0.1", "config_save", "", "ali"]) + "\n")
        found, lives = changes.match_audit(path, [t0])
        assert [[r["user"] for r in f] for f in found] == [["ali"]] and lives == [], found
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert changes.sending_now(types.SimpleNamespace(), BUS) == changes.Sending()

    class Hub:
        state = "running"

        def sends_own_frames(self):
            raise RuntimeError("the hub went away")

    can = types.SimpleNamespace(hub=lambda bus_id: Hub())
    assert changes.sending_now(types.SimpleNamespace(can=can), BUS) == changes.Sending()
    assert changes._job_spec({"id": "p1", "can_id": "zzz", "data": "01",
                              "period_ms": 100}) is None
    sent = changes.Sending(runs=True, takes_part=True, own=True, jobs={})
    version = {"bus": {"listen_only": False},
               "tx": {"enabled": False, "periodic": [
                   "junk", {"id": "off", "enabled": False, "can_id": "100"},
                   {"id": "bad", "enabled": True, "can_id": "zzz", "period_ms": 100}]}}
    assert changes.transmit_plan(version, {"bus": {}}, sent) == ["tx.periodic[bad] (0xZZZ)"]

    def no_path(bus_id):
        raise ValueError("not a bus id")

    bus = types.SimpleNamespace(id=BUS, signals=types.SimpleNamespace(
        databases=["engine.dbc", "body.dbc"]))
    assert changes._stored_databases(types.SimpleNamespace(
        can=types.SimpleNamespace(data_path=no_path)), bus) == ["engine.dbc", "body.dbc"]
    print("an audit line without a time skipped; a CAN bus's sending: no CAN, a hub that "
          "fails, frames that can't be sent or are off; databases without a folder  OK")


def test_record_restore_fails() -> None:
    state = StubState()

    async def ready(item_id):
        raise RuntimeError("the line is gone")

    state.supervisor = types.SimpleNamespace(history=types.SimpleNamespace(ready=ready))
    asyncio.run(changes._record_restore(state, changes.MAPPING, A, "changed", "ali",
                                        "config-20260101T000000Z.json"))
    assert state.lines == ["change history: the restore was not recorded in the traffic "
                           "history (RuntimeError: the line is gone)"], state.lines
    print("a restore's record in the traffic history that fails: logged, never raised  OK")


def test_restored_text() -> None:
    done = changes.Restored(changes.CAN_BUS, BUS, "lab", "config-20260101T000000Z.json")
    done.as_new = True
    done.secrets_missing = [{"field": "mqtt.password", "reason": "new"}]
    done.transmit_off = ["tx.enabled"]
    done.databases_left = ["engine.dbc"]
    done.failed = ["CAN bus lab: no such adapter"]
    text = rchanges.restored_text(done)
    assert text.startswith("CAN bus “lab” is back as it was in the version of "
                           "2026-01-01 00:00:00 UTC, as a new bus."), text
    for part in ("mqtt.password", "these come back off until someone starts them on its "
                 "page: tx.enabled.", "attach them again: engine.dbc.",
                 "Not running: CAN bus lab: no such adapter"):
        assert part in text, (part, text)
    done.as_new = False
    assert rchanges.restored_text(done).startswith(
        "CAN bus “lab” is back as it was in the version of 2026-01-01 00:00:00 UTC. ")
    assert rchanges._shown("x", True) == config_module.REDACTED
    assert rchanges._shown("", True) == "—" and rchanges._shown(changes.MISSING, False) == "—"
    print("what the page says after a CAN bus restore: as new, secrets, what stays off, "
          "databases, what does not run; a secret only as set  OK")


# ---------------------------------------------------------------------------- the app
def test_versions_list() -> None:
    with App(config()) as a:
        t0 = time.time()
        first = save(a, t0 - 7200)
        a.state.config.session_timeout_s = 777
        second = save(a, t0 - 3600)
        # the clock was behind when the newest was written: its file's time counts
        os.utime(backup_path(a, second), (t0 - 5400, t0 - 5400))
        vs = run(a, changes.versions(a.state, "admin"))
        newest = next(v for v in vs if v.id == second)
        assert abs(newest.time - int(t0 - 5400)) <= 1, (newest.time, t0 - 5400)
        infos = changes.version_infos(a.state.store)
        assert infos[0]["file_time"] and infos[0]["current"], infos[0]
        # config.json is not the newest backup (changed by hand) and a setting differs
        # from it: the default's changes against the newest backup
        with open(a.state.store.path, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["session_timeout_s"] = 999
        with open(a.state.store.path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        a.state.config.session_timeout_s = 999
        vs = run(a, changes.versions(a.state, "admin"))
        assert vs[1].kind == changes.DEFAULT and not vs[1].current, vs[1]
        assert vs[1].changes is not None and vs[1].changes.settings == ["general"], vs[1]
        # ... none when that backup can't be read
        with open(backup_path(a, second), "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        vs = run(a, changes.versions(a.state, "admin"))
        assert vs[1].changes is None, vs[1]
        # config.json missing: no version is current
        os.remove(a.state.store.path)
        infos = changes.version_infos(a.state.store)
        assert [i["name"] for i in infos] == [second, first] and not any(
            i["current"] for i in infos), infos
        # (readable as far as its first byte tells; who wrote it from its first bytes)
        assert infos[0]["readable"] and infos[0]["written_by"] is None, infos
        assert infos[1]["written_by"], infos
    print("versions: a backup named after a newer time shows its file's time; config.json "
          "changed by hand against the newest backup (none when unreadable); config.json "
          "missing: none current  OK")


def test_restore_refusals() -> None:
    with App(config()) as a:
        t0 = time.time()
        first = save(a, t0 - 7200)
        a.state.config.session_timeout_s = 777
        listing = save(a, t0 - 3600)   # (overwritten below: a list, no configuration)
        assert listing != first, (first, listing)
        with open(backup_path(a, listing), "w", encoding="utf-8") as fh:
            json.dump([1, 2, 3], fh)
        a.state.config.session_timeout_s = 778
        bad = save(a, t0 - 1800)
        with open(backup_path(a, bad), "w", encoding="utf-8") as fh:
            json.dump({"mappings": [{"id": A, "network": {"port": "x" * 5}}],
                       "users": "nobody"}, fh)
        S = a.state

        def refused(version, kind, item_id, exc):
            try:
                run(a, changes.restore(S, version, kind, item_id))
            except exc as e:
                return str(e)
            raise AssertionError(f"{version} {kind} {item_id}: not {exc.__name__}")

        refused(first, "port_pool", A, ValueError)
        refused("config.json", changes.MAPPING, A, changes.UnknownVersion)
        refused(first, changes.MAPPING, "../x", changes.NotInVersion)
        said = refused(listing, changes.MAPPING, A, changes.UnreadableVersion)
        assert "not a ser2netweb configuration" in said, said
        refused(bad, changes.MAPPING, A, changes.UnreadableVersion)
        # a port that clashes now: refused, nothing changed
        before = S.config.get_mapping(A).to_dict()
        S.config.get_mapping(A).network.port = 45411
        S.config.admin_ui.port = 45401
        try:
            said = refused(first, changes.MAPPING, A, ConfigError)
            assert "45401" in said, said
            assert S.config.get_mapping(A).network.port == 45411, "changed by a refusal"
            st, out = rest(a, OP_T, "POST", "/api/v1/config/restore",
                           {"version": first, "mapping": A})
            assert st == 400 and out["error"] == "validation" and "45401" in out["detail"]
        finally:
            S.config.admin_ui.port = 8080
        S.config.get_mapping(A).network.port = 45490   # (the bus's socketcand port)
        said = refused(first, changes.CAN_BUS, BUS, ConfigError)
        assert "45490" in said, said
        assert S.config.get_can_bus(BUS).services.socketcand.port == 45490
        S.config.get_mapping(A).network.port = before["network"]["port"]
        st, out = rest(a, ADMIN_T, "POST", "/api/v1/config/restore",
                       {"version": listing, "mapping": A})
        assert st == 409 and out["error"] == "unreadable", (st, out)
        # a version whose mapping reads but is no setting an edit takes: refused as one
        with open(backup_path(a, first), encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["mappings"][0]["network"]["port"] = "x"
        odd = "config-20200101T000000Z.json"
        with open(backup_path(a, odd), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        st, out = rest(a, OP_T, "POST", "/api/v1/config/restore", {"version": odd, "mapping": A})
        assert st == 400 and out["error"] == "validation" and "network.port" in out["detail"], \
            (st, out)
        assert S.config.get_mapping(A).network.port == before["network"]["port"]
        st, out = rest(a, ADMIN_T, "GET", f"/api/v1/config/diff?from={listing}")
        assert st == 409 and out["error"] == "unreadable", (st, out)
        # the page: each refusal with its text
        op = session(a, "op")
        st, _h, text = form(a, op, {"version": first, "kind": "", "id": A})
        assert st == 400 and "Nothing to restore." in text, st
        for fields, said in (
                ({"version": "config-20000101T000000Z.json", "kind": "mapping", "id": A},
                 "No such version: it may have been deleted meanwhile."),
                ({"version": listing, "kind": "mapping", "id": A},
                 "This version can’t be read: it is not a ser2netweb configuration"),
                ({"version": first, "kind": "mapping", "id": "zzz"},
                 "This version has no such mapping.")):
            st, _h, text = form(a, op, fields)
            assert st == 400 and said in text.replace("<wbr>", ""), (fields, st)
        S.config.get_mapping(A).network.port = 45411   # (the version's 45401 clashes)
        S.config.admin_ui.port = 45401
        try:
            st, _h, text = form(a, op, {"version": first, "kind": "mapping", "id": A})
        finally:
            S.config.admin_ui.port = 8080
        assert st == 400 and "Not restored: " in text and "45401" in text, st
        assert S.config.get_mapping(A).network.port == 45411, "changed by a refusal"
        st, text = page(a, op, f"/changes?a={listing}&b=live")
        assert st == 200 and "This version can’t be read" in text, st
    print("restore refused with its reason: a kind, a version, an id, a backup that is no "
          "configuration or can't be read, a port that clashes now (nothing changed) - in "
          "the REST API (400, 409) and on the page  OK")


def test_restore_can_bus_and_secrets() -> None:
    with App(config()) as a:
        t0 = time.time()
        first = save(a, t0 - 7200)
        S = a.state
        S.config.get_mapping(A).mqtt.password = "second-secret"   # (live)
        admin = session(a, "admin")
        st, text = page(a, admin, f"/changes?a={first}&b=live")
        assert st == 200 and "mqtt.password" in text and config_module.REDACTED in text, st
        assert "first-secret" not in text and "second-secret" not in text
        # the bus's database file is no longer stored: it comes back without it
        bus = S.config.get_can_bus(BUS)
        bus.bus.bitrate = 250000
        bus.signals.databases = []
        st, out = rest(a, ADMIN_T, "POST", "/api/v1/config/restore",
                       {"version": first, "can_bus": BUS})
        assert st == 200 and out["changed"] and out["databases_left"] == ["engine.dbc"], out
        bus = S.config.get_can_bus(BUS)
        assert bus.bus.bitrate == 500000 and bus.signals.databases == [], bus.to_dict()
        # (the page says so too)
        bus.bus.bitrate = 250000
        st, h, _t = form(a, admin, {"version": first, "kind": "can_bus", "id": BUS})
        assert st == 303, st
        target = urllib.parse.urlsplit(header(h, "location"))
        assert target.path == "/changes", header(h, "location")
        st, text = page(a, admin, target.path + (f"?{target.query}" if target.query else ""))
        assert "CAN bus “lab” is back as it was in the version of" in text, text[:2000]
        assert "attach them again: engine.dbc." in text, "the databases left are told"
    print("a secret's change shown only as set; a CAN bus whose database file is gone "
          "comes back without it, as the REST API and the page say  OK")


def main() -> None:
    t0 = time.monotonic()
    real_proc = changes._run_pass_process
    test_differences_by_position()
    test_reading_versions()
    test_pass()
    test_pass_process()
    test_worker_refuses()
    test_audit_and_sending()
    test_record_restore_fails()
    test_restored_text()
    # (the versions lists below: the summaries' pass in a thread - its process is tested
    # above, and starting one per list takes seconds on a loaded machine)
    changes._run_pass_process = lambda state, folder, jobs, emit: False
    try:
        test_versions_list()
        test_restore_refusals()
        test_restore_can_bus_and_secrets()
    finally:
        changes._run_pass_process = real_proc
    print(f"\nPASS: the change history at its edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
