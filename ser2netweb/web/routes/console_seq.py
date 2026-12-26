"""The console's command library, sequences, jobs and file transfers (ser2netweb/sequences/)
in the web layer: the REST API under /api/v1/console and the same calls for the console's
commands panel under /api/console.

Each call is written once (a handler of the request and the Who) and offered twice, as the
CAN calls are (routes/can.py):
  /api/v1/console/...  the REST API: a bearer token, which GuardMiddleware checks (a viewer
                       token may only read, and these calls refuse it reading too);
                       English; audited as api_console_*;
  /api/console/...     the web UI: the session cookie (an open-access visitor with the
                       operator role too) and, for a change, the X-CSRF-Token header; the
                       texts in the page's language; audited as console_*.
Answers are JSON, errors {"error": code, "detail": text} (validation errors also "path":
the part of the item that is wrong, "rows" for a bulk run).

Everything here needs an operator or admin (viewers can't type to a device, so they see
no library and run nothing). The shared library is edited by admins, a mapping's by
operators and admins, a personal one by its account (sequences/library.py)."""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Optional

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from ...config import (ROLE_RANK, ConfigError, ConfigWriteError, PersonalToken,
                       console_encoding)
from ... import aitokens, storage
from ...desk import Refused
from ...history.manager import mapping_key
from ...i18n import _
from ...sequences import library as lib
from ...sequences.jobs import (REPEAT_FOR_DEFAULT_S, REPEAT_FOR_MAX_S, WAIT_MAX_S, Job,
                                JobRefused, Who, mapping_refs, parse_targets_csv)
from ...sequences.model import (Command, Sequence, SequenceError, compile_sequence,
                                parse_command, parse_item, parse_sequence, resolve_params)
from ...sequences.regexwork import check_params, check_regexes, probe_sequence
from ...sequences.xmodem import FILE_MAX_BYTES, PROTOCOLS, FileSource, Source
from ...unfinished import first_sent
from . import device
from .common import Ctx, acting_user, client_ip, current_user, person_acts

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection, Request
    from starlette.routing import Route

    from ...state import AppState

API_BASE = "/api/v1/console"
UI_BASE = "/api/console"
JSON_BODY_MAX = 2 * 1024 * 1024     # a library item, a run (with a CSV of a bulk run)
UPLOAD_MAX = FILE_MAX_BYTES + 256 * 1024   # a transfer's file(s), with the form's parts
UPLOAD_FILES_MAX = 16               # files of one YMODEM batch
TRANSCRIPT_TAIL = 200               # entries of a job's status the page asks for
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

Handler = Callable[["Request", Who], Awaitable[Response]]


def who_of_token(request: Request) -> Who:
    """The Who of a REST token (GuardMiddleware put it on the request; a personal access
    token acts as its account, with its account's personal library; an assistant token as itself,
    with its account's library too)."""
    token = getattr(request.state, "api_token", None)
    ip = client_ip(request)
    actor = acting_user(request)   # (the traffic history's name of the job's session)
    if token is None:
        return Who("api-token", "viewer", "api-token", ip, True, actor=actor)
    if isinstance(token, aitokens.AssistantToken):
        return Who(token.audit_label, aitokens.role_for(request), token.audit_label, ip, True,
                   account=token.user, token=token.id, actor=actor)
    if isinstance(token, PersonalToken):
        return Who(token.user, token.role, token.audit_label, ip, True, account=token.user,
                   token=token.id, actor=actor)
    return Who(token.audit_label, token.role, token.audit_label, ip, True, actor=actor)


def job_user(conn: HTTPConnection) -> str:
    """Who a web UI request or console WebSocket acts as for the console jobs (Who.user):
    the account, "(no login) <address>" for an open-access visitor."""
    u = current_user(conn)
    if u is None:
        return ""
    return f"(no login) {client_ip(conn)}" if u.source == "anonymous" else u.username


def who_of_session(request: Request) -> Optional[Who]:
    """The Who of a web UI request (an open-access visitor: per address, no account)."""
    u = current_user(request)
    if u is None:
        return None
    ip = client_ip(request)
    actor = acting_user(request)   # (the traffic history's name of the job's session)
    if u.source == "anonymous":
        return Who(job_user(request), u.role, "(no login)", ip, False, actor=actor)
    return Who(job_user(request), u.role, u.username, ip, False, account=u.username,
               actor=actor)


def _rank(who: Who) -> int:
    return ROLE_RANK.get(who.role, 0)


def _error(status: int, code: str, detail: str = "", **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, **({"detail": detail} if detail else {}), **extra},
                        status_code=status)


def _invalid(e: SequenceError) -> JSONResponse:
    return _error(400, "validation", str(e), path=e.path, message=e.message)


def _not_saved(e: ConfigError) -> JSONResponse:
    if isinstance(e, ConfigWriteError):
        return _error(500, "save_failed", str(e))
    return _error(400, "validation", str(e))


def _wait_s(request: Request) -> float | Response:
    """?wait=N: seconds to wait for the job to end before answering (0 to WAIT_MAX_S: a
    reverse proxy cuts longer requests, so a longer job is polled by its id)."""
    raw = request.query_params.get("wait", "")
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0 <= value <= WAIT_MAX_S:
        return _error(400, "validation", f"wait must be 0 to {WAIT_MAX_S:g} seconds")
    return value


async def _json(request: Request) -> tuple[dict[str, Any], Optional[Response]]:
    try:
        body = await request.json()
    except HTTPException:   # a body over the size limit: 413
        raise
    except Exception:
        return {}, _error(400, "invalid_json")
    if not isinstance(body, dict):
        return {}, _error(400, "invalid_json", "object expected")
    raw = await request.body()
    if (b"\\u" in raw or b"\0" in raw or not raw.isascii()) and (cut := _cut_text(body)):
        return {}, _error(400, "invalid_json", _("{0}: the text holds half of a character "
                                                 "(an emoji cut in two?)").format(cut[1:]),
                          path=cut[1:])
    return body, None


def _cut_text(body: Any) -> str:
    """Where a parsed JSON value holds half of a surrogate pair (a client cut a text inside
    an emoji: it can't be written as UTF-8), as ".vars.a" or ".steps[0].text"; "" when it
    holds none."""
    todo: list[tuple[str, Any]] = [("", body)]
    while todo:
        path, value = todo.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return path or "."
        elif isinstance(value, dict):
            for k, v in value.items():
                name = k.encode("utf-8", "replace").decode("utf-8")
                if name != k:
                    return f"{path}.{name}"
                todo.append((f"{path}.{k}", v))
        elif isinstance(value, list):
            todo += [(f"{path}[{i}]", v) for i, v in enumerate(value)]
    return ""


def _transcript_count(request: Request, who: Who) -> int:
    """?transcript=N: how many of the job's last transcript entries its status has (at most
    10000; none for the REST API and the page's TRANSCRIPT_TAIL without a number)."""
    raw = request.query_params.get("transcript", "")
    if not (raw.isascii() and raw.isdigit()):
        return 0 if who.rest else TRANSCRIPT_TAIL
    digits = raw.lstrip("0")   # (int() refuses thousands of digits)
    return 10000 if len(digits) > 5 else min(int(digits or "0"), 10000)


class ConsoleCalls:
    """The handlers, for both route sets. Built without reading `state` (the route
    builders are called with a stand-in by tests/web/test_route_access.py)."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # ---------------- texts (English for the REST API, the page's language else)
    def _refused(self, who: Who, e: JobRefused) -> JSONResponse:
        status = {"not_found": 404, "unsupported": 409, "busy": 409, "invalid": 400,
                  "limit": 429}.get(e.code, 409)
        if who.rest or (e.code == "invalid" and not e.rows):
            text = str(e)
        else:
            text = {
                "not_found": _("No such mapping (it may have been deleted)."),
                "busy": _("Another job holds the serial port: {0}").format(e),
                "limit": _("Too many jobs are running; try again when some have ended."),
                "invalid": _("Some mappings or values are not right: see the rows."),
            }.get(e.code) or self._unsupported_text(e.why, str(e))
        extra: dict[str, Any] = {}
        if e.why:
            extra["reason"] = e.why
        if e.rows:
            extra["rows"] = e.rows
        if e.job:   # (busy: the job that holds the port)
            extra["job"] = e.job
        return _error(status, e.code, text, **extra)

    @staticmethod
    def _unsupported_text(why: str, english: str) -> str:
        return {
            "kind": _("A serial-to-serial bridge passes data between its two ports: nothing "
                      "is sent to it from here."),
            "modbus": _("The Modbus gateway frames everything on its bus: raw commands would "
                        "corrupt its requests."),
            "read_only": _("The mapping is read-only: nothing is written to its device."),
            "stopped": _("The mapping is not running: start it first."),
            "line": _("The serial port's settings lose bytes of a binary transfer (XON/XOFF "
                      "flow control or fewer than 8 data bits): change them first."),
        }.get(why, english)

    def _no_mapping(self, who: Who) -> JSONResponse:
        return _error(404, "not_found", "no mapping has this id" if who.rest
                      else _("No such mapping (it may have been deleted)."))

    def _no_item(self, who: Who) -> JSONResponse:
        return _error(404, "not_found", "no library item has this id" if who.rest
                      else _("No such command or sequence (it may have been deleted)."))

    def _no_job(self, who: Who) -> JSONResponse:
        return _error(404, "not_found", "no job has this id (finished jobs are kept for a "
                      "while)" if who.rest else _("No such job (finished jobs are kept for a "
                                                  "while)."))

    def _forbidden(self, who: Who, level: str) -> JSONResponse:
        if who.rest:
            text = {"shared": "the shared library is edited with an admin token",
                    "personal": "a personal library belongs to an account: use its personal "
                                "access token"}.get(level, "an operator or admin token is needed")
        else:
            text = {"shared": _("Only admins edit the shared commands."),
                    "personal": _("Personal commands belong to a signed-in account.")}.get(
                level, _("Forbidden: requires the {0} role.").format("operator"))
        return _error(403, "forbidden", text)

    def _audit(self, who: Who, action: str, detail: str) -> None:
        self.state.audit(who.ip, ("api_" if who.rest else "") + action, detail,
                         user=who.label)

    # ---------------- the library
    def _visible(self, who: Who, iid: str) -> Optional[tuple[str, str, dict[str, Any]]]:
        """(level, key, item) of an item the caller may see (a personal one only its
        own), or None."""
        found = lib.find(self.state.config.console_library, iid)
        if found is None:
            return None
        level, key, _item = found
        if level == "personal" and key != who.account:
            return None
        return found

    async def library_list(self, request: Request, who: Who) -> Response:
        cfg = self.state.config
        store = cfg.console_library
        mid = request.query_params.get("mapping", "")
        out: dict[str, Any] = {
            "shared": [lib.view(i, "shared") for i in store.get("shared") or []],
            "account": who.account or None,
            "may_edit": {"shared": lib.may_edit("shared", _rank(who), who.account),
                         "mapping": lib.may_edit("mapping", _rank(who), who.account),
                         "personal": lib.may_edit("personal", _rank(who), who.account)}}
        if mid:
            if cfg.get_mapping(mid) is None:
                return self._no_mapping(who)
            out["mapping"] = [lib.view(i, "mapping", mid)
                              for i in (store.get("mappings") or {}).get(mid, [])]
        if who.account:
            out["personal"] = [lib.view(i, "personal")
                               for i in (store.get("users") or {}).get(who.account, [])]
        lib.forget_others(store)
        return JSONResponse(out)

    async def library_get(self, request: Request, who: Who) -> Response:
        found = self._visible(who, request.path_params["iid"])
        if found is None:
            return self._no_item(who)
        level, key, item = found
        return JSONResponse(lib.view(item, level, key))

    def _level_key(self, who: Who, level: Any, mapping: Any) -> tuple[str, Optional[Response]]:
        if level not in lib.LEVELS:
            return "", _error(400, "validation", "level must be one of shared, mapping, "
                              "personal" if who.rest else _("Choose where to keep it: shared, "
                                                            "this mapping or personal."))
        if level == "mapping":
            if not isinstance(mapping, str) or self.state.config.get_mapping(mapping) is None:
                return "", self._no_mapping(who)
            return mapping, None
        if level == "personal":
            if not who.account:
                return "", self._forbidden(who, "personal")
            return who.account, None
        return "", None

    async def _checked_item(self, body: dict[str, Any]
                            ) -> tuple[Optional[dict[str, Any]], Optional[Response]]:
        """An item to keep, checked (lib.clean_item), its regular expressions tried in the
        regex worker (too slow ones refused: regexwork.probe_sequence)."""
        try:
            item = lib.clean_item(body)
            parsed = parse_item(item)
            if isinstance(parsed, Sequence):
                await probe_sequence(parsed)
        except SequenceError as e:
            return None, _invalid(e)
        return item, None

    async def library_add(self, request: Request, who: Who) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        level, mapping = body.pop("level", None), body.pop("mapping", None)
        key, bad2 = self._level_key(who, level, mapping)
        if bad2 is not None:
            return bad2
        if not lib.may_edit(str(level), _rank(who), who.account, key):
            return self._forbidden(who, str(level))
        item, bad = await self._checked_item(body)
        if bad is not None or item is None:
            return bad or _error(400, "validation")
        item["id"] = lib.new_id()
        if why := lib.size_problem(self.state.config.console_library, item):
            return _error(413, "too_large", why)
        try:
            async with self.state.edit_config():
                items = lib.list_of(self.state.config.console_library, str(level), key)
                if len(items) >= lib.ITEMS_PER_LIST_MAX:
                    raise ConfigError(_("At most {0} commands and sequences can be kept "
                                        "here.").format(lib.ITEMS_PER_LIST_MAX))
                items.append(item)
                if why := lib.size_problem(self.state.config.console_library, item,
                                           replacing=item["id"], counted=True):
                    raise ConfigError(why)   # (another change came first)
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "console_library_add", self._where(item, str(level), key))
        lib.forget_others(self.state.config.console_library)
        return JSONResponse(lib.view(item, str(level), key), status_code=201)

    def _where(self, item: dict[str, Any], level: str, key: str) -> str:
        place = {"shared": "shared", "personal": f"personal ({key})"}.get(level)
        if place is None:
            m = self.state.config.get_mapping(key)
            place = f"mapping {m.name if m else key}"
        return f"{item.get('kind', '')} “{item.get('name', '')}” ({item.get('id')}), {place}"

    async def library_put(self, request: Request, who: Who) -> Response:
        iid = request.path_params["iid"]
        found = self._visible(who, iid)
        if found is None:
            return self._no_item(who)
        level, key, _old = found
        if not lib.may_edit(level, _rank(who), who.account, key if level == "personal" else ""):
            return self._forbidden(who, level)
        body, bad = await _json(request)
        if bad is not None:
            return bad
        given_level, given_mapping = body.pop("level", level), body.pop("mapping", key or None)
        if given_level != level or (level == "mapping" and given_mapping != key):
            return _error(400, "validation", "an item keeps its level: delete it and add it "
                          "elsewhere" if who.rest else _("An item keeps where it is kept: "
                                                         "delete it and add it again "
                                                         "elsewhere."))
        body.pop("id", None)
        item, bad = await self._checked_item(body)
        if bad is not None or item is None:
            return bad or _error(400, "validation")
        item["id"] = iid
        if why := lib.size_problem(self.state.config.console_library, item, replacing=iid):
            return _error(413, "too_large", why)
        try:
            async with self.state.edit_config():
                items = lib.list_of(self.state.config.console_library, level, key)
                for i, old in enumerate(items):
                    if old.get("id") == iid:
                        replaced = lib.size_of(old)
                        items[i] = item
                        break
                else:
                    raise ConfigError(_("The item was deleted meanwhile."))
                if why := lib.size_problem(self.state.config.console_library, item,
                                           replacing=iid, counted=True,
                                           replaced_size=replaced):
                    raise ConfigError(why)
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "console_library_update", self._where(item, level, key))
        lib.forget_others(self.state.config.console_library)
        return JSONResponse(lib.view(item, level, key))

    async def library_delete(self, request: Request, who: Who) -> Response:
        iid = request.path_params["iid"]
        found = self._visible(who, iid)
        if found is None:
            return self._no_item(who)
        level, key, item = found
        if not lib.may_edit(level, _rank(who), who.account, key if level == "personal" else ""):
            return self._forbidden(who, level)
        try:
            async with self.state.edit_config():
                items = lib.list_of(self.state.config.console_library, level, key)
                items[:] = [i for i in items if i.get("id") != iid]
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "console_library_delete", self._where(item, level, key))
        lib.forget_others(self.state.config.console_library)
        return JSONResponse({"deleted": iid})

    # ---------------- what runs
    def _what(self, who: Who, body: dict[str, Any]
              ) -> tuple[Optional[Command | Sequence], str, str, Optional[Response]]:
        """The command or sequence of a run or preview: a library item ("item": its id),
        or one given whole ("sequence" / "command")."""
        try:
            if "item" in body:
                found = self._visible(who, str(body["item"]))
                if found is None:
                    return None, "", "", self._no_item(who)
                level, _key, item = found
                kind = item.get("kind") or ("sequence" if "steps" in item else "command")
                parsed: Command | Sequence = parse_sequence(item) if kind == "sequence" \
                    else parse_command(item)
                return parsed, str(item.get("id")), level, None
            if isinstance(body.get("sequence"), dict):
                return parse_sequence(body["sequence"], "sequence"), "", "", None
            if isinstance(body.get("command"), dict):
                return parse_command(body["command"], "command"), "", "", None
        except SequenceError as e:
            return None, "", "", _invalid(e)
        return None, "", "", _error(400, "validation", "give an item (a library id), a "
                                    "sequence or a command" if who.rest
                                    else _("Choose a command or a sequence."))

    async def preview(self, request: Request, who: Who) -> Response:
        """The steps as they would be sent, with the values filled in."""
        body, bad = await _json(request)
        if bad is not None:
            return bad
        what, _iid, _level, bad = self._what(who, body)
        if bad is not None or what is None:
            return bad or _error(400, "validation")
        seq = what.as_sequence() if isinstance(what, Command) else what
        mapping = self.state.config.get_mapping(str(body.get("mapping") or ""))
        from ...config import console_encoding
        enc = console_encoding(mapping.options) if mapping is not None else "utf-8"
        try:
            values = resolve_params(seq, body.get("params"))
            await check_regexes(seq)
            await check_params(seq, values)
            actions = compile_sequence(seq, values, enc)
        except SequenceError as e:
            return _invalid(e)
        return JSONResponse({"name": seq.name, "params": values, "encoding": enc,
                             "steps": [a.preview() for a in actions]})

    def _lookup(self) -> Callable[[str], Optional[str]]:
        """mapping_refs() of the mappings there are now."""
        return mapping_refs(self.state.config.mappings)

    async def _targets(self, seq: Sequence, body: dict[str, Any]) -> list[tuple[str, Any]]:
        if isinstance(body.get("csv"), str):   # (a long one takes a while)
            return await asyncio.to_thread(parse_targets_csv, body["csv"], seq, self._lookup())
        targets = body.get("targets")
        if not isinstance(targets, list) or not all(
                isinstance(t, dict) and isinstance(t.get("mapping"), str) for t in targets):
            raise SequenceError("targets", _("must be a list of {\"mapping\": id, \"params\": "
                                             "{...}}"))
        return [(t["mapping"], t.get("params") or {}) for t in targets]

    async def targets(self, request: Request, who: Who) -> Response:
        """A bulk run's table from a CSV (the page fills its table with it)."""
        body, bad = await _json(request)
        if bad is not None:
            return bad
        what, _iid, _level, bad = self._what(who, body)
        if bad is not None or what is None:
            return bad or _error(400, "validation")
        if isinstance(what, Command):
            return _error(400, "validation", "a command has no parameters" if who.rest
                          else _("A command has no parameters."))
        try:
            got = await asyncio.to_thread(parse_targets_csv, str(body.get("csv") or ""), what,
                                          self._lookup())
        except SequenceError as e:
            return _invalid(e)
        cfg = self.state.config
        return JSONResponse({"targets": [
            {"mapping": mid, "name": (cfg.get_mapping(mid) or _Nameless()).name, "params": p}
            for mid, p in got]})

    async def _acts(self, who: Who, mids: Iterable[str], how: str) -> None:
        """A person's job is about to start (or to be stopped): assistants lose the mappings."""
        await person_acts(self.state, who.actor, (mapping_key(m) for m in mids if m), how, who.ip)

    async def run(self, request: Request, who: Who) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        what, iid, level, bad = self._what(who, body)
        if bad is not None or what is None:
            return bad or _error(400, "validation")
        jobs = self.state.sequences
        bulk = "targets" in body or "csv" in body
        checked = False
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        if (token := aitokens.of_request(request)) is not None:
            bad = await self._may_run(request, who, token, body, what, iid, level, bulk)
            if bad is not None:
                return bad
            checked = True   # (nothing is waited for from here to its start)
        try:
            if isinstance(what, Command):
                if bulk:
                    return _error(400, "validation", "a command runs on one mapping" if who.rest
                                  else _("A command runs on one mapping."))
                await self._acts(who, [str(body.get("mapping") or "")], "ran a saved command")
                job = jobs.start_command(str(body.get("mapping") or ""), what, who, item=iid,
                                         level=level, repeat_for_s=body.get("repeat_for_s"),
                                         repeat_count=body.get("repeat_count"))
                device.note_job(request, self.state, f"m-{job.mapping_id}", job.id)
            elif bulk:
                targets = await self._targets(what, body)
                await self._acts(who, (mid for mid, _params in targets), "ran a sequence")
                group = await jobs.start_bulk(what, targets, who, item=iid, level=level)
                if wait:
                    await asyncio.gather(*(jobs.wait(j, wait) for j in group.running_jobs()))
                status = group.status()
                return JSONResponse({"bulk": status},
                                    status_code=200 if status["state"] == "done" else 202)
            else:
                await self._acts(who, [str(body.get("mapping") or "")], "ran a sequence")
                job = await jobs.start_sequence(str(body.get("mapping") or ""), what,
                                                body.get("params"), who, item=iid,
                                                level=level, checked=checked)
                device.note_job(request, self.state, f"m-{job.mapping_id}", job.id)
        except SequenceError as e:
            return _invalid(e)
        except JobRefused as e:
            return self._refused(who, e)
        try:
            ended = await device.during(request, jobs.wait(job, wait)) if wait else False
        except Refused as e:
            return device.ended(request, e, job=job.id)
        return JSONResponse({"job": job.status()}, status_code=200 if ended else 202)

    async def _may_run(self, request: Request, who: Who, token: aitokens.AssistantToken,
                       body: dict[str, Any], what: Command | Sequence, iid: str, level: str,
                       bulk: bool) -> Optional[Response]:
        """Before an assistant token's run: only what a person saved, on one line of its own, once
        the desk lets it (routes/device.py). None: go on."""
        if not iid or bulk:
            return _error(400, "validation", "an assistant token runs saved commands and sequences "
                                             "only, on one mapping: give item (a library id) "
                                             "and mapping")
        mid = str(body.get("mapping") or "")
        mapping = self.state.config.get_mapping(mid)
        if mapping is None or not token.may(f"m-{mid}", aitokens.RUN):
            return self._no_mapping(who)
        found = self._visible(who, iid)
        if found is None or (level == "mapping" and found[1] != mid):
            return self._no_item(who)   # (another line's own: as one that doesn't exist)
        seq = what.as_sequence() if isinstance(what, Command) else what
        try:
            values = {} if isinstance(what, Command) else resolve_params(seq, body.get("params"))
            await check_regexes(seq)
            await check_params(seq, values)
            actions = compile_sequence(seq, values, console_encoding(mapping.options))
        except SequenceError as e:
            return _invalid(e)
        run = device.SavedRun(self.state, mid, iid, what, values, body.get("repeat_for_s"),
                              body.get("repeat_count"))
        action, first = run.action(), first_sent(actions)
        if first and (no := device.unfinished(request, self.state, f"m-{mid}", action, first)):
            return no
        if no := await device.permit(request, self.state, f"m-{mid}", action):
            return no
        if first and (no := device.unfinished(request, self.state, f"m-{mid}", action, first)):
            return no
        if run.changed(action):
            return _error(409, "changed", "nothing was started: what is saved was changed "
                                          "meanwhile. Look at it, then run it again if it is "
                                          "still what you want")
        return None

    # ---------------- jobs
    def _job(self, request: Request) -> Optional[Job]:
        return self.state.sequences.get(request.path_params["jid"])

    async def jobs_list(self, request: Request, who: Who) -> Response:
        mid = request.query_params.get("mapping", "")
        return JSONResponse({"jobs": self.state.sequences.listing(mid)})

    async def job_get(self, request: Request, who: Who) -> Response:
        """A job's status: a running one from memory, a finished one from disk."""
        jid = request.path_params["jid"]
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        if not await device.own_job(request, self.state, jid):
            return self._no_job(who)
        job = self._job(request)
        if job is not None and wait:
            try:
                await device.reading(request, self.state, self.state.sequences.wait(job, wait),
                                     f"m-{job.mapping_id}")
            except Refused as e:
                return device.refused(e)
        status = await self.state.sequences.status_of(
            jid, transcript=_transcript_count(request, who))
        if status is None:
            return self._no_job(who)
        return JSONResponse(status)

    async def job_transcript(self, request: Request, who: Who) -> Response:
        jid = request.path_params["jid"]
        if not await device.own_job(request, self.state, jid):
            return self._no_job(who)
        text = await self.state.sequences.transcript_text(jid)
        if text is None:
            return self._no_job(who)
        return Response(text.encode("utf-8"), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="job-{jid}.txt"'})

    async def job_stop(self, request: Request, who: Who) -> Response:
        if not await device.own_job(request, self.state, request.path_params["jid"]):
            return self._no_job(who)
        if (job := self._job(request)) is not None and job.running:
            await self._acts(who, [job.mapping_id], "stopped a job")
        status = self.state.sequences.stop(request.path_params["jid"], who)
        if status is None:
            return self._no_job(who)
        return JSONResponse(status)

    async def bulk_get(self, request: Request, who: Who) -> Response:
        group = self.state.sequences.get_bulk(request.path_params["bid"])
        if group is None:
            return self._no_job(who)
        return JSONResponse(group.status())

    async def bulk_stop(self, request: Request, who: Who) -> Response:
        group = self.state.sequences.stop_bulk(request.path_params["bid"], who)
        if group is None:
            return self._no_job(who)
        return JSONResponse(group.status())

    async def writers(self, request: Request, who: Who) -> Response:
        try:
            return JSONResponse(self.state.sequences.writers(request.path_params["mid"]))
        except JobRefused as e:
            return self._refused(who, e)

    async def mappings(self, request: Request, who: Who) -> Response:
        """The mappings and whether a job can run on each now (the bulk dialog)."""
        from ...sequences.port import unsupported_code
        out = []
        for m in self.state.config.mappings:
            code, _text = unsupported_code(m, self.state.supervisor.get_runner(m.id))
            out.append({"id": m.id, "name": m.name, "supported": not code, "reason": code})
        return JSONResponse({"mappings": out})

    # ---------------- file transfers
    async def transfer_start(self, request: Request, who: Who) -> Response:
        """POST .../transfers?mapping=&protocol=: the file as the body
        (application/octet-stream, ?name= its name) or a multipart form with "file" parts
        (YMODEM: several), at most FILE_MAX_BYTES in all."""
        q = request.query_params
        mid, protocol = q.get("mapping", ""), q.get("protocol", "")
        if protocol not in PROTOCOLS:
            return _error(400, "validation", f"protocol must be one of {', '.join(PROTOCOLS)}"
                          if who.rest else _("Choose XMODEM, XMODEM-1K or YMODEM."))
        if self.state.config.get_mapping(mid) is None:
            return self._no_mapping(who)
        await self._acts(who, [mid], "sent a file")
        try:   # (before the body is read: a refused transfer doesn't upload 64 MB first)
            self.state.sequences.transfer_problem(mid)
        except JobRefused as e:
            return self._refused(who, e)
        folder = self.state.sequences.transfers_dir()
        paths: list[tuple[str, str]] = []

        def cleanup() -> None:
            for path, _name in paths:
                with contextlib.suppress(OSError):
                    os.remove(path)

        try:
            await asyncio.to_thread(os.makedirs, folder, exist_ok=True)
            await asyncio.to_thread(storage.check_space, folder)
            ctype = request.headers.get("content-type", "")
            if ctype.startswith("multipart/form-data"):
                form = await request.form(max_files=UPLOAD_FILES_MAX,
                                          max_part_size=FILE_MAX_BYTES)
                try:
                    for _field, part in form.multi_items():
                        if isinstance(part, str):
                            continue
                        name = os.path.basename((part.filename or "file.bin").replace("\\", "/"))
                        path = os.path.join(folder, f"{secrets.token_hex(6)}-"
                                                    f"{_SAFE_NAME.sub('_', name)[-80:]}")
                        paths.append((path, name))
                        await asyncio.to_thread(_copy, part.file, path)
                finally:
                    await form.close()
            else:
                name = os.path.basename((q.get("name", "") or "file.bin").replace("\\", "/"))
                path = os.path.join(folder, f"{secrets.token_hex(6)}-"
                                            f"{_SAFE_NAME.sub('_', name)[-80:]}")
                paths.append((path, name))
                await _receive(request, path)
            sizes = [await asyncio.to_thread(os.path.getsize, p) for p, _n in paths]
            if not paths or not any(sizes):
                cleanup()
                return _error(400, "validation", "no file was sent" if who.rest
                              else _("Choose a file to send."))
            if sum(sizes) > FILE_MAX_BYTES:
                cleanup()
                return _error(413, "too_large", f"at most {FILE_MAX_BYTES} bytes")
            sources: list[Source] = [FileSource(p, n) for p, n in paths]
        except storage.LowSpace as e:
            cleanup()
            return _error(507, "low_space", str(e) if who.rest
                          else _("The disk is almost full: {0}").format(e))
        except OSError as e:
            cleanup()
            return _error(500, "save_failed", str(e) if who.rest
                          else _("The file can’t be kept on the server: {0}").format(e))
        except BaseException:   # (over the size limit: 413; the client went away)
            cleanup()
            raise
        await self._acts(who, [mid], "sent a file")   # (the upload may have taken long)
        try:
            job = self.state.sequences.start_transfer(mid, protocol, sources, who,
                                                      cleanup=cleanup)
        except JobRefused as e:
            return self._refused(who, e)
        return JSONResponse({"job": job.status()}, status_code=202)


class _Nameless:
    name = ""


def _copy(src: Any, path: str) -> None:
    with open(path, "xb") as out:
        while chunk := src.read(64 * 1024):
            out.write(chunk)


async def _receive(request: Request, path: str) -> None:
    """The request's body streamed into a new file at `path` (written in a worker thread)."""
    fh = await asyncio.to_thread(open, path, "xb")
    size = 0
    buf = bytearray()
    try:
        async for chunk in request.stream():
            buf += chunk
            size += len(chunk)
            if size > FILE_MAX_BYTES:
                raise HTTPException(413)
            if len(buf) >= 256 * 1024:
                data, buf = bytes(buf), bytearray()
                await asyncio.to_thread(fh.write, data)
        if buf:
            await asyncio.to_thread(fh.write, bytes(buf))
    finally:
        await asyncio.to_thread(fh.close)


# ---------------------------------------------------------------- the routes
# (method, path under the base, the role it needs, ConsoleCalls method, body limit)
CALLS: tuple[tuple[str, str, str, str, int], ...] = (
    ("GET", "/library", "operator", "library_list", 0),
    ("POST", "/library", "operator", "library_add", JSON_BODY_MAX),
    ("GET", "/library/{iid}", "operator", "library_get", 0),
    ("PUT", "/library/{iid}", "operator", "library_put", JSON_BODY_MAX),
    ("DELETE", "/library/{iid}", "operator", "library_delete", 0),
    ("POST", "/preview", "operator", "preview", JSON_BODY_MAX),
    ("POST", "/targets", "operator", "targets", JSON_BODY_MAX),
    ("POST", "/run", "operator", "run", JSON_BODY_MAX),
    ("GET", "/jobs", "operator", "jobs_list", 0),
    ("GET", "/jobs/{jid}", "operator", "job_get", 0),
    ("GET", "/jobs/{jid}/transcript", "operator", "job_transcript", 0),
    ("POST", "/jobs/{jid}/stop", "operator", "job_stop", 0),
    ("GET", "/bulks/{bid}", "operator", "bulk_get", 0),
    ("POST", "/bulks/{bid}/stop", "operator", "bulk_stop", 0),
    ("GET", "/mappings", "operator", "mappings", 0),
    ("GET", "/mappings/{mid}/writers", "operator", "writers", 0),
    ("POST", "/transfers", "operator", "transfer_start", UPLOAD_MAX),
    # a transfer is a job: these are GET /jobs/{jid} and POST /jobs/{jid}/stop
    ("GET", "/transfers/{jid}", "operator", "job_get", 0),
    ("POST", "/transfers/{jid}/cancel", "operator", "job_stop", 0),
)


def _api_endpoint(handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        who = who_of_token(request)
        if _rank(who) < ROLE_RANK[role]:
            return _error(403, "forbidden", f"an {role} or admin token is needed")
        return await device.recorded(request, handler(request, who))
    return endpoint


def _ui_endpoint(ctx: Ctx, handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        if deny := ctx.require_role(request, role):
            return deny
        who = who_of_session(request)
        if who is None:   # (the session gate let nothing else in)
            return _error(401, "unauthorized")
        return await handler(request, who)
    return endpoint


def _routes(base: str, calls: ConsoleCalls,
            wrap: Callable[[Handler, str], Callable[..., Any]]) -> list[Route]:
    from ..starlette_compat import Route as LimitedRoute
    return [LimitedRoute(base + path, wrap(getattr(calls, name), role), methods=[method],
                         max_body_size=limit or None)
            for method, path, role, name, limit in CALLS]


def api_routes(state: AppState) -> list[Route]:
    """The REST API's console calls (build_api_routes takes them in)."""
    return _routes(API_BASE, ConsoleCalls(state), _api_endpoint)


def routes(ctx: Ctx) -> list[Route]:
    """The web UI's console calls, for the commands panel."""
    return _routes(UI_BASE, ConsoleCalls(ctx.state),
                   lambda handler, role: _ui_endpoint(ctx, handler, role))


# ---------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    step = {"type": "object", "description": "A step: {\"type\": \"send\", \"text\" | \"hex\" | "
            "\"key\", \"eol\", \"echo\"}, {\"type\": \"wait\" | \"verify\", \"text\" | \"regex\", "
            "\"timeout_s\"}, {\"type\": \"delay\", \"seconds\"}, {\"type\": \"line\", "
            "\"action\" (a line action of the mapping) | \"set\" (a DTR / RTS pattern; feature "
            "lines)}; each may have a \"note\". "
            "Keys: ctrl-a .. ctrl-z, esc, enter, tab, backspace, delete, space, break (a "
            "serial BREAK, \"ms\" milliseconds long, feature break). {name} in a send's text or hex and in a pattern is a parameter.",
            "properties": {
                "type": {"type": "string", "enum": ["send", "wait", "verify", "delay", "line"]},
                "text": {"type": "string"}, "hex": {"type": "string"},
                "key": {"type": "string"}, "regex": {"type": "string"},
                "eol": {"type": "string", "enum": ["cr", "lf", "crlf", "none"]},
                "echo": {"type": "boolean"}, "timeout_s": {"type": "number"},
                "ms": {"type": "integer"}, "action": {"type": "string"}, "set": {"type": "string"},
                "seconds": {"type": "number"}, "note": {"type": "string"}}}
    pattern = {"type": "object", "properties": {"text": {"type": "string"},
                                                "regex": {"type": "string"}}}
    param = {"type": "object", "properties": {
        "name": {"type": "string"}, "label": {"type": "string"},
        "kind": {"type": "string", "enum": ["text", "integer", "ipv4", "mac", "hex", "choice"]},
        "default": {"type": "string"}, "pattern": {"type": "string",
                                                   "description": "a value must match it whole"},
        "choices": {"type": "array", "items": {"type": "string"}}}}
    sequence = {"type": "object", "required": ["name", "steps"], "properties": {
        "kind": {"type": "string", "enum": ["sequence"]},
        "name": {"type": "string"}, "description": {"type": "string"},
        "eol": {"type": "string", "enum": ["cr", "lf", "crlf", "none"],
                "description": "the line ending of a text send (default cr)"},
        "char_delay_ms": {"type": "number"}, "line_delay_ms": {"type": "number"},
        "echo": {"type": "boolean", "description": "check that the device echoes each text "
                                                   "line before its line ending goes out"},
        "echo_timeout_s": {"type": "number"}, "timeout_s": {"type": "number"},
        "errors": {"type": "array", "items": pattern,
                   "description": "texts or regexes that fail the run when the device sends "
                                  "them"},
        "params": {"type": "array", "items": param},
        "steps": {"type": "array", "items": step}}}
    command = {"type": "object", "required": ["name"], "properties": {
        "kind": {"type": "string", "enum": ["command"]},
        "name": {"type": "string"}, "description": {"type": "string"},
        "text": {"type": "string"}, "hex": {"type": "string"}, "key": {"type": "string"},
        "eol": {"type": "string", "enum": ["cr", "lf", "crlf", "none"]},
        "repeat_s": {"type": "number", "description": "send it every this many seconds "
                                                      "until stopped (0.1-86400)"}}}
    item = {"type": "object", "description": "A command or a sequence of the library, with "
            "`id`, `level` (shared, mapping, personal), `mapping` (a mapping's), `problem` (why "
            "it can't run here, for an item this version can't read)",
            "properties": {"id": {"type": "string"}, "kind": {"type": "string"},
                           "level": {"type": "string", "enum": list(lib.LEVELS)},
                           "mapping": {"type": "string"}, "problem": {"type": "string"},
                           "name": {"type": "string"}}, "additionalProperties": True}
    job = {"type": "object", "properties": {
        "id": {"type": "string"},
        "kind": {"type": "string", "enum": ["sequence", "command", "repeat", "transfer",
                                            "program"]},
        "mapping": {"type": "string"}, "mapping_name": {"type": "string"},
        "title": {"type": "string"}, "item": {"type": "string"},
        "level": {"type": "string"}, "by": {"type": "string"}, "origin": {"type": "string",
                                                                          "enum": ["web", "api"]},
        "exclusive": {"type": "boolean", "description": "it holds the port: other writers' "
                                                        "data is discarded and counted"},
        "params": {"type": "object"},
        "state": {"type": "string", "enum": ["queued", "running", "done", "failed",
                                             "stopped", "interrupted"],
                  "description": "interrupted: ser2netweb stopped while it ran"},
        "started": {"type": "number"}, "ended": {"type": "number", "nullable": True},
        "step": {"type": "integer", "nullable": True}, "steps_total": {"type": "integer"},
        "bulk": {"type": "string"},
        "progress": {"type": "object", "description": "a transfer: protocol, crc, bytes, total, "
                                                      "blocks, retries, file; a repeat: sent, "
                                                      "missed, every_s, ends_at, count"},
        "discarded": {"type": "object", "description": "what other writers sent meanwhile: "
                                                       "bytes, sources [{source, bytes, breaks, "
                                                       "settings, messages}]"},
        "result": {"type": "object", "description": "state, reason (timeout, verify, echo, "
                                                    "error_pattern, port, mapping_stopped, "
                                                    "stopped, busy, cancelled, transfer, "
                                                    "regex, regex_unavailable, ...), "
                                                    "detail, step, bytes_sent, steps [{index, "
                                                    "type, shown, state, detail, ms}]"},
        "transcript": {"type": "array", "items": {"type": "object"},
                       "description": "with ?transcript=N: the last N entries {t, kind, text}"}}}
    def obj(description: str, **props: Any) -> dict[str, Any]:
        return {"type": "object", "description": description, "properties": props}

    return {"ConsoleStep": step, "ConsoleSequence": sequence, "ConsoleCommand": command,
            "ConsoleItem": item, "ConsoleJob": job,
            "ConsoleJobs": obj("The jobs", jobs={"type": "array", "items": {
                "$ref": "#/components/schemas/ConsoleJob"}}),
            "ConsoleRun": obj("A run started: `job` (one mapping) or `bulk` (many)",
                              job={"$ref": "#/components/schemas/ConsoleJob"},
                              bulk={"$ref": "#/components/schemas/ConsoleBulk"}),
            "ConsolePreview": obj("What would be sent", name={"type": "string"},
                                  params={"type": "object"}, encoding={"type": "string"},
                                  steps={"type": "array", "items": {"type": "object"}}),
            "ConsoleTargets": obj("A bulk run's mappings and values",
                                  targets={"type": "array", "items": {"type": "object"}}),
            "ConsoleMappings": obj("The mappings", mappings={"type": "array", "items": {
                "type": "object"}}),
            "ConsoleWriters": obj("Whether a job can run on the mapping, who else writes to "
                                  "it (kind: client, console, udp, mqtt, poll) and the job "
                                  "that holds it", supported={"type": "boolean"},
                                  reason={"type": "string"}, detail={"type": "string"},
                                  writers={"type": "array", "items": {"type": "object"}},
                                  held_by={"type": "object", "nullable": True}),
            "ConsoleBulk": {"type": "object", "properties": {
                "id": {"type": "string"}, "title": {"type": "string"},
                "state": {"type": "string", "enum": ["running", "done"]},
                "counts": {"type": "object"},
                "jobs": {"type": "array", "items": {"$ref": "#/components/schemas/ConsoleJob"}}}},
            "ConsoleLibrary": {"type": "object", "properties": {
                "shared": {"type": "array", "items": {"$ref": "#/components/schemas/ConsoleItem"}},
                "mapping": {"type": "array", "items": {"$ref": "#/components/schemas/ConsoleItem"}},
                "personal": {"type": "array",
                             "items": {"$ref": "#/components/schemas/ConsoleItem"}},
                "account": {"type": "string", "nullable": True},
                "may_edit": {"type": "object"}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    json_body = {"required": True, "content": {"application/json": {"schema": {
        "type": "object"}}}}
    who = (" An operator or admin token (feature `console-sequences`, API 1.10.0).")
    iid = {"name": "iid", "in": "path", "required": True, "schema": {"type": "string"}}
    jid = {"name": "jid", "in": "path", "required": True, "schema": {"type": "string"}}
    bid = {"name": "bid", "in": "path", "required": True, "schema": {"type": "string"}}
    mid = {"name": "mid", "in": "path", "required": True, "schema": {"type": "string"}}
    mapping_q = {"name": "mapping", "in": "query", "required": False,
                 "schema": {"type": "string"}, "description": "a mapping's id"}
    wait_q = {"name": "wait", "in": "query", "required": False,
              "schema": {"type": "number", "minimum": 0, "maximum": WAIT_MAX_S},
              "description": f"wait up to this many seconds (at most {WAIT_MAX_S:g}: reverse "
                             "proxies cut longer requests) for the job to end; a longer job "
                             "is polled by its id"}
    return {
        "/console/library": {
            "get": op("The console command library: shared, a mapping's, your own",
                      ("200", "ConsoleLibrary", "the items"), operator=True,
                      parameters=[mapping_q],
                      description="`mapping` adds that mapping's items; `personal` is the "
                                  "calling account's (a personal access token), absent for an "
                                  "admin-issued token." + who),
            "post": op("Add a command or a sequence to the library",
                       ("201", "ConsoleItem", "the item"), "BadRequest", write=True,
                       body=json_body,
                       description="Body: the item (ConsoleCommand or ConsoleSequence, with "
                                   "`kind`) plus `level` (shared: admin; mapping: with "
                                   "`mapping`; personal: a personal access token's account). "
                                   "400 validation (`path` names the part)." + who)},
        "/console/library/{iid}": {
            "get": op("A library item", ("200", "ConsoleItem", "the item"), "NotFound",
                      operator=True, parameters=[iid], description=who.strip()),
            "put": op("Replace a library item (it keeps its level)",
                      ("200", "ConsoleItem", "the item"), "BadRequest", "NotFound",
                      write=True, parameters=[iid], body=json_body, description=who.strip()),
            "delete": op("Delete a library item", ("200", "Deleted", "deleted"), "NotFound",
                         write=True, parameters=[iid], description=who.strip())},
        "/console/preview": {
            "post": op("The steps of a command or sequence as they would be sent",
                       ("200", "ConsolePreview", "name, params (the values used), encoding, "
                        "steps [{index, type, shown, bytes}]"), "BadRequest", write=True,
                       body=json_body,
                       description="Body {\"item\": id | \"sequence\": {...} | \"command\": "
                                   "{...}, \"params\": {name: value}, \"mapping\": its console "
                                   "encoding}. Nothing is sent." + who)},
        "/console/targets": {
            "post": op("A bulk run's mappings and values from CSV",
                       ("200", "ConsoleTargets", "targets [{mapping, name, params}]"),
                       "BadRequest", write=True, body=json_body,
                       description="Body {\"item\" | \"sequence\", \"csv\": a header row with "
                                   "`mapping` (id or name) and the parameters' names, a row "
                                   "per mapping}." + who)},
        "/console/run": {
            "post": op("Run a command or a sequence on one mapping or many",
                       ("202", "ConsoleRun", "{\"job\": ConsoleJob} or {\"bulk\": ConsoleBulk}"),
                       "BadRequest", "NotFound", "Conflict", write=True, body=json_body,
                       parameters=[wait_q],
                       description="Body {\"item\": id | \"sequence\": {...} | \"command\": "
                                   "{...}} and {\"mapping\": id, \"params\": {...}} for one "
                                   "mapping, or {\"targets\": [{\"mapping\", \"params\"}]} / "
                                   "{\"csv\": text} for many at once. A sequence holds the "
                                   "port: what other clients send meanwhile is discarded or "
                                   "refused and counted (`discarded`). A command with "
                                   "repeat_s repeats for `repeat_for_s` seconds (default "
                                   f"{REPEAT_FOR_DEFAULT_S:g}, at most {REPEAT_FOR_MAX_S:g}) "
                                   "and, with `repeat_count`, at most that many times "
                                   "(`progress.ends_at`), until stopped. With ?wait=N the answer "
                                   "comes when the job ended (200) or after N seconds (202, "
                                   "still running). 409 unsupported (`reason`: kind, modbus, "
                                   "read_only, stopped) or busy (another job holds the port: "
                                   "`job` is its id), and for an assistant token changed (the item "
                                   "was edited while a person was asked about it: nothing was "
                                   "started); 400 validation, or invalid with `rows` "
                                   "for a bulk run; "
                                   "429 limit." + who)},
        "/console/jobs": {
            "get": op("The jobs: running, then the finished ones kept",
                      ("200", "ConsoleJobs", "{\"jobs\": [ConsoleJob]}"), operator=True,
                      parameters=[mapping_q],
                      description="Finished jobs are kept on disk (data/jobs: the last 500 or "
                                  "200 MB, the oldest go first) and listed after a restart; a "
                                  "job that was running when ser2netweb stopped is "
                                  "`interrupted`." + who)},
        "/console/jobs/{jid}": {
            "get": op("A job's status and result", ("200", "ConsoleJob", "the job"),
                      "NotFound", operator=True,
                      parameters=[jid, wait_q,
                                  {"name": "transcript", "in": "query", "required": False,
                                   "schema": {"type": "integer"},
                                   "description": "the last N transcript entries"}],
                      description=who.strip())},
        "/console/jobs/{jid}/transcript": {
            "get": {"summary": "A job's transcript as a text file",
                    "security": [{"bearerAuth": []}],
                    "description": "What was sent and received, with times." + who,
                    "parameters": [jid],
                    "responses": {"200": {"description": "text/plain", "content": {
                        "text/plain": {"schema": {"type": "string"}}}},
                        **{code: {"$ref": f"#/components/responses/{name}"} for code, name in (
                            ("401", "Unauthorized"), ("403", "Forbidden"),
                            ("404", "NotFound"), ("503", "SetupIncomplete"))}}}},
        "/console/jobs/{jid}/stop": {
            "post": op("Stop a job (a transfer sends a run of CANs)", ("200", "ConsoleJob", "the job"),
                       "NotFound", write=True, parameters=[jid], description=who.strip())},
        "/console/bulks/{bid}": {
            "get": op("A bulk run: its jobs, one per mapping", ("200", "ConsoleBulk", "the run"),
                      "NotFound", operator=True, parameters=[bid], description=who.strip())},
        "/console/bulks/{bid}/stop": {
            "post": op("Stop every job of a bulk run", ("200", "ConsoleBulk", "the run"),
                       "NotFound", write=True, parameters=[bid], description=who.strip())},
        "/console/mappings": {
            "get": op("The mappings and whether a job can run on each now",
                      ("200", "ConsoleMappings", "{\"mappings\": [{id, name, supported, "
                       "reason}]}"),
                      operator=True, description=who.strip())},
        "/console/mappings/{mid}/writers": {
            "get": op("Who else writes to a mapping now (what a sequence would discard)",
                      ("200", "ConsoleWriters", "supported, reason, writers [{kind, label}], "
                       "held_by"), "NotFound", operator=True, parameters=[mid],
                      description=who.strip())},
        "/console/transfers": {
            "post": {"summary": "Send a file with XMODEM or YMODEM",
                     "security": [{"bearerAuth": []}],
                     "description": "Query `mapping`, `protocol` (xmodem: 128-byte blocks, "
                                    "checksum or CRC-16 as the receiver asks; xmodem-1k; "
                                    "ymodem: batch with name and size), `name` (a raw body's "
                                    "file name). Body: the file (application/octet-stream) or "
                                    "a multipart form with `file` parts (YMODEM: several), at "
                                    f"most {FILE_MAX_BYTES} bytes in all. Start the receiver "
                                    "first (loadx, loady, rx). The job holds the port; GET "
                                    "/console/transfers/{jid} has its progress, POST "
                                    "/console/transfers/{jid}/cancel cancels it." + who,
                     "parameters": [
                         {"name": "mapping", "in": "query", "required": True,
                          "schema": {"type": "string"}},
                         {"name": "protocol", "in": "query", "required": True,
                          "schema": {"type": "string", "enum": list(PROTOCOLS)}},
                         {"name": "name", "in": "query", "required": False,
                          "schema": {"type": "string"}}],
                     "requestBody": {"required": True, "content": {
                         "application/octet-stream": {"schema": {"type": "string",
                                                                 "format": "binary"}},
                         "multipart/form-data": {"schema": {"type": "object", "properties": {
                             "file": {"type": "array", "items": {"type": "string",
                                                                 "format": "binary"}}}}}}},
                     "responses": {"202": {"description": "{\"job\": ConsoleJob}", "content": {
                         "application/json": {"schema": {
                             "$ref": "#/components/schemas/ConsoleRun"}}}},
                         **{code: {"$ref": f"#/components/responses/{name}"} for code, name in (
                             ("400", "BadRequest"), ("401", "Unauthorized"),
                             ("403", "Forbidden"), ("404", "NotFound"),
                             ("409", "Conflict"), ("413", "TooLarge"),
                             ("503", "SetupIncomplete"))}}}},
        "/console/transfers/{jid}": {
            "get": op("A file transfer's progress (a job)", ("200", "ConsoleJob", "the job"),
                      "NotFound", operator=True, parameters=[jid], description=who.strip())},
        "/console/transfers/{jid}/cancel": {
            "post": op("Cancel a file transfer (a run of CANs to the receiver)",
                       ("200", "ConsoleJob", "the job"), "NotFound", write=True,
                       parameters=[jid], description=who.strip())},
    }
