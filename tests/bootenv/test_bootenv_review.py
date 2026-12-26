"""Bootloader environment jobs, the cases of the 3.13 review: whole jobs and bulks on the
U-Boot simulator (test_bootenv_sim.Rig: a mapping's port is a pseudo-terminal; POSIX only,
skipped on Windows). The PDU is a function in place of resetq.send: no HTTP.

  * a webhook URL's text never reaches a job's result, transcript, the logs or the audit log;
    a blank in it is sent as %20; one no request can be sent to is refused before anything
    goes out (a two-step reset never powers off a board it can't power on);
  * a bulk by serial#: each board's own default values, a text written as it is, the identity
    an admin gave kept, the rows checked once for all boards, two boards on one outlet;
  * the outlet a reset switches: the mapping's own, whatever a parameter's default says; a
    PDU that answers late, for a reset and for a kept power-on request;
  * the status after a return to the default environment, and after a check that failed;
  * a profile's own volatile list; "reset the board first" for another bootloader and in
    Linux; values sent with the default environment said as not used; a stop while a board
    waits for its turn; the login closed after a cut off method C and after a reset command
    that restarted nothing.

Run: python3 tests/bootenv/test_bootenv_review.py
"""
from __future__ import annotations

import asyncio
import http.client
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._uboot_sim import UBootSim
from tests.bootenv.test_bootenv_sim import WHO, Rig

from ser2netweb.bootenv import resetq, service
from ser2netweb.bootenv.service import SCOPE_ROLE, Source, Target
from ser2netweb.sequences.jobs import Bulk, Who
from ser2netweb.sequences.model import SequenceError

OP = Who("op", "operator", "op", "127.0.0.1")
SCOPED = Who("prov", SCOPE_ROLE, "prov", "127.0.0.1", rest=True)
ENV = {"bootdelay": "8", "loadaddr": "0x40200000"}


def boards(*names, **kw):
    return {n: UBootSim(env={**ENV, "serial#": n.upper()}, tick=0.02, **kw) for n in names}


class Switch:
    """A PDU: http://pdu.test/<off|on|cycle>/<board>[?...] switches the simulator's power,
    then answers — `late`: only when the board's countdown is over, stopped or not (or
    raises `error`)."""

    def __init__(self, r, late=False, error=None):
        self.r, self.late, self.error = r, late, error
        self.urls: list[str] = []
        r.state.bootenv.resetq.sender = self
        r.state.config.bootenv["reset_queue"] = {"in_flight": 1, "gap_s": 0.05,
                                                 "wait_max_s": 300}

    def __call__(self, req, timeout):
        self.urls.append(req.url)
        if self.error is not None:
            raise self.error
        kind, name = req.url.split("?")[0].split("/")[3:5]
        sim = self.r.sims.get(name)
        if sim is not None:
            self.r.loop.call_soon_threadsafe(sim.power_off if kind == "off" else sim.power_on)
        end = time.monotonic() + 60
        while kind != "off" and self.late and time.monotonic() < end:
            time.sleep(0.1)
            if sim.state in ("prompt", "login"):
                break
        return 200


def webhook(url="http://pdu.test/cycle/{n}", **reset):
    return {"options": {"reset": {"method": "webhook", **reset}},
            "credentials": {"webhook_url": url}}


def two_step(off="http://pdu.test/off/{n}", on="http://pdu.test/on/{n}"):
    return {"options": {"reset": {"method": "webhook", "webhook_mode": "two_step",
                                  "off_s": 0.1}},
            "credentials": {"webhook_off_url": off, "webhook_on_url": on}}


def default(r, mid, profile, **values):
    r.state.config.bootenv["mappings"][mid] = {"profile": profile, "values": values,
                                               "mode": "merge"}
    return r.state.config.bootenv["mappings"][mid]


def holding(folder, text):
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
                if text in fh.read():
                    found.append(name)
    return found


def test_webhook_urls():
    with Rig(boards("a", "b", "c", "d")) as r:
        pdu = Switch(r)
        env = r.state.bootenv
        r.add_profile("p", {"vars": {"k": "v"}})
        # a blank, as a browser takes it: sent as %20
        r.board("a", **webhook("http://pdu.test/cycle/a?password=S3CRET&cmnd=Power Off"))
        out = r.ok(r.apply("a", "p", reset_first=True, reset=True))
        assert pdu.urls == ["http://pdu.test/cycle/a?password=S3CRET&cmnd=Power%20Off"]
        assert out["stored"] and r.sims["a"].boots == 1
        # what http.client says of a URL is never shown
        r.board("b", **webhook("http://pdu.test/cycle/b?password=S3CRET"))
        pdu.error = http.client.InvalidURL("nonnumeric port: 'S3CRET@pdu'")
        res = r.failed(r.apply("b", "p", reset_first=True, reset=True), "reset")
        assert res["detail"] == "the reset webhook failed: InvalidURL", res["detail"]
        pdu.error = None
        # a stored URL no request can be sent to (saved by an earlier release): refused
        # before anything goes out, the board stays on, nothing is kept
        del pdu.urls[:]
        for mid, kind, key in (("c", two_step(), "webhook_on_url"),
                               ("d", webhook(), "webhook_url")):
            r.board(mid, **kind)["credentials"][key] = "http://admin:S3CRET@pdu.test/on/x"
            default(r, mid, "p", n=mid)
            res = r.failed(r.apply(mid, "p", reset_first=True, reset=True), "reset")
            assert "user:password@" in res["detail"] and "S3CRET" not in str(res), res
        assert pdu.urls == [] and not env.power.store.items() and not r.sims["c"].boots
        assert holding(r.app.tmp, "S3CRET") == [], holding(r.app.tmp, "S3CRET")
    print("webhook URLs: a blank sent as %20, their text never shown, one that can't be sent "
          "refused before the power-off  OK")


def test_bulk_by_serial():
    prof = {"vars": {"ipaddr": "{ip}", "hostname": "{host}"},
            "params": [{"name": "ip", "kind": "ipv4", "default": "192.168.1.1"},
                       {"name": "host"}]}
    with Rig(boards("a", "b", "c", "d")) as r:
        env = r.state.bootenv
        r.add_profile("base", prof)
        for m in ("a", "b", "c"):
            default(r, m, "base", ip=f"10.0.0.{ord(m)}", host="h-" + m)
        r.state.config.bootenv["mappings"]["c"]["expect"] = {"serial#": "ANOTHER"}
        rows = {"A": {}, "B": {}, "C": {}, "D": {}}

        def bulk(source, mids, who=OP, rows=rows, **kw):
            g = r.start(env.start_bulk, who, source, [Target(m, by_serial=rows)
                                                      for m in mids], **kw)
            return {j.mapping_id: r.finish(j, 90) for j in list(g.jobs)}
        # each board's own values; the identity an admin gave the default is kept
        ended = bulk(Source("default"), "abc")
        for m in ("a", "b"):
            stored = r.sims[m].stored
            assert ended[m]["state"] == "done", ended[m]["result"]
            assert (stored["ipaddr"], stored["hostname"]) == (f"10.0.0.{ord(m)}", "h-" + m), \
                stored
        assert ended["c"]["result"]["reason"] == "identity", ended["c"]["result"]
        assert "hostname" not in r.sims["c"].stored
        # a text is written as it is
        ended = bulk(Source("file", vars={"t": "{{x}} {y}"}), "ab", WHO)
        assert {r.sims[m].stored["t"] for m in "ab"} == {"{{x}} {y}"}, ended
        # a saved profile: the row's values
        ended = bulk(Source("profile", "base"), "d", rows={"D": {"host": "row-d"}})
        assert r.sims["d"].stored["hostname"] == "row-d", ended
        # the rows are checked once, not once per board, and the first bad one is named
        many = {f"S{i}": {"host": "h"} for i in range(50)}
        asked = []
        real = service.resolve_values

        def counted(item, given, path="values", **kw):
            asked.append(path)
            return real(item, given, path, **kw)

        async def refused(source, by_serial):
            try:
                await env.start_bulk(WHO, source, [
                    Target(m, by_serial=by_serial) for m in ("a", "b", "c", "gone")])
            except service.JobRefused as e:
                return [row["error"] for row in e.rows]
            raise AssertionError("not refused")
        with mock.patch.object(service, "resolve_values", counted):
            errors = r.run(refused(Source("profile", "base"), many))
        assert errors == ["no mapping has the id 'gone'"], errors
        assert sum(p.startswith("serial ") for p in asked) == 50, len(asked)
        many["S7"] = {"host": "h", "ip": "nope"}
        errors = r.run(refused(Source("profile", "base"), many))
        assert len(errors) == 4 and "serial S7.ip" in errors[0], errors
        # values sent with the default environment are not used, and that is said
        out = r.ok(r.start(env.start_apply, "a", OP, Source("default"),
                           values={"ip": "10.9.9.9"}))
        assert any("(ip) were not used" in w for w in out["warnings"]), out["warnings"]
        assert r.sims["a"].stored["ipaddr"] == f"10.0.0.{ord('a')}"
        # an `expect` that is no object (a hand edit) is refused by name, never ignored
        r.state.config.bootenv["mappings"]["c"]["expect"] = ["serial#"]
        try:
            r.start(env.start_apply, "c", OP, Source("default"))
        except SequenceError as e:
            assert e.path == "expect" and "must be a JSON object" in str(e), e
        else:
            raise AssertionError("an expect that is a list was not refused")
        # two boards on one switched outlet, and one elsewhere: none waits for the other
        for m, n in (("a", "1"), ("b", "1"), ("d", "2")):
            r.board(m, **webhook(f"http://pdu.test/cycle/{n}"))
        t0 = time.monotonic()
        with mock.patch.object(service, "CLAIM_WAIT_S", 60.0):
            ended = bulk(Source("file", vars={"shared": "1"}), "abd", WHO)
        assert [e["state"] for e in ended.values()] == ["done"] * 3, \
            [e["result"]["detail"] for e in ended.values()]
        assert time.monotonic() - t0 < 60
        assert not env.power.locks._owner and env.gate()._value == service.BULK_CONCURRENCY
    print("a bulk by serial#: each default's own values, texts as they are, the admin's "
          "identity, rows checked once, a shared outlet  OK")


def test_outlets():
    prof = {"vars": {"hostname": "{host}"}, "params": [{"name": "host", "default": "h"},
                                                       {"name": "n", "default": "zz"}]}
    with Rig(boards("a", "b", "c", "k")) as r:
        env = r.state.bootenv
        pdu = Switch(r)
        r.add_profile("p", prof)
        for m in "ab":
            r.board(m, **webhook())
            default(r, m, "p", n=m)

        def went(who, fn, *args, **kw):
            del pdu.urls[:]
            job = r.start(fn, *args, reset_first=True, **kw)
            for j in list(job.jobs if isinstance(job, Bulk) else [job]):
                st = r.finish(j, 90)
                assert st["state"] == "done" or "zz" in str(pdu.urls), st["result"]
            return sorted(u.rsplit("/", 1)[1] for u in pdu.urls)
        src = Source("profile", "p")
        for who in (WHO, SCOPED, OP):   # (a parameter's default never replaces the outlet)
            assert went(who, env.start_apply, "a", who, src, values={"host": "x"}) == ["a"]
        assert went(WHO, env.start_bulk, WHO, src,
                    [Target("a", {"host": "z"}), Target("b", {"host": "z"})]) == ["a", "b"]
        # (an admin's own value does; an operator's never)
        r.sims["zz"] = r.sims["a"]
        assert went(WHO, env.start_apply, "a", WHO, src, values={"n": "zz"}) == ["zz"]
        assert went(OP, env.start_apply, "a", OP, src, values={"n": "zz"}) == ["a"]
        # a gap is filled by the parameter's default
        r.state.config.bootenv["mappings"]["a"]["values"] = {}
        assert went(WHO, env.start_apply, "a", WHO, src) == ["zz"]
        del r.sims["zz"]
        # a PDU that answers after the board's countdown: one request, and two
        pdu.late = True
        for m in "ck":
            r.sims[m].linux = True
            r.sims[m].stored["bootdelay"] = "40"
        r.board("c", **webhook("http://pdu.test/cycle/c"))
        out = r.ok(r.start(env.start_pull, "c", WHO, reset=True), 90)
        r.sims["c"].state = "kernel"   # (silent: only the reset brings its prompt)
        out = r.ok(r.start(env.start_pull, "c", WHO, reset=True), 90)
        assert out["mode"] == "uboot" and r.sims["c"].boots == 1, out
        r.board("c", **two_step("http://pdu.test/off/c", "http://pdu.test/on/c"))
        r.sims["c"].state = "kernel"
        out = r.ok(r.start(env.start_pull, "c", WHO, reset=True), 90)
        assert out["mode"] == "uboot" and r.sims["c"].boots == 2, out
        # ... and a kept power-on request, sent before the job
        r.sims["k"].power_off()
        env.power.store.arm("k", resetq.record_of(
            mapping="k", mapping_name="k", profile="p", values={}, outlet="o-k",
            on=resetq.HookRequest(step="on", url="http://pdu.test/on/k", method="POST",
                                  body=""), job="j0", by="admin"))
        out = r.ok(r.start(env.start_pull, "k", WHO), 90)
        assert out["mode"] == "uboot" and r.sims["k"].state == "prompt", out
        assert not env.power.store.items()
    print("outlets: the mapping's own for an admin, a scoped token and an operator; a PDU "
          "that answers late  OK")


def test_status():
    sims = boards("m", "x", "v", "s")
    sims["x"].env.update({"baudrate": "115200", ".flags": "a:b", "bootcount": "3", "gone": "1"})
    sims["x"].stored = dict(sims["x"].env)
    with Rig(sims) as r:
        env = r.state.bootenv
        r.add_profile("del", {"vars": {"k": "v", "serverip": ""}})
        r.add_profile("exact", {"vars": {"k": "v", "loadaddr": "0x40200000"},
                                "options": {"volatile": ["bootcount"]}})
        default(r, "m", "del")
        default(r, "x", "exact")["mode"] = "exact"

        def row(mid):
            return r.run(env.rows())[mid]["status"]

        def diff(mid):
            snap = env.snapshots.latest(mid)
            return env.default_diff(mid, snap["vars"])[0]
        # after a return to the default environment nothing differs: a variable it deletes,
        # and what an exact one leaves by design
        for mid in "mx":
            r.ok(r.start(env.start_apply, mid, OP, Source("default")))
            assert row(mid) == "same" and diff(mid) == [], (mid, diff(mid))
        assert "gone" not in sims["x"].stored and sims["x"].stored["baudrate"] == "115200"
        sims["m"].env["serverip"] = "1.2.3.4"
        sims["x"].env["more"] = "1"
        for mid, name in (("m", "serverip"), ("x", "more")):
            r.ok(r.start(env.start_pull, mid, WHO))
            assert row(mid) == "differs" and [d["name"] for d in diff(mid)] == [name], diff(mid)
        # a profile's own volatile list: loady's filesize is still no difference
        r.add_profile("own", {"vars": {"k": "v"}, "options": {"volatile": ["bootcount"]}})
        out = r.ok(r.apply("v", "own"))
        assert out["method"] == "A" and out["stored"], out
        # saveenv said OK and stored nothing: after the check the row tells what is there
        r.board("s", options={"reset": {"method": "command"}})
        r.add_profile("new", {"vars": {"k": "new"}})
        default(r, "s", "new")
        real = sims["s"]._run
        sims["s"]._run = lambda argv: sims["s"].say("Saving Environment to Flash... OK\r\n") \
            if argv[0] == "saveenv" else real(argv)
        r.failed(r.start(env.start_apply, "s", WHO, Source("default"), reboot_verify=True),
                 "verify")
        assert row("s") == "differs", row("s")
    print("status: same after a return to the default (deleted, left by design), differs "
          "after a check that failed; a profile's own volatile list  OK")


def test_ends():
    sims = boards("o", "l", "w1", "w2", "r", "h")
    for m in "lrh":
        sims[m].linux = True
    with Rig(sims) as r:
        env = r.state.bootenv
        r.add_profile("k", {"vars": {"k": "v"}})
        # another bootloader: "reset the board first" resets it (what was typed is gone)
        r.board("o", "custom", options={"reset": {"method": "command"}})
        r.add_profile("c", {"type": "custom", "vars": {"k": "v"}})
        sims["o"].env["typed"] = "by hand"
        r.ok(r.apply("o", "c", reset_first=True, reset=True))
        assert sims["o"].boots == 1 and "typed" not in sims["o"].stored, sims["o"].stored
        # ... in Linux there is none, and that is said
        login = {"login_password": "secret"}
        r.board("l", options={"reset": {"method": "command"}}, credentials=login)
        sims["l"].state = "login"
        out = r.ok(r.apply("l", "k", reset_first=True))
        assert out["method"] == "C" and sims["l"].boots == 0, out
        assert any("no reset first" in w for w in out["warnings"]), out["warnings"]
        # a stop while a board waits for its turn in a bulk ends it at once
        env._gate = asyncio.Semaphore(0)
        g = r.start(env.start_bulk, WHO, Source("profile", "k"), [Target("w1"), Target("w2")])
        first, second = g.jobs
        r.run(asyncio.sleep(0.3))
        assert first.running and first.progress.get("waiting"), first.progress
        r.state.sequences.stop(first.id, WHO)
        assert r.finish(first, 20)["state"] == "stopped"
        assert r.state.supervisor.get_runner("w1").writer_hold is None
        env._gate.release()   # (the other one's turn: not lost to the stopped one)
        r.ok(second)
        assert env._gate._value == 1, env._gate
        env._gate = None
        # a reset command that restarts nothing in Linux: the login the job made is closed
        r.board("r", options={"reset": {"method": "command"}, "autoboot": {"timeout_s": 1}},
                credentials=login)
        sims["r"].state = "login"
        r.failed(r.apply("r", "k", method="B", reset=True), "autoboot")
        assert "reset" in sims["r"].commands_run and sims["r"].state == "login", \
            sims["r"].state
        # method C stopped in its here-document: left, nothing on the board, logged out
        r.board("h", credentials=login)
        sims["h"].state = "login"
        line = sims["h"]._line
        jobs = []

        def stop_in_heredoc(text):
            line(text)
            if sims["h"].state == "heredoc":
                r.state.sequences.stop(jobs[0].id, WHO)
        sims["h"]._line = stop_in_heredoc
        jobs.append(r.apply("h", "k"))
        assert r.finish(jobs[0])["state"] == "stopped"
        assert sims["h"].state == "login" and not sims["h"].files, sims["h"].state
    print("ends: another bootloader reset first, none in Linux, a stop while waiting, the "
          "login closed after a reset that was none and a cut off method C  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("SKIP: needs POSIX pseudo-terminals")
        return
    test_webhook_urls()
    test_bulk_by_serial()
    test_outlets()
    test_status()
    test_ends()
    print("\nPASS: bootloader jobs: webhooks, bulks by serial#, outlets, status and ends")


if __name__ == "__main__":
    main()
