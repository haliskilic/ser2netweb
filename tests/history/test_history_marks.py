"""Marks in the traffic history (3.13.0; ser2netweb/history/marks.py, POST and GET
.../history/{key}/marks): in this process (tests/_asgi.py), on a line that records.

  * an operator's token and session set one, with a text and an id, answered with its record
    number and time once it is written; a viewer, a History: read token (whatever it may
    read) and another site's page don't; what is no text or id is 400, a line that is off or
    gone 409, no line 404, more than MARKS_PER_MIN a minute 429;
  * traffic given before a mark has an earlier time and stands before it, also what is still
    being collected; the chain stays whole; a CAN bus's line has marks too;
  * from= / to= take mark:<id> (the newest with it) and no:<record> in the events, the
    sessions, a download, a replay and the command line; an unknown one is 404 no_mark, a
    malformed one 400; a mark set again under the same id is found, a cleared line's is not;
  * the lists: newest first, paged, for viewers too;
  * the pages: the Mark button for operators where the history is on.

Run: python3 tests/history/test_history_marks.py
"""
import collections
import contextlib
import io
import json
import os
import sys
import time
from unittest import mock
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests.history.test_history_web import (
    GONE, TOKENS, api, config, fill, sign_in, ui,
)

from ser2netweb.history import cli, marks
from ser2netweb.history.capture import line_of
from ser2netweb.history.reader import HistoryReader
from ser2netweb.web.routes import history as hroutes

# (a line of its own: the ones of tests/_history_data.py have times ahead of now)
LINE, BUS = "m-b00000000001", "c-b00000000002"
OP, VIEW = TOKENS["operator"], TOKENS["viewer"]


def mark(a, text, mid=None, key=LINE, token=OP):
    body = {"text": text, **({"id": mid} if mid else {})}
    st, doc, _ = api(a, "POST", f"/api/v1/history/{key}/marks", token, body)
    assert st == 201, (st, doc)
    return doc


def feed(a, *chunks, key=LINE):
    """Device output, as a runner's capture point gives it (on the app's event loop)."""
    async def go():
        line = line_of(a.state, key)
        for c in chunks:
            line.from_device(c)
    a.loop.run_until_complete(go())


def got(a, query, key=LINE):
    st, doc, _ = api(a, "GET", f"/api/v1/history/{key}/events?limit=5000&{query}", OP)
    assert st == 200, (query, st, doc)
    return b"".join(bytes.fromhex(e["hex"]) for e in doc["events"] if "hex" in e)


def test_who_and_what(a):
    before = time.time_ns()
    m = mark(a, "  run 812 begins: ğ <b>  ", "run-812.start")
    assert m["text"] == "run 812 begins: ğ <b>" and m["id"] == "run-812.start", m
    assert before <= m["time"] <= time.time_ns() and m["user"] == "api-token:operator", m
    url = f"/api/v1/history/{LINE}/marks"
    for token in (VIEW, TOKENS["reader"], TOKENS["fleet"], None):
        st, doc, _ = api(a, "POST", url, token, {"text": "x"})
        assert st in (401, 403), (token, st, doc)
    for body in ({}, {"text": ""}, {"text": "  "}, {"text": "x" * 201}, {"text": 5}, {"text": "a\nb"},
                 {"text": "x", "id": "a b"}, {"text": "x", "id": "é"}, {"text": "x", "id": "y" * 65},
                 {"text": "x", "id": 7}, {"text": "x", "no": 1}, []):
        assert api(a, "POST", url, OP, body)[0] == 400, body
    st, doc, _ = api(a, "POST", f"/api/v1/history/{GONE}/marks", OP, {"text": "x"})
    assert (st, doc["error"]) == (409, "off"), (st, doc)
    assert api(a, "POST", "/api/v1/history/m-nope/marks", OP, {"text": "x"})[0] == 404
    # the web UI: an operator with the CSRF header; not a viewer
    op, view = sign_in(a, "op"), sign_in(a, "view")
    st, doc, _ = ui(a, op, "POST", f"/api/history/{LINE}/marks", {"text": "by hand"})
    assert st == 201 and doc["user"] == "op" and doc["id"] == "", (st, doc)
    assert ui(a, view, "POST", f"/api/history/{LINE}/marks", {"text": "x"})[0] == 403
    st, _h, _b = a.call("POST", f"/api/history/{LINE}/marks", json_body={"text": "x"}, headers={"Cookie": op})
    assert st == 403, "without the CSRF header"
    # the lists, for a viewer too
    st, doc, _ = api(a, "GET", url, VIEW)
    assert st == 200 and [x["text"] for x in doc["marks"][:2]] == ["by hand", "run 812 begins: ğ <b>"], doc
    st, one, _ = api(a, "GET", url + "?limit=1", VIEW)
    assert one["marks"] == doc["marks"][:1] and one["next"], one
    st, two, _ = api(a, "GET", url + f"?limit=1&cursor={one['next']}", VIEW)
    assert two["marks"] == doc["marks"][1:2], two
    print("marks: set by operators, refused with the reason, listed newest first  OK")
    return op, view


def test_a_clock_in_steps(a):
    """Windows' clock before Python 3.13 moves about every 16 ms: what came just before a mark is
    before it, what comes after its answer after it."""
    real, step = time.time_ns, 16_000_000
    with mock.patch.object(time, "time_ns", lambda: real() // step * step):
        for n in range(5):
            feed(a, b"early;")
            mark(a, "start", f"step-{n}-start")
            feed(a, b"in;")
            mark(a, "end", f"step-{n}-end")
            feed(a, b"late;")
            seen = got(a, f"from=mark:step-{n}-start&to=mark:step-{n}-end")
            assert seen == b"in;", (n, seen)
    print("marks: a clock that moves in steps: the traffic between two marks, nothing else  OK")


def test_a_clock_set_back(a):
    """The marks follow a clock that was set back at once: they do not wait at the last mark's
    time until the clock has caught up."""
    real, back = time.time_ns, 600 * 10**9
    mark(a, "before", "set-back-0")
    with mock.patch.object(time, "time_ns", lambda: real() - back):
        for n in (1, 2):
            now = time.time_ns()
            m = mark(a, "after", f"set-back-{n}")
            assert now <= m["time"] <= time.time_ns() + 1, (n, (m["time"] - now) / 1e9)
    print("marks: a clock that was set back is followed at once  OK")


def test_ranges(a):
    feed(a, b"before;")
    s = mark(a, "start", "ci-1-start")
    feed(a, b"one;", b"two;")   # (still collected when the next mark comes)
    e = mark(a, "end", "ci-1-end")
    feed(a, b"after;")
    third = mark(a, "later")
    assert s["no"] < e["no"] < third["no"] and s["time"] < e["time"], (s, e)
    span = "from=mark:ci-1-start&to=mark:ci-1-end"
    for q in (span, f"from=no:{s['no']}&to=no:{e['no']}", f"from={s['time']}&to=mark:ci-1-end"):
        assert got(a, q) == b"one;two;", (q, got(a, q))
    # a download between them holds the marks and the traffic between, nothing else
    st, _h, text = a.call("GET", f"/api/v1/history/{LINE}/export?format=jsonl&{span}",
                          headers={"Authorization": f"Bearer {OP}"})
    rows = [json.loads(x) for x in text.splitlines()]
    assert st == 200 and b"".join(bytes.fromhex(r["hex"]) for r in rows if "hex" in r) == b"one;two;", rows
    assert [r["attrs"]["text"] for r in rows if r.get("type") == "line_event"] == ["start", "end"], rows
    st, doc, _ = api(a, "GET", f"/api/v1/history/{LINE}/sessions?{span}", VIEW)
    assert st == 200, doc
    # the newest with an id, also once it is known; other processes' marks are found by reading
    again = mark(a, "start again", "ci-1-start")
    assert got(a, "from=mark:ci-1-start") == b"" and again["no"] > third["no"]
    calls = hroutes.calls_of(a.state)
    calls._mark_nos.clear()
    assert got(a, "from=mark:ci-1-end&to=no:%d" % again["no"]) == b"after;"
    calls._mark_nos[LINE, "mark:ci-1-end"] = s["no"]   # (no longer that mark: looked up again)
    assert got(a, "from=mark:ci-1-end") == b"after;"
    for call in ("events", "sessions", "export", "marks"):
        for ref, code, err in (("mark:nope", 404, "no_mark"), ("no:999999999", 404, "no_mark"),
                               ("mark:", 400, "validation"), ("mark:a%20b", 400, "validation"),
                               ("no:x", 400, "validation"), ("no:-1", 400, "validation"),
                               ("marked", 400, "validation")):
            st, doc, _ = api(a, "GET", f"/api/v1/history/{LINE}/{call}?from={ref}", OP)
            assert (st, doc["error"]) == (code, err), (call, ref, st, doc)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{LINE}/verify", VIEW)
    assert st == 200 and doc["status"] == "verified", doc
    print("marks: from= and to= in events, sessions, downloads; the chain stays whole  OK")


def test_can_line(a):
    m = mark(a, "bus test", "bus-1", key=BUS)
    st, doc, _ = api(a, "GET", f"/api/v1/history/{BUS}/events?from=mark:bus-1&to=mark:bus-1", VIEW)
    assert st == 200 and [e["no"] for e in doc["events"]] == [m["no"]], doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/{LINE}/events?from=mark:bus-1", VIEW)
    assert st == 404, "another line's mark"
    print("marks: a CAN bus's line, each line its own  OK")


def test_replay(a):
    """A replay's from / to: resolved before the replay is made."""
    seen = []

    async def start(spec, **_kw):
        seen.append((spec.from_ns, spec.to_ns))
        return types.SimpleNamespace(id="r1", to_dict=lambda: {"id": "r1"})
    real, a.state.replays.start = a.state.replays.start, start
    try:
        s, e = mark(a, "s", "rep-s"), mark(a, "e", "rep-e")
        url = f"/api/v1/mappings/{LINE[2:]}/replay"
        path = next(r.path for r in a.app.routes if getattr(r, "path", "").endswith("/replay")
                    and "/api/v1/" in r.path and "POST" in r.methods)
        url = path.replace("{key}", LINE).replace("{mid}", LINE[2:])
        st, doc, _ = api(a, "POST", url, OP, {"from": "mark:rep-s", "to": f"no:{e['no']}"})
        assert st == 201 and seen == [(s["time"], e["time"])], (st, doc, seen)
        st, doc, _ = api(a, "POST", url, OP, {"from": "mark:none"})
        assert (st, doc["error"]) == (404, "no_mark") and len(seen) == 1, (st, doc)
        st, doc, _ = api(a, "POST", url, OP, {"from": "no:x"})
        assert st == 400 and len(seen) == 1, (st, doc)
    finally:
        a.state.replays.start = real
    print("marks: a replay between two  OK")


def test_command_line(a):
    folder = os.path.join(a.state.history.folder, LINE)
    out = os.path.join(a.state.data_dir, "cut.jsonl")
    # (--from / --to with the ids of test_ranges; the first start is number-named)
    with HistoryReader(folder) as r:
        first = [m for m in marks.page(r, None, None, None, 100)["marks"] if m["text"] == "start"][0]
    assert cli.main(["export", folder, "-f", "jsonl", "-o", out, "--from", f"no:{first['no']}",
                     "--to", "mark:ci-1-end"]) == 0
    with open(out, encoding="utf-8") as fh:
        rows = [json.loads(x) for x in fh]
    assert b"".join(bytes.fromhex(r["hex"]) for r in rows if "hex" in r) == b"one;two;", rows
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main(["export", folder, "-f", "jsonl", "-o", out + "2", "--from", "mark:nope"]) == 2
    assert "no mark 'nope'" in err.getvalue(), err.getvalue()
    print("marks: the command line's --from and --to  OK")


def test_limit_and_off(a, op, view):
    calls = hroutes.calls_of(a.state)
    calls._mark_times.clear()
    a_minute_ago = time.monotonic() - 61
    calls._mark_times[LINE] = collections.deque(
        [a_minute_ago] * 5 + [time.monotonic()] * (hroutes.MARKS_PER_MIN - 1))
    mark(a, "the last one")
    st, doc, _ = api(a, "POST", f"/api/v1/history/{LINE}/marks", OP, {"text": "x"})
    assert (st, doc["error"]) == (429, "limit"), (st, doc)
    mark(a, "another line", key=BUS)
    calls._mark_times.clear()
    # the button: operators, where the history is on
    page = f"/api/mappings/{LINE[2:]}/console-view"
    button = f'data-history-mark="{LINE}"'
    assert button in ui(a, op, "GET", page)[1] and button not in ui(a, view, "GET", page)[1]
    assert button in ui(a, op, "GET", f"/history/{LINE}")[1]
    assert button not in ui(a, view, "GET", f"/history/{LINE}")[1]
    # cleared: the marks are gone with it, also those remembered
    mark(a, "old", "gone-id")
    admin = sign_in(a, "admin")
    assert ui(a, admin, "DELETE", f"/api/history/{LINE}")[0] == 200
    st, doc, _ = api(a, "GET", f"/api/v1/history/{LINE}/events?from=mark:gone-id", OP)
    assert (st, doc["error"]) == (404, "no_mark"), (st, doc)
    # switched off
    assert ui(a, admin, "PUT", f"/api/history/{LINE}/settings", {"off": True})[0] == 200
    st, doc, _ = api(a, "POST", f"/api/v1/history/{LINE}/marks", OP, {"text": "x"})
    assert (st, doc["error"]) == (409, "off"), (st, doc)
    assert button not in ui(a, op, "GET", page)[1]
    print("marks: a limit per line, the button, a cleared line, a line that is off  OK")


def main():
    conf = config()
    # fixed port: the mapping is disabled, it never listens
    conf["mappings"].append({"id": LINE[2:], "name": "PLC-9", "enabled": False,
                             "serial": {"port": "/dev/s2n-marks"}, "network": {"port": 47119}})
    conf["can_buses"].append({"id": BUS[2:], "name": "rig", "enabled": False,
                              "adapter": {"backend": "sim", "channel": "marks"}})
    with App(conf) as a:
        fill(a)
        a.loop.run_until_complete(a.state.history.start())
        op, view = test_who_and_what(a)
        test_ranges(a)
        test_can_line(a)
        test_replay(a)
        test_command_line(a)
        test_a_clock_in_steps(a)
        test_a_clock_set_back(a)
        test_limit_and_off(a, op, view)
        a.loop.run_until_complete(a.state.history.close())
    print("\nPASS: marks in the traffic history")


if __name__ == "__main__":
    main()
