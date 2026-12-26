"""The signals of a CAN bus (ser2netweb/can/signals.py) on the simulated bus.

Checked:
  * the checksums: CRC-8 SAE J1850 and CRC-8 AUTOSAR (0x2F) give their check values, XOR
    and sum; a checksum covers the data without its own bytes (its bits zeroed in a byte
    it shares), after the data id; another method can be registered;
  * pack / unpack agree with dbc.encode / dbc.decode_message (multiplexed messages too);
  * the store: a file is parsed (in the parser process) before it is written, a broken one
    refused and nothing written; names that could leave the folder, hidden ones and
    Windows device names refused, so are files over the size cap and more than the limit;
    the parsed model is kept and used again while the file is unchanged, parsed afresh
    once it changes; remove;
  * live decoding through the hub: the latest value, raw value, value name and time of
    each signal, a short history at most one value per sample_ms, frames of unknown
    identifiers counted, the listeners get every decoded frame, frames past the queue's
    bound dropped and counted; the snapshot is JSON; nothing runs (no session) while no
    database is attached;
  * encode and send by message and signal names through the hub's transmit path: start
    values (GenSigStartValue, configured ones), values by name, out-of-range and unknown
    signals refused, the policy applies (transmission off, a viewer, allow_ids), "last"
    starts from what the bus carried;
  * counters and checksums: the rolling counter steps per frame and wraps (at counter_max
    too), the checksum is right in every frame (CRC-8 AUTOSAR with a data id, and sum);
  * a database replaced while attached: the latest values are decoded anew from the last
    frames, the history starts afresh; detaching it closes the decoding session;
  * a reload asked for while the previous load is finishing is not lost (its loader
    thread still alive after its last look);
  * (#276) waiting for the databases' reading: blocking and on the event loop, bounded,
    at once while none is read and on the loader's own thread, a reading asked for again
    meanwhile waited for too, waiters released by a reading that fails;
  * (#282) E2E rules changed while the databases are read again are made of the index in
    use, also when the loader swaps a new one in between configure() reading the index
    and making the rules;
  * the `signals` section of a bus: off by default, read with notes, edits refused.

Starts parser processes; the hub runs on the simulated bus (no sockets).
Run: python3 tests/can/test_can_signals.py
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC, RATE, load_db, make_hub, wait

from ser2netweb.can import signals as sg
from ser2netweb.can.config import CanBusConfig, ConfigError, valid_db_name
from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import CAN_EFF_FLAG, F_TX, Frame
from ser2netweb.can.hub import CollectSink
from ser2netweb.can.sim import SimBus, SimNode

TEST_DBC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fixtures", "can", "test.dbc")


def _frame(seq, can_id, data, ts=None, flags=0):
    return Frame(seq, ts if ts is not None else time.time_ns(), 0, can_id, flags, len(data),
                 bytes(data), 0)


def test_checksums():
    check = b"123456789"
    assert sg.crc8_autosar(check) == 0xDF, hex(sg.crc8_autosar(check))
    assert dbc.crc8_sae_j1850(check) == 0x4B
    assert sg.CHECKSUMS["xor"](b"\x01\x02\x04") == 0x07
    assert sg.CHECKSUMS["sum"](b"\xff\x02") == 0x01
    db = load_db()
    crc = db.message("Fast").signal("Crc")              # byte 7, whole
    counter = db.message("Fast").signal("Counter")      # low nibble of byte 0
    data = bytes([0xA5, 1, 2, 3, 4, 5, 6, 0x77])
    assert sg.checksum_input(crc, data) == data[:7]
    assert sg.checksum_input(crc, data, 0x1234) == b"\x34\x12" + data[:7]
    assert sg.checksum_input(counter, data) == bytes([0xA0]) + data[1:], "nibble zeroed"
    sg.register_checksum("ones", lambda b: 0xFF)
    assert sg.CHECKSUMS["ones"](b"") == 0xFF
    del sg.CHECKSUMS["ones"]
    print("checksums: CRC-8 J1850 / AUTOSAR check values, xor, sum, what they cover  OK")


def test_pack_unpack_agree_with_dbc():
    db = dbc.load_file(TEST_DBC)
    cases = [("Engine", {"Speed": 88.8, "Temp": -12, "Rpm": 3000.25, "Gear": 2, "Mode": -3,
                         "Flag": 1}),
             ("BigEndian", {"Counter": 9, "Value": -12.34, "Check": 0xAB}),
             ("Muxed", {"MuxSel": 1, "B": -7, "C": 9, "Always": 3}),
             ("Muxed", {"MuxSel": 0, "A": 4321, "Always": 3}),
             ("ExtMux", {"S0": 0, "S1": 5, "X": 77}),
             ("Floats", {"F32": 1.5, "F64": -2.25})]
    for name, values in cases:
        msg = db.message(name)
        data = dbc.encode(db, name, values)
        got = {s.name: v for s, _r, v in sg.unpack(msg, data)}
        assert got == dbc.decode_message(msg, data, choices=False), (name, got)
        raws = {s.name: r for s, r, _v in sg.unpack(msg, data)}
        assert bytes(sg.pack(msg, raws)) == data, (name, bytes(sg.pack(msg, raws)).hex())
    msg = db.message("Engine")
    assert sg.raw_value(msg.signal("Gear"), "Second") == 2
    for bad in (100000, float("nan"), True, "Fifth"):
        try:
            sg.raw_value(msg.signal("Speed"), bad)
        except dbc.EncodeError:
            continue
        raise AssertionError(bad)
    assert sg.raw_value(msg.signal("Speed"), 100000, strict=False) == 0xFFFF, "cut to its bits"
    print("pack / unpack: as dbc.encode / decode, multiplexed too; values checked  OK")


def test_store():
    calls = []

    def loader(data, **kw):
        calls.append(kw.get("filename"))
        return dbc.load(data, **kw)

    with tempfile.TemporaryDirectory() as tmp:
        store = sg.DatabaseStore(os.path.join(tmp, "db"), loader=loader)
        for bad in ("../x.dbc", "x/y.dbc", ".hidden.dbc", "CON.dbc", "nul.kcd", "notes.txt",
                    "a" * 101 + ".dbc", "trail.dbc ", ""):
            assert not valid_db_name(bad), bad
            try:
                store.put(bad, DBC.encode())
            except sg.SignalsError as e:
                assert e.code == "bad-name", e.code
            else:
                raise AssertionError(bad)
        try:
            store.put("broken.dbc", b"BO_ 1 X: 99999 ECU\n")
        except sg.SignalsError as e:
            assert e.code == "bad-database", e
        else:
            raise AssertionError("a broken file was stored")
        assert store.names() == [], "nothing written for a refused file"
        db = store.put("bus.dbc", DBC.encode())
        assert db.message("Fast").cycle_time == 20 and store.names() == ["bus.dbc"]
        assert os.path.isfile(os.path.join(tmp, "db", ".models", "bus.dbc.json"))
        calls.clear()
        again = store.load("bus.dbc")
        assert calls == [] and again.to_dict() == db.to_dict(), "the kept model is used"
        with open(os.path.join(tmp, "db", "bus.dbc"), "ab") as f:
            f.write(b"\nCM_ \"changed\";\n")
        store.load("bus.dbc")
        assert calls == ["bus.dbc"], "a changed file is parsed afresh"
        small = sg.DatabaseStore(os.path.join(tmp, "db2"), limits=dbc.Limits(max_bytes=100))
        try:
            small.put("big.dbc", DBC.encode())
        except sg.SignalsError as e:
            assert e.code == "too-large"
        else:
            raise AssertionError("too large")
        try:
            store.put("second.dbc", DBC.encode(), most=1)
        except sg.SignalsError as e:
            assert e.code == "too-many"
        else:
            raise AssertionError("too many")
        store.put("bus.dbc", DBC.encode(), most=1)   # (in place of the one there: allowed)
        try:
            store.load("missing.dbc")
        except sg.SignalsError as e:
            assert e.code == "not-found"
        else:
            raise AssertionError("store.load: not refused")
        assert store.remove("bus.dbc") and not store.remove("bus.dbc")
        assert store.names() == []
    print("store: parsed before it is written, names and sizes checked, the model kept  OK")


def test_live_decoding():
    name = "sig-live"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, signals={"sample_ms": 50, "history": 20})
    sig = sg.BusSignals(hub)
    sig.start()
    assert sig.wait_loaded(10)
    assert not [s for s in hub.sessions() if s.kind == "signals"], "no database: no session"
    got = []
    sig.add_listener(got.append)
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    assert [s.kind for s in hub.sessions()] == ["signals"]
    db = load_db()
    data = dbc.encode(db, "Fast", {"Counter": 3, "Speed": 12.3, "Mode": "Sport", "Crc": 9})
    for _ in range(5):
        peer.send(0x100, data)
        time.sleep(0.03)
    peer.send(0x7AB, b"\x01")
    peer.send(0x200, dbc.encode(db, "DutStatus", {"State": 7, "Voltage": 12.5}))
    assert wait(lambda: sig.snapshot()["decoded"] >= 6 and sig.snapshot()["unknown"] >= 1, 5)
    assert sig.drain()
    v = sig.value("Fast", "Speed")
    assert v["value"] == 12.3 and v["raw"] == 123 and v["unit"] == "km/h", v
    mode = sig.value("Fast", "Mode")
    assert mode["value"] == 2 and mode["text"] == "Sport", mode
    assert sig.values("DutStatus") == {"State": 7, "Voltage": 12.5}
    snap = sig.snapshot()
    json.dumps(snap)
    fast = next(m for m in snap["messages"] if m["name"] == "Fast")
    assert fast["count"] == 5 and fast["id"] == "100" and fast["cycle_ms"] == 20, fast
    assert snap["unknown_ids"] == ["7AB"] and snap["decoding"]
    hist = sig.history("Fast", "Speed")
    assert 2 <= len(hist["values"]) <= 5 and set(hist["values"]) == {12.3}, hist
    assert hist["t_ms"] == sorted(hist["t_ms"]), "oldest first"
    assert sig.history("Slow", "Value")["values"] == [], "a signal not seen yet: empty"
    try:
        sig.history("Fast", "Nope")
    except sg.SignalsError as e:
        assert e.code == "unknown-signal"
    else:
        raise AssertionError("sig.history: not refused")
    updates = [u for batch in got for u in batch]
    assert len([u for u in updates if u.message.name == "Fast"]) == 5
    assert [u.changed for u in updates if u.message.name == "Fast"][:2] == [True, False]
    # the history keeps at most `history` values, one per sample_ms at most
    t0 = time.time_ns()
    sig.feed([_frame(i, 0x100, data, t0 + i * 10_000_000) for i in range(1, 400)])
    hist = sig.history("Fast", "Speed")
    assert len(hist["values"]) == 20, len(hist["values"])
    gaps = [b - a for a, b in zip(hist["t_ms"], hist["t_ms"][1:])]
    assert min(gaps) >= 49.9, gaps
    # frames past the queue's bound are dropped and counted (a decoder that can't keep up)
    lazy = sg.BusSignals(hub)
    lazy.frames([_frame(i, 0x100, data) for i in range(sg.QUEUE_FRAMES + 123)])
    assert lazy.dropped == 123, lazy.dropped
    sig.stop()
    assert not [s for s in hub.sessions() if s.kind == "signals"]
    hub.stop()
    SimBus.discard(name)
    print("live decoding: values, raw, names, history, unknown ids, listeners, loss counted  OK")


def test_encode_and_send():
    name = "sig-send"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, tx={"allow_ids": "100-2FF"},
                   signals={"start_values": {"Medium.Level": 42.5, "Medium.Temp": "x"}})
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    db = load_db()
    sink = CollectSink()
    s = hub.open_session("api", "alice", "operator", "", True, sink)
    assert sig.send(s, "Fast", {"Speed": 99.9, "Mode": "Eco"}, ref=7) == "queued"
    assert sink.wait(lambda k: k.of_kind("tx"), 3)
    assert sink.of_kind("tx")[0]["result"] == "sent" and sink.of_kind("tx")[0]["ref"] == 7
    # ("sent" is the adapter's word; the simulated peer may take it a moment later)
    assert peer.wait(lambda p: any(f.can_id == 0x100 for f in p.frames()), 5), "the peer got no 0x100"
    frame = [f for f in peer.frames() if f.can_id == 0x100][-1]
    got = dbc.decode_message(db.message("Fast"), frame.data, choices=False)
    assert got["Speed"] == 99.9 and got["Mode"] == 1 and got["Counter"] == 0, got
    # start values: GenSigStartValue (Temp raw 60 = 20 degC), a configured one (Level)
    req = sig.encode("Medium")
    medium = dbc.decode_message(db.message("Medium"), req.data, choices=False)
    assert medium["Temp"] == 20 and medium["Level"] == 42.5, medium
    assert sig.encode("Fast").data == dbc.encode(db, "Fast", {"Speed": 50, "Counter": 0,
                                                              "Mode": 0, "Crc": 0})
    for values, code in (({"Speed": 7000}, "bad-value"), ({"Nope": 1}, "unknown-signal"),
                         ({"Mode": "Turbo"}, "bad-value")):
        try:
            sig.send(s, "Fast", values)
        except sg.SignalsError as e:
            assert e.code == code, (values, e.code)
        else:
            raise AssertionError(values)
    try:
        sig.send(s, "Nope", {})
    except sg.SignalsError as e:
        assert e.code == "unknown-message"
    else:
        raise AssertionError("sig.send: not refused")
    # the policy applies: allow_ids, a viewer, transmission off
    assert sig.send(s, "Wide", {}) in ("id-not-allowed", "fd-on-classic-bus")
    viewer = hub.open_session("web", "bob", "viewer", "", True, CollectSink())
    assert sig.send(viewer, "Fast", {}) == "not-allowed"
    # base "last": from what the bus carried
    peer.send(0x100, dbc.encode(db, "Fast", {"Counter": 1, "Speed": 33.3, "Mode": 2, "Crc": 0}))
    assert wait(lambda: abs((sig.value("Fast", "Speed") or {}).get("value", 0) - 33.3) < 1e-9,
                3)
    last = dbc.decode_message(db.message("Fast"), sig.encode("Fast", {"Mode": 3},
                                                             base="last").data, choices=False)
    assert abs(last["Speed"] - 33.3) < 1e-9 and last["Mode"] == 3, last
    cfg = CanBusConfig.from_dict(dict(hub.bus.to_dict(), tx={"enabled": False}))
    hub.update(cfg)
    assert sig.send(s, "Fast", {}) == "tx-disabled"
    sig.stop()
    hub.stop()
    SimBus.discard(name)
    print("encode / send: start values, names, ranges, the transmit policy, base last  OK")


def test_counters_and_checksums():
    name = "sig-e2e"
    peer = SimNode(name, "peer", RATE)
    rules = [{"message": "Fast", "counter": "Counter", "checksum": "Crc",
              "method": "crc8_autosar", "data_id": 0x0123, "counter_max": 14},
             {"message": "Medium", "counter": "Seq", "counter_step": 3, "checksum": "Sum",
              "method": "sum"},
             {"message": "Nope", "counter": "X"}, {"message": "Slow", "checksum": "Value",
                                                   "method": "md5"}]
    hub = make_hub(name, signals={"e2e": rules})
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    warnings = sig.snapshot()["warnings"]
    assert any("Nope" in w for w in warnings) and any("md5" in w for w in warnings), warnings
    db = load_db()
    s = hub.open_session("api", "alice", "operator", "", True, CollectSink())
    for i in range(20):
        assert sig.send(s, "Fast", {"Speed": i}) == "queued"
        assert sig.send(s, "Medium", {"Level": i}) == "queued"
    assert peer.wait(lambda p: len([f for f in p.frames() if f.can_id == 0x101]) == 20, 5)
    fast = [f.data for f in peer.frames() if f.can_id == 0x100]
    counters = [dbc.decode_message(db.message("Fast"), d)["Counter"] for d in fast]
    assert counters == [i % 15 for i in range(20)], counters
    crc = db.message("Fast").signal("Crc")
    for d in fast:
        assert d[7] == sg.crc8_autosar(b"\x23\x01" + d[:7]), d.hex()
    medium = [f.data for f in peer.frames() if f.can_id == 0x101]
    seqs = [dbc.decode_message(db.message("Medium"), d)["Seq"] for d in medium]
    assert seqs == [(3 * i) % 16 for i in range(20)], seqs
    assert all(d[7] == sum(d[:7]) & 0xFF for d in medium)
    assert crc.name == "Crc" and sig.e2e.has("Fast") and not sig.e2e.has("Slow")
    # no E2E when asked so
    raw = sig.encode("Fast", {"Speed": 1}, e2e=False)
    assert raw.data[7] == 0 and raw.data[0] & 0x0F == 0
    sig.stop()
    hub.stop()
    SimBus.discard(name)
    print("counters and checksums: counter per frame, wraps at counter_max, CRC-8 AUTOSAR "
          "with data id, sum  OK")


def test_database_replaced():
    name = "sig-replace"
    with tempfile.TemporaryDirectory() as tmp:
        peer = SimNode(name, "peer", RATE)
        hub = make_hub(name, data_dir=tmp, signals={"databases": ["bus.dbc"], "sample_ms": 0})
        sig = sg.BusSignals(hub)
        sig.start()
        assert sig.wait_loaded(10)
        assert sig.databases()[0]["error"] and not sig.snapshot()["decoding"], "not there yet"
        info = sig.put_database("bus.dbc", DBC.encode())
        assert info["loaded"] and info["messages"] == 6 and info["attached"], info
        assert sig.wait_loaded(10) and sig.snapshot()["decoding"]
        db = load_db()
        for _ in range(3):
            peer.send(0x100, dbc.encode(db, "Fast", {"Counter": 0, "Speed": 10, "Mode": 0,
                                                     "Crc": 0}))
            time.sleep(0.06)
        assert wait(lambda: len(sig.history("Fast", "Speed")["values"]) == 3, 3)
        assert sig.value("Fast", "Speed")["value"] == 10
        doubled = DBC.replace('SG_ Speed : 8|16@1+ (0.1,0) [0|6553.5] "km/h"',
                              'SG_ Speed : 8|16@1+ (0.2,0) [0|13107] "kph"')
        sig.put_database("bus.dbc", doubled.encode())
        assert sig.wait_loaded(10)
        v = sig.value("Fast", "Speed")
        assert v["value"] == 20 and v["unit"] == "kph", v
        assert sig.history("Fast", "Speed")["values"] == [], "the plots start afresh"
        assert sig.snapshot()["messages"][0]["count"] == 3, "the counts stay"
        # files that are stored but not attached are listed too
        sig.put_database("spare.dbc", DBC.encode())
        assert [(d["name"], d["attached"]) for d in sig.databases()] == [
            ("bus.dbc", True), ("spare.dbc", False)]
        # detached: decoding stops
        cfg = CanBusConfig.from_dict(dict(hub.bus.to_dict(), signals={"databases": []}))
        sig.configure(cfg)
        assert sig.wait_loaded(10)
        assert not sig.snapshot()["decoding"]
        assert not [s for s in hub.sessions() if s.kind == "signals"]
        assert sig.remove_database("spare.dbc")
        sig.stop()
        hub.stop()
        SimBus.discard(name)
    print("database replaced: decoded anew from the last frames, plots afresh; detached: "
          "no decoding  OK")


def test_echoes_decoded():
    """Frames this adapter sends (another session's) are decoded too, marked tx."""
    name = "sig-echo"
    SimNode(name, "peer", RATE)
    hub = make_hub(name)
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    s = hub.open_session("api", "alice", "operator", "", True, CollectSink())
    sig.send(s, "Slow", {"Flag": 1, "Value": -5})
    assert wait(lambda: sig.value("Slow", "Value") is not None, 3)
    snap = sig.snapshot(["Slow", "Event"])
    assert [m["name"] for m in snap["messages"]] == ["Slow", "Event"]
    assert snap["messages"][0]["tx"] and snap["messages"][1]["count"] == 0
    assert sig.values("Slow") == {"Flag": 1, "Value": -5}
    sig.stop()
    hub.stop()
    SimBus.discard(name)
    assert F_TX and CAN_EFF_FLAG
    print("echoes: what this adapter sent is decoded too (tx)  OK")


def test_reload_while_finishing():
    # the loader thread is still alive for a moment after its last look for more work (a
    # busy machine): a reload asked for then must still be done, not wait for a loader that
    # is on its way out
    hub = make_hub("sig-reload", signals={"sample_ms": 50, "history": 20})
    sig = sg.BusSignals(hub)
    finished = threading.Event()
    load_loop = sig._load_loop

    def lingering():
        load_loop()
        finished.set()
        time.sleep(0.3)

    sig._load_loop = lingering
    try:
        sig.start()
        assert finished.wait(10) and sig.wait_loaded(0)
        sig.attach_models([("bus.dbc", load_db())])
        assert sig.wait_loaded(10), "the reload was lost"
        assert sig.message("Fast").name == "Fast"
    finally:
        sig.stop()
        hub.stop()
    print("reload while the previous load is finishing: done, not lost  OK")


def test_waiting_for_the_reading():
    # (#276) a caller that needs the databases waits while they are read: blocking
    # (wait_loaded) or on the event loop (loaded, no thread held), bounded; at once while
    # none is read, and on the loader's own thread (an index listener: it would wait for
    # itself); a reading asked for again meanwhile is waited for too; one that fails
    # releases them
    hub = make_hub("sig-wait", signals={"sample_ms": 50, "history": 20})
    sig = sg.BusSignals(hub)
    gate = threading.Event()
    load_once, failures = sig._load_once, []

    def held():
        assert gate.wait(30), "the test's gate was never opened"
        load_once()

    def waiting(n):   # (a condition polled, bounded)
        end = time.monotonic() + 10
        while len(sig._waiters) < n and time.monotonic() < end:
            time.sleep(0.005)
        return len(sig._waiters)
    sig._load_once = held
    loop = asyncio.new_event_loop()
    hook = threading.excepthook
    try:
        assert sig.wait_loaded(0) and not sig.reading, "nothing is read: at once"
        assert loop.run_until_complete(sig.loaded(0)) is True
        heard = []
        sig.add_index_listener(lambda index: heard.append(sig.wait_loaded(30)))
        sig.start()                                   # (its reading held at the gate)
        assert sig.reading and sig.wait_loaded(0.05) is False, "bounded"
        assert loop.run_until_complete(sig.loaded(0.05)) is False, "bounded on the loop too"
        assert sig._waiters == [], sig._waiters
        sig.attach_models([("bus.dbc", load_db())])   # (one more round: waited for too)
        blocking = []
        th = threading.Thread(target=lambda: blocking.append(sig.wait_loaded(10)), daemon=True)
        th.start()
        task = loop.create_task(sig.loaded(10))
        loop.run_until_complete(asyncio.sleep(0))
        assert waiting(2) == 2 and not task.done(), sig._waiters
        gate.set()
        assert loop.run_until_complete(task) is True
        th.join(15)
        assert blocking == [True], blocking
        assert heard == [False, False], heard         # (each round's listener: at once)
        assert not sig.reading and sig.message("Fast").name == "Fast"
        assert sig._waiters == [], sig._waiters
        # a reading that fails (the loader's thread ends with an error): released at once
        gate.clear()

        def broken():
            assert gate.wait(30), "the test's gate was never opened"
            raise RuntimeError("the reading failed")
        sig._load_once = broken
        threading.excepthook = lambda args: failures.append(str(args.exc_value))
        sig.reload()
        loader = sig._loading
        task = loop.create_task(sig.loaded(10))
        loop.run_until_complete(asyncio.sleep(0))
        assert waiting(1) == 1, sig._waiters
        gate.set()
        assert loop.run_until_complete(task) is True, "a failed reading released its waiters"
        assert sig.wait_loaded(10) and not sig.reading
        loader.join(10)
        assert failures == ["the reading failed"], failures
    finally:
        threading.excepthook = hook
        gate.set()
        loop.close()
        sig.stop()
        hub.stop()
    print("waiting for the reading: blocking and on the loop, bounded, at once when none or "
          "on the loader's thread, a second round too, released by a failed reading  OK")


def test_rules_made_of_the_index_in_use():
    # (#282) E2E rules changed while the databases are read again: configure() reads the
    # index and makes the rules of it, the loader swaps a new index in and makes them of
    # that; each does both under one lock, so the rules are made of the index in use,
    # whichever comes last. Held here in the worst order: configure() between reading the
    # index and making its rules until the loader has made its own (without the lock) or
    # has come to the lock (with it); the loader's swap until configure() read the index.
    moved = DBC.replace("SG_ Counter : 0|4@1+", "SG_ Counter : 4|4@1+")
    hub = make_hub("sig-rules", signals={"sample_ms": 50, "history": 20})
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    caller = threading.current_thread()
    has_read, go = threading.Event(), threading.Event()
    swap, make_rules = sig._swap, sig.e2e.configure

    def held_swap(index):
        assert has_read.wait(30), "configure() never came to its rules"
        swap(index)

    def rules(wanted, index):
        if threading.current_thread() is caller:   # configure(): it has read the index
            has_read.set()
            assert go.wait(30), "the loader never came to its rules"
            make_rules(wanted, index)
        else:
            make_rules(wanted, index)
            go.set()

    class Watched:
        """The lock, telling when the loader comes to it."""

        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            if threading.current_thread() is not caller:
                go.set()
            self.lock.acquire()

        def __exit__(self, *exc):
            self.lock.release()
    lock = getattr(sig, "_rules_lock", threading.Lock())
    sig._swap, sig.e2e.configure, sig._rules_lock = held_swap, rules, Watched(lock)
    try:
        sig.attach_models([("bus.dbc", load_db(moved))])   # (read again: held at its swap)
        d = hub.bus.to_dict()
        d["signals"]["e2e"] = [{"message": "Fast", "counter": "Counter"}]
        sig.configure(CanBusConfig.from_dict(d))
        assert sig.wait_loaded(10) and not sig.reading
    finally:
        del sig._swap, sig.e2e.configure
        sig._rules_lock = lock
        has_read.set()
        go.set()
    try:
        counter = sig.e2e._rules["Fast"].counter
        assert counter is sig.message("Fast").signal("Counter"), \
            f"the rules are made of the index before (counter at bit {counter.start})"
        sig.encode("Fast")
        data = sig.encode("Fast").data
        assert data[0] == 0x10, f"the second frame's counter: {data.hex()}"
    finally:
        sig.stop()
        hub.stop()
    print("(#282) E2E rules changed while the databases are read again: made of the index "
          "in use  OK")


def test_config_section():
    b = CanBusConfig.from_dict({"name": "x"})
    assert b.signals.databases == [] and not b.signals.autostart and not b.alerts.enabled
    assert not b.mqtt.enabled and b.mqtt.frames == "off"
    b = CanBusConfig.from_dict({"name": "x", "signals": {"databases": "a.dbc",
                                                         "autostart": "yes",
                                                         "e2e": [{"message": "M",
                                                                  "colour": 1}, 5]}})
    assert b.signals.databases == ["a.dbc"] and b.signals.autostart is False
    kinds = {n.path: n.kind for n in b.input_notes}
    assert kinds["signals.e2e[0].colour"] == "unknown" and kinds["signals.e2e[1]"] == "invalid"
    d = b.to_dict()
    assert CanBusConfig.from_dict(d).to_dict() == d
    base = {"name": "x", "adapter": {"backend": "sim", "channel": "s"}}
    for signals, fragment in (({"databases": ["../a.dbc"]}, "database file name"),
                              ({"databases": ["a.dbc", "a.dbc"]}, "twice"),
                              ({"start_values": {"Speed": 1}}, "Message.Signal"),
                              ({"start_values": {"M.S": [1]}}, "number"),
                              ({"e2e": [{"message": "M"}]}, "counter or checksum"),
                              ({"e2e": [{"message": "M", "checksum": "C", "method": "md5"}]},
                               "checksum method"),
                              ({"e2e": [{"message": "M", "counter": "C", "data_id": 70000}]},
                               "data id"),
                              ({"history": 5}, "signals.history")):
        try:
            CanBusConfig.from_dict(dict(base, signals=signals)).validate_input()
        except ConfigError as e:
            assert fragment in str(e), (signals, str(e))
        else:
            raise AssertionError(signals)
    CanBusConfig.from_dict(dict(base, signals={"databases": ["bus.dbc", "more.kcd"],
                                               "e2e": [{"message": "M", "counter": "C"}],
                                               "start_values": {"M.S": 1, "M.T": "On"}})
                           ).validate_input()
    print("config: the signals section is off by default, read with notes, edits checked  OK")


def main():
    test_checksums()
    test_pack_unpack_agree_with_dbc()
    test_store()
    test_live_decoding()
    test_encode_and_send()
    test_counters_and_checksums()
    test_database_replaced()
    test_echoes_decoded()
    test_reload_while_finishing()
    test_waiting_for_the_reading()
    test_rules_made_of_the_index_in_use()
    test_config_section()
    print("\nPASS: CAN signals")


if __name__ == "__main__":
    main()
