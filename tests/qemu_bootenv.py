"""A real U-Boot (QEMU's virt machine, Debian's u-boot-qemu builds) whose serial console is a
ser2netweb mapping: the bootloader environment read, written with method A (loady + crc32
+ env import) and B (setenv lines), checked after a reset, a factory reset with a protected
variable written back, an exact apply, and everything read again after a power cycle (QEMU
started anew on the same flash image, where U-Boot keeps its environment).

    python tests/qemu_bootenv.py --uboot /path/qemu_arm/u-boot.bin --arch arm \\
        --label 2023.01 --out out/

Needs qemu-system-arm / qemu-system-aarch64 (the CI job installs them; not run by
run_all.py). The REST calls go through the in-process app (tests/_asgi.py) with a token of
the scope bootenv-apply; the mapping's serial port is QEMU's PTY. Writes a JSON summary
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

import _server  # noqa: F401  (puts the repo root on sys.path)
from _asgi import App

from ser2netweb.web.auth import hash_password, hash_token

TOKEN = "s2n_qemubootenv"
ADMIN = "s2n_qemuadmin"
FLASH_BYTES = 64 * 1024 * 1024
OPTIONS = {"timeout_s": 15, "reset": {"method": "command", "command": "reset"},
           "autoboot": {"timeout_s": 60}, "reboot_verify": True}


class Qemu:
    def __init__(self, uboot: str, arch: str, flash: str, log: str) -> None:
        self.uboot, self.arch, self.flash, self.log = uboot, arch, flash, log
        self.proc: subprocess.Popen | None = None
        self.pty = ""

    def start(self) -> str:
        if not os.path.exists(self.flash):
            with open(self.flash, "wb") as fh:
                fh.truncate(FLASH_BYTES)
        base = (["qemu-system-arm", "-machine", "virt"] if self.arch == "arm" else
                ["qemu-system-aarch64", "-machine", "virt", "-cpu", "cortex-a57"])
        cmd = base + ["-m", "512", "-nographic", "-monitor", "none", "-nic", "none",
                      "-serial", "pty", "-bios", self.uboot,
                      "-drive", f"if=pflash,format=raw,index=1,file={self.flash}"]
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
                "options": {**OPTIONS, "protected": ["ethaddr", "eth*addr", "serial#",
                                                     "s2n_keep"]}},
        "exact": {"vars": {"bootdelay": "2", "s2n_exact": "only me", "bootcmd": "echo s2n"},
                  "options": {**OPTIONS, "protected": ["s2n_keep"]}},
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
            "bootenv": {"profiles": profiles}}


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

    async def job(self, name: str, method: str, path: str, body=None, timeout: float = 300):
        """Start a job, wait for it, keep its transcript; its result's bootenv part."""
        t0 = time.monotonic()
        st, out = await self.call(method, path + ("&" if "?" in path else "?") + "wait=60", body)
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


async def scenario(r: Run, restart) -> None:
    b = await r.job("pull", "GET", "/mappings/qemu/bootenv")
    version = b["identity"].get("version", "")
    r.steps[-1]["version"] = version
    assert "U-Boot" in version, b["identity"]
    b = await r.job("apply-A", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "a", "values": {"tag": r.tag}})
    assert b["method"] == "A" and b["persistent"] and b["reboot"]["ok"], b
    b = await r.job("apply-B", "POST", "/mappings/qemu/bootenv/apply", {"profile": "b"})
    assert b["method"] == "B" and b["persistent"] and b["reboot"]["ok"], b
    b = await r.job("set", "PUT", "/mappings/qemu/bootenv/s2n_one", {"value": "1 2 3"})
    assert b["persistent"], b
    b = await r.job("get", "GET", "/mappings/qemu/bootenv/s2n_one")
    assert b["value"] == "1 2 3", b
    b = await r.job("factory", "POST", "/mappings/qemu/bootenv/factory", {"profile": "fac"})
    assert b["persistent"] and b["reboot"]["ok"], b
    b = await r.job("pull-after-factory", "GET", "/mappings/qemu/bootenv?reset=false")
    v = b["vars"]
    assert v.get("s2n_keep") == "kept" and v.get("s2n_fac") == "on top", v
    assert "s2n_b" not in v and "s2n_one" not in v, v
    b = await r.job("exact-A", "POST", "/mappings/qemu/bootenv/apply",
                    {"profile": "exact", "mode": "exact", "method": "A"})
    assert b["persistent"] and b["reboot"]["ok"], b
    # a power cycle: QEMU anew on the same flash image
    await restart()
    b = await r.job("pull-after-power-cycle", "GET", "/mappings/qemu/bootenv")
    v = b["vars"]
    assert v.get("s2n_exact") == "only me" and v.get("s2n_keep") == "kept", v
    assert v.get("bootcmd") == "echo s2n" and "s2n_fac" not in v, v
    left = sorted(set(v) - {"bootdelay", "s2n_exact", "bootcmd", "s2n_keep", "stdin", "baudrate",
                            "stdout", "stderr", "ver", "fdtcontroladdr", "filesize",
                            "fileaddr", "ethact"})
    assert not left, f"exact left {left}"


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
            async def restart() -> None:
                q.stop()
                await asyncio.sleep(1)
                new = q.start()
                if new != pty:   # (another PTY number: point the mapping at it)
                    async with a.state.edit_config():
                        a.state.config.get_mapping("qemu").serial.port = new
                    await a.state.supervisor.apply_mapping(a.state.config.get_mapping("qemu"))
                await asyncio.sleep(1)

            run = Run(a, args.out, tag)

            async def go() -> None:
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
