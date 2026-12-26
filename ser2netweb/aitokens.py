"""Assistant tokens (3.14.0): API tokens that reach chosen lines, for chosen actions.

A token with a role reaches every line. An assistant token is for an AI assistant (web/mcp.py) or a
test rig: it names its lines (keys as the traffic history has them, "m-<mapping id>" and "c-<bus
id>", or all of them) and what it may do there (RIGHTS), each freely or only after a person said
yes (desk.py). Whatever is not named is refused, over MCP and the REST API alike.

They are kept in a top-level key of config.json of their own (assistant_tokens): a release that
doesn't know it drops all of them, so none ever reaches more than it was given.

What is checked where. For every request, web/auth.check_api_token asks stopped() whether the
token works at all now (its switch, its pause, its account), and gate() whether it reaches the
route: route_right() names the line and the right a route needs, and no route that isn't in its
table is ever reached. An action then passes the desk (desk.Desk.permit), which looks at the
token once more (live()) after every wait. A line that is deleted for good is taken out of the
tokens (forget_lines): one that comes back under its id, from a backup or the change history,
is reached again only when a person says so."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Collection, Iterable, NamedTuple, Optional, Union

from . import signins
from .config import (API_TOKEN_NAME, ROLE_RANK, ApiToken, FieldNote, PersonalToken, _API_TOKEN_ID,
                     _SHA256_HEX, _epoch, _shown, _unknown_keys, new_api_token_id)

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection

    from .config import AppConfig, User
    from .live import SavedLayer
    from .state import AppState

ALL_LINES = "*"
READ, SEND, CONTROL, RUN, RESTART = RIGHTS = ("read", "send", "control", "run", "restart")
ACTING = RIGHTS[1:]          # the rights to do something
ANY_ACT = "act"              # what a route may need (Reach.right): one of ACTING, whichever
FREE, ASK = "free", "ask"
NO = ""
OWNER, ADMIN = "owner", "admin"   # who paused a token: its account, an admin

TOKENS_MAX = 500             # in all
TOKENS_PER_OWNER = 50        # of one account, and of those made for none
LINES_MAX = 1000             # lines one token names
DAYS_DEFAULT = 30            # how long a new one works unless its maker says otherwise
IDLE_DAYS_DEFAULT = 30       # AppConfig.assistant_token_idle_days
IDLE_DAYS_MAX = 3650
LATE = 253_370_764_800.0     # (epoch seconds) after the year 9999: no date to show
MAIN = "main:"               # made_by of one that the main REST API token made (maker_id)
LINE_KEY = re.compile(r"[mc]-[A-Za-z0-9_]{1,64}")


@dataclass
class AssistantToken(ApiToken):
    """`lines`: line keys, or (ALL_LINES,); `rights`: right -> FREE or ASK (a right that isn't
    there: no; each of them needs READ: what a line answers comes with whatever is done to it);
    `act_until`: epoch seconds after which it only reads (0: no end); `paused`: it
    answers nothing until whoever paused it (`paused_by`: OWNER, ADMIN, both) lets it go on
    (with_pause); `user`/`source`: the account it belongs to ("": made by an admin for no
    account); `gone`: the lines it had that were deleted since (it reaches none of them, also
    not when one comes back); `made_by`: which REST token it was made with (maker_id; "": none,
    in the web UI): it ends with that one and rests with it (outlived, stopped). Its
    role is always viewer: only may() lets it do more. A change of one replaces the object in
    AppConfig.assistant_tokens (dataclasses.replace), so a request that began before keeps what it
    was checked with."""
    lines: tuple[str, ...] = ()
    rights: dict[str, str] = field(default_factory=dict)
    act_until: float = 0.0
    paused: bool = False
    paused_by: tuple[str, ...] = ()
    user: str = ""
    source: str = "local"
    gone: tuple[str, ...] = ()
    made_by: str = ""

    @property
    def audit_label(self) -> str:
        return f"{self.user} (assistant-token:{self.name})" if self.user else \
            f"assistant-token:{self.name}"

    def has_line(self, key: str) -> bool:
        # (a set, made once per `lines`: a token can name every line, and is asked for each)
        kept: Optional[tuple[tuple[str, ...], frozenset[str]]] = self.__dict__.get("_named")
        if kept is None or kept[0] is not self.lines:
            kept = self.__dict__["_named"] = (self.lines, frozenset(self.lines))
        return key in kept[1] or ALL_LINES in kept[1]

    def may(self, key: str, right: str) -> str:
        """FREE, ASK or NO: this right on this line. (Not whether it may act now: desk.permit.)
        Reading is never asked for: a right to read is FREE. Without it there is no other."""
        if not self.has_line(key) or self.rights.get(READ, NO) not in (FREE, ASK):
            return NO
        got = self.rights.get(right, NO)
        if got not in (FREE, ASK) or right not in RIGHTS:
            return NO
        return FREE if right == READ else got

    def acts_on(self, key: str) -> bool:
        """Has it any right but reading on this line?"""
        return any(self.may(key, r) for r in ACTING)

    def act_ended(self, now: Optional[float] = None) -> bool:
        """Is its time to act over? (It still reads.)"""
        return bool(self.act_until) and (time.time() if now is None else now) >= self.act_until


# ---------------------------------------------------------------- the lines
def line_exists(cfg: AppConfig, key: str) -> bool:
    """Is there such a mapping or CAN bus now (live)?"""
    if key.startswith("m-"):
        return cfg.get_mapping(key[2:]) is not None
    return key.startswith("c-") and cfg.get_can_bus(key[2:]) is not None


def line_name(cfg: AppConfig, key: str) -> str:
    """The line's name ("": there is no such line)."""
    if key.startswith("m-"):
        m = cfg.get_mapping(key[2:])
        return m.name if m is not None else ""
    bus = cfg.get_can_bus(key[2:]) if key.startswith("c-") else None
    return bus.label() if bus is not None else ""


def line_names(cfg: AppConfig) -> dict[str, str]:
    """Every line's name by its key: for whoever names many (line_name() looks through all of
    them for each)."""
    return {**{f"m-{m.id}": m.name for m in cfg.mappings},
            **{f"c-{b.id}": b.label() for b in cfg.can_buses}}


def line_keys(cfg: Union[AppConfig, SavedLayer]) -> list[str]:
    """Every line there is now, in the configuration's order."""
    return [f"m-{m.id}" for m in cfg.mappings] + [f"c-{b.id}" for b in cfg.can_buses]


def lines_of(cfg: AppConfig, token: AssistantToken) -> list[str]:
    """The lines there are that the token reaches."""
    named = set(token.lines)
    return [k for k in line_keys(cfg) if ALL_LINES in named or k in named]


def forget_lines(tokens: Iterable[AssistantToken], keys: Collection[str]) -> list[AssistantToken]:
    """`tokens` without the deleted lines `keys`, which each notes as gone."""
    out = []
    for t in tokens:
        if lost := [k for k in t.lines if k in keys]:
            t = replaced(t, lines=tuple(k for k in t.lines if k not in keys),
                         gone=(*(k for k in t.gone if k not in lost), *lost)[-LINES_MAX:])
        out.append(t)
    return out


def replaced(token: AssistantToken, **changes: Any) -> AssistantToken:
    """A changed copy (its rights a dict of its own)."""
    from dataclasses import replace
    return replace(token, **{"rights": dict(token.rights), **changes})


def revision(token: AssistantToken) -> str:
    """Changes with what the token reaches and until when (not with its pause): a form that was
    opened before somebody else's change doesn't undo that one."""
    return hashlib.sha256(json.dumps([
        list(token.lines), sorted(token.rights.items()), token.expires, token.act_until
    ]).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- config.json
def keep_pauses(tokens: Iterable[AssistantToken], now: Iterable[AssistantToken]
                ) -> list[AssistantToken]:
    """`tokens` (a backup's, about to be restored) with the pauses they have `now` too: a
    backup doesn't let one go on that somebody paused since."""
    paused = {t.sha256: t for t in now if t.paused}
    out = []
    for t in tokens:
        for who in paused[t.sha256].paused_by or (OWNER,) if t.sha256 in paused else ():
            t = with_pause(t, who, True)
        out.append(t)
    return out


def with_pause(token: AssistantToken, who: str, on: bool) -> AssistantToken:
    """Paused by `who` (OWNER, ADMIN) too, or no longer: it goes on once nobody pauses it."""
    was = token.paused_by or ((OWNER,) if token.paused else ())
    by = [w for w in (OWNER, ADMIN) if (on if w == who else w in was)]
    return replaced(token, paused=bool(by), paused_by=tuple(by))


def lacks_read(rights: dict[str, str]) -> bool:
    """Does it name rights to do something, but not to read? There are none without."""
    return READ not in rights and bool(rights)


def with_pause_of(token: AssistantToken, other: AssistantToken) -> AssistantToken:
    return replaced(token, paused=other.paused, paused_by=other.paused_by)


def clean_rights(raw: Any) -> dict[str, str]:
    """The rights of a JSON object {right: "free" | "ask"}: those there are, in RIGHTS' order.
    Anything else in it is no right."""
    if not isinstance(raw, dict):
        return {}
    got = {r: raw[r] for r in RIGHTS if raw.get(r) in (FREE, ASK)}
    return {r: FREE if r == READ else v for r, v in got.items()}


def clean_lines(raw: Any) -> tuple[str, ...]:
    """The line keys of a JSON list, once each; (ALL_LINES,) when "*" is one of them."""
    if not isinstance(raw, (list, tuple)):
        return ()
    if ALL_LINES in raw:
        return (ALL_LINES,)
    return tuple(dict.fromkeys(k for k in raw if isinstance(k, str) and LINE_KEY.fullmatch(k)))


def _ends(value: Any, what: str, notes: list[str]) -> float:
    """A stored end time (0: none). One that can't be read has passed: the token never gets
    more time than somebody gave it."""
    t = _epoch(value)
    if t or value in (None, 0) and not isinstance(value, bool):
        return t
    notes.append(f"{what} {_shown(value)}, which is not a time in seconds since 1970, so that "
                 "time counts as passed: set it again under Settings")
    return 1.0


def load(raw: Any, taken: Collection[str], unknown: Optional[list[FieldNote]] = None
         ) -> tuple[list[AssistantToken], list[str]]:
    """assistant_tokens from a config file, and notes on what was left out or changed: always to
    less than it was. An entry without a valid SHA-256, name, owner or list of lines is ignored;
    what is no right and no line is dropped; an unreadable time has passed. `taken`: the ids of
    the other tokens."""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["Assistant tokens: assistant_tokens is not a list, so it was ignored: those "
                    "tokens no longer work"]
    tokens: list[AssistantToken] = []
    notes: list[str] = []
    for i, item in enumerate(raw, 1):
        entry = f"Assistant tokens: assistant_tokens entry #{i}"
        d = item if isinstance(item, dict) else {}
        digest, name, user = d.get("sha256"), d.get("name"), d.get("user", "")
        source, tid, lines = d.get("source", "local"), d.get("id"), d.get("lines")
        if not (isinstance(digest, str) and _SHA256_HEX.fullmatch(digest.strip().lower())
                and isinstance(name, str) and API_TOKEN_NAME.fullmatch(name.strip())
                and isinstance(user, str) and source in ("local", "ldap", "oidc")
                and isinstance(lines, list)):
            notes.append(f"{entry} is not an assistant token (sha256, name, lines, user, source), "
                         "so it was ignored: it no longer works")
            continue
        name = name.strip()
        if any(t.user == user and t.name.casefold() == name.casefold() for t in tokens):
            notes.append(f"{entry} has the name of another one of the same owner ({name!r}), so "
                         "it was ignored: it no longer works")
            continue
        if len(tokens) >= TOKENS_MAX:
            notes.append(f"Assistant tokens: more than {TOKENS_MAX}: the rest were ignored and no "
                         "longer work")
            break
        if not (isinstance(tid, str) and _API_TOKEN_ID.fullmatch(tid)) or tid in taken \
                or any(t.id == tid for t in tokens):
            tid = new_api_token_id()
        keys, rights = clean_lines(lines), clean_rights(d.get("rights"))
        if len(keys) > LINES_MAX:
            notes.append(f"{entry} ({name!r}) names more than {LINES_MAX} lines: it reaches the "
                         "first ones only")
            keys = keys[:LINES_MAX]
        if ALL_LINES not in keys and len(keys) < min(len(lines), LINES_MAX):
            notes.append(f"{entry} ({name!r}) names lines that can't be one, or one twice: they "
                         "were left out")
        given = d.get("rights")
        if not isinstance(given, dict) or rights != given:
            notes.append(f"{entry} ({name!r}): its rights are now "
                         f"{rights_text(rights)} (each of {', '.join(RIGHTS)} is \"free\", "
                         "\"ask\" or left out; reading is never asked for)")
        if lacks_read(rights):   # (never the other way round: it doesn't get to read by this)
            rights = {}
            notes.append(f"{entry} ({name!r}) had rights to do something without \"read\", which "
                         "each of them needs: it has no right now. Set them again under Settings")
        paused_by = d.get("paused_by")
        by = tuple(w for w in (OWNER, ADMIN) if isinstance(paused_by, list) and w in paused_by) \
            or ((OWNER,) if d.get("paused", False) is not False else ())
        made_by = d.get("made_by") or ""
        if made_by and not (isinstance(made_by, str)
                            and _API_TOKEN_ID.fullmatch(made_by.removeprefix(MAIN))):
            made_by = "unknown"   # (no token has this id: it goes)
        tokens.append(AssistantToken(
            id=tid, name=name, sha256=digest.strip().lower(), role="viewer",
            created=_epoch(d.get("created")),
            expires=_ends(d.get("expires"), f"{entry} ({name!r}) has the expiry", notes),
            act_until=_ends(d.get("act_until"), f"{entry} ({name!r}) has the act_until", notes),
            lines=keys, rights=rights, paused=bool(by), paused_by=by, user=user,
            source=source if user else "local",
            gone=tuple(k for k in clean_lines(d.get("gone")) if k != ALL_LINES
                       and k not in keys)[:LINES_MAX], made_by=made_by))
        _unknown_keys(d, AssistantToken, f"assistant_tokens[{i - 1}].", unknown)
    return tokens, notes


def to_raw(t: AssistantToken) -> dict[str, Any]:
    """An assistant token as config.json keeps it (no role: its rights decide)."""
    return {"id": t.id, "name": t.name, "sha256": t.sha256, "created": t.created,
            "expires": t.expires, "act_until": t.act_until, "lines": list(t.lines),
            "rights": dict(t.rights), **({"paused": True, "paused_by": list(t.paused_by or (OWNER,))}
                                        if t.paused else {}),
            **({"user": t.user, "source": t.source} if t.user else {}),
            **({"gone": list(t.gone)} if t.gone else {}),
            **({"made_by": t.made_by} if t.made_by else {})}


def idle_days(value: Any, default: int) -> int:
    """assistant_token_idle_days, personal_token_idle_days from a config file: 0 (never) to
    IDLE_DAYS_MAX, a part of a day counts as one; anything else is the default (never "never"
    by mistake)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0:
        return default
    return math.ceil(min(value, IDLE_DAYS_MAX))


# ---------------------------------------------------------------- as text (audit log, notes)
def rights_text(rights: dict[str, str]) -> str:
    """"read, send, restart (asks)"; "none"."""
    return ", ".join(r + (" (asks)" if rights[r] == ASK else "") for r in RIGHTS
                     if r in rights) or "none"


def lines_text(cfg: Optional[AppConfig], lines: Collection[str], most: int = 20) -> str:
    """The lines as the audit log names them: "Router (m-ab12), c-77fe"; "all lines"."""
    if ALL_LINES in lines:
        return "all lines"
    shown = [f"{name} ({k})" if cfg is not None and (name := line_name(cfg, k)) else k
             for k in list(lines)[:most]]
    if len(lines) > most:
        shown.append(f"{len(lines) - most} more")
    return ", ".join(shown) or "no line"


def described(cfg: Optional[AppConfig], t: AssistantToken) -> str:
    """What the token may do, for the audit log."""
    return f"{t.name}: {rights_text(t.rights)}; on {lines_text(cfg, t.lines)}"


def view(cfg: AppConfig, t: AssistantToken) -> dict[str, Any]:
    """What an assistant token may know of itself (GET /api/v1/info): its lines by name."""
    names = line_names(cfg)
    return {"name": t.name, "expires": t.expires or None, "act_until": t.act_until or None,
            "lines": [{"line": k, "name": names[k],
                       "may": {r: t.may(k, r) for r in RIGHTS if t.may(k, r)}}
                      for k in lines_of(cfg, t)]}


# ---------------------------------------------------------------- does it work now
class Stop(NamedTuple):
    """Why an assistant token's request may not go on: the REST API's status, a code and an English
    text for the caller."""
    status: int
    code: str
    text: str


STARTING = Stop(503, "starting", "the server has just started: try again in a moment")


def owner_rests(state: AppState, user: User, created: float, days: int) -> Optional[bool]:
    """Has the LDAP / OIDC account `user` not signed in for `days` (0: that never counts)? The
    sign-ins are kept in memory and read at the start (signins.py); a token made since in a
    session (`created`: signed_in_then) shows it was signed in then. None: they aren't read
    yet."""
    if days <= 0 or user.source not in ("ldap", "oidc"):
        return False
    now = time.time()
    since = now - days * 86400
    if since <= created <= now + signins.GAP:   # (later: from a clock that ran ahead)
        return False
    return state.signins.absent(user, since)


def maker_id(token: ApiToken) -> str:
    """How an assistant token names the REST token it was made with: by its id; the main one
    (api_token_hash) has none, and is another once it was replaced: by its hash's hash."""
    return token.id or MAIN + hashlib.sha256(token.sha256.encode("utf-8", "replace")
                                             ).hexdigest()[:16]


def makers(cfg: AppConfig) -> dict[str, ApiToken]:
    """The REST tokens there are that assistant tokens can have been made with, by maker_id."""
    main = [ApiToken(sha256=cfg.api_token_hash, role=cfg.api_token_role)] \
        if cfg.api_token_hash else []
    return {maker_id(t): t for t in (*main, *cfg.api_tokens, *cfg.personal_tokens)}


def maker_of(cfg: AppConfig, token: AssistantToken) -> Optional[ApiToken]:
    """The REST token it was made with, if there is one."""
    return makers(cfg).get(token.made_by) if token.made_by else None


def signed_in_then(cfg: AppConfig, token: AssistantToken) -> float:
    """The latest time an assistant token shows its account to have been signed in: when it was
    made, or, for one that an access token made, when that one was (0: not known)."""
    if not token.made_by:
        return token.created
    return next((m.created for m in cfg.personal_tokens if m.id == token.made_by), 0.0)


def outlived(token: AssistantToken, there: dict[str, ApiToken],
             now: Optional[float] = None) -> bool:
    """Is the REST token it was made with gone (`there`: makers()), or (with `now`) over? It goes
    with it."""
    if not token.made_by:
        return False
    maker = there.get(token.made_by)
    return maker is None or (now is not None and maker.expired(now))


def _maker_stops(state: AppState, token: AssistantToken, now: Optional[float]) -> Optional[Stop]:
    """Why the REST token an assistant token was made with doesn't work now, which stops it too."""
    cfg = state.config
    maker = maker_of(cfg, token)
    if maker is None or maker.expired(now):
        return Stop(401, "unauthorized", "the token it was made with was revoked, replaced or has "
                                         "expired")
    if not isinstance(maker, PersonalToken):
        return None if ROLE_RANK.get(maker.role, 0) >= ROLE_RANK["operator"] else Stop(
            401, "unauthorized", "the API token it was made with only reads now")
    if cfg.personal_tokens_enabled is not True:
        return Stop(401, "unauthorized", "it was made with an access token, and those are "
                                         "switched off")
    owner = cfg.token_owner(maker)
    if owner is None or ROLE_RANK.get(owner.role, 0) < ROLE_RANK["operator"]:
        return Stop(401, "unauthorized", "the account whose access token made it can't sign in "
                                         "or is no longer an operator")
    rests = owner_rests(state, owner, maker.created, cfg.personal_token_idle_days)
    if rests is None:
        return STARTING
    return Stop(401, "unauthorized", "the access token it was made with rests: its account has "
                f"not signed in for {cfg.personal_token_idle_days} days") if rests else None


def stopped(state: AppState, token: AssistantToken, now: Optional[float] = None) -> Optional[Stop]:
    """Why the token answers nothing now, or None: expired, switched off with all of them, its
    account gone, unable to sign in, below operator or away for too long, paused, all paused."""
    cfg = state.config
    if token.expired(now):
        return Stop(401, "unauthorized", "API token expired")
    if cfg.assistant_tokens_enabled is not True:
        return Stop(401, "unauthorized", "assistant tokens are switched off")
    if token.user:
        owner = cfg.token_owner(token)
        if owner is None:
            return Stop(401, "unauthorized",
                        "the token's account no longer exists or can't sign in")
        if ROLE_RANK.get(owner.role, 0) < ROLE_RANK["operator"]:
            return Stop(401, "unauthorized", "the token's account is no longer an operator")
        rests = owner_rests(state, owner, signed_in_then(cfg, token),
                            cfg.assistant_token_idle_days)
        if rests is None:
            return STARTING
        if rests:
            return Stop(401, "unauthorized", "the token's account has not signed in for "
                        f"{cfg.assistant_token_idle_days} days: the token works again after it "
                        "does")
    if token.made_by and (stop := _maker_stops(state, token, now)):
        return stop
    # (at once, also while the setting is still being saved)
    if state.desk.paused:
        return Stop(403, "paused", "a person paused all assistant tokens")
    if token.paused:
        return Stop(403, "paused", "a person paused this assistant token")
    return None


def at_rest(token: AssistantToken) -> AssistantToken:
    """A paused token (also while all of them are) as POST /mcp gets it, the one route it still
    reaches: the assistant is told in words that a person paused it, where a bare 403 reads as a
    broken server. It has no line, so that nothing there can read or do anything with it."""
    return replaced(token, paused=True, lines=(), gone=())


def live(state: AppState, token_id: str) -> Optional[AssistantToken]:
    """The token as it is now, when it works now (for a check after a wait, and of a running
    job); None: revoked, or stopped()."""
    token = next((t for t in state.config.assistant_tokens if t.id == token_id), None)
    return token if token is not None and stopped(state, token) is None else None


# ---------------------------------------------------------------- the REST API's routes
class Reach(NamedTuple):
    """What a REST request needs: the line its path names ("": none) and the right (ANY_ACT:
    one of ACTING)."""
    line: str
    right: str


MCP_PATH = "/mcp"
_M, _C = r"/api/v1/mappings/(?P<m>[A-Za-z0-9_]{1,64})", r"/api/v1/can/buses/(?P<c>[A-Za-z0-9_]{1,64})"
_H = r"/api/v1/history/(?P<key>[mc]-[A-Za-z0-9_]{1,64})"
_A = r"/api/v1/assistants/reservations/(?P<key>[mc]-[A-Za-z0-9_]{1,64})"
# (method, path, right). Every other route is out of reach: the lists (they name every line),
# the metrics, the settings, what other nodes have, a live pcap stream, and every WebSocket. A
# route whose path names no line and whose right is more than READ checks the line itself
# (web/routes/device.py).
_ROUTES: tuple[tuple[str, re.Pattern[str], str], ...] = tuple(
    (method, re.compile(path), right) for method, path, right in (
        # MCP (its tools check the token themselves) and what the token is (view())
        ("POST", MCP_PATH, READ),
        ("GET", r"/api/v1/info", READ),
        # the state of a line, its settings (without secrets) and its history
        ("GET", _M, READ),
        ("GET", _M + r"/lines", READ),
        ("GET", _C + r"(?:/(?:status|ids|frames|diagnosis|signals(?:/messages)?))?", READ),
        ("GET", _H + r"(?:/(?:sessions|events|export|verify|marks))?", READ),
        # bytes and frames, and what became of the frames sent
        ("POST", _M + r"/exchange", SEND),
        ("POST", _C + r"/send", SEND),
        ("GET", _C + r"/send/[A-Za-z0-9_-]{1,64}", SEND),
        ("DELETE", _C + r"/send/[A-Za-z0-9_-]{1,64}", SEND),
        # DTR / RTS, the reset actions, BREAK and SysRq
        ("POST", _M + r"/lines", CONTROL),
        ("POST", _M + r"/break", CONTROL),
        # saved commands and sequences: the body names the line, a job knows its own
        ("POST", r"/api/v1/console/run", RUN),
        ("GET", r"/api/v1/console/jobs/[A-Za-z0-9_-]{1,64}(?:/transcript)?", RUN),
        ("POST", r"/api/v1/console/jobs/[A-Za-z0-9_-]{1,64}/stop", RUN),
        ("POST", _M + r"/restart", RESTART),
        ("POST", _C + r"/restart", RESTART),
        # its own reservation of a line (the only calls of /assistants it reaches)
        ("POST", _A, ANY_ACT),
        ("DELETE", _A, ANY_ACT),
    ))


def route_right(method: str, path: str) -> Optional[Reach]:
    """The line and the right a REST request needs from an assistant token; None: no assistant token
    reaches this route (the default). `path`: the one the routes are matched against (decoded,
    without the public URL's path: proxy.route_path)."""
    method = "GET" if method == "HEAD" else method
    for m, pattern, right in _ROUTES:
        if m == method and (found := pattern.fullmatch(path)):
            named = found.groupdict()
            line = (f"m-{named['m']}" if named.get("m") else f"c-{named['c']}" if named.get("c")
                    else named.get("key") or "")
            return Reach(line, right)
    return None


def gate(cfg: AppConfig, token: AssistantToken, method: str, path: str
         ) -> tuple[Optional[Stop], Optional[Reach]]:
    """(why the token may not make this request, or None; what it needs). A line that isn't
    there, one that isn't the token's and a route no assistant token reaches get one and the same
    answer: it tells nothing of what else is there."""
    reach = route_right(method, path)
    line = reach.line if reach is not None else ""
    if reach is None or line and not (token.has_line(line) and line_exists(cfg, line)):
        return Stop(403, "forbidden", "this assistant token does not reach this: it has its own "
                    "lines only, for the actions it was given (GET /api/v1/info names them)"), None
    if not line and reach.right == READ:   # (what it is itself, and MCP)
        return None, reach
    lines = [line] if line else lines_of(cfg, token)
    if not any(token.acts_on(k) if reach.right == ANY_ACT else token.may(k, reach.right)
               for k in lines):
        return Stop(403, "forbidden", (
            "this assistant token only reads" if reach.right == ANY_ACT else
            f"this assistant token does not have the right {reach.right!r}")
            + (" on this line" if line else "")), None
    if reach.right != READ and method not in ("GET", "HEAD", "DELETE") and token.act_ended():
        return Stop(403, "act_ended", "the time in which this assistant token may act is over: it "
                    "only reads now"), None
    return None, reach


def of_request(conn: HTTPConnection) -> Optional[AssistantToken]:
    """The assistant token a request acts with (GuardMiddleware put it there); None: it is another
    token's, or a session's."""
    token = getattr(conn.state, "api_token", None)
    return token if isinstance(token, AssistantToken) else None


def role_for(conn: HTTPConnection) -> str:
    """The role a REST handler takes an assistant token's request for: gate() decided by the line
    and the right already, so an action's is an operator's, and a read's a viewer's (no
    secrets)."""
    reach = getattr(conn.state, "device_reach", None)
    return "operator" if reach is not None and reach.right != READ else "viewer"
