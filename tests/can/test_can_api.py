"""The CAN buses' REST API (/api/v1/can, a bearer token) and its web UI twin (/api/can,
the session cookie and the CSRF header), against a real server with simulated buses
(tests/_can_server.py: two buses on one simulated bus acknowledge each other).

  * roles: no session / no token -> 401; a viewer (session or token) reads only; an
    operator starts, stops, sends, flushes, locks, changes the periodic list; only an admin
    creates, changes or deletes a bus (an operator token gets 403 there); bus settings
    for admins, and operators where the bus lets them; an expired token -> 401;
  * personal access tokens: one acts as its account with the account's role now, capped
    by the token's (op's admin-capped token acts as operator; view's operator-capped token
    stays read-only); the audit log names the account and the token; a deleted account's
    token -> 401 at once; made and revoked in Settings -> Access tokens, shown once;
  * every call: adapters (the simulated bus, used_by), list / get / create (validation,
    Location, warnings, the hub starts) / PUT / PATCH / DELETE (the hub stops; the files
    of a bus made live go, ser2netweb/live.py), start / stop / restart (enabled, live),
    status, ids, frames (after, limit,
    missed), send (one frame and a list: sent with seq and the echo's time stamps, the
    peer bus receives it; refusals listen-only, tx-disabled, id-not-allowed, bad-length,
    fd-on-classic-bus, locked; a bad body 400), the periodic list (added, sent, removed),
    settings live (wanted/actual, refused for an operator where the bus doesn't allow
    it, a bad value 400; the driver-test modes and TDC, FD off taking TDC with it, also
    as the text "false", a TDC mode alone taking the values it can't have, also in a
    PATCH; auto TDC without tdco), a classic frame with a DLC of 9..15 ("dlc": raw-dlc-off until the bus runs
    cc-len8-dlc, then received with it), flush, busrestart, lock / unlock (another user's frames are
    refused while it is held; an admin breaks it); identify (operators; a simulated
    adapter has no LED: 409 not-supported; a bad time 400); the live pcapng stream (any token or
    session: the frames from then on as pcapng; its session ends with the connection; a
    fifth one of a user 409 busy; a revoked token ends it; a stopped bus 409);
  * the web UI twin: the same answers with a session; a change without the CSRF header
    is refused; texts in the page's language;
  * /api/v1/info lists "can", /api/v1/health counts the buses, /metrics has the CAN series,
    the fleet view and the cluster payload name the CAN buses.

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_api.py
"""
from __future__ import annotations

import http.client
import io
import os
import re
import time
import urllib.parse

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_server import (ADMIN_T, EXPIRED_T, LAB, OFF, OP_T, P_GONE, P_OP, P_VIEW, PEER, QUIET,
                         VIEW_T, Api, bus, config, running, session_cookie, signed_in, until)
from tests._server import Browser, Server, free_udp_port


def frames_of(api: Api, bid: str, after: int = 0, limit: int = 1000) -> dict:
    st, out = api.get(f"/buses/{bid}/frames?after={after}&limit={limit}")
    assert st == 200, (st, out)
    return out


def last_seq(api: Api, bid: str) -> int:
    return api.get(f"/buses/{bid}/status")[1]["ring"]["last_seq"]


def pcap_open(base: str, path: str, **headers: str) -> tuple[http.client.HTTPConnection,
                                                              http.client.HTTPResponse]:
    """A GET of a live stream, its answer's head read (the body goes on)."""
    u = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port, timeout=20)
    conn.request("GET", path, headers=headers)
    return conn, conn.getresponse()


def pcap_sessions(api: Api, bid: str) -> int:
    return sum(1 for s in api.get(f"/buses/{bid}/status")[1]["sessions"] if s["kind"] == "pcap")


def pcap_part(srv: Server, viewer: Api, operator: Api) -> None:
    from ser2netweb.can import formats

    bearer = {"Authorization": f"Bearer {VIEW_T}"}
    conn, resp = pcap_open(srv.base, f"/api/v1/can/buses/{PEER}/pcap", **bearer)
    try:
        assert resp.status == 200, (resp.status, resp.read())
        assert resp.getheader("Content-Type") == "application/x-pcapng", resp.getheaders()
        assert 'filename="peer.pcapng"' in resp.getheader("Content-Disposition", "")
        until(lambda: pcap_sessions(viewer, PEER) == 1, 10, "the stream's session")
        assert operator.post(f"/buses/{LAB}/send", {"id": "321", "data": "CAFE"})[0] == 200
        data, end = b"", time.monotonic() + 20
        while time.monotonic() < end:
            data += resp.read1(65536)
            got = [r.frame for r in formats.read_frames(io.BytesIO(data), "pcapng")]
            if any(f.can_id == 0x321 and f.data == b"\xca\xfe" for f in got):
                break
        else:
            raise AssertionError(f"no frame 321 in the stream ({len(data)} bytes)")
        assert data[:4] == b"\x0a\x0d\x0d\x0a", data[:16]
    finally:
        conn.close()
    until(lambda: pcap_sessions(viewer, PEER) == 0, 15, "the stream's session to end")
    # the web UI twin with a session; at most four of one user; a stopped bus; no token
    cookie = {"Cookie": session_cookie(signed_in(srv.base, "view"), srv.port)}
    opened = [pcap_open(srv.base, f"/api/can/buses/{PEER}/pcap", **cookie) for _ in range(4)]
    try:
        assert [r.status for _c, r in opened] == [200] * 4, [r.status for _c, r in opened]
        conn, resp = pcap_open(srv.base, f"/api/can/buses/{PEER}/pcap", **cookie)
        body = resp.read()
        conn.close()
        assert resp.status == 409 and b'"reason":"busy"' in body, (resp.status, body)
        conn, resp = pcap_open(srv.base, f"/api/v1/can/buses/{PEER}/pcap", **bearer)
        assert resp.status == 200, "another user's limit"
        conn.close()
    finally:
        for c, _r in opened:
            c.close()
    until(lambda: pcap_sessions(viewer, PEER) == 0, 15, "the four streams' sessions to end")
    conn, resp = pcap_open(srv.base, f"/api/can/buses/{PEER}/pcap", **cookie)
    assert resp.status == 200, "the closed ones no longer count"
    conn.close()
    # a revoked token ends its stream (checked as the native stream checks it)
    conn, resp = pcap_open(srv.base, f"/api/v1/can/buses/{PEER}/pcap",
                           Authorization=f"Bearer {P_VIEW}")
    try:
        assert resp.status == 200 and resp.read1(65536)[:4] == b"\x0a\x0d\x0d\x0a"
        st, _h, page = signed_in(srv.base, "admin").post("/settings/access-tokens/revoke",
                                                         {"id": "00000000000000b2"})
        assert st == 200 and "revoked" in page, st
        end = time.monotonic() + 15
        while resp.read1(65536):
            assert time.monotonic() < end, "the stream of a revoked token goes on"
    finally:
        conn.close()
    st, out = viewer.get(f"/buses/{OFF}/pcap")
    assert st == 409 and out["reason"] == "stopped", (st, out)
    assert viewer.get("/buses/nosuchbus/pcap")[0] == 404
    assert Api(srv.base).get(f"/buses/{PEER}/pcap")[0] == 401
    until(lambda: pcap_sessions(viewer, PEER) == 0, 15, "every stream's session to end")
    print("pcapng stream: a token's or a session's, the frames from then on, its session "
          "ends with the connection, four per user, a revoked token ends it, a stopped bus "
          "409  OK")


def test_all() -> None:
    cfg = config(cluster={"enabled": True, "key": "can-e2e-cluster-key",
                          "discovery_port": free_udp_port("")})
    with Server(cfg) as srv:
        try:
            _all(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def _all(srv: Server) -> None:
    base = srv.base
    viewer, operator, admin = Api(base, VIEW_T), Api(base, OP_T), Api(base, ADMIN_T)
    for bid in (LAB, PEER, QUIET):
        running(admin, bid)

    # ---------------------------------------------------------------- roles
    st, out = Api(base).get("/buses")
    assert st == 401 and out["error"] == "unauthorized", (st, out)
    st, out = Api(base, EXPIRED_T).get("/buses")
    assert st == 401 and out["detail"] == "API token expired", (st, out)
    st, out = Api(base, "s2n_not-a-token").get("/buses")
    assert st == 401, st
    st, out = viewer.get("/buses")
    assert st == 200 and [b["id"] for b in out["buses"]] == [LAB, PEER, QUIET, OFF], out
    lab = next(b for b in out["buses"] if b["id"] == LAB)
    assert lab["name"] == "lab" and lab["status"]["state"] == "running", lab
    assert lab["adapter"]["backend"] == "sim" and "sessions" in lab["status"], lab
    off = next(b for b in out["buses"] if b["id"] == OFF)
    assert off["status"]["state"] == "stopped" and off["enabled"] is False, off
    for path, body in (("/buses", {"name": "x"}), (f"/buses/{LAB}/send", {"id": "123"}),
                       (f"/buses/{LAB}/start", {}), (f"/buses/{LAB}/lock", {})):
        st, out = viewer.post(path, body)
        assert st == 403 and out["error"] == "forbidden", (path, st, out)
    st, out = operator.post("/buses", {"name": "nope", "adapter": {"backend": "sim",
                                                                    "channel": "x"}})
    assert st == 403 and out["detail"] == "an admin token is needed", (st, out)
    for method in ("put", "patch"):
        st, out = getattr(operator, method)(f"/buses/{LAB}", {"name": "nope"})
        assert st == 403, (method, st, out)
    assert operator.delete(f"/buses/{LAB}")[0] == 403
    st, out = viewer.get("/buses/nosuchbus")
    assert st == 404 and out["error"] == "not_found", (st, out)
    print("roles: no or an expired token 401; viewer reads only; operator token: no bus "
          "create / change / delete (admin)  OK")

    # ---------------------------------------------------------------- personal tokens
    st, out = Api(base, P_OP).post("/buses", {"name": "nope"})
    assert st == 403 and out["error"] == "forbidden", (st, out)  # capped by op's role
    st, out = Api(base, P_OP).post(f"/buses/{LAB}/lock", {"kinds": ["tx"], "minutes": 1,
                                                          "note": "personal"})
    assert st == 200 and out["lock"]["user"] == "op", out    # acts as the account
    st, out = Api(base, P_OP).delete(f"/buses/{LAB}/lock")
    assert st == 200 and out["released"] == ["tx"], out
    st, out = Api(base, P_OP).post(f"/buses/{LAB}/start")
    assert st == 200 and out["changed"] is False, out
    st, out = Api(base, P_VIEW).post(f"/buses/{LAB}/send", {"id": "123"})
    assert st == 403 and "read-only" in out["detail"], (st, out)   # view is a viewer
    assert Api(base, P_VIEW).get("/buses")[0] == 200
    assert Api(base, P_GONE).get("/buses")[0] == 200
    b_admin = signed_in(base, "admin")
    st, _h, _body = b_admin.post("/settings/users/delete", {"username": "dora"})
    assert st == 200 and "dora" not in [u["username"] for u in srv.saved_config()["users"]]
    st, out = Api(base, P_GONE).get("/buses")
    assert st == 401 and out["error"] == "unauthorized", (st, out)
    assert [t["name"] for t in srv.saved_config()["personal_tokens"]] == ["laptop", "script"]
    # the calls name the account and the token, the bus's own records (a lock) the account
    until(lambda: "op (token:laptop)" in audit_of(srv), what="the personal token audited")
    assert re.search(r"\tcan_lock\tlab: tx for 60 s \(personal\)\top$", audit_of(srv),
                     re.M), audit_of(srv)[-600:]
    assert "api_auth_failed" in audit_of(srv)
    print("personal tokens: act as their account, capped by both roles; audited by account "
          "and name; a deleted account's tokens stop at once and are removed  OK")

    personal_tokens_in_settings(srv)

    # ---------------------------------------------------------------- adapters, CRUD
    st, out = viewer.get("/adapters")
    sim = [a for a in out["adapters"] if a["backend"] == "sim"]
    assert st == 200 and sim and sim[0]["available"] is True, out
    st, out = admin.post("/buses", {"name": "", "adapter": {"backend": "sim"}})
    assert st == 400 and out["error"] == "validation" and "name" in out["detail"], out
    st, out = admin.post("/buses", ["not an object"])
    assert st == 400 and out["error"] == "invalid_json", out
    st, out = admin.post("/buses", raw=b"{not json")
    assert st == 400 and out["error"] == "invalid_json", out
    new = bus("x", "made-by-api", channel="s2n-e2e-made", tx=False)
    st, made = admin.post("/buses", new)
    assert st == 201 and made["id"] != "x" and made["name"] == "made-by-api", made
    bid = made["id"]
    assert made["warnings"], "takes part, no transmission: the form's warning"
    running(admin, bid)
    assert any(b["id"] == bid for b in admin.get("/buses")[1]["buses"])  # (live: live.py)
    st, out = admin.patch(f"/buses/{bid}", {"notes": "patched", "tx": {"rate_limit": 5}})
    assert st == 200 and out["notes"] == "patched" and out["tx"]["rate_limit"] == 5, out
    assert out["bus"]["bitrate"] == 125000 and out["changed"] is True, out
    st, out = admin.patch(f"/buses/{bid}", {"notes": "patched"})
    assert st == 200 and out["changed"] is False, out
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"bitrate": 12}})
    assert st == 400 and out["error"] == "validation", out
    st, out = admin.put(f"/buses/{bid}", {**new, "name": "replaced"})
    assert st == 200 and out["name"] == "replaced" and out["id"] == bid, out
    assert out["notes"] == "", "PUT replaces the whole bus"
    st, out = admin.post(f"/buses/{bid}/stop")
    assert st == 200 and out["changed"] is True and out["status"]["state"] == "stopped", out
    assert admin.get(f"/buses/{bid}")[1]["enabled"] is False  # (live: ser2netweb/live.py)
    st, out = admin.post(f"/buses/{bid}/stop")
    assert st == 200 and out["changed"] is False, out
    st, out = admin.post(f"/buses/{bid}/restart")
    assert st == 409 and out["reason"] == "stopped", out
    st, out = operator.post(f"/buses/{bid}/start")
    assert st == 200 and out["changed"] is True, out
    running(admin, bid)
    st, out = operator.post(f"/buses/{bid}/restart")
    assert st == 200 and out["changed"] is True, out
    running(admin, bid)
    data = os.path.join(srv.data, "can", bid)
    assert os.path.isdir(data), data
    st, out = admin.delete(f"/buses/{bid}")
    # (live: saved false; live_change null - it was never saved as default)
    assert st == 200 and out == {"deleted": bid, "saved": False, "live_change": None}, out
    # (made through the API, so live only: nothing can bring it back, its files go too)
    assert not os.path.exists(data) and admin.get(f"/buses/{bid}")[0] == 404
    assert admin.delete(f"/buses/{bid}")[0] == 404
    audit = audit_of(srv)
    for action in ("api_can_bus_create", "api_can_bus_update", "api_can_bus_stop",
                   "api_can_bus_start", "api_can_bus_restart", "api_can_bus_delete"):
        assert action in audit, action
    print("buses: adapters, create (validation, id given by the server, warnings, started), "
          "PATCH / PUT, stop / start / restart (enabled saved), delete (files gone), "
          "audited  OK")

    # ---------------------------------------------------------------- send, frames, ids
    before = last_seq(viewer, PEER)
    st, out = operator.post(f"/buses/{LAB}/send", {"id": "123", "data": "0102", "ref": 7})
    assert st == 200, (st, out)
    (r,) = out["results"]
    assert r["result"] == "sent" and r["ref"] == 7 and r["seq"] > 0 and int(r["ts"]) > 0, r
    until(lambda: any(f["id"] == "123" and f["data"] == "0102" and not f["tx"]
                      for f in frames_of(viewer, PEER, before)["frames"]),
          what="the peer bus received it")
    echo = next(f for f in frames_of(viewer, LAB, r["seq"] - 1, 1)["frames"])
    assert echo["seq"] == r["seq"] and echo["tx"] and echo["origin"] > 0, echo
    assert echo["ts"] == r["ts"] and echo["len"] == 2, (echo, r)
    batch = [{"id": "18DAF110x", "data": "11" * 8},
             {"id": "7DF", "rtr": True, "len": 3},
             {"id": "124", "data": "00" * 9},          # bad-length
             {"id": "125", "fd": True, "data": "00"}]  # fd-on-classic-bus
    st, out = operator.post(f"/buses/{LAB}/send", batch)
    assert st == 200, out
    got = [x["result"] for x in out["results"]]
    assert got == ["sent", "sent", "bad-length", "fd-on-classic-bus"], out
    assert out["summary"] == {"sent": 2, "bad-length": 1, "fd-on-classic-bus": 1}, out
    st, out = operator.post(f"/buses/{PEER}/send", {"frames": [{"id": "200"}, {"id": "150"}]})
    assert [x["result"] for x in out["results"]] == ["id-not-allowed", "sent"], out
    st, out = operator.post(f"/buses/{QUIET}/send", {"id": "123"})
    assert out["results"][0]["result"] == "listen-only", out
    assert "only listens" in out["results"][0]["error"], out   # (a sentence with the code)
    for body, what in (({"data": "01"}, "identifier"), ({"id": "800"}, "7FF"),
                       ({"id": "123", "data": "zz"}, "hex"), ({"id": "123", "xx": 1}, "xx"),
                       ([], "1 to"), ({"id": "123", "rtr": "yes"}, "rtr")):
        st, out = operator.post(f"/buses/{LAB}/send", body)
        assert st == 400 and what in out["detail"], (body, st, out)
    st, out = operator.post(f"/buses/{OFF}/send", {"id": "123"})
    assert st == 409 and out["reason"] == "stopped", out
    st, ids = viewer.get(f"/buses/{PEER}/ids")
    row = next(x for x in ids["ids"] if x["id"] == "18DAF110x")
    assert row["count"] >= 1 and row["data"] == "11" * 8, row
    last = last_seq(viewer, PEER)
    page = frames_of(viewer, PEER, last - 2, 2)
    assert [f["seq"] for f in page["frames"]] == [last - 1, last] and page["next"] == last, page
    assert page["missed"] == 0 and frames_of(viewer, PEER, last)["frames"] == []
    for q in ("after=-1", "limit=0", "limit=10001", "after=x"):
        st, out = viewer.get(f"/buses/{PEER}/frames?{q}")
        assert st == 400 and out["error"] == "invalid_parameter", (q, out)
    print("send: one frame and a list, each with its result (sent with the echo's seq and "
          "time; refusals bad-length, fd-on-classic-bus, id-not-allowed, listen-only, "
          "stopped), the peer bus receives it; frames after/limit; ids  OK")
    pcap_part(srv, viewer, operator)

    # ---------------------------------------------------------------- the ring's missed count
    small = bus("x", "small-ring", channel="s2n-e2e")
    small["record"] = {"ring_frames": 1000}
    st, out = admin.post("/buses", small)
    assert st == 201, out
    ring = out["id"]
    running(admin, ring)
    # 1200 frames in four calls, each on the bus before the next: where timers are coarse
    # (Windows, Python 3.10) the simulated bus carries a few hundred frames a second, and
    # frames sent all at once would find the session's queue (tx.session_queue) full or
    # wait past tx.max_age_ms
    for part in range(1, 5):
        st, out = operator.post(f"/buses/{LAB}/send", [{"id": "321", "data": "%04x" % i}
                                                       for i in range(part * 300 - 300,
                                                                      part * 300)])
        assert st == 200 and set(out["summary"]) <= {"sent", "queued"}, out["summary"]
        until(lambda n=part * 300: last_seq(viewer, ring) >= n, 60, f"{part * 300} frames on "
              "the bus")
    page = frames_of(viewer, ring, 0, 10)
    assert page["first_seq"] > 1 and page["missed"] == page["first_seq"] - 1, page
    assert page["frames"][0]["seq"] == page["first_seq"], page
    assert admin.delete(f"/buses/{ring}")[0] == 200
    print("frames: what the ring no longer has after `after` is counted as missed  OK")

    # ---------------------------------------------------------------- periodic list
    st, out = operator.post(f"/buses/{LAB}/periodic", {"can_id": "1A0", "data": "AA",
                                                       "period_ms": 20, "note": "beat"})
    assert st == 201 and out["job"]["can_id"] == "1A0", out
    job = out["job"]["id"]
    stored = admin.get(f"/buses/{LAB}")[1]  # (live: ser2netweb/live.py)
    assert [j["id"] for j in stored["tx"]["periodic"]] == [job], stored["tx"]

    def sent() -> int:
        jobs = viewer.get(f"/buses/{LAB}/periodic")[1]["periodic"]
        return (jobs[0]["sent"] or 0) if jobs and jobs[0]["running"] else 0

    until(lambda: sent() >= 5, what="the periodic frame sent")
    mark = last_seq(viewer, PEER)
    until(lambda: any(f["id"] == "1A0" for f in frames_of(viewer, PEER, mark)["frames"]),
          what="the peer bus receives the periodic frame")
    for body in ({"can_id": "1A0", "period_ms": 0.01}, {"can_id": "nope"},
                 {"can_id": "1A0", "x": 1}, {"can_id": "1A0", "fd": True}):
        st, out = operator.post(f"/buses/{LAB}/periodic", body)
        assert st == 400, (body, st, out)
    st, out = operator.post(f"/buses/{PEER}/periodic", {"can_id": "300"})
    assert st == 400 and "allow_ids" in out["detail"], out
    st, out = operator.delete(f"/buses/{LAB}/periodic/{job}")
    assert st == 200 and out["deleted"] == job and out["periodic"] == [], out
    assert operator.delete(f"/buses/{LAB}/periodic/{job}")[0] == 404
    assert viewer.get(f"/buses/{LAB}/periodic")[1]["periodic"] == []
    print("periodic: added to tx.periodic, sent, received by the peer, refused when bad, "
          "removed  OK")

    # ---------------------------------------------------------------- settings
    st, out = operator.put(f"/buses/{LAB}/settings", {"restart_ms": 250})
    assert st == 200 and out["settings"]["ok"] is True, out
    assert out["settings"]["wanted"]["restart_ms"] == 250, out
    assert out["settings"]["wanted"]["bitrate"] == 125000, "the rest stays as wanted"
    st, snap = viewer.get(f"/buses/{LAB}/status")
    assert snap["settings"]["wanted"]["restart_ms"] == 250, snap["settings"]
    st, out = operator.put(f"/buses/{PEER}/settings", {"restart_ms": 250})
    assert st == 403 and out["reason"] == "not-allowed", out
    st, out = admin.put(f"/buses/{PEER}/settings", {"restart_ms": 200})
    assert st == 200 and out["settings"]["ok"] is True, out
    for body in ({"bitrate": 12}, {"nope": 1}, {"manage": False}, {"listen_only": "maybe"}):
        st, out = admin.put(f"/buses/{LAB}/settings", body)
        assert st == 400 and out["error"] == "validation", (body, out)
    print("settings: live, merged with what is wanted; operators only where the bus allows "
          "it; bad values refused  OK")
    test_modes_and_raw_dlc(srv, admin, operator, viewer)

    # ---------------------------------------------------------------- flush, busrestart, lock
    st, out = operator.post(f"/buses/{LAB}/flush")
    assert st == 200 and out["ok"] is True and "flushed" in out, out
    st, out = operator.post(f"/buses/{LAB}/busrestart")   # (it reaches the adapter)
    assert st == 409 and out["reason"] == "not-bus-off" and "bus-off" in out["detail"], out
    assert viewer.post(f"/buses/{LAB}/busrestart")[0] == 403
    st, out = operator.post(f"/buses/{LAB}/identify")   # (a simulated adapter has no LED)
    assert st == 409 and out["reason"] == "not-supported" and "no LED" in out["detail"], out
    for body in ({"seconds": 0}, {"seconds": 61}, {"seconds": "5"}, []):
        st, out = operator.post(f"/buses/{LAB}/identify", body)
        assert st == 400, (body, st, out)
    assert viewer.post(f"/buses/{LAB}/identify")[0] == 403
    assert operator.post(f"/buses/{OFF}/identify")[1]["reason"] == "stopped"
    st, out = operator.post(f"/buses/{LAB}/lock", {"kinds": ["tx"], "minutes": 5,
                                                   "note": "measuring"})
    assert st == 200 and out["lock"]["user"] == "api-token:robot", out
    assert out["lock"]["until"] > time.time() + 200 and out["lock"]["note"] == "measuring"
    st, out = Api(base, P_OP).post(f"/buses/{LAB}/send", {"id": "123"})
    assert out["results"][0]["result"] == "locked", out
    st, out = Api(base, P_OP).post(f"/buses/{LAB}/lock", {"kinds": "tx"})
    assert st == 409 and out["reason"] == "locked", out
    st, out = operator.post(f"/buses/{LAB}/send", {"id": "123"})
    assert out["results"][0]["result"] == "sent", "the holder sends"
    st, out = admin.delete(f"/buses/{LAB}/lock")
    assert out["released"] == [], "not the admin's lock"
    st, out = admin.delete(f"/buses/{LAB}/lock?kinds=tx&force=true")
    assert out["released"] == ["tx"] and out["locks"] == [], out
    for body in ({"kinds": ["nope"]}, {"minutes": -1}, {"kinds": 5}):
        st, out = operator.post(f"/buses/{LAB}/lock", body)
        assert st == 400, (body, st, out)
    print("flush, busrestart (not in bus-off: the adapter says so); identify (no LED on a "
          "simulated adapter); lock: the holder sends, others are refused (locked), an admin "
          "breaks it with force  OK")

    # ---------------------------------------------------------------- the web UI twin
    web_ui(srv)

    # ---------------------------------------------------------------- info, health, metrics
    st, info = viewer.get("/api/v1/info")
    assert "can" in info["features"] and "can-send-batch" in info["features"] \
        and info["api"] == "1.15.0", info
    st, health = Api(base).get("/api/v1/health")
    assert health == {"status": "ok", "mappings": 0, "can_buses": 4}, health
    st, metrics = viewer.get("/api/v1/metrics")
    assert "ser2net_can_buses 4" in metrics, metrics[-500:]
    assert re.search(r'ser2net_can_bus_state\{bus="lab",id="lab000000001",state="running"\} 1',
                     metrics), metrics
    assert re.search(r'ser2net_can_frames_tx_total\{bus="lab",id="lab000000001"\} [1-9]',
                     metrics)
    assert re.search(r'ser2net_can_frames_rx_total\{bus="peer",id="peer00000001"\} [1-9]',
                     metrics)
    for name in ("can_link_state", "can_error_frames_total", "can_frames_dropped_total",
                 "can_bus_load_percent", "can_tec", "can_rec", "can_sessions"):
        assert f"# TYPE ser2net_{name} " in metrics, name
    page = b_admin.get("/api/cluster/status")[2]
    assert "CAN: 3/4 running" in page, page[:2000]
    log = srv.output()
    assert f"GET /api/v1/can/buses/{LAB}/status -> 200" not in log, "polls are not logged"
    assert f"POST /api/v1/can/buses/{LAB}/send -> 200 by api-token:robot" in log
    assert f"GET /api/can/buses/{LAB}/status" not in log and "POST /api/can/buses" in log
    print("info lists can, health counts the buses, /metrics has the CAN series, the fleet "
          "view names them; the polls are not logged, the changes are  OK")


def test_modes_and_raw_dlc(srv: Server, admin: Api, operator: Api, viewer: Api) -> None:
    """The driver-test modes and TDC through PUT .../settings and the bus's PATCH; a
    classic frame with a DLC of 9..15 through POST .../send ("dlc"), refused while the bus
    does not run cc-len8-dlc; the frames' "dlc"; the OpenAPI description has them."""
    # a raw DLC: refused with the reason while cc-len8-dlc is off; bad "dlc" values 400
    st, out = operator.post(f"/buses/{LAB}/send", {"id": "130", "data": "00" * 8, "dlc": 12})
    assert st == 200 and out["results"][0]["result"] == "raw-dlc-off", out
    assert "cc-len8-dlc" in out["results"][0]["error"], out
    for body, what in (({"id": "130", "data": "00" * 4, "dlc": 12}, "8 data bytes"),
                       ({"id": "130", "data": "00" * 8, "dlc": 16}, "dlc must be a whole"),
                       ({"id": "130", "data": "0102", "dlc": 3}, "dlc is 3"),
                       ({"id": "130", "rtr": True, "len": 8, "dlc": 9}, "8 data bytes"),
                       ({"id": "130", "fd": True, "data": "00" * 8, "dlc": 9}, "DLC 8"),
                       ({"id": "130", "data": "00", "dlc": True}, "dlc must be")):
        st, out = operator.post(f"/buses/{LAB}/send", body)
        assert st == 400 and what in out["detail"], (body, st, out)
    st, out = operator.post(f"/buses/{LAB}/send", {"id": "131", "data": "0102", "dlc": 2})
    assert out["results"][0]["result"] == "sent", out
    # cc-len8-dlc on both ends: the DLC goes through, and the frames say so
    for bid, who in ((LAB, operator), (PEER, admin)):
        st, out = who.put(f"/buses/{bid}/settings", {"cc_len8_dlc": True})
        assert st == 200 and out["settings"]["ok"] and \
            out["settings"]["actual"]["cc_len8_dlc"], out
    mark = last_seq(viewer, PEER)
    st, out = operator.post(f"/buses/{LAB}/send", {"id": "132", "data": "11" * 8, "dlc": 13})
    assert out["results"][0]["result"] == "sent", out
    echo = frames_of(viewer, LAB, out["results"][0]["seq"] - 1, 1)["frames"][0]
    assert (echo["len"], echo["dlc"], echo["tx"]) == (8, 13, True), echo
    until(lambda: any(f["id"] == "132" and f["dlc"] == 13 and f["len"] == 8
                      for f in frames_of(viewer, PEER, mark)["frames"]),
          what="the peer receives DLC 13")
    assert frames_of(viewer, PEER, mark)["frames"][-1]["dlc"] == 13
    # the test modes and TDC live; a contradiction 400; FD off takes TDC with it
    st, out = admin.put(f"/buses/{LAB}/settings", {"loopback": True, "presume_ack": True,
                                                   "triple_sampling": True})
    s = out["settings"]
    assert st == 200 and s["ok"] and s["actual"]["loopback"] and s["actual"]["presume_ack"], out
    for body, what in (({"tdc_mode": "auto", "tdco": 10}, "CAN FD setting"),
                       ({"fd": True, "data_bitrate": 1000000, "tdc_mode": "manual",
                         "tdco": 10}, "Manual TDC needs tdcv"),
                       ({"fd_non_iso": True}, "non-ISO")):
        st, out = admin.put(f"/buses/{LAB}/settings", body)
        assert st == 400 and what in out["detail"], (body, out)
    st, out = admin.put(f"/buses/{LAB}/settings", {"fd": True, "data_bitrate": 1000000,
                                                   "fd_non_iso": True, "tdc_mode": "manual",
                                                   "tdcv": 12, "tdco": 30, "loopback": False,
                                                   "presume_ack": False})
    s = out["settings"]
    assert st == 200 and s["ok"] and not s["differs"], out
    assert (s["actual"]["tdc_mode"], s["actual"]["tdcv"], s["actual"]["tdco"],
            s["actual"]["fd_non_iso"]) == ("manual", 12, 30, True), s["actual"]
    # a change of the TDC mode alone (as the Settings tab sends it, without the fields it
    # hides): the values that mode can't have go back to 0, the others stay
    st, out = admin.put(f"/buses/{LAB}/settings", {"tdc_mode": "auto"})
    s = out["settings"]
    assert st == 200 and s["ok"] and not s["differs"], out
    assert (s["wanted"]["tdc_mode"], s["wanted"]["tdcv"], s["wanted"]["tdco"]) == (
        "auto", 0, 30), s["wanted"]
    st, out = admin.put(f"/buses/{LAB}/settings", {"tdc_mode": "off"})
    s = out["settings"]
    assert st == 200 and s["ok"], out
    assert (s["wanted"]["tdc_mode"], s["wanted"]["tdco"]) == ("off", 0), s["wanted"]
    # auto without tdco: the driver computes it (the simulated bus takes it as it is)
    st, out = admin.put(f"/buses/{LAB}/settings", {"tdc_mode": "auto", "tdcv": 0, "tdco": 0})
    s = out["settings"]
    assert st == 200 and s["ok"] and not s["differs"], out
    assert (s["wanted"]["tdc_mode"], s["wanted"]["tdco"], s["actual"]["tdc_mode"]) == (
        "auto", 0, "auto"), s
    st, out = admin.put(f"/buses/{LAB}/settings", {"tdc_mode": "auto", "tdcf": 4})
    assert st == 400 and "needs tdco" in out["detail"], out
    st, out = admin.put(f"/buses/{LAB}/settings", {"fd": "false"})
    s = out["settings"]
    assert st == 200 and s["ok"], out
    assert (s["wanted"]["tdc_mode"], s["wanted"]["tdco"], s["wanted"]["fd_non_iso"]) == (
        "", 0, False), s["wanted"]
    # another bit rate: the time segments of the old one, which would decide, go back to 0
    before = s["wanted"]
    seg = {"tq": 100, "prop_seg": 13, "phase_seg1": 16, "phase_seg2": 10}
    rate = {"bitrate": 250000, "sample_point": 0.0, "sjw": 0}
    st, out = admin.put(f"/buses/{LAB}/settings", {**rate, **seg})
    assert st == 200 and out["settings"]["wanted"]["tq"] == 100, out
    st, out = admin.put(f"/buses/{LAB}/settings", {"bitrate": 250000, "restart_ms": 200})
    assert out["settings"]["wanted"]["tq"] == 100, "the rate it has: they stay"
    st, out = admin.put(f"/buses/{LAB}/settings", {"bitrate": before["bitrate"]})
    assert st == 200 and [out["settings"]["wanted"][k] for k in seg] == [0] * 4, out
    st, out = admin.put(f"/buses/{LAB}/settings", {k: before[k] for k in (*rate, "restart_ms")})
    assert st == 200, out
    since = admin.get(f"/buses/{LAB}/status")[1]["since"]
    assert admin.get(f"/buses/{LAB}/frames")[1]["since"] == since
    for bid in (LAB, PEER):   # (as they were)
        st, out = admin.put(f"/buses/{bid}/settings", {"cc_len8_dlc": False,
                                                       "triple_sampling": False})
        assert st == 200 and out["settings"]["ok"], out
    # the stored bus: the fields read and written; a PATCH that switches FD off
    tdc = bus("x", "tdc-bus", channel="s2n-e2e-tdc")
    tdc["bus"].update(fd=True, data_bitrate=2000000, fd_non_iso=True, tdc_mode="auto",
                      tdco=24, cc_len8_dlc=True)
    st, out = admin.post("/buses", tdc)
    assert st == 201 and out["bus"]["tdc_mode"] == "auto" and out["bus"]["tdco"] == 24, out
    bid = out["id"]
    # the bus form's TDC mode alone (it hides tdcv for auto, all three for the driver's
    # choice and off): the values the mode can't have back to 0
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"tdc_mode": "manual", "tdcv": 9,
                                                    "tdco": 20, "tdcf": 30}})
    assert st == 200 and out["bus"]["tdcv"] == 9, out
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"tdc_mode": "auto"}})
    assert st == 200, out
    assert (out["bus"]["tdcv"], out["bus"]["tdco"], out["bus"]["tdcf"]) == (0, 20, 30), out
    for mode in ("", "off"):
        st, out = admin.patch(f"/buses/{bid}", {"bus": {"tdc_mode": mode}})
        assert st == 200 and (out["bus"]["tdc_mode"], out["bus"]["tdco"],
                              out["bus"]["tdcf"]) == (mode, 0, 0), (mode, out)
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"tdc_mode": "auto", "tdco": 24}})
    assert st == 200, out
    # FD off, also as the text "false" the config reader takes, takes TDC with it
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"fd": "false"}})
    assert st == 200, out
    assert (out["bus"]["fd"], out["bus"]["fd_non_iso"], out["bus"]["tdc_mode"],
            out["bus"]["tdco"]) == (False, False, "", 0), out["bus"]
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"fd": True, "fd_non_iso": True,
                                                    "tdc_mode": "auto", "tdco": 24}})
    assert st == 200, out
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"fd": False}})
    assert st == 200, out
    assert (out["bus"]["fd_non_iso"], out["bus"]["tdc_mode"], out["bus"]["tdco"],
            out["bus"]["cc_len8_dlc"]) == (False, "", 0, True), out["bus"]
    st, out = admin.patch(f"/buses/{bid}", {"bus": {"tdc_mode": "auto", "tdco": 5}})
    assert st == 400 and "CAN FD setting" in out["detail"], out
    assert admin.delete(f"/buses/{bid}")[0] == 200
    # the OpenAPI description
    st, spec = viewer.get("/api/v1/openapi.json")
    assert st == 200, st
    schemas = spec["components"]["schemas"]
    for name in ("BusSettings", "CanBusSettings"):
        props = schemas[name]["properties"]
        assert props["tdc_mode"]["enum"] == ["", "auto", "manual", "off"], props["tdc_mode"]
        for key in ("fd_non_iso", "cc_len8_dlc", "loopback", "presume_ack",
                    "triple_sampling", "tdcv", "tdco", "tdcf"):
            assert key in props and props[key]["description"], (name, key)
    assert "dlc" in schemas["CanOutgoing"]["properties"] and \
        "dlc" in schemas["CanFrame"]["properties"]
    print("test modes and TDC: live through PUT .../settings and read back, contradictions "
          "400, FD off takes TDC and non-ISO with it (also in a PATCH); a raw DLC refused "
          "(raw-dlc-off) until both ends run cc-len8-dlc, then received with its \"dlc\"; "
          "in the OpenAPI description  OK")


def audit_of(srv: Server) -> str:
    try:
        with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def personal_tokens_in_settings(srv: Server) -> None:
    """Settings -> Access tokens: made by the account, shown once, role at most its own,
    revoked by it (an admin: anybody's); an open-access visitor has none."""
    b = signed_in(srv.base, "op2")
    st, _h, page = b.post("/settings/access-tokens", {"name": "cli", "role": "admin"})
    assert st == 400 and "your role or a lower one" in page, st
    st, _h, page = b.post("/settings/access-tokens", {"name": "cli", "role": "operator",
                                                      "expires_days": "30"})
    assert st == 200 and b.redirected == "/settings#access-tokens", st
    raw = re.search(r'token-box">(s2n_[A-Za-z0-9_\-]+)<', page).group(1)
    assert raw not in b.get("/settings")[2], "shown only once"
    st, out = Api(srv.base, raw).post(f"/buses/{LAB}/lock", {"kinds": "tx", "minutes": 1})
    assert st == 200 and out["lock"]["user"] == "op2", out
    Api(srv.base, raw).delete(f"/buses/{LAB}/lock")
    stored = next(t for t in srv.saved_config()["personal_tokens"] if t["name"] == "cli")
    assert stored["user"] == "op2" and stored["role"] == "operator" and stored["expires"] > 0
    assert raw not in open(srv.config_path, encoding="utf-8").read(), "only its hash"
    st, _h, page = b.post("/settings/access-tokens", {"name": "CLI"})
    assert st == 400 and "already" in page
    other = signed_in(srv.base, "view")
    st, _h, page = other.post("/settings/access-tokens/revoke", {"id": stored["id"]})
    assert st == 400 and "No such token" in page, "not another account's"
    admin_page = signed_in(srv.base, "admin").get("/settings")[2]
    assert "Other accounts’ tokens" in admin_page and ">cli<" in admin_page.replace(
        '<td class="mono">cli', ">cli<")
    st, _h, page = b.post("/settings/access-tokens/revoke", {"id": stored["id"]})
    assert st == 200 and "revoked" in page, st
    assert Api(srv.base, raw).get("/buses")[0] == 401
    assert "access_token_create" in audit_of(srv) and "access_token_revoke" in audit_of(srv)
    print("Settings -> Access tokens: made (role at most the account's), shown once, stored "
          "as a hash, acts as the account, revoked by it only (or an admin)  OK")


def web_ui(srv: Server) -> None:
    """/api/can: the session's role, the CSRF header, translated texts."""
    base = srv.base
    anon = Api(base, browser=Browser(base))
    st, out = anon.get("/buses")
    assert st == 401 and out == {"error": "unauthorized"}, (st, out)
    view = Api(base, browser=signed_in(base, "view"))
    op = Api(base, browser=signed_in(base, "op"))
    adm = Api(base, browser=signed_in(base, "admin"))
    st, out = view.get("/buses")
    assert st == 200 and len(out["buses"]) == 4, out
    st, out = view.post(f"/buses/{LAB}/send", {"id": "123"})
    assert st == 403 and out == "Forbidden: requires the operator role.", (st, out)
    st, out = op.post(f"/buses/{LAB}/send", {"id": "123"}, csrf=False)
    assert st == 403 and "CSRF" in out, (st, out)
    st, out = op.post(f"/buses/{LAB}/send", {"id": "123", "data": "0A"})
    assert st == 200 and out["results"][0]["result"] == "sent", out
    st, out = op.post(f"/buses/{LAB}/lock", {"kinds": ["tx"], "minutes": 1})
    assert st == 200 and out["lock"]["user"] == "op", "the account, as in the REST API"
    st, out = Api(base, OP_T).post(f"/buses/{LAB}/lock", {"kinds": ["tx"]})
    assert st == 409, "the browser's lock holds against a token of another name"
    op.delete(f"/buses/{LAB}/lock")
    st, out = op.post("/buses", {"name": "x"})
    assert st == 403 and out == "Forbidden: requires the admin role.", out
    st, out = adm.post("/buses", {"name": "ui-made", "adapter": {"backend": "sim",
                                                                 "channel": "s2n-ui"}})
    assert st == 201 and out["name"] == "ui-made", out
    assert out["status"]["state"] in ("starting", "running"), out["status"]
    assert adm.delete(f"/buses/{out['id']}")[0] == 200
    assert "can_bus_create" in audit_of(srv) and "can_bus_delete" in audit_of(srv)
    # the page's language: the texts of the UI twin are translated
    tr = Browser(base)
    tr.get("/lang/tr")
    tr.login("op", "can-e2e-pass-1")
    st, out = Api(base, browser=tr).get("/buses/nosuchbus")
    assert st == 404 and out["detail"] == "Böyle bir CAN hattı yok (silinmiş olabilir).", out
    st, out = Api(base, browser=tr).post(f"/buses/{OFF}/send", {"id": "123"})
    assert st == 409 and out["detail"] == "CAN hattı çalışmıyor.", out
    st, out = Api(base, OP_T).post(f"/buses/{OFF}/send", {"id": "123"})
    assert out["detail"] == "the CAN bus is not running", "the REST API stays English"
    print("web UI twin (/api/can): the session's role, the CSRF header, locks by account, "
          "create/delete for admins, translated texts  OK")


def main() -> None:
    test_all()
    print("\nPASS: the CAN REST API and its web UI twin")


if __name__ == "__main__":
    main()
