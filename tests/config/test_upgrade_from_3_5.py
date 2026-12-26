"""Upgrading a v3.5.0 install: its config.json and data folder keep working, nothing is lost,
and 3.6.0's new sections are written only once they are used.

tests/fixtures/config-3.5.0.json was written by the real v3.5.0 code
(tests/make_config_fixture.py): the 3.4.0 fixture as 3.5.0 upgraded it, with what 3.5.0 added
to config.json switched on — the early update ring with a wait of 3 days, two tokens with a
scope (Fleet: monitor; Fleet: monitor and update, with an expiry) and a remote node of the
Fleet updates page (HTTPS, a confirmed certificate, monitor only) — and an account made by
3.5.0. This test:
  * loads it with the current code: it validates, nothing is noted, and a save writes it
    back as it was but for the version that wrote it and each token with a scope getting
    "scopes" (3.6.0) next to its "scope", which stays as 3.5 wrote it (a 3.5 node reading
    the file again gets the same token); no `history` section, no new notification event
    (content_match) on the notification targets, nothing else;
  * boots the real server on it: start-up leaves config.json as it is (with the admin UI's
    address from the environment, as the tests and the Docker image set it, it writes the
    tokens' "scopes" and keeps the 3.5.0 file in backups/); the passwords of the
    accounts made by 2.7.1 to 3.5.0 work; the notification targets, the update ring and the
    remote node read back as written; the tokens with a scope still reach what their scope
    reaches and nothing else (the traffic history included); the history is on for every
    mapping at the default 100 MB without anything written to config.json;
  * 3.6.0's changes through the server: an admin's web session gives the Fleet: monitor
    token the scope History: read too; a save keeps every 3.5.0 value and changes only that
    token ("scopes" with both, "scope" still fleet-monitor, the narrowest fleet scope);
    after a restart it is read back as saved, without a note, and the token reads the
    history and the fleet's /info, still nothing else.

Run: python3 tests/config/test_upgrade_from_3_5.py
"""
import copy
import json
import os
import shutil
import tempfile
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server
from tests.config.test_upgrade_from_2_7 import walk
from tests.config.test_upgrade_from_3_2 import (ACCOUNTS, DBC, LAB, NAMED, TOKEN, boot_config, call,
                                   dump, expected_changes, expected_notes, renewed_hashes,
                                   with_later)
from tests.config.test_upgrade_from_3_4 import check_can

from ser2netweb import __version__
from ser2netweb.config import AppConfig, ConfigStore

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "config-3.5.0.json")
ALL = ACCOUNTS + (("upd33", "new-in-3.3.1-pass-1"), ("live34", "new-in-3.4.0-pass-1"),
                  ("ring35", "new-in-3.5.0-pass-1"))
MONITOR = "s2n_fleet-monitor-made-by-3.5.0-0123456789abcdef"   # fleet-watch (fleet-monitor)
UPDATE = "s2n_fleet-update-made-by-3.5.0-0123456789abcdef"     # fleet-hq (fleet-update)
WATCH_ID = "00000000000000f1"


def with_scopes(cfg: dict) -> dict:
    """`cfg` as 3.6.0 saves it: each token with a scope also has "scopes" (its one scope)."""
    out = copy.deepcopy(cfg)
    for t in out.get("scoped_api_tokens") or []:
        t["scopes"] = [t["scope"]]
    return out


def test_roundtrip(original: dict) -> None:
    cfg = AppConfig.from_dict(copy.deepcopy(original))
    cfg.validate()
    assert cfg.load_notes == expected_notes(original), \
        f"loading a 3.5.0 config noted: {cfg.load_notes}"
    saved = json.loads(json.dumps(cfg.to_dict()))
    diffs = {p: n for p, _o, n in walk(original, saved)}
    assert diffs == expected_changes(original), f"unexpected changes: {diffs}"
    assert saved == {**with_later(with_scopes(original)), "written_by": __version__}, \
        f"keys added: {sorted(set(saved) - set(original))}"
    assert [(t.name, t.scopes) for t in cfg.scoped_api_tokens] == [
        ("fleet-watch", ("fleet-monitor",)), ("fleet-hq", ("fleet-update",))]
    assert [(t["name"], t["scope"]) for t in saved["scoped_api_tokens"]] == [
        ("fleet-watch", "fleet-monitor"), ("fleet-hq", "fleet-update")]
    assert (cfg.updates.ring, cfg.updates.ring_wait_days) == ("early", 3)
    assert [(n.name, n.may_install) for n in cfg.fleet.nodes] == [("hall-b-gateway", False)]
    assert "history" not in saved and saved["notifications"] == \
        with_later(original)["notifications"]
    assert "content_match" not in saved["notifications"]["events"]
    print("load + validate + save: every 3.5.0 value kept, nothing noted; the tokens with a "
          "scope keep \"scope\" and get \"scopes\"; no history section, the notification "
          "targets and events as they were  OK")


def check_scoped(base: str) -> None:
    """The 3.5.0 tokens with a scope reach their scope's routes and nothing else."""
    st, info = call(base, "GET", "/api/v1/info", MONITOR)
    assert st == 200 and info["caller"]["scope"] == "fleet-monitor" and \
        info["caller"]["scopes"] == ["fleet-monitor"], (st, info)
    st, doc = call(base, "GET", "/api/v1/updates", UPDATE)
    assert st == 200 and (doc["ring"], doc["ring_wait_days"]) == ("early", 3), (st, doc)
    for token in (MONITOR, UPDATE):
        for path in ("/api/v1/mappings", "/api/v1/history", "/api/v1/history/overview"):
            assert call(base, "GET", path, token)[0] == 403, (token, path)


def run() -> None:
    with open(FIXTURE, encoding="utf-8") as fh:
        original = json.load(fh)
    test_roundtrip(original)
    root = tempfile.mkdtemp(prefix="s2n_up35_")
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
            # (the admin UI's address comes from the environment here, as in the Docker
            # image: start-up then writes config.json when this version would write it
            # otherwise - here only "scopes" next to each token's "scope" - and keeps the
            # 3.5.0 file in backups/; without such an override it is left as it is)
            assert srv.saved_config() in (boot, {**with_later(with_scopes(boot)),
                                                 "written_by": __version__}), \
                "start-up changed more of config.json than the tokens' scopes"
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()] or \
                srv.saved_config() == boot, "the untouched 3.5.0 config.json is not in backups/"
            for user, pw in ALL:
                Browser(srv.base).login(user, pw)
            print("boot: config.json as it was, but for \"scopes\" next to each token's "
                  "\"scope\" (the 3.5.0 file in backups/); the passwords of accounts made by "
                  "2.7.1 to 3.5.0 work  OK")
            assert call(srv.base, "GET", "/api/v1/status", NAMED)[0] == 200
            check_can(srv.base, boot)
            check_scoped(srv.base)
            # the history: on for every line at the default, nothing written for it
            st, doc = call(srv.base, "GET", "/api/v1/history", TOKEN)
            assert st == 200, (st, doc)
            lines = doc["lines"] if isinstance(doc, dict) else doc
            keys = {line.get("key") or line.get("line") for line in lines}
            assert {f"m-{m['id']}" for m in boot["mappings"]} <= keys, (keys, doc)
            assert "history" not in srv.saved_config()
            print("tokens: the REST API and named tokens work, the 3.5.0 tokens with a scope "
                  "reach only their scope (no mappings, no history); the update ring and the "
                  "CAN buses read back as written; the history is on for every mapping and "
                  "config.json has no history section  OK")
            # 3.6.0's change, through the server: History: read for the Fleet: monitor token
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            req = urllib.request.Request(
                srv.base + f"/api/scoped-tokens/{WATCH_ID}", method="PATCH",
                data=json.dumps({"scopes": ["fleet-monitor", "history-read"]}).encode(),
                headers={"X-CSRF-Token": admin.csrf(), "Content-Type": "application/json"})
            st, _h, body = admin._open(req)
            doc = json.loads(body)
            assert st == 200 and doc["scopes"] == ["fleet-monitor", "history-read"] and \
                doc["scope"] == "fleet-monitor", (st, doc)
            saved = srv.saved_config()
            want = with_later(renewed_hashes(with_scopes(boot), saved,
                                             [user for user, _pw in ALL]))
            changed = {p for p, _o, _n in walk(want, saved)}
            assert changed == {("scoped_api_tokens", 0, "scopes", 1)} or changed == {
                ("scoped_api_tokens", 0, "scopes")}, changed
            token = saved["scoped_api_tokens"][0]
            assert (token["name"], token["scope"], token["scopes"]) == (
                "fleet-watch", "fleet-monitor", ["fleet-monitor", "history-read"]), token
            assert saved["notifications"] == with_later(boot)["notifications"]
            assert saved["fleet"] == boot["fleet"] and saved["updates"] == boot["updates"]
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()], \
                "the untouched 3.5.0 config.json is not in backups/"
            print("3.6.0's change saved by the server: the Fleet: monitor token also has "
                  "History: read (\"scope\" still fleet-monitor); every 3.5.0 value kept, the "
                  "3.5.0 file in backups/  OK")
            srv.stop()
            srv.start()
            assert srv.saved_config() == saved, "start-up changed the 3.6.0 settings"
            assert "not settings of this version" not in srv.output()
            assert call(srv.base, "GET", "/api/v1/history", MONITOR)[0] == 200
            assert call(srv.base, "GET", "/api/v1/info", MONITOR)[0] == 200
            assert call(srv.base, "GET", "/api/v1/mappings", MONITOR)[0] == 403
            assert "Traceback" not in srv.output(), srv.output()[-3000:]
            print("after a restart: read back as saved, nothing noted; the token reads the "
                  "history and /info, still no mappings  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> None:
    run()
    print("\nPASS: upgrade from a v3.5.0 config and data folder")


if __name__ == "__main__":
    main()
