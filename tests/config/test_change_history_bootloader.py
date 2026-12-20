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
    (config.migrate_boards, its data folder, only the traces from before the upgrade:
    bootenv/board.used_before, changes.upgrade_cutoff; also in the summaries' own
    process): no phantom board additions, and a restore from it brings them;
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
    finally:
        service.probe_board = real
        h.at(None)
    print("restore: a board whose regular expression is refused is left as it is  OK")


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


def test_used_before() -> None:
    """bootenv/board.used_before: each trace by its own time; changes.used_before keeps
    what it found per data folder and time; changes.upgrade_cutoff: the oldest backup
    written by 3.8.0 or later."""
    root = tempfile.mkdtemp(prefix="s2n_chused_")
    try:
        cut = 1_790_000_000.0
        old_ms, new_ms = int((cut - 60) * 1000), int((cut + 60) * 1000)
        snaps = os.path.join(root, "bootenv")
        for mid, name, mtime in (("m1", f"{old_ms}-0123456789ab.json", None),
                                 ("m9", f"{new_ms}-0123456789ab.json", None),
                                 ("m2", "dirty.json", cut - 60), ("m3", "dirty.json", cut + 60)):
            os.makedirs(os.path.join(snaps, mid), exist_ok=True)
            path = os.path.join(snaps, mid, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            if mtime is not None:
                os.utime(path, (mtime, mtime))
        os.makedirs(os.path.join(snaps, "not-a-mapping"))
        with open(os.path.join(snaps, "m11"), "w", encoding="utf-8") as fh:   # (no folder)
            fh.write("x")
        with open(os.path.join(snaps, "power-on.json"), "w", encoding="utf-8") as fh:
            json.dump({"m4": {"since": cut - 60}, "m5": {"since": cut + 60}, "m6": "x"}, fh)
        jobs = os.path.join(root, "jobs")
        os.makedirs(jobs)
        for ms, kind, mid in ((old_ms, "bootenv", "m7"), (new_ms, "bootenv", "m8"),
                              (old_ms + 1, "sequence", "m10")):
            with open(os.path.join(jobs, f"{ms:013d}-{ms:016x}.json"), "w",
                      encoding="utf-8") as fh:
                json.dump({"kind": kind, "mapping": mid}, fh)
        assert boardmod.used_before(root, cut) == {"m1", "m2", "m4", "m7"}
        assert boardmod.used_before(root) == {"m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8",
                                              "m9"}
        assert boardmod.used_before(os.path.join(root, "nothing"), cut) == set()
        os.makedirs(os.path.join(root, "odd", "bootenv"))
        with open(os.path.join(root, "odd", "bootenv", "power-on.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(["m4"], fh)
        assert boardmod.used_before(os.path.join(root, "odd")) == set()
        found = changes.used_before(root, cut)
        with open(os.path.join(snaps, "m3", f"{old_ms}-0123456789ab.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{}")
        assert changes.used_before(root, cut) == found == {"m1", "m2", "m4", "m7"}, \
            "worked out once per data folder and time"
        print("used before: snapshots and jobs by their names' time, a dirty mark by its "
              "file's, a power-on request by its since; kept per folder and time  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    class Store:
        def __init__(self, folder: str, names: list[str]) -> None:
            self.backup_dir, self.names = folder, names

        def backup_names(self) -> list[str]:
            return list(self.names)
    folder = tempfile.mkdtemp(prefix="s2n_chcut_")
    try:
        names = ["config-20261210T100000Z.json", "config-20261205T100000Z.json",
                 "config-20261201T100000Z.json"]
        for name, writer in zip(names, ("3.9.0", "3.8.0", "3.7.2"), strict=True):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                json.dump({"written_by": writer, "mappings": []}, fh)
        store = Store(folder, names)
        assert changes.upgrade_cutoff(store) == changes.backup_epoch(names[1])
        assert changes.upgrade_cutoff(Store(folder, names[2:])) is None
        infos = [{"name": n, "written_by": w} for n, w in
                 zip(names, ("3.9.0", None, "3.7.2"), strict=True)]
        assert changes.upgrade_cutoff(store, infos) == changes.backup_epoch(names[0])
        print("upgrade cutoff: the oldest backup written by 3.8.0 or later, none without one  "
              "OK")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_used_after_the_upgrade() -> None:
    """A mapping's bootloader used after the upgrade (a snapshot pulled later) is no
    trace of then: the 3.7 version and the upgrade's compare the same - also in the
    summaries' own process -, and a restore from the 3.7 version brings none; one used
    before the upgrade (a snapshot of then) gets U-Boot in both."""
    with open(FIXTURE, encoding="utf-8") as fh:
        orig = json.load(fh)
    for m in orig["mappings"]:
        m["enabled"] = False
    rfc = "aaaa00000003"
    try:
        with App(copy.deepcopy(orig)) as a:
            data = a.state.data_dir
            os.makedirs(os.path.join(data, "bootenv", TELNET))
            with open(os.path.join(data, "bootenv", TELNET, "1765400000000-0123456789ab.json"),
                      "w", encoding="utf-8") as fh:
                json.dump({"id": "0123456789ab", "mapping": TELNET, "vars": {}}, fh)
            os.makedirs(a.state.store.backup_dir, exist_ok=True)
            v37 = "config-20261201T120000Z.json"
            with open(os.path.join(a.state.store.backup_dir, v37), "w", encoding="utf-8") as fh:
                json.dump(orig, fh)
            # the upgrade: Telnet console's bootloader was used (U-Boot), RFC's not (none)
            counts = migrate_boards(a.state.config, "3.7.2", data)
            assert counts["used"] == 1 and rfc not in a.state.config.bootenv["boards"], counts
            t0 = time.time()
            h.at(t0 - 3600)
            h.run(a, a.state.write_config())
            upgrade = a.state.store.backup_names()[0]
            # later: RFC's bootloader is pulled (a snapshot of now) and an admin sets it up
            os.makedirs(os.path.join(data, "bootenv", rfc))
            with open(os.path.join(data, "bootenv", rfc,
                                   f"{int((t0 - 1800) * 1000)}-0123456789ab.json"), "w",
                      encoding="utf-8") as fh:
                json.dump({"id": "0123456789ab", "mapping": rfc, "vars": {}}, fh)

            async def set_board() -> None:
                async with a.state.edit_config():
                    a.state.config.bootenv["boards"][rfc] = boardmod.parse_board(
                        {"type": "uboot", "options": {"prompt": "rfc> "}})
            h.at(t0 - 1800)
            h.run(a, set_board())
            h.at(None)
            assert changes.upgrade_cutoff(a.state.store) == changes.backup_epoch(upgrade)
            changes._SUMMARIES.clear()
            changes._PARSED.clear()
            vs = {v.id: v for v in h.run(a, changes.versions(a.state, "admin"))}
            assert not any("worked out in a thread" in line for line in a.lines), a.lines[-5:]
            assert vs[upgrade].changes is not None and \
                vs[upgrade].changes.to_json("admin")["mappings"] == [], \
                vs[upgrade].changes
            newest = a.state.store.backup_names()[0]
            assert vs[newest].changes is not None and vs[newest].changes.bootloader_only == \
                [rfc], vs[newest].changes
            assert h.run(a, changes.compare(a.state, v37, upgrade)).same
            print("the upgrade's version: no phantom change for a bootloader used after it, "
                  "the 3.7 version read in the summaries' own process  OK")
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, rfc, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "restored" and \
                a.state.bootenv.board_kind(rfc) == "none", out.bootloader
            out = h.run(a, changes.restore(a.state, v37, changes.MAPPING, TELNET, role="admin"))
            assert out.bootloader is not None and out.bootloader.status == "same", \
                out.bootloader
            print("restore from the 3.7 version: none for the bootloader used only after the "
                  "upgrade, U-Boot (the same) for the one used before  OK")
    finally:
        h.at(None)

    # the pass's process takes the upgrade's time; anything else is refused
    import subprocess
    entry = [sys.executable, "-c", "import sys; from ser2netweb import cli; "
             f"sys.exit(cli.main([{changes.WORKER_ARG!r}]))"]
    root = os.path.dirname(HERE)
    for cutoff, code in (("x", 2), (True, 2), (1790000000.5, 0), (None, 0)):
        done = subprocess.run(entry, input=json.dumps({"folder": HERE, "jobs": [],
                                                       "cutoff": cutoff}),
                              capture_output=True, text=True, cwd=root, timeout=60)
        assert done.returncode == code, (cutoff, done.returncode, done.stderr[-500:])
    print("the summaries' process: the upgrade's time a number or null, else refused  OK")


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
    test_used_before()
    test_used_after_the_upgrade()
    test_version_before_3_8()
    test_openapi()
    print("\nPASS: change history: a mapping's bootloader")


if __name__ == "__main__":
    main()
