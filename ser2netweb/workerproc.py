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
bootloader's variables (_PYI_*, and _MEIPASS2 of older releases) and the library path it
set (LD_LIBRARY_PATH and the like, so the helper loads the bundle's shared libraries), so
the helper runs from the server's own unpacked bundle: a onefile build would otherwise
unpack its whole bundle (about 60 MB) again for every helper, and leave that copy behind
whenever a helper is killed.

A helper ignores SIGINT and SIGTERM (ignore_stop_signals(), first thing in it): a Ctrl+C or
a service stop meant for the server reaches the whole process group, and the server stops
its helpers itself, after its jobs. It is stopped by closing its stdin (it ends when its
input ends), and killed only when it does not end within the grace time. On Windows each
helper is put in a job object that kills it when the server's handle to it closes, so a
helper (one stuck in a match: Windows has no CPU timer) never outlives a server that
crashed or was killed.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
from typing import Any, Optional

# what a helper's environment keeps of the server's
KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG",
        "LC_ALL", "LC_CTYPE", "HOME", "USERPROFILE")
# a frozen build's bootloader variables: the helper reuses the server's unpacked bundle,
# and the library path the bootloader set to it (and what it was before)
FROZEN_PREFIXES = ("_PYI_",)
FROZEN_NAMES = ("_MEIPASS2", "LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG", "LIBPATH",
                "LIBPATH_ORIG", "DYLD_LIBRARY_PATH", "DYLD_LIBRARY_PATH_ORIG")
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
    its environment, in the temp folder, without a console window and in the kill-on-close
    job object on Windows."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    kw.setdefault("stderr", subprocess.DEVNULL)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=child_env(), cwd=tempfile.gettempdir(), creationflags=flags,
                            **kw)
    in_kill_job(proc)
    return proc


def ignore_stop_signals() -> None:
    """In a helper: SIGINT and SIGTERM are the server's to act on (module docstring)."""
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, signal.SIG_IGN)


_job: Optional[int] = None     # the Windows job object (0: none could be made)


def kill_job() -> int:
    """The Windows job object the helpers go in (made once, its handle kept open by this
    process until it ends: then Windows ends every process in it); 0 elsewhere or when
    none could be made."""
    global _job
    if sys.platform != "win32":
        return 0
    if _job is not None:
        return _job
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateJobObjectW(None, None)
    if not handle:
        _job = 0
        return 0
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                       ctypes.byref(info), ctypes.sizeof(info)):
        k32.CloseHandle(handle)
        _job = 0
        return 0
    _job = int(handle)
    return _job


JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


def in_kill_job(proc: subprocess.Popen) -> bool:
    """Put a helper in the kill-on-close job object (Windows; best effort: False when it
    could not be, e.g. a job of the server's own that allows no other)."""
    if sys.platform != "win32":
        return False
    job = kill_job()
    if not job:
        return False
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    handle = getattr(proc, "_handle", None)
    if not handle:
        return False
    return bool(k32.AssignProcessToJobObject(job, int(handle)))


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
