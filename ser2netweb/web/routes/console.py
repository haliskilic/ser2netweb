"""Live traffic in the browser over WebSockets: the interactive console (xterm.js;
what the device sends, and typing to it) and the read-only traffic feed of the hex
view (timestamped; what is sent to the device only for operators and admins). And the
console's serial BREAK, an audited POST (not a WebSocket frame: those are typed data).

What a viewer has not been sent yet waits in its _Feed, and goes out in batches: what
arrives within FLUSH_S of a chunk goes in one WebSocket message with it.

The page asks for protocol 2 with ?v=2 (a socket without it gets what 2.8 sent):
  - text messages from the server are notices, JSON: {"dropped": n} — n bytes of traffic
    were dropped before what comes next (the viewer did not keep up); {"state": "stopped"}
    — once, at the start: the mapping is not running (nothing comes until it is started,
    which ends this socket with CLOSE_STOPPED: the page connects again);
    {"replay": n, "since": t, "until": t} — a console asked with &replay=1: the next binary
    message is what the device sent before (n bytes, between those Unix times:
    engine/replaybuf.py), and what follows it is live. Whoever may open the console gets
    it: it is the device's output, as the live view;
  - the hex view packs its records, [direction u8][time f64 BE][length u32 BE][bytes]
    one after the other (version 1: one record per message, without the length).

A refused handshake (no session, another site's page) gets HTTP 403. After the handshake
a close says why, with one of the CLOSE_* codes and a reason.

Traffic history: each console is a session of the mapping's line (kind console: the user,
role, address, whether it may write; what it types is TO_DEVICE in its name, and it closes
with the bytes typed and shown), each hex view one of kind web (view: hex; it only
watches); the console's BREAK is a LINE_EVENT by the user.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import re
import struct
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from starlette.responses import PlainTextResponse, Response
from starlette.routing import BaseRoute, Route, WebSocketRoute

from ... import linesteps
from ...config import line_action
from ...engine import netguard
from ...engine.bridge import TO_DEVICE, LineRefused
from ...history.capture import Session, line_of
from ...history.manager import mapping_key
from ...i18n import _
from ...sequences.jobs import JobRefused, is_sysrq
from .. import auth, proxy
from .common import (Ctx, acting_user, client_ip, console_interactive, current_user, lines_now,
                     notice, person_acts, port_free, read_form, sees_to_device, tell_desk)
from .console_seq import job_user, who_of_session

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.websockets import WebSocket

    from ...config import MappingConfig, User
    from ...engine.replaybuf import Replay
    from ...engine.supervisor import Runner
    from ...sequences.jobs import Job

    # a viewer's sender or receiver task (_serve)
    _Task = Callable[[], Coroutine[Any, Any, None]]

# the protocols whose runner sends a serial BREAK (not a Modbus gateway: an RTU bus)
_BREAK_PROTOCOLS = ("raw", "telnet", "rfc2217")

LONG_BREAK_MS = 1000
SYSRQ_WAIT_S = 10.0     # for a BREAK and its SysRq key to go out

CONSOLE_ACCESS_RECHECK_S = 2.0  # how often an open console re-checks its access
# Consoles and hex views open at once (counted together): per account — an open-access
# visitor: per address — and mapping, per mapping, and in all. One more is accepted, then
# closed with CLOSE_BUSY and the limit it is over.
VIEWERS_PER_USER = 4
VIEWERS_PER_MAPPING = 16
VIEWERS_TOTAL = 64
# What a viewer has not been sent yet (_Feed): at most FEED_MAX_BYTES of traffic in at
# most FEED_MAX_ITEMS chunks, the oldest dropped first; taken FRAME_MAX_BYTES at a time. A
# viewer whose sending has been stuck for STALL_S while its traffic is being dropped
# takes nothing: it is closed (CLOSE_SLOW), so the bridges stop feeding it.
FEED_MAX_BYTES = 1024 * 1024
FEED_MAX_ITEMS = 4096
FRAME_MAX_BYTES = 64 * 1024
FLUSH_S = 0.016  # about one screen refresh: what comes this soon after a chunk goes with it
STALL_S = 30.0
CLOSE_WAIT_S = 5.0  # a close the client takes nothing of is given up after this long
# What is typed waits here for the port (_Typed): written TYPED_PIECE_BYTES at a time, so
# that closing the console ends a large paste; past TYPED_MAX_BYTES or TYPED_MAX_ITEMS no
# more is read from the browser until the port took some. What was typed right before the
# close still gets TYPED_LAST_S.
TYPED_PIECE_BYTES = 4096
TYPED_MAX_BYTES = 1024 * 1024
TYPED_MAX_ITEMS = 4096
TYPED_LAST_S = 0.5
# a mapping being restarted (or replaced by an import) has no runner while its old one
# stops: a viewer that connects then waits this long for the new one
RESTART_WAIT_S = 5.0
# close codes after the handshake (app.js says what they mean)
CLOSE_BUSY = 1013     # past a VIEWERS_* limit ("try again later")
CLOSE_STOPPED = 4001  # the mapping stopped or restarted (its runner let the viewer go)
CLOSE_ACCESS = 4002   # signed out, session ended or role changed
CLOSE_SLOW = 4003     # took nothing for STALL_S while its traffic was being dropped
CLOSE_GONE = 4004     # no such mapping (deleted)
CLOSE_PORT = 4005     # the port took nothing typed for STALL_S, and no more fits (_Typed)


def routes(ctx: Ctx) -> list[BaseRoute]:
    state = ctx.state

    # refused WebSockets of another site's page: logged at most once a minute (a client
    # other than a browser can send any Origin)
    cross_site_note = netguard.LogEvery(lambda msg: state.log(msg))

    async def _authorize(websocket: WebSocket) -> tuple[User | None, str | None]:
        """The user a WebSocket acts as, or None (after closing it). GuardMiddleware
        lets the WebSocket scope through unchecked, so authenticate here; a WebSocket that a
        page of another site opens is rejected (CSWSH guard), by the same rule as the
        UI's forms (auth.cross_site): a reverse proxy that passes the browser's address
        as Host, X-Forwarded-Host or Forwarded host= works for both, and so does a page of
        the public URL (Settings -> Reverse proxy)."""
        token = auth.cookie(websocket, auth.SESSION_COOKIE)
        if why := auth.cross_site(websocket.headers,
                                  also=proxy.published_origins(state.config.admin_ui)):
            cross_site_note(f"refused WebSocket {websocket.url.path} from "
                            f"{client_ip(websocket)}: opened by a page of another site "
                            f"({why}); {auth.PROXY_HINT}")
            await websocket.close(code=1008)
            return None, token
        ws_user = auth.request_user(state.config, token, websocket.headers,
                                    state.revoked_sessions)
        if ws_user is None:
            await websocket.close(code=1008)
            # (one of another site's pages was refused above, with its own line)
            ip = client_ip(websocket)
            state.log_refused((ip, "websocket"),
                              f"WebSocket {websocket.url.path} from {ip} refused: "
                              "no valid session")
            return None, token
        websocket.state.user = ws_user  # like request.state.user (ctx.audit)
        return ws_user, token

    # ---------------- the viewers: consoles and hex views ----------------
    viewers = _Viewers()
    refused = netguard.LogEvery(lambda msg: state.log(msg))  # past a VIEWERS_* limit: once a minute

    def _who(websocket: WebSocket) -> tuple:
        """Whose viewer it is, for the limits and the audit records: the account — an
        open-access visitor: per address."""
        return ctx.actor(websocket), client_ip(websocket) if ctx.is_anonymous(websocket) else ""

    def _record_open(websocket: WebSocket, action: str, mapping: MappingConfig,
                     detail: str) -> None:
        """The audit record of a console or hex view opened, bounded (AppState.view_records):
        per account — an open-access visitor: per address —, mapping and kind."""
        state.view_records.open(client_ip(websocket), ctx.actor(websocket), action,
                                f"{mapping.name} ({detail})",
                                key=(*_who(websocket), action, mapping.id))

    async def _admit(websocket: WebSocket, kind: str) -> _Accepted | None:
        """The handshake of a console or hex view (`kind`, for the log): accepted and
        counted in (_end counts it out), or None once it has been refused and closed."""
        ws_user, token = await _authorize(websocket)
        if ws_user is None:
            return None
        await websocket.accept()
        # looked up once accepted, with nothing awaited until the monitor is in: the
        # runner that feeds it is the mapping's current one (a restart replaces it)
        mid = websocket.path_params["mid"]
        waited_until = time.monotonic() + RESTART_WAIT_S
        while True:
            runner = state.supervisor.get_runner(mid)
            mapping = state.config.get_mapping(mid)
            if runner is not None or mapping is None or time.monotonic() >= waited_until:
                break
            await asyncio.sleep(0.1)
        if mapping is None:
            await _close(websocket, CLOSE_GONE, "no such mapping")
            return None
        if runner is None:   # (still restarting: the page tries again)
            await _close(websocket, CLOSE_STOPPED, "mapping stopped or restarted")
            return None
        peer = websocket.client.host if websocket.client else "?"
        who = _who(websocket)
        if why := viewers.admit(who, mid):
            refused(f"[{mapping.name}] {kind} of {ws_user.username} ({peer}) refused: {why}")
            await _close(websocket, CLOSE_BUSY, why)
            return None
        return _Accepted(ws_user, token, mapping, runner, peer, who,
                         v2=websocket.query_params.get("v") == "2")

    async def _serve(websocket: WebSocket, v: _Accepted, mon: _Feed, sender: _Task,
                     receiver: _Task) -> tuple[int, str]:
        """Serve an accepted viewer until it ends: `sender` returns (its feed ended: the
        mapping stopped), `receiver` returns (the browser closed it), its access changed,
        or it stalled (_Feed.stalled). The close code and reason for that."""
        if v.v2 and v.runner.status.state in ("stopped", "error"):
            await websocket.send_json({"state": "stopped"})  # nothing comes until it starts

        async def access_watch() -> None:
            # A viewer outlives the check at connect: end it once its access is gone (login
            # switched back on, session revoked by a password change, role changed) instead
            # of letting it keep watching — or writing to — the device.
            while True:
                await asyncio.sleep(CONSOLE_ACCESS_RECHECK_S)
                now = auth.request_user(state.config, v.token, websocket.headers,
                                        state.revoked_sessions)
                if now is None or now.role != v.user.role:
                    return

        ends = {asyncio.create_task(sender()): (CLOSE_STOPPED, "mapping stopped or restarted"),
                asyncio.create_task(receiver()): None,  # nothing more to say to it
                asyncio.create_task(access_watch()): (CLOSE_ACCESS, "access changed"),
                asyncio.create_task(mon.stalled.wait()):
                    (CLOSE_SLOW, f"took nothing for {STALL_S:g} s")}
        try:
            done, _ = await asyncio.wait(ends, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in ends:
                t.cancel()
            for t in ends:
                with contextlib.suppress(BaseException):
                    await t
        for t in done:
            end = ends[t]
            if end and not t.cancelled() and t.exception() is None:
                return end
        return 1000, ""

    def _views_closed(websocket: WebSocket, v: _Accepted) -> None:
        """A console or hex view ended (after _end counted it out): the repeating commands
        its user started from the web UI on this mapping end with the user's last console
        or hex view of it, unless one opens again within a few seconds (switching views;
        ser2netweb/sequences/jobs.py). The user as the jobs name it (console_seq.job_user:
        an open-access visitor by address)."""
        if viewers.open_for(v.who, v.mapping.id):
            return
        who, mid = v.who, v.mapping.id
        state.sequences.console_closed(job_user(websocket), mid,
                                       lambda: viewers.open_for(who, mid) > 0)

    async def _end(websocket: WebSocket, kind: str, v: _Accepted, code: int, reason: str,
                   written: int = 0) -> None:
        """After its monitor is gone: count the viewer out and close it, saying why (and
        how many bytes were typed to the device, `written`)."""
        viewers.leave(v.who, v.mapping.id)
        await _close(websocket, code, reason)
        state.log(f"[{v.mapping.name}] {kind} closed ({v.peer}"
                  + (f"; {written} bytes written" if written else "") + ")"
                  + (f": {reason}" if reason else ""))

    # ---------------- console (xterm over WebSocket) ----------------
    async def console_ws(websocket: WebSocket) -> None:
        v = await _admit(websocket, "console")
        if v is None:
            return
        # viewers get an observe-only console; writing to the device needs operator+
        interactive = console_interactive(v.user, v.mapping)
        mon, (code, reason) = _Monitor(), (1000, "")
        written = [0]  # how many bytes typed here the port took (never what)
        key, typist, peer_ip = mapping_key(v.mapping.id), acting_user(websocket), \
            client_ip(websocket)
        session = Session(line_of(state, mapping_key(v.mapping.id)), "console",
                          client_ip(websocket), acting_user(websocket), v.user.role,
                          may_write=interactive)
        # who types here: a command sequence's start dialog lists it (bridge.other_writers),
        # and while one holds the port what is typed is discarded and counted under it
        source = f"web console {ctx.actor(websocket)} ({v.peer})"
        if interactive:
            mon.writer_label = source

        async def sender() -> None:
            if earlier is not None and earlier.data:
                mon.sent()   # (sending from here on: a browser that takes nothing is seen)
                await websocket.send_json({"replay": len(earlier.data),
                                           "since": earlier.since, "until": earlier.until})
                await websocket.send_bytes(earlier.data)
                session.received(len(earlier.data))
            while True:
                chunks, dropped, ended = await mon.take()
                if dropped and v.v2:
                    await websocket.send_json({"dropped": dropped})
                if chunks:
                    out = b"".join(chunks)
                    if interactive:   # (the page answers none of an earlier output's)
                        queries.sent(out)
                    await websocket.send_bytes(out)
                    session.received(len(out))
                    mon.sent()
                if ended:  # mapping stopped
                    return

        typed, queries = _Typed(), Queries()
        stuck: list[bool] = []

        async def read_typed() -> None:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                data = msg.get("bytes")
                if data is None and msg.get("text") is not None:
                    data = msg["text"].encode("utf-8", "replace")
                if data and interactive and not await typed.put(data):
                    stuck.append(True)   # (nothing more is read: a close would go unseen)
                    return

        async def write_typed() -> None:
            while True:
                piece = await typed.take()
                if not queries.answered(piece):   # (a key: people win over assistants)
                    if tell_desk(state, key, str(typist), "typed in the console", peer_ip):
                        await port_free(state, [key])
                taken = True   # (a write cut off while the port was full: the port has it)
                try:
                    # (the runner records it in the session's name once the port has it)
                    taken = await v.runner.serial_write(piece, source, sid=session.sid)
                except OSError:
                    # (the port failed while the write waited, as Windows says it: the
                    # runner opens it again, and the console stays)
                    taken = False
                except Exception:
                    taken = False
                    raise
                finally:
                    if taken:
                        session.bytes_in += len(piece)
                        written[0] += len(piece)

        async def receiver() -> None:
            """Until the browser closes the console: a write that waits for the port does
            not keep that from being seen, and is given up then."""
            reader = asyncio.create_task(read_typed())
            writer = asyncio.create_task(write_typed())
            try:
                await asyncio.wait({reader, writer}, return_when=asyncio.FIRST_COMPLETED)
                if writer.done():
                    writer.result()   # (the port went away meanwhile: raises)
                reader.result()
                idle = asyncio.create_task(typed.idle.wait())
                try:
                    await asyncio.wait({idle, writer}, timeout=TYPED_LAST_S,
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    idle.cancel()
            finally:
                reader.cancel()
                writer.cancel()
                await asyncio.gather(reader, writer, return_exceptions=True)

        earlier: Replay | None = None
        try:
            # (the copy and the monitor in one step: nothing is missing or shown twice)
            if v.v2 and websocket.query_params.get("replay") == "1":
                kept = getattr(v.runner, "replay", None)
                earlier = kept.snapshot() if kept is not None else None
            if earlier is not None:
                mon.feed(earlier.rest)   # (half an escape sequence: live data ends it)
            v.runner.add_monitor(mon)
            state.log(f"[{v.mapping.name}] console opened by {v.user.username} ({v.peer})")
            _record_open(websocket, "console_open", v.mapping,
                         "interactive" if interactive else "read-only")
            code, reason = await _serve(websocket, v, mon, sender, receiver)
            if stuck:
                code, reason = CLOSE_PORT, f"the serial port took nothing for {STALL_S:g} s"
        finally:
            v.runner.discard_monitor(mon)
            session.close(reason or "closed")
            await _end(websocket, "console", v, code, reason, written[0])
            _views_closed(websocket, v)
            if written[0]:  # who wrote to the device, and how much (bounded: console_writes)
                state.console_writes.add(client_ip(websocket), ctx.actor(websocket),
                                         "console_close",
                                         f"{v.mapping.name} ({written[0]} bytes written)")

    # ---------------- traffic feed for the hex view (read-only) ----------------
    async def traffic_ws(websocket: WebSocket) -> None:
        """A mapping's traffic, as records [direction: 1 byte (0 = from the device, 1 = to
        it)][time: float64 BE][length: uint32 BE][bytes], several to a binary message
        (protocol 1: one per message, without the length; see the module docstring).
        Read-only for everyone who may open the console; what is sent to the device
        only for those who may see it (sees_to_device), the others never get it queued."""
        v = await _admit(websocket, "hex view")
        if v is None:
            return
        to_device = sees_to_device(v.user, v.mapping)
        mon, (code, reason) = _TrafficMonitor(to_device=to_device), (1000, "")
        session = Session(line_of(state, mapping_key(v.mapping.id)), "web",
                          client_ip(websocket), acting_user(websocket), v.user.role,
                          may_write=False, view="hex", to_device=to_device)

        async def sender() -> None:
            while True:
                records, dropped, ended = await mon.take()
                if dropped and v.v2:
                    await websocket.send_json({"dropped": dropped})
                if v.v2 and records:
                    await websocket.send_bytes(b"".join(
                        struct.pack(">BdI", direction, ts, len(data)) + data
                        for direction, ts, data in records))
                    mon.sent()
                elif records:
                    for direction, ts, data in records:
                        await websocket.send_bytes(struct.pack(">Bd", direction, ts) + data)
                        mon.sent()
                if ended:  # mapping stopped
                    return

        async def receiver() -> None:  # nothing is accepted from the browser; notice a close
            while (await websocket.receive()).get("type") != "websocket.disconnect":
                pass

        try:
            v.runner.add_traffic_monitor(mon)
            state.log(f"[{v.mapping.name}] hex view opened by {v.user.username} ({v.peer})")
            _record_open(websocket, "hex_view_open", v.mapping,
                         "both directions" if to_device else "device output only")
            code, reason = await _serve(websocket, v, mon, sender, receiver)
        finally:
            v.runner.discard_traffic_monitor(mon)
            session.close(reason or "closed")
            await _end(websocket, "hex view", v, code, reason)
            _views_closed(websocket, v)

    # ---------------- serial BREAK (the console's "Send BREAK" and its menu) ----------------
    def _break_target(request: Request) -> tuple[MappingConfig | None, Response | None]:
        """The mapping this user may send a BREAK on, or the refusal."""
        if deny := ctx.require_role(request, "operator"):
            return None, deny
        mid = request.path_params["mid"]
        mapping = state.config.get_mapping(mid)
        runner = state.supervisor.get_runner(mid)
        if mapping is None:
            return None, PlainTextResponse(_("Mapping not found"), status_code=404)
        if (mapping.kind != "net" or mapping.network.protocol not in _BREAK_PROTOCOLS
                or (runner is not None and not hasattr(runner, "send_break"))):
            return None, PlainTextResponse(_("A serial BREAK can't be sent on this mapping."),
                                           status_code=400)
        if not console_interactive(current_user(request), mapping):
            return None, PlainTextResponse(
                _("The mapping is read-only: no serial BREAK is sent."), status_code=400)
        return mapping, None

    def _repeating(request: Request, mid: str) -> Job | None:
        """This user's repeated BREAK on the mapping (jobs.start_break), if one runs."""
        return state.sequences.repeated_break(job_user(request), mid)

    async def break_menu(request: Request) -> Response:
        """GET /api/mappings/{mid}/break: the BREAK menu's items."""
        mapping, bad = _break_target(request)
        if mapping is None:
            return bad or Response(status_code=404)
        return ctx.render(request, "_console_break.html", mid=mapping.id,
                          mapping_name=mapping.name, repeating=_repeating(request, mapping.id))

    async def send_break(request: Request) -> Response:
        """POST /api/mappings/{mid}/break: a serial BREAK on the mapping's port (as a telnet
        client's IAC BRK: the line held in the break condition for options.break_ms). For
        whoever may type in the console (operators and admins, a network mapping that is
        not read-only); audited as mapping_break. 204 when sent (its X-Notice says so in
        the console's feedback area); 400 read-only or not a serial-to-network mapping,
        409 the port is not open (or can't send one) or a job holds it: their text is shown
        there. `how` (3.13.0): long (LONG_BREAK_MS), repeat (every second as a job, until
        "stop", the console's end or 60 s), stop, sysrq (with `key`: BREAK and the key
        alone on the port, as a job: 409 when it was stopped or cut short)."""
        mapping, bad = _break_target(request)
        if mapping is None:
            return bad or Response(status_code=404)
        form = await read_form(request)
        how, key = form.get("how", ""), form.get("key", "")
        name = mapping.name
        if how == "stop":
            job = _repeating(request, mapping.id)
            if job is not None:
                state.sequences.stop(job.id, job.who)
            return Response(status_code=204, headers=notice(
                _("The BREAK on “{0}” is not repeated any more.").format(name)))
        await person_acts(state, acting_user(request), [mapping_key(mapping.id)],
                          "sent a serial BREAK", client_ip(request))
        if how in ("repeat", "sysrq"):
            who = who_of_session(request)
            if who is None:
                return Response(status_code=401)
            if how == "sysrq" and not is_sysrq(key):
                return PlainTextResponse(_("This is no SysRq key."), status_code=400)
            try:
                if how == "repeat":
                    new = _repeating(request, mapping.id) is None
                    if new:
                        state.sequences.start_break(mapping.id, who)
                    said, what = (_("A BREAK goes out on “{0}” every second, for 60 s or until "
                                    "you stop it.").format(name), "repeated" if new else "")
                else:
                    begun = False

                    def on_break(_job: Job) -> None:   # (whatever comes after)
                        nonlocal begun
                        begun = True
                        ctx.audit(request, "mapping_break", f"{name} (SysRq {key})")
                    job = await state.sequences.start_sysrq(mapping.id, key, who,
                                                            on_break=on_break)
                    ended = await state.sequences.wait(job, SYSRQ_WAIT_S)
                    if ended and job.state == "stopped":
                        return PlainTextResponse(
                            _("SysRq “{0}” on “{1}” was stopped before it was finished.").format(
                                key, name), status_code=409)
                    if ended and job.state != "done":
                        return PlainTextResponse(
                            _("SysRq “{0}” on “{1}” was cut short: the serial port closed or the "
                              "mapping stopped.").format(key, name), status_code=409) \
                            if begun else _no_break(state.supervisor.get_runner(mapping.id))
                    said, what = ((_("BREAK and SysRq “{0}” were sent on “{1}”.") if ended else
                                   _("SysRq “{0}” on “{1}” is not finished yet: it goes on, and "
                                     "shows under Jobs.")).format(key, name), "")
            except JobRefused as e:
                return PlainTextResponse(
                    _("Another job holds the serial port: {0}").format(e) if e.code == "busy"
                    else str(e), status_code=409)
            if what:
                ctx.audit(request, "mapping_break", f"{name} ({what})")
            return Response(status_code=204, headers=notice(said))
        # (no runner: the mapping is being restarted, its port is not open)
        runner = state.supervisor.get_runner(mapping.id)
        send = getattr(runner, "send_break", None)
        ms = LONG_BREAK_MS if how == "long" else None
        on_line = False

        def on_begin() -> None:
            nonlocal on_line
            on_line = True
            ctx.audit(request, "mapping_break", f"{name} ({ms} ms)" if ms else name)
        if send is None or not await send(f"web console, {ctx.actor(request)}",
                                          user=acting_user(request), on_begin=on_begin,
                                          **({"ms": ms} if ms else {})):
            return PlainTextResponse(
                _("The serial BREAK on “{0}” was cut short: the serial port closed or the "
                  "mapping stopped.").format(name), status_code=409) \
                if on_line else _no_break(runner)
        return Response(status_code=204, headers=notice(
            _("A serial BREAK was sent on “{0}”.").format(name)))

    def _no_break(runner: Any) -> Response:
        """409: why no BREAK was sent."""
        held = getattr(runner, "writer_hold", None)
        if held is not None:
            return PlainTextResponse(
                _("Another job holds the serial port: {0}").format(held.label), status_code=409)
        return PlainTextResponse(_("No serial BREAK was sent: the serial port is not open, "
                                   "or it can't send one (see the mapping's log)."),
                                 status_code=409)

    # ---------------- DTR / RTS (the console's menu, 3.13.0) ----------------
    def _lines_menu(request: Request, mapping: MappingConfig,
                    headers: dict[str, str] | None = None) -> Response:
        return ctx.render(request, "_console_lines.html", headers=headers, mid=mapping.id,
                          mapping_name=mapping.name, actions=mapping.options.line_actions,
                          lines=lines_now(state.supervisor.get_runner(mapping.id)))

    def _lines_target(request: Request) -> tuple[MappingConfig | None, Response | None]:
        """The mapping whose lines this user may switch, or the refusal."""
        if deny := ctx.require_role(request, "operator"):
            return None, deny
        mapping = state.config.get_mapping(request.path_params["mid"])
        if mapping is None:
            return None, PlainTextResponse(_("Mapping not found"), status_code=404)
        if not console_interactive(current_user(request), mapping):
            return None, PlainTextResponse(
                _("DTR and RTS can't be switched on this mapping."), status_code=400)
        return mapping, None

    async def lines_menu(request: Request) -> Response:
        """GET /api/mappings/{mid}/lines: the menu's items, with the lines as they stand."""
        mapping, bad = _lines_target(request)
        if mapping is None:
            return bad or Response(status_code=404)
        return _lines_menu(request, mapping)

    async def set_lines(request: Request) -> Response:
        """POST /api/mappings/{mid}/lines: dtr or rts = on / off, or action = a line action's
        name (options.line_actions). Audited as mapping_lines; the answer is the menu's
        items again, a refusal (409) its reason."""
        mapping, bad = _lines_target(request)
        if mapping is None:
            return bad or Response(status_code=404)
        form = await read_form(request)
        name = form.get("action", "")
        action = line_action(mapping.options, name) if name else None
        if name and action is None:
            return PlainTextResponse(_("The mapping has no action “{0}” any more.").format(name),
                                     status_code=404)
        text = action.steps if action is not None else ", ".join(
            f"{line} {form[line]}" for line in ("dtr", "rts") if form.get(line))
        try:
            steps = linesteps.parse(text)
        except ValueError as e:
            return PlainTextResponse(_("Nothing was switched: {0}.").format(e), status_code=400)
        await person_acts(state, acting_user(request), [mapping_key(mapping.id)],
                          "switched DTR / RTS", client_ip(request))
        runner = state.supervisor.get_runner(mapping.id)
        play = getattr(runner, "play_lines", None)
        shown = action.name if action is not None else text
        switched: list[bool] = []

        def on_switched() -> None:
            switched.append(True)
            ctx.audit(request, "mapping_lines", f"{mapping.name}: {shown}")
        try:
            if play is None:
                raise LineRefused("port", "")
            await play(steps, f"web console, {ctx.actor(request)}", user=acting_user(request),
                       action=action.name if action is not None else "",
                       on_switched=on_switched)
        except LineRefused as e:
            held = getattr(runner, "writer_hold", None)
            if switched:
                return PlainTextResponse(_("The serial port went away before all steps were "
                                           "done."), status_code=409)
            return PlainTextResponse({
                "busy": _("Another job holds the serial port: {0}").format(
                    held.label if held is not None else ""),
                "port": _("Nothing was switched: the serial port is not open."),
                "no_lines": _("This serial port has no DTR / RTS lines, or can't switch them."),
                "in_use": _("The port uses this line itself (flow control or RS-485)."),
                "rfc2217": _("An RFC 2217 client is connected and sets these lines itself."),
            }.get(e.code, str(e)), status_code=409)
        said = (_("“{0}” was played on “{1}”.").format(action.name, mapping.name)
                if action is not None else
                _("{0} on “{1}” was switched.").format(text.split()[0].upper(), mapping.name))
        return _lines_menu(request, mapping, notice(said))

    return [
        WebSocketRoute("/api/mappings/{mid}/console", console_ws),
        Route("/api/mappings/{mid}/lines", lines_menu, methods=["GET"]),
        Route("/api/mappings/{mid}/lines", set_lines, methods=["POST"]),
        WebSocketRoute("/api/mappings/{mid}/traffic", traffic_ws),
        Route("/api/mappings/{mid}/break", break_menu, methods=["GET"]),
        Route("/api/mappings/{mid}/break", send_break, methods=["POST"]),
    ]


QUERY_S = 30.0   # a terminal's answer to a query of the device comes within this
# what a terminal sends by itself, answering the device: its attributes, the cursor's position, the
# window's size, a mode, a colour, a setting; or that its window gained or lost the focus
_REPORT = re.compile(rb"\x1b(?:\[[?>=]?[0-9;]*([cnRtIO]|\$y)|([P\]])[^\x07\x1b]*(?:\x07|\x1b\\))")
# what a device asks with, and what switches the reports of the focus
_QUERY = re.compile(rb"\x1b(?:\[([?>=]?)([0-9;]*)([cnthl]|\$p)"
                    rb"|([P\]])([^\x07\x1b]{0,256})(?:\x07|\x1b\\)|([Zc]))")
_QUERY_CUT = re.compile(rb"\x1b(?:\[[?>=]?[0-9;]{0,64}\$?|[P\]][^\x07\x1b]{0,256}\x1b?)?\Z")
_SIZE_QUERIES = {b"11", b"13", b"14", b"15", b"16", b"18", b"19"}


class Queries:
    """What the device asked a browser's terminal (`sent`: the output it gets), and so what comes
    from there with nobody typing. The same bytes with no query before them are a key: Shift+F3 is
    ESC [ 1 ; 2 R, and so is the cursor's position in the first line."""

    def __init__(self) -> None:
        self._open: dict[bytes, tuple[int, float]] = {}   # kind of answer -> how many, until when
        self._focus = False   # the device wants to be told of the focus
        self._cut = b""       # the beginning of one that the next output may go on with

    def sent(self, data: bytes) -> None:
        if not self._cut and b"\x1b" not in data:
            return
        data = self._cut + data
        for m in _QUERY.finditer(data):
            mark, params, final, string, body, short = m.groups()
            first = (params or b"").split(b";")[0]
            if string:
                if string == b"P" and body[:2] in (b"$q", b"+q"):
                    self._ask(b"P")
                elif string == b"]" and b"?" in body:
                    self._ask(b"]", body.count(b"?"))
            elif short == b"c":   # (a reset)
                self._focus = False
            elif short or final == b"c" and mark != b"?":
                self._ask(b"P" if mark == b"=" else b"c")
            elif final == b"n":
                self._ask(b"R" if first == b"6" else b"n")
            elif final == b"$p":
                self._ask(b"$y")
            elif final == b"t":
                if first in _SIZE_QUERIES:
                    self._ask(b"t")
                elif first in (b"20", b"21"):   # (the window's title, as a string)
                    self._ask(b"]")
            elif final in (b"h", b"l") and mark == b"?" and b"1004" in params.split(b";"):
                self._focus = final == b"h"
        cut = _QUERY_CUT.search(data, max(0, len(data) - 260))
        self._cut = cut.group() if cut is not None else b""

    def _ask(self, kind: bytes, n: int = 1) -> None:
        self._open[kind] = self._open.get(kind, (0, 0.0))[0] + n, time.monotonic() + QUERY_S

    def answered(self, data: bytes) -> bool:
        """Did the browser's terminal send this by itself, with nobody typing?"""
        at, now, left = 0, time.monotonic(), dict(self._open)
        while at < len(data):
            m = _REPORT.match(data, at)
            if m is None:
                return False
            at, kind = m.end(), m[1] or m[2]
            if kind in (b"I", b"O"):
                if not self._focus:
                    return False
                continue
            n, until = left.get(kind, (0, 0.0))
            if n <= 0 or now >= until:
                return False
            left[kind] = n - 1, until
        self._open = left
        return bool(data)


class _Accepted:
    """A console or hex view past its handshake (routes._admit): who opened it (`user`,
    the session `token`; `peer`: its address, `who`: the key it is counted by), the
    mapping and runner it watches, and whether the page speaks protocol 2 (`v2`)."""

    __slots__ = ("user", "token", "mapping", "runner", "peer", "who", "v2")

    def __init__(self, user: User, token: str | None, mapping: MappingConfig, runner: Runner,
                 peer: str, who: tuple, v2: bool = False) -> None:
        self.user, self.token, self.mapping, self.runner = user, token, mapping, runner
        self.peer, self.who, self.v2 = peer, who, v2


async def _close(websocket: WebSocket, code: int = 1000, reason: str = "") -> None:
    """Close a WebSocket, giving up after CLOSE_WAIT_S: a client that takes nothing would
    hold the close, and the handler, for good."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(websocket.close(code=code, reason=reason), CLOSE_WAIT_S)


class _Viewers:
    """The consoles and hex views open, counted per account (an open-access visitor: per
    address) and mapping, per mapping and in all: the VIEWERS_* limits."""

    def __init__(self) -> None:
        self._open: collections.Counter = collections.Counter()

    @staticmethod
    def _keys(who: tuple, mid: str) -> tuple:
        return ("all",), ("mapping", mid), ("user", who, mid)

    def admit(self, who: tuple, mid: str) -> str:
        """Count one more viewer in: '' — or, past a limit, why not (it isn't counted)."""
        total, mapping, user = (self._open[k] for k in self._keys(who, mid))
        if total >= VIEWERS_TOTAL:
            return f"too many consoles and hex views open ({VIEWERS_TOTAL} in all)"
        if mapping >= VIEWERS_PER_MAPPING:
            return f"too many consoles and hex views of this mapping open ({VIEWERS_PER_MAPPING})"
        if user >= VIEWERS_PER_USER:
            return (f"too many consoles and hex views of this mapping open for one user "
                    f"({VIEWERS_PER_USER})")
        self._open.update(self._keys(who, mid))
        return ""

    def open_for(self, who: tuple, mid: str) -> int:
        """The consoles and hex views of `mid` open for `who`."""
        return self._open.get(("user", who, mid), 0)

    def leave(self, who: tuple, mid: str) -> None:
        for k in self._keys(who, mid):
            self._open[k] -= 1
            if self._open[k] <= 0:
                del self._open[k]


class _Feed:
    """What one browser viewer has not been sent yet. The bridges put() into it
    synchronously from their read loops, best-effort: past FEED_MAX_BYTES of traffic or
    FEED_MAX_ITEMS chunks the oldest are dropped, so a slow viewer never stalls a bridge.
    Its end is a flag, not an item in the queue, so a full feed can't lose it: the sender
    sends what is left, then stops. A viewer whose sending has been stuck for STALL_S
    while its traffic is being dropped is `stalled`: it takes nothing."""

    def __init__(self) -> None:
        self._items: collections.deque = collections.deque()  # (item, bytes of traffic)
        self._bytes = 0
        self._ready = asyncio.Event()  # something to take, or closed
        self._busy_since: float | None = None  # sending what it took, since (monotonic)
        self._unsaid = 0  # bytes dropped since the last take()
        self.dropped = 0  # bytes of traffic dropped in all
        self.closed = False
        self.stalled = asyncio.Event()

    def put(self, item: object, size: int) -> None:
        if self.closed:
            return
        items = self._items
        items.append((item, size))
        self._bytes += size
        while self._bytes > FEED_MAX_BYTES or len(items) > FEED_MAX_ITEMS:
            _old, n = items.popleft()
            self._bytes -= n
            self.dropped += n
            self._unsaid += n
            busy = self._busy_since
            if busy is not None and time.monotonic() - busy > STALL_S:
                self.stalled.set()
        self._ready.set()

    def close(self) -> None:
        """The runner stopped (or let the viewer go): no more items come."""
        self.closed = True
        self._ready.set()

    async def take(self, max_bytes: int = FRAME_MAX_BYTES) -> tuple[list, int, bool]:
        """What to send next: (items, bytes dropped before them, ended). Waits for an item,
        then FLUSH_S for those right behind it (not when `max_bytes` are there already),
        and takes at most `max_bytes` of traffic, at least one item. `ended`: the feed is
        closed and nothing is left."""
        self._busy_since = None
        while not self._items and not self.closed:
            self._ready.clear()
            await self._ready.wait()
        if not self.closed and self._bytes < max_bytes:
            await asyncio.sleep(FLUSH_S)
        items, n = self._items, 0
        out: list = []
        while items and (not out or n + items[0][1] <= max_bytes):
            item, size = items.popleft()
            out.append(item)
            n += size
        self._bytes -= n
        dropped, self._unsaid = self._unsaid, 0
        self._busy_since = time.monotonic()
        return out, dropped, self.closed and not items

    def sent(self) -> None:
        """The sender got a message out: it is not stuck."""
        self._busy_since = time.monotonic()


class _Typed:
    """What a console's user typed and the port has not been given yet, message by message
    (`put` waits while it is full; False: the port took nothing for STALL_S meanwhile),
    taken a piece at a time. `idle`: nothing waits and the
    piece taken last was written."""

    def __init__(self) -> None:
        self._items: collections.deque[memoryview] = collections.deque()
        self._bytes = 0
        self._some, self._room, self.idle = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.idle.set()

    async def put(self, data: bytes) -> bool:
        while self._items and (self._bytes >= TYPED_MAX_BYTES
                               or len(self._items) >= TYPED_MAX_ITEMS):
            self._room.clear()
            await asyncio.wait({room := asyncio.ensure_future(self._room.wait())},
                               timeout=STALL_S)
            if not room.done():
                room.cancel()
                return False
        self._items.append(memoryview(data))
        self._bytes += len(data)
        self.idle.clear()
        self._some.set()
        return True

    async def take(self) -> bytes:
        if not self._items:
            self.idle.set()
        while not self._items:
            self._some.clear()
            await self._some.wait()
        data = self._items.popleft()
        piece = bytes(data[:TYPED_PIECE_BYTES])
        if len(data) > len(piece):
            self._items.appendleft(data[len(piece):])
        self._bytes -= len(piece)
        self._room.set()
        return piece


class _Monitor(_Feed):
    """A browser console observer: what the device sends (runner.add_monitor).
    `writer_label`: who types to the device through it ("" for a read-only console)."""

    writer_label = ""

    def feed(self, data: bytes) -> None:
        if data:
            self.put(data, len(data))


class _TrafficMonitor(_Feed):
    """A hex-view observer: (direction, time, bytes) items (runner.add_traffic_monitor).
    Without `to_device`, what is sent to the device is left out."""

    def __init__(self, *, to_device: bool) -> None:
        super().__init__()
        self.to_device = to_device

    def feed_traffic(self, direction: int, data: bytes) -> None:
        if not data or (direction == TO_DEVICE and not self.to_device):
            return
        self.put((direction, time.time(), bytes(data)), len(data))
