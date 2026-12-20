"""The bootloader environment's REST API and the pages' calls past their happy paths
(ser2netweb/web/routes/bootenv.py), in-process (tests/_asgi.py). No board answers: the
mappings are not running, or (where a job has to run) their device is a silent
tests/_device.py device, so the job ends without an answer within a few seconds.

  * refusals before any job: invalid JSON, wrong types, unknown modes and methods, a
    wait over the limit, an empty / multi-line / oversized text, the JSON fields of a
    multipart form, a text with parameter values, save_as_profile; each with its status,
    error code, path and text (English for the REST API, the page's for the pages);
  * permissions: viewers get nothing, operators no admin-only option and only the
    default environment's profile by name, the scope bootenv-apply edits no profile;
  * profiles: saved from a snapshot (multi-line, unsafe and volatile variables left out,
    braces kept literal), a duplicate, the 200 limit, a config.json that can't be written
    (500, nothing kept), in use, a stored profile that can't be read (its problem);
  * snapshots (deleted, audited), every kind of a difference's side, the default
    environments (a gone profile, values that no longer fit), the dirty mark, preview;
  * power-on requests kept for two-step resets: sent again to a local fake PDU (200, 500,
    no answer in time), re-targeted to the profile's current request (and refused when
    the page's view is stale), cancelled, the unreadable store's alarm acknowledged (409
    while the file can't be read at all);
  * jobs on a silent device: factory with nothing on top, a busy port, bulk (refused
    mappings listed, CSV by name and by serial#, waits, stop), job waits; the audit.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import threading
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._bootenv_boards import board, board_of
from tests._device import FakeDevice, _fast_pause
from tests._server import free_port

from ser2netweb.bootenv import resetq
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.web.auth import hash_password, hash_token

PW = "bootenv-routes-pw-1"
CSRF = "bootenv-routes-csrf"
VIEW_T, OP_T, ADMIN_T, SCOPE_T = "s2n_rview", "s2n_rop", "s2n_radmin", "s2n_rscope"
A, B, C, R = "map_a", "map_b", "map_c", "map_r"   # not running but R (a silent device)
_HASH: list = []


def pw_hash():
    """The users' password hash, made once (scrypt takes a while)."""
    if not _HASH:
        _HASH.append(hash_password(PW))
    return _HASH[0]


def config(extra_maps=(), bootenv=None):
    users = [{"username": u, "password_hash": pw_hash(), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    maps = [{"id": mid, "name": mid[4:], "serial": {"port": f"/dev/{mid}"},
             "network": {"bind_ip": "127.0.0.1", "port": free_port()}}
            for mid in (A, B, C, *extra_maps)]
    now = time.time()
    out = {"users": users, "mappings": maps,
           "api_tokens": [{"id": "00000000000000c1", "name": "monitor",
                           "sha256": hash_token(VIEW_T), "role": "viewer", "created": now,
                           "expires": 0},
                          {"id": "00000000000000c2", "name": "robot",
                           "sha256": hash_token(OP_T), "role": "operator", "created": now,
                           "expires": 0}],
           "personal_tokens": [{"id": "00000000000000c3", "name": "root",
                                "sha256": hash_token(ADMIN_T), "role": "admin",
                                "user": "admin", "source": "local", "created": now,
                                "expires": 0}],
           "scoped_api_tokens": [{"id": "00000000000000c4", "name": "provision",
                                  "sha256": hash_token(SCOPE_T), "scope": "bootenv-apply",
                                  "created": now, "expires": 0}]}
    if bootenv is not None:
        out["bootenv"] = bootenv
    return out


class Client:
    """A REST token (``/api/v1``) or a signed-in page (``/api``, CSRF header; signed in
    at its first call)."""

    def __init__(self, a, token_="", user="", lang="en"):
        self.a, self.user, self.lang = a, user, lang
        self.ui = not token_
        self.headers = {"Authorization": f"Bearer {token_}"} if token_ else None

    def _login(self):
        st, h, _ = self.a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                               fields={"username": self.user, "password": PW, "_csrf": CSRF})
        assert st == 303, (self.user, st)
        self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                  f"{cookies(h)['ser2net_session'][0]}; "
                                  f"ser2net_lang={self.lang}", "X-CSRF-Token": CSRF}

    def call(self, method, path, body=None, raw=None, headers=None):
        if self.headers is None:
            self._login()
        base = "/api" if self.ui else "/api/v1"
        st, _h, text = self.a.call(method, base + path, json_body=body, raw_body=raw,
                                   headers={**self.headers, **(headers or {})})
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text


def clients(a):
    return (Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T), Client(a, SCOPE_T),
            Client(a, user="op"), Client(a, user="admin"))


def audit(a, action=""):
    """The audit records (oldest first), only `action`'s when given."""
    recs = list(reversed(a.state.read_audit()))
    return [r for r in recs if not action or r["action"] == action]


def saved(a):
    with open(a.state.store.path, encoding="utf-8") as fh:
        return json.load(fh)


def failing_write(a):
    """config.json can't be written (a full disk): AppState.write_config raises."""
    async def no_space(*_a, **_k):
        raise OSError(28, "No space left on device")
    return mock.patch.object(a.state, "write_config", no_space)


def check(st, out, status, error=None, contains="", path=None):
    assert st == status, (st, out)
    if error is not None:
        assert isinstance(out, dict) and out.get("error") == error, (status, error, out)
    if contains:
        assert contains in json.dumps(out, ensure_ascii=False), (contains, out)
    if path is not None:
        assert out.get("path") == path, (path, out)
    return out


PROFILE = {"name": "lab", "vars": {"bootdelay": "3", "ipaddr": "{ip}"},
           "params": [{"name": "ip", "kind": "ipv4"}], "options": {"timeout_s": 5}}


def add_profile(admin, body):
    st, out = admin.call("POST", "/bootenv/profiles", body)
    assert st == 201, (st, out)
    return out


# ------------------------------------------------------------------ profiles
def _profiles(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    # who may: viewers nothing, operators read, the scope edits nothing
    st, out = view.call("GET", "/bootenv/profiles")
    check(st, out, 403, "forbidden", "an operator or admin token is needed")
    st, out = op.call("POST", "/bootenv/profiles", PROFILE)
    check(st, out, 403, "forbidden", "edited with an admin's token")
    st, out = scoped.call("PUT", "/bootenv/profiles/lab", PROFILE)
    check(st, out, 403, "forbidden", "scope (Bootloader: apply) does not reach PUT")
    st, out = ui_op.call("DELETE", "/bootenv/profiles/lab")
    assert st == 403 and "admin" in out, (st, out)   # (the pages: a plain refusal)
    add_profile(admin, PROFILE)
    st, out = op.call("GET", "/bootenv/profiles")
    assert st == 200 and out["may_edit"] is False and out["admin"] is False, out
    st, out = scoped.call("GET", "/bootenv/profiles")
    assert st == 200 and out["may_edit"] is False and out["admin"] is True, out

    # a name: checked before the body (REST in English, the pages translated)
    for bad in ("", "-x", "a b", "x" * 65, 7):
        st, out = admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": bad})
        check(st, out, 400, "validation", "1-64 letters", path="name")
    st, out = ui_admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": "a b"})
    check(st, out, 400, "validation", "A profile name is 1-64", path="name")
    st, out = admin.call("POST", "/bootenv/profiles", raw=b"[1, 2",
                         headers={"Content-Type": "application/json"})
    check(st, out, 400, "validation", path="name")   # (no name in what can't be read)
    st, out = admin.call("PUT", "/bootenv/profiles/lab", raw=b"{nope",
                         headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    st, out = admin.call("PUT", "/bootenv/profiles/lab", ["not", "an", "object"])
    check(st, out, 400, "invalid_json", "object expected")
    st, out = admin.call("PUT", "/bootenv/profiles/lab", {"vars": {"x": "a\x1bb"}})
    check(st, out, 400, "validation", "control character", path="vars.x")
    st, out = admin.call("PUT", "/bootenv/profiles/gone", PROFILE)
    check(st, out, 404, "not_found", "no profile has this name")
    # a body over the 2 MiB limit: 413, nothing added
    st, out = admin.call("POST", "/bootenv/profiles", {"name": "huge",
                                                       "description": "x" * (2 << 20)})
    assert st == 413 and "huge" not in a.state.config.bootenv["profiles"], (st, out)

    # a duplicate: 409; the read-only fields of a view sent back are ignored
    st, out = admin.call("POST", "/bootenv/profiles", PROFILE)
    check(st, out, 409, "conflict", "There is a profile named")
    st, view_ = op.call("GET", "/bootenv/profiles/lab")
    st, out = admin.call("PUT", "/bootenv/profiles/lab", {**view_, "description": "lab",
                                                           "used_by": ["x"]})
    assert st == 200 and out["description"] == "lab" and out["used_by"] == [], out

    # config.json can't be written: 500, and nothing was kept (memory as before)
    with failing_write(a):
        st, out = admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": "full"})
        check(st, out, 500, "save_failed", "No space left on device")
        st, out = admin.call("PUT", "/bootenv/profiles/lab", {**PROFILE,
                                                               "description": "x"})
        check(st, out, 500, "save_failed")
        st, out = admin.call("DELETE", "/bootenv/profiles/lab")
        check(st, out, 500, "save_failed")
    assert "full" not in a.state.config.bootenv["profiles"]
    assert a.state.config.bootenv["profiles"]["lab"]["description"] == "lab"
    assert set(saved(a)["bootenv"]["profiles"]) == {"base", "lab"}

    # a profile in use: 409 naming the mapping (by name), then deleted
    st, out = admin.call("PUT", f"/mappings/{C}/bootenv/default",
                         {"profile": "lab", "values": {"ip": "10.0.0.5"}})
    assert st == 200, (st, out)
    st, out = admin.call("DELETE", "/bootenv/profiles/lab")
    check(st, out, 409, "in_use", "the default environment of c")
    assert out["mappings"] == [C], out
    st, out = ui_admin.call("DELETE", "/bootenv/profiles/lab")
    check(st, out, 409, "in_use", "assign another one first")
    st, out = admin.call("DELETE", "/bootenv/profiles/nope")
    check(st, out, 404, "not_found")
    st, out = ui_admin.call("GET", "/bootenv/profiles/nope")
    check(st, out, 404, "not_found", "it may have been deleted")
    actions = [r["action"] for r in audit(a)]
    assert "api_bootenv_profile_add" in actions and "api_bootenv_profile_update" in actions
    print("profiles: names, JSON, duplicates, a config.json that can't be written, in use, "
          "who may  OK")


def test_profile_limits_and_problems():
    profiles = {f"p{i:03d}": {"vars": {"n": str(i)}} for i in range(200)}
    # (a hand edit this version can't read: kept, listed with its problem, never run)
    profiles["p000"] = {"vars": {"a b": "1"}}
    with App(config(bootenv={"profiles": profiles,
                             "mappings": {A: {"profile": "p000"}}})) as a:
        view, op, admin, scoped, ui_op, ui_admin = clients(a)
        st, out = admin.call("POST", "/bootenv/profiles", {"name": "one-more", "vars": {}})
        check(st, out, 400, "validation", "At most 200 profiles")
        st, out = op.call("GET", "/bootenv/profiles/p000")
        assert st == 200 and "vars" in out["problem"] and out["used_by"] == [A], out
        assert out["used_by_names"] == ["a"], out
        st, out = op.call("GET", "/bootenv/profiles/p001")
        assert st == 200 and "problem" not in out and out["options"]["timeout_s"] == 10, out
        st, out = op.call("GET", "/bootenv/defaults")
        assert st == 200 and out["may_edit"] is False, out
        row = next(m for m in out["mappings"] if m["mapping"] == A)
        assert "vars" in row["problem"], row
        # (the default's profile can't be run: no difference is worked out)
        a.state.bootenv.snapshots.save(A, "a", "pull", {"bootdelay": "1"})
        st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
        assert st == 200 and out["diff"] is None and out["latest"]["kind"] == "pull", out
        assert "vars" not in out["latest"] and "vars" in out["problem"], out
    print("profiles: at most 200, a stored profile that can't be read shows its problem  OK")


def _profile_from_snapshot(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    snap = a.state.bootenv.snapshots.save(
        A, "a", "pull", {"bootdelay": "2", "bootcmd": "run {x}; echo ${y}",
                         "multi": "one\ntwo", "-bad": "1", "esc": "a\x1bb",
                         "ver": "U-Boot 2023.01", "stdout": "serial", "serial#": "S1"},
        multiline={"multi"}, unsafe={"-bad", "esc"})
    st, out = admin.call("POST", "/bootenv/profiles", {"name": "fromsnap",
                                                       "from_snapshot": snap["id"]})
    assert st == 201, (st, out)
    # (multi-line, unsafe and volatile ones are left out; a brace is no parameter)
    assert out["vars"] == {"bootdelay": "2", "bootcmd": "run {{x}}; echo ${y}",
                           "serial#": "S1"}, out
    st, out = op.call("POST", "/bootenv/preview", {"profile": "fromsnap"})
    assert st == 200 and out["vars"]["bootcmd"] == "run {x}; echo ${y}", out
    assert out["params"] == [] and out["values"] == {}, out
    # a PUT from the snapshot leaves out what the stored profile's volatile list
    # names (the one it replaces: not the body's)
    st, out = admin.call("PUT", "/bootenv/profiles/fromsnap", {
        "from_snapshot": snap["id"], "options": {"volatile": ["bootdelay"]}})
    assert st == 200 and out["vars"]["bootdelay"] == "2", out
    assert out["options"]["volatile"] == ["bootdelay"], out
    st, out = admin.call("PUT", "/bootenv/profiles/fromsnap", {
        "from_snapshot": snap["id"]})
    assert st == 200 and "bootdelay" not in out["vars"] and "ver" in out["vars"], out
    st, out = admin.call("POST", "/bootenv/profiles", {"name": "x",
                                                       "from_snapshot": "0123456789ab"})
    check(st, out, 404, "not_found", "no snapshot has this id")
    st, out = ui_admin.call("POST", "/bootenv/profiles", {"name": "x",
                                                          "from_snapshot": "../../etc"})
    check(st, out, 404, "not_found", "No such snapshot")
    print("profiles: saved from a snapshot (what can't be written back left out)  OK")


# ------------------------------------------------------------------ snapshots, differences
def _snapshots_and_diff(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    store = a.state.bootenv.snapshots
    s1 = store.save(A, "a", "pull", {"bootdelay": "1", "ipaddr": "10.0.0.1"})
    time.sleep(0.002)   # (snapshots are ordered by their time in ms)
    s2 = store.save(A, "a", "after", {"bootdelay": "3", "ipaddr": "10.0.0.2",
                                      "ver": "U-Boot x"})
    st, out = op.call("GET", "/bootenv/snapshots?mapping=nope")
    check(st, out, 404, "not_found", "no mapping has this id")
    st, out = ui_op.call("GET", "/bootenv/snapshots?mapping=nope")
    check(st, out, 404, "not_found", "No such mapping")
    st, out = op.call("GET", f"/bootenv/snapshots?mapping={B}")
    assert st == 200 and out == {"snapshots": []}, out
    st, out = op.call("GET", "/bootenv/snapshots")
    assert [s["id"] for s in out["snapshots"]] == [s2["id"], s1["id"]], out
    assert out["snapshots"][0]["count"] == 3, out

    # differences: each kind of side, and what is wrong with one
    def diff(body, who=op):
        return who.call("POST", "/bootenv/diff", body)
    st, out = diff({"a": {"snapshot": s1["id"]}, "b": {"latest": A}})
    assert st == 200 and out["a"] == f"snapshot {s1['id']}", out
    assert out["b"] == f"snapshot {s2['id']}", out
    assert [d["name"] for d in out["diff"]] == ["bootdelay", "ipaddr"], out   # (no ver)
    st, out = diff({"a": {"latest": A}, "b": {"latest": A}, "ignore_volatile": False})
    assert st == 200 and out["diff"] == [], out
    st, out = diff({"a": {"vars": {"x": "1", "y": "2"}}, "b": {"text": "x=1\ny=3\n"}})
    assert st == 200 and out["a"] == "variables" and out["b"] == "text", out
    assert out["diff"] == [{"name": "y", "change": "changed", "a": "2", "b": "3"}], out
    st, out = diff({"a": {"vars": {"bootdelay": "3", "other": "1"}},
                    "b": {"profile": "base"}, "values": {"ip": "10.0.0.9"},
                    "only_b": True})
    assert st == 200 and out["b"] == "profile base" and out["diff"] == [
        {"name": "ipaddr", "change": "added", "a": None, "b": "10.0.0.9"},
        {"name": "gw", "change": "added", "a": None, "b": "10.0.0.1"}], out
    st, out = diff({"a": {"latest": B}, "b": {"vars": {}}})
    check(st, out, 404, "not_found", "no snapshot has this id")
    st, out = diff({"a": {"vars": {}}, "b": {"snapshot": "ffffffffffff"}})
    check(st, out, 404, "not_found", "no snapshot")
    st, out = diff({"a": {"default": A}, "b": {"vars": {}}})
    check(st, out, 404, "not_found", "this mapping has no default environment")
    st, out = diff({"a": {"profile": "nope"}, "b": {"vars": {}}})
    check(st, out, 404, "not_found", "no profile has this name")
    st, out = diff({"a": {"vars": {"a b": "1"}}, "b": {"vars": {}}})
    check(st, out, 400, "validation", path="a.a b")
    st, out = diff({"a": {"vars": {}}, "b": {"profile": "base"},
                    "values": {"ip": "not-an-ip"}})
    check(st, out, 400, "validation", path="values.ip")
    for side, why in (([1], "one of snapshot"), ({}, "one of snapshot"),
                      ({"vars": {}, "text": ""}, "one of snapshot"),
                      ({"text": 5}, "unknown kind 'text'"),
                      ({"file": "x"}, "unknown kind 'file'")):
        st, out = diff({"a": side, "b": {"vars": {}}})
        check(st, out, 400, "validation", why, path="a")
    st, out = diff({"a": {"vars": {}}, "b": "latest"})
    check(st, out, 400, "validation", path="b")
    st, out = op.call("POST", "/bootenv/diff", raw=b"nope",
                      headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")

    # deleting one: an admin's (not an operator's, not the scope's), audited
    st, out = op.call("DELETE", f"/bootenv/snapshots/{s1['id']}")
    check(st, out, 403, "forbidden")
    st, out = scoped.call("DELETE", f"/bootenv/snapshots/{s1['id']}")
    check(st, out, 403, "forbidden")
    st, out = admin.call("DELETE", f"/bootenv/snapshots/{s1['id']}")
    assert st == 200 and out == {"deleted": s1["id"]}, out
    assert store.get(s1["id"]) is None and store.get(s2["id"]) is not None
    st, out = admin.call("DELETE", f"/bootenv/snapshots/{s1['id']}")
    check(st, out, 404, "not_found")
    st, out = op.call("GET", f"/bootenv/snapshots/{s1['id']}")
    check(st, out, 404, "not_found", "no snapshot has this id")
    rec = audit(a, "api_bootenv_snapshot_delete")
    assert len(rec) == 1 and rec[0]["detail"] == f"a: pull {s1['id']}", rec
    assert rec[0]["user"] == "admin (token:root)", rec
    print("snapshots and differences: every side's kind, refusals, an admin's delete  OK")


# ------------------------------------------------------------------ default environments
def _defaults(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    st, out = op.call("GET", "/bootenv/defaults")
    row = next(m for m in out["mappings"] if m["mapping"] == B)
    assert row["problem"] == "no profile is named 'gone'", row
    assert row["bootloader"] == {"type": "none", "status": ""}, row   # (no board)
    st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default", raw=b"{",
                         headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    ok = {"ip": "10.0.0.7"}
    for body, path in (({"profile": "nope"}, "profile"),
                       ({"profile": "base"}, "values.ip"),
                       ({"profile": "base", "values": {"ip": "x"}}, "values.ip"),
                       ({"profile": "base", "values": ok, "mode": "factory"}, "mode"),
                       ({"profile": "base", "values": ok, "ram_addr": "here"}, "ram_addr"),
                       ({"profile": "base", "values": ok, "ram_addr": 5}, "ram_addr"),
                       ({"profile": "base", "values": ok, "expect": {"color": "red"}},
                        "expect"),
                       ({"profile": "base", "values": ok, "expect": {"serial#": ""}},
                        "expect"),
                       ({"profile": "base", "extra": 1}, "default")):
        st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default", body)
        check(st, out, 400, "validation", path=path)
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/default", {"profile": "base"})
    check(st, out, 403, "forbidden")
    st, out = admin.call("PUT", "/mappings/nope/bootenv/default", {"profile": "base"})
    check(st, out, 404, "not_found", "no mapping has this id")
    with failing_write(a):
        st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default",
                             {"profile": "base", "values": {"ip": "10.0.0.7"}})
        check(st, out, 500, "save_failed")
    assert A not in a.state.config.bootenv["mappings"]
    st, out = admin.call("PUT", f"/mappings/{A}/bootenv/default",
                         {"profile": "base", "values": {"ip": "10.0.0.7"},
                          "mode": "exact", "ram_addr": " 0x82000000 ",
                          "expect": {"serial#": "S1"}})
    assert st == 200 and out["default"] == {
        "profile": "base", "values": {"ip": "10.0.0.7"}, "mode": "exact",
        "ram_addr": "0x82000000", "expect": {"serial#": "S1"}}, out
    assert saved(a)["bootenv"]["mappings"][A]["mode"] == "exact"
    rec = audit(a, "api_bootenv_default_set")
    assert rec and rec[-1]["detail"] == "a: “base” (exact)", rec

    # the board's difference with it (exact: every variable counts; protected ones
    # are not listed)
    a.state.bootenv.snapshots.save(A, "a", "pull", {"bootdelay": "1", "extra": "x",
                                                    "ethaddr": "02:00:00:00:00:01"})
    st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
    assert st == 200 and out["problem"] == "" and out["dirty"] is None, out
    assert {d["name"]: d["change"] for d in out["diff"]} == {
        "bootdelay": "changed", "extra": "removed", "ipaddr": "added", "gw": "added"}, out
    assert out["power_on_pending"] is None
    # the profile changed since: its stored values no longer fit (no such parameter)
    a.state.config.bootenv["profiles"]["base"] = {"vars": {"bootdelay": "3"}}
    st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
    assert st == 200 and out["diff"] is None, out
    assert "not a parameter of this profile: ip" in out["problem"], out

    # removed: an admin's; 404 when there is none; a write that fails keeps it
    st, out = scoped.call("DELETE", f"/mappings/{A}/bootenv/default")
    check(st, out, 403, "forbidden")
    with failing_write(a):
        st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/default")
        check(st, out, 500, "save_failed")
    assert A in a.state.config.bootenv["mappings"]
    st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/default")
    assert st == 200 and out == {"mapping": A, "default": None}, out
    st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/default")
    check(st, out, 404, "not_found", "this mapping has no default environment")
    st, out = ui_admin.call("DELETE", f"/mappings/{A}/bootenv/default")
    check(st, out, 404, "not_found", "an admin assigns one on the Bootloader page")
    st, out = admin.call("DELETE", "/mappings/nope/bootenv/default")
    check(st, out, 404, "not_found")
    st, out = op.call("GET", "/mappings/nope/bootenv/default")
    check(st, out, 404, "not_found")
    assert [r["detail"] for r in audit(a, "api_bootenv_default_clear")] == ["a"]

    # the dirty mark: an admin clears it (audited); nothing to clear is said so
    st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/dirty")
    assert st == 200 and out == {"mapping": A, "dirty": None, "cleared": False}, out
    a.loop.run_until_complete(a.state.bootenv.put_mark(A, {
        "since": 1.0, "job": "j1", "by": "x", "detail": "left", "state": "left",
        "mapping": A, "identity": {}}))
    assert a.state.bootenv.dirty_of(A) is not None
    st, out = op.call("DELETE", f"/mappings/{A}/bootenv/dirty")
    check(st, out, 403, "forbidden")
    st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/dirty")
    assert st == 200 and out["cleared"] is True and a.state.bootenv.dirty_of(A) is None
    assert a.state.bootenv.snapshots.marks() == {}
    rec = audit(a, "api_bootenv_dirty_clear")
    assert len(rec) == 1 and rec[0]["detail"] == f"{A}: an admin cleared the mark", rec
    st, out = admin.call("DELETE", "/mappings/nope/bootenv/dirty")
    check(st, out, 404, "not_found")
    print("default environments: refusals, a failed write, its difference, a gone or changed "
          "profile, removal, the dirty mark  OK")


def _preview_and_settings(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    st, out = op.call("POST", "/bootenv/preview", {"profile": "base",
                                                   "values": {"ip": "10.0.0.5"}})
    assert st == 200 and out["vars"] == {"bootdelay": "3", "ipaddr": "10.0.0.5",
                                         "gw": "10.0.0.1"}, out
    assert out["values"] == {"ip": "10.0.0.5", "gw": "10.0.0.1"}, out
    assert [p["name"] for p in out["params"]] == ["ip", "gw"], out
    st, out = op.call("POST", "/bootenv/preview", {"profile": "base"})
    assert st == 200 and out["vars"] == {"bootdelay": "3", "ipaddr": "{ip}",
                                         "gw": "10.0.0.1"}, out
    st, out = op.call("POST", "/bootenv/preview", {"profile": "base",
                                                   "values": {"zz": "1"}})
    check(st, out, 400, "validation", "not a parameter of this profile: zz")
    st, out = op.call("POST", "/bootenv/preview", {"profile": ["base"]})
    check(st, out, 404, "not_found")
    st, out = op.call("POST", "/bootenv/preview", {"profile": "nope"})
    check(st, out, 404, "not_found")
    st, out = op.call("POST", "/bootenv/preview", raw=b"]",
                      headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    st, out = view.call("POST", "/bootenv/preview", {"profile": "base"})
    check(st, out, 403, "forbidden")

    # the reset queue's settings: an admin's; what a write that fails leaves
    st, out = op.call("GET", "/bootenv/settings")
    assert st == 200 and "queue" not in out and out["power_store_unreadable"] == "", out
    st, out = admin.call("GET", "/bootenv/settings")
    assert st == 200 and out["queue"] == {} and out["power_on_pending"] == {}, out
    st, out = op.call("PUT", "/bootenv/settings", {"reset_queue": {}})
    check(st, out, 403, "forbidden")
    st, out = admin.call("PUT", "/bootenv/settings", raw=b"{",
                         headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    for body, why in (({"reset_queue": {"in_flight": 0}}, "reset_queue.in_flight"),
                      ({"reset_queue": "fast"}, "reset_queue"),
                      ({"other": 1}, "unknown fields: other")):
        st, out = admin.call("PUT", "/bootenv/settings", body)
        check(st, out, 400, "validation", why)
    with failing_write(a):
        st, out = admin.call("PUT", "/bootenv/settings",
                             {"reset_queue": {"in_flight": 4}})
        check(st, out, 500, "save_failed")
    st, out = op.call("GET", "/bootenv/settings")
    assert out["reset_queue"]["in_flight"] == 1, out
    st, out = admin.call("PUT", "/bootenv/settings", {"reset_queue": {"in_flight": 4,
                                                                      "gap_s": 0.5}})
    assert st == 200 and out["reset_queue"] == {"in_flight": 4, "gap_s": 0.5,
                                                "wait_max_s": 300.0}, out
    assert saved(a)["bootenv"]["reset_queue"]["in_flight"] == 4
    rec = audit(a, "api_bootenv_settings_set")
    assert rec and "4 at a time per PDU, 0.5 s apart" in rec[-1]["detail"], rec
    print("preview and the reset queue's settings: values, refusals, a failed write  OK")


# ------------------------------------------------------------------ applying: refusals
def _apply_refusals(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    apply_a = f"/mappings/{A}/bootenv/apply"

    def post(c, body=None, query="", raw=None, ctype="application/json", path=apply_a):
        hdrs = {"Content-Type": ctype} if raw is not None else None
        return c.call("POST", path + query, body, raw=raw, headers=hdrs)

    st, out = post(admin, {"profile": "base"}, "?wait=abc")
    check(st, out, 400, "validation", "wait must be 0 to")
    st, out = post(admin, raw=b"{bad")
    check(st, out, 400, "invalid_json")
    # (no body: the default environment, which C has none of)
    st, out = post(admin, raw=b"  ", path=f"/mappings/{C}/bootenv/apply")
    check(st, out, 404, "not_found", "this mapping has no default environment")
    # a missing profile is named as such, also when "default" is in its name (3.7.2: it
    # was taken for the mapping's missing default environment) — and when it is the
    # profile of a default environment that is there
    entry_c = a.state.config.bootenv["mappings"][C]
    entry_c["profile"] = "default-gone"
    try:
        st, out = post(admin, raw=b"", path=f"/mappings/{C}/bootenv/apply")
        check(st, out, 404, "not_found", "no profile is named 'default-gone'")
    finally:
        entry_c["profile"] = ""
    for body, why, path in (
            ({"profile": "base", "force": "maybe"}, "force, save, reset", None),
            ({"profile": "base", "mode": "wild"}, "mode: one of merge", "mode"),
            ({"profile": "base", "method": "D"}, "method: one of auto", "method"),
            ({"profile": "base", "expect": {"color": "x"}}, "expect: an object", "expect"),
            ({"profile": "base", "expect": {"serial#": 5}}, "expect: an object", "expect"),
            ({"profile": "base", "new_board": "perhaps"}, "reset_first, ack_unsaved", None),
            ({"vars": {}}, "the text has no name=value lines", "text"),
            ({"text": "# a comment only\n"}, "the text has no name=value lines", "text"),
            ({"text": "a=1\\\nb\nEnvironment size: 9/100 bytes\n"},
             "a value spans several lines: a", "text"),
            ({"text": "a=1\\\nb\n", "format": "export"}, "spans several lines", "text"),
            ({"vars": {"a": "1"}, "values": {"ip": "1.2.3.4"}},
             "a text or a file is written as it is", "values"),
            ({"vars": {"a": "1"}, "save_as_profile": "-bad"}, "save_as_profile: 1-64",
             "save_as_profile"),
            ({"vars": {"a": "1"}, "save_as_profile": "base"}, "There is a profile named",
             None),
            ({"vars": {"a": "1"}, "profile": "nope"}, "no profile is named 'nope'", None),
            ({"profile": "default-lab"}, "no profile is named 'default-lab'", None),
            ({"vars": {"a": "1"}, "profile": "my-default"}, "no profile is named 'my-default'",
             None)):
        st, out = post(admin, body)
        code = 409 if "There is a profile" in why else 404 if "no profile" in why else 400
        check(st, out, code, None, why, path=path)
    st, out = post(ui_admin, {"vars": {}})
    check(st, out, 400, "validation", "The text has no name=value lines.")
    # a text over the limit (the route's own body limit is a little larger)
    big = b"a=" + b"x" * (1024 * 1024) + b"\n"
    st, out = post(admin, raw=big, ctype="text/plain")
    check(st, out, 413, "too_large", "at most 1048576 bytes")
    # a text with parameter values in the query: a text has none
    st, out = post(admin, raw=b"bootdelay=1\n", ctype="text/plain",
                   query="?values.ip=1.2.3.4&name=t.txt")
    check(st, out, 400, "validation", "a text or a file is written as it is")
    # multipart: JSON fields, values.* fields merged, a field that is no JSON
    boundary = "s2nbe7"

    def form(parts):
        body = b""
        for name, value, fname in parts:
            disp = f'form-data; name="{name}"' + (f'; filename="{fname}"' if fname else "")
            body += (f"--{boundary}\r\nContent-Disposition: {disp}\r\n\r\n".encode()
                     + value + b"\r\n")
        return body + f"--{boundary}--\r\n".encode()
    mp = f"multipart/form-data; boundary={boundary}"
    st, out = post(admin, raw=form([("expect", b"{nope", None),
                                    ("file", b"a=1\n", "env.txt")]), ctype=mp)
    check(st, out, 400, "validation", "expect: a JSON object")
    st, out = post(admin, raw=form([("values", b'{"ip": "1.2.3.4"}', None),
                                    ("values.gw", b"10.0.0.1", None),
                                    ("file", b"a=1\n", "env.txt")]), ctype=mp)
    check(st, out, 400, "validation", "a text or a file is written as it is")
    # with nothing wrong, a stopped mapping refuses the job (409, why: stopped)
    st, out = post(admin, raw=form([("profile", b"other", None),
                                    ("file", b"a=1\n", "env.txt")]), ctype=mp)
    check(st, out, 409, "unsupported", "the mapping is not running")
    assert out["reason"] == "stopped", out
    st, out = post(ui_admin, {"profile": "base", "values": {"ip": "1.2.3.4"}})
    check(st, out, 409, "unsupported", "Jobs can’t run on this mapping now")
    st, out = post(admin, {"profile": "base", "values": {"ip": "1.2.3.4"}},
                   path="/mappings/nope/bootenv/apply")
    check(st, out, 404, "not_found")

    # operators: saved profiles in merge mode only, ...
    for body in ({"profile": "base", "mode": "exact", "values": {"ip": "1.2.3.4"}},
                 {"profile": "base", "force": True, "values": {"ip": "1.2.3.4"}},
                 {"profile": "base", "new_board": True, "values": {"ip": "1.2.3.4"}},
                 {"profile": "base", "ram_addr": "0x1000", "values": {"ip": "1.2.3.4"}},
                 {"vars": {"a": "1"}}):
        st, out = post(op, body)
        check(st, out, 403, "forbidden", "an admin token (or the scope bootenv-apply)")
    st, out = post(ui_op, {"vars": {"a": "1"}})
    check(st, out, 403, "forbidden", "Only admins may do this")
    # ... save no text as a profile (the scope neither), ...
    st, out = post(scoped, {"vars": {"a": "1"}, "save_as_profile": "mine"})
    check(st, out, 403, "forbidden", "edited with an admin's token")
    st, out = post(ui_op, {"profile": "base", "values": {"ip": "1.2.3.4"},
                           "save_as_profile": "mine"})
    check(st, out, 403, "forbidden", "Only admins edit profiles")
    # ... and the default environment in the admin's mode
    st, out = post(op, path=f"/mappings/{B}/bootenv/apply")
    check(st, out, 409, "unsupported")
    # factory: an admin's route
    st, out = post(op, path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 403, "forbidden", "an admin token")
    st, out = post(admin, path="/mappings/nope/bootenv/factory")
    check(st, out, 404, "not_found")
    st, out = post(admin, query="?wait=99", path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 400, "validation", "wait must be")
    st, out = post(admin, raw=b"[", path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 400, "invalid_json")
    st, out = post(admin, {"force": "x"}, path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 400, "validation", "force, save, reset")
    st, out = post(admin, {"text": ""}, path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 400, "validation", "no name=value lines")
    st, out = post(admin, {"profile": "other"}, path=f"/mappings/{B}/bootenv/factory")
    check(st, out, 409, "unsupported")

    # save_as_profile: kept (an admin's) before the job is refused, its values exact
    st, out = post(admin, {"vars": {"bootcmd": "run {x}"}, "save_as_profile": "kept",
                           "profile": "other", "name": "board.env"})
    check(st, out, 409, "unsupported")
    kept = a.state.config.bootenv["profiles"]["kept"]
    assert kept["vars"] == {"bootcmd": "run {{x}}"} and kept["params"] == [], kept
    rec = audit(a, "api_bootenv_profile_add")
    assert rec[-1]["detail"] == "“kept” from board.env", rec
    assert saved(a)["bootenv"]["profiles"]["kept"]["vars"] == {"bootcmd": "run {{x}}"}
    st, out = post(admin, {"text": "a=" + "x" * 70000 + "\n", "save_as_profile": "long"})
    check(st, out, 400, "validation", "is longer than 65536 characters", path="vars.a")
    assert "long" not in a.state.config.bootenv["profiles"]
    with failing_write(a):
        st, out = post(admin, {"vars": {"a": "1"}, "save_as_profile": "never"})
        check(st, out, 409, "conflict", "No space left on device")
    assert "never" not in a.state.config.bootenv["profiles"]
    print("apply and factory: every refusal before a job, multipart and text bodies, who "
          "may, save_as_profile  OK")


def _variables_and_pull_refusals(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c
    v = f"/mappings/{B}/bootenv/vars/bootdelay"
    st, out = op.call("GET", v + "?wait=-1")
    check(st, out, 400, "validation", "wait must be")
    st, out = op.call("PUT", v, raw=b"{", headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    st, out = op.call("PUT", v, {"value": 3})
    check(st, out, 400, "validation", "value: text", path="value")
    st, out = op.call("DELETE", v, raw=b"{",
                      headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    st, out = op.call("PUT", v, {"value": "3", "save": "sometimes"})
    check(st, out, 400, "validation", "save, force, reset and ack_unsaved")
    st, out = op.call("PUT", v, {"value": "3", "force": True})
    check(st, out, 403, "forbidden", "an admin token")
    st, out = ui_op.call("POST", f"/mappings/{B}/bootenv/vars/bootdelay/read",
                         {"profile": "x"})
    check(st, out, 403, "forbidden", "Operators use the profile of the mapping's default")
    st, out = op.call("GET", v + "?profile=x")
    check(st, out, 403, "forbidden", "default environment's profile only")
    # the default's own profile is the operator's to name; an admin's any
    st, out = op.call("GET", v + "?profile=other")
    check(st, out, 409, "unsupported")
    st, out = admin.call("PUT", v + "?force=true", {"value": "3", "profile": "x"})
    check(st, out, 409, "unsupported")
    st, out = op.call("DELETE", f"/mappings/{B}/bootenv/bad;name")
    check(st, out, 400, "invalid", "is no variable name")
    st, out = op.call("PUT", v, {"value": "a\nb"})
    check(st, out, 400, "invalid", "control character")
    st, out = admin.call("GET", v + "?profile=nope")
    check(st, out, 400, "invalid", "no profile is named 'nope'")
    st, out = op.call("GET", "/mappings/nope/bootenv/vars/x")
    check(st, out, 404, "not_found")
    st, out = ui_op.call("POST", f"/mappings/{B}/bootenv/vars/bootdelay/read")
    check(st, out, 409, "unsupported", "Jobs can’t run on this mapping now")

    # a pull: its flags, its profile
    p = f"/mappings/{B}/bootenv/pull"
    st, out = op.call("POST", p + "?reset=maybe")
    check(st, out, 400, "validation", "reset and ack_unsaved: true or false")
    st, out = op.call("POST", p + "?profile=x")
    check(st, out, 403, "forbidden")
    st, out = op.call("POST", p + "?profile=other&reset=true&ack_unsaved=1")
    check(st, out, 409, "unsupported")
    st, out = ui_op.call("POST", "/mappings/nope/bootenv/pull")
    check(st, out, 404, "not_found", "No such mapping")
    st, out = view.call("GET", f"/mappings/{B}/bootenv")
    check(st, out, 403, "forbidden")
    print("variables and pulls: refusals, flags, the operator's profile  OK")


# ------------------------------------------------------------------ bulk: refusals
def _bulk_refusals(a, c):
    view, op, admin, scoped, ui_op, ui_admin = c

    def bulk(body, c=op, query=""):
        return c.call("POST", "/bootenv/apply-bulk" + query, body)
    st, out = op.call("POST", "/bootenv/apply-bulk", raw=b"{",
                      headers={"Content-Type": "application/json"})
    check(st, out, 400, "invalid_json")
    st, out = bulk({"profile": "base", "mappings": [A]}, query="?wait=1000")
    check(st, out, 400, "validation", "wait must be")
    st, out = bulk({"text": ""})
    check(st, out, 400, "validation", "no name=value lines")
    st, out = bulk({"profile": "base", "mode": "exact", "mappings": [A]})
    check(st, out, 403, "forbidden")
    for body, why in (
            ({"profile": "base", "mappings": "map_a"}, "must be a list of mapping ids"),
            ({"profile": "base", "mappings": [1]}, "must be a list of mapping ids"),
            ({"profile": "base", "targets": [{"values": {}}]}, "targets[0]"),
            ({"profile": "base", "targets": ["map_a"]}, "targets[0]"),
            ({"profile": "base"}, "give targets, csv or mappings"),
            ({"profile": "base", "csv": "serial#,ip\nS1,10.0.0.1\n"},
             "a CSV by serial# needs the mappings"),
            ({"profile": "base", "csv": "mapping,ip\nnope,10.0.0.1\n"},
             "no mapping has the id or name 'nope'"),
            ({"profile": "base", "csv": "mapping,zz\na,1\n"}, "not a parameter: zz"),
            ({"profile": "base", "csv": ""}, "is empty"),
            ({"profile": "base", "csv": "ip\n1\n"}, "needs a column named"),
            ({"profile": "base", "csv": "serial#,ip\n,10.0.0.1\n", "mappings": [A]},
             "row 2: no serial#"),
            ({"profile": "base", "csv": "serial#,ip\nS1,1.1.1.1\nS1,1.1.1.2\n",
              "mappings": [A]}, "the serial# 'S1' is listed twice"),
            ({"profile": "base", "csv": "mapping,ip\n" + "x" * 70000 + "\n"},
             "has a line longer than")):
        st, out = bulk(body)
        check(st, out, 400, "validation", why)
    # every target checked first: rows with the mapping and why
    st, out = bulk({"profile": "base", "targets": [
        {"mapping": A, "values": {"ip": "10.0.0.2"}}, {"mapping": "nope"},
        {"mapping": A, "values": {"ip": "10.0.0.3"}}, {"mapping": B}]})
    check(st, out, 400, "invalid", "some mappings or values are not right")
    assert [(r["row"], r["mapping"]) for r in out["rows"]] == [
        (1, "nope"), (2, A), (3, B)], out
    assert "listed twice" in out["rows"][1]["error"], out
    assert "values.ip" in out["rows"][2]["error"], out
    st, out = bulk({"profile": "base", "mappings": []})
    check(st, out, 400, "validation", "give targets, csv or mappings")
    st, out = bulk({"profile": "base", "mappings": [f"m{i}" for i in range(300)]})
    check(st, out, 400, "invalid", "at most 256 mappings at once")
    # the default environment of each: B has none
    st, out = bulk({"default": True, "mappings": [A, C]})
    check(st, out, 400, "invalid")
    assert out["rows"] == [{"row": 1, "mapping": C, "error":
                            "this mapping has no default environment"}], out
    # by serial#: every row's values checked against the profile first
    st, out = bulk({"profile": "base", "csv": "serial#,ip\nS1,nope\n", "mappings": [A]})
    check(st, out, 400, "invalid")
    assert "serial S1.ip" in out["rows"][0]["error"], out
    # nothing wrong: the mappings are stopped, so each job is refused, and listed
    # (a mapping by its name or its id)
    st, out = bulk({"profile": "base", "csv": "mapping;ip\na;10.0.0.4\nmap_b;10.0.0.5\n"},
                   query="?wait=5")
    assert st == 200 and out["bulk"]["state"] == "done", (st, out)
    jobs = out["bulk"]["jobs"]
    assert [(j["mapping"], j["state"]) for j in jobs] == [(A, "failed"), (B, "failed")]
    assert all(j["result"]["reason"] == "unsupported" for j in jobs), jobs
    assert out["status_url"] == f"/api/v1/bootenv/bulks/{out['bulk']['id']}", out
    st, again = op.call("GET", f"/bootenv/bulks/{out['bulk']['id']}")
    assert st == 200 and again["id"] == out["bulk"]["id"], again
    st, again = op.call("POST", f"/bootenv/bulks/{out['bulk']['id']}/stop")
    assert st == 200 and again["state"] == "done", again
    st, again = op.call("POST", "/bootenv/bulks/nope/stop")
    check(st, again, 404, "not_found", "no bootloader job has this id")
    st, out = ui_op.call("POST", "/bootenv/apply-bulk", {
        "default": True, "csv": "serial#\nS1\n", "mappings": [A]})
    assert st == 200 and out["status_url"].startswith("/api/bootenv/bulks/"), out
    assert out["bulk"]["jobs"][0]["result"]["reason"] == "unsupported", out
    st, out = op.call("GET", "/bootenv/mappings")
    assert out["mappings"][0] == {"id": A, "name": "a", "supported": False,
                                  "reason": "stopped", "default": "base",
                                  "default_mode": None,
                                  "bootloader": {"type": "uboot", "status": "unread"}}, out
    rec = audit(a, "bootenv_bulk")
    assert rec and rec[-1]["detail"].startswith("Return to the default environment on 1"), rec
    assert [r["action"] for r in audit(a) if "bulk" in r["action"]] == [
        "api_bootenv_bulk", "bootenv_bulk"]
    print("bulk: bodies, CSV by mapping and by serial#, rows checked first, refused jobs "
          "listed  OK")


EDITING = {"profiles": {"base": {"vars": {"bootdelay": "3", "ipaddr": "{ip}", "gw": "{gw}"},
                                 "params": [{"name": "ip", "kind": "ipv4"},
                                            {"name": "gw", "kind": "ipv4",
                                             "default": "10.0.0.1"}]}},
           "mappings": {B: {"profile": "gone"}}}
APPLYING = {"profiles": {"base": {"vars": {"bootdelay": "3", "ipaddr": "{ip}"},
                                  "params": [{"name": "ip", "kind": "ipv4"}]},
                         "other": {"vars": {"bootdelay": "1"}},
                         "x": {"vars": {}}},
            # (3.8.0: U-Boot boards — a mapping without a board has no bootloader)
            "mappings": {A: {"profile": "base", "values": {"ip": "10.0.0.1"},
                             "board": board()},
                         B: {"profile": "other", "board": board()},
                         C: {"profile": "", "board": board()}}}


def test_editing():
    """Profiles, snapshots, differences, previews, settings and default environments
    (one server: _defaults changes a profile, so it goes last)."""
    with App(config(bootenv=EDITING)) as a:
        c = clients(a)
        for part in (_snapshots_and_diff, _profiles, _profile_from_snapshot,
                     _preview_and_settings, _defaults):
            part(a, c)


def test_refusals_before_a_job():
    """Applies, factory resets, single variables, pulls and bulks refused before any job
    (no mapping runs: a job that may start is refused as unsupported)."""
    with App(config(bootenv=APPLYING)) as a:
        c = clients(a)
        for part in (_apply_refusals, _variables_and_pull_refusals, _bulk_refusals):
            part(a, c)


# ------------------------------------------------------------------ power-on requests
class FakePDU:
    """A PDU's HTTP API on 127.0.0.1 (a free port): answers `status` to every request and
    records (method, path, body)."""

    def __init__(self):
        self.status = 200
        self.seen = []
        pdu = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                pdu.seen.append((self.command, self.path, self.rfile.read(n).decode()))
                self.send_response(pdu.status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_POST = do_GET = do_PUT = _any

            def log_message(self, *args):
                pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def two_step(pdu, on_path):
    """A board's two-step webhook reset (its settings as a 3.7 profile had them)."""
    return {"vars": {}, "options": {"reset": {"method": "webhook", "webhook_mode": "two_step",
                                              "off_s": 0}},
            "credentials": {"webhook_off_url": pdu.url("/off"),
                            "webhook_on_url": pdu.url(on_path)}}


def keep_record(a, mid, pdu, on_path, profile="two"):
    """A two-step reset's power-on record, as one left by a reset whose power-on request
    was not answered (pinned to `on_path`)."""
    on = resetq.HookRequest(step="on", url=pdu.url(on_path), method="POST", body="")
    off = resetq.HookRequest(step="off", url=pdu.url("/off"), method="POST", body="")
    record = resetq.record_of(mapping=mid, mapping_name=mid[4:], profile=profile, values={},
                              on=on, outlet=resetq.outlet_of([off, on]), job="j0", by="x")
    record["state"] = "pending"
    a.state.bootenv.power.store.arm(mid, record)
    return record


def wait_for(a, cond, timeout=10.0, what="the condition"):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, f"{what} did not happen within {timeout} s"
        a.loop.run_until_complete(asyncio.sleep(0.05))


def test_power_on_requests():
    pdu = FakePDU()
    try:
        with App(config(bootenv={"profiles": {"two": {"vars": {}}}, "mappings": {
                A: {"profile": "", "board": board_of(two_step(pdu, "/on2"))}}})) as a:
            view, op, admin, scoped, ui_op, ui_admin = clients(a)
            power = a.state.bootenv.power
            path = f"/mappings/{A}/bootenv/power-on"
            st, out = admin.call("POST", path)
            check(st, out, 404, "not_found", "this mapping has no kept power-on request")
            st, out = ui_admin.call("DELETE", path + "?token=x")
            check(st, out, 404, "not_found", "no power-on request waiting")
            record = keep_record(a, A, pdu, "/on1")
            # an operator sees it is pending (no target, no token use); admins act on it
            st, out = op.call("GET", f"/mappings/{A}/bootenv/default")
            pend = out["power_on_pending"]
            assert pend["state"] == "pending" and "target" not in pend, pend
            assert pend["current_differs"].startswith(
                "its mapping's bootloader settings now resolve to another request (the same "
                "PDU"), pend
            for c, m in ((op, "POST"), (scoped, "POST"), (op, "DELETE")):
                st, out = c.call(m, path + "?token=x")
                check(st, out, 403, "forbidden")
            st, out = admin.call("POST", path, raw=b"{",
                                 headers={"Content-Type": "application/json"})
            check(st, out, 400, "invalid_json")
            st, out = admin.call("POST", path, {"use_current": "yes"})
            check(st, out, 400, "validation", "use_current: true or false", path="use_current")
            st, out = admin.call("POST", path, {"use_current": True})
            check(st, out, 400, "validation", "needs the token and the expect digest")
            st, out = admin.call("GET", f"/mappings/{A}/bootenv/default")
            pend = out["power_on_pending"]
            assert pend["token"] == record["token"] and pend["current_digest"], pend
            assert pend["request_shown"]["url"] == f"http://127.0.0.1:{pdu.port}/…", pend
            # a stale view: another digest, another token
            st, out = admin.call("POST", path, {"use_current": True, "token": record["token"],
                                                "expect": "0" * 16})
            check(st, out, 409, "changed", "the bootloader settings changed since the page "
                                           "showed them")
            assert out["power_on_pending"]["token"] == record["token"], out
            st, out = admin.call("POST", path, {"use_current": True, "token": "old",
                                                "expect": pend["current_digest"]})
            check(st, out, 409, "changed", "replaced meanwhile")
            # the PDU answers 500: not sent, still pending (retried in the background)
            pdu.status = 500
            st, out = admin.call("POST", path)
            assert st == 200 and out["sent"] is False and out["error"] == "HTTP 500", out
            assert out["power_on_pending"]["tries"] == 1, out
            assert pdu.seen[-1][:2] == ("POST", "/on1"), pdu.seen
            # re-targeted to the board settings' current request, then answered
            pdu.status = 200
            st, out = admin.call("POST", path, {"use_current": True, "token": record["token"],
                                                "expect": pend["current_digest"]})
            target = f"http://127.0.0.1:{pdu.port}"
            assert st == 200 and out["sent"] is True and out["status"] == 200, out
            assert out["retargeted"] == {"from": target, "to": target}, out
            assert out["power_on_pending"] is None and power.store.get(A) is None, out
            assert pdu.seen[-1][:2] == ("POST", "/on2"), pdu.seen
            acts = [(r["action"], r["detail"]) for r in audit(a) if "power_on" in r["action"]]
            assert acts[0] == ("api_bootenv_power_on_retry", "a: not answered (HTTP 500)"), acts
            assert acts[1][0] == "api_bootenv_power_on_retarget", acts
            assert acts[2] == ("api_bootenv_power_on_retry", "a: answered HTTP 200"), acts

            # no answer within the route's 60 s (the try goes on in the background)
            keep_record(a, A, pdu, "/on2")
            with mock.patch.object(power, "retry", side_effect=asyncio.TimeoutError):
                st, out = ui_admin.call("POST", path)
            assert st == 200 and out["sent"] is False, out
            assert out["error"].startswith("no answer within 60 s"), out
            # cancelled: the token is needed; a store that can't be written: 500
            st, out = admin.call("DELETE", path)
            check(st, out, 400, "validation", "token: the record's token", path="token")
            token = power.store.get(A)["token"]
            st, out = admin.call("DELETE", path + "?token=other")
            check(st, out, 409, "changed")
            power.store.transient = True   # (as after a read error: nothing is written)
            try:
                st, out = admin.call("DELETE", path + f"?token={token}")
                check(st, out, 500, "not_saved", "the power-on store could not be written")
            finally:
                power.store.transient = False
            st, out = admin.call("DELETE", path + f"?token={token}")
            assert st == 200 and out == {"mapping": A, "power_on_pending": None,
                                         "cancelled": True}, out
            assert power.store.get(A) is None
            rec = audit(a, "api_bootenv_power_on_cancel")
            assert rec and rec[-1]["detail"] == "a: an admin checked the board's power", rec

            # the alarm of a store that can't be read at all: not acknowledged (409) until
            # it can be read again; then nothing is left to acknowledge (404)
            st, out = admin.call("DELETE", "/bootenv/power-on/unreadable")
            check(st, out, 404, "not_found", "nothing to acknowledge")
            store = power.store
            os.makedirs(store.path, exist_ok=True)   # (a folder where the file should be)
            try:
                a.loop.run_until_complete(asyncio.to_thread(store.load))
                assert store.transient and "could not be read" in store.unreadable
                st, out = op.call("GET", "/bootenv/settings")
                assert "could not be read" in out["power_store_unreadable"], out
                st, out = admin.call("DELETE", "/bootenv/power-on/unreadable")
                check(st, out, 409, "busy", "can't be read at all")
            finally:
                shutil.rmtree(store.path, ignore_errors=True)
            assert a.loop.run_until_complete(asyncio.to_thread(store.reload)) is True
            assert store.unreadable == "" and not store.transient
            st, out = ui_admin.call("DELETE", "/bootenv/power-on/unreadable")
            check(st, out, 404, "not_found", "the power-on store was read")
            wait_for(a, lambda: not power._loops, what="the retry loops' end")
    finally:
        pdu.close()
    print("power-on requests: sent again (500, 200), re-targeted, stale views, no answer in "
          "time, cancelled, a store that can't be written or read  OK")


# ------------------------------------------------------------------ jobs on a silent device
def test_jobs_on_a_silent_device():
    dev = FakeDevice()
    bootenv = {"profiles": {"base": {"vars": {"bootdelay": "3"}}},
               "mappings": {R: {"profile": "base", "board": board()}}}

    async def open_any(settings):
        if settings.port != f"/dev/{R}":
            raise OSError(2, f"could not open port {settings.port}")
        return await dev.open(settings)

    with App(config(extra_maps=(R,), bootenv=bootenv)) as a, \
            mock.patch.object(serial_io, "open_serial", open_any), \
            mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
        a.loop.run_until_complete(dev.start())
        a.loop.run_until_complete(a.state.supervisor.start_all(a.state.config))
        wait_for(a, lambda: dev.is_open, 15, "the port's opening")
        try:
            view, op, admin, scoped, ui_op, ui_admin = clients(a)
            # (the pages' session first: a job runs while the event loop does)
            st, out = ui_op.call("GET", "/bootenv/jobs")
            assert st == 200 and out == {"jobs": []}, out
            # a pull whose ?wait= is refused starts no job (3.7.2: it started one, then
            # answered 400), in each of its forms
            for c, method, path in ((op, "POST", f"/mappings/{R}/bootenv/pull?wait=999"),
                                    (op, "GET", f"/mappings/{R}/bootenv?wait=abc"),
                                    (ui_op, "POST", f"/mappings/{R}/bootenv/pull?wait=-1")):
                st, out = c.call(method, path)
                check(st, out, 400, "validation", "wait must be 0 to")
                assert a.state.bootenv.listing(R) == [], (path, a.state.bootenv.listing(R))
            # factory with nothing on top: the job's title says so; a second job is
            # refused while it holds the port (409 busy, naming it)
            st, out = admin.call("POST", f"/mappings/{R}/bootenv/factory")
            assert st == 202 and out["status"]["title"] == "Factory reset", (st, out)
            jid = out["job"]
            st, out2 = op.call("POST", f"/mappings/{R}/bootenv/pull")
            check(st, out2, 409, "busy")
            assert out2["job"] == jid, out2
            st, out2 = ui_op.call("POST", f"/mappings/{R}/bootenv/vars/bootdelay/read")
            check(st, out2, 409, "busy", "Another job holds the serial port")
            # the job ends: nothing answers (the board settings have no reset)
            st, out = op.call("GET", f"/bootenv/jobs/{jid}?wait=20")
            assert st == 200 and out["state"] == "failed", (st, out)
            assert out["result"]["reason"] == "no_answer", out
            st, out = op.call("GET", f"/bootenv/jobs/{jid}?wait=61")
            check(st, out, 400, "validation", "wait must be")
            st, text = op.call("GET", f"/bootenv/jobs/{jid}/transcript")
            assert st == 200 and "looking for the prompt" in text, text
            st, out = op.call("GET", "/bootenv/jobs/0000000000000000/transcript")
            check(st, out, 404, "not_found")
            st, out = op.call("POST", "/bootenv/jobs/0000000000000000/stop")
            check(st, out, 404, "not_found")
            # a bulk with a wait: the running mapping's job ran, the stopped one's refused
            st, out = op.call("POST", "/bootenv/apply-bulk?wait=20", {
                "default": True, "mappings": [R]})
            assert st == 200 and out["bulk"]["state"] == "done", (st, out)
            assert out["bulk"]["jobs"][0]["result"]["reason"] == "no_answer", out
            # a bulk stopped while its job runs
            st, out = admin.call("POST", "/bootenv/apply-bulk", {
                "profile": "base", "mappings": [R]})
            assert st == 202 and out["bulk"]["state"] == "running", (st, out)
            bid, jid = out["bulk"]["id"], out["bulk"]["jobs"][0]["id"]
            st, out = admin.call("POST", f"/bootenv/bulks/{bid}/stop")
            assert st == 200 and out["id"] == bid, (st, out)
            st, out = op.call("GET", f"/bootenv/jobs/{jid}?wait=20")
            assert st == 200 and out["state"] == "stopped", out
            assert out["result"]["detail"].startswith("stopped by admin"), out
            st, out = op.call("GET", f"/bootenv/bulks/{bid}")
            assert st == 200 and out["state"] == "done", out
            assert [j["state"] for j in out["jobs"]] == ["stopped"], out
            st, out = op.call("GET", "/bootenv/bulks/nope")
            check(st, out, 404, "not_found")
            st, out = op.call("GET", "/bootenv/mappings")
            row = next(m for m in out["mappings"] if m["id"] == R)
            assert row == {"id": R, "name": "r", "supported": True, "reason": "",
                           "default": "base", "default_mode": None,
                           "bootloader": {"type": "uboot", "status": "unread"}}, row
        finally:
            a.loop.run_until_complete(a.state.sequences.stop_all())
            a.loop.run_until_complete(dev.close())
    print("jobs on a silent device: factory, busy, waits, transcript, bulk wait and stop  OK")


def main():
    test_editing()
    test_profile_limits_and_problems()
    test_refusals_before_a_job()
    test_power_on_requests()
    test_jobs_on_a_silent_device()


if __name__ == "__main__":
    main()
