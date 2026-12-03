"""CanClient and SyncCanClient against the fake server: the connection (bearer token,
subprotocol, hello), subscriptions, sending and its results, periodic jobs, locks,
settings, the clock estimate, reconnecting with the frames missed in between, loss
reports, TLS (CA file, pinned fingerprint). Binds 127.0.0.1 only."""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import threading
import time
import unittest

from fakeserver import ADMIN, OPERATOR, VIEWER, FakeServer, make_cert
from support import skip, until

from ser2netweb_can import (AuthError, CanClient, Event, Frame, NotFound, RequestRefused,
                            SyncCanClient, TlsError, outgoing)
from ser2netweb_can.client import MATCH_NOTHING
from ser2netweb_can.frames import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_FD, F_TX
from ser2netweb_can.tls import TlsOptions, fingerprint_of, format_fingerprint


def frames_of(client: SyncCanClient, n: int, timeout: float = 10.0) -> list:
    out = []
    deadline = time.monotonic() + timeout
    while len(out) < n and time.monotonic() < deadline:
        item = client.recv(0.2)
        if isinstance(item, Frame):
            out.append(item)
    return out


def events_of(client: SyncCanClient, kind: str, timeout: float = 10.0) -> Event:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = client.recv(0.2)
        if isinstance(item, Event) and item.kind == kind:
            return item
    raise AssertionError(f"no {kind} event")


def quiet(client: SyncCanClient, seconds: float = 0.6) -> list:
    """What arrives in the next `seconds` (expected: nothing)."""
    got = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        item = client.recv(0.1)
        if item is not None:
            got.append(item)
    return got


class Connecting(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = FakeServer()
        self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()

    def test_hello_and_headers(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            self.assertEqual((c.bus_id, c.bus_name), (self.srv.bus_id, "lab-can"))
            self.assertEqual(c.client.session, 1)
            self.assertEqual(c.snapshot["link"]["state"], "error-active")
            h = self.srv.ws_headers[0]
            self.assertEqual(h["authorization"], f"Bearer {OPERATOR}")
            self.assertEqual(h["sec-websocket-protocol"], "ser2netweb.can.v1")
            self.assertTrue(h["user-agent"].startswith("ser2netweb-can/"))
            sub = [d for _s, op, d in self.srv.controls if op == "subscribe"][0]
            self.assertEqual((sub["filters"], sub["errors"], sub["own"]), ([], True, False))
            self.assertEqual(sub["after_seq"], 0)       # the hello's last frame
        until(lambda: self.srv.closed_sessions == 1, what="the session closed")

    def test_bus_by_id_name_and_case(self) -> None:
        for ref in (self.srv.bus_id, "lab-can", "LAB-CAN"):
            with SyncCanClient(self.srv.url, ref, OPERATOR) as c:
                self.assertEqual(c.bus_id, self.srv.bus_id)
        with self.assertRaises(NotFound) as e:
            SyncCanClient(self.srv.url, "other", OPERATOR)
        self.assertIn("lab-can", str(e.exception))
        # found in the list of buses: a name is never asked for as an id (a 404 each time)
        asked = [path for method, path, _h, _b in self.srv.requests if method == "GET"
                 and not path.endswith("/stream")]
        self.assertEqual(asked, ["/api/v1/can/buses"] * 4)

    def test_bus_ids_before_names(self) -> None:
        from ser2netweb_can.rest import RestClient
        rest = RestClient("http://127.0.0.1:1")
        listed = [{"id": "abc", "name": "x"}, {"id": "b2", "name": "abc"},
                  {"id": "c3", "name": "Twin"}, {"id": "d4", "name": "twin"}]
        rest.buses = lambda: listed  # type: ignore[method-assign]
        self.assertEqual(rest.bus("abc")["id"], "abc", "an id before another bus's name")
        self.assertEqual(rest.bus("ABC")["id"], "b2", "ids are not matched ignoring case")
        self.assertEqual(rest.bus("twin")["id"], "d4", "the name as written first")
        with self.assertRaises(NotFound) as e:
            rest.bus("TWIN")
        self.assertIn("more than one CAN bus", str(e.exception))

    def test_bad_token(self) -> None:
        with self.assertRaises(AuthError):
            SyncCanClient(self.srv.url, "lab-can", "nope")
        with self.assertRaises(AuthError):
            SyncCanClient(self.srv.url, "lab-can", None)

    def test_prefix(self) -> None:
        srv = FakeServer(prefix="/s2n")
        srv.start()
        try:
            with SyncCanClient(srv.url + "/", "lab-can", OPERATOR) as c:
                srv.inject(0x100, b"\x01")
                self.assertEqual(frames_of(c, 1)[0].can_id, 0x100)
        finally:
            srv.stop()

    def test_token_refused_on_reconnect_ends_the_client(self) -> None:
        c = SyncCanClient(self.srv.url, "lab-can", OPERATOR)
        try:
            c.client.token = "revoked"
            self.srv.kick()
            self.assertEqual(events_of(c, "disconnected").kind, "disconnected")
            closed = events_of(c, "closed")
            self.assertIn("401", closed.data["reason"])
            until(lambda: c.closed, what="the client closed")
        finally:
            c.close()


class Streaming(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = FakeServer(fd=True)
        self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()

    def test_filters_errors_and_flags(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR,
                           filters=[(0x100, 0x700), (0x18DA0000 | CAN_EFF_FLAG, 0x9FFF0000)],
                           errors=False) as c:
            self.srv.inject(0x123, b"\x01")                         # passes 100:700
            self.srv.inject(0x223, b"\x02")                         # does not
            self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(12), F_FD | 0x02)
            self.srv.inject(CAN_ERR_FLAG | 0x004, bytes(8))         # errors=False
            self.srv.inject(0x7DF | CAN_RTR_FLAG, b"", 0, 0, 3)     # no filter matches
            got = frames_of(c, 2)
            self.assertEqual([f.can_id for f in got], [0x123, 0x18DAF110 | CAN_EFF_FLAG])
            self.assertTrue(got[1].fd and got[1].brs and got[1].extended)
            self.assertEqual(got[1].id, 0x18DAF110)
            self.assertEqual(quiet(c), [])
            c.subscribe(filters=[], errors=True)
            self.srv.inject(CAN_ERR_FLAG | 0x004, bytes([0, 0x10, 0, 0, 0, 0, 0, 0x80]))
            self.srv.inject(0x7DF | CAN_RTR_FLAG, b"", 0, 0, 3)
            err, rtr = frames_of(c, 2)
            self.assertTrue(err.error)
            self.assertEqual(err.id, 0x004)
            self.assertEqual((rtr.remote, rtr.length, rtr.data), (True, 3, b""))

    def test_send_results(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            results = c.send([outgoing(0x321, b"\xAA"), outgoing(0x18DAF110, b"\x01\x02"),
                              outgoing(0x7DF, remote=True, length=8),
                              outgoing(0x123, bytes(21), fd=True, brs=True)])
            self.assertEqual([r.result for r in results], ["sent"] * 4)
            self.assertEqual(len({r.seq for r in results}), 4)
            sent = [r for _s, _u, r in self.srv.sent]
            self.assertEqual([r.can_id for r in sent], [0x321, 0x18DAF110 | CAN_EFF_FLAG,
                                                        0x7DF | CAN_RTR_FLAG, 0x123])
            self.assertEqual((sent[2].length, sent[3].length, sent[3].flags), (8, 24, 3))
            self.assertEqual({u for _s, u, _r in self.srv.sent}, {"alice"})
            self.srv.tx_result = "tx-disabled"
            r = c.send([outgoing(0x1, b"")])[0]
            self.assertEqual((r.ok, r.result), (False, "tx-disabled"))
            self.srv.tx_result, self.srv.tx_silent = "", True
            r = c.send([outgoing(0x2, b"")], timeout=0.5)[0]
            self.assertEqual(r.result, "timeout")

    def test_raw_dlc(self) -> None:
        """A classic frame of 8 bytes with a DLC of 9..15: its flag bits in the stream's
        SEND, refused as raw-dlc-off unless the bus runs cc-len8-dlc, its echo carries it;
        a periodic job's frame has it as "dlc"."""
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, own=True) as c:
            frame = outgoing(0x123, bytes(range(8)), dlc=12)
            self.assertEqual(c.send([frame])[0].result, "raw-dlc-off")
            self.srv.settings["cc_len8_dlc"] = True
            r = c.send([frame])[0]
            self.assertTrue(r.ok, r)
            self.assertEqual(self.srv.sent[-1][2].flags, 0xC << 4)
            echo = next(f for f in iter(lambda: c.recv(5), None) if isinstance(f, Frame))
            self.assertEqual((echo.raw_dlc, echo.dlc, echo.length), (12, 12, 8))
            self.assertEqual(frame.to_json()["dlc"], 12)
            job = c.periodic_add(frame, 0.05, count=1)
            self.assertTrue(job)
            add = [d for _s, op, d in self.srv.controls if op == "periodic_add"][-1]
            self.assertEqual(add["frame"]["dlc"], 12)
        for bad in (lambda: outgoing(0x123, bytes(7), dlc=12), lambda: outgoing(0x123, dlc=9,
                                                                              remote=True),
                    lambda: outgoing(0x123, bytes(8), dlc=16),
                    lambda: outgoing(0x123, bytes(8), dlc=12, fd=True)):
            with self.assertRaises(ValueError):
                bad()

    def test_classic_bus_refuses_fd(self) -> None:
        srv = FakeServer(fd=False)
        srv.start()
        try:
            with SyncCanClient(srv.url, "lab-can", VIEWER) as viewer, \
                    SyncCanClient(srv.url, "lab-can", OPERATOR) as op:
                self.assertEqual(op.send([outgoing(0x1, bytes(12), fd=True)])[0].result,
                                 "fd-on-classic-bus")
                self.assertEqual(viewer.send([outgoing(0x1, b"")])[0].result, "not-allowed")
        finally:
            srv.stop()

    def test_own_echoes_and_other_sessions(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, own=True) as a, \
                SyncCanClient(self.srv.url, "lab-can", ADMIN) as b:
            r = a.send([outgoing(0x111, b"\x01")])[0]
            echo = frames_of(a, 1)[0]
            self.assertEqual((echo.seq, echo.echo), (r.seq, True))
            self.assertTrue(a.is_own(echo))
            other = frames_of(b, 1)[0]
            self.assertEqual(other.seq, r.seq)
            self.assertTrue(other.echo)
            self.assertFalse(b.is_own(other))
            b.send([outgoing(0x222, b"\x02")])
            self.assertEqual(frames_of(a, 1)[0].can_id, 0x222)
            self.assertEqual(quiet(b), [])                 # own=False: not its own echo

    def test_submit_with_callback_from_threads(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            results = []
            lock = threading.Lock()

            def got(r: object) -> None:
                with lock:
                    results.append(r)

            def sender(base: int) -> None:
                for i in range(50):
                    c.submit([outgoing(base + i, bytes([i]))], got)

            threads = [threading.Thread(target=sender, args=(b,)) for b in (0x100, 0x200)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            until(lambda: len(results) == 100, what="100 results")
            self.assertTrue(all(r.ok for r in results))
            mine = [r.can_id for _s, _u, r in self.srv.sent if r.can_id < 0x200]
            self.assertEqual(mine, sorted(mine), "one thread's frames stay in order")

    def test_periodic(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as tx, \
                SyncCanClient(self.srv.url, "lab-can", ADMIN, filters=[(0x555, 0x7FF)]) as rx:
            job = tx.periodic_add(outgoing(0x555, b"\x55"), 0.05)
            self.assertEqual(job.server_id, "j1")
            got = frames_of(rx, 3)
            self.assertEqual([f.can_id for f in got], [0x555] * 3)
            self.assertTrue(all(f.echo and f.origin == 1 for f in got))
            # after a reconnect the job is added again
            self.srv.kick(abort=True)
            until(lambda: job.server_id not in (None, "j1") and tx.connected,
                  what="the job added again")
            before = len(self.srv.ring)
            until(lambda: len(self.srv.ring) > before + 2, what="frames of the new job")
            tx.periodic_remove(job)
            self.assertIn("periodic_remove", [op for _s, op, _d in self.srv.controls])
            counted = tx.periodic_add(outgoing(0x556, b""), 0.02, count=3)
            self.assertEqual([d for _s, op, d in self.srv.controls if op == "periodic_add"][-1]
                             ["count"], 3)
            self.assertIsNotNone(counted.server_id)

    def test_requests(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c, \
                SyncCanClient(self.srv.url, "lab-can", VIEWER) as v:
            reply = c.lock(5, "flashing", ["tx"])
            self.assertEqual(reply["lock"]["user"], "alice")
            ev = events_of(v, "lock")
            self.assertEqual(ev.data["locks"][0]["note"], "flashing")
            self.assertEqual(v.snapshot["locks"][0]["user"], "alice")
            with self.assertRaises(RequestRefused) as e:
                v.lock(5)
            self.assertEqual(e.exception.code, "forbidden")
            c.unlock()
            c.settings(bitrate=250000)
            sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
            self.assertEqual(sent["bitrate"], 250000)
            self.assertEqual(sent["listen_only"], False)    # the rest as the server had it
            self.assertEqual(c.snapshot["settings"]["actual"]["bitrate"], 250000)
            self.assertEqual(events_of(v, "settings").data["settings"]["actual"]["bitrate"],
                             250000)
            with self.assertRaises(ValueError):
                c.settings(speed=1)
            # the modes for driver tests and TDC; CAN FD off takes non-ISO and TDC back to not
            # asked for, a TDC mode the values it can't have (as the server's PUT does)
            c.settings(fd_non_iso=True, cc_len8_dlc=True, tdc_mode="manual", tdcv=4, tdco=10,
                       tdcf=2)
            sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
            self.assertEqual((sent["fd_non_iso"], sent["cc_len8_dlc"], sent["tdc_mode"],
                              sent["tdcv"], sent["tdco"], sent["tdcf"]),
                             (True, True, "manual", 4, 10, 2))
            c.settings(tdc_mode="auto", tdco=12)
            sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
            self.assertEqual((sent["tdc_mode"], sent["tdcv"], sent["tdco"], sent["tdcf"]),
                             ("auto", 0, 12, 2))
            c.settings(fd=False)
            sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
            self.assertEqual((sent["fd"], sent["fd_non_iso"], sent["tdc_mode"], sent["tdco"],
                              sent["cc_len8_dlc"]), (False, False, "", 0, True))
            with self.assertRaises(ValueError):
                c.settings(tdc_mode="on")
            self.srv.operators_may_configure = False
            with self.assertRaises(RequestRefused):
                c.settings(bitrate=125000)
            c.flush()
            c.busrestart()

    def test_replies_without_req(self) -> None:
        srv = FakeServer(echo_req=False)
        srv.start()
        try:
            with SyncCanClient(srv.url, "lab-can", OPERATOR) as c:
                c.flush()
                c.lock(1)
                c.unlock()
        finally:
            srv.stop()

    def test_clock(self) -> None:
        srv = FakeServer(clock_skew_ns=7_000_000_000)
        srv.start()
        try:
            with SyncCanClient(srv.url, "lab-can", OPERATOR, clock_samples=7) as c:
                est = until(lambda: c.clock if c.clock and c.clock.samples else None,
                            what="the clock estimate")
                self.assertEqual(est.samples, 7)
                self.assertLess(abs(est.offset_ns - 7_000_000_000), 500_000_000)
                self.assertGreater(est.rtt_ns, 0)
                f = srv.inject(0x1, b"")
                self.assertLess(abs(c.to_local_ns(f.ts) - time.time_ns()), 1_000_000_000)
        finally:
            srv.stop()

    def test_reconnect_resumes(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            self.srv.inject(0x10, b"\x01")
            self.assertEqual(frames_of(c, 1)[0].can_id, 0x10)
            self.srv.kick(abort=True)
            self.srv.inject_quietly(5)            # while the client is away
            events_of(c, "disconnected")
            rec = events_of(c, "reconnected")
            got = frames_of(c, 5)
            self.assertEqual([f.data[0] for f in got], [0, 1, 2, 3, 4])
            self.assertEqual(rec.data["after_seq"], 1)
            self.assertEqual(c.stats["reconnects"], 1)
            subs = [d for _s, op, d in self.srv.controls if op == "subscribe"]
            self.assertEqual(subs[-1]["after_seq"], 1)

    def test_gap_when_the_ring_moved_on(self) -> None:
        srv = FakeServer(ring_max=10)
        srv.start()
        try:
            with SyncCanClient(srv.url, "lab-can", OPERATOR) as c:
                srv.inject(0x10, b"\x01")
                frames_of(c, 1)
                srv.kick(abort=True)
                srv.inject_quietly(25)            # 15 of them fall out of the ring
                gap = events_of(c, "gap")
                self.assertEqual((gap.data["after_seq"], gap.data["missed"]), (1, 15))
                got = frames_of(c, 10)
                self.assertEqual(got[0].seq, 17)
                self.assertEqual((c.stats["gaps"], c.stats["missed"]), (1, 15))
        finally:
            srv.stop()

    def test_after_seq_older_than_the_server_keeps(self) -> None:
        # one subscribe replays at most replay_max frames: what it leaves out of a full
        # ring is a gap at once, as is what fell out of the ring before
        srv = FakeServer(ring_max=200, replay_max=50)
        srv.start()
        try:
            srv.inject_quietly(200)
            with SyncCanClient(srv.url, "lab-can", OPERATOR, after_seq=0) as c:
                gap = c.recv(5)
                self.assertIsInstance(gap, Event)
                self.assertEqual((gap.kind, gap.data["after_seq"], gap.data["missed"]),
                                 ("gap", 0, 150))
                got = frames_of(c, 50)
                self.assertEqual((got[0].seq, got[-1].seq, len(got)), (151, 200, 50))
                self.assertEqual((c.stats["gaps"], c.stats["missed"]), (1, 150))
                # a subscribe asked for later goes the same way
                c.subscribe(after_seq=100)
                gap = events_of(c, "gap")
                self.assertEqual((gap.data["after_seq"], gap.data["missed"]), (100, 50))
            srv.inject_quietly(100)          # the ring: 101..300
            with SyncCanClient(srv.url, "lab-can", OPERATOR, after_seq=10) as c:
                gap = c.recv(5)
                self.assertEqual((gap.kind, gap.data["missed"], gap.data["first_seq"]),
                                 ("gap", 240, 101))
        finally:
            srv.stop()

    def test_bus_started_anew_while_away(self) -> None:
        # the client saw #1..#100 of the old run; the new run has 150 frames by the time
        # it is back, the ring keeps 120 of them: it takes those, says what is gone, and
        # the old run's session ids mean nothing any more
        srv = FakeServer(ring_max=120)
        srv.start()
        try:
            srv.inject_quietly(100)
            with SyncCanClient(srv.url, "lab-can", OPERATOR, after_seq=0) as c:
                self.assertEqual(c.client.session, 1)
                self.assertEqual(frames_of(c, 100)[-1].seq, 100)
                srv.kick(abort=True)
                srv.restart(close=False, first_session=5)
                srv.inject_quietly(150)
                events_of(c, "reconnected")
                gap = events_of(c, "gap")
                self.assertEqual((gap.data["reset"], gap.data["after_seq"], gap.data["missed"]),
                                 (True, 100, 30))
                got = frames_of(c, 120)
                self.assertEqual([f.seq for f in got], list(range(31, 151)))
                self.assertEqual(c.client.session, 6)
                self.assertEqual(c.client.last_seq, 150)
                # session 1 of the new run is somebody else: its frames are not this one's
                srv.inject(0x222, b"\x01", F_TX, origin=1)
                other = frames_of(c, 1)
                self.assertEqual([f.can_id for f in other], [0x222])
                self.assertFalse(c.is_own(other[0]))
                subs = [d for _s, op, d in srv.controls if op == "subscribe"]
                self.assertEqual(subs[-1]["after_seq"], 0)
        finally:
            srv.stop()

    def test_bus_restart_closes_and_the_client_takes_the_new_run(self) -> None:
        # the server ends the stream (closed, 4001) as the bus restarts; the new run's
        # numbers are below the client's: none of its frames is skipped
        srv = FakeServer()
        srv.start()
        try:
            srv.inject_quietly(100)
            with SyncCanClient(srv.url, "lab-can", OPERATOR, after_seq=0) as c:
                frames_of(c, 100)
                srv.restart(close=True)
                srv.inject_quietly(30)
                gap = events_of(c, "gap")
                self.assertEqual((gap.data["reset"], gap.data["missed"]), (True, 0))
                got = frames_of(c, 30)
                self.assertEqual([f.seq for f in got], list(range(1, 31)))
                srv.inject(0x10, b"\x01")
                self.assertEqual(frames_of(c, 1)[0].seq, 31)
                self.assertEqual(c.stats["missed"], 0)
        finally:
            srv.stop()

    def test_session_ids_past_16_bits(self) -> None:
        # a long-running bus: its session ids pass 32767, every echo still names its own
        self.srv._next_session = 32766
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as a, \
                SyncCanClient(self.srv.url, "lab-can", ADMIN, own=True) as b:
            self.assertEqual((a.client.session, b.client.session), (32767, 32768))
            r = b.send([outgoing(0x123, b"\x01")])[0]
            echo = frames_of(b, 1)[0]
            self.assertEqual((echo.seq, echo.origin), (r.seq, 32768))
            self.assertTrue(b.is_own(echo))
            other = frames_of(a, 1)          # (not a's own: it must not drop it)
            self.assertEqual([f.origin for f in other], [32768])
            self.assertFalse(a.is_own(other[0]))

    def test_periodic_update_keeps_the_job(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as tx, \
                SyncCanClient(self.srv.url, "lab-can", ADMIN, filters=[(0x555, 0x7FF)]) as rx:
            job = tx.periodic_add(outgoing(0x555, b"\x55"), 0.05)
            frames_of(rx, 2)
            tx.periodic_update(job, outgoing(0x555, b"\x66"))
            until(lambda: frames_of(rx, 1)[0].data == b"\x66", what="the new data")
            self.assertEqual(job.server_id, "j1")
            ops = [op for _s, op, _d in self.srv.controls]
            self.assertEqual((ops.count("periodic_add"), ops.count("periodic_update"),
                              ops.count("periodic_remove")), (1, 1, 0))
            # after a reconnect it is added again with the new data
            self.srv.kick(abort=True)
            until(lambda: job.server_id not in (None, "j1") and tx.connected,
                  what="the job added again")
            added = [d for _s, op, d in self.srv.controls if op == "periodic_add"][-1]
            self.assertEqual(added["frame"]["data"], "66")

    def test_lost_frames_are_reported(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, queue_frames=10) as c:
            self.srv.lose(7)
            ev = events_of(c, "lost")
            self.assertEqual(ev.data, {"count": 7, "where": "server"})
            for i in range(40):
                self.srv.inject(0x100, bytes([i]))
            until(lambda: c.stats["frames"] >= 40, what="40 frames")
            first = c.recv(1)
            self.assertEqual(first, Event("lost", {"count": 30, "where": "client"}))
            got = frames_of(c, 10)
            self.assertEqual([f.data[0] for f in got], list(range(30, 40)))
            self.assertEqual(c.client.lost_client, 30)

    def test_close_ends_the_iterator_and_pending_sends(self) -> None:
        self.srv.tx_silent = True

        async def go() -> None:
            c = CanClient(self.srv.url, "lab-can", OPERATOR)
            await c.open()
            futs = c.submit([outgoing(0x1, b"")])
            seen = []

            async def read() -> None:
                async for item in c.stream():
                    seen.append(item)

            reader = asyncio.ensure_future(read())
            await asyncio.sleep(0.2)
            await c.close()
            await asyncio.wait_for(reader, 5)
            self.assertEqual((await futs[0]).result, "disconnected")
            self.assertEqual(seen[-1].kind, "closed")
            self.assertEqual(c.submit([outgoing(0x1, b"")])[0].result().result, "disconnected")

        asyncio.run(go())

    def test_async_api(self) -> None:
        async def go() -> None:
            async with CanClient(self.srv.url, "lab-can", OPERATOR, filters=MATCH_NOTHING,
                                 errors=False) as c:
                self.srv.inject(0x123, b"\x01")
                self.assertIsNone(await c.recv(0.5))      # the filter lets nothing through
                await c.subscribe(filters=[(0x123, 0x7FF)])
                self.srv.inject(0x123, b"\x02")
                async for f in c.frames():
                    self.assertEqual(f.data, b"\x02")
                    break
                results = await c.send([outgoing(0x200, b"")])
                self.assertTrue(results[0].ok)
                est = await c.sync_clock(3)
                self.assertEqual(est.samples, 3)

        asyncio.run(go())


class Tls(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="s2ncan_tls_")
        pair = make_cert(self.dir)
        if pair is None:
            shutil.rmtree(self.dir)
            skip(self, "neither cryptography nor openssl to make a test certificate",
                 "SER2NETWEB_OPTIONAL_TESTS")
        self.cert, key = pair
        self.srv = FakeServer(tls=(self.cert, key))
        self.srv.start()
        import ssl
        with open(self.cert, encoding="ascii") as fh:
            self.fp = format_fingerprint(fingerprint_of(ssl.PEM_cert_to_DER_cert(fh.read())))

    def tearDown(self) -> None:
        self.srv.stop()
        shutil.rmtree(self.dir)

    def test_verified_by_default(self) -> None:
        with self.assertRaises(TlsError) as e:
            SyncCanClient(self.srv.url, "lab-can", OPERATOR)
        self.assertIn("--fingerprint", str(e.exception))
        self.assertEqual(self.srv.requests, [])

    def test_ca_file(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR,
                           tls=TlsOptions(ca_file=self.cert)) as c:
            self.srv.inject(0x1, b"\x01")
            self.assertEqual(len(frames_of(c, 1)), 1)

    def test_pinned(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR,
                           tls=TlsOptions(fingerprint=self.fp)) as c:
            self.srv.inject(0x1, b"\x01")
            self.assertEqual(len(frames_of(c, 1)), 1)
            self.assertEqual(len(self.srv.ws_headers), 1)

    def test_wrong_pin_sends_no_token(self) -> None:
        wrong = "AA:" * 31 + "AA"
        with self.assertRaises(TlsError) as e:
            SyncCanClient(self.srv.url, "lab-can", OPERATOR, tls=TlsOptions(fingerprint=wrong))
        self.assertIn(self.fp, str(e.exception))
        self.assertEqual(self.srv.requests, [])

    def test_stream_pin_checked_before_the_upgrade(self) -> None:
        # the REST calls passed (right pin); the stream connection meets another certificate
        async def go() -> None:
            c = CanClient(self.srv.url, "lab-can", OPERATOR, tls=TlsOptions(fingerprint=self.fp))
            await c.open()
            try:
                c.tls = TlsOptions(fingerprint="BB:" * 31 + "BB")
                before = len(self.srv.ws_headers)
                with self.assertRaises(TlsError):
                    await c._open_ws()
                self.assertEqual(len(self.srv.ws_headers), before)
            finally:
                await c.close()

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
