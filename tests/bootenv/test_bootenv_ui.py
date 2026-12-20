"""A mapping's bootloader in the dashboard's pages (3.8.0, #251 / #252), in-process (no port
runs; static/bootenv.js itself: tests/web/test_ui_markup.py on a DOM stand-in and
tests/web/test_ui_layout.py in a browser):

  * the mapping form's Bootloader part: an admin's only (an operator's form, a cluster
    peer's form have none of it), for a new mapping and an edit and when a refused save
    shows the form again; it starts from the board, the default environment and the
    profiles, never a stored secret (only whether one is set), and the browser posts
    nothing of it with the mapping; the mapping's save names the mapping it saved
    (X-Mapping-Id), a new one's too, so the script saves the board after it;
  * the mappings table: a row whose mapping has a bootloader shows its type, its status
    against the default environment (and an unsaved-changes mark) and a Bootloader button
    to operators and admins — nothing for type none, nothing at all for viewers; the
    statuses come from one BootEnv.rows per refresh (none for viewers), and a new status
    changes the table's hash (the browser gets the new table, else 204);
  * the console: its Bootloader… button and pane only on a mapping with a bootloader, for
    operators and admins; on a console that can't type (read-only, a Modbus gateway) the
    pane shows the stored data only; the row's button opens it at once;
  * a mapping's copy shows its board in the row and in its form, without the original's
    reset webhook (its outlet: the copy's reset is none);
  * a save of a mapping's same settings leaves it running as it is (clients, a bootloader
    job), a change applies it again;
  * a profile that can't be read never breaks the form (listed with its problem); a
    stored board this version can't use opens with what it can read, and a save as the
    form sends it repairs it; a default environment of the other type or whose profile is
    gone is "problem" in the rows, also before any snapshot;
  * the board's revision: a PUT that brings back an older one is refused (409 changed,
    with the current one), a current one or none is taken.

Run: python3 tests/bootenv/test_bootenv_ui.py
"""
from __future__ import annotations

import html
import json
import os
import re
import time

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import board
from tests._formsubmit import browser_post
from tests._server import free_port
from tests.bootenv.test_bootenv_routes import ADMIN_T, CSRF, Client, pw_hash

from ser2netweb.web.auth import hash_token
from ser2netweb.web.routes.bootenv import _profile_choice
from ser2netweb.web.routes.common import TRIGGER

A, B, C, R, M = "map_a", "map_b", "map_c", "map_r", "map_m"
SECRET = "https://pdu.lan/outlet/3?key=never-in-the-page"


def mapping(mid, **net):
    return {"id": mid, "name": mid[4:].upper() + "-board", "serial": {"port": f"/dev/{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": free_port(), **net}}


def config():
    """A: U-Boot with a default environment (a webhook reset, its URL a secret); B: another
    bootloader, no default; C: none; R: U-Boot on a read-only mapping; M: U-Boot on a
    Modbus gateway."""
    users = [{"username": u, "password_hash": pw_hash(), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    return {"users": users,
            "personal_tokens": [{"id": "00000000000000c3", "name": "root",
                                 "sha256": hash_token(ADMIN_T), "role": "admin",
                                 "user": "admin", "source": "local", "created": time.time(),
                                 "expires": 0}],
            "mappings": [mapping(A), mapping(B), mapping(C), mapping(R, read_only=True),
                         mapping(M, protocol="modbus")],
            "bootenv": {"profiles": {"lab": {"vars": {"ipaddr": "{ip}"},
                                             "params": [{"name": "ip", "kind": "ipv4"}]},
                                     "cli": {"type": "custom", "vars": {"x": "1"}}},
                        "mappings": {A: {"profile": "lab", "values": {"ip": "10.0.0.5"},
                                         "mode": "merge", "expect": {"serial#": "S1"}}},
                        "boards": {A: board("uboot", options={"prompt": "=> ", "reset": {
                                       "method": "webhook"}}, credentials={"webhook_url": SECRET}),
                                   B: board("custom"), R: board(), M: board()}}}


class Page(Client):
    """A signed-in page: (status, headers as a dict, body text) of any path."""

    def get(self, path, headers=None):
        if self.headers is None:
            self._login()
        st, h, body = self.a.call("GET", path, headers={**self.headers, **(headers or {})})
        return st, dict(h), body

    def post(self, path, fields):
        if self.headers is None:
            self._login()
        st, h, body = self.a.call("POST", path, fields={**fields, "_csrf": CSRF},
                                  headers={**self.headers, "HX-Request": "true"})
        return st, dict(h), body


def form_data(page):
    """The Bootloader part's data-bootloader (None: the form has no such part)."""
    m = re.search(r'data-bootloader="([^"]*)"', page)
    return json.loads(html.unescape(m.group(1))) if m else None


def row_of(table, mid):
    m = re.search(r'<tr data-mid="%s".*?</tr>' % re.escape(mid), table, re.S)
    assert m, mid
    return m.group(0)


def test_form_by_role():
    with App(config()) as a:
        admin, op = Page(a, user="admin"), Page(a, user="op")
        st, _h, page = admin.get(f"/api/mappings/{A}/form")
        data = form_data(page)
        assert st == 200 and 'id="bootloader-form"' in page and "data-bootenv-i18n" in page
        # its board as GET .../bootloader shows it, the default environment, the profiles
        assert data["mapping"] == A and data["board"]["type"] == "uboot", data
        assert data["board"]["options"]["prompt"] == "=> " and data["problem"] == ""
        assert data["board"]["credentials"]["webhook_url"] == "********", data["board"]
        assert data["board"]["credentials"]["stop_string"] == ""
        assert data["default"] == {"profile": "lab", "values": {"ip": "10.0.0.5"},
                                   "mode": "merge", "expect": {"serial#": "S1"}}, data
        assert [(p["name"], p["type"], [x["name"] for x in p["params"]])
                for p in data["profiles"]] == [("lab", "uboot", ["ip"]), ("cli", "custom", [])]
        assert data["choices"]["reset"] == ["none", "command", "dtr", "rts", "webhook"]
        assert '<option value="uboot" selected>U-Boot</option>' in page
        # never a stored secret, anywhere in the page
        assert "never-in-the-page" not in page and "pdu.lan" not in page
        # the browser posts nothing of it with the mapping (its fields have no name)
        posted = dict(browser_post(page))
        assert not any(k.startswith(("be", "boot", "board")) for k in posted), sorted(posted)
        # a new mapping's: type none, the built-in settings
        st, _h, page = admin.get("/api/mappings/form")
        data = form_data(page)
        assert st == 200 and data["mapping"] == "" and data["default"] is None, data
        assert data["board"]["type"] == "none" and data["board"]["options"]["timeout_s"] == 10
        assert '<option value="none" selected>' in page
        # an operator's form has none of it (nor its texts); a viewer gets no form
        for path in (f"/api/mappings/{A}/form", "/api/mappings/form"):
            st, _h, page = op.get(path)
            assert st == 200 and 'name="name"' in page, (path, st)
            assert form_data(page) is None and "data-bootenv-i18n" not in page, path
            assert "bootloader-form" not in page, path
        st, _h, _b = Page(a, user="view").get(f"/api/mappings/{A}/form")
        assert st == 403, st
        # a refused save shows the form again with the part (the script keeps what was
        # typed in it); an operator's again without
        for who, has in ((admin, True), (op, False)):
            st, _h, page = who.get(f"/api/mappings/{A}/form")
            fields = dict(browser_post(page))
            st, _h, page = who.post("/api/mappings/save", {**fields, "network_port": "0"})
            assert st == 400 and 'class="banner error"' in page, (st, page[:300])
            assert (form_data(page) is not None) is has, has
            if has:
                assert form_data(page)["mapping"] == A
    print("mapping form: the Bootloader part for admins only (new, edit, a refused save), no "
          "secret in it, nothing of it posted with the mapping  OK")


def test_save_names_the_mapping():
    """The mapping's save answers with X-Mapping-Id (the script saves the board after it)."""
    with App(config()) as a:
        admin = Page(a, user="admin")
        st, _h, page = admin.get(f"/api/mappings/{C}/form")
        st, h, _b = admin.post("/api/mappings/save", dict(browser_post(page)))
        assert st == 200 and h.get("x-mapping-id") == C, (st, h)
        st, _h, page = admin.get("/api/mappings/form")
        fields = {**dict(browser_post(page)), "name": "Fresh", "serial_port": "/dev/fresh0",
                  "network_port": str(free_port())}
        st, h, _b = admin.post("/api/mappings/save", fields)
        new = [m.id for m in a.state.config.mappings if m.name == "Fresh"]
        assert st == 200 and new and h.get("x-mapping-id") == new[0], (st, h, new)
        # (its form for an edit: type none, no default environment)
        st, _h, page = admin.get(f"/api/mappings/{new[0]}/form")
        data = form_data(page)
        assert data["mapping"] == new[0] and data["board"]["type"] == "none" \
            and data["default"] is None, data
    print("mapping save: X-Mapping-Id names the mapping saved, a new one too  OK")


def test_rows():
    with App(config()) as a:
        calls = []
        real = a.state.bootenv.rows

        async def counted():
            calls.append(1)
            return await real()
        a.state.bootenv.rows = counted   # type: ignore[method-assign]
        view, op, admin = Page(a, user="view"), Page(a, user="op"), Page(a, user="admin")
        # viewers: nothing of it, and it is not even worked out
        st, h, table = view.get("/api/status")
        assert st == 200 and f'data-mid="{A}"' in table and calls == [], (st, calls)
        assert "be-row" not in table and "-bootloader" not in table and "U-Boot" not in table
        for who in (op, admin):
            calls.clear()
            st, h, table = who.get("/api/status")
            assert st == 200 and calls == [1], calls   # (once per refresh, not per row)
            a_row, b_row = row_of(table, A), row_of(table, B)
            assert f'id="m-{A}-boot"' in a_row and ">U-Boot</span>" in a_row, a_row
            assert 'data-be-status="unread"' in a_row and ">not read yet</span>" in a_row
            assert (f'id="m-{A}-bootloader"' in a_row
                    and f"/api/mappings/{A}/console-view?bootloader=1" in a_row), a_row
            assert ">other</span>" in b_row and 'data-be-status="no_default"' in b_row
            assert ">no default</span>" in b_row and f'id="m-{B}-bootloader"' in b_row
            c_row = row_of(table, C)
            assert "be-row" not in c_row and "-bootloader" not in c_row, c_row
            # (a read-only mapping and a Modbus gateway: their stored data)
            for mid in (R, M):
                assert f'id="m-{mid}-bootloader"' in row_of(table, mid), mid
            # the same table again: 204 (the statuses worked out once more, from memory)
            calls.clear()
            st, h2, body = who.get("/api/status", {"X-Content-Hash": h["x-content-hash"]})
            assert st == 204 and body == "" and calls == [1], (st, calls)
        # a status that changed changes the table: a snapshot as the default wants it
        a.state.bootenv.snapshots.save(A, "a", "pull", {"ipaddr": "10.0.0.5", "serial#": "S1"})
        st, h3, table = op.get("/api/status", {"X-Content-Hash": h["x-content-hash"]})
        a_row = row_of(table, A)
        assert st == 200 and 'data-be-status="same"' in a_row and "tag tag-ok" in a_row, st
        assert ">same as default</span>" in a_row
        a.state.bootenv.snapshots.save(A, "a", "after", {"ipaddr": "10.0.0.9"})
        a.state.bootenv._dirty[A] = {"mapping": A, "detail": "test"}
        st, _h, table = op.get("/api/status", {"X-Content-Hash": h3["x-content-hash"]})
        a_row = row_of(table, A)
        assert st == 200 and 'data-be-status="differs"' in a_row and "data-be-dirty" in a_row
        # in Turkish
        st, _h, table = Page(a, user="op", lang="tr").get("/api/status")
        assert ">varsayılandan farklı</span>" in row_of(table, A) and ">Önyükleyici</button>" \
            in row_of(table, A), row_of(table, A)
    print("mappings table: the bootloader's type, status and button for operators and admins "
          "(none for type none, nothing for viewers), from one rows call per refresh; a new "
          "status changes the table  OK")


def test_console():
    with App(config()) as a:
        view, op, admin = Page(a, user="view"), Page(a, user="op"), Page(a, user="admin")
        for who, is_admin in ((op, False), (admin, True)):
            st, _h, page = who.get(f"/api/mappings/{A}/console-view")
            assert st == 200 and "data-bootenv-open" in page and 'id="bootenv-pane"' in page
            assert f'data-mapping="{A}"' in page and "data-stored-only" not in page
            assert f'data-admin="{"1" if is_admin else "0"}"' in page
            assert "data-bootenv-autoopen" not in page and "data-bootenv-i18n" in page
            # the row's button: open at once
            st, _h, page = who.get(f"/api/mappings/{A}/console-view?bootloader=1")
            assert "data-bootenv-autoopen" in page, page[:400]
            # type none: no button, no pane, no texts (the commands panel stays)
            st, _h, page = who.get(f"/api/mappings/{C}/console-view?bootloader=1")
            assert st == 200 and "data-bootenv-open" not in page and "bootenv-pane" not in page
            assert "data-bootenv-i18n" not in page and 'id="console-cmds"' in page
            # a console that can't type: the stored data only
            for mid in (R, M):
                st, _h, page = who.get(f"/api/mappings/{mid}/console-view")
                assert 'data-stored-only="1"' in page and 'id="bootenv-pane"' in page, mid
                assert 'id="console-cmds"' not in page, mid
        # viewers: none of it
        for mid in (A, R):
            st, _h, page = view.get(f"/api/mappings/{mid}/console-view?bootloader=1")
            assert st == 200 and "bootenv" not in page, mid
    print("console: the Bootloader… button and pane only with a bootloader, for operators and "
          "admins; the stored data only where the console can't type; opened at once from "
          "the row  OK")


def test_copy():
    with App(config()) as a:
        admin = Page(a, user="admin")
        st, h, _b = admin.post(f"/api/mappings/{A}/duplicate", {})
        assert st == 200 and h.get("hx-trigger") == TRIGGER["HX-Trigger"], (st, h)
        copy = [m for m in a.state.config.mappings if m.name.startswith("A-board (copy")][0]
        st, _h, table = admin.get("/api/status")
        row = row_of(table, copy.id)
        assert ">U-Boot</span>" in row and f'id="m-{copy.id}-bootloader"' in row, row
        st, _h, page = admin.get(f"/api/mappings/{copy.id}/form")
        data = form_data(page)
        assert data["board"]["type"] == "uboot" and data["board"]["options"]["prompt"] == "=> "
        # (not the original's outlet: its webhook URL, and so no webhook reset)
        assert data["board"]["credentials"]["webhook_url"] == "" and SECRET not in page
        assert data["board"]["options"]["reset"]["method"] == "none", data["board"]
        assert data["default"] == {"profile": "lab", "values": {}, "mode": "merge"}, data
        st, _h, page = admin.get(f"/api/mappings/{A}/form")
        assert form_data(page)["board"]["options"]["reset"]["method"] == "webhook"
    print("a mapping's copy: its board in the row and in its form, without the original's "
          "reset webhook  OK")


def test_unchanged_save_keeps_running():
    """A save of the same settings (the form's Apply, nothing changed: the script sends
    the mapping only when its fields changed, but an older page or a peer may) leaves the
    running mapping as it is: its clients and a bootloader job on it stay. A changed one is
    applied again."""
    with App(config()) as a:
        admin = Page(a, user="admin")
        sup = a.state.supervisor
        stops = []
        real_stop = sup._stop_runner

        async def counted(r):
            stops.append(r)
            return await real_stop(r)
        sup._stop_runner = counted   # type: ignore[method-assign]

        def save(**changes):
            st, _h, page = admin.get(f"/api/mappings/{A}/form")
            st, h, _b = admin.post("/api/mappings/save", {**dict(browser_post(page)), **changes})
            assert st == 200 and h.get("x-mapping-id") == A, (st, h)
            return sup.get_runner(A)
        first = save()
        assert first is not None and first.status.state != "stopped", first.status.state
        assert save() is first and stops == [], (stops, first.status.state)
        changed = save(serial_baudrate="57600")
        assert changed is not first and stops == [first], stops
        assert a.state.config.get_mapping(A).serial.baudrate == 57600
    print("mapping save: the same settings leave the running mapping as it is, a change "
          "applies it again  OK")


def test_profiles_that_cant_be_read():
    """One profile that can't be read (options or params of the wrong kind, no object at
    all) never breaks the admin's form: it is listed with its problem, not offered; its
    parameters are shown only as far as they can be."""
    cfg = config()
    cfg["bootenv"]["profiles"].update({
        "handmade": {"vars": {"a": "1"}, "options": "oops", "params": "x"},
        "junk": "not an object",
        "odd": {"vars": {"b": "{ok}"}, "params": [{"name": "ok", "choices": ["a", 1]}, {"name": 3},
                                                 "x"]}})
    with App(cfg) as a:
        admin = Page(a, user="admin")
        for path in (f"/api/mappings/{A}/form", "/api/mappings/form"):
            st, _h, page = admin.get(path)
            assert st == 200 and form_data(page) is not None, (path, st, page[:300])
        st, _h, page = admin.get(f"/api/mappings/{A}/form")
        fields = dict(browser_post(page))
        st, _h, page = admin.post("/api/mappings/save", {**fields, "network_port": "0"})
        assert st == 400 and form_data(page) is not None, st   # (shown again)
        listed = {p["name"]: p for p in form_data(page)["profiles"]}
        assert listed["handmade"]["problem"] and listed["handmade"]["params"] == [], listed
        assert "junk" not in listed   # (dropped at load, with a note)
        assert _profile_choice("junk", "not an object") == {
            "name": "junk", "type": "uboot", "params": [], "ram_addr": "",
            "problem": "not a JSON object"}
        assert [x["name"] for x in listed["odd"]["params"]] == ["ok"], listed["odd"]
        assert listed["lab"]["problem"] == "" and listed["lab"]["ram_addr"] == "${loadaddr}"
        assert all(isinstance(x["name"], str) for p in listed.values() for x in p["params"])
        st, _h, table = Page(a, user="op").get("/api/status")
        assert st == 200
    print("mapping form: a profile that can't be read is listed with its problem, the form "
          "opens for every mapping  OK")


def test_status_says_problem():
    """A default environment that can't be used is "problem" also before any snapshot: its
    profile gone, or of the other type than the board (an admin changed the board's type;
    the board's PUT doesn't refuse it, the default's does)."""
    with App(config()) as a:
        ui = Client(a, user="admin")
        st, cur = ui.call("GET", f"/mappings/{A}/bootloader")
        st, out = ui.call("PUT", f"/mappings/{A}/bootloader", {**cur["board"], "type": "custom"})
        assert st == 200, (st, out)
        st, rows = ui.call("GET", "/bootenv/rows")
        assert rows[A] == {"type": "custom", "status": "problem", "dirty": False}, rows[A]
        st, d = ui.call("GET", f"/mappings/{A}/bootenv/default")
        assert "of its type" in d["problem"], d
        st, out = ui.call("PUT", f"/mappings/{A}/bootenv/default",
                          {"profile": "lab", "values": {"ip": "10.0.0.5"}})
        assert st == 400 and out["path"] == "profile", out
        st, out = ui.call("PUT", f"/mappings/{A}/bootloader", {**cur["board"], "type": "uboot"})
        st, rows = ui.call("GET", "/bootenv/rows")
        assert rows[A]["status"] == "unread", rows[A]
        del a.state.config.bootenv["profiles"]["lab"]   # (gone: a hand edit)
        st, rows = ui.call("GET", "/bootenv/rows")
        assert rows[A]["status"] == "problem", rows[A]
    print("rows: a default environment of the other type or with its profile gone is "
          "\"problem\", before any snapshot too  OK")


def test_problem_board_repaired():
    """A stored board this version can't use (a field of another version, a value it can't
    read) opens in the form with what can be read, without the rest: saved as the form
    sends it, it replaces the stored one."""
    cfg = config()
    cfg["bootenv"]["boards"][B] = {"type": "custom", "options": {
        "newopt": 1, "prompt": "X> ", "timeout_s": "slow",
        "reset": {"method": "dtr", "pulse_ms": 50, "zzz": 1}},
        "custom": {"set": "set {name}={value}", "quote": "nope"}}
    with App(cfg) as a:
        admin = Page(a, user="admin")
        st, _h, page = admin.get(f"/api/mappings/{B}/form")
        data = form_data(page)
        assert "newopt" in data["problem"], data["problem"]
        b = data["board"]
        assert b["type"] == "custom" and "newopt" not in b["options"], b["options"]
        assert (b["options"]["prompt"], b["options"]["timeout_s"]) == ("X> ", 10), b["options"]
        assert b["options"]["reset"]["method"] == "dtr" and b["options"]["reset"]["pulse_ms"] == 50
        assert "zzz" not in b["options"]["reset"], b["options"]["reset"]
        assert b["custom"]["set"] == "set {name}={value}" and b["custom"]["quote"] == "single"
        # (as static/bootenv.js sends it: the board as shown, secrets kept)
        ui = Client(a, user="admin")
        body = {**b, "credentials": {k: "********" for k in b["credentials"]}, "rev": data["rev"]}
        st, out = ui.call("PUT", f"/mappings/{B}/bootloader", body)
        assert st == 200 and out["problem"] == "", (st, out)
        stored = a.state.config.bootenv["boards"][B]
        assert "newopt" not in stored["options"] and stored["options"]["prompt"] == "X> "
    print("mapping form: a stored board this version can't use opens with what it can read, "
          "and a save repairs it  OK")


def test_revision():
    """The board's revision (GET, the form): a PUT that brings back an older one is
    refused (409 changed, with the current one), a current one or none is taken (REST
    clients before it send none)."""
    with App(config()) as a:
        rest = Client(a, ADMIN_T)
        ui = Client(a, user="admin")
        admin = Page(a, user="admin")
        st, cur = rest.call("GET", f"/mappings/{A}/bootloader")
        rev = cur["rev"]
        st, _h, page = admin.get(f"/api/mappings/{A}/form")
        assert form_data(page)["rev"] == rev and len(rev) == 24, (form_data(page)["rev"], rev)
        body = {**cur["board"], "options": {**cur["board"]["options"], "prompt": "A> "}}
        st, out = rest.call("PUT", f"/mappings/{A}/bootloader", {**body, "rev": rev})
        assert st == 200 and out["rev"] != rev, (st, out)
        newer = out["rev"]
        for who, text in ((rest, "changed since that revision"), (ui, "changed meanwhile")):
            st, out = who.call("PUT", f"/mappings/{A}/bootloader", {**body, "rev": rev})
            assert st == 409 and out["error"] == "changed" and text in out["detail"], out
            assert out["rev"] == newer, out
        st, out = rest.call("PUT", f"/mappings/{A}/bootloader", {**body, "rev": 5})
        assert st == 400 and out["path"] == "board.rev", out
        st, out = rest.call("PUT", f"/mappings/{A}/bootloader", body)   # (none: taken)
        assert st == 200, (st, out)
        st, out = ui.call("PUT", f"/mappings/{A}/bootloader", {**body, "rev": out["rev"]})
        assert st == 200, (st, out)
        assert "never-in-the-page" not in json.dumps(out)
    print("board revision: an older one refused (409, with the current one), a current one "
          "or none taken  OK")


def main():
    test_form_by_role()
    test_save_names_the_mapping()
    test_rows()
    test_console()
    test_copy()
    test_unchanged_save_keeps_running()
    test_profiles_that_cant_be_read()
    test_status_says_problem()
    test_problem_board_repaired()
    test_revision()
    print("\nPASS: a mapping's bootloader in the pages")


if __name__ == "__main__":
    main()
