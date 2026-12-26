"""The desk (desk.py, 3.14.0) for people: the page /assistants, what the other pages show of the
assistant tokens at work, and the REST calls /api/v1/assistants.

  /assistants                      the page (operators): what waits for an answer, the lines
                                   assistants have, those they are kept off, the last actions
  /assistants/saved/{iid}          all of a saved command or sequence (its library's readers), for
                                   who is asked about a long one
  /api/assistants/panel            what it shows (polled)
  /api/assistants/banner           how many requests wait, for every page's top bar (polled)
  /api/assistants/lines/{line}/bar the console's and a CAN bus page's bar (polled): who has the
                                   line, Take over, Keep assistants off
  POST /api/assistants/...         the answers and switches (operators, X-CSRF-Token)

What comes from a token or an assistant (names, reasons, what it wants to do, the bytes) is not
trusted: the templates escape it, and whoever approves sees every byte and every character that
would otherwise not be seen (desk.shown_bytes, desk.shown_text).

Only people answer requests: a session here, an operator or admin token over REST; an assistant
token never, neither its own nor another's (aitokens.route_right lets it reach only the reservation
of a line, and answer() here refuses it again)."""
from __future__ import annotations

import asyncio
import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Route

from ... import aitokens
from ...config import ROLE_RANK
from ...desk import (ANSWERS, EXPIRED, NOT, ONCE, WAITING, WHILE, Activity, Approval, AskPause,
                     AtWork, KeptOff, NotSaved, Refused, shown_bytes, shown_text)
from ...i18n import _, current, ngettext
from ...sequences import library, shown
from ...sequences.model import parse_item
from .. import auth
from ..starlette_compat import Route as LimitedRoute
from . import device
from .common import Ctx, acting_user, client_ip, has_role, notice, read_form, unchanged_or
from .console_seq import who_of_session

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...config import MappingOptions
    from ...desk import Desk
    from ...state import AppState

UI, API = "/api/assistants", "/api/v1/assistants"
KEEP_OFF_H = (1, 8, 0)            # the page's choices, hours (0: until switched on again)
KEEP_OFF_MAX_H = 24 * 366
BODY_MAX = 16 * 1024
ACTIVITY_DATA = 200               # bytes of an action the list shows
SAVED_MAX = 50_000                # characters of a saved item on its page (an approval: 4000)
# what an action of the web UI brings up to date
CHANGED = {"HX-Trigger": "refreshAssistants, refreshMappings, refreshCan"}


# ---------------------------------------------------------------- as the pages show it
def when(t: float) -> str:
    """A time for people, the server's: today's without its date."""
    at = datetime.datetime.fromtimestamp(t).astimezone()
    today = datetime.datetime.now().astimezone().date()
    return at.strftime("%H:%M:%S" if at.date() == today else "%Y-%m-%d %H:%M")


def _result_text(a: Activity) -> str:
    texts = {"done": _("done"), "not_done": _("not done"),
             "asked": _("waits for an answer"), "approved": _("allowed"),
             "denied": _("refused by a person"), "expired": _("no answer: not done"),
             "reserved": _("reserved the line"), "released": _("gave the line back"),
             "ended": _("reservation ended"), "taken_over": _("a person took over"),
             "paused": _("all assistants paused"), "resumed": _("all assistants allowed again"),
             "kept_off": _("assistants kept off"), "let_on": _("assistants let on again"),
             "ask_again": _("may ask again"),
             "refused:paused": _("not done: paused"),
             "refused:kept_off": _("not done: kept off this line"),
             "refused:no_right": _("not done: not allowed to this token"),
             "refused:act_ended": _("not done: its time to act is over"),
             "refused:taken_over": _("not done: a person works there"),
             "refused:reserved": _("not done: another assistant has the line"),
             "refused:in_use": _("not done: another client writes there"),
             "refused:denied": _("not done: no permission"),
             "refused:revoked": _("not done: the token doesn’t work any more"),
             "refused:limit": _("not done: too much at once"),
             "refused:too_long": _("not done: too long for somebody to look through"),
             "changed": _("the line was changed"),
             "refused:changed": _("not done: the line was changed")}
    return texts.get(a.result, a.result)


def _saved(state: AppState, request: Request, iid: str
           ) -> Optional[tuple[str, str, dict[str, Any]]]:
    """(level, key, item) of an item of the console's library that who asks may see: a personal
    one only its account."""
    found, who = library.find(state.config.console_library, iid), who_of_session(request)
    if found is None or who is None or found[0] == "personal" and found[1] != who.account:
        return None
    return found


def _saved_text(item: dict[str, Any], options: Optional[MappingOptions]) -> str:
    """A saved item's parameters and steps as an approval shows them, only more of them. (Not on
    the event loop: an item can have 2 MB.)"""
    what = parse_item(item)
    text = device.beginning([*shown.params_of(what), *shown.limits_of(what)],
                            shown.steps_of(what, None, options), SAVED_MAX)
    if len(text) > SAVED_MAX:   # (its parameters alone fill the page)
        text = shown_text(text[:SAVED_MAX]) + f"… ({len(text) - SAVED_MAX} more characters)"
    return text


def _ask_view(desk: Desk, a: Approval, saved: bool = False, me: str = "") -> dict[str, Any]:
    """`saved`: what it is about is in the library, and who looks (`me`) may see it there."""
    head = {aitokens.SEND: _("“%(name)s” wants to send to “%(line)s”"),
            aitokens.CONTROL: _("“%(name)s” wants to switch control lines of “%(line)s”"),
            aitokens.RUN: _("“%(name)s” wants to run something saved on “%(line)s”"),
            aitokens.RESTART: _("“%(name)s” wants to restart “%(line)s”")}
    also = {aitokens.SEND: _("This action also sends to the line."),
            aitokens.CONTROL: _("This action also switches control lines."),
            aitokens.RUN: _("This action also runs something saved."),
            aitokens.RESTART: _("This action also restarts the line.")}
    long = {aitokens.SEND: _("“15 minutes” lets this token send anything to this line without "
                              "asking again."),
            aitokens.CONTROL: _("“15 minutes” lets this token switch this line’s control lines "
                                 "(a reset, a BREAK) without asking again."),
            aitokens.RUN: _("“15 minutes” lets this token run every saved command and sequence "
                             "on this line without asking again."),
            aitokens.RESTART: _("“15 minutes” lets this token restart this line without asking "
                                 "again.")}
    more, token = [r for r in a.action.kinds if r != a.right], desk.token(a.token_id)
    asks = token is not None and any(token.may(a.line, r) == aitokens.ASK for r in more)
    return {"id": a.id, "line": a.line, "user": a.user, "ip": a.ip, "right": a.right,
            "also": " ".join([*(also[r] for r in more if r in also),
                              _("“Allow once” covers all of it.")]) if more else "",
            "long": long.get(a.right, long[aitokens.SEND])
            + (" " + _("What the heading doesn’t name is asked again.") if asks else ""),
            "item": a.action.item if saved else "", "mapping": a.line.partition("-")[2],
            "head": head.get(a.right, head[aitokens.SEND]) % {
                "name": a.name, "line": desk.name_of(a)},
            "what": shown_text(a.action.what), "detail": shown_text(a.action.detail),
            "text": shown_bytes(a.action.data), "hex": a.action.data.hex(" "),
            "size": len(a.action.data), "asked": when(a.asked), "until": when(a.until),
            "state": a.state, "said": "" if a.state == WAITING else _over_text(a, me),
            # (not where nothing is left to take: a person has the line, or they are kept off)
            "take": a.answer in (ONCE, WHILE) and a.went is not False and not (
                desk.paused or (now := desk.line_view(a.line))["taken_over_by"] or now["kept_off"])}


def _over_text(a: Approval, me: str) -> str:
    """What became of a request that waits no more, for `me`."""
    if not a.answer:
        return _("Nobody answered in time: it was not done.") if a.state == EXPIRED \
            else _("Withdrawn at {0}: it was not done.").format(when(a.at))
    mine = {ONCE: _("Allowed by you at {0}."), WHILE: _("Allowed for 15 minutes by you at {0}."),
            NOT: _("Refused by you at {0}: it was not done.")}
    theirs = {ONCE: _("Allowed by {1} at {0}."), WHILE: _("Allowed for 15 minutes by {1} at {0}."),
              NOT: _("Refused by {1} at {0}: it was not done.")}
    anyone = a.by.startswith("(no login)")   # (whoever that was)
    text = (mine if a.by == me and not anyone else theirs)[a.answer].format(
        when(a.at), _("someone without a login") if anyone else a.by)
    return text if a.answer == NOT or a.went is None else f"{text} {_became(a)}"


def _grouped(n: int) -> str:
    """1344 as "1,344", in Turkish "1.344"."""
    return f"{n:,}".replace(",", "." if current() == "tr" else ",")


def _became(a: Approval) -> str:
    """What became of an action somebody allowed: no more than is known."""
    fate = a.fate
    if not a.went:
        return _("Nothing went out.")
    if fate is not None and fate.of and fate.sent:
        texts = {"byte": ngettext("A part of it went out: {0} of {1} byte.",
                                  "A part of it went out: {0} of {1} bytes.", fate.of),
                 "frame": ngettext("A part of it went out: {0} of {1} frame.",
                                   "A part of it went out: {0} of {1} frames.", fate.of),
                 "ms": _("A part of it went out: {0} of {1} ms.")}
        return texts[fate.unit].format(_grouped(fate.sent), _grouped(fate.of))
    if fate is not None and fate.no_reply:
        return _("Done, but the reply was not sent: what it waits for did not come.")
    if fate is not None and fate.cut:
        return _("It went out, but was cut off before its end.")
    if fate is not None:
        return _("It is not known whether anything went out.")
    if a.action.right == aitokens.RESTART:
        return _("It was restarted, but does not run: {0}").format(shown_text(a.down)) if a.down \
            else _("The restart was done.")
    return _("It was started.") if a.action.right == aitokens.RUN else _("It went out.")


def _outcome(a: Approval) -> str:
    """The same for a program: as the last actions have it."""
    return f"restarted, but it does not run: {a.down}" if a.down else a.outcome


def _pause_view(p: AskPause) -> dict[str, Any]:
    return {"token": p.token_id, "line": p.line, "text": (
        _("“{0}” may ask again on “{1}” at {2}: a person said no.") if p.noes < 2 else
        _("“{0}” may ask again on “{1}” at {2}: a person said no {3} times in a row.")
        ).format(p.name, p.line_name, when(p.again), p.noes)}


def _work_view(w: AtWork) -> dict[str, Any]:
    r = w.reservation
    return {"line": w.line, "line_name": w.line_name, "name": w.name, "label": w.label,
            "jobs": w.jobs, "reason": r.reason if r is not None else "",
            "asked_for": r is not None and not r.short,
            "since": when(r.since) if r is not None else "",
            "until": when(r.until) if r is not None and not r.short else ""}


def _off_view(desk: Desk, line: str, off: KeptOff) -> dict[str, Any]:
    return {"line": line, "line_name": desk.line_name(line), "by": off.by,
            "until": when(off.until) if off.until else ""}


def _activity_view(a: Activity) -> dict[str, Any]:
    data = a.data[:ACTIVITY_DATA]
    return {"at": when(a.at), "name": a.name, "label": a.label, "line": a.line,
            "line_name": a.line_name, "what": "" if a.result == "taken_over" else a.what,
            "text": shown_bytes(data) + (" …" if len(a.data) > len(data) else ""),
            "result": _result_text(a), "by": a.by, "count": a.count,
            "bad": a.result.startswith("refused:")
            or a.result in ("denied", "expired", "not_done")}


def bar_wanted(state: AppState, line: str) -> bool:
    """Does the line's page need the bar: can an assistant token act there, or are they kept off?"""
    return any(t.acts_on(line) for t in state.config.assistant_tokens) \
        or state.desk.kept_off(line) is not None


# ---------------------------------------------------------------- the web UI
def routes(ctx: Ctx) -> list[BaseRoute]:
    state = ctx.state

    def said(text: str, kind: str = "ok") -> Response:
        return Response("", headers={**CHANGED, **notice(text, kind)})

    def not_saved(text: str, e: NotSaved) -> Response:
        return said(text + " " + _("It could not be saved, though: a restart of ser2netweb "
                                   "forgets it ({0}).").format(e.why), "warn")

    def who(request: Request) -> tuple[str, str]:
        return str(acting_user(request)), client_ip(request)

    async def page(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        return ctx.render(request, "assistants.html")

    async def saved(request: Request) -> Response:
        """A saved item as the text that an approval has the beginning of (_saved_text)."""
        if deny := ctx.require_role(request, "operator"):
            return deny
        found = _saved(state, request, request.path_params["iid"])
        if found is None:
            return ctx.render(request, "saved_item.html", status_code=404, item=None)
        level, key, item = found
        mapping = state.config.get_mapping(
            key if level == "mapping" else request.query_params.get("mapping", ""))
        text, problem = "", library.problem(item)
        if not problem:
            text = await asyncio.to_thread(
                _saved_text, item, mapping.options if mapping is not None else None)
        # (whoever wrote it may be another than who reads it here)
        name, about = (shown_text(str(item.get(key) or "")) for key in ("name", "description"))
        return ctx.render(request, "saved_item.html", item={"name": name, "description": about},
                          level=level, text=text, problem=shown_text(problem), mapping=mapping,
                          command=(item.get("kind") or (
                              "sequence" if "steps" in item else "command")) == "command")

    async def panel(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        me = who(request)[0]
        return unchanged_or(request, await ctx.arender(
            request, "_assistants.html", paused=state.desk.paused,
            waiting=len(state.desk.waiting()),
            tokens=len(state.config.assistant_tokens),
            anyone_answers=auth.anyone_answers(state.config),
            may_close=has_role(ctx.current_user(request), "admin"),
            asks=[_ask_view(state.desk, a, _saved(state, request, a.action.item) is not None, me)
                  for a in state.desk.questions()],
            pauses=[_pause_view(p) for p in state.desk.ask_pauses()],
            work=[_work_view(w) for w in state.desk.at_work()],
            off=[_off_view(state.desk, line, o) for line, o in state.desk.kept_off_lines().items()],
            activity=[_activity_view(a) for a in reversed(state.desk.activity)]))

    async def banner(request: Request) -> Response:
        """(In every page of an operator: cheap.) ?off=1: a page from before there were assistant
        tokens asks whether there are now: then for the link."""
        if deny := ctx.require_role(request, "operator"):
            return deny
        if "off" in request.query_params:
            return ctx.render(request, "_nav_assistants.html") if state.config.assistant_tokens \
                else Response(status_code=204)
        return unchanged_or(request, ctx.render(
            request, "_assistants_banner.html", n=len(state.desk.waiting())))

    def line_of(request: Request) -> str:
        line = request.path_params["line"]
        return line if state.desk.line_name(line) else ""

    async def bar(request: Request) -> Response:
        """Who has the line (any signed-in user); the last thing sent and the buttons are for
        operators, as what is sent to a device is. ?off=1: as the banner's."""
        line = line_of(request)
        if not line:   # (deleted meanwhile: 286 ends the refreshing)
            return Response("", status_code=286)
        if "off" in request.query_params:
            return ctx.render(request, "_assistant_bar_box.html", line=line, assistants=True) \
                if bar_wanted(state, line) else Response(status_code=204)
        operator = has_role(ctx.current_user(request), "operator")
        view = state.desk.line_view(line)
        last = state.desk.last_sent(line) if operator else None
        work = next((w for w in state.desk.at_work() if w.line == line), None)
        return unchanged_or(request, ctx.render(
            request, "_assistant_bar.html", line=line, can_edit=operator, paused=state.desk.paused,
            work=_work_view(work) if work is not None else None, waiting=view["waiting"],
            kept_off=view["kept_off"], taken_over_by=view["taken_over_by"],
            pauses=[_pause_view(p) for p in state.desk.ask_pauses(line)],
            off_until=when(view["kept_off_until"]) if view["kept_off_until"] else "",
            last=_activity_view(last) if last is not None else None))

    async def answer(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        form = await read_form(request)
        given = form.get("answer", "")
        if given not in ANSWERS:
            return PlainTextResponse(_("Unknown action"), status_code=400)
        name, ip = who(request)
        why = state.desk.answer(request.path_params["aid"], given, name, ip,
                                form.get("right", ""))
        if why == "changed":
            return PlainTextResponse(
                _("This request asks for something else now, because another answer covered a "
                  "part of it: read it again, then answer."), status_code=409, headers=CHANGED)
        if why == "answered" and (first := state.desk.answered(request.path_params["aid"])):
            return PlainTextResponse(
                _("Your answer came too late: this request already had one.") + " "
                + _over_text(first, name), status_code=409, headers=CHANGED)
        if why:
            return PlainTextResponse(
                _("This request is gone: its time was over, or it was withdrawn. Nothing was "
                  "done."), status_code=409, headers=CHANGED)
        return said({ONCE: _("Allowed once."), WHILE: _("Allowed for 15 minutes."),
                     NOT: _("Refused: nothing is done.")}[given])

    async def pause(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        text = _("All assistants are paused; what they were running is being stopped.")
        try:
            await state.desk.pause(*who(request))
        except NotSaved as e:
            return not_saved(text, e)
        return said(text)

    async def resume(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        try:
            await state.desk.resume(*who(request))
        except NotSaved as e:
            return PlainTextResponse(_("The assistants stay paused: the setting could not be "
                                       "saved ({0}).").format(e.why), status_code=500)
        return said(_("Assistants may act again."))

    async def line_action(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        line, what = line_of(request), request.path_params["what"]
        if what not in ("take-over", "keep-off", "let-on", "ask-again"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        if not line:
            return PlainTextResponse(_("This line no longer exists."), status_code=404)
        name, ip = who(request)
        shown = state.desk.line_name(line)
        if what == "take-over":
            await state.desk.step_in(line, name, "took over", ip)
            return said(_("“{0}” is yours: assistants wait until a minute after your last "
                          "action.").format(shown))
        if what == "ask-again":
            state.desk.ask_again(line, name, ip, (await read_form(request)).get("token", ""))
            return said(_("Questions about “{0}” may come again now.").format(shown))
        try:
            if what == "let-on":
                await state.desk.let_on(line, name, ip)
                return said(_("Assistants may use “{0}” again.").format(shown))
            hours = (await read_form(request)).get("hours", "")
            if hours not in {str(h) for h in KEEP_OFF_H}:
                return PlainTextResponse(_("Unknown action"), status_code=400)
            text = (_("Assistants are kept off “{0}” until you let them on again.") if hours == "0"
                    else _("Assistants are kept off “{0}” for {1} h.")).format(shown, hours)
            await state.desk.keep_off(line, int(hours), name, ip)
        except NotSaved as e:
            if what == "let-on":
                return PlainTextResponse(_("Assistants stay off “{0}”: the setting could not be "
                                           "saved ({1}).").format(shown, e.why), status_code=500)
            return not_saved(text, e)
        return said(text)

    return [
        Route("/assistants", page, methods=["GET"]),
        Route("/assistants/saved/{iid}", saved, methods=["GET"]),
        Route(f"{UI}/panel", panel, methods=["GET"]),
        Route(f"{UI}/banner", banner, methods=["GET"]),
        Route(f"{UI}/pause", pause, methods=["POST"]),
        Route(f"{UI}/resume", resume, methods=["POST"]),
        Route(f"{UI}/approvals/{{aid}}", answer, methods=["POST"]),
        Route(f"{UI}/lines/{{line}}/bar", bar, methods=["GET"]),
        Route(f"{UI}/lines/{{line}}/{{what}}", line_action, methods=["POST"]),
    ]


# ---------------------------------------------------------------- the REST API
def _error(status: int, code: str, detail: str = "", **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, **({"detail": detail} if detail else {}), **extra},
                        status_code=status)


def _t(epoch: float) -> Optional[float]:
    return round(epoch, 3) if epoch else None


def _approval_json(desk: Desk, a: Approval) -> dict[str, Any]:
    return {"id": a.id, "token": a.name, "account": a.user, "line": a.line,
            "line_name": desk.name_of(a), "right": a.right,
            "rights": list(a.action.kinds), "what": a.action.what,
            "detail": a.action.detail, "data": a.action.data.hex(), "ip": a.ip,
            "item": a.action.item, "asked": _t(a.asked), "until": _t(a.until)}


def _work_json(w: AtWork) -> dict[str, Any]:
    r = w.reservation
    return {"line": w.line, "line_name": w.line_name, "token": w.name, "by": w.label,
            "jobs": w.jobs, "reason": r.reason if r is not None else "",
            "asked_for": r is not None and not r.short,
            "since": _t(r.since) if r is not None else None,
            "until": _t(r.until) if r is not None else None,
            "idle_s": r.idle_s if r is not None else None}


def view(state: AppState) -> dict[str, Any]:
    """GET /assistants."""
    desk = state.desk
    return {"paused": desk.paused,
            "approvals": [_approval_json(desk, a) for a in desk.waiting()],
            "reservations": [_work_json(w) for w in desk.at_work()],
            "kept_off": [{"line": line, "line_name": desk.line_name(line), "by": off.by,
                          "until": _t(off.until)}
                         for line, off in desk.kept_off_lines().items()],
            "asks_paused": [{"token": p.name, "line": p.line, "line_name": p.line_name,
                             "until": _t(p.again), "noes": p.noes} for p in desk.ask_pauses()],
            "activity": [{"at": _t(a.at), "token": a.name, "line": a.line,
                          "line_name": a.line_name, "what": a.what, "data": a.data.hex(),
                          "result": a.result, "by": a.by, "count": a.count}
                         for a in reversed(desk.activity)]}


async def _body(request: Request) -> tuple[dict[str, Any], Optional[Response]]:
    """The JSON object of a request ({} without a body)."""
    try:
        raw = await request.body()
        body = await request.json() if raw.strip() else {}
    except HTTPException:   # (over the limit: 413)
        raise
    except Exception:
        return {}, _error(400, "invalid_json")
    if not isinstance(body, dict):
        return {}, _error(400, "invalid_json", "object expected")
    return body, None


def _number(value: Any, low: float, high: float) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not low <= value <= high:
        return None
    return float(value)


def api_routes(state: AppState) -> list[Route]:
    def denied(request: Request) -> Optional[Response]:
        """Everything here but an assistant token's own reservation needs an operator or admin
        token, and never an assistant token (whatever its rights)."""
        token = getattr(request.state, "api_token", None)
        role = token.role if token is not None else state.config.api_token_role
        if aitokens.of_request(request) is not None:
            return _error(403, "forbidden", "an assistant token can't do this: only a person can")
        if ROLE_RANK.get(role, 0) < ROLE_RANK["operator"]:
            return _error(403, "forbidden", "an operator or admin token is needed")
        return None

    def not_saved(e: NotSaved, **done: Any) -> Response:
        return _error(500, "save_failed", e.why, **done)

    def who(request: Request) -> tuple[str, str]:
        return str(acting_user(request)), client_ip(request)

    def no_line() -> Response:
        return _error(404, "not_found", "no such line")

    async def overview(request: Request) -> Response:
        return denied(request) or JSONResponse(view(state))

    async def pause(request: Request) -> Response:
        if no := denied(request):
            return no
        try:
            await state.desk.pause(*who(request))
        except NotSaved as e:   # (paused until a restart)
            return not_saved(e, paused=True)
        return JSONResponse({"paused": True})

    async def resume(request: Request) -> Response:
        if no := denied(request):
            return no
        try:
            await state.desk.resume(*who(request))
        except NotSaved as e:
            return not_saved(e, paused=True)
        return JSONResponse({"paused": state.desk.paused})

    async def answer(request: Request) -> Response:
        if no := denied(request):
            return no
        body, bad = await _body(request)
        if bad is not None:
            return bad
        given = body.get("answer")
        if given not in ANSWERS:
            return _error(400, "validation", f"answer: one of {', '.join(ANSWERS)}")
        right = body.get("right", "")
        if not isinstance(right, str):
            return _error(400, "validation", "right: the `right` the request had")
        why = state.desk.answer(request.path_params["aid"], given, *who(request), right)
        if why == "changed":
            return _error(409, "changed", "15 minutes would be for another right now: read the "
                                          "request again")
        if why == "gone":
            return _error(404, "not_found", "no such request (any more)")
        if why:
            first = state.desk.answered(request.path_params["aid"])
            return _error(409, "answered", "it has an answer already", **({} if first is None else {
                "answer": first.answer, "by": first.by, "at": _t(first.at), "went": first.went,
                "outcome": _outcome(first)}))
        return JSONResponse({"id": request.path_params["aid"], "answer": given})

    async def reserve(request: Request) -> Response:
        """An assistant token reserves a line of its own (another token has nothing to reserve)."""
        token = aitokens.of_request(request)
        if token is None:
            return denied(request) or _error(
                400, "validation", "only an assistant token reserves a line; DELETE takes it over")
        body, bad = await _body(request)
        if bad is not None:
            return bad
        reason, minutes = body.get("reason", ""), _number(body.get("minutes", 0), 0, 1e6)
        if not isinstance(reason, str) or minutes is None:
            return _error(400, "validation", "reason: text; minutes: a number")
        line = request.path_params["line"]
        try:
            state.desk.reserve(token, line, reason, minutes)
        except Refused as e:
            return device.refused(e)
        return JSONResponse(next((_work_json(w) for w in state.desk.at_work()
                                  if w.line == line), {}))

    async def end(request: Request) -> Response:
        """An assistant token gives its own reservation back; an operator takes the line over."""
        line = request.path_params["line"]
        token = aitokens.of_request(request)
        if token is not None:
            return JSONResponse({"line": line, "released": state.desk.release(token, line)})
        if no := denied(request):
            return no
        if not state.desk.line_name(line):
            return no_line()
        had = any(w.line == line for w in state.desk.at_work())
        name, ip = who(request)
        await state.desk.step_in(line, name, "took over", ip)
        return JSONResponse({"line": line, "released": had})

    async def keep_off(request: Request) -> Response:
        if no := denied(request):
            return no
        body, bad = await _body(request)
        if bad is not None:
            return bad
        line, hours = request.path_params["line"], _number(body.get("hours", 0), 0,
                                                           KEEP_OFF_MAX_H)
        if hours is None:
            return _error(400, "validation",
                          f"hours: 0 (until let on again) to {KEEP_OFF_MAX_H}")
        if not state.desk.line_name(line):
            return no_line()
        try:
            await state.desk.keep_off(line, hours, *who(request))
        except NotSaved as e:   # (off until a restart)
            return not_saved(e, line=line, kept_off=True)
        off = state.desk.kept_off(line)
        return JSONResponse({"line": line, "kept_off": off is not None,
                             "until": _t(off.until) if off is not None else None})

    async def let_on(request: Request) -> Response:
        if no := denied(request):
            return no
        line = request.path_params["line"]
        if not state.desk.line_name(line):
            return no_line()
        try:
            await state.desk.let_on(line, *who(request))
        except NotSaved as e:
            return not_saved(e, line=line, kept_off=True)
        return JSONResponse({"line": line, "kept_off": False, "until": None})

    return [
        Route(API, overview, methods=["GET"]),
        Route(f"{API}/pause", pause, methods=["POST"]),
        Route(f"{API}/resume", resume, methods=["POST"]),
        LimitedRoute(f"{API}/approvals/{{aid}}", answer, methods=["POST"],
                     max_body_size=BODY_MAX),
        LimitedRoute(f"{API}/reservations/{{line}}", reserve, methods=["POST"],
                     max_body_size=BODY_MAX),
        Route(f"{API}/reservations/{{line}}", end, methods=["DELETE"]),
        LimitedRoute(f"{API}/kept-off/{{line}}", keep_off, methods=["PUT"],
                     max_body_size=BODY_MAX),
        Route(f"{API}/kept-off/{{line}}", let_on, methods=["DELETE"]),
    ]


# ---------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    text, num = {"type": "string"}, {"type": "number"}
    epoch = {"type": "number", "nullable": True, "description": "epoch seconds"}
    reservation = {
        "type": "object",
        "description": "A line an assistant token has (feature `assistants`): reserved "
                       "(`asked_for`), for a minute after an action, or by jobs that run.",
        "properties": {
            "line": {**text, "description": "m-<mapping id> or c-<CAN bus id>"},
            "line_name": text, "token": {**text, "description": "the assistant token's name"},
            "by": {**text, "description": "as the audit log names it"},
            "jobs": {"type": "integer", "description": "its jobs that run there"},
            "reason": text, "asked_for": {"type": "boolean"}, "since": epoch, "until": epoch,
            "idle_s": {**num, "nullable": True,
                       "description": "it ends this long after its last call"}}}
    approval = {
        "type": "object",
        "description": "What an assistant token wants to do and may only after a person said yes.",
        "properties": {
            "id": text, "token": text, "account": {**text, "description": "its account, or \"\""},
            "line": text, "line_name": text,
            "right": {**text, "enum": list(aitokens.ACTING),
                      "description": "the kind of action, and what `15min` would allow"},
            "rights": {"type": "array", "items": text, "description":
                       "every right the action needs; one yes covers all of it"},
            "what": text, "detail": text,
            "data": {**text, "description": "the exact bytes, hex"}, "ip": text,
            "item": {**text, "description": "the console library's id of what it runs, or \"\""},
            "asked": epoch, "until": {**epoch, "description": "no answer by then is no"}}}
    ref = "#/components/schemas/"
    return {
        "AssistantReservation": reservation, "AssistantApproval": approval,
        "Assistants": {"type": "object", "properties": {
            "paused": {"type": "boolean", "description": "a person paused every assistant token"},
            "approvals": {"type": "array", "items": {"$ref": ref + "AssistantApproval"}},
            "reservations": {"type": "array", "items": {"$ref": ref + "AssistantReservation"}},
            "kept_off": {"type": "array", "items": {"type": "object", "properties": {
                "line": text, "line_name": text, "by": text,
                "until": {**epoch, "description": "null: until let on again"}}}},
            "asks_paused": {
                "type": "array", "description": "the tokens that may ask for nothing on a line "
                "until then, because a person said no (`noes` in a row)", "items": {
                    "type": "object", "properties": {
                        "token": text, "line": text, "line_name": text, "until": epoch,
                        "noes": {"type": "integer"}}}},
            "activity": {"type": "array", "description": "the last actions, newest first (in "
                         "memory: the last 200 that were done, and the last 100 that were only "
                         "asked for or refused)", "items": {"type": "object", "properties": {
                             "at": epoch, "token": text, "line": text, "line_name": text,
                             "what": text, "data": text, "result": text, "by": text,
                             "count": {"type": "integer",
                                       "description": "that many in a row"}}}}}},
        "AssistantsPaused": {"type": "object", "properties": {"paused": {"type": "boolean"}}},
        "AssistantAnswer": {"type": "object", "properties": {
            "id": text, "answer": {**text, "enum": list(ANSWERS)}}},
        "AssistantReleased": {"type": "object", "properties": {
            "line": text, "released": {"type": "boolean"}}},
        "AssistantsKeptOff": {"type": "object", "properties": {
            "line": text, "kept_off": {"type": "boolean"}, "until": epoch}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    line = {"name": "line", "in": "path", "required": True, "schema": {"type": "string"},
            "description": "m-<mapping id> or c-<CAN bus id>"}
    aid = {"name": "aid", "in": "path", "required": True, "schema": {"type": "string"}}

    def body(**props: Any) -> dict[str, Any]:
        return {"content": {"application/json": {"schema": {"type": "object",
                                                            "properties": props}}}}
    return {
        "/assistants": {"get": op(
            "What the assistant tokens (AI assistants, test rigs) do now",
            ("200", "Assistants", "requests, reservations, lines they are kept off, last "
                                  "actions"), operator=True,
            description="An operator or admin token; never an assistant token.")},
        "/assistants/pause": {"post": op(
            "Pause every assistant token", ("200", "AssistantsPaused", "paused"), write=True,
            description="At once, and also after a restart: none of them does anything, and the "
                        "jobs they started stop. 500 save_failed: paused until a restart.")},
        "/assistants/resume": {"post": op(
            "End the pause", ("200", "AssistantsPaused", "not paused any more"), write=True)},
        "/assistants/approvals/{aid}": {"parameters": [aid], "post": op(
            "Answer what an assistant token asks", ("200", "AssistantAnswer", "the answer counts"),
            "BadRequest", "NotFound", "Conflict", write=True,
            body={"required": True, **body(answer={"type": "string", "enum": list(ANSWERS)}, right={
                "type": "string", "description": "the request's `right` as you read it: 409 "
                                                 "changed when 15min would allow another"})},
            description="`once`: this action, one time. `15min`: everything of its `right` from "
                        "this token on this line for 15 minutes. `no`. An operator or admin "
                        "token; never an assistant token. 409 answered: somebody was first, `by`, "
                        "`at` (epoch) and `answer` say who and how, `went` whether anything went out "
                        "(null: not known yet), `outcome` more about it (\"\": nothing more is "
                        "known).")},
        "/assistants/reservations/{line}": {
            "parameters": [line],
            "post": op("Reserve a line of the assistant token that calls",
                       ("200", "AssistantReservation", "the reservation"), "BadRequest",
                       "Conflict", write=True,
                       body=body(reason={"type": "string", "description": "shown to people"},
                                 minutes={"type": "number", "description":
                                          "its limit: 120 unless given, at most 1440"}),
                       description="Renews its own. It ends 10 minutes after the token's last "
                                   "call on the line, at its limit, or when a person takes the "
                                   "line. 409: reserved, taken_over, kept_off (with `retry_s`)."),
            "delete": op("Give a reservation back, or take a line over",
                         ("200", "AssistantReleased", "released"), "NotFound", write=True,
                         description="An assistant token ends its own reservation. An operator or "
                                     "admin token takes the line over: whatever an assistant token "
                                     "has there ends, and none acts on it for a minute.")},
        "/assistants/kept-off/{line}": {
            "parameters": [line],
            "put": op("Keep assistant tokens off a line",
                      ("200", "AssistantsKeptOff", "kept off"), "BadRequest", "NotFound",
                      write=True, body=body(hours={
                          "type": "number", "description": "0 (the default): until let on again. "
                                                           "A restart changes nothing"}),
                      description="Whatever one has there ends. 500 save_failed: kept off until "
                                  "`until`, or a restart of ser2netweb."),
            "delete": op("Let assistant tokens on a line again",
                         ("200", "AssistantsKeptOff", "not kept off any more"), "NotFound",
                         write=True, description="Also ends the time in which a token may not ask "
                                                 "there after a person's no (`asks_paused`).")},
    }


__all__ = ["api_routes", "bar_wanted", "openapi_paths", "openapi_schemas", "routes", "view"]
