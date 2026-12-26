"""Device tokens (3.14.0): API tokens that reach chosen lines, for chosen actions.

A token with a role reaches every line. A device token is for an AI assistant (web/mcp.py) or a
test rig: it names its lines (keys as the traffic history has them, "m-<mapping id>" and "c-<bus
id>", or all of them) and what it may do there (RIGHTS), each freely or only after a person said
yes (desk.py). Whatever is not named is refused, over MCP and the REST API alike.

They are kept in a top-level key of config.json of their own (device_tokens): a release that
doesn't know it drops all of them, so none ever reaches more than it was given."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from .config import ApiToken

ALL_LINES = "*"
READ, SEND, CONTROL, RUN, RESTART = RIGHTS = ("read", "send", "control", "run", "restart")
FREE, ASK = "free", "ask"
NO = ""


@dataclass
class DeviceToken(ApiToken):
    """`lines`: line keys, or (ALL_LINES,); `rights`: right -> FREE or ASK (a right that isn't
    there: no); `act_until`: epoch seconds after which it only reads (0: no end); `paused`: it
    answers nothing until switched on again; `user`/`source`: the account it belongs to ("": made
    by an admin for no account). Its role is always viewer: only may() lets it do more."""
    lines: tuple[str, ...] = ()
    rights: dict[str, str] = field(default_factory=dict)
    act_until: float = 0.0
    paused: bool = False
    user: str = ""
    source: str = "local"

    @property
    def audit_label(self) -> str:
        return f"{self.user} (device-token:{self.name})" if self.user else \
            f"device-token:{self.name}"

    def has_line(self, key: str) -> bool:
        return ALL_LINES in self.lines or key in self.lines

    def may(self, key: str, right: str) -> str:
        """FREE, ASK or NO: this right on this line. (Not whether it may act now: desk.permit.)
        Reading is never asked for: a right to read is FREE."""
        if not self.has_line(key):
            return NO
        got = self.rights.get(right, NO)
        return got if got in (FREE, ASK) else NO


class Reach(NamedTuple):
    """What a REST request needs: the line its path names ("": none) and the right."""
    line: str
    right: str


def route_right(method: str, path: str) -> Optional[Reach]:
    """The line and the right a REST request needs from a device token; None: no device token
    reaches this route (the default)."""
    raise NotImplementedError   # (lane tokens)
