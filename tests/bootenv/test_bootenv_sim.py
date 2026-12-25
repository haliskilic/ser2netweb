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
  (the second and third reviews' groups: tests/bootenv/test_bootenv_sim2.py)
Each mapping is a U-Boot board with short timeouts (3.8.0: a mapping's board settings —
reset, autoboot stop, prompt, pacing, Linux login, secrets, templates — are set on it,
Rig.board; the profiles hold what is written and its profile-only options).

Run: python3 tests/bootenv/test_bootenv_sim.py
"""
from __future__ import annotations

import asyncio
import http.server
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._bootenv_boards import boards, set_board
from tests._uboot_sim import PtySim, UBootSim

from ser2netweb.bootenv import profile as prof
from ser2netweb.bootenv.service import Source, Target, parse_rows_csv
from ser2netweb.sequences.jobs import Who
from ser2netweb.sequences.model import SequenceError

WHO = Who("tester", "admin", "tester", "127.0.0.1")
FAST = {"timeout_s": 5, "autoboot": {"timeout_s": 10}}


def free_port():
    # (never a port handed out before in this process: two mappings given the same free
    # port clash when the second binds — _server.free_port says why)
    from tests._server import free_port as given_once
    return given_once()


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
               "bootenv": {"profiles": profiles or {},
                           "boards": boards(self.ptys, options=FAST)}}
        self.app = App(cfg)
        self.app.loop.close()
        self.app.loop = self.loop
        self.state = self.app.state

    def __enter__(self):
        self.run(self.state.sequences.load())   # (as at a start: the regex workers may run)
        self.run(self.state.supervisor.start_all(self.state.config))
        # (a loaded CI runner opens many PTYs slowly: 60 s, and which did not open)
        end = time.monotonic() + 60
        while closed := [m for m in self.sims
                         if self.state.supervisor.get_runner(m) is None
                         or self.state.supervisor.get_runner(m).serial_instance is None]:
            assert time.monotonic() < end, f"the PTY ports of {closed} did not open"
            self.run(asyncio.sleep(0.05))
        return self

    def __exit__(self, *exc):
        self.run(self.state.sequences.stop_all())
        # the mappings before their PTYs: one whose PTY went away would try its /dev/pts/N
        # again, which the next PTY made on the machine gets (another test's, run_all -j)
        self.run(self.state.supervisor.stop_all())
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

    def board(self, mid, kind="uboot", options=None, **kw):
        """The mapping's board settings (FAST and `options` on top), as an admin sets them."""
        return set_board(self.state, mid, kind, options={**FAST, **(options or {})}, **kw)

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
        "params": [{"name": "ip", "kind": "ipv4"}]}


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
        r.add_profile("spaces", {"vars": {"x": "a  b"}})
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
                                         "ethaddr": "66:55:44:33:22:11"}})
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
                              "options": {"protected": ["ethaddr", "eth*addr",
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
    sims = {"a": UBootSim(keyed="sTop", bootdelay=8), "b": UBootSim(bootdelay=1)}
    server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with Rig(sims) as r:
            loop = r.loop
            Hook.on_hit = lambda: loop.call_soon_threadsafe(sims["a"].power_on)
            sims["a"].state = "kernel"   # (booted past its bootloader: no prompt)
            url = f"http://127.0.0.1:{server.server_port}/outlet/{{outlet}}"
            r.add_profile("keyed", {
                "vars": {"bootdelay": "8", "k": "{outlet}"},   # (a slow machine stops it too)
                "params": [{"name": "outlet", "kind": "integer"}],
                "options": {"reboot_verify": True}})
            # (the board's settings: the keyed stop and the webhook reset, whose parameter
            # is the mapping's default environment's value)
            r.board("a", options={"autoboot": {"regex": "enter the password", "key": "text",
                                               "timeout_s": 10},
                                  "reset": {"method": "webhook",
                                            "webhook_body": '{"o": "{outlet}"}'}},
                    credentials={"stop_string": "sTop", "webhook_url": url,
                                 "webhook_header": "X-Key: k1"})
            r.state.config.bootenv["mappings"]["a"] = dict(
                profile="keyed", values={"outlet": "3"}, mode="merge")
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
            # (no reset by default: a reboot verify without one is not made, nothing typed)
            r.add_profile("plain", {"vars": {"bootdelay": "1", "x": "y"},
                                    "options": {"reboot_verify": True}})
            assert prof.parse_profile({"vars": {}})[0]["options"]["reset"]["method"] == "none"
            out = r.ok(r.apply("b", "plain"), 60)
            assert "reboot" not in out and "reset" not in sims["b"].commands_run, out
            assert any("no reset" in w for w in out["warnings"]), out
            # (a profile's own reset is no longer used: the board's is)
            r.add_profile("plainr", {"vars": {"bootdelay": "1", "x": "z"},
                                     "options": {**FAST, "reboot_verify": True,
                                                 "reset": {"method": "command"}}})
            out = r.ok(r.apply("b", "plainr"), 60)
            assert "reboot" not in out and "reset" not in sims["b"].commands_run, out
            r.board("b", options={"reset": {"method": "command"}})
            out = r.ok(r.apply("b", "plainr"), 60)
            assert out["reboot"]["ok"] and "reset" in sims["b"].commands_run
            sims["b"].state = "kernel"
            r.board("b")
            res = r.failed(r.apply("b", "plain", reset=True), "no_answer")
            assert "the mapping's bootloader settings have no reset" in res["detail"], res
            # a webhook's redirect is not followed (its secret header would go along)
            r.add_profile("redir", {"vars": {"x": "1"}})
            r.board("b", options={"reset": {"method": "webhook"}},
                    credentials={"webhook_url": f"http://127.0.0.1:{server.server_port}"
                                                "/redirect", "webhook_header": "X-Key: k2"})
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
        r.add_profile("big", {"vars": {"big": "x" * 700}})
        n = len(sims["a"].commands_run)
        res = r.failed(r.apply("a", "big"), "precheck")
        assert "would take" in res["detail"] and res["bootenv"]["backup"]
        ran = sims["a"].commands_run[n:]
        assert not any(c.startswith(("setenv", "env import", "loady", "saveenv")) for c in ran)
        r.add_profile("small", {"vars": {"x": "1"}})
        res = r.failed(r.apply("a", "small", expect={"serial#": "B2"}), "identity")
        assert "another board" in res["detail"] and "x" not in sims["a"].env
        # ---- characters lost without pacing; none with it
        res = r.failed(r.apply("b", "small"), "echo")
        assert sims["b"].lost > 0 and "x" not in sims["b"].stored
        sims["b"].lost = 0
        r.add_profile("paced", {"vars": {"x": "1", "y": "two words"}})
        r.board("b", options={"char_delay_ms": 4})
        r.ok(r.apply("b", "paced"), 90)
        assert sims["b"].stored["y"] == "two words" and sims["b"].lost == 0
        # ---- stopped before saveenv: the stored environment is untouched
        r.add_profile("slow", {"vars": {f"v{i}": str(i) for i in range(30)}})
        r.board("c", options={"line_delay_ms": 150})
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
        r.add_profile("lx", {"vars": {"bootdelay": "3", "bootargs": "console=ttyS0 quiet"}})
        r.board("a", credentials={"login_password": "secret"})
        job = r.apply("a", "lx")
        out = r.ok(job)
        assert out["method"] == "C" and out["persistent"], out
        assert sims["a"].stored["bootargs"] == "console=ttyS0 quiet"
        assert not sims["a"].files and "secret" not in r.transcript(job)
        # ---- custom profile
        # (a custom profile runs on a board of another bootloader: its templates are the
        # board's; on the U-Boot board it is refused)
        r.add_profile("cu", {"type": "custom", "vars": {"x": "a b", "y": ""}})
        try:
            r.apply("b", "cu")
            raise AssertionError("a custom profile ran on a U-Boot board")
        except SequenceError as e:
            assert e.path == "profile" and "use a profile of its type" in str(e), e
        r.board("b", "custom", options={"prompt": "=> "},
                custom={"set": "setenv {name} {value}", "delete": "setenv {name}",
                        "save": "saveenv", "read": "printenv", "quote": "single",
                        "errors": ["Unknown command"]})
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
        r.add_profile("ser", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip", "kind": "ipv4"}]})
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
        # the bulk's status (and apply-bulk's answer) has the boards' results whole; only
        # the job list, which pages poll, goes without the environments
        parts = {"plan", "probe", "diff"}
        row = next(j for j in group.status()["jobs"] if j["mapping"] == "c")
        assert parts <= set(row["result"]["bootenv"]), sorted(row["result"]["bootenv"])
        assert "steps" not in row["result"], sorted(row["result"])
        listed = next(j for j in r.state.sequences.listing("c") if j["id"] == row["id"])
        assert not parts & set(listed["result"]["bootenv"]), sorted(listed["result"]["bootenv"])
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
        r.add_profile("bq", {"vars": {"q": "new", "z": "1"}, "options": {"method": "B"}})
        r.board("b", options={"line_delay_ms": 300, "reset": {"method": "command"}})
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
        r.add_profile("bz", {"vars": {"z": "2"}})
        r.board("b", options={"reset": {"method": "command"}})
        res = r.failed(r.apply("b", "bz", reset=False), "precheck")
        assert "earlier job left" in res["detail"] and sims["b"].saves == 0
        out = r.ok(r.apply("b", "bz", reset_first=True))
        assert not bootenv.dirty_of("b") and sims["b"].stored["z"] == "2"
        assert sims["b"].stored["q"] == "it's", sims["b"].stored   # (the half write is gone)
        # ... and a failure with a reset in the board settings is rolled back by a reset
        r.add_profile("bslow", {"vars": {f"v{i}": "x" for i in range(10)},
                                "options": {"method": "B"}})
        r.board("b", options={"line_delay_ms": 300, "reset": {"method": "command"},
                              "autoboot": {"timeout_s": 10}})
        boots = sims["b"].boots
        job = r.apply("b", "bslow", reset=True)
        r.run(stop_after_first_line())
        st = r.finish(job, 90)
        assert st["result"]["bootenv"]["rollback"] == "reset", st["result"]["bootenv"]
        assert sims["b"].boots > boots and "v0" not in sims["b"].env
        # ---- H2: saveenv erased and failed: tried again (the RAM copy is right)
        r.add_profile("c1", {"vars": {"c": "1"}})
        out = r.ok(r.apply("c", "c1"))
        assert sims["c"].stored.get("c") == "1" and \
            any("failed once" in w for w in out["warnings"]), out
        sims["c"].save_fails = 2
        r.add_profile("c2", {"vars": {"c": "2"}})
        res = r.failed(r.apply("c", "c2"), "save")
        b = res["bootenv"]
        assert b["storage"] == "unknown" and "Do not reset" in b["note"], b
        assert "nothing was stored" not in b["note"] and sims["c"].stored == {}
        # ---- H4: fw_printenv's default environment is not written over
        sims["d"].state = "login"
        r.add_profile("lx", {"vars": {"ipaddr": "10.0.0.9"}})
        r.board("d", credentials={"login_password": "secret"})
        res = r.failed(r.apply("d", "lx"), "precheck")
        assert "default environment" in res["detail"] and sims["d"].stored == \
            {"bootcmd": "run mmcboot"}
        assert sims["d"].state == "login"   # (M4: logged out after the job)
        out = r.ok(r.apply("d", "lx", force=True))
        assert any("base64 -d" in c for c in sims["d"].commands_run)
        assert sims["d"].state == "login" and sims["d"].stored["ipaddr"] == "10.0.0.9"
        # ---- H5: factory writes back a protected value a line can't carry (by import)
        r.add_profile("fac", {"vars": {"bootdelay": "4"},
                              "options": {"protected": ["ethaddr", "serial#", "keep"]}})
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
        r.add_profile("ser", {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip"}]})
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
        r.add_profile("rg", {"vars": {"x": "1"}})
        r.board("g", options={"reset": {"method": "command"}})
        res = r.failed(r.apply("g", "rg"), "no_answer")
        assert "someone else uses the board" in res["detail"], res
        res = r.failed(r.apply("g", "rg", reset=True), "no_answer")   # (asked: not either)
        assert "someone else uses the board" in res["detail"], res
        writer.close()
        _json.dumps(res)
    print("review regressions: names, rollback and dirty, saveenv retry and unknown storage, "
          "bad CRC, factory write-back, control characters, logout, busy board, clients, "
          "duplicate serial#  OK")


def main():
    if not hasattr(os, "openpty") or sys.platform == "win32":
        print("SKIP: needs POSIX pseudo-terminals")
        return
    test_pull_and_merge()
    test_exact_protected_factory()
    test_reset_keyed_reboot()
    test_prechecks_pacing_abort()
    test_linux_custom_single_bulk()
    test_review_regressions()
    print("\nPASS: bootloader environment jobs on a simulated U-Boot")


if __name__ == "__main__":
    main()
