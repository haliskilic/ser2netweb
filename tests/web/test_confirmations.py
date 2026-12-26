"""Actions that disconnect clients, or that can't be undone, ask first — only those.

  * a row's Stop / Restart (this node's table and the fleet view's peers) ask only while
    clients are connected, with how many will be disconnected (a question at every click
    is soon clicked through); Start never asks;
  * deleting a mapping says its log and trace files go too (no backup keeps them);
  * Settings: deleting a local account asks (its password is gone with it), a directory
    account (LDAP / OIDC, back at its next sign-in) does not; generating a self-signed
    certificate asks while a certificate is set, and says that it is used at once; the questions are in the page's
    language; app.js asks a submit button's own question (data-confirm on the button),
    else the form's.

  * in every template an hx-confirm is on the element that makes the request (htmx asks
    nothing for one on a form's submit button).

The bulk actions' question is built by app.js (test_ui_layout.py checks it in Chromium);
regenerating / revoking the API token: test_api_token_role.py; a second certificate
generation: test_tls_selfsigned.py.

Run: python3 tests/web/test_confirmations.py
"""
import json
import os
import re
import ssl
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT, Browser, Server, _NoRedirect

from ser2netweb.config import MappingConfig
from ser2netweb.web import selfsigned
from ser2netweb.web.auth import hash_password
from ser2netweb.web.server import make_templates

PW = "confirm-pass-1"
with open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8") as _fh:
    TR = json.load(_fh)


def confirms(markup, button_id):
    m = re.search(r'<button[^>]*\bid="%s"[^>]*>' % re.escape(button_id), markup)
    assert m, f"no button {button_id}"
    q = re.search(r'hx-confirm="([^"]*)"', m.group(0))
    return q and q.group(1)


def test_rows():
    tpl = make_templates().env.get_template("_mappings_body.html")
    maps = [MappingConfig.from_dict({"id": i, "name": f"Map {i}", "enabled": on,
                                     "serial": {"port": f"/dev/{i}"}, "network": {"port": 4000 + n}})
            for n, (i, on) in enumerate((("busy", True), ("idle", True), ("off", False)))]
    out = tpl.render(mappings=maps, can_edit=True,
                     statuses={"busy": {"state": "running", "client_count": 2},
                               "idle": {"state": "running", "client_count": 0}})
    q = confirms(out, "m-busy-run")
    assert q and "Stop “Map busy”" in q and "2 connected clients will" in q and "stays stopped" in q, q
    assert "2 connected clients will" in confirms(out, "m-busy-restart")
    assert confirms(out, "m-idle-run") is None and confirms(out, "m-idle-restart") is None, \
        "no clients: no question"
    assert confirms(out, "m-off-run") is None, "Start never asks"
    # (a delete is live: its files go once it is saved as default, ser2netweb/live.py)
    assert "its log and trace files go once the deletion is saved as default" in confirms(
        out, "m-idle-delete")

    peer = {"name": "peer", "self": False, "source": "auto", "ip": "10.0.0.2", "port": 8080,
            "addr": "10.0.0.2:8080", "online": True, "caps": ["control", "edit"],
            "mappings": [{"id": "p1", "name": "Remote", "enabled": True, "client_count": 1},
                         {"id": "p2", "name": "Quiet", "enabled": True, "client_count": 0},
                         {"id": "p3", "name": "Odd", "enabled": True, "client_count": "lots"}]}
    out = make_templates().env.get_template("_cluster_body.html").render(can_edit=True, nodes=[peer])
    assert "1 connected client will" in confirms(out, "c-10_0_0_2_8080-p1-run")
    assert "1 connected client will" in confirms(out, "c-10_0_0_2_8080-p1-restart")
    assert confirms(out, "c-10_0_0_2_8080-p2-run") is None
    assert confirms(out, "c-10_0_0_2_8080-p3-run") is None, "a peer's odd count is no number"
    # (3.11.0) the CAN buses' list: can.js asks (its own question, or the row's data-question)
    # for Stop, Restart and Delete in the menu, with the clients they disconnect
    from tests.web.test_ui_markup import Page, can_buses, can_statuses
    buses = can_buses()
    out = make_templates().env.get_template("_can_buses_body.html").render(
        request=Page, buses=buses, statuses=can_statuses(buses), can_operate=True, is_admin=True,
        live={"changes": {"b1": "added"}, "removed": []})

    def can_button(button_id):
        m = re.search(r'<button[^>]*\bid="%s"[^>]*>' % re.escape(button_id), out)
        assert m, f"no button {button_id}"
        return dict(re.findall(r'\s([\w-]+)="([^"]*)"', m.group(0)))
    for bid, action, clients in (("cb-b1-run", "stop", "1"), ("cb-b1-restart", "restart", "1"),
                                 ("cb-b1-delete", "delete", "1"), ("cb-b2-run", "start", None)):
        b = can_button(bid)
        assert b.get("data-can-action") == action and b.get("data-clients") == clients, b
    assert "It exists live only: its periodic frames" in can_button("cb-b1-delete")["data-question"]
    assert "it has no default to go back to" in can_button("cb-b1-revert")["data-question"]
    assert "data-question" not in can_button("cb-b2-delete"), "can.js's own question"
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "can.js"), encoding="utf-8").read()
    assert 'b.getAttribute("data-question") || question(action' in js and "window.confirm(q)" in js
    print("rows and peers: Stop / Restart ask only with clients connected; delete names log + traces; "
          "the CAN buses' Stop, Restart and Delete ask through can.js  OK")


def test_questions_on_the_asking_element():
    folder, seen = os.path.join(ROOT, "ser2netweb", "web", "templates"), 0
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
            src = re.sub(r"\{#.*?#\}", "", fh.read(), flags=re.S)
        for m in re.finditer(r"\bhx-confirm=", src):
            tag = src[max(src.rfind("<" + t, 0, m.start()) for t in ("button", "form", "a ")):]
            tag = tag[:tag.index("</")]
            seen += 1
            assert re.search(r"\bhx-(get|post|put|patch|delete)=", tag), (name, tag[:160])
    assert seen > 5, seen
    print(f"{seen} questions in the templates: each on the element that asks the server  OK")


def test_settings():
    users = [{"username": "admin", "password_hash": hash_password(PW), "role": "admin",
              "pwd_version": 1},
             {"username": "local-op", "password_hash": hash_password(PW), "role": "operator",
              "pwd_version": 1, "source": "local"},
             {"username": "dir-user", "password_hash": "", "role": "viewer", "pwd_version": 1,
              "source": "ldap"}]
    with Server({"users": users}) as srv:
        b = Browser(srv.base)
        b.op.addheaders = [("Accept-Language", "tr")]
        b.login("admin", PW)
        page = b.get("/settings")[2]
        gen = re.search(r'<form method="post" action="/settings/tls/generate"[^>]*>', page).group(0)
        assert "data-confirm" not in gen, "no certificate set: nothing to replace"
        # a certificate of its own (a pair that loads: an edit test-loads it; served at once)
        cert, key = os.path.join(srv.data, "ours.pem"), os.path.join(srv.data, "ours.key")
        try:
            selfsigned.generate(cert, key)
        except selfsigned.CertError:
            cert = None
            print("SKIP (part): neither cryptography nor openssl to make a certificate")
        if cert:
            st, _, page = b.post("/settings/tls", {"tls_cert": cert, "tls_key": key})
            assert srv.saved_config()["admin_ui"]["tls_cert"] == cert, \
                page[page.find("banner"):][:200]
            # the UI serves HTTPS now: signed in again there (cookies of their own per scheme)
            b = Browser(srv.base.replace("http://", "https://"))
            b.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(b.jar),
                                               _NoRedirect(), urllib.request.HTTPSHandler(
                                                   context=ssl._create_unverified_context()))
            b.op.addheaders = [("Accept-Language", "tr")]
            b.login("admin", PW)
        st, _, page = b.get("/settings")
        assert st == 200

        def delete_form(user):
            for m in re.finditer(r'<form method="post" action="/settings/users/delete"[^>]*>(.*?)</form>',
                                 page, re.S):
                if f'value="{user}"' in m.group(1):
                    return m.group(0)
            raise AssertionError(f"no delete form for {user}")
        want = TR["Delete the user “%(user)s”? The password goes with it: only restoring a "
                  "configuration backup brings it back."] % {"user": "local-op"}
        assert f'data-confirm="{want}"' in delete_form("local-op"), delete_form("local-op")[:300]
        assert "data-confirm" not in delete_form("dir-user"), "a directory account comes back"
        gen = re.search(r'<form method="post" action="/settings/tls/generate"[^>]*>', page).group(0)
        assert not cert or ("data-confirm=" in gen and "ours.pem" in gen), gen
        assert not cert or ("hemen kullanır" in gen and "yeniden başlat" not in gen), gen
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert 'e.submitter' in js and '(b && b.getAttribute("data-confirm"))' in js
    print("settings: local-account delete and replacing a set certificate ask (in Turkish)  OK")


def main():
    test_rows()
    test_questions_on_the_asking_element()
    test_settings()
    print("\nPASS: confirmations for disruptive actions")


if __name__ == "__main__":
    main()
