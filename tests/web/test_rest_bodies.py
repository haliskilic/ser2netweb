"""What the JSON body of a REST API call may hold (web/api.py: ApiRequest, which every
handler of /api/v1 gets), in this process (tests/_asgi.App):

  * half a surrogate pair ("\\ud83d": text cut in the middle of an emoji), in a key or in a
    value, also of a setting that is ignored: 400 naming the place, and nothing is changed -
    an answer that repeats it can't be sent, so a mapping was made or changed and the call
    answered 500 all the same; a whole emoji and the text \\ud83d itself are taken;
  * nested more than 64 levels deep: 400 invalid_json, 64 levels are taken;
  * every operation of openapi.json that takes a JSON body answers such bodies itself
    (never 500), most of them with that 400;
  * a route's own body limit holds: a smaller one (/live-changes/...) and a larger one
    (/import) than the application's;
  * POST /import: a key with half a pair is named in `warnings` by its escape, and the
    import is applied, logged and audited; a name with one is refused (400).

Run: python3 tests/web/test_rest_bodies.py
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App

from ser2netweb.config import AppConfig
from ser2netweb.web.api import API_PREFIX, LIVE_BODY_MAX, openapi_spec
from ser2netweb.web.auth import hash_token

ADMIN_T = "s2n_bodies-admin"
A, BUS = "a0000000b001", "lab00000b001"
HALF = "\ud83d"             # half of U+1F600
SMILE = "\U0001F600"
UNPAIRED = "has a character that can't be stored: an unpaired surrogate escape"


def config() -> dict:
    # (an account: the API answers 503 until the first-run setup made one; nobody signs in)
    nobody = f"scrypt:1024:8:1${'00' * 16}${'00' * 32}"
    return {"users": [{"username": "admin", "password_hash": nobody, "role": "admin"}],
            "api_tokens": [{"id": "00000000000000b1", "name": "root", "role": "admin",
                            "sha256": hash_token(ADMIN_T), "created": time.time(),
                            "expires": 0}],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "x"},
                           "bus": {"bitrate": 125000}}],
            "mappings": [{"id": A, "name": "alpha", "enabled": False,
                          "serial": {"port": "/dev/s2n-bodies-a"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45211}}]}


def new_mapping(**fields) -> dict:
    return {"name": "plc", "enabled": False, "serial": {"port": "/dev/s2n-bodies-b"},
            "network": {"bind_ip": "127.0.0.1", "port": 45212}, **fields}


def nested(levels: int) -> bytes:
    """A JSON object nested this many levels deep."""
    return b'{"x":' * levels + b"1" + b"}" * levels


def call(a: App, method: str, path: str, body=None, raw: bytes | None = None):
    """(status, the answer's JSON); an exception that left the handler: (500, its name)."""
    data = json.dumps(body).encode() if raw is None else raw
    try:
        st, _h, text = a.call(method, API_PREFIX + path, raw_body=data, headers={
            "Authorization": f"Bearer {ADMIN_T}", "Content-Type": "application/json"})
    except Exception as e:
        return 500, {"error": type(e).__name__}
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


def started(a: App) -> App:
    a.loop.run_until_complete(a.state.write_config())
    return a


def test_half_a_pair() -> None:
    with App(config()) as a:
        started(a)
        cfg = a.state.config
        before = AppConfig.to_dict(cfg)
        bus = {"name": "second", "enabled": False, "adapter": {"backend": "sim", "channel": "y"},
               "bus": {"bitrate": 125000}}
        for method, path, body, spot in (
                # keys that are no setting, which the answer's `warnings` would name
                ("POST", "/mappings", new_mapping(**{"note" + HALF: 1}), "note\\ud83d"),
                ("PATCH", f"/mappings/{A}", {"name": "renamed", HALF: 1}, "\\ud83d"),
                ("PATCH", f"/mappings/{A}", {"name": "renamed", "serial": {"k" + HALF: 1}},
                 "serial.k\\ud83d"),
                ("PUT", f"/mappings/{A}", new_mapping(**{HALF: 1}), "\\ud83d"),
                ("POST", "/can/buses", {**bus, "k" + HALF: 1}, "k\\ud83d"),
                ("PATCH", f"/can/buses/{BUS}", {"name": "renamed", HALF: 1}, "\\ud83d"),
                # values, of a setting and of something that is ignored
                ("PATCH", f"/mappings/{A}", {"name": "plc " + HALF}, "name"),
                ("POST", "/mappings", new_mapping(notes=["ok", {"x": HALF}]), "notes[1].x"),
                ("PATCH", f"/mappings/{A}", {"name": "renamed", "about": "x" * 70000 + HALF},
                 "about")):
            st, out = call(a, method, path, body)
            assert st == 400 and out == {"error": "validation", "detail": (
                f"{spot} {UNPAIRED} (\\ud800 to \\udfff).")}, (method, path, st, str(out)[:200])
        for raw in (b'{"name": "a\xed\xa0\xbd"}',        # its three bytes, not an escape
                    ('{"name": "' + HALF + '"}').encode("utf-16", "surrogatepass")):
            st, out = call(a, "PATCH", f"/mappings/{A}", raw=raw)
            assert st == 400 and out["detail"].startswith("name " + UNPAIRED), (raw, st, out)
        assert AppConfig.to_dict(cfg) == before, "a refused call changed the configuration"
        st, out = call(a, "GET", "/live-changes")
        assert st == 200 and out["count"] == 0, out

        # whole pairs (json.dumps writes two escapes), and the text \ud83d itself
        st, out = call(a, "POST", "/mappings", new_mapping(name="plc " + SMILE,
                                                           **{"note" + SMILE: 1}))
        assert st == 201 and out["name"] == "plc " + SMILE, (st, out)
        assert out["warnings"] == ["Not settings of this version, so they are ignored: note"
                                   + SMILE + "."], out["warnings"]
        st, out = call(a, "PATCH", f"/mappings/{A}", {"name": "C:\\ud83d", "serial": {}})
        assert st == 200 and out["name"] == "C:\\ud83d", (st, out)
    print("half a surrogate pair in a key or a value: 400 naming the place, nothing changed; "
          "a whole emoji is taken  OK")


def test_nesting() -> None:
    with App(config()) as a:
        started(a)
        before = AppConfig.to_dict(a.state.config)
        for levels in (65, 990, 3000):
            for method, path in (("POST", "/mappings"), ("PUT", f"/mappings/{A}"),
                                 ("PATCH", f"/mappings/{A}"), ("POST", "/can/buses"),
                                 ("PUT", f"/can/buses/{BUS}"), ("PATCH", f"/can/buses/{BUS}"),
                                 ("PUT", "/pools"), ("POST", "/live-changes/save-default"),
                                 ("POST", "/live-changes/revert")):
                st, out = call(a, method, path, raw=nested(levels))
                assert st == 400 and out == {
                    "error": "invalid_json", "detail": "nested more than 64 levels deep"}, (
                    levels, method, path, st, out)
        for path in ("/live-changes/save-default", "/live-changes/revert", "/mappings"):
            st, out = call(a, "POST", path, raw=b"[" * 100000)   # (too deep for the parser)
            assert st == 400 and out["error"] == "invalid_json", (path, st, out)
        assert AppConfig.to_dict(a.state.config) == before, "a refused call changed something"
        st, out = call(a, "PATCH", f"/mappings/{A}", raw=nested(64))
        assert st == 200 and len(out["warnings"]) == 1 and out["live_change"] is None, (st, out)
    print("a body nested more than 64 levels deep: 400 invalid_json, also where the parser "
          "gives up; 64 levels are taken  OK")


def _operations() -> list[tuple[str, str]]:
    """(method, path) of every operation of openapi.json that takes a JSON body, its path
    naming what the test's configuration has."""
    known = {"mid": A, "bid": BUS, "key": f"m-{A}", "version": "live"}
    out = []
    for path, item in openapi_spec(None)["paths"].items():
        for method, op in item.items():
            types = (op.get("requestBody") or {}).get("content", {}) \
                if method != "parameters" else {}
            if any(t.endswith("json") for t in types):
                out.append((method.upper(), re.sub(
                    r"\{(\w+)\}", lambda m: known.get(m.group(1), "x"), path)))
    return out


def test_every_operation() -> None:
    operations = _operations()
    assert len(operations) > 50, len(operations)
    with App(config()) as a:
        started(a)
        for what, raw in (("half a pair", json.dumps({"k" + HALF: HALF}).encode()),
                          ("nested", nested(3000))):
            failed, refused = [], 0
            for method, path in operations:
                st, out = call(a, method, path, raw=raw)
                refused += st == 400
                if st != 413 and (st >= 500 or not isinstance(out, dict) or "error" not in out):
                    failed.append((method, path, st, str(out)[:80]))
            assert not failed, (what, len(failed), failed)
            # (the rest: an unknown id, a bus that is not running, a small body limit)
            assert refused > len(operations) // 2, (what, refused, len(operations))
    print(f"all {len(operations)} operations with a JSON body answer half a pair and a deep "
          "nesting themselves (no 500)  OK")


def test_own_limits() -> None:
    with App(config()) as a:
        started(a)
        for path in ("/live-changes/save-default", "/live-changes/revert"):   # smaller
            st, _out = call(a, "POST", path, raw=b" " * (LIVE_BODY_MAX + 1))
            assert st == 413, (path, st)
        big = b" " * (3 << 20) + b'{"mappings": []}'                          # larger
        st, out = call(a, "POST", "/import?dry_run=true", raw=big)
        assert st == 200 and out["count"] == 0, (st, str(out)[:200])
        st, _out = call(a, "PUT", "/pools", raw=big)                          # the application's
        assert st == 413, st
    print("the body limits of the routes hold (256 KB, 2 MB, the import's own)  OK")


def test_import() -> None:
    with App(config()) as a:
        started(a)
        doc = {"mappings": [new_mapping(**{"note" + HALF: 1}, serial={
            "port": "/dev/s2n-bodies-b", "k" + HALF: 1})]}
        named = "Mapping #1 (plc): Not settings of this version, so they are ignored: " \
                "note\\ud83d, serial.k\\ud83d."
        st, out = call(a, "POST", "/import?dry_run=true", doc)
        assert st == 200 and named in out["warnings"], (st, str(out)[:300])
        assert len(a.state.config.mappings) == 1, "a dry run imported"
        st, out = call(a, "POST", "/import", doc)
        assert st == 200 and out["applied"] and named in out["warnings"], (st, str(out)[:300])
        assert [m.name for m in a.state.config.mappings] == ["alpha", "plc"]
        assert f"api: import warning: {named}" in a.lines, a.lines[-6:]
        with open(os.path.join(a.tmp, "audit.log"), encoding="utf-8") as fh:
            assert "\tapi_config_import_merge\t1 mapping" in fh.read()
        for body in ({"mappings": [new_mapping(name="x" + HALF)]},
                     {"mappings": [], "can_buses": [{"name": HALF}]}):
            st, out = call(a, "POST", "/import", body)
            assert st == 400 and out["error"] == "invalid_import" and UNPAIRED in \
                out["detail"] and "\\ud83d" in out["detail"], (st, out)
    print("import: a key with half a pair is named by its escape, the import applied, logged "
          "and audited; a name with one is refused  OK")


def main() -> None:
    test_half_a_pair()
    test_nesting()
    test_every_operation()
    test_own_limits()
    test_import()
    print("\nPASS: what the JSON body of a REST API call may hold")


if __name__ == "__main__":
    main()
