"""Upgrading a v3.7.2 install to 3.8.0's mapping board settings (#251), and going back.

tests/fixtures/config-3.7.2.json was written by the real v3.7.2 code
(tests/make_config_fixture.py): the 3.5.0 fixture as 3.7.2 upgraded it, with what 3.6.0 to
3.7.2 added — the bootloader environment (a U-Boot profile whose 3.7 board settings are a
two-step webhook reset with its URLs and a header line, a keyed autoboot stop, a prompt,
pacing and a Linux login; a custom profile with another bootloader's templates; "PLC-1
raw" and "Serial bridge" with a default environment on them; the reset queue), the traffic
history's default size and Syslog forwarding. The test adds the data folder: snapshots of
"Telnet console" (pulled with the built-in settings, no default environment). It checks:

  * the current code reads the file as it is (nothing noted, nothing changed but the
    version that wrote it): AppConfig.from_dict moves nothing by itself;
  * the first start's load (ConfigStore.load: config.migrate_boards) gives each mapping
    its board: PLC-1 raw and Serial bridge their profile's settings (U-Boot; custom, with
    its templates), Telnet console U-Boot with the built-in settings (its snapshots), the
    others none; a load note each; the profiles keep their 3.7 settings; idempotent; no
    secret in a view (REST: boards and profiles REDACTED);
  * start-up (runtime.prepare_config): a save that fails is said (moved again at the next
    start), nothing audited; the next start saves and audits;
  * the real server on it: start-up saves the moved settings once (the 3.7.2 file kept in
    backups/), audits bootenv_board_migrated with the counts, logs the notes; a restart
    changes nothing and audits nothing more;
  * a downgrade: the file 3.8.0 wrote, loaded and saved by the v3.7.2 code itself (its
    package from `git archive v3.7.2`, in a child process) — nothing noted, every
    mapping's entry kept with its board; there PLC-1 raw resets as before (its profile's
    webhook) and Telnet console (the profile "") pulls with the built-in settings, its
    "return to the default" refused (no profile is named ''); 3.7.2's save keeps the
    boards, and 3.8.0 reads them back as they were. Local only when the clone has no
    v3.7.2 tag (CI's shallow checkout): said and skipped.

Run: python3 tests/config/test_upgrade_from_3_7.py
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port
from tests.config.test_upgrade_from_2_7 import walk
from tests.config.test_upgrade_from_3_2 import (TOKEN, call, dump, expected_changes,
                                                expected_notes)

from ser2netweb import __version__
from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv.profile import REDACTED
from ser2netweb.config import AppConfig, ConfigStore

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
FIXTURE = os.path.join(HERE, "fixtures", "config-3.7.2.json")
PLC, TELNET, BRIDGE = "aaaa00000001", "aaaa00000002", "aaaa00000007"
SECRETS = ("dummy-stop-3.7.2", "dummy-login-3.7.2", "dummy-pdu-token-3.7.2",
           "pdu.example.invalid")
SNAPSHOT = {"id": "0123456789ab", "mapping": TELNET, "mapping_name": "Telnet console",
            "kind": "pull", "taken": 1765400000.0, "by": "op1", "job": "", "identity": {},
            "vars": {"bootdelay": "2"}, "size": None, "multiline": [], "unsafe": [],
            "notes": []}


def original() -> dict:
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)


def data_folder(data: str) -> None:
    """What 3.7.2 left in its data folder: Telnet console's snapshot (a pull)."""
    folder = os.path.join(data, "bootenv", TELNET)
    os.makedirs(folder)
    with open(os.path.join(folder, "1765400000000-0123456789ab.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SNAPSHOT, fh)


def test_roundtrip(orig: dict) -> None:
    cfg = AppConfig.from_dict(copy.deepcopy(orig))
    cfg.validate()
    assert cfg.load_notes == expected_notes(orig), cfg.load_notes
    saved = json.loads(json.dumps(cfg.to_dict()))
    diffs = {p: n for p, _o, n in walk(orig, saved)}
    assert diffs == expected_changes(orig), f"unexpected changes: {diffs}"
    assert cfg.bootenv_migrated == {} and not any(
        "board" in e for e in cfg.bootenv["mappings"].values())
    print("load + validate + save: every 3.7.2 value kept, nothing noted, nothing moved "
          "by from_dict  OK")


def migrated(orig: dict) -> tuple[AppConfig, str]:
    """The start's load of the fixture with its data folder; (config, the folder)."""
    root = tempfile.mkdtemp(prefix="s2n_up37_")
    path = os.path.join(root, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(orig, fh)
    data_folder(root)
    return ConfigStore(path).load(), root


def test_migration(orig: dict) -> dict:
    cfg, root = migrated(orig)
    try:
        assert cfg.bootenv_migrated == {"from_profile": 2, "used": 1, "none": 4}, \
            cfg.bootenv_migrated
        notes = [n for n in cfg.load_notes if n.startswith("bootloader:")]
        assert notes == [
            "bootloader: mapping 'PLC-1 raw': board settings taken from profile 'lab-uboot'",
            "bootloader: mapping 'Telnet console': its bootloader was used before: U-Boot "
            "with the built-in settings",
            "bootloader: mapping 'Serial bridge': board settings taken from profile "
            "'dev-cli'"], notes
        maps = cfg.bootenv["mappings"]
        lab = orig["bootenv"]["profiles"]["lab-uboot"]
        plc = maps[PLC]["board"]
        assert plc == boardmod.from_profile(lab) and plc["type"] == "uboot"
        assert plc["options"]["reset"]["webhook_mode"] == "two_step" and \
            plc["options"]["prompt"] == "=> " and plc["options"]["autoboot"]["key"] == "text"
        assert plc["options"]["line_delay_ms"] == 20 and plc["options"]["linux"]["sudo"] is True
        assert plc["credentials"] == lab["credentials"]
        assert {k: v for k, v in maps[PLC].items() if k != "board"} == \
            orig["bootenv"]["mappings"][PLC]   # (its default environment as it was)
        bridge = maps[BRIDGE]["board"]
        assert bridge["type"] == "custom" and bridge["custom"]["set"] == \
            "config set {name} {value}" and bridge["options"]["prompt"] == "dev> "
        assert maps[TELNET] == {"profile": "", "board": boardmod.default_board("uboot")}
        assert set(maps) == {PLC, TELNET, BRIDGE}
        assert cfg.bootenv["profiles"] == orig["bootenv"]["profiles"]   # (kept: legacy)
        # idempotent: a second load of the same file moves the same, the saved one nothing
        again = ConfigStore(os.path.join(root, "config.json")).load()
        assert again.bootenv == cfg.bootenv
        out = json.loads(json.dumps(cfg.to_dict()))
        with open(os.path.join(root, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh)
        third = ConfigStore(os.path.join(root, "config.json")).load()
        assert third.bootenv_migrated == {} and third.bootenv == cfg.bootenv
        # (only the bootenv section changed, and only by the boards)
        diffs = {p for p, _o, _n in walk(orig, out)}
        assert all(p[:2] == ("bootenv", "mappings") or p == ("written_by",) for p in diffs), \
            diffs
        print("migration at the first start: PLC-1 raw and Serial bridge get their profile's "
              "settings (U-Boot, custom), Telnet console U-Boot's built-in (its snapshots), "
              "the others none; notes; the profiles kept; idempotent  OK")
        return out
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ start-up
def test_prepare_config(orig: dict) -> None:
    from ser2netweb import runtime
    root = tempfile.mkdtemp(prefix="s2n_up37p_")
    try:
        path = os.path.join(root, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(dump(orig))
        data_folder(root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SER2NETWEB_")}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(ConfigStore, "save",
                                   side_effect=OSError(28, "No space left on device")):
                _store, cfg = runtime.prepare_config(path)
            assert any("could not update config.json at start-up" in n and
                       "the mappings' bootloader settings are moved again at the next start"
                       in n for n in cfg.load_notes), cfg.load_notes
            assert audit_lines(root) == []
            with open(path, encoding="utf-8") as fh:
                assert json.load(fh) == orig   # (nothing written)
            _store, cfg = runtime.prepare_config(path)
            assert cfg.bootenv_migrated == {"from_profile": 2, "used": 1, "none": 4}
            assert len(audit_lines(root)) == 1
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            assert set(saved["bootenv"]["mappings"]) == {PLC, TELNET, BRIDGE}
        print("start-up: a save that fails is said (moved again next time), nothing "
              "audited; the next start saves and audits once  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ the server
def boot_config(orig: dict, port: int) -> dict:
    """The fixture with free ports for what listens and nothing that reaches past this
    machine (as test_upgrade_from_3_2's, and Syslog on 127.0.0.1)."""
    from tests.config.test_upgrade_from_3_2 import boot_config as boot32
    boot = boot32(orig, port)
    boot["syslog"].update(host="127.0.0.1", port=free_port())
    return boot


def audit_lines(data: str) -> list[str]:
    try:
        with open(os.path.join(data, "audit.log"), encoding="utf-8") as fh:
            return [ln for ln in fh if "\tbootenv_board_migrated\t" in ln]
    except FileNotFoundError:
        return []


def test_server(orig: dict) -> None:
    root = tempfile.mkdtemp(prefix="s2n_up37s_")
    try:
        srv = Server(data_dir=os.path.join(root, "data"))
        boot = boot_config(orig, srv.port)
        with open(srv.config_path, "w", encoding="utf-8") as fh:
            fh.write(dump(boot))
        data_folder(srv.data)
        with srv:
            log = srv.output()
            assert "Traceback" not in log, log[-3000:]
            assert "bootloader: mapping 'PLC-1 raw': board settings taken from profile " \
                "'lab-uboot'" in log, log[-3000:]
            saved = srv.saved_config()
            assert saved["written_by"] == __version__
            maps = saved["bootenv"]["mappings"]
            assert {mid: e["board"]["type"] for mid, e in maps.items()} == {
                PLC: "uboot", TELNET: "uboot", BRIDGE: "custom"}, maps
            diffs = {p for p, _o, _n in walk(boot, saved)}
            assert all(p[:2] == ("bootenv", "mappings") or p == ("written_by",)
                       for p in diffs), diffs
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()], \
                "the untouched 3.7.2 config.json is not in backups/"
            lines = audit_lines(srv.data)
            assert len(lines) == 1 and lines[0].split("\t")[3] == (
                "bootloader settings moved from the profiles to the mappings: 2 from their "
                "default environment's profile, 1 used before (U-Boot, built-in settings), "
                "4 without a bootloader"), lines
            # no secret in a view: the boards and the profiles REDACTED (an operator's token)
            st, doc = call(srv.base, "GET", f"/api/v1/mappings/{PLC}/bootenv/board", TOKEN)
            assert st == 200 and doc["board"]["credentials"]["stop_string"] == REDACTED, doc
            st, profiles = call(srv.base, "GET", "/api/v1/bootenv/profiles", TOKEN)
            st2, rows = call(srv.base, "GET", "/api/v1/bootenv/rows", TOKEN)
            assert st == st2 == 200 and rows[TELNET] == {"type": "uboot",
                                                        "status": "no_default",
                                                        "dirty": False}, rows
            assert rows[PLC]["status"] == "unread" and rows["aaaa00000003"]["type"] == "none"
            for text in (json.dumps(doc), json.dumps(profiles)):
                assert not any(s in text for s in SECRETS), text[:2000]
            assert all(p["legacy_board"] for p in profiles["profiles"]), profiles
            # an admin's change through the pages: the board set to none (kept as such: a
            # later start's migration — this build may still say 3.7 — leaves it alone)
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            req = urllib.request.Request(
                srv.base + f"/api/mappings/{TELNET}/bootenv/board", method="PUT",
                data=json.dumps({"type": "none"}).encode(),
                headers={"X-CSRF-Token": admin.csrf(), "Content-Type": "application/json"})
            st, _h, body = admin._open(req)
            assert st == 200 and json.loads(body)["board"]["type"] == "none", (st, body)
            assert srv.saved_config()["bootenv"]["mappings"][TELNET] == {
                "profile": "", "board": {"type": "none"}}   # (kept: an admin's choice)
            print("boot: the moved settings saved once (the 3.7.2 file in backups/), audited "
                  "with the counts, noted in the log; no secret in a view; rows; an admin's "
                  "change  OK")
            saved = srv.saved_config()
            srv.stop()
            srv.start()
            assert srv.saved_config() == saved, "a restart changed config.json"
            assert len(audit_lines(srv.data)) == 1, audit_lines(srv.data)
            assert "board settings taken from" not in srv.output().split(
                "ser2netweb starting")[-1], srv.output()[-2000:]
            assert "Traceback" not in srv.output(), srv.output()[-3000:]
            print("after a restart: nothing moved again, nothing audited  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ back to 3.7.2
CHILD = r'''
import json, os, sys
root, path, out = sys.argv[1:4]
sys.path.insert(0, root)
import ser2netweb
assert os.path.dirname(ser2netweb.__file__).startswith(root), ser2netweb.__file__
assert ser2netweb.__version__ == "3.7.2", ser2netweb.__version__
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.bootenv.service import BootEnv, Source
with open(path, encoding="utf-8") as fh:
    doc = json.load(fh)
cfg = AppConfig.from_dict(doc)
seen = {"notes": [n for n in cfg.load_notes if "newer version" not in n],
        "unknown": cfg.unknown_keys,
        "entries": {mid: sorted(e) for mid, e in cfg.bootenv["mappings"].items()}}
state = type("State", (), {"config": cfg, "data_dir": None})()
env = BootEnv(state)
plc = env.connection_profile("aaaa00000001")
seen["plc_reset"] = plc["options"]["reset"]["method"] + "/" + \
    plc["options"]["reset"]["webhook_mode"]
seen["plc_prompt"] = plc["options"]["prompt"]
telnet = env.connection_profile("aaaa00000002")
seen["telnet_reset"] = telnet["options"]["reset"]["method"]
seen["telnet_name"] = env.connection_name("aaaa00000002")
try:
    env.resolve("aaaa00000002", Source("default"), None)
    seen["telnet_default"] = "resolved"
except LookupError as e:
    seen["telnet_default"] = str(e)
ConfigStore(out).save(cfg)   # (what 3.7.2 writes back)
print(json.dumps(seen))
'''


def test_downgrade(written: dict) -> None:
    found = subprocess.run(["git", "cat-file", "-e", "v3.7.2:ser2netweb"], cwd=ROOT,
                           capture_output=True)
    if found.returncode:
        print("downgrade: skipped (local only: this clone has no v3.7.2 tag — "
              "git fetch --tags)")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_down37_")
    try:
        archive = subprocess.run(["git", "archive", "v3.7.2", "ser2netweb"], cwd=ROOT,
                                 check=True, capture_output=True).stdout
        code = os.path.join(tmp, "code")
        os.makedirs(code)
        subprocess.run(["tar", "-x", "-C", code], input=archive, check=True)
        path = os.path.join(tmp, "written.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(written, fh)
        out = os.path.join(tmp, "data", "config.json")
        res = subprocess.run([sys.executable, "-c", CHILD, code, path, out], cwd=tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert res.returncode == 0, res.stderr[-3000:]
        seen = json.loads(res.stdout.strip().splitlines()[-1])
        assert seen["notes"] == [] and seen["unknown"] == [], seen
        assert seen["entries"] == {PLC: ["board", "expect", "mode", "profile", "values"],
                                   TELNET: ["board", "profile"],
                                   BRIDGE: ["board", "mode", "profile", "values"]}, seen
        assert seen["plc_reset"] == "webhook/two_step" and seen["plc_prompt"] == "=> ", seen
        assert seen["telnet_reset"] == "none" and seen["telnet_name"] == "", seen
        assert seen["telnet_default"] == "no profile is named ''", seen
        # 3.7.2's save keeps the boards; 3.8.0 reads them back as they were
        with open(out, encoding="utf-8") as fh:
            back = json.load(fh)
        assert back["written_by"] == "3.7.2" and \
            back["bootenv"]["mappings"] == written["bootenv"]["mappings"]
        cfg = ConfigStore(out).load()
        assert cfg.bootenv_migrated == {} and cfg.to_dict()["bootenv"] == written["bootenv"]
        print("downgrade: 3.7.2 reads the file 3.8.0 wrote without a note and keeps every "
              "board; PLC-1 raw resets by its profile's webhook there, Telnet console pulls "
              "with the built-in settings (its return to the default refused); 3.7.2's save "
              "read back by 3.8.0 as it was  OK")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    orig = original()
    test_roundtrip(orig)
    written = test_migration(orig)
    test_downgrade(written)
    test_prepare_config(orig)
    test_server(orig)
    print("\nPASS: upgrade from a v3.7.2 config and data folder (board settings), and back")


if __name__ == "__main__":
    main()
