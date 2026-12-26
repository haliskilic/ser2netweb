"""The CAN traffic history through a real server (tests/_can_server.py: "lab" and "peer"
take part on one simulated bus, "quiet" listens on it), read back from data/history/:

  * what the REST API and the web UI do to a bus is a LINE_EVENT with the token's or the
    account's name: stop, start, a live change (change: changed, with the sections it
    changed), a periodic frame added (save as default and revert are live.py's, recorded for
    mappings and buses alike by the serial lines' capture points);
  * frames sent through the REST API are CAN_TX records of the call's session (kind api,
    the token's user); the other bus records them as CAN_RX;
  * replay from the history (POST .../replays/history): an operator token replays a time
    range of lab's history (as fast as possible): peer's history has the same frames again;
    the replay is a job of the replays (GET .../replays: source history), it is audited
    (api_can_history_replay) and noted in lab's history (replay-start / replay-end by the
    token's user); a session's own frames; the web UI's twin (the CSRF header);
  * the same refusals as a file's replay: a viewer token 403 (also for the preview), the
    listen-only bus 409 listen-only, a bad range 400, a session the history does not have
    404; the preview counts what would go.

It binds 127.0.0.1: run it inside a network namespace locally.
Run: python3 tests/can/test_can_history_api.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._can_server import (ADMIN_T, LAB, OP_T, P_OP, PEER, QUIET, VIEW_T, Api, config,
                         running, signed_in, until)
from tests._server import Server

from ser2netweb.history.reader import HistoryReader


def _reader(srv: Server, bid: str) -> HistoryReader:
    return HistoryReader(os.path.join(srv.data, "history", f"c-{bid}"))


def _events(srv: Server, bid: str, **kw) -> list:
    return list(_reader(srv, bid).iter_events(**kw))


def _line(srv: Server, bid: str, what: str) -> list[dict]:
    return [{k: v for k, v in e.attrs.items() if k not in ("mono_ns", "ts_given", "mono_given")}
            for e in _events(srv, bid, types=["line_event"]) if e.attrs.get("what") == what]


def _audit(srv: Server) -> str:
    try:
        with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _send(api: Api, bid: str, frames: list[dict]) -> list[dict]:
    st, out = api.post(f"/buses/{bid}/send", {"frames": frames})
    assert st == 200, (st, out)
    return out["results"]


def test_history_through_the_server() -> None:
    with Server(config()) as srv:
        try:
            _scenario(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-5000:])
            raise


def _scenario(srv: Server) -> None:
    base = srv.base
    viewer, operator, admin = Api(base, VIEW_T), Api(base, OP_T), Api(base, ADMIN_T)
    for bid in (LAB, PEER, QUIET):
        running(admin, bid)
    # what the REST API does to a bus, by the token's name
    st, out = operator.post(f"/buses/{LAB}/stop")
    assert st == 200, (st, out)
    st, out = operator.post(f"/buses/{LAB}/start")
    assert st == 200, (st, out)
    running(admin, LAB)
    st, out = operator.post(f"/buses/{LAB}/start")   # (it runs: nothing changes, no event)
    assert st == 200 and out["changed"] is False, (st, out)
    st, out = admin.patch(f"/buses/{LAB}", {"tx": {"rate_limit": 5000}})
    assert st == 200, (st, out)
    running(admin, LAB)
    # (a personal access token: the account, as the bus's sessions name it, and the token)
    st, out = Api(base, P_OP).post(f"/buses/{LAB}/periodic", {"can_id": "321", "data": "AA",
                                                               "period_ms": 500})
    assert st == 201, (st, out)
    until(lambda: len(_line(srv, LAB, "live-change")) >= 2, 10, "live changes in lab's history")
    stops = _line(srv, LAB, "stop")
    assert stops and stops[0]["user"] == "api-token:robot", stops
    starts = _line(srv, LAB, "start")
    assert len(starts) == 1 and starts[0]["user"] == "api-token:robot", starts
    change = _line(srv, LAB, "live-change")
    assert (change[0]["user"], change[0]["change"], change[0]["sections"]) == \
        ("api-token:root", "changed", ["tx"]), change
    assert (change[1]["periodic"], change[1]["user"], change[1]["token"]) == \
        ("add", "op", "op (token:laptop)"), change
    assert [e["what"] for e in _events_whats(srv, LAB)].count("bus-start") >= 2
    st, out = operator.delete(f"/buses/{LAB}/periodic/{out_id(admin)}")
    assert st == 200, (st, out)
    # frames: CAN_TX of the REST call's session on lab, CAN_RX on peer
    # (the range starts 50 ms after the periodic frame was removed, once the clock is past
    # it: Windows' wall clock before Python 3.13 ticks in ~16 ms, so a time taken right
    # after the removal can be older than the removed frame's last send)
    t_from = time.time_ns() + 50_000_000
    while time.time_ns() <= t_from:
        time.sleep(0.005)
    results = _send(operator, LAB, [{"id": "100", "data": "0102"}, {"id": "101", "data": "03"},
                                    {"id": "18DAF110x", "data": "021001"}])
    assert [r["result"] for r in results] == ["sent"] * 3, results
    results = _send(operator, PEER, [{"id": "1A0", "data": "0405"}])
    assert results[0]["result"] == "sent", results
    t_to = time.time_ns()
    until(lambda: len([e for e in _events(srv, PEER, types=["can_rx"], from_ns=t_from)
                       if e.can_id in (0x100, 0x101)]) == 2, 10, "peer's CAN_RX")
    # (each bus's store writes its block on its own one-second timer: lab's too)
    until(lambda: len(_events(srv, LAB, types=["can_tx"], from_ns=t_from, to_ns=t_to)) >= 3,
          10, "lab's CAN_TX")
    sent = [e for e in _events(srv, LAB, types=["can_tx"], from_ns=t_from, to_ns=t_to)]
    assert [(e.can_id & 0x7FF, e.can_result) for e in sent[:2]] == \
        [(0x100, "ok"), (0x101, "ok")], sent
    table = _reader(srv, LAB).session_table()
    api_sid = sent[0].sid
    assert table[api_sid]["kind"] == "api" and table[api_sid]["user"] == "api-token:robot", \
        table[api_sid]
    # replay of lab's range, as fast as possible: peer's history gets the frames again
    st, prev = operator.get(f"/buses/{LAB}/replays/history/preview?from={t_from}&to={t_to}")
    assert st == 200 and prev["frames"] == 4 and prev["tx"] == 3 and prev["rx"] == 1, prev
    st, _ = viewer.get(f"/buses/{LAB}/replays/history/preview?from={t_from}")
    assert st == 403, st
    mark = time.time_ns()
    st, job = operator.post(f"/buses/{LAB}/replays/history",
                            {"from": str(t_from), "to": str(t_to), "asap": True,
                             "direction": "tx"})
    assert st == 201, (st, job)
    assert job["kind"] == "replay" and job["result"]["source"] == "history", job
    until(lambda: operator.get(f"/buses/{LAB}/replays/{job['id']}")[1]["state"] == "done",
          15, "the replay ends")
    st, listed = operator.get(f"/buses/{LAB}/replays")
    assert any(j["id"] == job["id"] and j["result"]["source"] == "history"
               for j in listed["replays"]), listed
    until(lambda: [(e.can_id & 0x1FFFFFFF, e.data) for e in
                   _events(srv, PEER, types=["can_rx"], from_ns=mark)
                   if e.can_id & 0x1FFFFFFF in (0x100, 0x101, 0x18DAF110)] ==
          [(0x100, b"\x01\x02"), (0x101, b"\x03"), (0x18DAF110, b"\x02\x10\x01")],
          10, "the replayed frames in peer's history")
    assert "api_can_history_replay" in _audit(srv)
    until(lambda: _line(srv, LAB, "replay-end"), 10, "replay-end in lab's history")
    start = [e for e in _line(srv, LAB, "replay-start") if e.get("source") == "history"][0]
    assert start["user"] == "api-token:robot" and start["from"] == str(t_from), start
    # one session's own frames; the web UI's twin
    ui = Api(base, browser=signed_in(base, "op"))
    st, job = ui.post(f"/buses/{LAB}/replays/history", {"session": api_sid, "asap": True})
    assert st == 201 and job["user"] == "op", (st, job)
    until(lambda: ui.get(f"/buses/{LAB}/replays/{job['id']}")[1]["state"] == "done", 15)
    assert ui.get(f"/buses/{LAB}/replays/{job['id']}")[1]["result"]["sent"] == 3
    # refusals
    st, out = viewer.post(f"/buses/{LAB}/replays/history", {"from": str(t_from)})
    assert st == 403, (st, out)
    st, out = operator.post(f"/buses/{QUIET}/replays/history", {"from": str(t_from)})
    assert st == 409 and out["reason"] == "listen-only", (st, out)   # (quiet's own history)
    st, out = operator.post(f"/buses/{LAB}/replays/history", {"to": str(t_to)})
    assert st == 400 and out["error"] == "validation", (st, out)
    st, out = operator.post(f"/buses/{LAB}/replays/history", {"session": 9999})
    assert st == 404, (st, out)
    st, out = operator.post(f"/buses/{LAB}/replays/history", {"from": "1", "to": "2"})
    assert st == 400, (st, out)
    st, out = operator.post(f"/buses/{LAB}/replays/history", {"from": str(t_from),
                                                               "format": "asc"})
    assert st == 400, (st, out)
    print("the server: REST actions on a bus are LINE_EVENTs by the token's name; frames "
          "are CAN_TX / CAN_RX; replay from the history (REST and the web UI), audited, "
          "noted, with the refusals of a file's replay  OK")


def _events_whats(srv: Server, bid: str) -> list[dict]:
    return [{k: v for k, v in e.attrs.items() if k not in ("mono_ns", "ts_given", "mono_given")}
            for e in _events(srv, bid, types=["line_event"])]


def out_id(api: Api) -> str:
    st, out = api.get(f"/buses/{LAB}/periodic")
    assert st == 200, (st, out)
    return out["periodic"][0]["id"]


def main() -> None:
    test_history_through_the_server()
    print("\nPASS: the CAN traffic history through the server")


if __name__ == "__main__":
    main()
