"""A mapping's board (3.8.0, #251: ser2netweb/bootenv/board.py): its bootloader's type and
the connection settings that were a profile's up to 3.7, in-process (no port runs).

  * the model: checked with profile.py's checks (types, unknown fields, a profile-only
    option refused, a webhook reset's URLs, secrets kept / cleared), views without
    secrets, what a job runs with (the board's settings, the profile's profile-only
    options), a 3.7 profile's settings as a board, whether a profile still carries some;
  * config.json: a board normalized at load (one that can't be read kept, said), an
    entry with nothing in it not written, a mapping's copy;
  * the migration (board.migrate, config.migrate_boards): a default environment's
    profile, a profile that is gone or can't be read, a mapping used before (snapshots, a
    mark, a power-on record, a bootloader job), the others none; only for a config.json
    written before 3.8.0; idempotent;
  * the newest snapshot per mapping kept in memory (saves, deletes, prunes);
  * the service: no bootloader (no_bootloader), settings that can't be read (invalid), a
    profile of the other type refused (path profile), the profile-only options of a
    pull, each mapping's status against its default environment — a snapshot read again
    only when something changed;
  * REST and the pages' calls: GET / PUT /mappings/{id}/bootloader (who may, checks,
    secrets,
    the audit without them, type none keeping the settings), the default environment's
    PUT / DELETE keeping the board, /bootenv/rows, `bootloader` in /bootenv/mappings and
    /bootenv/defaults, 409 no_bootloader before any job (REST and the page's language), a
    bulk's row, a profile's PUT keeping its 3.7 board settings, `legacy_board`, the token
    scope (GET board and rows, not PUT), .../bootenv/board still the variable named board;
  * a mapping's duplicate: its board (secrets included, on the server) and its default
    environment's profile, mode and RAM address — not its values and identity, nor the
    reset webhook's outlet (its URLs and header line: the copy's reset is none).

Run: python3 tests/bootenv/test_bootenv_board.py
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import board, board_of, split
from tests.bootenv.test_bootenv_routes import (A, ADMIN_T, B, C, CSRF, Client, audit, check,
                                               clients, config, failing_write, saved)

from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv.profile import BOARD_OPTIONS, PROFILE_ONLY, REDACTED, parse_profile
from ser2netweb.bootenv.service import NO_BOOTLOADER, Source, Target
from ser2netweb.config import AppConfig, ConfigStore, migrate_boards
from ser2netweb.sequences.jobs import JobRefused, Who
from ser2netweb.sequences.model import SequenceError

WHO = Who("admin", "admin", "admin", "127.0.0.1")
PDU = "https://pdu.lan/outlets/{outlet}"
LEGACY = {"type": "uboot", "vars": {"bootdelay": "3", "k": "{outlet}"},
          "params": [{"name": "outlet", "default": "1"}],
          "options": {"method": "B", "protected": ["serial#"], "prompt": "=> ",
                      "char_delay_ms": 5, "reset": {"method": "webhook",
                                                    "webhook_mode": "two_step"},
                      "autoboot": {"key": "text"}},
          "credentials": {"stop_string": "st0p", "webhook_off_url": PDU + "/off",
                          "webhook_on_url": PDU + "/on", "webhook_header": "X-Key: k3y"}}


def raises(fn, exc, contains="", path=None):
    try:
        fn()
    except exc as e:
        assert contains in str(e), (contains, str(e))
        if path is not None:
            assert e.path == path, (path, e.path)
        return e
    raise AssertionError(f"{exc.__name__} was not raised")


# ------------------------------------------------------------------ the model
def test_model():
    plain = boardmod.default_board()
    assert plain["type"] == "none" and set(plain["options"]) == set(BOARD_OPTIONS)
    assert not set(plain["options"]) & set(PROFILE_ONLY) and boardmod.is_plain(plain)
    assert boardmod.parse_board(None) == plain == boardmod.parse_board({})
    assert not boardmod.is_plain(boardmod.default_board("uboot"))
    # profile.py's checks, the board's paths
    for raw, path in (([], "board"), ({"kind": "uboot"}, "board"),
                      ({"type": "barebox"}, "board.type"),
                      ({"options": {"method": "A"}}, "board.options"),
                      ({"options": {"ram_addr": "0x1"}}, "board.options"),
                      ({"options": {"timeout_s": 0}}, "board.options.timeout_s"),
                      ({"options": {"reset": {"method": "power"}}}, "board.options.reset.method"),
                      ({"options": {"reset": {"command": "reset; boot"}}},
                       "board.options.reset.command"),
                      ({"options": {"linux": {"tmp_dir": "tmp"}}}, "board.options.linux.tmp_dir"),
                      ({"custom": {"set": "x"}}, "board.custom.set"),
                      ({"credentials": {"token": "x"}}, "board.credentials"),
                      ({"credentials": {"webhook_url": "ftp://x"}},
                       "board.credentials.webhook_url"),
                      ({"options": {"reset": {"method": "webhook"}}},
                       "board.credentials.webhook_url")):
        e = raises(lambda raw=raw: boardmod.parse_board(raw), SequenceError)
        assert e.path == path, (raw, e.path, str(e))
    assert boardmod.problem({"type": "barebox"}) and boardmod.problem("x")
    assert boardmod.problem(plain) == ""
    # secrets: REDACTED or left out keeps the stored one, "" clears it; views never show it
    full = boardmod.parse_board({"type": "uboot", "credentials": LEGACY["credentials"],
                                 "options": {k: v for k, v in LEGACY["options"].items()
                                             if k in BOARD_OPTIONS}})
    shown = boardmod.view(full)
    assert shown["credentials"]["stop_string"] == REDACTED and "k3y" not in json.dumps(shown)
    assert shown["credentials"]["webhook_url"] == "" and full["credentials"]["stop_string"] \
        == "st0p"
    assert boardmod.parse_board(shown, full) == full
    assert boardmod.parse_board({**shown, "credentials": {}}, full) == full
    cleared = boardmod.parse_board({**shown, "credentials": {"stop_string": ""}}, full)
    assert cleared["credentials"]["stop_string"] == "" and \
        cleared["credentials"]["webhook_header"] == "X-Key: k3y"
    # the stored board (section "boards"); a type this version doesn't know is none
    assert boardmod.of({}, "m1") == plain and boardmod.kind_of(None) == "none"
    assert boardmod.of({"boards": {"m1": "x"}}, "m1") == plain
    assert boardmod.kind_of({}) == "none" and boardmod.kind_of({"type": "uboot"}) == "uboot"
    assert boardmod.kind_of({"type": "barebox"}) == "none" and boardmod.kind_of("x") == "none"
    # parts that are no objects (a hand edit): left out at load, said; views never fail
    notes: list[str] = []
    assert boardmod.sanitized("x", "m1", notes) is None and "not an object" in notes[-1]
    fixed = boardmod.sanitized({"type": "uboot", "credentials": "x", "options": [1],
                                "custom": {"save": "s"}}, "m1", notes)
    assert fixed == {"type": "uboot", "custom": {"save": "s"}} and len(notes) == 3, notes
    assert "options is not an object" in notes[1] and "credentials is not" in notes[2]
    assert boardmod.view({"type": "uboot", "credentials": "x"})["credentials"] == {}
    assert boardmod.parse_board({"type": "uboot"}, {"credentials": "x"})["credentials"][
        "stop_string"] == ""
    # what a job runs with: the profile's variables and profile-only options, the board's
    # settings, secrets and type; templates only for type custom
    prof = parse_profile(LEGACY)[0]
    other = boardmod.parse_board({"type": "uboot", "options": {"prompt": "# ",
                                                               "timeout_s": 7}})
    item = boardmod.merged(prof, other)
    assert item["vars"] == prof["vars"] and item["params"] == prof["params"]
    assert item["options"]["method"] == "B" and item["options"]["protected"] == ["serial#"]
    assert item["options"]["prompt"] == "# " and item["options"]["timeout_s"] == 7
    assert item["options"]["reset"]["method"] == "none" and item["credentials"]["stop_string"] \
        == "" and "custom" not in item and item["type"] == "uboot"
    custom = boardmod.parse_board({"type": "custom", "custom": {"save": "cfg save"}})
    item = boardmod.merged({"vars": {}, "options": {}}, custom)
    assert item["type"] == "custom" and item["custom"]["save"] == "cfg save"
    assert item["options"]["method"] == "auto"   # (built-in: the profile gave none)
    # a 3.7 profile's settings as a board; whether a profile still carries some
    got = boardmod.from_profile(LEGACY)
    assert got["type"] == "uboot" and got["options"]["prompt"] == "=> "
    assert got["options"]["reset"]["webhook_mode"] == "two_step" and \
        got["credentials"]["webhook_header"] == "X-Key: k3y" and "method" not in got["options"]
    cu = boardmod.from_profile({"type": "custom", "custom": {"read": "show"}})
    assert cu["type"] == "custom" and cu["custom"]["read"] == "show"
    raises(lambda: boardmod.from_profile({"vars": {"a b": "1"}}), SequenceError)
    assert boardmod.legacy_board(LEGACY) and boardmod.legacy_board(
        {"type": "custom", "custom": {"read": "show"}})
    assert boardmod.legacy_board({"vars": {}, "credentials": {"login_password": "x"}})
    assert not boardmod.legacy_board({"vars": {"a": "1"}, "options": {"method": "B"}})
    assert not boardmod.legacy_board({"type": "custom"})
    assert not boardmod.legacy_board({"vars": {"a b": "1"}})   # (can't be read: no note)
    # the test helpers say the same
    p37, b37 = split(LEGACY)
    assert "credentials" not in p37 and set(p37["options"]) == {"method", "protected"}
    assert board_of(LEGACY) == got
    print("model: profile.py's checks on the board's paths, secrets kept and cleared, views, "
          "a job's settings (board + profile-only), a 3.7 profile as a board, legacy  OK")


def test_section():
    notes: list[str] = []
    raw = {"mappings": {"m3": {"profile": "p", "values": {}, "mode": "merge"}},
           "boards": {"m1": {"type": "uboot", "options": {"prompt": "# "}},
                      "m2": {"type": "barebox"}, "m7": {"type": "uboot", "credentials": "x"},
                      "m8": "x", "bad id": {"type": "uboot"}}}
    s = sect.normalize(raw, notes)
    assert s["boards"]["m1"] == board(options={"prompt": "# "}), s
    assert s["boards"]["m2"] == {"type": "barebox"}, s   # (kept as it was)
    assert s["boards"]["m7"] == board(), s                # (its credentials left out)
    assert "m8" not in s["boards"] and "bad id" not in s["boards"]
    assert s["mappings"] == raw["mappings"]   # (3.7's shape, as it was)
    assert len(notes) == 4 and any("m2" in n and "no job runs on it" in n for n in notes), notes
    assert sect.normalize({"boards": []}, notes)["boards"] == {} and "boards is not" in notes[-1]
    # written: an admin's type none compactly (the defaults filled in again at load)
    s["boards"]["m5"] = boardmod.default_board()
    s["boards"]["m6"] = board("none", options={"prompt": "x"})
    out = sect.to_raw(s)
    assert set(out["boards"]) == {"m1", "m2", "m5", "m6", "m7"}, out
    assert out["boards"]["m5"] == {"type": "none"} and out["mappings"] == raw["mappings"]
    assert out["boards"]["m6"]["options"]["prompt"] == "x"
    assert s["boards"]["m5"] == boardmod.default_board()   # (in memory: whole)
    assert sect.normalize(out, [])["boards"]["m5"] == boardmod.default_board()
    assert "boards" not in sect.to_raw({"profiles": {}, "mappings": {}, "boards": {}})
    assert sect.default_of(s, "m1") is None and sect.default_of(s, "zz") is None
    assert sect.default_of(s, "m3") == {"profile": "p", "values": {}, "mode": "merge"}
    assert sect.default_of({"mappings": {"m9": {"profile": ""}}}, "m9") is None
    # a mapping's copy: its board and its default's profile, mode and RAM address
    s["mappings"]["src"] = {"profile": "p", "values": {"ip": "1.2.3.4"}, "mode": "exact",
                            "ram_addr": "0x41000000", "expect": {"serial#": "X1"}}
    s["boards"]["src"] = board(credentials={"stop_string": "s3"})
    assert sect.copy_entry(s, "src", "dst")
    assert s["mappings"]["dst"] == {"profile": "p", "values": {}, "mode": "exact",
                                    "ram_addr": "0x41000000"}, s["mappings"]["dst"]
    assert s["boards"]["dst"] == s["boards"]["src"] and \
        s["boards"]["dst"] is not s["boards"]["src"]
    assert sect.copy_entry(s, "m1", "dst2") and "dst2" not in s["mappings"] and \
        s["boards"]["dst2"] == s["boards"]["m1"]
    assert sect.copy_entry(s, "m3", "dst4") and "dst4" not in s["boards"]
    assert not sect.copy_entry(s, "zz", "dst3") and not sect.copy_entry(s, "m5", "dst3")
    assert "dst3" not in s["mappings"] and "dst3" not in s["boards"]
    # the defaults and boards of mappings that are gone
    sect.prune(s, {"m1", "m3"})
    assert set(s["boards"]) == {"m1"} and set(s["mappings"]) == {"m3"}
    print("section: boards normalized (one that can't be read kept, said; parts that are "
          "no objects left out), type none written compactly, default_of, a copy, prune  OK")


# ------------------------------------------------------------------ the migration
def test_migration():
    prof = parse_profile(LEGACY)[0]
    section = {"profiles": {"lab": prof, "broken": {"vars": {"a b": "1"}},
                            "cu": parse_profile({"type": "custom",
                                                 "custom": {"read": "show"}})[0]},
               "mappings": {"m1": {"profile": "lab", "values": {"outlet": "2"}},
                            "m2": {"profile": "gone"}, "m3": {"profile": "broken"},
                            "m4": {"profile": "cu"}, "m9": {"profile": "lab"}},
               "boards": {"m9": board("none")}}
    maps = [(f"m{i}", f"M{i}") for i in range(1, 10)]
    notes: list[str] = []
    before = copy.deepcopy(section["mappings"])
    counts = boardmod.migrate(section, maps, {"m5", "m6", "m9"}, notes)
    b = section["boards"]
    assert counts == {"from_profile": 4, "used": 2, "none": 2}, counts
    assert section["mappings"] == before   # (the defaults as they were: 3.7's shape)
    assert b["m1"] == boardmod.from_profile(prof)
    assert b["m2"] == b["m3"] == b["m5"] == b["m6"] == boardmod.default_board("uboot")
    assert b["m4"]["type"] == "custom" and b["m4"]["custom"]["read"] == "show"
    assert "m7" not in b and "m8" not in b and b["m9"]["type"] == "none"
    assert notes[0] == "bootloader: mapping 'M1': board settings taken from profile 'lab'"
    assert "profile 'gone' can't be read (profile: it is gone)" in notes[1], notes
    assert "profile 'broken' can't be read" in notes[2] and "U-Boot with the built-in" \
        in notes[2], notes
    assert notes[4] == ("bootloader: mapping 'M5': its bootloader was used before: U-Boot "
                        "with the built-in settings"), notes
    assert len(notes) == 6, notes
    assert boardmod.audit_text(counts) == (
        "bootloader settings moved from the profiles to the mappings: 4 from their default "
        "environment's profile, 2 used before (U-Boot, built-in settings), 2 without a "
        "bootloader")
    # idempotent: a mapping with a board is left alone
    again = copy.deepcopy(section)
    notes2: list[str] = []
    assert boardmod.migrate(again, maps, {"m7"}, notes2) == {"from_profile": 0, "used": 1,
                                                             "none": 1}
    assert {k: v for k, v in again["boards"].items() if k != "m7"} == section["boards"]
    # which config.json is due: before 3.8.0, or not saying
    for writer, due in ((None, True), ("", True), (7, True), ("dev", True), ("3.7.2", True),
                        ("2.9.0rc1", True), ("3.8.0", False), ("3.8.0rc1", False),
                        ("3.10.1", False), ("4.0", False)):
        assert boardmod.due(writer) is due, writer
    print("migration: a default's profile (U-Boot, custom; gone or unreadable: built-in), "
          "used before: U-Boot, the others none; the defaults untouched; notes; idempotent; "
          "which writer  OK")


def test_used_on_disk():
    with tempfile.TemporaryDirectory() as d:
        ids = {"a1", "a2", "a3", "a4", "a5", "a6"}
        assert boardmod.used_on_disk(d, ids) == set()
        snaps = os.path.join(d, "bootenv")
        os.makedirs(os.path.join(snaps, "a1"))
        with open(os.path.join(snaps, "a1", "1700000000000-0123456789ab.json"), "w") as fh:
            fh.write("{}")
        os.makedirs(os.path.join(snaps, "a2"))
        with open(os.path.join(snaps, "a2", "dirty.json"), "w") as fh:
            fh.write("{}")
        os.makedirs(os.path.join(snaps, "a6"))   # (empty: nothing was kept)
        with open(os.path.join(snaps, "power-on.json"), "w") as fh:
            json.dump({"a3": {"token": "t"}, "gone": {"token": "u"}}, fh)
        jobs = os.path.join(d, "jobs")
        os.makedirs(jobs)
        for i, (kind, mid) in enumerate((("bootenv", "a4"), ("run", "a5"),
                                         ("bootenv", "zz"))):
            with open(os.path.join(jobs, f"170000000000{i}-{i:016x}.json"), "w") as fh:
                json.dump({"id": f"{i:016x}", "kind": kind, "mapping": mid}, fh)
        with open(os.path.join(jobs, "1700000000009-00000000000000ff.json"), "w") as fh:
            fh.write("{cut")
        with open(os.path.join(jobs, "notes.txt"), "w") as fh:
            fh.write("x")
        assert boardmod.used_on_disk(d, ids) == {"a1", "a2", "a3", "a4"}
        assert boardmod.used_on_disk(d, {"a1"}) == {"a1"}   # (all found: no job read)
        with open(os.path.join(snaps, "power-on.json"), "w") as fh:
            fh.write("{cut")
        assert boardmod.used_on_disk(d, ids) == {"a1", "a2", "a4"}
    print("used on disk: snapshots, a mark, a power-on record, a bootloader job; empty "
          "folders, other jobs and files that can't be read are nothing  OK")


def test_config_migration():
    """config.migrate_boards through ConfigStore.load (a start's), and its counts."""
    doc = {"written_by": "3.7.2",
           "mappings": [{"id": mid, "name": mid.upper(), "serial": {"port": f"/dev/{mid}"},
                         "network": {"port": 4000 + i}}
                        for i, mid in enumerate(("m1", "m2", "m3"))],
           "bootenv": {"profiles": {"lab": parse_profile(LEGACY)[0]},
                       "mappings": {"m1": {"profile": "lab", "values": {}, "mode": "merge"}}}}
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.makedirs(os.path.join(d, "bootenv", "m2"))
        with open(os.path.join(d, "bootenv", "m2", "dirty.json"), "w") as fh:
            fh.write("{}")
        cfg = ConfigStore(path).load()
        assert cfg.bootenv_migrated == {"from_profile": 1, "used": 1, "none": 1}
        assert boardmod.kind_of(cfg.bootenv["boards"]["m1"]) == "uboot"
        assert cfg.bootenv["boards"]["m2"] == boardmod.default_board("uboot")
        assert "m3" not in cfg.bootenv["boards"] and set(cfg.bootenv["mappings"]) == {"m1"}
        assert [n for n in cfg.load_notes if n.startswith("bootloader:")] == [
            "bootloader: mapping 'M1': board settings taken from profile 'lab'",
            "bootloader: mapping 'M2': its bootloader was used before: U-Boot with the "
            "built-in settings"], cfg.load_notes
        # (written: every secret where an admin's save keeps it; the profile's too)
        out = cfg.to_dict()["bootenv"]
        assert out["boards"]["m1"]["credentials"]["stop_string"] == "st0p"
        assert out["profiles"]["lab"]["credentials"]["stop_string"] == "st0p"
        # a config.json of 3.8.0: no migration (a mapping without a board stays none)
        doc2 = {**doc, "written_by": "3.8.0"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc2, fh)
        cfg = ConfigStore(path).load()
        assert cfg.bootenv_migrated == {} and cfg.bootenv["boards"] == {}
        # nothing to move (every mapping has a board, or none was used): {}
        cfg = AppConfig.from_dict(doc)
        assert migrate_boards(cfg, None, d) == {"from_profile": 1, "used": 1, "none": 1}
        assert migrate_boards(cfg, None, d) == {} and migrate_boards(cfg, None, "") == {}
        bare = AppConfig.from_dict({"mappings": doc["mappings"]})
        assert migrate_boards(bare, "3.0.0", "") == {} and bare.bootenv["mappings"] == {}
        assert migrate_boards(AppConfig.from_dict({}), None, d) == {}   # (no mapping)
    print("config: migrated at load when written before 3.8.0 (notes, counts, secrets kept "
          "on disk), not for 3.8.0, nothing to do: {}  OK")


# ------------------------------------------------------------------ snapshots' index
def test_latest_index():
    from ser2netweb.bootenv.snapshots import Snapshots
    with tempfile.TemporaryDirectory() as d:
        store = Snapshots(d)
        assert store.latest_of("m1") is None   # (built now: nothing)
        first = store.save("m1", "M1", "pull", {"a": "1"})
        assert store.latest_of("m1")[0] == first["id"]
        time.sleep(0.01)   # (the files are named by the millisecond they were taken)
        second = store.save("m1", "M1", "after", {"a": "2"})
        sid, path = store.latest_of("m1")
        assert sid == second["id"] and store.read(path)["vars"] == {"a": "2"}
        assert store.delete(second["id"]) and store.latest_of("m1")[0] == first["id"]
        assert store.delete(first["id"]) and store.latest_of("m1") is None
        assert not store.delete(first["id"])
        store.save("m2", "M2", "pull", {"b": "1"})
        fresh = Snapshots(d)
        fresh.index()
        assert fresh.latest_of("m2") is not None and fresh.latest_of("m1") is None
        assert fresh.prune({"m1"}) == 1 and fresh.latest_of("m2") is None
        assert store.read(os.path.join(d, "nope.json")) is None
        with open(os.path.join(d, "bad.json"), "w") as fh:
            fh.write("[1]")
        assert store.read(os.path.join(d, "bad.json")) is None
        # a delete that fails (the file went meanwhile) says so
        third = store.save("m3", "M3", "pull", {"c": "1"})
        with mock.patch("os.remove", side_effect=OSError("busy")):
            assert not store.delete(third["id"])
        assert store.latest_of("m3")[0] == third["id"]
    print("snapshots: each mapping's newest kept by save, delete and prune; read  OK")


# ------------------------------------------------------------------ the service
def test_service():
    bootenv = {"profiles": {"base": {"vars": {"bootdelay": "3", "ip": "{ip}"},
                                     "params": [{"name": "ip", "kind": "ipv4"}],
                                     "options": {"method": "B", "protected": ["serial#"]}},
                            "cu": {"type": "custom", "vars": {"x": "1"}},
                            "plain": {"vars": {"x": "1"}}},
               "mappings": {A: {"profile": "base", "values": {"ip": "10.0.0.5"},
                                "mode": "merge"}},
               "boards": {A: board(), B: board("custom"),
                          C: {"type": "uboot", "options": {"timeout_s": 0}}}}
    with App(config(bootenv=bootenv)) as a:
        env = a.state.bootenv
        loop = a.loop
        assert [env.board_kind(m) for m in (A, B, C, "map_x")] == ["uboot", "custom",
                                                                   "uboot", "none"]
        assert env.board_or_why("map_x") == (None, NO_BOOTLOADER)
        brd, why = env.board_or_why(C)
        assert brd is None and why.startswith("the bootloader settings of this mapping can't "
                                              "be used: board.options.timeout_s"), why
        assert env.board_or_why(A)[0] == board()
        # jobs: refused before anything — no bootloader (409), settings that can't be read
        for start in (lambda m: env.start_pull(m, WHO),
                      lambda m: env.start_var(m, WHO, "x"),
                      lambda m: env.start_var(m, WHO, "x", "1", op="set")):
            e = raises(lambda s=start: s("map_x"), JobRefused, "no such mapping")
            a.state.config.mappings.append(copy.deepcopy(a.state.config.get_mapping(A)))
            a.state.config.mappings[-1].id = "map_n"
            try:
                e = raises(lambda s=start: s("map_n"), JobRefused, NO_BOOTLOADER)
                assert e.code == "no_bootloader", e
            finally:
                a.state.config.mappings.pop()
            e = raises(lambda s=start: s(C), JobRefused, "timeout_s")
            assert e.code == "invalid", e
        # a profile of the other type: refused (path profile) — applied, as a pull's
        # profile-only options, assigned as the default
        e = loop.run_until_complete(_araises(env.start_apply(B, WHO, Source("profile", "base"),
                                                             values={"ip": "10.0.0.1"}),
                                             SequenceError, "this is a U-Boot profile, and "
                                             "the bootloader of this mapping is another "
                                             "bootloader"))
        assert e.path == "profile", e
        loop.run_until_complete(_araises(env.start_apply(A, WHO, Source("profile", "cu")),
                                         SequenceError, "is U-Boot: use a profile of its type"))
        e = raises(lambda: env.start_pull(B, WHO, profile="base"), JobRefused,
                   "use a profile of its type")
        assert e.code == "invalid"
        raises(lambda: env.start_pull(A, WHO, profile="nope"), JobRefused,
               "no profile is named 'nope'")
        # the profile-only options a pull uses: the one named, else the default's (when of
        # the board's type), else the built-in ones of the board's type
        item, name = env.profile_part(A)
        assert name == "base" and item["options"]["method"] == "B"
        item, name = env.profile_part(B)
        assert name == "" and item["type"] == "custom" and item["options"]["method"] == "auto"
        a.state.config.bootenv["mappings"][B] = {"profile": "base", "values": {"ip": "1.1.1.1"}}
        assert env.profile_part(B)[1] == "" and "of its type" in env.default_problem(B)
        assert env.default_diff(B, {})[0] is None
        item = env.connection_profile(A, "plain")
        assert item["options"]["method"] == "auto" and item["options"]["timeout_s"] == 10
        del a.state.config.bootenv["mappings"][B]
        # a bulk: a member without a bootloader, or of the other type, is a row
        rows = loop.run_until_complete(_araises(env.start_bulk(
            WHO, Source("profile", "plain"), [Target(A), Target(B), Target(C)]),
            JobRefused, "some mappings or values are not right")).rows
        assert [r["mapping"] for r in rows] == [B, C], rows
        assert rows[0]["error"] == ("profile: this is a U-Boot profile, and the bootloader of "
                                    "this mapping is another bootloader: use a profile of its "
                                    "type"), rows
        assert rows[1]["error"].startswith("the bootloader settings of this mapping can't be "
                                           "used: board.options.timeout_s"), rows
        # the status against the default environment: read once, then from memory
        assert loop.run_until_complete(env.status_of(B)) == "no_default"
        assert env.default_diff(B, {}) == (None, "this mapping has no default environment")
        assert env.default_problem(B) == ""
        assert loop.run_until_complete(env.status_of("map_x")) == ""
        assert loop.run_until_complete(env.status_of(A)) == "unread"
        env.snapshots.save(A, "a", "pull", {"bootdelay": "3", "ip": "10.0.0.5",
                                            "serial#": "S1", "ver": "U-Boot"})
        reads = []
        real = env.snapshots.read

        def counting(path):
            reads.append(path)
            return real(path)
        with mock.patch.object(env.snapshots, "read", counting):
            assert loop.run_until_complete(env.status_of(A)) == "same"
            assert loop.run_until_complete(env.status_of(A)) == "same" and len(reads) == 1
            a.state.config.bootenv["mappings"][A]["values"] = {"ip": "10.0.0.6"}
            assert loop.run_until_complete(env.status_of(A)) == "differs" and len(reads) == 2
            a.state.config.bootenv["profiles"]["base"]["vars"]["ip"] = "10.0.0.5"
            assert loop.run_until_complete(env.status_of(A)) == "same" and len(reads) == 3
            time.sleep(0.01)   # (a newer millisecond: the newer file)
            env.snapshots.save(A, "a", "after", {"bootdelay": "1", "ip": "10.0.0.5"})
            assert loop.run_until_complete(env.status_of(A)) == "differs" and len(reads) == 4
            a.state.config.bootenv["mappings"][A]["profile"] = "gone"
            assert loop.run_until_complete(env.status_of(A)) == "problem"
            a.state.config.bootenv["mappings"][A]["profile"] = "base"
        # a snapshot that can't be read: as none
        sid, path = env.snapshots.latest_of(A)
        with open(path, "w") as fh:
            fh.write("{cut")
        a.state.config.bootenv["mappings"][A]["mode"] = "exact"   # (the cache misses)
        assert loop.run_until_complete(env.status_of(A)) == "unread"
        # every mapping's row, the marks
        loop.run_until_complete(env.put_mark(C, {"since": 1.0, "job": "j", "by": "x",
                                                 "detail": "x", "state": "left",
                                                 "mapping": C, "identity": {}}))
        env._status["gone_map"] = ("k", "same")
        rows = loop.run_until_complete(env.rows())
        assert rows == {A: {"type": "uboot", "status": "unread", "dirty": False},
                        B: {"type": "custom", "status": "no_default", "dirty": False},
                        C: {"type": "uboot", "status": "no_default", "dirty": True}}, rows
        assert "gone_map" not in env._status and env.marked(C) and not env.marked(A)
        # no store (no data folder): unread
        with mock.patch.object(env, "snapshots", None):
            assert loop.run_until_complete(env.status_of(A)) == "unread"
    print("service: no bootloader and unreadable settings refused, the other type refused, "
          "a pull's profile-only options, bulk rows, statuses read once, rows  OK")


async def _araises(aw, exc, contains=""):
    try:
        await aw
    except exc as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{exc.__name__} was not raised")


# ------------------------------------------------------------------ REST and pages
def test_rest():
    bootenv = {"profiles": {"base": {"vars": {"bootdelay": "3"}},
                            "cu": {"type": "custom", "vars": {"x": "1"}},
                            "legacy": parse_profile(LEGACY)[0]},
               "mappings": {A: {"profile": "base", "values": {}, "mode": "merge"}},
               "boards": {A: board()}}
    with App(config(bootenv=bootenv)) as a:
        view, op, admin, scoped, ui_op, ui_admin = clients(a)
        board_a = f"/mappings/{A}/bootloader"
        # ---- GET: operators and the scope (no secrets); not viewers
        st, out = view.call("GET", board_a)
        check(st, out, 403, "forbidden")
        st, out = Client(a, user="view").call("GET", board_a)
        assert st == 403, (st, out)
        st, out = op.call("GET", board_a)
        assert st == 200 and len(out.pop("rev")) == 24, out   # (its revision: a PUT may send it)
        assert out == {"mapping": A, "name": "a", "board": board(), "problem": "",
                       "may_edit": False}, out
        st, out = scoped.call("GET", f"/mappings/{B}/bootloader")
        assert st == 200 and out["board"] == boardmod.default_board() \
            and out["may_edit"] is False, out
        st, out = ui_admin.call("GET", board_a)
        assert st == 200 and out["may_edit"] is True, out
        st, out = op.call("GET", "/mappings/nope/bootloader")
        check(st, out, 404, "not_found")
        # ---- PUT: an admin's; the checks; written at once, audited without secrets
        body = {"type": "uboot", "options": {"prompt": "=> ", "reset": {
            "method": "webhook", "webhook_mode": "two_step"}},
            "credentials": {"webhook_off_url": "https://pdu.lan/off?key=sekret",
                            "webhook_on_url": "https://pdu.lan/on?key=sekret",
                            "stop_string": "st0p"}}
        st, out = op.call("PUT", board_a, body)
        check(st, out, 403, "forbidden", "board settings are edited with an admin's token")
        st, out = scoped.call("PUT", board_a, body)   # (outside its scope: the guard's)
        assert st == 403 and "Bootloader: apply" in json.dumps(out, ensure_ascii=False), out
        st, out = ui_op.call("PUT", board_a, body)
        assert st == 403, (st, out)
        for bad, path in (({**body, "type": "barebox"}, "board.type"),
                          ({**body, "extra": 1}, "board"),
                          ({"type": "uboot", "options": {"method": "A"}}, "board.options"),
                          ({"type": "uboot", "options": {"reset": {"method": "webhook"}}},
                           "board.credentials.webhook_url"),
                          ({"type": "uboot", "options": {"autoboot": {"regex": "("}}},
                           "board.options.autoboot.regex")):
            st, out = admin.call("PUT", board_a, bad)
            check(st, out, 400, "validation", path=path)
        st, out = admin.call("PUT", board_a, raw=b"{", headers={"Content-Type":
                                                                "application/json"})
        check(st, out, 400, "invalid_json")
        st, out = admin.call("PUT", "/mappings/nope/bootloader", body)
        check(st, out, 404, "not_found")
        with failing_write(a):
            st, out = admin.call("PUT", board_a, body)
            check(st, out, 500, "save_failed")
        assert a.state.config.bootenv["boards"][A] == board()
        st, out = admin.call("PUT", board_a, body)
        assert st == 200 and out["board"]["credentials"]["stop_string"] == REDACTED, out
        assert "sekret" not in json.dumps(out) and out["may_edit"] is True, out
        disk = saved(a)["bootenv"]
        assert disk["boards"][A]["credentials"]["stop_string"] == "st0p", disk
        assert disk["mappings"][A] == {"profile": "base", "values": {}, "mode": "merge"}, disk
        rec = audit(a, "api_bootenv_board_set")
        assert rec[-1]["detail"] == ("a: uboot, reset webhook (two_step), autoboot stop space, "
                                     "secrets set: stop_string, webhook_off_url, "
                                     "webhook_on_url"), rec
        assert "sekret" not in json.dumps(audit(a)) and "st0p" not in json.dumps(audit(a))
        # REDACTED (a view sent back) keeps the secrets; "" clears one
        st, shown = op.call("GET", board_a)
        st, out = ui_admin.call("PUT", board_a, shown["board"])
        assert st == 200 and a.state.config.bootenv["boards"][A]["credentials"][
            "webhook_on_url"].endswith("sekret"), out
        st, out = admin.call("PUT", board_a, {**shown["board"], "credentials": {
            "stop_string": ""}})
        assert st == 200 and out["board"]["credentials"]["stop_string"] == "", out
        assert audit(a, "bootenv_board_set"), "the page's change is audited"
        # type none keeps the settings (and the default environment); a mapping's own
        st, out = admin.call("PUT", board_a, {**shown["board"], "type": "none"})
        assert st == 200 and out["board"]["options"]["prompt"] == "=> ", out
        assert a.state.config.bootenv["mappings"][A]["profile"] == "base"
        st, out = op.call("POST", f"/mappings/{A}/bootenv/pull")
        check(st, out, 409, "no_bootloader", NO_BOOTLOADER)
        st, out = admin.call("PUT", board_a, {**shown["board"], "type": "uboot"})
        assert st == 200 and out["board"]["credentials"]["webhook_off_url"] == REDACTED
        # a plain board of type none: kept, compactly (an admin's choice: a migration run
        # again leaves it alone)
        st, out = admin.call("PUT", f"/mappings/{B}/bootloader", {"type": "uboot"})
        assert st == 200 and B in a.state.config.bootenv["boards"]
        st, out = admin.call("PUT", f"/mappings/{B}/bootloader", {})
        assert st == 200 and out["board"] == boardmod.default_board(), out
        assert saved(a)["bootenv"]["boards"][B] == {"type": "none"}
        assert B not in a.state.config.bootenv["mappings"]
        # ---- the default environment's PUT / DELETE keep the board
        st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default", {"profile": "cu"})
        check(st, out, 400, "validation", "use a profile of its type", path="profile")
        st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default",
                             {"profile": "base", "mode": "exact"})
        assert st == 200 and "board" not in out["default"], out
        assert a.state.config.bootenv["mappings"][A] == out["default"]
        assert a.state.config.bootenv["boards"][A]["options"]["prompt"] == "=> "
        st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
        assert st == 200 and "board" not in out["default"] and "sekret" not in json.dumps(out)
        st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/default")
        assert st == 200 and out == {"mapping": A, "default": None}, out
        assert A not in a.state.config.bootenv["mappings"]   # (popped, as in 3.7)
        assert a.state.config.bootenv["boards"][A]["options"]["prompt"] == "=> "
        st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
        assert st == 200 and out["default"] is None and out["problem"] == "", out
        st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/default")
        check(st, out, 404, "not_found", "this mapping has no default environment")
        # (a mapping without a board: a default all the same, unused while it has none)
        st, out = admin.call("PUT", f"/mappings/{C}/bootenv/default", {"profile": "base"})
        assert st == 200 and a.state.config.bootenv["mappings"][C] == out["default"], out
        st, out = admin.call("DELETE", f"/mappings/{C}/bootenv/default")
        assert st == 200 and C not in a.state.config.bootenv["mappings"]
        # ---- no bootloader: 409 before any job, in the page's language too
        for method, path, body in (("POST", f"/mappings/{C}/bootenv/pull", None),
                                   ("GET", f"/mappings/{C}/bootenv", None),
                                   ("POST", f"/mappings/{C}/bootenv/apply", {"profile": "base"}),
                                   ("POST", f"/mappings/{C}/bootenv/factory", {}),
                                   ("GET", f"/mappings/{C}/bootenv/bootdelay", None),
                                   ("PUT", f"/mappings/{C}/bootenv/vars/bootdelay",
                                    {"value": "1"})):
            st, out = admin.call(method, path, body)
            check(st, out, 409, "no_bootloader", NO_BOOTLOADER)
        st, out = ui_op.call("POST", f"/mappings/{C}/bootenv/vars/bootdelay/read")
        check(st, out, 409, "no_bootloader", "mapping → Edit → Bootloader")
        st, out = Client(a, user="op", lang="tr").call("POST", f"/mappings/{C}/bootenv/pull")
        check(st, out, 409, "no_bootloader")
        assert "önyükleyici" in out["detail"].lower(), out
        st, out = op.call("POST", "/bootenv/apply-bulk", {"profile": "base",
                                                          "mappings": [A, C]})
        check(st, out, 400, "invalid")
        assert out["rows"] == [{"row": 1, "mapping": C, "error": NO_BOOTLOADER}], out
        assert a.state.bootenv.listing() == []
        # ---- every mapping's row; the lists' bootloader
        a.state.bootenv.snapshots.save(A, "a", "pull", {"bootdelay": "3"})
        st, out = op.call("GET", "/bootenv/rows")
        assert st == 200 and out == {
            A: {"type": "uboot", "status": "no_default", "dirty": False},
            B: {"type": "none", "status": "", "dirty": False},
            C: {"type": "none", "status": "", "dirty": False}}, out
        st, out = scoped.call("GET", "/bootenv/rows")
        assert st == 200 and set(out) == {A, B, C}
        st, out = view.call("GET", "/bootenv/rows")
        check(st, out, 403, "forbidden")
        admin.call("PUT", f"/mappings/{A}/bootenv/default", {"profile": "base"})
        st, out = ui_op.call("GET", "/bootenv/rows")
        assert out[A]["status"] == "same", out
        st, out = op.call("GET", "/bootenv/mappings")
        assert [m["bootloader"] for m in out["mappings"]] == [
            {"type": "uboot", "status": "same"}, {"type": "none", "status": ""},
            {"type": "none", "status": ""}], out
        st, out = op.call("GET", "/bootenv/defaults")
        assert out["mappings"][0]["bootloader"] == {"type": "uboot", "status": "same"}, out
        # ---- a text saved as a profile: of the board's type (a custom board: custom); on
        # top of a profile that can't be read or is of the other type: 400, nothing saved
        st, out = admin.call("PUT", f"/mappings/{B}/bootloader", {"type": "custom"})
        assert st == 200, out
        st, out = admin.call("POST", f"/mappings/{B}/bootenv/apply",
                             {"vars": {"a": "1"}, "save_as_profile": "from-b"})
        check(st, out, 409, "unsupported")   # (kept first; the mapping does not run here)
        assert a.state.config.bootenv["profiles"]["from-b"]["type"] == "custom"
        st, out = op.call("GET", "/bootenv/profiles/from-b")
        assert st == 200 and "problem" not in out, out
        a.state.config.bootenv["profiles"]["broken"] = {"vars": {"a b": "1"}}
        for base in ("broken", "base"):
            st, out = admin.call("POST", f"/mappings/{B}/bootenv/apply",
                                 {"vars": {"a": "1"}, "profile": base, "save_as_profile": "y"})
            check(st, out, 400, "validation", path="profile")
        assert "y" not in a.state.config.bootenv["profiles"]
        # ---- a board that can't be read: shown with its problem, no job; a PUT repairs it
        a.state.config.bootenv["boards"][B] = {"type": "uboot", "options": {"line_max": 1}}
        st, out = op.call("GET", f"/mappings/{B}/bootloader")
        assert st == 200 and out["problem"].startswith("board.options.line_max"), out
        assert out["board"]["options"] == {"line_max": 1}, out
        st, out = op.call("POST", f"/mappings/{B}/bootenv/pull")
        check(st, out, 400, "invalid", "can't be used")
        a.state.config.bootenv["boards"][B] = {"type": "uboot", "credentials": "x"}
        st, out = op.call("GET", f"/mappings/{B}/bootloader")
        assert st == 200 and out["problem"].startswith("board.credentials"), out
        assert out["board"]["credentials"] == {}, out
        st, out = admin.call("PUT", f"/mappings/{B}/bootloader", {"type": "uboot"})
        assert st == 200 and out["problem"] == "" and out["board"] == board(), out
        # ---- a profile's PUT keeps its 3.7 board settings; legacy_board
        st, out = op.call("GET", "/bootenv/profiles/legacy")
        assert st == 200 and out["legacy_board"] is True and \
            out["credentials"]["stop_string"] == REDACTED, out
        st, out = op.call("GET", "/bootenv/profiles/base")
        assert out["legacy_board"] is False, out
        st, out = admin.call("PUT", "/bootenv/profiles/legacy", {
            "vars": {"bootdelay": "5"}, "params": LEGACY["params"],
            "options": {"method": "A"}})
        assert st == 200 and out["legacy_board"] is True, out
        kept = a.state.config.bootenv["profiles"]["legacy"]
        assert kept["vars"] == {"bootdelay": "5"} and kept["options"]["method"] == "A"
        assert kept["options"]["protected"] != ["serial#"]   # (profile-only: replaced)
        assert kept["options"]["prompt"] == "=> " and kept["options"]["reset"]["webhook_mode"] \
            == "two_step" and kept["credentials"]["webhook_header"] == "X-Key: k3y", kept
        st, out = op.call("GET", "/bootenv/profiles/legacy")   # (a view sent back)
        st, out = admin.call("PUT", "/bootenv/profiles/legacy", {
            **out, "options": {**out["options"], "prompt": "# "}})
        assert st == 200 and a.state.config.bootenv["profiles"]["legacy"]["options"][
            "prompt"] == "# ", out   # (given: taken)
        st, out = admin.call("PUT", "/bootenv/profiles/legacy", {"vars": {}, "options": "x"})
        check(st, out, 400, "validation", path="options")
        # (a custom profile keeps its templates; one that can't be read is replaced)
        a.state.config.bootenv["profiles"]["cust"] = parse_profile(
            {"type": "custom", "custom": {"read": "show"}})[0]
        st, out = admin.call("PUT", "/bootenv/profiles/cust", {"type": "custom",
                                                               "vars": {"y": "2"}})
        assert st == 200 and out["custom"]["read"] == "show" and out["legacy_board"], out
        a.state.config.bootenv["profiles"]["bad"] = {"vars": {"a b": "1"},
                                                     "options": {"prompt": "x"}}
        st, out = admin.call("PUT", "/bootenv/profiles/bad", {"vars": {"a": "1"}})
        assert st == 200 and out["options"]["prompt"] == "" and not out["legacy_board"], out
        # ---- a text saved as a profile on top of one that is not there: 404, nothing saved
        st, out = admin.call("POST", f"/mappings/{A}/bootenv/apply",
                             {"vars": {"a": "1"}, "profile": "nope", "save_as_profile": "x"})
        check(st, out, 404, "not_found", "no profile is named 'nope'")
        assert "x" not in a.state.config.bootenv["profiles"]
        # ---- the scope reaches GET board and rows, never PUT board
        from ser2netweb.web.routes import bootenv as routes
        reach = routes.scope_routes()
        assert ("GET", "/api/v1/mappings/{mid}/bootloader") in reach
        assert ("GET", "/api/v1/bootenv/rows") in reach
        assert ("PUT", "/api/v1/mappings/{mid}/bootloader") not in reach
        # ---- .../bootenv/board is the variable named board, as in 3.7.2 (a job: refused
        # here only because the mapping does not run; test_bootenv_rest reads and writes it)
        assert "board" not in routes.RESERVED
        for method, body_ in (("GET", None), ("PUT", {"value": "x"}), ("DELETE", None)):
            st, out = op.call(method, f"/mappings/{A}/bootenv/board", body_)
            check(st, out, 409, "unsupported")
        st, out = op.call("GET", f"/mappings/{A}/bootenv/vars/board")
        check(st, out, 409, "unsupported")
        # ---- OpenAPI
        st, _h, text = a.call("GET", "/api/v1/openapi.json",
                              headers={"Authorization": f"Bearer {ADMIN_T}"})
        spec = json.loads(text)
        assert {"get", "put"} <= set(spec["paths"]["/mappings/{mid}/bootloader"])
        assert "/mappings/{mid}/bootenv/board" not in spec["paths"]
        assert "get" in spec["paths"]["/bootenv/rows"]
        for name in ("BootenvBoard", "BootenvBoardView", "BootenvRows"):
            assert name in spec["components"]["schemas"], name
        assert "legacy_board" in spec["components"]["schemas"]["BootenvProfile"]["properties"]
    print("REST and pages: GET / PUT board (who may, checks, secrets, audit, type none), "
          "defaults keeping the board, 409 no_bootloader before any job, rows, lists, a "
          "board that can't be read, profiles keeping their 3.7 settings, scope, OpenAPI  OK")


def test_duplicate():
    bootenv = {"profiles": {"base": {"vars": {"ip": "{ip}"}, "params": [{"name": "ip"}]}},
               "mappings": {A: {"profile": "base", "values": {"ip": "10.0.0.9"},
                                "mode": "exact", "ram_addr": "0x41000000",
                                "expect": {"serial#": "S-A"}}},
               "boards": {A: board(credentials={"stop_string": "st0p",
                                                "webhook_off_url": PDU + "/off",
                                                "webhook_on_url": PDU + "/on",
                                                "webhook_header": "X-Key: k3y"},
                                   options={"autoboot": {"key": "text"}, "reset": {
                                       "method": "webhook", "webhook_mode": "two_step",
                                       "off_s": 7}})}}
    with App(config(bootenv=bootenv)) as a:
        _view, _op, _admin, _scoped, ui_op, _ui_admin = clients(a)
        before = {m.id for m in a.state.config.mappings}
        st, out = ui_op.call("POST", f"/mappings/{A}/duplicate")
        assert st == 200, (st, out)
        new = ({m.id for m in a.state.config.mappings} - before).pop()
        entry = a.state.config.bootenv["mappings"][new]
        assert entry == {"profile": "base", "values": {}, "mode": "exact",
                         "ram_addr": "0x41000000"}, entry
        # (not the reset webhook's outlet: its URLs and header; the copy's reset is none)
        copied = a.state.config.bootenv["boards"][new]
        original = a.state.config.bootenv["boards"][A]
        assert copied["credentials"] == {**original["credentials"], "webhook_off_url": "",
                                         "webhook_on_url": "", "webhook_header": ""}, copied
        assert copied["credentials"]["stop_string"] == "st0p"
        assert original["options"]["reset"]["method"] == "webhook"
        assert copied["options"]["reset"] == {**original["options"]["reset"],
                                              "method": "none"}, copied["options"]["reset"]
        assert {k: v for k, v in copied.items() if k not in ("credentials", "options")} == \
            {k: v for k, v in original.items() if k not in ("credentials", "options")}
        assert {k: v for k, v in copied["options"].items() if k != "reset"} == \
            {k: v for k, v in original["options"].items() if k != "reset"}
        assert boardmod.problem(copied) == "", boardmod.problem(copied)
        assert saved(a)["bootenv"]["boards"][new]["type"] == "uboot"
        # (one without bootloader settings: nothing)
        st, out = ui_op.call("POST", f"/mappings/{B}/duplicate")
        assert st == 200 and len(a.state.config.bootenv["mappings"]) == 2
        assert len(a.state.config.bootenv["boards"]) == 2
    print("duplicate: the board (secrets on the server; not the reset webhook's outlet: its "
          "reset none) and the default's profile, mode and RAM address, not its values and "
          "identity  OK")


def test_persisting_paths():
    """A migration is saved, and audited, by whoever saves it: a reload of a file of a
    release before 3.8.0 saves it at once; a migration no save persisted yet (a start-up
    whose save failed) is audited by the next save, once."""
    from ser2netweb import reload
    doc = config(bootenv={"profiles": {"lab": parse_profile(LEGACY)[0]},
                          "mappings": {A: {"profile": "lab", "values": {}, "mode": "merge"}}})
    with App(doc) as a:
        assert a.state.config.bootenv["boards"] == {}   # (from_dict moves nothing)
        a.loop.run_until_complete(a.state.write_config())
        raw = saved(a)
        raw["written_by"] = "3.7.2"
        with open(a.state.store.path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        ok, why = a.loop.run_until_complete(reload.reload_config(a.state, "command line"))
        assert ok, why
        assert a.state.config.bootenv["boards"][A]["options"]["prompt"] == "=> "
        assert saved(a)["bootenv"]["boards"][A]["credentials"]["stop_string"] == "st0p"
        assert a.state.config.bootenv_migrated == {}
        recs = audit(a, "bootenv_board_migrated")
        assert [r["detail"] for r in recs] == [boardmod.audit_text(
            {"from_profile": 1, "used": 0, "none": 2})], recs
        # a migration not saved yet: the next save audits it, once
        a.state.config.bootenv_migrated = {"from_profile": 0, "used": 1, "none": 2}
        a.loop.run_until_complete(a.state.write_config())
        a.loop.run_until_complete(a.state.write_config())
        assert len(audit(a, "bootenv_board_migrated")) == 2
        assert a.state.config.bootenv_migrated == {}
        # (a reload's save that fails: said, kept for the next save)
        raw["bootenv"]["mappings"][B] = {"profile": "lab", "values": {}, "mode": "merge"}
        with open(a.state.store.path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        with mock.patch.object(a.state.store, "save", side_effect=OSError(28, "full")):
            ok, why = a.loop.run_until_complete(reload.reload_config(a.state, "command line"))
        assert ok, why
        assert any("could not be saved" in line for line in a.lines), a.lines[-5:]
        assert a.state.config.bootenv_migrated["from_profile"] == 2   # (A and B again)
        a.loop.run_until_complete(a.state.write_config())
        assert len(audit(a, "bootenv_board_migrated")) == 3
        # a restore of the pre-3.8.0 file that writes nothing (what it moves is on disk
        # already, audited then): nothing left pending for the next save
        store = a.state.store
        backups = {n: json.loads(store.read_backup(n)) for n in store.backup_names()}
        pre = next(n for n, d in backups.items() if "boards" not in d["bootenv"]
                   and d["bootenv"]["mappings"].keys() == {A, B})
        ui_admin = Client(a, user="admin")
        ui_admin.call("GET", "/bootenv/rows")   # (signs in)
        st, _h, _page = a.call("POST", "/settings/backups/restore", headers=ui_admin.headers,
                               fields={"name": pre, "_csrf": CSRF})
        assert st in (200, 303) and audit(a, "config_backup_restore"), (st, audit(a)[-2:])
        assert a.state.config.bootenv_migrated == {}
        st, out = Client(a, ADMIN_T).call("PUT", f"/mappings/{C}/bootloader", {"type": "uboot"})
        assert st == 200 and len(audit(a, "bootenv_board_migrated")) == 3, audit(a)
    print("persisting a migration: a reload saves and audits it at once (a failed save: "
          "said, the next save audits it); a pending one audited by the next save, once; a "
          "restore that writes nothing leaves none pending  OK")


def test_put_merges_under_the_lock():
    """A board's PUT keeps the secrets stored when it saves, not those of before its checks
    (a change that came meanwhile is not undone)."""
    from ser2netweb.web.routes import bootenv as routes
    with App(config(bootenv={"boards": {A: board(credentials={"stop_string": "old"})}})) as a:
        admin = Client(a, ADMIN_T)
        real = routes.probe_board

        async def meanwhile(brd, path="board"):
            a.state.config.bootenv["boards"][A] = board(credentials={"stop_string": "newer"})
            await real(brd, path)
        with mock.patch.object(routes, "probe_board", meanwhile):
            st, out = admin.call("PUT", f"/mappings/{A}/bootloader",
                                 {"type": "uboot", "credentials": {"stop_string": REDACTED},
                                  "options": {"prompt": "# "}})
        assert st == 200, out
        stored = a.state.config.bootenv["boards"][A]
        assert stored["credentials"]["stop_string"] == "newer" and \
            stored["options"]["prompt"] == "# ", stored
        # ... and a change meanwhile that makes the body wrong is refused, nothing saved
        async def gone(brd, path="board"):
            a.state.config.bootenv["boards"][A] = board()   # (its webhook URLs cleared)
            await real(brd, path)
        a.state.config.bootenv["boards"][A] = board(
            options={"reset": {"method": "webhook"}},
            credentials={"webhook_url": "https://pdu.lan/x"})
        with mock.patch.object(routes, "probe_board", gone):
            st, out = admin.call("PUT", f"/mappings/{A}/bootloader",
                                 {"type": "uboot", "options": {"reset": {"method": "webhook"}}})
        check(st, out, 400, "validation", path="board.credentials.webhook_url")
        assert a.state.config.bootenv["boards"][A] == board()
    print("PUT board: the secrets kept are those stored when it saves (a change meanwhile "
          "kept; one that makes it wrong refuses it)  OK")


def main():
    test_model()
    test_section()
    test_migration()
    test_used_on_disk()
    test_config_migration()
    test_latest_index()
    test_service()
    test_rest()
    test_duplicate()
    test_persisting_paths()
    test_put_merges_under_the_lock()
    print("\nPASS: a mapping's board (type, connection settings, migration, REST)")


if __name__ == "__main__":
    main()
