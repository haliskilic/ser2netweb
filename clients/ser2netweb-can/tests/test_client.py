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

from ser2netweb_can import (AuthError, CanClient, CanClientError, Event, Frame, NotFound,
                            RequestRefused, SyncCanClient, TlsError, client, outgoing)
from ser2netweb_can.client import MATCH_NOTHING, merged_settings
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


    def test_a_proxys_404_is_not_the_end(self) -> None:
        # a reverse proxy without its backend (the server restarts) answers 404 of its own
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            asked = len(self.srv.requests)
            self.srv.http_answer = (404, b"404 page not found\n")
            self.srv.kick()
            events_of(c, "disconnected")
            until(lambda: len(self.srv.requests) > asked, what="an attempt")
            self.srv.http_answer = None
            events_of(c, "reconnected")
            self.assertFalse(c.closed)
            # the API's own: the bus is gone
            self.srv.bus_id = "deleted00000"
            self.srv.kick()
            self.assertIn("no CAN bus", events_of(c, "closed").data["reason"])

    def test_a_token_never_shows_in_an_error(self) -> None:
        for bad in ("s2n_SECRET\r", "s2n_SECRET\n", "s2n_SECRET\u015f"):
            with self.assertRaises(ValueError) as e:
                SyncCanClient(self.srv.url, "lab-can", bad)
            self.assertNotIn("SECRET", str(e.exception) + repr(e.exception))

    def test_an_unexpected_failure_does_not_end_the_reconnecting(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            inner, failed = c.client, []
            real = inner._open_ws

            async def broken() -> object:
                if not failed:
                    failed.append(1)
                    raise KeyError("unexpected")
                return await real()

            inner._open_ws = broken  # type: ignore[method-assign]
            with self.assertLogs("ser2netweb_can", "ERROR"):
                self.srv.kick()
                events_of(c, "reconnected")
            self.assertTrue(failed)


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
                # what went already on this connection does not come again
                reply = c.subscribe(after_seq=100)
                self.assertEqual((reply["replayed"], reply["missed"]), (0, 0))
                self.assertEqual(quiet(c), [])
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

    def test_after_seq_of_an_earlier_run(self) -> None:
        # the numbers a log ended with are above the bus's: it started anew in between
        self.srv.inject_quietly(20)
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, after_seq=6000) as c:
            gap = events_of(c, "gap")
            self.assertEqual((gap.data["reset"], gap.data["after_seq"]), (True, 6000))
            self.assertEqual([f.seq for f in frames_of(c, 20)], list(range(1, 21)))
            self.assertEqual(c.client.last_seq, 20)
            # a break of the connection then is no other start of the bus
            self.srv.kick(abort=True)
            events_of(c, "reconnected")
            self.srv.inject(0x77, b"")
            self.assertEqual([getattr(i, "seq", i) for i in quiet(c)], [21])

    def test_a_gap_behind_a_filter_is_no_loss(self) -> None:
        srv = FakeServer(ring_max=10)
        srv.start()
        try:
            with SyncCanClient(srv.url, "lab-can", OPERATOR, filters=[(0x10, 0x7FF)]) as c:
                srv.inject(0x10, b"\x01")
                frames_of(c, 1)
                srv.inject_quietly(30)        # (of another identifier)
                srv.kick(abort=True)
                gap = events_of(c, "gap")
                self.assertEqual((gap.data["filtered"], gap.data["missed"]), (True, 20))
                self.assertEqual((c.stats["gaps"], c.stats["missed"]), (1, 0))
        finally:
            srv.stop()

    def test_refused_filters_change_nothing(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, filters=[(0x123, 0x7FF)]) as c:
            with self.assertRaises(RequestRefused):
                c.subscribe(filters=[(i, 0x7FF) for i in range(65)], errors=False, own=True)
            self.assertEqual((c.client.filters, c.client.errors, c.client.own),
                             (((0x123, 0x7FF),), True, False))
            self.srv.kick(abort=True)
            events_of(c, "reconnected")
            self.srv.inject(0x123, b"\x07")
            self.assertEqual(frames_of(c, 1)[0].data, b"\x07")

    def test_jobs_removed_or_changed_while_they_are_restored(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            jobs = [c.periodic_add(outgoing(0x101 + i, b"\x01"), 0.05) for i in range(4)]
            self.srv.reply_delay = {"subscribe": 0.2, "periodic_add": 0.2}
            self.srv.controls.clear()
            self.srv.kick(abort=True)
            until(lambda: any(op == "periodic_add" for _s, op, _d in self.srv.controls),
                  what="the first job on its way")
            c.periodic_update(jobs[3], outgoing(0x104, b"\x02"))
            for job in jobs[:3]:
                c.periodic_remove(job)
            until(lambda: [j.frame["id"] for s in self.srv.sessions.values()
                           for j in s.jobs.values()] == ["104"], what="only job 104")
            until(lambda: self.srv.ring[-1].data == b"\x02", what="its new data")

    def test_a_finished_job_removed_while_the_others_are_restored(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            c.periodic_add(outgoing(0x101, b""), 0.05)
            over = c.periodic_add(outgoing(0x102, b""), 0.01, count=1)
            self.srv.reply_delay = {"periodic_add": 0.3}
            self.srv.controls.clear()
            self.srv.kick(abort=True)
            until(lambda: any(op == "periodic_add" for _s, op, _d in self.srv.controls),
                  what="the first job on its way")
            c.periodic_remove(over)
            until(lambda: any(s.jobs for s in self.srv.sessions.values()), what="the first job")
            self.srv.inject(0x55, b"")
            until(lambda: any(getattr(c.recv(0.1), "can_id", 0) == 0x55 for _ in range(9)),
                  what="a frame after the reconnect")

    def test_a_job_refused_for_a_moment_comes_back(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            job = c.periodic_add(outgoing(0x101, b"\x01"), 0.05)
            with self.assertLogs("ser2netweb_can", "WARNING"):
                self.srv.state = "starting"     # (the bus restarts: its adapter is not open)
                self.srv.kick(abort=True)
                ev = events_of(c, "periodic")
                self.assertEqual((ev.data["can_id"], ev.data["state"], ev.data["error"]),
                                 (0x101, "waiting", "stopped"))
                c.periodic_update(job, outgoing(0x101, b"\x02"))
                self.srv.state = "running"
                self.srv.event("state", state="running")
                self.assertEqual(events_of(c, "periodic").data["state"], "running")
            until(lambda: self.srv.ring and self.srv.ring[-1].data == b"\x02",
                  what="the frame with its new data")
            # one refused for good is given up, and says so
            with self.assertLogs("ser2netweb_can", "WARNING"):
                self.srv.tx_result = "id-not-allowed"
                self.srv.kick(abort=True)
                self.assertEqual(events_of(c, "periodic").data["state"], "dropped")
            with self.assertRaises(RequestRefused):
                c.periodic_update(job, outgoing(0x101, b"\x03"))

    def test_counted_jobs(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            c.periodic_add(outgoing(0x101, b""), 5.0, count=1)
            c.periodic_add(outgoing(0x102, b""), 3.0, count=2)
            until(lambda: len(self.srv.ring) >= 2, what="the first beats")
            self.srv.kick(abort=True)      # (back after 0.5 s)
            until(lambda: sum(f.can_id == 0x102 for f in self.srv.ring) >= 2, what="the rest")
            until(lambda: not any(s.jobs for s in self.srv.sessions.values()), what="the end")
            ids = [f.can_id for f in self.srv.ring]
            self.assertEqual((ids.count(0x101), ids.count(0x102)), (1, 2))
            for i in range(20):
                c.periodic_add(outgoing(0x200 + i, b""), 0.01, count=1)
            until(lambda: not [j for j in c.client._jobs.values() if j.frame.can_id >= 0x200],
                  what="the finished jobs gone")

    def test_a_late_reply_is_not_the_next_ones(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, request_timeout=0.4,
                           clock_interval=0) as c:
            self.srv.reply_delay = {"periodic_add": 0.7}
            with self.assertRaises(CanClientError):
                c.periodic_add(outgoing(0x101, b""), 0.05)
            self.srv.reply_delay = {"periodic_add": 0.35}
            job = c.periodic_add(outgoing(0x102, b""), 0.05)
            self.assertEqual(job.server_id, "j2")
            until(lambda: [j.frame["id"] for s in self.srv.sessions.values()
                           for j in s.jobs.values()] == ["102"], what="the unknown job removed")
            self.assertFalse(c.client._controls)

    def test_settings_of_a_bus_that_opens_later(self) -> None:
        self.srv.settings_known, self.srv.state = False, "starting"
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
            self.assertIsNone(c.snapshot["settings"]["actual"])
            self.srv.settings_known, self.srv.state = True, "running"
            self.srv.event("state", state="running")
            ev = events_of(c, "settings")
            self.assertEqual(ev.data["settings"]["actual"]["bitrate"], 500000)
            self.assertEqual(c.snapshot["settings"]["actual"]["bitrate"], 500000)

    def test_frames_held_back_by_the_network(self) -> None:
        # the server is silent past the frame's max age: what waits on the way is dropped,
        # new frames are not queued behind it, and the client connects anew
        self.srv.tx_silent, self.srv.max_age_ms = True, 100
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR, clock_interval=0,
                           clock_samples=1) as c:
            results: list = []
            c.submit([outgoing(1, b"")], results.append)
            # a server that is there answers the client's question: nothing is cut (a frame
            # nobody on the bus acknowledges has no answer either)
            time.sleep(4)
            self.assertEqual((c.stats["reconnects"], results), (0, []))
            self.srv.deaf_to = c.client.session
            until(lambda: c.stats["reconnects"] == 1, what="the new connection")
            self.assertEqual(results[0].result, "disconnected")
            # (a new connection is counted before its subscribe goes out)
            until(lambda: sum(op == "subscribe" for _s, op, _d in self.srv.controls) >= 2,
                  what="the new connection's subscribe")
            subs = [d for _s, op, d in self.srv.controls if op == "subscribe"]
            self.assertEqual(len({d["client"] for d in subs}), 1, "one name at every connection")
            self.srv.tx_silent = False
            self.assertTrue(c.send([outgoing(2, b"")])[0].ok)
            self.assertEqual([r.can_id for _s, _u, r in self.srv.sent], [1, 2])

    def test_a_frame_with_a_long_max_age_is_waited_for(self) -> None:
        self.srv.tx_silent = True
        saved, client.STALE_TX_S = client.STALE_TX_S, 0.1
        try:
            with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as c:
                async def deadlines() -> list:
                    now = time.monotonic()
                    c.client._submit([outgoing(1, b"", max_age_ms=90_000)], None)
                    c.client._submit([outgoing(2, b"")], None, wait=120)
                    c.client._submit([outgoing(3, b"")], None)
                    return [until - now for _f, _c, until in c.client._tx.values()]
                aged, waited, plain = c._call(deadlines(), 5)
                self.assertGreater(aged, 90)
                self.assertGreater(waited, 120)
                self.assertLess(plain, 60)
        finally:
            client.STALE_TX_S = saved

    def test_new_rates_drop_the_old_segments(self) -> None:
        base = {"bitrate": 500000, "tq": 125, "prop_seg": 6, "phase_seg1": 7, "phase_seg2": 2,
                "data_tq": 25, "data_prop_seg": 5}
        got = merged_settings(base, {"bitrate": 250000})
        self.assertEqual([got[k] for k in ("tq", "prop_seg", "phase_seg1", "phase_seg2")],
                         [0, 0, 0, 0])
        self.assertEqual((got["data_tq"], got["data_prop_seg"]), (25, 5))
        got = merged_settings(base, {"data_sample_point": 0.8})
        self.assertEqual((got["tq"], got["data_tq"], got["data_prop_seg"]), (125, 0, 0))
        got = merged_settings(base, {"bitrate": 250000, "tq": 250})
        self.assertEqual((got["tq"], got["prop_seg"]), (250, 6))
        self.assertEqual(merged_settings(base, {"restart_ms": 5})["tq"], 125)
        # named, but what the bus has already
        got = merged_settings({**base, "sample_point": 0.8},
                              {"bitrate": 500000, "sample_point": 0.8, "fd": True})
        self.assertEqual([got[k] for k in ("tq", "prop_seg", "phase_seg1", "phase_seg2")],
                         [125, 6, 7, 2])

    def test_a_cancellation_is_not_lost_to_a_frame(self) -> None:
        # (Python before 3.12: asyncio.wait_for gives the frame and forgets the cancellation)
        async def go() -> None:
            c = CanClient(self.srv.url, "lab-can", OPERATOR)
            c._buffer.bind()

            async def reader() -> None:
                while True:
                    await c.recv(5.0)

            for i in range(5):
                task = asyncio.ensure_future(reader())
                await asyncio.sleep(0.01)
                c._buffer.put([Frame(i + 1, 0, 0, 0x123, 0, 0, b"", 0)])
                task.cancel()
                done, _pending = await asyncio.wait({task}, timeout=2)
                self.assertTrue(done, "the cancellation was lost")

        asyncio.run(go())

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
