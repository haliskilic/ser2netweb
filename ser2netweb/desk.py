"""The desk (3.14.0): who works on a line, when assistants and people share it.

Every action of an assistant token (aitokens.py) passes Desk.permit(), over MCP and the REST API.
The desk knows the reservations of lines, asks a person where the token's right says so, and
lets people win: whoever types in the console or acts in the web UI ends an assistant's
reservation. All of it is in memory but the pause of all assistants and the lines they are kept
off, which are settings (assistants_paused, assistants_kept_off): a person said so, and a restart
changes nothing about that.

**permit()** looks, in this order: is the desk paused, may the token do this here, is the line
kept off, may the token still act, did a person act on the line in the last PERSON_S, does
another assistant token have it (a reservation, a job that runs), did a client write to it in
the last CLIENT_S, does somebody's job run there (a sequence, a transfer, a replay, ...: until
it ends, however long it only waits); then, where the right is "ask", a person's approval; then it reserves
the line (SHORT_S, unless the token has it) and writes the audit record. After every wait it
looks at everything again, with the token as config.json has it by then; between the last look
and its return nothing is awaited, so what it says is so when the caller goes on.

**Approvals.** One request per token, line and exact action (Action.digest): the same call
again joins it, and the newest call is the one that gets the answer (an older one that still
waits is told so: its client has most likely gone). "Once" is good for one action, whichever
call takes it first, for APPROVED_S; "for 15 minutes" for every action of this token, on this
line, with this right. Without an answer within ANSWER_S it is no, and a no stays one for the
same action for DENIED_S. A person's no is also one to asking: the token asks for nothing on that
line for NO_S, after the third in a row for NOS_S. An answered question is remembered for OVER_S:
who answers it too learns who was first and what became of it; the page keeps it where it stood
for SHOWN_S.

**What ends it all.** A person who acts on the line (person_acted: typing, a web action, "Take
over"), "Keep assistants off", a pause, an edit or a revocation of the token (token_changed):
the reservation, the requests, the approvals given, the running jobs and the calls under way of
what it is about end at once. A sweep every SWEEP_S sees what nobody told the desk (an account
deleted, the token expired, config.json read again, the line gone).

**Calls under way.** permit() gives the call its Turn: this token, this line, the rights it asked
for. What the call does with it, and lasts (an answer it waits for, a pattern on DTR / RTS, a
BREAK, a job's end), runs in during(): when the line or the token is taken from it, it is
cancelled there and then, lets go of the port (settled() waits for that, so that a person's
first key arrives) and ends with the Refused that says why. A call that only reads takes its turn
from reading(): a person on the line doesn't end it, the end of the token or of the right does.
What goes on after its call has answered (CAN frames in the bus's queue) is told to running().

**The line itself.** Everything above is for the line as it is connected then: its port and
serial settings, the target it connects to, a bus's adapter and bit timing (_target). When one
of these changes, all of it ends as "changed": a yes to one device is none to the next one.

Used on the event loop only."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import re
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from . import asyncwait, aitokens
from .aitokens import ASK, CONTROL, READ, RESTART, RUN, SEND
from .unfinished import Unfinished

if TYPE_CHECKING:
    from .aitokens import AssistantToken
    from .state import AppState

T = TypeVar("T")

PERSON_S = 60.0          # after a person acted on a line, no assistant acts there for this long
CLIENT_S = 5.0           # the same after another client wrote to the device
SHORT_S = 60.0           # the reservation an acting call takes by itself
IDLE_S = 600.0           # one that was asked for ends this long after its last call ...
RESERVE_MIN = 120.0      # ... or at its limit: this many minutes unless told
RESERVE_MAX_MIN = 24 * 60.0
RESERVED_PER_TOKEN = 32  # lines one token reserves at once (by asking for it)
ANSWER_S = 120.0         # a person's answer: none within this long is no
APPROVED_S = 120.0       # "once" waits this long for the call it was asked for
DENIED_S = 60.0          # the same action is not asked for again this soon after a no
NO_S = 60.0              # after a person's no the token asks for nothing on that line this long,
NOS_S = 600.0            # ... and this long after NOS_IN_ROW of them with no yes in between
NOS_IN_ROW = 3
NOES_S = 3600.0          # a no counts among the next ones this long
NOS_KEPT = 1024          # (token, line) pairs a no is remembered of
OVER_S = 600.0           # an answered question is remembered this long,
OVER_KEPT = 200          # ... at most this many
SHOWN_S = 15.0           # it stays on the page this long, so that nothing moves there at once
LATE_S = 60.0            # ... and this long after somebody else answered it too
SHOWN_MAX = 10
GRANT_S = 900.0          # "for 15 minutes"
WAIT_MAX_S = 60.0        # the longest wait of one call (a proxy cuts longer requests)
ASKS_PER_TOKEN = 3       # requests waiting for an answer
ASKS_MAX = 30
HELD_CALLS = 64           # actions of the last minute a short reservation remembers
ASK_DATA_MAX = 4096      # nobody can look through more bytes than that before saying yes
TEXT_MAX = 200           # `what` of an action, a reservation's reason
DETAIL_MAX = 4000
ACTIVITY_KEPT = 200      # what was done, by assistant tokens and about them
NOT_DONE_KEPT = 100      # what was only asked for or refused
JOBS_KEPT = 1000         # ended jobs whose token is remembered (owns_job)
ACTED_LOOK = 64          # so many lines with a person's action: those of long ago are forgotten
UP_S = 3.0               # a restarted line may take this long to run,
UP_LOOK_S = 10.0         # ... and is looked at this long for what became of it
SWEEP_S = 2.0
STOP_WAIT_S = 2.0        # settled(): for a stopped job or call to let go of the port
CALL_LOOK_S = 0.5        # how often a call under way looks whether its token's time is over
AUDIT_MAX = 300          # audit records of actions one by one in AUDIT_WINDOW_S, then counted
AUDIT_WINDOW_S = 600.0
AUDIT_REPEAT_S = 600.0   # the same action of a token again: counted, not recorded each time

ONCE, WHILE, NOT = ANSWERS = ("once", "15min", "no")
# the rights as the refusals name them
_DOING = {SEND: "send to", CONTROL: "switch the control lines of", RUN: "run saved commands on",
          RESTART: "restart", READ: "read"}
# a writer (bridge.MappingRunner.inputs) that is an assistant token's call or job
_BY_TOKEN = re.compile(r"(?:assistant |exchange \(|.* \(job [0-9a-f]+, )(?:.* \()?"
                       r"assistant-token:[^()]{1,64}\)*", re.S)
_TOKEN_LABEL = re.compile(r"(?:.* \()?assistant-token:[^()]{1,64}\)?", re.S)   # (its audit label)


class Refused(Exception):
    """An action that may not go on. `code`: paused, kept_off, no_right, act_ended, taken_over,
    reserved, in_use (another client wrote a moment ago; without a `retry_s`: somebody's job runs
    there), waiting (a person has not answered yet: the same call again joins), denied, revoked,
    changed (the line is connected to something else now), limit (also after a person's no),
    too_long (nobody could look through it). `text`: English, for the caller to act on; `holder`:
    who has the line;
    `retry_s`: when to try again (0: not by waiting); `left_s` (waiting): how long a person
    still has to answer."""

    def __init__(self, code: str, text: str, *, holder: str = "", retry_s: float = 0.0,
                 approval: str = "", left_s: float = 0.0) -> None:
        super().__init__(text)
        self.code, self.text, self.holder = code, text, holder
        self.retry_s, self.approval, self.left_s = retry_s, approval, left_s


class NotSaved(Exception):
    """The desk did what it was told, but config.json could not be written (`why`): a restart
    forgets it."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


@dataclass(frozen=True)
class Action:
    """What is about to happen, for the approval, the audit log and the last actions. `what`:
    a short English sentence without secrets of ours ("send 12 bytes"); `data`: the exact bytes
    ("": none), shown to who approves; `detail`: anything else that makes it another action (all
    of it is part of digest()). `also`: further rights it needs (a reset that answers the boot
    prompt also sends): `what` says all of it, and one yes is one to all of it. A run of
    something saved: `item`, its id in the library, and `version`, which stands for all of it
    where `detail` has only a part: a yes is for the item as it was then. `asks`: what it also
    does without needing that right (a saved sequence that resets the device needs only "run"):
    where the token asks first for that, this is asked too."""
    right: str
    what: str
    data: bytes = b""
    detail: str = ""
    also: tuple[str, ...] = ()
    item: str = ""
    version: str = ""
    asks: tuple[str, ...] = ()

    @property
    def rights(self) -> tuple[str, ...]:
        return (self.right, *self.also)

    @property
    def kinds(self) -> tuple[str, ...]:
        """All it does, whether it needs that right or not."""
        return tuple(dict.fromkeys((*self.rights, *self.asks)))

    def digest(self) -> str:
        h = hashlib.sha256()
        for part in (self.right.encode(), self.what.encode("utf-8", "backslashreplace"),
                     self.data, self.detail.encode("utf-8", "backslashreplace"),
                     *(right.encode() for right in self.also),
                     *(f"{self.item} {self.version}".encode(),) * bool(self.version)):
            h.update(len(part).to_bytes(8, "big") + part)
        return h.hexdigest()


@dataclass(frozen=True)
class Reservation:
    line: str
    token_id: str
    label: str           # the audit label
    reason: str
    since: float         # epoch seconds
    until: float         # ends then at the latest
    idle_s: float        # or this long after its last call
    name: str = ""       # the token's name
    short: bool = False  # taken by an acting call, not asked for


WAITING, APPROVED, USED, DENIED, EXPIRED, WITHDRAWN = (
    "waiting", "approved", "used", "denied", "expired", "withdrawn")


@dataclass(eq=False)
class Approval:
    """A request for a person's yes: `what`, `data` and `detail` are what the caller will do,
    and nothing else is done with the answer. `right`: the kind it is shown as, and the only one
    "for 15 minutes" allows from then on (of an action that needs more than one: the first that
    has no yes yet). Times: epoch seconds (`asked`, `until`)."""
    id: str
    token_id: str
    name: str            # the token's name
    label: str           # its audit label
    user: str            # its account ("": none)
    line: str
    line_name: str
    action: Action
    ip: str
    asked: float
    until: float
    deadline: float      # (the desk's clock)
    digest: str
    right: str
    n: int               # its place among all (two may be asked in the same moment)
    state: str = WAITING
    by: str = ""         # who answered
    answered: float = 0.0   # (the desk's clock)
    caller: Optional[asyncio.Event] = field(default=None, repr=False)   # the call that waits
    why: Optional[Refused] = field(default=None, repr=False)   # (withdrawn: what ended it)
    # once it waits no more (Desk.answered, Desk.questions):
    answer: str = ""        # one of ANSWERS ("": nobody's, it ended without one)
    at: float = 0.0         # when (epoch)
    went: Optional[bool] = None   # after a yes: did it go out (None: not known yet)
    shown: float = 0.0      # until when the page has it (the desk's clock)
    kept: float = 0.0       # until when it is remembered
    # what became of it (Desk.done), from the call that took the yes: `took`, its action
    took: Optional[Action] = field(default=None, repr=False)
    did: float = 0.0        # when that was first told (the desk's clock)
    outcome: str = ""       # as the last actions have it
    fate: Optional[Fate] = None
    down: str = ""          # restarted, but it doesn't run: why

    def settle(self, state: str, now: float, by: str = "") -> None:
        self.state, self.answered = state, now
        if not self.answer or not self.by:
            self.by = by
        if self.caller is not None:
            self.caller.set()


@dataclass(frozen=True)
class Fate:
    """What became of an action that went out, where "it went out" would say too much: `sent` of
    `of` `unit`s ("byte", "frame", "ms") did; `unsure`: nobody knows whether any did; `cut`: it
    was ended before its end; `no_reply`: all but the reply, as what that waits for never came."""
    sent: int = 0
    of: int = 0
    unit: str = ""
    unsure: bool = False
    cut: bool = False
    no_reply: bool = False


@dataclass(frozen=True)
class AskPause:
    """A token that asks for nothing on a line now, after a person's no (or several)."""
    token_id: str
    name: str
    line: str
    line_name: str
    again: float         # when it may ask again (epoch)
    noes: int            # how many there were in a row


@dataclass(frozen=True)
class _Noes:
    n: int               # in a row; those to questions that waited together are one
    last: float          # when the last was given (the desk's clock)
    until: float         # nothing is asked until then
    again: float         # ... the same, epoch
    upto: int            # the last question there was at the first no of these


@dataclass
class Activity:
    """One of the last actions (the page, GET /api/v1/assistants). `result`: done, not_done, asked,
    approved, denied, expired, refused:<code>, reserved, released, taken_over, changed, paused,
    resumed, kept_off, let_on, ask_again, ended; `count`: that many in a row, `at`: the last of them, `n`: its
    place among all."""
    at: float
    name: str
    label: str
    line: str
    line_name: str
    what: str
    result: str
    by: str = ""
    data: bytes = b""
    count: int = 1
    n: int = 0


class LastActions:
    """The last actions, the newest last. What was done (and what people did about it) is kept
    apart from what was only asked for or refused: an assistant that tries again and again
    pushes nothing out that happened."""

    DONE = frozenset(("done", "approved", "denied", "taken_over", "changed", "paused", "resumed",
                      "kept_off", "let_on", "ask_again"))

    def __init__(self) -> None:
        self._done: deque[Activity] = deque(maxlen=ACTIVITY_KEPT)
        self._not: deque[Activity] = deque(maxlen=NOT_DONE_KEPT)
        self._n = 0

    def add(self, a: Activity) -> None:
        """One more, or once more what was the last of its kind."""
        self._n += 1
        kept = self._done if a.result in self.DONE else self._not
        last = kept[-1] if kept else None
        if last is not None and (last.label, last.line, last.what, last.result, last.by,
                                 last.data) == (a.label, a.line, a.what, a.result, a.by, a.data):
            last.at, last.count, last.n = a.at, last.count + 1, self._n
            return
        a.n = self._n
        kept.append(a)

    def clear(self) -> None:
        self._done.clear()
        self._not.clear()

    def __len__(self) -> int:
        return len(self._done) + len(self._not)

    def __iter__(self) -> Iterator[Activity]:
        return iter(sorted([*self._done, *self._not], key=lambda a: a.n))

    def __reversed__(self) -> Iterator[Activity]:
        return reversed(list(self))

    def __getitem__(self, i: int) -> Activity:
        return list(self)[i]


@dataclass(frozen=True)
class AtWork:
    """A line an assistant token has now: by a reservation, by running jobs, or both."""
    line: str
    line_name: str
    name: str            # the token's
    label: str
    reservation: Optional[Reservation]
    jobs: int


@dataclass
class _Held:
    """A reservation on the desk's clock."""
    token_id: str
    name: str
    label: str
    reason: str
    since: float
    until: float         # (epoch)
    ends: float          # (the desk's clock)
    last: float
    idle_s: float
    short: bool
    # of a short one: until when each action let go in the last SHORT_S keeps it, and a job
    calls: list[float] = field(default_factory=list)
    job: float = 0.0
    last_minute: bool = False   # its limit came while a call ran: that one may finish


class _Span:
    """A token's time on a line, from its first action there until something ends it."""

    __slots__ = ("token_id", "ended")

    def __init__(self, token_id: str) -> None:
        self.token_id = token_id
        self.ended: Optional[Refused] = None


@dataclass(eq=False)
class Turn:
    """What permit() (or reading()) let a call do: `rights` on `line`, for `token`. Something may
    take it from the call at any time, for good: `ended` says what, for whoever asks lost()."""
    token: AssistantToken
    line: str
    rights: tuple[str, ...]
    reads: bool
    target: str          # what the line was connected to (Desk._target)
    span: _Span = field(repr=False)
    ended: Optional[Refused] = None


@dataclass(eq=False)
class _Running:
    """What a call does with its turn now: `over` is done when it has ended, `stop` ends it."""
    turn: Turn
    over: asyncio.Future[Any]
    stop: Callable[[], object]
    told: bool = False   # stop() was called


class _Line:
    """What assistant tokens have on one line; gone when it holds nothing."""

    __slots__ = ("held", "asks", "grants", "jobs", "calls", "spans", "target")

    def __init__(self, target: str = "") -> None:
        self.held: Optional[_Held] = None
        self.asks: dict[tuple[str, str], Approval] = {}     # (token id, digest)
        self.grants: dict[tuple[str, str], float] = {}      # (token id, right) -> its end
        self.jobs: dict[tuple[str, str], str] = {}          # (kind, job id) -> token id
        self.calls: set[_Running] = set()                   # those that act
        self.spans: dict[str, _Span] = {}                   # token id -> its time here
        self.target = target                                # (Desk._target)

    def __bool__(self) -> bool:
        return bool(self.held or self.asks or self.grants or self.jobs or self.calls)


class _Acted:
    __slots__ = ("at", "who", "how")

    def __init__(self, at: float, who: str, how: str) -> None:
        self.at, self.who, self.how = at, who, how


@dataclass(eq=False)
class KeptOff:
    by: str              # who said so ("": before ser2netweb was started)
    until: int           # epoch seconds, 0: until it is switched on again
    ends: float          # (the desk's clock)


def _plain(value: Any, limit: int = TEXT_MAX) -> str:
    from .web.routes.common import plain_text   # (here: the web layer imports this package)
    return plain_text(value, limit)


def _changed() -> Refused:
    return Refused("changed", "The line was changed: it is connected to something else, or with "
                              "other settings. Look at it again, then ask anew.", retry_s=1.0)


def _withdrawn() -> Refused:
    return Refused("revoked", "A person changed this assistant token meanwhile. Look again at what "
                              "you may do, then ask again.", retry_s=1.0)


def _span(seconds: float) -> str:
    """A time to wait, for a refusal."""
    s = max(1, int(seconds + 0.999))
    return f"{s} s" if s < 120 else f"{(s + 59) // 60} min"


def shown_bytes(data: bytes) -> str:
    """Bytes as one line of ASCII that says exactly what they are: printable characters as
    they are (a backslash doubled), the others as \\r, \\n, \\t or \\xNN; so are the spaces it
    begins and ends with, which nobody would see."""
    names = {0x0d: "\\r", 0x0a: "\\n", 0x09: "\\t", 0x5c: "\\\\"}
    first, last = len(data) - len(data.lstrip(b" ")), len(data.rstrip(b" "))
    return "".join(names.get(b) or (chr(b) if 0x20 < b < 0x7f or b == 0x20 and first <= i < last
                                    else f"\\x{b:02x}") for i, b in enumerate(data))


def shown_text(text: str) -> str:
    """A text of an assistant for who decides about it: every letter as it is, and whatever would
    not be seen, or would change the order the rest is seen in (control and format characters,
    line separators), written out as \\uXXXX. Line breaks stay."""
    import unicodedata
    return "".join(c if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Zl",
                                                                     "Zp", "Cn")
                   else f"\\u{ord(c):04x}" for c in text)


# the console's jobs as the refusals name them (sequences.jobs.Job.kind)
_JOBS = {"sequence": "The sequence", "command": "The command", "repeat": "The repeating command",
         "transfer": "The file transfer", "program": "The program"}

def source_label(token: AssistantToken) -> str:
    """The `source` an assistant token's own writes have (runner.serial_write)."""
    return f"assistant {token.audit_label}"


class Desk:
    """One per AppState (state.desk). `clock`: a monotonic clock (tests)."""

    def __init__(self, state: AppState, clock: Callable[[], float] = time.monotonic) -> None:
        self.state = state
        self._now = clock
        self._lines: dict[str, _Line] = {}
        self._acted: dict[str, _Acted] = {}
        self._off: dict[str, KeptOff] = {}      # said since the start (config.json has them too)
        self._pause_now = False                 # paused, whether it could be saved or not
        self._pauses = 0
        self._ended: OrderedDict[tuple[str, str], str] = OrderedDict()   # jobs: their token
        self._stopping: dict[str, set[asyncio.Future[Any]]] = {}   # line -> what was told to stop
        self._reading: set[_Running] = set()    # the calls under way that only read
        self._tasks: set[asyncio.Task[Any]] = set()
        self._timer: Optional[asyncio.TimerHandle] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self.unfinished = Unfinished(state)   # half a command that a cut write left
        self.activity = LastActions()
        self._over: OrderedDict[str, Approval] = OrderedDict()   # ended questions, by their id
        self._asked = 0   # how many questions there were
        self._noes: dict[tuple[str, str], _Noes] = {}   # (token id, line): a person said no
        self._acted_look = ACTED_LOOK
        from .state import RepeatRecords   # (it imports this module)
        self.records = RepeatRecords(
            lambda *a, **kw: self.state.audit(*a, **kw), AUDIT_MAX, AUDIT_WINDOW_S,
            AUDIT_REPEAT_S, "assistant_actions", "actions of assistant tokens")

    # ---------------------------------------------------------------- start and stop
    def open(self) -> None:
        self._closed = False

    def close(self) -> None:
        """ser2netweb stops: every call that waits gets its answer now; the audit records only
        counted so far are written."""
        self._closed = True
        for line in list(self._lines):
            self._end_line(line, "closed", "ser2netweb")
        self._end_reading()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.records.flush()

    # ---------------------------------------------------------------- the gate
    async def permit(self, token: AssistantToken, line: str, action: Action, *, ip: str = "",
                     wait_s: float = 0.0, record: bool = True) -> Turn:
        """Returns when the action may go on now (audited, the line reserved for a moment);
        raises Refused. Waits up to `wait_s` for a person where the right is "ask". The caller
        acts at once after it, with the Turn it gets (during(), lost()); what holds the port
        meanwhile is the caller's to handle. `record` False: the caller tells what became of it
        (done()), and that is recorded."""
        ends, target = self._now() + min(max(0.0, wait_s), WAIT_MAX_S), self._target(line)
        asked: Optional[Approval] = None
        try:
            while True:
                for right in action.rights:
                    live = self._may(token, line, right)
                if self._target(line) != target:
                    raise _changed()
                ask = self._consent(live, line, action, ip)
                if ask is None:
                    break
                asked = ask
                await self._answer(ask, ends)
        except Refused as e:
            if asked is None or e.code != "denied":   # (else: its answer is noted)
                self._refusal(token, line, action, e)
            raise
        # (nothing is awaited from the last look on: the caller goes on with what is so now)
        self._hold(live, line)
        if record:
            self.done(live, line, action, ip=ip)
        span = self._at(line).spans.setdefault(live.id, _Span(live.id))
        return Turn(live, line, action.rights, False, target, span)

    def done(self, token: AssistantToken, line: str, action: Action, outcome: str = "", *,
             went: bool = True, right: str = "", ip: str = "", fate: Optional[Fate] = None
             ) -> None:
        """Writes down an action permit() let go, in the audit log and the last actions.
        `outcome`: what became of it, `went` False: nothing of it was done (so it doesn't keep
        the line any longer); `right`: the one this part of it used ("": each it needed);
        `fate`: when not all of it went out, or nobody knows."""
        if not went:
            self._let_go(token.id, line)
        if (ask := self._asked_for(token.id, line, action)) is not None:
            ask.took, ask.did = action, ask.did or self._now()
            ask.went = went or bool(ask.went)   # (a part of it did)
            ask.outcome, ask.fate = _plain(outcome), fate or ask.fate
        what = _plain(action.what) + (f": {_plain(outcome)}" if outcome else "")
        self._note(token.name, token.audit_label, line, what, "done" if went else "not_done",
                   data=action.data)
        for used in (right,) if right else action.rights:
            self.records.note(ip, token.audit_label, f"assistant_{used}",
                              f"{self.line_name(line) or line}: {what}",
                              key=(token.id, line, action.digest(), used, outcome))

    def _asked_for(self, token_id: str, line: str, action: Action) -> Optional[Approval]:
        """The remembered question whose yes the call with `action` took."""
        if not self._over:
            return None
        key = (token_id, line, action.digest())
        ask = next((a for a in reversed(self._over.values()) if a.answer in (ONCE, WHILE)
                    and (a.token_id, a.line, a.digest) == key), None)
        return ask if ask is not None and (ask.took is None or ask.took is action) else None

    def cut(self, token: AssistantToken, line: str, action: Action, fate: Fate = Fate(cut=True)
            ) -> None:
        """What done() was told went out was ended before its end (or as `fate` says)."""
        ask = self._asked_for(token.id, line, action)
        if ask is not None and ask.went and ask.fate is None:
            ask.fate = fate

    def token(self, token_id: str) -> Optional[AssistantToken]:
        """The token as config.json has it now."""
        return next((t for t in self.state.config.assistant_tokens if t.id == token_id), None)

    def token_problem(self, token_id: str) -> Optional[Refused]:
        """Why an assistant token may do nothing at all now (all of them paused, it is gone, or
        aitokens.stopped says why), or None."""
        if self._closed:
            # (no "try again" in the text: a call that had sent something is told this too)
            return Refused("paused", "ser2netweb is stopping.", retry_s=60.0)
        if self.paused:
            return Refused("paused", "A person paused all assistants. Do not try again: tell "
                                     "the person you work for.")
        token = self.token(token_id)
        if token is None:
            return Refused("revoked", "This assistant token was revoked.")
        stop = aitokens.stopped(self.state, token)
        if stop is None:
            return None
        if stop.code == "paused":
            return Refused("paused", "A person paused this assistant token. Do not try again: tell "
                                     "the person you work for.")
        said = stop.text[:1].upper() + stop.text[1:] + "."
        return Refused("revoked", said, retry_s=5.0 if stop.status == 503 else 0.0)

    def _open_to(self, token_id: str, line: str, right: str = "") -> AssistantToken:
        """The token as it is now when it may do `right` ("": anything but reading) on the line
        and nobody keeps it off; raises Refused. A line it doesn't have is refused as one that
        doesn't exist is."""
        self._look_at(line)
        if (problem := self.token_problem(token_id)) is not None:
            raise problem
        live = self.token(token_id)
        if live is None:   # (token_problem said it already)
            raise Refused("revoked", "This assistant token was revoked.")
        if not live.has_line(line) or not self.line_name(line):
            raise Refused("no_right", "This token has no such line.")
        if not (live.may(line, right) if right else live.acts_on(line)):
            raise Refused("no_right", f"This token may not {_DOING.get(right, 'act on')} this "
                                      "line. A person can change that where the token was made.")
        off = self.kept_off(line)
        if off is not None:
            left = off.ends - self._now() if off.until else 0.0
            raise Refused("kept_off", "A person keeps assistants off this line" + (
                f" for {_span(left)} more." if off.until else " until they say otherwise."),
                retry_s=left)
        if live.act_ended():
            raise Refused("act_ended", "The time this token may act in is over: it may still "
                                       "read. A person can give it more time.")
        acted = self._acted.get(line)
        if acted is not None and (left := acted.at + PERSON_S - self._now()) > 0:
            who = "" if acted.who.startswith("(no login)") else _plain(acted.who, 64)
            who = who or "A person"
            raise Refused("taken_over", f"{who} works on this line now. Wait {_span(left)}, then "
                                        "look at its latest output before you go on.",
                          holder=who, retry_s=left)
        other = self._other(live.id, line)
        if other is not None:
            label, left = other
            raise Refused("reserved", f"{label} works on this line. Leave it, or try again in "
                                      f"{_span(left)}.", holder=label, retry_s=left)
        return live

    def _may(self, token: AssistantToken, line: str, right: str) -> AssistantToken:
        """Everything permit() looks at before a person is asked; raises Refused."""
        live = self._open_to(token.id, line, right)
        if (busy := self.in_use(line, right)) is not None:
            raise busy
        return live

    def leftover(self, token: AssistantToken, line: str, action: Action, data: bytes) -> str:
        """For a call that is about to send `data` to a device's prompt, before permit() and right
        after it: what half a command there makes it wait for, once (unfinished.look; "": go on).
        Nothing while permit() would refuse it anyway: that says why then."""
        try:
            for right in action.rights:
                self._may(token, line, right)
        except Refused:
            return ""
        return self.unfinished.look(line, token.audit_label, data)

    def _other(self, token_id: str, line: str) -> Optional[tuple[str, float]]:
        """The other assistant token that has the line (its label, how long at the longest)."""
        held = self._held(line)
        if held is not None and held.token_id != token_id:
            left = held.ends - self._now()
            return held.label, left if held.short else min(left, held.last + held.idle_s
                                                           - self._now())
        at = self._lines.get(line)
        for owner in self._at_it(at) if at is not None else ():
            if owner != token_id:
                other = self.token(owner)
                return (other.audit_label if other is not None else "Another assistant"), SHORT_S
        return None

    def _at_it(self, at: _Line) -> list[str]:
        """The tokens whose jobs and calls run on the line now (one for each of them)."""
        return [owner for job, owner in at.jobs.items() if self._runs(*job)] \
            + [call.turn.token.id for call in at.calls if not call.over.done()]

    def in_use(self, line: str, right: str = "") -> Optional[Refused]:
        """Somebody else (_client_wrote, _runs_there) works on the line: nothing goes in between.
        permit() looks at it first, a call that writes more than once before each of them, and one
        that restarts the line right before it does (`right`: RESTART, which ends more)."""
        for what, who in self._runs_there(line, right):
            who = "a person" if who.startswith("(no login)") else _plain(who, 64)
            return Refused("in_use", f"{what}{f' (started by {who})' if who else ''}. Leave the line "
                                     "alone until that has ended, or ask the person you work for.",
                           holder=who or "Another client")
        wrote = self._client_wrote(line)
        if wrote is None:
            return None
        who, ago = wrote
        return Refused("in_use", f"Another client wrote to this line {ago:.0f} s ago. Look at "
                                 "its output, then try again.", holder=who,
                       retry_s=max(0.1, CLIENT_S - ago))

    def _runs_there(self, line: str, right: str) -> Iterator[tuple[str, str]]:
        """What runs on the line that no assistant token started, and who did: the jobs of the
        console and of the bus, what else holds the port, a lent adapter. (Another assistant
        token's: _other.) RESTART: also what an action beside it leaves alone, but would end with the line:
        what only listens (a recording), periodic frames and simulations of a bus's page."""
        ident = line[2:]
        if line.startswith("m-"):
            for job in self.state.sequences.running_on(ident):
                # (`rest`: a person's account may be called anything)
                if not (job.who.rest and _TOKEN_LABEL.fullmatch(job.who.label)):
                    yield (f"{_JOBS.get(job.kind, 'A job')} “{_plain(job.title, 80)}” runs on this "
                           "line", job.who.label)
            hold = getattr(self.state.supervisor.get_runner(ident), "writer_hold", None)
            if hold is not None and not _BY_TOKEN.fullmatch(hold.label):
                yield f"Another client has the port now ({_plain(hold.label, 120)})", ""
            return
        for can in self.state.can.jobs.jobs(ident):
            who = can.starter.label if can.starter is not None else can.user
            if not can.finished and (can.transmits or can.configures or right == RESTART):
                yield f"A job runs on this CAN bus: {_plain(can.kind, 40)} {can.id}", who
        lease = self.state.can.lend.lease(ident)
        if lease is not None:
            yield "The adapter of this CAN bus is lent out", lease.user
        for who in self.state.can.senders(ident) if right == RESTART else ():
            yield "Frames are sent again and again on this CAN bus", who

    def _client_wrote(self, line: str) -> Optional[tuple[str, float]]:
        """Who but an assistant token wrote to the device in the last CLIENT_S, and how long ago
        (a serial line's; bridge.MappingRunner.inputs leaves the poll string out). A person's
        web console is not looked at here: what is typed there is person_acted's, and the
        terminal's own answers to the device (the cursor's position, ...) are nobody's act."""
        if not line.startswith("m-"):
            return None
        runner = self.state.supervisor.get_runner(line[2:])
        inputs = getattr(runner, "inputs", None)
        if not isinstance(inputs, dict):
            return None
        for who, at in reversed(list(inputs.items())):
            ago = self._now() - at
            if ago >= CLIENT_S:   # (the newest is last)
                return None
            if not (_BY_TOKEN.fullmatch(who) or who.startswith("web console ")):
                return who, max(0.0, ago)
        return None

    # ---------------------------------------------------------------- a person's yes
    def withdraw(self, token_id: str, line: str, action: Action) -> None:
        """The client took back the call that asks for `action`: nobody has to answer any more,
        and a yes it didn't use is gone. (A no stays.)"""
        at, key = self._lines.get(line), (token_id, action.digest())
        ask = at.asks.get(key) if at is not None else None
        if at is None or ask is None or ask.state not in (WAITING, APPROVED):
            return
        del at.asks[key]
        self._settle(ask, WITHDRAWN)
        self._note(ask.name, ask.label, line, _plain(action.what) + ": taken back by the client",
                   "not_done", data=action.data)
        self._tidy(line)

    def _needs(self, token: AssistantToken, line: str, action: Action) -> list[str]:
        """The kinds of an action a person has to say yes to (and has not, for 15 minutes)."""
        at, now = self._lines.get(line), self._now()
        return [r for r in action.kinds if token.may(line, r) == ASK
                and (at is None or at.grants.get((token.id, r), 0.0) <= now)]

    def _consent(self, token: AssistantToken, line: str, action: Action,
                 ip: str) -> Optional[Approval]:
        """None: the action needs no yes, or has one (used up here); else the request to wait
        for. Raises Refused: denied, limit."""
        needs = self._needs(token, line, action)
        if not needs:
            return None
        now = self._now()
        at = self._lines.get(line)
        key = (token.id, action.digest())
        if at is not None:
            ask = at.asks.get(key)
            if ask is not None:
                self._age(ask)
                if ask.state == APPROVED and now - ask.answered < APPROVED_S:
                    del at.asks[key]
                    self._settle(ask, USED)
                    return None
                if ask.state == WAITING:
                    return ask
                left = ask.answered + DENIED_S - now
                if ask.state in (DENIED, EXPIRED) and left > 0:
                    raise Refused("denied", (
                        "A person said no to this action. Do not try it another way: tell the "
                        "person you work for." if ask.state == DENIED else
                        f"Nobody answered within {_span(ANSWER_S)}, which counts as no."),
                        approval=ask.id, retry_s=left if ask.state == EXPIRED else 0.0)
                del at.asks[key]
        noes = self._noes.get((token.id, line))
        if noes is not None and noes.until > now:
            raise Refused("limit", "A person said no to this token on this line"
                          + (f" {noes.n} times in a row" if noes.n >= NOS_IN_ROW else "")
                          + ". Do not ask again and do not try it another way: tell the person you "
                            "work for.", retry_s=noes.until - now)
        if len(action.data) > ASK_DATA_MAX:
            raise Refused("too_long", f"A person has to look at this first: at most {ASK_DATA_MAX} "
                                      "bytes at once. Send it in parts.")
        if len(action.detail) > DETAIL_MAX:
            raise Refused("too_long", "A person has to look at this first, and it is too long for "
                                      f"that: at most {DETAIL_MAX} characters.")
        waiting = [a for a in self.approvals() if a.state == WAITING]
        if len(waiting) >= ASKS_MAX or \
                sum(a.token_id == token.id for a in waiting) >= ASKS_PER_TOKEN:
            raise Refused("limit", "Other actions still wait for a person's answer: wait for "
                                   "those first.", retry_s=min(a.deadline for a in waiting) - now)
        wall = time.time()
        self._asked += 1
        ask = Approval(secrets.token_hex(8), token.id, token.name, token.audit_label, token.user,
                       line, self.line_name(line), action, ip, wall, wall + ANSWER_S,
                       now + ANSWER_S, key[1], needs[0], self._asked)
        self._at(line).asks[key] = ask
        self._note(token.name, token.audit_label, line, _plain(action.what), "asked",
                   data=action.data)
        return ask

    def _settle(self, ask: Approval, state: str, by: str = "", at: Optional[float] = None
                ) -> None:
        """What becomes of a request (`at`: when, the desk's clock). It is remembered from the
        first time on."""
        now = self._now()
        ask.settle(state, now if at is None else at, by)
        if state == WITHDRAWN:   # (nobody took it, whatever the answer was)
            ask.went = False
        if ask.kept:
            return
        ask.at, ask.shown, ask.kept = time.time(), now + SHOWN_S, now + OVER_S
        self._over[ask.id] = ask
        for old in [k for k, a in self._over.items() if now >= a.kept]:
            del self._over[old]
        if len(self._over) > OVER_KEPT:   # (the oldest that nobody answered goes first)
            del self._over[next((k for k, a in self._over.items() if not a.answer),
                                next(iter(self._over)))]

    def _age(self, ask: Approval) -> None:
        """No answer in time is a no."""
        if ask.state != WAITING or self._now() < ask.deadline:
            return
        self._settle(ask, EXPIRED, at=ask.deadline)
        what = _plain(ask.action.what)
        self._note(ask.name, ask.label, ask.line, what, "expired", data=ask.action.data)
        self.state.audit(ask.ip, "assistant_unanswered", f"{self.name_of(ask)}: {what}: nobody "
                         f"answered within {_span(ANSWER_S)}, so it was not done", user=ask.label)

    def name_of(self, ask: Approval) -> str:
        """The name of a request's line now, or the last it had."""
        return self.line_name(ask.line) or ask.line_name

    async def _answer(self, ask: Approval, ends: float) -> None:
        """Wait until `ask` is answered or withdrawn, its time is over, or `ends` (Refused:
        waiting). The caller looks at everything again."""
        newest, left = True, min(ask.deadline, ends) - self._now()
        if left > 0:
            mine = asyncio.Event()
            before, ask.caller = ask.caller, mine
            if before is not None:   # (the same call again: this one takes the answer)
                before.set()
            try:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncwait.wait_for(mine.wait(), left)
            finally:
                newest = ask.caller is mine
                if newest:
                    ask.caller = None
        now = self._now()
        left = max(0.0, ask.deadline - now)
        if not newest or ask.state == USED:
            raise Refused("waiting", "The same action was asked for again meanwhile: that call "
                                     "goes on with it, this one ended.", approval=ask.id,
                          left_s=left)
        if ask.state == WITHDRAWN:
            raise ask.why or _withdrawn()
        if ask.state == WAITING and now >= ends and left > 0:
            raise Refused("waiting", f"A person has to approve this and has not answered yet "
                                     f"({_span(left)} left). Make the same call again to go on "
                                     "waiting.", approval=ask.id, retry_s=1.0, left_s=left)

    def approvals(self) -> list[Approval]:
        """Every request the desk has, also the answered ones it still remembers."""
        return [a for at in self._lines.values() for a in at.asks.values()]

    def waiting(self) -> list[Approval]:
        """The requests a person can answer now, the oldest first."""
        now = self._now()
        return sorted((a for a in self.approvals()
                       if a.state == WAITING and now < a.deadline), key=lambda a: a.n)

    def questions(self) -> list[Approval]:
        """What the page shows: the requests that wait, and those that waited until a moment ago
        where they stood; the oldest first, so that a new one never moves the others."""
        self._look_at_restarts()
        now = self._now()
        over = [a for a in self._over.values() if now < a.shown][-SHOWN_MAX:]
        return sorted([*self.waiting(), *over], key=lambda a: a.n)

    def answered(self, approval_id: str) -> Optional[Approval]:
        """A request somebody answered in the last OVER_S: `answer`, `by`, `at`, `went`, `outcome`,
        `fate`, `down`."""
        self._look_at_restarts()
        ask = self._over.get(approval_id)
        return ask if ask is not None and ask.answer and self._now() < ask.kept else None

    def answer(self, approval_id: str, answer: str, who: str, ip: str = "",
               right: str = "") -> str:
        """A person's answer (ANSWERS) to a request: "" when it counts, else why not: "gone"
        (no such request any more), "answered" (somebody was first: answered()), "changed" (`right`,
        the kind who answers was shown, is no longer the one 15 minutes would be for: another
        answer covered it meanwhile)."""
        if answer not in ANSWERS:
            raise ValueError(answer)
        now = self._now()
        ask = next((a for a in self.approvals() if a.id == approval_id), None)
        if ask is not None:
            self._look_at(ask.line)   # (it may be withdrawn by that)
            self._age(ask)
        if (first := self.answered(approval_id)) is not None:
            first.shown = max(first.shown, now + LATE_S)   # (who was late sees what became of it)
            return "answered"
        if ask is None or ask.state != WAITING:
            return "gone"
        if answer == WHILE and right and right != ask.right:
            return "changed"
        at, right = self._lines[ask.line], ask.right
        what = _plain(ask.action.what)
        ask.answer = answer
        self._settle(ask, DENIED if answer == NOT else APPROVED, who)
        self._count_no(ask, answer == NOT)
        if answer == WHILE:
            at.grants[(ask.token_id, ask.right)] = now + GRANT_S
            token = self.token(ask.token_id)
            for key, other in list(at.asks.items()):
                if token is None or (other.token_id, other.right) != (ask.token_id, ask.right) \
                        or other.state not in (WAITING, APPROVED):
                    continue
                if needs := self._needs(token, ask.line, other.action):
                    # (it needs a yes to something else too: `ask` has it, for this once)
                    other.right = needs[0]
                else:   # (it covers these too)
                    del at.asks[key]
                    if other is not ask:
                        other.answer = other.answer or WHILE
                        self._settle(other, APPROVED, who)
        self._note(ask.name, ask.label, ask.line, what,
                   "denied" if answer == NOT else "approved", by=who, data=ask.action.data)
        self.state.audit(ip, "assistant_deny" if answer == NOT else "assistant_approve",
                         f"{self.name_of(ask)}: {what}, asked by {ask.label}"
                         + (f"; every “{right}” of it on this line for "
                            f"{_span(GRANT_S)}" if answer == WHILE else ""), user=who)
        return ""

    def _count_no(self, ask: Approval, no: bool) -> None:
        """A person answered a request of this token on this line."""
        now, key = self._now(), (ask.token_id, ask.line)
        was = self._noes.pop(key, None)
        if not no:
            return
        for k in [k for k, x in self._noes.items() if now - x.last >= NOES_S]:
            del self._noes[k]
        if len(self._noes) >= NOS_KEPT:
            del self._noes[min(self._noes, key=lambda k: self._noes[k].until)]
        if was is not None and now - was.last >= NOES_S:
            was = None
        same = was is not None and ask.n <= was.upto   # (it waited when the no before was given)
        n = 1 if was is None else was.n if same else was.n + 1
        pause = NOS_S if n >= NOS_IN_ROW else NO_S
        self._noes[key] = _Noes(n, now, now + pause, time.time() + pause,
                                was.upto if was is not None and same else self._asked)

    def ask_pauses(self, line: str = "") -> list[AskPause]:
        """The tokens that ask for nothing now after a person's no, on `line` or on every one."""
        now, out = self._now(), []
        for (token_id, there), x in self._noes.items():
            token = self.token(token_id) if x.until > now and line in ("", there) else None
            if token is not None and self.line_name(there):
                out.append(AskPause(token_id, token.name, there, self.line_name(there), x.again,
                                    x.n))
        return sorted(out, key=lambda p: (p.again, p.name))

    def ask_again(self, line: str, who: str, ip: str = "", token_id: str = "") -> bool:
        """A person lets the tokens (or only this one) ask on the line again right now, whatever
        they were told no to; False when none has to wait there."""
        pauses = [p for p in self.ask_pauses(line) if token_id in ("", p.token_id)]
        for p in pauses:
            self._forget_noes(line, p.token_id)
            self._note(p.name, "", line, "", "ask_again", by=who)
            self.state.audit(ip, "assistant_ask_again", f"{p.line_name}: {p.name}", user=who)
        return bool(pauses)

    def _forget_noes(self, line: str, token_id: str = "") -> None:
        for key in [k for k in self._noes if k[1] == line and token_id in ("", k[0])]:
            del self._noes[key]
        if (at := self._lines.get(line)) is not None:
            for key in [k for k, a in at.asks.items()
                        if a.state in (DENIED, EXPIRED) and token_id in ("", a.token_id)]:
                del at.asks[key]
            self._tidy(line)

    def _look_at_restarts(self) -> None:
        """Whether a line that a person let restart runs again: that shows only a moment later."""
        now = self._now()
        for ask in self._over.values():
            if ask.went and ask.action.right == RESTART and now - ask.did < UP_LOOK_S:
                ask.down = self._down(ask.line, now - ask.did < UP_S)

    def _down(self, line: str, soon: bool) -> str:
        """Why the line doesn't run ("": it does, or there is none). `soon`: it may still start."""
        status = self.state.supervisor.status if line.startswith("m-") else self.state.can.status
        st = status(line[2:]) or {}
        state = str(st.get("state") or "")
        if state in ("", "running") or soon and state != "error":
            return ""
        return _plain(st.get("last_error") or st.get("link_error") or st.get("error") or state)

    # ---------------------------------------------------------------- reservations
    def reserve(self, token: AssistantToken, line: str, reason: str, minutes: float) -> Reservation:
        """Reserves the line, or renews and changes the token's own reservation. `minutes`: its
        limit (0: RESERVE_MIN, at most RESERVE_MAX_MIN). Raises Refused."""
        live = self._open_to(token.id, line)
        now, wall = self._now(), time.time()
        if not 0 < minutes < float("inf"):   # (also NaN)
            minutes = RESERVE_MIN
        seconds = min(max(1.0, minutes), RESERVE_MAX_MIN) * 60
        mine = self._held(line)
        if (mine is None or mine.short) and sum(
                h.token_id == live.id and not h.short
                for h in map(self._held, list(self._lines)) if h) >= RESERVED_PER_TOKEN:
            raise Refused("limit", f"This token has reserved {RESERVED_PER_TOKEN} lines already: "
                                   "release one first.")
        reason = _plain(reason)
        self._at(line).held = _Held(live.id, live.name, live.audit_label, reason,
                                    mine.since if mine is not None else wall, wall + seconds,
                                    now + seconds, now, IDLE_S, False)
        self._note(live.name, live.audit_label, line, reason, "reserved")
        self.records.note("", live.audit_label, "assistant_reserve",
                          f"{self.line_name(line)}: {_span(seconds)}"
                          + (f", {reason}" if reason else ""), key=(live.id, line, "reserve"))
        got = self.reservation(line)
        if got is None:   # (it was made two lines above)
            raise Refused("limit", "The reservation could not be made.")
        return got

    def release(self, token: AssistantToken, line: str) -> bool:
        """Ends the token's own reservation (its running jobs and calls go on, and keep other
        assistant tokens off the line until they end); False when it has none."""
        held = self._held(line)
        if held is None or held.token_id != token.id:
            return False
        self._lines[line].held = None
        self._tidy(line)
        self._note(held.name, held.label, line, "", "released")
        return True

    def touch(self, token: AssistantToken, line: str) -> None:
        """A call of the token that only reads: a reservation it asked for goes on."""
        held = self._held(line)
        if held is not None and held.token_id == token.id and not held.short:
            held.last = self._now()

    def still_mine(self, token_id: str, line: str) -> bool:
        """Between the steps of a longer action after permit(): nobody ended it meanwhile. (Of
        any call of the token: lost() tells it of one.)"""
        held = self._held(line)
        return held is not None and held.token_id == token_id \
            and self.token_problem(token_id) is None

    def reservation(self, line: str) -> Optional[Reservation]:
        h = self._held(line)
        return None if h is None else Reservation(line, h.token_id, h.label, h.reason, h.since,
                                                  h.until, h.idle_s, h.name, h.short)

    def reservations(self) -> list[Reservation]:
        return sorted((r for r in map(self.reservation, list(self._lines)) if r is not None),
                      key=lambda r: r.since)

    def _held(self, line: str) -> Optional[_Held]:
        """The line's reservation, unless its time is over. A job or a call of its token that
        runs on the line keeps a short one, and one that would end for being idle."""
        at = self._lines.get(line)
        held = at.held if at is not None else None
        if at is None or held is None:
            return None
        now = self._now()
        if now < held.ends and now < held.last + held.idle_s:
            return held
        calls = [c for c in at.calls if c.turn.token.id == held.token_id and not c.over.done()]
        if calls and not held.short and now >= held.ends:   # (its limit, in the middle of an action: it may finish)
            self._note(held.name, held.label, line, "", "ended")
            held.short = held.last_minute = True
            held.last, held.idle_s, held.ends = now, SHORT_S, now + SHORT_S
            held.until = time.time() + SHORT_S
            return held
        if held.last_minute:
            for call in calls:
                self._end_call(call, Refused("act_ended", "The reservation of this line reached "
                                             "its limit, and the minute to finish is over."))
        elif (held.short or now < held.ends) and held.token_id in self._at_it(at):
            held.last = now
            if held.short:
                held.ends = held.job = now + SHORT_S
                held.until = time.time() + SHORT_S
            return held
        at.held = None
        if not held.short:
            self._note(held.name, held.label, line, "", "ended")
        self._tidy(line)
        return None

    def _hold(self, token: AssistantToken, line: str) -> None:
        """An acting call: its token's reservation goes on, or it takes a short one."""
        now = self._now()
        held = self._held(line)
        if held is not None and not held.short:
            held.last = now
            return
        ends = now + SHORT_S
        calls = [t for t in held.calls if t > now][-HELD_CALLS:] if held is not None else []
        self._at(line).held = _Held(
            token.id, token.name, token.audit_label, "", held.since if held else time.time(),
            time.time() + SHORT_S, ends, now, SHORT_S, True, [*calls, ends],
            held.job if held is not None else 0.0)

    def _let_go(self, token_id: str, line: str) -> None:
        """An action permit() let go did nothing: the short reservation it took ends, unless
        another action of the token, or its job, keeps the line."""
        held = self._held(line)
        if held is None or held.token_id != token_id or not held.short or not held.calls:
            return
        held.calls.pop()
        now = self._now()
        held.ends = min(held.ends, max([held.job, *held.calls]))
        held.until = time.time() + max(0.0, held.ends - now)
        self._held(line)   # (over: gone now)

    # ---------------------------------------------------------------- people
    def person_acted(self, line: str, who: str, how: str, ip: str = "") -> None:
        """Somebody typed in the console or acted on the line in the web UI: an assistant that
        has it loses it. Cheap: it is called for every key pressed. (Before the person's own
        action goes on: `await settled(line)` when `stopping(line)`, for the port.)"""
        now = self._now()
        acted = self._acted.get(line)
        if acted is not None:
            acted.at, acted.who, acted.how = now, who, how
        else:
            if len(self._acted) >= self._acted_look:   # (never one that still counts)
                self._acted = {k: a for k, a in self._acted.items() if now - a.at < PERSON_S}
                self._acted_look = max(ACTED_LOOK, 2 * len(self._acted))
            self._acted[line] = _Acted(now, who, how)
        if line in self._lines:
            self._end_line(line, "taken_over", who, how=how, ip=ip)

    async def step_in(self, line: str, who: str, how: str, ip: str = "") -> None:
        """person_acted(), then what its assistant still did has let go of the port."""
        self.person_acted(line, who, how, ip)
        if self.stopping(line):
            await self.settled(line)

    def stopping(self, line: str) -> bool:
        """Is a job or a call that was told to stop still on the line?"""
        return line in self._stopping

    def _wait_for(self, line: str, end: asyncio.Future[Any]) -> None:
        """settled() waits for `end`: until then what was told to stop may have the port."""
        self._stopping.setdefault(line, set()).add(end)

        def gone(done: asyncio.Future[Any]) -> None:
            left = self._stopping.get(line)
            if left is not None:
                left.discard(done)
                if not left:
                    del self._stopping[line]
        end.add_done_callback(gone)

    async def settled(self, line: str, timeout: float = STOP_WAIT_S) -> None:
        """Wait until the jobs and calls told to stop on the line have ended, at most
        `timeout`."""
        tasks = self._stopping.get(line)
        if tasks:
            await asyncio.wait(set(tasks), timeout=timeout)

    def kept_off(self, line: str) -> Optional[KeptOff]:
        """Whether a person keeps assistants off the line. What was said since the start goes by
        the desk's clock, whatever happens to the computer's; what was said before by that one."""
        off, until = self._off.get(line), self.state.config.assistants_kept_off.get(line)
        if off is not None and self._now() < off.ends:
            return off
        if until is None or off is not None and until == off.until:
            return None
        left = until - time.time() if until else float("inf")
        return KeptOff("", until, self._now() + left) if left > 0 else None

    async def keep_off(self, line: str, hours: float, who: str, ip: str = "") -> None:
        """No assistant token acts on the line for `hours`, or (0) until let_on(), also after a
        restart; its reservation and jobs end. At once, whatever becomes of the save
        (NotSaved)."""
        good = not 0 < hours < float("inf")
        seconds = float("inf") if good else min(hours, 24 * 366) * 3600
        self._off[line] = KeptOff(who, 0 if good else math.ceil(time.time() + seconds),
                                  self._now() + seconds)
        self._end_line(line, "kept_off", who, ip=ip)
        self._note("", "", line, "" if good else f"{hours:g} h", "kept_off", by=who)
        self.state.audit(ip, "assistant_keep_off", f"{self.line_name(line) or line}: "
                         + ("until switched on" if good else f"{hours:g} h"), user=who)
        await self._save_kept_off()

    async def let_on(self, line: str, who: str, ip: str = "") -> bool:
        """Ends keep_off(), and the pause after a person's no; False when there was neither."""
        if self.kept_off(line) is None:
            return self.ask_again(line, who, ip)

        def opened() -> None:
            self._forget_noes(line)
            self._note("", "", line, "", "let_on", by=who)
            self.state.audit(ip, "assistant_let_on", self.line_name(line) or line, user=who)
        await self._save_kept_off(line, opened)   # (not saved: they stay off)
        return True

    async def _save_kept_off(self, let_on: str = "", opened: Callable[[], None] = lambda: None
                             ) -> None:
        """config.json has what is kept off now, but for the line `let_on`; not what is over, nor
        a line that is gone. `opened` is called once that line is open: also when the request
        that asked for it is gone, not when it was kept off again meanwhile."""
        cfg, was = self.state.config, self._off.get(let_on)

        async def save() -> None:
            async with self.state.edit_config():
                there, kept = set(self.state.line_keys()), {}
                for line in [*cfg.assistants_kept_off, *self._off]:
                    off = self.kept_off(line)
                    if off is not None and line in there \
                            and not (line == let_on and self._off.get(line) is was):
                        kept[line] = off.until
                cfg.assistants_kept_off = kept
                now = self._now()
                self._off = {k: off for k, off in self._off.items() if k in there
                             and now < off.ends}
            # (before anything else runs: the next save, which may wait for this one, would
            # find the line here and write it back)
            if let_on and self._off.get(let_on) is was:
                self._off.pop(let_on, None)
                opened()
        await self._saved(save())

    def clock_stepped(self) -> None:
        """The computer's clock was set (clockwatch.py): the times until which assistants are kept
        off are others on it now, for the next start too."""
        now, timed = self._now(), [off for off in self._off.values() if off.until]
        for off in timed:
            off.until = math.ceil(time.time() + max(0.0, off.ends - now))

        async def save() -> None:
            with contextlib.suppress(NotSaved):   # (in the log)
                await self._save_kept_off()
        if timed:
            task = asyncio.ensure_future(save())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _saved(self, save: Coroutine[Any, Any, None]) -> None:
        """Run a save to its end, also when the request that asked for it is gone."""
        def done(t: asyncio.Task[None]) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and (e := t.exception()) is not None:
                self.state.log(f"assistants: config.json could not be saved: {e}")
        task = asyncio.ensure_future(save)
        self._tasks.add(task)
        task.add_done_callback(done)
        try:
            await asyncio.shield(task)
        except (OSError, ValueError) as e:   # (ConfigError is a ValueError)
            raise NotSaved(str(e)) from e

    # ---------------------------------------------------------------- all of them
    @property
    def paused(self) -> bool:
        """All assistants are paused (true at once, before the setting is saved)."""
        return self._pause_now or bool(self.state.config.assistants_paused)

    async def pause(self, who: str, ip: str = "") -> None:
        """No assistant token does anything until resume(), also after a restart; their jobs stop
        now. Raises NotSaved when the setting could not be saved (paused all the same, until a
        restart)."""
        self._pause_now = True
        self._pauses += 1
        for line in list(self._lines):
            self._end_line(line, "paused", who, ip=ip)
        self._end_reading()
        self._note("", "", "", "", "paused", by=who)
        self.state.audit(ip, "assistant_pause_all", "", user=who)
        await self._saved(self._set_paused(True))

    async def resume(self, who: str, ip: str = "") -> None:
        """Ends pause(). Raises NotSaved when it could not be saved (they stay paused)."""
        if not self.paused:
            return
        pauses = self._pauses
        await self._saved(self._set_paused(False))
        if pauses != self._pauses:   # (paused again meanwhile)
            return
        self._pause_now = False
        self._note("", "", "", "", "resumed", by=who)
        self.state.audit(ip, "assistant_resume_all", "", user=who)

    async def _set_paused(self, on: bool) -> None:
        async with self.state.edit_config():
            self.state.config.assistants_paused = on

    def token_changed(self, token_id: str) -> None:
        """The token was revoked, paused or edited: its reservations, waiting approvals, running
        jobs and calls end; one that only reads when it may no longer. (Called once the change is
        made.)"""
        for line in list(self._lines):
            self._end_token(line, token_id, "the desk (its token was changed)")
        for key in [k for k in self._noes if k[0] == token_id]:   # (a person looked at it anew)
            del self._noes[key]
        self._end_reading()

    def may_go_on(self, token_id: str) -> bool:
        """May what an assistant token started go on (Jobs.may_still_write)? What is about one line
        (a person, a change of the token) stops its jobs itself."""
        token = self.token(token_id)
        return token is not None and not token.act_ended() \
            and self.token_problem(token_id) is None

    # ---------------------------------------------------------------- calls under way
    def reading(self, token: AssistantToken, line: str = "", right: str = READ) -> Turn:
        """The turn of a call that only reads (or waits for what the token started): it needs
        `right` on the line, "": what it does is about no line. Raises Refused."""
        turn = Turn(token, line, (right,), True, self._target(line), _Span(token.id))
        if (why := self.lost(turn)) is not None:
            raise why
        return turn

    def lost(self, turn: Turn) -> Optional[Refused]:
        """Why the turn is over, None: it is not. For right before something goes out, when
        something was waited for since permit(); over once is over for good."""
        if turn.ended is None:
            turn.ended = turn.span.ended or self._why_not(turn)
        return turn.ended

    async def during(self, turn: Turn, work: Coroutine[Any, Any, T]) -> T:
        """`work`'s result: what a call does with its turn. When the turn is over first, `work`
        is cancelled at once, its end waited for, and why raised (Refused): nothing it had so
        far is given back. Whoever cancels this cancels `work` too."""
        if (why := self.lost(turn)) is not None:
            work.close()
            raise why
        task = asyncio.ensure_future(work)
        call, waited = self.running(turn, task, task.cancel), 0.0
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=CALL_LOOK_S)
                if task.done():
                    break
                if not call.told:
                    if (why := self.lost(turn)) is not None:
                        self._end_call(call, why)
                elif (waited := waited + CALL_LOOK_S) >= STOP_WAIT_S:   # (it missed that)
                    task.cancel()
        finally:
            if not task.done():   # (who waits for it was cancelled)
                task.cancel()
                await asyncio.wait({task}, timeout=STOP_WAIT_S)
        if call.told and turn.ended is not None:
            raise turn.ended
        if turn.reads and (why := self.lost(turn)) is not None:
            raise why   # (what it read came just when its token may not have it any more)
        return task.result()

    def running(self, turn: Turn, over: asyncio.Future[Any], stop: Callable[[], object]
                ) -> _Running:
        """Notes something a call does with its turn, until `over` is done; `stop` is called
        when the turn is over first, and turn.ended says why."""
        call, line, calls = _Running(turn, over, stop), turn.line, self._reading
        if not turn.reads:
            at = self._at(line)   # (a new one when the token gave the line back meanwhile)
            at.spans.setdefault(turn.token.id, turn.span)
            calls = at.calls
        calls.add(call)

        def gone(done: asyncio.Future[Any]) -> None:
            calls.discard(call)
            if not done.cancelled():
                done.exception()   # (seen: of a call that was ended it is of no use)
            if not turn.reads:
                self._tidy(line)
        over.add_done_callback(gone)
        return call

    def _why_not(self, turn: Turn) -> Optional[Refused]:
        """Why a turn is over as things are now."""
        line = turn.line
        try:
            if not turn.reads:
                for right in turn.rights:
                    self._open_to(turn.token.id, line, right)
            elif (problem := self.token_problem(turn.token.id)) is not None:
                return problem
            elif line:
                live = self.token(turn.token.id)
                if live is None or not live.has_line(line) or not self.line_name(line):
                    return Refused("no_right", "This token has no such line.")
                if not all(live.may(line, right) for right in turn.rights):
                    return Refused("no_right", f"This token may not {_DOING[turn.rights[0]]} "
                                               "this line any more.")
        except Refused as e:
            return e
        return _changed() if self._target(line) != turn.target else None

    def _cut(self, token_id: str, line: str, why: str = "") -> Refused:
        """What the calls of a token are told whose time on the line ends now."""
        if why == "changed":
            return _changed()
        try:
            self._open_to(token_id, line)
        except Refused as e:
            return e
        return _withdrawn()

    def _end_call(self, call: _Running, why: Refused) -> None:
        if call.told or call.over.done():
            return
        call.told, call.turn.ended = True, call.turn.ended or why
        if isinstance(call.over, asyncio.Task) and not call.turn.reads:   # (it may have the port)
            self._wait_for(call.turn.line, call.over)
        call.stop()

    def _end_span(self, at: _Line, span: _Span, why: Refused) -> None:
        """A token's time on the line is over: its calls end, its requests are told why."""
        span.ended = span.ended or why
        for call in list(at.calls):
            if call.turn.token.id == span.token_id:
                self._end_call(call, why)
        for ask in at.asks.values():
            if ask.token_id == span.token_id:
                ask.why = why

    def _end_reading(self) -> None:
        """The calls that only read, of a token that may no longer."""
        for call in list(self._reading):
            if (why := self.lost(call.turn)) is not None:
                self._end_call(call, why)

    # ---------------------------------------------------------------- what a line is
    def _target(self, line: str) -> str:
        """A mark of what the line is connected to now ("": no such line)."""
        cfg, ident = self.state.config, line[2:]
        what: list[Any] = []
        if line.startswith("m-") and (m := cfg.get_mapping(ident)) is not None:
            net = m.network
            what = [m.kind, asdict(m.serial), asdict(m.serial_b) if m.kind != "net" else None,
                    [net.remote_host, net.remote_port, net.remote_targets]
                    if net.mode == "client" else None]
        elif line.startswith("c-") and (bus := cfg.get_can_bus(ident)) is not None:
            what = [asdict(bus.adapter), asdict(bus.bus)]
        return hashlib.sha256(repr(what).encode("utf-8", "backslashreplace")).hexdigest() \
            if what else ""

    def _look_at(self, line: str) -> None:
        """Is the line there, and still connected to what it was when an assistant token came to it?
        Else everything they have there ends."""
        at = self._lines.get(line)
        if at is None:
            return
        if not self.line_name(line):
            self._end_line(line, "ended", "the desk (the line is gone)")
        elif self._target(line) != at.target:
            self._end_line(line, "changed", "the desk (the line was changed)")

    def lines_changed(self) -> None:
        """The mappings or CAN buses were changed (state.edit_config)."""
        for line in list(self._lines):
            self._look_at(line)
        self._end_reading()

    # ---------------------------------------------------------------- jobs
    def note_job(self, token_id: str, line: str, job_id: str, kind: str,
                 turn: Optional[Turn] = None) -> None:
        """A job an assistant token started ("serial": state.sequences, "can": the buses' registry),
        so it can be stopped with the token (token_changed, person_acted, pause). Called right
        after its start; one whose permission (`turn`) ended meanwhile is stopped here."""
        self._at(line).jobs[(kind, job_id)] = token_id
        if self.lost(turn) is not None if turn is not None \
                else not self.still_mine(token_id, line):
            at = self._lines[line]
            del at.jobs[(kind, job_id)]
            self._remember((kind, job_id), token_id)
            self._stop_job(line, kind, job_id, "the desk (its permission had ended)")
            self._tidy(line)

    def owns_job(self, token_id: str, job_id: str, kind: str) -> bool:
        """Did this assistant token start the job (one that runs, or one of the last ended)?"""
        key = (kind, job_id)
        return self._ended.get(key) == token_id or any(
            at.jobs.get(key) == token_id for at in self._lines.values())

    def _remember(self, key: tuple[str, str], token_id: str) -> None:
        self._ended[key] = token_id
        while len(self._ended) > JOBS_KEPT:
            self._ended.popitem(last=False)

    def _runs(self, kind: str, job_id: str) -> bool:
        if kind == "can":
            job = self.state.can.jobs.get(job_id)
            return job is not None and not job.finished
        serial = self.state.sequences.get(job_id)
        return serial is not None and serial.running

    def _stop_job(self, line: str, kind: str, job_id: str, by: str, ip: str = "") -> None:
        if kind == "can":
            job = self.state.can.jobs.get(job_id)
            if job is not None and not job.finished:
                job.revoke(f"Stopped by {by}.")
            return
        from .sequences.jobs import Who   # (here: the jobs import much)
        serial = self.state.sequences.get(job_id)
        if serial is None or not serial.running:
            return
        self.state.sequences.stop(job_id, Who(by, "", by, ip))
        if serial.task is not None and not serial.task.done():
            self._wait_for(line, serial.task)

    # ---------------------------------------------------------------- what is on a line
    def line_name(self, line: str) -> str:
        """The name of the mapping or CAN bus; "" when there is no such line."""
        cfg = self.state.config
        return (aitokens.line_name(cfg, line) or line) if aitokens.line_exists(cfg, line) \
            else ""

    def line_view(self, line: str) -> dict[str, Any]:
        """For the pages and list_lines: {"reserved": Reservation | None, "kept_off": bool,
        "kept_off_until": epoch seconds (0: until switched on), "taken_over_s": seconds left,
        "taken_over_by", "waiting": requests for a person's yes}."""
        off, acted = self.kept_off(line), self._acted.get(line)
        left = acted.at + PERSON_S - self._now() if acted is not None else 0.0
        return {"reserved": self.reservation(line), "kept_off": off is not None,
                "kept_off_until": off.until if off is not None else 0.0,
                "taken_over_s": max(0.0, left),
                "taken_over_by": acted.who if acted is not None and left > 0 else "",
                "waiting": sum(a.line == line for a in self.waiting())}

    def at_work(self) -> list[AtWork]:
        """The lines assistant tokens have now, the longest first."""
        out = []
        for line in list(self._lines):
            r = self.reservation(line)
            at = self._lines.get(line)   # (gone when only its reservation was left, and ended)
            jobs = sum(self._runs(*job) for job in at.jobs) if at is not None else 0
            owners = self._at_it(at) if at is not None else []
            if r is not None:
                out.append(AtWork(line, self.line_name(line), r.name, r.label, r, jobs))
            elif owners and (token := self.token(owners[0])) is not None:
                out.append(AtWork(line, self.line_name(line), token.name, token.audit_label,
                                  None, jobs))
        return sorted(out, key=lambda w: w.reservation.since if w.reservation else 0.0)

    def marks(self, kind: str) -> dict[str, dict[str, Any]]:
        """For the tables of the mappings ("m") and the CAN buses ("c"): {id: {"name": the
        assistant token that has the line ("": none), "asks": whether one waits for a person's
        answer (`name` is then the one that has waited longest), "off": whether they are kept
        off}}, only of lines with one of these."""
        out: dict[str, dict[str, Any]] = {}

        def mark(line: str) -> dict[str, Any]:
            return out.setdefault(line[2:], {"name": "", "asks": False, "off": False}) \
                if line.startswith(kind + "-") else {}
        for w in self.at_work():
            mark(w.line)["name"] = w.name
        for ask in self.waiting():
            m = mark(ask.line)
            if not m.get("asks"):
                m["asks"], m["name"] = True, ask.name
        for line in self.kept_off_lines():
            mark(line)["off"] = True
        return out

    def last_sent(self, line: str) -> Optional[Activity]:
        """The newest action of an assistant token on the line."""
        return next((a for a in reversed(self.activity)
                     if a.line == line and a.result == "done"), None)

    def kept_off_lines(self) -> dict[str, KeptOff]:
        """The lines assistants are kept off now."""
        found = {k: self.kept_off(k) for k in [*self._off, *self.state.config.assistants_kept_off]}
        return {k: off for k, off in found.items() if off is not None and self.line_name(k)}

    def _at(self, line: str) -> _Line:
        at = self._lines.get(line)
        if at is None:
            at = self._lines[line] = _Line(self._target(line))
        self._arm()
        return at

    def _tidy(self, line: str) -> None:
        if line in self._lines and not self._lines[line]:
            del self._lines[line]

    def _end_line(self, line: str, why: str, by: str, *, how: str = "", ip: str = "") -> None:
        """Everything of every assistant token on the line ends (`why`: an Activity.result, or
        "closed"), told to `by`, who did it."""
        at = self._lines.pop(line, None)
        if at is None:
            return
        calls = [call for call in at.calls if not call.over.done()]
        for ask in at.asks.values():   # (who only asked so far)
            at.spans.setdefault(ask.token_id, _Span(ask.token_id))
        for span in at.spans.values():
            self._end_span(at, span, self._cut(span.token_id, line, why))
        live = [a for a in at.asks.values() if a.state in (WAITING, APPROVED)]
        for ask in live:
            self._settle(ask, WITHDRAWN, by)
        running = [(job, owner) for job, owner in at.jobs.items() if self._runs(*job)]
        for job, owner in at.jobs.items():
            self._remember(job, owner)
        for (kind, job_id), _owner in running:
            self._stop_job(line, kind, job_id, by, ip)
        if why not in ("taken_over", "changed") \
                or not (at.held or live or running or at.grants or calls):
            return
        tokens = {at.held.label: at.held.name} if at.held else {a.label: a.name for a in live}
        for owner in [owner for _job, owner in running] + [call.turn.token.id for call in calls]:
            token = self.token(owner)
            if token is not None:
                tokens.setdefault(token.audit_label, token.name)
        for label, name in tokens.items():
            self._note(name, label, line, how, why, by=by if why == "taken_over" else "")
        if why == "changed":   # (the change itself has its own audit record)
            return
        self.state.audit(ip, "assistant_takeover", f"{self.line_name(line) or line}: {how}"
                         + (f", from {', '.join(tokens)}" if tokens else ""), user=by)

    def _end_token(self, line: str, token_id: str, by: str) -> None:
        """Everything of one assistant token on the line ends."""
        at = self._lines.get(line)
        if at is None:
            return
        span = at.spans.pop(token_id) if token_id in at.spans else _Span(token_id)
        self._end_span(at, span, self._cut(token_id, line))
        for key in [k for k in at.asks if k[0] == token_id]:
            if (ask := at.asks.pop(key)).state in (WAITING, APPROVED):
                self._settle(ask, WITHDRAWN)
        for grant in [k for k in at.grants if k[0] == token_id]:
            del at.grants[grant]
        if at.held is not None and at.held.token_id == token_id:
            at.held = None
        for job in [j for j, owner in at.jobs.items() if owner == token_id]:
            del at.jobs[job]
            self._remember(job, token_id)
            self._stop_job(line, *job, by)
        self._tidy(line)

    # ---------------------------------------------------------------- the sweep
    def _arm(self) -> None:
        """While a line has something of an assistant token, a look at all of it every SWEEP_S."""
        with contextlib.suppress(RuntimeError):   # (no event loop: a test's)
            loop = asyncio.get_running_loop()
            if self._timer is None or self._loop is not loop:
                self._loop = loop
                self._timer = loop.call_later(SWEEP_S, self._tick)

    def _tick(self) -> None:
        self._timer = None
        try:
            self.sweep()
        except Exception as e:   # (never ends the sweeping)
            self.state.log(f"ERROR: the desk's sweep failed: {type(e).__name__}: {e}")
        if self._lines:
            self._arm()

    @staticmethod
    def _rights_at(at: _Line, token: AssistantToken) -> Iterator[str]:
        """The rights that what the token has on the line needs."""
        yield from (r for (t, _digest), ask in at.asks.items() if t == token.id
                    and ask.state in (WAITING, APPROVED) for r in ask.action.rights)
        yield from (r for t, r in at.grants if t == token.id)
        yield from (r for call in at.calls if call.turn.token.id == token.id
                    for r in call.turn.rights)

    def _tokens_at(self, at: _Line) -> Iterator[str]:
        if at.held is not None:
            yield at.held.token_id
        yield from (k[0] for k in at.asks)
        yield from (k[0] for k in at.grants)
        yield from at.jobs.values()
        yield from (call.turn.token.id for call in at.calls)

    def sweep(self) -> None:
        """What time ends, and what nobody told the desk."""
        self._look_at_restarts()
        now = self._now()
        for line in list(self._lines):
            if self.paused or self.kept_off(line) is not None or not self.line_name(line):
                self._end_line(line, "ended", "the desk")
                continue
            self._look_at(line)
            at = self._lines.get(line)
            if at is None:
                continue
            for token_id in set(self._tokens_at(at)):
                token = self.token(token_id)
                if token is None or not self.may_go_on(token_id) or not token.acts_on(line) \
                        or any(not token.may(line, right) for right in self._rights_at(at, token)):
                    self._end_token(line, token_id, "the desk (its token may not act any more)")
            for ask_key, ask in list(at.asks.items()):
                self._age(ask)
                if ask.state != WAITING and now - ask.answered >= (
                        APPROVED_S if ask.state == APPROVED else DENIED_S):
                    ask.went = False if ask.state == APPROVED else ask.went   # (nobody took it)
                    del at.asks[ask_key]
            for grant in [k for k, until in at.grants.items() if now >= until]:
                del at.grants[grant]
            self._held(line)   # (keeps it while a job runs, else ends it in time)
            for job, owner in list(at.jobs.items()):
                if not self._runs(*job):
                    del at.jobs[job]
                    self._remember(job, owner)
            self._tidy(line)

    # ---------------------------------------------------------------- the last actions
    def _note(self, name: str, label: str, line: str, what: str, result: str, *, by: str = "",
              data: bytes = b"") -> None:
        line = _plain(line, 70)
        self.activity.add(Activity(time.time(), name, label, line,
                                   self.line_name(line) if line else "", what, result, by,
                                   data[:ASK_DATA_MAX]))

    def _refusal(self, token: AssistantToken, line: str, action: Action, e: Refused) -> None:
        if e.code != "waiting":   # (the request itself is noted)
            self._note(token.name, token.audit_label, line, _plain(action.what),
                       f"refused:{e.code}")
