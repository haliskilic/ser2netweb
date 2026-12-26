"""The desk (3.14.0): who works on a line, when assistants and people share it.

Every action of a device token (devtokens.py) passes Desk.permit(), over MCP and the REST API.
The desk knows the reservations of lines, asks a person where the token's right says so, and
lets people win: whoever types in the console or acts in the web UI ends an assistant's
reservation. All of it is in memory but the pause of all assistants and the lines kept off for
good, which are settings."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .devtokens import DeviceToken
    from .state import AppState


class Refused(Exception):
    """An action that may not go on. `code`: paused, kept_off, no_right, act_ended, taken_over,
    reserved, in_use, waiting (a person has not answered yet: the same call again joins), denied,
    revoked, limit. `text`: English, for the caller to act on; `holder`: who has the line;
    `retry_s`: when to try again (0: not by waiting)."""

    def __init__(self, code: str, text: str, *, holder: str = "", retry_s: float = 0.0,
                 approval: str = "") -> None:
        super().__init__(text)
        self.code, self.text, self.holder = code, text, holder
        self.retry_s, self.approval = retry_s, approval


@dataclass(frozen=True)
class Action:
    """What is about to happen, for the approval, the audit log and the last actions. `what`:
    a short English sentence without secrets of ours ("send 12 bytes"); `data`: the exact bytes
    ("": none), shown to who approves; `detail`: anything else that makes it another action (all
    of it is part of digest())."""
    right: str
    what: str
    data: bytes = b""
    detail: str = ""


@dataclass(frozen=True)
class Reservation:
    line: str
    token_id: str
    label: str           # the audit label
    reason: str
    since: float         # epoch seconds
    until: float         # ends then at the latest
    idle_s: float        # or this long after its last call


class Desk:
    """One per AppState (state.desk)."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    async def permit(self, token: DeviceToken, line: str, action: Action, *, ip: str = "",
                     wait_s: float = 0.0) -> None:
        """Returns when the action may go on now (audited, the line reserved for a moment);
        raises Refused. Waits up to `wait_s` for a person where the right is "ask". The caller
        acts at once after it; what holds the port meanwhile is the caller's to handle."""
        raise NotImplementedError   # (lane desk)

    def reserve(self, token: DeviceToken, line: str, reason: str, minutes: float) -> Reservation:
        """Reserves the line, or renews and changes the token's own reservation."""
        raise NotImplementedError

    def release(self, token: DeviceToken, line: str) -> bool:
        raise NotImplementedError

    def person_acted(self, line: str, who: str, how: str) -> None:
        """Somebody typed in the console or acted on the line in the web UI. Cheap: it is called
        for every key pressed."""
        raise NotImplementedError

    def token_changed(self, token_id: str) -> None:
        """The token was revoked, paused or edited: its reservations, waiting approvals and
        running jobs end."""
        raise NotImplementedError

    def line_view(self, line: str) -> dict[str, Any]:
        """For the pages and list_lines: {"reserved": Reservation | None, "kept_off": bool,
        "kept_off_until": epoch seconds (0: until switched on), "taken_over_s": seconds left}."""
        raise NotImplementedError

    def note_job(self, token_id: str, line: str, job_id: str, kind: str) -> None:
        """A job a device token started ("serial": state.jobs, "can": the bus's registry), so it
        can be stopped with the token (token_changed, person_acted, pause)."""
        raise NotImplementedError

    def reservation(self, line: str) -> Optional[Reservation]:
        raise NotImplementedError
