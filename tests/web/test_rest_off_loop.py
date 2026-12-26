"""The REST API's long answers are worked out off the event loop, where every bridge would
wait for them (tests/_asgi.App, in this process: its event loop runs in the main thread):

  * GET /openapi.json, which needs no token: the document is made once per base path (the
    public URL's path and "/"), in a worker thread, also when several ask for it at once;
    it is openapi_spec()'s, with the server the request came under;
  * GET /mappings: in a worker thread, a mapping's to_dict() once when it is as its default;
    each entry is what GET /mappings/{id} answers: its settings (a viewer token gets the
    secrets masked), its status, and live_change null, "changed" or "added";
  * GET /live-changes: in a worker thread, what live.live_changes() says.

Run: python3 tests/web/test_rest_off_loop.py
"""
import asyncio
import collections
import json
import os
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header

from ser2netweb import live
from ser2netweb.config import MappingConfig
from ser2netweb.web import api
from ser2netweb.web.auth import hash_token

VIEW_T, OP_T, ADMIN_T = "s2n_loop-view", "s2n_loop-op", "s2n_loop-admin"
IDS = [f"a000000{i:05x}" for i in range(12)]
BUS = "lab00000c001"
SPEC = "/api/v1/openapi.json"


def config() -> dict:
    # (an account: the API answers 503 until the first-run setup made one; nobody signs in)
    nobody = f"scrypt:1024:8:1${'00' * 16}${'00' * 32}"
    return {"users": [{"username": "admin", "password_hash": nobody, "role": "admin"}],
            "admin_ui": {"public_url": "https://gw.example.com/ser2netweb"},
            "api_tokens": [{"id": f"00000000000000c{i}", "name": role, "role": role,
                            "sha256": hash_token(tok), "created": time.time(), "expires": 0}
                           for i, (tok, role) in enumerate((
                               (VIEW_T, "viewer"), (OP_T, "operator"), (ADMIN_T, "admin")))],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "x"},
                           "bus": {"bitrate": 125000}}],
            "mappings": [{"id": mid, "name": f"line ş {i}", "enabled": False,
                          "serial": {"port": f"/dev/s2n-loop-{i}", "match": {"vid": "0403"}},
                          "network": {"bind_ip": "127.0.0.1", "port": 45300 + i},   # fixed port: disabled
                          "mqtt": {"host": "broker", "password": f"secret-{i}"}}
                         for i, mid in enumerate(IDS)]}


def call(a: App, method: str, path: str, body=None, tok: str = OP_T):
    st, h, text = a.call(method, path, json_body=body,
                         headers={"Authorization": f"Bearer {tok}"})
    assert st < 400, (method, path, st, text[:200])
    return json.loads(text), h, text


def test_openapi() -> None:
    made: list[tuple[str, threading.Thread]] = []
    real = api.openapi_spec

    def spec(admin, base=""):
        made.append((base, threading.current_thread()))
        return real(admin, base)

    async def several(a: App, path: str) -> list:
        return await asyncio.gather(*(a._call("GET", path, None, None, "10.0.0.9", "h:8080")
                                      for _ in range(5)))

    with App(config()) as a, mock.patch.object(api, "openapi_spec", spec):
        for base, path in (("", SPEC), ("/ser2netweb", "/ser2netweb" + SPEC)):
            answers = a.loop.run_until_complete(several(a, path)) + [
                a.call("GET", path) for _ in range(3)]
            for st, h, text in answers:   # (without a token)
                assert st == 200 and header(h, "content-type") == "application/json", (st, h)
                assert text == answers[0][2], "another document"
            assert json.loads(answers[0][2]) == json.loads(json.dumps(real(None, base)))
            assert json.loads(answers[0][2])["servers"] == [{"url": base + "/api/v1"}]
        assert [b for b, _t in made] == ["", "/ser2netweb"], (
            "made once per base path", [b for b, _t in made])
        assert threading.main_thread() not in [t for _b, t in made], "made on the event loop"
        # another public URL: under its path the document says so, whatever was kept
        for i in range(12):
            a.state.config.admin_ui.public_url = f"https://gw.example.com/gw{i}"
            doc = json.loads(a.call("GET", f"/gw{i}{SPEC}")[2])
            assert doc["servers"] == [{"url": f"/gw{i}/api/v1"}], doc["servers"]
    print("GET /openapi.json: made once per base path, in a worker thread; the document of "
          "openapi_spec()  OK")


class Reads:
    """Counts the to_dict() calls of the mappings, by id, and the threads they run in."""

    def __init__(self) -> None:
        self.calls: collections.Counter = collections.Counter()
        self.threads: set[threading.Thread] = set()
        self._real = MappingConfig.to_dict

    def __enter__(self) -> "Reads":
        def to_dict(m: MappingConfig) -> dict:
            self.calls[m.id] += 1
            self.threads.add(threading.current_thread())
            return self._real(m)
        self._patch = mock.patch.object(MappingConfig, "to_dict", to_dict)
        self._patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self._patch.stop()


def test_lists() -> None:
    with App(config()) as a:
        run = a.loop.run_until_complete
        run(a.state.write_config())
        run(a.state.supervisor.start_all(a.state.config))
        with Reads() as reads:
            listed, h, text = call(a, "GET", "/api/v1/mappings")
        assert [m["id"] for m in listed["mappings"]] == IDS
        assert threading.main_thread() not in reads.threads, "read on the event loop"
        assert set(reads.calls.values()) == {1}, ("to_dict() per mapping", reads.calls)
        assert header(h, "content-type") == "application/json"
        assert text == json.dumps(listed, ensure_ascii=False, separators=(",", ":")), text[:300]
        assert call(a, "GET", "/api/v1/live-changes")[0]["count"] == 0

        # live changes of every kind, and a timed capture (no live change)
        call(a, "PATCH", f"/api/v1/mappings/{IDS[2]}", {"name": "renamed"})
        call(a, "DELETE", f"/api/v1/mappings/{IDS[5]}")
        call(a, "POST", f"/api/v1/mappings/{IDS[7]}/capture", {"minutes": 5})
        added = call(a, "POST", "/api/v1/mappings", {
            "name": "new", "enabled": False, "serial": {"port": "/dev/s2n-loop-new"},
            "network": {"bind_ip": "127.0.0.1", "port": 45399}})[0]["id"]   # fixed port: disabled
        call(a, "PATCH", f"/api/v1/can/buses/{BUS}", {"name": "bench"}, tok=ADMIN_T)
        now = [m for m in IDS if m != IDS[5]] + [added]
        for tok, secret in ((OP_T, "secret-3"), (VIEW_T, "********")):
            with Reads() as reads:
                listed = call(a, "GET", "/api/v1/mappings", tok=tok)[0]["mappings"]
            assert threading.main_thread() not in reads.threads, "read on the event loop"
            assert [m["id"] for m in listed] == now, [m["id"] for m in listed]
            assert {m["id"]: m["live_change"] for m in listed if m["live_change"]} == {
                IDS[2]: "changed", added: "added"}, listed
            assert listed[3]["mqtt"]["password"] == secret, listed[3]["mqtt"]
            assert listed[7 - 1]["options"]["trace_until"] > time.time()
            for m in listed:
                one = call(a, "GET", f"/api/v1/mappings/{m['id']}", tok=tok)[0]
                assert m == one and list(m) == list(one) and m["status"]["state"] == \
                    "stopped", (m["id"], {k for k in one if one[k] != m.get(k)})

        want = live.live_changes(a.state).to_json()
        with Reads() as reads:
            doc = call(a, "GET", "/api/v1/live-changes")[0]
        assert doc == want and doc == {
            "count": 4, "mappings": [{"id": IDS[2], "name": "renamed", "change": "changed"},
                                     {"id": added, "name": "new", "change": "added"},
                                     {"id": IDS[5], "name": "line ş 5", "change": "removed"}],
            "can_buses": [{"id": BUS, "name": "bench", "change": "changed"}]}, doc
        assert threading.main_thread() not in reads.threads, "read on the event loop"
    print("GET /mappings and GET /live-changes: in a worker thread; each mapping as GET "
          "/mappings/{id} answers it  OK")


def main() -> None:
    test_openapi()
    test_lists()
    print("\nPASS: the REST API's long answers are worked out off the event loop")


if __name__ == "__main__":
    main()
