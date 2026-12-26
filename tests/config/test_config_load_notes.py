"""What loading config.json says about the values it can't use as they are, and what those
notes must not show.

Checked here (in-process):
  * no load note holds a secret (a number for a password, a wrong shape, a URL with a user
    name and password), nor does the message of an edit;
  * a role, a sign-in source, notification events, Syslog streams, the session lifetime, the
    days of the update window, the admin UI's port, a token's expiry: a value that can't be
    used is named; a role or source in other letter case is that role;
  * unknown keys of the lists' entries (pools, remote nodes, archive destinations, tokens);
  * two mappings with one id: the second gets one of its own, the same at every load;
  * addresses and sizes Python's parsers refuse (an archive URL, a remote node's without a
    name, a history size) give their message, never an exception;
  * text UTF-8 can't carry is replaced, so the file can be saved;
  * notes are in English whatever the request's language; the settings' short form.

Run: python3 tests/config/test_config_load_notes.py
"""
import json
import os
import shutil
import sys
import tempfile
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import config as C
from ser2netweb import i18n
from ser2netweb.config import AppConfig, ConfigError, ConfigStore, SerialSettings

NODE = "0123456789abcdef"
SHA = "ab" * 32


def load(**d) -> AppConfig:
    return AppConfig.from_dict({"secret_key": "k", "instance_id": "i", **d})


def noted(cfg: AppConfig, *words: str) -> None:
    assert any(all(w in n for w in words) for n in cfg.load_notes), (words, cfg.load_notes)


def refused(call, *words: str) -> str:
    try:
        call()
    except ConfigError as e:
        assert all(w in str(e) for w in words), e
        return str(e)
    raise AssertionError(f"not refused: {words}")


def test_no_secret_in_notes():
    pin = 73519462
    login = "https://mirror:S3cr/t@10.0.0.5/x/"
    cfg = AppConfig.from_dict({
        "instance_id": "i", "secret_key": pin, "api_token_hash": pin,
        "users": [{"username": "a", "totp_secret": pin, "password_hash": pin},
                  {"username": "b", "totp_secret": [pin]}],
        "admin_ui": {"tls_key_password": pin, "public_url": "https://u:S3cret@h/?x",
                     "login_notice_url": "https://u:S3cret@h/"},
        "ldap": {"bind_password": pin}, "oidc": {"client_secret": [pin]},
        "cluster": {"key": pin, "previous_key": pin},
        "notifications": {"smtp_password": pin, "webhook_url": {"a": pin},
                          "telegram_bot_token": pin},
        "updates": {"sources": [{"kind": "url", "url": "https://u:S3cret@10.0.0.5/x/"},
                                {"kind": "url", "url": login}, login,
                                "url https://user:S3cret@h/", "https://user:12/S3cret@h/"]},
        "fleet": {"nodes": [{"url": "https://u:S3cret@10.0.0.6/", "token": "t"},
                            {"url": login, "token": "t"}, login]},
        "history": {"archive": {"destinations": {"credentials": {"password": "S3cret"}}}},
        "mappings": [{"name": "m", "network": {"tls_key_password": pin},
                      "mqtt": {"password": pin, "client_key_password": pin}}],
        "can_buses": [{"name": "c", "mqtt": {"password": pin, "client_key_password": pin}}]})
    text = "\n".join(cfg.load_notes)
    for secret in (str(pin), "S3cr", "/t@"):
        assert secret not in text, [n for n in cfg.load_notes if secret in n]
    for path in ("ldap.bind_password", "oidc.client_secret", "cluster.key",
                 "users[0].totp_secret", "mqtt.password", "admin_ui.public_url"):
        assert path in text, path
    noted(cfg, "https://…@10.0.0.5/x/", "leave them out")
    assert cfg.ldap.bind_password == str(pin), "read as before"
    # a value that is no secret is shown as before; the wrong shape of a section
    noted(load(admin_ui={"tls_cert": 5}), 'admin_ui.tls_cert 5 is read as "5"')
    said = refused(lambda: load(fleet=None, ldap=[{"bind_password": "S3cret", "uri": "x"}]),
                   "ldap")
    assert "S3cret" not in said and '"uri": "x"' in said, said
    said = str(C.update_url_problem("https://u:S3cret@10.0.0.5/x/"))
    assert "S3cret" not in said and "10.0.0.5" in said, said
    for url in ("https://h/a@b", "a@b.example", "10.0.0.5", "url https://h:8443/x/",
                "see https://a/ and https://b/c@d"):
        assert C._without_login(url) == url, url
    for text, shown in (("url https://u:S3cret@h/", "url https://…@h/"),
                        ("https://u:12/S3cret@h/", "https://…@h/"),
                        ("https://u:p@S3/cret@h/", "https://…@h/"),
                        ("https://u:a S3cret@h/", "https://…@h/"),
                        ("https://a/ https://u:S3cret@h/", "https://a/ https://…@h/")):
        assert C._without_login(text) == shown, (text, C._without_login(text))
    # a usable node address with a port and an "@" in its path still names the node
    cfg = load(fleet={"nodes": [{"url": "https://n1:8443/a@b", "token": "t"}]})
    assert [n.name for n in cfg.fleet.nodes] == ["n1:8443"], cfg.fleet.nodes
    print("no load note, and no edit's message, shows a password, a key or a URL's login  OK")


def test_unusable_values_are_named():
    cfg = load(users=[{"username": "a", "role": " Admin ", "source": "LOCAL"},
                      {"username": "b", "role": "boss", "source": "ad"}],
               notifications={"events": ["device_lost", "start_fail"]},
               syslog={"streams": ["audit", "alert"]}, session_timeout_s=90 * 86400,
               updates={"window": {"days": ["mon-fri"]}}, admin_ui={"port": 80800})
    assert [(u.role, u.source) for u in cfg.users] == [("admin", "local"), ("viewer", "local")]
    assert cfg.usable_admin_count() == 1
    noted(cfg, "users[0].role", '" Admin "', '"admin"')   # (3.12.0 made it a viewer)
    noted(cfg, "users[1].role", '"boss"', "viewer is used")
    noted(cfg, "users[1].source", '"ad"', "local is used")
    noted(cfg, "notifications.events", '"start_fail"', "left out")
    noted(cfg, "syslog.streams", '"alert"', "left out")
    noted(cfg, "session_timeout_s 7776000", f"{C.SESSION_TIMEOUT_MAX_S} is used")
    noted(cfg, "updates.window.days", '"mon-fri"', '["mon"] is used')
    noted(cfg, "admin_ui.port 80800", "using 8080")
    assert cfg.admin_ui.port == 8080 and cfg.updates.window.days == ["mon"]
    for port in (0, -1, 8080.5, 65536):
        assert load(admin_ui={"port": port}).admin_ui.port == 8080, port
    # what is usable is not named, however it is written; nor is it after a save
    fine = load(session_timeout_s="28800", admin_ui={"port": 1},
                updates={"window": {"days": ["Monday", "tues", "WED"]}},
                notifications={"events": ["device_lost"]}, syslog={"streams": ["audit"]})
    assert fine.load_notes == [] and fine.updates.window.days == ["mon", "tue", "wed"], \
        fine.load_notes
    again = AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    assert again.load_notes == [], again.load_notes
    print("roles, sources, events, streams, the session lifetime, window days and the port: "
          "an unusable value is named; other letter case is read  OK")


def test_token_expiry():
    def tokens(expires):
        return load(users=[{"username": "ann"}],
                    api_tokens=[{"name": "one", "role": "viewer", "sha256": SHA,
                                 "expires": expires}],
                    personal_tokens=[{"name": "two", "user": "ann", "role": "viewer",
                                      "sha256": SHA, "expires": expires}],
                    scoped_api_tokens=[{"name": "three", "scope": "fleet-monitor",
                                        "sha256": SHA, "expires": expires}])
    for odd in ("2026-12-31", -5, [1]):
        cfg = tokens(odd)
        for name in ("one", "two", "three"):
            noted(cfg, repr(name), "never expires")
        assert cfg.api_tokens[0].expires == 0.0, odd
    for fine in (None, 0, "0", 0.0, 1577836800, "1577836800"):
        assert tokens(fine).load_notes == [], (fine, tokens(fine).load_notes)
    print("a token's expiry that is no time: named for the three kinds of tokens  OK")


def test_unknown_keys_of_entries():
    cfg = load(users=[{"username": "ann"}],
               pools=[{"name": "lab", "port": 3000, "rotates": True}],
               fleet={"nodes": [{"id": NODE, "name": "n", "url": "https://n:8443",
                                 "token": "t0ken", "may_instal": False}]},
               api_tokens=[{"name": "one", "sha256": SHA, "expire": 5}],
               personal_tokens=[{"name": "two", "user": "ann", "role": "viewer",
                                 "sha256": SHA, "expire": 5}],
               scoped_api_tokens=[{"name": "three", "scope": "fleet-monitor", "sha256": SHA,
                                   "expire": 5}],
               history={"archive": {"destinations": [
                   {"id": NODE, "name": "d", "protocol": "webdav", "url": "https://h/d",
                    "zip": True}]}})
    want = {"pools[0].rotates", "fleet.nodes[0].may_instal", "api_tokens[0].expire",
            "personal_tokens[0].expire", "scoped_api_tokens[0].expire",
            "history.archive.destinations[0].zip"}
    assert set(cfg.unknown_keys) == want, cfg.unknown_keys
    noted(cfg, "not settings of this version", *want)
    assert load(**{k: v for k, v in cfg.to_dict().items()}).unknown_keys == []
    print("unknown keys of pools, remote nodes, archive destinations and tokens are named  OK")


def test_two_mappings_of_one_id():
    def mapping(mid, name):
        return {"id": mid, "name": name, "enabled": False, "serial": {"port": f"/dev/{name}"},
                "network": {"port": 4000 + ord(name)}}
    raw = [mapping("m1", "A"), mapping("m1", "B"), mapping("m2", "C"), mapping("m1", "D")]
    cfg = load(mappings=raw)
    ids = [m.id for m in cfg.mappings]
    assert len(set(ids)) == 4 and ids[0] == "m1" and ids[2] == "m2", ids
    assert [m.id for m in load(mappings=raw).mappings] == ids, "the same at every load"
    for name, mid in (("B", ids[1]), ("D", ids[3])):
        noted(cfg, f"mapping '{name}': its id m1 is the id of a mapping before it", mid)
    # one more copy where the derived id of an earlier load is in use: that one keeps it
    more = load(mappings=[raw[0], mapping("m1", "E"), mapping(ids[1], "B")])
    assert more.mappings[2].id == ids[1] and len({m.id for m in more.mappings}) == 3
    # an id that is not valid and used twice
    odd = load(mappings=[mapping("a b", "A"), mapping("a b", "B")])
    assert len({m.id for m in odd.mappings}) == 2
    assert AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict()))).load_notes == []
    print("two mappings of one id: the later one gets its own, the same at every load  OK")


def bracketed_hosts(nas: str):
    """Brackets around a name or an IPv4 address, in each setting that holds a URL."""
    dest = {"id": NODE, "name": "d", "protocol": "webdav"}
    for url in (f"https://[{nas}]/dav", "https://[192.168.1.5]/dav", f"https://x[{nas}]/dav"):
        cfg = load(history={"archive": {"destinations": [{**dest, "url": url}]}},
                   fleet={"nodes": [{"url": url, "token": "t"}]})
        assert cfg.history.archive.destinations == [] and cfg.fleet.nodes == [], url
        noted(cfg, "history.archive.destinations[0]", "https:// URL")
        noted(cfg, "fleet.nodes[0]", "It was left out")
        assert "https:// URL" in (C.ArchiveDestination(**dest, url=url).problem() or "")
        for problem in (C.update_url_problem, C.public_url_problem, C.login_notice_url_problem):
            assert problem(url), (problem.__name__, url)
    for url in ("https://[fd00::5]:8443", "https://[FD00::5]"):
        assert C.fleet_url_problem(url) is None and C.update_url_problem(url) is None, url


def test_values_the_parsers_refuse():
    bracketed_hosts("nas")
    # Python before 3.10.16 / 3.11.4 takes them: the answer is the same there
    with mock.patch.object(urllib.parse, "_check_bracketed_netloc", lambda *a: None, create=True), \
            mock.patch.object(urllib.parse, "_check_bracketed_host", lambda *a: None, create=True):
        bracketed_hosts("nas2")   # (another name: urlsplit keeps its answers)
    for size in ("²", "9" * 5000):
        refused(lambda s=size: C.history_mb(s), "whole number of MB")
        cfg = load(history={"default_mb": size})
        assert cfg.history.default_mb == C.HISTORY_MB_DEFAULT
        noted(cfg, "history.default_mb", "is used")
    assert C.history_mb(" 12 ") == 12
    print("an archive URL, a remote node's address and a history size Python refuses: left "
          "out or refused with their message  OK")


def test_doubled_braces_of_the_console_library():
    """Saved commands and sequences whose doubled braces go out otherwise than with 3.12.0
    are named, one note per list; nothing of them is changed."""
    n = iter(range(1, 100))

    def item(name, **more):
        return {"id": f"{next(n):016x}", "kind": "sequence" if "steps" in more else "command",
                "name": name, **more}
    lib = {"shared": [item("led on", text='{{"led":1}}'), item("plain", text='{"led":1}'),
                      item("digits", steps=[{"type": "send", "text": "ver"},
                                            {"type": "wait", "regex": r"\d{{2}}"}]),
                      item("a name", steps=[{"type": "send", "text": "{{ip}} {{{ip}}} {ip}"}],
                           params=[{"name": "ip"}])],
           "mappings": {"a00000000001": [item("nested", text='{"c":{"led":1}}')],
                        "a00000000002": [item("fine", text="reset")]},
           "users": {"ali": [item(f"c{i}", text="}}") for i in range(23)],
                     "odd": [item("odd", text=5, steps="x"), item("odder", steps=[1, {}])]}}
    cfg = load(console_library=json.loads(json.dumps(lib)))
    notes = [x for x in cfg.load_notes if "3.12.0 sent one brace" in x]
    assert len(notes) == 3, notes
    noted(cfg, "console library: shared:", "'led on', 'digits' is sent as typed since 3.12.1")
    noted(cfg, "mappings['a00000000001']", "'nested'")
    noted(cfg, "users['ali']", "'c0'", "'c19' and 3 more")
    assert cfg.to_dict()["console_library"] == lib, "changed"
    print("doubled braces in saved commands and sequences: named once per list, kept  OK")


def test_text_utf8_cannot_carry():
    d = tempfile.mkdtemp(prefix="s2n_notes_")
    try:
        store = ConfigStore(os.path.join(d, "config.json"))
        with open(store.path, "w", encoding="utf-8") as fh:
            json.dump({"notifications": {"email_from": "a\ud83d"}, "defaults": {"x\udc00": 1},
                       "mappings": [{"id": "m1", "name": "n\ud83d", "enabled": False,
                                     "serial": {"port": "/dev/x"}}]}, fh)   # (as escapes)
        cfg = store.load()
        assert cfg.notifications.email_from == "a\ufffd" and cfg.mappings[0].name == "n\ufffd"
        noted(cfg, "can't be stored", "notifications.email_from", "mappings[0].name", "defaults")
        "\n".join(cfg.load_notes).encode("utf-8")
        store.save(cfg)
        assert store.load().notifications.email_from == "a\ufffd"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("an unpaired surrogate: replaced on load with a note, so the file can be saved  OK")


def test_wording():
    token = i18n.set_language("tr")
    try:
        cfg = load(admin_ui={"public_url": "ftp://x", "node_name": "n" * 80})
    finally:
        i18n.reset(token)
    noted(cfg, "admin_ui.public_url", "must be an http:// or https:// address")
    noted(cfg, "admin_ui.node_name", "at most 64 characters")
    for stop, text in ((1, "50N51"), (1.5, "50N51.5"), (2, "50N52")):
        got = SerialSettings(baudrate=50, bytesize=5, stopbits=stop).compact()
        assert got == text, got
    print("notes in English in a Turkish request; 1.5 stop bits  OK")


def main():
    test_no_secret_in_notes()
    test_unusable_values_are_named()
    test_token_expiry()
    test_unknown_keys_of_entries()
    test_two_mappings_of_one_id()
    test_values_the_parsers_refuse()
    test_doubled_braces_of_the_console_library()
    test_text_utf8_cannot_carry()
    test_wording()
    print("\nPASS: config.json's load notes")


if __name__ == "__main__":
    main()
