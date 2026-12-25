"""One bridge per bus and local interface on a computer: a second one would send the frames
the first one writes there back to the bus, and the first one those of the second, without
end. The operating system lets go of the mark when the process ends, however it ends."""
from __future__ import annotations

import ctypes
import socket
import sys
from typing import Any, Optional

_ALREADY_EXISTS, _ACCESS_DENIED = 183, 5


class AttachLock:
    """acquire() is False while another bridge holds the same name."""

    def __init__(self, name: str) -> None:
        self.name = f"ser2netweb-can-attach-{name}"
        self._held: Any = None

    def acquire(self) -> bool:
        if sys.platform == "win32":
            self._held = _mutex(self.name)
            return self._held is not None
        if sys.platform.startswith("linux"):
            # an abstract Unix socket: seen by every user, in one network namespace, as the
            # interfaces themselves are
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                sock.bind(b"\0" + self.name.encode("utf-8")[:100])
            except OSError:
                sock.close()
                return False
            self._held = sock
        return True       # (elsewhere there is nothing to attach to)

    def release(self) -> None:
        held, self._held = self._held, None
        if held is None:
            return
        if sys.platform == "win32":
            _close(held)
        else:
            held.close()


if sys.platform == "win32":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _mutex(name: str) -> Optional[int]:
        """A named mutex (it only has to exist), None when somebody else has it."""
        ctypes.set_last_error(0)
        handle = _kernel32.CreateMutexW(None, False, "Global\\" + name)
        error = ctypes.get_last_error()
        if handle and error != _ALREADY_EXISTS:
            return int(handle)
        if handle:
            _kernel32.CloseHandle(handle)
        elif error != _ACCESS_DENIED:     # (another user's is there but not to be opened)
            raise ctypes.WinError(error)
        return None

    def _close(handle: int) -> None:
        _kernel32.CloseHandle(handle)
