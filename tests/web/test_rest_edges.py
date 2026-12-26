"""The REST API's mapping calls at their edges (tests/_asgi.App, in this process):

  * a body that is JSON but no object (a list): 400 "object expected" for POST and PUT;
  * PUT of an id no mapping has: 404; PUT and PATCH that send back the masked secrets a
    viewer token reads ("********"): the stored MQTT client key and TLS key passwords stay;
  * a body over the size limit: 413 (PATCH, a timed capture);
  * config.json that can't be written: a save as default answers 500 save_failed (the
    change stays live), a DELETE (live) needs no write; a capture's end that can't be
    saved still ends it, with a warning;
  * an import that has to write it (a classic file's rotator becomes a port pool): 500
    save_failed too, documented, and nothing is imported;
  * a trace file that is gone between the listing and the download: 404;
  * a trace file that can't be deleted now: 409 with the error code every refusal has.

Run: python3 tests/web/test_rest_edges.py
"""
import json
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header

from ser2netweb.config import ConfigWriteError
from ser2netweb.web.api import openapi_spec
from ser2netweb.web.auth import hash_token

OP_T, ADMIN_T = "s2n_edges-op", "s2n_edges-admin"
A, B = "a0000000e001", "b0000000e001"
DISK_FULL = "No space left on device (a test's disk)"
MASK = "********"
# two mappings behind a port pool, which config.json gets at once (a mapping alone is live)
CLASSIC = b"""%YAML 1.1
---
connection: &c1
  accepter: tcp,127.0.0.1,45221
  connector: serialdev,/dev/ttyS91,9600n81,local
connection: &c2
  accepter: tcp,127.0.0.1,45222
  connector: serialdev,/dev/ttyS92,9600n81,local
rotator: &r1
  accepter: tcp,127.0.0.1,45220
  connections: [ c1, c2 ]
"""


def token(tid: str, name: str, raw: str, role: str) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def config() -> dict:
    # (an account: the API answers 503 until the first-run setup made one; nobody signs in)
    nobody = f"scrypt:1024:8:1${'00' * 16}${'00' * 32}"
    return {"users": [{"username": "admin", "password_hash": nobody, "role": "admin"}],
            "api_tokens": [token("00000000000000f1", "robot", OP_T, "operator"),
                           token("00000000000000f2", "root", ADMIN_T, "admin")],
            "mappings": [{"id": A, "name": "alpha", "enabled": False,
                          "serial": {"port": "/dev/s2n-edges-a"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45201},
                          "mqtt": {"host": "broker", "password": "broker-secret",
                                   "client_key_password": "client-key-secret"}},
                         {"id": B, "name": "beta", "enabled": False,
                          "serial": {"port": "/dev/s2n-edges-b"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45202}}]}


async def _no_space(*_a, **_k):
    raise ConfigWriteError(DISK_FULL)


def call(a: App, method: str, path: str, body=None, raw: bytes | None = None,
         tok: str = OP_T, headers=None):
    hdrs = {"Authorization": f"Bearer {tok}", **(headers or {})}
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
        st, h, text = a.call(method, path, raw_body=raw, headers=hdrs)
    else:
        st, h, text = a.call(method, path, json_body=body, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def test_bodies_and_ids() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        for method, path in (("POST", "/api/v1/mappings"), ("PUT", f"/api/v1/mappings/{A}")):
            st, out, _h = call(a, method, path, [{"name": "x"}])
            assert st == 400 and out == {"error": "invalid_json",
                                         "detail": "object expected"}, (method, st, out)
        st, got, _h = call(a, "GET", f"/api/v1/mappings/{A}")
        assert st == 200
        missing = "c0000000e001"
        st, out, _h = call(a, "PUT", f"/api/v1/mappings/{missing}", {**got, "id": missing})
        assert st == 404 and out == {"error": "not_found"}, (st, out)
        # the masked secrets sent back keep the stored ones
        got["mqtt"]["client_key_password"] = MASK
        got["mqtt"]["password"] = MASK
        got["name"] = "alpha-2"
        st, out, _h = call(a, "PUT", f"/api/v1/mappings/{A}", got)
        assert st == 200, (st, out)
        m = a.state.config.get_mapping(A)
        assert m.name == "alpha-2" and m.mqtt.client_key_password == "client-key-secret" \
            and m.mqtt.password == "broker-secret", m.mqtt
        st, out, _h = call(a, "PATCH", f"/api/v1/mappings/{A}",
                           {"mqtt": {"client_key_password": MASK}, "name": "alpha-3"})
        assert st == 200, (st, out)
        assert a.state.config.get_mapping(A).mqtt.client_key_password == "client-key-secret"
        # over the size limit
        big = json.dumps({"name": "x" * (3 * 1024 * 1024)}).encode()
        for method, path in (("PATCH", f"/api/v1/mappings/{A}"),
                             ("POST", f"/api/v1/mappings/{A}/capture")):
            st, _out, _h = call(a, method, path, raw=big)
            assert st == 413, (method, path, st)
    print("REST bodies: a list for an object (400), an unknown id (404), masked secrets sent "
          "back keep the stored ones (PUT, PATCH), bodies over the limit (413)  OK")


def test_writes_that_fail() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        # a live change, then its save as default can't be written
        st, out, _h = call(a, "PATCH", f"/api/v1/mappings/{B}",
                           {"network": {"max_connections": 2}},
                           headers={"If-Match": "*"})
        assert st == 200 and out["live_change"] == "changed", out
        with mock.patch.object(a.state, "asave", _no_space):
            st, out, _h = call(a, "POST", "/api/v1/live-changes/save-default",
                               {"mappings": [B]}, tok=ADMIN_T)
            assert st == 500 and out == {"error": "save_failed", "detail": DISK_FULL}, (st, out)
            # a deletion is live (config.json keeps the mapping): it needs no write
            st, out, _h = call(a, "DELETE", f"/api/v1/mappings/{A}")
            assert st == 200 and out == {"deleted": A, "saved": False,
                                         "live_change": "removed"}, (st, out)
        assert a.state.config.get_mapping(A) is None and a.state.saved.get_mapping(A)
        st, out, _h = call(a, "GET", "/api/v1/live-changes")
        assert out["count"] == 2 and [m["id"] for m in out["mappings"]] == [B, A], out
        # a timed capture: begun, then ended while config.json can't be written
        st, out, _h = call(a, "POST", f"/api/v1/mappings/{B}/capture", {"minutes": 5})
        assert st == 200, (st, out)
        with mock.patch.object(a.state, "asave", _no_space):
            st, out, _h = call(a, "DELETE", f"/api/v1/mappings/{B}/capture")
        assert st == 200 and out["changed"] is True and DISK_FULL in out.get("warning", ""), out
    print("REST writes that fail: save as default 500 save_failed (still live), a DELETE "
          "needs none, a capture's end kept with a warning  OK")


def test_import_that_cannot_be_saved() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        st, dry, _h = call(a, "POST", "/api/v1/import?dry_run=true", raw=CLASSIC)
        assert st == 200 and dry["valid"] and len(dry["pools"]) == 1, (st, dry)
        with mock.patch.object(a.state, "asave", _no_space):
            st, out, _h = call(a, "POST", "/api/v1/import", raw=CLASSIC)
        assert st == 500 and out["error"] == "save_failed" and out["detail"] == DISK_FULL \
            and out["applied"] is False, (st, out)
        assert [m.id for m in a.state.config.mappings] == [A, B] and not a.state.config.pools
        # (a result that isn't valid is still the file's fault)
        clash = json.dumps({"mappings": [{"name": n, "enabled": False,
                                          "serial": {"port": f"/dev/s2n-{n}"},
                                          "network": {"bind_ip": "127.0.0.1", "port": 45223}}
                                         for n in ("one", "two")]}).encode()
        st, out, _h = call(a, "POST", "/api/v1/import", raw=clash)
        assert st == 400 and out["error"] == "validation" and out["applied"] is False, (st, out)
        documented = openapi_spec(None)["paths"]["/import"]["post"]["responses"]
        assert documented["500"] == {"$ref": "#/components/responses/SaveFailed"}, documented
    print("an import config.json can't be written for: 500 save_failed, nothing imported  OK")


def test_trace_gone_before_download() -> None:
    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        gone = os.path.join(a.tmp, "gone.log")
        listed = [{"name": "alpha.log", "path": gone, "size": 1, "mtime": time.time()}]
        with mock.patch.object(a.state, "trace_list", lambda mid: listed):
            st, out, _h = call(a, "GET", f"/api/v1/mappings/{A}/traces/alpha.log")
        assert st == 404 and out.get("error") == "not_found", (st, out)
        st, out, _h = call(a, "GET", f"/api/v1/mappings/{A}/traces/other.log")
        assert st == 404, st
        assert header(_h, "content-type").startswith("application/json")
    print("a trace file deleted between the listing and the download: 404  OK")


def test_trace_that_cannot_be_deleted() -> None:
    name = f"{A}-x.log"

    async def in_use(_mid, paths):   # (Windows: open for a download)
        return {p: OSError(13, "in use") for p in paths}

    with App(config()) as a:
        a.loop.run_until_complete(a.state.write_config())
        os.makedirs(a.state.traces_dir, exist_ok=True)
        with open(os.path.join(a.state.traces_dir, name), "w", encoding="utf-8") as fh:
            fh.write("x")
        left = {"id": A, "deleted": [], "failed": [{"name": name, "detail": "in use"}]}
        with mock.patch.object(a.state.supervisor, "remove_trace_files", in_use):
            st, out, _h = call(a, "DELETE", f"/api/v1/mappings/{A}/traces/{name}")
            assert st == 409 and out == {"error": "conflict", "detail": (
                f"{name} can't be deleted now: in use"), **left}, (st, out)
            # (all of them: 200, and `failed` says which are left)
            st, out, _h = call(a, "DELETE", f"/api/v1/mappings/{A}/traces")
            assert st == 200 and out == left, (st, out)
        st, out, _h = call(a, "DELETE", f"/api/v1/mappings/{A}/traces/{name}")
        assert st == 200 and out == {"id": A, "deleted": [name], "failed": []}, (st, out)
    print("a trace file that can't be deleted now: 409 with error conflict and why  OK")


def main() -> None:
    test_bodies_and_ids()
    test_writes_that_fail()
    test_import_that_cannot_be_saved()
    test_trace_gone_before_download()
    test_trace_that_cannot_be_deleted()
    print("\nPASS: the REST API's mapping calls at their edges")


if __name__ == "__main__":
    main()
