"""Upgrading a v3.2.0 install: its config.json and data folder keep working, nothing is lost.

tests/fixtures/config-3.2.0.json was written by the real v3.2.0 code
(tests/make_config_fixture.py): the 2.8.0 fixture as 3.2.0 upgraded it, with what 3.2.0
added switched on — two CAN buses (a SocketCAN one with every part set: bit timing, CAN FD,
TDC, the sending rules and periodic frames, the four services, lending, recording, a signal
database with E2E and the rest-bus simulation, alerts, MQTT; and a simulated one, switched
off), the accounts' own access tokens, the CAN notification events —, some settings of 2.9
to 3.1, for which no fixture was frozen (the instance name, the request log, the sign-in
notice, retention, a named API token), and an account made by 3.2.0. This test:
  * loads it with the current code: it validates, nothing is noted, and a save writes it
    back as it was but for the version that wrote it (expected_changes): no key added
    either, so the access tokens are on (personal_tokens_enabled, unknown to 3.2, is not
    written) and the update check keeps its defaults (no updates section);
  * boots the real server on it the Docker/headless way (its listening ports free ones,
    the CAN services on 127.0.0.1 without the socketcand beacon), in a data folder as 3.2.0
    leaves one (the bus's signal database in can/<id>/db/): start-up leaves config.json as
    it is (it reads as this version writes it); a save through the server (the access
    tokens switched off and on) keeps every value — but the version that wrote it and the
    old password hashes, renewed at their accounts' sign-in — and puts the untouched file
    in backups/; the old passwords, the REST API token, the named token and the accounts'
    own tokens work (one capped at its own role, the LDAP account's refused while LDAP is
    off); the CAN buses come back through the REST API as 3.2.0 wrote them, with the
    database read; the sign-in notice is shown.

tests/config/test_upgrade_from_3_3.py runs the same on the 3.3.1 fixture.

Run: python3 tests/config/test_upgrade_from_3_2.py
"""
import copy
import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port, free_udp_port
from tests.config.test_upgrade_from_2_7 import walk

from ser2netweb import __version__
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.web.auth import hash_password

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "config-3.2.0.json")
ACCOUNTS = (("admin", "old-admin-pass-1"), ("op1", "old-op-pass-1"),
            ("viewer1", "old-viewer-pass-1"), ("op28", "new-in-2.8.0-pass-1"),
            ("can32", "new-in-3.2.0-pass-1"))
TOKEN = "s2n_upgrade-from-2.7.1"           # api_token_hash (operator)
NAMED = "s2n_upgrade-3.2-monitor"          # api_tokens: monitor (viewer)
OP_TOKEN = "s2n_upgrade-3.2-op1"           # personal: op1's, operator
CAPPED = "s2n_upgrade-3.2-admin"           # personal: admin's, capped at viewer
LDAP_TOKEN = "s2n_upgrade-3.2-jdoe"        # personal: an LDAP account's (LDAP is off)
LAB, BENCH = "cccc00000001", "cccc00000002"
NOTICE = "Authorised use only (fixture 3.2.0)."
DBC = """VERSION ""

NS_ :

BS_:

BU_: Gateway Bench

BO_ 291 EngineData: 8 Gateway
 SG_ EngineSpeed : 0|16@1+ (1,0) [0|8000] "rpm" Bench
 SG_ Counter : 16|4@1+ (1,0) [0|15] "" Bench
 SG_ Checksum : 56|8@1+ (1,0) [0|255] "" Bench
"""


# Keys a release after the fixtures adds, at their defaults, to what an older file has: a
# save writes them, so each "nothing added" check expects exactly these, and an older
# release reading a newer file notes them as unknown (later_key).
LATER_DEFAULTS = {"tx": {"burst_ms": 8}}   # in each CAN bus (3.12.0, #291)
LATER_SETTINGS = {   # in config.json's own sections (3.13.0)
    "oidc": {"allowed_domains": [], "required_claims": []},
    "notifications": {"email_method": "smtp", "m365_tenant": "", "m365_client_id": "",
                      "m365_client_secret": ""},
}
LATER_MAPPING = {    # in a section of each mapping (3.13.0)
    "serial.advanced": {"local_echo": "auto"}, "serial_b.advanced": {"local_echo": "auto"},
    "options": {"modbus_holdoff_s": 0, "modbus_urgent": "", "modbus_client_framing": "tcp",
                "modbus_cache_ms": 0, "console_replay_kb": 16, "break_ms": 250},   # (an empty line_actions is not saved)
    "mqtt": {"ha_discovery": False, "ha_prefix": "homeassistant"},
}
LATER_POINT = {      # in each Modbus point (3.13.0)
    "unit_of_measurement": "", "device_class": "", "state_class": "",
}


def with_later(doc: dict) -> dict:
    """`doc` with the keys later releases add (LATER_*) at their defaults."""
    out = copy.deepcopy(doc)

    def add(sections: dict, later: dict) -> None:
        for section, keys in later.items():
            part = sections
            for name in section.split("."):
                part = part.get(name) if isinstance(part, dict) else None
            if isinstance(part, dict):
                for key, value in keys.items():
                    part.setdefault(key, copy.deepcopy(value))
    add(out, LATER_SETTINGS)
    for bus in out.get("can_buses") or []:
        add(bus, LATER_DEFAULTS)
    for m in out.get("mappings") or []:
        add(m, LATER_MAPPING)
        for point in (m.get("modbus_poll") or {}).get("points") or []:
            add({"point": point}, {"point": LATER_POINT})
    return out


def later_key(path: str) -> bool:
    """Whether an unknown key's path ("can_buses[0].tx.burst_ms") is one of LATER_*."""
    head, _, rest = path.partition("].")
    section, _, key = rest.partition(".")
    if head.startswith("can_buses["):
        return key in LATER_DEFAULTS.get(section, {})
    if head.startswith("mappings["):
        within, _, last = rest.rpartition(".")
        return last in LATER_MAPPING.get(within, {}) or (
            section == "modbus_poll" and key.partition("].")[2] in LATER_POINT)
    section, _, key = path.partition(".")
    return key in LATER_SETTINGS.get(section, {})


def expected_changes(original: dict) -> dict:
    """What the current version changes in the file on purpose (path -> new value): the
    version that wrote it."""
    return {} if original.get("written_by") == __version__ else {("written_by",): __version__}


def renewed_hashes(boot: dict, saved: dict, signed_in: list[str]) -> dict:
    """`boot` as a save writes it after these accounts signed in: by this version, and the
    password hash of each signed-in account whose hash has an older scrypt cost renewed
    (2.9.0: "each renewed at its account's next sign-in")."""
    current = hash_password("x").split("$", 1)[0] + "$"
    want = {**copy.deepcopy(boot), "written_by": __version__}
    for i, u in enumerate(boot["users"]):
        if u["username"] in signed_in and u["password_hash"] and \
                not u["password_hash"].startswith(current):
            new = saved["users"][i]["password_hash"]
            assert new.startswith(current), (u["username"], new[:30])
            want["users"][i]["password_hash"] = new
    return want


def expected_notes(original: dict) -> list[str]:
    """What loading a fixture notes: nothing, but on Windows a note for each update folder
    the fixture has from Linux (/srv/...): no full path there, so not used, but kept in
    config.json as it was (a configuration copied between computers keeps its data)."""
    if os.name != "nt":
        return []
    sources = ((original.get("updates") or {}).get("sources")) or []
    return [f'updates.sources[{i}]: The update folder "{s["path"]}" is not an absolute path '
            "on this computer: not used, kept in config.json (a folder of another system)"
            for i, s in enumerate(sources)
            if isinstance(s, dict) and s.get("kind") == "folder"
            and str(s.get("path", "")).startswith("/")]


def test_roundtrip(original: dict, release: str) -> None:
    cfg = AppConfig.from_dict(copy.deepcopy(original))
    cfg.validate()
    assert cfg.load_notes == expected_notes(original), \
        f"loading a {release} config noted: {cfg.load_notes}"
    saved = json.loads(json.dumps(cfg.to_dict()))
    diffs = {p: n for p, _o, n in walk(original, saved)}
    assert diffs == expected_changes(original), f"unexpected changes: {diffs}"
    assert saved == {**with_later(original), "written_by": __version__}, \
        f"keys added: {sorted(set(saved) - set(original))}"
    assert cfg.personal_tokens_enabled is True and len(cfg.personal_tokens) == 3
    assert [b.id for b in cfg.can_buses] == [LAB, BENCH]
    print(f"load + validate + save: every {release} value kept, nothing noted, nothing "
          "added (access tokens on)  OK")


def dump(cfg: dict) -> str:
    return json.dumps(cfg, indent=2, ensure_ascii=False)  # as the release's ConfigStore writes


def boot_config(original: dict, port: int) -> dict:
    """The fixture with free ports for what listens, and nothing that reaches past this
    machine: the CAN services and lending on 127.0.0.1, no socketcand beacon (UDP
    broadcasts), the connect-out target, the cannelloni peer and the MQTT brokers on
    127.0.0.1 (nothing answers there)."""
    boot = copy.deepcopy(original)
    boot["admin_ui"]["port"] = port   # (SER2NETWEB_PORT is saved at start)
    for m in boot["mappings"]:
        if m["network"]["mode"] in ("server", "udp"):
            m["network"]["port"] = free_port()
        if m["network"]["mode"] == "client":
            m["network"].update(remote_host="127.0.0.1", remote_port=free_port())
        if m["mqtt"]["enabled"]:
            m["mqtt"].update(host="127.0.0.1", port=free_port())
    for bus in boot["can_buses"]:
        for name, service in bus["services"].items():
            service["port"] = free_port()
            service["bind_ip"] = "127.0.0.1"
            service["beacon"] = False
            if name == "cannelloni" and service["peer"]:
                service["peer"] = f"127.0.0.1:{free_udp_port()}"
        bus["lend"].update(bind_ip="127.0.0.1", port=free_port())
        if bus["mqtt"]["host"]:
            bus["mqtt"].update(host="127.0.0.1", port=free_port())
    return boot


def call(base: str, method: str, path: str, token: str, body=None) -> tuple[int, object]:
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e:
        r = e
    text = r.read()
    try:
        return r.status, json.loads(text)
    except ValueError:
        return r.status, text.decode("utf-8", "replace")


def check_tokens(base: str) -> None:
    st, doc = call(base, "GET", "/api/v1/mappings", TOKEN)
    assert st == 200 and len(doc["mappings"]) == 7, (st, doc)
    assert call(base, "GET", "/api/v1/status", NAMED)[0] == 200
    # a write that is wrong, so nothing changes: refused for its role (403) or its body (400)
    for token, role in ((OP_TOKEN, "operator"), (CAPPED, "viewer"), (NAMED, "viewer")):
        st, doc = call(base, "POST", "/api/v1/mappings", token, {"name": ""})
        assert (st == 403) == (role == "viewer") and st in (400, 403, 422), (token, st, doc)
    st, doc = call(base, "GET", "/api/v1/status", LDAP_TOKEN)
    assert st == 401 and "account" in doc["detail"], (st, doc)
    print("the REST API token, the named token and the accounts' own tokens work (capped at "
          "the token's role; the LDAP account's refused while LDAP is off)  OK")


def check_can(base: str, boot: dict) -> None:
    st, doc = call(base, "GET", "/api/v1/can/buses", OP_TOKEN)
    assert st == 200, (st, doc)
    listed = doc["buses"] if isinstance(doc, dict) else doc
    assert [(b["id"], b["name"]) for b in listed] == [(LAB, "lab-can"), (BENCH, "sim-bench")], \
        listed
    for bus in boot["can_buses"]:
        st, doc = call(base, "GET", f"/api/v1/can/buses/{bus['id']}", TOKEN)
        assert st == 200, (st, doc)
        got = doc.get("config", doc)
        want = copy.deepcopy(bus)
        if got["mqtt"]["password"] != want["mqtt"]["password"]:  # (masked for some roles)
            assert set(got["mqtt"]["password"]) == {"*"}, got["mqtt"]["password"]
            want["mqtt"]["password"] = got["mqtt"]["password"]
        diffs = {p: n for p, _o, n in walk(want, got)}
        assert diffs == {}, f"CAN bus {bus['name']} through the REST API: {diffs}"
    st, doc = call(base, "GET", f"/api/v1/can/buses/{LAB}/databases", TOKEN)
    assert st == 200 and [(d["name"], d["attached"], d["loaded"], d["error"], d["nodes"],
                           d["messages"], d["signals"]) for d in doc["databases"]] == [
        ("powertrain.dbc", True, True, "", ["Gateway", "Bench"], 1, 3)], (st, doc)
    print("CAN buses: both listed and read back through the REST API as written; the "
          "signal database in the data folder read  OK")


def run(fixture: str, release: str, accounts=ACCOUNTS, more=None) -> None:
    """The test for one release's fixture: `accounts` (name, password) sign in;
    `more(base, boot)`: the release's own checks, with the server running."""
    with open(fixture, encoding="utf-8") as fh:
        original = json.load(fh)
    test_roundtrip(original, release)
    root = tempfile.mkdtemp(prefix="s2n_up3_")
    try:
        srv = Server(data_dir=os.path.join(root, "data"))
        boot = boot_config(original, srv.port)
        with open(srv.config_path, "w", encoding="utf-8") as fh:
            fh.write(dump(boot))
        db = os.path.join(srv.data, "can", LAB, "db")
        os.makedirs(db)
        with open(os.path.join(db, "powertrain.dbc"), "w", encoding="utf-8") as fh:
            fh.write(DBC)
        with srv:
            log = srv.output()
            assert "Traceback" not in log, log[-3000:]
            # (the port comes from the environment, as in the Docker image: start-up writes
            # config.json when this version would write it otherwise - here only the keys
            # of later releases at their defaults, LATER_DEFAULTS)
            assert srv.saved_config() in (boot, {**with_later(boot), "written_by": __version__}), \
                "start-up changed more of a config.json than the keys of later releases"
            for user, pw in accounts:
                Browser(srv.base).login(user, pw)
            st, _h, page = Browser(srv.base).get("/login")
            assert st == 200 and NOTICE in page and '<html lang="tr">' in page, page[:500]
            print(f"boot: config.json left as it was; the passwords of accounts made by 2.7.1 "
                  f"to {release} work; the sign-in notice and the UI's language apply  OK")
            # a save through the server: the access tokens switched off and on again
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            assert admin.post("/settings/access-tokens/enabled", {})[0] == 200
            assert srv.saved_config()["personal_tokens_enabled"] is False
            st, doc = call(srv.base, "GET", "/api/v1/status", OP_TOKEN)
            assert st == 401 and doc["detail"] == "personal access tokens are switched off"
            assert admin.post("/settings/access-tokens/enabled",
                              {"personal_tokens_enabled": "on"})[0] == 200
            saved = srv.saved_config()
            want = with_later(renewed_hashes(boot, saved, [user for user, _pw in accounts]))
            diffs = {p: n for p, _o, n in walk(boot, saved)}
            assert diffs == {p: n for p, _o, n in walk(boot, want)}, f"a save changed: {diffs}"
            assert saved == want, f"keys added: {sorted(set(saved) - set(boot))}"
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()], \
                f"the untouched {release} config.json is not in backups/"
            print(f"saved by the server (access tokens off, then on): every {release} value "
                  f"kept, the {release} file in backups/  OK")
            check_tokens(srv.base)
            check_can(srv.base, boot)
            if more is not None:
                more(srv.base, boot)
            assert "Traceback" not in srv.output(), srv.output()[-3000:]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    run(FIXTURE, "3.2.0")
    print("\nPASS: upgrade from a v3.2.0 config and data folder")


if __name__ == "__main__":
    main()
