"""The rest-bus simulation (ser2netweb/can/restbus.py) on the simulated bus.

Checked:
  * the messages of the chosen node go out at their cycle times (20, 50, 100 ms: the mean
    period within 3 %, no drift, measured on the receiving node's clock); a message
    without a cycle time only on demand; a CAN FD message on a classic bus is left out and
    the status says why;
  * start values: GenSigStartValue, a configured value (by a value's name too), else 0;
  * a value set live is in the next frames; a value out of range is refused; back to the
    start values; the counter and checksum of an E2E rule are right in every frame;
  * one job of one user: one session of kind "job" for that user, one audit record at the
    start and one at the stop (none per message), the frames stop with it;
  * refused while the bus may not transmit (transmission off, listen-only, a viewer,
    another user's transmit lock), for an unknown node, when it already runs, without a
    database, when the policy refuses every message of the node;
  * the bus's max_load_percent holds the frames back while the bus is busy;
  * the database replaced while it runs: it starts again with the new definitions, for
    the same user, the values set live kept; replaced by one without the node: it stops
    and the status says why;
  * signals.autostart plays signals.simulate once the bus can transmit (user "restbus"),
    and not again after a user stopped it until the settings change; a change that comes
    while a start is under way is tried after it; once it runs, the status no longer
    shows why an earlier attempt failed (even while the start is not over yet);
  * it starts by itself soon after transmission is switched on, the adapter takes part or
    a transmit lock is released, though the bus's state says nothing of these; the attempts
    before that open no session;
  * a change of signals.simulate starts the automatic simulation again with the new nodes
    (one a user started keeps his); new start values reach a running one, not the signals
    set live;
  * a stop that comes while the simulation starts (by itself, or again after a database
    was replaced) ends it;
  * an event message the bus can't send is listed as left out, a node with nothing else is
    refused;
  * the hub's periodic jobs with a source: the data of each beat from it (None, an error
    or data that is no frame skip the beat; an error is logged once).

The hub runs on the simulated bus (no sockets); starts parser processes.
Run: python3 tests/can/test_can_restbus.py
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC, RATE, load_db, make_hub, wait

from ser2netweb.can import signals as sg
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.decode import dbc
from ser2netweb.can.hub import HubError
from ser2netweb.can.restbus import AUTOSTART_USER, RestBus
from ser2netweb.can.sim import SimBus, SimNode


def _setup(name, db=None, audit=None, **kw):
    peer = SimNode(name, "peer", RATE, queue_depth=5000)
    hub = make_hub(name, audit=audit, **kw)
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", db or load_db())])
    assert sig.wait_loaded(10)
    return peer, hub, sig, RestBus(sig)


def _done(hub, sig, name, rb=None):
    if rb is not None:
        rb.close()
    sig.stop()
    hub.stop()
    SimBus.discard(name)


def _of(peer, can_id):
    return [f for f in peer.frames() if f.can_id == can_id]


def _refused(fn, code):
    try:
        fn()
    except HubError as e:
        assert e.code == code, (e.code, code, e.detail)
        return e
    raise AssertionError(f"not refused: {code}")


def test_cycle_times_and_start_values():
    name = "rb-cycle"
    audits = []
    peer, hub, sig, rb = _setup(name, audit=lambda *a: audits.append(a),
                                signals={"simulate": ["SIM"],
                                         "start_values": {"Fast.Mode": "Sport",
                                                          "Slow.Value": -12}})
    assert [n["name"] for n in rb.nodes()] == ["SIM", "DUT", "GW"]
    snap = rb.start("alice", "operator", peer="10.0.0.5:4000")
    json.dumps(snap)
    assert snap["running"] and snap["user"] == "alice" and snap["nodes"] == ["SIM"]
    assert [m["name"] for m in snap["messages"]] == ["Fast", "Medium", "Slow", "Event"]
    assert snap["skipped"] == [{"message": "Wide", "id": "18FEF1FEx",
                                "why": "fd-on-classic-bus"}], snap["skipped"]
    jobs = [s for s in hub.sessions() if s.kind == "job"]
    assert len(jobs) == 1 and jobs[0].user == "alice" and jobs[0].peer == "10.0.0.5:4000"
    time.sleep(2.1)
    db = load_db()
    for can_id, period in ((0x100, 20.0), (0x101, 50.0), (0x102, 100.0)):
        frames = _of(peer, can_id)
        job = next(m for m in rb.snapshot()["messages"] if m["id"] == f"{can_id:03X}")
        beats = len(frames) - 1 + job["skipped"]
        # (a loaded machine may skip beats: they are counted, the deadlines stay)
        assert len(frames) >= 1000 / period and beats >= 1900 / period, (can_id, len(frames),
                                                                          job)
        mean = (frames[-1].hw - frames[0].hw) / beats / 1e6
        assert abs(mean - period) / period < 0.03, (can_id, mean, job)
    assert not _of(peer, 0x103), "an event message goes out only on demand"
    fast = dbc.decode_message(db.message("Fast"), _of(peer, 0x100)[-1].data, choices=False)
    assert fast["Speed"] == 50 and fast["Mode"] == 2, fast       # GenSigStartValue, a name
    medium = dbc.decode_message(db.message("Medium"), _of(peer, 0x101)[-1].data)
    assert medium["Temp"] == 20 and medium["Level"] == 0, medium   # GenSigStartValue, 0
    slow = dbc.decode_message(db.message("Slow"), _of(peer, 0x102)[-1].data)
    assert slow["Value"] == -12, slow
    assert rb.send("Event") == "queued"
    assert peer.wait(lambda p: len(_of(p, 0x103)) == 1, 2)
    try:
        rb.send("DutStatus")
    except sg.SignalsError as e:
        assert e.code == "unknown-message"
    else:
        raise AssertionError("DUT's message is not simulated")
    _refused(lambda: rb.start("bob"), "running")
    assert rb.stop("alice")
    n = len(_of(peer, 0x100))
    time.sleep(0.2)
    assert len(_of(peer, 0x100)) <= n + 1, "the frames stop with it"
    assert not [s for s in hub.sessions() if s.kind == "job"]
    actions = [a[:2] for a in audits]
    assert actions == [("alice", "can_restbus_start"), ("alice", "can_send"),
                       ("alice", "can_restbus_stop")], audits
    assert "SIM" in audits[0][2] and "3 cyclic, 1 event message(s), 1 left out" in audits[0][2]
    assert audits[1][2] == "1 frame(s), ids 103" and audits[2][3] == "10.0.0.5:4000", audits
    _done(hub, sig, name, rb)
    print(f"cycle times within 3 %, start values, event message on demand, one job of "
          f"one user ({len(audits)} audit records)  OK")


def test_live_values_and_e2e():
    name = "rb-live"
    rules = [{"message": "Fast", "counter": "Counter", "checksum": "Crc",
              "method": "crc8_sae_j1850"}]
    peer, hub, sig, rb = _setup(name, signals={"e2e": rules})
    rb.start("alice", nodes=["SIM"])
    assert peer.wait(lambda p: len(_of(p, 0x100)) >= 3, 2)
    raw = rb.set_value("Fast", "Speed", 123.4)
    assert raw == 1234
    for bad, code in ((("Fast", "Speed", 1e9)), "bad-value"), ((("Fast", "Nope", 1)),
                                                             "unknown-signal"), \
            ((("DutStatus", "State", 1)), "unknown-message"):
        try:
            rb.set_value(*bad)
        except sg.SignalsError as e:
            assert e.code == code, (bad, e.code)
        else:
            raise AssertionError(bad)
    mark = len(_of(peer, 0x100))
    assert peer.wait(lambda p: len(_of(p, 0x100)) >= mark + 5, 2)
    db = load_db()
    frames = _of(peer, 0x100)
    later = [dbc.decode_message(db.message("Fast"), f.data, choices=False)
             for f in frames[mark + 1:]]
    assert all(abs(x["Speed"] - 123.4) < 1e-9 for x in later), later
    counters = [dbc.decode_message(db.message("Fast"), f.data)["Counter"] for f in frames]
    steps = [(b - a) % 16 for a, b in zip(counters, counters[1:])]
    # one step per frame made; a beat whose frame could not go out in time (a loaded
    # machine) is made again for the next beat, so its value is skipped
    assert all(1 <= x <= 4 for x in steps) and steps.count(1) > len(steps) // 2, counters
    assert all(f.data[7] == dbc.crc8_sae_j1850(f.data[:7]) for f in frames)
    snap = rb.snapshot()
    fast = next(m for m in snap["messages"] if m["name"] == "Fast")
    assert fast["signals"]["Speed"]["edited"] and fast["sent"] >= len(frames) - 2, fast
    rb.reset_values()
    mark = len(_of(peer, 0x100))
    assert peer.wait(lambda p: len(_of(p, 0x100)) >= mark + 3, 2)
    assert dbc.decode_message(db.message("Fast"), _of(peer, 0x100)[-1].data)["Speed"] == 50
    rb.stop("alice")
    _done(hub, sig, name, rb)
    print("live values: in the next frames, ranges checked, reset; counter and checksum "
          "in every frame  OK")


def test_refusals():
    name = "rb-refuse"
    peer, hub, sig, rb = _setup(name)
    _refused(lambda: rb.start("viewer", "viewer", nodes=["SIM"]), "not-allowed")
    _refused(lambda: rb.start("alice", nodes=["ECU9"]), "unknown-node")
    _refused(lambda: rb.start("alice", nodes=["GW"]), "nothing-to-send")
    _refused(lambda: rb.start("alice", nodes=[]), "unknown-node")
    hub.lock_take("carol", "tx", 60)
    _refused(lambda: rb.start("alice", nodes=["SIM"]), "locked")
    hub.lock_release("carol")
    off = CanBusConfig.from_dict(dict(hub.bus.to_dict(), tx={"enabled": False}))
    assert hub.update(off)
    _refused(lambda: rb.start("alice", nodes=["SIM"]), "tx-disabled")
    assert not [s for s in hub.sessions() if s.kind == "job"], "no session left behind"
    _done(hub, sig, name, rb)
    name = "rb-listen"
    peer, hub, sig, rb = _setup(name, bus={"listen_only": True})
    _refused(lambda: rb.start("alice", nodes=["SIM"]), "listen-only")
    _done(hub, sig, name, rb)
    print("refused: a viewer, an unknown node, nothing to send, a lock, transmission off, "
          "listen-only  OK")


def test_max_load_holds_back():
    name = "rb-load"
    peer, hub, sig, rb = _setup(name, tx={"max_load_percent": 30})
    for _ in range(2500):
        peer.send(0x700, bytes(8))        # about 2.7 s of a full bus
    assert wait(lambda: hub.load_percent() > 50, 3), hub.load_percent()
    rb.start("alice", nodes=["SIM"])
    time.sleep(0.5)
    fast = next(m for m in rb.snapshot()["messages"] if m["name"] == "Fast")
    assert fast["sent"] == 0 and fast["skipped"] >= 10, fast
    peer.flush()
    assert wait(lambda: hub.load_percent() < 30, 3)
    assert wait(lambda: next(m for m in rb.snapshot()["messages"]
                             if m["name"] == "Fast")["sent"] >= 5, 3)
    rb.stop("alice")
    _done(hub, sig, name, rb)
    print("max load: the simulation waits (beats skipped) while the bus is busy  OK")


def test_database_replaced_while_running():
    name = "rb-replace"
    peer, hub, sig, rb = _setup(name)
    rb.start("alice", nodes=["SIM"])
    rb.set_value("Slow", "Value", 77)
    assert peer.wait(lambda p: len(_of(p, 0x102)) >= 2, 2)
    faster = load_db(DBC.replace('BA_ "GenMsgCycleTime" BO_ 258 100;',
                                 'BA_ "GenMsgCycleTime" BO_ 258 25;'))
    sig.attach_models([("bus.dbc", faster)])
    assert sig.wait_loaded(10)
    assert wait(lambda: rb.running and next(
        (m for m in rb.snapshot()["messages"] if m["name"] == "Slow"), {}).get(
            "cycle_ms") == 25, 3), rb.snapshot()
    assert rb.snapshot()["user"] == "alice"
    mark = len(_of(peer, 0x102))
    time.sleep(0.5)
    assert len(_of(peer, 0x102)) - mark >= 15, "the new cycle time"
    db = load_db()
    assert dbc.decode_message(db.message("Slow"), _of(peer, 0x102)[-1].data)["Value"] == 77
    rb.stop("alice")
    _done(hub, sig, name, rb)
    print("database replaced: the simulation starts again with it, same user, values kept  OK")


def test_autostart():
    name = "rb-auto"
    # (audit records that take their time, as on a slow computer: the start is seen while
    # it is not over yet, and the status must not show it running with the earlier refusal)
    peer, hub, sig, rb = _setup(name, tx={"enabled": False},
                                signals={"simulate": ["SIM"], "autostart": True},
                                audit=lambda *record: time.sleep(0.2))
    rb.maybe_autostart()
    assert wait(lambda: "tx-disabled" in rb.error, 3), rb.error
    assert not rb.running
    on = CanBusConfig.from_dict(dict(hub.bus.to_dict(), tx={"enabled": True}))
    with rb._starting:      # (a start under way when the change comes: it is tried after it)
        hub.update(on)
        sig.configure(on)
        rb.configure()
    assert wait(lambda: rb.running, 3), rb.snapshot()
    snap = rb.snapshot()
    assert snap["user"] == AUTOSTART_USER and not snap["error"], snap
    assert peer.wait(lambda p: len(_of(p, 0x100)) >= 2, 2)
    rb.stop("alice")
    rb.maybe_autostart()
    time.sleep(0.3)
    assert not rb.running, "a user stopped it: not again until the settings change"
    rb.configure()
    assert wait(lambda: rb.running, 3)
    rb.stop("alice")
    _done(hub, sig, name, rb)
    print("autostart: plays signals.simulate once the bus may transmit (a change during a "
          "start tried after it; no earlier refusal shown once it runs); a user's stop "
          "holds until the settings change  OK")


def _changed(hub, **over):
    return CanBusConfig.from_dict(dict(hub.bus.to_dict(), **over))


def _live_signals(hub, sig, rb, **signals):
    """A live change of the signals' settings, as extras.BusExtras.update() hands it on."""
    cfg = _changed(hub, signals={**hub.bus.to_dict()["signals"], **signals})
    assert hub.update(cfg)
    sig.configure(cfg)
    rb.configure()


def test_autostart_once_it_can_transmit():
    import dataclasses
    auto = {"simulate": ["SIM"], "autostart": True}
    name = "rb-can-send"
    peer, hub, sig, rb = _setup(name, tx={"enabled": False}, signals=auto)
    opened = []
    real_open = hub.open_session
    hub.open_session = lambda *a, **kw: opened.append(a[:2]) or real_open(*a, **kw)
    for _ in range(5):                  # (state events while it can't)
        rb.maybe_autostart()
        time.sleep(0.02)
    assert wait(lambda: "tx-disabled" in rb.error, 3), rb.error
    assert opened == [], "a refused attempt opens no session"
    # transmission switched on: the bus's state does not change, nobody calls configure()
    assert hub.update(_changed(hub, tx={"enabled": True}))
    assert wait(lambda: rb.running, 5), ("transmission on", rb.error)
    assert opened == [("job", AUTOSTART_USER)] and not rb.error, (opened, rb.error)
    _done(hub, sig, name, rb)
    # a transmit lock released
    name = "rb-lock-gone"
    peer, hub, sig, rb = _setup(name, signals={"simulate": ["SIM"]})
    hub.lock_take("carol", "tx", 60)
    _live_signals(hub, sig, rb, autostart=True)
    assert wait(lambda: "locked" in rb.error, 3), rb.error
    hub.lock_release("carol")
    assert wait(lambda: rb.running, 5), ("lock released", rb.error)
    _done(hub, sig, name, rb)
    # the adapter takes part
    name = "rb-takes-part"
    peer, hub, sig, rb = _setup(name, bus={"listen_only": True}, signals=auto)
    rb.maybe_autostart()
    assert wait(lambda: "listen-only" in rb.error, 3), rb.error
    admin = hub.open_session("api", "ann", "admin", "", True, None)
    hub.settings_set(admin, dataclasses.replace(hub.link().settings, listen_only=False))
    assert wait(lambda: rb.running, 5), ("takes part", rb.error)
    _done(hub, sig, name, rb)
    assert wait(lambda: not any(t.name == "can-restbus-start" for t in threading.enumerate()),
                5), "its thread ends with it"
    print("autostart: starts by itself once transmission is on, a lock is released or the "
          "adapter takes part; no session before that  OK")


def _raw(rb, message, signal):
    return next(m for m in rb.snapshot()["messages"]
                if m["name"] == message)["signals"][signal]["raw"]


def test_live_settings():
    name = "rb-live-settings"
    peer, hub, sig, rb = _setup(name, signals={"simulate": ["SIM"], "autostart": True})
    rb.maybe_autostart()
    assert wait(lambda: rb.running, 5), rb.error
    rb.set_value("Medium", "Level", 10)
    _live_signals(hub, sig, rb, start_values={"Fast.Speed": 99, "Medium.Level": 50})
    assert _raw(rb, "Fast", "Speed") == 990, "the new start value"
    assert _raw(rb, "Medium", "Level") == 20, "set live: kept"
    db = load_db()
    assert wait(lambda: any(dbc.decode_message(db.message("Fast"), f.data)["Speed"] == 99
                            for f in _of(peer, 0x100)), 5), "in the frames too"
    _live_signals(hub, sig, rb, simulate=["DUT"])
    assert wait(lambda: rb.running and rb.snapshot()["nodes"] == ["DUT"], 5), rb.snapshot()["nodes"]
    assert [m["name"] for m in rb.snapshot()["messages"]] == ["DutStatus"]
    assert len([s for s in hub.sessions() if s.kind == "job"]) == 1
    # one a user started keeps his nodes
    rb.stop("alice")
    rb.start("alice", nodes=["SIM"])
    _live_signals(hub, sig, rb, simulate=["SIM", "DUT"])
    time.sleep(0.2)
    snap = rb.snapshot()
    assert snap["user"] == "alice" and snap["nodes"] == ["SIM"], snap["nodes"]
    _done(hub, sig, name, rb)
    print("live settings: other nodes start the automatic simulation again, new start values "
          "reach the frames (not signals set live); a user's nodes stay  OK")


def test_stop_during_a_start():
    name = "rb-stop-start"
    peer, hub, sig, rb = _setup(name, signals={"simulate": ["SIM"], "autostart": True})
    making, go_on = threading.Event(), threading.Event()
    real_make = rb._make

    def slow_make(messages):
        making.set()
        assert go_on.wait(10)
        return real_make(messages)

    def stop_meanwhile():
        """The answer of a stop() that comes while a start is under way."""
        assert making.wait(5), "no start under way"
        answer = []
        t = threading.Thread(target=lambda: answer.append(rb.stop("alice")))
        t.start()
        t.join(0.2)
        go_on.set()
        t.join(10)
        making.clear()
        go_on.clear()
        return answer

    rb._make = slow_make
    rb.maybe_autostart()                                   # it starts by itself
    assert stop_meanwhile() == [True], "stopped while it started"
    time.sleep(0.3)
    assert not rb.running, "it runs on after the stop"
    rb._make = real_make
    rb.start("bob", nodes=["SIM"])
    rb._make = slow_make
    sig.attach_models([("bus.dbc", load_db())])            # it starts again
    assert stop_meanwhile() == [True], "stopped while it started again"
    assert sig.wait_loaded(10)
    time.sleep(0.3)
    assert not rb.running, "it runs on after the stop"
    _done(hub, sig, name, rb)
    print("a stop during a start (automatic, or again with a replaced database) ends it  OK")


def test_a_users_stop():
    # an automatic start that still waits for the bus is stopped too
    name = "rb-stop-waiting"
    peer, hub, sig, rb = _setup(name, tx={"enabled": False},
                                signals={"simulate": ["SIM"], "autostart": True})
    rb.maybe_autostart()
    assert wait(lambda: rb.error_code == "tx-disabled", 3), (rb.error, rb.error_code)
    assert rb.stop("alice") is False
    assert hub.update(_changed(hub, tx={"enabled": True}))
    time.sleep(1.5)
    assert not rb.running, "started all the same"
    # the next one begins with the start values, not with what alice set
    rb.start("alice")
    start = _raw(rb, "Fast", "Speed")
    rb.set_value("Fast", "Speed", 90)
    assert _raw(rb, "Fast", "Speed") != start
    rb.stop("alice")
    rb.start("bob")
    assert _raw(rb, "Fast", "Speed") == start
    _done(hub, sig, name, rb)
    print("a user's stop: also of a start that waits, and the values set live go  OK")


def test_values_all_or_none():
    name = "rb-values"
    peer, hub, sig, rb = _setup(name)
    rb.start("alice", nodes=["SIM"])
    before = _raw(rb, "Fast", "Speed")
    try:
        rb.set_values([("Fast", "Speed", 90), ("Medium", "Nope", 1)])
        raise AssertionError("not refused")
    except sg.SignalsError as e:
        assert e.code == "unknown-signal", e.code
    assert _raw(rb, "Fast", "Speed") == before and not rb._edits
    assert rb.set_values([("Fast", "Speed", 90), ("Medium", "Level", 10),
                          ("Fast", "Mode", 1)]) == [900, 20, 1]
    assert (_raw(rb, "Fast", "Speed"), _raw(rb, "Fast", "Mode")) == (900, 1)
    s = rb.summary()
    assert s["running"] and s["user"] == "alice" and s["nodes"] == ["SIM"] and \
        s["messages"] == len(rb.snapshot()["messages"]), s
    _done(hub, sig, name, rb)
    print("several values: all or none; summary() for the bus's status  OK")


EVENT_DBC = DBC.replace("BO_ 259 Event: 2 SIM", "BO_ 259 Event: 2 GW")


def test_event_messages_left_out():
    name = "rb-event"
    peer, hub, sig, rb = _setup(name, tx={"allow_ids": "100-102"})
    snap = rb.start("alice", nodes=["SIM"])
    assert [m["name"] for m in snap["messages"]] == ["Fast", "Medium", "Slow"], snap["messages"]
    assert {k["message"]: k["why"] for k in snap["skipped"]}["Event"] == "id-not-allowed", \
        snap["skipped"]
    rb.stop("alice")
    _done(hub, sig, name, rb)
    name = "rb-event-only"
    peer, hub, sig, rb = _setup(name, db=load_db(EVENT_DBC), tx={"allow_ids": "100-102"})
    _refused(lambda: rb.start("alice", nodes=["GW"]), "nothing-to-send")
    assert not [s for s in hub.sessions() if s.kind == "job"], "no session left behind"
    _done(hub, sig, name, rb)
    print("an event message the bus can't send: left out, with the reason; a node with "
          "nothing else is refused  OK")


SIMLESS_DBC = """VERSION ""

NS_ :

BS_:

BU_: GW DUT

BO_ 512 DutStatus: 8 DUT
 SG_ State : 0|8@1+ (1,0) [0|255] "" GW

BA_DEF_ BO_  "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_  "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 512 100;
"""


def test_no_database_and_restarts():
    # no database yet: nothing to simulate
    name = "rb-nodb"
    SimNode(name, "peer", RATE)
    hub = make_hub(name)
    sig = sg.BusSignals(hub)
    sig.start()
    rb = RestBus(sig)
    assert "no database" in _refused(lambda: rb.start("alice", nodes=["SIM"]),
                                     "no-database").detail
    _done(hub, sig, name, rb)
    # every cyclic message of the node refused by the bus's policy: nothing to send
    name = "rb-none"
    peer, hub, sig, rb = _setup(name, tx={"allow_ids": "100-1FF"})
    e = _refused(lambda: rb.start("alice", nodes=["DUT"]), "nothing-to-send")
    assert e.detail == "None of the messages of DUT can be sent on this bus.", e.detail
    assert not [x for x in hub.sessions() if x.kind == "job"], "no session left behind"
    _done(hub, sig, name, rb)
    # the databases replaced by ones without the node: not started again, the status
    # says why
    name = "rb-gone"
    peer, hub, sig, rb = _setup(name)
    rb.start("alice", nodes=["SIM"])
    assert peer.wait(lambda p: len(_of(p, 0x100)) >= 2, 2)
    sig.attach_models([("bus.dbc", load_db(SIMLESS_DBC))])
    assert sig.wait_loaded(10)
    assert wait(lambda: "No node SIM" in rb.error, 3), rb.error
    assert not rb.running and "No node SIM" in rb.snapshot()["error"]
    _done(hub, sig, name, rb)
    # an automatic start overtaken by the bus's stop: it does not start
    name = "rb-overtaken"
    peer, hub, sig, rb = _setup(name, signals={"simulate": ["SIM"], "autostart": False})
    on = CanBusConfig.from_dict(dict(hub.bus.to_dict(), signals={"simulate": ["SIM"],
                                                                  "autostart": True}))
    with rb._starting:      # (the automatic start waits here ...)
        sig.configure(on)
        rb.maybe_autostart()
        rb._closed = True   # (... while the bus stops)
    for t in threading.enumerate():
        if t.name == "can-restbus-start":
            t.join(5)
    assert not rb.running and not [x for x in hub.sessions() if x.kind == "job"]
    rb._closed = False
    _done(hub, sig, name, rb)
    print("no database, every message refused by the policy, databases without the node "
          "(not started again, said why), an automatic start the stop overtakes  OK")


def test_periodic_source():
    """The hub's part: a periodic job whose data is made at each beat (None skips the
    beat, a source that raises is logged once and its beats skipped, data that is no frame
    skipped too); the job list shows the latest data."""
    import logging

    from ser2netweb.can.frame import TxRequest
    name = "rb-source"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name)
    s = hub.open_session("job", "alice", "operator", "", True, None)
    beats = [0]

    def source():
        beats[0] += 1
        return None if beats[0] % 2 else bytes([beats[0] & 0xFF])

    hub.periodic_add(s, TxRequest(0, 0x321, 0, 1, b"\x00", 0, 0), 20_000_000,
                     source=source, note="alternate", audit=False)
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    hub.log.addHandler(handler)
    try:
        hub.periodic_add(s, TxRequest(0, 0x322, 0, 1, b"\x00", 0, 0), 20_000_000,
                         source=lambda: 1 // 0, audit=False)
        hub.periodic_add(s, TxRequest(0, 0x323, 0, 1, b"\x00", 0, 0), 20_000_000,
                         source=lambda: bytes(9), audit=False)
        time.sleep(0.6)
    finally:
        hub.log.removeHandler(handler)
    frames = [f for f in peer.frames() if f.can_id == 0x321]
    assert len(frames) >= 8 and all(f.data[0] % 2 == 0 for f in frames), frames
    jobs = {j["can_id"]: j for j in hub.periodic_list(s)}
    assert jobs["321"]["skipped"] >= len(frames) - 2 and jobs["321"]["note"] == "alternate"
    assert int(jobs["321"]["data"], 16) % 2 == 0, jobs["321"]
    assert not [f for f in peer.frames() if f.can_id in (0x322, 0x323)]
    assert jobs["322"]["skipped"] >= 20 and jobs["323"]["skipped"] >= 20, jobs
    failed = [r for r in records if "could not be made" in r.getMessage()]
    assert len(failed) == 1, [r.getMessage() for r in records]
    hub.stop()
    SimBus.discard(name)
    print("periodic jobs with a source: data per beat, None / an error / no frame skip "
          "the beat (an error logged once)  OK")


def main():
    test_periodic_source()
    test_cycle_times_and_start_values()
    test_live_values_and_e2e()
    test_refusals()
    test_max_load_holds_back()
    test_database_replaced_while_running()
    test_autostart()
    test_autostart_once_it_can_transmit()
    test_live_settings()
    test_stop_during_a_start()
    test_a_users_stop()
    test_values_all_or_none()
    test_event_messages_left_out()
    test_no_database_and_restarts()
    print("\nPASS: CAN rest-bus simulation")


if __name__ == "__main__":
    main()
