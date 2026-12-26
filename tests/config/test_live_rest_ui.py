"""Live and default settings in the REST API, the web UI and the fleet view (issue #175).

ser2netweb/live.py makes a change of a mapping or a CAN bus live (tests/config/test_live_settings.py
checks the layers and the operations); this checks what is built on them:
  * REST API 1.7.0 (feature live-settings): `live_change` on every mapping and CAN bus
    answer and `saved` on an edit's, the formats otherwise as before; GET /live-changes;
    GET .../default (404 for one that exists live only, secrets masked for a viewer
    token); POST .../save-default and .../revert of one mapping or CAN bus, also of one
    deleted live, and POST /live-changes/save-default and /revert of several (a body
    naming them; CAN buses only with an admin token); 404 for an unknown id, 409 naming
    the other mapping for a clash, 412 for a stale If-Match on PATCH; the generic
    /mappings/{mid}/{action} route takes none of them; openapi.json describes them;
  * the web UI: the dashboard's banner, a row's "Live change" / "Added live" badge and its
    Save as default / Back to default (with a confirm), a mapping deleted live in a greyed
    row of its own; the mapping form's Apply / Apply and save as default and its
    differences from the default (secrets not shown) with Back to default; the CAN buses'
    list, form and bus page alike (the adapter settings set live are a live change of the
    bus); every role gets only its buttons; Turkish texts;
  * the fleet view: a peer's live changes (its "live_changes", each mapping's
    "live_change") as badges, deleted rows and buttons for a peer with the cap
    live-settings, through /api/cluster/live-peer; a peer without the cap (3.3 and older)
    gets none of it, and live-peer refuses it.
No sockets: the app runs in this process (tests/_asgi.py), the peers are stand-ins; the
two-node path with signed requests is in tests/cluster/test_cluster.py.

Run: python3 tests/config/test_live_rest_ui.py
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb import live
from ser2netweb.web.api import API_VERSION, openapi_spec
from ser2netweb.web.auth import hash_password, hash_token

PW = "live-rest-ui-pass-1"
CSRF = "live-rest-ui-csrf"
VIEW_T, OP_T, ADMIN_T = "s2n_live-view", "s2n_live-op", "s2n_live-admin"
A, B, C, BUS = "a00000000001", "b00000000001", "c00000000001", "d00000000001"
PEER = {"ip": "10.0.0.9", "port": 8080, "scheme": "http"}


def token(tid: str, name: str, raw: str, role: str) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def mapping(mid: str, name: str, port: int, **extra) -> dict:
    return {"id": mid, "name": name, "enabled": False, "serial": {"port": f"/dev/s2n-{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": port}, **extra}


def config(**extra) -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    return {"users": users,
            "api_tokens": [token("00000000000000e1", "monitor", VIEW_T, "viewer"),
                           token("00000000000000e2", "robot", OP_T, "operator"),
                           token("00000000000000e3", "root", ADMIN_T, "admin")],
            "mappings": [mapping(A, "alpha", 45101,
                                 mqtt={"host": "broker", "password": "broker-secret",
                                       "client_key_password": "client-key-secret"}),
                         mapping(B, "beta", 45102)],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "s2n-live-ui"},
                           "bus": {"bitrate": 125000, "listen_only": True},
                           "mqtt": {"host": "broker", "password": "bus-secret",
                                    "client_key_password": "bus-key-secret"}}],
            **extra}


class Client:
    """REST calls with one token, or the web UI's with one session."""

    def __init__(self, a: App, token: str = "", user: str = "", lang: str = "en") -> None:
        self.a = a
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}",
                            "X-CSRF-Token": CSRF, "HX-Request": "true",
                            "Accept-Language": lang}

    def call(self, method: str, path: str, body=None, fields=None, headers=None):
        """(status, JSON or text, response headers)"""
        st, h, text = self.a.call(method, path, json_body=body, fields=fields,
                                  headers={**self.headers, **(headers or {})})
        try:
            return st, json.loads(text), h
        except ValueError:
            return st, text, h


def on_disk(a: App) -> dict:
    with open(a.state.store.path, encoding="utf-8") as fh:
        return json.load(fh)


def audit(a: App) -> str:
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def notice(h) -> tuple[str, str]:
    d = json.loads(urllib.parse.unquote(header(h, "X-Notice") or "null"))
    return d and (d["kind"], d["text"])


def start(a: App) -> None:
    """config.json: the defaults (as at a start)."""
    a.loop.run_until_complete(a.state.write_config())


# ---------------------------------------------------------------- REST API
def test_rest() -> None:
    with App(config()) as a:
        start(a)
        view, op, admin = Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T)
        st, info, _h = view.call("GET", "/api/v1/info")
        assert st == 200 and info["api"] == API_VERSION == "1.13.0" and \
            "live-settings" in info["features"], info
        st, out, _h = view.call("GET", "/api/v1/live-changes")
        assert st == 200 and out == {"count": 0, "mappings": [], "can_buses": []}, out
        st, out, _h = view.call("GET", "/api/v1/mappings")
        assert st == 200 and [m["live_change"] for m in out["mappings"]] == [None, None], out

        # a PATCH is live: the answer says so, config.json keeps the default
        st, got, h = op.call("GET", f"/api/v1/mappings/{A}")
        etag = header(h, "etag")
        st, out, h = op.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha2"},
                             headers={"If-Match": '"stale"'})
        assert st == 412 and out["error"] == "precondition_failed", (st, out)
        st, out, h = op.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha2"},
                             headers={"If-Match": etag})
        assert st == 200 and out["live_change"] == "changed" and out["saved"] is False \
            and out["changed"] is True and "warnings" not in out, out
        assert on_disk(a)["mappings"][0]["name"] == "alpha", "a PATCH writes nothing"
        st, out, _h = op.call("PATCH", f"/api/v1/mappings/{A}", {"notes": 1},
                              headers={"If-Match": "*"})
        assert st == 200, out
        # a GET -> PUT round trip sends live_change back: no warning about it
        st, got, h = op.call("GET", f"/api/v1/mappings/{A}")
        st, out, _h = op.call("PUT", f"/api/v1/mappings/{A}", got)
        assert st == 200 and "warnings" not in out and out["saved"] is False, out
        print("REST: live_change on every mapping, saved false on an edit; PATCH takes "
              "If-Match (412 when stale); a GET -> PUT round trip warns of nothing  OK")

        # the default: what config.json has; its secrets masked for a viewer token
        a.state.saved.get_mapping(A).network.tls_key_password = "tls-key-secret"
        st, out, _h = view.call("GET", f"/api/v1/mappings/{A}/default")
        assert st == 200 and out["name"] == "alpha" and out["live_change"] == "changed" \
            and out["mqtt"]["password"] == out["mqtt"]["client_key_password"] == \
            out["network"]["tls_key_password"] == "********" and "status" not in out, out
        assert not {"broker-secret", "client-key-secret", "tls-key-secret"} & set(
            json.dumps(out).split('"')), out
        st, out, _h = op.call("GET", f"/api/v1/mappings/{A}/default")
        assert out["mqtt"]["password"] == "broker-secret" and out["mqtt"][
            "client_key_password"] == "client-key-secret" and out["network"][
            "tls_key_password"] == "tls-key-secret", out
        st, made, _h = op.call("POST", "/api/v1/mappings", mapping("x", "gamma", 45103))
        assert st == 201 and made["live_change"] == "added" and made["saved"] is False, made
        assert view.call("GET", f"/api/v1/mappings/{made['id']}/default")[0] == 404
        st, out, _h = op.call("DELETE", f"/api/v1/mappings/{B}")
        assert st == 200 and out == {"deleted": B, "saved": False, "live_change": "removed"}, out
        st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/stop")
        assert st == 200 and out["saved"] is False and out["live_change"] == "changed", out
        st, out, _h = view.call("GET", "/api/v1/live-changes")
        assert st == 200 and out["count"] == 3 and out["mappings"] == [
            {"id": A, "name": "alpha2", "change": "changed"},
            {"id": made["id"], "name": "gamma", "change": "added"},
            {"id": B, "name": "beta", "change": "removed"}], out
        print("REST: GET /live-changes (changed, added, removed with their names), "
              "GET .../default (404 live only, masked for a viewer)  OK")

        # save-default / revert of one mapping; not swallowed by .../{action}
        for path in (f"/api/v1/mappings/{A}/save-default", "/api/v1/live-changes/revert"):
            st, out, _h = view.call("POST", path)
            assert st == 403, (path, st, out)
        st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/save-default")
        assert st == 200 and out == {"id": A, "name": "alpha2", "change": "changed",
                                     "saved": True, "live_change": None}, out
        assert on_disk(a)["mappings"][0]["name"] == "alpha2"
        assert "\tapi_mapping_save_default\talpha2 (changed)\tapi-token:robot\n" in audit(a)
        st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/save-default")
        assert st == 200 and out["change"] is None and out["saved"] is False, out
        st, out, _h = op.call("POST", f"/api/v1/mappings/{B}/revert")
        assert st == 200 and out["change"] == "removed" and out["live_change"] is None, out
        assert op.call("GET", f"/api/v1/mappings/{B}")[0] == 200, "back after a revert"
        for path in ("/api/v1/mappings/nosuchmap0001/save-default",
                     "/api/v1/mappings/nosuchmap0001/revert", "/api/v1/mappings/../revert",
                     "/api/v1/mappings/nosuchmap0001/default"):
            st, out, _h = op.call("GET" if path.endswith("default") and "save" not in path
                                  else "POST", path)
            assert st == 404, (path, st, out)
        st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/bogus")
        assert st == 400 and out == {"error": "unknown_action"}, out
        print("REST: POST .../save-default, .../revert of one mapping (also one deleted "
              "live); 404 for an unknown id; .../{action} keeps its own  OK")

        # a clash names the other mapping: 409; both at once are saved
        st, out, _h = op.call("PATCH", f"/api/v1/mappings/{B}", {"network": {"port": 45104}})
        st, out, _h = op.call("PATCH", f"/api/v1/mappings/{A}", {"network": {"port": 45102}})
        assert st == 200, out
        st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/save-default")
        assert st == 409 and out["error"] == "conflict" and "mapping 'beta'" in out["detail"], out
        st, out, _h = op.call("POST", "/api/v1/live-changes/save-default",
                              {"mappings": [A, B]})
        assert st == 200 and out["saved"] and out["count"] == 2 and \
            {m["id"] for m in out["mappings"]} == {A, B}, out
        for bad in ({"mappings": "a"}, {"can_buses": [1]}, [A], {"mapping": [A]},
                    {"mappings": [A], "buses": None}):
            st, out, _h = op.call("POST", "/api/v1/live-changes/save-default", bad)
            assert st == 400, (bad, st, out)
        st, out, _h = op.call("POST", "/api/v1/live-changes/save-default", {"mappings": ["nope"]})
        assert st == 404, out
        print("REST: a clash with another default is a 409 naming it; several at once are "
              "saved together; a bad body 400, an unknown id 404  OK")

        # CAN buses: an admin token's; the bus's answers say how it differs too
        st, out, _h = admin.call("PATCH", f"/api/v1/can/buses/{BUS}", {"notes": "x"})
        assert st == 200 and out["live_change"] == "changed" and out["saved"] is False, out
        for who in (view, admin):   # (a bus's secrets: in no answer)
            st, out, _h = who.call("GET", f"/api/v1/can/buses/{BUS}/default")
            assert st == 200 and out["notes"] == "" and out["live_change"] == "changed" \
                and out["mqtt"]["password"] == out["mqtt"]["client_key_password"] == \
                "********", out
        st, out, _h = op.call("POST", f"/api/v1/can/buses/{BUS}/save-default")
        assert st == 403, out
        st, out, _h = op.call("POST", "/api/v1/live-changes/save-default")
        assert st == 403 and "admin token" in out["detail"], out
        # an operator token's call takes no CAN bus, also not one whose live change comes
        # about while it waits for the configuration lock (here: hidden from its check)
        real, seen = live.live_changes, []

        def bus_change_after_the_check(state):
            out = real(state)
            if not seen:
                seen.append(1)
                out.can_buses.clear()
            return out
        for path in ("/api/v1/live-changes/save-default", "/api/v1/live-changes/revert"):
            seen.clear()
            live.live_changes = bus_change_after_the_check
            try:
                st, out, _h = op.call("POST", path)
            finally:
                live.live_changes = real
            assert st == 200 and out["can_buses"] == [] and seen, (path, out)
            assert live.can_bus_change(a.state, BUS) == "changed", path
        assert on_disk(a)["can_buses"][0]["notes"] == ""
        st, out, _h = op.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha3"})
        st, out, _h = op.call("POST", "/api/v1/live-changes/save-default", {"mappings": None})
        assert st == 200 and out["count"] == 1 and out["live_changes"] == 1, out
        st, out, _h = op.call("POST", "/api/v1/live-changes/revert", {"can_buses": [BUS]})
        assert st == 403, out
        st, out, _h = admin.call("POST", f"/api/v1/can/buses/{BUS}/revert")
        assert st == 200 and out["change"] == "changed" and out["live_change"] is None, out
        assert admin.call("POST", "/api/v1/can/buses/nosuchbus0001/revert")[0] == 404
        st, out, _h = admin.call("DELETE", f"/api/v1/can/buses/{BUS}")
        assert st == 200 and out["live_change"] == "removed", out
        for path in ("/api/v1/live-changes/save-default", "/api/v1/live-changes/revert"):
            st, out, _h = op.call("POST", path)   # (a bus deleted live is one too)
            assert st == 403 and live.can_bus_change(a.state, BUS) == "removed", (path, out)
        st, out, _h = op.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha4"})
        st, out, _h = admin.call("POST", "/api/v1/live-changes/save-default")
        assert st == 200 and out["count"] == 2 and "can_buses" not in on_disk(a), out
        assert "\tapi_live_save_all\t2: " in audit(a), audit(a)[-600:]
        st, out, _h = admin.call("POST", "/api/v1/live-changes/revert")
        assert st == 200 and out["count"] == 0, out
        print("REST: CAN buses' save-default / revert (admin tokens), GET .../default "
              "(secrets masked); several with CAN buses in them need an admin token (403), "
              "and an operator token's takes none, also one changed meanwhile  OK")

    spec = json.loads(json.dumps(openapi_spec(None)))
    paths = spec["paths"]
    for path, method in (("/live-changes", "get"), ("/live-changes/save-default", "post"),
                         ("/live-changes/revert", "post"), ("/mappings/{mid}/default", "get"),
                         ("/mappings/{mid}/save-default", "post"),
                         ("/mappings/{mid}/revert", "post"),
                         ("/can/buses/{bid}/default", "get"),
                         ("/can/buses/{bid}/save-default", "post"),
                         ("/can/buses/{bid}/revert", "post")):
        assert method in paths[path], (path, method)
    assert "409" in paths["/mappings/{mid}/save-default"]["post"]["responses"]
    assert "412" in paths["/mappings/{mid}"]["patch"]["responses"]
    schemas = spec["components"]["schemas"]
    assert {"live_change", "saved"} <= set(schemas["Mapping"]["properties"])
    assert {"live_change", "saved"} <= set(schemas["CanBus"]["properties"])
    assert {"LiveChanges", "LiveResult", "LiveOutcome", "LiveIds"} <= set(schemas)
    assert spec["info"]["version"] == "1.13.0"
    print("openapi.json: the live settings' calls, their schemas, If-Match on PATCH  OK")


# ---------------------------------------------------------------- web UI
def ids(page: str) -> set[str]:
    return set(re.findall(r'\sid="([^"]+)"', page))


def test_dashboard() -> None:
    with App(config()) as a:
        start(a)
        admin, op, view = Client(a, user="admin"), Client(a, user="op"), Client(a, user="view")
        st, page, _h = op.call("GET", "/api/status")
        assert st == 200 and "live-banner" not in page and "tag-live" not in page
        st, page, _h = op.call("GET", f"/api/mappings/{A}/form")
        assert 'class="btn primary" type="submit">Apply</button>' in page and \
            'name="save_default" value="1"' in page and "live-box" not in page, page[-3000:]
        st, page, _h = op.call("GET", "/api/mappings/form")
        assert "Create mapping</button>" in page and "Create and save as default" in page

        # Apply: live; "Apply and save as default": config.json too
        form = {"id": A, "name": "alpha-live", "kind": "net", "serial_port": f"/dev/s2n-{A}",
                "serial_baudrate": "9600", "network_mode": "server", "network_protocol": "raw",
                "network_bind_ip": "127.0.0.1", "network_port": "45101",
                "mqtt_host": "broker", "mqtt_password_write_only": "1", "mqtt_password": "new-pw"}
        st, _page, h = op.call("POST", "/api/mappings/save", fields=form)
        assert st == 200 and notice(h) == ("ok", "“alpha-live” applied."), notice(h)
        assert on_disk(a)["mappings"][0]["name"] == "alpha"
        assert "\tmapping_save\talpha-live (live)\top\n" in audit(a)
        st, _out, _h = op.call("DELETE", f"/api/mappings/{B}")
        st, _out, _h = op.call("POST", f"/api/mappings/{A}/duplicate")

        st, page, _h = op.call("GET", "/api/status")
        copy_id = next(m.id for m in a.state.config.mappings if m.id not in (A, B))
        assert ("3 live changes of the mappings are not saved as default: they are lost when "
                "ser2netweb restarts.") in page, page[:2000]
        assert {f"m-{A}-live", f"m-{A}-save-default", f"m-{A}-revert", f"m-{copy_id}-live",
                f"m-{B}-save-default", f"m-{B}-revert", "live-save-all",
                "live-revert-all"} <= ids(page), ids(page)
        assert ">Live change</span>" in page and ">Added live</span>" in page and \
            ">Deleted live</span>" in page
        removed = page[page.index('<tbody class="live-removed-rows">'):]
        assert f'data-removed-mid="{B}"' in removed and "data-mid=" not in removed, \
            "a deleted row is no row of the search, the filter or the selection"
        assert "Put “alpha-live” back to its default? Its live settings are discarded." in \
            html.unescape(page)
        assert "It exists live only: it has no default to go back to." in html.unescape(page)
        assert "Delete mapping “alpha-live (copy)”? It exists live only: its log and trace " \
            "files are deleted too" in html.unescape(page), "a mapping added live goes at once"
        from tests.web.test_ui_markup import check_table_contract
        table = page[page.index('<div class="table-scroll">'):]
        check_table_contract(table, "the mappings with live changes")
        st, page_v, _h = view.call("GET", "/api/status")
        assert "live-banner" in page_v and ">Live change</span>" in page_v and not \
            {"live-save-all", f"m-{A}-save-default", f"m-{B}-revert"} & ids(page_v), \
            "a viewer sees the live changes, without their buttons"
        print("dashboard: the banner with the count, a row's badge and its Save as default "
              "/ Back to default (confirmed), a mapping deleted live in a row of its own; "
              "a viewer gets no buttons  OK")

        # the form: its differences from the default, the secret only as changed
        st, page, _h = op.call("GET", f"/api/mappings/{A}/form")
        text = html.unescape(page).replace("<wbr>", "")
        assert f'id="live-box-{A}"' in page and "Differences from the default" in text
        assert '<td class="mono">name</td><td class="mono">"alpha"</td><td class="mono">' \
            '"alpha-live"</td>' in text, text[text.index("live-box"):][:1500]
        assert "mqtt.password" in text and "new-pw" not in page and "broker-secret" not in page
        assert f'hx-post="/api/mappings/{A}/revert"' in page
        print("mapping form: Apply / Apply and save as default; the differences from the "
              "default (secrets not shown), Back to default  OK")

        # Back to default of the row, and of all; the deletion saved as default
        st, _out, h = op.call("POST", f"/api/mappings/{A}/revert")
        assert st == 200 and notice(h) == ("ok", "“alpha-live” is back to default."), notice(h)
        assert a.state.config.get_mapping(A).name == "alpha"
        st, _out, h = op.call("POST", f"/api/mappings/{B}/save-default")
        assert notice(h) == ("ok", "“beta” deleted as default too."), notice(h)
        assert [m["id"] for m in on_disk(a)["mappings"]] == [A]
        st, _out, h = view.call("POST", f"/api/mappings/{A}/save-default")
        assert st == 403
        for path in ("/api/mappings/nosuchmap0001/save-default",
                     "/api/mappings/nosuchmap0001/revert"):
            st, out, _h = op.call("POST", path)
            assert st == 404 and "no longer exists" in out, (path, st, out)
        st, _out, h = op.call("POST", "/api/live/revert", fields={"kind": "mappings"})
        assert st == 200 and notice(h) == ("ok", "1 live change put back to default."), notice(h)
        assert a.state.config.get_mapping(copy_id) is None
        st, _out, h = op.call("POST", "/api/live/revert", fields={"kind": "mappings"})
        assert notice(h) == ("ok", "There are no live changes."), notice(h)
        st, out, _h = op.call("POST", "/api/live/save-default", fields={"kind": "can_buses"})
        assert st == 403 and "requires the admin role" in out, out
        st, out, _h = op.call("POST", "/api/live/save-default", fields={"kind": "other"})
        assert st == 400

        # Apply and save as default: both; refused, it stays live and the notice says why
        st, _page, h = op.call("POST", "/api/mappings/save",
                               fields={**form, "name": "alpha-saved", "save_default": "1"})
        assert notice(h) == ("ok", "“alpha-saved” applied and saved as default."), notice(h)
        assert on_disk(a)["mappings"][0]["name"] == "alpha-saved"
        rest = Client(a, OP_T)   # delta: saved on 45105, live on 45106
        st, made, _h = rest.call("POST", "/api/v1/mappings", mapping("x", "delta", 45105))
        assert rest.call("POST", f"/api/v1/mappings/{made['id']}/save-default")[0] == 200
        st, _out, _h = rest.call("PATCH", f"/api/v1/mappings/{made['id']}",
                                 {"network": {"port": 45106}})
        st, _page, h = op.call("POST", "/api/mappings/save", fields={
            **form, "network_port": "45105", "save_default": "1"})
        kind, text = notice(h)
        assert kind == "warn" and text.startswith("“alpha-live” applied. It was applied live, "
                                                  "but not saved as default: ") \
            and "mapping 'delta'" in text, (kind, text)
        assert a.state.config.get_mapping(A).network.port == 45105
        assert on_disk(a)["mappings"][0]["network"]["port"] == 45101
        print("mapping form: Apply and save as default saves it; a clash keeps it live, and "
              "the notice says why; the rows' and the banner's buttons  OK")

        # in Turkish
        tr = Client(a, user="op", lang="tr")
        st, page, _h = tr.call("GET", "/api/status")
        assert "Canlı değişiklik" in page and "Varsayılan olarak kaydet" in page and \
            "Varsayılana dön" in page and "Tümünü varsayılan olarak kaydet" in page, page[:3000]
        st, page, _h = tr.call("GET", f"/api/mappings/{A}/form")
        assert "Uygula ve varsayılan olarak kaydet" in page and "Varsayılandan farklar" in page
        _ = admin
        print("dashboard and form in Turkish: canlı / varsayılan  OK")


def test_can_pages() -> None:
    with App(config()) as a:
        start(a)
        admin, op, view = Client(a, user="admin"), Client(a, user="op"), Client(a, user="view")
        st, page, _h = admin.call("GET", f"/can/{BUS}/edit")
        assert st == 200 and 'id="can-form-save">Apply</button>' in page and \
            'id="can-form-save-default" data-save-default' in page and "live-box" not in page
        st, page, _h = admin.call("GET", "/can/new")
        assert "Create CAN bus</button>" in page and "Create and save as default" in page
        st, out, _h = admin.call("PATCH", f"/api/can/buses/{BUS}",
                                 {"bus": {"bitrate": 250000}, "mqtt": {"password": "bus-pw"}})
        assert st == 200 and out["live_change"] == "changed", out

        st, page, _h = admin.call("GET", "/api/can/table")
        assert st == 200 and ("1 live change of the CAN buses is not saved as default: it is "
                              "lost when ser2netweb restarts.") in page, page[:1500]
        assert {f"cb-{BUS}-live", f"cb-{BUS}-save-default", f"cb-{BUS}-revert",
                "live-save-all", "live-revert-all"} <= ids(page), ids(page)
        assert re.search(rf'role="menuitem" [^>]*id="cb-{BUS}-revert"', page), \
            "(3.11.0) in the row's More menu"
        from tests.web.test_ui_markup import check_table_contract
        check_table_contract(page[page.index('<div class="table-scroll">'):], "CAN buses")
        for who in (op, view):
            st, page, _h = who.call("GET", "/api/can/table")
            assert f"cb-{BUS}-live" in ids(page) and not {
                f"cb-{BUS}-save-default", "live-save-all"} & ids(page), \
                "saved as default or put back by admins only, as the buses' edits"
        for path in (f"/can/{BUS}", f"/api/can/buses/{BUS}/header", f"/can/{BUS}/edit"):
            st, page, _h = admin.call("GET", path)
            text = html.unescape(page).replace("<wbr>", "")
            assert st == 200 and f'id="live-box-{BUS}"' in page and "bus.bitrate" in text \
                and "125000" in text and "250000" in text and "bus-pw" not in page, path
            assert f'data-can-action="save-default" data-bid="{BUS}"' in page, path
        st, page, _h = view.call("GET", f"/api/can/buses/{BUS}/header")
        assert f'id="live-box-{BUS}"' in page and "data-can-action" not in page
        assert not {"bus-pw", "bus-secret", "bus-key-secret"} & set(re.split(r'[\s<>"]', page)) \
            and "mqtt.password" in html.unescape(page).replace("<wbr>", ""), \
            "a secret's change is named, never shown"
        # the dashboard points at them
        st, page, _h = op.call("GET", "/api/status")
        assert 'id="live-banner-can"' in page and "CAN buses: 1 live change not saved as " \
            "default" in page and "live-save-all" not in ids(page), page[:1500]

        st, out, _h = op.call("POST", f"/api/can/buses/{BUS}/save-default")
        assert st == 403
        st, out, _h = admin.call("POST", f"/api/can/buses/{BUS}/save-default")
        assert st == 200 and out["saved"] and out["live_change"] is None, out
        assert on_disk(a)["can_buses"][0]["bus"]["bitrate"] == 250000
        assert "\tcan_bus_save_default\tlab (changed)\tadmin\n" in audit(a)
        st, out, _h = admin.call("DELETE", f"/api/can/buses/{BUS}")
        st, page, _h = admin.call("GET", "/api/can/table")
        assert f'data-removed-bid="{BUS}"' in page and f"cb-{BUS}-revert" in ids(page)
        st, _out, h = admin.call("POST", "/api/live/revert", fields={"kind": "can_buses"})
        assert st == 200 and notice(h) == ("ok", "1 live change put back to default.")
        assert a.state.config.get_can_bus(BUS) is not None
        st, out, _h = admin.call("GET", "/api/can/buses/nosuchbus0001/default")
        assert st == 404
        print("CAN: the buses' list (badge, a bus deleted live, the banner; the buttons for "
              "admins), the form's Apply / Apply and save as default, the bus page's and "
              "the form's differences from the default; save-default and revert  OK")


# ---------------------------------------------------------------- the fleet view
class FakePeers:
    """state.cluster for the fleet view: peers whose /api/cluster/local answers are
    `payloads` (by address); what is posted to them is kept in `posted`."""

    def __init__(self, cluster, payloads: dict) -> None:
        self.payloads, self.posted = payloads, []
        self.data: dict | None = None   # (its mapping-data answer)
        self.targets = [{"ip": ip, "port": 8080, "scheme": "http", "source": "manual"}
                        for ip in payloads]
        cluster.all_targets = lambda: list(self.targets)
        cluster.fetch_peer = self.fetch_peer
        cluster.post_peer = self.post_peer
        cluster.get_peer = self.get_peer
        cluster.find_target = lambda host, port: next(
            (dict(t) for t in self.targets if t["ip"] == host and t["port"] == port), None)
        cluster.peer_state = lambda t: {"auth": "v2", "problem": "", "previous_key": False}
        cluster.forget = lambda t=None: None

    async def fetch_peer(self, target, timeout=2.5):
        return self.payloads[target["ip"]]

    async def get_peer(self, target, path, query=None, timeout=3.0, *, signed=False):
        if path == "/api/cluster/mapping-data":
            return self.data
        return self.payloads[target["ip"]]

    async def post_peer(self, target, path, fields, timeout=6.0, actor="", *, signed=False,
                        late=False):
        self.posted.append((target["ip"], path, dict(fields), actor))
        return {"ok": True, "name": "remote-a", "change": "changed", "saved": True,
                "failed": []}


def payload(caps: list[str], live: bool) -> dict:
    rows = [{"id": "r1", "name": "remote-a", "enabled": True, "kind": "server/raw",
             "endpoint": "0.0.0.0:4001", "serial": "/dev/ttyS0", "state": "running",
             "client_count": 0, "bytes_in": 0, "bytes_out": 0}]
    out = {"id": "peer" + "0" * 12, "name": "peer", "ip": "10.0.0.9", "port": 8080,
           "scheme": "http", "version": "3.4.0" if live else "3.3.1", "caps": caps,
           "uptime_s": 60, "mapping_count": 1, "running_count": 1, "mappings": rows}
    if live:
        rows[0]["live_change"] = "changed"
        out["live_changes"] = {"count": 2, "mappings": [
            {"id": "r1", "name": "remote-a", "change": "changed"},
            {"id": "r2", "name": "remote-<b>", "change": "removed"}], "can_buses": []}
    return out


def peer_data(caps: list[str]) -> dict:
    """A peer's /api/cluster/mapping-data answer for its mapping r1 (live: renamed)."""
    mapping = {"id": "r1", "name": "remote-a", "serial": {"port": "/dev/ttyS0"},
               "network": {"bind_ip": "127.0.0.1", "port": 4001}}
    out = {"mapping": mapping, "ports": [], "ips": [], "version": "3.3.1", "caps": caps,
           "rev": "r3v"}
    if "live-settings" in caps:
        out.update(version="3.4.0", live_change="changed",
                   default=dict(mapping, name="remote-old"))
    return out


def test_fleet_view() -> None:
    from ser2netweb.web.routes.cluster import CAPS, node_live, peer_caps

    assert "live-settings" in CAPS
    assert node_live(None) == node_live({}) == node_live({"live_changes": "x"}) == \
        {"count": 0, "removed": []}
    assert node_live({"live_changes": {"count": True, "mappings": [
        {"id": 5, "change": "removed"}, {"id": "r2", "change": "removed"}, "x"]}}) == \
        {"count": 0, "removed": [{"id": "r2", "name": "r2"}]}
    assert "live-settings" not in peer_caps({"version": "3.3.1", "caps": ["control", "edit"]})
    print("cluster: the cap live-settings; a peer's live changes read defensively (an older "
          "node: none)  OK")

    cfg = config(cluster={"enabled": True, "key": "live-ui-cluster-key-1",
                          "discovery": False})
    with App(cfg) as a:
        start(a)
        op = Client(a, user="op")
        st, _out, _h = Client(a, OP_T).call("PATCH", f"/api/v1/mappings/{A}", {"name": "x"})
        st, _out, _h = Client(a, ADMIN_T).call("PATCH", f"/api/v1/can/buses/{BUS}",
                                               {"notes": "n"})
        new = FakePeers(a.state.cluster, {"10.0.0.9": payload(["control", "edit",
                                                               "live-settings"], True)})
        st, panel, _h = op.call("GET", "/api/cluster/status")
        assert st == 200, panel
        text = html.unescape(panel)
        peer_at = panel.index('<span class="peer mono">10.0.0.9:8080</span>')
        own = panel[panel.index('<table class="grid list cluster stackable'):peer_at]
        assert ">Live change</span>" in own and "2 live changes" in own, \
            "this node's own rows: the badge (no buttons: they are on the dashboard)"
        rid = "c-10_0_0_9_8080-r1"
        assert {f"{rid}-live", f"{rid}-save-default", f"{rid}-revert",
                "c-10_0_0_9_8080-r2-save-default", "c-10_0_0_9_8080-r2-revert"} <= ids(panel)
        # (3.11.0) in the row's More menu; a mapping deleted live has them on its row
        assert re.search(rf'role="menuitem" [^>]*id="{rid}-save-default"', panel) and \
            re.search(r'<button class="btn sm danger" id="c-10_0_0_9_8080-r2-save-default"', panel)
        assert "remote-&lt;b&gt;" in panel and "remote-<b>" not in panel, "escaped"
        assert "Put “remote-a” on 10.0.0.9:8080 back to its default?" in text
        from tests.web.test_ui_markup import check_table_contract
        tables = panel[panel.index('<div class="table-scroll">', panel.index("cluster-nodes")):]
        check_table_contract(tables, "the fleet view with live changes")
        st, _out, h = op.call("POST", "/api/cluster/live-peer", fields={
            "host": "10.0.0.9", "port": "8080", "mid": "r1", "action": "save-default"})
        assert st == 200 and notice(h) == ("ok", "“remote-a” saved as default on "
                                                 "10.0.0.9:8080."), notice(h)
        assert new.posted == [("10.0.0.9", "/api/cluster/mapping-save-default",
                               {"mapping_id": "r1"}, "op")], new.posted
        assert "\tcluster_live_save_default\t10.0.0.9:8080/remote-a\top\n" in audit(a)
        for fields, code in (({"host": "10.0.0.9", "port": "8080", "mid": "r1",
                               "action": "bogus"}, 400),
                             ({"host": "10.9.9.9", "port": "8080", "mid": "r1",
                               "action": "revert"}, 403)):
            assert op.call("POST", "/api/cluster/live-peer", fields=fields)[0] == code, fields
        assert Client(a, user="view").call("POST", "/api/cluster/live-peer", fields={
            "host": "10.0.0.9", "port": "8080", "mid": "r1", "action": "revert"})[0] == 403
        print("fleet view: a peer's badge, its mappings deleted live, the buttons through "
              "live-peer (signed mapping-save-default on the peer), audited  OK")

        # the peer's edit form: Apply and save as default, its differences from the default
        # and its own Back to default (through live-peer, with only host, port, mid, action)
        new.data = peer_data(["control", "edit", "live-settings"])
        new.posted.clear()
        st, page, _h = op.call("GET", "/api/cluster/peer-form?host=10.0.0.9&port=8080&mid=r1")
        text = html.unescape(page).replace("<wbr>", "")
        assert st == 200 and 'name="save_default" value="1"' in page and \
            "Differences from the default" in text and '"remote-old"' in text, page[:3000]
        box = text[text.index('id="live-box-r1"'):]
        assert 'hx-post="/api/cluster/live-peer" hx-params="host,port,mid,action"' in box \
            and '"action": "revert"' in box and '"mid": "r1"' in box \
            and 'hx-target="#form-panel"' in box
        st, body, h = op.call("POST", "/api/cluster/live-peer", fields={
            "host": "10.0.0.9", "port": "8080", "mid": "r1", "action": "revert"})
        assert st == 200 and body == "" and notice(h)[1] == "“remote-a” is back to default on " \
            "10.0.0.9:8080.", (st, body, notice(h))
        assert new.posted == [("10.0.0.9", "/api/cluster/mapping-revert", {"mapping_id": "r1"},
                               "op")], new.posted
        # a peer that does not answer: unreachable, not "an older version"
        new.payloads["10.0.0.9"] = None
        st, out, _h = op.call("POST", "/api/cluster/live-peer", fields={
            "host": "10.0.0.9", "port": "8080", "mid": "r1", "action": "revert"})
        assert st == 502 and "unreachable" in out and len(new.posted) == 1, (st, out)
        print("fleet view: a peer's edit form has Apply and save as default, the differences "
              "from the default and its own Back to default; a peer that does not answer is "
              "unreachable (502)  OK")

        # an older peer (3.3): as before - no badge, no buttons; live-peer refuses it
        old = FakePeers(a.state.cluster, {"10.0.0.9": payload(["control", "edit"], False)})
        st, panel, _h = op.call("GET", "/api/cluster/status")
        peer_part = panel[panel.index('<span class="peer mono">10.0.0.9:8080</span>'):]
        assert st == 200 and "tag-live" not in peer_part and "save-default" not in peer_part \
            and "c-10_0_0_9_8080-r1-run" in ids(panel), peer_part[:2000]
        st, out, _h = op.call("POST", "/api/cluster/live-peer", fields={
            "host": "10.0.0.9", "port": "8080", "mid": "r1", "action": "revert"})
        assert st == 409 and "without live and default settings" in out and not old.posted
        old.data = peer_data(["control", "edit"])
        st, page, _h = op.call("GET", "/api/cluster/peer-form?host=10.0.0.9&port=8080&mid=r1")
        assert st == 200 and 'name="save_default"' not in page and "live-box" not in page, \
            "a 3.3 peer's form: one button, no differences (it has no defaults)"
        print("fleet view: a peer without the cap (3.3 and older) as before; live-peer "
              "refuses it  OK")


def main() -> None:
    test_rest()
    test_dashboard()
    test_can_pages()
    test_fleet_view()
    print("\nPASS: live and default settings in the REST API, the web UI and the fleet view")


if __name__ == "__main__":
    main()
