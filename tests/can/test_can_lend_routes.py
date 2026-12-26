"""Lending a CAN bus's adapter through the REST API and the bus page
(ser2netweb/web/routes/can_lend.py) at their edges, with the stand-ins of
tests/can/test_can_lend.py (hub, helper, /sys, the web app in this process):

  * POST /api/v1/can/buses/{id}/lend: a body that is no JSON 400 invalid_json, one that is
    no object 400, one over the API's limit 413; an empty body takes the defaults;
  * the address in the command lines: the listener's own, an IPv6 one without brackets, and
    for a listener on every address the host the request came to;
  * the bus page (/api/can/buses/{id}/lend): no session is refused before anything is
    read; a body over the limit 413; a body that is no JSON takes the defaults (the lease
    is made); an operator who
    does not hold the lease can't give it back (403, the page's text around the reason),
    its holder can.

Binds 127.0.0.1 (the lending listener): use the netns runner locally.
Run: python3 tests/can/test_can_lend_routes.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.can.test_can_lend import CSRF, OP_TOKEN, Lab, bus

from starlette.requests import Request

from ser2netweb.web.routes import can_lend


def _request(host: str) -> Request:
    return Request({"type": "http", "method": "GET", "scheme": "http", "path": "/",
                    "query_string": b"", "headers": [(b"host", host.encode())],
                    "server": ("127.0.0.1", 8080)})


def test_host_in_commands():
    assert can_lend._host(_request("gw.lab:8080"), "10.0.0.5") == "10.0.0.5"
    assert can_lend._host(_request("gw.lab:8080"), "fd00::5") == "fd00::5"
    for wildcard in ("0.0.0.0", "::"):
        assert can_lend._host(_request("gw.lab:8080"), wildcard) == "gw.lab"
    print("the command lines' address: the listener's (IPv6 without brackets), or the request's "
          "host for a listener on every address  OK")


def test_rest_bodies():
    with Lab(bus()) as lab:
        for raw, text in ((b"{minutes: 5}", "invalid_json"), (b"[30]", "object expected")):
            st, _h, body = lab.app.call("POST", "/api/v1/can/buses/lab/lend", raw_body=raw,
                                        headers={"Authorization": f"Bearer {OP_TOKEN}",
                                                 "Content-Type": "application/json"})
            assert st == 400 and text in body, (raw, st, body)
        st, _h, body = lab.app.call("POST", "/api/v1/can/buses/lab/lend",
                                    raw_body=b'{"x": "' + b"a" * (3 << 20) + b'"}',
                                    headers={"Authorization": f"Bearer {OP_TOKEN}",
                                             "Content-Type": "application/json"})
        assert st == 413, (st, body[:200])
        assert lab.lend.lease("lab") is None, "nothing was taken"
        st, _h, body = lab.app.call("POST", "/api/v1/can/buses/lab/lend", raw_body=b"  ",
                                    headers={"Authorization": f"Bearer {OP_TOKEN}"})
        assert st == 201 and lab.lend.lease("lab").user == "api-token:ops", (st, body)
    print("REST: no JSON 400, no object 400, over the limit 413 (nothing taken); an empty "
          "body takes the defaults  OK")


def test_page():
    with Lab(bus()) as lab:
        # no session: refused before anything is read
        st, _h, body = lab.app.call("GET", "/api/can/buses/lab/lend")
        assert st == 401 and body == '{"error":"unauthorized"}', (st, body[:200])
        assert lab.lend.lease("lab") is None
        # a body over the limit: 413, nothing taken
        op = lab.sign_in("op")
        st, _h, body = lab.app.call("POST", "/api/can/buses/lab/lend",
                                    raw_body=b'{"x": "' + b"a" * (3 << 20) + b'"}',
                                    headers={"Cookie": op, "X-CSRF-Token": CSRF,
                                             "Content-Type": "application/json"})
        assert st == 413 and lab.lend.lease("lab") is None, (st, body[:200])
        # a body that is no JSON: the defaults, the lease is made for the account
        st, _h, body = lab.app.call("POST", "/api/can/buses/lab/lend", raw_body=b"{nope",
                                    headers={"Cookie": op, "X-CSRF-Token": CSRF,
                                             "Content-Type": "application/json"})
        assert st == 201 and lab.lend.lease("lab").user == "op", (st, body[:300])
        # (an assistant that has the bus loses it: a person's action)
        acted = lab.state.desk._acted
        assert acted.pop("c-lab").how == "asked to borrow the bus's adapter" and not acted, acted
        # another operator can't give it back; its holder can
        st, ans = lab.ui(lab.sign_in("op2"), "DELETE")
        assert st == 403 and ans["error"] == "forbidden" and ans["detail"].startswith(
            "The lease can’t be given back: The adapter is lent to op") and \
            "only they or an admin can end the lease" in ans["detail"], (st, ans)
        assert lab.lend.lease("lab") is not None
        st, ans = lab.ui(op, "DELETE")
        assert st == 200 and ans["changed"] is True and lab.lend.lease("lab") is None, ans
        assert acted["c-lab"].who == "op", acted
    print("the bus page: no session refused; a body that is no JSON takes the defaults; "
          "only the holder (or an admin) gives the lease back  OK")


def main():
    test_host_in_commands()
    test_rest_bodies()
    test_page()
    print("\nPASS: lending a CAN adapter over REST and the bus page")


if __name__ == "__main__":
    main()
