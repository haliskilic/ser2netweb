"""An assistant token's calls of the REST API that act on a line, and the desk (desk.py, 3.14.0).

permit(): the call (aitokens.route_right let it as far as the route) asks the desk whether this
very action may go on now; the answer is None, or the response that says why not ({"error": the
refusal's code, "detail", and what is known of "holder", "retry_s", "approval", "left_s"}, with
Retry-After). Where a person has to say yes it waits up to ASK_WAIT_S; the same call again goes
on waiting. For any other token, and for the web UI, everything here does nothing.

What the call then does, and lasts, runs in during(): it ends at once when the line or the token
is taken from it (a person comes, a pause, ...), and is answered with why (ended(): the same
refusal, "sent" true when something went out before) and with nothing the device said. A call that
only reads and lasts runs in reading().

What became of it: the call's endpoint runs through recorded(), and says went() as soon as
something went out (note_job() says it too). An answer that is an error without it means that
nothing did: it is written down so, and the line is let go at once. A call that answers before
that is known (CAN frames in the bus's queue) leaves the telling to later().

What an assistant token runs is written down for the desk (note_job), and it sees and stops only
its own (own_job)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from starlette.responses import JSONResponse, Response

from ... import aitokens
from ...can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_RAW_DLC_SHIFT
from ...config import console_encoding, line_action
from ...desk import DETAIL_MAX, Action, Fate, Refused, shown_text
from ...sequences import library, shown
from ...sequences.jobs import REPEAT_FOR_DEFAULT_S
from ...sequences.model import BREAK_KEY, Command, Sequence, SequenceError, parse_item
from .common import client_ip, plain_text

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...can.frame import TxRequest
    from ...desk import Desk, Turn
    from ...state import AppState

T = TypeVar("T")

ASK_WAIT_S = 45.0        # for a person's answer, in one call (a proxy cuts off longer ones)
NOTHING = "nothing went out"
CAN_MAX_AGE_MS = 10_000  # an assistant token's frame waits no longer for its turn: whoever takes
#                          the bus over is not surprised by one much later
STATUS = {"paused": 403, "no_right": 403, "act_ended": 403, "denied": 403, "revoked": 403,
          "kept_off": 409, "taken_over": 409, "reserved": 409, "in_use": 409, "waiting": 409,
          "changed": 409, "too_long": 400, "limit": 429}


@dataclass
class _Act:
    """What permit() let a call do."""
    desk: Desk
    token: aitokens.AssistantToken
    line: str
    action: Action
    ip: str
    turn: Turn
    told: bool = False
    out: bool = False        # something went out, or may have
    later: bool = False      # (later(): recorded() leaves it to who was given tell())

    def tell(self, outcome: str = "", went: bool = True, fate: Optional[Fate] = None) -> None:
        if not self.told:
            self.told, self.out = True, went
            self.desk.done(self.token, self.line, self.action, outcome, went=went, ip=self.ip,
                           fate=fate)


def went(request: Request, outcome: str = "", fate: Optional[Fate] = None) -> None:
    """What permit() let go went out, or a part of it, or perhaps (`fate`); `outcome`: more
    about it."""
    act = getattr(request.state, "device_act", None)
    if isinstance(act, _Act):
        act.tell(outcome, True, fate)


def cut(request: Request) -> None:
    """What went() was told of was ended before its end."""
    if (act := _act_of(request)) is not None and act.out:
        act.desk.cut(act.token, act.line, act.action)


def later(request: Request) -> Optional[Callable[[str, bool, Optional[Fate]], None]]:
    """What records the outcome of what permit() let go, for whoever knows it after the answer
    (its words, whether anything went out, or may have, and Desk.done's `fate`): it must be
    called. None for a call that isn't an assistant token's."""
    act = getattr(request.state, "device_act", None)
    if not isinstance(act, _Act):
        return None
    act.later = True
    return act.tell


async def recorded(request: Request, call: Awaitable[Response]) -> Response:
    """`call`'s answer, and what became of its action recorded (module docstring)."""
    status = 0
    try:
        response = await call
        status = response.status_code
        return response
    finally:
        act = getattr(request.state, "device_act", None)
        if isinstance(act, _Act) and not act.later:
            if status == 0:    # (cancelled, or an error of ours)
                act.tell("not known what became of it", True, Fate(unsure=True))
            elif status >= 400:
                act.tell(NOTHING, went=False)
            else:
                act.tell()


def _act_of(request: Request) -> Optional[_Act]:
    act = getattr(request.state, "device_act", None)
    return act if isinstance(act, _Act) else None


async def during(request: Request, work: Coroutine[Any, Any, T]) -> T:
    """`work`, what the call does with what permit() let it do (Desk.during): raises Refused when
    that is over first. Another token's call: `work` as it is."""
    act = _act_of(request)
    return await (work if act is None else act.desk.during(act.turn, work))


def lasting(request: Request, over: asyncio.Future[Any], stop: Callable[[], object]) -> None:
    """Something the call did goes on after its answer, until `over` is done: `stop` is called when
    the line or the token is taken from it first."""
    if (act := _act_of(request)) is not None:
        act.desk.running(act.turn, over, stop)


async def reading(request: Request, state: AppState, work: Coroutine[Any, Any, T],
                  line: str = "") -> T:
    """`work` of a call that only reads, for as long as its token may (Desk.reading). `line`: the
    one it is about, where the path names none. Raises Refused."""
    token = aitokens.of_request(request)
    if token is None:
        return await work
    reach = getattr(request.state, "device_reach", None)
    try:
        turn = state.desk.reading(token, reach.line or line, reach.right) \
            if reach is not None else state.desk.reading(token)
    except Refused:
        work.close()
        raise
    return await state.desk.during(turn, work)


def over(request: Request, state: AppState) -> Callable[[], Optional[Refused]]:
    """For an answer that is sent piece by piece: what says why the token may read no more of it
    (None: it may)."""
    token, reach = aitokens.of_request(request), getattr(request.state, "device_reach", None)
    if token is None or reach is None:
        return lambda: None
    turn = state.desk.reading(token, *reach)
    return lambda: state.desk.lost(turn)


def ended(request: Request, e: Refused, **more: Any) -> Response:
    """The answer of a call that during() ended: why, and whether something went out before
    (`more`: what else is known of that): then no time to try again after either, so that nobody
    sends it twice."""
    act = _act_of(request)
    sent = act is not None and act.out
    return refused(Refused(e.code, (
        "This call was ended after it had begun: what it sent went out, and what the device "
        "answered is not told here. " if sent else "This call was ended and nothing was sent. ")
        + e.text, holder=e.holder, retry_s=0.0 if sent else e.retry_s),
        **({"sent": True} if sent else {}), **more)


def refused(e: Refused, **more: Any) -> Response:
    """The desk's refusal as the REST API answers it."""
    out: dict[str, Any] = {"error": e.code, "detail": e.text, **more}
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
    token = aitokens.of_request(request)
    if token is None:
        return None
    try:
        turn = await while_connected(request, state.desk.permit(
            token, line, action, ip=client_ip(request), wait_s=ASK_WAIT_S, record=False))
    except Hung:
        return JSONResponse({"error": "client_closed"}, status_code=499)
    except Refused as e:
        return refused(e)
    request.state.device_act = _Act(state.desk, token, line, action, client_ip(request), turn)
    return None


def still(request: Request) -> Callable[[], None]:
    """For just before the bytes go out, when the port had to be waited for since permit():
    raises Refused when the line is no longer the call's, or somebody else wrote there."""
    act = _act_of(request)

    def look() -> None:
        if act is not None and (why := act.desk.lost(act.turn)
                                or act.desk.in_use(act.line, act.action.right)) is not None:
            raise why
    return look


def unfinished(request: Request, state: AppState, line: str, action: Action, data: bytes
               ) -> Optional[Response]:
    """Before permit() and right after it, for a call that is about to send `data` to a serial
    device: 409 "unfinished", once, when half a command stands at the prompt there
    (Desk.leftover). None: go on."""
    token = aitokens.of_request(request)
    said = state.desk.leftover(token, line, action, data) if token is not None else ""
    return JSONResponse({"error": "unfinished", "detail": f"Nothing was sent. {said}. The same "
                         "call once more is sent as it is."}, status_code=409) if said else None


def note_job(request: Request, state: AppState, line: str, job_id: str) -> None:
    """A job was started for the call (right after permit())."""
    if (act := _act_of(request)) is not None:
        went(request, f"job {job_id} started")
        state.desk.note_job(act.token.id, line, job_id, "serial", act.turn)


async def own_job(request: Request, state: AppState, job_id: str) -> bool:
    """May the call see and stop this console job? An assistant token: the ones it started, on a
    line that is still its own."""
    token = aitokens.of_request(request)
    if token is None:
        return True
    if not state.desk.owns_job(token.id, job_id, "serial"):
        return False
    status = await state.sequences.status_of(job_id)
    return status is not None and token.has_line(f"m-{status.get('mapping')}")


# ---------------------------------------------------------------- what is about to happen
def plural(n: int, what: str) -> str:
    return f"{n} {what}" + ("" if n == 1 else "s")


@dataclass(frozen=True)
class SavedRun:
    """An assistant token's run of an item of the console's library on one mapping, over REST and
    MCP: `what` (as the library had it), its checked `values` and, of a command that repeats, for how
    long and how often at most.

    action() is what the desk asks a person about: what it is called, whose it is, its values and
    its steps as text (sequences/shown.py), also a personal item's: who says yes decides about
    these bytes. Steps that are too long for that are cut and counted, and the yes is for all of
    them (Action.version). changed(): once permit() let it go, and right before it starts."""
    state: AppState
    mapping: str
    item: str
    what: Command | Sequence
    values: dict[str, str]
    repeat_for_s: Any = None
    repeat_count: Any = None

    def action(self) -> Action:
        found = library.find(self.state.config.console_library, self.item)
        mapping = self.state.config.get_mapping(self.mapping)
        options = mapping.options if mapping is not None else None
        level, key = found[:2] if found is not None else ("", "")
        whose = {"shared": "from the shared library", "mapping": "from this mapping's own library",
                 "personal": f"from the personal library of {key}"}
        head = [
            whose.get(level, "no longer in the library"),
            *(f"{name} = {shown.quoted(value)}" for name, value in self.values.items()),
            *shown.limits_of(self.what)]
        steps = shown.steps_of(self.what, self.values, options)
        all_of_it: list[Any] = [self.what.to_dict(), self.values, level, key]
        if options is not None:   # (what the mapping makes of it)
            named = {} if isinstance(self.what, Command) else {
                s.action: line_action(options, s.action) for s in self.what.steps if s.action}
            all_of_it += [console_encoding(options), options.break_ms,
                          [[name, a.steps if a is not None else ""] for name, a in named.items()]]
        kind = "command" if isinstance(self.what, Command) else "sequence"
        return Action(aitokens.RUN, f"run the saved {kind} “{self.what.name}”" + self._repeat(),
                      detail=beginning(head, steps, DETAIL_MAX), item=self.item,
                      version=hashlib.sha256(json.dumps(all_of_it).encode()).hexdigest(),
                      asks=(aitokens.CONTROL,) * self._resets())

    def _resets(self) -> bool:
        """Does it switch DTR / RTS or send a BREAK? A token that asks before a reset asks before
        a saved one too."""
        if isinstance(self.what, Command):
            return self.what.key == BREAK_KEY
        return any(s.type == "line" or s.key == BREAK_KEY for s in self.what.steps)

    def _repeat(self) -> str:
        if not isinstance(self.what, Command) or not self.what.repeat_s:
            return ""
        for_s = REPEAT_FOR_DEFAULT_S if self.repeat_for_s is None else self.repeat_for_s
        for_s = f"{for_s:g}" if isinstance(for_s, (int, float)) else plain_text(for_s, 20)
        return f" every {self.what.repeat_s:g} s for {for_s} s" + (
            f", at most {plain_text(self.repeat_count, 20)} times"
            if self.repeat_count is not None else "")

    def changed(self, asked: Action) -> bool:
        """Is it no longer what `asked` said (the item was edited, moved or deleted, the mapping's
        line actions or its encoding are others)?"""
        found = library.find(self.state.config.console_library, self.item)
        try:
            return found is None or self.state.config.get_mapping(self.mapping) is None \
                or parse_item(found[2]) != self.what or self.action() != asked
        except SequenceError:
            return True


def beginning(head: list[str], steps: list[str], limit: int) -> str:
    """shown.cut() of an item's lines as whoever decides about it sees them (desk.shown_text),
    worked out no further than can be shown."""
    left = limit
    for i, step in enumerate(steps):
        if left <= 0:
            break
        steps[i] = shown_text(step[:left]) + step[left:]
        left -= len(steps[i])
    return shown.cut([shown_text(line) for line in head], steps, limit)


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
    return Action(aitokens.SEND, f"send {plural(len(reqs), 'CAN frame')}: {first}",
                  detail="\n".join(frame_text(r) + (f" (after {r.gap_ns // 1000} us)"
                                                    if r.gap_ns else "") for r in reqs))
