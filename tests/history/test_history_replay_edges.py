"""Edge cases of the replay of a line's traffic history as a virtual device
(ser2netweb/engine/replay.py), in this process: the ReplayManager on a stand-in of the
AppState (a real AppConfig, a real history folder written by a HistoryStore, the line's
events and the audit records collected), the index and the matcher called directly. Fast:
loopback sockets only, no server.

Checked:
  * ReplaySpec.of(): allowed client IPs as text (split) or as anything else (refused), a
    speed that is no number / below 0.01 / a bool, a bind address that is no IP, allowed
    entries that are none, loop words, the ranges of port / idle_s / max_s;
  * which side a record is: a serial bridge's A>B is the device's;
  * the reply index: a request in two chunks (the last chunk alone is one too), a shorter
    request that begins a longer one (no new nodes), a request too long, output after a
    silence, the budget used up (truncated, also at a silence), the scan's byte limit;
    Modbus: records of other types and requests whose CRC is wrong skipped, the budget;
    the answers' count; a request answered round and round;
  * where a replay listens: a UDP mapping with / without / with a broken reply address,
    an explicit bind's and a local replay's fingerprint;
  * the manager's refusals: the web UI's port (as served, and as configured), another
    replay's port, a port another program holds (the memory set aside is given back), no
    memory left for an index; the port tried again when the first try fails, or is a
    mapping's;
  * a job: end() twice, forget() with a client connected (let go) and after the end, a
    mapping set to its port ends it, a job whose index / source is gone serves nothing, an
    unknown request answers nothing, progress before the first byte, the viewer's view;
  * a Modbus gateway's replay drops a client that speaks no Modbus/TCP;
  * a clock step within the range: played whole, at the recorded pace, not taken for
    trimmed;
  * _free_port() without IPv6 and with IPv6 switched off.

Run: python3 tests/history/test_history_replay_edges.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._history_data import START, Clock
from tests._server import free_port

from ser2netweb.config import AppConfig, MappingConfig
from ser2netweb.engine import modbus, netguard
from ser2netweb.engine import replay as RP
from ser2netweb.engine.modbus import rtu_wrap
from ser2netweb.history import records as R
from ser2netweb.history.store import HistoryStore

A, GW, U = "a00000000001", "a00000000002", "a00000000003"
MS = 1_000_000
REQ = rtu_wrap(1, bytes([3, 0, 0x10, 0, 2]))
RESP = rtu_wrap(1, bytes([3, 4, 0, 7, 0, 9]))


# ---------------------------------------------------------------------------- stand-ins
class Line:
    """A line's handle in the history: the events it got."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    def event(self, what: str, user: str = "", sid: int = 0, **details) -> None:
        self.events.append((what, user, details))


class History:
    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.on_clear: list = []
        self.lines: dict[str, Line] = {}

    def exists(self, key: str) -> bool:
        return os.path.isdir(os.path.join(self.folder, key))

    def store(self, key: str):
        return None

    def line(self, key: str) -> Line:
        return self.lines.setdefault(key, Line())


class State:
    """What ReplayManager uses of an AppState."""

    def __init__(self, folder: str, cfg: AppConfig, ui_port: int) -> None:
        self.history = History(folder)
        self.config = cfg
        self.ui_port = ui_port
        self.audits: list[tuple[str, str, str]] = []
        self.logs: list[str] = []

    def admin_serving(self):
        return "127.0.0.1", self.ui_port, False

    def audit(self, ip: str, action: str, what: str, user: str = "") -> None:
        self.audits.append((action, what, user))

    def log(self, msg: str) -> None:
        self.logs.append(msg)


def mapping(mid: str, name: str, **net) -> dict:
    return {"id": mid, "name": name, "enabled": True, "serial": {"port": f"/dev/s2n-{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": free_port(), "max_connections": 4,
                        **net}}


def config(*mappings: dict, ui_port: int = 0) -> AppConfig:
    return AppConfig.from_dict({"admin_ui": {"bind_ip": "127.0.0.1",
                                             "port": ui_port or free_port()},
                                "mappings": list(mappings)})


class Tmp:
    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix="s2n-replay-edges-")
        return self.path

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


class StepClock(Clock):
    """The test's clock, moved on by hand too (a silence in the traffic)."""

    def skip(self, ns: int) -> None:
        self.n += ns // MS


def store(folder: str, key: str, clock: Clock) -> HistoryStore:
    return HistoryStore(os.path.join(folder, key), key, limit=50 * 1024 * 1024, label=key,
                        kind="mapping", wall_ns=clock.wall, ref_ns=clock.ref)


def raw_history(folder: str, key: str = f"m-{A}") -> str:
    """A raw line's traffic: ABCD (in two chunks) -> "1", AB -> "2", a request too long
    (answered), X -> "x1" then "x2", output after a silence; the folder."""
    clock = StepClock()
    st = store(folder, key, clock)
    sid = st.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    st.to_device(sid, b"AB")
    st.to_device(sid, b"CD")              # (1 ms later: the same request)
    st.from_device(b"1")
    clock.skip(100 * MS)
    st.to_device(sid, b"AB")
    st.from_device(b"2")
    clock.skip(100 * MS)
    st.to_device(sid, b"L" * (RP.REQUEST_MAX + 1))
    st.from_device(b"too long")
    clock.skip(100 * MS)
    for answer in (b"x1", b"x2"):
        st.to_device(sid, b"X")
        st.from_device(answer)
        clock.skip(100 * MS)
    clock.skip(2000 * MS)
    st.from_device(b"on its own")         # (after a silence: no answer)
    st.close_session(sid, "done")
    st.close()
    return os.path.join(folder, key)


def gateway_history(folder: str, key: str = f"m-{GW}") -> str:
    clock = Clock()
    st = store(folder, key, clock)
    sid = st.open_session("modbus-tcp", "10.0.0.7:5020", "", "")
    st.pair("A>B", b"not modbus")          # (another type of record: skipped)
    st.to_device(sid, REQ[:-1] + bytes([REQ[-1] ^ 0x55]))   # (its CRC wrong: skipped)
    st.to_device(sid, REQ, unit=1, tid=5)
    st.from_device(RESP, sid, unit=1, tid=5)
    st.close_session(sid, "done")
    st.close()
    return os.path.join(folder, key)


def matched(index: RP.ReplyIndex, data: bytes) -> list[bytes]:
    hits: list[int] = []
    m = RP._Matcher(index)
    m.feed(data, hits)
    m.finish(hits)
    return [index.pats[h] for h in hits]


def refused(code: str, text: str, given: dict) -> None:
    try:
        RP.ReplaySpec.of(f"m-{A}", given)
    except RP.ReplayRefused as e:
        assert e.code == code and text in str(e), (given, e.code, str(e))
    else:
        raise AssertionError(f"{given} was taken")


# ---------------------------------------------------------------------------- the spec
def test_spec_parsing():
    s = RP.ReplaySpec.of(f"m-{A}", {"bind": "127.0.0.1",
                                    "allowed": "10.0.0.1, 10.0.0.0/8\n192.0.2.1 ,"})
    assert s.allowed == ["10.0.0.1", "10.0.0.0/8", "192.0.2.1"] and s.bind == "127.0.0.1", s
    s = RP.ReplaySpec.of(f"m-{A}", {"bind": "::1", "allowed": [" 10.0.0.1 ", "", "fd00::/8"]})
    assert s.allowed == ["10.0.0.1", "fd00::/8"], s.allowed
    refused("invalid", "a list of IP addresses", {"bind": "127.0.0.1", "allowed": 5})
    refused("invalid", "speed is not a number.", {"speed": "fast"})
    refused("invalid", "speed is 0 (as fast as possible) or from 0.01 to 1000.",
            {"speed": 0.001})
    refused("invalid", "speed is from 0 to 1000.", {"speed": True})
    refused("invalid", "The bind address not-an-ip is not an IP address.",
            {"bind": "not-an-ip", "allowed": ["10.0.0.1"]})
    refused("invalid", "Not an IP address or network: bogus, 300.1.1.1",
            {"bind": "127.0.0.1", "allowed": ["10.0.0.0/8", "bogus", "300.1.1.1"]})
    refused("invalid", "give both, or neither", {"allowed": ["10.0.0.1"]})
    refused("invalid", "port is from 0 to 65535.", {"port": "70000"})
    refused("invalid", "idle_s is from 10 to 86400.", {"idle_s": 5})
    refused("invalid", "max_s is from 60 to 86400.", {"max_s": "86401"})
    refused("invalid", "The session is a session number.", {"session": True})
    refused("invalid", "The end of the range is before its start.",
            {"from": "2026-12-13T10:00:00Z", "to": "2026-12-13T09:00:00Z"})
    refused("invalid", "RFC 3339", {"from": "yesterday"})
    for word, want in (("yes", True), ("on", True), ("1", True), ("0", False),
                       ("false", False), (True, True), (None, False)):
        assert RP.ReplaySpec.of(f"m-{A}", {"loop": word}).loop is want, word
    s = RP.ReplaySpec.of(f"m-{A}", {"from": "2026-12-13T10:00:00+03:00",
                                    "to": str(1_797_148_800 * 10**9), "speed": "0",
                                    "session": "3", "mode": "reply"})
    assert (s.from_ns, s.to_ns, s.speed, s.session, s.mode) == \
        (1_797_145_200 * 10**9, 1_797_148_800 * 10**9, 0.0, 3, "reply"), s


def test_device_side():
    ev = lambda rtype, payload: R.Event(1, START, rtype, 0, payload)
    assert RP._device_side(ev(R.PAIR, R.pair_payload("A>B", b"x"))) is True
    assert RP._device_side(ev(R.PAIR, R.pair_payload("B>A", b"x"))) is False
    assert RP._device_side(ev(R.FROM_DEVICE, b"x")) is True
    assert RP._device_side(ev(R.TO_DEVICE, b"x")) is False
    assert RP._device_side(ev(R.LINE_EVENT, R.json_payload({"what": "x"}))) is None


# ---------------------------------------------------------------------------- the index
def test_reply_index_of_a_raw_line():
    with Tmp() as tmp:
        folder = raw_history(tmp)
        spec = RP.ReplaySpec(f"m-{A}", mode="reply")
        ix = RP.ReplyIndex(False).build(folder, spec)
        assert not ix.truncated
        # (the request in two chunks, its last chunk alone; the shorter one; X: two answers;
        # the request too long and the output after the silence: none)
        assert sorted(ix.answers) == [b"AB", b"ABCD", b"CD", b"X"], sorted(ix.answers)
        assert ix.answers[b"ABCD"].unique == [b"1"] and ix.answers[b"CD"].unique == [b"1"]
        assert ix.answers[b"AB"].unique == [b"2"], ix.answers[b"AB"].unique
        assert ix.answers[b"X"].unique == [b"x1", b"x2"] and ix.answers[b"X"].count() == 2
        assert matched(ix, b"ABCD") == [b"ABCD"] and matched(ix, b"AB") == [b"AB"]
        assert matched(ix, b"zzCDX") == [b"CD", b"X"]
        assert (ix.first_ns, ix.last_ns) == (START + 4 * MS, START + 2515 * MS), \
            (ix.first_ns, ix.last_ns)   # (the first request's first chunk, the output on its own)

        # no room at all: nothing kept, truncated (the first commit fails at the silence)
        ix = RP.ReplyIndex(False, budget=0).build(folder, spec)
        assert ix.truncated and len(ix) == 0
        # from the second X on: its answer, then output after a silence; no room: the
        # commit at the silence fails
        tail = RP.ReplaySpec(f"m-{A}", mode="reply", from_ns=START + 413 * MS)
        ix = RP.ReplyIndex(False).build(folder, tail)
        assert list(ix.answers) == [b"X"] and ix.answers[b"X"].unique == [b"x2"], ix.answers
        ix = RP.ReplyIndex(False, budget=0).build(folder, tail)
        assert ix.truncated and len(ix) == 0
        # room for the first request alone
        small = RP.ReplyIndex(False).build(folder, RP.ReplaySpec(
            f"m-{A}", mode="reply", to_ns=START + 6 * MS))
        ix = RP.ReplyIndex(False, budget=small.size).build(folder, spec)
        assert ix.truncated and sorted(ix.answers) == [b"ABCD", b"CD"], sorted(ix.answers)
        # the scan's limit of recorded bytes: 8 reach to the answer "2", the request too
        # long is past it (what was paired before it is kept)
        with mock.patch.object(RP, "SCAN_MAX_BYTES", 8):
            ix = RP.ReplyIndex(False).build(folder, spec)
        assert ix.truncated and sorted(ix.answers) == [b"AB", b"ABCD", b"CD"], \
            sorted(ix.answers)


def test_reply_index_of_a_modbus_gateway():
    with Tmp() as tmp:
        folder = gateway_history(tmp)
        spec = RP.ReplaySpec(f"m-{GW}", mode="reply")
        ix = RP.ReplyIndex(True).build(folder, spec)
        key = (1, bytes([3, 0, 0x10, 0, 2]))
        assert list(ix.answers) == [key] and ix.answers[key].unique == [RESP[1:-2]], ix.answers
        ix = RP.ReplyIndex(True, budget=10).build(folder, spec)
        assert ix.truncated and len(ix) == 0


def test_where_a_replay_listens():
    def m(**net) -> MappingConfig:
        return MappingConfig.from_dict(mapping(U, "udp", mode="udp", **net))

    spec = RP.ReplaySpec(f"m-{U}")
    b = RP.binding(m(), spec)                 # (no reply address: it listens itself)
    assert not b.local and b.hosts == ["127.0.0.1"] and b.fingerprint[0] == "mapping", b
    for peer in ({"udp_peer_host": "10.0.0.9", "udp_peer_port": 5000},
                 {"udp_peer_host": "not-an-address", "udp_peer_port": 5000},
                 {"udp_peer_host": "0.0.0.0", "udp_peer_port": 5000}):
        b = RP.binding(m(**peer), spec)
        assert b.local and b.hosts == ["127.0.0.1"] and b.fingerprint == ("local", True), \
            (peer, b)
    out = MappingConfig.from_dict(mapping(U, "out", mode="client", remote_host="10.1.2.3",
                                          remote_port=5000))   # (connect-out: local)
    b = RP.binding(out, spec)
    assert b.local and b.hosts == ["127.0.0.1"] and b.ssl is None, b
    explicit = RP.ReplaySpec(f"m-{U}", bind="127.0.0.1", allowed=["127.0.0.1"])
    assert RP._fingerprint(m(), explicit) == ("explicit", True, ())
    assert RP._fingerprint(None, spec) == ("local", False)
    assert RP.binding(None, explicit).allowed("127.0.0.1") and \
        not RP.binding(None, explicit).allowed("10.0.0.1")


def test_free_port():
    def bindable(port: int) -> bool:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
        return True

    with mock.patch.object(socket, "has_ipv6", False):
        port = RP._free_port()
    assert 0 < port < 65536 and bindable(port), port
    real = socket.socket

    def no_v6(family=socket.AF_INET, *args, **kw):
        if family == socket.AF_INET6:
            raise OSError(97, "Address family not supported by protocol")
        return real(family, *args, **kw)

    with mock.patch.object(socket, "has_ipv6", True), mock.patch.object(socket, "socket", no_v6):
        port = RP._free_port()
    assert 0 < port < 65536 and bindable(port), port


# ---------------------------------------------------------------------------- the manager
def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


def manager_for(tmp: str, *mappings: dict, ui_port: int = 0):
    raw_history(os.path.join(tmp, "history"))
    state = State(os.path.join(tmp, "history"), config(*mappings, ui_port=ui_port),
                  ui_port or free_port())
    return state, RP.ReplayManager(state)


def start_refused(mgr, code: str, text: str, **spec) -> None:
    try:
        run(mgr.start(RP.ReplaySpec(f"m-{A}", **spec), user="ali"))
    except RP.ReplayRefused as e:
        assert e.code == code and text in str(e), (spec, e.code, str(e))
    else:
        raise AssertionError(f"a replay {spec} was started")


def test_port_refusals():
    with Tmp() as tmp:
        ui = free_port()
        state, mgr = manager_for(tmp, mapping(A, "alpha"), ui_port=ui)
        assert state.admin_serving()[1] == ui == state.config.admin_ui.port
        start_refused(mgr, "port", f"Port {ui} is the web UI's.", port=ui)
        state.ui_port = free_port()   # (served elsewhere now; config.json still names it)
        start_refused(mgr, "port", "admin UI's port", port=ui)
        with socket.socket() as holder:   # (another program's)
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            taken = holder.getsockname()[1]
            for mode in ("timed", "reply"):
                start_refused(mgr, "port", "The port can't be opened", port=taken, mode=mode)
                assert mgr.memory == 0 and not mgr.running(), (mode, mgr.memory)
        mgr.memory = RP.MEMORY_MAX       # (the replays running hold it all)
        start_refused(mgr, "busy", "memory set aside", mode="reply")
        mgr.memory = 0

        async def two():
            job = await mgr.start(RP.ReplaySpec(f"m-{A}", mode="reply"), user="ali")
            try:
                await mgr.start(RP.ReplaySpec(f"m-{A}", port=job.port), user="ali")
            except RP.ReplayRefused as e:
                assert e.code == "port" and \
                    f"Port {job.port} is taken by another replay." == str(e), str(e)
            else:
                raise AssertionError("two replays on one port")
            assert mgr.memory == job._reserved > 0
            await mgr.close()
            assert mgr.memory == 0 and job.state == "ended" and job.why == "shutdown"
        run(two())


def test_tls_files_unreadable():
    """A TLS server mapping whose certificate and key can't be read (gone, or no longer
    readable since it was saved): its replay is refused ("port", the files' text), never an
    error out of start() (the REST API's 500), and nothing is kept."""
    with Tmp() as tmp:
        gone = os.path.join(tmp, "gone.pem")
        state, mgr = manager_for(tmp, mapping(A, "alpha", tls=True, tls_cert=gone,
                                              tls_key=os.path.join(tmp, "gone.key")))
        for spec in ({}, {"mode": "reply"}, {"bind": "127.0.0.1"}):
            try:   # (an explicit bind is an admin's)
                run(mgr.start(RP.ReplaySpec(f"m-{A}", **spec), user="ali", admin=True))
            except RP.ReplayRefused as e:
                assert e.code == "port" and f"The TLS file {gone} can't be read" in str(e), \
                    (spec, e.code, str(e))
            else:
                raise AssertionError(f"a replay {spec} was started")
            assert mgr.memory == 0 and not mgr.running(), (spec, mgr.memory)
        try:
            RP.binding(state.config.get_mapping(A), RP.ReplaySpec(f"m-{A}"))
        except RP.ConfigError as e:
            assert gone in str(e), str(e)
        else:
            raise AssertionError("a binding with TLS files that can't be read")


def test_port_tried_again():
    with Tmp() as tmp:
        state, mgr = manager_for(tmp, mapping(A, "alpha"))
        wanted = []

        def port_wanted(port):     # (the first port it gets is a stopped mapping's)
            wanted.append(port)
            return len(wanted) == 1

        real = netguard.start_server
        calls = []

        async def flaky(*args, **kw):   # (the first bind fails: another one is tried)
            calls.append(args[2])
            if len(calls) == 1:
                raise netguard.BindError(98, "address in use")
            return await real(*args, **kw)

        async def go():
            with mock.patch.object(mgr, "port_wanted", port_wanted), \
                    mock.patch.object(netguard, "start_server", flaky):
                job = await mgr.start(RP.ReplaySpec(f"m-{A}"), user="ali")
            assert len(calls) == 3 and len(wanted) == 2 and job.port == wanted[1], \
                (calls, wanted, job.port)
            assert job.port != wanted[0]
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            w.close()
            await mgr.close()
        run(go())


def test_port_past_all_mappings():
    """The system gives free ports in their order (Windows): those of all mappings, one after
    the other, then the replay's."""
    names = ["b%011d" % n for n in range(12)]
    with Tmp() as tmp:
        state, mgr = manager_for(tmp, mapping(A, "alpha"), *(mapping(i, i) for i in names))
        first = 40000

        async def in_order(on_client, hosts, port, **kw):
            nonlocal first
            first += 1
            return mock.Mock(sockets=[mock.Mock(getsockname=lambda at=first: ("127.0.0.1", at))])
        for n, i in enumerate(names):
            state.config.get_mapping(i).network.port = 40001 + n

        async def go():
            with mock.patch.object(netguard, "start_server", in_order):
                job = await mgr.start(RP.ReplaySpec(f"m-{A}"), user="ali")
            assert job.port == 40013 and not job._over(), (job.port, job._over())
            await mgr.close()
        run(go())


def test_job_ends_and_forgets():
    with Tmp() as tmp:
        state, mgr = manager_for(tmp, mapping(A, "alpha"))

        async def go():
            job = await mgr.start(RP.ReplaySpec(f"m-{A}", mode="reply"), user="ali")
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            w.write(b"ABCD")
            assert await asyncio.wait_for(r.readexactly(1), 10) == b"1"
            # an unknown request: nothing; the one recorded twice: round and round
            assert job._pick(b"never") == b""
            assert [job._pick(b"X") for _ in range(3)] == [b"x1", b"x2", b"x1"]
            assert job._over() == ""
            # a mapping set to the replay's port ends it
            other = mapping("a00000000099", "other")
            other["network"]["port"] = job.port
            cfg, state.config = state.config, config(mapping(A, "alpha"), other)
            assert job._over() == "port taken by a mapping", job._over()
            state.config = cfg
            # forget: the client let go at once, the end follows in a task
            job.forget("history cleared")
            assert job.index is None and mgr.memory == 0
            assert await asyncio.wait_for(r.read(), 10) == b""
            # (end() says "ended" at once, then closes the port and records the end: wait
            # for that record - how long the port takes to close depends on the Python)
            deadline = time.monotonic() + 10

            def ends():
                return [e for e in state.history.lines[f"m-{A}"].events
                        if e[0] == "replay-end"]

            while job.state != "ended" or not ends():
                assert time.monotonic() < deadline, (job.state, ends())
                await asyncio.sleep(0.01)
            assert job.why == "history cleared"
            job.forget("again")            # (ended: nothing)
            assert not await job.end("stopped") and job.why == "history cleared"
            # a job whose index / source is gone serves nothing (nothing is read)
            client = RP._Client(None, "x")
            assert await job._answer(client, None) is None
            assert await job._answer_modbus(client, None) is None
            assert await job._play(client, None) is None   # (a reply job: no source)
            assert len(ends()) == 1 and ends()[0][2]["why"] == "history cleared", ends()
            assert ("replay_end", f"alpha (m-{A}): {job.address}, history cleared", "") in \
                state.audits, state.audits
        run(go())


def test_timed_job_views():
    with Tmp() as tmp:
        state, mgr = manager_for(tmp, mapping(A, "alpha"))

        async def go():
            # a timed source closed while its next batch is read keeps nothing of it
            src = RP._Source(os.path.join(tmp, "history", f"m-{A}"), RP.ReplaySpec(f"m-{A}"),
                             mgr)
            src.closed = True
            await src._load()
            assert src.reads == 1 and src.cache == [] and not src.complete and \
                mgr.memory == 0, (src.reads, src.cache, mgr.memory)
            src.close_reader()
            job = await mgr.start(RP.ReplaySpec(f"m-{A}", speed=0), user="ali")
            client = RP._Client(None, "10.0.0.1:1")
            assert job.progress(client) == 0.0     # (nothing played to it yet)
            client.position = job.end_ns
            assert job.progress(client) == 1.0
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            got = b""
            while not got.endswith(b"on its own"):
                piece = await asyncio.wait_for(r.read(4096), 10)
                assert piece, got
                got += piece
            assert got == b"12too longx1x2on its own", got
            view = job.to_dict(content=False)
            assert view["port"] is None and view["address"] is None and \
                all("peer" not in p for p in view["players"]), view
            assert job.to_dict()["port"] == job.port
            w.close()
            assert (await mgr.stop(job.id, user="veli")) is job and job.why == "stopped"
            assert mgr.list()[0]["state"] == "ended"
            assert await mgr.stop("nope") is None
        run(go())


class SetClock:
    """A wall clock (and the steady one with it) that moves when told; `off` is what a step
    changes."""

    def __init__(self) -> None:
        self.steady, self.off = 1000 * 10**9, START

    def wall(self) -> int:
        return self.steady + self.off

    def ref(self) -> int:
        return self.steady


def test_timed_replay_leaves_the_echo_out():
    key = f"m-{A}"
    with Tmp() as tmp:
        state = State(tmp, config(mapping(A, "alpha")), free_port())
        st = HistoryStore(os.path.join(tmp, key), key, limit=50 * 1024 * 1024, label=key,
                          kind="mapping")
        state.history.store = lambda _key: st
        for piece, echo in ((b"typed", True), (b"Hello", False), (b"typed", True), (b"!", False),
                            (b"typed", True)):
            st.from_device(piece, 0, **({"dropped": True, "echo": True} if echo else {}))
        st.flush().result(10)

        async def play():
            mgr = RP.ReplayManager(state)
            job = await mgr.start(RP.ReplaySpec(key, speed=0), user="ali")
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            try:
                got = await asyncio.wait_for(r.readexactly(6), 15)
                t0 = time.monotonic()
                while job.reached is None and time.monotonic() < t0 + 20:
                    await asyncio.sleep(0.01)
                assert got == b"Hello!" and job.reached == 1.0, (got, job.reached)
            finally:
                w.close()
                await mgr.stop(job.id)
        try:
            run(play())
        finally:
            st.close()
    print("timed replay: the adapter's echo is left out  OK")


def test_timed_replay_across_a_clock_step():
    """The clock set while the line recorded: everything after the start of the range is
    played, at the recorded pace, and records dated earlier do not look trimmed."""
    s = 10**9
    key = f"m-{A}"

    async def play(mgr, n: int, **spec):
        job = await mgr.start(RP.ReplaySpec(key, **spec), user="ali")
        r, w = await asyncio.open_connection("127.0.0.1", job.port)
        t0, got = time.monotonic(), b""
        try:
            while len(got) < n:
                piece = await asyncio.wait_for(r.read(4096), 15)
                assert piece, got
                got += piece
            took = time.monotonic() - t0
            while job.reached is None and time.monotonic() < t0 + 20:
                await asyncio.sleep(0.01)
            assert job._over() == "", (job._over(), got)
        finally:
            w.close()
            await mgr.stop(job.id)
        assert job.reached == 1.0, job.reached
        return got, took, job.to_dict()

    def recorded(folder: str, step_s: int, gap_ns: int, segment: int | None = None,
                 big: int = 0):
        clock = SetClock()
        st = HistoryStore(os.path.join(folder, key), key, limit=50 * 1024 * 1024, label=key,
                          kind="mapping", wall_ns=clock.wall, ref_ns=clock.ref,
                          segment_bytes=segment)
        begin = clock.wall()
        for i in range(10):
            if i == 5:
                clock.off += step_s * s
                begin = clock.wall()
            st.from_device(os.urandom(big) if big and i < 5 else b"%d" % i)
            clock.steady += gap_ns
            st.flush().result(10)
        return st, begin

    for step in (-3 * 3600, 3600, 0):
        with Tmp() as tmp:
            state = State(tmp, config(mapping(A, "alpha")), free_port())
            mgr = RP.ReplayManager(state)
            st, begin = recorded(tmp, step, s // 10)
            state.history.store = lambda _key, st=st: st
            try:
                got, _took, job = run(play(mgr, 10, speed=0))
                assert got == b"0123456789", (step, got)
                assert job["to"] == job["recorded"]["last"], job
                # as recorded: 0.9 s in all, whatever the clock did
                got, took, _job = run(play(mgr, 10, speed=1.0))
                assert got == b"0123456789" and 0.6 < took < 8, (step, took, got)
                got, _took, _job = run(play(mgr, 5, speed=0, from_ns=begin, to_ns=begin + s))
                assert got.endswith(b"56789"), (step, got)
            finally:
                st.close()
    # the oldest segments are dated after the range: nothing was trimmed, until it is
    with Tmp() as tmp:
        state = State(tmp, config(mapping(A, "alpha")), free_port())
        mgr = RP.ReplayManager(state)
        st, begin = recorded(tmp, -3 * 3600, 10 * s, segment=64 * 1024, big=70_000)
        state.history.store = lambda _key: st
        try:
            assert st.usage()["segments"] > 2 and st.usage()["oldest"] > begin, st.usage()
            got, _took, _job = run(play(mgr, 5, speed=0, from_ns=begin, to_ns=begin + 100 * s))
            assert got == b"56789", got

            async def trimmed():
                job = await mgr.start(RP.ReplaySpec(key, speed=0), user="ali")
                assert job._over() == "", job._over()
                await asyncio.wait_for(asyncio.wrap_future(st.clear()), 10)
                assert job._over() == "history trimmed", job._over()
                await mgr.stop(job.id)
            run(trimmed())
        finally:
            st.close()
    print("timed replays across a clock step: all of the range, at the recorded pace, not "
          "taken for trimmed  OK")


def test_modbus_replay_drops_a_client_that_is_no_modbus_tcp():
    with Tmp() as tmp:
        gateway_history(os.path.join(tmp, "history"))
        state = State(os.path.join(tmp, "history"),
                      config(mapping(GW, "gw", protocol="modbus")), free_port())
        mgr = RP.ReplayManager(state)

        async def go():
            job = await mgr.start(RP.ReplaySpec(f"m-{GW}", mode="reply"), user="ali")
            assert job.modbus_tcp
            r, w = await asyncio.open_connection("127.0.0.1", job.port)
            w.write(modbus.build_tcp_adu(7, 1, bytes([3, 0, 0x10, 0, 2])))
            got = await asyncio.wait_for(r.readexactly(6 + 1 + 6), 10)
            assert got == modbus.build_tcp_adu(7, 1, RESP[1:-2]), got
            w.write(b"\x00\x01\x00\x01\x00\x06\x01\x03\x00\x00\x00\x01")   # (protocol 1)
            assert await asyncio.wait_for(r.read(), 10) == b""
            w.close()
            assert job.answered == 1
            await mgr.close()
        run(go())


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        started = time.monotonic()
        t()
        print(f"ok {t.__name__} ({time.monotonic() - started:.2f}s)")
    print(f"PASS: {len(tests)} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
