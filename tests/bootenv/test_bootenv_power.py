"""The power-on requests kept for two-step webhook resets (ser2netweb/bootenv/power.py)
and their store (resetq.PowerOnStore), unit by unit: PowerOns on a stand-in of the
bootloader environment (the mappings' board settings — the reset is the board's since
3.8.0 —, the reset queue with a fake PDU as its sender, a log and a notifier), no server,
no board.

  * the record as a page shows it: a damaged one, a mapping that is gone or has no
    bootloader any more, board settings no longer two-step or missing a value, the
    requests shown to admins only;
  * a reset's record: armed (and not when the store can't be written), disowned, sent
    once its job hands it over while another job waits for it; a waiter that gave up;
  * the retry loop: a failure retried, a record replaced during its try left alone, a
    loop cancelled mid-request (its waiters told), a loop that ends by an error
    restarted by its supervisor, a store that can't be read read again until it can;
  * admins: sent again (also one under review), re-targeted (refused: nothing kept,
    owned, another token, board settings that resolve to nothing), cancelled;
  * a server stop: kept requests sent with the time left, retried until it is up, the
    ones left said; the notifications per PDU;
  * OutletLocks: a release by someone who doesn't hold it changes nothing.

Run: python3 tests/bootenv/test_bootenv_power.py
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import os
import shutil
import tempfile
import threading
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._bootenv_boards import board_of

from ser2netweb.bootenv import power as powermod
from ser2netweb.bootenv import resetq
from ser2netweb.bootenv import section as sect
from ser2netweb.bootenv.service import BootEnv

PDU = "http://pdu.test:8080"


class Pdu:
    """The reset queue's sender: answers `status` (or raises `error`), records the URLs;
    `gate` (when cleared) holds a request until it is set."""

    def __init__(self):
        self.status = 200
        self.error: Exception | None = None
        self.urls: list[str] = []
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()

    def __call__(self, req, timeout):
        self.entered.set()
        self.gate.wait(10)
        self.urls.append(req.url)
        if self.error is not None:
            raise self.error
        return self.status


class Notifier:
    def __init__(self):
        self.sent = []

    def emit(self, event, key, target, text, extra=None):
        self.sent.append((event, key, target, extra))


class Mapping:
    def __init__(self, mid):
        self.id, self.name = mid, mid.upper()


class Boards(dict):
    """The mappings' boards: a mapping not set here has the board of the profile "two"
    (as a migration from 3.7 gave it); {"type": "none"}: no bootloader."""

    def __bool__(self):
        return True

    def get(self, mid, default=None):
        if mid not in self and mid.startswith("m"):
            return board_of(two_step("/on"))
        return super().get(mid, default)


class Env:
    """What PowerOns uses of service.BootEnv."""

    board_or_why = BootEnv.board_or_why

    def __init__(self, folder, pdu, notifier=True):
        self.section = {"profiles": {"two": two_step("/on")}, "mappings": {},
                        "boards": Boards(), "reset_queue": {"in_flight": 4, "gap_s": 0}}
        self.logs: list[str] = []
        config = type("Config", (), {"secret_key": "k" * 32,
                                     "get_mapping": staticmethod(
                                         lambda mid: Mapping(mid) if mid.startswith("m")
                                         else None)})()
        self.state = type("State", (), {"config": config, "log": self.logs.append})()
        if notifier:
            self.state.notifier = Notifier()
        self.resetq = resetq.ResetQueue(lambda: sect.reset_queue(self.section), sender=pdu)
        self.store = resetq.PowerOnStore(os.path.join(folder, "power-on.json"))
        self.power = powermod.PowerOns(self, self.store)

    def profile(self, name):
        return sect.profile(self.section, name)

    def set_board(self, mid, raw):
        """The mapping's board: of a 3.7-style profile `raw`; None: no bootloader."""
        self.section["boards"][mid] = {"type": "none"} if raw is None else board_of(raw)


def two_step(on_path, values_in_url=False):
    on = PDU + on_path + ("/{outlet}" if values_in_url else "")
    return {"vars": {}, "params": [{"name": "outlet"}] if values_in_url else [],
            "options": {"reset": {"method": "webhook", "webhook_mode": "two_step",
                                  "off_s": 0}},
            "credentials": {"webhook_off_url": PDU + "/off", "webhook_on_url": on}}


def record(mid, on_path="/on", profile="two", **kw):
    on = resetq.HookRequest(step="on", url=PDU + on_path, method="POST", body="")
    off = resetq.HookRequest(step="off", url=PDU + "/off", method="POST", body="")
    r = resetq.record_of(mapping=mid, mapping_name=mid.upper(), profile=profile, values={},
                         on=on, outlet=resetq.outlet_of([off, on]), job="j1", by="x")
    r["state"] = "pending"
    r.update(kw)
    return r


async def until(cond, timeout=10.0, what="the condition"):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, f"{what} did not happen within {timeout} s"
        await asyncio.sleep(0.01)


@contextlib.contextmanager
def env_in_tmp(notifier=True):
    """An Env on a folder of its own (in a coroutine). The store writes in threads
    (asyncio.to_thread): a try cut off at a stop's limit can leave such a write running,
    which would make the folder again after it was removed. So the env's threads are a pool
    of its own, waited for before the folder goes."""
    folder = tempfile.mkdtemp(prefix="s2n-power-")
    threads = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="s2n-power")
    asyncio.get_running_loop().set_default_executor(threads)
    pdu = Pdu()
    env = Env(folder, pdu, notifier)
    try:
        yield env, pdu
    finally:
        pdu.gate.set()
        threads.shutdown(wait=True)
        shutil.rmtree(folder, ignore_errors=True)


async def stop_loops(env):
    for task in list(env.power._loops.values()):
        task.cancel()
        with contextlib.suppress(BaseException):
            await task


# ------------------------------------------------------------------ looking
def test_pending_views():
    async def main():
        with env_in_tmp() as (env, pdu):
            power = env.power
            assert power.pending("m1") is None and power.busy() is False
            # the board settings resolve to the pinned request: nothing differs
            env.store.arm("m1", record("m1"))
            p = power.pending("m1")
            assert p["state"] == "pending" and p["current_differs"] == "", p
            assert "target" not in p and p["mapping_gone"] is False, p
            assert power.pending("m1", admin=True)["target"] == "http://pdu.test:8080"
            assert "current_digest" not in power.pending("m1", admin=True)
            assert power.busy() is True and power.counts() == {PDU: 1}
            # a damaged record (its request no object): as the last try saw it
            env.store.arm("m2", {**record("m2"), "request": ["x"],
                                 "current": {"why": "seen before", "target": "t"}})
            p = power.pending("m2", admin=True)
            assert p["current_differs"] == "seen before" and p["current_target"] == "t", p
            # a mapping that is gone keeps its record (its name from the record)
            env.store.arm("gone1", record("gone1"))
            p = power.pending("gone1")
            assert p["mapping_gone"] is True and p["mapping_name"] == "GONE1", p
            assert p["current_differs"] == "its mapping is gone", p
            # the mapping has no bootloader any more / its board settings are no longer
            # two-step / lack a value for the URL (the profile the job applied, named in
            # the record, changes nothing: the reset is the board's)
            env.section["profiles"].pop("two", None)
            assert power.current_of(power.store.get("m1"))[1] == ""
            for prof, why in (
                    (None, "its mapping: this mapping has no bootloader configured"),
                    ({"vars": {}}, "its mapping's bootloader settings have no two-step "
                                   "webhook reset any more"),
                    (two_step("/on", values_in_url=True),
                     "its mapping's bootloader settings: {outlet} has no value")):
                env.set_board("m1", prof)
                reqs, text = power.current_of(power.store.get("m1"))
                assert reqs is None and text.startswith(why), (text, why)
                p = power.pending("m1", admin=True)
                assert p["current_differs"].startswith(why), p
                assert "current_digest" not in p, p
            # another URL: the re-target offered to admins (digest, both requests shown)
            env.set_board("m1", two_step("/on-new"))
            p = power.pending("m1", admin=True)
            assert p["current_differs"] == (
                "its mapping's bootloader settings now resolve to another request (the same "
                "PDU, another URL, body or method)"), p
            assert p["request_shown"]["url"] == PDU + "/…" and p["current_digest"], p
            assert p["request_shown"]["url_mark"] != p["current_shown"]["url_mark"], p
            all_ = power.all_pending(admin=False)
            assert set(all_) == {"m1", "m2", "gone1"} and "target" not in all_["m1"]
            # records for a job: its own, and its outlet's
            outlet = power.store.get("m1")["outlet"]
            assert power.records_for("m9", [outlet]) == ["m1", "m2", "gone1"]
            assert power.records_for("m2", []) == ["m2"]
    asyncio.run(main())
    print("pending: damaged records, a mapping gone or without a bootloader, changed board "
          "settings, admins' re-target view  OK")


# ------------------------------------------------------------------ a reset's own record
def test_reset_records():
    async def main():
        with env_in_tmp() as (env, pdu):
            power = env.power
            # a store that can't be written: arm fails, the job owns nothing
            env.store.transient = True
            try:
                await power.arm(record("m1"), "job1")
            except OSError:
                pass
            else:
                raise AssertionError("armed although the store can't be written")
            env.store.transient = False
            assert "m1" not in power._owners and env.store.get("m1") is None
            # armed, then the reset gave up before its off went out: the record goes
            rec = record("m1", state="armed")
            await power.arm(rec, "job1")
            assert power._owners["m1"] == "job1" and env.store.get("m1") is not None
            assert power.pending("m1")["state"] == "in_progress"
            await power.disown("m1", rec["token"], sent=False)
            assert env.store.get("m1") is None and "m1" not in power._owners
            # ... after its off went out: the record stays for the background
            await power.arm(rec, "job1")
            await power.disown("m1", rec["token"], sent=True)
            assert env.store.get("m1") is not None and "m1" not in power._owners
            env.store.disarm("m1")

            # a job on another mapping (the same outlet) waits for a record the reset's
            # job still owns: its try goes when the owner hands it over (first())
            rec = record("m1", state="armed")
            await power.arm(rec, "job1")
            waiter = asyncio.ensure_future(power.before_job(["m1"], [rec["outlet"]]))
            await asyncio.sleep(0.3)
            assert not waiter.done() and pdu.urls == [], pdu.urls   # (the owner sends it)
            off_done = asyncio.get_running_loop().create_future()
            seen = []
            outcome = power.first(rec, after=off_done, position=seen.append,
                                  ctx={"ip": "1.2.3.4", "user": "admin"})
            await asyncio.sleep(0.1)
            assert pdu.urls == [], "the power-on went before the power-off ended"
            off_done.set_result(200)
            assert await asyncio.wait_for(outcome, 5) == 200
            assert await asyncio.wait_for(waiter, 5) == [200]
            power.release_owner("m1")
            assert pdu.urls == [PDU + "/on"] and env.store.get("m1") is None
            assert seen and seen[-1] is None, seen   # (its place in the queue, then none)
            # a waiter that gave up (a stop) is not answered later
            env.store.arm("m1", record("m1"))
            pdu.gate.clear()
            try:
                await asyncio.wait_for(power.before_job(["m1"], []), 0.2)
            except asyncio.TimeoutError:
                pass
            else:
                raise AssertionError("before_job did not wait for the PDU")
            pdu.gate.set()
            await until(lambda: env.store.get("m1") is None, what="the record's removal")
            await until(lambda: not power._loops, what="the loop's end")
            # before a job: a key without a record is skipped; one under review refuses
            assert await power.before_job(["m7"], []) == []
            env.store.arm("m3", record("m3", state="review"))
            try:
                await power.before_job(["m3"], [])
            except powermod.PowerOnFailed as e:
                assert e.key == "m3" and "waits for an admin's review" in str(e), e
            else:
                raise AssertionError("a record under review was sent before a job")
    asyncio.run(main())
    print("a reset's record: armed, disowned, handed over to a waiting job, a waiter that "
          "gave up, review  OK")


# ------------------------------------------------------------------ the retry loop
def test_retry_loop():
    async def main():
        with env_in_tmp() as (env, pdu):
            power = env.power
            notifier = env.state.notifier
            # a failure: counted, logged, notified once per PDU naming its boards
            env.store.arm("m1", record("m1"))
            env.store.arm("m2", record("m2", tries=2))
            pdu.status = 503
            try:
                await power.retry("m1", {"ip": "1.2.3.4", "user": "admin"})
            except powermod.PowerOnFailed as e:
                assert str(e) == "HTTP 503", e
            else:
                raise AssertionError("a 503 counted as an answer")
            assert env.store.get("m1")["tries"] == 1 and env.store.get("m1")["error"] == \
                "HTTP 503"
            # (the next try's time is kept just after the waiters were told)
            await until(lambda: (env.store.get("m1")["next_try"] or 0) > time.time(),
                        what="the next try's time")
            assert any("failed (HTTP 503, try 1)" in line for line in env.logs), env.logs
            assert notifier.sent[-1][:3] == ("board_power_off", f"power:{PDU}", PDU), \
                notifier.sent
            assert notifier.sent[-1][3]["boards"] == ["M1", "M2"], notifier.sent
            # no answer at all (the PDU's host is down): the same, its type said
            pdu.status, pdu.error = 200, OSError("connection refused")
            try:
                await power.retry("m1", {})
            except powermod.PowerOnFailed as e:
                assert str(e) == "no answer (OSError)", e
            else:
                raise AssertionError("power.retry: not refused")
            assert env.store.get("m1")["tries"] == 2
            # a record replaced while its try was under way: the new one is left as it is
            pdu.error = None
            pdu.status = 500
            pdu.gate.clear()
            pdu.entered.clear()
            first = asyncio.ensure_future(power.retry("m1", {}))
            await until(pdu.entered.is_set, what="the request")
            newer = record("m1", on_path="/on")
            env.store.arm("m1", newer)
            pdu.gate.set()
            try:
                await first
            except powermod.PowerOnFailed:
                pass
            now = env.store.get("m1")
            assert now["token"] == newer["token"] and now["tries"] == 0, now
            # a newer reset's record came while the older request went: the older answer
            # leaves it, and it is sent next (who waited for it gets its answer)
            pdu.status = 200
            pdu.gate.clear()
            pdu.entered.clear()
            env.store.arm("m6", record("m6"))
            older = asyncio.ensure_future(power.retry("m6", {}))
            await until(pdu.entered.is_set, what="the request")
            env.store.arm("m6", record("m6", on_path="/on-b"))
            newer_answer = power._next_outcome("m6")
            pdu.gate.set()
            assert await asyncio.wait_for(older, 5) == 200
            assert await asyncio.wait_for(newer_answer, 5) == 200
            assert pdu.urls[-2:] == [PDU + "/on", PDU + "/on-b"], pdu.urls
            assert env.store.get("m6") is None
            # answered after failed tries: said in the log
            pdu.status = 200
            env.store.arm("m1", {**newer, "tries": 3})
            assert await power.retry("m1", {}) == 200
            assert any("answered (HTTP 200) after 3 failed tr(ies)" in line
                       for line in env.logs), env.logs
            assert env.store.get("m1") is None
            # a loop cancelled while its request runs: its waiters are told
            pdu.gate.clear()
            pdu.entered.clear()
            env.store.arm("m1", record("m1"))
            waiting = asyncio.ensure_future(power.retry("m1", {}))
            await until(pdu.entered.is_set, what="the request")
            power._loops["m1"].cancel()
            try:
                await asyncio.wait_for(waiting, 5)
            except powermod.PowerOnFailed as e:
                assert str(e) == "the try ended", e
            else:
                raise AssertionError("a waiter of a cancelled loop got an answer")
            pdu.gate.set()
            await until(lambda: not power._loops, what="the loop's end")
            assert env.store.get("m1") is not None   # (kept: it was not answered)
            # a loop that ended by an error: logged, restarted by its supervisor
            real_get = env.store.get
            calls = {"n": 0}

            def flaky_get(key):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("a damaged map")
                return real_get(key)
            with mock.patch.object(powermod, "RETRY_FIRST_S", 0.1), \
                    mock.patch.object(env.store, "get", flaky_get):
                power._ensure("m2")
                await until(lambda: env.store.items().get("m2") is None, 10,
                            "the restarted loop's answer")
            assert any("m2: the power-on retry loop ended by an error (RuntimeError: a "
                       "damaged map); it is restarted in 0.1 s" in line
                       for line in env.logs), env.logs
            # cancelled by an admin during a try: that try's answer is its own, the loop
            # ends, and who waited for the next try is told
            pdu.status = 500
            pdu.gate.clear()
            pdu.entered.clear()
            env.store.arm("m4", record("m4"))
            first = asyncio.ensure_future(power.retry("m4", {}))
            await until(pdu.entered.is_set, what="the request")
            waiter = power._next_outcome("m4")
            assert await power.cancel("m4", env.store.get("m4")["token"]) is True
            pdu.gate.set()
            for fut, why in ((first, "HTTP 500"), (waiter, "cancelled by an admin")):
                try:
                    await asyncio.wait_for(fut, 5)
                except powermod.PowerOnFailed as e:
                    assert str(e) == why, (e, why)
                else:
                    raise AssertionError(f"answered instead of {why!r}")
            assert env.store.get("m4") is None
            assert await power.cancel("m4", "x") is False   # (nothing left)
            await until(lambda: not power._loops, what="the loops' end")
    asyncio.run(main())
    print("retry loop: failures counted and notified, a replaced record, a cancelled loop, "
          "a loop restarted after an error, an admin's cancel  OK")


def test_unreadable_store_read_again():
    async def main():
        with env_in_tmp() as (env, pdu):
            store = env.store
            os.makedirs(store.path)   # (a folder where the file should be: not readable)
            store.load()
            assert store.transient and "could not be read" in store.unreadable
            with mock.patch.object(powermod, "REREAD_S", 0.05):
                env.power.start_all()
                assert env.power._reread is not None
                await asyncio.sleep(0.2)
                assert store.transient   # (still a folder)
                # The folder becomes the file under the store's lock, which a read holds
                # from its open to its end: a reread (in a thread, beside this) reads the
                # folder before or the whole file after, never the moment between, when
                # there is no file - a store with no records, read fine, and the reread
                # ends there (Windows py3.10: the file's records were then never read).
                import json
                with store._write_lock:
                    os.rmdir(store.path)
                    with open(store.path + ".new", "w", encoding="utf-8") as fh:
                        json.dump({"m1": record("m1")}, fh)
                    os.replace(store.path + ".new", store.path)
                await until(lambda: env.power._reread is None, what="the store's reread")
            assert not store.transient and store.unreadable == ""
            assert any("power-on.json could be read again" in line for line in env.logs)
            await until(lambda: store.get("m1") is None, what="the record read again sent")
            assert pdu.urls == [PDU + "/on"], pdu.urls
    asyncio.run(main())
    print("a store that can't be read: read again until it can, its records then sent  OK")


# ------------------------------------------------------------------ admins
def test_admin_actions():
    async def main():
        with env_in_tmp(notifier=False) as (env, pdu):
            power = env.power
            for call in (power.retry("m1", {}), power.adopt("m1", "t", "d")):
                try:
                    await call
                except KeyError:
                    continue
                raise AssertionError("an action on nothing kept")
            # one under review (read from a bad file): sent again by an admin, kept as
            # pending while it fails
            env.store.arm("m1", record("m1", state="review", review="power-on.json.bad-1"))
            pdu.status = 500
            try:
                await power.retry("m1", {})
            except powermod.PowerOnFailed:
                pass
            assert env.store.get("m1")["state"] == "pending"   # (no notifier: just logged)
            # owned by its reset's job: neither sent again, re-targeted nor cancelled
            power._owners["m1"] = "job1"
            token = env.store.get("m1")["token"]
            for call in (power.retry("m1", {}), power.adopt("m1", token, "d"),
                         power.cancel("m1", token)):
                try:
                    await call
                except powermod.PowerOnBusy:
                    continue
                raise AssertionError("an owned record was acted on")
            power.release_owner("m1")
            # re-target: another token, board settings that resolve to nothing, a stale
            # digest
            try:
                await power.adopt("m1", "other", "d")
            except powermod.PowerOnStale as e:
                assert "replaced meanwhile" in str(e)
            else:
                raise AssertionError("power.adopt: not refused")
            env.set_board("m1", {"vars": {}})
            try:
                await power.adopt("m1", token, "d")
            except powermod.PowerOnFailed as e:
                assert "no two-step webhook reset any more" in str(e), e
            else:
                raise AssertionError("power.adopt: not refused")
            env.set_board("m1", two_step("/on-new"))
            try:
                await power.adopt("m1", token, "d")
            except powermod.PowerOnStale as e:
                assert "changed since the page showed them" in str(e), e
            else:
                raise AssertionError("power.adopt: not refused")
            digest = power.pending("m1", admin=True)["current_digest"]
            old, new = await power.adopt("m1", token, digest)
            assert old == new == "http://pdu.test:8080", (old, new)
            now = env.store.get("m1")
            assert now["request"]["url"] == PDU + "/on-new" and now["gen"] == 2, now
            pdu.status = 200
            assert await power.retry("m1", {}) == 200 and env.store.get("m1") is None
            assert pdu.urls[-1] == PDU + "/on-new", pdu.urls
            await until(lambda: not power._loops, what="the loops' end")
            # the store can't be written (a full disk): a request under review is sent all
            # the same, a re-target says why it was not made
            env.store.arm("m2", record("m2", state="review", review="power-on.json.bad-1"))
            env.set_board("m2", two_step("/on-new"))
            p = power.pending("m2", admin=True)
            real, sent = env.store._write, len(pdu.urls)

            def full(items):
                if items:   # (its last record's file is removed: no space needed)
                    raise OSError(28, "No space left on device")
                real(items)
            env.store._write = full
            try:
                await power.adopt("m2", p["token"], p["current_digest"])
            except powermod.PowerOnFailed as e:
                assert "could not be written" in str(e) and "No space" in str(e), e
            else:
                raise AssertionError("a re-target that was not kept")
            assert len(pdu.urls) == sent and env.store.get("m2")["gen"] == 1
            assert await power.retry("m2", {}) == 200 and env.store.get("m2") is None
            assert pdu.urls[sent:] == [PDU + "/on"], pdu.urls
            await until(lambda: not power._loops, what="the loops' end")
    asyncio.run(main())
    print("admins: sent again (also from review), owned records refused, re-target refusals "
          "and success  OK")


# ------------------------------------------------------------------ a server stop
def test_server_stop():
    async def main():
        with env_in_tmp() as (env, pdu):
            power = env.power
            await power.wait_all()   # (nothing kept: returns at once)
            assert not any("under way" in line for line in env.logs)
            # kept requests go at the stop's start; a failure is retried STOP_RETRY_S apart
            env.store.arm("m1", record("m1"))
            env.store.arm("m5", record("m5", state="review"))
            pdu.status = 500
            with mock.patch.object(powermod, "STOP_RETRY_S", 0.05):
                power.begin_stop()
                assert power.stopping and env.resetq.stopping
                await until(lambda: len(pdu.urls) >= 3, timeout=30,
                            what="the retries during the stop")
                pdu.status = 200
                await power.wait_all(limit=20)
            assert env.store.get("m1") is None and env.store.get("m5") is not None
            assert "m5" not in power._loops   # (under review: an admin's)
            await power.wait_all(limit=20)     # (only one under review: nothing to wait for)
            keys = [k for _e, k, _t, _x in env.state.notifier.sent]
            assert keys and all(k.startswith(f"power:{PDU}") for k in keys), keys
        # the stop's time is up: what is left stays for the next start (said)
        with env_in_tmp() as (env, pdu):
            power = env.power
            env.store.arm("m1", record("m1"))
            pdu.status = 500
            with mock.patch.object(power, "stop_budget", return_value=1.5), \
                    mock.patch.object(powermod, "STOP_RETRY_S", 0.05):
                power.begin_stop()
                # (retried until the stop's time is up, then the loop ends by itself)
                await until(lambda: not power._loops, timeout=30, what="the loop's end")
                tries = len(pdu.urls)
                assert tries >= 2, pdu.urls
                await power.wait_all()
            await until(lambda: not power._loops, timeout=30, what="the loop's end")
            assert env.store.get("m1") is not None and len(pdu.urls) > tries
            assert any("power-on request(s) not answered at the stop: they are sent first at "
                       "the next start" in line for line in env.logs), env.logs
    asyncio.run(main())
    print("server stop: kept requests sent and retried, the time up, what is left said  OK")


def test_outlet_locks():
    async def main():
        locks = powermod.OutletLocks()
        assert await locks.acquire("o1", "job1") is True
        locks.release("o1", "job2")           # (not its holder: nothing changes)
        assert locks.holder("o1") == "job1"
        assert await locks.acquire("o1", "job1") is True   # (re-entrant)
        locks.release("o1", "job1")
        assert locks.holder("o1") == "job1"
        locks.delegate("o1", "m1")
        assert await locks.acquire("o1", "power:m1", key="m1") is False   # (delegated)
        other = asyncio.ensure_future(locks.acquire("o1", "job3"))
        await asyncio.sleep(0.05)
        assert not other.done()
        locks.undelegate("o1", "m1")
        locks.release("o1", "job1")
        assert await asyncio.wait_for(other, 2) is True and locks.holder("o1") == "job3"
    asyncio.run(main())
    assert powermod.backoff("3") == 20.0 and powermod.backoff(True) == 5.0
    assert powermod.backoff(10 ** 9) == powermod.RETRY_MAX_S
    print("outlet locks: re-entrant, delegated, released by its holder only; backoff  OK")


def main():
    test_pending_views()
    test_reset_records()
    test_retry_loop()
    test_unreadable_store_read_again()
    test_admin_actions()
    test_server_stop()
    test_outlet_locks()
    print("\nPASS: power-on requests of two-step webhook resets")


if __name__ == "__main__":
    main()
