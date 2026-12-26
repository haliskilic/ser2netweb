"""Half a command at a device's prompt (3.14.0; desk.unfinished).

A device token's write that is cut off in the middle (a person took the line, its client took the
call back), or a job that is stopped in a line, leaves its beginning at the prompt, and the device
takes whatever is sent next for the rest of it: "setenv b" and "version" run as "setenv bversion".
So the next device token's call that sends something there is refused once, told what stands there
and how to clear it; not one that begins by clearing it (CLEARS). It is forgotten as soon as anybody
writes to the device or switches its lines (a reset), when the mapping gets another port, and
after KEPT_S.

What was given as bytes (`binary`: hex, base64) is a frame for a device, not a line at a prompt:
none of CLEARS clears it, and a frame that begins with one of them doesn't either. The device drops
the unfinished one after its own timeout, and the next call is told so."""
from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .sequences.model import Action
    from .state import AppState

CLEARS = b"\r\n\x03\x15"   # a line break, Ctrl-C, Ctrl-U: no text stands at the prompt after them
KEPT_S = 600.0
SHOWN_MAX = 60             # bytes of it that are shown


@dataclass(frozen=True)
class _Half:
    who: str        # who sent it, as the audit log names them ("": it may be a password)
    data: bytes     # its last bytes, SHOWN_MAX at most
    size: int
    port: Any       # what the mapping was connected to
    at: float
    binary: bool
    writer: str = ""         # who had written to the port last then (runner.inputs)
    clearing: bool = False   # a call that clears it was let through


def rest_of(data: bytes) -> bytes:
    """What of `data` stands at a prompt once it was sent: all after the last of CLEARS."""
    return data[max(data.rfind(bytes([c])) for c in CLEARS) + 1:]


def first_sent(actions: list[Action]) -> bytes:
    """What a saved sequence (compile_sequence) sends to the prompt first; b"" when it sends
    nothing, or switches the lines before (a reset)."""
    for a in actions:
        if a.type == "line":
            break
        if a.type == "send" and not a.brk:
            return a.lines[0] + a.eol if a.lines else a.data
    return b""


class Unfinished:
    """One per Desk."""

    def __init__(self, state: AppState) -> None:
        self.state = state
        self._lines: dict[str, _Half] = {}   # one a line, of the lines there are

    def left(self, line: str, who: str, sent: bytes, at: float, binary: bool = False) -> None:
        """What `who` (Who.label, a token's audit label) wrote on `line` ("m-<mapping id>") was cut
        off after `sent`, the last of it at `at` (monotonic). `binary`: it was given as bytes."""
        self._lines = {k: h for k, h in self._lines.items() if self._stands(k, h)}
        if rest := bytes(sent) if binary else rest_of(sent):
            self._lines[line] = _Half(who, rest[:SHOWN_MAX], len(rest), self._port(line), at,
                                      binary, self._written(line)[0])

    def look(self, line: str, who: str, data: bytes = b"") -> str:
        """What stands there and how to clear it, for a call of `who` that sends `data` next, and
        that once; "" when nothing does, or `data` clears it itself."""
        half = self._lines.get(line)
        if half is None:
            return ""
        if data and data[0] in CLEARS and not half.binary and self._stands(line, half):
            self._lines[line] = dataclasses.replace(half, clearing=True)
            return ""
        del self._lines[line]
        if not self._stands(line, half):
            return ""
        from .desk import shown_bytes   # (it imports this module)
        sent = f"{half.size} byte{'' if half.size == 1 else 's'}"
        text = half.data.hex(" ") if half.binary else shown_bytes(half.data)
        shown = f" ({text}{'…' if half.size > SHOWN_MAX else ''})" \
            if half.who == who else ", sent by somebody else"
        if half.binary:
            return (f"The last binary write on this line was cut off after {sent}{shown}. The "
                    "device may take what is sent next for the rest of it. A binary device drops an "
                    "unfinished frame after its own timeout: wait that long, then send the whole "
                    "frame")
        return (f"{sent} of a command that was cut off "
                f"stand at this line's prompt{shown}, and what is sent next is appended to them. "
                "Look at the line's output, then clear them first with ctrl-c or ctrl-u (a line "
                "break would run them)")

    def _port(self, line: str) -> Any:
        mapping = self.state.config.get_mapping(line.partition("-")[2])
        return mapping.serial.port if mapping is not None else None

    def _written(self, line: str) -> tuple[str, float]:
        """Who wrote to the line's port last, and when (monotonic)."""
        runner: Optional[Any] = self.state.supervisor.get_runner(line.partition("-")[2])
        inputs = getattr(runner, "inputs", None) or {"": 0.0}
        return next(reversed(inputs.items()))   # (the newest is last)

    def _stands(self, line: str, half: _Half) -> bool:
        if time.monotonic() - half.at > KEPT_S or half.port != self._port(line):
            return False
        runner: Optional[Any] = self.state.supervisor.get_runner(line.partition("-")[2])
        writer, at = self._written(line)
        after = max(at, getattr(runner, "lines_moved", 0.0))
        # (at the same moment, by a clock of 16 ms ticks: its own last byte, unless somebody else
        # wrote since, or what cleared it)
        return after < half.at or (after == half.at and not half.clearing
                                   and (at < half.at or writer == half.writer))
