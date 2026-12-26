"""The running state's housekeeping and config.json reloads where something goes wrong:
an in-process AppState (no engine started, no server).

Checked here:
  * reload: config.json missing, unreadable (POSIX), no JSON object; a reload that hits a
    bug answers "reload failed" and keeps serving; LDAP turned on/off clears its notes;
    an update setting changed reaches the update checker; a file that leaves no admin who
    can sign in is refused; an enabled mapping that can't start is named; the admin UI's
    TLS settings changed or switched off where this process has no listener for them; a
    file's load notes go to the log;
  * the command line's requests: unreadable, unknown, not saved (the change is undone);
  * the maintenance and request loops log a failing step and go on;
  * the sign-ins can't be read; the file they are kept in; the first-run code can't be written (POSIX);
  * config.json deleted while running: said once;
  * the trace and log folders missing or holding what can't be removed; a per-mapping log
    trim that fails is logged;
  * the admin UI's TLS switched off on a network address warns about plain HTTP;
  * live settings: CAN adapter settings for a bus that isn't there / unchanged / not a
    dict; the live changes at shutdown when they can't be listed; clashes of a config
    too broken to compare.

Run: python3 tests/config/test_state_reload_edges.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import accounts, config as config_mod, aitokens, live, state as state_mod, tlsreload
from ser2netweb.config import AppConfig, ConfigStore, LdapSettings
from ser2netweb.reload import reload_config
from ser2netweb.state import AppState
from ser2netweb.web import auth

POSIX = os.name == "posix"
ROOT = POSIX and os.geteuid() == 0
PW = "state-edges-pass-1"
BUS = "b0000000c0de"
EXPIRE = 30  # days: the shortest external_users_expire_days (EXPIRE_DAYS_MIN)


_HASH: list[str] = []


def admin(**over) -> dict:
    if not _HASH:  # (one hash for every state: it takes a moment by design)
        _HASH.append(auth.hash_password(PW))
    return {"username": "admin", "password_hash": _HASH[0], "role": "admin",
            "pwd_version": 1, **over}


def make_state(d: str, **config) -> tuple[AppState, list[str]]:
    store = ConfigStore(os.path.join(d, "config.json"))
    cfg = AppConfig.from_dict({"users": [admin()], **config})
    store.save(cfg)
    st = AppState(store, cfg)
    logged: list[str] = []
    st.log = logged.append
    return st, logged


def on_disk(st: AppState) -> dict:
    with open(st.store.path, encoding="utf-8") as fh:
        return json.load(fh)


def write_disk(st: AppState, doc) -> None:
    with open(st.store.path, "w", encoding="utf-8") as fh:
        fh.write(doc if isinstance(doc, str) else json.dumps(doc))


def run(coro_fn) -> None:
    d = tempfile.mkdtemp(prefix="s2n-state-")
    try:
        asyncio.run(coro_fn(d))
    finally:
        from tests._asgi import _close_loggers
        _close_loggers()
        for root, dirs, _files in os.walk(d):
            for x in dirs:
                try:
                    os.chmod(os.path.join(root, x), 0o700)
                except OSError:
                    pass
        shutil.rmtree(d, ignore_errors=True)


async def wait_for(cond, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------- reloads
async def _reload_file_problems(d: str) -> None:
    st, logged = make_state(d)
    write_disk(st, "[1, 2]")
    ok, text = await reload_config(st, "test")
    assert not ok and "not a valid configuration: not a JSON object" in text, text
    os.remove(st.store.path)
    ok, text = await reload_config(st, "test")
    assert not ok and "config.json is missing" in text, text
    if POSIX and not ROOT:
        write_disk(st, json.dumps(st.config.to_dict()))
        os.chmod(st.store.path, 0)
        try:
            ok, text = await reload_config(st, "test")
        finally:
            os.chmod(st.store.path, 0o600)
        assert not ok and "can't be read: Permission denied" in text, text
    else:
        print("SKIP: an unreadable config.json (POSIX, not as root)")
    assert st.config.users[0].username == "admin", "a refused reload changed the config"
    # a bug while reloading: said, and the process keeps serving
    def boom():
        raise RuntimeError("disk on fire")
    st.store.read_current = boom
    ok, text = await reload_config(st, "test")
    assert not ok and "reload failed: RuntimeError: disk on fire" in text, text
    assert any(line.startswith("ERROR: config.json reload (test) failed: RuntimeError(")
               for line in logged), logged
    print("reload: no JSON object, missing, unreadable, a bug - refused, said, still "
          "serving  OK")


def test_reload_file_problems():
    run(_reload_file_problems)


async def _reload_sections(d: str) -> None:
    st, logged = make_state(d)
    st.group_warnings[("ldap", "cn=x")] = "old note"
    st.group_warnings[("oidc", "grp")] = "old note"
    st.ldap_tls_problem = "an old TLS problem"
    called = []
    st.updates.settings_changed = lambda: called.append("updates")
    disk = on_disk(st)
    disk["ldap"] = {"enabled": False, "server_uri": "ldap://dir.lan"}
    disk["oidc"] = {"enabled": False, "issuer": "https://idp.lan"}
    disk["updates"] = {"mode": "notify", "check_every_h": 12}
    disk["not_a_setting"] = 1   # a load note: logged as at start-up
    write_disk(st, disk)
    ok, text = await reload_config(st, "test")
    assert ok, text
    assert st.group_warnings == {}, st.group_warnings
    assert st.ldap_tls_problem is None and called == ["updates"]
    assert any("not_a_setting" in line for line in logged), logged
    # a file whose only admin signs in with LDAP while LDAP is off: refused
    disk = on_disk(st)
    disk["users"] = [admin(source="ldap", password_hash="")]
    write_disk(st, disk)
    ok, text = await reload_config(st, "test")
    assert not ok and "no admin could sign in afterwards" in text, text
    print("reload: LDAP/OIDC notes cleared, update settings handed on, load notes logged, "
          "no usable admin refused  OK")


def test_reload_sections():
    run(_reload_sections)


async def _reload_mapping_fails(d: str) -> None:
    from tests._server import free_port
    st, _logged = make_state(d)
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    port = busy.getsockname()[1]
    try:
        disk = on_disk(st)
        disk["mappings"] = [{"id": "a00000000071", "name": "taken", "enabled": True,
                             "serial": {"port": "/dev/s2n-none-71"},
                             "network": {"bind_ip": "127.0.0.1", "port": port}},
                            {"id": "a00000000072", "name": "free", "enabled": False,
                             "serial": {"port": "/dev/s2n-none-72"},
                             "network": {"bind_ip": "127.0.0.1", "port": free_port()}}]
        write_disk(st, disk)
        ok, text = await reload_config(st, "test")
        assert ok, text
        assert "not running: taken: " in text, text
    finally:
        busy.close()
        await st.supervisor.stop_all()
    print("reload: an enabled mapping that can't start is named (not running: ...)  OK")


def test_reload_mapping_fails():
    run(_reload_mapping_fails)


async def _reload_admin_tls(d: str) -> None:
    st, logged = make_state(d)
    # TLS settings changed: this process has no admin UI listener, so from the next start
    disk = on_disk(st)
    disk["admin_ui"]["tls_cert"] = "tls/cert.pem"
    disk["admin_ui"]["tls_key"] = "tls/key.pem"
    write_disk(st, disk)
    ok, text = await reload_config(st, "test")
    assert ok and "the admin UI TLS settings are used from the next start (this process has " \
        "no admin UI listener)" in text, text
    # the same TLS settings again: the certificate in use stays
    ok, text = await reload_config(st, "test")
    assert ok and "admin UI TLS certificate not loaded again (this process has no admin UI " \
        "listener)" in text, text
    # switched off, with a listener whose context goes
    guard = types.SimpleNamespace(ssl=object(), use_limits=lambda admin: None)
    st.admin_guard = guard
    st.admin_tls = lambda admin: None  # (what builds the context: no TLS set, none)
    disk = on_disk(st)
    disk["admin_ui"]["tls_cert"] = disk["admin_ui"]["tls_key"] = ""
    write_disk(st, disk)
    ok, text = await reload_config(st, "test")
    assert ok, text
    assert guard.ssl is None and "admin UI: TLS is off now, new connections use plain HTTP" \
        in logged, logged
    # changed to files that can't be used, with a listener: refused, the one in use stays
    def unusable(admin):
        raise ValueError("no PEM certificate in cert2.pem")
    st.admin_tls = unusable
    guard.ssl = "in use"
    disk = on_disk(st)
    disk["admin_ui"]["tls_cert"], disk["admin_ui"]["tls_key"] = "cert2.pem", "key2.pem"
    write_disk(st, disk)
    ok, text = await reload_config(st, "test")
    assert not ok and "admin UI TLS: no PEM certificate in cert2.pem" in text, text
    assert guard.ssl == "in use" and st.config.admin_ui.tls_cert == ""
    print("reload: admin TLS changed / unchanged without a listener, switched off with one, "
          "changed to files that can't be used  OK")


def test_reload_admin_tls():
    run(_reload_admin_tls)


# ---------------------------------------------------------------- the command line
async def _account_requests(d: str) -> None:
    st, logged = make_state(d)
    ok, text = await st._apply_account_request(None)
    assert not ok and "unreadable or too old" in text
    ok, text = await st._apply_account_request({"action": "make_coffee"})
    assert (ok, text) == (False, "unknown request 'make_coffee'"), (ok, text)
    if POSIX and not ROOT:
        key = st.config.secret_key
        os.chmod(st.data_dir, 0o500)
        try:
            ok, text = await st._apply_account_request({"action": "sign_out_all"})
        finally:
            os.chmod(st.data_dir, 0o700)
        assert not ok and text.startswith("could not save config.json: "), text
        assert st.config.secret_key == key, "the change that was not saved stayed"
        assert on_disk(st)["secret_key"] == key
    else:
        print("SKIP: a request whose save fails (POSIX permissions, not as root)")
    ok, text = await st._apply_account_request({"action": "sign_out_all"})
    assert ok and "signed out" in text, text
    print("command line: unreadable, unknown, not saved (undone), done  OK")


def test_account_requests():
    run(_account_requests)


async def _loops_go_on(d: str) -> None:
    st, logged = make_state(d)
    saved = accounts.POLL_S, state_mod.LOG_MAINTENANCE_INTERVAL
    accounts.POLL_S = 0.01
    state_mod.LOG_MAINTENANCE_INTERVAL = 0.01

    async def fails(*_a, **_k):
        raise RuntimeError("step failed")

    rounds = []

    async def counted():
        rounds.append(1)
    try:
        st.handle_account_requests = fails
        task = asyncio.create_task(st._account_requests_loop())
        await wait_for(lambda: sum("command-line request failed: step failed" == x
                                   for x in logged) >= 2)
        task.cancel()
        st.run_log_maintenance = counted
        # (a damaged sign-ins' file once ended all of it: every step stands alone)
        st.load_sign_ins = st.run_retention = st.run_trace_maintenance = fails
        st.can.run_trace_maintenance = st.expire_external_accounts = fails
        st.revoke_outlived_tokens = st._refresh_sign_ins = fails
        task2 = asyncio.create_task(st._log_maintenance_loop())
        await wait_for(lambda: len(rounds) >= 2)
        task2.cancel()
        for t in (task, task2):
            try:
                await t
            except asyncio.CancelledError:
                pass
    finally:
        accounts.POLL_S, state_mod.LOG_MAINTENANCE_INTERVAL = saved
    for needle in ("reading the sign-ins on record failed: step failed",
                   "retention failed: step failed", "trace maintenance failed: step failed",
                   "removing assistant tokens of expired access tokens failed: step failed",
                   "keeping the sign-ins on record failed: step failed",
                   "CAN trace maintenance failed: step failed",
                   "removing unused LDAP/OIDC accounts failed: step failed"):
        assert needle in logged, (needle, logged)
    print("loops: a failing request / maintenance step is logged, the loop goes on  OK")


def test_loops_go_on():
    run(_loops_go_on)


# ---------------------------------------------------------------- files
async def _files(d: str) -> None:
    st, logged = make_state(d)
    def unreadable():
        raise OSError("audit.log is on a dead disk")
    st.read_audit = unreadable
    await st.load_sign_ins()
    assert st.signins.loaded is True
    assert "could not read the sign-ins in the audit log: audit.log is on a dead disk" in logged
    # config.json deleted while running: said once, as a WARNING
    st.store.note_read(st.store.read_current()[1])
    os.remove(st.store.path)
    await st.check_config_file(now=1e9)
    gone = [x for x in logged if "config.json is gone from the data directory" in x]
    assert len(gone) == 1 and gone[0].startswith("WARNING: "), logged
    await st.check_config_file(now=2e9)
    assert len([x for x in logged if "is gone" in x]) == 1, "said twice"
    # trace and log folders that are not there
    shutil.rmtree(st.traces_dir, ignore_errors=True)
    shutil.rmtree(st.logs_dir, ignore_errors=True)
    assert st.traced_mapping_ids() == set()
    assert st._traces_older_than(time.time()) == {}
    st.prune_mapping_logs()  # (nothing to list: no exception)
    # the first-run code can't be written (a read-only data directory)
    if POSIX and not ROOT:
        st.config.users = []
        os.chmod(st.data_dir, 0o500)
        try:
            st.prepare_first_run(environ={})
        finally:
            os.chmod(st.data_dir, 0o700)
        assert st.setup_code and not os.path.exists(st.setup_code_path)
        assert any("the setup page can't be used (could not write" in x for x in logged), logged
    else:
        print("SKIP: a first-run code that can't be written (POSIX, not as root)")
    # what start-up accepted while broken stays accepted when config.json's view of it
    # can't be checked any more (it validated before)
    st.config.tolerated = {"ldap": {"was": "broken"}}
    st.config.ldap = LdapSettings(enabled=True)  # (no server: refused by validate())
    st.still_accepted({"mapping x": None})
    assert st.config.tolerated == {"ldap": {"was": "broken"}}, st.config.tolerated
    print("files: sign-ins unreadable, config.json gone (said once), folders missing, the "
          "setup code unwritable  OK")


def test_files():
    run(_files)


async def _sign_ins_kept(d: str) -> None:
    people = [{"username": n, "source": "ldap", "role": "operator"} for n in ("Ayse", "ben")] \
        + [{"username": "eve", "source": "oidc", "role": "operator"}]
    day, now = 86400, time.time()

    def started(st, records=(), log=0.001):
        """Its audit log: these sign-ins, and what else goes back `log` days (None: nothing)."""
        def record(who, days, action="login"):
            return {"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - days * day)),
                    "action": action, "detail": "operator, ldap", "user": who}
        found = [record(*r) for r in records] + (
            [record("ayse", log, "mapping_edit")] if log is not None else [])
        st.read_audit = lambda: sorted(found, key=lambda r: r["time"], reverse=True)
        return st.load_sign_ins()

    def file():
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    # an upgrade: the audit log fills the file once
    st, logged = make_state(d, users=[admin(), *people])
    path = os.path.join(d, "sign-ins.json")
    ayse, ben, eve = (st.config.get_user(n) for n in ("Ayse", "ben", "eve"))
    st.signed_in(eve)   # (before they are read: not written yet, and not lost)
    assert not os.path.exists(path) and st._signins_task is None
    await started(st, [("ayse", 12), ("gone", 3), ("ben", 200)])
    await st._stop_sign_ins()
    kept = file()
    assert sorted(kept) == ["accounts", "recorded", "since"] and list(kept["accounts"]) == [
        "Ayse", "ben", "eve"], kept   # (an account and a time, of the accounts there are)
    assert abs(kept["since"]["ldap"] - (now - 200 * day)) < 2, kept
    assert abs(kept["recorded"]["from"] - (now - 200 * day)) < 2, kept
    assert 0 <= time.time() - kept["recorded"]["until"] < 60, kept
    if POSIX:
        assert os.stat(path).st_mode & 0o777 == 0o600
    # a start whose audit log has been rotated since: the file knows
    st, logged = make_state(d, users=[admin(), *people])
    await started(st)
    for user, days in ((ayse, 12), (ben, 200), (eve, 0)):
        assert abs(st.signins.last(user) - (now - days * day)) < 5, user
    assert [u.username for u in st.signins.expired(st.config.users, 90)] == ["ben"]
    await st._stop_sign_ins()
    # what is newer counts: a sign-in while an older release ran is in the audit log
    st, logged = make_state(d, users=[admin(), *people])
    await started(st, [("ben", 2)])
    assert abs(st.signins.last(ben) - (now - 2 * day)) < 2
    # written at most every few seconds; the last ones with the stop
    writes, write = [], state_mod.signins.write_file
    state_mod.signins.write_file = lambda p, text: (writes.append(text), write(p, text))
    try:
        # (nothing new: written again only to say until when, hourly and at the stop)
        st.signins.note("eve", "oidc", now - 5 * day)
        while st._signins_kept == "":
            await asyncio.sleep(0.01)
        writes.clear()
        for n in range(50):
            st.signins.note("eve", "oidc", now + 10 + n)
            st.keep_sign_ins()
            await asyncio.sleep(0)
        assert len(writes) <= 1 and st._signins_task.done() is False, len(writes)
        st.config.users.remove(st.config.get_user("ben"))   # (it goes with its account)
        await st._stop_sign_ins()
        assert len(writes) <= 2 and st._signins_task.done(), len(writes)
        writes.clear()
        st.keep_sign_ins()
        await st._signins_task
        assert not writes, "written although nothing changed"
        st.keep_sign_ins(refresh=True)
        await st._signins_task
        assert len(writes) == 1
    finally:
        state_mod.signins.write_file = write
    kept = file()
    assert kept["accounts"]["eve"] == int(now + 59) and "ben" not in kept["accounts"], kept
    assert not os.path.exists(path + ".tmp") and not logged, logged
    # what can't be used: said, the audit log counts, and it is written anew
    for text in ("{", "[]", '{"accounts": {"Ayse": "x", "eve": true, "ben": 1e999}, "since": 5}',
                 '{"accounts": {"Ayse": 1%s, "eve": NaN}, "recorded": {"from": 1%s, "until": 5}}'
                 % ("0" * 400, "0" * 400), "[" * 200_000, "\x00", '{"recorded": ' * 200_000,
                 " " * (state_mod.signins.FILE_MAX + 1)):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        st, logged = make_state(d, users=[admin(), *people])
        await started(st, [("ayse", 1)])
        assert abs(st.signins.last(ayse) - (now - day)) < 2 and st.signins.last(eve) is None
        assert len(logged) == ("Ayse" not in text), logged
        assert all("sign-ins.json could not be read" in x for x in logged), logged
        await st._stop_sign_ins()
        assert list(file()["accounts"]) == ["Ayse"]
    # no room for it: said, and it goes on
    st, logged = make_state(d, users=[admin(), *people])
    await started(st)
    await st._stop_sign_ins()
    os.remove(path)
    os.mkdir(path)
    # (Windows says of a folder what it says of a file in use: tried again for a while)
    waits, config_mod.REPLACE_WAIT_S = config_mod.REPLACE_WAIT_S, 0.1
    try:
        for n in range(5):
            st.signed_in(eve)
            await st._stop_sign_ins()
        assert ["sign-ins.json could not be written" in x for x in logged] == [True], logged
        assert st.signins.last(eve)
        os.rmdir(path)   # ... said again when it had worked in between
        await st._stop_sign_ins()
        assert "eve" in file()["accounts"] and len(logged) == 1, logged
        os.remove(path)
        os.mkdir(path)
        await st._stop_sign_ins()
        assert len(logged) == 2, logged
    finally:
        config_mod.REPLACE_WAIT_S = waits
        os.rmdir(path)
    # never more than is read again: the oldest ones go
    with mock.patch.object(state_mod.signins, "FILE_MAX", 6000):
        names = [f"\u0131\u011f-{n:03d}" for n in range(300)]   # (six bytes each in the file)
        st, logged = make_state(d, users=[admin(), *(
            {"username": n, "source": "ldap", "role": "operator"} for n in names)])
        for n, name in enumerate(names):
            st.signins.note(name, "ldap", now - 1000 + n)
        await started(st, log=1)
        await st._stop_sign_ins()
        kept = list(file()["accounts"])
        assert 4500 < os.path.getsize(path) <= 6000, os.path.getsize(path)
        assert kept == names[-len(kept):] and len(kept) > 100, (len(kept), kept[:2])
        # (who was left out signed in then at the latest: not gone for longer than that)
        left = now - 1000 + 299 - len(kept)
        assert abs(file()["recorded"]["from"] - left) <= 1, (file()["recorded"], left)
        st, logged = make_state(d, users=[admin(), *(
            {"username": n, "source": "ldap", "role": "operator"} for n in names)])
        st.read_audit = lambda: []
        await st.load_sign_ins()
        assert not logged and st.signins._last[names[-1]] == int(now - 1000 + 299), logged
        first = st.config.get_user(names[0])
        assert st.signins.last(first) is None and st.signins.absent(first, left - 5) is False
        assert st.signins.absent(first, left + 5) is True
        await st._stop_sign_ins()
    print("the sign-ins outlive the audit log: account and time, for this account only  OK")


def test_sign_ins_kept():
    run(_sign_ins_kept)


async def _sign_ins_gap(d: str) -> None:
    """An older release ran in between: it writes sign-ins to the audit log only."""
    day, now = 86400, time.time()
    people = [{"username": n, "source": "ldap", "role": "operator"} for n in ("old", "new", "mia")]
    path = os.path.join(d, "sign-ins.json")

    def stamp(days):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - days * day))

    async def start(records, until=40, begun=300, more=None):
        """The file ends `until` days ago; the audit log has these (days, action, user)."""
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"accounts": {"old": now - 100 * day, "new": now - 50 * day},
                       "since": {"ldap": now - 290 * day}, **({"recorded": {
                           "from": now - begun * day, "until": now - until * day}}
                           if until is not None else {}), **(more or {})}, fh)
        st, logged = make_state(d, users=[admin(), *people], external_users_expire_days=60)
        st.read_audit = lambda: [{"time": stamp(days), "action": action, "user": user,
                                  "detail": "operator, ldap"} for days, action, user in records]
        await st.load_sign_ins()
        await st._stop_sign_ins()
        assert not logged, logged
        return st, [u.username for u in st.signins.expired(st.config.users, 60)], [
            u.username for u in st.config.users
            if aitokens.owner_rests(st, u, now - 200 * day, 30)]

    # the audit log goes back to before the file's end: whoever isn't in there did not sign in
    log = [(1, "mapping_edit", "admin"), (20, "login", "new"), (41, "mapping_edit", "admin")]
    st, gone, resting = await start(log)
    assert (gone, resting) == (["old", "mia"], ["old", "mia"]), (gone, resting)
    assert abs(st.signins.began - (now - 300 * day)) < 2
    # it was rotated since: somebody may have signed in between, and nobody can tell
    st, gone, resting = await start(log[:2])
    assert (gone, resting) == ([], []), (gone, resting)
    assert abs(st.signins.began - (now - 20 * day)) < 2
    assert st.signins.last(st.config.get_user("old")), "still shown as the last one known"
    with open(path, encoding="utf-8") as fh:
        kept = json.load(fh)
    assert abs(kept["recorded"]["from"] - (now - 20 * day)) < 2 and abs(
        kept["since"]["ldap"] - (now - 20 * day)) < 2, kept   # (and so at the next start)
    # ... until they have been on record for so long again
    with mock.patch.object(time, "time", lambda: now + 11 * day):
        users = st.config.users
        assert [u.username for u in users if aitokens.owner_rests(st, u, 1.0, 30)] \
            == ["old", "new", "mia"]
        assert st.signins.expired(users, 60, now + 39 * day) == []
        assert [u.username for u in st.signins.expired(users, 60, now + 41 * day)] \
            == ["old", "new", "mia"]
    # a file that doesn't say until when: from the log's first record, or from now on
    for records in ([], log[:1]):
        st, gone, resting = await start(records, None)
        assert (gone, resting) == ([], []), (records, gone, resting)
    # an empty log (a quiet server's records grew too old and went) is no gap, nor is less than
    # a day (killed after the last write, the log flooded since): nobody who is away comes back
    for records, until in (([], 40), ([], 0), ([(0.01, "mapping_edit", "admin")], 0.05),
                           ([(3.1, "mapping_edit", "admin")], 4)):
        st, gone, resting = await start(records, until)
        assert (gone, resting) == (["old", "mia"], ["old", "new", "mia"]), (until, gone, resting)
        assert abs(st.signins.began - (now - 300 * day)) < 2
    st, gone, resting = await start([(2.9, "mapping_edit", "admin")], 4)
    assert (gone, resting) == ([], []), (gone, resting)
    # a first record of a clock that wasn't set yet covers nothing
    st, gone, resting = await start([*log[:2], (now / day - 1, "mapping_edit", "admin")])
    assert (gone, resting) == ([], []) and st.signins.began > now - 21 * day, (gone, resting)
    # one rule for the tokens' rest and the accounts' removal: a kind of sign-in counts from its
    # first one on record on (a release before didn't write them all down) ...
    os.remove(path)
    st, logged = make_state(d, users=[admin(), *people, {
        "username": "sso", "source": "oidc", "role": "operator"}], external_users_expire_days=30)
    st.read_audit = lambda: [{"time": stamp(days), "action": action, "user": user,
                              "detail": "operator, ldap"} for days, action, user in
                             ((5, "login", "new"), (200, "mapping_edit", "admin"))]
    await st.load_sign_ins()

    def away(days, at=0.0):
        with mock.patch.object(time, "time", lambda: now + at * day):
            rest = [u.username for u in st.config.users if aitokens.owner_rests(st, u, 1.0, days)]
            gone = [u.username for u in st.signins.expired(st.config.users, days, now + at * day)]
        assert rest == gone, (days, at, rest, gone)
        return rest
    assert away(3) == ["old", "new", "mia"]
    assert away(30) == [] and away(30, 24) == [] and away(30, 26) == ["old", "new", "mia"]
    # ... and one that has none from this release's first start on: it writes them all down
    assert away(30, 29) == ["old", "new", "mia"] and away(30, 31) == ["old", "new", "mia", "sso"]
    st.signins.note("other", "oidc")   # (somebody else's first one changes nothing)
    assert away(30, 31) == ["old", "new", "mia", "sso"]
    print("a gap in what is on record: nobody rests or is removed for it  OK")


def test_sign_ins_gap():
    run(_sign_ins_gap)


async def _sign_ins_clock(d: str) -> None:
    """The clock once ran five years ahead: what it wrote then counts nowhere."""
    day, now, real = 86400, time.time(), time.time
    ahead = now + 5 * 365 * day
    path = os.path.join(d, "sign-ins.json")
    people = [{"username": n, "source": "ldap", "role": "operator"} for n in ("lu", "mia")]

    def at(days):
        return mock.patch.object(time, "time", lambda: real() + days * day)

    def resting(st):
        return [u.username for u in st.config.users
                if u.source == "ldap" and aitokens.owner_rests(st, u, 0, 30)]

    async def start(records=(), file=None):
        if file is not None:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(file, fh)
        st, logged = make_state(d, users=[admin(), *people])
        st.read_audit = lambda: [{"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                                  "action": "login", "user": user, "detail": "operator, ldap"}
                                 for t, user in records]
        await st.load_sign_ins()
        assert not logged, logged
        return st

    def file():
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    log = [(now - 40 * day, "lu"), (now - 100 * day, "mia")]
    # in the audit log, the newest or the oldest record
    for records in ([(ahead, "lu"), *log], [*log, (ahead, "lu")]):
        if os.path.exists(path):
            os.remove(path)
        st = await start(records)
        lu = st.config.get_user("lu")
        assert resting(st) == ["lu", "mia"] and abs(st.signins.last(lu) - log[0][0]) < 2
        assert abs(st.signins.began - (now - 100 * day)) < 2
        await st._stop_sign_ins()
    # in the file: an account's, a kind's, from when and until when it goes
    kept = file()
    st = await start(log, {"accounts": {"lu": ahead, "mia": now - 100 * day},
                           "since": {"ldap": ahead, "local": ahead, "oidc": ahead},
                           "recorded": {"from": ahead, "until": ahead}})
    assert resting(st) == ["lu", "mia"], resting(st)
    await st._stop_sign_ins()
    assert file()["accounts"] == kept["accounts"], (file(), kept)
    assert all(t <= time.time() for t in file()["since"].values()), file()
    # while it runs: the clock is set right after somebody signed in; the next one counts
    with at(1825):
        os.remove(path)
        st = await start()
        st.signed_in(st.config.get_user("lu"))
        await st._stop_sign_ins()
        assert not resting(st)
    lu = st.config.get_user("lu")
    assert st.signins.last(lu) is None and not resting(st)   # (nothing is on record yet)
    st.signed_in(lu)
    assert abs(st.signins.last(lu) - now) < 60, st.signins.last(lu)
    with at(31):
        assert resting(st) == ["lu", "mia"], "the rule never applied again"
        await st._stop_sign_ins()
    assert abs(file()["accounts"]["lu"] - now) < 60 and file()["recorded"]["from"] < now + 60
    # (an assistant token made then shows no sign-in either)
    with at(31):
        assert aitokens.owner_rests(st, lu, now + 1825 * day, 30) is True
        assert aitokens.owner_rests(st, lu, now + 20 * day, 30) is False
    print("a clock that ran ahead: its times count nowhere, the next sign-in does  OK")


def test_sign_ins_clock():
    run(_sign_ins_clock)


async def _orphan_traces_and_trims(d: str) -> None:
    st, logged = make_state(d)
    os.makedirs(st.traces_dir, exist_ok=True)
    # a "trace" of no mapping that is a non-empty folder can't be removed: skipped, the
    # file next to it goes
    stuck = os.path.join(st.traces_dir, "gone0000001-x.log")
    os.makedirs(os.path.join(stuck, "inner"))
    with open(os.path.join(st.traces_dir, "gone0000002-y.log"), "wb") as fh:
        fh.write(b"x" * 10)
    st.prune_orphan_traces()
    assert os.path.isdir(stuck)
    assert not os.path.exists(os.path.join(st.traces_dir, "gone0000002-y.log"))
    assert any(x.startswith("removed 1 trace file(s)") for x in logged), logged
    # a per-mapping log trim that fails is logged, and maintenance goes on
    os.makedirs(st.logs_dir, exist_ok=True)
    path = os.path.join(st.logs_dir, "a00000000099.log")
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 400 * 86400))
    new = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{old} old line\n" * 50 + f"{new} new line\n")
    os.makedirs(path + ".tmp")  # (where the trim writes its copy)
    st.config.log_max_age_days = 1
    await st.run_log_maintenance()
    assert any(x.startswith("log maintenance error on a00000000099.log: ") for x in logged), \
        logged
    with open(path, encoding="utf-8") as fh:
        assert fh.read().count("old line") == 50, "a failed trim changed the file"
    print("trace / log maintenance: what can't be removed is skipped; a failed trim is "
          "logged  OK")


def test_orphan_traces_and_trims():
    run(_orphan_traces_and_trims)


async def _admin_tls_off_on_network(d: str) -> None:
    st, logged = make_state(d)
    st.admin_guard = types.SimpleNamespace(ssl=object())
    st.admin_served = ("192.0.2.10", 8443)
    assert st.use_admin_tls(tlsreload.Prepared()) is True
    assert st.admin_guard.ssl is None
    assert "admin UI: TLS is off now, new connections use plain HTTP" in logged
    assert any(x.startswith("WARNING: admin UI is bound to a network address over plain HTTP")
               for x in logged), logged
    # not usable: the context in use stays
    st.admin_guard.ssl = "ctx"
    assert st.use_admin_tls(tlsreload.Prepared(error="bad key")) is False
    assert st.admin_guard.ssl == "ctx"
    print("admin UI TLS switched off on a network address: plain HTTP warned about  OK")


def test_admin_tls_off_on_network():
    run(_admin_tls_off_on_network)


# ---------------------------------------------------------------- live settings
async def _live_edges(d: str) -> None:
    st, logged = make_state(d, can_buses=[{"id": BUS, "name": "edge", "adapter": {
        "backend": "sim", "channel": "s2n-state-edges"}, "bus": {"bitrate": 125000}}])
    assert await live.can_settings_live(st, BUS, None, None) is False
    assert await live.can_settings_live(st, "nobus0000000", None, {"bitrate": 1}) is False
    assert await live.can_settings_live(st, BUS, None, {"bitrate": 125000,
                                                        "no_such_key": 1}) is False
    assert not live.live_changes(st), "nothing changed, nothing is live"
    # shutdown: live changes that can't be listed are said, and the shutdown goes on
    saved_layer = st.saved
    st.saved = None
    try:
        assert live.note_dropped(st) == 0
    finally:
        st.saved = saved_layer
    assert any(x.startswith("live settings: the live changes could not be listed: ")
               for x in logged), logged
    # clashes of a config too broken to compare name no partner
    broken = AppConfig.from_dict({"mappings": [{"name": "x", "serial": {"port": "/dev/a"}}]})
    broken.mappings[0].serial = None
    assert live._partners(broken, set(), live.live_changes(st)) == []
    print("live: CAN adapter settings not a dict / no bus / unchanged; shutdown listing "
          "fails; a broken config's clashes  OK")


def test_live_edges():
    run(_live_edges)


# ---------------------------------------------------------------- log files
def test_log_file_edges():
    """all.log's rotation and the audit log where their files are not what they expect."""
    import logging

    d = tempfile.mkdtemp(prefix="s2n-logs-")
    try:
        # no backups kept: Python's own rollover (nothing is moved, the file is reopened)
        base = os.path.join(d, "plain.log")
        h = state_mod.RetainingFileHandler(base, maxBytes=10, backupCount=0,
                                             encoding="utf-8")
        h.emit(logging.LogRecord("t", logging.INFO, "", 0, "x" * 20, None, None))
        h.doRollover()
        assert h.stream is not None and not os.path.exists(base + ".1")
        h.close()
        with open(base, encoding="utf-8") as fh:
            assert fh.read() == "x" * 20 + "\n"
        # rotating a file that is not there (never written): nothing to move aside
        base = os.path.join(d, "never.log")
        h = state_mod.RetainingFileHandler(base, maxBytes=10, backupCount=2, delay=True,
                                           encoding="utf-8")
        h.doRollover()
        assert not os.path.exists(base + ".1") and not os.path.exists(base)
        assert h.first is None and h._failing is False
        h.close()
        # a backup that can't be replaced: all.log is put back and written on, said once
        base = os.path.join(d, "all.log")
        with open(base, "w", encoding="utf-8") as fh:
            fh.write("2026-01-01 00:00:00 first\n")
        with open(base + ".1", "w", encoding="utf-8") as fh:
            fh.write("older\n")
        os.makedirs(os.path.join(base + ".2", "in-the-way"))
        h = state_mod.RetainingFileHandler(base, maxBytes=10, backupCount=2, delay=True,
                                           encoding="utf-8")
        h.doRollover()
        h.doRollover()   # (failing again: no second note)
        h.close()
        with open(base, encoding="utf-8") as fh:
            text = fh.read()
        assert text.startswith("2026-01-01 00:00:00 first\n"), text
        assert text.count("all.log could not be rotated") == 1, text
        assert not os.path.exists(base + ".rotating")
        with open(base + ".1", encoding="utf-8") as fh:
            assert fh.read() == "older\n"
        # the audit log is a folder: the record is still returned, nothing raised
        os.makedirs(os.path.join(d, "audit-dir"))
        fields = state_mod.write_audit_record(os.path.join(d, "audit-dir"), "1.2.3.4",
                                              "act\tion", "detail\nline")
        assert fields[1:4] == ["1.2.3.4", "act ion", "detail line"], fields
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("log files: no backups kept, nothing to rotate, a backup in the way (all.log put "
          "back, said once), an audit log that is a folder  OK")


def test_log_trim_edges():
    d = tempfile.mkdtemp(prefix="s2n-trim-")
    try:
        path = os.path.join(d, "m.log")
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 40 * 86400))
        new = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        lines = [f"{old} old {i}\n" for i in range(40)] + [f"{new} new {i}\n" for i in range(3)]
        with open(path, "w", encoding="utf-8", newline="\n") as fh:  # (LF: byte offsets)
            fh.writelines(lines)
        size = os.path.getsize(path)
        # a size cut that lands right after a line feed keeps from there
        cut_bytes = int(len("".join(lines[-3:]).encode()) / state_mod.LOG_TRIM_TO) + 1
        # (a cutoff before every line, as the product never passes 0: Windows'
        # localtime() refuses the times before 1970 the trim derives from it)
        assert state_mod._trim_log_file(path, time.time() - 400 * 86400, cut_bytes) is True
        with open(path, encoding="utf-8") as fh:
            kept = fh.read()
        assert kept and kept.endswith(lines[-1]) and os.path.getsize(path) < size, kept
        assert kept.splitlines()[0].split(" ", 2)[2].startswith(("old", "new")), kept
        # every line too old, none of the last kept: the file is emptied of them
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.writelines(lines[:40])
        assert state_mod._trim_log_file(path, time.time() - 86400, 10 ** 9) is True
        assert os.path.getsize(path) == 0
        # a file that is gone: nothing to do
        assert state_mod._trim_log_file(os.path.join(d, "gone.log"), time.time(), 10) is False
        # _line_start: the file's start, an offset right after a line feed is a line's start
        with open(os.path.join(d, "x"), "wb") as fh:
            fh.write(b"ab\ncd\n")
        with open(os.path.join(d, "x"), "rb") as fh:
            assert state_mod._line_start(fh, 0) == 0 and state_mod._line_start(fh, 3) == 3
            assert state_mod._line_start(fh, 4) == 6
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("log trims: a cut after a line feed, every line too old, a file that is gone  OK")


async def _expire_save_fails(d: str) -> None:
    st, logged = make_state(d, external_users_expire_days=EXPIRE,
                            users=[admin(), {"username": "dir-user", "source": "ldap",
                                             "role": "viewer"}])
    st.signins.loaded = True
    st.signins.note("dir-user", "ldap", when=time.time() - (EXPIRE + 5) * 86400)
    if not POSIX or ROOT:
        print("SKIP: removing unused LDAP accounts when config.json can't be written (POSIX)")
        return
    before = [u.username for u in st.config.users]
    os.chmod(st.data_dir, 0o500)
    try:
        assert await st.expire_external_accounts() == []
    finally:
        os.chmod(st.data_dir, 0o700)
    assert [u.username for u in st.config.users] == before, "a removal not saved stayed"
    assert any(x.startswith("could not save the removal of unused LDAP/OIDC accounts: ")
               for x in logged), logged
    gone = await st.expire_external_accounts()
    assert [u.username for u in gone] == ["dir-user"]
    assert [u["username"] for u in on_disk(st)["users"]] == ["admin"]
    # traces that can't be removed (a read-only folder) are skipped, not counted
    os.makedirs(st.traces_dir, exist_ok=True)
    with open(os.path.join(st.traces_dir, "gone0000003-z.log"), "wb") as fh:
        fh.write(b"z")
    os.chmod(st.traces_dir, 0o500)
    try:
        st.prune_orphan_traces()
    finally:
        os.chmod(st.traces_dir, 0o700)
    assert os.path.exists(os.path.join(st.traces_dir, "gone0000003-z.log"))
    assert not any(x.startswith("removed ") for x in logged), logged
    print("unused LDAP accounts: a removal that can't be saved is undone and logged; then "
          "done; traces that can't be removed are skipped  OK")


def test_expire_save_fails():
    run(_expire_save_fails)


def main():
    test_reload_file_problems()
    test_reload_sections()
    test_reload_mapping_fails()
    test_reload_admin_tls()
    test_account_requests()
    test_loops_go_on()
    test_files()
    test_sign_ins_kept()
    test_sign_ins_gap()
    test_orphan_traces_and_trims()
    test_admin_tls_off_on_network()
    test_live_edges()
    test_log_file_edges()
    test_log_trim_edges()
    test_expire_save_fails()
    print("\nPASS: the running state's housekeeping and reloads where something goes wrong")


if __name__ == "__main__":
    main()
