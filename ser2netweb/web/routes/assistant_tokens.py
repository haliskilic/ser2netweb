"""Making and looking after assistant tokens (aitokens.py, 3.14.0): Settings → Assistant tokens and
its form page, and /api/v1/assistant-tokens.

Who may what (Manager). An account that is an operator or admin makes tokens for itself, sees,
changes, pauses and revokes them. An admin also makes ones that belong to no account and looks
after those as their own; of the other accounts' tokens an admin sees all, and pauses and
revokes them, but doesn't change what they reach; one an admin paused goes on when an admin says
so. Over the REST API the caller is the account of a personal access token, or (an admin token)
an admin without one; what a token makes or prolongs ends no later than it does itself, and what
it makes goes with it (AssistantToken.made_by): revoked, replaced or expired, it takes them along.
An assistant token reaches none of this (aitokens.route_right).

A change says what is new only: the lines, the rights, the two end times, the pause; all of it
is checked first and made in one edit, or none of it. Whoever sends the revision they saw (the
form always, REST with If-Match) changes nothing that somebody else changed since. make(),
change() and revoke() do the work for both, in AppState.edit_config: it ends what a changed token
still does on the lines (tell_desk). The token itself is shown once."""
from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional, Union

from starlette.responses import JSONResponse, Response

from ... import aitokens
from ...config import (API_TOKEN_DAYS_MAX, API_TOKEN_NAME, ROLE_RANK, ConfigError,
                       ConfigWriteError, PersonalToken, ScopedToken, new_api_token_id)
from ...aitokens import ALL_LINES, ASK, FREE, READ, RIGHTS, AssistantToken
from ...i18n import _
from .. import auth
from .common import (Ctx, client_ip, csrf_failed, current_user, has_role, local_time,
                     read_form)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.routing import BaseRoute, Route

    from ...config import AppConfig
    from ...state import AppState

PAGE = "/settings/assistant-tokens"
API = "/api/v1/assistant-tokens"
SECTION = "assistant-tokens"
ACT_HOURS_MAX = 8760.0        # "may act for": a year
BODY_MAX = 256 * 1024         # LINES_MAX keys and more
FORM_LIMITS = {"max_fields": aitokens.LINES_MAX + 40, "max_part_size": 16 * 1024}
# what the presets of the form set (static/aitokens.js), and what a new form begins with
PRESETS: dict[str, dict[str, str]] = {
    "look": {READ: FREE},
    "work": {READ: FREE, aitokens.SEND: FREE, aitokens.CONTROL: ASK, aitokens.RUN: FREE,
             aitokens.RESTART: ASK},
    "saved": {READ: FREE, aitokens.RUN: FREE}}


class Refusal(ConfigError):
    """An edit that isn't made: the REST API's status and code, and the text."""

    def __init__(self, text: str, status: int = 400, code: str = "validation") -> None:
        super().__init__(text)
        self.status, self.code = status, code


def _stale() -> Refusal:
    return Refusal(_("Somebody changed this token meanwhile, so nothing was saved. This is how it "
                     "is now: make your change again."), 409, "changed")


# ---------------------------------------------------------------- who
@dataclass(frozen=True)
class Manager:
    """Who looks after assistant tokens: the account ("": none), the role now, the audit log's name
    and address; `until`: when the REST token that calls ends (0: never, or the web UI);
    `token`: which one that is (aitokens.maker_id; "": the web UI)."""
    user: str
    source: str
    role: str
    label: str
    ip: str
    until: float = 0.0
    token: str = ""

    @property
    def admin(self) -> bool:
        return self.role == "admin"

    def owns(self, t: AssistantToken) -> bool:
        return bool(self.user) and (t.user, t.source) == (self.user, self.source)

    def sees(self, t: AssistantToken) -> bool:
        return self.admin or self.owns(t)

    def edits(self, t: AssistantToken) -> bool:
        """May it say what the token reaches, and pause it as its owner?"""
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK["operator"] and (
            self.owns(t) or (self.admin and not t.user))

    def resumes(self, t: AssistantToken) -> bool:
        """Can it end the pause as it stands?"""
        if not t.paused:
            return False
        by = t.paused_by or (aitokens.OWNER,)
        return aitokens.ADMIN in by if not self.edits(t) else \
            self.admin or aitokens.ADMIN not in by


def of_session(request: Request) -> Optional[Manager]:
    u = current_user(request)
    if u is None:
        return None
    if u.source == "anonymous":   # (open access: no account)
        return Manager("", "", u.role, "(no login)", client_ip(request))
    return Manager(u.username, u.source, u.role, u.username, client_ip(request))


def of_token(request: Request) -> Optional[Manager]:
    """The Manager of a REST call: a personal token acts as its account, any other only as the
    admin it is; None: neither."""
    token = getattr(request.state, "api_token", None)
    if token is None or isinstance(token, (AssistantToken, ScopedToken)):
        return None
    if isinstance(token, PersonalToken):
        return Manager(token.user, token.source, token.role, token.audit_label,
                       client_ip(request), token.expires, aitokens.maker_id(token))
    if token.role != "admin":
        return None
    return Manager("", "", "admin", token.audit_label, client_ip(request), token.expires,
                   aitokens.maker_id(token))


# ---------------------------------------------------------------- what is asked for
def _name(value: Any) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not API_TOKEN_NAME.fullmatch(name):
        raise Refusal(_("A token name is 1-64 characters: English letters, digits, '.', '_' "
                        "or '-'."))
    return name


def _lines(state: AppState, value: Any) -> tuple[str, ...]:
    """The lines asked for: each must be there (or "*" alone)."""
    if value == ALL_LINES or value == [ALL_LINES]:
        return (ALL_LINES,)
    if not isinstance(value, list) or not value or not all(isinstance(k, str) for k in value):
        raise Refusal(_("Choose at least one line."))
    keys = tuple(dict.fromkeys(value))
    if len(keys) > aitokens.LINES_MAX:
        raise Refusal(_("A token can name at most {0} lines: choose all lines instead.").format(
            aitokens.LINES_MAX))
    there = state.line_keys()
    if missing := [k for k in keys if k not in there]:
        raise Refusal(_("No such line (it may have been deleted): {0}").format(
            ", ".join(k[:70] for k in missing[:5])))
    return keys


def _rights(value: Any) -> dict[str, str]:
    """{right: "free" | "ask" | "no"} as it is kept: only what is given."""
    if not isinstance(value, dict):
        raise Refusal(_("Choose what the token may do."))
    if odd := [k for k in value if k not in RIGHTS]:
        raise Refusal(_("There is no such right: {0}").format(", ".join(str(k)[:40]
                                                                        for k in odd[:5])))
    for right, how in value.items():
        if how not in (FREE, ASK, "no") or (right == READ and how == ASK):
            raise Refusal(_("“{0}” must be one of: {1}").format(
                right, "free, no" if right == READ else "free, ask, no"))
    rights = aitokens.clean_rights(value)
    if not rights:
        raise Refusal(_("Choose what the token may do."))
    if aitokens.lacks_read(rights):
        raise Refusal(_("A token that may do something needs “Read” too: what the device answers "
                        "comes with it."))
    return rights


def _number(value: Any, most: float, text: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= most:
        raise Refusal(text)
    return value


def _end(days: Any, until: float) -> float:
    """When a token of `days` (0: never) from now ends; no later than `until` (0: no limit)."""
    days = _number(days, API_TOKEN_DAYS_MAX, _(
        "Enter 0 (never) or a number of days from 1 to {0}.").format(API_TOKEN_DAYS_MAX))
    end = time.time() + days * 86400 if days else 0.0
    return min(end or until, until) if until else end


def _act_end(hours: Any) -> float:
    hours = _number(hours, ACT_HOURS_MAX, _(
        "Enter 0 (no limit) or a number of hours up to {0}.").format(f"{ACT_HOURS_MAX:g}"))
    return time.time() + hours * 3600 if hours else 0.0


# ---------------------------------------------------------------- the changes
def _awake(state: AppState, by: Manager) -> None:
    """An access token neither makes an assistant token nor changes what one reaches while its
    account rests (assistant_token_idle_days): or it would go on that way without anybody signing
    in."""
    if not by.token:
        return
    cfg = state.config
    calling = aitokens.makers(cfg).get(by.token)
    if calling is not None and not isinstance(calling, PersonalToken):   # (no account's)
        return
    owner = cfg.token_owner(calling) if calling is not None else None
    if calling is None or owner is None:
        raise Refusal(_("The token this was asked with was revoked meanwhile."), 403, "forbidden")
    rests = aitokens.owner_rests(state, owner, calling.created, cfg.assistant_token_idle_days)
    if rests is None:
        raise Refusal(aitokens.STARTING.text, 503, "starting")
    if rests:
        raise Refusal(_("Your account has not signed in for {0} days: sign in to the web pages "
                        "first.").format(cfg.assistant_token_idle_days), 403, "resting")


def _find(state: AppState, by: Manager, token_id: str) -> AssistantToken:
    t = next((t for t in state.config.assistant_tokens if t.id == token_id), None)
    if t is None or not by.sees(t):
        raise Refusal(_("No such token (it may have been revoked already)."), 404, "not_found")
    return t


async def make(state: AppState, by: Manager, *, name: Any, lines: Any, rights: Any,
               days: Any = aitokens.DAYS_DEFAULT, act_hours: Any = 0,
               for_account: bool = True) -> tuple[AssistantToken, str]:
    """A new token of the account `by` is (or, `for_account` False: of none, an admin's), and the
    token itself. Raises ConfigError (Refusal)."""
    if ROLE_RANK.get(by.role, 0) < ROLE_RANK["operator"]:
        raise Refusal(_("Only operators and admins make assistant tokens."), 403, "forbidden")
    owned = for_account and bool(by.user)
    if not owned and not by.admin:
        raise Refusal(_("Only an admin makes a token that belongs to no account."), 403,
                      "forbidden")
    name, given = _name(name), _rights(rights)
    ends, act_until = _end(days, by.until), _act_end(act_hours)
    raw = auth.new_api_token()
    async with state.edit_config():
        cfg = state.config
        if cfg.assistant_tokens_enabled is not True:
            raise Refusal(_("An admin has switched assistant tokens off: no new one can be made."),
                          409, "switched_off")
        _awake(state, by)
        user, source = (by.user, by.source) if owned else ("", "local")
        own = [t for t in cfg.assistant_tokens if (t.user, t.source) == (user, source)]
        if any(t.name.casefold() == name.casefold() for t in own):
            raise Refusal(_("You have a token named '{0}' already.").format(name) if owned else
                          _("There is a token named '{0}' already.").format(name),
                          409, "conflict")
        if len(own) >= aitokens.TOKENS_PER_OWNER or \
                len(cfg.assistant_tokens) >= aitokens.TOKENS_MAX:
            raise Refusal(_("There are too many assistant tokens already: revoke one first."),
                          409, "limit")
        token = AssistantToken(id=new_api_token_id(), name=name, sha256=auth.hash_token(raw),
                            role="viewer", created=time.time(), expires=ends,
                            act_until=act_until, lines=_lines(state, lines), rights=given,
                            user=user, source=source, made_by=by.token)
        cfg.assistant_tokens = [*cfg.assistant_tokens, token]
    _record(state, by, "create", token, _times(token))
    return token, raw


async def change(state: AppState, by: Manager, token_id: str, *, lines: Any = None,
                 rights: Any = None, days: Any = None, act_hours: Any = None,
                 paused: Optional[bool] = None,
                 expected: Optional[Callable[[AssistantToken], bool]] = None) -> AssistantToken:
    """What is given is new, the rest stays; the times count from now. All of it or, when any of
    it is refused, nothing. `expected`: is the token still the one the caller saw?"""
    reach = any(v is not None for v in (lines, rights, days, act_hours))
    async with state.edit_config():
        old = token = _find(state, by, token_id)
        if reach and not by.edits(old):
            raise Refusal(_("Only its account changes what this token reaches. You can pause or "
                            "revoke it."), 403, "forbidden")
        if expected is not None and not expected(old):
            raise _stale()
        if reach:
            token = _reaching(state, by, old, lines, rights, days, act_hours)
        if paused is not None:
            token = _pausing(by, token, paused)
        if token != old:
            state.config.assistant_tokens = [token if t is old else t
                                          for t in state.config.assistant_tokens]
    if reach and aitokens.with_pause_of(token, old) != old:
        _record(state, by, "edit", token, f"{_times(token)} (was {aitokens.rights_text(old.rights)}"
                f"; on {aitokens.lines_text(state.config, old.lines)}{_times(old)})")
    if (token.paused, token.paused_by) != (old.paused, old.paused_by):
        _record(state, by, "pause" if paused else "resume", token)
    return token


def _reaching(state: AppState, by: Manager, old: AssistantToken, lines: Any, rights: Any, days: Any,
              act_hours: Any) -> AssistantToken:
    """The token with what is given new."""
    _awake(state, by)
    new: dict[str, Any] = {}
    if lines is not None:
        new.update(lines=_lines(state, lines), gone=())
    if rights is not None:
        new["rights"] = _rights(rights)
    if days is not None:
        # (no longer than the token it was made with, either)
        maker = aitokens.maker_of(state.config, old)
        ends = [e for e in (by.until, maker.expires if maker is not None else 0.0) if e]
        new["expires"] = _end(days, min(ends, default=0.0))
    if act_hours is not None:
        new["act_until"] = _act_end(act_hours)
    return aitokens.replaced(old, **new)


def _pausing(by: Manager, old: AssistantToken, on: bool) -> AssistantToken:
    """The token paused (it answers nothing from then on), or going on. Its account pauses it as
    OWNER, an admin another's as ADMIN: the account can't end that one."""
    if on:
        return aitokens.with_pause(
            old, aitokens.OWNER if by.edits(old) else aitokens.ADMIN, True)
    if not old.paused:
        return old
    if not by.resumes(old):
        raise Refusal(_("An admin paused this token: only an admin can let it go on.")
                      if by.edits(old) else
                      _("Its account paused this token: only that account can let it go on."),
                      403, "forbidden")
    token = aitokens.with_pause(old, aitokens.ADMIN, False) if by.admin else old
    return aitokens.with_pause(token, aitokens.OWNER, False) if by.edits(old) else token


async def pause(state: AppState, by: Manager, token_id: str, on: bool) -> AssistantToken:
    return await change(state, by, token_id, paused=on)


async def revoke(state: AppState, by: Manager, token_id: str,
                 expected: Optional[Callable[[AssistantToken], bool]] = None) -> AssistantToken:
    async with state.edit_config():
        gone = _find(state, by, token_id)
        if expected is not None and not expected(gone):
            raise _stale()
        state.config.assistant_tokens = [t for t in state.config.assistant_tokens if t is not gone]
    state.api_token_used.pop(gone.id, None)
    _record(state, by, "revoke", gone)
    return gone


def _times(t: AssistantToken) -> str:
    """"; until 2027-01-01 10:00, acts until ..." for the audit log."""
    parts = [f"{what} {local_time(when) if when < aitokens.LATE else 'after the year 9999'}"
             for what, when in (("until", t.expires), ("acts until", t.act_until)) if when]
    return "; " + ", ".join(parts) if parts else ""


def _record(state: AppState, by: Manager, what: str, t: AssistantToken, more: str = "") -> None:
    whose = f"{t.user}'s " if t.user and t.user != by.user else ""
    text = f"{whose}{aitokens.described(state.config, t)}{more}"
    state.audit(by.ip, f"assistant_token_{what}", text, user=by.label)
    state.log(f"assistant token {what}: {text} ({by.label})")


# ---------------------------------------------------------------- as JSON
def view(state: AppState, by: Manager, t: AssistantToken,
         names: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """A token as the REST API and the pages' code see it; never its hash. `names`: the lines'
    (aitokens.line_names), for more than one token."""
    names = aitokens.line_names(state.config) if names is None else names
    stop, maker = aitokens.stopped(state, t), aitokens.maker_of(state.config, t)
    used = state.api_token_used.get(t.id)
    return {"id": t.id, "name": t.name, "account": t.user or None, "created": t.created or None,
            "made_with": maker.name or maker.audit_label if maker is not None else None,
            "expires": t.expires or None, "act_until": t.act_until or None,
            "lines": ALL_LINES if ALL_LINES in t.lines else [
                {"line": k, "name": names.get(k, "")} for k in t.lines],
            "deleted_lines": len(t.gone),
            "rights": {r: t.rights.get(r) or "no" for r in RIGHTS},
            "paused": t.paused, "paused_by": list(t.paused_by) if t.paused else [],
            "works": stop is None, "why_not": stop.text if stop is not None else None,
            "last_used": round(used, 3) if used else None}


# ---------------------------------------------------------------- for the pages
def right_texts() -> dict[str, tuple[str, str]]:
    """Each right's name and what it means, in the page's language."""
    return {
        aitokens.READ: (_("Read"), _("see the status, the device’s output and the traffic "
                                      "history")),
        aitokens.SEND: (_("Send"), _("type to the device, send CAN frames")),
        aitokens.CONTROL: (_("Reset the device"), _("switch DTR / RTS and send a BREAK, which "
                                                     "resets many boards")),
        aitokens.RUN: (_("Run"), _("run the saved commands and sequences")),
        aitokens.RESTART: (_("Restart"), _("restart the mapping or the CAN bus"))}


def text(cfg: AppConfig, t: AssistantToken) -> str:
    """What a token of `cfg` reaches, for a page: "rig (op): Read, Send, Restart (asks first) ·
    Board, Bench"."""
    texts, names = right_texts(), aitokens.line_names(cfg)
    rights = ", ".join(texts[r][0] + (f" ({_('asks first')})" if t.rights[r] == ASK else "")
                       for r in RIGHTS if r in t.rights) or _("nothing")
    lines = _("all lines") if ALL_LINES in t.lines else ", ".join(
        names.get(k) or k for k in t.lines) or _("no line")
    return (t.name + (f" ({t.user})" if t.user else "") + f": {rights} · {lines}"
            + (f" · {_('paused')}" if t.paused else ""))


def _state_text(state: AppState, t: AssistantToken) -> tuple[str, str]:
    """(a word on why the token does nothing now, more of it), or ("", "")."""
    cfg = state.config
    if t.expired():
        return _("expired"), ""
    if t.user:
        owner = cfg.token_owner(t)
        if owner is None or ROLE_RANK.get(owner.role, 0) < ROLE_RANK["operator"]:
            return _("suspended"), _("Its account can’t sign in or is no operator any more: the "
                                     "token works again when it is.")
        if aitokens.owner_rests(state, owner, aitokens.signed_in_then(cfg, t),
                                 cfg.assistant_token_idle_days):
            return _("resting"), _("Its account has not signed in for {0} days: the token works "
                                   "again once it does.").format(cfg.assistant_token_idle_days)
    if (maker := aitokens.maker_of(cfg, t)) is not None:
        if maker.expired():
            return _("expired"), ""
        if not isinstance(maker, PersonalToken):
            if ROLE_RANK.get(maker.role, 0) >= ROLE_RANK["operator"]:
                return _paused_text(t)
            return _("suspended"), _("The API token it was made with only reads now: the token "
                                     "works again once that one has more of a role.")
        if cfg.personal_tokens_enabled is not True:
            return _("resting"), _("It was made with an access token, and those are switched "
                                   "off.")
        person = cfg.token_owner(maker)
        if person is None or ROLE_RANK.get(person.role, 0) < ROLE_RANK["operator"]:
            return _("suspended"), _("The account whose access token made it can’t sign in or is "
                                     "no operator any more: the token works again when it is.")
        if aitokens.owner_rests(state, person, maker.created, cfg.personal_token_idle_days):
            return _("resting"), _("The account whose access token made it has not signed in for "
                                   "{0} days: the token works again once it does.").format(
                                       cfg.personal_token_idle_days)
    return _paused_text(t)


def _paused_text(t: AssistantToken) -> tuple[str, str]:
    if not t.paused:
        return "", ""
    return _("paused"), _("An admin paused it.") if aitokens.ADMIN in t.paused_by else ""


def made_with_text(cfg: AppConfig, t: AssistantToken) -> str:
    """Which REST token it was made with, for a page ("": none)."""
    maker = aitokens.maker_of(cfg, t)
    if maker is None:
        return ""
    if isinstance(maker, PersonalToken):
        text = _("Made with the access token “{0}”: it goes when that one is revoked or expires.")
    elif maker.id:
        text = _("Made with the API token “{0}”: it goes when that one is revoked or expires.")
    else:
        text = _("Made with the REST API token: it goes when that one is replaced or revoked.")
    return text.format(maker.name)


def settings_rows(state: AppState, request: Request) -> dict[str, Any]:
    """What the Settings page's section shows: {"mine": rows, "others": rows (an admin's), ...};
    nothing for a viewer (whose tokens, from a time as an operator, do nothing either)."""
    by = of_session(request)
    makes = by is not None and ROLE_RANK.get(by.role, 0) >= ROLE_RANK["operator"] and bool(
        by.user or by.admin)
    texts, line_names = right_texts(), aitokens.line_names(state.config)
    mine: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    for t in state.config.assistant_tokens if makes else ():
        if by is None or not by.sees(t):
            continue
        names = [line_names.get(k) or _("(deleted)") for k in t.lines
                 if k != ALL_LINES]
        word, why = _state_text(state, t)
        used = state.api_token_used.get(t.id)
        (mine if by.edits(t) else others).append({
            "id": t.id, "name": t.name, "user": t.user, "created": local_time(t.created, True) or "—",
            "expires": local_time(t.expires, True), "last_used": local_time(used or 0) or "—",
            "all_lines": ALL_LINES in t.lines, "names": names, "gone": len(t.gone),
            "rights": [(texts[r][0], t.rights[r] == ASK) for r in RIGHTS if r in t.rights],
            "act_until": local_time(t.act_until), "act_ended": t.act_ended(),
            "state": word, "why": why, "paused": t.paused, "edits": by.edits(t),
            "resumes": by.resumes(t), "maker": made_with_text(state.config, t)})
    cfg = state.config
    return {"mine": mine, "others": others, "enabled": cfg.assistant_tokens_enabled is True,
            "idle_days": cfg.assistant_token_idle_days, "idle_max": aitokens.IDLE_DAYS_MAX,
            "makes": makes}


def _line_choices(state: AppState, t: Optional[AssistantToken]) -> list[dict[str, Any]]:
    """The lines a form offers: those there are, and the token's own that are only deleted live
    (reverting that brings them back)."""
    cfg = state.config
    out = [{"key": f"m-{m.id}", "name": m.name, "what": m.serial.port} for m in cfg.mappings]
    out += [{"key": f"c-{b.id}", "name": b.label(), "what": "CAN"} for b in cfg.can_buses]
    there = {c["key"] for c in out}
    for key in t.lines if t is not None else ():
        if key != ALL_LINES and key not in there and key in state.line_keys():
            saved = state.saved
            item: Any = next((m for m in saved.mappings if f"m-{m.id}" == key), None) or next(
                (b for b in saved.can_buses if f"c-{b.id}" == key), None)
            out.append({"key": key, "name": getattr(item, "name", "") or key,
                        "what": _("deleted, not saved as default yet")})
    return out


# ---------------------------------------------------------------- the web UI
def _form_number(form: Any, name: str) -> Union[float, str, None]:
    """The number in a form's field: None when it is empty, the text when it is none."""
    raw = str(form.get(name) or "").strip().replace(",", ".")
    try:
        return float(raw) if raw else None
    except ValueError:
        return raw


def routes(ctx: Ctx) -> list[BaseRoute]:
    from ..starlette_compat import Route as LimitedRoute
    state = ctx.state

    async def page(request: Request, t: Optional[AssistantToken], submitted: Optional[dict] = None,
                   error: str = "", status: int = 200) -> Response:
        """The form: of a new token (`t` None) or of one there is, as it is now (its revision
        goes along: form_post)."""
        by = of_session(request)
        shown = submitted or {
            "name": "", "lines": list(t.lines) if t is not None else [],
            "rights": dict(t.rights) if t is not None else PRESETS["look"],
            "expires_days": "" if t is not None else str(aitokens.DAYS_DEFAULT),
            "act_hours": "", "owner": "me"}
        shown = {**shown, "lines": frozenset(shown["lines"])}
        return await ctx.arender(
            request, "assistant_token.html", status_code=status, token=t, error=error, form=shown,
            choices=_line_choices(state, t), rights=right_texts(), all_lines=ALL_LINES,
            presets=PRESETS, may_be_nobodys=by is not None and by.admin and bool(by.user),
            nobodys=by is not None and not by.user, enabled=state.config.assistant_tokens_enabled
            is True, days_max=API_TOKEN_DAYS_MAX, hours_max=int(ACT_HOURS_MAX),
            act_until=local_time(t.act_until) if t is not None else "",
            expires=local_time(t.expires) if t is not None else "",
            # (what was sent and refused goes with the token it was sent for)
            revision=shown.get("revision") or aitokens.revision(t) if t is not None else "",
            me=current_user(request), anyone_answers=auth.anyone_answers(state.config),
            may_close=has_role(current_user(request), "admin"),
            maker=made_with_text(state.config, t) if t is not None else "")

    async def form_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        by, t = of_session(request), None
        if (tid := request.path_params.get("tid")) is not None and by is not None:
            t = next((t for t in state.config.assistant_tokens
                      if t.id == tid and by.edits(t)), None)
            if t is None:
                return ctx.settings_done(request, SECTION, error=_(
                    "No such token (it may have been revoked already)."))
        return await page(request, t)

    async def form_post(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        by, tid = of_session(request), request.path_params.get("tid")
        if by is None:
            return csrf_failed()
        lines = [ALL_LINES] if form.get("all_lines") else [str(k) for k in form.getlist("line")]
        rights = {r: how if (how := form.get(f"right_{r}")) in (FREE, ASK) else "no"
                  for r in RIGHTS}
        days, hours = _form_number(form, "expires_days"), _form_number(form, "act_hours")
        shown = {"name": str(form.get("name") or "")[:200], "lines": lines, "rights": rights,
                 "expires_days": str(form.get("expires_days") or "")[:20],
                 "act_hours": str(form.get("act_hours") or "")[:20],
                 "owner": str(form.get("owner") or "me"),
                 "revision": str(form.get("revision") or "")[:64]}
        try:
            if tid is None:
                token, raw = await make(
                    state, by, name=form.get("name"), lines=lines, rights=rights,
                    # (an empty field is no "never")
                    days="" if days is None else days, act_hours=0 if hours is None else hours,
                    for_account=form.get("owner") != "nobody")
                return ctx.settings_done(request, SECTION, new_assistant_token=raw, ok=_(
                    "New assistant token '{0}'. Copy it now — it is not shown again.").format(
                        token.name))
            token = await change(state, by, tid, lines=lines, rights=rights, days=days,
                                 act_hours=hours,
                                 expected=lambda t: aitokens.revision(t) == shown["revision"])
        except ConfigError as e:
            now = next((t for t in state.config.assistant_tokens if t.id == tid), None)
            if tid is not None and (now is None or not by.edits(now)):
                return ctx.settings_done(request, SECTION, error=str(e))
            if isinstance(e, Refusal) and e.code == "changed":   # (as it is, not as it was sent)
                return await page(request, now, None, str(e), 409)
            return await page(request, now, shown, str(e), 400)
        return ctx.settings_done(request, SECTION, ok=_("Assistant token '{0}' saved.").format(
            token.name))

    async def act(request: Request, do: Callable[[Manager, str, Any], Any]) -> Response:
        """Pause and revoke: a button of the Settings page."""
        if deny := ctx.require_role(request, "operator"):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        by = of_session(request)
        if by is None:
            return csrf_failed()
        try:
            said = await do(by, request.path_params["tid"], form)
        except ConfigError as e:
            return ctx.settings_done(request, SECTION, error=str(e))
        return ctx.settings_done(request, SECTION, ok=said)

    async def pause_post(request: Request) -> Response:
        async def do(by: Manager, tid: str, form: Any) -> str:
            on = form.get("on") == "1"
            t = await pause(state, by, tid, on)
            if on:
                return _("Assistant token '{0}' is paused: it answers nothing until you let it go "
                         "on.").format(t.name)
            return _("Assistant token '{0}' works again.").format(t.name) if not t.paused else _(
                "Assistant token '{0}' stays paused by its account.").format(t.name)
        return await act(request, do)

    async def revoke_post(request: Request) -> Response:
        async def do(by: Manager, tid: str, _form: Any) -> str:
            return _("Assistant token '{0}' revoked.").format((await revoke(state, by, tid)).name)
        return await act(request, do)

    async def options_post(request: Request) -> Response:
        """An admin's switch for all assistant tokens, and the days after which an LDAP / SSO
        account's rest."""
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        by, on = of_session(request), bool(form.get("assistant_tokens_enabled"))
        days, cfg = _form_number(form, "assistant_token_idle_days"), state.config
        if days is None:
            days = float(cfg.assistant_token_idle_days)
        if isinstance(days, str) or not 0 <= days <= aitokens.IDLE_DAYS_MAX:
            return ctx.settings_done(request, SECTION, error=_(
                "Enter 0 (never) or a number of days from 1 to {0}.").format(
                    aitokens.IDLE_DAYS_MAX))
        days = math.ceil(days)   # (half a day is one, not "never")
        was = cfg.assistant_tokens_enabled is True, cfg.assistant_token_idle_days
        try:
            async with state.edit_config():
                cfg.assistant_tokens_enabled, cfg.assistant_token_idle_days = on, days
        except ConfigError as e:
            return ctx.settings_done(request, SECTION, error=str(e))
        if (on, days) != was and by is not None:
            state.audit(by.ip, "assistant_tokens_switch",
                        f"{'on' if on else 'off'}; an LDAP or SSO account's rest after {days} days without a sign-in"
                        if days else f"{'on' if on else 'off'}; none rests", user=by.label)
        return ctx.settings_done(request, SECTION, ok=_("Saved.") if on else _(
            "Saved: assistant tokens are switched off. None can be made, and the existing ones are "
            "refused until they are switched on again."))

    return [
        LimitedRoute(f"{PAGE}/new", form_page, methods=["GET"]),
        LimitedRoute(f"{PAGE}/new", form_post, methods=["POST"], max_body_size=BODY_MAX),
        LimitedRoute(f"{PAGE}/options", options_post, methods=["POST"], max_body_size=BODY_MAX),
        LimitedRoute(f"{PAGE}/{{tid}}", form_page, methods=["GET"]),
        LimitedRoute(f"{PAGE}/{{tid}}", form_post, methods=["POST"], max_body_size=BODY_MAX),
        LimitedRoute(f"{PAGE}/{{tid}}/pause", pause_post, methods=["POST"],
                     max_body_size=BODY_MAX),
        LimitedRoute(f"{PAGE}/{{tid}}/revoke", revoke_post, methods=["POST"],
                     max_body_size=BODY_MAX)]


# ---------------------------------------------------------------- the REST API
_NEW = {"name", "lines", "rights", "expires_days", "act_hours", "account"}
_CHANGE = {"lines", "rights", "expires_days", "act_hours", "paused"}


def api_routes(state: AppState) -> list[Route]:
    from ..starlette_compat import Route as LimitedRoute
    from .console_seq import _error, _json   # (it imports nothing of this module)

    def refused(e: ConfigError) -> Response:
        if isinstance(e, Refusal):
            return _error(e.status, e.code, str(e))
        return _error(500 if isinstance(e, ConfigWriteError) else 400,
                      "save_failed" if isinstance(e, ConfigWriteError) else "validation", str(e))

    def guarded(handler: Callable[[Request, Manager], Any]) -> Callable[[Request], Any]:
        async def endpoint(request: Request) -> Response:
            by = of_token(request)
            if by is None or ROLE_RANK.get(by.role, 0) < ROLE_RANK["operator"]:
                return _error(403, "forbidden", "an admin token, or the personal access token of "
                                                "an operator or admin, is needed")
            try:
                got: Response = await handler(request, by)
                return got
            except ConfigError as e:
                if isinstance(e, Refusal) and e.code == "changed":
                    return _error(412, "precondition_failed", "the assistant token changed since "
                                                              "it was read: GET it again "
                                                              "(If-Match)")
                return refused(e)
        return endpoint

    async def body_of(request: Request, known: set[str]) -> tuple[dict[str, Any],
                                                                 Optional[Response]]:
        body, bad = await _json(request)
        if bad is None and (odd := sorted(set(body) - known)):
            bad = _error(400, "validation", f"unknown fields: {', '.join(odd)}"[:400])
        return body, bad

    async def listing(_request: Request, by: Manager) -> Response:
        names = aitokens.line_names(state.config)
        return JSONResponse({"assistant_tokens": [view(state, by, t, names) for t in
                                               state.config.assistant_tokens if by.sees(t)]})

    def etag(t: AssistantToken) -> dict[str, str]:
        return {"ETag": f'"{aitokens.revision(t)}"'}

    def if_match(request: Request) -> Callable[[AssistantToken], bool]:
        """Is a token one the request's If-Match header names (api._if_match)?"""
        header = request.headers.get("if-match")
        tags = [tag.strip() for tag in header.split(",")] if header is not None else ["*"]
        return lambda t: "*" in tags or etag(t)["ETag"] in tags

    async def get(request: Request, by: Manager) -> Response:
        t = _find(state, by, request.path_params["tid"])
        return JSONResponse(view(state, by, t), headers=etag(t))

    async def create(request: Request, by: Manager) -> Response:
        body, bad = await body_of(request, _NEW)
        if bad is not None:
            return bad
        account = body.get("account", True)
        if not isinstance(account, bool):
            raise Refusal("account must be true (the caller's own account) or false (none)")
        token, raw = await make(
            state, by, name=body.get("name"), lines=body.get("lines"), rights=body.get("rights"),
            days=body.get("expires_days", aitokens.DAYS_DEFAULT),
            act_hours=body.get("act_hours", 0), for_account=account)
        return JSONResponse({**view(state, by, token), "token": raw}, status_code=201,
                            headers={"Cache-Control": "no-store", **etag(token)})

    async def patch(request: Request, by: Manager) -> Response:
        body, bad = await body_of(request, _CHANGE)
        if bad is not None:
            return bad
        tid = request.path_params["tid"]
        _find(state, by, tid)
        paused = body.pop("paused", None)
        if paused is not None and not isinstance(paused, bool):
            raise Refusal("paused must be true or false")
        if not body and paused is None:
            raise Refusal("nothing to change: give lines, rights, expires_days, act_hours or "
                          "paused")
        if None in body.values():
            raise Refusal("a field must not be null: leave it out to keep it as it is")
        token = await change(state, by, tid, lines=body.get("lines"), rights=body.get("rights"),
                             days=body.get("expires_days"), act_hours=body.get("act_hours"),
                             paused=paused, expected=if_match(request))
        return JSONResponse(view(state, by, token), headers=etag(token))

    async def delete(request: Request, by: Manager) -> Response:
        gone = await revoke(state, by, request.path_params["tid"], if_match(request))
        return JSONResponse({"deleted": gone.id})

    return [LimitedRoute(API, guarded(listing), methods=["GET"]),
            LimitedRoute(API, guarded(create), methods=["POST"], max_body_size=BODY_MAX),
            LimitedRoute(API + "/{tid}", guarded(get), methods=["GET"]),
            LimitedRoute(API + "/{tid}", guarded(patch), methods=["PATCH"],
                         max_body_size=BODY_MAX),
            LimitedRoute(API + "/{tid}", guarded(delete), methods=["DELETE"])]


# ---------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    how = {"type": "string", "enum": ["free", "ask", "no"]}
    rights = {"type": "object", "description": "read (free or no), send, control (DTR / RTS, "
              "BREAK), run (saved commands and sequences), restart: each of these needs read. "
              "ask: a person says yes to each action first",
              "properties": {READ: {"type": "string", "enum": ["free", "no"]},
                             **{r: how for r in aitokens.ACTING}}}
    lines = {"description": "line keys (\"m-\" and a mapping's id, \"c-\" and a CAN bus's id), or "
             "\"*\": every line, also those made later",
             "oneOf": [{"type": "array", "items": {"type": "string"},
                        "maxItems": aitokens.LINES_MAX, "example": ["m-3f2a91bc"]},
                       {"type": "string", "enum": ["*"]}]}
    days = {"type": "number", "minimum": 0, "maximum": API_TOKEN_DAYS_MAX,
            "description": "from now; 0: never. Never later than the calling token's own end"}
    hours = {"type": "number", "minimum": 0, "maximum": ACT_HOURS_MAX,
             "description": "how long from now it may act; then it only reads. 0: no limit"}
    when = {"type": "number", "nullable": True, "description": "seconds since 1970"}
    return {
        "AssistantTokenNew": {"type": "object", "required": ["name", "lines", "rights"],
                           "properties": {
            "name": {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,64}$"},
            "lines": lines, "rights": rights,
            "expires_days": {**days, "default": aitokens.DAYS_DEFAULT},
            "act_hours": {**hours, "default": 0},
            "account": {"type": "boolean", "default": True, "description":
                        "false: it belongs to no account (admins). An admin token without an "
                        "account makes only such ones"}}},
        "AssistantTokenChange": {"type": "object", "description": "what is given is changed",
                              "properties": {
            "lines": lines, "rights": rights, "expires_days": days, "act_hours": hours,
            "paused": {"type": "boolean"}}},
        "AssistantTokenList": {"type": "object", "properties": {"assistant_tokens": {
            "type": "array", "items": {"$ref": "#/components/schemas/AssistantToken"}}}},
        "AssistantToken": {"type": "object", "properties": {
            "id": {"type": "string"}, "name": {"type": "string"},
            "account": {"type": "string", "nullable": True},
            "made_with": {"type": "string", "nullable": True, "description":
                          "the token it was made with over this API, by its name (api-token: "
                          "the main one), and goes with: that one revoked, replaced or expired, "
                          "this one is revoked"},
            "created": when, "expires": when, "act_until": when, "last_used": when,
            "lines": {"oneOf": [{"type": "string", "enum": ["*"]}, {
                "type": "array", "items": {"type": "object", "properties": {
                    "line": {"type": "string"}, "name": {"type": "string"}}}}]},
            "deleted_lines": {"type": "integer", "description": "lines it had that were deleted; "
                              "one that comes back is not the token's again"},
            "rights": rights, "paused": {"type": "boolean"},
            "paused_by": {"type": "array", "items": {"type": "string",
                                                     "enum": ["owner", "admin"]}},
            "works": {"type": "boolean"},
            "why_not": {"type": "string", "nullable": True},
            "token": {"type": "string", "description": "the token itself: only in the answer "
                                                       "that made it"}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    tid = {"name": "tid", "in": "path", "required": True, "schema": {"type": "string"}}
    if_match = {"name": "If-Match", "in": "header", "required": False,
                "schema": {"type": "string"},
                "description": "The ETag a GET returned (or *): change or revoke the token only "
                               "if its lines, rights and end times are still those"}

    def body(schema: str) -> dict[str, Any]:
        return {"required": True, "content": {"application/json": {
            "schema": {"$ref": f"#/components/schemas/{schema}"}}}}
    who = ("An admin token, or the personal access token of an operator or admin (its own "
           "account's tokens). ")
    path = API.removeprefix("/api/v1")
    return {
        path: {
            "get": op("Assistant tokens: what each reaches and whether it works", (
                "200", "AssistantTokenList", "The tokens the caller looks after"), operator=True,
                description=who),
            "post": op("Make an assistant token (an AI assistant's or a test rig's: chosen lines, "
                       "chosen actions)", ("201", "AssistantToken", "The token, shown once"),
                       "BadRequest", "Conflict", "SaveFailed", write=True,
                       body=body("AssistantTokenNew"), description=who + "It goes with the "
                       "token it was made with, when that is revoked, replaced or expires.")},
        path + "/{tid}": {
            "parameters": [tid],
            "get": op("One assistant token", ("200", "AssistantToken", "The token (ETag header)"),
                      "NotFound",
                      operator=True, description=who),
            "patch": op("Change an assistant token's lines, rights or end, pause it or let it go "
                        "on",
                        ("200", "AssistantToken", "The token (ETag header)"), "BadRequest",
                        "NotFound", "PreconditionFailed", "SaveFailed", write=True,
                        body=body("AssistantTokenChange"), parameters=[if_match],
                        description=who + "An admin only pauses another account's. All of it is "
                        "changed, or nothing. An access token whose account has not signed in for "
                        "long (assistant_token_idle_days) makes and changes none (403 resting)."),
            "delete": op("Revoke an assistant token", ("200", "Deleted", "Revoked"), "NotFound",
                         "PreconditionFailed", "SaveFailed", write=True, parameters=[if_match],
                         description=who)}}
