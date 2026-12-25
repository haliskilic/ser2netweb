"""Line events with the acting user, and the history lines of the mappings on an AppState
(issue #191: the capture points of the web UI, the REST API and the cluster calls; the
supervisor's wiring).

Checked, on the web app in this process (tests/_asgi.py) with the history running:
  * start / stop / restart from the web UI are LINE_EVENTs by the signed-in user; a change,
    a save as default, a revert and a timed capture's begin and end from the REST API are
    by its token (api-token:<name>); a cluster peer's call by "ali (via nodeA)";
  * a mapping created through the REST API has its line open at once, with live-change
    added by the token first; a runner replaced (restart) keeps the same line and store;
  * the web console is a session of kind console (user, role, address, may_write), closed
    when the socket ends;
  * a mapping deleted (live) records live-change removed and keeps its history: the folder
    stays, manifest.json says deleted=true and keeps its label, the lines list it deleted;
    a renamed mapping's manifest takes the new name;
  * history.capture: record_event / mapping_event / Session for other features, peer_user,
    RepeatGate;
  * a REST call with the token of api_token_hash behind a public URL's path is recorded as
    api-token (auth token); a CAN bus's save-default by a token is recorded with its auth;
  * a change-history restore of a mapping or a CAN bus is a live-change by who restored it.

Run: python3 tests/history/test_history_events.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._server import free_port

from tests._formsubmit import browser_post

from starlette.requests import Request

from ser2netweb import reload
from ser2netweb.history import capture
from ser2netweb.history import records as R
from ser2netweb.history.manager import mapping_key
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.segment import read_manifest
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes import ops
from ser2netweb.web.routes.common import acting_user

PW = "hist-events-pass-1"
CSRF = "hist-events-csrf"
OP_T = "s2n_hist-op"
ADMIN_T = "s2n_hist-admin"
A = "a00000000001"
BUS = "b00000000009"


def config() -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    return {"users": users,
            "api_tokens": [{"id": "00000000000000e2", "name": "robot", "sha256": hash_token(OP_T),
                            "role": "operator", "created": time.time(), "expires": 0},
                           {"id": "00000000000000e3", "name": "root",
                            "sha256": hash_token(ADMIN_T), "role": "admin",
                            "created": time.time(), "expires": 0}],
            "mappings": [{"id": A, "name": "alpha", "enabled": False,
                          "serial": {"port": "/dev/s2n-hist-ev-missing"},
                          "network": {"bind_ip": "127.0.0.1", "port": free_port()}}],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "s2n-hist-ev"},
                           "bus": {"bitrate": 125000, "listen_only": True}}]}


class Client:
    def __init__(self, a: App, token: str = "", user: str = "") -> None:
        self.a = a
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.cookie = cookies(h)["ser2net_session"][0]
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session={self.cookie}",
                            "X-CSRF-Token": CSRF, "HX-Request": "true"}

    def call(self, method: str, path: str, body=None, fields=None):
        st, _h, text = self.a.call(method, path, json_body=body, fields=fields,
                                   headers=self.headers)
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text


def events(a: App, key: str) -> list:
    store = a.state.history.store(key)
    if store is not None:
        store.flush().result(60)
    with HistoryReader(os.path.join(a.state.history.folder, key)) as r:
        return list(r.iter_events())


def line_events(evs, what=None) -> list:
    return [e for e in evs if e.type == R.LINE_EVENT and (what is None or e.attrs["what"] == what)]


def test_events() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        a.loop.run_until_complete(a.state.history.start())
        try:
            key = mapping_key(A)
            line = a.state.history.line(key)
            store = a.state.history.store(key)
            assert store is not None and line.store is store
            op = Client(a, user="op")
            robot = Client(a, token=OP_T)
            # ---- web UI: start, restart, stop by the signed-in user
            for action in ("start", "restart", "stop"):
                st, body = op.call("POST", f"/api/mappings/{A}/{action}")
                assert st == 200, (action, st, body)
            # the runner was replaced: the same line and store
            assert a.state.history.line(key) is line and line.store is store
            evs = events(a, key)
            did = [(e.attrs["what"], e.attrs["user"]) for e in line_events(evs)
                   if e.attrs["what"] in ("start", "restart", "stop")]
            assert did == [("start", "op"), ("restart", "op"), ("stop", "op")], did
            # (how they act is recorded next to the name: an account here)
            assert {e.attrs.get("auth") for e in line_events(evs)
                    if e.attrs["what"] in ("start", "restart", "stop")} == {"local"}, evs
            # a save of the form with nothing changed records no live change
            st, page = op.call("GET", f"/api/mappings/{A}/form")
            assert st == 200, page
            fields = [(k, v) for k, v in browser_post(page) if k != "_csrf"]
            st, body = op.call("POST", "/api/mappings/save", fields=fields + [("_csrf", CSRF)])
            assert st == 200, body
            assert not line_events(events(a, key), "live-change"), events(a, key)
            # ---- REST API: a change, save as default, revert, a timed capture
            st, body = robot.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha2"})
            assert st == 200, body
            st, body = robot.call("POST", f"/api/v1/mappings/{A}/save-default")
            assert st == 200, body
            st, body = robot.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha3"})
            assert st == 200, body
            st, body = robot.call("POST", f"/api/v1/mappings/{A}/revert")
            assert st == 200, body
            st, body = robot.call("POST", f"/api/v1/mappings/{A}/capture", {"minutes": 5})
            assert st == 200, body
            st, body = robot.call("DELETE", f"/api/v1/mappings/{A}/capture")
            assert st == 200, body
            evs = events(a, key)
            did = [(e.attrs["what"], e.attrs["user"], e.attrs.get("change"))
                   for e in line_events(evs) if e.attrs["what"] in
                   ("live-change", "save-default", "revert", "capture-start", "capture-end")]
            tok = "api-token:robot"
            assert did == [("live-change", tok, "changed"), ("save-default", tok, "changed"),
                           ("live-change", tok, "changed"), ("revert", tok, "changed"),
                           ("capture-start", tok, None), ("capture-end", tok, None)], did
            assert line_events(evs, "capture-start")[0].attrs["seconds"] == 300
            assert {e.attrs.get("auth") for e in line_events(evs, "live-change")} == {"token"}
            # a reload of config.json that changes the mapping: live-change, via reload
            with open(a.state.store.path, encoding="utf-8") as fh:
                disk = json.load(fh)
            disk["mappings"][0]["name"] = "alpha-r"
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                json.dump(disk, fh)
            ok, text = a.loop.run_until_complete(reload.reload_config(a.state, "test",
                                                                      user="admin"))
            assert ok, text
            ch = line_events(events(a, key), "live-change")[-1].attrs
            assert (ch["change"], ch["via"], ch["user"]) == ("changed", "reload", "admin"), ch
            # a deletion that is not made (a stale revision) records nothing
            try:
                a.loop.run_until_complete(ops.delete_mapping(a.state, A, expected=lambda m: False,
                                                             user="op"))
            except ops.StaleRevision:
                pass
            assert not [e for e in line_events(events(a, key), "live-change")
                        if e.attrs.get("change") == "removed"]
            # the rename reached the manifest (the manager follows the configuration)
            a.loop.run_until_complete(a.state.history.sync())
            store.flush().result(60)
            assert read_manifest(store.folder)["label"] == "alpha-r", read_manifest(store.folder)
            # ---- a cluster peer's call: "ali (via nodeA)"
            res = a.loop.run_until_complete(ops.apply_action(
                a.state, A, "start", capture.peer_user("cluster-peer:nodeA/ali")))
            assert res.found and res.changed, res
            started = line_events(events(a, key), "start")[-1].attrs
            assert (started["user"], started["auth"], started["via"]) == \
                ("ali (via nodeA)", "cluster", "nodeA"), started
            # ---- the web console: a session of kind console
            msg = a.websocket(f"/api/mappings/{A}/console",
                              headers={"Cookie": f"ser2net_session={op.cookie}",
                                       "Origin": "http://127.0.0.1:8080"})
            assert msg.get("type") == "websocket.accept", msg
            for _ in range(100):
                evs = events(a, key)
                if [e for e in evs if e.type == R.SESSION_CLOSE]:
                    break
                time.sleep(0.05)
            con = [e for e in evs if e.type == R.SESSION_OPEN and e.attrs["kind"] == "console"]
            assert len(con) == 1, evs
            attrs = con[0].attrs
            assert attrs["user"] == "op" and attrs["role"] == "operator" and \
                attrs["peer"] == "127.0.0.1" and attrs["may_write"] is True, attrs
            assert [e for e in evs if e.type == R.SESSION_CLOSE and e.sid == con[0].sid]
            print("events: start/stop/restart, live changes, default, capture, cluster user, "
                  "console session  OK")
            # ---- a mapping created through the REST API: its line is open at once
            st, body = robot.call("POST", "/api/v1/mappings", {
                "name": "beta", "enabled": False, "serial": {"port": "/dev/s2n-hist-ev-b"},
                "network": {"bind_ip": "127.0.0.1", "port": free_port()}})
            assert st == 201, body
            bkey = mapping_key(body["id"])
            assert a.state.history.store(bkey) is not None
            added = line_events(events(a, bkey), "live-change")
            assert [(e.attrs["user"], e.attrs["change"]) for e in added] == \
                [("api-token:robot", "added")], added
            # ---- deleted (live): the history stays, the manifest says deleted
            st, body = op.call("DELETE", f"/api/mappings/{body['id']}")
            assert st == 200, body
            a.loop.run_until_complete(a.state.history.sync())
            assert a.state.history.store(bkey) is None
            folder = os.path.join(a.state.history.folder, bkey)
            man = read_manifest(folder)
            assert man["deleted"] is True and man["label"] == "beta", man
            with HistoryReader(folder) as r:
                gone = [e for e in r.iter_events() if e.type == R.LINE_EVENT]
            assert gone[-1].attrs["what"] == "live-change" and \
                gone[-1].attrs["change"] == "removed" and gone[-1].attrs["user"] == "op", gone
            lines = {x["key"]: x for x in a.loop.run_until_complete(a.state.history.lines())}
            assert lines[bkey]["deleted"] is True and lines[bkey]["label"] == "beta", lines
            print("a new mapping's line opens at once; a deleted one keeps its history  OK")
        finally:
            a.loop.run_until_complete(a.state.supervisor.stop_all())
            a.loop.run_until_complete(a.state.replays.close())
            a.loop.run_until_complete(a.state.history.close())


def test_helpers() -> None:
    assert capture.peer_user("cluster-peer:nodeA/ali") == "ali (via nodeA)"
    assert capture.peer_user("cluster-peer:/ali") == "ali (via ?)"
    assert capture.peer_user("cluster-peer") == "cluster-peer"
    assert capture.peer_user("") == "cluster-peer"
    ali = capture.peer_user("cluster-peer:nodeA/ali")
    assert (ali.auth, ali.via) == ("cluster", "nodeA")
    # an account named like a cluster call is told apart by how it acts
    fake = capture.Actor("ali (via nodeA)", "ldap")
    assert fake == ali and capture.actor_fields(fake) == {"auth": "ldap"}
    assert capture.actor_fields(ali) == {"auth": "cluster", "via": "nodeA"}
    assert capture.actor_fields("op") == {}
    gate = capture.RepeatGate(every_s=60, keys=2)
    assert gate("a") == 0 and gate("a") is None and gate("a") is None
    assert gate("b") == 0 and gate("c") == 0          # (a third key: the oldest goes)
    assert gate("a") == 0                             # (forgotten: let through again)
    null = capture.NULL_LINE
    assert null.open_session("raw") == 0 and null.event("x") is None
    s = capture.Session(null, "api", "1.2.3.4", "api-token:robot")
    s.to_device(b"abc")
    s.received(2)
    s.close("done")
    assert (s.sid, s.bytes_in, s.bytes_out, s.closed) == (0, 3, 2, True)

    class State:
        history = None
    capture.record_event(State(), "m-x", "anything")   # (no history: nothing, no error)
    # the token of api_token_hash (no named token, no user): behind a public URL's path too
    for root, path in (("", "/api/v1/mappings"), ("/x", "/x/api/v1/mappings")):
        req = Request({"type": "http", "method": "POST", "path": path, "root_path": root,
                       "headers": [], "query_string": b"", "state": {}})
        who = acting_user(req)
        assert who == "api-token" and who.auth == "token", (path, who, who.auth)
    print("helpers: peer_user, RepeatGate, NULL_LINE, Session, acting_user under a public "
          "path  OK")


def test_can_actor() -> None:
    """A CAN bus's save-default by a REST token is recorded with how it acts (can.py passes
    the actor to live.py, as the mappings' routes do)."""
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        a.loop.run_until_complete(a.state.history.start())
        try:
            root = Client(a, token=ADMIN_T)   # (a CAN bus's settings: admins')
            st, body = root.call("PATCH", f"/api/v1/can/buses/{BUS}", {"notes": "x"})
            assert st == 200, body
            st, body = root.call("POST", f"/api/v1/can/buses/{BUS}/save-default")
            assert st == 200, body
            saved = line_events(events(a, f"c-{BUS}"), "save-default")
            assert len(saved) == 1 and saved[0].attrs["user"] == "api-token:root" and \
                saved[0].attrs.get("auth") == "token", [e.attrs for e in saved]
        finally:
            a.loop.run_until_complete(a.state.history.close())
    print("a CAN bus's save-default by a token: recorded with auth token  OK")


def test_restore_events() -> None:
    """A change-history restore (#192) is a live change in the restored line's history, by
    who restored it (via change-history, the version), as every other live change is: a
    mapping from the page by the signed-in user and from the REST API by its token, a CAN
    bus by an admin token."""
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())   # (the version restored)
        a.loop.run_until_complete(a.state.history.start())
        try:
            first = a.state.store.backup_names()[0]
            op, robot, root = Client(a, user="op"), Client(a, token=OP_T), Client(a, token=ADMIN_T)
            key = mapping_key(A)
            for who, client in (("api-token:robot", robot), ("op", op)):
                st, body = robot.call("PATCH", f"/api/v1/mappings/{A}", {"name": "alpha2"})
                assert st == 200, body
                if client is robot:
                    st, body = robot.call("POST", "/api/v1/config/restore",
                                          {"version": first, "mapping": A})
                    assert st == 200 and body["changed"] is True, body
                else:
                    st, body = op.call("POST", "/changes/restore", fields={
                        "_csrf": CSRF, "version": first, "kind": "mapping", "id": A})
                    assert st in (200, 303), (st, body)
                assert a.state.config.get_mapping(A).name == "alpha"
                ch = line_events(events(a, key), "live-change")[-1].attrs
                assert (ch["user"], ch["auth"], ch["via"], ch["version"], ch["change"]) == (
                    who, "token" if client is robot else "local", "change-history", first,
                    "changed"), ch
            st, body = root.call("PATCH", f"/api/v1/can/buses/{BUS}", {"notes": "x"})
            assert st == 200, body
            st, body = root.call("POST", "/api/v1/config/restore",
                                 {"version": first, "can_bus": BUS})
            assert st == 200 and body["changed"], body
            ch = line_events(events(a, f"c-{BUS}"), "live-change")[-1].attrs
            assert (ch["user"], ch["auth"], ch["via"], ch["version"]) == (
                "api-token:root", "token", "change-history", first), ch
            # the same version again changes nothing: nothing is recorded
            n = len(line_events(events(a, key), "live-change"))
            st, body = robot.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and body["changed"] is False, body
            assert len(line_events(events(a, key), "live-change")) == n
        finally:
            a.loop.run_until_complete(a.state.supervisor.stop_all())
            a.loop.run_until_complete(a.state.history.close())
    print("a change-history restore: a live change by who restored it (the page's user, a "
          "token), via change-history, with the version; a mapping and a CAN bus  OK")


def main() -> int:
    test_helpers()
    test_events()
    test_can_actor()
    test_restore_events()
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
