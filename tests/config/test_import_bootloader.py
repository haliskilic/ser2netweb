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
    file again is "unchanged", writes nothing and claims nothing (banner, log, audit);
  * an operator's import (web UI and REST token) leaves the bootloaders, says so in the
    preview / warnings, and imports the mappings;
  * a merge by name puts the board under the existing mapping's id, which keeps its own
    credentials (and so its webhook reset); the preview lists the bootloader changes; a file
    that speaks about bootloaders sets a mapping it has none for to none, one that says
    nothing about them leaves each mapping's own (the rows say which);
  * profiles: one of the same name and content is left alone, one with other content is
    kept (a note in the row) and the defaults name it; a default whose values don't fit the
    profile that stays is left out with why;
  * a configuration backup's "only its mappings" brings the boards back without the
    backup's credentials (the current ones stay; the ones it had are named), and none for a
    mapping it has none for;
  * a config.json written by 3.7.2 (tests/fixtures/config-3.7.2.json) brings the boards
    config.migrate_boards makes of it, without any of its secrets — U-Boot for a mapping
    without a default environment whose bootloader was used here (its data folder); a
    backup of this node written before 3.8.0 (Only its mappings, and restored whole) is read
    as the change history reads it: the boards its upgrade made, by its own save; refused
    when that save can't be read now;
  * a part of the file that can't be used — a board, a default environment (values that
    don't fit the profile that stays, the other bootloader type) — leaves that part as it is
    stored and the rest comes; a regular expression a board can't have makes the dry run
    and the preview say so and the import refused (nothing changes); the profile limit
    counts only the profiles an applied default names; a preview made by an admin and
    applied (or only looked at again) after a demotion leaves the bootloaders and CAN buses
    out; only what the import writes is probed (a profile it keeps or that no applied
    default names never refuses it), a plan changed under the lock is refused, the regex
    worker down refuses it; a boards / mappings part that is no object wipes nothing; the
    own export re-imported over a default an older release wrote changes nothing;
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
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._bootenv_boards import board
from tests.config.test_upgrade_from_3_7 import (FETCH_S, ROOT, _git, child_env, data_folder,
                                               tail, unpack)

from ser2netweb import i18n, importer, live
from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv import transfer
from ser2netweb.bootenv.profile import PROFILE_ONLY, PROFILES_MAX, REDACTED
from ser2netweb.sequences.regexwork import RegexUnavailable
from ser2netweb.web.routes import ops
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
        backups, lines = len(a.state.store.backup_names()), len(a.lines)
        page = apply(a, admin, tok)
        assert "Imported: 0 added, 0 updated, 3 unchanged." in page and \
            "were saved at once" not in page, page[page.find("banner"):][:300]
        assert len(a.state.store.backup_names()) == backups, "nothing written"
        assert not any("bootloader settings imported" in ln for ln in a.lines[lines:]), \
            a.lines[lines:]
        assert "bootloaders" not in audit(a, "config_import_merge"), "nothing imported"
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
        assert [r["bootloader"]["from"] for r in answer["rows"]] == ["left", "left", "left"]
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
            "type": "uboot", "profile": "lab", "from": "file", "left_out": [], "changed": True,
            "secrets_missing": ["login_password", "webhook_header"]}, rows["alpha"]
        changes = {c["what"]: (c["before"], c["after"]) for c in rows["alpha"]["changes"]}
        assert changes["Bootloader"] == ("U-Boot", "U-Boot, the file’s settings") and \
            changes["Default environment"] == ("—", "lab"), changes
        gamma = rows["gamma"]
        assert gamma["bootloader"]["from"] == "file" and gamma["bootloader"]["type"] == "none" \
            and {"what": "Bootloader", "before": "U-Boot", "after": "none", "kept": False,
                 "security": False} in gamma["changes"], gamma
        assert "The file has bootloader settings, but none for this mapping: it is set to " \
               "none." in json.dumps(gamma["notes"], ensure_ascii=False), gamma["notes"]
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
        assert section["boards"]["e00000000003"]["type"] == "none", \
            "the file speaks about bootloaders and has none for gamma: none"
        assert "3 mappings, 3 bootloaders" in audit(a, "api_config_import_merge")
    with App(node(maps, here)) as a:   # a file that says nothing about bootloaders
        silent = {k: v for k, v in doc.items() if k != "bootenv"}
        answer = rest_import(a, ADMIN_T, silent)
        rows = {r["name"]: r for r in answer["rows"]}
        assert [rows[n]["bootloader"]["from"] for n in ("alpha", "gamma")] == ["kept", "kept"]
        assert rows["beta"]["bootloader"]["from"] == "none"
        assert "The file says nothing about bootloaders: this mapping keeps its own." in \
            json.dumps(rows["gamma"]["notes"], ensure_ascii=False)
        assert a.state.config.bootenv["boards"] == here["boards"], "kept as they were"
    print("merge by name: the board goes under the existing id with that mapping's own "
          "secrets; the preview lists the change; a mapping a file speaking about "
          "bootloaders has none for gets none, a silent file keeps each one's own  OK")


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
        assert "The file’s default environment “lab” can’t be used here (not a parameter of " \
               "this profile: ip); it keeps the one it has." in notes, notes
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
        assert got[C]["type"] == "none" and got[C]["credentials"]["stop_string"] == "c-stop", \
            "the backup has none for gamma: none, its own secrets kept"
        with open(a.state.store.path, encoding="utf-8") as fh:
            disk = json.load(fh)
        # (the boards: the node's own profiles keep what they have)
        no_secret(json.dumps(disk["bootenv"]["boards"]), "the boards after the restore")
    print("a backup's mappings only: the boards come back without the backup's secrets "
          "(named), one it has none for gets none  OK")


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
                                         "left_out": [], "changed": True,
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
    with App(node()) as a:   # Telnet console's bootloader was used here: U-Boot, as upgraded
        data_folder(a.tmp)
        answer = rest_import(a, ADMIN_T, doc)
        telnet = next(r for r in answer["rows"] if r["name"] == "Telnet console")
        assert telnet["bootloader"]["type"] == "uboot" and telnet["bootloader"]["from"] == "file"
        assert a.state.config.bootenv["boards"]["aaaa00000002"] == \
            boardmod.default_board("uboot")
        assert "aaaa00000003" not in a.state.config.bootenv["boards"], \
            "nothing of it in the file nor here: none"
    print("a config.json of 3.7.2: the boards migrate_boards makes of it, none of its "
          "secrets  OK")


def test_replace_and_unreadable() -> None:
    with App(source_node()) as a:
        other = {"version": 1, "mappings": [mapping("d00000000001", "delta", 45504)],
                 "bootenv": {"boards": {"d00000000001": {"type": "uboot",
                                                         "options": {"prompt": 7}}}}}
        answer = rest_import(a, ADMIN_T, other, mode="replace")
        assert any("its bootloader settings in the file can’t be used here" in w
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
    assert plan.bootloader.entries[0].default_bad and any(
        "its default environment in the file can’t be read; it keeps the one it has." in w
        for w in plan.warnings), plan.warnings
    plan = parsed({"mappings": {A: {"profile": "lab",
                                    "values": {f"v{i}": "1" for i in range(5000)}}}})
    assert plan.bootloader.entries[0].default_bad, "more values than a profile has parameters"
    assert max(len(w) for w in plan.warnings) < 400, "a short note"
    plan = parsed({"boards": {A: {"type": "uboot", "options": {
        f"unknown{i}": 1 for i in range(5000)}}}})
    assert plan.bootloader.entries[0].board_bad and max(len(w) for w in plan.warnings) < 500 \
        and any(" more);" in w for w in plan.warnings), [w[:600] for w in plan.warnings]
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
    assert any("default environment “gone” can’t be used here (no profile has this name)" in n
               for n in out.notes), out.notes
    assert planned.profiles_added == {}, "no default names it: not added"
    # the file's mapping without an id gets a new one: nothing links its bootloader
    bare = {"version": 1, "mappings": [{k: v for k, v in mapping(A, "alpha", 45501).items()
                                        if k != "id"}], "bootenv": doc["bootenv"]}
    entry = importer.parse_mappings_file(json.dumps(bare).encode()).bootloader.entries[0]
    assert entry is not None and not entry.says(), "the file speaks: none for it"
    print("odd files: a bootenv that is no object, a bad profile name, a stored secret that "
          "can't be used, a profile in neither: left out with why  OK")


def test_unusable_parts(doc: dict) -> None:
    """A part of the file that can't be used never wipes what the mapping has: the rest of
    its bootloader comes, checked against the board the mapping ends up with."""
    mine = board("uboot", options={"prompt": "mine> "}, credentials={"stop_string": "mine"})
    here = {"profiles": {"lab": lab()}, "boards": {A: mine},
            "mappings": {A: {"profile": "lab", "values": {"ip": "10.0.0.9"}, "mode": "merge"}}}
    # 1. the board can't be read here (a field of another version), the default can
    bad_board = copy.deepcopy(doc)
    bad_board["bootenv"]["boards"][A]["options"]["future_option"] = 1
    with App(node([mapping(A, "alpha", 45501)], copy.deepcopy(here))) as a:
        answer = rest_import(a, ADMIN_T, {**bad_board, "mappings": bad_board["mappings"][:1]})
        row = answer["rows"][0]
        assert row["bootloader"]["left_out"] == ["board"] and \
            row["bootloader"]["type"] == "uboot", row["bootloader"]
        assert "can’t be used here (bootloader.options: unknown fields: future_option); it " \
               "keeps the ones it has." in json.dumps(answer["warnings"], ensure_ascii=False)
        section = a.state.config.bootenv
        assert section["boards"][A] == mine, "its own board stays, secrets and all"
        assert section["mappings"][A]["values"] == {"ip": "10.0.0.5"}, "the file's default came"
    # 2. the board can, the default can't (its values don't fit the profile that stays,
    # which has other content than the file's)
    other_lab = lab(params=[{"name": "addr", "kind": "ipv4"}], vars={"ipaddr": "{addr}"})
    here2 = {**copy.deepcopy(here), "profiles": {"lab": other_lab},
             "mappings": {A: {"profile": "lab", "values": {"addr": "10.0.0.9"}}}}
    with App(node([mapping(A, "alpha", 45501)], here2)) as a:
        answer = rest_import(a, ADMIN_T, {**doc, "mappings": doc["mappings"][:1]})
        row = answer["rows"][0]
        notes = " ".join(n["text"] for n in row["notes"])
        assert row["bootloader"]["left_out"] == ["default"] and \
            row["bootloader"]["profile"] == "lab", row["bootloader"]
        assert "can’t be used here (not a parameter of this profile: ip); it keeps the one " \
               "it has." in notes and "names it" not in notes, notes
        section = a.state.config.bootenv
        assert section["mappings"][A] == {"profile": "lab", "values": {"addr": "10.0.0.9"}}, \
            "its own default stays"
        assert section["boards"][A]["options"]["prompt"] == "=> " and \
            section["boards"][A]["credentials"]["stop_string"] == "mine", "the file's board came"
        assert section["profiles"]["lab"] == other_lab
    # 3. a default naming a profile of the other bootloader type: left out, with why
    other_type = copy.deepcopy(doc)
    other_type["bootenv"]["mappings"][A] = {"profile": "cust", "values": {}, "mode": "merge"}
    with App(node([mapping(A, "alpha", 45501)], copy.deepcopy(here))) as a:
        answer = rest_import(a, ADMIN_T, {**other_type, "mappings": other_type["mappings"][:1]})
        notes = " ".join(n["text"] for n in answer["rows"][0]["notes"])
        assert "default environment “cust” can’t be used here (this is a profile for another " \
               "bootloader, and the bootloader of this mapping is U-Boot" in notes, notes
        assert a.state.config.bootenv["mappings"][A]["profile"] == "lab" and \
            "cust" not in a.state.config.bootenv["profiles"], "nothing names it: not added"
    print("a part of the file that can't be used (board, default, the other type) leaves "
          "that part as it is; the rest comes  OK")


def test_regex_refused(doc: dict) -> None:
    bad = copy.deepcopy(doc)
    bad["bootenv"]["boards"][A]["options"]["autoboot"]["regex"] = "(unclosed"
    with App(node()) as a:
        answer = rest_import(a, ADMIN_T, bad, dry=True)
        assert answer["valid"] is False and "is not a valid regular expression" in \
            answer["problem"], answer["problem"]
        admin = session(a, "admin")
        page, tok = preview(a, admin, json.dumps(bad).encode())
        sec = section_of(page)
        assert "This import can’t be applied" in sec and "regular expression" in sec
        assert 'type="submit" disabled' in sec, "apply is offered"
        st, _h, text = a.call("POST", "/api/v1/import?mode=merge", raw_body=json.dumps(bad).encode(),
                              headers={"Authorization": f"Bearer {ADMIN_T}",
                                       "Content-Type": "application/json"})
        assert st == 400 and "regular expression" in json.loads(text)["detail"], (st, text[:300])
        assert a.state.config.mappings == [] and a.state.config.bootenv["boards"] == {}, \
            "a refused import changes nothing"
        answer = rest_import(a, OP_T, bad, dry=True)
        assert answer["valid"] is True, "an operator's import leaves the boards: not tried"
    print("a regular expression the board can't have: the dry run and the preview say so, "
          "the import is refused, nothing changes  OK")


def test_profile_limit() -> None:
    stored = {f"p{i:03d}": {"type": "uboot", "vars": {"a": "1"}}
              for i in range(PROFILES_MAX - 1)}
    ids = ["f00000000001", "f00000000002", "f00000000003"]
    file = {"version": 1, "mappings": [mapping(mid, f"m{n}", 45521 + n)
                                       for n, mid in enumerate(ids)],
            "bootenv": {"boards": {mid: board("uboot") for mid in ids},
                        "mappings": {ids[0]: {"profile": "cprof"}, ids[1]: {"profile": "uprof"},
                                     ids[2]: {"profile": "uprof2"}},
                        "profiles": {"cprof": cust(),
                                     "uprof": {"type": "uboot", "vars": {"m": "1"}},
                                     "uprof2": {"type": "uboot", "vars": {"m": "2"}}}}}
    plan = importer.parse_mappings_file(json.dumps(file).encode())
    section = {"profiles": copy.deepcopy(stored), "mappings": {}, "boards": {}}
    planned = transfer.plan(section, plan.bootloader, ids, set())
    assert list(planned.profiles_added) == ["uprof"], "the one unused doesn't count"
    first, second, third = (o.notes for o in planned.outcomes)
    assert any("for another bootloader" in n for n in first), first
    assert planned.outcomes[1].profile == "uprof" and not second
    assert any("profile “uprof2” is not added: at most 200 profiles can be kept" in n
               for n in third), third
    transfer.apply(section, planned)
    assert len(section["profiles"]) == PROFILES_MAX
    print("the profile limit counts only the profiles an applied default names  OK")


def test_demoted_admin(doc: dict) -> None:
    with App(node()) as a:
        admin = session(a, "admin")
        page, tok = preview(a, admin, json.dumps({**doc, "can_buses": [
            {"id": "b10000000001", "name": "lab-bus", "enabled": False,
             "adapter": {"backend": "sim", "channel": "s2n-impboot"}}]}).encode())
        assert "U-Boot · lab" in section_of(page)
        next(u for u in a.state.config.users if u.username == "admin").role = "operator"
        page = apply(a, admin, tok)
        assert "Imported: 3 added" in page, page[page.find("banner"):][:300]
        assert a.state.config.bootenv["boards"] == {} and a.state.config.can_buses == [], \
            "an admin no longer: the bootloaders and CAN buses are left out at apply"
    print("a preview made by an admin, applied after a demotion: bootloaders and CAN buses "
          "left out  OK")


def test_rereview(doc: dict) -> None:
    """What is probed is what is written; a part that is no object; a demoted admin's GET
    of the preview; a stored default an older release wrote; the regex worker down."""
    bad_lab = lab(params=[{"name": "ip", "kind": "ipv4", "pattern": "(unclosed"}])
    # 1. a profile the import never writes can't refuse it: one of a stored name (kept) ...
    kept_name = copy.deepcopy(doc)
    kept_name["bootenv"]["profiles"]["lab"] = bad_lab
    with App(node(bootenv={"profiles": {"lab": lab(), "cust": cust()}})) as a:
        assert rest_import(a, ADMIN_T, kept_name, dry=True)["valid"] is True
        answer = rest_import(a, ADMIN_T, kept_name)
        assert answer["applied"] and a.state.config.bootenv["profiles"]["lab"] == lab() and \
            a.state.config.bootenv["mappings"][A]["profile"] == "lab"
    # ... and one no applied default names (a custom profile on a U-Boot board)
    unused = copy.deepcopy(doc)
    unused["bootenv"]["mappings"][A] = {"profile": "other", "values": {}}
    unused["bootenv"]["profiles"]["other"] = {**cust(), "params": [
        {"name": "q", "kind": "text", "pattern": "(unclosed"}]}
    with App(node()) as a:
        answer = rest_import(a, ADMIN_T, unused)
        assert answer["applied"] and "other" not in a.state.config.bootenv["profiles"]
        assert a.state.config.bootenv["boards"][A]["type"] == "uboot"
    # ... while a profile it adds is tried (refused, nothing changed)
    added = copy.deepcopy(doc)
    added["bootenv"]["profiles"]["lab"] = bad_lab
    with App(node()) as a:
        answer = rest_import(a, ADMIN_T, added, dry=True)
        assert answer["valid"] is False and answer["problem"].startswith(
            "Bootloader profile “lab”:"), answer["problem"]
    # the plan made under the lock writes something the probe didn't try: refused
    with App(node()) as a, mock.patch.object(ops, "probe_bootloaders",
                                             mock.AsyncMock(return_value=set())):
        st, _h, text = a.call("POST", "/api/v1/import?mode=merge",
                              raw_body=json.dumps(doc).encode(),
                              headers={"Authorization": f"Bearer {ADMIN_T}",
                                       "Content-Type": "application/json"})
        assert st == 400 and "changed meanwhile: preview the import again" in text, text[:300]
        assert a.state.config.mappings == [] and a.state.config.bootenv["boards"] == {}
    # 2. a boards / mappings part that is no object: what it would say is unknown, nothing
    # stored is wiped
    here = boot_section()
    for shape in ([1], "x", []):
        for key in ("boards", "mappings"):
            file = copy.deepcopy(doc)
            file["bootenv"][key] = shape
            with App(node([mapping(A, "alpha", 45501), mapping(B, "beta", 45502)],
                          copy.deepcopy(here))) as a:
                answer = rest_import(a, ADMIN_T, {**file, "mappings": file["mappings"][:2]})
                assert any(f"bootenv.{key} is not a JSON object" in w
                           for w in answer["warnings"]), (shape, key, answer["warnings"])
                section = a.state.config.bootenv
                if key == "boards":
                    assert [r["bootloader"]["left_out"] for r in answer["rows"]] == \
                        [["board"], ["board"]]
                    assert section["boards"][A] == here["boards"][A] and \
                        section["boards"][B] == here["boards"][B], (shape, key)
                else:
                    assert section["mappings"] == here["mappings"], (shape, key)
    # 3. a demoted admin's GET of a pending preview: as an operator's
    with App(node()) as a:
        admin = session(a, "admin")
        page, tok = preview(a, admin, json.dumps(doc).encode())
        assert "from the file" in section_of(page)
        next(u for u in a.state.config.users if u.username == "admin").role = "operator"
        with mock.patch.object(ops, "probe_board",
                               mock.AsyncMock(side_effect=AssertionError("probed"))):
            st, _h, page = a.call("GET", f"/settings?import={tok}", headers={"Cookie": admin})
        sec = section_of(page)
        assert st == 200 and "The file’s bootloader settings are left out: only an admin " \
               "can import them." in sec and "from the file" not in sec, sec[:1500]
    # 4. the own export again, the stored default as an older release wrote it: unchanged
    older = boot_section()
    older["mappings"][A] = {"profile": "lab", "values": {"ip": "10.0.0.5"}, "ram_addr": "",
                            "expect": {"serial#": "SN-A"}}
    own = {"version": 1, "mappings": [mapping(A, "alpha", 45501)],
           "bootenv": transfer.export_part(older, [A])}
    plan = importer.parse_mappings_file(json.dumps(own).encode())
    planned = transfer.plan(older, plan.bootloader, [A], {A})
    assert planned.outcomes[0].changed is False and not planned.outcomes[0].changes, \
        planned.outcomes[0].view()
    # the regex worker can't be had: said, refused, nothing changed
    from ser2netweb.bootenv import service
    with App(node()) as a, mock.patch.object(service.REGEX_POOL, "probe", mock.AsyncMock(
            side_effect=RegexUnavailable("no worker"))):
        answer = rest_import(a, ADMIN_T, doc, dry=True)
        assert answer["valid"] is False and "can't be checked now" in \
            answer["problem"].replace("’", "'"), answer["problem"]
        st, _h, text = a.call("POST", "/api/v1/import?mode=merge",
                              raw_body=json.dumps(doc).encode(),
                              headers={"Authorization": f"Bearer {ADMIN_T}",
                                       "Content-Type": "application/json"})
        assert st == 400 and a.state.config.mappings == [] and \
            a.state.config.bootenv["boards"] == {}, (st, text[:200])
    print("re-review: only what is written is probed (a kept or unused profile never "
          "refuses), a plan changed under the lock is refused; a part that is no object "
          "wipes nothing; a demoted admin's preview is an operator's; an older stored "
          "default is no change; the regex worker down refuses  OK")


def test_own_37_backup() -> None:
    """A backup of this node written before 3.8.0, restored through "Only its mappings" and
    as a whole, is read as the change history reads it: the boards its upgrade made (its
    own start-up save, and the traces from before it), not what the data folder holds now.
    RFC got U-Boot only after the upgrade (a snapshot then): none, as the change history's
    restore has it; Telnet console's bootloader had been used before the upgrade: U-Boot,
    also with its traces gone since. The upgrade's save can't be read now: refused."""
    from tests.config import test_change_history as h
    from tests.config import test_change_history_bootloader as hb
    from ser2netweb import changes
    cfg = hb._fixture()
    cfg["users"].append({"username": "s2nadmin", "password_hash": hash_password(PW),
                         "role": "admin", "pwd_version": 1})
    telnet, rfc = hb.TELNET, hb.RFC
    try:
        with App(cfg) as a:
            t0 = time.time() - 7200
            v37, _upgrade = hb._upgrade_app(a, {telnet}, t0)

            async def rfc_board() -> None:
                async with a.state.edit_config():
                    a.state.config.bootenv["boards"][rfc] = boardmod.parse_board(
                        {"type": "uboot", "options": {"prompt": "rfc> "}})
            h.at(t0 - 1800)
            h.run(a, rfc_board())
            h.at(None)
            hb._write(os.path.join(a.state.data_dir, "bootenv", rfc),
                      f"{int((t0 - 1700) * 1000)}-0123456789ab.json", {"id": "0123456789ab"})
            shutil.rmtree(os.path.join(a.state.data_dir, "bootenv", telnet))
            changes._FACTS.clear()
            changes._PARSED.clear()
            changes._SUMMARIES.clear()
            left = h.run(a, changes.load(a.state, v37))
            item = next(m for m in left["mappings"] if m["id"] == rfc)
            pv = changes.preview(a.state, changes.MAPPING, item, left.get("bootenv"), "admin")
            assert (pv["bootloader"].board or {}).get("type", "none") == "none", \
                "the change history's restore of RFC: none"
            admin = f"ser2net_csrf={CSRF}; ser2net_session=" + cookies(a.call(
                "POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                fields={"username": "s2nadmin", "password": PW, "_csrf": CSRF})[1])[
                    "ser2net_session"][0]
            # "Only its mappings"
            st, hd, _t = a.call("POST", "/settings/backups/restore-mappings",
                                fields={"_csrf": CSRF, "name": v37}, headers={"Cookie": admin})
            assert st == 303, st
            st, _h, page = a.call("GET", next(v for k, v in hd if k == "location").split("#")[0],
                                  headers={"Cookie": admin})
            tok = page.split('name="token" value="', 1)[1].split('"', 1)[0]
            apply(a, admin, tok, "replace")
            boards = a.state.config.bootenv["boards"]
            assert boardmod.kind_of(boards.get(rfc)) == "none", \
                f"RFC through Only its mappings: {boards.get(rfc)}"
            assert boards[telnet] == boardmod.default_board("uboot"), \
                "Telnet console: U-Boot, as its upgrade made it"
            # the whole backup, after RFC got its U-Boot again
            h.run(a, rfc_board())
            st, _h, page = a.call("POST", "/settings/backups/restore",
                                  fields={"_csrf": CSRF, "name": v37}, headers={"Cookie": admin})
            assert st == 303, (st, page[page.find("banner"):][:300])
            boards = a.state.config.bootenv["boards"]
            assert boardmod.kind_of(boards.get(rfc)) == "none" and \
                boards[telnet] == boardmod.default_board("uboot"), \
                {k: boardmod.kind_of(v) for k, v in boards.items()}
            # its upgrade's save can't be read now: both refused, nothing changed
            h.run(a, rfc_board())
            before = copy.deepcopy(a.state.config.bootenv)
            changes._FACTS.clear()
            changes._PARSED.clear()
            real = changes._read_uboot

            def failing(path: str):
                raise OSError("in use (test)")
            changes._read_uboot = failing
            try:
                for path in ("/settings/backups/restore-mappings", "/settings/backups/restore"):
                    st, _h, page = a.call("POST", path, fields={"_csrf": CSRF, "name": v37},
                                          headers={"Cookie": f"{admin}; {i18n.COOKIE}=en"})
                    assert st == 400 and "can’t be read now, and it may tell how the upgrade " \
                        "to 3.8 set up the bootloaders of this version: try again" in page, \
                        (path, st, page[page.find("banner"):][:400])
                    assert a.state.config.bootenv == before, path
            finally:
                changes._read_uboot = real
    finally:
        h.at(None)
    print("a backup of this node of before 3.8.0 (Only its mappings, and whole): the boards "
          "its upgrade made, as the change history reads it — RFC none, Telnet console "
          "U-Boot with its traces gone; its upgrade's save unreadable: refused  OK")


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
    test_unusable_parts(doc)
    test_regex_refused(doc)
    test_profile_limit()
    test_demoted_admin(doc)
    test_rereview(doc)
    test_own_37_backup()
    test_older_importers(doc)
    print("\nPASS: the bootloader travels with its mapping through export and import")


if __name__ == "__main__":
    main()
