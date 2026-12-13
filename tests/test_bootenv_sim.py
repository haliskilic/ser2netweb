"""Bootloader environment jobs end to end against a simulated U-Boot (tests/_uboot_sim.py)
on pseudo-terminals: each mapping's serial port is a PTY that pyserial opens as a real
port, the simulator plays the board on its other end (POSIX; skipped on Windows).

  * pull: a snapshot with the board's identity and the environment's size;
  * apply, merge: method A (loady + crc32 + env import with the true size), the backup
    snapshot, the read-back, saveenv; loadx when loady is missing; no crc32 (checked by
    reading it back); no env import -> method B; the simple parser (; and $ kept, blanks
    in a row refused when A can't be used); no saveenv -> "applied, not persistent";
  * exact (the others deleted, protected and volatile kept) with A and B;
  * write-once variables: the board's value kept with a warning, forced with setenv -f;
  * factory: env default -a, the profile on top, the protected variables written back
    (ethaddr and serial# after a forced reset, a profile's own protected variable);
  * keyed autoboot (AUTOBOOT_KEYED) after a reset by webhook (a power switch) and by the
    reset command, and a reboot verify;
  * pre-checks stop before anything is written: overflow, the wrong board's identity;
  * character loss without pacing (the echo check fails) and none with it;
  * stopping a job before saveenv leaves the stored environment untouched;
  * Linux: method C (login, here-document, cksum, fw_setenv -s, fw_printenv);
  * a custom profile (templates); single variables (get, set, delete; a protected one
    refused); a bulk run by serial# (a board without a row stops at its identity);
  * the review's regressions: a name with ; $ or a leading - never reaches the board; a
    failed or stopped write is rolled back (by a reset, or by putting values back), and
    what can't be marks the mapping dirty (no saveenv until a reset); a saveenv that
    erased and failed is tried again, and a second failure says the storage is unknown;
    Linux's default environment (bad CRC) is not written over; a factory reset writes the
    protected values back (by import what a line can't carry) or is refused first; control
    characters never reach a board (method C goes base64); the Linux login is closed; a
    board that keeps printing is left alone, and none is reset while a network client is
    connected; two boards with one serial# both stop; a webhook's redirect is not followed;
  * the second review's: the dirty mark is on disk before the first RAM change and stays
    when the server stops mid-way (the job cancelled), so after a restart no job saves
    until a reset; the first keys are Ctrl-U and a blank line (a line a console user left
    typed is not run, a repeatable command is not repeated; hush and the simple parser);
    saveenv's answers of other media and versions (old NOR, redundant SPI, EEPROM, NAND
    with a bad block) stored once, an unknown answer taken with a warning; backslashes
    written by A and read back exactly (U-Boot's printenv escapes them), refused for B; a
    value of several lines whose later line reads serial#=... is not the board's
    serial#; a reboot verify that fails after saveenv says the environment is stored; a
    printenv cut short decides nothing; a web console user keeps the board from being
    reset; a bulk by serial# does not wait for a job that ended before it began; a
    mapping restart waits for saveenv's answer; the reset webhook takes the admin's values,
    not an operator's.

Run: python3 tests/test_bootenv_sim.py
"""
from __future__ import annotations

import asyncio
import http.server
import inspect
import os
import sys
import threading
import time

from _asgi import App
from _uboot_sim import PtySim, UBootSim

from ser2netweb.bootenv import profile as prof
from ser2netweb.bootenv.service import Source, Target, parse_rows_csv
from ser2netweb.sequences.jobs import Who

WHO = Who("tester", "admin", "tester", "127.0.0.1")
FAST = {"timeout_s": 5, "autoboot": {"timeout_s": 10}}


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def mapping(mid, path):
    return {"id": mid, "name": mid, "serial": {"port": path, "baudrate": 115200},
            "network": {"bind_ip": "127.0.0.1", "port": free_port()}}


class Rig:
    """An App whose mappings' ports are simulators on PTYs."""

    def __init__(self, sims: dict[str, UBootSim], profiles: dict | None = None):
        self.sims = sims
        self.loop = asyncio.new_event_loop()
        self.ptys = {mid: self.loop.run_until_complete(PtySim(sim).start(boot=False))
                     for mid, sim in sims.items()}
        for sim in sims.values():
            sim.state = "prompt"
        cfg = {"mappings": [mapping(mid, p.path) for mid, p in self.ptys.items()],
               "bootenv": {"profiles": profiles or {}}}
        self.app = App(cfg)
        self.app.loop.close()
        self.app.loop = self.loop
        self.state = self.app.state

    def __enter__(self):
        self.run(self.state.sequences.load())   # (as at a start: the regex workers may run)
        self.run(self.state.supervisor.start_all(self.state.config))
        end = time.monotonic() + 10
        while any(self.state.supervisor.get_runner(m) is None
                  or self.state.supervisor.get_runner(m).serial_instance is None
                  for m in self.sims):
            assert time.monotonic() < end, "the PTY ports did not open"
            self.run(asyncio.sleep(0.05))
        return self

    def __exit__(self, *exc):
        self.run(self.state.sequences.stop_all())
        for p in self.ptys.values():
            p.close(self.loop)
        self.run(asyncio.sleep(0.05))
        self.app.__exit__(*exc)

    def run(self, aw):
        return self.loop.run_until_complete(aw)

    def finish(self, job, timeout=60.0):
        async def wait():
            end = time.monotonic() + timeout
            while job.running:
                assert time.monotonic() < end, "the job did not end"
                await asyncio.sleep(0.05)
        self.run(wait())
        return job.status()

    def transcript(self, job):
        return self.run(self.state.sequences.transcript_text(job.id)) or ""

    def ok(self, job, timeout=60.0):
        st = self.finish(job, timeout)
        assert st["state"] == "done", (st["result"], self.transcript(job))
        return st["result"]["bootenv"]

    def failed(self, job, reason, timeout=60.0):
        st = self.finish(job, timeout)
        assert st["state"] == "failed" and st["result"]["reason"] == reason, \
            (st["result"], self.transcript(job))
        return st["result"]

    def add_profile(self, name, raw):
        item, _w = prof.parse_profile(raw)
        self.state.config.bootenv["profiles"][name] = item

    def start(self, fn, *args, **kw):
        """Start a job (on the loop, as a request does)."""
        async def go():
            res = fn(*args, **kw)
            return await res if asyncio.iscoroutine(res) else res
        return self.run(go())

    def apply(self, mid, name, **kw):
        values = kw.pop("values", None)
        return self.start(self.state.bootenv.start_apply, mid, WHO, Source("profile", name),
                          values=values, **kw)


BASE = {"vars": {"bootdelay": "5", "ipaddr": "{ip}", "bootcmd": "run a; bootm ${loadaddr}",
                 "serverip": ""},
        "params": [{"name": "ip", "kind": "ipv4"}], "options": FAST}


def test_pull_and_merge():
    sims = {"a": UBootSim(env_size=4096, env={"bootdelay": "2", "loadaddr": "0x40200000",
                                               "serverip": "10.0.0.1", "ethaddr": "00:11:22:33:44:55",
                                               "serial#": "A1", "board": "sim"}),
            "b": UBootSim(missing=("loady",)),
            "c": UBootSim(missing=("crc32",)),
            "d": UBootSim(missing=("env import",)),
            "e": UBootSim(parser="simple", missing=("env import",)),
            "f": UBootSim(missing=("saveenv",)),
            "g": UBootSim(env_size=256 * 1024, env={f"var{i:04d}": "v" * 56 for i in range(2000)})}
    with Rig(sims) as r:
        r.add_profile("base", BASE)
        # ---- pull
        out = r.ok(r.start(r.state.bootenv.start_pull, "a", WHO))
        assert out["identity"] == {"serial#": "A1", "ethaddr": "00:11:22:33:44:55",
                                   "board": "sim", "version": "U-Boot 2023.01 (Jan 01 2024 - "
                                                              "00:00:00 +0000)"}, out
        assert out["vars"]["serverip"] == "10.0.0.1" and out["size"][1] == 4091
        snap = r.state.bootenv.snapshots.get(out["snapshot"])
        assert snap["kind"] == "pull" and snap["vars"]["board"] == "sim"
        # ---- a large environment (128 KB): read whole
        out = r.ok(r.start(r.state.bootenv.start_pull, "g", WHO))
        assert len(out["vars"]) == 2000 and out["size"][0] >= 128000, out["size"]
        # ---- merge, method A (auto), saved, verified
        job = r.apply("a", "base", values={"ip": "10.0.0.20"})
        out = r.ok(job)
        assert out["method"] == "A" and out["persistent"] and out["verify"]["ok"], out
        st = sims["a"].stored
        assert st["ipaddr"] == "10.0.0.20" and st["bootcmd"] == "run a; bootm ${loadaddr}"
        assert st["bootdelay"] == "5" and "serverip" not in st and st["board"] == "sim"
        backup = r.state.bootenv.snapshots.get(out["backup"])
        assert backup["kind"] == "backup" and backup["vars"]["serverip"] == "10.0.0.1"
        assert any(c.startswith("loady 0x40200000") for c in sims["a"].commands_run)
        size = len(b"bootdelay=5\nipaddr=10.0.0.20\nbootcmd=run a; bootm ${loadaddr}\nserverip=\n")
        assert f"env import -t 0x40200000 {hex(size)}" in sims["a"].commands_run, \
            sims["a"].commands_run
        assert any(c.startswith("crc32 ") for c in sims["a"].commands_run)
        text = r.transcript(job)
        assert "crc32" in text and "matches" in text
        # ---- loadx when loady is missing
        out = r.ok(r.apply("b", "base", values={"ip": "10.0.0.21"}))
        assert out["method"] == "A" and sims["b"].stored["ipaddr"] == "10.0.0.21"
        assert any(c.startswith("loadx ") for c in sims["b"].commands_run)
        # ---- no crc32: read back only
        job = r.apply("c", "base", values={"ip": "10.0.0.22"})
        out = r.ok(job)
        assert out["method"] == "A" and sims["c"].stored["ipaddr"] == "10.0.0.22"
        assert "no crc32 command" in r.transcript(job)
        # ---- no env import: B
        out = r.ok(r.apply("d", "base", values={"ip": "10.0.0.23"}))
        assert out["method"] == "B" and sims["d"].stored["bootcmd"] == "run a; bootm ${loadaddr}"
        assert "setenv 'bootcmd' 'run a; bootm ${loadaddr}'" in sims["d"].commands_run
        assert "setenv 'serverip'" in sims["d"].commands_run or "serverip" not in sims["d"].env
        # ---- simple parser: ; and $ kept by single quotes; blanks in a row refused
        out = r.ok(r.apply("e", "base", values={"ip": "10.0.0.24"}))
        assert out["probe"]["parser"] == "simple" and out["method"] == "B"
        assert sims["e"].stored["bootcmd"] == "run a; bootm ${loadaddr}", sims["e"].stored
        r.add_profile("spaces", {"vars": {"x": "a  b"}, "options": FAST})
        res = r.failed(r.apply("e", "spaces"), "precheck")
        assert "blanks" in res["detail"] and "x" not in sims["e"].env
        # ---- no saveenv: applied, not persistent
        out = r.ok(r.apply("f", "base", values={"ip": "10.0.0.25"}))
        assert not out["persistent"] and sims["f"].env["ipaddr"] == "10.0.0.25"
        assert "ipaddr" not in sims["f"].stored
        assert any("not persistent" in w for w in out["warnings"]), out
    print("pull, merge with A (loady, loadx, no crc32), B (no env import, simple parser), "
          "no saveenv  OK")


def test_exact_protected_factory():
    env = {"bootdelay": "2", "loadaddr": "0x40200000", "ethaddr": "00:11:22:33:44:55",
           "serial#": "A1", "extra": "1", "stdout": "serial", "board_id": "7"}
    sims = {"a": UBootSim(env=dict(env)), "b": UBootSim(env=dict(env)),
            "c": UBootSim(env=dict(env), defaults={"bootdelay": "3", "loadaddr": "0x40200000",
                                                    "factory": "yes"})}
    with Rig(sims) as r:
        r.add_profile("exact", {"vars": {"bootdelay": "1", "loadaddr": "0x40200000",
                                         "ethaddr": "66:55:44:33:22:11"}, "options": FAST})
        # ---- exact with A: extra deleted; ethaddr, serial#, stdout kept
        out = r.ok(r.apply("a", "exact", mode="exact"))
        st = sims["a"].stored
        assert out["method"] == "A" and "extra" not in st and "board_id" not in st, st
        assert st["ethaddr"] == "00:11:22:33:44:55" and st["serial#"] == "A1"
        assert st["stdout"] == "serial" and st["bootdelay"] == "1"
        assert any("protected" in w for w in out["warnings"]), out
        # ---- exact with B; forced: setenv -f changes ethaddr
        out = r.ok(r.apply("b", "exact", mode="exact", method="B", force=True))
        st = sims["b"].stored
        assert out["method"] == "B" and "extra" not in st and st["ethaddr"] == "66:55:44:33:22:11"
        assert "setenv -f 'ethaddr' '66:55:44:33:22:11'" in sims["b"].commands_run
        # ---- factory (forced: env default -f -a clears ethaddr and serial#): written back
        r.add_profile("fac", {"vars": {"bootdelay": "4"},
                              "options": {**FAST, "protected": ["ethaddr", "eth*addr",
                                                                "serial#", "board_id"]}})
        out = r.ok(r.apply("c", "fac", mode="factory", force=True))
        st = sims["c"].stored
        assert "env default -f -a" in sims["c"].commands_run
        assert st["factory"] == "yes" and st["bootdelay"] == "4" and "extra" not in st, st
        assert st["ethaddr"] == "00:11:22:33:44:55" and st["serial#"] == "A1"
        assert st["board_id"] == "7", st
        # not forced: env default -a clears them too (as U-Boot 2025.01 does): all written
        # back
        sims["c"].stored.update(extra="2", board_id="8")
        sims["c"].env = dict(sims["c"].stored)
        out = r.ok(r.apply("c", "fac", mode="factory"))
        st = sims["c"].stored
        assert "env default -a" in sims["c"].commands_run and st["board_id"] == "8"
        assert st["ethaddr"] == "00:11:22:33:44:55" and st["serial#"] == "A1"
        assert "extra" not in st
    print("exact (A, B), write-once kept / forced, factory with the protected written back  OK")


class Hook(http.server.BaseHTTPRequestHandler):
    hits: list[tuple[str, str, str]] = []
    on_hit = None

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        Hook.hits.append((self.path, body, self.headers.get("X-Key", "")))
        if self.path.startswith("/redirect"):   # (L2: not followed, the header not sent on)
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.end_headers()
            return
        self.send_response(204)
        self.end_headers()
        if Hook.on_hit is not None:
            Hook.on_hit()

    def log_message(self, *a):
        pass


def test_reset_keyed_reboot():
    sims = {"a": UBootSim(keyed="sTop", bootdelay=2), "b": UBootSim(bootdelay=1)}
    server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with Rig(sims) as r:
            loop = r.loop
            Hook.on_hit = lambda: loop.call_soon_threadsafe(sims["a"].power_on)
            sims["a"].state = "kernel"   # (booted past its bootloader: no prompt)
            url = f"http://127.0.0.1:{server.server_port}/outlet/{{outlet}}"
            r.add_profile("keyed", {
                "vars": {"bootdelay": "1", "k": "{outlet}"},
                "params": [{"name": "outlet", "kind": "integer"}],
                "options": {**FAST, "autoboot": {"regex": "enter the password", "key": "text",
                                                 "timeout_s": 10},
                            "reset": {"method": "webhook",
                                      "webhook_body": '{"o": "{outlet}"}'},
                            "reboot_verify": True},
                "credentials": {"stop_string": "sTop", "webhook_url": url,
                                "webhook_header": "X-Key: k1"}})
            # (no answer: never reset on a guess ...)
            res = r.failed(r.apply("a", "keyed", values={"outlet": "3"}), "no_answer")
            assert "nothing was reset" in res["detail"] and not Hook.hits, res
            # (... only when asked to, and nobody used the console for a while)
            job = r.apply("a", "keyed", values={"outlet": "3"}, reset=True)
            out = r.ok(job, 90)
            assert Hook.hits[0] == ("/outlet/3", '{"o": "3"}', "k1"), Hook.hits
            assert out["reboot"]["ok"] and sims["a"].stored["k"] == "3", out
            assert sims["a"].boots >= 2
            text = r.transcript(job)
            assert "sTop" not in text and "******" in text, text
            assert "webhook answered HTTP 204" in text and url not in text
            # reset by the board's reset command (at the bootloader's prompt, for the reboot
            # verify) and a no-prompt board without a reset: a clear failure
            r.add_profile("plain", {"vars": {"bootdelay": "1", "x": "y"},
                                    "options": {**FAST, "reboot_verify": True}})
            out = r.ok(r.apply("b", "plain"), 60)
            assert out["reboot"]["ok"] and "reset" in sims["b"].commands_run
            sims["b"].state = "kernel"
            res = r.failed(r.apply("b", "plain", reset=True), "no_answer")
            assert "the profile has no reset" in res["detail"], res
            # a webhook's redirect is not followed (its secret header would go along)
            r.add_profile("redir", {"vars": {"x": "1"}, "options": {
                **FAST, "reset": {"method": "webhook"}},
                "credentials": {"webhook_url": f"http://127.0.0.1:{server.server_port}"
                                               "/redirect", "webhook_header": "X-Key: k2"}})
            res = r.failed(r.apply("b", "redir", reset=True), "reset")
            assert "redirect is not followed" in res["detail"], res
            assert not any(p == "/stolen" for p, _b, _k in Hook.hits), Hook.hits
    finally:
        server.shutdown()
    print("reset by webhook and command, keyed autoboot (stop string masked), reboot "
          "verify, no prompt  OK")


def test_prechecks_pacing_abort():
    sims = {"a": UBootSim(env_size=600, env={"bootdelay": "2", "serial#": "A1",
                                            "loadaddr": "0x40200000"}),
            "b": UBootSim(rx_buffer=8, missing=("env import",)),
            "c": UBootSim(missing=("env import",))}
    with Rig(sims) as r:
        r.add_profile("big", {"vars": {"big": "x" * 700}, "options": FAST})
        n = len(sims["a"].commands_run)
        res = r.failed(r.apply("a", "big"), "precheck")
        assert "would take" in res["detail"] and res["bootenv"]["backup"]
        ran = sims["a"].commands_run[n:]
        assert not any(c.startswith(("setenv", "env import", "loady", "saveenv")) for c in ran)
        r.add_profile("small", {"vars": {"x": "1"}, "options": FAST})
        res = r.failed(r.apply("a", "small", expect={"serial#": "B2"}), "identity")
        assert "another board" in res["detail"] and "x" not in sims["a"].env
        # ---- characters lost without pacing; none with it
        res = r.failed(r.apply("b", "small"), "echo")
        assert sims["b"].lost > 0 and "x" not in sims["b"].stored
        sims["b"].lost = 0
        r.add_profile("paced", {"vars": {"x": "1", "y": "two words"},
                                "options": {**FAST, "char_delay_ms": 4}})
        r.ok(r.apply("b", "paced"), 90)
        assert sims["b"].stored["y"] == "two words" and sims["b"].lost == 0
        # ---- stopped before saveenv: the stored environment is untouched
        r.add_profile("slow", {"vars": {f"v{i}": str(i) for i in range(30)},
                               "options": {**FAST, "line_delay_ms": 150}})
        before = dict(sims["c"].stored)
        job = r.apply("c", "slow")

        async def stop_when_writing():
            end = time.monotonic() + 30
            while (job.progress or {}).get("phase") != "write" or \
                    (job.progress or {}).get("done", 0) < 3:
                assert time.monotonic() < end, job.progress
                await asyncio.sleep(0.05)
            r.state.sequences.stop(job.id, WHO)
        r.run(stop_when_writing())
        st = r.finish(job)
        assert st["state"] == "stopped", st["result"]
        b = st["result"]["bootenv"]
        # (rolled back: the RAM environment is the stored one again)
        assert sims["c"].stored == before and "v1" not in sims["c"].env, sims["c"].env
        assert b["rollback"] == "restored" and "put back" in b["note"], b
        assert not r.state.bootenv.dirty_of("c")
    print("overflow and identity stop first, character loss and pacing, stopped before "
          "saveenv: nothing stored, the RAM environment put back  OK")


def test_linux_custom_single_bulk():
    sims = {"a": UBootSim(linux=True, env={"bootdelay": "1", "serial#": "L1"}),
            "b": UBootSim(), "c": UBootSim(env={"bootdelay": "2", "serial#": "S1",
                                                "loadaddr": "0x40200000"}),
            "d": UBootSim(env={"bootdelay": "2", "serial#": "S2", "loadaddr": "0x40200000"}),
            "e": UBootSim(env={"bootdelay": "2", "serial#": "S9", "loadaddr": "0x40200000"})}
    with Rig(sims) as r:
        # ---- Linux: method C
        sims["a"].state = "login"
        r.add_profile("lx", {"vars": {"bootdelay": "3", "bootargs": "console=ttyS0 quiet"},
                             "options": FAST, "credentials": {"login_password": "secret"}})
        job = r.apply("a", "lx")
        out = r.ok(job)
        assert out["method"] == "C" and out["persistent"], out
        assert sims["a"].stored["bootargs"] == "console=ttyS0 quiet"
        assert not sims["a"].files and "secret" not in r.transcript(job)
        # ---- custom profile
        r.add_profile("cu", {"type": "custom", "vars": {"x": "a b", "y": ""},
                             "custom": {"set": "setenv {name} {value}", "delete": "setenv {name}",
                                        "save": "saveenv", "read": "printenv",
                                        "quote": "single", "errors": ["Unknown command"]},
                             "options": {**FAST, "prompt": "=> "}})
        sims["b"].env["y"] = "old"
        out = r.ok(r.apply("b", "cu"))
        assert out["method"] == "B" and sims["b"].stored["x"] == "a b" and "y" not in sims["b"].stored
        # ---- single variables
        bootenv = r.state.bootenv
        out = r.ok(r.start(bootenv.start_var, "b", WHO, "x"))
        assert out["value"] == "a b"
        out = r.ok(r.start(bootenv.start_var, "b", WHO, "z", "1 2", op="set"))
        assert sims["b"].stored["z"] == "1 2" and out["persistent"]
        out = r.ok(r.start(bootenv.start_var, "b", WHO, "z", op="delete"))
        assert "z" not in sims["b"].stored
        out = r.ok(r.start(bootenv.start_var, "b", WHO, "nope"))
        assert out["value"] is None
        sims["b"].env["ethaddr"] = sims["b"].stored["ethaddr"] = "00:11:22:33:44:55"
        res = r.failed(r.start(bootenv.start_var, "b", WHO, "ethaddr", "66:55:44:33:22:11",
                               op="set"),
                       "precheck")
        assert "protected" in res["detail"]
        # ---- bulk by serial#
        r.add_profile("ser", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip", "kind": "ipv4"}],
                              "options": FAST})
        targets, key = parse_rows_csv("serial#,ip\nS1,10.0.1.1\nS2,10.0.1.2\n", {"ip"},
                                      lambda ref: None)
        assert key == "serial#"
        rows = targets[0].by_serial
        group = r.start(bootenv.start_bulk, WHO, Source("profile", "ser"),
                        [Target(m, by_serial=rows) for m in ("c", "d", "e")])
        for j in group.jobs:
            r.finish(j)
        states = {j.mapping_id: (j.state, j.result.get("reason")) for j in group.jobs}
        assert states == {"c": ("done", ""), "d": ("done", ""), "e": ("failed", "identity")}, \
            states
        assert sims["c"].stored["ipaddr"] == "10.0.1.1" and sims["d"].stored["ipaddr"] == "10.0.1.2"
        assert "ipaddr" not in sims["e"].stored
    print("Linux method C, custom profile, single variables, bulk by serial#  OK")


def test_review_regressions():
    import json as _json
    from ser2netweb.sequences.jobs import JobRefused
    sims = {"a": UBootSim(env={"bootdelay": "2", "loadaddr": "0x40200000", "evil": "saveenv",
                               "ethaddr": "00:11:22:33:44:55", "serial#": "A1"}),
            "b": UBootSim(env={"bootdelay": "2", "loadaddr": "0x40200000", "q": "it's"},
                          missing=("env import",)),
            "c": UBootSim(env={"bootdelay": "2", "loadaddr": "0x40200000"}, save_fails=1),
            "d": UBootSim(linux=True, bad_crc=True, env={"bootcmd": "run mmcboot"},
                          tool_defaults={"bootcmd": "bootp; bootm"}),
            "e": UBootSim(env={"bootdelay": "2", "loadaddr": "0x40200000",
                               "ethaddr": "00:11:22:33:44:55", "serial#": "E1", "keep": "it's"}),
            "f": UBootSim(env={"bootdelay": "2", "serial#": "DUP", "loadaddr": "0x40200000"}),
            "g": UBootSim(env={"bootdelay": "2", "serial#": "DUP", "loadaddr": "0x40200000"})}
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        # ---- C1 / H3: names with ; $ or a leading - are refused before any job
        for name in ("x;$evil", "x;saveenv", "-f", "#c", "a b", "x'y"):
            try:
                r.start(bootenv.start_var, "a", WHO, name)
                raise AssertionError(name)
            except JobRefused as e:
                assert e.code == "invalid", e
            try:
                r.start(bootenv.start_var, "a", WHO, name, "ethaddr", op="set")
                raise AssertionError(name)
            except JobRefused:
                pass
        assert sims["a"].saves == 0 and sims["a"].stored["ethaddr"] == "00:11:22:33:44:55"
        # a read never types the name: printenv whole
        n = len(sims["a"].commands_run)
        out = r.ok(r.start(bootenv.start_var, "a", WHO, "evil"))
        assert out["value"] == "saveenv" and "printenv -a" in sims["a"].commands_run[n:]
        assert not any("evil" in c for c in sims["a"].commands_run[n:]), sims["a"].commands_run
        # ---- H6: control characters never reach a board
        try:
            r.start(bootenv.start_var, "a", WHO, "x", "x\x03reboot", op="set")
            raise AssertionError("control character accepted")
        except JobRefused:
            pass
        # ---- H1: a rollback that can't put a value back marks the mapping dirty; a later
        # save is refused until a reset first
        r.add_profile("bq", {"vars": {"q": "new", "z": "1"},
                             "options": {**FAST, "method": "B", "line_delay_ms": 300,
                                         "reset": {"method": "command"}}})
        job = r.apply("b", "bq", reset=False)

        async def stop_after_first_line():
            end = time.monotonic() + 30
            while (job.progress or {}).get("done", 0) < 1:
                assert time.monotonic() < end, job.progress
                await asyncio.sleep(0.02)
            r.state.sequences.stop(job.id, WHO)
        r.run(stop_after_first_line())
        st = r.finish(job)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and b["rollback"] == "failed" and b["dirty"], b
        assert "could not be put back" in b["note"] and "reset the board" in b["note"], b
        assert bootenv.dirty_of("b") and sims["b"].stored["q"] == "it's"
        r.add_profile("bz", {"vars": {"z": "2"}, "options": {**FAST,
                                                             "reset": {"method": "command"}}})
        res = r.failed(r.apply("b", "bz", reset=False), "precheck")
        assert "earlier job left" in res["detail"] and sims["b"].saves == 0
        out = r.ok(r.apply("b", "bz", reset_first=True))
        assert not bootenv.dirty_of("b") and sims["b"].stored["z"] == "2"
        assert sims["b"].stored["q"] == "it's", sims["b"].stored   # (the half write is gone)
        # ... and a failure with a reset in the profile is rolled back by a reset
        r.add_profile("bslow", {"vars": {f"v{i}": "x" for i in range(10)},
                                "options": {**FAST, "method": "B", "line_delay_ms": 300,
                                            "reset": {"method": "command"},
                                            "autoboot": {"timeout_s": 10}}})
        boots = sims["b"].boots
        job = r.apply("b", "bslow", reset=True)
        r.run(stop_after_first_line())
        st = r.finish(job, 90)
        assert st["result"]["bootenv"]["rollback"] == "reset", st["result"]["bootenv"]
        assert sims["b"].boots > boots and "v0" not in sims["b"].env
        # ---- H2: saveenv erased and failed: tried again (the RAM copy is right)
        r.add_profile("c1", {"vars": {"c": "1"}, "options": FAST})
        out = r.ok(r.apply("c", "c1"))
        assert sims["c"].stored.get("c") == "1" and \
            any("failed once" in w for w in out["warnings"]), out
        sims["c"].save_fails = 2
        r.add_profile("c2", {"vars": {"c": "2"}, "options": FAST})
        res = r.failed(r.apply("c", "c2"), "save")
        b = res["bootenv"]
        assert b["storage"] == "unknown" and "Do not reset" in b["note"], b
        assert "nothing was stored" not in b["note"] and sims["c"].stored == {}
        # ---- H4: fw_printenv's default environment is not written over
        sims["d"].state = "login"
        r.add_profile("lx", {"vars": {"ipaddr": "10.0.0.9"}, "options": FAST,
                             "credentials": {"login_password": "secret"}})
        res = r.failed(r.apply("d", "lx"), "precheck")
        assert "default environment" in res["detail"] and sims["d"].stored == \
            {"bootcmd": "run mmcboot"}
        assert sims["d"].state == "login"   # (M4: logged out after the job)
        out = r.ok(r.apply("d", "lx", force=True))
        assert any("base64 -d" in c for c in sims["d"].commands_run)
        assert sims["d"].state == "login" and sims["d"].stored["ipaddr"] == "10.0.0.9"
        # ---- H5: factory writes back a protected value a line can't carry (by import)
        r.add_profile("fac", {"vars": {"bootdelay": "4"},
                              "options": {**FAST, "protected": ["ethaddr", "serial#", "keep"]}})
        out = r.ok(r.apply("e", "fac", mode="factory"))
        st_e = sims["e"].stored
        assert st_e["keep"] == "it's" and st_e["ethaddr"] == "00:11:22:33:44:55", st_e
        # ... and is refused before env default when it can't
        sims["e"].missing.add("env import")
        n = len(sims["e"].commands_run)
        res = r.failed(r.apply("e", "fac", mode="factory"), "precheck")
        assert "keep (protected)" in res["detail"]
        assert not any("env default" in c for c in sims["e"].commands_run[n:])
        # ---- M6: two boards with one serial#: both stop
        r.add_profile("ser", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip"}],
                              "options": FAST})
        group = r.start(bootenv.start_bulk, WHO, Source("profile", "ser"),
                        [Target(m, by_serial={"DUP": {"ip": "10.0.0.1"}}) for m in ("f", "g")])
        for j in group.jobs:
            r.finish(j)
        reasons = sorted(j.result.get("reason") for j in group.jobs)
        assert reasons == ["identity", "identity"], [j.result for j in group.jobs]
        assert "ipaddr" not in sims["f"].stored and "ipaddr" not in sims["g"].stored
        # ---- M5: a board that keeps printing is left alone
        r.start(sims["f"].start_printing)
        heard = len(sims["f"].heard)
        res = r.failed(r.start(bootenv.start_pull, "f", WHO), "board_busy")
        sims["f"].printing = False
        assert len(sims["f"].heard) == heard, "something was sent to a busy board"
        # ... and no reset while a network client is connected (unless asked for)
        sims["g"].state = "kernel"
        port = r.state.config.get_mapping("g").network.port

        async def client():
            return await asyncio.open_connection("127.0.0.1", port)
        reader, writer = r.run(client())
        r.run(asyncio.sleep(0.3))
        r.add_profile("rg", {"vars": {"x": "1"}, "options": {**FAST,
                                                             "reset": {"method": "command"}}})
        res = r.failed(r.apply("g", "rg"), "no_answer")
        assert "someone else uses the board" in res["detail"], res
        res = r.failed(r.apply("g", "rg", reset=True), "no_answer")   # (asked: not either)
        assert "someone else uses the board" in res["detail"], res
        writer.close()
        _json.dumps(res)
    print("review regressions: names, rollback and dirty, saveenv retry and unknown storage, "
          "bad CRC, factory write-back, control characters, logout, busy board, clients, "
          "duplicate serial#  OK")


OLD_SAVES = {
    # (U-Boot 2016.x common/env_flash.c, single copy; cmd_nvedit's do_env_save)
    "nor": "Saving Environment to Flash...\r\nUn-Protected 1 sectors\r\nErasing Flash...\r\n"
           ". done\r\nErased 1 sectors\r\nWriting to Flash... done\r\nProtected 1 sectors\r\n",
    # (common/env_sf.c with CONFIG_ENV_OFFSET_REDUND)
    "spi": "Saving Environment to SPI Flash...\r\nSF: Detected n25q128a13 with page size 256 "
           "Bytes, erase size 64 KiB, total 16 MiB\r\nErasing SPI flash...Writing to SPI "
           "flash...done\r\nValid environment: 2\r\n",
    # (common/env_eeprom.c: nothing of its own)
    "eep": "Saving Environment to EEPROM...\r\n",
    # (any version, env/nand.c: a bad block in CONFIG_ENV_RANGE)
    "nand": "Saving Environment to NAND... Erasing NAND...\r\n\rSkipping bad block at  "
            "0x00400000\r\n\rErasing at 0x4e0000 -- 100% complete.\r\nWriting to NAND... OK"
            "\r\nOK\r\n",
    "odd": "Saving Environment to Somewhere...\r\nsomething we never saw\r\n",
}


def test_second_review():
    from ser2netweb.sequences import jobs as jobsmod
    from ser2netweb.sequences.jobs import JobRefused
    env0 = {"bootdelay": "2", "loadaddr": "0x40200000"}
    sims = {"n1": UBootSim(env=dict(env0)),
            "c": UBootSim(env=dict(env0)), "cs": UBootSim(env=dict(env0), parser="simple",
                                                          missing=("env import",)),
            "bs": UBootSim(env={**env0, "serial#": "B1", "ml": "first\nserial#=FAKE"}),
            "rv": UBootSim(env=dict(env0)), "cut": UBootSim(env=dict(env0), cut_printenv=True),
            "w": UBootSim(env=dict(env0)), "f2": UBootSim(env={**env0, "serial#": "F"}),
            "g2": UBootSim(env={**env0, "serial#": "G"}),
            "sv": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... OK\r\n",
                           save_delay=1.5),
            **{k: UBootSim(env=dict(env0), save_answer=t) for k, t in OLD_SAVES.items()}}
    op = Who("op", "operator", "op", "127.0.0.1")
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        # ---- N1: the mark is on disk before the first RAM change; a stop of the server
        # (stop_all cancels what did not end in time) leaves it; after a restart no job
        # saves until the board is reset
        r.add_profile("slow", {"vars": {f"v{i}": "x" for i in range(10)},
                               "options": {**FAST, "method": "B", "line_delay_ms": 300}})
        job = r.apply("n1", "slow", reset=False)

        async def lines(n):
            end = time.monotonic() + 60
            while (job.progress or {}).get("done", 0) < n:
                assert time.monotonic() < end, job.progress
                await asyncio.sleep(0.02)
        r.run(lines(2))
        marks = bootenv.snapshots.marks()
        assert marks.get("n1", {}).get("state") == "writing", marks   # (a crash leaves it)
        keep = jobsmod.STOP_WAIT_S
        jobsmod.STOP_WAIT_S = 0.2   # (the rollback is cancelled half-way)
        try:
            r.run(r.state.sequences.stop_all())
        finally:
            jobsmod.STOP_WAIT_S = keep
        assert job.state == "stopped", job.result
        assert "n1" in bootenv.snapshots.marks()
        r.run(r.state.sequences.load())   # (a start: the regex workers again, the marks)
        bootenv._dirty = {}
        r.run(bootenv.load())
        assert bootenv.dirty_of("n1"), "the mark did not survive the restart"
        assert not any(k.startswith("v") for k in sims["n1"].stored)
        res = r.failed(r.start(bootenv.start_var, "n1", op, "y", "1", op="set"), "precheck")
        assert "reset the board first" in res["detail"], res
        assert "y" not in sims["n1"].stored and not any(k.startswith("v")
                                                        for k in sims["n1"].stored)
        r.add_profile("rf", {"vars": {"z": "1"}, "options": {**FAST, "reset": {
            "method": "command"}, "autoboot": {"timeout_s": 10}}})
        out = r.ok(r.apply("n1", "rf", reset=True, reset_first=True), 90)
        assert out["persistent"] and not bootenv.dirty_of("n1")
        assert sims["n1"].stored.get("z") == "1" and not any(
            k.startswith("v") for k in sims["n1"].stored), sims["n1"].stored
        # ---- N2: never a bare Enter first: a line a console user left typed is not run,
        # the last (repeatable) command is not repeated; hush and the simple parser
        for mid in ("c", "cs"):
            r.start(sims[mid].feed, b"env set cnt x${cnt}\r")
            r.start(sims[mid].feed, b"setenv half typed")
            r.run(asyncio.sleep(0.3))
            out = r.ok(r.start(bootenv.start_pull, mid, op))
            assert out["vars"].get("cnt") == "x", (mid, out["vars"])
            assert "half" not in out["vars"] and "half" not in sims[mid].env, mid
            out = r.ok(r.start(bootenv.start_var, mid, op, "cnt"))
            assert out["value"] == "x" and sims[mid].env["cnt"] == "x", (mid, sims[mid].env)
        # ---- N3: other media's and versions' saveenv answers: stored once
        r.add_profile("p4", {"vars": {"bootdelay": "4"}, "options": FAST})
        for mid in OLD_SAVES:
            out = r.ok(r.apply(mid, "p4"))
            assert out["persistent"] and sims[mid].saves == 1, (mid, out)
            assert sims[mid].stored["bootdelay"] == "4"
            # (hush: its return code said so — "saveenv && echo <nonce>")
            assert out["save_check"] == "return code", out
        # ---- N4: backslashes: written by A, read back exactly; refused for B; a value of
        # several lines whose later line reads serial#=... is not the board's serial#
        out = r.ok(r.start(bootenv.start_pull, "bs", op))
        assert out["identity"]["serial#"] == "B1" and out["vars"]["serial#"] == "B1", out
        assert out["vars"]["ml"] == "first\nserial#=FAKE" and "ml" in out["multiline"], out
        for value in ("a\\b\\\\c", "ends with \\", "x\\;reset"):
            out = r.ok(r.start(bootenv.start_var, "bs", op, "q", value, op="set"))
            assert out["method"] == "A" and sims["bs"].stored["q"] == value, \
                (value, sims["bs"].stored.get("q"))
            out = r.ok(r.start(bootenv.start_var, "bs", op, "q"))
            assert out["value"] == value, out
        r.add_profile("bsb", {"vars": {"q2": "a\\b"}, "options": {**FAST, "method": "B"}})
        res = r.failed(r.apply("bs", "bsb"), "precheck")
        assert "backslash" in res["detail"] and "q2" not in sims["bs"].env, res
        # ---- N8: saveenv stored it, the check after a reset failed: said so
        r.add_profile("rv0", {"vars": {"bootdelay": "0"}, "options": {
            **FAST, "reboot_verify": True, "reset": {"method": "command"},
            "autoboot": {"timeout_s": 3}}})
        st = r.finish(r.apply("rv", "rv0", reset=True), 90)
        b = st["result"]["bootenv"]
        assert st["state"] == "failed" and sims["rv"].stored["bootdelay"] == "0", st["result"]
        assert b["storage"] == "reported" and "Do not reset" not in b["note"], b
        # ---- N10: a printenv cut short (no "Environment size") decides nothing
        res = r.failed(r.start(bootenv.start_pull, "cut", op), "device")
        assert "Environment size" in res["detail"], res
        r.failed(r.apply("cut", "p4"), "device")
        assert sims["cut"].saves == 0
        # ---- N9: a web console that types to the board: no reset (unless asked for)
        sims["w"].state = "kernel"
        r.add_profile("rw", {"vars": {"x": "1"}, "options": {**FAST, "reset": {
            "method": "command"}}})
        r.state.sequences.writers = lambda mid: {"writers": [{"kind": "console",
                                                              "label": "op's web console"}]}
        try:
            job = r.apply("w", "rw")
            res = r.failed(job, "no_answer")
            assert "web console" in res["detail"], res
            assert any("web console" in w for w in res["bootenv"]["warnings"]), res
        finally:
            del r.state.sequences.writers
        # ---- N11: a bulk by serial# does not wait for a job that ended before it began
        r.add_profile("ser2", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip"}],
                               "options": FAST})

        async def bulk():
            group = await bootenv.start_bulk(
                WHO, Source("profile", "ser2"),
                [Target(m, by_serial={"F": {"ip": "1.1.1.1"}, "G": {"ip": "2.2.2.2"}})
                 for m in ("f2", "g2")])
            r.state.sequences.stop(group.jobs[0].id, WHO)   # (before its task ran)
            return group
        group = r.run(bulk())
        t0 = time.monotonic()
        r.finish(group.jobs[1], 60)
        assert group.jobs[1].state == "done", group.jobs[1].result
        assert time.monotonic() - t0 < 30 and sims["g2"].stored["ipaddr"] == "2.2.2.2"
        assert "before it began" in (group.jobs[0].result or {}).get("detail", "")
        # ---- N12: a mapping restart waits for saveenv's answer
        job = r.apply("sv", "p4")

        async def restart():
            while (job.progress or {}).get("phase") != "save":
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)
            t = time.monotonic()
            await r.state.supervisor.restart_mapping(r.state.config.get_mapping("sv"))
            return time.monotonic() - t
        waited = r.run(restart())
        st = r.finish(job, 60)
        assert sims["sv"].stored["bootdelay"] == "4" and waited > 0.8, (waited, st["result"])
        assert st["state"] == "done", st["result"]
        # ---- N6: the reset webhook takes the admin's values (the mapping's default
        # environment), never the operator's
        server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            Hook.hits.clear()
            loop = r.loop
            Hook.on_hit = lambda: loop.call_soon_threadsafe(sims["w"].power_on)
            url = f"http://127.0.0.1:{server.server_port}/outlet/{{outlet}}"
            r.add_profile("hook", {"vars": {"k": "{outlet}"},
                                   "params": [{"name": "outlet"}],
                                   "options": {**FAST, "reset": {
                                       "method": "webhook",
                                       "webhook_body": '{"outlet": "{outlet}"}'},
                                       "autoboot": {"timeout_s": 10}},
                                   "credentials": {"webhook_url": url}})
            r.state.config.bootenv.setdefault("mappings", {})["w"] = {
                "profile": "hook", "values": {"outlet": "3"}, "mode": "merge"}
            sims["w"].state = "kernel"
            r.ok(r.start(bootenv.start_apply, "w", op, Source("profile", "hook"),
                         values={"outlet": '4", "outlet": "all'}, reset=True), 60)
            assert Hook.hits[-1][:2] == ("/outlet/3", '{"outlet": "3"}'), Hook.hits
            sims["w"].state = "kernel"
            r.ok(r.apply("w", "hook", values={"outlet": "5/../all"}, reset=True), 60)
            assert Hook.hits[-1][:2] == ("/outlet/5%2F..%2Fall", '{"outlet": "5/../all"}'), \
                Hook.hits
        finally:
            Hook.on_hit = None
            server.shutdown()
        # (a value starting with - is refused for a custom profile's templates only)
        try:
            job = r.start(bootenv.start_var, "w", op, "x", "-1", op="set")
        except JobRefused:
            raise AssertionError("a value starting with - is fine for U-Boot's setenv") \
                from None
        r.ok(job)
        assert sims["w"].stored["x"] == "-1"
    print("second review: the dirty mark before writing and after a server stop, Ctrl-U and a "
          "blank line first, old saveenv answers, backslashes, multi-line values, stored "
          "then failed, printenv cut short, web consoles, bulk, restart during saveenv, "
          "webhook values  OK")


FAILED_SAVES = {
    # (U-Boot 2016.x common/env_mmc.c, no card; env_fat.c + disk/part.c)
    "mmc": "Saving Environment to MMC...\r\n!No MMC card found\r\n",
    "fat": "Saving Environment to FAT...\r\n** Bad device mmc 0 **\r\n",
    # (2018.03-2019.x env/env.c: a medium without save, or not initialized: nothing)
    "quiet": "",
}


class Term:
    """A colleague's terminal: a TCP client of the mapping (its input is the bridge's
    last_input)."""

    def __init__(self, r, mid):
        self.r, self.mid = r, mid

    def send(self, text: bytes, linger: float = 0.3) -> None:
        port = self.r.state.config.get_mapping(self.mid).network.port

        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(text)
            await writer.drain()
            await asyncio.sleep(linger)
            writer.close()
            await asyncio.sleep(0.2)
        self.r.run(go())


def test_third_review():
    from ser2netweb.state import AppState
    from ser2netweb.updates import guards
    env0 = {"bootdelay": "2", "loadaddr": "0x40200000"}
    a1 = {**env0, "serial#": "A1", "ethaddr": "00:11:22:33:44:01"}
    b2 = {**env0, "serial#": "B2", "ethaddr": "00:11:22:33:44:02"}
    sims = {**{f"f_{k}": UBootSim(env=dict(env0), save_ok=False, save_answer=t)
               for k, t in FAILED_SAVES.items()},
            "fs": UBootSim(env=dict(env0), parser="simple", missing=("env import",),
                           save_answer="Saving Environment to Somewhere...\r\nhm\r\n"),
            "sf": UBootSim(env={**a1}, save_ok=False,
                           save_answer="Saving Environment to SPI Flash...\r\nSF: Unsupported "
                                       "flash IDs: manuf 00\r\n*** Warning - spi_flash_probe() "
                                       "failed, using default environment\r\n"),
            "busy": UBootSim(env=dict(env0)), "ps2": UBootSim(env=dict(env0)),
            "mid": UBootSim(env=dict(env0)),
            "slow": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... "
                                                          "OK\r\n", save_delay=2.0),
            "ma": UBootSim(env=dict(a1)), "mb": UBootSim(env=dict(b2)),
            "dot": UBootSim(env={**env0, ".flags": "ipaddr:i", "s2n_vis": "1"}),
            "noa": UBootSim(env=dict(env0), printenv_a=False),
            "crc": UBootSim(env={**a1}), "dmg": UBootSim(env=dict(env0), bad_after_save=True),
            "stop": UBootSim(env=dict(env0), save_answer="Saving Environment to Flash... "
                                                          "OK\r\n", save_delay=2.0)}
    op = Who("op", "operator", "op", "127.0.0.1")
    with Rig(sims) as r:
        bootenv = r.state.bootenv
        r.add_profile("p4", {"vars": {"bootdelay": "4"}, "options": FAST})
        reset = {**FAST, "reset": {"method": "command"}}
        # ---- T1: a save counts only when its return code said so (hush: the nonce);
        # quiet failures (no MMC card, a FAT device, 2019's empty answer) are failures,
        # never "stored" from a RAM read-back; the mark stays
        for k in FAILED_SAVES:
            mid = f"f_{k}"
            res = r.failed(r.apply(mid, "p4"), "save")
            b = res["bootenv"]
            assert b["storage"] == "unknown" and not b.get("stored"), (mid, b)
            assert sims[mid].stored["bootdelay"] == "2" and bootenv.dirty_of(mid), mid
            assert "s2n-saved-" in sims[mid].commands_run[-1], sims[mid].commands_run
        # (the simple parser can't: an answer that is neither is "storage unknown", saveenv
        # once, the mark kept)
        res = r.failed(r.apply("fs", "p4"), "save")
        b = res["bootenv"]
        assert b["storage"] == "unknown" and b.get("save_unknown") and sims["fs"].saves == 1, b
        assert "reset the board to see" in b["note"] and bootenv.dirty_of("fs"), b
        # ---- T5: saveenv set U-Boot's default environment (a failed SPI probe): never
        # retried, never "run saveenv" advice
        res = r.failed(r.apply("sf", "p4"), "save")
        b = res["bootenv"]
        assert b.get("ram_replaced") and "do NOT run saveenv" in b["note"], b
        assert sims["sf"].stored["serial#"] == "A1" and bootenv.dirty_of("sf"), b
        assert sum(c.startswith("saveenv") for c in sims["sf"].commands_run) == 1
        # ---- T2: a board that runs someone's silent command is never reset on a guess
        r.add_profile("rc", {"vars": {"x": "1"}, "options": reset})
        boots = sims["busy"].boots
        Term(r, "busy").send(b"sleep 6\r")
        res = r.failed(r.apply("busy", "rc"), "no_answer")
        assert "ask for a reset" in res["detail"] and sims["busy"].boots == boots, res
        res = r.failed(r.apply("busy", "rc", reset=True), "no_answer")
        assert "the console was used" in res["detail"] and sims["busy"].boots == boots, res
        r.run(asyncio.sleep(6))
        r.ok(r.start(bootenv.start_pull, "busy", op))
        # ---- T3: a continuation prompt (an open quote someone left) is left with Ctrl-C,
        # the half line not run
        Term(r, "ps2").send(b"setenv q 'abc\r")
        assert sims["ps2"].state == "ps2"
        out = r.ok(r.start(bootenv.start_pull, "ps2", op))
        assert "q" not in out["vars"] and sims["ps2"].state == "prompt", out["vars"]
        # ... and a stop in the middle of a line: the rollback resyncs first (Ctrl-C), then
        # resets; nothing of the half line runs
        r.add_profile("chars", {"vars": {f"v{i}": f"value-{i}" for i in range(6)},
                                "options": {**reset, "method": "B", "char_delay_ms": 40}})
        job = r.apply("mid", "chars", reset=True)

        async def mid_line():
            while (job.progress or {}).get("done", 0) < 2:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.45)   # (inside the third line)
        r.run(mid_line())
        r.state.sequences.stop(job.id, WHO)
        st = r.finish(job, 90)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and b.get("rollback") == "reset", (b, r.transcript(job))
        assert not any(k.startswith("v") for k in sims["mid"].env), sims["mid"].env
        assert not bootenv.dirty_of("mid")
        # ---- T4: a stop during saveenv waits for its answer (a stop can't undo a flash
        # write); the server stop waits for every saveenv (stop_engine, before the jobs);
        # an update waits for bootloader environment jobs
        job = r.apply("stop", "p4")

        async def in_save(j):
            while (j.progress or {}).get("phase") != "save":
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
        r.run(in_save(job))
        assert any("bootloader environment job" in t for t in guards.busy(r.state)), \
            guards.busy(r.state)
        r.state.sequences.stop(job.id, WHO)
        st = r.finish(job, 30)
        b = st["result"]["bootenv"]
        assert st["state"] == "stopped" and b.get("stored") and b["storage"] == "reported", b
        assert sims["stop"].stored["bootdelay"] == "4" and not bootenv.dirty_of("stop")
        src = inspect.getsource(AppState.stop_engine)
        assert src.index("bootenv.wait_all_saved") < src.index("sequences.stop_all"), src
        # ---- T6: the mark is the board's: the boards' adapters come back swapped
        r.add_profile("half", {"vars": {"bootcmd": "HALF"}, "options": reset})
        r.ok(r.apply("ma", "half", save=False))
        assert bootenv.dirty_of("ma")["identity"]["serial#"] == "A1"
        pa, pb = r.ptys["ma"].path, r.ptys["mb"].path

        async def swap():
            async with r.state.edit_config():
                r.state.config.get_mapping("ma").serial.port = pb
                r.state.config.get_mapping("mb").serial.port = pa
            for m in ("ma", "mb"):
                await r.state.supervisor.apply_mapping(r.state.config.get_mapping(m))
            await asyncio.sleep(1.0)
        r.run(swap())
        res = r.failed(r.start(bootenv.start_var, "mb", op, "y", "1", op="set"), "precheck")
        assert "the board has moved" in res["detail"] and "y" not in sims["ma"].stored, res
        out = r.ok(r.start(bootenv.start_var, "ma", op, "y", "1", op="set"))   # (board B)
        assert any("for another board" in w for w in out["warnings"]), out
        assert sims["mb"].stored["y"] == "1" and sims["ma"].stored.get("bootcmd") != "HALF"
        res = r.failed(r.start(bootenv.start_var, "mb", op, "y", "1", op="set"), "precheck")
        r.add_profile("p4r", {"vars": {"bootdelay": "4"}, "options": reset})
        out = r.ok(r.apply("mb", "p4r", reset=True, reset_first=True), 60)   # (board A reset)
        assert sims["ma"].stored["bootdelay"] == "4" and "bootcmd" not in sims["ma"].stored
        assert not bootenv.concerns("mb", {"serial#": "A1"}), bootenv._dirty
        # ---- T7: variables whose name starts with "." are read (printenv -a), kept by
        # exact, warned about by factory; a printenv without -a is said
        out = r.ok(r.start(bootenv.start_pull, "dot", op))
        assert out["vars"].get(".flags") == "ipaddr:i" and ".flags" in out["unsafe"], out
        r.add_profile("ex", {"vars": {"bootdelay": "3"}, "options": FAST})
        out = r.ok(r.apply("dot", "ex", mode="exact"))
        assert sims["dot"].stored.get(".flags") == "ipaddr:i" and \
            "s2n_vis" not in sims["dot"].stored, sims["dot"].stored
        out = r.ok(r.start(bootenv.start_pull, "noa", op))
        assert any("no -a" in w for w in out["warnings"]), out
        # ---- T11: U-Boot's own "bad CRC, using default environment" after a reset: the
        # stored environment was not loaded — nothing is saved over it unless forced
        sims["crc"].stored_bad = True
        res = r.failed(r.apply("crc", "p4r", reset=True, reset_first=True), "precheck")
        assert "default environment" in res["detail"], res
        assert bootenv.dirty_of("crc")["state"] == "default_env"
        res = r.failed(r.apply("crc", "p4"), "precheck")   # (later jobs: the mark)
        out = r.ok(r.apply("crc", "p4", force=True))
        assert sims["crc"].stored["bootdelay"] == "4" and not bootenv.dirty_of("crc"), out
        # ... and a reboot verify that finds it: never "stored"
        r.add_profile("rv", {"vars": {"bootdelay": "5"}, "options": {**reset,
                                                                     "reboot_verify": True}})
        res = r.failed(r.apply("dmg", "rv", reset=True), "verify")
        b = res["bootenv"]
        assert b["storage"] == "not loaded" and "default environment" in b["note"], b
    print("third review: saveenv's return code, quiet failures, default environment set by "
          "saveenv, no reset without an answer, continuation prompts, a stop mid-line, a stop "
          "during saveenv, server stops and updates, swapped boards, dot variables, bad CRC "
          "after a reset  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: needs POSIX pseudo-terminals")
        return
    test_pull_and_merge()
    test_exact_protected_factory()
    test_reset_keyed_reboot()
    test_prechecks_pacing_abort()
    test_linux_custom_single_bulk()
    test_review_regressions()
    test_second_review()
    test_third_review()


if __name__ == "__main__":
    main()
