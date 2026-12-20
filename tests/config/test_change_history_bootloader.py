"""A mapping's bootloader in the change history (3.9.0: ser2netweb/bootenv/versions.py,
ser2netweb/changes.py, web/routes/changes.py).

  * differences: a mapping's board (bootenv.boards.<id>) and default environment
    (bootenv.mappings.<id>) are its settings under "bootloader." (type, options, custom,
    the credentials as one masked value, default.profile / values ...); one added or
    removed lists what differs from none; the autoboot stop key is no secret; the settings
    section "bootenv" keeps the profiles and the reset queue ("Bootloader profiles");
    a board of a mapping neither version has (one only live then) is that mapping's,
    named as it is now;
  * who sees it: operators and admins; a viewer nothing of it - no field, no mapping
    changed when only its bootloader changed, no hidden section counted for it, no version
    in the mapping's own history for it; the summaries keep it apart (Summary.raw:
    "bootloader"), so a reader of 3.8.0's shape leaves it out;
  * restore: an admin's puts the board and default environment back (type none and no
    default too), written to config.json at once in the same edit and audited with the
    restore; its secrets are never the version's (the current ones stay; those the
    version had set and are empty now are named; a webhook reset without its URLs now
    comes back as none); the board settings and the default environment each on its own:
    a board this release can't use is left (why), a default checked as its PUT is (its
    values, its profile's type against the board after it) is left when that fails
    (why), one naming a profile that is gone comes back as it is and is named; an
    operator's leaves it (admin_only) when an admin's would change it, else says what an
    admin's would (same, left); a save that fails changes and audits nothing; the page
    says each before and after; only the autoboot stop key is no secret;
  * a version written before 3.8.0 is read with the boards its upgrade makes
    (config.migrate_boards; whose bootloader had been used: what its F - the first
    version after it of 3.8.0 or later, its own after a downgrade and another upgrade -
    gives the built-in U-Boot board when F is the start-up save, and the traces dated
    before F; the data folder as 3.8.0 reads it without any F: changes.upgrade_links;
    also in the summaries' own process, never kept from a read that failed): no phantom
    board additions, also once the traces are gone; the first change after an upgrade
    that saved nothing shows; a restore from it brings them;
  * the REST API: feature change-history-bootloader, openapi.json's fields.
No sockets: the app runs in this process (tests/_asgi.py); the mappings stay disabled.

Run: python3 tests/config/test_change_history_bootloader.py
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import time
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import board as make_board
from tests.config import test_change_history as h

from ser2netweb import changes
from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import versions as bootversions
from ser2netweb.config import AppConfig, ConfigStore, MappingConfig, migrate_boards
from ser2netweb.web.api import API_FEATURES, openapi_spec
from ser2netweb.web.routes import changes as rchanges

A, B, C = h.A, h.B, h.C
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "config-3.7.2.json")
PLC, TELNET = "aaaa00000001", "aaaa00000002"
PROFILE = {"type": "uboot", "description": "lab boards", "vars": {"ipaddr": "{ip}"},
           "params": [{"name": "ip", "kind": "ipv4"}]}
HOOK = "https://pdu.example.invalid/hook-secret-1"
BOARD_SECRETS = ("pw-version-secret", "pw-current-secret", "hook-secret-1", "stop-secret-1")


def config() -> dict:
    """test_change_history's configuration with a profile, A's U-Boot board (a password)
    and default environment, B's board with a webhook reset (its URL)."""
    cfg = h.config()
    cfg["bootenv"] = {
        "profiles": {"lab": copy.deepcopy(PROFILE)},
        "mappings": {A: {"profile": "lab", "values": {"ip": "10.0.0.5"}, "mode": "merge"}},
        "boards": {A: make_board("uboot", {"prompt": "=> "},
                                 {"login_password": "pw-version-secret"}),
                   B: make_board("uboot", {"prompt": "=> ", "reset": {"method": "webhook"}},
                                 {"webhook_url": HOOK})}}
    return cfg


def full(cfg: dict) -> dict:
    return changes.full(AppConfig.from_dict(copy.deepcopy(cfg)))


def no_secret(text: str) -> bool:
    return not any(s in text for s in BOARD_SECRETS)


# ---------------------------------------------------------------- differences
def test_diff() -> None:
    base = config()
    old = full(base)
    cfg = copy.deepcopy(base)
    boards = cfg["bootenv"]["boards"]
    boards[A]["options"]["prompt"] = "U-Boot> "
    boards[A]["options"]["autoboot"]["key"] = "enter"
    boards[A]["credentials"]["login_password"] = "pw-current-secret"
    cfg["bootenv"]["mappings"][A]["values"]["ip"] = "10.0.0.6"
    boards[B] = make_board("custom", {"prompt": "dev> "}, {"stop_string": "stop-secret-1"})
    cfg["bootenv"]["profiles"]["lab"]["description"] = "the lab's boards"
    new = full(cfg)

    d = changes.diff(old, new, "admin")
    text = json.dumps(d.to_json())
    assert no_secret(text), text
    by = {m.id: {f.path: f.to_json() for f in m.fields} for m in d.mappings}
    assert [(m.id, m.change) for m in d.mappings] == [(A, "changed"), (B, "changed")], by
    assert by[A] == {
        "bootloader.options.prompt": {"path": "bootloader.options.prompt", "from": "=> ",
                                      "to": "U-Boot> "},
        "bootloader.options.autoboot.key": {"path": "bootloader.options.autoboot.key",
                                            "from": "space", "to": "enter"},
        "bootloader.credentials": {"path": "bootloader.credentials", "from": "********",
                                   "to": "********", "secret": True},
        "bootloader.default.values.ip": {"path": "bootloader.default.values.ip",
                                         "from": "10.0.0.5", "to": "10.0.0.6"}}, by[A]
    assert by[B]["bootloader.type"] == {"path": "bootloader.type", "from": "uboot",
                                        "to": "custom"} and \
        by[B]["bootloader.credentials"]["from"] == "********" and \
        by[B]["bootloader.credentials"]["to"] == "********", by[B]
    assert [(s.section, [f.path for f in s.fields]) for s in d.settings] == [
        ("bootenv", ["bootenv.profiles.lab.description"])], d.settings
    assert rchanges.section_label("bootenv") == "Bootloader profiles"
    summary = changes.Summary.of(d)
    assert summary.mappings == [(A, "alpha", "changed"), (B, "beta", "changed")] and \
        summary.bootloader_only == [A, B] and summary.settings == ["bootenv"], summary
    print("differences: a mapping's board and default environment under \"bootloader.\" "
          "(the stop key shown, the credentials one masked value); the profiles stay the "
          "section \"bootenv\" (Bootloader profiles)  OK")

    # a viewer: nothing of it (no field, no mapping, the section only as hidden)
    d = changes.diff(old, new, "viewer")
    assert d.mappings == [] and d.settings == [] and d.hidden == 1, d
    assert changes.diff(old, new, "viewer", mapping=A).mappings == []
    assert {m.id for m in changes.diff(old, new, "operator").mappings} == {A, B}
    only_boards = copy.deepcopy(base)
    only_boards["bootenv"]["boards"][A]["options"]["prompt"] = "U-Boot> "
    d = changes.diff(old, full(only_boards), "viewer")
    assert d.same and d.hidden == 0, d
    # a mapping that changed in its own settings too: a viewer gets those alone
    both = copy.deepcopy(only_boards)
    both["mappings"][0]["serial"]["baudrate"] = 57600
    d = changes.diff(old, full(both), "viewer")
    assert [(m.id, [f.path for f in m.fields]) for m in d.mappings] == \
        [(A, ["serial.baudrate"])], d.mappings
    summary = changes.Summary.of(changes.diff(old, full(both)))
    assert summary.bootloader_only == [] and summary.mappings == [(A, "alpha", "changed")]
    print("differences: a viewer sees no bootloader field and no mapping whose only change "
          "it is (no hidden section either)  OK")

    # added and removed: what differs from none, on their side; a board's secrets as set
    added = copy.deepcopy(base)
    added["mappings"].append(h.mapping(C, "gamma", 45203))
    added["bootenv"]["boards"][C] = make_board("uboot", {"prompt": "# "})
    del added["mappings"][1]
    d = changes.diff(old, full(added), "admin")
    by = {m.id: (m.change, {f.path: f.to_json() for f in m.fields}) for m in d.mappings}
    assert by[C][0] == "added" and by[C][1]["bootloader.type"] == {
        "path": "bootloader.type", "to": "uboot"} and \
        by[C][1]["bootloader.options.prompt"] == {"path": "bootloader.options.prompt",
                                                  "to": "# "} and \
        "bootloader.credentials" not in by[C][1], by[C]
    assert by[B][0] == "removed" and by[B][1]["bootloader.options.reset.method"] == {
        "path": "bootloader.options.reset.method", "from": "webhook"} and \
        by[B][1]["bootloader.credentials"] == {"path": "bootloader.credentials",
                                               "from": "********", "secret": True}, by[B]
    # (B's board stays in config.json while B is only removed live: no change of its own)
    assert not any(f.path.startswith("bootloader") for f in d.mappings[0].fields
                   if d.mappings[0].id == A)
    # a default environment added: its fields from none
    nodefault = copy.deepcopy(base)
    del nodefault["bootenv"]["mappings"][A]
    d = changes.diff(full(nodefault), old, "admin", mapping=A)
    assert {f.path: f.to_json().get("to") for f in d.mappings[0].fields} == {
        "bootloader.default.profile": "lab", "bootloader.default.values.ip": "10.0.0.5",
        "bootloader.default.mode": "merge"}, d.mappings
    # type none with the built-in settings, stored as {"type": "none"}: no difference
    plain = copy.deepcopy(base)
    plain["bootenv"]["boards"][C] = {"type": "none"}
    assert changes.diff(old, full(plain)).same
    assert changes.fields({"c": {"a": "", "b": ""}}, {"c": {"a": "x", "b": ""}},
                          "dest.credentials")[0].to_json() == {
        "path": "dest.credentials", "from": "", "to": "********", "secret": True}
    print("differences: an added mapping's bootloader against none, a removed one's too, a "
          "default environment's fields; type none as written by to_raw is none; "
          "credentials with nothing set show as not set  OK")

    # the summary's two shapes: 3.8.0's reader leaves the bootloader-only ones out
    s = changes.Summary.of(changes.diff(old, new))
    raw = s.raw()
    assert raw["mappings"] == [] and raw["bootloader"] == [[A, "alpha", "changed"],
                                                          [B, "beta", "changed"]], raw
    assert changes.Summary.from_raw(json.loads(json.dumps(raw))) == s
    old_shape = changes.Summary.from_raw({"mappings": [[A, "alpha", "changed"]],
                                          "can_buses": [], "settings": []})
    assert old_shape.bootloader_only == [] and old_shape.names(changes.MAPPING, A, "viewer")
    assert s.to_json("viewer") == {"mappings": [], "can_buses": [], "settings": [],
                                   "settings_hidden": 1}
    assert s.to_json("operator")["mappings"] == [
        {"id": A, "name": "alpha", "change": "changed", "only_bootloader": True},
        {"id": B, "name": "beta", "change": "changed", "only_bootloader": True}]
    v = changes.Version("config-20261220T100000Z.json", changes.BACKUP, changes=s,
                        previous="config-20261220T090000Z.json")
    assert changes.touches(v, changes.MAPPING, A, "operator") and \
        not changes.touches(v, changes.MAPPING, A, "viewer") and \
        changes.touches(v, changes.MAPPING, A)
    lines = rchanges._summary_lines(s, "operator")
    assert lines == ["Mapping “alpha”: its bootloader changed",
                     "Mapping “beta”: its bootloader changed",
                     "Settings sections only admins see: 1"], lines
    assert rchanges._summary_lines(s, "viewer") == ["Settings sections only admins see: 1"]
    print("summaries: the bootloader-only mappings kept apart (3.8.0's shape reads without "
          "them), left out for viewers, marked only_bootloader for the others  OK")


# ---------------------------------------------------------------- versions (REST, page)
def test_versions() -> None:
    try:
        with App(config()) as a:
            t0 = time.time()
            h.at(t0 - 7200)
            h.run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            view, op, admin = (h.Client(a, h.VIEW_T), h.Client(a, h.OP_T),
                               h.Client(a, h.ADMIN_T))
            h.at(t0 - 3600)
            st, cur, _h = admin.call("GET", f"/api/v1/mappings/{A}/bootloader")
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{A}/bootloader", {
                "type": "uboot", "options": dict(cur["board"]["options"], prompt="U-Boot> ")})
            assert st == 200, out
            h.at(t0 - 3000)
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{A}/bootenv/default",
                                     {"profile": "lab", "values": {"ip": "10.0.0.6"}})
            assert st == 200, out
            # C, added live only, gets a board: config.json has it, its mappings don't
            h.at(t0 - 2400)

            async def add_c() -> None:
                async with a.state.edit_config():
                    a.state.config.mappings.append(MappingConfig.from_dict(
                        h.mapping(C, "gamma", 45203)))
            h.run(a, add_c())
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{C}/bootloader",
                                     {"type": "uboot"})
            assert st == 200, out
            h.at(None)
            names = a.state.store.backup_names()
            assert len(names) == 4, names

            st, out, _h = op.call("GET", "/api/v1/config/versions")
            vs = {v["id"]: v for v in out["versions"]}
            assert vs[names[2]]["changes"]["mappings"] == [
                {"id": A, "name": "alpha", "change": "changed", "only_bootloader": True}] and \
                vs[names[2]]["changes"]["settings"] == [], vs[names[2]]
            assert vs[names[1]]["changes"]["mappings"][0]["id"] == A
            # (C: only live then; its board is named as the mapping is now)
            assert vs[names[0]]["changes"]["mappings"] == [
                {"id": C, "name": "gamma", "change": "changed", "only_bootloader": True}], \
                vs[names[0]]
            st, out, _h = view.call("GET", "/api/v1/config/versions")
            vs = {v["id"]: v for v in out["versions"]}
            for name in names[:3]:
                assert vs[name]["changes"] == {"mappings": [], "can_buses": [], "settings": [],
                                               "settings_hidden": 0}, vs[name]
            for client, seen in ((op, [names[1], names[2]]), (admin, [names[1], names[2]]),
                                 (view, [])):
                st, out, _h = client.call("GET", f"/api/v1/config/versions?mapping={A}")
                ids = [v["id"] for v in out["versions"]]
                assert ids == ["live", "default", *seen, first], (client.headers, ids)
            print("versions: a board-only and a default-only change are the mapping's (its "
                  "own history too) for operators and admins, nothing for a viewer; a board "
                  "of a mapping only live then is named as it is now  OK")

            st, out, _h = op.call("GET", f"/api/v1/config/diff?from={first}&to={names[1]}")
            assert [(m["id"], [f["path"] for f in m["fields"]]) for m in out["mappings"]] == [
                (A, ["bootloader.options.prompt", "bootloader.default.values.ip"])] and \
                out["settings_hidden"] == 0, out
            st, out, _h = view.call("GET", f"/api/v1/config/diff?from={first}&to={names[1]}")
            assert out["same"] and out["mappings"] == [] and out["settings_hidden"] == 0, out
            st, out, _h = admin.call("GET", f"/api/v1/config/diff?from={names[1]}&to=live")
            assert [(m["id"], m["name"], m["change"]) for m in out["mappings"]] == [
                (C, "gamma", "added")] and {f["path"] for f in out["mappings"][0]["fields"]} \
                >= {"name", "bootloader.type"}, out
            st, out, _h = admin.call("GET", f"/api/v1/config/diff?from={names[1]}&"
                                            f"to={names[0]}")
            assert [(m["id"], m["name"]) for m in out["mappings"]] == [(C, "gamma")], out
            assert no_secret(json.dumps(out))
            print("REST: the diff's bootloader fields for an operator, nothing for a viewer; a "
                  "mapping added live with its board; one only live then named as it is now  OK")

            # the page: the lines and the fields by role
            pop, pview = h.Client(a, user="op"), h.Client(a, user="view")
            st, page, _h = pop.call("GET", "/changes")
            assert "Mapping “alpha”: its bootloader changed" in page and \
                "Mapping “gamma”: its bootloader changed" in page, page[-4000:]
            st, page, _h = pview.call("GET", "/changes")
            assert "its bootloader changed" not in page and "alpha" not in page
            st, page, _h = pop.call("GET", f"/changes?a={first}&b={names[1]}")
            assert "bootloader.options.prompt" in page and "U-Boot&gt; " in page
            st, page, _h = pview.call("GET", f"/changes?a={first}&b={names[1]}")
            assert "No differences." in page and "bootloader.options" not in page and \
                "U-Boot&gt; " not in page
            st, page, _h = pview.call("GET", f"/changes?mapping={A}")
            assert names[1] not in page and names[2] not in page
            st, page, _h = pop.call("GET", f"/changes?mapping={A}")
            assert names[1] in page and names[2] in page
            tr = h.Client(a, user="op", lang="tr")
            st, page, _h = tr.call("GET", "/changes")
            assert "“alpha” eşlemesi: önyükleyicisi değişti" in page
            print("page: the bootloader's lines and fields for an operator, none for a "
                  "viewer (not in the mapping's own history either); Turkish  OK")
    finally:
        h.at(None)


# ---------------------------------------------------------------- restore
def test_restore() -> None:
    try:
        with App(config()) as a:
            t0 = time.time()
            h.at(t0 - 7200)
            h.run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            op, admin = h.Client(a, h.OP_T), h.Client(a, h.ADMIN_T)
            h.at(t0 - 3600)
            # B deleted and saved so: its board and default environment go with it
            op.call("DELETE", f"/api/v1/mappings/{B}")
            op.call("POST", f"/api/v1/mappings/{B}/save-default")
            assert B not in h.on_disk(a)["bootenv"].get("boards", {})
            # A's board: another prompt, its password cleared; its default: none
            h.at(t0 - 3000)
            st, cur, _h = admin.call("GET", f"/api/v1/mappings/{A}/bootloader")
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{A}/bootloader", {
                "type": "uboot", "options": dict(cur["board"]["options"], prompt="U-Boot> "),
                "credentials": {"login_password": ""}})
            assert st == 200, out
            st, out, _h = admin.call("DELETE", f"/api/v1/mappings/{A}/bootenv/default")
            assert st == 200, out
            h.at(None)

            # what the page tells before: an operator's restore leaves it, an admin's not
            pop, padmin = h.Client(a, user="op"), h.Client(a, user="admin")
            st, page, _h = pop.call("GET", f"/changes?a={first}&b=live")
            assert page.count("Restored, its bootloader stays as it is: only admins restore "
                              "it.") == 2, page[-4000:]
            assert "An admin’s restore of a mapping puts its bootloader" in page
            st, page, _h = padmin.call("GET", f"/changes?a={first}&b=live")
            assert page.count("Restored, its bootloader (board settings and default "
                              "environment) comes back as it was too, saved at once.") == 2
            assert "Restored, these bootloader secrets stay empty and must be filled in: " \
                   "credentials.login_password." in page and \
                "Restored, these bootloader secrets stay empty and must be filled in: " \
                "credentials.webhook_url." in page and \
                "Its webhook reset is none until its URLs are filled in." in page
            assert no_secret(page)

            # an operator: the mapping back, its bootloader left
            disk = h.on_disk(a)
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": B})
            assert st == 200 and out["as_new"] and out["bootloader"] == "left" and \
                out["bootloader_left_reason"] == "admin_only", out
            assert a.state.bootenv.board_kind(B) == "none" and h.on_disk(a) == disk
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["changed"] is False and out["bootloader"] == "left", out
            assert a.state.config.bootenv["boards"][A]["options"]["prompt"] == "U-Boot> "
            print("restore: an operator's brings the mapping back and leaves its bootloader "
                  "(left, admin_only), config.json unchanged; the page said so before  OK")

            # an admin: B's board (no URL now: reset none) and default back, written at once
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": B})
            assert st == 200 and out["changed"] is False and out["bootloader"] == "restored" \
                and out["bootloader_secrets_missing"] == ["credentials.webhook_url"] and \
                out["bootloader_reset_none"] is True and "bootloader_left_reason" not in out, out
            b = a.state.config.bootenv["boards"][B]
            assert b["type"] == "uboot" and b["options"]["prompt"] == "=> " and \
                b["options"]["reset"]["method"] == "none" and \
                b["credentials"]["webhook_url"] == "", b
            assert h.on_disk(a)["bootenv"]["boards"][B]["options"]["prompt"] == "=> "
            assert f"\tapi_mapping_restore\tbeta from {changes.backup_time(first)} UTC: its " \
                   "bootloader (uboot, reset none; saved)\tapi-token:root\n" in h.audit(a), \
                h.audit(a)[-500:]
            # A: its board and default back; its password the current one (none)
            a.state.config.bootenv["boards"][A]["credentials"]["stop_string"] = "stop-secret-1"
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": A})
            assert st == 200 and out["bootloader"] == "restored" and \
                out["bootloader_secrets_missing"] == ["credentials.login_password"], out
            brd = a.state.config.bootenv["boards"][A]
            assert brd["options"]["prompt"] == "=> " and brd["credentials"] == {
                **{k: "" for k in brd["credentials"]}, "stop_string": "stop-secret-1"}, brd
            assert a.state.bootenv.default_of(A) == {"profile": "lab",
                                                     "values": {"ip": "10.0.0.5"},
                                                     "mode": "merge"}
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": A})
            assert out["bootloader"] == "same" and out["changed"] is False, out
            assert "pw-version-secret" not in json.dumps(h.on_disk(a)["bootenv"]), \
                "the version's password is never restored"
            print("restore: an admin's puts the board and default environment back (written "
                  "at once, audited with the restore), the secrets the current ones, those "
                  "missing named, a webhook reset without URLs none; again: same  OK")

            # restored with the mapping as new: its board under its id, one audit record
            op.call("DELETE", f"/api/v1/mappings/{B}")
            op.call("POST", f"/api/v1/mappings/{B}/save-default")
            assert B not in a.state.config.bootenv.get("boards", {})
            padmin.call("GET", "/changes")
            st, _out, hd = padmin.call("POST", "/changes/restore", fields={
                "_csrf": h.CSRF, "version": first, "kind": "mapping", "id": B, "a": first,
                "b": "live"})
            assert st == 303, (st, _out)
            assert a.state.bootenv.board_kind(B) == "uboot"
            st, page, _h = padmin.call("GET", f"/changes?a={first}&b=live")
            assert "Mapping “beta” is back as it was in the version of" in page and \
                "Its bootloader (board settings and default environment) is back as it was " \
                "too; that is saved at once, as every bootloader change." in page and \
                "Bootloader secrets are never taken from a version; these are empty now and " \
                "must be filled in: credentials.webhook_url." in page, page[:4000]
            assert f"\tmapping_restore\tbeta from {changes.backup_time(first)} UTC as new " \
                   "(live), its bootloader too (uboot, reset none; saved)\tadmin\n" in h.audit(a)
            print("restore: as new through the page, its board under its id; what came back "
                  "said after it  OK")
    finally:
        h.at(None)


def test_restore_edges() -> None:
    """A default whose profile is gone, a board this release can't use, the version
    without a board (type none and no default back), an operator's page after a
    restore."""
    cfg = config()
    cfg["bootenv"]["mappings"][A] = {"profile": "gone", "values": {}, "mode": "merge"}
    cfg["bootenv"]["boards"][B] = {"type": "uboot", "options": {"from_the_future": 1}}
    try:
        with App(cfg) as a:
            t0 = time.time()
            h.at(t0 - 7200)
            h.run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            admin = h.Client(a, h.ADMIN_T)
            h.at(t0 - 3600)
            assert admin.call("DELETE", f"/api/v1/mappings/{A}/bootenv/default")[0] == 200
            assert admin.call("PUT", f"/api/v1/mappings/{B}/bootloader",
                              {"type": "custom"})[0] == 200
            h.at(None)
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": A})
            assert out["bootloader"] == "restored" and \
                out["bootloader_profile_missing"] == "gone", out
            assert a.state.bootenv.default_of(A)["profile"] == "gone"
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": B})
            assert out["bootloader"] == "left" and out["bootloader_left_reason"] == "invalid" \
                and "from_the_future" in out["bootloader_problem"], out
            assert a.state.bootenv.board_kind(B) == "custom"
            padmin = h.Client(a, user="admin")
            st, page, _h = padmin.call("GET", f"/changes?a={first}&b=live&mapping={B}")
            assert "Restored, its board settings stay as they are: the version’s can’t be " \
                   "used here (" in page, page[-3000:]
            pop = h.Client(a, user="op")
            st, page, _h = pop.call("GET", f"/changes?a={first}&b=live&mapping={B}")
            assert "only admins restore it" not in page and \
                "Restored, its board settings stay as they are" in page, page[-3000:]
            done = changes.Restored(changes.MAPPING, A, "alpha", first, changed=False,
                                    bootloader=bootversions.Plan(
                                        bootversions.RESTORED, profile_missing="gone"))
            text = rchanges.restored_text(done)
            assert text.startswith("Mapping “alpha” was already as it was in the version of") \
                and "Its default environment names the profile “gone”, which no longer " \
                    "exists" in text, text
            print("restore: a default whose profile is gone comes back as it is (named); a "
                  "board this release can't use is left (invalid, why)  OK")

            # the version had no board and no default: type none and none back
            h.at(t0 - 1800)
            h.run(a, _drop_bootloader(a, A))
            second = a.state.store.backup_names()[0]
            h.at(t0 - 900)
            admin.call("PUT", f"/api/v1/mappings/{A}/bootloader", {"type": "uboot"})
            admin.call("PUT", f"/api/v1/mappings/{A}/bootenv/default",
                       {"profile": "lab", "values": {"ip": "10.0.0.9"}})
            h.at(None)
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": second, "mapping": A})
            assert out["bootloader"] == "restored", out
            assert A not in a.state.config.bootenv["boards"] and \
                a.state.bootenv.default_of(A) is None and \
                a.state.bootenv.board_kind(A) == "none"
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": second, "mapping": C})
            assert st == 404, out
            st, out, _h = h.Client(a, h.OP_T).call("POST", "/api/v1/config/restore",
                                                    {"version": second, "mapping": A})
            assert out["bootloader"] == "none", out
            # a CAN bus's answer has none of it
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "can_bus": h.BUS})
            assert st == 200 and "bootloader" not in out, out
            print("restore: a version without a board brings type none and no default back; "
                  "neither has one: none; a CAN bus's answer has no bootloader  OK")
    finally:
        h.at(None)


async def _drop_bootloader(a: App, mid: str) -> None:
    async with a.state.edit_config():
        a.state.config.bootenv["boards"].pop(mid, None)
        a.state.config.bootenv["mappings"].pop(mid, None)


def test_plan() -> None:
    """bootversions.plan at its edges: a webhook reset whose URL is set now stays one; a
    current secret this release can't take (a hand edit) leaves it; a regular expression
    the restore's check refuses leaves it; what the masks and the section's rest do with
    odd values."""
    version = {"boards": {A: make_board("uboot", {"reset": {"method": "webhook"}},
                                        {"webhook_url": HOOK})}}
    current = {"boards": {A: make_board("uboot", {}, {"webhook_url": HOOK + "-now"})}}
    p = bootversions.plan(version, current, A, True)
    assert p.status == "restored" and not p.reset_none and not p.secrets_missing and \
        p.board is not None and p.board["options"]["reset"]["method"] == "webhook" and \
        p.board["credentials"]["webhook_url"] == HOOK + "-now", p
    assert bootversions.audit_text(p) == "uboot, reset webhook"
    broken = {"boards": {A: dict(make_board("uboot"),
                                 credentials={"webhook_url": "not a URL"})}}
    p = bootversions.plan(version, broken, A, True)
    assert p.status == "left" and p.reason == "invalid" and "webhook_url" in p.problem, p
    p = bootversions.plan(version, current, A, True, "too slow")
    assert (p.status, p.reason, p.problem) == ("left", "invalid", "too slow")
    # (board settings left: what they would lack - the URL, the reset - is no matter now)
    p = bootversions.plan(version, {}, A, True, "too slow")
    assert p.status == "left" and p.secrets_missing == [] and not p.reset_none and \
        "bootloader_secrets_missing" not in p.to_json(), p
    p = bootversions.plan(version, {}, A, True)
    assert p.status == "restored" and p.secrets_missing == ["credentials.webhook_url"] and \
        p.reset_none, p
    assert bootversions.plan(version, current, A, False).to_json() == {
        "bootloader": "left", "bootloader_left_reason": "admin_only"}
    assert bootversions.plan(None, {}, A, True).to_json() == {"bootloader": "none"}
    assert bootversions.rest(None) is None and bootversions.filled("x")["type"] == "none"
    assert changes._hidden([""]) == "" and changes._hidden(["x"]) == "********"
    assert changes._masked("password", {"a": ""}) == "" and \
        changes._masked("port", 1) == 1 and changes._masked("token", changes.MISSING) \
        is changes.MISSING
    # (a section empty on one side and left out on the other is no difference: a viewer
    # gets no hidden section for it)
    bare = h.config()
    with_board = dict(copy.deepcopy(bare), bootenv={"boards": {A: make_board("uboot")}})
    d = changes.diff(full(bare), full(with_board), "viewer")
    assert d.same and d.hidden == 0, d
    print("plan: a webhook reset whose URL is set now stays one; a current secret that "
          "can't be taken, a refused regular expression: left (invalid)  OK")

    # the regular expressions are tried before the restore writes anything
    from ser2netweb.bootenv import service
    from ser2netweb.sequences.model import SequenceError
    real = service.probe_board

    async def slow(board, path="board"):
        raise SequenceError(f"{path}.options.autoboot.regex", "too slow")
    try:
        with App(config()) as a:
            h.at(time.time() - 3600)
            h.run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            h.at(None)
            a.state.config.bootenv["boards"][A]["options"]["prompt"] = "# "
            service.probe_board = slow
            out = h.run(a, changes.restore(a.state, first, changes.MAPPING, A, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "left" and \
                "too slow" in out.bootloader.problem, out.bootloader
            assert a.state.config.bootenv["boards"][A]["options"]["prompt"] == "# "
            # (an operator's is told what an admin's would do: left, invalid - not "only
            # admins")
            out = h.run(a, changes.restore(a.state, first, changes.MAPPING, A))
            assert out.bootloader is not None and out.bootloader.status == "left" and \
                out.bootloader.reason == "invalid" and "too slow" in out.bootloader.problem, \
                out.bootloader
    finally:
        service.probe_board = real
        h.at(None)
    print("restore: a board whose regular expression is refused is left as it is, also told "
          "to an operator  OK")


def test_review_fixes() -> None:
    """Each part on its own, checked as its PUT is: a default environment whose profile is
    of the other type now, or whose values no longer fit, stays as it is (named, why);
    a board this release can't use doesn't keep a usable default from coming back; only
    the autoboot stop key is no secret; a restore whose save fails changes nothing."""
    # only the stop key is shown: a variable or a value named "key" is a secret
    base = config()
    base["bootenv"]["profiles"]["lab"]["vars"]["key"] = "profile-key-secret"
    base["bootenv"]["profiles"]["lab"]["options"] = {"autoboot": {"key": "space"}}
    old = full(base)
    cfg = copy.deepcopy(base)
    cfg["bootenv"]["profiles"]["lab"]["vars"]["key"] = "profile-key-secret-2"
    cfg["bootenv"]["profiles"]["lab"]["options"]["autoboot"]["key"] = "enter"
    cfg["bootenv"]["boards"][A]["options"]["autoboot"]["key"] = "enter"
    cfg["bootenv"]["mappings"][A]["values"] = {"ip": "10.0.0.5", "key": "value-key-secret"}
    d = changes.diff(old, full(cfg))
    text = json.dumps(d.to_json())
    assert "key-secret" not in text, text
    by = {f.path: f.to_json() for m in d.mappings for f in m.fields}
    by.update({f.path: f.to_json() for s in d.settings for f in s.fields})
    assert by["bootloader.options.autoboot.key"] == {
        "path": "bootloader.options.autoboot.key", "from": "space", "to": "enter"}, by
    assert by["bootloader.default.values.key"] == {
        "path": "bootloader.default.values.key", "to": "********", "secret": True}, by
    assert by["bootenv.profiles.lab.vars.key"]["secret"] and \
        by["bootenv.profiles.lab.options.autoboot.key"]["to"] == "enter", by
    assert changes.bootloader_secret("bootloader.default.values.key", "key") and \
        not changes.bootloader_secret("bootloader.options.autoboot.key", "key") and \
        changes.bootloader_secret("bootloader.credentials", "credentials")
    print("differences: only the autoboot stop key shows; a variable or value named key is "
          "masked  OK")

    try:
        with App(config()) as a:
            t0 = time.time()
            h.at(t0 - 7200)
            h.run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            admin, op = h.Client(a, h.ADMIN_T), h.Client(a, h.OP_T)
            h.at(t0 - 3600)
            # A's default goes and "lab" becomes a profile for another bootloader
            assert admin.call("DELETE", f"/api/v1/mappings/{A}/bootenv/default")[0] == 200
            st, prof, _h = admin.call("GET", "/api/v1/bootenv/profiles/lab")
            body = {k: v for k, v in prof.items()
                    if k in ("description", "vars", "params", "options")}
            st, out, _h = admin.call("PUT", "/api/v1/bootenv/profiles/lab",
                                     dict(body, type="custom"))
            assert st == 200, out
            h.at(None)
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": A})
            assert st == 200 and out["bootloader"] == "left" and \
                out["bootloader_left_reason"] == "invalid" and \
                "a profile for another bootloader" in out["bootloader_default_problem"] and \
                "bootloader_problem" not in out, out
            assert a.state.bootenv.default_of(A) is None
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert out["bootloader"] == "left" and out["bootloader_left_reason"] == "invalid", \
                out
            st, page, _h = h.Client(a, user="admin").call(
                "GET", f"/changes?a={first}&b=live&mapping={A}")
            assert "Restored, its default environment stays as it is: the version’s can’t " \
                   "be used now (profile: this is a profile for another bootloader" in page, \
                page[-3000:]
            # "lab" U-Boot again, its parameter renamed: the version's values don't fit
            st, out, _h = admin.call("PUT", "/api/v1/bootenv/profiles/lab", dict(
                body, type="uboot", vars={"ipaddr": "{addr}"},
                params=[{"name": "addr", "kind": "ipv4"}]))
            assert st == 200, out
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "mapping": A})
            assert out["bootloader"] == "left" and "not a parameter of this profile: ip" in \
                out["bootloader_default_problem"], out
            assert a.state.bootenv.default_of(A) is None
            print("restore: a default environment checked as its PUT is (the profile's type "
                  "against the board, its values): left as it is, why named  OK")

            # B: its board can't be used here, its default can: the default comes back alone
            a.state.config.bootenv["boards"][B] = {"type": "uboot",
                                                   "options": {"from_the_future": 1}}
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{B}/bootenv/default",
                                     {"profile": "lab", "values": {"addr": "10.0.0.8"}})
            assert st == 200, out
            h.at(t0 - 1800)
            h.run(a, a.state.write_config())
            second = a.state.store.backup_names()[0]
            h.at(None)
            st, out, _h = admin.call("PUT", f"/api/v1/mappings/{B}/bootloader",
                                     {"type": "uboot"})
            assert st == 200, out
            assert admin.call("DELETE", f"/api/v1/mappings/{B}/bootenv/default")[0] == 200
            st, page, _h = h.Client(a, user="admin").call(
                "GET", f"/changes?a={second}&b=live&mapping={B}")
            assert "Restored, its default environment comes back as it was too, saved at " \
                   "once." in page and "Restored, its board settings stay as they are: the " \
                   "version’s can’t be used here (" in page, page[-3000:]
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": second, "mapping": B})
            assert out["bootloader"] == "restored" and "from_the_future" in \
                out["bootloader_problem"] and "bootloader_left_reason" not in out, out
            assert a.state.bootenv.default_of(B) == {"profile": "lab",
                                                     "values": {"addr": "10.0.0.8"},
                                                     "mode": "merge"}
            assert a.state.bootenv.board_kind(B) == "uboot" and \
                "from_the_future" not in json.dumps(a.state.config.bootenv["boards"][B])
            done = changes.Restored(changes.MAPPING, B, "beta", second, changed=False,
                                    bootloader=bootversions.Plan(
                                        bootversions.RESTORED, problem="why"))
            assert rchanges.restored_text(done) == (
                f"Mapping “beta” was already as it was in the version of "
                f"{changes.label(second)}. Its default environment is back as it was too, "
                "saved at once. Its board settings were left as they are: the version’s "
                "can’t be used here (why).")
            print("restore: a board that can't be used here leaves the default environment "
                  "free to come back on its own  OK")

            # a restore whose save fails: nothing changed, nothing audited
            assert admin.call("DELETE", f"/api/v1/mappings/{B}/bootenv/default")[0] == 200
            op.call("DELETE", f"/api/v1/mappings/{B}")
            op.call("POST", f"/api/v1/mappings/{B}/save-default")
            a.state.config.bootenv["boards"][A]["options"]["prompt"] = "# "   # (A's: back)
            disk, boot = h.on_disk(a), copy.deepcopy(a.state.config.bootenv)
            ids, audit_before = [m.id for m in a.state.config.mappings], h.audit(a)
            real = a.state.store.save

            def boom(*args, **kw):
                raise OSError("no space left (test)")
            a.state.store.save = boom
            try:
                for mid in (B, A):
                    st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                             {"version": second, "mapping": mid})
                    assert st == 500 and out["error"] == "save_failed" and \
                        "no space left" in out["detail"], (mid, st, out)
                    assert a.state.config.bootenv == boot and h.on_disk(a) == disk and \
                        [m.id for m in a.state.config.mappings] == ids, mid
                padmin = h.Client(a, user="admin")
                st, page, _h = padmin.call("POST", "/changes/restore", fields={
                    "_csrf": h.CSRF, "version": second, "kind": "mapping", "id": B})
                assert st == 400 and "Not restored: Could not save config.json" in page, st
            finally:
                a.state.store.save = real
            assert a.state.config.bootenv == boot and B not in ids
            assert "mapping_restore" not in h.audit(a)[len(audit_before):], \
                h.audit(a)[len(audit_before):]
            print("restore: a save that fails changes nothing (the mapping, its bootloader, "
                  "config.json) and audits nothing; 500 save_failed, the page says why  OK")
    finally:
        h.at(None)


def _upgraded(orig: dict, used: set, writer: str = "3.8.0") -> dict:
    """What an upgrade's start-up save of `orig` (a file 3.7.2 wrote) holds when these
    mappings' bootloaders had been used."""
    cfg = AppConfig.from_dict(copy.deepcopy(orig))
    migrate_boards(cfg, "3.7.2", "", used=set(used))
    return dict(cfg.to_dict(), written_by=writer)


def _fixture(disabled: bool = True) -> dict:
    with open(FIXTURE, encoding="utf-8") as fh:
        orig = json.load(fh)
    for m in orig["mappings"]:
        m["enabled"] = not disabled and m["enabled"]
    return orig


def _write(folder: str, name: str, doc: dict) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    return path


RFC = "aaaa00000003"


START_UP = {"user": "", "via": "system", "ip": "", "what": "start-up", "time": 0}


def _notes(folder: str, starts: list[str]) -> None:
    """authors.json noting these backups as start-up saves (runtime.prepare_config's)."""
    _write(folder, "authors.json", {n: START_UP for n in starts})


def test_upgrade_links() -> None:
    """A version written before 3.8.0 is read against its F, the first backup after it
    written by 3.8.0 or later (after a downgrade and another upgrade: that one's): what F
    gives the built-in U-Boot board when F is the upgrade's start-up save, and what was
    used before F; what can't be read now is never kept."""
    orig = _fixture()
    root = tempfile.mkdtemp(prefix="s2n_chlink_")
    folder = os.path.join(root, "backups")   # (in the data folder, as ConfigStore's)
    try:
        files = [("config-20261201T100000Z.json", orig),
                 ("config-20261202T100000Z.json", dict(orig, admin_ui={"node_name": "x"})),
                 ("config-20261203T100000Z.json", _upgraded(orig, {TELNET})),
                 ("config-20261204T100000Z.json", orig),   # (3.7.2 again: a downgrade)
                 ("config-20261205T100000Z.json", _upgraded(orig, {TELNET, RFC}, "3.9.0")),
                 ("config-20261206T100000Z.json", _upgraded(orig, {TELNET, RFC}, "3.9.0"))]
        for name, doc in files:
            _write(folder, name, doc)
        names = [n for n, _d in reversed(files)]
        v0, v1, u1, v2, u2, _w = (n for n, _d in files)
        _notes(folder, [u1, u2])
        links = changes.upgrade_links(folder, names)
        assert links == {v2: {"name": u2, "start": True}, v1: {"name": u1, "start": True},
                         v0: {"name": u1, "start": True}}, links
        assert changes._read_uboot(os.path.join(folder, u1)) == {TELNET}
        assert changes._read_uboot(os.path.join(folder, u2)) == {TELNET, RFC}

        def read(name: str, links_: Optional[dict] = None) -> dict:
            used = changes._used_by_upgrade(folder, (links_ or links).get(name))
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                return changes.normalized(json.load(fh), used=used)
        assert changes.diff(read(v0), read(u1)).same and changes.diff(read(v2), read(u2)).same
        assert changes.diff(read(v1), read(u1)).mappings == []   # (its node name differs)
        got, status = changes._read_file(os.path.join(folder, v0),
                                         {v0: sorted(changes._used_by_upgrade(
                                             folder, links[v0]) or [])})   # (the pass's)
        assert status == changes._OK and changes.diff(got, read(u1)).same
        assert changes._read_file(os.path.join(folder, v0), {})[1] == changes._AGAIN, \
            "one the server could not tell: tried again"
        kept = changes.FACTS_KEPT
        changes.FACTS_KEPT = 1
        changes._FACTS.clear()
        try:
            changes.upgrade_links(folder, names)
            assert len(changes._FACTS) == 1, "at most FACTS_KEPT kept"
        finally:
            changes.FACTS_KEPT = kept
        d = changes.diff(read(u1), read(v2))   # (RFC's bootloader used under 3.7.2 again)
        assert changes.Summary.of(d).bootloader_only == [RFC], d.to_json()
        print("upgrade links: each version before 3.8.0 against its own upgrade's start-up "
              "save (a downgrade and another upgrade too); no phantom on either side  OK")

        # no start-up save (the upgrade had nothing to save, or it was deleted): F is a
        # change after the upgrade - what it gives the built-in U-Boot board is no answer,
        # the traces from before it are
        _notes(folder, [u2])
        links2 = changes.upgrade_links(folder, names)
        assert links2[v1] == {"name": u1, "start": False}
        assert changes.diff(read(v1, links2), read(u1, links2)).to_json()["mappings"][0][
            "id"] == TELNET, "an admin's built-in U-Boot board shows as the change it is"
        snaps = os.path.join(root, "bootenv", TELNET)
        _write(snaps, "1765400000000-0123456789ab.json", {"id": "0123456789ab"})
        assert changes._used_by_upgrade(folder, links2[v1]) == {TELNET}, \
            "a trace from before F"
        assert changes.diff(read(v0, links2), read(u1, links2)).same
        shutil.rmtree(os.path.join(root, "bootenv"))
        print("upgrade links: without the start-up save, the traces from before F decide; "
              "a change F makes is shown  OK")

        # an option the save's writer didn't have: read as a load reads it (built-in)
        doc = _upgraded(orig, {TELNET})
        del doc["bootenv"]["boards"][TELNET]["options"]["timeout_s"]
        path = _write(folder, "y.json", doc)
        assert changes._read_uboot(path) == {TELNET}
        print("upgrade links: a save without an option its writer lacked still counts  OK")

        # written_by past the first bytes (a file edited by hand); what can't be read
        big = _write(folder, "x.json", {"version": 1, "admin_ui": {"pad": "x" * 5000},
                                         "written_by": "3.8.0"})
        assert changes._read_writer(big) == "3.8.0"
        for content, out in (("{not json", None), ("[1]", None), ('{"a": 1}', None)):
            with open(big, "w", encoding="utf-8") as fh:
                fh.write(content)
            assert changes._read_writer(big) is out and (
                changes._read_uboot(big) == frozenset() if content.startswith('{"')
                else changes._read_uboot(big) is None) and \
                changes._read_authors(big) == ({"a": 1} if content.startswith('{"') else {}), \
                content
        try:
            changes._fact("writer", os.path.join(folder, "gone.json"), changes._read_writer)
        except changes._NotNow:
            pass
        else:
            raise AssertionError("a file that is gone: not now")
        try:
            changes._used_by_upgrade(folder, {"unread": u1})
        except changes._NotNow as e:
            assert str(e) == u1
        else:
            raise AssertionError("a link that can't be told now")
        assert changes._used_by_upgrade(folder, None) is None

        # u1 can't be read now: the older versions can't be told now (it may be their F),
        # u1 itself is not one of them - and nothing of it is kept
        _notes(folder, [u1, u2])
        changes._FACTS.clear()
        real = changes._read_writer

        def flaky(path: str):
            if path.endswith(u1):
                raise OSError("in use (test)")
            return real(path)
        changes._read_writer = flaky
        try:
            assert changes.upgrade_links(folder, names) == {
                v2: {"name": u2, "start": True}, v1: {"unread": u1}, v0: {"unread": u1}}
            assert changes._read_file(os.path.join(folder, v1), {v1: False}) == (
                None, changes._AGAIN)
        finally:
            changes._read_writer = real
        assert changes.upgrade_links(folder, names) == links
        # authors.json can't be read now: the same, by its name
        real_authors = changes._read_authors
        changes._FACTS.clear()

        def no_authors(path: str):
            raise OSError("in use (test)")
        changes._read_authors = no_authors
        try:
            assert changes.upgrade_links(folder, names)[v1] == {"unread": "authors.json"}
        finally:
            changes._read_authors = real_authors
        assert changes.upgrade_links(folder, names) == links
        os.remove(os.path.join(folder, "authors.json"))
        assert changes.upgrade_links(folder, names)[v1] == {"name": u1, "start": False}
        print("upgrade links: written_by past the first bytes; what can't be read now is "
              "told so by its name (tried again), never kept  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    # the pass's process: what each version is read with, by its name; else refused
    import subprocess
    entry = [sys.executable, "-c", "import sys; from ser2netweb import cli; "
             f"sys.exit(cli.main([{changes.WORKER_ARG!r}]))"]
    root = os.path.dirname(HERE)
    for used_, code in (("x", 2), ({"a": 3}, 2), ({"a": True}, 2), ({"a": [1]}, 2),
                        (None, 0), ({"a": None, "b": False, "c": [TELNET]}, 0)):
        done = subprocess.run(entry, input=json.dumps({"folder": HERE, "jobs": [],
                                                       "used": used_}),
                              capture_output=True, text=True, cwd=root, timeout=60)
        assert done.returncode == code, (used_, done.returncode, done.stderr[-500:])
    print("the summaries' process: what each version is read with, by its name; else "
          "refused  OK")


def _upgrade_app(a: App, used_then: set, t0: float) -> tuple[str, str]:
    """The fixture's 3.7.2 version and its upgrade's start-up save in `a`'s backups (the
    snapshots of `used_then` there when it ran); (the version, the save)."""
    data = a.state.data_dir
    for mid in used_then:
        os.makedirs(os.path.join(data, "bootenv", mid))
        _write(os.path.join(data, "bootenv", mid), "1765400000000-0123456789ab.json",
               {"id": "0123456789ab", "mapping": mid, "vars": {}})
    v37 = "config-20261201T120000Z.json"
    _write(a.state.store.backup_dir, v37, _fixture())
    migrate_boards(a.state.config, "3.7.2", data)
    h.at(t0 - 3600)
    token = changes.set_author("", changes.VIA_SYSTEM, "", "start-up")   # (as runtime's)
    try:
        h.run(a, a.state.write_config())
    finally:
        changes.reset_author(token)
    h.at(None)
    return v37, a.state.store.backup_names()[0]


def test_traces_gone_after_the_upgrade() -> None:
    """Telnet console's bootloader had been used when the upgrade ran (its snapshot then),
    so the upgrade gave it U-Boot; its traces go later (pruned, rewritten). The 3.7
    version still reads it with U-Boot: no phantom at the upgrade's version, and an admin's
    restore from the 3.7 version keeps U-Boot."""
    try:
        with App(_fixture()) as a:
            v37, upgrade = _upgrade_app(a, {TELNET}, time.time())
            assert a.state.bootenv.board_kind(TELNET) == "uboot"
            shutil.rmtree(os.path.join(a.state.data_dir, "bootenv", TELNET))
            assert not boardmod.used_on_disk(a.state.data_dir, {TELNET})
            changes._SUMMARIES.clear()
            changes._PARSED.clear()
            vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
            assert not any("worked out in a thread" in line for line in a.lines)
            assert vs[upgrade].changes is not None and \
                vs[upgrade].changes.to_json("admin")["mappings"] == [], vs[upgrade].changes
            assert h.run(a, changes.compare(a.state, v37, upgrade)).same
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, TELNET,
                                           role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "same" and \
                a.state.bootenv.board_kind(TELNET) == "uboot", out.bootloader
            print("traces gone after the upgrade: the 3.7 version still reads U-Boot by the "
                  "upgrade's own save (no phantom; a restore keeps U-Boot)  OK")
    finally:
        h.at(None)


def test_used_after_the_upgrade() -> None:
    """A mapping's bootloader used after the upgrade (a snapshot pulled later) changes
    nothing of the 3.7 version: it and the upgrade's compare the same - also in the
    summaries' own process -, and a restore from the 3.7 version brings none; one used
    before the upgrade gets U-Boot in both."""
    try:
        with App(_fixture()) as a:
            t0 = time.time()
            v37, upgrade = _upgrade_app(a, {TELNET}, t0)
            assert RFC not in a.state.config.bootenv["boards"]
            # later: RFC's bootloader is pulled (a snapshot of now) and an admin sets it up
            _write(os.path.join(a.state.data_dir, "bootenv", RFC),
                   f"{int((t0 - 1800) * 1000)}-0123456789ab.json",
                   {"id": "0123456789ab", "mapping": RFC, "vars": {}})

            async def set_board() -> None:
                async with a.state.edit_config():
                    a.state.config.bootenv["boards"][RFC] = boardmod.parse_board(
                        {"type": "uboot", "options": {"prompt": "rfc> "}})
            h.at(t0 - 1800)
            h.run(a, set_board())
            h.at(None)
            changes._SUMMARIES.clear()
            changes._PARSED.clear()
            vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
            assert not any("worked out in a thread" in line for line in a.lines), a.lines[-5:]
            assert vs[upgrade].changes is not None and \
                vs[upgrade].changes.to_json("admin")["mappings"] == [], \
                vs[upgrade].changes
            newest = a.state.store.backup_names()[0]
            assert vs[newest].changes is not None and vs[newest].changes.bootloader_only == \
                [RFC], vs[newest].changes
            assert h.run(a, changes.compare(a.state, v37, upgrade)).same
            print("the upgrade's version: no phantom change for a bootloader used after it, "
                  "the 3.7 version read in the summaries' own process  OK")
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, RFC, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "restored" and \
                a.state.bootenv.board_kind(RFC) == "none", out.bootloader
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, TELNET, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "same", \
                out.bootloader
            print("restore from the 3.7 version: none for the bootloader used only after the "
                  "upgrade, U-Boot (the same) for the one used before  OK")
    finally:
        h.at(None)


def test_downgrade_and_again() -> None:
    """3.8 (start-up save U1), back to 3.7.2 (V2: the boards gone), 3.9 again (U2): each
    3.7 version reads against its own upgrade's save, in the summaries' own process."""
    orig = _fixture()
    with App(_fixture()) as a:
        folder = a.state.store.backup_dir
        files = [("config-20261201T100000Z.json", orig),
                 ("config-20261202T100000Z.json", _upgraded(orig, {TELNET})),
                 ("config-20261203T100000Z.json", orig),
                 ("config-20261204T100000Z.json", _upgraded(orig, {TELNET, RFC}, "3.9.0"))]
        for name, doc in files:
            _write(folder, name, doc)
        v1, u1, v2, u2 = (n for n, _d in files)
        _notes(folder, [u1, u2])
        changes._SUMMARIES.clear()
        vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
        assert not any("worked out in a thread" in line for line in a.lines)
        for name, want in ((u1, []), (u2, [])):
            assert vs[name].changes is not None and \
                vs[name].changes.to_json("admin")["mappings"] == want, (name, vs[name].changes)
        assert vs[v2].changes is not None and vs[v2].changes.bootloader_only == [RFC], \
            vs[v2].changes
        assert h.run(a, changes.compare(a.state, v1, u1)).same and \
            h.run(a, changes.compare(a.state, v2, u2)).same
        print("a downgrade and another upgrade: each 3.7 version against its own upgrade's "
              "save (no phantom at either)  OK")


def test_first_change_after_the_upgrade() -> None:
    """An install whose bootloaders were never used: the upgrade has nothing to save, so
    the first backup of 3.8.0 or later is an admin giving RFC U-Boot with the built-in
    settings. That is a change, not the upgrade's answer: it shows, and a restore of RFC
    from the 3.7 version brings none."""
    orig = _fixture()
    orig["bootenv"] = {"profiles": orig["bootenv"].get("profiles", {})}   # (no defaults)
    try:
        with App(copy.deepcopy(orig)) as a:
            assert migrate_boards(a.state.config, "3.7.2", a.state.data_dir) == {}
            v37 = "config-20261201T120000Z.json"
            _write(a.state.store.backup_dir, v37, orig)

            async def set_board() -> None:
                async with a.state.edit_config():
                    a.state.config.bootenv.setdefault("boards", {})[RFC] = \
                        boardmod.parse_board({"type": "uboot"})
            h.at(time.time() - 60)
            h.run(a, set_board())
            h.at(None)
            first = a.state.store.backup_names()[0]
            d = h.run(a, changes.compare(a.state, v37, first))
            assert [(m.id, [f.path for f in m.fields]) for m in d.mappings] == [
                (RFC, ["bootloader.type"])], d.to_json()
            changes._SUMMARIES.clear()
            vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
            assert vs[first].changes is not None and \
                vs[first].changes.bootloader_only == [RFC], vs[first].changes
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, RFC, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "restored" and \
                a.state.bootenv.board_kind(RFC) == "none", out.bootloader
            print("an upgrade that saved nothing: the first change after it (built-in U-Boot) "
                  "shows, and a restore from the 3.7 version undoes it  OK")
    finally:
        h.at(None)


def test_start_up_save_deleted() -> None:
    """The upgrade's start-up save U deleted by hand; a later save U' (an admin's: Telnet
    console another prompt, RFC the built-in U-Boot) is F now: what it gives is no answer,
    the traces from before it are (Telnet console's, then) - no phantom from U'."""
    orig = _fixture()

    def admin_edit(cfg: AppConfig) -> None:
        cfg.bootenv["boards"][TELNET] = boardmod.parse_board(
            {"type": "uboot", "options": {"prompt": "tel> "}})
        cfg.bootenv["boards"][RFC] = boardmod.parse_board({"type": "uboot"})
    edited = AppConfig.from_dict(copy.deepcopy(orig))
    migrate_boards(edited, "3.7.2", "", used={TELNET})
    admin_edit(edited)
    root = tempfile.mkdtemp(prefix="s2n_chdel_")
    folder = os.path.join(root, "backups")
    try:
        v37, u, u2 = ("config-20261201T100000Z.json", "config-20261202T100000Z.json",
                      "config-20261203T100000Z.json")
        _write(folder, v37, orig)
        _write(folder, u, _upgraded(orig, {TELNET}))
        _write(folder, u2, dict(edited.to_dict(), written_by="3.8.0"))
        _notes(folder, [u])
        _write(os.path.join(root, "bootenv", TELNET), "1765400000000-0123456789ab.json",
               {"id": "0123456789ab"})

        def read(name: str, names: list[str]) -> dict:
            links = changes.upgrade_links(folder, names)
            used = changes._used_by_upgrade(folder, links.get(name))
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                return changes.normalized(json.load(fh), used=used)
        names = [u2, u, v37]
        assert changes.diff(read(v37, names), read(u, names)).same
        os.remove(os.path.join(folder, u))
        names = [u2, v37]
        d = changes.diff(read(v37, names), read(u2, names))
        assert {m.id: sorted(f.path for f in m.fields) for m in d.mappings} == {
            TELNET: ["bootloader.options.prompt"], RFC: ["bootloader.type"]}, d.to_json()
        print("the start-up save deleted: the traces from before the next save decide; what "
              "that save changed shows (no phantom)  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_upgrade_save_unreadable_or_gone() -> None:
    """The upgrade's save can't be read now: the 3.7 version can't be told now (a
    difference, a restore: try again; the pass: tried again), nothing of it kept. Deleted:
    the data folder tells, as 3.8.0 reads it, and the summaries resting on it are worked
    out again."""
    try:
        with App(_fixture()) as a:
            v37, upgrade = _upgrade_app(a, set(), time.time())
            # an older 3.7 version too (another node name), and RFC's traces on disk now
            v36 = "config-20261130T120000Z.json"
            _write(a.state.store.backup_dir, v36,
                   dict(_fixture(), admin_ui={"node_name": "older"}))
            _write(os.path.join(a.state.data_dir, "bootenv", RFC),
                   f"{int(time.time() * 1000)}-0123456789ab.json", {"id": "0123456789ab"})
            changes._FACTS.clear()
            changes._PARSED.clear()
            real = changes._read_uboot

            def failing(path: str):
                raise OSError("in use (test)")
            changes._read_uboot = failing
            try:
                for call in (changes.compare(a.state, v37, upgrade),
                             changes.restore(a.state, v37, changes.MAPPING, RFC,
                                             role="admin")):
                    try:
                        h.run(a, call)
                    except changes.UnreadableVersion as e:
                        assert str(e) == f"{upgrade} can’t be read now, and it may tell how " \
                            "the upgrade to 3.8 set up the bootloaders of this version: try " \
                            "again", e
                    else:
                        raise AssertionError("read with what it rests on unread")
                path = os.path.join(a.state.store.backup_dir, v37)
                links = changes.upgrade_links(a.state.store.backup_dir,
                                              a.state.store.backup_names())
                try:   # (what _summaries hands the pass for it: false, can't be told now)
                    changes._used_by_upgrade(a.state.store.backup_dir, links[v37])
                except changes._NotNow as e:
                    assert str(e) == upgrade, e
                else:
                    raise AssertionError("told with what it rests on unread")
                assert changes._read_file(path, {v37: False}) == (None, changes._AGAIN)
            finally:
                changes._read_uboot = real
            assert not changes._PARSED and h.run(a, changes.compare(a.state, v37, upgrade)).same
            # the save itself can't be read: its own error for it, "can't be read now" for
            # the older ones it may be the F of
            changes._FACTS.clear()
            changes._PARSED.clear()
            real_writer, real_backup = changes._read_writer, a.state.store.read_backup

            def no_writer(path: str):
                if path.endswith(upgrade):
                    raise OSError("in use (test)")
                return real_writer(path)

            def no_backup(name: str):
                if name == upgrade:
                    raise PermissionError("denied (test)")
                return real_backup(name)
            changes._read_writer, a.state.store.read_backup = no_writer, no_backup
            try:
                for name, text in ((upgrade, "denied (test)"),
                                   (v37, f"{upgrade} can’t be read now, and it may tell")):
                    try:
                        h.run(a, changes.load(a.state, name))
                    except changes.UnreadableVersion as e:
                        assert str(e).startswith(text), (name, e)
                    else:
                        raise AssertionError(name)
                links = changes.upgrade_links(a.state.store.backup_dir,
                                              a.state.store.backup_names())
                assert upgrade not in links and links[v37] == {"unread": upgrade}, links
            finally:
                changes._read_writer, a.state.store.read_backup = real_writer, real_backup
            print("a backup that can't be read itself: its own error; the older ones it may "
                  "be the F of: can't be told now  OK")
            print("the upgrade's save unreadable now: the 3.7 version not told now (try "
                  "again), nothing kept; read again once it can be  OK")

            # its summaries; then the save deleted: the data folder tells (RFC: U-Boot now)
            seen: list = []
            real_proc = changes._run_pass_process

            def watching(state, folder, jobs, emit):
                seen.extend(jobs)
                return real_proc(state, folder, jobs, emit)
            changes._run_pass_process = watching
            try:
                changes._SUMMARIES.clear()
                h.run(a, changes.versions(a.state, "admin"))
                assert (v36, v37) in seen, seen
                seen.clear()
                h.run(a, changes.versions(a.state, "admin"))
                assert seen == [], "known: not worked out again"
                os.remove(os.path.join(a.state.store.backup_dir, upgrade))
                vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
                assert (v36, v37) in seen, ("worked out again: what it rests on changed", seen)
            finally:
                changes._run_pass_process = real_proc
            boards = h.run(a, changes.load(a.state, v37))["bootenv"].get("boards", {})
            assert boardmod.kind_of(boards.get(RFC)) == "uboot", boards.get(RFC)
            assert vs[v37].changes is not None
            print("the upgrade's save deleted: the data folder tells, as 3.8.0 reads it; the "
                  "summaries resting on it worked out again  OK")
    finally:
        h.at(None)


# ---------------------------------------------------------------- before 3.8.0
def test_version_before_3_8() -> None:
    with open(FIXTURE, encoding="utf-8") as fh:
        orig = json.load(fh)
    root = tempfile.mkdtemp(prefix="s2n_ch37_")
    try:
        # 3.7.2 left a snapshot of Telnet console's: its upgrade gives it U-Boot
        folder = os.path.join(root, "bootenv", TELNET)
        os.makedirs(folder)
        with open(os.path.join(folder, "1765400000000-0123456789ab.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"id": "0123456789ab", "mapping": TELNET, "vars": {}}, fh)
        path = os.path.join(root, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(orig, fh)
        upgraded = ConfigStore(path).load()   # (the 3.8 start: migrate_boards)
        assert upgraded.bootenv_migrated, "the fixture's boards are migrated"
        boards = upgraded.bootenv["boards"]
        assert boards[PLC]["type"] == "uboot" and boards[TELNET]["type"] == "uboot"
        after = changes.full(upgraded)
        before = changes.normalized(copy.deepcopy(orig), data_dir=root)
        d = changes.diff(before, after)
        assert d.same, d.to_json()
        # (read without what the upgrade does, every board would be a difference)
        raw38 = dict(copy.deepcopy(orig), written_by="3.8.0")
        d = changes.diff(changes.normalized(raw38, data_dir=root), after)
        assert {m.id for m in d.mappings} >= {PLC, TELNET} and \
            changes.Summary.of(d).bootloader_only, d.to_json()
        assert no_secret(json.dumps(changes.diff(changes.normalized(raw38), after).to_json()))
        print("a version written by 3.7.2 reads with the boards its upgrade made (its data "
              "folder too): no phantom board additions  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    # a restore from it: the board the upgrade makes, the current secrets
    live_cfg = copy.deepcopy(orig)
    for m in live_cfg["mappings"]:
        m["enabled"] = False
    with App(live_cfg) as a:
        migrate_boards(a.state.config, "3.7.2", a.state.data_dir)
        os.makedirs(a.state.store.backup_dir, exist_ok=True)
        name = "config-20261201T120000Z.json"
        with open(os.path.join(a.state.store.backup_dir, name), "w", encoding="utf-8") as fh:
            json.dump(orig, fh)
        ours = a.state.config.bootenv["boards"][PLC]
        made = copy.deepcopy(ours)
        out = h.run(a, changes.restore(a.state, name, changes.MAPPING, PLC, role="admin"))
        assert out.bootloader is not None and out.bootloader.status == "same", out
        # the board changed since (no reset, no secrets): the version's comes back, with
        # the current secrets (none: named) and its two-step webhook reset none
        a.state.config.bootenv["boards"][PLC] = boardmod.parse_board(
            {"type": "uboot", "options": {"prompt": "# "}})
        out = h.run(a, changes.restore(a.state, name, changes.MAPPING, PLC, role="admin"))
        p = out.bootloader
        assert p is not None and p.status == "restored" and p.reset_none and \
            p.secrets_missing == ["credentials.stop_string", "credentials.login_password",
                                  "credentials.webhook_off_url", "credentials.webhook_on_url",
                                  "credentials.webhook_header"], p
        now = a.state.config.bootenv["boards"][PLC]
        assert now["options"]["prompt"] == made["options"]["prompt"] == "=> " and \
            now["options"]["char_delay_ms"] == 2 and \
            now["options"]["reset"]["method"] == "none" and \
            not any(now["credentials"].values()), now
        # (an admin's again changes nothing - its webhook reset can't come back without its
        # URLs -, so an operator's is told the same, not "only admins")
        out = h.run(a, changes.restore(a.state, name, changes.MAPPING, PLC, role="admin"))
        assert out.bootloader is not None and out.bootloader.status == "same" and \
            out.bootloader.reset_none, out
        out = h.run(a, changes.restore(a.state, name, changes.MAPPING, PLC))
        assert out.bootloader is not None and out.bootloader.status == "same", out
        lines = rchanges.bootloader_lines(out.bootloader)
        assert lines[0] == ("Its bootloader is already as the version has it, as far as it "
                            "can be without the version’s secrets.") and \
            not any("only admins" in line for line in lines), lines
        print("restore from a version written by 3.7.2: the board its upgrade makes, never its "
              "secrets  OK")


# ---------------------------------------------------------------- the REST API
def test_openapi() -> None:
    assert "change-history-bootloader" in API_FEATURES
    spec = openapi_spec(None)
    schemas = spec["components"]["schemas"]
    restored = schemas["ConfigRestored"]["properties"]
    for key in ("bootloader", "bootloader_left_reason", "bootloader_problem",
                "bootloader_default_problem", "bootloader_secrets_missing", "bootloader_reset_none",
                "bootloader_profile_missing"):
        assert key in restored, key
    assert restored["bootloader"]["enum"] == ["restored", "same", "left", "none"]
    mapping = schemas["ConfigVersion"]["properties"]["changes"]["properties"]["mappings"]
    assert "only_bootloader" in mapping["items"]["properties"]
    assert "bootloader.default.values" in json.dumps(schemas["ConfigDiff"])
    paths = json.dumps(spec["paths"])
    assert "change-history-bootloader" in paths
    print("REST: feature change-history-bootloader; openapi.json's restore, versions and "
          "diff fields  OK")


def main() -> None:
    test_diff()
    test_versions()
    test_restore()
    test_restore_edges()
    test_plan()
    test_review_fixes()
    test_upgrade_links()
    test_traces_gone_after_the_upgrade()
    test_used_after_the_upgrade()
    test_downgrade_and_again()
    test_first_change_after_the_upgrade()
    test_start_up_save_deleted()
    test_upgrade_save_unreadable_or_gone()
    test_version_before_3_8()
    test_openapi()
    print("\nPASS: change history: a mapping's bootloader")


if __name__ == "__main__":
    main()
