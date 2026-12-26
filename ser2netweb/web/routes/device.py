"""A device token's calls of the REST API that act on a line, and the desk (desk.py, 3.14.0).

permit(): the call (devtokens.route_right let it as far as the route) asks the desk whether this
very action may go on now; the answer is None, or the response that says why not ({"error": the
refusal's code, "detail", and what is known of "holder", "retry_s", "approval", "left_s"}, with
Retry-After). Where a person has to say yes it waits up to ASK_WAIT_S; the same call again goes
on waiting. For any other token, and for the web UI, everything here does nothing.

What became of it: the call's endpoint runs through recorded(), and says went() as soon as
something went out (note_job() says it too). An answer that is an error without it means that
nothing did: it is written down so, and the line is let go at once.

What a device token runs is written down for the desk (note_job), and it sees and stops only
its own (own_job)."""
from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from starlette.responses import JSONResponse, Response

from ... import devtokens
from ...can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_RAW_DLC_SHIFT
from ...desk import Action, Refused
from .common import client_ip

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...can.frame import TxRequest
    from ...desk import Desk
    from ...sequences.model import Command, Sequence
    from ...state import AppState

ASK_WAIT_S = 45.0        # for a person's answer, in one call (a proxy cuts off longer ones)
NOTHING = "nothing went out"
STEPS_SHOWN = 3000       # characters of a sequence's steps for who approves it
CAN_MAX_AGE_MS = 10_000  # a device token's frame waits no longer for its turn: whoever takes
#                          the bus over is not surprised by one much later
STATUS = {"paused": 403, "no_right": 403, "act_ended": 403, "denied": 403, "revoked": 403,
          "kept_off": 409, "taken_over": 409, "reserved": 409, "in_use": 409, "waiting": 409,
          "limit": 429}


@dataclass
class _Act:
    """What permit() let a call do."""
    desk: Desk
    token: devtokens.DeviceToken
    line: str
    action: Action
    ip: str
    told: bool = False

    def tell(self, outcome: str = "", went: bool = True) -> None:
        if not self.told:
            self.told = True
            self.desk.done(self.token, self.line, self.action, outcome, went=went, ip=self.ip)


def went(request: Request, anything: bool = True) -> None:
    """What permit() let go went out, or a part of it, or perhaps (`anything` False: nothing
    did, though the answer is no error)."""
    act = getattr(request.state, "device_act", None)
    if isinstance(act, _Act):
        if anything:
            act.tell()
        else:
            act.tell(NOTHING, went=False)


async def recorded(request: Request, call: Awaitable[Response]) -> Response:
    """`call`'s answer, and what became of its action recorded (module docstring)."""
    status = 0
    try:
        response = await call
        status = response.status_code
        return response
    finally:
        act = getattr(request.state, "device_act", None)
        if isinstance(act, _Act):
            if status == 0:    # (cancelled, or an error of ours)
                act.tell("not known what became of it")
            elif status >= 400:
                act.tell(NOTHING, went=False)
            else:
                act.tell()


def refused(e: Refused) -> Response:
    """The desk's refusal as the REST API answers it."""
    out: dict[str, Any] = {"error": e.code, "detail": e.text}
    if e.holder:
        out["holder"] = e.holder
    if e.approval:
        out["approval"] = e.approval
    if e.left_s:
        out["left_s"] = round(e.left_s, 1)
    headers = {}
    if 0 < e.retry_s < 10 * 365 * 86400:
        out["retry_s"] = round(e.retry_s, 1)
        headers["Retry-After"] = str(math.ceil(e.retry_s))
    return JSONResponse(out, status_code=STATUS.get(e.code, 403), headers=headers)


async def permit(request: Request, state: AppState, line: str, action: Action
                 ) -> Optional[Response]:
    """See the module docstring. (The request's body has been read: a caller that hangs up
    while it waits is noticed.)"""
    from .line_calls import Hung, while_connected   # (it imports this module)
    token = devtokens.of_request(request)
    if token is None:
        return None
    try:
        await while_connected(request, state.desk.permit(
            token, line, action, ip=client_ip(request), wait_s=ASK_WAIT_S, record=False))
    except Hung:
        return JSONResponse({"error": "client_closed"}, status_code=499)
    except Refused as e:
        return refused(e)
    request.state.device_act = _Act(state.desk, token, line, action, client_ip(request))
    return None


def still(request: Request, state: AppState, line: str) -> Callable[[], None]:
    """For just before the bytes go out, when the port had to be waited for since permit():
    raises Refused when the line is no longer the token's."""
    token = devtokens.of_request(request)

    def look() -> None:
        if token is not None and not state.desk.still_mine(token.id, line):
            raise Refused("taken_over", "Somebody took this line, or the token was changed, "
                                        "while this waited for the port: nothing was sent. Look "
                                        "at the line's latest output before you go on.",
                          retry_s=1.0)
    return look


def note_job(request: Request, state: AppState, line: str, job_id: str) -> None:
    """A job was started for the call (right after permit())."""
    token = devtokens.of_request(request)
    if token is not None:
        went(request)
        state.desk.note_job(token.id, line, job_id, "serial")


async def own_job(request: Request, state: AppState, job_id: str) -> bool:
    """May the call see and stop this console job? A device token: the ones it started, on a
    line that is still its own."""
    token = devtokens.of_request(request)
    if token is None:
        return True
    if not state.desk.owns_job(token.id, job_id, "serial"):
        return False
    status = await state.sequences.status_of(job_id)
    return status is not None and token.has_line(f"m-{status.get('mapping')}")


# ---------------------------------------------------------------- what is about to happen
def plural(n: int, what: str) -> str:
    return f"{n} {what}" + ("" if n == 1 else "s")


def saved_run(item: str, level: str, what: Command | Sequence, params: dict[str, str],
              shown: list[str], repeat: str = "") -> Action:
    """A saved command or sequence, as the desk shows it to who approves it: its values and its
    steps (`shown`; a personal one's stay its account's)."""
    from ...sequences.model import Command as Cmd
    kind = "command" if isinstance(what, Cmd) else "sequence"
    detail = [f"library item {item} ({level})"]
    detail += [f"{name} = {value}" for name, value in params.items()]
    if level == "personal":
        detail.append("(a personal item: only its account sees its steps)")
    else:
        detail += [f"{n}. {step}" for n, step in enumerate(shown, 1)]
    text = "\n".join(detail)
    if len(text) > STEPS_SHOWN:
        text = text[:STEPS_SHOWN] + f" …\n({len(shown)} steps in all)"
    return Action(devtokens.RUN, f"run the saved {kind} “{what.name}”" + repeat,
                  detail=text)


def frame_text(r: TxRequest) -> str:
    """A frame as candump writes it: 123#DEADBEEF, 18DAF110##1.., 123#R8."""
    ext = r.can_id & CAN_EFF_FLAG
    out = f"{r.can_id & 0x1FFFFFFF:08X}" if ext else f"{r.can_id & 0x7FF:03X}"
    if r.can_id & CAN_RTR_FLAG:
        return f"{out}#R{r.length:X}"
    if r.flags & F_FD:
        return f"{out}##{1 if r.flags & F_BRS else 0}{r.data.hex().upper()}"
    dlc = r.flags >> F_RAW_DLC_SHIFT & 0xF
    return f"{out}#{r.data.hex().upper()}" + (f"_{dlc:X}" if dlc > 8 else "")


def can_frames(reqs: list[TxRequest]) -> Action:
    first = ", ".join(frame_text(r) for r in reqs[:3]) + (", …" if len(reqs) > 3 else "")
    return Action(devtokens.SEND, f"send {plural(len(reqs), 'CAN frame')}: {first}",
                  detail="\n".join(frame_text(r) + (f" (after {r.gap_ns // 1000} us)"
                                                    if r.gap_ns else "") for r in reqs))
