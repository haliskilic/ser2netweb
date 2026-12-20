"""Each mapping's bootloader in the mappings export and import (3.9.0: "the bootloader travels
with its mapping"; ser2netweb/bootenv/transfer.py, importer.py, routes/settings.py, ops.py).

In the web app itself (tests/_asgi.py: no socket), with an admin, an operator and a viewer
and REST tokens of both kinds. Checks:

  * the export (Settings → Mappings export / import; operators and admins) carries a
    "bootenv" key mirroring config.json's: the exported mappings' boards with their
    credentials REDACTED (which were set, never a value), their default environments and
    only the profiles those name, without the board settings and secrets a 3.7 profile
    kept; a node without any bootloader exports exactly what 3.8.0 did; the audit says how
    many had one;
  * round trip on a fresh node (admin, merge): the preview shows each mapping's bootloader
    after the import and names the secret fields to fill in; applying it keeps type,
    options, custom templates, default environment and profiles, no credentials (a webhook
    reset without its URLs is none), in the same save as the import (one backup); the same
    file again is "unchanged" and writes nothing;
  * an operator's import (web UI and REST token) leaves the bootloaders, says so in the
    preview / warnings, and imports the mappings;
  * a merge by name puts the board under the existing mapping's id, which keeps its own
    credentials (and so its webhook reset); the preview lists the bootloader changes; a
    mapping the file has no bootloader for keeps its own;
  * profiles: one of the same name and content is left alone, one with other content is
    kept (a note in the row) and the defaults name it; a default whose values don't fit the
    profile that stays is left out with why;
  * a configuration backup's "only its mappings" brings the boards back without the
    backup's credentials (the current ones stay; the ones it had are named);
  * a config.json written by 3.7.2 (tests/fixtures/config-3.7.2.json) brings the boards
    config.migrate_boards makes of it, without any of its secrets;
  * a replace import keeps a removed mapping's board until the removal is saved as default
    (then it is pruned, as a delete's); a board the file has that can't be read is left out
    with a warning, as are a bootenv that is no object and a default with a bad profile
    name; a stored secret that can't be used is not kept;
  * the importers of 3.7.2 and 3.8.0 (their package from `git archive`, in a child process,
    as tests/config/test_upgrade_from_3_7.py runs 3.7.2) take a 3.9.0 export with its
    "bootenv" key: same mappings, no error, nothing about the key. The tags: fetched when
    the clone lacks them; when that fails, CI (CI set) fails, elsewhere it is said and
    skipped.

Run: python3 tests/config/test_import_bootloader.py
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._bootenv_boards import board
from tests.config.test_upgrade_from_3_7 import FETCH_S, ROOT, _git, child_env, tail, unpack

from ser2netweb import importer, live
from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv import transfer
from ser2netweb.bootenv.profile import PROFILE_ONLY, REDACTED
from ser2netweb.web.auth import hash_password, hash_token

PW = "import-boot-pass-1"
CSRF = "import-boot-csrf"
OP_T, ADMIN_T = "s2n_impboot-op", "s2n_impboot-admin"
A, B, C = "a00000000001", "b00000000001", "c00000000001"
STOP, LOGIN, HEADER = "secret-stop-A", "secret-login-A", "Authorization: Bearer secret-pdu-A"
OFF, ON = "https://pdu.example.invalid/a/off", "https://pdu.example.invalid/a/on"
SECRETS = (STOP, LOGIN, "secret-pdu-A", "pdu.example.invalid", "legacy-stop-lab")
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "config-3.7.2.json")
CUSTOM = {"set": "set {name}={value}", "delete": "unset {name}", "save": "commit",
          "read": "show env", "read_regex": r"^(?P<name>\w+): (?P<value>.*)$", "quote": "double",
          "errors": ["ERR"]}


def token(tid: str, name: str, raw: str, role: str) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def mapping(mid: str, name: str, port: int) -> dict:
    return {"id": mid, "name": name, "enabled": False,
            "serial": {"port": f"/dev/s2n-impboot-{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": port}}


def lab(**changed) -> dict:
    """A U-Boot profile as 3.7 left it: board settings and a secret inside (legacy)."""
    item = {"type": "uboot", "description": "the lab boards",
            "vars": {"bootdelay": "3", "ipaddr": "{ip}"},
            "params": [{"name": "ip", "kind": "ipv4", "label": "IP"}],
            "options": {"method": "B", "save": True, "prompt": "U-Boot> "},
            "credentials": {"stop_string": "legacy-stop-lab"}}
    item.update(changed)
    return item


def cust() -> dict:
    return {"type": "custom", "vars": {"mode": "fast"}, "options": {"method": "B"}}


def boot_section() -> dict:
    return {"profiles": {"lab": lab(), "cust": cust(),
                         "spare": {"type": "uboot", "vars": {"x": "1"}}},
            "mappings": {A: {"profile": "lab", "values": {"ip": "10.0.0.5"}, "mode": "merge",
                             "expect": {"serial#": "SN-A"}},
                         B: {"profile": "cust", "values": {}, "mode": "exact"}},
            "boards": {A: board("uboot", options={
                "prompt": "=> ", "autoboot": {"key": "text"},
                "reset": {"method": "webhook", "webhook_mode": "two_step", "off_s": 3}},
                credentials={"stop_string": STOP, "login_password": LOGIN,
                             "webhook_off_url": OFF, "webhook_on_url": ON,
                             "webhook_header": HEADER}),
                B: board("custom", options={"prompt": "dev# "}, custom=CUSTOM)}}


def node(maps: list | None = None, bootenv: dict | None = None) -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    out = {"users": users,
           "api_tokens": [token("00000000000000b2", "robot", OP_T, "operator"),
                          token("00000000000000b3", "root", ADMIN_T, "admin")],
           "mappings": maps if maps is not None else []}
    if bootenv is not None:
        out["bootenv"] = bootenv
    return out


def source_node() -> dict:
    return node([mapping(A, "alpha", 45501), mapping(B, "beta", 45502),
                 mapping(C, "gamma", 45503)], boot_section())


def session(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                      fields={"username": user, "password": PW, "_csrf": CSRF})
    assert st == 303, (user, st)
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def export(a: App, cookie: str) -> tuple[int, str]:
    st, _h, text = a.call("GET", "/settings/config/export", headers={"Cookie": cookie})
    return st, text


def multipart(fields: dict, name: str, data: bytes) -> tuple[bytes, str]:
    boundary = "s2nimportbootboundary"
    body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                    f"{v}\r\n".encode() for k, v in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
             f'filename="{name}"\r\nContent-Type: application/json\r\n\r\n').encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def preview(a: App, cookie: str, data: bytes, mode: str = "merge") -> tuple[str, str]:
    """Upload a file to the import form: (the preview page, its token)."""
    body, ctype = multipart({"_csrf": CSRF, "step": "preview", "mode": mode}, "m.json", data)
    st, h, text = a.call("POST", "/settings/config/import", raw_body=body,
                         headers={"Cookie": cookie, "Content-Type": ctype})
    assert st == 303, (st, text[:300])
    where = next(v for k, v in h if k == "location").split("#")[0]
    st, _h, page = a.call("GET", where, headers={"Cookie": cookie})
    assert st == 200 and "Import preview" in page, page[page.find("banner"):][:400]
    return page, page.split('name="token" value="', 1)[1].split('"', 1)[0]


def section_of(page: str) -> str:
    sec = page[page.index('id="import"'):]
    return sec[:sec.index("</section>")]


def apply(a: App, cookie: str, tok: str, mode: str = "merge") -> str:
    st, _h, _t = a.call("POST", "/settings/config/import/apply",
                        fields={"_csrf": CSRF, "token": tok, "mode": mode},
                        headers={"Cookie": cookie})
    assert st == 303, st
    st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
    return page


def rest_import(a: App, tok: str, doc: dict, mode: str = "merge", dry: bool = False) -> dict:
    st, _h, text = a.call("POST", f"/api/v1/import?mode={mode}&dry_run={str(dry).lower()}",
                          raw_body=json.dumps(doc).encode(),
                          headers={"Authorization": f"Bearer {tok}",
                                   "Content-Type": "application/json"})
    assert st == 200, (st, text[:400])
    return json.loads(text)


def audit(a: App, action: str) -> str:
    with open(os.path.join(a.tmp, "audit.log"), encoding="utf-8") as fh:
        rows = [ln.split("\t") for ln in fh.read().split("\n") if ln]
    return next(r[3] for r in reversed(rows) if r[2] == action)


def no_secret(text: str, where: str) -> None:
    leaked = [s for s in SECRETS if s in text]
    assert not leaked, f"{where} holds the secrets {leaked}"


def without_credentials(b: dict) -> dict:
    return {k: v for k, v in b.items() if k != "credentials"}


def proper_of(item: dict) -> dict:
    full = sect.normalized(item)
    return {"type": full["type"], "description": full["description"], "vars": full["vars"],
            "params": full["params"], "options": {k: full["options"][k] for k in PROFILE_ONLY}}


# ------------------------------------------------------------------ export
def test_export() -> dict:
    with App(source_node()) as a:
        admin, op, view = session(a, "admin"), session(a, "op"), session(a, "view")
        st, text = export(a, view)
        assert st == 403, f"a viewer exported ({st})"
        st, text = export(a, op)
        assert st == 200, st
        doc = json.loads(text)
        no_secret(text, "the operator's export")
        boot = doc["bootenv"]
        assert sorted(boot) == ["boards", "mappings", "profiles"], sorted(boot)
        assert sorted(boot["boards"]) == [A, B] and sorted(boot["mappings"]) == [A, B]
        creds = boot["boards"][A]["credentials"]
        assert creds == {"stop_string": REDACTED, "login_password": REDACTED, "webhook_url": "",
                         "webhook_off_url": REDACTED, "webhook_on_url": REDACTED,
                         "webhook_header": REDACTED}, creds
        stored = a.state.config.bootenv["boards"]
        assert without_credentials(boot["boards"][A]) == without_credentials(stored[A])
        assert boot["boards"][B]["custom"] == stored[B]["custom"] and \
            boot["boards"][B]["type"] == "custom"
        assert boot["mappings"][A] == a.state.config.bootenv["mappings"][A]
        assert sorted(boot["profiles"]) == ["cust", "lab"], "only the profiles the defaults name"
        assert all(sorted(p) == ["description", "options", "params", "type", "vars"]
                   and sorted(p["options"]) == sorted(PROFILE_ONLY)
                   for p in boot["profiles"].values()), boot["profiles"]
        assert boot["profiles"]["lab"] == proper_of(lab())
        st, text_admin = export(a, admin)
        assert json.loads(text_admin) == doc, "an admin's export is the operator's"
        detail = audit(a, "config_export")
        assert "2 with a bootloader (without its secrets)" in detail, detail
    with App(node([mapping(A, "alpha", 45501)])) as a:
        st, text = export(a, session(a, "admin"))
        assert sorted(json.loads(text)) == ["mappings", "version"], \
            "a node without bootloaders exports what 3.8.0 did"
    print("export: boards (secrets REDACTED), defaults and the profiles they name, for "
          "operators and admins; none of it without a bootloader  OK")
    return doc


# ------------------------------------------------------------------ import
def test_round_trip(doc: dict) -> None:
    with App(node()) as a:
        admin = session(a, "admin")
        a.loop.run_until_complete(a.state.write_config())   # (a first backup)
        backups = len(a.state.store.backup_names())
        page, tok = preview(a, admin, json.dumps(doc).encode())
        sec = section_of(page)
        assert "U-Boot · lab" in sec and "other · cust" in sec, sec[:2000]
        assert "Autoboot stop string (AUTOBOOT_KEYED)" in sec and \
            "Reset webhook header line" in sec, "the secrets to fill in are named"
        assert "Its reset is set to none" in sec, "a webhook reset without its URLs"
        assert a.state.config.bootenv["boards"] == {}, "a preview changes nothing"
        page = apply(a, admin, tok)
        assert "Imported: 3 added, 0 updated, 0 unchanged." in page and \
            "The bootloader settings of 2 mappings were saved at once." in page, \
            page[page.find("banner"):][:400]
        assert len(a.state.store.backup_names()) == backups + 1, "one save for the import"
        section = a.state.config.bootenv
        src = boot_section()
        brd = section["boards"][A]
        assert brd["credentials"] == {k: "" for k in brd["credentials"]}, brd["credentials"]
        expected = copy.deepcopy(src["boards"][A])
        expected["options"]["reset"]["method"] = "none"
        assert without_credentials(brd) == without_credentials(expected), brd["options"]
        assert without_credentials(section["boards"][B]) == \
            without_credentials(src["boards"][B])
        assert section["mappings"] == src["mappings"], section["mappings"]
        assert sorted(section["profiles"]) == ["cust", "lab"]
        assert proper_of(section["profiles"]["lab"]) == proper_of(lab())
        assert not any(section["profiles"]["lab"]["credentials"].values())
        assert C not in section["boards"], "a mapping without one gets none"
        with open(a.state.store.path, encoding="utf-8") as fh:
            disk = fh.read()
        assert json.loads(disk)["bootenv"]["boards"][A]["type"] == "uboot"
        no_secret(disk, "config.json after the import")
        assert "3 mappings, 2 bootloaders (ser2netweb export)" in audit(a, "config_import_merge")
        assert any("bootloader settings imported for 2 mappings: alpha, beta" in ln
                   and "profiles added: lab, cust" in ln for ln in a.lines), a.lines[-5:]
        # the same file again: nothing to do
        page, tok = preview(a, admin, json.dumps(doc).encode())
        sec = section_of(page)
        assert "updates" not in sec[sec.index("<tbody>"):], "the same file again changes nothing"
        backups = len(a.state.store.backup_names())
        page = apply(a, admin, tok)
        assert "Imported: 0 added, 0 updated, 3 unchanged." in page, \
            page[page.find("banner"):][:300]
        assert len(a.state.store.backup_names()) == backups, "nothing written"
        # a mapping the same as the file's whose bootloader is not: an update
        section["boards"][A]["options"]["prompt"] = "x> "
        section["mappings"][B]["mode"] = "merge"
        page, tok = preview(a, admin, json.dumps(doc).encode())
        body = section_of(page)
        body = body[body.index("<tbody>"):]
        assert body.count(">updates<") == 2, body[:3000]
        assert "Bootloader: U-Boot → U-Boot, the file’s settings" in body and \
            "Default environment: cust → cust, the file’s values" in body, body[:3000]
        page = apply(a, admin, tok)
        assert "Imported: 0 added, 2 updated, 1 unchanged." in page, \
            page[page.find("banner"):][:300]
        assert section["boards"][A]["options"]["prompt"] == "=> " and \
            section["mappings"][B]["mode"] == "exact"
    print("round trip on a fresh node: type, options, templates, defaults and profiles come, "
          "no secret (the webhook reset is none), one save; again: unchanged; a changed "
          "bootloader alone: updated  OK")


def test_operator(doc: dict) -> None:
    with App(node()) as a:
        op = session(a, "op")
        page, tok = preview(a, op, json.dumps(doc).encode())
        sec = section_of(page)
        assert "The file’s bootloader settings are left out: only an admin can import them." \
            in sec, sec[:1500]
        page = apply(a, op, tok)
        assert "Imported: 3 added" in page and "were saved at once" not in page, \
            page[page.find("banner"):][:300]
        assert a.state.config.bootenv["boards"] == {} and \
            a.state.config.bootenv["mappings"] == {} and \
            a.state.config.bootenv["profiles"] == {}, "an operator's import left them"
        assert sorted(m.name for m in a.state.config.mappings) == ["alpha", "beta", "gamma"]
        answer = rest_import(a, OP_T, doc, dry=True)
        assert answer["bootloaders"] == 2 and answer["bootloaders_left_out"] is True
        assert any("only an admin can import them" in w for w in answer["warnings"])
        assert [r["bootloader"]["from"] for r in answer["rows"]] == ["left", "left", "kept"]
        answer = rest_import(a, OP_T, doc)
        assert answer["applied"] and a.state.config.bootenv["boards"] == {}
        assert "bootloaders" not in audit(a, "api_config_import_merge")
    print("an operator's import (form and token): the bootloaders are left out, and said so  OK")


def test_merge_by_name(doc: dict) -> None:
    mine = board("uboot", options={"prompt": "old> "},
                 credentials={"stop_string": "mine-stop", "webhook_off_url": "https://mine/off",
                              "webhook_on_url": "https://mine/on"})
    here = {"profiles": {"lab": lab(), "cust": cust()},
            "boards": {"e00000000001": mine, "e00000000003": board("uboot")},
            "mappings": {}}
    maps = [mapping("e00000000001", "alpha", 45511), mapping("e00000000003", "gamma", 45513)]
    with App(node(maps, here)) as a:
        answer = rest_import(a, ADMIN_T, doc, dry=True)
        rows = {r["name"]: r for r in answer["rows"]}
        assert rows["alpha"]["action"] == "update" and rows["alpha"]["bootloader"] == {
            "type": "uboot", "profile": "lab", "from": "file",
            "secrets_missing": ["login_password", "webhook_header"]}, rows["alpha"]
        changes = {c["what"]: (c["before"], c["after"]) for c in rows["alpha"]["changes"]}
        assert changes["Bootloader"] == ("U-Boot", "U-Boot, the file’s settings") and \
            changes["Default environment"] == ("—", "lab"), changes
        assert rows["gamma"]["bootloader"]["from"] == "kept" and \
            rows["gamma"]["bootloader"]["type"] == "uboot", "the file has none for it: kept"
        assert "Its reset is set to none" not in json.dumps(rows["alpha"]["notes"])
        answer = rest_import(a, ADMIN_T, doc)
        assert answer["applied"], answer
        section = a.state.config.bootenv
        assert A not in section["boards"] and A not in section["mappings"], \
            "the board follows the id the mapping keeps"
        got = section["boards"]["e00000000001"]
        assert got["credentials"]["stop_string"] == "mine-stop" and \
            got["credentials"]["webhook_on_url"] == "https://mine/on" and \
            not got["credentials"]["login_password"], got["credentials"]
        assert got["options"]["prompt"] == "=> " and \
            got["options"]["reset"]["method"] == "webhook", "its own URLs keep the reset"
        assert section["mappings"]["e00000000001"]["profile"] == "lab"
        assert section["boards"]["e00000000003"] == board("uboot"), "kept as it was"
        assert "3 mappings, 2 bootloaders" in audit(a, "api_config_import_merge")
    print("merge by name: the board goes under the existing id with that mapping's own "
          "secrets; the preview lists the change; a mapping the file has none for keeps its "
          "own  OK")


def test_profiles(doc: dict) -> None:
    other_lab = lab(vars={"bootdelay": "5", "ipaddr": "{ip}"})
    here = {"profiles": {"lab": other_lab, "cust": cust()}}
    with App(node(bootenv=here)) as a:
        admin = session(a, "admin")
        page, tok = preview(a, admin, json.dumps(doc).encode())
        sec = section_of(page)
        assert sec.count("Profile “lab” is here already, with other content") == 1, sec[:3000]
        assert "Profile “cust”" not in sec, "the same content: nothing said"
        apply(a, admin, tok)
        section = a.state.config.bootenv
        assert section["profiles"]["lab"] == other_lab and section["profiles"]["cust"] == cust()
        assert section["mappings"][A]["profile"] == "lab" and \
            section["mappings"][B]["profile"] == "cust"
        assert any("profiles kept as they are (other content in the file): lab" in ln
                   for ln in a.lines)
    no_ip = {"type": "uboot", "vars": {"bootdelay": "1"}}
    with App(node(bootenv={"profiles": {"lab": no_ip}})) as a:
        answer = rest_import(a, ADMIN_T, doc)
        alpha = next(r for r in answer["rows"] if r["name"] == "alpha")
        notes = " ".join(n["text"] for n in alpha["notes"])
        assert "Its default environment “lab” is left out: not a parameter of this profile: " \
               "ip" in notes, notes
        assert alpha["bootloader"]["profile"] == "" and \
            A not in a.state.config.bootenv["mappings"] and \
            a.state.config.bootenv["boards"][A]["type"] == "uboot"
        assert a.state.config.bootenv["profiles"]["lab"] == no_ip
    print("profiles: the same content is left alone, other content is kept and named (the "
          "defaults use it), a default that doesn't fit it is left out with why  OK")


def test_backup_mappings() -> None:
    with App(source_node()) as a:
        admin = session(a, "admin")
        a.loop.run_until_complete(a.state.write_config())
        name = a.state.store.backup_names()[0]
        # since then: A's board is none without secrets, C has one
        section = a.state.config.bootenv
        section["boards"][A] = boardmod.default_board("none")
        section["boards"][C] = board("uboot", credentials={"stop_string": "c-stop"})
        a.loop.run_until_complete(a.state.write_config())
        st, h, _t = a.call("POST", "/settings/backups/restore-mappings",
                           fields={"_csrf": CSRF, "name": name}, headers={"Cookie": admin})
        assert st == 303, st
        st, _h, page = a.call("GET", next(v for k, v in h if k == "location").split("#")[0],
                              headers={"Cookie": admin})
        assert "configuration backup (" in page, page[page.find("banner"):][:300]
        tok = page.split('name="token" value="', 1)[1].split('"', 1)[0]
        sec = section_of(page)
        assert "Autoboot stop string (AUTOBOOT_KEYED)" in sec, "the backup's secrets: named"
        page = apply(a, admin, tok, "replace")
        assert "Imported 3 mappings" in page, page[page.find("banner"):][:300]
        got = a.state.config.bootenv["boards"]
        assert got[A]["type"] == "uboot" and got[A]["options"]["prompt"] == "=> " and \
            not any(got[A]["credentials"].values()), got[A]["credentials"]
        assert got[A]["options"]["reset"]["method"] == "none"
        assert got[C]["credentials"]["stop_string"] == "c-stop", \
            "the backup has none for gamma: its board stays"
        with open(a.state.store.path, encoding="utf-8") as fh:
            disk = json.load(fh)
        # (the boards: the node's own profiles keep what they have)
        no_secret(json.dumps(disk["bootenv"]["boards"]), "the boards after the restore")
    print("a backup's mappings only: the boards come back without the backup's secrets "
          "(named), one it has none for stays  OK")


def test_37_file() -> None:
    with open(FIXTURE, encoding="utf-8") as fh:
        doc = json.load(fh)
    for m in doc["mappings"]:   # (nothing starts: no socket in this test)
        m["enabled"] = False
    doc.pop("can_buses", None)
    secrets = ("dummy-stop-3.7.2", "dummy-login-3.7.2", "dummy-pdu-token-3.7.2",
               "pdu.example.invalid")
    with App(node()) as a:
        answer = rest_import(a, ADMIN_T, doc)
        assert any("written before 3.8.0" in w for w in answer["warnings"]), answer["warnings"]
        rows = {r["name"]: r["bootloader"] for r in answer["rows"]}
        assert rows["PLC-1 raw"]["from"] == "file" and rows["PLC-1 raw"]["type"] == "uboot"
        assert rows["Serial bridge"] == {"type": "custom", "profile": "dev-cli", "from": "file",
                                         "secrets_missing": []}, rows["Serial bridge"]
        assert rows["Telnet console"]["type"] == "none", "no trace of its bootloader here"
        section = a.state.config.bootenv
        plc = section["boards"]["aaaa00000001"]
        assert plc["options"]["prompt"] == "=> " and plc["options"]["reset"]["method"] == "none"
        assert plc["options"]["reset"]["webhook_mode"] == "two_step"
        assert set(rows["PLC-1 raw"]["secrets_missing"]) >= {"stop_string", "webhook_header"}
        assert section["boards"]["aaaa00000007"]["custom"]["set"] != \
            boardmod.default_board("custom")["custom"]["set"], "its templates came"
        assert section["mappings"]["aaaa00000001"]["expect"] == {"serial#": "LAB-0001"}
        text = json.dumps(section)
        leaked = [s for s in secrets if s in text]
        assert not leaked, f"the 3.7.2 file's secrets came: {leaked}"
        assert not any(p.get("credentials", {}).get("stop_string")
                       for p in section["profiles"].values())
    print("a config.json of 3.7.2: the boards migrate_boards makes of it, none of its "
          "secrets  OK")


def test_replace_and_unreadable() -> None:
    with App(source_node()) as a:
        other = {"version": 1, "mappings": [mapping("d00000000001", "delta", 45504)],
                 "bootenv": {"boards": {"d00000000001": {"type": "uboot",
                                                         "options": {"prompt": 7}}}}}
        answer = rest_import(a, ADMIN_T, other, mode="replace")
        assert any("its bootloader settings can’t be used here" in w
                   for w in answer["warnings"]), answer["warnings"]
        assert [m.name for m in a.state.config.mappings] == ["delta"]
        section = a.state.config.bootenv
        assert "d00000000001" not in section["boards"]
        assert A in section["boards"], "removed live only: its board stays (a revert finds it)"
        a.loop.run_until_complete(live.save_default(a.state, None))
        assert A not in section["boards"] and A not in section["mappings"], \
            "the removal saved as default: its board and default are pruned"
    print("replace: a removed mapping's board goes when that is saved as default; a board "
          "that can't be read is left out with a warning  OK")


def test_odd_files(doc: dict) -> None:
    """The planner on odd input: no 500, what can't be used is left out with why."""
    def parsed(boot) -> importer.ImportPlan:
        return importer.parse_mappings_file(json.dumps(
            {"version": 1, "mappings": [mapping(A, "alpha", 45501)], "bootenv": boot}).encode())
    plan = parsed([1, 2])
    assert plan.bootloader is None and any("(bootenv) can’t be read" in w
                                           for w in plan.warnings), plan.warnings
    plan = parsed({"mappings": {A: {"profile": "../" + "x" * 100}}})
    assert plan.bootloader is None and any("its default environment can’t be read" in w
                                           for w in plan.warnings), plan.warnings
    plan = parsed({"boards": {A: {"type": "uboot", "options": {"reset": {
        "method": "webhook"}}, "credentials": {"webhook_url": "x"}}},
        "mappings": {A: {"profile": "gone"}}, "profiles": {"other": lab()}})
    entry = plan.bootloader.entries[0]
    assert entry.secrets == ["webhook_url"] and plan.bootloader.profiles == {"gone": None}
    # stored under that id: a secret that can't be used (a hand edit) is not kept
    section = {"profiles": {}, "mappings": {}, "boards": {A: {
        **boardmod.default_board("uboot"),
        "credentials": {**boardmod.default_board("uboot")["credentials"],
                        "webhook_url": "not a url", "stop_string": "kept"}}}}
    planned = transfer.plan(section, plan.bootloader, [A], {A})
    out = planned.outcomes[0]
    assert out.board["credentials"]["webhook_url"] == "" and \
        out.board["credentials"]["stop_string"] == "kept" and \
        out.board["options"]["reset"]["method"] == "none" and out.missing == ["webhook_url"]
    assert any("“gone” is left out: no profile has this name" in n
               for n in out.notes), out.notes
    assert planned.profiles_added == {}, "no default names it: not added"
    # the file's mapping without an id gets a new one: nothing links its bootloader
    bare = {"version": 1, "mappings": [{k: v for k, v in mapping(A, "alpha", 45501).items()
                                        if k != "id"}], "bootenv": doc["bootenv"]}
    assert importer.parse_mappings_file(json.dumps(bare).encode()).bootloader is None
    print("odd files: a bootenv that is no object, a bad profile name, a stored secret that "
          "can't be used, a profile in neither: left out with why  OK")


# ------------------------------------------------------------------ older importers
OLD_TAGS = ("v3.7.2", "v3.8.0")
CHILD = r"""
import json, os, sys
root, path, version = sys.argv[1:4]
sys.path.insert(0, root)
import ser2netweb
def same(p):
    return os.path.normcase(os.path.realpath(p))
assert same(os.path.dirname(ser2netweb.__file__)) == same(os.path.join(root, "ser2netweb"))
assert ser2netweb.__version__ == version, ser2netweb.__version__
from ser2netweb import importer
with open(path, "rb") as fh:
    raw = fh.read()
plan = importer.parse_for_preview(raw, "ser2netweb-mappings.json")
general, notes = plan.split_warnings()
rows = importer.plan_rows([], plan.mappings, "merge", notes=notes, absent=plan.absent)
new, touched = importer.apply_import([], plan.mappings, "merge", absent=plan.absent)
print(json.dumps({"source": plan.source, "names": [m.name for m in new],
                  "ids": [m.id for m in new], "warnings": plan.warnings,
                  "actions": [r["action"] for r in rows]}))
"""


def old_code(tag: str) -> str:
    """git's tree of a release (fetched when the clone lacks it), "" when it can't be had
    outside CI; under CI that fails, saying why (test_upgrade_from_3_7.downgrade_code)."""
    why = ""
    try:
        if _git("cat-file", "-e", f"{tag}:ser2netweb").returncode == 0:
            return tag
        shallow = _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        got = _git("fetch", *(["--depth=1"] if shallow else []), "origin", "tag", tag,
                   timeout=FETCH_S)
        if got.returncode == 0 and _git("cat-file", "-e", f"{tag}:ser2netweb").returncode == 0:
            return tag
        why = got.stderr.strip()[-500:] or f"git fetch answered {got.returncode}"
    except FileNotFoundError:
        why = "git is not installed"
    except subprocess.TimeoutExpired:
        why = f"git fetch took more than {FETCH_S} s"
    if os.environ.get("CI"):
        raise AssertionError(f"CI: the tag {tag} could not be had for the older importer's "
                             f"check: {why}")
    return ""


def test_older_importers(doc: dict) -> None:
    assert "bootenv" in doc
    for tag in OLD_TAGS:
        if not old_code(tag):
            print(f"SKIP: {tag}'s importer (no {tag} tag here, and it could not be fetched)")
            continue
        tmp = tempfile.mkdtemp(prefix="s2n_oldimp_")
        try:
            archive = subprocess.run(["git", "archive", tag, "ser2netweb"], cwd=ROOT,
                                     check=True, capture_output=True).stdout
            code = os.path.join(tmp, "code")
            os.makedirs(code)
            unpack(archive, code)
            path = os.path.join(tmp, "ser2netweb-mappings.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2)
            res = subprocess.run([sys.executable, "-c", CHILD, code, path, tag[1:]], cwd=tmp,
                                 capture_output=True, text=True, encoding="utf-8",
                                 timeout=120, env=child_env())
            assert res.returncode == 0, f"{tag}'s importer failed: " \
                                        f"{tail(res.stderr, 'Traceback', 1200)}"
            seen = json.loads(res.stdout.strip().splitlines()[-1])
            assert seen["names"] == ["alpha", "beta", "gamma"] and \
                seen["ids"] == [A, B, C] and seen["actions"] == ["add"] * 3, seen
            assert seen["source"] == "ser2netweb export", seen["source"]
            assert not any("bootenv" in w or "bootloader" in w.lower()
                           for w in seen["warnings"]), seen["warnings"]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        print(f"{tag}'s importer takes a 3.9.0 export: same mappings, its bootenv key "
              "ignored  OK")


def main() -> None:
    doc = test_export()
    test_round_trip(doc)
    test_operator(doc)
    test_merge_by_name(doc)
    test_profiles(doc)
    test_backup_mappings()
    test_37_file()
    test_replace_and_unreadable()
    test_odd_files(doc)
    test_older_importers(doc)
    print("\nPASS: the bootloader travels with its mapping through export and import")


if __name__ == "__main__":
    main()
