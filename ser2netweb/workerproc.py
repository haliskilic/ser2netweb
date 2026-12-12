"""Starting and stopping the server's helper processes: the console's regex worker
(sequences/regexwork.py) and the CAN database parser (can/decode/dbc.py).

    proc = workerproc.popen(workerproc.command(WORKER_ARG, "pkg.module:worker_main"),
                            text=True)
    ...
    workerproc.stop(proc)          # stdin closed, a moment to end, killed only then

A helper is the same Python, isolated (-I, -B, a boot line that sets sys.path and calls the
target), in a bare environment: nothing of the server's (tokens, paths) but what starting a
program needs. A frozen build (PyInstaller) runs itself with the helper's argument, which
cli.main hands to the helper before anything else; there the environment also keeps the
bootloader's variables (_PYI_*, and _MEIPASS2 of older releases), so the helper runs from
the server's own unpacked bundle: a onefile build would otherwise unpack its whole bundle
(about 60 MB) again for every helper, and leave that copy behind whenever a helper is
killed. A helper is stopped by closing its stdin (it ends when its input ends), and killed
only when it does not end within the grace time.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from typing import Any

# what a helper's environment keeps of the server's
KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG",
        "LC_ALL", "LC_CTYPE", "HOME", "USERPROFILE")
# a frozen build's bootloader variables: the helper reuses the server's unpacked bundle
FROZEN_PREFIXES = ("_PYI_",)
FROZEN_NAMES = ("_MEIPASS2",)
STOP_GRACE_S = 2.0

BOOT = ("import sys, json\n"
        "sys.path[:] = json.loads(sys.argv[1])\n"
        "mod, _, fn = sys.argv[2].partition(':')\n"
        "import importlib\n"
        "raise SystemExit(getattr(importlib.import_module(mod), fn)())\n")


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def command(worker_arg: str, target: str) -> list[str]:
    """A helper's command line: `<executable> <worker_arg>` in a frozen build, else this
    Python running `target` ("package.module:function") with the server's sys.path (it runs
    in another folder)."""
    if frozen():
        return [sys.executable, worker_arg]
    path = [os.path.abspath(p) for p in sys.path]
    return [sys.executable, "-I", "-B", "-c", BOOT, json.dumps(path), target]


def child_env(environ: Any = None) -> dict[str, str]:
    """A helper's environment (module docstring)."""
    environ = os.environ if environ is None else environ
    env = {k: v for k, v in environ.items() if k in KEEP}
    if frozen():
        env.update({k: v for k, v in environ.items()
                    if k.startswith(FROZEN_PREFIXES) or k in FROZEN_NAMES})
    return env


def popen(cmd: list[str], **kw: Any) -> subprocess.Popen:
    """Start a helper with pipes on stdin and stdout (and `kw`: text, encoding, stderr ...),
    its environment, in the temp folder, without a console window on Windows."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    kw.setdefault("stderr", subprocess.DEVNULL)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=child_env(), cwd=tempfile.gettempdir(), creationflags=flags,
                            **kw)


def stop(proc: subprocess.Popen, grace: float = STOP_GRACE_S) -> None:
    """End a helper: its stdin closed (it ends when its input ends, cleaning up after
    itself), killed only when it is still there after `grace` seconds."""
    if proc.poll() is None:
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            kill(proc)
    close_pipes(proc)


def kill(proc: subprocess.Popen) -> None:
    """End a helper at once (one that is stuck: it gave no answer in time)."""
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=5)
    close_pipes(proc)


def close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        with contextlib.suppress(Exception):
            if stream is not None:
                stream.close()
