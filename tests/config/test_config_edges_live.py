"""config.json's writers, a reload, a restore and "back to default" next to what else is going
on: a timed capture, a mapping that can't start, a save under way, another language (in
this process; the servers of the mappings listen on free ports).

Checked here:
  * edit_config: a change that can't be compared (a value nested too deeply) is undone, and
    the next change works; text config.json can't hold is refused (400), not a 500;
  * a reload of a file without a running capture's end, and a restore of a backup made
    during a capture that has ended since: the mapping keeps running with its clients, the
    capture goes on / stays ended; a mapping new in the file begins no capture;
  * back to default of one mapping names only its own failure; a reload does not call a
    mapping that can't start "started again";
  * a reload's live-change event in a CAN bus's history;
  * Settings -> Reload in Turkish: one Turkish text on the page, English in all.log and the
    audit log; the command line's answer;
  * unused LDAP/OIDC accounts: none removed by a system clock stepped ahead; their saved
    console commands go with them, and come back when the removal can't be saved;
  * the look for outside edits of config.json during ser2netweb's own save;
  * the change history without a usable temporary folder; a mapping restored from a version
    of before the data folder moved finds its TLS files.

Run: python3 tests/config/test_config_edges_live.py
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, _close_loggers, cookies
from tests._server import free_port

from ser2netweb import accounts, changes, live, storage
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.reload import reload_config
from ser2netweb.state import AppState
from ser2netweb.web import selfsigned
from ser2netweb.web.auth import hash_password, hash_token

A, B, C, D = "a00000000001", "b00000000001", "c00000000001", "d00000000001"
BUS = "e00000000001"
PW, CSRF, TOKEN = "config-edges-pass-1", "config-edges-csrf", "s2n_config-edges"
HASH = hash_password(PW)
changes.SUMMARY_WAIT_S = 60.0   # (a loaded machine: the listing waits for its summaries)


def mapping(mid: str, name: str, port: int, enabled: bool = True) -> dict:
    return {"id": mid, "name": name, "enabled": enabled,
            "serial": {"port": f"/dev/s2n-none-{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": port}}


def config(**over) -> dict:
    return {"users": [{"username": "admin", "password_hash": HASH,
                       "role": "admin", "pwd_version": 1}],
            "api_tokens": [{"id": "00000000000000e3", "name": "root", "role": "admin",
                            "sha256": hash_token(TOKEN), "created": time.time(),
                            "expires": 0}], **over}


def make_state(d: str, **over) -> tuple[AppState, list[str]]:
    store = ConfigStore(os.path.join(d, "config.json"))
    cfg = AppConfig.from_dict(config(**over))
    store.save(cfg)
    st = AppState(store, cfg)
    logged: list[str] = []
    st.log = logged.append   # type: ignore[method-assign]
    return st, logged


def run(coro_fn) -> None:
    d = tempfile.mkdtemp(prefix="s2n-cedge-")
    try:
        asyncio.run(coro_fn(d))
    finally:
        _close_loggers()
        shutil.rmtree(d, ignore_errors=True)


def read(st: AppState) -> str:
    with open(st.store.path, encoding="utf-8") as fh:
        return fh.read()


def write(st: AppState, doc) -> None:
    with open(st.store.path, "w", encoding="utf-8") as fh:
        fh.write(doc if isinstance(doc, str) else json.dumps(doc))


def api(a: App, method: str, path: str, body=None):
    return a.call(method, "/api/v1" + path, headers={"Authorization": f"Bearer {TOKEN}"},
                  json_body=body)


def sign_in(a: App, lang: str = "") -> dict:
    st, h, _b = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                       fields={"username": "admin", "password": PW, "_csrf": CSRF})
    assert st == 303, st
    return {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"
                      + (f"; ser2net_lang={lang}" if lang else "")}


async def set_days(st: AppState, days: int) -> None:
    async with st.edit_config():
        st.config.trace_max_age_days = days


# ---------------------------------------------------------------- edit_config
async def _uncomparable(d: str) -> None:
    st, _logged = make_state(d, mappings=[mapping(A, "A", free_port(), False)])
    before = st.config.get_mapping(A).to_dict()
    deep: dict = {}
    for _i in range(100_000):   # (deeper than any interpreter's to_dict() goes)
        deep = {"a": deep}
    real = st._layers
    calls = []

    def layers():   # (the change is made: comparing it fails, as with such a value)
        calls.append(1)
        if len(calls) == 2:
            raise RecursionError("maximum recursion depth exceeded")
        return real()
    st._layers = layers   # type: ignore[method-assign]
    try:
        async with st.edit_config():
            st.config.get_mapping(A).name = "refused"
    except RecursionError:
        pass
    else:
        raise AssertionError("the failed comparison was not raised")
    assert st.config.get_mapping(A).to_dict() == before, "a refused change stayed"
    st._layers = real   # type: ignore[method-assign]
    try:
        async with st.edit_config():
            st.config.get_mapping(A).serial.match = {"serial_number": deep}
    except Exception:   # (RecursionError, or a refusal)
        pass
    while deep:   # (freed level by level)
        deep = deep.pop("a")
    assert st.config.get_mapping(A).to_dict() == before, "a refused change stayed"
    await set_days(st, 9)
    assert json.loads(read(st))["trace_max_age_days"] == 9
    print("edit_config: a change whose comparison fails is undone, the next one works  OK")


def test_uncomparable() -> None:
    run(_uncomparable)


def test_unstorable_text() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        before = read(a.state)
        st, _h, body = api(a, "POST", "/bootenv/profiles",
                           {"name": "p", "type": "uboot", "vars": {"a": "x\ud800y"}})
        assert st == 400 and "can't be stored" in body, (st, body)

        async def block() -> str:   # (a block that measures the text itself)
            try:
                async with a.state.edit_config():
                    a.state.config.console_library["shared"].append({"send": "x\ud800y"})
                    "x\ud800y".encode("utf-8")
            except ValueError as e:
                return f"{type(e).__name__}: {e}"
            return "accepted"
        got = a.loop.run_until_complete(block())
        assert got.startswith("ConfigError: console_library.shared[0].send has a"), got
        assert read(a.state) == before \
            and not a.state.config.console_library["shared"]
    print("text config.json can't hold: 400 naming where it is, nothing changed  OK")


# ---------------------------------------------------------------- a timed capture
async def _reload_capture(d: str) -> None:
    st, _logged = make_state(d, mappings=[mapping(A, "A", free_port())])
    managed = read(st)   # (what a configuration tool writes every time)
    await st.supervisor.start_all(st.config)
    try:
        runner = st.supervisor.get_runner(A)
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", st.config.get_mapping(A).network.port)
        await st.captures.begin(A, 3600, "op")
        until = st.config.get_mapping(A).options.trace_until
        doc = json.loads(managed)
        new = mapping(D, "D", free_port(), False)
        new["options"] = {"trace_until": time.time() + 3600}
        doc["mappings"].append(new)
        write(st, doc)
        ok, text = await reload_config(st, "SIGHUP")
        assert ok and text == "mappings added: D", text
        assert st.supervisor.get_runner(A) is runner, "the captured mapping was restarted"
        for layer in (st.config, st.saved):
            assert layer.get_mapping(A).options.trace_until == until, "the capture ended"
            assert layer.get_mapping(D).options.trace_until == 0, "a file began a capture"
        try:
            got = await asyncio.wait_for(reader.read(1), 0.3)
            raise AssertionError(f"the client was disconnected: {got!r}")
        except asyncio.TimeoutError:
            pass
        writer.close()
        # one the file does change restarts, and its capture goes on
        doc["mappings"][0]["options"] = {"idle_timeout_s": 77}
        write(st, doc)
        ok, text = await reload_config(st, "SIGHUP")
        assert ok and "mappings changed (restarted): A" in text, text
        assert st.config.get_mapping(A).options.trace_until == until
    finally:
        await st.supervisor.stop_all()
    print("reload during a capture: an unchanged mapping keeps its runner and client, the "
          "capture goes on; a new mapping begins none  OK")


def test_reload_capture() -> None:
    run(_reload_capture)


def test_restore_capture() -> None:
    with App(config(mappings=[mapping(A, "A", free_port())])) as a:
        st, rl = a.state, a.loop.run_until_complete
        rl(st.write_config())
        rl(st.supervisor.start_all(st.config))
        rl(st.captures.begin(A, 3600))
        rl(set_days(st, 11))
        backup = st.store.backup_names()[0]
        rl(set_days(st, 12))
        rl(st.captures.end(A, user="op"))
        rl(set_days(st, 13))
        runner = st.supervisor.get_runner(A)
        code, _h, body = a.call("POST", "/settings/backups/restore", headers=sign_in(a),
                                fields={"name": backup, "_csrf": CSRF})
        assert code == 303, (code, body[-300:])
        assert st.config.trace_max_age_days == 11, "not restored"
        assert not st.config.get_mapping(A).options.trace_until, "the old capture began again"
        assert st.supervisor.get_runner(A) is runner, "an unchanged mapping was restarted"
        assert not json.loads(read(st))["mappings"][0]["options"].get("trace_until")
    print("restore of a backup made during a capture that ended since: the mapping keeps "
          "running, nothing is captured  OK")


# ---------------------------------------------------------------- whose failure it is
async def _failures(d: str) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        st, _logged = make_state(d, mappings=[mapping(B, "B", free_port()),
                                              mapping(C, "C", busy.getsockname()[1])])
        await st.supervisor.start_all(st.config)
        try:
            async with st.edit_config():
                st.config.get_mapping(B).options.idle_timeout_s = 77
            out = await live.revert(st, mappings=[B])
            assert out.changed and out.failed == [], out.failed
            async with st.edit_config():
                st.config.get_mapping(C).options.idle_timeout_s = 77
            out = await live.revert(st, mappings=[C])
            assert len(out.failed) == 1 and out.failed[0].startswith("C: "), out.failed
            ok, text = await reload_config(st, "SIGHUP")
            assert ok and "started again" not in text and "not running: C: " in text, text
        finally:
            await st.supervisor.stop_all()
    print("back to default names its own failures only; a mapping that can't start is not "
          "\"started again\"  OK")


def test_failures() -> None:
    run(_failures)


# ---------------------------------------------------------------- a CAN bus's history
async def _can_event(d: str) -> None:
    st, _logged = make_state(d, can_buses=[{
        "id": BUS, "name": "lab", "enabled": False,
        "adapter": {"backend": "sim", "channel": "s2n-cedge"},
        "bus": {"bitrate": 125000, "listen_only": True}}])
    await st.history.start()
    try:
        store = await st.history.ensure(f"c-{BUS}")
        got: list[tuple] = []
        real = store.event

        def event(what, user="", sid=0, **kw):
            got.append((what, user, kw))
            return real(what, user, sid, **kw)
        store.event = event
        doc = json.loads(read(st))
        doc["can_buses"][0]["bus"]["bitrate"] = 250000
        write(st, doc)
        ok, text = await reload_config(st, "SIGHUP")
        assert ok and "CAN buses changed: lab" in text, text
        found = [(user, {k: v for k, v in kw.items() if k not in ("ts", "mono_ns")})
                 for what, user, kw in got if what == "live-change"]
        assert found == [("SIGHUP", {"change": "changed", "sections": ["bus"],
                                     "via": "reload"})], found
    finally:
        await st.can.stop_all()
        await st.history.close()
    print("reload: a CAN bus it changes gets a live-change (what, via) in its history  OK")


def test_can_event() -> None:
    run(_can_event)


# ---------------------------------------------------------------- languages
def test_languages() -> None:
    with App(config(mappings=[mapping(A, "A", 4001, False), mapping(B, "B", 4002, False)])) as a:
        st = a.state
        a.loop.run_until_complete(st.write_config())
        head = sign_in(a, "tr")

        def reload_page() -> tuple[str, str, str]:
            n = len(a.lines)
            code, _h, body = a.call("POST", "/settings/config/reload", fields={"_csrf": CSRF},
                                    headers=head)
            if code == 303:
                body = a.call("GET", "/settings", headers=head)[2]
            text = html.unescape(re.sub(r"<[^>]+>", "", body.replace("<wbr>", "")))
            shown = [" ".join(ln.split()) for ln in text.splitlines()
                     if "config.json yeniden" in ln and ": " in ln]
            with open(st.audit_path, encoding="utf-8") as fh:
                audit = [ln for ln in fh.read().splitlines() if "\tconfig_reload" in ln][-1]
            log = [ln for ln in a.lines[n:] if "reloaded (Settings)" in ln]
            assert shown and len(log) == 1, (code, shown, log)
            return shown[0], log[0], audit

        doc = json.loads(read(st))
        doc["mappings"][0]["name"] = "A2"
        write(st, doc)
        page, log, audit = reload_page()
        assert "değişen (yeniden başlatılan) eşlemeler: A2" in page, page
        assert "reloaded" not in page, page
        assert log == "config.json reloaded (Settings): mappings changed (restarted): A2", log
        assert "Settings: mappings changed (restarted): A2" in audit, audit
        # refused: a clash, worded by the validation
        doc["mappings"][1]["network"]["port"] = 4001
        write(st, doc)
        page, log, audit = reload_page()
        assert "aynı TCP portunu kullanıyor" in page and "both use" not in page, page
        for text in (log, audit):
            assert "both use TCP port" in text and "kullanıyor" not in text, text
        # no JSON object, no accounts
        write(st, "[]")
        page, log, _audit = reload_page()
        assert "geçerli bir yapılandırma değil" in page, page
        assert "is not a valid configuration: not a JSON object" in log, log
        doc["mappings"][1]["network"]["port"] = 4002
        doc.pop("users")
        write(st, doc)
        page, log, _audit = reload_page()
        assert "kullanıcı hesabı yok" in page and "it has no user accounts" in log, (page, log)
        # the command line's answer says it whole
        ok, text = a.loop.run_until_complete(st._apply_account_request({"action": "reload"}))
        assert not ok and text.startswith("config.json not reloaded: it has no user") \
            and text.endswith(" — the running configuration is kept"), text
    print("reload in Turkish: one Turkish text on the page, English in all.log and the audit "
          "log; the command line's answer as before  OK")


# ---------------------------------------------------------------- unused accounts
def library(*names: str) -> dict:
    return {"users": {n: [{"id": f"{i:016x}", "kind": "command", "name": "x", "send": "y"}]
                      for i, n in enumerate(names, 1)}}


async def _expiry(d: str) -> None:
    users = config()["users"] + [
        {"username": n, "password_hash": "", "role": "operator", "source": "ldap",
         "pwd_version": 1} for n in ("ali", "jdoe")]
    st, _logged = make_state(d, users=users, external_users_expire_days=30,
                             console_library=library("admin", "ali", "jdoe"))
    day = 86400
    st.signins.loaded = True
    st.signins.note("ali", "ldap")
    st.signins.note("jdoe", "ldap", time.time() - 5 * day)
    storage.now()
    ahead = time.time() + 60 * day
    with mock.patch.object(time, "time", lambda: ahead):
        gone = await st.expire_external_accounts()
    assert gone == [], f"a clock stepped ahead removed {[u.username for u in gone]}"
    st.signins._last["jdoe"] = st.signins._folded["jdoe"] = time.time() - 40 * day
    # a removal that can't be saved: all as it was
    with mock.patch.object(st.store, "save", side_effect=OSError(28, "No space left")):
        assert await st.expire_external_accounts() == []
    assert sorted(st.config.console_library["users"]) == ["admin", "ali", "jdoe"]
    gone = await st.expire_external_accounts()
    assert [u.username for u in gone] == ["jdoe"], gone
    assert sorted(json.loads(read(st))["console_library"]["users"]) == ["admin", "ali"]
    # a list an earlier release left behind does not reach an account made by the CLI
    st.config.console_library["users"]["old"] = library("old")["users"]["old"]
    ok, text = await st._apply_account_request({
        "action": "set_password", "username": "old", "password_hash": HASH})
    assert ok and st.config.get_user("old") is not None, text
    assert "old" not in st.config.console_library["users"], "another account's commands"
    print("unused LDAP accounts: none removed by a clock stepped ahead; the console commands "
          "go with the account  OK")


def test_expiry() -> None:
    assert accounts   # (its requests: _apply_account_request)
    run(_expiry)


# ---------------------------------------------------------------- outside edits
async def _own_save(d: str) -> None:
    st, logged = make_state(d)
    real = st.store.changed_on_disk
    looking, saved = threading.Event(), threading.Event()
    looks = []

    def look():
        """The first look falls between a save's rename and its note of it."""
        looks.append(1)
        if len(looks) > 1:
            return real()
        looking.set()
        assert saved.wait(30)
        return time.time()
    st.store.changed_on_disk = look   # type: ignore[method-assign]
    task = asyncio.ensure_future(st.check_config_file(now=1e9))
    assert await asyncio.to_thread(looking.wait, 30)
    await set_days(st, 12)
    saved.set()
    await task
    assert not [x for x in logged if "outside" in x], logged
    write(st, json.dumps(json.loads(read(st))))   # (another layout: an outside edit)
    await st.check_config_file(now=2e9)
    await st.check_config_file(now=3e9)
    assert len([x for x in logged if "was changed outside ser2netweb" in x]) == 1, logged
    print("the look for outside edits: ser2netweb's own save is none, a real one is said "
          "once  OK")


def test_own_save() -> None:
    run(_own_save)


# ---------------------------------------------------------------- the change history
def test_no_temp_folder() -> None:
    with App(config()) as a:
        for days in (3, 4, 5):
            a.loop.run_until_complete(set_days(a.state, days))
        with mock.patch.object(changes.tempfile, "TemporaryFile",
                               side_effect=FileNotFoundError(2, "No usable temporary "
                                                                "directory found")):
            st, _h, body = api(a, "GET", "/config/versions")
        assert st == 200, (st, body)
        assert any("the summaries' process could not be started" in x for x in a.lines), a.lines
    print("change history without a temporary folder: worked out in a thread  OK")


async def _moved_tls(d: str) -> None:
    tls = os.path.join(d, "tls")
    os.makedirs(tls)
    selfsigned.generate(os.path.join(tls, "cert.pem"), os.path.join(tls, "key.pem"))
    st, logged = make_state(d, mappings=[mapping(A, "A", free_port(), False)])
    old = json.loads(read(st))
    old["mappings"][0]["network"].update(tls=True, tls_cert="/old/data/tls/cert.pem",
                                         tls_key="/old/data/tls/key.pem")
    version = "config-20260101T000000Z.json"
    with open(os.path.join(st.store.backup_dir, version), "w", encoding="utf-8") as fh:
        json.dump(old, fh)
    out = await changes.restore(st, version, changes.MAPPING, A, role="admin")
    net = st.config.get_mapping(A).network
    assert out.changed and net.tls_cert == os.path.join(tls, "cert.pem"), net.tls_cert
    assert [x for x in logged if x.startswith("mapping 'A': tls_cert: ")], logged
    print("restore of one mapping from before the data folder moved: its TLS files are "
          "found  OK")


def test_moved_tls() -> None:
    run(_moved_tls)


def main() -> None:
    test_uncomparable()
    test_unstorable_text()
    test_reload_capture()
    test_restore_capture()
    test_failures()
    test_can_event()
    test_languages()
    test_expiry()
    test_own_save()
    test_no_temp_folder()
    test_moved_tls()
    print("\nPASS: config.json's writers, reloads and restores next to what else goes on")


if __name__ == "__main__":
    main()
