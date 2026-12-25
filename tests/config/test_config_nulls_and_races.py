"""config.json written by hand or by a tool: values left out as null, copies, and an edit that
comes while ser2netweb saves.

  * null in a protective switch that is on by default (login required, the certificate and
    host name checks), in serial.exclusive and network.tcp_keepalive reads as the default,
    with a load note; null in a switch that is off by default stays off, without one;
  * a login in the second of two URLs written without a space between them isn't shown;
  * an LDAP server typed as "ldaps..." without a scheme counts as TLS, with a load note;
  * a CAN bus copied with its id gets one no other bus has, also not one after it;
  * "changed" of a PUT's answer sent back is no unknown setting;
  * a config.json put in place while a save is under way is kept in backups/ and reported;
  * an account request and the expiry of unused accounts undo on any failure of the save;
  * a reload whose version can't be kept is applied all the same, a line it adds gets its
    event; an edit refuses an MQTT broker that is no host name;
  * all.log's rotation with an older file held open loses none of the others at the next try;
    half a surrogate pair in an audit record or a log line is written as its escape;
  * mapping_clashes says what serial_conflict and mqtt_clashes say one by one.

Run: python3 tests/config/test_config_nulls_and_races.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests import _server  # noqa: F401  (puts lib/ on sys.path)

from ser2netweb import config as c
from ser2netweb import live
from ser2netweb import state as state_mod
from ser2netweb.config import AppConfig, ConfigStore, MappingConfig, User
from ser2netweb.reload import reload_config
from ser2netweb.web.auth import hash_password


def test_null_switches():
    cfg = AppConfig.from_dict({
        "admin_ui": {"require_login": None, "proxy_hsts": None},
        "ldap": {"tls_verify": None, "start_tls": None}, "syslog": {"tls_verify": None},
        "updates": {"require_github_match": None},
        "mappings": [{"name": "m", "serial": {"port": "/dev/x", "exclusive": None},
                      "network": {"port": 4001, "tcp_keepalive": None, "read_only": None},
                      "mqtt": {"tls_check_hostname": None}}]})
    m = cfg.mappings[0]
    assert cfg.admin_ui.require_login is True and cfg.ldap.tls_verify is True
    assert cfg.syslog.tls_verify is True and cfg.updates.require_github_match is True
    assert m.serial.exclusive is True and m.network.tcp_keepalive is True
    assert m.mqtt.tls_check_hostname is True
    assert cfg.ldap.start_tls is False and m.network.read_only is False
    notes = "\n".join(cfg.load_notes)
    for name in ("admin_ui.require_login", "ldap.tls_verify", "syslog.tls_verify",
                 "updates.require_github_match", "serial.exclusive", "network.tcp_keepalive",
                 "mqtt.tls_check_hostname"):
        assert f"{name} null is read as true" in notes, (name, notes)
    assert "start_tls null" not in notes and "read_only null" not in notes, notes
    m.validate_input()   # (an edit takes it as meant)
    print("null in a protective switch, exclusive, keepalive: the default, with a note  OK")


def test_texts():
    for text in ("https://a/,https://u:S3cret@h/", "https://a/;ftp://u:S3cret@h/x",
                 "https://a|https://u:S3cret@h/ https://b/"):
        shown = c._without_login(text)
        assert "S3cret" not in shown and shown.startswith("https://"), shown
    assert c._without_login("https://h/a@b") == "https://h/a@b"
    assert c._without_login("https://u:p@h/") == "https://…@h/"
    cfg = AppConfig.from_dict({"ldap": {"enabled": True, "server_uri": "ldapserver.lan",
                                        "tls_verify": True,
                                        "user_dn_template": "{username}@lan"}})
    assert cfg.ldap.uses_tls and not cfg.ldap.sends_plaintext
    assert any('"ldapserver.lan" has no ldap://' in n for n in cfg.load_notes), cfg.load_notes
    cfg = AppConfig.from_dict({"ldap": {"enabled": True, "server_uri": "ldap://ldapserver.lan",
                                        "tls_verify": True}})
    assert not cfg.ldap.uses_tls and not any("has no ldap://" in n for n in cfg.load_notes)
    m = MappingConfig.from_dict({"name": "m", "changed": True})
    assert not m.input_warnings(), m.input_warnings()
    print("a second URL's login, ldaps without a scheme, an answer's `changed`  OK")


def test_can_copies():
    first = "aaaaaaaaaa01"
    derived = c._mapping_id_from(f"can_buses[1] {first}")
    cfg = AppConfig.from_dict({"can_buses": [
        {"id": first, "name": "one"}, {"id": first, "name": "copy"},
        {"id": derived, "name": "after"}]})
    ids = [b.id for b in cfg.can_buses]
    assert ids[0] == first and ids[2] == derived and len(set(ids)) == 3, ids
    print("a copied CAN bus never takes the id of one after it  OK")


def test_edit_during_a_save():
    tmp = tempfile.mkdtemp(prefix="s2n-race-")
    try:
        store = ConfigStore(os.path.join(tmp, "config.json"))
        cfg = AppConfig()
        store.save(cfg)
        said: list[str] = []
        store.log = said.append
        theirs = json.dumps({**cfg.to_dict(), "log_max_age_days": 77})
        real = c._stat_key

        def put_in_place(st):   # (called once the temporary file is written)
            if not said:
                said.append("written")
                with open(store.path, "w", encoding="utf-8") as fh:
                    fh.write(theirs)
            return real(st)
        cfg.trace_max_age_days = 5
        fsync = os.fsync

        def late(fd):
            fsync(fd)
            c.os.fsync = fsync
            put_in_place(os.fstat(fd))
        c.os.fsync = late
        try:
            store.save(cfg)
        finally:
            c.os.fsync = fsync
        kept = [open(os.path.join(store.backup_dir, n), encoding="utf-8").read()
                for n in store.backup_names()]
        assert theirs in kept, "the edit is not in backups/"
        assert json.load(open(store.path, encoding="utf-8"))["trace_max_age_days"] == 5
        assert any("changed outside ser2netweb" in s for s in said), said
        assert json.loads(kept[0])["trace_max_age_days"] == 5, "the newest backup is not ours"
        said.clear()
        said.append("no edit now")
        cfg.trace_max_age_days = 6
        store.save(cfg)
        assert said == ["no edit now"], said
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("an edit put in place while a save is under way: kept and reported  OK")


async def test_saves_that_fail():
    tmp = tempfile.mkdtemp(prefix="s2n-undo-")
    try:
        cfg = AppConfig(users=[User("root", "x", "admin"),
                               User("jdoe", "", "viewer", source="ldap")])
        cfg.external_users_expire_days = 30
        st = state_mod.AppState(ConfigStore(os.path.join(tmp, "config.json")), cfg)

        async def broken(**_kw):
            raise RuntimeError("odd")
        st.write_config = broken  # type: ignore[method-assign]
        st.signins = types.SimpleNamespace(expired=lambda users, days, now: [users[1]])
        assert await st.expire_external_accounts() == []
        assert [u.username for u in cfg.users] == ["root", "jdoe"]
        old = cfg.users[0].password_hash
        ok, why = await st._apply_account_request(
            {"action": "set_password", "username": "root", "password_hash": hash_password("a-new-password")})
        assert not ok and "odd" in why and cfg.users[0].password_hash == old, (ok, why)
        # an audit record and a log line with half a surrogate pair
        st.audit("local", "x", "half \ud83d pair")
        st.log("half \ud83d line")
        assert "half \\ud83d pair" in open(st.audit_path, encoding="utf-8").read()
        st._all_log_handler().flush()
        assert "half \\ud83d line" in open(st._all_log_handler().baseFilename,
                                           encoding="utf-8").read()
    finally:
        _close(tmp)
    print("a save that fails in any way is undone and answered; surrogates are written  OK")


async def test_reload_goes_on():
    """A reload whose version can't be kept in backups/ is applied all the same, and a line it
    adds gets its live-change once its traffic history is open."""
    tmp = tempfile.mkdtemp(prefix="s2n-reload-")
    try:
        store = ConfigStore(os.path.join(tmp, "config.json"))
        cfg = AppConfig(users=[User("root", "x", "admin")])
        store.save(cfg)
        st = state_mod.AppState(store, cfg)
        doc = {**cfg.to_dict(), "log_max_age_days": 9, "mappings": [
            {"id": "aaaaaaaaaaa1", "name": "new", "enabled": False,
             "serial": {"port": "/dev/none"}, "network": {"port": 4999}}]}
        with open(store.path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

        def broken(*_a, **_k):
            raise UnicodeDecodeError("utf-8", b"x", 0, 1, "odd")
        store.backup_current = broken  # type: ignore[method-assign]
        order: list = []

        async def ensure(key):
            order.append(("open", key))
        real, st.history = live.record_event, types.SimpleNamespace(
            ensure=ensure, store=lambda _k: None)
        live.record_event = lambda _s, key, what, user="", **d: order.append(
            (what, key, d["change"], d["via"]))
        try:
            ok, said = await reload_config(st, "SIGHUP")
        finally:
            live.record_event = real
        assert ok and cfg.log_max_age_days == 9 and "mappings added: new" in said, (ok, said)
        assert order[:2] == [("open", "m-aaaaaaaaaaa1"),
                             ("live-change", "m-aaaaaaaaaaa1", "added", "reload")], order
    finally:
        _close(tmp)
    print("a reload goes on without its backup; an added line's event  OK")


def test_broker_host():
    m = _mapping(1, mqtt={"host": "mqtt..example.com"})
    try:
        m.validate_input()
        raise AssertionError("an edit took mqtt..example.com")
    except c.ConfigError as e:
        assert "not a host name" in str(e), e
    m.validate()   # (a stored one keeps loading)
    _mapping(1, mqtt={"host": "::1"}).validate_input()
    print("an MQTT broker that is no host name: refused by an edit only  OK")


def _close(tmp: str) -> None:
    from tests._asgi import _close_loggers
    _close_loggers()
    shutil.rmtree(tmp, ignore_errors=True)


def test_rotation_with_one_held():
    tmp = tempfile.mkdtemp(prefix="s2n-roll-")
    path = os.path.join(tmp, "all.log")
    h = state_mod.RetainingFileHandler(path, maxBytes=10, backupCount=5, encoding="utf-8")
    try:
        for i in (1, 2, 3, 4):   # (.5 is free)
            with open(f"{path}.{i}", "w", encoding="utf-8") as fh:
                fh.write(f"file {i}")
        real = os.replace

        def held(src, dst):
            if src == f"{path}.2":
                raise PermissionError(13, "in use")
            real(src, dst)
        state_mod.os.replace = held
        try:
            for _ in range(3):
                h._retry_at = 0.0
                h.doRollover()
        finally:
            state_mod.os.replace = real
        have = sorted(open(os.path.join(tmp, n), encoding="utf-8").read()
                      for n in os.listdir(tmp) if n != "all.log")
        assert have == ["file 1", "file 2", "file 3", "file 4"], have
    finally:
        h.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("all.log's rotation with an older file held open keeps the others  OK")


def _mapping(i: int, **over) -> MappingConfig:
    d = {"id": f"b{i:011d}", "name": f"m{i}", "serial": {"port": f"/dev/ttyS{i}"},
         "network": {"port": 5000 + i},
         "mqtt": {"enabled": True, "host": "broker", "base_topic": f"t{i}"}}
    for key, value in over.items():
        d[key] = {**d[key], **value} if isinstance(d.get(key), dict) else value
    return MappingConfig.from_dict(d)


def test_mapping_clashes():
    base = [_mapping(i) for i in range(6)]
    cases = {
        "none": [],
        "port": [_mapping(9, serial={"port": "/dev/ttyS2"})],
        "same port, disabled": [_mapping(9, serial={"port": "/dev/ttyS2"}, enabled=False)],
        "client id": [_mapping(8, mqtt={"client_id": "x"}), _mapping(9, mqtt={"client_id": "x"})],
        "another broker": [_mapping(8, mqtt={"client_id": "x"}),
                           _mapping(9, mqtt={"client_id": "x", "host": "other"})],
        "topic": [_mapping(i, mqtt={"base_topic": "t9", "tx_enabled": True}) for i in (8, 9)]}
    for what, new in cases.items():
        after = base + new
        old = next((s for m in new if (s := c.serial_conflict(m, after))), "") or next(
            (f"Mapping '{m.name}': {k.text()}" for m in new
             for k in c.mqtt_clashes(m, after) if k.refused), "")
        got = c.mapping_clashes(new, after)
        assert got == old and bool(got) == (what in ("port", "client id", "topic")), (what, got)
    print("mapping_clashes: the answers of the one by one checks  OK")


def main():
    test_null_switches()
    test_texts()
    test_can_copies()
    test_edit_during_a_save()
    asyncio.run(test_saves_that_fail())
    asyncio.run(test_reload_goes_on())
    test_broker_host()
    test_rotation_with_one_held()
    test_mapping_clashes()
    print("\nPASS: nulls, copies and races of config.json")


if __name__ == "__main__":
    main()
