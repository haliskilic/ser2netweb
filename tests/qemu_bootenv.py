"""A real U-Boot (QEMU's virt machine, Debian's u-boot-qemu builds) whose serial console is a
ser2netweb mapping: the bootloader environment read, written with method A (loady + crc32
+ env import) and B (setenv lines), checked after a reset; the board's identity first-set
and a protected value no setenv line can carry (written by import); names a command line
would read refused before any job; a factory reset (real U-Boot's env default -a clears
ethaddr and serial# too) with every protected variable written back; a write stopped
half-way rolled back by a reset; the second review's cases: a colleague's repeatable
command and a line left typed at the console are neither repeated nor run by the jobs'
first keys (Ctrl-U and a blank line), values with backslashes written by A and read back
exactly (also after a power cycle) and refused for B, a server stop during a write's
rollback leaves the mapping marked (no saveenv after the "restart" until a reset), and a
value of several lines whose later line reads serial#=... is not the board's serial#; the
third review's: every save counted by its return code (saveenv && echo <nonce>), a board
that runs a colleague's silent command is not reset (asked or not, within a minute of the
colleague's input), a continuation prompt someone left is left with Ctrl-C, a stop in the
middle of a line is rolled back by a reset after a resync, a hidden ".name" variable is
read (printenv -a) and kept by an exact apply, and after the environment's flash sector
is erased a reset that shows "bad CRC, using default environment" stops a saving job; the
final check's: a stop while the saveenv line is being typed clears the line and rolls back
(saveenv never ran, nothing waits for it, a colleague's next command runs as typed), and a
saveenv that really fails (the flash attached read-only) leaves the board marked — every
later job says "do not reset", a reset first is refused until acknowledged, and nothing of
it was stored; an exact apply; and everything read again after a power cycle (QEMU started
anew on the same flash image, where U-Boot keeps its environment).

    python tests/qemu_bootenv.py --uboot /path/qemu_arm/u-boot.bin --arch arm \\
        --label 2023.01 --out out/

Needs qemu-system-arm / qemu-system-aarch64 (the CI job installs them; not run by
run_all.py). The REST calls go through the in-process app (tests/_asgi.py) with a token of
the scope bootenv-apply; the mapping's serial port is QEMU's PTY. Its board settings (the
reset by command, the timeouts; 3.8.0: the mapping's, not a profile's) are BOARD; a job
that needs pacing or no reset gets them for its run (Run.board, an admin's PUT). Writes a JSON summary
and every job's transcript to --out; exits 1 when a step fails.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._asgi import App

from ser2netweb.web.auth import hash_password, hash_token

TOKEN = "s2n_qemubootenv"
ADMIN = "s2n_qemuadmin"
FLASH_BYTES = 64 * 1024 * 1024
PROTECTED = ["ethaddr", "eth*addr", "serial#", "s2n_keep", "a_keep"]
# the mapping's board settings, and the profiles' own options (how an apply writes)
BOARD = {"timeout_s": 15, "reset": {"method": "command", "command": "reset"},
         "autoboot": {"timeout_s": 60}}
OPTIONS = {"reboot_verify": True}


class Qemu:
    def __init__(self, uboot: str, arch: str, flash: str, log: str) -> None:
        self.uboot, self.arch, self.flash, self.log = uboot, arch, flash, log
        self.proc: subprocess.Popen | None = None
        self.pty = ""
        self.readonly = False   # (the flash attached read-only: saveenv fails)

    def start(self) -> str:
        if not os.path.exists(self.flash):
            with open(self.flash, "wb") as fh:
                fh.truncate(FLASH_BYTES)
        base = (["qemu-system-arm", "-machine", "virt"] if self.arch == "arm" else
                ["qemu-system-aarch64", "-machine", "virt", "-cpu", "cortex-a57"])
        cmd = base + ["-m", "512", "-nographic", "-monitor", "none", "-nic", "none",
                      "-serial", "pty", "-bios", self.uboot,
                      "-drive", f"if=pflash,format=raw,index=1,file={self.flash}"
                      + (",readonly=on" if self.readonly else "")]
        seen = os.path.getsize(self.log) if os.path.exists(self.log) else 0
        logf = open(self.log, "a", encoding="utf-8")   # (a file, never an unread pipe)
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=logf,
                                     stderr=subprocess.STDOUT)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            with open(self.log, encoding="utf-8", errors="replace") as fh:
                fh.seek(seen)
                found = re.findall(r"(/dev/pts/\d+)", fh.read())
            if found:
                self.pty = found[-1]
                return self.pty
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError(f"QEMU gave no PTY: {open(self.log).read()[-2000:]}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def config(pty: str) -> dict:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    profiles = {
        "a": {"vars": {"s2n_a": "A {tag}", "s2n_semi": "run x; echo $y ${loadaddr}",
                       "s2n_sp": "two  spaces", "bootdelay": "3"},
              "params": [{"name": "tag"}], "options": {**OPTIONS, "method": "A"}},
        "b": {"vars": {"s2n_b": "B ${kernel_addr_r} ok", "s2n_a": "", "s2n_keep": "kept"},
              "options": {**OPTIONS, "method": "B"}},
        "fac": {"vars": {"s2n_fac": "on top"},
                "options": {**OPTIONS, "protected": PROTECTED}},
        # (written with the board's line delay set to 300 ms)
        "slow": {"vars": {f"s2n_slow{i}": str(i) for i in range(20)},
                 "options": {**OPTIONS, "method": "B", "reboot_verify": False}},
        "exact": {"vars": {"bootdelay": "2", "s2n_exact": "only me", "bootcmd": "echo s2n"},
                  "options": {**OPTIONS, "protected": PROTECTED}},
        # (a write while the board has no reset: its rollback puts values back, slowly)
        "slowr": {"vars": {f"s2n_r{i}": str(i) for i in range(12)},
                  "options": {**OPTIONS, "method": "B", "reboot_verify": False}},
        "rf": {"vars": {"s2n_rf": "1"}, "options": {**OPTIONS, "reboot_verify": False}},
        "bsb": {"vars": {"s2n_bsb": "a\\b"}, "options": {**OPTIONS, "method": "B"}},
        "chars": {"vars": {f"s2n_c{i}": f"value-{i}" for i in range(6)},
                  "options": {**OPTIONS, "method": "B", "reboot_verify": False}},
        # (the final check's: typed slowly, no reset — its rollback puts values back)
        "slowsave": {"vars": {"s2n_st": "1"},
                     "options": {**OPTIONS, "method": "B", "reboot_verify": False}},
        "fs": {"vars": {"s2n_fs": "1"}, "options": {**OPTIONS, "reboot_verify": False}},
        "fa": {"vars": {"s2n_fa": "1"}, "options": {**OPTIONS, "reboot_verify": False}},
    }
    return {"users": [{"username": "admin", "password_hash": hash_password("qemu-pw-1"),
                       "role": "admin", "pwd_version": 1}],
            "personal_tokens": [{"id": "00000000000000e1", "name": "admin", "role": "admin",
                                 "sha256": hash_token(ADMIN), "user": "admin",
                                 "source": "local", "created": time.time(), "expires": 0}],
            "scoped_api_tokens": [{"id": "00000000000000e2", "name": "qemu",
                                   "sha256": hash_token(TOKEN), "scope": "bootenv-apply",
                                   "created": time.time(), "expires": 0}],
            "mappings": [{"id": "qemu", "name": "qemu", "serial": {"port": pty,
                                                                   "baudrate": 115200},
                          "network": {"bind_ip": "127.0.0.1", "port": port}}],
            "bootenv": {"profiles": profiles, "mappings": {
                "qemu": {"profile": "", "board": {"type": "uboot", "options": BOARD}}}}}


IDENTITY = {"ethaddr": "52:54:00:12:34:56", "serial#": "SN-0001"}


class Run:
    def __init__(self, a: App, out: str, tag: str) -> None:
        self.a, self.out, self.tag = a, out, tag
        self.steps: list[dict] = []

    async def call(self, method: str, path: str, body=None, token: str = TOKEN):
        st, h, text = await self.a._call(method, "/api/v1" + path, None,
                                         {"Authorization": f"Bearer {token}"}, "127.0.0.1",
                                         "127.0.0.1:8080", body)
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text

    async def job(self, name: str, method: str, path: str, body=None, timeout: float = 300,
                  token: str = TOKEN):
        """Start a job, wait for it, keep its transcript; its result's bootenv part."""
        t0 = time.monotonic()
        st, out = await self.call(method, path + ("&" if "?" in path else "?") + "wait=60", body,
                                  token)
        if st not in (200, 202):
            raise AssertionError(f"{name}: HTTP {st} {out}")
        jid = out["job"]
        status = out["status"]
        while status.get("state") in ("queued", "running"):
            if time.monotonic() - t0 > timeout:
                raise AssertionError(f"{name}: still running after {timeout} s")
            st, status = await self.call("GET", f"/bootenv/jobs/{jid}?wait=30")
        st, text = await self.call("GET", f"/bootenv/jobs/{jid}/transcript")
        with open(os.path.join(self.out, f"{self.tag}-{len(self.steps) + 1:02d}-{name}.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))
        res = status.get("result") or {}
        b = res.get("bootenv") or {}
        self.steps.append({"step": name, "state": status["state"], "seconds":
                           round(time.monotonic() - t0, 1), "method": b.get("method"),
                           "persistent": b.get("persistent"),
                           "reboot_ok": (b.get("reboot") or {}).get("ok"),
                           "detail": res.get("detail"), "warnings": b.get("warnings")})
        if status["state"] != "done":
            raise AssertionError(f"{name}: {status['state']}: {res.get('reason')}: "
                                 f"{res.get('detail')}")
        return b

    async def failing(self, name: str, method: str, path: str, body=None,
                      token: str = TOKEN) -> dict:
        """A job that must fail: its result (reason, detail, bootenv)."""
        t0 = time.monotonic()
        st, out = await self.call(method, path + ("&" if "?" in path else "?") + "wait=60", body,
                                  token)
        if st not in (200, 202):
            raise AssertionError(f"{name}: HTTP {st} {out}")
        status = out["status"]
        while status.get("state") in ("queued", "running"):
            assert time.monotonic() - t0 < 300, status
            st, status = await self.call("GET", f"/bootenv/jobs/{out['job']}?wait=30")
        res = status.get("result") or {}
        self.steps.append({"step": name, "state": status["state"], "seconds":
                           round(time.monotonic() - t0, 1), "method": None,
                           "detail": res.get("detail")})
        if status["state"] != "failed":
            raise AssertionError(f"{name}: {status['state']} (it should have failed)")
        return res

    async def board(self, **options) -> None:
        """The mapping's board settings: BOARD with `options` on top (an admin's PUT)."""
        st, out = await self.call("PUT", "/mappings/qemu/bootenv/board",
                                  {"type": "uboot", "options": {**BOARD, **options}},
                                  token=ADMIN)
        assert st == 200, (st, out)

    async def term(self, text: str, linger: float = 1.0) -> None:
        """A colleague's terminal: a TCP client of the mapping types `text` and leaves."""
        port = self.a.state.config.get_mapping("qemu").network.port
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(text.encode())
        await writer.drain()
        await asyncio.sleep(linger)
        writer.close()
        await asyncio.sleep(0.5)

    async def console(self, text: str, eol: str = "cr") -> None:
        """What a colleague does at the console (#207's commands: POST /console/run)."""
        st, out = await self.call("POST", "/console/run?wait=30",
                                  {"mapping": "qemu", "command": {"name": "colleague",
                                                                  "text": text, "eol": eol}},
                                  token=ADMIN)
        assert st in (200, 202), (st, out)
        await asyncio.sleep(1)

    async def stop_half_way(self, name: str, body: dict, lines: int = 3) -> dict:
        """Start an apply, stop it once it wrote `lines` setenv lines; its final status."""
        t0 = time.monotonic()
        st, out = await self.call("POST", "/mappings/qemu/bootenv/apply", body)
        assert st in (200, 202), (st, out)
        jid = out["job"]
        while True:
            st, status = await self.call("GET", f"/bootenv/jobs/{jid}")
            progress = status.get("progress") or {}
            if status.get("state") not in ("queued", "running"):
                raise AssertionError(f"{name}: ended before it was stopped: {status}")
            if progress.get("phase") == "write" and progress.get("done", 0) >= lines:
                break
            assert time.monotonic() - t0 < 120, progress
            await asyncio.sleep(0.1)
        await self.call("POST", f"/bootenv/jobs/{jid}/stop")
        while status.get("state") in ("queued", "running"):
            assert time.monotonic() - t0 < 300, status
            st, status = await self.call("GET", f"/bootenv/jobs/{jid}?wait=30")
        st, text = await self.call("GET", f"/bootenv/jobs/{jid}/transcript")
        with open(os.path.join(self.out, f"{self.tag}-{len(self.steps) + 1:02d}-{name}.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))
        b = (status.get("result") or {}).get("bootenv") or {}
        self.steps.append({"step": name, "state": status["state"], "seconds":
                           round(time.monotonic() - t0, 1), "method": b.get("method"),
                           "rollback": b.get("rollback"), "detail": b.get("note")})
        return status


async def scenario(r: Run, restart) -> None:
    b = await r.job("pull", "GET", "/mappings/qemu/bootenv")
    version = b["identity"].get("version", "")
    r.steps[-1]["version"] = version
    assert "U-Boot" in version, b["identity"]
    b = await r.job("apply-A", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "a", "values": {"tag": r.tag}})
    assert b["method"] == "A" and b["persistent"] and b["reboot"]["ok"], b
    assert b["save_check"] == "return code", b   # (saveenv && echo <nonce>)
    b = await r.job("apply-B", "POST", "/mappings/qemu/bootenv/apply", {"profile": "b"})
    assert b["method"] == "B" and b["persistent"] and b["reboot"]["ok"], b
    b = await r.job("set", "PUT", "/mappings/qemu/bootenv/s2n_one", {"value": "1 2 3"})
    assert b["persistent"], b
    b = await r.job("get", "GET", "/mappings/qemu/bootenv/s2n_one")
    assert b["value"] == "1 2 3", b
    # the board's identity (first sets; write-once from then on) and a protected value no
    # setenv line can carry (a single quote: written by import)
    for name, value in IDENTITY.items():
        await r.job(f"first-set-{name}", "PUT", f"/mappings/qemu/bootenv/vars/{name}",
                    {"value": value}, token=ADMIN)
    b = await r.job("set-quoted", "PUT", "/mappings/qemu/bootenv/vars/a_keep",
                    {"value": "it's"}, token=ADMIN)
    assert b["method"] == "A", b
    # names a command line would read never make a job (; $ a leading -)
    for name in ("x;$evil", "x;saveenv", "-f"):
        st, out = await r.call("GET", f"/mappings/qemu/bootenv/{name}")
        assert st == 400, (name, st, out)
        st, out = await r.call("PUT", f"/mappings/qemu/bootenv/vars/{name}", {"value": "ethaddr"})
        assert st == 400, (name, st, out)
    r.steps.append({"step": "names-refused", "state": "done", "seconds": 0, "method": None})
    # factory: env default -a clears everything; every protected variable is written back
    b = await r.job("factory", "POST", "/mappings/qemu/bootenv/factory", {"profile": "fac"})
    assert b["persistent"] and b["reboot"]["ok"], b
    b = await r.job("pull-after-factory", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert v.get("s2n_keep") == "kept" and v.get("s2n_fac") == "on top", v
    assert v.get("a_keep") == "it's" and all(v.get(k) == val for k, val in IDENTITY.items()), v
    assert "s2n_b" not in v and "s2n_one" not in v, v
    # a write stopped half-way: rolled back by a reset (nothing of it stored), then a set
    await r.board(line_delay_ms=300)
    status = await r.stop_half_way("stopped-B", {"profile": "slow"})
    await r.board()
    bs = status["result"]["bootenv"]
    assert status["state"] == "stopped" and bs.get("rollback") == "reset", bs
    await r.job("set-after-rollback", "PUT", "/mappings/qemu/bootenv/vars/s2n_after",
                {"value": "1"})
    b = await r.job("pull-after-rollback", "GET", "/mappings/qemu/bootenv")
    assert not any(k.startswith("s2n_slow") for k in b["vars"]), b["vars"]
    await second_review(r, restart)
    await third_review(r)
    await final_check(r, restart)
    b = await r.job("exact-A", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "exact", "mode": "exact", "method": "A"})
    assert b["persistent"] and b["reboot"]["ok"], b
    # a power cycle: QEMU anew on the same flash image
    await restart()
    b = await r.job("pull-after-power-cycle", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert v.get("s2n_exact") == "only me" and v.get("s2n_keep") == "kept", v
    assert v.get("bootcmd") == "echo s2n" and "s2n_fac" not in v, v
    assert v.get("a_keep") == "it's" and all(v.get(k) == val for k, val in IDENTITY.items()), v
    left = sorted(set(v) - {"bootdelay", "s2n_exact", "bootcmd", "s2n_keep", "a_keep",
                            "ethaddr", "serial#", "stdin", "baudrate", "stdout", "stderr",
                            "ver", "fdtcontroladdr", "filesize", "fileaddr", "ethact",
                            ".s2n_hidden"})
    assert not left, f"exact left {left}"
    assert v.get(".s2n_hidden") == "secret", v   # (left by the exact apply, by design)
    # a value of several lines (made in RAM with mw.b and env import, as a script might)
    # whose later line reads serial#=...: U-Boot's printenv escapes it, so it is no variable
    data = b"s2n_ml=first\\\nserial#=FAKE\n"
    for i in range(0, len(data), 8):
        await r.console("; ".join(f"mw.b {ML_ADDR + i + j:x} {c:x}"
                                  for j, c in enumerate(data[i:i + 8])))
    await r.console(f"env import -t {ML_ADDR:x} {len(data):x}")
    b = await r.job("pull-multi-line", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert v.get("s2n_ml") == "first\nserial#=FAKE" and "s2n_ml" in b["multiline"], v
    assert b["identity"].get("serial#") == IDENTITY["serial#"], b["identity"]
    # the environment's flash sector erased: the next reset shows "bad CRC, using default
    # environment" — the stored environment was not loaded, and no job saves over it
    await r.term("protect off 0x4000000 +0x40000; erase 0x4000000 +0x40000\r", linger=4)
    res = await r.failing("reset-first-bad-crc", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "rf", "reset_first": True, "reset": True})
    assert res["reason"] == "precheck" and "default environment" in res["detail"], res
    assert r.a.state.bootenv.dirty_of("qemu")["state"] == "default_env"


ML_ADDR = 0x40600000
BACKSLASHES = {"s2n_q_bs": "a\\b\\\\c", "s2n_q_bs_end": "ends with \\",
               "s2n_q_bs_semi": "x\\;reset"}


async def third_review(r: Run) -> None:
    """The third review's cases on real U-Boot (module docstring)."""
    # a colleague's silent command (sleep polls for Ctrl-C only, as sf erase does): the
    # board does not answer, and no job resets it — not asked, nor asked within a minute
    t0 = time.monotonic()
    await r.term("sleep 20\r", linger=0.5)
    res = await r.failing("busy-not-asked", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "rf"})
    assert res["reason"] == "no_answer" and "nothing was reset" in res["detail"], res
    res = await r.failing("busy-asked", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "rf", "reset": True})
    assert res["reason"] == "no_answer" and "the console was used" in res["detail"], res
    await asyncio.sleep(max(0.0, 22 - (time.monotonic() - t0)))
    b = await r.job("pull-after-sleep", "GET", "/mappings/qemu/bootenv")
    assert "s2n_rf_x" not in b["vars"], b["vars"]
    # an open quote someone left: Ctrl-C leaves the continuation, the half line not run
    await r.term("setenv s2n_q 'abc\r")
    b = await r.job("pull-after-open-quote", "GET", "/mappings/qemu/bootenv")
    assert "s2n_q" not in b["vars"], b["vars"]
    # a stop in the middle of a line: resync (Ctrl-C), then the rollback's reset
    await r.board(char_delay_ms=60)
    st, out = await r.call("POST", "/mappings/qemu/bootenv/apply",
                           {"profile": "chars", "reset": True})
    assert st in (200, 202), (st, out)
    job = r.a.state.sequences.get(out["job"])
    end = time.monotonic() + 120
    while (job.progress or {}).get("done", 0) < 2:
        assert time.monotonic() < end, job.progress
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.6)   # (inside the third line)
    await r.call("POST", f"/bootenv/jobs/{out['job']}/stop")
    while job.running:
        assert time.monotonic() < end + 120
        await asyncio.sleep(0.2)
    bo = (job.result or {}).get("bootenv") or {}
    r.steps.append({"step": "stopped-mid-line", "state": job.state, "seconds": 0,
                    "method": "B", "rollback": bo.get("rollback")})
    assert job.state == "stopped" and bo.get("rollback") == "reset", job.result
    await r.board()
    b = await r.job("pull-after-mid-line", "GET", "/mappings/qemu/bootenv")
    assert not any(re.fullmatch(r"s2n_c\d", k) for k in b["vars"]), b["vars"]
    # a hidden variable (".name"): read with printenv -a, never written or deleted
    await r.term("setenv .s2n_hidden secret; saveenv\r", linger=4)
    b = await r.job("pull-hidden", "GET", "/mappings/qemu/bootenv")
    assert b["vars"].get(".s2n_hidden") == "secret" and ".s2n_hidden" in b["unsafe"], b


async def final_check(r: Run, restart) -> None:
    """The final check's cases on real U-Boot (module docstring)."""
    a = r.a
    # a stop while the saveenv line is being typed: the half line is cleared (Ctrl-U), the
    # write rolled back; saveenv never ran and nothing waits for its answer
    await r.board(char_delay_ms=60, reset={"method": "none"})
    st, out = await r.call("POST", "/mappings/qemu/bootenv/apply",
                           {"profile": "slowsave", "reset": False})
    assert st in (200, 202), (st, out)
    job = a.state.sequences.get(out["job"])
    end = time.monotonic() + 180
    while (job.progress or {}).get("phase") != "save":
        assert time.monotonic() < end and job.running, (job.progress, job.result)
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.8)   # (35 characters at 60 ms: inside the line)
    t0 = time.monotonic()
    await r.call("POST", f"/bootenv/jobs/{out['job']}/stop")
    while job.running:
        assert time.monotonic() < t0 + 120
        await asyncio.sleep(0.2)
    waited = time.monotonic() - t0
    st, text = await r.call("GET", f"/bootenv/jobs/{out['job']}/transcript")
    text = text if isinstance(text, str) else json.dumps(text)
    with open(os.path.join(r.out, f"{r.tag}-{len(r.steps) + 1:02d}-stopped-typing-saveenv.txt"),
              "w", encoding="utf-8") as fh:
        fh.write(text)
    bo = (job.result or {}).get("bootenv") or {}
    r.steps.append({"step": "stopped-typing-saveenv", "state": job.state,
                    "seconds": round(waited, 1), "method": "B",
                    "rollback": bo.get("rollback")})
    assert job.state == "stopped" and not bo.get("save_sent"), job.result
    assert bo.get("rollback") == "restored" and waited < 60, (waited, job.result)
    assert "Saving Environment" not in text and not a.state.bootenv.dirty_of("qemu"), text[-800:]
    await r.board()
    await r.console("setenv s2n_after_typing 1")   # (runs as typed: no half line before it)
    b = await r.job("pull-after-stopped-typing", "GET", "/mappings/qemu/bootenv")
    assert b["vars"].get("s2n_after_typing") == "1" and "s2n_st" not in b["vars"], b["vars"]
    # a saveenv that really fails (the flash attached read-only): storage unknown, the
    # board marked; the job and every later one say "do not reset; run a pull or retry
    # saveenv", and no reset first is made until acknowledged
    await restart(readonly=True)
    res = await r.failing("saveenv-fails", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "fs"})
    b = res.get("bootenv") or {}
    assert res["reason"] == "save" and b.get("storage") == "unknown", res
    assert "Do not reset" in b["note"] and "run a pull" in b["note"], b
    assert a.state.bootenv.dirty_of("qemu")["state"] == "save_unknown"
    b = await r.job("pull-after-failed-save", "GET", "/mappings/qemu/bootenv")
    assert b["vars"].get("s2n_fs") == "1", b["vars"]   # (RAM: the only good copy)
    assert any("do not reset" in w for w in b["warnings"]), b["warnings"]
    res = await r.failing("reset-first-refused", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "fa", "reset_first": True, "reset": True})
    assert res["reason"] == "precheck" and "do not reset" in res["detail"], res
    # (the flash writable again, a power cycle — the test's own: nothing had been stored)
    await restart()
    b = await r.job("reset-first-acknowledged", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "fa", "reset_first": True, "reset": True,
                     "ack_unsaved": True})
    assert b["persistent"] and not a.state.bootenv.dirty_of("qemu"), b
    b = await r.job("pull-after-failed-save-power-cycle", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert "s2n_fs" not in v and v.get("s2n_fa") == "1", v
    assert all(v.get(k) == val for k, val in IDENTITY.items()), v


async def second_review(r: Run, restart) -> None:
    """The second review's cases on real U-Boot (module docstring)."""
    from ser2netweb.sequences import jobs as jobsmod
    # a colleague's repeatable command and a line left typed: the jobs' first keys
    # (Ctrl-U, a blank line) neither repeat nor run them
    await r.console("env set s2n_cnt x$s2n_cnt")
    await r.console("setenv s2n_half typed-not-entered", eol="none")
    b = await r.job("pull-after-colleague", "GET", "/mappings/qemu/bootenv")
    assert b["vars"].get("s2n_cnt") == "x" and "s2n_half" not in b["vars"], b["vars"]
    await r.job("set-script", "PUT", "/mappings/qemu/bootenv/vars/s2n_mark",
                {"value": "env set s2n_cnt3 x$s2n_cnt3"}, token=ADMIN)
    await r.console("run s2n_mark")
    b = await r.job("read-after-run", "GET", "/mappings/qemu/bootenv/vars/s2n_cnt3")
    assert b["value"] == "x", b
    # backslashes: written by A, read back exactly, also after a power cycle; B refuses
    for name, value in BACKSLASHES.items():
        b = await r.job(f"set-{name}", "PUT", f"/mappings/qemu/bootenv/vars/{name}",
                        {"value": value})
        assert b["method"] == "A", b
        b = await r.job(f"get-{name}", "GET", f"/mappings/qemu/bootenv/vars/{name}")
        assert b["value"] == value, (name, b["value"], value)
    res = await r.failing("B-backslash", "POST", "/mappings/qemu/bootenv/apply",
                          {"profile": "bsb"})
    assert res["reason"] == "precheck" and "backslash" in res["detail"], res
    await restart()
    b = await r.job("pull-backslashes-after-power-cycle", "GET", "/mappings/qemu/bootenv")
    for name, value in BACKSLASHES.items():
        assert b["vars"].get(name) == value, (name, b["vars"].get(name), value)
    assert "s2n_bsb" not in b["vars"], b["vars"]
    # ser2netweb stops while a write (no reset in the board settings) is rolled back: the
    # mark written before the first RAM change stays; after the "restart" no job saves
    # until a reset (asked for first)
    a = r.a
    await r.board(char_delay_ms=40, line_delay_ms=200, reset={"method": "none"})
    st, out = await r.call("POST", "/mappings/qemu/bootenv/apply",
                           {"profile": "slowr", "reset": False})
    assert st in (200, 202), (st, out)
    job = a.state.sequences.get(out["job"])
    end = time.monotonic() + 120
    while (job.progress or {}).get("done", 0) < 3:
        assert time.monotonic() < end, job.progress
        await asyncio.sleep(0.05)
    assert (a.state.bootenv.snapshots.marks().get("qemu") or {}).get("state") == "writing"
    keep = jobsmod.STOP_WAIT_S
    jobsmod.STOP_WAIT_S = 0.3
    try:
        await a.state.sequences.stop_all()
    finally:
        jobsmod.STOP_WAIT_S = keep
    assert job.state == "stopped" and "qemu" in a.state.bootenv.snapshots.marks(), job.result
    await a.state.sequences.load()   # (what a start does)
    a.state.bootenv._dirty = {}
    await a.state.bootenv.load()
    assert a.state.bootenv.dirty_of("qemu"), "the mark did not survive the restart"
    r.steps.append({"step": "server-stop-marked", "state": "done", "seconds": 0,
                    "method": "B"})
    await r.board()
    res = await r.failing("set-while-dirty", "PUT", "/mappings/qemu/bootenv/vars/s2n_y",
                          {"value": "1"})
    assert res["reason"] == "precheck" and "reset the board first" in res["detail"], res
    b = await r.job("apply-reset-first", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "rf", "reset_first": True, "reset": True})
    assert b["persistent"] and not a.state.bootenv.dirty_of("qemu"), b
    b = await r.job("pull-after-reset-first", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert not any(k.startswith("s2n_r") and k != "s2n_rf" for k in v), v
    assert "s2n_y" not in v and v.get("s2n_rf") == "1", v


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uboot", required=True)
    ap.add_argument("--arch", choices=("arm", "arm64"), required=True)
    ap.add_argument("--label", default="u-boot")
    ap.add_argument("--out", default="qemu-bootenv-out")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    tag = f"{args.label}-{args.arch}"
    flash = os.path.join(args.out, f"flash-{tag}.img")
    for old in (flash, os.path.join(args.out, f"qemu-{tag}.log")):
        if os.path.exists(old):
            os.remove(old)
    q = Qemu(args.uboot, args.arch, flash, os.path.join(args.out, f"qemu-{tag}.log"))
    pty = q.start()
    summary: dict = {"label": args.label, "arch": args.arch, "ok": False}
    try:
        with App(config(pty)) as a:
            async def restart(readonly: bool = False) -> None:
                q.stop()
                await asyncio.sleep(1)
                q.readonly = readonly
                new = q.start()
                if new != pty:   # (another PTY number: point the mapping at it)
                    async with a.state.edit_config():
                        a.state.config.get_mapping("qemu").serial.port = new
                    await a.state.supervisor.apply_mapping(a.state.config.get_mapping("qemu"))
                await asyncio.sleep(1)

            run = Run(a, args.out, tag)

            async def go() -> None:
                await a.state.sequences.load()   # (as a start does)
                await a.state.supervisor.start_all(a.state.config)
                end = time.monotonic() + 20
                while a.state.supervisor.get_runner("qemu").serial_instance is None:
                    if time.monotonic() > end:
                        raise RuntimeError("the PTY did not open")
                    await asyncio.sleep(0.1)
                await scenario(run, restart)

            try:
                a.loop.run_until_complete(go())
                summary["ok"] = True
            except Exception as e:
                summary["error"] = f"{type(e).__name__}: {e}"
                traceback.print_exc()
            finally:
                a.loop.run_until_complete(a.state.sequences.stop_all())
            summary["steps"] = run.steps
    finally:
        q.stop()
        if os.path.exists(flash):
            os.remove(flash)
    with open(os.path.join(args.out, f"result-{tag}.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
