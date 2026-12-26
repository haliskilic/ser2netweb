"""Upgrading a v3.4.0 install: its config.json and data folder keep working, nothing is lost,
and 3.5.0's new sections are written only once they are used.

tests/fixtures/config-3.4.0.json was written by the real v3.4.0 code
(tests/make_config_fixture.py): the 3.3.1 fixture as 3.4.0 upgraded it, with what 3.4.0 added
to config.json switched on — the accounts' access tokens switched off
(personal_tokens_enabled: false; its live and default settings changed nothing in the
file) — and an account made by 3.4.0. This test:
  * loads it with the current code: it validates, nothing is noted, and a save writes it
    back as it was but for the version that wrote it (no ring, no fleet section, no tokens
    with a scope added);
  * boots the real server on it (as tests/config/test_upgrade_from_3_2.py does): start-up leaves
    config.json as it is; the passwords of the accounts made by 2.7.1 to 3.4.0 work; the
    accounts' own tokens stay refused while switched off, the REST API token and the named
    token work; the CAN buses read back as written; the update check runs with the 3.3
    settings and the main ring without a wait (GET /api/v1/updates: "ring" at the top too);
  * 3.5.0's changes through the server: Settings -> Updates puts this node in the early ring
    with a wait (updates.ring, updates.ring_wait_days), Settings -> API tokens makes a token
    with the scope "Fleet: monitor and update" (scoped_api_tokens), the Fleet updates page
    adds a remote node over plain HTTP on a trusted network, monitor only (fleet); a save
    keeps every 3.4.0 value and adds just those; after a restart they are read back as
    saved, without a note, and the token with a scope works in its scope only.

Run: python3 tests/config/test_upgrade_from_3_4.py
"""
import copy
import json
import os
import re
import shutil
import tempfile
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server
from tests.config.test_upgrade_from_2_7 import walk
from tests.config.test_upgrade_from_3_2 import (ACCOUNTS, BENCH, DBC, LAB, NAMED, OP_TOKEN, TOKEN,
                                   boot_config, call, dump, expected_changes, expected_notes,
                                   renewed_hashes, with_later)

from ser2netweb import __version__
from ser2netweb.config import AppConfig, ConfigStore

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "config-3.4.0.json")
ALL = ACCOUNTS + (("upd33", "new-in-3.3.1-pass-1"), ("live34", "new-in-3.4.0-pass-1"))
NEW_KEYS = {"scoped_api_tokens", "fleet"}


def test_roundtrip(original: dict) -> None:
    cfg = AppConfig.from_dict(copy.deepcopy(original))
    cfg.validate()
    assert cfg.load_notes == expected_notes(original), \
        f"loading a 3.4.0 config noted: {cfg.load_notes}"
    saved = json.loads(json.dumps(cfg.to_dict()))
    diffs = {p: n for p, _o, n in walk(original, saved)}
    assert diffs == expected_changes(original), f"unexpected changes: {diffs}"
    assert saved == {**with_later(original), "written_by": __version__}, \
        f"keys added: {sorted(set(saved) - set(original))}"
    assert cfg.personal_tokens_enabled is False and len(cfg.personal_tokens) == 3
    assert (cfg.updates.ring, cfg.updates.ring_wait_days) == ("main", 0)
    assert not cfg.fleet.nodes and not cfg.scoped_api_tokens
    assert "ring" not in saved["updates"] and not NEW_KEYS & set(saved)
    print("load + validate + save: every 3.4.0 value kept (the accounts' tokens off), nothing "
          "noted, nothing added (no ring, no fleet, no tokens with a scope)  OK")


def check_can(base: str, boot: dict) -> None:
    """test_upgrade_from_3_2.check_can with the REST API token (the accounts' own are off
    in this fixture)."""
    st, doc = call(base, "GET", "/api/v1/can/buses", TOKEN)
    assert st == 200, (st, doc)
    listed = doc["buses"] if isinstance(doc, dict) else doc
    assert [(b["id"], b["name"]) for b in listed] == [(LAB, "lab-can"), (BENCH, "sim-bench")]
    for bus in boot["can_buses"]:
        st, doc = call(base, "GET", f"/api/v1/can/buses/{bus['id']}", TOKEN)
        got = doc.get("config", doc)
        want = copy.deepcopy(bus)
        if got["mqtt"]["password"] != want["mqtt"]["password"]:  # (masked for some roles)
            want["mqtt"]["password"] = got["mqtt"]["password"]
        assert st == 200 and {p: n for p, _o, n in walk(want, got)} == {}, bus["name"]


def updates_form(csrf: str) -> dict:
    """Settings -> Updates as the fixture has it, in the early ring with a wait of 2 days
    (on Windows the page leaves out the Linux folder: it is no full path there, and stays
    in config.json as it was)."""
    folder = "" if os.name == "nt" else "folder /srv/ser2netweb-updates\n"
    return {"_csrf": csrf, "updates_mode": "auto",
            "updates_sources": folder + "url https://updates.example.invalid/ser2netweb/\n"
                               "peer gw-line-1\ngithub",
            "updates_check_every_h": "12", "updates_start": "03:30",
            "updates_length_min": "90", "updates_missed": "at-start",
            "updates_allow_peer_install": "on", "updates_day_sat": "on",
            "updates_day_sun": "on", "updates_ring": "early", "updates_ring_wait_days": "2"}


def table(browser: Browser) -> str:
    req = urllib.request.Request(browser.base + "/api/fleet/table",
                                 headers={"X-CSRF-Token": browser.csrf()})
    st, _h, body = browser._open(req)
    assert st == 200, st
    return body.decode()


def run() -> None:
    with open(FIXTURE, encoding="utf-8") as fh:
        original = json.load(fh)
    test_roundtrip(original)
    root = tempfile.mkdtemp(prefix="s2n_up34_")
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
            assert "Traceback" not in srv.output(), srv.output()[-3000:]
            # (the port from the environment: start-up writes config.json when this version
            # would write it otherwise - here only the keys of later releases, LATER_DEFAULTS)
            assert srv.saved_config() in (boot, {**with_later(boot), "written_by": __version__}), \
                "start-up changed more of a config.json than the keys of later releases"
            for user, pw in ALL:
                Browser(srv.base).login(user, pw)
            print("boot: config.json left as it was; the passwords of accounts made by 2.7.1 "
                  "to 3.4.0 work  OK")
            # the tokens: the accounts' own still off; the others work
            st, doc = call(srv.base, "GET", "/api/v1/status", OP_TOKEN)
            assert st == 401 and doc["detail"] == "personal access tokens are switched off"
            assert call(srv.base, "GET", "/api/v1/status", NAMED)[0] == 200
            st, doc = call(srv.base, "GET", "/api/v1/updates", TOKEN)
            assert st == 200 and doc["mode"] == "auto" and doc["ring"] == "main" and \
                doc["ring_wait_days"] == 0, doc
            check_can(srv.base, boot)
            print("tokens: the accounts' own stay refused while switched off, the REST API "
                  "token and the named token work; the CAN buses read back as written; the "
                  "update check in mode auto, the main ring without a wait  OK")
            # 3.5.0's settings, through the server
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            csrf = admin.csrf()
            st, _h, _page = admin.post("/settings/updates", updates_form(csrf))
            assert st == 200 and admin.redirected, st
            st, _h, page = admin.post("/settings/api-tokens", {
                "name": "fleet-hq", "role": "fleet-update", "expires_days": ""})
            scoped = re.search(r"s2n_[A-Za-z0-9_\-]+", page).group(0)
            st, _h, step2 = admin.post("/api/fleet/add", {
                "step": "1", "url": srv.base, "plain_http_trusted": "1"}, htmx=True)
            assert st == 200 and 'value="2"' in step2, step2[:1500]
            st, _h, done = admin.post("/api/fleet/add", {
                "step": "2", "url": srv.base, "plain_http_trusted": "1", "how": "paste",
                "token": TOKEN, "name": "itself"}, htmx=True)
            assert st == 200 and "fleet-added" in done, done[:1500]
            saved = srv.saved_config()
            want = with_later(renewed_hashes(boot, saved, [user for user, _pw in ALL]))
            assert not list(walk(want, saved)), list(walk(want, saved))   # (nothing lost)
            changed = {p for p, _o, _n in walk(saved, want)}   # (and only these added)
            assert changed == {("updates", "ring"), ("updates", "ring_wait_days"),
                               ("scoped_api_tokens",), ("fleet",)}, changed
            assert saved["updates"]["ring"] == "early" and saved["updates"]["ring_wait_days"] \
                == 2
            node = saved["fleet"]["nodes"][0]
            assert (node["name"], node["url"], node["token"], node["plain_http_trusted"],
                    node["may_install"], node["tls_sha256"]) == (
                "itself", srv.base, TOKEN, True, False, ""), node
            assert [(t["name"], t["scope"]) for t in saved["scoped_api_tokens"]] == [
                ("fleet-hq", "fleet-update")]
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()], \
                "the untouched 3.4.0 config.json is not in backups/"
            print("3.5.0's settings saved by the server: the early ring with a wait, a token "
                  "with a scope, a remote node (plain HTTP, monitor only); every 3.4.0 value "
                  "kept, the 3.4.0 file in backups/  OK")
            srv.stop()
            srv.start()
            assert srv.saved_config() == saved, "start-up changed the 3.5.0 settings"
            assert "not settings of this version" not in srv.output()
            st, doc = call(srv.base, "GET", "/api/v1/updates", scoped)
            assert st == 200 and (doc["ring"], doc["ring_wait_days"]) == ("early", 2), doc
            assert call(srv.base, "GET", "/api/v1/mappings", scoped)[0] == 403
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            rows = table(admin)
            assert "itself" in rows and "fleet-node-fleet_" in rows and TOKEN not in rows, \
                rows[:2000]
            assert "yalnızca izleme" in rows and "bu düğüm ile aynı" in rows   # (the UI: TR)
            assert "Traceback" not in srv.output(), srv.output()[-3000:]
            print("after a restart: read back as saved, nothing noted; the token with a scope "
                  "works in its scope only; the Fleet updates page shows the remote node  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    run()
    print("\nPASS: upgrade from a v3.4.0 config and data folder")


if __name__ == "__main__":
    main()
