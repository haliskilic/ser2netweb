"""What the bootloader environment's and the console's calls do with requests that are not
quite right (ser2netweb/web/routes/bootenv.py, console_seq.py), in-process:

  * an apply, a factory reset or a bulk without a profile or a text that carries a field it
    has no use for (a misspelt "vars", a form's file under another name, values, another
    mode) is refused instead of writing the mapping's default environment;
  * values.* of the query count with an empty and a JSON body too;
  * an environment file that is not UTF-8 is refused, with its line;
  * a default environment and a preview check the parameters' patterns;
  * malformed values, ?transcript= counts, half a surrogate pair and a power-on store that
    can't be written are answered with why, never as a server error;
  * save_as_profile keeps texts only, within the limit of profiles;
  * a snapshot that can't be deleted is said to be there, and is not audited;
  * status_url under the public URL's path; variables with a / in their name.

Run: python3 tests/bootenv/test_bootenv_requests.py
"""
from __future__ import annotations

import os
import sys
import threading
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import board
from tests.bootenv.test_bootenv_routes import (A, ADMIN_T, B, C, OP_T, SCOPE_T, Client, audit, check,
                                               config, failing_write)

JSON = {"Content-Type": "application/json"}
APPLY = f"/mappings/{A}/bootenv/apply"
IP = {"name": "ip", "kind": "ipv4", "default": "10.0.0.1"}
HOST = {"name": "host", "pattern": "[a-z]{3}-[0-9]{2}"}


def app(**bootenv):
    bootenv.setdefault("profiles", {"site": {"vars": {"ipaddr": "{ip}"}, "params": [IP]}})
    bootenv.setdefault("mappings", {A: {"profile": "site"}, B: {"profile": "site",
                                                                "mode": "exact"}})
    return App(config(bootenv={**bootenv, "boards": {m: board() for m in (A, B, C)}}))


def form(*parts):
    """A multipart form's body and header of (name, value, file name or None)."""
    b, out = "s2nbe9", b""
    for name, value, fname in parts:
        out += (f'--{b}\r\nContent-Disposition: form-data; name="{name}"'
                + (f'; filename="{fname}"' if fname else "") + "\r\n\r\n").encode() + value + b"\r\n"
    return {"raw": out + f"--{b}--\r\n".encode(),
            "headers": {"Content-Type": f"multipart/form-data; boundary={b}"}}


def test_no_default_environment_by_mistake():
    with app() as a:
        op, admin = Client(a, OP_T), Client(a, ADMIN_T)
        for kw, name in (
                ({"body": {"variables": {"a": "1"}}}, "variables"),
                ({"body": {"values": {"ip": "10.0.0.8"}}}, "values"),
                ({"body": {"mode": "exact"}}, "mode"),
                ({"body": {"text": ["a=1"]}}, "text"),
                ({"body": {"vars": ["a=1"]}}, "vars"),
                ({"body": {"verify": True}}, "verify"),
                (form(("env", b"a=1\n", "board.env")), "env"),
                (form(("text", b"a=1", None)), "text")):
            st, out = admin.call("POST", APPLY, **kw)
            check(st, out, 400, "validation", f"there is no use for: {name}.", path=name)
        st, out = op.call("POST", APPLY + "?values.ip=10.0.0.8")
        check(st, out, 400, "validation", path="values")
        # (B's default environment is applied exactly: "merge" is not what would happen)
        st, out = op.call("POST", f"/mappings/{B}/bootenv/apply", {"mode": "merge"})
        check(st, out, 400, "validation", path="mode")
        st, out = admin.call("POST", f"/mappings/{A}/bootenv/factory",
                             **form(("env", b"a=1\n", "board.env")))
        check(st, out, 400, "validation", path="env")
        for body, name in (({"mappings": [A], "variables": {"a": "1"}}, "variables"),
                           ({"mappings": [A], "values": {"ip": "10.0.0.8"}}, "values"),
                           ({"targets": [{"mapping": A, "values": {"ip": "10.0.0.8"}}]},
                            "targets.values")):
            st, out = op.call("POST", "/bootenv/apply-bulk", body)
            check(st, out, 400, "validation", path=name)
        # what an apply of the default environment does use: taken (the mapping is stopped)
        for body in ({}, {"default": True}, {"mode": "merge", "save": False, "expect": {"serial#": "S1"},
                          "verify": "reboot", "values": {}, "profile": "", "text": None}):
            st, out = op.call("POST", APPLY, body)
            check(st, out, 409, "unsupported")
        st, out = op.call("POST", "/bootenv/apply-bulk", {"mode": "merge", "mappings": [A]})
        assert st in (200, 202), (st, out)
        st, out = op.call("POST", "/bootenv/apply-bulk", {"default": True, "mode": "exact",
                                                          "mappings": [A], "x": 1})
        assert st in (200, 202), (st, out)   # (asked for by name: as before)
    print("a request that names no profile and no text, but something else, is refused  OK")


def test_nothing_left_unread():
    """With a profile named too, what was sent as an environment and would not be read is
    refused; a file with a profile (its options) is taken."""
    with app() as a:
        admin = Client(a, ADMIN_T)
        prof = ("profile", b"site", None)
        for kw, name in ((form(prof, ("env", b"a=1\n", "board.env")), "env"),
                         (form(prof, ("text", b"a=1", None)), "text"),
                         ({"body": {"profile": "site", "text": ["a=1"]}}, "text")):
            st, out = admin.call("POST", APPLY, **kw)
            check(st, out, 400, "validation", f"{name} is not read here", path=name)
        st, out = admin.call("POST", "/bootenv/apply-bulk", {"profile": "site", "mappings": [A],
                                                             "text": 5})
        check(st, out, 400, "validation", path="text")
        st, out = admin.call("POST", APPLY, **form(prof, ("file", b"a=1\n", "board.env")))
        check(st, out, 409, "unsupported")
    print("an environment that would not be read is refused with a profile too  OK")


def test_long_texts():
    """A text at the limit does not hold the event loop, one over it is refused, and who may
    not apply one is told before it is read."""
    from ser2netweb.bootenv import envtext
    with app() as a:
        op, admin = Client(a, OP_T), Client(a, ADMIN_T)
        text = "a=1\n" * (envtext.TEXT_MAX_BYTES // 4)
        big = {"a": {"text": text + "b=1\n"}, "b": {"vars": {}}}
        check(*op.call("POST", "/bootenv/diff", big), 413, "too_large")
        real, where = envtext.parse, []

        def parse(*args):
            where.append(threading.current_thread() is threading.main_thread())
            return real(*args)

        with mock.patch.object(envtext, "parse", parse):
            st, out = op.call("POST", "/bootenv/diff", {"a": {"text": text}, "b": {"vars": {}}})
            assert st == 200 and [d["name"] for d in out["diff"]] == ["a"], (st, out)
            assert where == [False], where
            text = "a=1\n" * 50_000
            check(*op.call("POST", APPLY, {"text": text}), 403, "forbidden")
            assert where == [False], "parsed for one who may not apply it"
            check(*admin.call("POST", APPLY, {"text": text}), 409, "unsupported")
            assert where == [False, False], where
        # U-Boot's own printenv is escaped, as an apply reads it
        shown = "path=a\\\\b\n\nEnvironment size: 10/8188 bytes\n"
        st, out = op.call("POST", "/bootenv/diff", {"a": {"text": shown},
                                                    "b": {"vars": {"path": "a\\b"}}})
        assert st == 200 and out["diff"] == [], (st, out)
    print("long texts: parsed off the event loop, over the limit and without the right "
          "refused first; printenv's escapes in a difference  OK")


def test_stored_by_hand():
    """A stored profile whose options are null can be replaced from a snapshot."""
    with app(profiles={"odd": {"vars": {}, "options": None}}, mappings={}) as a:
        snap = a.state.bootenv.snapshots.save(A, "a", "pull", {"x": "1", "ver": "U-Boot"})
        st, out = Client(a, ADMIN_T).call("PUT", "/bootenv/profiles/odd",
                                          {"from_snapshot": snap["id"]})
        assert st == 200 and out["vars"] == {"x": "1"}, (st, out)
    print("a stored profile without options: replaced from a snapshot  OK")


def test_values_of_the_query():
    with app() as a:
        op, got = Client(a, OP_T), []

        async def start(mid, who, src, *, values=None, **_kw):
            from ser2netweb.sequences.jobs import JobRefused
            got.append((src.name, values))
            raise JobRefused("busy", "x")
        with mock.patch.object(a.state.bootenv, "start_apply", start):
            q = APPLY + "?profile=site&values.ip=10.0.0.77"
            op.call("POST", q)
            op.call("POST", q, {"save": False})
            op.call("POST", q, {"values": {"ip": "10.0.0.78"}})
            op.call("POST", q, {"values": None})
        assert got == [("site", {"ip": "10.0.0.77"}), ("site", {"ip": "10.0.0.77"}),
                       ("site", {"ip": "10.0.0.78"}), ("site", {"ip": "10.0.0.77"})], got
    print("values.* of the query count with any body, the body's first  OK")


def test_text_that_is_not_utf8():
    with app() as a:
        admin, ui = Client(a, ADMIN_T), Client(a, user="admin", lang="tr")
        bad = b"a=1\nhostname=caf\xe9\n"
        st, out = admin.call("POST", APPLY, **form(("file", bad, "board.env")))
        check(st, out, 400, "validation", "not UTF-8 (line 2)", path="text")
        st, out = admin.call("POST", APPLY, raw=bad, headers={"Content-Type": "text/plain"})
        check(st, out, 400, "validation", "not UTF-8 (line 2)", path="text")
        st, out = ui.call("POST", APPLY, **form(("file", bad, "board.env")))
        check(st, out, 400, "validation", "Metin UTF-8 değil (2. satır)", path="text")
        st, out = admin.call("POST", APPLY, **form(("file", "h=café\n".encode(), "b.env")))
        check(st, out, 409, "unsupported")
    print("an environment file that is not UTF-8 is refused with its line  OK")


def test_patterns():
    profiles = {"p": {"vars": {"hostname": "{host}"}, "params": [HOST]}}
    with app(profiles=profiles, mappings={}) as a:
        admin = Client(a, ADMIN_T)
        path = f"/mappings/{A}/bootenv/default"
        st, out = admin.call("PUT", path, {"profile": "p", "values": {"host": "Lab 7"}})
        check(st, out, 400, "validation", "does not match", path="values.host")
        assert A not in (a.state.config.bootenv.get("mappings") or {})
        st, out = admin.call("PUT", path, {"profile": "p", "values": {"host": "lab-07"}})
        assert st == 200, (st, out)
        st, out = admin.call("POST", "/bootenv/preview", {"profile": "p",
                                                          "values": {"host": "Lab 7"}})
        check(st, out, 400, "validation", "does not match", path="values.host")
        for values in ({}, None, {"host": ""}, {"host": "lab-07"}):
            st, out = admin.call("POST", "/bootenv/preview", {"profile": "p", "values": values})
            assert st == 200, (values, st, out)
    print("a default environment and a preview check the parameters' patterns  OK")


def test_malformed_values():
    with app() as a:
        op, admin = Client(a, OP_T), Client(a, ADMIN_T)
        for count in ("%C2%B2", "9" * 5000, "-1", "5"):   # (a superscript two)
            for path in ("/bootenv/jobs/", "/console/jobs/"):
                st, out = op.call("GET", f"{path}0000000000000000?transcript={count}")
                check(st, out, 404, "not_found")
        for body, path in (
                ({"targets": [{"mapping": A, "values": [1]}]}, "targets[0].values"),
                ({"targets": [{"mapping": A, "values": "ip=1"}]}, "targets[0].values"),
                ({"mappings": [A], "values": "ip=1"}, "values")):
            st, out = op.call("POST", "/bootenv/apply-bulk", {"profile": "site", **body})
            check(st, out, 400, "validation", path=path)
        st, out = admin.call("POST", APPLY, **form(
            ("profile", b"site", None), ("values", b"[1]", None), ("values.ip", b"1", None)))
        check(st, out, 400, "validation", "values: a JSON object", path="values")
        # half a surrogate pair: named, nothing kept
        cut = rb"\ud83d"
        for method, path, raw, where in (
                ("POST", "/bootenv/profiles", b'{"name": "s", "vars": {"a": "%s"}}', "vars.a"),
                ("POST", "/bootenv/diff", b'{"a": {"vars": {"a": "%s"}}, "b": {"vars": {}}}',
                 "a.vars.a"),
                ("PUT", f"/mappings/{A}/bootenv/default",
                 b'{"profile": "site", "expect": {"serial#": "%s"}}', "expect.serial#"),
                ("POST", "/console/library", b'{"level": "mapping", "mapping": "map_a", '
                 b'"kind": "command", "name": "%s", "text": "x"}', "name"),
                ("POST", "/console/preview",
                 b'{"sequence": {"name": "x", "steps": [{"type": "send", "text": "%s"}]}}',
                 "sequence.steps[0].text")):
            st, out = admin.call(method, path, raw=raw.replace(b"%s", cut), headers=JSON)
            check(st, out, 400, "validation", f"{where} has a character that can't be stored")
            # (the pages' own call: the same, in its words)
            st, out = Client(a, user="admin").call(method, path, raw=raw.replace(b"%s", cut),
                                                   headers=JSON)
            check(st, out, 400, "invalid_json", "half of a character", path=where)
        assert set(a.state.config.bootenv["profiles"]) == {"site"}
        st, out = admin.call("POST", "/bootenv/profiles", raw=(
            rb'{"name": "whole", "vars": {"a": "\ud83d\ude00"}}'), headers=JSON)
        assert st == 201 and out["vars"]["a"] == "\U0001f600", (st, out)
        # a power-on request sent again while its store can't be written
        power = a.state.bootenv.power
        with mock.patch.object(power.store, "get", lambda mid: {"token": "t"}), \
                mock.patch.object(power, "retry", side_effect=OSError(28, "No space left")):
            st, out = admin.call("POST", f"/mappings/{A}/bootenv/power-on")
        check(st, out, 500, "not_saved", "the power-on store could not be written")
    print("malformed values, counts and cut characters: refused with why  OK")


def test_save_as_profile():
    with app() as a:
        admin = Client(a, ADMIN_T)
        kept = a.state.config.bootenv["profiles"]
        st, out = admin.call("POST", APPLY, {"profile": "site", "save_as_profile": "copy"})
        check(st, out, 400, "validation", "save_as_profile keeps", path="save_as_profile")
        assert "copy" not in kept, kept
        with failing_write(a):
            st, out = admin.call("POST", APPLY, {"vars": {"a": "1"}, "save_as_profile": "n"})
            check(st, out, 500, "save_failed", "No space left on device")
        kept.update({f"p{i}": {"vars": {}} for i in range(199)})
        st, out = admin.call("POST", APPLY, {"vars": {"a": "1"}, "save_as_profile": "more"})
        check(st, out, 400, "validation", "At most 200 profiles")
        assert "more" not in a.state.config.bootenv["profiles"]
        # a name that is taken: 409 in the page's language too
        st, out = Client(a, user="admin", lang="tr").call("POST", "/bootenv/profiles",
                                                          {"name": "site", "vars": {}})
        check(st, out, 409, "conflict", "site")
    print("save_as_profile: texts only, at most 200, a failed write; a taken name  OK")


def test_snapshot_that_stays():
    with app() as a:
        admin, store = Client(a, ADMIN_T), a.state.bootenv.snapshots
        snap = store.save(A, "a", "pull", {"x": "1"})
        path = f"/bootenv/snapshots/{snap['id']}"
        with mock.patch.object(store, "delete", lambda sid: False):   # (its file is in use)
            st, out = admin.call("DELETE", path)
        check(st, out, 500, "save_failed", "could not be deleted")
        assert audit(a, "api_bootenv_snapshot_delete") == []
        assert admin.call("GET", path)[0] == 200
        real = store.delete
        with mock.patch.object(store, "delete", lambda sid: real(sid) and False):
            st, out = admin.call("DELETE", path)   # (another request was first)
        check(st, out, 404, "not_found")
    print("a snapshot that can't be deleted: said so, not audited  OK")


def test_addresses():
    cfg = config(bootenv={"profiles": {"site": {"vars": {"x": "1"}}}, "boards": {A: board()},
                          "mappings": {A: {"profile": "site"}}})
    cfg["admin_ui"] = {"public_url": "https://gw.example/ser2net"}
    with App(cfg) as a:
        op = Client(a, OP_T)

        def ask(method, path, body=None):
            import json
            st, _h, text = a.call(method, path, json_body=body, headers={
                **(op.headers or {}), "X-Forwarded-Host": "gw.example",
                "X-Forwarded-Proto": "https"})
            return st, json.loads(text)
        st, out = ask("POST", "/ser2net/api/v1/bootenv/apply-bulk",
                      {"default": True, "mappings": [A]})
        want = f"/ser2net/api/v1/bootenv/bulks/{out['bulk']['id']}"
        assert st == 200 and out["status_url"] == want, (st, out["status_url"])
        assert ask("GET", out["status_url"])[0] == 200
        # a name with a slash, and those of other calls, through .../vars/
        names = []
        with mock.patch.object(a.state.bootenv, "start_var", side_effect=lambda *p, **k: (
                names.append((p[2], k["op"])), a.state.bootenv._mapping("gone"))):
            for method, name in (("GET", "net/ip"), ("PUT", "net/ip"), ("DELETE", "dirty")):
                st, out = op.call(method, f"/mappings/{A}/bootenv/vars/{name}", {"value": "1"}
                                  if method == "PUT" else None)
                check(st, out, 404, "not_found", "mapping")
            for c in (op, Client(a, user="op")):
                st, out = c.call("POST", f"/mappings/{A}/bootenv/vars/net/ip/read")
                check(st, out, 404, "not_found")
            # (a token of the scope bootenv-apply reaches a single variable too)
            st, out = Client(a, SCOPE_T).call("GET", f"/mappings/{A}/bootenv/vars/x")
            check(st, out, 404, "not_found")
            assert names.pop() == ("x", "get"), names
        assert names == [("net/ip", "get"), ("net/ip", "set"), ("dirty", "delete"),
                         ("net/ip", "get"), ("net/ip", "get")], names
    print("status_url under the public URL's path; names with a slash  OK")


def main():
    test_no_default_environment_by_mistake()
    test_nothing_left_unread()
    test_long_texts()
    test_stored_by_hand()
    test_values_of_the_query()
    test_text_that_is_not_utf8()
    test_patterns()
    test_malformed_values()
    test_save_as_profile()
    test_snapshot_that_stays()
    test_addresses()
    print("\nPASS: bootloader environment requests")


if __name__ == "__main__":
    main()
