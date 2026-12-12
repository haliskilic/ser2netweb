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
    refused); a bulk run by serial# (a board without a row stops at its identity).

Run: python3 tests/test_bootenv_sim.py
"""
from __future__ import annotations

import asyncio
import http.server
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
        assert "setenv bootcmd 'run a; bootm ${loadaddr}'" in sims["d"].commands_run
        assert "setenv serverip" in sims["d"].commands_run or "serverip" not in sims["d"].env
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
        assert "setenv -f ethaddr '66:55:44:33:22:11'" in sims["b"].commands_run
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
        # not forced: env default -a keeps the write-once ones, board_id written back
        sims["c"].stored.update(extra="2", board_id="8")
        sims["c"].env = dict(sims["c"].stored)
        out = r.ok(r.apply("c", "fac", mode="factory"))
        assert "env default -a" in sims["c"].commands_run and sims["c"].stored["board_id"] == "8"
        assert "extra" not in sims["c"].stored
    print("exact (A, B), write-once kept / forced, factory with the protected written back  OK")


class Hook(http.server.BaseHTTPRequestHandler):
    hits: list[tuple[str, str, str]] = []
    on_hit = None

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        Hook.hits.append((self.path, body, self.headers.get("X-Key", "")))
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
                            "reset": {"method": "webhook", "webhook_body": '{"o": {outlet}}'},
                            "reboot_verify": True},
                "credentials": {"stop_string": "sTop", "webhook_url": url,
                                "webhook_header": "X-Key: k1"}})
            job = r.apply("a", "keyed", values={"outlet": "3"})
            out = r.ok(job, 90)
            assert Hook.hits[0] == ("/outlet/3", '{"o": 3}', "k1"), Hook.hits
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
            res = r.failed(r.apply("b", "plain"), "prompt")
            assert "no prompt came" in res["detail"]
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
        assert sims["c"].stored == before and "v1" in sims["c"].env, sims["c"].env
        assert "nothing was stored" in st["result"]["bootenv"]["note"]
        r.start(sims["c"].power_on)   # the board reverts at its next reset
        assert "v1" not in sims["c"].env
    print("overflow and identity stop first, character loss and pacing, stopped before "
          "saveenv: nothing stored  OK")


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


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("skipped: needs POSIX pseudo-terminals")
        return
    test_pull_and_merge()
    test_exact_protected_factory()
    test_reset_keyed_reboot()
    test_prechecks_pacing_abort()
    test_linux_custom_single_bulk()


if __name__ == "__main__":
    main()
